"""Tests that elevenlabs-music returns clean ToolFailure errors on non-JSON 2xx responses."""
import json
from types import SimpleNamespace

from elevenlabs_music_plugin import music_tools


def test_plan_and_finetunes_return_tool_error_on_non_json_200(monkeypatch):
    def fake_bad_json():
        raise ValueError("Expecting value")

    monkeypatch.setattr(
        music_tools,
        "call",
        lambda *a, **k: SimpleNamespace(status=200, body=b"<html>proxy error</html>", json=fake_bad_json),
    )

    plan_res = json.loads(music_tools.draft_plan({"prompt": "ambient piano"}, lambda _k: None))
    assert "cannot read" in plan_res["error"]

    finetune_res = json.loads(music_tools.finetunes({}, lambda _k: None))
    assert "cannot read" in finetune_res["error"]
