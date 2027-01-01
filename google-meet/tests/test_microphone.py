import pytest
from types import SimpleNamespace
from unittest.mock import Mock

from google_meet_plugin.actions import microphone
from google_meet_plugin.control import Refused


def test_microphone_guard_and_confirmation(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(realtime=False, headed=True),
                          state=SimpleNamespace(realtime_ready=False, set=Mock()))
    meet_page.set_content("""<button onclick="this.textContent=this.textContent.includes('off')?
        'Turn on microphone' : 'Turn off microphone'">Turn off microphone (Ctrl + A)</button>""")
    assert microphone.run(meet_page, ["off"], ctx)["changed"]
    assert not microphone.run(meet_page, ["off"], ctx)["changed"]
    with pytest.raises(Refused):
        microphone.run(meet_page, ["on"], ctx)
    ctx.cfg.realtime = ctx.state.realtime_ready = True
    assert microphone.run(meet_page, ["on"], ctx)["changed"]
    ctx.state.set.assert_called_with(mic_state="unmuted")
