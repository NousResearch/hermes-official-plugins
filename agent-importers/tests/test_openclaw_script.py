"""The bundled ``openclaw_to_hermes.py`` migration script, ported from core's
``tests/skills/test_openclaw_migration.py``."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "openclaw-migration"
    / "scripts"
    / "openclaw_to_hermes.py"
)


def load_module():
    spec = importlib.util.spec_from_file_location("openclaw_to_hermes", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_extract_markdown_entries_promotes_heading_context():
    mod = load_module()
    text = """# MEMORY.md - Long-Term Memory

## Tyler Williams

- Founder of VANTA Research
- Timezone: America/Los_Angeles

### Active Projects

- Hermes Agent
"""
    entries = mod.extract_markdown_entries(text)
    assert "Tyler Williams: Founder of VANTA Research" in entries
    assert "Tyler Williams: Timezone: America/Los_Angeles" in entries
    assert "Tyler Williams > Active Projects: Hermes Agent" in entries


@pytest.mark.parametrize(("markdown", "expected"), [
    pytest.param(
        "# Repository\n### Staging\n- Deploy to staging\n### Production\n- Deploy to production\n",
        ["Repository > Staging: Deploy to staging",
         "Repository > Production: Deploy to production"],
        id="skipped-level-siblings",
    ),
    pytest.param(
        "### Sub\n- Sub notes\n## Main\n- Main notes\n",
        ["Sub: Sub notes", "Main: Main notes"],
        id="document-starts-at-level-three",
    ),
])
def test_extract_markdown_entries_uses_markdown_levels(markdown, expected):
    assert load_module().extract_markdown_entries(markdown) == expected


def test_merge_entries_respects_limit_and_reports_overflow():
    mod = load_module()
    existing = ["alpha"]
    incoming = ["beta", "gamma is too long"]
    merged, stats, overflowed = mod.merge_entries(existing, incoming, limit=12)
    assert merged == ["alpha", "beta"]
    assert stats["added"] == 1
    assert stats["overflowed"] == 1
    assert overflowed == ["gamma is too long"]










def test_migrator_copies_skill_and_merges_allowlist(tmp_path: Path):
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()

    (source / "workspace" / "skills" / "demo-skill").mkdir(parents=True)
    (source / "workspace" / "skills" / "demo-skill" / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo\n---\n\nbody\n",
        encoding="utf-8",
    )
    (source / "exec-approvals.json").write_text(
        json.dumps(
            {
                "agents": {
                    "*": {
                        "allowlist": [
                            {"pattern": "/usr/bin/*"},
                            {"pattern": "/home/test/**"},
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (target / "config.yaml").write_text("command_allowlist:\n  - /usr/bin/*\n", encoding="utf-8")

    migrator = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=True,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=False,
        output_dir=target / "migration-report",
    )
    report = migrator.migrate()

    imported_skill = target / "skills" / mod.SKILL_CATEGORY_DIRNAME / "demo-skill" / "SKILL.md"
    assert imported_skill.exists()
    assert "/home/test/**" in (target / "config.yaml").read_text(encoding="utf-8")
    assert report["summary"]["migrated"] >= 2
    # The merge is written atomically — no temp file survives the run.
    assert [p.name for p in target.glob(".tmp*")] == []


def _allowlist_migrator(mod, tmp_path: Path, existing_config: str):
    """Migrator wired to merge an exec-approvals allowlist into config.yaml."""
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()
    source.mkdir(parents=True)
    (source / "exec-approvals.json").write_text(
        json.dumps({"agents": {"*": {"allowlist": [{"pattern": "/home/test/**"}]}}}),
        encoding="utf-8",
    )
    (target / "config.yaml").write_text(existing_config, encoding="utf-8")
    return mod.Migrator(
        source_root=source,
        target_root=target,
        execute=True,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=False,
        output_dir=target / "migration-report",
    ), target / "config.yaml"


MALFORMED_HERMES_CONFIG = """\
model: hermes-4-405b
api_key_env: OPENROUTER_API_KEY
command_allowlist:
  - /usr/bin/*
approvals:
  deny: [shutdown *
telegram:
  enabled: true
"""


def test_unreadable_config_is_refused_not_overwritten(tmp_path: Path):
    """A present-but-unparseable config.yaml must survive the migration.

    ``load_yaml_file`` returned ``{}`` for an absent file AND for one it could
    not parse; the config-mutating steps read, merge and write the whole
    mapping back, so a YAML syntax error meant every existing setting was
    replaced by just the merged section.  Same defect as the ported twin in
    this plugin's ``importer.py``.
    """
    mod = load_module()
    migrator, config_path = _allowlist_migrator(
        mod, tmp_path, MALFORMED_HERMES_CONFIG)
    before = config_path.read_bytes()

    report = migrator.migrate()

    assert config_path.read_bytes() == before
    allowlist = [i for i in report["items"] if i["kind"] == "command-allowlist"]
    assert allowlist and allowlist[0]["status"] == mod.STATUS_ERROR
    assert "not valid YAML" in allowlist[0]["reason"]


def test_unreadable_config_blocks_later_config_steps_instead_of_partial_writes(
        tmp_path: Path):
    """One refusal flips the existing _config_apply_blocked short-circuit."""
    mod = load_module()
    migrator, config_path = _allowlist_migrator(
        mod, tmp_path, MALFORMED_HERMES_CONFIG)

    report = migrator.migrate()

    assert migrator._config_apply_blocked is True
    statuses = {
        i["status"] for i in report["items"]
        if i["kind"] in mod.Migrator._CONFIG_MUTATING_OPTIONS
    }
    # Nothing claimed a successful config write.
    assert "migrated" not in statuses
    assert config_path.read_text(encoding="utf-8") == MALFORMED_HERMES_CONFIG


def test_readable_config_keeps_every_pre_existing_key(tmp_path: Path):
    mod = load_module()
    migrator, config_path = _allowlist_migrator(
        mod,
        tmp_path,
        "model: hermes-4-405b\n"
        "api_key_env: OPENROUTER_API_KEY\n"
        "command_allowlist:\n  - /usr/bin/*\n",
    )

    migrator.migrate()

    import hermes_yaml as yaml

    merged = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert merged["model"] == "hermes-4-405b"
    assert merged["api_key_env"] == "OPENROUTER_API_KEY"
    assert "/usr/bin/*" in merged["command_allowlist"]
    assert "/home/test/**" in merged["command_allowlist"]


def test_absent_config_is_still_created(tmp_path: Path):
    """The guard must not break first-time creation.

    Only ``absent`` may read as ``{}``; ``model-config`` creates config.yaml
    from scratch when the target has none.
    """
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()
    source.mkdir()
    (source / "openclaw.json").write_text(
        json.dumps({"agents": {"defaults": {"model": "anthropic/claude-sonnet-4"}}}),
        encoding="utf-8",
    )
    config_path = target / "config.yaml"
    assert not config_path.exists()

    mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=True, migrate_secrets=False,
        output_dir=None, selected_options={"model-config"},
    ).migrate()

    assert "anthropic/claude-sonnet-4" in config_path.read_text(encoding="utf-8")


def test_symlinked_config_stays_a_symlink(tmp_path: Path):
    """Managed deployments symlink ~/.hermes/config.yaml into a dotfiles repo.

    A plain ``os.replace`` onto the link would detach it into a regular file;
    ``dump_yaml_file`` resolves the link first, as ``utils.atomic_replace`` does.
    """
    mod = load_module()
    real = tmp_path / "dotfiles" / "config.yaml"
    real.parent.mkdir(parents=True)
    real.write_text("model: hermes-4-405b\ncommand_allowlist:\n  - /usr/bin/*\n",
                    encoding="utf-8")
    migrator, config_path = _allowlist_migrator(mod, tmp_path, "placeholder: true\n")
    config_path.unlink()
    config_path.symlink_to(real)

    migrator.migrate()

    assert config_path.is_symlink()
    assert config_path.resolve() == real.resolve()
    assert "/home/test/**" in real.read_text(encoding="utf-8")
    assert "hermes-4-405b" in real.read_text(encoding="utf-8")


def test_unreadable_config_refused_by_model_config_too(tmp_path: Path):
    """The refusal is at the shared helper, so every config step inherits it."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()
    source.mkdir()
    (source / "openclaw.json").write_text(
        json.dumps({"agents": {"defaults": {"model": "anthropic/claude-sonnet-4"}}}),
        encoding="utf-8",
    )
    config_path = target / "config.yaml"
    config_path.write_text(MALFORMED_HERMES_CONFIG, encoding="utf-8")

    report = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=True, migrate_secrets=False,
        output_dir=None, selected_options={"model-config"},
    ).migrate()

    assert config_path.read_text(encoding="utf-8") == MALFORMED_HERMES_CONFIG
    items = [i for i in report["items"] if i["kind"] == "model-config"]
    assert items and items[0]["status"] == mod.STATUS_ERROR


def test_migrator_optionally_imports_supported_secrets_and_messaging_settings(tmp_path: Path):
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)

    (source / "credentials").mkdir(parents=True)
    (source / "openclaw.json").write_text(
        json.dumps(
            {
                "agents": {"defaults": {"workspace": "/tmp/openclaw-workspace"}},
                "channels": {"telegram": {"botToken": "123:abc"}},
            }
        ),
        encoding="utf-8",
    )
    (source / "credentials" / "telegram-default-allowFrom.json").write_text(
        json.dumps({"allowFrom": ["111", "222"]}),
        encoding="utf-8",
    )
    target.mkdir()

    migrator = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=True,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=True,
        output_dir=target / "migration-report",
    )
    migrator.migrate()

    env_text = (target / ".env").read_text(encoding="utf-8")
    # Hermes dropped MESSAGING_CWD: OpenClaw's workspace becomes terminal.cwd in config.yaml.
    assert "MESSAGING_CWD" not in env_text
    assert mod.load_yaml_file(target / "config.yaml")["terminal"]["cwd"] == "/tmp/openclaw-workspace"
    assert "TELEGRAM_ALLOWED_USERS=111,222" in env_text
    assert "TELEGRAM_BOT_TOKEN=123:abc" in env_text


def test_a_workspace_inside_the_openclaw_dir_is_not_made_the_working_directory(tmp_path: Path, monkeypatch):
    """``~/.openclaw/workspace`` (OpenClaw's default, spelled with ``~``) stays OpenClaw's: Hermes would
    otherwise run in the old workspace and pick up its AGENTS.md / MEMORY.md."""
    mod = load_module()
    monkeypatch.setenv("HOME", str(tmp_path))  # what ``~`` expands to (POSIX)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # ... and on Windows
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    (source / "openclaw.json").write_text(
        json.dumps({"agents": {"defaults": {"workspace": "~/.openclaw/workspace"}}}), encoding="utf-8")

    report = mod.Migrator(source_root=source, target_root=target, execute=True, workspace_target=None,
                          overwrite=False, migrate_secrets=False, output_dir=target / "report",
                          selected_options={"messaging-settings"}).migrate()

    assert "terminal" not in mod.load_yaml_file(target / "config.yaml")
    assert not (target / ".env").exists() or "MESSAGING_CWD" not in (target / ".env").read_text(encoding="utf-8")
    assert [i["status"] for i in report["items"] if i["kind"] == "working-directory"] == ["skipped"]


def test_apply_reports_every_item_the_preview_listed(tmp_path: Path):
    """The skills category DESCRIPTION.md is written on apply, so it is reported there too."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    (source / "workspace" / "skills" / "deploy").mkdir(parents=True)
    (source / "workspace" / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Deploy.\n---\nRun it.\n", encoding="utf-8")
    target.mkdir()

    def run(execute):
        report = mod.Migrator(source_root=source, target_root=target, execute=execute, workspace_target=None,
                              overwrite=False, migrate_secrets=False, output_dir=target / "report",
                              selected_options={"skills"}).migrate()
        return sorted(i["kind"] for i in report["items"] if i["status"] == "migrated")

    preview = run(False)
    assert "skill-category" in preview
    assert run(True) == preview
    assert (target / "skills" / "openclaw-imports" / "DESCRIPTION.md").is_file()








def test_source_candidate_finds_files_in_custom_workspace(tmp_path: Path):
    """When agents.defaults.workspace points outside ~/.openclaw, files should
    be discovered there as a fallback."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    custom_ws = tmp_path / "my-custom-workspace"

    target.mkdir()
    source.mkdir()
    custom_ws.mkdir()

    # No workspace/ directory inside .openclaw — files live in custom workspace
    (custom_ws / "MEMORY.md").write_text("# Memory\n\n- custom workspace entry\n", encoding="utf-8")
    (custom_ws / "SOUL.md").write_text("# Soul\n\nI am me.\n", encoding="utf-8")
    (custom_ws / "skills" / "my-skill").mkdir(parents=True)
    (custom_ws / "skills" / "my-skill" / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: test\n---\n\nbody\n",
        encoding="utf-8",
    )
    (custom_ws / "memory").mkdir()
    (custom_ws / "memory" / "2026-01-01.md").write_text("- daily note\n", encoding="utf-8")

    (source / "openclaw.json").write_text(
        json.dumps({"agents": {"defaults": {"workspace": str(custom_ws)}}}),
        encoding="utf-8",
    )

    migrator = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=True,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=False,
        output_dir=target / "migration-report",
        selected_options={"soul", "memory", "skills", "daily-memory"},
    )
    report = migrator.migrate()

    # SOUL.md should have been found and migrated
    assert (target / "SOUL.md").exists()

    # MEMORY.md should have been found and migrated
    assert (target / "memories" / "MEMORY.md").exists()
    mem_content = (target / "memories" / "MEMORY.md").read_text(encoding="utf-8")
    assert "custom workspace entry" in mem_content

    # Skills should have been found and migrated
    imported_skill = target / "skills" / mod.SKILL_CATEGORY_DIRNAME / "my-skill" / "SKILL.md"
    assert imported_skill.exists()

    migrated_kinds = {item["kind"] for item in report["items"] if item["status"] == "migrated"}
    assert "soul" in migrated_kinds
    assert "memory" in migrated_kinds
    assert "skill" in migrated_kinds












def test_slack_settings_migrated(tmp_path: Path):
    """Slack bot/app tokens and allowlist migrate to .env."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()
    source.mkdir()

    (source / "openclaw.json").write_text(
        json.dumps({
            "channels": {
                "slack": {
                    "botToken": "xoxb-slack-bot",
                    "appToken": "xapp-slack-app",
                    "allowFrom": ["U111", "U222"],
                }
            }
        }),
        encoding="utf-8",
    )

    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=False, output_dir=None,
        selected_options={"slack-settings"},
    )
    migrator.migrate()
    env_text = (target / ".env").read_text(encoding="utf-8")
    assert "SLACK_BOT_TOKEN=xoxb-slack-bot" in env_text
    assert "SLACK_APP_TOKEN=xapp-slack-app" in env_text
    assert "SLACK_ALLOWED_USERS=U111,U222" in env_text




def test_model_config_migrated(tmp_path: Path):
    """Default model setting migrates to config.yaml."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()
    source.mkdir()

    (source / "openclaw.json").write_text(
        json.dumps({
            "agents": {"defaults": {"model": "anthropic/claude-sonnet-4"}}
        }),
        encoding="utf-8",
    )
    # config.yaml must exist for YAML merge to work
    (target / "config.yaml").write_text("model: openrouter/auto\n", encoding="utf-8")

    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=True, migrate_secrets=False, output_dir=None,
        selected_options={"model-config"},
    )
    migrator.migrate()
    config_text = (target / "config.yaml").read_text(encoding="utf-8")
    assert "anthropic/claude-sonnet-4" in config_text






def test_shared_skills_migrated(tmp_path: Path):
    """Shared skills from ~/.openclaw/skills/ are migrated."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()

    # Create a shared skill (not in workspace/skills/)
    (source / "skills" / "my-shared-skill").mkdir(parents=True)
    (source / "skills" / "my-shared-skill" / "SKILL.md").write_text(
        "---\nname: my-shared-skill\ndescription: shared\n---\n\nbody\n",
        encoding="utf-8",
    )

    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=False, output_dir=None,
        selected_options={"shared-skills"},
    )
    migrator.migrate()
    imported = target / "skills" / mod.SKILL_CATEGORY_DIRNAME / "my-shared-skill" / "SKILL.md"
    assert imported.exists()


def test_daily_memory_merged(tmp_path: Path):
    """Daily memory notes from workspace/memory/*.md are merged into MEMORY.md."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()

    mem_dir = source / "workspace" / "memory"
    mem_dir.mkdir(parents=True)
    (mem_dir / "2026-03-01.md").write_text(
        "# March 1 Notes\n\n- User prefers dark mode\n- Timezone: PST\n",
        encoding="utf-8",
    )
    (mem_dir / "2026-03-02.md").write_text(
        "# March 2 Notes\n\n- Working on migration project\n",
        encoding="utf-8",
    )

    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=False, output_dir=None,
        selected_options={"daily-memory"},
    )
    migrator.migrate()
    mem_path = target / "memories" / "MEMORY.md"
    assert mem_path.exists()
    content = mem_path.read_text(encoding="utf-8")
    assert "dark mode" in content
    assert "migration project" in content


def test_provider_keys_require_migrate_secrets_flag(tmp_path: Path):
    """Provider keys migration is double-gated: needs option + --migrate-secrets."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    target.mkdir()
    source.mkdir()

    (source / "openclaw.json").write_text(
        json.dumps({
            "models": {
                "providers": {
                    "openrouter": {
                        "apiKey": "sk-or-test-key",
                        "baseUrl": "https://openrouter.ai/api/v1",
                    }
                }
            }
        }),
        encoding="utf-8",
    )

    # Without --migrate-secrets: should skip
    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=False, output_dir=None,
        selected_options={"provider-keys"},
    )
    migrator.migrate()
    env_path = target / ".env"
    if env_path.exists():
        assert "sk-or-test-key" not in env_path.read_text(encoding="utf-8")

    # With --migrate-secrets: should import
    migrator2 = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=True, output_dir=None,
        selected_options={"provider-keys"},
    )
    migrator2.migrate()
    env_text = (target / ".env").read_text(encoding="utf-8")
    assert "OPENROUTER_API_KEY=sk-or-test-key" in env_text






@pytest.mark.parametrize(("host", "provider", "key_slot"), [
    ("api.minimax.io", "minimax", "MINIMAX_API_KEY"),
    ("api.minimax.cn", "minimax-cn", "MINIMAX_CN_API_KEY"),
    ("api.minimaxi.com", "minimax-cn", "MINIMAX_CN_API_KEY"),
])
@pytest.mark.parametrize(("path", "api", "mode"), [
    ("/v1", "openai-completions", "chat_completions"),
    ("/anthropic", "anthropic-messages", "anthropic_messages"),
])
def test_minimax_m4_routes_model_and_key_together(tmp_path, host, provider, key_slot, path, api, mode):
    mod = load_module()
    source, target = tmp_path / "openclaw", tmp_path / "hermes-target"
    source.mkdir()
    url = f"https://{host}{path}"
    config = {
        "models": {"providers": {"my-models": {"baseUrl": url, "api": api,
                                               "apiKey": {"source": "env", "id": "SOURCE_MODEL_KEY"}}}},
        "agents": {"defaults": {"model": {"primary": "Selected model"},
                                "models": {"my-models/MiniMax-M4": {"alias": "Selected model"}}}},
    }
    (source / "openclaw.json").write_text(json.dumps(config))
    (source / ".env").write_text("SOURCE_MODEL_KEY=fixture-only\n")
    options = {"provider-keys", "model-config", "full-providers"}
    def migrate(execute, secrets):
        return mod.Migrator(source_root=source, target_root=target, workspace_target=None,
                            execute=execute, overwrite=False, migrate_secrets=secrets,
                            output_dir=None, selected_options=options).migrate()

    migrate(False, True)
    assert not (target / ".env").exists()
    migrate(True, False)
    assert not (target / ".env").exists()
    report = migrate(True, True)
    assert "fixture-only" not in json.dumps(report)
    assert mod.parse_env_file(target / ".env") == {key_slot: "fixture-only"}
    data = mod.load_yaml_file(target / "config.yaml")
    assert data["model"] == {"default": "MiniMax-M4", "provider": provider, "base_url": url, "api_mode": mode}
    assert not data.get("custom_providers")


@pytest.mark.parametrize("dotenv", [True, False])
def test_minimax_region_env_and_auth_profile(tmp_path, dotenv):
    mod = load_module()
    source, target = tmp_path / "openclaw", tmp_path / "hermes-target"
    auth = source / "agents/main/agent"
    auth.mkdir(parents=True)
    config = {} if dotenv else {"env": {"vars": {"MINIMAX_CN_API_KEY": "china"}}}
    (source / "openclaw.json").write_text(json.dumps(config))
    if dotenv:
        (source / ".env").write_text("MINIMAX_CN_API_KEY=china\n")
    (auth / "auth-profiles.json").write_text(json.dumps({"profiles": {
        "personal:default": {"type": "api_key", "provider": "minimax", "key": "global"}
    }}))
    mod.Migrator(source_root=source, target_root=target, workspace_target=None, execute=True,
                 overwrite=False, migrate_secrets=True, output_dir=None,
                 selected_options={"provider-keys"}).migrate()
    assert mod.parse_env_file(target / ".env") == {"MINIMAX_CN_API_KEY": "china", "MINIMAX_API_KEY": "global"}


@pytest.mark.parametrize(("name", "other_key"), [("openai", "OPENAI_API_KEY"), ("minimax", "MINIMAX_API_KEY")])
def test_implicit_minimax_key_prefers_the_regional_slot(tmp_path, name, other_key):
    mod = load_module()
    source, target = tmp_path / "openclaw", tmp_path / "hermes-target"
    source.mkdir()
    (source / "openclaw.json").write_text(json.dumps({"models": {"providers": {
        name: {"baseUrl": "https://api.minimaxi.com/v1"}}}}))
    (source / ".env").write_text(f"{other_key}=fixture-other\nMINIMAX_CN_API_KEY=fixture-cn\n")
    mod.Migrator(source_root=source, target_root=target, workspace_target=None, execute=True,
                 overwrite=False, migrate_secrets=True, output_dir=None,
                 selected_options={"provider-keys"}).migrate()
    assert mod.parse_env_file(target / ".env") == {"MINIMAX_CN_API_KEY": "fixture-cn"}


@pytest.mark.parametrize(("name", "url", "custom"), [
    ("minimax", "https://relay.example/anthropic", False),
    ("minimax-cn", "https://api.minimaxi.com.relay.example/anthropic", False),
    ("relay", "https://relay.example/anthropic", True),
])
def test_custom_relay_key_does_not_fill_hosted_provider_slots(tmp_path, name, url, custom):
    mod = load_module()
    source, target = tmp_path / "openclaw", tmp_path / "hermes-target"
    source.mkdir()
    (source / "openclaw.json").write_text(json.dumps({"models": {"providers": {
        name: {"baseUrl": url, "api": "anthropic-messages",
                    "apiKey": "${MINIMAX_API_KEY}"}
    }}}))
    (source / ".env").write_text("MINIMAX_API_KEY=relay-fixture\n")
    mod.Migrator(source_root=source, target_root=target, workspace_target=None, execute=True,
                 overwrite=False, migrate_secrets=True, output_dir=None,
                 selected_options={"provider-keys", "full-providers"}).migrate()
    env = mod.parse_env_file(target / ".env")
    assert "MINIMAX_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "MINIMAX_CN_API_KEY" not in env
    if custom:
        entry, = mod.load_yaml_file(target / "config.yaml")["custom_providers"]
        assert entry["base_url"] == url
        assert env == {entry["key_env"]: "relay-fixture"}
    else:
        assert not env


def test_full_providers_can_import_a_minimax_secret_ref_independently(tmp_path):
    mod = load_module()
    source, target = tmp_path / "openclaw", tmp_path / "hermes-target"
    source.mkdir()
    (source / "openclaw.json").write_text(json.dumps({
        "env": {"vars": {"REGIONAL_KEY": "fixture-only"}},
        "models": {"providers": {"minimax": {"baseUrl": "https://api.minimaxi.com/v1",
                                             "api_key": "${REGIONAL_KEY}"}}}
    }))
    mod.Migrator(source_root=source, target_root=target, workspace_target=None, execute=True,
                 overwrite=False, migrate_secrets=True, output_dir=None,
                 selected_options={"full-providers"}).migrate()
    assert mod.parse_env_file(target / ".env") == {"MINIMAX_CN_API_KEY": "fixture-only"}


def test_skill_installs_cleanly_under_skills_guard():
    from tools.skills_guard import scan_skill

    result = scan_skill(SCRIPT_PATH.parents[1], source="official/migration/openclaw-migration")

    # The migration script's references to agent config files are legitimate:
    # it mentions AGENTS.md to migrate workspace instructions and points the
    # user at ~/.hermes/config.yaml in its post-migration summary — it never
    # writes to either. Under skills-guard-v2 (#92021) these score as
    # informational _ref findings (the old critical agent_config_mod /
    # hermes_config_mod findings no longer fire for bare mentions), so the
    # verdict is "safe" with no modification-intent findings at all.
    assert result.verdict == "safe", f"Unexpected verdict: {result.verdict}"
    KNOWN_FALSE_POSITIVES = {"agent_config_ref", "hermes_config_ref"}
    for f in result.findings:
        assert f.pattern_id in KNOWN_FALSE_POSITIVES, f"Unexpected finding: {f}"


# ── rebrand_text tests ────────────────────────────────────────


def test_rebrand_text_replaces_openclaw_variants():
    mod = load_module()
    # Mixed-case / capitalized matches → capital-H ``Hermes``.
    assert mod.rebrand_text("OpenClaw prefers Python 3.11") == "Hermes prefers Python 3.11"
    assert mod.rebrand_text("I told Open Claw to use dark mode") == "I told Hermes to use dark mode"
    assert mod.rebrand_text("Open-Claw config is great") == "Hermes config is great"
    assert mod.rebrand_text("OPENCLAW uses tools well") == "Hermes uses tools well"
    # All-lowercase matches → lowercase ``hermes``; this preserves the
    # real filesystem path ``~/.hermes`` (Hermes home) when rebranding
    # memory entries that reference ``~/.openclaw`` or ``openclaw`` prose.
    assert mod.rebrand_text("openclaw should always respond concisely") == "hermes should always respond concisely"














# ── non-UTF-8 tolerance (issue #8901) ───────────────────────────────────────


def _write_invalid_utf8_json(path: Path, prefix: bytes, valid_value: bytes, suffix: bytes) -> None:
    """Write a JSON-shaped file containing one invalid UTF-8 byte (0xB3) inside
    a string value, alongside a separate, validly-encoded value. Used to check
    that a single bad byte does not prevent the rest of the file's data from
    being read (relies on read_text(..., errors="replace"))."""
    path.write_bytes(prefix + b"\xb3" + valid_value + suffix)


def test_command_allowlist_handles_invalid_utf8_bytes(tmp_path: Path):
    """exec-approvals.json with a non-UTF-8 byte should not abort migration;
    valid patterns elsewhere in the same file must still be imported."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    source.mkdir()
    target.mkdir()

    _write_invalid_utf8_json(
        source / "exec-approvals.json",
        prefix=b'{"agents": {"*": {"allowlist": [{"pattern": "/bad',
        valid_value=b'"}, {"pattern": "/usr/bin/*"}]}}}',
        suffix=b"",
    )
    (target / "config.yaml").write_text("command_allowlist: []\n", encoding="utf-8")

    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=False, output_dir=None,
        selected_options={"command-allowlist"},
    )
    report = migrator.migrate()

    items = [i for i in report["items"] if i["kind"] == "command-allowlist"]
    assert items and items[0]["status"] == "migrated"
    config_text = (target / "config.yaml").read_text(encoding="utf-8")
    assert "/usr/bin/*" in config_text


def test_messaging_settings_handles_invalid_utf8_in_telegram_allowlist(tmp_path: Path):
    """Telegram allowFrom file with a non-UTF-8 byte should not abort migration;
    valid user IDs elsewhere in the same file must still be imported."""
    mod = load_module()
    source = tmp_path / ".openclaw"
    target = tmp_path / "hermes-target"  # conftest already owns tmp_path/.hermes (HERMES_HOME)
    source.mkdir()
    target.mkdir()

    creds_dir = source / "credentials"
    creds_dir.mkdir()
    _write_invalid_utf8_json(
        creds_dir / "telegram-default-allowFrom.json",
        prefix=b'{"allowFrom": ["bad',
        valid_value=b'", "123456789"]}',
        suffix=b"",
    )

    migrator = mod.Migrator(
        source_root=source, target_root=target, execute=True,
        workspace_target=None, overwrite=False, migrate_secrets=False, output_dir=None,
        selected_options={"messaging-settings"},
    )
    report = migrator.migrate()

    items = [i for i in report["items"] if i["kind"] == "messaging-settings"]
    assert items and items[0]["status"] == "migrated"
    env_text = (target / ".env").read_text(encoding="utf-8")
    assert "123456789" in env_text


@pytest.mark.parametrize(("dotenv", "json_env"), [
    ("OPENAI_API_KEY=\n", {"OPENAI_API_KEY": "fixture-only"}),
    ("", {"OPENAI_API_KEY": "", "vars": {"OPENAI_API_KEY": "fixture-only"}}),
])
def test_blank_env_entry_does_not_hide_a_lower_precedence_key(tmp_path, dotenv, json_env):
    mod = load_module()
    source, target = tmp_path / "openclaw", tmp_path / "hermes-target"
    source.mkdir()
    (source / "openclaw.json").write_text(json.dumps({"env": json_env}), encoding="utf-8")
    (source / ".env").write_text(dotenv, encoding="utf-8")
    mod.Migrator(source_root=source, target_root=target, workspace_target=None, execute=True,
                 overwrite=False, migrate_secrets=True, output_dir=None,
                 selected_options={"provider-keys"}).migrate()
    assert mod.parse_env_file(target / ".env") == {"OPENAI_API_KEY": "fixture-only"}


# ── unreadable / malformed openclaw.json & .env handling (#1516) ────────────


def _patch_read_text_permission_error(monkeypatch, blocked_path: Path) -> None:
    """Make ``Path.read_text`` raise ``PermissionError`` only for *blocked_path*.

    Works reliably across Linux (including root containers), macOS, and Windows.
    """
    orig_read_text = Path.read_text
    resolved_blocked = blocked_path.resolve()

    def _guarded_read_text(self: Path, *args, **kwargs):
        if self.resolve() == resolved_blocked:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _guarded_read_text)


@pytest.mark.parametrize("filename", ["openclaw.json", "clawdbot.json", "moltbot.json"])
@pytest.mark.parametrize("execute", [False, True])
def test_unreadable_openclaw_config_records_single_error_and_nonzero_exit(
    tmp_path: Path, monkeypatch, filename: str, execute: bool
):
    """An existing but unreadable OpenClaw config must record one error and exit non-zero."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    config_path = source / filename
    config_path.write_text('{"agents": {"defaults": {"model": "openai/gpt-4o"}}}', encoding="utf-8")

    _patch_read_text_permission_error(monkeypatch, config_path)

    migrator = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=execute,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=False,
        output_dir=None,
    )
    # Call load_openclaw_config() again directly to verify error deduplication.
    assert migrator.load_openclaw_config() == {}
    report = migrator.migrate()

    config_errors = [
        i for i in report["items"]
        if i["kind"] == "openclaw-config" and i["status"] == mod.STATUS_ERROR
    ]
    assert len(config_errors) == 1
    assert config_errors[0]["source"] == str(config_path)
    assert "Permission denied" in config_errors[0]["reason"]
    assert str(config_path) in config_errors[0]["reason"]
    assert report["summary"]["error"] == 1

    # CLI main() must exit non-zero in both human-readable and --json modes.
    for extra_flags in ([], ["--json"]):
        argv = [str(SCRIPT_PATH), "--source", str(source), "--target", str(target), *extra_flags]
        if execute:
            argv.append("--execute")
        monkeypatch.setattr(sys, "argv", argv)
        assert mod.main() == 1


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX chmod(0o000) is not enforced on Windows or as root",
)
def test_unreadable_openclaw_config_real_chmod_cli_exits_nonzero(tmp_path: Path):
    """End-to-end subprocess check with a real chmod 0o000 openclaw.json on POSIX."""
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    config_path = source / "openclaw.json"
    config_path.write_text('{"agents": {"defaults": {"model": "openai/gpt-4o"}}}', encoding="utf-8")
    config_path.chmod(0o000)
    try:
        try:
            config_path.read_text(encoding="utf-8")
        except PermissionError:
            pass
        else:
            pytest.skip("Filesystem/environment does not enforce chmod(0o000)")

        for extra_flags in ([], ["--execute"], ["--json"]):
            result = subprocess.run(
                [sys.executable, str(SCRIPT_PATH), "--source", str(source), "--target", str(target), *extra_flags],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert result.returncode == 1, f"Expected exit 1 for flags={extra_flags}, got {result.returncode}: {result.stdout}\n{result.stderr}"
            if "--json" in extra_flags:
                payload = json.loads(result.stdout)
                assert payload["summary"]["error"] == 1
                assert any(
                    i["kind"] == "openclaw-config" and i["status"] == "error"
                    for i in payload["items"]
                )
            else:
                assert "openclaw-config" in result.stdout
    finally:
        config_path.chmod(0o644)


@pytest.mark.parametrize(("raw_content", "expected_fragment"), [
    pytest.param("{not valid json", "Invalid JSON", id="syntax-error"),
    pytest.param("", "Invalid JSON", id="empty-file"),
    pytest.param("[1, 2, 3]", "expected a JSON object", id="top-level-list"),
    pytest.param("null", "expected a JSON object", id="top-level-null"),
])
def test_invalid_openclaw_config_json_records_error_and_exits_nonzero(
    tmp_path: Path, raw_content: str, expected_fragment: str
):
    """Malformed JSON or non-object top-level JSON in openclaw.json must error and exit non-zero."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    config_path = source / "openclaw.json"
    config_path.write_text(raw_content, encoding="utf-8")

    report = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=False,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=False,
        output_dir=None,
    ).migrate()

    config_errors = [
        i for i in report["items"]
        if i["kind"] == "openclaw-config" and i["status"] == mod.STATUS_ERROR
    ]
    assert len(config_errors) == 1
    assert config_errors[0]["source"] == str(config_path)
    assert expected_fragment in config_errors[0]["reason"]
    assert report["summary"]["error"] == 1

    for extra_flags in ([], ["--json"]):
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--source", str(source), "--target", str(target), *extra_flags],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 1


def test_absent_openclaw_config_does_not_record_error_and_exits_zero(tmp_path: Path):
    """When no openclaw.json/clawdbot.json/moltbot.json exists, migration succeeds without error."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()

    report = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=False,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=False,
        output_dir=None,
    ).migrate()

    assert report["summary"]["error"] == 0
    assert not any(i["kind"] == "openclaw-config" for i in report["items"])

    result = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--source", str(source), "--target", str(target)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0


def test_unreadable_source_env_records_single_error_and_nonzero_exit(tmp_path: Path, monkeypatch):
    """An existing but unreadable source .env must record one error and exit non-zero."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    (source / "openclaw.json").write_text(
        json.dumps({"models": {"providers": {"openrouter": {"baseUrl": "https://openrouter.ai/api/v1"}}}}),
        encoding="utf-8",
    )
    source_env = source / ".env"
    source_env.write_text("OPENROUTER_API_KEY=fixture-only\n", encoding="utf-8")

    _patch_read_text_permission_error(monkeypatch, source_env)

    report = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=False,
        workspace_target=None,
        overwrite=False,
        migrate_secrets=True,
        output_dir=None,
        selected_options={"provider-keys", "full-providers"},
    ).migrate()

    env_errors = [
        i for i in report["items"]
        if i["kind"] == "openclaw-env" and i["status"] == mod.STATUS_ERROR
    ]
    assert len(env_errors) == 1
    assert env_errors[0]["source"] == str(source_env)
    assert "Permission denied" in env_errors[0]["reason"]
    assert report["summary"]["error"] == 1

    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT_PATH), "--source", str(source), "--target", str(target), "--migrate-secrets"],
    )
    assert mod.main() == 1


def test_unreadable_target_env_is_refused_not_overwritten_via_merge(tmp_path: Path, monkeypatch):
    """An unreadable destination .env must never be treated as {} and overwritten."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    (source / "openclaw.json").write_text(
        json.dumps({"channels": {"slack": {"botToken": "xoxb-fixture", "allowFrom": ["U1"]}}}),
        encoding="utf-8",
    )
    target_env = target / ".env"
    original_bytes = b"EXISTING_KEY=keep-me\n"
    target_env.write_bytes(original_bytes)

    _patch_read_text_permission_error(monkeypatch, target_env)

    report = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=True,
        workspace_target=None,
        overwrite=True,
        migrate_secrets=False,
        output_dir=None,
        selected_options={"slack-settings"},
    ).migrate()

    assert target_env.read_bytes() == original_bytes
    slack_errors = [
        i for i in report["items"]
        if i["kind"] == "slack-settings" and i["status"] == mod.STATUS_ERROR
    ]
    assert len(slack_errors) == 1
    assert slack_errors[0]["destination"] == str(target_env)
    assert "Refusing to overwrite" in slack_errors[0]["reason"]
    assert report["summary"]["error"] == 1


def test_unreadable_target_env_is_refused_not_overwritten_via_set_env_var(tmp_path: Path, monkeypatch):
    """``_set_env_var`` must also refuse to overwrite an unreadable destination .env."""
    mod = load_module()
    source, target = tmp_path / ".openclaw", tmp_path / "hermes-target"
    source.mkdir()
    target.mkdir()
    (source / "openclaw.json").write_text(
        json.dumps({"gateway": {"auth": {"token": "gw-fixture-token"}}}),
        encoding="utf-8",
    )
    target_env = target / ".env"
    original_bytes = b"EXISTING_KEY=keep-me\n"
    target_env.write_bytes(original_bytes)

    _patch_read_text_permission_error(monkeypatch, target_env)

    report = mod.Migrator(
        source_root=source,
        target_root=target,
        execute=True,
        workspace_target=None,
        overwrite=True,
        migrate_secrets=True,
        output_dir=None,
        selected_options={"gateway-config"},
    ).migrate()

    assert target_env.read_bytes() == original_bytes
    env_var_errors = [
        i for i in report["items"]
        if i["kind"] == "env-var" and i["status"] == mod.STATUS_ERROR
    ]
    assert len(env_var_errors) == 1
    assert env_var_errors[0]["destination"] == str(target_env)
    assert "Refusing to overwrite" in env_var_errors[0]["reason"]
    assert report["summary"]["error"] == 1
