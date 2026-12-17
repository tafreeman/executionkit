"""Private stdlib/httpx HTTP transport, redaction, and HTTP status error mapping."""

from __future__ import annotations

import asyncio
import datetime as _dt
import email.utils
import json
import math
import re
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any, NoReturn

from executionkit.errors import (
    LLMError,
    PermanentError,
    ProviderError,
    RateLimitError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# HTTP status at or above which a response is treated as an error.
HTTP_ERROR_THRESHOLD: int = 400


def validate_base_url_scheme(base_url: str) -> None:
    """Validate that *base_url* uses ``http`` or ``https`` (SSRF scheme guard).

    Localhost and private-range IPs are intentionally NOT blocked — local LLM
    servers (Ollama, LM Studio, vLLM) are a primary use case.
    """
    scheme, delimiter, _ = base_url.partition("://")
    scheme = scheme.lower()
    if not delimiter or scheme not in {"http", "https"}:
        raise ValueError(
            f"base_url scheme must be 'http' or 'https', got '{scheme}://'. "
            "Use an http:// or https:// URL (e.g. http://localhost:11434/v1)."
        )


def prepare_json_request(
    base_url: str,
    api_key: str,
    endpoint: str,
    payload: dict[str, Any],
) -> tuple[str, bytes, dict[str, str]]:
    """Build the ``(url, body, headers)`` triple for a JSON API request."""
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    body = json.dumps(payload).encode()
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return url, body, headers


def _build_urllib_request(
    url: str, body: bytes, headers: dict[str, str]
) -> urllib.request.Request:
    """Create a ``urllib.request.Request`` with unredirected ``Authorization``."""
    req = urllib.request.Request(url, data=body)  # noqa: S310
    for name, value in headers.items():
        # Authorization is added unredirected so it is not leaked to a
        # redirected host; other headers may safely follow redirects.
        if name.lower() == "authorization":
            req.add_unredirected_header(name, value)
        else:
            req.add_header(name, value)
    return req


async def post_httpx(
    client: Any,
    httpx_mod: Any,
    url: str,
    body: bytes,
    headers: dict[str, str],
) -> dict[str, Any]:
    """HTTP POST via ``httpx.AsyncClient`` with connection pooling."""
    if httpx_mod is None:  # pragma: no cover
        raise RuntimeError("httpx backend requested when httpx is unavailable")
    try:
        resp = await client.post(url, content=body, headers=headers)
        resp.raise_for_status()
        raw: dict[str, Any] = resp.json()
        return raw
    except httpx_mod.HTTPStatusError as exc:
        status = exc.response.status_code
        try:
            raw = exc.response.json()
            if not isinstance(raw, dict):
                raw = {}
        except Exception:
            raw = {}
        retry_after = _parse_retry_after(exc.response.headers.get("retry-after", "1"))
        _classify_http_error(status, raw, retry_after, cause=exc)
    except httpx_mod.TransportError as exc:
        raise ProviderError(
            f"Transport failure: {_redact_sensitive(str(exc))}"
        ) from exc


async def post_urllib(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    timeout: float,
) -> dict[str, Any]:
    """HTTP POST via stdlib ``urllib`` in a worker thread."""

    def _sync() -> dict[str, Any]:
        req = _build_urllib_request(url, body, headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                raw: dict[str, Any] = json.loads(resp.read())
                return raw
        except urllib.error.HTTPError as exc:
            try:
                raw = _load_json(exc.read())
            except ProviderError:
                raw = {}
            status = exc.code
            retry_after = _parse_retry_after(
                exc.headers.get("retry-after", "1") if exc.headers else "1"
            )
            _classify_http_error(status, raw, retry_after, cause=exc)
        except urllib.error.URLError as exc:
            raise ProviderError(
                f"Transport failure: {_redact_sensitive(str(exc.reason))}"
            ) from exc
        except TimeoutError as exc:
            raise ProviderError(
                f"Transport failure: {_redact_sensitive(str(exc))}"
            ) from exc

    return await asyncio.to_thread(_sync)


async def stream_httpx(
    client: Any,
    httpx_mod: Any,
    url: str,
    body: bytes,
    headers: dict[str, str],
) -> AsyncIterator[str]:
    """Yield raw SSE lines via ``httpx.AsyncClient.stream``."""
    if httpx_mod is None:  # pragma: no cover
        raise RuntimeError("httpx backend requested when httpx is unavailable")
    try:
        async with client.stream("POST", url, content=body, headers=headers) as resp:
            if resp.status_code >= HTTP_ERROR_THRESHOLD:
                await resp.aread()
                _raise_httpx_stream_error(resp, httpx_mod=httpx_mod)
            async for line in resp.aiter_lines():
                yield line
    except httpx_mod.TransportError as exc:
        raise ProviderError(
            f"Transport failure: {_redact_sensitive(str(exc))}"
        ) from exc


async def stream_urllib(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    timeout: float,
) -> AsyncIterator[str]:
    """Yield raw SSE lines via stdlib ``urllib`` on a worker thread.

    urllib is synchronous, so a producer thread reads the response line by
    line and hands each line to the event loop through an
    :class:`asyncio.Queue` (scheduled with ``call_soon_threadsafe``).  The
    async generator awaits the queue, yielding lines as they arrive without
    blocking the loop.  ``Authorization`` is added as an *unredirected*
    header so the bearer credential is never resent across a redirect.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | BaseException | None] = asyncio.Queue()

    def _put(item: str | BaseException | None) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, item)

    def _producer() -> None:
        try:
            req = _build_urllib_request(url, body, headers)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                    for raw_line in resp:
                        _put(raw_line.decode("utf-8").rstrip("\r\n"))
            except urllib.error.HTTPError as exc:
                _put(_stream_http_error_urllib(exc))
            except urllib.error.URLError as exc:
                _put(
                    ProviderError(
                        f"Transport failure: {_redact_sensitive(str(exc.reason))}"
                    )
                )
            except TimeoutError as exc:
                _put(ProviderError(f"Transport failure: {_redact_sensitive(str(exc))}"))
        finally:
            _put(None)

    producer = loop.run_in_executor(None, _producer)
    try:
        while True:
            item = await queue.get()
            if item is None:
                break
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        await producer


def _load_json(raw: bytes) -> dict[str, Any]:
    """Decode UTF-8 bytes into a JSON object, raising :exc:`ProviderError` otherwise."""
    if not raw:
        return {}
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError("Provider returned non-JSON data") from exc
    if not isinstance(loaded, dict):
        raise ProviderError("Provider returned a non-object JSON payload")
    return loaded


def _redact_sensitive(text: str) -> str:
    """Replace credential-like substrings with ``[REDACTED]``.

    Matches common API key/token shapes and authorization phrases.
    Case-insensitive so ``API_KEY=``, ``api_key=``, ``Password=`` etc. are
    all caught.  Also handles URL query-string boundaries (``?`` / ``&``)
    where a word boundary ``\\b`` anchor does not fire.
    """
    return re.sub(
        r"""(?ix)
        # Named-service token patterns (prefix-anchored, no false positives)
        \b(?:
            gh[pousr]_[A-Za-z0-9_]{4,}
            | AIza[A-Za-z0-9_-]{8,}
            | xox[bpoa]-[A-Za-z0-9-]{8,}
            | gsk_[A-Za-z0-9_]{4,}
            | sk[-_][^\s'"<>]{4,}
        )
        |
        # Key-name=value pairs — word-boundary OR query-string boundary (?/&).
        (?:\b|(?<=[?&]))
        (?:api_?key|access_?key|password|passwd|key|token|secret|auth)
        [=:][^\s'"<>&]{4,}
        |
        # "Bearer <value>", "token <value>", "secret <value>" (case-insensitive)
        \b(?:bearer|token|secret)\s+[A-Za-z0-9._~+/\-=]{4,}
        """,
        "[REDACTED]",
        text,
    )


def _parse_retry_after(header_value: str, default: float = 1.0) -> float:
    """Parse a ``Retry-After`` header value into a non-negative delay in seconds.

    RFC 7231 allows the value to be either a decimal number of seconds or an
    HTTP-date string (e.g. ``"Wed, 18 Jun 2026 07:28:00 GMT"``).  A bare
    ``float()`` call raises ``ValueError`` on dates, crashing the error path.
    """
    try:
        value = float(header_value)
    except ValueError:
        pass
    else:
        if math.isfinite(value):
            return max(0.0, value)

    try:
        retry_dt = email.utils.parsedate_to_datetime(header_value)
        delta = (retry_dt - _dt.datetime.now(tz=_dt.UTC)).total_seconds()
    except (TypeError, ValueError):
        return default
    return max(0.0, delta)


def _classify_http_error(
    status: int,
    raw: dict[str, Any],
    retry_after: float,
    *,
    cause: BaseException,
) -> NoReturn:
    """Raise the correct LLM error subclass for a failed HTTP response.

    Raises:
        RateLimitError: For HTTP 429.
        PermanentError: For HTTP 401, 403, 404, 400, 405, 413, 422.
        ProviderError: For 5xx and all other non-2xx status codes.
    """
    if status == 429:
        raise RateLimitError(
            "Rate limited (HTTP 429)",
            retry_after=retry_after,
        ) from cause
    if status in {400, 401, 403, 404, 405, 413, 422}:
        raise PermanentError(_format_http_error(status, raw)) from cause
    raise ProviderError(_format_http_error(status, raw)) from cause


def _format_http_error(status_code: int, payload: dict[str, Any]) -> str:
    """Render a redacted human-readable error message from HTTP status and payload."""
    message = payload.get("error")
    if isinstance(message, dict):
        detail = message.get("message")
        if isinstance(detail, str):
            return (
                f"Provider request failed with HTTP {status_code}: "
                f"{_redact_sensitive(detail)}"
            )
    if isinstance(message, str):
        return (
            f"Provider request failed with HTTP {status_code}: "
            f"{_redact_sensitive(message)}"
        )
    return f"Provider request failed with HTTP {status_code}"


def _stream_http_error_urllib(exc: urllib.error.HTTPError) -> LLMError:
    """Classify a urllib streaming ``HTTPError`` and return the mapped error."""
    try:
        raw = _load_json(exc.read())
    except ProviderError:
        raw = {}
    retry_after = _parse_retry_after(
        exc.headers.get("retry-after", "1") if exc.headers else "1"
    )
    return _classify_http_error_return(exc.code, raw, retry_after, cause=exc)


def _classify_http_error_return(
    status: int,
    raw: dict[str, Any],
    retry_after: float,
    *,
    cause: BaseException,
) -> LLMError:
    """Like :func:`_classify_http_error` but returns the error instead of raising."""
    try:
        _classify_http_error(status, raw, retry_after, cause=cause)
    except LLMError as classified:
        return classified
    raise AssertionError("unreachable")  # pragma: no cover


def _raise_httpx_stream_error(resp: Any, *, httpx_mod: Any) -> NoReturn:
    """Classify and raise the error for a failed httpx streaming response."""
    try:
        raw = resp.json()
        if not isinstance(raw, dict):
            raw = {}
    except (ValueError, UnicodeDecodeError):
        raw = {}
    retry_after = _parse_retry_after(resp.headers.get("retry-after", "1"))
    cause = httpx_mod.HTTPStatusError(
        "streaming request failed", request=resp.request, response=resp
    )
    _classify_http_error(resp.status_code, raw, retry_after, cause=cause)
