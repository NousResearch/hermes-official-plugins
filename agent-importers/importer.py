"""Import another coding agent's setup (Claude Code, Codex CLI, Cursor) into a Hermes home.

Secrets are NEVER imported: credential files are never read, and MCP env vars with secret-looking
names (KEY, TOKEN, SECRET, PASSWORD, ...) are stripped and reported so the user re-adds them via
``hermes setup`` or config.yaml.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

# Entry delimiter of the Hermes memory store (memories/MEMORY.md, as MemoryStore writes it).
ENTRY_DELIMITER = "\n§\n"
# Memory store budgets: (config key, MemoryStore's own default) per store file. The merge must
# honor the budget the memory tool enforces: against a larger one the imported store arrives
# over its limit and the memory tool refuses every write to it, consolidation included.
_STORE_BUDGETS = {"MEMORY.md": ("memory_char_limit", 2200), "USER.md": ("user_char_limit", 1375)}


def memory_char_limit(target_root: Path, store: str) -> int:
    """The char budget of memory store ``store`` in the profile at ``target_root``: that
    profile's ``memory.<key>`` (the target's config, not the running profile's), else the
    store's default. An unreadable config falls back to the default too: never a larger budget."""
    key, default = _STORE_BUDGETS.get(store, _STORE_BUDGETS["MEMORY.md"])
    try:
        section = load_config_file(target_root / "config.yaml").get("memory")
    except ConfigReadError:
        return default
    value = section.get(key) if isinstance(section, dict) else None
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


SUPPORTED_AGENTS = ("claude-code", "codex", "cursor")
AGENT_DEFAULT_DIRS = {"claude-code": ".claude", "codex": ".codex", "cursor": ".cursor"}
_SKILL_CATEGORY = {"claude-code": "claude-code-imports", "codex": "codex-imports",
                   "cursor": "cursor-imports", "antigravity": "antigravity-imports"}
# Leading YAML frontmatter block (Cursor .mdc rules carry one).
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

# Env var names that look like credentials — never copied into config.yaml.
_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:API[_-]?KEY|APIKEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|"
    r"AUTH|PRIVATE[_-]?KEY|ACCESS[_-]?KEY)(?:_|$)|KEY$", re.IGNORECASE)


def is_secret_key(key: str) -> bool:
    """Return True when an env-var name looks like a credential."""
    return bool(_SECRET_KEY_RE.search(key or ""))


def _is_secret_header(name: str, value: Any) -> bool:
    """Header names use hyphens (``X-Auth-Token``), which the env-var pattern does not split on."""
    return (is_secret_key(name.replace("-", "_")) or "authorization" in name.lower() or "cookie" in name.lower()
            or bool(re.match(r"\s*(?:Bearer|Basic|Token)\s+\S", str(value), re.IGNORECASE)))


# ``$VAR``, ``${VAR}``, ``$(cmd)``, `cmd` and ``%VAR%`` name a credential without holding it.
_REFERENCE_RE = re.compile(r"\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`|\$\{[^}]*\}|\$\w+|%[A-Za-z_]\w*%")
# ``--flag value`` / ``name=value``, ``Name: value`` (a header or JSON field) and curl's ``-u user:password``.
_ASSIGNED_RE = re.compile(r"(?:(--?[A-Za-z][\w-]*)(?:\s+|=)|([A-Za-z_][\w-]*)=)"
                          r"(?=[\"'\\]*([^\s\"'\\;&|()<>\[\]-][^\s\"'\\;&|()<>\[\]]*))")
_FIELD_RE = re.compile(r"([A-Za-z][\w-]*)(?:[\"'\\]+\s*:\s*|:\s+)[\"'\\]*([^\"'\\\n]+)")
_BASIC_USER_RE = re.compile(r"(?:^|\s)(?:-u\s*|--user[ =])[\"']?[^\s:\"'*]+:(?!\*\*\*|\d+\b)[^\s\"']")
# A number, a path or an env var's name is not itself the credential.
_NOT_A_CREDENTIAL_RE = re.compile(r"\d+|[~/.].*|[A-Z]+(?:_[A-Z0-9]+)+")


def has_literal_credential(text: str) -> bool:
    """True when ``text`` (a command line, a URL, an env value) spells out a credential. Core's redactor
    decides by shape; the importer's own name rules add the short values core leaves readable."""
    from agent.redact import redact_sensitive_text
    # References become core's own redaction marker, so masking them again changes nothing.
    text = re.sub(r"[\"'\\]*\*{3}[\"'\\;&|)]+", "*** ", _REFERENCE_RE.sub("***", text))
    text = re.sub(r"(//[^/\s@:]*):?\*{3}\s*@|(//)git@|(?<=ssh:)(//)[\w.-]+@", r"\1\2\3/", text)
    text = re.sub(r"(?<!\S)\+\d{7,15}\b", "", text)  # a phone number: private, but not a credential
    if redact_sensitive_text(text, force=True, redact_url_credentials=True) != text or _BASIC_USER_RE.search(text):
        return True
    named = [(m[1] or m[2], m[3]) for m in _ASSIGNED_RE.finditer(text)
             if not _NOT_A_CREDENTIAL_RE.fullmatch(m[3]) and m[1] != "--key" and m[2] != "key"]
    return any("***" not in value and _is_secret_header(name.lstrip("-"), value)
               for name, value in named + _FIELD_RE.findall(text))


def strip_frontmatter(text: str) -> str:
    """Drop a leading ``---`` YAML frontmatter block. In Cursor rules it holds routing metadata
    (``description``, ``globs``, ``alwaysApply``), not instructions."""
    return _FRONTMATTER_RE.sub("", text or "", count=1)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes"})
_MANAGED_FALSE_VALUES = frozenset({"false", "0", "no", "off", "brew", "homebrew"})


def _umask() -> int:
    current = os.umask(0o077)
    os.umask(current)
    return current


def _read_managed_marker(home: Path) -> bool:
    marker = home / ".managed"
    if not marker.exists():
        return False
    try:
        raw = marker.read_text(encoding="utf-8", errors="replace").strip().lower()
    except OSError:
        return True
    return raw not in _MANAGED_FALSE_VALUES


def _new_memory_file_mode(home: Optional[Path] = None) -> Optional[int]:
    """Owner-only (0o600) for newly created memory stores and snapshots on standard POSIX installs;
    None (preserve process umask) on Windows, in containers / HERMES_SKIP_CHMOD, or on managed
    installs (including named profiles under a managed root, matching hermes-agent#178982)."""
    if os.name != "posix":
        return None
    try:
        from hermes_constants import (
            _container_or_chmod_skipped,
            get_default_hermes_root,
            get_managed_system,
        )
    except ImportError:
        if os.environ.get("HERMES_SKIP_CHMOD", "").strip().lower() in _TRUTHY_ENV_VALUES:
            return None
        if os.environ.get("HERMES_CONTAINER", "").strip().lower() in _TRUTHY_ENV_VALUES:
            return None
        if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
            return None
        env_managed = os.environ.get("HERMES_MANAGED", "").strip().lower()
        if env_managed and env_managed not in _MANAGED_FALSE_VALUES:
            return None
        if home is not None:
            for candidate in (Path(home), *Path(home).parents):
                if _read_managed_marker(candidate):
                    return None
        return 0o600

    if _container_or_chmod_skipped():
        return None
    if get_managed_system() is not None:
        return None
    if get_managed_system(get_default_hermes_root()) is not None:
        return None
    if home is not None:
        home_path = Path(home)
        if get_managed_system(home_path) is not None:
            return None
        if get_managed_system(get_default_hermes_root(home=home_path)) is not None:
            return None
        if home_path.parent.name == "profiles" and get_managed_system(home_path.parent.parent) is not None:
            return None
    return 0o600


def _write_memory_backup(source: Path, backup: Path, *, mode: Optional[int]) -> None:
    """Snapshot *source* into *backup*. On standard installs (*mode* is 0o600), stage via mkstemp +
    fchmod + fsync + replace so the backup has no permissive window and never follows a symlink at
    *backup*; on managed/container installs or Windows (*mode* is None), use umask permissions."""
    data = source.read_bytes()
    if mode is not None and os.name == "posix":
        fd, tmp = tempfile.mkstemp(dir=backup.parent, prefix=".tmp_bak_")
        try:
            with os.fdopen(fd, "wb") as handle:
                if hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), mode)
                else:
                    os.chmod(tmp, mode)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, backup)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    else:
        if backup.is_symlink():
            backup.unlink()
        backup.write_bytes(data)


def atomic_write_text(path: Path, content: str, *, create_mode: Optional[int] = None) -> None:
    """Temp file + fsync + rename in the target's directory; a symlinked target keeps its link.
    An existing file keeps its permission bits; a new one gets ``create_mode`` when supplied,
    otherwise the umask's (mkstemp alone would make it 0600, which breaks shared-volume setups)."""
    target = Path(os.path.realpath(path))
    mode: Optional[int] = None
    if os.name == "posix":
        try:
            mode = target.stat().st_mode & 0o777
        except FileNotFoundError:
            mode = create_mode if create_mode is not None else (0o666 & ~_umask())
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if mode is not None:
                if hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), mode)
                else:
                    os.chmod(tmp, mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class ConfigReadError(RuntimeError):
    """Existing config file present but unreadable/unparseable: the read-modify-write round trip
    must be abandoned, else the merged result would replace real settings with only merged keys."""


def load_config_file(path: Path) -> dict[str, Any]:
    """Read config.yaml for a merge: absent/empty -> ``{}``; unreadable/unparseable/non-mapping ->
    :class:`ConfigReadError` so the caller refuses and leaves the file byte-identical."""
    from hermes_cli.config import require_readable_config_before_write
    try:
        return require_readable_config_before_write(path)
    except RuntimeError as exc:
        raise ConfigReadError(str(exc)) from exc


def write_config_file(path: Path, data: dict[str, Any]) -> None:
    """Comment-preserving atomic write of the whole mapping :func:`load_config_file` returned plus
    the import's changes. A full replace, because ``--overwrite`` deliberately replaces an MCP
    server entry, dropping keys the imported shape lacks."""
    from hermes_cli.config import atomic_config_replace
    atomic_config_replace(path, data)


def extract_markdown_entries(text: str) -> list[str]:
    """Split markdown into memory entries: headings become context prefixes; bullets and
    paragraphs become entries; code blocks and tables are skipped."""
    entries: list[str] = []
    headings: list[tuple[int, str]] = []
    paragraph_lines: list[str] = []

    def add_entry(content: str) -> None:
        prefix = " > ".join([
            h for _, h in headings
            if h and not re.search(r"\b(MEMORY|USER|SOUL|AGENTS|TOOLS|IDENTITY|CLAUDE)\.md\b",
                                   h, re.IGNORECASE)
        ])
        entries.append(f"{prefix}: {content}" if prefix else content)

    def flush_paragraph() -> None:
        block = " ".join(line.strip() for line in paragraph_lines).strip()
        paragraph_lines.clear()
        if block:
            add_entry(block)

    in_code_block = False
    for raw_line in (text or "").splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            flush_paragraph()
            continue
        if in_code_block:
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.*\S)\s*$", stripped)
        if heading_match:
            flush_paragraph()
            level = len(heading_match.group(1))
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, heading_match.group(2).strip()))
            continue
        bullet_match = re.match(r"^\s*(?:[-*]|\d+\.)\s+(.*\S)\s*$", line)
        if bullet_match:
            flush_paragraph()
            add_entry(bullet_match.group(1).strip())
            continue
        if not stripped or (stripped.startswith("|") and stripped.endswith("|")):
            flush_paragraph()  # blank line or table row ends the paragraph
            continue
        paragraph_lines.append(stripped)

    flush_paragraph()
    deduped: list[str] = []
    seen = set()
    for entry in entries:
        normalized = normalize_text(entry)
        if normalized and normalized not in seen:
            seen.add(normalized)
            deduped.append(entry.strip())
    return deduped


def parse_existing_memory_entries(path: Path) -> list[str]:
    """Parse the DESTINATION memory store (``ENTRY_DELIMITER``-split, as ``MemoryStore`` does).
    Do NOT fall back to :func:`extract_markdown_entries`: it drops code blocks/table rows and
    splits bullets, and the merged result overwrites the user's store — the loss is permanent."""
    if not path.exists():
        return []
    return [e.strip() for e in read_text(path).split(ENTRY_DELIMITER) if e.strip()]


def merge_entries(existing: Sequence[str], incoming: Sequence[str],
                  limit: int) -> tuple[list[str], dict[str, int]]:
    merged = list(existing)
    seen = {normalize_text(e) for e in existing if e.strip()}
    stats = {"existing": len(existing), "added": 0, "duplicates": 0, "overflowed": 0}
    current_len = len(ENTRY_DELIMITER.join(merged))
    for entry in incoming:
        normalized = normalize_text(entry)
        if not normalized:
            continue
        if normalized in seen:
            stats["duplicates"] += 1
            continue
        candidate_len = (len(entry) if not merged
                         else current_len + len(ENTRY_DELIMITER) + len(entry))
        if candidate_len > limit:
            stats["overflowed"] += 1
            continue
        merged.append(entry)
        seen.add(normalized)
        current_len = candidate_len
        stats["added"] += 1
    return merged, stats


_BASH_RULE_RE = re.compile(r"^Bash\((?P<inner>.*)\)$")


def claude_rule_to_command_pattern(rule: str) -> Optional[str]:
    """``Bash(npm run test:*)`` -> ``npm run test*`` (Claude ':*' is a prefix match). Bare ``Bash``
    (too broad) and non-Bash rules (Claude-only tools, no allowlist equivalent) return None."""
    m = _BASH_RULE_RE.match((rule or "").strip())
    inner = m.group("inner").strip() if m else ""
    if not inner:
        return None
    return inner[:-2] + "*" if inner.endswith(":*") else inner


# settings.json ``hooks`` event -> Hermes shell-hook event. Each imported entry keeps the Claude name as
# ``event_name`` so a script branching on ``hook_event_name`` still sees ``PreToolUse`` (read by cores with
# the shell-hook ``event_name`` key, NousResearch/hermes-agent#158713; older cores ignore it and send the
# Hermes name, which the report says per hook). Absent on purpose: PreCompact (no
# Hermes event), Notification / PermissionRequest (UI-only), and ``type: "prompt"`` hooks (LLM-judged).
CLAUDE_HOOK_EVENTS: dict[str, str] = {
    "PreToolUse": "pre_tool_call", "PostToolUse": "post_tool_call",
    "UserPromptSubmit": "pre_llm_call", "Stop": "pre_verify",
    "SubagentStart": "subagent_start", "SubagentStop": "subagent_stop",
    "SessionStart": "on_session_start", "SessionEnd": "on_session_finalize",  # on_session_end fires every turn
}
# Claude tool name -> Hermes tool name inside a ``matcher``; ``mcp__<server>__<tool>`` is shared as is.
CLAUDE_TOOL_NAMES: dict[str, str] = {
    "Bash": "terminal", "Read": "read_file", "Write": "write_file", "Edit": "patch", "MultiEdit": "patch",
    "Grep": "search_files", "Glob": "search_files", "Task": "delegate_task", "Agent": "delegate_task",
    "WebFetch": "web_extract", "WebSearch": "web_search", "TodoWrite": "todo_list",
}
_MATCHER_TOKEN_RE = re.compile(r"^[A-Za-z0-9_]+$")
# Whole-word Claude tool names in a regex matcher; an MCP name (with its group) is matched first and kept.
_CLAUDE_TOOL_WORD_RE = re.compile(r"mcp__\w*(?:\([^)]*\))?|\b(?:" + "|".join(map(re.escape, CLAUDE_TOOL_NAMES)) + r")\b")


def claude_hook_matcher(matcher: Any) -> tuple[Optional[str], list[str]]:
    """``"Edit|Write"`` -> (``"patch|write_file"``, []): the Hermes matcher (None = every tool) and the
    plain tool names with no Hermes counterpart (such a matcher alternative can never match)."""
    if not isinstance(matcher, str) or matcher.strip() in ("", "*", ".*"):
        return None, []
    tokens = [t for t in (part.strip() for part in matcher.split("|")) if t]
    # ``a|b`` inside a group is not a list of tool names, so a grouped regex reports none as unknown.
    unmapped = [t for t in tokens if "(" not in matcher and _MATCHER_TOKEN_RE.match(t)
                and t not in CLAUDE_TOOL_NAMES and not t.startswith("mcp__")]
    if all(_MATCHER_TOKEN_RE.match(t) for t in tokens):
        return "|".join(dict.fromkeys(CLAUDE_TOOL_NAMES.get(t, t) for t in tokens)) or None, unmapped
    # A regex is renamed in place: splitting or deduplicating it could cut a group in half.
    return _CLAUDE_TOOL_WORD_RE.sub(lambda m: CLAUDE_TOOL_NAMES.get(m.group(0), m.group(0)), matcher.strip()), unmapped


# Claude Code runs a hook command through a shell; Hermes splits it into argv and expands only a leading ``~``.
_NEEDS_SHELL_RE = re.compile(r"[$`|&;<>(){}*?\[\n]|\s~|^\w+=")


def _hermes_hook_command(command: str) -> str:
    """``command``, wrapped in ``bash -c`` when it relies on shell syntax (POSIX only)."""
    if os.name == "nt" or not _NEEDS_SHELL_RE.search(command):
        return command
    prefix = 'export CLAUDE_PROJECT_DIR="$PWD"; ' if "CLAUDE_PROJECT_DIR" in command else ""
    return "bash -c " + shlex.quote(prefix + command)


# The only Claude events whose ``matcher`` filters on a tool; Hermes honours ``matcher`` only on their
# counterparts, so any other event's matcher (SessionStart ``startup|resume``) cannot be carried over.
_CLAUDE_TOOL_HOOK_EVENTS = frozenset({"PreToolUse", "PostToolUse"})


# How a hook's answer is read differently per event. Core honours exit code 2 for ``pre_tool_call`` only.
_CLAUDE_EVENT_NOTES: dict[str, tuple[str, ...]] = {
    "PreToolUse": ("to block, exit 2 or print {\"decision\": \"block\", \"reason\": \"...\"}; some Hermes versions ignore "
                   "`hookSpecificOutput.permissionDecision` (check with `hermes hooks test pre_tool_call`)",),
    "PostToolUse": ("runs for its side effects only: the agent does not see its output or exit code",),
    "UserPromptSubmit": ("exit code 2 does not block here; print {\"decision\": \"block\", \"reason\": \"...\"}",
                         "plain text output is not added to the chat; print {\"context\": \"...\"}"),
    "Stop": ("runs only on turns that edited files (Hermes pre_verify)",
             "exit code 2 does not keep the agent going; print {\"decision\": \"block\", \"reason\": \"...\"}"),
    "SubagentStop": ("cannot keep a subagent going: Hermes ignores its output and exit code",),
    "SessionStart": ("runs for its side effects only: its output is not added to the chat",),
}


# The Claude events whose script can stop or redirect the agent here (see ``_CLAUDE_EVENT_NOTES``).
_CLAUDE_GATE_EVENTS = frozenset({"PreToolUse", "UserPromptSubmit", "Stop"})


def core_sends_event_name() -> bool:
    """Whether this Hermes reads a hook entry's ``event_name``. Without it (before
    NousResearch/hermes-agent#158713) a script is told ``pre_tool_call``, never ``PreToolUse``."""
    from agent.shell_hooks import iter_configured_hooks
    spec, = iter_configured_hooks({"hooks": {"pre_tool_call": [{"command": "true", "event_name": "PreToolUse"}]}})
    return getattr(spec, "event_name", None) == "PreToolUse"


def _hook_notes(claude_event: str, command: str, unmapped: list[str], dropped: Optional[str],
                event_name_sent: bool) -> list[str]:
    """What the user must know for an imported hook to behave as it did under Claude Code."""
    notes = []
    if not event_name_sent:
        effect = "will not block" if claude_event in _CLAUDE_GATE_EVENTS else "will not act"
        notes.append(f"a script that checks `hook_event_name` for `{claude_event}` {effect} on this Hermes version, "
                     f"which sends `{CLAUDE_HOOK_EVENTS[claude_event]}`; make the script accept both names")
    if claude_event in _CLAUDE_TOOL_HOOK_EVENTS:
        notes.append("stdin `tool_name`/`tool_input` use Hermes tools (`terminal`, `patch`, ...); "
                     "a script that checks for `Bash` or `Edit` never matches")
    if dropped:
        notes.append(f"matcher {dropped!r} dropped: Hermes runs this hook on every {CLAUDE_HOOK_EVENTS[claude_event]}")
    if unmapped:
        notes.append(f"matcher names {', '.join(unmapped)}, which Hermes has no tool for; that part never matches")
    if "CLAUDE_PROJECT_DIR" in command:
        notes.append("$CLAUDE_PROJECT_DIR is the folder Hermes runs in, which may not be your project; "
                     "use an absolute path if the script is not found")
    if os.name == "nt" and _NEEDS_SHELL_RE.search(command):
        notes.append("uses shell syntax, which Hermes does not run through a shell on Windows; "
                     "put it in a script and call that")
    return notes + list(_CLAUDE_EVENT_NOTES.get(claude_event, ()))


def detect_agents() -> list[str]:
    """Return the list of supported agents whose default dirs exist."""
    return [a for a in SUPPORTED_AGENTS if (Path.home() / AGENT_DEFAULT_DIRS[a]).is_dir()]


def sanitize_mcp_env(env: Any) -> tuple[dict[str, str], list[str]]:
    """Split an MCP server env dict into (kept, stripped-secret-names)."""
    if not isinstance(env, dict):
        return {}, []
    kept = {str(k): v for k, v in env.items()
            if not is_secret_key(str(k)) and not has_literal_credential(str(v))}
    return kept, [str(k) for k in env if str(k) not in kept]


def _translate_mcp_server(name: str, srv: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Map one Claude/Codex MCP server entry to Hermes shape; returns (server, stripped secret paths)."""
    hermes_srv: dict[str, Any] = {}
    stripped: list[str] = []
    if srv.get("command"):
        hermes_srv["command"] = srv["command"]
        if srv.get("args"):
            hermes_srv["args"] = srv["args"]
        env_kept, env_stripped = sanitize_mcp_env(srv.get("env"))
        if env_kept:
            hermes_srv["env"] = env_kept
        stripped.extend(f"mcp_servers.{name}.env.{k}" for k in env_stripped)
        if srv.get("cwd"):
            hermes_srv["cwd"] = srv["cwd"]
    if srv.get("url"):
        hermes_srv["url"] = srv["url"]
        headers = srv.get("headers")
        if isinstance(headers, dict):
            kept_headers = {k: v for k, v in headers.items() if not _is_secret_header(str(k), v)}
            if kept_headers:
                hermes_srv["headers"] = kept_headers
            stripped.extend(f"mcp_servers.{name}.headers.{k}" for k in headers if k not in kept_headers)
    return hermes_srv, stripped


def cursor_rule_files(rules_dir: Path) -> list[Path]:
    """Cursor User Rules: ``rules/**/*.md`` and ``*.mdc``."""
    return sorted(p for p in rules_dir.rglob("*") if p.is_file() and p.suffix in (".md", ".mdc"))


def nested_skill_dirs(source_root: Path) -> list[Path]:
    """Folders holding a ``SKILL.md`` at any depth below ``source_root``; a ``SKILL.md`` inside
    another skill's folder belongs to that skill, not a new one. Symlinked folders are followed
    (a skill shared from another agent's tree is linked in), each real folder once."""
    found: list[Path] = []
    seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(source_root, followlinks=True):
        real = os.path.realpath(dirpath)
        folder = Path(dirpath)
        if real in seen:
            dirnames.clear()
            continue
        seen.add(real)
        dirnames.sort()
        if folder != source_root and "SKILL.md" in filenames:
            found.append(folder)
            dirnames.clear()  # the rest of this tree belongs to the skill
    return sorted(found)


class AgentImporter:
    """Detect/parse/map/apply importer for one agent source tree. ``execute=False`` runs the full
    plan without touching disk; every item is recorded as imported/skipped/conflict/error."""

    def __init__(self, agent: str, source_root: Path, target_root: Path,
                 execute: bool = False, overwrite: bool = False,
                 sync_skills: Mapping[str, Optional[str]] | Sequence[str] = ()) -> None:
        if agent not in _SKILL_CATEGORY:  # SUPPORTED_AGENTS plus subclassed sources (antigravity)
            raise ValueError(f"Unsupported agent: {agent!r}")
        self.agent = agent
        self.source_root = Path(source_root)
        self.target_root = Path(target_root)
        self.execute = execute
        self.overwrite = overwrite
        # Skills a previous import-agent run copied (from the sync manifest), name → digest of the copy
        # it wrote (None = pre-digest manifest, trusted). --sync refreshes a destination in place only
        # while it still matches that digest; a locally edited copy keeps conflict semantics.
        self.sync_skills: dict[str, Optional[str]] = (dict(sync_skills) if isinstance(sync_skills, Mapping)
                                                       else {name: None for name in sync_skills})
        self.items: list[dict[str, Any]] = []
        self.stripped_secrets: list[str] = []

    def record(self, kind: str, source, destination, status: str,
               reason: str = "", **details) -> None:
        self.items.append({"kind": kind, "source": str(source) if source else None,
                           "destination": str(destination) if destination else None,
                           "status": status, "reason": reason, **details})

    def load_target_config(self, kind: str, source,
                           destination: Path) -> Optional[dict[str, Any]]:
        """Read the destination config.yaml, or record a refusal and return None. Runs in dry-run
        too: ``--dry-run`` must report the refusal, not preview an ``imported`` that destroys it."""
        try:
            return load_config_file(destination)
        except ConfigReadError as exc:
            self.record(kind, source, destination, "error", str(exc))
            return None

    def apply(self, kind: str, source, destination, would: str, action,
              details: Optional[dict[str, Any]] = None) -> None:
        """Record ``imported`` (reason ``would`` in dry-run); in execute mode run ``action`` first.
        ``action`` may add keys to ``details`` (shared by reference) and returns an error string
        (recorded as ``error``) or None."""
        details = details or {}
        error = action() if self.execute else None
        self.record(kind, source, destination, "error" if error else "imported",
                    error or ("" if self.execute else would), **details)

    def build_report(self) -> dict[str, Any]:
        summary = {"imported": 0, "skipped": 0, "conflict": 0, "error": 0}
        for item in self.items:
            summary[item["status"]] = summary.get(item["status"], 0) + 1
        report: dict[str, Any] = {"agent": self.agent, "source": str(self.source_root),
                                  "target": str(self.target_root), "dry_run": not self.execute,
                                  "items": self.items, "summary": summary}
        if self.stripped_secrets:
            report["stripped_secrets"] = sorted(set(self.stripped_secrets))
        return report

    def run(self) -> dict[str, Any]:
        if not self.source_root.is_dir():
            self.record("source", self.source_root, None, "error",
                        "Source directory does not exist")
        else:
            {"claude-code": self._run_claude_code, "codex": self._run_codex,
             "cursor": self._run_cursor}[self.agent]()
        return self.build_report()

    def _run_claude_code(self) -> None:
        settings = self._load_source_mapping(
            "settings", self.source_root / "settings.json", json.loads, self._JSON_ERRORS,
            record_missing=True, non_mapping_error="settings.json is not a JSON object")
        self.import_context_file(self.source_root / "CLAUDE.md", "claude-md")
        self._import_permission_rules(settings, "allow")
        self._import_permission_rules(settings, "deny")
        self._import_hooks(settings)
        # mcpServers: ~/.claude.json (preferred; lives NEXT TO ~/.claude/) then settings.json
        claude_json = self._load_source_mapping(
            "mcp-servers", self.source_root.parent / ".claude.json", json.loads, self._JSON_ERRORS)
        servers: dict[str, Any] = {}
        for source in (claude_json.get("mcpServers"), settings.get("mcpServers")):
            if isinstance(source, dict):
                for name, srv in source.items():
                    servers.setdefault(name, srv)
        self.import_mcp_servers(servers, kind="mcp-servers")
        self.import_skills(self.source_root / "skills")
        commands_dir = self.source_root / "commands"
        if commands_dir.is_dir() and any(commands_dir.glob("*.md")):
            self.record("slash-commands", commands_dir, None, "skipped",
                        "Claude slash commands have no direct Hermes equivalent — "
                        "consider converting them into skills")

    def _run_codex(self) -> None:
        config = self._load_source_mapping("config", self.source_root / "config.toml",
                                           tomllib.loads, Exception, record_missing=True)
        self.import_context_file(self.source_root / "AGENTS.md", "agents-md")
        mcp = config.get("mcp_servers")
        if isinstance(mcp, dict):
            for server in mcp.values():
                if isinstance(server, dict) and "http_headers" in server:
                    # Route Codex static headers through the shared secret filter.
                    server["headers"] = server["http_headers"]
        self.import_mcp_servers(mcp if isinstance(mcp, dict) else {}, kind="mcp-servers")
        memories_dir = self.source_root / "memories"
        self._import_markdown_files(
            "memories", memories_dir,
            sorted(memories_dir.glob("*.md")) if memories_dir.is_dir() else None,
            "No memories directory found")
        self.import_skills(self.source_root / "skills")

    def _run_cursor(self) -> None:
        self.import_context_file(self.source_root / "AGENTS.md", "agents-md")
        rules_dir = self.source_root / "rules"
        self._import_markdown_files(
            "rules", rules_dir, cursor_rule_files(rules_dir) if rules_dir.is_dir() else None,
            "No rules directory found", strip_meta=True)
        mcp = self._load_source_mapping(
            "mcp-servers", self.source_root / "mcp.json", json.loads, self._JSON_ERRORS).get("mcpServers")
        self.import_mcp_servers(mcp if isinstance(mcp, dict) else {}, kind="mcp-servers")
        self.import_skills(self.source_root / "skills", recursive=True)

    _JSON_ERRORS = (json.JSONDecodeError, OSError)

    def _load_source_mapping(self, kind: str, path: Path, parse, errors, *,
                             record_missing: bool = False,
                             non_mapping_error: str = "") -> dict[str, Any]:
        """Parse ``path`` into a mapping; problems become per-item error records and ``{}``."""
        if not path.exists():
            if record_missing:
                self.record(kind, None, None, "skipped", f"No {path.name} found")
            return {}
        try:
            data = parse(read_text(path))
        except errors as exc:
            self.record(kind, path, None, "error", f"Could not parse {path.name}: {exc}")
            return {}
        if isinstance(data, dict):
            return data
        if non_mapping_error:
            self.record(kind, path, None, "error", non_mapping_error)
        return {}

    def import_context_file(self, source: Path, kind: str) -> None:
        """CLAUDE.md / AGENTS.md → memory entries in memories/MEMORY.md."""
        self._import_markdown_files(kind, source, [source] if source.exists() else None,
                                    f"No {source.name} found", single_file=True)

    def _import_markdown_files(self, kind: str, source: Path, files: Optional[list[Path]],
                               missing_reason: str, single_file: bool = False,
                               strip_meta: bool = False) -> None:
        """Extract entries from ``files`` (None = source missing) and merge into memories/MEMORY.md.
        An unreadable file records an error; a directory import then still reports "no entries"
        when nothing was extracted, while a single-file import stops at the error. ``strip_meta``
        drops a leading frontmatter block first (Cursor rules)."""
        destination = self.target_root / "memories" / "MEMORY.md"
        if files is None:
            self.record(kind, None, destination, "skipped", missing_reason)
            return
        incoming: list[str] = []
        failed = False
        for md_file in files:
            try:
                text = read_text(md_file)
                incoming.extend(extract_markdown_entries(strip_frontmatter(text) if strip_meta else text))
            except OSError as exc:
                failed = True
                self.record(kind, md_file, destination, "error", f"Could not read file: {exc}")
        if not incoming:
            if not (failed and single_file):
                self.record(kind, source, destination, "skipped", "No importable entries found")
            return
        self.merge_memory_entries(kind, source, destination, incoming)

    def merge_memory_entries(self, kind: str, source, destination: Path,
                             incoming: Sequence[str]) -> None:
        """Merge ``incoming`` entries into the memory store file ``destination`` (deduplicated,
        within the char budget), backing the old file up first."""
        existing = parse_existing_memory_entries(destination)
        limit = memory_char_limit(self.target_root, destination.name)
        merged, stats = merge_entries(existing, incoming, limit)
        details = {"existing_entries": stats["existing"], "added_entries": stats["added"],
                   "duplicate_entries": stats["duplicates"],
                   "overflowed_entries": stats["overflowed"]}
        if stats["overflowed"]:  # left out, never dropped silently
            self.record(kind, source, destination, "skipped",
                        f"{stats['overflowed']} entry(ies) did not fit {destination.name}'s "
                        f"{limit:,}-char budget; raise it in config.yaml memory: or trim the store")
        if stats["added"] == 0:
            self.record(kind, source, destination, "skipped", "No new entries to import", **details)
            return

        def write() -> Optional[str]:
            # Snapshot first (``<name>.bak.<unix_ts>``, as MemoryStore does); never rewrite the
            # store when the safety net failed.
            step = "create directory for"
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                memory_mode = _new_memory_file_mode(self.target_root)
                step = "back up existing"
                if destination.exists():
                    backup = destination.with_suffix(f"{destination.suffix}.bak.{int(time.time())}")
                    _write_memory_backup(destination, backup, mode=memory_mode)
                    details["backup"] = str(backup)
                step = "write merged"
                atomic_write_text(
                    destination,
                    ENTRY_DELIMITER.join(merged) + ("\n" if merged else ""),
                    create_mode=memory_mode,
                )
            except OSError as exc:
                return f"Could not {step} memory file: {exc}"
            return None

        self.apply(kind, source, destination, "Would merge entries", write, details)

    # (settings key, item kind, config path, dry-run tracks unmapped rules)
    _PERMISSION_RULES = {
        "allow": ("command-allowlist", ("command_allowlist",), True),
        "deny": ("command-denylist", ("approvals", "deny"), False)}

    def _import_permission_rules(self, settings: dict[str, Any], key: str) -> None:
        """settings.json permissions.allow/deny → config.yaml command_allowlist / approvals.deny."""
        kind, config_path, track_unmapped = self._PERMISSION_RULES[key]
        label = f"settings.json permissions.{key}"
        destination = self.target_root / "config.yaml"
        permissions = settings.get("permissions")
        rules = permissions.get(key) if isinstance(permissions, dict) else None
        if not isinstance(rules, list) or not rules:
            self.record(kind, None, destination, "skipped", f"No permissions.{key} rules found")
            return
        safe_rules = [r for r in rules if not (isinstance(r, str) and has_literal_credential(r))]
        if len(safe_rules) < len(rules):
            self.record(kind, label, None, "skipped", f"{len(rules) - len(safe_rules)} permissions.{key} rule(s) "
                        "spell out a credential, so they were not imported")
        mapped = [(r, claude_rule_to_command_pattern(r)) for r in safe_rules if isinstance(r, str)]
        patterns = sorted(dict.fromkeys(p for _, p in mapped if p))
        skipped_rules = [r for r, p in mapped if not p]
        unmapped: dict[str, Any] = {"unmapped_rules": skipped_rules} if track_unmapped else {}
        if not patterns:
            self.record(kind, None, destination, "skipped",
                        f"No Bash(...) {key} rules to import", **unmapped)
            return
        if not skipped_rules:
            unmapped = {}
        config = self.load_target_config(kind, label, destination)
        if config is None:
            return
        # Walk to the list's parent mapping, materializing missing/invalid levels.
        parent: dict[str, Any] = config
        for part in config_path[:-1]:
            child = parent.get(part)
            parent[part] = parent = child if isinstance(child, dict) else {}
        current = parent.get(config_path[-1], [])
        current = current if isinstance(current, list) else []
        merged = sorted(dict.fromkeys(list(current) + patterns))
        added = [p for p in merged if p not in current]
        if not added:
            self.record(kind, label, destination, "skipped", "All patterns already present")
            return

        def write() -> Optional[str]:
            parent[config_path[-1]] = merged
            try:
                write_config_file(destination, config)
            except OSError as exc:
                return f"Could not write {destination}: {exc}"
            return None

        self.apply(kind, label, destination, "Would merge patterns", write,
                   {"added_patterns": added, **unmapped})

    def _import_hooks(self, settings: dict[str, Any]) -> None:
        """settings.json ``hooks`` -> config.yaml ``hooks:`` shell-hook entries (command hooks only).
        Never touches the shell-hook consent allowlist: nothing imported runs until the user approves it."""
        kind, destination = "hooks", self.target_root / "config.yaml"
        hooks = settings.get("hooks")
        if not isinstance(hooks, dict) or not hooks:
            self.record(kind, None, destination, "skipped", "No hooks found")
            return
        config = self.load_target_config(kind, "settings.json hooks", destination)
        if config is None:
            return
        raw_block = config.get("hooks")
        block: dict[str, Any] = raw_block if isinstance(raw_block, dict) else {}
        added: list[tuple[str, dict[str, Any]]] = []
        pending: list[tuple[str, str, list[str]]] = []
        event_name_sent = core_sends_event_name()
        for claude_event, groups in hooks.items():
            event = CLAUDE_HOOK_EVENTS.get(str(claude_event))
            if event is None:
                self.record(kind, f"hooks.{claude_event}", None, "skipped", f"{claude_event} has no Hermes hook event")
                continue
            present = [e for e in block.get(event) or [] if isinstance(e, dict)]
            for group in groups if isinstance(groups, list) else []:
                if not isinstance(group, dict):
                    continue
                matcher, unmapped = claude_hook_matcher(group.get("matcher"))
                dropped = None
                if matcher and str(claude_event) not in _CLAUDE_TOOL_HOOK_EVENTS:
                    dropped, matcher, unmapped = str(group.get("matcher")), None, []
                for hook in group.get("hooks") or []:
                    if not isinstance(hook, dict):
                        continue
                    command = hook.get("command")
                    if isinstance(command, str) and has_literal_credential(command):
                        where = f"hooks.{claude_event}[{group.get('matcher') or '*'}]"
                        self.record(kind, where, None, "skipped",
                                    f"{where}: the command spells out a credential, so it was not imported; "
                                    "read it from an environment variable or a script instead, then import again")
                        continue
                    source = f"hooks.{claude_event}[{group.get('matcher') or '*'}] {command or hook.get('type')}"
                    if hook.get("type", "command") != "command" or not isinstance(command, str) or not command.strip():
                        self.record(kind, source, None, "skipped",
                                    f"{hook.get('type')!r} hooks are not shell commands; Hermes shell hooks run commands only")
                        continue
                    entry: dict[str, Any] = {"command": _hermes_hook_command(command.strip()), "event_name": str(claude_event)}
                    if matcher:
                        entry["matcher"] = matcher
                    if isinstance(hook.get("timeout"), (int, float)) and hook["timeout"] > 0:
                        entry["timeout"] = int(hook["timeout"])
                    # Identity within an event is (command, matcher): core registers each (event, matcher,
                    # command) once, and consent keys on (event, command).
                    same = [e for e in present + [e for ev, e in added if ev == event]
                            if (e.get("command"), e.get("matcher")) == (entry["command"], entry.get("matcher"))]
                    if same:
                        self.record(kind, source, f"config.yaml hooks.{event}", "skipped", "Hook already present")
                        continue
                    added.append((event, entry))
                    pending.append((source, event, _hook_notes(str(claude_event), command, unmapped, dropped,
                                                                event_name_sent)))
        error = ""
        if added and self.execute:
            for event, entry in added:
                block[event] = [*(block.get(event) if isinstance(block.get(event), list) else []), entry]
            config["hooks"] = block
            try:
                write_config_file(destination, config)
            except OSError as exc:
                error = f"Could not write {destination}: {exc}"
        planned = "" if self.execute else "Would add shell hook (consent prompt on first use)"
        for source, event, notes in pending:
            self.record(kind, source, f"config.yaml hooks.{event}", "error" if error else "imported",
                        error or planned, notes=notes)

    def import_mcp_servers(self, servers: dict[str, Any], kind: str) -> None:
        """mcpServers / [mcp_servers.*] → config.yaml mcp_servers."""
        destination = self.target_root / "config.yaml"
        if not servers:
            self.record(kind, None, destination, "skipped", "No MCP servers found")
            return
        config = self.load_target_config(kind, None, destination)
        if config is None:
            return
        existing = config.get("mcp_servers")
        existing = existing if isinstance(existing, dict) else {}
        pending = []
        for name, srv in servers.items():
            if not isinstance(srv, dict):
                self.record(kind, name, None, "skipped", "Server entry is not a mapping")
                continue
            if name in existing and not self.overwrite:
                self.record(kind, name, f"mcp_servers.{name}", "conflict",
                            "MCP server already exists in Hermes config")
                continue
            args = srv.get("args") if isinstance(srv.get("args"), list) else []
            command = shlex.join(str(part) for part in (srv.get("command") or "", *args))
            leaks = [label for label, text in (("command or args", command), ("url", str(srv.get("url") or "")))
                     if has_literal_credential(text)]
            if leaks:
                self.record(kind, name, None, "skipped",
                            f"{name}: its {' and '.join(leaks)} spell out a credential, so it was not imported; "
                            "add it by hand with ${VAR} and the value in .env")
                continue
            hermes_srv, stripped = _translate_mcp_server(name, srv)
            self.stripped_secrets.extend(stripped)
            if not hermes_srv:
                self.record(kind, name, None, "skipped", "Server has neither a command nor a url")
                continue
            existing[name] = hermes_srv
            pending.append(name)
        error = ""
        if pending and self.execute:
            config["mcp_servers"] = existing
            try:
                write_config_file(destination, config)
            except OSError as exc:
                error = f"Could not write {destination}: {exc}"
        for name in pending:
            self.record(kind, name, f"config.yaml mcp_servers.{name}",
                        "error" if error else "imported", error)

    def import_skills(self, source_root: Path, recursive: bool = False) -> None:
        """skills/<name>/SKILL.md dirs → HERMES_HOME/skills/<category>/<name>.

        ``recursive`` (Cursor) also finds skills in category folders (``skills/shipping/land-it``):
        a skill is the folder holding ``SKILL.md``, so it imports flat as ``<category>/land-it``
        and a second skill of the same name in another folder is a conflict."""
        destination_root = self.target_root / "skills" / _SKILL_CATEGORY[self.agent]
        if not source_root.is_dir():
            self.record("skills", None, destination_root, "skipped", "No skills directory found")
            return
        skill_dirs = (nested_skill_dirs(source_root) if recursive else
                      [p for p in sorted(source_root.iterdir()) if p.is_dir() and (p / "SKILL.md").exists()])
        if not skill_dirs:
            self.record("skills", source_root, destination_root, "skipped",
                        "No skills with SKILL.md found")
            return
        from .sync import skill_tree_digest
        planned: set[str] = set()
        for skill_dir in skill_dirs:
            destination = destination_root / skill_dir.name
            if skill_dir.name in planned:
                self.record("skill", skill_dir, destination, "conflict",
                            "Duplicate skill name in source tree — already imported from another folder")
                continue
            planned.add(skill_dir.name)
            if destination.exists() and not self.overwrite:
                if skill_dir.name not in self.sync_skills:
                    self.record("skill", skill_dir, destination, "conflict", "Destination skill already exists")
                    continue
                expected = self.sync_skills[skill_dir.name]
                if expected is not None and skill_tree_digest(destination) != expected:
                    self.record("skill", skill_dir, destination, "conflict",
                                "Imported skill was modified locally — not refreshed")
                    continue

            if not destination.exists():
                # A re-import must not recreate a name the tree already holds under another
                # category; only a byte-identical twin is the same skill, so only that one skips.
                twins = [t for t in sorted(destination_root.parent.glob(f"*/{skill_dir.name}"))
                         if (t / "SKILL.md").is_file()]
                digest = skill_tree_digest(skill_dir) if twins else None
                same = next((t for t in twins if skill_tree_digest(t) == digest), None)
                if same:
                    self.record("skill", skill_dir, destination, "skipped",
                                f"Already imported under {same.parent.name}")
                    continue
                # Skills are looked up by name, so a second same-named copy makes the name ambiguous:
                # report it like any other conflict, and only --overwrite writes it.
                if twins and not self.overwrite:
                    self.record("skill", skill_dir, destination, "conflict",
                                f"Name already exists under {twins[0].parent.name} with different content")
                    continue

            def copy(skill_dir=skill_dir, destination=destination) -> str | None:
                # Stage beside the destination and swap only after a complete copy: the old code
                # deleted the installed skill first, so a failed copytree (disk full, unreadable
                # source) destroyed a working skill and aborted the whole import.
                staging = destination.with_name(f".{destination.name}.importing")
                previous = destination.with_name(f".{destination.name}.previous")
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.rmtree(staging, ignore_errors=True)
                    shutil.copytree(skill_dir, staging)
                    if destination.exists():
                        shutil.rmtree(previous, ignore_errors=True)
                        destination.replace(previous)
                    staging.replace(destination)
                except OSError as exc:
                    shutil.rmtree(staging, ignore_errors=True)
                    if previous.exists() and not destination.exists():
                        previous.replace(destination)
                    return f"Could not copy skill directory: {exc}"
                shutil.rmtree(previous, ignore_errors=True)
                return None

            self.apply("skill", skill_dir, destination, "Would copy skill directory", copy)
