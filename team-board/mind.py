"""What a person's own Hermes model decides for them: how to split a task, and whether finished work is complete.

Every answer is a proposal. ``team.py`` puts it on the board under the same rules as a click.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from .flow import Board, Draft, Person, Status, Task

_PIECE = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "What to deliver, under 60 characters"},
        "brief": {"type": "string", "description": "What done looks like, with any limits; 1-4 sentences"},
        "assignee": {"type": "string", "description": "The key of the best person, e.g. p1"},
        "human_only": {"type": "boolean", "description": "True only when no software agent could do it"},
        "after": {"type": "array", "items": {"type": "integer"},
                  "description": "Positions (from 0) of pieces in this list whose result this one needs"},
    },
    "required": ["title", "brief", "assignee", "human_only", "after"],
}
_SPLIT = {"type": "object", "properties": {"pieces": {"type": "array", "items": _PIECE}}, "required": ["pieces"]}
_CHECK = {
    "type": "object",
    "properties": {
        "complete": {"type": "boolean"},
        "finding": {"type": "string", "description": "One or two plain sentences for the person deciding"},
        "follow_ups": {"type": "array", "items": _PIECE},
    },
    "required": ["complete", "finding", "follow_ups"],
}

_SPLIT_RULES = """You plan work for {name}{title}. Split the task into pieces for the people listed, and nobody else.
- Plan one level only. Someone with their own team splits their piece again, so give them the whole outcome.
- Match each piece to the person whose title and focus fit it best. {name} can keep a piece.
- Use as few pieces as the task needs, usually 2 to 5. A small task can be one piece.
- Pieces run at the same time unless one needs another's result; only then use "after".
- human_only is for things like signing, hiring interviews or phone calls. Agents can write, research and build."""

_PIECE_RULES = """You check finished work for {name}, who handed it out. Judge only whether the result covers the brief.
Say what is missing or unproven, or that nothing is. A claim without anything to back it is worth pointing out.
Always return an empty follow_ups list."""

_WHOLE_RULES = """You check a whole task for {name} now that every piece of it came back approved.
Compare the pieces' results with the original task. Look for what nobody was asked to do, what does not fit
together, and new problems the results mention.
- If the task is truly finished, complete is true and follow_ups is empty.
- Otherwise add only the missing work as follow_ups, for the people listed. Never repeat finished pieces or
  add nice-to-haves."""


@dataclass(frozen=True, slots=True)
class Check:
    ok: bool
    text: str
    follow_ups: tuple[Draft, ...] = ()


class Mind:
    def __init__(self, ask: Callable[[str, str, dict, str], object]):
        #: (instructions, input, json schema, purpose) -> parsed answer
        self._ask = ask

    def split(self, board: Board, me: str, task: Task) -> list[Draft]:
        people = _team(board, me)
        answer = self._answer(_rules(_SPLIT_RULES, board.org[me]), _context(board, me, task, people), _SPLIT, "split")
        return _drafts(answer.get("pieces"), people)

    def check_piece(self, board: Board, me: str, task: Task) -> Check:
        answer = self._answer(_rules(_PIECE_RULES, board.org[me]), _context(board, me, task, []), _CHECK, "check-piece")
        return Check(answer.get("complete") is True, _finding(answer))

    def check_whole(self, board: Board, me: str, task: Task) -> Check:
        people = _team(board, me)
        answer = self._answer(_rules(_WHOLE_RULES, board.org[me]), _context(board, me, task, people), _CHECK, "check-whole")
        follow_ups = tuple(_drafts(answer.get("follow_ups"), people))
        # "Complete, and also do these" is not complete.
        return Check(answer.get("complete") is True and not follow_ups, _finding(answer), follow_ups)

    def _answer(self, rules: str, context: str, schema: dict, purpose: str) -> dict:
        answer = self._ask(rules, context, schema, purpose)
        if not isinstance(answer, dict):
            raise ValueError("The model did not answer in the expected form.")
        return answer


def run_prompt(board: Board, task: Task, *, swarm: bool) -> str:
    """What the assignee's own agent is told when it starts on a task."""
    lines = [f"Work on this task from your team board: {task.title}"]
    if task.brief:
        lines.append(task.brief)
    if task.note:
        lines.append(f"It was sent back with this note: {task.note}")
    if task.result:
        lines.append(f"Your earlier result was: {task.result}")
    if task.parent and task.parent in board.tasks:
        lines.append(f"It is part of: {board[task.parent].title}")
    for blocker in (board.tasks.get(b) for b in task.blocked_by):
        if blocker and blocker.result:
            lines.append(f"It builds on “{blocker.title}”, which came back with: {blocker.result}")
    if swarm:
        lines.append("Split this into independent parts and delegate them to subagents that work at the same time. "
                     "Let a subagent delegate further when its part is large. Check and combine what they return.")
    lines.append("When it is done, call team_board_finish with the result: what you made, where it is, and how you "
                 "checked it. If you need a decision from me, ask here and end your turn instead.")
    return "\n\n".join(lines)


def _team(board: Board, me: str) -> list[Person]:
    return [*board.org.reports(me), board.org[me]]


def _rules(text: str, person: Person) -> str:
    return text.format(name=person.name, title=f", {person.title}" if person.title else "")


def facts(board: Board, task: Task) -> dict:
    """Everything about a task that a check of it rests on. When any of it changes, the old answer no longer holds."""
    return {
        "task": {"title": task.title, "brief": task.brief, "result": task.result, "sent_back_because": task.note},
        "pieces": [{"title": p.title, "brief": p.brief, "status": p.status.value, "result": p.result}
                   for p in board.live_pieces(task.id) if p.status is not Status.DRAFT],
    }


def _context(board: Board, me: str, task: Task, people: list[Person]) -> str:
    chain, above = [], task.parent
    while above in board.tasks:
        chain.append(board[above].title)
        above = board[above].parent
    data = {
        **facts(board, task),
        "part_of": chain,
        "people": {f"p{n}": {"name": p.name + (" (you)" if p.id == me else ""), "title": p.title, "focus": list(p.focus),
                             "leads": [r.title or r.name for r in board.org.reports(p.id)]}
                   for n, p in enumerate(people)},
    }
    return json.dumps(data, ensure_ascii=False)


def _finding(answer: dict) -> str:
    return " ".join(str(answer.get("finding", "")).split())


def _drafts(raw: object, people: list[Person]) -> list[Draft]:
    """Keep what is usable. A person the model made up becomes "choose someone", not a wrong assignment."""
    keys = {f"p{n}": p.id for n, p in enumerate(people)}
    rows = raw if isinstance(raw, list) else []
    # "after" counts in the model's own list, so pieces dropped as unusable must not shift it.
    usable = [n for n, p in enumerate(rows) if isinstance(p, dict) and str(p.get("title", "")).strip()]
    kept = {old: new for new, old in enumerate(usable)}
    waits: dict[int, set[int]] = {new: set() for new in kept.values()}
    for old, new in kept.items():
        after = rows[old].get("after")
        for a in after if isinstance(after, list) else ():
            if type(a) is int and a in kept and kept[a] != new and not _reaches(waits, kept[a], new):
                waits[new].add(kept[a])  # an edge that would close a circle is left out, not the whole plan
    return [Draft(str(rows[old]["title"]), str(rows[old].get("brief", "")), keys.get(str(rows[old].get("assignee"))),
                  rows[old].get("human_only") is True, tuple(sorted(waits[new]))) for old, new in kept.items()]


def _reaches(waits: dict[int, set[int]], start: int, goal: int) -> bool:
    todo, seen = [start], set()
    while todo:
        node = todo.pop()
        if node == goal:
            return True
        if node not in seen:
            seen.add(node)
            todo += waits[node]
    return False
