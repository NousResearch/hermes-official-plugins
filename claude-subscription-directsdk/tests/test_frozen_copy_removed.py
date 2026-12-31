"""The plugin keeps working after core's frozen import copy is deleted under it (hermes-agent#156493).

Hermes imports a provider plugin from a frozen copy in the temp directory. A temp cleaner (Hermes' scratch
pruner, or macOS's daily cleanup of files older than three days) can remove that copy while the process runs.
"""
import json
import os
import shutil
import sys
from pathlib import Path

NATIVE = r'''
import json, os, pathlib, subprocess, sys
argv = sys.argv
mcp = json.loads(argv[argv.index('--mcp-config') + 1])
server = mcp['mcpServers']['hermes']
helper = subprocess.run([server['command'], *server['args']], text=True, capture_output=True, timeout=30,
                        input=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}) + '\n')
listed = [row['name'] for row in json.loads(helper.stdout)['result']['tools']] if helper.returncode == 0 else None
pathlib.Path(os.environ['REPORT']).write_text(json.dumps({'helper': server['args'][0], 'listed': listed}))
for line in sys.stdin:
    break
usage = {'input_tokens': 1, 'output_tokens': 1}
print(json.dumps({'type': 'assistant', 'message': {'id': 'm1', 'role': 'assistant', 'model': 'sonnet',
      'content': [{'type': 'text', 'text': 'OK'}], 'stop_reason': 'end_turn', 'usage': usage}}), flush=True)
print(json.dumps({'type': 'stream_event', 'event': {'type': 'message_stop'}}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'num_turns': 1, 'usage': usage}), flush=True)
'''


def test_requests_work_after_the_frozen_copy_is_deleted(profile, tmp_path, monkeypatch):
    # In Hermes only the frozen copy holds the plugin's modules: hide the repo checkout the test bootstrap puts
    # on sys.path, or the flat-import fallback would load from it and mask the bug.
    repo = str(Path(__file__).resolve().parents[1])
    monkeypatch.setattr(sys, 'path', [entry for entry in sys.path if str(Path(entry or '.').resolve()) != repo])
    for name in ('directsdk', 'directsdk_setup', 'admission', 'model_catalog', 'inert_mcp'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    package = sys.modules[type(profile).__module__]
    copy = Path(package.__file__).resolve().parent
    installed = Path(os.environ['HERMES_HOME']).resolve() / 'plugins'
    assert installed not in copy.parents, 'core no longer imports from a frozen copy; this test proves nothing'
    setup = sys.modules[package.__name__ + '.directsdk_setup']
    tested = setup.session_versions()
    assert tested
    shutil.rmtree(copy)
    # The session gate still knows the tested versions: a kept conversation must not quietly turn per-call.
    assert setup.session_versions() == tested

    native = tmp_path / 'native.py'
    native.write_text(NATIVE)
    report = tmp_path / 'report.json'
    env = {'PATH': os.defpath, 'HOME': str(tmp_path), 'REPORT': str(report)}
    client = profile.create_client(command=[sys.executable, str(native)], env=env)
    # The client must come from the discovered package, not a flat-import fallback bound before sys.path changed.
    assert type(client).__module__ == package.__name__ + '.directsdk'
    tools = [{'type': 'function', 'function': {'name': 'probe', 'description': 'd',
              'parameters': {'type': 'object', 'properties': {}}}}]
    try:
        result = client.create(model='sonnet', messages=[{'role': 'user', 'content': 'go'}], tools=tools)
        assert result.choices[0].message.content == 'OK'
    finally:
        client.close()
    seen = json.loads(report.read_text())
    assert copy not in Path(seen['helper']).parents
    assert seen['listed'] == ['probe']


def test_a_self_test_verdict_survives_the_frozen_copy_and_no_test_starts_from_it(profile, tmp_path, monkeypatch):
    # The same frozen-copy setup as above: only the copy holds the plugin's modules.
    repo = str(Path(__file__).resolve().parents[1])
    monkeypatch.setattr(sys, 'path', [entry for entry in sys.path if str(Path(entry or '.').resolve()) != repo])
    for name in ('directsdk', 'directsdk_setup', 'admission', 'model_catalog', 'selftest'):
        monkeypatch.delitem(sys.modules, name, raising=False)
    package = sys.modules[type(profile).__module__]
    copy = Path(package.__file__).resolve().parent
    selftest = sys.modules[package.__name__ + '.selftest']
    monkeypatch.setattr(selftest._state, 'verdicts', {})
    binary = tmp_path / 'claude'
    binary.write_text('')
    command = [str(binary)]
    record = {'verdict': 'pass', 'reason': '', 'seconds': 1.0, 'at': '2026-12-15T00:00:00+0000'}
    selftest._write('9.9.901', command, record)
    assert selftest.verdict('9.9.901', command) == record
    started = []
    monkeypatch.setattr(selftest, '_test', lambda command, version: started.append(version))
    shutil.rmtree(copy)
    # The stored pass still names this plugin version, binary and platform: the release keeps its kept processes.
    assert selftest.verdict('9.9.901', command) == record
    # A release with no verdict yet is not tested from a deleted copy: the child would start from a file that is gone
    # and its missing verdict would be kept as the binary's fail.
    selftest.request(command, '9.9.902')
    assert started == [] and selftest.verdict('9.9.902', command) is None
