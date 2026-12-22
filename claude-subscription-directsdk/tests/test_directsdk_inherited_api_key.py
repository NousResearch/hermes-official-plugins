"""An Anthropic API credential Hermes holds for its own ``anthropic`` provider never reaches Claude Code.

Hermes loads ``~/.hermes/.env`` into its process, so ``ANTHROPIC_API_KEY`` set for the ``anthropic``
provider is inherited by this plugin too. Claude Code would sign in with that key and bill API usage
instead of the subscription; the turn path refused it instead, so picking a subscription model failed
(and Hermes fell back to another provider) whenever the same Hermes also used the API-key provider.

Each test reads the environment the fake CLI actually received.
"""
import sys

import pytest

from test_directsdk import FAKE
from test_directsdk_telemetry import CAPTURE, _captured, _discovery_envs, _turn_env

CREDENTIALS = {
    "ANTHROPIC_API_KEY": "sk-ant-api-test",
    "ANTHROPIC_AUTH_TOKEN": "bearer-test",
    "ANTHROPIC_FOUNDRY_API_KEY": "foundry-test",
}


def _inherited_turn_env(profile, tmp_path, monkeypatch):
    """A turn as the gateway runs it: no explicit env, so the child inherits Hermes' own process env."""
    for key, value in CREDENTIALS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / "env.jsonl"))
    script = tmp_path / "native.py"
    script.write_text(FAKE.replace("rows=[]", CAPTURE + "rows=[]"))
    client = profile.create_client(command=[sys.executable, str(script)])
    try:
        client.create(model="sonnet", messages=[{"role": "user", "content": "go"}],
                      tools=[{"type": "function", "function": {"name": "probe", "description": "TAIL",
                                                               "parameters": {"type": "object", "properties": {}}}}])
    finally:
        client.close()
    (env,) = _captured(tmp_path)
    return env


@pytest.mark.parametrize("child", ["discovery", "turn"])
def test_an_inherited_api_credential_never_reaches_the_child(profile, tmp_path, monkeypatch, child):
    """The turn used to raise on the inherited key; discovery passed it to `claude auth status`."""
    envs = (_discovery_envs(profile, tmp_path, **CREDENTIALS) if child == "discovery"
            else [_inherited_turn_env(profile, tmp_path, monkeypatch)])
    for env in envs:
        leaked = sorted(k for k in CREDENTIALS if k in env)
        assert leaked == [], f"API credential reached the child: {leaked}"


BOOTSTRAP = {"OP_SERVICE_ACCOUNT_TOKEN": "ops_test", "BWS_ACCESS_TOKEN": "bws-test"}


@pytest.mark.parametrize("child", ["discovery", "turn"])
def test_a_secret_source_bootstrap_token_never_reaches_the_child(profile, tmp_path, monkeypatch, child):
    """`secrets.onepassword` needs OP_SERVICE_ACCOUNT_TOKEN in Hermes' process env; core keeps it from every
    child (Tier 1), and the plugin's own child env used to carry it to Claude Code."""
    for key, value in BOOTSTRAP.items():
        monkeypatch.setenv(key, value)
    envs = (_discovery_envs(profile, tmp_path, **BOOTSTRAP) if child == "discovery"
            else [_inherited_turn_env(profile, tmp_path, monkeypatch)])
    for env in envs:
        leaked = sorted(k for k in BOOTSTRAP if k in env)
        assert leaked == [], f"secret-source bootstrap token reached the child: {leaked}"


VAULT_AUTH = {"OP_CONNECT_HOST": "http://127.0.0.1:8080", "OP_CONNECT_TOKEN": "connect-test",
              "OP_SESSION": "session-test", "OP_SESSION_my_team": "account-session-test"}


@pytest.mark.parametrize("child", ["discovery", "turn"])
def test_a_1password_connect_or_signin_login_never_reaches_the_child(profile, tmp_path, monkeypatch, child):
    """1Password's Connect login and `op signin` sessions open the vault as the service-account token does; core
    strips them from its own children (Tier 1), and the plugin's child env used to carry them to Claude Code."""
    for key, value in VAULT_AUTH.items():
        monkeypatch.setenv(key, value)
    envs = (_discovery_envs(profile, tmp_path, **VAULT_AUTH) if child == "discovery"
            else [_inherited_turn_env(profile, tmp_path, monkeypatch)])
    for env in envs:
        leaked = sorted(k for k in VAULT_AUTH if k in env)
        assert leaked == [], f"1Password vault login reached the child: {leaked}"


def test_1password_names_match_as_core_matches_them():
    """Case-folded, the open-ended `OP_SESSION_<account>` by prefix; other `OP_*` settings stay."""
    import directsdk_setup

    env = {"op_connect_token": "a", "Op_Session_work": "b", "OP_ACCOUNT": "my", "OP_SESSIONX": "c"}
    assert directsdk_setup.drop_api_credentials(env) == {"OP_ACCOUNT": "my", "OP_SESSIONX": "c"}


def test_an_explicit_env_keeps_its_api_credential(profile, tmp_path):
    """`Client(env=...)` is a controlled fixture (the offline evals log native in with a fixture key)."""
    env = _turn_env(profile, tmp_path, **CREDENTIALS)
    assert {k: env.get(k) for k in CREDENTIALS} == CREDENTIALS
