"""Team Board backend for the Desktop page, mounted at ``/api/plugins/team-board/``.

    GET  /board?as=<person>   the board as that person sees it
    POST /act                 {as, action, task?, ...}: one action, answered with the board after it
    POST /reset               start the sample team over
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

_PACKAGE = "hermes_team_board"


def _load(module: str):
    """A module beside this folder, imported fresh under a name of our own.

    The plugin host imports this file outside any package. Plain imports would share names like ``view``
    with every other plugin in that process, and keep serving the old code after an update.
    """
    root = Path(__file__).resolve().parents[1]
    for name in [n for n in sys.modules if n == _PACKAGE or n.startswith(f"{_PACKAGE}.")]:
        del sys.modules[name]
    spec = importlib.util.spec_from_file_location(_PACKAGE, root / "__init__.py",
                                                  submodule_search_locations=[str(root)])
    package = importlib.util.module_from_spec(spec)
    sys.modules[_PACKAGE] = package
    spec.loader.exec_module(package)
    return importlib.import_module(f"{_PACKAGE}.{module}")


_sample = _load("sample")
# The very class the sample raises, not a second copy of it.
FlowError = _sample.FlowError

router = APIRouter()
_team = _sample.SampleTeam()


class Action(BaseModel):
    person: str = Field(alias="as")
    action: str
    task: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)


@router.get("/board")
def board(person: str = "alex") -> dict:
    try:
        return _team.view(person)
    except FlowError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/act")
def act(body: Action) -> dict:
    try:
        return _team.act(body.person, body.action, body.task, body.args)
    except FlowError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/reset")
def reset() -> dict:
    _team.reset()
    return {"ok": True}
