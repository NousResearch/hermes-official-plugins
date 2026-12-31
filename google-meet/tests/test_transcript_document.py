import argparse

import pytest

from google_meet_plugin import cli


def read(path, *args):
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    opts = parser.parse_args(["transcript", "--google-doc-text", str(path), *args])
    return opts.func(opts)


def test_official_document_excludes_roster_and_footer(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("HERMES_MEET_REST_ACCESS_TOKEN", raising=False)
    path = tmp_path / "meeting.txt"
    path.write_bytes(("\ufeffExample - Transcript\r\nAttendees\r\nPrivate roster\r\nTranscript\r\n"
                      "Lee: Decision.\n\nAlex: Send draft by Friday.\x1b\n"
                      "Meeting ended after 00:01:03 👋\nEditing notice").encode())
    assert read(path) == 0
    assert capsys.readouterr().out.splitlines() == ["Lee: Decision.", "Alex: Send draft by Friday."]
    assert read(path, "--last", "1") == 0
    assert capsys.readouterr().out.strip() == "Alex: Send draft by Friday."
    assert read(path, "--last", "0") == 1


@pytest.mark.parametrize("data", [
    b"Attendees\nPrivate\nTranscript\nPrivate: incomplete",
    b"Attendees\nPrivate\nTranscript\nTranscript\nMeeting ended after 00:00:25",
    b"Private\nTranscript\nPrivate: hi\nMeeting ended after 00:00:25",
    b"Attendees\nPrivate\nTranscript\nMeeting ended after 00:00:25",
    b"Private\xff",
])
def test_unknown_or_partial_exports_do_not_print_content(tmp_path, capsys, data):
    path = tmp_path / "bad.txt"
    path.write_bytes(data)
    assert read(path) == 1
    assert "Private" not in capsys.readouterr().out
