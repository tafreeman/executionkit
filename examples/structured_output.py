"""Minimal structured-output example for ExecutionKit.

Run:
    OPENAI_API_KEY=sk-... python examples/structured_output.py
"""

from __future__ import annotations

import asyncio
import os

from executionkit import Provider, structured


async def main() -> None:
    async with Provider(
        base_url="https://api.openai.com/v1",
        api_key=os.environ["OPENAI_API_KEY"],
        model="gpt-4o-mini",
    ) as provider:
        result = await structured(
            provider,
            "Return a JSON object with keys 'summary' and 'confidence' "
            "for ExecutionKit.",
        )
        print(result.value)


if __name__ == "__main__":
    asyncio.run(main())
