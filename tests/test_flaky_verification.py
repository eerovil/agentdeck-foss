"""A verification that failed only on tests the commit did not break counts as green (#2382).

On 2026-09-28 a flaky browser test and a test already broken on ``master`` failed most
full-suite runs, whatever the branch, and parked cards for about twenty card-hours. When a
verification fails on a few tests, the job queue now reruns them on the same commit (twice at
most) and runs what still fails once on the merge base, recording on each follow-up which
verification and which tests it is for. A test a rerun passed is flaky, one that fails on the
merge base too is broken on master; anything else keeps the verification red. Each forgiven
test gets one labelled fix issue.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from agentdeck.jobs import VERIFICATION
from agentdeck.poller_engine import flaky
from agentdeck.poller_engine.verification import credited_head, forgiven_tests
from agentdeck.run_evidence import RunEvidenceLedger
from agentdeck.work_overview import summarize_verification
from agentdeck.work_workspace import run_verifications

_EMPTY = hashlib.sha256(b"").hexdigest()
REPO = "eerovil/agentdeck"
FLAKE = "tests/test_work_stops.py::test_a_folded_group_stays_folded"
BROKEN = "tests/test_work_resolution.py::test_rename_a_work_on_a_phone_and_back"
SLOW = "AGENTDECK_RUN_TOO_SLOW=1"
REAL = "tests/test_cycle.py::test_the_branch_broke_this"


def _tested(head: str, *, base: str = "base-1", clean: bool = True) -> dict:
    return {
        "root": "/w",
        "head": head,
        "base_head": base,
        "repository": REPO,
        "staged_sha256": _EMPTY,
        "tracked_diff_sha256": _EMPTY if clean else "dirty",
        "untracked_sha256": _EMPTY,
        "untracked_count": 0,
    }


def _verif(job_id="v", *, failures=(FLAKE,), head="h", base="base-1", **extra) -> dict:
    """A finished verification row as the queue keeps it."""
    row = {
        "id": job_id,
        "cwd": "/w",
        "purpose": VERIFICATION,
        "run_id": "gen-1",
        "command": ["pytest", "-q"],
        "state": "failed" if failures else "done",
        "result_class": "failure" if failures else "success",
        "failures": list(failures),
        "failures_complete": True,
        "tested_branch": "topic",
        "tested_workspace": _tested(head, base=base),
        "verified_workspace": _tested(head, base=base),
        # Every failure is a test the merge base has, unless a case says otherwise (#2552).
        "base_present": list(failures),
    }
    row.update(extra)
    return row


def _follow(
    job_id, kind, tests, *, failures=(), head="h", of="v", state=None, passed=None, **extra
) -> dict:
    """A follow-up the queue submitted, with what it ran and how it ended. Its ``passed`` is
    what ``pytest -rA`` lists as passed: every requested test it did not fail, by default."""
    row = {
        "passed": [test for test in tests if test not in failures] if passed is None else passed,
        "id": job_id,
        "cwd": "/w",
        "follows": of,
        "follow_kind": kind,
        "follow_tests": list(tests),
        "command": ["pytest", "-q", *tests],
        "state": state or ("failed" if failures else "done"),
        "result_class": "failure" if failures else "success",
        "failures": list(failures),
        "failures_complete": True,
        "tested_workspace": _tested(head),
        "verified_workspace": _tested(head),
    }
    row.update(extra)
    return row


# --- the rule -------------------------------------------------------------------------


def test_a_failure_a_same_commit_rerun_passed_is_forgiven_as_flaky():
    rerun = _follow("r", flaky.RERUN, [FLAKE])

    assert flaky.forgiveness(_verif(), [rerun]) == (
        {"test": FLAKE, "kind": "flaky", "commit": "h", "job_id": "r"},
    )


def test_only_a_run_on_the_verifications_own_lane_forgives():
    """#6835: a test that fails in every pod and passes on this host is not flaky, and a
    failure in a pod says nothing about one here. A row with no lane ran here."""
    rerun = _follow("r", flaky.RERUN, [FLAKE])
    base = _follow("b", flaky.BASE, [FLAKE], head="base-1", failures=[FLAKE])
    for follow, kind in ((rerun, flaky.FLAKY), (base, flaky.BASE_BROKEN)):
        for ours, theirs, forgiven in (
            ("kube", "kube", True),
            ("kube", "local", False),
            ("local", "kube", False),
            ("kube", None, False),
            (None, "local", True),
        ):
            got = flaky.forgiveness(_verif(lane=ours), [dict(follow, lane=theirs)])
            assert [item["kind"] for item in got or ()] == ([kind] if forgiven else [])


@pytest.mark.parametrize("cwd", ["/w/backend", None])
def test_identical_node_ids_only_forgive_runs_proven_at_the_root(cwd):
    nested = _verif(cwd=cwd)
    assert flaky.follow_up(nested, [nested]) is None
    assert flaky.unfollowable_tree(nested) == flaky.UNKNOWN_SCOPE
    for child in (
        _follow("r", flaky.RERUN, [FLAKE]),
        _follow("b", flaky.BASE, [FLAKE], head="base-1", failures=[FLAKE]),
    ):
        assert flaky.forgiveness(_verif(), [child])
        assert not flaky.forgiveness(nested, [child])
        assert not flaky.forgiveness(_verif(), [dict(child, cwd=cwd)])
        assert not flaky.forgiveness(nested, [dict(child, cwd="/w/frontend")])


def test_a_rerun_that_lists_no_pass_forgives_nothing_and_is_rerun_again():
    """#4197: a rerun on the host skipped a test that needs Chrome and exited 0. Only a test
    the rerun's ``-rA`` summary lists as passed passed; a row from before that record has
    none, so it forgives nothing either."""
    skipped = _follow("r", flaky.RERUN, [FLAKE], passed=[])
    legacy = {key: value for key, value in _follow("r", flaky.RERUN, [FLAKE]).items()
              if key != "passed"}

    assert flaky.forgiveness(_verif(), [skipped]) is None
    assert flaky.forgiveness(_verif(), [legacy]) is None
    assert flaky.follow_up(skipped, [_verif(), skipped]) == flaky.FollowUp(
        flaky.RERUN, "v", (FLAKE,)
    )
    # #4864: the skip is named, on a base check too; a run that failed outside its tests,
    # or that ran and passed or failed them, names nothing.
    assert flaky.not_run(skipped) == (FLAKE,)
    assert flaky.not_run(_follow("b", flaky.BASE, [FLAKE, REAL], passed=[REAL])) == (FLAKE,)
    assert flaky.not_run(_follow("r", flaky.RERUN, [FLAKE], failures=[FLAKE])) == ()
    assert flaky.not_run(_follow("r", flaky.RERUN, [FLAKE], failures=["tests/x.py"])) == ()
    assert flaky.not_run(_follow("r", flaky.RERUN, [FLAKE])) == ()
    assert flaky.not_run(_verif(failures=())) == ()


def test_only_a_plain_pytest_verification_is_followed_up():
    """#4197: a wrapper script sets up what its tests need (an image, containers, a flag),
    so the same ids run bare would be skipped or fail for other reasons."""
    for command in (
        ["pytest", "-q"], ["uv", "run", "pytest"], [".venv/bin/pytest"],
        ["python", "-m", "pytest", "-q"],
        ["env", SLOW, "uv", "run", "pytest"], ["env", "AGENTDECK_RUN_TOO_SLOW=", "pytest"],
    ):
        assert flaky.runs_pytest(command), command
    for command in (["bin/test.sh"], ["sh", "-c", "pytest"], ["make", "test"], [], None,
                    ["env", "pytest"], ["env", SLOW], ["env", "-i", SLOW, "pytest"],
                    ["env", SLOW, "-u", "B", "pytest"], ["env", SLOW, "bin/test.sh"],
                    ["env", SLOW, "PYTEST_ADDOPTS=-x", "pytest"],
                    ["env", "PYTHONPATH=/w", "pytest"]):
        assert not flaky.runs_pytest(command), command
    wrapped = _verif(command=["bin/test.sh"])
    rerun = _follow("r", flaky.RERUN, [FLAKE])

    assert flaky.follow_up(wrapped, [wrapped]) is None
    assert flaky.forgiveness(wrapped, [wrapped, rerun]) is None
    assert flaky.not_pytest(wrapped) is True
    assert flaky.not_pytest(_verif()) is False
    assert flaky.not_pytest(_verif(command=["bin/test.sh"], failures=())) is False
    # Names hidden: the log says whether tests failed, or a build did (#6360).
    hidden = {**wrapped, "failures": [], "failures_complete": False}
    assert flaky.not_pytest(hidden, log_reports_failures=True)
    assert not flaky.not_pytest(hidden)


def test_a_failure_the_merge_base_run_also_failed_is_forgiven_as_broken_on_master():
    verification = _verif(failures=(BROKEN,))
    reruns = [_follow(f"r{n}", flaky.RERUN, [BROKEN], failures=[BROKEN]) for n in (1, 2)]
    base = _follow("b", flaky.BASE, [BROKEN], failures=[BROKEN], head="base-1")

    assert flaky.forgiveness(verification, [*reruns, base]) == (
        {"test": BROKEN, "kind": "base_broken", "commit": "base-1", "job_id": "b"},
    )


def test_a_pass_on_another_commit_or_a_failure_on_another_base_forgives_nothing():
    """A production change can break a test without touching it, so only this commit and
    this commit's own merge base are evidence."""
    elsewhere = _follow("r", flaky.RERUN, [FLAKE], head="other-branch")
    old_base = _follow("b", flaky.BASE, [FLAKE], failures=[FLAKE], head="base-0")
    not_mine = _follow("x", flaky.RERUN, [FLAKE], of="someone-else")

    assert flaky.forgiveness(_verif(), [elsewhere, old_base, not_mine]) is None


def test_only_a_tree_that_was_dirty_or_moved_is_named_as_why_there_is_no_rerun():
    """#2625: a rerun runs on a checkout of the verified head, which is the tree that failed
    only when that tree was clean and held still, so anything else gets no rerun and says so."""
    dirty = _verif(tested_workspace=_tested("h", clean=False))
    moved = _verif(verified_workspace=_tested("h", clean=False))

    assert flaky.follow_up(dirty, [dirty]) is None
    assert flaky.follow_up(moved, [moved]) is None
    assert flaky.unfollowable_tree(dirty) == flaky.DIRTY
    assert flaky.unfollowable_tree(moved) == flaky.MOVED
    assert flaky.unfollowable_tree(_verif()) is None, "a clean one is rerun instead"
    # A snapshot that was never taken proves nothing, so it names no reason (#2630 review).
    unread_after = _verif(verified_workspace=None)
    assert flaky.follow_up(unread_after, [unread_after]) is None
    assert flaky.unfollowable_tree(unread_after) is None
    assert flaky.unfollowable_tree(_verif(tested_workspace=None)) is None
    partial = {**_tested("h"), "root": "", "tracked_diff_sha256": "dirty"}
    assert flaky.unfollowable_tree(_verif(verified_workspace=partial)) is None
    assert flaky.unfollowable_tree(_verif(tested_workspace=partial)) is None
    # Something other than the tree keeps it from a rerun, so the tree is not the reason.
    many = tuple(f"tests/test_x.py::test_{n}" for n in range(flaky.MAX_FOLLOWED_FAILURES + 1))
    assert flaky.unfollowable_tree(_verif(failures=many, tested_workspace=_tested(
        "h", clean=False))) is None
    assert flaky.unfollowable_tree({**dirty, "failures_complete": False}) is None
    assert flaky.unfollowable_tree({**dirty, "purpose": ""}) is None
    assert flaky.unfollowable_tree(None) is None


def test_one_unexplained_failure_keeps_the_whole_verification_red():
    verification = _verif(failures=(FLAKE, REAL))
    rerun = _follow("r", flaky.RERUN, [FLAKE, REAL], failures=[REAL])
    base = _follow("b", flaky.BASE, [REAL], head="base-1")  # passes there: the branch broke it

    assert flaky.forgiveness(verification, [rerun, base]) is None


def test_a_rerun_whose_collection_failed_is_no_evidence_for_the_tests_it_never_ran():
    """Review of #2386: a module that fails to import reports the file, not the requested
    tests, so treating every unreported test as passed would forgive a real regression."""
    verification = _verif(failures=(FLAKE, REAL))
    module = FLAKE.split("::", 1)[0]
    broken = _follow("r", flaky.RERUN, [FLAKE, REAL], failures=[module])

    assert flaky.forgiveness(verification, [broken]) is None
    assert flaky.follow_up(broken, [verification, broken]) == flaky.FollowUp(
        flaky.RERUN, "v", (FLAKE, REAL)
    ), "no test counts as passed, so the next rerun takes both again"


def test_a_failed_rerun_whose_failures_are_all_requested_tests_still_proves_the_rest_passed():
    verification = _verif(failures=(FLAKE, REAL))
    rerun = _follow("r", flaky.RERUN, [FLAKE, REAL], failures=[REAL])

    assert flaky.follow_up(rerun, [verification, rerun]) == flaky.FollowUp(
        flaky.RERUN, "v", (REAL,)
    )


def test_a_rerun_that_failed_again_or_has_no_complete_result_is_not_a_pass():
    again = _follow("r1", flaky.RERUN, [FLAKE], failures=[FLAKE])
    cut = _follow("r2", flaky.RERUN, [FLAKE], failures_complete=False)
    dirty = _follow("r3", flaky.RERUN, [FLAKE], tested_workspace=_tested("h", clean=False))

    assert flaky.forgiveness(_verif(), [again, cut, dirty]) is None


def test_a_rerun_whose_tree_moved_while_it_ran_is_not_a_pass():
    """#2495: #2493's rerun read a clean commit, then its worker fixed the failing test while
    the pod was still copying the checkout. The rerun passed the fix, not the commit, and the
    commit's real failure was forgiven as flaky."""
    edited = _follow("r1", flaky.RERUN, [FLAKE], verified_workspace=_tested("h", clean=False))
    recommitted = _follow("r2", flaky.RERUN, [FLAKE], verified_workspace=_tested("fix"))
    unread = _follow("r3", flaky.RERUN, [FLAKE], verified_workspace=None)

    assert flaky.forgiveness(_verif(), [edited, recommitted, unread]) is None
    assert flaky.forgiveness(_verif(), [_follow("r4", flaky.RERUN, [FLAKE])]) is not None


def test_a_merge_base_run_whose_tree_moved_while_it_ran_is_no_evidence():
    verification = _verif(failures=(BROKEN,))
    reruns = [_follow(f"r{n}", flaky.RERUN, [BROKEN], failures=[BROKEN]) for n in (1, 2)]
    base = _follow(
        "b", flaky.BASE, [BROKEN], failures=[BROKEN], head="base-1",
        verified_workspace=_tested("base-1", clean=False),
    )

    assert flaky.forgiveness(verification, [*reruns, base]) is None


@pytest.mark.parametrize(
    "change",
    [
        {"verified_workspace": _tested("h", clean=False)},
        {"verified_workspace": None},
        {"failures_complete": False},
        {"command": ["pytest", "-x"]},
        {"command": ["pytest", "--maxfail=1"]},
        {"tested_workspace": _tested("h", clean=False)},
        {"failures": []},
        {"state": "done", "result_class": "success"},
        {"purpose": ""},
    ],
)
def test_a_verification_nobody_can_account_for_is_never_forgiven(change):
    assert flaky.forgiveness({**_verif(), **change}, [_follow("r", flaky.RERUN, [FLAKE])]) is None


# --- a test the branch added is its own (#2552) ----------------------------------------


def test_a_test_missing_on_the_merge_base_is_never_forgiven_even_when_a_rerun_passes():
    rerun = _follow("r", flaky.RERUN, [FLAKE])

    assert flaky.forgiveness(_verif(base_present=[]), [rerun]) is None


def test_no_follow_up_is_spent_on_a_verification_failing_on_the_branchs_own_test():
    assert flaky.follow_up(_verif(failures=(FLAKE, REAL), base_present=[FLAKE]), []) is None


def test_a_row_whose_base_could_not_be_read_forgives_nothing():
    row = _verif(base_present=None)

    assert flaky.forgiveness(row, [_follow("r", flaky.RERUN, [FLAKE])]) is None
    assert flaky.follow_up(row, []) is None


def test_a_row_that_never_recorded_the_base_forgives_nothing():
    row = _verif()
    del row["base_present"]

    assert flaky.forgiveness(row, [_follow("r", flaky.RERUN, [FLAKE])]) is None
    assert flaky.follow_up(row, []) is None


def test_a_merge_base_run_that_could_not_find_the_test_does_not_call_it_broken_there():
    """pytest exits 4 with no summary for an id the base does not have."""
    base = _follow(
        "b", flaky.BASE, [FLAKE], head="base-1", state="failed",
        result_class="failure", failures=(), failures_complete=False, exit_code=4,
    )
    reruns = [_follow(f"r{n}", flaky.RERUN, [FLAKE], failures=(FLAKE,)) for n in (1, 2)]

    assert flaky.forgiveness(_verif(), [*reruns, base]) is None


# --- the release rule reads the queue's answer ---------------------------------------


WORK = "github_issue:org/store#5"


def _verification_row(**overrides) -> dict:
    row = {**_verif(), "work_id": WORK, "verified_workspace": _tested("h")}
    row.update(overrides)
    row["tested_workspaces"] = {REPO: row["tested_workspace"]}
    row["verified_workspaces"] = {REPO: row["verified_workspace"]}
    return row


def _rerun_row() -> dict:
    """The queue's rerun that passed the flaky test on the same commit."""
    return _follow("r", flaky.RERUN, [FLAKE], work_id=WORK)


def test_a_verification_its_follow_ups_forgive_credits_its_commit():
    row = _verification_row()

    assert credited_head(row, run_id="gen-1", jobs=[row, _rerun_row()]) == "h"
    assert [item["test"] for item in forgiven_tests(row, [row, _rerun_row()])] == [FLAKE]


@pytest.mark.parametrize(
    ("overrides", "follow_ups"),
    [
        ({}, []),  # no follow-up has spoken yet: nothing is written back, nothing credits
        ({"failures": [FLAKE, REAL]}, [_follow("r", flaky.RERUN, [FLAKE])]),
        ({"failures_complete": False}, [_follow("r", flaky.RERUN, [FLAKE])]),
        ({"verified_workspace": _tested("h", clean=False)}, [_follow("r", flaky.RERUN, [FLAKE])]),
        ({"result_class": "infrastructure"}, [_follow("r", flaky.RERUN, [FLAKE])]),
    ],
)
def test_a_verification_not_forgiven_for_everything_credits_nothing(overrides, follow_ups):
    row = _verification_row(**overrides)

    assert credited_head(row, run_id="gen-1", jobs=[row, *follow_ups]) == ""


def test_the_work_names_the_forgiven_tests_beside_its_verified_commit():
    checks = run_verifications([_verification_row(), _rerun_row()], WORK)

    summary = summarize_verification(checks, "gen-1")

    assert summary.status == "verified"
    assert "after forgiving 1 failing test" in summary.label
    assert "test_a_folded_group_stays_folded" in summary.label


def test_the_verdict_survives_the_queue_forgetting_the_rows(tmp_path):
    """The follow-up is kept in the Work's evidence beside the verification, so the verdict is
    worked out the same way from the ledger alone -- nothing is amended onto the failed row."""
    ledger = RunEvidenceLedger(tmp_path)
    assert ledger.record(_verification_row())
    assert ledger.record(_rerun_row())

    rows = ledger.rows(work_id=WORK)

    [row] = [item for item in rows if item["id"] == "v"]
    assert "forgiven" not in row
    assert credited_head(row, run_id="gen-1", jobs=rows) == "h"


# --- the queue runs the follow-ups by itself ------------------------------------------


def _git_repo(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "master"], check=True)
    # Written rather than set one `git config` at a time: every git run is a process.
    with (path / ".git" / "config").open("a") as config:
        config.write(
            "[user]\n\temail = t@example.com\n\tname = t\n"
            '[remote "origin"]\n\turl = https://github.com/eerovil/agentdeck.git\n'
            "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
        )
    (path / "a.txt").write_text("one\n")
    # The merge base has the flaky test, so a failure on it is not the branch's own (#2552).
    flake_file, _, flake_name = FLAKE.partition("::")
    (path / flake_file).parent.mkdir(parents=True, exist_ok=True)
    (path / flake_file).write_text(f"def {flake_name}():\n    pass\n")
    subprocess.run(["git", "-C", str(path), "add", "a.txt", flake_file], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "one"], check=True)
    # `update-ref`, by hand: origin/master is the commit just made.
    head = (path / ".git" / "refs" / "heads" / "master").read_text()
    (path / ".git" / "refs" / "remotes" / "origin").mkdir(parents=True)
    (path / ".git" / "refs" / "remotes" / "origin" / "master").write_text(head)
    return path


def test_the_queue_reads_which_failing_tests_the_merge_base_already_has(tmp_path):
    """Present: an existing def, a parametrized case of it, a method. Absent: a new def in an
    old file, and anything in a file the branch added (#2552)."""
    from types import SimpleNamespace

    from agentdeck.jobs import _failures_present_on_base

    repo = _git_repo(tmp_path / "repo")
    flake_file = FLAKE.partition("::")[0]
    (repo / flake_file).write_text(
        (repo / flake_file).read_text()
        + "class TestGroup:\n    async def test_method(self):\n        pass\n"
    )
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "base 2"], check=True)
    base = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    with (repo / flake_file).open("a") as handle:
        handle.write("def test_added_here():\n    pass\n")
    (repo / "tests" / "test_new.py").write_text("def test_new():\n    pass\n")
    failing = [
        FLAKE,
        f"{FLAKE}[case-2]",
        f"{FLAKE}[a::b]",
        f"{flake_file}::TestGroup::test_method",
        f"{flake_file}::test_added_here",
        "tests/test_new.py::test_new",
    ]
    log = tmp_path / "log"
    log.write_text(
        "=== short test summary info ===\n"
        + "".join(f"FAILED {test} - AssertionError\n" for test in failing)
    )
    job = SimpleNamespace(log_path=str(log), cwd=str(repo), tested_workspace={"base_head": base})

    assert set(_failures_present_on_base(job)) == set(failing[:4])
    assert _failures_present_on_base(
        SimpleNamespace(log_path=str(log), cwd=str(repo), tested_workspace={})
    ) is None


# --- the queue brings the evidence itself (review of #2386) ---------------------------


def test_a_failed_verification_gets_its_failing_tests_rerun_on_the_same_commit():
    assert flaky.follow_up(_verif(), [_verif()]) == flaky.FollowUp(flaky.RERUN, "v", (FLAKE,))


def test_the_second_rerun_only_takes_the_tests_no_rerun_has_passed():
    verification = _verif(failures=(FLAKE, BROKEN))
    first = _follow("r1", flaky.RERUN, [FLAKE, BROKEN], failures=[BROKEN])

    plan = flaky.follow_up(first, [verification, first])

    assert plan == flaky.FollowUp(flaky.RERUN, "v", (BROKEN,))


def test_after_two_reruns_what_still_fails_runs_once_on_the_merge_base_and_then_nothing():
    verification = _verif(failures=(BROKEN,))
    reruns = [_follow(f"r{n}", flaky.RERUN, [BROKEN], failures=[BROKEN]) for n in (1, 2)]
    jobs = [verification, *reruns]

    assert flaky.follow_up(reruns[1], jobs) == flaky.FollowUp(flaky.BASE, "v", (BROKEN,))

    base = _follow("b", flaky.BASE, [BROKEN], head="base-1")
    assert flaky.follow_up(base, [*jobs, base]) is None, (
        "bounded: two reruns and one merge-base run per verification"
    )


def test_no_merge_base_run_without_a_known_merge_base():
    verification = _verif(failures=(BROKEN,), base="")
    reruns = [_follow(f"r{n}", flaky.RERUN, [BROKEN], failures=[BROKEN]) for n in (1, 2)]

    assert flaky.follow_up(reruns[1], [verification, *reruns]) is None


@pytest.mark.parametrize(
    "verification",
    [
        _verif(failures=tuple(f"tests/t.py::test_{n}" for n in range(11))),
        _verif(command=["pytest", "-x"]),
        _verif(failures_complete=False),
        {**_verif(), "purpose": ""},
    ],
)
def test_nothing_is_followed_up_that_could_not_be_forgiven_or_is_already(verification):
    assert flaky.follow_up(verification, [verification]) is None


def test_nothing_more_is_run_once_the_verification_is_forgiven():
    rerun = _follow("r1", flaky.RERUN, [FLAKE])

    assert flaky.follow_up(rerun, [_verif(), rerun]) is None


REPO_WORK = "github_issue:eerovil/agentdeck#1"


def _later(job_id="n", *, head="h2", **extra) -> dict:
    """A verification of the same Work queued after ``_verif``'s, at another head unless said."""
    row = _verif(job_id, head=head, state="running", failures=(), run_id="", work_id=REPO_WORK)
    return {**row, "submitted_at": 2.0, **extra}


def _queued(head: str, **extra) -> dict:
    """A verification still queued: no tested head yet, only the one it was submitted at."""
    row = {**_later(), "state": "queued", "tested_workspace": None, "verified_workspace": None}
    return {
        **row,
        "submitted_workspace": {"head": head, "repository": REPO, "branch": "topic"},
        **extra,
    }


@pytest.mark.parametrize(
    ("later", "followed"),
    [
        (_later(), False),
        (_queued("h2"), False),
        # A resubmission of the same head is not a move (#5186).
        (_later(head="h"), True),
        (_queued("h"), True),
        (_queued(""), True),
        (_later(work_id="github_issue:eerovil/agentdeck#2"), True),
        # The same Work however its owner and repository are cased (#5187 review).
        (_later(work_id=" GitHub_Issue:Eerovil/AgentDeck#1"), False),
        (_later(tested_workspace={**_tested("h2"), "repository": "eerovil/other"}), True),
        (_later(submitted_at=0.5), True),
        ({**_later(), "purpose": ""}, True),
    ],
)
def test_no_follow_up_once_the_work_verified_a_newer_head(later, followed):
    """#5186: a rerun and a merge-base run of a head the pull request had moved past spent a
    lane and woke the chat that had already queued a verification of its new head."""
    verification = _verif(work_id=REPO_WORK, run_id="", submitted_at=1.0)
    rerun = _follow("r1", flaky.RERUN, [FLAKE], failures=[FLAKE])

    assert (flaky.follow_up(verification, [verification, later]) is not None) is followed
    assert (flaky.follow_up(rerun, [verification, later, rerun]) is not None) is followed


def test_only_the_newest_valid_same_branch_replacement_counts():
    failed = _verif(work_id=REPO_WORK, run_id="", submitted_at=1.0)
    replacement = _later()
    sibling = _later("sibling", tested_branch="Topic", submitted_at=3.0)
    for state in ("running", "done", "queued"):
        other = dict(sibling, state=state)
        if state == "queued":
            other.update(
                tested_workspace=None,
                submitted_workspace={"head": "h2", "repository": REPO, "branch": "Topic"},
            )
        assert flaky.follow_up(failed, [failed, other]) == flaky.FollowUp(
            flaky.RERUN, "v", (FLAKE,)
        )
        for pair in ([replacement, other], [other, replacement]):
            assert flaky.superseded_by(failed, pair) == replacement
    for bad in (None, "bad", "NaN", float("inf"), float("-inf")):
        invalid = _later("bad", submitted_at=bad)
        for pair in ([replacement, invalid], [invalid, replacement]):
            assert flaky.superseded_by(failed, pair) == replacement
            assert flaky.superseded_by(dict(failed, submitted_at=bad), pair) is None
    for unknown in (None, "", " ", 7):
        assert flaky.superseded_by(failed, [_later(tested_branch=unknown)]) is None
    assert flaky.superseded_by(failed, [_later(submitted_at=1.0)]) is None


@pytest.mark.parametrize("stage", ["first", "second", "base", "interrupt"])
@pytest.mark.parametrize("replacement", [True, False])
async def test_restart_finishes_one_pending_decision(tmp_path, monkeypatch, stage, replacement):
    import time

    from test_jobs import _queue, _row, _write_jobs

    from agentdeck import jobs

    now = time.time()
    monkeypatch.setattr(jobs, "_pinned_checkout", lambda *_: str(tmp_path))
    monkeypatch.setattr(jobs, "_remove_pinned_checkout", lambda *_: None)
    monkeypatch.setattr(jobs, "_local_argv", lambda *args: [])
    snapshot = dict(_tested("h"), root=str(tmp_path), branch="topic")
    verification = _verif(run_id="", work_id=REPO_WORK, submitted_at=now - 5)
    attempts = {"first": 0, "second": 1, "base": 2, "interrupt": 0}[stage]
    rows = [verification] + [
        _follow(f"r{i}", flaky.RERUN, [FLAKE], failures=[FLAKE]) for i in range(attempts)
    ]
    trigger = rows[-1]["id"]
    for row in rows:
        row.update(
            cwd=str(tmp_path),
            tested_workspace=snapshot,
            verified_workspace=snapshot,
            finished_at=now,
            log_path=str(tmp_path / "log"),
            notified=row["id"] != trigger,
        )
        row.setdefault("submitted_at", now - 3)
    rows[-1].update(state="running", finished_at=None, failures_complete=False)
    rows.append(
        _queued(
            "h2",
            submitted_at=now,
            submitted_workspace={
                "head": "h2",
                "repository": REPO,
                "branch": "topic" if replacement else "sibling",
            },
        )
    )
    _write_jobs(tmp_path, [_row(**row) for row in rows])
    queue = _queue(tmp_path)
    if stage == "interrupt":
        queue.load()  # crash immediately after the boot interruption was saved
    else:
        queue._jobs = {row["id"]: jobs.Job.from_dict(_row(**row)) for row in rows}
        monkeypatch.setattr(jobs, "_read_failures", lambda *a, **kw: ((FLAKE,), True))
        assert queue._finish(trigger, state="failed", exit_code=1, note="")
    assert queue.get(trigger).planning_pending
    if not replacement:
        with monkeypatch.context() as patch:

            def unavailable(*args, **kwargs):
                raise OSError("queue directory unavailable")

            patch.setattr(type(tmp_path), "mkdir", unavailable)
            await queue._follow_up(trigger)
            assert queue.get(trigger).planning_pending
            assert len(queue.list()) == len(rows)
            assert not queue.get(trigger).note.startswith("The queue is running")
    for _ in range(2):
        queue = _queue(tmp_path)
        await queue.start()
        await queue.stop()
        assert not queue.get(trigger).planning_pending
        children = [job for job in queue.list() if job.follows == "v" and job.state == "queued"]
        if replacement:
            assert not children
        else:
            [child] = children
            assert child.id in queue.get(trigger).note
            assert child.follow_kind == {"base": flaky.BASE, "interrupt": flaky.RESUBMIT}.get(
                stage, flaky.RERUN
            )


def test_a_poller_runs_verification_is_followed_up_whatever_its_work_queues_next():
    """Its card waits on every follow-up's message (#5187 review)."""
    verification = _verif(work_id=REPO_WORK, run_id="gen-1", submitted_at=1.0)

    assert flaky.superseded_by(verification, [verification, _later()]) is None
    assert flaky.follow_up(verification, [verification, _later()]) is not None


def test_a_cut_verification_of_an_old_head_is_not_resubmitted_once_the_work_moved_on():
    cut = {
        "id": "v",
        "purpose": VERIFICATION,
        "failures_complete": False,
        "state": "failed",
        "exit_code": 143,
        "work_id": REPO_WORK,
        "submitted_at": 1.0,
        "submitted_workspace": {"head": "h", "repository": REPO, "branch": "topic"},
    }

    assert flaky.follow_up(cut, [cut, _queued("h2")]) is None
    assert flaky.follow_up(cut, [cut]) == flaky.FollowUp(flaky.RESUBMIT, "v")


def test_one_follow_up_at_a_time():
    running = _follow("r1", flaky.RERUN, [FLAKE], state="running")

    assert flaky.follow_up(_verif(), [_verif(), running]) is None


@pytest.mark.parametrize(
    "ended",
    [
        {"state": "failed", "exit_code": 143},
        {"state": "failed", "exit_code": 75},
        # The connection to the pod dropped before pytest started (#2475).
        {"state": "failed", "exit_code": 69},
        # The pod's temp space filled up under the suite (#5676).
        {"state": "failed", "exit_code": flaky.TMP_FULL_EXIT, "result_class": "infrastructure"},
        {"state": "interrupted", "exit_code": None},
    ],
)
def test_a_verification_with_no_test_result_is_resubmitted_exactly_once(ended):
    cut = {"id": "v", "purpose": VERIFICATION, "failures_complete": False, **ended}

    assert flaky.follow_up(cut, [cut]) == flaky.FollowUp(flaky.RESUBMIT, "v")
    again = {**cut, "id": "v2", "follows": "v", "follow_kind": flaky.RESUBMIT}
    assert flaky.follow_up(cut, [cut, again]) is None
    assert flaky.follow_up(again, [cut, again]) is None


def test_an_ordinary_failure_or_a_crash_on_start_is_not_resubmitted():
    assert flaky.follow_up(
        {"id": "v", "purpose": VERIFICATION, "state": "failed", "exit_code": 1}, []
    ) is None
    assert flaky.follow_up(
        {"id": "v", "purpose": VERIFICATION, "state": "failed", "exit_code": None}, []
    ) is None
    # Exit 74 that the queue did not trace to the pod runner is the command's own (#5676).
    own = {"state": "failed", "exit_code": flaky.TMP_FULL_EXIT, "result_class": "failure"}
    assert flaky.follow_up({"id": "v", "purpose": VERIFICATION, **own}, []) is None


def _once_flaky_pytest(tmp_path: Path) -> Path:
    """A `pytest` that fails one test the first time it runs, and passes after that, noting
    the directory and commit each later run had."""
    ran = tmp_path / "ran-once"
    script = tmp_path / "bin" / "pytest"
    script.parent.mkdir(exist_ok=True)
    # A shell script, not Python: a fresh interpreter per run is most of its cost.
    script.write_text(
        "#!/bin/sh\n"
        f"if [ ! -e '{ran}' ]; then\n"
        f"    : >'{ran}'\n"
        "    echo '=== short test summary info ==='\n"
        f"    echo 'FAILED {FLAKE} - AssertionError'\n"
        "    exit 1\n"
        "fi\n"
        f"echo \"$(pwd -P) $(git rev-parse HEAD)\" >>'{tmp_path / 'reran-at'}'\n"
        "echo \"ran with $* ${AGENTDECK_QUARANTINED_TESTS-None}\"\n"
        "echo '=== short test summary info ==='\n"
        f"echo 'PASSED {FLAKE}'\n"
        "echo '1 passed'\n"
    )
    script.chmod(0o755)
    return script


async def _until(queue, predicate, what):
    from test_jobs import _wait_for

    return await _wait_for(predicate, timeout=120.0, what=what)


def _rerun_with(monkeypatch, pytest_bin: Path) -> None:
    """A pinned checkout runs `uv run pytest`; these fakes stand in for it."""
    from agentdeck import jobs

    monkeypatch.setattr(jobs, "_checkout_pytest", lambda: [str(pytest_bin)])


async def test_the_queue_reruns_a_failed_verification_by_itself_and_forgives_it(
    tmp_path, monkeypatch
):
    """...and quarantines the flaky test, so the next verification leaves it out (#3055)."""
    from test_jobs import _queue

    from agentdeck.flaky_quarantine import Quarantine

    repo = _git_repo(tmp_path / "repo")
    pytest_bin = _once_flaky_pytest(tmp_path)
    _rerun_with(monkeypatch, pytest_bin)
    queue = _queue(tmp_path)
    quarantine = Quarantine(
        tmp_path / "quarantine.json",
        labels=lambda repository: "agent" if repository == "eerovil/agentdeck" else "",
    )
    queue._quarantine = quarantine
    await queue.start()
    try:
        failed = queue.submit(
            command=["env", SLOW, str(pytest_bin), "--gate-skipped", "-q"],
            cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
            lane_defaulted=True,
        )
        def rows():
            return [job.to_dict() for job in queue.list()]

        await _until(
            queue, lambda: forgiven_tests(queue.get(failed.id).to_dict(), rows()),
            "the verification to be forgiven",
        )
        forgiven = queue.get(failed.id)
        [rerun] = [job for job in queue.list() if job.follows == failed.id]
        rerun = await _until(queue, lambda: queue.get(rerun.id).is_final and queue.get(rerun.id),
                             "the rerun to finish")
        later = queue.submit(
            command=[str(pytest_bin), "-q"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-2", work_id="github_issue:org/store#6",
        )
        later = await _until(queue, lambda: queue.get(later.id).is_final and queue.get(later.id),
                             "the next verification to finish")
    finally:
        await queue.stop()

    # Quarantined on its first forgiveness: the next verification leaves it out and says so,
    # and the fix issue waits for the runtime's sweep to file it.
    assert quarantine.tests("EeroVil/AgentDeck") == (FLAKE,)
    assert "Quarantined until a fix issue for each closes" in rerun.note
    assert later.quarantined == (FLAKE,)
    ran = Path(later.log_path).read_text()
    assert f'ran with -q -p agentdeck_quarantine ["{FLAKE}"]' in ran
    assert "Left out 1 quarantined test" in later.note
    [record] = quarantine.records()
    assert (record["label"], record["verification"], record["issue"]) == ("agent", failed.id, None)
    assert rerun.follow_kind == flaky.RERUN
    # #6360: the setting and the option that turns skipped tests on go along, or the rerun
    # skips the very test it is for.
    assert rerun.command == [
        "env", SLOW, str(pytest_bin), "--gate-skipped", "-rA", "-q", FLAKE,
    ]
    # #6835: pinned where the verification ran, as a pass anywhere else proves nothing.
    assert (rerun.lane, rerun.lane_defaulted) == (failed.lane, False)
    assert f"as job {rerun.id}" in queue.get(failed.id).note
    head = forgiven.tested_workspace["head"]
    assert credited_head(queue.get(failed.id).to_dict(), run_id="gen-1", jobs=rows()) == head
    assert f"Verification job {failed.id} on {head[:12]} now counts as green" in rerun.note
    # Kept beside the verification in the Work's evidence, with what it was for.
    evidence = RunEvidenceLedger(tmp_path / "jobs" / "run_evidence").rows(work_id=WORK)
    [kept] = [row for row in evidence if row["id"] == rerun.id]
    assert (kept["follows"], kept["follow_tests"]) == (failed.id, [FLAKE])
    assert len([job for job in queue.list() if job.follows]) == 1, "nothing more was needed"
    assert rerun.cwd == str(repo / ".worktrees" / f"verify-rerun-{head[:12]}")


async def test_a_rerun_of_a_verification_that_tested_another_checkout_stays_here(
    tmp_path, monkeypatch
):
    """#3040 review: such a verification runs here only because a pod receives just its own
    checkout, and its rerun does not carry the other one, so the rerun must not spill."""
    from test_jobs import _queue

    repo = _git_repo(tmp_path / "repo")
    other = tmp_path / "other"
    other.mkdir()
    pytest_bin = _once_flaky_pytest(tmp_path)
    _rerun_with(monkeypatch, pytest_bin)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[str(pytest_bin), "-q"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
            lane_defaulted=True, workspaces=[str(other)],
        )
        rerun = await _until(
            queue,
            lambda: next((job for job in queue.list() if job.follows == failed.id), None),
            "the rerun to be submitted",
        )
        await _until(queue, lambda: queue.get(rerun.id).is_final, "the rerun to finish")
    finally:
        await queue.stop()

    assert queue.get(failed.id).lane_defaulted
    assert (rerun.follow_kind, rerun.lane_defaulted) == (flaky.RERUN, False)


async def test_a_rerun_tests_the_verified_commit_after_the_worktree_moves_on(
    tmp_path, monkeypatch
):
    """#2625: the worker's next commit and edits land in its worktree before the rerun
    starts; the rerun still runs the verified commit, and its checkout goes once it is done."""
    from test_jobs import _queue

    from agentdeck import jobs

    repo = _git_repo(tmp_path / "repo")
    pytest_bin = _once_flaky_pytest(tmp_path)
    _rerun_with(monkeypatch, pytest_bin)
    planned = flaky.follow_up

    def worker_moves_on(finished, rows):
        plan = planned(finished, rows)
        if plan is not None and plan.kind == flaky.RERUN:
            (repo / "a.txt").write_text("next commit\n")
            subprocess.run(["git", "-C", str(repo), "commit", "-qam", "next"], check=True)
            (repo / "a.txt").write_text("still editing\n")
        return plan

    monkeypatch.setattr(jobs.flaky, "follow_up", worker_moves_on)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[str(pytest_bin), "-q"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
        )
        rows = lambda: [job.to_dict() for job in queue.list()]  # noqa: E731
        await _until(
            queue, lambda: forgiven_tests(queue.get(failed.id).to_dict(), rows()),
            "the verification to be forgiven",
        )
        [rerun] = [job for job in queue.list() if job.follows == failed.id]
        checkout = Path(rerun.cwd)
        await _until(queue, lambda: not checkout.exists(), "the rerun's checkout to go")
    finally:
        await queue.stop()

    head = queue.get(failed.id).tested_workspace["head"]
    assert (tmp_path / "reran-at").read_text().split() == [str(checkout), head]
    assert queue.get(rerun.id).tested_workspace["head"] == head
    assert f"the same commit {head[:12]}" in queue.get(failed.id).note
    assert (repo / "a.txt").read_text() == "still editing\n", "the worktree is left alone"


async def test_the_deck_runs_a_works_last_verification_again_at_a_new_head(
    tmp_path, monkeypatch
):
    """#4253: after the deck merged the base in, or a review passed a head nothing tests, it
    runs the Work's last verification again in a clean checkout of the new head, for the same
    chat, instead of waking that chat to do it; not while one still runs."""

    from test_jobs import _queue

    from agentdeck import jobs

    repo = _git_repo(tmp_path / "repo")
    real_git = jobs._git
    monkeypatch.setattr(
        jobs, "_git", lambda *args, cwd: "" if args[0] == "fetch" else real_git(*args, cwd=cwd)
    )
    queue = _queue(tmp_path)  # never started: what is queued is what is checked
    first = queue.submit(
        command=["uv", "run", "pytest", "-q"], cwd=str(repo), purpose=VERIFICATION,
        run_id="gen-1", work_id=REPO_WORK, session_key="claude_code:chat", max_minutes=30,
        lock=str(tmp_path / "db.lock"),
    )
    (repo / "a.txt").write_text("base merged in\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "merge"], check=True)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    (repo / "a.txt").write_text("the chat's own edit\n")

    assert await queue.rerun_verification(REPO_WORK, REPO, head) is None, "its result is to come"
    queue._jobs[first.id] = replace(
        first, state=jobs.DONE, tested_workspace=dict(_tested("0" * 40), root=str(repo))
    )
    assert await queue.rerun_verification(REPO_WORK, "eerovil/other", head) is None
    assert await queue.rerun_verification("github_issue:org/store#9", REPO, head) is None
    again = await queue.rerun_verification(REPO_WORK.upper(), REPO, head.upper(), branch="topic")
    assert again.submitted_workspace["branch"] == "topic"

    checkout = Path(again.cwd)
    assert checkout.parent == repo / ".worktrees"
    assert checkout.name.startswith(f"verify-head-{head[:12]}-")
    assert real_git("rev-parse", "HEAD", cwd=str(checkout)) == head
    assert again.command == ["uv", "run", "pytest", "-q"]
    assert (again.purpose, again.session_key, again.work_id, again.run_id) == (
        VERIFICATION, "claude_code:chat", REPO_WORK, "gen-1",
    )
    assert again.max_minutes == 30
    assert again.lock == str(tmp_path / "db.lock")
    assert (repo / "a.txt").read_text() == "the chat's own edit\n", "its worktree is left alone"
    assert await queue.rerun_verification(REPO_WORK, REPO, head) is None, "one at a time"

    # That run ends and its checkout is removed; the next head is made from the repository.
    queue._jobs[again.id] = replace(
        again, state=jobs.DONE, tested_workspace=dict(_tested(head), root=again.cwd)
    )
    jobs._remove_pinned_checkout(str(checkout))
    assert not checkout.exists()
    (repo / "a.txt").write_text("base merged in again\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "merge 2"], check=True)
    second = real_git("rev-parse", "HEAD", cwd=str(repo))
    third = await queue.rerun_verification(REPO_WORK, REPO, second)
    assert third is not None
    assert third.cwd.startswith(str(repo / ".worktrees" / f"verify-head-{second[:12]}-"))
    assert real_git("rev-parse", "HEAD", cwd=third.cwd) == second

    # #4399: a light pull request's head runs ``bin/test.sh`` in place of the last command;
    # no other command is taken.
    queue._jobs[third.id] = replace(third, state=jobs.DONE, tested_workspace=_tested(second))
    with pytest.raises(jobs.JobError, match="only bin/test.sh"):
        await queue.rerun_verification(REPO_WORK, REPO, second, command=["rm", "-rf", "/"])
    jobs._remove_pinned_checkout(third.cwd)
    script = await queue.rerun_verification(REPO_WORK, REPO, second, command=["bin/test.sh"])
    assert script is not None and script.command == ["bin/test.sh"]

    # #5068: the repository's own test_command runs as named, only when the caller allows it.
    queue._jobs[script.id] = replace(script, state=jobs.DONE, tested_workspace=_tested(second))
    jobs._remove_pinned_checkout(script.cwd)
    fast = ["bin/test.sh", "--fast"]
    with pytest.raises(jobs.JobError, match="test_command"):
        await queue.rerun_verification(REPO_WORK, REPO, second, command=fast)
    named = await queue.rerun_verification(
        REPO_WORK, REPO, second, command=fast, allowed=[["bin/test.sh"], fast]
    )
    assert named is not None and named.command == fast and named.purpose == VERIFICATION
    # Not the last command's limit or lane (#5068 helpers), and a bare pytest still goes
    # through uv run in a fresh checkout.
    assert named.max_minutes is None and named.lane_defaulted
    queue._jobs[named.id] = replace(named, state=jobs.DONE, tested_workspace=_tested(second))
    jobs._remove_pinned_checkout(named.cwd)
    bare = await queue.rerun_verification(
        REPO_WORK, REPO, second, command=["pytest", "-q"], allowed=[["pytest", "-q"]]
    )
    assert bare is not None and bare.command == [*jobs._checkout_pytest(), "-q"]


def test_only_what_a_fresh_checkout_can_run_is_run_again_there():
    from agentdeck import jobs

    assert jobs._fresh_checkout_command(["uv", "run", "pytest", "-q"]) == [
        "uv", "run", "pytest", "-q",
    ]
    assert jobs._fresh_checkout_command(["pytest", "-q"]) == [*jobs._checkout_pytest(), "-q"]
    for command in (["make", "test"], ["scripts/kube_pytest.sh"], [".venv/bin/pytest"], []):
        assert jobs._fresh_checkout_command(command) is None


# How mac-runner's pyproject.toml lists its test packages (#5312).
_EXTRA = """
[project]
name = "mac-runner"
dependencies = ["fastapi>=0.110", "uvicorn>=0.52.4"]
[project.optional-dependencies]
dev = ["pytest>=8", "pytest-asyncio>=0.23", "httpx>=0.27"]
"""


def test_the_decks_own_checkout_installs_the_extra_that_holds_pytest(tmp_path):
    """#5312: ``uv run`` installs no extra, so another pytest ran and could not import the
    project. A command an agent submits in its own checkout stays as written."""
    from agentdeck import jobs

    command = [*jobs._checkout_pytest(), "-rA", "-q", FLAKE]

    def argv(folder: str, pyproject: str | None, command=command) -> list[str]:
        cwd = tmp_path / folder
        cwd.mkdir(exist_ok=True)
        (cwd / "pyproject.toml").unlink(missing_ok=True)
        if pyproject is not None:
            (cwd / "pyproject.toml").write_text(pyproject)
        return jobs._local_argv(str(cwd), command)

    with_extra = ["uv", "run", "--extra", "dev", "pytest", "-rA", "-q", FLAKE]
    for folder in ("verify-rerun-abc", "verify-base-abc", "verify-head-abc"):
        assert argv(folder, _EXTRA) == with_extra, folder
    setting = ["env", SLOW]
    assert argv("verify-rerun-abc", _EXTRA, [*setting, *command]) == [*setting, *with_extra]
    assert argv("issue-5312", _EXTRA) == command
    named = ["uv", "run", "--frozen", "--extra", "dev", "pytest"]
    assert argv("verify-head-abc", _EXTRA, named) == named

    two = _EXTRA + 'test = ["PyTest[x] ; python_version > \'3\'"]\ndocs = ["sphinx"]\n'
    assert argv("verify-rerun-abc", two)[2:6] == ["--extra", "dev", "--extra", "test"]
    for pyproject in (
        None,
        "not toml [",
        "project = 3",
        _EXTRA.replace('"pytest>=8", ', ""),  # only pytest-asyncio
        _EXTRA.replace('"fastapi>=0.110"', '"pytest"'),
        _EXTRA + '[dependency-groups]\ndev = [{include-group = "x"}, "pytest"]\n',
    ):
        assert argv("verify-rerun-abc", pyproject) == command, pyproject


async def test_a_rerun_whose_pytest_cannot_start_is_the_last_one(tmp_path, monkeypatch):
    """#5312: the same commit stops the same way, so two more runs only woke the chat."""
    from test_jobs import _queue

    stopped = dict(
        state="failed", result_class="failure", passed=[], failures_complete=False, exit_code=4
    )
    rerun = _follow("r", flaky.RERUN, [FLAKE], **stopped)
    assert flaky.follow_up(rerun, [_verif(), rerun]) is None
    ran = _follow("r", flaky.RERUN, [FLAKE], failures=[FLAKE], exit_code=1)
    assert flaky.follow_up(ran, [_verif(), ran]) == flaky.FollowUp(flaky.RERUN, "v", (FLAKE,))
    assert not flaky.could_not_start(_verif(**stopped))

    repo = _git_repo(tmp_path / "repo")
    pytest_bin = _once_flaky_pytest(tmp_path)
    broken = tmp_path / "broken" / "pytest"
    broken.parent.mkdir()
    broken.write_text("#!/bin/sh\necho 'ImportError while loading conftest'\nexit 4\n")
    broken.chmod(0o755)
    _rerun_with(monkeypatch, broken)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[str(pytest_bin), "-q"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
            lock=str(tmp_path / "db.lock"),
        )
        follow = await _until(
            queue,
            lambda: next((job for job in queue.list() if job.follows and job.note), None),
            "the rerun to say it could not start",
        )
        await _until(queue, lambda: not Path(follow.cwd).exists(), "the rerun's checkout to go")
    finally:
        await queue.stop()

    assert [job.id for job in queue.list() if job.follows == failed.id] == [follow.id]
    assert "pytest stopped before it ran any test (exit code 4)" in follow.note
    assert "does not try again" in follow.note
    assert follow.lock == str(tmp_path / "db.lock")
    # A merge-base run that stops the same way says so, without naming a retry.
    base = replace(queue.get(follow.id), id="base", follow_kind=flaky.BASE, note="")
    queue._jobs["base"] = base
    queue._say_not_followed(base)
    said = queue.get("base").note
    assert said.endswith("counts neither way. The verification stays red.")


def test_a_red_pytest_run_that_gets_no_rerun_has_a_reason():
    """#6360: seven of seven failed browser runs got no rerun, and the chat was not told why."""
    many = [f"tests/test_a.py::test_{n}" for n in range(flaky.MAX_FOLLOWED_FAILURES + 1)]
    for row, words in (
        # `-rs` hides the names, as six of the seven did.
        ({"failures_complete": False, "exit_code": 1}, "`-rfE`"),
        ({"failures": many, "base_present": many}, "11 failed"),
        ({"command": ["pytest", "-x"]}, "stops at a failure"),
        ({"base_present": None}, "could not read"),
        ({"base_present": []}, "merge base does not have them all"),
    ):
        red = _verif(**row)
        assert flaky.follow_up(red, [red]) is None, words
        assert words in flaky.unfollowable_result(red)
        assert "\n" not in flaky.unfollowable_result(red)
    dirty = _tested("h", clean=False)
    unnamed = {"failures": (), "failures_complete": False, "state": "failed",
               "result_class": "failure"}
    assert "`-rfE`" in flaky.unfollowable_result(_verif(**unnamed, exit_code=1))
    for quiet in (
        _verif(), _verif(failures=()), _verif(command=["bin/test.sh"]),
        _verif(tested_workspace=dirty, verified_workspace=dirty),
        _verif(purpose="", failures_complete=False),
        # No test result to rerun: nothing selected, and a resubmitted run that lost its pod.
        _verif(**unnamed, exit_code=5),
        _verif(**unnamed, exit_code=69, follow_kind=flaky.RESUBMIT),
        _verif(follow_kind=flaky.RERUN, base_present=None),
    ):
        assert flaky.unfollowable_result(quiet) is None, quiet


@pytest.mark.parametrize(
    ("name", "prefix", "count", "said"),
    [
        ("pytest", ["env", SLOW], "1 failed, 1 skipped in 1.0s",
         "The queue did not rerun its failing tests: its output does not name"),
        ("script.sh", ["env", "FOO=1", "sh"], "1 failed in 1.0s", "not a plain pytest call"),
        ("build.sh", ["sh"], "no space left", ""),
    ],
)
async def test_a_verification_that_hides_its_failures_says_why_it_gets_no_rerun(
    tmp_path, name, prefix, count, said
):
    """#6360: `-rs` prints only the skips, so the failed test has no name to rerun. A script
    says so too when its log counts failed tests; a failed build stays quiet."""
    from test_jobs import _queue

    script = tmp_path / "bin" / name
    script.parent.mkdir()
    script.write_text(
        "#!/bin/sh\necho '=== short test summary info ==='\n"
        "echo 'SKIPPED [1] tests/test_a.py:3: no browser'\n"
        f"echo '=== {count} ==='\nexit 1\n"
    )
    script.chmod(0o755)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[*prefix, str(script), "-rs"], cwd=str(_git_repo(tmp_path / "repo")),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
        )
        await _until(queue, lambda: queue.get(failed.id).is_final, "the verification")
    finally:
        await queue.stop()

    assert [job for job in queue.list() if job.follows] == []
    note = queue.get(failed.id).note or ""
    assert said in note
    assert said or "rerun" not in note, note


async def test_a_verification_of_an_uncommitted_tree_says_why_it_gets_no_rerun(tmp_path):
    from test_jobs import _queue

    repo = _git_repo(tmp_path / "repo")
    (repo / "a.txt").write_text("uncommitted\n")
    pytest_bin = _once_flaky_pytest(tmp_path)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[str(pytest_bin), "-q"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
        )
        await _until(queue, lambda: queue.get(failed.id).is_final, "the verification")
    finally:
        await queue.stop()

    assert [job for job in queue.list() if job.follows] == []
    assert (
        "The verified tree had uncommitted changes, so its failures cannot be rerun on the "
        "same commit." in queue.get(failed.id).note
    )


def test_a_cut_log_of_a_wrapper_script_is_never_a_complete_failure_list(tmp_path):
    """#4197 review: when only a script's last summary is left in the tail read, an earlier
    container's failures may lie before the cut, so the list cannot be called complete. One
    pytest run prints one summary, so for it the header in the tail still proves the list."""
    from types import SimpleNamespace

    from agentdeck.jobs import FAILURE_SUMMARY_CHARS, _read_failures

    log = tmp_path / "log"
    log.write_text(
        "=== short test summary info ===\nFAILED tests/one.py::test_a - NameError\n"
        + "." * (FAILURE_SUMMARY_CHARS + 10) + "\n"
        + f"=== short test summary info ===\nFAILED {REAL} - NameError\n1 failed\n"
    )

    def read(command):
        return _read_failures(SimpleNamespace(log_path=str(log), command=command))

    assert read(["bin/test.sh"]) == ((REAL,), False)
    assert read(["uv", "run", "pytest", "-q"]) == ((REAL,), True)


async def test_a_wrapper_script_verification_is_read_whole_and_never_rerun_alone(tmp_path):
    """#4197: `bin/test.sh` built an image and ran three containers; the queue read only the
    last container's summary, reran one test bare on the host where it was skipped, and
    forgave a broken commit. Every summary is read now, and nothing is rerun outside it."""
    from test_jobs import _queue

    repo = _git_repo(tmp_path / "repo")
    script = tmp_path / "bin" / "test.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        "#!/bin/sh\n"
        "echo '=== short test summary info ==='\n"
        f"echo 'FAILED {FLAKE} - NameError'\n"
        "echo '1 failed in 1.0s'\n"
        "echo 'container 2 starting'\n"
        "echo '=== short test summary info ==='\n"
        f"echo 'FAILED {REAL} - NameError'\n"
        "echo '1 failed in 1.0s'\n"
        "exit 1\n"
    )
    script.chmod(0o755)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[str(script)], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
        )
        await _until(queue, lambda: queue.get(failed.id).is_final, "the verification")
    finally:
        await queue.stop()

    done = queue.get(failed.id)
    assert (done.failures, done.failures_complete) == (tuple(sorted((FLAKE, REAL))), True)
    assert [job for job in queue.list() if job.follows] == []
    assert "Its command is not a plain pytest call" in done.note
    assert "Keep that setup for rechecks and final verification" in done.note
    assert "rerun the whole command" not in done.note

    nested = replace(done, command=["pytest"], cwd=str(repo / "backend"), note="")
    queue._jobs[nested.id] = nested
    queue._say_not_followed(nested)
    note = queue.get(nested.id).note
    assert "Use the original directory for rechecks and final verification" in note
    assert "rerun the selected suite" not in note


def _fixing_pytest(tmp_path: Path) -> Path:
    """A `pytest` that fails one test, then on the rerun edits the checkout it runs in and
    passes, as #2493's worker did by fixing the test while the rerun's pod was copying it."""
    ran = tmp_path / "ran-once"
    script = tmp_path / "bin" / "pytest"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"ran = pathlib.Path({str(ran)!r})\n"
        "if not ran.exists():\n"
        "    ran.touch()\n"
        "    print('=== short test summary info ===')\n"
        f"    print('FAILED {FLAKE} - AssertionError')\n"
        "    sys.exit(1)\n"
        "pathlib.Path('a.txt').write_text('fixed\\n')\n"
        "print('1 passed')\n"
    )
    script.chmod(0o755)
    return script


async def test_the_queue_does_not_forgive_a_failure_its_rerun_passed_on_an_edited_tree(
    tmp_path, monkeypatch
):
    """#2495: the queue reads a follow-up's tree again after it ran, so a rerun that passed
    because the checkout changed underneath it forgives nothing."""
    from test_jobs import _queue

    repo = _git_repo(tmp_path / "repo")
    pytest_bin = _fixing_pytest(tmp_path)
    _rerun_with(monkeypatch, pytest_bin)
    queue = _queue(tmp_path)
    await queue.start()
    try:
        failed = queue.submit(
            command=[str(pytest_bin), "-q"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
        )

        def first_rerun():
            reruns = [job for job in queue.list() if job.follows == failed.id]
            return reruns and reruns[0].is_final and reruns[0]

        rerun = await _until(queue, first_rerun, "the first rerun to finish")
        rows = [job.to_dict() for job in queue.list()]
    finally:
        await queue.stop()

    assert rerun.state == "done", "the rerun itself passed"
    assert rerun.tested_workspace["tracked_diff_sha256"] == _EMPTY
    assert rerun.verified_workspace["tracked_diff_sha256"] != _EMPTY
    assert forgiven_tests(queue.get(failed.id).to_dict(), rows) == ()
    assert credited_head(queue.get(failed.id).to_dict(), run_id="gen-1", jobs=rows) == ""


async def test_a_killed_verification_is_resubmitted_once_by_the_queue(tmp_path):
    from test_jobs import _queue

    repo = _git_repo(tmp_path / "repo")
    queue = _queue(tmp_path)
    await queue.start()
    try:
        killed = queue.submit(
            command=[sys.executable, "-c", "import sys; sys.exit(143)"], cwd=str(repo),
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:org/store#5",
            max_minutes=0,
            progress=True,
            lock=str(tmp_path / "db.lock"),
        )
        resubmitted = await _until(
            queue,
            lambda: [job for job in queue.list() if job.follows == killed.id and job.is_final],
            "the resubmission to finish",
        )
        await _until(queue, lambda: queue.get(killed.id).is_final, "the first run")
    finally:
        await queue.stop()

    [again] = resubmitted
    assert (again.follow_kind, again.purpose, again.run_id) == (
        flaky.RESUBMIT, VERIFICATION, "gen-1"
    )
    assert again.exit_code == 143
    # The retry keeps the submitter's time limit (#3038): here, none at all.
    assert (again.max_minutes, again.time_limit_s) == (0, None)
    assert again.progress is True
    assert again.lock == str(tmp_path / "db.lock")
    assert [job.id for job in queue.list()] == [killed.id, again.id], "resubmitted once only"


@pytest.mark.parametrize("prefix", ["verify-base-", "verify-rerun-", "verify-head-"])
def test_a_pinned_checkout_is_made_detached_and_removed_again(tmp_path, prefix):
    from agentdeck.jobs import JobError, _pinned_checkout, _remove_pinned_checkout

    repo = _git_repo(tmp_path / "repo")
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    path = _pinned_checkout(str(repo), sha, prefix)

    assert Path(path) == repo / ".worktrees" / f"{prefix}{sha[:12]}"
    assert _pinned_checkout(str(repo), sha, prefix) == path, "reused while it is still clean"
    (Path(path) / "a.txt").write_text("changed\n")
    assert _pinned_checkout(str(repo), sha, prefix) == path
    assert (Path(path) / "a.txt").read_text() != "changed\n", "a dirty one is made again"
    _remove_pinned_checkout(path)
    assert not Path(path).exists()
    _remove_pinned_checkout(str(repo))  # anything it did not make is left alone
    assert repo.exists()
    with pytest.raises(JobError):
        _pinned_checkout(str(repo), sha, "issue-")
