"""The library only ever reads and writes inside one canvas's own folder of the profile's ``pens/``."""

from __future__ import annotations

import os

import pytest

from pen_canvas_plugin import library


def test_assets_round_trip_inside_the_canvas_folder_and_nothing_escapes(hermes_home, tmp_path):
    doc = library.create_document("Landing page")
    other = library.create_document("Landing page")
    assert other["name"] == "Landing page 2"  # names stay unique; nothing is overwritten

    # The editor's key for an asset is the absolute path without its leading slash (pen's rule).
    key = library.asset_key(doc["path"], "images/hero.png")
    assert library.write_asset(doc["path"], key, b"png").parent.name == "images"
    assert library.read_asset(doc["path"], key) == b"png"
    assert library.read_asset(doc["path"], library.asset_key(doc["path"], "images/none.png")) is None

    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    escapes = []
    try:  # Windows without symlink rights: that one case is skipped, the rest still run
        (hermes_home / "pens" / "Landing page" / "link").symlink_to(outside)
        escapes.append(key.replace("images/hero.png", "link"))  # a symlink out
    except OSError:
        pass
    for bad in escapes + [
        str(outside).lstrip("/"),                                   # an absolute path elsewhere
        key.replace("images/hero.png", "../Landing page 2/Landing page 2.pen"),  # a sibling canvas
        key.replace("images/hero.png", "Landing page.pen"),         # the document itself
    ]:
        with pytest.raises(library.LibraryError):
            library.read_asset(doc["path"], bad)
        with pytest.raises(library.LibraryError):
            library.write_asset(doc["path"], bad, b"x")
    assert outside.read_text() == "secret"

    # Only a .pen one folder deep in this profile's library is a canvas.
    for bad_doc in [str(outside), str(hermes_home / "pens" / ".ties.json"), "../x.pen", ""]:
        with pytest.raises(library.LibraryError):
            library.load_document(bad_doc)

    library.set_tie("chat-1", doc["path"])
    assert library.tie_for("chat-1")["path"] == doc["path"]
    renamed = library.rename_document(doc["path"], "Home page")
    assert library.tie_for("chat-1")["path"] == renamed["path"]  # a rename keeps the chat's canvas
    library.delete_document(renamed["path"])
    assert library.tie_for("chat-1") is None
    assert [item["name"] for item in library.list_documents()] == ["Landing page 2"]


def test_every_call_reads_the_current_profile_home(hermes_home, tmp_path, monkeypatch):
    first = library.create_document("A")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profile-b"))
    os.makedirs(tmp_path / "profile-b")
    assert library.list_documents() == []
    with pytest.raises(library.LibraryError):
        library.load_document(first["path"])  # profile A's canvas is not in profile B's library
