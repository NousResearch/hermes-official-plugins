"""Read a single tagged, rendered video. Never return a screenshot of the page."""

import base64
import os

from ..control import Refused

_FRAME = r"""(videos, participant) => {
    const selected = videos.filter(v => {
        const tile = v.closest('[data-participant-id]');
        const presentation = v.closest('[data-is-presentation="true"], [data-presentation-id], ' +
              '[aria-label^="Presentation by " i], [aria-label$=" is presenting" i], ' +
              '[aria-label="Shared screen" i]') || tile?.querySelector('[aria-label="Presentation" i]');
        // Current Meet places the zoom and presentation controls beside the video.
        // A partial match must not turn a share into a camera frame or vice versa.
        const zoom = tile?.querySelector('[aria-label="Zoom in" i], [aria-label="Zoom out" i]');
        const controls = tile && [...tile.querySelectorAll('[aria-label]')].some(el =>
            /^(?:Mute .+['’]s presentation|(?:Unpin|Pin) .+['’]s presentation (?:from|to) your main screen)$/i
                .test(el.getAttribute('aria-label')));
        if (participant === null) return Boolean(presentation || (controls && zoom));
        return !presentation && !controls && !zoom && tile?.dataset.participantId === participant;
    });
    if (selected.length !== 1) return null;
    const v = selected[0];
    if (!v.videoWidth || !v.videoHeight || v.readyState < 2 || v.paused || v.ended) return null;
    const c = document.createElement('canvas');
    const scale = Math.min(1, 1600/v.videoWidth, 900/v.videoHeight);
    c.width = Math.round(v.videoWidth * scale);
    c.height = Math.round(v.videoHeight * scale);
    c.getContext('2d').drawImage(v, 0, 0, c.width, c.height);
    return {ok:true, png:c.toDataURL('image/png').split(',')[1], width:c.width, height:c.height};
}"""


def frame(page, participant=None):
    result = page.locator("video:visible").evaluate_all(_FRAME, participant)
    if not result:
        raise Refused("No unique playing video for this source. Check visibility and permissions.")
    return result


def save(result, path):
    data = base64.b64decode(result["png"], validate=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
    return {"ok": True, "path": path, "width": result["width"], "height": result["height"]}
