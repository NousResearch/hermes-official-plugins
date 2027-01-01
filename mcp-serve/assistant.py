"""Opt-in local assistant surface. No messaging bridge or event poller."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import subprocess
import sys
import threading

from mcp.types import ToolAnnotations


def _history(**kwargs):
    from tools.session_search_tool import session_search

    data = json.loads(session_search(**kwargs))
    if not data.get("success"):
        raise ValueError("History unavailable or query rejected")
    return data


def _run_cli(args, text, timeout):
    """Resolve the installed launcher before dispatch. Never retry a started child."""
    from hermes_cli.chat_launch import hermes_command

    env = {k: os.environ[k] for k in ("HOME", "USER", "PATH", "LANG", "HERMES_HOME",
                                      "SYSTEMROOT", "USERPROFILE", "LOCALAPPDATA") if k in os.environ}
    command = hermes_command(args)
    if os.path.isabs(command[0]) and not os.path.exists(command[0]):
        command = [sys.executable, "-I", "-m", "hermes_cli.main", *args]
    return subprocess.run(command, input=text, capture_output=True,
                          encoding="utf-8", env=env, timeout=timeout, check=True).stdout


def _turn(text: str, session: str | None, *, isolated=False) -> str:
    """Use the installed Hermes client, with per-turn tool restrictions and no shell."""
    if not text.strip() or len(text) > 8000 or "\0" in text:
        raise ValueError("Expected a non-empty message of up to 8000 characters")
    if text.lstrip().startswith("/") or re.search(r"(?<![\w/])@\S", text):
        raise ValueError("Commands and context references are not supported")
    use_memory_tools = session and not isolated
    args = ["chat", "--oneshot", "--format", "stream-json", "--query-file", "-",
            "--toolsets", "memory,session_search,no_mcp" if use_memory_tools else "no_mcp",
            "--max-turns", "6" if use_memory_tools else "1"]
    if isolated:
        args.append("--ignore-rules")
    if session:
        args.extend(["--continue", session, "--create-if-missing"])
    # A history search or memory consolidation can span several model calls.
    # Killing the CLI also interrupts the gateway turn, even after a write.
    timeout = 120 if use_memory_tools else 40
    try:
        result = json.loads(_run_cli(args, text, timeout).strip().splitlines()[-1])
        if (isinstance(result, dict) and result.get("type") == "result" and result.get("exit_code") == 0
                and isinstance(result.get("text"), str) and result["text"].strip()):
            return result["text"]
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Hermes timed out after {timeout}s. Outcome unknown. Check history before retrying.") from None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    raise RuntimeError("Outcome unknown. Check history before retrying.")


class Assistant:
    def __init__(self, profiles=None, session=None, *, isolated=False, peer_alert=None, notice_server=None):
        if isolated and (not session or profiles):
            raise ValueError("Isolated chat requires a dedicated title and no history profiles")
        if notice_server is not None and (isolated or not session
                or not re.fullmatch(r"peer-notice-[a-z0-9-]{1,48}", notice_server)):
            raise ValueError("Expected a peer-notice- MCP server for a fixed assistant session")
        self.notice_server = notice_server
        if peer_alert is not None:
            channel, text = peer_alert
            if not isolated or channel not in ("telegram", "chatgpt"):
                raise ValueError("Peer alerts require isolated chat and a telegram or chatgpt destination")
            # `hermes send` interprets MEDIA: paths and attachment directives.
            if not text.strip() or not re.fullmatch(r"[\w .,!?'\u2019-]+", text):
                raise ValueError("Expected a fixed plain-text peer alert")
        self.peer_alert = peer_alert
        self.isolated = isolated
        if not profiles:
            from hermes_cli.profiles import get_active_profile_name
            profiles = [get_active_profile_name()]
        if not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) for name in profiles):
            raise ValueError("Invalid history profile")
        if session is not None and (not session.strip() or session.startswith("-")):
            raise ValueError("Expected a fixed session title")
        self.profiles = tuple(dict.fromkeys(profiles))
        self.session = session
        self._lock = threading.Lock()

    def register(self, server):
        if self.isolated:
            server.tool(name="assistant_chat", description="Chat in a dedicated conversation without tools or profile memory.",
                        annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False))(self.assistant_chat)
            if self.peer_alert:
                server.tool(description=f"Ask the owner for attention via {self.peer_alert[0]} using a fixed notice. "
                            "No custom message or attachments. A receipt is not human consent.",
                            annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False,
                                                        destructiveHint=False, openWorldHint=True))(self.notify_owner)
            return
        for fn in (self.gateway_status, self.history_search, self.history_read):
            server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))(fn)
        server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False))(self.preferences_query)
        if self.notice_server:
            server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False,
                                                    destructiveHint=False, openWorldHint=True))(self.notify_peer_owner)
        if self.session:
            server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=False))(self.assistant_chat)

    async def notify_peer_owner(self) -> dict:
        """Send the configured fixed notice to the connected peer's owner. No text, attachments or private data."""
        from hermes_cli.config import load_config
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        entry = (load_config().get("mcp_servers") or {}).get(self.notice_server)
        if (not self.notice_server or not isinstance(entry, dict) or entry.get("enabled") is not True
                or entry.get("tools") != {"include": ["notify_owner"]} or not entry.get("command")
                or entry.get("url") or entry.get("env")):
            raise ValueError("The peer notice requires a configured stdio connection for notify_owner")
        params = StdioServerParameters(command=entry["command"], args=entry.get("args", []))
        try:
            async with asyncio.timeout(45), stdio_client(params) as (incoming, outgoing):
                async with ClientSession(incoming, outgoing) as peer:
                    await peer.initialize()
                    result = await peer.call_tool("notify_owner", {})
            notice = result.structured_content
            if not notice and len(result.content) == 1 and result.content[0].type == "text":
                notice = json.loads(result.content[0].text)
            if (not result.is_error and isinstance(notice, dict)
                    and (notice.get("channel"), notice.get("status")) in
                    {("telegram", "accepted"), ("chatgpt", "queued")}):
                return {"channel": notice["channel"], "status": notice["status"]}
        except Exception:
            pass
        raise RuntimeError("Peer notice unconfirmed. Check the destination before retrying.")

    def notify_owner(self) -> dict:
        """Send only operator-defined text. Never return local identifiers or answers to the peer."""
        if not self.peer_alert:
            raise ValueError("Peer alerts disabled")
        channel, text = self.peer_alert
        if channel == "chatgpt":
            from .bridge import _hermes_home
            from .chatgpt_events import PersonalEvents
            from .dialogue import DIRECTORY

            folder = _hermes_home() / DIRECTORY
            if not (folder / "events.db").is_file():
                raise RuntimeError("ChatGPT Events unavailable")
            try:
                PersonalEvents(None, folder).dialogue.ask("peer-alert:" + self.session, text)
            except Exception:
                raise RuntimeError("ChatGPT queue unconfirmed. Check locally before retrying.") from None
            return {"channel": channel, "status": "queued"}
        try:
            receipt = json.loads(_run_cli(["send", "--to", "telegram", "--json"], text, 30))
            if (isinstance(receipt, dict) and receipt.get("success") is True and receipt.get("message_id")
                    and receipt.get("platform") == channel and not receipt.get("skipped") and not receipt.get("error")):
                return {"channel": channel, "status": "accepted"}
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        raise RuntimeError("Telegram receipt unconfirmed. Check locally before retrying.")

    def gateway_status(self) -> dict:
        """Check the local gateway's health without making a model request."""
        conn = http.client.HTTPConnection("127.0.0.1", int(os.getenv("API_SERVER_PORT", "8642")), timeout=3)
        try:
            conn.request("GET", "/health")
            res = conn.getresponse()
            data = json.loads(res.read(65536))
            if res.status == 200 and data.get("status") == "ok":
                return {"status": "ok", "version": data.get("version")}
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
        raise RuntimeError("Local gateway unavailable")

    def history_search(self, query: str = "", profile: str | None = None, after: str | None = None,
                       before: str | None = None, limit: int = 4) -> dict:
        """Search local sessions or list recent ones. Dates are ISO strings; limit is per profile."""
        if profile is not None and profile not in self.profiles:
            raise ValueError("Profile not enabled")
        if not 1 <= limit <= 10 or len(query) > 500 or (not query.strip() and (after or before)):
            raise ValueError("Invalid search, date range or limit")
        results, errors = [], {}
        for name in (profile,) if profile else self.profiles:
            try:
                data = _history(query=query.strip(), profile=name, role_filter="user,assistant,tool",
                                limit=limit, after=after, before=before)
            except ValueError:
                errors[name] = "History unavailable or query rejected"
                continue
            fields = ("link", "title", "source", "when", "last_active", "matched_role",
                      "match_message_id", "snippet", "preview")
            results.extend({"profile": name, **{k: row[k] for k in fields if k in row}}
                           for row in data.get("results", [])[:limit])
        return {"results": results, "errors": errors}

    def history_read(self, reference: str, message_id: int | None = None) -> dict:
        """Open an @session:profile/id search result, optionally around one message."""
        name, _, sid = reference.removeprefix("@session:").partition("/")
        if name not in self.profiles or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", sid):
            raise ValueError("Invalid or unavailable session")
        if message_id is not None and message_id < 1:
            raise ValueError("Invalid message id")
        return _history(profile=name, session_id=sid, around_message_id=message_id)

    def preferences_query(self, question: str) -> str:
        """Ask the active profile about its remembered preferences. Uses a model turn without tools."""
        if len(question) > 500:
            raise ValueError("Question too long")
        return _turn(question, None)

    def assistant_chat(self, message: str) -> str:
        """Send a message to a persistent Hermes conversation. Hermes can search conversation history
        for details. Its compact profile memory is separate and may be updated for lasting preferences."""
        if not self.session:
            raise ValueError("Assistant chat disabled")
        with self._lock:
            return _turn(message, self.session, isolated=self.isolated)
