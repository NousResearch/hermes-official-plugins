import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="setup.sh is a POSIX bash script")

SCRIPT = Path(__file__).parents[1] / "skills/touchdesigner-mcp/scripts/setup.sh"


def _run(tmp_path: Path, payload: bytes, **env: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "payload").write_bytes(payload)
    stub = '''
        pgrep() { return 1; }
        nc() { return 1; }
        curl() {  # offline stand-in: write the payload to the -o target
            while [[ $# -gt 0 ]]; do [[ $1 == -o ]] && { cp "$PAYLOAD" "$2"; return 0; }; shift; done
            return 7
        }
        source "$1"
    '''
    return subprocess.run(
        ["bash", "-c", stub, "bash", str(SCRIPT)],
        env=dict(os.environ, HOME=str(tmp_path), HERMES_HOME=str(tmp_path / "hermes"),
                 PAYLOAD=str(tmp_path / "payload"), **env),
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )


def test_matching_digest_installs(tmp_path):
    payload = b"tox-bytes"
    _run(tmp_path, payload, TWOZERO_SHA256=hashlib.sha256(payload).hexdigest().upper())
    downloads = tmp_path / "Downloads"
    assert (downloads / "twozero.tox").read_bytes() == payload
    assert sorted(p.name for p in downloads.iterdir()) == ["twozero.tox"]


@pytest.mark.parametrize("digest", ["0" * 64, "", "not-a-digest"])
def test_wrong_or_missing_digest_leaves_nothing(tmp_path, digest):
    _run(tmp_path, b"tox-bytes", TWOZERO_SHA256=digest)
    assert list((tmp_path / "Downloads").iterdir()) == []


def test_default_pin_is_a_digest(tmp_path):
    _run(tmp_path, b"something else")  # default pin must reject other bytes
    assert list((tmp_path / "Downloads").iterdir()) == []


def test_install_reports_directory_at_artifact_path_without_moving_download(tmp_path):
    destination = tmp_path / "Downloads" / "twozero.tox"
    destination.mkdir(parents=True)
    payload = b"tox-bytes"

    result = _run(tmp_path, payload, TWOZERO_SHA256=hashlib.sha256(payload).hexdigest())

    assert result.returncode == 1, result.stdout + result.stderr
    assert list(destination.iterdir()) == [], result.stdout
    assert list(destination.parent.iterdir()) == [destination]
    assert f"Cannot install twozero.tox: {destination} is a directory" in result.stdout
    assert "Downloaded and verified twozero.tox" not in result.stdout
