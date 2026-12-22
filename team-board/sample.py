"""A sample company to try the board with: real rules, simulated colleagues and agents.

Nothing here talks to Linear or a model. You can view the board as anyone; the agents are scripted, finish
after a while, and the first round of engineering work always comes back with a gap so the follow-up loop shows.
"""

from __future__ import annotations

import itertools
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .agents import RUNNING, Run
from .flow import Board, Draft, FlowError, Org, Person, Status, Task
from .team import click
from .view import render

TEAM = (
    Person("alex", "Alex", "CEO"),
    Person("jordan", "Jordan", "Eng Lead", ("engineering", "app"), "alex"),
    Person("avery", "Avery", "Marketing & Branding Lead", ("brand", "launch", "marketing"), "alex"),
    Person("sam", "Sam", "Ops Lead", ("finance", "operations", "people"), "alex"),
    Person("casey", "Casey", "Engineer, Architecture", ("api", "architecture", "backend"), "jordan", auto_start=True),
    Person("taylor", "Taylor", "Engineer, UX", ("screens", "ux", "design"), "jordan"),
    Person("morgan", "Morgan", "Operations, Finance", ("budget", "finance"), "sam"),
    Person("riley", "Riley", "Operations, People", ("hiring", "people"), "sam"),
)
OFFLINE = frozenset({"riley"})

_PLANS: dict[str, tuple[Draft, ...]] = {
    "alex": (
        Draft("Build the mobile app", "iOS and Android, sharing one codebase.", "jordan"),
        Draft("Brand and launch", "Name, store listing, launch plan.", "avery"),
        Draft("Plan finances", "Budget, pricing and store fees.", "sam"),
    ),
    "jordan": (
        Draft("App architecture and API", "Auth, sync and the API the app calls.", "casey"),
        Draft("Screens and navigation", "Core flows, designed and built.", "taylor"),
        Draft("Test on real devices", "Oldest supported iPhone and Android.", "taylor", after=(0, 1)),
    ),
    "sam": (
        Draft("Build and store budget", "12 months, with store fees.", "morgan"),
        Draft("Hire a mobile contractor", "Interviews and contract.", "riley", human_only=True),
    ),
}
_GAPS = {
    "jordan": ("The API and screens work together, but nothing covers using the app without a connection.",
               (Draft("Offline mode", "Keep the last sync readable and queue edits.", "casey"),)),
}

#: (seconds in, agent, parent) and (seconds in, agent) for a swarm; a single agent is just the first row.
_SPAWNS = ((0, "main", None), (3, "a", "main"), (5, "b", "main"), (7, "c", "main"),
           (12, "a1", "a"), (15, "a2", "a"), (19, "c1", "c"))
_STOPS = ((26, "a1"), (30, "b"), (32, "a2"), (35, "a"), (37, "c1"), (41, "c"))
SWARM_SECONDS, AGENT_SECONDS = 46, 28


@dataclass
class _Live:
    run: Run
    swarm: bool
    ticks: int = 0


class SampleTeam:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self.era = ""  # set by the plugin: which run of Hermes this is
        self.reset()

    def reset(self) -> None:
        ids = itertools.count(1)
        self.board = Board(Org(TEAM), {}, lambda: f"TB-{next(ids)}")
        self._live: dict[str, _Live] = {}
        self._advice: dict[str, dict] = {}
        self._checked: set[str] = set()

    def view(self, me: str) -> dict:
        with self._lock:
            self._advance()
            online = {p.id: p.id not in OFFLINE for p in TEAM}
            return {**render(self.board, me, [live.run.public() for live in self._live.values()], online, self._advice),
                    "sample": True, "board": "sample", "connection": -1, "era": self.era}

    def act(self, me: str, action: str, task: str | None, args: dict) -> dict:
        with self._lock:
            self._advance()
            self._do(me, action, task, args)
        return self.view(me)

    def tick(self) -> dict:
        return {"interrupt": [], "launch": []}  # its agents are scripted, so there is never a chat to open

    def attach(self, run: str, session: str) -> bool:
        raise FlowError("The sample team has no real agents.")

    def finish_from(self, session: str, result: str) -> str:
        raise FlowError("The team board is showing its sample team, so there is nothing to hand back.")

    def set_role(self, person: str, manager: str | None, title: str, focus: list[str]) -> None:
        raise FlowError("The sample team cannot be edited. Connect Linear to set up your own.")

    # -- actions ---------------------------------------------------------------------------------

    def _do(self, me: str, action: str, task_id: str | None, args: dict) -> None:
        board = self.board
        if action == "launch":
            [task] = board.launch(me, str(args.get("title", "")), "", args.get("assignee") or None,
                                  args.get("human_only") is True)
            if args.get("plan") is True:
                self._propose(me, task)
            return
        if task_id is None:
            raise FlowError("Pick a task first.")
        task = board[task_id]
        if action == "divvy":
            self._propose(me, task)
            return
        changed = click(board, me, action, task_id, args)
        if action in ("agent", "swarm"):
            self._begin(me, task, swarm=action == "swarm")
        if action == "send":
            self._advice.pop(task_id, None)
        for done in changed:
            if done.status is not Status.WORKING:
                self._end(done.id)

    def _propose(self, me: str, task: Task) -> None:
        drafts = _PLANS.get(me) or (Draft(f"{task.title}: first half", assignee=me),
                                    Draft(f"{task.title}: second half", assignee=me))
        self.board.plan(me, task.id, drafts)

    def _begin(self, who: str, task: Task, *, swarm: bool) -> None:
        self._live[task.id] = _Live(Run.begin(task.id, who, "main", self._clock()), swarm)

    def _end(self, task_id: str) -> None:
        self._live.pop(task_id, None)

    # -- the scripted part -----------------------------------------------------------------------

    def _advance(self) -> None:
        now = self._clock()
        for task_id, live in list(self._live.items()):
            elapsed = now - live.run.started_at
            self._play(live, elapsed)
            if elapsed >= (SWARM_SECONDS if live.swarm else AGENT_SECONDS):
                task = self.board[task_id]
                self.board.finish(live.run.person, task_id, f"{task.title} is finished and checked.")
                self._end(task_id)
        for task in list(self.board.tasks.values()):
            if self.board.may_start_alone(task):
                self.board.start(task.assignee, task.id, agent=True)
                self._begin(task.assignee, task, swarm=True)
            elif task.status is Status.REVIEW and not task.note and task.id not in self._checked:
                self._checked.add(task.id)
                self._advice[task.id] = {"ok": True, "text": "Covers everything in the brief. Nothing missing."}
            elif task.status is Status.WRAP_UP and f"{task.id}:{len(self.board.pieces(task.id))}" not in self._checked:
                self._check_whole(task)

    def _check_whole(self, task: Task) -> None:
        self._checked.add(f"{task.id}:{len(self.board.pieces(task.id))}")
        gap = _GAPS.get(task.assignee or "")
        if gap is None or any(p.round > 1 for p in self.board.pieces(task.id)):
            self._advice[task.id] = {"ok": True, "text": "Every piece fits together. Ready to hand up."}
            return
        text, follow_ups = gap
        self.board.plan(task.assignee, task.id, follow_ups)
        self._checked.add(f"{task.id}:{len(self.board.pieces(task.id))}")
        self._advice[task.id] = {"ok": False, "text": text}

    def _play(self, live: _Live, elapsed: float) -> None:
        run = live.run
        while live.ticks <= elapsed:
            second = live.ticks
            if live.swarm:
                for at, agent, parent in _SPAWNS:
                    if at == second and parent:
                        run.spawned(agent, parent)
                for at, agent in _STOPS:
                    if at == second:
                        run.stopped(agent)
            rng = random.Random(f"{run.task}:{second}")
            for agent in list(run.agents.values()):
                if agent.state == RUNNING and rng.random() < 0.4:
                    run.used_tool(agent.id)
            live.ticks += 1
