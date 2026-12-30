import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

from hermes_sdk.commands import CliCommand, Skill, SlashCommand

ROOT = Path(__file__).resolve().parents[2]


def test_declarations_match_the_manifest():
    from hermes_security.plugin import plugin
    manifest = json.loads((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    declared = plugin.declarations()
    assert manifest["provides_tools"] == declared["provides_tools"] and len(declared["provides_tools"]) == 9
    # Turn and worker hooks drive automatic continue; the plugin owns no timers or threads.
    assert manifest["provides_hooks"] == declared["provides_hooks"] == ["on_session_end", "subagent_start", "subagent_stop"]
    assert len(plugin.subscriptions) == 3 and plugin.initializer is None
    skills = {item.name: item for item in plugin.extensions if isinstance(item, Skill)}
    assert set(skills) == {"security-audit", "threat-model", "security-diff-review", "validate-finding",
                           "fix-finding", "verify-fix", "define-security-policy"}
    assert all((ROOT / item.path).is_file() for item in skills.values())
    assert [item.name for item in plugin.extensions if isinstance(item, SlashCommand)] == ["security"]
    # `hermes security` belongs to Hermes core; the plugin CLI must not collide with it.
    assert {item.name.split()[0] for item in plugin.extensions if isinstance(item, CliCommand)} == {"security-review"}


def test_cached_service_is_profile_scoped(tmp_path, monkeypatch):
    from hermes_security import plugin
    calls = []

    def factory(directory, *, profile):
        calls.append((directory, profile))
        return object()
    monkeypatch.setitem(sys.modules, "hermes_security.service", SimpleNamespace(SecurityService=factory))
    monkeypatch.setattr(plugin, "_SERVICES", {})
    a = SimpleNamespace(legacy_data_dir=tmp_path / "a", profile="one")
    b = SimpleNamespace(legacy_data_dir=tmp_path / "b", profile="two")
    assert plugin.get_service(a) is plugin.get_service(a)
    assert plugin.get_service(b) is not plugin.get_service(a)
    assert calls == [((tmp_path / "a").resolve(), "one"), ((tmp_path / "b").resolve(), "two")]


def _isolated(code, tmp_path):
    prelude = f"import sys; sys.path[:] = [p for p in sys.path if p not in ({str(ROOT)!r}, '')]\n"
    out = subprocess.run([sys.executable, "-c", prelude + textwrap.dedent(code)], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout.strip()


def test_loads_under_synthetic_hermes_module_name(tmp_path):
    assert _isolated(f"""
        import importlib.util, types
        sys.modules['hermes_plugins'] = types.ModuleType('hermes_plugins'); sys.modules['hermes_plugins'].__path__ = []
        spec = importlib.util.spec_from_file_location('hermes_plugins.hermes_security_test', {str(ROOT / '__init__.py')!r},
                                                      submodule_search_locations=[{str(ROOT)!r}])
        mod = importlib.util.module_from_spec(spec); sys.modules[spec.name] = mod; spec.loader.exec_module(mod)
        assert 'hermes_security' not in sys.modules, 'absolute import leaked'
        assert not hasattr(mod, 'register')
        assert not any(name.endswith(('.service', '.store')) for name in sys.modules if name.startswith(spec.name)), 'eager service'
        print(len(mod.plugin.tools))
    """, tmp_path) == "9"
    assert list(tmp_path.iterdir()) == []


def test_the_standalone_command_line_never_imports_hermes(tmp_path):
    assert _isolated(f"""
        import runpy
        sys.path.insert(0, {str(ROOT)!r})
        for name in ('hermes_sdk', 'hermes_cli', 'hermes_constants'):
            sys.modules[name] = None
        sys.argv = ['hermes_security', '--help']
        try:
            runpy.run_module('hermes_security', run_name='__main__')
        except SystemExit as stop:
            assert stop.code == 0
    """, tmp_path).startswith('{"ok": true')
