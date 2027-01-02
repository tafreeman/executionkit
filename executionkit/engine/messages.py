"""Message construction helpers for OpenAI-compatible chat format."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from executionkit.types import AudioPart, DocumentPart, ImagePart, TextPart

if TYPE_CHECKING:
    from collections.abc import Sequence

    from executionkit.protocols import ToolCall
    from executionkit.types import UserPrompt


def serialize_content(content: UserPrompt) -> str | list[dict[str, Any]]:
    """Serialize a user prompt to OpenAI-compatible message ``content``.

    Plain ``str`` inputs are returned unchanged so existing callers and strict
    endpoints see no wire format change. Sequences of ``str`` and
    :data:`~executionkit.types.ContentPart` instances are converted into an
    OpenAI-compatible list of content blocks (``text``, ``image_url``,
    ``input_audio``, ``file``).
    """
    if isinstance(content, str):
        return content
    if isinstance(content, (bytes, bytearray)):
        raise TypeError(
            "User prompt cannot be raw bytes; wrap binary data in "
            "ImagePart.from_bytes(), AudioPart.from_bytes(), or "
            "DocumentPart.from_bytes()."
        )
    if not content:
        raise ValueError("Multimodal prompt sequence must not be empty")

    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            blocks.append({"type": "text", "text": part})
        elif isinstance(part, (TextPart, ImagePart, AudioPart, DocumentPart)):
            blocks.append(part.to_content_block())
        else:
            raise TypeError(
                f"Unsupported content part {type(part).__name__!r}; expected "
                "str, TextPart, ImagePart, AudioPart, or DocumentPart"
            )
    return blocks


def system_message(content: str) -> dict[str, Any]:
    """Return an OpenAI-compatible system role message dict."""
    return {"role": "system", "content": content}


def user_message(content: UserPrompt) -> dict[str, Any]:
    """Return an OpenAI-compatible user role message dict."""
    return {"role": "user", "content": serialize_content(content)}


def prompt_messages(
    prompt: UserPrompt, system_prompt: str | None = None
) -> list[dict[str, Any]]:
    """Build initial chat messages with an optional leading system message.

    Returns ``[system_message(system_prompt), user_message(prompt)]`` when
    *system_prompt* is non-empty, or ``[user_message(prompt)]`` when
    *system_prompt* is ``None`` or empty.
    """
    if system_prompt:
        return [system_message(system_prompt), user_message(prompt)]
    return [user_message(prompt)]


def assistant_message(content: str) -> dict[str, Any]:
    """Return an OpenAI-compatible assistant role message dict."""
    return {"role": "assistant", "content": content}


def tool_message(tool_call_id: str, content: str) -> dict[str, Any]:
    """Return an OpenAI-compatible tool role message dict.

    Args:
        tool_call_id: Id of the assistant tool call this result answers.
        content: The tool's (stringified) output.
    """
    return {"role": "tool", "tool_call_id": tool_call_id, "content": content}


def assistant_tool_calls_message(
    content: str | None, tool_calls: Sequence[ToolCall]
) -> dict[str, Any]:
    """Return an assistant message carrying one or more tool calls.

    Mirrors the OpenAI ``tool_calls`` shape providers expect when replaying a
    tool-calling turn back into the conversation.  ``content`` is normalised to
    ``None`` when falsy, since an assistant turn that only requests tools has no
    textual content.

    Args:
        content: Assistant text accompanying the tool calls, if any.
        tool_calls: The :class:`~executionkit.provider.ToolCall` objects to
            serialise (``arguments`` are JSON-encoded per the OpenAI schema).
    """
    return {
        "role": "assistant",
        "content": content or None,
        "tool_calls": [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": json.dumps(dict(tc.arguments)),
                },
            }
            for tc in tool_calls
        ],
    }
