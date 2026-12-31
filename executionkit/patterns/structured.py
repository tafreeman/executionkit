"""Structured-output pattern: JSON extraction with optional repair/validation."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, overload

from executionkit.cost import CostTracker
from executionkit.engine.json_extraction import extract_json
from executionkit.engine.messages import assistant_message, user_message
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
from executionkit.patterns.base import add_usage_on_error, checked_complete
from executionkit.protocols import LLMProvider  # noqa: TC001
from executionkit.types import PatternResult, TextPart, TokenUsage

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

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
    stream: bool = False,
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
    stream: bool = False,
) -> PatternResult[StructuredValue]: ...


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
) -> PatternResult[Any]:
    """Request structured JSON output, validate it, and optionally repair failures.

    When *schema* is supplied (a stdlib ``dataclass``, ``TypedDict``, duck-typed
    Pydantic v2 model class, or raw JSON Schema dict), ``structured()`` builds an
    OpenAI-compatible ``response_format`` payload (unless overridden via
    *response_format* or disabled with ``response_format=False``), validates the
    decoded JSON, and hydrates typed ``dataclass`` / Pydantic model instances.

    Validators should return ``None``, ``True``, or ``""`` for success. Any
    other value is treated as a validation failure and included in the repair
    prompt. When *schema* is also supplied, *validator* runs after schema
    validation and receives the validated/hydrated value. ``max_retries=0`` is
    supported and means "make one parse attempt with no repair call".
    """
    if stream:
        raise ValueError(
            "stream=True is not supported for structured: this pattern "
            "aggregates intermediate results before returning."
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

    initial_message = user_message(_json_prompt(prompt))
    response = await checked_complete(
        provider,
        [initial_message],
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
        if isinstance(prompt, str):
            repair_messages: list[dict[str, Any]] = [
                user_message(
                    "The previous response was not valid structured output.\n"
                    f"Error: {last_error}\n\n"
                    "Original task:\n"
                    f"{prompt}\n\n"
                    "Previous response:\n"
                    f"{latest_text}\n\n"
                    "Return a corrected JSON object or array only."
                )
            ]
        else:
            repair_messages = [
                initial_message,
                assistant_message(latest_text),
                user_message(
                    "The previous response was not valid structured output.\n"
                    f"Error: {last_error}\n\n"
                    "Return a corrected JSON object or array only."
                ),
            ]
        repair_response = await checked_complete(
            provider,
            repair_messages,
            tracker,
            max_cost,
            retry,
            trace,
            **call_kwargs,
        )
        latest_text = repair_response.content

    raise PatternError(last_error, cost=tracker.to_usage())
