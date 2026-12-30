import asyncio
import subprocess
from pathlib import Path

import pytest
from public_copy import shipped

from agentdeck import deployment
from agentdeck.deployment import (
    _commit_subject,
    _read_blocked_reason,
    current_deployment_status,
    deployment_status,
    is_deploy_checkout,
    refresh_deployment_status,
    request_deploy,
)
from agentdeck.work_controller.runner import release_own_merge


def test_is_deploy_checkout_matches_only_the_checkout_root(tmp_path, monkeypatch):
    """Subdirectories — .worktrees/* especially — are exactly where work is
    supposed to happen (#786)."""
    repo = tmp_path / "live"
    worktree = repo / ".worktrees" / "issue-1"
    worktree.mkdir(parents=True)
    monkeypatch.setenv("AGENTDECK_REPO", str(repo))

    assert is_deploy_checkout(repo)
    assert is_deploy_checkout(str(repo))
    assert not is_deploy_checkout(worktree)
    assert not is_deploy_checkout(tmp_path / "elsewhere")
    assert not is_deploy_checkout(None)
    assert not is_deploy_checkout("")


def test_is_deploy_checkout_resolves_symlinked_spellings(tmp_path, monkeypatch):
    repo = tmp_path / "live"
    repo.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    monkeypatch.setenv("AGENTDECK_REPO", str(repo))

    assert is_deploy_checkout(alias)


def _git(repo, *args):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_commit_subject_resolves_a_deploy_marker(tmp_path):
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test User")
    (tmp_path / "release.txt").write_text("ready\n")
    _git(tmp_path, "add", "release.txt")
    _git(tmp_path, "commit", "-m", "Show useful deployment names")
    sha = _git(tmp_path, "rev-parse", "HEAD")

    deployment._SUBJECTS.clear()

    assert _commit_subject(str(tmp_path), sha) == "Show useful deployment names"


def test_commit_subject_returns_none_for_an_unknown_marker(tmp_path):
    _git(tmp_path, "init")

    deployment._SUBJECTS.clear()

    assert _commit_subject(str(tmp_path), "a" * 40) is None


def test_a_failed_subject_lookup_is_tried_again(monkeypatch):
    """A ``git show`` that timed out must not leave the subject unknown until a restart."""
    answers = [None, "Ship it"]
    monkeypatch.setattr(deployment, "_git_subject", lambda _repo, _sha: answers.pop(0))
    deployment._SUBJECTS.clear()

    assert _commit_subject("/repo", "b" * 40) is None
    assert _commit_subject("/repo", "b" * 40) == "Ship it"
    assert _commit_subject("/repo", "b" * 40) == "Ship it"  # kept: no third lookup


def test_a_marker_that_is_not_utf8_reads_as_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(tmp_path))
    (tmp_path / "web_sha").write_bytes(b"\xff\xfe")
    (tmp_path / "blocked").write_text("refused\n")

    status = deployment_status()

    assert status.frontend_sha is None
    assert status.blocked_reason == "refused"


def test_a_missing_or_empty_refusal_marker_is_not_a_blocked_deploy(tmp_path):
    """Absence and a torn write are the same thing here: no red pill without a
    reason to show in it."""
    assert _read_blocked_reason(tmp_path / "blocked") is None

    empty = tmp_path / "blocked"
    empty.write_text("\n  \n")
    assert _read_blocked_reason(empty) is None


def test_a_refusal_marker_reaches_the_pill_as_one_bounded_line(tmp_path):
    """The reason is script output, but it renders in every page's topbar, so only
    the first line survives and it cannot run away."""
    marker = tmp_path / "blocked"
    marker.write_text("live checkout is dirty\nand a second line\n")
    assert _read_blocked_reason(marker) == "live checkout is dirty"

    marker.write_text("noisy\x07 reason\n")
    assert _read_blocked_reason(marker) == "noisy reason"

    marker.write_text("x" * 500)
    capped = _read_blocked_reason(marker)
    assert capped is not None
    assert len(capped) == 200
    assert capped.endswith("…")


def test_a_blocked_deploy_is_visible_without_any_release_markers(tmp_path, monkeypatch):
    """`available` gates the whole pill, and a host that has never recorded a
    release is exactly where a stalled deploy is easiest to miss (#747)."""
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(tmp_path))
    (tmp_path / "blocked").write_text("live checkout is dirty and a deploy is waiting\n")

    status = deployment_status()

    assert status.blocked
    assert status.available
    assert status.blocked_reason == "live checkout is dirty and a deploy is waiting"


def test_the_mark_names_each_program_that_is_behind(tmp_path, monkeypatch):
    """#6844: a program without a record is not in use here; the runtime always is."""
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(tmp_path))
    new, old = "a" * 40, "b" * 40
    for record, sha in {"web": new, "runtime": new, "services": old, "speech": old}.items():
        (tmp_path / f"{record}_sha").write_text(f"{sha}\n")

    assert deployment_status().behind == ("Work services", "Speech")
    assert not deployment_status().in_sync

    for record in ("services", "speech"):
        (tmp_path / f"{record}_sha").write_text(f"{new}\n")
    assert deployment_status().behind == () and deployment_status().in_sync
    (tmp_path / "speech_sha").unlink()
    (tmp_path / "speech_failed_sha").write_text(f"{new}\n")  # given up on until a merge
    assert deployment_status().behind == ("Speech",)
    (tmp_path / "speech_failed_sha").unlink()
    (tmp_path / "runtime_sha").unlink()  # restarted by hand, not proven yet
    assert deployment_status().behind == ("Runtime",)


def test_a_render_on_the_event_loop_reads_no_deploy_file(tmp_path, monkeypatch):
    """#4849: every page renders the pill on the event loop, so the template global only
    reads what the collector's thread last read: no file, no ``git show``. Before that
    first read the pill is hidden; off a loop a miss reads at once."""
    state = tmp_path / "deploy"
    state.mkdir()
    (state / "blocked").write_text("refused: dirty checkout\n")
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(state))
    reads = []
    real = deployment.deployment_status

    def counted():
        reads.append(asyncio_loop_running())
        return real()

    monkeypatch.setattr(deployment, "deployment_status", counted)

    async def render():
        return current_deployment_status()

    assert not asyncio.run(render()).available  # nothing read yet: hidden, no read
    assert reads == []

    asyncio.run(asyncio.to_thread(refresh_deployment_status))  # the collector's read
    assert reads == [False]
    assert asyncio.run(render()).blocked_reason == "refused: dirty checkout"
    assert reads == [False], "a render must not reread the files"

    # Another state directory is another cache entry; off a loop, a miss reads.
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(tmp_path / "elsewhere"))
    assert not current_deployment_status().available
    assert reads == [False, False]


def asyncio_loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@shipped("systemd/agentdeck-deploy.path")
@pytest.mark.parametrize(
    ("repository", "branch", "asked"),
    [
        ("eerovil/agentdeck", "master", True),
        ("EeroVil/AgentDeck", "master", True),
        ("eerovil/agentdeck", "epic/12", False),
        ("acme/widgets", "master", False),
    ],
)
def test_only_a_merge_into_the_decks_own_master_asks_for_a_release(
    tmp_path, monkeypatch, repository, branch, asked
):
    """#6409: and it asks with the file the path unit watches."""
    monkeypatch.delenv("AGENTDECK_DEPLOY_STATE", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    unit = Path(__file__).parents[1] / "systemd" / "agentdeck-deploy.path"
    watched = [
        line.removeprefix("PathExists=").replace("%h", str(tmp_path))
        for line in unit.read_text().splitlines()
        if line.startswith("PathExists=")
    ]
    assert len(watched) == 1
    request = Path(watched[0])
    request.parent.mkdir(parents=True)

    release_own_merge(repository, branch)

    assert request.exists() is asked


def test_a_release_request_that_cannot_be_written_never_fails_the_merge(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(tmp_path / "missing"))

    request_deploy()

    assert "the timer will find the merge" in caplog.text
