"""The live agent tree behind one task: who spawned whom, what is still running, how many tools each has used.

Built only from Hermes' own events, so the picture on the page is a count of real things. It carries no
prompts, goals or tool arguments: teammates see this, and nobody sees another person's chat.
"""

from __future__ import annotations

from dataclasses import dataclass, field

RUNNING = "running"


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

    def spawned(self, child: str, parent: str) -> bool:
        if parent not in self.agents or child in self.agents:
            return False
        self.agents[child] = Agent(child, parent)
        return True

    def used_tool(self, agent: str) -> bool:
        if agent not in self.agents:
            return False
        self.agents[agent].tools += 1
        return True

    def stopped(self, agent: str, state: str = "completed") -> bool:
        if agent not in self.agents:
            return False
        self.agents[agent].state = state
        return True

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
