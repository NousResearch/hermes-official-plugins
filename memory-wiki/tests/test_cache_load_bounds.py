"""A sidecar that grew past the configured bounds is trimmed when it is loaded."""
import json


def _unit(i):
    return {"session": {"id": f"s{i}", "last_active": 1000 + i}, "fingerprint": f"f{i}", "body": "x" * 50}


def test_load_applies_the_unit_bound(tmp_path, memory_wiki_cache):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({"units": {f"s{i}": _unit(i) for i in range(5)}}), encoding="utf-8")
    cache = memory_wiki_cache.SessionUnitCache(path, max_units=2)
    stats = cache.stats()
    assert stats["units"] == 2
    assert stats["dirty"] is True  # the trimmed sidecar will be rewritten


def test_disk_byte_cap_rejects_before_decode(tmp_path, memory_wiki_cache, monkeypatch):
    path = tmp_path / "cache.json"
    original = json.loads
    seen = []

    def observe(raw, *args, **kwargs):
        seen.append(len(raw))
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(memory_wiki_cache.json, "loads", observe)
    in_budget = json.dumps({"units": {"s1": _unit(1)}})
    path.write_text(in_budget, encoding="utf-8")
    assert memory_wiki_cache.SessionUnitCache(path, max_bytes=1024).stats()["units"] == 1

    path.write_text(in_budget.ljust(1025), encoding="utf-8")
    assert memory_wiki_cache.SessionUnitCache(path, max_bytes=1024).stats()["units"] == 0
    assert seen == [len(in_budget)]
