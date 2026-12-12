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


def test_flush_stays_within_disk_cap_and_preserves_fitting_unit(tmp_path, memory_wiki_cache):
    path = tmp_path / "cache.json"
    memory_wiki_cache_type = memory_wiki_cache.SessionUnitCache

    fitting = _unit(1)
    fitting["session"]["id"] = 'quote" and 漢字' * 12
    fitting["body"] = "漢" * 160
    fitting["fingerprint"] = memory_wiki_cache.session_fingerprint(fitting["session"])
    # Exact fit after accounting for escaped bytes, the serialized key, and the envelope.
    cap = len(json.dumps({"units": {fitting["session"]["id"]: fitting}}).encode("utf-8"))
    assert cap >= 1024
    other = _unit(2)
    other["session"]["last_active"] = 999
    cache = memory_wiki_cache_type(path, max_bytes=cap)
    for unit in (other, fitting):
        cache.store(unit)
    assert cache.stats()["units"] == 2

    cache.flush()

    assert path.stat().st_size == cap
    reopened = memory_wiki_cache_type(path, max_bytes=cap)
    assert reopened.lookup(fitting["session"]) == fitting
    assert reopened.stats()["units"] == 1


def test_flush_skips_single_unit_that_cannot_fit_on_disk(tmp_path, memory_wiki_cache):
    path = tmp_path / "cache.json"
    cache = memory_wiki_cache.SessionUnitCache(path, max_bytes=1024)
    oversized = _unit(1)
    oversized["body"] = "x" * 1024
    oversized["fingerprint"] = memory_wiki_cache.session_fingerprint(oversized["session"])
    cache.store(oversized)

    cache.flush()

    assert cache.lookup(oversized["session"]) == oversized
    assert path.stat().st_size <= 1024
    assert json.loads(path.read_bytes()) == {"units": {}}
