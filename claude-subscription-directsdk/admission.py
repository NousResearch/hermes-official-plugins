"""Request-scoped native HTTP admission; credentials are forwarded, never persisted."""
import base64
import codecs
import copy
import errno
import gzip
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import selectors
import socket
import socketserver
import ssl
import sys
import threading
import time
from urllib.parse import unquote, urlsplit
import urllib.request


UNCACHEABLE = ('thinking', 'redacted_thinking')
# Anthropic's cache lookup checks at most this many positions back from a breakpoint, the breakpoint
# itself included, and allows this many breakpoints across tools, system and messages.
LOOKBACK = 20
MAX_BREAKPOINTS = 4
# Longest byte silence after the headers before the stream counts as dead. Anthropic documents no ping
# cadence ("any number of ping events"); this is native's own byte-level watchdog against api.anthropic.com
# (180 s, native 2.1.263-2.1.286). Behind this relay native widens its watchdog to 300 s, the same as Hermes'
# compression floor and stall detector, so a silent upstream surfaced as a stall instead of this error.
# Pings alone do not count while a text or a tool call must be flowing (Capture.must_flow): an answer stopped there
# on 27 December 2026 and Hermes waited its 900 s. On live answers the longest pause inside those parts was 0.5 s.
UPSTREAM_IDLE_SECONDS = 180
# How long a kept native's relay waits for that native's own init event before it refuses its request.
INIT_WAIT_SECONDS = 10.0
# Longest wait for the upstream to accept the connection and finish TLS. A cancel cannot interrupt this stage (the
# socket is not ours to close yet), and the request's own timeout can be half an hour.
CONNECT_SECONDS = 30
# Probe a quiet upstream socket so a dead path fails in ~30 s instead of waiting on TCP retransmits.
KEEPALIVE = (('TCP_KEEPIDLE', 15), ('TCP_KEEPALIVE', 15), ('TCP_KEEPINTVL', 5), ('TCP_KEEPCNT', 3))
GZIP_HOSTS = ('api.anthropic.com',)
STREAMING_HOSTS = ('api.anthropic.com',)
_gzip_latched = None
_GZIP_CA_ENV = ('SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE', 'NODE_EXTRA_CA_CERTS')
# Claude Code 2.1.302's origin-400 test. JavaScript's `$` never matches before a trailing newline, hence `\Z`;
# _JS_TRIM is what String.prototype.trimEnd removes (str.rstrip() keeps U+FEFF, strips U+001C-001F and U+0085).
_GO_BAD_JSON = re.compile(r'^bad json: (?:invalid character |unexpected EOF\Z|unexpected end of JSON input\Z|EOF\Z)')
_JS_TRIM = ' \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'


def _gzip_eligible(gate, payload, headers):
    target = gate.upstream
    return (target.hostname in GZIP_HOSTS and target.port in (None, 443) and not gate.proxy
            and not any(name in os.environ for name in _GZIP_CA_ENV)
            and os.environ.get('CLAUDE_CODE_GZIP_REQUEST_BODIES', '').lower() not in ('0', 'false', 'no', 'off')
            and len(payload) >= 4096 and _gzip_latched is None and 'Content-Encoding' not in headers)


def _rejection_kind(response, body):
    if response.status not in (400, 403, 415):
        return None
    if not (response.getheader('request-id') or '').startswith('req_') and response.getheader('cf-ray') is None:
        return 'non_anthropic_rejection'
    if response.status == 415:
        return 'unsupported_encoding'
    if response.status != 400:
        return None
    text = body[:8192].decode('utf-8', errors='replace')
    try:
        value = json.loads(text)
    except ValueError:
        return 'invalid_json_at_origin' if _GO_BAD_JSON.match(text.rstrip(_JS_TRIM)) else None
    if not isinstance(value, dict):
        return None
    error = value.get('error')
    if isinstance(error, dict):
        details, message = error.get('details'), error.get('message')
        if (isinstance(details, dict) and details.get('error_code') == 'request_body_encoding_unsupported') \
                or (isinstance(message, str) and message.startswith('Unsupported Content-Encoding')):
            return 'unsupported_encoding'
        # The message prefix counts only in a full Anthropic error envelope; the bad_json string is matched untrimmed.
        if value.get('type') == 'error' and isinstance(error.get('type'), str) and isinstance(message, str) \
                and message.startswith(('The request body is not valid JSON',
                                        'Failed to parse request: could not parse request body as JSON')):
            return 'invalid_json_at_origin'
    elif value.get('reason') == 'bad_json' and isinstance(error, str) and _GO_BAD_JSON.match(error):
        return 'invalid_json_at_origin'
    return None


def rejected_window_reset(response):
    """Epoch seconds a used-up plan window reopens, from the 429 that rejected it; None for any other answer.

    Every answer carries the window's reset, so only a rejected window makes it this 429's reset: a throttle
    while the window is open must not bench the route for hours.
    """
    if response.status != 429 or (response.getheader('anthropic-ratelimit-unified-status') or '').strip() != 'rejected':
        return None
    try:
        reset = float(response.getheader('anthropic-ratelimit-unified-reset') or '')
    except ValueError:
        return None
    return round(reset) if math.isfinite(reset) and reset > 0 else None


PLAN_WINDOW_HEADERS = ('anthropic-ratelimit-unified-status', 'anthropic-ratelimit-unified-representative-claim',
                       'anthropic-ratelimit-unified-reset')


def rejected_window_headers(response):
    """The plan-window headers of a 429 that rejected a used-up window, else None: what Hermes reads (its
    ``record_plan_window``) to move a pooled login on the first limit answer instead of retrying the spent one."""
    if rejected_window_reset(response) is None:
        return None
    return {name: response.getheader(name) for name in PLAN_WINDOW_HEADERS if response.getheader(name)}


class UpstreamIdle(OSError):
    """The upstream sent headers, then nothing (or only pings in the middle of an answer) for UPSTREAM_IDLE_SECONDS."""


# A plain OSError names no failure by its class: an unreachable network raises one with only an errno
# (#549). Winsock reports its own codes, so both spellings count.
_NETWORK_ERRNOS = {code: name for name in ('ENETUNREACH', 'ENETDOWN', 'EHOSTUNREACH', 'EHOSTDOWN', 'ENETRESET')
                   for code in (getattr(errno, name, None), getattr(errno, 'WSA' + name, None)) if code is not None}


def failure_label(exc):
    """The relay's failure label: the exception class, plus the errno name for a plain network OSError."""
    name = type(exc).__name__
    if type(exc) is OSError and exc.errno in _NETWORK_ERRNOS:
        return f'{name}.{_NETWORK_ERRNOS[exc.errno]}'
    return name


def keepalive(sock):
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    for name, value in KEEPALIVE:
        if hasattr(socket, name):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
            except OSError:
                pass  # Not every platform accepts every knob (older Windows, macOS spellings).


class QueriedTurnMismatch(ValueError):
    """The native request could not be reconciled with Hermes' tool results."""


class HistoryMisaligned(ValueError):
    """A kept-alive native's own history does not line up with Hermes' frames (``canonical_history``)."""


# Winsock: shutdown() does not wake a recv blocked in another thread; closesocket() cancels pending calls.
# Without it close() waits for a hung upstream (the single-threaded relay is stuck in getresponse()).
# socket.close() is not enough: http.client holds makefile() refs, so it never reaches closesocket().
_CANCEL_BY_CLOSE = os.name == 'nt'


def _plain(block):
    return {k: v for k, v in block.items() if k != 'cache_control'} if isinstance(block, dict) else block


def _breakpoints(value):
    """Every ``cache_control`` in ``value``: nested ones (tool_result content) and a top-level one included."""
    count, pending = 0, [value]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            count += 'cache_control' in node
            pending += (v for k, v in node.items() if k != 'cache_control')
        elif isinstance(node, list):
            pending += node
    return count


def _frame_first(messages, queried):
    """Send Hermes' first user turn without the context native prepends to it (#77, #195).

    On the opening request native puts its per-request context (the account-email reminder,
    and any CLAUDE.md or auto-memory contents it loaded) *before* the frame Hermes queried; on
    every later request that turn is replayed without it, and later turns' prepended context
    is already dropped by ``stable_request_context``. Kept, that text sat in the user's turn,
    where Claude read Claude Code's own notes as an injection attempt by the user (#195), and
    nothing of the first turn recurred, so call #2 re-wrote all of it, which is most of a cron
    run whose first turn carries a source pack. Dropping the prepended text blocks sends the
    first turn exactly as every later request replays it. A cache marker on a dropped block
    moves onto the frame with setdefault, never multiplying.

    Only the conversation's first turn is touched (no assistant message yet); ``drop_prepended_context``
    says which blocks go. Returns whether the turn changed."""
    if any(m.get('role') == 'assistant' for m in messages):
        return False
    first = next((m for m in messages if m.get('role') == 'user'), {})
    return drop_prepended_context(first.get('content'), queried)


def drop_prepended_context(content, frame):
    """Drop (in place) the plain text native put before Hermes' ``frame`` in one user turn's ``content``: only when
    the frame occurs exactly once and everything before it is plain text. Returns whether anything was dropped."""
    if not isinstance(content, list) or not frame or len(content) <= len(frame):
        return False
    want = [_plain(b) for b in frame]
    starts = [k for k in range(len(content) - len(frame) + 1)
              if [_plain(b) for b in content[k:k + len(frame)]] == want]
    if len(starts) != 1 or starts[0] == 0:
        return False
    k = starts[0]
    if not all(isinstance(b, dict) and b.get('type') == 'text' and set(b) <= {'type', 'text', 'cache_control'}
               for b in content[:k]):
        return False
    mark = next((b['cache_control'] for b in content[:k] if 'cache_control' in b), None)
    del content[:k]
    if mark is not None:
        content[0].setdefault('cache_control', mark)
    return True


# The only trailing system text the relay moves: native's date line, exactly as its opening request ends the
# environment message (bare on 2.1.299, wrapped in a system-reminder on 2.1.292 and 2.1.319). Any other trailing
# text stays put, since moving text that varies per request into the environment message would change the prefix
# from message 1 on every request.
_DATE_LINE = re.compile(r"(?:<system-reminder>\n)?Today's date is \d{4}-\d{2}-\d{2}\.(?:\n</system-reminder>)?")


def stable_request_context(payload, queried):
    """Keep native's per-request context in the prefix later per-call requests replay.

    Native splits today's date out of the environment into a trailing system message
    and prepends reminders to the newest user frame. Neither position recurs when
    signed thinking is replayed (#40), and new user turns lose their cache prefix (#36).
    Append that date line (no other trailing text) after two newlines to the first system
    message, keeping a string a string; drop only plain text before the whole queried frame,
    found exactly once, on later user turns, which native already omits from tool-result steps. Removed cache markers move with setdefault, never multiply.
    Warm sessions skip this transform at the relay. Assistant text/thinking, tool-result-only
    turns, opening-turn reminders and top-level system/tools are never touched.
    An already-stable or unexpectedly shaped payload forwards unchanged."""
    try:
        body = json.loads(payload)
        messages = body['messages']
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            return payload
        for message in messages:
            content = message['content']
            if message.get('role') not in ('system', 'user', 'assistant') or not isinstance(content, (str, list)):
                return payload
            if isinstance(content, list) and any(not isinstance(b, dict) or not isinstance(b.get('type'), str)
                    or (b['type'] == 'text' and not isinstance(b.get('text'), str)) for b in content):
                return payload
        if queried is not None and (not isinstance(queried, list) or any(not isinstance(b, dict) for b in queried)):
            return payload
        changed = False
        last = messages[-1] if messages else {}
        env = next((m for m in messages[:-1] if m.get('role') == 'system'), None)
        content = last.get('content')
        tail = {'type': 'text', 'text': content} if isinstance(content, str) else (
            content[0] if isinstance(content, list) and len(content) == 1 else {})
        if last.get('role') == 'system' and env is not None and tail.get('type') == 'text' \
                and _DATE_LINE.fullmatch(tail.get('text', '')):
            original, line = env['content'], '\n\n' + tail['text']
            target = {'type': 'text', 'text': original} if isinstance(original, str) else (original[-1] if original else {})
            if target.get('type') == 'text' and not target['text'].endswith(tail['text']):
                if isinstance(original, str):
                    env['content'] = original + line
                else:
                    target['text'] += line
                mark = tail.get('cache_control', last.get('cache_control'))
                messages.pop()
                previous = messages[-1]['content']
                if mark is not None and isinstance(previous, list) and previous:
                    previous[-1].setdefault('cache_control', mark)
                changed = True
        elif last.get('role') == 'system' and env is not None and isinstance(content, list) and len(content) > 1 \
                and content[0].get('type') == 'text' and _DATE_LINE.fullmatch(content[0].get('text', '')):
            # Native 2.1.311 on Fable sends the date line first in the same
            # trailing system message as a per-step reminder. Moving only
            # the date into the environment message keeps messages[1]
            # identical on user turns and tool-result steps alike; the
            # reminder stays trailing, where later requests never replay it.
            date_block = content[0]
            original = env['content']
            target = {'type': 'text', 'text': original} if isinstance(original, str) else (original[-1] if original else {})
            if target.get('type') == 'text' and not target['text'].endswith(date_block['text']):
                if isinstance(original, str):
                    env['content'] = original + '\n\n' + date_block['text']
                else:
                    target['text'] += '\n\n' + date_block['text']
                del content[0]
                mark = date_block.get('cache_control')
                previous = messages[-2]['content'] if len(messages) > 1 else None
                if mark is not None and isinstance(previous, list) and previous:
                    previous[-1].setdefault('cache_control', mark)
                changed = True
        newest = next((m for m in reversed(messages) if m.get('role') == 'user'), {})
        blocks = newest.get('content')
        if queried and any(b.get('type') != 'tool_result' for b in queried) and isinstance(blocks, list) \
                and any(m.get('role') == 'assistant' for m in messages):
            frame = [_plain(b) for b in queried]
            hits = [i for i in range(len(blocks) - len(frame) + 1) if [_plain(b) for b in blocks[i:i + len(frame)]] == frame]
            k = hits[0] if len(hits) == 1 else None
            if k and all(b.get('type') == 'text' and set(b) <= {'type', 'text', 'cache_control'} for b in blocks[:k]):
                mark = next((b['cache_control'] for b in blocks[:k] if 'cache_control' in b), None)
                del blocks[:k]
                if mark is not None:
                    blocks[0].setdefault('cache_control', mark)
                changed = True
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8') if changed else payload
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return payload


def _opens_turn(message):
    """A user message carrying anything but tool results: a new turn, or a /steer row after them."""
    content = message.get('content')
    return message.get('role') == 'user' and (isinstance(content, str) or any(
        not isinstance(b, dict) or b.get('type') != 'tool_result' for b in content or []))


def _keep_turn_mark(body, messages, last, target):
    """Keep a breakpoint where the open turn's thinking starts, so the next turn still reads it (#122).

    Once a user message carries more than tool results (the next turn, or a /steer row), the
    entries written after the open turn's first thinking block stop matching; #122's captures
    read back only the newest entry written before it, by the turn's first call or by the call
    whose answer first thought. Anthropic's lookup walks back at most LOOKBACK positions from a
    breakpoint, so after a longer loop the recurring breakpoint cannot reach that entry and the
    read falls back to tools and system: the whole conversation is written again. Out of that
    reach, the block carries a mark of its own, which reads the entry an earlier request of the
    turn wrote there (as its recurring breakpoint) and keeps it alive through the loop.

    The open turn starts at the latest user message with more than tool results before the last
    assistant message; the mark goes on the last cacheable block of the user message right
    before the turn's first assistant message with thinking. Distance is counted per block,
    without the API's merging of tool_use and tool_result runs, so an error only marks early.
    The mark takes the TTL of the next mark after it, so native's order of TTLs holds. It is
    added only while the request stays within MAX_BREAKPOINTS, counting every marker in the body
    (a host marker restoration carried into tool_result content takes a slot too); at the limit
    (2.1.287+ marks two message blocks) a native mark between it and the marked recurring
    breakpoint moves there instead, and otherwise nothing changes. Returns whether a mark was placed."""
    opening = max((i for i in range(last) if _opens_turn(messages[i])), default=None)
    if opening is None:
        return False
    thought = next((i for i in range(opening + 1, last + 1) if messages[i].get('role') == 'assistant'
                    and isinstance(messages[i].get('content'), list)
                    and any(isinstance(b, dict) and b.get('type') in UNCACHEABLE for b in messages[i]['content'])), None)
    if thought is None:
        return False
    frame = next((i for i in range(thought - 1, opening, -1) if messages[i].get('role') == 'user'), opening)
    content = messages[frame].get('content')
    if not isinstance(content, list):
        return False
    j = next((k for k in reversed(range(len(content)))
              if isinstance(content[k], dict) and content[k].get('type') not in UNCACHEABLE), None)
    if j is None or 'cache_control' in content[j] or (frame, j) >= target[:2]:
        return False
    span = sum(len(m['content']) if isinstance(m.get('content'), list) else 1 for m in messages[frame:target[0]])
    if span - j + target[1] + 1 <= LOOKBACK:
        return False  # The recurring breakpoint's own lookback still reaches it.
    marks = [(i, k, b) for i, m in enumerate(messages) if isinstance(m.get('content'), list)
             for k, b in enumerate(m['content']) if isinstance(b, dict) and 'cache_control' in b]
    later = [(i, k, b) for i, k, b in marks if (frame, j) < (i, k)]
    if not later:
        return False
    if _breakpoints(body) < MAX_BREAKPOINTS:
        content[j]['cache_control'] = copy.deepcopy(later[0][2]['cache_control'])
        return True
    spare = next((b for i, k, b in later if (i, k) < target[:2]), None)
    if spare is None or 'cache_control' not in target[2]:
        return False
    content[j]['cache_control'] = spare.pop('cache_control')
    return True


def pin_message_breakpoint(payload, queried):
    """Keep the recurring message ``cache_control`` on content the next request replays unchanged.

    Native attaches per-request context (today's date, the account-email reminder, whatever a
    later CLI adds) to the turn it answers and puts the message breakpoint on or after it. The
    next request replays that turn without it, so the cached prefix never recurs and every
    tool round re-writes the whole history (issue #14, second cause).

    What does recur is known without reading native's text: everything through the last
    assistant message, plus the leading blocks of the newest turn that equal the frame Hermes
    queried. The first block native added or changed ends that span. When that block is a
    tool_result (parallel calls, native's reminder on the last result), a breakpoint on the
    unchanged results before it measured no cache hit even though they replay byte-identical
    (#33, cause unknown), so the span ends at the preceding assistant message.
    Claude Code 2.1.287+ marks two message blocks from the second request on: the last
    tool_use of the turn and its trailing per-request ``role: system`` message (#33). That
    message never recurs, so its entry is never read and each round is written twice. Marks
    after the span are therefore folded into one on its last block; a native mark inside the
    span recurs and stays. After a tool loop longer than the cache lookback, one more mark
    keeps the open turn's start readable for the next turn (``_keep_turn_mark``, #122).
    The count grows by at most that one mark and only within Anthropic's four across tools,
    system and messages; system and tools marks are never touched, and a moved or added
    marker keeps native's own order of TTLs.
    The breakpoint never moves later, content changes only where ``_frame_first`` drops native's
    context from the opening request, and any payload that does not parse forwards as is."""
    if not queried:
        return payload
    try:
        body = json.loads(payload)
        messages = body['messages']
        reordered = _frame_first(messages, queried)
        blocks = [(i, j, b) for i, m in enumerate(messages) if isinstance(m.get('content'), list)
                  for j, b in enumerate(m['content'])]
        marked = [(i, j, b) for i, j, b in blocks if isinstance(b, dict) and 'cache_control' in b]
        if not marked and not reordered:
            return payload
        last = max((i for i, m in enumerate(messages) if m.get('role') == 'assistant'), default=-1)
        stable = [(i, j, b) for i, j, b in blocks if i <= last]
        newest = messages[last + 1] if last + 1 < len(messages) else {}
        if newest.get('role') == 'user' and isinstance(newest.get('content'), list):
            prefix = []
            for j, (sent, host) in enumerate(zip(newest['content'], queried)):
                if _plain(sent) != _plain(host):
                    break
                prefix.append((last + 1, j, sent))
            rest = newest['content'][len(prefix):]
            if not (rest and isinstance(rest[0], dict) and rest[0].get('type') == 'tool_result'):
                stable += prefix
        target = next(((i, j, b) for i, j, b in reversed(stable)
                       if isinstance(b, dict) and b.get('type') not in UNCACHEABLE), None)
        after = [b for i, j, b in marked if target is not None and (target[0], target[1]) < (i, j)]
        folded = target is not None and bool(after)
        if folded:
            moved = [b.pop('cache_control') for b in after][0]
            target[2].setdefault('cache_control', moved)
        turn = target is not None and _keep_turn_mark(body, messages, last, target)
        if not (reordered or folded or turn):
            return payload
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return payload


def drop_message_breakpoints(payload):
    """Remove native's message ``cache_control`` marks from a tool-less one-shot.

    Hermes' auxiliary calls (compression summaries, titles) send one user turn and no tools, and
    nothing replays that turn: each summary carries a different transcript and, for LCM-style
    summarizers, a per-call nonce. Native still marks the turn for its 1-hour cache, so every such
    call paid a cache write (2x input) that no later request read. Message marks go; system and
    tools marks stay, so a stable system prompt is still cached across calls. Content never
    changes, and a payload that does not parse forwards as is."""
    try:
        body = json.loads(payload)
        dropped = False
        for message in body['messages']:
            content = message.get('content')
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.pop('cache_control', None) is not None:
                        dropped = True
        if not dropped:
            return payload
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, KeyError, AttributeError):
        return payload


def stream_tool_input(payload):
    """Ask the API to stream every tool's arguments as the model writes them (``eager_input_streaming``).

    Native turns fine-grained tool streaming on only for a first-party base URL, so behind this relay its
    tools go out without the flag and the API holds a large argument (a whole file in one ``write_file``)
    until it is complete. Hermes' stall detector then sees minutes of silence and cancels a healthy call.
    A value native already set wins, and a payload with no tools or that does not parse forwards as is."""
    try:
        body = json.loads(payload)
        tools = [t for t in body.get('tools') or () if isinstance(t, dict) and 'eager_input_streaming' not in t]
        if not tools:
            return payload
        for tool in tools:
            tool['eager_input_streaming'] = True
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, AttributeError):
        return payload


def restore_queried_turn(payload, queried):
    """Restore a uniquely anchored tool-result frame without dropping protected content.

    Only trailing bare text is removable. Split/joined text runs are equivalent
    for matching, but never across media, metadata or cache directives. Restore
    the host's original representation and retain unambiguously mapped markers.
    """
    if not isinstance(queried, list) or not queried:
        return payload
    strict = any(isinstance(block, dict) and block.get('type') == 'tool_result' for block in queried)
    # An ordinary user-only frame is outside restoration scope, byte for byte.
    if not strict:
        return payload

    def unmatched():
        raise QueriedTurnMismatch('Native request does not uniquely match Hermes tool results')

    def bare_text(block):
        return (isinstance(block, dict) and set(block) == {'type', 'text'}
                and block['type'] == 'text' and isinstance(block['text'], str))

    def restore_content(sent, host):
        # Scalar/list equivalence is allowed only for text with no metadata or markers.
        if isinstance(host, str) or isinstance(sent, str):
            def text(value):
                if isinstance(value, str):
                    return value
                if isinstance(value, list) and all(bare_text(b) for b in value):
                    return ''.join(b['text'] for b in value)
                return None
            left, right = text(sent), text(host)
            if left is None or right is None or not left.startswith(right):
                return unmatched()
            return copy.deepcopy(host)
        if isinstance(sent, list) and isinstance(host, list):
            return restore_sequence(sent, host)
        if sent != host:
            return unmatched()
        return copy.deepcopy(host)

    def restore_block(sent, host):
        if not isinstance(sent, dict) or not isinstance(host, dict):
            return unmatched()
        restored = copy.deepcopy(host)
        if host.get('type') == 'tool_result':
            left_error, right_error = sent.get('is_error', False), host.get('is_error', False)
            # Missing means false; numeric 0 is not a protocol boolean.
            if type(left_error) is not bool or type(right_error) is not bool or left_error != right_error:
                return unmatched()
            ignored = {'content', 'is_error', 'cache_control'}
            if {k: v for k, v in sent.items() if k not in ignored} != {k: v for k, v in host.items() if k not in ignored}:
                return unmatched()
            if ('content' in sent) != ('content' in host):
                return unmatched()
            if 'content' in host:
                restored['content'] = restore_content(sent['content'], host['content'])
        elif _plain(sent) != _plain(host):
            return unmatched()
        if 'cache_control' in sent:
            if 'cache_control' in host and sent['cache_control'] != host['cache_control']:
                return unmatched()
            restored['cache_control'] = copy.deepcopy(sent['cache_control'])
        return restored

    def restore_sequence(sent, host):
        restored = []
        i = j = 0
        while i < len(host):
            if j >= len(sent):
                return unmatched()
            if bare_text(host[i]) and bare_text(sent[j]):
                host_end, sent_end = i + 1, j + 1
                while host_end < len(host) and bare_text(host[host_end]):
                    host_end += 1
                while sent_end < len(sent) and bare_text(sent[sent_end]):
                    sent_end += 1
                original = ''.join(b['text'] for b in host[i:host_end])
                actual = ''.join(b['text'] for b in sent[j:sent_end])
                # Extensions before a protected host block are insertions, not suffixes.
                if not (actual.startswith(original) if host_end == len(host) else actual == original):
                    return unmatched()
                restored.extend(copy.deepcopy(host[i:host_end]))
                i, j = host_end, sent_end
            else:
                restored.append(restore_block(sent[j], host[i]))
                i += 1
                j += 1
        if any(not bare_text(b) for b in sent[j:]):
            return unmatched()
        return restored

    try:
        body = json.loads(payload)
        messages = body['messages']
        last_assistant = max((i for i, m in enumerate(messages) if m.get('role') == 'assistant'), default=-1)
        newest = messages[last_assistant + 1] if last_assistant + 1 < len(messages) else {}
        native = newest.get('content') if newest.get('role') == 'user' else None
        if not isinstance(native, list):
            return unmatched()

        result_ids = [block.get('tool_use_id') for block in queried
                      if isinstance(block, dict) and block.get('type') == 'tool_result']
        if any(not isinstance(result_id, str) or not result_id for result_id in result_ids) or len(set(result_ids)) != len(result_ids):
            return unmatched()

        native_ids = [b.get('tool_use_id') for b in native if isinstance(b, dict) and b.get('type') == 'tool_result']
        # Unique ordered result IDs anchor the complete frame; no substring search or
        # reminder-pattern stripping can accidentally choose another host span.
        if result_ids != native_ids:
            return unmatched()
        restored = restore_sequence(native, queried)
        if native == restored:
            return payload
        newest['content'] = restored
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    except QueriedTurnMismatch:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return unmatched()


def _fold_replayed_date(messages):
    """A kept-alive native keeps its per-request date row in its own history and replays it mid-conversation, where
    the per-call relay folds it into the environment message (``stable_request_context``). Fold it the same way."""
    env = next((m for m in messages[:2] if m.get('role') == 'system'), None)
    rows = [i for i, m in enumerate(messages[:-1]) if m is not env and m.get('role') == 'system'
            and _DATE_LINE.fullmatch(m['content'] if isinstance(m.get('content'), str) else
                                     m['content'][0].get('text', '') if isinstance(m.get('content'), list) and len(m['content']) == 1 else '')]
    if env is None or len(rows) != 1 or not isinstance(env.get('content'), str):
        return False
    row = messages.pop(rows[0])
    line = row['content'] if isinstance(row['content'], str) else row['content'][0]['text']
    if not env['content'].endswith(line):
        env['content'] += '\n\n' + line
    return True


# How Claude Code (2.1.292 to 2.1.323) puts a user message that reached a kept native mid-turn (a /steer) into its
# requests: a system row of its own after the tool results. Per-call has the same text as a block after the results.
STEER_ROW = ('The user sent a new message while you were working:\n', '\n\nThis is how Claude Code surfaces messages '
             'the user sends mid-turn — within the running turn, often alongside the next tool result, rather than '
             'as a separate conversation turn. Address the message above as you continue this turn.')


def steer_tail(content):
    """The one text block after a frame's tool results (Hermes' /steer), else None."""
    tail = content[-1:] if len(content) > 1 and all(b.get('type') == 'tool_result' for b in content[:-1]) else []
    return tail[0] if tail and set(tail[0]) == {'type', 'text'} and tail[0]['type'] == 'text' else None


def _steer_row(message):
    """The text of a system row of native's steer shape (one text block, or a string in its own history), else None."""
    content = message.get('content') if message.get('role') == 'system' else None
    block = content[0] if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) else {}
    text = content if isinstance(content, str) else block.get('text') if set(block) <= {'type', 'text', 'cache_control'} else None
    return text if isinstance(text, str) and text.startswith(STEER_ROW[0]) else None


def _fold_steer(messages, i, steer):
    """Remove native's steer row after row ``i`` when it wraps exactly ``steer``; returns its cache mark (or True)."""
    row = messages[i + 1] if i + 1 < len(messages) else {}
    if _steer_row(row) != steer['text'].join(STEER_ROW):
        return None
    del messages[i + 1]
    return (row['content'][0].get('cache_control') if isinstance(row['content'], list) else None) or True


def canonical_history(payload, frames):
    """Send every replayed user frame of a kept-alive native exactly as a fresh native replays Hermes' frame.

    Native holds tool results as it built them from MCP replies (text-block lists), and a fresh native replays
    Hermes' frames verbatim, so the two would differ from the second request on. Mapping is positional over
    non-system messages; native's cache mark stays. A steer native holds as its own row goes back into the frame.
    Raises ``HistoryMisaligned`` when the rows do not line up (one more or fewer than Hermes holds, a role out of
    place, a steer not where Hermes put it, a body this cannot read): the caller decides whether such a request
    still forwards."""
    try:
        body = json.loads(payload)
        messages = body['messages']
        changed = _fold_replayed_date(messages)
        convo = [(i, m) for i, m in enumerate(messages) if m.get('role') != 'system']
        if len(convo) != len(frames):
            raise HistoryMisaligned(f'{len(convo)} native rows against {len(frames)} Hermes frames')
        for k, ((i, sent), frame) in reversed(list(enumerate(zip(convo, frames)))):  # a fold shifts later rows only
            if sent.get('role') != frame['type']:
                raise HistoryMisaligned(f'row {k}: native {sent.get("role")!r} against Hermes {frame["type"]!r}')
            steer = frame['type'] == 'user' and steer_tail(frame['message']['content'])
            folded = steer and _fold_steer(messages, i, steer)
            changed = changed or bool(folded)
            if steer and k == len(frames) - 1:
                if folded:
                    sent['content'].append(dict(steer, **({} if folded is True else {'cache_control': folded})))
                elif _plain(sent['content'][-1]) != steer:
                    raise HistoryMisaligned(f'row {k}: the steer is not where Hermes put it')
                # The results before the steer go up as Hermes' bytes too, native's mark on the last block.
                want = copy.deepcopy(frame['message']['content'])
                marks = [b['cache_control'] for b in sent['content'] if isinstance(b, dict) and 'cache_control' in b]
                if marks and not any(isinstance(b, dict) and 'cache_control' in b for b in want):
                    want[-1]['cache_control'] = marks[-1]
                if _bytes(sent['content']) != _bytes(want):
                    messages[i] = {'role': 'user', 'content': want}
                    changed = True
                continue
            opens_turn = any(b.get('type') != 'tool_result' for b in frame['message']['content'])
            if frame['type'] != 'user':
                # Native's record of a reply goes upstream as it is: it must be, mark aside, the reply a fresh
                # replay sends from Hermes' frame, byte for byte, or the request is not per-call's.
                if _bytes(_unmarked(sent.get('content'))) != _bytes(_as_replayed(frame['message']['content'])):
                    raise HistoryMisaligned(f"row {k}: native's record of the reply is not Hermes' frame")
                continue
            # A new user turn keeps the per-call transforms that follow.
            if k == len(frames) - 1 and opens_turn:
                continue
            if k == 0:
                # A kept native replays its opening turn with the context per-call's _frame_first dropped from it.
                changed = drop_prepended_context(sent.get('content'), frame['message']['content']) or changed
                continue
            if opens_turn and not steer:
                # An earlier user turn of text: native holds it as it read it, as a replay builds it. Rewriting it to
                # Hermes' frame put back what native drops (an empty block), so no later request extended the first.
                continue
            want = copy.deepcopy(frame['message']['content'])
            got = sent.get('content')
            mark = next((b['cache_control'] for b in got if isinstance(b, dict) and 'cache_control' in b), None) if isinstance(got, list) else None
            if mark is None and isinstance(folded, dict):
                mark = folded  # native's mark sat on the steer row folded in above
            if mark is not None:
                want[-1].setdefault('cache_control', mark)
            if _bytes(got) != _bytes(want):  # key order too: the claim is bytes
                messages[i] = {'role': 'user', 'content': want}
                changed = True
        if any(_steer_row(m) for m in messages):
            raise HistoryMisaligned('a steer row where Hermes holds none')
        return json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8') if changed else payload
    except HistoryMisaligned:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as error:
        raise HistoryMisaligned(f'{type(error).__name__}: {error}') from error


_DIRECT = {'type': 'direct'}


def _as_replayed(content):
    """Hermes' frame of a reply as a fresh native replays it: no cache mark, and no ``"caller": {"type": "direct"}``
    on a tool call (the Messages API adds it to every one; Claude Code drops it from its record and from a replay).
    Only Hermes' side is changed, and only that exact value: a native record that kept it, or any other caller, no
    longer matches, and its request is refused."""
    return [{k: v for k, v in block.items() if not (k == 'caller' and v == _DIRECT)}
            if isinstance(block, dict) and block.get('type') == 'tool_use' else block
            for block in _unmarked(content)] if isinstance(content, list) else _unmarked(content)


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _unmarked(value):
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != 'cache_control'}
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    return value


def extends_previous(gate, payload):
    """Whether a kept-alive native's request extends the one it sent before (cache marks aside), so the session wire
    can never break the cache prefix per-call keeps. Records the request when it does."""
    try:
        body = _unmarked(json.loads(payload))
    except ValueError:
        return False
    previous = gate.last_forwarded
    if previous is not None:
        stable = list(previous['messages'])
        while stable and stable[-1].get('role') == 'system':
            stable.pop()  # Native's per-request trailing row, which no later request replays.
        if any(body.get(k) != previous.get(k) for k in set(body) | set(previous) if k != 'messages') \
                or body.get('messages', [])[:len(stable)] != stable:
            return False
    gate.last_forwarded = body
    return True


def _strict_json(raw):
    """Whether ``raw`` is JSON as Claude Code's JSON.parse reads it: no raw control character in a string, no NaN."""
    try:
        json.loads(raw, parse_constant=lambda name: float(name + ' is not JSON'))
    except ValueError:
        return False
    return True


class Capture:
    def __init__(self):
        self.message = None
        self.complete = False
        self.pending = ''
        self.decoder = codecs.getincrementaldecoder('utf-8')()
        self.arguments = {}
        self.unparsed = []
        self.unstreamed = False  # the answer came as one JSON body, so native sends no message_stop for it
        # (id, native name, raw arguments) of each call whose streamed arguments did not parse.
        self.unparsed_calls = []
        # Ids of complete calls whose arguments parse only leniently (a raw control character in a string, #538):
        # Claude Code parses strictly and answers such a call itself instead of asking Hermes' MCP server.
        self.native_answers = []
        # The error Anthropic sent inside a 200 stream: its headers were out before the fault (overload, limit).
        self.error = {}
        self.events = 0  # all but pings
        self.part = None  # the type of the content block that is open now

    def must_flow(self):
        """Whether the answer is where events follow each other closely: inside a text or a tool call.

        Not before, between or after the parts: Claude may be thinking there before its thinking block opens."""
        return self.part in ('text', 'tool_use')

    def feed(self, chunk):
        self.pending += self.decoder.decode(chunk)
        while match := re.search(r'\r?\n\r?\n', self.pending):
            frame, self.pending = self.pending[:match.start()], self.pending[match.end():]
            data = '\n'.join(line[5:].lstrip(' ') for line in frame.split('\n') if line.startswith('data:'))
            if data:
                self.event(json.loads(data))

    def event(self, event):
        self.events += event['type'] != 'ping'
        handler = {
            'message_start': self._start,
            'content_block_start': self._block_start,
            'content_block_delta': self._block_delta,
            'content_block_stop': self._block_stop,
            'message_delta': self._delta,
            'message_stop': self._stop,
            'error': self._error,
        }.get(event['type'])
        if handler:
            handler(event)

    def _start(self, event):
        self.message = copy.deepcopy(event['message'])

    def _block_start(self, event):
        self.message['content'].append(copy.deepcopy(event['content_block']))
        self.part = event['content_block'].get('type')

    def _block_delta(self, event):
        delta = event['delta']
        block = self.message['content'][event['index']]
        field = {'text_delta':'text', 'thinking_delta':'thinking', 'signature_delta':'signature'}.get(delta['type'])
        if field:
            block[field] = block.get(field, '') + delta[field]
        elif delta['type'] == 'input_json_delta':
            index = event['index']
            self.arguments[index] = self.arguments.get(index, '') + delta['partial_json']
        elif delta['type'] == 'citations_delta':
            block.setdefault('citations', []).append(copy.deepcopy(delta['citation']))

    def _block_stop(self, event):
        index = event['index']
        self.part = None
        if index in self.arguments:
            # A no-argument tool call streams one input_json_delta with an empty partial_json.
            raw = self.arguments.pop(index)
            try:
                # strict=False: a model can write a raw control character (a literal tab or newline) inside an
                # argument string, which is still a complete call; native and Hermes accept it (#538).
                self.message['content'][index]['input'] = json.loads(raw, strict=False) if raw.strip() else {}
                if raw.strip() and not _strict_json(raw):
                    self.native_answers.append(self.message['content'][index].get('id'))
            except ValueError:
                # Streamed tool input is not validated (``eager_input_streaming``): a reply cut at max_tokens ends
                # mid-argument, and the API can stream invalid JSON. Dropped from native's turn at message_stop; the
                # client hands it to Hermes with finish ``length``, so it is never run.
                block = self.message['content'][index]
                self.unparsed.append(index)
                self.unparsed_calls.append((block.get('id'), block.get('name'), raw))

    def _delta(self, event):
        self.message.update(event.get('delta', {}))
        self.message['usage'].update(event.get('usage', {}))

    def _error(self, event):
        if isinstance(event.get('error'), dict):
            self.error = event['error']

    def whole(self, body):
        """An unstreamed answer: how native asks again when a stream broke before its first byte."""
        try:
            message = json.loads(body)
        except ValueError:
            return
        if isinstance(message, dict) and message.get('stop_reason') and isinstance(message.get('content'), list):
            self.message, self.complete, self.unstreamed = message, True, True

    def _stop(self, event):
        for index in sorted(self.unparsed, reverse=True):
            del self.message['content'][index]
        self.complete = bool(self.message and self.message.get('stop_reason') and not self.arguments)


def upstream_proxy(upstream):
    """``(host, port, tunnel_headers)`` of the HTTP CONNECT proxy for ``upstream``, or ``None``.

    The relay opens the upstream connection itself, so native's own proxy handling never runs;
    honor the same variables with the standard library's rules: ``https_proxy``/``HTTPS_PROXY``
    then ``http_proxy``/``HTTP_PROXY`` (lowercase wins, as for native), ``NO_PROXY`` exceptions.
    A proxy is only a CONNECT tunnel: TLS and certificate checks still end at the upstream host.
    """
    if upstream.scheme != 'https':
        return None
    proxies = urllib.request.getproxies_environment()
    if 'no' in proxies:
        proxies['no'] = proxies['no'].replace(' ', ',')  # native also accepts space-separated entries
    if urllib.request.proxy_bypass_environment(f'{upstream.hostname}:{upstream.port or 443}', proxies):
        return None
    raw = proxies.get('https') or proxies.get('http')
    if not raw:
        return None
    proxy = urlsplit(raw if '://' in raw else 'http://' + raw)
    try:
        port = proxy.port or 80
    except ValueError:
        port = None
    # Before proxy support the relay always connected directly; an unusable proxy keeps that rather
    # than breaking a setup that worked. The message never quotes the URL: it may carry credentials.
    if proxy.scheme != 'http' or not proxy.hostname or port is None:
        logging.getLogger(__name__).warning(
            'ignoring HTTPS_PROXY for the relay: only an http://host[:port] CONNECT proxy is supported '
            '(SOCKS and TLS-to-proxy are not); connecting directly')
        return None
    headers = None
    if proxy.username is not None:
        credentials = unquote(proxy.username) + ':' + unquote(proxy.password or '')
        headers = {'Proxy-Authorization': 'Basic ' + base64.b64encode(credentials.encode()).decode()}
    return proxy.hostname, port, headers


class _Server(HTTPServer):
    """HTTPServer that stays quiet about a client that hung up before reading our answer.

    Native (Bun's own HTTP client) sends a throwaway warm-up probe (observed as a GET/HEAD to
    an `/api/hello`-style path) ahead of the real `/v1/messages` POST on every turn. Handler only
    implements do_POST, so http.server's default dispatch answers the probe with a 501
    ("Unsupported method") via send_error(); native never reads that body and disconnects
    immediately, so the write raises BrokenPipeError/ConnectionResetError while send_error() is
    still writing it. The 501 itself is expected and harmless to the real request (see the
    archived hermes-plugin-claude-subscription-directsdk#17); the only bug worth fixing is
    socketserver's default handle_error() dumping a scary-looking traceback to stderr for this
    exact, harmless, every-turn race. Anything else still gets the real traceback.
    """
    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

    def server_bind(self):
        # HTTPServer.server_bind also asks DNS for the bound address's name (socket.getfqdn) only to fill
        # server_name, which nothing here reads. Every call starts a relay, and on a host whose resolver stalls on
        # 127.0.0.1 the first call of each process waited out that lookup (35 s on one macOS host).
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[0], self.server_address[1]


class Admission:
    def __init__(self, upstream, timeout, queried=None, *, proxy=None, context=None):
        """``proxy`` (``(host, port, tunnel_headers)``) replaces the proxy-variable lookup and ``context`` the
        default TLS context; both come from the plugin's upstream settings (``directsdk_setup.resolve_upstream``)."""
        self.upstream = urlsplit(upstream)
        self.queried = queried
        host = self.upstream.hostname
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host == 'localhost'
        if (self.upstream.scheme != 'https' and not (self.upstream.scheme == 'http' and local)) or not host or self.upstream.username or self.upstream.password or self.upstream.query or self.upstream.fragment:
            raise ValueError('Native upstream must be HTTPS or a loopback HTTP fixture')
        self.timeout = timeout
        self.proxy = proxy if proxy is not None else upstream_proxy(self.upstream)
        self.context = context
        self.lock = threading.Lock()
        self.sockets = set()
        self.cancelled = False
        self.used = False
        self.denied = 0
        # Ask the API to stream tool arguments; off for a conversation whose streamed arguments came back invalid.
        self.eager = True
        self.auth_retry_used = False
        self.transport_retry_used = False
        self.forwarded = False
        self.request_id = None
        self.status = None
        self.reset_at = None
        self.plan_window = None
        self.failure = None
        self.failure_source = None
        self.unrestored = None
        self.capture = Capture()
        self.error_body = b''
        # A kept-alive native's step: Hermes' frames for canonical_history, and the request extends_previous checks.
        self.frames = self.last_forwarded = None
        self.diverged = False
        # A probe relay keeps per-call's request for a step (``probed``) and sends nothing; a kept native's relay
        # forwards its request only when it equals ``expected``, when that is set.
        self.probe, self.probed, self.expected = False, None, None
        # A kept native's relay: set once its native's init named the Claude Code version the gate allowed
        # (``init_ok``), or named another or none (``unversioned``); None for a one-shot.
        self.init_ok, self.unversioned = None, False
        self.prefix = '/admit/' + secrets.token_urlsafe(32)
        self.server = _Server(('127.0.0.1', 0), Handler)
        self.server.admission = self
        # _serve() calls handle_request() once the listener is readable; it selects again before accepting, and must
        # not wait there: a connection gone in between would hold the loop, and close() with it.
        self.server.timeout = 0
        self.url = f'http://127.0.0.1:{self.server.server_port}' + self.prefix
        # close() wakes the loop through this pair at once; serve_forever() noticed a shutdown only at its next poll,
        # up to 50 ms after close() asked, on every step.
        selector = None
        try:
            self._wake, self._waker = socket.socketpair()
            # Made here, not in the thread: an epoll that cannot be had (out of descriptors) fails the relay's start.
            selector = selectors.DefaultSelector()
            selector.register(self.server, selectors.EVENT_READ)
            selector.register(self._wake, selectors.EVENT_READ)
            self.thread = threading.Thread(target=self._serve, args=(selector,), daemon=True)
            self.thread.start()
        except BaseException:
            # Out of descriptors or threads: the listener must not outlive the relay that could not start.
            self.server.server_close()
            for each in (selector, getattr(self, '_wake', None), getattr(self, '_waker', None)):
                if each is not None:
                    each.close()
            raise

    def _serve(self, selector):
        with selector:
            while True:
                ready = [key.fileobj for key, _ in selector.select()]
                if self._wake in ready:
                    return
                self.server.handle_request()

    def rearm(self, timeout, queried, frames, expected=None):
        """Admit one more request: the next step of the kept-alive native this relay serves (only as ``expected``,
        when given)."""
        with self.lock:
            self.timeout, self.queried, self.frames, self.expected = timeout, queried, frames, expected
            self.cancelled, self.used, self.denied, self.auth_retry_used = False, False, 0, False
            # The one retry of a transport failure before delivery is this step's, as a per-call relay's is: an
            # earlier step that delivered its answer does not use it up.
            self.transport_retry_used = self.forwarded = False
            self.request_id = self.status = self.failure = self.failure_source = self.unrestored = None
            self.reset_at = self.plan_window = None
            self.capture, self.error_body, self.diverged = Capture(), b'', False

    def error_text(self):
        """The upstream's own message for a non-200 answer, '' when none was captured."""
        if self.capture.error:
            return str(self.capture.error.get('message') or self.capture.error.get('type') or '')
        text = self.error_body.decode('utf-8', errors='replace')
        try:
            message = json.loads(text)['error']['message']
        except (ValueError, KeyError, TypeError):
            return text
        return message if isinstance(message, str) else text

    def abort(self):
        with self.lock:
            self.cancelled = True
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # Peer may have closed between the read and cancellation.
                if _CANCEL_BY_CLOSE:
                    try:
                        # detach() marks the object closed (no later double close) and hands back the OS handle.
                        fd = sock.detach()
                        if fd is not None and fd >= 0:
                            socket.close(fd)
                    except OSError:
                        pass
        if self.init_ok is not None:
            # Only now, with the cancel marked: a request waiting for its native's init wakes to find it, and is
            # refused, at once. Woken before, it could find no cancel yet and go upstream with no init read.
            self.init_ok.set()

    def close(self):
        self.abort()
        try:
            self._waker.send(b'\0')
        except OSError:
            pass  # Already closed: a second close().
        self.thread.join()
        self.server.server_close()
        self._wake.close()
        self._waker.close()


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        gate = self.server.admission
        with gate.lock:
            gate.sockets.add(self.request)
            cancelled = gate.cancelled
        try:
            self.request.settimeout(gate.timeout)
            if cancelled:
                self.request.shutdown(socket.SHUT_RDWR)
            super().setup()
        except BaseException:
            with gate.lock:
                gate.sockets.discard(self.request)
            raise

    def finish(self):
        try:
            super().finish()
        finally:
            with self.server.admission.lock:
                self.server.admission.sockets.discard(self.request)

    def log_message(self, *args):
        pass  # Native authorization and the per-call route must never enter logs.

    def _connect_upstream(self):
        gate, target = self.server.admission, self.server.admission.upstream
        timeout = min(gate.timeout, CONNECT_SECONDS)
        if target.scheme == 'https':
            if gate.proxy:
                proxy_host, proxy_port, tunnel_headers = gate.proxy
                conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout, context=gate.context or ssl.create_default_context())
                conn.set_tunnel(target.hostname, target.port or 443, headers=tunnel_headers)
            else:
                conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout, context=gate.context or ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
        try:
            conn.connect()
            sock = conn.sock
            sock.settimeout(gate.timeout)
            keepalive(sock)
            with gate.lock:
                if gate.cancelled:
                    conn.close()
                    return None, None
                gate.sockets.add(sock)
            return conn, sock
        except BaseException:
            conn.close()
            raise

    def _allows_auth_retry(self):
        """One extra upstream round for native to refresh a revoked OAuth login and re-issue (#162).

        Claude Code refreshes the shared login and re-issues the whole request when Anthropic
        rejects its token with 401; the one-per-call gate denied that retry and the refreshed
        token never reached upstream, so every later request failed the same way. Only a first
        attempt that was itself an auth error buys the retry: a retried 401, any other status
        (rate limit, 5xx, stall) and any other body shape stay denied as before.
        """
        gate = self.server.admission
        if gate.auth_retry_used or gate.transport_retry_used or gate.status != 401:
            return False
        try:
            answer = json.loads(gate.error_body.decode('utf-8', errors='replace').strip())
        except ValueError:
            return False
        error = answer.get('error') if isinstance(answer, dict) else None
        if not isinstance(error, dict) or error.get('type') != 'authentication_error':
            return False
        gate.auth_retry_used = True
        gate.error_body = b''  # The retry's own answer is the one Hermes reports, or none if it never gets one.
        gate.status = gate.request_id = None
        gate.failure_source = None
        return True

    def _allows_transport_retry(self):
        """One extra upstream round for native to retry a transport failure before delivery.

        Upstream-side only, and only before the first body byte reached the client.
        """
        gate = self.server.admission
        if (gate.transport_retry_used or gate.auth_retry_used or gate.cancelled or gate.forwarded
                or gate.failure_source not in ('upstream_connect', 'upstream_send', 'upstream_read')):
            return False
        gate.transport_retry_used = True
        gate.failure = None
        gate.failure_source = None
        gate.status = None
        gate.request_id = None
        gate.reset_at = gate.plan_window = None
        gate.error_body = b''
        gate.capture = Capture()
        return True

    def _refuse(self, body):
        self.send_response(400)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        global _gzip_latched
        gate = self.server.admission
        path = urlsplit(self.path)
        if path.path != gate.prefix + '/v1/messages' or self.headers.get('Origin'):
            self.send_error(404)
            return
        with gate.lock:
            if gate.cancelled or (gate.used and not self._allows_auth_retry() and not self._allows_transport_retry()):
                gate.denied += 1
                self._refuse(b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_MODEL_ADMISSION_CONSUMED"}}')
                return
            gate.used = True
        conn = None
        upstream_socket = None
        stage = 'request'
        try:
            self.connection.settimeout(gate.timeout)
            payload = self.rfile.read(int(self.headers['Content-Length']))
            if getattr(gate, 'one_shot', False):
                payload = drop_message_breakpoints(payload)
            # A fresh native's first request is the replay itself, built as per-call builds it: it is not rewritten.
            resumed = gate.frames is not None and gate.last_forwarded is not None
            if resumed:
                try:
                    payload = canonical_history(payload, gate.frames)
                except HistoryMisaligned as misaligned:
                    # Native's own history no longer lines up with Hermes' frames, so its replayed rows cannot be
                    # rewritten to the bytes a fresh replay sends. Refuse before upstream, as a request that does
                    # not extend the previous one is refused; the client replays the step into a new process.
                    gate.diverged = True
                    logging.getLogger(__name__).info('kept session history misaligned, replaying: %s', misaligned)
                    self._refuse(b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_SESSION_DIVERGED"}}')
                    return
            try:
                payload = restore_queried_turn(payload, gate.queried)
            except QueriedTurnMismatch as exc:
                if resumed:
                    # A kept native's newest frame that cannot be shown to be Hermes' is not per-call's: refuse
                    # before upstream; the client replays the step into a new process.
                    gate.diverged = True
                    logging.getLogger(__name__).info('kept session request not restorable, replaying: %s', exc)
                    self._refuse(b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_SESSION_DIVERGED"}}')
                    return
                # Restoration is hygiene, not a gate: a frame it cannot prove lossless forwards
                # exactly as native built it (the pre-restoration behaviour), so a CLI that
                # reshapes its tool results degrades to an uncached tail, never a failed turn.
                gate.unrestored = str(exc)
            payload = stable_request_context(payload, gate.queried)
            payload = pin_message_breakpoint(payload, gate.queried)
            if gate.eager:
                payload = stream_tool_input(payload)
            if gate.init_ok is not None and (not gate.init_ok.wait(min(gate.timeout, INIT_WAIT_SECONDS)) or gate.unversioned
                                             or gate.cancelled):
                # Kept mode runs only on a version this very process reported: nothing goes upstream before it has.
                gate.diverged = gate.unversioned = True
                self._refuse(b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_SESSION_DIVERGED"}}')
                return
            if gate.probe:
                gate.probed = payload
                self._refuse(b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_PER_CALL_PROBE"}}')
                return
            if gate.frames is not None and (gate.expected not in (None, payload) or not extends_previous(gate, payload)):
                # Never worse than per-call: refuse before upstream, as a denial does; the client serves the step anew.
                gate.diverged = True
                self._refuse(b'{"type":"error","error":{"type":"invalid_request_error","message":"HERMES_SESSION_DIVERGED"}}')
                return
            target = gate.upstream
            stage = 'upstream_connect'
            conn, upstream_socket = self._connect_upstream()
            if conn is None:
                return
            # Request identity and payload remain native; only HTTP transfer encoding changes.
            headers = {k:v for k,v in self.headers.items() if k.lower() not in ('host','connection','content-length','transfer-encoding','proxy-authorization','proxy-connection','accept-encoding')}
            headers['Accept-Encoding'] = 'identity'
            route = target.path.rstrip('/') + '/v1/messages' + ('?' + path.query if path.query else '')
            compressed = _gzip_eligible(gate, payload, self.headers)
            wire = payload
            if compressed:
                pad = b'\n' + bytes(secrets.choice(b' \t') for _ in range(secrets.randbelow(257)))
                wire = gzip.compress(payload + pad, compresslevel=3, mtime=0)
            stage = 'upstream_send'
            conn.request('POST', route, wire, {**headers, 'Content-Encoding': 'gzip'} if compressed else headers)
            stage = 'upstream_read'
            response = conn.getresponse()
            prefix = b''
            if compressed and response.status in (400, 403, 415):
                # Recorded before the body read, so a failed read still reports this answer as an identity send would.
                gate.request_id = response.getheader('request-id') or response.getheader('x-request-id')
                gate.status = response.status
                prefix = response.read(65536)
                reason = _rejection_kind(response, prefix)
                if reason:
                    gate.request_id = gate.status = None  # The resend reports its own answer, or none.
                    if _gzip_latched is None:
                        _gzip_latched = reason
                        logging.getLogger(__name__).warning('request gzip disabled: %s status=%s', reason, response.status)
                    with gate.lock:
                        gate.sockets.discard(upstream_socket)
                    response.close()
                    conn.close()
                    with gate.lock:
                        if gate.cancelled:
                            return
                    conn, upstream_socket = self._connect_upstream()
                    if conn is None:
                        return
                    stage = 'upstream_send'
                    conn.request('POST', route, payload, headers)
                    stage = 'upstream_read'
                    response = conn.getresponse()
                    prefix = b''
            del headers, payload, wire
            gate.request_id = response.getheader('request-id') or response.getheader('x-request-id')
            gate.status = response.status
            gate.reset_at = rejected_window_reset(response)
            gate.plan_window = rejected_window_headers(response)
            stage = 'client_write'
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in ('connection','transfer-encoding','server','date'):
                    self.send_header(key, value)
            self.send_header('Connection', 'close')
            self.end_headers()
            idle = min(gate.timeout, UPSTREAM_IDLE_SECONDS)
            if not response.isclosed():
                upstream_socket.settimeout(idle)
            if response.status == 200 and (response.getheader('Content-Type') or '').startswith('application/json'):
                stage = 'upstream_read'
                prefix = response.read()
                gate.capture.whole(prefix)
            # Only where tool arguments are known to stream: a gateway (``upstream_url``) may ignore that wish, and
            # without it a large call arrives in one piece after nothing but pings.
            streams = gate.eager and target.hostname in STREAMING_HOSTS
            events, moved = 0, time.monotonic()
            while True:
                stage = 'upstream_read'
                if gate.capture.events != events:
                    events, moved = gate.capture.events, time.monotonic()
                left = moved + idle - time.monotonic() if streams and gate.capture.must_flow() else idle
                if left <= 0:
                    raise UpstreamIdle(f'only pings in the middle of an answer for {idle:g} s')
                if not response.isclosed():
                    upstream_socket.settimeout(left)
                try:
                    chunk = prefix or response.read1(65536)
                    prefix = b''
                except TimeoutError as exc:  # socket.timeout is TimeoutError since 3.10.
                    raise UpstreamIdle(f'nothing new from upstream for {idle:g} s') from exc
                if not chunk:
                    break
                stage = 'response'
                if response.status == 200:
                    gate.capture.feed(chunk)
                elif len(gate.error_body) < 65536:
                    gate.error_body += chunk  # The rejection reason ("prompt is too long", "adaptive thinking is not supported"), bounded.
                stage = 'client_write'
                gate.forwarded = True
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as exc:
            gate.failure = failure_label(exc)
            gate.failure_source = stage
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            gate.failure = failure_label(exc)
            gate.failure_source = 'request'
        finally:
            with gate.lock:
                gate.sockets.discard(upstream_socket)
            if conn:
                conn.close()
            self.close_connection = True
