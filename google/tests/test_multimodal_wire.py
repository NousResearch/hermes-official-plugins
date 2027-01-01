"""Multimodal wire translation tests for Gemini ``generateContent`` and Interactions API."""

from __future__ import annotations

import base64
import time

import pytest
from conftest import load_plugin_module

_TINY_VIDEO_B64 = base64.b64encode(b"\x00\x00\x00\x14ftypmp42").decode("ascii")
_TINY_WAV_B64 = base64.b64encode(b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16).decode("ascii")
_TINY_PDF_B64 = base64.b64encode(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n").decode("ascii")
_TINY_1X1_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="
)
_TINY_1X1_PNG_URL = f"data:image/png;base64,{_TINY_1X1_PNG_B64}"


@pytest.fixture(scope="module")
def native_adapter():
    return load_plugin_module("native_adapter")


@pytest.fixture(scope="module")
def interactions():
    return load_plugin_module("interactions")


def test_normalize_youtube_url_handles_variants_and_rejects_non_videos(native_adapter):
    expected = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    for raw in (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?feature=share&v=dQw4w9WgXcQ&t=42s",
        "https://youtu.be/dQw4w9WgXcQ?si=abc123",
        "https://youtu.be/dQw4w9WgXcQ/",
        "https://m.youtube.com/shorts/dQw4w9WgXcQ",
        "https://m.youtube.com/shorts/dQw4w9WgXcQ/",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
    ):
        assert native_adapter.normalize_youtube_url(raw) == expected, raw

    for invalid in (
        "https://www.youtube.com/playlist?list=PL123456",
        "https://www.youtube.com/@NousResearch",
        "https://youtu.be/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/live/channel?v=dQw4w9WgXcQ",
        "https://example.com/video.mp4",
        "",
    ):
        assert native_adapter.normalize_youtube_url(invalid) is None, invalid


def test_inline_data_part_rejects_non_base64_and_non_media_mime(native_adapter):
    b64_html = base64.b64encode(b"<html>bad</html>").decode("ascii")
    assert native_adapter._inline_data_part(
        {"type": "video_url", "video_url": {"url": f"data:text/html;base64,{b64_html}"}}
    ) is None
    assert native_adapter._inline_data_part(
        {"type": "video_url", "video_url": {"url": "data:video/mp4,not-base64"}}
    ) is None
    assert native_adapter._inline_data_part(
        {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,!!!invalid!!!"}}
    ) is None
    assert native_adapter._inline_data_part(
        {"type": "video_url", "video_url": {"url": "data:video/mp4;base64x,AAAA"}}
    ) is None


def test_build_gemini_request_translates_inline_video_and_youtube_file_data(native_adapter):
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Inspect both videos"},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{_TINY_VIDEO_B64}"}},
                {"type": "input_video", "input_video": {"url": f"data:video/webm;base64,{_TINY_VIDEO_B64}"}},
                {"type": "video_url", "video_url": {"url": "https://youtu.be/dQw4w9WgXcQ?t=10"}},
            ],
        }
    ]
    req = native_adapter.build_gemini_request(messages=messages, model="gemini-3.8-flash")
    parts = req["contents"][0]["parts"]
    assert parts[0] == {"text": "Inspect both videos"}
    assert parts[1]["inlineData"] == {"mimeType": "video/mp4", "data": _TINY_VIDEO_B64}
    assert parts[2]["inlineData"] == {"mimeType": "video/webm", "data": _TINY_VIDEO_B64}
    assert parts[3]["fileData"] == {
        "fileUri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "mimeType": "video/mp4",
    }


def test_tool_result_video_inline_and_youtube_file_data_placement(native_adapter):
    inline_messages = [
        {"role": "user", "content": "Analyze this video"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_vid_1", "type": "function", "function": {"name": "video_analyze", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_vid_1",
            "name": "video_analyze",
            "content": [
                {"type": "text", "text": "Video loaded natively"},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{_TINY_VIDEO_B64}"}},
            ],
        },
    ]
    req_g4 = native_adapter.build_gemini_request(messages=inline_messages, model="gemini-4-argon")
    assert req_g4["contents"][2]["parts"][0]["functionResponse"]["parts"] == [
        {"inlineData": {"mimeType": "video/mp4", "data": _TINY_VIDEO_B64}}
    ]

    req_g2 = native_adapter.build_gemini_request(messages=inline_messages, model="gemini-2.5-flash")
    assert "parts" not in req_g2["contents"][2]["parts"][0]["functionResponse"]

    yt_messages = [
        {"role": "user", "content": "Analyze this YouTube video"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_yt_1", "type": "function", "function": {"name": "video_analyze", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_yt_1",
            "name": "video_analyze",
            "content": [
                {"type": "text", "text": "YouTube video attached"},
                {"type": "video_url", "video_url": {"url": "https://youtu.be/dQw4w9WgXcQ"}},
            ],
        },
    ]
    req_yt = native_adapter.build_gemini_request(messages=yt_messages, model="gemini-3.8-flash")
    turn_parts = req_yt["contents"][2]["parts"]
    assert "functionResponse" in turn_parts[0]
    assert "parts" not in turn_parts[0]["functionResponse"]
    assert turn_parts[1] == {
        "fileData": {"fileUri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mimeType": "video/mp4"}
    }

    req_yt_g2 = native_adapter.build_gemini_request(messages=yt_messages, model="gemini-2.5-flash")
    assert len(req_yt_g2["contents"][2]["parts"]) == 1

    req_latest_inline = native_adapter.build_gemini_request(messages=inline_messages, model="gemini-flash-latest")
    assert req_latest_inline["contents"][2]["parts"][0]["functionResponse"]["parts"] == [
        {"inlineData": {"mimeType": "video/mp4", "data": _TINY_VIDEO_B64}}
    ]
    req_latest_yt = native_adapter.build_gemini_request(messages=yt_messages, model="gemini-flash-latest")
    assert req_latest_yt["contents"][2]["parts"][1] == {
        "fileData": {"fileUri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "mimeType": "video/mp4"}
    }


def test_parallel_tool_calls_with_youtube_file_data_merge_into_one_user_turn(native_adapter):
    messages = [
        {"role": "user", "content": "Analyze the video and read the file"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_yt", "type": "function", "function": {"name": "video_analyze", "arguments": "{}"}},
                {"id": "call_txt", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_yt",
            "name": "video_analyze",
            "content": [
                {"type": "text", "text": "YouTube attached"},
                {"type": "video_url", "video_url": {"url": "https://youtu.be/dQw4w9WgXcQ/"}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_txt",
            "name": "read_file",
            "content": "plain text result",
        },
    ]
    req = native_adapter.build_gemini_request(messages=messages, model="gemini-3.8-flash")
    assert len(req["contents"]) == 3
    assert req["contents"][2]["role"] == "user"
    parts = req["contents"][2]["parts"]
    assert sum(1 for p in parts if "functionResponse" in p) == 2
    assert sum(1 for p in parts if "fileData" in p) == 1


def test_native_adapter_audio_pdf_anthropic_doc_and_empty_turn_alternation(native_adapter):
    assert native_adapter._inline_data_part(
        {"type": "audio", "mime_type": "audio/x-wav", "data": _TINY_WAV_B64}
    ) == {"inlineData": {"mimeType": "audio/wav", "data": _TINY_WAV_B64}}
    assert native_adapter._inline_data_part(
        {"type": "audio_url", "audio_url": {"url": f"data:audio/x-wav;base64,{_TINY_WAV_B64}"}}
    ) == {"inlineData": {"mimeType": "audio/wav", "data": _TINY_WAV_B64}}

    assert native_adapter._inline_data_part(
        {"type": "document", "mime_type": "application/pdf", "data": _TINY_PDF_B64}
    ) == {"inlineData": {"mimeType": "application/pdf", "data": _TINY_PDF_B64}}
    assert native_adapter._inline_data_part(
        {"type": "document", "mime_type": "application/pdf; charset=binary", "data": _TINY_PDF_B64}
    ) == {"inlineData": {"mimeType": "application/pdf", "data": _TINY_PDF_B64}}
    assert native_adapter._inline_data_part(
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": _TINY_PDF_B64}}
    ) == {"inlineData": {"mimeType": "application/pdf", "data": _TINY_PDF_B64}}
    assert native_adapter._inline_data_part(
        {"type": "file", "file": {"file_data": f"data:application/pdf;base64,{_TINY_PDF_B64}"}}
    ) == {"inlineData": {"mimeType": "application/pdf", "data": _TINY_PDF_B64}}
    assert native_adapter._inline_data_part(
        {"type": "document", "mime_type": "application/x-msdownload", "data": _TINY_PDF_B64}
    ) is None

    # YouTube URL on image_url must NOT become a video/mp4 fileData part
    assert native_adapter._inline_data_part(
        {"type": "image_url", "image_url": {"url": "https://youtu.be/jNQXAC9IVRw"}}
    ) is None
    # Responses-shape input_image with string image_url translates cleanly
    assert native_adapter._inline_data_part(
        {"type": "input_image", "image_url": _TINY_1X1_PNG_URL}
    ) == {"inlineData": {"mimeType": "image/png", "data": _TINY_1X1_PNG_B64}}

    tool_msg = {
        "role": "tool",
        "tool_call_id": "c1",
        "name": "read_file",
        "content": [
            {"type": "text", "text": "Attached PDF"},
            {"type": "document", "mime_type": "application/pdf", "data": _TINY_PDF_B64},
        ],
    }
    assert "parts" in native_adapter._translate_tool_result_parts_to_gemini(
        tool_msg, {"c1": "read_file"}, is_gemini3=True
    )[0]["functionResponse"]
    assert "parts" not in native_adapter._translate_tool_result_parts_to_gemini(
        tool_msg, {"c1": "read_file"}, is_gemini3=False
    )[0]["functionResponse"]

    contents, _ = native_adapter._build_gemini_contents([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": [{"type": "document", "mime_type": "application/x-msdownload", "data": "!!!"}]},
    ])
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert contents[-1]["parts"] == [{"text": "[media omitted: invalid payload]"}]


def test_interactions_translates_video_inline_and_youtube_in_user_and_tool_results(interactions):
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Watch this"},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{_TINY_VIDEO_B64}"}},
                {"type": "video_url", "video_url": {"url": "https://youtu.be/dQw4w9WgXcQ?t=5"}},
            ],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_v1", "type": "function", "function": {"name": "video_analyze", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_v1",
            "name": "video_analyze",
            "content": [
                {"type": "text", "text": "Video loaded natively"},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{_TINY_VIDEO_B64}"}},
            ],
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_yt1", "type": "function", "function": {"name": "video_analyze", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_yt1",
            "name": "video_analyze",
            "content": [
                {"type": "text", "text": "YouTube video attached"},
                {"type": "video_url", "video_url": {"url": "https://www.youtube.com/shorts/dQw4w9WgXcQ"}},
            ],
        },
    ]
    steps, _ = interactions.build_input_steps(messages)
    user_blocks = steps[0]["content"]
    assert user_blocks[1] == {"type": "video", "mime_type": "video/mp4", "data": _TINY_VIDEO_B64}
    assert user_blocks[2] == {"type": "video", "uri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}

    fn_results = [s for s in steps if s["type"] == "function_result"]
    assert len(fn_results) == 2
    assert {"type": "video", "mime_type": "video/mp4", "data": _TINY_VIDEO_B64} in fn_results[0]["result"]
    assert {"type": "video", "uri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"} in fn_results[1]["result"]


def test_interactions_video_audio_document_and_empty_turn_alternation(interactions):
    assert interactions._video_content(
        {"type": "input_video", "input_video": {"url": f"data:video/webm;base64,{_TINY_VIDEO_B64}"}}
    ) == {"type": "video", "mime_type": "video/webm", "data": _TINY_VIDEO_B64}
    assert interactions._video_content(
        {"type": "video_url", "video_url": {"url": "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ/"}}
    ) == {"type": "video", "uri": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
    for bad in (
        {"type": "video_url", "video_url": {"url": f"data:text/html;base64,{_TINY_VIDEO_B64}"}},
        {"type": "video_url", "video_url": {"url": f"data:video/ogg;base64,{_TINY_VIDEO_B64}"}},
        {"type": "video_url", "video_url": {"url": "data:video/mp4,raw-not-base64"}},
        {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,!!!not-b64!!!"}},
        {"type": "video_url", "video_url": {"url": "data:video/mp4;base64x,AAAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64x,AAAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!!"}},
        {"type": "video_url", "video_url": {"url": "https://example.com/clip.mp4"}},
        {"type": "video_url", "video_url": {"url": "https://youtu.be/shorts/dQw4w9WgXcQ"}},
    ):
        assert interactions._content_blocks([bad]) == [], bad

    assert interactions._image_content(
        {"type": "input_image", "image_url": _TINY_1X1_PNG_URL}
    ) == {"type": "image", "mime_type": "image/png", "data": _TINY_1X1_PNG_B64}

    assert interactions._audio_content(
        {"type": "audio", "mime_type": "audio/x-wav", "data": _TINY_WAV_B64}
    ) == {"type": "audio", "mime_type": "audio/wav", "data": _TINY_WAV_B64}
    assert interactions._audio_content(
        {"type": "audio", "mime_type": "audio/mp3", "data": _TINY_WAV_B64}
    ) == {"type": "audio", "mime_type": "audio/mpeg", "data": _TINY_WAV_B64}
    assert interactions._audio_content(
        {"type": "audio_url", "audio_url": {"url": f"data:audio/m4a;base64,{_TINY_WAV_B64}"}}
    ) == {"type": "audio", "mime_type": "audio/mp4", "data": _TINY_WAV_B64}

    docx_mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert interactions._document_content(
        {"type": "document", "mime_type": docx_mime, "data": _TINY_PDF_B64}
    ) is None
    assert interactions._document_content(
        {"type": "document", "mime_type": "application/pdf; charset=binary", "data": _TINY_PDF_B64}
    ) == {"type": "document", "mime_type": "application/pdf", "data": _TINY_PDF_B64}
    assert interactions._document_content(
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": _TINY_PDF_B64}}
    ) == {"type": "document", "mime_type": "application/pdf", "data": _TINY_PDF_B64}
    assert interactions._document_content(
        {"type": "document", "mime_type": "application/octet-stream", "data": _TINY_PDF_B64}
    ) is None

    step = interactions._function_result(
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "read_file",
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "document", "mime_type": "application/pdf", "data": _TINY_PDF_B64},
                {"type": "input_audio", "input_audio": {"data": _TINY_WAV_B64, "format": "wav"}},
            ],
        },
        {"c1": "read_file"},
    )
    assert [b["type"] for b in step["result"]] == ["text", "document", "audio"]

    steps, _ = interactions.build_input_steps([
        {"role": "user", "content": [{"type": "document", "mime_type": "application/octet-stream", "data": "bad"}]},
    ])
    assert steps == [{"type": "user_input", "content": [{"type": "text", "text": "[media omitted: invalid payload]"}]}]


def test_interactions_shares_parsers_and_tables_with_native_adapter(native_adapter, interactions):
    assert interactions._clean_strict_base64 is native_adapter._clean_strict_base64
    assert interactions._parse_data_url is native_adapter._parse_data_url
    assert interactions._normalize_media_item is native_adapter._normalize_media_item
    assert interactions.normalize_youtube_url is native_adapter.normalize_youtube_url
    assert interactions.normalize_audio_mime is native_adapter.normalize_audio_mime
    assert interactions._IMAGE_MIME_TYPES is native_adapter._IMAGE_MIME_TYPES
    assert interactions._VIDEO_MIME_TYPES is native_adapter._VIDEO_MIME_TYPES
    assert interactions._AUDIO_MIME_TYPES is native_adapter._AUDIO_MIME_TYPES
    assert interactions._DOCUMENT_MIME_TYPES is native_adapter._DOCUMENT_MIME_TYPES
    assert interactions._ALL_MEDIA_PART_TYPES is native_adapter._ALL_MEDIA_PART_TYPES
    assert "image/svg+xml" not in native_adapter._IMAGE_MIME_TYPES
    assert "audio/mp3" not in native_adapter._AUDIO_MIME_TYPES
    assert "audio/m4a" not in native_adapter._AUDIO_MIME_TYPES


def test_native_and_interactions_wire_parity_on_former_drift_cases(native_adapter, interactions):
    # 1. Nested {"type": "input_image", "input_image": {"url": ...}} accepted by BOTH.
    nested_input_image = {"type": "input_image", "input_image": {"url": _TINY_1X1_PNG_URL}}
    assert native_adapter._inline_data_part(nested_input_image) == {
        "inlineData": {"mimeType": "image/png", "data": _TINY_1X1_PNG_B64}
    }
    assert interactions._media_content(nested_input_image) == {
        "type": "image", "mime_type": "image/png", "data": _TINY_1X1_PNG_B64
    }

    # 2. .docx MIME rejected by BOTH.
    docx_item = {
        "type": "document",
        "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "data": _TINY_PDF_B64,
    }
    assert native_adapter._inline_data_part(docx_item) is None
    assert interactions._media_content(docx_item) is None

    # 3. data:image/svg+xml;base64,... rejected by BOTH.
    svg_b64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode("ascii")
    svg_item = {"type": "image_url", "image_url": {"url": f"data:image/svg+xml;base64,{svg_b64}"}}
    assert native_adapter._inline_data_part(svg_item) is None
    assert interactions._media_content(svg_item) is None

    # 4. Uppercase DATA:image/png;base64,... accepted by BOTH (and tab-wrapped base64).
    upper_url = f"DATA:image/png;base64,{_TINY_1X1_PNG_B64[:8]}\t{_TINY_1X1_PNG_B64[8:]}"
    upper_item = {"type": "image_url", "image_url": {"url": upper_url}}
    assert native_adapter._inline_data_part(upper_item) == {
        "inlineData": {"mimeType": "image/png", "data": _TINY_1X1_PNG_B64}
    }
    assert interactions._media_content(upper_item) == {
        "type": "image", "mime_type": "image/png", "data": _TINY_1X1_PNG_B64
    }

    # 5. Invalid {"type": "image"} user turn emits [media omitted: invalid payload] on BOTH.
    invalid_image_turn = [{"role": "user", "content": [{"type": "image"}]}]
    native_contents, _ = native_adapter._build_gemini_contents(invalid_image_turn)
    assert native_contents == [{"role": "user", "parts": [{"text": "[media omitted: invalid payload]"}]}]
    inter_steps, _ = interactions.build_input_steps(invalid_image_turn)
    assert inter_steps == [{"type": "user_input", "content": [{"type": "text", "text": "[media omitted: invalid payload]"}]}]

    # 6. gemini-2.0-flash gates multimodal tool results in build_interactions_request.
    tool_messages = [
        {"role": "user", "content": "Inspect the image"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "read_file",
            "content": [
                {"type": "text", "text": "Loaded image"},
                {"type": "image_url", "image_url": {"url": _TINY_1X1_PNG_URL}},
            ],
        },
    ]
    req_g20 = interactions.build_interactions_request(model="gemini-2.0-flash", messages=tool_messages)
    fn_g20 = next(s for s in req_g20["input"] if s["type"] == "function_result")
    assert fn_g20["result"] == "Loaded image"

    req_g3 = interactions.build_interactions_request(model="gemini-3.8-flash", messages=tool_messages)
    fn_g3 = next(s for s in req_g3["input"] if s["type"] == "function_result")
    assert isinstance(fn_g3["result"], list)
    assert {"type": "image", "mime_type": "image/png", "data": _TINY_1X1_PNG_B64} in fn_g3["result"]


def test_large_20mib_data_video_skips_youtube_scan_and_fast_rejects(native_adapter, interactions):
    huge_b64 = base64.b64encode(b"\x00" * (15 * 1024 * 1024)).decode("ascii")
    huge_url = f"data:video/mp4;base64,{huge_b64}"
    item = {"type": "video_url", "video_url": {"url": huge_url}}

    t0 = time.perf_counter()
    assert native_adapter._fallback_normalize_youtube_url(huge_url) is None
    yt_ms = (time.perf_counter() - t0) * 1000.0
    assert yt_ms < 5.0, f"fallback YouTube fast-reject took {yt_ms:.2f} ms"

    t0 = time.perf_counter()
    native_part = native_adapter._inline_data_part(item)
    native_ms = (time.perf_counter() - t0) * 1000.0
    assert native_part is not None and native_part["inlineData"]["mimeType"] == "video/mp4"
    assert native_ms < 50.0, f"native_adapter took {native_ms:.2f} ms"

    t0 = time.perf_counter()
    inter_part = interactions._media_content(item)
    inter_ms = (time.perf_counter() - t0) * 1000.0
    assert inter_part is not None and inter_part["type"] == "video" and inter_part["mime_type"] == "video/mp4"
    assert inter_ms < 50.0, f"interactions took {inter_ms:.2f} ms"


def test_input_audio_supports_aiff_aif_and_canonical_m4a_on_both_wires(native_adapter, interactions):
    for fmt, expected_mime in (("aiff", "audio/aiff"), ("aif", "audio/aiff"), ("m4a", "audio/mp4")):
        part = {"type": "input_audio", "input_audio": {"data": _TINY_WAV_B64, "format": fmt}}
        assert native_adapter._audio_inline_data_part(part) == {
            "inlineData": {"mimeType": expected_mime, "data": _TINY_WAV_B64}
        }
        assert interactions._content_blocks([part]) == [
            {"type": "audio", "mime_type": expected_mime, "data": _TINY_WAV_B64}
        ]


def test_fallback_youtube_normalizer_matches_core_strict_rules(native_adapter):
    expected = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    for fn in (native_adapter._fallback_normalize_youtube_url, native_adapter.normalize_youtube_url):
        for valid in (
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ/",
            "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
            "https://youtube-nocookie.com/embed/dQw4w9WgXcQ",
        ):
            assert fn(valid) == expected, (fn.__name__, valid)
        for invalid in (
            "https://m.youtube-nocookie.com/embed/dQw4w9WgXcQ",
            "https://music.youtube-nocookie.com/embed/dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&v=jNQXAC9IVRw",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&v=bad",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ%0a",
            "https://user:pass@www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com:443/watch?v=dQw4w9WgXcQ",
        ):
            assert fn(invalid) is None, (fn.__name__, invalid)


def test_native_adapter_enforces_part_type_mime_prefix_matching(native_adapter):
    for mismatched in (
        {"type": "image_url", "image_url": {"url": f"data:video/mp4;base64,{_TINY_VIDEO_B64}"}},
        {"type": "image_url", "image_url": {"url": f"data:audio/wav;base64,{_TINY_WAV_B64}"}},
        {"type": "image_url", "image_url": {"url": f"data:application/pdf;base64,{_TINY_PDF_B64}"}},
        {"type": "input_image", "image_url": f"data:application/pdf;base64,{_TINY_PDF_B64}"},
        {"type": "video_url", "video_url": {"url": _TINY_1X1_PNG_URL}},
        {"type": "input_video", "input_video": {"url": f"data:application/pdf;base64,{_TINY_PDF_B64}"}},
        {"type": "audio_url", "audio_url": {"url": _TINY_1X1_PNG_URL}},
        {"type": "document_url", "document_url": {"url": _TINY_1X1_PNG_URL}},
    ):
        assert native_adapter._inline_data_part(mismatched) is None, mismatched
