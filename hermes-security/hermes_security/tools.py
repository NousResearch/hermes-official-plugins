"""Bounded agent-facing results, without importing Hermes. Authorization is never an agent-tool input."""
from __future__ import annotations

import json
import logging
from typing import Callable

from .errors import SecurityError, ValidationError, PolicyDenied

logger = logging.getLogger(__name__)

MAX_RESULT_CHARS = 60_000
MAX_INPUT_BYTES = 2 * 1024 * 1024


_METHODS = {"start": "start_scan", "get": "get_scan"}
_AGENT_FORBIDDEN_START_OPTIONS = frozenset({
    "allow_tests", "allowLocalValidation", "safety_level", "user_authorized", "authorization_source",
})


def export_document(result):
    """Normalize the report library's byte export without lossy stringification."""
    if isinstance(result, tuple) and len(result) == 3:
        content, content_type, filename = result
        return {"content": content.decode("utf-8") if isinstance(content, bytes) else content,
                "content_type": content_type, "filename": filename}
    if isinstance(result, bytes):
        return {"content": result.decode("utf-8")}
    return result


def error_envelope(exc):
    """Expose expected domain errors; hide unexpected exception details."""
    if isinstance(exc, SecurityError):
        from .target.redact import redact_secrets
        message = redact_secrets(str(exc))[0][:1000]
        return {"ok": False, "error": {"code": exc.code, "message": message}}
    # Hidden from the chat, but logged so the cause is visible in the host log.
    logger.error("hermes-security: unexpected error", exc_info=(type(exc), exc, exc.__traceback__))
    return {"ok": False, "error": {"code": "internal_error", "message": "Security operation failed"}}


def _encode_ok(result):
    return json.dumps({"ok": True, "result": export_document(result)}, ensure_ascii=True, allow_nan=False)


def encode_result(result, *, args=None, cap=True):
    """Return valid JSON even when a result exceeds the model-facing limit."""
    raw = _encode_ok(result)
    if cap and len(raw) > MAX_RESULT_CHARS:
        args = args or {}
        # Do not cut JSON mid-string or suggest that omitted records were returned.
        envelope = {"ok": True, "truncated": True, "result_omitted": True,
                    "pagination_hint": "Use security_scan_get with section 'summary' for the scan header, then section 'packets' (or another section) with a smaller limit at the same offset; use CLI get or export --out for full output.",
                    "limit": max(1, args.get("limit", 50) // 2), "offset": args.get("offset", 0)}
        scan_id = args.get("scan_id")
        if not scan_id and isinstance(result, dict):
            scan_id = result.get("scanId", result.get("scan_id"))
        if isinstance(scan_id, str) and len(scan_id) <= 256:
            envelope["scan_id"] = scan_id
        if isinstance(result, dict):
            # Keep the small header fields (digest, methodology, submit instructions, packet IDs) so a
            # truncated start/get result is still actionable without the omitted bulk.
            header: dict = {k: v for k, v in result.items()
                            if isinstance(v, (str, int, float, bool)) and len(json.dumps(v)) <= 512}
            if isinstance(result.get("submit"), dict):
                header["submit"] = result["submit"]
            if isinstance(result.get("packets"), list):
                header["packetIds"] = [p.get("packetId") for p in result["packets"] if isinstance(p, dict)][:500]
            raw_header = json.dumps(export_document(header), ensure_ascii=True, allow_nan=False)
            if header and len(raw_header) <= 8_000:
                envelope["header"] = json.loads(raw_header)
        raw = json.dumps(envelope)
    return raw


def run_tool(suffix: str, args: dict, get_service: Callable, session_id: str = "") -> str:
    """Run one tool with the arguments the model sent and return its JSON envelope."""
    try:
        try:
            encoded = json.dumps(args, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise ValidationError("Arguments must contain finite JSON values") from None
        if len(encoded) > MAX_INPUT_BYTES:
            raise ValidationError("Arguments exceed the 2 MiB limit")
        opts = dict(args)
        if suffix == "start":
            # Defense in depth: even if a schema ever exposes these options again, an
            # agent tool can never turn on runtime execution or assert authority provenance.
            if _AGENT_FORBIDDEN_START_OPTIONS & opts.keys():
                raise PolicyDenied("runtime testing requires user authorization outside agent tools")
        if suffix == "record_validations":
            opts["user_authorized"] = False
        service = get_service()
        result = getattr(service, _METHODS.get(suffix, suffix))(**opts)
        # The session ID only links a newly started scan to its chat so automatic continue can find it.
        _after_call(service, suffix, args, result, session_id)
        return encode_result(_fit_coverage(suffix, args, result), args=args)
    except Exception as exc:
        return json.dumps(error_envelope(exc))


def _fit_coverage(suffix, args, result):
    """Coverage results drop their listed exclusions, keeping the counts, rather than be omitted at the tool cap."""
    if suffix == "get" and args.get("section") == "coverage":
        coverage = result
    elif suffix == "checkpoint" and isinstance(result, dict):
        coverage = result.get("coverage")
    else:
        return result
    files = coverage.get("files") if isinstance(coverage, dict) else None
    if not isinstance(files, dict) or not isinstance(files.get("excluded"), list) or not files["excluded"]:
        return result
    if len(_encode_ok(result)) <= MAX_RESULT_CHARS:
        return result
    coverage = {**coverage, "files": {**files, "excluded": [], "excludedTruncated": True}}
    return coverage if suffix == "get" else {**result, "coverage": coverage}


def _after_call(service, suffix, args, result, session_id):
    """Best-effort bookkeeping for automatic continue; never changes the tool result."""
    try:
        from . import recovery
        scan_id = args.get("scan_id")
        if scan_id is None and isinstance(args.get("payload"), dict):
            scan_id = args["payload"].get("scanId")
        if suffix == "start" and isinstance(result, dict):
            scan_id = result.get("scanId")
            if isinstance(session_id, str) and session_id and len(session_id) <= 200:
                service.link_session(scan_id, session_id)
        if isinstance(scan_id, str):
            recovery.note_activity(service, scan_id)
    except Exception:
        logger.debug("hermes-security: post-call bookkeeping failed", exc_info=True)
