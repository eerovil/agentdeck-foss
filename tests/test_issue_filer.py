"""The services loop that files every project's issues (#6096)."""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from agentdeck import issue_filer
from agentdeck.config import AppConfig
from agentdeck.poller_engine.state import EnginePaths, StateStore
from agentdeck.services_process import create_services_app


def _project(root, name, *files):
    folder = root / "instances" / name
    folder.mkdir(parents=True)
    for file in files or ("poller.toml", "overlay.toml"):
        (folder / file).write_text("contract = 1\n")
    return folder


def test_the_loop_visits_every_project_with_both_settings_files(tmp_path):
    """P1, P12: whichever program an old state file names, the loop is the one that files."""
    old = _project(tmp_path, "b-old")
    with StateStore(EnginePaths.from_base(old / "state.json")).transaction() as state:
        state["filer"] = "timer"
    _project(tmp_path, "a-new")
    _project(tmp_path, "no-overlay", "poller.toml")
    _project(tmp_path, "no-settings", "overlay.toml")
    gone = _project(tmp_path, "file-gone", "overlay.toml")
    (gone / "poller.toml").symlink_to(tmp_path / "removed.toml")
    # A settings file removed from the checkout is still visited, so its health says why.
    visited = [p.name for p in issue_filer.projects(tmp_path)]
    assert visited == ["a-new", "b-old", "file-gone"]
    assert issue_filer.visit(gone) == 78
    assert "could not be read" in (gone / "state.json").read_text()


def test_one_failing_project_does_not_stop_the_next(tmp_path, monkeypatch):
    """P5, P14: a crash and a refusal both leave the next project its turn."""
    for name in ("a", "b", "c"):
        _project(tmp_path, name)
    seen = []

    def visit(project):
        seen.append(project.name)
        if project.name == "a":
            raise RuntimeError("boom")
        return 78 if project.name == "b" else 0

    monkeypatch.setattr(issue_filer, "visit", visit)
    issue_filer.IssueFiler(tmp_path, 120).run_once()
    assert seen == ["a", "b", "c"]


@pytest.mark.parametrize("on", [None, False])
def test_the_services_process_runs_the_loop_unless_told_not_to(tmp_path, monkeypatch, on):
    """P16: staging says ``file_issues = false``; everywhere else the loop runs."""
    _project(tmp_path, "store")
    visited = threading.Event()
    monkeypatch.setattr(issue_filer, "FIRST_PASS_S", 0.0)
    monkeypatch.setattr(issue_filer, "visit", lambda project: visited.set() or 0)
    said = {} if on is None else {"file_issues": on}
    config = AppConfig.model_validate({"poller": {"root": str(tmp_path), **said}})
    with TestClient(create_services_app(config, watchdog=False)):
        assert visited.wait(5 if on is None else 0.05) is (on is None)
    assert not [t for t in threading.enumerate() if t.name == "issue-filer"]
