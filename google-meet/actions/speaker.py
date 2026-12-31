"""speaker   Report recent caption attribution, or null when stale. Not voice identification."""

import time


def run(page, words, ctx):
    if words:
        return {"ok": False, "error": "speaker takes no arguments"}
    sample = getattr(ctx.state, "speaker_sample", None)
    age = time.monotonic() - sample[1] if sample else None
    recent = age is not None and 0 <= age < 5
    return {"ok": True, "source": "live captions",
            "speaker": sample[0] if recent else None, "ageSeconds": round(age, 2) if recent else None}
