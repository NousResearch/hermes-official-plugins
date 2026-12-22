"""The board in Linear: how each part of it is stored, read back and saved.

    a task          an issue; a piece of it is a sub-issue; "waits on" is a "blocked by" relation
    its status      a workflow state of the board's own Linear team, one per ``Status``
    its extras      who handed it out, the round, the result: the metadata of one attachment on the issue
    the org chart   one setup issue in that team, with an attachment per person (manager, title, focus)
    who is online   a second attachment per person, written only by that person's own Hermes

Attachments carry this because Linear keeps exactly one per URL per issue: writing it again replaces it, so a
retry never duplicates anything and two people never overwrite each other's entry.

Unsent drafts stay on the planner's own machine. In Linear they would show everyone a plan that is still being
edited, and leave a canceled issue behind for every edit.

Linear has no transactions, so a save is ordered instead. A new issue starts in a state the board ignores, its
extras, links and comments follow, and one last update per task sets who has it and its status together. Whoever
reads halfway sees the old task or the new one, never a mix. A save that was cut off is kept in the outbox and
finished by the next read, except for tasks someone else has moved since.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Collection, Iterable
from dataclasses import asdict, replace
from typing import NamedTuple
from pathlib import Path

from .flow import Board, Org, Person, Status, Task
from .linear_api import Change, Linear, LinearError

logger = logging.getLogger(__name__)

BASE_URL = "https://hermes-agent.nousresearch.com/team-board"
TASK_URL = f"{BASE_URL}/task"
#: Someone whose Hermes has not reported for this long is shown as offline.
ONLINE_SECONDS = 180
#: Linear's own page size, and what one request may carry.
PAGE = 100

#: Status -> (Linear's fixed category, our state's name, colour). Categories keep Linear's own views right.
STATES = {
    Status.INBOX: ("unstarted", "To decide", "#5e6ad2"),
    Status.DELEGATED: ("started", "Handed out", "#95a2b3"),
    Status.WORKING: ("started", "Working", "#4cb782"),
    Status.WRAP_UP: ("started", "Checking the whole", "#f2c94c"),
    Status.REVIEW: ("started", "In review", "#f2994a"),
    Status.DONE: ("completed", "Done", "#5e6ad2"),
    Status.CANCELED: ("canceled", "Canceled", "#95a2b3"),
}
#: Where a new issue waits until everything about it is written.
STAGED = ("backlog", "Being sent", "#bec2c8")
#: Linear's own backlog and triage are not on the board, so nobody's agent picks up old issues.
OFF_BOARD = frozenset({"backlog", "triage"})
_BY_NAME = {name: status for status, (_, name, _) in STATES.items()}
#: For a state someone picked or added in Linear itself.
_BY_CATEGORY = {"started": Status.WORKING, "completed": Status.DONE,
                "canceled": Status.CANCELED, "duplicate": Status.CANCELED}

_TEAM = """query($team: String!, $setup: String!, $members: String, $entries: String) {
  viewer { id }
  team(id: $team) {
    id name
    states(first: 50) { nodes { id name } }
    members(first: 250, after: $members) {
      pageInfo { hasNextPage endCursor }
      nodes { id name title app active }
    }
  }
  attachmentsForURL(url: $setup, first: 1) {
    nodes { issue { id attachments(first: 250, after: $entries) {
      pageInfo { hasNextPage endCursor }
      nodes { url metadata }
    } } }
  }
}"""

_THESE = """query($ids: [ID!], $url: String!) {
  issues(first: 100, filter: {id: {in: $ids}}) {
    nodes {
      id title description
      state { name type }
      parent { id }
      assignee { id }
      creator { id }
      inverseRelations(first: 10) { nodes { type issue { id } } }
      attachments(first: 1, filter: {url: {eq: $url}}) { nodes { metadata } }
    }
  }
}"""

_ISSUES = """query($team: ID!, $url: String!, $after: String) {
  issues(first: 100, after: $after, filter: {team: {id: {eq: $team}}, canceledAt: {null: true}}) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id title description
      state { name type }
      parent { id }
      assignee { id }
      creator { id }
      inverseRelations(first: 10) { nodes { type issue { id } } }
      attachments(first: 1, filter: {url: {eq: $url}}) { nodes { metadata } }
    }
  }
}"""


class LinearStore:
    """One person's view of one team's board. Not thread-safe; the caller holds a lock."""

    def __init__(self, linear: Linear, team: str, folder: Path, clock: Callable[[], float] = time.time):
        self._linear, self._team, self._folder, self._clock = linear, team, folder, clock
        self._setup_url = f"{BASE_URL}/setup/{team}"
        #: The same for everyone, so two people setting up at once cannot make two.
        self._setup_issue = str(uuid.UUID(bytes=hashlib.sha256(self._setup_url.encode()).digest()[:16], version=4))
        self._is_set_up = False
        self.team = team
        #: Asked who is signed in before each read goes further; refuses by raising.
        self.gate: Callable[[str, str], None] = lambda me, name: None
        self.me = ""
        self.presence: dict[str, dict] = {}
        self._managers: dict[str, str] = {}
        self._remote: dict[str, Task] = {}
        self._parked: dict[str, Task] = {}
        self._team_pages = 1
        #: Requests one full read of the board takes.
        self.pages_per_read = 2
        #: What Linear stores for each task, as last read: the base every action is checked against.
        self._raw: dict[str, tuple] = {}
        self._staged: dict[str, Task] = {}
        self._states: dict[str, str] = {}
        self._known: set[str] = set()
        #: (tasks, reason) of an earlier change Linear refused for good, for the page to say once.
        self.rejected: tuple[str, str, list[str]] | None = None

    # -- reading ---------------------------------------------------------------------------------

    def load(self) -> Board:
        org = self._load_team()
        # Before anything is read further, replayed or written, and before even the membership check below.
        self.gate(self.me, org.people[self.me].name if self.me in org.people else self.me)
        if self.me not in org.people:
            raise LinearError("You are not a member of this Linear team. Join it in Linear, then come back.")
        self._load_tasks(org)
        self._finish_save(org)
        drafts = self._load_drafts()
        tasks = {t.id: t for t in self._remote.values() if t.status is not Status.CANCELED}
        # A plan belongs to whoever has the task. If it moved to someone else, they make their own.
        tasks |= {d.id: d for d in drafts if d.parent in tasks and tasks[d.parent].assignee == self.me}
        waited_on = {b for t in tasks.values() for b in t.blocked_by}
        board = Board(org, tasks, lambda: str(uuid.uuid4()),
                      parked={i: t for i, t in self._parked.items() if i in waited_on})
        # Everyone sees the caught-up board, and each person writes only what is theirs. If someone else moved one
        # of those meanwhile, theirs stands, and the next read catches up again.
        try:
            self.save([t for t in board.settle() if t.assignee == self.me])
        except LinearError as exc:
            if not exc.refused:
                raise
        return board

    def online(self) -> dict[str, bool]:
        now = self._clock()
        return {who: now - float(p.get("seen", 0)) < ONLINE_SECONDS for who, p in self.presence.items()}

    def _load_team(self) -> Org:
        members: dict[str, dict] = {}
        entries: dict[str, dict] = {}
        after: dict[str, str | None] = {"members": None, "entries": None}
        more, self._team_pages = True, 0
        while more:
            self._team_pages += 1
            data = self._linear.query(_TEAM, team=self._team, setup=self._setup_url, **after)
            found = data["attachmentsForURL"]["nodes"]
            pages = {"members": data["team"]["members"]}
            members |= {m["id"]: m for m in pages["members"]["nodes"]}
            if found:
                pages["entries"] = found[0]["issue"]["attachments"]
                entries |= {a["url"]: a["metadata"] for a in pages["entries"]["nodes"]}
            left = {k: p["pageInfo"]["endCursor"] for k, p in pages.items() if p["pageInfo"]["hasNextPage"]}
            # The list that is already complete stays on its last cursor, so its first page is not read again.
            after |= {k: p["pageInfo"]["endCursor"] or after[k] for k, p in pages.items()}
            more = bool(left)
        self.me, self._is_set_up = data["viewer"]["id"], bool(found)
        self._states = {s["name"]: s["id"] for s in data["team"]["states"]["nodes"]}
        role = self._entry("role", "")
        self._managers = {url.removeprefix(role): e.get("manager", "") for url, e in entries.items()
                          if url.startswith(role)}
        here = [m for m in members.values() if m["active"] and not m["app"]]
        known = self._known = {m["id"] for m in here}
        self.presence = {m["id"]: entries.get(self._entry("here", m["id"]), {}) for m in here}
        self._org = Org.mended(self._person(m, entries.get(role + m["id"], {}), known) for m in here)
        return self._org

    def _person(self, member: dict, role: dict, known: set[str]) -> Person:
        switches = self.presence[member["id"]]
        return Person(
            member["id"], member["name"], role.get("title") or member["title"] or "",
            tuple(f for f in role.get("focus", "").split(", ") if f), self._stand_in(role.get("manager"), known),
            switches.get("auto_start") == "yes", switches.get("auto_follow_up") == "yes",
        )

    def _stand_in(self, person: str | None, known: Collection[str]) -> str | None:
        """That person or, once they have left the team, the nearest one who was above them."""
        seen: set[str] = set()
        while person and person not in known and person not in seen:
            seen.add(person)
            person = self._managers.get(person)
        return person if person in known else None

    def _load_tasks(self, org: Org) -> None:
        self._remote, self._staged, self._parked, self._raw, after = {}, {}, {}, {}, None
        self.pages_per_read = self._team_pages
        while True:
            page = self._linear.query(_ISSUES, team=self._team, url=TASK_URL, after=after)["issues"]
            for issue in page["nodes"]:
                if issue["id"] == self._setup_issue:
                    continue
                if issue["state"]["name"] == STAGED[1]:
                    self._staged[issue["id"]] = self._task(issue, org)
                elif issue["state"]["type"] not in OFF_BOARD:
                    self._remote[issue["id"]] = self._task(issue, org)
                    self._raw[issue["id"]] = _raw(issue)
                else:
                    self._parked[issue["id"]] = self._task(issue, org)
            self.pages_per_read += 1
            if not page["pageInfo"]["hasNextPage"]:
                return
            after = page["pageInfo"]["endCursor"]

    def _task(self, issue: dict, org: Org) -> Task:
        found = issue["attachments"]["nodes"]
        extra = found[0]["metadata"] if found else {}
        state, people = issue["state"], org.people
        assignee = (issue["assignee"] or {}).get("id")
        assignee = assignee if assignee in people else None
        # Without our attachment this issue was made in Linear by hand: its creator is the one who handed it out.
        handed_by = extra.get("handed_by") or (issue["creator"] or {}).get("id")
        handed_by = (self._stand_in(handed_by, people) or assignee
                     or min(p.id for p in people.values() if p.manager is None))
        return Task(
            id=issue["id"], title=issue["title"], handed_by=handed_by, assignee=assignee,
            brief=issue["description"] or "", parent=(issue["parent"] or {}).get("id"),
            status=_BY_NAME.get(state["name"]) or _BY_CATEGORY.get(state["type"], Status.INBOX),
            human_only=extra.get("human_only") == "yes",
            blocked_by=tuple(sorted(r["issue"]["id"] for r in issue["inverseRelations"]["nodes"]
                                    if r["type"] == "blocks")),
            round=int(extra.get("round", 1)), result=extra.get("result", ""), note=extra.get("note", ""),
            run=extra.get("run", ""), last_round=int(extra.get("last_round", 0)),
        )

    def _load_drafts(self) -> list[Task]:
        saved = _read(self._drafts)
        drafts = [d for d in saved if d.id not in self._remote and d.parent in self._remote]
        if len(drafts) != len(saved):
            _save(self._drafts, drafts)
        # Left behind by a plan Linear refused halfway and that was changed since.
        lost = [i for i, t in self._staged.items() if t.handed_by == self.me and i not in {d.id for d in drafts}]
        self._linear.change([Change("issueUpdate", "IssueUpdateInput", {"stateId": self._state(Status.CANCELED)}, i)
                             for i in lost])
        return drafts

    # -- saving ----------------------------------------------------------------------------------

    @property
    def _drafts(self) -> Path:
        return self._own("drafts.json")

    @property
    def _outbox(self) -> Path:
        return self._own("outbox.json")

    def sending(self) -> bool:
        """Whether a change of this person's is still waiting to reach Linear."""
        return self._outbox.exists()

    def _own(self, name: str) -> Path:
        """Per person: another Linear key on the same computer must not find someone else's unsent plan."""
        folder = self._folder / self.me
        folder.mkdir(parents=True, exist_ok=True)
        return folder / name

    def save(self, changed: Iterable[Task]) -> None:
        """Save what one ``Board`` action returned, only if Linear still has those tasks as the action saw them.

        Linear has no transactions, so this is the rule that keeps two people from undoing each other: just before
        writing, the tasks are read again, and when anyone else moved one of them the whole action is dropped. The
        board then shows what they did. A save that was cut off is finished later by the same rule. What is compared
        is what Linear stores, never what this computer made of it, so a change elsewhere (someone leaving the team)
        is not mistaken for someone overtaking the action.
        """
        changed = {t.id: t for t in changed}
        if not changed:
            return
        if self._outbox.exists():
            # Nothing went wrong: it is a moment early. Retried, never dropped.
            raise LinearError("Your last change is still being sent. Try again in a moment.", refused=True,
                              retry_after=5.0)
        # A draft that was dropped before it was ever sent simply disappears.
        real = [t for t in changed.values() if t.status is not Status.DRAFT
                and (t.status is not Status.CANCELED or t.id in self._remote)]
        sent = {t.id for t in real}
        # A plan stays a draft until Linear has all of it, so a refusal leaves it on the page to try again.
        _save(self._drafts, [d for d in _read(self._drafts) if d.id not in changed or d.id in sent]
              + [t for t in changed.values() if t.status is Status.DRAFT])
        moves = [Move(self._remote.get(t.id), t, self._raw.get(t.id)) for t in real]
        if not moves:
            return
        _save_moves(self._outbox, moves)
        try:
            self._send(moves, self._current(moves))
        except LinearError as exc:
            if exc.refused:
                self._outbox.unlink(missing_ok=True)
            raise

    def _finish_save(self, org: Org) -> None:
        """An earlier save was cut off: finish it, or drop it if someone has moved those tasks since."""
        try:
            moves = _read_moves(self._outbox)
        except (KeyError, TypeError, ValueError):
            # Written by another version of the board. Kept aside for a person to look at, never in the way.
            self._outbox.replace(self._outbox.with_suffix(".unreadable"))
            self.rejected = ("a change from an earlier version of the board",
                             f"It could not be read, so it was set aside in {self._outbox.with_suffix('.unreadable')}.", [])
            return
        if not moves:
            return
        try:
            self._send(moves, self._current(moves))
            self._load_tasks(org)  # parts that had arrived were left as others have them now
        except LinearError as exc:
            if not exc.refused:
                raise
            # Linear will never take it. Show what Linear does have; retrying would lock this person out for good.
            self._outbox.unlink(missing_ok=True)
            self._load_tasks(org)
            self.rejected = (", ".join(f"“{m.after.title}”" for m in moves), str(exc), [m.after.id for m in moves])

    def _current(self, moves: list[Move]) -> dict[str, tuple[Task, tuple]]:
        """These tasks as Linear has them right now, canceled ones included, with what Linear stores for each."""
        now: dict[str, tuple[Task, tuple]] = {}
        ids = [m.after.id for m in moves]
        for start in range(0, len(ids), PAGE):
            for issue in self._linear.query(_THESE, ids=ids[start:start + PAGE], url=TASK_URL)["issues"]["nodes"]:
                task = self._task(issue, self._org)
                if issue["state"]["type"] in ("canceled", "duplicate"):
                    task = replace(task, status=Status.CANCELED)
                elif issue["state"]["name"] == STAGED[1]:
                    self._staged[issue["id"]] = task
                now[issue["id"]] = task, _raw(issue)
        return now

    def _send(self, moves: list[Move], now: dict[str, tuple[Task, tuple]]) -> None:
        """Write the moves that are still wanted. All of them are one action: if any was overtaken, none is sent."""
        left = []
        for move in moves:
            seen = now.get(move.after.id)
            if move.before is None:
                # New. Once published it is everyone's: never written again from here, whatever happened to it since.
                if seen is None or seen[1][1] == STAGED[1]:
                    left.append(move)
                continue
            if seen is None:
                return self._overtaken(moves, now)  # deleted in Linear meanwhile
            if seen[1] == _expected(move):
                continue  # this part arrived before the connection dropped
            if seen[1] != move.raw and not _partly(seen[1], move):
                return self._overtaken(moves, now)
            left.append(move)
        if left:
            self._write(left, {i: task for i, (task, _) in now.items()})
        self._say(moves)
        self._settled(moves)

    def _overtaken(self, moves: list[Move], now: dict[str, tuple[Task, tuple]]) -> None:
        # Pieces this action had put in Linear but not yet shown to anyone are taken away again.
        self._linear.change([Change("issueUpdate", "IssueUpdateInput", {"stateId": self._state(Status.CANCELED)},
                                    m.after.id) for m in moves
                             if m.before is None and m.after.id in now and now[m.after.id][1][1] == STAGED[1]])
        self._outbox.unlink(missing_ok=True)
        raise LinearError("Someone else changed it first. The board shows what they did.", refused=True)

    def _settled(self, moves: list[Move]) -> None:
        for move in moves:
            self._remote[move.after.id] = move.after
            self._raw[move.after.id] = _expected(move)
            self._staged.pop(move.after.id, None)
        self._outbox.unlink(missing_ok=True)
        sent = {m.after.id for m in moves}
        if drafts := _read(self._drafts):
            _save(self._drafts, [d for d in drafts if d.id not in sent])

    def _write(self, moves: list[Move], now: dict[str, Task]) -> None:
        creates, details, publish = [], [], []
        for before, after, _ in _blockers_first(moves):
            known = now.get(after.id) or before
            if known is None:
                creates.append(Change("issueCreate", "IssueCreateInput", {
                    "id": after.id, "teamId": self._team, "parentId": after.parent, "title": after.title,
                    "description": after.brief, "stateId": self._state_named(STAGED[1])}))
            if known is None or (_extras(before or known) != _extras(after) and _extras(known) != _extras(after)):
                details.append(_attach(after.id, TASK_URL, "Team Board", _extras(after)))
            details += [Change("issueRelationCreate", "IssueRelationCreateInput",
                               {"type": "blocks", "issueId": blocker, "relatedIssueId": after.id})
                        for blocker in after.blocked_by if known is None or blocker not in known.blocked_by]
            # Only what this action changed: a field someone else just set is left alone.
            fields = {"stateId": self._state(after.status)}
            if before is None or before.assignee != after.assignee:
                fields["assigneeId"] = after.assignee
            if known is None or after.id in self._staged or (known.assignee, known.status) != (after.assignee, after.status):
                publish.append(Change("issueUpdate", "IssueUpdateInput", fields, after.id))
        changes = creates + details + publish
        # In parts, so a large action stays within what Linear takes in one request. A cut between parts is a
        # cut-off save like any other.
        for start in range(0, len(changes), PAGE // 2):
            self._linear.change(changes[start:start + PAGE // 2])

    def _say(self, moves: list[Move]) -> None:
        """Results and notes as comments too, for whoever follows along in Linear.

        Each comment's id comes from what it says, so a retry is refused as a duplicate instead of posting it twice.
        """
        for before, after, _ in moves:
            for label, text, earlier in (("Result", after.result, before and before.result),
                                         ("Sent back", after.note, before and before.note)):
                if not text or text == earlier:
                    continue
                said = uuid.UUID(bytes=hashlib.sha256(f"{after.id}/{label}/{text}".encode()).digest()[:16], version=4)
                try:
                    self._linear.change([Change("commentCreate", "CommentCreateInput",
                                                {"id": str(said), "issueId": after.id, "body": f"**{label}:** {text}"})])
                except LinearError as exc:
                    if not exc.refused:
                        raise
                    # Already there from an earlier try, or refused; the result is on the task either way.

    def _state(self, status: Status) -> str:
        return self._state_named(STATES[status][1])

    def _state_named(self, name: str) -> str:
        try:
            return self._states[name]
        except KeyError:
            raise LinearError(f"The Linear team has no “{name}” status. Run setup again.") from None

    # -- the team --------------------------------------------------------------------------------

    def setup(self) -> Org:
        """Prepare a Linear team for the board. Safe to run again: it only adds what is missing."""
        org = self._load_team()  # also learns who is signed in
        if self.me not in org.people:
            raise LinearError("You are not a member of this Linear team. Join it in Linear, then connect again.",
                              refused=True)
        self._linear.change([Change("workflowStateCreate", "WorkflowStateCreateInput",
                                    {"teamId": self._team, "type": category, "name": name, "color": color})
                             for category, name, color in (*STATES.values(), STAGED) if name not in self._states])
        if not self._is_set_up:
            try:
                self._linear.change([Change("issueCreate", "IssueCreateInput", {
                    "id": self._setup_issue, "teamId": self._team, "title": "Team Board setup (kept by Hermes)",
                    "description": "Holds who reports to whom and what they focus on. Change it on the Team page."})])
            except LinearError as exc:
                if not exc.refused:
                    raise
                # Someone else just made it. If it was refused for another reason, the next step says so.
            self._linear.change([_attach(self._setup_issue, self._setup_url, "Team Board setup", {})])
        return self._load_team()

    def set_role(self, person: str, manager: str | None, title: str, focus: Iterable[str]) -> None:
        org = self._load_team()
        role = replace(org[person], manager=manager, title=title.strip(),
                       focus=tuple(f.strip().replace(",", " ") for f in focus if f.strip()))
        Org([role if p.id == person else p for p in org.people.values()])  # refuses a loop before saving one
        self._put_entry("role", person, role.name,
                        {"manager": manager or "", "title": role.title, "focus": ", ".join(role.focus)})

    def report(self, *, auto_start: bool, auto_follow_up: bool, runs: list[dict]) -> None:
        """This person's own entry: here, with these switches, and these agents running."""
        name = "Online"
        self._put_entry("here", self.me, name, {
            "seen": self._clock(), "auto_start": "yes" if auto_start else "no",
            "auto_follow_up": "yes" if auto_follow_up else "no", "runs": json.dumps(runs, separators=(",", ":")),
        })

    def runs(self) -> list[dict]:
        """Every teammate's live agents. An offline Hermes cannot vouch for its agents, so it shows none."""
        online = self.online()
        return [run for who, entry in self.presence.items() if online[who] for run in json.loads(entry.get("runs", "[]"))]

    def _put_entry(self, kind: str, person: str, title: str, metadata: dict) -> None:
        if not self._is_set_up:
            raise LinearError("This Linear team is not set up for the board yet.")
        self._linear.change([_attach(self._setup_issue, self._entry(kind, person), title, metadata)])

    def _entry(self, kind: str, person: str) -> str:
        return f"{self._setup_url}/{kind}/{person}"


def create_team(linear: Linear, name: str) -> str:
    team = str(uuid.uuid4())
    linear.change([Change("teamCreate", "TeamCreateInput", {"id": team, "name": name.strip() or "Team Board"})])
    return team


class Move(NamedTuple):
    """One task changed by an action: as it was, as it is to be, and what Linear stored when the action was taken."""

    before: Task | None
    after: Task
    raw: tuple | None


def _raw(issue: dict) -> tuple:
    """What Linear stores for a task: whose it is, where it stands, the board's details, and what it says to do."""
    found = issue["attachments"]["nodes"]
    return ((issue["assignee"] or {}).get("id"), issue["state"]["name"], _plain(found[0]["metadata"] if found else {}),
            issue["title"], issue.get("description") or "")


def _wanted(task: Task) -> tuple:
    """What Linear will store once this task is written."""
    return task.assignee, STATES[task.status][1], _plain(_extras(task)), task.title, task.brief or ""


def _plain(metadata: dict) -> tuple:
    """Metadata in one form, whatever form Linear hands numbers back in."""
    def one(value: object) -> str:
        return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    return tuple(sorted((k, one(v)) for k, v in metadata.items()))


def _expected(move: Move) -> tuple:
    """What Linear stores once this move is written: the fields it sends, over what was stored before.

    A field the action did not change is not sent, so what Linear had there stays, even where this computer reads it
    differently (an assignee who left the team, an issue made in Linear without the board's details).
    """
    if move.before is None or move.raw is None:
        return _wanted(move.after)
    assignee = move.after.assignee if move.before.assignee != move.after.assignee else move.raw[0]
    details = _plain(_extras(move.after)) if _extras(move.before) != _extras(move.after) else move.raw[2]
    # The board never rewrites a task's title or what it says: a change there is someone else's.
    return assignee, STATES[move.after.status][1], details, move.raw[3], move.raw[4]


def _partly(seen: tuple, move: Move) -> bool:
    """Our own save, cut off after its details and before its last step."""
    return move.raw is not None and seen[:2] == move.raw[:2] and seen[2:] == _expected(move)[2:]


def _blockers_first(moves: list[Move]) -> list[Move]:
    """A piece may only appear once everything it waits on has, or it would look free to start."""
    waiting, out = {m.after.id: m for m in moves}, []
    while waiting:
        free = [i for i, m in waiting.items() if not any(b in waiting for b in m.after.blocked_by)] or list(waiting)
        out += [waiting.pop(i) for i in free]
    # The task that was split goes last: until then its owner still has the whole plan.
    parents = {m.after.parent for m in moves}
    return sorted(out, key=lambda move: move.after.id in parents)


def _extras(task: Task) -> dict:
    return {"handed_by": task.handed_by, "human_only": "yes" if task.human_only else "no", "round": task.round,
            "result": task.result, "note": task.note, "run": task.run,
            "last_round": task.last_round}


def _attach(issue: str, url: str, title: str, metadata: dict) -> Change:
    return Change("attachmentCreate", "AttachmentCreateInput",
                  {"issueId": issue, "url": url, "title": title, "metadata": metadata})


def _save_moves(path: Path, moves: list[Move]) -> None:
    part = path.with_suffix(".part")
    part.write_text(json.dumps([{"before": m.before and asdict(m.before), "after": asdict(m.after), "raw": m.raw}
                                for m in moves]), encoding="utf-8")
    part.replace(path)


def _read_moves(path: Path) -> list[Move]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if any(row["raw"] is not None and len(row["raw"]) != 5 for row in rows):
        raise ValueError("written by another version")
    raw = lambda r: r and (r[0], r[1], tuple(tuple(kv) for kv in r[2]), *r[3:])  # noqa: E731
    return [Move(row["before"] and _row(row["before"]), _row(row["after"]), raw(row["raw"])) for row in rows]


def _row(row: dict) -> Task:
    return Task(**{**row, "status": Status(row["status"]), "blocked_by": tuple(row["blocked_by"])})


def _read(path: Path) -> list:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [row and Task(**{**row, "status": Status(row["status"]), "blocked_by": tuple(row["blocked_by"])})
            for row in rows]


def _save(path: Path, tasks: Iterable[Task | None]) -> None:
    part = path.with_suffix(".part")
    part.write_text(json.dumps([t and asdict(t) for t in tasks]), encoding="utf-8")
    part.replace(path)
