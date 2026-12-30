import importlib.util
import runpy
import struct
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "crash-triage" / "scripts" / "core_mappings.py"


def test_find_image_checks_build_id_before_accepting_same_basename():
    find_image = runpy.run_path(str(SCRIPT))["find_image"]
    system = {"path": "/usr/lib/libfoo.so", "start": 0x1000, "file_offset": 0}
    bundled = {"path": "/opt/app/libfoo.so", "start": 0x5000, "file_offset": 0}
    core = {0x1000: "aaaa", 0x5000: "bbbb"}
    with patch.dict(find_image.__globals__, core_image_build_id=dict.get):
        assert find_image([system, bundled], "libfoo.so", core, "bbbb") == (bundled, "bbbb")
        # A genuine mismatch must still reach the CLI's build-ID warning.
        assert find_image([system], "libfoo.so", core, "bbbb") == (system, "aaaa")


spec = importlib.util.spec_from_file_location("rea_core_mappings", SCRIPT)
core_mappings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core_mappings)

PT_NOTE = 4
NT_FILE = 0x46494C45


def _core(count, entries=(), names=b""):
    descriptor = struct.pack("<QQ", count, 4096)
    descriptor += b"".join(struct.pack("<QQQ", *entry) for entry in entries)
    descriptor += names
    note_name = b"CORE"
    note = struct.pack("<III", len(note_name), len(descriptor), NT_FILE) + note_name + descriptor
    return note, 4, [{"type": PT_NOTE, "offset": 0, "filesz": len(note)}]


def test_valid_nt_file_mapping_is_decoded():
    core = _core(2, [(0x1000, 0x2000, 0), (0x3000, 0x4000, 1)], b"a.py\0b.py\0")
    rows = core_mappings.nt_file_mappings(core, "/scratch/dummy-core")
    assert rows == [
        {"start": 0x1000, "end": 0x2000, "file_offset": 0, "path": "a.py"},
        {"start": 0x3000, "end": 0x4000, "file_offset": 4096, "path": "b.py"},
    ]


def test_count_larger_than_descriptor_is_rejected_before_allocation():
    core = _core(100_000_000, [(1, 2, 0)])
    with pytest.raises(SystemExit) as exc:
        core_mappings.nt_file_mappings(core, "/scratch/oversized")
    assert "invalid NT_FILE entry count" in str(exc.value)


def test_short_header_and_missing_name_entry_are_rejected():
    descriptor = struct.pack("<QQ", 0, 4096)[:8]
    note = struct.pack("<III", 4, len(descriptor), NT_FILE) + b"CORE" + descriptor
    short = note, 4, [{"type": PT_NOTE, "offset": 0, "filesz": len(note)}]
    with pytest.raises(SystemExit, match="invalid NT_FILE header"):
        core_mappings.nt_file_mappings(short, "/scratch/short")
    missing_name = _core(1, [(1, 2, 0)], b"")
    with pytest.raises(SystemExit, match="invalid NT_FILE name table"):
        core_mappings.nt_file_mappings(missing_name, "/scratch/missing-name")
