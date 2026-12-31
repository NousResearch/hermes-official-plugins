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


def test_current_meet_tile_requires_presentation_controls_in_the_same_tile(meet_page):
    from google_meet_plugin.actions._video import frame

    meet_page.set_content("""
        <div data-tile-media-id="left" data-participant-id="p1">
          <video muted></video>
          <button aria-label="Mute Demo's presentation"></button>
        </div>
        <div data-tile-media-id="right" data-participant-id="p2">
          <button aria-label="Zoom in"></button>
        </div>""")
    meet_page.locator("video").evaluate("""async video => {
        const canvas = document.createElement('canvas');
        video.srcObject = canvas.captureStream();
        canvas.getContext('2d').fillRect(0,0,10,10);
        await video.play();
    }""")
    with pytest.raises(Refused):
        frame(meet_page)
    # Uncertain presentation markers must not leak into a camera request either.
    with pytest.raises(Refused):
        frame(meet_page, "p1")
    meet_page.locator("video").evaluate("""v => v.after(document.querySelector('[aria-label="Zoom in"]'))""")
    assert frame(meet_page)["width"] == 300
    with pytest.raises(Refused):
        frame(meet_page, "p1")
    meet_page.locator("button").first.evaluate("b => b.setAttribute('aria-label','Mute Demo')")
    with pytest.raises(Refused):
        frame(meet_page)
