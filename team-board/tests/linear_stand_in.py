"""A stand-in Linear: runs the plugin's real requests against Linear's own published schema.

``linear.graphql`` is cut down from Linear's official SDL to the types the plugin touches, so a misspelt field, a
wrong input type or a missing argument fails here exactly as Linear would refuse it. It shows the requests are
well formed and the mapping round-trips. It does not show how Linear's servers behave.
"""

import pathlib
import uuid

from graphql import build_schema, graphql_sync
from team_board.linear_api import LinearError

SCHEMA = build_schema(pathlib.Path(__file__).with_name("linear.graphql").read_text(encoding="utf-8"))


def _page(rows, first, after):
    start = int(after or 0)
    return {"nodes": rows[start:start + first],
            "pageInfo": {"hasNextPage": len(rows) > start + first, "endCursor": str(start + first)}}


class StandIn:
    def __init__(self, people, me):
        self.people = {p: {"id": p, "name": p.title(), "title": None, "app": False, "active": True} for p in people}
        #: Linear users who are not on this team.
        self.outsiders: dict[str, dict] = {}
        self.me = me
        self.states = {n: {"id": f"state-{n}", "name": n, "type": t}
                       for n, t in (("Backlog", "backlog"), ("Todo", "unstarted"), ("Done", "completed"),
                                    ("Canceled", "canceled"))}
        self.issues, self.attachments, self.relations, self.comments = {}, {}, [], []
        self.requests, self.made, self.comment_ids = 0, [], set()
        #: Stop after this many more mutations, like a connection lost halfway through a save.
        self.fail_after = None

    def post(self, text, variables):
        self.requests += 1
        answer = graphql_sync(SCHEMA, text, root_value=self, variable_values=variables)
        if answer.errors:
            raise answer.errors[0].original_error or AssertionError(str(answer.errors[0]))
        return answer.data

    # -- queries ---------------------------------------------------------------------------------

    def viewer(self, info):
        return self.people.get(self.me) or self.outsiders[self.me]

    def team(self, info, id):
        return {"id": id, "name": "Board", "states": lambda info, **_: {"nodes": list(self.states.values())},
                "members": lambda info, first, after=None, **_: _page(list(self.people.values()), first, after)}

    def teams(self, info, **_):
        return {"nodes": self.made}

    def attachmentsForURL(self, info, url, **_):
        return {"nodes": [{"issue": self._issue(i)} for i, u in self.attachments if u == url]}

    def issues_page(self, after, ids=None):
        if ids is not None:  # asked for these by id: whatever their state
            return _page([self._issue(i) for i in self.issues if i in ids], 100, None)
        rows = [i for i in self.issues if self._state(i)["type"] != "canceled"]
        return _page([self._issue(i) for i in rows], 100, after)

    def _state(self, issue):
        return next(s for s in self.states.values() if s["id"] == self.issues[issue]["stateId"])

    def _issue(self, issue):
        row = self.issues[issue]
        person = lambda key: self.people.get(row.get(key))  # noqa: E731
        return {
            "id": issue, "title": row["title"], "description": row.get("description"), "state": self._state(issue),
            "parent": {"id": row["parentId"]} if row.get("parentId") else None,
            "assignee": person("assigneeId"), "creator": person("creator"),
            "inverseRelations": lambda info, **_: {
                "nodes": [{"type": "blocks", "issue": {"id": a}} for a, b in self.relations if b == issue]},
            "attachments": lambda info, first, after=None, filter=None, **_: _page(
                [{"url": u, "metadata": m} for (i, u), m in self.attachments.items()
                 if i == issue and (not filter or u == filter["url"]["eq"])], first, after),
        }

    # -- mutations -------------------------------------------------------------------------------

    def _step(self):
        if self.fail_after is not None:
            if self.fail_after == 0:
                raise LinearError("Linear could not be reached.")
            self.fail_after -= 1
        return {"success": True}

    def issueCreate(self, info, input):
        ok = self._step()
        if input["id"] in self.issues:
            raise LinearError("Linear refused: this id is taken", refused=True)
        assert input.get("parentId") is None or input["parentId"] in self.issues
        self.issues[str(uuid.UUID(input["id"]))] = {"stateId": "state-Todo", "creator": self.me, **input}
        return ok

    def issueUpdate(self, info, id, input):
        ok = self._step()
        self.issues[id].update(input)
        return ok

    def attachmentCreate(self, info, input):
        ok = self._step()
        assert all(isinstance(v, str | int | float) for v in input["metadata"].values()), "scalars only"
        self.attachments[input["issueId"], input["url"]] = input["metadata"]
        return ok

    def issueRelationCreate(self, info, input):
        ok = self._step()
        assert input["issueId"] in self.issues and input["relatedIssueId"] in self.issues
        self.relations.append((input["issueId"], input["relatedIssueId"]))
        return ok

    def commentCreate(self, info, input):
        ok = self._step()
        if input.get("id") in self.comment_ids:
            raise LinearError("Linear refused: this id is taken", refused=True)
        self.comment_ids.add(input.get("id"))
        self.comments.append((input["issueId"], input["body"]))
        return ok

    def teamCreate(self, info, input):
        ok = self._step()
        self.made.append({"id": input["id"], "name": input["name"], "key": "NEW"})
        return ok

    def workflowStateCreate(self, info, input):
        ok = self._step()
        assert input["name"] not in self.states
        self.states[input["name"]] = {"id": f"state-{input['name']}", "name": input["name"], "type": input["type"]}
        return ok


# graphql-core calls an attribute of the root value with the field's arguments; ``issues`` is also our data.
SCHEMA.query_type.fields["issues"].resolve = \
    lambda root, info, after=None, filter=None, **_: root.issues_page(after, (filter or {}).get("id", {}).get("in"))
