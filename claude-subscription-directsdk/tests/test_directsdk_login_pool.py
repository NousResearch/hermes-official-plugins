"""#441 / #37: several Claude logins in one profile, held in Hermes' credential pool.

Core hands the pool row it selected to the client as ``api_key`` (and rebuilds the client with the next row after a
usage limit). The child must then see exactly that login, whatever the profile's single-login settings say, and a
signed-out login must leave rotation where `hermes auth list` shows it.
"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

from conftest import PLUGIN_NAME
from test_directsdk import FAKE

TOKEN_ENV, NATIVE_DIR = "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"
REQUEST = dict(model="sonnet", messages=[{"role": "user", "content": "go"}],
               tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                        "parameters": {"type": "object", "properties": {}}}}])


@pytest.mark.parametrize("kind", ["config_dir", "token"])
def test_a_pooled_login_is_the_only_login_the_child_sees(profile, tmp_path, kind):
    import directsdk
    from hermes_cli.config import get_config_path
    get_config_path().write_text("plugins:\n  enabled: []\n  entries:\n    %s:\n      settings:\n        claude_config_dir: %s\n"
                                 % (PLUGIN_NAME, json.dumps(str(tmp_path / "profile-setting"))), encoding="utf-8")
    capture = tmp_path / "logins.jsonl"
    probe = ("open(os.environ['LOGIN_CAPTURE'], 'a').write(json.dumps({k: os.environ[k] for k in "
             "('CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_OAUTH_TOKEN') if k in os.environ}) + '\\n')\n")
    script = tmp_path / "native.py"
    script.write_text(FAKE.replace("rows=[]", probe + "rows=[]"), encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "LOGIN_CAPTURE": str(capture),
           TOKEN_ENV: "sk-ant-oat01-inherited", NATIVE_DIR: str(tmp_path / "inherited")}
    work = str(tmp_path / "claude-work")
    row = "claude-config-dir:" + work if kind == "config_dir" else "sk-ant-oat01-pooled"
    client = directsdk.Client(command=[sys.executable, str(script)], env=env, api_key=row)
    try:
        assert client.create(**REQUEST).choices[0].message.content == "hello\n"
    finally:
        client.close()
    expected = {NATIVE_DIR: work} if kind == "config_dir" else {TOKEN_ENV: "sk-ant-oat01-pooled"}
    assert [json.loads(line) for line in capture.read_text().splitlines()] == [expected]
    assert client.api_key == "external-process"  # the row never becomes a routing attribute core snapshots


FAKE_STATUS = r"""
import json, os, sys
if sys.argv[1:3] == ['auth', 'status']:
    login = os.environ.get('CLAUDE_CONFIG_DIR', '')
    print(json.dumps({'loggedIn': os.path.exists(os.path.join(login, 'signed-in')), 'subscriptionType': 'max'}))
"""


def test_hermes_auth_add_and_status_track_each_logins_health(profile, tmp_path, monkeypatch, capsys):
    login_pool = sys.modules[profile.auth_handler.__module__]  # the installed copy core calls, not the flat import
    script = tmp_path / "claude.py"
    script.write_text(FAKE_STATUS, encoding="utf-8")
    # The stand-in CLI, run by this interpreter so Windows needs no shebang.
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    home, work = tmp_path / "claude-home", tmp_path / "claude-work"
    for login in (home, work):
        login.mkdir()
    (home / "signed-in").write_text("")
    add = lambda path, label: profile.auth_handler("add", SimpleNamespace(api_key=str(path), label=label, priority=None))
    if not login_pool.pool_supported():
        with pytest.raises(SystemExit, match="needs a Hermes release"):
            add(home, "home")
        return
    from agent.credential_pool import STATUS_DEAD, load_pool
    assert add(home, "home") and add(work, "work")
    with pytest.raises(SystemExit, match="already in this profile's pool"):
        add(home, "again")
    rows = {row.label: row for row in load_pool(PLUGIN_NAME).entries()}
    assert rows["home"].access_token == "claude-config-dir:" + str(home) and rows["home"].last_status != STATUS_DEAD
    assert rows["work"].last_status == STATUS_DEAD  # signed out at add time: never selected
    assert "signed out: CLAUDE_CONFIG_DIR=" in capsys.readouterr().out
    (work / "signed-in").write_text("")
    assert profile.auth_handler("status", SimpleNamespace())
    assert {row.label: row.last_status for row in load_pool(PLUGIN_NAME).entries()}["work"] != STATUS_DEAD


def test_hermes_auth_add_refuses_what_is_not_a_claude_login(profile, tmp_path):
    # A Console API key is not a subscription login (it would 401 as CLAUDE_CODE_OAUTH_TOKEN on every request), and a
    # mistyped directory is a typo first: neither becomes a pool row.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import load_pool
    add = lambda value: profile.auth_handler("add", SimpleNamespace(api_key=value, label=None, priority=None))
    with pytest.raises(SystemExit, match="Console API key"):
        add("sk-ant-api03-" + "x" * 40)
    with pytest.raises(SystemExit, match="Check the path"):
        add(str(tmp_path / "claude-wrok"))
    assert load_pool(PLUGIN_NAME).entries() == []


def test_hermes_auth_status_names_the_login_in_use_and_a_benched_one(profile, tmp_path, monkeypatch, capsys):
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    import time
    from agent.credential_pool import load_pool
    script = tmp_path / "claude.py"
    script.write_text(FAKE_STATUS, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "signed-in").write_text("")
        profile.auth_handler("add", SimpleNamespace(api_key=str(tmp_path / name), label=name, priority=None))
    first = next(row for row in load_pool(PLUGIN_NAME).entries() if row.label == "first")
    load_pool(PLUGIN_NAME).mark_exhausted_and_rotate(status_code=429, credential_id=first.id,
                                                     error_context={"reset_at": time.time() + 3600})
    capsys.readouterr()
    assert profile.auth_handler("status", SimpleNamespace())
    out = capsys.readouterr().out
    lines = {line.split()[1]: line for line in out.splitlines() if line.strip().startswith("#")}
    assert "rate-limited until" in lines["first"] and "rate-limited" not in lines["second"]
    assert "Requests use 'second'" in out


def test_a_signed_out_login_reads_as_terminal_to_the_pool(profile):
    # Core takes a row out of rotation on a 401 whose reason is terminal; it reads the reason from the error's body.
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context
    error = directsdk_setup.ClaudeCodeLoggedOut("no login")
    assert error.status_code == 401 and extract_api_error_context(error)["reason"] == "invalid_token"


def _status_cli(tmp_path, monkeypatch, login_pool, answer):
    """A stand-in `claude` whose `auth status` prints ``answer`` (a dict, or raw text)."""
    script = tmp_path / "claude.py"
    body = json.dumps(answer) if isinstance(answer, dict) else answer
    script.write_text("import sys\nif sys.argv[1:3] == ['auth', 'status']:\n    print(%r)\n" % body, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])


@pytest.mark.parametrize("answer", [{"loggedIn": True, "authMethod": "api_key", "subscriptionType": None},
                                    {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"}])
def test_hermes_auth_add_refuses_a_login_that_bills_api_usage(profile, tmp_path, monkeypatch, answer):
    # `claude auth status` says loggedIn for a Console API key or a cloud backend too; a pool row on it would bill
    # every request to the API. Setup refuses that login with this warning, and so does `hermes auth add`.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import load_pool
    _status_cli(tmp_path, monkeypatch, login_pool, answer)
    (tmp_path / "console").mkdir()
    with pytest.raises(SystemExit, match="bills API usage instead of your Claude subscription"):
        profile.auth_handler("add", SimpleNamespace(api_key=str(tmp_path / "console"), label=None, priority=None))
    assert load_pool(PLUGIN_NAME).entries() == []


@pytest.mark.parametrize("cli", ["missing", "garbage"])
def test_hermes_auth_status_that_cannot_check_a_login_leaves_its_health_alone(profile, tmp_path, monkeypatch, capsys,
                                                                             cli):
    # A missing `claude`, a timeout or output that is not its JSON says nothing about the login: only an explicit
    # "signed out" takes a row out of rotation, or a broken PATH would bench every healthy login.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import STATUS_DEAD, load_pool
    _status_cli(tmp_path, monkeypatch, login_pool, {"loggedIn": True, "subscriptionType": "max"})
    (tmp_path / "work").mkdir()
    profile.auth_handler("add", SimpleNamespace(api_key=str(tmp_path / "work"), label="work", priority=None))
    if cli == "missing":
        monkeypatch.setattr(login_pool, "_resolve", lambda command, env: None)
    else:
        _status_cli(tmp_path, monkeypatch, login_pool, "Error: something went wrong")
    capsys.readouterr()
    assert profile.auth_handler("status", SimpleNamespace())
    assert [row.last_status for row in load_pool(PLUGIN_NAME).entries()] != [STATUS_DEAD]
    assert "not checked" in capsys.readouterr().out


def test_usage_with_every_pooled_login_out_never_reports_another_account(profile, tmp_path, monkeypatch):
    # The pool exists but no login in it is usable now: /usage must say so, not probe the profile's default Claude
    # login (another account, or none) and show that account's plan as this profile's.
    import subprocess
    import time
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.account_usage import fetch_account_usage
    from agent.credential_pool import load_pool
    _status_cli(tmp_path, monkeypatch, login_pool, {"loggedIn": True, "subscriptionType": "max"})
    (tmp_path / "work").mkdir()
    profile.auth_handler("add", SimpleNamespace(api_key=str(tmp_path / "work"), label="work", priority=None))
    row = load_pool(PLUGIN_NAME).entries()[0]
    load_pool(PLUGIN_NAME).mark_exhausted_and_rotate(status_code=429, credential_id=row.id,
                                                     error_context={"reset_at": time.time() + 3600})
    spawned = []

    def no_spawn(argv, **kwargs):
        spawned.append(argv)
        raise OSError("the usage probe must not start Claude Code")

    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND", sys.executable)
    snapshot = fetch_account_usage(PLUGIN_NAME)
    assert snapshot.windows == () and "rate-limited or signed out" in (snapshot.unavailable_reason or "")
    assert spawned == []


FAKE_STATUS_AND_USAGE = r"""
import json, os, sys
if sys.argv[1:3] == ['auth', 'status']:
    login = os.environ.get('CLAUDE_CONFIG_DIR', '')
    print(json.dumps({'loggedIn': os.path.exists(os.path.join(login, 'signed-in')), 'subscriptionType': 'max'}))
    sys.exit(0)
for line in sys.stdin:
    req = json.loads(line)
    if req.get('type') == 'control_request' and req.get('request', {}).get('subtype') == 'get_usage':
        login = os.environ.get('CLAUDE_CONFIG_DIR', '')
        path = os.path.join(login, 'usage.json')
        limits = json.loads(open(path, encoding='utf-8').read()) if os.path.exists(path) else None
        print(json.dumps({'type': 'control_response', 'response': {
            'subtype': 'success', 'request_id': req['request_id'],
            'response': {'rate_limits': limits, 'rate_limits_available': limits is not None}}}), flush=True)
        break
"""


@pytest.mark.parametrize("limits, expect_reopened", [
    ({"limits": [{"kind": "session", "percent": 5}, {"kind": "weekly_all", "percent": 12}]}, True),
    ({"limits": [{"kind": "session", "percent": 10}, {"kind": "weekly_all", "percent": 100}]}, False),
    ({"limits": []}, False),
], ids=["reopened", "still-capped", "empty-unknown"])
def test_hermes_auth_status_lifts_rate_limit_bench_when_usage_reopened(profile, tmp_path, monkeypatch, capsys,
                                                                      limits, expect_reopened):
    import time
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import STATUS_EXHAUSTED, load_pool
    script = tmp_path / "claude.py"
    script.write_text(FAKE_STATUS_AND_USAGE, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "signed-in").write_text("")
        profile.auth_handler("add", SimpleNamespace(api_key=str(tmp_path / name), label=name, priority=None))
    (tmp_path / "first" / "usage.json").write_text(json.dumps(limits), encoding="utf-8")
    (tmp_path / "second" / "usage.json").write_text(json.dumps({"limits": [{"kind": "weekly_all", "percent": 20}]}),
                                                    encoding="utf-8")
    first = next(row for row in load_pool(PLUGIN_NAME).entries() if row.label == "first")
    load_pool(PLUGIN_NAME).mark_exhausted_and_rotate(status_code=429, credential_id=first.id,
                                                     error_context={"reset_at": time.time() + 3600})
    capsys.readouterr()
    assert profile.auth_handler("status", SimpleNamespace())
    out = capsys.readouterr().out
    updated = next(row for row in load_pool(PLUGIN_NAME).entries() if row.label == "first")
    lines = {line.split()[1]: line for line in out.splitlines() if line.strip().startswith("#")}
    if expect_reopened:
        assert updated.last_status != STATUS_EXHAUSTED
        assert "rate-limited until" not in lines["first"]
        assert "quota reopened" in lines["first"]
        assert "Requests use 'first'" in out
    else:
        assert updated.last_status == STATUS_EXHAUSTED
        assert "rate-limited until" in lines["first"]
        assert "Requests use 'second'" in out
