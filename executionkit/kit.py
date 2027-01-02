"""Kit: a session wrapper that holds a provider and tracks cumulative usage."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

from executionkit._constants import DEFAULT_MAX_TOKENS
from executionkit.compose import pipe
from executionkit.cost import CostTracker
from executionkit.engine.messages import prompt_messages, user_message
from executionkit.errors import ExecutionKitError, error_cost
from executionkit.patterns.base import checked_stream
from executionkit.patterns.consensus import consensus
from executionkit.patterns.map_reduce import map_reduce
from executionkit.patterns.react_loop import react_loop, stream_react_loop
from executionkit.patterns.refine_loop import refine_loop
from executionkit.patterns.structured import stream_structured, structured
from executionkit.provider import (
    LLMProvider,
    StreamingProvider,
    ToolCallingProvider,
    _provider_supports_tools,
)
from executionkit.types import (
    PatternResult,
    StreamEvent,
    StreamingPatternResult,
    TokenUsage,
    Tool,
    _close_stream,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
    from types import TracebackType

    from executionkit.engine.rate_bucket import TokenBucket
    from executionkit.observability import TraceCallback
    from executionkit.patterns._schema import StructuredValidator, StructuredValue
    from executionkit.types import UserPrompt

_T = TypeVar("_T")


_STREAM_CONSENSUS_TEMPERATURE = 0.9
_STREAM_REACT_TEMPERATURE = 0.3


class Kit:
    """Session that holds a :class:`~executionkit.provider.Provider` and
    tracks cumulative token usage across all pattern calls.

    Args:
        provider: The LLM provider to use for all calls.
        system_prompt: Optional default system instruction applied to all
            pattern methods on this Kit unless overridden per call (pass
            ``system_prompt=""`` on a call to suppress the Kit default).
        track_cost: When ``True`` (default), accumulate usage in an internal
            :class:`~executionkit.cost.CostTracker`.  Set to ``False`` to
            disable tracking (e.g. in hot paths or tests).
        messages: Optional seed conversation (OpenAI-format message dicts) for
            multi-turn use via :meth:`turn`. Copied on construction.
        rate_limiter: Optional :class:`~executionkit.engine.rate_bucket.TokenBucket`.
            When provided, every pattern dispatch first awaits one token, pacing
            calls to a sustained rate (and honouring any ``Retry-After`` penalty).
            Defaults to ``None`` (unlimited).

    Conversation state:
        :attr:`messages` holds the running transcript across :meth:`turn` calls.
        The single-shot pattern methods (:meth:`react`, :meth:`consensus`, …) do
        not read or write it — use :meth:`turn` for stateful conversations.
    """

    def __init__(
        self,
        provider: LLMProvider,
        *,
        system_prompt: str | None = None,
        track_cost: bool = True,
        messages: Sequence[dict[str, Any]] | None = None,
        rate_limiter: TokenBucket | None = None,
    ) -> None:
        self.provider = provider
        self.system_prompt: str | None = system_prompt
        self._tracker: CostTracker | None = CostTracker() if track_cost else None
        self.messages: list[dict[str, Any]] = list(messages) if messages else []
        self._rate_limiter = rate_limiter

    def _resolve_system_prompt(self, system_prompt: str | None) -> str | None:
        """Return *system_prompt* when set, else fall back to ``self.system_prompt``."""
        return self.system_prompt if system_prompt is None else system_prompt

    def _with_system_prompt(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Return *kwargs* with this Kit's default ``system_prompt`` applied."""
        resolved = self._resolve_system_prompt(kwargs.get("system_prompt"))
        if resolved is None:
            return kwargs
        return {**kwargs, "system_prompt": resolved}

    @property
    def usage(self) -> TokenUsage:
        """Cumulative token usage across all calls made through this Kit."""
        return self._tracker.to_usage() if self._tracker is not None else TokenUsage()

    def _record(self, cost: TokenUsage) -> None:
        """Add *cost* to the internal tracker (no-op when tracking disabled)."""
        if self._tracker is not None:
            self._tracker.add_usage(cost)

    async def _acquire_rate_limit(self) -> None:
        """Await one rate-limit token (no-op when no limiter is configured)."""
        if self._rate_limiter is not None:
            await self._rate_limiter.acquire()

    async def _run_tracked(
        self, coro: Awaitable[PatternResult[Any]]
    ) -> PatternResult[Any]:
        """Await *coro*, recording its cost on success or failure.

        ExecutionKit pattern errors (e.g. ``BudgetExhaustedError``,
        ``MaxIterationsError``) carry the partial ``cost`` accrued before they
        were raised. Recording it here keeps :attr:`usage` honest even when a
        pattern aborts, instead of silently dropping the spend. The same applies
        to the ``ExceptionGroup`` raised when concurrent calls fail differently.

        Every dispatch funnels through here, so the rate limiter (if any) is
        awaited first — pacing all of consensus/refine/react/turn/map_reduce/pipe
        through a single chokepoint.
        """
        await self._acquire_rate_limit()
        try:
            result = await coro
        except (ExecutionKitError, ExceptionGroup) as exc:
            self._record(error_cost(exc))
            raise
        self._record(result.cost)
        return result

    async def consensus(self, prompt: UserPrompt, **kwargs: Any) -> PatternResult[str]:
        """Run the :func:`~executionkit.patterns.consensus.consensus` pattern.

        All keyword arguments are forwarded unchanged to :func:`consensus`.
        """
        return await self._run_tracked(
            consensus(self.provider, prompt, **self._with_system_prompt(kwargs))
        )

    async def refine(self, prompt: UserPrompt, **kwargs: Any) -> PatternResult[str]:
        """Run the :func:`~executionkit.patterns.refine_loop.refine_loop` pattern.

        All keyword arguments are forwarded unchanged to :func:`refine_loop`.
        """
        return await self._run_tracked(
            refine_loop(self.provider, prompt, **self._with_system_prompt(kwargs))
        )

    @overload
    async def react(
        self,
        prompt: UserPrompt,
        tools: Sequence[Tool],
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
    async def react(
        self,
        prompt: UserPrompt,
        tools: Sequence[Tool],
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
    async def react(
        self,
        prompt: UserPrompt,
        tools: Sequence[Tool],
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
    async def react(
        self,
        prompt: UserPrompt,
        tools: Sequence[Tool],
        *,
        schema: None = None,
        schema_name: str | None = None,
        strict: bool = True,
        response_format: Mapping[str, Any] | Literal[False] | None = None,
        validator: None = None,
        max_output_retries: int = ...,
        **kwargs: Any,
    ) -> PatternResult[str]: ...

    async def react(
        self, prompt: UserPrompt, tools: Sequence[Tool], **kwargs: Any
    ) -> PatternResult[Any]:
        """Run the :func:`~executionkit.patterns.react_loop.react_loop` pattern.

        All keyword arguments are forwarded unchanged to :func:`react_loop`.
        The provider must satisfy :class:`~executionkit.provider.ToolCallingProvider`;
        a :exc:`TypeError` is raised if it does not.
        """
        provider = self.provider
        if not _provider_supports_tools(provider):
            msg = (
                f"react() requires a ToolCallingProvider; "
                f"{type(provider).__name__} does not support tool calling."
            )
            raise TypeError(msg)
        # _provider_supports_tools verified isinstance + supports_tools=True;
        # cast is safe here because mypy cannot narrow through the helper.
        tool_provider = cast("ToolCallingProvider", provider)
        return await self._run_tracked(
            react_loop(tool_provider, prompt, tools, **self._with_system_prompt(kwargs))
        )

    @overload
    async def turn(
        self,
        user_text: UserPrompt,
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
    async def turn(
        self,
        user_text: UserPrompt,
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
    async def turn(
        self,
        user_text: UserPrompt,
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
    async def turn(
        self,
        user_text: UserPrompt,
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

    async def turn(
        self,
        user_text: UserPrompt,
        tools: Sequence[Tool] = (),
        **kwargs: Any,
    ) -> PatternResult[Any]:
        """Run one conversational turn, carrying history across calls.

        Appends *user_text* to :attr:`messages`, runs
        :func:`~executionkit.patterns.react_loop.react_loop` over the full
        history, then replaces :attr:`messages` with the returned transcript so
        the next ``turn`` continues the conversation. Cost folds into
        :attr:`usage`, exactly like :meth:`react`.

        The provider must satisfy
        :class:`~executionkit.provider.ToolCallingProvider`; a :exc:`TypeError`
        is raised otherwise. If the turn fails (e.g. budget exhausted),
        :attr:`messages` is left unchanged so the turn can be retried.

        All other keyword arguments are forwarded unchanged to ``react_loop``.
        """
        provider = self.provider
        if not _provider_supports_tools(provider):
            msg = (
                f"turn() requires a ToolCallingProvider; "
                f"{type(provider).__name__} does not support tool calling."
            )
            raise TypeError(msg)
        tool_provider = cast("ToolCallingProvider", provider)
        # Build the next history without mutating self.messages until the call
        # succeeds, so a failed turn does not leave a dangling user message.
        history = [*self.messages, user_message(user_text)]
        result = await self._run_tracked(
            react_loop(
                tool_provider,
                tools=tools,
                messages=history,
                **self._with_system_prompt(kwargs),
            )
        )
        transcript = result.metadata.get("messages")
        self.messages = list(transcript) if transcript is not None else history
        return result

    @overload
    async def structured(
        self,
        prompt: UserPrompt,
        *,
        schema: type[Any] | Mapping[str, Any] | None = None,
        schema_name: str | None = None,
        strict: bool = True,
        response_format: Mapping[str, Any] | Literal[False] | None = None,
        validator: Callable[[Any], str | None | bool] | None = None,
        stream: Literal[True],
        **kwargs: Any,
    ) -> StreamingPatternResult: ...

    @overload
    async def structured(
        self,
        prompt: UserPrompt,
        *,
        schema: type[_T],
        schema_name: str | None = None,
        strict: bool = True,
        response_format: Mapping[str, Any] | Literal[False] | None = None,
        validator: Callable[[_T], str | None | bool] | None = None,
        stream: Literal[False] = False,
        **kwargs: Any,
    ) -> PatternResult[_T]: ...

    @overload
    async def structured(
        self,
        prompt: UserPrompt,
        *,
        schema: Mapping[str, Any] | None = None,
        schema_name: str | None = None,
        strict: bool = True,
        response_format: Mapping[str, Any] | Literal[False] | None = None,
        validator: StructuredValidator | None = None,
        stream: Literal[False] = False,
        **kwargs: Any,
    ) -> PatternResult[StructuredValue]: ...

    @overload
    async def structured(
        self,
        prompt: UserPrompt,
        *,
        schema: type[Any] | Mapping[str, Any] | None = None,
        schema_name: str | None = None,
        strict: bool = True,
        response_format: Mapping[str, Any] | Literal[False] | None = None,
        validator: Callable[[Any], str | None | bool] | None = None,
        stream: bool,
        **kwargs: Any,
    ) -> PatternResult[Any] | StreamingPatternResult: ...

    async def structured(
        self, prompt: UserPrompt, **kwargs: Any
    ) -> PatternResult[Any] | StreamingPatternResult:
        """Run the :func:`~executionkit.patterns.structured.structured` pattern.

        All keyword arguments are forwarded unchanged to :func:`structured`.
        When ``stream=True``, delegates to :meth:`stream_structured` and folds
        usage into :attr:`usage` as attempts complete.
        """
        if kwargs.get("stream"):
            stream_kwargs = dict(kwargs)
            stream_kwargs.pop("stream", None)
            if stream_kwargs.pop("retry", None) is not None:
                logging.getLogger(__name__).warning(
                    "retry is not supported for streaming and will be ignored "
                    "(a partial stream cannot be replayed)."
                )
            return await self.stream_structured(prompt, **stream_kwargs)
        return await self._run_tracked(
            structured(self.provider, prompt, **self._with_system_prompt(kwargs))
        )

    def _fold_event_stream(
        self, result: StreamingPatternResult
    ) -> StreamingPatternResult:
        """Wrap *result*'s event stream so usage deltas fold into ``self.usage``."""
        inner = result.event_stream
        usage_source = result._usage_source
        recorded = TokenUsage()

        def _flush_usage() -> None:
            nonlocal recorded
            current = usage_source()
            delta = current - recorded
            if delta != TokenUsage():
                self._record(delta)
                recorded = current

        async def _folded_events() -> AsyncIterator[StreamEvent]:
            try:
                async for event in inner:
                    _flush_usage()
                    yield event
            finally:
                await _close_stream(inner)
                _flush_usage()

        return StreamingPatternResult(
            event_stream=_folded_events(),
            metadata=result.metadata,
            _usage_source=usage_source,
        )

    async def stream_structured(
        self,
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

        Delegates to :func:`~executionkit.patterns.structured.stream_structured`
        and folds cumulative token usage (including any repair rounds) into this
        Kit's :attr:`usage`. The provider must satisfy
        :class:`~executionkit.provider.StreamingProvider`; a :exc:`TypeError` is
        raised otherwise.
        """
        provider = self.provider
        if not isinstance(provider, StreamingProvider):
            msg = (
                f"stream_structured() requires a StreamingProvider; "
                f"{type(provider).__name__} does not implement stream()."
            )
            raise TypeError(msg)
        await self._acquire_rate_limit()
        result = await stream_structured(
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
            system_prompt=self._resolve_system_prompt(system_prompt),
        )
        return self._fold_event_stream(result)

    async def map_reduce(
        self, inputs: Sequence[str], **kwargs: Any
    ) -> PatternResult[str]:
        """Run the :func:`~executionkit.patterns.map_reduce.map_reduce` pattern.

        All keyword arguments are forwarded unchanged to :func:`map_reduce`.
        ``map_prompt_template`` and ``reduce_prompt_template`` are required
        keyword arguments.
        """
        return await self._run_tracked(
            map_reduce(self.provider, inputs, **self._with_system_prompt(kwargs))
        )

    async def pipe(
        self, prompt: str, *steps: Callable[..., Any], **kwargs: Any
    ) -> PatternResult[Any]:
        """Run :func:`~executionkit.compose.pipe` with this Kit's provider.

        All keyword arguments are forwarded unchanged to :func:`pipe`.
        """
        return await self._run_tracked(
            pipe(self.provider, prompt, *steps, **self._with_system_prompt(kwargs))
        )

    async def stream_consensus(
        self,
        prompt: UserPrompt,
        *,
        temperature: float | None = _STREAM_CONSENSUS_TEMPERATURE,
        max_tokens: int | None = DEFAULT_MAX_TOKENS,
        max_cost: TokenUsage | None = None,
        trace: TraceCallback | None = None,
        system_prompt: str | None = None,
    ) -> StreamingPatternResult:
        """Stream a single live completion of *prompt*.

        Consensus voting needs complete responses to compare, so the full
        pattern has no coherent token stream; this convenience method streams
        **one** generation (no voting).  Token deltas arrive live and
        ``result.cost`` becomes accurate once the stream is drained, at which
        point the spend is folded into this Kit's cumulative :attr:`usage`.

        Streaming ignores :class:`~executionkit.engine.retry.RetryConfig`: the
        method takes no ``retry`` argument, because a partial stream cannot be
        replayed. A failed stream is not retried; the Kit's rate limiter still
        paces the call.
        """
        return await self._stream_single(
            prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            max_cost=max_cost,
            trace=trace,
            system_prompt=self._resolve_system_prompt(system_prompt),
        )

    async def stream_react_loop(
        self,
        prompt: UserPrompt,
        tools: Sequence[Tool] = (),
        *,
        temperature: float | None = _STREAM_REACT_TEMPERATURE,
        max_tokens: int | None = DEFAULT_MAX_TOKENS,
        max_cost: TokenUsage | None = None,
        trace: TraceCallback | None = None,
        schema: type[Any] | Mapping[str, Any] | None = None,
        schema_name: str | None = None,
        strict: bool = True,
        response_format: Mapping[str, Any] | Literal[False] | None = None,
        validator: Callable[[Any], str | None | bool] | None = None,
        max_output_retries: int = 3,
        system_prompt: str | None = None,
        **kwargs: Any,
    ) -> StreamingPatternResult:
        """Stream a multi-round ReAct loop with live tool and structured events.

        Streams incremental text deltas on every model round, reassembles and
        executes requested tools across rounds (honouring validation,
        sandboxing, approval gates, history trimming, summarization, and
        checkpointing), and emits typed :data:`~executionkit.types.StreamEvent`
        instances through ``result.event_stream``. When *schema* or *validator*
        is supplied, streams partial and final
        :class:`~executionkit.types.StructuredDeltaEvent` snapshots on non-tool
        rounds with in-loop repair up to *max_output_retries*.

        Existing text-only callers can continue iterating ``result.text_stream``
        to receive live text deltas across all rounds, or iterate
        ``result.structured_stream`` for structured snapshots only.

        The provider must satisfy :class:`~executionkit.provider.StreamingProvider`;
        when *tools* is non-empty it must also satisfy
        :class:`~executionkit.provider.ToolCallingProvider`.  Cumulative token
        usage folds into this Kit's :attr:`usage` as rounds complete and on
        early abort or error.

        Streaming ignores :class:`~executionkit.engine.retry.RetryConfig`: the
        method takes no ``retry`` argument, because a partial stream cannot be
        replayed. A failed stream is not retried; the Kit's rate limiter still
        paces the call.
        """
        provider = self.provider
        if not isinstance(provider, StreamingProvider):
            msg = (
                f"stream_react_loop() requires a StreamingProvider; "
                f"{type(provider).__name__} does not implement stream()."
            )
            raise TypeError(msg)
        if tools and not _provider_supports_tools(provider):
            msg = (
                f"stream_react_loop() with tools requires a ToolCallingProvider; "
                f"{type(provider).__name__} does not support tool calling."
            )
            raise TypeError(msg)
        await self._acquire_rate_limit()
        result = await stream_react_loop(
            provider,
            prompt,
            tools,
            temperature=temperature,
            max_tokens=max_tokens,
            max_cost=max_cost,
            trace=trace,
            schema=schema,
            schema_name=schema_name,
            strict=strict,
            response_format=response_format,
            validator=validator,
            max_output_retries=max_output_retries,
            system_prompt=self._resolve_system_prompt(system_prompt),
            **kwargs,
        )
        return self._fold_event_stream(result)

    async def _stream_single(
        self,
        prompt: UserPrompt,
        *,
        temperature: float | None,
        max_tokens: int | None,
        max_cost: TokenUsage | None,
        trace: TraceCallback | None,
        system_prompt: str | None = None,
    ) -> StreamingPatternResult:
        """Stream one budget-checked generation, folding cost into Kit usage."""
        provider = self.provider
        if not isinstance(provider, StreamingProvider):
            msg = (
                f"streaming requires a StreamingProvider; "
                f"{type(provider).__name__} does not implement stream()."
            )
            raise TypeError(msg)
        await self._acquire_rate_limit()
        local = CostTracker()
        result = await checked_stream(
            provider,
            prompt_messages(prompt, system_prompt),
            local,
            max_cost,
            None,
            trace,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        inner = result.text_stream
        metadata = result.metadata

        async def _folded() -> AsyncIterator[str]:
            try:
                async for token in inner:
                    yield token
            finally:
                self._record(local.to_usage())

        return StreamingPatternResult(
            text_stream=_folded(),
            metadata=metadata,
            _usage_source=local.to_usage,
        )

    async def __aenter__(self) -> Kit:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        aclose = getattr(self.provider, "aclose", None)
        if aclose is not None:
            await aclose()
