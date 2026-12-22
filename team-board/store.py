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
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable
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
_BY_NAME = {name: status for status, (_, name, _) in STATES.items()}
#: For a state someone picked or added in Linear itself.
_BY_CATEGORY = {"started": Status.WORKING, "completed": Status.DONE,
                "canceled": Status.CANCELED, "duplicate": Status.CANCELED}

_TEAM = """query($team: String!, $setup: String!) {
  viewer { id }
  team(id: $team) {
    id name
    states(first: 50) { nodes { id name } }
    members(first: 250) { nodes { id name title app active } }
  }
  attachmentsForURL(url: $setup, first: 1) {
    nodes { issue { id attachments(first: 250) { nodes { url metadata } } } }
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
      inverseRelations(first: 20) { nodes { type issue { id } } }
      attachments(first: 1, filter: {url: {eq: $url}}) { nodes { metadata } }
    }
  }
}"""


class LinearStore:
    """One person's view of one team's board. Not thread-safe; the caller holds a lock."""

    def __init__(self, linear: Linear, team: str, folder: Path, clock: Callable[[], float] = time.time):
        self._linear, self._team, self._clock = linear, team, clock
        self._drafts, self._outbox = folder / "drafts.json", folder / "outbox.json"
        folder.mkdir(parents=True, exist_ok=True)
        self._setup_url = f"{BASE_URL}/setup/{team}"
        self.me = ""
        self.presence: dict[str, dict] = {}
        self._remote: dict[str, Task] = {}
        self._states: dict[str, str] = {}
        self._setup_issue: str | None = None

    # -- reading ---------------------------------------------------------------------------------

    def load(self) -> Board:
        org = self._load_team()
        self._remote = self._load_tasks()
        if unsent := _read(self._outbox):
            self._finish_save(unsent)
        tasks = dict(self._remote)
        for draft in _read(self._drafts):
            if draft.id not in tasks and draft.parent in tasks:
                tasks[draft.id] = draft
        board = Board(org, tasks, lambda: str(uuid.uuid4()))
        self.save(board.settle())
        return board

    def online(self) -> dict[str, bool]:
        now = self._clock()
        return {who: now - float(p.get("seen", 0)) < ONLINE_SECONDS for who, p in self.presence.items()}

    def _load_team(self) -> Org:
        data = self._linear.query(_TEAM, team=self._team, setup=self._setup_url)
        self.me = data["viewer"]["id"]
        self._states = {s["name"]: s["id"] for s in data["team"]["states"]["nodes"]}
        found = data["attachmentsForURL"]["nodes"]
        entries: dict[str, dict] = {}
        self._setup_issue = None
        if found:
            self._setup_issue = found[0]["issue"]["id"]
            entries = {a["url"]: a["metadata"] for a in found[0]["issue"]["attachments"]["nodes"]}
        self.presence, people = {}, []
        members = [m for m in data["team"]["members"]["nodes"] if m["active"] and not m["app"]]
        known = {m["id"] for m in members}
        for member in members:
            role = entries.get(self._entry("role", member["id"]), {})
            here = self.presence[member["id"]] = entries.get(self._entry("here", member["id"]), {})
            manager = role.get("manager") or None
            people.append(Person(
                member["id"], member["name"], role.get("title") or member["title"] or "",
                tuple(f for f in role.get("focus", "").split(", ") if f),
                manager if manager in known else None,  # their manager left the team: they stand on their own
                here.get("auto_start") == "yes", here.get("auto_follow_up") == "yes",
            ))
        return Org(people)

    def _load_tasks(self) -> dict[str, Task]:
        tasks, after = {}, None
        while True:
            page = self._linear.query(_ISSUES, team=self._team, url=TASK_URL, after=after)["issues"]
            for issue in page["nodes"]:
                if issue["id"] != self._setup_issue:
                    tasks[issue["id"]] = _task(issue)
            if not page["pageInfo"]["hasNextPage"]:
                return tasks
            after = page["pageInfo"]["endCursor"]

    # -- saving ----------------------------------------------------------------------------------

    def save(self, changed: Iterable[Task]) -> None:
        """Save what one ``Board`` action returned."""
        changed = list(changed)
        if not changed:
            return
        ids = {t.id for t in changed}
        kept = [d for d in _read(self._drafts) if d.id not in ids]
        # A draft that was dropped before it was ever sent simply disappears.
        real = [t for t in changed if t.status is not Status.DRAFT
                and (t.status is not Status.CANCELED or t.id in self._remote)]
        _save(self._outbox, real)
        _save(self._drafts, kept + [t for t in changed if t.status is Status.DRAFT])
        self._write(real)

    def _finish_save(self, unsent: list[Task]) -> None:
        """An earlier save was cut off: finish it before anyone acts on half of it."""
        try:
            self._write(unsent)
        except LinearError as exc:
            if not exc.refused:
                raise
            # Linear will never take it. Show what Linear does have; retrying would lock this person out for good.
            self._outbox.unlink(missing_ok=True)
            self._remote = self._load_tasks()

    def _write(self, tasks: list[Task]) -> None:
        self._linear.change([c for task in tasks for c in self._issue_changes(task)]
                            + [c for task in tasks for c in self._blocker_changes(task)])
        self._remote.update({t.id: t for t in tasks})
        self._outbox.unlink(missing_ok=True)

    def _issue_changes(self, task: Task) -> list[Change]:
        """Only what differs from Linear, so an edit a colleague made to another field survives."""
        old = self._remote.get(task.id)
        if old == task:
            return []
        fields = {"title": task.title, "description": task.brief, "assigneeId": task.assignee,
                  "stateId": self._state(task.status)}
        out = []
        if old is None:
            fields |= {"id": task.id, "teamId": self._team, "parentId": task.parent}
            out.append(Change("issueCreate", "IssueCreateInput", fields))
        else:
            before = {"title": old.title, "description": old.brief, "assigneeId": old.assignee,
                      "stateId": self._state(old.status)}
            if fields := {k: v for k, v in fields.items() if v != before[k]}:
                out.append(Change("issueUpdate", "IssueUpdateInput", fields, task.id))
        if old is None or _extras(old) != _extras(task):
            out.append(_attach(task.id, TASK_URL, "Team Board", _extras(task)))
        # Said in the issue too, for whoever follows along in Linear.
        said = [(task.result, old.result if old else "", "Result"), (task.note, old.note if old else "", "Sent back")]
        out += [Change("commentCreate", "CommentCreateInput", {"issueId": task.id, "body": f"**{label}:** {now}"})
                for now, before, label in said if now and now != before]
        return out

    def _blocker_changes(self, task: Task) -> list[Change]:
        old = self._remote.get(task.id)
        return [Change("issueRelationCreate", "IssueRelationCreateInput",
                       {"type": "blocks", "issueId": blocker, "relatedIssueId": task.id})
                for blocker in task.blocked_by if old is None or blocker not in old.blocked_by]

    def _state(self, status: Status) -> str:
        try:
            return self._states[STATES[status][1]]
        except KeyError:
            raise LinearError(f"The Linear team has no “{STATES[status][1]}” status. Run setup again.") from None

    # -- the team --------------------------------------------------------------------------------

    def setup(self) -> None:
        """Prepare a Linear team for the board. Safe to run again: it only adds what is missing."""
        self._load_team()
        changes = [Change("workflowStateCreate", "WorkflowStateCreateInput",
                          {"teamId": self._team, "type": category, "name": name, "color": color})
                   for category, name, color in STATES.values() if name not in self._states]
        if self._setup_issue is None:
            issue = str(uuid.uuid4())
            changes += [
                Change("issueCreate", "IssueCreateInput", {
                    "id": issue, "teamId": self._team, "title": "Team Board setup (kept by Hermes)",
                    "description": "Holds who reports to whom and what they focus on. Change it on the Team page."}),
                _attach(issue, self._setup_url, "Team Board setup", {}),
            ]
        self._linear.change(changes)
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
        if self._setup_issue is None:
            raise LinearError("This Linear team is not set up for the board yet.")
        self._linear.change([_attach(self._setup_issue, self._entry(kind, person), title, metadata)])

    def _entry(self, kind: str, person: str) -> str:
        return f"{self._setup_url}/{kind}/{person}"


def create_team(linear: Linear, name: str) -> str:
    team = str(uuid.uuid4())
    linear.change([Change("teamCreate", "TeamCreateInput", {"id": team, "name": name.strip() or "Team Board"})])
    return team


def _task(issue: dict) -> Task:
    found = issue["attachments"]["nodes"]
    extra = found[0]["metadata"] if found else {}
    state = issue["state"]
    assignee = (issue["assignee"] or {}).get("id")
    # Without our attachment this issue was made in Linear by hand: its creator is the one who handed it out.
    handed_by = extra.get("handed_by") or (issue["creator"] or {}).get("id") or assignee or ""
    return Task(
        id=issue["id"], title=issue["title"], handed_by=handed_by, assignee=assignee or handed_by,
        brief=issue["description"] or "", parent=(issue["parent"] or {}).get("id"),
        status=_BY_NAME.get(state["name"]) or _BY_CATEGORY.get(state["type"], Status.INBOX),
        human_only=extra.get("human_only") == "yes",
        blocked_by=tuple(sorted(r["issue"]["id"] for r in issue["inverseRelations"]["nodes"] if r["type"] == "blocks")),
        round=int(extra.get("round", 1)), result=extra.get("result", ""), note=extra.get("note", ""),
    )


def _extras(task: Task) -> dict:
    return {"handed_by": task.handed_by, "human_only": "yes" if task.human_only else "no", "round": task.round,
            "result": task.result, "note": task.note}


def _attach(issue: str, url: str, title: str, metadata: dict) -> Change:
    return Change("attachmentCreate", "AttachmentCreateInput",
                  {"issueId": issue, "url": url, "title": title, "metadata": metadata})


def _read(path: Path) -> list[Task]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    return [Task(**{**row, "status": Status(row["status"]), "blocked_by": tuple(row["blocked_by"])}) for row in rows]


def _save(path: Path, tasks: list[Task]) -> None:
    part = path.with_suffix(".part")
    part.write_text(json.dumps([asdict(t) for t in tasks]), encoding="utf-8")
    part.replace(path)
