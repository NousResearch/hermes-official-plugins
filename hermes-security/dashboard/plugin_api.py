"""Host-authenticated, profile-local workbench API with explicit user consent.

Hermes imports this file standalone, calls ``dashboard_backend.build_router`` once and
serves the routes under /api/plugins/hermes-security for every profile that enables the plugin.
Load only our sibling package by path; never depend on cwd or mutate sys.path.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
from pathlib import Path
import string
import sys
import threading
import logging
import traceback
import uuid
from typing import TYPE_CHECKING

from fastapi import APIRouter, Body, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

if TYPE_CHECKING:
    from hermes_sdk.services import DashboardServices

_PACKAGE_PATH = Path(__file__).resolve().parents[1] / 'hermes_security'
# Unique per import: Hermes imports this file again when the plugin is updated while it runs, and a name
# that was already in sys.modules would bind the new routes to the previous version's code. That version
# keeps its own modules, which its running requests and background threads may still use.
_PACKAGE_NAME = '_hermes_security_dashboard_' + uuid.uuid4().hex[:16]


def _import_package():
    """Everything the routes use, imported now: after an update the files on disk are another version's."""
    spec = importlib.util.spec_from_file_location(_PACKAGE_NAME, _PACKAGE_PATH / '__init__.py', submodule_search_locations=[str(_PACKAGE_PATH)])
    if spec is None or spec.loader is None:
        raise ImportError('Security package unavailable')
    package = importlib.util.module_from_spec(spec)
    sys.modules[_PACKAGE_NAME] = package
    try:
        spec.loader.exec_module(package)
        return [importlib.import_module(name, _PACKAGE_NAME)
                for name in ('.service', '.config', '.errors', '.target', '.commands', '.target.clone',
                             *(('._win32', '._winproc') if sys.platform == 'win32' else ()))]
    except BaseException:
        for name in list(sys.modules):
            if name == _PACKAGE_NAME or name.startswith(_PACKAGE_NAME + '.'):
                sys.modules.pop(name, None)
        raise


_service, _config, _errors, _target, _commands, _clone, *_ = _import_package()
SecurityService = _service.SecurityService
resolve_data_dir = _config.resolve_data_dir
SecurityError, ValidationError, TargetRefused = _errors.SecurityError, _errors.ValidationError, _errors.TargetRefused
redact_secrets = _target.redact_secrets
CloneError = _clone.CloneError

# Set by build_router. Its ``services`` belong to the profile of the current request.
_dashboard: DashboardServices | None = None
_services = {}
_services_lock = threading.Lock()
_log = logging.getLogger('hermes_security.dashboard')
MAX_JSON_BYTES = 2 * 1024 * 1024
_ERRORS = {
    'invalid_input': (400, 'Invalid request.'),
    'not_found': (404, 'Requested record was not found.'),
    'conflict': (409, 'The current record state does not permit this action.'),
    'sealed': (409, 'This scan is sealed.'),
    'policy_denied': (403, 'This action is not authorized by the safety policy.'),
}
# A folder the plugin refuses (the home directory, the filesystem root, one that is not there) is a
# fixable request. Other target errors (Git unable to run, an unreadable tree) stay server faults.
_REFUSED_TARGET = (400, 'The selected folder cannot be scanned.')


def _host():
    if _dashboard is None:
        raise RuntimeError('The dashboard routes are not mounted')
    return _dashboard.services


def get_service():
    """Resolve on every request: a cached service must not cross profile homes."""
    host = _host()
    directory = resolve_data_dir(host).resolve()
    with _services_lock:
        if directory not in _services:
            _services[directory] = SecurityService(directory, profile=host.profile)
        return _services[directory]


def _redacted(text):
    result = redact_secrets(text)
    return result[0] if isinstance(result, tuple) else result


def _redacted_traceback():
    """The current exception's traceback with secrets masked: messages can quote target text."""
    return _redacted(traceback.format_exc())


def _error(code):
    status, message = _ERRORS.get(code, (500, 'Security service request failed.'))
    return JSONResponse({'error': {'code': code if code in _ERRORS else 'internal_error', 'message': message}}, status_code=status)


class SecurityRoute(APIRoute):
    """Bound JSON and sanitize errors without modifying the host's handlers."""
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request):
            try:
                if request.method == 'POST':
                    body = bytearray()
                    async for chunk in request.stream():
                        body.extend(chunk)
                        if len(body) > MAX_JSON_BYTES:
                            return _error('invalid_input')
                    request._body = bytes(body)
                response = await handler(request)
                if response.media_type == 'application/json' and len(response.body) > MAX_JSON_BYTES:
                    _log.error('%s %s: response of %d bytes exceeds the %d byte cap', request.method,
                               request.url.path, len(response.body), MAX_JSON_BYTES)
                    return _error('internal_error')
                return response
            except RequestValidationError:
                return _error('invalid_input')
            except TargetRefused as exc:
                # The client gets the 4xx; the fixed-string reason goes to the gateway log.
                _log.info('%s %s refused its target: %s', request.method, request.url.path, str(exc))
                status, message = _REFUSED_TARGET
                return JSONResponse({'error': {'code': exc.code, 'message': message}}, status_code=status)
            except SecurityError as exc:
                if exc.code not in _ERRORS:
                    # Our messages are fixed strings; a traceback or the cause's text would quote paths.
                    cause = exc.__cause__ or exc.__context__
                    _log.error('%s %s failed: %s: %s%s', request.method, request.url.path, type(exc).__name__,
                               _redacted(str(exc)), f' (caused by {type(cause).__name__})' if cause else '')
                return _error(exc.code)
            except Exception:
                # The client only sees a generic message; the gateway log keeps the cause.
                _log.error('%s %s failed:\n%s', request.method, request.url.path, _redacted_traceback())
                return _error('internal_error')
        return safe_handler


_routes = APIRouter(route_class=SecurityRoute)


def _broadcast(event, payload):
    try:
        _host().events.emit(event, payload)
    except Exception:
        pass  # Optional delivery must never roll back an accepted action.


@_routes.get('/health')
def health():
    return {'ok': True, 'plugin': 'hermes-security'}


@_routes.get('/summary')
def summary():
    return get_service().summary()


@_routes.get('/scans')
def scans(q: str | None = None, status: str | None = None, mode: str | None = None, repo: str | None = None,
          limit: int = Query(50, ge=0, le=100), offset: int = Query(0, ge=0)):
    return get_service().workbench_scans(q=q, status=status, mode=mode, repo_key=repo, limit=limit, offset=offset)


def _delegation_info():
    """The routes a scan's reviewers can be given, as the model is offered them, for the start form.

    ``not_loaded``: the profile uses a routes backend that no loaded plugin provides. Hermes before
    ``task_choices`` cannot say what the routes are, so it offers none and reports nothing.
    """
    backends = _host().backends
    params = SecurityService.DELEGATE_PARAMS
    backend = backends.selected('delegation')
    known = {b.name: b for b in backends.list('delegation')}
    if backend in params and backend not in known:
        # On a profile this process has not served yet, the first listing loads its plugins but still misses them.
        known = {b.name: b for b in backends.list('delegation')}
    offered = backend in params and hasattr(backends, 'task_choices')
    field = next((c for c in backends.task_choices() if c.parameter == params[backend][0]), None) if offered else None
    # ``detail`` and ``default`` stay empty: Hermes never tells a plugin another plugin's settings.
    return {'installed': any(name in known for name in params), 'backend': backend,
            'available': backend in known and known[backend].available,
            'choices': [{'name': name, 'description': '', 'detail': ''} for name in field.values] if field else [],
            'default': None, 'help': field.description if field else '',
            'not_loaded': offered and backend not in known}


@_routes.get('/delegation')
def delegation():
    return _delegation_info()


@_routes.get('/owner')
def owner():
    """The Hermes profile whose plugin store holds these scans: the agent that runs and fixes them.
    Chats are created on this profile explicitly; an omitted profile lands on the socket's launch profile."""
    return {'profile': get_service().profile}


@_routes.post('/scans')
def start_scan(body: dict = Body(...)):
    service = get_service()
    opts = dict(body)
    if opts.get('delegate') is not None:
        # Only a route offered right now may reach the agent; it can be gone since the form loaded.
        info, chosen = _delegation_info(), opts['delegate']
        if (not isinstance(chosen, dict) or not info['installed'] or chosen.get('backend') != info['backend'] or
                chosen.get('name') not in {c['name'] for c in info['choices']}):
            raise ValidationError('unknown subagent route')
    if 'safetyLevel' in opts:
        if 'safety_level' in opts:
            raise ValidationError('ambiguous safety level')
        opts['safety_level'] = opts.pop('safetyLevel')
    if {'user_authorized', 'authorization_source'} & opts.keys():
        raise ValidationError('authority fields are not request options')
    opts.pop('confirm', None)  # legacy clients; the "run tests" checkbox is the consent
    authorize = opts.get('allow_tests') is True or opts.get('allowLocalValidation') is True
    created = service.start_scan(**opts, user_authorized=authorize,
                                 authorization_source='dashboard' if authorize else None, background=True)
    result = service.get_scan(created['scanId'])
    _broadcast('scan.updated', {'scanId': created['scanId']})
    return result


def _consent_error():
    return JSONResponse({'error': {'code': 'invalid_input', 'message': 'Please confirm this action for the selected scan.'}}, status_code=400)


def _level_error(level):
    return JSONResponse({'error': {'code': 'policy_denied', 'message': 'This action requires a scan created for ' + ('testing on this computer.' if level == 'local-safe' else 'testing a running app.')}}, status_code=403)


@_routes.get('/scans/{scan_id}/grants')
def grants(scan_id: str):
    return get_service().list_grants(scan_id)


@_routes.post('/scans/{scan_id}/authorize-validation')
def authorize_validation(scan_id: str, body: dict = Body(...)):
    if body.get('confirm') != scan_id:
        return _consent_error()
    service = get_service()
    if set(body) - {'confirm', 'origin', 'minutes', 'maxRequests'}:
        raise ValidationError('unknown authorization option')
    minutes, cap = body.get('minutes', 60), body.get('maxRequests', 200)
    if type(minutes) is not int or not 1 <= minutes <= 240 or type(cap) is not int or not 1 <= cap <= 200:
        raise ValidationError('invalid grant limits')
    # Share CLI origin syntax: do not silently discard paths or credentials.
    try:
        origin = _commands._origin(body.get('origin'))
    except (ValueError, TypeError, AttributeError, _commands.argparse.ArgumentTypeError):
        raise ValidationError('invalid origin') from None
    grant = service.mint_grant(scan_id, origins=[origin], actions=['http-probe'],
                              expires_in_s=minutes * 60, max_requests=cap, created_by='dashboard')
    _broadcast('scan.updated', {'scanId': scan_id})
    return service.store.get_grant(grant['grantId'])


@_routes.post('/scans/{scan_id}/grants/{grant_id}/revoke')
def revoke_grant(scan_id: str, grant_id: str, body: dict = Body(...)):
    if body.get('confirm') != scan_id:
        return _consent_error()
    if set(body) != {'confirm'}:
        raise ValidationError('invalid revoke options')
    service = get_service()
    if service.store.get_grant(grant_id)['scanId'] != scan_id:
        raise ValidationError('grant does not belong to this scan')
    service.revoke_grant(grant_id)
    _broadcast('scan.updated', {'scanId': scan_id})
    return service.store.get_grant(grant_id)


@_routes.post('/scans/{scan_id}/run-validation')
def run_validation(scan_id: str, body: dict = Body(...)):
    if body.get('confirm') != scan_id:
        return _consent_error()
    service = get_service()
    if service.get_scan(scan_id)['safety_level'] == 'static':
        return _level_error('local-safe')
    plans = body.get('plans')
    if (set(body) != {'confirm', 'plans'} or not isinstance(plans, list) or not plans or
            any(not isinstance(p, dict) or p.get('kind') != 'local-command' or p.get('level') != 'local-safe' for p in plans)):
        raise ValidationError('requires local-command plans at local-safe level')
    result = service.record_validations(scan_id, plans=plans, user_authorized=True, authorization_source='dashboard')
    recorded = {r['receiptId']: r for r in service.store.validations(scan_id)}
    _broadcast('scan.updated', {'scanId': scan_id})
    return {'scanId': scan_id, 'receipts': [recorded[r['receiptId']] for r in result['receipts']]}


@_routes.get('/scans/{scan_id}')
def scan(scan_id: str, section: str | None = None,
         limit: int = Query(50, ge=0, le=100), offset: int = Query(0, ge=0)):
    return get_service().get_scan(scan_id, section=section, limit=limit, offset=offset)


@_routes.post('/scans/{scan_id}/cancel')
def cancel(scan_id: str):
    service = get_service()
    service.cancel(scan_id)
    result = service.get_scan(scan_id)
    _broadcast('scan.updated', {'scanId': scan_id})
    return result


@_routes.post('/scans/{scan_id}/resume')
def resume(scan_id: str):
    service = get_service()
    service.resume(scan_id)
    result = service.get_scan(scan_id)
    _broadcast('scan.updated', {'scanId': scan_id})
    return result


@_routes.post('/scans/{scan_id}/delete')
def delete_scan(scan_id: str, body: dict = Body(...)):
    if body.get('confirm') != scan_id or set(body) != {'confirm'}:
        return _consent_error()
    result = get_service().delete_scan(scan_id)
    _broadcast('scan.updated', {'scanId': scan_id})
    return result


@_routes.post('/scans/bulk-delete')
def bulk_delete_scans(body: dict = Body(...)):
    """Delete several scans, each through the single-delete path.

    ``confirm`` must be the number of ids sent: the caller states how many scans it is
    deleting, the same way a single delete states the id it deletes. A scan that is
    running, or whose lease is held, is reported back instead of stopping the batch.
    """
    if set(body) - {'scanIds', 'confirm'} or not isinstance(body.get('scanIds'), list):
        raise ValidationError('invalid bulk delete body')
    scan_ids = body['scanIds']
    if not scan_ids or body.get('confirm') != len(scan_ids):
        return JSONResponse({'error': {'code': 'invalid_input', 'message': 'Confirm how many scans this deletes.'}}, status_code=400)
    result = get_service().delete_scans(scan_ids)
    for row in result['deleted']:
        _broadcast('scan.updated', {'scanId': row['scanId']})
    return result


@_routes.post('/clone')
def clone(body: dict = Body(...)):
    """Clone a repository URL into the profile (or update an earlier clone) for scanning."""
    if set(body) != {'url'}:
        raise ValidationError('url is required')
    try:
        return get_service().clone_repository(body['url'])
    except CloneError as exc:
        # Our own messages, with credentials stripped: show them so the user can fix the URL or access.
        return JSONResponse({'error': {'code': 'clone_failed', 'message': str(exc)}}, status_code=400)


@_routes.get('/clones')
def clones():
    return get_service().list_clones()


@_routes.post('/scans/{scan_id}/session')
def link_session(scan_id: str, body: dict = Body(...)):
    if set(body) - {'sessionId', 'storedSessionId'} or not isinstance(body.get('sessionId'), str):
        raise ValidationError('sessionId is required')
    result = get_service().link_session(scan_id, body['sessionId'], body.get('storedSessionId'))
    _broadcast('scan.updated', {'scanId': scan_id})
    return result


@_routes.get('/folders')
def folders(path: str = Query(..., min_length=1, max_length=4096)):
    """Top-level folders of a repository, for the "Scan area" picker."""
    root = Path(path).expanduser()
    if not root.is_dir():
        raise ValidationError('folder not found')
    skip = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'dist', 'build', 'target', '.next'}
    try:
        names = sorted(p.name for p in root.iterdir()
                       if p.is_dir() and not p.is_symlink() and p.name not in skip and not p.name.startswith('.'))
    except OSError:
        raise ValidationError('folder cannot be read') from None
    return {'root': str(root.resolve()), 'items': names[:500]}


@_routes.get('/browse')
def browse(path: str | None = Query(None, min_length=1, max_length=4096)):
    """Subfolders of one folder on the gateway's machine, for the repository picker."""
    root = Path(path).expanduser() if path else Path.home()
    if not root.is_dir():
        raise ValidationError('folder not found')
    root = root.resolve()
    items = []
    try:
        for p in root.iterdir():
            try:
                if p.name.startswith('.') or not p.is_dir():
                    continue
                items.append({'name': p.name, 'path': str(p), 'repo': (p / '.git').exists()})
            except OSError:
                continue
    except OSError:
        raise ValidationError('folder cannot be read') from None
    items.sort(key=lambda item: item['name'].lower())
    if os.name == 'nt':
        roots = os.listdrives() if hasattr(os, 'listdrives') else [d + ':\\' for d in string.ascii_uppercase if os.path.isdir(d + ':\\')]
    else:
        roots = ['/']
    return {'path': str(root), 'parent': str(root.parent) if root.parent != root else None,
            'home': str(Path.home()), 'repo': (root / '.git').exists(), 'roots': roots,
            'items': items[:1000], 'truncated': len(items) > 1000}


@_routes.get('/scans/{scan_id}/activity')
def activity(scan_id: str, after_id: int = Query(0, ge=0), limit: int = Query(200, ge=0, le=500)):
    return get_service().activity(scan_id, after_id=after_id, limit=limit)


@_routes.get('/scans/{scan_id}/coverage')
def coverage(scan_id: str):
    return get_service().coverage_view(scan_id)


@_routes.get('/findings')
def findings(q: str | None = None, status: str | None = None, severity: str | None = None,
             evidenceState: str | None = None, validationLevel: str | None = None,
             repo: str | None = None, folder: str | None = None, owasp: str | None = None,
             chained: bool | None = None, limit: int = Query(50, ge=0, le=100), offset: int = Query(0, ge=0)):
    return get_service().workbench_findings(q=q, triage=status, severity=severity,
        evidence_state=evidenceState, validation_level=validationLevel, repo_key=repo, folder=folder,
        owasp=owasp, chained=chained, limit=limit, offset=offset)


@_routes.post('/findings/bulk-triage')
def bulk_triage(body: dict = Body(...)):
    """One triage state and note for several findings, applied as separate writes.

    Declared before ``/findings/{finding_id}`` so the literal path always wins. Every
    changed finding is broadcast individually, exactly like a single triage.
    """
    if set(body) - {'findingIds', 'state', 'note'} or 'state' not in body:
        raise ValidationError('invalid bulk triage body')
    result = get_service().triage_many(body.get('findingIds'), body['state'], body.get('note'))
    for finding_id in result['updated']:
        _broadcast('finding.updated', {'findingId': finding_id})
    return result


@_routes.get('/finding-folders')
def finding_folders(repo: str | None = None):
    return get_service().finding_folders(repo_key=repo)


@_routes.get('/findings/{finding_id}')
def finding(finding_id: str):
    return get_service().get_finding(finding_id)


@_routes.post('/findings/{finding_id}/triage')
def triage(finding_id: str, body: dict = Body(...)):
    if set(body) - {'state', 'note'} or 'state' not in body:
        raise ValidationError('invalid triage body')
    service = get_service()
    service.triage(finding_id, body['state'], body.get('note'))
    result = service.get_finding(finding_id)
    _broadcast('finding.updated', {'findingId': finding_id})
    return result


@_routes.get('/findings/{finding_id}/patch')
def patch(finding_id: str):
    return get_service().patch_preview(finding_id)


@_routes.get('/repositories')
def repositories(limit: int = Query(50, ge=0, le=100), offset: int = Query(0, ge=0)):
    return get_service().list_repositories(limit=limit, offset=offset)


@_routes.get('/exports/{scan_id}/{format}')
def export(scan_id: str, format: str, download: bool = False):
    if format not in {'md', 'sarif', 'json', 'csv'}:
        raise ValidationError('unsupported export format')
    result = get_service().export(scan_id, format)
    if not download:
        # The desktop SDK transport JSON-parses every body, so Markdown/CSV need an envelope.
        return result
    return Response(result['content'], media_type=result['contentType'],
                    headers={'Content-Disposition': 'attachment; filename="' + result['filename'] + '"'})


class Dashboard:
    """Hermes builds the routes once per import of this file."""

    def build_router(self, services: DashboardServices) -> APIRouter:
        global _dashboard
        _dashboard = services
        return _routes


dashboard_backend = Dashboard()
