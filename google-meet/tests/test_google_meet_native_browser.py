"""Local DOM regressions for Meet's guest pre-join flow and Chromium identity."""

from __future__ import annotations

import os
import re

import pytest


@pytest.fixture
def chromium_browser():
    pytest.importorskip("playwright.sync_api")
    from hermes_cli.browser_runtime import chromium_executable
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                channel="chromium", executable_path=chromium_executable(), headless=True)
        except Error as exc:
            if "Executable doesn't exist" in str(exc) and not os.getenv("MEET_REQUIRE_BROWSER"):
                pytest.skip("Install the Playwright Chromium shell for the local DOM cases")
            raise
        try:
            yield browser
        finally:
            browser.close()


def test_native_playwright_user_agent_matches_installed_chromium(chromium_browser):
    """A browser context without an override reports its actual Chromium major version."""
    from google_meet_plugin.meet_bot import _CONTEXT_ARGS

    assert "user_agent" not in _CONTEXT_ARGS
    context = chromium_browser.new_context(**_CONTEXT_ARGS)
    try:
        user_agent = context.new_page().evaluate("navigator.userAgent")
    finally:
        context.close()
    match = re.search(r"(?:Chrome|Chromium)/(\d+)", user_agent)
    assert match, f"Chromium's native user agent had no browser version: {user_agent!r}"
    assert match.group(1) == chromium_browser.version.split(".", 1)[0]


def _guest_markup(*, dialog=False):
    dialog_start = '<div role="dialog">' if dialog else ""
    dialog_end = "</div>" if dialog else ""
    return f"""<!doctype html><html><body>
      {dialog_start}
      <button>Turn off camera</button><button>Turn off microphone</button>
      <button>Continue as guest</button>
      {dialog_end}
      <ol id="clicks"></ol>
      <script>
        function track(button) {{
          button.addEventListener('click', () => {{
            document.querySelector('#clicks').insertAdjacentHTML('beforeend',
              `<li>${{button.textContent}}</li>`);
            if (button.textContent === 'Turn off camera') button.textContent = 'Turn on camera';
            if (button.textContent === 'Turn off microphone') button.textContent = 'Turn on microphone';
            if (button.textContent === 'Continue as guest') {{
              button.remove();
              const input = document.createElement('input');
              input.type = 'text'; input.setAttribute('aria-label', 'Enter your name');
              document.body.append(input);
              const ask = document.createElement('button');
              ask.textContent = 'Ask to join'; ask.disabled = true;
              input.addEventListener('input', () => {{ ask.disabled = !input.value; }});
              track(ask);
              document.body.append(ask);
            }}
          }});
        }}
        for (const button of document.querySelectorAll('button')) track(button);
      </script>
    </body></html>"""


def test_continue_as_guest_is_exact_prejoin_action_and_mutes_first(chromium_browser, tmp_path):
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    page = chromium_browser.new_page()
    page.set_content(_guest_markup())
    state = _BotState(tmp_path / "guest", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    _join(page, _BotConfig(guest_name="Hermes notes"), state, timeout=0)

    assert page.locator("#clicks li").all_text_contents() == [
        "Turn off camera", "Turn off microphone", "Continue as guest", "Ask to join"]
    assert page.get_by_label("Enter your name").input_value() == "Hermes notes"
    assert state.lobby_waiting is True
    page.close()


@pytest.mark.parametrize("auth_state,dialog", [("/saved/auth.json", False), ("", True)])
def test_continue_as_guest_is_not_clicked_with_saved_auth_or_inside_dialog(
        chromium_browser, tmp_path, auth_state, dialog):
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _join

    page = chromium_browser.new_page()
    page.set_content(_guest_markup(dialog=dialog))
    state = _BotState(tmp_path / "blocked", "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    _join(page, _BotConfig(guest_name="Hermes", auth_state=auth_state), state, timeout=0)

    assert page.locator("#clicks li").all_text_contents() == []
    assert state.lobby_waiting is False
    page.close()


def test_in_call_feature_notice_does_not_block_admission_or_accept_a_prompt(chromium_browser):
    from google_meet_plugin.meet_bot import _prejoin_prompt

    page = chromium_browser.new_page()
    page.set_content("""
        <div role="dialog" aria-label="Gemini is available">
          <h2>Gemini is available</h2>
          <button aria-label="Close" onclick="this.parentNode.remove()"></button>
        </div>""")
    assert _prejoin_prompt(page)["category"] == "unknown"
    page.locator("body").evaluate("""body => body.insertAdjacentHTML('beforeend',
        '<button aria-label="Leave call"></button><button aria-label="Chat with everyone"></button>')""")
    assert _prejoin_prompt(page) is None
    assert page.get_by_role("dialog").is_visible()
    page.get_by_role("dialog").evaluate("""el => el.insertAdjacentHTML('beforeend',
        '<button>Accept recording</button>')""")
    assert _prejoin_prompt(page)["category"] == "consent"
    page.close()


def test_hidden_toolbar_and_participant_preview_are_not_admission(chromium_browser):
    from google_meet_plugin.meet_bot import _ADMISSION_PROBE_JS, _probe

    page = chromium_browser.new_page()
    page.set_content("""
        <button aria-label="Preview participants">People in this meeting</button>
        <main hidden>
          <button aria-label="Leave call">Leave</button>
          <div role="list" aria-label="Participants">Test</div>
        </main>""")
    assert not _probe(page, _ADMISSION_PROBE_JS)
    page.locator("main").evaluate("el => el.hidden = false")
    assert _probe(page, _ADMISSION_PROBE_JS)
    page.close()


@pytest.mark.parametrize("dialog", [False, True])
def test_refusal_after_ask_takes_priority_over_modal_and_timeout(chromium_browser, tmp_path, dialog):
    from google_meet_plugin.meet_bot import _BotConfig, _BotState, _drain_loop

    page = chromium_browser.new_page()
    page.set_content(f"""<div role="{'dialog' if dialog else 'status'}">You can’t join this video call</div>""")
    state = _BotState(tmp_path, "abc-defg-hij", "https://meet.google.com/abc-defg-hij")
    state.set(lobby_waiting=True)
    cfg = _BotConfig(duration_s=0, lobby_timeout=0, guest_name="Guest")
    _drain_loop(page, cfg, state, {"session": None, "enabled": False}, {"stop": False})
    assert state.leave_reason == "denied"
    assert not state.in_call and state.prejoin_prompt is None
    page.close()


def test_optional_notes_panel_is_not_a_join_decision(chromium_browser):
    from google_meet_plugin.meet_bot import _prejoin_prompt

    page = chromium_browser.new_page()
    page.set_content("""
      <button aria-label="Leave call"></button>
      <div role="dialog" aria-label="Take notes with Gemini">
        <h2>Let Gemini take notes for this meeting</h2>
        <input type="checkbox">Also start transcription
        <button onclick="this.remove()">Start taking notes (English)</button>
      </div>""")
    assert _prejoin_prompt(page)
    page.locator("body").evaluate("""body => body.insertAdjacentHTML('beforeend',
        '<button aria-label="Take notes with Gemini"></button><button aria-label="People"></button>')""")
    assert _prejoin_prompt(page) is None
    assert page.get_by_text("Start taking notes (English)").is_visible()
    assert not page.locator("input").is_checked()
    page.get_by_role("dialog").evaluate("el => el.setAttribute('aria-modal','true')")
    assert _prejoin_prompt(page)
    page.get_by_role("dialog").evaluate("el => el.removeAttribute('aria-modal')")
    page.locator("body").evaluate("el => el.append('Asking to join')")
    assert _prejoin_prompt(page)
    page.close()
