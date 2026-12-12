"""Pen Canvas backend: the canvas library on the machine Hermes runs on, for the Desktop half.

Mounted at ``/api/plugins/pen-canvas/`` once the plugin is in ``plugins.enabled``. The embedded pen.dev
editor owns no files: the Desktop half answers its storage requests by calling these routes through
``ctx.rest``, so the canvas works the same when Desktop is connected to a remote Hermes. The host scopes
each request to the requesting profile; every path is resolved per request (``library.py``), never at
import. Bytes travel as base64 strings (``ctx.rest`` carries JSON).

Routes (all JSON):
    GET  /library                          every canvas, newest first
    POST /create   {name}                  a new empty canvas
    POST /load     {path}                  the document text
    POST /save     {path, content}         write the document
    POST /asset    {path, key}             an image/font's bytes, or null
    POST /asset/has {path, key}            whether it exists
    POST /asset/write {path, key, data}    store one the user added
    POST /preview  {path, data}            the editor's thumbnail
    POST /previews {paths}                 thumbnails for the dashboard
    POST /rename   {path, name}
    POST /delete   {path}
    GET  /import?key=                      a captured web page the tool parked for the canvas
    GET  /tie?session=                     the canvas a chat uses (or null)
    POST /tie      {session, path|null}
"""

from __future__ import annotations

import base64
import binascii
import importlib.util
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

router = APIRouter()


def _load_library():
    """``library.py`` beside this folder: the plugin host imports this file standalone (no package)."""
    name = "hermes_pen_canvas_library"
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "library.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_lib = _load_library()


def _refuse(exc: Exception) -> HTTPException:
    return HTTPException(status_code=404 if "not found" in str(exc) else 400, detail=str(exc))


def _decode(data: Any) -> bytes:
    if not isinstance(data, str):
        raise HTTPException(status_code=400, detail="data must be a base64 string")
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="data is not valid base64") from exc


def _encode(blob: bytes | None) -> str | None:
    return base64.b64encode(blob).decode("ascii") if blob is not None else None


@router.get("/library")
def library() -> dict:
    return {"items": _lib.list_documents(), "root": str(_lib.root())}


@router.post("/create")
def create(body: dict = Body(default_factory=dict)) -> dict:
    return _lib.create_document(body.get("name"))


@router.post("/load")
def load(body: dict = Body(...)) -> dict:
    try:
        return _lib.load_document(body.get("path"))
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc


@router.post("/save")
def save(body: dict = Body(...)) -> dict:
    try:
        _lib.save_document(body.get("path"), body.get("content"))
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc
    return {"ok": True}


@router.post("/asset")
def asset(body: dict = Body(...)) -> dict:
    try:
        return {"data": _encode(_lib.read_asset(body.get("path"), body.get("key")))}
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc


@router.post("/asset/has")
def asset_has(body: dict = Body(...)) -> dict:
    try:
        return {"exists": _lib.asset_path(body.get("path"), body.get("key")).is_file()}
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc


@router.post("/asset/write")
def asset_write(body: dict = Body(...)) -> dict:
    blob = _decode(body.get("data"))
    try:
        _lib.write_asset(body.get("path"), body.get("key"), blob)
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc
    return {"ok": True}


@router.post("/preview")
def preview(body: dict = Body(...)) -> dict:
    blob = _decode(body.get("data"))
    try:
        _lib.save_preview(body.get("path"), blob)
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc
    return {"ok": True}


@router.post("/previews")
def previews(body: dict = Body(...)) -> dict:
    out: dict[str, str] = {}
    for path in body.get("paths") or []:
        try:
            data = _encode(_lib.read_preview(path))
        except _lib.LibraryError:
            continue
        if data:
            out[str(path)] = data
    return {"previews": out}


@router.post("/rename")
def rename(body: dict = Body(...)) -> dict:
    try:
        return _lib.rename_document(body.get("path"), body.get("name"))
    except (_lib.LibraryError, OSError) as exc:
        raise _refuse(exc) from exc


@router.post("/delete")
def delete(body: dict = Body(...)) -> dict:
    try:
        _lib.delete_document(body.get("path"))
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc
    return {"ok": True}


@router.get("/import")
def web_import(key: str = Query(...)) -> dict:
    try:
        return {"payload": _lib.read_import(key)}
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc


@router.get("/tie")
def tie(session: str = Query(...)) -> dict:
    return {"canvas": _lib.tie_for(session)}


@router.post("/tie")
def set_tie(body: dict = Body(...)) -> dict:
    try:
        _lib.set_tie(body.get("session"), body.get("path"))
    except _lib.LibraryError as exc:
        raise _refuse(exc) from exc
    return {"ok": True}
