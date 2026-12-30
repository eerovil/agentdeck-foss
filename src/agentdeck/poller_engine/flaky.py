"""Whether a failed verification failed only on tests its commit did not break (#2382).

On 2026-09-28 a flaky browser test and a test already broken on ``master`` failed most
full-suite runs whatever the branch, and parked cards for about twenty card-hours.

When a verification fails on a few tests, the job queue runs follow-ups by itself and records
on each one exactly what it is: which verification it follows (``follows``), what for
(``follow_kind``) and which tests it ran (``follow_tests``). Nothing here parses a command or
reads another card's runs; the evidence is the verification and its own follow-ups.

``rerun``
    The failing tests again, on the same commit, at most ``MAX_RERUNS`` times. A test a rerun
    passes is ``flaky``: nothing about the tree changed, so the failure was not the commit's.
    Every run here, the verification included, counts only if its tree held still while it ran.
``base``
    What still fails, once, on the verification's own merge base. A test that fails there
    too is ``base_broken``: the branch did not introduce it.
``resubmit``
    A verification that ended with no test result at all (no room on the cluster, killed,
    cut off by a restart), submitted again once.

A rerun or base check runs on the verification's own lane, and counts only from there (#6835):
a test can fail in every pod and pass on this host, which is no flake.

A rerun runs ``pytest`` on the failing ids, so only a verification that was itself a plain
``pytest`` call is followed (#4197): a wrapper script builds its own environment (an image,
containers, a flag that turns tests on), and the same ids run bare on the host are skipped,
or fail for reasons the commit did not cause. And a rerun forgives a test only when its
summary lists it as ``PASSED`` (the queue runs it with ``-rA``): exit 0 also covers a test
that was skipped, deselected or never collected.

A failure on a test the merge base does not have is the branch's own and is never forgiven,
not even when a rerun passes it (#2552): a racy test a branch adds is that branch's bug. The
queue records which failures exist on the merge base as ``base_present``; a row without that
record, or with ``None`` because the queue could not tell, proves nothing and forgives nothing.

A verification the Work has moved past gets no more follow-ups (#5186): once the queue holds a
later verification of the same Work and repository at another head (a queued one by the head
it was submitted at), rerunning the old head's failures cannot help the pull request, and each
finished follow-up would wake its chat for nothing. Evidence already gathered still counts;
only new runs stop (``superseded_by``). A poller Run's verifications are left alone.

A verification is forgiven only when every one of its failures is; anything else is the
branch's regression and stays red. ``forgiveness`` is the one place that says so, worked out
each time from the verification and its follow-ups -- nothing writes a verdict back onto the
failed row. Pure: the queue carries the plan out and records results.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .workspace import WorkspaceSnapshot

__all__ = [
    "BASE",
    "BASE_BROKEN",
    "DIRTY",
    "FLAKY",
    "MOVED",
    "TMP_FULL_EXIT",
    "UNKNOWN_SCOPE",
    "MAX_RERUNS",
    "RERUN",
    "RESUBMIT",
    "FollowUp",
    "could_not_start",
    "describe",
    "environment",
    "follow_up",
    "forgiveness",
    "not_pytest",
    "not_run",
    "runs_pytest",
    "selection_options",
    "superseded_by",
    "tmp_filled",
    "unfollowable_result",
    "unfollowable_tree",
]

RERUN = "rerun"
BASE = "base"
RESUBMIT = "resubmit"
FLAKY = "flaky"
BASE_BROKEN = "base_broken"
# Why a failed verification's tree rules out a same-commit rerun (#2625).
DIRTY = "dirty"
MOVED = "moved"
UNKNOWN_SCOPE = "unknown_scope"

MAX_RERUNS = 2
# Past this many failures the branch most likely broke something; rerunning them would only
# spend a lane to learn it.
MAX_FOLLOWED_FAILURES = 10
# Exit code of a pytest that stopped before any test: a conftest that does not import, or a
# test id it cannot find.
_PYTEST_COULD_NOT_START = 4
# What ``scripts/kube_pytest.sh`` exits with when the pod's temp space filled up under the
# suite (#5676). Tests ran, but which of them failed says nothing about the commit.
TMP_FULL_EXIT = 74
# Exit codes of a run that ended without a test result: no room on the cluster (75), the
# connection to the pod dropped before pytest started (69, #2475), or killed (143 SIGTERM,
# 137 SIGKILL, as a shell or as a signal). A full temp space is ``tmp_filled``.
_INCOMPLETE_EXITS = frozenset({69, 75, 137, 143, -9, -15})
# Options that let pytest stop before it reached every test, so its failure list does not
# say the rest passed.
_STOPS_EARLY = frozenset({"-x", "--exitfirst", "--maxfail", "--sw", "--stepwise"})
# The deck's own options that turn on tests an ordinary run skips (``tests/conftest.py``). A
# rerun without them skips the very test it should check (#6360).
_SELECTS_SKIPPED = frozenset({"--gate-skipped", "--whole-suite"})
# The one setting a rerun may repeat: another (``PYTHONPATH``, ``PYTEST_ADDOPTS``) can point
# the rerun at other code or hide tests that did not run.
_REPEATABLE_SETTING = "AGENTDECK_RUN_TOO_SLOW="


@dataclass(frozen=True)
class FollowUp:
    """One job the queue should submit for a verification."""

    kind: str  # RERUN | BASE | RESUBMIT
    verification_id: str
    tests: tuple[str, ...] = ()


def _tested(job: dict) -> WorkspaceSnapshot:
    return WorkspaceSnapshot.from_record(job.get("tested_workspace"))


def _result(job: dict) -> bool:
    """The job finished with a complete test result over a clean tree that held still.

    The tree is read once before the command starts and again after it exits. A rerun of
    #2493's verification read a clean commit, then its worker fixed the failing test while the
    pod was still copying the checkout, so the rerun passed the fix and forgave the commit
    (#2495). Only a matching second reading says the command saw the tree the first one names;
    a row with none (an older runtime) proves nothing.
    """
    tested = _tested(job)
    after = WorkspaceSnapshot.from_record(job.get("verified_workspace"))
    return (
        str(job.get("result_class") or "") in {"success", "failure"}
        and bool(job.get("failures_complete"))
        # Pinned follow-ups run at the Git root. The same pytest node id in
        # a subdirectory may name another test. Never infer old paths from disk.
        and job.get("cwd") == tested.root == after.root
        and tested.clean
        and after.clean
        and after.snapshot_id == tested.snapshot_id
    )


def _followable(verification: dict) -> bool:
    """A failed verification whose failures can be attributed at all."""
    return _result(verification) and _followable_but_for_tree(verification)


def environment(command: Sequence[object]) -> list[str]:
    """The ``env AGENTDECK_RUN_TOO_SLOW=value`` in front of ``command``, which a rerun keeps
    (#6360). Empty for any other use of ``env``: it can change what the tests run on."""
    parts = [str(part) for part in command]
    end = 1
    while end < len(parts) and parts[end].startswith(_REPEATABLE_SETTING):
        end += 1
    return parts[:end] if parts[:1] == ["env"] and 1 < end < len(parts) else []


def selection_options(command: Sequence[object]) -> list[str]:
    """The options of ``command`` without which its failing tests would be skipped (#6360)."""
    return [str(part) for part in command if str(part) in _SELECTS_SKIPPED]


def runs_pytest(command: object) -> bool:
    """Whether ``command`` is a plain ``pytest`` call: ``pytest``, ``uv run pytest``, a path
    ending in ``/pytest``, or ``<python> -m pytest``, with or without that ``environment`` in
    front. A script that runs pytest is not."""
    parts = [str(part) for part in command] if isinstance(command, (list, tuple)) else []
    parts = parts[len(environment(parts)) :]
    if parts[:2] == ["uv", "run"]:
        parts = parts[2:]
    head = parts[0] if parts else ""
    if head == "pytest" or head.endswith("/pytest"):
        return True
    return len(parts) >= 3 and parts[1:3] == ["-m", "pytest"]


def _failed_on_tests(verification: dict) -> bool:
    failures = verification.get("failures") or ()
    return (
        verification.get("purpose") == "verification"
        and str(verification.get("state") or "") == "failed"
        and str(verification.get("result_class") or "") == "failure"
        and bool(verification.get("failures_complete"))
        and 0 < len(failures) <= MAX_FOLLOWED_FAILURES
    )


def _followable_but_for_tree(verification: dict) -> bool:
    return (
        _failed_on_tests(verification)
        and runs_pytest(verification.get("command"))
        and not any(
            str(word).split("=", 1)[0] in _STOPS_EARLY for word in verification.get("command") or ()
        )
    )


def _red(verification: object) -> bool:
    return (
        isinstance(verification, dict)
        and verification.get("follow_kind") not in {RERUN, BASE}
        and verification.get("purpose") == "verification"
        and verification.get("state") == "failed"
        and verification.get("result_class") == "failure"
    )


def not_pytest(verification: object, *, log_reports_failures: bool = False) -> bool:
    """Whether this failed verification's failures go without a rerun because its command is
    not a plain ``pytest`` call that a rerun could repeat (#4197). ``log_reports_failures``
    tells of failed tests its output does not name (#6360)."""
    if not _red(verification) or runs_pytest(verification.get("command")):
        return False
    return bool(verification.get("failures")) or log_reports_failures


def unfollowable_result(verification: object) -> str | None:
    """Why the failures of a red ``pytest`` verification cannot be rerun, in one line (#6360).

    ``None`` when they can be, or when ``not_pytest`` or ``unfollowable_tree`` says why.
    """
    if not _red(verification) or not runs_pytest(verification.get("command")):
        return None
    failures = verification.get("failures") or ()
    if not verification.get("failures_complete"):
        if verification.get("exit_code") not in {0, 1}:
            return None  # no test result: the message says so already
        return (
            "its output does not name them all. If `-rs` hid them, run pytest with `-rfE` "
            "(`-rfEs` to list skips too)."
        )
    if not failures:
        return None  # nothing failed that a rerun could name: a crash or a usage error
    if len(failures) > MAX_FOLLOWED_FAILURES:
        return f"{len(failures)} failed, and it reruns at most {MAX_FOLLOWED_FAILURES}."
    if not _followable_but_for_tree(verification):
        return "the command stops at a failure, so tests after it may not have run."
    if unfollowable_tree(verification) or not _result(verification):
        return None
    if verification.get("base_present") is None:
        return "it could not read which of them the merge base has."
    if not _all_on_base(verification):
        return "the merge base does not have them all, so a rerun could not clear this branch."
    return None


def unfollowable_tree(verification: object) -> str | None:
    """Why the tree or execution directory rules out a pinned rerun (#2625, #5451).

    A rerun runs in a checkout of the verified head, which is only the tree that failed when
    that tree was clean and held still while the verification ran. Each reason is named only
    when a snapshot that was actually taken shows it: a missing or partial one proves nothing
    either way, so it gets no reason rather than a wrong one.
    """
    if not isinstance(verification, dict) or not _followable_but_for_tree(verification):
        return None
    if _result(verification):
        return None
    tested = _tested(verification)
    if not tested.provable:
        return None
    if not tested.clean:
        return DIRTY
    after = WorkspaceSnapshot.from_record(verification.get("verified_workspace"))
    if after.provable and after.snapshot_id != tested.snapshot_id:
        return MOVED
    if after.clean and verification.get("cwd") != tested.root:
        return UNKNOWN_SCOPE
    return None


def _follow_ups(verification: dict, jobs: Iterable[dict], kind: str) -> list[dict]:
    wanted = str(verification.get("id") or "")
    return [
        job
        for job in jobs
        if wanted and str(job.get("follows") or "") == wanted and job.get("follow_kind") == kind
    ]


def not_run(job: object) -> tuple[str, ...]:
    """The tests a finished rerun or base check was asked to run and never ran (#4864).

    Such a test is neither listed as passed nor as failed: it was skipped (a pod has no git
    checkout, for one) or not collected. A run like that checked nothing about it, though it
    exits 0. Empty when the run reported a failure outside the tests it was given, as then
    none of them may have run and the run says so itself.
    """
    if not isinstance(job, dict) or job.get("follow_kind") not in {RERUN, BASE}:
        return ()
    # Whether the tree held still does not matter here: a skipped test ran on no tree at all.
    if str(job.get("state") or "") not in {"done", "failed"} or not job.get("failures_complete"):
        return ()
    requested = [str(test) for test in job.get("follow_tests") or ()]
    failures = {str(test) for test in job.get("failures") or ()}
    if not failures <= set(requested):
        return ()
    ran = failures | {str(test) for test in job.get("passed") or ()}
    return tuple(test for test in requested if test not in ran)


def could_not_start(job: object) -> bool:
    """Whether this finished rerun or base check ended before pytest ran any test (#5312).

    The same commit stops the same way again, so nothing more is run after one.
    """
    return (
        isinstance(job, dict)
        and job.get("follow_kind") in {RERUN, BASE}
        and str(job.get("state") or "") == "failed"
        and job.get("exit_code") == _PYTEST_COULD_NOT_START
        and not job.get("failures")
        and not job.get("passed")
    )


def _same_lane(verification: dict, follow: dict) -> bool:
    """Whether both ran on the same kind of machine (#6835). A test can fail in every pod, which
    runs as root, and pass on this host, so a result from another lane proves nothing."""
    return (verification.get("lane") or "local") == (follow.get("lane") or "local")


def _passed_on_rerun(verification: dict, reruns: Iterable[dict]) -> dict[str, str]:
    """Each failure a same-commit rerun passed, with that rerun's id."""
    head = _tested(verification).head
    passed: dict[str, str] = {}
    for rerun in reruns:
        if not _result(rerun) or _tested(rerun).head != head:
            continue
        if not _same_lane(verification, rerun):
            continue
        requested = {str(test) for test in rerun.get("follow_tests") or ()}
        failures = {str(test) for test in rerun.get("failures") or ()}
        # Only a test the rerun's summary lists as passed passed (#4197): exit 0 also covers
        # one that was skipped or not collected, and a row from before the record has none.
        ran = {str(test) for test in rerun.get("passed") or ()}
        # A failed rerun proves the others passed only when every failure it reported is one
        # of the tests it was asked to run. A collection or setup error names a file or module
        # instead, and then none of the requested tests may have run at all.
        if not failures <= requested:
            continue
        for test in sorted((requested - failures) & ran):
            passed.setdefault(test, str(rerun.get("id") or ""))
    return passed


def _failed_on_base(verification: dict, bases: Iterable[dict]) -> dict[str, str]:
    """Each failure the merge-base run failed too, with that run's id."""
    base = _tested(verification).base_head
    failed: dict[str, str] = {}
    for run in bases:
        if not base or not _result(run) or _tested(run).head != base:
            continue
        if not _same_lane(verification, run):
            continue
        ran = {str(test) for test in run.get("follow_tests") or ()}
        for test in run.get("failures") or ():
            if str(test) in ran:
                failed.setdefault(str(test), str(run.get("id") or ""))
    return failed


def _all_on_base(verification: dict) -> bool:
    """Whether the queue recorded every failure as a test the merge base already has."""
    present = verification.get("base_present")
    if not isinstance(present, (list, tuple)):
        return False
    have = {str(test) for test in present}
    return all(str(test) in have for test in verification.get("failures") or ())


def forgiveness(verification: dict, jobs: Iterable[dict]) -> tuple[dict, ...] | None:
    """Every failure of this verification with the follow-up that forgives it -- or None."""
    if not isinstance(verification, dict) or not _followable(verification):
        return None
    if not _all_on_base(verification):
        return None
    jobs = [job for job in jobs if isinstance(job, dict)]
    tested = _tested(verification)
    passed = _passed_on_rerun(verification, _follow_ups(verification, jobs, RERUN))
    broken = _failed_on_base(verification, _follow_ups(verification, jobs, BASE))
    forgiven: list[dict] = []
    for test in verification.get("failures") or ():
        if test in passed:
            forgiven.append(_forgiven(test, FLAKY, tested.head, passed[test]))
        elif test in broken:
            forgiven.append(_forgiven(test, BASE_BROKEN, tested.base_head, broken[test]))
        else:
            return None
    return tuple(forgiven)


def _forgiven(test: str, kind: str, commit: str, job_id: str) -> dict:
    return {"test": str(test), "kind": kind, "commit": commit, "job_id": job_id}


def _submitted(job: dict) -> float | None:
    try:
        value = float(job.get("submitted_at"))
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _work(job: dict) -> str:
    """One spelling of a job's Work, as every other Work match reads it."""
    return str(job.get("work_id") or "").strip().casefold()


def _claims(job: dict) -> tuple[str, str, str]:
    """Never borrow a submitted branch after a failed or inconsistent execution read."""
    tested = job.get("tested_workspace")
    row = tested if tested is not None else job.get("submitted_workspace")
    if not isinstance(row, dict):
        return "", "", ""
    branch = job.get("tested_branch") if tested is not None else row.get("branch")
    head, repository = row.get("head"), row.get("repository")
    if not all(
        isinstance(v, str) and v and not any(c.isspace() for c in v)
        for v in (head, repository, branch)
    ):
        return "", "", ""
    return head, repository.lower(), branch


def superseded_by(verification: object, jobs: Iterable[dict]) -> dict | None:
    """Newest later verification of another commit on this Work's same known branch.

    Poller Run cards still wait for every follow-up message (#5186).
    """
    if not isinstance(verification, dict) or verification.get("run_id"):
        return None
    work = _work(verification)
    head, repository, branch = _claims(verification)
    if not work or not head or not repository:
        return None
    since = _submitted(verification)
    if since is None:
        return None
    newest: dict | None = None
    for job in jobs:
        if not isinstance(job, dict) or job.get("purpose") != "verification":
            continue
        other_head, other_repository, other_branch = _claims(job)
        submitted = _submitted(job)
        if (
            job.get("id") == verification.get("id")
            or _work(job) != work
            or other_repository != repository
            or not other_head
            or other_head == head
            or branch != other_branch
            or submitted is None
            or submitted <= since
        ):
            continue
        newest, since = job, submitted
    return newest


def follow_up(finished: dict, jobs: Sequence[dict]) -> FollowUp | None:
    """What the queue should run next because ``finished`` just finished, if anything.

    One follow-up at a time, bounded per verification: ``MAX_RERUNS`` reruns of the failures
    no rerun has passed yet, then one run of those on the merge base; and a verification that
    ended with no test result is resubmitted once, never a resubmission again. A follow-up
    whose pytest could not start is the last one (``could_not_start``).
    """
    if not isinstance(finished, dict) or could_not_start(finished):
        return None
    jobs = [job for job in jobs if isinstance(job, dict)]
    if finished.get("purpose") == "verification" and _incomplete(finished):
        if superseded_by(finished, jobs) is not None:
            return None
        if finished.get("follow_kind") == RESUBMIT or _follow_ups(finished, jobs, RESUBMIT):
            return None
        return FollowUp(RESUBMIT, str(finished.get("id") or ""))
    if finished.get("follow_kind") in {RERUN, BASE}:
        wanted = str(finished.get("follows") or "")
        verification = next((job for job in jobs if job.get("id") == wanted), None)
    else:
        verification = finished
    if verification is None or not _followable(verification):
        return None
    if superseded_by(verification, jobs) is not None:
        return None  # the Work moved past this head; its evidence cannot help it now
    if not _all_on_base(verification):
        return None  # nothing a follow-up finds could forgive it, so spend no lane on it
    if forgiveness(verification, jobs):
        return None
    mine = [job for job in jobs if str(job.get("follows") or "") == verification.get("id")]
    if any(str(job.get("state") or "") in {"queued", "running"} for job in mine):
        return None
    reruns = _follow_ups(verification, mine, RERUN)
    passed = _passed_on_rerun(verification, reruns)
    remaining = tuple(test for test in verification["failures"] if test not in passed)
    if not remaining:
        return None
    if len(reruns) < MAX_RERUNS:
        return FollowUp(RERUN, str(verification["id"]), remaining)
    if _tested(verification).base_head and not _follow_ups(verification, mine, BASE):
        return FollowUp(BASE, str(verification["id"]), remaining)
    return None


def tmp_filled(job: dict) -> bool:
    """Whether the queue recorded that a pod's temp space filled up under this run (#5676).

    The exit code alone is not enough: another command may exit 74 for its own failure. The
    queue checks who said it once, when the job ends, and keeps the answer as the class.
    """
    return (
        str(job.get("state") or "") == "failed"
        and job.get("exit_code") == TMP_FULL_EXIT
        and job.get("result_class") == "infrastructure"
    )


def _incomplete(job: dict) -> bool:
    if bool(job.get("failures_complete")):
        return False
    if str(job.get("state") or "") == "interrupted":
        return True
    if tmp_filled(job):
        return True
    return str(job.get("state") or "") == "failed" and job.get("exit_code") in _INCOMPLETE_EXITS


_MAX_LISTED = 10


def describe(forgiven: Sequence[dict]) -> str:
    """One line per forgiven test, saying why."""
    lines = []
    for item in list(forgiven)[:_MAX_LISTED]:
        commit = str(item.get("commit") or "")[:12]
        job = str(item.get("job_id") or "")
        if item.get("kind") == BASE_BROKEN:
            why = f"also fails on the merge base {commit} (job {job})"
        else:
            why = f"flaky: a rerun on the same commit {commit} passed it (job {job})"
        lines.append(f"- `{item.get('test')}` — {why}")
    omitted = len(forgiven) - len(lines)
    if omitted > 0:
        lines.append(f"- … and {omitted} more")
    return "\n".join(lines)
