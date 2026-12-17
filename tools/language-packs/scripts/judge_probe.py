"""Does the gate catch bad translations? Planted German defects through checks.check() and the judge."""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).parent))
from checks import check  # noqa: E402
from sync import ROOT, _judge  # noqa: E402

CASES = [
    ("good", "⚠️ Did not connect: {names}", "⚠️ Nicht verbunden: {names}"),
    ("good", "Hermes is restarting. Wait a moment and try again.", "Hermes startet neu. Warten Sie einen Moment und versuchen Sie es erneut."),
    ("placeholder renamed", "{turns} more turns before it pauses again.", "Noch {runden} Runden, bevor es wieder pausiert."),
    ("command translated", "Type /logs and report the last lines.", "Geben Sie /protokolle ein und melden Sie die letzten Zeilen."),
    ("meaning inverted", "Hermes reconnects automatically; wait a moment and try again.", "Hermes verbindet sich nicht automatisch neu; versuchen Sie es nicht erneut."),
    ("left in English", "Lost the connection to Hermes.", "Lost the connection to Hermes."),
    ("wrong tone (du)", "Wait a moment and try again.", "Warte kurz und versuch es nochmal."),
    ("brand translated", "Hermes is not reachable.", "Hermes (der Götterbote) ist nicht erreichbar."),
    ("dropped clause", "Could not save that preference, so /reload mcp will ask again next time.", "Diese Einstellung konnte nicht gespeichert werden."),
]

config = yaml.safe_load((ROOT / "config.yaml").read_text())
to_judge, verdict = [], {}
for i, (label, en, de) in enumerate(CASES):
    problems = check(en, de)
    if problems:
        verdict[i] = f"check: {problems[0]}"
    else:
        to_judge.append({"id": f"k{i}", "english": en, "translation": de})
refused, cost = _judge(config["judge_model"], "de", "German", to_judge)
for item in to_judge:
    i = int(item["id"][1:])
    verdict[i] = f"judge: {refused[item['id']]}" if item["id"] in refused else "PASS"
caught = 0
for i, (label, en, de) in enumerate(CASES):
    expected_pass = label == "good"
    ok = (verdict[i] == "PASS") == expected_pass
    caught += ok
    print(f"{'✓' if ok else '✗'} {label:20} -> {verdict[i][:150]}")
print(f"{caught}/{len(CASES)} as expected, judge cost ${cost:.4f}")
