# Hermes Language Packs

Every language Hermes speaks besides English: the messages the agent, the gateway and the terminal UI show.
Hermes core ships English only; this plugin is installed by default and adds the rest.

Pick a language with `hermes config set display.language <id>` (for example `de`, `ja`, `zh-hant`). A message
missing from a language shows in English.

Translations are written and checked automatically from Hermes' English text, and updated as it changes. If a
translation reads wrong, open a pull request on this repo editing `locales/<lang>.yaml` (core messages) or
`locales/<lang>.tui.yaml` (terminal UI); a fix you make is not overwritten until the English text changes.

How the sync works, and how to run it: [`tools/language-packs`](../tools/language-packs/README.md).
