"""Test bootstrap and shared fixture.

The standalone plugin imports Hermes core (`providers`, `agent`) from a checkout: set
``HERMES_AGENT_REPO`` to your hermes-agent clone (default ``~/.hermes/hermes-agent``).

``profile`` loads this repo exactly as `hermes plugins install` leaves it —
``$HERMES_HOME/plugins/<name>/`` with ``kind: model-provider`` — through core's provider discovery.
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

HERMES_AGENT_REPO = Path(os.environ.get("HERMES_AGENT_REPO") or Path.home() / ".hermes" / "hermes-agent").expanduser()
REPO_ROOT = Path(__file__).resolve().parent
PLUGIN_NAME = "claude-subscription-directsdk-experimental"
for path in (str(HERMES_AGENT_REPO), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

collect_ignore = ["__init__.py", "directsdk.py", "directsdk_setup.py", "admission.py", "model_catalog.py", "extra_usage.py",
                  "inert_mcp.py", "process_tree.py", "concurrency.py", "login_pool.py", "cli_facts.py", "cli_update.py", "plan_history.py",
                  "evals"]


def _folder(path):
    # Resolved, so a folder reached through a symlink is the folder it points to: on merged-/usr Linux /bin is /usr/bin,
    # and a lookup in an env with no PATH searches os.defpath (/bin:/usr/bin).
    return os.path.normcase(os.path.realpath(path))


def _is_claude(path):
    return os.path.splitext(os.path.basename(path))[0].lower() == "claude"


def _run_as_on_a_machine_without_claude_code():
    """The suite runs in a home of its own, without the developer's Claude Code or its settings; a test that needs a
    CLI writes a stand-in.

    On a developer's machine the plugin found theirs: every plugin load ran their `claude --version`, a usage probe
    started their Claude Code, a test read their ~/.claude.json, and the tests that expect no CLI or no login failed.
    An exported pin, CLAUDE_CONFIG_DIR, token or Anthropic key reached the tests too. The suite also ran in their
    Hermes home (~/.hermes with HERMES_HOME unset): core creates the home it is given, and its bootstrap switches the
    process to the dependency environment installed there. This runs when pytest loads the conftest, not in a
    fixture: to set up the package, pytest imports the plugin's __init__.py, which resolves `claude`, before any
    fixture runs."""
    # The plugin's pin, Claude Code's login folder and token, Anthropic keys and endpoints, and what Claude Code sets
    # for a pytest run from inside it. A test that needs one sets it.
    # One name stays: the Claude Code a run names on purpose for the real-CLI session tests (evals/ci.sh's pin). The
    # plugin never reads it, and a Claude Code found on the machine is still hidden below.
    named = os.environ.get("CLAUDE_CODE_BIN")
    for name in [name for name in os.environ if name.startswith(("CLAUDE", "ANTHROPIC_"))]:
        del os.environ[name]
    if named:
        os.environ["CLAUDE_CODE_BIN"] = named
    # No background model-facts refresh or Claude Code update from the suite's fake CLIs; a test of either unsets it.
    os.environ["_CLAUDE_DIRECTSDK_NO_BACKGROUND"] = "1"
    homes = {name: os.environ.get(name, "") for name in ("HOME", "USERPROFILE")}
    scratch = tempfile.mkdtemp(prefix="directsdk-tests-")
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)  # before core is imported, so after its exit handlers
    os.environ["HOME"] = os.path.join(scratch, "home")
    if os.name == "nt":
        os.environ["USERPROFILE"] = os.environ["HOME"]
    os.environ["HERMES_HOME"] = os.path.join(scratch, "hermes-home")
    os.mkdir(os.environ["HOME"])
    os.mkdir(os.environ["HERMES_HOME"])

    import directsdk_setup
    entries = os.environ.get("PATH", "").split(os.pathsep)
    theirs = {_folder(folder) for folder in entries + directsdk_setup._install_prefixes(homes)
              if folder and shutil.which("claude", path=folder)}
    if not theirs:
        return
    os.environ["PATH"] = os.pathsep.join(folder for folder in entries if not folder or _folder(folder) not in theirs)
    which = shutil.which

    def which_but_not_theirs(cmd, mode=os.F_OK | os.X_OK, path=None):
        found = which(cmd, mode, path)
        return None if found and _is_claude(found) and _folder(os.path.dirname(found)) in theirs else found
    # Off PATH, theirs is still in the plugin's install prefixes, /opt/homebrew/bin and /usr/local/bin among them.
    shutil.which = which_but_not_theirs


_run_as_on_a_machine_without_claude_code()


@pytest.fixture(autouse=True)
def _no_extra_usage_state_from_an_earlier_test():
    """The state a profile's processes share is on disk, in the one home the tests without a ``profile`` run in."""
    shutil.rmtree(os.path.join(os.environ["HERMES_HOME"], "plugin-data", "claude-subscription-directsdk", "extra-usage"),
                  ignore_errors=True)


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
    spawn (it alone carries ``--system-prompt-file``) goes to ``turns``, the real Popen, when given, and so does the
    ``taskkill`` that ends a kept turn process on Windows (``subprocess.run`` spawns it through this patched name)."""
    class FakePopen:
        # Not our child, so kill_process_tree sees an already-reaped process and signals nothing.
        pid, returncode = os.getpid(), 0

        def __new__(cls, argv, **kwargs):
            if turns is not None and ("--system-prompt-file" in argv or argv[:1] == ["taskkill"]):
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
