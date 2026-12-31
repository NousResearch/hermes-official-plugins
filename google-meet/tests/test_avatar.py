import base64
import struct

import pytest

from google_meet_plugin.actions import avatar
from google_meet_plugin.control import Refused


def test_scoped_image_exclusive_output(meet_page, tmp_path):
    meet_page.set_content("""<div data-participant-id="a"><img alt="Alice"
        src="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='11'/%3E"></div>""")
    path = tmp_path / "photo.png"
    args = ["a", str(path)]
    with pytest.raises(Refused):
        avatar.run(meet_page, ["wrong", str(path)], None)
    data = avatar.run(meet_page, args, None)
    avatar.finish(data, args)
    assert path.read_bytes().startswith(b"\x89PNG")
    with pytest.raises(FileExistsError):
        avatar.finish(data, args)


def _avatar(label, width, height):
    source = ("data:image/svg+xml,%3Csvg%20xmlns%3D%27http://www.w3.org/2000/svg%27"
              f"%20width%3D%27{width}%27%20height%3D%27{height}%27/%3E")
    return f'<img alt="{label}" src="{source}">'


def _png_size(encoded):
    return struct.unpack(">II", base64.b64decode(encoded)[16:24])


def test_open_participants_roster_wins_over_stage_and_hand_duplicates(meet_page):
    meet_page.set_content(f"""<div data-participant-id="alice">{_avatar('stage', 29, 31)}</div>
      <div role="list" aria-label="Participants">
        <div role="listitem" data-participant-id="alice">{_avatar('roster', 17, 19)}</div>
      </div>
      <div role="list" aria-label="Raised hands">
        <div role="listitem" data-participant-id="alice">{_avatar('raised hand', 23, 25)}</div>
      </div>""")

    result = avatar.run(meet_page, ["alice", "/tmp/alice.png"], None)

    assert _png_size(result["png"]) == (17, 19)


def test_open_roster_ambiguity_is_refused_even_with_unique_stage_image(meet_page):
    meet_page.set_content(f"""<div data-participant-id="alice">{_avatar('stage', 29, 31)}</div>
      <div role="list" aria-label="Participants">
        <div role="listitem" data-participant-id="alice">{_avatar('roster one', 17, 19)}</div>
        <div role="listitem" data-participant-id="alice">{_avatar('roster two', 21, 22)}</div>
      </div>""")

    with pytest.raises(Refused, match="exactly one"):
        avatar.run(meet_page, ["alice", "/tmp/alice.png"], None)


def test_closed_roster_falls_back_only_when_global_match_is_unique(meet_page):
    meet_page.set_content(f"""<div role="list" aria-label="Participants" hidden>
        <div role="listitem" data-participant-id="alice">{_avatar('hidden row', 17, 19)}</div>
      </div>
      <div data-participant-id="alice">{_avatar('visible stage', 29, 31)}</div>""")

    result = avatar.run(meet_page, ["alice", "/tmp/alice.png"], None)

    assert _png_size(result["png"]) == (29, 31)


def test_closed_roster_still_refuses_ambiguous_global_matches(meet_page):
    meet_page.set_content(f"""<div data-participant-id="alice">{_avatar('one', 29, 31)}</div>
      <div data-participant-id="alice">{_avatar('two', 17, 19)}</div>""")

    with pytest.raises(Refused, match="exactly one"):
        avatar.run(meet_page, ["alice", "/tmp/alice.png"], None)
