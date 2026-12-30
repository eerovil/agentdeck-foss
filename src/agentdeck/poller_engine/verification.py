"""Which finished jobs are verification evidence for one Run (#2154).

A Run proves its work by submitting an explicit verification job — ``agentdeck job submit
--verification`` — and the queue records what that job actually tested. There is no verify
phase, no checkpoint and nothing to wait on: the result is evidence attached to the Run, read
whenever the engine looks.

A job credits the release tests bit only when every one of these is authoritative:

* it was submitted *as verification*, not merely something that looks like a suite;
* it names this exact Run (``run_id`` is the poller generation, #2142), and the same Work
  when both sides know one;
* it finished successfully -- or it failed only on tests its own follow-ups showed were not
  the commit's doing, as ``flaky.forgiveness`` works out from it and them (#2382);
* the workspace it tested is provable and clean, so its commit describes the tree that ran;
* the same workspace, read again after the command exited, is identical — so nothing edited,
  committed or checked out underneath the suite while it ran;
* the commit credited is the tested head itself.

Anything unproved credits nothing, which only ever leaves the bit red.

A job can test more than one repository (#2148). It then records one snapshot per
repository, keyed by the repository and not by a path, and every one of them is held to the
same rules: resolved to a named repository, clean, and unchanged across the run. The head it
credits is still the one in the directory the job ran in, because the release bit is kept per
commit of the pull request being merged; the other repositories make the evidence stricter,
never looser.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from . import flaky
from .workspace import UNRESOLVED_REPOSITORY, WorkspaceSnapshot, repository_snapshots

__all__ = [
    "PURPOSE",
    "credited_head",
    "describe",
    "forgiven_tests",
    "snapshots_after",
    "snapshots_tested",
    "uncredited_pass_reason",
    "verification_at",
]

# The one purpose a job may carry that makes it release evidence.
PURPOSE = "verification"

# The queue's own words for a finished, successful run (``agentdeck.jobs``).
_DONE = "done"
_SUCCESS = "success"
# And for a run that has not finished yet.
_UNFINISHED = frozenset({"queued", "running"})


def credited_head(
    job: object, *, run_id: str, work_id: str = "", jobs: Iterable[object] = ()
) -> str:
    """The commit this job proves green for the Run, or ``""`` when it proves nothing.

    ``jobs`` are the rows around it; a failed verification's follow-ups among them can make
    it count (#2382).
    """
    if not isinstance(job, dict) or not run_id:
        return ""
    if not _belongs_to_run(job, run_id=run_id, work_id=work_id):
        return ""
    return _proven_head(job, jobs)


def _proven_head(job: dict, jobs: Iterable[object]) -> str:
    """The clean, held commit a verification job that belongs proves green, or ""."""
    if not _passed(job) and not forgiven_tests(job, jobs):
        return ""
    return _held_head(job)


def _held_head(job: dict) -> str:
    """The clean commit held across a run, irrespective of its result."""
    tested = WorkspaceSnapshot.from_record(job.get("tested_workspace"))
    if not tested.clean:
        return ""
    # The first reading is taken before the command starts. Without a matching second one
    # after it exits, a tree that moved mid-run would still credit the clean commit it started
    # from; a job with no second reading (an older runtime) proves nothing either.
    after = WorkspaceSnapshot.from_record(job.get("verified_workspace"))
    if not after.clean or after.snapshot_id != tested.snapshot_id:
        return ""
    if not _every_repository_held(job, tested):
        return ""
    return tested.head


def proves_commit(job: dict) -> bool:
    """Whether this job passed on its own, on a clean tree that held still (#4080)."""
    return bool(proven_commit(job))


def proven_commit(job: dict) -> str:
    """The commit this job proves by passing on its own on a clean, held tree, or ""."""
    return _proven_head(job, ()) if _passed(job) else ""


def _passed(job: dict) -> bool:
    return str(job.get("state") or "") == _DONE and str(job.get("result_class") or "") == _SUCCESS


def uncredited_pass_reason(job: dict) -> str:
    """Explain a rejected pass to the worker without making another credit decision."""
    if not _passed(job):
        return ""
    before = WorkspaceSnapshot.from_record(job.get("tested_workspace"))
    after = WorkspaceSnapshot.from_record(job.get("verified_workspace"))
    if before.head and after.head and before.head != after.head:
        return f"the checkout changed from {before.head[:12]} to {after.head[:12]} during the run"
    return "the deck could not verify clean, unchanged checkouts for this Work"


def forgiven_tests(job: object, jobs: Iterable[object] = ()) -> tuple[dict, ...]:
    """Each failure of a failed verification with the follow-up that forgives it (#2382).

    Empty for a green run, and for a failed one not forgiven for every failure.
    """
    if not isinstance(job, dict):
        return ()
    return flaky.forgiveness(job, [row for row in jobs if isinstance(row, dict)]) or ()


def credited_head_for_work_alone(job: object, *, work_id: str, jobs: Iterable[object] = ()) -> str:
    """The commit a verification job of this Work proves green, with or without a Run (#2895).

    A Work's chat is bound to the Work alone, so its jobs name no Run. Held to the same rules
    about what a job proves as ``credited_head``.
    """
    if not isinstance(job, dict):
        return ""
    wanted = str(work_id or "").strip().lower()
    named = str(job.get("work_id") or "").strip().lower()
    if not wanted or named != wanted or str(job.get("purpose") or "") != PURPOSE:
        return ""
    return _proven_head(job, jobs)


@dataclass(frozen=True)
class Verification:
    row: dict
    status: str

    @property
    def gap(self) -> str:
        if self.status == "unresolved":
            return (
                f"job {self.row['id']} could not save its result. "
                "Check storage and retry explicitly without --if-needed"
            )
        return ""


def verification_at(
    rows: list[object], work: str, head: str, repository: str = "", *, script: bool = False
) -> Verification | None:
    """Newest relevant Work verification. Readiness can accept pending work, release needs proof."""
    wanted = (work or "").strip().lower()
    head = (head or "").strip().lower()
    # Every job of the Work, follow-ups included: a rerun or a merge-base run carries no
    # verification purpose, yet it is what forgives a failure the release credits (#4327).
    work_rows = [
        row
        for row in rows
        if isinstance(row, dict) and str(row.get("work_id") or "").strip().lower() == wanted
    ]
    mine = [row for row in work_rows if row.get("purpose") == PURPOSE]
    for row in sorted(mine, key=lambda row: float(row.get("submitted_at") or 0), reverse=True):
        tested = WorkspaceSnapshot.from_record(row.get("tested_workspace"))
        active = row.get("state") in _UNFINISHED or row.get("state") == "unresolved"
        awaiting_snapshot = active and row.get("tested_workspace") is None
        claim = (
            WorkspaceSnapshot.from_record(row.get("submitted_workspace"))
            if awaiting_snapshot
            else tested
        )
        if repository and claim.repository.lower() != repository.lower():
            continue
        if claim.head.lower() != head and not (
            awaiting_snapshot and not repository and not claim.head
        ):
            continue
        if active:
            if row["state"] != "unresolved" and not awaiting_snapshot and not tested.clean:
                continue
            return Verification(row, row["state"])
        if (
            credited_head_for_work_alone(
                row, work_id=work, jobs=() if script else work_rows
            ).lower()
            == head
        ):
            return Verification(row, "green")
        if row.get("state") != "failed" or not _held_head(row):
            continue
        children = [
            other for other in work_rows if other.get("follows") == row.get("id") and row.get("id")
        ]
        if row.get("preparing") or any(other.get("state") in _UNFINISHED for other in children):
            return Verification(row, "pending follow-up")
        if any(other.get("state") == "unresolved" for other in children):
            return Verification(row, "unresolved")
        if row.get("result_class") == "failure":
            return Verification(row, "failed")
    return None


def _every_repository_held(job: dict, primary: WorkspaceSnapshot) -> bool:
    """Whether every repository the job tested was as provable as the one it credits (#2148).

    A row with no repository-keyed record proves nothing: every row since #2148 has one, so a
    row without it is malformed (#2214). The record must list the credited checkout itself,
    and every entry must be clean and read the same after the command as before it; with more
    than one repository, each must also name its repository, because a path is nothing
    another host can compare.
    """
    if not isinstance(job.get("tested_workspaces"), dict) or not job["tested_workspaces"]:
        return False
    tested, after = snapshots_tested(job), snapshots_after(job)
    held = tested.get(primary.repository_key)
    if held is None or held.snapshot_id != primary.snapshot_id or set(after) != set(tested):
        return False
    return all(
        (len(tested) == 1 or not key.startswith(UNRESOLVED_REPOSITORY))
        and snapshot.clean
        and after[key].snapshot_id == snapshot.snapshot_id
        for key, snapshot in tested.items()
    )


def snapshots_tested(job: object) -> dict[str, WorkspaceSnapshot]:
    """What the job tested, one snapshot per repository, read before the command started."""
    return _workspaces(job, "tested_workspaces")


def snapshots_after(job: object) -> dict[str, WorkspaceSnapshot]:
    """The same repositories read again after a successful verification command exited."""
    return _workspaces(job, "verified_workspaces")


def _workspaces(job: object, field: str) -> dict[str, WorkspaceSnapshot]:
    keyed = job.get(field) if isinstance(job, dict) else None
    if not isinstance(keyed, dict) or not keyed:
        return {}
    return repository_snapshots(WorkspaceSnapshot.from_record(item) for item in keyed.values())


def describe(snapshots: Mapping[str, WorkspaceSnapshot]) -> str:
    """``owner/repo@1a2b3c4`` per repository, compact enough for a log line or a CLI row."""
    parts = []
    for key in sorted(snapshots):
        snapshot = snapshots[key]
        state = "" if snapshot.clean else (" dirty" if snapshot.provable else " unprovable")
        parts.append(f"{key}@{snapshot.head[:7] or '?'}{state}")
    return ", ".join(parts)


def _belongs_to_run(job: dict, *, run_id: str, work_id: str) -> bool:
    if str(job.get("purpose") or "") != PURPOSE:
        return False
    if str(job.get("run_id") or "") != run_id:
        return False
    job_work = str(job.get("work_id") or "")
    return not (work_id and job_work and job_work != work_id)
