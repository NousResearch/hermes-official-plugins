"""Tests for google_meet.guest_name config default precedence in handle_meet_join."""
import json
from unittest.mock import patch

from google_meet_plugin import tools


def test_meet_join_uses_config_guest_name_and_respects_explicit_override(monkeypatch):
    monkeypatch.setattr(tools, "check_meet_requirements", lambda: True)

    with patch("hermes_cli.config.load_config", return_value={"google_meet": {"guest_name": "Acme Notetaker"}}):
        with patch.object(tools.pm, "start", return_value={"ok": True}) as mock_start:
            res = json.loads(tools.handle_meet_join({"url": "https://meet.google.com/abc-defg-hij"}))
            assert res["success"] is True
            assert mock_start.call_args.kwargs["guest_name"] == "Acme Notetaker"

            res2 = json.loads(tools.handle_meet_join({"url": "https://meet.google.com/abc-defg-hij", "guest_name": "Custom Bot"}))
            assert res2["success"] is True
            assert mock_start.call_args.kwargs["guest_name"] == "Custom Bot"


def test_meet_join_falls_back_to_builtin_default_when_unconfigured(monkeypatch):
    monkeypatch.setattr(tools, "check_meet_requirements", lambda: True)

    with patch("hermes_cli.config.load_config", return_value={}):
        with patch.object(tools.pm, "start", return_value={"ok": True}) as mock_start:
            res = json.loads(tools.handle_meet_join({"url": "https://meet.google.com/abc-defg-hij"}))
            assert res["success"] is True
            assert mock_start.call_args.kwargs["guest_name"] == "Hermes Agent"
