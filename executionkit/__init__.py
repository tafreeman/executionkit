"""LLM call patterns, tool loops, and small execution helpers."""

from __future__ import annotations

import asyncio
import importlib
import warnings
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

from executionkit._mock import MockProvider
from executionkit.approval import (
    ApprovalDecision,
    ApprovalDeniedError,
    ApprovalGate,
    ApprovalRequest,
    ApprovalTimeoutError,
)
from executionkit.claude_sdk import ClaudeAgentProvider
from executionkit.compose import PatternStep, pipe
from executionkit.cost import CostTracker, estimate_cost
from executionkit.engine.convergence import ConvergenceDetector
from executionkit.engine.json_extraction import extract_json
from executionkit.engine.partial_json import parse_partial_json
from executionkit.engine.rate_bucket import TokenBucket
from executionkit.engine.retry import DEFAULT_RETRY, RetryConfig
from executionkit.evals import (
    ConversationScript,
    EvalCase,
    EvalReport,
    EvalResult,
    Turn,
    live_provider_from_env,
    run_conversation_script,
    run_eval_suite,
)
from executionkit.kit import Kit
from executionkit.observability import TraceCallback, TraceEvent, emit_trace
from executionkit.patterns.base import (
    checked_complete,
    checked_stream,
    validate_score,
)
from executionkit.patterns.consensus import consensus
from executionkit.patterns.map_reduce import map_reduce
from executionkit.patterns.react_loop import react_loop, stream_react_loop
from executionkit.patterns.refine_loop import refine_loop
from executionkit.patterns.structured import stream_structured, structured
from executionkit.planning import Plan, PlanResult, PlanStep
from executionkit.provider import (
    BudgetExhaustedError,
    ConsensusFailedError,
    ExecutionKitError,
    LLMError,
    LLMProvider,
    LLMResponse,
    MaxIterationsError,
    PatternError,
    PermanentError,
    Provider,
    ProviderError,
    RateLimitError,
    StreamingProvider,
    ToolCall,
    ToolCallingProvider,
)
from executionkit.routing import FallbackProvider, Router, RouteRule
from executionkit.telemetry import CallRecord, TraceCollector
from executionkit.types import (
    AudioPart,
    CheckpointCallback,
    ContentPart,
    DocumentPart,
    Evaluator,
    ImagePart,
    PatternResult,
    RoundCompleteEvent,
    RunContext,
    StreamEvent,
    StreamingPatternResult,
    StructuredDeltaEvent,
    TerminationReason,
    TextDeltaEvent,
    TextPart,
    TokenUsage,
    Tool,
    ToolCallEvent,
    ToolResultEvent,
    UserPrompt,
    VotingStrategy,
    tool,
)
from executionkit.workflow import Step, Workflow, WorkflowCheckpoint, WorkflowResult

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Mapping, Sequence

    from executionkit.patterns.structured import StructuredValidator, StructuredValue

__version__ = "0.5.0"

__all__ = [
    "DEFAULT_RETRY",
    "ApprovalDecision",
    "ApprovalDeniedError",
    "ApprovalGate",
    "ApprovalRequest",
    "ApprovalTimeoutError",
    "AudioPart",
    "BudgetExhaustedError",
    "CallRecord",
    "CheckpointCallback",
    "ClaudeAgentProvider",
    "ConsensusFailedError",
    "ContentPart",
    "ConvergenceDetector",
    "ConversationScript",
    "CostTracker",
    "DocumentPart",
    "EvalCase",
    "EvalReport",
    "EvalResult",
    "Evaluator",
    "ExecutionKitError",
    "FallbackProvider",
    "ImagePart",
    "Kit",
    "LLMError",
    "LLMProvider",
    "LLMResponse",
    "MaxIterationsError",
    "MockProvider",
    "PatternError",
    "PatternResult",
    "PatternStep",
    "PermanentError",
    "Plan",
    "PlanResult",
    "PlanStep",
    "Provider",
    "ProviderError",
    "RateLimitError",
    "RetryConfig",
    "RoundCompleteEvent",
    "RouteRule",
    "Router",
    "RunContext",
    "Step",
    "StreamEvent",
    "StreamingPatternResult",
    "StreamingProvider",
    "StructuredDeltaEvent",
    "TerminationReason",
    "TextDeltaEvent",
    "TextPart",
    "TokenBucket",
    "TokenUsage",
    "Tool",
    "ToolCall",
    "ToolCallEvent",
    "ToolCallingProvider",
    "ToolResultEvent",
    "TraceCallback",
    "TraceCollector",
    "TraceEvent",
    "Turn",
    "UserPrompt",
    "VotingStrategy",
    "Workflow",
    "WorkflowCheckpoint",
    "WorkflowResult",
    "__version__",
    "checked_complete",
    "checked_stream",
    "consensus",
    "consensus_sync",
    "emit_trace",
    "estimate_cost",
    "extract_json",
    "live_provider_from_env",
    "map_reduce",
    "map_reduce_sync",
    "parse_partial_json",
    "pipe",
    "pipe_sync",
    "react_loop",
    "react_loop_sync",
    "refine_loop",
    "refine_loop_sync",
    "run_conversation_script",
    "run_eval_suite",
    "stream_react_loop",
    "stream_structured",
    "structured",
    "structured_sync",
    "tool",
    "validate_score",
]


# ---------------------------------------------------------------------------
# Sync wrapper helper
# ---------------------------------------------------------------------------


_T = TypeVar("_T")


def _run_sync(coro: Coroutine[Any, Any, _T]) -> _T:
    """Run a coroutine synchronously, raising a helpful error in async contexts."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        # The caller built *coro* eagerly (it is an argument), so close it
        # before raising — otherwise it is garbage-collected un-awaited and
        # emits a spurious "coroutine was never awaited" RuntimeWarning.
        coro.close()
        raise RuntimeError(
            "Cannot use sync wrappers inside an async context (e.g., Jupyter). "
            "Use 'await' instead, or install nest_asyncio and call "
            "nest_asyncio.apply()."
        )
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Sync wrappers
# ---------------------------------------------------------------------------


def consensus_sync(
    provider: LLMProvider, prompt: UserPrompt, **kwargs: Any
) -> PatternResult[str]:
    """Synchronous wrapper for :func:`consensus`."""
    return _run_sync(consensus(provider, prompt, **kwargs))


def refine_loop_sync(
    provider: LLMProvider, prompt: UserPrompt, **kwargs: Any
) -> PatternResult[str]:
    """Synchronous wrapper for :func:`refine_loop`."""
    return _run_sync(refine_loop(provider, prompt, **kwargs))


@overload
def react_loop_sync(
    provider: ToolCallingProvider,
    prompt: UserPrompt,
    tools: Sequence[Tool] = (),
    *,
    schema: type[_T],
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[_T], str | None | bool] | None = None,
    max_output_retries: int = ...,
    **kwargs: Any,
) -> PatternResult[_T]: ...


@overload
def react_loop_sync(
    provider: ToolCallingProvider,
    prompt: UserPrompt,
    tools: Sequence[Tool] = (),
    *,
    schema: Mapping[str, Any],
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: StructuredValidator | None = None,
    max_output_retries: int = ...,
    **kwargs: Any,
) -> PatternResult[StructuredValue]: ...


@overload
def react_loop_sync(
    provider: ToolCallingProvider,
    prompt: UserPrompt,
    tools: Sequence[Tool] = (),
    *,
    schema: None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: StructuredValidator,
    max_output_retries: int = ...,
    **kwargs: Any,
) -> PatternResult[StructuredValue]: ...


@overload
def react_loop_sync(
    provider: ToolCallingProvider,
    prompt: UserPrompt,
    tools: Sequence[Tool] = (),
    *,
    schema: None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: None = None,
    max_output_retries: int = ...,
    **kwargs: Any,
) -> PatternResult[str]: ...


def react_loop_sync(
    provider: ToolCallingProvider,
    prompt: UserPrompt,
    tools: Sequence[Tool] = (),
    **kwargs: Any,
) -> PatternResult[Any]:
    """Synchronous wrapper for :func:`react_loop`."""
    return _run_sync(react_loop(provider, prompt, tools, **kwargs))


def pipe_sync(
    provider: LLMProvider, prompt: str, *steps: Any, **kwargs: Any
) -> PatternResult[Any]:
    """Synchronous wrapper for :func:`pipe`."""
    return _run_sync(pipe(provider, prompt, *steps, **kwargs))


@overload
def structured_sync(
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
    system_prompt: str | None = None,
) -> PatternResult[_T]: ...


@overload
def structured_sync(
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
    system_prompt: str | None = None,
) -> PatternResult[StructuredValue]: ...


def structured_sync(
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
) -> PatternResult[Any]:
    """Synchronous wrapper for :func:`structured`."""
    if stream:
        raise ValueError(
            "stream=True is not supported for structured_sync; "
            "use async structured(..., stream=True) or stream_structured()."
        )
    return cast(
        "PatternResult[Any]",
        _run_sync(
            structured(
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
                retry=retry,
                trace=trace,
                stream=False,
                system_prompt=system_prompt,
            )
        ),
    )


def map_reduce_sync(
    provider: LLMProvider,
    inputs: Sequence[str],
    **kwargs: Any,
) -> PatternResult[str]:
    """Synchronous wrapper for :func:`map_reduce`."""
    return _run_sync(map_reduce(provider, inputs, **kwargs))


_DEPRECATED_BATCH_EXPORTS: frozenset[str] = frozenset(
    {"AnthropicBatchClient", "consensus_batch", "map_batch"}
)


def __getattr__(name: str) -> Any:
    """Lazily resolve deprecated top-level batch exports (PEP 562)."""
    if name in _DEPRECATED_BATCH_EXPORTS:
        warnings.warn(
            f"Importing {name!r} from 'executionkit' is deprecated and will be "
            f"removed in 0.6.0; import from 'executionkit.batches' instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        batches_mod = importlib.import_module("executionkit.batches")
        return getattr(batches_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
