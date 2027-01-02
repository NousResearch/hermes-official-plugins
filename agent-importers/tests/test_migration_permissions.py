"""Regression tests for owner-only (0600) permissions on migrated .env, memory stores, and backups.

Covers NousResearch/hermes-official-plugins#1517 and alignment with the core container / managed
install sharing policy (NousResearch/hermes-agent#178982).
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import stat
import sys
from pathlib import Path

import pytest

from agent_importers_plugin.importer import AgentImporter, atomic_write_text

SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "openclaw-migration"
    / "scripts"
    / "openclaw_to_hermes.py"
)

_POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt",
    reason="POSIX file permission bits are not enforced on Windows",
)


def _load_openclaw_module():
    spec = importlib.util.spec_from_file_location("openclaw_to_hermes_perms", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@contextlib.contextmanager
def _umask(mask: int):
    old = os.umask(mask)
    try:
        yield
    finally:
        os.umask(old)


@pytest.fixture()
def standard_env(monkeypatch):
    """Ensure tests run as a non-container, non-managed install unless overridden."""
    for var in ("HERMES_MANAGED", "HERMES_CONTAINER", "HERMES_SKIP_CHMOD"):
        monkeypatch.delenv(var, raising=False)
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "_detect_container", lambda: False)


# ───────────────────────────────────────────────────────────────────────
# openclaw_to_hermes.py: .env
# ───────────────────────────────────────────────────────────────────────

@_POSIX_ONLY
def test_save_env_file_creates_owner_only_0600(tmp_path: Path, standard_env):
    mod = _load_openclaw_module()
    env_path = tmp_path / ".env"

    with _umask(0o022):
        mod.save_env_file(env_path, {"OPENAI_API_KEY": "fixture-key"})

    assert _mode(env_path) == 0o600
    assert mod.parse_env_file(env_path) == {"OPENAI_API_KEY": "fixture-key"}


@_POSIX_ONLY
def test_save_env_file_tightens_existing_permissive_file_and_preserves_symlink(
    tmp_path: Path, standard_env
):
    mod = _load_openclaw_module()

    # Existing loose regular file is tightened to 0600.
    regular = tmp_path / "regular.env"
    regular.write_text("OLD=1\n", encoding="utf-8")
    os.chmod(regular, 0o644)
    mod.save_env_file(regular, {"OLD": "1", "NEW": "2"})
    assert _mode(regular) == 0o600

    # Symlinked .env keeps the symlink intact and tightens the real target.
    real_env = tmp_path / "real.env"
    real_env.write_text("EXISTING=1\n", encoding="utf-8")
    os.chmod(real_env, 0o644)
    link_env = tmp_path / ".env"
    link_env.symlink_to(real_env)

    mod.save_env_file(link_env, {"EXISTING": "1", "ADDED": "2"})
    assert link_env.is_symlink()
    assert _mode(real_env) == 0o600
    assert mod.parse_env_file(real_env) == {"EXISTING": "1", "ADDED": "2"}


@_POSIX_ONLY
def test_save_env_file_respects_skip_chmod_but_keeps_0600_on_managed_install(
    tmp_path: Path, monkeypatch, standard_env
):
    mod = _load_openclaw_module()

    # Managed install (NixOS .managed) still keeps .env at 0600 because it holds secrets.
    managed_home = tmp_path / "managed"
    managed_home.mkdir()
    (managed_home / ".managed").write_text("nixos\n", encoding="utf-8")
    with _umask(0o022):
        mod.save_env_file(managed_home / ".env", {"SECRET": "value"})
    assert _mode(managed_home / ".env") == 0o600

    # HERMES_SKIP_CHMOD=1 (or container) preserves process umask.
    monkeypatch.setenv("HERMES_SKIP_CHMOD", "1")
    skip_home = tmp_path / "container"
    skip_home.mkdir()
    with _umask(0o022):
        mod.save_env_file(skip_home / ".env", {"SECRET": "value"})
    assert _mode(skip_home / ".env") == 0o644


# ───────────────────────────────────────────────────────────────────────
# openclaw_to_hermes.py: MEMORY.md / USER.md / daily-memory / overflow
# ───────────────────────────────────────────────────────────────────────

@_POSIX_ONLY
def test_openclaw_migrate_memory_user_daily_and_overflow_owner_only(
    tmp_path: Path, standard_env
):
    mod = _load_openclaw_module()
    source = tmp_path / ".openclaw"
    (source / "workspace" / "memory").mkdir(parents=True)
    (source / "openclaw.json").write_text("{}", encoding="utf-8")
    (source / "workspace" / "MEMORY.md").write_text(
        "# Memory\n\n- Prefers concise answers\n- " + ("x" * 2500) + "\n",
        encoding="utf-8",
    )
    (source / "workspace" / "USER.md").write_text(
        "# User\n\n- Timezone: UTC\n",
        encoding="utf-8",
    )
    (source / "workspace" / "memory" / "2026-04-01.md").write_text(
        "- Daily note from April\n",
        encoding="utf-8",
    )

    target = tmp_path / "hermes-target"
    output = tmp_path / "migration-out"
    with _umask(0o022):
        migrator = mod.Migrator(
            source_root=source,
            target_root=target,
            execute=True,
            workspace_target=None,
            overwrite=False,
            migrate_secrets=False,
            output_dir=output,
            selected_options={"memory", "user-profile", "daily-memory"},
        )
        migrator.migrate()

    memory_path = target / "memories" / "MEMORY.md"
    user_path = target / "memories" / "USER.md"
    overflow_path = output / "overflow" / "memory_overflow.txt"

    assert _mode(memory_path) == 0o600
    assert _mode(user_path) == 0o600
    assert overflow_path.exists()
    assert _mode(overflow_path) == 0o600
    assert "Daily note from April" in memory_path.read_text(encoding="utf-8")


@_POSIX_ONLY
def test_openclaw_migrate_memory_respects_managed_named_profile_and_skip_chmod(
    tmp_path: Path, monkeypatch, standard_env
):
    mod = _load_openclaw_module()
    source = tmp_path / ".openclaw"
    (source / "workspace").mkdir(parents=True)
    (source / "openclaw.json").write_text("{}", encoding="utf-8")
    (source / "workspace" / "MEMORY.md").write_text("# Memory\n\n- Keep umask\n", encoding="utf-8")
    (source / "workspace" / "USER.md").write_text("# User\n\n- Profile note\n", encoding="utf-8")

    # 1) Direct managed target home (.managed marker)
    managed_root = tmp_path / "nixos-hermes"
    managed_root.mkdir()
    (managed_root / ".managed").write_text("nixos\n", encoding="utf-8")
    with _umask(0o022):
        mod.Migrator(
            source_root=source,
            target_root=managed_root,
            execute=True,
            workspace_target=None,
            overwrite=False,
            migrate_secrets=False,
            output_dir=None,
            selected_options={"memory", "user-profile"},
        ).migrate()
    assert _mode(managed_root / "memories" / "MEMORY.md") == 0o644
    assert _mode(managed_root / "memories" / "USER.md") == 0o644

    # 2) Named profile under a managed root (<root>/profiles/work)
    named_profile = managed_root / "profiles" / "work"
    named_profile.mkdir(parents=True)
    with _umask(0o022):
        mod.Migrator(
            source_root=source,
            target_root=named_profile,
            execute=True,
            workspace_target=None,
            overwrite=False,
            migrate_secrets=False,
            output_dir=None,
            selected_options={"memory"},
        ).migrate()
    assert _mode(named_profile / "memories" / "MEMORY.md") == 0o644

    # 3) HERMES_SKIP_CHMOD=1 on an unmanaged target
    monkeypatch.setenv("HERMES_SKIP_CHMOD", "1")
    container_target = tmp_path / "container-hermes"
    container_target.mkdir()
    with _umask(0o022):
        mod.Migrator(
            source_root=source,
            target_root=container_target,
            execute=True,
            workspace_target=None,
            overwrite=False,
            migrate_secrets=False,
            output_dir=None,
            selected_options={"memory"},
        ).migrate()
    assert _mode(container_target / "memories" / "MEMORY.md") == 0o644


@_POSIX_ONLY
def test_openclaw_standalone_fallback_without_hermes_constants(
    tmp_path: Path, monkeypatch, standard_env
):
    """When run outside Hermes (hermes_constants unavailable), fallback checks still enforce
    0600 on standard installs and honor HERMES_SKIP_CHMOD and ancestor .managed markers."""
    mod = _load_openclaw_module()
    monkeypatch.setitem(sys.modules, "hermes_constants", None)

    # Avoid real container markers on host interfering with fallback tests.
    orig_exists = Path.exists

    def _no_container_marker(self: Path) -> bool:
        if str(self) in ("/.dockerenv", "/run/.containerenv"):
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", _no_container_marker)

    # Standard standalone install: .env and MEMORY.md both 0600.
    std_target = tmp_path / "std"
    with _umask(0o022):
        mod.save_env_file(std_target / ".env", {"K": "V"})
        mod._atomic_write_text(
            std_target / "memories" / "MEMORY.md",
            "entry\n",
            create_mode=mod._new_memory_file_mode(std_target),
        )
    assert _mode(std_target / ".env") == 0o600
    assert _mode(std_target / "memories" / "MEMORY.md") == 0o600

    # Managed ancestor (.managed): memory keeps umask, .env stays 0600.
    managed_root = tmp_path / "managed_standalone"
    profile_target = managed_root / "profiles" / "dev"
    profile_target.mkdir(parents=True)
    (managed_root / ".managed").write_text("nixos\n", encoding="utf-8")
    with _umask(0o022):
        mod.save_env_file(profile_target / ".env", {"K": "V"})
        mod._atomic_write_text(
            profile_target / "memories" / "MEMORY.md",
            "entry\n",
            create_mode=mod._new_memory_file_mode(profile_target),
        )
    assert _mode(profile_target / ".env") == 0o600
    assert _mode(profile_target / "memories" / "MEMORY.md") == 0o644

    # HERMES_SKIP_CHMOD=true: both .env and MEMORY.md keep umask.
    monkeypatch.setenv("HERMES_SKIP_CHMOD", "true")
    skip_target = tmp_path / "skip_standalone"
    with _umask(0o022):
        mod.save_env_file(skip_target / ".env", {"K": "V"})
        mod._atomic_write_text(
            skip_target / "memories" / "MEMORY.md",
            "entry\n",
            create_mode=mod._new_memory_file_mode(skip_target),
        )
    assert _mode(skip_target / ".env") == 0o644
    assert _mode(skip_target / "memories" / "MEMORY.md") == 0o644


# ───────────────────────────────────────────────────────────────────────
# openclaw_to_hermes.py: backup_existing()
# ───────────────────────────────────────────────────────────────────────

@_POSIX_ONLY
def test_backup_existing_tightens_sensitive_files_and_does_not_follow_dest_symlink(
    tmp_path: Path, monkeypatch, standard_env
):
    mod = _load_openclaw_module()
    target = tmp_path / "hermes-home"
    (target / "memories").mkdir(parents=True)
    backup_root = tmp_path / "backups"

    env_file = target / ".env"
    mem_file = target / "memories" / "MEMORY.md"
    user_file = target / "memories" / "USER.md"
    plain_file = target / "README.txt"

    for f, content in (
        (env_file, "API_KEY=secret\n"),
        (mem_file, "private memory\n"),
        (user_file, "private user profile\n"),
        (plain_file, "public notes\n"),
    ):
        f.write_text(content, encoding="utf-8")
        os.chmod(f, 0o644)

    with _umask(0o022):
        env_bak = mod.backup_existing(env_file, backup_root)
        mem_bak = mod.backup_existing(mem_file, backup_root)
        user_bak = mod.backup_existing(user_file, backup_root)
        plain_bak = mod.backup_existing(plain_file, backup_root)

    assert env_bak is not None and _mode(env_bak) == 0o600
    assert mem_bak is not None and _mode(mem_bak) == 0o600
    assert user_bak is not None and _mode(user_bak) == 0o600
    assert plain_bak is not None and _mode(plain_bak) == 0o644
    assert env_bak.read_text(encoding="utf-8") == "API_KEY=secret\n"

    # Pre-existing symlink at backup destination must NOT be followed.
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched\n", encoding="utf-8")
    os.chmod(outside, 0o644)
    symlink_backup_root = tmp_path / "symlink-backups"
    expected_dest = symlink_backup_root / mod._backup_relative_name(env_file)
    expected_dest.parent.mkdir(parents=True)
    expected_dest.symlink_to(outside)

    bak = mod.backup_existing(env_file, symlink_backup_root)
    assert bak == expected_dest
    assert not bak.is_symlink()
    assert _mode(bak) == 0o600
    assert outside.read_text(encoding="utf-8") == "untouched\n"
    assert _mode(outside) == 0o644

    # HERMES_SKIP_CHMOD skips tightening sensitive backups.
    monkeypatch.setenv("HERMES_SKIP_CHMOD", "1")
    skip_bak = mod.backup_existing(env_file, tmp_path / "skip-backups")
    assert skip_bak is not None and _mode(skip_bak) == 0o644


# ───────────────────────────────────────────────────────────────────────
# importer.py: atomic_write_text, memories/MEMORY.md, MEMORY.md.bak.*
# ───────────────────────────────────────────────────────────────────────

@_POSIX_ONLY
def test_atomic_write_text_default_umask_and_create_mode(tmp_path: Path):
    with _umask(0o022):
        # Default (create_mode=None): preserves process umask for non-sensitive files.
        non_sensitive = tmp_path / "skill.md"
        atomic_write_text(non_sensitive, "hello\n")
        assert _mode(non_sensitive) == 0o644

        # create_mode=0o600: new file gets 0600.
        new_secret = tmp_path / "new_memory.md"
        atomic_write_text(new_secret, "secret\n", create_mode=0o600)
        assert _mode(new_secret) == 0o600

        # Existing file keeps its existing mode even when create_mode is passed.
        existing = tmp_path / "existing_memory.md"
        existing.write_text("old\n", encoding="utf-8")
        os.chmod(existing, 0o640)
        atomic_write_text(existing, "updated\n", create_mode=0o600)
        assert _mode(existing) == 0o640


@_POSIX_ONLY
def test_importer_memory_and_backup_owner_only_on_standard_install(
    tmp_path: Path, standard_env
):
    source = tmp_path / ".claude"
    source.mkdir()
    (source / "CLAUDE.md").write_text("# Notes\n\n- Always write tests\n", encoding="utf-8")
    target = tmp_path / "target-home"
    target.mkdir()

    # First import creates memories/MEMORY.md at 0600.
    with _umask(0o022):
        AgentImporter("claude-code", source, target, execute=True).run()
    mem_path = target / "memories" / "MEMORY.md"
    assert _mode(mem_path) == 0o600

    # Second import with pre-existing (even loose) MEMORY.md writes a 0600 .bak.* snapshot.
    os.chmod(mem_path, 0o644)
    (source / "CLAUDE.md").write_text(
        "# Notes\n\n- Always write tests\n- Second entry\n", encoding="utf-8"
    )
    with _umask(0o022):
        AgentImporter("claude-code", source, target, execute=True).run()

    backups = sorted((target / "memories").glob("MEMORY.md.bak.*"))
    assert len(backups) == 1
    assert _mode(backups[0]) == 0o600
    assert "Always write tests" in backups[0].read_text(encoding="utf-8")


@_POSIX_ONLY
def test_importer_memory_and_backup_respect_managed_named_profile_and_skip_chmod(
    tmp_path: Path, monkeypatch, standard_env
):
    source = tmp_path / ".claude"
    source.mkdir()
    (source / "CLAUDE.md").write_text("# Notes\n\n- First entry\n", encoding="utf-8")

    # Managed root + named profile (<root>/profiles/work)
    managed_root = tmp_path / "managed-root"
    named_profile = managed_root / "profiles" / "work"
    named_profile.mkdir(parents=True)
    (managed_root / ".managed").write_text("nixos\n", encoding="utf-8")

    with _umask(0o022):
        AgentImporter("claude-code", source, named_profile, execute=True).run()
    mem_path = named_profile / "memories" / "MEMORY.md"
    assert _mode(mem_path) == 0o644

    # Trigger backup creation on the managed named profile: backup preserves umask too.
    (source / "CLAUDE.md").write_text(
        "# Notes\n\n- First entry\n- Another entry\n", encoding="utf-8"
    )
    with _umask(0o022):
        AgentImporter("claude-code", source, named_profile, execute=True).run()
    backups = sorted((named_profile / "memories").glob("MEMORY.md.bak.*"))
    assert len(backups) == 1
    assert _mode(backups[0]) == 0o644

    # Container / HERMES_SKIP_CHMOD=1 on an unmanaged home preserves umask for both store & backup.
    monkeypatch.setenv("HERMES_SKIP_CHMOD", "1")
    container_home = tmp_path / "container-home"
    container_home.mkdir()
    (source / "CLAUDE.md").write_text("# Notes\n\n- Container entry 1\n", encoding="utf-8")
    with _umask(0o022):
        AgentImporter("claude-code", source, container_home, execute=True).run()
    c_mem = container_home / "memories" / "MEMORY.md"
    assert _mode(c_mem) == 0o644

    (source / "CLAUDE.md").write_text(
        "# Notes\n\n- Container entry 1\n- Container entry 2\n", encoding="utf-8"
    )
    with _umask(0o022):
        AgentImporter("claude-code", source, container_home, execute=True).run()
    c_backups = sorted((container_home / "memories").glob("MEMORY.md.bak.*"))
    assert len(c_backups) == 1
    assert _mode(c_backups[0]) == 0o644


def test_cross_platform_atomic_writes_and_backups_succeed(tmp_path: Path):
    """Sanity check that runs on all platforms (including Windows) without POSIX mode assertions."""
    mod = _load_openclaw_module()

    env_path = tmp_path / "oc" / ".env"
    mod.save_env_file(env_path, {"TOKEN": "demo"})
    assert mod.parse_env_file(env_path) == {"TOKEN": "demo"}
    bak = mod.backup_existing(env_path, tmp_path / "backups")
    assert bak is not None and bak.read_text(encoding="utf-8") == "TOKEN=demo\n"

    note = tmp_path / "note.md"
    atomic_write_text(note, "hello\n", create_mode=0o600)
    assert note.read_text(encoding="utf-8") == "hello\n"
