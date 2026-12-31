import os
import re

import pytest


def test_turkish_captions_dialog_and_language_selection_in_local_chromium():
    """Exercise Meet's observed captions-on dialog and two-interaction language picker flow."""
    from playwright.sync_api import Error, sync_playwright
    from google_meet_plugin.meet_bot import _enable_captions, _set_caption_language

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Error as exc:
            if "Executable doesn't exist" in str(exc) and not os.getenv("MEET_REQUIRE_BROWSER"):
                pytest.skip("Install Chromium for local DOM tests")
            raise
        try:
            page = browser.new_page()
            page.set_content("""
                <button id="bar" aria-label="Captions and translation" aria-pressed="false"></button>
                <div role="dialog" aria-label="Captions and translation" hidden>
                    <button id="captions">Turn on captions</button>
                </div>
                <div role="combobox" aria-label="Meeting language">Meeting language<br>English (United States)</div>
                <div role="listbox" hidden>
                  <div role="option">Turkish (Turkey)</div>
                </div>
                <script>
                  const captions = document.querySelector('#captions');
                  const dialog = document.querySelector('[role=dialog]');
                  const combo = document.querySelector('[role=combobox]');
                  const listbox = document.querySelector('[role=listbox]');
                  let comboClicks = 0;
                  const bar = document.querySelector('#bar');
                  bar.onclick = () => { dialog.hidden = false; };
                  captions.addEventListener('click', () => {
                    bar.setAttribute('aria-pressed', 'true');
                    captions.textContent = 'Turn off live captions';
                  });
                  combo.addEventListener('click', () => {
                    comboClicks += 1;
                    if (!dialog.hidden) {
                      dialog.hidden = true;
                      return;
                    }
                    listbox.hidden = false;
                  });
                  document.querySelector('[role=option]').addEventListener('click', event => {
                    combo.innerHTML = 'Meeting language<br>' + event.target.textContent;
                    listbox.hidden = true;
                  });
                  window.comboClicks = () => comboClicks;
                </script>
            """)

            assert _enable_captions(page) is False
            assert _enable_captions(page) is False
            assert _enable_captions(page) is True
            assert _set_caption_language(page, "tr") is True
            assert page.get_by_role("combobox", name=re.compile("Meeting language")).inner_text().endswith(
                "Turkish (Turkey)")
            assert page.evaluate("window.comboClicks()") == 2
        finally:
            browser.close()
