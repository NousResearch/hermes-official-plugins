import base64
import json
import subprocess
from types import SimpleNamespace

import pytest

from google_meet_plugin.actions import expressions
from google_meet_plugin.actions._video import frame
from google_meet_plugin.control import Refused


def test_requires_single_selected_participant_and_explicit_consent(meet_page, monkeypatch):
    monkeypatch.setattr(expressions.platform, "system", lambda: "Darwin")
    with pytest.raises(Refused, match="--consent"):
        expressions.run(meet_page, ["p1"], None)
    with pytest.raises(Refused, match="--consent"):
        expressions.run(meet_page, ["p1", "yes"], None)
    with pytest.raises(Refused, match="No unique playing video"):
        expressions.run(meet_page, ["p1", "--consent"], None)
    for count in ("0", "4", "many"):
        with pytest.raises(Refused, match="--samples"):
            expressions.run(meet_page, ["p1", "--consent", "--samples", count], None)


def test_only_the_explicit_visible_camera_tile_is_captured(meet_page):
    meet_page.evaluate("""async () => {
      for (const id of ['p1', 'p2']) {
        const c = document.createElement('canvas'); c.width=320; c.height=180;
        const ctx=c.getContext('2d'); ctx.fillStyle=id==='p1'?'red':'blue'; ctx.fillRect(0,0,320,180);
        const tile=document.createElement('section'); tile.dataset.participantId=id;
        const video=document.createElement('video'); video.muted=true; tile.append(video); document.body.append(tile);
        video.srcObject=c.captureStream(10); await video.play();
      }
    }""")
    chosen = frame(meet_page, participant="p2")
    png = base64.b64decode(chosen["png"])
    # Pixel inspection proves the action selected p2's camera tile, not the first visible video.
    pixel = meet_page.evaluate("""(id) => {
      const v=[...document.querySelectorAll('video')].find(v=>v.closest('[data-participant-id]')?.dataset.participantId===id);
      const c=document.createElement('canvas'); c.width=1; c.height=1;
      c.getContext('2d').drawImage(v,0,0,1,1); return [...c.getContext('2d').getImageData(0,0,1,1).data];
    }""", "p2")
    assert png.startswith(b"\x89PNG")
    assert pixel[2] > pixel[0]
    with pytest.raises(Refused, match="No unique playing video"):
        frame(meet_page, participant="missing")


def test_synthetic_metrics_are_bounded_and_only_geometric(monkeypatch, meet_page):
    monkeypatch.setattr(expressions.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(expressions, "frame", lambda *_args, **_kwargs: {"png": base64.b64encode(b"synthetic").decode()})
    monkeypatch.setattr(expressions.time, "sleep", lambda _delay: None)
    metrics = {"face_confidence": 0.93, "left_eye_height_ratio": 0.21,
               "right_eye_height_ratio": 0.19, "mouth_open_ratio": 0.08, "lip_corner_lift": 0.04}
    limits = []

    def invoke(*args, **kwargs):
        limits.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "metrics": metrics}).encode())

    monkeypatch.setattr(expressions.subprocess, "run", invoke)
    result = expressions.run(meet_page, ["chosen-id", "--consent"], None)
    assert limits[0] > limits[1] and sum(limits) <= 12
    assert result["participant_id"] == "chosen-id"
    assert result["sample_count"] == 3
    assert result["metrics_mean"] == metrics
    assert result["observations"] == [metrics] * 3
    assert result["observed_change"] == {
        "eye_aperture": "stable (within ±0.02 ratio)",
        "mouth": "stable (within ±0.02 ratio)",
        "lip_corners": "stable (within ±0.02 ratio)",
    }
    assert "no emotion or identity inference" in result["interpretation"]


def test_approximate_change_labels_compare_first_and_last_samples(monkeypatch, meet_page):
    monkeypatch.setattr(expressions.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(expressions.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(expressions, "frame", lambda *_args, **_kwargs: {"png": base64.b64encode(b"synthetic").decode()})
    rows = [
        {"face_confidence": 0.9, "left_eye_height_ratio": 0.12, "right_eye_height_ratio": 0.14,
         "mouth_open_ratio": 0.05, "lip_corner_lift": 0.02},
        {"face_confidence": 0.9, "left_eye_height_ratio": 0.20, "right_eye_height_ratio": 0.22,
         "mouth_open_ratio": 0.05, "lip_corner_lift": 0.02},
        {"face_confidence": 0.9, "left_eye_height_ratio": 0.28, "right_eye_height_ratio": 0.30,
         "mouth_open_ratio": 0.13, "lip_corner_lift": 0.10},
    ]
    iterator = iter(rows)
    monkeypatch.setattr(expressions.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps({"ok": True, "metrics": next(iterator)}).encode()))
    result = expressions.run(meet_page, ["chosen-id", "--consent"], None)
    assert result["observed_change"] == {
        "eye_aperture": "increasing", "mouth": "opening", "lip_corners": "moving upward"}
    assert "approximate" in result["change_comparison"]


def test_single_sample_does_not_claim_a_change(monkeypatch, meet_page):
    monkeypatch.setattr(expressions.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(expressions, "frame", lambda *_args, **_kwargs: {"png": base64.b64encode(b"synthetic").decode()})
    metrics = {"face_confidence": 0.9, "left_eye_height_ratio": 0.2, "right_eye_height_ratio": 0.2,
               "mouth_open_ratio": 0.1, "lip_corner_lift": 0.0}
    monkeypatch.setattr(expressions.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps({"ok": True, "metrics": metrics}).encode()))
    result = expressions.run(meet_page, ["chosen-id", "--consent", "--samples", "1"], None)
    assert set(result["observed_change"].values()) == {"not assessed (one sample)"}


def test_synthetic_no_face_result_is_refused(monkeypatch, meet_page):
    monkeypatch.setattr(expressions.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(expressions, "frame", lambda *_args, **_kwargs: {"png": base64.b64encode(b"synthetic").decode()})
    monkeypatch.setattr(expressions.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout=b'{"ok":false,"error":"no_face"}'))
    with pytest.raises(Refused, match="No face was detected"):
        expressions.run(meet_page, ["chosen-id", "--consent", "--samples", "1"], None)


@pytest.mark.platforms("macos")
def test_bundled_vision_script_rejects_synthetic_blank_png(meet_page):
    data_url = meet_page.evaluate("""() => { const c=document.createElement('canvas'); c.width=320; c.height=180;
      c.getContext('2d').fillRect(0,0,320,180); return c.toDataURL('image/png').split(',')[1]; }""")
    png = base64.b64decode(data_url)
    script = expressions.Path(__file__).parents[1] / "actions" / "vision_metrics.swift"
    completed = subprocess.run(["swift", str(script)], input=png, capture_output=True, timeout=20, check=True)
    assert json.loads(completed.stdout) == {"ok": False, "error": "no_face"}
