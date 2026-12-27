"""Minimal structured-output example for ExecutionKit.

Set OPENAI_API_KEY and OPENAI_MODEL, then run:
    python examples/structured_output.py

Every request carries temperature and max_tokens, so choose a model that accepts
both (see docs/getting-started/providers.md).
"""

from __future__ import annotations

import asyncio
import os

from executionkit import Provider, structured


async def main() -> None:
    async with Provider(
        base_url="https://api.openai.com/v1",
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.environ["OPENAI_MODEL"],
    ) as provider:
        result = await structured(
            provider,
            "Return a JSON object with keys 'summary' and 'confidence' "
            "for ExecutionKit.",
        )
        print(result.value)


if __name__ == "__main__":
    asyncio.run(main())
