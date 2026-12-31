import pytest

from google_meet_plugin.actions import camera_frame
from google_meet_plugin.control import Refused


def test_exact_camera_and_stopped_track(meet_page, tmp_path):
    path = str(tmp_path / "camera.png")
    meet_page.evaluate("""async (kind) => {
    const c = document.createElement('canvas');
    c.width=640; c.height=360;
    const ctx=c.getContext('2d');
    const tile=document.createElement('section');
    tile.dataset.participantId='p1';
    if (kind==='screen') tile.setAttribute('aria-label','Presentation by Test');
    const video = document.createElement('video');
    video.muted=true; tile.append(video); document.body.append(tile);
    video.srcObject = c.captureStream(10);
    ctx.fillStyle='white'; ctx.fillRect(0,0,640,360);
    ctx.fillStyle='black'; ctx.font='bold 64px Arial'; ctx.fillText('SALES 427',60,175);
    await video.play();
}""", "camera")
    with pytest.raises(Refused):
        camera_frame.run(meet_page, ["missing", path], None)
    args = ["p1", path]
    data = camera_frame.run(meet_page, args, None)
    assert camera_frame.finish(data, args)["height"] == 360
    meet_page.locator("video").evaluate("el => el.pause()")
    with pytest.raises(Refused):
        camera_frame.run(meet_page, args, None)
