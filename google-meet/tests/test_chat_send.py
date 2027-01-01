import pytest

from google_meet_plugin.actions import chat_send
from google_meet_plugin.control import Refused


def test_existing_draft_and_duplicate_text(meet_page):
    meet_page.set_content("""<div role="log"><span>Hello</span></div>
        <textarea aria-label="Send a message">draft</textarea>
        <script>document.querySelector('textarea').onkeydown=function(e) {
          if (e.key==='Enter') {e.preventDefault(); let m=document.createElement('span');
          m.textContent=this.value;document.querySelector('div').append(m);this.value='';}
        }</script>""")
    with pytest.raises(Refused):
        chat_send.run(meet_page, ["Hello"], None)
    assert meet_page.locator("textarea").input_value() == "draft"
    meet_page.locator("textarea").fill("")
    assert chat_send.run(meet_page, ["Hello"], None)["visibleInChat"]
    assert meet_page.locator("span").count() == 2
    with pytest.raises(Refused):
        chat_send.run(meet_page, ["a" * 501], None)
