"""Tests for the langfuse plugin (formerly bundled with Hermes as observability/langfuse)."""
from __future__ import annotations

import importlib
import json
import logging
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# Plugin discovery: langfuse is opt-in (not loaded unless explicitly enabled).
# This guards against someone accidentally re-introducing a per-hook
# load_config() gate or making the plugin auto-load.
# ---------------------------------------------------------------------------

class TestDiscovery:
    def test_installed_plugin_is_discovered_as_standalone_opt_in(self, tmp_path, monkeypatch):
        """An installed copy is found under the profile's plugins/ dir but NOT loaded by default."""
        import shutil

        from hermes_cli import plugins as plugins_mod

        # Isolated HERMES_HOME so we don't read the developer's config.yaml.
        home = tmp_path / ".hermes"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        root = Path(__file__).resolve().parents[1]
        shutil.copytree(root, home / "plugins" / "langfuse", ignore=shutil.ignore_patterns("tests", "__pycache__"))

        manager = plugins_mod.PluginManager()
        manager.discover_and_load()

        loaded = manager._plugins.get("langfuse")
        assert loaded is not None, "plugin not discovered"
        # Opt-in default: no config.yaml means nothing enabled.
        assert loaded.enabled is False
        assert "not enabled" in (loaded.error or "").lower()


class TestRegister:
    class _Ctx:
        def __init__(self):
            self.hooks = []

        def register_hook(self, name, fn):
            self.hooks.append(name)

    def test_registers_every_hook_on_a_core_without_the_bundled_copy(self, monkeypatch):
        plugin = importlib.import_module("langfuse_plugin")
        monkeypatch.setattr(plugin, "_core_ships_langfuse", lambda: False)
        ctx = self._Ctx()
        plugin.register(ctx)
        assert set(ctx.hooks) == {
            "pre_api_request", "post_api_request", "api_request_error", "pre_llm_call", "post_llm_call",
            "pre_tool_call", "post_tool_call", "on_session_finalize", "on_session_end",
            "subagent_start", "subagent_stop",
        }

    def test_stays_inert_on_a_core_that_still_bundles_langfuse(self, monkeypatch, tmp_path):
        """The bundled copy also answers to ``langfuse`` in plugins.enabled: both registering would
        send every trace twice."""
        import plugins as core_plugins

        plugin = importlib.import_module("langfuse_plugin")
        bundled = tmp_path / "core_plugins"
        (bundled / "observability" / "langfuse").mkdir(parents=True)
        (bundled / "observability" / "langfuse" / "plugin.yaml").write_text("name: langfuse\n")
        monkeypatch.setattr(core_plugins, "__path__", [str(bundled)])
        ctx = self._Ctx()
        plugin.register(ctx)
        assert ctx.hooks == []


# ---------------------------------------------------------------------------
# Runtime gate: _get_langfuse() returns None and caches _INIT_FAILED when
# credentials are missing. Guards against regressing toward the rejected
# per-hook load_config() design.
# ---------------------------------------------------------------------------

class TestRuntimeGate:
    def _fresh_plugin(self):
        """Import the plugin module fresh (clears any cached client)."""
        mod_name = "langfuse_plugin"
        sys.modules.pop(mod_name, None)
        return importlib.import_module(mod_name)

    def test_get_langfuse_returns_none_without_credentials(self, monkeypatch):
        for k in (
            "HERMES_LANGFUSE_PUBLIC_KEY", "HERMES_LANGFUSE_SECRET_KEY",
            "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
        ):
            monkeypatch.delenv(k, raising=False)

        langfuse_plugin = self._fresh_plugin()
        assert langfuse_plugin._get_langfuse() is None

    def test_missing_sdk_logs_one_warning(self, monkeypatch, caplog):
        langfuse_plugin = self._fresh_plugin()
        monkeypatch.setattr(langfuse_plugin, "Langfuse", None)
        langfuse_plugin._LANGFUSE_CLIENT = None

        with caplog.at_level(logging.WARNING, logger=langfuse_plugin.__name__):
            assert langfuse_plugin._get_langfuse() is None
            assert langfuse_plugin._get_langfuse() is None

        messages = [record.getMessage() for record in caplog.records]
        assert len(messages) == 1


# ---------------------------------------------------------------------------
# Hooks are inert when the client is unavailable.
# ---------------------------------------------------------------------------

class TestHooksInert:
    def test_hooks_noop_without_client(self, monkeypatch):
        """All 6 hooks must return without raising when _get_langfuse() is None."""
        for k in (
            "HERMES_LANGFUSE_PUBLIC_KEY", "HERMES_LANGFUSE_SECRET_KEY",
            "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
        ):
            monkeypatch.delenv(k, raising=False)

        sys.modules.pop("langfuse_plugin", None)
        import importlib
        mod = importlib.import_module("langfuse_plugin")

        # Each hook should just return; no exceptions.
        mod.on_pre_llm_call(task_id="t", session_id="s", messages=[{"role": "user", "content": "hi"}])
        mod.on_pre_llm_request(task_id="t", session_id="s", api_call_count=1, request_messages=[])
        mod.on_post_llm_call(task_id="t", session_id="s", api_call_count=1)
        mod.on_pre_tool_call(tool_name="read_file", args={}, task_id="t", session_id="s")
        mod.on_post_tool_call(tool_name="read_file", args={}, result="ok", task_id="t", session_id="s")


class TestPayloadSanitization:
    def test_safe_value_redacts_base64_data_uri_instead_of_truncating(self):
        sys.modules.pop("langfuse_plugin", None)
        import importlib
        mod = importlib.import_module("langfuse_plugin")

        payload = "data:image/png;base64," + ("a" * 20000)
        result = mod._safe_value(payload)

        assert result == {
            "type": "data_uri",
            "media_type": "image/png",
            "omitted": True,
            "length": len(payload),
        }

    def test_serialize_messages_redacts_data_uri_parts(self):
        sys.modules.pop("langfuse_plugin", None)
        import importlib
        mod = importlib.import_module("langfuse_plugin")

        payload = "data:image/jpeg;base64," + ("b" * 20000)
        serialized = mod._serialize_messages([
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": payload}}]}
        ])

        assert serialized[0]["content"][0]["image_url"]["url"] == {
            "type": "data_uri",
            "media_type": "image/jpeg",
            "omitted": True,
            "length": len(payload),
        }


# ---------------------------------------------------------------------------
# End-to-end collision regression: two turns of ONE gateway session must not
# share trace state.  The helper-level tests above prove _trace_key returns
# distinct keys; this drives the real pre/post hooks to prove the keys are
# actually threaded through so the second turn gets its own root trace.
#
# Gateway reality this reproduces:
#   * task_id == session_id for every turn        (gateway/run.py)
#   * turn_id is unique per turn                   (turn_context.py)
#   * api_call_count resets to 1 each turn         (conversation_loop.py)
#
# Before the turn/request scoping, _trace_key collapsed to the constant
# session_id.  That worked only because _finish_trace pops the key on a clean
# turn end.  When turn 1 does NOT finalize (interrupted, tool-only final step,
# or empty final content), its state lingered under session_id and turn 2
# silently merged into turn 1's trace instead of opening its own.
# ---------------------------------------------------------------------------


class TestTurnTraceIsolation:
    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    @staticmethod
    def _fake_client(started):
        """A minimal Langfuse stand-in that records each root trace opened.

        ``_start_root_trace`` calls ``create_trace_id`` then opens a root via
        ``start_as_current_observation(...)`` (a context manager whose
        ``__enter__`` returns the root span).  We record one entry per root
        actually opened so the test can count distinct traces.
        """

        class _Span:
            def update(self, **kw):
                pass

            def end(self, **kw):
                pass

            def set_trace_io(self, **kw):
                pass

            def start_observation(self, **kw):
                return _Span()

        class _RootCM:
            def __enter__(self):
                return _Span()

            def __exit__(self, *exc):
                return False

        class _Client:
            def create_trace_id(self, seed=None):
                return f"trace::{seed}"

            def start_as_current_observation(self, **kw):
                started.append(kw.get("trace_context", {}).get("trace_id"))
                return _RootCM()

            def start_observation(self, **kw):  # the detached root the plugin opens
                return self.start_as_current_observation(**kw).__enter__()

            def flush(self):
                pass

        return _Client()

    def _run_turn(self, mod, *, session, turn_n, finalize):
        """Drive one turn through the request-scoped hooks the gateway fires."""
        task_id = session  # gateway sets task_id == session_id
        turn_id = f"{session}:{task_id}:turn{turn_n}"
        api_call_count = 1  # resets every turn
        api_request_id = f"{turn_id}:api:{api_call_count}"

        mod.on_pre_llm_request(
            task_id=task_id,
            session_id=session,
            model="m",
            provider="p",
            api_mode="chat",
            api_call_count=api_call_count,
            request_messages=[{"role": "user", "content": "hi"}],
            turn_id=turn_id,
            api_request_id=api_request_id,
        )
        # finalize=False => leave a tool call on the final response so
        # _finish_trace is skipped and the turn's state lingers.
        mod.on_post_llm_call(
            task_id=task_id,
            session_id=session,
            model="m",
            provider="p",
            api_mode="chat",
            api_call_count=api_call_count,
            assistant_content_chars=5 if finalize else 0,
            assistant_tool_call_count=0 if finalize else 1,
            usage={"input_tokens": 10, "output_tokens": 5},
            turn_id=turn_id,
            api_request_id=api_request_id,
        )

    def test_unfinalized_turn_does_not_capture_next_turn(self, monkeypatch):
        """A turn that never finalizes must not absorb the following turn."""
        mod = self._fresh_plugin()
        started: list = []
        monkeypatch.setattr(mod, "_get_langfuse", lambda: self._fake_client(started))
        monkeypatch.setattr(mod, "_end_observation", lambda *a, **k: None)
        mod._TRACE_STATE.clear()

        # Turn 1 ends without finalizing (its final step still has a tool call).
        self._run_turn(mod, session="sess-iso", turn_n=1, finalize=False)
        # Turn 2 is a normal, fully finalizing turn in the SAME session.
        self._run_turn(mod, session="sess-iso", turn_n=2, finalize=True)

        # Each turn opened its OWN root trace.  On the pre-fix code the second
        # turn reused turn 1's lingering state and only one trace was opened.
        assert len(started) == 2
        # The Langfuse trace identity itself must be turn-scoped too.  A distinct
        # in-process state key with a stable session/task-derived remote trace ID
        # still merges every room reply into one Cloud trace.
        assert len(set(started)) == 2

        # Turn 2 finalized and was popped by _finish_trace; only turn 1's
        # (non-finalizing) state lingers.  Assert the surviving key is turn 1's
        # and that turn 2 never merged into it — `all(...)` over an empty set
        # would pass vacuously, so pin the exact surviving key instead.
        keys = list(mod._TRACE_STATE.keys())
        assert len(keys) == 1
        assert "turn1" in keys[0]
        assert "turn2" not in keys[0]

    def test_pre_and_post_hooks_share_one_key_within_a_turn(self, monkeypatch):
        """turn_id is preferred over api_request_id so the turn-scoped
        post_llm_call (which carries no api_request_id) still resolves to the
        same key as the request-scoped pre/post_api_request hooks.  If the
        ordering were reversed, finalization would silently break."""
        mod = self._fresh_plugin()
        turn_id = "S:T:turnX"
        api_request_id = f"{turn_id}:api:1"

        k_pre_api = mod._trace_key("T", "S", turn_id=turn_id, api_request_id=api_request_id)
        k_post_api = mod._trace_key("T", "S", turn_id=turn_id, api_request_id=api_request_id)
        k_post_turn = mod._trace_key("T", "S", turn_id=turn_id, api_request_id="")

        assert k_pre_api == k_post_api == k_post_turn

    def test_non_finalizing_turns_do_not_grow_state_unboundedly(self, monkeypatch):
        """Per-turn keys mean a turn that never finalizes leaves a lingering
        entry.  Without a cap that grows once per non-finalizing turn forever;
        the LRU eviction must bound _TRACE_STATE at _MAX_TRACE_STATE.
        """
        mod = self._fresh_plugin()
        started: list = []
        monkeypatch.setattr(mod, "_get_langfuse", lambda: self._fake_client(started))
        monkeypatch.setattr(mod, "_end_observation", lambda *a, **k: None)
        monkeypatch.setattr(mod, "_MAX_TRACE_STATE", 8)
        mod._TRACE_STATE.clear()

        # Far more non-finalizing turns than the cap.
        for n in range(50):
            self._run_turn(mod, session="sess-leak", turn_n=n, finalize=False)

        assert len(mod._TRACE_STATE) <= 8
        # The survivors are the most-recently-updated turns (LRU eviction).
        surviving = sorted(int(k.rsplit("turn", 1)[1]) for k in mod._TRACE_STATE)
        assert surviving == list(range(42, 50))

    def test_a_turn_finished_on_another_thread_detaches_nothing(self, monkeypatch):
        """Hermes fires a turn's pre and post hooks on different worker threads (hermes-agent#95057).

        The root used to be opened with ``start_as_current_observation(...).__enter__()``, which
        pushes an OTEL contextvars token, and exited later from ``_finish_trace`` on another thread,
        where OTEL cannot pop it: every turn logged "Failed to detach context". The fake mirrors
        that rule: a current-span context exited on a different thread than it was entered on is
        recorded as a cross-context detach. The root must end with none.
        """
        import threading

        mod = self._fresh_plugin()
        monkeypatch.setattr(mod, "_end_observation", lambda *a, **k: None)
        mod._TRACE_STATE.clear()
        cross_context: list = []
        ended: list = []

        class _S:
            def update(self, **kw): pass
            def update_trace(self, **kw): pass
            def end(self, **kw): ended.append(threading.current_thread())
            def start_observation(self, **kw): return _S()

        class _CurrentSpanCM:
            # Thread objects, not get_ident(): a joined thread's ident is reused by the next one.
            def __enter__(self):
                self._entered_on = threading.current_thread()
                return _S()

            def __exit__(self, *exc):
                if threading.current_thread() is not self._entered_on:
                    cross_context.append("Failed to detach context")
                return False

        class _Client:
            def create_trace_id(self, seed=None): return f"trace::{seed}"
            def start_as_current_observation(self, **kw): return _CurrentSpanCM()
            def start_observation(self, **kw): return _S()
            def flush(self): pass

        monkeypatch.setattr(mod, "_get_langfuse", lambda: _Client())
        session, turn_id = "sess-threads", "sess-threads:sess-threads:turn1"
        common = dict(task_id=session, session_id=session, model="m", provider="p", api_mode="chat",
                      api_call_count=1, turn_id=turn_id, api_request_id=f"{turn_id}:api:1")
        opener = threading.Thread(target=lambda: mod.on_pre_llm_request(
            request_messages=[{"role": "user", "content": "hi"}], **common))
        opener.start(); opener.join()
        finisher = threading.Thread(target=lambda: mod.on_post_llm_call(
            assistant_content_chars=5, assistant_tool_call_count=0,
            usage={"input_tokens": 10, "output_tokens": 5}, **common))
        finisher.start(); finisher.join()

        assert ended, "the root span was never ended"
        assert cross_context == []


# ---------------------------------------------------------------------------
# Placeholder-credential guard (#23823).
#
# Regression coverage for the silent-failure bug: when an operator leaves
# HERMES_LANGFUSE_PUBLIC_KEY / SECRET_KEY at a template value like
# "placeholder", "test-key", or "your-langfuse-key", the SDK accepts the
# credentials at construction time (it does no server-side validation
# eagerly) but drops every trace at flush time, with no signal in the
# Hermes logs.  The fix in `_get_langfuse()` validates the documented
# `pk-lf-` / `sk-lf-` prefix Langfuse always issues, surfaces a one-shot
# warning naming the offending env var(s), and short-circuits via the
# same `_INIT_FAILED` path used for missing credentials so subsequent
# hook invocations don't re-log.
# ---------------------------------------------------------------------------


class _FakeLangfuse:
    """Stand-in for the real :class:`langfuse.Langfuse` so tests don't
    need the optional ``langfuse`` SDK installed.  The plugin's runtime
    gate refuses to proceed past ``if Langfuse is None`` when the SDK
    is missing, which would short-circuit before the placeholder check
    can fire.  Patching ``plugin.Langfuse`` with this class lets the
    placeholder validator exercise its full code path."""

    instances: list[_FakeLangfuse] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeLangfuse.instances.append(self)


class TestPlaceholderKeyDetection:
    LOGGER_NAME = "langfuse_plugin"

    def _fresh_plugin(self, monkeypatch=None):
        mod_name = "langfuse_plugin"
        sys.modules.pop(mod_name, None)
        mod = importlib.import_module(mod_name)
        if monkeypatch is not None:
            # Pretend the SDK is installed so `_get_langfuse()` actually
            # reaches the placeholder check.  Real SDK calls are never
            # made because the placeholder/missing-credentials paths
            # return before constructing a client.
            _FakeLangfuse.instances.clear()
            monkeypatch.setattr(mod, "Langfuse", _FakeLangfuse, raising=False)
        return mod

    @staticmethod
    def _clear_env(monkeypatch):
        for k in (
            "HERMES_LANGFUSE_PUBLIC_KEY", "HERMES_LANGFUSE_SECRET_KEY",
            "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
            "HERMES_LANGFUSE_BASE_URL", "LANGFUSE_BASE_URL",
        ):
            monkeypatch.delenv(k, raising=False)

    # -- helper unit tests (no SDK stub needed: these don't go through
    #    _get_langfuse, they exercise the pure-Python helpers directly) ------


    def test_validate_langfuse_key_accepts_documented_prefix(self, monkeypatch):
        self._clear_env(monkeypatch)
        plugin = self._fresh_plugin()
        assert plugin._validate_langfuse_key(
            "HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-real-public-xyz"
        ) is None
        assert plugin._validate_langfuse_key(
            "HERMES_LANGFUSE_SECRET_KEY", "sk-lf-real-secret-xyz"
        ) is None

    @pytest.mark.parametrize(("env_name", "value"), [
        ("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-..."), ("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-***"),
        ("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-"), ("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-PLACEHOLDER"),
        ("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-your-secret-key"), ("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-xxxxxxxx"),
    ])
    def test_validate_langfuse_key_rejects_right_prefix_templates(self, monkeypatch, env_name, value):
        """The docs' own ``pk-lf-...`` passes a prefix-only check and then drops every
        trace at flush time (hermes-agent#51399)."""
        self._clear_env(monkeypatch)
        msg = self._fresh_plugin()._validate_langfuse_key(env_name, value)
        assert msg is not None and env_name in msg and "template" in msg

    def test_validate_langfuse_key_accepts_uuid_shaped_keys(self, monkeypatch):
        """Issued remainders are hex + dashes; no template fragment can match them."""
        self._clear_env(monkeypatch)
        plugin = self._fresh_plugin()
        assert plugin._validate_langfuse_key("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-1234abcd-12ab-4cd9-9f00-aabbccddeeff") is None
        assert plugin._validate_langfuse_key("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-9f8e7d6c-5b4a-4321-8765-0123456789ab") is None


    def test_project_id_public_key_is_accepted_only_as_public_key(self, monkeypatch):
        """Langfuse Cloud onboarding labels the project id (a cuid) as LANGFUSE_PUBLIC_KEY, and
        the server authenticates it (hermes-official-plugins#846); a secret is never one."""
        self._clear_env(monkeypatch)
        plugin = self._fresh_plugin()
        project_id = "cm" + "0a1b2c3d4e5f6g7h8i9j0k1l"[:23]
        assert plugin._validate_langfuse_key("HERMES_LANGFUSE_PUBLIC_KEY", project_id) is None
        assert plugin._validate_langfuse_key("HERMES_LANGFUSE_SECRET_KEY", project_id) is not None
        assert plugin._validate_langfuse_key("HERMES_LANGFUSE_PUBLIC_KEY", "your-project-id") is not None

    def test_cloud_builds_client_for_project_id_public_key(self, monkeypatch):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_BASE_URL", "https://jp.cloud.langfuse.com")
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "cm" + "0a1b2c3d4e5f6g7h8i9j0k1l"[:23])
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-9f8e7d6c-5b4a-4321-8765-0123456789ab")
        assert self._fresh_plugin(monkeypatch)._get_langfuse() is not None


    # -- end-to-end _get_langfuse() behaviour --------------------------------
    # These tests pass `monkeypatch` to _fresh_plugin() so the helper can
    # stub out `Langfuse` (the optional SDK).  Without that, every call
    # short-circuits at `if Langfuse is None` before reaching the
    # placeholder validator — masking the very behaviour we're testing.

    def test_placeholder_public_key_warns_and_skips(self, monkeypatch, caplog):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "placeholder")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-real-secret-xyz")
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            assert plugin._get_langfuse() is None
        text = caplog.text
        assert "HERMES_LANGFUSE_PUBLIC_KEY" in text
        assert "'placeholder'" in text
        assert "pk-lf-" in text
        # The valid secret value must NOT appear (the var NAME does, in
        # the "or unset ..." hint, but the value preview shouldn't).
        assert "'sk-lf-" not in text
        # Never constructed the SDK client — short-circuited before that.
        assert _FakeLangfuse.instances == []

    def test_placeholder_secret_key_warns_and_skips(self, monkeypatch, caplog):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-real-public-xyz")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "test-key")
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            assert plugin._get_langfuse() is None
        text = caplog.text
        assert "HERMES_LANGFUSE_SECRET_KEY" in text
        assert "'test-key'" in text
        assert "sk-lf-" in text
        # The valid public value must NOT appear.
        assert "'pk-lf-" not in text
        assert _FakeLangfuse.instances == []

    def test_both_placeholders_one_warning_with_both_keys(self, monkeypatch, caplog):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "placeholder")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "placeholder")
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            assert plugin._get_langfuse() is None
        warnings = [r for r in caplog.records if r.levelname == "WARNING"
                    and r.name == self.LOGGER_NAME]
        assert len(warnings) == 1, (
            f"Expected a single combined warning; got {len(warnings)}:\n"
            + "\n".join(r.getMessage() for r in warnings)
        )
        text = warnings[0].getMessage()
        assert "HERMES_LANGFUSE_PUBLIC_KEY" in text
        assert "HERMES_LANGFUSE_SECRET_KEY" in text

    def test_repeated_calls_do_not_re_warn(self, monkeypatch, caplog):
        """The cached ``_INIT_FAILED`` sentinel must short-circuit
        subsequent calls so each hook invocation isn't a fresh log
        line — otherwise a busy gateway will spam the operator's
        terminal."""
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "placeholder")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "placeholder")
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            for _ in range(15):
                assert plugin._get_langfuse() is None
        warnings = [r for r in caplog.records if r.levelname == "WARNING"
                    and r.name == self.LOGGER_NAME]
        assert len(warnings) == 1, (
            f"Warning fired {len(warnings)} times across 15 calls; "
            "expected 1 (cached via _INIT_FAILED)"
        )

    @pytest.mark.parametrize(("public", "secret"), [
        ("custom-public-key", "custom-secret-key"), ("ollama", "sk-..."),
        ("sk-lf-1234abcd-12ab", "pk-lf-9f8e7d6c-5b4a"),  # swapped
    ])
    def test_custom_endpoint_builds_but_warns_on_wrong_prefix(self, monkeypatch, caplog, public, secret):
        """A custom Langfuse-compatible endpoint may issue keys without the Cloud prefix and
        authenticates them itself (hermes-agent#72484), so the client is built. Self-hosted
        Langfuse issues pk-lf-/sk-lf- keys too, so a wrong prefix (the `ollama` / `sk-...` /
        swapped keys of hermes-agent#51399) still warns once instead of dying silently at flush."""
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_BASE_URL", "https://langfuse.mycorp.example")
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", public)
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", secret)
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            for _ in range(3):
                assert plugin._get_langfuse() is not None
        warnings = [r.getMessage() for r in caplog.records if r.name == self.LOGGER_NAME]
        assert len(warnings) == 1 and "expected 'pk-lf-' prefix" in warnings[0], warnings
        assert "NOT be emitted" not in warnings[0]
        assert _FakeLangfuse.instances[0].kwargs["public_key"] == public

    def test_custom_endpoint_still_refuses_template_keys(self, monkeypatch, caplog):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_BASE_URL", "https://langfuse.mycorp.example")
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-...")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-1234abcd-12ab")
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            assert plugin._get_langfuse() is None
        warnings = [r.getMessage() for r in caplog.records if r.name == self.LOGGER_NAME]
        assert len(warnings) == 1 and "template" in warnings[0] and "NOT be emitted" in warnings[0]
        assert _FakeLangfuse.instances == []

    @pytest.mark.parametrize(("base_url", "guarded"), [
        ("https://cloud.langfuse.com", True), ("https://us.cloud.langfuse.com.", True),
        ("https://evil-langfuse.com", False), ("https://langfuse.com.evil.example", False),
    ])
    def test_prefix_guard_scoped_to_langfuse_cloud_hosts(self, monkeypatch, base_url, guarded):
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_BASE_URL", base_url)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "custom-public-key")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "custom-secret-key")
        assert (self._fresh_plugin(monkeypatch)._get_langfuse() is None) is guarded

    def test_missing_secret_key_warns_once_and_skips(self, monkeypatch, caplog):
        """Placeholder public key + unset secret used to fail with zero log output
        (hermes-agent#98631): the empty branch runs before the placeholder guard."""
        self._clear_env(monkeypatch)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "your-public-key-here")
        plugin = self._fresh_plugin(monkeypatch)
        with caplog.at_level(logging.WARNING, logger=self.LOGGER_NAME):
            for _ in range(3):
                assert plugin._get_langfuse() is None
        warnings = [r.getMessage() for r in caplog.records if r.name == self.LOGGER_NAME]
        assert len(warnings) == 1
        assert "missing credentials (HERMES_LANGFUSE_SECRET_KEY)" in warnings[0]
        assert "traces will NOT be emitted" in warnings[0]
        assert _FakeLangfuse.instances == []

    @pytest.mark.parametrize(("service_name", "resource_attrs", "expected"), [
        (None, "", "hermes-agent"), (None, "service.name=my-agent", None), ("my-agent", "", "my-agent"),
    ])
    def test_client_build_defaults_otel_service_name(self, monkeypatch, service_name, resource_attrs, expected):
        """Without it the SDK's OTel resource exports service.name=unknown_service
        (hermes-agent#58322); an operator-set service.name must not be overridden. The SDK's
        TracerProvider reads the env once, in Langfuse(); the default must not outlive that call,
        or every terminal-tool command and MCP server inherits OTEL_SERVICE_NAME=hermes-agent."""
        import os
        self._clear_env(monkeypatch)
        monkeypatch.setenv("OTEL_SERVICE_NAME", "restore-me")  # so teardown undoes any leak
        monkeypatch.delenv("OTEL_SERVICE_NAME")
        if service_name:
            monkeypatch.setenv("OTEL_SERVICE_NAME", service_name)
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", resource_attrs)
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-real-public-xyz")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-real-secret-xyz")
        plugin = self._fresh_plugin(monkeypatch)
        seen = []
        monkeypatch.setattr(plugin, "Langfuse", lambda **kw: seen.append(os.environ.get("OTEL_SERVICE_NAME")) or _FakeLangfuse(**kw))
        assert plugin._get_langfuse() is not None
        assert seen == [expected]  # what the SDK's resource captured
        assert os.environ.get("OTEL_SERVICE_NAME") == service_name  # process env left as it was


class TestRequestMessageCoercion:
    def test_prefers_request_messages_then_messages_then_history_then_user_message(self):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        assert mod._coerce_request_messages(
            request_messages=[{"role": "system", "content": "s"}],
            messages=[{"role": "user", "content": "m"}],
            conversation_history=[{"role": "user", "content": "h"}],
            user_message="u",
        ) == [{"role": "system", "content": "s"}]
        assert mod._coerce_request_messages(
            messages=[{"role": "user", "content": "m"}],
            conversation_history=[{"role": "user", "content": "h"}],
            user_message="u",
        ) == [{"role": "user", "content": "m"}]
        assert mod._coerce_request_messages(
            conversation_history=[{"role": "user", "content": "h"}],
            user_message="u",
        ) == [{"role": "user", "content": "h"}]
        assert mod._coerce_request_messages(user_message="u") == [{"role": "user", "content": "u"}]


class TestAssistantMessageSerialization:
    @pytest.mark.parametrize("kind", ["text", "tools", "legacy", "summary"])
    def test_generation_output_is_an_assistant_message(self, monkeypatch, kind):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        monkeypatch.setattr(mod, "_finish_trace", lambda *a, **kw: None)
        captured = {}
        generation = SimpleNamespace(update=lambda **kw: captured.update(kw), end=lambda: None)
        state = mod.TraceState(trace_id="trace-1", root_span=None)
        state.generations[mod._request_key(1)] = generation
        monkeypatch.setitem(mod._TRACE_STATE, mod._trace_key("task-1", "session-1"), state)
        calls = [SimpleNamespace(id=f"call-{i}", type="function", function=SimpleNamespace(name=name, arguments="{}"))
                 for i, name in enumerate(("terminal", "tool_call"))]
        kwargs = {
            "text": {"assistant_message": SimpleNamespace(role="assistant", content="answer", reasoning="thought")},
            # Normalized Responses objects need not carry a role, including tool-only completions.
            "tools": {"assistant_message": SimpleNamespace(content="", tool_calls=calls)},
            "legacy": {"assistant_response": "answer"},
            "summary": {"assistant_content_chars": 6, "assistant_tool_call_count": 1},
        }[kind]

        mod.on_post_llm_call(task_id="task-1", session_id="session-1", api_call_count=1, **kwargs)

        output = captured["output"]
        assert output["role"] == "assistant"
        assert output["content"] == {"text": "answer", "tools": "", "legacy": "answer", "summary": "[6 chars]"}[kind]
        assert output["reasoning"] == ("thought" if kind == "text" else None)
        if kind == "tools":
            assert [(tc["id"], tc["function"]) for tc in output["tool_calls"]] == [
                (f"call-{i}", {"name": name, "arguments": "{}"}) for i, name in enumerate(("terminal", "tool_call"))]
            assert all(saved is exported for saved, exported in zip(state.turn_tool_calls, output["tool_calls"], strict=True))
        else:
            assert output["tool_calls"] == ([{"id": "tc_0"}] if kind == "summary" else [])

    def test_serialize_assistant_message_prefers_reasoning(self):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        message = SimpleNamespace(
            content="answer",
            reasoning="primary reasoning",
            reasoning_content="fallback reasoning",
            reasoning_details=[{"type": "summary", "text": "structured reasoning"}],
        )

        assert mod._serialize_assistant_message(message)["reasoning"] == "primary reasoning"

    def test_serialize_assistant_message_uses_reasoning_content_when_reasoning_absent(self):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        message = SimpleNamespace(
            content="answer",
            reasoning=None,
            reasoning_content="provider scratchpad",
            reasoning_details=[{"type": "summary", "text": "structured reasoning"}],
        )

        assert mod._serialize_assistant_message(message)["reasoning"] == "provider scratchpad"

    def test_serialize_assistant_message_uses_structured_reasoning_details(self):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        reasoning_details = [
            {"type": "summary", "text": "checked tools"},
            {"type": "encrypted_content", "encrypted_content": b"opaque"},
        ]
        message = SimpleNamespace(
            content="answer",
            reasoning=None,
            reasoning_content=None,
            reasoning_details=reasoning_details,
        )

        assert mod._serialize_assistant_message(message)["reasoning"] == [
            {"type": "summary", "text": "checked tools"},
            {"type": "encrypted_content", "encrypted_content": {"type": "bytes", "len": 6}},
        ]

    def test_serialize_assistant_message_without_reasoning_fields_sets_none(self):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        message = SimpleNamespace(content="answer")

        assert mod._serialize_assistant_message(message)["reasoning"] is None


class TestToolCallOutputBackfill:
    def test_post_tool_call_backfills_matching_turn_tool_call_output(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        observation = object()
        state = mod.TraceState(trace_id="trace-1", root_span=None)
        state.tools["call-1"] = observation
        state.turn_tool_calls.append({
            "id": "call-1",
            "type": "function",
            "name": "web_extract",
            "arguments": '{"urls": ["https://example.com"]}',
            "function": {
                "name": "web_extract",
                "arguments": '{"urls": ["https://example.com"]}',
            },
        })

        task_key = mod._trace_key("task-1", "session-1")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

        ended = {}

        def fake_end_observation(obs, *, output=None, metadata=None, usage_details=None, cost_details=None, **_):
            ended["observation"] = obs
            ended["output"] = output
            ended["metadata"] = metadata

        monkeypatch.setattr(mod, "_end_observation", fake_end_observation)

        mod.on_post_tool_call(
            tool_name="web_extract",
            args={"urls": ["https://example.com"]},
            result='{"results": [{"url": "https://example.com", "content": "Example Domain"}]}',
            task_id="task-1",
            session_id="session-1",
            tool_call_id="call-1",
        )

        assert ended["observation"] is observation
        assert state.turn_tool_calls[0]["output"] == ended["output"]
        assert state.turn_tool_calls[0]["function"]["output"] == ended["output"]
        assert state.turn_tool_calls[0]["output"] == {
            "results": [{"url": "https://example.com", "content": "Example Domain"}]
        }

    def test_serialize_messages_keeps_tool_name_and_call_id(self):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        messages = [{
            "role": "tool",
            "name": "web_extract",
            "tool_call_id": "call-1",
            "content": '{"ok": true}',
        }]

        assert mod._serialize_messages(messages) == [{
            "role": "tool",
            "name": "web_extract",
            "tool_call_id": "call-1",
            "content": {"ok": True},
        }]


class TestToolObservationKeying:
    """Tests for pre/post tool_call observation matching when tool_call_id is absent."""

    def _make_mod(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def test_empty_tool_call_id_single_tool_sets_output(self, monkeypatch):
        mod = self._make_mod()
        obs = object()
        state = mod.TraceState(trace_id="t", root_span=None)
        state.pending_tools_by_name.setdefault("my_tool", []).append(obs)

        task_key = mod._trace_key("task-1", "sess-1")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

        ended = {}

        def fake_end(o, *, output=None, metadata=None, **kw):
            ended["obs"] = o
            ended["output"] = output

        monkeypatch.setattr(mod, "_end_observation", fake_end)

        mod.on_post_tool_call(
            tool_name="my_tool",
            args={},
            result='{"ok": true}',
            task_id="task-1",
            session_id="sess-1",
            tool_call_id="",
        )

        assert ended["obs"] is obs
        assert ended["output"] == {"ok": True}
        assert state.pending_tools_by_name.get("my_tool") is None

    @pytest.mark.parametrize("status,level", [("error", "ERROR"), ("blocked", "WARNING"), ("ok", None)])
    def test_tool_status_sets_observation_level(self, monkeypatch, status, level):
        """#81731: core's post_tool_call status must surface as the Langfuse level,
        else a failed tool call is indistinguishable from a successful one."""
        mod = self._make_mod()
        state = mod.TraceState(trace_id="t", root_span=None)
        state.tools["call_1"] = object()
        monkeypatch.setitem(mod._TRACE_STATE, mod._trace_key("task-1", "sess-1"), state)
        ended = {}
        monkeypatch.setattr(mod, "_end_observation", lambda o, **kw: ended.update(kw))

        mod.on_post_tool_call(tool_name="read_file", args={}, result='{"error": "File not found"}',
                              task_id="task-1", session_id="sess-1", tool_call_id="call_1",
                              status=status, error_type="tool_error" if status == "error" else None)

        assert ended.get("level") == level
        assert bool(ended.get("status_message")) is bool(level)


    def test_threaded_post_calls_preserve_fifo_under_lock(self, monkeypatch):
        """The actual concurrency contract: when 8 threads race to drain
        the pending queue, no observation is consumed twice and none is
        lost.  Validates ``_STATE_LOCK`` discipline, not Python list
        semantics."""
        import threading

        mod = self._make_mod()
        n = 8
        observations = [object() for _ in range(n)]
        state = mod.TraceState(trace_id="t", root_span=None)
        state.pending_tools_by_name["web_extract"] = list(observations)

        task_key = mod._trace_key("task-thr", "sess-thr")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

        recorded: list = []
        lock = threading.Lock()

        def fake_end(o, *, output=None, metadata=None, **kw):
            with lock:
                recorded.append(o)

        monkeypatch.setattr(mod, "_end_observation", fake_end)

        barrier = threading.Barrier(n)

        def worker():
            barrier.wait()
            mod.on_post_tool_call(
                tool_name="web_extract", args={}, result='{"ok": true}',
                task_id="task-thr", session_id="sess-thr", tool_call_id="",
            )

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Every observation was consumed exactly once; queue is empty.
        assert len(recorded) == n
        assert set(map(id, recorded)) == set(map(id, observations))
        assert state.pending_tools_by_name.get("web_extract") is None

    def test_explicit_tool_call_id_uses_tools_dict(self, monkeypatch):
        """When tool_call_id is present, pending_tools_by_name is not touched."""
        mod = self._make_mod()
        obs = object()
        state = mod.TraceState(trace_id="t", root_span=None)
        state.tools["call-99"] = obs

        task_key = mod._trace_key("task-1", "sess-1")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

        ended = {}

        def fake_end(o, *, output=None, metadata=None, **kw):
            ended["obs"] = o
            ended["output"] = output

        monkeypatch.setattr(mod, "_end_observation", fake_end)

        mod.on_post_tool_call(
            tool_name="my_tool", args={}, result='{"status": "done"}',
            task_id="task-1", session_id="sess-1", tool_call_id="call-99",
        )

        assert ended["obs"] is obs
        assert ended["output"] == {"status": "done"}
        assert not state.tools


class TestUsageFromSanitizedResponse:
    """Regression: ``post_api_request`` delivers ``response`` as a sanitized
    dict (no ``.usage`` attribute) plus a separate ``usage`` summary dict. The
    post-call handler must read the ``usage`` dict instead of treating the dict
    response as a usage-bearing object and dropping all token/cost data."""

    def _setup(self, mod, monkeypatch):
        # Active client so on_post_llm_call does not early-return.
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        observation = object()
        state = mod.TraceState(trace_id="trace-1", root_span=None)
        state.generations[mod._request_key(1)] = observation
        monkeypatch.setitem(mod._TRACE_STATE, mod._trace_key("task-1", "session-1"), state)
        captured = {}

        def fake_end_observation(obs, *, output=None, metadata=None, usage_details=None, cost_details=None, **_):
            captured["usage_details"] = usage_details

        monkeypatch.setattr(mod, "_end_observation", fake_end_observation)
        return captured

    def test_sanitized_dict_response_uses_usage_dict(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        captured = self._setup(mod, monkeypatch)

        # A plain dict has no ``.usage`` attribute — mirrors post_api_request.
        mod.on_post_llm_call(
            task_id="task-1",
            session_id="session-1",
            api_call_count=1,
            model="gemini-3-flash-preview",
            response={"model": "gemini-3-flash-preview", "usage": {"input_tokens": 100, "output_tokens": 20}},
            usage={"input_tokens": 100, "output_tokens": 20},
            assistant_content_chars=42,
        )

        # Before the fix the dict response shadowed the usage dict and tokens
        # were lost (usage_details == {}).
        assert captured["usage_details"] == {"input": 100, "output": 20}

    def test_real_response_object_with_usage_still_used(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        captured = self._setup(mod, monkeypatch)

        # A response object that genuinely carries usage must still take the
        # response-object path (post_llm_call / legacy behavior).
        seen = {}

        def fake_usage_and_cost(resp, **_):
            seen["resp"] = resp
            return {"input": 7, "output": 3}, {}

        monkeypatch.setattr(mod, "_usage_and_cost", fake_usage_and_cost)

        class _Resp:
            usage = {"prompt_tokens": 7, "completion_tokens": 3}

        resp = _Resp()
        mod.on_post_llm_call(
            task_id="task-1",
            session_id="session-1",
            api_call_count=1,
            model="gemini-3-flash-preview",
            response=resp,
            usage={"input_tokens": 999, "output_tokens": 999},
            assistant_content_chars=42,
        )

        assert seen["resp"] is resp
        assert captured["usage_details"] == {"input": 7, "output": 3}


# ---------------------------------------------------------------------------
# Model attribution: wire truth over stale agent attribute
# ---------------------------------------------------------------------------

class TestModelAttribution:
    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _client_capturing_generations(self, gens):
        class _Gen:
            def update(self, **kw): pass
            def end(self, **kw): pass

        class _Span:
            def update(self, **kw): pass
            def end(self, **kw): pass
            def set_trace_io(self, **kw): pass
            def start_observation(self, **kw):
                gens.append(kw)
                return _Gen()

        class _RootCM:
            def __enter__(self): return _Span()
            def __exit__(self, *exc): return False

        class _Client:
            def create_trace_id(self, seed=None): return "t"
            def start_as_current_observation(self, **kw): return _RootCM()
            def start_observation(self, **kw): return _RootCM().__enter__()
            def flush(self): pass

        return _Client()

    def test_pre_api_request_prefers_request_body_model(self, monkeypatch):
        """Agent attribute says old model; request body says the switched one."""
        mod = self._fresh_plugin()
        gens: list = []
        monkeypatch.setattr(mod, "_get_langfuse", lambda: self._client_capturing_generations(gens))
        mod._TRACE_STATE.clear()

        mod.on_pre_llm_request(
            task_id="t", session_id="s", turn_id="s:t:turn1",
            api_call_count=1,
            model="old-model-attr",
            provider="openrouter",
            request_messages=[{"role": "user", "content": "hi"}],
            request={"body": {"model": "switched/new-model"}},
        )
        assert gens, "no generation started"
        assert gens[0]["model"] == "switched/new-model"

    def test_pre_api_request_falls_back_to_attr_without_body_model(self, monkeypatch):
        mod = self._fresh_plugin()
        gens: list = []
        monkeypatch.setattr(mod, "_get_langfuse", lambda: self._client_capturing_generations(gens))
        mod._TRACE_STATE.clear()

        mod.on_pre_llm_request(
            task_id="t", session_id="s", turn_id="s:t:turn2",
            api_call_count=1,
            model="attr-model",
            request_messages=[{"role": "user", "content": "hi"}],
            request={"body": {}},
        )
        assert gens[0]["model"] == "attr-model"

    def _post_with(self, mod, monkeypatch, *, start_model=None, usage_and_cost=None, **kw):
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        monkeypatch.setattr(mod, "_usage_and_cost",
                            usage_and_cost or (lambda *a, **k: ({"input": 1, "output": 1}, {})))
        mod._TRACE_STATE.clear()

        class _Gen:
            def __init__(self): self.updates = []
            def update(self, **u): self.updates.append(u)
            def end(self, **u): pass

        class _Root:
            def update(self, **u): pass
            def end(self, **u): pass
            def set_trace_io(self, **u): pass

        turn_id = "s:t:turn4"
        key = mod._trace_key("t", "s", turn_id=turn_id)
        state = mod.TraceState(trace_id="x", root_span=_Root())
        gen = state.generations["1"] = _Gen()
        if start_model:
            state.generation_models["1"] = start_model
        mod._TRACE_STATE[key] = state

        class _Resp:
            usage = {"prompt_tokens": 1, "completion_tokens": 1}

        mod.on_post_llm_call(task_id="t", session_id="s", turn_id=turn_id, api_call_count=1,
                             response=_Resp(), assistant_content_chars=2, **kw)
        return gen.updates

    def test_post_api_request_uses_response_model_for_cost(self, monkeypatch):
        """Cost estimation must key off the model that actually served."""
        mod = self._fresh_plugin()
        seen = {}
        def fake_usage_and_cost(response, *, provider, api_mode, model, base_url):
            seen["model"] = model
            return {"input": 1, "output": 1}, {}
        self._post_with(mod, monkeypatch, usage_and_cost=fake_usage_and_cost,
                        model="stale-attr-model", response_model="actual/served-model")
        assert seen["model"] == "actual/served-model"

    def test_post_api_request_records_served_model_on_generation(self, monkeypatch):
        """The generation starts with the requested model; the served one must replace it."""
        mod = self._fresh_plugin()
        (u,) = self._post_with(mod, monkeypatch, model="requested/alias",
                               response_model="actual/served-model")
        assert u["model"] == "actual/served-model"
        assert u["metadata"]["requested_model"] == "requested/alias"

    def test_post_api_request_without_response_model_keeps_requested(self, monkeypatch):
        mod = self._fresh_plugin()
        (u,) = self._post_with(mod, monkeypatch, model="requested/alias", response_model=None)
        assert "model" not in u
        assert "requested_model" not in u["metadata"]

    def test_post_api_request_same_model_adds_no_requested_meta(self, monkeypatch):
        mod = self._fresh_plugin()
        (u,) = self._post_with(mod, monkeypatch, model="m", response_model="m")
        assert u["model"] == "m"
        assert "requested_model" not in u["metadata"]

    def test_served_as_dispatched_is_not_flagged_when_hook_model_differs(self, monkeypatch):
        """Body model and response agree; only agent.model (the hook model) differs."""
        mod = self._fresh_plugin()
        (u,) = self._post_with(mod, monkeypatch, start_model="fallback/model",
                               model="agent/model", response_model="fallback/model")
        assert u["model"] == "fallback/model"
        assert "requested_model" not in u["metadata"]

    def test_reroute_is_reported_against_the_dispatched_model(self, monkeypatch):
        mod = self._fresh_plugin()
        (u,) = self._post_with(mod, monkeypatch, start_model="fallback/model",
                               model="agent/model", response_model="served/other")
        assert u["model"] == "served/other"
        assert u["metadata"]["requested_model"] == "fallback/model"

    def test_pre_then_post_uses_the_request_body_model_end_to_end(self, monkeypatch):
        """Through both hooks: pre records the body model, post compares against it."""
        mod = self._fresh_plugin()
        updates: list = []

        class _Gen:
            def update(self, **u): updates.append(u)
            def end(self, **u): pass

        class _Span:
            def update(self, **kw): pass
            def end(self, **kw): pass
            def set_trace_io(self, **kw): pass
            def start_observation(self, **kw): return _Gen()

        class _RootCM:
            def __enter__(self): return _Span()
            def __exit__(self, *exc): return False

        class _Client:
            def create_trace_id(self, seed=None): return "t"
            def start_as_current_observation(self, **kw): return _RootCM()
            def start_observation(self, **kw): return _RootCM().__enter__()
            def flush(self): pass

        client = _Client()
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        monkeypatch.setattr(mod, "_usage_and_cost", lambda *a, **k: ({"input": 1, "output": 1}, {}))
        mod._TRACE_STATE.clear()
        turn_id = "s:t:turn5"
        mod.on_pre_llm_request(task_id="t", session_id="s", turn_id=turn_id, api_call_count=1,
                               model="agent/model", request_messages=[{"role": "user", "content": "hi"}],
                               request={"body": {"model": "fallback/model"}})

        class _Resp:
            usage = {"prompt_tokens": 1, "completion_tokens": 1}

        mod.on_post_llm_call(task_id="t", session_id="s", turn_id=turn_id, api_call_count=1,
                             model="agent/model", response_model="fallback/model",
                             response=_Resp(), assistant_content_chars=2)
        (u,) = [x for x in updates if "metadata" in x]
        assert u["model"] == "fallback/model"
        assert "requested_model" not in u["metadata"]
        state = mod._TRACE_STATE.get(mod._trace_key("t", "s", turn_id=turn_id))
        assert state is None or not state.generation_models


# ---------------------------------------------------------------------------
# Cost total: explicit "total" alongside the per-type breakdown
# ---------------------------------------------------------------------------

class TestCostTotal:
    """Langfuse ingests per-type ``cost_details`` keys but does not derive
    ``calculatedTotalCost`` from them. Without an explicit ``total`` the
    dashboard reads 0 for every priced generation."""

    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def test_response_path_totals_the_breakdown(self):
        mod = self._fresh_plugin()

        class _Usage:
            input_tokens = 1000
            output_tokens = 500
            cache_read_input_tokens = 2000
            cache_creation_input_tokens = 0

        class _Resp:
            usage = _Usage()

        _, cost_details = mod._usage_and_cost(
            _Resp(),
            provider="anthropic",
            api_mode="anthropic_messages",
            model="claude-sonnet-4-6",
            base_url="",
        )

        components = {k: v for k, v in cost_details.items() if k != "total"}
        assert components
        assert cost_details["total"] == pytest.approx(sum(components.values()))

    def test_usage_summary_path_totals_the_breakdown(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        state = mod.TraceState(trace_id="trace-1", root_span=None)
        state.generations[mod._request_key(1)] = object()
        monkeypatch.setitem(mod._TRACE_STATE, mod._trace_key("task-1", "session-1"), state)
        captured = {}

        def fake_end_observation(obs, *, output=None, metadata=None, usage_details=None, cost_details=None, **_):
            captured["cost_details"] = cost_details

        monkeypatch.setattr(mod, "_end_observation", fake_end_observation)

        # A dict response has no ``.usage``, so the handler takes the
        # usage-summary path rather than the response-object path.
        mod.on_post_llm_call(
            task_id="task-1",
            session_id="session-1",
            api_call_count=1,
            model="claude-sonnet-4-6",
            provider="anthropic",
            response={"model": "claude-sonnet-4-6"},
            usage={"input_tokens": 1000, "output_tokens": 500},
            assistant_content_chars=42,
        )

        cost_details = captured["cost_details"]
        components = {k: v for k, v in cost_details.items() if k != "total"}
        assert components
        assert cost_details["total"] == pytest.approx(sum(components.values()))

    def test_context_tier_breakdown_sums_to_total(self):
        # gemini-2.5-pro bills the whole request at its *_above rates past 200k prompt
        # tokens; the breakdown used the base rates (total 0.89 vs parts 0.4475).
        from agent.usage_pricing import CanonicalUsage

        mod = self._fresh_plugin()
        usage = CanonicalUsage(input_tokens=350_000, output_tokens=1_000)
        _, cost_details = mod._canonical_usage_and_cost(usage, provider="gemini", model="gemini-2.5-pro", base_url="")
        components = {k: v for k, v in cost_details.items() if k != "total"}
        assert components and cost_details["total"] == pytest.approx(sum(components.values()))

    def test_priced_model_with_no_tokens_reports_no_total(self):
        mod = self._fresh_plugin()

        class _Usage:
            input_tokens = 0
            output_tokens = 0

        class _Resp:
            usage = _Usage()

        _, cost_details = mod._usage_and_cost(
            _Resp(),
            provider="anthropic",
            api_mode="anthropic_messages",
            model="claude-sonnet-4-6",
            base_url="",
        )

        # A priced model that billed nothing writes no per-type keys, so
        # summing them must not invent a 0.0 total on an empty breakdown.
        assert cost_details == {}


# ---------------------------------------------------------------------------
# Capture modes: metadata | sanitized | full  (HERMES_LANGFUSE_CAPTURE)
# ---------------------------------------------------------------------------

class TestCaptureModes:
    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def test_default_mode_is_sanitized(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.delenv("HERMES_LANGFUSE_CAPTURE", raising=False)
        assert mod._capture_mode() == "sanitized"

    def test_invalid_mode_falls_back_and_warns_once(self, monkeypatch, caplog):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "everything")
        with caplog.at_level(logging.WARNING):
            assert mod._capture_mode() == "sanitized"
            assert mod._capture_mode() == "sanitized"
        warnings = [r for r in caplog.records if "HERMES_LANGFUSE_CAPTURE" in r.getMessage()]
        assert len(warnings) == 1

    def test_metadata_mode_omits_content(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "metadata")
        out = mod._capture_content("top secret prompt text")
        assert out == {"omitted": True, "type": "text", "chars": 22}
        obj = mod._capture_content({"password": "hunter22", "path": "/x"})
        assert obj["omitted"] is True
        assert set(obj["keys"]) == {"password", "path"}
        assert "hunter22" not in str(obj)

    def test_metadata_mode_message_serialization_keeps_roles(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "metadata")
        msgs = mod._serialize_messages([
            {"role": "user", "content": "my ssn is 123-45-6789"},
            {"role": "assistant", "content": "noted"},
        ])
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert all(isinstance(m["content"], dict) and m["content"]["omitted"] for m in msgs)
        assert "6789" not in str(msgs)

    def test_sanitized_mode_redacts_secrets(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        samples = {
            "openai": "here sk-" + "a" * 20 + " done",
            "anthropic": "key sk-ant-" + "a" * 20 + " x",
            "github": "tok ghp_" + "a" * 36,
            "aws": "AKIA" + "A" * 16,
            "langfuse": "pk-lf-" + "a" * 20,
            "bearer": "Authorization: Bearer " + "a" * 20,
            "assignment": 'api_key="supersecretvalue"',
        }
        for name, text in samples.items():
            out = mod._capture_content(text)
            # redact_sensitive_text masks secrets (e.g. "sk-aaa...aaaa") or
            # replaces them with "«redacted:...»" sentinels — check that the
            # original secret substring is gone, not for a specific marker.
            assert text != out, f"{name} not redacted: {out!r}"

    def test_sanitized_mode_redacts_before_truncation(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        secret = "sk-" + "z" * 40
        text = "x" * 100 + " " + secret + " " + "y" * 100
        out = mod._truncate_text(text, 120)
        assert "z" * 10 not in out
        assert text != out, "secret was not redacted before truncation"

    def test_sanitized_mode_keeps_ordinary_text(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        text = "refactor the memory manager to emit spans"
        assert mod._capture_content(text) == text

    def test_full_mode_keeps_secret_shaped_text(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        text = "here sk-abcdefghijklmnop1234 done"
        assert mod._capture_content(text) == text

    def test_sanitized_mode_masks_secret_fields_in_parsed_json(self, monkeypatch):
        # Tool results are JSON-parsed before redaction, which strips the key
        # context: an opaque token under "access_token" used to export raw.
        mod = self._fresh_plugin()
        token = "opaqTok-" + "7Qm2Xv9LkP4zR8wN1bY6"  # opaque: no vendor prefix for the text redactor
        inner = {"access_token": token, "username": "alice", "nested": [{"password": "hunter2"}], "total_tokens": "70"}
        result = json.dumps({"output": json.dumps(inner), "exit_code": 0})
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        out = mod._capture_content(result, tool_result_of=("terminal", {}))["output"]
        assert out == {"access_token": "[REDACTED]", "username": "alice", "nested": [{"password": "[REDACTED]"}],
                       "total_tokens": "70"}
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        assert mod._capture_content(result, tool_result_of=("terminal", {}))["output"] == inner

    def test_sanitized_mode_masks_bare_bearer_token(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        out = mod._capture_content("call it with Bearer 9f8e7d6c5b4a39281706f5e4d3c2b1a0ffee please")
        assert "9f8e7d6c5b4a" not in out

    @staticmethod
    def _exported_tool_output(mod, monkeypatch, result):
        """Drive on_post_tool_call and return what the tool observation would export."""
        state = mod.TraceState(trace_id="trace-1", root_span=None)
        state.tools["call-1"] = object()
        monkeypatch.setitem(mod._TRACE_STATE, mod._trace_key("task-1", "session-1"), state)
        ended = {}
        monkeypatch.setattr(mod, "_end_observation", lambda obs, *, output=None, **_: ended.update(output=output))
        mod.on_post_tool_call(tool_name="terminal", args={"command": "x"}, result=result,
                              task_id="task-1", session_id="session-1", tool_call_id="call-1")
        return ended["output"]

    def test_sanitized_mode_masks_url_credentials_in_content(self, monkeypatch):
        """Core's default leaves user:pass@ and ?api_key= in URLs alone (OAuth callbacks must
        survive tool flows); a telemetry upload has no such need (hermes-agent#88608)."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        text = "cloning https://bob:hunter2pass@git.internal/x.git via https://api.example/v1?api_key=opaq7Qm2Xv9LkP4zR8wN&q=1"
        out = self._exported_tool_output(mod, monkeypatch, json.dumps({"output": text, "exit_code": 0}))["output"]
        assert "hunter2pass" not in out and "opaq7Qm2Xv9LkP4zR8wN" not in out and "bob:" not in out, out
        assert "git.internal/x.git" in out and "q=1" in out
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        assert self._exported_tool_output(mod, monkeypatch, json.dumps({"output": text}))["output"] == text

    def test_sanitized_mode_masks_numeric_secret_fields(self, monkeypatch):
        """JSON parsing turns a numeric password into an int, which the str-only key mask skipped."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        inner = {"password": 123456, "api_key": 9.5, "token": True, "secret": None, "total_tokens": 70, "port": 5432}
        out = self._exported_tool_output(mod, monkeypatch, json.dumps({"output": json.dumps(inner)}))["output"]
        assert out == {"password": "[REDACTED]", "api_key": "[REDACTED]", "token": True, "secret": None,
                       "total_tokens": 70, "port": 5432}

    def test_sanitized_mode_masks_structured_secret_fields(self, monkeypatch):
        """A list/dict under a secret field name was recursed into instead of masked; its inner
        values sit under no secret-named key, so they exported raw."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        a, b = "opaqTokA-" + "7Qm2Xv9LkP4zR8wN", "opaqTokB-" + "1bY6Lk4zR8wN7Qm2"
        inner = {"token": [a, b], "credentials": {"user": "svc", "value": a}, "password": "",
                 "username": "alice", "total_tokens": 70}
        out = self._exported_tool_output(mod, monkeypatch, json.dumps({"output": json.dumps(inner)}))["output"]
        assert out == {"token": "[REDACTED]", "credentials": "[REDACTED]", "password": "",
                       "username": "alice", "total_tokens": 70}
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        assert self._exported_tool_output(mod, monkeypatch, json.dumps({"output": json.dumps(inner)}))["output"] == inner

    def test_sanitized_mode_masks_structured_and_header_secrets_in_tool_calls_and_pre_tool_input(self, monkeypatch):
        """Structured secrets under secret-named tool arguments and nested JSON strings
        must be redacted in generation output, root trace output, tool input, and subagent
        tool_call_history without regressing header-key redaction (e.g. X-Api-Key, Cookie)."""
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        mod._TRACE_STATE.clear()

        s_blob = "opaqBlob-" + "7Qm2Xv9LkP4zR8wN"
        s_tok = "opaqTok-" + "1bY6Lk4zR8wN7Qm2"
        s_hdr = "opaqHdr-" + "9zK4pL2mN8xV3qW1"
        s_cookie = "sid=opaqCookie-" + "5rT8yU2iO6pA3sD9"

        call_args = {
            "credentials": {"account": "prod", "blob": s_blob},
            "token": [s_tok],
            "headers": {"X-Api-Key": s_hdr, "Cookie": s_cookie, "Accept": "application/json"},
            "username": "alice",
        }
        tool_call = SimpleNamespace(
            id="call-1", type="function",
            function=SimpleNamespace(name="http_request", arguments=json.dumps(call_args)),
        )

        # Direct _serialize_tool_call check (also preserves X-Api-Key / Cookie coverage).
        serialized = mod._serialize_tool_call(tool_call)
        expected_args = {
            "credentials": "[REDACTED]",
            "token": "[REDACTED]",
            "headers": {"X-Api-Key": "[REDACTED]", "Cookie": "[REDACTED]", "Accept": "application/json"},
            "username": "alice",
        }
        assert serialized["arguments"] == expected_args
        assert serialized["function"]["arguments"] == expected_args

        # End-to-end hook sequence: generation output, root trace output, and pre_tool_call nested JSON.
        child_starts = []
        gen_updates = []
        root_updates = []
        trace_io = []

        def make_child(**kw):
            child_starts.append(kw)
            obs = MagicMock()
            if kw.get("as_type") == "generation":
                obs.update.side_effect = lambda **u: gen_updates.append(u)
            return obs

        root = MagicMock()
        root.start_observation.side_effect = make_child
        root.update.side_effect = lambda **u: root_updates.append(u)
        root.set_trace_io.side_effect = lambda **u: trace_io.append(u)

        client = MagicMock()
        client.create_trace_id.return_value = "trace-sec-1"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t1", session_id="s1", turn_id="turn-sec-1", api_call_count=1,
            messages=[{"role": "user", "content": "call tool"}], model="m",
        )
        mod.on_post_llm_call(
            task_id="t1", session_id="s1", turn_id="turn-sec-1", api_call_count=1,
            assistant_message=SimpleNamespace(role="assistant", content="", tool_calls=[tool_call]),
        )
        nested_body = json.dumps({"token": [s_tok], "headers": {"X-Api-Key": s_hdr}})
        mod.on_pre_tool_call(
            tool_name="http_request",
            args={"url": "https://x.test", "body": nested_body},
            task_id="t1", session_id="s1", turn_id="turn-sec-1", tool_call_id="call-1",
        )
        mod.on_post_tool_call(
            tool_name="http_request",
            args={"url": "https://x.test", "body": nested_body},
            result='{"ok": true}',
            task_id="t1", session_id="s1", turn_id="turn-sec-1", tool_call_id="call-1",
        )
        mod.on_pre_llm_request(
            task_id="t1", session_id="s1", turn_id="turn-sec-1", api_call_count=2,
            messages=[{"role": "user", "content": "call tool"}], model="m",
        )
        mod.on_post_llm_call(
            task_id="t1", session_id="s1", turn_id="turn-sec-1", api_call_count=2,
            assistant_message=SimpleNamespace(role="assistant", content="done", tool_calls=[]),
        )

        # Tool observation input from on_pre_tool_call must parse and mask nested JSON string.
        tool_starts = [c for c in child_starts if c.get("as_type") == "tool"]
        assert len(tool_starts) == 1
        assert tool_starts[0]["input"] == {
            "url": "https://x.test",
            "body": {"token": "[REDACTED]", "headers": {"X-Api-Key": "[REDACTED]"}},
        }

        # None of the raw secrets may appear in generation output, root output, or trace I/O.
        exported_blob = json.dumps({"gen": gen_updates, "root": root_updates, "io": trace_io}, default=str)
        for secret in (s_blob, s_tok, s_hdr, s_cookie):
            assert secret not in exported_blob, f"{secret} leaked in {exported_blob}"

    def test_sanitized_mode_masks_structured_secrets_in_subagent_tool_call_history(self, monkeypatch):
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        mod._TRACE_STATE.clear()

        s_tok = "opaqSubTok-" + "4kL9mN2pQ7rS1tV8"
        sub_obs = MagicMock()
        sub_updates = []
        sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
        state = mod.TraceState(trace_id="t", root_span=MagicMock(), subagents={"child-1": sub_obs})
        mod._TRACE_STATE[mod._trace_key("p", "s", turn_id="turn-parent")] = state

        mod.on_subagent_stop(
            parent_turn_id="turn-parent",
            child_session_id="child-1",
            child_role="worker",
            child_summary="done",
            tool_call_history=[{"name": "api", "arguments": json.dumps({"token": [s_tok]})}],
        )

        exported = json.dumps(sub_updates, default=str)
        assert s_tok not in exported
        assert sub_updates[0]["metadata"]["tool_calls"][0]["arguments"] == {"token": "[REDACTED]"}

    def test_sanitized_mode_masks_argv_secrets_and_secret_dict_keys_at_all_call_sites(self, monkeypatch):
        """Parsing JSON strings must not regress redaction of argv-style secret flags
        (--password, --token, docker login -p) or secrets embedded in dict keys."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        mod._TRACE_STATE.clear()

        s_pw = "hunter22PassSecret99"
        s_tok = "tokArgvSecret8812345"
        s_dkr = "dockerLoginSecret776"
        s_env_key = "envKeyValSecret66543"
        s_sk_key = "sk-proj-" + "AbCdEfGhIjKlMnOpQrStUvWx"

        payload = {
            "mysql_argv": ["mysql", "--password", s_pw],
            "cli_argv": ["mycli", "--token", s_tok],
            "docker_login": ["docker", "login", "-u", "alice", "-p", s_dkr],
            "docker_run": ["docker", "run", "-p", "8080:80", "nginx"],
            "extra": {
                f"API_KEY={s_env_key}": "v1",
                s_sk_key: "v2",
            },
        }
        raw_args = json.dumps(payload)
        tool_call = SimpleNamespace(
            id="call-argv-1",
            type="function",
            function=SimpleNamespace(name="exec_argv", arguments=raw_args),
        )

        # 1) _serialize_tool_call + end-to-end generation/root/trace output + on_pre_tool_call
        child_starts = []
        gen_updates = []
        root_updates = []
        trace_io = []

        def make_child(**kw):
            child_starts.append(kw)
            obs = MagicMock()
            if kw.get("as_type") == "generation":
                obs.update.side_effect = lambda **u: gen_updates.append(u)
            return obs

        root = MagicMock()
        root.start_observation.side_effect = make_child
        root.update.side_effect = lambda **u: root_updates.append(u)
        root.set_trace_io.side_effect = lambda **u: trace_io.append(u)

        client = MagicMock()
        client.create_trace_id.return_value = "trace-argv-1"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-argv", session_id="s-argv", turn_id="turn-argv-1", api_call_count=1,
            messages=[{"role": "user", "content": "run"}], model="m",
        )
        mod.on_post_llm_call(
            task_id="t-argv", session_id="s-argv", turn_id="turn-argv-1", api_call_count=1,
            assistant_message=SimpleNamespace(role="assistant", content="", tool_calls=[tool_call]),
        )
        mod.on_pre_tool_call(
            tool_name="exec_argv",
            args={"nested": raw_args},
            task_id="t-argv", session_id="s-argv", turn_id="turn-argv-1", tool_call_id="call-argv-1",
        )
        mod.on_post_tool_call(
            tool_name="exec_argv",
            args={"nested": raw_args},
            result='{"ok": true}',
            task_id="t-argv", session_id="s-argv", turn_id="turn-argv-1", tool_call_id="call-argv-1",
        )
        mod.on_pre_llm_request(
            task_id="t-argv", session_id="s-argv", turn_id="turn-argv-1", api_call_count=2,
            messages=[{"role": "user", "content": "run"}], model="m",
        )
        mod.on_post_llm_call(
            task_id="t-argv", session_id="s-argv", turn_id="turn-argv-1", api_call_count=2,
            assistant_message=SimpleNamespace(role="assistant", content="done", tool_calls=[]),
        )

        # 2) on_subagent_stop tool_call_history
        sub_obs = MagicMock()
        sub_updates = []
        sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
        state = mod.TraceState(trace_id="t-sub", root_span=MagicMock(), subagents={"child-argv": sub_obs})
        mod._TRACE_STATE[mod._trace_key("p", "s", turn_id="turn-parent-argv")] = state
        mod.on_subagent_stop(
            parent_turn_id="turn-parent-argv",
            child_session_id="child-argv",
            child_role="worker",
            child_summary="done",
            tool_call_history=[{"name": "exec_argv", "arguments": raw_args}],
        )

        tool_starts = [c for c in child_starts if c.get("as_type") == "tool"]
        assert len(tool_starts) == 1
        nested_in = tool_starts[0]["input"]["nested"]
        assert nested_in["mysql_argv"] == ["mysql", "--password", "[REDACTED]"]
        assert nested_in["cli_argv"] == ["mycli", "--token", "[REDACTED]"]
        assert nested_in["docker_login"] == ["docker", "login", "-u", "alice", "-p", "[REDACTED]"]
        assert nested_in["docker_run"] == ["docker", "run", "-p", "8080:80", "nginx"]

        sub_args = sub_updates[0]["metadata"]["tool_calls"][0]["arguments"]
        assert sub_args["mysql_argv"] == ["mysql", "--password", "[REDACTED]"]
        assert sub_args["cli_argv"] == ["mycli", "--token", "[REDACTED]"]
        assert sub_args["docker_login"] == ["docker", "login", "-u", "alice", "-p", "[REDACTED]"]
        assert sub_args["docker_run"] == ["docker", "run", "-p", "8080:80", "nginx"]

        all_exported = json.dumps({
            "gen": gen_updates,
            "root": root_updates,
            "io": trace_io,
            "tool": tool_starts,
            "sub": sub_updates,
        }, default=str)
        for secret in (s_pw, s_tok, s_dkr, s_env_key, s_sk_key):
            assert secret not in all_exported, f"{secret} leaked in {all_exported}"

    def test_full_mode_preserves_raw_json_strings_in_pre_tool_input_and_subagent_history(self, monkeypatch):
        """HERMES_LANGFUSE_CAPTURE=full must keep raw JSON strings intact (neither parsed nor
        clipped to 50 items / max depth) in on_pre_tool_call input and on_subagent_stop metadata."""
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        mod._TRACE_STATE.clear()

        deep_rows = [{"row": i, "nested": {"a": {"b": {"c": {"d": i}}}}} for i in range(60)]
        raw_content = json.dumps(deep_rows)

        child_starts = []
        root = MagicMock()
        root.start_observation.side_effect = lambda **kw: child_starts.append(kw) or MagicMock()
        client = MagicMock()
        client.create_trace_id.return_value = "trace-full-raw"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-full", session_id="s-full", turn_id="turn-full-1", api_call_count=1,
            messages=[{"role": "user", "content": "write"}], model="m",
        )
        mod.on_pre_tool_call(
            tool_name="write_file",
            args={"path": "x.json", "content": raw_content},
            task_id="t-full", session_id="s-full", turn_id="turn-full-1", tool_call_id="call-full-1",
        )

        tool_starts = [c for c in child_starts if c.get("as_type") == "tool"]
        assert len(tool_starts) == 1
        assert tool_starts[0]["input"]["content"] == raw_content

        sub_obs = MagicMock()
        sub_updates = []
        sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
        state = mod.TraceState(trace_id="t-sub-full", root_span=MagicMock(), subagents={"child-full": sub_obs})
        mod._TRACE_STATE[mod._trace_key("p", "s", turn_id="turn-parent-full")] = state
        mod.on_subagent_stop(
            parent_turn_id="turn-parent-full",
            child_session_id="child-full",
            child_role="worker",
            child_summary="done",
            tool_call_history=[{"name": "write_file", "arguments": raw_content}],
        )
        assert sub_updates[0]["metadata"]["tool_calls"][0]["arguments"] == raw_content

    def test_sanitized_mode_disambiguates_colliding_redacted_dict_keys(self, monkeypatch):
        """Distinct dict keys that redact to the same text must not overwrite each other."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        contacts = mod._safe_value({"+14155551234": "al", "+14155561234": "bo"})
        assert len(contacts) == 2
        assert list(contacts.values()) == ["al", "bo"]
        exported_contacts = json.dumps(contacts)
        assert "+14155551234" not in exported_contacts
        assert "+14155561234" not in exported_contacts

        env_map = mod._safe_value({"API_KEY=aaaaaaa1": 1, "API_KEY=bbbbbbb2": 2})
        assert len(env_map) == 2
        assert list(env_map.values()) == [1, 2]
        exported_env = json.dumps(env_map)
        assert "aaaaaaa1" not in exported_env
        assert "bbbbbbb2" not in exported_env

    def test_sanitized_mode_masks_inline_flag_equals_numeric_secrets_in_argv_lists(self, monkeypatch):
        """Inline '--flag=value' argv items (including bare numeric values) must mask secret flags
        while leaving non-secret flags intact."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        raw = json.dumps([
            "x",
            "--pass=987654321012",
            "--token=987654321012",
            "--port=8080",
        ])
        captured = mod._capture_content(raw, parse_json_strings=True)
        assert captured == ["x", "--pass=[REDACTED]", "--token=[REDACTED]", "--port=8080"]
        assert "987654321012" not in json.dumps(captured)

        docker_login = mod._capture_content(
            json.dumps(["docker", "login", "-u", "alice", "-p=987654321012"]),
            parse_json_strings=True,
        )
        assert docker_login == ["docker", "login", "-u", "alice", "-p=[REDACTED]"]

        docker_run = mod._capture_content(
            json.dumps(["docker", "run", "-p=8080:80", "nginx"]),
            parse_json_strings=True,
        )
        assert docker_run == ["docker", "run", "-p=8080:80", "nginx"]

    @staticmethod
    def _synthetic_private_key_blocks():
        """Inert synthetic PEM and PGP blocks matching core's BEGIN...END redaction patterns."""
        pem_body = [f"DUMMYPEMBODY{i:02d}SyntheticInertTestLineNotARealKeyAA" for i in range(6)]
        pem_lines = [
            "-----BEGIN RSA PRIVATE KEY-----\n",
            *(f"{line}\n" for line in pem_body),
            "-----END RSA PRIVATE KEY-----\n",
        ]
        pgp_body = [f"DUMMYPGPBODY{i:02d}SyntheticInertTestLineNotARealKeyBB" for i in range(6)]
        pgp_lines = [
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n",
            "Version: Synthetic-Inert-Test\n",
            "\n",
            *(f"{line}\n" for line in pgp_body),
            "=AAAA\n",
            "-----END PGP PRIVATE KEY BLOCK-----\n",
        ]
        return pem_lines, pem_body, pgp_lines, pgp_body

    def test_sanitized_mode_redacts_split_pem_and_pgp_blocks_across_list_items_at_all_three_sites(self, monkeypatch):
        """PEM and PGP private-key blocks split across JSON list items must export 0 body lines
        in sanitized mode across _serialize_tool_call, on_pre_tool_call, and on_subagent_stop."""
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        mod._TRACE_STATE.clear()

        pem_lines, pem_body, pgp_lines, pgp_body = self._synthetic_private_key_blocks()

        child_starts = []
        root = MagicMock()
        root.start_observation.side_effect = lambda **kw: child_starts.append(kw) or MagicMock()
        client = MagicMock()
        client.create_trace_id.return_value = "trace-split-list"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-sl", session_id="s-sl", turn_id="turn-sl-1", api_call_count=1,
            messages=[{"role": "user", "content": "edit"}], model="m",
        )

        for label, lines, body_lines in (("pem", pem_lines, pem_body), ("pgp", pgp_lines, pgp_body)):
            raw_payload = json.dumps({"source": lines, "note": f"keep-{label}"})

            # 1. _serialize_tool_call
            tc = SimpleNamespace(
                id=f"call-sl-{label}", type="function",
                function=SimpleNamespace(name="edit_notebook", arguments=raw_payload),
            )
            serialized = mod._serialize_tool_call(tc)
            exported_tc = json.dumps(serialized)
            for body in body_lines:
                assert body not in exported_tc, f"{label} body leaked in _serialize_tool_call"
            assert f"keep-{label}" in exported_tc

            # 2. on_pre_tool_call (nested JSON string)
            before_count = len(child_starts)
            mod.on_pre_tool_call(
                tool_name="edit_notebook",
                args={"path": f"{label}.ipynb", "body": raw_payload},
                task_id="t-sl", session_id="s-sl", turn_id="turn-sl-1", tool_call_id=f"call-sl-{label}",
            )
            tool_input = child_starts[before_count]["input"]
            exported_pre = json.dumps(tool_input)
            for body in body_lines:
                assert body not in exported_pre, f"{label} body leaked in on_pre_tool_call"
            assert f"keep-{label}" in exported_pre

            # 3. on_subagent_stop (tool_call_history)
            sub_obs = MagicMock()
            sub_updates = []
            sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
            state = mod.TraceState(trace_id=f"t-sub-{label}", root_span=MagicMock(), subagents={f"child-{label}": sub_obs})
            mod._TRACE_STATE[mod._trace_key("p", "s", turn_id=f"turn-sub-sl-{label}")] = state
            mod.on_subagent_stop(
                parent_turn_id=f"turn-sub-sl-{label}",
                child_session_id=f"child-{label}",
                child_role="worker",
                child_summary="done",
                tool_call_history=[{"name": "edit_notebook", "arguments": raw_payload}],
            )
            exported_sub = json.dumps(sub_updates[0]["metadata"]["tool_calls"])
            for body in body_lines:
                assert body not in exported_sub, f"{label} body leaked in on_subagent_stop"
            assert f"keep-{label}" in exported_sub

        # full mode must keep raw JSON strings untouched and unredacted
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        raw_pem = json.dumps({"source": pem_lines})
        tc_full = SimpleNamespace(
            id="call-sl-full", type="function",
            function=SimpleNamespace(name="edit_notebook", arguments=raw_pem),
        )
        assert mod._serialize_tool_call(tc_full)["arguments"] == raw_pem

    def test_sanitized_mode_redacts_split_pem_and_pgp_blocks_across_sibling_objects_at_all_three_sites(self, monkeypatch):
        """PEM and PGP private-key blocks split across sibling objects (e.g. line-edit arrays)
        must export 0 body lines in sanitized mode across _serialize_tool_call, on_pre_tool_call,
        and on_subagent_stop."""
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        # Raise depth above 4 so on_subagent_stop tool_call_history -> arguments -> edits[i].text
        # is actually exported rather than hidden behind "<max-depth>".
        monkeypatch.setenv("HERMES_LANGFUSE_MAX_DEPTH", "6")
        mod._TRACE_STATE.clear()

        pem_lines, pem_body, pgp_lines, pgp_body = self._synthetic_private_key_blocks()

        child_starts = []
        root = MagicMock()
        root.start_observation.side_effect = lambda **kw: child_starts.append(kw) or MagicMock()
        client = MagicMock()
        client.create_trace_id.return_value = "trace-split-obj"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-so", session_id="s-so", turn_id="turn-so-1", api_call_count=1,
            messages=[{"role": "user", "content": "patch"}], model="m",
        )

        for label, lines, body_lines in (("pem", pem_lines, pem_body), ("pgp", pgp_lines, pgp_body)):
            edits = [{"line": idx + 1, "text": text.rstrip("\n")} for idx, text in enumerate(lines)]
            raw_payload = json.dumps({"edits": edits, "after": f"keep-sibling-{label}"})

            # 1. _serialize_tool_call
            tc = SimpleNamespace(
                id=f"call-so-{label}", type="function",
                function=SimpleNamespace(name="patch_lines", arguments=raw_payload),
            )
            exported_tc = json.dumps(mod._serialize_tool_call(tc))
            for body in body_lines:
                assert body not in exported_tc, f"{label} body leaked in _serialize_tool_call"
            assert f"keep-sibling-{label}" in exported_tc

            # 2. on_pre_tool_call (nested JSON string)
            before_count = len(child_starts)
            mod.on_pre_tool_call(
                tool_name="patch_lines",
                args={"path": f"{label}.key", "body": raw_payload},
                task_id="t-so", session_id="s-so", turn_id="turn-so-1", tool_call_id=f"call-so-{label}",
            )
            exported_pre = json.dumps(child_starts[before_count]["input"])
            for body in body_lines:
                assert body not in exported_pre, f"{label} body leaked in on_pre_tool_call"
            assert f"keep-sibling-{label}" in exported_pre

            # 3. on_subagent_stop (tool_call_history)
            sub_obs = MagicMock()
            sub_updates = []
            sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
            state = mod.TraceState(trace_id=f"t-sub-so-{label}", root_span=MagicMock(), subagents={f"child-so-{label}": sub_obs})
            mod._TRACE_STATE[mod._trace_key("p", "s", turn_id=f"turn-sub-so-{label}")] = state
            mod.on_subagent_stop(
                parent_turn_id=f"turn-sub-so-{label}",
                child_session_id=f"child-so-{label}",
                child_role="worker",
                child_summary="done",
                tool_call_history=[{"name": "patch_lines", "arguments": raw_payload}],
            )
            exported_sub = json.dumps(sub_updates[0]["metadata"]["tool_calls"])
            for body in body_lines:
                assert body not in exported_sub, f"{label} body leaked in on_subagent_stop"
            assert f"keep-sibling-{label}" in exported_sub

    def test_sanitized_mode_redacts_split_private_keys_in_parsed_containers_and_edge_cases(self, monkeypatch):
        """Already-parsed dicts/lists in _safe_value, keys spanning past the 50-item cap,
        mismatched nesting alongside structured secrets, and unclosed BEGIN prose mentions."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        pem_lines, pem_body, pgp_lines, pgp_body = self._synthetic_private_key_blocks()

        # Already-parsed dict/list (e.g. on_pre_tool_call / metadata.args / _serialize_message)
        parsed_pem = mod._safe_value({"source": pem_lines, "note": "visible-pem"})
        for body in pem_body:
            assert body not in json.dumps(parsed_pem)
        assert parsed_pem["note"] == "visible-pem"

        parsed_pgp = mod._safe_value({
            "edits": [{"line": i + 1, "text": t.rstrip("\n")} for i, t in enumerate(pgp_lines)],
            "note": "visible-pgp",
        })
        for body in pgp_body:
            assert body not in json.dumps(parsed_pgp)
        assert parsed_pgp["note"] == "visible-pgp"

        # Key spanning past the 50-item container cap (BEGIN at 0, END at 59)
        long_body = [f"LONGBODY{i:03d}SyntheticInertTestLineNotARealKeyCC" for i in range(58)]
        long_lines = ["-----BEGIN RSA PRIVATE KEY-----", *long_body, "-----END RSA PRIVATE KEY-----"]
        capped = mod._safe_value({"source": long_lines, "after": "still-visible"})
        exported_capped = json.dumps(capped)
        for body in long_body:
            assert body not in exported_capped
        assert capped["after"] == "still-visible"

        # Mismatched nesting depth + structured #890 secret in the same raw JSON string:
        # split-key scrubbing must not break JSON parsing or leak structured secrets.
        s_blob = "opaqMixed-" + "7Qm2Xv9LkP4zR8wN"
        mixed_raw = json.dumps({
            "a": {"k": "-----BEGIN RSA PRIVATE KEY-----"},
            "b": pem_body[0],
            "c": "-----END RSA PRIVATE KEY-----",
            "credentials": {"blob": s_blob},
            "ok": "keep-me",
        })
        mixed = mod._capture_content(mixed_raw, parse_json_strings=True)
        exported_mixed = json.dumps(mixed)
        assert pem_body[0] not in exported_mixed
        assert s_blob not in exported_mixed
        assert mixed["credentials"] == "[REDACTED]"
        assert mixed["ok"] == "keep-me"

        # Unclosed BEGIN mention with no matching END must not wipe subsequent items
        unclosed = mod._safe_value([
            "docs: never commit -----BEGIN RSA PRIVATE KEY----- headers",
            "normal-following-line",
        ])
        assert unclosed[1] == "normal-following-line"

    def test_sanitized_mode_redacts_split_private_keys_beyond_traversal_limits_at_all_three_sites(self, monkeypatch):
        """Split PEM blocks placed past >20,000 nodes, >4,096 items before END, or >=20 nesting
        levels must export 0/6 body lines at _serialize_tool_call, on_pre_tool_call, and
        on_subagent_stop (never failing open against raw-JSON redaction)."""
        from unittest.mock import MagicMock

        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        mod._TRACE_STATE.clear()

        pem_lines, pem_body, _, _ = self._synthetic_private_key_blocks()

        # 1) Node budget trigger: >20,000 nodes (1,000 dicts x 10 key/int pairs) before the key block
        rows = [{f"k{j}": j for j in range(10)} for _ in range(1000)]
        node_budget_payload = json.dumps({"note": "keep-node", "rows": rows, "key": pem_lines})

        # 2) Item cap trigger: >4,096 items between BEGIN and END
        wide_list = [pem_lines[0], *pem_lines[1:-1], *(["pad"] * 4200), pem_lines[-1]]
        item_cap_payload = json.dumps({"note": "keep-items", "key": wide_list})

        # 3) Depth limit trigger: END nested 25 levels deep (past max(MAX_DEPTH + 4, 16))
        deep_end = pem_lines[-1]
        for _ in range(25):
            deep_end = {"d": deep_end}
        depth_limit_payload = json.dumps({
            "note": "keep-depth",
            "key": [pem_lines[0], *pem_lines[1:-1], deep_end],
            "after": "keep-depth-after",
        })

        child_starts = []
        root = MagicMock()
        root.start_observation.side_effect = lambda **kw: child_starts.append(kw) or MagicMock()
        client = MagicMock()
        client.create_trace_id.return_value = "trace-split-limits"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-lim", session_id="s-lim", turn_id="turn-lim-1", api_call_count=1,
            messages=[{"role": "user", "content": "check limits"}], model="m",
        )

        cases = (
            ("node_budget", node_budget_payload, "keep-node"),
            ("item_cap", item_cap_payload, "keep-items"),
            ("depth_limit", depth_limit_payload, "keep-depth"),
        )
        for label, raw_payload, expected_marker in cases:
            # 1. _serialize_tool_call
            tc = SimpleNamespace(
                id=f"call-lim-{label}", type="function",
                function=SimpleNamespace(name="bulk_tool", arguments=raw_payload),
            )
            exported_tc = json.dumps(mod._serialize_tool_call(tc))
            leaked_tc = [b for b in pem_body if b in exported_tc]
            assert not leaked_tc, f"{label} leaked {len(leaked_tc)}/6 body lines in _serialize_tool_call"
            assert expected_marker in exported_tc

            # 2. on_pre_tool_call (nested JSON string)
            before_count = len(child_starts)
            mod.on_pre_tool_call(
                tool_name="bulk_tool",
                args={"path": f"{label}.json", "body": raw_payload},
                task_id="t-lim", session_id="s-lim", turn_id="turn-lim-1", tool_call_id=f"call-lim-{label}",
            )
            exported_pre = json.dumps(child_starts[before_count]["input"])
            leaked_pre = [b for b in pem_body if b in exported_pre]
            assert not leaked_pre, f"{label} leaked {len(leaked_pre)}/6 body lines in on_pre_tool_call"
            assert expected_marker in exported_pre

            # 3. on_subagent_stop (tool_call_history)
            sub_obs = MagicMock()
            sub_updates = []
            sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
            state = mod.TraceState(trace_id=f"t-sub-lim-{label}", root_span=MagicMock(), subagents={f"child-lim-{label}": sub_obs})
            mod._TRACE_STATE[mod._trace_key("p", "s", turn_id=f"turn-sub-lim-{label}")] = state
            mod.on_subagent_stop(
                parent_turn_id=f"turn-sub-lim-{label}",
                child_session_id=f"child-lim-{label}",
                child_role="worker",
                child_summary="done",
                tool_call_history=[{"name": "bulk_tool", "arguments": raw_payload}],
            )
            exported_sub = json.dumps(sub_updates[0]["metadata"]["tool_calls"])
            leaked_sub = [b for b in pem_body if b in exported_sub]
            assert not leaked_sub, f"{label} leaked {len(leaked_sub)}/6 body lines in on_subagent_stop"
            assert expected_marker in exported_sub

    @pytest.mark.parametrize("max_depth", [4, 6])
    def test_sanitized_mode_redacts_private_key_in_read_file_shaped_json_at_all_three_sites(self, monkeypatch, max_depth):
        """read_file-shaped JSON over 40 numbered lines must scrub BEGIN...END private-key blocks
        BEFORE _normalize_payload() truncates the middle lines (key-in-head and key-in-tail),
        at default and raised HERMES_LANGFUSE_MAX_DEPTH across all three capture sites."""
        from unittest.mock import MagicMock
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")
        monkeypatch.setenv("HERMES_LANGFUSE_MAX_DEPTH", str(max_depth))

        pem_body = [f"SYNTHETICREADFILEKEYLINE{i:02d}XXXXXXXXXXXXXXXXXXXX" for i in range(26)]
        pem_block = ["-----BEGIN RSA PRIVATE KEY-----", *pem_body, "-----END RSA PRIVATE KEY-----"]
        filler = [f"plain_line_{i:02d} = True" for i in range(60)]

        def make_read_file_json(lines: list[str]) -> str:
            numbered = "\n".join(f"{idx}|{line}" for idx, line in enumerate(lines, start=1))
            return json.dumps({
                "content": numbered,
                "total_lines": len(lines),
                "file_size": len(numbered),
                "is_binary": False,
                "is_image": False,
            })

        cases = (
            ("key_in_head", make_read_file_json([*pem_block, *filler])),
            ("key_in_tail", make_read_file_json([*filler, *pem_block])),
        )

        child_starts = []
        root = MagicMock()
        root.start_observation.side_effect = lambda **kw: child_starts.append(kw) or MagicMock()
        client = MagicMock()
        client.create_trace_id.return_value = "trace-rf-pem"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-rf", session_id="s-rf", turn_id=f"turn-rf-{max_depth}", api_call_count=1,
            messages=[{"role": "user", "content": "check read_file pem"}], model="m",
        )

        for label, raw_payload in cases:
            # 1. _serialize_tool_call
            tc = SimpleNamespace(
                id=f"call-rf-{label}-{max_depth}", type="function",
                function=SimpleNamespace(name="read_file", arguments=raw_payload),
            )
            exported_tc = json.dumps(mod._serialize_tool_call(tc))
            leaked_tc = [b for b in pem_body if b in exported_tc]
            assert not leaked_tc, f"{label} (depth={max_depth}) leaked {len(leaked_tc)} lines in _serialize_tool_call"

            # 2. on_pre_tool_call (nested JSON string)
            before_count = len(child_starts)
            mod.on_pre_tool_call(
                tool_name="read_file",
                args={"path": f"{label}.json", "body": raw_payload},
                task_id="t-rf", session_id="s-rf", turn_id=f"turn-rf-{max_depth}", tool_call_id=f"call-rf-{label}-{max_depth}",
            )
            exported_pre = json.dumps(child_starts[before_count]["input"])
            leaked_pre = [b for b in pem_body if b in exported_pre]
            assert not leaked_pre, f"{label} (depth={max_depth}) leaked {len(leaked_pre)} lines in on_pre_tool_call"

            # 3. on_subagent_stop (direct and nested tool_call_history)
            for sub_variant, sub_args in (("direct", raw_payload), ("nested", json.dumps({"body": raw_payload}))):
                sub_obs = MagicMock()
                sub_updates = []
                sub_obs.update.side_effect = lambda **u: sub_updates.append(u)
                tid = f"turn-sub-rf-{label}-{sub_variant}-{max_depth}"
                cid = f"child-rf-{label}-{sub_variant}-{max_depth}"
                state = mod.TraceState(trace_id=f"t-{tid}", root_span=MagicMock(), subagents={cid: sub_obs})
                mod._TRACE_STATE[mod._trace_key("p", "s", turn_id=tid)] = state
                mod.on_subagent_stop(
                    parent_turn_id=tid,
                    child_session_id=cid,
                    child_role="worker",
                    child_summary="done",
                    tool_call_history=[{"name": "read_file", "arguments": sub_args}],
                )
                exported_sub = json.dumps(sub_updates[0]["metadata"]["tool_calls"])
                leaked_sub = [b for b in pem_body if b in exported_sub]
                assert not leaked_sub, f"{label}/{sub_variant} (depth={max_depth}) leaked {len(leaked_sub)} lines in on_subagent_stop"

    def test_sanitized_mode_redacts_private_key_in_on_post_tool_call_read_file_result(self, monkeypatch):
        """on_post_tool_call must scrub BEGIN...END private-key blocks in read_file results
        BEFORE _normalize_payload() collapses them to a 25-line head / 15-line tail preview,
        protecting both the tool observation output and the generation backfill."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        pem_hdr = "-" * 5 + "BEGIN " + "RSA PRIVATE KEY" + "-" * 5
        pem_ftr = "-" * 5 + "END " + "RSA PRIVATE KEY" + "-" * 5
        pem_body = [f"SYNTHETICPOSTTOOLKEYLINE{i:02d}XXXXXXXXXXXXXXXXXXXX" for i in range(26)]
        pem_block = [pem_hdr, *pem_body, pem_ftr]
        lead_filler = [f"lead_plain_{i:02d} = True" for i in range(10)]
        mid_filler = [f"mid_plain_{i:02d} = True" for i in range(60)]
        tail_filler = [f"tail_plain_{i:02d} = True" for i in range(5)]

        def make_read_file_json(lines: list[str]) -> str:
            numbered = "\n".join(f"{idx}|{line}" for idx, line in enumerate(lines, start=1))
            return json.dumps({
                "content": numbered,
                "total_lines": len(lines),
                "file_size": len(numbered),
                "is_binary": False,
                "is_image": False,
            })

        cases = (
            # BEGIN at line 11 (inside 25-line head), END at line 38 (dropped by preview)
            ("crosses_head_boundary", make_read_file_json([*lead_filler, *pem_block, *mid_filler])),
            # BEGIN at line 61 (dropped by preview), END at line 88 (inside 15-line tail)
            ("crosses_tail_boundary", make_read_file_json([*mid_filler, *pem_block, *tail_filler])),
        )

        for label, raw_result in cases:
            obs = object()
            call_id = f"call-post-{label}"
            state = mod.TraceState(trace_id=f"trace-post-{label}", root_span=None)
            state.tools[call_id] = obs
            state.turn_tool_calls.append({
                "id": call_id,
                "type": "function",
                "name": "read_file",
                "arguments": json.dumps({"path": f"{label}.pem"}),
                "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": f"{label}.pem"}),
                },
            })
            task_key = mod._trace_key("t-post", "s-post", turn_id=f"turn-post-{label}")
            monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

            ended = {}

            def fake_end_observation(o, *, output=None, metadata=None, **_):
                ended["observation"] = o
                ended["output"] = output
                ended["metadata"] = metadata

            monkeypatch.setattr(mod, "_end_observation", fake_end_observation)

            mod.on_post_tool_call(
                tool_name="read_file",
                args={"path": f"{label}.pem"},
                result=raw_result,
                task_id="t-post",
                session_id="s-post",
                turn_id=f"turn-post-{label}",
                tool_call_id=call_id,
            )

            assert ended["observation"] is obs
            exported_obs = json.dumps(ended["output"])
            exported_tc = json.dumps(state.turn_tool_calls[0]["output"])
            exported_fn = json.dumps(state.turn_tool_calls[0]["function"]["output"])

            for sink, exported in (
                ("observation", exported_obs),
                ("turn_tool_call", exported_tc),
                ("turn_tool_call.function", exported_fn),
            ):
                leaked = [b for b in pem_body if b in exported]
                assert not leaked, f"{label} leaked {len(leaked)}/26 key body lines in {sink}"
                assert "[REDACTED" in exported, f"{label} missing redaction marker in {sink}"

    def test_sanitized_mode_split_private_key_limits_parsed_containers_cycles_and_fail_closed(self, monkeypatch):
        """Already-parsed containers beyond 20k nodes / 4,096 items / 20+ depth redact 0/6 body
        lines while preserving trailing siblings, cycles terminate safely, safety-ceiling exhaustion
        fails closed, and large benign or unclosed-BEGIN payloads are not over-redacted."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        pem_lines, pem_body, _, _ = self._synthetic_private_key_blocks()

        # 1) Already-parsed node-budget container (>20,000 nodes) preserves trailing sibling
        rows = [{f"k{j}": j for j in range(10)} for _ in range(1000)]
        out_node = mod._safe_value({"rows": rows, "key": pem_lines, "after": "keep-after-node"})
        exported_node = json.dumps(out_node)
        assert not [b for b in pem_body if b in exported_node]
        assert out_node["after"] == "keep-after-node"

        # 2) Already-parsed item-cap container (>4,096 items before END) preserves trailing sibling
        wide_list = [pem_lines[0], *pem_lines[1:-1], *(["pad"] * 4200), pem_lines[-1]]
        out_wide = mod._safe_value({"key": wide_list, "after": "keep-after-wide"})
        exported_wide = json.dumps(out_wide)
        assert not [b for b in pem_body if b in exported_wide]
        assert out_wide["after"] == "keep-after-wide"

        # 3) Already-parsed deep container: END 25 levels deep, and full block 22 levels deep with MAX_DEPTH=25
        deep_end = pem_lines[-1]
        for _ in range(25):
            deep_end = {"d": deep_end}
        out_deep_end = mod._safe_value({"key": [pem_lines[0], *pem_lines[1:-1], deep_end], "after": "keep-after-deep"})
        exported_deep_end = json.dumps(out_deep_end)
        assert not [b for b in pem_body if b in exported_deep_end]
        assert out_deep_end["after"] == "keep-after-deep"

        monkeypatch.setenv("HERMES_LANGFUSE_MAX_DEPTH", "25")
        deep_block = list(pem_lines)
        for _ in range(22):
            deep_block = {"d": deep_block}
        out_deep_block = mod._safe_value({"nested": deep_block, "after": "keep-after-deep-block"})
        exported_deep_block = json.dumps(out_deep_block)
        assert not [b for b in pem_body if b in exported_deep_block]
        assert out_deep_block["after"] == "keep-after-deep-block"
        monkeypatch.delenv("HERMES_LANGFUSE_MAX_DEPTH", raising=False)

        # 4) Self-referencing cycle alongside split private key terminates and exports 0/6 body lines
        cyclic = []
        cyclic.append(cyclic)
        out_cyclic = mod._safe_value({"loop": cyclic, "key": pem_lines, "after": "keep-after-cycle"})
        exported_cyclic = json.dumps(out_cyclic)
        assert not [b for b in pem_body if b in exported_cyclic]
        assert out_cyclic["after"] == "keep-after-cycle"

        # 5) Safety-ceiling exhaustion fails closed (0/6 body lines exported)
        monkeypatch.setattr(mod, "_PRIVATE_KEY_SCAN_MAX_NODES", 25)
        out_exhausted = mod._safe_value({"rows": rows[:10], "key": pem_lines})
        assert not [b for b in pem_body if b in json.dumps(out_exhausted)]
        assert out_exhausted == "[REDACTED PRIVATE KEY]"
        monkeypatch.setattr(mod, "_PRIVATE_KEY_SCAN_MAX_NODES", 1_000_000)

        # 6) Large benign payload (>20,000 nodes) with an unclosed BEGIN prose mention is NOT over-redacted
        out_unclosed = mod._safe_value({
            "rows": rows,
            "docs": [
                "never commit -----BEGIN RSA PRIVATE KEY----- headers",
                "normal-following-line",
            ],
            "after": "still-visible-benign",
        })
        assert out_unclosed["docs"][1] == "normal-following-line"
        assert out_unclosed["after"] == "still-visible-benign"

    def test_sanitized_mode_redacts_putty_private_lines_in_read_file_json_at_all_four_sites(self, monkeypatch):
        """read_file-shaped JSON containing a PuTTY Private-Lines block must redact the key body
        BEFORE _normalize_payload() splits lines across _serialize_tool_call, on_pre_tool_call,
        on_subagent_stop, and on_post_tool_call."""
        from unittest.mock import MagicMock
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        secret_lines = [
            "SYNTHETICPUTTYBODYLINE01AAAAAAAAAAAAAAAAAAAA",
            "SYNTHETICPUTTYBODYLINE02BBBBBBBBBBBBBBBBBBBB",
            "SYNTHETICPUTTYBODYLINE03CCCCCCCCCCCCCCCCCCCC",
            "SYNTHETICPUTTYBODYLINE04DDDDDDDDDDDDDDDDDDDD",
        ]
        putty_lines = [
            "PuTTY-User-Key-File-2: ssh-rsa",
            "Encryption: none",
            "Comment: rsa-key-test",
            "Public-Lines: 1",
            "AAAAB3NzaC1yc2EAAAABJQAAAQEAsyntheticpublic",
            f"Private-Lines: {len(secret_lines)}",
            *secret_lines,
            "Private-MAC: 0123456789abcdef0123456789abcdef01234567",
        ]
        numbered = "\n".join(f"{idx}|{line}" for idx, line in enumerate(putty_lines, start=1))
        raw_payload = json.dumps({
            "content": numbered,
            "total_lines": len(putty_lines),
            "file_size": len(numbered),
            "is_binary": False,
            "is_image": False,
        })

        # 1. _serialize_tool_call
        tc = SimpleNamespace(
            id="call-putty-1", type="function",
            function=SimpleNamespace(name="read_file", arguments=raw_payload),
        )
        exported_tc = json.dumps(mod._serialize_tool_call(tc))
        assert not [s for s in secret_lines if s in exported_tc]
        assert "[REDACTED" in exported_tc

        # 2. on_pre_tool_call
        child_starts = []
        root = MagicMock()
        root.start_observation.side_effect = lambda **kw: child_starts.append(kw) or MagicMock()
        client = MagicMock()
        client.create_trace_id.return_value = "trace-putty"
        client.start_observation.return_value = root
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)

        mod.on_pre_llm_request(
            task_id="t-putty", session_id="s-putty", turn_id="turn-putty", api_call_count=1,
            messages=[{"role": "user", "content": "check putty"}], model="m",
        )
        child_starts.clear()
        mod.on_pre_tool_call(
            task_id="t-putty", session_id="s-putty", turn_id="turn-putty",
            tool_name="read_file", args={"payload": raw_payload}, tool_call_id="call-putty-pre",
        )
        exported_pre = json.dumps(child_starts[-1]["input"])
        assert not [s for s in secret_lines if s in exported_pre]
        assert "[REDACTED" in exported_pre

        # 3. on_subagent_stop
        sub_updates = []
        sub_obs = MagicMock()
        sub_obs.update.side_effect = lambda **kw: sub_updates.append(kw)
        state = mod._TRACE_STATE[mod._trace_key("t-putty", "s-putty", turn_id="turn-putty")]
        state.subagents["child-putty"] = sub_obs
        mod.on_subagent_stop(
            parent_turn_id="turn-putty", child_session_id="child-putty",
            child_role="worker", child_summary="done",
            tool_call_history=[{"name": "read_file", "arguments": raw_payload}],
        )
        exported_sub = json.dumps(sub_updates[0]["metadata"]["tool_calls"])
        assert not [s for s in secret_lines if s in exported_sub]
        assert "[REDACTED" in exported_sub

        # 4. on_post_tool_call
        ended = {}
        monkeypatch.setattr(mod, "_end_observation", lambda o, **kw: ended.update(kw))
        state.tools["call-putty-post"] = object()
        mod.on_post_tool_call(
            tool_name="read_file", args={"path": "id.ppk"}, result=raw_payload,
            task_id="t-putty", session_id="s-putty", turn_id="turn-putty",
            tool_call_id="call-putty-post",
        )
        exported_post = json.dumps(ended["output"])
        assert not [s for s in secret_lines if s in exported_post]
        assert "[REDACTED" in exported_post

        # Full capture mode preserves the raw lines without redacting
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        full_post = json.dumps(mod._capture_content(raw_payload, tool_result_of=("read_file", {"path": "id.ppk"})))
        assert secret_lines[0] in full_post

    def test_sanitized_mode_argv_eq_flags_preserve_benign_and_mask_secret_flags(self, monkeypatch):
        """_is_secret_argv_eq_flag must not trigger line-start config-file regexes on benign flags
        like --max-tokens=4096 while still redacting true secret --flag=value arguments."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        benign_argv = [
            "tool",
            "--max-tokens=4096",
            "--token-count=100",
            "--password-policy=strict",
            "--secret-name=prod-db",
            "--api-key-id=key_123",
            "--auth-mode=oauth",
            "--password-stdin=true",
            "--token-type=bearer",
            "--token-budget=2000",
            "--max-password-age=90",
            "--cache_key=users",
            "--sort_key=name",
            "--MAX_TOKENS=4096",
        ]
        assert mod._safe_value(benign_argv) == benign_argv

        # Benign --flag=value still masks URL credentials or opaque secrets in its value
        benign_with_cred = mod._safe_value([
            "tool",
            "--password-policy=https://alice:hunter2@example.com/p",
            "--cookie=session=supersecret8",
        ])
        assert "hunter2" not in benign_with_cred[1]
        assert benign_with_cred[1].startswith("--password-policy=https://")
        assert "supersecret8" not in benign_with_cred[2]

        secret_argv = [
            "tool",
            "--token=supersecret1",
            "--api-key=supersecret2",
            "--password=supersecret3",
            "--secret=supersecret4",
            "--auth-token=supersecret5",
            "--bearer=supersecret6",
            "--client-secret=supersecret7",
        ]
        out = mod._safe_value(secret_argv)
        assert out[0] == "tool"
        for idx, item in enumerate(out[1:], start=1):
            flag = secret_argv[idx].partition("=")[0]
            assert item == f"{flag}=[REDACTED]", f"expected {flag}=[REDACTED], got {item!r}"

    def test_sanitized_mode_redacts_structured_secrets_in_anthropic_and_bedrock_tool_blocks(self, monkeypatch):
        """_serialize_message must parse JSON strings inside Anthropic tool_use/tool_result and
        Bedrock toolUse/toolResult blocks in sanitized mode while leaving plain text and full mode intact."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        s_anth_use = "anth-use-secret-9911"
        s_anth_res = "anth-res-secret-9922"
        s_anth_list = "anth-list-secret-9933"
        s_bed_use = "bed-use-secret-9944"
        s_bed_res = "bed-res-secret-9955"
        plain_json = json.dumps({"note": "keep-plain-json"})

        messages = [
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": plain_json},
                    {"type": "tool_use", "id": "tu_1", "name": "call_api",
                     "input": {"payload": json.dumps({"credentials": [s_anth_use]})}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_1",
                     "content": json.dumps({"token": [s_anth_res]})},
                    {"type": "tool_result", "tool_use_id": "tu_2",
                     "content": [{"type": "text", "text": json.dumps({"api_key": [s_anth_list]})}]},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"toolUse": {"toolUseId": "bu_1", "name": "call_api",
                                 "input": {"payload": json.dumps({"credentials": [s_bed_use]})}}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"toolResult": {"toolUseId": "bu_1",
                                    "content": [{"text": json.dumps({"token": [s_bed_res]})}]}},
                ],
            },
        ]
        serialized = mod._serialize_messages(messages)
        exported = json.dumps(serialized)
        for leaked_candidate in (s_anth_use, s_anth_res, s_anth_list, s_bed_use, s_bed_res):
            assert leaked_candidate not in exported, f"leaked {leaked_candidate}"
        # Plain assistant text block stays an unparsed string (not parsed as JSON dict)
        assert serialized[0]["content"][0]["text"] == plain_json
        assert serialized[0]["content"][1]["input"]["payload"]["credentials"] == "[REDACTED]"
        assert serialized[1]["content"][0]["content"]["token"] == "[REDACTED]"
        assert serialized[1]["content"][1]["content"][0]["text"]["api_key"] == "[REDACTED]"
        assert serialized[2]["content"][0]["toolUse"]["input"]["payload"]["credentials"] == "[REDACTED]"
        assert serialized[3]["content"][0]["toolResult"]["content"][0]["text"]["token"] == "[REDACTED]"

        # Full capture mode preserves raw JSON strings
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "full")
        full_serialized = mod._serialize_messages(messages)
        assert isinstance(full_serialized[1]["content"][0]["content"], str)
        assert s_anth_res in full_serialized[1]["content"][0]["content"]

    def test_sanitized_mode_scrub_split_key_preserves_secret_key_masking_for_non_string_values(self, monkeypatch):
        """Renaming a secret-named dict key inside an active BEGIN..END span (including #2 collision
        suffixes) must still mask its non-string and container values without leaking or stranding active state."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        pem_lines, _, _, _ = self._synthetic_private_key_blocks()
        payload = {
            "a": pem_lines[0],
            "b": pem_lines[1],
            "api_key": 222222222,
            "credentials": [333333333, pem_lines[-1]],
            "after": "keep-after-split",
        }
        out = mod._safe_value(payload)
        exported = json.dumps(out)
        assert "222222222" not in exported
        assert "333333333" not in exported
        assert out["after"] == "keep-after-split"

    def test_sanitized_mode_anthropic_bedrock_split_private_keys_and_structured_secrets(self, monkeypatch):
        """Split BEGIN..END private keys inside or crossing Anthropic/Bedrock tool content blocks
        must NOT corrupt nested JSON strings or disable post-scrub JSON parsing for structured secrets,
        while keeping plain text blocks unparsed."""
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "sanitized")

        pem_lines, pem_body, _, _ = self._synthetic_private_key_blocks()
        plain_json = json.dumps({"keep_text": "unparsed"})

        # 1) Single-block mismatched-depth split private key + structured secret inside Anthropic tool_result
        s_single_anth = "single-anth-cred-8811"
        single_anth_msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": plain_json},
                {
                    "type": "tool_result",
                    "tool_use_id": "tu_single",
                    "content": json.dumps({
                        "head": pem_lines[0],
                        "nested": [pem_lines[1], pem_lines[2], pem_lines[-1]],
                        "credentials": {"blob": s_single_anth},
                    }),
                },
            ],
        }
        out_single_anth = mod._serialize_message(single_anth_msg)
        exp_single_anth = json.dumps(out_single_anth)
        assert not [b for b in pem_body if b in exp_single_anth]
        assert s_single_anth not in exp_single_anth
        assert out_single_anth["content"][0]["text"] == plain_json
        assert out_single_anth["content"][1]["content"]["credentials"] == "[REDACTED]"

        # 2) Cross-block split private key from earlier text block into Anthropic tool_result
        # (renames tool_result's 'type' key during scrub; pre-recorded tool_flags must keep parsing enabled)
        s_cross_anth = "cross-anth-cred-8822"
        s_cross_anth_inner = "cross-anth-inner-8823"
        cross_anth_msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": pem_lines[0]},
                {
                    "type": "tool_result",
                    "tool_use_id": "tu_cross",
                    "content": json.dumps({
                        "mid": pem_lines[1],
                        "api_key": 999888777,
                        "tail": pem_lines[-1],
                        "credentials": {"blob": s_cross_anth},
                        "extra": json.dumps({"token": [s_cross_anth_inner]}),
                    }),
                },
                {"type": "text", "text": plain_json},
            ],
        }
        out_cross_anth = mod._serialize_message(cross_anth_msg)
        exp_cross_anth = json.dumps(out_cross_anth)
        assert not [b for b in pem_body if b in exp_cross_anth]
        assert "999888777" not in exp_cross_anth
        assert s_cross_anth not in exp_cross_anth
        assert s_cross_anth_inner not in exp_cross_anth
        assert out_cross_anth["content"][2]["text"] == plain_json

        # 3) Cross-block split private key into Bedrock toolResult with nested JSON string after END
        s_cross_bed = "cross-bed-cred-8833"
        cross_bed_msg = {
            "role": "user",
            "content": [
                {"text": pem_lines[0]},
                {
                    "toolResult": {
                        "toolUseId": "bu_cross",
                        "content": [{
                            "text": json.dumps({
                                "mid": pem_lines[1],
                                "tail": pem_lines[-1],
                                "credentials": {"blob": s_cross_bed},
                            }),
                        }],
                    },
                },
                {"text": plain_json},
            ],
        }
        out_cross_bed = mod._serialize_message(cross_bed_msg)
        exp_cross_bed = json.dumps(out_cross_bed)
        assert not [b for b in pem_body if b in exp_cross_bed]
        assert s_cross_bed not in exp_cross_bed
        assert out_cross_bed["content"][2]["text"] == plain_json


# ---------------------------------------------------------------------------
# api_request_error hook
# ---------------------------------------------------------------------------

class TestApiRequestErrorHook:
    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _seed_state(self, mod, task_key, gen_key="1"):
        class _Gen:
            def __init__(self):
                self.updates = []
                self.ended = False
            def update(self, **kw):
                self.updates.append(kw)
            def end(self, **kw):
                self.ended = True

        class _Root:
            def __init__(self):
                self.ended = False
            def update(self, **kw): pass
            def end(self, **kw): self.ended = True
            def set_trace_io(self, **kw): pass

        gen = _Gen()
        root = _Root()
        state = mod.TraceState(trace_id="t", root_span=root)
        state.generations[gen_key] = gen
        mod._TRACE_STATE[task_key] = state
        return gen, root

    def test_retryable_error_closes_generation_keeps_turn(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        mod._TRACE_STATE.clear()
        turn_id = "s:t:turn1"
        task_key = mod._trace_key("t", "s", turn_id=turn_id)
        gen, root = self._seed_state(mod, task_key)

        mod.on_api_request_error(
            task_id="t", session_id="s", api_call_count=1,
            turn_id=turn_id,
            status_code=429, retryable=True, retry_count=1, max_retries=3,
            error={"type": "RateLimitError", "message": "slow down"},
        )

        assert gen.ended is True
        assert any(u.get("level") == "ERROR" for u in gen.updates)
        # error metadata landed
        meta = [u["metadata"] for u in gen.updates if "metadata" in u]
        assert meta and meta[0]["status_code"] == 429
        # turn stays open for the retry
        assert task_key in mod._TRACE_STATE
        assert root.ended is False

    def test_terminal_error_finishes_turn(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setattr(mod, "_get_langfuse", lambda: type("C", (), {"flush": lambda self: None})())
        mod._TRACE_STATE.clear()
        turn_id = "s:t:turn2"
        task_key = mod._trace_key("t", "s", turn_id=turn_id)
        gen, root = self._seed_state(mod, task_key)

        mod.on_api_request_error(
            task_id="t", session_id="s", api_call_count=1,
            turn_id=turn_id,
            status_code=401, retryable=False,
            error={"type": "AuthenticationError", "message": "bad key"},
        )

        assert gen.ended is True
        assert task_key not in mod._TRACE_STATE
        assert root.ended is True

    def test_error_hook_noops_without_state(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        mod._TRACE_STATE.clear()
        # Must not raise
        mod.on_api_request_error(
            task_id="t", session_id="s", api_call_count=1,
            error={"type": "X", "message": "y"}, retryable=False,
        )

    def test_error_message_respects_capture_mode(self, monkeypatch):
        mod = self._fresh_plugin()
        monkeypatch.setenv("HERMES_LANGFUSE_CAPTURE", "metadata")
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        mod._TRACE_STATE.clear()
        turn_id = "s:t:turn3"
        task_key = mod._trace_key("t", "s", turn_id=turn_id)
        gen, _root = self._seed_state(mod, task_key)

        mod.on_api_request_error(
            task_id="t", session_id="s", api_call_count=1, turn_id=turn_id,
            retryable=True,
            error={"type": "APIError", "message": "secret prompt echo sk-abc"},
        )
        meta = next(u["metadata"] for u in gen.updates if "metadata" in u)
        assert isinstance(meta["error_message"], dict)
        assert meta["error_message"]["omitted"] is True

    def test_unanswered_calls_close_as_error_at_turn_end(self, monkeypatch):
        """#81731: a generation/tool that never got its post hook used to close
        at level DEFAULT, indistinguishable from a successful call."""
        mod = self._fresh_plugin()
        client = type("_Client", (), {"flush": lambda self: None})()
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        mod._TRACE_STATE.clear()
        task_key = mod._trace_key("s", "s", turn_id="s:turn4")  # gateway shape: task_id == session_id
        gen, root = self._seed_state(mod, task_key)
        tool, _ = self._seed_state(mod, "unused")
        mod._TRACE_STATE[task_key].tools["call_1"] = tool

        # An interrupted turn never reaches post_llm_call; the session boundary closes it.
        mod.on_session_finalize(session_id="s", reason="session_boundary")

        assert root.ended and task_key not in mod._TRACE_STATE
        for obs in (gen, tool):
            assert obs.ended and any(u.get("level") == "ERROR" and u.get("status_message") for u in obs.updates)

    def test_superseded_attempt_closes_as_warning(self, monkeypatch):
        """#81731: a retry's pre_api_request supersedes an attempt that got no
        response; that attempt is marked WARNING, not closed silently."""
        mod = self._fresh_plugin()
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        monkeypatch.setattr(mod, "_start_child_observation", lambda *a, **k: object())
        mod._TRACE_STATE.clear()
        task_key = mod._trace_key("t", "s", turn_id="s:t:turn5")
        gen, _root = self._seed_state(mod, task_key)

        mod.on_pre_llm_request(task_id="t", session_id="s", turn_id="s:t:turn5", api_call_count=1)

        assert gen.ended and any(u.get("level") == "WARNING" for u in gen.updates)


# ---------------------------------------------------------------------------
# on_session_finalize hook
# ---------------------------------------------------------------------------

class TestSessionFinalizeHook:
    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _client(self, flushes):
        class _Client:
            def flush(self):
                flushes.append(1)
        return _Client()

    def _state(self, mod):
        class _Root:
            def __init__(self):
                self.ended = False
            def update(self, **kw): pass
            def end(self, **kw): self.ended = True
            def set_trace_io(self, **kw): pass
        root = _Root()
        return mod.TraceState(trace_id="t", root_span=root), root

    def test_finalize_closes_matching_session_traces(self, monkeypatch):
        mod = self._fresh_plugin()
        flushes = []
        client = self._client(flushes)
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        mod._TRACE_STATE.clear()

        s1, r1 = self._state(mod)
        s2, r2 = self._state(mod)
        mod._TRACE_STATE["session:sess-a:turn:1"] = s1
        mod._TRACE_STATE["session:sess-b:turn:1"] = s2

        mod.on_session_finalize(session_id="sess-a")

        assert "session:sess-a:turn:1" not in mod._TRACE_STATE
        assert "session:sess-b:turn:1" in mod._TRACE_STATE
        assert r1.ended is True
        assert r2.ended is False
        assert not flushes  # session rotation must not wait for network export

    def test_finalize_without_session_closes_all(self, monkeypatch):
        mod = self._fresh_plugin()
        flushes = []
        client = self._client(flushes)
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        mod._TRACE_STATE.clear()

        s1, r1 = self._state(mod)
        mod._TRACE_STATE["session:sess-x:turn:1"] = s1
        mod.on_session_finalize()
        assert not mod._TRACE_STATE
        assert r1.ended is True

    def test_finalize_noop_when_client_never_initialized(self):
        mod = self._fresh_plugin()
        mod._TRACE_STATE.clear()
        # _LANGFUSE_CLIENT is None on a fresh module; must not raise or init.
        mod.on_session_finalize(session_id="whatever")

    def test_finalize_shuts_down_client_on_process_exit(self, monkeypatch):
        """reason="shutdown" must call client.shutdown() while the interpreter
        is alive, so the SDK's own atexit handler (which runs during
        interpreter finalization, after opentelemetry.trace.Span is torn
        down) becomes a no-op instead of raising the "isinstance() arg 2
        must be a type" TypeError on quit."""
        mod = self._fresh_plugin()
        events = []

        class _Client:
            def flush(self):
                events.append("flush")

            def shutdown(self):
                events.append("shutdown")

        client = _Client()
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        mod._TRACE_STATE.clear()

        mod.on_session_finalize(session_id="sess-a", reason="shutdown")
        assert "shutdown" in events
        assert events.index("flush") < events.index("shutdown")

    def test_finalize_keeps_client_alive_on_session_rotation(self, monkeypatch):
        """/new, /reset, and gateway session expiry finalize the session but
        the process lives on — the cached client must NOT be shut down or
        later sessions silently stop exporting."""
        mod = self._fresh_plugin()
        events = []

        class _Client:
            def flush(self):
                events.append("flush")

            def shutdown(self):
                events.append("shutdown")

        client = _Client()
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        mod._TRACE_STATE.clear()

        for reason in ("session_boundary", "new_session", "session_expired", ""):
            mod.on_session_finalize(session_id="sess-a", reason=reason)
        assert "shutdown" not in events
        assert "flush" not in events

    @pytest.mark.parametrize("boundary", ["success", "error", "session"])
    def test_live_boundary_returns_while_flush_is_blocked(self, monkeypatch, boundary):
        """#87468: client.flush() waits on the network; a hung backend must not
        hold up a finished turn (cron watchdog then discards the real output).
        Live boundaries end spans and return; the SDK exporter delivers."""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        mod = self._fresh_plugin()
        release = threading.Event()

        class _Obs:
            def update(self, **kw): pass
            def end(self, **kw): pass

        class _Client:
            def flush(self):
                release.wait(10)

        client = _Client()
        monkeypatch.setattr(mod, "_LANGFUSE_CLIENT", client)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        mod._TRACE_STATE.clear()
        key = mod._trace_key("", "live", turn_id="turn")
        mod._TRACE_STATE[key] = mod.TraceState(trace_id="t", root_span=_Obs(),
                                               generations={"1": _Obs()})
        finish = {
            "success": lambda: mod.on_post_llm_call(session_id="live", turn_id="turn", api_call_count=1,
                                                    assistant_response="done"),
            "error": lambda: mod.on_api_request_error(session_id="live", turn_id="turn", api_call_count=1,
                                                      retryable=False, error={"type": "APIError"}),
            "session": lambda: mod.on_session_finalize(session_id="live", reason="session_boundary"),
        }[boundary]
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(finish)
            try:
                future.result(timeout=2)
                assert key not in mod._TRACE_STATE
            finally:
                release.set()


# ---------------------------------------------------------------------------
# Subagent tracing: delegated children as spans under the parent turn
# ---------------------------------------------------------------------------

class TestSubagentTracing:
    """``tools/delegate_tool.py`` emits subagent_start/subagent_stop. The
    payloads carry ``parent_turn_id`` but no ``task_id``, so the parent trace
    must be resolved by turn id rather than by rebuilding the scope key."""

    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _state(self, mod, monkeypatch, key, spans):
        class _Obs:
            def __init__(self, kw):
                self.kw = kw
                self.ended = False
                self.updates = {}

            def update(self, **kw):
                self.updates.update(kw)

            def end(self, **kw):
                self.ended = True

        class _Root:
            def start_observation(self, **kw):
                obs = _Obs(kw)
                spans.append(obs)
                return obs

        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        state = mod.TraceState(trace_id="trace-1", root_span=_Root())
        monkeypatch.setitem(mod._TRACE_STATE, key, state)
        return state

    def test_start_attaches_span_despite_task_scoped_key(self, monkeypatch):
        mod = self._fresh_plugin()
        spans = []
        # Key minted by the LLM hooks with a task id — a naive rebuild from
        # session_id alone would not match this.
        state = self._state(mod, monkeypatch, "task:task-9:turn:turn-7", spans)

        mod.on_subagent_start(
            parent_session_id="sess-1",
            parent_turn_id="turn-7",
            child_session_id="child-sess-1",
            child_subagent_id="sub-1",
            child_role="researcher",
            child_goal="find the thing",
        )

        assert len(spans) == 1
        assert spans[0].kw["name"] == "Subagent: researcher"
        assert spans[0].kw["metadata"]["child_subagent_id"] == "sub-1"
        assert "child-sess-1" in state.subagents

    def test_stop_ends_span_and_records_outcome(self, monkeypatch):
        mod = self._fresh_plugin()
        spans = []
        state = self._state(mod, monkeypatch, "task:task-9:turn:turn-7", spans)

        mod.on_subagent_start(
            parent_session_id="sess-1", parent_turn_id="turn-7",
            child_session_id="child-sess-1", child_role="researcher",
            child_goal="find the thing",
        )
        mod.on_subagent_stop(
            parent_session_id="sess-1", parent_turn_id="turn-7",
            child_session_id="child-sess-1", child_role="researcher",
            child_summary="found it", child_status="ok",
            tool_call_history=[{"name": "read_file"}, {"name": "grep"}],
            duration_ms=1234,
        )

        assert spans[0].ended is True
        assert spans[0].updates["metadata"]["status"] == "ok"
        assert spans[0].updates["metadata"]["tool_call_count"] == 2
        assert spans[0].updates["metadata"]["duration_ms"] == 1234
        # Popped so a repeated stop cannot double-end the span.
        assert not state.subagents

    def test_unknown_turn_is_a_noop(self, monkeypatch):
        mod = self._fresh_plugin()
        spans = []
        self._state(mod, monkeypatch, "task:task-9:turn:turn-7", spans)

        mod.on_subagent_start(
            parent_turn_id="turn-does-not-exist",
            child_session_id="child-sess-1", child_role="researcher",
        )
        mod.on_subagent_stop(
            parent_turn_id="turn-does-not-exist",
            child_session_id="child-sess-1",
        )

        assert spans == []

    def test_start_without_child_session_is_a_noop(self, monkeypatch):
        mod = self._fresh_plugin()
        spans = []
        self._state(mod, monkeypatch, "task:task-9:turn:turn-7", spans)

        # subagent_stop keys on child_session_id, so a start without one could
        # never be matched and must not open an unclosable span.
        mod.on_subagent_start(
            parent_turn_id="turn-7", child_session_id=None, child_role="researcher",
        )

        assert spans == []


# ---------------------------------------------------------------------------
# MoA fan-out: one generation per advisor, priced at the advisor's own model
# ---------------------------------------------------------------------------

class TestMoAReferenceGenerations:
    """MoA returns only the aggregator's response, so without per-advisor
    generations the whole fan-out collapses into one line priced at the
    aggregator's model. Advisors routinely run on a different provider."""

    def _fresh_plugin(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _state(self, mod, monkeypatch, gens):
        class _Obs:
            def __init__(self, kw):
                self.kw = kw
                self.updates = {}
                self.ended = False

            def update(self, **kw):
                self.updates.update(kw)

            def end(self, **kw):
                self.ended = True

        class _Root:
            def start_observation(self, **kw):
                obs = _Obs(kw)
                gens.append(obs)
                return obs

        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        return mod.TraceState(trace_id="t", root_span=_Root())

    def _refs(self):
        return [
            {
                "label": "anthropic:claude-sonnet-4-6",
                "model": "claude-sonnet-4-6",
                "provider": "anthropic",
                "usage": {"input_tokens": 100, "output_tokens": 50},
                "cost_usd": 0.001,
                "cost_status": "ok",
                "cost_source": "pricing_table",
            },
            {
                "label": "openai:gpt-5",
                "model": "gpt-5",
                "provider": "openai",
                "usage": {"input_tokens": 80, "output_tokens": 40, "reasoning_tokens": 10},
                "cost_usd": 0.002,
            },
        ]

    def test_one_generation_per_advisor_with_own_model_and_cost(self, monkeypatch):
        mod = self._fresh_plugin()
        gens = []
        state = self._state(mod, monkeypatch, gens)

        mod._emit_moa_reference_generations(state, client=object(), references=self._refs())

        assert len(gens) == 2
        assert gens[0].kw["model"] == "claude-sonnet-4-6"
        assert gens[1].kw["model"] == "gpt-5"
        # Each advisor's dollars, not the aggregator's rate applied to all.
        assert gens[0].updates["cost_details"]["total"] == pytest.approx(0.001)
        assert gens[1].updates["cost_details"]["total"] == pytest.approx(0.002)
        assert gens[0].updates["usage_details"] == {"input": 100, "output": 50}
        # Reasoning is a subset of output, split out so the buckets still sum to 120.
        assert gens[1].updates["usage_details"] == {"input": 80, "output": 30, "output_reasoning_tokens": 10}
        assert all(g.ended for g in gens)

    def test_repeat_emit_is_deduped_within_a_turn(self, monkeypatch):
        mod = self._fresh_plugin()
        gens = []
        state = self._state(mod, monkeypatch, gens)

        # The MoA client holds its last fan-out until the next one, so a
        # tool-loop turn delivers the same references on every API call.
        refs = self._refs()
        mod._emit_moa_reference_generations(state, client=object(), references=refs)
        mod._emit_moa_reference_generations(state, client=object(), references=refs)
        mod._emit_moa_reference_generations(state, client=object(), references=list(refs))

        assert len(gens) == 2

    def test_a_new_fanout_emits_again(self, monkeypatch):
        mod = self._fresh_plugin()
        gens = []
        state = self._state(mod, monkeypatch, gens)

        mod._emit_moa_reference_generations(state, client=object(), references=self._refs())
        second = self._refs()
        second[0]["usage"]["output_tokens"] = 999
        mod._emit_moa_reference_generations(state, client=object(), references=second)

        assert len(gens) == 4

    def test_non_moa_turn_emits_nothing(self, monkeypatch):
        mod = self._fresh_plugin()
        gens = []
        state = self._state(mod, monkeypatch, gens)

        for value in (None, [], "not-a-list", [None, "junk"]):
            mod._emit_moa_reference_generations(state, client=object(), references=value)

        assert gens == []

class TestAtexitFinalization(TestTurnTraceIsolation):
    """Short-lived processes (kanban workers, `hermes chat -q`, cron) can exit
    with tool calls still queued — the root span never ends and the backend
    shows an anonymous trace (no name/session/metadata). _finalize_all_traces
    (registered atexit after client construction) must end every open root."""

    def test_finalize_all_ends_open_roots_and_clears_state(self, monkeypatch):
        mod = self._fresh_plugin()
        started: list = []
        ended: list = []
        client = self._fake_client(started)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: client)
        monkeypatch.setattr(
            mod, "_end_observation", lambda obs, **k: ended.append(obs)
        )
        mod._TRACE_STATE.clear()

        # Three worker-style turns that never finalize (tool calls pending).
        for n in range(3):
            self._run_turn(mod, session=f"worker-{n}", turn_n=0, finalize=False)
        assert len(mod._TRACE_STATE) == 3

        root_ends: list = []
        for state in mod._TRACE_STATE.values():
            real_end = state.root_span.end
            state.root_span.end = lambda *a, _r=real_end, **k: root_ends.append(1)

        mod._finalize_all_traces()

        assert len(root_ends) == 3, "every open root span must be ended"
        assert mod._TRACE_STATE == {}, "state must be drained"
        # Idempotent: a second call (SDK/atexit re-entry) is a no-op.
        mod._finalize_all_traces()
        assert len(root_ends) == 3

    def test_atexit_hook_is_registered_on_client_init(self, monkeypatch):
        mod = self._fresh_plugin()
        registered: list = []
        import atexit as _atexit

        monkeypatch.setattr(mod, "Langfuse", lambda **kw: object())
        monkeypatch.setattr(
            _atexit, "register", lambda fn, *a, **k: registered.append(fn)
        )
        monkeypatch.setenv("HERMES_LANGFUSE_PUBLIC_KEY", "pk-lf-0123456789abcdef")
        monkeypatch.setenv("HERMES_LANGFUSE_SECRET_KEY", "sk-lf-0123456789abcdef")
        mod._LANGFUSE_CLIENT = None

        assert mod._get_langfuse() is not None
        assert mod._finalize_all_traces in registered

    def test_finalize_flushes_every_profile_without_an_ambient_scope(self, monkeypatch, tmp_path):
        """Multiplex gateway: every turn ran inside a profile scope (home override + secret scope),
        so only the per-home slots hold clients and the launch slot stays empty. atexit has no
        scope, and a credential read there raises UnscopedSecretError. The finalizer must not read
        credentials at all — it ends the open roots and flushes each settled client, so neither
        profile loses its pending traces."""
        from agent import secret_scope
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        mod = self._fresh_plugin()
        monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", True)
        monkeypatch.setattr(mod, "_end_observation", lambda obs, **k: None)
        mod._LANGFUSE_CLIENT = None
        mod._TRACE_STATE.clear()
        mod._LANGFUSE_CLIENT_BY_HOME.clear()

        flushed: list = []
        fake_client = self._fake_client

        def _sdk(**kw):
            client = fake_client([])
            client.flush = lambda pk=kw["public_key"]: flushed.append(pk)
            return client

        monkeypatch.setattr(mod, "Langfuse", _sdk)

        for profile in ("alpha", "beta"):
            home = tmp_path / profile
            home.mkdir()
            home_token = set_hermes_home_override(home)
            scope_token = secret_scope.set_secret_scope({
                "HERMES_LANGFUSE_PUBLIC_KEY": f"pk-lf-{profile}-0123456789",
                "HERMES_LANGFUSE_SECRET_KEY": f"sk-lf-{profile}-0123456789",
            })
            try:
                self._run_turn(mod, session=f"{profile}-turn", turn_n=0, finalize=False)
            finally:
                secret_scope.reset_secret_scope(scope_token)
                reset_hermes_home_override(home_token)

        assert len(mod._TRACE_STATE) == 2 and len(mod._LANGFUSE_CLIENT_BY_HOME) == 2
        assert mod._LANGFUSE_CLIENT is None and secret_scope.current_secret_scope() is None

        mod._finalize_all_traces()  # no scope: must not raise, must not build a client

        assert sorted(flushed) == ["pk-lf-alpha-0123456789", "pk-lf-beta-0123456789"]
        assert mod._TRACE_STATE == {} and mod._LANGFUSE_CLIENT is None


class TestSystemPromptInGenerationInput:
    """The generation input must carry the system prompt even for providers
    that move it out of ``messages``: Anthropic Messages (``system`` kwarg)
    and the Responses/Codex API (``instructions``).  Hermes forwards it to
    hooks as ``system_prompt``; the plugin prepends a ``role: system`` entry.

    Regression for the trace gap discussed in PR #32175 (Anthropic) and its
    Codex sibling: without this, hosted traces show conversations without the
    agent's instructions, skills, and memory."""

    def _make_mod(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _capture_generation(self, mod, monkeypatch):
        """Route on_pre_llm_request into a seeded TraceState and record the
        generation observation kwargs."""
        captured = {}
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        state = mod.TraceState(trace_id="t", root_span=None)
        task_key = mod._trace_key("task-1", "sess-1")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

        def fake_child(state_, **kw):
            captured["input"] = kw.get("input_value")
            captured["metadata"] = kw.get("metadata")
            return object()

        monkeypatch.setattr(mod, "_start_child_observation", fake_child)
        return captured

    def _fire(self, mod, *, request_messages, system_prompt=None):
        kwargs = dict(
            task_id="task-1",
            session_id="sess-1",
            model="m",
            provider="p",
            api_mode="codex_responses",
            api_call_count=1,
            request_messages=request_messages,
        )
        if system_prompt is not None:
            kwargs["system_prompt"] = system_prompt
        mod.on_pre_llm_request(**kwargs)


    def test_anthropic_block_list_flattened(self, monkeypatch):
        """Anthropic OAuth mode sends ``system`` as content blocks (with
        cache_control); the trace should carry the readable text."""
        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        blocks = [
            {"type": "text", "text": "part one", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "part two"},
        ]
        self._fire(
            mod,
            request_messages=[{"role": "user", "content": "hi"}],
            system_prompt=blocks,
        )
        first = captured["input"][0]
        assert first["role"] == "system"
        assert "part one" in first["content"]
        assert "part two" in first["content"]


    def test_base_url_credentials_stripped_from_generation_metadata(self, monkeypatch):
        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        mod.on_pre_llm_request(task_id="task-1", session_id="sess-1", api_call_count=1, request_messages=[],
                               base_url="https://user:s3cr3tpass@proxy.example/v1?api_key=abcdef123456&region=us")
        assert captured["metadata"]["base_url"] == "https://***:***@proxy.example/v1?api_key=***&region=us"

    def test_absent_system_prompt_keeps_previous_shape(self, monkeypatch):
        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        self._fire(mod, request_messages=[{"role": "user", "content": "hi"}])
        assert captured["input"][0]["role"] == "user"
        assert "system_prompt_chars" not in (captured["metadata"] or {})

    def test_system_survives_serialization_window(self, monkeypatch):
        """_serialize_messages keeps only the last 12 messages; the system
        prompt must be prepended after windowing so long conversations
        never drop it."""
        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        many = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
            for i in range(30)
        ]
        self._fire(mod, request_messages=many, system_prompt="SYS")
        assert captured["input"][0]["role"] == "system"
        assert captured["input"][0]["content"] == "SYS"


class TestSystemPromptCrossesHookBoundary:
    """End-to-end across the hook seam with real transport-built kwargs —
    the regression coverage PR #32175's review asked for: verify the
    provider-specific request shape (Anthropic ``system`` kwarg, Codex
    ``instructions``) actually reaches the Langfuse generation input, with
    no Hermes internals mocked (only the Langfuse client is faked)."""

    def _make_mod(self):
        sys.modules.pop("langfuse_plugin", None)
        return importlib.import_module("langfuse_plugin")

    def _capture_generation(self, mod, monkeypatch):
        captured = {}
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        state = mod.TraceState(trace_id="t", root_span=None)
        task_key = mod._trace_key("task-1", "sess-1")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)

        def fake_child(state_, **kw):
            captured["input"] = kw.get("input_value")
            return object()

        monkeypatch.setattr(mod, "_start_child_observation", fake_child)
        return captured

    def _derive_and_fire(self, mod, api_kwargs, api_messages):
        """Mirror agent/conversation_loop.py's pre_api_request emission:
        derive request_messages exactly the way the loop does, derive
        system_prompt via the loop's helper, and invoke the plugin hook."""
        from agent.conversation_loop import _system_prompt_for_hooks

        request_messages = api_kwargs.get("messages")
        if not isinstance(request_messages, list):
            request_messages = api_kwargs.get("input")
        if not isinstance(request_messages, list):
            request_messages = api_messages
        mod.on_pre_llm_request(
            task_id="task-1",
            session_id="sess-1",
            model="m",
            provider="p",
            api_mode="x",
            api_call_count=1,
            request_messages=list(request_messages),
            system_prompt=_system_prompt_for_hooks(api_kwargs, request_messages),
        )

    def test_codex_instructions_reach_generation_input(self, monkeypatch):
        from agent.transports.codex import ResponsesApiTransport

        api_messages = [
            {"role": "system", "content": "SYS-CODEX"},
            {"role": "user", "content": "hi"},
        ]
        api_kwargs = ResponsesApiTransport().build_kwargs("gpt-x", api_messages, None)
        # Premise: the Responses API moves the system prompt out of the input.
        assert api_kwargs["instructions"] == "SYS-CODEX"
        assert all(i.get("role") != "system" for i in api_kwargs["input"] if isinstance(i, dict))

        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        self._derive_and_fire(mod, api_kwargs, api_messages)
        assert captured["input"][0]["role"] == "system"
        assert captured["input"][0]["content"] == "SYS-CODEX"

    def test_anthropic_system_kwarg_reaches_generation_input(self, monkeypatch):
        from agent.transports.anthropic import AnthropicTransport

        api_messages = [
            {"role": "system", "content": "SYS-ANTHROPIC"},
            {"role": "user", "content": "hi"},
        ]
        api_kwargs = AnthropicTransport().build_kwargs(
            "claude-x", api_messages, None, max_tokens=64
        )
        # Premise: the Messages API moves the system prompt to a kwarg.
        assert "system" in api_kwargs
        assert all(m.get("role") != "system" for m in api_kwargs["messages"])

        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        self._derive_and_fire(mod, api_kwargs, api_messages)
        assert captured["input"][0]["role"] == "system"
        assert "SYS-ANTHROPIC" in captured["input"][0]["content"]

    def test_bedrock_system_kwarg_reaches_generation_input(self, monkeypatch):
        from agent.transports.bedrock import BedrockTransport

        api_messages = [
            {"role": "system", "content": "SYS-BEDROCK"},
            {"role": "user", "content": "hi"},
        ]
        api_kwargs = BedrockTransport().build_kwargs(
            "anthropic.claude-x", api_messages, None, max_tokens=64
        )
        # Premise: Bedrock Converse moves system into a separate 'system' kwarg,
        # shaped as [{"text": ...}] blocks — no "type" key, unlike Anthropic.
        # (The transport may append extra blocks, e.g. cachePoint markers.)
        assert {"text": "SYS-BEDROCK"} in api_kwargs["system"]
        assert all(m.get("role") != "system" for m in api_kwargs["messages"])

        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        self._derive_and_fire(mod, api_kwargs, api_messages)
        assert captured["input"][0]["role"] == "system"
        assert "SYS-BEDROCK" in captured["input"][0]["content"]

    def test_chat_completions_shape_needs_no_fallback(self, monkeypatch):
        """When system stays in messages[0] (chat_completions), the helper
        returns it but the plugin must not duplicate the entry."""
        from agent.conversation_loop import _system_prompt_for_hooks

        api_kwargs = {
            "messages": [
                {"role": "system", "content": "SYS-CHAT"},
                {"role": "user", "content": "hi"},
            ]
        }
        sp = _system_prompt_for_hooks(api_kwargs, api_kwargs["messages"])
        assert sp == "SYS-CHAT"

        mod = self._make_mod()
        captured = self._capture_generation(mod, monkeypatch)
        self._derive_and_fire(mod, api_kwargs, api_kwargs["messages"])
        roles = [m["role"] for m in captured["input"]]
        assert roles.count("system") == 1
class TestFinishTraceUsesSetTraceIo:
    """Regression: the pinned SDK v4 has set_trace_io, not v3's update_trace.

    Calling the missing method once skipped root_span.end() (blank Input/Output
    columns, no CHAIN root); after that was guarded it still failed open on every
    turn, so traces shipped without trace-level input/output (hermes-agent#94710).
    """

    def test_finish_ends_root_and_calls_set_trace_io(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        roots: list = []

        class _Span:
            def __init__(self):
                self.ended = False
                self.updates = []
                self.trace_updates = []

            def update(self, **kw):
                self.updates.append(kw)

            def end(self, **kw):
                self.ended = True

            def set_trace_io(self, **kw):
                self.trace_updates.append(kw)

            def start_observation(self, **kw):
                return _Span()

            # Deliberately NO update_trace — mirrors the pinned SDK v4 LangfuseChain.

        class _RootCM:
            def __init__(self):
                self.span = _Span()
                roots.append(self.span)

            def __enter__(self):
                return self.span

            def __exit__(self, *exc):
                return False

        class _Client:
            def create_trace_id(self, seed=None):
                return f"trace::{seed}"

            def start_as_current_observation(self, **kw):
                return _RootCM()

            def start_observation(self, **kw):
                return _RootCM().__enter__()

            def flush(self):
                pass

        monkeypatch.setattr(mod, "_get_langfuse", lambda: _Client())
        monkeypatch.setattr(mod, "_end_observation", lambda *a, **k: None)
        mod._TRACE_STATE.clear()

        mod.on_pre_llm_request(
            task_id="t1",
            session_id="s1",
            model="m",
            provider="p",
            api_mode="chat",
            api_call_count=1,
            request_messages=[{"role": "user", "content": "hi"}],
            turn_id="turn-1",
        )
        mod.on_post_llm_call(
            task_id="t1",
            session_id="s1",
            model="m",
            provider="p",
            api_mode="chat",
            api_call_count=1,
            assistant_content_chars=12,
            assistant_tool_call_count=0,
            assistant_response="hello world!",
            turn_id="turn-1",
        )

        assert len(roots) == 1
        root = roots[0]
        assert root.ended is True
        assert any("input" in u for u in root.trace_updates)
        assert any(u.get("output", {}).get("role") == "assistant" for u in root.trace_updates)
        assert any(u.get("output", {}).get("role") == "assistant" for u in root.updates)
        assert mod._TRACE_STATE == {}

    def test_finish_still_ends_when_set_trace_io_raises(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")

        roots: list = []

        class _Span:
            def __init__(self):
                self.ended = False

            def update(self, **kw):
                pass

            def end(self, **kw):
                self.ended = True

            def set_trace_io(self, **kw):
                raise RuntimeError("simulated set_trace_io failure")

            def start_observation(self, **kw):
                return _Span()

        class _RootCM:
            def __init__(self):
                self.span = _Span()
                roots.append(self.span)

            def __enter__(self):
                return self.span

            def __exit__(self, *exc):
                return False

        class _Client:
            def create_trace_id(self, seed=None):
                return f"trace::{seed}"

            def start_as_current_observation(self, **kw):
                return _RootCM()

            def start_observation(self, **kw):
                return _RootCM().__enter__()

            def flush(self):
                pass

        monkeypatch.setattr(mod, "_get_langfuse", lambda: _Client())
        monkeypatch.setattr(mod, "_end_observation", lambda *a, **k: None)
        mod._TRACE_STATE.clear()

        mod.on_pre_llm_request(
            task_id="t1",
            session_id="s1",
            model="m",
            provider="p",
            api_mode="chat",
            api_call_count=1,
            request_messages=[{"role": "user", "content": "hi"}],
            turn_id="turn-1",
        )
        mod.on_post_llm_call(
            task_id="t1",
            session_id="s1",
            model="m",
            provider="p",
            api_mode="chat",
            api_call_count=1,
            assistant_content_chars=5,
            assistant_tool_call_count=0,
            assistant_response="done",
            turn_id="turn-1",
        )

        assert roots[0].ended is True
        assert mod._TRACE_STATE == {}

class TestCanonicalCostExport:
    """Both supported response paths must export the same complete cost."""

    @staticmethod
    def _response(input_tokens, output_tokens, cache_read=0, cache_write=0):
        cache_details = SimpleNamespace(
            cached_tokens=cache_read,
            cache_write_tokens=cache_write,
        )
        usage = SimpleNamespace(
            # Anthropic response shape.
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
            # OpenAI chat response shape used by the included-route case.
            prompt_tokens=input_tokens + cache_read + cache_write,
            completion_tokens=output_tokens,
            prompt_tokens_details=cache_details,
        )
        return SimpleNamespace(usage=usage)

    @staticmethod
    def _summary(input_tokens, output_tokens, cache_read=0, cache_write=0, request_count=1):
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "reasoning_tokens": 0,
            "request_count": request_count,
        }

    @staticmethod
    def _capture_summary_path(mod, monkeypatch, usage, *, provider, model, api_mode):
        monkeypatch.setattr(mod, "_get_langfuse", lambda: object())
        observation = object()
        state = mod.TraceState(trace_id="trace-cost", root_span=None)
        state.generations[mod._request_key(1)] = observation
        task_key = mod._trace_key("task-cost", "session-cost")
        monkeypatch.setitem(mod._TRACE_STATE, task_key, state)
        captured = {}

        def fake_end_observation(
            obs,
            *,
            output=None,
            metadata=None,
            usage_details=None,
            cost_details=None,
            **_,
        ):
            captured["usage_details"] = usage_details
            captured["cost_details"] = cost_details

        monkeypatch.setattr(mod, "_end_observation", fake_end_observation)
        mod.on_post_llm_call(
            task_id="task-cost",
            session_id="session-cost",
            api_call_count=1,
            model=model,
            provider=provider,
            api_mode=api_mode,
            response={"model": model},
            usage=usage,
        )
        return captured["usage_details"], captured["cost_details"]

    def _run_both_paths(
        self,
        mod,
        monkeypatch,
        usage,
        *,
        provider="anthropic",
        model="priced-model",
        api_mode="anthropic_messages",
    ):
        response_result = mod._usage_and_cost(
            self._response(
                usage["input_tokens"],
                usage["output_tokens"],
                usage.get("cache_read_tokens", 0),
                usage.get("cache_write_tokens", 0),
            ),
            provider=provider,
            api_mode=api_mode,
            model=model,
            base_url="",
        )
        summary_result = self._capture_summary_path(
            mod,
            monkeypatch,
            usage,
            provider=provider,
            model=model,
            api_mode=api_mode,
        )
        assert response_result[0] == summary_result[0]
        return response_result[1], summary_result[1]

    @pytest.mark.parametrize(
        ("cache_read", "cache_write", "expected_total"),
        [
            (0, 0, 0.00002),
            (2, 3, 0.0000255),
        ],
        ids=("no-cache", "cached"),
    )
    def test_known_costs_include_canonical_total_on_both_paths(
        self,
        monkeypatch,
        cache_read,
        cache_write,
        expected_total,
    ):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        import agent.usage_pricing as pricing

        entry = pricing.PricingEntry(
            input_cost_per_million=Decimal(1),
            output_cost_per_million=Decimal(2),
            cache_read_cost_per_million=Decimal("0.5"),
            cache_write_cost_per_million=Decimal("1.5"),
            source="custom_contract",
        )
        monkeypatch.setattr(pricing, "get_pricing_entry", lambda *_, **__: entry)
        usage = self._summary(10, 5, cache_read, cache_write)

        response_cost, summary_cost = self._run_both_paths(mod, monkeypatch, usage)
        expected = {
            "total": expected_total,
            "input": 0.00001,
            "output": 0.00001,
        }
        if cache_read:
            expected["cache_read_input_tokens"] = 0.000001
        if cache_write:
            expected["cache_creation_input_tokens"] = 0.0000045
        assert response_cost == pytest.approx(expected)
        assert summary_cost == pytest.approx(expected)

    def test_total_uses_request_cost_instead_of_component_sum(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        import agent.usage_pricing as pricing

        entry = pricing.PricingEntry(
            input_cost_per_million=Decimal(1),
            output_cost_per_million=Decimal(2),
            cache_read_cost_per_million=Decimal("0.5"),
            cache_write_cost_per_million=Decimal("1.5"),
            request_cost=Decimal("0.01"),
            source="provider_models_api",
        )
        monkeypatch.setattr(pricing, "get_pricing_entry", lambda *_, **__: entry)
        usage = self._summary(10, 5, cache_read=2, cache_write=3)

        response_cost, summary_cost = self._run_both_paths(mod, monkeypatch, usage)
        for cost_details in (response_cost, summary_cost):
            component_sum = sum(
                value for key, value in cost_details.items() if key != "total"
            )
            assert cost_details["total"] == pytest.approx(0.0100255)
            assert component_sum == pytest.approx(0.0000255)

    def test_request_only_price_still_exports_total(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        import agent.usage_pricing as pricing

        entry = pricing.PricingEntry(
            request_cost=Decimal("0.01"),
            source="provider_models_api",
        )
        monkeypatch.setattr(pricing, "get_pricing_entry", lambda *_, **__: entry)
        usage = self._summary(0, 0)

        response_cost, summary_cost = self._run_both_paths(mod, monkeypatch, usage)
        assert response_cost == {"total": 0.01}
        assert summary_cost == {"total": 0.01}

    def test_partial_cache_pricing_exports_no_costs(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        import agent.usage_pricing as pricing

        entry = pricing.PricingEntry(
            input_cost_per_million=Decimal(1),
            output_cost_per_million=Decimal(2),
            cache_read_cost_per_million=None,
            source="provider_models_api",
        )
        monkeypatch.setattr(pricing, "get_pricing_entry", lambda *_, **__: entry)
        usage = self._summary(10, 5, cache_read=2)

        response_cost, summary_cost = self._run_both_paths(mod, monkeypatch, usage)
        assert response_cost == {}
        assert summary_cost == {}

    def test_unknown_pricing_exports_no_costs(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        import agent.usage_pricing as pricing

        monkeypatch.setattr(pricing, "get_pricing_entry", lambda *_, **__: None)
        usage = self._summary(10, 5)

        response_cost, summary_cost = self._run_both_paths(mod, monkeypatch, usage)
        assert response_cost == {}
        assert summary_cost == {}

    def test_included_route_does_not_pin_total(self, monkeypatch):
        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        usage = self._summary(10, 5, cache_read=2)

        response_cost, summary_cost = self._run_both_paths(
            mod,
            monkeypatch,
            usage,
            provider="openai-codex",
            model="gpt-5.3-codex",
            api_mode="chat_completions",
        )
        assert response_cost == summary_cost
        assert "total" not in response_cost
        # Subscription-included routes must send NO cost keys at all —
        # explicit zeros are treated as authoritative by Langfuse and block
        # its own model-based estimation (#43129).
        assert response_cost == {}


class TestChildObservationsInheritTraceAttributes:
    def test_children_are_created_inside_the_roots_propagate_attributes(self, monkeypatch):
        """hermes-agent#81730: propagate_attributes() only stamps observations created inside its
        scope. Children come from later hooks, after the root's ``with`` block closed, so they used
        to carry no session_id/tags. Every child must be opened under the root's attributes."""
        import contextlib

        sys.modules.pop("langfuse_plugin", None)
        mod = importlib.import_module("langfuse_plugin")
        active: list = []
        children: list = []
        opened: list = []

        @contextlib.contextmanager
        def _propagate(**kw):
            opened.append(dict(kw))
            active.append(kw)
            try:
                yield
            finally:
                active.pop()

        class _Span:
            def update(self, **kw): pass
            def update_trace(self, **kw): pass
            def end(self, **kw): pass
            def start_observation(self, **kw):
                children.append((kw["name"], dict(active[-1]) if active else None))
                return _Span()

        class _Client:
            def create_trace_id(self, seed=None): return f"trace::{seed}"
            def start_observation(self, **kw): return _Span()
            def flush(self): pass

        monkeypatch.setattr(mod, "propagate_attributes", _propagate)
        monkeypatch.setattr(mod, "_get_langfuse", lambda: _Client())
        common = dict(task_id="sess-p", session_id="sess-p", model="m", provider="p", api_mode="chat",
                      api_call_count=1, turn_id="sess-p:turn1", api_request_id="sess-p:turn1:api:1")
        mod.on_pre_llm_request(request_messages=[{"role": "user", "content": "hi"}], **common)
        mod.on_pre_tool_call(tool_name="terminal", args={"command": "ls"}, tool_call_id="c1",
                             task_id="sess-p", session_id="sess-p", turn_id="sess-p:turn1")

        assert [name for name, _ in children] == ["LLM call 1", "Tool: terminal"]
        assert opened[0]["session_id"] == "sess-p" and opened[0]["tags"][:2] == ["hermes", "langfuse"]
        for _, attrs in children:
            assert attrs == opened[0]  # exactly the root's session / trace name / tags
