# Pen Canvas

Design together with Hermes on a live [pen.dev](https://pen.dev) canvas beside the chat, in Hermes
Desktop and the Hermes Webapp. Ask Hermes to "open a canvas and mock up a pricing page" and it opens a
Canvas tab in the side panel, reads pen's own design guides, builds the page through pen's editor and
checks its work with screenshots. You edit the same canvas; select something and say "make this bolder".

- **No pen.dev app or account.** The tab embeds the hosted pen.dev editor (`app.pen.dev/new?embed`).
- **Pictures from your own image model.** `generate_image` uses the image provider and model you picked
  for Hermes (`hermes tools` → Image Generation: Nous Portal, FAL, OpenAI, xAI or a provider plugin),
  saves the file next to the canvas and can set it as a frame's fill. pen's built-in AI images need a
  pen.dev sign-in and are not used.
- **Import any web page.** "Open stripe.com and import it into a canvas": the agent opens the page in its
  own browser and `import` turns it into an editable design on the canvas, with real text, layout,
  images and fonts. It uses pen.dev's own page capture, so the result matches pen.dev's browser
  import. Pages behind a login work too once the agent's browser is signed in.
- **Real files.** Every canvas is a `.pen` file in your Hermes home: `pens/<Name>/<Name>.pen`, images in
  `pens/<Name>/images/`. It lives on the machine Hermes runs on, so a Desktop connected to a remote Hermes
  edits that machine's canvases. Each profile has its own library.

## Install

```bash
hermes plugins install pen-canvas
```

Then turn on its Desktop half: Hermes Desktop → Capabilities → Plugins → Pen Canvas (a package's desktop
half ships off, like every plugin's). ⌘K → "Pen canvas: new canvas" opens one by hand.

## The tool

One tool, `pen_canvas(action, args)`:

| action | what it does |
|---|---|
| `open` `{name}` / `{path}` / `{}` | open this chat's Canvas tab (new, existing, or the chat's last one) and return the editor's tools |
| `execute` `{input}` and the editor's other tools (`read_skill`, `get_style`, `get_app_state`) | run against the live editor |
| `generate_image` `{prompt, node_id?, aspect_ratio?, name?}` | a picture from your image model, saved beside the canvas, optionally filled into a node |
| `import` `{selector?, width?, name?}` | the page the agent's browser shows (or one part of it), laid out `width` px wide (1440 by default), added to this chat's canvas as an editable frame |
| `selection` | the nodes you selected |
| `list`, `close`, `schema` | the library; put the tab away; re-read the editor's tools |

The bundled `pen-canvas` skill walks the agent through pen's workflow.

## How it works

- `__init__.py` registers the tool and skill through the plugin API (`ctx.register_tool`,
  `ctx.register_skill`).
- The tool reaches the Canvas tab with `ctx.request_client`: the window showing the chat runs the action
  in its `ctx.onRequest('canvas')` handler and answers. With no window attached (a terminal chat, a
  messaging platform) it says so instead of waiting.
- `generate_image` calls Hermes's own `image_generate` tool through `ctx.dispatch_tool`.
- `import` (`web_import.py`) runs pen.dev's page capturer (`PenCapturer` from `@pen.dev/sdk`, bundled into
  `capture/pen-capture.js`) inside the page the agent's browser shows, over the task's CDP connection
  (`SUPERVISOR_REGISTRY.capture`, the published handle onto `browser_exec`'s browser). The capturer
  expects an Electron `WebContents`; it gets one built from a request queue the tool services: scripts
  the page's CSP would block go through `Runtime.evaluate`, images and fonts are downloaded by the tool
  (no CORS, and without the page's cookies, so a picture only a signed-in visitor can load comes
  through as a warning), and canvases and cross-origin media through `Page.captureScreenshot`.
  Private and internal addresses are never downloaded, redirect hops included. The payload is parked under a one-time key; the Desktop half fetches it and hands it to
  the editor's own `browser-import`. Needs `plugins.isolation: in_process` (the default).
- The Desktop half (`src/` → `desktop/plugin.js`) embeds the editor in the SDK's `SandboxedFrame` with
  `siteOrigin` (the editor needs its own origin's storage; it still cannot reach the app) and speaks
  pen's embed protocol (`src/bridge.ts`). The editor's file and asset requests are answered from
  `dashboard/plugin_api.py` through `ctx.rest`.

Needs a Hermes with `ctx.request_client` / `ctx.onRequest` and `SandboxedFrame` `siteOrigin`; on an
older one the tool and the tab say to update.

## Develop

```bash
npm install && npm run build      # src/ → desktop/plugin.js and capture/pen-capture.js (commit both)
npm run typecheck && npm test     # bridge test against a scripted editor
PYTHONPATH=<hermes-agent checkout> python -m pytest -q
```
