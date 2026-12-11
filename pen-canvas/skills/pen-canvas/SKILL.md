---
name: pen-canvas
description: Use when designing on the pen.dev canvas; pages, images.
version: 0.1.0
author: Teknium (teknium1), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [design, canvas, pen, ui, mockup, wireframe, images]
    related_skills: []
---

# Pen Canvas Skill

Design screens, pages and UI together with the user on a live pen.dev canvas that sits in a Canvas tab
beside the chat in Hermes Desktop or the Hermes Webapp. Everything goes through the `pen_canvas` tool.
It does not export code: when the user wants HTML, build it from the finished design separately.

## When to Use

- The user asks to open a canvas, or to design, mock up, wireframe or lay out a screen, page, poster,
  slide or component.
- The user points at the canvas: "this", "these", "the selected …", "make it bluer".
- A design needs pictures (hero photos, illustrations, textures).

## Prerequisites

- Hermes Desktop or the Hermes Webapp with this plugin's Desktop half turned on. In a terminal-only
  chat the tool answers that no window is attached: say so and stop.
- For pictures, an image model set up in Hermes (`hermes tools` → Image Generation). No pen.dev
  account or app is needed.

## How to Run

`pen_canvas(action, args)`. `open` first; it returns the editor's live tool list. Editor tools are
called by name with their own arguments (`action='execute', args={input: '<pen script>'}`).

## Quick Reference

| Action | args | Does |
|---|---|---|
| `open` | `{name}` new canvas, `{path}` existing, `{}` this chat's last one | opens the tab, returns tools |
| `read_skill` | `{}` / `{path: 'pen-schema.md'}` / `{path: 'execute.md'}` | pen's own design guides |
| `get_style` | `{}` | the document's palette, type, spacing |
| `execute` | `{input}` | every change: Insert / Update / Get / Delete / Print / TakeScreenshot |
| `generate_image` | `{prompt, node_id?, aspect_ratio?, name?}` | picture from the user's image model |
| `selection` | `{}` | what the user selected |
| `list` / `close` / `schema` | `{}` | library, put the tab away, re-read tools |

## Procedure

1. `open` with a 2-4 word `name` from the brief (or the `path` the user named).
2. `read_skill()`, then `read_skill({path: 'pen-schema.md'})` and `read_skill({path: 'execute.md'})`.
   The node types and script API come only from these: never guess property names.
3. `get_style` and match it; on an empty canvas pick a small palette and one type scale.
4. Build in small `execute` steps (one section per call). `Print` what you made and fix errors before
   moving on.
5. Pictures: put a frame or rectangle where the picture goes, then `generate_image` with its
   `node_id`, a concrete prompt (subject, style, light, framing) and the aspect that matches the
   frame. Without `node_id`, use the returned `fill` in your next `execute`.
6. `TakeScreenshot` the page, then `vision_analyze` the saved file before telling the user it is done.
7. When the user says "this", call `selection` first and work on those node ids.

## Pitfalls

- pen's `Generate("ai" | "stock" | "svg", …)` needs a pen.dev sign-in the embedded editor does not
  have: it stays pending. Use `generate_image` for every picture.
- There are no create/add/draw tools: an unknown action name is refused with the real list.
- `generate_image` spends the user's image credits: one image per slot, no speculative batches. If it
  fails after generating, ask before retrying.
- Results are capped; ask `Print` for one node, not the whole document.
- The user edits too. Re-read with `Print` or `selection` before changing something they touched.

## Verification

A `TakeScreenshot` of the finished page, checked with `vision_analyze`, matches the brief, with no
empty image slots or overlapping text.
