"""Send idempotency: one uuid per logical send, reused by its retries, never shared between sends.

Feishu drops a second message request carrying the same ``uuid`` for an hour. A retry after a
slow-but-delivered attempt must reuse the first attempt's uuid (so it is deduplicated), while two
separate sends of identical text must not collide (the second reply would silently vanish).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from feishu_helpers import make_adapter_skeleton


def _make_send_capturing_adapter(fail_first: int = 0) -> tuple[Any, list[str]]:
    adapter = make_adapter_skeleton()
    adapter._domain_name = "feishu"
    captured: list[str] = []
    calls = {"n": 0}

    def _fake_create_body(*, receive_id: str, msg_type: str, content: str, uuid_value: str) -> Any:
        captured.append(uuid_value)
        return SimpleNamespace()

    async def _fake_run_blocking(fn: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] <= fail_first:
            raise ConnectionError("read timed out")
        return SimpleNamespace(success=lambda: True)

    adapter._build_create_message_body = _fake_create_body  # type: ignore[method-assign]
    adapter._build_create_message_request = lambda *a, **k: None  # type: ignore[method-assign]
    adapter._run_blocking = _fake_run_blocking  # type: ignore[method-assign]
    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(create=None))))
    return adapter, captured


def _payload(text: str) -> str:
    return json.dumps({"text": text}, ensure_ascii=False)


async def test_retries_of_one_send_reuse_its_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    import feishu_plugin.adapter as feishu_module

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(feishu_module.asyncio, "sleep", _no_sleep)
    adapter, captured = _make_send_capturing_adapter(fail_first=2)
    await adapter._feishu_send_with_retry(chat_id="oc_1", msg_type="text", payload=_payload("hello"), reply_to=None, metadata=None)
    assert len(captured) == 3 and len(set(captured)) == 1


async def test_identical_separate_sends_get_distinct_uuids() -> None:
    adapter, captured = _make_send_capturing_adapter()
    for _ in range(2):
        await adapter._feishu_send_with_retry(chat_id="oc_1", msg_type="text", payload=_payload("Done."), reply_to=None, metadata=None)
    assert len(captured) == 2 and captured[0] != captured[1]
