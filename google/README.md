<p align="center">
  <img src="../assets/google.jpg" alt="Google Gemini official plugin for Hermes Agent" width="100%">
</p>

# Google Gemini (`google`)

Official Google model-provider plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Run Gemini models from Google using either:

- **Google AI Ultra plan (`google-ai-ultra`)** — Sign in directly with your personal Google Account via system browser (`Sign in with Google (AI Ultra)`). Includes a separate monthly bonus allowance across all supported release models (`Gemini 4 Hydrogen`, `Gemini Helium`, `Gemini 4 Neon`, `Gemini 4 Carbon`, `Gemini 3.5 Flash-Lite`, `Gemini Flash-Lite (Latest)`) with cached input tokens discounted.
- **Gemini API key (`gemini`)** — Pay-as-you-go inference via `GOOGLE_API_KEY` or `GEMINI_API_KEY` from [Google AI Studio](https://aistudio.google.com/apikey) or Vertex Express.

Zero extra Python packages are required — this plugin installs with zero virtualenv rebuilds.

## Install

Installed automatically by default on Hermes Agent `>=0.23.6`, or install manually:

```bash
hermes plugins install google
hermes plugins enable google
```

## Quick Start

### Option 1 — Google AI Ultra plan

```bash
hermes auth add google-ai-ultra
```

In Hermes Desktop, open **Settings → Providers → Accounts** and select **Sign in with Google (AI Ultra)**.

- **Check status:** `hermes auth status google-ai-ultra`
- **Sign out on this device (keeps Google grant):** `hermes auth logout google-ai-ultra`
- **Disconnect Google Account (revokes grant at Google):** `hermes auth disconnect google-ai-ultra`
- **Named profiles** use the default profile's Google sign-in until they have their own. Give one its own account with `hermes -p <profile> auth add google-ai-ultra`; it then stops using the shared one. Signing out of a named profile never removes the default profile's sign-in.
- **Google AI plans:** [https://ai.dev/ultra](https://ai.dev/ultra)
- **End-user guide:** [https://ai.dev/connect](https://ai.dev/connect)
- **Data terms:** Requests run under the [Gemini API Unpaid Services Terms](https://ai.google.dev/gemini-api/terms#unpaid-services).

When the monthly allowance runs out, the turn pauses on the allowance notice so you can switch to a Gemini API key, pick another model, or wait for the reset. To have the turn continue on your configured `fallback_providers` instead (Hermes still shows its fallback notice), opt in (those providers may bill you):

```bash
hermes config set plugins.entries.google.settings.fallback_on_allowance_limit true
```

It is off by default and set per profile; in Hermes Desktop it is on the plugin's settings form. Only a spent allowance in a chat turn or a scheduled job is affected. Hermes' own background requests, such as chat titles, never move to another provider because of it; plan eligibility, region, unsupported-model and sign-in errors still end the turn.

### Option 2 — Gemini API key

Set `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) in `~/.hermes/.env` or via `hermes setup`, then select `gemini` in `hermes model`.

#### Flex and Priority

On a Gemini API key, `agent.service_tier: flex` in `config.yaml` asks for [Flex inference](https://ai.google.dev/gemini-api/docs/flex-inference) (half price, slower, may be preempted) and `/fast` (or `agent.service_tier: fast`) for [Priority inference](https://ai.google.dev/gemini-api/docs/generate-content/priority-inference) (75-100% above Standard; Google serves overflow at Standard). The tier is sent only for the models Google lists for it, only to the native Gemini API (not the `/openai` endpoint or Vertex AI), and never on the Google AI Ultra plan. It needs a Hermes release with `ProviderProfile.service_tier_overrides`; on older releases Gemini offers no tiers.

## Documentation

Full guide: [Hermes Agent with Gemini](https://hermes-agent.nousresearch.com/docs/guides/google-gemini)

## License & Fork Notice

MIT — see [LICENSE](LICENSE).

Open-source forks and redistributions of Hermes Agent need their own Google Cloud client registration and must not reuse Nous Research's Client ID. A fork's own client will not receive Google AI Ultra plan access unless Google approves it.
