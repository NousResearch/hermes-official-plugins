"""Regression coverage for deferred Feishu SDK loading."""

import asyncio
import os
import tempfile
import threading
from unittest.mock import AsyncMock, patch

import pytest


def _feishu_adapter_module():
    """Import the adapter with the Windows app-data root available in CI."""
    with patch.dict(os.environ, {"LOCALAPPDATA": tempfile.gettempdir()}):
        from feishu_plugin import adapter

    return adapter


def test_configured_feishu_dependency_check_does_not_load_sdk():
    """Gateway configuration can validate Feishu without importing its SDK."""
    feishu_adapter = _feishu_adapter_module()

    # The plugin's deps come from its pyproject at install time: the check only probes the spec.
    with (
        patch.object(feishu_adapter, "FEISHU_AVAILABLE", False),
        patch("importlib.util.find_spec", return_value=object()) as find_spec,
    ):
        assert feishu_adapter.check_feishu_requirements() is True
        assert feishu_adapter.feishu_deps_present() is True
        assert feishu_adapter.FEISHU_AVAILABLE is False

    find_spec.assert_called_with("lark_oapi")
    with patch.object(feishu_adapter, "FEISHU_AVAILABLE", False), patch("importlib.util.find_spec", return_value=None):
        assert feishu_adapter.check_feishu_requirements() is False


def _configured_adapter(module, app_id):
    from gateway.config import PlatformConfig

    return module.FeishuAdapter(PlatformConfig(extra={
        "app_id": app_id, "app_secret": "secret_test", "connection_mode": "websocket",
    }))


def test_feishu_connect_loads_sdk_on_worker_thread():
    """Connecting must not occupy the loop's shared executor, even on the first import."""
    module = _feishu_adapter_module()
    adapter = _configured_adapter(module, "cli_test")
    caller = threading.get_ident()
    workers = []

    def load():
        workers.append(threading.get_ident())
        return True

    async def connect():
        await asyncio.get_running_loop().shutdown_default_executor()
        return await adapter.connect()

    try:
        with (
            patch.object(module, "FEISHU_AVAILABLE", False),
            patch.object(module, "_load_lark_oapi", side_effect=load),
            patch.object(adapter, "_connect_with_retry", new_callable=AsyncMock),
            patch.object(module, "acquire_scoped_lock", return_value=(True, {})),
        ):
            assert asyncio.run(connect()) is True
        assert len(workers) == 1 and workers[0] != caller
    finally:
        adapter._shutdown_sdk_executor()


def test_reconnect_joins_pending_sdk_load_after_cancellation():
    """A gateway deadline cancels connect(), but the thread doing the import keeps running."""
    module = _feishu_adapter_module()
    first = _configured_adapter(module, "cli_first")
    retry = _configured_adapter(module, "cli_retry")
    release = threading.Event()

    async def exercise():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def load():
            loop.call_soon_threadsafe(started.set)
            assert release.wait(10)
            return True

        with (
            patch.object(module, "FEISHU_AVAILABLE", False),
            patch.object(module, "_load_lark_oapi", side_effect=load) as load_sdk,
            patch.object(module, "acquire_scoped_lock", return_value=(True, {})) as acquire,
            patch.object(retry, "_connect_with_retry", new_callable=AsyncMock),
        ):
            pending = asyncio.create_task(first.connect())
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                first._shutdown_sdk_executor()
                loop.call_soon(release.set)
                assert await retry.connect(is_reconnect=True) is True
                load_sdk.assert_called_once_with()
                assert acquire.call_count == 1
            finally:
                release.set()
                retry._shutdown_sdk_executor()
                first._shutdown_sdk_executor()

    asyncio.run(exercise())


def test_failed_sdk_load_can_be_retried():
    module = _feishu_adapter_module()
    adapter = _configured_adapter(module, "cli_test")
    try:
        with (
            patch.object(module, "FEISHU_AVAILABLE", False),
            patch.object(module, "_load_lark_oapi", side_effect=[False, True]) as load_sdk,
            patch.object(adapter, "_connect_with_retry", new_callable=AsyncMock),
            patch.object(module, "acquire_scoped_lock", return_value=(True, {})),
        ):
            assert asyncio.run(adapter.connect()) is False
            assert asyncio.run(adapter.connect(is_reconnect=True)) is True
            assert load_sdk.call_count == 2
    finally:
        adapter._shutdown_sdk_executor()
