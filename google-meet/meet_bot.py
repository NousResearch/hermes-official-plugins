"""Headless Google Meet bot — Playwright + live-caption scraping.

Standalone subprocess spawned by ``process_manager.py``; configured via ``HERMES_MEET_*`` env,
status + transcript written under ``$HERMES_MEET_OUT_DIR`` (filesystem is the only IPC).
No WebRTC audio parsing: Meet's live captions are watched via a MutationObserver — lossy and
English-biased, but deterministic (no STT billing) and stable thanks to the ARIA role.
Debug: ``HERMES_MEET_URL=... HERMES_MEET_OUT_DIR=./meet-out HERMES_MEET_HEADED=1 \\
    python -P -c "$(python -c 'from google_meet_plugin.process_manager import _BOT_BOOTSTRAP as b; print(b)')" <plugin dir>``
"""

from __future__ import annotations

import json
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
    ("error", "error", None), ("exited", "exited", False), ("pid", None, None),
    # realtime telemetry
    ("realtime", "realtime", False), ("realtimeReady", "realtime_ready", False),
    ("realtimeDevice", "realtime_device", None), ("audioBytesOut", "audio_bytes_out", 0),
    ("lastAudioOutAt", "last_audio_out_at", None), ("lastBargeInAt", "last_barge_in_at", None),
    ("leaveReason", "leave_reason", None), ("micState", "mic_state", None))


class _BotState:
    """Single-process mutable state, flushed to ``status.json`` on each change."""

    def __init__(self, out_dir: Path, meeting_id: str, url: str):
        self.__dict__.update({attr: default for _, attr, default in _STATUS_FIELDS if attr})
        self.__dict__.update(
            out_dir=out_dir, meeting_id=meeting_id, url=url,
            _seen=set(), _chat_seen=set(),
            _pending_cap=None, _committed_tails=[],
            transcript_path=out_dir / "transcript.txt",
            chat_path=out_dir / "chat.txt",
            status_path=out_dir / "status.json",
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        self._flush()

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", (text or "").strip()).lower()

    def _commit_caption(self, speaker: str, text: str, ts_epoch: float) -> None:
        speaker = (speaker or "").strip() or "Unknown"
        text = re.sub(r"\s+", " ", (text or "").strip())
        if not text:
            return
        norm = self._norm(text)
        # Strip previously committed tail if Meet kept old caption visible in the same box
        for prev_norm in reversed(self._committed_tails[-5:]):
            if norm == prev_norm:
                return
            if len(prev_norm) >= 6 and norm.startswith(prev_norm + " "):
                text = text[len(prev_norm):].strip()
                norm = self._norm(text)
                if not text:
                    return
                break
        key = f"{speaker}|{norm}"
        if key in self._seen:
            return
        self._seen.add(key)
        self._committed_tails.append(norm)
        if len(self._committed_tails) > 20:
            self._committed_tails = self._committed_tails[-20:]
        self.transcript_lines += 1
        self.last_caption_at = ts_epoch
        ts = time.strftime("%H:%M:%S", time.localtime(ts_epoch))
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {speaker}: {text}\n")
        self._flush()

    def flush_pending_captions(self, *, max_idle_s: float = 2.5, force: bool = False) -> None:
        p = self._pending_cap
        if not p:
            return
        if force or (time.time() - p["updated_at"]) >= max_idle_s:
            self._pending_cap = None
            self._commit_caption(p["speaker"], p["text"], p["updated_at"])

    def record_caption(self, speaker: str, text: str) -> None:
        """Buffer incremental caption updates per speaker and commit finalized utterances."""
        speaker = (speaker or "").strip() or "Unknown"
        text = re.sub(r"\s+", " ", (text or "").strip())
        if not text:
            return
        norm = self._norm(text)
        # Strip any already-committed prefix if Meet kept previous lines visible
        for prev_norm in reversed(self._committed_tails[-5:]):
            if norm == prev_norm:
                return
            if len(prev_norm) >= 6 and norm.startswith(prev_norm + " "):
                text = text[len(prev_norm):].strip()
                norm = self._norm(text)
                if not text:
                    return
                break
        now = time.time()
        p = self._pending_cap
        if p is None:
            self._pending_cap = {"speaker": speaker, "text": text, "norm": norm, "updated_at": now}
            return
        p_norm = p["norm"]
        same_speaker = (
            p["speaker"].lower() == speaker.lower()
            or p["speaker"] == "Unknown"
            or speaker == "Unknown"
        )
        if same_speaker:
            resolved_spk = speaker if speaker != "Unknown" else p["speaker"]
            if norm == p_norm:
                p["speaker"] = resolved_spk
                p["updated_at"] = now
                return
            if norm.startswith(p_norm):
                p.update(speaker=resolved_spk, text=text, norm=norm, updated_at=now)
                return
            if p_norm.startswith(norm):
                p["speaker"] = resolved_spk
                return
            p_words = p_norm.split()
            n_words = norm.split()
            # Same utterance with minor STT correction in early words
            if len(p_words) >= 2 and len(n_words) >= 2 and p_words[:2] == n_words[:2]:
                p.update(speaker=resolved_spk, text=text, norm=norm, updated_at=now)
                return
            # Sliding caption window overlap (e.g. last >=3 words of pending == first >=3 words of new)
            max_ov = min(len(p_words), len(n_words))
            for k in range(max_ov, 2, -1):
                if p_words[-k:] == n_words[:k]:
                    orig_p_words = p["text"].split()
                    orig_n_words = text.split()
                    merged = " ".join(orig_p_words[:-k] + orig_n_words)
                    p.update(speaker=resolved_spk, text=merged, norm=self._norm(merged), updated_at=now)
                    return
        # Different speaker or brand-new utterance -> commit pending and start new
        self.flush_pending_captions(force=True)
        self._pending_cap = {"speaker": speaker, "text": text, "norm": norm, "updated_at": now}

    def record_chat(self, msg_id: str, sender: str, text: str) -> None:
        """Record an in-call chat message once into transcript.txt ([CHAT]) and chat.txt."""
        sender = (sender or "").strip() or "Unknown"
        text = re.sub(r"\s+", " ", (text or "").strip())
        if not text:
            return
        key = msg_id.strip() if msg_id and msg_id.strip() else f"{sender}|{text}"
        if key in self._chat_seen:
            return
        self._chat_seen.add(key)
        self.flush_pending_captions(force=True)
        now = time.time()
        self.transcript_lines += 1
        self.last_caption_at = now
        ts = time.strftime("%H:%M:%S", time.localtime(now))
        with self.transcript_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] [CHAT] {sender}: {text}\n")
        with self.chat_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {sender}: {text}\n")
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

  const UI_NOISE = new Set([
    'language', 'arrow_downward', 'jump to bottom', 'format_size', 'settings',
    'captions', 'closed captions', 'meeting language'
  ]);

  function isUiNoise(s) {
    const t = (s || '').trim().toLowerCase();
    if (!t) return true;
    if (UI_NOISE.has(t)) return true;
    if (/^(english|polish(?:\s*\(poland\))?)$/i.test(t)) return true;
    return false;
  }

  function pushEntry(speaker, text) {
    if (!text || !text.trim() || isUiNoise(text)) return;
    window.__hermesMeetQueue.push({
      ts: Date.now(),
      speaker: (speaker || '').trim(),
      text: text.trim(),
    });
  }

  function scan(root) {
    // 1. Try known Meet caption row selectors (classic + 2025/2026)
    const rows = root.querySelectorAll('div[jsname="dsyhDe"], div.CNusmb, div.TBMuR, div.nMcdL');
    if (rows.length) {
      rows.forEach((row) => {
        const spkEl = row.querySelector('div.KcIKyf, div.zs7s8d, span[jsname="YSxPC"], span.NWpY1d, div.NWpY1d');
        const txtEl = row.querySelector('div.bh44bd, span[jsname="tgaKEf"], div.iTTPOb, div.ygicle, div.VbkSUe');
        const spk = spkEl ? spkEl.innerText : '';
        const txt = txtEl ? txtEl.innerText : '';
        if (txt) {
          pushEntry(spk, txt);
        } else {
          const lines = (row.innerText || '').split('\n').map(s => s.trim()).filter(s => s && !isUiNoise(s));
          if (lines.length >= 2) pushEntry(lines[0], lines.slice(1).join(' '));
          else if (lines.length === 1) pushEntry(spk, lines[0]);
        }
      });
      return;
    }
    // 2. Try finding speaker-turn containers via avatar <img> inside the caption region
    const imgs = root.querySelectorAll('img');
    if (imgs.length) {
      let pushed = false;
      imgs.forEach((img) => {
        let block = img.parentElement;
        while (block && block.parentElement && block.parentElement !== root) {
          if ((block.innerText || '').trim().length > 0 && block.querySelectorAll('img').length === 1) {
            const nxt = block.innerText.trim();
            if (nxt && !isUiNoise(nxt)) break;
          }
          block = block.parentElement;
        }
        if (block && block !== root) {
          const lines = (block.innerText || '').split('\n').map(s => s.trim()).filter(s => s && !isUiNoise(s));
          if (lines.length >= 2) {
            pushEntry(lines[0], lines.slice(1).join(' '));
            pushed = true;
          } else if (lines.length === 1) {
            pushEntry(img.getAttribute('alt') || '', lines[0]);
            pushed = true;
          }
        }
      });
      if (pushed) return;
    }
    // 3. Fallback: filter UI noise from region innerText
    const lines = (root.innerText || '').split('\n').map(s => s.trim()).filter(s => s && !isUiNoise(s));
    if (lines.length >= 2) pushEntry(lines[0], lines.slice(1).join(' '));
    else if (lines.length === 1) pushEntry('', lines[0]);
  }

  function attach() {
    const el = document.querySelector(captionSelector);
    if (!el) return false;
    new MutationObserver(() => scan(el)).observe(el, { childList: true, subtree: true, characterData: true });
    scan(el);
    return true;
  }

  // Retry on interval — the caption region only appears after captions are
  // enabled and someone speaks.
  if (!attach()) {
    const iv = setInterval(() => { if (attach()) clearInterval(iv); }, 1500);
  }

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
_CAPTIONS_ON_RE = re.compile(r"Turn on (?:live )?captions", re.IGNORECASE)
_CAPTIONS_OFF_RE = re.compile(r"Turn off (?:live )?captions", re.IGNORECASE)
_CAPTIONS_MENU_RE = re.compile(r"Captions and translation", re.IGNORECASE)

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
      if (document.querySelector('button[aria-label*="eave call" i]')) return true;
      if (window.__hermesMeetInstalled && document.querySelector(
          '[role="region"][aria-label*="aption" i], div[jsname="YSxPC"], div[jsname="tgaKEf"]')) return true;
      return !!document.querySelector('[aria-label*="articipants" i]');
    })();
    """

# English only — what Meet shows when the host denies or removes a guest.
_DENIED_PROBE_JS = r"""
    (() => {
      const text = document.body ? document.body.innerText || '' : '';
      return /You can't join this video call|You were removed from the meeting|No one responded to your request to join/i.test(text);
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


def _load_meet_config(out_dir: Optional[Path]) -> dict:
    """Load optional per-workspace settings from ``<out_dir>/../config.json``."""
    if not out_dir:
        return {}
    cfg_file = Path(out_dir).parent / "config.json"
    if not cfg_file.is_file():
        return {}
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        sys.stderr.write(f"[meet] config.json error: {e}\n")
        return {}


def _set_caption_language(page, target_lang: str = "Polish") -> bool:
    """Switch Meet caption language to *target_lang* (e.g. 'Polish') when the combobox is present."""
    cb = page.get_by_role("combobox", name=re.compile(r"Meeting language", re.IGNORECASE))
    if cb.count() == 0:
        sys.stderr.write("[captions] Meeting language combobox not found\n")
        return False
    txt = _quiet(cb.first.inner_text, timeout=1_000) or ""
    if target_lang.lower() in txt.lower():
        return True
    try:
        # Close any open popover (e.g. Captions and translation menu) that steals clicks
        _quiet(page.keyboard.press, "Escape")
        time.sleep(0.3)
        cap_region = page.locator('[role="region"][aria-label="Captions"]')
        if cap_region.count() > 0:
            _quiet(cap_region.first.hover, timeout=1_000)
        cb.first.scroll_into_view_if_needed(timeout=2_000)
        cb.first.click(timeout=3_000)
        time.sleep(0.6)
        opt = page.locator('[role="option"]').filter(has_text=re.compile(re.escape(target_lang), re.IGNORECASE))
        sys.stderr.write(f"[captions] lang='{txt.strip()}', polish opts={opt.count()}, vis={opt.first.is_visible() if opt.count() else False}\n")
        if opt.count() > 0 and not opt.first.is_visible():
            cb.first.click(force=True, timeout=3_000)
            time.sleep(0.6)
        if opt.count() > 0:
            if opt.first.is_visible():
                opt.first.scroll_into_view_if_needed(timeout=2_000)
                opt.first.click(timeout=3_000)
            else:
                opt.first.evaluate("el => el.click()")
            time.sleep(0.5)
            new_txt = _quiet(cb.first.inner_text, timeout=1_000) or ""
            sys.stderr.write(f"[captions] lang after click='{new_txt.strip()}'\n")
            return target_lang.lower() in new_txt.lower()
    except Exception as e:
        sys.stderr.write(f"[captions] _set_caption_language error: {e}\n")
    return False


def _enable_captions(page, out_dir: Optional[Path] = None) -> bool | None:
    """Turn live captions on with a trusted click on the toggle while it reads "Turn on captions".
    Handles Meet's newer "Captions and translation" submenu as well as the legacy direct button.
    True: they are on (the toggle offers "Turn off [live] captions"); False: clicked now, check again later;
    None: no toggle visible yet. Never clicks the toggle when it would turn captions off."""
    caption_lang = os.environ.get("HERMES_MEET_CAPTION_LANG")
    if caption_lang is None:
        caption_lang = str(_load_meet_config(out_dir).get("caption_lang", ""))
    caption_lang = caption_lang.strip()
    if (_visible(page.get_by_role("button", name=_CAPTIONS_OFF_RE)) is not None
            or _visible(page.locator('[role="region"][aria-label="Captions"]')) is not None):
        if caption_lang:
            return _set_caption_language(page, caption_lang)
        return True
    toggle = _visible(page.get_by_role("button", name=_CAPTIONS_ON_RE))
    if toggle is not None and _quiet(lambda: (toggle.click(timeout=3_000), True)):
        if caption_lang:
            time.sleep(1.5)
            return _set_caption_language(page, caption_lang)
        return False
    menu_btn = _visible(page.get_by_role("button", name=_CAPTIONS_MENU_RE))
    if menu_btn is not None and _quiet(lambda: (menu_btn.click(timeout=3_000), True)):
        time.sleep(0.5)
        if _visible(page.get_by_role("button", name=_CAPTIONS_OFF_RE)) is not None:
            if caption_lang:
                return _set_caption_language(page, caption_lang)
            return True
        sub_toggle = _visible(page.get_by_role("button", name=_CAPTIONS_ON_RE))
        if sub_toggle is not None and _quiet(lambda: (sub_toggle.click(timeout=3_000), True)):
            if caption_lang:
                time.sleep(1.5)
                return _set_caption_language(page, caption_lang)
            return False
    return None


def _join(page, cfg: _BotConfig, state: _BotState, timeout: float = 30.0, *, keep_mic: bool = False) -> None:
    """Fill the guest-name field, turn the camera (and, unless *keep_mic*, the mic) off, and click
    'Join now' / 'Ask to join' (the latter → lobby_waiting).
    Meet renders the pre-join buttons asynchronously after ``domcontentloaded``, so poll for up to
    *timeout* seconds instead of checking once — a single miss leaves the bot silently in the lobby."""
    deadline = time.time() + timeout
    while True:
        name_box = _visible(page.locator('input[aria-label*="name" i]'))
        if name_box is not None:
            _quiet(name_box.fill, cfg.guest_name, timeout=2_000)
        for label in ("Join now", "Switch here", "Ask to join"):
            btn = _visible(page.get_by_role("button", name=label, exact=False))
            if btn is not None:
                _mute_local_av(page, keep_mic=keep_mic)
            if btn is not None and _quiet(lambda: (btn.click(timeout=3_000), True)):
                if label == "Ask to join":
                    state.set(lobby_waiting=True)
                return
        if time.time() >= deadline:
            return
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


def _send_chat_message(page, text: str) -> bool:
    """Open Google Meet chat panel if needed, type *text*, and press Enter."""
    try:
        box = _visible(page.get_by_role("textbox", name=re.compile(r"Send a message", re.IGNORECASE)))
        if box is None:
            chat_btn = _visible(page.get_by_role("button", name=re.compile(r"Chat with everyone", re.IGNORECASE)))
            sys.stderr.write(f"[chat] chat_btn={chat_btn is not None}\n")
            if chat_btn is not None:
                chat_btn.click(timeout=3_000)
                time.sleep(0.8)
                box = _visible(page.get_by_role("textbox", name=re.compile(r"Send a message", re.IGNORECASE)))
                if box is None:
                    box = _visible(page.get_by_placeholder(re.compile(r"Send a message", re.IGNORECASE)))
        sys.stderr.write(f"[chat] box={box is not None}\n")
        if box is None:
            return False
        box.click(timeout=2_000)
        box.fill(text, timeout=3_000)
        time.sleep(0.3)
        send_btn = _visible(page.get_by_role("button", name=re.compile(r"Send a message", re.IGNORECASE)))
        if send_btn is not None:
            send_btn.click(timeout=2_000)
        else:
            box.press("Enter", timeout=2_000)
        sys.stderr.write("[chat] sent greeting\n")
        return True
    except Exception as e:
        sys.stderr.write(f"[chat] _send_chat_message error: {e}\n")
        return False


_CHAT_SCRAPE_JS = r"""
(defaultSelfName) => {
  const root = document.querySelector('div[jsname="xySENc"]');
  if (!root) return [];
  const out = [];
  root.querySelectorAll('[data-message-id]').forEach((msgEl) => {
    const id = msgEl.getAttribute('data-message-id') || '';
    const txtEl = msgEl.querySelector('div[jsname="dTKtvb"]') || msgEl;
    const text = (txtEl.innerText || '').trim();
    if (!text) return;
    let sender = '';
    const grp = msgEl.closest('div.Ss4fHf, div[jsname="Ypafjf"]');
    if (grp) {
      const hdr = grp.querySelector('div.HNucUd');
      if (hdr) {
        sender = Array.from(hdr.children)
          .filter(c => c.getAttribute('jsname') !== 'biJjHb')
          .map(c => (c.innerText || '').trim())
          .filter(Boolean)
          .join(' ');
      }
    }
    out.push({ id, sender: sender || defaultSelfName || 'Self', text });
  });
  return out;
}
"""


def _ensure_chat_open(page) -> bool:
    """Ensure Google Meet's chat side-panel is open so incoming chat messages appear in DOM."""
    if _quiet(page.evaluate, "() => !!document.querySelector('div[jsname=\"xySENc\"]')"):
        return True
    chat_btn = _visible(page.get_by_role("button", name=re.compile(r"Chat with everyone", re.IGNORECASE)))
    if chat_btn is not None:
        _quiet(chat_btn.click, timeout=3_000)
        time.sleep(0.5)
    return bool(_quiet(page.evaluate, "() => !!document.querySelector('div[jsname=\"xySENc\"]')"))


def _drain_chat_queue(page, out_dir: Path) -> None:
    q = out_dir / "chat_queue.jsonl"
    if not q.is_file():
        return
    try:
        lines = q.read_text(encoding="utf-8").splitlines()
        q.unlink(missing_ok=True)
    except Exception:
        return
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            text = str(json.loads(line).get("text", "")).strip()
        except Exception:
            text = ""
        if text:
            _send_chat_message(page, text)


def _drain_loop(page, cfg: _BotConfig, state: _BotState, rt: dict, stop_flag: dict) -> None:
    """Admission + caption drain loop until SIGTERM, duration expiry, lobby timeout/denial, the call
    ending (removed, ended, or everyone else gone for ``_ALONE_GRACE_S``) or page loss.
    Sets ``leave_reason`` for every exit but SIGTERM; triggers barge-in; mirrors realtime counters.
    Once admitted it turns captions on (retrying until the toggle reads "Turn off captions"); the mic is
    unmuted only for realtime. "Alone" counts only after someone else was seen in the call, so a bot
    that joins an empty call early waits for the others."""
    deadline = (time.time() + cfg.duration_s) if cfg.duration_s else None
    lobby_deadline = time.time() + cfg.lobby_timeout
    last_admission_check = last_captions_check = last_presence_check = last_chat_check = 0.0
    others_seen, alone_since = False, None
    realtime = bool(rt.get("enabled"))
    while not stop_flag["stop"]:
        now = time.time()
        if deadline and now > deadline:
            state.flush_pending_captions(force=True)
            state.set(leave_reason="duration_expired")
            return
        if state.in_call and (now - last_presence_check) > 3.0:
            last_presence_check = now
            out = _out_of_call(page)
            if out is not None:
                state.flush_pending_captions(force=True)
                state.set(leave_reason=out)
                return
            if _visible(page.get_by_text(_ALONE_TEXT_RE)) is None:
                others_seen, alone_since = True, None
            elif others_seen:
                alone_since = alone_since or now
                if now - alone_since >= _ALONE_GRACE_S:
                    state.flush_pending_captions(force=True)
                    state.set(leave_reason="alone")
                    return
        if not state.in_call and (now - last_admission_check) > 3.0:
            last_admission_check = now
            if not _in_lobby(page) and _probe(page, _ADMISSION_PROBE_JS):
                mic_state = _mute_local_av(page, keep_mic=realtime)  # again in the call: pre-join may have missed
                state.set(in_call=True, lobby_waiting=False, joined_at=now,
                          mic_state=_ensure_mic_on(page) if realtime else mic_state)
                greeting = os.environ.get("HERMES_MEET_GREETING")
                if greeting is None:
                    greeting = str(_load_meet_config(cfg.out_dir).get("greeting", ""))
                greeting = (greeting or "").strip()
                if greeting:
                    time.sleep(2.0)
                    _send_chat_message(page, greeting)
                else:
                    time.sleep(1.0)
                    _ensure_chat_open(page)
            elif now > lobby_deadline:
                waited = int(lobby_deadline - state.join_attempted_at) if state.join_attempted_at else 0
                state.set(error=f"lobby timeout — host never admitted the bot within {waited}s",
                          leave_reason="lobby_timeout")
                return
            elif _probe(page, _DENIED_PROBE_JS):
                state.set(error="host denied admission", leave_reason="denied")
                return
        if state.in_call and not state.captions_on and (now - last_captions_check) > 5.0:
            last_captions_check = now
            captions = _enable_captions(page, cfg.out_dir)
            if captions is not None:
                state.set(captions_on=captions, captions_enabled_attempted=True)
        if state.in_call:
            _drain_chat_queue(page, cfg.out_dir)
            if (now - last_chat_check) > 2.0:
                last_chat_check = now
                _ensure_chat_open(page)
                msgs = _quiet(page.evaluate, _CHAT_SCRAPE_JS, cfg.guest_name)
                if isinstance(msgs, list):
                    for m in msgs:
                        if isinstance(m, dict):
                            state.record_chat(str(m.get("id", "")), str(m.get("sender", "")), str(m.get("text", "")))
        try:
            queued = page.evaluate("window.__hermesMeetDrain && window.__hermesMeetDrain()")
            for entry in (e for e in (queued if isinstance(queued, list) else ()) if isinstance(e, dict)):
                speaker = str(entry.get("speaker", ""))
                state.record_caption(speaker=speaker, text=str(entry.get("text", "")))
                # Barge-in: a real human spoke while we may be generating audio.
                if (rt["session"] is not None and _looks_like_human_speaker(speaker, cfg.guest_name)
                        and _quiet(rt["session"].cancel_response)):
                    state.set(last_barge_in_at=now)
            state.flush_pending_captions(max_idle_s=2.5)
        except Exception:
            if page.is_closed():  # Meet reloaded or we got booted — exit rather than spin
                state.flush_pending_captions(force=True)
                state.set(leave_reason="page_closed")
                return
        if rt["session"] is not None:
            state.set(audio_bytes_out=rt["session"].audio_bytes_out,
                      last_audio_out_at=rt["session"].last_audio_out_at)
        time.sleep(1.0)
    state.flush_pending_captions(force=True)


_CONTEXT_ARGS = {
    "viewport": {"width": 1280, "height": 800},
    "locale": "en-US",
    "user_agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
    "permissions": ["microphone", "camera"]}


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
    auth_state = cfg.auth_state
    if not auth_state:
        try:
            from hermes_constants import get_hermes_home
            default_auth = Path(get_hermes_home()) / "workspace" / "meetings" / "auth.json"
            if default_auth.is_file():
                auth_state = str(default_auth)
        except Exception:
            pass
    if auth_state and Path(auth_state).is_file():
        context_args["storage_state"] = auth_state
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel="chromium", executable_path=chromium_executable(),
                headless=not cfg.headed, args=chrome_args,
            )
            context = browser.new_context(**context_args)
            page = context.new_page()
            try:
                page.goto(_force_english_ui(cfg.url), wait_until="domcontentloaded", timeout=30_000)
            except Exception as e:
                state.set(error=f"navigate failed: {e}", exited=True)
                return 4
            _join(page, cfg, state, keep_mic=rt["enabled"])
            try:
                page.evaluate(_CAPTION_OBSERVER_JS)
            except Exception as e:
                state.set(error=f"caption observer install failed: {e}")
            # in_call stays False until admission is confirmed by the drain loop.
            state.set(captioning=True, join_attempted_at=time.time())
            if rt["enabled"]:
                _start_realtime_speaker(rt, cfg, stop_flag, state)
            _drain_loop(page, cfg, state, rt, stop_flag)
            _quiet(page.evaluate, _LEAVE_CALL_JS)
            context.close()
            browser.close()
            _teardown_realtime(rt)
            state.set(in_call=False, captioning=False, exited=True)
            return 0
    except Exception as e:
        state.set(error=f"unhandled: {e}", exited=True)
        return 1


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
