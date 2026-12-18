"""meet_join's guest name: explicit argument, then the plugin's guest_name setting, then 'Hermes Agent'."""
import json
from unittest.mock import patch

import pytest

from google_meet_plugin import tools

URL = "https://meet.google.com/abc-defg-hij"


def _settings(name):
    return {"plugins": {"entries": {"google-meet": {"settings": {"guest_name": name}}}}}


@pytest.mark.parametrize("config, args, expected", [
    (_settings("Acme Notetaker"), {}, "Acme Notetaker"),
    (_settings("Acme Notetaker"), {"guest_name": "Custom Bot"}, "Custom Bot"),
    (_settings("Acme Notetaker"), {"guest_name": "  "}, "Acme Notetaker"),
    (_settings(""), {}, "Hermes Agent"),
    ({}, {}, "Hermes Agent"),
    ({"plugins": {"entries": None}}, {}, "Hermes Agent"),
])
def test_meet_join_guest_name_precedence(monkeypatch, config, args, expected):
    monkeypatch.setattr(tools, "check_meet_requirements", lambda: True)
    with patch("hermes_cli.config.load_config_readonly", return_value=config), \
            patch.object(tools.pm, "start", return_value={"ok": True}) as start:
        res = json.loads(tools.handle_meet_join({"url": URL, **args}))
    assert res["success"] is True
    assert start.call_args.kwargs["guest_name"] == expected


def test_meet_join_on_a_node_sends_the_configured_name(monkeypatch):
    client = type("C", (), {"start_bot": lambda self, **kw: {"ok": True, **kw}})()
    monkeypatch.setattr(tools, "resolve_node", lambda node: (client, "mac"))
    with patch("hermes_cli.config.load_config_readonly", return_value=_settings("Acme Notetaker")):
        res = json.loads(tools.handle_meet_join({"url": URL, "node": "mac"}))
    assert res["success"] is True and res["guest_name"] == "Acme Notetaker"
