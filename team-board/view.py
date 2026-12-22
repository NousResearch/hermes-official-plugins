"""The board as one person sees it: plain data for the page, with the actions they may take on each task."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from .flow import CLOSED, Board, Status, Task


def actions(board: Board, me: str, task: Task) -> list[str]:
    """What this person can do right now. The page draws exactly these, so it never offers a refusal."""
    mine, handed = task.assignee == me, task.handed_by == me
    pieces = [p for p in board.pieces(task.id) if p.status is not Status.CANCELED]
    drafts = [p for p in pieces if p.status is Status.DRAFT]
    out: list[str] = []
    if mine and task.status in (Status.INBOX, Status.DELEGATED, Status.WRAP_UP):
        out.append("plan")
        if drafts:
            out.append("send")
    if mine and task.status is Status.INBOX and not pieces:
        if not board.open_blockers(task):
            out += ["self"] if task.human_only else ["agent", "swarm", "self"]
        if not handed:
            out.append("decline")
    if mine and not drafts and task.status in (Status.WORKING, Status.WRAP_UP):
        out.append("finish")
    if mine and task.status is Status.WORKING:
        out.append("stop")
    if handed and task.status is Status.REVIEW:
        out += ["redirect"] if task.note else ["approve", "send_back"]
    above = task.assignee is not None and board.org.is_below(task.assignee, me)
    if (handed or above) and task.status not in CLOSED:
        if task.status in (Status.DRAFT, Status.INBOX) and not pieces:
            out.append("assign")
        out.append("cancel")
    return out


def _checker(task: Task) -> str | None:
    """Who is checking this task now: its reviewer once handed back, otherwise the person holding it."""
    return task.handed_by if task.status is Status.REVIEW else task.assignee


def render(board: Board, me: str, runs: Iterable[dict], online: Mapping[str, bool],
           advice: Mapping[str, dict]) -> dict:
    org = board.org
    # Someone else's unsent plan is still private to them.
    shown = [t for t in board.tasks.values()
             if t.status is not Status.CANCELED and (t.status is not Status.DRAFT or t.handed_by == me)]
    return {
        "me": me,
        "people": [
            {"id": p.id, "name": p.name, "title": p.title, "focus": list(p.focus), "manager": p.manager,
             "online": online.get(p.id, False), "auto_start": p.auto_start, "auto_follow_up": p.auto_follow_up,
             "needed": bool(board.needs(p.id))}
            for p in org.people.values()
        ],
        "candidates": [p.id for p in org.candidates(me)],
        "tasks": [
            {"id": t.id, "title": t.title, "brief": t.brief, "parent": t.parent, "handed_by": t.handed_by,
             "assignee": t.assignee, "status": t.status.value, "human_only": t.human_only,
             "blocked_by": [b.id for b in board.open_blockers(t)], "waiting_on": board.waiting_on(t),
             "round": t.round, "result": t.result, "note": t.note, "can": actions(board, me, t),
             # The review an agent wrote is advice to the reviewer, not a public verdict on a colleague.
             "advice": advice.get(t.id) if me == _checker(t) else None}
            for t in shown
        ],
        "needs": [t.id for t in board.needs(me)],
        "runs": list(runs),
    }
