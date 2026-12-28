"""A ``post`` Feishu refuses with the generic 99992402 still reaches the user as plain text."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig

from feishu_plugin.adapter import FeishuAdapter


def _adapter():
    """An adapter on a stand-in client that refuses every ``post`` and records what lands."""
    landed: list[tuple[str, str]] = []

    def _answer(request):
        body = request.request_body
        if body.msg_type == "post":
            return SimpleNamespace(success=lambda: False, code=99992402, msg="field validation failed", data=None)
        landed.append((body.msg_type, body.content))
        return SimpleNamespace(success=lambda: True, code=0, data=SimpleNamespace(message_id=f"om_{len(landed)}"))

    upload = SimpleNamespace(create=lambda _request: SimpleNamespace(
        success=lambda: True, data=SimpleNamespace(file_key="fk", image_key="ik")))
    adapter = FeishuAdapter(PlatformConfig(extra={"app_id": "cli_x", "app_secret": "s"}))
    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        message=SimpleNamespace(create=_answer, reply=_answer, update=_answer), file=upload, image=upload)))
    return adapter, landed


@pytest.mark.parametrize("edit", [False, True])
async def test_refused_post_lands_as_plain_text(edit):
    adapter, landed = _adapter()
    if edit:
        result = await adapter.edit_message("oc_1", "om_9", "**done** now", finalize=True)
    else:
        result = await adapter.send("oc_1", "**done** now")
    assert result.success
    assert landed == [("text", '{"text": "done now"}')]


async def test_refused_captioned_upload_lands_as_attachment_then_caption(tmp_path):
    adapter, landed = _adapter()
    report = tmp_path / "report.pdf"
    report.write_bytes(b"x")
    result = await adapter.send_document("oc_1", str(report), caption="the **report**")
    assert result.success and result.message_id == "om_1"
    assert landed == [("file", '{"file_key": "fk"}'), ("text", '{"text": "the report"}')]
