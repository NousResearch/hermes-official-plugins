import pytest
import yaml

import packs


def test_round_trip_core_and_tui(tmp_path):
    core = {"a.b": "x", "a.c": "y {n}", "z": "top"}
    packs.save_pack(tmp_path, "de", "core", core)
    packs.save_pack(tmp_path, "de", "tui", {"k.one": "1", "k.two": "2"})
    assert packs.load_pack(tmp_path, "de", "core") == core
    assert packs.load_pack(tmp_path, "de", "tui") == {"k.one": "1", "k.two": "2"}
    assert (tmp_path / "locales" / "de.yaml").is_file() and (tmp_path / "locales" / "de.tui.yaml").is_file()


@pytest.mark.parametrize("value", ["y", "n", "Y", "yes", "No", "on", "off", "true", "null", "~", "12", "1.5", "0x1f", " padded "])
def test_ambiguous_strings_stay_strings(tmp_path, value):
    packs.save_pack(tmp_path, "de", "core", {"k": value})
    text = (tmp_path / "locales" / "de.yaml").read_text()
    assert yaml.safe_load(text) == {"k": value}
    try:
        import hermes_yaml
    except ImportError:
        return
    # Hermes reads packs as YAML 1.1 (a bare y is a boolean there): the real parser must see text.
    assert hermes_yaml.safe_load(text) == {"k": value}


def test_state_holds_only_human_fixes(tmp_path):
    assert packs.load_state(tmp_path, "de") == {}
    packs.save_state(tmp_path, "de", {"core:b": "h2", "core:a": "h1"})
    assert packs.load_state(tmp_path, "de") == {"core:a": "h1", "core:b": "h2"}
    packs.save_state(tmp_path, "de", {})
    assert not (tmp_path / "state" / "de.json").exists()
