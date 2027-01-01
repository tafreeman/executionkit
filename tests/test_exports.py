from __future__ import annotations

import executionkit


def test_public_api_surface() -> None:
    """Smoke-test that all documented public names are importable."""
    expected = [
        "AudioPart",
        "BudgetExhaustedError",
        "ClaudeAgentProvider",
        "ConsensusFailedError",
        "ContentPart",
        "ConvergenceDetector",
        "CostTracker",
        "DEFAULT_RETRY",
        "DocumentPart",
        "Evaluator",
        "ExecutionKitError",
        "FallbackProvider",
        "ImagePart",
        "estimate_cost",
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
        "Provider",
        "ProviderError",
        "RateLimitError",
        "RetryConfig",
        "RunContext",
        "TextPart",
        "TokenUsage",
        "Tool",
        "ToolCall",
        "ToolCallingProvider",
        "UserPrompt",
        "VotingStrategy",
        "checked_complete",
        "consensus",
        "consensus_sync",
        "extract_json",
        "map_reduce",
        "map_reduce_sync",
        "pipe",
        "pipe_sync",
        "react_loop",
        "react_loop_sync",
        "refine_loop",
        "refine_loop_sync",
        "structured",
        "structured_sync",
        "tool",
        "validate_score",
    ]
    missing = [name for name in expected if not hasattr(executionkit, name)]
    assert missing == [], f"Missing from public API: {missing}"


def test_all_entries_are_importable() -> None:
    """Every name in __all__ must actually be importable from the package."""
    import importlib

    mod = importlib.import_module("executionkit")
    missing = [name for name in mod.__all__ if not hasattr(mod, name)]
    assert missing == [], f"Names in __all__ but not importable: {missing}"


def test_provider_contract_reexports_are_identical_objects() -> None:
    """Moved names keep one identity under both import paths."""
    import executionkit._http_transport as transport
    import executionkit._redaction as redaction
    import executionkit.protocols as protocols
    import executionkit.provider as provider

    for name in (
        "LLMProvider",
        "LLMResponse",
        "StreamingProvider",
        "ToolCall",
        "ToolCallingProvider",
        "MAX_PROVIDER_REPORTED_TOKENS",
        "_provider_supports_tools",
        "_usage_int",
    ):
        assert getattr(provider, name) is getattr(protocols, name), name
    assert provider.LLMResponse is protocols.LLMResponse
    assert executionkit.LLMResponse is protocols.LLMResponse
    assert executionkit.ToolCall is protocols.ToolCall
    assert provider._redact_sensitive is redaction._redact_sensitive
    assert transport._redact_sensitive is redaction._redact_sensitive


def test_examples_import_public_names_from_the_package_root() -> None:
    """Examples teach the public API, so they import exported names from the root.

    A reader copies an example's imports. If an example reaches into
    ``executionkit.types`` for a name the root already exports, the reader
    learns an internal path that can move without a deprecation.
    """
    import ast
    from pathlib import Path

    public = set(executionkit.__all__)
    examples = Path(__file__).resolve().parent.parent / "examples"
    offenders = []
    for path in sorted(examples.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if not node.module.startswith("executionkit."):
                continue
            leaked = [alias.name for alias in node.names if alias.name in public]
            if leaked:
                offenders.append(f"{path.name}:{node.lineno} {node.module} {leaked}")
    assert offenders == []
