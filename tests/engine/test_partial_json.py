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
        text = 'See [1].\n```json\n{"a": "x\\u0041\\"", "b": [1.5, {"c": null}]}\n```'
        parser = PartialJsonParser()
        for end in range(size, len(text) + size, size):
            snapshot = parser.feed(text[end - size : end])
            assert snapshot == parse_partial_json(text[:end])
        assert snapshot == {"a": 'xA"', "b": [1.5, {"c": None}]}

    def test_snapshot_key_distinguishes_int_and_bool(self) -> None:
        assert _snapshot_key({"a": 1}) != _snapshot_key({"a": True})
        assert _snapshot_key({"a": 0}) != _snapshot_key({"a": False})

    def test_revision_increments_only_on_visible_changes(self) -> None:
        parser = PartialJsonParser()
        assert parser.revision == 0

        # Non-JSON preamble does not advance revision
        assert parser.feed("Thinking... ") is None
        assert parser.revision == 0

        # Opening container advances revision
        assert parser.feed("{") == {}
        assert parser.revision == 1

        # Whitespace, incomplete key, colon do not change visible snapshot
        for noop in (" ", '"ke', 'y"', ":", " "):
            assert parser.feed(noop) == {}
            assert parser.revision == 1

        # Value string opening and characters advance revision
        assert parser.feed('"') == {"key": ""}
        assert parser.revision == 2
        assert parser.feed("hi") == {"key": "hi"}
        assert parser.revision == 3

        # Truncated escapes do not advance revision until complete
        assert parser.feed("\\") == {"key": "hi"}
        assert parser.revision == 3
        assert parser.feed("u00") == {"key": "hi"}
        assert parser.revision == 3
        assert parser.feed("41") == {"key": "hiA"}
        assert parser.revision == 4

        # Closing quote, comma, next incomplete key/literal do not advance revision
        for noop in ('"', ",", ' "flag":', " t", "r", "u"):
            assert parser.feed(noop) == {"key": "hiA"}
            assert parser.revision == 4

        # Completing literal advances revision
        assert parser.feed("e") == {"key": "hiA", "flag": True}
        assert parser.revision == 5

        # Partial number decimal/exponent suffix does not advance revision
        assert parser.feed(', "n": 12') == {"key": "hiA", "flag": True, "n": 12}
        assert parser.revision == 6
        assert parser.feed(".") == {"key": "hiA", "flag": True, "n": 12}
        assert parser.revision == 6
        assert parser.feed("5") == {"key": "hiA", "flag": True, "n": 12.5}
        assert parser.revision == 7

        # Closing container and trailing prose do not advance revision
        assert parser.feed("}") == {"key": "hiA", "flag": True, "n": 12.5}
        assert parser.revision == 7
        assert parser.feed(" done!") == {"key": "hiA", "flag": True, "n": 12.5}
        assert parser.revision == 7

        parser.reset()
        assert parser.revision == 0

    def test_revision_distinguishes_int_bool_and_float(self) -> None:
        parser = PartialJsonParser()
        assert parser.feed('{"a": 1') == {"a": 1}
        rev1 = parser.revision
        assert parser.feed(', "a": true') == {"a": True}
        assert parser.revision > rev1

        parser2 = PartialJsonParser()
        assert parser2.feed('{"a": 0') == {"a": 0}
        rev2 = parser2.revision
        assert parser2.feed(', "a": false') == {"a": False}
        assert parser2.revision > rev2

        parser3 = PartialJsonParser()
        assert parser3.feed('{"a": 1') == {"a": 1}
        rev3 = parser3.revision
        assert parser3.feed(', "a": 1.0') == {"a": 1.0}
        assert parser3.revision > rev3

    def test_snapshot_isolation_against_caller_mutation(self) -> None:
        parser = PartialJsonParser()
        snap1 = parser.feed('{"items": [{"name": "a"')
        assert isinstance(snap1, dict)
        assert snap1 == {"items": [{"name": "a"}]}

        # Mutate root, active list, and active leaf dict in-place
        snap1["injected"] = True
        snap1["items"].append({"corrupted": 1})
        snap1["items"][0]["name"] = "MUTATED"

        snap2 = parser.feed(', "score": 10}, {"name": "b"}]}')
        assert snap2 == {"items": [{"name": "a", "score": 10}, {"name": "b"}]}

        # Mutating the completed snapshot also does not corrupt internal root
        assert isinstance(snap2, dict)
        snap2["extra"] = "bad"
        snap3 = parser.feed(" trailing prose")
        assert snap3 == {"items": [{"name": "a", "score": 10}, {"name": "b"}]}

    @pytest.mark.parametrize("size", [1, 2, 5])
    def test_surrogate_pairs_escaped_keys_and_split_closing_fence(
        self, size: int
    ) -> None:
        payloads = [
            '{"emoji": "\\uD83D\\uDE00", "k\\"1": "a\\\\b\\t\\n"}',
            '```json\n{"a": "hi```',
            'See [1].\n```json\n{"a": 1, "b": [true, false, null, -0.5, 1e2]}\n```',
        ]
        for text in payloads:
            parser = PartialJsonParser()
            last_key: str | None = None
            last_rev = 0
            for end in range(size, len(text) + size, size):
                snap = parser.feed(text[end - size : end])
                expected = parse_partial_json(text[:end])
                assert snap == expected
                if snap is not None:
                    key = _snapshot_key(snap)
                    if key != last_key:
                        assert parser.revision > last_rev
                        last_key = key
                        last_rev = parser.revision
                    else:
                        assert parser.revision == last_rev

    def test_invalid_escapes_control_chars_numbers_and_depth_boundary(self) -> None:
        for bad in (
            '{"a": "bad\\x"}',
            '{"a": "raw\nnewline"}',
            '{"a": 01}',
            '{"a": +1}',
            '{"a": 1., "b": 2}',
            "{,}",
            "[,]",
        ):
            assert parse_partial_json(bad) is None

        # Exact nesting depth boundary: 256 succeeds, 257 fails safely
        assert parse_partial_json("[" * 256) is not None
        assert parse_partial_json("[" * 257) is None

    def test_linear_streaming_performance_regression(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json
        import sys
        import time

        from executionkit.engine.partial_json import _PartialJsonTreeParser

        orig_advance = _PartialJsonTreeParser.advance

        def _run(n_items: int) -> tuple[float, int, int, int, object]:
            items = [
                {
                    "id": i,
                    "name": f"item_{i:04d}",
                    "active": i % 2 == 0,
                    "score": round(i * 1.25, 2),
                }
                for i in range(n_items)
            ]
            payload = json.dumps({"items": items})
            chunks = [payload[i : i + 4] for i in range(0, len(payload), 4)]
            scanned_chars = 0

            def _counting_advance(
                self_tree: _PartialJsonTreeParser,
                chunk: str,
                start: int = 0,
                end: int | None = None,
            ) -> bool:
                nonlocal scanned_chars
                stop = len(chunk) if end is None else end
                scanned_chars += max(0, stop - start)
                return orig_advance(self_tree, chunk, start, end)

            monkeypatch.setattr(_PartialJsonTreeParser, "advance", _counting_advance)
            parser = PartialJsonParser()
            t0 = time.perf_counter()
            last_rev = 0
            emitted = 0
            last_snap: object = None
            for chunk in chunks:
                snap = parser.feed(chunk)
                if snap is not None and parser.revision != last_rev:
                    last_rev = parser.revision
                    emitted += 1
                    last_snap = snap
            return (
                time.perf_counter() - t0,
                emitted,
                scanned_chars,
                len(payload),
                last_snap,
            )

        t_20kb, emitted_20kb, scanned_20kb, len_20kb, snap_20kb = _run(300)
        t_40kb, emitted_40kb, scanned_40kb, len_40kb, snap_40kb = _run(600)

        assert emitted_20kb > 2000
        assert emitted_40kb > 4000
        assert isinstance(snap_20kb, dict) and len(snap_20kb["items"]) == 300
        assert isinstance(snap_40kb, dict) and len(snap_40kb["items"]) == 600
        # Each character must be scanned at most once (O(N), never quadratic rescans).
        assert scanned_20kb <= len_20kb
        assert scanned_40kb <= len_40kb

        # Detect coverage/tracing overhead so the wall-clock guard stays strict
        # both in plain runs (< 1.0s) and under branch-coverage CI (< 10.0s).
        monitoring = getattr(sys, "monitoring", None)
        traced = sys.gettrace() is not None or (
            monitoring is not None
            and monitoring.get_tool(monitoring.COVERAGE_ID) is not None
        )
        max_seconds = 10.0 if traced else 1.0
        assert t_40kb < max_seconds, (
            f"40 KB stream took {t_40kb:.3f}s (expected < {max_seconds:.1f}s)"
        )
        # Doubling 20 KB -> 40 KB must scale near linearly, not quadratically (~3.9x).
        ratio = t_40kb / max(t_20kb, 1e-6)
        assert ratio < 3.0, (
            f"40KB/20KB scaling ratio was {ratio:.2f}x (expected < 3.0x)"
        )
