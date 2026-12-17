"""Bring every language pack up to date with a hermes-agent commit's English.

    python scripts/sync.py --core <hermes-agent checkout> [--ref origin/main] [--langs de ja] [--dry-run]

Per key whose English is new or changed since it was translated (missing from the pack, or the English differs between .source-sha and the new commit):
  1. a translation a person fixed (state/<lang>.json, sid -> hash of the English) is never touched until the English changes
  2. the same English already translated in this language elsewhere is reused, no model call
  3. the translator model writes it (glossary + reference languages as context)
  4. checks.check() must pass (placeholders, `code`, slash commands, line breaks, length)
  5. a judge model from another vendor must pass it
  6. failures are retried with the reason, up to max_retries; then the key is skipped and shows English
Keys the English no longer has are deleted. Writes locales/, state/, .source-sha and report/.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from checks import check
from extract_english import english, resolve
from llm import chat_json
from packs import SURFACES, english_hash, load_pack, load_state, save_pack, save_state

ROOT = Path(__file__).resolve().parent.parent  # tools/language-packs
PACK = ROOT.parent.parent / "hermes-language-packs"  # the plugin: locales/ + state/


@dataclass
class LangResult:
    lang: str
    translated: dict[str, str] = field(default_factory=dict)
    reused: dict[str, str] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    attempts: dict[str, int] = field(default_factory=dict)
    refusals: dict[str, list] = field(default_factory=dict)
    judge_failures: int = 0
    check_failures: int = 0
    cost: float = 0.0
    seconds: float = 0.0


def _glossary(lang: str) -> tuple[dict, dict]:
    shared = yaml.safe_load((ROOT / "glossary" / "_shared.yaml").read_text())
    path = ROOT / "glossary" / f"{lang}.yaml"
    return shared, (yaml.safe_load(path.read_text()) if path.is_file() else {}) or {}


def _rules_text(lang: str, name: str) -> str:
    shared, local = _glossary(lang)
    lines = [f"Target language: {name} ({lang})."]
    lines += [f"- {rule}" for rule in shared["rules"]]
    lines.append("Never translate these names: " + ", ".join(shared["do_not_translate"]) + ".")
    if local.get("tone"):
        lines.append(f"Tone: {local['tone']}")
    for english_term, target in (local.get("terms") or {}).items():
        lines.append(f'Glossary: "{english_term}" -> "{target}"')
    return "\n".join(lines)


def _translate(model: str, lang: str, name: str, items: list[dict]) -> tuple[dict[str, str], float]:
    system = (
        "You translate software user-interface strings from English.\n" + _rules_text(lang, name) +
        '\nEach item has an "id" and "english". It may carry "previous" (the old English and its old translation, '
        'to keep wording stable), "references" (the same string in other languages), and "rejected" + "problem" '
        "(your earlier attempt and why it was refused: fix that problem).\n"
        'Reply with only a JSON object: {"translations": {"<id>": "<translation>"}} covering every id.'
    )
    reply = chat_json(model, system, json.dumps(items, ensure_ascii=False))
    out = reply.get("translations") or {}
    return {k: v for k, v in out.items() if isinstance(k, str)}, float((reply.get("_usage") or {}).get("cost") or 0)


def _judge(model: str, lang: str, name: str, items: list[dict]) -> tuple[dict[str, str], float]:
    """id -> failure reason, for the items the judge refuses."""
    system = (
        f"You review machine translations of software user-interface strings from English into {name} ({lang}).\n"
        "The translator followed these rules:\n" + _rules_text(lang, name) + "\n"
        "Fail an item only for: meaning that is wrong, missing or added; a glossary or do-not-translate violation; "
        "English left untranslated that should be translated; the wrong tone; or wording a native speaker would find "
        "confusing or unnatural for a UI. Do not fail acceptable alternative phrasings.\n"
        'Reply with only a JSON object: {"verdicts": {"<id>": {"pass": true|false, "reason": "<one short line when failing>"}}} '
        "covering every id."
    )
    reply = chat_json(model, system, json.dumps(items, ensure_ascii=False))
    verdicts = reply.get("verdicts") or {}
    refused: dict[str, str] = {}
    for item in items:
        verdict = verdicts.get(item["id"])
        if not isinstance(verdict, dict):
            refused[item["id"]] = "judge gave no verdict"
        elif verdict.get("pass") is not True:
            refused[item["id"]] = str(verdict.get("reason") or "judge refused")
    return refused, float((reply.get("_usage") or {}).get("cost") or 0)


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def sync_language(lang: str, config: dict, head: dict[str, dict[str, str]], base: dict[str, dict[str, str]],
                  references: dict[str, dict[str, str]], dry_run: bool) -> LangResult:
    started = time.monotonic()
    result = LangResult(lang)
    name = config["languages"][lang]["name"]
    humans = load_state(PACK, lang)  # sid -> hash of the English a person last fixed it against
    packs = {surface: load_pack(PACK, lang, surface) for surface in SURFACES}

    # Deleted English keys leave the pack.
    for surface in SURFACES:
        for key in [k for k in packs[surface] if k not in head[surface]]:
            del packs[surface][key]
            humans.pop(f"{surface}:{key}", None)
            result.deleted.append(f"{surface}:{key}")

    def stale(surface: str, key: str) -> bool:
        """Missing from the pack, or the English changed since the last synced commit."""
        if key not in packs[surface]:
            return True
        if english_hash(head[surface][key]) == humans.get(f"{surface}:{key}"):
            return False  # a person fixed it against exactly this English
        return base[surface].get(key) != head[surface][key] and key in base[surface]

    # Up-to-date translations, by English text, for reuse.
    fresh_by_text: dict[str, str] = {}
    for surface in SURFACES:
        for key, text in packs[surface].items():
            if not stale(surface, key):
                fresh_by_text.setdefault(head[surface][key], text)

    pending: dict[str, dict] = {}
    for surface in SURFACES:
        for key, text in head[surface].items():
            sid = f"{surface}:{key}"
            if not stale(surface, key):
                continue
            if text in fresh_by_text:
                result.reused[sid] = fresh_by_text[text]
                continue
            item: dict = {"sid": sid, "english": text}
            old_en, old_tr = base[surface].get(key), packs[surface].get(key)
            if old_en is not None and old_tr is not None and old_en != text:
                item["previous"] = {"english": old_en, "translation": old_tr}
            refs = {ref: references[ref][sid] for ref in references if sid in references[ref]}
            if refs:
                item["references"] = refs
            pending[sid] = item

    accepted: dict[str, str] = {}
    for attempt in range(config["max_retries"] + 1):
        if not pending or dry_run:
            break
        ids = {f"k{i}": sid for i, sid in enumerate(pending)}
        for batch_ids in _chunks(list(ids), config["batch_size"]):
            items = [{"id": short, **{k: v for k, v in pending[ids[short]].items() if k != "sid"}} for short in batch_ids]
            translations, cost = _translate(config["translator_model"], lang, name, items)
            result.cost += cost
            to_judge = []
            for short in batch_ids:
                sid = ids[short]
                result.attempts[sid] = attempt + 1
                candidate = translations.get(short)
                problems = check(pending[sid]["english"], candidate)
                if problems:
                    result.check_failures += 1
                    pending[sid].update(rejected=candidate, problem="; ".join(problems))
                    result.refusals.setdefault(sid, []).append({"by": "check", "text": candidate, "why": "; ".join(problems)})
                    continue
                to_judge.append({"id": short, "english": pending[sid]["english"], "translation": candidate})
            if to_judge:
                refused, cost = _judge(config["judge_model"], lang, name, to_judge)
                result.cost += cost
                for item in to_judge:
                    sid = ids[item["id"]]
                    if item["id"] in refused:
                        result.judge_failures += 1
                        pending[sid].update(rejected=item["translation"], problem=refused[item["id"]])
                        result.refusals.setdefault(sid, []).append({"by": "judge", "text": item["translation"], "why": refused[item["id"]]})
                    else:
                        accepted[sid] = item["translation"]
        for sid in accepted:
            pending.pop(sid, None)

    if dry_run:
        result.skipped = {sid: "dry run" for sid in pending}
        result.seconds = time.monotonic() - started
        return result

    for sid, item in pending.items():
        result.skipped[sid] = item.get("problem", "not translated")
    for sid, text in {**result.reused, **accepted}.items():
        surface, key = sid.split(":", 1)
        packs[surface][key] = text
        humans.pop(sid, None)  # English changed under the person's fix: the machine version replaces it
    for sid in result.skipped:
        surface, key = sid.split(":", 1)
        packs[surface].pop(key, None)  # shows English until a later run (or a person) fills it
        humans.pop(sid, None)
    result.translated = accepted
    for surface in SURFACES:
        save_pack(PACK, lang, surface, packs[surface])
    save_state(PACK, lang, humans)
    result.seconds = time.monotonic() - started
    return result


def _bump_version() -> None:
    """plugin.yaml's patch version moves with every pack change (the catalog entry's version must match it)."""
    path = PACK / "plugin.yaml"
    text = path.read_text(encoding="utf-8")
    match = re.search(r'(?m)^version: "(\d+)\.(\d+)\.(\d+)"$', text)
    if not match:
        raise SystemExit("plugin.yaml: no `version: \"x.y.z\"` line to bump")
    major, minor, patch = (int(g) for g in match.groups())
    path.write_text(text.replace(match.group(0), f'version: "{major}.{minor}.{patch + 1}"'), encoding="utf-8")


def _summary(base: str, head: str, results: dict, total: dict, cost: float) -> str:
    lines = [f"Translations synced from hermes-agent `{base[:10]}..{head[:10]}`: "
             f"{total['translated']} translated, {total['reused']} reused, {total['deleted']} deleted, "
             f"{total['skipped']} left in English. Model cost ${cost:.2f}.", "",
             "| language | translated | reused | deleted | left in English | judge refusals |", "|---|---|---|---|---|---|"]
    for lang, r in results.items():
        lines.append(f"| {lang} | {len(r.translated)} | {len(r.reused)} | {len(r.deleted)} | {len(r.skipped)} | {r.judge_failures} |")
    left = [f"- `{lang}` `{sid}`: {why[:100]}" for lang, r in results.items() for sid, why in r.skipped.items()]
    if left:
        lines += ["", "Left in English (will be retried on the next run):", *left[:40]]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--ref", default="origin/main")
    parser.add_argument("--langs", nargs="*")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = yaml.safe_load((ROOT / "config.yaml").read_text())
    langs = args.langs or list(config["languages"])
    base_sha = (ROOT / ".source-sha").read_text().strip()
    head_sha = resolve(args.core, args.ref)
    print(f"English {base_sha[:10]} -> {head_sha[:10]}", flush=True)
    base, head = english(args.core, base_sha), english(args.core, head_sha)

    results: dict[str, LangResult] = {}
    refs = [lang for lang in config["reference_languages"] if lang in langs]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for lang, res in zip(refs, pool.map(lambda lg: sync_language(lg, config, head, base, {}, args.dry_run), refs)):
            results[lang] = res
        reference_text = {lang: {sid: text for sid, text in {**r.reused, **r.translated}.items()} for lang, r in results.items()}
        rest = [lang for lang in langs if lang not in results]
        for lang, res in zip(rest, pool.map(lambda lg: sync_language(lg, config, head, base, reference_text, args.dry_run), rest)):
            results[lang] = res

    total = {k: sum(len(getattr(r, k)) for r in results.values()) for k in ("translated", "reused", "skipped", "deleted")}
    cost = sum(r.cost for r in results.values())
    for lang, r in results.items():
        print(f"{lang:8} +{len(r.translated):3} translated  {len(r.reused):3} reused  {len(r.skipped):2} skipped  "
              f"{len(r.deleted):2} deleted  check-fail {r.check_failures:2}  judge-fail {r.judge_failures:2}  "
              f"${r.cost:.4f}  {r.seconds:.0f}s", flush=True)
    print(f"TOTAL {total}  ${cost:.4f}")
    report = {
        "base": base_sha, "head": head_sha, "models": {"translator": config["translator_model"], "judge": config["judge_model"]},
        "total": total, "cost_usd": round(cost, 4),
        "languages": {lang: {**{k: getattr(r, k) for k in ("translated", "reused", "skipped", "deleted", "attempts", "refusals")},
                             "check_failures": r.check_failures, "judge_failures": r.judge_failures,
                             "cost_usd": round(r.cost, 4), "seconds": round(r.seconds, 1)} for lang, r in results.items()},
    }
    (ROOT / "report").mkdir(exist_ok=True)
    (ROOT / "report" / f"{head_sha[:12]}.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
    if not args.dry_run:
        (ROOT / ".source-sha").write_text(head_sha + "\n")
    message = (f"i18n: sync from hermes-agent@{head_sha[:10]} (+{total['translated']} translated, "
               f"{total['reused']} reused, -{total['deleted']} deleted, {total['skipped']} skipped)")
    (ROOT / "report" / "commit-message.txt").write_text(message + "\n")
    changed = total["translated"] + total["reused"] + total["deleted"]
    if changed and not args.dry_run:
        _bump_version()
    (ROOT / "report" / "summary.md").write_text(_summary(base_sha, head_sha, results, total, cost))
    print("commit message:", message)
    sys.exit(0)


if __name__ == "__main__":
    main()
