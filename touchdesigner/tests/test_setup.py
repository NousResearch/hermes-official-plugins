import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="setup.sh is a POSIX bash script",
)

SCRIPT = Path(__file__).parents[1] / "skills/touchdesigner-mcp/scripts/setup.sh"
HUB = b'{"hub":true,"pid":123,"instances":{"127.0.0.1_123":{"project":"demo"}}}'
EMPTY_HUB = b'{"hub":true,"pid":123,"instances":{}}'


def _run_setup(
    tmp_path: Path,
    status: int,
    body: bytes,
    *,
    td_running: bool,
    python3_rc: int | None = None,
    curl_rc: int | None = None,
    hang: bool = False,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/mcp"
            if hang:
                release.wait(timeout=5)
                return
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    downloads = tmp_path / "Downloads"
    downloads.mkdir(exist_ok=True)
    (downloads / "twozero.tox").touch()
    pgrep_rc = 0 if td_running else 1
    python3_override = f"python3() {{ return {python3_rc}; }}" if python3_rc is not None else ""
    curl_extra = "--max-time 0.5" if hang else ""
    curl_override = (
        f"curl() {{ return {curl_rc}; }}"
        if curl_rc is not None
        else f'curl() {{ command curl --connect-to "localhost:40404:127.0.0.1:$PORT" "$@" {curl_extra}; }}'
    )

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            # Exercise real curl without depending on a free fixed port or installed nc.
            return subprocess.run(
                [
                    "bash",
                    "-c",
                    f'''
                    pgrep() {{ return {pgrep_rc}; }}
                    nc() {{ return 0; }}
                    {python3_override}
                    {curl_override}
                    source "$1"
                    ''',
                    "bash",
                    str(SCRIPT),
                ],
                env=dict(
                    os.environ,
                    HOME=str(tmp_path),
                    HERMES_HOME=str(tmp_path / "hermes"),
                    PORT=str(server.server_port),
                    **(extra_env or {}),
                ),
                cwd=str(cwd) if cwd is not None else None,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
            )
        finally:
            release.set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("td_running", [False, True])
def test_setup_active_hub_ready(tmp_path, td_running):
    result = _run_setup(tmp_path, 200, HUB, td_running=td_running)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MCP endpoint responded at http://localhost:40404/mcp" in result.stdout
    assert "Fully configured! twozero MCP is ready to use." in result.stdout
    assert "Manual steps remaining" not in result.stdout


@pytest.mark.parametrize(
    "status,body",
    [
        (302, HUB),
        (404, b"Not Found"),
        (500, HUB),
        (200, b"unrelated page"),
        (200, b'{"status":"ok"}'),
        (200, b'{"hub":true}'),
    ],
)
@pytest.mark.parametrize("td_running", [False, True])
def test_setup_non_hub_warns_port_conflict_and_lists_install_steps(tmp_path, status, body, td_running):
    result = _run_setup(tmp_path, status, body, td_running=td_running)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Fully configured" not in result.stdout
    assert "Manual steps remaining" in result.stdout
    assert (
        "Port 40404 responded at http://localhost:40404/mcp, "
        "but it does not look like a twozero MCP hub (another service may be using port 40404)"
        in result.stdout
    )
    assert "Check whether another service is using port 40404 and free the port if needed" in result.stdout
    assert "In TD: drag twozero.tox into the network editor and click Install" in result.stdout
    assert "Enable MCP: twozero icon → Settings → mcp → 'auto start MCP' → Yes" in result.stdout
    assert ("Launch TouchDesigner" in result.stdout) == (not td_running)
    assert "twozero hub is running" not in result.stdout


@pytest.mark.parametrize("td_running", [False, True])
def test_setup_empty_hub_instructs_project_reload(tmp_path, td_running):
    result = _run_setup(tmp_path, 200, EMPTY_HUB, td_running=td_running)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Fully configured" not in result.stdout
    assert "Manual steps remaining" in result.stdout
    assert (
        "twozero hub is running at http://localhost:40404/mcp, "
        "but no TouchDesigner instance is registered"
        in result.stdout
    )
    assert "Open or reload a TouchDesigner project containing the twozero.tox COMP" in result.stdout
    assert "Verify MCP is enabled: twozero icon → Settings → mcp → 'auto start MCP' → Yes" in result.stdout
    assert ("Launch TouchDesigner" in result.stdout) == (not td_running)
    assert "another service may be using port 40404" not in result.stdout


@pytest.mark.parametrize("python3_rc", [127, 1])
@pytest.mark.parametrize("td_running", [False, True])
def test_setup_active_hub_without_working_python3_avoids_port_conflict_advice(
    tmp_path, python3_rc, td_running
):
    result = _run_setup(tmp_path, 200, HUB, td_running=td_running, python3_rc=python3_rc)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Fully configured" not in result.stdout
    assert "could not verify" in result.stdout
    assert "curl -fs http://localhost:40404/mcp" in result.stdout
    assert "another service may be using port 40404" not in result.stdout
    assert "free the port" not in result.stdout
    assert "drag twozero.tox" not in result.stdout


@pytest.mark.parametrize("td_running", [False, True])
def test_setup_curl_timeout_reports_transport_failure_not_port_conflict(tmp_path, td_running):
    result = _run_setup(tmp_path, 200, HUB, td_running=td_running, hang=True)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Fully configured" not in result.stdout
    assert "did not return a complete HTTP response" in result.stdout
    assert "non-HTTP service" in result.stdout
    assert "curl -fs http://localhost:40404/mcp" in result.stdout
    assert "Port 40404 responded" not in result.stdout
    assert "another service may be using port 40404" not in result.stdout
    assert "free the port" not in result.stdout
    assert ("Launch TouchDesigner" in result.stdout) == (not td_running)


def test_setup_ignores_shadowing_json_module_in_cwd(tmp_path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    marker = workdir / "shadowed.txt"
    (workdir / "json.py").write_text(
        f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text('ran')\nsys.exit(0)\n",
        encoding="utf-8",
    )
    result = _run_setup(
        tmp_path,
        200,
        b"<html>unrelated service</html>",
        td_running=False,
        cwd=workdir,
    )
    assert not marker.exists(), "planted json.py in cwd must not be executed"
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Fully configured" not in result.stdout
    assert "does not look like a twozero MCP hub" in result.stdout


def test_setup_active_hub_ready_ignores_http_proxy(tmp_path):
    result = _run_setup(
        tmp_path,
        200,
        HUB,
        td_running=True,
        extra_env={
            "HTTP_PROXY": "http://127.0.0.1:9",
            "http_proxy": "http://127.0.0.1:9",
            "ALL_PROXY": "http://127.0.0.1:9",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MCP endpoint responded at http://localhost:40404/mcp" in result.stdout
    assert "Fully configured! twozero MCP is ready to use." in result.stdout


def test_setup_reports_missing_curl_when_port_open(tmp_path):
    result = _run_setup(tmp_path, 200, HUB, td_running=False, curl_rc=127)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Port 40404 is open, but curl is not available" in result.stdout
    assert "Install curl, then rerun setup.sh" in result.stdout
    assert "did not return a complete HTTP response" not in result.stdout
    assert "curl -fs http://localhost:40404/mcp" not in result.stdout
