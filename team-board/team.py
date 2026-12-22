"""One person's Hermes taking part in a team's board: clicks, its own agents, and what it does by itself."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from .agents import Runs
from .flow import Board, Draft, FlowError, Status, Task
from .linear_api import LinearError
from .mind import Mind, run_prompt
from .store import LinearStore
from .view import render

logger = logging.getLogger(__name__)

#: How often Linear is read, and how often a quiet Hermes says it is still here.
REFRESH_SECONDS = 15
HEARTBEAT_SECONDS = 60


def drafts_from(raw: object) -> list[Draft]:
    """The page's plan editor, as drafts."""
    return [Draft(str(d.get("title", "")), str(d.get("brief", "")), d.get("assignee") or None,
                  d.get("human_only") is True, tuple(int(n) for n in d.get("after", ())))
            for d in (raw if isinstance(raw, list) else [])]


def click(board: Board, me: str, action: str, task: str, args: dict) -> list[Task]:
    """The plain actions: each is one rule in ``flow.py``."""
    text, to = str(args.get("text", "")), str(args.get("to", ""))
    match action:
        case "plan":
            return board.plan(me, task, drafts_from(args.get("drafts")))
        case "send":
            return board.send(me, task)
        case "agent" | "swarm" | "self":
            return board.start(me, task)
        case "stop":
            return board.stop(me, task)
        case "finish":
            return board.finish(me, task, text or "Done.")
        case "approve":
            return board.approve(me, task)
        case "send_back":
            return board.send_back(me, task, text)
        case "decline":
            return board.decline(me, task, text)
        case "assign":
            return board.assign(me, task, to)
        case "redirect":
            return board.redirect(me, task, to)
        case "cancel":
            return board.cancel(me, task)
    raise FlowError("That action does not exist.")


@dataclass(frozen=True, slots=True)
class Switches:
    auto_start: bool = False
    auto_follow_up: bool = False


class LinearTeam:
    def __init__(self, store: LinearStore, mind: Mind, runs: Runs, *, switches: Callable[[], Switches],
                 advice: dict[str, dict], keep_advice: Callable[[dict], None],
                 spawn: Callable[[Callable[[], None]], None], clock: Callable[[], float] = time.time):
        self._store, self._mind, self._runs, self._switches = store, mind, runs, switches
        self._advice, self._keep_advice, self._spawn, self._clock = advice, keep_advice, spawn, clock
        self._lock = threading.RLock()
        self._board: Board | None = None
        self._problem = ""
        self._next_read = self._next_report = 0.0
        self._reported: tuple | None = None
        #: Task -> what this person's model is doing with it now.
        self._thinking: dict[str, str] = {}

    # -- what the page calls ---------------------------------------------------------------------

    def view(self, _person: str = "") -> dict:
        with self._lock:
            self._refresh()
            self._think()
            return self._render()

    def act(self, _person: str, action: str, task: str | None, args: dict) -> dict:
        with self._lock:
            self._refresh(now=True)
            board, me, launches, interrupt = self._board, self._store.me, [], []
            if action == "launch":
                changed = board.launch(me, str(args.get("title", "")), str(args.get("brief", "")),
                                       args.get("assignee") or None, args.get("human_only") is True)
                self._store.save(changed)
                if args.get("plan") is True:
                    self._split(changed[0])
            elif task is None:
                raise FlowError("Pick a task first.")
            elif action == "divvy":
                self._split(board.mine(me, task, Status.INBOX, Status.DELEGATED, Status.WRAP_UP))
            else:
                changed = click(board, me, action, task, args)
                self._store.save(changed)
                if action in ("agent", "swarm"):
                    launches.append(self._launch(board[task], swarm=action == "swarm"))
                closed = [t.id for t in changed if t.status is not Status.WORKING and t.assignee == me]
                interrupt = [s for t in closed if (s := self._runs.end(t))]
            self._think()
            return {**self._render(), "launch": launches, "interrupt": interrupt}

    def tick(self) -> dict:
        """Called every few seconds while Desktop is open: say hello, and start what may start by itself."""
        with self._lock:
            self._refresh()
            launches = []
            if self._board is not None and not self._problem:
                self._report()
                for task in [t for t in self._board.tasks.values()
                             if t.assignee == self._store.me and self._board.may_start_alone(t)]:
                    self._store.save(self._board.start(self._store.me, task.id))
                    launches.append(self._launch(self._board[task.id], swarm=False))
            self._think()
            return {"launch": launches}

    def attach(self, task: str, session: str) -> None:
        self._runs.attach(session, task, self._store.me)

    def finish_from(self, session: str, result: str) -> str:
        """The agent hands its own task back."""
        task = self._runs.task_of(session)
        if task is None:
            raise FlowError("This chat was not started from the team board, so there is nothing to hand back.")
        with self._lock:
            self._refresh(now=True)
            self._store.save(self._board.finish(self._store.me, task, result))
            self._runs.end(task)
            done = self._board[task]
        if done.status is Status.DONE:
            return "Done. It was your own task, so nobody needs to approve it."
        return f"Handed back to {self._board.org[done.handed_by].name} for review."

    def set_role(self, person: str, manager: str | None, title: str, focus: list[str]) -> None:
        with self._lock:
            self._store.set_role(person, manager, title, focus)
            self._refresh(now=True)

    # -- keeping up ------------------------------------------------------------------------------

    def _refresh(self, *, now: bool = False) -> None:
        if now or self._clock() >= self._next_read:
            self._read(now)
        # My own switches are the ones set here, not the copy my teammates see in Linear.
        me, switches = self._store.me, self._switches()
        self._board.org.people[me] = replace(self._board.org[me], auto_start=switches.auto_start,
                                             auto_follow_up=switches.auto_follow_up)

    def _read(self, must: bool) -> None:
        try:
            self._board = self._store.load()
            self._problem = ""
        except LinearError as exc:
            self._next_read = self._clock() + (exc.retry_after or REFRESH_SECONDS)
            self._problem = str(exc)
            if must or self._board is None:
                raise
            return  # the page keeps showing the last board, and says it is behind
        self._next_read = self._clock() + REFRESH_SECONDS

    def _report(self) -> None:
        switches = self._switches()
        state = (switches, self._runs.version)
        now = self._clock()
        due = now >= self._next_report or (state != self._reported and now >= self._next_report - HEARTBEAT_SECONDS
                                           + REFRESH_SECONDS)
        if due:
            self._store.report(auto_start=switches.auto_start, auto_follow_up=switches.auto_follow_up,
                               runs=self._runs.snapshot()[0])
            self._reported, self._next_report = state, now + HEARTBEAT_SECONDS

    def _render(self) -> dict:
        me = self._store.me
        mine, sessions, idle = self._runs.snapshot()
        others = [r for r in self._store.runs() if r["person"] != me]
        online = {**self._store.online(), me: True}
        switches = self._switches()
        view = render(self._board, me, [*mine, *others], online, {t: a for t in self._board.tasks
                                                                  if (a := self._advice.get(self._key(t)))})
        for task in view["tasks"]:
            task["session"] = sessions.get(task["id"])
            task["thinking"] = self._thinking.get(task["id"])
            if task["id"] in idle and task["status"] == "working":
                view["needs"].append(task["id"])
        view["switches"] = {"auto_start": switches.auto_start, "auto_follow_up": switches.auto_follow_up}
        view["problem"] = self._problem
        return view

    def _launch(self, task: Task, *, swarm: bool) -> dict:
        return {"task": task.id, "title": task.title, "prompt": run_prompt(self._board, task, swarm=swarm)}

    # -- thinking --------------------------------------------------------------------------------

    def _key(self, task_id: str) -> str:
        """Names one state of a task, so each is checked once and a changed one is checked again."""
        task = self._board[task_id]
        sent = sorted(p.id for p in self._board.pieces(task_id) if p.status not in (Status.DRAFT, Status.CANCELED))
        return f"{task_id}:{task.status.value}:{hash_text(task.result + '|'.join(sent))}"

    def _think(self) -> None:
        """Check whatever came back to this person, once."""
        if self._board is None:
            return
        me = self._store.me
        for task in list(self._board.tasks.values()):
            if task.id in self._thinking or self._key(task.id) in self._advice:
                continue
            if task.status is Status.REVIEW and task.handed_by == me and not task.note:
                self._check(task, whole=False)
            elif task.status is Status.WRAP_UP and task.assignee == me:
                self._check(task, whole=True)

    def _split(self, task: Task) -> None:
        if task.id in self._thinking:
            return
        board, me = self._board, self._store.me

        def work() -> None:
            drafts = self._mind.split(board, me, task)
            with self._lock:
                self._refresh(now=True)
                self._store.save(self._board.plan(me, task.id, drafts))

        self._in_background(task.id, "splitting", work)

    def _check(self, task: Task, *, whole: bool) -> None:
        board, me, key = self._board, self._store.me, self._key(task.id)

        def work() -> None:
            check = (self._mind.check_whole if whole else self._mind.check_piece)(board, me, task)
            with self._lock:
                self._refresh(now=True)
                if self._key(task.id) != key:
                    return  # it moved on while we were reading
                if check.follow_ups:
                    self._store.save(self._board.plan(me, task.id, check.follow_ups))
                    if self._board.may_follow_up_alone(self._board[task.id]):
                        self._store.save(self._board.send(me, task.id))
                self._remember(key, {"ok": check.ok, "text": check.text})

        self._in_background(task.id, "checking", work)

    def _remember(self, key: str, advice: dict) -> None:
        live = {self._key(t) for t in self._board.tasks} | {key}
        self._advice = {k: v for k, v in self._advice.items() if k in live} | {key: advice}
        self._keep_advice(self._advice)

    def _in_background(self, task: str, doing: str, work: Callable[[], None]) -> None:
        self._thinking[task] = doing
        key = self._key(task)

        def run() -> None:
            try:
                work()
            except (FlowError, LinearError) as exc:
                self._give_up(key, str(exc))
            except Exception:
                logger.exception("Team Board: %s failed", doing)
                self._give_up(key, "Your agent could not do this. You can still decide it yourself, or ask again.")
            finally:
                with self._lock:
                    self._thinking.pop(task, None)

        self._spawn(run)

    def _give_up(self, key: str, reason: str) -> None:
        # Kept like an answer, so a failing model is not called again every few seconds.
        with self._lock:
            self._advice = {**self._advice, key: {"ok": None, "text": reason}}


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]
