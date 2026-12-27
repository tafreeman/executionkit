"""Quickstart: consensus with OpenAI.

Set OPENAI_API_KEY and OPENAI_MODEL, then run:
    python examples/quickstart_openai.py

Every request carries temperature and max_tokens, so choose a model that accepts
both (see docs/getting-started/providers.md).
"""

import asyncio
import os

from executionkit import Provider, consensus


async def main() -> None:
    async with Provider(
        base_url="https://api.openai.com/v1",
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.environ["OPENAI_MODEL"],
    ) as provider:
        result = await consensus(
            provider,
            "What is the capital of France?",
            num_samples=3,
        )

        print(f"Answer: {result}")
        print(f"Agreement: {result.metadata['agreement_ratio']:.0%}")
        print(f"Cost: {result.cost}")


if __name__ == "__main__":
    asyncio.run(main())
