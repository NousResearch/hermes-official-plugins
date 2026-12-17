"""sync_language with the model calls faked: which keys get translated, reused, protected, skipped, deleted."""

import pytest
import yaml

import sync
from packs import english_hash, load_pack, load_state, save_pack, save_state

CONFIG = {"languages": {"de": {"name": "German"}}, "translator_model": "t", "judge_model": "j",
          "max_retries": 2, "batch_size": 40}


@pytest.fixture
def env(tmp_path, monkeypatch):
    tools, pack = tmp_path / "tools", tmp_path / "pack"
    (tools / "glossary").mkdir(parents=True)
    (tools / "glossary" / "_shared.yaml").write_text(yaml.safe_dump({"rules": ["keep placeholders"], "do_not_translate": ["Hermes"]}))
    monkeypatch.setattr(sync, "ROOT", tools)
    monkeypatch.setattr(sync, "PACK", pack)
    calls = {"translate": [], "judge": []}
    replies = {"text": lambda item: f"DE({item['english']})", "refuse": {}}

    def fake_translate(model, lang, name, items):
        calls["translate"].append([item["id"] for item in items])
        return {item["id"]: replies["text"](item) for item in items}, 0.0

    def fake_judge(model, lang, name, items):
        calls["judge"].append([item["id"] for item in items])
        return {i["id"]: replies["refuse"][i["translation"]] for i in items if i["translation"] in replies["refuse"]}, 0.0

    monkeypatch.setattr(sync, "_translate", fake_translate)
    monkeypatch.setattr(sync, "_judge", fake_judge)
    return pack, calls, replies


def surfaces(core=None, tui=None):
    return {"core": core or {}, "tui": tui or {}}


def run(pack, head, base, references=None):
    result = sync.sync_language("de", CONFIG, head, base, references or {}, dry_run=False)
    return result, load_pack(pack, "de", "core"), load_pack(pack, "de", "tui")


def test_translates_only_what_changed_and_leaves_the_rest(env):
    pack, calls, _ = env
    save_pack(pack, "de", "core", {"keep": "bleibt", "edit": "alt"})
    base = surfaces({"keep": "Keep", "edit": "Old"})
    head = surfaces({"keep": "Keep", "edit": "New", "new": "Fresh"})
    result, core, _ = run(pack, head, base)
    assert core == {"keep": "bleibt", "edit": "DE(New)", "new": "DE(Fresh)"}
    assert set(result.translated) == {"core:edit", "core:new"}


def test_changed_english_carries_the_old_pair_as_context(env):
    pack, _, replies = env
    seen = {}
    replies["text"] = lambda item: seen.setdefault("previous", item.get("previous")) or "x"
    save_pack(pack, "de", "core", {"edit": "alt"})
    run(pack, surfaces({"edit": "New"}), surfaces({"edit": "Old"}))
    assert seen["previous"] == {"english": "Old", "translation": "alt"}


def test_same_english_elsewhere_is_reused_without_a_model_call(env):
    pack, calls, _ = env
    save_pack(pack, "de", "core", {"a": "Abbrechen"})
    head = surfaces({"a": "Cancel"}, {"b": "Cancel"})
    result, _, tui = run(pack, head, surfaces({"a": "Cancel"}))
    assert tui == {"b": "Abbrechen"} and result.reused == {"tui:b": "Abbrechen"} and calls["translate"] == []


def test_a_human_fix_survives_until_the_english_changes(env):
    pack, calls, _ = env
    # A person fixed the German against the English as it is now, though the English moved since the last sync.
    save_pack(pack, "de", "core", {"k": "von Hand"})
    save_state(pack, "de", {"core:k": english_hash("Same")})
    _, core, _ = run(pack, surfaces({"k": "Same"}), surfaces({"k": "Older"}))
    assert core == {"k": "von Hand"} and calls["translate"] == []
    # The English changes again: the machine version replaces it and the protection is dropped.
    _, core, _ = run(pack, surfaces({"k": "Different"}), surfaces({"k": "Same"}))
    assert core == {"k": "DE(Different)"} and load_state(pack, "de") == {}


def test_refused_after_retries_is_skipped_and_absent(env):
    pack, calls, replies = env
    replies["text"] = lambda item: "{wrong}"   # fails the placeholder check every time
    result, core, _ = run(pack, surfaces({"k": "Hello {name}"}), surfaces())
    assert core == {} and "core:k" in result.skipped and result.check_failures == 3 and calls["judge"] == []


def test_judge_refusal_is_retried_then_accepted(env):
    pack, calls, replies = env
    attempts = iter(["Schlecht", "Gut"])
    replies["text"] = lambda item: next(attempts)
    replies["refuse"] = {"Schlecht": "wrong tone"}
    result, core, _ = run(pack, surfaces({"k": "Hello"}), surfaces())
    assert core == {"k": "Gut"} and result.judge_failures == 1 and result.attempts["core:k"] == 2


def test_a_refused_retranslation_drops_the_outdated_one(env):
    pack, _, replies = env
    replies["text"] = lambda item: "{wrong}"
    save_pack(pack, "de", "core", {"k": "alte Übersetzung"})
    result, core, _ = run(pack, surfaces({"k": "New {name}"}), surfaces({"k": "Old {name}"}))
    # Better English than a translation of text that no longer exists.
    assert core == {} and "core:k" in result.skipped


def test_a_skipped_key_is_retried_next_run(env):
    pack, _, replies = env
    replies["text"] = lambda item: ""
    run(pack, surfaces({"k": "Hello"}), surfaces({"k": "Hello"}))
    replies["text"] = lambda item: "Hallo"
    _, core, _ = run(pack, surfaces({"k": "Hello"}), surfaces({"k": "Hello"}))
    assert core == {"k": "Hallo"}


def test_deleted_english_leaves_the_pack(env):
    pack, _, _ = env
    save_pack(pack, "de", "core", {"gone": "weg", "stay": "da"})
    save_state(pack, "de", {"core:gone": "h"})
    result, core, _ = run(pack, surfaces({"stay": "Stay"}), surfaces({"gone": "Gone", "stay": "Stay"}))
    assert core == {"stay": "da"} and result.deleted == ["core:gone"] and load_state(pack, "de") == {}


def test_reference_languages_reach_the_prompt(env):
    pack, _, replies = env
    seen = {}
    replies["text"] = lambda item: seen.setdefault("refs", item.get("references")) or "x"
    run(pack, surfaces({"k": "Hello"}), surfaces(), references={"fr": {"core:k": "Bonjour"}})
    assert seen["refs"] == {"fr": "Bonjour"}
