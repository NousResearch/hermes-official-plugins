"""Headless Google Meet bot — Playwright + live-caption scraping.

Standalone subprocess spawned by ``process_manager.py``; configured via ``HERMES_MEET_*`` env,
status + transcript written under ``$HERMES_MEET_OUT_DIR`` (filesystem is the only IPC).
No WebRTC audio parsing: Meet's live captions are watched via a MutationObserver — lossy and
English-biased, but deterministic (no STT billing) and stable thanks to the ARIA role.
Debug: ``HERMES_MEET_URL=... HERMES_MEET_OUT_DIR=./meet-out HERMES_MEET_HEADED=1 \\
    python -P -c "$(python -c 'from google_meet_plugin.process_manager import _BOT_BOOTSTRAP as b; print(b)')" <plugin dir>``
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from hermes_cli.browser_runtime import chromium_executable
from utils import atomic_json_write

from . import control

# Short three-segment code, a lookup URL, or /new. Anything else is rejected.
MEET_URL_RE = re.compile(
    r"^https://meet\.google\.com/([a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{3,}|lookup/[^/?#]+|new)"
    r"(?:[/?#].*)?$")

_FFMPEG_MISSING = "ffmpeg not found — install via `brew install ffmpeg` for realtime on macOS"


def _is_safe_meet_url(url: str) -> bool:
    """True if *url* is a Google Meet URL we're willing to navigate to."""
    return isinstance(url, str) and bool(MEET_URL_RE.match(url.strip()))


def _force_english_ui(url: str) -> str:
    """*url* with Google's ``hl=en``, so Meet renders its English UI whatever the browser or account
    locale: every label this bot matches (join buttons, waiting room, denial, leave, captions) is English.
    Caption language is a separate, per-participant Meet setting and is not affected."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query["hl"] = "en"
    return urlunsplit(parts._replace(query=urlencode(query)))


def _meeting_id_from_url(url: str) -> str:
    """3-segment meeting code, or a timestamped id for ``/lookup/...`` and ``/new``."""
    m = re.search(r"meet\.google\.com/([a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{3,})", url or "")
    return m.group(1) if m else f"meet-{int(time.time())}"


def _quiet(fn, *args, **kwargs):
    """Call *fn*, swallowing any exception (best-effort teardown steps)."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        return None


# status.json keys in file order → _BotState attribute + initial value.
_STATUS_FIELDS = (
    ("meetingId", "meeting_id", None), ("url", "url", None), ("inCall", "in_call", False),
    ("captioning", "captioning", False), ("captionsEnabledAttempted", "captions_enabled_attempted", False),
    ("captionsOn", "captions_on", False),
    ("lobbyWaiting", "lobby_waiting", False), ("joinAttemptedAt", "join_attempted_at", None),
    ("joinedAt", "joined_at", None), ("lastCaptionAt", "last_caption_at", None),
    ("transcriptLines", "transcript_lines", 0), ("transcriptPath", "transcript_path", None),
    ("error", "error", None), ("preJoinPrompt", "prejoin_prompt", None),
    ("exited", "exited", False), ("pid", None, None),
    # realtime telemetry
    ("realtime", "realtime", False), ("realtimeReady", "realtime_ready", False),
    ("realtimeDevice", "realtime_device", None), ("audioBytesOut", "audio_bytes_out", 0),
    ("lastAudioOutAt", "last_audio_out_at", None), ("lastBargeInAt", "last_barge_in_at", None),
    ("leaveReason", "leave_reason", None), ("micState", "mic_state", None),
    ("captionLanguage", "caption_language", None), ("captionLanguageError", "caption_language_error", None),
    ("captionError", "caption_error", None),
    ("joinNoticeAt", "join_notice_at", None), ("joinNoticeError", "join_notice_error", None))


class _BotState:
    """Single-process mutable state, flushed to ``status.json`` on each change."""

    def __init__(self, out_dir: Path, meeting_id: str, url: str):
        self.__dict__.update({attr: default for _, attr, default in _STATUS_FIELDS if attr})
        self.__dict__.update(out_dir=out_dir, meeting_id=meeting_id, url=url, _seen=set(),  # seen "speaker|text"
                             transcript_path=out_dir / "transcript.txt", status_path=out_dir / "status.json")
        out_dir.mkdir(parents=True, exist_ok=True)
        self._flush()

    def record_caption(self, speaker: str, text: str) -> None:
        """Append a caption line unless this exact (speaker, text) was already seen."""
        speaker, text = (speaker or "").strip() or "Unknown", (text or "").strip()
        key = f"{speaker}|{text}"
        if not text or key in self._seen:
            return
        self._seen.add(key)
        self.transcript_lines += 1
        self.last_caption_at = time.time()
        ts = time.strftime("%H:%M:%S", time.localtime(self.last_caption_at))
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {speaker}: {text}\n")
        self._flush()

    def _flush(self) -> None:
        data = {key: getattr(self, attr) if attr else None for key, attr, _ in _STATUS_FIELDS}
        data.update(transcriptPath=str(self.transcript_path), pid=os.getpid())  # keeps table key order
        atomic_json_write(self.status_path, data)

    def set(self, **kwargs) -> None:
        self.__dict__.update(kwargs)
        self._flush()


# JS injected into the Meet tab: MutationObserver on the caption container
# collects {speaker, text}; ``window.__hermesMeetDrain()`` pulls new entries.
_CAPTION_OBSERVER_JS = r"""
(() => {
  if (window.__hermesMeetInstalled) return;
  window.__hermesMeetInstalled = true;
  window.__hermesMeetQueue = [];

  const captionSelector = '[role="region"][aria-label*="aption" i], ' +
                          'div[jsname="YSxPC"], ' +  // legacy
                          'div[jsname="tgaKEf"]';    // current (Apr 2026)

  function pushEntry(speaker, text) {
    if (!text || !text.trim()) return;
    window.__hermesMeetQueue.push({
      ts: Date.now(),
      speaker: (speaker || '').trim(),
      text: text.trim(),
    });
  }

  function scan(root) {
    // Meet captions render as rows of speaker label + text block. Selectors
    // vary across Meet rewrites; try a few shapes and fall back to raw text.
    const rows = root.querySelectorAll('div[jsname="dsyhDe"], div.CNusmb, div.TBMuR');
    if (rows.length) {
      rows.forEach((row) => {
        const spkEl = row.querySelector('div.KcIKyf, div.zs7s8d, span[jsname="YSxPC"]');
        const txtEl = row.querySelector('div.bh44bd, span[jsname="tgaKEf"], div.iTTPOb');
        pushEntry(spkEl ? spkEl.innerText : '', txtEl ? txtEl.innerText : row.innerText);
      });
      return;
    }
    // Fallback: treat the whole region's innerText as one anonymous line.
    pushEntry('', (root.innerText || '').split('\n').filter(Boolean).pop());
  }

  let region;
  const observer = new MutationObserver(() => scan(region));
  function attach() {
    const el = document.querySelector(captionSelector);
    if (el === region) return;
    observer.disconnect();
    region = el;
    if (!region) return;
    observer.observe(region, { childList: true, subtree: true, characterData: true });
    scan(region);
  }

  // The region appears when someone speaks and can be replaced after a language change.
  attach();
  setInterval(attach, 1500);

  window.__hermesMeetDrain = () => {
    const out = window.__hermesMeetQueue.slice();
    window.__hermesMeetQueue = [];
    return out;
  };
})();
"""

# Captions are turned on after admission by a real (trusted) Playwright click on the toolbar toggle while it
# offers the positive action. A synthetic ``KeyboardEvent`` is ``isTrusted: false`` and Meet ignores it, and in
# the lobby there is no toggle yet. Its label flips to "Turn off captions" once they are on. English only.
_CAPTIONS_ON_RE = re.compile(r"Turn on captions", re.IGNORECASE)
_CAPTIONS_OFF_RE = re.compile(r"Turn off captions", re.IGNORECASE)

# The waiting room also has a "Leave call" button, so the admission probe alone reported ``inCall`` while the
# bot still waited for the host. English only, like ``_DENIED_PROBE_JS``.
_LOBBY_TEXT_RE = re.compile(
    r"Asking to join|when someone lets you in|until a meeting host brings you into the call", re.IGNORECASE)

_LEAVE_CALL_JS = (
    "() => { const b = document.querySelector('button[aria-label*=\"eave call\"]');"
    " if (b) b.click(); }")

# True once past the lobby: leave button, caption region (once our observer is installed)
# or participant list visible.
_ADMISSION_PROBE_JS = r"""
    (() => {
      const visible = selector => [...document.querySelectorAll(selector)].some(el =>
        el.checkVisibility({visibilityProperty: true}) && el.getClientRects().length > 0);
      if (visible('button[aria-label*="Leave call" i]')) return true;
      if (window.__hermesMeetInstalled && visible(
          '[role="region"][aria-label*="aption" i], div[jsname="YSxPC"], div[jsname="tgaKEf"]')) return true;
      return visible('[role="list"][aria-label="Participants" i]');
    })();
    """

# English only — what Meet shows when the host denies or removes a guest, or when Google turns the join
# away outright right after "Ask to join" (no knock reaches the host). Meet uses either apostrophe.
_DENIED_PROBE_JS = r"""
    (() => {
      const text = document.body ? document.body.innerText || '' : '';
      return /You can[’']t join this (?:video )?call|You were removed from the meeting|No one responded to your request to join/i.test(text);
    })();
    """

# English only — what Meet shows once the bot is out of a call it was in: removed by a participant, or the
# call is over (the host ended it for everyone, or the tab left it). The page then offers "Return to home screen".
_REMOVED_TEXT_RE = re.compile(r"You were removed from the meeting|You[’']ve been removed from the meeting",
                              re.IGNORECASE)
_CALL_ENDED_TEXT_RE = re.compile(
    r"You left the meeting|You[’']ve left the meeting|(?:The|This) (?:call|meeting) has ended|"
    r"ended the meeting for everyone", re.IGNORECASE)
# Meet's own line on the stage while nobody else is in the call. Meet may print a typographic apostrophe.
_ALONE_TEXT_RE = re.compile(r"You[’']re the only one here", re.IGNORECASE)
# Everyone else gone this long → the meeting is over for the bot; a brief drop-out and rejoin stays in.
_ALONE_GRACE_S = 120.0


def _out_of_call(page) -> str | None:
    """``removed`` / ``call_ended`` once Meet shows the bot is out of the call it was in, else None."""
    if _visible(page.get_by_text(_REMOVED_TEXT_RE)) is not None:
        return "removed"
    if (_visible(page.get_by_text(_CALL_ENDED_TEXT_RE)) is not None
            or _visible(page.get_by_role("button", name="Return to home screen")) is not None):
        return "call_ended"
    return None


def _probe(page, js: str) -> bool:
    """Evaluate a boolean JS probe; conservative — False on any error."""
    return bool(_quiet(page.evaluate, js))


def _visible(locator):
    """``locator.first`` if it exists and is visible, else None (swallows Playwright errors)."""
    return _quiet(lambda: locator.first if locator.first.count() and locator.first.is_visible() else None)


def _pcm_tail_loop(proc, pcm_path: Path, stop_flag: dict, poll_interval: float = 0.05) -> None:
    """Follow ``speaker.pcm`` as it grows and forward every appended chunk to the pump's stdin.
    The pump itself would hit EOF on the (empty) file at start-up and exit; this thread keeps
    feeding it until the stop flag is set or the pump dies."""
    try:
        with open(pcm_path, "rb") as f:
            while not stop_flag.get("stop") and proc.poll() is None:
                chunk = f.read(65536)
                if not chunk:
                    time.sleep(poll_interval)
                    continue
                proc.stdin.write(chunk)
                proc.stdin.flush()
    except (OSError, ValueError):
        pass  # pump exited / pipe closed (BrokenPipeError, write on closed stdin): nothing left to stream to
    finally:
        _quiet(proc.stdin.close)


def _start_pcm_pump(rt: dict, bridge_info: dict, pcm_path: Path, state: _BotState,
                    stop_flag: dict) -> None:
    """Stream the growing ``speaker.pcm`` (24kHz s16le mono) into the device Chrome's fake mic reads.
    The pump reads raw PCM from stdin (``-``) so audio appended after start-up is still played —
    pointed at the file it would read the empty sink to EOF and exit before Realtime spoke."""
    bridge_info = bridge_info or {}
    platform_tag = bridge_info.get("platform")
    target = bridge_info.get("write_target")
    if platform_tag == "linux":
        cmd = ["paplay", "--raw", "--rate=24000", "--format=s16le", "--channels=1",
               f"--device={target or 'hermes_meet_sink'}", "-"]
        missing = "paplay not found — install pulseaudio-utils for realtime on Linux"
    elif platform_tag == "darwin":
        # User must have BlackHole as default input; ffmpeg targets it by audiotoolbox index.
        if not shutil.which("ffmpeg"):
            state.set(error=_FFMPEG_MISSING)
            return
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
               "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "-", "-f", "audiotoolbox",
               "-audio_device_index", _mac_audio_device_index(target or "BlackHole 2ch"), "-"]
        missing = _FFMPEG_MISSING
    else:
        return
    try:
        rt["pcm_pump"] = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        state.set(error=missing)
        return
    except Exception as e:
        if platform_tag != "darwin":
            raise
        state.set(error=f"macOS pcm pump failed to start: {e}")
        return
    rt["pcm_tail_thread"] = threading.Thread(
        target=_pcm_tail_loop, args=(rt["pcm_pump"], pcm_path, stop_flag), name="meet-pcm-tail", daemon=True)
    rt["pcm_tail_thread"].start()


def _start_realtime_speaker(rt: dict, cfg: _BotConfig, stop_flag: dict, state: _BotState) -> None:
    """Wire up the OpenAI Realtime session, the say-queue speaker thread and the PCM pump."""
    pcm_path, queue_path = cfg.out_dir / "speaker.pcm", cfg.out_dir / "say_queue.jsonl"
    pcm_path.write_bytes(b"")  # clean sink file per session
    queue_path.touch()  # so the speaker poller doesn't error on first iteration
    phase = "import"
    try:
        from .realtime.openai_client import RealtimeSession, RealtimeSpeaker
        phase = "connect"
        session = RealtimeSession(
            api_key=cfg.realtime_api_key, model=cfg.realtime_model, voice=cfg.realtime_voice,
            instructions=cfg.realtime_instructions, audio_sink_path=pcm_path, sample_rate=24000)
        session.connect()
    except Exception as e:
        state.set(error=f"realtime {phase} failed: {e}")
        return
    rt["session"] = session
    speaker = RealtimeSpeaker(session=session, queue_path=queue_path,
                              processed_path=cfg.out_dir / "say_processed.jsonl")

    def _speaker_loop():
        try:
            speaker.run_until_stopped(lambda: stop_flag.get("stop", False))
        except Exception as e:
            state.set(error=f"realtime speaker crashed: {e}")

    rt["speaker_thread"] = threading.Thread(target=_speaker_loop, name="meet-speaker", daemon=True)
    rt["speaker_thread"].start()
    _start_pcm_pump(rt, rt["bridge_info"], pcm_path, state, stop_flag)
    state.set(realtime_ready=True)


def _mac_audio_device_index(device_name: str) -> str:
    """ffmpeg ``-audio_device_index`` for *device_name* (case-insensitive; ``"0"`` if not found).
    ffmpeg prints the avfoundation device table on stderr as ``[N] Name``."""
    out = _quiet(subprocess.run, ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                 capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
    needle = device_name.strip().lower()
    for line in (out.stderr if out else "").splitlines():
        m = re.search(r"\[(\d+)\]\s+(.+)$", line)
        if m and m.group(2).strip().lower() == needle:
            return m.group(1)
    return "0"


def _setup_realtime(rt: dict, api_key: str, state: _BotState) -> None:
    """Provision the virtual audio bridge; on any failure fall back to transcribe mode."""
    if not api_key:
        state.set(error="realtime mode requested but no API key in HERMES_MEET_REALTIME_KEY/OPENAI_API_KEY — falling back to transcribe")
        rt["enabled"] = False
        return
    try:
        from .audio_bridge import AudioBridge
        rt["bridge"] = AudioBridge()
        rt["bridge_info"] = rt["bridge"].setup()
        state.set(realtime=True, realtime_device=rt["bridge_info"].get("device_name"))
    except Exception as e:
        state.set(error=f"audio bridge setup failed: {e} — falling back to transcribe")
        rt["enabled"] = False


def _teardown_realtime(rt: dict) -> None:
    if rt.get("pcm_pump"):
        _quiet(rt["pcm_pump"].terminate)
        _quiet(rt["pcm_pump"].wait, timeout=3)
    for key, method, kw in (("pcm_tail_thread", "join", {"timeout": 1.0}),
                            ("speaker_thread", "join", {"timeout": 5.0}), ("session", "close", {}),
                            ("bridge", "teardown", {})):
        if rt.get(key) is not None:
            _quiet(getattr(rt[key], method), **kw)


_BotConfig = SimpleNamespace  # everything the bot reads from ``HERMES_MEET_*`` env vars


def _config_from_env() -> _BotConfig:
    env = os.environ.get
    out_raw = env("HERMES_MEET_OUT_DIR", "").strip()
    return _BotConfig(
        url=env("HERMES_MEET_URL", "").strip(),
        out_dir=Path(out_raw) if out_raw else None,
        headed=env("HERMES_MEET_HEADED", "").lower() in {"1", "true", "yes"},
        auth_state=env("HERMES_MEET_AUTH_STATE", "").strip(),
        guest_name=env("HERMES_MEET_GUEST_NAME", "Hermes Agent"),
        allow=tuple(filter(None, env("_HERMES_MEET_CONTROLS", "").split(","))),
        caption_language=env("_HERMES_MEET_CAPTION_LANGUAGE", ""),
        join_notice=env("_HERMES_MEET_JOIN_NOTICE", ""),
        duration_s=_parse_duration(env("HERMES_MEET_DURATION", "")),
        realtime=env("HERMES_MEET_MODE", "transcribe").strip().lower() == "realtime",
        # HERMES_MEET_REALTIME_KEY is resolved by process_manager.start() via the parent's
        # profile secret scope; OPENAI_API_KEY only serves standalone `python -m` runs.
        realtime_api_key=env("HERMES_MEET_REALTIME_KEY") or env("OPENAI_API_KEY", ""),
        realtime_model=env("HERMES_MEET_REALTIME_MODEL", "gpt-realtime"),
        realtime_voice=env("HERMES_MEET_REALTIME_VOICE", "alloy"),
        realtime_instructions=env("HERMES_MEET_REALTIME_INSTRUCTIONS", ""),
        lobby_timeout=float(env("HERMES_MEET_LOBBY_TIMEOUT", "300")))


def _mute_local_av(page, *, keep_mic: bool) -> str:
    """Turn the camera off, and the microphone too unless realtime needs it. Chromium's fake capture
    device (``--use-fake-device-for-media-stream``) shows everyone a green test pattern and its
    microphone plays a test tone. Clicks a toggle only while it offers "Turn off …", so it never turns
    a device on; Meet uses the same labels on the pre-join screen and in the call. Returns the mic
    state for status: ``muted`` / ``live`` / ``unknown`` (toggle not found or localized)."""
    devices = ("camera",) if keep_mic else ("camera", "microphone")
    for device in devices:
        live = _visible(page.get_by_role("button", name=re.compile(rf"Turn off {device}", re.IGNORECASE)))
        if live is not None:
            _quiet(live.click, timeout=2_000)
    if keep_mic:
        return "live"
    if _visible(page.get_by_role("button", name=re.compile(r"Turn on microphone", re.IGNORECASE))) is not None:
        return "muted"
    return "unknown"


def _in_lobby(page) -> bool:
    """True while Meet shows the waiting-room text (the bot asked to join and nobody let it in yet)."""
    return _visible(page.get_by_text(_LOBBY_TEXT_RE)) is not None


def _captions_are_on(page) -> bool:
    if _visible(page.get_by_role("button", name=_CAPTIONS_OFF_RE)) is not None:
        return True
    if _visible(page.locator('button[aria-label*="caption" i][aria-pressed="true"]')) is not None:
        return True
    return _visible(page.locator('[role="region"][aria-label*="aption" i]')) is not None


def _find_captions_on_toggle(page):
    toggle = _visible(page.get_by_role("button", name=_CAPTIONS_ON_RE))
    if toggle is not None:
        return toggle
    return _visible(page.locator('button[aria-label*="caption" i][aria-pressed="false"]'))


def _enable_captions(page) -> bool | None:
    """Turn live captions on with a trusted click on the toggle while it reads "Turn on captions".
    True: they are on (the toggle offers "Turn off captions", aria-pressed="true", or caption region is visible);
    False: clicked now, check again later; None: no toggle visible yet.
    Wakes Meet's auto-hidden bottom toolbar with a mouse move before giving up."""
    if _captions_are_on(page):
        return True
    toggle = _find_captions_on_toggle(page)
    if toggle is None:
        # Meet auto-hides the bottom control bar in headless Chrome when the pointer is idle.
        _quiet(lambda: page.mouse.move(640, 360))
        if _captions_are_on(page):
            return True
        toggle = _find_captions_on_toggle(page)
    if toggle is not None and _quiet(lambda: (toggle.click(timeout=3_000), True)):
        return False
    return None


def _has_open_dialog(page) -> bool:
    return any(_visible(page.get_by_role(role)) is not None for role in ("alertdialog", "dialog"))


def _dismiss_popups(page) -> None:
    """Close exact known hints outside dialogs; never click a consent or other modal action."""
    if _has_open_dialog(page):
        return
    for label in ("Got it", "Dismiss"):
        for el in (_quiet(lambda: page.get_by_role("button", name=label, exact=True).all()) or []):
            if _quiet(el.is_visible):
                _quiet(el.click, timeout=1_500)


_CONSENT_PROMPT_RE = re.compile(r"\b(consent|record(?:ing)?|transcrib(?:e|ing)|capture|privacy|terms of use)\b", re.I)


def _prejoin_prompt(page) -> Optional[dict[str, str]]:
    """Describe an unresolved accessible dialog without clicking it or treating page text as trusted."""
    for role in ("alertdialog", "dialog"):
        locator = page.get_by_role(role)
        dialog = _visible(locator) or _quiet(lambda: next((el for el in locator.all() if el.is_visible()), None))
        if dialog is None:
            continue
        # Meet can expose the actual pre-join controls inside a dialog. Let the existing
        # explicit Join now / Ask to join / Join here too path handle those controls.
        has_join_action = False
        for label in ("Join now", "Ask to join", "Join here too"):
            scoped = _quiet(lambda: dialog.get_by_role("button", name=label, exact=False))
            if scoped is not None and _visible(scoped) is not None:
                has_join_action = True
                break
        if has_join_action:
            continue
        text = " ".join((_quiet(dialog.inner_text) or "").split())[:1_200]
        # Meet may expose an optional, nonmodal notes panel over an admitted call.
        # Leave its recording and transcription settings entirely untouched.
        if (role == "dialog" and text.startswith("Let Gemini take notes for this meeting")
                and dialog.get_attribute("aria-modal") != "true"
                and _visible(dialog.get_by_role("button", name=re.compile(r"^Start taking notes(?: \(.*\))?$")))
                and all(_visible(page.get_by_role("button", name=label, exact=True)) is not None
                        for label in ("Leave call", "People", "Take notes with Gemini"))
                and not _in_lobby(page)):
            continue
        # An admitted participant may see an availability notice over the toolbar.
        # Leave it untouched. A real decision, a lobby or a different dialog still blocks.
        if (role == "dialog" and text.startswith("Gemini is available")
                and _quiet(lambda: dialog.get_by_role("button").count()) == 1
                and _visible(dialog.get_by_role("button", name="Close", exact=True)) is not None
                and _visible(page.get_by_role("button", name="Leave call", exact=True)) is not None
                and _visible(page.get_by_role("button", name="Chat with everyone", exact=True)) is not None
                and not _in_lobby(page)):
            continue
        category = "consent" if _CONSENT_PROMPT_RE.search(text) else "unknown"
        return {"category": category, "text": text}
    return None


def _visible_join_here_too(page):
    """Find Meet's 'Join here too' action (rendered as a button or menuitem under 'Other ways to join')."""
    # Meet can render a hidden copy first, so ``.first`` alone may miss the visible one.
    for role in ("button", "menuitem"):
        locator = page.get_by_role(role, name="Join here too", exact=False)
        target = _visible(locator) or _quiet(lambda: next((el for el in locator.all() if el.is_visible()), None))
        if target is not None:
            return target
    return None


def _set_caption_language(page, language: str) -> bool:
    """Select Meet's per-participant caption language from its English settings panel."""
    combo = page.get_by_role("combobox", name=re.compile(r"Meeting language", re.IGNORECASE)).first
    option = page.get_by_role("option", name=language, exact=True).first
    if not option.is_visible():
        if not combo.is_visible():
            region = _visible(page.locator('[role="region"][aria-label*="aption" i]'))
            if region is not None:
                _quiet(region.hover, timeout=1_000)
            settings = _visible(page.get_by_role("button", name=re.compile(r"Open caption settings", re.IGNORECASE)))
            if settings is not None:
                settings.click(timeout=2_000)
            else:
                # Newer Meet: toolbar "More options" (the last one; tiles have their own) → Settings → Captions tab.
                _quiet(lambda: page.mouse.move(640, 360))
                more = [b for b in page.get_by_role("button", name="More options", exact=True).all() if b.is_visible()]
                more[-1].click(timeout=2_000)
                page.wait_for_timeout(800)
                item = [m for m in page.get_by_role("menuitem").all()
                        if m.is_visible() and re.search(r"\bSettings\b", m.inner_text())]
                item[0].click(timeout=2_000)
                page.wait_for_timeout(1_200)
                page.get_by_role("tab", name=re.compile(r"Captions", re.IGNORECASE)).first.click(timeout=2_000)
                page.wait_for_timeout(800)
                combo = [c for c in page.get_by_role("combobox").all()
                         if c.is_visible() and "Meeting language" in c.inner_text()][0]
        # Meet overlays can intercept pointer events on the combobox: fall back to keyboard.
        if not _quiet(lambda: (combo.click(timeout=2_000), True)):
            combo.focus(timeout=2_000)
            page.keyboard.press("Enter")
        page.wait_for_timeout(600)
    if not _quiet(lambda: (option.click(timeout=2_000), True)):
        option.scroll_into_view_if_needed(timeout=2_000)
        option.click(timeout=2_000, force=True)
    page.wait_for_timeout(500)
    page.keyboard.press("Escape")
    return True


_CHAT_BOX = 'textarea[aria-label*="message" i], div[contenteditable="true"][aria-label*="message" i]'
_CHAT_MAX_CHARS = 500  # Meet's limit for one message


def _post_join_notice(page, text: str) -> bool | None:
    """Post *text* in the meeting chat. True: it shows in the chat; False: sent, but never seen there (do not
    send it again); None: the chat box is not available (yet), nothing was sent. English only, like the rest."""
    toggle = page.get_by_role("button", name="Chat with everyone", exact=False)
    box = _visible(page.locator(_CHAT_BOX))
    if box is None:  # clicking the toggle while the panel is open would close it
        button = _visible(toggle)
        if button is None or not _quiet(lambda: (button.click(timeout=3_000), True)):
            return None
        for _ in range(6):  # the panel slides in
            time.sleep(0.5)
            box = _visible(page.locator(_CHAT_BOX))
            if box is not None:
                break
        else:
            return None
    if not _quiet(lambda: (box.fill(text, timeout=2_000), True)):
        return None
    _quiet(box.press, "Enter", timeout=2_000)
    shown = False
    for _ in range(10):
        time.sleep(0.5)
        # Sent: the box is empty again and the text is in the panel.
        left = _quiet(box.evaluate, "el => (el.value ?? el.innerText).trim()")
        if left == "" and _visible(page.get_by_text(text)) is not None:
            shown = True
            break
    button = _visible(toggle)
    if button is not None:
        _quiet(button.click, timeout=2_000)  # close the panel again
    return shown


def _join(page, cfg: _BotConfig, state: _BotState, timeout: float = 30.0, *, keep_mic: bool = False,
          stop_flag: Optional[dict] = None) -> bool:
    """Continue the unauthenticated guest path, fill its name field, then submit the join action.

    Click the exact 'Continue as guest' button only without saved Google auth and outside dialogs.
    Mute before that click, then keep polling for the guest name and 'Join now' / 'Ask to join'.
    Also expand 'Other ways to join' →
    'Join here too' when Meet shows 'Switch here' because the same account is already in the call
    (never clicking 'Switch here', which transfers the call away from the other session).
    Meet renders the pre-join buttons asynchronously after ``domcontentloaded``, so poll for up to
    *timeout* seconds instead of checking once. True means there is evidence a join action was taken,
    the bot is already waiting, or admission is visible. False means the attempt stopped or was blocked."""
    deadline = time.time() + timeout
    decision_deadline = None
    guest_continue_clicked = False
    while True:
        if stop_flag is not None and stop_flag.get("stop"):
            return False
        if _in_lobby(page):
            state.set(lobby_waiting=True)
            return True
        if _probe(page, _DENIED_PROBE_JS):
            state.set(error="Meet refused the join before a supported join action appeared",
                      leave_reason="denied")
            return False
        if _probe(page, _ADMISSION_PROBE_JS):
            return True
        prompt = _prejoin_prompt(page)
        if prompt is not None and "dialog" in getattr(cfg, "allow", ()):
            if getattr(state, "prejoin_prompt", None) != prompt:
                state.set(prejoin_prompt=prompt)
            # Give the operator a bounded decision window only when a dialog is present.
            # Changing prompts cannot renew it. The join controls may still need time to load.
            now = time.time()
            if decision_deadline is None:
                decision_deadline = now + getattr(cfg, "lobby_timeout", timeout)
            if now < decision_deadline:
                control.poll(state.control_server, page, cfg, state)
                time.sleep(0.15)
                deadline += time.time() - now
                continue
        if prompt is not None:
            state.set(prejoin_prompt=prompt, error="Meet is waiting for a dialog decision; no dialog action was taken",
                      leave_reason="prejoin_prompt")
            return False
        if getattr(state, "prejoin_prompt", None):
            state.set(prejoin_prompt=None)
        name_box = _visible(page.locator('input[aria-label*="name" i]'))
        if name_box is not None:
            _quiet(name_box.fill, cfg.guest_name, timeout=2_000)
        for label in ("Join now", "Ask to join"):
            btn = _visible(page.get_by_role("button", name=label, exact=False))
            if btn is not None:
                # Meet can place its non-blocking "Got it" / "Dismiss" hints over either
                # primary join button. Dismiss only those known hints before the trusted click.
                _dismiss_popups(page)
                _mute_local_av(page, keep_mic=keep_mic)
            if btn is not None and _quiet(lambda: (btn.click(timeout=3_000), True)):
                if label == "Ask to join":
                    state.set(lobby_waiting=True)
                return True
        if (not getattr(cfg, "auth_state", "") and not guest_continue_clicked
                and not _has_open_dialog(page)):
            continue_guest = _visible(page.get_by_role("button", name="Continue as guest", exact=True))
            if continue_guest is not None:
                _mute_local_av(page, keep_mic=keep_mic)
                if _quiet(lambda: (continue_guest.click(timeout=3_000), True)):
                    guest_continue_clicked = True
                    continue
        join_here = _visible_join_here_too(page)
        if join_here is not None:
            _mute_local_av(page, keep_mic=keep_mic)
            _dismiss_popups(page)
            if (_quiet(lambda: (join_here.click(timeout=3_000), True))
                    or _quiet(lambda: (join_here.click(timeout=3_000, force=True), True))):
                return True
        if _visible(page.get_by_role("button", name="Switch here", exact=False)) is not None:
            other_ways = _visible(page.get_by_role("button", name="Other ways to join", exact=False))
            if other_ways is not None:
                # Mute before expanding the menu so camera/mic clicks don't dismiss the popup.
                _mute_local_av(page, keep_mic=keep_mic)
                if _quiet(lambda: (other_ways.click(timeout=3_000), True)):
                    menu_deadline = min(deadline, time.time() + 5.0)
                    while True:
                        join_here = _visible_join_here_too(page)
                        if join_here is not None and _quiet(lambda: (join_here.click(timeout=3_000), True)):
                            return True
                        if stop_flag is not None and stop_flag.get("stop"):
                            return False
                        if time.time() >= menu_deadline:
                            break
                        time.sleep(0.25)
        if time.time() >= deadline:
            if _in_lobby(page):
                state.set(lobby_waiting=True)
                return True
            if _probe(page, _DENIED_PROBE_JS):
                state.set(error="Meet refused the join before a supported join action appeared",
                          leave_reason="denied")
                return False
            if _probe(page, _ADMISSION_PROBE_JS):
                return True
            state.set(error=f"No supported join action appeared within {timeout:g} seconds; admission was not confirmed",
                      leave_reason="join_controls_unavailable")
            return False
        time.sleep(0.5)


def _ensure_mic_on(page) -> str:
    """Unmute the bot once admitted — Meet may seat an authenticated bot muted, and a muted mic makes
    realtime speech inaudible. The in-call toggle's aria-label is "Turn on microphone" while muted /
    "Turn off microphone" while live; returns ``unmuted_clicked`` / ``unmuted`` / ``unknown``
    (toggle not found: Meet variant changed or the label is localized)."""
    muted = _visible(page.locator('button[aria-label*="Turn on microphone" i]'))
    if muted is not None and _quiet(lambda: (muted.click(timeout=3_000), True)):
        return "unmuted_clicked"
    if _visible(page.locator('button[aria-label*="Turn off microphone" i]')) is not None:
        return "unmuted"
    return "unknown"


def _drain_loop(page, cfg: _BotConfig, state: _BotState, rt: dict, stop_flag: dict) -> None:
    """Admission + caption drain loop until SIGTERM, duration expiry, lobby timeout/denial, the call
    ending (removed, ended, or everyone else gone for ``_ALONE_GRACE_S``) or page loss.
    Sets ``leave_reason`` for every exit but SIGTERM; triggers barge-in; mirrors realtime counters.
    Once admitted it turns captions on (retrying until the toggle reads "Turn off captions"); the mic is
    unmuted only for realtime. "Alone" counts only after someone else was seen in the call, so a bot
    that joins an empty call early waits for the others."""
    deadline = (time.time() + cfg.duration_s) if cfg.duration_s else None
    lobby_deadline = time.time() + cfg.lobby_timeout
    last_admission_check = last_captions_check = last_presence_check = 0.0
    others_seen, alone_since = False, None
    realtime = bool(rt.get("enabled"))
    language = getattr(cfg, "caption_language", "")
    language_attempts = 0
    notice = " ".join(getattr(cfg, "join_notice", "").split())[:_CHAT_MAX_CHARS]
    notice_attempts, next_notice = 0, 0.0
    captions_attempts = 0
    captions_clicked = False
    while not stop_flag["stop"]:
        now = time.time()
        if deadline and now > deadline:
            state.set(leave_reason="duration_expired")
            return
        if not state.in_call:
            if _probe(page, _DENIED_PROBE_JS):
                state.set(error="Meet refused the join (host denied it, or Google turned the guest away)",
                          leave_reason="denied", prejoin_prompt=None)
                return
            prompt = _prejoin_prompt(page)
            if prompt is not None and "dialog" in getattr(cfg, "allow", ()):
                if getattr(state, "prejoin_prompt", None) != prompt:
                    state.set(prejoin_prompt=prompt)
                if now < lobby_deadline:
                    control.poll(rt["controls"], page, cfg, state)
                    time.sleep(0.15)
                    continue
            if prompt is not None:
                state.set(prejoin_prompt=prompt,
                          error="Meet is waiting for a dialog decision; no dialog action was taken",
                          leave_reason="prejoin_prompt")
                return
            if getattr(state, "prejoin_prompt", None):
                state.set(prejoin_prompt=None)
        if state.in_call and (now - last_presence_check) > 3.0:
            last_presence_check = now
            out = _out_of_call(page)
            if out is not None:
                state.set(leave_reason=out)
                return
            if _visible(page.get_by_text(_ALONE_TEXT_RE)) is None:
                others_seen, alone_since = True, None
            elif others_seen:
                alone_since = alone_since or now
                if now - alone_since >= _ALONE_GRACE_S:
                    state.set(leave_reason="alone")
                    return
        if not state.in_call and (now - last_admission_check) > 3.0:
            last_admission_check = now
            if not _in_lobby(page) and _probe(page, _ADMISSION_PROBE_JS):
                mic_state = _mute_local_av(page, keep_mic=realtime)  # again in the call: pre-join may have missed
                state.set(in_call=True, lobby_waiting=False, joined_at=now,
                          mic_state=_ensure_mic_on(page) if realtime else mic_state)
            elif now > lobby_deadline:
                waited = int(lobby_deadline - state.join_attempted_at) if state.join_attempted_at else 0
                state.set(error=f"lobby timeout — host never admitted the bot within {waited}s",
                          leave_reason="lobby_timeout")
                return
        if rt.get("controls") is not None:
            control.poll(rt["controls"], page, cfg, state)
        if state.in_call and notice and now >= next_notice:
            notice_attempts, next_notice = notice_attempts + 1, now + 10.0
            posted = _quiet(_post_join_notice, page, notice)
            if posted:
                state.set(join_notice_at=now)
            elif posted is False:
                state.set(join_notice_error="Sent the join notice, but it did not show up in the meeting chat")
            elif notice_attempts >= 3:
                state.set(join_notice_error="Join notice not posted: the meeting chat is not available")
            if posted is not None or notice_attempts >= 3:
                notice = ""
        if state.in_call and (not state.captions_on or language) and (now - last_captions_check) > 5.0:
            last_captions_check = now
            captions = _enable_captions(page)
            if not state.captions_on:
                captions_attempts += 1
            if captions is True:
                state.set(captions_on=True, captions_enabled_attempted=True, caption_error=None)
            elif captions is False:
                if not captions_clicked:  # count confirmation polls from the first click, not from join
                    captions_clicked, captions_attempts = True, 1
                err = (
                    "Clicked captions toggle but Meet never confirmed captions are on"
                    if captions_attempts >= 3 else None
                )
                state.set(captions_on=False, captions_enabled_attempted=True, caption_error=err)
            elif not state.captions_on:
                err = (
                    "Clicked captions toggle but Meet never confirmed captions are on"
                    if captions_clicked else
                    "Captions toggle not visible in Meet UI (toolbar hidden, non-English locale, or disabled by host)"
                ) if captions_attempts >= 3 else None
                state.set(captions_enabled_attempted=True, caption_error=err)
            if captions is True and language:
                language_attempts += 1
                selected = _quiet(_set_caption_language, page, language)
                if not selected:  # a failed attempt can leave Meet's settings dialog over the call
                    _quiet(lambda: page.keyboard.press("Escape"))
                if selected or language_attempts >= 4:
                    if selected:
                        state.set(caption_language=language)
                    else:
                        state.set(caption_language_error=f"Could not select {language!r}; using Meet's current language")
                    # Meet replaces the caption region when the language changes.
                    _install_caption_observer(page, state)
                    language = ""
        try:
            queued = page.evaluate("window.__hermesMeetDrain && window.__hermesMeetDrain()")
            for entry in (e for e in (queued if isinstance(queued, list) else ()) if isinstance(e, dict)):
                speaker = str(entry.get("speaker", ""))
                state.record_caption(speaker=speaker, text=str(entry.get("text", "")))
                # Barge-in: a real human spoke while we may be generating audio.
                if (rt["session"] is not None and _looks_like_human_speaker(speaker, cfg.guest_name)
                        and _quiet(rt["session"].cancel_response)):
                    state.set(last_barge_in_at=now)
        except Exception:
            if page.is_closed():  # Meet reloaded or we got booted — exit rather than spin
                state.set(leave_reason="page_closed")
                return
        if rt["session"] is not None:
            state.set(audio_bytes_out=rt["session"].audio_bytes_out,
                      last_audio_out_at=rt["session"].last_audio_out_at)
        time.sleep(1.0)


_CONTEXT_ARGS = {
    "viewport": {"width": 1280, "height": 800},
    "permissions": ["microphone", "camera"]}


def _install_caption_observer(page, state: _BotState) -> None:
    try:
        page.evaluate(_CAPTION_OBSERVER_JS)
    except Exception as e:
        state.set(error=f"caption observer install failed: {e}")


def run_bot() -> int:
    cfg = _config_from_env()
    if not _is_safe_meet_url(cfg.url):
        sys.stderr.write("google_meet bot: refusing to launch — HERMES_MEET_URL must be a "
                         f"meet.google.com URL. got: {cfg.url!r}\n")
        return 2
    if cfg.out_dir is None:
        sys.stderr.write("google_meet bot: HERMES_MEET_OUT_DIR is required\n")
        return 2
    state = _BotState(out_dir=cfg.out_dir, meeting_id=_meeting_id_from_url(cfg.url), url=cfg.url)
    # SIGTERM sets a flag (not an exception) so the Playwright teardown below still runs
    # and ``meet_leave`` gets a finalized transcript.
    stop_flag = {"stop": False}
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _sig, _frame: stop_flag.__setitem__("stop", True))
    # Realtime resources in one dict so teardown works however we exit.
    rt = dict(enabled=cfg.realtime, bridge=None, bridge_info=None, session=None, speaker_thread=None)
    if rt["enabled"]:
        _setup_realtime(rt, cfg.realtime_api_key, state)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        state.set(error=f"playwright not installed: {e}", exited=True)
        sys.stderr.write("google_meet bot: playwright is not installed. Run "
                         "`hermes meet install`\n")
        if rt["bridge"]:
            rt["bridge"].teardown()
        return 3
    chrome_args = ["--use-fake-ui-for-media-stream", "--disable-blink-features=AutomationControlled"]
    if not rt["enabled"]:
        chrome_args.insert(1, "--use-fake-device-for-media-stream")  # silent fake mic
    elif rt["bridge_info"] and rt["bridge_info"].get("platform") == "linux":
        # Playwright's launch() takes no env: set PULSE_SOURCE on ourselves so Chrome inherits it.
        os.environ["PULSE_SOURCE"] = rt["bridge_info"].get("device_name", "")
    context_args = dict(_CONTEXT_ARGS)
    if cfg.auth_state and Path(cfg.auth_state).is_file():
        context_args["storage_state"] = cfg.auth_state
    exit_details = {}
    try:
        with sync_playwright() as pw, control.listen(cfg) as server:
            rt["controls"] = state.control_server = server
            browser = pw.chromium.launch(
                channel="chromium", executable_path=chromium_executable(),
                headless=not cfg.headed, args=chrome_args,
            )
            context = browser.new_context(**context_args)
            page = context.new_page()
            try:
                page.goto(_force_english_ui(cfg.url), wait_until="domcontentloaded", timeout=30_000)
            except Exception as e:
                exit_details["error"] = f"navigate failed: {e}"
                return 4
            join_ready = _join(page, cfg, state, keep_mic=rt["enabled"], stop_flag=stop_flag)
            if not join_ready:
                _quiet(context.close)
                _quiet(browser.close)
                _teardown_realtime(rt)
                return 0 if stop_flag["stop"] else 5
            if not cfg.caption_language:
                _install_caption_observer(page, state)
            # in_call stays False until admission is confirmed by the drain loop.
            state.set(captioning=True, join_attempted_at=time.time())
            if rt["enabled"]:
                _start_realtime_speaker(rt, cfg, stop_flag, state)
            _drain_loop(page, cfg, state, rt, stop_flag)
            _quiet(page.evaluate, _LEAVE_CALL_JS)
            context.close()
            browser.close()
            _teardown_realtime(rt)
            return 0
    except Exception as e:
        exit_details["error"] = f"unhandled: {e}"
        return 1
    finally:
        state.set(in_call=False, captioning=False, lobby_waiting=False, exited=True, **exit_details)


def _looks_like_human_speaker(speaker: str, bot_guest_name: str) -> bool:
    """Whether a caption's speaker is probably a human rather than our own echo (Meet attributes
    our fake-mic audio to the bot's name; blank/unknown speakers are ambiguous — no barge-in)."""
    return bool(speaker and speaker.strip()) and (
        speaker.strip().lower() not in {"unknown", "you", bot_guest_name.strip().lower()})


_DURATION_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0}


def _parse_duration(raw: str) -> Optional[float]:
    """Parse ``30m`` / ``2h`` / ``90`` (seconds) → float seconds, or None."""
    if not raw:
        return None
    raw = raw.strip().lower()
    mult = _DURATION_UNITS.get(raw[-1:])
    try:
        return float(raw[:-1]) * mult if mult else float(raw)
    except ValueError:
        return None


if __name__ == "__main__":  # pragma: no cover — subprocess entry point
    sys.exit(run_bot())
