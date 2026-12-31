import shutil

import pytest

from google_meet_plugin.actions import screen_text
from google_meet_plugin.control import Refused


def test_ocr_language_cannot_add_flags():
    with pytest.raises(Refused):
        screen_text.run(None, ["--tessdata-dir"], None)


@pytest.mark.skipif(not shutil.which("tesseract"), reason="optional local OCR")
def test_ocr_reads_real_canvas_stream(meet_page):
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
    result = screen_text.finish(screen_text.run(meet_page, ["eng"], None), ["eng"])
    assert "427" in result["untrustedText"]
    assert "png" not in result


@pytest.mark.skipif(not shutil.which("tesseract"), reason="optional local OCR")
def test_labels_inside_chart_border_are_not_lost(meet_page):
    png = meet_page.evaluate("""() => {
        const c = document.createElement('canvas');
        c.width = 850; c.height = 460;
        const ctx = c.getContext('2d');
        ctx.fillStyle='white'; ctx.fillRect(0,0,850,460);
        ctx.lineWidth=4; ctx.strokeRect(20,20,810,385);
        ctx.font='bold 38px Arial'; ctx.fillStyle='black';
        ctx.fillText('268',160,90); ctx.fillText('735',590,90);
        ctx.fillStyle='#fab720'; ctx.fillRect(110,210,170,120);
        ctx.fillStyle='#2778a9'; ctx.fillRect(540,120,170,210);
        return c.toDataURL().split(',')[1];
    }""")
    text = screen_text.finish({"png": png}, ["eng"])["untrustedText"]
    assert "268" in text and "735" in text
