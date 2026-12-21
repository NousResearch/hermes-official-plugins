"""Tests for the ``ha_get_errors`` tool.

``/api/error_log`` answers with the whole log as plain text, so the logic under test is the
client-side half: splitting the text into entries (tracebacks included), filtering by level and
substring, ordering newest-first and capping the result. The HTTP fetch is mocked at the
``_api_text`` seam; the parser itself is tested directly against real log text.
"""

import json
from unittest.mock import AsyncMock
from types import SimpleNamespace

import aiohttp
import pytest

import homeassistant_plugin.tools as ha_tool
from homeassistant_plugin.tools import (
    HA_GET_ERRORS_SCHEMA,
    MAX_ERROR_LIMIT,
    _async_get_errors,
    _handle_get_errors,
    _parse_log_entries,
    _select_log_entries,
)


# ---------------------------------------------------------------------------
# Sample log (real HA format: <timestamp> <LEVEL> (<thread>) [<source>] <message>,
# with tracebacks and frames as unprefixed continuation lines)
# ---------------------------------------------------------------------------

SAMPLE_LOG = """\
2026-12-21 17:14:02.100+08:00 INFO (MainThread) [homeassistant.helpers.script] Script turn_on started
2026-12-21 17:14:05.001+08:00 DEBUG (MainThread) [homeassistant.core] Bus:Handling <Event state_changed[L]>
2026-12-21 17:15:11.220+08:00 WARNING (SyncWorker_3) [homeassistant.components.mqtt] Retained message hash check failed for sensor/garage/temperature
2026-12-21 17:15:40.010+08:00 WARNING (MainThread) [homeassistant.components.http.view] Serving /api/states to 192.168.1.20 (auth: token) took 1.8s
2026-12-21 17:16:48.327+08:00 ERROR (MainThread) [habluetooth.manager] Missing required permissions for Bluetooth management
Traceback (most recent call last):
  File "src/habluetooth/manager.py", line 460, in start_management
    await self._adapter.start()
PermissionError: Missing NET_ADMIN/NET_RAW capabilities for Bluetooth management
2026-12-21 17:17:02.000+08:00 ERROR (MainThread) [custom_components.xiaomi_home.coordinator] Auth failed for Xiaomi Home account, retries exhausted
2026-12-21 17:17:30.500+08:00 WARNING (MainThread) [homeassistant.components.recorder] Database is about to grow too large
2026-12-21 17:18:09.004+08:00 ERROR (MainThread) [homeassistant.helpers.service] Error executing service automations.trigger
Traceback (most recent call last):
  File "homeassistant/helpers/service.py", line 121, in _handle_exception
    await task
asyncio.TimeoutError: Entity service did not respond
2026-12-21 17:19:00.000+08:00 CRITICAL (MainThread) [homeassistant.config] Invalid config for [sensor]: hash check failed
2026-12-21 17:20:15.000+08:00 ERROR (MainThread) [custom_components.xiaomi_home.coordinator] Device offline: unable to reach Xiaomi Home hub
2026-12-21 17:21:00.000+08:00 INFO (MainThread) [homeassistant.helpers.script] Script turn_off finished
"""


def _messages(entries):
    """The messages of ``entries`` (a list), in the order given."""
    return [e["message"] for e in entries]


class _ScriptedResponse:
    """Async-context-manager stand-in for an aiohttp response with a fixed text body."""

    def __init__(self, body: str, status: int = 200, url: str = "http://ha.local:8123/api/error_log"):
        self.body = body
        self.status = status
        self.reason = "OK" if status < 400 else "Error"
        self.request_info = SimpleNamespace(real_url=url)
        self.history = ()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return self.body


@pytest.fixture
def fake_session(monkeypatch):
    """Stand in for aiohttp: one scripted 200 whose body is the sample log, recording requests.

    Also pins the instance and token, so requests go nowhere real. Tests that need a different
    answer replace ``aiohttp.ClientSession`` themselves.
    """
    requests = []

    class FakeSession:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            requests.append((method, url, kwargs))
            return _ScriptedResponse(SAMPLE_LOG, url=url)

    monkeypatch.setattr(ha_tool, "_get_config", lambda: ("http://ha.local:8123", "tok-123"))
    monkeypatch.setattr(ha_tool, "_gateway_trust_env", lambda: True)
    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
    return requests


# ---------------------------------------------------------------------------
# Parsing: entries and their tracebacks
# ---------------------------------------------------------------------------


class TestParseLogEntries:
    def test_entries_carry_timestamp_level_source_and_message(self):
        entries = _parse_log_entries(SAMPLE_LOG)
        assert len(entries) == 11
        first = entries[0]
        assert first["timestamp"] == "2026-12-21 17:14:02.100+08:00"
        assert first["level"] == "INFO"
        assert first["source"] == "homeassistant.helpers.script"
        assert first["message"] == "Script turn_on started"
        assert first["thread"] == "MainThread"

    def test_every_level_is_recognised(self):
        levels = [e["level"] for e in _parse_log_entries(SAMPLE_LOG)]
        assert set(levels) == {"INFO", "DEBUG", "WARNING", "ERROR", "CRITICAL"}

    def test_traceback_and_frames_stay_with_their_entry(self):
        entries = _parse_log_entries(SAMPLE_LOG)
        by_message = {e["message"]: e for e in entries}
        bluetooth = by_message["Missing required permissions for Bluetooth management"]
        assert bluetooth["traceback"].splitlines()[0] == "Traceback (most recent call last):"
        assert 'File "src/habluetooth/manager.py", line 460' in bluetooth["traceback"]
        assert bluetooth["traceback"].splitlines()[-1].startswith("PermissionError:")
        # The next entry starts a new one instead of swallowing the traceback.
        assert "Traceback" not in by_message["Auth failed for Xiaomi Home account, retries exhausted"]["message"]

    def test_entry_without_traceback_has_no_continuation(self):
        critical = next(e for e in _parse_log_entries(SAMPLE_LOG) if e["level"] == "CRITICAL")
        assert critical["message"] == "Invalid config for [sensor]: hash check failed"
        assert not critical["traceback"]

    def test_source_brackets_are_parsed_out_of_the_message(self):
        entries = _parse_log_entries(
            "2026-12-21 17:16:48.327+08:00 ERROR (MainThread) [xiaomi_home] Boom\n")
        assert entries[0]["source"] == "xiaomi_home"
        assert entries[0]["message"] == "Boom"

    def test_entry_without_thread_or_source_still_parses(self):
        entries = _parse_log_entries("2026-12-21 17:16:48.327Z ERROR Boom without extras\n")
        assert entries[0] == {
            "timestamp": "2026-12-21 17:16:48.327Z", "level": "ERROR",
            "source": "", "message": "Boom without extras", "traceback": ""}

    def test_unparseable_and_leading_lines_are_dropped_not_crashing(self):
        text = "garbage line with no timestamp\n2026-12-21 17:16:48.327Z ERROR Real entry\n??? more noise\n"
        entries = _parse_log_entries(text)
        assert [e["message"] for e in entries] == ["Real entry"]
        assert entries[0]["traceback"] == "??? more noise"

    def test_empty_and_blank_log_yield_no_entries(self):
        assert _parse_log_entries("") == []
        assert _parse_log_entries("\n\n") == []


# ---------------------------------------------------------------------------
# Filtering, ordering and limiting
# ---------------------------------------------------------------------------


class TestSelectLogEntries:
    def test_default_level_error_excludes_warning_info_and_debug(self):
        selected = _select_log_entries(_parse_log_entries(SAMPLE_LOG))
        assert {e["level"] for e in selected} <= {"ERROR", "CRITICAL"}
        assert "Database is about to grow too large" not in _messages(selected)

    def test_warning_level_includes_warnings(self):
        selected = _select_log_entries(_parse_log_entries(SAMPLE_LOG), level="warning")
        assert "WARNING" in {e["level"] for e in selected}
        assert "INFO" not in {e["level"] for e in selected}

    def test_info_and_debug_levels_widen_further(self):
        selected = _select_log_entries(_parse_log_entries(SAMPLE_LOG), level="debug", limit=MAX_ERROR_LIMIT)
        assert len(selected) == 11
        assert selected[0]["level"] == "INFO"  # newest entry leads, whatever its level

    def test_unknown_level_falls_back_to_the_default(self):
        default = _select_log_entries(_parse_log_entries(SAMPLE_LOG), level="nonsense")
        assert {e["level"] for e in default} <= {"ERROR", "CRITICAL"}

    def test_contains_matches_message_case_insensitively(self):
        selected = _select_log_entries(
            _parse_log_entries(SAMPLE_LOG), level="error", contains="HUB")
        assert _messages(selected) == [
            "Device offline: unable to reach Xiaomi Home hub"]

    def test_contains_matches_the_source(self):
        selected = _select_log_entries(
            _parse_log_entries(SAMPLE_LOG), level="warning", contains="xiaomi_home")
        assert len(selected) == 2
        assert all("xiaomi_home" in e["source"] for e in selected)
        # The substring search is the same query at a lower level, so it only finds
        # what the level filter already admitted.
        quiet = _select_log_entries(_parse_log_entries(SAMPLE_LOG), level="critical", contains="xiaomi_home")
        assert quiet == []

    def test_contains_on_a_message_phrase(self):
        selected = _select_log_entries(
            _parse_log_entries(SAMPLE_LOG), level="critical", contains="hash check")
        assert len(selected) == 1

    def test_empty_contains_is_no_filter(self):
        unfiltered = _select_log_entries(_parse_log_entries(SAMPLE_LOG), level="error", contains="")
        assert len(unfiltered) == 5
        assert {e["level"] for e in unfiltered} <= {"ERROR", "CRITICAL"}

    def test_limit_caps_the_result_newest_first(self):
        selected = _select_log_entries(_parse_log_entries(SAMPLE_LOG), limit=2)
        assert _messages(selected) == [
            "Device offline: unable to reach Xiaomi Home hub",
            "Invalid config for [sensor]: hash check failed"]

    def test_newest_entries_lead(self):
        selected = _select_log_entries(
            _parse_log_entries(SAMPLE_LOG), level="warning", limit=MAX_ERROR_LIMIT)
        timestamps = [e["timestamp"] for e in selected]
        assert timestamps == sorted(timestamps, reverse=True)

    def test_entries_keep_their_traceback_when_selected(self):
        selected = _select_log_entries(_parse_log_entries(SAMPLE_LOG), contains="Bluetooth")
        assert len(selected) == 1
        assert selected[0]["traceback"].startswith("Traceback (most recent call last):")

    def test_nothing_matching_returns_an_empty_list(self):
        assert _select_log_entries(_parse_log_entries(SAMPLE_LOG), contains="no-such-thing") == []


# ---------------------------------------------------------------------------
# Fetch + filter, as the tool runs it
# ---------------------------------------------------------------------------


class TestAsyncGetErrors:
    """The fetch-and-filter call the handler makes, against a real-shaped plain-text log."""

    @pytest.fixture(autouse=True)
    def _instance(self, fake_session):
        """Every test here runs against the scripted instance; ``fake_session`` records the calls."""
        self.requests = fake_session

    def test_default_call_reads_the_error_log_endpoint(self):
        result = ha_tool._run_async(_async_get_errors())
        assert [(method, url) for method, url, _ in self.requests] == [
            ("GET", "http://ha.local:8123/api/error_log")]
        assert result["level"] == "error"
        assert result["count"] == 5
        assert all(e["level"] in ("ERROR", "CRITICAL") for e in result["entries"])
        assert result["entries"][0]["message"] == "Device offline: unable to reach Xiaomi Home hub"

    def test_limit_is_reported_as_truncated_with_a_hint(self):
        result = ha_tool._run_async(_async_get_errors(limit=2))
        assert result["count"] == 2
        assert result["truncated"] is True
        assert "limit" in result["note"]

    def test_result_below_the_limit_is_not_marked_truncated(self):
        result = ha_tool._run_async(_async_get_errors(level="warning", limit=MAX_ERROR_LIMIT))
        assert result["count"] == 8  # every WARNING+ entry in the sample log
        assert "truncated" not in result

    def test_traceback_travels_with_its_entry(self):
        result = ha_tool._run_async(_async_get_errors(contains="NET_ADMIN"))
        assert result["count"] == 0  # the traceback line is not the message
        result = ha_tool._run_async(_async_get_errors(contains="permissions"))
        assert len(result["entries"]) == 1
        assert result["entries"][0]["traceback"].startswith("Traceback (most recent call last):")

    def test_contains_is_echoed_back(self):
        result = ha_tool._run_async(_async_get_errors(contains="XIAOMI_HOME"))
        assert result["contains"] == "XIAOMI_HOME"
        assert result["count"] == 2

    def test_no_match_says_so_rather_than_returning_nothing_explained(self):
        result = ha_tool._run_async(_async_get_errors(contains="no-such-thing"))
        assert result["count"] == 0
        assert result["entries"] == []
        assert "no-such-thing" in result["note"]

    def test_empty_log_is_handled_without_crashing(self, monkeypatch):
        monkeypatch.setattr(ha_tool, "_api_text", AsyncMock(return_value=""))
        result = ha_tool._run_async(_async_get_errors())
        assert result["count"] == 0
        assert result["entries"] == []
        assert "error log" in result["note"]

    def test_unreachable_instance_is_reported_not_raised(self, monkeypatch):
        class UnreachableSession:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                raise OSError("cannot reach homeassistant.local")

            async def __aexit__(self, *args):
                return False

        monkeypatch.setattr(aiohttp, "ClientSession", UnreachableSession)
        result = json.loads(_handle_get_errors({}))
        assert "cannot reach homeassistant.local" in result["error"]
        assert "Failed to read the Home Assistant error log" in result["error"]


# ---------------------------------------------------------------------------
# Handler: argument handling and the tool envelope
# ---------------------------------------------------------------------------


class TestHandleGetErrors:
    """Argument handling and the tool envelope, through the real fetch path."""

    @pytest.fixture(autouse=True)
    def _instance(self, fake_session):
        self.seen = [url for _, url, _ in fake_session]

    def test_bare_call_returns_the_error_envelope_shape(self):
        result = json.loads(_handle_get_errors({}))
        assert set(result) == {"result"}
        assert result["result"]["count"] == 5

    def test_string_arguments_are_coerced(self):
        # Level, limit and contains all arrive as strings, as XML tool-calling mode delivers them.
        result = json.loads(_handle_get_errors(
            {"level": "WARNING", "limit": "3", "contains": "  XIAOMI_HOME "}))
        payload = result["result"]
        assert payload["level"] == "warning"
        assert payload["contains"] == "XIAOMI_HOME"
        assert payload["count"] == 2
        assert payload["entries"][0]["message"] == "Device offline: unable to reach Xiaomi Home hub"

    def test_blank_contains_means_no_filter(self):
        payload = json.loads(_handle_get_errors({"contains": "   "}))["result"]
        assert "contains" not in payload
        assert payload["count"] == 5

    def test_limit_at_the_maximum_is_accepted(self):
        payload = json.loads(_handle_get_errors({"limit": MAX_ERROR_LIMIT}))["result"]
        assert payload["count"] == 5

    def test_limit_above_the_maximum_is_refused_before_any_request(self):
        raw = _handle_get_errors({"limit": MAX_ERROR_LIMIT + 1})
        assert "1-100" in json.loads(raw)["error"]
        assert not self.seen

    def test_zero_and_negative_limits_are_refused(self):
        for bad in (0, -5):
            assert "1-100" in json.loads(_handle_get_errors({"limit": bad}))["error"]
        assert not self.seen

    def test_non_numeric_limit_is_refused_with_the_value(self):
        raw = _handle_get_errors({"limit": "twenty"})
        assert "twenty" in json.loads(raw)["error"]
        assert not self.seen

    def test_unknown_level_is_refused_and_names_the_valid_ones(self):
        raw = _handle_get_errors({"level": "fatal"})
        error = json.loads(raw)["error"]
        assert "fatal" in error
        for level in ("debug", "info", "warning", "error", "critical"):
            assert level in error
        assert self.seen == []

    def test_fetch_failure_returns_tool_error_not_an_exception(self, monkeypatch):
        monkeypatch.setattr(
            ha_tool, "_api_text", AsyncMock(side_effect=RuntimeError("HA said 401 Unauthorized")))
        result = json.loads(_handle_get_errors({}))
        assert "Failed to read the Home Assistant error log" in result["error"]
        assert "401 Unauthorized" in result["error"]


# ---------------------------------------------------------------------------
# The HTTP seam: /api/error_log answers plain text, not JSON
# ---------------------------------------------------------------------------


class TestApiText:
    """``_api_text`` mirrors ``_api_json``: same session, bearer header and HTTP-error handling."""

    def test_returns_the_body_as_text_with_bearer_auth(self, fake_session):
        body = ha_tool._run_async(ha_tool._api_text("GET", "/api/error_log", 30))
        assert body == SAMPLE_LOG
        assert len(fake_session) == 1
        method, url, kwargs = fake_session[0]
        assert (method, url) == ("GET", "http://ha.local:8123/api/error_log")
        assert kwargs["headers"]["Authorization"] == "Bearer tok-123"
        assert kwargs["timeout"].total == 30

    def test_session_honors_gateway_trust_env(self, monkeypatch):
        """Like the adapter's sessions, the tool's follows gateway.trust_env (proxy / SSL_CERT_FILE)."""
        seen = []

        class TrustEnvSession:
            def __init__(self, **kwargs):
                seen.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def request(self, method, url, **kwargs):
                return _ScriptedResponse(SAMPLE_LOG)

        monkeypatch.setattr(aiohttp, "ClientSession", TrustEnvSession)
        monkeypatch.setattr(ha_tool, "_gateway_trust_env", lambda: True)
        assert ha_tool._run_async(ha_tool._api_text("GET", "/api/error_log", 30)) == SAMPLE_LOG
        assert seen and seen[0].get("trust_env") is True

    def test_http_error_raises_with_the_response_body(self, fake_session, monkeypatch):
        class Unauthorized:
            status = 401
            request_info = SimpleNamespace(real_url="http://ha.local:8123/api/error_log")
            history = ()
            reason = "Unauthorized"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def text(self):
                return "Message needs admin scope"

        class DenyingSession:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def request(self, method, url, **kwargs):
                return Unauthorized()

        monkeypatch.setattr(aiohttp, "ClientSession", DenyingSession)
        with pytest.raises(aiohttp.ClientResponseError) as excinfo:
            ha_tool._run_async(ha_tool._api_text("GET", "/api/error_log", 30))
        assert "Message needs admin scope" in str(excinfo.value)

    def test_end_to_end_through_the_handler(self, fake_session):
        payload = json.loads(_handle_get_errors({"limit": "1"}))["result"]
        assert payload["entries"][0]["message"] == "Device offline: unable to reach Xiaomi Home hub"
        assert payload["truncated"] is True
        assert fake_session[0][1].endswith("/api/error_log")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


class TestRegistration:
    def test_tool_is_registered_in_the_homeassistant_toolset(self):
        registered = [t for t in ha_tool.TOOLS if t[0]["name"] == "ha_get_errors"]
        assert len(registered) == 1
        assert registered[0][1] is ha_tool._handle_get_errors

    def test_availability_follows_the_hass_token(self, monkeypatch):
        from homeassistant_plugin.tools import _check_ha_available

        monkeypatch.setenv("HASS_TOKEN", "tok")
        assert _check_ha_available() is True
        monkeypatch.delenv("HASS_TOKEN", raising=False)
        assert _check_ha_available() is False


# ---------------------------------------------------------------------------
# Advertised schema
# ---------------------------------------------------------------------------


class TestSchema:
    def test_name_and_optional_parameters(self):
        params = HA_GET_ERRORS_SCHEMA["parameters"]
        assert HA_GET_ERRORS_SCHEMA["name"] == "ha_get_errors"
        assert params["required"] == []
        assert set(params["properties"]) == {"level", "limit", "contains"}

    def test_level_defaults_to_error_and_bounds_the_limit(self):
        props = HA_GET_ERRORS_SCHEMA["parameters"]["properties"]
        assert props["level"]["default"] == "error"
        assert props["level"]["enum"] == ["debug", "info", "warning", "error", "critical"]
        assert props["limit"]["minimum"] == 1
        assert props["limit"]["maximum"] == MAX_ERROR_LIMIT
        assert props["limit"]["default"] == ha_tool.DEFAULT_ERROR_LIMIT

    def test_description_explains_the_filters(self):
        description = HA_GET_ERRORS_SCHEMA["description"].lower()
        for word in ("error", "log", "traceback", "newest"):
            assert word in description
