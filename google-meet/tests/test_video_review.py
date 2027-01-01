import argparse
import shutil
import subprocess
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from google_meet_plugin import cli, video_review as vr


def test_local_plan_never_initializes_network(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(vr, "_probe", lambda path: (360.01, True))
    monkeypatch.setattr(vr, "_client", lambda: pytest.fail("unexpected network access"))
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    args = parser.parse_args(["review-video", str(tmp_path / "meeting.mp4")])
    assert args.func(args) == 0
    assert '"clips": 3' in capsys.readouterr().out


def test_diagnostic_and_unmatched_output_are_not_evidence():
    items = [{"type": "video_read_call", "call_id": "a"},
             {"type": "video_read_call_output", "call_id": "a", "output": "unable to read"},
             {"type": "video_read_call_output", "call_id": "other",
              "output": {"frames": [{"timestamp_seconds": 0.5}]}}]
    assert vr._evidence(items, 1, 2) == {"frames": [], "audioStarts": []}


@pytest.mark.parametrize("failure", ["", "missing audio", "delete", "server"])
def test_full_timeline_and_cleanup(tmp_path, monkeypatch, failure):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("needs ffmpeg and ffprobe")
    if "libx264" not in subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True):
        pytest.skip("needs libx264")
    source = tmp_path / "private.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=12",
                    "-f", "lavfi", "-i", "anullsrc", "-t", "2.5", "-c:v", "libx264",
                    "-c:a", "aac", str(source)], check=True)
    monkeypatch.setattr(vr, "_WINDOW", 2)
    deleted, sent = [], []

    def upload(file, purpose, expires_after):
        assert file[0] == "segment.mp4" and file[1].read(20)
        assert purpose == "user_data" and expires_after["seconds"] == 3600
        sent.append(file[1].name)
        return SimpleNamespace(id=str(len(sent)))

    def remove(file_id):
        deleted.append(file_id)
        return SimpleNamespace(deleted=failure != "delete")

    def create(**kw):
        assert kw["model"] == "gpt-6.3-astra" and kw["store"] is False
        if failure == "server":
            raise RuntimeError("sensitive content")
        if "tools" not in kw:
            assert "notes 1" in kw["input"] and "notes 2" in kw["input"]
            return SimpleNamespace(output_text="summary", status="completed")
        assert kw["tools"] == [{"type": "video_read", "execution": "server"}]
        ref = kw["input"][0]["content"][0]
        assert ref["file_id"] == str(len(sent)) and ref["type"] == "input_video_reference"
        out = {"frames": [{"timestamp_seconds": 0.25}]}
        if failure != "missing audio":
            out["audio"] = {"start_seconds": 0}
        items = [{"type": "video_read_call", "call_id": "id"},
                 {"type": "video_read_call_output", "call_id": "id", "output": out}]
        return SimpleNamespace(status="completed", output_text=f"notes {len(sent)}",
                               model_dump=lambda **kwargs: {"output": items})

    client = SimpleNamespace(files=SimpleNamespace(create=upload, delete=remove),
                             responses=SimpleNamespace(create=create))
    monkeypatch.setattr(vr, "_client", lambda: nullcontext(client))
    result = vr.review(source, True)
    assert all(not vr.Path(name).exists() for name in sent)
    assert "sensitive content" not in str(result)
    if failure:
        assert not result["ok"] and deleted == ["1"] and "summary" not in result
    else:
        assert result["ok"] and deleted == ["1", "2"] and result["summary"] == "summary"
        first, last = result["windows"]
        assert first["start"] == 0 and first["end"] == last["start"]
        assert last["end"] == result["seconds"] and last["frames"] == [round(last["start"] + 0.25, 3)]
