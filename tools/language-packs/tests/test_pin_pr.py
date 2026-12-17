import base64
import subprocess

import pytest

import open_pin_pr as pin

OLD = "a" * 40
NEW = "b" * 40
ENTRY = f"name: hermes-language-packs\nsha: {OLD}\nsubdir: hermes-language-packs\nversion: \"0.1.0\"\ndefault: true\n"


class FakeGh:
    def __init__(self, existing_pr=None, branch_exists=False):
        self.calls, self.existing_pr, self.branch_exists = [], existing_pr, branch_exists

    def __call__(self, method, path, **fields):
        self.calls.append((method, path, fields))
        if method == "GET" and path.endswith(pin.ENTRY):
            return {"content": base64.b64encode(ENTRY.encode()).decode(), "sha": "blobsha"}
        if method == "GET" and "git/ref/heads/main" in path:
            return {"object": {"sha": "m" * 40}}
        if method == "POST" and path.endswith("/git/refs") and self.branch_exists:
            raise subprocess.CalledProcessError(422, "gh")
        if method == "GET" and path.endswith("/pulls"):
            return [{"number": 7}] if self.existing_pr else []
        if method == "POST" and path.endswith("/pulls"):
            return {"number": 9}
        return {}


def test_repin_changes_only_sha_and_version():
    assert pin.repin(ENTRY, NEW, "0.1.1") == ENTRY.replace(OLD, NEW).replace("0.1.0", "0.1.1")


def test_repin_refuses_an_entry_it_cannot_read():
    with pytest.raises(ValueError):
        pin.repin("name: x\n", NEW, "0.1.1")


def test_opens_a_pr_with_one_commit_on_the_fixed_branch():
    gh = FakeGh()
    assert pin.open_pin_pr(gh, NEW, "0.1.1", "+288 translated") == "opened PR #9"
    put = next(c for c in gh.calls if c[0] == "PUT")
    assert put[2]["branch"] == pin.BRANCH and put[2]["sha"] == "blobsha"
    assert base64.b64decode(put[2]["content"]).decode() == ENTRY.replace(OLD, NEW).replace("0.1.0", "0.1.1")
    created = next(c for c in gh.calls if c[0] == "POST" and c[1].endswith("/pulls"))
    assert "+288 translated" in created[2]["body"] and created[2]["base"] == "main"


def test_a_rerun_resets_the_branch_and_updates_the_open_pr():
    gh = FakeGh(existing_pr=True, branch_exists=True)
    assert pin.open_pin_pr(gh, NEW, "0.1.1", "") == "updated PR #7"
    patch = next(c for c in gh.calls if c[0] == "PATCH" and "git/refs" in c[1])
    assert patch[2] == {"sha": "m" * 40, "force": True}
    assert not any(c[0] == "POST" and c[1].endswith("/pulls") for c in gh.calls)


def test_nothing_to_do_when_already_pinned():
    gh = FakeGh()
    assert "nothing to do" in pin.open_pin_pr(gh, OLD, "0.1.0", "")
    assert not any(c[0] in ("PUT", "POST", "PATCH") for c in gh.calls)


def test_dry_run_writes_nothing():
    gh = FakeGh()
    assert pin.open_pin_pr(gh, NEW, "0.1.1", "x", dry_run=True).startswith("DRY RUN")
    assert [c[0] for c in gh.calls] == ["GET"]


def test_rejects_a_short_sha():
    with pytest.raises(ValueError):
        pin.open_pin_pr(FakeGh(), "abc123", "0.1.1", "")
