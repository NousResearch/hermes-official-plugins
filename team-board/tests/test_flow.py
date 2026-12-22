"""The down / up / down-again contract, on the team from the original sketch."""

import itertools
import random

import pytest

from team_board.flow import CLOSED, Board, Draft, FlowError, Org, Person, Status

TEAM = [
    Person("alex", "Alex", "CEO"),
    Person("jordan", "Jordan", "Eng Lead", manager="alex"),
    Person("avery", "Avery", "Marketing Lead", manager="alex"),
    Person("sam", "Sam", "Ops Lead", manager="alex"),
    Person("casey", "Casey", "Engineer", manager="jordan"),
    Person("taylor", "Taylor", "Engineer", manager="jordan"),
    Person("morgan", "Morgan", "Finance", manager="sam"),
]


def board(people=TEAM):
    ids = itertools.count(1)
    return Board(Org(people), {}, lambda: f"T{next(ids)}")


def find(b, title):
    return next(t for t in b.tasks.values() if t.title == title and t.status is not Status.CANCELED)


def split(b, by, task, *drafts):
    b.plan(by, task.id, drafts)
    b.send(by, task.id)


def do(b, who, title):
    b.start(who, find(b, title).id)
    b.finish(who, find(b, title).id, f"{title}: finished")


def test_work_goes_down_comes_up_and_goes_down_again_until_the_origin_is_complete():
    b = board()
    b.launch("alex", "Mobile app")
    root = find(b, "Mobile app")
    split(b, "alex", root, Draft("Build app", assignee="jordan"), Draft("Plan finances", assignee="sam"))
    split(b, "jordan", find(b, "Build app"), Draft("API", assignee="casey"), Draft("Screens", assignee="taylor"))

    do(b, "casey", "API")
    assert b.needs("jordan") == [find(b, "API")]  # back to the person who handed it out, not to Alex
    assert find(b, "API") not in b.needs("alex")
    b.approve("jordan", find(b, "API").id)
    assert find(b, "Build app").status is Status.DELEGATED
    do(b, "taylor", "Screens")
    b.approve("jordan", find(b, "Screens").id)
    assert find(b, "Build app").status is Status.WRAP_UP

    # Jordan's check finds a gap, so it goes down again before Alex sees anything.
    split(b, "jordan", find(b, "Build app"), Draft("Offline mode", assignee="casey"))
    assert find(b, "Offline mode").round == 2
    do(b, "casey", "Offline mode")
    b.approve("jordan", find(b, "Offline mode").id)
    b.finish("jordan", find(b, "Build app").id, "App built")

    # One branch is reviewed as soon as it lands; Alex does not wait for finance.
    assert b.needs("alex") == [find(b, "Build app")]
    b.approve("alex", find(b, "Build app").id)
    assert b[root.id].status is Status.DELEGATED
    do(b, "sam", "Plan finances")
    b.approve("alex", find(b, "Plan finances").id)

    # Everything approved still does not close the origin: Alex checks the whole, and can go again.
    assert b[root.id].status is Status.WRAP_UP
    split(b, "alex", b[root.id], Draft("App store launch", assignee="avery"))
    do(b, "avery", "App store launch")
    b.approve("alex", find(b, "App store launch").id)
    b.finish("alex", root.id, "Shipped")
    assert all(t.status in CLOSED for t in b.tasks.values())


@pytest.mark.parametrize(("by", "to", "allowed"), [
    ("alex", "casey", True),     # skip a level
    ("jordan", "casey", True),
    ("jordan", "sam", True),     # same tier
    ("casey", "morgan", True),   # same tier, different manager
    ("jordan", "jordan", True),
    ("jordan", "morgan", False),  # someone else's report
    ("casey", "jordan", False),   # upward
])
def test_who_can_hand_work_to_whom(by, to, allowed):
    b = board()
    if allowed:
        assert b.launch(by, "Task", assignee=to)[0].assignee == to
    else:
        with pytest.raises(FlowError):
            b.launch(by, "Task", assignee=to)


def test_dependencies_hold_a_piece_until_the_other_is_approved():
    b = board()
    b.launch("jordan", "Release")
    split(b, "jordan", find(b, "Release"), Draft("Build", assignee="casey"),
          Draft("Test", assignee="taylor", after=(0,)))
    assert b.waiting_on(find(b, "Test")) == ["casey"]
    with pytest.raises(FlowError):
        b.start("taylor", find(b, "Test").id)
    do(b, "casey", "Build")
    assert b.waiting_on(find(b, "Test")) == ["jordan"]  # finished is not approved
    b.approve("jordan", find(b, "Build").id)
    assert find(b, "Test") in b.needs("taylor")
    with pytest.raises(FlowError):
        b.plan("jordan", find(b, "Release").id, [Draft("A", after=(1,)), Draft("B", after=(0,))])


def test_dropping_a_draft_frees_the_pieces_that_waited_on_it():
    b = board()
    b.launch("jordan", "Release")
    b.plan("jordan", find(b, "Release").id, [Draft("Build", assignee="casey"), Draft("Test", assignee="taylor", after=(0,))])
    b.cancel("jordan", find(b, "Build").id)
    b.send("jordan", find(b, "Release").id)
    assert find(b, "Test").blocked_by == ()


def test_agents_never_act_alone_where_a_human_is_required():
    auto = [Person(p.id, p.name, p.title, manager=p.manager, auto_start=True, auto_follow_up=True) for p in TEAM]
    b = board(auto)
    b.launch("jordan", "Agent work", assignee="casey")
    b.launch("jordan", "Sign the lease", assignee="casey", human_only=True)
    assert b.may_start_alone(find(b, "Agent work"))
    assert not b.may_start_alone(find(b, "Sign the lease"))

    b.launch("jordan", "Endless")
    for n in range(b.max_auto_rounds + 1):  # the plan itself, then three rounds of follow-ups
        assert b.may_follow_up_alone(find(b, "Endless"))
        split(b, "jordan", find(b, "Endless"), Draft(f"Piece {n}", assignee="taylor"))
        do(b, "taylor", f"Piece {n}")
        b.approve("jordan", find(b, f"Piece {n}").id)
    assert not b.may_follow_up_alone(find(b, "Endless"))


def test_no_sequence_of_actions_strands_a_task_or_half_applies():
    """Whatever people do, every open task waits on someone, and a refused action changes nothing."""
    reached = set()
    for seed in range(60):
        _wander(random.Random(seed), reached)
    assert reached >= set(Status) - CLOSED, "the walk must reach every open state to mean anything"


def _wander(rng, reached):
    b = board()
    b.launch("alex", "Root")
    people = [p.id for p in TEAM]
    for _ in range(200):
        task = rng.choice([t for t in b.tasks.values() if t.status not in CLOSED] or list(b.tasks.values()))
        # Mostly the two people who can act on it, so runs get deep; sometimes anyone, to test refusals.
        who = rng.choice([task.assignee or task.handed_by, task.handed_by, rng.choice(people)])
        if all(t.status in CLOSED for t in b.tasks.values()):
            b.launch(rng.choice(people), "Root")
        reached.add(task.status)
        drafts = [Draft(f"D{rng.random()}", assignee=rng.choice([*people, None]),
                        after=(0,) if n and rng.random() < 0.4 else ()) for n in range(rng.randint(0, 3))]
        action = rng.choice([
            lambda: b.plan(who, task.id, drafts), lambda: b.send(who, task.id), lambda: b.start(who, task.id),
            lambda: b.finish(who, task.id, "r"), lambda: b.approve(who, task.id),
            lambda: b.send_back(who, task.id, "gap"), lambda: b.decline(who, task.id, "busy"),
            lambda: b.redirect(who, task.id, rng.choice(people)), lambda: b.cancel(who, task.id),
            lambda: b.assign(who, task.id, rng.choice(people)),
        ])
        before = dict(b.tasks)
        try:
            action()
        except FlowError:
            assert b.tasks == before, "a refused action must change nothing"
        for t in b.tasks.values():
            if t.status in CLOSED:
                continue
            waiting = b.waiting_on(t)
            assert waiting, f"{t} waits on nobody"
            if t.status is Status.DELEGATED:
                assert any(p.status not in CLOSED for p in b.pieces(t.id)), f"{t} waits on finished pieces"
