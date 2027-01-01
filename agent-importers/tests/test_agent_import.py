"""Tests for the agent-importers plugin — ``hermes import-agent``.

Covers: source detection, Claude Code, Codex and Cursor parsing, mapping into the
real Hermes stores (memories/MEMORY.md, config.yaml command_allowlist /
approvals.deny / mcp_servers, skills/), dry-run write-nothing guarantees,
malformed-input skip reports, and the never-import-secrets rule.

Path.home() and HERMES_HOME are redirected to tmp_path (profile_env) so
nothing touches the real home.
"""

import json
import os
import shutil
from pathlib import Path

import pytest
import hermes_yaml as yaml

from agent_importers_plugin.importer import (
    ENTRY_DELIMITER,
    AgentImporter,
    claude_rule_to_command_pattern,
    detect_agents,
    extract_markdown_entries,
    is_secret_key,
    sanitize_mcp_env,
)


# ---------------------------------------------------------------------------
# Shared fixture: redirect Path.home() and HERMES_HOME (profile_env pattern)
# ---------------------------------------------------------------------------

@pytest.fixture()
def profile_env(tmp_path, monkeypatch):
    """Isolated environment: Path.home() -> tmp_path, HERMES_HOME -> tmp/.hermes."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_home = tmp_path / ".hermes"
    default_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    return tmp_path


@pytest.fixture()
def hermes_home(profile_env):
    return profile_env / ".hermes"


# ---------------------------------------------------------------------------
# Fake source trees
# ---------------------------------------------------------------------------

CLAUDE_MD = """# Global instructions

## Style
- Always use type hints
- Prefer pathlib over os.path

Run the linter before committing.
"""

SKIPPED_HEADING_SIBLINGS = """# Repository
### Staging
- Deploy to staging
### Production
- Deploy to production
"""

AGENTS_MD = """# Codex rules

- Never force-push to main
- Keep commits atomic
"""


@pytest.fixture()
def claude_tree(profile_env):
    """Build a fake ~/.claude tree (plus sibling ~/.claude.json)."""
    root = profile_env / ".claude"
    root.mkdir()
    (root / "CLAUDE.md").write_text(CLAUDE_MD, encoding="utf-8")
    (root / "settings.json").write_text(json.dumps({
        "permissions": {
            "allow": [
                "Bash(npm run build)",
                "Bash(npm run test:*)",
                "Bash(git diff *)",
                "Read(~/.zshrc)",     # non-Bash → unmapped
            ],
            "deny": [
                "Bash(rm -rf *)",
                "WebFetch",           # non-Bash → dropped
            ],
        },
        "mcpServers": {
            "settings-server": {"command": "uvx", "args": ["settings-mcp"]},
        },
    }), encoding="utf-8")
    # mcpServers in the sibling ~/.claude.json (Claude's primary MCP store)
    (profile_env / ".claude.json").write_text(json.dumps({
        "mcpServers": {
            "github": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-github"],
                "env": {
                    "GITHUB_TOKEN": "ghp_" + "SECRET123",
                    "GITHUB_HOST": "github.example.com",
                },
            },
            "remote": {
                "url": "https://mcp.example.com/sse",
                "headers": {
                    "Authorization": "Bearer abc123",
                    "X-Region": "us-east",
                },
            },
        },
    }), encoding="utf-8")
    # A credentials file that must never be read/imported
    (root / ".credentials.json").write_text(
        json.dumps({"api_key": "sk-ant-SUPERSECRET"}), encoding="utf-8")
    # Skills
    skill = root / "skills" / "deploy-helper"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: deploy-helper\n---\n\nDeploy things.\n", encoding="utf-8")
    (root / "skills" / "not-a-skill").mkdir()  # no SKILL.md → ignored
    # Slash commands (reported as skipped)
    commands = root / "commands"
    commands.mkdir()
    (commands / "review.md").write_text("Review this PR", encoding="utf-8")
    return root


@pytest.fixture()
def codex_tree(profile_env):
    """Build a fake ~/.codex tree."""
    root = profile_env / ".codex"
    root.mkdir()
    (root / "AGENTS.md").write_text(AGENTS_MD, encoding="utf-8")
    (root / "config.toml").write_text(
        'model = "gpt-5"\n'
        'approval_policy = "on-request"\n'
        "\n"
        "[mcp_servers.docs]\n"
        'command = "uvx"\n'
        'args = ["docs-mcp"]\n'
        "\n"
        "[mcp_servers.docs.env]\n"
        'DOCS_API_KEY = "secret-value"\n'
        'DOCS_REGION = "eu"\n',
        encoding="utf-8",
    )
    (root / "auth.json").write_text(
        json.dumps({"OPENAI_API_KEY": "sk-SECRET"}), encoding="utf-8")
    memories = root / "memories"
    memories.mkdir()
    (memories / "2026-01-01.md").write_text(
        "- User prefers tabs over spaces\n- Project uses PostgreSQL\n",
        encoding="utf-8",
    )
    skill = root / "skills" / "db-migrate"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: db-migrate\n---\n\nMigrate databases.\n", encoding="utf-8")
    return root


CURSOR_AGENTS_MD = """# Cursor global instructions

- Always run tests before committing
"""

CURSOR_RULE_MDC = """---
description: Python style rules
globs: "**/*.py"
alwaysApply: false
---

- Use dataclasses for plain data containers
- Never use mutable default arguments
"""


@pytest.fixture()
def cursor_tree(profile_env):
    """Build a fake ~/.cursor tree."""
    root = profile_env / ".cursor"
    root.mkdir()
    (root / "AGENTS.md").write_text(CURSOR_AGENTS_MD, encoding="utf-8")
    rules = root / "rules"
    rules.mkdir()
    (rules / "python.mdc").write_text(CURSOR_RULE_MDC, encoding="utf-8")
    (rules / "general.md").write_text("- Prefer small focused commits\n", encoding="utf-8")
    (root / "mcp.json").write_text(json.dumps({
        "mcpServers": {
            "linear": {"command": "npx", "args": ["-y", "linear-mcp"],
                       "env": {"LINEAR_API_KEY": "lin_SECRET", "LINEAR_TEAM": "hermes"}},
            "remote-docs": {"url": "https://mcp.example.com/http",
                            "headers": {"Authorization": "Bearer xyz", "X-Env": "prod"}},
        },
    }), encoding="utf-8")
    # CLI credential file — must never be read
    (root / "cli-config.json").write_text(json.dumps({"apiKey": "cur_SUPERSECRET"}), encoding="utf-8")
    flat = root / "skills" / "tdd"
    flat.mkdir(parents=True)
    (flat / "SKILL.md").write_text("---\nname: tdd\n---\n\nRed, green, refactor.\n", encoding="utf-8")
    # Nested (categorized) skill — identity is the folder holding SKILL.md
    nested = root / "skills" / "shipping" / "land-it"
    (nested / "references").mkdir(parents=True)
    (nested / "SKILL.md").write_text("---\nname: land-it\n---\n\nLand the PR.\n", encoding="utf-8")
    # A SKILL.md inside a skill's own folder belongs to that skill, not a new one
    (nested / "references" / "SKILL.md").write_text("template\n", encoding="utf-8")
    return root


def snapshot_tree(root: Path) -> dict:
    """Map of relative-path -> bytes for every file under root."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def run_import(agent, source, hermes_home, execute, overwrite=False):
    return AgentImporter(
        agent=agent,
        source_root=source,
        target_root=hermes_home,
        execute=execute,
        overwrite=overwrite,
    ).run()


# ---------------------------------------------------------------------------
# Detection & helpers
# ---------------------------------------------------------------------------

class TestDetection:
    def test_detects_claude_and_codex(self, claude_tree, codex_tree):
        assert detect_agents() == ["claude-code", "codex"]

    def test_detects_cursor(self, cursor_tree):
        assert detect_agents() == ["cursor"]


    def test_unsupported_agent_raises(self, hermes_home, tmp_path):
        with pytest.raises(ValueError):
            AgentImporter("windsurf", tmp_path, hermes_home)


class TestRuleMapping:
    def test_bash_rule_plain(self):
        assert claude_rule_to_command_pattern("Bash(npm run build)") == "npm run build"


    def test_non_bash_rule_is_none(self):
        assert claude_rule_to_command_pattern("Read(~/.zshrc)") is None
        assert claude_rule_to_command_pattern("WebFetch") is None


class TestSecretDetection:
    @pytest.mark.parametrize("key", [
        "GITHUB_TOKEN", "OPENAI_API_KEY", "MY_SECRET", "DB_PASSWORD",
        "AWS_ACCESS_KEY", "AUTH_HEADER", "APIKEY",
    ])
    def test_secret_keys(self, key):
        assert is_secret_key(key)

    @pytest.mark.parametrize("key", ["GITHUB_HOST", "REGION", "DEBUG", "PORT"])
    def test_non_secret_keys(self, key):
        assert not is_secret_key(key)

    def test_sanitize_env_splits(self):
        kept, stripped = sanitize_mcp_env(
            {"API_TOKEN": "x", "HOST": "h", "MY_KEY": "k"})
        assert kept == {"HOST": "h"}
        assert sorted(stripped) == ["API_TOKEN", "MY_KEY"]


class TestMarkdownEntries:
    def test_extracts_bullets_and_paragraphs(self):
        entries = extract_markdown_entries(CLAUDE_MD)
        assert any("type hints" in e for e in entries)
        assert any("linter" in e for e in entries)

    @pytest.mark.parametrize(("markdown", "expected"), [
        pytest.param(
            SKIPPED_HEADING_SIBLINGS,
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
    def test_heading_context_uses_markdown_levels(self, markdown, expected):
        assert extract_markdown_entries(markdown) == expected


# ---------------------------------------------------------------------------
# Dry run writes NOTHING
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_claude_dry_run_writes_nothing(self, claude_tree, hermes_home):
        before = snapshot_tree(hermes_home)
        report = run_import("claude-code", claude_tree, hermes_home, execute=False)
        assert snapshot_tree(hermes_home) == before
        assert report["dry_run"] is True
        assert report["summary"]["imported"] > 0


    def test_dry_run_and_real_run_plan_same_items(self, claude_tree, hermes_home):
        preview = run_import("claude-code", claude_tree, hermes_home, execute=False)
        applied = run_import("claude-code", claude_tree, hermes_home, execute=True)
        pk = [(i["kind"], i["status"]) for i in preview["items"]]
        ak = [(i["kind"], i["status"]) for i in applied["items"]]
        assert pk == ak

    @pytest.mark.parametrize(
        ("agent", "subdir", "filename", "secondary_kind"),
        [
            ("codex", "memories", "note.md", "memories"),
            ("cursor", "rules", "note.mdc", "rules"),
        ],
    )
    @pytest.mark.parametrize("duplicate", [False, True], ids=["budget", "duplicate"])
    def test_preview_accumulates_memory_entries(
            self, agent, subdir, filename, secondary_kind, duplicate, tmp_path, hermes_home):
        source = tmp_path / "source"
        (source / subdir).mkdir(parents=True)
        first = "Blue notebook is on the desk"
        second = first if duplicate else "Red notebook is by the door"
        (source / "AGENTS.md").write_text(first + "\n", encoding="utf-8")
        (source / subdir / filename).write_text(second + "\n", encoding="utf-8")
        limit = 2200 if duplicate else 45  # Room for either note on its own, but not both.
        (hermes_home / "config.yaml").write_text(
            f"memory:\n  memory_char_limit: {limit}\n", encoding="utf-8")

        before_preview = snapshot_tree(hermes_home)
        preview = run_import(agent, source, hermes_home, execute=False)
        assert snapshot_tree(hermes_home) == before_preview
        applied = run_import(agent, source, hermes_home, execute=True)

        def dispositions(report):
            return [
                (item["kind"], item["status"], item.get("added_entries"),
                 item.get("duplicate_entries"), item.get("overflowed_entries"))
                for item in report["items"]
                if item["kind"] in {"agents-md", secondary_kind}
            ]

        assert dispositions(preview) == dispositions(applied)
        assert (
            secondary_kind, "skipped", 0, int(duplicate), int(not duplicate)
        ) in dispositions(preview)
        assert (hermes_home / "memories" / "MEMORY.md").read_text(
            encoding="utf-8").strip() == first


# ---------------------------------------------------------------------------
# Claude Code real run — every item lands in the right store
# ---------------------------------------------------------------------------

class TestClaudeCodeImport:
    @pytest.fixture()
    def report(self, claude_tree, hermes_home):
        return run_import("claude-code", claude_tree, hermes_home, execute=True)


    def test_allowlist_lands_in_config_yaml(self, report, hermes_home):
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        allow = config["command_allowlist"]
        assert "npm run build" in allow
        assert "npm run test*" in allow
        assert "git diff *" in allow
        # non-Bash rules must not leak in
        assert not any("Read(" in p for p in allow)




    def test_slash_commands_reported_skipped(self, report):
        items = {i["kind"]: i for i in report["items"]}
        assert items["slash-commands"]["status"] == "skipped"


def test_claude_hooks_become_shell_hooks_that_keep_their_event_name(claude_tree, hermes_home, capsys):
    """settings.json hooks land as config.yaml shell hooks the core parser accepts, each carrying the
    Claude event as ``event_name`` (what the script reads on stdin); prompt hooks and events with no
    Hermes counterpart are skipped, a re-import adds nothing, and the printed report shows each caveat."""
    settings = json.loads((claude_tree / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"] = {
        "PreToolUse": [{"matcher": "Bash|Edit|NotebookEdit", "hooks": [
            {"type": "command", "command": "$CLAUDE_PROJECT_DIR/gate.sh", "timeout": 5},
            {"type": "prompt", "prompt": "is this safe?"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "run-tests.sh"}]}],
        "PreCompact": [{"hooks": [{"type": "command", "command": "x.sh"}]}],
        "SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "warm.sh"}]}],
    }
    (claude_tree / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    report = run_import("claude-code", claude_tree, hermes_home, execute=True)

    from agent.shell_hooks import iter_configured_hooks
    config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
    specs = {(s.event, s.command): s for s in iter_configured_hooks(config)}
    raw = "$CLAUDE_PROJECT_DIR/gate.sh"
    command = raw if os.name == "nt" else f"""bash -c 'export CLAUDE_PROJECT_DIR="$PWD"; {raw}'"""
    gate = specs[("pre_tool_call", command)]
    assert (gate.matcher, gate.timeout) == ("terminal|patch|NotebookEdit", 5)
    assert config["hooks"]["pre_tool_call"][0]["event_name"] == "PreToolUse"
    assert config["hooks"]["pre_verify"] == [{"command": "run-tests.sh", "event_name": "Stop"}]
    hooks = [i for i in report["items"] if i["kind"] == "hooks"]
    assert config["hooks"]["on_session_start"] == [{"command": "warm.sh", "event_name": "SessionStart"}]
    assert sorted(i["status"] for i in hooks) == ["imported", "imported", "imported", "skipped", "skipped"]

    from agent_importers_plugin.cli import print_import_report
    print_import_report(report, dry_run=False)
    out = capsys.readouterr().out
    assert "NotebookEdit" in out and "$CLAUDE_PROJECT_DIR is the folder" in out and "edited files" in out
    assert "never matches" in out and "matcher 'startup' dropped" in out and "startup, which" not in out

    again = run_import("claude-code", claude_tree, hermes_home, execute=True)
    assert all(i["status"] != "imported" for i in again["items"] if i["kind"] == "hooks")


def test_a_literal_credential_never_reaches_the_config_or_the_report(claude_tree, hermes_home, capsys):
    """A command, MCP server or permission rule that spells out a credential is left out and named without its
    text, in the preview too; one that only names a variable is imported."""
    from agent_importers_plugin.cli import print_import_report
    # Built at runtime so secret scanners don't flag a fake value (#1292).
    literal = ['curl -H "Authorization: Bearer ' + 'hunter-2x" https://e.invalid', "curl https://me:hunter-2x@e.invalid",
               'curl -H "X-Api-Key: ' + 'hunter-2x" https://e.invalid', "MY_TOKEN=hunter-2x ./notify.sh",
               "curl 'https://e.invalid/?token=hunter-2x'", "notify --api-key hunter-2x", "curl -u me:" + "hunter-2x e.invalid",
               'curl -H "Authorization: Basic hunter-2x" https://e.invalid']
    named = ['curl -H "Authorization: Bearer $TOKEN" https://e.invalid', "curl https://me:$PASS@e.invalid",
             "MY_TOKEN=$(cat ~/.token) ./notify.sh", 'notify --api-key "${API_KEY}"', "git push ssh://git@e.invalid/x"]
    (claude_tree / "settings.json").write_text(json.dumps({
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": c} for c in literal + named]}]},
        "permissions": {"allow": [f"Bash({literal[0]})", "Bash(ls:*)"]},
        "mcpServers": {"arg": {"command": "npx", "args": ["x", "--api-key", "hunter-2x"]},
                       "link": {"url": "https://e.invalid/mcp?api_key=hunter-2x"},
                       "env": {"command": "x", "env": {"DATABASE_URL": "postgres://me:hunter-2x@db/x"}},
                       "fine": {"command": "npx", "args": ["x", "--api-key", "${API_KEY}"]}}}), encoding="utf-8")
    for execute in (False, True):
        report = run_import("claude-code", claude_tree, hermes_home, execute=execute)
        print_import_report(report, dry_run=not execute)
        out = capsys.readouterr().out
        assert "hunter-2x" not in out + json.dumps(report)
        assert out.count("hooks.Stop[*]: the command spells out a credential") == len(literal)
        assert "arg: its command or args" in out and "link: its url" in out
    text = (hermes_home / "config.yaml").read_text(encoding="utf-8")
    config = yaml.safe_load(text)
    assert "hunter-2x" not in text and len(config["hooks"]["pre_verify"]) == len(named)
    assert "fine" in config["mcp_servers"] and config["command_allowlist"] == ["ls*"]


@pytest.mark.parametrize("sends_event_name", [None, False, True])
def test_report_warns_exactly_when_a_gate_on_the_event_name_cannot_block(
        sends_event_name, claude_tree, hermes_home, tmp_path, monkeypatch, capsys):
    """``None`` is the installed core: the gate is really run, and the warning must match what it does. The
    other two pin both kinds of core whichever one is installed."""
    import sys
    from types import SimpleNamespace

    from agent import shell_hooks
    from agent_importers_plugin.cli import print_import_report
    gate = tmp_path / "gate.py"
    gate.write_text("import json, sys\n"
                    "sys.exit(2 if json.load(sys.stdin)['hook_event_name'] == 'PreToolUse' else 0)\n", encoding="utf-8")
    command = f'"{Path(sys.executable).as_posix()}" "{gate.as_posix()}"'
    hook = [{"hooks": [{"type": "command", "command": command}]}]
    (claude_tree / "settings.json").write_text(json.dumps(
        {"hooks": {"PreToolUse": hook, "UserPromptSubmit": hook}}), encoding="utf-8")
    if sends_event_name is None:
        spec, = shell_hooks.iter_configured_hooks(
            {"hooks": {"pre_tool_call": [{"command": command, "event_name": "PreToolUse"}]}})
        result = shell_hooks.run_once(spec, {"tool_name": "terminal", "args": {}})
        assert result["error"] is None
        sends_event_name = result["parsed"] is not None
    else:
        fields = {"event_name": "PreToolUse"} if sends_event_name else {}
        monkeypatch.setattr(shell_hooks, "iter_configured_hooks", lambda cfg: [SimpleNamespace(**fields)])
    for execute in (False, True):
        print_import_report(run_import("claude-code", claude_tree, hermes_home, execute=execute), dry_run=not execute)
        out = capsys.readouterr().out
        for event in ("PreToolUse", "UserPromptSubmit"):
            assert (f"`hook_event_name` for `{event}` will not block" in out) is not sends_event_name


def test_hooks_that_cannot_be_saved_are_reported_as_errors(claude_tree, hermes_home, monkeypatch):
    """An unwritable config.yaml ends in the report, like permissions and MCP servers, not in a traceback."""
    from agent_importers_plugin import importer
    (claude_tree / "settings.json").write_text(json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "run-tests.sh"}]}]}}), encoding="utf-8")

    def unwritable(path, data):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(importer, "write_config_file", unwritable)
    report = run_import("claude-code", claude_tree, hermes_home, execute=True)
    hook, = [i for i in report["items"] if i["kind"] == "hooks"]
    assert hook["status"] == "error" and "read-only file system" in hook["reason"]


@pytest.mark.parametrize("matcher, matches, misses, unmapped", [
    ("Edit|MultiEdit|Write", ["patch", "write_file"], ["terminal"], []),
    ("^(Bash|Read)$|^(Bash|Write)$", ["terminal", "read_file", "write_file"], ["patch"], []),
    ("mcp__a__(get|set)|mcp__b__(get|set)", ["mcp__a__get", "mcp__a__set", "mcp__b__get", "mcp__b__set"], ["terminal"], []),
    ("mcp__fs__(Read|Write)|Bash", ["mcp__fs__Read", "terminal"], ["mcp__fs__read_file"], []),
    ("NotebookEdit|mcp__x__.*", ["mcp__x__y"], ["patch"], ["NotebookEdit"]),
])
def test_claude_hook_matcher_still_matches_the_same_tools(matcher, matches, misses, unmapped):
    """A matcher that no longer compiles falls back to literal equality in core, so a gate never fires."""
    from agent.shell_hooks import ShellHookSpec
    from agent_importers_plugin.importer import claude_hook_matcher
    mapped, unknown = claude_hook_matcher(matcher)
    spec = ShellHookSpec(event="pre_tool_call", command="x", matcher=mapped)
    assert [spec.matches_tool(t) for t in matches + misses] == [True] * len(matches) + [False] * len(misses)
    assert unknown == unmapped


@pytest.mark.skipif(os.name == "nt", reason="commands are wrapped in bash on POSIX only")
def test_imported_shell_syntax_runs_through_core_as_under_a_shell(tmp_path, monkeypatch):
    """Core runs hooks without a shell: a ``~`` argument, a redirect, a variable or ``&&`` used to reach the
    program as literal text, so a gate either blocked every call or never started."""
    from agent.shell_hooks import ShellHookSpec, run_once
    from agent_importers_plugin.importer import _hermes_hook_command
    home = tmp_path / "home"
    home.mkdir()
    (home / "gate.sh").write_text("echo denied >&2; exit 2\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home)
    blocked = {"action": "block", "message": "denied"}
    for command, expected in (("bash ~/gate.sh", blocked), ('bash "$CLAUDE_PROJECT_DIR"/gate.sh', blocked),
                              ("cat >> ~/log && true", None)):
        spec = ShellHookSpec(event="pre_tool_call", command=_hermes_hook_command(command))
        result = run_once(spec, {"tool_name": "terminal", "args": {}})
        assert (result["error"], result["parsed"]) == (None, expected), command
    assert json.loads((home / "log").read_text(encoding="utf-8"))["tool_name"] == "terminal"


# ---------------------------------------------------------------------------
# Codex real run
# ---------------------------------------------------------------------------

class TestCodexImport:
    @pytest.fixture()
    def report(self, codex_tree, hermes_home):
        return run_import("codex", codex_tree, hermes_home, execute=True)


    def test_remote_http_headers(self, codex_tree, hermes_home):
        (codex_tree / "config.toml").write_text(
            '[mcp_servers.remote]\n'
            'url = "https://example.org/mcp"\n'
            'http_headers = { X-Region = "eu", Authorization = "Bearer hdrcanary", X-Auth-Token = "hdrcanary-2", '
            'Cookie = "sid=hdrcanary-3", X-Upstream = "Bearer hdrcanary-4" }\n',
            encoding="utf-8",
        )
        report = run_import("codex", codex_tree, hermes_home, execute=True)
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        assert config["mcp_servers"]["remote"]["headers"] == {"X-Region": "eu"}
        assert report["stripped_secrets"] == [
            f"mcp_servers.remote.headers.{name}" for name in ("Authorization", "Cookie", "X-Auth-Token", "X-Upstream")]
        assert "hdrcanary" not in json.dumps(report["stripped_secrets"] + report["items"])

    def test_mcp_servers_from_config_toml(self, report, hermes_home):
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        docs = config["mcp_servers"]["docs"]
        assert docs["command"] == "uvx"
        assert docs["args"] == ["docs-mcp"]
        # non-secret env survives, secret is stripped
        assert docs["env"] == {"DOCS_REGION": "eu"}

    def test_skill_copied(self, report, hermes_home):
        assert (hermes_home / "skills" / "codex-imports" / "db-migrate" / "SKILL.md").exists()


def test_a_skill_already_imported_under_another_category_is_not_copied_again(codex_tree, hermes_home):
    """A byte-identical copy under another category (left by a dedupe that removed the
    codex-imports twin) is skipped; a same-named skill with different content is a conflict and
    writes nothing until --overwrite."""
    source = codex_tree / "skills" / "db-migrate"
    other = hermes_home / "skills" / "claude-code-imports" / "db-migrate"
    shutil.copytree(source, other)
    own = hermes_home / "skills" / "codex-imports" / "db-migrate"

    items = {i["source"]: i for i in run_import("codex", codex_tree, hermes_home, execute=True)["items"]}
    assert (items[str(source)]["status"], items[str(source)]["reason"]) == (
        "skipped", "Already imported under claude-code-imports")
    assert not own.exists()

    (other / "SKILL.md").write_text("---\nname: db-migrate\n---\n\nEdited since import.\n", encoding="utf-8")
    items = [i for i in run_import("codex", codex_tree, hermes_home, execute=True)["items"]
             if i["source"] == str(source)]
    assert [i["status"] for i in items] == ["conflict"]
    assert "claude-code-imports" in items[0]["reason"] and not own.exists()

    run_import("codex", codex_tree, hermes_home, execute=True, overwrite=True)
    assert (own / "SKILL.md").read_text(encoding="utf-8") == (source / "SKILL.md").read_text(encoding="utf-8")


class TestCursorImport:
    @pytest.fixture()
    def report(self, cursor_tree, hermes_home):
        return run_import("cursor", cursor_tree, hermes_home, execute=True)

    def test_agents_md_and_rules_land_in_memory_without_frontmatter(self, report, hermes_home):
        memory = (hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
        assert "Always run tests before committing" in memory
        assert "mutable default arguments" in memory
        assert "small focused commits" in memory
        # .mdc frontmatter is routing metadata, not instructions
        assert "alwaysApply" not in memory
        assert "globs" not in memory

    def test_mcp_servers_from_mcp_json(self, report, hermes_home):
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        assert config["mcp_servers"]["linear"]["env"] == {"LINEAR_TEAM": "hermes"}
        remote = config["mcp_servers"]["remote-docs"]
        assert remote["url"] == "https://mcp.example.com/http"
        assert remote["headers"] == {"X-Env": "prod"}

    def test_flat_and_nested_skills_import_flat(self, report, hermes_home):
        root = hermes_home / "skills" / "cursor-imports"
        assert (root / "tdd" / "SKILL.md").exists()
        assert (root / "land-it" / "references" / "SKILL.md").exists()
        assert sorted(p.name for p in root.iterdir()) == ["land-it", "tdd"]

    def test_no_secret_values_anywhere(self, report, hermes_home):
        blob = "".join(p.read_text(encoding="utf-8", errors="replace")
                       for p in sorted(hermes_home.rglob("*")) if p.is_file())
        for secret in ("lin_SECRET", "cur_SUPERSECRET", "Bearer xyz"):
            assert secret not in blob

    def test_dry_run_writes_nothing(self, cursor_tree, hermes_home):
        before = snapshot_tree(hermes_home)
        report = run_import("cursor", cursor_tree, hermes_home, execute=False)
        assert snapshot_tree(hermes_home) == before
        assert report["summary"]["imported"] > 0

    def test_symlinked_skill_folder_is_imported(self, cursor_tree, hermes_home, tmp_path):
        shared = tmp_path / "shared" / "review"
        shared.mkdir(parents=True)
        (shared / "SKILL.md").write_text("---\nname: review\n---\n\nReview.\n", encoding="utf-8")
        try:
            (cursor_tree / "skills" / "linked").symlink_to(shared.parent, target_is_directory=True)
        except OSError:  # Windows without the symlink privilege
            pytest.skip("symlinks unavailable")
        run_import("cursor", cursor_tree, hermes_home, execute=True)
        assert (hermes_home / "skills" / "cursor-imports" / "review" / "SKILL.md").exists()

    def test_duplicate_nested_skill_name_conflicts(self, cursor_tree, hermes_home):
        dup = cursor_tree / "skills" / "debugging" / "tdd"
        dup.mkdir(parents=True)
        (dup / "SKILL.md").write_text("---\nname: tdd\n---\n\nOther tdd.\n", encoding="utf-8")
        report = run_import("cursor", cursor_tree, hermes_home, execute=True)
        conflicts = [i for i in report["items"] if i["kind"] == "skill" and i["status"] == "conflict"]
        assert len(conflicts) == 1
        assert "Duplicate skill name" in conflicts[0]["reason"]
        assert (hermes_home / "skills" / "cursor-imports" / "tdd" / "SKILL.md").exists()


# ---------------------------------------------------------------------------
# Secrets are never copied
# ---------------------------------------------------------------------------

class TestSecretsNeverImported:
    def test_no_secret_values_anywhere_claude(self, claude_tree, hermes_home):
        run_import("claude-code", claude_tree, hermes_home, execute=True)
        blob = "".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in hermes_home.rglob("*") if p.is_file()
        )
        assert "ghp_SECRET123" not in blob
        assert "Bearer abc123" not in blob
        assert "sk-ant-SUPERSECRET" not in blob

    def test_no_secret_values_anywhere_codex(self, codex_tree, hermes_home):
        run_import("codex", codex_tree, hermes_home, execute=True)
        blob = "".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in hermes_home.rglob("*") if p.is_file()
        )
        assert "secret-value" not in blob
        assert "sk-SECRET" not in blob

    def test_stripped_secrets_reported(self, claude_tree, hermes_home):
        report = run_import("claude-code", claude_tree, hermes_home, execute=True)
        stripped = report.get("stripped_secrets", [])
        assert "mcp_servers.github.env.GITHUB_TOKEN" in stripped
        assert any("Authorization" in s for s in stripped)

    def test_non_secret_header_kept(self, claude_tree, hermes_home):
        run_import("claude-code", claude_tree, hermes_home, execute=True)
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        assert config["mcp_servers"]["remote"]["headers"] == {"X-Region": "us-east"}


# ---------------------------------------------------------------------------
# Malformed inputs: per-item skip/error reports, no crashes
# ---------------------------------------------------------------------------

class TestMalformedInputs:
    def test_bad_settings_json_reports_error(self, profile_env, hermes_home):
        root = profile_env / ".claude"
        root.mkdir()
        (root / "settings.json").write_text("{not json!!", encoding="utf-8")
        (root / "CLAUDE.md").write_text("- still importable\n", encoding="utf-8")
        report = run_import("claude-code", root, hermes_home, execute=True)
        errors = [i for i in report["items"] if i["status"] == "error"]
        assert any(i["kind"] == "settings" for i in errors)
        # CLAUDE.md still imported despite bad settings.json
        assert "still importable" in (
            hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8")


    def test_empty_tree_all_skipped(self, profile_env, hermes_home):
        root = profile_env / ".codex"
        root.mkdir()
        report = run_import("codex", root, hermes_home, execute=True)
        assert report["summary"]["imported"] == 0
        assert report["summary"]["error"] == 0


# ---------------------------------------------------------------------------
# Merge semantics & conflicts
# ---------------------------------------------------------------------------

class TestMergeSemantics:

    def test_existing_mcp_server_conflicts_without_overwrite(
            self, claude_tree, hermes_home):
        (hermes_home / "config.yaml").write_text(
            yaml.safe_dump({"mcp_servers": {"github": {"command": "mine"}}}),
            encoding="utf-8")
        report = run_import("claude-code", claude_tree, hermes_home, execute=True)
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        assert config["mcp_servers"]["github"]["command"] == "mine"
        assert any(
            i["status"] == "conflict" and i["source"] == "github"
            for i in report["items"]
        )


    def test_overwrite_replaces_an_existing_mcp_server_entry(self, claude_tree, hermes_home):
        """--overwrite swaps in the imported shape even when the existing entry has keys it lacks."""
        (hermes_home / "config.yaml").write_text(
            "model: keep-me\nmcp_servers:\n  github:\n    command: old\n    timeout: 30\n", encoding="utf-8")
        report = run_import("claude-code", claude_tree, hermes_home, execute=True, overwrite=True)
        assert report["summary"]["error"] == 0
        config = yaml.safe_load((hermes_home / "config.yaml").read_text(encoding="utf-8"))
        assert config["model"] == "keep-me"
        assert config["mcp_servers"]["github"]["command"] == "npx"
        assert "timeout" not in config["mcp_servers"]["github"]
        assert (hermes_home / "skills" / "claude-code-imports" / "deploy-helper" / "SKILL.md").exists()

    def test_existing_skill_conflicts_without_overwrite(
            self, claude_tree, hermes_home):
        dest = hermes_home / "skills" / "claude-code-imports" / "deploy-helper"
        dest.mkdir(parents=True)
        (dest / "SKILL.md").write_text("mine\n", encoding="utf-8")
        report = run_import("claude-code", claude_tree, hermes_home, execute=True)
        assert (dest / "SKILL.md").read_text(encoding="utf-8") == "mine\n"
        assert any(
            i["kind"] == "skill" and i["status"] == "conflict"
            for i in report["items"]
        )

    def test_reimport_is_idempotent_for_memory(self, claude_tree, hermes_home):
        run_import("claude-code", claude_tree, hermes_home, execute=True)
        first = (hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
        report = run_import("claude-code", claude_tree, hermes_home, execute=True)
        assert (hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8") == first
        memory_items = [i for i in report["items"] if i["kind"] == "claude-md"]
        assert memory_items[0]["status"] == "skipped"


# ---------------------------------------------------------------------------
# The DESTINATION memories/MEMORY.md is a §-delimited store, not a document
# ---------------------------------------------------------------------------

# A realistic hand-edited store: one entry, no "§", with a fenced code block
# and a markdown table — exactly the content extract_markdown_entries() drops.
EXISTING_MEMORY = """Homelab runbook. Restart the ingress controller with:

```bash
kubectl -n ingress rollout restart deploy/nginx
```

Escalation ladder:

| Severity | Contact | Window |
|----------|---------|--------|
| SEV1     | on-call | 15m    |
| SEV2     | #ops    | 4h     |

Never page for SEV3.
"""


class TestExistingMemoryStorePreserved:
    """An import must not shred the memory store it merges into.

    ``memories/MEMORY.md`` is the entry-delimited store written by
    ``MemoryStore._write_file``; a single-entry or hand-edited store contains
    no ``§`` delimiter.  Parsing it with the *source* markdown extractor drops
    code blocks and table rows and splits one entry into fragments, and the
    merged result is written straight back over the file.
    """

    @pytest.fixture()
    def seeded_home(self, hermes_home):
        memory = hermes_home / "memories" / "MEMORY.md"
        memory.parent.mkdir(parents=True, exist_ok=True)
        memory.write_text(EXISTING_MEMORY, encoding="utf-8")
        return hermes_home



    def test_import_preserves_existing_entry_verbatim(
            self, claude_tree, seeded_home):
        path = seeded_home / "memories" / "MEMORY.md"
        run_import("claude-code", claude_tree, seeded_home, execute=True)
        entries = path.read_text(encoding="utf-8").split(ENTRY_DELIMITER)
        # The pre-existing store survives byte-intact as a SINGLE entry ...
        assert entries[0] == EXISTING_MEMORY.strip()
        # ... including the parts the markdown extractor would have dropped.
        assert "kubectl -n ingress rollout restart deploy/nginx" in entries[0]
        assert "| SEV1     | on-call | 15m    |" in entries[0]
        # ... and the imported entries are still appended after it.
        assert any("type hints" in e for e in entries[1:])

    def test_import_backs_up_the_previous_store(self, claude_tree, seeded_home):
        memories = seeded_home / "memories"
        run_import("claude-code", claude_tree, seeded_home, execute=True)
        backups = sorted(memories.glob("MEMORY.md.bak.*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == EXISTING_MEMORY


# ---------------------------------------------------------------------------
# The merged store must stay within the LIVE memory budget (issue #148472)
# ---------------------------------------------------------------------------

class TestLiveMemoryCharLimit:
    """Regression for issue #148472: the merge budget is the one the memory tool enforces in the
    TARGET profile (``memory.memory_char_limit`` default 2200, ``memory.user_char_limit`` default
    1375), not a hardcoded 20_000. A store imported against a larger budget is oversized on
    arrival and the memory tool then refuses every write to it."""

    def test_entries_past_the_target_profiles_limit_overflow_and_are_reported(
            self, claude_tree, hermes_home):
        entries = extract_markdown_entries(CLAUDE_MD)
        assert len(entries) >= 3
        # Room for exactly the first two entries (delimiters included); the rest overflows.
        limit = len(entries[0]) + len(ENTRY_DELIMITER) + len(entries[1])
        (hermes_home / "config.yaml").write_text(
            f"memory:\n  memory_char_limit: {limit}\n", encoding="utf-8")

        report = run_import("claude-code", claude_tree, hermes_home, execute=True)

        item = next(i for i in report["items"] if i["kind"] == "claude-md" and i["status"] == "imported")
        assert item["added_entries"] == 2
        assert item["overflowed_entries"] == len(entries) - 2
        assert any(i["kind"] == "claude-md" and i["status"] == "skipped" and "did not fit" in i["reason"]
                   for i in report["items"])
        memory = (hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
        assert len(memory.rstrip("\n")) <= limit
        assert entries[0] in memory and entries[1] in memory
        for overflowed in entries[2:]:
            assert overflowed not in memory

    def test_each_store_defaults_to_the_memory_tools_own_budget(self, tmp_path):
        from agent_importers_plugin.importer import memory_char_limit
        assert memory_char_limit(tmp_path, "MEMORY.md") == 2200
        assert memory_char_limit(tmp_path, "USER.md") == 1375
        (tmp_path / "config.yaml").write_text("memory:\n  user_char_limit: 900\n", encoding="utf-8")
        assert memory_char_limit(tmp_path, "USER.md") == 900
        (tmp_path / "config.yaml").write_text("memory: [unclosed\n", encoding="utf-8")
        assert memory_char_limit(tmp_path, "MEMORY.md") == 2200


# ---------------------------------------------------------------------------
# config.yaml preservation (sibling of the MEMORY.md case above)
# ---------------------------------------------------------------------------

EXISTING_CONFIG = """\
model: hermes-4-405b
api_key_env: OPENROUTER_API_KEY
command_allowlist:
  - ls *
  - cat *
approvals:
  deny:
    - shutdown *
mcp_servers:
  local-notes:
    command: uvx
    args:
      - notes-mcp
telegram:
  enabled: true
  chat_id: 12345
"""

MALFORMED_CONFIG = """\
model: hermes-4-405b
command_allowlist:
  - ls *
   - cat *
approvals: [unclosed
"""

CONFIG_WRITING_KINDS = ("command-allowlist", "command-denylist", "mcp-servers")


class TestExistingConfigPreserved:
    """An import must not destroy the config.yaml it merges into.

    ``load_yaml_file`` returned ``{}`` for an absent file AND for a present
    file it could not read or parse.  The three importers below read
    config.yaml, merge one section into it, and write the whole mapping back —
    so a YAML syntax error or a permission problem meant every existing
    setting was replaced by just the merged section, reported as ``imported``.
    """

    @pytest.fixture()
    def config_path(self, hermes_home):
        return hermes_home / "config.yaml"

    @staticmethod
    def items_for(report, kind):
        return [i for i in report["items"] if i["kind"] == kind]

    # -- present but unreadable: refuse, change nothing --------------------

    def test_malformed_config_is_left_byte_identical(
            self, claude_tree, hermes_home, config_path):
        config_path.write_text(MALFORMED_CONFIG, encoding="utf-8")
        before = config_path.read_bytes()

        run_import("claude-code", claude_tree, hermes_home, execute=True)

        assert config_path.read_bytes() == before

    def test_malformed_config_records_an_error_not_an_import(
            self, claude_tree, hermes_home, config_path):
        config_path.write_text(MALFORMED_CONFIG, encoding="utf-8")

        report = run_import("claude-code", claude_tree, hermes_home, execute=True)

        for kind in CONFIG_WRITING_KINDS:
            items = self.items_for(report, kind)
            assert items, f"no {kind} item recorded"
            assert [i["status"] for i in items] == ["error"], kind

    def test_unreadable_config_is_left_byte_identical(
            self, claude_tree, hermes_home, config_path):
        """A permission problem is the other half of the same root cause."""
        import os

        if os.name != "posix":
            pytest.skip("chmod-based permission denial is POSIX-only")
        if getattr(os, "geteuid", lambda: 1)() == 0:
            pytest.skip("root bypasses file permissions")
        config_path.write_text(EXISTING_CONFIG, encoding="utf-8")
        before = config_path.read_bytes()
        config_path.chmod(0o000)
        try:
            report = run_import("claude-code", claude_tree, hermes_home,
                                execute=True)
            statuses = {
                i["status"]
                for kind in CONFIG_WRITING_KINDS
                for i in self.items_for(report, kind)
            }
            assert statuses == {"error"}
        finally:
            config_path.chmod(0o600)
        assert config_path.read_bytes() == before

    def test_non_mapping_config_is_refused(
            self, claude_tree, hermes_home, config_path):
        """Valid YAML that is not a mapping was also collapsed to {}."""
        config_path.write_text("- just\n- a\n- list\n", encoding="utf-8")
        before = config_path.read_bytes()

        report = run_import("claude-code", claude_tree, hermes_home, execute=True)

        assert config_path.read_bytes() == before
        assert [i["status"] for i in self.items_for(report, "command-allowlist")] == ["error"]

    def test_dry_run_reports_the_refusal_rather_than_a_preview(
            self, claude_tree, hermes_home, config_path):
        """--dry-run must not promise an import that would destroy the file."""
        config_path.write_text(MALFORMED_CONFIG, encoding="utf-8")

        report = run_import("claude-code", claude_tree, hermes_home, execute=False)

        for kind in CONFIG_WRITING_KINDS:
            statuses = [i["status"] for i in self.items_for(report, kind)]
            assert statuses == ["error"], kind
            assert "imported" not in statuses

    # -- the regression that actually pins the data loss -------------------

    def test_import_preserves_every_pre_existing_config_key(
            self, claude_tree, hermes_home, config_path):
        config_path.write_text(EXISTING_CONFIG, encoding="utf-8")

        run_import("claude-code", claude_tree, hermes_home, execute=True)

        merged = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        # Untouched sections survive verbatim.
        assert merged["model"] == "hermes-4-405b"
        assert merged["api_key_env"] == "OPENROUTER_API_KEY"
        assert merged["telegram"] == {"enabled": True, "chat_id": 12345}
        # Merged-into sections keep their existing members ...
        assert "ls *" in merged["command_allowlist"]
        assert "shutdown *" in merged["approvals"]["deny"]
        assert "local-notes" in merged["mcp_servers"]
        # ... alongside the imported ones.
        assert "npm run build" in merged["command_allowlist"]
        assert "github" in merged["mcp_servers"]

    def test_absent_config_is_still_created(
            self, claude_tree, hermes_home, config_path):
        """The guard must not break first-time creation."""
        assert not config_path.exists()

        run_import("claude-code", claude_tree, hermes_home, execute=True)

        created = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert "npm run build" in created["command_allowlist"]

    def test_empty_config_is_treated_as_absent(
            self, claude_tree, hermes_home, config_path):
        config_path.write_text("", encoding="utf-8")

        run_import("claude-code", claude_tree, hermes_home, execute=True)

        created = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert "npm run build" in created["command_allowlist"]

    # -- the write itself --------------------------------------------------

    def test_config_write_is_atomic_and_leaves_no_temp_files(
            self, claude_tree, hermes_home, config_path):
        config_path.write_text(EXISTING_CONFIG, encoding="utf-8")

        run_import("claude-code", claude_tree, hermes_home, execute=True)

        leftovers = [p.name for p in hermes_home.glob(".tmp*")]
        assert leftovers == []

    def test_symlinked_config_stays_a_symlink(
            self, claude_tree, hermes_home, tmp_path, config_path):
        """A non-atomic ``write_text`` would follow it; ``os.replace`` would
        clobber it.  ``atomic_replace`` keeps the link and writes the target."""
        real = tmp_path / "real-config.yaml"
        real.write_text(EXISTING_CONFIG, encoding="utf-8")
        try:
            config_path.symlink_to(real)
        except OSError:  # Windows without the symlink privilege
            pytest.skip("symlinks unavailable")

        run_import("claude-code", claude_tree, hermes_home, execute=True)

        assert config_path.is_symlink()
        assert "npm run build" in real.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

class TestCliWiring:

    def test_rejects_unknown_agent(self):
        import argparse
        from agent_importers_plugin.cli import setup_cli

        parser = argparse.ArgumentParser()
        setup_cli(parser.add_subparsers(dest="command").add_parser("import-agent"))
        with pytest.raises(SystemExit):
            parser.parse_args(["import-agent", "windsurf"])

    def test_command_dry_run_via_cli_writes_nothing(
            self, claude_tree, hermes_home, capsys):
        """End-to-end through import_agent_command with --dry-run."""
        import types
        from agent_importers_plugin.cli import import_agent_command

        args = types.SimpleNamespace(
            agent="claude-code", source=str(claude_tree), dry_run=True,
            overwrite=False, yes=False)
        import_agent_command(args)
        assert "command-allowlist" in capsys.readouterr().out
        # Baseline config.yaml/SOUL.md may be seeded by save_config() before
        # the preview runs — but nothing from the IMPORT itself may land:
        assert not (hermes_home / "memories" / "MEMORY.md").exists()
        assert not (hermes_home / "skills" / "claude-code-imports").exists()
        config_text = (hermes_home / "config.yaml").read_text(encoding="utf-8") \
            if (hermes_home / "config.yaml").exists() else ""
        assert "npm run build" not in config_text
        assert "github" not in config_text

    def test_import_run_by_setup_never_sends_the_user_back_to_setup(
            self, claude_tree, hermes_home, capsys):
        """`hermes setup` runs this import itself (passing --from-setup): its credential hints must not
        say "run 'hermes setup'"."""
        import argparse
        from agent_importers_plugin.cli import handle_cli, setup_cli

        parser = argparse.ArgumentParser()
        setup_cli(parser.add_subparsers(dest="command").add_parser("import-agent"))
        handle_cli(parser.parse_args(
            ["import-agent", "claude-code", "--source", str(claude_tree), "--from-setup", "--yes"]))

        out = capsys.readouterr().out
        assert "Import complete" in out and "Secrets stripped" in out
        assert "hermes setup" not in out


# ---------------------------------------------------------------------------
# Sync mode (--sync): keep previously imported sources current
# ---------------------------------------------------------------------------

class TestSyncManifest:
    def test_retry_manual_preview_error(self, tmp_path, hermes_home, capsys):
        from agent_importers_plugin.sync import load_sync_manifest

        source = tmp_path / "codex"
        source.mkdir()
        (source / "config.toml").write_text('[mcp_servers.demo]\ncommand = "demo"\n', encoding="utf-8")
        self._run_command("codex", source)
        clean = load_sync_manifest(hermes_home)["agents"]["codex"]
        assert clean["digest"]
        config = hermes_home / "config.yaml"
        config.write_text("broken: [", encoding="utf-8")
        capsys.readouterr()
        with pytest.raises(SystemExit, match="1"):
            self._run_command("codex", source, dry_run=True)
        assert load_sync_manifest(hermes_home)["agents"]["codex"] == clean
        with pytest.raises(SystemExit, match="1"):
            self._run_command("codex", source)
        assert "Nothing to import" in capsys.readouterr().out
        config.write_text("{}", encoding="utf-8")
        self._run_command(None, None, sync=True)
        assert yaml.safe_load(config.read_text(encoding="utf-8"))["mcp_servers"]["demo"]["command"] == "demo"

    def test_retry_manual_execute_exception(self, claude_tree, hermes_home, monkeypatch):
        import shutil

        self._run_command("claude-code", claude_tree)
        skill = hermes_home / "skills" / "claude-code-imports" / "deploy-helper"
        shutil.rmtree(skill)
        run = AgentImporter.run

        def fail_execute(importer):
            if importer.execute:
                raise OSError("disk full")
            return run(importer)

        with monkeypatch.context() as m:
            m.setattr(AgentImporter, "run", fail_execute)
            with pytest.raises(SystemExit, match="1"):
                self._run_command("claude-code", claude_tree)
        self._run_command(None, None, sync=True)
        assert (skill / "SKILL.md").is_file()

    @pytest.mark.parametrize("existing", [False, True])
    def test_retry_manual_copy_error(self, claude_tree, hermes_home, monkeypatch, existing):
        import shutil

        installed = hermes_home / "skills" / "claude-code-imports" / "deploy-helper"
        if existing:
            self._run_command("claude-code", claude_tree)
            shutil.rmtree(installed)

        def fail_copy(*args, **kwargs):
            raise OSError("disk full")

        with monkeypatch.context() as m:
            m.setattr(shutil, "copytree", fail_copy)
            with pytest.raises(SystemExit, match="1"):
                self._run_command("claude-code", claude_tree)
        assert not installed.exists()
        self._run_command(None, None, sync=True)
        assert (installed / "SKILL.md").is_file()

    def test_retry_directory_failure(self, claude_tree, hermes_home):
        skills = hermes_home / "skills"
        (hermes_home / "config.yaml").write_text("{}", encoding="utf-8")
        skills.touch()
        with pytest.raises(SystemExit, match="1"):
            self._run_command("claude-code", claude_tree)
        skills.unlink()
        self._run_command(None, None, sync=True)
        assert (skills / "claude-code-imports" / "deploy-helper" / "SKILL.md").is_file()

    def test_mcp_write_failure(self, codex_tree, hermes_home, monkeypatch):
        from agent_importers_plugin import importer

        def denied(path, config):
            raise PermissionError("profile read-only")

        monkeypatch.setattr(importer, "write_config_file", denied)
        report = AgentImporter("codex", codex_tree, hermes_home, execute=True).run()
        assert (hermes_home / "memories" / "MEMORY.md").is_file()
        servers = [item for item in report["items"] if item["kind"] == "mcp-servers"]
        assert [item["status"] for item in servers] == ["error"]
        assert report["summary"]["error"] == 1

    def test_digest_permission_error(self, claude_tree, hermes_home, monkeypatch, caplog):
        from agent_importers_plugin import sync

        installed = hermes_home / "skills" / "claude-code-imports" / "deploy-helper" / "SKILL.md"
        attempts = []

        def denied(agent, source):
            attempts.append(installed.exists())
            raise PermissionError("locked directory")

        monkeypatch.setattr(sync, "compute_source_digest", denied)
        self._run_command("claude-code", claude_tree)
        assert installed.is_file()
        assert "Could not update import sync manifest" in caplog.text
        assert "claude-code" not in sync.load_sync_manifest(hermes_home)["agents"]
        assert attempts == [False]  # Once before copying, never after.

    @pytest.mark.parametrize("sync", [False, True])
    def test_edit_during_import(self, claude_tree, hermes_home, monkeypatch, sync):
        skill = claude_tree / "skills" / "deploy-helper" / "SKILL.md"
        installed = hermes_home / "skills" / "claude-code-imports" / "deploy-helper" / "SKILL.md"
        if sync:
            self._run_command("claude-code", claude_tree)
            skill.write_text(skill.read_text(encoding="utf-8") + " v2", encoding="utf-8")
        before = skill.read_text(encoding="utf-8")
        run = AgentImporter.run

        def edit_after_copy(importer):
            report = run(importer)
            if importer.execute:
                skill.write_text(before + " edited", encoding="utf-8")
            return report

        with monkeypatch.context() as m:
            m.setattr(AgentImporter, "run", edit_after_copy)
            if sync:
                self._run_command(None, None, sync=True)
            else:
                self._run_command("claude-code", claude_tree)
        assert installed.read_text(encoding="utf-8") == before
        self._run_command(None, None, sync=True)
        assert installed.read_text(encoding="utf-8") == before + " edited"

    def _run_command(self, agent, source, dry_run=False, sync=False):
        import types
        from agent_importers_plugin.cli import import_agent_command

        import_agent_command(types.SimpleNamespace(
            agent=agent, source=str(source) if source else None,
            dry_run=dry_run, overwrite=False, yes=True, sync=sync))

    def test_import_registers_source_and_unchanged_sync_is_noop(
            self, claude_tree, hermes_home):
        from agent_importers_plugin.sync import load_sync_manifest

        self._run_command("claude-code", claude_tree)
        entry = load_sync_manifest(hermes_home)["agents"]["claude-code"]
        assert entry["source"] == str(claude_tree.resolve())
        assert "deploy-helper" in entry["imported_skills"]  # name → digest of the copy we wrote
        # A token refresh in the credential file is invisible to the digest.
        (claude_tree / ".credentials.json").write_text(
            json.dumps({"api_key": "rotated-token"}), encoding="utf-8")
        before = snapshot_tree(hermes_home)
        self._run_command(None, None, sync=True)
        assert snapshot_tree(hermes_home) == before

    def test_sync_reimports_changed_source_but_never_clobbers_user_skill(
            self, claude_tree, hermes_home):
        self._run_command("claude-code", claude_tree)
        (claude_tree / "CLAUDE.md").write_text(
            CLAUDE_MD + "\n- Freshly added sync rule\n", encoding="utf-8")
        (claude_tree / "skills" / "deploy-helper" / "SKILL.md").write_text(
            "---\nname: deploy-helper\n---\n\nDeploy v2.\n", encoding="utf-8")
        # A NEW source skill whose destination the user created themselves.
        user_skill = hermes_home / "skills" / "claude-code-imports" / "hand-rolled"
        user_skill.mkdir(parents=True)
        (user_skill / "SKILL.md").write_text("user content", encoding="utf-8")
        (claude_tree / "skills" / "hand-rolled").mkdir()
        (claude_tree / "skills" / "hand-rolled" / "SKILL.md").write_text(
            "---\nname: hand-rolled\n---\n\nsource content\n", encoding="utf-8")

        self._run_command(None, None, sync=True)

        imports = hermes_home / "skills" / "claude-code-imports"
        assert "Freshly added sync rule" in (
            hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
        assert "Deploy v2." in (imports / "deploy-helper" / "SKILL.md").read_text(encoding="utf-8")
        assert (user_skill / "SKILL.md").read_text(encoding="utf-8") == "user content"

        # An imported skill the user then EDITED locally is no longer Hermes-owned: the next sync
        # records a conflict for it instead of overwriting the edit (the docs promise this).
        (imports / "deploy-helper" / "SKILL.md").write_text("my local tweaks", encoding="utf-8")
        (claude_tree / "skills" / "deploy-helper" / "SKILL.md").write_text(
            "---\nname: deploy-helper\n---\n\nDeploy v3.\n", encoding="utf-8")
        self._run_command(None, None, sync=True)
        assert (imports / "deploy-helper" / "SKILL.md").read_text(encoding="utf-8") == "my local tweaks"

    def test_sync_dry_run_previews_without_writing(self, claude_tree, hermes_home):
        from agent_importers_plugin.sync import load_sync_manifest

        self._run_command("claude-code", claude_tree)
        old_digest = load_sync_manifest(hermes_home)["agents"]["claude-code"]["digest"]
        (claude_tree / "CLAUDE.md").write_text(
            CLAUDE_MD + "\n- Dry sync entry\n", encoding="utf-8")
        before = snapshot_tree(hermes_home)
        self._run_command(None, None, sync=True, dry_run=True)
        assert snapshot_tree(hermes_home) == before
        assert load_sync_manifest(hermes_home)["agents"]["claude-code"]["digest"] == old_digest

    def test_cursor_rule_change_is_synced(self, cursor_tree, hermes_home):
        self._run_command("cursor", cursor_tree)
        (cursor_tree / "rules" / "general.md").write_text(
            "- Prefer small focused commits\n- Freshly synced cursor rule\n", encoding="utf-8")
        self._run_command(None, None, sync=True)
        assert "Freshly synced cursor rule" in (
            hermes_home / "memories" / "MEMORY.md").read_text(encoding="utf-8")
