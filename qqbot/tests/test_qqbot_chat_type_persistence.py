"""chat_id -> chat type survives a gateway restart and keeps the most recently seen chats."""
import json
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from qqbot_plugin.adapter import QQAdapter

CFG = PlatformConfig(enabled=True, extra={"app_id": "app1", "client_secret": "sec1"})


async def _inbound(bot, chat_id, kind="group"):
    bot.handle_message = AsyncMock()
    await bot._ingest({}, "m-" + chat_id, "hi", [], "1", chat_id=chat_id, qq_chat_type=kind)


@pytest.mark.asyncio
async def test_chat_type_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    await _inbound(QQAdapter(CFG), "g1")
    assert QQAdapter(CFG)._guess_chat_type("g1") == "group"


@pytest.mark.asyncio
async def test_active_chat_is_not_evicted_by_newer_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    bot = QQAdapter(CFG)
    for i in range(500):
        await _inbound(bot, f"g{i}")
    await _inbound(bot, "g0")  # oldest chat speaks again, type unchanged
    await _inbound(bot, "g500")  # pushes the map past the bound
    saved = json.loads((tmp_path / "qqbot_chat_types.json").read_text())
    assert "g0" in saved and "g1" not in saved
