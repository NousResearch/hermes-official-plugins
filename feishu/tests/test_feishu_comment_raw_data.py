"""Tests for null / non-dict / invalid-UTF8 raw bodies in feishu_comment._exec_request."""

from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace


def _install_fake_lark(monkeypatch):
    lark_oapi = types.ModuleType("lark_oapi")
    lark_oapi.AccessTokenType = SimpleNamespace(TENANT="tenant")
    core = types.ModuleType("lark_oapi.core")
    enum_mod = types.ModuleType("lark_oapi.core.enum")
    enum_mod.HttpMethod = SimpleNamespace(GET="GET", POST="POST")
    model_mod = types.ModuleType("lark_oapi.core.model")
    base_req_mod = types.ModuleType("lark_oapi.core.model.base_request")

    class _Builder:
        def http_method(self, *_a): return self
        def uri(self, *_a): return self
        def token_types(self, *_a): return self
        def paths(self, *_a): return self
        def queries(self, *_a): return self
        def body(self, *_a): return self
        def build(self): return SimpleNamespace()

    base_req_mod.BaseRequest = SimpleNamespace(builder=lambda: _Builder())
    monkeypatch.setitem(sys.modules, "lark_oapi", lark_oapi)
    monkeypatch.setitem(sys.modules, "lark_oapi.core", core)
    monkeypatch.setitem(sys.modules, "lark_oapi.core.enum", enum_mod)
    monkeypatch.setitem(sys.modules, "lark_oapi.core.model", model_mod)
    monkeypatch.setitem(sys.modules, "lark_oapi.core.model.base_request", base_req_mod)


def test_exec_request_handles_null_data_and_invalid_utf8(monkeypatch):
    from feishu_plugin.feishu_comment import _exec_request

    _install_fake_lark(monkeypatch)

    for content in (b'{"code": 1, "data": null}', b"[]", b"\xff\xfe\xfd"):
        client = SimpleNamespace(
            request=lambda _req, c=content: SimpleNamespace(
                code=1, msg="err", raw=SimpleNamespace(content=c), data=None
            )
        )
        code, msg, data = asyncio.run(_exec_request(client, "GET", "/open-apis/test"))
        assert code == 1
        assert msg == "err"
        assert data == {}
