"""Antigravity → Hermes: the customizations Antigravity documents as plain files.

Two scopes, as Antigravity itself reads them
(https://antigravity.google/docs/customization-discovery):

* **Personal** (``~/.gemini``): ``GEMINI.md`` / ``AGENTS.md`` (also under ``config/``), modular rules in
  ``config/rules/*.md``, skills in ``config/skills/<name>/SKILL.md`` and MCP servers in
  ``config/mcp_config.json``. These go into the profile running the import.
* **Project folders** (``--project <folder>``): ``GEMINI.md``, ``.agents/AGENTS.md`` /
  ``.agents/GEMINI.md``, ``.agents/rules/*.md`` (legacy ``.agent/rules``), ``.agents/skills`` and
  ``.agents/mcp_config.json``. Each folder gets its own Hermes profile, so two projects with the same
  skill or folder name never collide, and that profile's ``terminal.cwd`` points at the folder.

The App's own project list, settings and permission grants are internal app state with no documented
format, so they are not read. Workflows (retired by Antigravity), automations, hooks, plugins, custom
agents and permission rules are reported, never imported: an automation's schedule and access grants
have no faithful Hermes counterpart, and permissions are never inferred. Credential files
(``oauth_creds.json`` and the like) are never opened; MCP env vars and headers that look like secrets
are stripped by the shared importer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, NamedTuple, Optional

from .importer import AgentImporter, ConfigReadError, load_config_file, read_text, write_config_file

AGENT = "antigravity"
DEFAULT_DIR = ".gemini"
# Dirs only Antigravity creates under ~/.gemini (Gemini CLI shares ~/.gemini itself).
DETECT_DIRS = (".gemini/config", ".gemini/antigravity", ".gemini/antigravity-cli")
PROFILE_PREFIX = "antigravity-"

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?P<body>.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_TRIGGER_RE = re.compile(r"^trigger:\s*[\"']?(?P<value>[a-z_]+)", re.MULTILINE)
_GLOBS_RE = re.compile(r"^globs?:\s*(?P<value>.+)$", re.MULTILINE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")

# Rule triggers Hermes cannot reproduce: a memory entry is always in context.
_ON_DEMAND = {
    "model_decision": "loads only when the agent decides it applies",
    "glob": "applies only to files matching {globs}",
    "manual": "loads only when @-mentioned",
}
_UNSUPPORTED = (
    ("hooks.json", "hooks", "Antigravity hooks are not imported; recreate the ones you need as Hermes "
                            "shell hooks"),
    ("plugins", "plugins", "Antigravity plugins are not Hermes plugins; look for a Hermes plugin or "
                           "MCP server that does the same"),
    ("agents", "custom-agents", "custom agents have no direct Hermes equivalent; a profile or a "
                                "skill can hold their instructions"),
)


def detect_antigravity() -> Optional[Path]:
    """``~/.gemini`` when one of the folders only Antigravity creates is there, else None."""
    home = Path.home()
    return home / DEFAULT_DIR if any((home / d).is_dir() for d in DETECT_DIRS) else None


def rule_trigger(text: str) -> tuple[Optional[str], str]:
    """``(trigger, globs)`` from a rule's frontmatter; ``(None, "")`` when it has none."""
    match = _FRONTMATTER_RE.match(text or "")
    if not match:
        return None, ""
    trigger = _TRIGGER_RE.search(match.group("body"))
    globs = _GLOBS_RE.search(match.group("body"))
    return (trigger.group("value") if trigger else None,
            globs.group("value").strip().strip("\"'") if globs else "")


def profile_name_for(folder: Path) -> str:
    """``~/work/acme/api`` → ``antigravity-api``."""
    slug = _SLUG_RE.sub("-", folder.name.lower()).strip("-")[:48] or "project"
    return PROFILE_PREFIX + slug


def _server_url(srv: dict[str, Any]) -> Optional[str]:
    for key in ("serverUrl", "httpUrl", "url"):
        if isinstance(srv.get(key), str) and srv[key]:
            return srv[key]
    return None


class AntigravityImporter(AgentImporter):
    """Personal scope (``project=False``, source = ``~/.gemini``) or one project folder.

    ``fresh``: the target is a project profile this import creates with ``profile create --clone``.
    Its ``terminal.cwd``, same-named MCP servers and ``antigravity-imports`` skills are copies of
    the profile running the import, not the user's settings for this project, so the project's own
    values replace them, as the preview (run before the profile exists) promised. A same-named skill
    in another category stays a conflict: two skills with one name are ambiguous."""

    def __init__(self, source_root: Path, target_root: Path, *, project: bool = False,
                 execute: bool = False, overwrite: bool = False, fresh: bool = False) -> None:
        super().__init__(AGENT, source_root, target_root, execute=execute, overwrite=overwrite)
        self.project = project
        self.fresh = fresh

    def run(self) -> dict[str, Any]:
        self._start_preview()
        if not self.source_root.is_dir():
            self.record("source", self.source_root, None, "error", "Source directory does not exist")
        elif self.project:
            self._run_project()
        else:
            self._run_personal()
        return self.build_report()

    def _run_personal(self) -> None:
        root, config = self.source_root, self.source_root / "config"
        self._import_instructions("global-rules", root,
                                  [root / "GEMINI.md", root / "AGENTS.md",
                                   config / "GEMINI.md", config / "AGENTS.md"])
        self._import_rules([config / "rules"])
        self.import_skills(config / "skills")
        self._import_mcp(config / "mcp_config.json")
        self._report_workflows([config / "global_workflows", config / "workflows"])
        self._report_automations(config / "sidecars")
        self._report_unsupported(config)
        self._report_permissions(root / "antigravity-cli" / "settings.json")

    def _run_project(self) -> None:
        root, agents = self.source_root, self.source_root / ".agents"
        if (root / "AGENTS.md").is_file():
            self.record("agents-md", root / "AGENTS.md", None, "skipped",
                        "Hermes reads AGENTS.md from the project folder itself")
        self._import_instructions("project-rules", root,
                                  [root / "GEMINI.md", agents / "AGENTS.md", agents / "GEMINI.md"])
        self._import_rules([agents / "rules", root / ".agent" / "rules"])
        if self.fresh:  # the clone's copy of a skill this project brings is refreshed, not a conflict
            skills = agents / "skills"
            self.sync_skills = {p.name: None for p in skills.iterdir() if p.is_dir()} if skills.is_dir() else {}
        self.import_skills(agents / "skills")
        self._import_mcp(agents / "mcp_config.json")
        self._report_workflows([agents / "workflows"])
        self._report_unsupported(agents)
        self._set_project_folder()

    def _import_instructions(self, kind: str, source: Path, candidates: list[Path]) -> None:
        """Always-on instruction files → memory entries (optional frontmatter dropped)."""
        files = [p for p in candidates if p.is_file()]
        self._import_markdown_files(kind, source, files or None,
                                    "No GEMINI.md or AGENTS.md found", strip_meta=True)

    def _import_rules(self, rule_dirs: list[Path]) -> None:
        """``rules/*.md`` (one level, as Antigravity scans): ``always_on`` rules become memory entries;
        rules Antigravity loads only on demand are reported, since a memory entry is always on."""
        files = sorted(p for d in rule_dirs if d.is_dir() for p in d.glob("*.md") if p.is_file())
        always_on: list[Path] = []
        for path in files:
            try:
                trigger, globs = rule_trigger(read_text(path))
            except OSError as exc:
                self.record("rule", path, None, "error", f"Could not read file: {exc}")
                continue
            if trigger == "always_on":
                always_on.append(path)
            elif trigger in _ON_DEMAND:
                self.record("rule", path, None, "skipped",
                            f"{trigger} rule: {_ON_DEMAND[trigger].format(globs=globs or '?')}; Hermes "
                            "has no on-demand rule, so it was left out (a skill can hold it)")
            else:
                self.record("rule", path, None, "skipped",
                            "no valid trigger in its frontmatter, so Antigravity does not load it either")
        if always_on:
            self._import_markdown_files("rules", always_on[0].parent, always_on, "", strip_meta=True)

    def _import_mcp(self, path: Path) -> None:
        """``mcp_config.json`` → ``mcp_servers``. Remote ``serverUrl`` entries become ``url``; a server
        that signs in through Antigravity's Google credentials, or is disabled there, is reported."""
        servers = self._load_source_mapping("mcp-servers", path, json.loads, self._JSON_ERRORS)
        servers = servers.get("mcpServers")
        if not isinstance(servers, dict) or not servers:
            self.record("mcp-servers", None, None, "skipped", "No MCP servers found")
            return
        mapped: dict[str, Any] = {}
        for name, srv in servers.items():
            reason = self._mcp_blocker(srv)
            if reason:
                self.record("mcp-server", name, None, "skipped", reason)
                continue
            url = _server_url(srv)
            mapped[name] = {**{k: v for k, v in srv.items() if k not in ("serverUrl", "httpUrl")},
                            **({"url": url} if url else {})}
        if mapped:
            overwrite, self.overwrite = self.overwrite, self.overwrite or self.fresh
            try:
                self.import_mcp_servers(mapped, kind="mcp-servers")
            finally:
                self.overwrite = overwrite

    @staticmethod
    def _mcp_blocker(srv: Any) -> str:
        if not isinstance(srv, dict):
            return "Server entry is not a mapping"
        if srv.get("disabled") is True:
            return "disabled in Antigravity"
        if srv.get("authProviderType"):
            return (f"signs in with Antigravity's {srv['authProviderType']} sign-in, which Hermes "
                    "cannot reuse; add it with its own credentials")
        return ""

    def _report_workflows(self, dirs: list[Path]) -> None:
        for folder in dirs:
            count = len(list(folder.glob("*.md"))) if folder.is_dir() else 0
            if count:
                self.record("workflows", folder, None, "skipped",
                            f"{count} workflow(s): Antigravity retired workflows; run /migrate-workflows in "
                            "the Antigravity App to turn them into skills, then import again")

    def _report_automations(self, sidecars: Path) -> None:
        """Automations (scheduled sidecars) and background sidecars are listed, never imported: an
        automation's prompt arguments, workspace and access grants have no Hermes counterpart, and a
        second live copy would double-run. Only ``display_name``, ``builtin``/``command`` and the
        schedule are read; ``env`` and ``args`` past the schedule are never copied or printed."""
        if not sidecars.is_dir():
            return
        for config in sorted(sidecars.glob("*/sidecar.json")):
            label = config.parent.name
            try:
                data = json.loads(read_text(config))
            except (json.JSONDecodeError, OSError) as exc:
                self.record("automation", config, None, "error", f"Could not parse sidecar.json: {exc}")
                continue
            data = data if isinstance(data, dict) else {}
            label = str(data.get("display_name") or label)
            args = data.get("args") if isinstance(data.get("args"), list) else []
            if data.get("builtin") == "schedule":
                schedule = str(args[0]) if args else "?"
                self.record("automation", config, None, "skipped",
                            f"'{label}' runs on '{schedule}': not imported (Antigravity automations have no "
                            "Hermes equivalent; its access grants are never carried over). Recreate it "
                            "with 'hermes cron create' once you turn the original off", schedule=schedule)
            else:
                self.record("sidecar", config, None, "skipped",
                            f"'{label}' is a background process ({data.get('command') or '?'}): not imported")

    def _report_unsupported(self, folder: Path) -> None:
        for name, kind, reason in _UNSUPPORTED:
            if (folder / name).exists():
                self.record(kind, folder / name, None, "skipped", reason)

    def _report_permissions(self, settings: Path) -> None:
        data = self._load_source_mapping("permissions", settings, json.loads, self._JSON_ERRORS)
        if isinstance(data.get("permissions"), dict):
            self.record("permissions", settings, None, "skipped",
                        "permission rules are never imported: Hermes approvals keep their own settings")

    def _set_project_folder(self) -> None:
        """Point the project profile's ``terminal.cwd`` at the folder (where its tools start)."""
        destination = self.target_root / "config.yaml"
        folder = str(self.source_root)
        config = self.load_target_config("project-folder", self.source_root, destination)
        if config is None:
            return
        terminal = config.get("terminal") if isinstance(config.get("terminal"), dict) else {}
        current = str(terminal.get("cwd") or "").strip()
        if current == folder:
            self.record("project-folder", self.source_root, destination, "skipped",
                        "terminal.cwd already points at this folder")
            return
        if current not in ("", ".") and not (self.overwrite or self.fresh):
            self.record("project-folder", self.source_root, destination, "conflict",
                        f"terminal.cwd is already {current}")
            return

        def write() -> None:
            config["terminal"] = {**terminal, "cwd": folder}
            write_config_file(destination, config)

        self.apply("project-folder", self.source_root, f"{destination} terminal.cwd",
                   "Would set terminal.cwd", write)


class ProjectPlan(NamedTuple):
    folder: Path
    profile: str
    home: Path
    exists: bool


def plan_project_profiles(folders: list[Path], profile_home, profiles_root: Path) -> list[ProjectPlan]:
    """One profile per project folder, decided without creating anything.

    ``profile_home(name)`` returns an existing profile's directory or None. A folder reuses the
    profile an earlier import gave it (its ``terminal.cwd`` names the folder); a name already used by
    another folder or another project in this run gets ``-2``, ``-3``, ... so two ``api`` folders
    land in two profiles.
    """
    plans: list[ProjectPlan] = []
    taken: set[str] = set()
    for folder in folders:
        base = profile_name_for(folder)
        for n in range(1, 100):
            name = base if n == 1 else f"{base}-{n}"
            if name in taken:
                continue
            home = profile_home(name)
            if home is None:
                plans.append(ProjectPlan(folder, name, profiles_root / name, False))
                break
            try:
                terminal = load_config_file(home / "config.yaml").get("terminal")
            except ConfigReadError:
                continue
            if isinstance(terminal, dict) and str(terminal.get("cwd") or "") == str(folder):
                plans.append(ProjectPlan(folder, name, home, True))
                break
        else:
            raise RuntimeError(f"No free profile name for {folder}")
        taken.add(plans[-1].profile)
    return plans
