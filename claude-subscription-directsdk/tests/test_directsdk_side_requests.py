"""Core allows text-only side requests (next-prompt suggestions, ``ctx.side_question``) on this route.

Core refuses them on an external process that may run tools itself. Claude Code is always launched with
``--tools ''`` here (the fake CLI in ``test_directsdk.py`` asserts it), so the profile declares that it runs none.
"""
from types import SimpleNamespace

import pytest

from conftest import PLUGIN_NAME


def test_the_profile_declares_it_runs_no_tools_of_its_own(profile):
    assert getattr(profile, "process_runs_own_tools", True) is False


def test_core_does_not_refuse_side_requests(profile):
    from agent.side_question_request import _agent_provider_refusal
    from providers.base import ProviderProfile

    if not hasattr(ProviderProfile, "process_runs_own_tools"):
        pytest.skip("this Hermes core predates process_runs_own_tools")
    agent = SimpleNamespace(provider=PLUGIN_NAME, base_url=profile.base_url, api_mode=profile.api_mode, client=None)
    assert _agent_provider_refusal(agent) is None
