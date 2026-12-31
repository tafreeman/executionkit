"""Private Server-Sent Events (SSE) framing and incremental delta decoding."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar

from executionkit.errors import ProviderError
from executionkit.protocols import _mark_stream_committed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_TResponse = TypeVar("_TResponse")

# SSE framing tokens for OpenAI-compatible streaming responses.
_SSE_DATA_PREFIX: str = "data:"
_SSE_DONE_SENTINEL: str = "[DONE]"


@dataclass(slots=True)
class _ToolCallAccumulator:
    """Accumulates streamed fragments for a single tool-call index."""

    id: str = ""
    name_parts: list[str] = field(default_factory=list)
    arg_parts: list[str] = field(default_factory=list)
    has_arguments: bool = False

    def to_raw_dict(self) -> dict[str, Any]:
        """Materialize a raw OpenAI-format tool-call dict for ``_parse_tool_calls``."""
        return {
            "id": self.id,
            "function": {
                "name": "".join(self.name_parts),
                "arguments": "".join(self.arg_parts) if self.has_arguments else None,
            },
        }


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


def _first_choice_obj(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """Return ``choices[0]`` if it is a dict, else ``None``."""
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    return first if isinstance(first, dict) else None


def _extract_stream_delta(chunk: dict[str, Any]) -> str | None:
    """Return ``choices[0].delta.content`` from an SSE chunk, or ``None``."""
    first = _first_choice_obj(chunk)
    if first is None:
        return None
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return None
    content = delta.get("content")
    return content if isinstance(content, str) else None


def _extract_finish_reason(chunk: dict[str, Any]) -> str | None:
    """Return ``choices[0].finish_reason`` from an SSE chunk when present."""
    first = _first_choice_obj(chunk)
    if first is None:
        return None
    reason = first.get("finish_reason")
    return reason if isinstance(reason, str) and reason else None


def _accumulate_tool_call_deltas(
    chunk: dict[str, Any],
    accumulators: dict[int, _ToolCallAccumulator],
) -> bool:
    """Merge ``choices[0].delta.tool_calls`` fragments into *accumulators*.

    Returns ``True`` when at least one tool-call delta fragment was processed.
    Raises :exc:`ProviderError` if ``tool_calls`` or any fragment is malformed.
    """
    first = _first_choice_obj(chunk)
    if first is None:
        return False
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return False
    raw_tool_calls = delta.get("tool_calls")
    if raw_tool_calls is None:
        return False
    if not isinstance(raw_tool_calls, list):
        raise ProviderError("Streamed delta.tool_calls payload was not a list")
    if not raw_tool_calls:
        return False

    for raw_tc in raw_tool_calls:
        if not isinstance(raw_tc, dict):
            raise ProviderError("Streamed delta tool_call entry was not an object")
        index = raw_tc.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise ProviderError(
                "Streamed delta tool_call index must be a non-negative integer"
            )
        acc = accumulators.get(index)
        if acc is None:
            acc = _ToolCallAccumulator()
            accumulators[index] = acc

        tc_id = raw_tc.get("id")
        if tc_id is not None:
            if not isinstance(tc_id, str):
                raise ProviderError("Streamed delta tool_call.id must be a string")
            if tc_id and not acc.id:
                acc.id = tc_id

        function = raw_tc.get("function")
        if function is not None:
            if not isinstance(function, dict):
                raise ProviderError(
                    "Streamed delta tool_call.function payload was not an object"
                )
            name = function.get("name")
            if name is not None:
                if not isinstance(name, str):
                    raise ProviderError(
                        "Streamed delta tool_call.function.name must be a string"
                    )
                if name:
                    acc.name_parts.append(name)
            arguments = function.get("arguments")
            if arguments is not None:
                if not isinstance(arguments, str):
                    raise ProviderError(
                        "Streamed delta tool_call.function.arguments must be a string"
                    )
                acc.has_arguments = True
                acc.arg_parts.append(arguments)
    return True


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
    build_response: Callable[
        [str, MappingProxyType[str, Any], Any, list[dict[str, Any]], str],
        _TResponse,
    ],
    final_sink: list[_TResponse],
    model_sink: list[str] | None = None,
) -> AsyncIterator[str]:
    """Decode raw SSE lines, yield incremental text deltas, and record final usage.

    Reassembles index-keyed ``choices[0].delta.tool_calls`` fragments and
    captures ``choices[0].finish_reason``.  Appends a single synthesized
    response carrying accumulated content, reassembled tool calls, finish
    reason, and any terminal usage frame to *final_sink* once *raw_lines*
    drains cleanly.  The model that the frames name, if any, is kept in
    *model_sink*.
    """
    parts: list[str] = []
    tool_accumulators: dict[int, _ToolCallAccumulator] = {}
    finish_reason: str = "stop"
    usage_payload: MappingProxyType[str, Any] = MappingProxyType({})
    raw_final: Any = None

    async for line in raw_lines:
        chunk = _parse_sse_line(line)
        if chunk is None:
            continue
        model = chunk.get("model")
        if model_sink is not None and isinstance(model, str):
            model_sink[:] = [model]
        if _accumulate_tool_call_deltas(chunk, tool_accumulators):
            _mark_stream_committed()
        reason = _extract_finish_reason(chunk)
        if reason is not None:
            finish_reason = reason
        delta = _extract_stream_delta(chunk)
        if delta is not None:
            parts.append(delta)
            yield delta
        usage = extract_usage_payload(chunk)
        if usage is not None:
            usage_payload = usage
            raw_final = chunk

    raw_tool_calls = [
        tool_accumulators[idx].to_raw_dict() for idx in sorted(tool_accumulators)
    ]
    final = build_response(
        "".join(parts),
        usage_payload,
        raw_final,
        raw_tool_calls,
        finish_reason,
    )
    final_sink.append(final)
