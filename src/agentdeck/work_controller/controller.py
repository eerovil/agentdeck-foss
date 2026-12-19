"""The Work Controller's loop (#5822): read the facts, decide, run each action once.

Runs in the services process. One pass over a Work reads GitHub and the store, asks
``policy.decide`` and runs what it returns. Before any outside call the action is reserved in
the store (``WorkStore.reserve``), flipped to ``sent`` right before it goes out
(``WorkStore.mark_sent``), and settled from GitHub's or the runtime's answer. An attempt left
``sent`` with no answer is never sent again (#5827): a create is looked for once more as the
open pull request from the Work's branch (#5842); otherwise the Work shows it for a person.

A pass over a Work holds a claim row with an expiry (``WorkStore.claim``), so two processes
rarely run one Work at once; the new-to-sent flip, not the claim, stops a double send.

What only the web can do (start a chat, read a chat's state) goes through the web's internal
routes (``web.routes_controller``); the web flips the start to ``sent`` itself, just before it
hands the start to the runtime, so a web that could not be reached leaves it ``new``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import signal
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import WorkControllerRepository
from ..review_refs import ReviewBusy
from . import policy as p
from .github import GhGitHub, WriteOutcome
from .store import Refused, WorkStore, new_token

log = logging.getLogger(__name__)

#: How long one git command of a worktree preparation may run (``agent_review.GIT_TIMEOUT_S``).
GIT_TIMEOUT_S = 300.0
#: How long a pass's claim lasts: a checkout of up to three git commands plus a write. A
#: holder that crashed holds its Work up to this long. A claim that runs out mid-pass is
#: safe: the new-to-sent flip still lets only one pass send each action (#5842).
CLAIM_TTL_S = 3 * GIT_TIMEOUT_S + 900.0
#: Passes over one Work in a row while each one changed something.
MAX_PASSES = 4
#: How long a release slot lasts unless the holding Work's next pass renews it: an hour, as
#: designed, so a deck that stopped frees the target by itself (#5825).
SLOT_TTL_S = 3600.0
#: A Ready's free text and a review request's note, at most.
TEXT_LIMIT = 4000
#: A job's states once it ran or will never run (``jobs.FINAL_STATES``).
FINAL_STATES = frozenset({"done", "failed", "cancelled", "interrupted"})
#: What the reviewer's start says when the web could not be reached: try again later.
WEB_UNREACHABLE = "the web is not reachable"
#: The most Works one screens' read names (#5826).
VIEWS_LIMIT = 1000
#: A start a bind recorded longer ago than this was shown by a scan already (#5880).
BOUND_START_WINDOW_S = 3600.0
#: A Work whose test job ended while another pass held it is tried again this often (#5893),
#: up to the limit; past it the next scan passes over it.
WAKE_BUSY_RETRY_S = 5.0
WAKE_BUSY_LIMIT_S = 600.0


class Unreachable(RuntimeError):
    """The web could not be reached: nothing was sent."""


@dataclass
class _Memo:
    """What the last pass over a Work decided, for the Work's read."""

    decision: p.Decision
    at: float
    facts: dict = field(default_factory=dict)


class Controller:
    def __init__(
        self,
        store: WorkStore,
        github: GhGitHub,
        web: Any,
        repos: Mapping[str, WorkControllerRepository],
        *,
        reviewer: Any = None,
        prepare_checkout: Callable[[WorkControllerRepository, int], Any] | None = None,
        prepare_retest: Callable[[WorkControllerRepository, str, str, str], Any] | None = None,
        remove_retest: Callable[[WorkControllerRepository, str], Any] | None = None,
        notify: Callable[[], None] = lambda: None,
        shown: Callable[[], None] = lambda: None,
        clock: Callable[[], float] = time.time,
        claims: Callable[[str, str], bool] | None = None,
        jobs: Any = None,
        dispatch: bool = True,
    ) -> None:
        self.store = store
        self.github = github
        self.web = web
        self.repos = {k.lower(): v for k, v in repos.items()}
        self.reviewer = reviewer
        self._prepare = prepare_checkout or prepare_worktree
        self._prepare_retest = prepare_retest or prepare_retest_checkout
        self._remove_retest = remove_retest or remove_retest_checkout
        self._notify = notify
        #: Tells the web what a Work's screens show moved (#5826): its cards rebuild.
        self._shown = shown
        self._clock = clock
        #: Today's assignee rule (``work_claims.make_deck_claims``): whether an issue of a
        #: repository assigned to a login (``""`` for nobody) is this deck's. Read only.
        self._claims = claims or (lambda _repository, _assignee: True)
        #: The runtime's job queue: ``submit(...)`` and ``rows(work_id)`` (#5824).
        self.jobs = jobs
        #: Off, a pass decides and shows its decision but runs nothing (#5827).
        self.dispatch = dispatch
        #: What this process's last pass decided, for the Work's read only (a cache).
        self._memo: dict[str, _Memo] = {}
        #: Reconciles started by a command: the loop keeps only a weak reference to a task.
        self._tasks: set[asyncio.Task] = set()
        #: Starts a bind recorded that this process already passed over (#5880).
        self._bound_starts: set[str] = set()
        #: Test jobs seen ended whose run is still open, each woken once (#5893).
        self._ended_tests: set[str] = set()
        #: Works a wake is passing over now: True when another wake came meanwhile.
        self._waking: dict[str, bool] = {}

    # --- passes ----------------------------------------------------------------------------

    async def intake(self) -> set[str]:
        """The Work of every open labelled issue of each managed repository."""
        works = set()
        for repo in self.repos.values():
            for label in repo.labels:
                found = await self.github.labelled_open_issues(repo.repository, label)
                for issue in found or ():
                    works.add(self.store.ensure_work(issue))
        return works

    async def scan(self) -> None:
        began = time.monotonic()
        works = sorted(await self.intake() | set(self.store.active_works()))
        for work_id in works:
            try:
                await self.reconcile(work_id)
            except Exception:  # noqa: BLE001 - one Work's fault never stops the others
                log.exception("work controller: reconcile of %s failed", work_id)
        # How long a Work waits for what only a scan notices (#5893).
        log.info(
            "work controller: scan of %d Works took %.1f s", len(works), time.monotonic() - began
        )

    async def note_issue(self, issue: str) -> None:
        """A webhook named this issue: reconcile its Work when it is in scope."""
        repo = self.repos.get(issue.partition("#")[0].lower())
        if repo is None:
            return
        work_id = p.work_id_of(issue)
        if not self.store.lifecycle(work_id) and not self.store.attempts(work_id):
            # Only a labelled open issue gets a Work, as at intake.
            fact = await self.github.issue(issue)
            if fact is None or fact.state != "open" or not set(repo.labels) & set(fact.labels):
                return
            self.store.ensure_work(issue)
        await self.reconcile(work_id)

    async def note_pull(self, pull: str) -> None:
        work_id = self.store.work_of_pull(pull.lower())
        if work_id:
            await self.reconcile(work_id)

    def view(self, work_id: str) -> dict | None:
        memo = self._memo.get(work_id)
        if memo is None:
            return None
        d = memo.decision
        return {
            "work_id": work_id,
            "status": d.status,
            "blockers": [vars(b) for b in d.blockers],
            "decided_at": memo.at,
            **memo.facts,
        }

    async def views(self, work_ids: list[str]) -> dict[str, dict | None]:
        """The last decision of each named Work, from this process's memo only (#5826): the
        screens' one read. None for a Work no pass decided since this process started, and
        ``{"not_run": True}`` for one the Controller never acted for (#5883): a scan decides
        only open labelled issues and the Works it acted for, so a closed one it never ran is
        never decided, and its screens can say so rather than wait for a decision."""
        asked = [str(w) for w in list(work_ids or ())[:VIEWS_LIMIT]]
        found = {w: self.view(w) for w in asked}
        if any(v is None for v in found.values()):
            ran = {w.casefold() for w in self.store.active_works()}
            for w, v in found.items():
                if v is None and w.casefold() not in ran:
                    found[w] = {"work_id": w, "not_run": True}
        return found

    async def reconcile(self, work_id: str) -> p.Decision:
        """Passes over the Work while it holds the Work's claim. A pass asked for while
        another holder runs is skipped; the next scan or webhook runs it."""
        decision = await self._claimed_pass(work_id)
        if decision is None:
            memo = self._memo.get(work_id)
            return memo.decision if memo else p.Decision("busy")
        return decision

    async def _claimed_pass(self, work_id: str) -> p.Decision | None:
        """The pass of ``reconcile``; None when another holder has the Work's claim."""
        claim, holder = f"reconcile:{work_id}", uuid.uuid4().hex
        if not self.store.claim(claim, holder, CLAIM_TTL_S, self._clock()):
            return None
        try:
            decision = p.Decision("not managed")
            for _ in range(MAX_PASSES):
                snap = await self.snapshot(work_id)
                decision = p.decide(snap)
                before = self._memo.get(work_id)
                self._memo[work_id] = memo = _Memo(decision, self._clock(), _facts(snap))
                if before is None or _shown(before) != _shown(memo):
                    self._shown()
                changed = False
                for action in decision.actions:
                    try:
                        changed = await self._run(snap, action, holder) or changed
                    except Refused as exc:
                        log.info("work controller: %s refused: %s", type(action).__name__, exc)
                if not changed:
                    break
            return decision
        finally:
            self.store.drop(claim, holder)

    # --- facts -----------------------------------------------------------------------------

    async def snapshot(self, work_id: str) -> p.Snapshot:
        issue = p.issue_of(work_id)
        repo = self.repos.get(issue.partition("#")[0])
        if repo is None:
            return p.Snapshot(work_id, None)
        lifecycle = self.store.lifecycle(work_id)
        started = next((e for e in lifecycle if e.event == "started"), None)
        if started is not None and not started.detail.get("chat_id"):
            # Helps the agent: the chat id may come after the start; once known, a Continue
            # under a new session key still finds the Work. Until then its first key does.
            status = await self._status([self._token(str(started.detail.get("attempt") or ""))])
            chat = next((str(v.get("chat_id") or "") for v in status.values()), "")
            if chat and self.store.note_chat(work_id, chat):
                lifecycle = self.store.lifecycle(work_id)
        issue_fact = await self.github.issue(issue)
        dependencies = () if started else await self.github.blocked_by(issue)
        assignee = issue_fact.assignee if issue_fact else None
        ours = self._claims(repo.repository, assignee) if assignee is not None else None
        links, membership = self.store.links(work_id)
        pulls: dict[str, p.PullFact | None] = {}
        checks: dict[str, Mapping[str, str] | None] = {}
        for link in links:
            fact = await self.github.pull(link.pull)
            pulls[link.pull] = fact
            if fact is not None and fact.state == "OPEN" and fact.head:
                checks[link.pull] = await self.github.checks(link.pull.partition("#")[0], fact.head)
        attempts = self.store.attempts(work_id)
        # A review chat holds its attempt's one-time token; a Work chat its attempt id.
        tokens = {
            str(a.result.get("token") or intent): intent
            for intent, a in attempts.items()
            if intent.startswith(("wc-start:", "wc-review:"))
        }
        requests = [
            i
            for i, a in attempts.items()
            if i.startswith(p.live_check_prefix(work_id)) and a.outcome == "done"
        ]
        found = self.store.live_check_after(work_id, requests[-1]) if requests else None
        now = self._clock()
        ready = self.store.ready(work_id)
        slots, compare, parents = await self._release_facts(
            work_id, links, pulls, checks, ready, attempts, now
        )
        return p.Snapshot(
            work_id=work_id,
            repo=repo,
            issue_state=issue_fact.state if issue_fact else None,
            issue_labels=issue_fact.labels if issue_fact else None,
            issue_assignee=assignee or "",
            issue_ours=ours,
            repos=self.repos,
            dependencies=dependencies,
            lifecycle=lifecycle,
            links=links,
            membership_seq=membership,
            pulls=pulls,
            checks=checks,
            ready=ready,
            attempts=attempts,
            bound={tokens[t]: k for t, k in self.store.bound(list(tokens)).items()},
            jobs=await self._test_jobs(work_id, attempts),
            live_check=(requests[-1], *found) if found else None,
            now=now,
            slots=slots,
            compare=compare,
            parents=parents,
        )

    async def _release_facts(self, work_id, links, pulls, checks, ready, attempts, now) -> tuple:
        """The release slots, the target compare of the pull request released next, and the
        parents of a head that moved after the deck's update (#5825). Each GitHub read is
        made only where the policy can use it."""
        names, compare, parents = [], {}, {}
        selected = None
        for link in links:
            fact = pulls.get(link.pull)
            if fact is None:
                break
            if fact.state != "MERGED":
                names.append(p.slot_name(link.pull, link.target))
                selected = (link, fact)
                break
        slots = self.store.slots(work_id, names, now)
        if selected is not None:
            link, fact = selected
            repo = self.repos.get(link.pull.partition("#")[0])
            passing = repo is not None and all(
                (checks.get(link.pull) or {}).get(n) in p.CHECK_PASSING
                for n in repo.required_checks
            )
            mine = slots.get(p.slot_name(link.pull, link.target)) == work_id
            if fact.state == "OPEN" and not fact.draft and (passing or mine):
                compare[link.pull] = await self.github.compare(
                    link.pull.partition("#")[0], link.target, fact.head
                )
        for link in links:
            fact = pulls.get(link.pull)
            named = ready.pulls.get(link.pull) if ready is not None else None
            if fact is None or named is None or fact.head == named[0] or fact.state != "OPEN":
                continue
            update = attempts.get(p.update_intent(work_id, link.pull, named[0], ready.seq))
            if (
                update is not None
                and update.phase == "sent"
                and not update.result.get("carried_to")
            ):
                parents[fact.head] = await self.github.parents(
                    link.pull.partition("#")[0], fact.head
                )
        return slots, compare, parents

    async def _test_jobs(self, work_id: str, attempts: Mapping[str, p.Attempt]) -> dict:
        """What the queue says of each test run not settled yet (#5824). Unreadable: absent,
        so the run is waited on, never taken as passed."""
        wanted = {
            str(a.result["job"])
            for i, a in attempts.items()
            if i.startswith("wc-test:") and a.outcome is None and a.result.get("job")
        }
        if not wanted or self.jobs is None:
            return {}
        try:
            rows = await self.jobs.rows(work_id)
        except Exception:  # noqa: BLE001 - unknown: read again next pass
            log.info("work controller: jobs of %s unreadable", work_id, exc_info=True)
            return {}
        return {job: _job_fact(job, rows, work_id) for job in wanted}

    # --- actions ---------------------------------------------------------------------------

    async def _run(self, s: p.Snapshot, action: object, holder: str = "") -> bool:
        if not self.dispatch:
            # The one gate of the cutover's first read (#5827): every action the Controller
            # decides, from a scan, a webhook or a command, runs through here. What an agent or
            # the owner asks for directly (a pull request, a Merge press) is still recorded.
            log.info("work controller: dispatch off, %s not run for %s", action, s.work_id)
            return False
        match action:
            case p.HoldSlot():
                taken = s.slots.get(action.name) != s.work_id
                held = self.store.hold_slot(
                    action.name, s.work_id, holder, SLOT_TTL_S, self._clock()
                )
                return held and taken
            case p.FreeSlot():
                self.store.free_slot(action.name, s.work_id, holder, self._clock())
                return False
            case p.UpdateBranch():
                return await self._update(s, action, holder)
            case p.CarryReady():
                # Carried or refused (a newer Ready, a membership change): decide again from
                # what the store holds now, never from this pass's snapshot (D7).
                self.store.carry_ready(
                    s.work_id,
                    action.ready_seq,
                    action.pull,
                    action.head,
                    action.new_head,
                    action.attempt_id,
                )
                return True
            case p.StartAgent():
                return await self._start(s, action)
            case p.RecordStarted():
                status = await self._status([self._token(action.attempt_id)])
                chat = next((str(v.get("chat_id") or "") for v in status.values()), "")
                return self.store.record_started(
                    s.work_id, action.attempt_id, action.session_key, chat
                )
            case p.Settle():
                self.store.settle(action.attempt_id, action.outcome, action.result)
                return True
            case p.RequestReview():
                return await self._review(s, action)
            case p.Deliver():
                return await self._deliver(s, action)
            case p.RunTest():
                return await self._test(s, action)
            case p.MergePR():
                return await self._merge(s, action, holder)
            case p.Complete():
                done = self.store.complete(s.work_id, action.membership_seq, action.merges)
                if done:
                    await self._retest_cleanup(s)
                return done
            case p.CloseIssue():
                return await self._close(s, action)
            case p.Reopen():
                return self.store.reopen(s.work_id, action.completed_seq, action.membership_seq)
        raise TypeError(f"no runner for {action!r}")

    async def _start(self, s: p.Snapshot, action: p.StartAgent) -> bool:
        repo = s.repo
        if self.store.attempt(action.attempt_id) is None:
            detail = {"account": repo.account, "checkout": repo.checkout}
            if not self.store.reserve(action.attempt_id, s.work_id, "wc_start", detail):
                return False
        try:
            cwd = await self._prepare(repo, int(s.issue.partition("#")[2]))
        except Exception as exc:  # noqa: BLE001 - nothing was sent: kept, shown, tried again
            self.store.note_unsent(action.attempt_id, {"reason": f"checkout: {exc}"[:300]})
            return False
        found = self.store.attempt(action.attempt_id)
        if found is None or found[1].outcome is not None or found[1].phase != "new":
            # New work's early agent took the start while the checkout was made (#5868).
            return True
        try:
            answer = await self.web.start_chat(
                action.attempt_id,
                repo.account,
                str(cwd),
                agent_brief(s.issue, repo, self.repos.get(repo.workspace.lower())),
                "work",
            )
        except Unreachable:
            return False  # still ``new``: the next pass sends it
        why = str(answer.get("why") or "")
        if answer.get("refused"):
            # The deck refused before the send: still ``new``, tried again each pass.
            self.store.note_unsent(action.attempt_id, {"reason": why or "refused"})
            return False
        if answer.get("sent") and answer.get("started") is False:
            # The runtime refused it after the send: a person starts it (known limit).
            self.store.settle(action.attempt_id, "failed", {"reason": why})
            return True
        # Started, or uncertain: the token's binding settles it, so read again once.
        return bool(answer.get("sent"))

    async def _review(self, s: p.Snapshot, action: p.RequestReview) -> bool:
        if self.reviewer is None:
            return False
        attempt = action.attempt_id
        if self.store.attempt(attempt) is None:
            detail = {"pull": action.pull, "note": action.note, "token": new_token(attempt)}
            if not self.store.reserve(attempt, s.work_id, "wc_review", detail):
                return False
        # The head is pinned on the row right before the send; a later push needs a new ask.
        self.store.note_unsent(attempt, {"head": action.head})
        found = self.store.attempt(attempt)
        token = str(found[1].result.get("token") or "") if found else ""
        try:
            await self.reviewer.start(
                action.pull,
                s.work_id,
                note=action.note,
                again=True,
                expected_head=action.head,
                token=token,
            )
        except ReviewBusy as exc:
            # A place frees up later, or the head moved: still ``new``, sent on a later pass.
            log.info("work controller: review of %s waits: %s", action.pull, exc)
            return False
        except Exception as exc:  # noqa: BLE001 - settled failed; the agent is told once
            log.info("work controller: review of %s not started: %s", action.pull, exc)
            if WEB_UNREACHABLE in str(exc):
                return False
            self.store.settle_unsent(attempt, "failed", {"reason": str(exc)[:300]})
        return True

    async def _test(self, s: p.Snapshot, action: p.RunTest) -> bool:
        """Submit one test to the queue's ``/jobs/if-needed`` (#5824). An equal job, green or
        still running, is answered instead of a new one, so a lost answer is sent again."""
        repo = s.repo_of(action.pull)
        test = next((t for t in repo.tests if t.name == action.test), None) if repo else None
        if self.jobs is None or test is None:
            return False
        attempt = action.attempt_id
        if self.store.attempt(attempt) is None:
            detail = {"pull": action.pull, "head": action.head, "test": action.test}
            if not self.store.reserve(attempt, s.work_id, "wc_test", detail):
                return False
        folder = p.work_name(s.issue, s.repo)
        root = Path(repo.checkout).expanduser()
        own = root / ".worktrees" / folder
        early = self._start_detail(s.work_id, "cwd")
        if early and Path(early).parent == root / ".worktrees":
            own = Path(early)  # the checkout New work's agent started in (#5868)
        cwd = own / test.directory
        if action.retest:
            # Stops wrong code: the deck's own update is tested at exactly its head, in a
            # checkout of its own; the agent's checkout does not have that commit (#5825).
            try:
                root = await self._prepare_retest(repo, s.issue, action.pull, action.head)
            except Exception as exc:  # noqa: BLE001 - counts as a failed test, told once
                why = f"retest checkout: {exc}"[:300]
                return self.store.settle_unsent(attempt, "failed", {"reason": why})
            cwd = Path(root) / test.directory
        if not cwd.is_dir():
            # Helps the agent: told once; its next Ready tries again.
            return self.store.settle_unsent(attempt, "failed", {"reason": f"no checkout at {cwd}"})
        try:
            row = await self.jobs.submit(list(test.command), str(cwd), test.lane, s.work_id)
        except Exception as exc:  # noqa: BLE001 - the queue's own words go to the agent once
            return self.store.settle_unsent(attempt, "failed", {"reason": str(exc)[:300]})
        return self.store.note_unsent(attempt, {"job": str(row.get("id") or "")})

    async def _deliver(self, s: p.Snapshot, action: p.Deliver) -> bool:
        started = next((e for e in s.lifecycle if e.event == "started"), None)
        if started is None:
            return False
        # The main chat as the web knows it now, resolved at the send. While the web cannot
        # say, nothing is queued: the next pass tries again. The outbox keeps the one it got.
        status = await self._status([self._token(str(started.detail.get("attempt") or ""))])
        chat = next((str(v.get("chat_id") or "") for v in status.values()), "")
        if not chat or not self.store.deliver(action.attempt_id, s.work_id, chat, action.text):
            return False
        self._notify()
        return True

    async def _merge(self, s: p.Snapshot, action: p.MergePR, holder: str = "") -> bool:
        # The pull request's own repository's checks and merge method (§5).
        repo = s.repo_of(action.pull)
        if repo is None:
            return False
        # Fresh preflight: the head, target and every required check, right before the PUT.
        fact = await self.github.pull(action.pull)
        if fact is None or fact.state != "OPEN" or fact.draft:
            return False
        if (fact.head, fact.base) != (action.head, action.target):
            return True  # moved: decide again on the new facts
        checks = await self.github.checks(action.pull.partition("#")[0], fact.head)
        if checks is None or any(
            checks.get(n) not in p.CHECK_PASSING for n in repo.required_checks
        ):
            return True
        decided = _local_facts(s.links, s.membership_seq, s.ready, s.attempts)
        if self._local_facts(s.work_id) != decided:
            # A Ready, verdict, ask or membership change landed during the reads: decide
            # again. No await from here to the send, so nothing else lands in between.
            return True
        if self.store.attempt(action.attempt_id) is None:
            detail = {"pull": action.pull, "head": action.head, "target": action.target}
            if not self.store.reserve(action.attempt_id, s.work_id, "wc_merge", detail):
                return False

        def still() -> bool:
            if action.slot and not self.store.may_send(
                s.work_id, holder, action.slot, self._clock()
            ):
                return False  # Stops a wrong release: the slot moved on or the pass is stale.
            return self._local_facts(s.work_id) == decided

        if not self.store.mark_sent(action.attempt_id, check=still):
            return False
        outcome = await self.github.merge(action.pull, action.head, repo.merge_method)
        changed = self._settle_write(action.attempt_id, outcome)
        if action.slot and outcome.state == "done":
            # Stops a wrong release: the slot is freed on each merge, so the Work's next pull
            # request into the same target takes it again in a pass of its own.
            self.store.free_slot(action.slot, s.work_id, holder, self._clock())
        return changed

    async def _update(self, s: p.Snapshot, action: p.UpdateBranch, holder: str) -> bool:
        """Update the pull request with its target, once (#5825). A lost answer or GitHub's
        202 is never sent again: the policy waits for the new head the update makes."""
        fact = await self.github.pull(action.pull)
        if fact is None or fact.state != "OPEN" or fact.draft:
            return False
        if (fact.head, fact.base) != (action.head, action.target):
            return True  # moved: decide again on the new facts
        decided = _local_facts(s.links, s.membership_seq, s.ready, s.attempts)
        if self._local_facts(s.work_id) != decided:
            return True
        if self.store.attempt(action.attempt_id) is None:
            detail = {
                "pull": action.pull,
                "head": action.head,
                "target": action.target,
                "target_sha": action.target_sha,
            }
            if not self.store.reserve(action.attempt_id, s.work_id, "wc_update", detail):
                return False

        def still() -> bool:
            now = self._clock()
            return (
                self.store.may_send(s.work_id, holder, action.slot, now)
                and self._local_facts(s.work_id) == decided
            )

        sent = {"sent_at": self._clock()}
        if not self.store.mark_sent(action.attempt_id, sent, check=still):
            return False
        outcome = await self.github.update_branch(action.pull, action.head)
        if outcome.state == "unknown":
            log.warning(
                "work controller: %s outcome unknown: %s", action.attempt_id, outcome.reason
            )
            return False
        self.store.settle(
            action.attempt_id, "done" if outcome.state == "done" else "failed", outcome.detail
        )
        return outcome.state != "done"  # accepted: the new head arrives by webhook or scan

    async def _retest_cleanup(self, s: p.Snapshot) -> None:
        """Remove the Work's retest checkouts once it completed; best effort (#5825)."""
        for repository in {link.pull.partition("#")[0] for link in s.links}:
            repo = self.repos.get(repository)
            if repo is None:
                continue
            try:
                await self._remove_retest(repo, s.issue)
            except Exception:  # noqa: BLE001 - a leftover checkout is only disk space
                log.info("work controller: retest checkout of %s kept", s.work_id, exc_info=True)

    def _local_facts(self, work_id: str) -> tuple:
        links, membership = self.store.links(work_id)
        return _local_facts(
            links, membership, self.store.ready(work_id), self.store.attempts(work_id)
        )

    async def _close(self, s: p.Snapshot, action: p.CloseIssue) -> bool:
        """Close the issue once; a close with no answer is left for a person (#5827)."""
        seq = int(action.attempt_id.rsplit(":", 1)[-1])
        if self.store.attempt(action.attempt_id) is None:
            if not self.store.reserve(action.attempt_id, s.work_id, "wc_close", {}):
                return False

        def same_completion() -> bool:
            events = self.store.lifecycle(s.work_id)
            return bool(events) and (events[-1].event, events[-1].seq) == ("completed", seq)

        if not self.store.mark_sent(action.attempt_id, check=same_completion):
            return False
        return self._settle_write(action.attempt_id, await self.github.close_issue(action.issue))

    def _settle_write(self, attempt: str, outcome: WriteOutcome) -> bool:
        if outcome.state == "unknown":
            log.warning("work controller: %s outcome unknown: %s", attempt, outcome.reason)
            return False
        self.store.settle(attempt, "done" if outcome.state == "done" else "failed", outcome.detail)
        return True

    def _token(self, attempt: str) -> str:
        """The session token a start attempt's chat holds: its id, or the token of an agent
        New work started before the issue existed (#5868)."""
        found = self.store.attempt(attempt) if attempt else None
        return str(found[1].result.get("token") or attempt) if found else attempt

    def _start_detail(self, work_id: str, key: str) -> str:
        """What the Work's start recorded: an early start's own ``branch`` or ``cwd`` (#5868),
        else empty for the issue's own."""
        found = self.store.attempt(p.start_intent(work_id))
        return str(found[1].result.get(key) or "") if found else ""

    async def _status(self, tokens: list[str]) -> dict[str, dict]:
        tokens = [t for t in tokens if t]
        if not tokens:
            return {}
        try:
            return await self.web.status(tokens)
        except Exception:  # noqa: BLE001 - unknown, read again next pass
            return {}

    def _later(self, work_id: str) -> None:
        task = asyncio.get_running_loop().create_task(self.reconcile(work_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- commands --------------------------------------------------------------------------

    def _work_of_chat(
        self, session_key: str, chat_id: str = ""
    ) -> tuple[str, WorkControllerRepository]:
        work_id = self.store.work_of_session(session_key, chat_id)
        if work_id is None:
            raise Refused("this chat is not the main chat of a Work the Controller runs")
        repository = p.issue_of(work_id).partition("#")[0]
        repo = self.repos.get(repository)
        if repo is None:
            raise Refused(f"{repository} is not managed by the Controller")
        return work_id, repo

    def _second_pull(self, work_id: str) -> str:
        """Stops a duplicate pull request: a create with no answer yet blocks a new create and
        an attach until a later create call finds it from its branch. Several pull requests
        are normal otherwise (§5)."""
        if self.store.creates_in_flight(work_id):
            return "a create of a pull request has no answer yet; send that create again"
        return ""

    def _repo_named(self, repository: str) -> WorkControllerRepository:
        """The managed repository a Work's pull request goes in; its base is the target (§5)."""
        repo = self.repos.get(repository.strip().lower())
        if repo is None:
            managed = ", ".join(sorted(self.repos)) or "none"
            raise Refused(f"{repository} is not managed by this deck (managed: {managed})")
        return repo

    async def create_pull(
        self,
        session_key: str,
        head: str = "",
        title: str = "",
        body: str = "",
        chat_id: str = "",
        repository: str = "",
    ) -> dict:
        """Create a pull request of the Work on GitHub and associate it, as one command, in
        the issue's repository or another managed one (``repository``). Its branch comes from
        the Work's issue, so a create with no answer is found again as the open pull request
        from that branch (#5842)."""
        work_id, own = self._work_of_chat(session_key, chat_id)
        # An issue-only repository's pull request goes into its workspace by default (#5827).
        repo = self._repo_named(repository or own.workspace) if repository or own.workspace else own
        branch = self._start_detail(work_id, "branch") or p.work_branch(p.issue_of(work_id), own)
        if head and head != branch:
            raise Refused(f"pull requests are created from the Work's branch {branch} only")
        if not title:
            raise Refused("a title is needed")
        in_flight = self.store.creates_in_flight(work_id)
        if in_flight:
            found = self.store.attempt(in_flight[0])
            pending = str(found[1].result.get("repository") or own.repository) if found else ""
            if pending.lower() != repo.repository.lower():
                raise Refused(f"a create in {pending} has no answer yet; send that create again")
        attempt = (
            in_flight[0] if in_flight else f"wc-pr:{work_id}:{self.store.creates(work_id) + 1}"
        )
        if not in_flight and not self.store.reserve(
            attempt,
            work_id,
            "wc_create_pull",
            {"head": branch, "repository": repo.repository},
            check=lambda: not self._second_pull(work_id),
        ):
            raise Refused("another create of this Work's pull request is under way; send it again")
        found = self.store.attempt(attempt)
        uncertain = found is not None and found[1].phase == "sent"
        if uncertain:
            pull = await self._open_from_branch(repo, branch)
            if pull:
                return self._linked(work_id, repo, pull, session_key, attempt)
            # A send with no answer is never repeated (#5827): a person looks.
            raise Refused(
                f"an earlier create got no answer and no pull request from {branch} is open;"
                " a person checks GitHub. Once one is open, send the create again to link it"
            )
        if not self.store.mark_sent(attempt):
            raise Refused("the pull request is being created right now; send it again shortly")
        outcome = await self.github.create_pull(repo.repository, branch, repo.base, title, body)
        if outcome.state == "done":
            return self._linked(work_id, repo, str(outcome.detail["pull"]), session_key, attempt)
        if outcome.state == "refused":
            # GitHub refuses a second open pull request from one branch: look for it first.
            pull = await self._open_from_branch(repo, branch)
            if pull:
                return self._linked(work_id, repo, pull, session_key, attempt)
            self.store.settle(attempt, "failed", outcome.detail)
            raise Refused(f"GitHub refused it: {outcome.reason}")
        raise Refused("GitHub gave no clear answer; send the create again to find the pull request")

    async def _open_from_branch(self, repo: WorkControllerRepository, branch: str) -> str:
        """The open pull request from the Work's branch into its base; empty when none.
        Unreadable or more than one is refused, and nothing is sent."""
        found = await self.github.open_pulls_from_branch(repo.repository, branch, repo.base)
        if found is None:
            raise Refused("GitHub could not be read; send the create again later")
        if len(found) > 1:
            raise Refused(f"several open pull requests from {branch}: {', '.join(found)}")
        return found[0] if found else ""

    def _linked(
        self,
        work_id: str,
        repo: WorkControllerRepository,
        pull: str,
        session_key: str,
        attempt: str,
    ) -> dict:
        why = self.store.link_created(work_id, pull, repo.base, session_key, attempt)
        if why:
            raise Refused(f"{pull} was created but not joined to the Work: {why}")
        self._later(work_id)
        return {"pull": pull, "target": repo.base}

    async def attach_pull(self, session_key: str, pull: str, chat_id: str = "") -> dict:
        work_id, _own = self._work_of_chat(session_key, chat_id)
        pull = pull.strip().lower()
        repo = self._repo_named(pull.partition("#")[0])

        def second() -> str:
            joined = {link.pull for link in self.store.links(work_id)[0]}
            return "" if pull in joined else self._second_pull(work_id)

        # Before GitHub: a create with no answer yet is settled first.
        why = second()
        if why:
            raise Refused(why)
        fact = await self.github.pull(pull)
        if fact is None or fact.state != "OPEN":
            raise Refused(f"{pull} is not an open pull request GitHub can show")
        if fact.base != repo.base:
            raise Refused(f"{pull} targets {fact.base}, not {repo.base}")
        self.store.add_pull(work_id, pull, repo.base, session_key, check=second)
        self._later(work_id)
        return {"pull": pull, "target": repo.base}

    async def remove_pull(self, session_key: str, pull: str, chat_id: str = "") -> dict:
        work_id, _repo = self._work_of_chat(session_key, chat_id)
        self.store.remove_pull(work_id, pull.strip().lower(), session_key)
        self._later(work_id)
        return {"removed": pull}

    async def ready(
        self,
        session_key: str,
        pulls: Mapping[str, Mapping[str, str]],
        attestation: str = "",
        chat_id: str = "",
    ) -> dict:
        """The agent's Ready: every open pull request of the Work at the head it names. The
        latest Ready counts, so a repeated one is harmless (#5838). Findings delivered to the
        agent's chat before it count as handled; the attestation says how."""
        work_id, _repo = self._work_of_chat(session_key, chat_id)
        named = {
            str(k).strip().lower(): str((v.get("head") if isinstance(v, Mapping) else v) or "")
            for k, v in (pulls or {}).items()
        }
        links, membership = self.store.links(work_id)
        open_links: dict[str, p.PullFact] = {}
        for link in links:
            fact = await self.github.pull(link.pull)
            if fact is None and named.get(link.pull):
                # GitHub unread: keep the Ready as named; the merge gate reads the head and
                # target again before anything merges (#5838 item 5).
                fact = p.PullFact(link.pull, "OPEN", False, named[link.pull], link.target)
            if fact is None:
                raise Refused(f"{link.pull} could not be read; name it in the Ready too")
            if fact.state != "MERGED":
                open_links[link.pull] = fact
        if not open_links:
            raise Refused("the Work has no open pull request to report ready")
        if set(named) != set(open_links):
            raise Refused(
                f"name exactly the Work's open pull requests: {', '.join(sorted(open_links))}"
            )
        for pull, head in named.items():
            actual = open_links[pull].head
            if head.lower() != actual.lower():
                raise Refused(f"{pull} is at {actual[:12]} on GitHub, not {head[:12]}")
        attempts = self.store.attempts(work_id)
        considered = frozenset(
            intent
            for intent, a in attempts.items()
            if a.result.get("verdict")
            and (told := attempts.get(p.delivery_intent(work_id, "findings", intent))) is not None
            and told.outcome == "done"
        )
        self.store.store_ready(
            work_id,
            session_key,
            {k: (v.head, v.base) for k, v in open_links.items()},
            membership,
            considered,
            attestation[:TEXT_LIMIT],
        )
        self._later(work_id)
        return {"stored": True, "work_id": work_id}

    async def press_merge(self, work_id: str, ready_seq: int | None = None) -> dict:
        """The owner's Merge press on the Work page (#5825): on a project that needs it, the
        only approval a merge takes, as today. It approves the Ready the page showed
        (``ready_seq``, #5826), and only while that is still the latest: the store compares
        and records in one transaction, so a press from an older page records nothing."""
        work_id = p.work_id_of(p.issue_of(work_id))
        repo = self.repos.get(p.issue_of(work_id).partition("#")[0])
        if repo is None or not self.store.lifecycle(work_id):
            raise Refused("the Work Controller does not run this Work")
        if self.store.ready(work_id) is None:
            raise Refused("the agent has not reported Ready yet, so there is nothing to merge")
        if isinstance(ready_seq, bool) or not isinstance(ready_seq, int) or ready_seq < 1:
            raise Refused("the press names no Ready; open the Work page again and press Merge")
        fresh = self.store.press_merge(work_id, ready_seq)
        self._later(work_id)
        return {"pressed": p.press_intent(work_id, ready_seq), "already": not fresh}

    async def note_bound_starts(self) -> list[str]:
        """A token was bound: pass once over each Work whose start a bind just recorded
        (#5880), so its page shows the start at once rather than at the next scan. Each start
        once per process; one bound before the last hour waited for a scan already."""
        since = datetime.fromtimestamp(self._clock() - BOUND_START_WINDOW_S, UTC).isoformat()
        woken = []
        for attempt, work_id in self.store.starts_bound_since(since):
            if attempt in self._bound_starts:
                continue
            self._bound_starts.add(attempt)
            woken.append(work_id)
            self._later(work_id)
        return woken

    async def note_finished_tests(self) -> list[str]:
        """The job queue moved: pass at once over each Work whose test job just ended (#5893),
        so its settle does not wait for the next scan. Helps the agent and the owner: no idle
        minutes. Only a run's own job counts, each once per process; a job naming no Work is
        never one. Reads the queue only for Works with a run still open."""
        if self.jobs is None:
            return []
        running = self.store.open_test_jobs()
        self._ended_tests &= {job for jobs in running.values() for job in jobs}
        woken = []
        for work_id, jobs in sorted(running.items()):
            fresh = jobs - self._ended_tests
            if not fresh:
                continue
            try:
                rows = await self.jobs.rows(work_id)
            except Exception:  # noqa: BLE001 - unknown: the next change or scan reads again
                log.info("work controller: jobs of %s unreadable", work_id, exc_info=True)
                continue
            ended = {job for job in fresh if _job_fact(job, rows, work_id)["final"]}
            if ended:
                self._ended_tests |= ended
                woken.append(work_id)
                self._wake(work_id)
        return woken

    def _wake(self, work_id: str) -> None:
        """One pass at a time over the Work from this process: a wake during a pass runs
        one more pass after it, never two at once."""
        if work_id in self._waking:
            self._waking[work_id] = True
            return
        self._waking[work_id] = True
        task = asyncio.get_running_loop().create_task(self._wake_passes(work_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _wake_passes(self, work_id: str) -> None:
        waited = 0.0
        try:
            while self._waking.get(work_id):
                self._waking[work_id] = False
                try:
                    decision = await self._claimed_pass(work_id)
                except Exception:  # noqa: BLE001 - the next scan reads again
                    log.exception("work controller: reconcile of %s failed", work_id)
                    return
                if decision is None:
                    # A pass already holds the Work and may have read the job before it
                    # ended: pass again once it lets go, or leave it to the scan.
                    if waited >= WAKE_BUSY_LIMIT_S:
                        return
                    await asyncio.sleep(WAKE_BUSY_RETRY_S)
                    waited += WAKE_BUSY_RETRY_S
                    self._waking[work_id] = True
        finally:
            self._waking.pop(work_id, None)

    async def live_checked(self, work_id: str) -> dict:
        """The agent recorded its live check (#5825): reconcile now rather than at the next
        scan. Helps the agent: its Work completes as soon as the result passes."""
        work_id = p.work_id_of(p.issue_of(work_id))
        if not self.store.lifecycle(work_id):
            return {"woken": False}
        self._later(work_id)
        return {"woken": True}

    async def review_request(
        self, session_key: str, command_id: str, pulls: list[str], note: str = "", chat_id: str = ""
    ) -> dict:
        """An ask reserves its own review row per pull request; the newest replaces the open
        review (#5842). A replayed ask finds its rows and stores nothing."""
        work_id, _repo = self._work_of_chat(session_key, chat_id)
        if not command_id or len(command_id) > 80 or ":" in command_id:
            raise Refused("a command_id of at most 80 characters, with no colon, is needed")
        if self.store.ready(work_id) is None:
            raise Refused("send Ready first; its review is the first one, and asks come after")
        links, _membership = self.store.links(work_id)
        active = {link.pull for link in links}
        wanted = sorted({str(x).strip().lower() for x in pulls or ()})
        if not wanted or not set(wanted) <= active:
            raise Refused(f"name pull requests of this Work: {', '.join(sorted(active))}")
        stored = False
        for pull in wanted:
            intent = p.ask_review_intent(work_id, command_id, pull)
            detail = {"pull": pull, "note": note[:TEXT_LIMIT], "token": new_token(intent)}
            stored = self.store.reserve(intent, work_id, "wc_review", detail) or stored
        self._later(work_id)
        return {"stored": stored}

    async def review_message(self, token: str, issue: str, command: str) -> dict:
        """A reviewer's message through ``agentdeck deck-request``. Only the review's own
        one-time token, bound to its chat, speaks for it (#5838); the token names the Work,
        the pull request and the head, so the text need not repeat them."""
        attempt = p.attempt_of_token(token)
        found = self.store.attempt(attempt) if attempt.startswith("wc-review:") else None
        if found is None:
            raise Refused("this session token names no review the Controller started")
        work_id, row = found
        first, _, rest = command.strip().partition("\n")
        form = (
            "send `/reviewed <pass|minor|changes-needed>` for the verdict, or"
            f" `/claude Review of {row.result.get('pull') or ''}` and the findings below it"
        )
        if first.lower().startswith("/claude review of "):
            why = self.store.note_findings(attempt, token, rest.strip())
            if why:
                raise Refused(why)
            return {"received": "findings"}
        if first.lower().startswith("/reviewed "):
            words = first.split()
            verdict = words[1].lower().strip(".,:") if len(words) > 1 else ""
            if verdict not in p.VERDICTS:
                raise Refused(f"the verdict must be pass, minor or changes-needed; {form}")
            kept = self.store.record_verdict(attempt, token, verdict)
            if kept == "again":
                return {"received": "verdict", "again": True}
            if kept != "recorded":
                raise Refused(kept)
            self._later(work_id)
            return {"received": "verdict"}
        return {"received": "note", "hint": form}


def _local_facts(links, membership: int, ready: p.Ready | None, attempts: Mapping) -> tuple:
    """The Work's own records a merge decision rested on: its pull requests, its Ready, its
    verdicts and its asks. Any change means deciding again (#5838)."""
    return (
        membership,
        tuple(link.pull for link in links),
        ready.seq if ready else 0,
        tuple(i for i, a in attempts.items() if a.result.get("verdict") or ":ask:" in i),
    )


def _job_fact(job_id: str, rows: list[dict], work_id: str) -> dict:
    """A test run's job as the policy reads it: settled once the queue's follow-ups are."""
    from ..poller_engine.verification import credited_head_for_work_alone

    row = next((r for r in rows if r.get("id") == job_id), None)
    if row is None:
        why = "its job is no longer in the queue; send Ready again to rerun it"
        return {"final": True, "proven": "", "state": "missing", "note": why}
    settling = row.get("planning_pending") or any(
        r.get("follows") == job_id and r.get("state") not in FINAL_STATES for r in rows
    )
    final = row.get("state") in FINAL_STATES and not settling
    proven = credited_head_for_work_alone(row, work_id=work_id, jobs=rows) if final else ""
    note = f"job {job_id} {row.get('state')}"
    if row.get("note"):
        note += f": {str(row['note'])[:200]}"
    return {
        "job": job_id,
        "final": final,
        "proven": proven,
        "state": row.get("state"),
        "note": note,
    }


def _facts(s: p.Snapshot) -> dict:
    return {
        "issue": s.issue,
        "state": s.state,
        "main_session": s.main_session,
        "pulls": {k: (vars(v) if v is not None else None) for k, v in s.pulls.items()},
        # The Work's pull requests are its links, read or not (#5826).
        "links": [link.pull for link in s.links],
        # The Ready a Merge press on the page approves (#5826).
        "ready_seq": s.ready.seq if s.ready is not None else None,
    }


def _shown(memo: _Memo) -> tuple:
    """What the screens show of a memo: never the time it was decided at."""
    d = memo.decision
    return (d.status, d.blockers, memo.facts)


async def prepare_worktree(
    repo: WorkControllerRepository, number: int, *, name: str = "", branch: str = ""
) -> Path:
    """``<checkout>/.worktrees/issue-<n>`` on branch ``agent/issue-<n>`` from the base; an
    existing one is reused as it is. New work's early agent, whose issue has no number yet,
    names its own folder and branch (#5868)."""
    root = Path(repo.checkout).expanduser()
    issue = f"{repo.repository}#{number}"
    path = root / ".worktrees" / (name or p.work_name(issue, repo))
    if path.is_dir():
        return path

    async def git(*args: str, check: bool = True) -> int:
        return (await _git(root, *args, check=check))[0]

    branch = branch or p.work_branch(issue, repo)
    # A named fetch updates ``origin/<base>`` only where the clone's refspec covers it.
    base = repo.start_base  # an issue-only repository's Works start from the workspace's
    await git("fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    if await git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False) == 0:
        # The branch may hold unpushed commits: reuse it as it is, never reset it.
        await git("worktree", "add", str(path), branch)
    else:
        await git("worktree", "add", "-b", branch, str(path), f"origin/{base}")
    return path


async def _git(cwd: Path, *args: str, check: bool = True) -> tuple[int, str]:
    # GitHub through the deck's own credential helper and never a prompt, as a worker
    # reaches it (#2289, #4337); a timeout kills git's whole process group.
    from ..github_identity import github_git_environment

    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=github_git_environment(),
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), GIT_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        raise RuntimeError(f"git {args[0]} ran past {GIT_TIMEOUT_S:.0f} s") from None
    text = out.decode(errors="replace").strip()
    if process.returncode and check:
        raise RuntimeError(text[-300:])
    return process.returncode or 0, text


def retest_path(repo: WorkControllerRepository, issue: str) -> Path:
    """The Work's own retest checkout, named by a hash of its whole issue (``owner/repo#n``):
    two Works never share one, whatever characters their repository names hold."""
    digest = hashlib.sha256(issue.lower().encode()).hexdigest()[:16]
    name = f"retest-{issue.partition('#')[2]}-{digest}"
    return Path(repo.checkout).expanduser() / ".worktrees" / name


async def prepare_retest_checkout(
    repo: WorkControllerRepository, issue: str, pull: str, head: str
) -> Path:
    """The Work's retest checkout (``retest_path``) detached at exactly ``head``, fetched
    from the pull request, with every untracked and ignored file removed when it moves to
    a new head (#5825). Reused across retests; removed when the Work completes."""
    root = Path(repo.checkout).expanduser()
    path = retest_path(repo, issue)
    await _git(root, "fetch", "origin", f"pull/{pull.partition('#')[2]}/head")
    if path.is_dir():
        _code, current = await _git(path, "rev-parse", "HEAD", check=False)
        if current != head:
            await _git(path, "checkout", "--detach", "--force", head)
            # Stops wrong code: nothing a test of an earlier head generated is seen by this
            # one. Prepared once per head, so tests of the same head never clean each other.
            await _git(path, "clean", "-ffdx")
    else:
        # A registration whose folder is gone (removed by hand, a crash) would refuse the add.
        await _git(root, "worktree", "prune", "--expire", "now")
        await _git(root, "worktree", "add", "--detach", str(path), head)
    _code, found = await _git(path, "rev-parse", "HEAD")
    if found != head:
        raise RuntimeError(f"the retest checkout is at {found[:12]}, not {head[:12]}")
    return path


async def remove_retest_checkout(repo: WorkControllerRepository, issue: str) -> None:
    root = Path(repo.checkout).expanduser()
    path = retest_path(repo, issue)
    if path.is_dir():
        await _git(root, "worktree", "remove", "--force", str(path))


def agent_brief(
    issue: str,
    repo: WorkControllerRepository,
    into: WorkControllerRepository | None = None,
    *,
    branch: str = "",
    asked: str = "",
) -> str:
    """The Work agent's first message: the issue and the Controller's three commands. ``into``
    is the repository its pull request goes into by default, when not ``repo`` (#5827).

    New work's early agent (#5868) starts before its issue exists: ``issue`` is then empty,
    ``asked`` is the issue's body and ``branch`` its own branch."""
    into = into or repo
    api = "$AGENTDECK_URL/api/sessions/<your session key>"
    branch = branch or p.work_branch(issue, repo)
    if issue:
        opening = f"""You are the Work agent for {issue}. Read the issue and its comments with \
`gh`, then do what it asks"""
        refs = issue
    else:
        opening = f"""You are the Work agent for a new Work in {repo.repository}. Its GitHub \
issue is being filed right now; the deck sends you its number in a message once it exists, and \
your pull request and Ready are accepted from then on. What was asked, as the issue will say:

{asked.strip()}

Do what it asks"""
        refs = "<the issue the deck names>"
    return f"""{opening} in this checkout, on branch {branch}, committing as you go. The deck's \
Work Controller runs the rest; talk to it with these calls (your session key is the \
`session_key` that `~/agentdeck/.venv/bin/agentdeck bookkeep` prints):

1. Open the pull request once your branch is pushed:
   `POST {api}/work/pull-requests` with `{{"head": "<branch>", "title": "...", \
"body": "Refs {refs}"}}`. It is created ready for review into \
`{into.repository}`'s `{into.base}` and joined to \
this Work. If the answer is lost, send it again: the deck finds it from your branch first. \
A Work may have several pull requests. For one in another repository the deck manages, add \
`"repository": "<owner/repo>"`; it targets that repository's base. To join one that exists, \
send `{{"attach": "<owner/repo#n>"}}`. Once the Work has completed, a new pull request \
waits until its issue is reopened.
2. When the pull request is finished, report Ready: `POST {api}/pre-review-done` with \
`{{"pulls": {{"<owner/repo#n>": {{"head": "<full sha>"}}}}, "attestation": "<what you \
checked>"}}`. A review starts by itself. Findings come to this chat: fix or justify each, \
push, and report Ready again, saying in the attestation how you handled each. Reporting \
Ready twice is harmless; the latest one counts. Name every open pull request of the Work \
in one Ready.
3. For another review after your first Ready, `POST {api}/review-request` with \
`{{"command_id": "<a new id>", "pulls": ["<owner/repo#n>"], "note": "<why>"}}`; it replaces \
the review that is open. You get one extra review per Work; for a third, ask the owner on \
the issue first. If a review has given no verdict after about 30 minutes, ask for a new one \
the same way; that does not count as your extra review.

Fix each finding or say in your Ready why you leave it, and take serious security, data-loss \
or correctness findings to the owner on the issue. A small safe fix after a pass is fine if \
your Ready says why it needs no new review. End your turn while you wait: the deck wakes you \
only for something you need to act on (findings, a failed check, a refused merge, a review \
that could not start) and for messages from people or other Works, so you need no wake-on \
and no polling.

The deck merges when the latest Ready, the review, the required checks \
({", ".join(into.required_checks) or "none"}) and the required tests \
({", ".join(t.name for t in into.tests) or "none"}) all hold, and closes the issue; with \
neither checks nor tests configured it does not merge, unless the repository is set to \
review only: there the review and the owner's Merge press are enough. Never merge yourself. \
The deck runs the tests itself after each Ready, in this checkout, so have it at the pushed \
head before you report Ready. To rerun a failed or flaky test, report Ready again: tests \
that passed on that head are not run again.
"""
