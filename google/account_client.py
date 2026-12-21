"""Google AI Ultra plan inference transport: the shared Interactions wire on the per-user-quota method
(``POST <host>/v1beta/interactions:createPerUserQuota``), authenticated with the user's Google bearer token.

That method takes only stateless requests (``store: false``; a stored interaction is a 400), so every turn
is one request: the output budget is capped at one request's, the request is never stored, and a stream
that ends before ``interaction.completed`` is an error rather than a finished turn. There is no
continuation, checkpoint or resume handling here; that belongs to the Gemini API key long-decode path.
Request building, thought signature replay, stream translation, and error policy come from the sibling
``interactions``, ``error_policy``, and ``native_adapter`` modules in this package.
"""

from __future__ import annotations

import contextlib
import hashlib
import random
import re
import time
from typing import Any, Callable, Iterator, Optional

import httpx

from agent.bounded_response import read_streaming_error_body
from agent.reasoning_effort import bare_gemini_model_id
from hermes_cli.version_info import hermes_user_agent

from . import interactions as wire
from .account import INFERENCE_BASE_URL, current_model_id
from .error_policy import (
    DEFAULT_COOLDOWN_TRACKER,
    DEFAULT_RPM_RETRY_AFTER_S,
    QuotaCooldownTracker,
    build_per_user_quota_error,
    classify_google_error,
    error_from_decision,
)
from .native_adapter import GeminiAPIError, GeminiNativeClient, _GeminiStream, _iter_sse_events, _LiveResponse

INTERACTIONS_METHOD = "interactions:createPerUserQuota"
# The method exists only on v1beta. Credential rows minted before the move store the old
# ``.../v1alpha`` base, so the version segment of any stored base is replaced, never trusted.
_API_VERSION = "v1beta"
_VERSION_SEGMENT = re.compile(r"/v\d+(?:(?:alpha|beta)\d*)?\Z", re.IGNORECASE)
# A 3600 s read timeout: a Gemini 4 turn can think for up to an hour.
DEFAULT_TIMEOUT = httpx.Timeout(connect=15.0, read=3600.0, write=30.0, pool=30.0)
# Never sent with a per-user-quota bearer (the first three), or set here and not overridable (the rest).
_DROPPED_DEFAULT_HEADERS = {"x-goog-api-key", "x-goog-user-project", "dpop", "authorization", "user-agent"}


def _default_jitter() -> float:
    return random.uniform(0.0, 2.0)


def interactions_url(base_url: Any) -> str:
    root = _VERSION_SEGMENT.sub("", str(base_url or INFERENCE_BASE_URL).strip().rstrip("/"))
    return f"{root}/{_API_VERSION}/{INTERACTIONS_METHOD}"


def single_request(request: dict[str, Any], cap: int) -> dict[str, Any]:
    """*request* as one stateless call: the final output budget capped at *cap*, one request's (the builder
    raises it for long decode and then sets ``store: true``), and ``store`` forced off."""
    generation = request["generation_config"]
    budget = min(int(generation["max_output_tokens"]), cap)
    return {**request, "store": False, "generation_config": {**generation, "max_output_tokens": budget}}


class GoogleAccountClient(GeminiNativeClient):
    """One stateless Interactions request per call, on ``interactions:createPerUserQuota``."""

    MISSING_KEY_ERROR = (
        "Google AI Ultra plan requires a signed-in Google Account. "
        "Run `hermes auth add google-ai-ultra` or switch to a Gemini API key."
    )

    def __init__(
        self,
        *,
        base_url: Any = None,
        timeout: Any = None,
        cooldown_tracker: Optional[QuotaCooldownTracker] = None,
        account_scope: Optional[str] = None,
        sleep: Optional[Callable[[float], None]] = None,
        jitter: Optional[Callable[[], float]] = None,
        **kwargs: Any,
    ) -> None:
        # No base means this endpoint, never the generic Gemini default (a different API surface).
        super().__init__(base_url=base_url or INFERENCE_BASE_URL, timeout=timeout, **kwargs)
        # Per request, not only on the httpx client: an injected keepalive client brings its own default.
        self._request_timeout = timeout or DEFAULT_TIMEOUT
        self._cooldowns = cooldown_tracker if cooldown_tracker is not None else DEFAULT_COOLDOWN_TRACKER
        self._explicit_account_scope = str(account_scope or "").strip() or None
        self._sleep = sleep if sleep is not None else time.sleep
        self._jitter = jitter if jitter is not None else _default_jitter
        # The account owning this client's bearer, read while the store still holds it: a later 401
        # refreshes that account only, never whichever one is still signed in.
        self._owner_sub: Optional[str] = None
        if str(getattr(self, "api_key", "") or "").startswith("ya29."):
            with contextlib.suppress(Exception):
                self._owner_sub = self._stored_owner_sub(self.api_key)

    @staticmethod
    def _stored_owner_sub(bearer: str) -> Optional[str]:
        """The stored account holding *bearer*. Access tokens live in the store file, so this reads it
        without the store lock or the keychain (client construction must not wait on a refresh)."""
        from .account_store import GoogleAccountStore

        store = GoogleAccountStore()
        for candidate in (store, store.inherited_root_store()):
            accounts = candidate._read_raw()["accounts"] if candidate is not None else {}
            for sub, entry in accounts.items():
                if isinstance(entry, dict) and entry.get("access_token") == bearer:
                    return sub
        return None

    def _account_scope(self) -> str:
        if self._explicit_account_scope:
            return self._explicit_account_scope
        token = str(getattr(self, "api_key", "") or "").strip()
        if not token:
            return ""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]

    def _check_pool_cooldown(self, model: str) -> None:
        active = self._cooldowns.active_decision(model, account_scope=self._account_scope())
        if active is not None:
            raise error_from_decision(active, from_cooldown=True)

    def _retry_delay_or_raise(
        self,
        response: Any,
        *,
        body_text: Optional[str],
        model: str,
        rpm_attempts: int,
        transient_attempts: int,
    ) -> tuple[float, int, int]:
        decision, err = build_per_user_quota_error(response, body_text=body_text, model=model)
        if decision.kind == "allowance_limit":
            self._cooldowns.record_allowance_limit(
                decision.model or model,
                decision.reset_after_s,
                account_scope=self._account_scope(),
            )
            raise err
        if decision.kind == "rate_limited" and rpm_attempts < decision.max_retries:
            base_wait = DEFAULT_RPM_RETRY_AFTER_S if decision.retry_after_s is None else decision.retry_after_s
            delay = max(0.0, float(base_wait) + max(0.0, float(self._jitter())))
            return delay, rpm_attempts + 1, transient_attempts
        if decision.kind == "transient" and transient_attempts < decision.max_retries:
            schedule = decision.backoff_schedule or (2.0, 4.0)
            delay = schedule[min(transient_attempts, len(schedule) - 1)]
            return delay, rpm_attempts, transient_attempts + 1
        raise err

    def _create_chat_completion(
        self, *, model: str = "gemini-4-hydrogen", messages: Optional[list[dict[str, Any]]] = None, stream: bool = False,
        tools: Any = None, tool_choice: Any = None, temperature: Optional[float] = None, max_tokens: Optional[int] = None,
        top_p: Optional[float] = None, stop: Any = None, response_format: Any = None,
        extra_body: Optional[dict[str, Any]] = None, timeout: Any = None, **_: Any,
    ) -> Any:
        # ``temperature``/``top_p`` are never sent: Gemini 4 / 3.5 reject them. A long-decode budget in
        # ``extra_body`` is ignored: this method cannot continue a turn past one request.
        extra = extra_body if isinstance(extra_body, dict) else {}
        # A retired id goes out as the default model (also mapped in build_extra_body and normalize_model_id).
        model = current_model_id(model) or bare_gemini_model_id(model)
        self._check_pool_cooldown(model)
        request = single_request(wire.build_interactions_request(
            model=model, messages=messages or [], tools=tools, tool_choice=tool_choice, max_tokens=max_tokens,
            stop=stop, thinking_config=extra.get("thinking_config") or extra.get("thinkingConfig"),
            response_format=response_format or extra.get("response_format"),
        ), wire.SINGLE_REQUEST_OUTPUT_CAP)
        # An explicit per-call timeout (the agent's configured / stale-matched budget, zero included) wins;
        # else 3600 s read.
        timeout = self._request_timeout if timeout is None else timeout
        url = interactions_url(self.base_url)
        if stream:
            return _GeminiStream(lambda live: self._stream(model, url, request, timeout, live))
        # The unary call: the method takes both modes, so the flag is always named.
        result = wire.translate_interaction([self._generate_for_model(model, url, {**request, "stream": False}, timeout)], model)
        self._cooldowns.clear(model, account_scope=self._account_scope())
        return result

    def _generate_for_model(self, model: str, url: str, request: dict[str, Any], timeout: Any) -> dict[str, Any]:
        rpm_attempts = 0
        transient_attempts = 0
        auth_retried = False
        while True:
            headers = self._headers()
            used_token = self.api_key
            response = self._http.post(url, json=request, headers=headers, timeout=timeout)
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise GeminiAPIError(
                        f"Invalid JSON from Gemini API: {exc}",
                        code="gemini_invalid_json",
                        status_code=response.status_code,
                        response=response,
                    ) from exc
            if response.status_code == 401 and not auth_retried:
                auth_retried = True
                if self._refresh_bearer(used_token=used_token) != used_token:
                    continue
            delay, rpm_attempts, transient_attempts = self._retry_delay_or_raise(
                response,
                body_text=None,
                model=model,
                rpm_attempts=rpm_attempts,
                transient_attempts=transient_attempts,
            )
            self._sleep(delay)

    def _stream(self, model: str, url: str, request: dict[str, Any], timeout: Any,
                live: Optional[_LiveResponse] = None) -> Iterator[Any]:
        live = live or _LiveResponse()
        rpm_attempts = 0
        transient_attempts = 0
        auth_retried = False
        while True:
            headers = {**self._headers(), "Accept": "text/event-stream"}
            used_token = self.api_key
            state = wire.StreamState()
            retry_delay: Optional[float] = None
            retry_auth = False
            try:
                with self._http.stream("POST", url, json={**request, "stream": True}, headers=headers, timeout=timeout) as response:
                    live.current = response  # the stale-stream monitor shuts this socket down
                    try:
                        if response.status_code == 401 and not auth_retried:
                            auth_retried = True
                            if self._refresh_bearer(used_token=used_token) != used_token:
                                retry_auth = True
                        if not retry_auth:
                            if response.status_code != 200:
                                body_text = read_streaming_error_body(response)
                                retry_delay, rpm_attempts, transient_attempts = self._retry_delay_or_raise(
                                    response,
                                    body_text=body_text,
                                    model=model,
                                    rpm_attempts=rpm_attempts,
                                    transient_attempts=transient_attempts,
                                )
                            else:
                                for event in wire.iter_events(_iter_sse_events(response)):
                                    chunks = wire.translate_stream_event(event, model, state)
                                    if state.hop_done:
                                        self._cooldowns.clear(model, account_scope=self._account_scope())
                                    yield from chunks
                    finally:
                        live.current = None
            except GeminiAPIError as exc:
                if exc.details and exc.details.get("kind"):
                    raise
                decision = classify_google_error(
                    exc.status_code,
                    {"error": {"code": exc.details.get("status") or exc.code, "message": exc.details.get("message") or str(exc)}},
                    exc.retry_after,
                    model=model,
                )
                if decision.kind == "allowance_limit":
                    self._cooldowns.record_allowance_limit(
                        decision.model or model,
                        decision.reset_after_s,
                        account_scope=self._account_scope(),
                    )
                    raise error_from_decision(decision) from exc
                raise
            except httpx.HTTPError as exc:  # nothing is stored to resume from: the turn is retried from the start
                raise GeminiAPIError(f"Gemini streaming request failed: {exc}", code="gemini_stream_error") from exc
            if retry_auth:
                continue
            if retry_delay is not None:
                self._sleep(retry_delay)
                continue
            if not state.hop_done:  # closed cleanly mid-turn: the partial turn must not stand
                raise GeminiAPIError(
                    f"Gemini stream ended before interaction.completed (status {state.status or 'unknown'})",
                    code="gemini_stream_error",
                )
            if state.status == "requires_continuation":  # never continued here: the output was cut short
                yield wire.finish_ceiling(model, state)
            return

    def _refresh_bearer(self, *, used_token: str = "") -> str:
        # Adopt an already-refreshed access token from the store first so we do not burn a
        # single-use Google refresh token when disk already holds a newer grant; force-refresh
        # only if the store still holds the rejected bearer.
        token = str(getattr(self, "api_key", "") or "")
        baseline = used_token or token
        if not baseline.startswith("ya29."):
            return token
        try:
            from .account_auth import ensure_fresh_access_token
            from .account_store import GoogleAccountStore

            store, _ = GoogleAccountStore().resolve_effective_store()
            sub = self._stored_owner_sub(baseline) or self._owner_sub
            if sub is None or store.get_account(sub) is None:
                return token  # the bearer's account is unknown or signed out: never resend on another account
            for force in (False, True):
                fresh = ensure_fresh_access_token(store=store, sub=sub, force=force).get("access_token")
                if fresh and fresh != baseline:
                    self.api_key = fresh
                    return fresh
        except Exception:  # a failed refresh surfaces the original 401
            pass
        return token

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _headers(self) -> dict[str, str]:
        # Bearer, content type and User-Agent only: no API key, user-project or DPoP header, nor Google's client tag.
        extra = {k: v for k, v in self._default_headers.items() if k.lower() not in _DROPPED_DEFAULT_HEADERS}
        return {**extra, "Content-Type": "application/json", "Accept": "application/json", **self._auth_headers(),
                "User-Agent": hermes_user_agent("hermes-agent")}

    def _http_error(self, response: Any, body_text: Any = None, *, model: Optional[str] = None) -> GeminiAPIError:
        return wire.http_error(
            response,
            body_text=body_text,
            api_key=self.api_key,
            base_url=self.base_url,
            key_guidance=False,
            per_user_quota=True,
            model=model,
        )
