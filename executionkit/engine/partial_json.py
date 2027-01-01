"""Stdlib-only incremental partial JSON parser for streaming structured output.

Closes incomplete strings, escape sequences, objects, arrays, and markdown
fences into valid partial Python ``dict`` or ``list`` snapshots without external
dependencies or unhandled exceptions.
"""

from __future__ import annotations

import json
import re
from typing import Any

_FENCE = "```"
_MAX_NESTING_DEPTH = 256
_WHITESPACE = frozenset(" \t\r\n")
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_NUMBER_CHARS = frozenset("0123456789+-eE.")
_PLAIN_STRING_RUN = re.compile(r'[^"\\]+')
_COMPLETE_LITERALS = frozenset({"true", "false", "null"})

# Object container states
_OBJ_START = 0  # expecting '"' or '}'
_OBJ_KEY = 1  # inside key string
_OBJ_AFTER_KEY = 2  # expecting ':'
_OBJ_EXPECT_VAL = 3  # expecting value after ':'
_OBJ_AFTER_VAL = 4  # expecting ',' or '}'
_OBJ_AFTER_COMMA = 5  # expecting '"' after ','

# Array container states
_ARR_START = 10  # expecting value or ']'
_ARR_AFTER_VAL = 11  # expecting ',' or ']'
_ARR_AFTER_COMMA = 12  # expecting value after ','


def _extract_candidate_slice(text: str) -> str | None:
    """Locate the start of a JSON object or array, stripping markdown fences."""
    fence_idx = text.find(_FENCE)
    if fence_idx != -1:
        after_fence = fence_idx + len(_FENCE)
        # Skip optional info string (e.g. "json") up to the first newline.
        nl = text.find("\n", after_fence)
        if nl != -1:
            body_start = nl + 1
            close_idx = text.find(_FENCE, body_start)
            region = (
                text[body_start:close_idx] if close_idx != -1 else text[body_start:]
            )
            opener = _find_first_opener(region)
            if opener != -1:
                return region[opener:]
        else:
            # Still on the opening fence line; check if JSON started inline.
            inline = text[after_fence:]
            if inline.lower().startswith("json"):
                inline = inline[4:]
            opener = _find_first_opener(inline)
            if opener != -1:
                return inline[opener:]
            return None

    opener = _find_first_opener(text)
    if opener == -1:
        return None
    return text[opener:]


def _find_first_opener(text: str) -> int:
    """Return the index of the first ``{`` or ``[`` in *text*, or ``-1``."""
    brace = text.find("{")
    bracket = text.find("[")
    if brace == -1:
        return bracket
    if bracket == -1:
        return brace
    return min(brace, bracket)


def _trim_incomplete_number(token: str) -> str | None:
    """Return a valid JSON numeric prefix of *token*, or ``None`` if none exists."""
    candidate = token
    while candidate and candidate[-1] in ".eE+-":
        candidate = candidate[:-1]
    if not candidate or candidate == "-":
        return None
    try:
        json.loads(candidate)
    except ValueError:
        return None
    return candidate


class _PartialJsonScanner:
    """Scans one JSON object or array, and closes it at any point.

    The scan position is kept between calls, so each new chunk costs only its own
    length. ``close`` works on a copy and leaves the scan free to continue.
    """

    __slots__ = (
        "_escape",
        "_failed",
        "_in_key_string",
        "_in_primitive",
        "_in_string",
        "_out",
        "_primitive_start",
        "_root",
        "_scanned",
        "_stack",
        "_unicode_remaining",
    )

    def __init__(self) -> None:
        # Stack frames: [kind ('{' or '['), state, checkpoint_index]
        # checkpoint_index is the length of *out* to truncate back to if the
        # current key/value/element is incomplete when input ends.
        self._stack: list[list[Any]] = []
        self._out: list[str] = []
        self._scanned = ""
        self._root: str | None = None
        self._failed = False
        self._in_string = False
        self._in_key_string = False
        self._escape = False
        self._unicode_remaining = 0
        self._in_primitive = False
        self._primitive_start = 0

    def extends(self, candidate: str) -> bool:
        """Return whether *candidate* continues the text scanned so far."""
        return candidate.startswith(self._scanned)

    def advance(self, candidate: str) -> None:
        """Scan the part of *candidate* that earlier calls have not seen."""
        if self._root is not None or self._failed:
            return
        i = len(self._scanned)
        n = len(candidate)
        self._scanned = candidate
        stack = self._stack
        out = self._out
        in_string = self._in_string
        in_key_string = self._in_key_string
        escape = self._escape
        unicode_remaining = self._unicode_remaining
        in_primitive = self._in_primitive
        primitive_start = self._primitive_start

        def _finish_value() -> None:
            if stack:
                top = stack[-1]
                top[1] = _OBJ_AFTER_VAL if top[0] == "{" else _ARR_AFTER_VAL

        while i < n:
            ch = candidate[i]

            if in_string:
                if not escape and unicode_remaining == 0:
                    # Most of a response is string text, so copy it in one step.
                    run = _PLAIN_STRING_RUN.match(candidate, i)
                    if run is not None:
                        out.append(run.group())
                        i = run.end()
                        continue
                out.append(ch)
                if escape:
                    escape = False
                    if ch == "u":
                        unicode_remaining = 4
                elif unicode_remaining > 0:
                    if ch in _HEX_DIGITS:
                        unicode_remaining -= 1
                    else:
                        # Invalid unicode escape; let json.loads reject cleanly.
                        unicode_remaining = 0
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                    if in_key_string:
                        in_key_string = False
                        if stack:
                            stack[-1][1] = _OBJ_AFTER_KEY
                    else:
                        _finish_value()
                i += 1
                continue

            if in_primitive:
                if ch in _WHITESPACE or ch in (",", "}", "]"):
                    in_primitive = False
                    _finish_value()
                    # Fall through to handle this delimiter character.
                else:
                    out.append(ch)
                    i += 1
                    continue

            if ch in _WHITESPACE:
                out.append(ch)
                i += 1
                continue

            if not stack:
                if ch == "{":
                    out.append(ch)
                    stack.append(["{", _OBJ_START, len(out)])
                    i += 1
                    continue
                if ch == "[":
                    out.append(ch)
                    stack.append(["[", _ARR_START, len(out)])
                    i += 1
                    continue
                self._failed = True
                return

            top = stack[-1]
            kind: str = top[0]
            state: int = top[1]

            if kind == "{":
                if state in (_OBJ_START, _OBJ_AFTER_COMMA):
                    if ch == '"':
                        if state == _OBJ_START:
                            top[2] = len(out)
                        out.append(ch)
                        in_string = True
                        in_key_string = True
                        top[1] = _OBJ_KEY
                        i += 1
                        continue
                    if ch == "}" and state == _OBJ_START:
                        out.append(ch)
                        stack.pop()
                        if not stack:
                            self._root = "".join(out)
                            return
                        _finish_value()
                        i += 1
                        continue
                    if ch == "}" and state == _OBJ_AFTER_COMMA:
                        # Trailing comma before explicit '}'
                        del out[top[2] :]
                        out.append(ch)
                        stack.pop()
                        if not stack:
                            self._root = "".join(out)
                            return
                        _finish_value()
                        i += 1
                        continue
                    self._failed = True
                    return

                if state == _OBJ_AFTER_KEY:
                    if ch == ":":
                        out.append(ch)
                        top[1] = _OBJ_EXPECT_VAL
                        i += 1
                        continue
                    self._failed = True
                    return

                if state == _OBJ_EXPECT_VAL:
                    if ch == "{":
                        if len(stack) >= _MAX_NESTING_DEPTH:
                            self._failed = True
                            return
                        out.append(ch)
                        top[1] = _OBJ_AFTER_VAL
                        stack.append(["{", _OBJ_START, len(out)])
                        i += 1
                        continue
                    if ch == "[":
                        if len(stack) >= _MAX_NESTING_DEPTH:
                            self._failed = True
                            return
                        out.append(ch)
                        top[1] = _OBJ_AFTER_VAL
                        stack.append(["[", _ARR_START, len(out)])
                        i += 1
                        continue
                    if ch == '"':
                        out.append(ch)
                        in_string = True
                        in_key_string = False
                        i += 1
                        continue
                    # Primitive value (number, true, false, null)
                    primitive_start = len(out)
                    out.append(ch)
                    in_primitive = True
                    i += 1
                    continue

                if state == _OBJ_AFTER_VAL:
                    if ch == ",":
                        top[2] = len(out)
                        out.append(ch)
                        top[1] = _OBJ_AFTER_COMMA
                        i += 1
                        continue
                    if ch == "}":
                        out.append(ch)
                        stack.pop()
                        if not stack:
                            self._root = "".join(out)
                            return
                        _finish_value()
                        i += 1
                        continue
                    self._failed = True
                    return

            else:  # kind == "["
                if state in (_ARR_START, _ARR_AFTER_COMMA):
                    if ch == "]" and state == _ARR_START:
                        out.append(ch)
                        stack.pop()
                        if not stack:
                            self._root = "".join(out)
                            return
                        _finish_value()
                        i += 1
                        continue
                    if ch == "]" and state == _ARR_AFTER_COMMA:
                        # Trailing comma before explicit ']'
                        del out[top[2] :]
                        out.append(ch)
                        stack.pop()
                        if not stack:
                            self._root = "".join(out)
                            return
                        _finish_value()
                        i += 1
                        continue
                    if state == _ARR_START:
                        top[2] = len(out)
                    if ch == "{":
                        if len(stack) >= _MAX_NESTING_DEPTH:
                            self._failed = True
                            return
                        out.append(ch)
                        top[1] = _ARR_AFTER_VAL
                        stack.append(["{", _OBJ_START, len(out)])
                        i += 1
                        continue
                    if ch == "[":
                        if len(stack) >= _MAX_NESTING_DEPTH:
                            self._failed = True
                            return
                        out.append(ch)
                        top[1] = _ARR_AFTER_VAL
                        stack.append(["[", _ARR_START, len(out)])
                        i += 1
                        continue
                    if ch == '"':
                        out.append(ch)
                        in_string = True
                        in_key_string = False
                        i += 1
                        continue
                    primitive_start = len(out)
                    out.append(ch)
                    in_primitive = True
                    i += 1
                    continue

                if state == _ARR_AFTER_VAL:
                    if ch == ",":
                        top[2] = len(out)
                        out.append(ch)
                        top[1] = _ARR_AFTER_COMMA
                        i += 1
                        continue
                    if ch == "]":
                        out.append(ch)
                        stack.pop()
                        if not stack:
                            self._root = "".join(out)
                            return
                        _finish_value()
                        i += 1
                        continue
                    self._failed = True
                    return

        self._in_string = in_string
        self._in_key_string = in_key_string
        self._escape = escape
        self._unicode_remaining = unicode_remaining
        self._in_primitive = in_primitive
        self._primitive_start = primitive_start

    def close(self) -> str | None:
        """Return the scanned text as complete JSON, or ``None`` if it can't be."""
        if self._root is not None:
            return self._root
        stack = self._stack
        if self._failed or not stack:
            return None
        out = self._out.copy()
        primitive_start = self._primitive_start

        # End of input: repair any unclosed string, incomplete primitive, or
        # incomplete container entry, then close remaining open containers.
        if self._in_string:
            if self._in_key_string:
                # Truncated object key: drop the incomplete entry.
                if stack:
                    del out[stack[-1][2] :]
            else:
                # Truncated value string: drop incomplete trailing escape sequence.
                if self._escape:
                    out.pop()
                elif self._unicode_remaining > 0:
                    # Drop '\u' and any partial hex digits already appended.
                    drop_count = 2 + (4 - self._unicode_remaining)
                    del out[len(out) - drop_count :]
                out.append('"')
        elif self._in_primitive:
            token = "".join(out[primitive_start:])
            if token in _COMPLETE_LITERALS:
                pass
            elif all(c in _NUMBER_CHARS for c in token):
                trimmed = _trim_incomplete_number(token)
                if trimmed is not None:
                    out[primitive_start:] = list(trimmed)
                elif stack:
                    del out[stack[-1][2] :]
            elif stack:
                # Incomplete literal (e.g. "tr", "fal", "nu") — drop this entry/element.
                del out[stack[-1][2] :]
        elif stack:
            top = stack[-1]
            if (
                top[0] == "{"
                and top[1] in (_OBJ_AFTER_KEY, _OBJ_EXPECT_VAL, _OBJ_AFTER_COMMA)
            ) or (top[0] == "[" and top[1] == _ARR_AFTER_COMMA):
                del out[top[2] :]

        for frame in reversed(stack):
            out.append("}" if frame[0] == "{" else "]")

        return "".join(out)


def parse_partial_json(text: str) -> dict[str, Any] | list[Any] | None:
    """Parse complete or truncated JSON from *text* into a partial dict or list.

    Handles markdown code fences (```` ```json ```` and ```` ``` ````),
    truncated strings and escape sequences, trailing commas, incomplete keys
    or colons, incomplete primitives, and nested objects/arrays. Returns
    ``None`` when no valid partial JSON container can be recovered. Never
    raises on malformed or deeply nested input.
    """
    return PartialJsonParser().feed(text)


def _snapshot_key(value: dict[str, Any] | list[Any]) -> str:
    """Return a canonical JSON string key for snapshot deduplication.

    Using canonical JSON avoids Python's ``1 == True`` equality trap and
    remains immune to in-place caller mutation of previously yielded snapshots.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class PartialJsonParser:
    """Stateful incremental partial JSON accumulator for streaming deltas."""

    __slots__ = ("_scanner", "_text")

    def __init__(self) -> None:
        self._text = ""
        self._scanner = _PartialJsonScanner()

    def feed(self, delta: str) -> dict[str, Any] | list[Any] | None:
        """Append *delta* and return the latest parsed partial snapshot, or ``None``."""
        self._text += delta
        candidate = _extract_candidate_slice(self._text)
        if candidate is None:
            return None
        if not self._scanner.extends(candidate):
            # A code fence arrived after the first bracket, so the JSON starts
            # or ends somewhere else than it seemed to.
            self._scanner = _PartialJsonScanner()
        self._scanner.advance(candidate)
        repaired = self._scanner.close()
        if repaired is None:
            return None
        try:
            parsed = json.loads(repaired)
        except (ValueError, RecursionError):
            return None
        return parsed if isinstance(parsed, (dict, list)) else None

    @property
    def text(self) -> str:
        """Return all text accumulated so far."""
        return self._text

    def reset(self) -> None:
        """Clear accumulated text for a new attempt or round."""
        self._text = ""
        self._scanner = _PartialJsonScanner()
