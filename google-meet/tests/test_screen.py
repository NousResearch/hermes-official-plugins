import pytest

from google_meet_plugin.actions import screen
from google_meet_plugin.control import Refused


def test_only_a_playing_presentation_is_exported(meet_page, tmp_path):
    path = tmp_path / "slide.png"
    args = [str(path)]
    with pytest.raises(Refused):
        screen.run(meet_page, args, None)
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
        screen.run(meet_page, args, None)
    meet_page.locator("section").evaluate("el => el.setAttribute('aria-label','Presentation by Test')")
    data = screen.run(meet_page, args, None)
    assert screen.finish(data, args)["width"] == 640
    assert path.read_bytes().startswith(b"\x89PNG")
    with pytest.raises(FileExistsError):
        screen.finish(data, args)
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
}""", "screen")
    with pytest.raises(Refused):
        screen.run(meet_page, args, None)
