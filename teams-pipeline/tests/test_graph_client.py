"""Tests for plugins/teams_pipeline/graph_client.py."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from teams_pipeline_plugin.graph_auth import GraphCredentials, MicrosoftGraphTokenProvider
from teams_pipeline_plugin.graph_client import (
    MicrosoftGraphAPIError,
    MicrosoftGraphClient,
    MicrosoftGraphClientError,
)


def _make_provider() -> MicrosoftGraphTokenProvider:
    provider = MicrosoftGraphTokenProvider(GraphCredentials("tenant", "client", "secret"))
    provider._cached_token = type(  # type: ignore[attr-defined]
        "Token",
        (),
        {
            "access_token": "cached-token",
            "is_expired": lambda self, skew_seconds=0: False,
            "expires_in_seconds": 3600,
        },
    )()
    return provider


@pytest.mark.anyio
class TestMicrosoftGraphClient:
    async def test_attaches_bearer_token_header(self):
        captured_auth: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_auth.append(request.headers["Authorization"])
            return httpx.Response(200, json={"ok": True})

        client = MicrosoftGraphClient(
            _make_provider(),
            transport=httpx.MockTransport(handler),
        )
        payload = await client.get_json("/me")
        assert payload == {"ok": True}
        assert captured_auth == ["Bearer cached-token"]

    async def test_retries_on_rate_limit_and_uses_retry_after(self):
        calls: list[int] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(
                    429,
                    json={"error": {"code": "TooManyRequests", "message": "slow down"}},
                    headers={"Retry-After": "3"},
                )
            return httpx.Response(200, json={"ok": True})

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        client = MicrosoftGraphClient(
            _make_provider(),
            transport=httpx.MockTransport(handler),
            sleep=fake_sleep,
            max_retries=2,
        )

        payload = await client.get_json("/me")

        assert payload == {"ok": True}
        assert len(calls) == 2
        assert sleeps == [3.0]

    async def test_download_accepts_stream_content_by_default(self, tmp_path: Path):
        captured_accept: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_accept.append(request.headers["Accept"])
            return httpx.Response(
                200,
                content=b"recording-bytes",
                headers={"content-type": "video/mp4"},
            )

        client = MicrosoftGraphClient(
            _make_provider(),
            transport=httpx.MockTransport(handler),
        )
        destination = tmp_path / "recording.mp4"

        result = await client.download_to_file(
            "/recordings/recording-1/content", destination
        )

        assert captured_accept == ["*/*"]
        assert destination.read_bytes() == b"recording-bytes"
        assert result["content_type"] == "video/mp4"

    async def test_invalid_json_response_raises_client_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"not-json",
                headers={"content-type": "application/json"},
            )

        client = MicrosoftGraphClient(
            _make_provider(),
            transport=httpx.MockTransport(handler),
        )

        with pytest.raises(MicrosoftGraphClientError):
            await client.get_json("/me")

    async def test_external_download_url_omits_authorization_and_skips_401_token_refresh(self, tmp_path: Path):
        provider = _make_provider()
        token_calls: list[bool] = []

        async def fail_if_called(*, force_refresh: bool = False) -> str:
            token_calls.append(force_refresh)
            return "cached-token"

        provider.get_access_token = fail_if_called  # type: ignore[method-assign]
        seen: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization")))
            if "unauthorized" in str(request.url):
                return httpx.Response(401, content=b"expired preauth")
            return httpx.Response(200, content=b"external-bytes", headers={"content-type": "video/mp4"})

        client = MicrosoftGraphClient(provider, transport=httpx.MockTransport(handler), max_retries=2)
        target = tmp_path / "ext.mp4"
        result = await client.download_to_file(
            "https://tenant.sharepoint.com/sites/eng/recording.mp4?tempauth=abc", target
        )
        assert target.read_bytes() == b"external-bytes"
        assert result["size_bytes"] == len(b"external-bytes")
        assert token_calls == []
        assert seen == [("https://tenant.sharepoint.com/sites/eng/recording.mp4?tempauth=abc", None)]

        # 401 from an off-origin URL must not clear the Graph token cache or retry 401.
        seen.clear()
        bad_target = tmp_path / "unauth.mp4"
        with pytest.raises(MicrosoftGraphAPIError) as exc_info:
            await client.download_to_file("https://blob.core.windows.net/unauthorized.mp4", bad_target)
        assert exc_info.value.status_code == 401
        assert len(seen) == 1
        assert provider._cached_token is not None
        assert not bad_target.exists()

    async def test_authorization_requires_exact_graph_scheme_host_and_port(self):
        seen: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization")))
            return httpx.Response(200, json={"ok": True})

        client = MicrosoftGraphClient(_make_provider(), transport=httpx.MockTransport(handler))
        urls = [
            "https://graph.microsoft.com:443/v1.0/me",
            "http://graph.microsoft.com/v1.0/me",
            "https://graph.microsoft.com:8443/v1.0/me",
            "https://graph.microsoft.com.evil.example/v1.0/me",
        ]
        for target_url in urls:
            await client.get_json(target_url)

        assert [auth for _, auth in seen] == ["Bearer cached-token", None, None, None]

    async def test_download_follows_302_redirect_and_strips_authorization_off_origin(self, tmp_path: Path):
        seen: list[tuple[str, str | None]] = []
        storage_url = "https://storage.blob.core.windows.net/recordings/rec-1.mp4?sig=secret"

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization")))
            if request.url.host == "graph.microsoft.com":
                return httpx.Response(302, content=b"<html>redirect</html>", headers={"Location": storage_url})
            return httpx.Response(200, content=b"real-mp4-bytes", headers={"content-type": "video/mp4"})

        client = MicrosoftGraphClient(_make_provider(), transport=httpx.MockTransport(handler))
        destination = tmp_path / "recording.mp4"
        result = await client.download_to_file("/recordings/rec-1/content", destination)

        assert destination.read_bytes() == b"real-mp4-bytes"
        assert result["content_type"] == "video/mp4"
        assert seen == [
            ("https://graph.microsoft.com/v1.0/recordings/rec-1/content", "Bearer cached-token"),
            (storage_url, None),
        ]

    async def test_download_redirect_keeps_auth_on_same_origin_and_never_reattaches_after_off_origin(
        self, tmp_path: Path
    ):
        seen: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization")))
            if request.url.path == "/v1.0/recordings/r1/content":
                return httpx.Response(302, headers={"Location": "/v1.0/recordings/r1/stream"})
            if request.url.path == "/v1.0/recordings/r1/stream":
                return httpx.Response(307, headers={"Location": "https://cdn.example/hop"})
            if request.url.host == "cdn.example":
                return httpx.Response(302, headers={"Location": "https://graph.microsoft.com/v1.0/final"})
            return httpx.Response(200, content=b"final-bytes")

        client = MicrosoftGraphClient(_make_provider(), transport=httpx.MockTransport(handler))
        destination = tmp_path / "chained.mp4"
        await client.download_to_file("/recordings/r1/content", destination)

        assert destination.read_bytes() == b"final-bytes"
        assert seen == [
            ("https://graph.microsoft.com/v1.0/recordings/r1/content", "Bearer cached-token"),
            ("https://graph.microsoft.com/v1.0/recordings/r1/stream", "Bearer cached-token"),
            ("https://cdn.example/hop", None),
            ("https://graph.microsoft.com/v1.0/final", None),
        ]

    async def test_download_fails_closed_on_bad_redirects_and_non_2xx_without_writing_file(self, tmp_path: Path):
        # 1. 302 with missing Location header.
        def missing_location(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, content=b"<html>no location</html>")

        client = MicrosoftGraphClient(_make_provider(), transport=httpx.MockTransport(missing_location))
        target = tmp_path / "missing-loc.mp4"
        with pytest.raises(MicrosoftGraphAPIError) as exc_info:
            await client.download_to_file("/recordings/r1/content", target)
        assert exc_info.value.status_code == 302
        assert not target.exists()

        # 2. Non-redirect 3xx (304 Not Modified).
        client_304 = MicrosoftGraphClient(
            _make_provider(), transport=httpx.MockTransport(lambda req: httpx.Response(304))
        )
        target_304 = tmp_path / "not-modified.mp4"
        with pytest.raises(MicrosoftGraphAPIError) as exc_info:
            await client_304.download_to_file("/recordings/r1/content", target_304)
        assert exc_info.value.status_code == 304
        assert not target_304.exists()

        # 3. Excessive redirect hops (> 5).
        hops = 0

        def infinite_redirect(request: httpx.Request) -> httpx.Response:
            nonlocal hops
            hops += 1
            return httpx.Response(302, headers={"Location": f"https://cdn.example/hop-{hops}"})

        client_loop = MicrosoftGraphClient(_make_provider(), transport=httpx.MockTransport(infinite_redirect))
        target_loop = tmp_path / "loop.mp4"
        with pytest.raises(MicrosoftGraphClientError, match="exceeded 5 redirects"):
            await client_loop.download_to_file("/recordings/r1/content", target_loop)
        assert hops == 6
        assert not target_loop.exists()

        # 4. HTTPS -> HTTP downgrade redirect is refused.
        client_http = MicrosoftGraphClient(
            _make_provider(),
            transport=httpx.MockTransport(
                lambda req: httpx.Response(302, headers={"Location": "http://insecure.example/rec.mp4"})
            ),
        )
        target_http = tmp_path / "downgrade.mp4"
        with pytest.raises(MicrosoftGraphClientError, match="disallowed redirect"):
            await client_http.download_to_file("/recordings/r1/content", target_http)
        assert not target_http.exists()

    async def test_http_base_url_allows_http_redirect_and_strips_auth_across_ports(self, tmp_path: Path):
        seen: list[tuple[str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get("Authorization")))
            if request.url.port == 8080:
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:9090/blob"})
            return httpx.Response(200, content=b"local-bytes")

        client = MicrosoftGraphClient(
            _make_provider(),
            base_url="http://127.0.0.1:8080/v1.0",
            transport=httpx.MockTransport(handler),
        )
        target = tmp_path / "local.mp4"
        await client.download_to_file("/recordings/r1/content", target)

        assert target.read_bytes() == b"local-bytes"
        assert seen == [
            ("http://127.0.0.1:8080/v1.0/recordings/r1/content", "Bearer cached-token"),
            ("http://127.0.0.1:9090/blob", None),
        ]
