"""Test bootstrap and shared fixture.

The standalone plugin imports Hermes core (`providers`, `agent`) from a checkout: set
``HERMES_AGENT_REPO`` to your hermes-agent clone (default ``~/.hermes/hermes-agent``).

``profile`` loads this repo exactly as `hermes plugins install` leaves it —
``$HERMES_HOME/plugins/<name>/`` with ``kind: model-provider`` — through core's provider discovery.
"""
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERMES_AGENT_REPO = Path(os.environ.get("HERMES_AGENT_REPO") or Path.home() / ".hermes" / "hermes-agent").expanduser()
REPO_ROOT = Path(__file__).resolve().parent
PLUGIN_NAME = "claude-subscription-directsdk-experimental"
for path in (str(HERMES_AGENT_REPO), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

collect_ignore = ["__init__.py", "directsdk.py", "directsdk_setup.py", "admission.py", "model_catalog.py", "extra_usage.py", "plan_history.py",
                  "inert_mcp.py", "process_tree.py", "concurrency.py", "login_pool.py", "evals"]


@pytest.fixture(autouse=True)
def _plan_history_only_in_a_test_home(request, monkeypatch):
    """A fake turn outside the ``profile`` fixture runs against the real Hermes home: keep its plan-limit
    history out of it."""
    if "profile" not in request.fixturenames:
        import plan_history
        monkeypatch.setattr(plan_history, "directory", lambda: None)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    import providers

    home = tmp_path / "hermes-home"
    installed = home / "plugins" / PLUGIN_NAME
    shutil.copytree(REPO_ROOT, installed, ignore=shutil.ignore_patterns(".git", "tests", "evals", "__pycache__"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n", encoding="utf-8")
    # A machine with Claude Code installed must not leak it into offline tests.
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", str(tmp_path / "no-such-claude"))
    for name in tuple(sys.modules):
        if name.startswith("_hermes_user_provider_"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(providers, "_REGISTRY", {})
    monkeypatch.setattr(providers, "_ALIASES", {})
    monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)
    monkeypatch.setattr(providers, "_discovered", False)
    providers._discover_providers()
    result = providers.get_provider_profile(PLUGIN_NAME)
    assert result is not None, "installed-plugin discovery (step 2b) did not register the provider"
    return result


def popen_from_run(run, turns=None):
    """A ``subprocess.Popen`` stand-in that answers through a ``subprocess.run``-style fake, for tests that stub
    the CLI's probes (the plugin spawns its zero-inference probes with Popen so it can own the child). A turn
    spawn (``--max-turns`` in argv) goes to ``turns``, the real Popen, when given."""
    class FakePopen:
        # Not our child, so kill_process_tree sees an already-reaped process and signals nothing.
        pid, returncode = os.getpid(), 0

        def __new__(cls, argv, **kwargs):
            if turns is not None and "--max-turns" in argv:
                return turns(argv, **kwargs)
            return super().__new__(cls)

        def __init__(self, argv, **kwargs):
            self.argv, self.kwargs, self.written, self.answer = argv, kwargs, [], ""
            self.stdin = SimpleNamespace(write=self.written.append, close=self._answer)
            self.stdout = SimpleNamespace(read=lambda: self.answer)

        def _answer(self):
            result = run(self.argv, input="".join(self.written), env=self.kwargs.get("env"), cwd=self.kwargs.get("cwd"),
                         timeout=self.kwargs.get("timeout"), capture_output=True, text=True)
            self.answer = getattr(result, "stdout", "") or ""

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0
    return FakePopen
