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
    """_MARKDOWN_HINT_RE should NOT match emoji shortcodes like :HOST:."""
    text = "Set :HOST: first before proceeding."
    assert not _adapter._MARKDOWN_HINT_RE.search(text), \
        "_MARKDOWN_HINT_RE should not match emoji shortcodes; that changes default-path behavior"


def test_markdown_hint_re_does_not_match_card_xml_tags():
    """_MARKDOWN_HINT_RE should NOT match Card XML tags like <font> — only _CARD_HINT_RE should."""
    text = "use <font color='red'>red</font> here"
    assert not _adapter._MARKDOWN_HINT_RE.search(text), \
        "_MARKDOWN_HINT_RE should not match <font> tags"




def test_default_path_unchanged_for_emoji_text():
    """With reply_as_card=False, text with :HOST: should stay as 'text', not become 'post'."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = False
    msg_type, _ = inst._build_outbound_payload("Set :HOST: first")
    assert msg_type == "text", f"Expected 'text' but got '{msg_type}' — default path changed"


# --- One card section or the plain path: nothing is ever cut ---


def test_reply_longer_than_one_section_is_never_a_card():
    """Only a reply that fits ONE markdown section (3,800 chars) becomes a card; a longer one,
    code block or table included, goes whole through the plain path instead of being cut."""
    code = "```python\n" + "\n".join(f"line_{i} = 'x' * 100  # padding" for i in range(200)) + "\n```"
    assert len(code) > _adapter._CARD_MD_ELEMENT_MAX_CHARS
    assert _adapter._single_card_payload(code) is None
    short = "# Title\n\n```python\nprint(1)\n```\n\n| A | B |\n|---|---|\n| 1 | 2 |"
    elements = json.loads(_adapter._single_card_payload(short))["body"]["elements"]
    assert [e.get("text_size") for e in elements] == [None, "notation", None]
    edge = "# " + "a" * (_adapter._CARD_MD_ELEMENT_MAX_CHARS - 2)
    assert _adapter._single_card_payload(edge) is not None
    assert _adapter._single_card_payload(edge + "a") is None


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


def test_table_data_is_delivered_exactly_once():
    """A table is never cut across card sections: it sits whole in one section, or the whole reply
    goes through the plain post path.  Repeating headers across sections promoted data rows to
    headers (a ``| - | pending |`` row read as a separator) and showed them twice."""
    rows = "| Item | B |\n|---|---|\n| Invoice #1234 | $55 |\n"
    replies = [
        rows + "| - | pending |\n| paid | ok |\n| " + "x" * 3714 + " | end |",
        rows + "|   | pending |\n" + "| paid | ok |\n" * 310,
    ] + ["# " + "a" * n + "\n\n" + rows + "| - | pending |" for n in range(3740, 3801)]
    for text in replies:
        chat = _Chat()
        assert asyncio.run(_final_send(_wire(chat), text)).success
        shown = chat.visible()
        assert [shown.count(s) for s in ("| Item | B |", "Invoice #1234", "$55", "pending")] == [1] * 4, (
            len(text), chat.creates, shown.count("Invoice #1234"))
        for card in chat.cards():
            sections = [e["content"] for e in json.loads(card)["body"]["elements"]]
            assert any(rows + "| - | pending |" in s for s in sections), [s[-40:] for s in sections]


def test_no_section_is_a_table_header_without_rows():
    """Text after a table's last row is never given that table's header again."""
    for n in range(3740, 3800):
        chat = _Chat()
        text = "| A | B |\n|---|---|\n| " + "x" * n + " | end |\n\nConclusion."
        assert asyncio.run(_final_send(_wire(chat), text)).success
        assert chat.visible().count("| A | B |") == 1, (n, chat.creates)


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
        # five tables: Feishu holds at most four per markdown element (separator rows counted loosely)
        "# Title\n\n" + "\n\n".join(f"| Item | B |\n|---|---|\n| DATA{i} | 1 |" for i in range(5)),
        "# Title\n\n" + "\n\n".join(f"| Item |\n|---\n| DATA{i} |" for i in range(5)),
        "# Title\n\n" + "\n\n".join(f"> | Item | B |\n> |---|---|\n> | DATA{i} | 1 |" for i in range(5)),
        # a fence after a container prefix, or left open, could be read two ways
        "# Title\n\n> ~~~py\n> x",
        "# Title\n\n> ````py\n> x",
        "# Title\n\n- ```py\n  x\n  ```",
        "    ```py\nx\n```",
        # a row wider than its header: the client drops the extra cells (a pipe in a code span splits too)
        "# Title\n\n| A | B |\n|---|---|\n| `c|d` | row1 |",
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


def test_reply_whose_markdown_could_hide_text_keeps_the_plain_path():
    """A card is used only for real markdown that keeps every line: emoji shortcodes alone never make
    one, and a line CommonMark reads as a link reference definition (``[Status]: FAILED``) renders
    nothing, so the failure and balance lines would vanish from a card.  Such replies are sent exactly
    as with cards off."""
    replies = ["Build :DONE:\n\n[Status]: FAILED\n[Balance]: $540",
               "# Build :DONE:\n\n[Status]: FAILED\n   [Balance]: $540",
               "# Report\n\n> [Invoice #1234]: https://example.org/:DONE:"]
    for text in replies:
        on, off = _Chat(), _Chat()
        assert asyncio.run(_final_send(_wire(on), text)).success
        inst = _wire(off)
        inst._reply_as_card = False
        assert asyncio.run(_final_send(inst, text)).success
        assert "interactive" not in on.creates and (on.creates, on.shown) == (off.creates, off.shown), text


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


def _nonblank(text: str) -> list[str]:
    return [line for line in text.split("\n") if line.strip()]


def test_card_shows_every_source_line_once_property():
    """Randomized replies (tables with and without outer pipes, indented tables, separators in
    the body, inline code spans that look like fences, real fences, headings, blank lines) around
    the one-section limit: a card's sections hold the reply's non-blank lines exactly once and in
    order, every table sits whole in one section, and anything else is sent through the plain path."""
    import random

    rng = random.Random(640)
    counts = {"card": 0, "post": 0}
    for i in range(400):
        rows = [rng.choice(["| Product | Cost |", "Product | Cost", "  | Product | Cost |"]),
                rng.choice(["|---|---|", "| :--- | ---: |", "--- | ---", "|:-:|-|"])]
        for j in range(rng.choice([1, 4, 25])):
            cell = rng.choice(["-", "   ", ":---:", r"a\|b", "`c|d`", BULB, "a"])
            rows.append(f"| {cell} | row{j} |")
        if i % 13 == 0:
            rows.insert(3, "|---|---|")
        table = "\n".join(rows)
        prefix = rng.choice(["# title", "```invoice123```", "## intro\n\n```py\nprint(12)\n```",
                             "```Invoice #1234```\n", "# heading\n\n", "  ```py\nx\n  ```", "~~~\n```\n~~~"])
        filler = "Z" * rng.choice([0, 10, 2000, rng.randrange(3000, 3800)])
        text = prefix + "\n" + filler + "\n\n" + table + "\n\nEnd."
        chat = _Chat()
        assert asyncio.run(_final_send(_wire(chat), text)).success
        cards = chat.cards()
        assert len(cards) <= 1 and len(chat.creates) == 1, chat.creates
        if not cards:
            counts["post"] += 1
            continue
        counts["card"] += 1
        assert len(cards[0].encode("utf-8")) <= _adapter._CARD_PAYLOAD_MAX_BYTES
        sections = [e["content"] for e in json.loads(cards[0])["body"]["elements"]]
        assert sections and all(s.strip() and len(s) <= _adapter._CARD_MD_ELEMENT_MAX_CHARS for s in sections)
        assert _nonblank("\n".join(sections)) == _nonblank(text), (prefix, [s[:30] for s in sections])
        assert any(table in s for s in sections), (prefix, [s[:30] for s in sections])
    assert counts["card"] > 50 and counts["post"] > 50, counts


def test_separator_row_inside_a_table_keeps_the_plain_path():
    """A separator-like row that follows a table's data rows is a row the client drops or reads as a
    new header: ``| - | - |`` after two data rows made the client render one column and lose the
    OVERDUE cell.  Such a reply goes through the plain path instead of a card."""
    replies = [
        "| Account | Amount |\n|---|---|\n| - | - | - |\n| - | - |\n| Checking | $540 | OVERDUE |",
        "| x | OVERDUE |\n|-|\n---\n| x | OVERDUE |\nOVERDUE 3 rows",
        "| Account | Amount |\n|---|---|\n| Checking | $540 |\n| - | - |",
    ]
    for text in replies:
        on, off = _Chat(), _Chat()
        assert asyncio.run(_final_send(_wire(on), text)).success
        inst = _wire(off)
        inst._reply_as_card = False
        assert asyncio.run(_final_send(inst, text)).success
        assert "interactive" not in on.creates, (text[:30], on.creates)
        assert (on.creates, on.shown) == (off.creates, off.shown), text[:30]


def test_raw_html_image_markdown_and_lone_cr_keep_the_plain_path():
    """Outside code, a card shows nothing for raw HTML (a comment, CDATA, a processing instruction, a
    declaration, a tag) and never shows an image's alt text, and the guards split lines on ``\\n``
    only so a lone ``\\r`` hides every line after it.  All of these keep the plain path; the card's own
    ``<u>`` tag, a ``<`` inside code, and a CRLF line ending still make a card."""
    plain = [
        "# Report\r\r[Status]: FAILED\r[Balance]: $540",
        "# Report\n\n<!-- OVERDUE -->\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\n<![CDATA[OVERDUE]]>\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\n<?php echo OVERDUE; ?>\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\n<!DOCTYPE x>\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\n<details><summary>OVERDUE</summary></details>\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\n![OVERDUE](https://example.com/chart.png)\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\nif a < b then\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        # Not code spans: an escaped backtick, a span across paragraphs, a span across table cells.
        "# Report\n\n\\`<!-- OVERDUE -->`\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\nrun `x\n\n<!-- OVERDUE -->\n\nthen ` done",
        "# Report\n\n| a | b | c |\n|---|---|---|\n| `x | <!-- OVERDUE --> | y` |",
        "# Report\n\n```py OVERDUE\nprint(1)\n```",
        # A pipe right after a backslash run: the guard counts cells by backslash pairs, the table
        # parser treats any pipe after a backslash as escaped, so the last cell would be dropped.
        "| Path | Size\\\\| Note |\n|---|---|\n| srv | 5 GB | OVERDUE |",
    ]
    for text in plain:
        on = _Chat()
        assert asyncio.run(_final_send(_wire(on), text)).success
        assert "interactive" not in on.creates, (text[:30], on.creates)
    cards = [
        "# Report\n\n<u>OVERDUE</u>\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\nuse `<div>` for that\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\n\n```html\n<!-- OVERDUE -->\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |",
        "# Report\r\n\r\n| a | b |\r\n|---|---|\r\n| 1 | 2 |",
    ]
    for text in cards:
        on = _Chat()
        assert asyncio.run(_final_send(_wire(on), text)).success
        assert on.creates == ["interactive"], (text[:30], on.creates)


def test_fence_indented_with_unicode_whitespace_is_read_the_same_way():
    """CommonMark counts any Unicode whitespace as indentation, so a fence after a no-break space or
    an em space is a fence.  The guards only knew ``[ \\t]``: a no-break-space fence could still be
    sent as a card after the client's own normalisation, and the em-space one was misread."""
    for indent in ("\u00a0", "\u2003", "\u2009"):
        text = "Total\n" + indent + "```\nOVERDUE\n" + indent + "```"
        assert _adapter._single_card_payload(text) is None, repr(indent)
        on = _Chat()
        assert asyncio.run(_final_send(_wire(on), text)).success
        assert "interactive" not in on.creates, (repr(indent), on.creates)
        assert on.visible().count("OVERDUE") == 1, on.visible()
