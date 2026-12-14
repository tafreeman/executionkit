"""Offline consensus and map fan-out helpers over Anthropic Message Batches."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from executionkit._constants import DEFAULT_MAX_TOKENS
from executionkit.batches.client import (
    DEFAULT_BATCH_TIMEOUT_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    AnthropicBatchClient,
    _entry_or_missing,
    _run_batch,
)
from executionkit.engine.messages import user_message
from executionkit.engine.voting import tally_votes
from executionkit.errors import ConsensusFailedError
from executionkit.types import PatternResult, VotingStrategy

if TYPE_CHECKING:
    from collections.abc import Sequence

DEFAULT_BATCH_TEMPERATURE: Final[float] = 0.9
"""Default sampling temperature for consensus_batch — matches the live
consensus pattern's high-diversity default."""


async def consensus_batch(
    client: AnthropicBatchClient,
    model: str,
    prompt: str,
    *,
    num_samples: int = 5,
    strategy: VotingStrategy | str = "majority",
    temperature: float = DEFAULT_BATCH_TEMPERATURE,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = DEFAULT_BATCH_TIMEOUT_SECONDS,
) -> PatternResult[str]:
    """Consensus over ``num_samples`` identical prompts via one message batch.

    The batch-transport twin of :func:`executionkit.consensus`: same prompt
    replication, same voting (:func:`executionkit.engine.voting.tally_votes`),
    same result shape — but the samples travel as a single Message Batches
    submission instead of ``num_samples`` concurrent live calls.

    Anthropic-Batches-specific: unlike the provider-agnostic headline patterns
    (:func:`executionkit.consensus`, :func:`executionkit.map_reduce`, and
    friends — all of which accept any ``LLMProvider``-conforming object), this
    function only talks to Anthropic's Message Batches API and requires an
    :class:`AnthropicBatchClient` and Anthropic API key — it is not usable
    with an arbitrary OpenAI-compatible endpoint.

    Returns:
        A :class:`PatternResult` whose ``value`` is the winning response and
        ``score`` the agreement ratio.

    Raises:
        ConsensusFailedError: When ``strategy="unanimous"`` and responses
            are not all identical.
        ProviderError: On transport failure, poll timeout, or any
            non-succeeded batch entry.
        ValueError: If ``num_samples`` is less than 1.

    Metadata:
        agreement_ratio (float): Fraction of samples matching the winner.
        unique_responses (int): Number of distinct response strings observed.
        tie_count (int): Number of responses tied for the top vote count.
        batch_id (str): The provider-assigned Message Batches id.
    """
    if num_samples < 1:
        raise ValueError(f"num_samples must be >= 1, got {num_samples}")
    if isinstance(strategy, str):
        strategy = VotingStrategy(strategy)

    requests = [
        {
            "custom_id": f"consensus-{index}",
            "params": {
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "messages": [user_message(prompt)],
            },
        }
        for index in range(num_samples)
    ]

    batch_id, entries, usage = await _run_batch(
        client, requests, poll_interval=poll_interval, timeout=timeout
    )
    contents = [
        _entry_or_missing(entries, f"consensus-{index}", batch_id, usage).text
        for index in range(num_samples)
    ]
    try:
        tally = tally_votes(contents, strategy)
    except ConsensusFailedError as exc:
        exc.cost = usage
        raise

    return PatternResult[str](
        value=tally.winner,
        score=tally.agreement_ratio,
        cost=usage,
        metadata=MappingProxyType(
            {
                "agreement_ratio": tally.agreement_ratio,
                "unique_responses": tally.unique_responses,
                "tie_count": tally.tie_count,
                "batch_id": batch_id,
            }
        ),
    )


async def map_batch(
    client: AnthropicBatchClient,
    model: str,
    prompts: Sequence[str],
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    timeout: float = DEFAULT_BATCH_TIMEOUT_SECONDS,
) -> PatternResult[tuple[str, ...]]:
    """Map every prompt to a completion via one message batch (fan-out only).

    The "map" half of a map-reduce: one request per prompt, submitted as a
    single batch, with responses returned in prompt order regardless of the
    order the provider finished them. Callers reduce however they like —
    including with :func:`executionkit.engine.voting.tally_votes` for a
    consensus-style reduce over non-identical prompts.

    Anthropic-Batches-specific: like :func:`consensus_batch`, this function
    only talks to Anthropic's Message Batches API — unlike the
    provider-agnostic headline patterns (:func:`executionkit.map_reduce` and
    friends), it is not usable with other OpenAI-compatible endpoints.

    Returns:
        A :class:`PatternResult` whose ``value`` is a tuple of responses,
        index-aligned with ``prompts``. ``score`` is ``None`` (no intrinsic
        quality measure for a map).

    Raises:
        ProviderError: On transport failure, poll timeout, or any
            non-succeeded batch entry (strict all-or-nothing).
        ValueError: If ``prompts`` is empty.

    Metadata:
        batch_id (str): The provider-assigned Message Batches id.
        num_requests (int): Number of prompts submitted.
    """
    if not prompts:
        raise ValueError("prompts must be non-empty")

    requests = []
    for index, prompt in enumerate(prompts):
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [user_message(prompt)],
        }
        if temperature is not None:
            params["temperature"] = temperature
        requests.append({"custom_id": f"map-{index}", "params": params})

    batch_id, entries, usage = await _run_batch(
        client, requests, poll_interval=poll_interval, timeout=timeout
    )
    values = tuple(
        _entry_or_missing(entries, f"map-{index}", batch_id, usage).text
        for index in range(len(prompts))
    )

    return PatternResult[tuple[str, ...]](
        value=values,
        score=None,
        cost=usage,
        metadata=MappingProxyType({"batch_id": batch_id, "num_requests": len(prompts)}),
    )
