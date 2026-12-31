from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from google_meet_plugin.actions import screen_analysis
from google_meet_plugin.control import Refused


def test_analysis_requires_explicit_destination_and_sends_only_one_frame(meet_page):
    with pytest.raises(Refused):
        screen_analysis.run(None, ["Read this"], None)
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
    args = ["--send-to-openai", "What are the sales?"]
    result = screen_analysis.run(meet_page, args, None)
    client = Mock()
    client.responses.create.return_value = SimpleNamespace(status="completed", output_text="Synthetic answer")
    assert screen_analysis._ask(client, result["png"], args[1])["analysis"] == "Synthetic answer"
    req = client.responses.create.call_args.kwargs
    assert req["model"] == "gpt-6.3-astra" and req["store"] is False and "tools" not in req
    assert req["input"][0]["content"][1]["image_url"].startswith("data:image/png;base64,iVBOR")
    client.responses.create.return_value.status = "incomplete"
    with pytest.raises(Refused):
        screen_analysis._ask(client, result["png"], args[1])
