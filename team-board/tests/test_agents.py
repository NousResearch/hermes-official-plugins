"""The live agent tree is a count of real things, whatever order Hermes reports them in."""

from team_board.agents import Runs


def runs(kept=None):
    kept = {} if kept is None else kept
    return Runs(lambda: kept.get("k", {}), lambda now: kept.update(k=now), lambda: 1000.0)


def tree(r):
    [run] = r.snapshot("sam")[0]
    return [(a["parent"], a["state"], a["tools"]) for a in run["agents"]]


def test_a_subagent_that_ends_before_it_was_announced_does_not_run_forever():
    r = runs()
    r.start("claim", "task", "sam", swarm=True)
    r.attach("claim", "chat", "sam")
    r.on_stop("child")
    r.on_spawn("chat", "child")
    r.on_stop("chat")
    assert tree(r) == [(None, "idle", 0), (0, "completed", 0)] and r.snapshot("sam")[2] == {"task"}


def test_a_compressed_chat_is_still_the_same_agent_after_a_restart():
    kept = {}
    r = runs(kept)
    r.start("claim", "task", "sam", swarm=False)
    r.attach("claim", "chat", "sam")
    r.on_tool("chat-2", "chat")
    r.on_spawn("chat-2", "child")
    r = runs(kept)
    assert r.claim_of("chat-2", "sam") == "claim" and r.claim_of("child", "sam") is None
    r.on_tool("chat-2", "chat")
    r.on_tool("chat-3", "chat")
    assert tree(r) == [(None, "running", 2)] and r.end({"claim"}) is None and r.stops("sam") == ["chat-3"]


def test_a_chat_is_asked_for_again_only_when_nobody_opened_it():
    r, now = runs(), [1000.0]
    r._clock = lambda: now[0]
    r.start("claim", "task", "sam", swarm=True)
    assert r.offer("sam") == [("claim", "task", True)] and r.offer("sam") == []
    now[0] += 61
    assert r.offer("sam") and r.attach("claim", "chat", "sam")
    now[0] += 61
    assert r.offer("sam") == [] and r.attach("claim", "chat", "sam") and not r.attach("claim", "other", "sam")
