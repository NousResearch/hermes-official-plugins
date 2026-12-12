"""Tests for GLB chunk-length bounds and truncation validation in glb_stats.py (#724)."""

from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path

import pytest


def _load_glb_stats():
    script = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "meshy-3d"
        / "scripts"
        / "glb_stats.py"
    )
    spec = importlib.util.spec_from_file_location("glb_stats", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_glb(payload: bytes, *, declared_chunk_len: int | None = None, declared_total_len: int | None = None) -> bytes:
    chunk_len = len(payload) if declared_chunk_len is None else declared_chunk_len
    total_len = (20 + len(payload)) if declared_total_len is None else declared_total_len
    return b"glTF" + struct.pack("<III", 2, total_len, chunk_len) + b"JSON" + payload


def test_truncated_glb_chunk_is_rejected_before_read(tmp_path):
    mod = _load_glb_stats()
    glb = tmp_path / "truncated.glb"
    glb.write_bytes(_make_glb(b"{}", declared_chunk_len=0xFFFFFFFF, declared_total_len=22))
    with pytest.raises(ValueError, match="exceeds remaining bytes"):
        mod.stats(str(glb))


def test_oversized_glb_chunk_exceeding_cap_is_rejected(tmp_path, monkeypatch):
    mod = _load_glb_stats()
    monkeypatch.setattr(mod, "_MAX_JSON_CHUNK_BYTES", 16)
    payload = json.dumps({"asset": {"version": "2.0"}, "nodes": []}).encode("utf-8")
    glb = tmp_path / "oversized.glb"
    glb.write_bytes(_make_glb(payload))
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        mod.stats(str(glb))


def test_valid_minimal_glb_succeeds(tmp_path):
    mod = _load_glb_stats()
    payload = json.dumps({"asset": {"version": "2.0"}, "meshes": [], "nodes": []}).encode("utf-8")
    glb = tmp_path / "valid.glb"
    glb.write_bytes(_make_glb(payload))
    result = mod.stats(str(glb))
    assert result["meshes"] == 0
    assert result["triangles"] == 0
