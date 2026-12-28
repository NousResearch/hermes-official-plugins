"""Tests that Camofox _save_screenshot uses cache/screenshots and prunes >24h files (#131082)."""
import os
import time
from pathlib import Path

from camofox_plugin import camofox_tools


def test_save_screenshot_uses_cache_screenshots_and_prunes_old_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    camofox_tools._last_screenshot_prune_at.clear()

    cache_dir = tmp_path / "cache" / "screenshots"
    cache_dir.mkdir(parents=True)
    old_png = cache_dir / "browser_screenshot_old00001.png"
    old_png.write_bytes(b"old")
    old_mtime = time.time() - 3 * 86400
    os.utime(old_png, (old_mtime, old_mtime))

    saved = Path(camofox_tools._save_screenshot(b"\x89PNG\r\n\x1a\n"))

    assert saved.parent == cache_dir
    assert saved.exists()
    assert not (tmp_path / "browser_screenshots").exists()
    assert not old_png.exists()


def test_save_screenshot_preserves_previous_capture_on_name_collision(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # Force two captures to share the same truncated UUID.
    fixed = camofox_tools.uuid.uuid4()
    monkeypatch.setattr(camofox_tools.uuid, "uuid4", lambda: fixed)
    first = Path(camofox_tools._save_screenshot(b"first"))
    second = Path(camofox_tools._save_screenshot(b"second"))

    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"
