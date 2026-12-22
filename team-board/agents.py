"""The live agent tree behind each task: who spawned whom, what is still running, how many tools each has used.

Built only from Hermes' own events, so the picture on the page is a count of real things. It carries no
prompts, goals or tool arguments: teammates see this, and nobody sees another person's chat.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

RUNNING = "running"
#: The main agent ended its turn without finishing the task: it is asking its person something.
IDLE = "idle"


@dataclass(slots=True)
class Agent:
    id: str
    parent: str | None
    state: str = RUNNING
    tools: int = 0


@dataclass(slots=True)
class Run:
    """One session working on a task, and every subagent below it."""

    task: str
    person: str
    started_at: float
    agents: dict[str, Agent] = field(default_factory=dict)

    @classmethod
    def begin(cls, task: str, person: str, session: str, now: float) -> Run:
        return cls(task, person, now, {session: Agent(session, None)})

    @property
    def main(self) -> str:
        return next(iter(self.agents))

    @property
    def idle(self) -> bool:
        """Nothing is running any more, and the task is not finished."""
        return all(a.state != RUNNING for a in self.agents.values())

    def spawned(self, child: str, parent: str) -> None:
        if parent in self.agents and child not in self.agents:
            self.agents[child] = Agent(child, parent)

    def used_tool(self, agent: str) -> None:
        if found := self.agents.get(agent):
            found.tools += 1
            found.state = RUNNING

    def stopped(self, agent: str, state: str = "completed") -> None:
        if found := self.agents.get(agent):
            found.state = IDLE if found.parent is None else state

    def public(self) -> dict:
        """What teammates may see. Session ids become positions, so they cannot be used to look a chat up."""
        index = {key: n for n, key in enumerate(self.agents)}
        return {
            "task": self.task,
            "person": self.person,
            "started_at": self.started_at,
            "agents": [
                {"id": index[a.id], "parent": None if a.parent is None else index[a.parent],
                 "state": a.state, "tools": a.tools}
                for a in self.agents.values()
            ],
        }


@dataclass(slots=True)
class _Start:
    """An agent that was asked for, until a chat has taken it on."""

    task: str
    person: str
    swarm: bool
    offered_at: float = float("-inf")


#: A page that was asked to open a chat and has not after this long is taken to be gone; the next one is asked.
OFFER_SECONDS = 60


class Runs:
    """Every session of this Hermes that is working on a board task. Hooks call in from any thread.

    Each start of an agent has a claim, which the task on the board carries too. Asking for a chat may be repeated
    safely, because only the first chat to attach gets the claim, and a claim the board no longer carries is over.
    """

    def __init__(self, load: Callable[[], dict], save: Callable[[dict], None], clock: Callable[[], float] = time.time):
        self._lock, self._save, self._clock = threading.Lock(), save, clock
        #: Bumped on every change a teammate could see.
        self.version = 0
        kept = load()
        self._starts = {claim: _Start(**row) for claim, row in kept.get("starts", {}).items()}
        self._runs: dict[str, Run] = {}
        #: Hermes gives a long chat a new id when it compresses it: main agent -> its id now.
        self._now: dict[str, str] = {}
        #: Person -> chats on work that is no longer theirs, until their page stops them.
        self._stops: dict[str, list[str]] = {}
        #: Subagents whose end was reported before their start.
        self._ended: dict[str, str] = {}
        for claim, row in kept.get("runs", {}).items():
            # After a restart the subagents are gone, and the chat stays idle until something happens in it.
            self._runs[claim] = run = Run.begin(row["task"], row["person"], row["session"], row["started_at"])
            run.stopped(row["session"])
            self._now[row["session"]] = row["now"]

    # -- starting and ending ---------------------------------------------------------------------

    def start(self, claim: str, task: str, person: str, *, swarm: bool) -> None:
        with self._lock:
            self._starts[claim] = _Start(task, person, swarm)
            self._keep()

    def offer(self, person: str) -> list[tuple[str, str, bool]]:
        """(claim, task, swarm) for each of this person's starts that still needs a chat and that no page is busy
        opening one for. Several Linear accounts may have used this computer; each sees only its own."""
        now = self._clock()
        with self._lock:
            due = [(claim, s) for claim, s in self._starts.items()
                   if s.person == person and now - s.offered_at >= OFFER_SECONDS]
            for _, start in due:
                start.offered_at = now
            return [(claim, s.task, s.swarm) for claim, s in due]

    def attach(self, claim: str, session: str) -> bool:
        """Give a start to a chat. False when it was taken back or another chat already has it. (Only one person's
        starts can exist on a Hermes at a time: see LinearTeam._belongs_here.)"""
        with self._lock:
            if (start := self._starts.pop(claim, None)) is not None:
                self._runs[claim] = Run.begin(start.task, start.person, session, self._clock())
                self._now[session] = session
                self._keep()
            return self._is_main(claim, session)

    def end(self, claims: set[str], *, stop: bool = True) -> None:
        """Forget these starts. Chats still on them wait here to be stopped by their person's page, unless the chat
        itself is what ended it (it handed its work in)."""
        with self._lock:
            gone = [self._runs.pop(claim) for claim in claims & self._runs.keys()]
            starts = [self._starts.pop(claim) for claim in claims & self._starts.keys()]
            for run in gone:
                chat = self._now.pop(run.main)
                if stop:
                    self._stops.setdefault(run.person, []).append(chat)
            if gone or starts:
                self._keep()

    def start_task(self, claim: str) -> str | None:
        """The task a start not yet taken by a chat is for."""
        with self._lock:
            start = self._starts.get(claim)
            return start.task if start else None

    def stops(self, person: str) -> list[str]:
        """Chats of this person's to stop now; each is handed out once."""
        with self._lock:
            return self._stops.pop(person, [])

    def holds(self, claim: str, session: str) -> bool:
        """Whether this chat is the one working on that start right now."""
        with self._lock:
            return self._is_main(claim, session)

    def _is_main(self, claim: str, session: str) -> bool:
        run = self._runs.get(claim)
        return run is not None and session in run.agents and run.agents[session].parent is None

    def held_by(self, claim: str, session: str) -> bool:
        """Whether this chat holds that start, or nothing does yet."""
        with self._lock:
            run = self._runs.get(claim)
            return run is None or run.main == self._agent(session) or self._now.get(run.main) == session

    def claims(self, person: str | None = None) -> set[str]:
        """Every start not yet over, or only one person's: someone else's on this computer is theirs to judge."""
        with self._lock:
            return ({c for c, s in self._starts.items() if person in (None, s.person)}
                    | {c for c, r in self._runs.items() if person in (None, r.person)})

    def claim_of(self, session: str, person: str) -> str | None:
        """The start this chat was opened for, if it is this person's. Only the main agent hands work back."""
        with self._lock:
            agent = self._agent(session)
            return next((claim for claim, run in self._runs.items() if run.main == agent and run.person == person),
                        None)

    def _keep(self) -> None:
        self.version += 1
        self._save({
            "starts": {c: {"task": s.task, "person": s.person, "swarm": s.swarm} for c, s in self._starts.items()},
            "runs": {c: {"task": r.task, "person": r.person, "started_at": r.started_at, "session": r.main,
                         "now": self._now[r.main]} for c, r in self._runs.items()},
        })

    # -- what the hooks report -------------------------------------------------------------------

    def _agent(self, session: str | None) -> str | None:
        return next((agent for agent, now in self._now.items() if now == session), session)

    def _of(self, agent: str | None) -> Run | None:
        return next((r for r in self._runs.values() if agent in r.agents), None)

    def on_spawn(self, parent: str | None, child: str | None) -> None:
        with self._lock:
            parent = self._agent(parent)
            if child and (run := self._of(parent)):
                run.spawned(child, parent)
                if child in self._ended:
                    run.stopped(child, self._ended.pop(child))
                self.version += 1

    def on_tool(self, session: str | None, conversation: str | None = None) -> None:
        with self._lock:
            if session and conversation in self._now and self._of(self._agent(session)) is None:
                self._now[conversation] = session
                self._keep()
            agent = self._agent(session)
            if run := self._of(agent):
                run.used_tool(agent)
                self.version += 1

    def on_stop(self, session: str | None, state: str = "completed") -> None:
        with self._lock:
            agent = self._agent(session)
            if run := self._of(agent):
                run.stopped(agent, state)
                self.version += 1
            elif agent:
                self._ended[agent] = state
                if len(self._ended) > 200:  # most belong to chats that have nothing to do with the board
                    del self._ended[next(iter(self._ended))]

    def snapshot(self, person: str) -> tuple[list[dict], dict[str, str], set[str]]:
        """This person's public runs, the chat behind each of their tasks, and those whose agent stopped to wait."""
        with self._lock:
            runs = [r for r in self._runs.values() if r.person == person]
            mine = [(claim, r) for claim, r in self._runs.items() if r.person == person]
            return ([{"claim": claim, **r.public()} for claim, r in mine], {r.task: self._now[r.main] for r in runs},
                    {r.task for r in runs if r.idle})
