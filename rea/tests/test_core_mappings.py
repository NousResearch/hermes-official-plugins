import runpy
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / "skills/crash-triage/scripts/core_mappings.py"


def test_find_image_checks_build_id_before_accepting_same_basename():
    find_image = runpy.run_path(str(SCRIPT))["find_image"]
    system = {"path": "/usr/lib/libfoo.so", "start": 0x1000, "file_offset": 0}
    bundled = {"path": "/opt/app/libfoo.so", "start": 0x5000, "file_offset": 0}
    core = {0x1000: "aaaa", 0x5000: "bbbb"}
    with patch.dict(find_image.__globals__, core_image_build_id=dict.get):
        assert find_image([system, bundled], "libfoo.so", core, "bbbb") == (bundled, "bbbb")
        # A genuine mismatch must still reach the CLI's build-ID warning.
        assert find_image([system], "libfoo.so", core, "bbbb") == (system, "aaaa")
