from gateway.config import PlatformConfig
from feishu_plugin.adapter import FeishuAdapter


def test_webhook_anomaly_history_is_bounded(monkeypatch):
    from feishu_plugin import adapter as module

    monkeypatch.setattr(module, "_FEISHU_WEBHOOK_RATE_MAX_KEYS", 2)
    adapter = FeishuAdapter(PlatformConfig())
    for source in ("a", "b", "a", "c"):
        adapter._record_webhook_anomaly(source, "400")
    assert set(adapter._webhook_anomaly_counts) == {"a", "c"}
    assert adapter._webhook_anomaly_counts["a"][0] == 2
