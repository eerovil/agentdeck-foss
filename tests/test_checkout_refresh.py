"""A Work start brings the project's shared checkouts up to GitHub's master (#4233)."""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentdeck import checkout_refresh
from agentdeck.checkout_refresh import refresh_checkout, refresh_checkouts, refresh_for_start


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def commit(path: Path, name: str) -> str:
    (path / name).write_text(name)
    git(path, "add", name)
    git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", name)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path):
    """A checkout one commit behind its origin's master, on master."""
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", "-b", "master", str(origin)], check=True)
    commit(origin, "a")
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    tip = commit(origin, "b")
    return checkout, tip


def test_a_stale_checkout_on_master_moves_to_origins_tip(clone):
    clone, tip = clone
    assert refresh_checkout(str(clone)) == "updated"
    assert git(clone, "rev-parse", "HEAD") == tip
    assert refresh_checkout(str(clone)) == "current"


def test_a_detached_or_feature_branch_checkout_goes_onto_master(clone):
    clone, tip = clone
    # Left detached on an old commit, as quarry was; then on a branch holding nothing new.
    git(clone, "switch", "-q", "--detach", "HEAD")
    assert refresh_checkout(str(clone)) == "updated"
    assert git(clone, "branch", "--show-current") == "master"
    assert git(clone, "rev-parse", "HEAD") == tip
    git(clone, "switch", "-q", "-c", "hotfix")
    assert refresh_checkout(str(clone)) == "updated"
    assert git(clone, "branch", "--show-current") == "master"
    assert "hotfix" in git(clone, "branch")  # the branch itself is kept


def test_nothing_is_lost_or_moved_under_local_work(clone):
    clone, _ = clone
    before = git(clone, "rev-parse", "HEAD")
    (clone / "a").write_text("edited")
    assert refresh_checkout(str(clone)) == "dirty"
    git(clone, "checkout", "-q", "--", "a")
    git(clone, "switch", "-q", "-c", "mine")
    commit(clone, "c")
    assert refresh_checkout(str(clone)) == "own commits"
    assert git(clone, "branch", "--show-current") == "mine"
    git(clone, "switch", "-q", "--detach", before)
    # A local master with commits origin lacks is never reset.
    git(clone, "branch", "-qf", "master", "mine")
    assert refresh_checkout(str(clone)) == "local master has own commits"
    assert git(clone, "rev-parse", "HEAD") == before


def test_a_deck_checkout_or_a_missing_folder_is_left_alone(clone, tmp_path):
    clone, _ = clone
    (clone / "src" / "agentdeck").mkdir(parents=True)
    before = git(clone, "rev-parse", "HEAD")
    assert refresh_checkouts([str(clone), str(tmp_path / "nowhere"), ""]) == {
        str(clone): "an AgentDeck checkout",
        str(tmp_path / "nowhere"): "not a main checkout",
    }
    assert git(clone, "rev-parse", "HEAD") == before


def test_git_runs_with_the_decks_github_environment(clone, monkeypatch):
    """The deck's GitHub rule and no-prompt settings (#2289, #3632) reach every git step:
    an environment that points `origin` nowhere makes the fetch fail."""
    import os

    from agentdeck import github_identity

    clone, _ = clone
    nowhere = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{clone.parent / 'nowhere'}.insteadOf",
        "GIT_CONFIG_VALUE_0": str(clone.parent / "origin"),
    }
    monkeypatch.setattr(github_identity, "github_git_environment", lambda: nowhere)
    assert refresh_checkout(str(clone)).startswith("fetch failed")


def test_an_unreadable_local_master_is_never_reset(clone, monkeypatch):
    clone, _ = clone
    git(clone, "switch", "-q", "--detach", "HEAD")
    before = git(clone, "rev-parse", "HEAD")
    real = checkout_refresh._git

    def broken(path, *args):
        if args[0] == "rev-list" and args[-1].endswith("..refs/heads/master"):
            return 1, "timed out"
        return real(path, *args)

    monkeypatch.setattr(checkout_refresh, "_git", broken)
    assert refresh_checkout(str(clone)) == "local master is unreadable"
    assert git(clone, "rev-parse", "HEAD") == before


def test_an_ignored_file_is_not_overwritten(clone):
    clone, _ = clone
    (clone / ".git" / "info" / "exclude").write_text("b\n")
    (clone / "b").write_text("mine")
    assert refresh_checkout(str(clone)).startswith("fast-forward failed")
    git(clone, "switch", "-q", "--detach", "HEAD")
    assert refresh_checkout(str(clone)).startswith("switch failed")
    assert (clone / "b").read_text() == "mine"


def _config(tmp_path, repository, checkout):
    repo = SimpleNamespace(repository=repository, checkout=str(checkout))
    return SimpleNamespace(
        poller=SimpleNamespace(root=str(tmp_path / "poller")),
        work_controller=SimpleNamespace(repositories=[repo]),
    )


def _refresh_thread(repository):
    name = f"checkout-refresh {repository}"
    return next((t for t in threading.enumerate() if t.name == name), None)


def test_a_start_refreshes_its_own_projects_checkouts_only(clone, tmp_path, caplog):
    """#6396: the Work's own checkout, then those its project's overlay names; the log names
    one left alone and why, and another project's is never looked at."""
    own, tip = clone
    old = git(own, "rev-parse", "HEAD")
    edited = tmp_path / "edited"
    subprocess.run(["git", "clone", "-q", str(own), str(edited)], check=True)
    (edited / "a").write_text("edited")
    for project, path in (("shop", edited), ("other", tmp_path / "stranger")):
        base = tmp_path / "poller" / "instances" / project
        base.mkdir(parents=True)
        (base / "poller.toml").write_text(
            f'contract = 1\n[board]\norg = "{project}"\nproject_number = 7\n'
            '[[repos]]\nid = "code"\nholds_code = true\n'
            '[[repos]]\nid = "issues"\nholds_issues = true\n'
        )
        (base / "overlay.toml").write_text(f'[checkouts]\ncode = "{path}"\n')
    with caplog.at_level(logging.INFO):
        refresh_for_start(_config(tmp_path, "Shop/issues", own), "Shop/issues")
        if thread := _refresh_thread("Shop/issues"):
            thread.join(10)
    assert git(own, "rev-parse", "HEAD") == tip
    assert git(edited, "rev-parse", "HEAD") == old
    assert f"checkout refresh: {own} updated" in caplog.text
    assert f"checkout refresh: {edited} dirty" in caplog.text
    assert "stranger" not in caplog.text


def test_a_start_neither_waits_for_the_refresh_nor_sees_it_fail(clone, tmp_path, monkeypatch):
    clone, tip = clone
    gate = threading.Event()

    def unreadable(root):
        gate.wait(10)
        raise OSError("no overlay")

    monkeypatch.setattr("agentdeck.poller_ops.work_code_checkouts", unreadable)
    config = _config(tmp_path, "a/b", clone)
    refresh_for_start(config, "a/b")
    thread = _refresh_thread("a/b")
    assert thread is not None  # the call returned while the refresh still hangs
    gate.set()
    thread.join(10)
    assert git(clone, "rev-parse", "HEAD") == tip  # its own checkout all the same

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    refresh_for_start(config, "a/b")  # raises nothing
