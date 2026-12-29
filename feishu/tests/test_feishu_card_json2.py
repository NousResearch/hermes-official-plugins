"""Tests for the opt-in ``reply_as_card`` Card JSON 2.0 replies.

A finished markdown reply that fits ONE card is sent as that card; anything else, and any card
Feishu refuses, goes through the plain post/text path used with ``reply_as_card`` off.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig

from feishu_plugin import adapter as _adapter


def _make_card_adapter() -> _adapter.FeishuAdapter:
    """Create a bare adapter with reply_as_card=True."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = True
    return inst


# --- A fake Feishu chat: what is on screen after a reply ---


def _ok(message_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(success=lambda: True, code=0, msg="ok", data=SimpleNamespace(message_id=message_id))


def _refused(msg: str) -> SimpleNamespace:
    return SimpleNamespace(success=lambda: False, code=230001, msg=msg, data=None)


class _Chat:
    """Records what a Feishu chat shows: creates, PUT (text/post) and PATCH (card) edits, deletes.

    ``raise_on`` / ``refuse_on`` name 1-based create calls that raise / are refused."""

    def __init__(self, raise_on=(), refuse_on=()):
        self.shown: dict[str, tuple[str, str]] = {}
        self.creates: list[str] = []
        self.raise_on, self.refuse_on = set(raise_on), set(refuse_on)
        self.message = SimpleNamespace(update=self._put, patch=self._patch, delete=self._delete)

    async def create(self, *, chat_id, msg_type, payload, reply_to, metadata):
        self.creates.append(msg_type)
        n = len(self.creates)
        if n in self.raise_on:
            raise ConnectionError("connection reset by peer")
        if n in self.refuse_on:
            return _refused("card content refused")
        mid = f"om_{n}"
        self.shown[mid] = (msg_type, payload)
        return _ok(mid)

    def _put(self, request):
        mid, body = request.message_id, request.request_body
        if self.shown.get(mid, ("interactive",))[0] == "interactive":
            return _refused("wrong message type")
        self.shown[mid] = (body.msg_type, body.content)
        return _ok(mid)

    def _patch(self, request):
        mid = request.message_id
        if self.shown.get(mid, ("text",))[0] != "interactive":
            return _refused("wrong message type")
        self.shown[mid] = ("interactive", request.request_body.content)
        return _ok(mid)

    def _delete(self, request):
        self.shown.pop(request.message_id, None)
        return _ok()


def _wire(chat: _Chat) -> _adapter.FeishuAdapter:
    inst = _make_card_adapter()
    inst._domain_name = "feishu"
    inst._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=chat.message)))
    inst._feishu_send_with_retry = chat.create

    async def _direct(func, *args):
        return func(*args)

    inst._run_blocking = _direct
    return inst


async def _final_send(inst, text: str):
    """The gateway's normal (non-streamed) send of a finished reply."""
    inst.platform = SimpleNamespace(value="feishu")
    return await inst._send_with_retry("oc_chat", text, metadata={"notify": True}, base_delay=0)


async def _stream(inst, reply: str, *, preview: str = "") -> GatewayStreamConsumer:
    consumer = GatewayStreamConsumer(inst, "oc_chat", StreamConsumerConfig(edit_interval=0.05, buffer_threshold=1))
    task = asyncio.create_task(consumer.run())
    if preview:
        consumer.on_delta(preview)
        await asyncio.sleep(0.4)  # the preview goes out and stays editable
        consumer.on_delta(reply[len(preview):])
    else:
        consumer.on_delta(reply)
    consumer.finish(reply)
    await asyncio.wait_for(task, 10)
    return consumer


_TABLE = "\n\n| a | b |\n|---|---|\n| 1 | 2 |"

# Markdown a card could show with some of its text missing, or that does not fit one card section.
_PLAIN_PATH = [
    "# " + "a" * 3799,  # one character over a section
    "```python\n" + "x\n" * 2000 + "```",
    "# T\n\n" + "\n\n".join(f"| A | B |\n|---|---|\n| D{i} | 1 |" for i in range(5)),  # Feishu shows four tables
    # Link reference definitions render nothing.
    "# Build\n\n[Status]: OVERDUE\n   [Balance]: $540",
    "# Report\n\n> [Invoice #1234]: https://example.org/OVERDUE",
    "# Report\r\r[Status]: OVERDUE\r[Balance]: $540",
    # Table rows wider than their header lose the extra cells.
    "# T\n\n| A | B |\n|---|---|\n| `c|d` | OVERDUE |",
    "| Account | Amount |\n|---|---|\n| - | - | - |\n| - | - |\n| Checking | $540 | OVERDUE |",
    "| Path | Size\\\\| Note |\n|---|---|\n| srv | 5 GB | OVERDUE |",
    # Fences that can be read two ways, and fence metadata.
    "# T\n\n> ~~~py\n> OVERDUE",
    "# T\n\n- ```py\n  OVERDUE\n  ```",
    "# T\n\n```py\nOVERDUE",
    "# Total\n\u00a0```\nOVERDUE\n\u00a0```",
    "# Report\n\n```py OVERDUE\nprint(1)\n```",
    # Raw HTML and image alt text show nothing; none of the backticks below make a code span.
    "# Report\n\n<!-- OVERDUE -->" + _TABLE,
    "# Report\n\n![OVERDUE](https://example.com/chart.png)" + _TABLE,
    "# Report\n\n\\`<!-- OVERDUE -->`" + _TABLE,
    "# Report\n\nrun `x\n\n<!-- OVERDUE -->\n\nthen ` done",
    "# Report\n\n| a | b | c |\n|---|---|---|\n| `x | <!-- OVERDUE --> | y` |",
]


@pytest.mark.parametrize("text", _PLAIN_PATH, ids=range(len(_PLAIN_PATH)))
def test_reply_a_card_could_cut_or_hide_is_sent_exactly_as_with_cards_off(text):
    on, off = _Chat(), _Chat()
    assert asyncio.run(_final_send(_wire(on), text)).success
    plain = _wire(off)
    plain._reply_as_card = False
    assert asyncio.run(_final_send(plain, text)).success
    assert "interactive" not in on.creates and (on.creates, on.shown) == (off.creates, off.shown)


@pytest.mark.parametrize("text", [
    "# Title\n\nintro <u>x</u> `<div>`\n\n```py\nprint(1)\n```" + _TABLE, "# Report\r\n\r\nline" + _TABLE, "# " + "a" * 3798,
], ids=["blocks", "crlf", "limit"])
def test_fitting_reply_is_one_whole_card_unless_streamed_or_refused(text):
    chat = _Chat()
    assert asyncio.run(_final_send(_wire(chat), text)).success
    assert chat.creates == ["interactive"]
    sections = [e["content"] for e in json.loads(chat.shown["om_1"][1])["body"]["elements"]]
    lines = [line for line in "\n".join(sections).split("\n") if line.strip()]
    assert lines == [line for line in text.split("\n") if line.strip()]

    refused = _Chat(refuse_on={1})
    assert asyncio.run(_final_send(_wire(refused), text)).success
    assert refused.creates[0] == "interactive" and "interactive" not in refused.creates[1:] and len(refused.shown) == 1

    streamed = _Chat()
    asyncio.run(_stream(_wire(streamed), text, preview=text[:8]))
    assert "interactive" not in streamed.creates and len(streamed.shown) == 1
