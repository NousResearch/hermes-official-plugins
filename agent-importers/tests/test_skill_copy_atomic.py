"""A failed skill re-import must leave the previously imported skill intact."""
from agent_importers_plugin import importer as importer_mod
from agent_importers_plugin.importer import AgentImporter


def test_failed_copy_keeps_the_previous_skill(tmp_path, monkeypatch):
    source = tmp_path / "claude" / "skills" / "keep-me"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: keep-me\n---\n\nbody\n", encoding="utf-8")
    home = tmp_path / "hermes"
    home.mkdir()

    first = AgentImporter("claude-code", tmp_path / "claude", home, execute=True).run()
    skill_items = [i for i in first["items"] if i["kind"] == "skill" and i["status"] == "imported"]
    assert skill_items, first
    destination = __import__("pathlib").Path(skill_items[0]["destination"])
    marker = destination / "local-edit.txt"
    marker.write_text("keep me", encoding="utf-8")

    def explode(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(importer_mod.shutil, "copytree", explode)
    second = AgentImporter("claude-code", tmp_path / "claude", home, execute=True, overwrite=True).run()

    assert marker.exists() and marker.read_text(encoding="utf-8") == "keep me"
    assert any(i["status"] == "error" for i in second["items"]), second


def test_directory_creation_failure_reports_partial_import(tmp_path):
    source = tmp_path / "claude"
    skill = source / "skills" / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: example\n---\n\nbody\n", encoding="utf-8")
    (source / "CLAUDE.md").write_text("- Always run tests before committing\n", encoding="utf-8")
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "skills").touch()

    report = AgentImporter("claude-code", source, home, execute=True).run()
    assert report["summary"]["imported"] == 1
    assert report["summary"]["error"] == 1
    assert any(i["kind"] == "skill" and i["status"] == "error" for i in report["items"])


def test_failed_copy_restores_orphaned_previous_skill(tmp_path, monkeypatch):
    import shutil
    source = tmp_path / "claude"
    skill = source / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n\nnew\n", encoding="utf-8")
    home = tmp_path / "hermes"
    prev = home / "skills" / "claude-code-imports" / ".demo.previous"
    prev.mkdir(parents=True)
    (prev / "SKILL.md").write_text("---\nname: demo\n---\n\nold\n", encoding="utf-8")

    def fail_copytree(*_args, **_kwargs):
        raise PermissionError("unreadable source")

    monkeypatch.setattr(shutil, "copytree", fail_copytree)
    report = AgentImporter("claude-code", source, home, execute=True).run()
    restored = home / "skills" / "claude-code-imports" / "demo" / "SKILL.md"
    assert restored.is_file()
    assert "old" in restored.read_text(encoding="utf-8")
    assert not prev.exists()
    assert any(i["kind"] == "skill" and i["status"] == "error" for i in report["items"])
