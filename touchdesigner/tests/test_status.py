import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "skills/touchdesigner-mcp/scripts/setup.sh"


@pytest.mark.parametrize("state", ["open", "closed", "unchecked"])
def test_port_state_is_reported_without_netcat(tmp_path, state):
    bash = shutil.which("bash")
    if bash is None or (state != "unchecked" and shutil.which("curl") is None):
        pytest.skip("requires Bash and curl")

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    (downloads / "twozero.tox").touch()
    env = dict(os.environ, HOME=tmp_path.as_posix(), HERMES_HOME=(tmp_path / "hermes").as_posix())
    env.pop("BASH_ENV", None)
    hidden = "nc|curl" if state == "unchecked" else "nc"
    stub = f'''pgrep() {{ return 0; }}
command() {{ case "$2" in {hidden}) return 1;; esac; builtin command "$@"; }}
nc() {{ return 127; }}
''' + ("curl() { return 127; }\n" if state == "unchecked" else "")

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        if state == "open":
            server.listen()
        port = str(server.getsockname()[1])
        if state == "closed":
            server.close()  # macOS ignores, instead of refuses, a connection to a bound port nobody listens on
        script = SCRIPT.read_text(encoding="utf-8")
        assert "MCP_PORT=40404" in script
        result = subprocess.run(
            [bash, "-s"], input=(stub + script.replace("MCP_PORT=40404", f"MCP_PORT={port}")).encode("utf-8"),
            env=env, capture_output=True, timeout=30)

    stdout = result.stdout.decode("utf-8")
    assert result.returncode == 1, stdout + result.stderr.decode("utf-8")
    assert (f"Port {port} is open" in stdout) == (state == "open")
    assert (f"Port {port} is not open" in stdout) == (state == "closed")
    assert (f"Cannot check port {port}" in stdout) == (state == "unchecked")
    assert ("click Install" in stdout) == (state == "closed")
