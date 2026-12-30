"""Which job (Work) an agent's report is for: the one rule, for every report (#6734).

A chat's jobs are the Works the deck started in it, the issues it registered, and the Work
whose page it was opened from, over all of its sessions. One is the answer; of several the
report must name one; a job that is not the chat's own is refused. Never a guess: a report
saved under the wrong Work is worse than one sent again.

The web asks for every report (``web.deps.report_job``). The Work Controller asks with only
the Works it started in the chat, since only those take a hand-over.
"""

from __future__ import annotations

from collections.abc import Iterable

from .models import IssueRef
from .work import WorkRef


class NoJob(ValueError):
    """The chat has no job at all."""


class NotCertain(ValueError):
    """The chat has several jobs and none was named, or the named one is not its own."""


def named_job(value: str) -> str:
    """A Work id or ``owner/repo#n`` as a Work id; "" when it is neither."""
    ref = WorkRef.from_work_id(value.strip())
    if ref is None and (issue := IssueRef.parse(value.strip())) is not None:
        ref = WorkRef.from_issue(issue)
    return ref.work_id if ref is not None else ""


def choose_job(jobs: Iterable[str], named: str = "") -> str:
    """The job of ``jobs`` a report is for, or ``NoJob``/``NotCertain`` saying what to do."""
    own = {job.lower(): job for job in jobs}
    if named.strip():
        wanted = named_job(named) or named.strip()
        if wanted.lower() in own:
            return own[wanted.lower()]
        has = f"; it has: {', '.join(sorted(own.values()))}" if own else ""
        raise NotCertain(f"this chat is not part of {wanted}{has}")
    if not own:
        raise NoJob(
            "this chat is not part of any Work; register the Work's issue with "
            "POST /api/sessions/<key>/issues first"
        )
    if len(own) > 1:
        raise NotCertain(
            "this chat is part of several Works; name one as work_id: "
            + ", ".join(sorted(own.values()))
        )
    return next(iter(own.values()))
