"""Several people's Hermes working one board: planning, agents, hand-back, review and follow-ups."""

import pytest

pytest.importorskip("graphql", reason="needs graphql-core; evals/ci.sh installs it")

from team_board.agents import Runs  # noqa: E402
from team_board.flow import Draft, FlowError  # noqa: E402
from team_board.mind import Check, Mind  # noqa: E402
from team_board.team import LinearTeam, Switches  # noqa: E402
from test_store import Office  # noqa: E402


class ScriptedMind:
    """Stands in for the model: splits to direct reports, and finds one gap the first time it checks a whole."""

    def __init__(self):
        self.calls = []

    def split(self, board, me, task):
        self.calls.append(("split", task.title))
        return [Draft(f"{task.title} / {p.name}", "", p.id) for p in board.org.reports(me)]

    def check_piece(self, board, me, task):
        self.calls.append(("piece", task.title))
        return Check(True, "Covers it.")

    def check_whole(self, board, me, task):
        self.calls.append(("whole", task.title))
        if any(p.round > 1 for p in board.pieces(task.id)):
            return Check(True, "Complete.")
        return Check(False, "Offline use is missing.", (Draft("Offline mode", "", board.org.reports(me)[0].id),))


class Desk:
    """One person's running Hermes."""

    def __init__(self, office, person, **switches):
        self.office, self.person, self.mind = office, person, ScriptedMind()
        self.runs = Runs(dict, lambda kept: None, lambda: office.now)
        self.team = LinearTeam(office.store(person), self.mind, self.runs, switches=lambda: Switches(**switches),
                               advice={}, keep_advice=lambda kept: None, spawn=lambda work: work(),
                               clock=lambda: office.now)

    def do(self, call, *args):
        self.office.linear.me = self.person
        self.office.now += 20  # past the refresh interval: everyone sees what the others did
        return getattr(self.team, call)(*args)

    def act(self, action, task=None, **args):
        return self.do("act", self.person, action, task, args)

    def view(self):
        return self.do("view")

    def task(self, title):
        return next(t for t in self.view()["tasks"] if t["title"] == title)


@pytest.fixture
def office(tmp_path):
    return Office(tmp_path)


def test_the_whole_loop_with_real_agent_events(office):
    alex, jordan = Desk(office, "alex"), Desk(office, "jordan", auto_follow_up=True)
    casey, taylor = Desk(office, "casey", auto_start=True), Desk(office, "taylor")

    # Asking for something plans it for the level below; nothing leaves until Alex sends it.
    root = next(t for t in alex.act("launch", title="App", plan=True)["tasks"] if t["parent"] is None)
    assert {t["title"] for t in alex.view()["tasks"]} == {"App", "App / Jordan", "App / Sam"}
    assert len(jordan.view()["tasks"]) == 1
    alex.act("send", root["id"])

    mine = jordan.task("App / Jordan")
    jordan.act("divvy", mine["id"])
    jordan.act("send", mine["id"])

    # Casey switched auto-start on, so their Hermes begins by itself. Taylor's waits for a click.
    [launch] = casey.do("tick")["launch"]
    assert "App / Jordan / Casey" in launch["prompt"] and "team_board_finish" in launch["prompt"]
    assert taylor.do("tick")["launch"] == []
    casey.team.attach(launch["task"], "chat-1")
    casey.runs.on_spawn("chat-1", "sub-1")
    casey.runs.on_spawn("sub-1", "sub-2")
    casey.runs.on_tool("sub-2")
    casey.runs.on_tool("chat-1b", "chat-1")  # the chat was compressed and carries on under a new id
    casey.do("tick")

    # Everyone sees the same live tree, and nobody can see which chat it is.
    [run] = alex.view()["runs"]
    assert [(a["parent"], a["tools"]) for a in run["agents"]] == [(None, 1), (0, 0), (1, 1)]
    assert "chat-1" not in str(alex.view()) and casey.view()["tasks"]

    with pytest.raises(FlowError):
        casey.do("finish_from", "sub-1", "a subagent may not hand the task back")
    assert "Jordan" in casey.do("finish_from", "chat-1b", "API is live")
    casey.do("tick")
    assert alex.view()["runs"] == []

    piece = jordan.task("App / Jordan / Casey")
    assert piece["result"] == "API is live" and piece["advice"]["ok"] is True
    jordan.act("approve", piece["id"])
    other = taylor.task("App / Jordan / Taylor")
    [started] = taylor.act("swarm", other["id"])["launch"]
    assert "subagents" in started["prompt"]
    taylor.team.attach(other["id"], "chat-2")
    taylor.do("finish_from", "chat-2", "Screens done")
    jordan.act("approve", other["id"])

    # Jordan's check found a gap and, with the switch on, sent the follow-up down without a click.
    assert casey.task("Offline mode")["round"] == 2
    assert ("whole", "App / Jordan") in jordan.mind.calls


def test_each_returned_piece_is_checked_once(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    alex.act("launch", title="Budget", assignee="sam")
    task = sam.task("Budget")
    sam.act("self", task["id"])
    sam.act("finish", task["id"], text="v1")
    for _ in range(5):
        alex.view()
    assert alex.mind.calls == [("piece", "Budget")]
    alex.act("send_back", task["id"], text="Add store fees")
    sam.act("self", task["id"])
    sam.act("finish", task["id"], text="v2")
    alex.view()
    assert alex.mind.calls == [("piece", "Budget")] * 2


def test_the_person_can_overrule_an_agent_that_keeps_finding_gaps(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    root = alex.act("launch", title="Budget", plan=True)["tasks"][0]["id"]
    [*_, piece] = [t for t in alex.view()["tasks"] if t["assignee"] == "sam"]
    alex.act("plan", root, drafts=[{"title": piece["title"], "assignee": "sam"}])
    alex.act("send", root)
    task = sam.task(piece["title"])
    sam.act("self", task["id"])
    sam.act("finish", task["id"], text="v1")
    alex.act("approve", task["id"])
    assert [t["title"] for t in alex.view()["tasks"] if t["status"] == "draft"] == ["Offline mode"]
    alex.act("finish", root, text="Good enough")
    assert {t["title"]: t["status"] for t in alex.view()["tasks"]} == {"Budget": "done", piece["title"]: "done"}


def test_an_agent_that_stops_to_ask_puts_the_task_in_front_of_its_person(office):
    sam = Desk(office, "sam")
    task = sam.act("launch", title="Pick a bank")["tasks"][0]["id"]
    sam.act("agent", task)
    sam.team.attach(task, "chat")
    assert sam.view()["needs"] == []
    sam.runs.on_spawn("chat", "sub")
    sam.runs.on_stop("chat")
    assert sam.view()["needs"] == [], "its subagent is still working"
    sam.runs.on_stop("sub")
    assert sam.view()["needs"] == [task]
    sam.runs.on_tool("chat")
    assert sam.view()["needs"] == []
    assert sam.act("stop", task)["interrupt"] == ["chat"]


def test_a_failing_model_is_not_called_again_and_again(office):
    alex = Desk(office, "alex")
    attempts = []

    def broken(*_):
        attempts.append(1)
        raise RuntimeError("no model")

    alex.mind.split = broken
    task = alex.act("launch", title="App", plan=True)["tasks"][0]
    assert alex.task("App")["advice"]["ok"] is None and not alex.task("App")["thinking"]
    alex.view()
    assert len(attempts) == 1
    alex.act("divvy", task["id"])
    assert len(attempts) == 2


def test_a_plan_survives_whatever_the_model_answers(office):
    org_people = office.board("alex")
    task = org_people.launch("alex", "App")[0]
    answer = {"pieces": [
        {"title": "A", "brief": "", "assignee": "p0", "human_only": False, "after": [1, 0, "x"]},
        {"title": "B", "brief": "", "assignee": "nobody", "human_only": "yes", "after": [0, 7]},
        {"title": "  "}, "junk",
    ]}
    first, second = Mind(lambda *_: answer).split(org_people, "alex", task)
    assert first.assignee in {"jordan", "sam"} and first.after == ()
    assert second.assignee is None and not second.human_only and second.after == (0,)
    org_people.plan("alex", task.id, [first, second])
