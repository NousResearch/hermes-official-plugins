"""One upstream admission and first-response authority over native recovery."""
import json
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'evals'))
import directsdk
from directsdk_admission import upstream_closed
from test_admission_turn_start import plain

NATIVE = r'''
import json, os, sys, urllib.request, urllib.error
for line in sys.stdin:
    frame=json.loads(line)
    if frame.get('shouldQuery') is False:
        print(json.dumps({'type':'result','num_turns':0}),flush=True)
        continue
    break
url=os.environ['ANTHROPIC_BASE_URL']+'/v1/messages'
for _ in range(2):
    try:
        urllib.request.urlopen(urllib.request.Request(url,data=b'{}',headers={'Content-Type':'application/json'}),timeout=5).read()
    except urllib.error.HTTPError:
        break
print(json.dumps({'type':'assistant','message':{'id':'first','role':'assistant','content':[{'type':'text','text':'FIRST'}]}}))
print(json.dumps({'type':'stream_event','event':{'type':'message_stop'}}))
print(json.dumps({'type':'result','subtype':'success','usage':{'input_tokens':0,'output_tokens':0}}))
'''


@pytest.mark.parametrize('stop', ['end_turn', 'max_tokens', 'model_context_window_exceeded'])
def test_first_response_owns_usage_and_stops_recovery(tmp_path, stop):
    calls = []
    usage = {'input_tokens':0, 'output_tokens':0, 'cache_read_input_tokens':0, 'cache_creation_input_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            events = [
                {'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[], 'usage':usage}},
                {'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}},
                {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'FIRST'}},
                {'type':'content_block_stop','index':0},
                {'type':'message_delta','delta':{'stop_reason':stop},'usage':usage},
                {'type':'message_stop'},
            ]
            self.wfile.write(''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        result=client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}])
        assert len(calls)==1
        assert result.choices[0].message.content=='FIRST'
        assert result.choices[0].finish_reason==('stop' if stop=='end_turn' else 'length')
        assert result.usage.prompt_tokens==0
        assert result.choices[0].message.reasoning_details[0]['messages'][0]['stop_reason']==stop
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


# Native retries a 401: Claude Code refreshes the shared login and re-issues the whole request (#162).
# AUTH_ATTEMPTS bounds the loop; a 400 admission denial is a plain HTTPError that ends it.
NATIVE_AUTH_RETRY = r'''
import json, os, sys, urllib.request, urllib.error
for line in sys.stdin:
    frame=json.loads(line)
    if frame.get('shouldQuery') is False:
        print(json.dumps({'type':'result','num_turns':0}),flush=True)
        continue
    break
url=os.environ['ANTHROPIC_BASE_URL']+'/v1/messages'
for _ in range(int(os.environ['AUTH_ATTEMPTS'])):
    code = None
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=b'{}', headers={'Content-Type':'application/json'}), timeout=5).read()
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    if code != 401:
        break
print(json.dumps({'type':'assistant','message':{'id':'first','role':'assistant','content':[{'type':'text','text':'FIRST'}]}}))
print(json.dumps({'type':'stream_event','event':{'type':'message_stop'}}))
print(json.dumps({'type':'result','subtype':'success','usage':{'input_tokens':0,'output_tokens':0}}))
'''


def _auth_answer(status, err_type='authentication_error', message='OAuth access token has been revoked.'):
    return (status, json.dumps({'type':'error','error':{'type':err_type,'message':message}}).encode())


def _sse_answer():
    events = [
        {'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[], 'usage':{'input_tokens':0,'output_tokens':0}}},
        {'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}},
        {'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'FIRST'}},
        {'type':'content_block_stop','index':0},
        {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':{'input_tokens':0,'output_tokens':0}},
        {'type':'message_stop'},
    ]
    return (200, ''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())


def _auth_client(tmp_path, peer, attempts):
    env = {'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}',
           'AUTH_ATTEMPTS': str(attempts)}
    native=tmp_path/'native_auth.py'; native.write_text(NATIVE_AUTH_RETRY)
    return directsdk.Client(command=[sys.executable,str(native)],env=env)


class ScriptedPeer(ThreadingHTTPServer):
    """Answers the relay forwards in upstream-turn order; a request the gate denies never arrives."""

    def __init__(self, answers):
        self.answers = list(answers)
        super().__init__(('127.0.0.1',0), PeerHandler)


class PeerHandler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        if not self.server.answers:
            self.send_response(500); self.end_headers(); return
        status, body = self.server.answers.pop(0)
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_a_revoked_oauth_login_gets_one_refresh_retry_upstream(tmp_path):
    """#162: after an upstream 401 authentication error, native's refresh re-issue reaches upstream
    and the refreshed login serves the turn, instead of the refreshed token never being used."""
    answers = [_auth_answer(401), _sse_answer()]
    peer = ScriptedPeer(answers)
    thread = threading.Thread(target=peer.serve_forever, daemon=True); thread.start()
    try:
        client = _auth_client(tmp_path, peer, attempts=2)
        try:
            result = client.create(model='sonnet', messages=[{'role':'user','content':'fixture'}])
            assert result.choices[0].message.content == 'FIRST'
            assert result.choices[0].finish_reason == 'stop'
            assert result.usage.native_admission.upstream_requests == 1
            assert result.usage.native_admission.blocked_requests == 0
        finally:
            client.close()
        assert not peer.answers  # both upstream attempts reached the peer
    finally:
        peer.shutdown(); thread.join(timeout=3); peer.server_close()


def test_a_second_401_keeps_the_gate_closed(tmp_path):
    """A login Anthropic still rejects cannot be refreshed away: one retry is allowed, then the
    gate denies again and Hermes gets the real 401 with the revocation text, exit code and all."""
    peer = ScriptedPeer([_auth_answer(401), _auth_answer(401)])
    thread = threading.Thread(target=peer.serve_forever, daemon=True); thread.start()
    try:
        client = _auth_client(tmp_path, peer, attempts=3)
        try:
            with pytest.raises(directsdk.ClaudeAPIError) as exc_info:
                client.create(model='sonnet', messages=[{'role':'user','content':'fixture'}])
            assert exc_info.value.status_code == 401
            assert 'OAuth access token has been revoked.' in str(exc_info.value)
            assert 'native retries denied: 1' in str(exc_info.value)  # only the third attempt was denied
            # The retry's error alone, parsed to its message, not both bodies' raw JSON.
            assert str(exc_info.value).count('OAuth access token has been revoked.') == 1
            assert '"authentication_error"' not in str(exc_info.value)
        finally:
            client.close()
        assert not peer.answers
    finally:
        peer.shutdown(); thread.join(timeout=3); peer.server_close()


def test_a_401_that_is_not_an_auth_error_stays_denied(tmp_path):
    """Only an authentication_error body buys the retry: any other shape (rate limit, invalid
    request) keeps the old denial, so a retried failure of that kind still ends the call."""
    peer = ScriptedPeer([_auth_answer(401, err_type='invalid_request_error', message='custom'),
                        _sse_answer()])
    thread = threading.Thread(target=peer.serve_forever, daemon=True); thread.start()
    try:
        client = _auth_client(tmp_path, peer, attempts=3)
        try:
            with pytest.raises(directsdk.ClaudeAPIError) as exc_info:
                client.create(model='sonnet', messages=[{'role':'user','content':'fixture'}])
            assert exc_info.value.status_code == 401
            assert 'native retries denied: 1' in str(exc_info.value)
        finally:
            client.close()
        assert peer.answers  # the retry was denied locally and never reached the peer
    finally:
        peer.shutdown(); thread.join(timeout=3); peer.server_close()
@pytest.mark.parametrize('details, refusal', [
    ({'category': 'cyber', 'explanation': 'The request was declined.'}, 'The request was declined.'),
    ({'category': 'cyber', 'explanation': None}, 'provider refusal category: cyber'),
    (None, None),
])
def test_contentless_refusal_is_a_terminal_content_filter(tmp_path, details, refusal):
    """A refusal carries no content block; as `stop` with no content Hermes would retry it as an empty reply (re-billing
    the prompt each time). It is content_filter with stop_details' reason, through Hermes' own transport normalizer."""
    from agent.transports import get_transport
    usage = {'input_tokens':0, 'output_tokens':0, 'cache_read_input_tokens':0, 'cache_creation_input_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        extra = []
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            delta = {'stop_reason':'refusal', **({'stop_details':details} if details else {})}
            events = [
                {'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[], 'usage':usage}},
                *Peer.extra,
                {'type':'message_delta','delta':delta,'usage':usage},
                {'type':'message_stop'},
            ]
            self.wfile.write(''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        if details:
            # A tool call the classifier cut off must not reach Hermes as tool_calls: Hermes would run it.
            tools=[{'type':'function','function':{'name':'list_things','description':'list','parameters':{'type':'object','properties':{}}}}]
            tool_use=[{'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'toolu_1','name':'mcp__hermes__list_things','input':{}}},
                      {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':''}},
                      {'type':'content_block_stop','index':0}]
            Peer.extra = tool_use
            cut=client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}],tools=tools)
            Peer.extra = []
            assert cut.choices[0].finish_reason=='content_filter' and cut.choices[0].message.refusal==refusal
        result=client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}])
        message=result.choices[0].message
        assert result.choices[0].finish_reason=='content_filter'
        assert message.content is None and message.refusal==refusal
        assert message.reasoning_details[0]['messages'][0]['stop_reason']=='refusal'  # the signed native turn still replays
        normalized=get_transport('chat_completions').normalize_response(result)
        assert normalized.finish_reason=='content_filter' and normalized.content==refusal
        last=list(client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}],stream=True))[-1].choices[0]
        assert last.finish_reason=='content_filter' and last.delta.refusal==refusal
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


@pytest.mark.parametrize('text', ['', 'done'])
def test_a_thinking_only_turn_reaches_hermes_without_reasoning(tmp_path, text):
    """With summarized display, a turn of thinking alone would reach Hermes as a reasoning-only `stop`, which Hermes
    promotes to the final answer, ending the tool loop mid-task. It arrives with no reasoning, so Hermes' empty-response
    recovery nudges the model on; the signed thinking still replays. A turn with text keeps its reasoning."""
    usage = {'input_tokens':0, 'output_tokens':0, 'cache_read_input_tokens':0, 'cache_creation_input_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            events = [
                {'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[], 'usage':usage}},
                {'type':'content_block_start','index':0,'content_block':{'type':'thinking','thinking':'','signature':''}},
                {'type':'content_block_delta','index':0,'delta':{'type':'thinking_delta','thinking':'I will run the next command.'}},
                {'type':'content_block_delta','index':0,'delta':{'type':'signature_delta','signature':'signed-test'}},
                {'type':'content_block_stop','index':0},
                *([{'type':'content_block_start','index':1,'content_block':{'type':'text','text':''}},
                   {'type':'content_block_delta','index':1,'delta':{'type':'text_delta','text':text}},
                   {'type':'content_block_stop','index':1}] if text else []),
                {'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':usage},
                {'type':'message_stop'},
            ]
            self.wfile.write(''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        result=client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}])
        message=result.choices[0].message
        assert result.choices[0].finish_reason=='stop' and message.tool_calls is None
        assert message.reasoning_content==('I will run the next command.' if text else None)
        assert message.content==(text or None)
        signed=message.reasoning_details[0]['messages'][0]['content'][0]
        assert signed['type']=='thinking' and signed['signature']=='signed-test'  # the native turn still replays
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


def _hermes_reply(response):
    """What Hermes shows the user for a content_filter response: core's own refusal handler, no fallback configured."""
    from types import SimpleNamespace
    from agent.transports import get_transport
    from agent.turn_retry_state import TurnRetryState
    from agent.turn_truncation import handle_content_policy_refusal
    noop = lambda *a, **k: None
    agent = SimpleNamespace(
        api_mode='chat_completions', provider='claude-subscription-directsdk', model='sonnet', log_prefix='',
        thinking_callback=None, _get_transport=lambda: get_transport('chat_completions'),
        _extract_reasoning=lambda message: getattr(message, 'reasoning', None),
        _invoke_api_request_error_hook=noop, _has_pending_fallback=lambda: False, _try_activate_fallback=lambda **k: False,
        _buffer_diagnostic_status=noop, _flush_status_buffer=noop, _emit_diagnostic_status=noop,
        _cleanup_task_resources=noop, _persist_session=noop,
        _pre_turn_history=None, _current_turn_staged=None, _current_turn_message_uid=None)
    verdict = handle_content_policy_refusal(
        agent, response, TurnRetryState(), thinking_spinner=None, messages=[], api_kwargs={},
        conversation_history=None, api_call_count=1, effective_task_id=None, turn_id=None,
        api_request_id=None, api_start_time=0.0, retry_count=0, max_retries=3)
    assert verdict.action == 'return'
    return verdict.result['final_response']


def _hermes_stream_response(chunks):
    """Assemble streamed chunks the way Hermes' chat-completions stream loop does (its tool-call accumulator,
    delta.refusal collection and _finish_chat_stream), so the test reads what core would act on."""
    from types import SimpleNamespace
    from agent.chat_completion_helpers import _StreamingCall
    try:  # core moved the accumulator into its own module (hermes-agent 208fd6e)
        from agent.chat_completion_helpers_tool_calls import _ToolCallAccumulator
    except ImportError:
        from agent.chat_completion_helpers import _ToolCallAccumulator
    content, refusal, finish, acc = [], [], None, _ToolCallAccumulator()
    for chunk in chunks:
        choice = chunk.choices[0]
        finish = choice.finish_reason or finish
        delta = choice.delta
        if delta.content:
            content.append(delta.content)
        if isinstance(getattr(delta, 'refusal', None), str) and delta.refusal:
            refusal.append(delta.refusal)
        for tc in delta.tool_calls or ():
            acc.feed(tc)
    owner = SimpleNamespace(agent=SimpleNamespace(), _assemble_tool_calls=_StreamingCall._assemble_tool_calls)
    return _StreamingCall._finish_chat_stream(
        owner, SimpleNamespace(response=None), 'assistant', content, [], acc.materialize(), finish, 'sonnet', None,
        flush_pending=lambda: None, refusal_parts=refusal)


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('details, refusal', [
    ({'category': 'cyber', 'explanation': 'The request was declined.'}, 'The request was declined.'),
    ({'category': 'cyber', 'explanation': None}, 'provider refusal category: cyber'),
])
def test_refusal_after_a_tool_call_reaches_the_user(tmp_path, stream, details, refusal):
    """Claude refuses after it started a tool call. Hermes must not run the cut-off call AND must show the refusal's
    reason. With the call left in tool_calls Hermes' normalizer keeps content empty (a refusal is promoted only when
    it is the sole payload) and the user reads "the model returned no explanation"."""
    from agent.transports import get_transport
    usage = {'input_tokens':0, 'output_tokens':0, 'cache_read_input_tokens':0, 'cache_creation_input_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            events = [
                {'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[], 'usage':usage}},
                {'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'toolu_1','name':'mcp__hermes__list_things','input':{}}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':''}},
                {'type':'content_block_stop','index':0},
                {'type':'message_delta','delta':{'stop_reason':'refusal','stop_details':details},'usage':usage},
                {'type':'message_stop'},
            ]
            self.wfile.write(''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    tools=[{'type':'function','function':{'name':'list_things','description':'list','parameters':{'type':'object','properties':{}}}}]
    try:
        request = dict(model='sonnet', messages=[{'role':'user','content':'fixture'}], tools=tools)
        if stream:
            chunks = list(client.create(**request, stream=True))
            last = chunks[-1].choices[0]
            assert last.finish_reason == 'content_filter' and last.delta.refusal == refusal
            assert not any(c.choices[0].delta.tool_calls for c in chunks)  # nothing for Hermes to run
            carrier = last.delta.reasoning_details[0]
            response = _hermes_stream_response(chunks)
        else:
            response = client.create(**request)
            message = response.choices[0].message
            assert response.choices[0].finish_reason == 'content_filter' and message.refusal == refusal
            assert not message.tool_calls  # nothing for Hermes to run
            carrier = message.reasoning_details[0]
        # The signed native turn is kept whole, refused tool_use included.
        native_turn = carrier['messages'][0]
        assert native_turn['stop_reason'] == 'refusal'
        assert [b['type'] for b in native_turn['content']] == ['tool_use'] and native_turn['content'][0]['id'] == 'toolu_1'
        normalized = get_transport('chat_completions').normalize_response(response)
        assert normalized.finish_reason == 'content_filter' and not normalized.tool_calls and normalized.content == refusal
        shown = _hermes_reply(response)
        assert shown.endswith('Provider said: ' + refusal)
        assert 'no explanation' not in shown
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


def test_empty_tool_input_completes_the_capture(tmp_path):
    """A no-argument tool call streams an empty input_json_delta; the capture must still complete."""
    calls = []
    usage = {'input_tokens':0, 'output_tokens':0, 'cache_read_input_tokens':0, 'cache_creation_input_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            events = [
                {'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[], 'usage':usage}},
                {'type':'content_block_start','index':0,'content_block':{'type':'tool_use','id':'toolu_1','name':'mcp__hermes__list_things','input':{}}},
                {'type':'content_block_delta','index':0,'delta':{'type':'input_json_delta','partial_json':''}},
                {'type':'content_block_stop','index':0},
                {'type':'message_delta','delta':{'stop_reason':'tool_use'},'usage':usage},
                {'type':'message_stop'},
            ]
            self.wfile.write(''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    tools=[{'type':'function','function':{'name':'list_things','description':'list','parameters':{'type':'object','properties':{}}}}]
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        result=client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}],tools=tools)
        assert len(calls)==1
        call=result.choices[0].message.tool_calls[0]
        assert call.function.name=='list_things'
        assert json.loads(call.function.arguments)=={}
        assert result.choices[0].finish_reason=='tool_calls'
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


def test_cancel_closes_the_active_upstream_socket(tmp_path, monkeypatch):
    entered, disconnected = threading.Event(), threading.Event()
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            entered.set()
            self.close_connection = True
            if upstream_closed(self.rfile):
                disconnected.set()
    spawned = []
    spawn = directsdk.Request.spawn
    monkeypatch.setattr(directsdk.Request, 'spawn', lambda self, *a, **k: spawned.append(spawn(self, *a, **k)) or spawned[-1])
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    native = tmp_path / 'native.py'
    native.write_text(NATIVE)
    client = directsdk.Client(command=[sys.executable, str(native)], env={'PATH':os.defpath, 'HOME':str(tmp_path), 'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(client.create, model='sonnet', messages=[{'role':'user', 'content':'fixture'}])
            try:
                assert entered.wait(5)
            finally:
                client.cancel()
            with pytest.raises(RuntimeError, match='cancelled'):
                result.result(timeout=3)
            assert disconnected.wait(2)
            assert spawned and all(process.wait(timeout=5) is not None for process in spawned)
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


class _Read:
    def __init__(self, outcome): self.outcome = outcome
    def read(self, size):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


@pytest.mark.parametrize('outcome', [
    b'',
    ConnectionResetError(10054, 'An existing connection was forcibly closed by the remote host'),
    ConnectionAbortedError(10053, 'An established connection was aborted by the software in your host machine'),
], ids=['eof', 'winerror-10054', 'winerror-10053'])
def test_upstream_closed_counts_eof_reset_and_abort_as_closed(outcome):
    # Windows often reports the relay's teardown as 10054/10053 rather than EOF; both are a closed socket.
    assert upstream_closed(_Read(outcome)) is True


def test_upstream_closed_does_not_swallow_unrelated_errors():
    with pytest.raises(TimeoutError):
        upstream_closed(_Read(TimeoutError('timed out')))
    with pytest.raises(OSError):
        upstream_closed(_Read(OSError(22, 'invalid argument')))


def test_upstream_closed_sees_a_real_reset():
    import socket, struct
    left, right = socket.socketpair()
    with left, right:
        left.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))  # close() sends RST
        left.close()
        with right.makefile('rb') as rfile:
            assert upstream_closed(rfile) is True


def test_upstream_closed_never_passes_a_socket_that_is_still_open():
    import socket
    left, right = socket.socketpair()
    with left, right, right.makefile('rb') as rfile:
        verdict, done = [], threading.Event()
        watcher = threading.Thread(target=lambda: (verdict.append(upstream_closed(rfile)), done.set()), daemon=True)
        watcher.start()
        assert not done.wait(0.5)  # Open and silent: never reported closed.
        left.sendall(b'x')
        assert done.wait(5) and verdict == [False]  # Open and talking: not closed either.
        watcher.join(5)


def test_incomplete_upstream_error_names_the_first_attempt(tmp_path):
    """Native's retries are denied with ADMISSION_CONSUMED; the raised error must carry the first attempt's status."""
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            body=b'{"type":"error","error":{"type":"invalid_request_error","message":"prompt is too long: 213000 tokens > 200000 maximum"}}'
            self.send_response(529); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        with pytest.raises(RuntimeError, match=r'status 529, capture incomplete.*upstream said: prompt is too long: 213000 tokens'):
            client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}])
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


@pytest.mark.parametrize('status', [429, 401, 400, 500, 529, 200])
def test_incomplete_upstream_error_carries_the_first_status(tmp_path, status):
    """Hermes routes on status_code: the first attempt's real HTTP status, none for a 200 cut short."""
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            if status == 200:
                # Headers and message_start, then the connection drops: no complete capture.
                self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
                self.wfile.write(b'data: {"type":"message_start","message":{"id":"cut","role":"assistant","content":[]}}\n\n')
                return
            body=b'{"type":"error","error":{"type":"api_error","message":"fixture"}}'
            self.send_response(status); self.send_header('Content-Type','application/json'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE)
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        with pytest.raises(RuntimeError, match=rf'^Incomplete upstream response \(first upstream attempt: status {status}, capture incomplete') as raised:
            client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}])
        assert raised.value.status_code == (None if status == 200 else status)
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


@pytest.mark.parametrize('streaming', [False, True])
@pytest.mark.parametrize('reset', [False, True], ids=['eof', 'reset'])
@pytest.mark.parametrize('headers, expected_id', [
    ([('request-id', 'req_fixture_01')], 'req_fixture_01'),
    ([('x-request-id', 'req_fixture-02')], 'req_fixture-02'),
    ([('request-id', 'req_first'), ('x-request-id', 'req_second')], 'req_first'),
    ([], None),
    ([('request-id', 'req_unsafe value')], None),
    ([('request-id', 'req_' + 'a' * 125)], None),
])
def test_incomplete_stream_preserves_only_a_safe_request_id(tmp_path, monkeypatch, streaming, reset, headers, expected_id):
    """A 200 stream that ends before message_stop keeps its ID without logging other request/response data."""
    import socket, struct
    import admission
    partial_seen = threading.Event()
    feed = admission.Capture.feed
    def observe_partial(capture, chunk):
        feed(capture, chunk)
        if any(b.get('text') == 'fixture-private-response' for b in (capture.message or {}).get('content', [])):
            partial_seen.set()
    monkeypatch.setattr(admission.Capture, 'feed', observe_partial)
    calls = []
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            calls.append(self.headers.get('Authorization'))
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Set-Cookie', 'fixture-private-cookie')
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            start = {'type': 'message_start', 'message': {'id': 'partial', 'role': 'assistant', 'content': []}}
            block = {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}}
            text = {'type': 'content_block_delta', 'index': 0,
                    'delta': {'type': 'text_delta', 'text': 'fixture-private-response'}}
            self.wfile.write(''.join('data: ' + json.dumps(e) + '\n\n' for e in (start, block, text)).encode())
            self.wfile.flush()
            if reset:
                # Wait until the relay read the headers and partial SSE before resetting the real socket.
                if partial_seen.wait(5):
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                    self.connection.close()
            # No message_stop, whether the connection ends with EOF or a TCP reset.
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, daemon=True); thread.start()
    native = tmp_path / 'native.py'
    native.write_text(NATIVE.replace("'Content-Type':'application/json'",
                                    "'Content-Type':'application/json','Authorization':'Bearer fixture-private-token'"))
    client = directsdk.Client(command=[sys.executable, str(native)],
                             env={'PATH': os.defpath, 'HOME': str(tmp_path),
                                  'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{peer.server_port}'})
    try:
        with pytest.raises(directsdk.ClaudeAPIError, match=r'status 200, capture incomplete') as raised:
            result = client.create(model='sonnet', messages=[{'role': 'user', 'content': 'fixture-private-prompt'}],
                                   stream=streaming)
            if streaming:
                list(result)
        error = raised.value
        assert partial_seen.is_set()
        if reset:
            assert 'relay failure ConnectionResetError' in str(error)
        else:
            assert 'relay failure' not in str(error)  # Valid partial SSE, not a parser error.
        assert error.status_code is None  # The local denied retry must not become the upstream's status.
        assert calls == ['Bearer fixture-private-token']  # Recovery still cannot issue a second upstream call.
        if expected_id:
            assert f'request_id={expected_id}' in str(error)
        else:
            assert 'request_id=' not in str(error)
        assert error.request_id == expected_id
        for private in ('fixture-private-prompt', 'fixture-private-response', 'fixture-private-token',
                        'fixture-private-cookie', 'req_unsafe value', 'req_' + 'a' * 125):
            assert private not in str(error)
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


def test_invalid_stream_json_error_names_the_offending_line(tmp_path):
    """A native that prints a non-JSON stdout line (a shim banner) fails with that line in the error, not a bare label."""
    native=tmp_path/'native.py'; native.write_text("import sys\nprint('mise WARN tool not activated')\nsys.exit(0)\n")
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':'http://127.0.0.1:9'})
    try:
        with pytest.raises(RuntimeError, match=r"Invalid native stream-json output: 'mise WARN tool not activated"):
            client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}])
    finally:
        client.close()


def test_silent_upstream_fails_fast_instead_of_hanging(tmp_path, monkeypatch):
    """Headers, one event, then silence (a dead path that keeps TCP ESTAB): the relay must error out
    within the idle bound, not wait out the request timeout while Hermes sees nothing."""
    import time
    import admission
    monkeypatch.setattr(admission, 'UPSTREAM_IDLE_SECONDS', 1)
    release = threading.Event()
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            start = {'type':'message_start','message':{'id':'m','role':'assistant','model':'sonnet','content':[],'usage':{'input_tokens':0,'output_tokens':0}}}
            self.wfile.write(('data: '+json.dumps(start)+'\n\n').encode()); self.wfile.flush()
            release.wait(60)
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE.replace('timeout=5', 'timeout=60'))
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    began = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match=r'status 200, capture incomplete, relay failure UpstreamIdle'):
            client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}],timeout=20)
        assert time.monotonic() - began < 10
    finally:
        release.set(); client.close(); peer.shutdown(); thread.join(); peer.server_close()


TEXT = {'type':'text','text':''}
CALL = {'type':'tool_use','id':'toolu_1','name':'mcp__hermes__probe','input':{}}
THINKING = {'type':'thinking','thinking':'','signature':''}


LETTER = {'type':'text_delta','text':'a'}
LETTERS = {'type':'input_json_delta','partial_json':'a'}


@pytest.mark.parametrize('parts, then, eager, host, dead', [
    ([(TEXT, False)], None, True, '127.0.0.1', True),                      # in the middle of a text
    ([(TEXT, True), (CALL, False)], None, True, '127.0.0.1', True),        # in the middle of a call's arguments
    ([(TEXT, True)], None, True, '127.0.0.1', False),                      # after a finished text: Claude may be thinking
    ([(TEXT, True), (CALL, True)], None, True, '127.0.0.1', False),        # after a finished call: the same
    ([(TEXT, False)], LETTER, True, '127.0.0.1', False),                   # a long text that goes on
    ([(TEXT, True), (CALL, False)], LETTERS, True, '127.0.0.1', False),    # a large argument that goes on
    ([(TEXT, True), (CALL, False)], None, False, '127.0.0.1', False),      # arguments that are not streamed come in one piece
    ([(TEXT, True), (CALL, False)], None, True, 'api.anthropic.com', False),  # this peer is a gateway: it may not stream them
    ([(TEXT, True), (THINKING, False)], None, True, '127.0.0.1', False),   # Claude is thinking
    ([(THINKING, True)], None, True, '127.0.0.1', False),                  # thinking just ended; nothing shown yet
    ([], None, True, '127.0.0.1', False)])                                 # nothing has come yet
def test_an_answer_that_stops_while_pings_go_on_is_dead_only_where_events_must_flow(monkeypatch, parts, then, eager, host, dead):
    """27 December 2026: an answer stopped after a text and two begun calls, pings kept coming, and Hermes waited 900 s."""
    import http.client, time
    from urllib.parse import urlsplit
    import admission
    monkeypatch.setattr(admission, 'UPSTREAM_IDLE_SECONDS', 1)
    monkeypatch.setattr(admission, 'STREAMING_HOSTS', (host,))
    usage = {'input_tokens':0, 'output_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            send = lambda e: (self.wfile.write(('data: '+json.dumps(e)+'\n\n').encode()), self.wfile.flush())
            send({'type':'message_start','message':{'id':'m','role':'assistant','model':'sonnet','content':[],'usage':usage}})
            for index, (block, ended) in enumerate(parts):
                send({'type':'content_block_start','index':index,'content_block':block})
                if ended: send({'type':'content_block_stop','index':index})
            try:
                for _ in range(25):  # 2.5 s, more than twice the patched bound
                    time.sleep(.1); send({'type':'content_block_delta','index':len(parts)-1,'delta':then} if then else {'type':'ping'})
            except OSError: pass
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    gate=admission.Admission(f'http://127.0.0.1:{peer.server_port}',20,queried='fixture'); gate.eager=eager
    url=urlsplit(gate.url); conn=http.client.HTTPConnection(url.hostname,url.port,timeout=10)
    try:
        body={'model':'sonnet','max_tokens':1,'stream':True,'messages':[{'role':'user','content':'fixture'}]}
        conn.request('POST',url.path+'/v1/messages',json.dumps(body),{'Content-Type':'application/json'}); conn.getresponse().read()
        assert (gate.failure or '').startswith('UpstreamIdle') is dead
    finally:
        conn.close(); gate.close(); peer.shutdown(); thread.join(); peer.server_close()


def test_pings_keep_a_slow_upstream_alive(tmp_path, monkeypatch):
    """Long thinking streams only pings for a while; bytes inside the idle bound must never fail it."""
    import time
    import admission
    monkeypatch.setattr(admission, 'UPSTREAM_IDLE_SECONDS', 1)
    usage = {'input_tokens':0, 'output_tokens':0}
    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
            send = lambda e: (self.wfile.write(('data: '+json.dumps(e)+'\n\n').encode()), self.wfile.flush())
            send({'type':'message_start','message':{'id':'first','role':'assistant','model':'sonnet','content':[],'usage':usage}})
            for _ in range(6):  # 3 s of pings, three times the patched idle bound
                time.sleep(.5); send({'type':'ping'})
            send({'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}})
            send({'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':'FIRST'}})
            send({'type':'content_block_stop','index':0})
            send({'type':'message_delta','delta':{'stop_reason':'end_turn'},'usage':usage}); send({'type':'message_stop'})
    peer=ThreadingHTTPServer(('127.0.0.1',0),Peer)
    thread=threading.Thread(target=peer.serve_forever,daemon=True); thread.start()
    native=tmp_path/'native.py'; native.write_text(NATIVE.replace('timeout=5', 'timeout=60'))
    client=directsdk.Client(command=[sys.executable,str(native)],env={'PATH':os.defpath,'HOME':str(tmp_path),'ANTHROPIC_BASE_URL':f'http://127.0.0.1:{peer.server_port}'})
    try:
        assert client.create(model='sonnet',messages=[{'role':'user','content':'fixture'}],timeout=20).choices[0].message.content == 'FIRST'
    finally:
        client.close(); peer.shutdown(); thread.join(); peer.server_close()


def test_abort_closes_sockets_where_shutdown_cannot_wake_a_blocked_recv(monkeypatch):
    """Windows: shutdown() does not wake a recv blocked in another thread (the relay waiting on a hung
    upstream), so close() would wait for the upstream; closesocket() cancels it. POSIX keeps shutdown only."""
    import admission
    calls = []
    class Sock:
        def shutdown(self, how):
            calls.append('shutdown')
        def detach(self):
            calls.append('detach')
            return -1  # no real handle behind the fake
    for windows, expected in ((False, ['shutdown']), (True, ['shutdown', 'detach'])):
        monkeypatch.setattr(admission, '_CANCEL_BY_CLOSE', windows, raising=False)
        gate = admission.Admission('https://api.anthropic.com', 5)
        try:
            calls.clear()
            gate.sockets.add(Sock())
            gate.abort()
            assert calls == expected
        finally:
            gate.sockets.clear()
            gate.close()



# The close path is production only on Windows; Linux exercises it too. Not macOS: its poll() can lose the
# shutdown() wakeup when the fd is closed under a waiting reader, which then sleeps out the 30 s socket timeout.
_CLOSE_FLAGS = sorted({__import__('admission')._CANCEL_BY_CLOSE} | (set() if sys.platform == 'darwin' else {True}))


@pytest.mark.parametrize('close_flag', _CLOSE_FLAGS)
def test_abort_wakes_a_real_getresponse_blocked_on_a_silent_upstream(monkeypatch, close_flag):
    """A real http.client read (which holds makefile() refs, so socket.close() alone never reaches the OS)
    blocked on an upstream that accepts and never answers must end promptly after abort()."""
    import admission, http.client, socket, time
    monkeypatch.setattr(admission, '_CANCEL_BY_CLOSE', close_flag)
    entered, target = threading.Event(), []
    real_readinto = socket.SocketIO.readinto
    def readinto(self, buffer):
        if target and self._sock is target[0]:
            entered.set()  # the reader is about to block in recv on the upstream socket
        return real_readinto(self, buffer)
    monkeypatch.setattr(socket.SocketIO, 'readinto', readinto)
    listener = socket.create_server(('127.0.0.1', 0))
    listener.settimeout(5)
    gate = admission.Admission('https://api.anthropic.com', 30)
    conn = http.client.HTTPConnection('127.0.0.1', listener.getsockname()[1], timeout=30)
    peer = reader = None
    try:
        conn.request('POST', '/v1/messages', b'{}')
        peer, _ = listener.accept()  # held open and silent: the upstream never answers
        target.append(conn.sock)
        gate.sockets.add(conn.sock)
        outcome = []
        def read():
            try:
                outcome.append(conn.getresponse())
            except Exception as error:
                outcome.append(error)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        assert entered.wait(5), 'the reader never reached the blocking read'
        time.sleep(.2)  # let it pass from readinto() into the recv syscall
        assert reader.is_alive() and not outcome, 'the upstream never answers; the read must still be blocked'
        started = time.monotonic()
        gate.abort()
        reader.join(3)
        assert not reader.is_alive() and time.monotonic() - started < 3
        assert outcome and isinstance(outcome[0], Exception)
    finally:
        gate.sockets.clear()
        gate.close()
        if peer is not None:
            peer.close()  # EOF wakes a reader the abort failed to wake
        conn.close()
        listener.close()
        if reader is not None:
            reader.join(5)


# Each stand-in reads the replayed frames and learns only the date at its own launch.
DATED_NATIVE = NATIVE_AUTH_RETRY.replace(
    'for line in sys.stdin:',
    'from pathlib import Path\nmessages = []\nfor line in sys.stdin:',
).replace(
    "    if frame.get('shouldQuery') is False:",
    "    messages.append(frame['message'])\n    if frame.get('shouldQuery') is False:",
).replace(
    '        continue\n    break\nurl=',
    'url=',
).replace(
    "url=os.environ['ANTHROPIC_BASE_URL']+'/v1/messages'",
    """day = Path(os.environ['FAKE_CLOCK']).read_text()
mark = {'type': 'ephemeral'}
date = "Today's date is %s." % day
env = 'Synthetic environment'
if len(messages) == 1:
    env += '\\n\\n' + date
    messages[0]['content'][-1]['cache_control'] = mark
else:
    messages.append({'role': 'system', 'content': [{'type': 'text', 'text': date, 'cache_control': mark}]})
messages.insert(1, {'role': 'system', 'content': env})
body = {'messages': messages}
if os.environ.get('FAKE_DATE_FOUR_MARKS'):
    body['system'] = [{'type': 'text', 'text': 'fixture prompt', 'cache_control': mark}]
    body['tools'] = [{'name': 'probe', 'input_schema': {'type': 'object'}, 'cache_control': mark}]
    for row in reversed(messages):
        if row['role'] == 'assistant':
            row['content'][-1]['cache_control'] = mark
            break
url=os.environ['ANTHROPIC_BASE_URL']+'/v1/messages'""",
).replace("data=b'{}'", "data=json.dumps(body).encode()")

DAY_ONE, DAY_TWO, DAY_THREE = '2031-02-01', '2031-02-02', '2031-02-03'


@pytest.fixture
def dated_rig(tmp_path, monkeypatch):
    monkeypatch.setattr(directsdk, '_DATE_MEMORIES', OrderedDict(), raising=False)
    clock = tmp_path / 'clock'
    clock.write_text(DAY_ONE)
    native = tmp_path / 'native.py'
    native.write_text(DATED_NATIVE, encoding='ascii')
    captures, answers = [], []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            captures.append(self.rfile.read(int(self.headers['Content-Length'])))
            status, body = answers.pop(0) if answers else _sse_answer()
            self.send_response(status)
            self.send_header('Content-Type', 'text/event-stream' if status == 200 else 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    peer = ThreadingHTTPServer(('127.0.0.1', 0), Peer)
    thread = threading.Thread(target=peer.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    client = directsdk.Client(command=[sys.executable, str(native)], env={
        'PATH': os.defpath, 'HOME': str(tmp_path), 'FAKE_CLOCK': str(clock), 'AUTH_ATTEMPTS': '2',
        'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{peer.server_port}',
    })
    try:
        yield SimpleNamespace(client=client, clock=clock, captures=captures, answers=answers)
    finally:
        client.close()
        peer.shutdown()
        thread.join()
        peer.server_close()


def date_rows(body):
    return [row for row in body['messages'] if row['role'] == 'system' and 'date is' in str(row['content'])]


def round_step(rig, history, **kwargs):
    response = rig.client.create(model='sonnet', messages=history, **kwargs)
    assert response.choices[0].message.content == 'FIRST'
    history.extend([{'role': 'assistant', 'content': 'FIRST'}, {'role': 'user', 'content': 'Continue.'}])
    return json.loads(rig.captures[-1])


def test_dates_are_remembered_by_the_model_native_is_asked_for(dated_rig, monkeypatch):
    """A short name goes where the installed Claude Code resolves it, which two spellings of one model share."""
    seen, resolve = [], directsdk.native_model
    monkeypatch.setattr(directsdk, 'native_model', lambda model, facts=None: seen.append(facts) or resolve(model, facts))
    monkeypatch.setattr(directsdk, 'installed_facts', lambda *a, **k: {'fixture': 'facts'}, raising=False)
    for model in ('sonnet-5.5', 'claude-sonnet-5-5'):
        dated_rig.client.create(model=model, messages=[{'role': 'user', 'content': 'one model'}])
    assert len(directsdk._DATE_MEMORIES) == 1 and len(seen) >= 4
    assert all(facts == seen[0] for facts in seen) and seen[0] is not None


def test_midnight_replacements_keep_every_sent_row(dated_rig):
    history = [{'role': 'user', 'content': 'opening for midnight'}]
    previous = []
    for n in range(10):
        if n == 4:
            dated_rig.clock.write_text(DAY_TWO)
        body = round_step(dated_rig, history)
        sent = body['messages']
        assert plain(sent[:len(previous)]) == plain(previous)
        dates = date_rows(body)
        assert dates[0] == {'role': 'system', 'content': f"Synthetic environment\n\nToday's date is {DAY_ONE}."}
        assert len(dates) == (1 if n < 4 else 2)
        if n == 4:
            assert dates[-1] == sent[-1]
        if n >= 4:
            assert DAY_TWO in str(dates[-1])
        previous = sent
    assert len(dated_rig.captures) == 10


def test_two_midnights_keep_both_date_rows(dated_rig):
    history = [{'role': 'user', 'content': 'opening for two midnights'}]
    previous = round_step(dated_rig, history)['messages']
    for day in (DAY_TWO, DAY_THREE):
        dated_rig.clock.write_text(day)
        body = round_step(dated_rig, history)
        sent = body['messages']
        assert plain(sent[:len(previous)]) == plain(previous)
        assert day in str(sent[-1])
        previous = sent
    dates = date_rows(body)
    assert len(dates) == 3
    assert all(day in str(row) for row, day in zip(dates, (DAY_ONE, DAY_TWO, DAY_THREE)))


def test_edited_anchor_moves_its_date_to_the_latest_user(dated_rig):
    history = [{'role': 'user', 'content': 'opening for edited anchor'}]
    round_step(dated_rig, history)
    dated_rig.clock.write_text(DAY_TWO)
    round_step(dated_rig, history)
    history[2]['content'] = 'edited follow-up'
    body = round_step(dated_rig, history)
    dates = date_rows(body)
    assert len(dates) == 2 and DAY_ONE in str(dates[0])
    assert dates[-1] == body['messages'][-1] and DAY_TWO in str(dates[-1])
    assert dates[-1] == date_rows(round_step(dated_rig, history))[-1]


def test_compaction_starts_fresh_date_memory(dated_rig):
    history = [{'role': 'user', 'content': 'opening before compaction'}]
    round_step(dated_rig, history)
    dated_rig.clock.write_text(DAY_TWO)
    assert len(date_rows(round_step(dated_rig, history))) == 2
    compacted = [{'role': 'user', 'content': 'compacted summary'}] + history[1:]
    dates = date_rows(round_step(dated_rig, compacted))
    assert len(dates) == 1 and DAY_TWO in str(dates[0])


def test_date_cache_marks_move_off_the_date(dated_rig):
    from admission import _breakpoints

    dated_rig.client.env['FAKE_DATE_FOUR_MARKS'] = '1'
    history = [{'role': 'user', 'content': 'opening for marks'}]
    round_step(dated_rig, history)
    dated_rig.clock.write_text(DAY_TWO)
    for _ in range(2):
        body = round_step(dated_rig, history)
        dates = date_rows(body)
        assert len(dates) == 2 and _breakpoints(dates[-1]) == 0
        assert _breakpoints(body) == 4
        newest_user = next(row for row in reversed(body['messages']) if row['role'] == 'user')
        assert _breakpoints(newest_user) == 1


def test_a_job_that_opens_alike_every_day_only_ever_sees_today(dated_rig):
    for day in (DAY_ONE, DAY_TWO, DAY_THREE):
        dated_rig.clock.write_text(day)
        job = [{'role': 'user', 'content': 'daily report'}]
        for _ in range(2):
            rows = date_rows(round_step(dated_rig, job))
            assert len(rows) == 1 and day in str(rows[0])


def test_auth_retry_sends_the_same_date_row_once(dated_rig):
    history = [{'role': 'user', 'content': 'opening for auth refresh'}]
    before = round_step(dated_rig, history)['messages']
    dated_rig.clock.write_text(DAY_TWO)
    dated_rig.answers.append(_auth_answer(401))
    accepted = round_step(dated_rig, history)
    assert len(dated_rig.captures) == 3
    assert dated_rig.captures[-2] == dated_rig.captures[-1]
    dates = date_rows(accepted)
    assert len(dates) == 2 and DAY_TWO in str(dates[-1])
    assert plain(accepted['messages'][:len(before)]) == plain(before)


@pytest.mark.parametrize('hook', ['_replay_dates', 'remember_dates'])
def test_date_memory_errors_do_not_fail_a_turn(dated_rig, monkeypatch, hook):
    import admission

    def broken(*_):
        raise RuntimeError('fixture date-memory failure')

    monkeypatch.setattr(admission, hook, broken)
    history = [{'role': 'user', 'content': 'opening for date-memory failure'}]
    assert len(date_rows(round_step(dated_rig, history))) == 1
    assert len(dated_rig.captures) == 1


def test_auxiliary_one_shot_does_not_create_date_memory(dated_rig):
    history = [{'role': 'user', 'content': 'one-shot title'}]
    assert len(date_rows(round_step(dated_rig, history, hermes_auxiliary=True))) == 1
    assert not directsdk._DATE_MEMORIES
