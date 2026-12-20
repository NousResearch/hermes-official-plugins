"""Tests for explicit cross-platform deliver_chat_id / deliver_thread_id (#1049)."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.session import SessionSource, build_session_key

import homeassistant_plugin.adapter as ha_mod
from homeassistant_plugin.adapter import HomeAssistantAdapter


def _make_adapter(**extra) -> HomeAssistantAdapter:
    return HomeAssistantAdapter(PlatformConfig(enabled=True, token="tok", extra=extra))


def _make_event(entity_id: str, old_state: str = "off", new_state: str = "on", **attrs):
    return {
        "data": {
            "entity_id": entity_id,
            "old_state": {"state": old_state, "attributes": attrs},
            "new_state": {"state": new_state, "attributes": {"friendly_name": entity_id, **attrs}},
        },
        "time_fired": "2026-12-20T00:00:00.000001+00:00",
    }


class _RecordingAdapter:
    def __init__(self, accept=True, send_result=None):
        self.accept = accept
        self.send_result = send_result
        self.handled = []
        self.sent = []

    async def handle_message(self, event):
        self.handled.append(event)
        if self.accept:
            event._gateway_accepted = True

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append((chat_id, content, metadata))
        return self.send_result if self.send_result is not None else SendResult(success=True, message_id="ok-1")


class _StubRunner:
    def __init__(self, adapters=None, home=None, store=None):
        self._adapters = adapters or {}
        self.session_store = store
        self.config = MagicMock()
        self.config.get_home_channel = MagicMock(return_value=home)

    def _authorization_adapter(self, platform, profile=None):
        return self._adapters.get((platform, profile)) or self._adapters.get(platform)

    def _profile_name_for_source(self, source, profile=None, **kwargs):
        return "default"


class _StubStore:
    def __init__(self, entries, group_sessions_per_user=True):
        self._entries = entries
        self.config = SimpleNamespace(group_sessions_per_user=group_sessions_per_user)

    def lookup_by_session_key(self, key):
        return next((e for e in self._entries if e.session_key == key), None)


def _make_home(chat_id="home_chat", thread_id=None, chat_type="dm", platform=Platform.TELEGRAM):
    return SimpleNamespace(chat_id=chat_id, thread_id=thread_id, chat_type=chat_type, platform=platform)


class TestDeliverDestinationParsing:
    def test_defaults_unset_when_not_configured(self):
        adapter = _make_adapter(deliver="telegram", watch_entities=["sensor.temp"])
        assert adapter.resolve_deliver_destination("sensor.temp") == (None, None)

    def test_top_level_strings_and_yaml_integers(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id=-1001234567890,
            deliver_thread_id=35,
            watch_entities=["sensor.temp"],
        )
        assert adapter.resolve_deliver_destination("sensor.temp") == ("-1001234567890", "35")

    def test_whitespace_trimmed_and_invalid_types_ignored_with_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            adapter = _make_adapter(
                deliver="telegram",
                deliver_chat_id="  -1001234567890  ",
                deliver_thread_id=True,
                watch_entities=[
                    {"sensor.bad_chat": {"deliver_chat_id": ["not-a-str"], "deliver_thread_id": " 42 "}},
                ],
            )
        assert adapter.resolve_deliver_destination("sensor.other") == ("-1001234567890", None)
        assert adapter.resolve_deliver_destination("sensor.bad_chat") == ("-1001234567890", "42")
        assert any("deliver_thread_id" in r.message for r in caplog.records)
        assert any("deliver_chat_id" in r.message for r in caplog.records)

    def test_per_entity_and_per_domain_precedence(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id="-1001000",
            deliver_thread_id="10",
            watch_domains=[
                {"sensor": {"deliver_chat_id": "-1002000", "deliver_thread_id": "20"}},
            ],
            watch_entities=[
                {"sensor.door": {"deliver_chat_id": "-1003000", "deliver_thread_id": "30"}},
                {"sensor.temp": {"deliver_thread_id": "25"}},
                "sensor.motion",
                "light.kitchen",
            ],
        )
        assert adapter.resolve_deliver_destination("sensor.door") == ("-1003000", "30")
        assert adapter.resolve_deliver_destination("sensor.temp") == ("-1002000", "25")
        assert adapter.resolve_deliver_destination("sensor.motion") == ("-1002000", "20")
        assert adapter.resolve_deliver_destination("light.kitchen") == ("-1001000", "10")

    def test_platform_override_does_not_bleed_parent_chat_or_thread(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id="-1001234567890",
            deliver_thread_id="35",
            watch_entities=[
                {"binary_sensor.door": {"deliver": "whatsapp"}},
                {"binary_sensor.window": {"deliver": "whatsapp", "deliver_chat_id": "1203@g.us"}},
            ],
        )
        assert adapter.resolve_deliver_destination("binary_sensor.door") == (None, None)
        assert adapter.resolve_deliver_destination("binary_sensor.window") == ("1203@g.us", None)

    def test_chat_override_without_thread_does_not_bleed_parent_thread(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id="-1001111",
            deliver_thread_id="35",
            watch_entities=[
                {"sensor.other_group": {"deliver_chat_id": "-1002222"}},
                {"sensor.back_to_home": {"deliver_chat_id": ""}},
            ],
        )
        assert adapter.resolve_deliver_destination("sensor.other_group") == ("-1002222", None)
        assert adapter.resolve_deliver_destination("sensor.back_to_home") == (None, None)

    def test_homeassistant_target_ignores_explicit_chat_and_thread(self):
        adapter = _make_adapter(
            deliver_chat_id="-1001234567890",
            deliver_thread_id="35",
            watch_entities=["sensor.temp"],
        )
        assert adapter.resolve_deliver_destination("sensor.temp") == (None, None)


class TestDeliverDestinationRouting:
    @pytest.mark.asyncio
    async def test_explicit_chat_and_thread_route_without_home_channel(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id="-1001234567890",
            deliver_thread_id="35",
            watch_entities=["binary_sensor.front_door"],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=None)
        adapter.gateway_runner = runner
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("binary_sensor.front_door", "off", "on"))
        msg_event = adapter.handle_message.call_args[0][0]
        tagged_chat_id = msg_event.source.chat_id

        result = await adapter.send(tagged_chat_id, "Front door opened")
        assert result.success is True
        assert tg.sent == [("-1001234567890", "Front door opened", {"thread_id": "35"})]
        runner.config.get_home_channel.assert_not_called()

    @pytest.mark.asyncio
    async def test_explicit_chat_without_thread_does_not_inherit_home_thread(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id="-1001234567890",
            watch_entities=["binary_sensor.front_door"],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        home = _make_home(chat_id="-1009999999", thread_id="777")
        adapter.gateway_runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=home)
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("binary_sensor.front_door", "off", "on"))
        tagged_chat_id = adapter.handle_message.call_args[0][0].source.chat_id

        result = await adapter.send(tagged_chat_id, "Alert to root group")
        assert result.success is True
        assert tg.sent == [("-1001234567890", "Alert to root group", None)]

    @pytest.mark.asyncio
    async def test_thread_only_overrides_home_channel_topic(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_thread_id="35",
            watch_entities=["binary_sensor.front_door"],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        home = _make_home(chat_id="-1009999999", thread_id="777")
        adapter.gateway_runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=home)
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("binary_sensor.front_door", "off", "on"))
        tagged_chat_id = adapter.handle_message.call_args[0][0].source.chat_id

        result = await adapter.send(tagged_chat_id, "Topic override")
        assert result.success is True
        assert tg.sent == [("-1009999999", "Topic override", {"thread_id": "35"})]

    @pytest.mark.asyncio
    async def test_special_characters_in_chat_id_round_trip(self):
        adapter = _make_adapter(
            deliver="matrix",
            deliver_chat_id="!alerts:matrix.example.org",
            deliver_thread_id="$evt:1;2=3%4",
            watch_entities=["sensor.leak"],
            cooldown_seconds=0,
        )
        mx = _RecordingAdapter()
        adapter.gateway_runner = _StubRunner(adapters={Platform.MATRIX: mx}, home=None)
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("sensor.leak", "dry", "wet"))
        tagged_chat_id = adapter.handle_message.call_args[0][0].source.chat_id

        result = await adapter.send(tagged_chat_id, "Water detected")
        assert result.success is True
        assert mx.sent == [("!alerts:matrix.example.org", "Water detected", {"thread_id": "$evt:1;2=3%4"})]

    @pytest.mark.asyncio
    async def test_per_entity_explicit_destinations_stay_isolated(self):
        adapter = _make_adapter(
            deliver="telegram",
            watch_entities=[
                {"sensor.a": {"deliver_chat_id": "-100111", "deliver_thread_id": "11"}},
                {"sensor.b": {"deliver_chat_id": "-100222", "deliver_thread_id": "22"}},
            ],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        adapter.gateway_runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=None)
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("sensor.a", "1", "2"))
        await adapter._handle_ha_event(_make_event("sensor.b", "1", "2"))
        chat_a = adapter.handle_message.call_args_list[0][0][0].source.chat_id
        chat_b = adapter.handle_message.call_args_list[1][0][0].source.chat_id
        assert chat_a != chat_b

        await adapter.send(chat_a, "msg A")
        await adapter.send(chat_b, "msg B")
        assert tg.sent == [
            ("-100111", "msg A", {"thread_id": "11"}),
            ("-100222", "msg B", {"thread_id": "22"}),
        ]

    @pytest.mark.asyncio
    async def test_caller_thread_metadata_alias_wins_over_configured_thread(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_chat_id="-1001234567890",
            deliver_thread_id="35",
            watch_entities=["sensor.a"],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        adapter.gateway_runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=None)
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("sensor.a", "1", "2"))
        tagged_chat_id = adapter.handle_message.call_args[0][0].source.chat_id

        await adapter.send(tagged_chat_id, "override", metadata={"message_thread_id": "99"})
        assert tg.sent == [("-1001234567890", "override", {"message_thread_id": "99"})]


class TestDeliverDestinationSessionMode:
    @pytest.mark.asyncio
    async def test_session_mode_fallback_preserves_explicit_chat_and_thread(self):
        """Unresolvable explicit Telegram supergroup falls back to broadcast targeting that same chat/topic."""
        adapter = _make_adapter(
            deliver="telegram",
            deliver_mode="session",
            deliver_chat_id="-1001234567890",
            deliver_thread_id="35",
            watch_entities=["sensor.door"],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        home = _make_home(chat_id="99999", thread_id=None, chat_type="dm")
        adapter.gateway_runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=home, store=_StubStore([]))
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("sensor.door", "closed", "open"))

        assert not tg.handled, "negative telegram id without recorded chat_type must degrade to broadcast"
        adapter.handle_message.assert_awaited_once()
        fallback_chat_id = adapter.handle_message.call_args[0][0].source.chat_id
        assert not fallback_chat_id.endswith(";session")

        result = await adapter.send(fallback_chat_id, "Door opened")
        assert result.success is True
        assert tg.sent == [("-1001234567890", "Door opened", {"thread_id": "35"})]

    @pytest.mark.asyncio
    async def test_session_mode_injects_into_explicit_resolvable_chat(self):
        adapter = _make_adapter(
            deliver="whatsapp",
            deliver_mode="session",
            deliver_chat_id="1203999@g.us",
            watch_entities=["sensor.door"],
            cooldown_seconds=0,
        )
        wa = _RecordingAdapter()
        target_src = SessionSource(platform=Platform.WHATSAPP, chat_id="1203999@g.us", chat_type="group")
        target_key = build_session_key(target_src, group_sessions_per_user=False)
        entry = SimpleNamespace(session_key=target_key, session_id=target_key, origin=target_src)
        store = _StubStore([entry], group_sessions_per_user=False)
        home = _make_home(chat_id="home@g.us", chat_type="group", platform=Platform.WHATSAPP)
        adapter.gateway_runner = _StubRunner(adapters={Platform.WHATSAPP: wa}, home=home, store=store)
        adapter.handle_message = AsyncMock()

        await adapter._handle_ha_event(_make_event("sensor.door", "closed", "open"))

        assert len(wa.handled) == 1
        assert wa.handled[0].metadata["gateway_session_key"] == target_key
        adapter.handle_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_silence_markers_unavailable_degrades_to_explicit_destination(self):
        adapter = _make_adapter(
            deliver="telegram",
            deliver_mode="session",
            deliver_chat_id="-1001234567890",
            deliver_thread_id="35",
            watch_entities=["sensor.door"],
            cooldown_seconds=0,
        )
        tg = _RecordingAdapter()
        home = _make_home(chat_id="99999", thread_id="1", chat_type="dm")
        adapter.gateway_runner = _StubRunner(adapters={Platform.TELEGRAM: tg}, home=home, store=_StubStore([]))
        adapter.handle_message = AsyncMock()

        with patch.object(ha_mod, "_GATEWAY_SILENCE_MARKERS", None):
            await adapter._handle_ha_event(_make_event("sensor.door", "closed", "open"))

        assert len(tg.sent) == 1
        assert tg.sent[0][0] == "-1001234567890"
        assert tg.sent[0][2] == {"thread_id": "35"}
        adapter.handle_message.assert_not_called()
