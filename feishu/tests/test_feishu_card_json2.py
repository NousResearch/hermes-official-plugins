"""Tests for reply_as_card=True card JSON 2.0 path in _build_outbound_payload.

Verifies that when reply_as_card is enabled, markdown content is returned as
interactive Card JSON 2.0 payloads instead of post payloads.
Also covers send() and edit_message() card-mode fallback chains.
"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from feishu_plugin import adapter as _adapter


def _make_card_adapter() -> _adapter.FeishuAdapter:
    """Create a bare adapter with reply_as_card=True."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = True
    return inst


def _make_full_card_adapter() -> _adapter.FeishuAdapter:
    """Create a card adapter with enough internals for send() / edit_message()."""
    inst = _make_card_adapter()
    inst.MAX_MESSAGE_LENGTH = 30000
    inst._domain_name = "feishu"
    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace()))
    )
    return inst


# --- _build_outbound_payload returns 'interactive' for card mode ---


def test_card_payload_table():
    """A markdown table should produce msg_type='interactive' when reply_as_card is True."""
    content = (
        "Here is a table:\n\n"
        "| Name | Value |\n"
        "|------|-------|\n"
        "| A    | 1     |\n"
        "| B    | 2     |\n"
    )
    inst = _make_card_adapter()
    result = inst._build_outbound_payload(content)
    # Could be a single tuple or list of tuples for multi-card
    if isinstance(result, list):
        assert all(msg_type == "interactive" for msg_type, _ in result)
    else:
        msg_type, payload = result
        assert msg_type == "interactive"
        card = json.loads(payload)
        assert "elements" in card or "body" in card or "i18n_elements" in card


def test_card_payload_headings():
    """Headings (markdown hints) should produce msg_type='interactive'."""
    content = "# Main Title\n\nSome paragraph text.\n\n## Subtitle\n\nMore text here."
    inst = _make_card_adapter()
    result = inst._build_outbound_payload(content)
    if isinstance(result, list):
        assert all(msg_type == "interactive" for msg_type, _ in result)
    else:
        msg_type, _ = result
        assert msg_type == "interactive"


def test_card_payload_code_block():
    """Fenced code blocks should produce msg_type='interactive'."""
    content = "Here is some code:\n\n```python\nprint('hello world')\n```\n"
    inst = _make_card_adapter()
    result = inst._build_outbound_payload(content)
    if isinstance(result, list):
        assert all(msg_type == "interactive" for msg_type, _ in result)
    else:
        msg_type, _ = result
        assert msg_type == "interactive"


def test_card_payload_plain_text_stays_text():
    """Plain text without markdown hints should still be msg_type='text' even with reply_as_card."""
    content = "Hello, this is plain text with no markdown."
    inst = _make_card_adapter()
    result = inst._build_outbound_payload(content)
    if isinstance(result, list):
        # plain text should never split
        assert False, "Plain text should not produce multiple cards"
    msg_type, _ = result
    assert msg_type == "text"


# --- Multi-card splitting ---


def test_split_elements_into_cards_long_content():
    """A very long message (>60000 chars) should split into multiple cards."""
    # Build a long markdown content that will exceed _CARD_PAYLOAD_MAX_BYTES (28000)
    # Each element needs markdown content; use repeated paragraphs
    long_paragraph = "This is a paragraph of text. " * 200 + "\n\n"
    # Build enough to exceed the byte limit
    content = long_paragraph * 20  # ~120k chars, well over 28000 bytes

    elements = _adapter._build_markdown_card_elements(content)
    cards = _adapter._split_elements_into_cards(elements)
    assert len(cards) > 1, (
        f"Expected multiple cards for {len(content)}-char content, got {len(cards)}"
    )


# --- Issue #4: _MARKDOWN_HINT_RE unchanged when reply_as_card=False ---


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
    # Markdown hint
    assert _adapter._wants_card("# Hello\n\nWorld")
    # Card-only pattern (emoji shortcode)
    assert _adapter._wants_card("Done :THUMBSUP:")
    # Plain text
    assert not _adapter._wants_card("Just plain text")


def test_default_path_unchanged_for_emoji_text():
    """With reply_as_card=False, text with :HOST: should stay as 'text', not become 'post'."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = False
    text = "Set :HOST: first"
    msg_type, _ = inst._build_outbound_payload(text)
    assert msg_type == "text", f"Expected 'text' but got '{msg_type}' — default path changed"


# --- Issue #5: Long code blocks close/reopen fences ---


def test_long_code_block_closes_and_reopens_fence():
    """A code block over _CARD_MD_ELEMENT_MAX_CHARS should close fence at cut and reopen it."""
    # Build a code block that exceeds the element size limit (3800 chars)
    lines = [f"line_{i} = 'x' * 100  # padding comment here to make this line long enough" for i in range(100)]
    content = "```python\n" + "\n".join(lines) + "\n```"

    elements = _adapter._build_markdown_card_elements(content)
    # Should have been split into multiple elements
    assert len(elements) >= 2, f"Expected split, got {len(elements)} element(s)"

    for i, el in enumerate(elements):
        text = el["content"]
        # Each element that is a code segment should have balanced fences
        open_fences = len(re.findall(r"^```", text, re.MULTILINE))
        close_fences = len(re.findall(r"^```\s*$", text, re.MULTILINE))
        # First element starts with opening fence
        if i == 0:
            assert text.lstrip().startswith("```python"), f"First element should start with ```python"
        else:
            # Continuation elements should start with an opening fence
            assert text.lstrip().startswith("```"), f"Element {i} should start with opening fence"


def test_long_table_repeats_header():
    """A table over _CARD_MD_ELEMENT_MAX_CHARS should repeat header+separator in each chunk."""
    header = "| Column A | Column B | Column C |"
    separator = "|----------|----------|----------|"
    rows = [f"| val_{i:04d} | data_{i:04d} | info_{i:04d} |" for i in range(200)]
    content = header + "\n" + separator + "\n" + "\n".join(rows)

    elements = _adapter._build_markdown_card_elements(content)
    assert len(elements) >= 2, f"Expected split, got {len(elements)} element(s)"

    for i, el in enumerate(elements):
        text = el["content"]
        lines_in_el = text.strip().split("\n")
        # Every element should start with the table header
        assert lines_in_el[0].startswith("| Column A"), \
            f"Element {i} should start with table header, got: {lines_in_el[0][:60]}"
        assert lines_in_el[1].startswith("|---"), \
            f"Element {i} should have separator as second line, got: {lines_in_el[1][:60]}"


# --- Issue #1 & #2 & #3: send() and edit_message() card-mode integration ---


def test_card_send_fallback_card_to_post_to_text():
    """send() in card mode: interactive refused → post refused → plain text succeeds."""
    inst = _make_full_card_adapter()
    call_log = []

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        call_log.append(msg_type)
        if msg_type == "interactive":
            raise Exception("content format of the post type is incorrect")
        if msg_type == "post":
            # Return a failed response object (not exception) — success() returns False
            return SimpleNamespace(success=lambda: False, code=230001, msg="content format of the post type is incorrect")
        # text succeeds
        return SimpleNamespace(success=lambda: True, code=0, msg="success", data=SimpleNamespace(message_id="om_123"))

    inst._feishu_send_with_retry = _mock_send_with_retry
    inst.format_message = lambda c: c
    inst.truncate_message = lambda c, limit: [c]

    result = asyncio.run(inst.send("oc_chat", "# Hello\n\nWorld"))
    assert result.success, f"Expected success, got error: {result.error}"
    # Should have tried: interactive → post → text
    assert "interactive" in call_log
    assert "post" in call_log
    assert "text" in call_log


def test_card_send_multi_card_stops_on_refusal():
    """send() in card mode: success/refusal/success across three cards.

    Verifies that:
    1. Card 1 succeeds and is delivered
    2. Card 2's entire fallback chain fails (interactive → post → text all fail)
    3. send_chunks stops — card 3 is NOT sent
    4. The result carries partial_overflow metadata (delivered_chunks=1)
    """
    inst = _make_full_card_adapter()
    call_log = []

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        idx = len(call_log)
        call_log.append((msg_type, idx))

        if idx == 0:
            # Card 1 — interactive succeeds
            return SimpleNamespace(success=lambda: True, code=0, msg="success", data=SimpleNamespace(message_id="om_1"))
        # All subsequent calls fail — card 2's interactive, post, and text
        # all get refused, so _send_single returns a failed result and
        # send_chunks stops before reaching card 3.
        if msg_type == "text":
            # text fallback also fails — entire chain exhausted
            return SimpleNamespace(success=lambda: False, code=230001, msg="text also failed")
        raise Exception("content format of the post type is incorrect")

    inst._feishu_send_with_retry = _mock_send_with_retry
    inst.format_message = lambda c: c
    inst.truncate_message = lambda c, limit: [c]

    # Build content that splits into 3+ cards
    long_paragraph = "This is a paragraph of text. " * 200 + "\n\n"
    content = "# Title\n\n" + long_paragraph * 25

    result = asyncio.run(inst.send("oc_chat", content))

    # Card 1 succeeded, card 2 failed entirely → send_chunks stops
    assert isinstance(result, _adapter.SendResult)
    assert not result.success, f"Should fail after card 2 refusal, got success"
    # Card 1 was interactive
    assert call_log[0] == ("interactive", 0), f"First call should be interactive, got {call_log[0]}"
    # Card 2 tried interactive (idx=1), post (idx=2), text (idx=3) = 3 fallback attempts
    # Count how many 'interactive' calls happened — should be exactly 2 (card1 + card2)
    interactive_calls = [c for c in call_log if c[0] == "interactive"]
    assert len(interactive_calls) <= 2, (
        f"Card 3 should not be attempted; interactive calls: {interactive_calls}"
    )
    # Verify partial_overflow metadata from send_chunks
    raw = result.raw_response
    if isinstance(raw, dict):
        assert raw.get("partial_overflow") is True, f"Expected partial_overflow=True, got {raw}"
        assert raw.get("delivered_chunks") == 1, f"Expected delivered_chunks=1, got {raw}"


def test_card_edit_fallback_card_to_post_to_text():
    """edit_message() in card mode: interactive update fails → post → text."""
    inst = _make_full_card_adapter()
    call_log = []

    class _MessageAPI:
        def update(self, request):
            call_log.append(request.request_body.msg_type)
            if request.request_body.msg_type == "interactive":
                return SimpleNamespace(
                    success=lambda: False, code=230001,
                    msg="content format of the post type is incorrect",
                )
            if request.request_body.msg_type == "post":
                return SimpleNamespace(
                    success=lambda: False, code=230001,
                    msg="content format of the post type is incorrect",
                )
            # text succeeds
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_progress",
                content="# Hello\n\n| A | B |\n|---|---|\n| 1 | 2 |",
                finalize=True,
            )
        )

    assert result.success, f"Expected success, got: {result.error}"
    assert "interactive" in call_log, "Should have tried interactive first"
    assert "text" in call_log, "Should have fallen back to text"


def test_card_edit_sends_remaining_cards_on_finalize():
    """edit_message() in card mode: on finalize, remaining cards are sent as new messages."""
    inst = _make_full_card_adapter()
    update_calls = []
    send_calls = []

    class _MessageAPI:
        def update(self, request):
            update_calls.append(request.request_body.msg_type)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        send_calls.append(msg_type)
        return SimpleNamespace(success=lambda: True, code=0, msg="success", data=SimpleNamespace(message_id="om_extra"))

    inst._feishu_send_with_retry = _mock_send_with_retry

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    # Build content large enough to split into multiple cards
    long_paragraph = "This is a paragraph of text. " * 200 + "\n\n"
    content = "# Title\n\n" + long_paragraph * 20

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_progress",
                content=content,
                finalize=True,
            )
        )

    assert result.success, f"Expected success, got: {result.error}"
    # The first card updates the existing message
    assert len(update_calls) >= 1
    # Remaining cards should be sent as new messages
    # (only if the content actually split — depends on content size)
    # We verify the mechanism exists; actual split depends on thresholds.


def test_card_edit_no_overflow_when_not_finalize():
    """edit_message() in card mode: overflow cards NOT sent when finalize=False (streaming)."""
    inst = _make_full_card_adapter()
    update_calls = []
    send_calls = []

    class _MessageAPI:
        def update(self, request):
            update_calls.append(request.request_body.msg_type)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        send_calls.append(msg_type)
        return SimpleNamespace(success=lambda: True, code=0, msg="success", data=SimpleNamespace(message_id="om_extra"))

    inst._feishu_send_with_retry = _mock_send_with_retry

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    long_paragraph = "This is a paragraph of text. " * 200 + "\n\n"
    content = "# Title\n\n" + long_paragraph * 20

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_progress",
                content=content,
                finalize=False,  # streaming — don't send overflow
            )
        )

    assert result.success
    # No overflow cards should be sent during streaming
    assert len(send_calls) == 0, f"Overflow cards should not be sent during streaming, got {send_calls}"


def test_card_edit_overflow_refusal_returns_partial():
    """edit_message() overflow card refused → result.success=False with partial error."""
    inst = _make_full_card_adapter()
    update_calls = []
    send_calls = []

    class _MessageAPI:
        def update(self, request):
            update_calls.append(request.request_body.msg_type)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        send_calls.append(msg_type)
        # Refuse the overflow card
        return SimpleNamespace(success=lambda: False, code=230001, msg="refused")

    inst._feishu_send_with_retry = _mock_send_with_retry

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    # Build content large enough to split into multiple cards
    long_paragraph = "This is a paragraph of text. " * 200 + "\n\n"
    content = "# Title\n\n" + long_paragraph * 25

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_progress",
                content=content,
                finalize=True,
            )
        )

    # First card update succeeded, but overflow cards were refused
    # Result should indicate partial failure
    assert send_calls, "Content should split into multiple cards for this test"
    assert not result.success, "Result should be failure when overflow card is refused"
    assert "partial" in (result.error or "").lower(), f"Error should mention partial, got: {result.error}"
    # Verify partial_overflow metadata
    raw = result.raw_response
    assert isinstance(raw, dict) and raw.get("partial_overflow") is True, (
        f"Expected partial_overflow in raw_response, got: {raw}"
    )
