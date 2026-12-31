"""CLI commands for the google_meet plugin (``hermes meet <subcommand>``).

  setup / install — preflight and install prerequisites
  auth            — open a browser to sign into Google, save storage state
  join <url>      — join a Meet URL (locally or on a remote node)
  status / transcript / transcript-api / say / stop — drive the active bot
  node            — remote node host management (see node/cli.py)
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from hermes_cli.browser_runtime import chromium_executable
from utils import atomic_json_write

from . import process_manager as pm
from .meet_bot import _is_safe_meet_url
from .node.cli import node_command, register_cli as _register_node_cli
from .official_transcript import MeetRestError, read_official_transcript, read_transcript_document
from .tools import resolve_node


def _auth_state_path() -> Path:
    return pm.auth_state_path()


def _describe_saved_auth(auth_path: Path) -> str:
    """Summarize saved Google auth file presence without claiming live session validity or echoing secrets."""
    if not auth_path.is_file():
        return "not saved — run: hermes meet auth"
    try:
        data = json.loads(auth_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return f"saved file unreadable or invalid JSON ({auth_path}) — re-run: hermes meet auth"
    cookies = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(cookies, list) or not cookies:
        return f"saved file missing cookies ({auth_path}) — re-run: hermes meet auth"
    return (
        f"saved ({auth_path}; file present, live session validity not verified — "
        "re-run `hermes meet auth` if Meet asks to verify your account)"
    )


# ``hermes meet <sub>`` in help order.
_SUBCOMMAND_HELP = (
    ("setup", "Preflight: playwright, chromium, auth"),
    ("install", "Install prerequisites (Python dependencies, Chromium, platform audio tools)"),
    ("auth", "Sign in to Google and save session state"),
    ("join", "Join a Meet URL"),
    ("status", "Print current Meet bot state"),
    ("transcript", "Print local captions or a Google Meet transcript text export"),
    ("transcript-api", "Read an official transcript through the Google Meet REST API"),
    ("say", "Speak text in an active realtime meeting"),
    ("stop", "Leave the current meeting"),
    ("node", "Manage remote meet node hosts (run/list/approve/remove/status/ping)"))


def register_cli(subparser: argparse.ArgumentParser) -> None:
    """Build the ``hermes meet`` argparse tree (called at plugin load time)."""
    subs = subparser.add_subparsers(dest="meet_command")
    p = {name: subs.add_parser(name, help=help_) for name, help_ in _SUBCOMMAND_HELP}
    p["install"].add_argument("--realtime", action="store_true",
                              help="Also install realtime audio tools (pulseaudio-utils on Linux, BlackHole+ffmpeg on macOS). Installs system packages (apt-get as root, or brew) after a prompt.")
    p["install"].add_argument("--yes", "-y", action="store_true",
                              help="Answer yes to all prompts (use with care: system packages get installed without asking).")
    p["join"].add_argument("url", help="https://meet.google.com/...")
    p["join"].add_argument("--guest-name", default="")
    p["join"].add_argument("--duration", default=None, help="e.g. 30m, 2h, 90s")
    p["join"].add_argument("--headed", action="store_true", help="show browser")
    p["join"].add_argument("--mode", choices=("transcribe", "realtime"), default="transcribe",
                           help="transcribe (default, listen-only) or realtime (speak via OpenAI Realtime)")
    p["join"].add_argument("--node", default=None,
                           help="remote node name, or 'auto' to use the sole registered node")
    p["transcript"].add_argument("--last", type=int, default=None)
    p["transcript"].add_argument("--google-doc-text", type=Path, metavar="FILE",
                                 help="Read an English Google Meet transcript exported as UTF-8 plain text")
    p["transcript-api"].add_argument("--conference-record", required=True,
                                     help="Google Meet conference record ID (not the meet.google.com code)")
    p["transcript-api"].add_argument("--transcript", default=None,
                                     help="Optional Google Meet transcript ID. Default: newest transcript")
    p["transcript-api"].add_argument("--last", type=int, default=None,
                                     help="Print only the last N transcript entries")
    p["say"].add_argument("text", help="what to say")
    p["say"].add_argument("--node", default=None)
    _register_node_cli(p["node"])
    subparser.set_defaults(func=meet_command)


_DISPATCH = {
    "setup": lambda a: _cmd_setup(),
    "install": lambda a: _cmd_install(realtime=bool(a.realtime), assume_yes=bool(a.yes)),
    "auth": lambda a: _cmd_auth(),
    "join": lambda a: _cmd_join(url=a.url, guest_name=a.guest_name, duration=a.duration, headed=a.headed,
                                mode=a.mode, node=a.node),
    "status": lambda a: _print_result(pm.status()),
    "transcript": lambda a: _cmd_transcript(last=a.last, document=a.google_doc_text),
    "transcript-api": lambda a: _cmd_transcript_api(
        conference_record=a.conference_record, transcript_id=a.transcript, last=a.last),
    "say": lambda a: _cmd_say(text=a.text, node=a.node),
    "stop": lambda a: _print_result(pm.stop(reason="hermes meet stop")),
    "node": node_command}  # node subparsers are required=True, so a sub-command is always present


def meet_command(args: argparse.Namespace) -> int:
    sub = args.meet_command
    if not sub:
        print("usage: hermes meet {setup,auth,join,status,transcript,say,stop,node}")
        return 2
    handler = _DISPATCH.get(sub)
    if handler is None:
        print(f"unknown subcommand: {sub}")
        return 2
    return handler(args)


def _cmd_setup() -> int:
    print("google_meet preflight\n---------------------")
    system = platform.system()
    system_ok = system in {"Linux", "Darwin"}
    print(f"  platform       : {system}  [{'ok' if system_ok else 'unsupported'}]")
    pw_ok = importlib.util.find_spec("playwright") is not None
    print("  playwright     : " + ("installed" if pw_ok else "NOT installed — run: hermes meet install"))
    chromium_ok, chromium_msg = False, "unknown"
    if pw_ok:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                exe = chromium_executable() or p.chromium.executable_path
            chromium_ok = bool(exe and Path(exe).exists())
            chromium_msg = f"ok ({exe})" if chromium_ok else "not installed — run: hermes meet install"
        except Exception as e:
            chromium_msg = f"probe failed: {e}"
    print(f"  chromium       : {chromium_msg}")
    auth_path = _auth_state_path()
    print("  google auth    : " + _describe_saved_auth(auth_path))
    print()
    all_ok = system_ok and pw_ok and chromium_ok
    print("ready. Join a meeting:  hermes meet join https://meet.google.com/abc-defg-hij" if all_ok
          else "not ready yet — fix the items above.")
    return 0 if all_ok else 1


def _cmd_install(*, realtime: bool, assume_yes: bool) -> int:
    """PM dependencies + Chromium; ``--realtime`` adds platform audio tools.
    Prompts before system package-manager invocations unless ``--yes``."""
    system = platform.system()
    if system not in {"Linux", "Darwin"}:
        print(f"google_meet install: {system} is not supported (linux/macos only)")
        return 1

    def _install_pkgs(prompt: str, cmd: list[str], fail_msg: str) -> None:
        """Confirm (unless --yes) then run a package-manager command, reporting failure."""
        try:
            ok = assume_yes or input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes"}
        except EOFError:
            ok = False
        if not ok:
            print("  skipped (you can run it manually later)")
            return
        print(f"  $ {' '.join(cmd)}")
        # sudo/brew may prompt on the tty; the user explicitly confirmed above.
        if subprocess.run(cmd, check=False, stdin=None).returncode != 0:
            print(fail_msg)

    print("google_meet install\n-------------------")
    print("\n[1/3] Python dependencies (installed with the plugin)")
    missing = [name for name in ("playwright", "websockets") if importlib.util.find_spec(name) is None]
    if missing:
        print(f"  missing: {', '.join(missing)} — run: hermes pm repair, then restart Hermes")
        return 1
    print("  ok")
    print("\n[2/3] PM-managed Chromium")
    import pm as package_manager
    try:
        package_manager.ensure("chromium", explicit=True)
    except Exception as exc:
        print(f"  Chromium install failed: {exc}")
        return 1
    if not realtime:
        print("\n[3/3] skipped (pass --realtime to install audio tooling too)")
    else:
        print("\n[3/3] realtime audio deps")
        if system == "Linux":
            if shutil.which("paplay") and shutil.which("pactl"):
                print("  pulseaudio-utils already installed.")
            else:
                _install_pkgs("  install pulseaudio-utils with apt-get, as root?",
                              ["sudo", "apt-get", "install", "-y", "pulseaudio-utils"],
                              "  apt install failed — install pulseaudio-utils manually")
        elif system == "Darwin":
            try:
                have_bh = "BlackHole" in subprocess.check_output(
                    ["system_profiler", "SPAudioDataType"], text=True, encoding='utf-8', errors='replace',
                    stdin=subprocess.DEVNULL)
            except Exception:
                have_bh = False
            needs = [pkg for pkg, have in (("blackhole-2ch", have_bh), ("ffmpeg", shutil.which("ffmpeg"))) if not have]
            if not needs:
                print("  BlackHole and ffmpeg already installed.")
            elif not shutil.which("brew"):
                print("  missing: " + ", ".join(needs) + "\n"
                      "  install Homebrew first (https://brew.sh) or install the packages manually.")
            else:
                _install_pkgs(f"  install via brew: {' '.join(needs)}?", ["brew", "install", *needs],
                              "  brew install failed — install them manually")
            print("\n  NOTE: macOS does not auto-route audio. Open\n    System Settings → Sound → "
                  "Input\n  and select 'BlackHole 2ch' before starting a realtime meeting.\n  "
                  "hermes will not switch your default input for you.")
    print("\ndone. verify with: hermes meet setup")
    return 0


_SIGN_IN_URL = "https://accounts.google.com/"
_COOKIE_FLUSH_S = 32  # Chromium writes new cookies to disk every 30 s, and not when it is told to quit


def _sign_in_browser(pw) -> str:
    """The browser to sign in with: Google Chrome when installed, else the bot's Chromium."""
    mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    return (shutil.which("google-chrome") or shutil.which("google-chrome-stable")
            or (str(mac_chrome) if mac_chrome.is_file() else None)
            or chromium_executable() or pw.chromium.executable_path)


def _cmd_auth() -> int:
    """Let the user sign in to Google in an ordinary browser window, then save its storage_state.

    Google refuses a sign-in inside a browser that Playwright drives ("This browser or app may not be
    secure", #703). So the window is started like any other, on an empty profile of its own, and
    Playwright only opens that profile afterwards, to read the session out of it."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("playwright is not installed. Run: hermes meet install")
        return 1
    path = _auth_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # mkdtemp makes the profile 0700; it holds the signed-in session until it is deleted here.
        with tempfile.TemporaryDirectory(prefix=".sign-in-", dir=path.parent, ignore_cleanup_errors=True) as profile, \
                sync_playwright() as pw:
            browser = _sign_in_browser(pw)
            # Playwright always uses these two; the window needs them too, or its cookies cannot be read back.
            args = [browser, f"--user-data-dir={profile}", "--password-store=basic", "--use-mock-keychain",
                    "--no-first-run", "--no-default-browser-check"]
            if sys.platform == "linux" and "chrom" in Path(browser).name and "google-chrome" not in browser:
                args.append("--no-sandbox")  # a downloaded Chromium has no setuid sandbox; the bot runs it this way too
            print("opening a browser window with an empty profile. Sign in to Google there, then return here.")
            window = subprocess.Popen([*args, _SIGN_IN_URL], stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                with contextlib.suppress(EOFError):
                    input("press Enter after you've signed in (this closes the window) ... ")
                if window.poll() is None:
                    print("saving the session, about half a minute ...")
                    time.sleep(_COOKIE_FLUSH_S)
            finally:
                if window.poll() is None:
                    window.terminate()
                try:
                    window.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    window.kill()
                    window.wait()
            context = pw.chromium.launch_persistent_context(profile, executable_path=browser, headless=True)
            state = context.storage_state()
            context.close()
    except Exception as e:
        print(f"auth failed: {e}")
        return 1
    if not any(c.get("name") == "SID" and str(c.get("domain", "")).endswith("google.com") for c in state["cookies"]):
        print("no Google sign-in found in that window, so nothing was saved. Run `hermes meet auth` again on a "
              "machine with a desktop, and press Enter only once your Google account page shows.")
        return 1
    # Session cookies = a full Google sign-in: never write them at umask.
    atomic_json_write(path, state, mode=0o600)
    print(f"saved to {path}. you can now run: hermes meet join <url>")
    return 0


def _print_result(res: dict) -> int:
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def _remote(node: str, op: str, call) -> int:
    """Run *call(client)* against the registered node *node* and print the result."""
    try:
        client, name = resolve_node(node)
    except ImportError as e:
        print(f"node module unavailable: {e}")
        return 1
    if client is None:
        print(f"no registered node matches {node!r}")
        return 1
    try:
        res = call(client)
    except Exception as e:
        print(f"remote {op} failed: {e}")
        return 1
    return _print_result({"node": name, **res})


def _cmd_join(url: str, *, guest_name: str, duration: Optional[str], headed: bool,
              mode: str = "transcribe", node: Optional[str] = None) -> int:
    if not _is_safe_meet_url(url):
        print(f"refusing: not a meet.google.com URL: {url}")
        return 2
    guest_name = (guest_name or "").strip() or pm.plugin_setting("guest_name") or "Hermes Agent"
    if node:
        return _remote(node, "start_bot", lambda c: c.start_bot(
            url=url, guest_name=guest_name, duration=duration, headed=headed, mode=mode))
    auth = _auth_state_path()
    return _print_result(pm.start(url=url, headed=headed, guest_name=guest_name, duration=duration,
                                  auth_state=str(auth) if auth.is_file() else None, mode=mode))


def _cmd_say(text: str, node: Optional[str] = None) -> int:
    if not (text or "").strip():
        print("refusing: empty text")
        return 2
    if node:
        return _remote(node, "say", lambda c: c.say(text))
    return _print_result(pm.enqueue_say(text))


def _cmd_transcript(last: Optional[int], document: Optional[Path] = None) -> int:
    if document is not None:
        try:
            lines = read_transcript_document(document, last=last)
        except MeetRestError as exc:
            print(f"official transcript unavailable: {exc}")
            return 1
        except (OSError, UnicodeError):
            print("Could not read the local UTF-8 transcript document")
            return 1
        for line in lines:
            print(line)
        return 0
    res = pm.transcript(last=last)
    if not res.get("ok"):
        return _print_result(res)
    for ln in res.get("lines", []):
        print(ln)
    return 0


def _cmd_transcript_api(conference_record: str, transcript_id: Optional[str], last: Optional[int]) -> int:
    try:
        result = read_official_transcript(conference_record, transcript_id=transcript_id, last=last)
    except MeetRestError as exc:
        print(f"official transcript unavailable: {exc}")
        return 1
    if result["text"]:
        print(result["text"])
    else:
        print("The official transcript is available but has no readable entries.")
    return 0

if __name__ == "__main__":  # pragma: no cover
    parser = argparse.ArgumentParser(prog="hermes meet")
    register_cli(parser)
    sys.exit(meet_command(parser.parse_args()))
