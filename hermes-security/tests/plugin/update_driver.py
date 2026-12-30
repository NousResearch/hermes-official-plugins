"""Runs in its own process: replace the installed plugin while its dashboard routes are being served.

usage: update_driver.py <home> <repository> <version directory>...; writes report.json there.
The plugin installed in <home> is the first version; each directory then replaces it in place.
"""
import json
import os
from pathlib import Path
import sys
import time

HOME, REPO, VERSIONS = Path(sys.argv[1]), sys.argv[2], [Path(arg) for arg in sys.argv[3:]]
PLUGIN = HOME / 'plugins' / 'hermes-security'
os.environ.update(HERMES_HOME=str(HOME), HERMES_BUNDLED_PLUGINS=str(HOME / 'no-bundled-plugins'))

from starlette.testclient import TestClient  # noqa: E402

from hermes_cli import plugins, web_server  # noqa: E402
from hermes_cli.web_server_plugin_remount import remount_updated_plugin_apis  # noqa: E402


def replace_plugin(version):
    """Write another version's files over the installed ones: Windows cannot replace a directory in use."""
    wanted = {path.relative_to(version) for path in version.rglob('*') if path.is_file()}
    for path in [path for path in PLUGIN.rglob('*') if path.is_file()]:
        if '__pycache__' not in path.parts and path.relative_to(PLUGIN) not in wanted:
            path.unlink()
    for name in wanted:
        body, target = (version / name).read_bytes(), PLUGIN / name
        if not target.is_file() or target.read_bytes() != body:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)


def main():
    manager = plugins.get_plugin_manager()
    manager.discover_and_load(force=True)
    assert not manager.failed_loads(), manager.failed_loads()
    client = TestClient(web_server.app, raise_server_exceptions=False)
    owner = {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}

    def ask(path, body=None):
        reply = client.request('POST' if body else 'GET', '/api/plugins/hermes-security' + path, headers=owner, json=body)
        return [reply.status_code, reply.json()]

    def answers():
        return {route: ask('/' + route) for route in ('owner', 'summary', 'scans')}

    scan_id = ask('/scans', {'path': REPO, 'dependency_check': False})[1]['scanId']
    time.sleep(0.5)   # let the route's background inventory finish
    report = {'scan_id': scan_id, 'first': answers(), 'updates': []}
    for version in VERSIONS:
        replace_plugin(version)
        manager.discover_and_load(force=True)
        report['updates'].append({'remount': remount_updated_plugin_apis(), **answers()})
    # Asked only now: the routes behind these two are the first to need their modules.
    report['grant'] = ask(f'/scans/{scan_id}/authorize-validation', {'confirm': scan_id, 'origin': 'not an origin'})
    report['clone'] = ask('/clone', {'url': 'not a repository'})
    report['packages'] = list({name.split('.')[0] for name in list(sys.modules) if name.startswith('_hermes_security_dashboard_')})
    manager.unload()
    return report


if __name__ == '__main__':
    result = main()
    (HOME / 'report.json').write_text(json.dumps(result), encoding='utf-8')
