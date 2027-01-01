"""Tests for the stdlib incremental partial JSON parser."""

from __future__ import annotations

import pytest

from executionkit.engine.partial_json import (
    PartialJsonParser,
    _snapshot_key,
    parse_partial_json,
)


class TestParsePartialJson:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", None),
            ("   \n\t ", None),
            ("Here is your answer:\n", None),
            ("{", {}),
            ("[", []),
            ('{"', {}),
            ('{"ke', {}),
            ('{"key"', {}),
            ('{"key":', {}),
            ('{"key": ', {}),
            ('{"key": "va', {"key": "va"}),
            ('{"key": "val"', {"key": "val"}),
            ('{"key": "val",', {"key": "val"}),
            ('{"key": "val", "next', {"key": "val"}),
            ('{"key": "val", "next":', {"key": "val"}),
            ('{"key": "val", "next": 42', {"key": "val", "next": 42}),
            ('{"key": "val", "next": 42}', {"key": "val", "next": 42}),
            # Trailing commas before explicit closers
            ('{"a": 1,}', {"a": 1}),
            ("[1, 2,]", [1, 2]),
            # Truncated escape sequences
            ('{"a": "hello\\', {"a": "hello"}),
            ('{"a": "hello\\"', {"a": 'hello"'}),
            ('{"a": "hello\\\\', {"a": "hello\\"}),
            ('{"a": "hello\\u', {"a": "hello"}),
            ('{"a": "hello\\u00', {"a": "hello"}),
            ('{"a": "hello\\u004', {"a": "hello"}),
            ('{"a": "hello\\u0041', {"a": "helloA"}),
            ('{"a": "line1\\nline2', {"a": "line1\nline2"}),
            # Incomplete primitives and numbers
            ('{"a": t', {}),
            ('{"a": tr', {}),
            ('{"a": tru', {}),
            ('{"a": true', {"a": True}),
            ('{"a": f', {}),
            ('{"a": fals', {}),
            ('{"a": false', {"a": False}),
            ('{"a": n', {}),
            ('{"a": nul', {}),
            ('{"a": null', {"a": None}),
            ('{"a": -', {}),
            ('{"a": 12', {"a": 12}),
            ('{"a": 12.', {"a": 12}),
            ('{"a": 12.5', {"a": 12.5}),
            ('{"a": 1e', {"a": 1}),
            ('{"a": 1e+', {"a": 1}),
            ('{"a": 1e2', {"a": 100.0}),
            # Nested arrays and objects
            ('{"items": [', {"items": []}),
            ('{"items": [1, 2,', {"items": [1, 2]}),
            ('{"items": [1, tr', {"items": [1]}),
            (
                '{"items": [{"name": "a"}, {"name": "b',
                {"items": [{"name": "a"}, {"name": "b"}]},
            ),
            ('[{"a": 1}, {"b":', [{"a": 1}, {}]),
            ("[[1, 2], [3", [[1, 2], [3]]),
            # Markdown fences (open, closed, with preamble)
            ("```json\n", None),
            ('```json\n{"a": "hi', {"a": "hi"}),
            ('Sure!\n```json\n{"a": 1, "b": "x"\n```', {"a": 1, "b": "x"}),
            ("```\n[1, 2, 3", [1, 2, 3]),
            ('```json{"a": 1', {"a": 1}),
            # Trailing prose after balanced root
            ('{"a": 1} thanks!', {"a": 1}),
            # Structural chars inside strings
            ('{"s": "a}b]c:d,e', {"s": "a}b]c:d,e"}),
        ],
    )
    def test_partial_cases(self, text: str, expected: object) -> None:
        assert parse_partial_json(text) == expected

    def test_deeply_nested_input_does_not_raise(self) -> None:
        deep = "[" * 2000
        assert parse_partial_json(deep) is None

    def test_malformed_input_returns_none_without_raising(self) -> None:
        for bad in (
            "{bad}",
            '{"a": 1 "b": 2}',
            '{"a" 1}',
            "[1 2]",
            '{"a": "bad\\u12zz"}',
        ):
            assert parse_partial_json(bad) is None


class TestPartialJsonParser:
    def test_incremental_char_by_char_feed(self) -> None:
        payload = '{"city": "Austin", "temp_c": 21}'
        parser = PartialJsonParser()
        snapshots: list[object] = []
        last_key: str | None = None

        for ch in payload:
            snap = parser.feed(ch)
            if snap is not None:
                key = _snapshot_key(snap)
                if key != last_key:
                    last_key = key
                    snapshots.append(snap)

        assert snapshots[0] == {}
        assert {"city": "A"} in snapshots
        assert {"city": "Austin"} in snapshots
        assert {"city": "Austin", "temp_c": 2} in snapshots
        assert snapshots[-1] == {"city": "Austin", "temp_c": 21}
        assert parser.text == payload

        parser.reset()
        assert parser.text == ""
        assert parser.feed("") is None

    @pytest.mark.parametrize("size", [1, 3, 7])
    def test_feeding_in_chunks_matches_parsing_the_whole_text(self, size: int) -> None:
        # The bracket in the preamble is not the JSON, which a later fence shows.
        text = (
            'See [1].\n```json\n{"a": "x\\u0041\\"", "b": [1.5, {"c": null}]}\n```'
        )
        parser = PartialJsonParser()
        for end in range(size, len(text) + size, size):
            snapshot = parser.feed(text[end - size : end])
            assert snapshot == parse_partial_json(text[:end])
        assert snapshot == {"a": 'xA"', "b": [1.5, {"c": None}]}

    def test_snapshot_key_distinguishes_int_and_bool(self) -> None:
        assert _snapshot_key({"a": 1}) != _snapshot_key({"a": True})
        assert _snapshot_key({"a": 0}) != _snapshot_key({"a": False})
