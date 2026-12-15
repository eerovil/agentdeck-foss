"""Bring an open pull request back from a Work's earlier rounds (#5300).

A new round files the pull requests that are done under ``work_rounds.earlier``. One that was
only closed can be opened again, and the release would then never merge it.

**No event and no saved copy decides.** They only record a check, one ``reopened-pull:<pull>``
entry in the router's pending-actions file (``work_router.PendingActions``), and GitHub's live
answer decides. Two record one: the router, before it acts on a batch, for a delivery that
says the pull request is open (``RoundChecks.note``), and whoever starts a round, before it
files a closed pull request (``work_rounds.start``). So a round started from an old card can
file an open pull request, but never without the check that takes it out again.

**The check** (``RoundChecks.run``) takes the pull request out of every Work's earlier set,
only where the round is still the one it looked at, then has the label synced and the release
look at each of those Works. The Works are kept in the entry first, so a check cut off half
way still does the rest. An entry ends only when all of it was done, and a failure is tried
again on the pending file's growing back-off, however long that takes.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from . import work_published

log = logging.getLogger(__name__)

#: The pending-actions kind this module owns.
KIND = "reopened-pull"
#: How long after it was recorded the check of a pull request being filed runs, so the round
#: is written by then, and GitHub's read has caught up with a reopen just before it.
FILED_DELAY_S = 10.0
#: How long after an event said "open" a live "closed" is asked once more, because GitHub's
#: read can run behind its own event.
REREAD_S = 30.0


def key_of(pull: str) -> str:
    return f"{KIND}:{pull.lower()}"


def _fields(pull: str) -> dict:
    """A new ``requested`` token, so a check already running does not end this request."""
    return {"kind": KIND, "pull": pull.lower(), "requested": uuid.uuid4().hex}


def request_filed(pull: str) -> bool:
    """Record a check of a closed pull request a new round files; whether it was written."""
    return work_published.put(key_of(pull), _fields(pull), FILED_DELAY_S)


class RoundChecks:
    """The router's checks (see the module docstring)."""

    def __init__(
        self,
        db: Any,
        pull_state: Callable[[str], Awaitable[str]],
        evaluate: Callable[[str], Awaitable[object]],
        clock: Callable[[], float],
    ) -> None:
        self.db = db
        #: ``MERGED``, ``OPEN`` or ``CLOSED`` for ``owner/repo#n``; "" when unreadable.
        self._pull_state = pull_state
        #: The release's look at one Work.
        self._evaluate = evaluate
        self._clock = clock

    def _holding(self, pull: str) -> dict[str, Any]:
        """Each Work with ``pull`` in an earlier round, and when its round started. Raises
        when unread."""
        return {
            work_id: round_.started_at
            for work_id, round_ in self.db.load_work_rounds().items()
            if pull in round_.earlier
        }

    def note(self, pending: Any, pull: str, action: str, state: str) -> None:
        """Record a check for a delivery that says ``pull`` is open. Any event but the reopen
        itself asks only for one now in an earlier round. An unread table or a failed write
        raises, for the router to read the batch again."""
        if action != "reopened" and (state != "open" or not self._holding(pull.lower())):
            return
        now = self._clock()
        pending.put(key_of(pull), {**_fields(pull), "opened": True}, now, at=now)

    async def run(self, pending: Any, key: str, entry: dict) -> None:
        """Run one entry, then end or re-arm it. Raises on a failure: the router backs off."""
        pull, token = str(entry.get("pull") or ""), entry.get("requested")
        works = {str(work_id) for work_id in entry.get("works") or ()}
        holding = await asyncio.to_thread(self._holding, pull)
        if holding:
            state = (await self._pull_state(pull)).upper()
            if state == "CLOSED" and entry.get("opened"):
                self._again(pending, key, token, {"opened": False}, REREAD_S)
                return
            if state not in {"OPEN", "CLOSED", "MERGED"}:
                raise RuntimeError(f"{pull} unreadable")
            if state == "OPEN":
                works |= set(holding)
                # Kept before the rows change: a crash after that still does the rest.
                with pending._file.locked():  # noqa: SLF001 - one read-modify-write
                    kept = pending.entries.get(key, {}).get("works") or ()
                    now = self._clock()
                    pending.put(
                        key,
                        {"works": sorted(works | set(kept))},
                        now,
                        at=now + work_published.LOCK_WAIT_S,
                    )
                moved = await asyncio.to_thread(self.db.drop_from_work_rounds, pull, holding)
                if moved:  # a newer round started since: look at it afresh
                    self._again(pending, key, token, {}, 0.0)
                    return
                log.info("round checks: %s is open again in %s", pull, ", ".join(sorted(holding)))
        work_published.request_into(pending, works, self._clock(), strict=True)
        for work_id in sorted(works):
            await self._evaluate(work_id)
        with pending._file.locked():  # noqa: SLF001 - one read-modify-write of the file
            if pending.entries.get(key, {}).get("requested") == token:
                pending.discard(key)

    def _again(self, pending: Any, key: str, token: object, fields: dict, delay: float) -> None:
        """Look again in ``delay`` seconds, unless a newer request already set its own time."""
        with pending._file.locked():  # noqa: SLF001 - one read-modify-write of the file
            if pending.entries.get(key, {}).get("requested") == token:
                now = self._clock()
                pending.put(key, fields, now, at=now + delay)
