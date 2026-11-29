"""Tests for non-JSON SSE data frames in admission.Capture."""

import json

from admission import Capture


def test_capture_ignores_non_json_and_done_sse_frames():
    capture = Capture()
    payload = (
        b"event: message_start\ndata: "
        + json.dumps({"type": "message_start", "message": {"id": "m", "role": "assistant", "content": [], "usage": {"input_tokens": 1}}}).encode()
        + b"\n\n"
        + b"data: [DONE]\n\n"
        + b"data: not-json-heartbeat\n\n"
        + b"data: 123\n\n"
        + b"event: message_delta\ndata: "
        + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}}).encode()
        + b"\n\n"
        + b"event: message_stop\ndata: "
        + json.dumps({"type": "message_stop"}).encode()
        + b"\n\n"
    )
    capture.feed(payload)
    assert capture.complete
