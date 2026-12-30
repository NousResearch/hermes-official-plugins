"""Runs in its own process: the start form's routes with the official advanced-delegation plugin installed.

usage: routes_driver.py <home> <repository>; writes report.json there.
"""
import json
import os
from pathlib import Path
import sys
import time

HOME, REPO = Path(sys.argv[1]), sys.argv[2]
os.environ.update(HERMES_HOME=str(HOME), HERMES_BUNDLED_PLUGINS=str(HOME / 'no-bundled-plugins'))

from starlette.testclient import TestClient  # noqa: E402

from hermes_cli import plugins, web_server  # noqa: E402


def main():
    plugins.discover_plugins(force=True)
    manager = plugins.get_plugin_manager()
    assert not manager.failed_loads(), manager.failed_loads()
    client, owner = TestClient(web_server.app), {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}

    def ask(path, body=None):
        reply = client.request('POST' if body else 'GET', '/api/plugins/hermes-security' + path, headers=owner, json=body)
        return [reply.status_code, reply.json()]

    def start(backend, name):
        return ask('/scans', {'path': REPO, 'dependency_check': False, 'delegate': {'backend': backend, 'name': name}})

    result = {}
    config = json.loads((HOME / 'config.yaml').read_text(encoding='utf-8'))
    for backend, name in (('model_map', 'deep'), ('profile_routes', 'reviewer'), ('default', 'deep')):
        config['delegation']['backend'] = backend
        (HOME / 'config.yaml').write_text(json.dumps(config), encoding='utf-8')
        result[backend] = {'delegation': ask('/delegation'), 'started': start(backend, name), 'unknown': start(backend, 'nope')}
    config['delegation'].update(backend='model_map')
    config['delegation']['backends']['model_map']['options'].pop()   # the user removes "deep"
    (HOME / 'config.yaml').write_text(json.dumps(config), encoding='utf-8')
    result['removed'] = start('model_map', 'deep')
    time.sleep(0.5)   # let the routes' background inventory finish before the hosts stop
    manager.unload()
    return result


if __name__ == '__main__':
    report = main()
    (HOME / 'report.json').write_text(json.dumps(report), encoding='utf-8')
