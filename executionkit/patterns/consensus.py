"""Consensus pattern: parallel sampling with majority or unanimous voting."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from executionkit._constants import DEFAULT_MAX_TOKENS
from executionkit.cost import CostTracker
from executionkit.engine.messages import prompt_messages
from executionkit.engine.parallel import gather_strict, raise_pattern_error
from executionkit.engine.retry import RetryConfig  # noqa: TC001
from executionkit.engine.voting import tally_votes
from executionkit.patterns.base import checked_complete, report_usage_on_error
from executionkit.types import PatternResult, TokenUsage, VotingStrategy

if TYPE_CHECKING:
    from executionkit.observability import TraceCallback
    from executionkit.protocols import LLMProvider
    from executionkit.types import UserPrompt


_DEFAULT_TEMPERATURE: float = 0.9
"""Default sampling temperature for consensus (high diversity by design)."""

_DEFAULT_CONSENSUS_CONCURRENCY: int = 5
"""Default concurrency cap for consensus fan-out (smaller than engine default)."""


async def consensus(
    provider: LLMProvider,
    prompt: UserPrompt,
    *,
    num_samples: int = 5,
    strategy: VotingStrategy | str = "majority",
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_concurrency: int = _DEFAULT_CONSENSUS_CONCURRENCY,
    retry: RetryConfig | None = None,
    # Shared across concurrent samples and forwarded by pipe().
    max_cost: TokenUsage | None = None,
    trace: TraceCallback | None = None,
    system_prompt: str | None = None,
) -> PatternResult[str]:
    """Run parallel LLM samples and aggregate via voting.

    Fires ``num_samples`` concurrent completions and applies the chosen
    voting strategy to determine the winning response.

    Args:
        provider: LLM provider to call.
        prompt: User prompt sent identically to every sample.
        num_samples: Number of parallel completions to request. Must be >= 1.
        strategy: ``"majority"`` (most common wins) or ``"unanimous"``
            (all must agree).  Accepts a :class:`VotingStrategy` enum or
            a plain string.
        temperature: Sampling temperature (higher = more diverse).
        max_tokens: Maximum tokens per completion.
        max_concurrency: Semaphore limit for parallel calls.
        retry: Optional retry configuration per call.
        max_cost: Optional token/call budget. Passed to each individual
            ``checked_complete`` call. ``None`` means unlimited.
        trace: Optional structured trace callback.
        system_prompt: Optional system instruction prepended ahead of the user
            prompt for every sample. ``None`` or ``""`` omits the system message.

    Returns:
        A :class:`PatternResult` whose ``value`` is the winning response,
        ``score`` is the agreement ratio, and ``metadata`` includes
        ``agreement_ratio``, ``unique_responses``, and ``tie_count``.

    Raises:
        ConsensusFailedError: When ``strategy="unanimous"`` and responses
            are not all identical.
        ValueError: If ``num_samples`` is less than 1.

    Metadata:
        agreement_ratio (float): Fraction of samples matching the winner (0.0-1.0).
        unique_responses (int): Number of distinct response strings observed.
        tie_count (int): Number of responses that tied for the top vote count.
    """
    if num_samples < 1:
        raise ValueError(f"num_samples must be >= 1, got {num_samples}")
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    if max_tokens is not None and max_tokens < 1:
        raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")

    if isinstance(strategy, str):
        strategy = VotingStrategy(strategy)

    tracker = CostTracker()
    messages: list[dict[str, Any]] = prompt_messages(prompt, system_prompt)

    coros = [
        checked_complete(
            provider,
            messages,
            tracker,
            budget=max_cost,
            retry=retry,
            trace=trace,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        for _ in range(num_samples)
    ]

    with report_usage_on_error(tracker):
        try:
            responses = await gather_strict(coros, max_concurrency=max_concurrency)
        except ExceptionGroup as eg:
            raise_pattern_error(eg)
            raise
        contents = [r.content for r in responses]

        # Voting semantics live in engine/voting.py, shared verbatim with the
        # Message Batches fan-out (executionkit/batches.py).
        tally = tally_votes(contents, strategy)

    return PatternResult[str](
        value=tally.winner,
        score=tally.agreement_ratio,
        cost=tracker.to_usage(),
        metadata=MappingProxyType(
            {
                "agreement_ratio": tally.agreement_ratio,
                "unique_responses": tally.unique_responses,
                "tie_count": tally.tie_count,
            }
        ),
    )
