"""Tests for typed multimodal content parts, serialization, and pattern support."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

import executionkit
from executionkit import (
    AudioPart,
    ContentPart,
    DocumentPart,
    ImagePart,
    Kit,
    MockProvider,
    PermanentError,
    Provider,
    TextPart,
    Tool,
    UserPrompt,
    consensus,
    consensus_sync,
    react_loop,
    react_loop_sync,
    refine_loop,
    refine_loop_sync,
    stream_react_loop,
    structured,
    structured_sync,
)
from executionkit.claude_sdk import _split_messages
from executionkit.engine.messages import serialize_content, user_message
from executionkit.protocols import LLMResponse, ToolCall
from executionkit.routing import _extract_prompt

if TYPE_CHECKING:
    from pathlib import Path


@dataclass
class _Invoice:
    vendor: str
    total: float


# ---------------------------------------------------------------------------
# Content part types & constructors
# ---------------------------------------------------------------------------


class TestTextPart:
    def test_to_content_block_and_immutability(self) -> None:
        part = TextPart("Describe this image")
        assert part.to_content_block() == {
            "type": "text",
            "text": "Describe this image",
        }
        with pytest.raises(AttributeError):
            part.text = "mutated"  # type: ignore[misc]


class TestImagePart:
    def test_from_url_with_and_without_detail(self) -> None:
        basic = ImagePart.from_url("https://example.com/a.png")
        assert basic.to_content_block() == {
            "type": "image_url",
            "image_url": {"url": "https://example.com/a.png"},
        }

        detailed = ImagePart.from_url("http://example.com/b.jpg", detail="high")
        assert detailed.to_content_block() == {
            "type": "image_url",
            "image_url": {"url": "http://example.com/b.jpg", "detail": "high"},
        }

        data_uri = ImagePart.from_url("data:image/png;base64,AAAA", detail="low")
        assert data_uri.url == "data:image/png;base64,AAAA"

    def test_from_bytes_encodes_base64_data_uri(self) -> None:
        raw = b"\x89PNG\r\n\x1a\nfake"
        part = ImagePart.from_bytes(raw, media_type="IMAGE/PNG", detail="auto")
        expected_b64 = base64.b64encode(raw).decode("ascii")
        assert part.media_type == "image/png"
        assert part.url == f"data:image/png;base64,{expected_b64}"
        assert part.to_content_block() == {
            "type": "image_url",
            "image_url": {
                "url": f"data:image/png;base64,{expected_b64}",
                "detail": "auto",
            },
        }

    def test_from_path_reads_and_infers_mime_type(self, tmp_path: Path) -> None:
        img = tmp_path / "shot.webp"
        raw = b"RIFFxxxxWEBP"
        img.write_bytes(raw)

        part = ImagePart.from_path(img, detail="high")
        expected_b64 = base64.b64encode(raw).decode("ascii")
        assert part.media_type == "image/webp"
        assert part.url == f"data:image/webp;base64,{expected_b64}"
        assert part.detail == "high"

    def test_from_path_rejects_missing_directory_empty_oversized_and_unknown(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="not found"):
            ImagePart.from_path(tmp_path / "missing.png")

        with pytest.raises(ValueError, match="not a regular file"):
            ImagePart.from_path(tmp_path)

        empty = tmp_path / "empty.png"
        empty.write_bytes(b"")
        with pytest.raises(ValueError, match="empty"):
            ImagePart.from_path(empty)

        big = tmp_path / "big.png"
        big.write_bytes(b"0123456789")
        with pytest.raises(ValueError, match="exceeds maximum"):
            ImagePart.from_path(big, max_bytes=4)

        unknown = tmp_path / "blob.unknownext"
        unknown.write_bytes(b"abc")
        with pytest.raises(ValueError, match="Could not determine image MIME"):
            ImagePart.from_path(unknown)

    def test_validation_errors(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            ImagePart(url="   ")
        with pytest.raises(ValueError, match=r"ImagePart\.detail"):
            ImagePart(url="https://example.com/a.png", detail="ultra")  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="must not be empty"):
            ImagePart.from_url("  ")
        with pytest.raises(ValueError, match="missing host"):
            ImagePart.from_url("https://")
        with pytest.raises(ValueError, match="URL must start with"):
            ImagePart.from_url("ftp://example.com/a.png")
        with pytest.raises(ValueError, match="must not be empty"):
            ImagePart.from_bytes(b"", media_type="image/png")
        with pytest.raises(ValueError, match="exceeds maximum"):
            ImagePart.from_bytes(b"12345", media_type="image/png", max_bytes=3)
        with pytest.raises(ValueError, match="max_bytes must be >= 1"):
            ImagePart.from_bytes(b"1", media_type="image/png", max_bytes=0)
        with pytest.raises(ValueError, match="Unsupported image MIME type"):
            ImagePart.from_bytes(b"abc", media_type="application/pdf")
        with pytest.raises(ValueError, match="must be bytes"):
            ImagePart.from_bytes("not-bytes", media_type="image/png")  # type: ignore[arg-type]


class TestAudioPart:
    def test_from_bytes_path_and_url(self, tmp_path: Path) -> None:
        raw = b"RIFFWAVEDATA"
        part = AudioPart.from_bytes(raw, media_type="audio/wav")
        expected_b64 = base64.b64encode(raw).decode("ascii")
        assert part.to_content_block() == {
            "type": "input_audio",
            "input_audio": {"data": expected_b64, "format": "wav"},
        }

        audio_file = tmp_path / "clip.mp3"
        audio_file.write_bytes(b"ID3mp3bytes")
        from_file = AudioPart.from_path(audio_file)
        assert from_file.format == "mp3"
        assert from_file.media_type == "audio/mpeg"

        from_url = AudioPart.from_url("https://example.com/sample.flac")
        assert from_url.to_content_block() == {
            "type": "input_audio",
            "input_audio": {
                "data": "https://example.com/sample.flac",
                "format": "flac",
            },
        }

    def test_validation_errors(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            AudioPart(data="", format="wav")
        with pytest.raises(ValueError, match="Unsupported audio format"):
            AudioPart(data="AAAA", format="midi")
        with pytest.raises(ValueError, match="must not be empty"):
            AudioPart.from_bytes(b"", media_type="audio/wav")
        with pytest.raises(ValueError, match="Unsupported audio MIME type"):
            AudioPart.from_bytes(b"abc", media_type="image/png")
        with pytest.raises(ValueError, match="exceeds maximum"):
            AudioPart.from_bytes(b"abcdef", media_type="audio/wav", max_bytes=2)
        with pytest.raises(ValueError, match="not found"):
            AudioPart.from_path(tmp_path / "missing.wav")
        with pytest.raises(ValueError, match="Could not determine audio MIME"):
            AudioPart.from_url("https://example.com/audio_without_ext")

        normalized = AudioPart(data="AAAA", format="WAV")
        assert normalized.format == "wav"

    def test_os_registry_mime_overrides_and_x_flac(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows registries map .flac -> audio/x-flac, .aac -> audio/vnd.dlna.adts,
        # .webm -> video/webm, and .csv -> application/vnd.ms-excel.
        def _fake_windows_guess(url: str) -> tuple[str | None, None]:
            lower = url.lower()
            if lower.endswith(".flac"):
                return ("audio/x-flac", None)
            if lower.endswith(".aac"):
                return ("audio/vnd.dlna.adts", None)
            if lower.endswith(".webm"):
                return ("video/webm", None)
            if lower.endswith(".csv"):
                return ("application/vnd.ms-excel", None)
            return (None, None)

        monkeypatch.setattr(
            "executionkit.types.mimetypes.guess_type", _fake_windows_guess
        )

        flac_url = AudioPart.from_url("https://example.com/sample.flac?sig=1")
        assert flac_url.format == "flac"
        assert flac_url.media_type == "audio/flac"

        aac_file = tmp_path / "voice.aac"
        aac_file.write_bytes(b"AACBYTES")
        aac_part = AudioPart.from_path(aac_file)
        assert aac_part.format == "aac"
        assert aac_part.media_type == "audio/aac"

        webm_url = AudioPart.from_url("https://example.com/clip.webm")
        assert webm_url.format == "webm"
        assert webm_url.media_type == "audio/webm"

        csv_file = tmp_path / "report.csv"
        csv_file.write_bytes(b"a,b\n1,2\n")
        csv_part = DocumentPart.from_path(csv_file)
        assert csv_part.media_type == "text/csv"

        explicit_x_flac = AudioPart.from_bytes(b"fLaC", media_type="audio/x-flac")
        assert explicit_x_flac.format == "flac"
        assert explicit_x_flac.media_type == "audio/x-flac"


class TestDocumentPart:
    def test_from_bytes_path_and_url(self, tmp_path: Path) -> None:
        raw = b"%PDF-1.7\nhello"
        part = DocumentPart.from_bytes(
            raw, media_type="application/pdf", filename="invoice.pdf"
        )
        expected_b64 = base64.b64encode(raw).decode("ascii")
        assert part.to_content_block() == {
            "type": "file",
            "file": {
                "file_data": f"data:application/pdf;base64,{expected_b64}",
                "filename": "invoice.pdf",
            },
        }

        no_name = DocumentPart.from_bytes(raw, media_type="application/pdf")
        assert no_name.to_content_block() == {
            "type": "file",
            "file": {"file_data": f"data:application/pdf;base64,{expected_b64}"},
        }

        pdf_file = tmp_path / "report.pdf"
        pdf_file.write_bytes(raw)
        from_file = DocumentPart.from_path(pdf_file)
        assert from_file.filename == "report.pdf"
        assert from_file.media_type == "application/pdf"

        from_url = DocumentPart.from_url(
            "https://example.com/doc.pdf",
            filename="doc.pdf",
            media_type="application/pdf",
        )
        assert from_url.to_content_block() == {
            "type": "file",
            "file": {
                "file_data": "https://example.com/doc.pdf",
                "filename": "doc.pdf",
            },
        }

    def test_validation_errors(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            DocumentPart(file_data="")
        with pytest.raises(ValueError, match="must not be empty"):
            DocumentPart.from_bytes(b"", media_type="application/pdf")
        with pytest.raises(ValueError, match="Unsupported document MIME type"):
            DocumentPart.from_bytes(b"abc", media_type="image/png")
        with pytest.raises(ValueError, match="exceeds maximum"):
            DocumentPart.from_bytes(
                b"123456", media_type="application/pdf", max_bytes=3
            )
        with pytest.raises(ValueError, match="not found"):
            DocumentPart.from_path(tmp_path / "missing.pdf")
        with pytest.raises(ValueError, match="Unsupported document MIME type"):
            DocumentPart.from_url(
                "https://example.com/a.bin", media_type="application/octet-stream"
            )
        unknown = tmp_path / "doc.unknownext"
        unknown.write_bytes(b"hello")
        with pytest.raises(ValueError, match="Could not determine document MIME"):
            DocumentPart.from_path(unknown)


# ---------------------------------------------------------------------------
# Message serializer & user_message()
# ---------------------------------------------------------------------------


class TestMessageSerialization:
    def test_plain_string_remains_string(self) -> None:
        assert serialize_content("hello") == "hello"
        assert user_message("hello") == {"role": "user", "content": "hello"}

    def test_mixed_parts_serialize_to_openai_content_array(self) -> None:
        prompt: UserPrompt = [
            "Inspect these attachments:",
            TextPart("Describe this"),
            ImagePart.from_url("https://example.com/a.png"),
            AudioPart.from_bytes(b"wav", media_type="audio/wav"),
            DocumentPart.from_bytes(b"%PDF", media_type="application/pdf"),
        ]
        msg = user_message(prompt)
        assert msg["role"] == "user"
        assert isinstance(msg["content"], list)
        assert [block["type"] for block in msg["content"]] == [
            "text",
            "text",
            "image_url",
            "input_audio",
            "file",
        ]
        assert msg["content"][0] == {
            "type": "text",
            "text": "Inspect these attachments:",
        }
        assert msg["content"][1] == {"type": "text", "text": "Describe this"}
        assert msg["content"][2] == {
            "type": "image_url",
            "image_url": {"url": "https://example.com/a.png"},
        }

    def test_rejects_empty_sequence_raw_bytes_and_unknown_part(self) -> None:
        with pytest.raises(ValueError, match="must not be empty"):
            user_message([])
        with pytest.raises(TypeError, match="raw bytes"):
            user_message(b"raw")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Unsupported content part"):
            user_message([123])  # type: ignore[list-item]

    def test_provider_build_payload_serializes_multimodal_messages_to_json(
        self,
    ) -> None:
        provider = Provider(
            base_url="https://api.example.com/v1",
            api_key="test-key",
            model="gpt-4o",
        )
        msg = user_message(
            [
                TextPart("Summarize"),
                ImagePart.from_url("https://example.com/a.png"),
                DocumentPart.from_bytes(
                    b"%PDF-1.4", media_type="application/pdf", filename="a.pdf"
                ),
            ]
        )
        payload = provider._build_payload([msg])
        roundtrip = json.loads(json.dumps(payload))
        assert roundtrip["messages"] == [msg]


# ---------------------------------------------------------------------------
# Patterns & Kit integration
# ---------------------------------------------------------------------------


class TestMultimodalPatterns:
    async def test_structured_multimodal_extracts_and_preserves_media_on_repair(
        self,
    ) -> None:
        image = ImagePart.from_url("https://example.com/invoice.png")
        prompt: list[str | ContentPart] = [
            TextPart("Extract invoice vendor and total"),
            image,
        ]
        # 1st response: invalid JSON; 2nd response: schema error; 3rd: valid
        provider = MockProvider(
            responses=[
                "not json",
                '{"vendor": "Acme", "total": "oops"}',
                '{"vendor": "Acme", "total": 42.5}',
            ]
        )
        result = await structured(provider, prompt, schema=_Invoice, max_retries=2)
        assert result.value == _Invoice(vendor="Acme", total=42.5)
        assert result.metadata["repair_attempts"] == 2

        # Initial call prepends JSON instruction as a text block and keeps image
        first_msg = provider.calls[0].messages[0]
        assert first_msg["role"] == "user"
        assert isinstance(first_msg["content"], list)
        assert first_msg["content"][0]["type"] == "text"
        assert "JSON" in first_msg["content"][0]["text"]
        assert first_msg["content"][1] == {
            "type": "text",
            "text": "Extract invoice vendor and total",
        }
        assert first_msg["content"][2] == image.to_content_block()

        # Repair calls use multi-turn messages preserving the original media block
        for call_idx in (1, 2):
            repair_msgs = provider.calls[call_idx].messages
            assert len(repair_msgs) == 3
            assert repair_msgs[0] == first_msg
            assert repair_msgs[1]["role"] == "assistant"
            assert repair_msgs[2]["role"] == "user"
            assert "ImagePart(" not in str(repair_msgs[2]["content"])

    async def test_structured_rejects_empty_sequence_and_raw_bytes(self) -> None:
        provider = MockProvider(responses=['{"ok": true}'])
        with pytest.raises(ValueError, match="must not be empty"):
            await structured(provider, [])
        with pytest.raises(TypeError, match="raw bytes"):
            await structured(provider, b"raw")  # type: ignore[arg-type]

    async def test_consensus_multimodal(self) -> None:
        doc = DocumentPart.from_bytes(
            b"%PDF-1.7", media_type="application/pdf", filename="spec.pdf"
        )
        provider = MockProvider(responses=["yes", "yes", "no"])
        result = await consensus(
            provider,
            [TextPart("Approve?"), doc],
            num_samples=3,
        )
        assert result.value == "yes"
        assert len(provider.calls) == 3
        for call in provider.calls:
            assert call.messages == [user_message([TextPart("Approve?"), doc])]

    async def test_refine_loop_preserves_multimodal_prompt_across_iterations(
        self,
    ) -> None:
        img = ImagePart.from_url("https://example.com/diagram.png")
        prompt: list[str | ContentPart] = [TextPart("Explain diagram"), img]
        provider = MockProvider(responses=["draft", "better explanation"])
        scores = iter([0.4, 0.95])

        async def _eval(_text: str, _llm: Any) -> float:
            return next(scores)

        result = await refine_loop(
            provider,
            prompt,
            evaluator=_eval,
            target_score=0.9,
            max_iterations=2,
        )
        assert result.value == "better explanation"
        expected_user = user_message(prompt)
        assert provider.calls[0].messages == [expected_user]
        assert provider.calls[1].messages[0] == expected_user
        assert provider.calls[1].messages[1] == {
            "role": "assistant",
            "content": "draft",
        }

    async def test_react_loop_and_stream_react_loop_multimodal(self) -> None:
        img = ImagePart.from_url("https://example.com/chart.png")
        prompt: list[str | ContentPart] = [TextPart("Read chart"), img]

        async def _lookup(label: str) -> str:
            """Look up a chart value by label."""
            return f"value({label})=10"

        tool = Tool.from_function(_lookup)
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(id="tc1", name="_lookup", arguments={"label": "Q1"}),
                    ),
                ),
                LLMResponse(content="Q1 is 10"),
            ]
        )
        res = await react_loop(provider, prompt, tools=[tool])
        assert res.value == "Q1 is 10"
        assert provider.calls[0].messages[0] == user_message(prompt)
        assert res.metadata["messages"][0] == user_message(prompt)

        stream_provider = MockProvider(responses=["Streamed chart answer"])
        stream_res = await stream_react_loop(stream_provider, prompt)
        chunks = [chunk async for chunk in stream_res.text_stream]
        assert "".join(chunks) == "Streamed chart answer"
        assert stream_provider.calls[0].messages[0] == user_message(prompt)

    async def test_kit_multimodal_turn_and_patterns(self) -> None:
        img = ImagePart.from_url("https://example.com/screen.png")
        provider = MockProvider(
            responses=[
                "I see a login form.",
                "The button is blue.",
                '{"ok": true}',
                "yes",
                "refined",
                "react done",
                "streamed",
                "stream react",
            ]
        )
        kit = Kit(provider)

        turn1 = await kit.turn([TextPart("What is on screen?"), img])
        assert turn1.value == "I see a login form."
        turn2 = await kit.turn("What color is the button?")
        assert turn2.value == "The button is blue."

        # Multimodal history is preserved across subsequent turns
        assert kit.messages[0] == user_message([TextPart("What is on screen?"), img])
        assert kit.messages[1] == {
            "role": "assistant",
            "content": "I see a login form.",
        }
        assert kit.messages[2] == {
            "role": "user",
            "content": "What color is the button?",
        }
        assert provider.calls[1].messages[0] == kit.messages[0]

        s_res = await kit.structured([TextPart("JSON"), img])
        assert s_res.value == {"ok": True}

        c_res = await kit.consensus([TextPart("Vote"), img], num_samples=1)
        assert c_res.value == "yes"

        async def _perfect(_t: str, _p: Any) -> float:
            return 1.0

        r_res = await kit.refine([TextPart("Refine"), img], evaluator=_perfect)
        assert r_res.value == "refined"

        react_res = await kit.react([TextPart("Act"), img], tools=[])
        assert react_res.value == "react done"

        sc_res = await kit.stream_consensus([TextPart("Stream"), img])
        assert "".join([c async for c in sc_res.text_stream]) == "streamed"

        sr_res = await kit.stream_react_loop([TextPart("Stream react"), img])
        assert "".join([c async for c in sr_res.text_stream]) == "stream react"

    def test_sync_wrappers_accept_multimodal_prompts(self) -> None:
        img = ImagePart.from_url("https://example.com/a.png")
        prompt: list[str | ContentPart] = [TextPart("Analyze"), img]

        assert structured_sync(MockProvider(responses=['{"x": 1}']), prompt).value == {
            "x": 1
        }
        assert (
            consensus_sync(MockProvider(responses=["ok"]), prompt, num_samples=1).value
            == "ok"
        )

        async def _high(_t: str, _p: Any) -> float:
            return 1.0

        assert (
            refine_loop_sync(
                MockProvider(responses=["good"]), prompt, evaluator=_high
            ).value
            == "good"
        )
        assert react_loop_sync(MockProvider(responses=["done"]), prompt).value == "done"


# ---------------------------------------------------------------------------
# Routing & ClaudeAgentProvider interoperability
# ---------------------------------------------------------------------------


class TestMultimodalInterop:
    def test_routing_extract_prompt_reads_text_from_multimodal_content(self) -> None:
        msg = user_message(
            [
                TextPart("Classify invoice"),
                ImagePart.from_url("https://example.com/invoice.png"),
                TextPart("Return category"),
            ]
        )
        assert _extract_prompt([msg]) == "Classify invoice\nReturn category"

    def test_claude_sdk_split_messages_extracts_text_only_content_array(self) -> None:
        msg = user_message([TextPart("First line"), TextPart("Second line")])
        system, prompt = _split_messages([msg])
        assert system is None
        assert prompt == "First line\nSecond line"

    @pytest.mark.parametrize(
        ("part", "expected_type"),
        [
            (ImagePart.from_url("https://example.com/a.png"), "image_url"),
            (AudioPart.from_bytes(b"wav", media_type="audio/wav"), "input_audio"),
            (
                DocumentPart.from_bytes(b"%PDF", media_type="application/pdf"),
                "file",
            ),
        ],
    )
    def test_claude_sdk_split_messages_rejects_non_text_media_parts(
        self, part: ContentPart, expected_type: str
    ) -> None:
        msg = user_message([TextPart("Inspect"), part])
        with pytest.raises(PermanentError, match=expected_type):
            _split_messages([msg])

    def test_public_exports_include_multimodal_types(self) -> None:
        for name in (
            "TextPart",
            "ImagePart",
            "AudioPart",
            "DocumentPart",
            "ContentPart",
            "UserPrompt",
        ):
            assert name in executionkit.__all__
            assert hasattr(executionkit, name)
