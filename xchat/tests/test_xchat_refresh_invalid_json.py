"""Tests for non-JSON / non-dict token refresh responses in xchat_plugin.api."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest


def _make_api(resp):
    from xchat_plugin.api import XChatApi

    class FakeHttp:
        async def post(self, url, data=None, auth=None):
            return resp

    return XChatApi(
        access_token="tok",
        refresh_token="ref",
        client_id="cid",
        client_secret="sec",
        client=FakeHttp(),
    )


def test_refresh_raises_xchat_api_error_on_non_json_200():
    from xchat_plugin.api import XChatApiError

    def _bad_json():
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    resp = SimpleNamespace(status_code=200, text="<html>proxy</html>", json=_bad_json)
    api = _make_api(resp)

    with pytest.raises(XChatApiError, match="non-JSON"):
        asyncio.run(api._refresh_access_token("tok"))


def test_refresh_raises_xchat_api_error_on_non_dict_200():
    from xchat_plugin.api import XChatApiError

    resp = SimpleNamespace(status_code=200, text="[]", json=lambda: [])
    api = _make_api(resp)

    with pytest.raises(XChatApiError, match="non-object"):
        asyncio.run(api._refresh_access_token("tok"))
