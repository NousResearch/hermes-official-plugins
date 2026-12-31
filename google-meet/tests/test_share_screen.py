from types import SimpleNamespace

import pytest

from google_meet_plugin.actions import share_screen
from google_meet_plugin.control import Refused


def test_picker_request_is_not_confirmation(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=False))
    meet_page.set_content("""<button onclick="document.title='picker'">Share screen</button>""")
    with pytest.raises(Refused):
        share_screen.run(meet_page, ["start"], ctx)
    ctx.cfg.headed = True
    assert share_screen.run(meet_page, ["start"], ctx)["state"] == "requested"
    assert meet_page.title() == "picker"
    assert share_screen.run(meet_page, ["status"], ctx)["state"] == "not confirmed"
    meet_page.set_content("""<button onclick="this.textContent='Share screen'">Stop presenting</button>""")
    assert share_screen.run(meet_page, ["status"], ctx)["state"] == "presenting"
    assert share_screen.run(meet_page, ["stop"], ctx)["state"] == "not presenting"


def test_presentation_menu_is_positive_and_exact_stop_is_confirmed(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=True))
    meet_page.set_content("""
      <button id="presenting">You are presenting</button>
      <div role="menu" hidden><button role="menuitem" id="stop">Stop presenting</button></div>
      <button id="start" hidden>Present now</button>
      <script>
        document.querySelector('#presenting').onclick = () => {
          document.querySelector('[role=menu]').hidden = false;
        };
        document.querySelector('#stop').onclick = () => {
          document.querySelector('[role=menu]').hidden = true;
          document.querySelector('#presenting').hidden = true;
          document.querySelector('#start').hidden = false;
        };
      </script>
    """)

    assert share_screen.run(meet_page, ["status"], ctx) == {"ok": True, "state": "presenting"}
    assert share_screen.run(meet_page, ["stop"], ctx) == {"ok": True, "state": "not presenting"}
    assert meet_page.get_by_role("button", name="Present now", exact=True).is_visible()


def test_presentation_button_without_exact_stop_menu_refuses(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=True))
    meet_page.set_content('<button>You are presenting</button>')

    with pytest.raises(Refused, match="exact visible Stop presenting"):
        share_screen.run(meet_page, ["stop"], ctx)


@pytest.mark.parametrize("allowed", ["share-screen", "share-tab"])
def test_share_opt_in_removes_fake_ui_bypass_but_keeps_fake_devices(allowed):
    from types import SimpleNamespace
    from google_meet_plugin.meet_bot import _chrome_launch_args

    args = _chrome_launch_args(SimpleNamespace(allow=(allowed,)), realtime_enabled=False)

    assert "--use-fake-ui-for-media-stream" not in args
    assert "--use-fake-device-for-media-stream" in args


def test_nonsharing_transcribe_keeps_fake_media_defaults():
    from types import SimpleNamespace
    from google_meet_plugin.meet_bot import _chrome_launch_args

    args = _chrome_launch_args(SimpleNamespace(allow=()), realtime_enabled=False)

    assert "--use-fake-ui-for-media-stream" in args
    assert "--use-fake-device-for-media-stream" in args


def test_sharing_realtime_keeps_real_audio_bridge_without_fake_devices():
    from types import SimpleNamespace
    from google_meet_plugin.meet_bot import _chrome_launch_args

    args = _chrome_launch_args(SimpleNamespace(allow=("share-screen",)), realtime_enabled=True)

    assert "--use-fake-ui-for-media-stream" not in args
    assert "--use-fake-device-for-media-stream" not in args


def test_picker_rejection_is_reported_instead_of_a_requested_state(meet_page):
    ctx = SimpleNamespace(cfg=SimpleNamespace(headed=True))
    meet_page.set_content("""<button onclick="document.querySelector('h2').hidden=false">Share screen</button>
        <h2 hidden>Can't share your screen</h2>""")
    with pytest.raises(Refused, match="rejected"):
        share_screen.run(meet_page, ["start"], ctx)
