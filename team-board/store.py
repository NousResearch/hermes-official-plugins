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
import time
import uuid
from collections.abc import Callable, Collection, Iterable
from dataclasses import asdict, replace
from pathlib import Path

from .flow import Board, Org, Person, Status, Task
from .linear_api import Change, Linear, LinearError

BASE_URL = "https://hermes-agent.nousresearch.com/team-board"
TASK_URL = f"{BASE_URL}/task"
#: Someone whose Hermes has not reported for this long is shown as offline.
ONLINE_SECONDS = 180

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
        self.me = ""
        self.presence: dict[str, dict] = {}
        self._managers: dict[str, str] = {}
        self._remote: dict[str, Task] = {}
        self._staged: dict[str, Task] = {}
        self._states: dict[str, str] = {}

    # -- reading ---------------------------------------------------------------------------------

    def load(self) -> Board:
        org = self._load_team()
        if self.me not in org.people:
            raise LinearError("You are not a member of this Linear team. Join it in Linear, then come back.")
        self._load_tasks(org)
        self._finish_save(org)
        drafts = self._load_drafts()
        tasks = {t.id: t for t in self._remote.values() if t.status is not Status.CANCELED}
        # A plan belongs to whoever has the task. If it moved to someone else, they make their own.
        tasks |= {d.id: d for d in drafts if d.parent in tasks and tasks[d.parent].assignee == self.me}
        board = Board(org, tasks, lambda: str(uuid.uuid4()))
        # Everyone sees the caught-up board, and each person writes only what is theirs.
        self.save([t for t in board.settle() if t.assignee == self.me])
        return board

    def online(self) -> dict[str, bool]:
        now = self._clock()
        return {who: now - float(p.get("seen", 0)) < ONLINE_SECONDS for who, p in self.presence.items()}

    def _load_team(self) -> Org:
        members: dict[str, dict] = {}
        entries: dict[str, dict] = {}
        after: dict[str, str | None] = {"members": None, "entries": None}
        more = True
        while more:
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
        known = {m["id"] for m in here}
        self.presence = {m["id"]: entries.get(self._entry("here", m["id"]), {}) for m in here}
        return Org.mended(self._person(m, entries.get(role + m["id"], {}), known) for m in here)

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
        self._remote, self._staged, after = {}, {}, None
        while True:
            page = self._linear.query(_ISSUES, team=self._team, url=TASK_URL, after=after)["issues"]
            for issue in page["nodes"]:
                if issue["id"] == self._setup_issue:
                    continue
                if issue["state"]["name"] == STAGED[1]:
                    self._staged[issue["id"]] = self._task(issue, org)
                elif issue["state"]["type"] not in OFF_BOARD:
                    self._remote[issue["id"]] = self._task(issue, org)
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
            run=extra.get("run", ""),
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

    def _own(self, name: str) -> Path:
        """Per person: another Linear key on the same computer must not find someone else's unsent plan."""
        folder = self._folder / self.me
        folder.mkdir(parents=True, exist_ok=True)
        return folder / name

    def save(self, changed: Iterable[Task]) -> None:
        """Save what one ``Board`` action returned."""
        changed = {t.id: t for t in changed}
        if not changed:
            return
        if self._outbox.exists():
            raise LinearError("Your last change is still being sent. Try again in a moment.", refused=True)
        # A draft that was dropped before it was ever sent simply disappears.
        real = [t for t in changed.values() if t.status is not Status.DRAFT
                and (t.status is not Status.CANCELED or t.id in self._remote)]
        sent = {t.id for t in real}
        drafts = [d for d in _read(self._drafts) if d.id not in changed or d.id in sent]
        # A plan stays a draft until Linear has all of it, so a refusal leaves it on the page to try again.
        _save(self._drafts, drafts + [t for t in changed.values() if t.status is Status.DRAFT])
        moves = [(self._remote.get(t.id), t) for t in real]
        _save(self._outbox, [t for move in moves for t in move])
        try:
            self._write(moves)
        except LinearError as exc:
            if exc.refused:
                self._outbox.unlink()
            raise

    def _finish_save(self, org: Org) -> None:
        """An earlier save was cut off: finish it before anyone acts on half of it."""
        rows = _read(self._outbox)
        moves = [(before, after) for before, after in zip(rows[::2], rows[1::2], strict=True)
                 if self._still_applies(before, after)]
        try:
            self._write(moves)
        except LinearError as exc:
            if not exc.refused:
                raise
            # Linear will never take it. Show what Linear does have; retrying would lock this person out for good.
            self._outbox.unlink()
            self._load_tasks(org)

    def _still_applies(self, before: Task | None, after: Task) -> bool:
        now = self._remote.get(after.id)
        if now is None:
            return before is None  # not published yet; anything else has left the board since
        if _holder(now) == _holder(after):
            return False  # the last step of a save, so all of it arrived
        return after.status is Status.CANCELED or (before is not None and _holder(now) == _holder(before))

    def _write(self, moves: list[tuple[Task | None, Task]]) -> None:
        creates, details, publish = [], [], []
        for before, after in _blockers_first(moves):
            known = before or self._staged.get(after.id)
            if known is None:
                creates.append(Change("issueCreate", "IssueCreateInput", {
                    "id": after.id, "teamId": self._team, "parentId": after.parent, "title": after.title,
                    "description": after.brief, "stateId": self._state_named(STAGED[1])}))
            if known is None or _extras(known) != _extras(after):
                details.append(_attach(after.id, TASK_URL, "Team Board", _extras(after)))
            details += [Change("issueRelationCreate", "IssueRelationCreateInput",
                               {"type": "blocks", "issueId": blocker, "relatedIssueId": after.id})
                        for blocker in after.blocked_by if known is None or blocker not in known.blocked_by]
            # Said in the issue too, for whoever follows along in Linear.
            said = {"Result": (after.result, before and before.result), "Sent back": (after.note, before and before.note)}
            details += [Change("commentCreate", "CommentCreateInput",
                               {"issueId": after.id, "body": f"**{label}:** {now}"})
                        for label, (now, earlier) in said.items() if now and now != earlier]
            if before is None or _holder(before) != _holder(after):
                publish.append(Change("issueUpdate", "IssueUpdateInput",
                                      {"assigneeId": after.assignee, "stateId": self._state(after.status)}, after.id))
        self._linear.change(creates + details + publish)
        for _, after in moves:
            self._remote[after.id] = after
            self._staged.pop(after.id, None)
        self._outbox.unlink(missing_ok=True)

    def _state(self, status: Status) -> str:
        return self._state_named(STATES[status][1])

    def _state_named(self, name: str) -> str:
        try:
            return self._states[name]
        except KeyError:
            raise LinearError(f"The Linear team has no “{name}” status. Run setup again.") from None

    # -- the team --------------------------------------------------------------------------------

    def setup(self) -> None:
        """Prepare a Linear team for the board. Safe to run again: it only adds what is missing."""
        self._load_team()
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
        self._load_team()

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


def _holder(task: Task) -> tuple[str | None, Status]:
    """Who has it and where it stands. Always written together, so two people's writes cannot mix."""
    return task.assignee, task.status


def _blockers_first(moves: list[tuple[Task | None, Task]]) -> list[tuple[Task | None, Task]]:
    """A piece may only appear once everything it waits on has, or it would look free to start."""
    waiting, out = {after.id: (before, after) for before, after in moves}, []
    while waiting:
        free = [i for i, (_, t) in waiting.items() if not any(b in waiting for b in t.blocked_by)] or list(waiting)
        out += [waiting.pop(i) for i in free]
    # The task that was split goes last: until then its owner still has the whole plan.
    parents = {after.parent for _, after in moves}
    return sorted(out, key=lambda move: move[1].id in parents)


def _extras(task: Task) -> dict:
    return {"handed_by": task.handed_by, "human_only": "yes" if task.human_only else "no", "round": task.round,
            "result": task.result, "note": task.note, "run": task.run}


def _attach(issue: str, url: str, title: str, metadata: dict) -> Change:
    return Change("attachmentCreate", "AttachmentCreateInput",
                  {"issueId": issue, "url": url, "title": title, "metadata": metadata})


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
