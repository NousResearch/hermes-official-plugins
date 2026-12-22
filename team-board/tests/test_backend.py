"""The backend route file, loaded the way the plugin host loads it."""

import importlib.util
import pathlib
import shutil
import sys

import pytest

pytest.importorskip("fastapi")

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(root):
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_team_board", root / "dashboard/plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_an_update_serves_the_new_code_and_never_takes_another_plugins_modules(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "view", object())  # some other plugin's module of the same name
    root = tmp_path / "team-board"
    shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns("node_modules", "__pycache__", "tests"))
    assert "marker" not in load(root).board("alex")

    source = (root / "view.py").read_text(encoding="utf-8")
    (root / "view.py").write_text(source.replace('"me": me,', '"me": me, "marker": "updated",', 1), encoding="utf-8")
    assert load(root).board("alex")["marker"] == "updated"


def test_a_refused_action_reaches_the_page_as_a_readable_message():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(load(ROOT).router)
    client = TestClient(app)
    answer = client.post("/act", json={"as": "casey", "action": "launch", "args": {"title": "  "}})
    assert (answer.status_code, answer.json()["detail"]) == (409, "Give it a title.")
