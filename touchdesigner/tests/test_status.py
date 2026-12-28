import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "skills/touchdesigner-mcp/scripts/setup.sh"


def test_missing_netcat_reports_unchecked_port(tmp_path):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("requires Bash")

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    (downloads / "twozero.tox").touch()
    env = dict(os.environ, HOME=tmp_path.as_posix(), HERMES_HOME=(tmp_path / "hermes").as_posix())
    env.pop("BASH_ENV", None)

    # Use only Bash builtins so the host cannot supply nc or contact the hub.
    stub = "PATH=/dev/null\npgrep() { return 0; }\n"
    result = subprocess.run(
        [bash, "-s"],
        input=(stub + SCRIPT.read_text(encoding="utf-8")).encode("utf-8"),
        env=env,
        capture_output=True,
        timeout=10,
    )

    stdout = result.stdout.decode("utf-8")
    assert result.returncode == 1, stdout + result.stderr.decode("utf-8")
    assert "Cannot check port 40404: nc (netcat) is unavailable" in stdout
    assert "Inspect the endpoint response manually: curl -fs http://localhost:40404/mcp" in stdout
    assert "Port 40404 is not open" not in stdout
    assert "click Install" not in stdout
    assert "Fully configured" not in stdout
    assert not result.stderr
