"""Quickstart: consensus without an API key or network using MockProvider.

Run:
    python examples/quickstart_mock.py
"""

from executionkit import MockProvider, consensus_sync


def main() -> None:
    provider = MockProvider(responses=["FR"])
    result = consensus_sync(
        provider,
        "Return only the ISO country code for France.",
        num_samples=3,
    )

    print(f"Answer: {result.value}")
    print(f"Score: {result.score}")
    print(f"Cost: {result.cost}")


if __name__ == "__main__":
    main()
