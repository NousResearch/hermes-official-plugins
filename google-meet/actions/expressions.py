"""expressions PARTICIPANT_ID --consent [--samples 1..3]  Report local face geometry."""

from __future__ import annotations

import base64
import json
import platform
import subprocess
import time
from pathlib import Path

from ..control import Refused
from ._video import frame

_MAX_FRAME_BYTES = 5 * 1024 * 1024
_MAX_RESULT_BYTES = 16 * 1024
_MAX_SAMPLES = 3
_METRIC_KEYS = ("face_confidence", "left_eye_height_ratio", "right_eye_height_ratio",
                "mouth_open_ratio", "lip_corner_lift")
_CHANGE_TOLERANCE = 0.02


def _validate_metrics(data):
    if not isinstance(data, dict):
        raise Refused("Vision returned an invalid result")
    if data.get("ok") is not True:
        error = data.get("error")
        if error == "no_face":
            raise Refused("No face was detected in the selected participant's visible frame")
        if error == "multiple_faces":
            raise Refused("More than one face was detected; no measurements were returned")
        raise Refused("Vision could not measure this frame")
    metrics = data.get("metrics")
    if not isinstance(metrics, dict) or any(type(metrics.get(k)) not in (int, float) for k in _METRIC_KEYS):
        raise Refused("Vision returned incomplete facial geometry")
    if any(not (-1.0 <= float(metrics[k]) <= 1.0) for k in _METRIC_KEYS):
        raise Refused("Vision returned out-of-range facial geometry")
    return {k: round(float(metrics[k]), 4) for k in _METRIC_KEYS}


def _measure(png, script, *, timeout):
    try:
        proc = subprocess.run(["swift", str(script)], input=png, capture_output=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("macOS Vision did not finish within the local analysis limit") from None
    if proc.returncode != 0 or len(proc.stdout) > _MAX_RESULT_BYTES:
        raise Refused("macOS Vision could not analyze this frame")
    try:
        data = json.loads(proc.stdout)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Refused("macOS Vision returned an invalid result") from None
    return _validate_metrics(data)


def _change_label(delta, increasing, decreasing):
    if abs(delta) <= _CHANGE_TOLERANCE:
        return "stable (within ±0.02 ratio)"
    return increasing if delta > 0 else decreasing


def run(page, words, ctx):
    if platform.system() != "Darwin":
        raise Refused("expressions requires macOS Vision")
    if len(words) < 2 or words[1] != "--consent" or not words[0] or words[0].startswith("-"):
        raise Refused("Use expressions PARTICIPANT_ID --consent [--samples 1..3] after obtaining that participant's consent")
    if len(words) not in (2, 4) or (len(words) == 4 and words[2] != "--samples"):
        raise Refused("Use expressions PARTICIPANT_ID --consent [--samples 1..3]")
    try:
        sample_count = int(words[3]) if len(words) == 4 else _MAX_SAMPLES
    except ValueError:
        raise Refused("--samples must be an integer from 1 to 3") from None
    if not 1 <= sample_count <= _MAX_SAMPLES:
        raise Refused("--samples must be an integer from 1 to 3")
    participant_id = words[0]
    script = Path(__file__).with_name("vision_metrics.swift")
    observations = []
    for index in range(sample_count):
        result = frame(page, participant=participant_id)
        try:
            png = base64.b64decode(result["png"], validate=True)
        except (KeyError, ValueError):
            raise Refused("Could not decode the selected participant's visible frame") from None
        if not png or len(png) > _MAX_FRAME_BYTES:
            raise Refused("Selected frame is empty or exceeds the 5 MiB limit")
        # Cold Swift/Vision startup can exceed three seconds. Keep the three
        # subprocesses within a combined 12 s of the control client's 15 s.
        observations.append(_measure(png, script, timeout=6 if index == 0 else 3))
        if index + 1 < sample_count:
            time.sleep(0.35)
    averages = {key: round(sum(row[key] for row in observations) / len(observations), 4)
                for key in _METRIC_KEYS}
    if len(observations) > 1:
        first, last = observations[0], observations[-1]
        eye_delta = ((last["left_eye_height_ratio"] + last["right_eye_height_ratio"]) / 2
                     - (first["left_eye_height_ratio"] + first["right_eye_height_ratio"]) / 2)
        observed_change = {
            "eye_aperture": _change_label(eye_delta, "increasing", "decreasing"),
            "mouth": _change_label(last["mouth_open_ratio"] - first["mouth_open_ratio"],
                                   "opening", "closing"),
            "lip_corners": _change_label(last["lip_corner_lift"] - first["lip_corner_lift"],
                                          "moving upward", "moving downward"),
        }
    else:
        observed_change = {"eye_aperture": "not assessed (one sample)",
                           "mouth": "not assessed (one sample)",
                           "lip_corners": "not assessed (one sample)"}
    return {"ok": True, "participant_id": participant_id, "sample_count": sample_count,
            "metrics_mean": averages, "observations": observations,
            "observed_change": observed_change,
            "change_comparison": "approximate first-to-last geometric change; no emotion or identity inference",
            "interpretation": "visible geometry only; no emotion or identity inference"}
