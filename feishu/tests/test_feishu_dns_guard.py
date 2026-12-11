"""DNS-guard unit tests: bounded resolution, cache, IP override, host specificity, thread scoping.

These exercise ``dns_guard`` — the converged, pass-through DNS wrapper the adapter
installs for the Feishu SDK — without any real network access.  Each test pins one of
the four required behaviours:

    ① cache hit → no re-resolution
    ② resolution timeout → fail fast (no hang)
    ③ IP override redirects the target host
    ④ a non-target host is unaffected by an override
"""

import socket
import time

import pytest

from feishu_plugin import dns_guard


def _fake_resolve_one(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]


# --- ① DNS result cache: a hit returns the cached IPv4 and does not re-resolve ------


def test_dns_guard_cache_hit_skips_resolution():
    guard = dns_guard.FeishuDnsGuard()
    guard.set("open.feishu.cn", "10.0.0.7")

    # A cache hit returns the stored IPv4 without touching the resolver at all.
    assert guard.get("open.feishu.cn") == "10.0.0.7"
    # A miss returns None (caller falls back to a fresh resolution).
    assert guard.get("other.example.com") is None


def test_dns_guard_cache_expires_and_evicts(monkeypatch):
    guard = dns_guard.FeishuDnsGuard()
    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])

    guard.set("open.feishu.cn", "10.0.0.7")
    assert guard.get("open.feishu.cn") == "10.0.0.7"

    now[0] += dns_guard.DNS_CACHE_TTL + 1.0
    assert guard.get("open.feishu.cn") is None  # expired → evicted in place


# --- ② Bounded resolution: a stuck resolver raises gaierror instead of hanging -------


def test_getaddrinfo_bounded_times_out_without_hanging(monkeypatch):
    monkeypatch.setattr(dns_guard, "DNS_RESOLVE_TIMEOUT", 0.1)

    def _hang(_host, _port, *_args, **_kwargs):
        time.sleep(30)  # far longer than the 0.1s bound — simulates a wedged resolver

    monkeypatch.setattr(dns_guard, "_real_getaddrinfo", _hang)

    with pytest.raises(socket.gaierror) as excinfo:
        dns_guard.getaddrinfo_bounded("open.feishu.cn", 443, socket.AF_INET, 0, 0, 0)
    assert excinfo.value.errno == socket.EAI_AGAIN


# --- ③ IP override: the thread-local mapping redirects the target host ---------------


def test_ip_override_redirects_target_host(monkeypatch):
    monkeypatch.setattr(dns_guard, "_real_getaddrinfo", _fake_resolve_one)

    def _resolve():
        return dns_guard.getaddrinfo_with_override(
            "open.feishu.cn", 443, socket.AF_INET
        )

    result = dns_guard.run_with_dns_override(_resolve, "open.feishu.cn", "10.0.0.9")
    assert result[0][4][0] == "10.0.0.9"


# --- ④ Host specificity: a non-target host is untouched by an override ---------------


def test_non_target_host_unaffected_by_override(monkeypatch):
    monkeypatch.setattr(dns_guard, "_real_getaddrinfo", _fake_resolve_one)

    def _resolve_other():
        return dns_guard.getaddrinfo_with_override(
            "other.example.com", 443, socket.AF_INET
        )

    # Override is scoped to "open.feishu.cn" only; "other.example.com" resolves normally.
    result = dns_guard.run_with_dns_override(
        _resolve_other, "open.feishu.cn", "10.0.0.9"
    )
    assert result[0][4][0] == "other.example.com"


# --- Safety net: an active Feishu thread resolves AF_UNSPEC as IPv4-first -------------


def test_active_thread_forces_ipv4_first(monkeypatch):
    calls = []

    def _track_family(host, port, *args, **kwargs):
        family = args[0] if args else kwargs.get("family", 0)
        calls.append(family)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]

    monkeypatch.setattr(dns_guard, "_real_getaddrinfo", _track_family)
    dns_guard._override_tls.active = True
    try:
        dns_guard.getaddrinfo_with_override("open.feishu.cn", 443, 0, 0, 0, 0)
    finally:
        del dns_guard._override_tls.active

    # AF_UNSPEC (family=0) must be retried as AF_INET so the hang-prone AAAA query
    # is never issued.
    assert calls and calls[0] == socket.AF_INET


def test_inactive_thread_passes_through_to_real_resolver(monkeypatch):
    """A thread never marked active must reach the genuine resolver unchanged.

    This is the zero-side-effect guarantee: every other platform sharing the gateway
    process resolves exactly as it did before the wrapper was installed.
    """
    calls = []

    def _spy(host, port, *args, **kwargs):
        calls.append((host, port, args, kwargs))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]

    monkeypatch.setattr(dns_guard, "_real_getaddrinfo", _spy)
    dns_guard._override_tls.active = False  # another test may have marked this thread
    result = dns_guard.getaddrinfo_with_override(
        "other.example.com", 443, socket.AF_UNSPEC, socket.SOCK_STREAM
    )
    assert calls == [
        ("other.example.com", 443, (socket.AF_UNSPEC, socket.SOCK_STREAM), {})
    ]
    assert result[0][4][0] == "other.example.com"
