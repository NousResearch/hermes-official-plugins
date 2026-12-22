"""The rules of a team board: who may hand work to whom, and how it flows down, back up, and down again.

Every person is an orchestrator for the work they hand out and a worker for the work they were handed,
exactly like nested subagents. Finished work therefore returns to whoever handed it out (``handed_by``),
which is not always the manager: a peer can hand work to a peer.

Pure standard library: no Linear, no Hermes, no I/O. A store loads tasks, calls one ``Board`` method,
and saves the tasks that method returns.
"""

from __future__ import annotations

import enum
import functools
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace


class FlowError(ValueError):
    """The action breaks a rule; the message is shown to the user as is."""


class Status(str, enum.Enum):
    DRAFT = "draft"          # in a plan its owner has not sent yet
    INBOX = "inbox"          # with its assignee, who has to choose: delegate, send an agent, or do it
    DELEGATED = "delegated"  # split up and handed out; waiting on the pieces
    WORKING = "working"      # an agent or a human is on it
    WRAP_UP = "wrap_up"      # every piece is approved; its owner checks the whole for gaps
    REVIEW = "review"        # finished; waiting on the person who handed it out
    DONE = "done"
    CANCELED = "canceled"


CLOSED = frozenset({Status.DONE, Status.CANCELED})


@dataclass(frozen=True, slots=True)
class Person:
    id: str
    name: str
    title: str = ""
    focus: tuple[str, ...] = ()
    manager: str | None = None
    #: This person's own switches. Both off means Hermes proposes and the human clicks.
    auto_start: bool = False
    auto_follow_up: bool = False


class Org:
    def __init__(self, people: Iterable[Person]):
        self.people = {p.id: p for p in people}
        for person in self.people.values():
            if person.manager is not None and person.manager not in self.people:
                raise FlowError(f"{person.name} reports to someone who is not on this team.")
            self._chain(person.id)

    @classmethod
    def mended(cls, people: Iterable[Person]) -> Org:
        """For a chart read from Linear, where two people's edits can add up to a loop neither of them made.

        The link that would close the loop is left out, so everyone can still open the board and repair it.
        """
        people = {p.id: p for p in people}
        links: dict[str, str | None] = {}
        for person_id in sorted(people):
            above = people[person_id].manager
            while above is not None and above != person_id:
                above = links.get(above)
            links[person_id] = None if above == person_id else people[person_id].manager
        return cls(replace(p, manager=links[p.id]) for p in people.values())

    def _chain(self, person_id: str) -> list[str]:
        """Managers from the nearest up; refuses a loop, which would make every walk endless."""
        chain: list[str] = []
        current = self[person_id].manager
        while current is not None:
            if current == person_id or current in chain:
                raise FlowError(f"{self[person_id].name}'s reporting line loops back on itself.")
            chain.append(current)
            current = self[current].manager
        return chain

    def __getitem__(self, person_id: str) -> Person:
        try:
            return self.people[person_id]
        except KeyError:
            raise FlowError("That person is not on this team.") from None

    def tier(self, person_id: str) -> int:
        return len(self._chain(person_id))

    def is_below(self, person_id: str, boss_id: str) -> bool:
        return boss_id in self._chain(person_id)

    def reports(self, person_id: str) -> list[Person]:
        return [p for p in self.people.values() if p.manager == person_id]

    def can_hand_to(self, by: str, to: str) -> bool:
        """Yourself, anyone below you at any depth, and anyone on your own tier."""
        self[by], self[to]
        return by == to or self.is_below(to, by) or self.tier(by) == self.tier(to)

    def candidates(self, by: str) -> list[Person]:
        return [p for p in self.people.values() if self.can_hand_to(by, p.id)]


@dataclass(frozen=True, slots=True)
class Draft:
    """One proposed piece of a plan, from the planner or typed by hand."""

    title: str
    brief: str = ""
    assignee: str | None = None
    human_only: bool = False
    #: Positions of other drafts in the same plan that must be approved first.
    after: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    title: str
    handed_by: str
    assignee: str | None = None
    brief: str = ""
    parent: str | None = None
    status: Status = Status.INBOX
    human_only: bool = False
    blocked_by: tuple[str, ...] = ()
    #: 1 for the first plan, 2 for the first set of follow-ups, and so on.
    round: int = 1
    result: str = ""
    #: Why it came back, when its reviewer or assignee sent it back.
    note: str = ""
    #: Which start of an agent holds it. A new one every time, so an agent that was stopped cannot hand it in.
    run: str = ""
    #: The last round of pieces it sent. Kept on the task, since canceled pieces drop out of Linear's lists.
    last_round: int = 0


def _action(method: Callable[..., None]) -> Callable[..., list[Task]]:
    """All or nothing: returns every task the action changed, or raises with the board untouched."""

    @functools.wraps(method)
    def run(self: Board, *args, **kwargs) -> list[Task]:
        before, self._changed = dict(self.tasks), {}
        try:
            method(self, *args, **kwargs)
        except FlowError:
            self.tasks.clear()
            self.tasks.update(before)
            raise
        return list(self._changed.values())

    return run


@dataclass
class Board:
    org: Org
    tasks: dict[str, Task]
    new_id: Callable[[], str]
    #: After this many rounds of follow-ups, not counting the plan, a human has to look.
    max_auto_rounds: int = 3
    #: Issues taken off the board in Linear (moved to its backlog) that something on the board still waits on.
    parked: dict[str, Task] = field(default_factory=dict)
    _changed: dict[str, Task] = field(default_factory=dict, init=False, repr=False)

    # -- reading ---------------------------------------------------------------------------------

    def __getitem__(self, task_id: str) -> Task:
        try:
            return self.tasks[task_id]
        except KeyError:
            raise FlowError("That task is no longer on the board.") from None

    def pieces(self, task_id: str) -> list[Task]:
        return [t for t in self.tasks.values() if t.parent == task_id]

    def live_pieces(self, task_id: str) -> list[Task]:
        return [p for p in self.pieces(task_id) if p.status is not Status.CANCELED]

    def may_direct(self, by: str, task: Task) -> bool:
        """Whoever handed it out, and anyone above the person who has it."""
        return by == task.handed_by or self.org.is_below(task.assignee or task.handed_by, by)

    def ownerless(self, task: Task) -> bool:
        """Its assignee left the team, or it was made in Linear without one. Someone has to be chosen."""
        return task.assignee is None and task.status not in CLOSED and task.status not in (Status.DRAFT, Status.REVIEW)

    def open_blockers(self, task: Task) -> list[Task]:
        # One that was moved out of the board in Linear (to its backlog) is not done, so it still holds this.
        found = (self.tasks.get(b) or self.parked.get(b) for b in task.blocked_by)
        return [b for b in found if b is not None and b.status not in CLOSED]

    def waiting_on(self, task: Task, _seen: frozenset[str] = frozenset()) -> list[str]:
        """The people this task cannot move without right now, most useful first."""
        if task.status in CLOSED or task.id in _seen:  # Linear lets people link issues in a circle
            return []
        _seen |= {task.id}
        if self.ownerless(task):
            return [task.handed_by]
        if task.status is Status.DRAFT:
            return [task.handed_by]
        if task.status is Status.REVIEW:
            return [task.handed_by]
        if task.status is Status.DELEGATED:
            open_pieces = [p for p in self.pieces(task.id) if p.status not in CLOSED]
            return _unique(w for p in open_pieces for w in self.waiting_on(p, _seen)) or [task.assignee]
        blockers = self.open_blockers(task)
        if task.status is Status.INBOX and blockers:
            return _unique(w for b in blockers for w in self.waiting_on(b, _seen)) or [task.assignee]
        return [task.assignee] if task.assignee else [task.handed_by]

    def needs(self, person_id: str) -> list[Task]:
        """Tasks stopped until this person acts. Running work is not in here: it needs nobody."""
        out = []
        for task in self.tasks.values():
            mine = task.assignee == person_id
            if (task.status is Status.REVIEW or self.ownerless(task)) and task.handed_by == person_id:
                out.append(task)
            elif mine and task.status is Status.WRAP_UP:
                out.append(task)
            elif mine and task.status is Status.INBOX and not self.open_blockers(task):
                out.append(task)
        return out

    def may_start_alone(self, task: Task) -> bool:
        """Whether the assignee's Hermes may begin without a click."""
        return (
            task.status is Status.INBOX
            and task.assignee is not None
            and self.org[task.assignee].auto_start
            and not task.human_only
            and not self.open_blockers(task)
            and not self.live_pieces(task.id)
        )

    def may_follow_up_alone(self, task: Task) -> bool:
        """Whether the owner's Hermes may send the follow-ups it found without a click."""
        if task.assignee is None or not self.org[task.assignee].auto_follow_up:
            return False
        return self._last_sent_round(task.id) <= self.max_auto_rounds

    # -- going down ------------------------------------------------------------------------------

    @_action
    def launch(self, by: str, title: str, brief: str = "", assignee: str | None = None,
               human_only: bool = False) -> None:
        """Anyone may start something. With no assignee it lands with the person who asked, to plan."""
        to = assignee or by
        self._check_hand(by, to)
        self._put(Task(self.new_id(), _title(title), by, to, brief.strip(), human_only=human_only))

    @_action
    def plan(self, by: str, task_id: str, drafts: Iterable[Draft]) -> None:
        """Replace the unsent pieces of a plan. Pieces already sent are never touched."""
        task = self.mine(by, task_id, Status.INBOX, Status.DELEGATED, Status.WRAP_UP)
        drafts = list(drafts)
        for old in self.pieces(task_id):
            if old.status is Status.DRAFT:
                self._put(replace(old, status=Status.CANCELED))
        round_ = self._last_sent_round(task_id) + 1
        ids = [self.new_id() for _ in drafts]
        for index, draft in enumerate(drafts):
            if any(a == index or not 0 <= a < len(drafts) for a in draft.after):
                raise FlowError(f"“{draft.title}” waits on a piece that is not in this plan.")
            if draft.assignee is not None:
                self._check_hand(by, draft.assignee)
            self._put(Task(ids[index], _title(draft.title), by, draft.assignee, draft.brief.strip(), task.id,
                           Status.DRAFT, draft.human_only, tuple(ids[a] for a in draft.after), round_))
        _refuse_cycle({i: self.tasks[i].blocked_by for i in ids})

    @_action
    def assign(self, by: str, task_id: str, to: str) -> None:
        """Choose or change who gets a piece, until that person has started on it. Work nobody has can always go on."""
        task = self[task_id]
        if not self.may_direct(by, task):
            raise FlowError("Only the person who handed this out, or someone above its assignee, can reassign it.")
        untouched = task.status in (Status.DRAFT, Status.INBOX) and not self.live_pieces(task_id)
        if not untouched and not self.ownerless(task):
            raise FlowError("Work on this has already started.")
        self._check_hand(by, to)
        self._put(replace(task, assignee=to, status=Status.INBOX if task.status is Status.WORKING else task.status))

    @_action
    def send(self, by: str, task_id: str) -> None:
        """Hand out every drafted piece at once."""
        task = self.mine(by, task_id, Status.INBOX, Status.DELEGATED, Status.WRAP_UP)
        self._check_ready(task)
        drafts = [p for p in self.pieces(task_id) if p.status is Status.DRAFT]
        if not drafts:
            raise FlowError("There is nothing to send yet.")
        missing = [d.title for d in drafts if d.assignee is None]
        if missing:
            raise FlowError(f"Choose who gets “{missing[0]}” first.")
        for draft in drafts:
            if draft.assignee not in self.org.people:
                raise FlowError(f"Whoever was chosen for “{draft.title}” is no longer on the team. Choose again.")
            self._check_hand(by, draft.assignee)  # the org chart may have changed since it was planned
            # A piece dropped from the plan was never handed out, so nothing can wait on it.
            waits = tuple(b for b in draft.blocked_by if self[b].status is not Status.CANCELED)
            self._put(replace(draft, status=Status.INBOX, blocked_by=waits))
        sent = max(d.round for d in drafts)
        self._put(replace(task, status=Status.DELEGATED, note="", last_round=max(task.last_round, sent)))

    @_action
    def decline(self, by: str, task_id: str, reason: str) -> None:
        """Give a task back before starting it, so the person who handed it out can choose again."""
        task = self.mine(by, task_id, Status.INBOX)
        if task.handed_by == by:
            raise FlowError("This one is yours. Cancel it instead.")
        if not reason.strip():
            raise FlowError("Say why, so it can be reassigned.")
        self._put(replace(task, status=Status.REVIEW, note=reason.strip(), result=""))

    # -- doing it --------------------------------------------------------------------------------

    @_action
    def start(self, by: str, task_id: str, *, agent: bool = False) -> None:
        task = self.mine(by, task_id, Status.INBOX)
        self._check_ready(task)
        if agent and task.human_only:
            raise FlowError("Only a person can do this one.")
        if self.live_pieces(task_id):
            raise FlowError("This is being split up. Send the pieces, or clear the plan first.")
        self._put(replace(task, status=Status.WORKING, run=self.new_id() if agent else ""))

    @_action
    def stop(self, by: str, task_id: str, run: str | None = None) -> None:
        """Take a task back from an agent (or yourself) without finishing it. With ``run``, only from that agent."""
        if run is not None and self[task_id].run != run:
            return
        self._put(replace(self.mine(by, task_id, Status.WORKING), status=Status.INBOX))

    # -- coming back up --------------------------------------------------------------------------

    @_action
    def finish(self, by: str, task_id: str, result: str) -> None:
        """Hand finished work back. Work you gave yourself needs nobody's approval.

        The person has the last word: follow-ups their agent proposed and they never sent are dropped.
        """
        task = self.mine(by, task_id, Status.WORKING, Status.WRAP_UP)
        for piece in self.live_pieces(task_id):
            if piece.status is not Status.DRAFT and piece.status is not Status.DONE:
                raise FlowError(f"“{piece.title}” is not finished yet.")
            if piece.status is Status.DRAFT:
                self._put(replace(piece, status=Status.CANCELED))
        alone = task.handed_by == by
        self._put(replace(task, status=Status.DONE if alone else Status.REVIEW, result=result.strip(), note=""))
        if alone:
            self._roll_up(task.parent)

    @_action
    def approve(self, by: str, task_id: str) -> None:
        task = self._review(by, task_id)
        if task.note:
            raise FlowError("This was handed back unfinished. Reassign or cancel it.")
        self._put(replace(task, status=Status.DONE))
        self._roll_up(task.parent)

    @_action
    def send_back(self, by: str, task_id: str, note: str) -> None:
        """Return reviewed work to the same person with what is missing."""
        task = self._review(by, task_id)
        if not note.strip():
            raise FlowError("Say what is missing.")
        # A task that was split up goes back to wrap-up: its owner adds pieces instead of starting over.
        split = any(p.status is Status.DONE for p in self.pieces(task_id))
        self._put(replace(task, status=Status.WRAP_UP if split else Status.INBOX, note=note.strip()))

    @_action
    def redirect(self, by: str, task_id: str, to: str) -> None:
        """Give a declined task to someone else."""
        task = self._review(by, task_id)
        self._check_hand(by, to)
        self._put(replace(task, status=Status.INBOX, assignee=to, note=""))

    @_action
    def cancel(self, by: str, task_id: str) -> None:
        """Stop a task and everything under it."""
        task = self[task_id]
        if not self.may_direct(by, task):
            raise FlowError("Only the person who handed this out, or someone above its assignee, can cancel it.")
        if task.status in CLOSED:
            raise FlowError("This is already closed.")
        stack = [task]
        while stack:
            current = stack.pop()
            if current.status not in CLOSED:
                self._put(replace(current, status=Status.CANCELED))
            stack.extend(self.pieces(current.id))
        self._roll_up(task.parent)

    @_action
    def settle(self) -> None:
        """Catch up with pieces that were closed or reopened outside the board, straight in Linear."""
        for task in list(self.tasks.values()):
            if task.status is Status.WRAP_UP and any(p.status not in CLOSED and p.status is not Status.DRAFT
                                                     for p in self.pieces(task.id)):
                self._put(replace(task, status=Status.DELEGATED))
            self._roll_up(task.id)

    # -- internals -------------------------------------------------------------------------------

    def _roll_up(self, parent_id: str | None) -> None:
        """When the last open piece closes, the owner checks the whole. It never closes by itself."""
        if parent_id not in self.tasks:  # nothing above it, or what was above it was closed in Linear
            return
        parent = self[parent_id]
        # Unsent drafts are only on their planner's computer; counting them would split the board in two.
        pieces = [p for p in self.pieces(parent_id) if p.status is not Status.DRAFT]
        if parent.status is not Status.DELEGATED or any(p.status not in CLOSED for p in pieces):
            return
        # Everything canceled: nothing was achieved, so the owner decides again from the start.
        any_done = any(p.status is Status.DONE for p in pieces)
        self._put(replace(parent, status=Status.WRAP_UP if any_done else Status.INBOX))

    def _last_sent_round(self, task_id: str) -> int:
        return max([self[task_id].last_round, *(p.round for p in self.pieces(task_id)
                                                 if p.status not in (Status.DRAFT, Status.CANCELED))])

    def mine(self, by: str, task_id: str, *allowed: Status) -> Task:
        task = self[task_id]
        if task.assignee != by:
            raise FlowError("This task is not yours.")
        if task.status not in allowed:
            raise FlowError("This task has moved on. Refresh to see where it is.")
        return task

    def _review(self, by: str, task_id: str) -> Task:
        task = self[task_id]
        if task.handed_by != by:
            raise FlowError("Only the person who handed this out can review it.")
        if task.status is not Status.REVIEW:
            raise FlowError("This is not waiting for review.")
        return task

    def _check_ready(self, task: Task) -> None:
        if blockers := self.open_blockers(task):
            raise FlowError(f"This waits on “{blockers[0].title}”.")

    def _check_hand(self, by: str, to: str) -> None:
        if not self.org.can_hand_to(by, to):
            raise FlowError(f"You can hand work to people below you or on your own level, not to {self.org[to].name}.")

    def _put(self, task: Task) -> None:
        self.tasks[task.id] = self._changed[task.id] = task


def _title(text: str) -> str:
    title = " ".join(text.split())
    if not title:
        raise FlowError("Give it a title.")
    return title


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _refuse_cycle(edges: Mapping[str, tuple[str, ...]]) -> None:
    settled: set[str] = set()
    remaining = dict(edges)
    while remaining:
        free = [i for i, after in remaining.items() if all(a in settled for a in after)]
        if not free:
            raise FlowError("These pieces wait on each other in a circle.")
        settled.update(free)
        for i in free:
            del remaining[i]
