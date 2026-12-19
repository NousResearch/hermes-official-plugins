"""A run that names a Claude Code for the real-CLI session tests runs them on it.

evals/ci.sh names its pin in ``CLAUDE_CODE_BIN`` and says the session tests must run (``DIRECTSDK_TESTS_NEED_CLI=1``).
The conftest keeps the developer's own Claude Code and its settings out of the suite (main's #875); if it also took the
named pin away, every session test would skip and the run would still pass."""
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))


def test_the_named_claude_code_reaches_the_session_tests():
    if os.environ.get('DIRECTSDK_TESTS_NEED_CLI') != '1':
        pytest.skip('this run names no Claude Code for the session tests')
    import test_directsdk_session
    assert os.environ.get('CLAUDE_CODE_BIN'), 'the named Claude Code was taken out of the run'
    assert test_directsdk_session.CLAUDE == os.environ['CLAUDE_CODE_BIN']
