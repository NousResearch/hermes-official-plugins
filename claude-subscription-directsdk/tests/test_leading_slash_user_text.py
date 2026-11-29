"""Tests that prepare_history escapes leading '/' in user text blocks (#550)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from directsdk import prepare_history


def test_prepare_history_prefixes_space_for_leading_slash_user_text():
    _, frames = prepare_history([{"role": "user", "content": "/skills list mine"}])
    assert len(frames) == 1
    assert frames[0]["message"]["content"] == [{"type": "text", "text": " /skills list mine"}]


def test_prepare_history_leaves_non_slash_and_indented_slash_unchanged():
    _, frames = prepare_history([{"role": "user", "content": "hello /help"}])
    assert frames[0]["message"]["content"] == [{"type": "text", "text": "hello /help"}]
