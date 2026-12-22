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


class Runs:
    """Every session of this Hermes that is working on a board task. Hooks call in from any thread."""

    def __init__(self, load: Callable[[], dict], save: Callable[[dict], None], clock: Callable[[], float] = time.time):
        self._lock, self._save, self._clock = threading.Lock(), save, clock
        #: Bumped on every change a teammate could see.
        self.version = 0
        self._renamed: dict[str, str] = {}
        # After a restart the subagents are gone, and the chat stays idle until something happens in it.
        self._by_session = {session: Run.begin(kept["task"], kept["person"], session, kept["started_at"])
                            for session, kept in load().items()}
        for session, run in self._by_session.items():
            run.stopped(session)

    def attach(self, session: str, task: str, person: str) -> None:
        with self._lock:
            self._by_session[session] = Run.begin(task, person, session, self._clock())
            self._keep()

    def end(self, task: str) -> str | None:
        """Forget the run behind a task; returns its session."""
        with self._lock:
            session = next((s for s, r in self._by_session.items() if r.task == task), None)
            if session is not None:
                del self._by_session[session]
                self._keep()
            return session

    def _keep(self) -> None:
        self.version += 1
        self._save({s: {"task": r.task, "person": r.person, "started_at": r.started_at}
                    for s, r in self._by_session.items()})

    def _of(self, session: str | None) -> Run | None:
        return next((r for r in self._by_session.values() if session in r.agents), None)

    def on_spawn(self, parent: str | None, child: str | None) -> None:
        with self._lock:
            parent = self._renamed.get(parent, parent)
            if child and (run := self._of(parent)):
                run.spawned(child, parent)
                self.version += 1

    def on_tool(self, session: str | None, conversation: str | None = None) -> None:
        with self._lock:
            if session and conversation in self._by_session and self._of(session) is None:
                # Hermes gives a long chat a new id when it compresses it. Same agent, same place in the tree.
                self._renamed[session] = conversation
            session = self._renamed.get(session, session)
            if run := self._of(session):
                run.used_tool(session)
                self.version += 1

    def on_stop(self, session: str | None, state: str = "completed") -> None:
        with self._lock:
            session = self._renamed.get(session, session)
            if run := self._of(session):
                run.stopped(session, state)
                self.version += 1

    def task_of(self, session: str) -> str | None:
        """The task this session was started for. A subagent does not count: only the main agent hands work back."""
        with self._lock:
            run = self._by_session.get(self._renamed.get(session, session))
            return run.task if run else None

    def snapshot(self) -> tuple[list[dict], dict[str, str], set[str]]:
        """Public runs, the session behind each task, and the tasks whose agent stopped to wait."""
        with self._lock:
            runs = self._by_session
            return ([r.public() for r in runs.values()], {r.task: s for s, r in runs.items()},
                    {r.task for r in runs.values() if r.idle})
