"""slides open 'slide 1' 'slide 2' ... | next | previous | status | close   Local text deck."""

from ..control import Refused

_STAGE = """<!doctype html><html><head><title>Hermes presentation</title>
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>
body{margin:0;background:#102334;color:#f8f5e9;font:5.5vmin/1.28 system-ui}
main{display:grid;align-items:center;box-sizing:border-box;padding:9vh 9vw;
white-space:pre-wrap;overflow-wrap:anywhere;min-height:100vh}
footer{position:fixed;bottom:4vh;right:6vw;color:#8ce5ce;font:3vmin system-ui}
</style></head><body><main></main><footer></footer></body></html>"""


def run(page, words, ctx):
    if not ctx.cfg.headed or not words:
        raise Refused("Use slides in a headed call")
    deck = getattr(ctx.state, "deck", None)
    if deck and (deck["tab"].is_closed() or deck["tab"].url != "about:blank"):
        ctx.state.deck = deck = None
    if words[0] == "open":
        if deck or len(words) < 2 or any(not x.strip() or len(x) > 240 for x in words[1:]):
            raise Refused("Close any existing deck and provide 1–240 characters per slide")
        tab = page.context.new_page()
        tab.set_content(_STAGE)
        ctx.state.deck = deck = {"tab": tab, "slides": words[1:], "index": 0}
    elif not deck or len(words) != 1 or words[0] not in ("close", "next", "previous", "status"):
        raise Refused("Open a deck before requesting next, previous, status or close")
    elif words[0] == "close":
        deck["tab"].close()
        ctx.state.deck = None
        return {"ok": True, "closed": True}
    count = len(deck["slides"])
    position = deck["index"] + {"next": 1, "previous": -1}.get(words[0], 0)
    if not 0 <= position < count:
        raise Refused("No slide in that direction")
    deck["tab"].evaluate("""([text, footer]) => {
        const main = document.querySelector('main');
        main.textContent = text;
        main.style.fontSize = '5.5vmin';
        for (let size=5.25; size>=1 && main.scrollHeight>innerHeight; size-=0.25)
            main.style.fontSize = size + 'vmin';
        document.querySelector('footer').textContent = footer;
    }""", [deck["slides"][position], f"{position + 1} / {count}"])
    deck["index"] = position
    return {"ok": True, "slide": position + 1, "total": count, "tab": "Hermes presentation"}
