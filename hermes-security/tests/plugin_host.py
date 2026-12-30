"""The plugin's SDK declarations, driven offline against one scan service."""
import json
from unittest import mock

from hermes_sdk.testing import FakeServices, TestHost
from hermes_sdk.tools import ArgumentError

from hermes_security import plugin as declarations


def tool_handler(service, name, session_id=''):
    """Call a declared tool with *service* as its store; a refused call returns what Hermes gives the model."""
    def call(args):
        with mock.patch.object(declarations, 'get_service', lambda services: service), \
                TestHost(declarations.plugin, services=FakeServices(session_id=session_id)) as host:
            try:
                return host.call_tool(name, args)
            except ArgumentError as refusal:
                return json.dumps({'error': f'{refusal} The tool was NOT invoked.', 'error_type': 'invalid_arguments'})
    return call


def refused(raw):
    body = json.loads(raw)
    return set(body) == {'error', 'error_type'} and body['error_type'] == 'invalid_arguments'
