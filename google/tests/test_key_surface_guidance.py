"""Host-identity tests for ``wrong_gemini_surface_guidance`` (retarget of 4gent PR #22).

The pre-patch implementation matched ``"generativelanguage.googleapis.com"`` as a raw
substring of the configured base URL, so a lookalike host
(``generativelanguage.googleapis.com.evil.example``) or a path segment on an unrelated
host produced Studio/Express key-swap guidance for a key that never touched Google.
Host identity must come from the parsed hostname, never from a substring of the URL.
"""

from __future__ import annotations

import pytest

from conftest import load_plugin_module


def _adapter():
    return load_plugin_module("native_adapter")


def _permission_denied() -> str:
    return "PERMISSION_DENIED"


# Concatenated so the file never contains a contiguous real-format key.
AQ_KEY = "AQ." + "Ab8" * 10
STUDIO = "https://generativelanguage.googleapis.com/v1beta"
EXPRESS = "https://aiplatform.googleapis.com/v1beta1/publishers/google"


class TestStudioHostIdentity:
    """The Studio branch must compare parsed hostnames, not URL substrings."""

    @pytest.mark.parametrize("base_url", [
        "https://generativelanguage.googleapis.com.evil.example/v1beta",
        "https://evil.example/generativelanguage.googleapis.com/v1beta",
        "https://generativelanguage.googleapis.com@evil.example/v1beta",
    ])
    def test_lookalike_hosts_get_no_guidance(self, base_url):
        assert _adapter().wrong_gemini_surface_guidance(base_url, AQ_KEY, _permission_denied()) == ""

    @pytest.mark.parametrize("base_url", [
        STUDIO,
        "https://USER:pass@GENERATIVELANGUAGE.GOOGLEAPIS.COM.:443/v1beta",
        "generativelanguage.googleapis.com/v1beta",
    ])
    def test_real_studio_host_gets_express_guidance(self, base_url):
        out = _adapter().wrong_gemini_surface_guidance(base_url, AQ_KEY, _permission_denied())
        assert out, "expected express-key-on-studio guidance for the real Studio host"

    def test_non_aq_key_on_studio_gets_no_guidance(self):
        assert _adapter().wrong_gemini_surface_guidance(STUDIO, "AIza" + "x" * 10, _permission_denied()) == ""

    def test_non_permission_denied_gets_no_guidance(self):
        assert _adapter().wrong_gemini_surface_guidance(STUDIO, AQ_KEY, "INVALID_ARGUMENT") == ""

    @pytest.mark.parametrize("base_url", [None, "", "   ", "https://[::1/v1beta"])
    def test_missing_or_unparsable_base_url_gets_no_guidance(self, base_url):
        """No host, or a host ``urlparse`` rejects, is never the Gemini surface."""
        assert _adapter().wrong_gemini_surface_guidance(base_url, AQ_KEY, _permission_denied()) == ""


class TestExpressHostIdentity:
    @pytest.mark.parametrize("base_url", [
        "https://aiplatform.googleapis.com.evil.example/v1beta1",
        "https://evil.example/aiplatform.googleapis.com/v1beta1",
    ])
    def test_lookalike_express_hosts_get_no_guidance(self, base_url):
        assert _adapter().wrong_gemini_surface_guidance(base_url, AQ_KEY, _permission_denied()) == ""

    def test_real_express_host_gets_studio_guidance(self):
        out = _adapter().wrong_gemini_surface_guidance(EXPRESS, AQ_KEY, _permission_denied())
        assert out, "expected studio-key-on-express guidance for the real express host"

    def test_openapi_endpoints_base_gets_no_guidance(self):
        """The OAuth Vertex ``/endpoints/openapi`` base is not the express surface."""
        base = "https://aiplatform.googleapis.com/v1/projects/p/locations/global/endpoints/openapi"
        assert _adapter().wrong_gemini_surface_guidance(base, "AIza" + "x" * 10, _permission_denied()) == ""

    def test_regional_vertex_host_keeps_studio_guidance(self):
        """Core routes ``{region}-aiplatform`` project URLs natively, so a 403 there keeps the hint."""
        base = "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/publishers/google"
        out = _adapter().wrong_gemini_surface_guidance(base, "AIza" + "x" * 10, _permission_denied())
        assert out, "expected studio-key-on-express guidance for a regional Vertex host"
