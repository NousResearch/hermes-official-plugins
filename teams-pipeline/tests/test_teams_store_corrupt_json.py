"""Tests for corrupt / malformed store JSON handling in TeamsPipelineStore."""

from __future__ import annotations


def test_store_survives_corrupt_json(tmp_path):
    from teams_pipeline_plugin.store import TeamsPipelineStore

    path = tmp_path / "store.json"
    path.write_text("{truncated-json", encoding="utf-8")

    store = TeamsPipelineStore(path)
    assert store.list_jobs() == {}


def test_store_survives_non_dict_bucket(tmp_path):
    from teams_pipeline_plugin.store import TeamsPipelineStore

    path = tmp_path / "store.json"
    path.write_text('{"jobs": ["bad"], "sinks": null}', encoding="utf-8")

    store = TeamsPipelineStore(path)
    assert store.list_jobs() == {}
