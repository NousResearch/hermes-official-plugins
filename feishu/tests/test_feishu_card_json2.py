"""Tests for the opt-in ``reply_as_card`` Card JSON 2.0 replies.

A finished markdown reply that fits ONE card is sent as that card; anything else, and any card
Feishu refuses, goes through the plain post/text path used with ``reply_as_card`` off.
"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig

from feishu_plugin import adapter as _adapter

BULB = "\U0001F4A1"


def _make_card_adapter() -> _adapter.FeishuAdapter:
    """Create a bare adapter with reply_as_card=True."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = True
    return inst


# --- Markdown detection (default path unchanged) ---


def test_markdown_hint_re_does_not_match_emoji_shortcode():
    """_MARKDOWN_HINT_RE should NOT match emoji shortcodes like :HOST: — only _CARD_HINT_RE should."""
    text = "Set :HOST: first before proceeding."
    assert not _adapter._MARKDOWN_HINT_RE.search(text), \
        "_MARKDOWN_HINT_RE should not match emoji shortcodes; that changes default-path behavior"
    assert _adapter._CARD_HINT_RE.search(text), \
        "_CARD_HINT_RE should match emoji shortcodes"


def test_markdown_hint_re_does_not_match_card_xml_tags():
    """_MARKDOWN_HINT_RE should NOT match Card XML tags like <font> — only _CARD_HINT_RE should."""
    text = "use <font color='red'>red</font> here"
    assert not _adapter._MARKDOWN_HINT_RE.search(text), \
        "_MARKDOWN_HINT_RE should not match <font> tags"


def test_wants_card_matches_both():
    """_wants_card should detect both markdown hints and card-only patterns."""
    assert _adapter._wants_card("# Hello\n\nWorld")
    assert _adapter._wants_card("Done :THUMBSUP:")
    assert not _adapter._wants_card("Just plain text")


def test_default_path_unchanged_for_emoji_text():
    """With reply_as_card=False, text with :HOST: should stay as 'text', not become 'post'."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = False
    msg_type, _ = inst._build_outbound_payload("Set :HOST: first")
    assert msg_type == "text", f"Expected 'text' but got '{msg_type}' — default path changed"


# --- One card: long code blocks and tables stay inside it ---


def test_long_code_block_closes_and_reopens_fence():
    """A code block over _CARD_MD_ELEMENT_MAX_CHARS is cut at lines, each section fenced."""
    lines = [f"line_{i} = 'x' * 100  # padding comment here to make this line long enough" for i in range(100)]
    content = "```python\n" + "\n".join(lines) + "\n```"

    elements = _adapter._build_markdown_card_elements(content)
    assert len(elements) >= 2, f"Expected split, got {len(elements)} element(s)"
    for el in elements:
        assert el["content"].startswith("```python") and el["content"].endswith("```")
    assert _adapter._single_card_payload(content) is not None


def test_long_table_repeats_header():
    """A table over _CARD_MD_ELEMENT_MAX_CHARS should repeat header+separator in each section."""
    header = "| Column A | Column B | Column C |"
    separator = "|----------|----------|----------|"
    rows = [f"| val_{i:04d} | data_{i:04d} | info_{i:04d} |" for i in range(200)]
    content = header + "\n" + separator + "\n" + "\n".join(rows)

    elements = _adapter._build_markdown_card_elements(content)
    assert len(elements) >= 2, f"Expected split, got {len(elements)} element(s)"
    for i, el in enumerate(elements):
        lines_in_el = el["content"].strip().split("\n")
        assert lines_in_el[0].startswith("| Column A"), f"Element {i} lacks the header"
        assert lines_in_el[1].startswith("|---"), f"Element {i} lacks the separator"


def test_table_header_never_stranded_from_its_first_row():
    """A section cut never leaves a table header (or header + separator) without its first row:
    they move together into the next section, or the reply is not sent as a card."""
    for n in range(3700, 3800):
        text = "# " + "a" * n + "\n\n| A | B |\n|---|---|\n| 1 | 2 |"
        payload = _adapter._single_card_payload(text)
        if payload is None:
            continue
        sections = [e["content"] for e in json.loads(payload)["body"]["elements"]]
        table = [s for s in sections if "| A | B |" in s]
        assert len(table) == 1 and "| A | B |\n|---|---|\n| 1 | 2 |" in table[0], (n, [s[-30:] for s in sections])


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

    def visible(self) -> str:
        """Every string shown on screen, all messages joined."""
        def leaves(node):
            if isinstance(node, str):
                yield node
            elif isinstance(node, dict):
                for value in node.values():
                    yield from leaves(value)
            elif isinstance(node, list):
                for value in node:
                    yield from leaves(value)
        return "\n".join(s for _, payload in self.shown.values() for s in leaves(json.loads(payload)))

    def cards(self) -> list[str]:
        return [payload for kind, payload in self.shown.values() if kind == "interactive"]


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


def _assert_one_card_at_most(chat: _Chat) -> None:
    for card in chat.cards():
        assert len(card.encode("utf-8")) <= _adapter._CARD_PAYLOAD_MAX_BYTES, len(card.encode("utf-8"))
        elements = json.loads(card)["body"]["elements"]
        assert elements and all(e["content"].strip() for e in elements), "empty card on screen"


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


def test_streamed_reply_too_big_for_one_card_is_shown_exactly_once():
    """A streamed reply over one card's budget, with a send failing mid-reply, shows once.

    The reported heading of 7,400 bulbs fits the stream budget but not one card (~29.6 KB).
    Splitting it over several cards made a failed second card resend the first, whether the
    reply was a preview being edited or a first send.  Now it never becomes a card at all.
    """
    reply = "# " + BULB * 7400
    for raise_on, preview in (({2}, "# " + BULB * 10), ({2, 3}, "")):
        chat = _Chat(raise_on=raise_on)
        consumer = asyncio.run(_stream(_wire(chat), reply, preview=preview))
        assert chat.visible().count(BULB) == 7400, (raise_on, chat.creates, chat.visible().count(BULB))
        assert consumer.final_content_delivered
        _assert_one_card_at_most(chat)


def test_streamed_reply_is_identical_with_cards_on_or_off():
    """Cards are for non-streamed sends only: every streamed reply (preview edits, a reply split
    over several messages, a preamble before a segment break) is byte-identical to cards off,
    which is the plain post/text path of main.  It used to replace a fitting preview with a card,
    and a lost acknowledgement then left the answer on screen twice."""
    fits = "# Report\n\n" + "| a | b |\n|---|---|\n" + "".join(f"| {i} | {BULB} |\n" for i in range(40))
    long = ("# MARK heading and more text.\n" * 401).strip()

    async def run(card: bool, text: str, preview: str, preamble: bool) -> _Chat:
        chat = _Chat()
        inst = _wire(chat)
        inst._reply_as_card = card
        if not preamble:
            await _stream(inst, text, preview=preview)
            return chat
        consumer = GatewayStreamConsumer(inst, "oc_chat", StreamConsumerConfig(edit_interval=0.05, buffer_threshold=1))
        task = asyncio.create_task(consumer.run())
        consumer.on_delta("# Checking now.")
        consumer.on_segment_break()
        await asyncio.sleep(0.35)
        consumer.on_delta(text)
        consumer.finish(text)
        await asyncio.wait_for(task, 10)
        return chat

    for text, preview, preamble in ((fits, "# Report\n\n| a", False), (fits, "", False),
                                    (long, "", False), (long, long[:60], False), (fits, "", True)):
        on, off = (asyncio.run(run(card, text, preview, preamble)) for card in (True, False))
        assert "interactive" not in on.creates, (preview, preamble, on.creates)
        assert (on.creates, on.shown) == (off.creates, off.shown), (preview, preamble)


def test_card_never_built_from_unrepresentable_markup_and_refusal_falls_back_once():
    """Markup one card cannot hold goes whole through the plain path; a refused card too, once."""
    unrepresentable = [
        "```" + "a" * 3792 + "\nx\n```",  # fence opener longer than a section: was an empty card
        "```" + "a" * 3791 + "\nxx\n```",  # was a ValueError
        "# " + "a" * 3779 + " [manual](https://example.org/guide)",  # was a link cut in two
        "|" + BULB * 3699 + "|a|\n|---|---|\n|" + BULB * 3499 + "|b|",  # was a 28,999-byte card
        "```python\n" + "x" * 3785 + "```\nprint(1)\n```",
    ]
    for text in unrepresentable:
        chat = _Chat()
        sent = asyncio.run(_final_send(_wire(chat), text))
        assert sent.success, sent.error
        assert "interactive" not in chat.creates, (text[:20], chat.creates)

    fits = "# Title\n\n" + "word " * 300
    chat = _Chat(refuse_on={1})
    sent = asyncio.run(_final_send(_wire(chat), fits))
    assert sent.success, sent.error
    assert chat.creates == ["interactive", "post"], chat.creates
    assert chat.visible().count("word") == 300


def test_readme_enable_snippet_turns_cards_on_and_default_is_off():
    """The README's config snippet must reach the real setting; unset stays off."""
    import pathlib

    from ruamel.yaml import YAML

    readme = (pathlib.Path(_adapter.__file__).parent / "README.md").read_text(encoding="utf-8")
    blocks = [b for b in re.findall(r"```yaml\n(.*?)```", readme, re.S) if "reply_as_card" in b]
    assert len(blocks) == 1, blocks
    extra = YAML(typ="safe").load(blocks[0])["platforms"]["feishu"]["extra"]
    assert _adapter.FeishuAdapter._load_settings(extra).reply_as_card is True
    assert _adapter.FeishuAdapter._load_settings({}).reply_as_card is False
