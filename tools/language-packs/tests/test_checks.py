import pytest

from checks import check


@pytest.mark.parametrize("english,translation", [
    ("⚠️ Did not connect: {names}", "⚠️ Nicht verbunden: {names}"),
    ("Type /logs and report.", "Geben Sie /logs ein und melden Sie es."),
    ("Usage: `/resume <session name>`", "Verwendung: `/resume <Sitzungsname>`"),   # example argument may be translated
    ("Use `/title My Session` to name it", "Verwenden Sie `/title Meine Sitzung`"),
    (" only", "만"),                                                                 # suffix without leading space
    ("{0} · {1}/mo", "{0} · {1}/Monat"),
    ("  [o]nce  |  [s]ession", "  [o]nce  |  [s]itzung"),
    ("  ", "  "),
])
def test_accepts(english, translation):
    assert check(english, translation) == []


@pytest.mark.parametrize("english,translation,fragment", [
    ("{turns} more turns", "Noch {runden} Runden", "placeholders differ"),
    ("{turns} more turns", "Noch Runden", "placeholders differ"),
    ("{0} of {1}", "{0} von", "positional placeholders differ"),
    ("Run `hermes doctor`", "Führen Sie `hermes diagnose` aus", "code"),
    ("Type /logs now", "Geben Sie /protokolle ein", "slash commands"),
    ("Line one.\nLine two.", "Zeile eins. Zeile zwei.", "line breaks"),
    ("Hello", "Hallo\\n", "literal"),
    ("    indented", "indented", "indentation"),
    ("Hello", "", "empty"),
    ("Hello", None, "not text"),
    ("Hi", "x" * 200, "too long"),
])
def test_refuses(english, translation, fragment):
    problems = check(english, translation)
    assert problems and any(fragment in p for p in problems), problems
