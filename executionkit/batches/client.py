"""Stdlib client and polling helpers for Anthropic's native Message Batches API."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from executionkit._http_transport import (
    _parse_retry_after,
    _redact_sensitive,
    validate_base_url_scheme,
)
from executionkit.errors import LLMError, ProviderError, RateLimitError
from executionkit.types import TokenUsage

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

DEFAULT_ANTHROPIC_BASE_URL: Final[str] = "https://api.anthropic.com"
"""Base URL for the Anthropic API; overridable for proxies and tests."""

ANTHROPIC_VERSION: Final[str] = "2023-06-01"
"""Pinned ``anthropic-version`` header (the Batches API's stable version)."""

DEFAULT_HTTP_TIMEOUT_SECONDS: Final[float] = 60.0
"""Per-HTTP-request timeout; distinct from the batch-completion timeout."""

DEFAULT_POLL_INTERVAL_SECONDS: Final[float] = 5.0
"""Delay between ``processing_status`` polls while a batch is in flight."""

DEFAULT_BATCH_TIMEOUT_SECONDS: Final[float] = 1800.0
"""Default wall-clock budget for a batch to end (Anthropic allows up to 24h;
callers running true offline jobs should raise this explicitly)."""

_BATCH_ENDED_STATUS: Final[str] = "ended"
_RESULT_SUCCEEDED: Final[str] = "succeeded"
_ERROR_BODY_PREVIEW_CHARS: Final[int] = 500


def _map_http_error(status: int, body_preview: str, retry_after: float) -> LLMError:
    """Map an HTTP error status from the Batches API to the EK error hierarchy.

    Pure so tests can exercise the mapping without a network or a fake server:
    429 becomes a retryable :class:`RateLimitError`; everything else surfaces
    as :class:`ProviderError` with a truncated body preview for diagnosis.
    """
    redacted = _redact_sensitive(body_preview)
    if status == 429:
        return RateLimitError(
            f"Batches API rate-limited (HTTP 429): {redacted}",
            retry_after=retry_after,
        )
    return ProviderError(f"Batches API request failed (HTTP {status}): {redacted}")


@dataclass(frozen=True, slots=True)
class _BatchEntry:
    """One parsed line of a batch results file."""

    custom_id: str
    succeeded: bool
    text: str
    input_tokens: int
    output_tokens: int
    failure_type: str


_DEFAULT_PORTS: Final[dict[str, int]] = {"http": 80, "https": 443}
_INVALID_PORT: Final = -1


def _origin(url: str) -> tuple[str, str, int | None]:
    """Return ``(scheme, host, port)`` for *url*, normalised for comparison."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = _INVALID_PORT
    return scheme, (parts.hostname or "").lower(), port or _DEFAULT_PORTS.get(scheme)


class AnthropicBatchClient:
    """Minimal stdlib client for the Anthropic Message Batches API.

    Exposes exactly the three calls the fan-out helpers need: create a batch,
    poll it, and fetch its results file. All transport goes through
    :meth:`_http_raw` — the single seam tests replace to run without a
    network.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        if not api_key:
            raise ValueError("api_key must be a non-empty string")
        validate_base_url_scheme(base_url)
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    async def create_batch(
        self, requests: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """``POST /v1/messages/batches`` with the given request entries."""
        if not requests:
            raise ValueError("cannot create a batch with no requests")
        payload = json.dumps({"requests": list(requests)}).encode("utf-8")
        raw = await asyncio.to_thread(
            self._http_raw, "POST", f"{self.base_url}/v1/messages/batches", payload
        )
        return self._decode_json_object(raw, context="create_batch")

    async def get_batch(self, batch_id: str) -> dict[str, Any]:
        """``GET /v1/messages/batches/{id}`` — the polling call."""
        url = f"{self.base_url}/v1/messages/batches/{batch_id}"
        raw = await asyncio.to_thread(self._http_raw, "GET", url, None)
        return self._decode_json_object(raw, context="get_batch")

    async def fetch_results(self, results_url: str) -> list[dict[str, Any]]:
        """Fetch and parse the JSONL results file of an ended batch.

        Raises :class:`~executionkit.errors.ProviderError`, without sending a
        request, when *results_url* has a different scheme, host or port than
        ``base_url``: the API key must not go to another origin. A gateway that
        serves results from a second host must expose them on the ``base_url``
        origin.
        """
        try:
            validate_base_url_scheme(results_url)
        except ValueError as exc:
            raise ProviderError(
                f"batch results_url has unexpected scheme: {results_url!r}"
            ) from exc
        results_origin = _origin(results_url)
        base_origin = _origin(self.base_url)
        if results_origin != base_origin:
            # _http_raw attaches x-api-key to every request, so a results_url on
            # another origin must never be fetched with it.
            raise ProviderError(
                f"batch results_url host {results_origin[1]!r} does not match "
                f"base_url host {base_origin[1]!r}; refusing to send the API key"
            )
        raw = await asyncio.to_thread(self._http_raw, "GET", results_url, None)
        entries: list[dict[str, Any]] = []
        for line_number, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ProviderError(
                    f"batch results line {line_number} is not valid JSON: {exc}"
                ) from exc
            if not isinstance(parsed, dict):
                raise ProviderError(
                    f"batch results line {line_number} is not a JSON object"
                )
            entries.append(parsed)
        return entries

    @staticmethod
    def _decode_json_object(raw: bytes, *, context: str) -> dict[str, Any]:
        """Decode *raw* as a JSON object, raising ProviderError otherwise."""
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"{context}: response is not valid JSON: {exc}"
            ) from exc
        if not isinstance(decoded, dict):
            raise ProviderError(f"{context}: response is not a JSON object")
        return decoded

    def _http_raw(self, method: str, url: str, body: bytes | None) -> bytes:
        """Blocking HTTP round-trip — the single transport seam (tests stub this).

        Mirrors ``Provider._post_urllib``'s hygiene: the ``x-api-key``
        credential is attached unredirected so it cannot leak to a cross-host
        redirect target, and error statuses map through :func:`_map_http_error`.
        """
        req = urllib.request.Request(url, data=body, method=method)  # noqa: S310
        req.add_unredirected_header("x-api-key", self.api_key)
        req.add_header("anthropic-version", ANTHROPIC_VERSION)
        if body is not None:
            req.add_header("content-type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                data: bytes = resp.read()
                return data
        except urllib.error.HTTPError as exc:
            body_preview = exc.read().decode("utf-8", "replace")[
                :_ERROR_BODY_PREVIEW_CHARS
            ]
            retry_after_header = (
                exc.headers.get("retry-after", "1") if exc.headers else "1"
            )
            retry_after = _parse_retry_after(retry_after_header)
            raise _map_http_error(exc.code, body_preview, retry_after) from exc
        except urllib.error.URLError as exc:
            raise ProviderError(f"Batches API transport failure: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ProviderError(f"Batches API request timed out: {exc}") from exc


async def _await_batch_end(
    client: AnthropicBatchClient,
    batch_id: str,
    *,
    poll_interval: float,
    timeout: float,
) -> dict[str, Any]:
    """Poll *batch_id* until ``processing_status == "ended"`` or *timeout*."""
    deadline = time.monotonic() + timeout
    while True:
        batch = await client.get_batch(batch_id)
        if batch.get("processing_status") == _BATCH_ENDED_STATUS:
            return batch
        if time.monotonic() >= deadline:
            raise ProviderError(
                f"batch {batch_id} did not end within {timeout}s "
                f"(last status: {batch.get('processing_status')!r})"
            )
        await asyncio.sleep(poll_interval)


def _parse_result_entry(entry: Mapping[str, Any]) -> _BatchEntry:
    """Project one results-file line into a :class:`_BatchEntry`."""
    custom_id = str(entry.get("custom_id", ""))
    result = entry.get("result")
    if not isinstance(result, dict):
        return _BatchEntry(
            custom_id=custom_id,
            succeeded=False,
            text="",
            input_tokens=0,
            output_tokens=0,
            failure_type="malformed_result",
        )
    result_type = str(result.get("type", ""))
    if result_type != _RESULT_SUCCEEDED:
        return _BatchEntry(
            custom_id=custom_id,
            succeeded=False,
            text="",
            input_tokens=0,
            output_tokens=0,
            failure_type=result_type or "unknown",
        )

    message = result.get("message")
    if not isinstance(message, dict):
        return _BatchEntry(
            custom_id=custom_id,
            succeeded=False,
            text="",
            input_tokens=0,
            output_tokens=0,
            failure_type="malformed_message",
        )

    content = message.get("content")
    text_parts: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text_parts.append(str(block.get("text", "")))

    usage = message.get("usage")
    input_tokens = 0
    output_tokens = 0
    if isinstance(usage, dict):
        raw_input = usage.get("input_tokens", 0)
        raw_output = usage.get("output_tokens", 0)
        if isinstance(raw_input, int) and not isinstance(raw_input, bool):
            input_tokens = max(0, raw_input)
        if isinstance(raw_output, int) and not isinstance(raw_output, bool):
            output_tokens = max(0, raw_output)

    return _BatchEntry(
        custom_id=custom_id,
        succeeded=True,
        text="".join(text_parts),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        failure_type="",
    )


async def _run_batch(
    client: AnthropicBatchClient,
    requests: Sequence[Mapping[str, Any]],
    *,
    poll_interval: float,
    timeout: float,
) -> tuple[str, dict[str, _BatchEntry], TokenUsage]:
    """Submit *requests*, await the end, and return parsed entries by custom_id."""
    created = await client.create_batch(requests)
    batch_id = str(created.get("id", ""))
    if not batch_id:
        raise ProviderError("create_batch response is missing a batch 'id'")

    ended = await _await_batch_end(
        client, batch_id, poll_interval=poll_interval, timeout=timeout
    )
    results_url = ended.get("results_url")
    if not isinstance(results_url, str) or not results_url:
        raise ProviderError(f"batch {batch_id} ended without a results_url")

    raw_entries = await client.fetch_results(results_url)
    entries: dict[str, _BatchEntry] = {}
    for raw in raw_entries:
        parsed = _parse_result_entry(raw)
        if parsed.custom_id in entries:
            raise ProviderError(
                f"batch {batch_id} results contain a duplicate "
                f"custom_id: {parsed.custom_id!r}"
            )
        entries[parsed.custom_id] = parsed

    usage = TokenUsage(
        input_tokens=sum(entry.input_tokens for entry in entries.values()),
        output_tokens=sum(entry.output_tokens for entry in entries.values()),
        llm_calls=len(entries),
    )
    failed = sorted(
        f"{entry.custom_id} ({entry.failure_type})"
        for entry in entries.values()
        if not entry.succeeded
    )
    if failed:
        raise ProviderError(
            f"batch {batch_id} has {len(failed)} non-succeeded entries: "
            + ", ".join(failed),
            cost=usage,
        )

    return batch_id, entries, usage


def _entry_or_missing(
    entries: Mapping[str, _BatchEntry],
    custom_id: str,
    batch_id: str,
    usage: TokenUsage,
) -> _BatchEntry:
    """Look up *custom_id*, raising ProviderError if the results omitted it."""
    entry = entries.get(custom_id)
    if entry is None:
        raise ProviderError(
            f"batch {batch_id} results are missing {custom_id!r}", cost=usage
        )
    return entry
