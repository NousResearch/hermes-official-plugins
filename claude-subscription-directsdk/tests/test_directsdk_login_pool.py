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
    # The runnable sign-in as this OS's shell writes it (PowerShell sets $env: on Windows).
    assert f"signed out: sign in with `{login_pool.sign_in_command(config_dir=str(work))}`" in capsys.readouterr().out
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
    missing = tmp_path / "claude-wrok"
    with pytest.raises(SystemExit) as typo:
        add(str(missing))
    # Plainly a path, so the reply names it and the sign-in that creates it, runnable as shown.
    assert f"{missing} doesn't exist" in str(typo.value)
    assert login_pool.sign_in_command(config_dir=str(missing)) in str(typo.value)
    assert load_pool(PLUGIN_NAME).entries() == []


@pytest.mark.parametrize("value", ["session-cookie-" + "x" * 40, "claude-wrok"])
def test_an_invalid_login_is_refused_without_echoing_it(profile, tmp_path, value):
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import load_pool
    # A bare word is not echoed either: it may be a mistyped paste, so only a value shaped like a path is named.
    raw = value
    with pytest.raises(SystemExit, match="Check the path") as excinfo:
        login_pool.parse_login(raw)
    message = str(excinfo.value)
    assert raw not in message
    assert os.path.abspath(raw) not in message
    with pytest.raises(SystemExit) as excinfo:
        profile.auth_handler("add", SimpleNamespace(api_key=raw, label=None, priority=None))
    message = str(excinfo.value)
    assert "Check the path" in message
    assert raw not in message
    assert os.path.abspath(raw) not in message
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


@pytest.mark.parametrize("usage, lifted", [
    ({"limits": [{"kind": "session", "percent": 12}, {"kind": "weekly_all", "percent": 40}]}, True),
    ({"five_hour": {"utilization": 0.3}, "seven_day": {"utilization": 0.5}}, True),  # legacy 0..1 fractions
    # Whole percents beside utilization_precise (null when Claude Code has no decimal): 1 is 1%, not a full window.
    ({"five_hour": {"utilization": 1, "utilization_precise": None}, "seven_day": {"utilization": 64}}, True),
    ({"limits": [{"kind": "session", "percent": 12}, {"kind": "weekly_all", "percent": 100}]}, False),
    ({"limits": []}, False),  # names no account-wide window: nothing says the limit reopened
    (None, False),  # get_usage gave no answer
], ids=["open", "legacy-open", "percent-open", "weekly-full", "no-windows", "unanswered"])
def test_hermes_auth_status_lifts_a_bench_whose_plan_limit_reopened_early(profile, tmp_path, monkeypatch, capsys,
                                                                          usage, lifted):
    """#690: a reset credit or an early reset reopens the account before the bench's reset time; `auth status` asks
    Claude Code's get_usage for each benched directory login and puts it back when every account-wide window has
    room. A token login is never probed: get_usage answers rate_limits_available: false for any env token."""
    import time
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import STATUS_EXHAUSTED, load_pool
    _status_cli(tmp_path, monkeypatch, login_pool, {"loggedIn": True, "subscriptionType": "max"})
    (tmp_path / "work").mkdir()
    profile.auth_handler("add", SimpleNamespace(api_key=str(tmp_path / "work"), label="work", priority=None))
    profile.auth_handler("add", SimpleNamespace(api_key="sk-ant-oat01-pooled", label="token", priority=None))
    for row in load_pool(PLUGIN_NAME).entries():
        load_pool(PLUGIN_NAME).mark_exhausted_and_rotate(status_code=429, credential_id=row.id,
                                                         error_context={"reset_at": time.time() + 3600})
    probed = []
    monkeypatch.setattr(login_pool, "fetch_usage",
                        lambda login=None, **_: (probed.append(login), (usage, None if usage else "no answer"))[1],
                        raising=False)
    capsys.readouterr()
    assert profile.auth_handler("status", SimpleNamespace())
    rows = {row.label: row.last_status for row in load_pool(PLUGIN_NAME).entries()}
    assert probed == [("config_dir", str(tmp_path / "work"))]
    assert (rows["work"] != STATUS_EXHAUSTED) is lifted and rows["token"] == STATUS_EXHAUSTED
    work = next(line for line in capsys.readouterr().out.splitlines() if " work " in line)
    assert ("back in rotation" in work) is lifted and ("rate-limited until" in work) is not lifted


def test_a_signed_out_login_reads_as_terminal_to_the_pool(profile):
    # Core takes a row out of rotation on a 401 whose reason is terminal; it reads the reason from the error's body
    # and only enters pool rotation when classify_api_error keeps reason=auth and should_rotate_credential=True.
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context
    from agent.error_classifier import FailoverReason, classify_api_error
    error = directsdk_setup.ClaudeCodeLoggedOut("no login")
    assert error.status_code == 401 and extract_api_error_context(error)["reason"] == "invalid_token"
    verdict = classify_api_error(error, provider=profile.name, model="sonnet")
    assert (verdict.reason, verdict.should_rotate_credential, verdict.should_fallback) == (
        FailoverReason.auth, True, True
    )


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


@pytest.mark.parametrize("cli", ["missing", "garbage"])
def test_hermes_auth_add_refuses_config_dir_when_billing_status_cannot_be_verified(profile, tmp_path, monkeypatch, cli):
    # #650: for config-dir rows, when `claude auth status` cannot run or gives no JSON answer, billing was never
    # checked, so `add` refuses to enroll an unverified directory login instead of adding it as selectable.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import load_pool
    if cli == "missing":
        monkeypatch.setattr(login_pool, "_resolve", lambda command, env: None)
    else:
        _status_cli(tmp_path, monkeypatch, login_pool, "Error: timed out")
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(SystemExit, match="could not verify Claude login billing"):
        profile.auth_handler("add", SimpleNamespace(api_key=str(work), label="work", priority=None))
    assert load_pool(PLUGIN_NAME).entries() == []


@pytest.mark.parametrize("cli", ["missing", "garbage"])
def test_hermes_auth_add_allows_setup_token_when_auth_status_is_unknown(profile, tmp_path, monkeypatch, capsys, cli):
    # #650 / review: `sk-ant-oat` setup tokens cannot be validated offline via `claude auth status`, so an absent
    # or unanswered CLI must not block adding a valid token row.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import STATUS_DEAD, load_pool
    if cli == "missing":
        monkeypatch.setattr(login_pool, "_resolve", lambda command, env: None)
    else:
        _status_cli(tmp_path, monkeypatch, login_pool, "Error: timed out")
    token = "sk-ant-oat01-" + "t" * 24
    assert profile.auth_handler("add", SimpleNamespace(api_key=token, label="tok", priority=None))
    rows = load_pool(PLUGIN_NAME).entries()
    assert len(rows) == 1
    assert rows[0].access_token == token and rows[0].last_status != STATUS_DEAD
    assert "not checked" in capsys.readouterr().out


def test_pool_login_and_client_refuse_console_api_key(profile, tmp_path, monkeypatch):
    # #650: a Console API key written outside `hermes auth add` must never be treated as a pooled OAuth token
    # or handed to Claude Code as CLAUDE_CODE_OAUTH_TOKEN.
    import directsdk
    import directsdk_setup
    from agent.agent_runtime_helpers import extract_api_error_context
    console_key = "sk-ant-api03-" + "x" * 30
    assert directsdk_setup.pool_login(console_key) is None
    assert directsdk_setup.pool_login("sk-ant-oat01-valid") == ("token", "sk-ant-oat01-valid")
    marker = tmp_path / "spawned.txt"
    script = tmp_path / "native.py"
    script.write_text(f"open({str(marker)!r}, 'w').write('ran')\n", encoding="utf-8")
    client = directsdk.Client(command=[sys.executable, str(script)], env={"PATH": os.defpath, "HOME": str(tmp_path)},
                              api_key=console_key)
    try:
        with pytest.raises(directsdk_setup.ClaudeCodeLoggedOut, match="Console API key") as excinfo:
            client.create(**REQUEST)
        assert excinfo.value.status_code == 401
        assert extract_api_error_context(excinfo.value)["reason"] == "invalid_token"
    finally:
        client.close()
    assert not marker.exists()

    # Also rejected when read through apply_login() -> current_pool_login() (no api_key passed to Client).
    try:
        import agent.credential_pool_plugin as pool_plugin
    except ImportError:
        return
    monkeypatch.setattr(pool_plugin, "external_process_pool_key", lambda provider: console_key)
    with pytest.raises(directsdk_setup.ClaudeCodeLoggedOut, match="Console API key"):
        directsdk_setup.apply_login({"PATH": os.defpath})


def test_pooled_config_dir_turn_does_not_spawn_extra_auth_status(profile, tmp_path, monkeypatch):
    # #650 / review: pooled config-dir rows must not spawn an extra `claude auth status` subprocess on the turn path.
    import directsdk
    log_path = tmp_path / "calls.jsonl"
    work = tmp_path / "claude-work"
    work.mkdir()
    script = tmp_path / "native.py"
    prefix = (
        "import json, sys\n"
        f"open({str(log_path)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1:3]) + '\\n')\n"
    )
    script.write_text(prefix + FAKE, encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    for var in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        monkeypatch.delenv(var, raising=False)
    client = directsdk.Client(command=[sys.executable, str(script)], api_key="claude-config-dir:" + str(work))
    try:
        assert client.create(**REQUEST).choices[0].message.content == "hello\n"
    finally:
        client.close()
    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert ["auth", "status"] not in calls
    assert len(calls) == 1


def test_auth_add_refuses_a_folder_that_adds_no_usable_login(profile, tmp_path, monkeypatch):
    # A signed-out folder as the pool's only login would take over from the profile's own login and fail every
    # request; a second folder signed in to an account already pooled shares that plan limit. Both are refused with
    # the one sign-in command that fixes them, and the pool is unchanged.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import load_pool
    script = tmp_path / "claude.py"
    script.write_text(FAKE_STATUS, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    add = lambda path: profile.auth_handler("add", SimpleNamespace(api_key=str(path), label=None, priority=None))
    work, twin, empty = (tmp_path / name for name in ("work", "twin", "empty"))
    for folder in (work, twin, empty):
        folder.mkdir()
    for folder in (work, twin):
        (folder / "signed-in").write_text("")
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "acct-1", "emailAddress": "me@example.invalid"}}), encoding="utf-8")
    with pytest.raises(SystemExit) as signed_out:
        add(empty)
    assert f"no Claude account is signed in to {empty}" in str(signed_out.value)
    assert login_pool.sign_in_command(config_dir=str(empty)) in str(signed_out.value) and "<dir>" not in str(signed_out.value)
    assert add(work)
    with pytest.raises(SystemExit) as same:
        add(twin)
    assert "same Claude account (me@example.invalid) as login #1" in str(same.value)
    assert [row.label for row in load_pool(PLUGIN_NAME).entries()] == ["work"]


APP_STATUS = r"""
import json, os, sys
if sys.argv[1:3] == ['auth', 'status']:
    login = os.environ.get('CLAUDE_CONFIG_DIR') or os.path.join(os.environ['HOME'], '.claude')
    signed = os.path.exists(os.path.join(login, 'signed-in'))
    print(json.dumps({'loggedIn': signed, 'subscriptionType': 'max',
                      'email': os.path.basename(login) + '@example.com' if signed else None}))
"""


def test_an_account_added_from_the_app_keeps_the_profile_login_in_use(profile, tmp_path, monkeypatch):
    # Hermes' app adds ANOTHER account (keep_profile_login): the first pooled row would otherwise replace the
    # profile's own signed-in login, so that login joins first. Rows carry their folder (login_dir) and the
    # account `auth status` names, so the app can list and sign each one in again.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    from agent.credential_pool import load_pool
    script = tmp_path / "claude.py"
    script.write_text(APP_STATUS, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Claude Code's home on Windows (Node os.homedir())
    monkeypatch.delenv(NATIVE_DIR, raising=False)
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    own, added = tmp_path / ".claude", tmp_path / "account-1"
    for login in (own, added):
        login.mkdir()
        (login / "signed-in").write_text("")
    assert profile.auth_handler("add", SimpleNamespace(api_key=str(added), label=None, priority=None,
                                                      keep_profile_login=True))
    rows = [(row.label, row.extra.get("login_dir")) for row in load_pool(PLUGIN_NAME).entries()]
    assert rows == [(".claude@example.com", str(own)), ("account-1@example.com", str(added))]


def _signed_in(folder, account, email):
    folder.mkdir(exist_ok=True)
    (folder / "signed-in").write_text("")
    (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": account, "emailAddress": email}}),
                                         encoding="utf-8")


def _default_login_pooled(profile, tmp_path, monkeypatch):
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    script = tmp_path / "claude.py"
    script.write_text(APP_STATUS, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(NATIVE_DIR, raising=False)
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    # Claude Code's default login (CLAUDE_CONFIG_DIR unset, how the plugin runs the ~/.claude row) keeps its account
    # in ~/.claude.json; ~/.claude/.claude.json is only what a sign-in with CLAUDE_CONFIG_DIR=~/.claude exported left.
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "signed-in").write_text("")
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "accountUuid": "acct-default", "emailAddress": "default@example.invalid"}}), encoding="utf-8")
    return lambda path: profile.auth_handler("add", SimpleNamespace(api_key=str(path), label=None, priority=None,
                                                                    keep_profile_login=True))


def test_another_account_is_not_refused_for_a_stale_file_in_the_default_folder(profile, tmp_path, monkeypatch):
    # #984: the default row's account is the one in ~/.claude.json. A leftover ~/.claude/.claude.json naming the
    # account being added must not make a different account read as a duplicate of login #1.
    add = _default_login_pooled(profile, tmp_path, monkeypatch)
    from agent.credential_pool import load_pool
    _signed_in(tmp_path / "account-1", "acct-other", "other@example.invalid")
    assert add(tmp_path / "account-1")
    (tmp_path / ".claude" / ".claude.json").write_text(json.dumps({"oauthAccount": {
        "accountUuid": "acct-second", "emailAddress": "second@example.invalid"}}), encoding="utf-8")
    _signed_in(tmp_path / "account-2", "acct-second", "second@example.invalid")
    assert add(tmp_path / "account-2")
    assert len(load_pool(PLUGIN_NAME).entries()) == 3


def test_a_folder_signed_in_to_the_default_login_account_is_refused(profile, tmp_path, monkeypatch):
    # The same rule the other way: a new folder signed in to the default login's account (from ~/.claude.json)
    # shares its plan limit, so it is refused as a twin of the pooled default row.
    add = _default_login_pooled(profile, tmp_path, monkeypatch)
    from agent.credential_pool import load_pool
    _signed_in(tmp_path / "account-1", "acct-other", "other@example.invalid")
    assert add(tmp_path / "account-1")
    _signed_in(tmp_path / "account-2", "acct-default", "default@example.invalid")
    with pytest.raises(SystemExit) as same:
        add(tmp_path / "account-2")
    assert "same Claude account (default@example.invalid) as login #1" in str(same.value)
    assert len(load_pool(PLUGIN_NAME).entries()) == 2


def test_a_login_signed_in_again_outside_hermes_rejoins_rotation_without_a_reset(profile, tmp_path, monkeypatch):
    # The failure this guards: the only pooled login hit its time limit (DEAD), was signed in again with
    # `claude auth login`, and the next scheduled run still refused "Every login ... is signed out" until a manual
    # `hermes auth reset`. Core now asks the plugin before refusing, and the fixed login serves the request.
    login_pool = sys.modules[profile.auth_handler.__module__]
    if not login_pool.pool_supported():
        pytest.skip("core without the external-process pool seam refuses every add")
    try:
        from agent.credential_pool_plugin import external_process_login, revive_signed_back_in  # noqa: F401
    except ImportError:
        pytest.skip("core without the recheck_signed_out seam")
    from agent.credential_pool import STATUS_DEAD, load_pool
    from hermes_cli.auth_constants import AuthError
    monkeypatch.setattr(sys.modules["agent.credential_pool_plugin"], "_LAST_RECHECK", {})
    script = tmp_path / "claude.py"
    script.write_text(FAKE_STATUS, encoding="utf-8")
    monkeypatch.setattr(login_pool, "_resolve", lambda command, env: [sys.executable, str(script)])
    main = tmp_path / "main"
    main.mkdir()
    (main / "signed-in").write_text("")
    profile.auth_handler("add", SimpleNamespace(api_key=str(main), label="main", priority=None))
    (main / "signed-in").unlink()  # the login hits its time limit; a request on it is refused signed out
    row = load_pool(PLUGIN_NAME).entries()[0]
    load_pool(PLUGIN_NAME).mark_exhausted_and_rotate(status_code=401, credential_id=row.id, error_context={
        "reason": "invalid_token", "message": "Claude login signed out"})
    assert load_pool(PLUGIN_NAME).entries()[0].last_status == STATUS_DEAD  # out of rotation
    with pytest.raises(AuthError, match="Every login in this profile"):
        external_process_login(PLUGIN_NAME, mode="select")

    (main / "signed-in").write_text("")  # `CLAUDE_CONFIG_DIR=main claude auth login`
    sys.modules["agent.credential_pool_plugin"]._LAST_RECHECK.clear()
    picked = external_process_login(PLUGIN_NAME, mode="select")
    assert picked is not None and picked.api_key == "claude-config-dir:" + str(main)
    assert load_pool(PLUGIN_NAME).entries()[0].last_status != STATUS_DEAD


def test_the_recheck_revives_only_a_signed_in_subscription_login(profile, tmp_path, monkeypatch):
    login_pool = sys.modules[profile.auth_handler.__module__]
    assert profile.recheck_signed_out(SimpleNamespace(access_token="sk-ant-oat01-dead")) is False
    monkeypatch.setattr(login_pool, "login_status", lambda login: {"known": False, "logged_in": False, "plan": "",
                                                                   "metered": None, "detail": "no answer"})
    assert profile.recheck_signed_out(SimpleNamespace(access_token="claude-config-dir:" + str(tmp_path))) is False
    monkeypatch.setattr(login_pool, "login_status", lambda login: {"known": True, "logged_in": True, "plan": "",
                                                                   "metered": "Console API key", "detail": ""})
    assert profile.recheck_signed_out(SimpleNamespace(access_token="claude-config-dir:" + str(tmp_path))) is False
    monkeypatch.setattr(login_pool, "login_status", lambda login: {"known": True, "logged_in": True, "plan": "max",
                                                                   "metered": None, "detail": ""})
    assert profile.recheck_signed_out(SimpleNamespace(access_token="claude-config-dir:" + str(tmp_path))) is True
