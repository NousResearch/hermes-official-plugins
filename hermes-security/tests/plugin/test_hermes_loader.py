"""The installed plugin, loaded by Hermes' own plugin manager in both ``plugins.isolation`` modes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from hermes_sdk.services import Backends
import pytest

from hermes_security.service import SecurityService

ROOT = Path(__file__).resolve().parents[2]
STORE = 'agent-plugin-hermes-security-974429e7'
MODES = ['in_process', pytest.param('host', marks=pytest.mark.skipif(
    sys.platform == 'win32', reason='the plugin host tests run on POSIX, as in Hermes itself'))]


def copy_plugin(source, home):
    shutil.copytree(source, home / 'plugins' / source.name,
                    ignore=shutil.ignore_patterns('tests', 'evals', '__pycache__', '.pytest_cache'))


def install(home, isolation):
    copy_plugin(ROOT, home)
    (home / 'config.yaml').write_text(json.dumps({'plugins': {
        'enabled': ['hermes-security'], 'isolation': isolation,
        'entries': {'hermes-security': {'allow_gateway_injection': True}}}}))


@pytest.fixture(scope='module', params=MODES)
def report(request, tmp_path_factory):
    base = tmp_path_factory.mktemp('loader').resolve()
    home, repo = base / 'home', base / 'repo'
    for profile in (home, home / 'profiles' / 'beta'):
        install(profile, request.param)
    (home / 'no-bundled-plugins').mkdir()
    repo.mkdir(); (repo / 'app.py').write_text('x = 1\n')
    # Where every release before 0.2.0 kept its scans.
    old = SecurityService(home / 'plugin-data' / STORE)
    existing = old.start_scan(path=str(repo), dependency_check=False)['scanId']
    run = subprocess.run([sys.executable, str(Path(__file__).with_name('loader_driver.py')), str(home), request.param,
                          str(repo), existing], cwd=base, env={**os.environ, 'HERMES_SECURITY_DEPENDENCY_CHECK': 'off'},
                         capture_output=True, text=True, timeout=240)
    assert run.returncode == 0, run.stderr[-4000:]
    return {**json.loads((home / 'report.json').read_text(encoding='utf-8')), 'home': home, 'existing_id': existing}


def test_an_existing_scan_is_visible_from_every_surface(report):
    scan_id = report['existing_id']
    assert report['existing']['tool']['result']['scan_id'] == scan_id
    status, body = report['existing']['cli']
    assert status == 0 and body['result']['scan_id'] == scan_id
    status, body = report['dashboard']['existing']
    assert status == 200 and body['scan_id'] == scan_id


def test_every_surface_uses_the_one_store_of_its_profile(report):
    home = report['home']
    assert Path(report['cli']['data-dir'][1]['result']['data_dir']) == home / 'plugin-data' / STORE
    for profile in (home, home / 'profiles' / 'beta'):
        assert [p.name for p in (profile / 'plugin-data').iterdir()] == [STORE]
    listed = {row['scan_id'] for row in report['cli']['list'][1]['result']['items']}
    assert listed == {report['existing_id'], report['scan_id']}
    assert report['dashboard']['scan'][1]['scan_id'] == report['scan_id']
    assert report['dashboard']['created'][0] == 200 and report['dashboard']['seen_by_tool']


def test_two_profiles_in_one_process_never_see_each_others_scans(report):
    beta, dashboard = report['beta'], report['dashboard']
    assert beta['sees_launch_scan']['error']['code'] == report['launch_sees_beta_scan']['error']['code'] == 'not_found'
    assert beta['list'][1]['result'] == {'items': [], 'total': 0} and beta['profile'] == 'beta'
    assert dashboard['owner'] == [200, {'profile': 'default'}] and dashboard['beta_owner'] == [200, {'profile': 'beta'}]
    assert [row['scan_id'] for row in dashboard['beta_scans'][1]['items']] == [beta['scan_id']]
    assert dashboard['beta_scan'][0] == 404


def test_tools_commands_and_skills_answer(report):
    assert report['summary'] is True
    assert report['unknown_scan'] == {'ok': False, 'error': {'code': 'not_found', 'message': 'scan not found'}}
    assert report['refused']['error_type'] == 'invalid_arguments'
    assert report['slash']['ok'] and report['slash']['result']['summary']['profile'] == 'default'
    assert {name: status for name, (status, _) in report['cli'].items()} == {
        'list': 0, 'get': 0, 'cancel': 3, 'finalize': 2, 'data-dir': 0, 'nope': 2}
    assert [Path(path).parent.name for path in report['skills']] == ['security-audit', 'fix-finding']
    assert report['dashboard']['health'] == [200, {'ok': True, 'plugin': 'hermes-security'}]
    assert report['dashboard']['missing'][0] == 404
    assert report['dashboard']['delegation'][1]['choices'] == []


def test_hooks_track_workers_and_queue_one_continue_into_the_calling_chat(report):
    hooks = report['hooks']
    assert hooks['running'] == 1 and hooks['missing'] == ['missing']
    # One of two turn ends queued a continue, for the chat bound to the turn and not the inherited key.
    assert [call['session_key'] for call in hooks['injected']] == ['agent:main:telegram:dm:1']
    assert hooks['injected'][0]['content'].startswith('Continue security scan ' + report['scan_id'])


ADVANCED_DELEGATION = ROOT.parent / 'advanced-delegation'


@pytest.mark.skipif(not hasattr(Backends, 'task_choices'), reason='this Hermes cannot list delegation routes')
@pytest.mark.skipif(not ADVANCED_DELEGATION.is_dir(), reason='needs the advanced-delegation plugin beside this one')
@pytest.mark.parametrize('isolation', MODES)
def test_routes_of_the_advanced_delegation_plugin_reach_the_form(tmp_path, isolation):
    home, repo = tmp_path.resolve() / 'home', tmp_path / 'repo'
    copy_plugin(ROOT, home)
    copy_plugin(ADVANCED_DELEGATION, home)
    (home / 'no-bundled-plugins').mkdir()
    repo.mkdir(); (repo / 'app.py').write_text('x = 1\n')
    private = {'api_key': 'route-key-for-this-test', 'base_url': 'https://route-host.invalid/v1'}
    (home / 'config.yaml').write_text(json.dumps({
        'plugins': {'enabled': ['hermes-security', 'advanced-delegation'], 'isolation': isolation},
        'delegation': {'backends': {
            'model_map': {'default': 'fast', 'options': [
                {'name': 'fast', 'description': 'Cheap', 'provider': 'openrouter', 'model': 'x/route-model', **private},
                {'name': 'deep', 'description': 'Careful', 'provider': 'openrouter', 'model': 'x/route-model'}]},
            'profile_routes': {'profiles': [{'name': 'reviewer', 'description': 'Reviews code'}]}}}}))
    run = subprocess.run([sys.executable, str(Path(__file__).with_name('routes_driver.py')), str(home), str(repo)],
                         cwd=tmp_path, env={**os.environ, 'HERMES_SECURITY_DEPENDENCY_CHECK': 'off'},
                         capture_output=True, text=True, timeout=240)
    assert run.returncode == 0, run.stderr[-4000:]
    raw = (home / 'report.json').read_text(encoding='utf-8')
    assert not any(value in raw for value in (*private.values(), 'route-key', 'route-host', 'route-model'))
    report = json.loads(raw)
    for backend, names, chosen, line in (('model_map', ['fast', 'deep'], 'deep', 'fast: Cheap'),
                                         ('profile_routes', ['reviewer'], 'reviewer', 'reviewer: Reviews code')):
        status, body = report[backend]['delegation']
        assert status == 200 and line in body.pop('help').splitlines()
        assert body == {'installed': True, 'backend': backend, 'available': True, 'default': None, 'not_loaded': False,
                        'choices': [{'name': name, 'description': '', 'detail': ''} for name in names]}
        status, scan = report[backend]['started']
        assert status == 200 and scan['options']['delegate'] == {'backend': backend, 'name': chosen}
        assert report[backend]['unknown'][0] == 400
    assert report['default']['delegation'][1]['choices'] == [] and report['default']['started'][0] == 400
    assert report['removed'][0] == 400
