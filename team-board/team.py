"""One person's Hermes taking part in a team's board: clicks, its own agents, and what it does by itself."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from .agents import Runs
from .flow import CLOSED, Board, Draft, FlowError, Status, Task
from .linear_api import LinearError
from .mind import Mind, facts, run_prompt
from .store import LinearStore
from .view import render

logger = logging.getLogger(__name__)

#: How often Linear is read, and how often a quiet Hermes says it is still here.
REFRESH_SECONDS = 15
#: Of the 2,500 requests an hour Linear allows each person, what reading the board may use. The rest is for clicks.
READS_PER_HOUR = 1500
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
            return board.start(me, task, agent=action != "self")
        case "stop":
            return board.stop(me, task, args.get("run"))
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


class Memory(Protocol):
    """A little storage on this computer: ``ctx.state`` in Hermes."""

    def get(self, key: str, default: object = None) -> object: ...
    def set(self, key: str, value: object) -> None: ...


class LinearTeam:
    def __init__(self, store: LinearStore, mind: Mind, runs: Runs, *, memory: Memory, switches: Callable[[], Switches],
                 spawn: Callable[[Callable[[], None]], None], clock: Callable[[], float] = time.time,
                 owner: Memory | None = None):
        self._store, self._mind, self._runs, self._switches = store, mind, runs, switches
        self.number = 0  # which Connect made it
        #: Whose board this Hermes's is, and on which team: kept for the whole computer, not per team.
        self._owner = owner if owner is not None else memory
        self._elsewhere: LinearError | None = None
        self._retired = False
        store.gate = self._belongs_here
        self._memory, self._spawn, self._clock = memory, spawn, clock
        self._lock = threading.RLock()
        self._board: Board | None = None
        self._problem = ""
        self._next_read = self._next_report = 0.0
        self._reported: tuple | None = None
        # What this computer keeps for the person signed in, by who Linear says they are: a new key for the same
        # person finds it again, and another person on this computer never sees it. Loaded at the first read.
        self._kept_for = ""
        self._advice: dict[str, dict] = {}
        #: Tasks this person took in hand (planned, or stopped the agent on). Those never start by themselves.
        self._held: set[str] = set()
        #: Task -> what this person's model is doing with it now.
        self._thinking: dict[str, str] = {}
        #: Results agents handed in while Linear could not confirm the task was still theirs: claim -> result.
        self._hand_ins: dict[str, str] = {}
        self._board_of = ""

    # -- what the page calls ---------------------------------------------------------------------

    def view(self, _person: str = "") -> dict:
        self._here()
        with self._lock:
            self._refresh()
            self._think()
            return self._render()

    def act(self, _person: str, action: str, task: str | None, args: dict) -> dict:
        self._here()
        with self._lock:
            try:
                self._refresh(now=True)
            except LinearError as exc:
                raise LinearError(f"{exc} Nothing was changed, so try again in a moment.") from exc
            board, me = self._board, self._store.me
            if action == "launch":
                changed = board.launch(me, str(args.get("title", "")), str(args.get("brief", "")),
                                       args.get("assignee") or None, args.get("human_only") is True)
                if args.get("plan") is True:
                    self._hold(changed[0].id)
                self._save(changed)
                if args.get("plan") is True:
                    self._split(changed[0])
            elif task is None:
                raise FlowError("Pick a task first.")
            elif args.get("seen") and task in board.tasks and version(board, board[task]) != args["seen"]:
                # The click was made on the page as it was; acting on what changed since would surprise.
                raise FlowError("This changed since you looked at it. Here it is as it is now.")
            elif action == "divvy":
                mine = board.mine(me, task, Status.INBOX, Status.DELEGATED, Status.WRAP_UP)
                self._hold(task)
                self._split(mine)
            elif action in ("agent", "swarm"):
                self._hold(task)  # started by hand: what happens to it next is the person's call too
                self._begin(board[task], swarm=action == "swarm")
                self._read_soon()
            elif action == "stop" and args.get("session") and not self._runs.held_by(str(args.get("run")), args["session"]):
                return {**self._render(), **self._for_the_page()}  # another chat holds it: that one keeps going
            else:
                changed = click(board, me, action, task, args)
                if action in ("plan", "send", "stop"):
                    self._hold(task)
                self._save(changed)
                self._drop_lost_runs()
            self._think()
            return {**self._render(), **self._for_the_page()}

    def tick(self) -> dict:
        """Called every few seconds while Desktop is open: say hello, and start what may start by itself."""
        self._here()
        with self._lock:
            try:
                self._refresh()
                started = False
                while not self._problem and (ready := self._startable()):
                    try:
                        self._begin(ready[0], swarm=False)
                        started = True
                    except LinearError as exc:
                        if not exc.refused:
                            raise
                        # It moved on in Linear meanwhile. Nobody clicked anything, so there is nothing to say.
                        self._problem, started = "", True  # read again, which also forgets the start
                        break
                if started:
                    self._read_soon()
                if not self._problem:
                    self._report()
            except Elsewhere:
                raise
            except LinearError as exc:
                self._problem = str(exc)
            if self._board is not None:
                self._think()
            return self._for_the_page()

    def attach(self, run: str, session: str) -> bool:
        """Whether this chat may start on it. Only once Linear has just confirmed the task is still this start's."""
        self._here()
        with self._lock:
            try:
                self._refresh(now=True)
            except LinearError:
                return False  # the start is kept and offered again later
            # Reading Linear just now already ended every start whose task is no longer this start's. One whose task
            # now waits on something is kept, and offered again once it is free.
            task = self._runs.start_task(run)
            if task in self._board.tasks and self._board.open_blockers(self._board[task]):
                return False
            return self._runs.attach(run, session)

    def finish_from(self, session: str, result: str) -> str:
        """The agent hands its own task back. Nothing is written until Linear confirms it is still this agent's."""
        self._here()
        if not self._store.me:  # just restarted: learn who is signed in first
            with self._lock:
                self._refresh(now=True)
        run = self._runs.claim_of(session, self._store.me)
        if run is None:
            raise FlowError("This chat has no team board task: it was not started from the board, or its task was "
                            "taken back. There is nothing to hand in.")
        with self._lock:
            try:
                self._refresh(now=True)
            except LinearError:
                if self._board is None:
                    raise
                self._hand_ins[run] = result
                self._keep("hand_ins", self._hand_ins)
                self._runs.end({run}, stop=False)
                return "Saved on this computer. The board hands it in as soon as Linear answers. Do not call this again."
            task = next((t for t in self._mine_working() if t.run == run), None)
            if task is None:
                raise FlowError("This task was taken back, so the result was not handed in.")
            self._save(self._board.finish(self._store.me, task.id, result))
            self._runs.end({run}, stop=False)
            if self._problem:
                return "Saved on this computer. The board hands it in as soon as Linear answers. Do not call this again."
            done = self._board[task.id]
        if done.status is Status.DONE:
            return "Done. It was your own task, so nobody needs to approve it."
        return f"Handed back to {self._board.org[done.handed_by].name} for review."

    def set_role(self, person: str, manager: str | None, title: str, focus: list[str]) -> None:
        self._here()
        with self._lock:
            self._refresh(now=True)  # learns who is signed in, and refuses if this Hermes is someone else's
            self._store.set_role(person, manager, title, focus)
            self._refresh(now=True)

    # -- agents ----------------------------------------------------------------------------------

    def _startable(self) -> list[Task]:
        return [t for t in self._board.tasks.values() if t.assignee == self._store.me
                and t.id not in self._held and t.id not in self._thinking and self._board.may_start_alone(t)]

    def _begin(self, task: Task, *, swarm: bool) -> None:
        changed = self._board.start(self._store.me, task.id, agent=True)
        # Noted here first: if the answer from Linear is lost, the next read tells whether this start counts.
        self._runs.start(changed[0].run, task.id, self._store.me, swarm=swarm)
        self._save(changed)

    def _mine_working(self) -> list[Task]:
        return [t for t in self._board.tasks.values()
                if t.status is Status.WORKING and t.assignee == self._store.me and t.run]

    def _drop_lost_runs(self) -> None:
        """Stop agents on work that was stopped, reassigned, canceled or closed, here or anywhere else.

        The other way round too: work shown as running with an agent this Hermes never started (two clicks crossed
        in Linear) goes back to its person, rather than looking busy forever.
        """
        working = {t.run: t for t in self._mine_working()}
        self._runs.end(self._runs.claims(self._store.me) - working.keys())
        for run, task in working.items():
            try:
                if run in self._hand_ins:
                    self._save(self._board.finish(self._store.me, task.id, self._hand_ins[run]))
                elif run not in self._runs.claims(self._store.me):
                    self._save(self._board.stop(self._store.me, task.id))
            except (FlowError, LinearError) as exc:
                if isinstance(exc, LinearError) and (not exc.refused or exc.retry_after is not None):
                    return  # Linear is away, or asked to wait: everything not yet handed in is kept for later
                # Never retried: it would fail again on every read and stand in the way of everything else. Never
                # started over either: the person looks first.
                self._problem = (f"Your agent's result for “{task.title}” could not be handed in. {exc} "
                                 "It is still in the agent's chat.")
                self._hold(task.id)
            self._hand_ins.pop(run, None)
        # Whatever is left was taken back meanwhile, so there is nothing to hand it in to.
        self._hand_ins = {}
        self._keep("hand_ins", {})

    def _for_the_page(self) -> dict:
        """Chats to open and chats to stop. Nothing is opened before Linear has confirmed whose task it is."""
        starts = [] if self._problem or self._next_read == 0.0 else self._runs.offer(self._store.me)
        # A start whose task now waits on something is offered again once it is free.
        starts = [(run, task, swarm) for run, task, swarm in starts if not self._board.open_blockers(self._board[task])]
        return {"interrupt": self._runs.stops(self._store.me), "launch": [
            {"run": run, "task": task, "title": self._board[task].title, "board": self._store.team,
             "prompt": run_prompt(self._board, self._board[task], swarm=swarm)} for run, task, swarm in starts]}

    def _belongs_here(self, me: str, name: str = "") -> None:
        """Asked by the store as soon as Linear says who the key belongs to, before anything is read further, replayed
        or written: a board that is someone else's refuses everything, every time."""
        if busy := busy_elsewhere(self._owner, self._runs, self._store.team, me):
            self._elsewhere = busy
            raise busy
        self._elsewhere = None
        owner = self._owner.get("owner")
        if not owner or (owner["team"], owner["name"]) != (self._store.team, name or owner["name"]):
            self._owner.set("owner", {"team": self._store.team, "viewer": me, "name": name or me})

    def replace(self, check: Callable[[], None], *, moving: bool = False) -> None:
        """Hand over to a new connection: `check` runs while nothing of this one is in flight, and once it passes,
        this connection reads and writes nothing more. A move to another team also waits until nothing of this
        team's is left to send: no change still on its way to Linear, no result still to hand in."""
        with self._lock:
            if moving and (self._store.sending() or self._hand_ins):
                raise LinearError("Some of your work on this team is still being sent to Linear. Wait until Linear "
                                  "answers, then move the board.", refused=True)
            check()
            self._retired = True

    def _here(self) -> None:
        """Refuse at once while this Hermes is someone else's (no Linear call needed to say so again)."""
        if self._elsewhere is not None:
            self._belongs_here(self._store.me)

    def ensure_here(self) -> None:
        """For changes made outside the board (the switches): only once Linear has just said who is signed in, they
        are on the team, and this Hermes is theirs."""
        with self._lock:
            self._here()  # known already: refuse without asking Linear again
            self._refresh(now=True)
            self._here()

    @property
    def team_id(self) -> str:
        return self._store.team

    def retire(self) -> None:
        """A newer connection took over: nothing this one still has going may read or write any more."""
        self.replace(lambda: None)

    def _keep(self, name: str, value: object) -> None:
        self._memory.set(f"{self._kept_for}:{name}", value)

    def _load_kept(self) -> None:
        """Open what was kept for the person Linear just said is signed in."""
        me = self._store.me
        if me == self._kept_for:
            return
        self._kept_for = me
        self._advice = dict(self._memory.get(f"{me}:advice", {}))
        self._held = set(self._memory.get(f"{me}:held", []))
        self._hand_ins = dict(self._memory.get(f"{me}:hand_ins", {}))
        self._thinking = {}

    def _hold(self, task: str) -> None:
        self._held.add(task)
        self._keep("held", sorted(self._held))

    # -- keeping up ------------------------------------------------------------------------------

    def _save(self, changed: list[Task]) -> None:
        try:
            self._store.save(changed)
        except LinearError as exc:
            if exc.refused:
                self._next_read = 0.0  # what is on screen is not what Linear has
                raise
            self._next_read = self._clock() + (exc.retry_after or REFRESH_SECONDS)
            self._problem = f"{exc} Your change is kept on this computer and will be sent by itself."

    def _read_soon(self) -> None:
        """Check a start against Linear. If that cannot be done now, a later read does it."""
        if not self._problem:
            self._next_read = 0.0
            self._refresh()

    def _refresh(self, *, now: bool = False) -> None:
        # Every read and write starts here: a replaced connection does neither, not even tidying what is kept here.
        if self._retired:
            raise Replaced("The board was connected again meanwhile. Ask again if you still want this.")
        if now or self._clock() >= self._next_read:
            self._read(now)
        if self._board is None:
            raise LinearError(self._problem)
        # My own switches are the ones set here, not the copy my teammates see in Linear.
        me, switches = self._store.me, self._switches()
        self._board.org.people[me] = replace(self._board.org[me], auto_start=switches.auto_start,
                                             auto_follow_up=switches.auto_follow_up)

    def _read(self, must: bool) -> None:
        try:
            self._board = self._store.load()
            self._board_of = self._store.me
            self._problem = ""
            self._load_kept()
            if rejected := self._store.rejected:
                self._store.rejected = None
                self._problem = f"Your earlier change to {rejected[0]} was not saved. {rejected[1]}"
                for task in rejected[2]:  # never quietly started over: the person looks first
                    self._hold(task)
        except Elsewhere:
            self._board = None
            raise
        except LinearError as exc:
            if self._store.me != self._board_of:
                self._board = None  # another Linear account: nothing from the last one may show

            self._next_read = self._clock() + (exc.retry_after or REFRESH_SECONDS)
            if must or self._board is None:
                self._problem = self._problem or str(exc)
                raise
            self._problem = self._problem or f"{exc} This is the board as last seen. It catches up by itself."
            return
        self._next_read = self._clock() + self._interval()
        self._drop_lost_runs()
        held = {t for t in self._held if t in self._board.tasks and self._board[t].assignee == self._store.me
                and self._board[t].status not in CLOSED}
        if held != self._held:
            self._held = held
            self._keep("held", sorted(held))

    def _interval(self) -> float:
        """Every 15 seconds, or less often on a board so large that reading it would use up Linear's hourly limit."""
        return max(REFRESH_SECONDS, 3600 * self._store.pages_per_read / READS_PER_HOUR)

    def _report(self) -> None:
        switches = self._switches()
        state = (switches, self._runs.version)
        now = self._clock()
        due = now >= self._next_report or (state != self._reported and now >= self._next_report - HEARTBEAT_SECONDS
                                           + REFRESH_SECONDS)
        if due:
            self._store.report(auto_start=switches.auto_start, auto_follow_up=switches.auto_follow_up,
                               runs=self._runs.snapshot(self._store.me)[0])
            self._reported, self._next_report = state, now + HEARTBEAT_SECONDS

    def _render(self) -> dict:
        me = self._store.me
        # Chats are only ever shown to the person whose they are.
        mine, sessions, idle = self._runs.snapshot(me)
        # A teammate's last report can be a moment old: only agents on tasks they are still working on are shown.
        others = [r for r in self._store.runs() if r["person"] != me and r["task"] in self._board.tasks
                  and self._board[r["task"]].status is Status.WORKING and self._board[r["task"]].assignee == r["person"]
                  and r.get("claim") and self._board[r["task"]].run == r["claim"]]
        online = {**self._store.online(), me: True}
        switches = self._switches()
        view = render(self._board, me, [*mine, *others], online, {t: a for t in self._board.tasks
                                                                  if (a := self._advice.get(self._key(t)))})
        for task in view["tasks"]:
            task["version"] = version(self._board, self._board[task["id"]])
            task["session"] = sessions.get(task["id"])
            task["thinking"] = self._thinking.get(task["id"])
            if task["id"] in idle and task["status"] == "working":
                view["needs"].append(task["id"])
        view["switches"] = {"auto_start": switches.auto_start, "auto_follow_up": switches.auto_follow_up}
        view["problem"] = self._problem
        view["board"] = self._store.team  # sent back with every change, so none lands on another board
        view["connection"] = self.number  # rises with every Connect: the page never shows an older board
        return view

    # -- thinking --------------------------------------------------------------------------------

    def _key(self, task_id: str) -> str:
        """Names one state of a task, so each is checked once and a changed one is checked again."""
        task = self._board[task_id]
        return f"{task_id}:{task.status.value}:{hash_text(json.dumps(facts(self._board, task)))}"

    def _plan_key(self, task_id: str) -> tuple:
        if task_id not in self._board.tasks:
            return ()
        return self._key(task_id), [p.id for p in self._board.live_pieces(task_id) if p.status is Status.DRAFT]

    def _think(self) -> None:
        """Check whatever came back to this person, once."""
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
        board, me, before = self._board, self._store.me, self._plan_key(task.id)

        def work() -> None:
            drafts = self._mind.split(board, me, task)
            with self._lock:
                self._refresh(now=True)
                if self._plan_key(task.id) != before:
                    raise FlowError("This changed while your agent was planning it. Ask again if you still want a plan.")
                self._save(self._board.plan(me, task.id, drafts))

        self._in_background(task.id, "splitting", work)

    def _check(self, task: Task, *, whole: bool) -> None:
        board, me, key = self._board, self._store.me, self._key(task.id)

        def work() -> None:
            check = (self._mind.check_whole if whole else self._mind.check_piece)(board, me, task)
            with self._lock:
                self._refresh(now=True)
                if task.id not in self._board.tasks or self._key(task.id) != key:
                    return  # it moved on while we were reading
                drafts = lambda: [p.id for p in self._board.pieces(task.id) if p.status is Status.DRAFT]  # noqa: E731
                text = check.text
                if check.follow_ups and drafts():
                    # A plan is already waiting there, maybe the person's own: it is left as it is.
                    text += " Your agent suggested more follow-ups, but there is already a plan here, so it left that alone."
                elif check.follow_ups:
                    self._save(self._board.plan(me, task.id, check.follow_ups))
                    proposed = drafts()
                    if self._board.may_follow_up_alone(self._board[task.id]) and drafts() == proposed:
                        self._save(self._board.send(me, task.id))
                self._remember(key, {"ok": check.ok, "text": text})

        self._in_background(task.id, "checking", work)

    def _remember(self, key: str, advice: dict) -> None:
        live = {self._key(t) for t in self._board.tasks} | {key}
        self._advice = {k: v for k, v in self._advice.items() if k in live} | {key: advice}
        self._keep("advice", self._advice)

    def _in_background(self, task: str, doing: str, work: Callable[[], None]) -> None:
        self._thinking[task] = doing
        key = self._key(task)

        def give_up(reason: str) -> None:
            # Kept like an answer, so a failing model is not called again every few seconds. A plan that failed is
            # explained on the task as it is now; a check only ever speaks about the state it looked at.
            with self._lock:
                now = self._key(task) if doing == "splitting" and task in self._board.tasks else key
                self._advice = {**self._advice, now: {"ok": None, "text": reason}}

        def run() -> None:
            try:
                work()
            except (FlowError, LinearError) as exc:
                give_up(str(exc))
            except Exception:
                logger.exception("Team Board: %s failed", doing)
                give_up("Your agent could not do this. You can still decide it yourself, or ask again.")
            finally:
                with self._lock:
                    self._thinking.pop(task, None)

        try:
            self._spawn(run)
        except Exception:
            logger.exception("Team Board: %s could not start", doing)
            self._thinking.pop(task, None)
            give_up("Your agent could not do this. You can still decide it yourself, or ask again.")


class Replaced(FlowError):
    """A call reached a connection that Connect has just replaced; it did nothing, so it is safe to make again."""


class Elsewhere(LinearError):
    """This Hermes's team board belongs to someone else."""

    def __init__(self, name: str):
        super().__init__(f"This Hermes's team board is {name}'s. Put {name}'s Linear key back in Settings and connect "
                         "again, or use another Hermes profile for yourself.", refused=True)
        self.name = name


def busy_elsewhere(owner: Memory, runs: Runs, team: str, me: str) -> LinearError | None:
    """Why `me` may not use this Hermes's board on `team`, if they may not.

    A Hermes's board is the first person's who connects it, for good: one Hermes per person. That person may move it
    to another team once their agents here have finished.
    """
    bound = owner.get("owner")
    if not bound:
        return None
    if bound["viewer"] != me:
        return Elsewhere(bound["name"])
    if bound["team"] != team and runs.claims(me):
        # Kept, so nothing of theirs is lost; someone taken off the team asks to be added back to wrap up first.
        return LinearError("Your agents still have this team's tasks. Let them finish, or stop them, before moving the "
                           "board to another team (if you were taken off the team, ask to be added back first).",
                           refused=True)
    return None


def version(board: Board, task: Task) -> str:
    """Names what the person saw of a task, so a click on an older picture of it is not acted on."""
    return hash_text(json.dumps([task.title, task.brief, task.assignee, task.status.value, task.run, task.result,
                                 task.note, sorted(task.blocked_by),
                                 sorted((p.id, p.status.value) for p in board.live_pieces(task.id)
                                        if p.status is not Status.DRAFT)]))


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]
