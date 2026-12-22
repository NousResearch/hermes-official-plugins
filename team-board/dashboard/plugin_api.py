"""Team Board backend for the Desktop page, mounted at ``/api/plugins/team-board/``.

    GET  /board?as=<person>   the board as that person sees it
    POST /act                 {as, action, task?, ...}: one action, answered with the board after it
    POST /reset               start the sample team over
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

# The plugin host imports this file on its own, outside any package, so its siblings need a path.
_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from flow import FlowError  # noqa: E402
from sample import SampleTeam  # noqa: E402

router = APIRouter()
_team = SampleTeam()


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
