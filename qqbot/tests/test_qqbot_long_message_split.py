"""QQ chunks long messages itself, so core must hand over the full payload.

``DeliveryRouter._cap_oversized_output`` truncates cron/agent output above
``MAX_PLATFORM_OUTPUT`` (4000) and appends a truncation footer unless the adapter
declares ``splits_long_messages``. ``QQAdapter.send()`` already chunks via
``truncate_message()``, so without the declaration a long daily report is cut at
4000 chars and the tail is dropped even though the adapter could have sent it.
"""
from pathlib import Path

from qqbot_plugin.adapter import QQAdapter


class _NoChunking:
    """Stands in for an adapter without native chunking (core's default)."""


def _router():
    from gateway.delivery import DeliveryRouter

    router = DeliveryRouter.__new__(DeliveryRouter)
    router._save_full_output = lambda content, job_id: Path("/tmp/hermes-qqbot-test-audit.txt")
    return router


def test_adapter_declares_native_chunking():
    assert QQAdapter.splits_long_messages is True


def test_core_delivery_keeps_full_payload_for_qq():
    router = _router()
    payload = "报" * 5000

    assert router._cap_oversized_output(QQAdapter, payload, "job") == payload
    # Control: an adapter without the declaration still gets truncated + footer.
    assert len(router._cap_oversized_output(_NoChunking(), payload, "job")) < len(payload)
