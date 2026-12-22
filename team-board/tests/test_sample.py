"""The sample team drives the whole loop through the same view and actions the page uses."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from flow import FlowError  # noqa: E402
from sample import SampleTeam  # noqa: E402


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def test_only_offered_actions_are_needed_to_finish_the_whole_request():
    """Everyone just presses what the page offers them; the origin still completes, through a follow-up round."""
    clock = Clock()
    team = SampleTeam(clock)
    team.act("alex", "launch", None, {"title": "I want to make a mobile app"})
    prefer = ("send", "approve", "agent", "swarm", "self", "finish")
    rounds, most_agents = set(), 0
    for _ in range(400):
        for person in [p["id"] for p in team.view("alex")["people"]]:
            view = team.view(person)
            most_agents = max([most_agents, *(len(r["agents"]) for r in view["runs"])])
            mine = [t for t in view["tasks"] if t["id"] in view["needs"]
                    or (t["human_only"] and t["status"] == "working" and t["assignee"] == person)]
            for task in mine:
                rounds.add(task["round"])
                if person in ("jordan", "sam") and task["status"] == "inbox" and task["parent"] and "send" not in task["can"]:
                    team.act(person, "divvy", task["id"], {})
                    break
                step = next(a for a in prefer if a in task["can"])
                team.act(person, step, task["id"], {"text": "done"})
                break
        clock.now += 5
        root = next(t for t in team.view("alex")["tasks"] if t["parent"] is None)
        if root["status"] == "done":
            break
    assert root["status"] == "done"
    assert 2 in rounds, "the gap found in review must go down as a second round"
    assert most_agents == 7, "a swarm shows nested subagents, not one dot"


def test_an_unsent_plan_and_a_review_stay_private():
    team = SampleTeam(Clock())
    team.act("alex", "launch", None, {"title": "App"})
    assert len(team.view("alex")["tasks"]) == 4
    assert len(team.view("jordan")["tasks"]) == 1
    with pytest.raises(FlowError):
        team.act("jordan", "send", team.view("jordan")["tasks"][0]["id"], {})


def test_a_person_is_marked_needed_only_when_something_stops_without_them():
    team = SampleTeam(Clock())
    needed = lambda: {p["id"] for p in team.view("alex")["people"] if p["needed"]}  # noqa: E731
    [task] = [t for t in team.act("avery", "launch", None, {"title": "Launch post"})["tasks"] if t["parent"] is None]
    assert needed() == {"avery"}
    team.act("avery", "plan", task["id"], {"drafts": []})
    team.act("avery", "agent", task["id"], {})
    assert needed() == set(), "a running agent needs nobody"
