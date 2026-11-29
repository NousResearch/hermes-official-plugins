"""Tests that malformed, non-finite, or out-of-range timestamps do not crash memory_wiki_core."""


def test_day_buckets_and_session_info_handle_bad_timestamps(memory_wiki_core):
    session = {
        "id": "s1",
        "title": "Test",
        "source": "cli",
        "started_at": "not-a-number",
        "last_active": float("nan"),
        "preview": "hi",
    }
    messages = [
        {"role": "user", "content": "hello", "timestamp": "bad"},
        {"role": "assistant", "content": "world", "timestamp": 1e30},
        {"role": "user", "content": "ok", "timestamp": float("inf")},
    ]

    info = memory_wiki_core._session_info(session)
    assert info["started_at"] == 0.0
    assert info["last_active"] == 0.0

    buckets = memory_wiki_core._day_buckets(session, messages)
    assert len(buckets) == 1
    assert buckets[0]["message_count"] == 3
    assert isinstance(buckets[0]["day_key"], str) and len(buckets[0]["day_key"]) == 10
