"""Tests for the teams_pipeline plugin CLI."""

from __future__ import annotations

import json
from argparse import ArgumentParser, Namespace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from teams_pipeline_plugin import cli
from teams_pipeline_plugin.cli import register_cli, teams_pipeline_command
from teams_pipeline_plugin.store import TeamsPipelineStore


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


def _make_args(**kwargs):
    defaults = {
        "teams_pipeline_action": None,
        "store_path": "",
        "status": "",
        "limit": 20,
        "job_id": "",
        "meeting_id": "",
        "join_web_url": "",
        "tenant_id": "",
        "call_record_id": "",
        "resource": "",
        "notification_url": "",
        "change_type": "updated",
        "expiration": "",
        "client_state": "",
        "lifecycle_notification_url": "",
        "latest_supported_tls_version": "v1_2",
        "subscription_id": "",
        "force_refresh": False,
        "renew_within_hours": 24,
        "extend_hours": 24,
        "dry_run": False,
    }
    defaults.update(kwargs)
    return Namespace(**defaults)






def test_show_prints_job_json(capsys, tmp_path):
    store = TeamsPipelineStore(tmp_path / "teams_pipeline_store.json")
    store.upsert_job(
        "job-1",
        {
            "event_id": "evt-1",
            "source_event_type": "updated",
            "dedupe_key": "evt-1",
            "status": "completed",
            "meeting_ref": {"meeting_id": "meeting-1"},
        },
    )

    teams_pipeline_command(
        _make_args(
            teams_pipeline_action="show",
            job_id="job-1",
            store_path=str(tmp_path / "teams_pipeline_store.json"),
        )
    )
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["job_id"] == "job-1"
    assert payload["meeting_ref"]["meeting_id"] == "meeting-1"










def test_validate_accepts_msgraph_credentials_for_graph_delivery(monkeypatch, capsys, tmp_path):
    from gateway.config import Platform, PlatformConfig

    monkeypatch.setenv("MSGRAPH_TENANT_ID", "tenant")
    monkeypatch.setenv("MSGRAPH_CLIENT_ID", "client")
    monkeypatch.setenv("MSGRAPH_CLIENT_SECRET", "secret")

    gateway_config = SimpleNamespace(
        platforms={
            Platform.MSGRAPH_WEBHOOK: PlatformConfig(enabled=True, extra={}),
            Platform("teams"): PlatformConfig(
                enabled=True,
                extra={
                    "delivery_mode": "graph",
                    "team_id": "team-1",
                    "channel_id": "channel-1",
                },
            ),
        }
    )
    monkeypatch.setattr(
        "teams_pipeline_plugin.cli.load_gateway_config",
        lambda: gateway_config,
    )

    teams_pipeline_command(
        _make_args(
            teams_pipeline_action="validate",
            store_path=str(tmp_path / "teams_pipeline_store.json"),
        )
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["issues"] == []


@pytest.mark.parametrize("elapsed_us", [0, 500_000])
def test_maintenance_skips_just_expired_subscription(monkeypatch, tmp_path, elapsed_us):
    from teams_pipeline_plugin import subscriptions

    expiry = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(subscriptions, "_utc_now", lambda: expiry + timedelta(microseconds=elapsed_us))
    store = TeamsPipelineStore(tmp_path / "store.json")
    store.upsert_subscription("sub-1", {"status": "active"})

    class Graph:
        async def collect_paginated(self, path):
            return [{"id": "sub-1", "resource": "communications/callRecords", "changeType": "created",
                     "notificationUrl": "https://example.org/hook", "expirationDateTime": expiry.isoformat()}]

        async def patch_json(self, path, *, json_body):
            pytest.fail("expired subscription must not be renewed")

    monkeypatch.setattr(cli, "build_graph_client", Graph)
    args = _make_args(teams_pipeline_action="maintain-subscriptions", store_path=str(store.path))
    assert teams_pipeline_command(args) == 0
    assert store.list_subscriptions()["sub-1"]["status"] == "expired"


def test_only_an_explicit_renewal_puts_a_listed_subscription_under_maintenance(monkeypatch, tmp_path):
    """Listing used to store every subscription it saw, so maintenance then renewed ones Hermes never created."""
    expires = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    # Graph never returns the clientState in a listing.
    listed = {"id": "sub-1", "resource": "communications/callRecords", "changeType": "created",
              "notificationUrl": "https://elsewhere.example/hook", "clientState": None, "expirationDateTime": expires}
    renewed = []

    class Graph:
        async def collect_paginated(self, path):
            return [listed]

        async def patch_json(self, path, *, json_body):
            renewed.append(path)
            return {**listed, **json_body}

    monkeypatch.setattr(cli, "build_graph_client", Graph)
    store = str(tmp_path / "store.json")

    def run(action, **kwargs):
        assert teams_pipeline_command(_make_args(teams_pipeline_action=action, store_path=store, **kwargs)) == 0

    run("subscriptions")
    run("maintain-subscriptions", client_state="ours")
    assert renewed == []
    run("renew-subscription", subscription_id="sub-1", expiration=expires)
    run("maintain-subscriptions", client_state="ours")
    assert renewed == ["/subscriptions/sub-1"] * 2


@pytest.mark.parametrize(("other_store", "shared"), [("shared.json", True), ("own.json", False), (None, False)])
def test_validate_names_the_profiles_on_the_same_store(capsys, monkeypatch, tmp_path, other_store, shared):
    other = tmp_path / "profiles" / "other"
    other.mkdir(parents=True)
    (other / "config.yaml").write_text("{}\n", encoding="utf-8")
    if other_store:
        (other / ".env").write_text(f"MSGRAPH_WEBHOOK_STORE_PATH={(tmp_path / other_store).as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("MSGRAPH_WEBHOOK_STORE_PATH", str(tmp_path / "shared.json"))
    teams_pipeline_command(_make_args(teams_pipeline_action="validate"))
    warnings = json.loads(capsys.readouterr().out)["warnings"]
    assert any("other profiles: other." in warning for warning in warnings) is shared


@pytest.mark.parametrize("content", ['{"jobs": {"job-1": {"status": "comp', '[]', '{"jobs": ["job-1"]}'])
def test_an_unreadable_store_is_reported_and_left_alone(capsys, tmp_path, content):
    path = tmp_path / "store.json"
    path.write_text(content, encoding="utf-8")
    args = _make_args(teams_pipeline_action="list", store_path=str(path), limit=20, status="")
    assert teams_pipeline_command(args) == 1
    assert str(path) in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == content
