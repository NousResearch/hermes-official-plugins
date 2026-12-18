"""Gateway-side RPC client for a remote meet node: one short-lived sync WebSocket per call, so
non-async tool handlers need no persistent connection. ``websockets`` is imported lazily."""

from __future__ import annotations

from typing import Any, Dict, Optional

from . import protocol as _proto

# The node's stop() waits up to 10 s for SIGTERM and 2 s after SIGKILL; a 10 s reply wait would
# report a timeout for a stop that is still finishing (#720).
_STOP_REPLY_TIMEOUT = 20.0


class NodeClient:
    """Thin synchronous WS client matching the server's request surface."""

    def __init__(self, url: str, token: str, timeout: float = 10.0) -> None:
        if not isinstance(url, str) or not url:
            raise ValueError("url must be a non-empty string")
        if not isinstance(token, str) or not token:
            raise ValueError("token must be a non-empty string")
        self.url = url
        self.token = token
        self.timeout = float(timeout)

    def _rpc(self, type: str, payload: dict[str, Any], reply_timeout: Optional[float] = None) -> dict[str, Any]:
        """Send one request, return its payload dict; RuntimeError on error envelope / id mismatch."""
        try:
            from websockets.sync.client import connect  # type: ignore
        except ImportError as exc:
            raise RuntimeError("NodeClient requires the 'websockets' package. "
                               "Install it with: pip install websockets") from exc
        req = _proto.make_request(type, self.token, payload)
        with connect(self.url, open_timeout=self.timeout, close_timeout=self.timeout) as ws:
            ws.send(_proto.encode(req))
            resp = _proto.decode(ws.recv(timeout=max(self.timeout, reply_timeout or 0.0)))
        if resp.get("type") == "error":
            raise RuntimeError(f"node error: {resp.get('error', '<unknown>')}")
        if resp.get("id") != req["id"]:
            raise RuntimeError(f"response id mismatch: sent {req['id']}, got {resp.get('id')!r}")
        payload_out = resp.get("payload")
        if not isinstance(payload_out, dict):  # pong envelopes also carry a dict payload
            raise RuntimeError("response missing payload dict")
        return payload_out

    def start_bot(self, url: str, guest_name: str = "Hermes Agent", duration: Optional[str] = None,
                  headed: bool = False, mode: str = "transcribe") -> dict[str, Any]:
        payload: dict[str, Any] = {"url": url, "guest_name": guest_name, "headed": bool(headed), "mode": mode}
        if duration is not None:
            payload["duration"] = duration
        return self._rpc("start_bot", payload, reply_timeout=_STOP_REPLY_TIMEOUT)  # replaces a running bot first

    def stop(self) -> dict[str, Any]:
        return self._rpc("stop", {}, reply_timeout=_STOP_REPLY_TIMEOUT)

    def status(self) -> dict[str, Any]:
        return self._rpc("status", {})

    def transcript(self, last: Optional[int] = None) -> dict[str, Any]:
        return self._rpc("transcript", {} if last is None else {"last": int(last)})

    def say(self, text: str) -> dict[str, Any]:
        return self._rpc("say", {"text": str(text)})

    def ping(self) -> dict[str, Any]:
        return self._rpc("ping", {})
