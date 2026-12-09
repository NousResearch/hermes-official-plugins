"""Tests for reply_as_card=True card JSON 2.0 path in _build_outbound_payload.

Verifies that when reply_as_card is enabled, markdown content is returned as
interactive Card JSON 2.0 payloads instead of post payloads.
"""

from __future__ import annotations

import json

from feishu_plugin import adapter as _adapter


def _make_card_adapter() -> _adapter.FeishuAdapter:
    """Create a bare adapter with reply_as_card=True."""
    inst = object.__new__(_adapter.FeishuAdapter)
    inst._reply_as_card = True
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
