"""Request-scoped Claude Code transport with host-owned HTTP admission."""
from __future__ import annotations

import asyncio
import atexit
import base64
import binascii
import contextvars
import copy
from collections import OrderedDict, deque
from contextlib import suppress
import hashlib
import inspect
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import weakref
from types import ModuleType, SimpleNamespace

try:
    from . import concurrency
    from .admission import steer_tail
    from .cli_facts import npm_modules
    from .cli_update import update_hint
    from .model_catalog import accepts_thinking_disable, names_foreign_model, native_model, supported_effort, supports_adaptive_thinking
    from .process_tree import kill_process_tree, own_process_group, unreaped
    from .directsdk_setup import (
        CONSOLE_KEY_HINT, ClaudeCodeLoggedOut, INSTALL_HINT, installed_facts, logged_out_message, _MIN_CLAUDE_VERSION, missing_hint, _resolve as resolve_claude,
        apply_config_dir, apply_login, apply_pool_login, is_console_api_key, pool_login,
        apply_traffic_policy, check_extra_usage, claude_version, drop_api_credentials, egress_env, login_confirmed_signed_in,
        max_concurrent, note_version, observe_rate_limit, pool_has_another_login, version_key, reap_orphaned_refresh_lock,
        refresh_in_flight, relay, resolve_upstream, scrub_hermes_internal_env, session_settings, session_idle_seconds,
        session_min_rounds, session_tested, session_versions, Upstream, wait_out_refresh)
except ImportError:
    import concurrency
    from admission import steer_tail
    from cli_facts import npm_modules
    from cli_update import update_hint
    from model_catalog import accepts_thinking_disable, names_foreign_model, native_model, supported_effort, supports_adaptive_thinking
    from process_tree import kill_process_tree, own_process_group, unreaped
    from directsdk_setup import (
        CONSOLE_KEY_HINT, ClaudeCodeLoggedOut, INSTALL_HINT, installed_facts, logged_out_message, _MIN_CLAUDE_VERSION, missing_hint, _resolve as resolve_claude,
        apply_config_dir, apply_login, apply_pool_login, is_console_api_key, pool_login,
        apply_traffic_policy, check_extra_usage, claude_version, drop_api_credentials, egress_env, login_confirmed_signed_in,
        max_concurrent, note_version, observe_rate_limit, pool_has_another_login, version_key, reap_orphaned_refresh_lock,
        refresh_in_flight, relay, resolve_upstream, scrub_hermes_internal_env, session_settings, session_idle_seconds,
        session_min_rounds, session_tested, session_versions, Upstream, wait_out_refresh)


logger = logging.getLogger(__name__)

# Read at import and written next to each request's tools.json: Hermes imports this module from a frozen copy in
# the temp directory, and a temp cleaner can remove that copy while the process runs (hermes-agent#156493).
INERT_MCP = Path(__file__).with_name('inert_mcp.py').read_text(encoding='utf-8')



# Hermes picks retry vs fallback from an error's status_code (main loop and auxiliary ladder alike).
class ClaudeCodeMissing(RuntimeError):
    """The official Claude Code CLI this transport drives is not installed (or not on PATH)."""
    status_code = 503


def _request_id(value):
    """Only a bounded opaque ID may enter diagnostics, never arbitrary header contents."""
    return value if isinstance(value, str) and re.fullmatch(r'req_[A-Za-z0-9_-]{1,124}', value) else None


CACHE_WRITE_TIERS = ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')


def cache_write_tiers(usage):
    """The API's split of a request's cache writes by tier (``usage.cache_creation``), its two counts only.

    A counter native did not report, or reported as anything but a count, stays absent: unknown, never 0.
    """
    creation = usage.get('cache_creation')
    if not isinstance(creation, dict):
        return {}
    return {key: n for key in CACHE_WRITE_TIERS if type(n := creation.get(key)) is int and n >= 0}


# Anthropic's 400 when a model needs a newer Claude Code than the one that sent the request.
CLI_TOO_OLD = re.compile(r'version\s+\S+\s+or\s+(?:newer|later|higher)\s+is\s+required'
                         r'|claude code\b.{0,80}\bdoes not support this model', re.IGNORECASE)
CLI_TOO_OLD_HINT = 'This model needs a newer Claude Code: run `%s`, then send your message again.'


class ClaudeAPIError(RuntimeError):
    """A failed upstream or native-answered request; status_code is None when there is no HTTP equivalent."""

    def __init__(self, message, status_code=None, *, request_id=None, resets_at=None, plan_window=None, cli=None):
        if status_code == 400 and CLI_TOO_OLD.search(message):
            message = CLI_TOO_OLD_HINT % update_hint(cli) + ' ' + message
        request_id = _request_id(request_id)
        if request_id:
            message += f' (request_id={request_id})'
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id
        # Core reads a limit's reopening (epoch seconds) from body['resets_at']; native's own text names a
        # clock time (`resets 3:45pm`) that core cannot parse.
        self.body = {'resets_at': resets_at} if resets_at else None
        # The rejected window's own headers, where Hermes reads every provider's: a spent plan window moves a pooled
        # login on this first 429 (retrying the used-up login only repeats the answer). No other header rides along.
        if plan_window:
            self.response = SimpleNamespace(status_code=status_code, headers=dict(plan_window), text='',
                                            json=lambda: {})


# The relay records a transport failure as an exception class name (``UpstreamIdle``,
# ``ConnectionResetError``). Core's classifier reads the message, not this plugin's types, so a
# status-less wrapper used to reach it as an unclassifiable error: no same-provider retry, no
# fallback, and no compression network-failure guard (#396). Name the failure with wording core
# already matches, keeping the original label for reports. Mid-stream failures use core's
# premature-close wording, never its server-disconnect wording: on a large session with a
# non-reasoning model core reads a disconnect as a probable context overflow and compresses.
_TRANSPORT_PHRASES = {
    "UpstreamIdle": "response ended prematurely",
    "ConnectionResetError": "connection reset",
    "ConnectionAbortedError": "connection reset",
    "RemoteDisconnected": "connection reset",  # hung up without answering
    "BrokenPipeError": "connection reset",
    "RemoteProtocolError": "response ended prematurely",
    "LocalProtocolError": "response ended prematurely",
    "IncompleteRead": "response ended prematurely",
    "ConnectionRefusedError": "connection refused",
    # A plain OSError carries its network errno in the label (admission.failure_label), and a failed name
    # lookup is socket.gaierror: connect failures, never a disconnect (#549).
    "ENETUNREACH": "network is unreachable",
    "ENETDOWN": "network is unreachable",
    "EHOSTUNREACH": "no route to host",
    "EHOSTDOWN": "no route to host",
    "ENETRESET": "connection reset",
    "gaierror": "getaddrinfo failed",
    "SSLError": "connection reset",
    "SSLEOFError": "connection reset",
    "SSLZeroReturnError": "connection reset",
    "TimeoutError": "timed out",
    "socket.timeout": "timed out",
}


def transport_phrase(failure):
    """Canonical transport wording for a relay failure label, or "" when it names no transport."""
    if not isinstance(failure, str) or not failure:
        return ""
    return _TRANSPORT_PHRASES.get(failure.rsplit(".", 1)[-1], "")


class RequestRejected(ValueError):
    """A request this transport cannot serve, refused before Claude Code starts: the same input fails every time."""


class ClaudeModelNotFound(RequestRejected):
    """Another vendor's model id (`gpt-5.1`, `gemini-3-pro`), refused before Claude Code starts.

    Native has no route for it: it would spawn and send the turn upstream only for Anthropic's 404, which core
    reads as an unknown, retryable error. The profile classifies this type as `model_not_found`.
    """
    status_code = 404

    def __init__(self, model):
        super().__init__(f'Model not found for provider claude-subscription-directsdk-experimental: {model!r} '
                         'is not a Claude model')


# Native's own error codes for errors it answers without a relayed upstream status.
NATIVE_ERROR_STATUS = {
    'rate_limit': 429,  # plan/session limit ("You've hit your session limit")
    'billing_error': 402,
    'authentication_failed': 401,
    'overloaded': 529,
    'server_error': 503,  # native's code for capacity, 5xx and OAuth-refresh races: transient
}

# An error Anthropic sends inside a 200 stream, by the status it gives the same error before the headers.
STREAM_ERROR_STATUS = {'rate_limit_error': 429, 'overloaded_error': 529, 'api_error': 500, 'timeout_error': 504}


CARRIER = 'claude-subscription-directsdk-experimental.native_assistant'
PREFIX = 'mcp__hermes__'


class Object(SimpleNamespace):
    def model_dump(self, **_):
        def unpack(v):
            if isinstance(v, Object):
                return {k: unpack(x) for k, x in vars(v).items()}
            if isinstance(v, list):
                return [unpack(x) for x in v]
            return copy.deepcopy(v)
        return unpack(self)


def obj(value):
    if isinstance(value, dict):
        return Object(**{k: copy.deepcopy(v) if k in ('reasoning_details', 'native_usage') else obj(v) for k, v in value.items()})
    if isinstance(value, list):
        return [obj(v) for v in value]
    return value


_UNPARSED_ARGUMENTS_CAP = 2000


def _parse_tool_arguments(args):
    """Parse tool_calls[].function.arguments; degrade malformed JSON into a bounded dict so history stays sendable."""
    if not isinstance(args, str):
        return args
    try:
        parsed = json.loads(args)
    except ValueError as err:
        logger.warning('Malformed JSON in assistant tool_calls arguments (%s); preserving bounded raw text', err)
        return {'_unparsed_arguments': args[:_UNPARSED_ARGUMENTS_CAP]}
    if not isinstance(parsed, dict):
        # A tool_use input must be an object: a list or scalar would 400 every retry of the same history.
        logger.warning('Assistant tool_calls arguments are JSON %s, not an object; preserving bounded raw text',
                       type(parsed).__name__)
        return {'_unparsed_arguments': args[:_UNPARSED_ARGUMENTS_CAP]}
    return parsed


def projection(message):
    calls = []
    for tc in message.get('tool_calls') or []:
        f = tc['function']
        calls.append({'id': tc['id'], 'name': f['name'],
                      'input': _parse_tool_arguments(f['arguments'])})
    return {'content': (message.get('content') or '').strip(), 'tool_calls': calls}


_ANTHROPIC_IMAGE_MEDIA_TYPES = frozenset({'image/jpeg', 'image/png', 'image/gif', 'image/webp'})
_DATA_BASE64_URL_RE = re.compile(r'^data:([^,]*?);base64,(.*)$', re.IGNORECASE | re.DOTALL)
_IMAGE_MAGIC = (
    (((0, b'\x89PNG\r\n\x1a\n'),), 'image/png'),
    (((0, b'\xff\xd8\xff'),), 'image/jpeg'),
    (((0, b'GIF87a'),), 'image/gif'),
    (((0, b'GIF89a'),), 'image/gif'),
    (((0, b'RIFF'), (8, b'WEBP')), 'image/webp'),
    (((0, b'BM'),), 'image/bmp'),
    (((0, b'II*\x00'),), 'image/tiff'),
    (((0, b'MM\x00*'),), 'image/tiff'),
    (((0, b'\x00\x00\x01\x00'),), 'image/x-icon'),
)
_AVIF_BRANDS = frozenset({b'avif', b'avis', b'av01'})
_HEIC_BRANDS = frozenset({b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1', b'heim', b'heis'})


def _decode_base64_prefix(data):
    """Decode only the leading bytes needed for magic-byte sniffing; None if empty or invalid."""
    if not isinstance(data, str):
        return None
    stripped = data.lstrip()
    sliced = len(stripped) > 1024
    head = ''.join(stripped[:1024].split())
    if sliced:
        head = head[:(min(len(head), 768) // 4) * 4]
    if not head:
        return None
    try:
        return base64.b64decode(head, validate=True)
    except (binascii.Error, ValueError):
        return None


def _sniff_image_media_type(raw):
    """Detect image MIME from magic bytes; None when unrecognised."""
    if not raw:
        return None
    for conditions, mime in _IMAGE_MAGIC:
        if all(raw[off:off + len(sig)] == sig for off, sig in conditions):
            return mime
    if len(raw) >= 12 and raw[4:8] == b'ftyp':
        box_size = int.from_bytes(raw[:4], 'big')
        limit = 16 if box_size < 16 else min(box_size, len(raw))
        brands = {raw[8:12]} | {raw[i:i + 4] for i in range(16, limit - 3, 4)}
        if brands & _AVIF_BRANDS:
            return 'image/avif'
        if brands & _HEIC_BRANDS:
            return 'image/heic'
    head = raw[:512].lstrip(b'\xef\xbb\xbf \t\r\n').lower()
    if head.startswith((b'<?xml', b'<svg')) and b'<svg' in head:
        return 'image/svg+xml'
    return None


def _normalize_declared_media_type(media):
    if not isinstance(media, str):
        return ''
    cleaned = media.split(';', 1)[0].strip().lower()
    return 'image/jpeg' if cleaned == 'image/jpg' else cleaned


def _normalize_base64_image(media, data, *, template=None):
    """Match base64 image media_type to actual bytes, or degrade unsendable images to a text hint
    so one mislabeled/unsupported image in history does not hard-400 every later turn."""
    declared = _normalize_declared_media_type(media)
    raw = _decode_base64_prefix(data)
    if raw is None:
        hint = {'type': 'text', 'text': '[Image not attached: invalid base64 image data.]'}
        if template and 'cache_control' in template:
            hint['cache_control'] = copy.deepcopy(template['cache_control'])
        return hint
    effective = _sniff_image_media_type(raw) or declared
    if effective not in _ANTHROPIC_IMAGE_MEDIA_TYPES:
        hint = {'type': 'text', 'text': f'[Image not attached: unsupported image format ({effective or "unknown"}).]'}
        if template and 'cache_control' in template:
            hint['cache_control'] = copy.deepcopy(template['cache_control'])
        return hint
    if template is not None:
        out = copy.deepcopy(template)
        out['source']['media_type'] = effective
        return out
    return {'type': 'image', 'source': {'type': 'base64', 'media_type': effective, 'data': data}}


def content_blocks(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}] if content else []
    result = []
    for block in content:
        kind = block.get('type')
        if kind == 'text':
            result.append(copy.deepcopy(block))
        elif kind == 'image_url':
            url = block['image_url']['url']
            if not isinstance(url, str):
                # A malformed value must take the plugin's rejection path, not raise a raw
                # TypeError/AttributeError/KeyError out of the URL prefix check below.
                raise RequestRejected('Only base64 data image_url inputs are supported')
            if url[:8].lower().startswith(('http://', 'https://')):
                # Native routing passes remote URLs through; the transport never fetches. A hint
                # keeps the turn alive where an error would fail every retry of the same history.
                result.append({'type': 'text', 'text': f'[Image not attached: remote URL {url}. '
                               'Call vision_analyze with this URL to see it.]'})
                continue
            match = _DATA_BASE64_URL_RE.match(url)
            if not match:
                raise RequestRejected('Only base64 data image_url inputs are supported')
            result.append(_normalize_base64_image(match.group(1), match.group(2)))
        elif kind == 'image':
            source = block.get('source')
            if isinstance(source, dict) and source.get('type') == 'base64':
                result.append(_normalize_base64_image(source.get('media_type'), source.get('data'), template=block))
            else:
                result.append(copy.deepcopy(block))
        elif kind == 'tool_result':
            copied = copy.deepcopy(block)
            if isinstance(copied.get('content'), list):
                # Native tool results also allow search_result and tool_reference, which
                # aren't top-level inputs. Only apply the image conversion to images.
                for i, part in enumerate(copied['content']):
                    if isinstance(part, dict) and part.get('type') in ('image', 'image_url'):
                        copied['content'][i] = content_blocks([part])[0]
            result.append(copied)
        elif kind == 'document':
            result.append(copy.deepcopy(block))
        else:
            raise RequestRejected(f'Unsupported content block: {kind}')
    return result


def conversation_session_id(system, frames):
    """A native session id that stays the same for every request of one conversation.

    Derived from what the conversation starts with (the system prompt and the first frame), which every
    request replays unchanged until compaction rewrites the history (a cache boundary anyway)."""
    first = frames[0]['message'] if frames else None
    digest = hashlib.sha256(json.dumps([system, first], sort_keys=True, ensure_ascii=False).encode('utf-8')).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


def _normalize_history_tool_ids(frames):
    """Map foreign IDs only on the outgoing wire; keep calls/results paired.

    Anthropic rejects IDs containing e.g. ':' from another provider's history.
    Preserve valid native IDs (and signed replay blocks), reserve them before
    assigning deterministic foreign IDs, and avoid collisions in this request.
    Never rewrite the source history, tool arguments, or result bodies.
    """
    references = []
    for frame in frames:
        for block in frame['message']['content']:
            field = {'tool_use': 'id', 'tool_result': 'tool_use_id'}.get(block.get('type'))
            if field is None:
                continue
            tool_id = block.get(field)
            if not isinstance(tool_id, str) or not tool_id:
                raise RequestRejected('Tool call/result IDs must be nonempty strings')
            references.append((block, field, tool_id))
    original_ids = {tool_id for _, _, tool_id in references}
    used = {tool_id for tool_id in original_ids if re.fullmatch(r'[a-zA-Z0-9_-]+', tool_id)}
    mapping = {}
    for tool_id in sorted(original_ids - used):
        base = 'toolu_hermes_' + hashlib.sha256(tool_id.encode('utf-8')).hexdigest()[:32]
        candidate, suffix = base, 0
        while candidate in used:
            suffix += 1
            candidate = f'{base}_{suffix}'
        mapping[tool_id] = candidate
        used.add(candidate)
    for block, field, tool_id in references:
        if tool_id in mapping:
            block[field] = mapping[tool_id]


def prepare_history(messages, names=None):
    system, frames = [], []
    for message in messages:
        role = message.get('role')
        if role in ('system', 'developer'):
            if frames:
                raise RequestRejected('System/developer messages must precede conversation history')
            if not isinstance(message.get('content'), str):
                raise RequestRejected('System content must be text')
            system.append(message['content'])
            continue
        if role == 'assistant':
            details = message.get('reasoning_details') or []
            carriers = [d for d in details if isinstance(d, dict) and d.get('type') == CARRIER]
            if carriers:
                if len(carriers) != 1 or carriers[0].get('version') != 1:
                    raise RequestRejected('Unsupported native assistant carrier version')
                carrier = carriers[0]
                expected = {**carrier['projection'], 'content': carrier['projection']['content'].strip()}
                if projection(message) == expected:
                    for native in carrier['messages']:
                        native = copy.deepcopy(native)
                        # Native sizes its local "Prompt is too long" gate from the newest assistant
                        # message's `usage`. A replayed frame keeps the usage of the request that made it,
                        # so after Hermes compresses the history it still reports the old size and native
                        # refuses locally without sending (#92). `usage` is local metadata, never on the wire.
                        native.pop('usage', None)
                        frames.append({'type': 'assistant', 'message': native})
                    continue
                # Host compaction/hooks own visible history. Never restore stale
                # pre-edit blocks or attach their signatures to rewritten content.
            blocks = content_blocks(message.get('content'))
            for call in projection(message)['tool_calls']:
                # Inverse of the result mapping: a call outside the inventory (#39) replays as the model named it.
                name = call['name']
                if names is None or name in names:
                    name = PREFIX + (names.get(name, name) if isinstance(names, dict) else name)
                blocks.append({'type': 'tool_use', 'id': call['id'], 'name': name, 'input': call['input']})
        elif role == 'tool':
            role = 'user'
            blocks = [{'type': 'tool_result', 'tool_use_id': message['tool_call_id'],
                       'content': message.get('content') if isinstance(message.get('content'), str) else content_blocks(message.get('content'))}]
            if message.get('is_error') is not None:
                blocks[0]['is_error'] = bool(message['is_error'])
        elif role == 'user':
            blocks = content_blocks(message.get('content'))
        else:
            raise RequestRejected(f'Unsupported message role: {role}')
        if frames and frames[-1]['type'] == role and role == 'user':
            frames[-1]['message']['content'].extend(blocks)
        else:
            frames.append({'type': role, 'message': {'role': role, 'content': blocks}})
    if not frames or frames[-1]['type'] != 'user' or not frames[-1]['message']['content']:
        raise RequestRejected('History must end in a nonempty user/tool-result message; assistant prefill is unsupported')
    _normalize_history_tool_ids(frames)
    return '\n\n'.join(system), frames


_BANNED_TOP_LEVEL = ('oneOf', 'allOf', 'anyOf')


def normalize_input_schema(schema):
    """Anthropic's validator hard-400s on top-level oneOf/allOf/anyOf and on the null branch of
    nullable unions. The host normalizes both in ``agent.anthropic_message_convert``, but only for
    ``api_mode='messages'``; this transport is ``chat_completions``, so mirror it here. The
    combinators are advisory (handlers re-validate their arguments); nested unions stay untouched."""
    from tools.schema_sanitizer import strip_nullable_unions
    normalized = strip_nullable_unions(schema, keep_nullable_hint=False)
    if any(key in normalized for key in _BANNED_TOP_LEVEL):
        normalized = {k: v for k, v in normalized.items() if k not in _BANNED_TOP_LEVEL}
        normalized.setdefault('type', 'object')
    if normalized.get('type') == 'object' and not isinstance(normalized.get('properties'), dict):
        normalized = {**normalized, 'properties': {}}
    return normalized


# Native structured output (`output_config.format`) 400s on these keywords (live-probed): numeric
# bounds on integer/number, size bounds on object, array bounds other than `minItems` 0/1, and an
# `enum` beside a `type` list (a nullable enum, whose members are checked against the whole list).
# The reply is validated against the caller's full schema by Hermes (agent/plugin_llm.py), so
# dropping them from the wire keeps them enforced, and the enum or the remaining keywords still
# steer the model. Without this, core retries the request without a schema and every structured
# call is paid twice.
_NUMERIC_BOUNDS = ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum', 'multipleOf')
_UNSUPPORTED_FORMAT_KEYS = {
    'integer': _NUMERIC_BOUNDS,
    'number': _NUMERIC_BOUNDS,
    'array': ('maxItems', 'uniqueItems'),
    'object': ('minProperties', 'maxProperties'),
}


def native_format_schema(node):
    """A copy of a JSON Schema without the keywords native structured output rejects."""
    if isinstance(node, list):
        return [native_format_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    declared = node.get('type')
    kinds = declared if isinstance(declared, list) else [declared]
    dropped = {key for kind in kinds if isinstance(kind, str) for key in _UNSUPPORTED_FORMAT_KEYS.get(kind, ())}
    if isinstance(declared, list) and 'enum' in node:
        dropped.add('type')
    out = {key: native_format_schema(value) for key, value in node.items() if key not in dropped}
    # Native takes `minItems` 0 or 1 only; 1 is the nearest constraint it accepts (validation keeps the real one).
    if 'array' in kinds and isinstance(out.get('minItems'), int) and out['minItems'] > 1:
        out['minItems'] = 1
    return out


def request_body(kwargs, facts=None):
    """``facts``: the installed Claude Code's model facts (cli_facts), which decide the thinking policy for the
    models it answered for."""
    allowed = {'model', 'messages', 'tools', 'stream', 'stream_options', 'max_tokens', 'max_completion_tokens',
               'temperature', 'top_p', 'stop', 'extra_body', 'extra_headers', 'timeout', 'tool_choice', 'parallel_tool_calls', 'n', 'response_format',
               'hermes_auxiliary', 'hermes_cache_ttl'}
    unknown = set(kwargs) - allowed
    if unknown:
        raise RequestRejected('Unsupported request parameters: ' + ', '.join(sorted(unknown)))
    # Hermes Relay attaches host tracing to chat-completions clients. Keep it host-local:
    # never project it into generation fields or override the official CLI's identity.
    headers = kwargs.get('extra_headers')
    if headers is not None and (not isinstance(headers, dict) or any(
            not isinstance(key, str) or key.lower() != 'traceparent' or not isinstance(value, str)
            for key, value in headers.items())):
        raise RequestRejected('extra_headers supports host traceparent metadata only')
    if kwargs.get('n', 1) != 1 or kwargs.get('tool_choice', 'auto') not in ('auto', None):
        raise RequestRejected('Only n=1 and tool_choice=auto are supported')
    if kwargs.get('parallel_tool_calls') is False:
        raise RequestRejected('parallel_tool_calls=False is unsupported')
    if kwargs.get('stream_options') not in (None, {}, {'include_usage': True}, {'include_usage': False}):
        raise RequestRejected('Unsupported stream_options')
    extra = kwargs.get('extra_body')
    if extra is None:
        extra = {}
    if not isinstance(extra, dict):
        raise RequestRejected('extra_body must be an object')
    unknown_extra = set(extra) - {'max_tokens', 'temperature', 'top_p', 'stop_sequences', 'reasoning', 'response_format'}
    if unknown_extra:
        raise RequestRejected('Unsupported extra_body fields: ' + ', '.join(sorted(unknown_extra)))
    body = copy.deepcopy(extra)
    reasoning = body.pop('reasoning', None)
    if reasoning is not None:
        if not isinstance(reasoning, dict) or set(reasoning) - {'enabled', 'effort'}:
            raise RequestRejected('reasoning supports enabled and effort only')
        if 'enabled' in reasoning and type(reasoning['enabled']) is not bool:
            raise RequestRejected('reasoning.enabled must be boolean')
        from agent.reasoning_effort import clamp_effort
        effort = clamp_effort(reasoning.get('effort'), ('none', 'low', 'medium', 'high', 'xhigh', 'max'))
        if effort not in (None, 'none', 'low', 'medium', 'high', 'xhigh', 'max'):
            raise RequestRejected('Unsupported native reasoning effort')
        if reasoning.get('enabled') is False or effort == 'none':
            if accepts_thinking_disable(kwargs.get('model'), facts):
                body['thinking'] = {'type': 'disabled'}
                # Native clear-thinking context edits are invalid when thinking is disabled.
                body['context_management'] = {'edits': []}
            else:
                # The disable is impossible here, and with no effort native thinks at its default
                # (hundreds to ~1k reasoning tokens on a short structured answer, 2x the latency).
                # The lowest effort is the nearest "off": it reaches --effort below.
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), 'low', facts)}
        else:
            # Routes without adaptive thinking (Haiku 4.5) 400 on the block; their own
            # default thinking plus the effort signal below stand in for it.
            if reasoning.get('enabled') is True and supports_adaptive_thinking(kwargs.get('model'), facts):
                # 4.7+ defaults thinking.display to "omitted" (empty thinking + signature only),
                # which leaves Hermes' reasoning panel blank. Mirror core's anthropic_adapter.
                body['thinking'] = {'type': 'adaptive', 'display': 'summarized'}
            if effort:
                body['output_config'] = {'effort': supported_effort(kwargs.get('model'), effort, facts)}
    # Pop the extra_body contract first, then prefer an explicit non-None response_format.
    # kwargs.get('response_format', body.pop(...)) evaluated the default eagerly and dropped
    # the schema when a caller passed response_format=None (a common SDK default).
    extra_response_format = body.pop('response_format', None)
    response_format = kwargs.get('response_format') or extra_response_format
    if response_format and response_format.get('type') != 'text':
        if response_format.get('type') != 'json_schema':
            raise RequestRejected('Only json_schema structured output is supported')
        schema = response_format.get('json_schema', {}).get('schema')
        if not isinstance(schema, dict):
            raise RequestRejected('response_format requires a JSON Schema object')
        body.setdefault('output_config', {})['format'] = {'type': 'json_schema', 'schema': native_format_schema(schema)}
    for key in ('max_tokens', 'temperature', 'top_p'):
        if kwargs.get(key) is not None:
            body[key] = kwargs[key]
    if kwargs.get('max_completion_tokens') is not None:
        if 'max_tokens' in body:
            raise RequestRejected('Specify only one output-token limit')
        body['max_tokens'] = kwargs['max_completion_tokens']
    if kwargs.get('stop') is not None:
        stop = kwargs['stop']
        body['stop_sequences'] = [stop] if isinstance(stop, str) else stop
    for key in ('temperature', 'top_p'):
        if key in body and (isinstance(body[key], bool) or not isinstance(body[key], (int, float)) or not math.isfinite(body[key]) or not 0 <= body[key] <= 1):
            raise RequestRejected(f'{key} must be finite and between zero and one')
        # Subscription models reject sampling controls, including Hermes' title
        # generator default. Match the host's sampling-forbidden model behavior.
        body.pop(key, None)
    if 'max_tokens' in body and (type(body['max_tokens']) is not int or body['max_tokens'] < 1):
        raise RequestRejected('max_tokens must be a positive integer')
    if 'stop_sequences' in body and (not isinstance(body['stop_sequences'], list) or not all(isinstance(x, str) and x for x in body['stop_sequences'])):
        raise RequestRejected('stop_sequences must be a list of nonempty strings')
    manifest, tools, names = [], [], {}
    native_names = {}
    for tool in kwargs.get('tools') or []:
        if tool.get('type') != 'function':
            raise RequestRejected('Only function tools are supported')
        f = tool['function']
        name = f['name']
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name) or name in names:
            raise RequestRejected('Tool names must be unique ASCII identifiers of at most 64 characters')
        if f.get('strict'):
            raise RequestRejected('Strict function schemas are unsupported')
        native_name = name if len(name) <= 50 else name[:41] + '_' + hashlib.sha256(name.encode()).hexdigest()[:8]
        if native_name in native_names:
            raise RequestRejected(f'Tool name collision: {name!r} and {native_names[native_name]!r} map to {native_name!r}')
        names[name] = native_name
        native_names[native_name] = name
        schema, description = f.get('parameters', {'type': 'object'}), f.get('description', '')
        if not isinstance(schema, dict) or not isinstance(description, str):
            raise RequestRejected('Tool schema must be an object and description a string')
        # The manifest (inert MCP server) and the request body must advertise the same shape.
        schema = normalize_input_schema(schema)
        manifest.append({'name': native_name, 'description': description, 'inputSchema': schema})
        tools.append({'name': PREFIX + native_name, 'description': description, 'input_schema': schema})
    body['tools'] = tools
    encoded = json.dumps(body, separators=(',', ':'), allow_nan=False)
    return encoded, manifest, names


class Request:
    def __init__(self, client):
        self.client, self.process = client, None
        self.stream = None
        self.cancelled = threading.Event()
        self.admission = None
        self.lock = threading.Lock()
        self.env = None
        self.settling = None

    def cancel(self):
        self.cancelled.set()
        self.stop_attempt()

    def stop_attempt(self):
        # Read once, under the lock the hand-over to a kept session takes: it may clear the relay meanwhile.
        with self.lock:
            admission = self.admission
        if admission is not None:
            admission.abort()
        with self.lock:
            if self.process is None or self.settling is not None:
                return
            if refresh_in_flight(self.env) and unreaped(self.process):
                # Killed between the server rotating its refresh token and the new login reaching disk, Claude Code
                # loses the login (#864). The relay is already closed, so let it save, then kill it off this thread.
                self.settling = threading.Thread(target=self._kill_after_refresh, args=(self.process,), daemon=True,
                                                 name='directsdk-refresh-settle')
                self.settling.start()
                return
            kill_process_tree(self.process)

    def _kill_after_refresh(self, process):
        wait_out_refresh(self.env, lambda: unreaped(process))
        kill_process_tree(process)

    def spawn(self, command, *, stdin=subprocess.DEVNULL, **kwargs):
        with self.lock:
            if self.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            self.env = kwargs.get('env')
            self.process = subprocess.Popen(command, stdin=stdin, **kwargs, **own_process_group())
        return self.process


DRAIN_GRACE_S = 10.0
# How long a finished answer waits for native's own result line, which normally follows within milliseconds.
RESULT_GRACE_S = 15.0
_draining = set()


def _kill_draining():
    for thread in threading.enumerate():
        if thread.name == 'directsdk-refresh-settle':
            # A cancelled native still saving its refreshed login; the wait has its own limit (_kill_after_refresh).
            logger.warning('Waiting for Claude Code to finish refreshing its login before Hermes exits')
            thread.join()
    for process in list(_draining):
        kill_process_tree(process)
    with _live_lock:
        live = tuple(_live)
    for native in live:
        native.kill()


atexit.register(_kill_draining)


def _answered(admission, stopped, native_error):
    """The relay holds the whole answer and native has passed all of it on. If native now hangs or dies without its
    result line, the answer still stands: failing it would make Hermes pay for, and show, the same reply twice."""
    return bool(stopped and native_error is None and admission.used and admission.status == 200
                and admission.capture.complete and admission.denied == 0)


def _fast_eligible(result, admission, stopped, native_error):
    """A clean admitted answer returns at native's result event. Its exit code, any later stdout and a hang past
    the timeout are then never read: the answer is already complete, and the drain kills a native that will not exit."""
    return (admission.used and admission.status == 200 and admission.capture.complete
            and stopped and native_error is None and admission.denied == 0
            and admission.capture.message.get('stop_reason') != 'refusal'
            and ((result.get('subtype') == 'success' and not result.get('is_error'))
                 or (result.get('subtype') == 'error_max_turns' and any(
                     b.get('type') == 'tool_use' for b in admission.capture.message['content'])
                     or bool(admission.capture.unparsed))))


# Conversations whose streamed tool input came back invalid: their next requests ask the API to buffer and validate
# arguments (no eager_input_streaming), as core's Anthropic transport does on the same failure. Bounded; compaction
# starts a new conversation id, and with it streaming again.
_BUFFER_TOOL_INPUT = OrderedDict()


def _buffer_tool_input(session_id):
    _BUFFER_TOOL_INPUT[session_id] = True
    _BUFFER_TOOL_INPUT.move_to_end(session_id)
    while len(_BUFFER_TOOL_INPUT) > 256:
        _BUFFER_TOOL_INPUT.popitem(last=False)


def offered_tool_name(name, hermes_names):
    """``(name to carry in native's history, name Hermes runs)`` for a tool_use native streamed."""
    if name in hermes_names:
        # Native sometimes drops the prefix on a tool it was offered (#62); carry the offered name so replayed
        # history does not teach the slip back to the model.
        name = PREFIX + name
    elif name.startswith('mcp__') and not name.startswith(PREFIX) and name[5:] in hermes_names:
        # Or only the server segment (`mcp__tool_call`); restore it so core does not log an auto-repair per call.
        name = PREFIX + name[5:]
    # Any other name is the model's (a Tool Search-deferred tool called directly, #39); Hermes answers it.
    bare = name.removeprefix(PREFIX)
    return name, hermes_names.get(bare, bare)


def _json_suffix(prefix):
    """A suffix that makes a cut-off JSON text parse, or None. Used only for a refused call's streamed arguments:
    Hermes cannot take back a streamed fragment, and one it cannot repair turns the refusal into a truncation
    that it retries. The call is never run."""
    stack, in_string, escaped, unicode = [], False, False, 0
    for ch in prefix:
        if unicode:
            unicode = unicode - 1 if ch in '0123456789abcdefABCDEF' else 0
        elif in_string:
            escaped, in_string, unicode = (False, True, 4 if ch == 'u' else 0) if escaped else (ch == '\\', ch != '"', 0)
        elif ch == '"':
            in_string = True
        elif ch in '{[':
            stack.append('}' if ch == '{' else ']')
        elif ch in '}]' and stack:
            stack.pop()
    head = '0' * unicode + ('\\' if escaped else '') + ('"' if in_string else '')
    closers = ''.join(reversed(stack))
    for filler in ('', 'null', ':null', '"":null', '0', 'e', 'ue', 'rue', 'l', 'll', 'ull', 'se', 'lse', 'alse'):
        try:
            json.loads(prefix + head + filler + closers)
        except ValueError:
            continue
        return head + filler + closers
    return None


class _ToolStream:
    """Stream each tool call to Hermes as native streams it: the header (id and name) at ``content_block_start``,
    so Hermes shows the tool being prepared at once (#326), then each argument fragment."""

    def __init__(self, hermes_names):
        self.hermes_names, self.slots, self.raw = hermes_names, {}, {}

    def deltas(self, native):
        """The ``tool_calls`` deltas for one native stream event, or None when it is not a tool event."""
        index, block = native.get('index'), native.get('content_block') or {}
        if native['type'] == 'content_block_start' and block.get('type') == 'tool_use':
            self.slots[index], self.raw[index] = (len(self.slots), block.get('id')), ''
            name = offered_tool_name(block.get('name', ''), self.hermes_names)[1]
            return [{'index': self.slots[index][0], 'id': block.get('id'), 'type': 'function', 'function': {'name': name, 'arguments': ''}}]
        if index not in self.slots:
            return None
        if native.get('delta', {}).get('type') == 'input_json_delta':
            fragment = native['delta'].get('partial_json', '')
            self.raw[index] += fragment
            return [{'index': self.slots[index][0], 'function': {'arguments': fragment}}] if fragment else []
        if native['type'] == 'content_block_stop' and not self.raw[index].strip():
            self.raw[index] = '{}'  # A no-argument call streams nothing; Hermes runs '{}'.
            return [{'index': self.slots[index][0], 'function': {'arguments': '{}'}}]
        return None

    def streamed(self, call_id):
        return any(slot[1] == call_id for slot in self.slots.values())

    def close_refused(self):
        """Deltas that make every refused call's streamed arguments parse, so Hermes still sees one refusal."""
        out = []
        for index, (slot, _) in self.slots.items():
            raw = self.raw[index]
            try:
                json.loads(raw)
            except ValueError:
                suffix = _json_suffix(raw) if raw.strip() else '{}'
                if suffix:
                    out.append({'index': slot, 'function': {'arguments': suffix}})
        return out


def _close_pipes(process, reader, *names):
    for name in names:
        pipe = getattr(process, name)
        if not pipe or pipe.closed or (name == 'stdout' and reader is not None and reader.is_alive()):
            continue  # A helper that outlived native holds stdout open: close() would wait for the reader's lock.
        # Closing stdin re-flushes bytes a dead child never read; that BrokenPipe must not replace the cancellation
        # or timeout already raised.
        with suppress(OSError):
            pipe.close()


def _hand_off(native, settling=None):
    """Let a one-shot native exit on its own after its answer; the drain kills one that will not."""
    process = native.process
    _draining.add(process)

    def drain():
        try:
            if settling is not None:
                settling.join()  # a cancelled native still saving its refreshed login (Request.cancel)
            try:
                # Kanban may reap native first; its exit code is irrelevant after result.
                process.wait(timeout=DRAIN_GRACE_S)
            except subprocess.TimeoutExpired:
                kill_process_tree(process)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
        finally:
            slot, native.slot = native.slot, None
            if slot is not None:
                # The answer returned long ago; the slot frees only now that this native has exited.
                slot.release()
            try:
                # Keep late native requests behind the consumed admission until it exits.
                native.release()
                native.err_drain.join(timeout=5)
            finally:
                # Keep the hand-off tracked through the bounded pipe cleanup (release() closed the relay and the pipes).
                _draining.discard(process)

    threading.Thread(target=drain, daemon=True, name='directsdk-drain').start()


# Kept-alive natives of every client in this process, against the max_sessions cap; one session idles out after
# this long, the prompt cache's own lifetime.
# Hermes imports the plugin once per profile home, one module each (concurrency.py says the same of its pool): every
# copy finds the one registry under this name, so max_sessions bounds the Hermes process, not each profile.
# Filled in before it is published, so a copy importing at the same time finds it whole or not at all.
_LIVE = ModuleType('_claude_subscription_directsdk_live_v1')
_LIVE.natives, _LIVE.lock = set(), threading.Lock()
# Processes collected clients still held, for the one reaper thread to end (see _end_orphan).
_LIVE.orphans, _LIVE.reaper, _LIVE.reaper_lock = queue.SimpleQueue(), None, threading.Lock()
_LIVE = sys.modules.setdefault(_LIVE.__name__, _LIVE)
with _LIVE.lock:
    if not hasattr(_LIVE, 'orphans'):
        # A registry an earlier copy of the plugin published without the reaper's fields.
        _LIVE.orphans, _LIVE.reaper, _LIVE.reaper_lock = queue.SimpleQueue(), None, threading.Lock()
_live, _live_lock = _LIVE.natives, _LIVE.lock
# Unlisted releases whose kept process sent a first request that was not per-call's (shared by every copy too): they
# run per-call for the rest of this Hermes process, instead of paying a probe and a refused launch on every step.
_unmatched = sys.modules[_LIVE.__name__].__dict__.setdefault('unmatched', set())
SESSION_IDLE_S = 3600.0


class _Reservation:
    """A kept process's place in ``_live`` from the cap check until the process exists (nothing to kill yet)."""

    def kill(self):
        pass


def _place(cap):
    """A place against ``max_sessions`` for a new kept process, else None. At the cap the kept process that has waited
    longest for a new user turn gives its place up; one serving a step or holding a parked call never does. The place
    is taken under the lock: concurrent launches checked against an empty set used to all pass."""
    tried = set()
    while True:
        with _live_lock:
            if len(_live) < cap:
                reservation = _Reservation()
                _live.add(reservation)
                return reservation
            idle = [(since, id(n), n) for n in _live if n not in tried and (since := getattr(n, 'idle_since', None)) is not None]
            # Processes serving a step, holding a parked call, or already tried keep their places whatever is evicted:
            # a cap they meet (max_sessions 0, or a lower cap of another profile) cannot be reached by ending idle
            # ones, so none is ended (the registry is shared, the cap is the asking profile's).
            fixed = len(_live) - len(idle)
        if not idle or fixed >= cap:
            return None
        oldest = min(idle)[2]
        tried.add(oldest)
        end = oldest.end and oldest.end()
        # Its owner ends it only if it is still that client's session and still waits for its user.
        if end is not None and end(oldest, True):
            logger.debug('Claude session evicted (the longest idle at max_sessions %d): its place goes to a step asking now', cap)


def _end_orphan_native(native):
    native.kill()
    native.release()


def _end_orphan(kept):
    """Hand the process a collected client still held to the reaper (``kept`` is the client's holder, not the client).

    The cyclic collector runs this on whatever thread it lands in, which may hold ``_live_lock`` (``_place``,
    ``_kill_draining`` and the registry's other holders allocate under it) or be any step's thread. Ending the process
    here would take that lock again, or wait up to seconds on a process and its reader in a thread that never asked
    for it. So this only queues it: ``SimpleQueue.put`` takes no lock a collection could interrupt, and starts no
    thread (starting one takes ``threading``'s own locks)."""
    native = kept.pop('native', None)
    if native is not None:
        _LIVE.orphans.put(native)


def _reap(orphans):
    """The reaper: end each orphan in turn, killed first, then its relay, pipes, launch files and place."""
    while True:
        native = orphans.get()
        try:
            _end_orphan_native(native)
        except Exception:
            logger.debug('Ending a collected client\'s Claude process failed', exc_info=True)
        native = None


def _start_reaper():
    """The one reaper thread of this Hermes process, started from a client's constructor, never from a finalizer."""
    with _LIVE.reaper_lock:
        if _LIVE.reaper is None or not _LIVE.reaper.is_alive():
            _LIVE.reaper = threading.Thread(target=_reap, args=(_LIVE.orphans,), daemon=True, name='directsdk-orphans')
            _LIVE.reaper.start()
_LAUNCH_DIR = re.compile(r'claude-directsdk-launch-(\d+)-')
_launch_swept = []


def _sweep_launch_dirs():
    """Remove launch files a killed Hermes process left behind (they hold the system prompt and tool schemas)."""
    import psutil
    root = Path(tempfile.gettempdir())
    for path in root.glob('claude-directsdk-launch-*'):
        match = _LAUNCH_DIR.match(path.name)
        try:
            ours = not hasattr(os, 'getuid') or path.lstat().st_uid == os.getuid()
        except OSError:
            continue
        if match and ours and int(match.group(1)) != os.getpid() and not psutil.pid_exists(int(match.group(1))):
            shutil.rmtree(path, ignore_errors=True)


def _launch_dir():
    """Private files native reads once at startup; removed after its first step, swept after a hard kill."""
    if not _launch_swept:
        _launch_swept.append(True)
        _sweep_launch_dirs()
    return Path(tempfile.mkdtemp(prefix=f'claude-directsdk-launch-{os.getpid()}-'))


class _Doubt(RuntimeError):
    """A kept native did something the plugin does not know (a tool call it cannot match, a control request or an
    output line of an unknown shape): it is never answered or waited on, and its step restarts it."""

    def __init__(self, why):
        super().__init__(f'Claude session in doubt ({why})')
        self.why = why


class Native:
    """One Claude Code process and the relay its requests go through.

    A session (``tools`` given) keeps stdin open and serves Hermes' tools as an SDK MCP server over the control
    protocol: native's ``tools/call`` waits until Hermes brings the result, so native never runs a tool. A one-shot
    gets end of input after its frames and answers one step."""

    def __init__(self, request, command, env, workdir, admission, launch_dir, tools=None, binary=None, version=None):
        # ``binary``: the version key of the command this process runs (its files when it was started), under which its
        # init event's version is recorded for the gate.
        self.admission, self.launch_dir, self.tools, self.binary = admission, launch_dir, tools, binary
        self.events, self.stderr = queue.Queue(), deque(maxlen=40)
        self.lock, self.writing = threading.Lock(), threading.Lock()
        self.watch = None  # the step's stdin watchdog (one thread a step, #419)
        self.rate_limit = None  # the plan window as this process last reported it (rate_limit_event)
        # A kept native may write rate_limit_event after its step has ended (and settled() would drop it): its reader
        # feeds the extra-usage policy as the event arrives, before the next step's check (#398). It reads the serving
        # profile's settings, which a gateway binds per context: the reader thread runs in a copy of this step's.
        context = contextvars.copy_context()
        self.observe = (lambda summary: context.copy().run(observe_rate_limit, env, summary)) if tools is not None else None
        self.parked, self.results = {}, {}
        # A kept session: what it was launched with, the frames it holds, and what the next step must bring.
        self.ident = self.frames = self.expect = self.idle = self.on_exit = None
        self.version = version  # the Claude Code version the gate let this kept process run on
        # Why this native is in doubt (a restart reason), every tool id it asked for, and whether a resumed request of
        # its own has been shown equal to per-call's.
        self.doubt, self.asked, self.proven = None, set(), False
        # Kept and waiting for a new user turn since (monotonic), and its owner's way to end it: the cap's eviction order.
        self.idle_since = self.end = None
        self.idle_gen = 0  # which idle period its timer belongs to
        self.serving = True  # serving a step, as opposed to kept between steps by its client
        self.doubt_ended = False  # its doubt has been acted on (logged, the process ended): once only
        self.cost, self.slot = 0, None
        self.env = env  # its login directory: a cancel waits out a refresh saving there (Request.cancel)
        self.cli = command[0]  # the Claude Code it runs, named in a replay refusal
        self.process = request.spawn(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, encoding='utf-8', cwd=workdir, env=env)
        # Native's stderr is diagnosis, not noise: a gateway-only failure (issue #44) vanished into DEVNULL.
        self.err_drain = threading.Thread(target=self._drain_err, daemon=True)
        self.err_drain.start()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _drain_err(self):
        with suppress(Exception):
            for line in self.process.stderr:
                self.stderr.append(line)
        with suppress(Exception):
            self.process.stderr.close()

    def _read(self):
        process = self.process
        try:
            for line in process.stdout:
                event = json.loads(line)
                if self.tools is not None and not (isinstance(event, dict) and isinstance(event.get('type'), str) and (
                        event['type'] != 'stream_event' or isinstance(event.get('event'), dict))):
                    self._doubt('event')
                elif event.get('type') == 'control_request':
                    self._control(event)
                elif event.get('type') != 'control_response':
                    if event.get('type') == 'system' and event.get('subtype') == 'init' and self.binary is not None:
                        reported = event.get('claude_code_version')
                        note_version(None, reported, self.binary)
                        if self.tools is not None and reported != self.version:
                            # The binary changed under the gate: this process is not the version it allowed.
                            self.admission.unversioned = True
                            self._doubt('version')
                        if self.tools is not None and self.admission.init_ok is not None:
                            self.admission.init_ok.set()
                    if self.observe is not None and event.get('type') == 'rate_limit_event':
                        self._observe(event)
                    self.events.put(event)
        except Exception as error:
            if self.tools is not None and not isinstance(error, TimeoutError):
                self._doubt('event')  # A line that is not JSON; a control write that timed out stays a timeout.
            self.events.put(error)
        finally:
            if self.tools is not None:
                # Its output ended (or broke): a kept native that can no longer be read is no session. End it rather
                # than wait on a process that may never exit.
                kill_process_tree(process)
            # The consumer may close while paused at a yielded chunk. Reaping belongs to this owner thread, never
            # cancel(). Clear the group first: a launcher that exits leaves children the reap would orphan.
            if os.name != 'nt' and hasattr(os, 'waitid') and unreaped(process, block=True):
                kill_process_tree(process)
            process.wait()
            self.events.put(None)
            # A kept native that exits while idle gives its relay and its place back now, not at its next use.
            if self.on_exit is not None:
                self.on_exit()

    def _observe(self, event):
        summary = _rate_limit_summary(event)
        if summary:
            self.rate_limit = summary
            try:
                self.observe(summary)
            except Exception:  # The policy's bookkeeping must not end the reader, and with it the process.
                logger.exception('claude-subscription-directsdk: rate_limit_event not recorded')

    def _write(self, row):
        """One control row to native, bounded by the step's timeout as send() is: a native that stops reading stdin
        would hold a large tool result's write, on the step's thread or the reader's, until someone cancelled."""
        stalled = threading.Event()
        timer = threading.Timer(self.admission.timeout, lambda: (stalled.set(), self.kill()))
        timer.daemon = True
        timer.start()
        try:
            with self.writing, suppress(OSError, ValueError):
                self.process.stdin.write(json.dumps(row, allow_nan=False) + '\n')
                self.process.stdin.flush()
        finally:
            timer.cancel()
        if stalled.is_set():
            raise TimeoutError('Claude request timed out')

    def _doubt(self, why):
        """Never trust this native again: the step it serves (or the next one) restarts it with ``why`` as the reason."""
        if self.doubt is None:
            self.doubt = why
            self.events.put(_Doubt(why))
            if not self.serving and self.end_doubted():
                # Kept between steps, nobody reads the queue until the next step: end it now. Its reader's exit hands
                # the place and the relay back.
                self.kill()

    def end_doubted(self):
        """Claim acting on this native's doubt (log its reason); False when the reader or the hand-over already did."""
        with self.lock:
            if self.doubt_ended:
                return False
            self.doubt_ended = True
        logger.debug('Claude session restart (%s): replaying into a new process', self.doubt)
        return True

    def _expected(self):
        """The tool ids native may ask for now: the calls of the response this step received, else the parked ones."""
        message = self.admission.capture.message
        if message is not None:
            return {b.get('id') for b in message.get('content') or () if isinstance(b, dict) and b.get('type') == 'tool_use'}
        return self.expect if isinstance(self.expect, frozenset) else frozenset()

    def _control(self, event):
        """Answer native's MCP traffic for the hermes server; park each tools/call until Hermes has its result."""
        request = event.get('request') or {}
        message = request.get('message') or {}
        if request.get('subtype') != 'mcp_message':
            if self.tools is not None:
                # A kept native asks only for the hermes server's MCP traffic: one that asks for more is not kept. The
                # error below still answers it, so a reply already streaming finishes.
                self._doubt('control')
            # dontAsk with mcp__hermes allowed leaves native nothing else to ask; never let it act on its own.
            self._write({'type': 'control_response', 'response': {'subtype': 'error', 'request_id': event.get('request_id'),
                                                                  'error': 'Hermes runs every tool'}})
            return
        if self.tools is not None and (request.get('server_name') != 'hermes' or (
                message.get('method') == 'tools/call' and ('id' not in message or (message.get('params') or {}).get('name')
                                                           not in {t.get('name') for t in self.tools}))):
            # Traffic for another server, a call that cannot be answered (no JSON-RPC id), or one for a tool Hermes
            # did not offer: not the hermes server's, so never parked or answered.
            self._doubt('control')
            return
        if message.get('method') == 'tools/call':
            tool_id = ((message.get('params') or {}).get('_meta') or {}).get('claudecode/toolUseId')
            if not isinstance(tool_id, str):
                # Parked under no id it would never be answered: native would wait on it forever.
                self._doubt('no_tool_id')
                return
            with self.lock:
                known = tool_id not in self.asked and tool_id in self._expected()
                if known:
                    self.asked.add(tool_id)
                    self.parked[tool_id] = (event['request_id'], message.get('id'))
                    self._answer(tool_id)
            if not known:
                # A call this step never received, or one native asked for before: its history is not Hermes'.
                self._doubt('tool_id')
            return
        result = {}
        if message.get('method') == 'initialize':
            result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'hermes', 'version': '1'}}
        elif message.get('method') == 'tools/list':
            # Without the size hint native keeps a ~2 KB stub in its own history for a result over 50,000 chars.
            result = {'tools': [dict(tool, _meta={'anthropic/maxResultSizeChars': 500_000}) for tool in self.tools or ()]}
        self._reply(event['request_id'], {'jsonrpc': '2.0', 'id': message['id'], 'result': result} if 'id' in message else {'jsonrpc': '2.0', 'result': {}})

    def _reply(self, request_id, response):
        self._write({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': request_id,
                                                              'response': {'mcp_response': response}}})

    def _answer(self, tool_id):
        if tool_id in self.parked and tool_id in self.results:
            request_id, rpc_id = self.parked.pop(tool_id)
            content, is_error = self.results.pop(tool_id)
            self._reply(request_id, {'jsonrpc': '2.0', 'id': rpc_id, 'result': {'content': [{'type': 'text', 'text': content}], 'isError': is_error}})

    def deliver(self, results):
        """Hermes' results for the parked calls: each answered now, or when native asks (it asks one at a time)."""
        with self.lock:
            self.results.update(results)
            for tool_id in results:
                self._answer(tool_id)

    def send(self, request, data, timeout):
        """Write one frame (None: end of input). A child that stops reading stdin blocks a plain write past the
        timeout: kill it then. One watchdog thread guards every write of a step (#419): a Timer per write was a
        thread per replayed frame."""
        if data is None and self.process.stdin.closed:
            return
        watch = self.watch
        if watch is None or watch.request is not request:
            self.stop_watch()
            watch = self.watch = _StdinWatch(timeout, request.cancel)
            watch.request = request
        try:
            with self.writing, watch:
                if data is None:
                    self.process.stdin.close()
                else:
                    self.process.stdin.write(json.dumps(data, allow_nan=False) + '\n')
                    self.process.stdin.flush()
        except OSError:
            if not request.cancelled.is_set():
                raise
        if watch.stalled.is_set():
            raise TimeoutError('Claude request timed out')
        if request.cancelled.is_set():
            raise RuntimeError('Claude request cancelled')

    def receive(self, request, timeout):
        deadline = time.monotonic() + timeout
        while True:
            if request.cancelled.is_set():
                raise RuntimeError('Claude request cancelled')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Claude request timed out')
            try:
                event = self.events.get(timeout=min(remaining, .2))
            except queue.Empty:
                continue
            if isinstance(event, (TimeoutError, _Doubt)):
                raise event  # The reader's own control write gave up (a timeout, not bad output), or it doubts native.
            if isinstance(event, Exception):
                # The offending stdout line is the whole diagnosis (a shim banner, a stray print); keep it.
                raise RuntimeError('Invalid native stream-json output: ' + repr((getattr(event, 'doc', None) or str(event))[:300]) + _stderr_tail(self.stderr)) from event
            return event

    def replay(self, request, frames, timeout):
        """Hand native the history before the newest frame, one acknowledged frame at a time, then the newest."""
        native_version = None
        for index, frame in enumerate(frames):
            frame = copy.deepcopy(frame)
            if frame['type'] == 'user':
                # Every user frame is Hermes' text, never a line typed at native's prompt; native's own SDK mark says
                # so. Unmarked, native runs a turn that opens with a built-in name (/skills, /help, /cost) as a local
                # command even under --disable-slash-commands (#550), on replay too, and notes "The user @-mentioned
                # X" for any @word in a replayed turn, including memory recall Hermes injected (#852).
                frame = _queried(frame)
                if index < len(frames) - 1:
                    frame['shouldQuery'] = False
            self.send(request, frame, timeout)
            while frame.get('shouldQuery') is False:
                ack = self.receive(request, timeout)
                if ack is None:
                    # cancel() kills native, so the reader's None can win the race with receive()'s check.
                    if request.cancelled.is_set():
                        raise RuntimeError('Claude request cancelled')
                    self.err_drain.join(timeout=1)
                    raise RuntimeError(f'Native exited before replay acknowledgment (exit={self.process.returncode}){_stderr_tail(self.stderr)}')
                if ack.get('type') == 'result':
                    if ack.get('num_turns') != 0 or ack.get('is_error'):
                        raise _replay_refusal(ack, native_version, self.cli, self.admission.used, self.stderr)
                    break
                if ack.get('type') == 'system' and ack.get('subtype') == 'init':
                    native_version = ack.get('claude_code_version')

    def resumes(self, frames):
        """How this kept session continues ``frames``: ('user', frame), ('tools', results), ('steer', results, frame)
        for the results with Hermes' /steer after them, or why it cannot (a string: the restart's reason)."""
        n = len(self.frames)
        if len(frames) != n + 1 or frames[:n] != self.frames:
            return 'edited'
        blocks = frames[n]['message']['content']
        if self.expect == 'user':
            return ('user', frames[n]) if any(b.get('type') != 'tool_result' for b in blocks) else 'results'
        steer = steer_tail(blocks)
        if steer:
            blocks = blocks[:-1]
        results = {b.get('tool_use_id'): (b.get('content'), bool(b.get('is_error'))) for b in blocks if b.get('type') == 'tool_result'}
        if len(results) != len(blocks) or set(results) != self.expect or not all(isinstance(c, str) for c, _ in results.values()):
            return 'steer' if any(b.get('type') != 'tool_result' for b in blocks) else 'results'
        return ('steer', results, {'type': 'user', 'message': {'role': 'user', 'content': [dict(steer)]}}) if steer else ('tools', results)

    def settled(self):
        """Drop what the last step left queued (native's own echo of its turn); False once native has exited.
        Nothing new arrives meanwhile: native waits for a parked result or the next user frame."""
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                # Never poll() here: that reaps the child, and the reader thread owns reaping (its group kill after an
                # exited launcher needs the leader unreaped). The reader ends only after native has exited.
                return self.reader.is_alive()
            if event is None or isinstance(event, Exception):
                return False

    def forget_launch(self):
        shutil.rmtree(self.launch_dir, ignore_errors=True)

    def stop_watch(self):
        """End the step's stdin watchdog (the next step's first write starts its own)."""
        watch, self.watch = self.watch, None
        if watch is not None:
            watch.stop()

    def kill(self):
        """Signal native's group and stop its relay; safe from any thread."""
        self.stop_watch()
        if self.idle is not None:
            self.idle.cancel()
        self.admission.abort()
        kill_process_tree(self.process)

    def release(self):
        """Owner-thread teardown after kill() or exit: relay, pipes, launch files, the cap slot."""
        self.stop_watch()
        with _live_lock:
            _live.discard(self)
        self.admission.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:  # must not replace the error already raised
            logger.warning('Claude Code (pid %s) is still running after it was stopped', self.process.pid)
        self.forget_launch()  # what Windows would not delete while native had it open
        # The reader itself releases a native that exited while idle: its stdout has ended.
        reader = None if threading.current_thread() is self.reader else self.reader
        if reader is not None:
            reader.join(timeout=5)
        with suppress(ValueError):
            _close_pipes(self.process, reader, 'stdin', 'stdout')


# Node, cmd.exe and Claude Code's own config lookup need these even when the caller hands us a
# deliberately minimal environment; without SystemRoot a Windows child cannot even open a socket.
_WINDOWS_ESSENTIALS = ('SYSTEMROOT', 'SYSTEMDRIVE', 'COMSPEC', 'PATHEXT', 'TEMP', 'TMP', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA')


def _with_windows_essentials(env):
    if os.name != 'nt':
        return env
    present = {key.upper() for key in env}
    for key, value in os.environ.items():
        if key.upper() in _WINDOWS_ESSENTIALS and key.upper() not in present:
            env[key] = value
    return env


def _with_login_identity(env):
    """Carry the login identity Claude Code's local check reads into the child env.

    Without ``USER`` a perfectly logged-in CLI reports ``loggedIn: false`` - instantly, with
    empty stderr and no upstream request (#44; confirmed with ``claude auth status`` in the
    issue thread). A supervised gateway (launchd background, containers, cron) or a filtered
    env dict can omit it even when the process itself has one, so derive it before spawn:
    from the parent environment, else from the running uid on POSIX.
    """
    if os.name == 'nt':
        name = env.get('USERNAME') or env.get('USER') or os.environ.get('USERNAME') or ''
        if name:
            env.setdefault('USERNAME', name)
            env.setdefault('USER', name)
        return env
    name = env.get('USER') or os.environ.get('USER') or ''
    if not name:
        try:
            import pwd
            name = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, KeyError):
            name = ''
    if name:
        env.setdefault('USER', name)
        env.setdefault('LOGNAME', name)
    return env


def _rate_limit_summary(event) -> "dict | None":
    """Secret-free summary of native's ``rate_limit_event`` (#43).

    ``overageStatus: "allowed"`` only means overage is permitted, not in use;
    paid use is ``isUsingOverage`` true or the ``overage`` window type.
    Subscription windows (``five_hour``, ``seven_day``, ``seven_day_opus``,
    ``seven_day_sonnet``, ``seven_day_overage_included``) are not paid use.
    ``windows`` keeps each reported window's utilization, reset and status;
    ``utilization`` is the fuller of the 5-hour and weekly ones."""
    info = event.get('rate_limit_info') if isinstance(event, dict) else None
    if not isinstance(info, dict):
        return None
    window = str(info.get('rateLimitType') or '')
    summary = {'window': window, 'overage_status': str(info.get('overageStatus') or ''),
               'using_overage': bool(info.get('isUsingOverage')) or window == 'overage'}
    for key, source in (('status', 'status'), ('overage_disabled_reason', 'overageDisabledReason')):
        if isinstance(info.get(source), str) and info[source]:
            summary[key] = info[source]
    # Epoch seconds: when the plan window frees up, and when the extra-usage allowance does.
    for key, source in (('resets_at', 'resetsAt'), ('overage_resets_at', 'overageResetsAt')):
        if _finite(info.get(source)):
            summary[key] = info[source]
    # Every plan window native reports (unifiedWindows: five_hour, seven_day, ...), each kept on its own: for the
    # plan-limit history, and for a /usage that get_usage cannot answer (a token login, #1096).
    windows, raw_windows = {}, info.get('unifiedWindows')
    for name, raw in (raw_windows.items() if isinstance(raw_windows, dict) else ()):
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        entry = {key: raw[source] for key, source in (('utilization', 'utilization'), ('resets_at', 'resetsAt'))
                 if _finite(raw.get(source))}
        if isinstance(raw.get('status'), str) and raw['status']:
            entry['status'] = raw['status']
        if entry:
            windows[name] = entry
    if windows:
        summary['windows'] = windows
    # The fuller account-wide window (0..1 fraction), for an extra_usage reserve (#398).
    used = [windows[name]['utilization'] for name in ('five_hour', 'seven_day') if 'utilization' in windows.get(name, {})]
    if used:
        summary['utilization'] = max(used)
    return summary


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _rejected_rate_limit(event):
    """Epoch reset and rejected plan-window headers from a rejected ``rate_limit_event``, else ``(None, None)``."""
    info = event.get('rate_limit_info') if isinstance(event, dict) else None
    if not isinstance(info, dict) or str(info.get('status') or '').strip().lower() != 'rejected':
        return None, None
    raw = info.get('resetsAt')
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0:
        return None, None
    reset = round(raw / 1000 if raw > 1e11 else raw)
    headers = {'anthropic-ratelimit-unified-status': 'rejected', 'anthropic-ratelimit-unified-reset': str(reset)}
    claim = str(info.get('rateLimitType') or '').strip()
    if claim:
        headers['anthropic-ratelimit-unified-representative-claim'] = claim
    return reset, headers


def _stderr_tail(native_stderr):
    """The first native stderr lines, for the raised error - a gateway-only failure with
    stderr sent to DEVNULL is undiagnosable (#44): the reporter had to patch the plugin to
    learn the stream was empty."""
    text = ' '.join(line.strip() for line in native_stderr if line.strip())
    return f' (native stderr: {text[:400]})' if text else ''


def _replay_refusal(ack, version, cli, requested, native_stderr):
    """The error for a replayed turn native did not acknowledge with zero turns: what came back, and from which Claude
    Code (its own init event, since PATH can hold another one than the user's shell). Error text only, credentials and
    addresses masked: the text of a turn that ran is the user's conversation, so only its length is given."""
    said = str(ack.get('result') or '')
    if ack.get('is_error'):
        said = f"{said} {ack.get('errors') or ''}".strip()
        said = re.sub(r'sk-ant-[\w-]+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+', '[redacted]', said)[:200]
        said = f', text {said!r}' if said else ''
    else:
        said = f', {len(said)} characters of text' if said else ''
    hint, found = '', re.match(r'(\d+)\.(\d+)\.(\d+)', version or '')
    if ack.get('num_turns') and found and tuple(map(int, found.groups())) < _MIN_CLAUDE_VERSION:
        hint = f'. This Claude Code is too old for the plugin, which needs {".".join(map(str, _MIN_CLAUDE_VERSION))} or newer'
    return RuntimeError(
        f'Native history replay not supported: expected zero-turn acknowledgment, got num_turns {ack.get("num_turns")}, '
        f'is_error {ack.get("is_error")}, subtype {ack.get("subtype")}{said} (Claude Code {version or "version unknown"} at '
        f'{cli}, model request sent: {"yes" if requested else "no"}){hint}{_stderr_tail(native_stderr)}')


class _StdinWatch:
    """One watchdog thread for every stdin write of a request.

    A child that stops reading stdin blocks a plain write past the timeout; ``on_stall`` kills it then. A
    ``threading.Timer`` per write was one thread started per replayed frame (602 for a 300-round history).
    Here a write only records when it began. The thread never sleeps past ``timeout``, so it always wakes before
    the deadline of a write that began while it slept, and then sleeps until exactly that deadline.
    """

    def __init__(self, timeout, on_stall):
        self.timeout, self.on_stall, self.request = timeout, on_stall, None
        self.stalled = threading.Event()
        self._began = None
        self._done = threading.Event()
        self._thread = None

    def __enter__(self):
        self._began = time.monotonic()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name='claude-directsdk-stdin-watch')
            self._thread.start()
        return self

    def __exit__(self, *_):
        self._began = None

    def _run(self):
        wait = self.timeout
        while not self._done.wait(wait):
            began = self._began
            wait = self.timeout if began is None else began + self.timeout - time.monotonic()
            if wait <= 0:
                on_stall = self.on_stall
                if on_stall is not None:
                    self.stalled.set()
                    on_stall()
                return

    def stop(self):
        # The thread can run on for a moment after this. It must not hold the request meanwhile: through it the
        # client, which a caller that drops it expects collected, and its kept process ended, at once.
        self.on_stall = self.request = None
        self._done.set()


class Stream:
    def __init__(self, iterator, request):
        self.iterator, self.request = iterator, request
        self._advancing = threading.Lock()
        request.stream = weakref.ref(self)
    def __iter__(self):
        return self
    def __next__(self):
        with self._advancing:
            return next(self.iterator)
    def close(self):
        self.request.cancel()
        # An active consumer unwinds itself after cancellation. A paused/unstarted
        # generator has no active owner and can be finalized here.
        if self._advancing.acquire(blocking=False):
            try:
                self.iterator.close()
                with self.request.client._lock:
                    self.request.client._requests.discard(self.request)
            finally:
                self._advancing.release()
    def __enter__(self):
        return self
    def __exit__(self, *_):
        self.close()


class AsyncStream:
    def __init__(self, stream):
        self.stream = stream
    def __aiter__(self):
        return self
    async def __anext__(self):
        def advance():
            try:
                return True, next(self.stream)
            except StopIteration:
                return False, None
        try:
            present, item = await asyncio.to_thread(advance)
        except asyncio.CancelledError:
            self.stream.close()
            raise
        if not present:
            raise StopAsyncIteration
        return item
    async def aclose(self):
        self.stream.close()
    async def __aenter__(self):
        return self
    async def __aexit__(self, *_):
        await self.aclose()


def _private_dir(path):
    """Our own real directory, closed to others; hosts without a uid only get the type check."""
    info = os.lstat(path)
    return stat.S_ISDIR(info.st_mode) and (not hasattr(os, 'getuid') or (info.st_uid == os.getuid() and not info.st_mode & 0o077))


def _tighten(path):
    """Close a directory this process just created. Some filesystems hand back a fresh 0700 mkdir as
    0770, and _private_dir would then refuse our own directory on the next request, moving the cwd
    every time. One found open is never tightened or adopted. The mode changes through a descriptor
    opened without following links: a parent others can write lets them swap a symlink in after the
    mkdir, and chmod by name would then change whatever file of ours it points at. Best effort; the
    _private_dir check that follows decides."""
    if hasattr(os, 'getuid'):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return path
        try:
            os.fchmod(fd, 0o700)
        except OSError:
            pass
        finally:
            os.close(fd)
    return path


def _create_private(path):
    """Create path closed to others; False when something already sits there."""
    try:
        os.makedirs(path, mode=0o700)
    except FileExistsError:
        return False
    _tighten(path)
    return True


def _under_git(path):
    """True when path or a parent holds a `.git` entry, which is how Claude Code decides its "Is a git
    repository" line: it ignores GIT_CEILING_DIRECTORIES and counts any `.git`, even a broken one.
    Resolved first, as native's getcwd() sees it."""
    real = Path(os.path.realpath(path))
    return any(os.path.lexists(p / '.git') for p in (real, *real.parents))


def profile_workdir():
    """Native's cwd in this profile's Hermes home, or None when it would sit inside a git repo.

    Native names its cwd and whether it is a git repo in the environment block of every request
    (#385). A folder of our own outside any repo leaves those lines nothing wrong to say, unlike a
    tempdir under a repo, and Hermes' scratch prune never reaches it. Created one level at a time
    so a deleted profile's home is never brought back."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return None
    path = get_hermes_home() / 'plugin-data' / 'claude-subscription-directsdk' / 'workdir'
    try:
        if _under_git(path):
            return None
        for level in (path.parent.parent, path.parent):
            with suppress(FileExistsError):
                os.mkdir(level)
        _create_private(path)
        if not _private_dir(path):
            return None
    except OSError:
        return None
    return str(path)


def shared_workdir():
    """One native cwd for every client of this OS user, or None to fall back to a private one.

    Native writes its cwd into the environment block of every request (message 1 on Opus 5.5), so a
    per-client directory moved the prompt-cache prefix whenever Hermes built a new client (#14, #43).
    The path sits in a tempdir others may share: it must be our own real directory, closed to others,
    in a parent nobody else can rename it out of. The utime keeps Hermes' 24h scratch prune off it.
    """
    if os.name == 'nt':
        return _windows_shared_workdir()
    if not hasattr(os, 'getuid'):
        return None
    path = Path(tempfile.gettempdir()) / f'claude-directsdk-cwd-{os.getuid()}'
    try:
        parent = path.parent.stat().st_mode
        if parent & 0o022 and not parent & stat.S_ISVTX:
            return None
        _create_private(path)
        if not _private_dir(path):
            return None
        os.utime(path)
    except OSError:
        return None
    return str(path)


def _windows_shared_workdir():
    """Windows has no uid: key the path by the user name, and accept it only inside that user's own profile
    (the default %TEMP%, which other users cannot write) as a real directory, never a link or junction."""
    name = re.sub(r'[^A-Za-z0-9_.-]', '_', os.environ.get('USERNAME', ''))
    profile = os.environ.get('LOCALAPPDATA') or os.environ.get('USERPROFILE')
    if not name or not profile:
        return None
    path = Path(tempfile.gettempdir()) / f'claude-directsdk-cwd-{name}'
    try:
        if os.path.normcase(os.path.commonpath([os.path.realpath(path.parent), os.path.realpath(profile)])) != os.path.normcase(os.path.realpath(profile)):
            return None
        _create_private(path)
        # A link or junction resolves elsewhere; only our own real directory is used.
        if not path.is_dir() or os.path.realpath(path) != os.path.join(os.path.realpath(path.parent), path.name):
            return None
        os.utime(path)
    except (OSError, ValueError):
        return None
    return str(path)


_REQUEST_FILES = {'system.md', 'settings.json', 'tools.json', 'inert_mcp.py'}
_swept = False


def _sweep_dead_requests():
    """Once per process: delete request folders (they hold the system prompt) that a killed Hermes process left more
    than a day ago. Only a folder with our name and nothing but our own files in it goes."""
    with suppress(OSError):
        for entry in os.scandir(tempfile.gettempdir()):
            if not re.fullmatch(r'claude-directsdk-[a-z0-9_]{8}', entry.name):
                continue
            with suppress(OSError):
                if time.time() - entry.stat(follow_symlinks=False).st_mtime > 86400 and entry.is_dir(follow_symlinks=False) \
                        and set(os.listdir(entry.path)) <= _REQUEST_FILES:
                    shutil.rmtree(entry.path, ignore_errors=True)


_process_cwd = None
_process_cwd_lock = threading.Lock()


def process_workdir():
    """One private cwd for every client in this process when the shared one is refused.

    Hermes builds new clients for new chats, auxiliary calls and background review; a cwd per client
    moved message 1 for each of them, so none could reuse the conversation's cached prefix. The
    directory is as private as a per-client one (our mkdtemp, checked on every use); it only lives as
    long as the process. Recreated at the same path after a prune, never adopted when someone else
    recreated it.
    """
    global _process_cwd
    with _process_cwd_lock:
        if _process_cwd is not None:
            # A predictable path in a shared tempdir: never adopt one someone else recreated.
            try:
                _create_private(_process_cwd)
                ours = _private_dir(_process_cwd)
            except OSError:
                ours = False
            if ours:
                os.utime(_process_cwd)
                return _process_cwd
        _process_cwd = _tighten(tempfile.mkdtemp(prefix='claude-directsdk-cwd-'))
        atexit.register(shutil.rmtree, _process_cwd, ignore_errors=True)
        return _process_cwd


def _queried(frame):
    """A copy of the user frame native answers, marked as Hermes' text, never a command line: native runs a turn that
    opens with one of its built-in names (/skills, /help, /cost) as a local command even under --disable-slash-commands,
    and answers with no model request (#550), and notes "The user @-mentioned X" for any @word (#852). Native's own SDK
    mark for such a message; the text it sends is unchanged. Every user frame native is handed carries it, replayed
    ones (shouldQuery false) too."""
    return {**frame, 'text_not_typed': True}


# An update takes the Claude Code binary away and puts a new one in its place within seconds. A process that has already
# run this binary waits for it, counted once per disappearance; one it never saw is missing at once. Kept short: when
# the update itself failed, the chat this turn falls back to may be what repairs it.
UPDATE_GAP_S = 60
_seen_cli, _gone_since = set(), {}


def _resolve_program(command, env):
    """``resolve_claude``, but None for the ~1 KB placeholder npm unpacks before its install script fetches the program."""
    resolved = resolve_claude(command, env)
    with suppress(OSError):
        if resolved and npm_modules(resolved[0]) and os.path.getsize(resolved[0]) < 100_000:
            return None
    return resolved


def _resolve_through_update(command, env, cancelled, timeout, beat):
    """A generator returning ``resolve_claude(command, env)``; while it waits it yields ``beat()`` about once a second,
    as ``concurrency.acquire`` does, so Hermes' stale timer sees a live call."""
    key = (*(command or ()), env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND'))
    resolved = _resolve_program(command, env)
    if resolved is None and key in _seen_cli:
        now = time.monotonic()
        end = min(_gone_since.setdefault(key, now) + UPDATE_GAP_S, now + timeout)
        if now < end:
            logger.warning('Claude Code at %s is gone, probably being updated; waiting up to %.0f s for it',
                           (command or [key[-1] or 'claude'])[0], end - now)
        next_beat = now + 1
        while resolved is None and time.monotonic() < end:
            if cancelled.wait(.2):
                raise RuntimeError('Claude request cancelled')
            if time.monotonic() >= next_beat:
                next_beat = time.monotonic() + 1
                yield beat()
            resolved = _resolve_program(command, env)
    if resolved is not None:
        _seen_cli.add(key)
        _gone_since.pop(key, None)
    return resolved or resolve_claude(command, env)


class Client:
    HERMES_SKIP_TRANSPORT_WRAP = True
    HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self, command=None, args=None, env=None, timeout=180, api_key=None, **_):
        # The pooled Claude login core selected (`hermes auth add`), or None for the profile's single login. Core
        # rebuilds this client with the next row after a usage limit, so one client keeps one login.
        self._login = pool_login(api_key)
        self._rejected_console_key = is_console_api_key(api_key)
        # Hermes snapshots routing metadata from client-shaped objects; this is not a credential.
        self.api_key = 'external-process'
        self.base_url = 'process://claude-subscription-directsdk-experimental'
        self.env = dict(env) if env is not None else None
        source_env = self.env if self.env is not None else os.environ
        self._explicit_command = ([command] if isinstance(command, str) else list(command)) if command else None
        self._args = list(args or [])
        resolved_cmd = command or (source_env.get('CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND') or '').strip() or 'claude'
        self.command = ([resolved_cmd] if isinstance(resolved_cmd, str) else list(resolved_cmd)) + list(self._args)
        self._initial_command = list(self.command)
        self.timeout = timeout if isinstance(timeout, (int, float)) else 180
        # close() ends the kept process, never another call (#378); a step serving when it lands keeps no process.
        self._lock, self._requests, self._close_epoch = threading.Lock(), set(), 0
        # The one native kept alive for this client (Hermes keeps a client per agent), and whether a step uses it.
        self._session, self._stepping = None, False
        # A client Hermes drops without close() must not keep its process for the idle hour: the finalizer hands
        # whatever this holder names to the reaper once the client is collected (the holder, not the client, is what
        # it references).
        self._kept = {'native': None}
        _start_reaper()
        # Not at interpreter exit, when the reaper may no longer run: _kill_draining ends every kept process there.
        weakref.finalize(self, _end_orphan, self._kept).atexit = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def effective_output_cap(self, **kwargs):
        """The output cap ``create(**kwargs)`` will send, for Hermes' prompt-cache warmer.

        The warmer replays only when this is at most the cap it asked for. We report the
        ``max_tokens`` copied into the request body and ``CLAUDE_CODE_MAX_OUTPUT_TOKENS``.
        A call with no cap, a non-positive cap, or both limit fields (which ``create``
        rejects) reports a value above any replay cap, so warming is skipped instead of
        paying for an unbounded reply. Adaptive thinking is not given extra headroom here:
        the cap we write is the cap we report.
        """
        cap = kwargs.get("max_tokens")
        completion = kwargs.get("max_completion_tokens")
        extra = kwargs.get("extra_body") if isinstance(kwargs.get("extra_body"), dict) else {}
        if cap is not None and completion is not None:
            return 2**31
        if completion is not None:
            cap = completion
        elif cap is None and type(extra.get("max_tokens")) is int:
            cap = extra["max_tokens"]
        if type(cap) is not int or cap < 1:
            return 2**31
        return cap

    def cancel(self):
        """Fast cross-thread cancellation: signal owned groups; never close caller-thread FDs."""
        with self._lock:
            requests = tuple(self._requests)
        try:
            for request in requests:
                request.cancel()
        finally:
            self._end_session()  # the kept process ends however the requests' cancels went

    def close(self):
        # Calls in flight are left alone by design (#378): Hermes' auxiliary cache closes a client bound to a
        # different live event loop, and cancelling its requests here killed parallel tool calls still running on
        # that loop; each request owns and reaps its own native, and Stream.close()/cancel() stay the per-request
        # stop. Later calls are not refused. The kept process is the client's own, between steps: it ends now, and a
        # step that is serving when close() lands hands its process to no one.
        with self._lock:
            self._close_epoch += 1
        self._end_session()

    def _end_session(self, native=None, idle=False, gen=None):
        """Kill the idle kept session (only ``native`` when given: the idle timer's own; with ``idle``, only while it
        waits for its user, as eviction requires; with ``gen``, only in that idle period); whether it did."""
        with self._lock:
            if self._session is None or (native is not None and self._session is not native) or (
                    idle and self._session.idle_since is None) or (gen is not None and self._session.idle_gen != gen):
                return False
            native, self._session, self._kept['native'] = self._session, None, None
        native.kill()
        native.release()
        return True

    def _keep(self, native, frames, expect, request):
        """Make ``native`` this client's kept session; False when cancel() got there first, None when close() did.

        Ownership moves from the request to the client in one step, under both locks: a stop lands wholly before
        (it kills through the request, and the step ends cancelled) or wholly after (it finds the session)."""
        native.frames, native.expect = frames, expect
        # Its step's stdin watchdog holds that step's request, and through it this client: it ends with the step.
        native.stop_watch()
        # The timer holds no reference to this client: a bound method would keep a dropped client, and with it the
        # process, alive for the whole idle hour. Once the client is gone the timer ends the process itself.
        end = weakref.WeakMethod(self._end_session)

        native.idle_gen = gen = native.idle_gen + 1

        def ended(idle_gen=None):
            """The idle hour passed (``idle_gen``: that idle period's), or native exited on its own (its reader calls
            this). A timer that fired as a step took the process over must not end its next park or idle period."""
            method = end()
            if method is not None:
                method(native, gen=idle_gen)
            else:
                _end_orphan_native(native)
        native.idle = threading.Timer(session_idle_seconds(SESSION_IDLE_S), ended, kwargs={'idle_gen': gen})
        native.on_exit = ended
        native.idle.daemon = True
        native.idle_since, native.end = (time.monotonic(), end) if expect == 'user' else (None, None)
        with self._lock, request.lock:
            if request.cancelled.is_set():
                return False
            if request.close_epoch != self._close_epoch:
                return None  # close() landed: the step's answer stands (#378) and its process is kept by no one
            self._session, self._stepping, self._kept['native'] = native, False, native
            native.serving = False
            request.process = request.admission = None
            # Idle from here on, so its max_concurrent slot goes back now, not when the caller ends the stream.
            slot, native.slot = native.slot, None
            if expect == 'user':
                # A parked call is not idle: native waits on Hermes' tool, however long it runs.
                native.idle.start()
        if slot is not None:
            slot.release()
        if native.process.returncode is not None or native.doubt is not None:
            # It exited, or doubted, before it was the session: its reader found nothing to end. Ending is idempotent;
            # only the log line is claimed once (the reader or the step may have logged the doubt already).
            if native.doubt is not None:
                native.end_doubted()
            ended()
        return True

    def _resume(self, ident, frames, version):
        """The kept session and how this step continues it, else (None, None) after ending it (``version``: the
        Claude Code version this step may keep a process on, None for none)."""
        with self._lock:
            native, self._session, self._kept['native'] = self._session, None, None
            if native is not None:
                native.serving = True
        if native is not None:
            native.idle.cancel()
            native.idle_since = None  # serving a step now: never evicted
            how = ('version' if native.version != version else 'launch' if native.ident != ident else native.doubt or
                   (native.resumes(frames) if native.settled() else 'exited'))
            if not isinstance(how, str):
                return native, how
            self._restart(native, how)
        return None, None

    @staticmethod
    def _restart(native, why):
        """End a kept session this step cannot continue; Hermes' logs say why (a rising rate is visible there)."""
        if why is not None and why == native.doubt:
            native.end_doubted()  # logs it, unless the reader or the hand-over already did
        else:
            logger.debug('Claude session restart (%s): replaying into a new process', why)
        native.kill()
        native.release()

    def _workdir(self):
        """The profile's own cwd, else the shared tempdir one, else the one private cwd of this process.
        Native runs no tools of its own (`--tools ''`): Hermes runs every tool in its own cwd."""
        return profile_workdir() or shared_workdir() or process_workdir()

    def create(self, **kwargs):
        # Hermes' auxiliary seam returns this same object and awaits create. A running loop alone
        # does not mean the caller awaits: Hermes' NeMo Relay managed execution runs the agent's
        # *sync* provider callback inside asyncio.run, and a coroutine handed back there is never
        # awaited (TypeError in relay_llm._jsonable). Go async only for a coroutine caller.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            caller = sys._getframe(1).f_code.co_flags
            if caller & (inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR | inspect.CO_ITERABLE_COROUTINE):
                return self._acreate(**kwargs)
        return self._create(**kwargs)

    async def _acreate(self, **kwargs):
        request = self._register()
        try:
            result = await asyncio.to_thread(self._create, request, **kwargs)
            return AsyncStream(result) if kwargs.get('stream') else result
        except asyncio.CancelledError:
            # Only this call: a sibling request on the shared client keeps running.
            request.cancel()
            with self._lock:
                self._requests.discard(request)
            raise

    def _register(self):
        request = Request(self)
        with self._lock:
            request.close_epoch = self._close_epoch
            self._requests.add(request)
        return request

    def _create(self, request=None, **kwargs):
        # Register before preparing, so a cancel during a slow history build reaches this call.
        request = request or self._register()
        try:
            # What the installed Claude Code says about its models: this process's one frozen snapshot (the one the
            # profile sized the context window from), a stat-only read, never a spawn.
            facts = installed_facts(self.command, self.env)
            body, manifest, names = request_body(kwargs, facts)
            system, frames = prepare_history(kwargs.get('messages', []), names)
            if not isinstance(kwargs.get('model'), str) or not kwargs['model']:
                raise RequestRejected('model is required')
            if names_foreign_model(kwargs['model']):
                raise ClaudeModelNotFound(kwargs['model'])
        except BaseException:
            with self._lock:
                self._requests.discard(request)
            raise
        stream = Stream(self._run(request, kwargs, body, manifest, names, system, frames, facts), request)
        if kwargs.get('stream'):
            return stream
        try:
            for chunk in stream:
                if hasattr(chunk, '_response'):
                    return chunk._response
            raise RuntimeError('Native response missing')
        finally:
            stream.close()

    def _run(self, request, kwargs, body, manifest, names, system, frames, facts=None):
        try:
            for first in (True, False):
                retry = yield from self._attempt(request, kwargs, body, manifest, names, system, frames, facts, first)
                if not retry:
                    return
                if request.cancelled.is_set():
                    raise RuntimeError('Claude request cancelled')
        finally:
            with self._lock:
                self._requests.discard(request)

    def _attempt(self, request, kwargs, body, manifest, names, system, frames, facts, first):
        retry_refresh = False
        hermes_names = {native: hermes for hermes, native in names.items()}
        native, state, stepping, slot = None, {}, False, None
        try:
            timeout = kwargs.get('timeout', self.timeout)
            timeout = getattr(timeout, 'read', timeout)
            if not isinstance(timeout, (int, float)) or timeout <= 0:
                raise RequestRejected('timeout must be positive seconds')
            global _swept
            if not _swept:
                _swept = True
                threading.Thread(target=_sweep_dead_requests, daemon=True, name='directsdk-sweep').start()
            env = _with_login_identity(_with_windows_essentials(dict(self.env if self.env is not None else os.environ)))
            if self.env is None:
                # Explicit env= is a controlled fixture and keeps its login; only Hermes' own env is filtered.
                drop_api_credentials(env)
                conflicts = [key for key in ('ANTHROPIC_BASE_URL',) if env.get(key)]
                conflicts += [key for key in ('CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY') if env.get(key, '').lower() not in ('', '0', 'false', 'no', 'off')]
                if conflicts:
                    raise RequestRejected('OAuth provider refuses conflicting native auth/backend overrides: ' + ', '.join(conflicts))
                # The refusal above saw the inherited overrides; the rest of Hermes' internal
                # credential names never ride along either (#514): the launch profile's custom
                # endpoint key_env, HERMES_CUSTOM_*/HERMES_PROVIDER_* keys, GATEWAY_RELAY_* auth,
                # Tier-1 infrastructure and other-provider credentials.
                scrub_hermes_internal_env(env)
            # Fail with the install hint, not a Popen FileNotFoundError, when Claude Code is absent.
            # Keep inherited CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND on the same stale-pin recovery path as setup_status.
            explicit_cmd = self.command if (self._explicit_command is not None or self.command != self._initial_command) else None
            resolved = yield from _resolve_through_update(explicit_cmd, env, request.cancelled, timeout,
                                                          lambda: self._chunk(kwargs['model'], {}))
            if resolved is None:
                raise ClaudeCodeMissing(missing_hint(explicit_cmd, env))
            if explicit_cmd is None and self._args:
                resolved = resolved + self._args
            if self._rejected_console_key:
                raise ClaudeCodeLoggedOut(CONSOLE_KEY_HINT)
            apply_config_dir(env)
            if self._login:
                apply_pool_login(env, self._login)
            elif self.env is None:
                # The serving profile's own token, or none when its claude_config_dir picks the login.
                apply_login(env)
            # A refresh lock an earlier native left mid-refresh would fail this request (claude-code#95236).
            reap_orphaned_refresh_lock(env)
            # Anthropic or the profile's opted-in gateway; an explicit Client(env=...) fixture may name its own.
            upstream = (Upstream(env['ANTHROPIC_BASE_URL'], None, None, False) if env.get('ANTHROPIC_BASE_URL')
                        else resolve_upstream())
            # Wait for a free slot (#329), then check extra usage: calls that ran meanwhile may have crossed the limit.
            # A kept process holds a slot only while it serves a step; idle or parked between steps it holds none.
            slot = yield from concurrency.acquire(max_concurrent, request.cancelled, timeout,
                                                  lambda: self._chunk(kwargs['model'], {}))
            # The extra_usage setting refuses here, before anything is billed (#43).
            check_extra_usage(resolved, dict(env), upstream)
            # An inherited effort level would override the --effort Hermes passes below.
            for key in ('CLAUDE_CODE_EXTRA_BODY', 'CLAUDE_CODE_EFFORT_LEVEL'):
                env.pop(key, None)
            env.update(ENABLE_TOOL_SEARCH='false', CLAUDE_CODE_MAX_RETRIES='0', DISABLE_AUTO_COMPACT='1', DISABLE_COMPACT='1')
            # Telemetry and feature flags follow the user's claude_code_telemetry setting, read per spawn.
            apply_traffic_policy(env)
            # Hermes asked for a 5m cache on this request (a delegated child). A `-p` turn is native's main
            # conversation bucket, so its own variable is the one that applies; a tier the user exported wins.
            if kwargs.get('hermes_cache_ttl') == '5m':
                env.setdefault('CLAUDE_CODE_PROMPT_CACHE_TTL', '5m')
            egress_env(env, upstream)
            # Hermes owns budgets; native's replayed reminder invalidates cached history.
            env['CLAUDE_CODE_TOTAL_TOKENS_REMINDER'] = 'off'
            # Native's "user hasn't heard from you" reminder counts steps since the user's message: a kept
            # native sees them live and adds it on the turn's 6th call, a replay only on the next turn's.
            env['CLAUDE_CODE_SILENT_TURN_REMINDER'] = '0'
            # Hermes owns memory and instructions. --setting-sources '' leaves auto memory and the managed
            # CLAUDE.md loading, and native would put them in the conversation as a reminder on the user's
            # turn, where Claude reads Claude Code's notes as text smuggled into the user's message (#195).
            # Hermes owns context and tools. Native's @path expansion reads a file and injects it
            # as a synthetic Read result without a Hermes tool call or approval (#467).
            env.update(CLAUDE_CODE_DISABLE_AUTO_MEMORY='1', CLAUDE_CODE_DISABLE_CLAUDE_MDS='1',
                       CLAUDE_CODE_DISABLE_FILE_MENTIONS='1')
            # One native session per conversation: native names a per-session scratchpad directory in the
            # environment message near the top of every request, so a new session id per spawn moved the cache
            # prefix on every call while feature flags are on.
            session_id = conversation_session_id(system, frames)
            # Everything a native is launched with: a kept one serves a step only while this is unchanged.
            # Native names its cwd in the environment block of every request: the serving profile's own folder (#385),
            # which a multiplexed gateway binds per call, so a kept process launched in another folder cannot serve.
            ident = hashlib.sha256(json.dumps([resolved, sorted(env.items()), upstream and [upstream.url, upstream.proxy],
                                               kwargs['model'], native_model(kwargs['model'], facts), body, system, session_id,
                                               self._workdir()],
                                              default=str).encode()).hexdigest()
            enabled, cap = session_settings()
            # max_sessions 0 keeps no process for this profile, one kept under a higher cap before included. A resume
            # asks for no place, so the cap is read here, as session_mode is, and not only when a new process asks.
            off = 'session_mode off' if not enabled else 'max_sessions 0' if cap == 0 else None
            enabled = off is None
            ends = off or (not manifest and kwargs.get('hermes_auxiliary') is not True and 'no tools')
            if ends:
                # Session mode is off for this profile, or the agent's own call carries no tools: a process kept before
                # (even one parked) cannot serve it and ends now. An auxiliary call (title, summary) leaves it alone
                # unless the profile keeps none.
                if self._end_session():
                    logger.debug('Claude session ended (%s): %s', ends, 'this call cannot use it' if ends == 'no tools'
                                 else 'every step of this profile runs per-call')
            # An auxiliary call (summary, title) or a tool-less one is a single step: a one-shot, never kept.
            session = bool(enabled and manifest and kwargs.get('hermes_auxiliary') is not True)
            # Kept mode runs only on a Claude Code version the session tests passed on; any other runs per-call. The
            # version is what a process of this binary reported in its init event: until one has, the step runs per-call.
            seen, version = claude_version(resolved) if session else (False, None)
            tested = session and seen and session_tested(version, resolved)
            with self._lock:
                # One step at a time uses the kept native; a concurrent call on this client runs one-shot.
                session = stepping = session and not self._stepping
                self._stepping = self._stepping or session
            native, how = self._resume(ident, frames, version if tested else None) if session else (None, None)
            # A new process is kept only once the conversation has had session_min_rounds tool rounds (Hermes' frames of
            # tool results): before that the saving is small and the memory not worth holding (short chats, most
            # subagents). A kept one still continues, or restarts, as its history says.
            rounds = sum(f['type'] == 'user' and any(b.get('type') == 'tool_result' for b in f['message']['content'])
                         for f in frames)
            session = session and tested and (native is not None or rounds >= session_min_rounds())
            while True:
                if native is None:
                    # At the process cap with no kept process to evict, this step runs one-shot: the same bytes at the
                    # per-call cost.
                    unproven_first = None
                    unlisted = session and version not in session_versions()
                    if unlisted and version in _unmatched:
                        session = False
                    reservation = _place(cap) if session else None
                    session = reservation is not None
                    try:
                        if session and unlisted:
                            # A release not on the list (session_unlisted_versions force or self-test): the kept
                            # process's first request is held to per-call's own build too, as its first resumed one
                            # always is, so no request shape the self-test did not run reaches upstream unproven. None
                            # built: per-call. A probe that raises still gives the place back (finally below).
                            unproven_first = self._per_call_request(request, env, resolved, upstream, kwargs, body,
                                                                    manifest, system, frames, timeout, session_id, facts)
                            session = unproven_first is not None
                        native = self._launch(request, env, resolved, upstream, kwargs, body, manifest, system, frames, timeout, session_id, session,
                                              reservation if session else None, version, facts=facts)
                    finally:
                        # However the launch ended, the reservation is spent: native holds the place now, or nothing does.
                        with _live_lock:
                            _live.discard(reservation)
                    native.ident, native.version, native.slot = ident, version, slot
                    if session and unproven_first is not None:
                        native.admission.expected = unproven_first
                    try:
                        native.replay(request, frames, timeout)
                    except _Doubt as doubt:
                        # Nothing has gone upstream yet: this step replays on a fresh one-shot.
                        self._restart(native, doubt.why)
                        native, session = None, False
                        continue
                    if not session:
                        native.send(request, None, timeout)
                else:
                    expected = None
                    if not native.proven:
                        # Its first resumed request is the first with rows native built itself past the launch's replay,
                        # so no earlier request proves them: it goes upstream only as per-call's own bytes.
                        expected = self._per_call_request(request, env, resolved, upstream, kwargs, body, manifest, system,
                                                          frames, timeout, session_id, facts)
                        # The probe took a while: drop what native echoed of its last step meanwhile, as _resume did.
                        why = 'unproven' if expected is None else None if native.settled() else 'exited'
                        if why:
                            self._restart(native, why)
                            native = None
                            continue
                    with request.lock:
                        if request.cancelled.is_set():
                            raise RuntimeError('Claude request cancelled')
                        request.process, request.admission, request.env = native.process, native.admission, native.env
                    native.slot = slot
                    native.admission.rearm(timeout, frames[-1]['message']['content'], frames, expected)
                    native.proven = True
                    native.admission.eager = session_id not in _BUFFER_TOOL_INPUT
                    try:
                        if how[0] == 'user':
                            native.send(request, _queried(how[1]), timeout)
                        else:
                            if how[0] == 'steer':
                                # Native reads its stdin in order, so the steer is queued when the results arrive and
                                # goes up with them in one request (as its own row; the relay puts it back where Hermes
                                # has it).
                                native.send(request, _queried(how[2]), timeout)
                            native.deliver(how[1])
                    except TimeoutError:
                        raise  # the step's own deadline passed while native would not read: no replay after it
                    except OSError:
                        # It exited after the resume check, before this write: nothing went upstream. Replay instead.
                        self._restart(native, 'exited')
                        native = None
                        continue
                try:
                    stepped = yield from self._step(request, native, state, kwargs, hermes_names, session, session_id, resolved, env,
                                                    frames, timeout, first)
                    if stepped == 'retry_refresh':
                        retry_refresh = True
                        return True
                    if stepped != 'diverged':
                        break
                    # The relay refused the kept native's request before upstream (rows that do not line up, not the
                    # previous request extended, not per-call's bytes). Replay instead.
                    why = 'diverged'
                    if native.admission.unversioned:
                        # Its own init never named the allowed version: this step runs per-call.
                        why, session = 'version', False
                    elif native.admission.expected is not None and native.admission.last_forwarded is None and \
                            native.version not in session_versions():
                        # An unlisted release's new process did not send per-call's first request: another would not
                        # either, so this step runs per-call, and so does every later one on this release here.
                        session = False
                        if native.version not in _unmatched:
                            _unmatched.add(native.version)
                            logger.warning('claude-subscription-directsdk: Claude Code %s is not on the tested list and '
                                           'its kept process did not send per-call\'s first request; it runs per-call '
                                           'from now on in this Hermes process', native.version)
                    elif native.admission.transport_retry_used:
                        # It was native's retry of a request whose connection failed before delivery (#664), which is
                        # not per-call's request. A one-shot replays the step as per-call runs it, retry included: a
                        # new kept process would meet the same failure and be replayed again, without end.
                        session = False
                except _Doubt as doubt:
                    # Before its request went upstream: this step replays per-call bytes on a fresh one-shot.
                    why, session = doubt.why, False
                self._restart(native, why)
                native = None
        except (ClaudeCodeLoggedOut, ClaudeCodeMissing):
            # Main's fail-closed refusals (no Claude Code, no login, a Console key, an isolated profile on the shared
            # login, extra_usage's signed-out answer) come before a kept process is resumed. A per-call client keeps no
            # process on that login or binary, so neither does this one: the one kept between steps, parked on a tool
            # call (no idle timer) or idle, ends here. One that a step took is this step's and ends below.
            if native is None:
                self._end_session()
            raise
        finally:
            outcome = state.get('outcome')
            try:
                if native is not None:
                    native.stop_watch()  # a kept process between steps holds no watchdog thread
                if retry_refresh:
                    request.stop_attempt()
                else:
                    request.cancel()
                if native is not None and outcome not in ('kept', 'handed_off'):
                    if request.settling is not None and request.process is native.process and unreaped(native.process):
                        # The caller has its cancel error now; the slot frees when this native has exited.
                        native.slot, outcome = slot, 'handed_off'
                        _hand_off(native, request.settling)
                    else:
                        native.kill()
                        native.release()
            finally:
                if slot is not None and outcome != 'handed_off':
                    # A kept process gave its slot back in _keep (idempotent here); a handed-off one-shot frees it on exit.
                    slot.release()
                with self._lock:
                    if stepping and outcome != 'kept':
                        self._stepping = False
                if retry_refresh:
                    with request.lock:
                        request.process = request.admission = None

    def _per_call_request(self, request, env, resolved, upstream, kwargs, body, manifest, system, frames, timeout, session_id, facts=None):
        """The request a per-call step sends for ``frames``, from a one-shot whose relay keeps it and sends nothing
        upstream; None when it could not be had."""
        probe = self._launch(request, env, resolved, upstream, kwargs, body, manifest, system, frames, timeout, session_id, False,
                             probe=True, facts=facts)
        try:
            probe.replay(request, frames, timeout)
            probe.send(request, None, timeout)
            while probe.admission.probed is None and probe.receive(request, timeout) is not None:
                pass
        except TimeoutError:
            raise  # the step's deadline passed while the probe built nothing: no replay after it
        except (RuntimeError, OSError):
            if request.cancelled.is_set():
                raise
        finally:
            # However the probe ended (built its request, timed out, cancelled), its cleanup decides as the step's does:
            # its stdin watchdog stops, then the refresh-aware path either ends it or lets it finish saving a refreshed
            # login first (Request.stop_attempt; it leaves the request itself uncancelled).
            probe.stop_watch()
            if request.process is probe.process:
                request.stop_attempt()
            if request.settling is not None and request.process is probe.process and unreaped(probe.process):
                # The drain owns it now; the step's own process, if one follows, is the request's again.
                with request.lock:
                    settling, request.settling, request.process = request.settling, None, None
                _hand_off(probe, settling)  # it ends after the save
            else:
                probe.kill()
                probe.release()
        return probe.admission.probed

    def _launch(self, request, env, resolved, upstream, kwargs, body, tools, system, frames, timeout, session_id, session, reservation=None,
                version=None, probe=False, facts=None):
        """Start native for one step: a session (kept for the next step, taking the place ``reservation`` holds in
        ``_live``) or a one-shot (ends after this one)."""
        queried = frames[-1]['message']['content']
        # The queried frame lets the relay keep the cache breakpoint off native's per-request context.
        admission = relay(upstream, timeout, queried=queried)
        # A Hermes auxiliary one-shot (summary, title: marked by the profile hook, one turn, no tools) is
        # never replayed, so the relay drops its message cache marks instead of moving them.
        admission.one_shot = kwargs.get('hermes_auxiliary') is True and not json.loads(body)['tools'] and len(frames) == 1
        # A probe's relay keeps the request and forwards nothing, from before its Claude Code starts.
        admission.probe = probe
        admission.eager = session_id not in _BUFFER_TOOL_INPUT
        if session:
            admission.init_ok = threading.Event()
            # The relay keeps a kept native's requests byte-identical to what a fresh replay sends.
            admission.frames = frames
        with request.lock:
            request.admission = admission
        env = dict(env, ANTHROPIC_BASE_URL=admission.url)
        if session:
            # A parked call waits as long as Hermes runs the tool; Hermes bounds tool output itself.
            env.update(MCP_TOOL_TIMEOUT='86400000', MAX_MCP_OUTPUT_TOKENS='100000000')
        root = None
        try:
            # Inside the relay's cleanup: a launch directory that cannot be made must not leave the relay listening.
            root = _launch_dir()
            # Native settings apply env inside the process, avoiding execve's
            # per-argument/environment-string limit for full Hermes schemas.
            (root / 'settings.json').write_text(json.dumps({'env': {'CLAUDE_CODE_EXTRA_BODY': body}}), encoding='utf-8')
            (root / 'system.md').write_text(system, encoding='utf-8')
            parsed = json.loads(body)
            if 'max_tokens' in parsed:
                env['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(parsed['max_tokens'])
            # Native's built-ins are off. A session serves Hermes' tools as the SDK MCP server "hermes": native asks
            # for each call and waits for Hermes' result, so it never runs one. A one-shot with tools mounts main's inert
            # MCP helper, as main's per-call does: dontAsk denies the call locally (the helper would deny it too), and
            # native stops after one model step, where it reports the step's list price. Either way Claude Code has tools
            # of its own, so both describe the session the same way: from 2.1.353 a process whose own tool list is empty
            # tells the model it has no tools that run commands or read or write files. The tools go out in the extra
            # body, byte for byte the same. No tools means no helper (#42).
            mcp = {'hermes': {'type': 'sdk', 'name': 'hermes'}} if session else {}
            if not session and tools:
                (root / 'tools.json').write_text(json.dumps(tools), encoding='utf-8')
                (root / 'inert_mcp.py').write_text(INERT_MCP, encoding='utf-8')
                mcp = {'hermes': {'command': sys.executable, 'args': [str(root / 'inert_mcp.py'), str(root / 'tools.json')]}}
            limit = ['--allowedTools', 'mcp__hermes'] if session else ['--max-turns', '1']
            # The resolved path matters on Windows: CreateProcess finds claude.exe on PATH but not the npm claude.cmd shim.
            command = resolved + ['-p', '--model', native_model(kwargs['model'], facts), '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose', '--include-partial-messages', '--tools', '', '--system-prompt-file', str(root / 'system.md'), '--settings', str(root / 'settings.json'), '--setting-sources', '', '--strict-mcp-config', '--disable-slash-commands', *limit, '--permission-mode', 'dontAsk', '--no-session-persistence', '--mcp-config', json.dumps({'mcpServers': mcp})]
            # Native appends a per-turn effort message at its own level (the CLI default unless
            # --effort is given), which overrides the top-level output_config.effort from the extra body.
            effort = parsed.get('output_config', {}).get('effort')
            if effort:
                command += ['--effort', effort]
            command += ['--session-id', session_id]
            binary = version_key(resolved)  # before the spawn: an update after it is another binary
            native = Native(request, command, env, self._workdir(), admission, root, tools if session else None, binary,
                            version if session else None)
            if session:
                with _live_lock:
                    _live.discard(reservation)
                    _live.add(native)
            return native
        except BaseException:
            admission.close()
            if root is not None:
                shutil.rmtree(root, ignore_errors=True)
            raise

    def _step(self, request, native, state, kwargs, hermes_names, session, session_id, resolved, env, frames, timeout, first=False):
        """Stream one model step. ``state['outcome']`` is set before the final chunk: 'kept', 'handed_off' or 'done'.
        Returns 'diverged' when the relay refused a kept native's request before it went upstream."""
        admission = native.admission
        assistants, results, stopped, emitted = [], [], False, ''
        rate_limit = rejected_reset = rejected_window = None
        tool_stream = _ToolStream(hermes_names)
        native_error = native_error_code = None
        parked = unfinished = hung = streamed = False
        while True:
            # A finished answer waits for native's result line only so long.
            wait = min(timeout, RESULT_GRACE_S) if not results and _answered(admission, stopped, native_error) else timeout
            try:
                event = native.receive(request, wait)
            except _Doubt:
                if not admission.used:
                    raise
                # Native asks for a tool as soon as its call has streamed. The answer is upstream's and stands; the
                # process is not kept after it (native.doubt).
                continue
            except (RuntimeError, TimeoutError):
                if request.cancelled.is_set() or results or not _answered(admission, stopped, native_error):
                    raise
                hung = unfinished = True  # the drain ends a native that hangs
                break
            if event is None:
                unfinished = not results and _answered(admission, stopped, native_error)
                break
            kind = event.get('type')
            if kind == 'assistant':
                if event.get('error') or event.get('message', {}).get('error'):
                    detail = '\n'.join(b.get('text', '') for b in event.get('message', {}).get('content', []) if b.get('type') == 'text')
                    native_error, native_error_code = detail, event.get('error')
                else:
                    assistants.append(event['message'])
                    stopped = stopped or admission.capture.unstreamed
            elif kind == 'result':
                # Native's verdict on the step: the answer is complete, and its exit is never waited for.
                results.append(event)
                break
            elif kind == 'rate_limit_event':
                # Native reports the subscription window state in-stream;
                # dropping it leaves quota policy (#43) with no signal.
                summary = _rate_limit_summary(event)
                if summary:
                    rate_limit = summary
                    if native.observe is None:  # a kept native's reader has fed it already
                        observe_rate_limit(env, summary)
                reset, window_headers = _rejected_rate_limit(event)
                if reset is not None:
                    rejected_reset, rejected_window = reset, window_headers
            elif kind == 'stream_event':
                event = event['event']
                if event['type'] != 'ping':
                    streamed = True
                if event['type'] == 'message_stop':
                    stopped = True
                    # A session's tool step ends here: native now asks for each call over MCP and Hermes answers next
                    # step (a call it cannot parse it answers itself, then asks the relay again, which refuses).
                    capture = admission.capture
                    # Native dispatches every captured call, whatever the stop reason (max_tokens after a complete call).
                    if session and admission.used and capture.complete and (capture.unparsed or any(
                            b.get('type') == 'tool_use' for b in capture.message['content'])):
                        parked = True
                        break
                delta = event.get('delta', {})
                tool_deltas = tool_stream.deltas(event)
                if tool_deltas:
                    yield self._chunk(kwargs['model'], {'tool_calls': tool_deltas})
                elif delta.get('type') == 'text_delta':
                    emitted += delta['text']
                    yield self._chunk(kwargs['model'], {'content': delta['text']})
                elif delta.get('type') == 'thinking_delta':
                    yield self._chunk(kwargs['model'], {'reasoning_content': delta['thinking']})
                elif (event.get('content_block') or {}).get('type') in ('thinking', 'redacted_thinking'):
                    # The summary arrives only once the thinking is over; Hermes says "Thinking" from here.
                    # An older Hermes ignores the field and sees the same empty chunk as below.
                    yield self._chunk(kwargs['model'], {'reasoning_started': True})
                elif event['type'] not in ('message_stop', 'ping'):
                    # The model is working but has nothing to show: tool-call arguments (input_json_delta),
                    # thinking signatures, block boundaries. Hermes' stale detector only sees chunks, so
                    # without this a long tool call looks like a stall and the host kills a healthy request.
                    # A ping stays silent: it proves the connection is open, not that the model is working.
                    yield self._chunk(kwargs['model'], {})
        final = results[0] if results else {}
        fast = hung or bool(results) and not session and _fast_eligible(final, admission, stopped, native_error)
        returncode = 0
        if not (session or fast):
            # Not a clean admitted answer: native's own exit decides, as it always has.
            with suppress(subprocess.TimeoutExpired):
                native.process.wait(timeout=timeout)
            native.reader.join(timeout=1)
            native.err_drain.join(timeout=1)
            returncode = native.process.returncode
        # A kept native's exit is not waited for: it has one only when it ended (its reader reaped it).
        exited = native.process.returncode if session else returncode
        if request.cancelled.is_set():
            raise RuntimeError('Claude request cancelled')
        # A kept native refused by the relay, or gone before this step reached it: replay into a new one.
        if admission.diverged or (native.frames is not None and not admission.used and not assistants and not results):
            return 'diverged'
        if session and rate_limit is None and admission.used and native.rate_limit:
            # Native reports the plan window only when it changes: a kept one says nothing on a step that found the
            # window as its last report did, where a new process (per-call) reports that state again. The reserve
            # (#398) must see every step, so this one feeds the state the process last reported.
            rate_limit = native.rate_limit
            observe_rate_limit(env, rate_limit)
        if admission.used:
            if admission.status != 200 or not admission.capture.complete:
                # Native's last error is the admission denial; name the first attempt's outcome so reports are diagnosable.
                failure = ''
                if admission.failure:
                    failure = f', relay failure {admission.failure}'
                    if admission.failure_source:
                        failure += f' during {admission.failure_source}'
                first = f'first upstream attempt: status {admission.status}, capture ' + ('complete' if admission.capture.complete else 'incomplete') + failure + f', native retries denied: {admission.denied}'
                if admission.error_text():
                    first += ', upstream said: ' + admission.error_text()[:500]
                # The first attempt's real HTTP status; a 200 cut short or a relay failure has none.
                status = admission.status if isinstance(admission.status, int) and admission.status >= 400 else \
                    STREAM_ERROR_STATUS.get(str(admission.capture.error.get('type')))
                said, failed = native_error, admission.failure
                if failed and said and 'ANTHROPIC_BASE_URL' in said:
                    # Native saw only this relay hang up and blames "the gateway", which is this relay.
                    said = ('Could not reach ' if admission.failure_source == 'upstream_connect' else 'Lost the connection to ') + str(admission.upstream.hostname)
                elif not failed and not said and status is None:
                    said = f'Claude Code exited ({exited}) before the answer was complete{_stderr_tail(native.stderr)}'
                elif not failed and admission.status == 200 and not admission.capture.error:
                    failed = 'IncompleteRead'  # the stream just stopped, with no fault to name
                message = f'Incomplete upstream response ({first})' + (': ' + said if said else '')
                phrase = transport_phrase(failed)
                if phrase and phrase not in message.lower():
                    # Keep the transport class visible to core's message-based classifier.
                    message += f' [{phrase}]'
                raise ClaudeAPIError(message, status, request_id=admission.request_id, resets_at=admission.reset_at,
                                     plan_window=admission.plan_window, cli=resolved[0])
            assistants = [admission.capture.message]
            stopped = True
        native_failure_handled = admission.denied or (admission.used and assistants[0].get('stop_reason') == 'refusal')
        if native_error and not native_failure_handled:
            if native_error_code == 'authentication_failed' and not admission.used:
                # No usable login where Hermes runs native: it refuses before any upstream request; only its /api/hello pre-flight reaches the relay.
                # Name what was tried: bot surfaces resolve a different environment than the user's shell (#47).
                # The child's own HOME, not Hermes': that is where native looked for ~/.claude.
                home = env.get('HOME') or env.get('USERPROFILE')
                login = env.get('CLAUDE_CONFIG_DIR') or str((Path(home) if home else Path.home()) / '.claude')
                native.err_drain.join(timeout=1)
                # A concurrent process may have won the OAuth refresh. Retry locally once before
                # any output or upstream use: offline status can be stale, so keep the final login hint.
                rotate = self._login and pool_has_another_login(self._login)
                if (rotate or (first and not streamed and not assistants)) and login_confirmed_signed_in(resolved, env):
                    if not rotate:
                        return 'retry_refresh'
                    raise ClaudeAPIError(
                        f'Native authentication error (login verified signed in; native: {native_error}; '
                        f'cli: {resolved[0]}; login: {login}){_stderr_tail(native.stderr)}', 401)
                hint = logged_out_message(resolved[0], env.get('CLAUDE_CONFIG_DIR'), pooled=bool(self._login))
                raise ClaudeCodeLoggedOut(f'{hint} (native: {native_error}; cli: {resolved[0]}; login: {login}){_stderr_tail(native.stderr)}', hint)
            native_status = NATIVE_ERROR_STATUS.get(str(native_error_code))
            if native_error_code == 'rate_limit' and rejected_reset is not None:
                raise ClaudeAPIError('Native API error: ' + native_error, native_status,
                                     resets_at=rejected_reset, plan_window=rejected_window)
            raise ClaudeAPIError('Native API error: ' + native_error, native_status, cli=resolved[0])
        if unfinished:
            logger.warning('Claude Code %s after a complete answer, without its result line; the answer is kept%s',
                           'hung' if hung else f'exited ({exited})', _stderr_tail(native.stderr))
            results = [{'subtype': 'success'}]
            final = results[0]
        if not assistants or not stopped or not (parked or len(results) == 1):
            native.err_drain.join(timeout=1)
            raise RuntimeError('Incomplete native response: assistant, message_stop and one result required' + _stderr_tail(native.stderr))
        blocks = [b for a in assistants for b in a['content']]
        # Native routes only calls named as offered (mcp__hermes__<tool>) to Hermes over MCP; it answers any other itself.
        routed = all(b['name'].removeprefix(PREFIX) in hermes_names and b['name'].startswith(PREFIX) for b in blocks if b.get('type') == 'tool_use')
        calls = []
        for block in blocks:
            if block.get('type') == 'tool_use':
                block['name'], name = offered_tool_name(block['name'], hermes_names)
                calls.append({'id': block['id'], 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(block['input'], separators=(',', ':'), allow_nan=False)}})
        refused = any(a.get('stop_reason') == 'refusal' for a in assistants)
        parsed_calls = list(calls)
        # A call whose arguments did not parse (cut at max_tokens, or invalid streamed JSON) reaches Hermes with
        # its raw arguments and finish length: Hermes never runs a call from a length reply, it re-sends the
        # request with a larger output cap (#164, #221). A refused call stays out (below).
        unparsed = [] if refused or not admission.used else admission.capture.unparsed_calls
        for call_id, native_name, raw in unparsed:
            calls.append({'id': call_id, 'type': 'function', 'function': {'name': offered_tool_name(native_name or '', hermes_names)[1], 'arguments': raw}})
        if unparsed and not any(a.get('stop_reason') == 'max_tokens' for a in assistants):
            # Not a cut: the API streamed invalid JSON. This conversation's next requests buffer and validate.
            _buffer_tool_input(session_id)
        # A one-shot's tool step ends at --max-turns 1 (error_max_turns, exit 1) after native answers the call
        # locally (no such tool), or one it cannot parse; either way a complete step.
        boundary = (bool(calls) or bool(admission.capture.unparsed)) and final.get('subtype') == 'error_max_turns' and (fast or session or returncode == 1)
        if not (parked or boundary or unfinished or native_failure_handled) and (returncode != 0 or final.get('is_error') or final.get('subtype') != 'success'):
            raise RuntimeError('Native request failed: ' + str(final.get('subtype')) + _stderr_tail(native.stderr))
        usage = assistants[0]['usage'] if admission.used else final.get('usage')
        if not isinstance(usage, dict) or not all(isinstance(usage.get(k), (int, float)) for k in ('input_tokens', 'output_tokens')):
            raise RuntimeError('Native result missing complete token usage')
        # Native reports list price per process, cumulatively, and only when a turn ends: a tool step has none of its
        # own, and the turn's last step carries what the process spent since it last reported.
        spent = final.get('total_cost_usd')
        if isinstance(spent, (int, float)) and not isinstance(spent, bool):
            spent, native.cost = spent - native.cost, spent
        text = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
        if emitted != text:
            if text.startswith(emitted):
                yield self._chunk(kwargs['model'], {'content': text[len(emitted):]})
            else:
                raise RuntimeError('Native final text differs from incremental stream')
        thinking = ''.join(b.get('thinking', '') for b in blocks if b.get('type') == 'thinking') or None
        # A turn of thinking alone (no text, no tool call) is Claude stalling, not answering. Hermes promotes a
        # reasoning-only `stop` to the final answer, which ends the tool loop; left empty, its empty-response
        # recovery nudges the model on, as before summarized display. The signed thinking still replays.
        message = {'role': 'assistant', 'content': text or None, 'tool_calls': calls or None,
                   'reasoning_content': thinking if text or calls else None}
        carrier = {'type': CARRIER, 'version': 1, 'messages': assistants, 'projection': projection({**message, 'tool_calls': parsed_calls or None})}
        message['reasoning_details'] = [carrier]
        # An upstream refusal is Hermes' content_filter, as core's Anthropic transport maps it (even with a tool
        # call cut off by the classifier, which must not run): terminal, one fallback try, never retried as an
        # empty reply. Its reason rides stop_details, not a content block.
        if refused:
            details = next((a['stop_details'] for a in assistants if isinstance(a.get('stop_details'), dict)), {})
            explanation, category = details.get('explanation'), details.get('category')
            reason = (explanation.strip() if isinstance(explanation, str) and explanation.strip() else
                      f'provider refusal category: {category}' if isinstance(category, str) and category else None)
            # The request id is what Anthropic support needs to look a refusal up (#341).
            request_id = _request_id(admission.request_id)
            logger.warning('Claude refused the request: model=%s request_id=%s category=%s', kwargs['model'], request_id, category)
            message['refusal'] = f'{reason or "provider refusal"} (request_id={request_id})' if request_id else reason
            # The cut-off call stays out of what Hermes acts on: Hermes promotes a refusal to the text it shows
            # only when nothing else is in the message, so with the call kept the user read "no explanation".
            # The carrier above still holds native's turn as sent, refused tool_use included.
            message['tool_calls'], calls = None, []
        inp = usage['input_tokens'] + usage.get('cache_read_input_tokens', 0) + usage.get('cache_creation_input_tokens', 0)
        normalized_usage = {'prompt_tokens': inp, 'completion_tokens': usage['output_tokens'], 'total_tokens': inp + usage['output_tokens'], 'prompt_tokens_details': {'cached_tokens': usage.get('cache_read_input_tokens', 0)}, 'cache_creation_input_tokens': usage.get('cache_creation_input_tokens', 0), 'native_usage': usage,
                            'completion_tokens_details': {'reasoning_tokens': usage.get('output_tokens_details', {}).get('thinking_tokens', 0)},
                            'native_cost': {'total_cost_usd': spent, 'modelUsage': final.get('modelUsage')}}
        # The tier each cache write was granted at, where core reads it: Hermes sends this route no cache marker,
        # so without it /context can only assume 30 minutes.
        if tiers := cache_write_tiers(usage):
            normalized_usage['cache_creation'] = tiers
        normalized_usage['native_admission'] = {'upstream_requests': int(admission.used), 'blocked_requests': admission.denied, 'request_id': admission.request_id}
        if rate_limit:
            normalized_usage['native_admission']['rate_limit'] = rate_limit
        if admission.unrestored:
            normalized_usage['native_admission']['unrestored'] = admission.unrestored
        finish = 'content_filter' if refused else 'length' if unparsed else 'tool_calls' if calls else ('length' if any(a.get('stop_reason') in ('max_tokens', 'model_context_window_exceeded') for a in assistants) else 'stop')
        # Claude's message names the model an alias (`opus`) resolved to; core reads a stream's from its last chunk.
        answered = assistants[-1].get('model') or kwargs['model']
        response = obj({'id': assistants[-1].get('id', 'claude-native'), 'model': answered, 'object': 'chat.completion', 'choices': [{'index': 0, 'finish_reason': finish, 'message': message}], 'usage': normalized_usage})
        # Calls already streamed are not repeated; a refused one gets only what makes its arguments parse.
        late = tool_stream.close_refused() if refused else [
            dict(tc, index=len(tool_stream.slots) + i) for i, tc in enumerate(c for c in calls if not tool_stream.streamed(c['id']))]
        chunk = self._chunk(answered, {'content': None, 'tool_calls': late or None, 'reasoning_details': [carrier], **({'refusal': message['refusal']} if refused else {})}, finish, normalized_usage)
        chunk._response = response
        # Fast return removes these per-request files while native drains: safe on POSIX;
        # ignore_cleanup_errors already tolerates files still held open on Windows.
        # Kept only when native holds exactly the history Hermes will send next: a clean step through the relay, every
        # call parked on Hermes, and nothing native answered itself (a call whose arguments only parse leniently, #538).
        # A turn that opens with '/' is kept too: per-call marks every frame it replays (#996), so its later steps send
        # the turn as Hermes wrote it, as the kept process holds it.
        clean = (session and not unfinished and admission.used and not admission.denied and not native_error and not refused and not unparsed
                 and not admission.capture.native_answers
                 and (routed if parked else final.get('subtype') == 'success' and not calls) and native.doubt is None)
        if session and native.doubt is not None:
            native.end_doubted()
        state['outcome'] = 'kept' if clean else 'handed_off' if fast else 'done'
        if fast:
            # The answer is complete at native's result: its exit is never waited for; the drain kills a native
            # that will not exit.
            with request.lock:
                request.process = request.admission = None
            _hand_off(native)
        if clean:
            reply = {k: v for k, v in copy.deepcopy(assistants[0]).items() if k != 'usage'}
            kept = self._keep(native, frames + [{'type': 'assistant', 'message': reply}],
                              frozenset(c['id'] for c in calls) if parked else 'user', request)
            if not kept:
                # The stop still held this step's process: it ends with the step (the finally below), native with it.
                state['outcome'] = 'done'
                if kept is False:
                    raise RuntimeError('Claude request cancelled')
        native.forget_launch()
        yield chunk
    @staticmethod
    def _chunk(model, delta, finish=None, usage=None):
        return obj({'id': 'claude-native', 'model': model, 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': None, 'tool_calls': None, 'reasoning_details': None, **delta}, 'finish_reason': finish}], 'usage': usage})
