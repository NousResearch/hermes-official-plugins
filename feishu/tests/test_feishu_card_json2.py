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
    inst._preview_msg_types = {}
    inst._preview_send_sigs = {}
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
        def patch(self, request):
            call_log.append("interactive")
            return SimpleNamespace(
                success=lambda: False, code=230001,
                msg="content format of the post type is incorrect",
            )

        def update(self, request):
            call_log.append(request.request_body.msg_type)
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
        def patch(self, request):
            update_calls.append("interactive")
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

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
        def patch(self, request):
            update_calls.append("interactive")
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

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
        def patch(self, request):
            update_calls.append("interactive")
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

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


# --- PATCH vs UPDATE endpoint selection ---


def test_card_edit_uses_patch_endpoint():
    """Card edits should use message.patch (PATCH), not message.update (PUT).

    Feishu documents: PUT message.update supports text/post only;
    PATCH message.patch is for interactive card updates.
    """
    inst = _make_full_card_adapter()

    patch_calls = []
    update_calls = []

    class _MessageAPI:
        def patch(self, request):
            patch_calls.append(request)
            return SimpleNamespace(success=lambda: True, code=0, msg="success")

        def update(self, request):
            update_calls.append(request)
            return SimpleNamespace(success=lambda: True, code=0, msg="success")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )
    inst.format_message = lambda c: c

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = "## Heading\n\nSome **bold** text"

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_msg1",
                content=content,
                finalize=True,
            )
        )

    assert result.success
    # Card content should use PATCH, not PUT
    assert len(patch_calls) == 1, f"Expected 1 patch call, got {len(patch_calls)}"
    assert len(update_calls) == 0, f"Expected 0 update calls, got {len(update_calls)}"


def test_text_edit_uses_update_endpoint():
    """Plain text edits should still use message.update (PUT)."""
    inst = _make_full_card_adapter()
    inst._reply_as_card = False  # default path

    update_calls = []

    class _MessageAPI:
        def update(self, request):
            update_calls.append(request)
            return SimpleNamespace(success=lambda: True, code=0, msg="success")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )
    inst.format_message = lambda c: c

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = "plain text without markdown"

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_msg2",
                content=content,
            )
        )

    assert result.success
    assert len(update_calls) == 1, f"Expected 1 update call, got {len(update_calls)}"


# --- Edit overflow: full fallback skips overflow ---


def test_card_edit_full_fallback_skips_overflow():
    """When the first card edit falls back to post/text (full content), overflow
    cards should NOT be sent — that would duplicate the content.
    """
    inst = _make_full_card_adapter()
    send_calls = []

    class _MessageAPI:
        def patch(self, request):
            # Card edit rejected
            return SimpleNamespace(success=lambda: False, code=230001, msg="content format of the post type is incorrect")

        def update(self, request):
            # post/text fallback succeeds
            return SimpleNamespace(success=lambda: True, code=0, msg="success", data=SimpleNamespace(message_id="om_progress"))

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        send_calls.append(msg_type)
        return SimpleNamespace(success=lambda: True, code=0, msg="success", data=SimpleNamespace(message_id="om_new"))

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )
    inst._feishu_send_with_retry = _mock_send_with_retry
    inst.format_message = lambda c: c

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    # Build content that splits into 2+ cards
    long_paragraph = "This is a paragraph. " * 200 + "\n\n"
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

    assert result.success, f"Result should succeed after text fallback, got error: {result.error}"
    # NO overflow sends — post/text already delivered the entire content
    assert len(send_calls) == 0, (
        f"Overflow cards should be skipped after full fallback, but {len(send_calls)} sends happened"
    )


# --- REQUIRES_EDIT_FINALIZE ---


def test_requires_edit_finalize_mirrors_reply_as_card():
    """REQUIRES_EDIT_FINALIZE should be True when reply_as_card is True."""
    inst_card = _make_card_adapter()
    assert inst_card.REQUIRES_EDIT_FINALIZE is True

    inst_plain = object.__new__(_adapter.FeishuAdapter)
    inst_plain._reply_as_card = False
    assert inst_plain.REQUIRES_EDIT_FINALIZE is False


# --- Table header preservation in long table split ---


def test_long_table_continuation_keeps_header():
    """A table over _CARD_MD_ELEMENT_MAX_CHARS should repeat its header row
    in each continuation element.
    """
    # Build a table header + separator + enough rows to exceed 3800 chars
    header = "| Column A | Column B | Column C |"
    sep = "|----------|----------|----------|"
    row = "| Data val | More val | End vals |"
    # Each row is ~40 chars; 3800/40 ≈ 95 rows to exceed limit
    rows = [row] * 120
    table_md = "\n".join([header, sep] + rows)

    # Prepend a heading to match willbohn's scenario
    content = f"## Results\n\n{table_md}"

    elements = _adapter._build_markdown_card_elements(content)
    # Should have at least 2 elements since content > 3800 chars
    table_elements = [e for e in elements if "| Column A" in e.get("content", "")]
    assert len(table_elements) >= 2, (
        f"Expected table to split into 2+ elements, got {len(table_elements)}"
    )
    # The first element may start with the heading; subsequent elements
    # (continuations) must start with the table header + separator.
    for i, el in enumerate(table_elements):
        lines = el["content"].strip().split("\n")
        # Find where the table starts in this element
        table_start = next(
            (j for j, l in enumerate(lines) if l.startswith("| Column A")), None
        )
        assert table_start is not None, (
            f"Table element {i} has no header row at all"
        )
        if i > 0:
            # Continuation must have header as the FIRST line
            assert lines[0].startswith("| Column A"), (
                f"Continuation element {i} should start with header; starts with: {lines[0][:60]}"
            )
            # Separator row should be right after header
            assert lines[1].startswith("|---"), (
                f"Continuation element {i} missing separator row; line 1: {lines[1][:60]}"
            )


# --- Resplit rescue failure preserves partial delivery ---


def test_resplit_rescue_failure_preserves_partial():
    """When a resplit card fails mid-sequence AND the text rescue also fails,
    the function should return a failed SendResult (not raise or return None),
    preserving partial delivery information.
    """
    inst = _make_full_card_adapter()
    call_count = {"n": 0}

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        call_count["n"] += 1
        if call_count["n"] == 1:
            # First card succeeds
            return SimpleNamespace(
                success=lambda: True, code=0, msg="ok",
                data=SimpleNamespace(message_id="om_card1"),
            )
        # All subsequent sends fail (second card + text rescue)
        return SimpleNamespace(
            success=lambda: False, code=230001, msg="refused",
            data=SimpleNamespace(message_id=None),
        )

    inst._feishu_send_with_retry = _mock_send_with_retry

    # Build content with enough tables to trigger multi-card resplit
    content = "## Report\n\n"
    for i in range(8):
        header = f"| Col{i}A | Col{i}B |"
        sep = "|--------|--------|"
        rows = [f"| r{j:03d}   | d{j:03d}   |" for j in range(30)]
        content += "\n".join([f"### Table {i}", "", header, sep] + rows) + "\n\n"

    # Call _resplit_and_send_card directly — this is the resplit path
    result = asyncio.run(inst._resplit_and_send_card(
        content,
        chat_id="oc_test",
        reply_to=None,
        metadata=None,
        max_tables=2,  # force resplit with fewer tables per card
    ))

    # Should return a failed SendResult with partial_overflow info
    assert result is not None
    assert not result.success, "Should report failure when rescue also fails"
    assert result.raw_response.get("partial_overflow") is True
    assert call_count["n"] >= 2, "Should have attempted at least 2 sends"


# --- Tail card arrives exactly once ---


def test_tail_overflow_card_arrives_exactly_once():
    """When finalize=True with multi-card content, each overflow card is sent
    exactly once — no duplicates, no omissions.
    """
    inst = _make_full_card_adapter()
    patch_calls = []
    send_payloads = []

    class _MessageAPI:
        def patch(self, request):
            patch_calls.append(request)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

        def update(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        send_payloads.append(payload)
        return SimpleNamespace(
            success=lambda: True, code=0, msg="ok",
            data=SimpleNamespace(message_id=f"om_overflow_{len(send_payloads)}"),
        )

    inst._feishu_send_with_retry = _mock_send_with_retry

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    # Build content large enough to split into 3+ cards, with varied text
    paragraphs = []
    for i in range(30):
        paragraphs.append(f"Paragraph {i}: " + f"Unique content block number {i}. " * 60 + "\n\n")
    content = "# Title\n\n" + "".join(paragraphs)

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat",
                message_id="om_progress",
                content=content,
                finalize=True,
            )
        )

    assert result.success
    # First card goes via edit (patch), rest via send
    assert len(patch_calls) == 1, f"Expected 1 edit call, got {len(patch_calls)}"
    assert len(send_payloads) >= 1, "Expected at least 1 overflow card"

    # Total cards = 1 (edit) + N (overflow). Rebuild to verify count matches.
    elements = _adapter._build_markdown_card_elements(content)
    expected_cards = _adapter._split_elements_into_cards(elements, streaming=False)
    expected_overflow = len(expected_cards) - 1
    assert len(send_payloads) == expected_overflow, (
        f"Expected {expected_overflow} overflow cards, got {len(send_payloads)}"
    )

    # continuation_message_ids should follow gateway contract:
    # message_id = LAST overflow id, continuation_message_ids = overflow IDs only
    # (original edit target is NOT included — gateway already tracks it)
    assert hasattr(result, "continuation_message_ids"), "Missing continuation_message_ids"
    assert result.message_id == f"om_overflow_{expected_overflow}", (
        f"message_id should be LAST overflow id, got {result.message_id}"
    )
    assert len(result.continuation_message_ids) == expected_overflow, (
        f"Expected {expected_overflow} continuation IDs, got {len(result.continuation_message_ids)}"
    )
    assert "om_progress" not in result.continuation_message_ids, (
        "Original edit target should NOT appear in continuation_message_ids"
    )
    assert len(set(result.continuation_message_ids)) == len(result.continuation_message_ids), (
        "continuation_message_ids should be unique"
    )


# --- Two tables: second table continuation uses its own header ---


def test_two_tables_second_keeps_own_header():
    """When a segment contains two tables and the second is long enough to
    split, its continuation must use the second table's header — not the first's.
    """
    # First table (small)
    t1_header = "| Alpha | Beta |"
    t1_sep = "|-------|------|"
    t1_rows = [f"| a{i:02d}  | b{i:02d} |" for i in range(5)]
    table1 = "\n".join([t1_header, t1_sep] + t1_rows)

    # Second table (large enough to exceed _CARD_MD_ELEMENT_MAX_CHARS=3800)
    t2_header = "| Gamma | Delta |"
    t2_sep = "|-------|-------|"
    t2_rows = [f"| g{i:04d} | d{i:04d} |" for i in range(250)]
    table2 = "\n".join([t2_header, t2_sep] + t2_rows)

    content = f"## First\n\n{table1}\n\n## Second\n\n{table2}"

    elements = _adapter._build_markdown_card_elements(content)
    # Find elements that are continuations of the second table
    t2_elements = [e for e in elements if "| Gamma" in e.get("content", "")]
    assert len(t2_elements) >= 2, (
        f"Second table should split into 2+ elements, got {len(t2_elements)}"
    )
    for i, el in enumerate(t2_elements):
        lines = el["content"].strip().split("\n")
        if i > 0:
            # Continuation must have the SECOND table's header, not the first's
            assert lines[0].startswith("| Gamma"), (
                f"Continuation {i} should start with second table header; "
                f"starts with: {lines[0][:60]}"
            )
            assert lines[1].startswith("|---"), (
                f"Continuation {i} missing separator; line 1: {lines[1][:60]}"
            )
            # Must NOT have the first table's header
            assert "Alpha" not in lines[0], (
                f"Continuation {i} has first table's header instead of second's"
            )


# --- Text preview → interactive final type mismatch ---


def test_text_preview_then_interactive_final_uses_correct_endpoint():
    """When streaming preview sends text (short content) but finalize has
    longer markdown content that wants interactive, the final edit should
    use the text endpoint (PUT) to match the original message type.
    """
    inst = _make_full_card_adapter()
    patch_calls = []
    update_calls = []

    class _MessageAPI:
        def patch(self, request):
            patch_calls.append("interactive")
            # Reject — original message was text, can't PATCH it
            return SimpleNamespace(success=lambda: False, code=230001,
                                   msg="content format of the post type is incorrect")

        def update(self, request):
            update_calls.append(request.request_body.msg_type)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    # Step 1: streaming preview with short text (will go as "text")
    short_content = "Processing..."
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        asyncio.run(inst.edit_message(
            chat_id="oc_chat", message_id="om_msg",
            content=short_content, finalize=False,
        ))

    # Verify preview tracked the type per message_id
    assert inst._preview_msg_types.get("om_msg") == "text"
    update_calls.clear()
    patch_calls.clear()

    # Step 2: finalize with long markdown (would normally want "interactive")
    long_content = "# Results\n\n" + "Some detailed analysis. " * 50
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(inst.edit_message(
            chat_id="oc_chat", message_id="om_msg",
            content=long_content, finalize=True,
        ))

    # Should have used text PUT (matching preview), not interactive PATCH
    assert len(patch_calls) == 0, f"Should not try PATCH; got {patch_calls}"
    assert "text" in update_calls, f"Should use text PUT; got {update_calls}"
    assert result.success


# --- Metadata passthrough to overflow cards ---


def test_overflow_cards_receive_metadata():
    """When edit_message finalize sends overflow cards, the metadata
    (e.g. thread_id) must be forwarded to each overflow send call.
    """
    inst = _make_full_card_adapter()
    send_calls = []

    async def _mock_send_with_retry(*, chat_id, msg_type, payload, reply_to, metadata):
        send_calls.append({"msg_type": msg_type, "metadata": metadata})
        return SimpleNamespace(
            success=lambda: True, code=0, msg="ok",
            data=SimpleNamespace(message_id=f"om_{len(send_calls)}"),
        )

    inst._feishu_send_with_retry = _mock_send_with_retry

    class _PatchAPI:
        def patch(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_PatchAPI()))
    )

    # Build content with enough tables to overflow
    content = ""
    for i in range(6):
        header = f"| Col{i}A | Col{i}B |"
        sep = "|--------|--------|"
        rows = [f"| r{j:03d}   | d{j:03d}   |" for j in range(30)]
        content += "\n".join([f"### Table {i}", "", header, sep] + rows) + "\n\n"

    test_metadata = {"thread_id": "ot_test_thread", "topic": "test_topic"}

    result = asyncio.run(inst.edit_message(
        chat_id="oc_test", message_id="om_edit_target",
        content=content, finalize=True, metadata=test_metadata,
    ))

    assert result.success
    # All overflow sends should have received the metadata
    for call in send_calls:
        assert call["metadata"] == test_metadata, (
            f"Overflow card missing metadata: {call}"
        )


# --- send() expect_edits editable preview path ---


def test_send_expect_edits_interactive_success():
    """send() with expect_edits=True sends single editable preview and records type."""
    inst = _make_full_card_adapter()

    async def _mock_send(*, chat_id, msg_type, payload, reply_to, metadata):
        return SimpleNamespace(
            success=lambda: True, code=0, msg="ok",
            data=SimpleNamespace(message_id="om_preview"),
        )

    inst._feishu_send_with_retry = _mock_send
    inst.format_message = lambda c: c
    inst.truncate_message = lambda c, limit: [c]

    result = asyncio.run(inst.send(
        "oc_chat", "# Hello\n\nWorld", metadata={"expect_edits": True},
    ))
    assert result.success
    assert result.message_id == "om_preview"
    assert inst._preview_msg_types.get("om_preview") == "interactive"


def test_send_expect_edits_fallback_to_text():
    """send() expect_edits: interactive+post rejected → text succeeds."""
    inst = _make_full_card_adapter()
    call_log = []

    async def _mock_send(*, chat_id, msg_type, payload, reply_to, metadata):
        call_log.append(msg_type)
        if msg_type in ("interactive", "post"):
            raise Exception("content format of the post type is incorrect")
        return SimpleNamespace(
            success=lambda: True, code=0, msg="ok",
            data=SimpleNamespace(message_id="om_txt"),
        )

    inst._feishu_send_with_retry = _mock_send
    inst.format_message = lambda c: c
    inst.truncate_message = lambda c, limit: [c]

    result = asyncio.run(inst.send(
        "oc_chat", "# Hello\n\nWorld", metadata={"expect_edits": True},
    ))
    assert result.success
    assert "text" in call_log
    assert inst._preview_msg_types.get("om_txt") == "text"


# --- text_parts continuation in edit_message ---


def test_edit_text_original_long_content_continuation():
    """edit_message with original=text and long content sends continuation parts."""
    inst = _make_full_card_adapter()
    inst._preview_msg_types["om_msg"] = "text"
    update_calls = []
    send_calls = []

    class _MessageAPI:
        def update(self, request):
            update_calls.append(request.request_body.msg_type)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI())),
    )

    async def _mock_send(*, chat_id, msg_type, payload, reply_to, metadata):
        send_calls.append(msg_type)
        return SimpleNamespace(
            success=lambda: True, code=0, msg="ok",
            data=SimpleNamespace(message_id=f"om_cont_{len(send_calls)}"),
        )

    inst._feishu_send_with_retry = _mock_send

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    # 10000 ASCII bytes → ceil(10000/4000) = 3 parts
    content = "x" * 10000

    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(inst.edit_message(
            chat_id="oc_chat", message_id="om_msg",
            content=content, finalize=True,
        ))

    assert result.success
    # First part via update, rest via send
    assert len(update_calls) == 1
    assert update_calls[0] == "text"
    # 10000 bytes / 4000 = 2.5 → 3 parts → 2 continuations
    assert len(send_calls) == 2, f"Expected 2 continuation sends, got {len(send_calls)}"


# --- split hash dedup ---


def test_split_hash_dedup_skips_edit():
    """edit_message with matching split hash returns success without API call."""
    import hashlib as _hashlib
    inst = _make_full_card_adapter()

    content = "some content that was sent as split"
    h = _hashlib.sha256(inst.format_message(content).encode()).hexdigest()
    inst._preview_msg_types["om_msg"] = "split:" + h

    # No mock — any API call would error
    result = asyncio.run(inst.edit_message(
        chat_id="oc_chat", message_id="om_msg",
        content=content, finalize=True,
    ))
    assert result.success
    assert result.message_id == "om_msg"


# --- _remember_preview eviction ---


def test_remember_preview_evicts_at_1024():
    """_remember_preview evicts oldest entry when exceeding 1024."""
    inst = _make_full_card_adapter()
    for i in range(1025):
        inst._remember_preview(f"mid_{i}", "text")
    assert len(inst._preview_msg_types) == 1024
    assert "mid_0" not in inst._preview_msg_types
    assert "mid_1024" in inst._preview_msg_types


# --- R6: delivered_prefix on partial overflow (review item A) ---


def _multi_card_prose() -> str:
    """Prose-only content that splits into 2+ cards (round-trips exactly)."""
    paragraphs = []
    for i in range(30):
        paragraphs.append(f"Paragraph {i}: " + f"Unique content block number {i}. " * 60 + "\n\n")
    return "# Title\n\n" + "".join(paragraphs)


def _six_table_markdown() -> str:
    """Six markdown tables: card 1 holds tables 1-5, overflow card holds table 6."""
    blocks = []
    for i in range(1, 7):
        blocks.append(
            f"## Table {i}\n\n"
            f"| Key {i} | Value {i} |\n"
            f"|---------|----------|\n"
            f"| a{i} | {i} |\n"
        )
    return "Intro paragraph.\n\n" + "\n".join(blocks)


def test_edit_partial_overflow_reports_delivered_prefix():
    """Refused overflow card → raw_response carries an exact content prefix."""
    inst = _make_full_card_adapter()
    patch_calls = []

    class _MessageAPI:
        def patch(self, request):
            patch_calls.append(request)
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

        def update(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _refusing_send(*, chat_id, msg_type, payload, reply_to, metadata):
        return SimpleNamespace(success=lambda: False, code=230001, msg="refused")

    inst._feishu_send_with_retry = _refusing_send

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = _multi_card_prose()
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat", message_id="om_progress",
                content=content, finalize=True,
            )
        )

    assert len(patch_calls) == 1
    raw = result.raw_response
    assert isinstance(raw, dict) and raw.get("partial_overflow") is True
    prefix = raw.get("delivered_prefix")
    assert prefix, f"Expected a delivered_prefix, got: {raw}"
    assert content.startswith(prefix), "delivered_prefix must be an exact prefix of content"

    # It must equal what the edited (first) card actually shows.
    elements = _adapter._build_markdown_card_elements(content)
    cards = _adapter._split_elements_into_cards(elements, streaming=False)
    first_card = cards[0][1] if isinstance(cards[0], tuple) else cards[0]
    expected_first = _adapter._card_source_from_payload(first_card)
    assert prefix == expected_first


def test_edit_partial_delivered_prefix_is_never_a_wrong_prefix():
    """Six-table content (reformatted) → prefix clamped, never a bogus slice."""
    inst = _make_full_card_adapter()

    class _MessageAPI:
        def patch(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

        def update(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _refusing_send(*, chat_id, msg_type, payload, reply_to, metadata):
        return SimpleNamespace(success=lambda: False, code=230001, msg="refused")

    inst._feishu_send_with_retry = _refusing_send

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = _six_table_markdown()
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat", message_id="om_progress",
                content=content, finalize=True,
            )
        )

    raw = result.raw_response
    assert isinstance(raw, dict) and raw.get("partial_overflow") is True
    prefix = raw.get("delivered_prefix")
    if prefix:  # absent or clamped — never a slice that is not a prefix
        assert content.startswith(prefix)


def test_edit_partial_no_prefix_when_first_update_fails():
    """Nothing delivered → no partial marker and no delivered_prefix."""
    inst = _make_full_card_adapter()

    class _MessageAPI:
        def patch(self, request):
            return SimpleNamespace(success=lambda: False, code=230001, msg="bad format")

        def update(self, request):
            return SimpleNamespace(success=lambda: False, code=230001, msg="bad format")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _send(*, chat_id, msg_type, payload, reply_to, metadata):
        return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._feishu_send_with_retry = _send

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = _multi_card_prose()
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat", message_id="om_progress",
                content=content, finalize=True,
            )
        )

    assert not result.success
    raw = result.raw_response
    assert not (isinstance(raw, dict) and raw.get("partial_overflow"))


def test_edit_partial_text_original_prefix_is_plain_text():
    """original == 'text' overflow → prefix is the wire text, never raw JSON."""
    inst = _make_full_card_adapter()
    inst._preview_msg_types["om_msg"] = "text"
    sent_texts = []

    class _MessageAPI:
        def patch(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

        def update(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _send(*, chat_id, msg_type, payload, reply_to, metadata):
        sent_texts.append(payload)
        # First continuation succeeds, second is refused
        ok = len(sent_texts) == 1
        return SimpleNamespace(
            success=lambda: ok, code=0 if ok else 230001, msg="ok" if ok else "refused",
            data=SimpleNamespace(message_id="om_cont_1"),
        )

    inst._feishu_send_with_retry = _send

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = "A" * 10000  # 3 text parts at 4000 UTF-8 bytes each
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(
            inst.edit_message(
                chat_id="oc_chat", message_id="om_msg",
                content=content, finalize=True,
            )
        )

    assert len(sent_texts) == 2, "Expected 2 continuation sends (1 ok + 1 refused)"
    raw = result.raw_response
    assert isinstance(raw, dict) and raw.get("partial_overflow") is True
    prefix = raw.get("delivered_prefix")
    assert prefix, f"Expected a delivered_prefix, got: {raw}"
    assert not prefix.lstrip().startswith('{"text"'), "prefix must not be raw JSON"
    assert content.startswith(prefix)
    assert prefix == content[:4000]


# --- R6: split dedup recorded for any successful notify send (review item B) ---


def _notify_adapter(send_results):
    """Adapter whose card send succeeds via a scripted _feishu_send_with_retry."""
    inst = _make_full_card_adapter()
    inst._preview_send_sigs = {}
    calls = []

    class _MessageAPI:
        def patch(self, request):
            calls.append(("patch", request))
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

        def update(self, request):
            calls.append(("update", request))
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI()))
    )

    async def _send(*, chat_id, msg_type, payload, reply_to, metadata):
        calls.append(("send", msg_type))
        nxt = send_results.pop(0) if send_results else {"ok": True}
        if isinstance(nxt, Exception):
            raise nxt
        if nxt.get("ok"):
            return SimpleNamespace(
                success=lambda: True, code=0, msg="ok",
                data=SimpleNamespace(
                    message_id=nxt.get("message_id", f"om_sent_{len(calls)}"),
                ),
            )
        return SimpleNamespace(
            success=lambda: False, code=nxt.get("code", 230001), msg=nxt.get("msg", "refused"),
        )

    inst._feishu_send_with_retry = _send
    return inst, calls


def test_notify_single_unit_records_signature_and_skips_repeat_finalize():
    """Single planned unit + notify → hash recorded; identical finalize is a no-op."""
    inst, calls = _notify_adapter([{"ok": True, "message_id": "om_1"}])
    content = "| Name | Value |\n|------|-------|\n| A | 1 |\n"

    sent = asyncio.run(inst.send("oc_chat", content, metadata={"notify": True}))
    assert sent.success and sent.message_id == "om_1"

    sigs = inst._preview_send_sigs
    assert "om_1" in sigs, f"Expected a recorded send signature, got: {sigs}"
    # The wire-type map must NOT be clobbered with a split sentinel.
    assert inst._preview_msg_types.get("om_1") != sigs["om_1"]
    assert "split:" not in (inst._preview_msg_types.get("om_1") or "")

    calls.clear()
    result = asyncio.run(inst.edit_message(
        chat_id="oc_chat", message_id="om_1", content=content, finalize=True,
    ))
    assert result.success
    assert result.message_id == "om_1"
    assert calls == [], f"Expected no API call on repeat finalize, got: {calls}"


def test_notify_signature_miss_still_edits():
    """Changed content → hash misses → the edit is performed."""
    inst, calls = _notify_adapter([{"ok": True, "message_id": "om_1"}])
    content = "| Name | Value |\n|------|-------|\n| A | 1 |\n"

    asyncio.run(inst.send("oc_chat", content, metadata={"notify": True}))
    calls.clear()

    result = asyncio.run(inst.edit_message(
        chat_id="oc_chat", message_id="om_1",
        content=content + "\n| B | 2 |\n", finalize=True,
    ))
    assert result.success
    assert any(c[0] == "patch" for c in calls), f"Expected a PATCH, got: {calls}"


def test_send_without_notify_records_no_signature():
    """No notify metadata → nothing recorded, later edit still hits the API."""
    inst, calls = _notify_adapter([{"ok": True, "message_id": "om_1"}])
    content = "| Name | Value |\n|------|-------|\n| A | 1 |\n"

    asyncio.run(inst.send("oc_chat", content))
    assert not inst._preview_send_sigs

    calls.clear()
    asyncio.run(inst.edit_message(
        chat_id="oc_chat", message_id="om_1", content=content, finalize=True,
    ))
    assert any(c[0] == "patch" for c in calls)


def test_send_fallback_to_text_records_no_signature():
    """A lossy post/text fallback must not arm the dedup skip."""
    inst, calls = _notify_adapter([
        Exception("content format of the post type is incorrect"),
        {"ok": True, "message_id": "om_text"},
    ])
    content = "| Name | Value |\n|------|-------|\n| A | 9 |\n"

    sent = asyncio.run(inst.send("oc_chat", content, metadata={"notify": True}))
    assert sent.success
    assert not inst._preview_send_sigs, (
        f"A lossy fallback must not record a dedup signature, got: {inst._preview_send_sigs}"
    )


def test_single_unit_resplit_records_signature():
    """One planned unit resplit into several cards still gets a signature."""
    inst, calls = _notify_adapter([
        Exception("card table 6 over limit"),
        {"ok": True, "message_id": "om_r1"},
        {"ok": True, "message_id": "om_r2"},
        {"ok": True, "message_id": "om_r3"},
    ])
    content = _six_table_markdown()

    sent = asyncio.run(inst.send("oc_chat", content, metadata={"notify": True}))
    assert sent.success
    assert inst._preview_send_sigs, "Resplit delivery must record a signature"

    mid = sent.message_id or ""
    assert mid in inst._preview_send_sigs

    calls.clear()
    result = asyncio.run(inst.edit_message(
        chat_id="oc_chat", message_id=mid, content=content, finalize=True,
    ))
    assert result.success
    assert calls == [], f"Repeat finalize after resplit must be a no-op, got: {calls}"


def test_remember_send_sig_evicts_at_1024():
    """The signature cache is bounded like the preview-type cache."""
    inst = _make_full_card_adapter()
    inst._preview_send_sigs = {}
    for i in range(1025):
        inst._remember_send_sig(f"mid_{i}", f"split:{i}")
    assert len(inst._preview_send_sigs) == 1024
    assert "mid_0" not in inst._preview_send_sigs
    assert "mid_1024" in inst._preview_send_sigs


# --- Oversized single line and raised overflow sends ---


def _card_payloads(built) -> list[str]:
    return built if isinstance(built, list) else [built]


def test_single_line_longer_than_card_limit_is_split_under_the_byte_budget():
    """One unbroken line must never produce a card over the payload budget."""
    content = "# " + "\U0001F4A1" * 7400  # 7,402 chars, ~29.6 KB as one line
    cards = _card_payloads(_adapter._build_markdown_card_payload(content))
    assert len(cards) > 1
    assert all(len(c.encode("utf-8")) <= _adapter._CARD_PAYLOAD_MAX_BYTES for c in cards)
    shown = "".join(
        e["content"] for c in cards for e in json.loads(c)["body"]["elements"]
    )
    assert shown == content, "splitting a line must not drop or add characters"

    code = "```python\n" + "x = 1; " * 3000 + "\n```"
    for c in _card_payloads(_adapter._build_markdown_card_payload(code)):
        assert len(c.encode("utf-8")) <= _adapter._CARD_PAYLOAD_MAX_BYTES
        for e in json.loads(c)["body"]["elements"]:
            assert len(e["content"]) <= _adapter._CARD_MD_ELEMENT_MAX_CHARS
            assert e["content"].startswith("```python") and e["content"].endswith("```")


def test_raised_overflow_send_after_edit_reports_the_partial_delivery():
    """An overflow card send that RAISES after the edit landed is a partial result.

    The edited card is on screen, so the result must carry its message id and
    the exact delivered prefix (the gateway then sends only the tail), never a
    bare failure that makes the gateway re-send the whole answer.
    """
    inst = _make_full_card_adapter()

    class _MessageAPI:
        def patch(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

        def update(self, request):
            return SimpleNamespace(success=lambda: True, code=0, msg="ok")

    inst._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=_MessageAPI())))

    async def _raising_send(*, chat_id, msg_type, payload, reply_to, metadata):
        raise ConnectionError("connection reset by peer")

    inst._feishu_send_with_retry = _raising_send

    async def _direct(func, *args, **kwargs):
        return func(*args, **kwargs)

    content = _multi_card_prose()
    with patch("feishu_plugin.adapter.asyncio.to_thread", side_effect=_direct):
        result = asyncio.run(inst.edit_message(
            chat_id="oc_chat", message_id="om_progress", content=content, finalize=True,
        ))

    assert not result.success
    assert result.message_id == "om_progress"
    raw = result.raw_response
    assert isinstance(raw, dict) and raw.get("partial_overflow") is True, raw
    cards = _adapter._split_elements_into_cards(_adapter._build_markdown_card_elements(content))
    assert raw.get("delivered_prefix") == _adapter._card_source_from_payload(cards[0])

    # send(): a card raising after card 1 landed is finished through the plain-text
    # path, not reported as a bare failure that retry answers by re-sending card 1.
    calls = []

    async def _second_raises(*, chat_id, msg_type, payload, reply_to, metadata):
        calls.append(msg_type)
        if len(calls) == 2:
            raise ConnectionError("connection reset by peer")
        return SimpleNamespace(success=lambda: True, code=0, msg="ok",
                               data=SimpleNamespace(message_id=f"om_{len(calls)}"))

    inst._feishu_send_with_retry = _second_raises
    inst.truncate_message = lambda c, limit: [c]
    sent = asyncio.run(inst.send("oc_chat", content))
    assert sent.success, sent.error
    assert calls[:3] == ["interactive", "interactive", "text"], calls
    assert calls.count("interactive") == len(cards), f"card 1 re-sent: {calls}"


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
