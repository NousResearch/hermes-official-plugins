"""The pen canvas library: ``.pen`` files and their assets under the profile's ``<HERMES_HOME>/pens/``.

Shared by the tool (``pen_canvas.py``) and the Desktop half's backend (``dashboard/plugin_api.py``,
which loads this file by path: the plugin host imports that one standalone). Every path is resolved
per call from ``get_hermes_home()``, never at import, so each profile a gateway serves gets its own
library. The editor (app.pen.dev, embedded by the Desktop half) owns no files: it loads and saves the
document and its images through these functions, over the plugin's REST routes.

Layout: ``pens/<Name>/<Name>.pen`` with images and fonts beside it (``images/``, ``fonts/``) and the
editor's thumbnail as ``.preview.png``. Which canvas a chat uses is ``pens/.ties.json``
(``{session_id: path}``).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path, PurePosixPath

from hermes_constants import get_hermes_home

# A brand-new canvas: an empty document, so pen's FindEmptySpace puts the first page at the origin, in view.
DEFAULT_DOCUMENT = json.dumps({"version": "2.6", "children": []})
PREVIEW_NAME = ".preview.png"
MAX_DOCUMENT_BYTES = 64 * 1024 * 1024
MAX_ASSET_BYTES = 32 * 1024 * 1024
_TIES_NAME = ".ties.json"
_NAME_RE = re.compile(r"[^A-Za-z0-9 _\-]+")
_IMPORT_KEY_RE = re.compile(r"^[0-9a-f]{32}$")
_ties_lock = threading.Lock()
# A parked import is fetched within minutes; one left by a killed gateway is swept on the next import.
_IMPORT_MAX_AGE_S = 3600


class LibraryError(ValueError):
    """A request the library refuses: a path outside it, a missing canvas, an oversized write."""


def root() -> Path:
    return get_hermes_home() / "pens"


def clean_name(name: object) -> str:
    """A folder- and file-safe canvas name: letters, digits, spaces, ``-`` and ``_``, at most 60."""
    text = _NAME_RE.sub(" ", str(name or "")).strip()
    text = re.sub(r"\s+", " ", text)[:60].strip()
    return text or "Untitled"


def _within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def resolve_document(path: object) -> Path:
    """The canvas file ``path`` names, resolved through symlinks: a ``.pen`` directly inside one folder
    of the library. Anything else (a ``..`` walk, a symlink out, another extension) is refused."""
    if not isinstance(path, str) or not path:
        raise LibraryError("a canvas path is required")
    base = root().resolve()
    try:
        target = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise LibraryError(f"canvas not found: {path}") from exc
    if target.suffix.lower() != ".pen" or not target.is_file() or target.parent.parent != base:
        raise LibraryError(f"not a canvas in the library: {path}")
    return target


def describe(doc: Path) -> dict:
    stat = doc.stat()
    return {"name": doc.stem, "path": str(doc), "uri": doc.as_uri(), "updated_at": int(stat.st_mtime * 1000),
            "created_at": int(getattr(stat, "st_birthtime", stat.st_ctime) * 1000),
            "has_preview": (doc.parent / PREVIEW_NAME).is_file()}


def list_documents() -> list[dict]:
    """Every canvas in the library, most recently edited first."""
    base = root()
    if not base.is_dir():
        return []
    found = []
    for folder in base.iterdir():
        if folder.name.startswith(".") or not folder.is_dir() or folder.is_symlink():
            continue
        for doc in folder.glob("*.pen"):
            try:
                found.append(describe(resolve_document(str(doc))))
            except (LibraryError, OSError):
                continue
    return sorted(found, key=lambda entry: entry["updated_at"], reverse=True)


def create_document(name: object = None) -> dict:
    """A new, empty canvas named ``name`` (made unique: ``Name 2``, ``Name 3`` …)."""
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    stem = clean_name(name)
    candidate, n = stem, 1
    while (base / candidate).exists():
        n += 1
        candidate = f"{stem} {n}"
    folder = base / candidate
    folder.mkdir()
    doc = folder / f"{candidate}.pen"
    doc.write_text(DEFAULT_DOCUMENT, encoding="utf-8")
    return describe(doc)


def load_document(path: object) -> dict:
    doc = resolve_document(path)
    return {"content": doc.read_text(encoding="utf-8"), "updated_at": int(doc.stat().st_mtime * 1000),
            "file_name": doc.name}


def save_document(path: object, content: object) -> None:
    doc = resolve_document(path)
    if not isinstance(content, str):
        raise LibraryError("document content must be a string")
    data = content.encode("utf-8")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise LibraryError("document is too large")
    _atomic_write(doc, data)


def asset_path(path: object, key: object) -> Path:
    """The file an editor asset key names, which must sit inside the canvas's own folder.

    The editor keys an asset by its absolute path written without the leading slash, resolved next to
    the document (``home/me/.hermes/pens/A/images/x.png`` for ``…/pens/A/A.pen``); a Windows key keeps
    its drive (``C:/Users/…``)."""
    doc = resolve_document(path)
    if not isinstance(key, str) or not key or "\x00" in key:
        raise LibraryError("an asset key is required")
    raw = key.replace("\\", "/")
    candidate = Path(raw) if re.match(r"^[A-Za-z]:/", raw) else Path("/" + raw.lstrip("/"))
    folder = doc.parent
    target = Path(os.path.normpath(candidate))
    if not _within(target, folder) or target.name in {"", PREVIEW_NAME, doc.name, _TIES_NAME}:
        raise LibraryError(f"asset outside the canvas folder: {key}")
    resolved = target.resolve() if target.exists() else target.parent.resolve() / target.name
    if not _within(resolved, folder.resolve()):
        raise LibraryError(f"asset outside the canvas folder: {key}")
    return resolved


def asset_key(path: object, relative: str) -> str:
    """The editor's key for ``relative`` (``images/x.png``) beside the canvas: its inverse of
    :func:`asset_path`."""
    doc = resolve_document(path)
    target = (doc.parent / PurePosixPath(relative)).resolve()
    text = target.as_posix()
    return text if re.match(r"^[A-Za-z]:/", text) else text.lstrip("/")


def read_asset(path: object, key: object) -> bytes | None:
    target = asset_path(path, key)
    if not target.is_file():
        return None
    if target.stat().st_size > MAX_ASSET_BYTES:
        raise LibraryError("asset is too large")
    return target.read_bytes()


def write_asset(path: object, key: object, data: bytes) -> Path:
    if len(data) > MAX_ASSET_BYTES:
        raise LibraryError("asset is too large")
    target = asset_path(path, key)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, data)
    return target


def save_preview(path: object, data: bytes) -> None:
    doc = resolve_document(path)
    if len(data) > MAX_ASSET_BYTES:
        raise LibraryError("preview is too large")
    _atomic_write(doc.parent / PREVIEW_NAME, data)


def read_preview(path: object) -> bytes | None:
    preview = resolve_document(path).parent / PREVIEW_NAME
    return preview.read_bytes() if preview.is_file() else None


def delete_document(path: object) -> None:
    """Delete a canvas: its whole folder (images included) and any chat's tie to it."""
    doc = resolve_document(path)
    shutil.rmtree(doc.parent)
    with _ties_lock:
        ties = {sid: p for sid, p in _read_ties().items() if p != str(doc)}
        _write_ties(ties)


def rename_document(path: object, name: object) -> dict:
    doc = resolve_document(path)
    stem = clean_name(name)
    if stem == doc.stem:
        return describe(doc)
    folder = root().resolve() / stem
    if folder.exists():
        raise LibraryError(f"a canvas named {stem!r} already exists")
    doc.parent.rename(folder)
    moved = folder / doc.name
    renamed = moved.with_name(f"{stem}.pen")
    moved.rename(renamed)
    with _ties_lock:
        _write_ties({sid: (str(renamed) if p == str(doc) else p) for sid, p in _read_ties().items()})
    return describe(renamed)


def tie_for(session_id: object) -> dict | None:
    """The canvas this chat uses, or None (never tied, or that canvas is gone)."""
    if not isinstance(session_id, str) or not session_id:
        return None
    path = _read_ties().get(session_id)
    try:
        return describe(resolve_document(path)) if path else None
    except LibraryError:
        return None


def set_tie(session_id: object, path: object) -> None:
    if not isinstance(session_id, str) or not session_id:
        raise LibraryError("a session id is required")
    value = str(resolve_document(path)) if path else None
    with _ties_lock:
        ties = _read_ties()
        if value:
            ties[session_id] = value
        else:
            ties.pop(session_id, None)
        _write_ties(ties)


def _imports_dir() -> Path:
    return get_hermes_home() / "cache" / "pen-canvas" / "imports"


def save_import(payload: str) -> str:
    """Park a browser-import payload for the Desktop half to fetch once (``read_import``); its key."""
    key = secrets.token_hex(16)
    folder = _imports_dir()
    folder.mkdir(parents=True, exist_ok=True)
    prune(folder, "*.json", _IMPORT_MAX_AGE_S)
    _atomic_write(folder / f"{key}.json", payload.encode("utf-8"))
    return key


def _import_path(key: object) -> Path:
    if not isinstance(key, str) or not _IMPORT_KEY_RE.match(key):
        raise LibraryError("import not found")
    return _imports_dir() / f"{key}.json"


def read_import(key: object) -> str:
    target = _import_path(key)
    if not target.is_file():
        raise LibraryError("import not found")
    return target.read_text(encoding="utf-8")


def drop_import(key: object) -> None:
    _import_path(key).unlink(missing_ok=True)


def prune(folder: Path, pattern: str, max_age_s: float) -> None:
    """Delete the files in ``folder`` matching ``pattern`` that were last written over ``max_age_s`` ago."""
    cutoff = time.time() - max_age_s
    for path in folder.glob(pattern):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:  # in use (Windows) or already gone: the next sweep gets it
            pass


def _read_ties() -> dict[str, str]:
    try:
        data = json.loads((root() / _TIES_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


def _write_ties(ties: dict[str, str]) -> None:
    base = root()
    base.mkdir(parents=True, exist_ok=True)
    _atomic_write(base / _TIES_NAME, json.dumps(ties, indent=1).encode("utf-8"))


def _atomic_write(target: Path, data: bytes) -> None:
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)
