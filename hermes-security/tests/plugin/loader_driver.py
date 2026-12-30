"""Runs in its own process: load the installed plugin with Hermes' own loader and report what each surface answers.

usage: loader_driver.py <launch home> <in_process|host> <repository> [existing scan ID]; writes report.json there.
``beta`` is a second profile of the same install, served by the same process.
"""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import time

HOME, ISOLATION, REPO = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
BETA = HOME / 'profiles' / 'beta'
os.environ.update(HERMES_HOME=str(HOME), HERMES_BUNDLED_PLUGINS=str(HOME / 'no-bundled-plugins'))

from hermes_cli import plugins  # noqa: E402
from hermes_cli.main import _attach_plugin_cli_command  # noqa: E402
from hermes_cli.plugin_command_dispatch import invoke_plugin_command  # noqa: E402
from hermes_constants import reset_hermes_home_override, set_hermes_home_override  # noqa: E402
import model_tools  # noqa: E402

CHAT, KEY = 'chat-1', 'agent:main:telegram:dm:1'


@contextlib.contextmanager
def profile(home):
    token = set_hermes_home_override(home)
    try:
        yield plugins.get_plugin_manager()
    finally:
        reset_hermes_home_override(token)


def tool(name, session_id=CHAT, **args):
    return json.loads(model_tools.handle_function_call('security_scan_' + name, args, session_id=session_id, task_id='t'))


def command_line(manager, *argv):
    parser = argparse.ArgumentParser(prog='hermes')
    _attach_plugin_cli_command(parser.add_subparsers(dest='command'), manager._cli_commands['security-review'])
    out, status = io.StringIO(), 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            args = parser.parse_args(['security-review', *argv])
            status = args.func(args) or 0
        except SystemExit as stop:
            status = stop.code
    return [status, json.loads(out.getvalue()) if out.getvalue() else None]


def hooks_and_continue(manager, scan):
    """A worker that dies, then the end of the chat's turn, with core's payloads."""
    from gateway.session_context import clear_session_vars, set_session_vars
    injected = []

    def injector(**call):
        injected.append({k: str(v) for k, v in call.items()})
        return True

    packet = scan['packets'][0]['packetId']
    goal = 'x' * 150_000 + f"\nscanId: {scan['scanId']}\nattemptId: att_lost\npacketId: {packet}\n"
    manager.invoke_hook('subagent_start', parent_session_id=CHAT, parent_turn_id='u', parent_subagent_id=None,
                        child_session_id='child', child_subagent_id='sa', child_role=None, child_goal=goal)
    running = tool('get', scan_id=scan['scanId'], section='next')['result']['running']
    manager.invoke_hook('subagent_stop', parent_session_id=CHAT, parent_turn_id='u', child_session_id='child',
                        child_role=None, child_summary='y' * 150_000, child_status='failed', tool_call_history=[], duration_ms=5)
    after = tool('get', scan_id=scan['scanId'], section='next')['result']
    # Another session's key in the inherited environment must never be used.
    os.environ['HERMES_SESSION_KEY'] = 'agent:main:telegram:dm:someone-else'
    manager.set_gateway_message_injector(injector, injector)

    def end(interrupted=False):
        manager.invoke_hook('on_session_end', session_id=CHAT, task_id='t', turn_id='u', completed=True, failed=False,
                            interrupted=interrupted, turn_exit_reason='x', model='m', platform='telegram')
    tokens = set_session_vars(platform='telegram', session_key=KEY, session_id=CHAT)
    try:
        end()
        end()   # one is already queued
    finally:
        clear_session_vars(tokens)
    return {'running': running, 'missing': [i['state'] for i in after['items'] if i['packetId'] == packet], 'injected': injected}


def dashboard(manager, scan_id):
    from starlette.testclient import TestClient
    from hermes_cli import web_server
    owner = {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}
    client = TestClient(web_server.app)

    def ask(path, method='GET', profile=None, body=None):
        reply = client.request(method, '/api/plugins/hermes-security' + path, headers=owner,
                               params={'profile': profile} if profile else None, json=body)
        return [reply.status_code, reply.json()]

    existing = ask('/scans/' + sys.argv[4]) if len(sys.argv) > 4 else None
    created = ask('/scans', 'POST', body={'path': REPO, 'dependency_check': False})
    return {
        'existing': existing, 'health': ask('/health'), 'owner': ask('/owner'), 'delegation': ask('/delegation'),
        'scan': ask('/scans/' + scan_id), 'missing': ask('/scans/scan_nope'), 'created': created,
        'seen_by_tool': tool('get', scan_id=created[1]['scanId'])['ok'],
        'beta_owner': ask('/owner', profile='beta'), 'beta_scans': ask('/scans', profile='beta'),
        'beta_scan': ask('/scans/' + scan_id, profile='beta'),
    }


def main():
    result = {}
    for home in (HOME, BETA):
        with profile(home) as manager:
            manager.discover_and_load(force=True)
            assert not manager.failed_loads(), manager.failed_loads()
    with profile(HOME) as manager:
        if len(sys.argv) > 4:
            result['existing'] = {'tool': tool('get', scan_id=sys.argv[4]), 'cli': command_line(manager, 'get', '--scan', sys.argv[4])}
        scan = tool('start', path=REPO, dependency_check=False)['result']
        scan_id = scan['scanId']
        result.update(
            scan_id=scan_id, refused=tool('get'), unknown_scan=tool('get', scan_id='scan_nope'),
            summary=tool('get', scan_id=scan_id, section='summary')['ok'],
            slash=json.loads(invoke_plugin_command(plugins.get_plugin_command_handler('security'), 'status',
                                                   session_id=CHAT, session_key=KEY, platform='telegram', source='telegram')),
            cli={' '.join(argv[:1]): command_line(manager, *argv) for argv in (
                ['list'], ['get', '--scan', scan_id], ['cancel', '--scan', 'scan_nope'], ['finalize'], ['data-dir'], ['nope'])},
            skills=[str(manager.find_plugin_skill('hermes-security:' + name) or '') for name in ('security-audit', 'fix-finding')],
            hooks=hooks_and_continue(manager, scan))
    with profile(BETA) as manager:
        result['beta'] = {'sees_launch_scan': tool('get', scan_id=scan_id), 'list': command_line(manager, 'list')}
        beta_scan = tool('start', path=REPO, dependency_check=False)['result']['scanId']
        result['beta'].update(scan_id=beta_scan, profile=json.loads(invoke_plugin_command(
            plugins.get_plugin_command_handler('security'), 'status'))['result']['summary']['profile'])
    with profile(HOME) as manager:
        result['launch_sees_beta_scan'] = tool('get', scan_id=beta_scan)
    result['dashboard'] = dashboard(manager, scan_id)
    time.sleep(0.5)   # let the route's background inventory finish before the hosts stop
    for home in (HOME, BETA):
        with profile(home) as manager:
            manager.unload()
    return result


if __name__ == '__main__':
    report = main()
    (HOME / 'report.json').write_text(json.dumps(report), encoding='utf-8')
