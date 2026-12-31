import pytest
from types import SimpleNamespace
from unittest.mock import Mock

from google_meet_plugin.actions import camera
from google_meet_plugin.control import Refused


def test_camera_guard_and_confirmation(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(realtime=False, headed=True),
                          state=SimpleNamespace(realtime_ready=False, set=Mock()))
    meet_page.set_content("""<button onclick="this.textContent=this.textContent.includes('off')?
        'Turn on camera' : 'Turn off camera'">Turn off camera (Ctrl + A)</button>""")
    assert camera.run(meet_page, ["off"], ctx)["changed"]
    assert not camera.run(meet_page, ["off"], ctx)["changed"]
    with pytest.raises(Refused):
        camera.run(meet_page, ["on"], ctx)
    ctx.cfg.realtime = ctx.state.realtime_ready = True
    assert camera.run(meet_page, ["on"], ctx)["changed"]
    ctx.cfg.headed = False
    with pytest.raises(Refused):
        camera.run(meet_page, ["on"], ctx)


def test_camera_for_opted_in_live_voice_uses_the_ready_worker(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(realtime=False, headed=True),
                          state=SimpleNamespace(realtime_ready=True, live_audio=True))
    meet_page.set_content("""<button onclick="this.textContent='Turn off camera'">Turn on camera</button>""")
    assert camera.run(meet_page, ["on"], ctx)["changed"]
    ctx.state.realtime_ready = False
    with pytest.raises(Refused):
        camera.run(meet_page, ["on"], ctx)
