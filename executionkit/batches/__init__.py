"""Opt-in Anthropic Message Batches integration for offline fan-out workloads.

Packaged as an explicit subpackage (:mod:`executionkit.batches`, mirroring
:mod:`executionkit.mcp`) because Message Batches is an offline,
Anthropic-native submit/poll/JSONL workflow rather than a live
:class:`~executionkit.LLMProvider` transport behind
:func:`~executionkit.checked_complete`. See ``docs/adr/014-message-batches.md``.
"""

from __future__ import annotations

from executionkit.batches.client import (
    ANTHROPIC_VERSION,
    DEFAULT_ANTHROPIC_BASE_URL,
    DEFAULT_BATCH_TIMEOUT_SECONDS,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_POLL_INTERVAL_SECONDS,
    AnthropicBatchClient,
)
from executionkit.batches.client import (
    _map_http_error as _map_http_error,
)
from executionkit.batches.fanout import (
    DEFAULT_BATCH_TEMPERATURE,
    consensus_batch,
    map_batch,
)

__all__ = [
    "ANTHROPIC_VERSION",
    "DEFAULT_ANTHROPIC_BASE_URL",
    "DEFAULT_BATCH_TEMPERATURE",
    "DEFAULT_BATCH_TIMEOUT_SECONDS",
    "DEFAULT_HTTP_TIMEOUT_SECONDS",
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "AnthropicBatchClient",
    "consensus_batch",
    "map_batch",
]
