"""A part of an epic waits for its epic's release before its live check (#5269).

A part merges into ``epic/<n>``, which nothing deploys, so its change is live only once the
epic's release merged. Until then its Work waits: it is neither checked live nor offered for
Finish. The Work's row in the release store keeps that, outside what a new round clears:

* ``epic_wait``: ``{"at", "pulls": {pull: {"commit", "base", "branch"}}}``, the merges not yet
  seen in a merged release. ``branch`` is ``epic/<n>``; ``base`` is what the pull request
  merged into, another part's branch for a stacked one.
* ``check_open``: ``{"at", "pulls"}``, the live check asked and not finally answered, of a Work
  that has or had such a wait. While it has no answer at all no other live check
  is asked, so one answer never counts for two asks; after an answer that does not end it
  (``not_live``, ``needs_person``) the next check covers its pull requests too.
* ``live_deferred``: ``{"at", "pulls"}``, the merges whose ordinary live check is held back by
  that one, or by an unread epic. The issue may be reopened meanwhile, so it names them itself.
* ``epic_settled``: the pull requests whose wait is over, never asked about again.

``look`` takes one part at a time under its lock: the live check is asked once every release
the part waits for has merged with the part's merge in it. A merge that came after its
repository's release is told once to its agent, who brings it to the default branch. Looks come
from a release merging, from a recorded live check, and from a timer that also finds what a
restart or a late GitHub answer missed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from . import epic_branch
from .epic_release_press import SubIssue, lands
from .work_rounds import ENDING_RESULTS

if TYPE_CHECKING:
    from .work_release import Pull, WorkReleaseService

log = logging.getLogger(__name__)

WAIT = "epic_wait"
CHECK_OPEN = "check_open"
DEFERRED = "live_deferred"
SETTLED = "epic_settled"
SWEEP_S = 900.0

NO_MERGE = "has no merged pull request"


class StoredPart(NamedTuple):
    """What the database keeps of a part, whether or not its chat is still in view (#5304)."""

    pulls: frozenset[str]  # registered for this Work by name, lowercased owner/repo#n
    earlier: frozenset[str]  # those of an earlier round
    #: The latest time a round of it may have started that the deck knows of: its round's
    #: start, or a live check that ends a round, after which a follow-up starts one.
    since: float


class Parts(NamedTuple):
    """``EpicWaits.parts``' answer."""

    missing: list[str]  # each sub-issue whose code is not in, and why
    why: str = ""  # why that could not be read
    #: The parts in whose merges await the release with no wait kept.
    landed: dict[str, dict] = {}  # noqa: RUF012 - never written to
    idle: list[str] = []  # noqa: RUF012 - every missing one, when all have no merge and no chat
    #: Those labelled ``after-release`` with nothing merged, which the release leaves (#5305).
    after: list[str] = []  # noqa: RUF012


#: The live check of a part, once its epic's release merged; today's live-check message follows.
RELEASED_TEXT = (
    "AgentDeck: the epic's release merged, and it carries this Work's {parts}. Check this Work's"
    " own change live now, as the message below says; the release's other parts are checked by"
    " their own Works. "
)
LATE_PART_TEXT = (
    "AgentDeck: {ref} targets `{branch}`, but that epic's release has already merged in"
    " {repository}, so a merge there would never go live. The deck will not merge it. Run"
    " `gh pr edit {number} --repo {repository} --base {default}`, merge {default} in, and mark it"
    " ready again: it is an ordinary pull request from here."
)
LATE_MERGE_TEXT = (
    "AgentDeck: {ref} merged into `{branch}` after that epic's release had merged in"
    " {repository}, so it is not live and no later release carries it. Open a new pull request"
    " with those changes into {default}; its merge is checked live as usual."
)
#: Added to a live check asked while an earlier one has only a result that does not end it.
EARLIER_TEXT = (
    " This check also covers {refs}, asked about before with no final result: check those"
    " again too, and record one result for all of them."
)

#: ``(default branch, release pull request, its head, why unread)`` of one epic in one place.
Release = tuple[str, str, str, str]


class EpicWaits:
    """The release service's parts waiting on an epic's release; services-process owned."""

    def __init__(self, release: WorkReleaseService) -> None:
        self._release = release
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()

    # --- lifecycle ---

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="epic-waits")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def merged(self, work_id: str) -> None:
        """A pull request of ``work_id`` merged: look at every waiting part now when some wait
        for that epic's release."""
        branch = f"epic/{work_id.rpartition('#')[2]}"
        if any(
            row.get("branch") == branch
            for entry in self._release.store.works.values()
            for row in ((entry.get(WAIT) or {}).get("pulls") or {}).values()
        ):
            self._wake.set()

    async def _run(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), SWEEP_S)
            self._wake.clear()
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic waits: a sweep failed")

    async def sweep(self) -> None:
        """Look at every Work with a wait, an open check or a held-back one."""
        reads: dict[tuple[str, str], Release] = {}
        for work_id, entry in list(self._release.store.works.items()):
            if not any(key in entry for key in (WAIT, CHECK_OPEN, DEFERRED)):
                continue
            try:
                await self.look(work_id, reads)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one part's failure must not skip the next
                log.warning("epic waits: the look at %s failed", work_id, exc_info=True)

    # --- what the release asks ---

    def outstanding(self, work_id: str, entry: dict) -> bool:
        """Whether a live check this Work was asked has no answer yet; drops one that has its
        final answer. One answered ``not_live`` or ``needs_person`` holds no new check back, or
        its fix would never be asked about: the new check covers it too (``earlier``)."""
        check = entry.get(CHECK_OPEN)
        if not isinstance(check, dict):
            return False
        answer = self._answer(work_id, float(check.get("at") or 0.0))
        if answer in ENDING_RESULTS:
            entry.pop(CHECK_OPEN, None)
        return not answer

    @staticmethod
    def earlier(entry: dict, refs: Iterable[str]) -> list[str]:
        """What a new check of ``refs`` covers besides them: the check kept without its final
        answer, read once ``outstanding`` let the new one go."""
        return sorted(set((entry.get(CHECK_OPEN) or {}).get("pulls") or ()) - set(refs))

    def _answer(self, work_id: str, at: float) -> str:
        """The live check's result recorded since ``at``, or ""; unread is none."""
        try:
            answer = self._release.ports.live_answer(work_id)
        except Exception:  # noqa: BLE001 - unread is no answer
            log.warning("epic waits: the live check of %s is unread", work_id, exc_info=True)
            return ""
        return answer[0] if answer is not None and answer[1] >= at else ""

    def defer(self, entry: dict, refs: Iterable[str]) -> None:
        """Hold back the ordinary live check of these merges; a later look asks for it."""
        held = entry.setdefault(DEFERRED, {"at": self._release.ports.clock(), "pulls": []})
        held["pulls"] = sorted({*held["pulls"], *refs})

    def asked(self, entry: dict) -> None:
        """Keep the live check just asked until its final answer, where this Work has or had a
        wait: a new round clears ``live_check_asked``, and the answer is still owed."""
        if entry.get(WAIT) or entry.get(SETTLED):
            entry[CHECK_OPEN] = dict(entry["live_check_asked"])

    async def sort(
        self, work_id: str, refs: Iterable[str], facts: dict[str, Pull | None]
    ) -> tuple[dict[str, str], str]:
        """Which merged pull requests wait for a release, as ``pull -> epic/<n>``, and why one
        could not be told, or ""."""
        ports = self._release.ports
        found: dict[str, str] = {}
        for ref in refs:
            pull = facts.get(ref)
            base = (pull.base if pull is not None else "").strip()
            if epic_branch.epic_number(base) is not None:
                found[ref] = base
                continue
            if base in ("", "master", "main") or ports.release_github is None:
                continue
            default, why = await ports.release_github.default_branch(pull.repository)
            if why:
                return found, f"the default branch of {pull.repository} could not be read"
            if base == default or ports.epic_of is None:
                continue
            # Into another branch: a stacked part's goes live with its epic all the same.
            issue, _, number = work_id.partition(":")[2].rpartition("#")
            branch, why = await ports.epic_of(issue, int(number), pull.repository)
            if why:
                return found, f"the epic of {work_id.partition(':')[2]} could not be read ({why})"
            if branch:
                found[ref] = branch
        return found, ""

    def add(self, work_id: str, entry: dict, pulls: dict[str, dict]) -> None:
        """Wait for the release of these merges (``pull -> {"commit", "base", "branch"}``)."""
        settled = entry.get(SETTLED) or ()
        pulls = {ref: row for ref, row in pulls.items() if ref not in settled}
        if not pulls:
            return
        wait = entry.setdefault(WAIT, {"at": self._release.ports.clock(), "pulls": {}})
        for ref, row in pulls.items():
            wait["pulls"].setdefault(ref, row)
        asked = entry.get("live_check_asked")
        if (
            CHECK_OPEN not in entry
            and isinstance(asked, dict)
            and self._answer(work_id, float(asked.get("at") or 0.0)) not in ENDING_RESULTS
        ):
            entry[CHECK_OPEN] = dict(asked)

    async def late_part(self, work_id: str, entry: dict, pull: Pull) -> str:
        """Why a pull request into ``epic/<n>`` must not merge there any more, or "": its
        repository's release merged, and an epic has one release per repository."""
        branch = pull.base.strip()
        if self._release.ports.release_github is None or epic_branch.epic_number(branch) is None:
            return ""
        default, released, _head, why = await self._release_of(pull.repository, branch, {})
        if why:
            return f"whether {branch} was released could not be read ({why})"
        if not released:
            return ""
        self._release._tell(
            work_id,
            entry,
            f"late-part:{pull.ref}",
            LATE_PART_TEXT.format(
                ref=pull.ref,
                branch=branch,
                repository=pull.repository,
                number=pull.number,
                default=default,
            ),
        )
        return f"{pull.ref} is into {branch}, whose release has merged; it goes to {default}"

    # --- the look at one part ---

    async def look(self, work_id: str, reads: dict[tuple[str, str], Release] | None = None) -> None:
        release = self._release
        if not release.handles(work_id):
            return
        async with release._lock(work_id):
            entry = release._round_entry(work_id)
            before = json.dumps(entry, sort_keys=True)
            await self._look(work_id, entry, {} if reads is None else reads)
            if entry.get(DEFERRED) and not self.outstanding(work_id, entry):
                await release.ask_deferred(work_id, entry)
            if json.dumps(entry, sort_keys=True) != before:
                release.store.put(work_id, entry)

    async def _look(self, work_id: str, entry: dict, reads: dict[tuple[str, str], Release]) -> None:
        ports = self._release.ports
        wait = entry.get(WAIT)
        since = wait or entry.get(CHECK_OPEN) or entry.get(DEFERRED)
        finished = ports.finished_at(work_id)
        if since and finished is not None and finished >= float(since.get("at") or 0.0):
            # The owner finished it meanwhile: nothing more is asked.
            entry[SETTLED] = [*(entry.get(SETTLED) or ()), *(wait or {}).get("pulls", ())][-200:]
            for key in (WAIT, CHECK_OPEN, DEFERRED):
                entry.pop(key, None)
            return
        outstanding = self.outstanding(work_id, entry)
        if not wait or ports.release_github is None:
            return
        released: set[str] = set()
        for ref, row in list(wait["pulls"].items()):
            repository, branch = ref.partition("#")[0], row["branch"]
            default, merged, head, why = await self._release_of(repository, branch, reads)
            if why:
                log.info("epic waits: %s: the release of %s is unread (%s)", work_id, ref, why)
                return
            if not merged:
                return
            if not row["commit"]:
                # Kept from a read that did not show the merge yet, or of a draft left open.
                pull = await self._release._read(ref)
                if pull is not None and pull.state == "CLOSED":
                    self._settle(entry, [ref])
                    continue
                if pull is None or pull.state != "MERGED" or not pull.merge_commit:
                    return
                row["commit"] = pull.merge_commit
            carried, why = await lands(
                ports.release_github, repository, row["commit"], row["base"], head
            )
            if why:
                log.info("epic waits: %s: %s", work_id, why)
                return
            if carried:
                released.add(merged)
                continue
            key = f"late-merge:{ref}"
            text = LATE_MERGE_TEXT.format(
                ref=ref, branch=branch, repository=repository, default=default
            )
            if not self._release._tell(work_id, entry, key, text) and key not in entry["told"]:
                return  # no chat to tell yet
            self._settle(entry, [ref])
        if not released or outstanding:
            return
        self._ask(work_id, entry, sorted(released))

    def _ask(self, work_id: str, entry: dict, released: list[str]) -> None:
        """Ask for the part's live check. A plain message, never the deck's own deploy wait:
        several releases may have merged, and the message store absorbs a repeat of its id
        when the deck stopped before the row below was written."""
        parts = sorted(entry[WAIT]["pulls"])
        key = f"live-check:{','.join(released)}"
        earlier = self.earlier(entry, [*released, *parts])
        text = RELEASED_TEXT.format(parts=", ".join(parts))
        text += self._release.released_text(work_id, released) + earlier_text(earlier)
        sent = self._release._tell(work_id, entry, key, text)
        if not sent and key not in entry["told"]:
            return
        self._settle(entry, parts)
        if sent:
            pulls = [*released, *earlier]
            at = self._release.told_at(work_id, key)
            entry["live_check_asked"] = {"at": at, "pulls": pulls}
            self.asked(entry)
            log.info("epic waits: %s asked to check %s live", work_id, ", ".join(released))

    @staticmethod
    def _settle(entry: dict, refs: Iterable[str]) -> None:
        pulls = entry[WAIT]["pulls"]
        for ref in refs:
            pulls.pop(ref, None)
            entry[SETTLED] = [*(entry.get(SETTLED) or ()), ref][-200:]
        if not pulls:
            entry.pop(WAIT, None)

    async def _release_of(
        self, repository: str, branch: str, reads: dict[tuple[str, str], Release]
    ) -> Release:
        key = (repository, branch)
        if key not in reads:
            github = self._release.ports.release_github
            default, why = await github.default_branch(repository)
            ref = head = ""
            if not why:
                ref, head, why = await github.merged_release_pull(
                    repository, epic_branch.epic_number(branch), default
                )
            reads[key] = (default, ref, head, why)
        return reads[key]

    # --- are an epic's parts all in? ---

    async def parts(self, epic: str, number: int) -> Parts:
        """Which sub-issues' code is not in ``epic/<number>`` yet.

        A part is in by its pull requests, never by its issue being closed: the issue stays open
        until the live check, which waits for the release (#5269). A sub-issue closed with no
        wait is done, or was dropped, and holds nothing. One labelled ``after-release`` (#5304)
        needs no pull request, reopened or not, until the label comes off; but one it has counts
        like any other part's."""
        ports = self._release.ports
        issues, why = await ports.release_github.sub_issues(epic.partition("#")[0], number)
        if issues is None:
            return Parts([], f"the sub-issues of {epic} could not be read ({why})")
        missing: list[str] = []
        idle: list[str] = []
        after: list[str] = []
        landed: dict[str, dict] = {}
        branch = epic_branch.branch_name(number)
        for part in issues:
            issue, is_open = part.ref, part.is_open
            work_id = f"github_issue:{issue.lower()}"
            entry = self._release.store.works.get(work_id) or {}
            waiting = (entry.get(WAIT) or {}).get("pulls") or {}
            holds = is_open or bool(waiting)
            if not holds and (entry.get(SETTLED) or ports.finished_at(work_id) is not None):
                continue
            current = set(map(str.lower, ports.pulls(work_id)))
            if is_open:
                stored, why = await self._stored(part, work_id, entry, current)
                if why:
                    return Parts([], why)
                current |= stored
            problem, rows, why = await self._part(sorted({*current, *waiting}), branch)
            if why:
                return Parts([], why)
            # A reopened part starts a round with no pull request yet: more is to come.
            if is_open and not problem and (rows is None or not current):
                if part.after_release:
                    after.append(issue)
                else:
                    problem = NO_MERGE
            if problem:
                if holds:
                    missing.append(f"sub-issue {issue} {problem}")
                    if problem == NO_MERGE and not ports.chat(work_id):
                        idle.append(issue)
            elif rows and not waiting and self._release.handles(work_id):
                # Only a Work the deck releases is ever looked at again.
                landed[work_id] = rows
        return Parts(missing, "", landed, idle if len(idle) == len(missing) else [], after)

    async def _stored(
        self, part: SubIssue, work_id: str, entry: Mapping[str, Any], seen: set[str]
    ) -> tuple[set[str], str]:
        """The pull requests of an open part that its chat no longer shows, and why that could
        not be read (#5304). A chat leaves the deck's view after a week with its merges.

        An open one counts always. A merged one counts only when it merged after every time a
        round of the part may have started, by GitHub's last reopen and by what the deck keeps:
        an older merge may be an earlier round's, whose new work is still to come."""
        ports = self._release.ports
        if ports.stored_part is None:
            return set(), ""
        try:
            stored = ports.stored_part(work_id)
        except Exception as exc:  # noqa: BLE001 - unread is no answer
            log.warning("epic waits: what is stored of %s unread", work_id, exc_info=True)
            return set(), f"what the deck keeps of {part.ref} could not be read ({exc})"
        recorded = {str(ref).lower() for ref in entry.get("merged_pulls") or ()}
        found: set[str] = set()
        since: float | None = None
        for ref in sorted({*stored.pulls, *recorded} - stored.earlier - seen):
            pull = await ports.read_pull(ref)
            if pull is None:
                return set(), f"{ref} could not be read"
            if pull.state == "OPEN":
                found.add(ref)
            if pull.state != "MERGED":
                continue
            if pull.merged_at is None:
                return set(), f"when {ref} merged could not be read"
            if since is None:
                since = stored.since
                if part.reopened:
                    reopened, why = await ports.release_github.reopened_at(part.ref)
                    if reopened is None:
                        return set(), f"when {part.ref} was reopened could not be read ({why})"
                    since = max(since, reopened)
            if pull.merged_at > since:
                found.add(ref)
        return found, ""

    async def _part(self, refs: list[str], branch: str) -> tuple[str, dict[str, dict] | None, str]:
        """One part's ``(problem, rows, why)``: ``rows`` are its merges that went to the epic's
        branch, ``None`` when nothing of it merged."""
        ports = self._release.ports
        rows: dict[str, dict] | None = None
        for ref in refs:
            pull = await ports.read_pull(ref)
            if pull is None:
                return "", None, f"{ref} could not be read"
            if pull.state == "OPEN":
                return f"has an open pull request, {ref}", None, ""
            if pull.state != "MERGED":
                continue
            rows = {} if rows is None else rows
            default, why = await ports.release_github.default_branch(pull.repository)
            if why:
                return "", None, f"the default branch of {pull.repository} could not be read"
            if pull.base == default:
                continue
            carried, why = await lands(
                ports.release_github, pull.repository, pull.merge_commit, pull.base, branch
            )
            if why:
                return "", None, why
            if not carried:
                return f"merged {ref} into {pull.base}, which is not in {branch} yet", None, ""
            rows[ref] = wait_row(pull, branch)
        return "", rows, ""

    async def backfill(self, landed: dict[str, dict]) -> None:
        """Give each of ``parts``' ``landed`` its wait, under its own lock."""
        release = self._release
        for work_id, rows in landed.items():
            async with release._lock(work_id):
                entry = release._round_entry(work_id)
                if not entry.get(WAIT):
                    self.add(work_id, entry, rows)
                    release.store.put(work_id, entry)
                    log.info("epic waits: %s waits for its epic's release", work_id)


def waits_for(entry: Mapping[str, Any]) -> str:
    """The epic branches whose release a Work's row waits for, as words; "" for none."""
    pulls = (entry.get(WAIT) or {}).get("pulls") or {}
    return " and ".join(sorted({str(row.get("branch")) for row in pulls.values()}))


def earlier_text(refs: list[str]) -> str:
    return EARLIER_TEXT.format(refs=", ".join(refs)) if refs else ""


def wait_row(pull: Pull, branch: str) -> dict:
    return {"commit": pull.merge_commit, "base": pull.base.strip(), "branch": branch}
