"""participants   List rendered Meet participant rows. Never use display names for authorization."""

import re


def run(page, words, ctx):
    if words:
        return {"ok": False, "error": "participants takes no arguments"}
    button = page.get_by_role("button", name=re.compile(r"^(Show everyone|People|Participants)\b", re.I))
    pane = page.get_by_role("list", name="Participants", exact=True)
    opened = False
    if button.count() == 1 and not pane.is_visible():
        button.click(timeout=1800)
        opened = True
    try:
        rows = page.locator("[data-participant-id]:visible")
        rows.first.wait_for(state="visible", timeout=1800)
        if opened:
            pane.wait_for(state="visible", timeout=2000)
        participants = rows.evaluate_all("""rows => {
            const names = new Map();
            for (const row of rows) {
                const id = row.dataset.participantId;
                if (!id || id.length > 512 || row.dataset.isPresentation === 'true') continue;
                const label = (row.getAttribute("role") === "listitem" && row.getAttribute("aria-label"))
                    || row.dataset.selfName || row.querySelector('[data-self-name]')?.dataset.selfName
                    || row.querySelector('[data-participant-name]')?.dataset.participantName
                    || row.dataset.participantName || row.querySelector('img[alt]')?.alt;
                if (!names.has(id) || !names.get(id)) names.set(id, label?.slice(0, 200) || null);
            }
            return Array.from(names, ([id, name]) => ({id, name}));
        }""")
        return {"ok": True, "scope": "rendered only", "participants": participants}
    finally:
        if opened and pane.is_visible():
            close = page.get_by_role("button", name="Close", exact=True)
            if close.count() == 1:
                close.click(timeout=1800)
