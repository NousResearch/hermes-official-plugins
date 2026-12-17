# Language-pack sync

Keeps `hermes-language-packs/` (the plugin) in step with hermes-agent's English. Not part of the plugin: it is
not installed on anyone's machine.

## What runs, and when

`.github/workflows/language-packs-sync.yml`, three times a day (off until `LANGUAGE_PACKS_SYNC=on`):

1. `scripts/sync.py` reads hermes-agent's English at `.source-sha` and at `main`.
2. For every key that is **missing from a pack, or whose English changed in between**:
   1. a translation a person fixed against the current English is left alone;
   2. the same English already translated in that language is reused, with no model call;
   3. the translator model writes it, given `glossary/`, the old English and translation when the English was
      edited, and the German, French and Spanish versions as context;
   4. `scripts/checks.py` must pass: placeholders, `` `code` ``, slash commands, line breaks, indentation, length;
   5. a judge model from a different vendor must pass it;
   6. a refusal is retried with the reason (twice), then the key is left out and shows English until a later run.
3. English keys that no longer exist leave the packs; `plugin.yaml`'s patch version moves.
4. `hermes plugins validate` runs, the result is committed to `main`, and `scripts/open_pin_pr.py` opens or
   updates one PR on hermes-agent that changes only `sha:` and `version:` in
   `plugin-catalog/hermes-language-packs.yaml`. Users get the update when that PR merges and their Hermes
   applies plugin updates.

Nothing in the packs needs a ledger: staleness follows from the English at `.source-sha`, and
`hermes-language-packs/state/<lang>.json` holds only the keys a person fixed.

## Fixing a translation by hand

Edit `locales/<lang>.yaml` or `.tui.yaml`, then:

```bash
python scripts/mark_human.py --core ../../../hermes-agent de core:gateway.reload_mcp.not_connected
```

## Running it locally

```bash
export I18N_LLM_API_KEY=...        # any OpenAI-compatible key; I18N_LLM_BASE_URL defaults to Nous inference
python scripts/sync.py --core ../../../hermes-agent --ref origin/main [--langs de ja] [--dry-run]
python scripts/judge_probe.py      # planted defects through the checks and the judge
python scripts/calibrate_checks.py ../../../hermes-agent   # what the checks refuse among already-shipped strings
python -m pytest tests -q
```

`scripts/seed.py` is the one-time import of a hermes-agent commit's bundled translations (already done).
Needs `bun` (the TUI's English is TypeScript) and `pyyaml`.

## Model choice

`config.yaml`. The translator is a cheap fast model; the judge must be a different vendor, since a model grading
its own output tends to pass it. A full 16-language sync of 19 changed strings cost about $0.18.
