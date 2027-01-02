"""Stdlib-only incremental partial JSON parser for streaming structured output.

Incrementally parses incomplete strings, escape sequences, objects, arrays,
primitives, and markdown fences directly into partial Python ``dict`` or
``list`` snapshots without external dependencies or unhandled exceptions.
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
_PLAIN_STRING_RUN = re.compile(r'[^"\\\x00-\x1f]+')
_JSON_NUMBER_RE = re.compile(r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$")
_LITERAL_VALUES: dict[str, Any] = {
    "true": True,
    "false": False,
    "null": None,
}
_SIMPLE_ESCAPES: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}

# Object container states
_OBJ_START = 0  # expecting '"' or '}'
_OBJ_KEY = 1  # inside key string
_OBJ_AFTER_KEY = 2  # expecting ':'
_OBJ_EXPECT_VAL = 3  # expecting value after ':'
_OBJ_AFTER_VAL = 4  # expecting ',' or '}'
_OBJ_AFTER_COMMA = 5  # expecting '"' or '}' after ','

# Array container states
_ARR_START = 10  # expecting value or ']'
_ARR_AFTER_VAL = 11  # expecting ',' or ']'
_ARR_AFTER_COMMA = 12  # expecting value or ']' after ','

_NO_VALUE = object()


def _find_first_opener(text: str, start: int = 0, end: int | None = None) -> int:
    """Return the index of the first ``{`` or ``[`` in *text[start:end]*, or ``-1``."""
    brace = text.find("{", start, end)
    bracket = text.find("[", start, end)
    if brace == -1:
        return bracket
    if bracket == -1:
        return brace
    return min(brace, bracket)


def _strict_equal(a: Any, b: Any) -> bool:
    """Compare JSON values distinguishing ``int``/``bool``/``float`` types."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return len(a) == len(b) and all(
            k in b and _strict_equal(v, b[k]) for k, v in a.items()
        )
    if isinstance(a, list):
        return len(a) == len(b) and all(
            _strict_equal(x, y) for x, y in zip(a, b, strict=True)
        )
    return bool(a == b)


def _parse_json_number(raw: str) -> int | float | None:
    """Parse a strict JSON number into ``int`` or ``float``, or ``None``."""
    if not _JSON_NUMBER_RE.match(raw):
        return None
    try:
        if "." in raw or "e" in raw or "E" in raw:
            return float(raw)
        return int(raw)
    except ValueError:
        return None


def _parse_complete_primitive(raw: str) -> Any:
    """Parse a complete JSON primitive, returning ``_NO_VALUE`` if invalid."""
    if raw in _LITERAL_VALUES:
        return _LITERAL_VALUES[raw]
    num = _parse_json_number(raw)
    return _NO_VALUE if num is None else num


def _parse_partial_primitive(raw: str) -> Any:
    """Parse a possibly truncated primitive, returning ``_NO_VALUE`` if incomplete."""
    if raw in _LITERAL_VALUES:
        return _LITERAL_VALUES[raw]
    if not raw or not all(c in _NUMBER_CHARS for c in raw):
        return _NO_VALUE
    candidate = raw
    while candidate and candidate[-1] in ".eE+-":
        candidate = candidate[:-1]
    if not candidate or candidate == "-":
        return _NO_VALUE
    num = _parse_json_number(candidate)
    return _NO_VALUE if num is None else num


class _ContainerFrame:
    """Active JSON object or array container on the parser stack."""

    __slots__ = ("active_key", "container", "is_obj", "pending_key", "state")

    def __init__(self, container: dict[str, Any] | list[Any], is_obj: bool) -> None:
        self.container: dict[str, Any] | list[Any] = container
        self.is_obj: bool = is_obj
        self.state: int = _OBJ_START if is_obj else _ARR_START
        self.pending_key: str | None = None
        self.active_key: str | None = None


class _PartialJsonTreeParser:
    """Incremental partial JSON parser that updates Python containers directly.

    Scans only newly arrived characters on each ``advance()`` call, keeps
    uncommitted strings and primitives off the internal container until
    completed, tracks whether any visible snapshot value changed, and produces
    path-isolated snapshots via shallow copies along the active container stack.
    """

    __slots__ = (
        "_done",
        "_escape",
        "_failed",
        "_in_key_string",
        "_in_primitive",
        "_in_string",
        "_pending_high_surrogate",
        "_prim_chars",
        "_prim_value",
        "_prim_visible",
        "_root",
        "_stack",
        "_str_parts",
        "_unicode_buf",
        "_unicode_remaining",
    )

    def __init__(self) -> None:
        self._stack: list[_ContainerFrame] = []
        self._root: dict[str, Any] | list[Any] | None = None
        self._done: bool = False
        self._failed: bool = False
        self._in_string: bool = False
        self._in_key_string: bool = False
        self._escape: bool = False
        self._unicode_remaining: int = 0
        self._unicode_buf: list[str] = []
        self._pending_high_surrogate: int | None = None
        self._str_parts: list[str] = []
        self._in_primitive: bool = False
        self._prim_chars: list[str] = []
        self._prim_visible: bool = False
        self._prim_value: Any = None

    @property
    def done(self) -> bool:
        """Whether the root container has been closed."""
        return self._done

    @property
    def failed(self) -> bool:
        """Whether unrecoverable syntax or nesting depth failure occurred."""
        return self._failed

    @property
    def has_snapshot(self) -> bool:
        """Whether a valid partial or complete root container is available."""
        return not self._failed and self._root is not None

    def _current_string(self) -> str:
        """Materialize the currently accumulating string value."""
        parts = self._str_parts
        high = self._pending_high_surrogate
        if high is None:
            if not parts:
                return ""
            if len(parts) == 1:
                return parts[0]
            return "".join(parts)
        suffix = chr(high)
        if not parts:
            return suffix
        return "".join(parts) + suffix

    def _flush_high_surrogate(self) -> None:
        if self._pending_high_surrogate is not None:
            self._str_parts.append(chr(self._pending_high_surrogate))
            self._pending_high_surrogate = None

    def advance(self, chunk: str, start: int = 0, end: int | None = None) -> bool:
        """Scan *chunk[start:end]*; return whether visible snapshot content changed."""
        if self._done or self._failed:
            return False

        n = len(chunk) if end is None else end
        i = start
        if i >= n:
            return False

        changed = False
        stack = self._stack
        in_string = self._in_string
        in_key_string = self._in_key_string
        escape = self._escape
        unicode_remaining = self._unicode_remaining
        unicode_buf = self._unicode_buf
        str_parts = self._str_parts
        in_primitive = self._in_primitive
        prim_chars = self._prim_chars

        def _commit_value(val: Any) -> None:
            top = stack[-1]
            container = top.container
            if isinstance(container, dict):
                key = top.pending_key
                if key is not None:
                    container[key] = val
                top.pending_key = None
                top.state = _OBJ_AFTER_VAL
            else:
                container.append(val)
                top.state = _ARR_AFTER_VAL

        def _start_primitive(first_ch: str) -> None:
            nonlocal in_primitive
            in_primitive = True
            prim_chars.clear()
            prim_chars.append(first_ch)
            top = stack[-1]
            container = top.container
            if isinstance(container, dict):
                key = top.pending_key
                if key is not None and key in container:
                    self._prim_visible = True
                    self._prim_value = container[key]
                else:
                    self._prim_visible = False
                    self._prim_value = None
            else:
                self._prim_visible = False
                self._prim_value = None

        def _start_value_string() -> bool:
            nonlocal in_string, in_key_string
            in_string = True
            in_key_string = False
            str_parts.clear()
            self._pending_high_surrogate = None
            top = stack[-1]
            container = top.container
            if isinstance(container, dict):
                key = top.pending_key
                return key not in container or not _strict_equal(container[key], "")
            return True

        def _open_nested(is_obj: bool) -> bool:
            nonlocal changed
            if len(stack) >= _MAX_NESTING_DEPTH:
                self._failed = True
                return False
            child: dict[str, Any] | list[Any] = {} if is_obj else []
            top = stack[-1]
            container = top.container
            if isinstance(container, dict):
                key = top.pending_key
                if key is not None:
                    if key not in container or not _strict_equal(container[key], child):
                        changed = True
                    container[key] = child
                    top.active_key = key
                top.pending_key = None
                top.state = _OBJ_AFTER_VAL
            else:
                container.append(child)
                top.state = _ARR_AFTER_VAL
                changed = True
            stack.append(_ContainerFrame(child, is_obj))
            return True

        def _close_top() -> bool:
            stack.pop()
            if not stack:
                self._done = True
                return True
            parent = stack[-1]
            if parent.is_obj:
                parent.active_key = None
                parent.state = _OBJ_AFTER_VAL
            else:
                parent.state = _ARR_AFTER_VAL
            return False

        while i < n:
            ch = chunk[i]

            if in_string:
                if not escape and unicode_remaining == 0:
                    run = _PLAIN_STRING_RUN.match(chunk, i, n)
                    if run is not None:
                        if self._pending_high_surrogate is not None:
                            self._flush_high_surrogate()
                        str_parts.append(run.group())
                        if not in_key_string:
                            changed = True
                        i = run.end()
                        continue

                if escape:
                    escape = False
                    if ch == "u":
                        unicode_remaining = 4
                        unicode_buf.clear()
                    else:
                        mapped = _SIMPLE_ESCAPES.get(ch)
                        if mapped is None:
                            self._failed = True
                            return False
                        if self._pending_high_surrogate is not None:
                            self._flush_high_surrogate()
                        str_parts.append(mapped)
                        if not in_key_string:
                            changed = True
                elif unicode_remaining > 0:
                    if ch not in _HEX_DIGITS:
                        self._failed = True
                        return False
                    unicode_buf.append(ch)
                    unicode_remaining -= 1
                    if unicode_remaining == 0:
                        code = int("".join(unicode_buf), 16)
                        unicode_buf.clear()
                        high = self._pending_high_surrogate
                        if 0xD800 <= code <= 0xDBFF:
                            if high is not None:
                                str_parts.append(chr(high))
                            self._pending_high_surrogate = code
                            if not in_key_string:
                                changed = True
                        elif 0xDC00 <= code <= 0xDFFF and high is not None:
                            combined = (
                                0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00)
                            )
                            self._pending_high_surrogate = None
                            str_parts.append(chr(combined))
                            if not in_key_string:
                                changed = True
                        else:
                            if high is not None:
                                str_parts.append(chr(high))
                                self._pending_high_surrogate = None
                            str_parts.append(chr(code))
                            if not in_key_string:
                                changed = True
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                    if self._pending_high_surrogate is not None:
                        self._flush_high_surrogate()
                    val_str = self._current_string()
                    str_parts.clear()
                    if in_key_string:
                        in_key_string = False
                        stack[-1].pending_key = val_str
                        stack[-1].state = _OBJ_AFTER_KEY
                    else:
                        _commit_value(val_str)
                else:
                    # Unescaped control character (< 0x20) is invalid in JSON strings.
                    self._failed = True
                    return False
                i += 1
                continue

            if in_primitive:
                if ch in _WHITESPACE or ch in (",", "}", "]"):
                    raw = "".join(prim_chars)
                    prim_chars.clear()
                    in_primitive = False
                    parsed = _parse_complete_primitive(raw)
                    if parsed is _NO_VALUE:
                        self._failed = True
                        return False
                    if not self._prim_visible or not _strict_equal(
                        self._prim_value, parsed
                    ):
                        changed = True
                    _commit_value(parsed)
                    # Fall through to process this delimiter character.
                else:
                    prim_chars.append(ch)
                    i += 1
                    continue

            if ch in _WHITESPACE:
                i += 1
                continue

            if not stack:
                if ch == "{":
                    root_obj: dict[str, Any] = {}
                    self._root = root_obj
                    stack.append(_ContainerFrame(root_obj, True))
                    changed = True
                    i += 1
                    continue
                if ch == "[":
                    root_arr: list[Any] = []
                    self._root = root_arr
                    stack.append(_ContainerFrame(root_arr, False))
                    changed = True
                    i += 1
                    continue
                self._failed = True
                return False

            top = stack[-1]
            state = top.state

            if top.is_obj:
                if state in (_OBJ_START, _OBJ_AFTER_COMMA):
                    if ch == '"':
                        in_string = True
                        in_key_string = True
                        str_parts.clear()
                        self._pending_high_surrogate = None
                        top.state = _OBJ_KEY
                        i += 1
                        continue
                    if ch == "}":
                        if _close_top():
                            self._in_string = False
                            self._in_primitive = False
                            return changed
                        i += 1
                        continue
                    self._failed = True
                    return False

                if state == _OBJ_AFTER_KEY:
                    if ch == ":":
                        top.state = _OBJ_EXPECT_VAL
                        i += 1
                        continue
                    self._failed = True
                    return False

                if state == _OBJ_EXPECT_VAL:
                    if ch == "{":
                        if not _open_nested(True):
                            return False
                        i += 1
                        continue
                    if ch == "[":
                        if not _open_nested(False):
                            return False
                        i += 1
                        continue
                    if ch == '"':
                        if _start_value_string():
                            changed = True
                        i += 1
                        continue
                    if ch in (",", "}", "]"):
                        self._failed = True
                        return False
                    _start_primitive(ch)
                    i += 1
                    continue

                if state == _OBJ_AFTER_VAL:
                    if ch == ",":
                        top.state = _OBJ_AFTER_COMMA
                        i += 1
                        continue
                    if ch == "}":
                        if _close_top():
                            self._in_string = False
                            self._in_primitive = False
                            return changed
                        i += 1
                        continue
                    self._failed = True
                    return False
            else:
                if state in (_ARR_START, _ARR_AFTER_COMMA):
                    if ch == "]":
                        if _close_top():
                            self._in_string = False
                            self._in_primitive = False
                            return changed
                        i += 1
                        continue
                    if ch == "{":
                        if not _open_nested(True):
                            return False
                        i += 1
                        continue
                    if ch == "[":
                        if not _open_nested(False):
                            return False
                        i += 1
                        continue
                    if ch == '"':
                        if _start_value_string():
                            changed = True
                        i += 1
                        continue
                    if ch in (",", "}"):
                        self._failed = True
                        return False
                    _start_primitive(ch)
                    i += 1
                    continue

                if state == _ARR_AFTER_VAL:
                    if ch == ",":
                        top.state = _ARR_AFTER_COMMA
                        i += 1
                        continue
                    if ch == "]":
                        if _close_top():
                            self._in_string = False
                            self._in_primitive = False
                            return changed
                        i += 1
                        continue
                    self._failed = True
                    return False

        self._in_string = in_string
        self._in_key_string = in_key_string
        self._escape = escape
        self._unicode_remaining = unicode_remaining
        self._in_primitive = in_primitive

        # If we ended mid-primitive, check whether its partial value changed.
        if in_primitive:
            raw = "".join(prim_chars)
            partial = _parse_partial_primitive(raw)
            if partial is not _NO_VALUE:
                eff_visible = True
                eff_value = partial
            else:
                top = stack[-1]
                container = top.container
                if isinstance(container, dict):
                    key = top.pending_key
                    if key is not None and key in container:
                        eff_visible = True
                        eff_value = container[key]
                    else:
                        eff_visible = False
                        eff_value = None
                else:
                    eff_visible = False
                    eff_value = None

            if eff_visible != self._prim_visible or (
                eff_visible and not _strict_equal(eff_value, self._prim_value)
            ):
                changed = True
                self._prim_visible = eff_visible
                self._prim_value = eff_value

        return changed

    def snapshot(self) -> dict[str, Any] | list[Any] | None:
        """Return a path-isolated partial ``dict`` or ``list`` snapshot, or ``None``."""
        if self._failed or self._root is None:
            return None
        stack = self._stack
        if not stack:
            return self._root.copy()

        # Copy the active leaf container and overlay any uncommitted value.
        leaf_frame = stack[-1]
        leaf_copy: dict[str, Any] | list[Any] = leaf_frame.container.copy()

        if self._in_string and not self._in_key_string:
            val_str = self._current_string()
            if isinstance(leaf_copy, dict):
                key = leaf_frame.pending_key
                if key is not None:
                    leaf_copy[key] = val_str
            else:
                leaf_copy.append(val_str)
        elif self._in_primitive:
            raw = "".join(self._prim_chars)
            partial = _parse_partial_primitive(raw)
            if partial is not _NO_VALUE:
                if isinstance(leaf_copy, dict):
                    key = leaf_frame.pending_key
                    if key is not None:
                        leaf_copy[key] = partial
                else:
                    leaf_copy.append(partial)

        # Shallow-copy each ancestor along the active container path.
        child: dict[str, Any] | list[Any] = leaf_copy
        for depth in range(len(stack) - 2, -1, -1):
            frame = stack[depth]
            parent_copy: dict[str, Any] | list[Any] = frame.container.copy()
            if isinstance(parent_copy, dict):
                active_key = frame.active_key
                if active_key is not None:
                    parent_copy[active_key] = child
            else:
                parent_copy[-1] = child
            child = parent_copy

        return child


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

    __slots__ = (
        "_active_end",
        "_active_start",
        "_chunks",
        "_fed_pos",
        "_fence_body_opener",
        "_fence_close_idx",
        "_fence_idx",
        "_fence_inline_opener",
        "_fence_nl",
        "_plain_opener",
        "_revision",
        "_tail",
        "_text_cache",
        "_total_len",
        "_tree",
    )

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._text_cache: str | None = None
        self._total_len: int = 0
        self._tail: str = ""
        self._plain_opener: int = -1
        self._fence_idx: int = -1
        self._fence_nl: int = -1
        self._fence_close_idx: int = -1
        self._fence_inline_opener: int = -1
        self._fence_body_opener: int = -1
        self._active_start: int = -1
        self._active_end: int | None = None
        self._fed_pos: int = 0
        self._tree: _PartialJsonTreeParser = _PartialJsonTreeParser()
        self._revision: int = 0

    def _update_framing(self, delta: str, chunk_start: int) -> None:
        """Incrementally track opener and markdown fence offsets in O(len(delta))."""
        if self._plain_opener == -1:
            idx = _find_first_opener(delta)
            if idx != -1:
                self._plain_opener = chunk_start + idx

        tail = self._tail
        tail_start = chunk_start - len(tail)
        window: str | None = None

        if self._fence_idx == -1:
            window = tail + delta if tail else delta
            f_idx = window.find(_FENCE)
            if f_idx != -1:
                self._fence_idx = tail_start + f_idx

        if self._fence_idx != -1 and self._fence_nl == -1:
            after_fence = self._fence_idx + len(_FENCE)
            rel_start = max(0, after_fence - chunk_start)
            nl = delta.find("\n", rel_start)
            if nl != -1:
                self._fence_nl = chunk_start + nl
            elif self._fence_inline_opener == -1:
                inline_idx = _find_first_opener(delta, rel_start)
                if inline_idx != -1:
                    self._fence_inline_opener = chunk_start + inline_idx

        if self._fence_nl != -1 and self._fence_close_idx == -1:
            body_start = self._fence_nl + 1
            if window is None:
                window = tail + delta if tail else delta
            search_from = max(0, body_start - tail_start)
            c_idx = window.find(_FENCE, search_from)
            if c_idx != -1:
                self._fence_close_idx = tail_start + c_idx

            if self._fence_body_opener == -1:
                rel_start = max(0, body_start - chunk_start)
                rel_end = (
                    None
                    if self._fence_close_idx == -1
                    else max(rel_start, self._fence_close_idx - chunk_start)
                )
                if rel_end is None or rel_end > rel_start:
                    body_idx = _find_first_opener(delta, rel_start, rel_end)
                    if body_idx != -1:
                        self._fence_body_opener = chunk_start + body_idx

        if len(delta) >= 2:
            self._tail = delta[-2:]
        else:
            combined = tail + delta
            self._tail = combined[-2:]

    def _desired_slice(self) -> tuple[int, int | None] | None:
        """Compute active ``(start, end)`` slice offsets for markdown fence rules."""
        if self._fence_idx != -1:
            if self._fence_nl != -1:
                if self._fence_body_opener != -1:
                    end = self._fence_close_idx if self._fence_close_idx != -1 else None
                    return (self._fence_body_opener, end)
            else:
                if self._fence_inline_opener != -1:
                    return (self._fence_inline_opener, None)
                return None

        if self._plain_opener != -1:
            return (self._plain_opener, None)
        return None

    def feed(self, delta: str) -> dict[str, Any] | list[Any] | None:
        """Append *delta* and return the latest parsed partial snapshot, or ``None``.

        Snapshots share the nested values that are already complete, so treat each
        one as read-only and copy it before changing it.
        """
        chunk_start = self._total_len
        if delta:
            self._chunks.append(delta)
            self._text_cache = None
            self._total_len = chunk_start + len(delta)
            self._update_framing(delta, chunk_start)

        desired = self._desired_slice()
        if desired is None:
            return None

        start, end = desired
        target_end = self._total_len if end is None else min(self._total_len, end)

        if start == self._active_start and target_end >= self._fed_pos:
            # Steady state: feed only the newly arrived characters in delta.
            self._active_end = end
            if target_end > self._fed_pos and delta:
                rel_start = self._fed_pos - chunk_start
                rel_end = target_end - chunk_start
                if rel_start < 0:
                    # Fallback if _active_start was set prior to chunk_start.
                    full = self.text
                    changed = self._tree.advance(full, self._fed_pos, target_end)
                else:
                    changed = self._tree.advance(delta, rel_start, rel_end)
                self._fed_pos = target_end
                if changed and self._tree.has_snapshot:
                    self._revision += 1
            return self._tree.snapshot()

        # Rare transition (e.g. markdown fence appeared after preamble bracket,
        # or a closing fence split across chunk boundaries shortened the slice).
        prev_snap = self._tree.snapshot()
        self._active_start = start
        self._active_end = end
        self._tree = _PartialJsonTreeParser()
        full = self.text
        self._tree.advance(full, start, target_end)
        self._fed_pos = target_end
        snap = self._tree.snapshot()
        if snap is not None and (
            prev_snap is None or not _strict_equal(prev_snap, snap)
        ):
            self._revision += 1
        return snap

    @property
    def revision(self) -> int:
        """Monotonic integer revision incremented only when visible snapshot changes."""
        return self._revision

    @property
    def text(self) -> str:
        """Return all text accumulated so far."""
        if self._text_cache is None:
            self._text_cache = "".join(self._chunks)
        return self._text_cache

    def reset(self) -> None:
        """Clear accumulated text and parser state for a new attempt or round."""
        self._chunks.clear()
        self._text_cache = None
        self._total_len = 0
        self._tail = ""
        self._plain_opener = -1
        self._fence_idx = -1
        self._fence_nl = -1
        self._fence_close_idx = -1
        self._fence_inline_opener = -1
        self._fence_body_opener = -1
        self._active_start = -1
        self._active_end = None
        self._fed_pos = 0
        self._tree = _PartialJsonTreeParser()
        self._revision = 0
