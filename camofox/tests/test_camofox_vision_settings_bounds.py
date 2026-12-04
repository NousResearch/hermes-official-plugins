"""Tests that _vision_settings rejects non-finite and out-of-range config values."""

from camofox_plugin import camofox_tools


def test_vision_settings_clamps_invalid_timeout_and_temperature(monkeypatch):
    monkeypatch.setattr(
        camofox_tools,
        "read_raw_config",
        lambda: {"auxiliary": {"vision": {"timeout": "nan", "temperature": -0.5}, "camofox_vision": {}}},
    )
    assert camofox_tools._vision_settings() == (120.0, 0.1)

    monkeypatch.setattr(
        camofox_tools,
        "read_raw_config",
        lambda: {"auxiliary": {"vision": {"timeout": 0, "temperature": float("inf")}, "camofox_vision": {}}},
    )
    assert camofox_tools._vision_settings() == (120.0, 0.1)

    monkeypatch.setattr(
        camofox_tools,
        "read_raw_config",
        lambda: {"auxiliary": {"vision": {"timeout": 45, "temperature": 0.2}, "camofox_vision": {}}},
    )
    assert camofox_tools._vision_settings() == (45.0, 0.2)
