"""Deterministic send UUIDs: an identical payload must always map to one idempotency key.

Feishu deduplicates message creates/replies by their ``uuid``. A fresh random
``uuid.uuid4()`` per attempt turned any retry that also succeeded server-side
(``_feishu_send_with_retry`` backoff, flood-control retries) into a duplicate
delivery. Deriving the default from the payload makes every retry of the same
content collide server-side and get dropped instead of delivered twice.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any


from feishu_helpers import make_adapter_skeleton


def _make_send_capturing_adapter() -> tuple[Any, list[dict[str, Any]]]:
    """Skeleton adapter whose create/reply builders record the uuid_value they got."""
    adapter = make_adapter_skeleton()
    captured: list[dict[str, Any]] = []

    def _fake_create_body(*, receive_id: str, msg_type: str, content: str, uuid_value: str) -> Any:
        captured.append({"path": "create", "uuid_value": uuid_value})
        return SimpleNamespace(receive_id=receive_id, msg_type=msg_type, content=content, uuid_value=uuid_value)

    def _fake_reply_body(*, content: str, msg_type: str, reply_in_thread: bool, uuid_value: str) -> Any:
        captured.append({"path": "reply", "uuid_value": uuid_value})
        return SimpleNamespace(content=content, msg_type=msg_type, uuid_value=uuid_value)

    def _fake_request(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(body=args[-1])

    async def _fake_run_blocking(fn: Any, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(success=lambda: True)

    adapter._build_create_message_body = _fake_create_body  # type: ignore[method-assign]
    adapter._build_reply_message_body = _fake_reply_body  # type: ignore[method-assign]
    adapter._build_create_message_request = _fake_request  # type: ignore[method-assign]
    adapter._build_reply_message_request = _fake_request  # type: ignore[method-assign]
    adapter._run_blocking = _fake_run_blocking  # type: ignore[method-assign]
    adapter._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(
            message=SimpleNamespace(create=object(), reply=object()),
        )),
    )
    return adapter, captured


def _payload(text: str) -> str:
    return json.dumps({"text": text}, ensure_ascii=False)


async def test_same_payload_maps_to_same_uuid() -> None:
    adapter, captured = _make_send_capturing_adapter()
    payload = _payload("hello")
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload=payload, reply_to=None, metadata=None)
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload=payload, reply_to=None, metadata=None)
    assert [c["uuid_value"] for c in captured] == [uuid.uuid5(uuid.NAMESPACE_DNS, payload).hex] * 2


async def test_different_payload_maps_to_different_uuid() -> None:
    adapter, captured = _make_send_capturing_adapter()
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload=_payload("hello"), reply_to=None, metadata=None)
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload=_payload("hello again"), reply_to=None, metadata=None)
    first, second = (c["uuid_value"] for c in captured)
    assert first and second and first != second


async def test_explicit_uuid_value_wins() -> None:
    adapter, captured = _make_send_capturing_adapter()
    await adapter._send_raw_message(
        chat_id="oc_1", msg_type="text", payload=_payload("hello"), reply_to=None, metadata=None,
        uuid_value="explicit-idempotency-key",
    )
    assert captured[0]["uuid_value"] == "explicit-idempotency-key"


async def test_reply_path_is_deterministic_too() -> None:
    adapter, captured = _make_send_capturing_adapter()
    payload = _payload("thread reply")
    metadata = {"thread_id": "omt_1", "reply_to_message_id": "om_1"}
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload=payload, reply_to=None, metadata=metadata)
    await adapter._send_raw_message(chat_id="oc_1", msg_type="text", payload=payload, reply_to=None, metadata=metadata)
    assert [c["path"] for c in captured] == ["reply", "reply"]
    assert [c["uuid_value"] for c in captured] == [uuid.uuid5(uuid.NAMESPACE_DNS, payload).hex] * 2
