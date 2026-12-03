"""browser_upload_file and browser_get_downloads against the fake Camofox server."""

from __future__ import annotations

import json
import os
import time

import pytest

from camofox_plugin import camofox_tools as t


def _j(text):
    return json.loads(text)


@pytest.fixture
def documents(_isolated_home):
    path = _isolated_home / "cache" / "documents"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def uploads(tmp_path, write_config):
    path = tmp_path / "camofox-uploads"
    path.mkdir()
    write_config(f"browser:\n  camofox:\n    uploads_dir: {path}\n    server_uploads_dir: /data/uploads\n")
    return path


@pytest.fixture
def tab(camofox):
    t.browser_navigate("https://example.com", task_id="t1")
    return camofox


class TestUpload:
    def test_off_without_uploads_dir(self, tab, documents):
        (documents / "cv.pdf").write_bytes(b"%PDF")
        result = _j(t.browser_upload_file(str(documents / "cv.pdf"), task_id="t1"))
        assert result["success"] is False and "uploads_dir" in result["error"]
        assert not tab.calls("POST", "/upload")

    def test_cache_file_is_staged_and_sent_by_its_server_path(self, tab, documents, uploads):
        (documents / "cv.pdf").write_bytes(b"%PDF")
        result = _j(t.browser_upload_file(str(documents / "cv.pdf"), ref="@e7", task_id="t1"))
        assert result == {"success": True, "uploaded": "cv.pdf", "via": "direct_input"}
        sent = tab.calls("POST", "/upload")[0]["body"]
        assert sent["ref"] == "e7" and sent["userId"]
        assert sent["path"].startswith("/data/uploads/hermes-") and sent["path"].endswith("/cv.pdf")
        staged = uploads / sent["path"].removeprefix("/data/uploads/")
        assert staged.read_bytes() == b"%PDF"

    def test_file_already_in_uploads_dir_is_not_copied(self, tab, uploads):
        (uploads / "photo.jpg").write_bytes(b"jpg")
        assert _j(t.browser_upload_file(str(uploads / "photo.jpg"), task_id="t1"))["success"] is True
        assert tab.calls("POST", "/upload")[0]["body"]["path"] == "/data/uploads/photo.jpg"
        assert os.listdir(uploads) == ["photo.jpg"]

    def test_files_outside_the_cache_are_refused(self, tab, documents, uploads, _isolated_home):
        (_isolated_home / ".env").write_text("KEY=1")
        for path in (str(_isolated_home / ".env"), str(documents / ".." / ".." / ".env")):
            result = _j(t.browser_upload_file(path, task_id="t1"))
            assert result["success"] is False and "Hermes cache" in result["error"]
        assert not tab.calls("POST", "/upload")

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
    def test_a_symlink_out_of_the_cache_is_refused(self, tab, documents, uploads, _isolated_home):
        (_isolated_home / ".env").write_text("KEY=1")
        (documents / "link.txt").symlink_to(_isolated_home / ".env")
        result = _j(t.browser_upload_file(str(documents / "link.txt"), task_id="t1"))
        assert result["success"] is False and "Hermes cache" in result["error"]

    def test_missing_file(self, tab, documents, uploads):
        result = _j(t.browser_upload_file(str(documents / "nope.pdf"), task_id="t1"))
        assert result["success"] is False and "not found" in result["error"]

    def test_old_staging_dirs_are_pruned(self, tab, documents, uploads):
        old, mine = uploads / "hermes-old", uploads / "other"
        old.mkdir(), mine.mkdir()
        os.utime(old, (time.time() - 2 * 86400,) * 2)
        os.utime(mine, (time.time() - 2 * 86400,) * 2)
        (documents / "a.txt").write_text("a")
        t.browser_upload_file(str(documents / "a.txt"), task_id="t1")
        assert not old.exists() and mine.exists()

    def test_needs_an_open_tab(self, camofox, documents, uploads):
        (documents / "a.txt").write_text("a")
        result = _j(t.browser_upload_file(str(documents / "a.txt"), task_id="t1"))
        assert result["success"] is False and "browser_navigate" in result["error"]


class TestDownloads:
    def test_completed_downloads_are_saved_once(self, tab, documents):
        tab.downloads = [{"id": "d1", "filename": "facture.pdf", "state": "completed", "mimeType": "application/pdf",
                          "url": "https://example.com/f.pdf"}]
        tab.download_bodies["d1"] = b"%PDF-1.7"
        result = _j(t.browser_get_downloads(task_id="t1"))
        assert result["success"] is True and len(result["files"]) == 1
        saved = result["files"][0]
        assert saved["filename"] == "facture.pdf" and saved["bytes"] == 8 and saved["mime_type"] == "application/pdf"
        assert (documents / "facture.pdf").read_bytes() == b"%PDF-1.7"
        again = _j(t.browser_get_downloads(task_id="t1"))
        assert again["files"] == [] and "No new download" in again["note"]

    def test_existing_name_is_not_overwritten(self, tab, documents):
        (documents / "facture.pdf").write_bytes(b"old")
        tab.downloads = [{"id": "d1", "filename": "facture.pdf", "state": "completed"}]
        tab.download_bodies["d1"] = b"new"
        saved = _j(t.browser_get_downloads(task_id="t1"))["files"][0]["filename"]
        assert saved != "facture.pdf" and saved.startswith("facture-") and saved.endswith(".pdf")
        assert (documents / "facture.pdf").read_bytes() == b"old"

    def test_hostile_filename_stays_in_the_cache(self, tab, documents):
        tab.downloads = [{"id": "d1", "filename": "../../.env", "state": "completed"}]
        tab.download_bodies["d1"] = b"x"
        saved = _j(t.browser_get_downloads(task_id="t1"))["files"][0]
        assert os.path.dirname(saved["path"]) == str(documents) and "/" not in saved["filename"]

    def test_pending_and_failed_are_reported(self, tab):
        tab.downloads = [{"id": "d1", "filename": "big.zip", "state": "in_progress"},
                         {"id": "d2", "filename": "bad.pdf", "state": "failed", "failure": "canceled"}]
        result = _j(t.browser_get_downloads(task_id="t1"))
        assert result["in_progress"] == ["big.zip"] and result["failed"] == [{"filename": "bad.pdf", "error": "canceled"}]

    def test_current_pdf_is_captured_first(self, tab, documents):
        tab.current_pdf = b"%PDF-inline"
        result = _j(t.browser_get_downloads(current_pdf=True, task_id="t1"))
        assert tab.calls("POST", "/fetch-current-resource")
        assert result["files"][0]["filename"] == "document.pdf"
        assert (documents / "document.pdf").read_bytes() == b"%PDF-inline"

    def test_current_pdf_on_a_non_pdf_page_fails_clearly(self, tab):
        result = _j(t.browser_get_downloads(current_pdf=True, task_id="t1"))
        assert result["success"] is False and "not a PDF" in result["error"]

    def test_handler_reads_the_flag(self, tab, documents):
        tab.current_pdf = b"%PDF"
        t.handle_get_downloads({"current_pdf": "true"}, task_id="t1")
        t.handle_get_downloads({}, task_id="t1")
        assert len(tab.calls("POST", "/fetch-current-resource")) == 1
