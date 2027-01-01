"""Source settings affect conversation views, not the underlying activity log."""

from __future__ import annotations

from contextlib import closing

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

API = "/api/plugins/memory-wiki"


@pytest.fixture
def wiki(hermes_home, plugin_api):
    from hermes_state import SessionDB

    with SessionDB(db_path=hermes_home / "state.db") as db:
        for source, topic in (("cli", "React"), ("cron", "FastAPI"), ("oneshot", "SQLite"), ("tool", "Docker")):
            db.create_session(source, source)
            db.append_message(source, "user", f"Debug {topic} integration")
    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    with TestClient(app) as client:
        yield client


def test_source_setting_applies_to_recent_search_and_detail_after_daily_cache_warmup(wiki, hermes_home):
    before = wiki.get(f"{API}/overview").json()
    assert [s["source"] for s in before["recent_sessions"]] == ["cli"]
    assert wiki.get(f"{API}/subjects/fastapi").status_code == 404
    assert {s["source"] for d in before["daily_logs"] for s in d["sessions"]} == {"cli", "cron", "oneshot", "tool"}

    # Daily logs have already cached these runs without subject candidates (#678).
    (hermes_home / "config.yaml").write_text(
        "plugins:\n  entries:\n    memory-wiki:\n      settings:\n        exclude_sources: [cli, tool]\n",
        encoding="utf-8",
    )
    after = wiki.get(f"{API}/overview").json()
    assert {s["source"] for s in after["recent_sessions"]} == {"cron", "oneshot"}
    assert {s["source"] for topic in after["subjects"] for s in topic["sessions"]} == {"cron", "oneshot"}
    assert after["daily_logs"] == before["daily_logs"]
    assert wiki.get(f"{API}/days").json()["daily_logs"] == before["daily_logs"]
    hits = wiki.get(f"{API}/subjects?q=FastAPI").json()["subjects"]
    assert any(s["slug"] == "fastapi" for s in hits)
    detail = wiki.get(f"{API}/subjects/fastapi").json()["subject"]
    assert detail["snippets"][0]["session_id"] == "cron"
    assert wiki.get(f"{API}/subjects/react").status_code == 404


def _configure(monkeypatch, **settings):
    from hermes_cli import config

    def load():
        return {"plugins": {"entries": {"memory-wiki": {"settings": settings}}}}

    monkeypatch.setattr(config, "load_config_readonly", load)


def test_pre_setting_daily_cache_upgrades_only_the_newly_included_run_once(wiki, plugin_api, monkeypatch):
    assert wiki.get(f"{API}/days").status_code == 200
    cache = plugin_api._memory_cache()
    with closing(plugin_api._open_db()) as db:
        rows = db.list_sessions_rich(limit=10, include_children=False, order_by_last_active=True)
    for row in rows:
        # Simulate a sidecar written before the subject extraction marker existed.
        unit = dict(cache.lookup(row))
        unit.pop("subjects_indexed", None)
        cache.store(unit)

    stored = []
    store = cache.store

    def record(unit):
        stored.append(unit["session"]["id"])
        store(unit)

    monkeypatch.setattr(cache, "store", record)
    _configure(monkeypatch, exclude_sources=["tool", "oneshot"])
    for _ in range(2):
        assert wiki.get(f"{API}/subjects/fastapi").status_code == 200
    assert stored == ["cron"]
    _configure(monkeypatch)
    assert wiki.get(f"{API}/subjects/fastapi").status_code == 404


@pytest.mark.parametrize("value", [[], ["cli", "cron", "tool", "oneshot"]])
def test_explicit_source_list_replaces_defaults(wiki, monkeypatch, value):
    _configure(monkeypatch, exclude_sources=value)
    overview = wiki.get(f"{API}/overview").json()
    expected = {"cli", "cron", "tool", "oneshot"} - set(value)
    assert {s["source"] for s in overview["recent_sessions"]} == expected
    assert {s["source"] for topic in overview["subjects"] for s in topic["sessions"]} == expected
    assert sum(day["session_count"] for day in overview["daily_logs"]) == 4


@pytest.mark.parametrize("value", [None, "cron", [None], [" "], ["cron,tool"]])
def test_malformed_exclusions_keep_the_conversation_defaults(wiki, monkeypatch, value):
    _configure(monkeypatch, exclude_sources=value)
    overview = wiki.get(f"{API}/overview").json()
    assert [s["source"] for s in overview["recent_sessions"]] == ["cli"]


def test_all_profiles_is_opt_in_and_advertises_only_the_active_filter(wiki, monkeypatch, memory_wiki_core):
    single = wiki.get(f"{API}/overview").json()
    assert "all_profiles" not in single
    _configure(monkeypatch, show_all_profiles="false")
    assert "all_profiles" not in wiki.get(f"{API}/overview").json()
    _configure(monkeypatch, show_all_profiles=True)
    multiple = wiki.get(f"{API}/overview").json()
    assert multiple.pop("all_profiles") == {"exclude_sources": list(memory_wiki_core.NON_CONVERSATION_SOURCES)}
    assert multiple == single

    _configure(monkeypatch, show_all_profiles=True, exclude_sources=[])
    assert wiki.get(f"{API}/overview").json()["all_profiles"] == {"exclude_sources": []}


def test_empty_launch_profile_still_offers_all_profiles(hermes_home, plugin_api, monkeypatch):
    _configure(monkeypatch, show_all_profiles=True)
    app = FastAPI()
    app.include_router(plugin_api.router, prefix=API)
    with TestClient(app) as client:
        data = client.get(f"{API}/overview").json()
    assert data["recent_sessions"] == []
    assert "cron" in data["all_profiles"]["exclude_sources"]
    assert not (hermes_home / "state.db").exists()
