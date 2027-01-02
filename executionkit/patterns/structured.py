"""Structured-output pattern: JSON extraction with optional repair/validation."""

from __future__ import annotations

import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

from executionkit.cost import CostTracker
from executionkit.engine.json_extraction import extract_json
from executionkit.engine.messages import (
    assistant_message,
    prompt_messages,
    system_message,
    user_message,
)
from executionkit.engine.partial_json import PartialJsonParser
from executionkit.engine.retry import RetryConfig  # noqa: TC001
from executionkit.errors import PatternError
from executionkit.patterns._schema import (
    StructuredValidator as StructuredValidator,
)
from executionkit.patterns._schema import (
    StructuredValue as StructuredValue,
)
from executionkit.patterns._schema import (
    normalize_validation_error as _normalize_validation_error,
)
from executionkit.patterns._schema import resolve_schema
from executionkit.patterns.base import (
    add_usage_on_error,
    checked_complete,
    checked_stream,
)
from executionkit.protocols import LLMProvider, LLMResponse, StreamingProvider
from executionkit.types import (
    PatternResult,
    RoundCompleteEvent,
    StreamEvent,
    StreamingPatternResult,
    StructuredDeltaEvent,
    TerminationReason,
    TextDeltaEvent,
    TextPart,
    TokenUsage,
    _close_stream,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

    from executionkit.observability import TraceCallback
    from executionkit.types import UserPrompt

_T = TypeVar("_T")

_JSON_INSTRUCTION = (
    "Return a valid JSON object or array only. "
    "Do not include markdown fences or extra commentary."
)


def _json_prompt(prompt: UserPrompt) -> UserPrompt:
    if isinstance(prompt, str):
        return f"{_JSON_INSTRUCTION}\n\n{prompt}"
    if isinstance(prompt, (bytes, bytearray)):
        raise TypeError(
            "User prompt cannot be raw bytes; wrap binary data in "
            "ImagePart.from_bytes(), AudioPart.from_bytes(), or "
            "DocumentPart.from_bytes()."
        )
    if not prompt:
        raise ValueError("Multimodal prompt sequence must not be empty")
    return [TextPart(_JSON_INSTRUCTION), *prompt]


def _repair_messages(
    prompt: UserPrompt,
    initial_message: dict[str, Any],
    last_error: str,
    latest_text: str,
    *,
    system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """Build the request that asks the model to correct its last response."""
    prefix = [system_message(system_prompt)] if system_prompt else []
    if isinstance(prompt, str):
        return [
            *prefix,
            user_message(
                "The previous response was not valid structured output.\n"
                f"Error: {last_error}\n\n"
                "Original task:\n"
                f"{prompt}\n\n"
                "Previous response:\n"
                f"{latest_text}\n\n"
                "Return a corrected JSON object or array only."
            ),
        ]
    return [
        *prefix,
        initial_message,
        assistant_message(latest_text),
        user_message(
            "The previous response was not valid structured output.\n"
            f"Error: {last_error}\n\n"
            "Return a corrected JSON object or array only."
        ),
    ]


async def stream_structured(
    provider: StreamingProvider,
    prompt: UserPrompt,
    *,
    schema: type[Any] | Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[Any], str | None | bool] | None = None,
    max_retries: int = 3,
    temperature: float | None = 0.0,
    max_tokens: int | None = 4096,
    max_cost: TokenUsage | None = None,
    trace: TraceCallback | None = None,
    system_prompt: str | None = None,
) -> StreamingPatternResult:
    """Stream partial structured snapshots and a strictly validated final value.

    As text deltas arrive from *provider*, ``stream_structured()`` feeds them into
    the stdlib incremental JSON parser and emits deduplicated
    :class:`~executionkit.types.StructuredDeltaEvent` snapshots with
    ``is_final=False``. Once the stream completes, full JSON extraction, schema
    validation/hydration, and optional custom *validator* checks run on the
    complete text before emitting the final ``StructuredDeltaEvent`` with
    ``is_final=True``.

    When validation fails, up to *max_retries* repair attempts are streamed with
    an incremented ``attempt`` counter so callers can reset progressive UI state.
    If all attempts fail, :exc:`~executionkit.errors.PatternError` is raised with
    accumulated token usage.
    """
    if not isinstance(provider, StreamingProvider):
        raise TypeError(
            "stream_structured() requires a StreamingProvider. "
            f"{type(provider).__name__} does not implement stream()."
        )
    if max_retries < 0:
        raise ValueError(f"max_retries must be >= 0, got {max_retries}")
    if max_tokens is not None and max_tokens < 1:
        raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")

    resolved = resolve_schema(
        schema,
        schema_name=schema_name,
        strict=strict,
        response_format=response_format,
    )

    tracker = CostTracker()
    metadata: dict[str, Any] = {
        "streaming": True,
        "parse_attempts": 0,
        "repair_attempts": 0,
        "validated": False,
        "response_format_sent": resolved.response_format is not None,
        "schema_name": resolved.schema_name,
    }

    call_kwargs: dict[str, Any] = {
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if resolved.response_format is not None:
        call_kwargs["response_format"] = resolved.response_format

    initial_messages = prompt_messages(_json_prompt(prompt), system_prompt)
    initial_message = initial_messages[-1]

    async def _event_stream() -> AsyncIterator[StreamEvent]:
        messages = list(initial_messages)
        last_error = "Structured output could not be produced."

        for attempt_idx in range(max_retries + 1):
            attempt = attempt_idx + 1
            metadata["parse_attempts"] = attempt
            if attempt > 1:
                metadata["repair_attempts"] = attempt - 1

            round_responses: list[LLMResponse] = []
            round_stream = await checked_stream(
                provider,
                messages,
                tracker,
                max_cost,
                None,
                trace,
                response_sink=round_responses,
                **call_kwargs,
            )

            parser = PartialJsonParser()
            last_revision = 0
            chunks: list[str] = []
            try:
                async for chunk in round_stream.text_stream:
                    chunks.append(chunk)
                    yield TextDeltaEvent(delta=chunk, round=attempt)
                    snapshot = parser.feed(chunk)
                    if snapshot is not None:
                        revision = parser.revision
                        if revision != last_revision:
                            last_revision = revision
                            yield StructuredDeltaEvent(
                                value=snapshot,
                                is_final=False,
                                attempt=attempt,
                                round=attempt,
                            )
            finally:
                await _close_stream(round_stream.text_stream)

            streamed_text = "".join(chunks)
            response = (
                round_responses[-1]
                if round_responses
                else LLMResponse(content=streamed_text)
            )
            latest_text = response.content if response.content else streamed_text

            hydrated_value: Any = None
            try:
                raw_value = extract_json(latest_text)
            except ValueError as exc:
                validation_error: str | None = f"JSON parse failed: {exc}"
            else:
                with add_usage_on_error(tracker):
                    hydrated_value, schema_error = resolved.validate_and_hydrate(
                        raw_value
                    )
                    if schema_error is not None:
                        validation_error = schema_error
                    else:
                        validation_error = (
                            None
                            if validator is None
                            else _normalize_validation_error(validator(hydrated_value))
                        )

            if validation_error is None:
                metadata["validated"] = True
                yield StructuredDeltaEvent(
                    value=hydrated_value,
                    is_final=True,
                    attempt=attempt,
                    round=attempt,
                )
                yield RoundCompleteEvent(
                    round=attempt,
                    finish_reason=response.finish_reason,
                    has_tool_calls=False,
                    cost=tracker.to_usage(),
                    termination_reason=TerminationReason.NATURAL,
                )
                return

            last_error = validation_error
            yield RoundCompleteEvent(
                round=attempt,
                finish_reason=response.finish_reason,
                has_tool_calls=False,
                cost=tracker.to_usage(),
                termination_reason=None,
            )

            if attempt_idx == max_retries:
                break

            messages = _repair_messages(
                prompt,
                initial_message,
                last_error,
                latest_text,
                system_prompt=system_prompt,
            )

        raise PatternError(
            last_error,
            cost=tracker.to_usage(),
            metadata=dict(metadata),
        )

    return StreamingPatternResult(
        event_stream=_event_stream(),
        metadata=MappingProxyType(metadata),
        _usage_source=tracker.to_usage,
    )


@overload
async def structured(
    provider: LLMProvider,
    prompt: UserPrompt,
    *,
    schema: type[Any] | Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[Any], str | None | bool] | None = None,
    max_retries: int = 3,
    temperature: float | None = 0.0,
    max_tokens: int | None = 4096,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    trace: TraceCallback | None = None,
    stream: Literal[True],
    system_prompt: str | None = None,
) -> StreamingPatternResult: ...


@overload
async def structured(
    provider: LLMProvider,
    prompt: UserPrompt,
    *,
    schema: type[_T],
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[_T], str | None | bool] | None = None,
    max_retries: int = 3,
    temperature: float | None = 0.0,
    max_tokens: int | None = 4096,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    trace: TraceCallback | None = None,
    stream: Literal[False] = False,
    system_prompt: str | None = None,
) -> PatternResult[_T]: ...


@overload
async def structured(
    provider: LLMProvider,
    prompt: UserPrompt,
    *,
    schema: Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: StructuredValidator | None = None,
    max_retries: int = 3,
    temperature: float | None = 0.0,
    max_tokens: int | None = 4096,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    trace: TraceCallback | None = None,
    stream: Literal[False] = False,
    system_prompt: str | None = None,
) -> PatternResult[StructuredValue]: ...


@overload
async def structured(
    provider: LLMProvider,
    prompt: UserPrompt,
    *,
    schema: type[Any] | Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[Any], str | None | bool] | None = None,
    max_retries: int = 3,
    temperature: float | None = 0.0,
    max_tokens: int | None = 4096,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    trace: TraceCallback | None = None,
    stream: bool,
    system_prompt: str | None = None,
) -> PatternResult[Any] | StreamingPatternResult: ...


async def structured(
    provider: LLMProvider,
    prompt: UserPrompt,
    *,
    schema: type[Any] | Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[Any], str | None | bool] | None = None,
    max_retries: int = 3,
    temperature: float | None = 0.0,
    max_tokens: int | None = 4096,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    trace: TraceCallback | None = None,
    stream: bool = False,
    system_prompt: str | None = None,
) -> PatternResult[Any] | StreamingPatternResult:
    """Request structured JSON output, validate it, and optionally repair failures.

    When *schema* is supplied (a stdlib ``dataclass``, ``TypedDict``, duck-typed
    Pydantic v2 model class, or raw JSON Schema dict), ``structured()`` builds an
    OpenAI-compatible ``response_format`` payload (unless overridden via
    *response_format* or disabled with ``response_format=False``), validates the
    decoded JSON, and hydrates typed ``dataclass`` / Pydantic model instances.

    Pass ``stream=True`` with a :class:`~executionkit.protocols.StreamingProvider`
    to return a :class:`~executionkit.types.StreamingPatternResult` that emits
    progressive :class:`~executionkit.types.StructuredDeltaEvent` snapshots via
    ``result.structured_stream`` or ``result.event_stream`` (delegating to
    :func:`stream_structured`). Passing ``stream=True`` with a non-streaming
    provider raises :exc:`TypeError`.

    Validators should return ``None``, ``True``, or ``""`` for success. Any
    other value is treated as a validation failure and included in the repair
    prompt. When *schema* is also supplied, *validator* runs after schema
    validation and receives the validated/hydrated value. ``max_retries=0`` is
    supported and means "make one parse attempt with no repair call".
    """
    if stream:
        if not isinstance(provider, StreamingProvider):
            raise TypeError(
                "structured(stream=True) requires a StreamingProvider. "
                f"{type(provider).__name__} does not implement stream()."
            )
        if retry is not None:
            logging.getLogger(__name__).warning(
                "retry is not supported for streaming and will be ignored "
                "(a partial stream cannot be replayed)."
            )
        return await stream_structured(
            provider,
            prompt,
            schema=schema,
            schema_name=schema_name,
            strict=strict,
            response_format=response_format,
            validator=validator,
            max_retries=max_retries,
            temperature=temperature,
            max_tokens=max_tokens,
            max_cost=max_cost,
            trace=trace,
            system_prompt=system_prompt,
        )
    if max_retries < 0:
        raise ValueError(f"max_retries must be >= 0, got {max_retries}")
    if max_tokens is not None and max_tokens < 1:
        raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")

    resolved = resolve_schema(
        schema,
        schema_name=schema_name,
        strict=strict,
        response_format=response_format,
    )

    tracker = CostTracker()
    metadata: dict[str, Any] = {
        "parse_attempts": 0,
        "repair_attempts": 0,
        "validated": validator is None and schema is None,
        "response_format_sent": resolved.response_format is not None,
        "schema_name": resolved.schema_name,
    }

    call_kwargs: dict[str, Any] = {
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if resolved.response_format is not None:
        call_kwargs["response_format"] = resolved.response_format

    initial_messages = prompt_messages(_json_prompt(prompt), system_prompt)
    initial_message = initial_messages[-1]
    response = await checked_complete(
        provider,
        initial_messages,
        tracker,
        max_cost,
        retry,
        trace,
        **call_kwargs,
    )
    latest_text = response.content
    last_error = "Structured output could not be produced."

    for attempt in range(max_retries + 1):
        metadata["parse_attempts"] = attempt + 1
        try:
            raw_value = extract_json(latest_text)
        except ValueError as exc:
            last_error = f"JSON parse failed: {exc}"
        else:
            with add_usage_on_error(tracker):
                hydrated_value, schema_error = resolved.validate_and_hydrate(raw_value)
                if schema_error is not None:
                    validation_error: str | None = schema_error
                else:
                    validation_error = (
                        None
                        if validator is None
                        else _normalize_validation_error(validator(hydrated_value))
                    )
            if validation_error is None:
                metadata["validated"] = True
                return PatternResult(
                    value=hydrated_value,
                    cost=tracker.to_usage(),
                    metadata=MappingProxyType(dict(metadata)),
                )
            last_error = validation_error

        if attempt == max_retries:
            break

        metadata["repair_attempts"] += 1
        repair_response = await checked_complete(
            provider,
            _repair_messages(
                prompt,
                initial_message,
                last_error,
                latest_text,
                system_prompt=system_prompt,
            ),
            tracker,
            max_cost,
            retry,
            trace,
            **call_kwargs,
        )
        latest_text = repair_response.content

    raise PatternError(last_error, cost=tracker.to_usage())
