"""Several people's Hermes working one board: planning, agents, hand-back, review and follow-ups."""

import itertools
import json
import random
import uuid

import pytest

pytest.importorskip("graphql", reason="needs graphql-core; evals/ci.sh installs it")

from team_board.agents import Runs  # noqa: E402
from team_board.flow import CLOSED, Draft, FlowError, Status  # noqa: E402
from team_board.linear_api import LinearError  # noqa: E402
from team_board.mind import Check, Mind  # noqa: E402
from team_board.store import TASK_URL  # noqa: E402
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


class Memory(dict):
    """``ctx.state``: what stays on this computer."""

    def set(self, key, value):
        self[key] = json.loads(json.dumps(value))


class Desk:
    """One person's running Hermes, with the Desktop page next to it."""

    def __init__(self, office, person, **switches):
        self.office, self.person, self.mind, self.switches = office, person, ScriptedMind(), switches
        self.memory = Memory()
        #: Chats this page opened that are still working.
        self.chats = {}
        self.restart()

    def restart(self):
        office = self.office
        self.runs = Runs(lambda: self.memory.get("runs", {}), lambda kept: self.memory.set("runs", kept), lambda: office.now)
        self.team = LinearTeam(office.store(self.person), self.mind, self.runs, memory=self.memory,
                               switches=lambda: Switches(**self.switches), spawn=lambda work: work(),
                               clock=lambda: office.now)

    def now(self, call, *args):
        """Act on the board as this page last saw it."""
        self.office.linear.me = self.person
        return getattr(self.team, call)(*args)

    def do(self, call, *args):
        self.office.now += 20  # past the refresh interval: everyone sees what the others did
        return self.now(call, *args)

    def act(self, action, task=None, **args):
        return self.do("act", self.person, action, task, args)

    def view(self):
        return self.do("view")

    def task(self, title):
        return next(t for t in self.view()["tasks"] if t["title"] == title)

    def page(self, answer):
        """What the page does with an answer: open the chats it asks for, stop the ones it names."""
        for chat in answer["interrupt"]:
            self.chats.pop(chat, None)
        for launch in answer["launch"]:
            chat = f"chat-{self.person}-{next(CHATS)}"
            if self.now("attach", launch["run"], chat):
                self.chats[chat] = launch["task"]
        return answer


CHATS = itertools.count(1)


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
    assert casey.now("attach", launch["run"], "chat-1")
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
    taylor.now("attach", started["run"], "chat-2")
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
    [launch] = sam.act("agent", task)["launch"]
    sam.now("attach", launch["run"], "chat")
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


def test_a_models_plan_keeps_its_order_of_work_whatever_it_lists_first(office):
    board = office.board("alex")
    task = board.launch("alex", "App")[0]
    answer = {"pieces": [{"title": "Build", "after": [2], "assignee": "p0"}, {"title": " "},
                         {"title": "Requirements", "assignee": "p1", "after": [0]}]}
    build, requirements = Mind(lambda *_: answer).split(board, "alex", task)
    assert (build.after, requirements.after) == ((1,), ()), "the circle is cut, the order kept"
    board.plan("alex", task.id, [build, requirements])


def test_a_plan_survives_whatever_the_model_answers(office):
    org_people = office.board("alex")
    task = org_people.launch("alex", "App")[0]
    answer = {"pieces": [
        {"title": "A", "brief": "", "assignee": "p0", "human_only": False, "after": [1, 0, "x"]},
        {"title": "B", "brief": "", "assignee": "nobody", "human_only": "yes", "after": [0, 7]},
        {"title": "  "}, "junk",
    ]}
    first, second = Mind(lambda *_: answer).split(org_people, "alex", task)
    assert first.assignee in {"jordan", "sam"} and first.after == (1,)
    assert second.assignee is None and not second.human_only and second.after == (), "that would close a circle"
    org_people.plan("alex", task.id, [first, second])


# -- people acting at the same moment ------------------------------------------------------------


def test_reassigned_work_is_never_started_twice(office):
    alex, sam, jordan = Desk(office, "alex"), Desk(office, "sam", auto_start=True), Desk(office, "jordan", auto_start=True)
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.view()
    alex.now("act", "alex", "assign", task, {"to": "jordan"})
    assert len(jordan.now("tick")["launch"]) + len(sam.now("tick")["launch"]) == 1
    assert alex.task("X")["assignee"] == "jordan"
    assert not sam.view()["problem"], "Sam clicked nothing, so there is nothing to tell him"


def test_work_that_is_taken_away_stops_its_agent_wherever_it_runs(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    for take_away in (
        lambda task: alex.act("cancel", task),
        lambda task: office.linear.issues[task].update(stateId="state-Done"),
        lambda task: office.linear.issues[task].update(assigneeId="jordan"),
    ):
        task = alex.act("launch", title="X", assignee="sam")["tasks"][-1]["id"]
        sam.page(sam.act("agent", task))
        [chat] = sam.chats
        take_away(task)
        sam.page(sam.do("tick"))
        assert sam.chats == {} and sam.view()["runs"] == []
        with pytest.raises(FlowError):
            sam.do("finish_from", chat, "too late")


def test_a_stopped_agent_stays_stopped_and_cannot_hand_in_its_replacement(office):
    sam = Desk(office, "sam", auto_start=True)
    Desk(office, "alex").act("launch", title="X", assignee="sam")
    [first] = sam.do("tick")["launch"]
    sam.act("stop", first["task"])
    assert not sam.now("attach", first["run"], "late"), "it was stopped before its chat was open"
    sam.restart()
    assert sam.do("tick")["launch"] == [], "a stopped task waits for its person, also after a restart"
    [second] = sam.act("agent", first["task"])["launch"]
    assert sam.now("attach", second["run"], "new") and not sam.now("attach", second["run"], "another window")
    with pytest.raises(FlowError):
        sam.do("finish_from", "late", "stale")
    assert "Alex" in sam.do("finish_from", "new", "fresh") and sam.task("X")["result"] == "fresh"


def test_asking_for_a_plan_keeps_auto_start_away(office):
    alex, later = Desk(office, "alex", auto_start=True), []
    alex.team._spawn = later.append
    alex.act("launch", title="App", plan=True)
    assert alex.do("tick")["launch"] == []
    alex.restart()
    assert alex.do("tick")["launch"] == []
    later.pop()()
    assert alex.task("App")["status"] == "inbox"


def test_an_answer_about_an_older_version_is_not_shown(office):
    alex, sam, later = Desk(office, "alex"), Desk(office, "sam"), []
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.act("self", task)
    sam.act("finish", task, text="v1")
    assert alex.task("X")["advice"]["ok"]
    office.linear.issues[task]["description"] = "New requirements"
    alex.view()
    assert alex.mind.calls == [("piece", "X")] * 2

    alex.team._spawn = later.append
    root = next(t for t in alex.act("launch", title="Y", plan=True)["tasks"] if t["title"] == "Y")["id"]
    office.linear.issues[root]["title"] = "Something else"
    later.pop()()
    assert alex.task("Something else")["advice"]["ok"] is None
    assert not [t for t in alex.view()["tasks"] if t["status"] == "draft"]


# -- Linear not answering ------------------------------------------------------------------------


@pytest.mark.parametrize("steps", range(5))
def test_a_result_is_never_lost_or_seen_half_written(office, steps):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.page(sam.act("agent", task))
    [chat] = sam.chats
    office.linear.fail_after = steps
    sam.do("finish_from", chat, "delivered")
    seen = alex.task("X")
    assert seen["status"] == "working" or seen["result"] == "delivered"
    office.linear.fail_after = None
    sam.view()
    assert (alex.task("X")["status"], alex.task("X")["result"]) == ("review", "delivered")
    assert office.linear.comments.count((task, "**Result:** delivered")) == 1


def test_a_retry_never_undoes_what_someone_did_since(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.act("self", task)
    office.linear.fail_after = 0
    assert "will be sent" in sam.act("finish", task, text="delivered")["problem"]
    office.linear.fail_after = None
    alex.act("cancel", task)
    assert sam.view()["tasks"] == [] and alex.view()["tasks"] == []


def test_a_lost_answer_still_starts_the_agent_once(office):
    sam = Desk(office, "sam")
    task = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.view()
    post = sam.team._store._linear._post

    def lose_the_answer(text, variables):
        answer = post(text, variables)
        if text.startswith("mutation"):
            raise LinearError("Linear could not be reached.")
        return answer

    sam.team._store._linear._post = lose_the_answer
    assert sam.act("agent", task)["launch"] == [], "not before Linear says whose it is"
    sam.team._store._linear._post = post
    sam.page(sam.do("tick"))
    sam.page(sam.do("tick"))
    assert list(sam.chats.values()) == [task]


def test_the_page_never_says_saved_when_it_is_not(office):
    """Linear stops answering at all, before a click and while an agent finishes."""
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    first, second = (alex.act("launch", title=n, assignee="sam")["tasks"][-1]["id"] for n in "XY")
    sam.act("self", first)
    sam.page(sam.act("agent", second))
    [chat] = sam.chats

    def silent(text, variables):
        raise LinearError("Linear could not be reached.")

    post, sam.team._store._linear._post = sam.team._store._linear._post, silent
    with pytest.raises(LinearError, match="Nothing was changed"):
        sam.act("finish", first, text="by hand")
    assert "Saved" in sam.do("finish_from", chat, "by agent")
    sam.restart()
    sam.team._store._linear._post = post
    sam.view()
    assert (alex.task("X")["status"], alex.task("Y")["result"]) == ("working", "by agent")


def test_nothing_is_sent_while_linear_asks_for_a_pause(office):
    alex = Desk(office, "alex")
    asked = []

    def busy(text, variables):
        asked.append(office.now)
        raise LinearError("Linear asked us to slow down.", retry_after=300)

    post, alex.team._store._linear._post = alex.team._store._linear._post, busy
    for _ in range(10):
        with pytest.raises(LinearError):
            alex.view()
    assert len(asked) == 1
    office.now += 300
    alex.team._store._linear._post = post
    assert alex.view()["people"]


def test_a_background_thread_that_cannot_start_does_not_leave_it_thinking(office):
    alex = Desk(office, "alex")

    def full(_):
        raise RuntimeError("can't start new thread")

    alex.team._spawn = full
    alex.act("launch", title="App", plan=True)
    assert alex.task("App")["thinking"] is None and alex.task("App")["advice"]["ok"] is None


# -- everything at once --------------------------------------------------------------------------


def test_whatever_happens_the_board_and_the_agents_end_up_agreeing(tmp_path):
    seen = set()
    for seed in range(40):
        _busy_day(Office(tmp_path / str(seed)), random.Random(seed), seen)
    assert seen >= {"launched", "cut off", "stopped elsewhere", "someone left", "finished", "handed in late"}


IDLE = {"interrupt": [], "launch": []}


def _busy_day(office, rng, seen):
    linear = office.linear
    desks = {p: Desk(office, p, auto_start=rng.random() < 0.6, auto_follow_up=rng.random() < 0.5)
             for p in ("alex", "jordan", "sam", "casey", "taylor", "morgan")}

    def quietly(call):
        try:
            return call()
        except (FlowError, LinearError):
            return None

    for _ in range(90):
        desk = rng.choice([d for p, d in desks.items() if linear.people[p]["active"]])
        office.now += rng.choice([0, 1, 5, 16])
        linear.fail_after = rng.randrange(6) if rng.random() < 0.2 else None
        roll = rng.random()
        if roll < 0.35:
            if (answer := quietly(lambda: desk.now("tick"))) is not None:
                seen |= {"launched"} if answer["launch"] else set()
                seen |= {"stopped elsewhere"} if set(answer["interrupt"]) & desk.chats.keys() else set()
                for launch in answer["launch"]:
                    task = linear.issues[launch["task"]]
                    assert linear.attachments[launch["task"], TASK_URL]["human_only"] == "no"
                    assert all(linear._state(a)["type"] in ("completed", "canceled")
                               for a, b in linear.relations if b == launch["task"]), task["title"]
                desk.page(answer)
        elif roll < 0.5 and desk.chats:
            chat = rng.choice(list(desk.chats))
            said = quietly(lambda: desk.now("finish_from", chat, f"by {chat}"))
            if said:
                seen |= {"handed in late" if "as soon as" in said else "finished"}
                desk.chats.pop(chat)
        elif roll < 0.56:
            args = {"title": f"T{rng.random():.4f}", "plan": rng.random() < 0.7, "human_only": rng.random() < 0.2,
                    "assignee": rng.choice([None, "sam", "casey"])}
            desk.page(quietly(lambda: desk.now("act", desk.person, "launch", None, args)) or IDLE)
        elif roll < 0.6 and linear.issues:
            issue = rng.choice([i for i in linear.issues if "setup" not in linear.issues[i]["title"]] or [None])
            if issue:  # someone edits it in Linear itself
                linear.issues[issue].update(rng.choice([
                    {"stateId": "state-Done"}, {"stateId": "state-Canceled"}, {"stateId": "state-Todo"},
                    {"assigneeId": "taylor"}, {"assigneeId": None}]))
        elif roll < 0.61 and linear.people["jordan"]["active"]:
            linear.people["jordan"]["active"] = False
            desks["jordan"].chats.clear()
            seen.add("someone left")
        elif roll < 0.63:
            desk.restart()  # chats that were being stopped died with it
            desk.chats = {c: t for c, t in desk.chats.items() if desk.runs.claim_of(c, desk.person)}
        elif view := quietly(lambda: desk.now("view")):
            options = [(t["id"], a) for t in view["tasks"] for a in t["can"] if a != "cancel" or rng.random() < 0.1]
            if options:
                task, action = rng.choice(options)
                args = {"text": "note", "to": rng.choice(view["candidates"]), "drafts": [
                    {"title": "a", "assignee": rng.choice(view["candidates"]), "human_only": rng.random() < 0.3},
                    {"title": "b", "assignee": rng.choice(view["candidates"]), "after": [0]}]}
                desk.page(quietly(lambda: desk.now("act", desk.person, action, task, args)) or IDLE)
        if linear.fail_after == 0:
            seen.add("cut off")

    # The connection is back and every page gets a few turns: nothing may be left half done.
    linear.fail_after = None
    here = {p: d for p, d in desks.items() if linear.people[p]["active"]}
    for desk in here.values():
        desk.switches = {}
    for _ in range(6):
        for desk in here.values():
            desk.page(desk.do("tick"))
    views = {p: d.view() for p, d in here.items()}
    boards = [{t["id"]: (t["title"], t["status"], t["assignee"], t["result"]) for t in v["tasks"] if t["status"] != "draft"}
              for v in views.values()]
    assert all(b == boards[0] for b in boards), "everyone sees the same board"
    for issue in boards[0]:
        if boards[0][issue][1] in {s.value for s in CLOSED}:
            continue
        assert any(t["can"] for v in views.values() for t in v["tasks"] if t["id"] == issue), "someone can move it on"
        waits = next(t for t in views["alex"]["tasks"] if t["id"] == issue)["waiting_on"]
        assert waits and set(waits) <= here.keys(), "it waits on someone who is here"
    chats = [task for desk in here.values() for task in desk.chats.values()]
    assert len(chats) == len(set(chats)), "one agent per task"
    for person, desk in here.items():
        for task in desk.chats.values():
            assert boards[0][task][1:3] == (Status.WORKING.value, person), "no agent on work that is not theirs"
        sent = {t["id"] for t in views[person]["tasks"] if t["status"] == "working" and t["session"]}
        assert sent == set(desk.chats.values()), "the page shows exactly the chats that run"


def test_no_agent_is_opened_until_linear_has_confirmed_whose_task_it_is(office):
    sam = Desk(office, "sam")
    task = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.view()
    office.linear.fail_after = 0
    assert sam.act("agent", task)["launch"] == []
    office.linear.fail_after = None
    assert [launch["task"] for launch in sam.do("tick")["launch"]] == [task]


def test_a_retry_never_takes_back_what_someone_else_did_meanwhile(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.view()
    office.linear.fail_after = 0
    sam.act("self", task)
    office.linear.fail_after = None
    alex.act("assign", task, to="jordan")
    sam.view()
    assert (alex.task("X")["status"], alex.task("X")["assignee"]) == ("inbox", "jordan")


# -- the second review's cases -------------------------------------------------------------------


def test_a_chat_cannot_take_on_work_that_was_canceled_after_it_was_offered(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    [launch] = sam.act("agent", task)["launch"]
    alex.act("cancel", task)
    assert not sam.now("attach", launch["run"], "late")
    assert sam.view()["runs"] == [] and sam.do("tick")["launch"] == []


def test_a_hand_in_is_written_only_once_linear_says_the_task_is_still_the_agents(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.page(sam.act("agent", task))
    [chat] = sam.chats
    alex.act("cancel", task)
    post = sam.team._store._linear._post

    def reads_fail(text, variables):
        if not text.startswith("mutation"):
            raise LinearError("Linear could not be reached.")
        return post(text, variables)

    sam.team._store._linear._post = reads_fail
    assert "Saved" in sam.do("finish_from", chat, "late result")
    sam.team._store._linear._post = post
    sam.view()
    assert alex.view()["tasks"] == [] and office.linear._state(task)["type"] == "canceled"


def test_a_check_never_replaces_a_plan_that_is_already_there(office):
    alex, sam = Desk(office, "alex", auto_follow_up=True), Desk(office, "sam")
    root = alex.act("launch", title="App", plan=True)["tasks"][0]["id"]
    alex.act("plan", root, drafts=[{"title": "Piece", "assignee": "sam"}])
    alex.act("send", root)
    piece = sam.task("Piece")["id"]
    sam.act("self", piece)
    sam.act("finish", piece, text="done")
    alex.mind.check_whole = lambda *_: Check(False, "More is needed.", (Draft("Automatic", assignee="sam"),))
    alex.act("plan", root, drafts=[{"title": "My own idea", "assignee": "sam"}])
    alex.act("approve", piece)
    seen = {t["title"]: t["status"] for t in alex.view()["tasks"]}
    assert seen["My own idea"] == "draft" and "Automatic" not in seen


# -- the third review's cases --------------------------------------------------------------------


def test_a_result_waiting_to_be_sent_survives_its_reviewer_leaving(office):
    jordan, casey = Desk(office, "jordan"), Desk(office, "casey")
    task = jordan.act("launch", title="X", assignee="casey")["tasks"][0]["id"]
    casey.page(casey.act("agent", task))
    [chat] = casey.chats
    office.linear.fail_after = 0
    assert "Saved" in casey.do("finish_from", chat, "RESULT")
    office.linear.fail_after = None
    office.linear.people["jordan"]["active"] = False
    casey.view()
    seen = Desk(office, "alex").task("X")
    assert (seen["status"], seen["result"], seen["handed_by"]) == ("review", "RESULT", "alex")


def test_a_piece_already_handed_out_is_never_reset_by_a_late_retry(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    root = alex.act("launch", title="X", plan=True)["tasks"][0]["id"]
    alex.act("plan", root, drafts=[{"title": "p", "assignee": "sam"}])
    office.linear.fail_after = 4  # the piece is out, the request is not yet marked handed out
    alex.act("send", root)
    office.linear.fail_after = None
    piece = sam.task("p")["id"]
    sam.act("self", piece)
    sam.act("finish", piece, text="REAL")
    alex.view()
    assert (alex.task("p")["status"], alex.task("p")["result"]) == ("review", "REAL")


def test_a_cancel_cut_off_halfway_is_finished_without_starting_what_it_canceled(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam", auto_start=True)
    root = alex.act("launch", title="X", plan=True)["tasks"][0]["id"]
    alex.act("plan", root, drafts=[{"title": "first", "assignee": "sam"}, {"title": "second", "assignee": "sam"}])
    alex.act("send", root)
    office.linear.fail_after = 1
    alex.act("cancel", root)
    office.linear.fail_after = None
    alex.view()
    assert alex.view()["tasks"] == [] and sam.do("tick")["launch"] == []


def test_a_result_linear_will_never_take_does_not_lock_its_person_out(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.page(sam.act("agent", task))
    [chat] = sam.chats
    post = sam.team._store._linear._post

    def refuse_it(text, variables):
        if "OVERSIZED" in json.dumps(variables):
            raise LinearError("Linear refused: too large", refused=True)
        if not text.startswith("mutation") and office.now < 2000:
            raise LinearError("Linear could not be reached.")
        return post(text, variables)

    sam.team._store._linear._post = refuse_it
    sam.do("finish_from", chat, "OVERSIZED")
    office.now = 2000
    assert "could not be handed in" in sam.view()["problem"]
    assert sam.act("launch", title="Something else")["tasks"]


def _registered(office, tmp_path, monkeypatch, keys, reads_fail, flip_after_read, settings, state=None, cfg=None):
    """The plugin as Hermes loads it, on a Linear stand-in where each key belongs to the person it is named after."""
    import sys
    import types

    from team_board import register
    from team_board.linear_api import Linear

    fake = types.ModuleType("agent.secret_scope")
    fake.get_secret = lambda name: keys["key"]
    monkeypatch.setitem(sys.modules, "agent.secret_scope", fake)

    def post(self, text, variables):
        if reads_fail[0] and not text.startswith("mutation"):
            raise LinearError("Linear could not be reached.")
        if flip_after_read[0] and not text.startswith("mutation"):
            keys["key"], flip_after_read[:] = flip_after_read[1], [None]  # the key in Settings changes mid-call
        office.linear.me = self._credential().removeprefix("lin_api_").split("_")[0]  # lin_api_sam_renewed is Sam
        return office.linear.post(text, variables)

    monkeypatch.setattr(Linear, "_post", post)
    if state is None:
        state = Memory()
        state.data_dir = str(tmp_path / "plugin")
    cfg = {"team": "team-1"} if cfg is None else cfg
    rpcs, tools = {}, {}

    def set_config(name, value):
        settings.append((name, value))
        cfg[name] = value

    ctx = types.SimpleNamespace(
        llm=None, state=state, get_config=cfg.get, set_config=set_config,
        register_rpc=rpcs.__setitem__, register_tool=lambda name, _set, _schema, handler, **_: tools.update({name: handler}),
        register_hook=lambda *_, **__: None)
    register(ctx)
    raw = dict(rpcs)

    def as_the_page(name, handler):
        # The page sends the board it shows with every change; a test that names none means the board as it is now.
        def call(params, **kw):
            if name in ("act", "role", "switch", "connect") and "board" not in params:
                params = {**params, "board": raw["teams"]({}).get("board")}
            return handler(params, **kw)
        return call

    rpcs.update({name: as_the_page(name, handler) for name, handler in raw.items()})
    return rpcs, tools, state, cfg


def test_a_hermes_board_is_the_first_persons_who_connects_it_for_good(office, tmp_path, monkeypatch):
    keys, reads_fail, settings, flip = {"key": "lin_api_sam"}, [False], [], [None]
    rpcs, tools, state, cfg = _registered(office, tmp_path, monkeypatch, keys, reads_fail, flip, settings)
    finish = lambda chat, result: json.loads(tools["team_board_finish"]({"result": result}, session_id=chat))  # noqa: E731
    snapshot = lambda: json.dumps(office.linear.issues, sort_keys=True, default=str)  # noqa: E731
    office.linear.outsiders["zed"] = {"id": "zed", "name": "Zed", "title": None, "app": False, "active": True}

    Desk(office, "alex").act("launch", title="X", assignee="sam")
    Desk(office, "alex").act("launch", title="Y", assignee="sam")
    tasks = {t["title"]: t["id"] for t in rpcs["board"]({})["tasks"]}
    [x] = rpcs["act"]({"action": "agent", "task": tasks["X"]})["launch"]
    [y] = rpcs["act"]({"action": "agent", "task": tasks["Y"]})["launch"]
    assert rpcs["attach"]({"run": x["run"], "session": "sams-chat"})["yours"]

    # Jordan's key goes into Settings: the board keeps working for Sam with Sam's key, and connecting as Jordan is
    # refused without changing anything anywhere.
    keys["key"] = "lin_api_jordan"
    assert rpcs["board"]({})["me"] == "sam"
    before, settings_before = snapshot(), list(settings)
    assert rpcs["connect"]({"team": "team-1"})["elsewhere"] == "Sam"
    assert rpcs["connect"]({"name": "Another"})["elsewhere"] == "Sam"
    assert snapshot() == before and settings == settings_before and rpcs["board"]({})["me"] == "sam"

    # The key changes in the middle of Sam's own call: that call finishes as Sam, with Sam's key.
    assert rpcs["attach"]({"run": y["run"], "session": "sams-chat-2"})["yours"]
    flip[:] = [True, "lin_api_jordan"]
    assert "Handed back" in finish("sams-chat-2", "MINE")["message"]
    assert (Desk(office, "alex").task("Y")["assignee"], Desk(office, "alex").task("Y")["result"]) == ("sam", "MINE")

    # Sam renews his key and connects again: what was waiting here is his, and is kept. Moving the board to another
    # team waits until his agents here are done.
    reads_fail[0] = True
    assert "Saved" in finish("sams-chat", "RESULT")["message"]
    keys["key"], reads_fail[0] = "lin_api_sam_renewed", False
    assert rpcs["connect"]({"team": "team-1"})["me"] == "sam"
    assert Desk(office, "alex").task("X")["result"] == "RESULT"
    Desk(office, "alex").act("launch", title="W", assignee="sam")
    rpcs, tools, state, cfg = _registered(office, tmp_path, monkeypatch, keys, reads_fail, flip, settings, state, cfg)
    w = next(t["id"] for t in rpcs["board"]({})["tasks"] if t["title"] == "W")
    [wr] = rpcs["act"]({"action": "agent", "task": w})["launch"]
    assert rpcs["attach"]({"run": wr["run"], "session": "sams-chat-3"})["yours"]
    assert "still have this team's tasks" in rpcs["connect"]({"name": "Elsewhere"})["refused"]

    # Hermes restarts with someone else's key in Settings (Jordan, or Zed who is not even on the team): everything
    # refuses with the same answer every time, and nothing reaches Linear, the switches or Sam's agents. Even once
    # Sam's agents are done, the board stays Sam's.
    for person in ("jordan", "zed"):
        keys["key"] = f"lin_api_{person}"
        rpcs, tools, state, cfg = _registered(office, tmp_path, monkeypatch, keys, reads_fail, flip, settings, state, cfg)
        before, settings_before = snapshot(), list(settings)
        for name, params in [("board", {}), ("board", {}), ("tick", {}), ("switch", {"auto_start": True}),
                             ("role", {"person": "sam", "title": "changed", "focus": []}),
                             ("act", {"action": "agent", "task": w}), ("connect", {"team": "team-1"})]:
            assert rpcs[name](params).get("elsewhere") == "Sam", (person, name)
        assert "error" in finish("sams-chat-3", "NOT YOURS")
        assert snapshot() == before and settings == settings_before
    keys["key"] = "lin_api_sam"  # Sam's key back, and Connect again: the same Hermes is his board again
    assert rpcs["connect"]({"team": "team-1"})["me"] == "sam"
    assert "Handed back" in finish("sams-chat-3", "W DONE")["message"]
    keys["key"] = "lin_api_jordan"
    assert rpcs["connect"]({"team": "team-1"})["elsewhere"] == "Sam"


def test_someone_not_on_a_team_cannot_connect_this_hermes_to_it(office, tmp_path, monkeypatch):
    office.linear.outsiders["zed"] = {"id": "zed", "name": "Zed", "title": None, "app": False, "active": True}
    keys, settings = {"key": "lin_api_zed"}, []
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, keys, [False], [None], settings, cfg={})
    before = json.dumps(office.linear.issues, sort_keys=True, default=str)
    assert "not a member" in rpcs["connect"]({"team": "team-1"})["refused"]
    assert json.dumps(office.linear.issues, sort_keys=True, default=str) == before and settings == []

def test_connecting_a_new_team_sets_it_up_and_opens_it(office, tmp_path, monkeypatch):
    keys, settings = {"key": "lin_api_sam"}, []
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, keys, [False], [None], settings, cfg={})
    seen = rpcs["connect"]({"name": "Fresh"})
    assert seen["me"] == "sam" and settings[-1][0] == "team" and settings[-1][1]

def test_a_click_on_an_older_picture_of_a_task_is_not_acted_on(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]
    sam.page(sam.act("agent", task["id"]))
    with pytest.raises(FlowError, match="changed since you looked"):
        alex.act("cancel", task["id"], seen=task["version"])
    assert sam.view()["tasks"][0]["status"] == "working" and sam.chats


def test_many_corrections_at_once_never_keep_anyone_off_the_board(office):
    linear = office.linear
    for n in range(101):  # handed out, and every piece already closed in Linear
        parent, child = str(uuid.uuid4()), str(uuid.uuid4())
        linear.issues[parent] = {"id": parent, "teamId": "team-1", "title": f"P{n}", "stateId": "state-Handed out",
                                 "assigneeId": "alex", "creator": "alex"}
        linear.issues[child] = {"id": child, "teamId": "team-1", "title": f"C{n}", "stateId": "state-Done",
                                "assigneeId": "sam", "creator": "alex", "parentId": parent}
    alex = Desk(office, "alex")
    assert {t["status"] for t in alex.view()["tasks"] if t["parent"] is None} == {"wrap_up"}
    assert alex.act("launch", title="Something else")["tasks"]


def test_two_results_waiting_for_linear_are_both_handed_in(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam", auto_start=True)
    for title in ("X", "Y"):
        alex.act("launch", title=title, assignee="sam")
    sam.page(sam.do("tick"))
    post = sam.team._store._linear._post
    calls = {"n": 0}

    def flaky(text, variables):
        calls["n"] += 1
        if phase[0] == "away" and not text.startswith("mutation"):
            raise LinearError("Linear could not be reached.")
        if phase[0] == "cut" and text.startswith("mutation"):
            phase[0] = "back"
            raise LinearError("Linear could not be reached.")
        return post(text, variables)

    phase = ["away"]
    sam.team._store._linear._post = flaky
    for chat in list(sam.chats):
        assert "Saved" in sam.do("finish_from", chat, f"RESULT {chat}")
    phase[0] = "cut"  # reads are back; the first write is cut off
    sam.view()
    phase[0] = "back"
    sam.view()
    sam.view()
    assert {t["title"]: t["status"] for t in alex.view()["tasks"]} == {"X": "review", "Y": "review"}
    assert sam.do("tick")["launch"] == []


def test_a_cancel_cut_off_halfway_finishes_even_over_a_piece_made_in_linear(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam", auto_start=True)
    root = alex.act("launch", title="X", plan=True)["tasks"][0]["id"]
    alex.act("plan", root, drafts=[{"title": "first", "assignee": "sam"}])
    alex.act("send", root)
    manual = str(uuid.uuid4())  # a sub-issue someone added in Linear by hand: no board details on it
    office.linear.issues[manual] = {"id": manual, "teamId": "team-1", "title": "manual", "stateId": "state-To decide",
                                    "assigneeId": "sam", "creator": "alex", "parentId": root}
    office.linear.fail_after = 1
    alex.act("cancel", root)
    office.linear.fail_after = None
    alex.view()
    assert alex.view()["tasks"] == [] and sam.do("tick")["launch"] == []


def test_a_change_saved_by_another_version_of_the_board_never_locks_anyone_out(office):
    alex = Desk(office, "alex")
    alex.view()
    alex.team._store._outbox.write_text(json.dumps([[None, {"id": "x"}]]), encoding="utf-8")
    seen = alex.view()
    assert "set aside" in seen["problem"] and alex.act("launch", title="Something")["tasks"]


# -- the fifth review's cases --------------------------------------------------------------------


def test_a_result_linear_refused_is_never_started_again_by_itself_even_after_a_restart(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam", auto_start=True)
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.page(sam.do("tick"))
    [chat] = sam.chats
    post = sam.team._store._linear._post

    away = [True]

    def refuse(text, variables):
        if away[0] and not text.startswith("mutation"):
            raise LinearError("Linear could not be reached.")
        if "TOO BIG" in json.dumps(variables):
            raise LinearError("Linear refused: too large", refused=True)
        return post(text, variables)

    sam.team._store._linear._post = refuse
    assert "Saved" in sam.do("finish_from", chat, "TOO BIG")  # kept here while Linear is away
    away[0] = False
    assert "could not be handed in" in sam.view()["problem"]
    sam.restart()
    sam.team._store._linear._post = refuse
    # Back with Sam to look at, and held: auto-start never runs it a second time by itself.
    assert sam.do("tick")["launch"] == [] and office.linear._state(task)["type"] == "unstarted"


def test_a_start_waits_while_its_task_waits_on_something(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    other = alex.act("launch", title="First", assignee="alex")["tasks"][0]["id"]
    [offered] = sam.act("agent", task)["launch"]  # offered to the page, which has not opened its chat yet
    office.linear.relations.append((other, task))  # someone in Linear: X now waits on First
    assert not sam.do("attach", offered["run"], "late-chat")
    office.now += 120
    assert sam.do("tick")["launch"] == []


def test_a_finished_task_no_longer_shows_its_agent_to_teammates(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.page(sam.act("agent", task))
    sam.do("tick")
    assert [r["task"] for r in alex.view()["runs"]] == [task]
    [chat] = sam.chats
    sam.now("finish_from", chat, "done")
    assert alex.view()["runs"] == []


def test_the_first_result_after_a_restart_is_handed_in(office):
    alex, sam = Desk(office, "alex"), Desk(office, "sam")
    task = alex.act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    sam.page(sam.act("agent", task))
    [chat] = sam.chats
    sam.restart()  # nothing read from Linear yet in this new run
    assert "Handed back" in sam.do("finish_from", chat, "done")
    assert office.linear._state(task)["name"] == "In review"


def test_a_replaced_connection_writes_nothing_more(office):
    alex, later = Desk(office, "alex"), []
    alex.team._spawn = later.append
    app = alex.act("launch", title="App", plan=True)["tasks"][0]["id"]  # the planner is still thinking
    before = json.dumps(office.linear.issues, sort_keys=True, default=str)
    alex.team.retire()  # connected again meanwhile
    later.pop()()
    alex.restart()  # the new connection
    assert json.dumps(office.linear.issues, sort_keys=True, default=str) == before
    assert [t for t in alex.view()["tasks"] if t["parent"] == app] == []


def test_the_board_is_the_first_persons_as_soon_as_their_connect_succeeds(office, tmp_path, monkeypatch):
    from team_board import team as team_module

    keys, settings = {"key": "lin_api_sam"}, []
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, keys, [False], [None], settings, cfg={})
    view = team_module.LinearTeam.view
    monkeypatch.setattr(team_module.LinearTeam, "view", lambda *_: (_ for _ in ()).throw(LinearError("Linear is slow.")))
    assert "slow" in rpcs["connect"]({"team": "team-1"})["refused"]  # connected, but nothing could be shown yet
    monkeypatch.setattr(team_module.LinearTeam, "view", view)
    keys["key"] = "lin_api_jordan"
    assert rpcs["connect"]({"team": "team-1"})["elsewhere"] == "Sam"


def test_a_connect_that_fails_to_save_leaves_the_board_working(office, tmp_path, monkeypatch):
    keys, settings = {"key": "lin_api_sam"}, []
    rpcs, tools, state, _ = _registered(office, tmp_path, monkeypatch, keys, [False], [None], settings)
    x = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    [run] = rpcs["act"]({"action": "agent", "task": x})["launch"]
    assert rpcs["attach"]({"run": run["run"], "session": "sams-chat"})["yours"]
    keys["key"] = "lin_api_sam_renewed"
    saved = state.set
    monkeypatch.setattr(state, "set", lambda name, value: (_ for _ in ()).throw(OSError("disk full"))
                        if name == "owner" else saved(name, value))
    with pytest.raises(OSError):
        rpcs["connect"]({"team": "team-1"})
    # The board Sam had keeps working, agent and all.
    assert rpcs["board"]({})["me"] == "sam"
    assert "Handed back" in json.loads(tools["team_board_finish"]({"result": "done"}, session_id="sams-chat"))["message"]
    # Nothing of his is working now, and moving to a new team fails the same way: the board stays where it was.
    with pytest.raises(OSError):
        rpcs["connect"]({"name": "Elsewhere"})
    monkeypatch.setattr(state, "set", saved)
    rpcs["board"]({})
    assert state.get("owner")["team"] == "team-1" and {value for name, value in settings if name == "team"} <= {"team-1"}

def test_a_tick_paused_while_the_board_moves_teams_never_works_on_the_team_left(office, tmp_path, monkeypatch):
    import threading

    keys, settings = {"key": "lin_api_sam"}, []
    cfg = {"team": "team-1", "auto_start": True}
    pause, paused, go = [False], threading.Event(), threading.Event()

    rpcs, _, state, cfg = _registered(office, tmp_path, monkeypatch, keys, [False], [None], settings, cfg=cfg)
    rpcs["board"]({})
    read = state.get

    def read_then_pause(name, *default):
        value = read(name, *default)
        if name == "owner" and pause[0]:
            pause[0] = False
            paused.set()
            go.wait(10)
        return value

    monkeypatch.setattr(state, "get", read_then_pause)
    Desk(office, "alex").act("launch", title="Y", assignee="sam")
    pause[0] = True
    ticked = threading.Thread(target=rpcs["tick"], args=({},))
    ticked.start()
    assert paused.wait(10)
    out = []
    moved = threading.Thread(target=lambda: out.append(rpcs["connect"]({"name": "Elsewhere"})))
    moved.start()
    moved.join(2)  # a move that does not wait for the tick finishes here
    go.set()
    ticked.join(10)
    moved.join(10)
    y, now = Desk(office, "alex").task("Y"), read("owner")["team"]
    # Either the move was refused and the board works on team-1, or it moved for good and nothing started on team-1.
    if out and "me" in out[0]:
        assert now != "team-1" and y["status"] != "working", (now, y["status"])
    else:
        assert now == "team-1", now


def test_an_agent_starting_at_the_moment_the_board_moves_teams_keeps_the_board_where_it_is(office, tmp_path, monkeypatch):
    import threading

    from team_board import team as team_module

    made, settings, cfg = [], [], {"team": "team-1"}
    born = team_module.LinearTeam.__init__
    monkeypatch.setattr(team_module.LinearTeam, "__init__", lambda self, *a, **k: (made.append(self), born(self, *a, **k))[1])
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, {"key": "lin_api_sam"}, [False], [None], settings, cfg=cfg)
    x = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    made.clear()
    rpcs["board"]({})
    refresh, pause, paused, go = team_module.LinearTeam._refresh, [False], threading.Event(), threading.Event()

    def refresh_then_pause(self, *a, **k):
        refresh(self, *a, **k)
        if pause[0]:
            pause[0] = False
            paused.set()
            go.wait(10)

    monkeypatch.setattr(team_module.LinearTeam, "_refresh", refresh_then_pause)
    pause[0] = True
    started = threading.Thread(target=lambda: made[0].act("", "agent", x, {}))
    started.start()
    assert paused.wait(10)
    moved = threading.Thread(target=lambda: rpcs["connect"]({"name": "Elsewhere"}))
    moved.start()
    moved.join(2)  # a move that does not wait for the start finishes here
    go.set()
    started.join(10)
    moved.join(10)
    working = Desk(office, "alex").task("X")["status"] == "working"
    assert cfg["team"] == "team-1" or not working, (cfg["team"], working)


def test_a_chat_attaching_while_the_key_is_renewed_is_offered_again_not_lost(office, tmp_path, monkeypatch):
    from team_board import team as team_module

    keys = {"key": "lin_api_sam"}
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, keys, [False], [None], [], cfg={"team": "team-1",
                                                                                         "auto_start": True})
    Desk(office, "alex").act("launch", title="X", assignee="sam")
    [run] = rpcs["tick"]({})["launch"]
    attach = team_module.LinearTeam.attach
    renewals = iter(["lin_api_sam_renewed", "lin_api_sam_renewed_again"])

    def renew_first(self, *a):  # Sam renews his key (twice, even) just as his new chat attaches
        if (key := next(renewals, None)) is not None:
            keys["key"] = key
            assert rpcs["connect"]({"team": "team-1"})["me"] == "sam"
        return attach(self, *a)

    monkeypatch.setattr(team_module.LinearTeam, "attach", renew_first)
    assert rpcs["attach"]({"run": run["run"], "session": "sams-chat"}) == {"yours": False}  # the page drops that chat
    assert rpcs["attach"]({"run": run["run"], "session": "sams-chat-2"}) == {"yours": False}
    monkeypatch.setattr(team_module.LinearTeam, "attach", attach)
    from team_board import agents
    monkeypatch.setattr(agents, "OFFER_SECONDS", 0)  # a start nobody took is offered again a minute later
    rpcs["board"]({})
    [again] = [launch for launch in rpcs["tick"]({})["launch"] if launch["task"] == run["task"]]
    assert rpcs["attach"]({"run": again["run"], "session": "sams-chat-3"})["yours"]
    assert Desk(office, "alex").task("X")["status"] == "working"


def test_a_change_made_on_a_board_that_has_since_moved_is_never_made_on_the_new_one(office, tmp_path, monkeypatch):
    settings = []
    rpcs, _, state, _ = _registered(office, tmp_path, monkeypatch, {"key": "lin_api_sam"}, [False], [None], settings)
    seen = rpcs["board"]({})["board"]
    assert seen == "team-1"
    moved = rpcs["connect"]({"board": seen, "name": "Finance"})
    assert moved["board"] != seen
    before = json.dumps(office.linear.issues, sort_keys=True, default=str)

    # Clicks made on the team-1 board, arriving after the move: refused, nothing written anywhere.
    for name, params in [("act", {"action": "launch", "args": {"title": "For Engineering"}}),
                         ("role", {"person": "sam", "title": "First team only", "focus": []}),
                         ("switch", {"auto_start": True}),
                         ("connect", {"team": "team-1"}),
                         ("connect", {"name": "Another"})]:
        assert "meanwhile" in rpcs[name]({**params, "board": seen})["refused"], name
    assert json.dumps(office.linear.issues, sort_keys=True, default=str) == before
    assert state.get("owner")["team"] == moved["board"] and ("auto_start", True) not in settings
    # The same clicks on the board as it is now go through; a click on the sample board never reaches Linear.
    assert rpcs["act"]({"action": "launch", "args": {"title": "For Finance"}, "board": moved["board"]})["tasks"]
    for name, params in [("act", {"action": "launch", "args": {"title": "For the sample"}}),
                         ("connect", {"team": "team-1"}), ("switch", {"auto_start": True})]:
        assert "meanwhile" in rpcs[name]({**params, "board": "sample"})["refused"], name
        assert "meanwhile" in rpcs[name]({**params, "board": None})["refused"], name


def test_a_switch_made_on_a_board_never_lands_after_the_board_moved(office, tmp_path, monkeypatch):
    import threading

    paused, go = threading.Event(), threading.Event()

    class Settings(list):
        def append(self, item):
            if item == ("auto_follow_up", True) and not paused.is_set():  # team-1's switch is slow to write
                paused.set()
                go.wait(3)
            super().append(item)

    settings = Settings()
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, {"key": "lin_api_sam"}, [False], [None], settings)
    seen = rpcs["board"]({})["board"]
    on = threading.Thread(target=rpcs["switch"], args=({"auto_follow_up": True, "board": seen},))
    on.start()
    assert paused.wait(10)
    moved = []
    move = threading.Thread(target=lambda: moved.append(rpcs["connect"]({"board": seen, "name": "Finance"})))
    move.start()
    move.join(1)  # a Connect that does not wait for the switch moves the board here
    go.set()
    on.join(10)
    move.join(10)
    new = moved[0]["board"]
    assert rpcs["switch"]({"auto_follow_up": False, "board": new})["switches"]["auto_follow_up"] is False
    # Whatever order they ran in, team-1's switch came before the move: it never overrides the newer choice.
    assert [v for n, v in settings if n == "auto_follow_up"][-1] is False
    assert [n for n, _ in settings].index("auto_follow_up") < [n for n, v in settings].index("team")


def test_a_click_meeting_a_renewed_key_on_the_same_board_goes_through_once(office, tmp_path, monkeypatch):
    from team_board import team as team_module

    keys = {"key": "lin_api_sam"}
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, keys, [False], [None], [])
    seen = rpcs["board"]({})["board"]
    act, renewed = team_module.LinearTeam.act, []

    def renew_first(self, *a):  # Sam renews his key just as his click reaches the board
        if not renewed:
            keys["key"] = "lin_api_sam_renewed"
            renewed.append(rpcs["connect"]({"board": seen, "team": seen})["board"])
        return act(self, *a)

    monkeypatch.setattr(team_module.LinearTeam, "act", renew_first)
    rpcs["act"]({"action": "launch", "args": {"title": "Late", "assignee": "sam"}, "board": seen})
    assert renewed == [seen]
    assert [t["title"] for t in Desk(office, "alex").view()["tasks"]].count("Late") == 1


def test_a_start_that_fails_is_handed_back_on_its_board(office, tmp_path, monkeypatch):
    rpcs, *_ = _registered(office, tmp_path, monkeypatch, {"key": "lin_api_sam"}, [False], [None], [])
    x = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    [run] = rpcs["act"]({"action": "agent", "task": x})["launch"]
    assert rpcs["attach"]({"run": run["run"], "session": "sams-chat"})["yours"]
    # The chat could not be sent its brief: the page hands the start back, naming the board the start came with.
    stopped = rpcs["act"]({"action": "stop", "args": {"run": run["run"]}, "task": x, "board": run["board"]})
    assert "refused" not in stopped and Desk(office, "alex").task("X")["status"] != "working"


def test_the_board_moves_only_once_nothing_of_this_team_is_left_to_send(office, tmp_path, monkeypatch):
    reads_fail = [False]
    rpcs, tools, state, _ = _registered(office, tmp_path, monkeypatch, {"key": "lin_api_sam"}, reads_fail, [None], [])
    x = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    [run] = rpcs["act"]({"action": "agent", "task": x})["launch"]
    assert rpcs["attach"]({"run": run["run"], "session": "sams-chat"})["yours"]
    reads_fail[0] = True  # Linear cannot be reached as the agent hands its work in
    assert "Saved" in json.loads(tools["team_board_finish"]({"result": "DONE"}, session_id="sams-chat"))["message"]
    reads_fail[0] = False
    # Its agent is done, but its result is still to be handed in: the board stays until it is.
    assert "still being sent" in rpcs["connect"]({"name": "Elsewhere"})["refused"]
    assert state.get("owner")["team"] == "team-1"
    assert rpcs["connect"]({"team": "team-1"})["me"] == "sam"  # Linear answers (connecting again reads at once)
    assert Desk(office, "alex").task("X")["result"] == "DONE"
    assert rpcs["connect"]({"name": "Elsewhere"})["board"] != "team-1"


def test_a_result_saved_before_a_restart_keeps_the_board_on_its_team(office, tmp_path, monkeypatch):
    reads_fail, keys, settings = [False], {"key": "lin_api_sam"}, []
    rpcs, tools, state, cfg = _registered(office, tmp_path, monkeypatch, keys, reads_fail, [None], settings)
    x = Desk(office, "alex").act("launch", title="X", assignee="sam")["tasks"][0]["id"]
    [run] = rpcs["act"]({"action": "agent", "task": x})["launch"]
    assert rpcs["attach"]({"run": run["run"], "session": "sams-chat"})["yours"]
    reads_fail[0] = True
    assert "Saved" in json.loads(tools["team_board_finish"]({"result": "DONE"}, session_id="sams-chat"))["message"]
    # Hermes restarts, and the old team cannot be read yet: the board still knows what it owes that team.
    rpcs, tools, state, cfg = _registered(office, tmp_path, monkeypatch, keys, reads_fail, [None], settings, state, cfg)
    assert "refused" in rpcs["board"]({})
    reads_fail[0] = False
    assert "still being sent" in rpcs["connect"]({"name": "Elsewhere", "board": "team-1"})["refused"]
    assert state.get("owner")["team"] == "team-1"


def test_a_connect_that_fails_to_save_moves_nothing(office, tmp_path, monkeypatch):
    rpcs, _, state, _ = _registered(office, tmp_path, monkeypatch, {"key": "lin_api_sam"}, [False], [None], [])
    rpcs["board"]({})
    saved, writes = state.set, []

    def second_write_fails(name, value):  # the disk fills up partway through the move
        if name in ("owner", "connections"):
            writes.append(name)
            if len(writes) > 1:
                raise OSError("disk full")
        return saved(name, value)

    monkeypatch.setattr(state, "set", second_write_fails)
    try:
        moved = rpcs["connect"]({"name": "Elsewhere", "board": "team-1"})["board"]
    except OSError:
        moved = None
    monkeypatch.setattr(state, "set", saved)
    # Either it moved, completely, or nothing moved and the board works where it was: never half of each.
    view = rpcs["board"]({})
    assert view["board"] == state.get("owner")["team"] == (moved or "team-1")
    assert "tasks" in rpcs["act"]({"action": "launch", "args": {"title": "Still here"}, "board": view["board"]})
