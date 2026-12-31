"""Provider routing and runtime failover primitives."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol

from executionkit.errors import ProviderError, RateLimitError
from executionkit.protocols import (
    _STREAM_COMMITTED,
    LLMProvider,
    LLMResponse,
    StreamingProvider,
    _mark_stream_committed,
    _provider_supports_tools,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Sequence

    from executionkit.types import PatternResult

DEFAULT_FAILOVER_ERRORS: tuple[type[Exception], ...] = (
    RateLimitError,
    ProviderError,
)


def _extract_prompt(messages: Sequence[dict[str, Any]]) -> str:
    """Extract a routing prompt string from an OpenAI-format message list.

    Prefers the latest ``user`` message; falls back to the last message if no
    user message is present, or ``""`` when *messages* is empty.
    """
    selected: dict[str, Any] | None = None
    for message in reversed(messages):
        if message.get("role") == "user":
            selected = message
            break
    if selected is None and messages:
        selected = messages[-1]
    if selected is None:
        return ""
    content = selected.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            part["text"]
            for part in content
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        ]
        if parts:
            return "\n".join(parts)
    return str(content)


class FallbackProvider:
    """Stateless provider wrapper that fails over across providers in priority order.

    Tries each provider in *providers* sequentially when a call raises an
    exception matching *failover_on* (defaulting to ``RateLimitError`` and
    ``ProviderError``). Non-matching exceptions (such as ``PermanentError``)
    and ``asyncio.CancelledError`` propagate immediately without trying later
    providers.

    Satisfies both :class:`~executionkit.protocols.LLMProvider` and
    :class:`~executionkit.protocols.StreamingProvider`. Reports
    ``supports_tools = True`` only when every wrapped provider supports tools.
    """

    def __init__(
        self,
        providers: Sequence[LLMProvider],
        failover_on: Sequence[type[Exception]] = DEFAULT_FAILOVER_ERRORS,
    ) -> None:
        self.providers: tuple[LLMProvider, ...] = tuple(providers)
        if not self.providers:
            raise ValueError("FallbackProvider requires at least one provider")
        self.failover_on: tuple[type[Exception], ...] = tuple(failover_on)

    @property
    def supports_tools(self) -> bool:
        """Return ``True`` only when every wrapped provider supports tools."""
        return all(_provider_supports_tools(p) for p in self.providers)

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Try each provider in order until one succeeds or fails permanently."""
        last_index = len(self.providers) - 1
        for index, provider in enumerate(self.providers):
            try:
                return await provider.complete(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    tools=tools,
                    **kwargs,
                )
            except asyncio.CancelledError:
                raise
            except self.failover_on:
                if index == last_index:
                    raise
        raise RuntimeError("unreachable")  # pragma: no cover

    def stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        usage_sink: list[LLMResponse] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """Stream in priority order, failing over only before the first chunk."""
        return self._stream(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            usage_sink=usage_sink,
            **kwargs,
        )

    async def _stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        usage_sink: list[LLMResponse] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        last_index = len(self.providers) - 1
        for index, provider in enumerate(self.providers):
            if not isinstance(provider, StreamingProvider):
                msg = f"{type(provider).__name__} does not support streaming."
                raise TypeError(msg)
            attempt_sink: list[LLMResponse] | None = (
                [] if usage_sink is not None else None
            )
            yielded = False
            committed = [False]
            token = _STREAM_COMMITTED.set(committed)
            try:
                raw_stream = provider.stream(
                    messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    tools=tools,
                    usage_sink=attempt_sink,
                    **kwargs,
                )
                async for chunk in raw_stream:
                    yielded = True
                    committed[0] = True
                    yield chunk
            except asyncio.CancelledError:
                raise
            except self.failover_on:
                tool_output_recorded = bool(
                    attempt_sink and any(resp.has_tool_calls for resp in attempt_sink)
                )
                if (
                    yielded
                    or committed[0]
                    or tool_output_recorded
                    or index == last_index
                ):
                    raise
                continue
            finally:
                # A caller that stops reading early has this generator closed from
                # another context, where the token can't be reset.
                with suppress(ValueError):
                    _STREAM_COMMITTED.reset(token)
                if yielded or committed[0]:
                    _mark_stream_committed()
            if usage_sink is not None and attempt_sink:
                usage_sink.extend(attempt_sink)
            return


class _RouterProvider:
    """``LLMProvider`` and ``StreamingProvider`` adapter backed by a :class:`Router`."""

    def __init__(
        self,
        router: Router,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        self._router = router
        self._route_context: MappingProxyType[str, Any] = MappingProxyType(
            {key: value for key, value in (context or {}).items() if key != "prompt"}
        )

    @property
    def supports_tools(self) -> bool:
        """Return ``True`` only when every reachable router provider supports tools."""
        targets = (
            *(rule.provider for rule in self._router.rules),
            self._router.fallback,
        )
        return all(_provider_supports_tools(p) for p in targets)

    def _resolve_provider(self, messages: Sequence[dict[str, Any]]) -> LLMProvider:
        prompt = _extract_prompt(messages)
        selected = self._router.select(prompt, **self._route_context)
        if self._router.failover and selected is not self._router.fallback:
            return FallbackProvider(
                (selected, self._router.fallback),
                failover_on=self._router.failover_on,
            )
        return selected

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Select a provider for *messages* and delegate ``complete()``."""
        provider = self._resolve_provider(messages)
        return await provider.complete(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            **kwargs,
        )

    def stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        usage_sink: list[LLMResponse] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """Select a provider for *messages* and delegate ``stream()``."""
        provider = self._resolve_provider(messages)
        if not isinstance(provider, StreamingProvider):
            msg = f"{type(provider).__name__} does not support streaming."
            raise TypeError(msg)
        return provider.stream(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            usage_sink=usage_sink,
            **kwargs,
        )


class RoutedPattern(Protocol):
    """Pattern callable accepted by :class:`Router.run`."""

    def __call__(
        self, provider: LLMProvider, prompt: str, **kwargs: Any
    ) -> Awaitable[PatternResult[Any]]: ...


RoutePredicate = Callable[[str, Mapping[str, Any]], bool]


@dataclass(frozen=True, slots=True)
class RouteRule:
    """A named provider selection rule."""

    name: str
    provider: LLMProvider
    predicate: RoutePredicate
    metadata: Mapping[str, Any] = field(default_factory=dict)


class Router:
    """Select a provider by evaluating rules before a pattern call."""

    def __init__(
        self,
        *,
        rules: Sequence[RouteRule],
        fallback: LLMProvider,
        failover: bool = False,
        failover_on: Sequence[type[Exception]] = DEFAULT_FAILOVER_ERRORS,
    ) -> None:
        self.rules = tuple(rules)
        self.fallback = fallback
        self.failover = failover
        self.failover_on: tuple[type[Exception], ...] = tuple(failover_on)

    def select(self, prompt: str, **context: Any) -> LLMProvider:
        readonly_context = MappingProxyType(dict(context))
        for rule in self.rules:
            if rule.predicate(prompt, readonly_context):
                return rule.provider
        return self.fallback

    def as_provider(
        self,
        context: Mapping[str, Any] | None = None,
    ) -> _RouterProvider:
        """Return an ``LLMProvider``/``StreamingProvider`` adapter for this router.

        The returned adapter evaluates route selection on each call using the
        latest user message content and *context*. When ``self.failover`` is
        ``True``, failover errors on a matched rule provider automatically fall
        back to ``self.fallback``.
        """
        return _RouterProvider(self, context=context)

    async def run(
        self,
        pattern: RoutedPattern,
        prompt: str,
        *,
        context: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> PatternResult[Any]:
        """Select a provider from *context*, then call *pattern* with it.

        Routing inputs are passed explicitly via *context* and forwarded only to
        the route predicates; ``**kwargs`` are forwarded only to *pattern*.
        Keeping the two disjoint stops routing keys (e.g. ``tier``) from leaking
        into the pattern call — which would raise ``TypeError`` for any pattern
        that does not declare them.

        When ``failover=True`` was passed to :class:`Router` and the matched
        rule provider raises an error in ``self.failover_on``, the pattern call
        is retried once against ``self.fallback``.
        """
        # Drop a stray "prompt" key so it cannot collide with the positional
        # ``prompt`` argument to ``select`` (``select(prompt, prompt=...)`` would
        # raise TypeError). The predicate still receives the real prompt
        # positionally, so nothing is lost.
        route_context = {
            key: value for key, value in (context or {}).items() if key != "prompt"
        }
        provider = self.select(prompt, **route_context)
        if not self.failover or provider is self.fallback:
            return await pattern(provider, prompt, **kwargs)
        try:
            return await pattern(provider, prompt, **kwargs)
        except asyncio.CancelledError:
            raise
        except self.failover_on:
            return await pattern(self.fallback, prompt, **kwargs)
