"""Private Server-Sent Events (SSE) framing and incremental delta decoding."""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from executionkit.errors import ProviderError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_TResponse = TypeVar("_TResponse")

# SSE framing tokens for OpenAI-compatible streaming responses.
_SSE_DATA_PREFIX: str = "data:"
_SSE_DONE_SENTINEL: str = "[DONE]"


def _parse_sse_line(line: str) -> dict[str, Any] | None:
    """Decode one SSE ``data:`` line into a JSON object.

    Returns ``None`` for blank lines, non-``data:`` lines (e.g. ``event:`` or
    SSE comments), and the terminal ``[DONE]`` sentinel.  Raises
    :exc:`ProviderError` if a data payload is present but not a JSON object.
    """
    stripped = line.strip()
    if not stripped or not stripped.startswith(_SSE_DATA_PREFIX):
        return None
    data = stripped[len(_SSE_DATA_PREFIX) :].strip()
    if not data or data == _SSE_DONE_SENTINEL:
        return None
    try:
        chunk = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ProviderError("Provider returned a non-JSON SSE data frame") from exc
    if not isinstance(chunk, dict):
        raise ProviderError("Provider SSE data frame was not a JSON object")
    return chunk


def _extract_stream_delta(chunk: dict[str, Any]) -> str | None:
    """Return ``choices[0].delta.content`` from an SSE chunk, or ``None``."""
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return None
    content = delta.get("content")
    return content if isinstance(content, str) else None


def extract_usage_payload(
    chunk: dict[str, Any],
) -> MappingProxyType[str, Any] | None:
    """Extract a read-only ``usage`` mapping from an SSE chunk, if present."""
    usage = chunk.get("usage")
    if not isinstance(usage, dict):
        return None
    return MappingProxyType(dict(usage))


async def iter_sse_deltas(
    raw_lines: AsyncIterator[str],
    *,
    build_response: Callable[[str, MappingProxyType[str, Any], Any], _TResponse],
    final_sink: list[_TResponse],
    model_sink: list[str] | None = None,
) -> AsyncIterator[str]:
    """Decode raw SSE lines, yield incremental text deltas, and record final usage.

    Appends a single synthesized response carrying accumulated content and any
    terminal usage frame to *final_sink* once *raw_lines* drains cleanly. The
    model that the frames name, if any, is kept in *model_sink*.
    """
    parts: list[str] = []
    final: _TResponse | None = None
    async for line in raw_lines:
        chunk = _parse_sse_line(line)
        if chunk is None:
            continue
        model = chunk.get("model")
        if model_sink is not None and isinstance(model, str):
            model_sink[:] = [model]
        delta = _extract_stream_delta(chunk)
        if delta is not None:
            parts.append(delta)
            yield delta
        usage = extract_usage_payload(chunk)
        if usage is not None:
            final = build_response("".join(parts), usage, chunk)
    if final is None:
        final = build_response("".join(parts), MappingProxyType({}), None)
    final_sink.append(final)
