"""Balanced-brace JSON extraction from LLM output.

Handles extraction from Markdown fences and raw embedded
JSON, avoiding the greedy-regex problem that captures to the *last* closing
brace in the entire response.
"""

from __future__ import annotations

import json
from typing import Any

_JSON_FENCE = "```json"
_FENCE = "```"


def extract_json(text: str) -> dict[str, Any] | list[Any]:
    """Extract JSON from LLM output using multiple strategies.

    Strategies (in order):
    1. Raw ``json.loads(text.strip())``
    2. Markdown code fences -- the first ```json fence, then the first generic
       fence whose body looks like JSON. Located with ``str.find`` so an
       unterminated fence in untrusted input degrades to a linear scan instead
       of the polynomial backtracking a ``.*?`` regex would incur under DOTALL.
    3. Balanced-brace extraction -- find each ``{`` or ``[``, track nesting
       depth respecting string boundaries, find matching closer. An unclosed
       opener is skipped, and a bare scalar list such as a ``[1]`` citation
       yields to a later object.

    Args:
        text: Raw LLM response text that may contain JSON.

    Returns:
        Parsed JSON as a dict or list.

    Raises:
        ValueError: If no valid JSON can be extracted.
    """
    # Strategy 1: Try raw json.loads. Every json.loads here also catches
    # RecursionError: deeply nested untrusted text raises it instead of
    # ValueError, and this function's contract is ValueError-only.
    stripped = text.strip()
    try:
        result = json.loads(stripped)
        if isinstance(result, (dict, list)):
            return result
    except (ValueError, RecursionError):
        pass

    # Strategy 2: Markdown code fences (linear scan, no regex backtracking)
    for candidate in _fenced_candidates(text):
        try:
            result = json.loads(candidate)
            if isinstance(result, (dict, list)):
                return result
        except (ValueError, RecursionError):
            continue

    # Strategy 3: Balanced-brace extraction
    return _extract_balanced(text)


def _fenced_candidates(text: str) -> list[str]:
    """Return JSON payloads enclosed in markdown code fences, in priority order.

    Uses ``str.find`` rather than a regular expression: an unterminated fence in
    untrusted input degrades to a single linear scan instead of triggering the
    polynomial backtracking a non-greedy ``.*?`` pattern incurs under DOTALL.

    Order:
    1. the first ``json fence, then
    2. the first generic fence whose body starts with ``{`` or ``[``.
    """
    candidates: list[str] = []

    # 1. First explicit ```json fence.
    start = text.find(_JSON_FENCE)
    if start != -1:
        body_start = start + len(_JSON_FENCE)
        close = text.find(_FENCE, body_start)
        if close != -1:
            candidates.append(text[body_start:close].strip())

    # 2. First generic fence whose body looks like JSON.
    search = 0
    while (open_idx := text.find(_FENCE, search)) != -1:
        body_start = open_idx + len(_FENCE)
        close = text.find(_FENCE, body_start)
        if close == -1:
            break
        body = text[body_start:close].strip()
        if body[:1] in ("{", "["):
            candidates.append(body)
            break
        search = close + len(_FENCE)

    return candidates


class _OpenerCursor:
    """Forward-only search for the next ``{`` or ``[``.

    Each opener kind caches its next position and is searched again only once
    the cursor has passed it, and never again after a search finds none.  So
    the total ``str.find`` work over a scan is O(``len(text)``) even when the
    caller asks for the next opener many times, rather than re-scanning the
    remaining suffix on every call.
    """

    def __init__(self, text: str) -> None:
        self._text = text
        self._next = {"{": -2, "[": -2}  # -2: not searched yet, -1: exhausted

    def next_opener(self, start: int) -> int:
        """Return the first opener at or after *start*, or ``-1`` if none.

        *start* must not decrease between calls.
        """
        best = -1
        for char, cached in self._next.items():
            if cached == -2 or (0 <= cached < start):
                cached = self._text.find(char, start)
                self._next[char] = cached
            if cached != -1 and (best == -1 or cached < best):
                best = cached
        return best


def _next_char_state(
    char: str,
    in_string: bool,
    escape_next: bool,
) -> tuple[bool, bool, int]:
    """Compute the next string-tracking state and depth delta for one character.

    Returns ``(new_in_string, new_escape_next, depth_delta)`` where
    *depth_delta* is ``+1`` for an opener, ``-1`` for a closer, and ``0``
    otherwise.  The caller is responsible for ignoring characters when
    *escape_next* was ``True`` before this call.

    Args:
        char: The current character being processed.
        in_string: Whether we are currently inside a JSON string.
        escape_next: Whether the previous character was an unescaped backslash.

    Returns:
        A 3-tuple of ``(new_in_string, new_escape_next, depth_delta)``.
    """
    if escape_next:
        return in_string, False, 0

    if char == "\\" and in_string:
        return in_string, True, 0

    if char == '"':
        return not in_string, False, 0

    if in_string:
        return in_string, False, 0

    if char in ("{", "["):
        return in_string, False, 1

    if char in ("}", "]"):
        return in_string, False, -1

    return in_string, False, 0


def _parse_balanced_candidate(candidate: str) -> dict[str, Any] | list[Any]:
    """Parse *candidate* as JSON or raise ``ValueError``.

    Args:
        candidate: A substring that spans a balanced pair of braces/brackets.

    Returns:
        Parsed JSON dict or list.

    Raises:
        ValueError: If *candidate* is not valid JSON or not a dict/list.
    """
    try:
        result = json.loads(candidate)
        if isinstance(result, (dict, list)):
            return result
    except (ValueError, RecursionError):
        pass
    raise ValueError("Found balanced braces but content is not valid JSON")


def _scan_block(text: str, start: int) -> tuple[int, list[tuple[int, int]]]:
    """Scan from the opener at *start*, tracking strings and nesting depth.

    Returns ``(block_end, spans)``. *block_end* is the index of the closer that
    balances the opener at *start*, or ``-1`` if it never closes. *spans* holds
    every ``(open, close)`` pair completed on the way, so that when the opener
    at *start* is unclosed the caller can still use the blocks nested after it
    without scanning them a second time.
    """
    stack: list[int] = []
    spans: list[tuple[int, int]] = []
    in_string = False
    escape_next = False
    for i in range(start, len(text)):
        in_string, escape_next, depth_delta = _next_char_state(
            text[i], in_string, escape_next
        )
        if depth_delta == 1:
            stack.append(i)
        elif depth_delta == -1 and stack:
            spans.append((stack.pop(), i))
            if not stack:
                return i, spans
    return -1, spans


def _outermost_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return the spans not nested inside another span, in text order."""
    outer: list[tuple[int, int]] = []
    last_end = -1
    for span in sorted(spans):
        if span[0] > last_end:
            outer.append(span)
            last_end = span[1]
    return outer


def _is_scalar_list(value: dict[str, Any] | list[Any]) -> bool:
    """True for a list holding no dict or list, such as a ``[1]`` citation."""
    return isinstance(value, list) and not any(
        isinstance(item, (dict, list)) for item in value
    )


def _extract_balanced(text: str) -> dict[str, Any] | list[Any]:
    """Extract the first balanced ``{...}``/``[...]`` block that parses as JSON.

    For each opener the scan tracks string boundaries (including escaped
    quotes) and nesting depth -- both ``{}`` and ``[]`` contribute to depth --
    to locate the matching closer, then tries to parse that block.  If a block
    is balanced but not valid JSON (e.g. a ``{key: value}`` format hint written
    before the real payload), the scan resumes from the next opener *after* that
    block.

    An opener that never closes (``Step [1 of 2: {...}``) does not end the
    search: the blocks that completed after it, found by the same pass, are
    tried in order.  Prose after the unclosed opener is read with the string
    state that opener implies, so an unpaired ``"`` after it can hide a block.

    A list of bare scalars (a ``[1]`` citation) is only a fallback: a later
    object wins, and the list is returned when no object follows.  A list that
    contains a dict or list is returned immediately, as before.

    Blocks never overlap and the pass after an unclosed opener resolves every
    later opener, and openers are located with a forward-only cursor, so the
    whole scan is O(``len(text)``); it never re-scans a suffix per opener.

    Args:
        text: Raw text containing embedded JSON.

    Returns:
        Parsed JSON dict or list.

    Raises:
        ValueError: If no opener is found, or no balanced block is valid JSON.
    """
    found_opener = False
    fallback: list[Any] | None = None
    pos = 0
    length = len(text)
    openers = _OpenerCursor(text)

    while pos < length:
        start = openers.next_opener(pos)
        if start == -1:
            break
        found_opener = True

        block_end, spans = _scan_block(text, start)
        if block_end == -1:
            # Unclosed opener: every later opener was resolved by this pass.
            blocks = _outermost_spans(spans)
            pos = length
        else:
            blocks = [(start, block_end)]
            pos = block_end + 1

        for block_start, block_stop in blocks:
            try:
                value = _parse_balanced_candidate(text[block_start : block_stop + 1])
            except ValueError:
                continue
            if not _is_scalar_list(value):
                return value
            if fallback is None and isinstance(value, list):
                fallback = value

    if fallback is not None:
        return fallback
    if not found_opener:
        raise ValueError("No JSON object or array found in text")
    raise ValueError("No valid JSON could be extracted from the text")
