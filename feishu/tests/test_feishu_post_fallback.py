"""Regression tests for Feishu post validation and plain-text fallback."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from requests.exceptions import ConnectTimeout, ReadTimeout

_POST = "Here is **bold** text."
_TEXT = "Here is bold text."
_LEGACY_ERROR = "Content format of the post type is incorrect"
_SECRET_PROXY = "http://user:secret@network-proxy.invalid:8080/path"


@pytest.fixture(autouse=True)
def _no_inherited_proxy(monkeypatch):
    # ``error`` of a raised send is replaced when the proxy environment cannot be shown in full.
    for name in [n for n in os.environ if n.lower().endswith("_proxy")]:
        monkeypatch.setenv(name, "")


def _response(code, msg):
    return SimpleNamespace(code=code, msg=msg, success=lambda: code == 0)


@pytest.fixture
def adapter(monkeypatch):
    from feishu_plugin.adapter import FeishuAdapter
    from gateway.config import PlatformConfig

    instance = FeishuAdapter(PlatformConfig())

    async def direct(func, *args):
        return func(*args)

    monkeypatch.setattr(instance, "_run_blocking", direct)
    monkeypatch.setattr("feishu_plugin.adapter.asyncio.sleep", AsyncMock())
    return instance


def _message_api(adapter, endpoint, *outcomes):
    call = Mock(side_effect=outcomes)
    adapter._client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(**{endpoint: call})))
    )
    return call


def _send(adapter, endpoint, content=_POST):
    if endpoint == "update":
        return asyncio.run(adapter.edit_message("oc_chat", "om_existing", content))
    if endpoint == "reply":
        return asyncio.run(adapter.send("oc_chat", content, reply_to="om_existing"))
    return asyncio.run(adapter.send("oc_chat", content))


def _requests(call):
    return [args[0].request_body for args, _ in call.call_args_list]


@pytest.mark.parametrize("endpoint", ["create", "reply", "update"])
@pytest.mark.parametrize("code,msg", [(99992402, "field validation failed"), (None, _LEGACY_ERROR)])
def test_post_rejection_falls_back_to_text(adapter, endpoint, code, msg):
    accepted = SimpleNamespace(code=0, success=lambda: True, data=SimpleNamespace(message_id="om_fallback"))
    rejection = _response(code, msg)
    if endpoint == "reply" and code == 99992402:
        # A different anchor becomes eligible just as the post retry budget runs out.
        adapter._remember_thread_anchor("omt_thread", "om_newer")
        call = _message_api(adapter, endpoint, RuntimeError("offline"), RuntimeError("offline"), rejection, accepted)
        result = asyncio.run(adapter.send("oc_chat", _POST, reply_to="om_existing", metadata={"thread_id": "omt_thread"}))
        assert [c.args[0].message_id for c in call.call_args_list] == ["om_existing"] * 4
    else:
        call = _message_api(adapter, endpoint, rejection, accepted)
        result = _send(adapter, endpoint)

    requests = _requests(call)
    assert [request.msg_type for request in requests[-2:]] == ["post", "text"]
    assert json.loads(requests[-1].content) == {"text": _TEXT}
    if endpoint != "update":
        assert all(r.msg_type == "post" and r.uuid == requests[0].uuid for r in requests[:-1])
        assert requests[-1].uuid != requests[0].uuid
    assert result.success
    assert result.message_id == ("om_existing" if endpoint == "update" else "om_fallback")


@pytest.mark.parametrize("endpoint", ["create", "update"])
@pytest.mark.parametrize(
    "code,msg",
    [(123456, "field validation failed"), (199992402, "[199992402] invalid"),
     (123456, "request id 99992402"), (230001, "invalid parameter")],
)
def test_unrelated_post_rejection_does_not_fall_back(adapter, endpoint, code, msg):
    call = _message_api(adapter, endpoint, _response(code, msg), _response(0, "ok"))

    result = _send(adapter, endpoint)

    assert [request.msg_type for request in _requests(call)] == ["post"]
    assert not result.success
    assert result.error == f"[{code}] {msg}"


@pytest.mark.parametrize("endpoint", ["create", "update"])
@pytest.mark.parametrize("content,code,expected_type,success", [(_POST, 0, "post", True), (_TEXT, 99992402, "text", False)])
def test_successful_post_or_rejected_text_is_not_resent(adapter, endpoint, content, code, expected_type, success):
    call = _message_api(adapter, endpoint, _response(code, _LEGACY_ERROR))

    result = _send(adapter, endpoint, content)

    assert [request.msg_type for request in _requests(call)] == [expected_type]
    assert result.success is success


@pytest.mark.parametrize("message", [
    "[99992402] field validation failed", "99992402: invalid", "Code = 99992402", "code:99992402", _LEGACY_ERROR,
])
def test_raised_post_rejection_skips_post_retries_and_falls_back(adapter, message):
    call = _message_api(adapter, "create", RuntimeError(message), _response(0, "ok"))

    result = _send(adapter, "create")

    assert [request.msg_type for request in _requests(call)] == ["post", "text"]
    assert result.success


@pytest.mark.parametrize("first,second", [
    ("[199992402] field validation failed", "[999924020] invalid"),
    ("invalid request id abc99992402", "request id [99992402]"),
    ("request id 99992402", "field validation failed"),
    ("[230001] invalid parameter", "code:230001"),
])
def test_unrelated_exception_keeps_a_post_retry(adapter, first, second):
    call = _message_api(adapter, "create", RuntimeError(first), RuntimeError(second), _response(0, "ok"))

    result = _send(adapter, "create")

    assert [request.msg_type for request in _requests(call)] == ["post"] * 3
    assert len({r.uuid for r in _requests(call)}) == 1
    assert result.success


def test_sdk_setup_errors_are_not_message_rejections(adapter):
    from lark_oapi.core.exception import (
        AccessTokenException, ClientAssertionException, NoAuthorizationException, ObtainAccessTokenException,
    )

    # The SDK verifies authorization before it sends the IM request. Neither a
    # leading code nor a format phrase from that step describes a rejected post.
    for failure in (
        AccessTokenException(400, 99992402, "invalid", ""),
        ObtainAccessTokenException("setup failed", 99992402, "invalid"),
        ClientAssertionException(99992402, "invalid"),
        NoAuthorizationException(_LEGACY_ERROR),
    ):
        call = _message_api(adapter, "create", failure, failure, _accepted("om_post"))
        assert _send(adapter, "create").success
        assert [r.msg_type for r in _requests(call)] == ["post"] * 3
        assert len({r.uuid for r in _requests(call)}) == 1
        for downgrade in (False, True):
            _finalize_failed_edit(adapter, failure, downgrade=downgrade)
            # Setup for the retry can fail without disproving the first dispatch.
            head = [_response(99992402, "invalid")] if downgrade else []
            call = _message_api(adapter, "update", *head, ReadTimeout("read timed out"), failure)
            result = asyncio.run(adapter.edit_message("oc_chat", "om_existing", _POST, finalize=True))
            assert not result.success and result.raw_response["delivery_uncertain"]
            assert call.call_count == len(head) + 2


@pytest.mark.parametrize("raised", [False, True])
def test_invalid_text_parameter_beats_transient_wording(adapter, raised):
    # After a visible head, send_chunks replaces the SDK response with partial metadata.
    long_post = _POST + "\n" + "x" * adapter.MAX_MESSAGE_LENGTH
    for content, head in ((_TEXT, []), (_POST, []), (long_post, [_accepted("om_head")])):
        for code in (230001, 99992402):
            error = f"[{code}] invalid network field"
            refusal = RuntimeError(error) if raised else _response(code, "invalid network field")
            posts = head + [_response(99992402, "invalid")] if content != _TEXT else []
            call = _message_api(adapter, "create", *posts, refusal, _accepted("om_duplicate"))
            result = asyncio.run(adapter._send_with_retry("oc_chat", content))
            assert [r.msg_type for r in _requests(call)] == ["post"] * len(posts) + ["text"]
            assert not result.success and result.error == error
            assert adapter._is_partial_delivery(result) is bool(head)
            assert adapter._send_retry_is_final(result)

    # Stream edits classify the displayed error independently of the normal retry hook.
    failure = RuntimeError("[230001] invalid rate field") if raised else _response(230001, "invalid rate field")
    updates = _finalize_failed_edit(adapter, failure, downgrade=True)
    assert json.loads(updates[1].content)["text"].endswith(_TEXT)


def test_core_retries_transient_text_failures_but_never_restarts_a_refused_downgrade(adapter):
    for post in (_response(99992402, "post refused"), RuntimeError("[99992402] field validation failed")):
        for failures, error in (
            ([_response(99992402, "text refused")], "[99992402] text refused"),
            ([RuntimeError("[99992402] text refused")], "[99992402] text refused"),
            ([_response(230001, "invalid text")], "[230001] invalid text"),
            ([_response(99992402, "invalid network field")], "[99992402] invalid network field"),
            ([RuntimeError("network error")] * 2 + [RuntimeError("[230001] invalid text")], "[230001] invalid text"),
            ([RuntimeError("network error")] * 2 + [RuntimeError("read timed out")], "read timed out"),
        ):
            call = _message_api(adapter, "create", post, *failures, _accepted("om_unexpected"))
            result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
            requests = _requests(call)
            assert [r.msg_type for r in requests] == ["post"] + ["text"] * len(failures)
            assert len({r.uuid for r in requests[1:]}) == 1
            assert not result.success and result.error == error

        for failures in ([_response(429, "too many requests")], [RuntimeError("network error")] * 3,
                         [_response(123456, "corporate-proxy.invalid: connect timeout")],
                         [_response(123456, "connection timed out")],
                         [_response(123456, "corporate network failure")], [RuntimeError("rate-limit exceeded")] * 3):
            call = _message_api(adapter, "create", post, *failures, _accepted("om_retry"))
            result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
            assert result.success and result.message_id == "om_retry"
            requests = _requests(call)
            assert [r.msg_type for r in requests] == ["post"] + ["text"] * len(failures) + ["post"]
            assert requests[-1].content == requests[0].content


@pytest.mark.parametrize("redacted", [False, True])
def test_later_chunk_fallback_exception_does_not_replay_visible_head(adapter, monkeypatch, redacted):
    from requests.exceptions import ConnectionError

    if redacted:
        monkeypatch.setenv("HTTPS_PROXY", _SECRET_PROXY)
    monkeypatch.setattr(adapter, "truncate_message", lambda *_: [_POST, "tail"])
    # The first chunk becomes the implicit target. It isn't a new route for the refused tail.
    adapter._remember_thread_anchor("omt_thread", "om_initial")
    call = _message_api(adapter, "reply", _accepted("om_head"), _response(99992402, "invalid"),
                        *[ConnectionError("connection reset")] * 3, _accepted("om_duplicate"))
    result = asyncio.run(adapter._send_with_retry("oc_chat", _POST + "\ntail", metadata={"thread_id": "omt_thread"}))
    assert not result.success and ("connection reset" in result.error) is not redacted
    assert "secret" not in result.error
    assert adapter._is_partial_delivery(result)
    assert not result.retryable and adapter._send_retry_is_final(result)
    assert (result.raw_response["delivered_chunks"], result.raw_response["total_chunks"]) == (1, 2)
    assert [c.args[0].message_id for c in call.call_args_list] == ["om_initial"] + ["om_head"] * 4
    requests = _requests(call)
    assert [r.msg_type for r in requests] == ["post", "post", "text", "text", "text"]
    assert len({r.uuid for r in requests[:3]}) == 3
    assert len({r.uuid for r in requests[2:]}) == 1


def test_update_exception_uses_same_message(adapter):
    call = _message_api(adapter, "update", RuntimeError("[99992402] invalid"), _response(0, "ok"))
    result = _send(adapter, "update", "```python")  # a stream update may contain only the opening fence
    assert result.success and result.message_id == "om_existing"
    assert [r.msg_type for r in _requests(call)] == ["post", "text"]
    assert json.loads(_requests(call)[1].content) == {"text": "```python"}
    assert [c.args[0].message_id for c in call.call_args_list] == ["om_existing"] * 2

    for rejection in (_response(99992402, "invalid"), RuntimeError("[99992402] invalid"), _response(None, _LEGACY_ERROR)):
        for final in (False, True):
            for accepted in (True, False):
                answer = _accepted("om_existing") if accepted else _response(403, "forbidden")
                call = _message_api(adapter, "update", ReadTimeout("read timed out"), rejection, answer)
                result = asyncio.run(adapter.edit_message("oc_chat", "om_existing", _POST, finalize=final))
                assert [r.msg_type for r in _requests(call)] == ["post", "post", "text"]
                assert all(c.args[0].message_id == "om_existing" for c in call.call_args_list)
                assert json.loads(_requests(call)[-1].content) == {"text": _TEXT}
                if accepted:
                    assert result.success and result.raw_response is answer
                else:
                    assert result.raw_response["delivery_uncertain"] and not result.retryable
                    assert result.raw_response["partial_overflow" if final else "skipped"]


def _accepted(message_id):
    return SimpleNamespace(success=lambda: True, data=SimpleNamespace(message_id=message_id))


def _upload(adapter, tmp_path, method, filename, outcomes, caption=_POST, *, reanchor=False, implicit=False):
    path = tmp_path / filename
    path.write_bytes(b"test upload")
    call = _message_api(adapter, "reply", *outcomes)
    upload = Mock(return_value=SimpleNamespace(
        success=lambda: True, data=SimpleNamespace(file_key="file-key", image_key="img-key"),
    ))
    adapter._client.im.v1.file = adapter._client.im.v1.image = SimpleNamespace(create=upload)
    metadata = {"thread_id": "omt_thread"}
    if implicit:
        metadata["reply_to_message_id"] = "om_anchor"
        adapter._remember_thread_anchor("omt_thread", "om_anchor")
    result = asyncio.run(getattr(adapter, method)(
        "oc_chat", str(path), caption=caption, reply_to=None if implicit else "om_anchor", metadata=metadata,
    ))
    upload.assert_called_once()
    targets = [c.args[0].message_id for c in call.call_args_list]
    if reanchor:
        assert targets == ["om_anchor"] * 3 + ["om_attachment"]
    else:
        assert targets and set(targets) == {"om_anchor"}
    return result, _requests(call)


@pytest.mark.parametrize("method,filename,kind", [
    ("send_image_file", "photo.png", "image"), ("send_document", "notes.pdf", "file"),
    ("send_voice", "clip.ogg", "audio"), ("send_video", "demo.mp4", "media"),
])
@pytest.mark.parametrize("raised", [False, True])
def test_caption_fallback_reuses_key_and_keeps_topic(adapter, tmp_path, method, filename, kind, raised):
    rejection = RuntimeError("[99992402] invalid") if raised else _response(99992402, "invalid")
    result, requests = _upload(adapter, tmp_path, method, filename, [
        rejection, _accepted("om_attachment"), _accepted("om_caption"),
    ], implicit=not raised)
    assert [r.msg_type for r in requests] == ["post", kind, "text"]
    assert all(r.reply_in_thread for r in requests)
    assert len({r.uuid for r in requests}) == 3
    key = {"image_key": "img-key"} if kind == "image" else {"file_key": "file-key"}
    assert json.loads(requests[1].content) == key
    assert json.loads(requests[2].content) == {"text": _POST}
    assert result.success and result.message_id == "om_caption"
    assert result.continuation_message_ids == ("om_attachment",)


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("redacted", [False, True])
def test_caption_failure_is_partial_and_does_not_resend_file(adapter, tmp_path, monkeypatch, raises, redacted):
    if redacted:
        monkeypatch.setenv("HTTPS_PROXY", _SECRET_PROXY)
    # A returned 99992402 retries the caption against the newly cached attachment anchor.
    errors = [RuntimeError("offline")] * 3 if raises else [_response(99992402, "refused")] * 2
    result, requests = _upload(adapter, tmp_path, "send_document", "notes.pdf", [
        _response(None, _LEGACY_ERROR), _accepted("om_attachment"), *errors,
    ], reanchor=not raises)
    assert not result.success and result.message_id == "om_attachment"
    assert adapter._is_partial_delivery(result)
    assert result.raw_response["delivered_chunks"] == 1
    assert [r.msg_type for r in requests[:3]] == ["post", "file", "text"]
    assert all(r.msg_type == "text" and r.reply_in_thread for r in requests[2:])
    assert len({r.uuid for r in requests[2:]}) == (1 if raises else 2)
    if raises and redacted:
        assert result.error and not any(s in result.error for s in ("offline", "secret", "/path", "network-proxy"))
        assert not result.retryable
    else:
        assert ("offline" if raises else "refused") in result.error


@pytest.mark.parametrize("caption,outcomes,types,ok", [
    (None, [_response(99992402, "invalid")], ["file"], False),
    (_POST, [_response(123, "field validation failed")], ["post"], False),
    (_POST, [_accepted("ok")], ["post"], True),
    (_POST, [_response(99992402, "invalid"), _response(123, "file refused")], ["post", "file"], False),
])
def test_media_stops_without_sending_caption(adapter, tmp_path, caption, outcomes, types, ok):
    result, requests = _upload(adapter, tmp_path, "send_document", "notes.pdf", outcomes, caption)
    assert [r.msg_type for r in requests] == types
    assert result.success is ok
    assert not adapter._is_partial_delivery(result)


@pytest.mark.parametrize("content", [_POST, _TEXT], ids=["after_rejected_post", "plain_text"])
@pytest.mark.parametrize("redacted", [False, True])
@pytest.mark.parametrize("message,kind,attempts", [
    ("[99992402] invalid network field", "validation", 1),
    ("[230001] invalid network field", "validation", 1),
    ("network error", "retryable", 3),
    ("read timed out", "timeout", 3),
    ("too many requests", "rate_limited", 3),
    ("offline", "other", 3),
])
def test_proxy_redaction_keeps_the_retry_decision(adapter, monkeypatch, caplog, redacted, message, kind, attempts, content):
    if redacted:
        # A host must neither manufacture a flood penalty nor hide a real one.
        proxy = _SECRET_PROXY.replace("network", "flood") if kind == "retryable" else _SECRET_PROXY
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        monkeypatch.setenv("NO_PROXY", "")
    retryable = kind in ("retryable", "rate_limited")
    sends = 3 if retryable else 1
    head = [_response(99992402, "invalid")] if content == _POST else []
    outcomes = (head + [RuntimeError(message)] * attempts) * sends
    if redacted and kind == "retryable":
        from requests.exceptions import ProxyError

        # The transport can echo the proxy host in the original error, too.
        outcomes[-1] = ProxyError("Cannot connect to proxy flood-proxy.invalid")
    # Core sends a failure notice after exhausting connection retries, never during a flood penalty.
    call = _message_api(adapter, "create", *outcomes, _accepted("om_notice"))
    result = asyncio.run(adapter._send_with_retry("oc_chat", content))

    requests = _requests(call)
    if kind == "retryable":
        assert requests[-1].content != requests[0].content
        requests = requests[:-1]
    assert [r.msg_type for r in requests] == (["post"] * len(head) + ["text"] * attempts) * sends
    texts = [r for r in requests if r.msg_type == "text"]
    assert all(json.loads(r.content) == {"text": _TEXT} for r in texts)
    assert len({r.uuid for r in texts}) == sends
    assert not result.success and result.retryable is retryable
    assert adapter._send_retry_is_final(result) is (not retryable)
    assert adapter._is_timeout_error(result.error) is (kind == "timeout")
    if redacted:
        assert message not in result.error
        assert all(s not in result.error + caplog.text for s in ("secret", "/path"))
    elif kind == "rate_limited":
        assert message in result.error and _stream_consumer(adapter)._is_flood_error(result)
    else:
        assert result.error == message


@pytest.mark.parametrize("redacted", [False, True])
def test_transport_timeout_after_core_retry_keeps_delivery_uncertainty(adapter, monkeypatch, redacted):
    from http.client import RemoteDisconnected

    from requests.exceptions import ChunkedEncodingError, ConnectionError, ConnectTimeout, ProxyError, ReadTimeout
    from urllib3.exceptions import ProtocolError, ReadTimeoutError

    if redacted:
        monkeypatch.setenv("HTTPS_PROXY", _SECRET_PROXY.replace("network", "readtimeout-flood"))
    # A proxy hostname is not a timeout or a flood penalty. A wrapped response
    # read timeout, on the other hand, can follow delivery (requests.models).
    post = _response(99992402, "invalid")
    for failure in (
        ProxyError("Cannot connect to readtimeout-flood-proxy.invalid"),
        ConnectionError("Cannot connect to readtimeout-flood-proxy.invalid"),
        ConnectionError("Cannot connect to readtimeout-proxy"),
        ConnectionError("HTTPConnectionPool(host='readtimeout', port=8080): connection refused"),
        ConnectionError("HTTPConnectionPool(host='proxy.timeout', port=8080): connection refused"),
        ConnectionError("Cannot connect to http://timeout:8080/"),
        RuntimeError("requests.exceptions.ConnectTimeout: stalled"),
        RuntimeError("connect timeout"), ConnectTimeout("connect timed out"),
    ):
        call = _message_api(adapter, "create", post, *[failure] * 3, _accepted("om_retry"))
        result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
        assert result.success and result.message_id == "om_retry"
        assert [r.msg_type for r in _requests(call)] == ["post", "text", "text", "text", "post"]
    for message in ("network-proxy.invalid: offline", "readtimeout-proxy.invalid: offline", "network timeout"):
        call = _message_api(adapter, "create", post, *[RuntimeError(message)] * 3, _accepted("om_duplicate"))
        result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
        assert not result.success and not result.retryable, message
        assert adapter._is_timeout_error(result.error) is (message == "network timeout")
        assert call.call_count == 4
    connect = ConnectTimeout("connect timed out")
    read = ReadTimeout("network read timed out")
    # requests wraps a disconnect while waiting for the response in ConnectionError,
    # just like a connect failure. Only a new connection is safe to retry with a fresh UUID.
    lost = ProtocolError("Connection aborted.", RemoteDisconnected("closed without response"))
    for failure in (ConnectionError(lost), ChunkedEncodingError(lost), ConnectionResetError(),
                    json.JSONDecodeError("truncated response", "", 0)):
        call = _message_api(adapter, "create", post, failure, connect, connect, _accepted("om_duplicate"))
        result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
        assert not result.success and not result.retryable and result.raw_response["delivery_uncertain"]
        assert [r.msg_type for r in _requests(call)] == ["post", "text", "text", "text"]
        assert len({r.uuid for r in _requests(call)}) == 2
        consumer, created = _finalized_edit(adapter, failure, downgrade=True)
        assert consumer._delivery_uncertain and not created
    # Core checks its timeout guard only on the first attempt. A timeout returned
    # on a later attempt must also stop before a new plain fallback with a fresh UUID.
    for timeout in (
        _sdk_response(200, 123456, "read timeout"), _sdk_response(200, 123456, "ReadTimeout"),
        _sdk_response(200, 123456, "HTTPConnectionPool(host='timeout', port=8080): read timeout:30"),
        _sdk_response(200, 123456, "requests.exceptions.WriteTimeout: stalled"),
        _sdk_response(200, 123456, "requests.exceptions.readtimeout: stalled"),
        _sdk_response(200, 123456, "network read timeout"), _sdk_response(408, 123456, "network failure"),
        _sdk_response(200, 408, "network failure"),
    ):
        for prior in ([], [read], [connect] * 3):
            call = _message_api(adapter, "create", *prior, timeout, _accepted("om_duplicate"))
            result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
            requests = _requests(call)
            assert [r.msg_type for r in requests] == ["post"] * (len(prior) + 1), timeout.msg
            assert len({r.uuid for r in requests}) == (2 if connect in prior else 1)
            assert not result.success and not result.retryable and adapter._is_timeout_error(result.error)
            assert adapter._send_retry_is_final(result)

    wrapped = ConnectionError(ReadTimeoutError(Mock(), "/", "response stalled"))
    for first, last in (
        (read, read), (read, connect), (read, _response(429, "too many requests")), (wrapped, connect),
        (RuntimeError("network read timeout"), connect), (ConnectionError("write timeout"), connect),
    ):
        # A later failure on the same UUID cannot disprove delivery on the first read timeout.
        call = _message_api(adapter, "create", post, *[connect] * 3, post, first, first, last, _accepted("om_duplicate"))
        result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
        requests = _requests(call)
        assert [r.msg_type for r in requests] == ["post", "text", "text", "text"] * 2
        assert len({r.uuid for r in requests}) == 4
        assert not result.success and not result.retryable
        assert adapter._is_timeout_error(result.error)
        assert not adapter._is_retryable_error(result.error)  # restart acknowledgements also read the text
        assert adapter._send_retry_is_final(result)

    # A definitive refusal belongs to this target. It must not mask a later
    # connection failure on a new anchor, or be lost behind the earlier timeout.
    call = _message_api(adapter, "create", post, read, _response(403, "forbidden"))
    result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
    assert not result.success and result.error == "[403] forbidden"
    adapter._remember_thread_anchor("omt_thread", "om_new")
    call = _message_api(adapter, "reply", read, post, connect, _accepted("om_retry"))
    result = asyncio.run(adapter._send_with_retry(
        "oc_chat", _POST, reply_to="om_old", metadata={"thread_id": "omt_thread"},
    ))
    assert result.success and result.message_id == "om_retry"
    assert [c.args[0].message_id for c in call.call_args_list] == ["om_old", "om_old", "om_new", "om_old"]

    call = _message_api(adapter, "create", read, connect, _accepted("om_confirmed"))
    result = asyncio.run(adapter._send_with_retry("oc_chat", _TEXT))
    assert result.success and result.message_id == "om_confirmed"
    assert len(_requests(call)) == 3 and len({r.uuid for r in _requests(call)}) == 1


def _stream_consumer(adapter):
    from gateway.stream_consumer import GatewayStreamConsumer

    consumer = GatewayStreamConsumer(adapter, "oc_chat")
    consumer._message_id = "om_existing"
    consumer._last_sent_text = "An existing visible prefix of sufficient length. "
    consumer._already_sent = True
    consumer._accumulated = consumer._last_sent_text + _POST
    return consumer


@pytest.mark.parametrize("proxy", [
    "http://corporate-proxy.invalid:8080", "http://user:secret@corporate-proxy.invalid:8080/path",
])
def test_stream_final_send_distinguishes_uncertain_refused_and_rate_limited(adapter, monkeypatch, proxy):
    from requests.exceptions import ReadTimeout, Timeout

    monkeypatch.setenv("HTTPS_PROXY", proxy)
    for failures, uncertain, retry in (
        ([ReadTimeout("corporate-proxy.invalid: read timed out")] * 3, True, False),
        ([RuntimeError("network read timeout")] * 3, True, False),
        ([RuntimeError("invalid timeout field")] * 3, False, False),
        ([_response(123456, "network read timeout")], True, False),
        ([_response(123456, "connect timed out")], False, False),
        ([_response(123456, "CONNECTTIMEOUT")], False, False),
        ([RuntimeError("write timeout")] * 3, True, False),
        ([RuntimeError("timeout")] * 3, True, False),
        ([RuntimeError("network-proxy.invalid: request timeout")] * 3, True, False),
        ([RuntimeError("requests.exceptions.ReadTimeout: network failure")] * 3, True, False),
        ([RuntimeError("flood-proxy.invalid: offline")] * 3, False, False),
        ([RuntimeError("flood-proxy: offline")] * 3, False, False),
        ([Timeout("network request stalled")] * 3, True, False),
        ([_response(230001, "invalid rate field")], False, False),
        ([_response(123456, "invalid rate field")], False, False),
        ([_response(123456, "flood-proxy.invalid: offline")], False, False),
        ([RuntimeError("rate-limit.invalid: offline")] * 3, False, False),
        ([RuntimeError("rate-limit exceeded")] * 3, False, True),
        ([RuntimeError("rate_limited")] * 3, False, True),
        ([RuntimeError("[230001] invalid rate field")], False, False),
        ([_response(99992402, "invalid timeout field")], False, False),
        ([RuntimeError("[99992402] invalid timeout field")], False, False),
        ([_response(429, "too many requests")], False, True),
        ([RuntimeError("too many requests")] * 3, False, True),
    ):
        call = _message_api(adapter, "create", _response(99992402, "invalid"), *failures, _accepted("om_retry"))
        consumer = _stream_consumer(adapter)
        asyncio.run(consumer._send_fallback_final(_POST))
        requests = _requests(call)
        expected = ["post"] + ["text"] * len(failures) + (["post"] if retry else [])
        assert [r.msg_type for r in requests] == expected, failures
        assert len({r.uuid for r in requests}) == (3 if retry else 2)
        assert all(json.loads(r.content) == {"text": _TEXT} for r in requests if r.msg_type == "text")
        assert consumer._delivery_uncertain is uncertain, failures
        assert consumer._final_content_delivered is (uncertain or retry), failures


def _finalize_failed_edit(adapter, failure, *, downgrade):
    refused = [_response(99992402, "invalid")] if downgrade else []
    update = _message_api(adapter, "update", *refused, failure, _accepted("om_existing"))
    create = Mock(return_value=_accepted("om_tail"))
    adapter._client.im.v1.message.create = create
    consumer = _stream_consumer(adapter)
    asyncio.run(consumer._finalize_edit_path(SimpleNamespace(update_visible=False)))
    # A subsequent edit can remove the cursor from the already visible prefix.
    expected = ["post", "text"] if downgrade else ["post"]
    assert [r.msg_type for r in _requests(update)][:len(expected)] == expected
    assert all(c.args[0].message_id == "om_existing" for c in update.call_args_list)
    assert consumer._flood_strikes == 0
    assert [r.msg_type for r in _requests(create)] == ["post"]
    assert consumer._final_content_delivered
    return _requests(update)


@pytest.mark.parametrize("host", ["proxy", "corporate-proxy", "flood-proxy"])
@pytest.mark.parametrize("downgrade", [False, True])
def test_failed_edit_fallback_is_finalized_the_same_for_any_proxy_name(adapter, monkeypatch, host, downgrade):
    from requests.exceptions import ProxyError

    monkeypatch.setenv("HTTPS_PROXY", f"http://{host}.invalid:8080/path")
    _finalize_failed_edit(adapter, ProxyError("cannot connect to proxy"), downgrade=downgrade)


def _sdk_response(status, code, msg):
    from lark_oapi.api.im.v1 import CreateMessageResponse
    from lark_oapi.core.json import JSON
    from lark_oapi.core.model import RawResponse

    raw = RawResponse()
    raw.status_code = status
    raw.content = JSON.marshal(dict(code=code, msg=msg)).encode()
    response = JSON.unmarshal(raw.content.decode(), CreateMessageResponse)
    response.raw = raw
    return response


@pytest.mark.parametrize("proxy", ["http://corporate-proxy.invalid:8080", _SECRET_PROXY.replace("network", "corporate")])
@pytest.mark.parametrize("msg", ["Too many requests", "Rate exceeded", "rate_limited", "\u8bf7\u6c42\u8fc7\u4e8e\u9891\u7e41"])
def test_rate_limit_retries_only_without_an_uncertain_attempt(adapter, monkeypatch, proxy, msg):
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    # Exercise HTTP status and API code independently, plus wording alone for English errors.
    signals = [(429, 429), (429, 123456), (200, 429)]
    if msg.isascii():
        signals.append((200, 123456))
    for status, code in signals:
        for uncertain in (True, False):
            first = [ReadTimeout("read timed out")] if uncertain else []
            for stream in (True, False):
                call = _message_api(adapter, "create", _response(99992402, "invalid"), *first,
                                    _sdk_response(status, code, msg), _accepted("om_retry"))
                if stream:
                    consumer = _stream_consumer(adapter)
                    asyncio.run(consumer._send_fallback_final(_POST))
                    assert consumer._delivery_uncertain is uncertain
                    assert consumer._final_content_delivered
                else:
                    result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
                    assert result.success is not uncertain
                    assert adapter._is_timeout_error(result.error) is uncertain
                requests = _requests(call)
                assert [r.msg_type for r in requests] == ["post", "text", "text" if uncertain else "post"]
                assert len({r.uuid for r in requests}) == (2 if uncertain else 3)


def test_only_a_definitive_refusal_ends_the_uncertainty_of_a_timed_out_send(adapter):
    for response in (_sdk_response(503, 503, "unavailable"), _sdk_response(408, 408, "request timeout"),
                     _sdk_response(200, None, "unavailable"), None):
        call = _message_api(adapter, "create", ReadTimeout("read timed out"), response, _accepted("om_duplicate"))
        consumer = _stream_consumer(adapter)
        asyncio.run(consumer._send_fallback_final(_POST))
        requests = _requests(call)
        # Only the transport retries, with the same key and payload.
        assert [r.msg_type for r in requests] == ["post", "post"] and len({r.uuid for r in requests}) == 1
        assert len({r.content for r in requests}) == 1 and consumer._delivery_uncertain
        for head in ([], [_response(99992402, "invalid")]):
            call = _message_api(adapter, "create", *head, response, _accepted("om_duplicate"))
            result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
            assert not result.success and not result.retryable and call.call_count == len(head) + 1
            call = _message_api(adapter, "create", *head, response, _accepted("om_duplicate"))
            consumer = _stream_consumer(adapter)
            asyncio.run(consumer._send_fallback_final(_POST))
            assert consumer._delivery_uncertain and call.call_count == len(head) + 1
    # A definitive refusal does rule out delivery, so the plain-text downgrade still happens.
    call = _message_api(adapter, "create", ReadTimeout("read timed out"),
                        _response(99992402, "invalid"), _accepted("om_fallback"))
    consumer = _stream_consumer(adapter)
    asyncio.run(consumer._send_fallback_final(_POST))
    requests = _requests(call)
    assert requests[-1].msg_type == "text" and not consumer._delivery_uncertain
    assert consumer._final_content_delivered


@pytest.mark.parametrize("method,filename,kind", [
    ("send_image_file", "photo.png", "image"), ("send_document", "notes.pdf", "file"),
    ("send_voice", "clip.ogg", "audio"), ("send_video", "demo.mp4", "media"),
])
@pytest.mark.parametrize("failures,ok", [
    ([ReadTimeout("read timed out"), ConnectTimeout("connect timed out"), ConnectTimeout("connect timed out")], False),
    ([ReadTimeout("read timed out")] * 3, False),
    ([ConnectTimeout("connect timed out")] * 3, True),
    ([ReadTimeout("read timed out"), ConnectTimeout("connect timed out"), _accepted("om_attachment")], "sent"),
])
def test_native_attachment_leg_keeps_delivery_uncertainty(adapter, tmp_path, method, filename, kind, failures, ok):
    result, requests = _upload(adapter, tmp_path, method, filename, [
        _response(99992402, "invalid"), *failures, _accepted("om_caption"),
    ])
    native = [r for r in requests if r.msg_type == kind]
    assert len(native) == 3 and len({r.uuid for r in native}) == 1
    assert result.success is (ok == "sent")
    assert result.retryable is (ok is True)
    assert adapter._is_timeout_error(result.error) is (ok is False)
    assert [r.msg_type for r in requests] == ["post"] + [kind] * 3 + (["text"] if ok == "sent" else [])


@pytest.mark.parametrize("host", ["proxy.invalid", "readtimeout-proxy.invalid", "corporate-proxy.invalid"])
def test_a_returned_refusal_is_never_counted_as_a_delivered_timeout(adapter, monkeypatch, host):
    from gateway.restart_ack import send_restart_ack

    # Neither request succeeded; a host or field name must not read as 'timeout' or 'rate' to core.
    monkeypatch.setenv("HTTPS_PROXY", f"http://user:secret@{host}:8080/path")
    runner = SimpleNamespace(_reply_metadata=lambda e: None, _reply_anchor_for_event=lambda e: None)
    event = SimpleNamespace(source=SimpleNamespace(chat_id="oc_chat"))
    post = _response(99992402, "invalid")
    for response in (
        _sdk_response(403, 403, f"{host}: forbidden"),
        _sdk_response(403, 403, f"{host}: access to rate limit settings denied"),
        _sdk_response(403, 403, f"{host}: forbidden: invalid timeout field"),
        _sdk_response(200, 99991401, f"{host}: access denied by network policy"),
        _sdk_response(200, 99991672, f"{host}: missing scope im:timeout"),
        _sdk_response(200, 230002, f"{host}: message revoked after timeout"),
        _sdk_response(200, 230021, f"{host}: rate limit field too long"),
        _sdk_response(200, 99991663, f"{host}: token timeout"),
        _sdk_response(200, 123456, f"{host}: invalid timeout field"),
        _sdk_response(200, 123456, f"{host}: invalid network field"),
        _sdk_response(200, 123456, f"{host}: invalid field 'timeout'"),
        _sdk_response(200, 123456, f"{host}: invalid parameter: timeout"),
        _sdk_response(200, 123456, f"{host}: field validation failed: timeout"),
        _sdk_response(200, 123456, f"{host}: timeout must be an integer"),
        _sdk_response(200, 123456, f"{host}: timeout: invalid value"),
    ):
        call = _message_api(adapter, "create", post, response, _accepted("om_fallback"))
        consumer = _stream_consumer(adapter)
        asyncio.run(consumer._send_fallback_final(_POST))
        assert [r.msg_type for r in _requests(call)] == ["post", "text"]
        assert not consumer._delivery_uncertain and not consumer._final_content_delivered, response.msg
        refused = adapter._response_error_result(response, default_message="send failed")
        assert refused.raw_response is response and not refused.retryable
        assert not adapter._is_timeout_error(refused.error) and not adapter._is_rate_limited_error(refused.error)
        _message_api(adapter, "create", post, response)
        assert not asyncio.run(send_restart_ack(runner, adapter, event, _POST))

    for status, msg, delivered in ((200, "ReadTimeout", True), (200, "network write timeout", True),
                                   (200, "connection timed out", False), (429, "busy", False)):
        _message_api(adapter, "create", post, _sdk_response(status, 123456, f"{host}: {msg}"))
        assert asyncio.run(send_restart_ack(runner, adapter, event, _POST)) is delivered, msg


@pytest.mark.parametrize("proxy", [None, _SECRET_PROXY])
@pytest.mark.parametrize("msg", ["read timed out", "read timeout", "request timeout", "proxy.invalid: read timeout"])
def test_a_returned_timeout_keeps_an_earlier_timed_out_attempt_uncertain(adapter, monkeypatch, proxy, msg):
    if proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
    # Without HTTP 408 the wording is all there is; a later timeout never proves the first attempt failed.
    call = _message_api(adapter, "create", ReadTimeout("read timed out"), _response(123456, msg), _accepted("om_dup"))
    result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
    assert [r.msg_type for r in _requests(call)] == ["post", "post"] and not result.success
    assert len({r.uuid for r in _requests(call)}) == 1
    assert adapter._is_timeout_error(result.error)
    # The same wording as a fresh answer is reported as a timeout, not replayed as plain text.
    call = _message_api(adapter, "create", _response(123456, msg), _accepted("om_fallback"))
    result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
    assert [r.msg_type for r in _requests(call)] == ["post"] and adapter._is_timeout_error(result.error)


@pytest.mark.parametrize("proxy", [None, _SECRET_PROXY])
@pytest.mark.parametrize("code,msg", [(99991402, "请求过于频繁"), (11020, "请求过于频繁"), (11021, "Too many requests")])
def test_feishu_rate_limit_codes_recover_like_a_flood_penalty(adapter, monkeypatch, proxy, code, msg):
    if proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
    # The wording is localized; only the code says this is a rate limit.
    refusal = _sdk_response(200, code, msg)
    call = _message_api(adapter, "create", _response(99992402, "invalid"), refusal, _accepted("om_retry"))
    consumer = _stream_consumer(adapter)
    asyncio.run(consumer._send_fallback_final(_POST))
    requests = _requests(call)
    assert [r.msg_type for r in requests] == ["post", "text", "post"] and len({r.uuid for r in requests}) == 3
    assert consumer._final_content_delivered
    call = _message_api(adapter, "create", _response(99992402, "invalid"), refusal, _accepted("om_retry"))
    # Core's ordinary retry path treats it as a flood penalty and recovers on the second send.
    result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
    assert result.success and [r.msg_type for r in _requests(call)] == ["post", "text", "post"]


@pytest.mark.parametrize("code,msg", [(99991402, "请求过于频繁"), (503, "unavailable"), (50001, "unavailable"), (99991663, "invalid access token")])
def test_a_structured_transient_code_keeps_an_earlier_timeout_uncertain(adapter, monkeypatch, code, msg):
    post = _response(99992402, "invalid")
    for proxy in ("", _SECRET_PROXY):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        # An upstream network diagnostic is not proof that a server error
        # happened before the update landed, nor is it a local flood penalty.
        if code in (503, 50001):
            for status, api_code in ((200, code), (503, 123456)):
                for detail in ("network error", "connection timed out", "rate exceeded"):
                    for downgrade in (False, True):
                        consumer, created = _finalized_edit(
                            adapter, _sdk_response(status, api_code, detail), downgrade=downgrade,
                        )
                        assert not created and not consumer._flood_strikes, (status, api_code, detail)
                        assert consumer._delivery_uncertain and consumer._final_content_delivered
        for status in (200, 400, 401):
            # A generic HTTP 4xx does not make a retryable business code definitive.
            response = _sdk_response(status, code, msg)
            for head in ([], [post]):
                for stream in (False, True):
                    call = _message_api(adapter, "create", *head, ReadTimeout("read timed out"), response,
                                        _accepted("om_duplicate"))
                    if stream:
                        consumer = _stream_consumer(adapter)
                        asyncio.run(consumer._send_fallback_final(_POST))
                        assert consumer._delivery_uncertain and consumer._final_content_delivered
                    else:
                        result = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
                        assert not result.success and not result.retryable, (status, code)
                        assert adapter._is_timeout_error(result.error)
                    requests = _requests(call)
                    assert [r.msg_type for r in requests] == (["post", "text", "text"] if head else ["post", "post"])
                    assert requests[-2].uuid == requests[-1].uuid and len({r.uuid for r in requests}) == 1 + len(head)
    # An explicit denial, in contrast, must reach the caller as a refusal.
    denied = _sdk_response(200, 99991401, "access denied by network policy")
    call = _message_api(adapter, "create", post, ReadTimeout("read timed out"), denied, _accepted("om_replay"))
    refused = asyncio.run(adapter._send_with_retry("oc_chat", _POST))
    assert refused.failure_kind == "refusal" and not refused.retryable and refused.raw_response is denied
    assert [r.msg_type for r in _requests(call)] == ["post", "text", "text"]


def _finalized_edit(adapter, failure, *, downgrade, again=True):
    refused = [_response(99992402, "invalid")] if downgrade else []
    # An unacknowledged update is re-issued once, so the same failure is served twice.
    attempts = (failure, failure) if again else (failure,)
    update = _message_api(adapter, "update", *refused, *attempts, _accepted("om_existing"))
    create = Mock(return_value=_accepted("om_tail"))
    adapter._client.im.v1.message.create = create
    consumer = _stream_consumer(adapter)
    asyncio.run(consumer._finalize_edit_path(SimpleNamespace(update_visible=False)))
    first = ["post"] + ["text"] * len(refused)
    assert [r.msg_type for r in _requests(update)][:len(first)] == first
    if again:
        # The post rejection is definitive; only the unacknowledged update is re-issued.
        assert [r.msg_type for r in _requests(update)] == first + [first[-1]]
    return consumer, _requests(create)


@pytest.mark.parametrize("proxy", ["", _SECRET_PROXY])
@pytest.mark.parametrize("downgrade", [False, True])
@pytest.mark.parametrize("failure", [
    ReadTimeout("read timed out"), RuntimeError("write timeout"), RuntimeError("request stalled"),
    _sdk_response(408, 408, "request timeout"), _sdk_response(200, 503, "unavailable"),
    _sdk_response(502, 123456, "bad gateway"),
])
def test_unacknowledged_final_edit_is_not_resent_as_a_new_message(adapter, monkeypatch, proxy, downgrade, failure):
    # The update may have landed without an acknowledgement: the finalizer must settle the turn
    # and leave redelivery to the ledger instead of posting the same text again.
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    refused = [_response(99992402, "invalid")] if downgrade else []
    call = _message_api(adapter, "update", *refused, failure, failure, _accepted("om_existing"))
    result = asyncio.run(adapter.edit_message("oc_chat", "om_existing", _POST, finalize=True))

    assert not result.success and not result.retryable and result.message_id == "om_existing"
    assert result.raw_response == {
        "partial_overflow": True, "delivery_uncertain": True, "delivered_prefix": _POST,
        "last_message_id": "om_existing",
    }
    # The identical update is re-issued once; the retry's result decides.
    assert [r.msg_type for r in _requests(call)] == ["post"] + ["text"] * len(refused) + [(["post"] + ["text"] * len(refused))[-1]]
    assert len({(r.msg_type, r.content) for r in _requests(call)}) == 1 + len(refused)
    consumer, created = _finalized_edit(adapter, failure, downgrade=downgrade)
    assert [r.msg_type for r in created] == []
    assert consumer._delivery_uncertain and consumer._final_content_delivered


@pytest.mark.parametrize("downgrade", [False, True])
@pytest.mark.parametrize("retry", ["accepted", _sdk_response(403, 403, "forbidden"), ConnectTimeout("connect timed out")])
def test_an_unacknowledged_final_edit_is_reissued_once(adapter, monkeypatch, downgrade, retry):
    # A failed retry (even a definite one) says nothing about the first attempt.
    monkeypatch.setenv("HTTPS_PROXY", _SECRET_PROXY)
    refused = [_response(99992402, "invalid")] if downgrade else []
    answered = _accepted("om_existing") if retry == "accepted" else retry
    call = _message_api(adapter, "update", *refused, ReadTimeout("read timed out"), answered)
    result = asyncio.run(adapter.edit_message("oc_chat", "om_existing", _POST, finalize=True))
    requests = _requests(call)
    first = ["post"] + ["text"] * len(refused)
    assert [r.msg_type for r in requests] == first + [first[-1]]
    assert requests[-1].content == requests[-2].content
    if retry == "accepted":
        assert result.success and result.message_id == "om_existing"
    else:
        # Even a definite failure of the re-issued update says nothing about the first attempt.
        assert not result.success and result.raw_response["delivery_uncertain"] and result.raw_response["partial_overflow"]


@pytest.mark.parametrize("downgrade", [False, True])
@pytest.mark.parametrize("failure", [
    ReadTimeout("read timed out"), _sdk_response(408, 408, "request timeout"),
    _sdk_response(200, 503, "unavailable"), RuntimeError("request stalled"),
])
def test_unacknowledged_interim_edit_is_skipped_not_finalized(adapter, monkeypatch, downgrade, failure):
    # An interim edit carries the streaming cursor. It must not start a fallback continuation:
    # report the existing skipped contract so the next tick edits again with the newer text.
    monkeypatch.setenv("HTTPS_PROXY", _SECRET_PROXY)
    refused = [_response(99992402, "invalid")] if downgrade else []
    direct = _message_api(adapter, "update", *refused, failure, failure, _accepted("om_tail"))
    result = asyncio.run(adapter.edit_message("oc_chat", "om_existing", _POST, finalize=False))
    assert result.message_id == "om_existing" and not result.retryable
    assert result.raw_response["skipped"] and result.raw_response["delivery_uncertain"]
    first = ["post", "text", "text"] if downgrade else ["post", "post"]
    assert [r.msg_type for r in _requests(direct)] == first

    # Exercise the same update through the consumer, including the rejected post.
    call = _message_api(adapter, "update", *refused, failure, failure, _accepted("om_existing"))
    create = Mock(return_value=_accepted("om_tail"))
    adapter._client.im.v1.message.create = create
    consumer = _stream_consumer(adapter)
    requested = consumer._accumulated
    asyncio.run(consumer._send_or_edit(requested))
    assert [r.msg_type for r in _requests(call)] == first
    assert _requests(create) == []

    # An acknowledged final edit, not a new message, settles the preview.
    assert asyncio.run(consumer._send_or_edit(requested, finalize=True))
    assert [r.msg_type for r in _requests(call)] == first + ["post"]
    assert consumer._last_sent_text == requested
    assert _requests(create) == []


def test_edit_landing_before_a_lost_acknowledgement_leaves_one_copy(adapter, monkeypatch):
    # Stateful chat: the plain-text downgrade is applied, its acknowledgement is lost and the
    # re-issued update is not answered either. The answer must not be posted a second time.
    for proxy in ("", _SECRET_PROXY):
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        for applied, answered in ((True, False), (True, True), (False, False)):
            consumer = _stream_consumer(adapter)
            shown = [consumer._last_sent_text]
            updates = []

            def update(request):
                body = request.request_body
                updates.append(body.msg_type)
                if len(updates) == 1:
                    return _response(99992402, "field validation failed")
                if len(updates) == 2:
                    if applied:
                        shown[0] = json.loads(body.content)["text"]
                    raise ReadTimeout("read timed out")
                if not answered:
                    raise ConnectTimeout("connect timed out")
                shown[0] = json.loads(body.content)["text"]
                return _accepted("om_existing")

            def create(request):
                shown.append(json.loads(request.request_body.content)["zh_cn"]["content"][0][0]["text"])
                return _accepted("om_tail")

            _message_api(adapter, "update")
            adapter._client.im.v1.message.update = update
            adapter._client.im.v1.message.create = create
            asyncio.run(consumer._finalize_edit_path(SimpleNamespace(update_visible=False)))

            assert updates == ["post", "text", "text"], (proxy, applied, answered)
            # Whatever is on screen stays the only copy; an update that never landed is not re-posted.
            assert sum("Here is" in text for text in shown) == int(applied), (proxy, applied, answered)
            assert consumer._delivery_uncertain is (not answered)
            assert consumer._final_content_delivered


@pytest.mark.parametrize("downgrade", [False, True])
@pytest.mark.parametrize("failure", [
    ConnectTimeout("connect timed out"), _sdk_response(403, 403, "forbidden"),
    _sdk_response(200, 123456, "invalid field"), _sdk_response(200, 99991401, "access denied"),
])
def test_definite_edit_failure_still_sends_the_continuation(adapter, downgrade, failure):
    # A failure that rules out delivery is not re-issued and keeps the ordinary fresh continuation.
    refused = [_response(99992402, "invalid")] if downgrade else []
    call = _message_api(adapter, "update", *refused, failure, _accepted("om_tail"))
    result = _send(adapter, "update")
    assert not result.success
    assert not (isinstance(result.raw_response, dict) and result.raw_response.get("delivery_uncertain"))
    assert [r.msg_type for r in _requests(call)] == ["post"] + ["text"] * len(refused)
    consumer, created = _finalized_edit(adapter, failure, downgrade=downgrade, again=False)
    assert [r.msg_type for r in created] == ["post"] and not consumer._delivery_uncertain


@pytest.mark.parametrize("downgrade", [False, True])
@pytest.mark.parametrize("status", [200, 401])
def test_token_denial_only_leaves_an_earlier_edit_uncertain(adapter, downgrade, status):
    refused = [_response(99992402, "invalid")] if downgrade else []
    for code in (99991663, 99991664, 99991665, 99991666, 99991668):
        denied = _sdk_response(status, code, "invalid access token")
        _finalize_failed_edit(adapter, denied, downgrade=downgrade)
        call = _message_api(adapter, "update", *refused, ReadTimeout("read timed out"), denied)
        result = asyncio.run(adapter.edit_message("oc_chat", "om_existing", _POST, finalize=True))
        assert call.call_count == len(refused) + 2 and result.raw_response["delivery_uncertain"]
