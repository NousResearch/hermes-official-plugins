"""The board survives a trip through Linear, including one that is cut off halfway."""

import random

import pytest

pytest.importorskip("graphql", reason="needs graphql-core; evals/ci.sh installs it")

from linear_stand_in import StandIn  # noqa: E402
from team_board.flow import CLOSED, Draft, FlowError, Status  # noqa: E402
from team_board.linear_api import Linear, LinearError  # noqa: E402
from team_board.store import LinearStore  # noqa: E402
from team_board.view import actions  # noqa: E402

MANAGERS = {"alex": None, "jordan": "alex", "sam": "alex", "casey": "jordan", "taylor": "jordan", "morgan": "sam"}


class Office:
    """Several people, each with their own Hermes and folder, sharing one Linear."""

    def __init__(self, folder):
        self.folder, self.now = folder, 1000.0
        self.linear = StandIn(MANAGERS, "alex")
        self.store("alex").setup()
        for person, manager in MANAGERS.items():
            self.store("alex").set_role(person, manager, f"{person} title", ["one", "two"])

    def store(self, person):
        self.linear.me = person
        client = Linear(lambda: "key", lambda: self.now)
        client._post = self.linear.post
        return LinearStore(client, "team-1", self.folder / person, lambda: self.now)

    def act(self, person, action, *args):
        store = self.store(person)
        board = store.load()
        changed = getattr(board, action)(person, *args)
        store.save(changed)
        return changed

    def board(self, person):
        store = self.store(person)
        return store.load()


@pytest.fixture
def office(tmp_path):
    return Office(tmp_path)


def test_people_see_each_others_work_but_not_unsent_plans(office):
    [root] = office.act("alex", "launch", "Mobile app")
    office.act("alex", "plan", root.id, [Draft("Build", "All of it", "jordan"), Draft("Sign lease", "", "sam", True, (0,))])
    assert len(office.board("alex").tasks) == 3
    assert len(office.board("jordan").tasks) == 1
    office.act("alex", "send", root.id)

    seen = {t.title: t for t in office.board("sam").tasks.values()}
    assert (seen["Build"].assignee, seen["Build"].handed_by, seen["Build"].parent) == ("jordan", "alex", root.id)
    assert seen["Sign lease"].human_only and seen["Sign lease"].blocked_by == (seen["Build"].id,)
    office.act("jordan", "start", seen["Build"].id)
    office.act("jordan", "finish", seen["Build"].id, "Built")
    assert office.board("alex").needs("alex")[0].result == "Built"
    assert (seen["Build"].id, "**Result:** Built") in office.linear.comments


def test_replanning_leaves_nothing_behind_in_linear(office):
    [root] = office.act("alex", "launch", "Mobile app")
    before = set(office.linear.issues)
    for n in range(5):
        office.act("alex", "plan", root.id, [Draft(f"Try {n}", assignee="jordan")])
    assert set(office.linear.issues) == before


@pytest.mark.parametrize("steps", range(13))
def test_a_save_cut_off_anywhere_is_finished_by_the_next_load(office, steps):
    [root] = office.act("alex", "launch", "Mobile app")
    office.act("alex", "plan", root.id, [Draft("A", "a", "jordan", True), Draft("B", "b", "sam", after=(0,))])
    office.linear.fail_after = steps
    try:
        office.act("alex", "send", root.id)
    except LinearError:
        pass
    office.linear.fail_after = None
    office.board("alex")
    seen = {t.title: t for t in office.board("jordan").tasks.values()}
    assert set(seen) == {"Mobile app", "A", "B"}
    assert seen["Mobile app"].status is Status.DELEGATED
    assert seen["A"].human_only and seen["B"].blocked_by == (seen["A"].id,)


def test_a_save_linear_refuses_does_not_lock_the_person_out(office):
    [root] = office.act("alex", "launch", "Mobile app")
    store = office.store("alex")
    changed = store.load().start("alex", root.id)
    post = store._linear._post

    def refuse(text, variables):
        if text.startswith("mutation"):
            raise LinearError("Linear refused: no", refused=True)
        return post(text, variables)

    store._linear._post = refuse
    with pytest.raises(LinearError):
        store.save(changed)
    assert store.load().tasks[root.id].status is Status.INBOX
    assert office.act("alex", "start", root.id)


def test_moving_an_issue_in_linear_itself_does_not_strand_its_parent(office):
    [root] = office.act("alex", "launch", "Mobile app")
    office.act("alex", "plan", root.id, [Draft("A", assignee="jordan")])
    office.act("alex", "send", root.id)
    piece = next(i for i, row in office.linear.issues.items() if row["title"] == "A")
    office.linear.issues[piece]["stateId"] = "state-Done"
    assert [t.id for t in office.board("alex").needs("alex")] == [root.id]


def test_only_a_live_hermes_vouches_for_its_agents(office):
    store = office.store("casey")
    store.load()
    store.report(auto_start=True, auto_follow_up=False, runs=[{"task": "T", "person": "casey", "agents": []}])
    viewer = office.store("alex")
    assert viewer.load().org["casey"].auto_start
    assert viewer.online()["casey"] and not viewer.online()["jordan"]
    assert len(viewer.runs()) == 1
    office.now += 600
    assert not viewer.online()["casey"] and viewer.runs() == []


def test_whatever_people_do_linear_holds_the_same_board(tmp_path):
    reached = set()
    for seed in range(6):
        _wander(Office(tmp_path / str(seed)), random.Random(seed), reached)
    assert reached >= set(Status) - CLOSED, "the walk must reach every open state to mean anything"


def _wander(office, rng, reached):
    for _ in range(60):
        open_tasks = [t for t in office.board("alex").tasks.values() if t.status not in CLOSED]
        if not open_tasks:
            office.act("alex", "launch", "Root")
            continue
        task = rng.choice(open_tasks)
        reached.add(task.status)
        who = rng.choice([task.assignee, task.handed_by])
        store = office.store(who)
        board = store.load()
        if task.id not in board.tasks:
            continue  # someone else's unsent draft
        drafts = [Draft(f"D{n}", assignee=rng.choice(["jordan", "sam"]), after=(0,) if n else ()) for n in range(2)]
        args = {"plan": [drafts], "finish": ["r"], "send_back": ["gap"], "decline": ["busy"]}
        offered = [a for a in actions(board, who, board.tasks[task.id]) if a not in ("assign", "redirect", "swarm", "agent")]
        if not offered:
            continue
        # Mostly split the request and finish its pieces; an even mix re-plans forever and nothing comes back up.
        usual = {"plan", "send"} if task.parent is None and task.status is Status.INBOX else \
            {"send", "self", "finish", "approve"}
        likely = [a for a in offered if a in usual]
        if not likely and rng.random() < 0.9:
            continue
        action = rng.choice(likely or offered)
        try:
            changed = getattr(board, {"self": "start"}.get(action, action))(who, task.id, *args.get(action, []))
        except FlowError:
            continue
        store.save(changed)
        after = office.store(who).load()
        assert after.tasks == {i: t for i, t in board.tasks.items() if t.status is not Status.CANCELED}


def test_what_is_in_linears_backlog_is_not_on_the_board(office):
    [task] = office.act("alex", "launch", "Old idea")
    office.linear.issues[task.id]["stateId"] = "state-Backlog"
    assert office.board("alex").tasks == {}


def test_when_someone_leaves_their_work_goes_to_whoever_was_above_them(office):
    [theirs] = office.act("alex", "launch", "Has it", "", "jordan")
    [handed] = office.act("jordan", "launch", "Handed it out", "", "casey")
    office.act("casey", "start", handed.id)
    office.act("casey", "finish", handed.id, "ok")
    office.linear.people["jordan"]["active"] = False
    board = office.board("alex")
    assert board.org["casey"].manager == "alex"
    assert {t.id for t in board.needs("alex")} == {theirs.id, handed.id}
    office.act("alex", "assign", theirs.id, "casey")
    office.act("alex", "approve", handed.id)
    assert office.board("casey").needs("casey")[0].id == theirs.id


def test_an_issue_nobody_has_waits_for_its_creator_to_choose(office):
    [task] = office.act("alex", "launch", "Made in Linear")
    office.linear.issues[task.id]["assigneeId"] = None
    office.linear.attachments.clear()
    office.store("alex").setup()
    board = office.board("alex")
    assert board.needs("alex")[0].assignee is None and actions(board, "alex", board[task.id]) == ["assign", "cancel"]


def test_two_edits_that_make_a_loop_can_still_be_repaired(office):
    first, second = office.store("alex"), office.store("jordan")
    write = first._linear.change

    def at_the_same_moment(changes):
        second.set_role("sam", "jordan", "", [])
        write(changes)

    first._linear.change = at_the_same_moment
    first.set_role("jordan", "sam", "", [])
    assert set(office.board("casey").org.people) == set(MANAGERS)
    office.store("alex").set_role("jordan", "alex", "", [])
    assert office.board("casey").org["sam"].manager == "jordan"


def test_two_people_setting_up_at_once_make_one_board(tmp_path):
    office = Office.__new__(Office)
    office.folder, office.now, office.linear = tmp_path, 1000.0, StandIn(MANAGERS, "alex")
    first, second = office.store("alex"), office.store("jordan")
    write = first._linear.change

    def at_the_same_moment(changes):
        if any(c.field == "issueCreate" for c in changes):
            second.setup()
        write(changes)

    first._linear.change = at_the_same_moment
    first.setup()
    assert len(office.linear.issues) == 1 and office.board("sam").tasks == {}


def test_a_large_team_is_read_whole(office):
    office.linear.people |= StandIn([f"p{n}" for n in range(300)], "p0").people
    for n in range(300):
        office.linear.attachments[office.store("alex")._setup_issue, office.store("alex")._entry("role", f"p{n}")] = \
            {"manager": "alex", "title": f"No. {n}", "focus": ""}
    org = office.board("p299").org
    assert len(org.people) == 306 and org["p299"].title == "No. 299"


def test_another_persons_key_on_this_computer_does_not_find_your_plan(office):
    [root] = office.act("alex", "launch", "Mobile app")
    office.act("alex", "plan", root.id, [Draft("Secret", assignee="sam")])
    office.linear.issues[root.id]["assigneeId"] = "jordan"
    store = office.store("alex")
    office.linear.me = "jordan"
    assert [t.title for t in store.load().tasks.values()] == ["Mobile app"]


def test_a_piece_reopened_in_linear_reopens_the_whole(office):
    [root] = office.act("alex", "launch", "Mobile app")
    office.act("alex", "plan", root.id, [Draft("A", assignee="jordan")])
    [piece, _] = office.act("alex", "send", root.id)
    office.linear.issues[piece.id]["stateId"] = "state-Done"
    assert office.board("alex")[root.id].status is Status.WRAP_UP
    office.linear.issues[piece.id]["stateId"] = "state-Todo"
    assert office.board("alex")[root.id].status is Status.DELEGATED


def test_issues_linked_in_a_circle_do_not_break_the_board(office):
    [a], [b] = office.act("alex", "launch", "A"), office.act("alex", "launch", "B")
    office.linear.relations += [(a.id, b.id), (b.id, a.id)]
    board = office.board("alex")
    assert board.waiting_on(board[a.id]) == ["alex"]


@pytest.mark.parametrize("build_first", [True, False])
@pytest.mark.parametrize("steps", range(8))
def test_a_piece_never_looks_free_before_what_it_waits_on_is_in_linear(office, steps, build_first):
    [root] = office.act("alex", "launch", "Mobile app")
    plan = [Draft("Build", assignee="jordan"), Draft("Test", assignee="sam", after=(0,))]
    if not build_first:
        plan = [Draft("Test", assignee="sam", after=(1,)), plan[0]]
    office.act("alex", "plan", root.id, plan)
    office.linear.fail_after = steps
    try:
        office.act("alex", "send", root.id)
    except LinearError:
        pass
    office.linear.fail_after = None
    board = office.board("sam")
    seen = {t.title: t for t in board.tasks.values()}
    assert "Test" not in seen or board.open_blockers(seen["Test"]), "it would start before Build was done"


def test_a_piece_moved_to_the_backlog_still_holds_what_waits_on_it(office):
    [root] = office.act("alex", "launch", "Mobile app")
    office.act("alex", "plan", root.id, [Draft("A", assignee="sam"), Draft("B", assignee="jordan", after=(0,))])
    first, second, _ = office.act("alex", "send", root.id)
    office.linear.issues[first.id]["stateId"] = "state-Backlog"
    board = office.board("jordan")
    assert first.id not in board.tasks and board.waiting_on(board[second.id]) == ["sam"]


@pytest.mark.parametrize("answer", [
    (400, b'{"errors": [{"message": "rate limited", "extensions": {"code": "RATELIMITED"}}]}'),
    (429, b"slow down"),
])
def test_slowing_down_never_throws_away_a_saved_change(office, answer):
    import io
    import urllib.error

    from team_board.linear_api import _refusal

    [task] = office.act("alex", "launch", "X")
    store = office.store("alex")
    changed = store.load().start("alex", task.id)
    post = store._linear._post

    def busy(text, variables):
        if text.startswith("mutation"):
            raise _refusal(urllib.error.HTTPError("x", answer[0], "busy", {"Retry-After": "30"}, io.BytesIO(answer[1])))
        return post(text, variables)

    store._linear._post = busy
    with pytest.raises(LinearError) as caught:
        store.save(changed)
    assert caught.value.retry_after == 30 and not caught.value.refused and store._outbox.exists()
    store._linear._post = post
    office.now += 30
    assert office.board("alex")[task.id].status is Status.WORKING


def test_a_start_that_crosses_a_reassignment_never_gives_the_task_back_to_its_old_owner(office):
    """Linear has no compare-and-set: a reassignment can land between the check and the write."""
    [task] = office.act("alex", "launch", "X", "", "sam")
    store = office.store("sam")
    changed = store.load().start("sam", task.id)
    check = store._current

    def reassigned_right_after(moves):
        now = check(moves)
        office.linear.issues[task.id]["assigneeId"] = "jordan"
        return now

    store._current = reassigned_right_after
    store.save(changed)
    assert office.board("alex")[task.id].assignee == "jordan"
