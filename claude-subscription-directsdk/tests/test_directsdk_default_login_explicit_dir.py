"""Default ~/.claude directory selection honors CLI behavior on explicit vs unset CLAUDE_CONFIG_DIR."""
import os


def test_unset_is_kept_when_cli_logs_in_unset(profile, tmp_path, monkeypatch):
    import directsdk_setup as s

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(s, "_DEFAULT_PROBE", {"at": 0.0, "dir": None, "explicit": False})
    monkeypatch.setattr(s, "_auth_logged_in", lambda env, d: d is None)
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CLAUDE_CONFIG_DIR": "/other"}
    assert "CLAUDE_CONFIG_DIR" not in s.apply_config_dir({**env, "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "~/.claude"})


def test_explicit_used_when_only_explicit_logs_in(profile, tmp_path, monkeypatch):
    import directsdk_setup as s

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(s, "_DEFAULT_PROBE", {"at": 0.0, "dir": None, "explicit": False})
    default_dir = os.path.normpath(str(tmp_path / ".claude"))
    monkeypatch.setattr(s, "_auth_logged_in", lambda env, d: d == default_dir)
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "~/.claude/"}
    assert s.apply_config_dir(env)["CLAUDE_CONFIG_DIR"] == default_dir


def test_unset_when_neither_logs_in(profile, tmp_path, monkeypatch):
    import directsdk_setup as s

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(s, "_DEFAULT_PROBE", {"at": 0.0, "dir": None, "explicit": False})
    monkeypatch.setattr(s, "_auth_logged_in", lambda env, d: False)
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "~/.claude"}
    assert "CLAUDE_CONFIG_DIR" not in s.apply_config_dir(env)


def test_pool_login_honors_explicit_default_dir_probe(profile, tmp_path, monkeypatch):
    import directsdk_setup as s

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(s, "_DEFAULT_PROBE", {"at": 0.0, "dir": None, "explicit": False})
    default_dir = os.path.normpath(str(tmp_path / ".claude"))
    monkeypatch.setattr(s, "_auth_logged_in", lambda env, d: d == default_dir)
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    s.apply_pool_login(env, ("config_dir", "~/.claude"))
    assert env["CLAUDE_CONFIG_DIR"] == default_dir


def test_probe_is_cached_and_skipped_for_non_default_dir(profile, tmp_path, monkeypatch):
    import directsdk_setup as s

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(s, "_DEFAULT_PROBE", {"at": 0.0, "dir": None, "explicit": False})
    calls = []

    def fake_probe(env, d):
        calls.append(d)
        return d is not None

    monkeypatch.setattr(s, "_auth_logged_in", fake_probe)
    custom = str(tmp_path / ".claude-work")
    assert s.apply_config_dir({"HOME": str(tmp_path), "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": custom})["CLAUDE_CONFIG_DIR"] == custom
    assert calls == []
    default_dir = os.path.normpath(str(tmp_path / ".claude"))
    assert s.apply_config_dir({"HOME": str(tmp_path), "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "~/.claude"})["CLAUDE_CONFIG_DIR"] == default_dir
    assert s.apply_config_dir({"HOME": str(tmp_path), "CLAUDE_SUBSCRIPTION_DIRECTSDK_CONFIG_DIR": "~/.claude"})["CLAUDE_CONFIG_DIR"] == default_dir
    assert calls == [None, default_dir]
