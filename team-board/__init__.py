"""Team Board: a team's work on one live board, with Linear underneath and each person's own Hermes doing their part.

    flow.py        the rules (no I/O)            store.py, linear_api.py   the board in Linear
    mind.py        planning and checking         team.py                   one person's Hermes on the board
    agents.py      the live agent tree           sample.py                 a pretend team to try it with
    view.py        what the page is sent         src/, desktop/            the Desktop page

The page calls the ``plugin.team-board.*`` methods registered here, in the same process as the agent hooks.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

KEY = "TEAM_BOARD_LINEAR_KEY"

FINISH_TOOL = {
    "name": "team_board_finish",
    "description": "Hand back the team board task this chat was started for, once it is done and checked. "
                   "Only for chats whose first message says they come from the team board.",
    "parameters": {
        "type": "object",
        "properties": {"result": {
            "type": "string",
            "description": "What was made, where it is (links, paths), how it was checked, and anything left open"}},
        "required": ["result"],
    },
}


class Scoped:
    """``ctx.state`` with one corner per account, so one person's pending results and held tasks stay theirs."""

    def __init__(self, state, account: str):
        self._state, self._prefix = state, f"{account}:"

    def get(self, key: str, default: object = None) -> object:
        return self._state.get(self._prefix + key, default)

    def set(self, key: str, value: object) -> None:
        self._state.set(self._prefix + key, value)


def register(ctx) -> None:
    from .agents import Runs
    from .flow import FlowError
    from .linear_api import Linear, LinearError
    from .mind import Mind
    from .sample import SampleTeam
    from .store import LinearStore, create_team
    from .team import LinearTeam, Replaced, Switches, busy_elsewhere

    era = uuid.uuid4().hex  # this run of Hermes: numbers from another run are never compared with ours
    lock = threading.RLock()  # Connect, the switches and choosing a connection; taken before any connection's lock
    runs = Runs(lambda: ctx.state.get("runs", {}), lambda kept: ctx.state.set("runs", kept))
    sample = SampleTeam()
    sample.era = era
    live: list[LinearTeam] = []  # the one connection this Hermes has

    def key() -> str:
        from agent.secret_scope import get_secret

        return get_secret(KEY) or ""

    def ask(instructions: str, text: str, schema: dict, purpose: str) -> object:
        return ctx.llm.complete_structured(instructions=instructions, input=[{"type": "text", "text": text}],
                                           json_schema=schema, schema_name=purpose, purpose=purpose).parsed

    def spawn(work) -> None:
        # A copied context keeps this agent's own model, credentials and settings on the new thread.
        threading.Thread(target=contextvars.copy_context().run, args=(work,), daemon=True, name="team-board").start()

    def switches() -> Switches:
        return Switches(ctx.get_config("auto_start") is True, ctx.get_config("auto_follow_up") is True)

    def store(team_id: str, secret: str) -> LinearStore:
        # The key is fixed for this connection's whole life: a new key is a new connection, never a mid-call switch.
        return LinearStore(Linear(lambda: secret), team_id, Path(ctx.state.data_dir) / "linear" / team_id)

    def connection(team_id: str, secret: str) -> LinearTeam:
        # What it keeps is filed under the team and the person Linear says the key belongs to.
        made = LinearTeam(store(team_id, secret), Mind(ask), runs, memory=Scoped(ctx.state, team_id),
                          switches=switches, spawn=spawn, owner=ctx.state)
        made.number, made.era = int((ctx.state.get("owner") or {}).get("connection", 0) or 0), era
        return made

    def left_to_send(bound: dict) -> bool:
        """Whether anything of the owner's on their current team is still to reach Linear: a change on its way, or a
        result to hand in. Read from what is kept on disk, so it holds just after a restart too."""
        folder = Path(ctx.state.data_dir) / "linear" / bound["team"] / bound["viewer"]
        return (folder / "outbox.json").exists() or bool(Scoped(ctx.state, bound["team"]).get(f"{bound['viewer']}:hand_ins"))

    def team():
        """The connected Linear team, or the sample one until there is a connection.

        The board keeps the Linear key it was connected with (or found when Hermes started) until the next Connect:
        a key changed in Settings applies when you connect again, so nothing in flight ever changes hands.
        """
        with lock:  # read with the connection, so a Connect in between is never undone by a late caller
            # The owner record is where Connect writes the team, in one step; Settings shows a copy of it.
            chosen = (ctx.state.get("owner") or {}).get("team") or ctx.get_config("team")
            if live and live[0].team_id == chosen:
                return live[0]
            if not chosen or not (secret := key()):
                return sample
            live[:] = [connection(chosen, secret)]
            return live[0]

    def current(read):
        """A read that reached the connection Connect just replaced is made again on the current one. Only reads:
        a change is never made again, because the board it was meant for may no longer be the one connected."""
        try:
            return read(team())
        except Replaced:
            return read(team())

    def board(p):
        return current(lambda now: now.view(p.get("as", "")))

    def identity(now) -> str:
        """Which board this is: its Linear team, or the sample one. Every change says which board it was made on."""
        return getattr(now, "team_id", None) or "sample"

    def meant(p):
        """The board a change was made on, if it is still the one here. (Once past this, a Connect only retires that
        connection, which then refuses before reading or writing anything: nothing lands anywhere else.)"""
        with lock:
            now = team()
            if p.get("board") != identity(now):
                raise FlowError("The board changed to another team meanwhile, so nothing was changed. Have a look, "
                                "and ask again if you still want this.")
            return now

    def change(p, do):
        """Make a change on the board it was made on. A connection Connect retires refuses before it reads or writes
        anything (retiring waits for its lock), so a change that met one is made once more, on that same board."""
        try:
            return do(meant(p))
        except Replaced:
            return do(meant(p))

    def act(p):
        return change(p, lambda now: now.act(p.get("as", ""), str(p.get("action", "")), p.get("task"),
                                             p.get("args") or {}))

    def holds(p):
        return {"yours": runs.holds(str(p["run"]), str(p["session"]))}  # only this computer's record: no Linear call

    def attach(p):
        try:
            return {"yours": team().attach(str(p["run"]), str(p["session"]))}
        except Replaced:  # the start is kept and offered again on the board as it is now
            return {"yours": False}

    def switch(p):
        with lock:  # checked and written in one step, so no Connect comes in between
            if (now := meant(p)) is not sample:
                now.ensure_here()  # a switch is that person's choice: never made while this Hermes is someone else's
            for name in ("auto_start", "auto_follow_up"):
                if isinstance(p.get(name), bool):
                    ctx.set_config(name, p[name])
        return board(p)

    def role(p):
        change(p, lambda now: now.set_role(str(p["person"]), p.get("manager") or None, str(p.get("title", "")),
                                           list(p.get("focus", ()))))
        return board(p)

    def teams(_):
        here = identity(team())  # a Connect from this picker is made only on the board it was picked on
        if not key():
            return {"connected": False, "teams": [], "board": here}
        rows = Linear(key).query("query { teams(first: 250) { nodes { id name key } } }")["teams"]["nodes"]
        return {"connected": True, "teams": rows, "board": here}

    def connect(p):
        """Where the board's Linear key, or team, changes. Only ever for the person whose board this Hermes's is."""
        secret, wanted = key(), str(p.get("team") or "")
        if not secret:
            raise LinearError("Add your Linear key in Settings first.", refused=True)
        linear = Linear(lambda: secret)
        me = linear.query("query { viewer { id } }")["viewer"]["id"]

        def check(team_id: str) -> None:
            if refused := busy_elsewhere(ctx.state, runs, team_id, me):
                raise refused

        with lock:
            old = now if (now := team()) is not sample else None
            check(wanted)
            if p.get("board") != identity(team()):  # another Connect came first
                raise FlowError("The board was connected meanwhile, so nothing was changed. Have a look, and connect "
                                "again if you still want this.")
            chosen = wanted or create_team(linear, str(p.get("name", "")))
            name = store(chosen, secret).setup().people[me].name  # safe to repeat; refuses someone not on the team

            def commit() -> None:
                # The last word, while nothing of the old connection is in flight, and one write: if it fails, the
                # old connection carries on as it was; once it passes, the old one does nothing more.
                check(chosen)
                bound = ctx.state.get("owner") or {}
                if bound.get("team") not in (None, chosen) and left_to_send(bound):
                    raise LinearError("Some of your work on this team is still being sent to Linear. Wait until "
                                      "Linear answers, then move the board.", refused=True)
                ctx.state.set("owner", {"team": chosen, "viewer": me, "name": name,
                                        "connection": int(bound.get("connection", 0) or 0) + 1})

            (old.replace if old else lambda step: step())(commit)
            live[:] = [connection(chosen, secret)]
            try:
                ctx.set_config("team", chosen)  # only the copy Settings shows
            except Exception:  # noqa: BLE001 - the board has moved either way
                log.warning("team board: could not show the new team in Settings", exc_info=True)
        return board({})

    def reset(_):
        sample.reset()
        return {}

    def method(handler):
        """Refusals written for people travel as data; anything else is a real error."""
        def call(params, **_):
            try:
                return handler(params or {})
            except (FlowError, LinearError) as exc:
                return {"refused": str(exc), "elsewhere": getattr(exc, "name", None)}
        return call

    for name, handler in {"board": board, "act": act, "attach": attach, "switch": switch, "role": role,
                          "tick": lambda _: current(lambda now: now.tick()), "holds": holds, "teams": teams, "connect": connect, "reset": reset,
                          }.items():
        ctx.register_rpc(name, method(handler))

    def finish(args, *, session_id=None, **_):
        result = str(args.get("result", ""))
        try:
            try:
                message = team().finish_from(session_id or "", result)
            except Replaced:
                # Made again, unlike other changes: a chat's task keeps the board on its team until it is handed in
                # (moving is refused while agents have this team's tasks), so this is the same board, renewed.
                message = team().finish_from(session_id or "", result)
            return json.dumps({"ok": True, "message": message})
        except (FlowError, LinearError) as exc:
            return json.dumps({"error": str(exc)})

    ctx.register_tool("team_board_finish", "team_board", FINISH_TOOL, finish, emoji="📋")
    ctx.register_hook("subagent_start", lambda parent_session_id=None, child_session_id=None, **_:
                      runs.on_spawn(parent_session_id, child_session_id))
    ctx.register_hook("subagent_stop", lambda child_session_id=None, child_status=None, **_:
                      runs.on_stop(child_session_id, child_status or "completed"))
    ctx.register_hook("on_tool_start", lambda session_id=None, conversation_id=None, **_:
                      runs.on_tool(session_id, conversation_id))
    ctx.register_hook("on_session_end", lambda session_id=None, completed=True, **_:
                      runs.on_stop(session_id, "completed" if completed else "interrupted"))
