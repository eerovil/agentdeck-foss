"""The Work Controller's rules (#5822): one Work's facts in, what to do and why out.

Pure: no database, GitHub or clock. The same answer feeds the Controller's dispatch, the
Work's status read and the command checks, so a blocker shown to a person and the action
held back are never two separate judgements.

An *intent* names one outside action the Work needs done once, and is its ``work_actions``
row's id: unsettled with phase ``new`` (nothing sent yet, so sending is safe), unsettled with
phase ``sent`` (it may have landed), or settled ``done`` / ``failed``. Something done again
gets a new name, never a numbered retry: a merge carries the Ready it was released under, so
a new Ready retries a refused merge (#5842).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from ..config import WorkControllerRepository
from ..epic_branch import epic_number
from ..work_resolution import MAX_LIVE_NOTE

#: The provider the deck's reviewer runs on; a Work agent runs on its project's account.
SUPPORTED_PROVIDER = "claude_code"
#: The owner's blockers that have their own control on the Work page (``view``, #5826).
NEEDS_PRESS = "needs Merge press"
#: Statuses of a Work whose every gate is met: the deck goes on to the merge alone.
RELEASING = frozenset(
    {"taking the release slot", "waiting to release", "releasing", "updating", "merging"}
)
#: What the agent asked of the owner before it can check the merge live (``needs_action``).
LIVE_ACTION = "action needed before live check"
#: Verdicts that need the agent's attention before a release.
ACTIONABLE = frozenset({"changes-needed", "minor"})
VERDICTS = frozenset({"pass", *ACTIONABLE})
#: Conclusions a required check passes with; GitHub's branch protection counts the same.
CHECK_PASSING = frozenset({"success", "neutral", "skipped"})
#: How long after its Ready a required check may have no report at all before the agent is told
#: (owner, 2026-12-26, #6332). The slowest first report of 618 heads came after 1.2 minutes.
CHECK_START_S = 180.0


def work_id_of(issue: str) -> str:
    return f"github_issue:{issue.lower()}"


def issue_of(work_id: str) -> str:
    return work_id.removeprefix("github_issue:")


def start_intent(work_id: str) -> str:
    return f"wc-start:{work_id}"


def first_review_intent(work_id: str, pull: str) -> str:
    return f"wc-review:{work_id}:first:{pull}"


def ask_prefix(work_id: str) -> str:
    return f"wc-review:{work_id}:ask:"


def ask_review_intent(work_id: str, command_id: str, pull: str) -> str:
    # One intent per pull request: an ask naming two gets two reviews, never a shared one.
    return f"{ask_prefix(work_id)}{command_id}:{pull}"


def design_prefix(work_id: str) -> str:
    return f"wc-review:{work_id}:design:"


def design_intent(work_id: str, command_id: str) -> str:
    """One ask for the review of the Work's ``**Design:**`` comment (#5943). A newer ask
    replaces one with no revised design yet; once one came, no other is taken."""
    return f"{design_prefix(work_id)}{command_id}"


def is_design(attempt: str) -> bool:
    return attempt.startswith("wc-review:") and ":design:" in attempt


def test_prefix(work_id: str, pull: str, test: str, head: str) -> str:
    return f"wc-test:{work_id}:{pull}:{test}:{head}:"


def test_intent(work_id: str, pull: str, test: str, head: str, ready_seq: int) -> str:
    """One run of a configured test on one head; a new Ready reruns a failed one (#5824)."""
    return f"{test_prefix(work_id, pull, test, head)}r{ready_seq}"


def merge_prefix(pull: str) -> str:
    return f"wc-merge:{pull}@"


def merge_intent(pull: str, head: str, target: str, ready_seq: int) -> str:
    # The Ready's sequence is in the name: a new Ready retries a refused merge (#5842).
    return f"{merge_prefix(pull)}{head}>{target}:r{ready_seq}"


def update_intent(work_id: str, pull: str, head: str, ready_seq: int) -> str:
    """The deck's one base update of ``head`` under one Ready (#5825): its evidence counts
    only for that Ready, pull request and head, never for another release."""
    return f"wc-update:{work_id}:{pull}:{head}:r{ready_seq}"


#: The blocker of a Work waiting for a release slot; its subject is the slot's name (#6376).
SLOT_TAKEN = "release slot taken"
#: The cause of a start that waits for another issue to close; that close finds it (#6578).
BLOCKED_BY = "blocked by"


def slot_name(pull: str, target: str) -> str:
    """The release slot of a repository and target branch: one release at a time (#5825)."""
    return f"release:{pull.partition('#')[0].lower()}:{target}"


#: How long an accepted update may take to show its new head before the slot is freed:
#: ``work_release``'s update grace, counted from the send on ordinary passes (#5825).
UPDATE_GRACE_S = 600.0
#: How long the code review waits for a design reviewer that does not answer (#5943).
DESIGN_WAIT_S = 2700.0
#: How long a sent review may have no chat before the core is asked whether its start was lost
#: (#6917): longer than the web's call (90 s) and the core's limit for a waiting start (180 s).
LOST_START_S = 300.0
#: GitHub's compare of the target with the head: up to date, or missing target commits.
UP_TO_DATE = frozenset({"identical", "ahead"})
OUT_OF_DATE = frozenset({"behind", "diverged"})


def close_intent(work_id: str, completed_seq: int) -> str:
    return f"wc-close:{work_id}:{completed_seq}"


def delivery_intent(work_id: str, kind: str, source: str) -> str:
    return f"wc-msg:{work_id}:{kind}:{source}"


def comment_intent(work_id: str, comment_id: int | str) -> str:
    return delivery_intent(work_id, "comment", str(comment_id))


def work_name(issue: str, repo: WorkControllerRepository | None = None) -> str:
    """The Work's folder name, ``issue-<n>``; an issue-only repository's adds its own name,
    ``issue-<n>-<name>``, as the poller did (#1087, #5827)."""
    name = f"issue-{issue.partition('#')[2]}"
    if repo is not None and repo.workspace:
        name += "-" + repo.repository.rpartition("/")[2].lower()
    return name


def work_branch(issue: str, repo: WorkControllerRepository | None = None) -> str:
    """The Work's own branch, named from its issue before anything is created (#5838)."""
    return "agent/" + work_name(issue, repo)


def attempt_of_token(token: str) -> str:
    """The intent a session token belongs to: a review's token is ``<intent>.<32 hex>``
    (#5838), a start's is its intent."""
    head, dot, tail = token.rpartition(".")
    if dot and len(tail) == 32 and all(c in "0123456789abcdef" for c in tail):
        return head
    return token


def press_intent(work_id: str, ready_seq: int) -> str:
    """The owner's Merge press, for the Ready it was made under: new code needs a new press."""
    return f"wc-press:{work_id}:r{ready_seq}"


def live_check_prefix(work_id: str) -> str:
    return delivery_intent(work_id, "live-check", "")


def live_check_intent(work_id: str, merges: Mapping[str, str]) -> str:
    """The live-check request for one set of merges: a later merge asks again (#5825)."""
    key = ",".join(f"{pull}={sha}" for pull, sha in sorted(merges.items()))
    return live_check_prefix(work_id) + hashlib.sha256(key.encode()).hexdigest()[:12]


def reopen_intent(work_id: str, completed_seq: int) -> str:
    return f"wc-msg:{work_id}:reopened:{completed_seq}"


def unsupported(repo: WorkControllerRepository) -> str:
    """The first setting A cannot meet: such a Work is blocked, never released as if met."""
    if repo.merge_method not in ("merge", "squash", "rebase"):
        return f"merge method {repo.merge_method!r} is not one A knows"
    return "" if repo.checkout else "no checkout is configured for this repository"


#: Live-check results that let the Work complete; ``work_resolution.LIVE_RESULTS`` names all.
# ``needs_person`` is a result of before #6257, no longer taken: it stopped the Work for a try.
LIVE_PASSED = frozenset({"verified", "nothing_to_check", "needs_person"})
#: Blockers ``_tell_agent`` never sends. The live-check ones have their own message. "needs
#: Ready" follows the agent's own push or new pull request, which it reports Ready on anyway,
#: or findings, told on their own: all 32 sent before #5952 were followed by that Ready, most
#: within seconds, and drew repeat Readies. The Work page still shows it (owner, #5952).
#: Draft may be deliberate. Show it without asking the agent to undo it (#5982).
NO_BLOCKER_MESSAGE = frozenset(
    {"live check pending", "live check failed", "waiting to check live", "needs Ready", "draft"}
)


# --- facts -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Attempt:
    action_id: str
    outcome: str | None  # None while unsettled, else "done" or "failed"
    phase: str = "new"  # unsettled only: "new" (nothing sent) or "sent" (may have landed)
    result: Mapping = field(default_factory=dict)

    @property
    def reason(self) -> str:
        return str(self.result.get("reason") or "")


@dataclass(frozen=True)
class PullFact:
    """GitHub's answer for one pull request; ``state`` is ``OPEN``, ``CLOSED`` or ``MERGED``."""

    pull: str
    state: str
    draft: bool
    head: str
    base: str
    merge_sha: str = ""
    base_sha: str = ""


@dataclass(frozen=True)
class Link:
    """An active association of a pull request with the Work, and the target it was made for."""

    pull: str
    target: str


@dataclass(frozen=True)
class Ready:
    seq: int
    session_key: str
    #: ``pull -> (head, target)`` as verified when the Ready was stored.
    pulls: Mapping[str, tuple[str, str]]
    membership_seq: int
    #: The review answers its agent could know of: findings sent to its chat, and every pass
    #: stored before it (#6887).
    considered: frozenset[str]
    bases: Mapping[str, str] = field(default_factory=dict)
    #: When it was stored, on the pass's clock (#6332).
    at: float = 0.0


@dataclass(frozen=True)
class ReviewResult:
    """A reviewer's verdict, kept on its review's own row (#5842). A review with no verdict
    is asked for again by the agent (its brief says when); code looks only for a start that
    was lost before any chat existed (``_take_back_lost``)."""

    attempt_id: str
    pull: str
    head: str
    verdict: str
    body: str = ""


@dataclass(frozen=True)
class LifecycleEvent:
    seq: int
    event: str  # started | completed | reopened
    detail: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    work_id: str
    #: The repository's settings; ``None`` when the Controller does not manage it.
    repo: WorkControllerRepository | None
    #: ``open``/``closed``; ``None`` when it could not be read.
    issue_state: str | None = None
    issue_labels: frozenset[str] | None = None
    question_sync: bool = False
    has_mirrors: bool = False
    #: Its questions are copied to the issue: the repository allows it and staff filed the
    #: issue on the board (#7050).
    copy_questions: bool = False
    #: The issue's first assignee (``""`` for nobody) and whether that makes it this deck's
    #: under today's rule (``work_claims``); ``None`` when it could not be read.
    issue_assignee: str = ""
    issue_ours: bool | None = True
    #: Every managed repository by lower-case name: a Work's pull requests may be in any (§5).
    repos: Mapping[str, WorkControllerRepository] = field(default_factory=dict)
    #: ``(issue, state)`` of each issue this one is blocked by; ``None`` when unreadable.
    dependencies: tuple[tuple[str, str], ...] | None = ()
    lifecycle: tuple[LifecycleEvent, ...] = ()
    links: tuple[Link, ...] = ()
    membership_seq: int = 0
    #: ``None`` for a pull request GitHub could not be read for.
    pulls: Mapping[str, PullFact | None] = field(default_factory=dict)
    #: ``pull -> {check name: conclusion}`` for the pull request's current head; ``None``
    #: when unreadable. A conclusion is GitHub's, lower-cased; a running check is ``pending``.
    checks: Mapping[str, Mapping[str, str] | None] = field(default_factory=dict)
    ready: Ready | None = None
    #: ``intent -> attempt`` in the order they were reserved.
    attempts: Mapping[str, Attempt] = field(default_factory=dict)
    #: ``intent -> session key`` for every start or review whose token is bound.
    bound: Mapping[str, str] = field(default_factory=dict)
    #: ``job id -> {"final", "proven", "state", "note", "uncredited"}`` for open runs
    #: (#5824); a job absent here could not be read and is waited on.
    jobs: Mapping[str, Mapping] = field(default_factory=dict)
    #: ``(request intent, result, note)``: the agent's live check recorded after the newest
    #: live-check request was delivered; ``None`` when none is (#5825).
    live_check: tuple[str, str, str] | None = None
    #: The issue is closed, and was closed after that request was delivered (#6109).
    closed_since_ask: bool = False
    #: The ids of the conversations connected to this Work, the oldest first (#6515).
    conversations: tuple[str, ...] = ()
    #: The pass's clock, for the update grace (#5825).
    now: float = 0.0
    #: ``slot name -> holding Work`` for each unexpired release slot this Work may use or
    #: holds; a free slot is absent.
    slots: Mapping[str, str] = field(default_factory=dict)
    #: ``pull -> (GitHub's compare status, the target commit it compared)`` for the pull
    #: request being released; ``None`` when unreadable, absent when not read.
    compare: Mapping[str, tuple[str, str] | None] = field(default_factory=dict)
    #: ``commit -> its parents`` for a head that moved after the deck's update; ``None``
    #: when unreadable.
    parents: Mapping[str, tuple[str, ...] | None] = field(default_factory=dict)
    #: The epic of the Work's newest completion and the epic Work's lifecycle; ``None`` when
    #: the completion names none (#5910).
    epic: tuple[str, tuple[LifecycleEvent, ...]] | None = None

    @property
    def issue(self) -> str:
        return issue_of(self.work_id)

    @property
    def state(self) -> str:
        """``new``, ``started`` or ``completed``: the newest lifecycle event. A reopened Work
        runs as a started one, in the same chat (§2)."""
        if not self.lifecycle:
            return "new"
        event = self.lifecycle[-1].event
        return "started" if event == "reopened" else event

    def repo_of(self, pull: str) -> WorkControllerRepository | None:
        """The managed repository a pull request of the Work is in; ``None`` when unmanaged."""
        repository = pull.partition("#")[0].lower()
        if self.repo is not None and repository == self.repo.repository.lower():
            return self.repo
        return self.repos.get(repository)

    @property
    def main_session(self) -> str:
        started = next((e for e in self.lifecycle if e.event == "started"), None)
        return str(started.detail.get("session_key") or "") if started else ""

    @property
    def results(self) -> tuple[ReviewResult, ...]:
        return tuple(
            ReviewResult(
                a.action_id,
                str(a.result.get("pull") or ""),
                str(a.result.get("head") or ""),
                str(a.result["verdict"]),
                str(a.result.get("findings") or ""),
            )
            for a in self.attempts.values()
            if a.result.get("verdict")
        )


# --- the answer --------------------------------------------------------------------------


@dataclass(frozen=True)
class Blocker:
    cause: str
    subject: str
    party: str  # who acts next: agent, owner or deck
    next_step: str


@dataclass(frozen=True)
class StartAgent:
    attempt_id: str


@dataclass(frozen=True)
class Settle:
    """Record what an attempt evidently did (the issue reads closed)."""

    attempt_id: str
    outcome: str
    result: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class SyncQuestions:
    """[Help] Mirror the chat's current choice box while the issue is readable."""


@dataclass(frozen=True)
class RecordStarted:
    attempt_id: str
    session_key: str


@dataclass(frozen=True)
class RequestReview:
    attempt_id: str
    pull: str
    head: str
    note: str = ""


@dataclass(frozen=True)
class TakeBackLost:
    """Send a review's start again if it was lost on the way to the agents (#6917)."""

    attempt_id: str


@dataclass(frozen=True)
class StartDesignReview:
    """Start the design reviewer of one ask (#5943): Astra on Codex when the deck says so."""

    attempt_id: str
    comment: str  # the ``**Design:**`` comment's URL


@dataclass(frozen=True)
class RunTest:
    """Submit one configured test of a pull request's head to the job queue (#5824)."""

    attempt_id: str
    pull: str
    head: str
    test: str
    #: A head the deck's own update made: tested in a clean checkout of it, never in the
    #: agent's (#5825).
    retest: bool = False


@dataclass(frozen=True)
class Deliver:
    attempt_id: str
    text: str
    #: Another Work whose main chat gets the message (an epic, #5910); ``""`` for this one.
    to_work: str = ""


@dataclass(frozen=True)
class MergePR:
    attempt_id: str
    pull: str
    head: str
    target: str
    #: The release slot the send must still hold (#5825).
    slot: str = ""


@dataclass(frozen=True)
class HoldSlot:
    """Take or renew a release slot for this pass (#5825)."""

    name: str


@dataclass(frozen=True)
class FreeSlot:
    name: str


@dataclass(frozen=True)
class UpdateBranch:
    """Update the pull request with its target, pinned to ``head`` (#5825)."""

    attempt_id: str
    pull: str
    head: str
    target: str
    target_sha: str
    slot: str


@dataclass(frozen=True)
class CarryReady:
    """The update's new head is proven: carry the Ready and its press over to it (#5825)."""

    attempt_id: str
    pull: str
    head: str
    new_head: str
    ready_seq: int


@dataclass(frozen=True)
class Complete:
    membership_seq: int
    merges: Mapping[str, str]  # pull -> merge SHA


@dataclass(frozen=True)
class CloseIssue:
    attempt_id: str
    issue: str


@dataclass(frozen=True)
class Reopen:
    """The issue reads open after the deck closed it: the Work continues (§2)."""

    completed_seq: int
    membership_seq: int


@dataclass(frozen=True)
class Decision:
    status: str
    actions: tuple = ()
    blockers: tuple[Blocker, ...] = ()
    early_merge: bool = False
    #: The merge needs the owner's press and has none yet, whatever else it waits for (#6438).
    press_left: bool = False
    #: When a wait this decision rests on runs out, the earliest of them, always ahead of the
    #: snapshot's ``now`` (#6887). The runner's loop passes over the Work again then.
    again_at: float | None = None


# --- deciding ----------------------------------------------------------------------------


@dataclass
class _Answer:
    actions: list = field(default_factory=list)
    blockers: list[Blocker] = field(default_factory=list)
    early_merge: bool = False
    press_left: bool = False
    now: float = 0.0
    again_at: float | None = None

    def passed(self, at: float) -> bool:
        """[Help] Whether ``at`` is here. Every wait asks this way, so one that is not over
        is looked at again when it is, not at the next scan (#6887)."""
        if self.now >= at:
            return True
        self.again_at = at if self.again_at is None else min(self.again_at, at)
        return False

    def block(self, cause: str, subject: str, party: str, next_step: str) -> None:
        self.blockers.append(Blocker(cause, subject, party, next_step))


def decide(s: Snapshot) -> Decision:
    """What the Work needs now. Independent actions are all returned; only the merge waits
    for every gate."""
    decision = _progress(s)
    # A background mirror must not turn a blocked Work into a working one.
    if (
        s.repo
        and s.main_session
        and s.question_sync
        and s.issue_labels is not None
        # Off for this Work, only copies already posted are tidied away (#5989).
        and (s.has_mirrors or (s.copy_questions and s.issue_ours and s.state != "completed"))
    ):
        return replace(decision, actions=(*decision.actions, SyncQuestions()))
    return decision


def _progress(s: Snapshot) -> Decision:
    if s.repo is None:
        return Decision("not managed")
    answer = _Answer(now=s.now)
    why = unsupported(s.repo)
    if why:
        answer.block("unsupported policy", s.repo.repository, "owner", why)
        return _done(answer, "blocked")
    if s.state == "completed":
        _comments(s, answer)
        _warn_merged_outside(s, answer)
        _slots(s, answer, None)
        return _completed(s, answer)
    if s.state == "new":
        trying = _start(s, answer)
        made = _done(answer, "waiting to start")
        return replace(made, status="starting") if trying else made
    _deliveries(s, answer)
    _comments(s, answer)
    _warn_merged_outside(s, answer)
    if not _design(s, answer):
        _reviews(s, answer)
    status = _release(s, answer)
    _tell_agent(s, answer)
    return _done(answer, status)


def _done(answer: _Answer, status: str) -> Decision:
    if answer.blockers and status != "completed" and not answer.actions:
        status = "blocked"
    return Decision(
        status,
        tuple(answer.actions),
        tuple(answer.blockers),
        answer.early_merge,
        answer.press_left,
        answer.again_at,
    )


def after_ready(d: Decision) -> str:
    """[Help] What the Work waits for after a Ready, for the call's answer: agents told the
    owner that a second review was coming while the Work waited for the press (#6438)."""
    waits, review = [], False
    for b in d.blockers:
        if b.cause == "review pending":
            review = True
            waits.append(f"the review of {b.subject}")
        elif b.cause not in (NEEDS_PRESS, "message not delivered"):
            who = {"agent": "you: ", "owner": "the owner: "}.get(b.party, "")
            waits.append(f"{who}{b.cause} ({b.subject})" + (f", {b.next_step}" * bool(b.next_step)))
    said = [] if review else ["No new review starts by itself."]
    if waits:
        said.append(f"The Work now waits for {'; '.join(waits)}.")
        if d.press_left:
            said.append("After that it waits for the owner's Merge press.")
    elif d.press_left:
        said.append(
            "The Work now waits for the owner's Merge press: tell the owner it is their turn."
        )
    elif d.status in RELEASING:
        said.append("Nothing is left to wait for: the deck merges it by itself.")
    return " ".join(said)


def eligibility(s: Snapshot) -> list[Blocker]:
    """Why the Work may not start now; empty when it may. Unknown blocks."""
    out: list[Blocker] = []
    labels = set(s.repo.labels) if s.repo else set()
    label = s.repo.label if s.repo else ""
    if s.issue_state is None or s.issue_labels is None:
        out.append(Blocker("issue unreadable", s.issue, "deck", "read again on the next scan"))
    elif s.issue_state != "open":
        out.append(Blocker("issue closed", s.issue, "owner", "reopen the issue"))
    elif not labels & set(s.issue_labels):
        out.append(Blocker("not labelled", s.issue, "owner", f"add the {label!r} label"))
    elif s.issue_ours is None:
        # Helps the agent: today's assignee rule (#3731) decides the start; unknown waits.
        out.append(Blocker("assignee unreadable", s.issue, "deck", "read again later"))
    elif not s.issue_ours:
        # Read only: the deck never assigns or claims an issue (owner, 2026-12-19).
        why = f"assigned to {s.issue_assignee or 'nobody'}, not this deck's person; reassign it"
        out.append(Blocker("assigned elsewhere", s.issue, "owner", why))
    # Dependencies gate the start only (owner, 2026-12-18).
    if s.dependencies is None:
        out.append(Blocker("dependencies unreadable", s.work_id, "deck", "read again later"))
    else:
        for dependency, state in s.dependencies:
            if state != "closed":
                out.append(Blocker(BLOCKED_BY, dependency, "owner", f"finish {dependency} first"))
    return out


#: The start was refused, and surely no agent runs: the owner may have it tried again (#6887).
START_FAILED = "start failed"


def _start(s: Snapshot, answer: _Answer) -> bool:
    """Whether the start goes on: now, or once its wait after a refusal is over."""
    intent = start_intent(s.work_id)
    found = s.attempts.get(intent)
    bound = s.bound.get(intent)
    if bound:
        answer.actions.append(RecordStarted(intent, bound))
        return True
    if found is None or (found.outcome is None and found.phase == "new"):
        # Nothing was sent, so sending is safe; one refused before the send says why.
        blockers = eligibility(s)
        answer.blockers.extend(blockers)
        if found is not None and found.result.get("waits"):
            # Helps the owner (#5928): no account has room, so the start waits for one.
            answer.block("no account has room", s.work_id, "deck", str(found.result["waits"]))
        elif found is not None and found.reason:
            party = str(found.result.get("party") or "owner")
            why = f"{found.reason}; the deck tries it again"
            answer.block("start refused", s.work_id, party, why)
        if not blockers and _due(found, answer):
            answer.actions.append(StartAgent(intent))
        return not blockers
    if found.outcome == "failed":
        why = (
            f"{found.reason or 'the runtime refused it'}. Try the start again, or start a chat"
            f" yourself and have it name {s.issue} as `work_id` when it opens its pull request"
        )
        answer.block(START_FAILED, s.work_id, "owner", why)
    else:
        # Sent and not bound: the runtime may have it. Never sent again; a person checks.
        answer.block(
            "start outcome unknown",
            intent,
            "owner",
            "the agent may be starting; if no chat appears, check the runtime by hand",
        )
    return False


def _due(found: Attempt | None, answer: _Answer) -> bool:
    """Whether an unsent attempt may be tried now: one refused for now waits (#6368)."""
    return answer.passed(float((found.result.get("retry_at") if found else 0) or 0))


def _outstanding(s: Snapshot) -> list[Link]:
    """Active links whose pull request is not merged."""
    return [
        link
        for link in s.links
        if (fact := s.pulls.get(link.pull)) is None or fact.state != "MERGED"
    ]


def _ready_heads(s: Snapshot, unknown: frozenset[str] = frozenset()) -> tuple[bool, str]:
    """Whether the latest Ready still counts, and why not. Only the latest ever counts.
    Pull requests in ``unknown`` (unread, or an update not proven yet) are left out, so a
    mismatch is reported only from facts actually read (#5825, amendment 1 point 6)."""
    ready = s.ready
    if ready is None:
        return False, "no Ready yet"
    if ready.membership_seq != s.membership_seq:
        return False, "the Work's pull requests changed after the last Ready"
    wanted = {}
    for link in _outstanding(s):
        if link.pull in unknown:
            continue
        fact = s.pulls.get(link.pull)
        if fact is None:
            return False, f"{link.pull} could not be read"
        wanted[link.pull] = (fact.head, fact.base)
    covered = {pull: tuple(v) for pull, v in ready.pulls.items() if pull in wanted}
    if covered != wanted:
        return False, "a pull request's head or target moved after the last Ready"
    return True, ""


def ready_covers(s: Snapshot, unknown: frozenset[str] = frozenset()) -> tuple[bool, str]:
    ok, why = _ready_heads(s, unknown)
    if not ok or not s.ready:
        return ok, why
    if any(r.verdict in ACTIONABLE and r.attempt_id not in s.ready.considered for r in s.results):
        return False, "review findings arrived after the last Ready"
    return True, ""


def _review_intents(s: Snapshot) -> list[tuple[str, str]]:
    """``(intent, pull)`` of the review each outstanding pull request waits on now: its
    newest. The first review starts once a Ready named the pull request; a newer ask
    replaces it, finished or not (#5838)."""
    if s.ready is None:
        return []
    asks = [a for i, a in s.attempts.items() if i.startswith(ask_prefix(s.work_id))]
    out = []
    for link in _outstanding(s):
        if link.pull in s.ready.pulls:
            intent = first_review_intent(s.work_id, link.pull)
            for ask in asks:
                if ask.result.get("pull") == link.pull:
                    intent = ask.action_id
            out.append((intent, link.pull))
    return out


def _older_passes(s: Snapshot, unknown: set[str]) -> list[Blocker]:
    """Stops wrong code (#6887): a pass that came after the Ready, for another commit than the
    Ready names, let unreviewed code merge (4 of 1,097 merges). A Ready given after the pass
    counts on the agent's word. The deck's own updates of the reviewed commit are the same code."""
    out = []
    for intent, pull in _review_intents(s):
        found = s.attempts.get(intent)
        if pull in unknown or found is None or found.result.get("verdict") != "pass":
            continue
        read, named = str(found.result.get("head") or ""), s.ready.pulls[pull][0]
        if intent in s.ready.considered or named in _with_updates(s, pull, read):
            continue
        why = (
            f"the review passed {read[:12]}, but your Ready came before it and names"
            f" {named[:12]}. If only a small fix came after {read[:12]}, report Ready again and"
            " say why it needs no new review; otherwise ask for one with review-request"
        )
        out.append(Blocker("pass is for an older commit", pull, "agent", why))
    return out


def _with_updates(s: Snapshot, pull: str, head: str) -> set[str]:
    """``head`` and every head the deck's own proven updates made from it."""
    made = {
        i.split(":")[-2]: str(a.result["carried_to"])
        for i, a in s.attempts.items()
        if i.startswith(f"wc-update:{s.work_id}:{pull}:") and a.result.get("carried_to")
    }
    heads = {head}
    while (head := made.get(head, "")) and head not in heads:
        heads.add(head)
    return heads


def _take_back_lost(s: Snapshot, answer: _Answer, found: Attempt) -> None:
    """[Help] A review sent a while ago that no chat holds: its start may have been lost with a
    closing web worker, and then its Work waited forever (#6917). The store has the proof."""
    if found.outcome is None and found.phase == "sent" and found.action_id not in s.bound:
        if answer.passed(float(found.result.get("sent_at") or 0) + LOST_START_S):
            answer.actions.append(TakeBackLost(found.action_id))


def _reviews(s: Snapshot, answer: _Answer) -> None:
    """Start each review not sent yet, on the head it reads now (#5842)."""
    for intent, pull in _review_intents(s):
        found = s.attempts.get(intent)
        if found is not None and (found.outcome is not None or found.phase == "sent"):
            _take_back_lost(s, answer, found)
            continue  # a verdict, a refusal or a running review
        fact = s.pulls.get(pull)
        # A draft waits without starting a review.
        ready = fact is not None and fact.state == "OPEN" and not fact.draft and fact.head
        if ready and _due(found, answer):
            note = str(found.result.get("note") or "") if found else ""
            answer.actions.append(RequestReview(intent, pull, fact.head, note))


def _design(s: Snapshot, answer: _Answer) -> bool:
    """The design review the agent asked for (#5943, owner's choice): its reviewer starts
    once, its revised design reaches the agent once, and the code review waits for it.
    Returns whether the code review waits. A Work that asked for none waits for nothing."""
    asks = [a for i, a in s.attempts.items() if i.startswith(design_prefix(s.work_id))]
    if not asks:
        return False
    revised = next((a for a in asks if a.result.get("revised")), None)
    if revised is not None:
        _send(
            s,
            answer,
            delivery_intent(s.work_id, "revised-design", revised.action_id),
            f"The design reviewer posted the revised design of {s.issue} on the issue. Use what"
            " helps; the code review reads it too.\n\n"
            f"{revised.result['revised']}",
        )
        return False
    newest = asks[-1]
    if newest.outcome == "failed":
        # Helps the agent: the code review does not wait for a reviewer that never ran.
        _send(
            s,
            answer,
            delivery_intent(s.work_id, "design-refused", newest.action_id),
            f"The design review of {s.issue} could not start: {newest.reason or 'refused'}."
            " Go on with your own design.",
        )
        return False
    if newest.outcome is None and newest.phase == "new" and _due(newest, answer):
        answer.actions.append(StartDesignReview(newest.action_id, str(newest.result["comment"])))
    asked = newest.result.get("asked_at")
    if asked is not None and answer.passed(float(asked) + DESIGN_WAIT_S):
        # Helps the agent: a reviewer that never answers holds no Work, and the agent need
        # not keep time to ask again. A revised design that comes later still reaches it.
        _send(
            s,
            answer,
            delivery_intent(s.work_id, "design-late", newest.action_id),
            f"The design reviewer of {s.issue} posted no revised design within"
            f" {DESIGN_WAIT_S / 60:.0f} minutes. Go on with your own design; the code review"
            " no longer waits for it.",
        )
        return False
    _take_back_lost(s, answer, newest)
    answer.block(
        "design review pending",
        newest.action_id,
        "reviewer",
        "the code review starts once the design reviewer posts its **Revised design:** on the"
        f" issue, or after {DESIGN_WAIT_S / 60:.0f} minutes without one",
    )
    return True


#: The one message each Work imported at the cutover gets (#5827).
CUTOVER_KIND = "cutover"
CUTOVER_TEXT = (
    "AgentDeck now runs {issue} with its Work Controller. Your chat and pull requests stay"
    " in the Work ({pulls}); nothing else carries over: no earlier Ready, approval, merge"
    " queue place or hold. When your pull requests are finished, report Ready again with the"
    " call below; the review, tests and merge follow from there. The calls a Work agent uses"
    " from now on (your session key is the `session_key` that"
    " `~/agentdeck/.venv/bin/agentdeck bookkeep` prints):\n\n{brief}"
)


def _cutover(s: Snapshot, answer: _Answer) -> None:
    """Stops doing something twice: a Work imported at the cutover is asked once, by a fixed
    id, to give Ready again, since no earlier Ready moved (#5827). Not once it has."""
    started = next((e for e in s.lifecycle if e.event == "started"), None)
    if started is None or not started.detail.get("migrated") or s.repo is None:
        return
    intent = delivery_intent(s.work_id, CUTOVER_KIND, "ready")
    if s.ready is not None and intent not in s.attempts:
        return
    facts = [s.pulls.get(link.pull) for link in s.links]
    if intent not in s.attempts and (
        None in facts or (facts and all(f.state == "MERGED" for f in facts))
    ):
        # Helps the agent: with every pull merged there is no Ready to give, and the
        # live-check request says what is left; an unread pull waits for the next pass.
        return
    pulls = ", ".join(link.pull for link in s.links) or "none yet"
    _send(s, answer, intent, CUTOVER_TEXT.format(issue=s.issue, pulls=pulls, brief=_brief(s)))


JOINED_TEXT = (
    "This chat is now the main chat of {issue}: its own start was refused, and you named it."
    " The deck sends its messages here. The calls a Work agent uses (your session key is the"
    " `session_key` that `~/agentdeck/.venv/bin/agentdeck bookkeep` prints):\n\n{brief}"
)


def _joined(s: Snapshot, answer: _Answer) -> None:
    """[Help] A chat started by hand that joined its Work gets the agent's brief once (#6887)."""
    started = next((e for e in s.lifecycle if e.event == "started"), None)
    if started is None or not started.detail.get("joined"):
        return
    text = JOINED_TEXT.format(issue=s.issue, brief=_brief(s))
    _send(s, answer, delivery_intent(s.work_id, "joined", "brief"), text)


def _brief(s: Snapshot) -> str:
    """The first message without its first-start paragraph."""
    from .first_message import first_message

    return first_message(s.issue, s.repo).partition("\n\n")[2]


def _deliveries(s: Snapshot, answer: _Answer) -> None:
    """Findings the agent needs; blockers reach it through ``_tell_agent``."""
    _cutover(s, answer)
    _joined(s, answer)
    start = s.attempts.get(start_intent(s.work_id))
    if start is not None and start.result.get("new_work"):
        # New work's agent started before its issue existed (#5868): told the issue once.
        _send(
            s,
            answer,
            delivery_intent(s.work_id, "issue", "new-work"),
            f"Your Work's issue is {s.issue} now. Write `Refs {s.issue}` in your pull request's"
            " body; the deck accepts your pull request and Ready from now on. Keep your branch"
            f" {start.result.get('branch') or work_branch(s.issue, s.repo)}.",
        )
    for event in s.lifecycle:
        if event.event == "reopened":
            # Helps the agent: it may have ended its turn long ago, so it hears of the reopen.
            completed = int(event.detail.get("completed_seq") or 0)
            _send(
                s,
                answer,
                reopen_intent(s.work_id, completed),
                f"{s.issue} was reopened. Read its newest comments, do the follow-up, and open a"
                " new pull request for it; the Work completes again once that merges. If it needs"
                " no pull request, ask once in the question box to close the issue.",
            )
    for result in s.results:
        if result.verdict in ACTIONABLE:
            _send(
                s,
                answer,
                delivery_intent(s.work_id, "findings", result.attempt_id),
                f"Review of {result.pull} at {result.head[:12]}: {result.verdict}. Fix or"
                " justify each finding, push, then report Ready again and say in its"
                f" attestation how you handled each.\n\n{result.body}",
            )


def _comments(s: Snapshot, answer: _Answer) -> None:
    """Forward each ``/claude`` comment once. People can still ask after completion
    (issues#2304). Bot observations expire at completion, even if the Work reopens."""
    prefix = comment_intent(s.work_id, "")
    for intent, attempt in s.attempts.items():
        if intent.startswith(prefix):
            observed = attempt.result.get("observation_at")
            if observed is not None and (
                s.state != "started" or s.issue_state != "open" or s.lifecycle[-1].seq != observed
            ):
                continue
            _send(s, answer, intent, str(attempt.result.get("text") or ""))


def _warn_merged_outside(s: Snapshot, answer: _Answer) -> None:
    """A pull request merged on GitHub outside the deck counts as merged; the agent is told
    once, before and after the Work completes, so completing never loses it (#5838). One the
    old deck merged before the cutover is not outside (#5827)."""
    started = next((e for e in s.lifecycle if e.event == "started"), None)
    before = set(started.detail.get("merged_before") or ()) if started else set()
    for link in s.links:
        fact = s.pulls.get(link.pull)
        if fact is not None and link.pull not in before and _merged_outside(s, link, fact):
            _send(
                s,
                answer,
                delivery_intent(s.work_id, "merged-outside", link.pull),
                f"{link.pull} was merged on GitHub outside the deck. "
                + ("" if _own_epic(s, link.target) else "The Work completes and its issue closes; ")
                + "say on the issue if that merge was a mistake.",
            )


def _merge_attempts(s: Snapshot, pull: str) -> list[Attempt]:
    return [a for i, a in s.attempts.items() if i.startswith(merge_prefix(pull))]


def _merged_outside(s: Snapshot, link: Link, fact: PullFact) -> bool:
    """Merged into its target with no merge of the deck's done or still unanswered."""
    if fact.state != "MERGED" or fact.base != link.target or not fact.merge_sha:
        return False
    return not any(
        (a.outcome == "done" and a.result.get("sha")) or (a.outcome is None and a.phase == "sent")
        for a in _merge_attempts(s, link.pull)
    )


def _send(s: Snapshot, answer: _Answer, intent: str, text: str, to_work: str = "") -> None:
    found = s.attempts.get(intent)
    if found is None or found.outcome is None:
        # Message delivery dedups by its id, so an unsettled one is sent again.
        answer.actions.append(Deliver(intent, text, to_work))
    elif found.outcome == "failed":
        answer.block("message not delivered", intent, "deck", found.reason)


def _tell_agent(s: Snapshot, answer: _Answer) -> None:
    """After its Ready, the agent hears once of each blocker that is its to fix: it may have
    ended its turn, and the Work page alone reaches no one (#5838 item 5)."""
    if s.ready is None or any(isinstance(a, CarryReady) for a in answer.actions):
        return  # the Ready moves on in this pass: told once, on the carried one (#5825)
    for b in answer.blockers:
        if b.party != "agent" or b.cause in NO_BLOCKER_MESSAGE:
            continue
        if b.cause == "no pull request" and _reopened_without_pull(s):
            continue  # the Ready is the earlier round's; the reopen message asks (#6016)
        # A new head, reason or Ready is a new message; the same one is sent once. A blocker
        # of the whole Work moves with every pull request's head, except a membership
        # mismatch: that one moves only with the membership (#5825).
        pulls = [b.subject.partition(":")[0]] if b.subject != s.work_id else sorted(s.pulls)
        heads = ",".join(f.head for f in (s.pulls.get(x) for x in pulls) if f is not None)
        if b.subject == s.work_id and s.ready.membership_seq != s.membership_seq:
            heads = f"membership {s.membership_seq}"
        # Keep the original delivery IDs so updated advice cannot wake an agent twice.
        step = {
            "no pull request": "open one with the create command",
            "closed unmerged": "reopen it or remove it from the Work",
        }.get(b.cause, b.next_step)
        key = f"{step}|{heads}|{s.ready.seq}"
        pull, _, check = b.subject.partition(":")
        if run := getattr((s.checks.get(pull) or {}).get(check), "run", 0):
            key += f"|{run}"  # failed again on the same commit (#6346)
        why = hashlib.sha256(key.encode()).hexdigest()[:12]
        state = "stays open" if b.cause == EPIC_GOES_ON else "cannot merge yet"
        text = f"The Work {state}: {b.cause} ({b.subject}). {b.next_step}."
        _send(
            s, answer, delivery_intent(s.work_id, "blocker", f"{b.cause}:{b.subject}:{why}"), text
        )


NO_PULL_STEP = (
    "Open a PR if changes need merging. If the work is done without a PR, "
    "ask once in the question box to close the issue. Otherwise leave it open"
)


def earlier_merges(s: Snapshot) -> frozenset[str]:
    """The pull requests earlier completions counted, while the Work is reopened (#7063)."""
    if not s.lifecycle or s.lifecycle[-1].event != "reopened":
        return frozenset()
    done = [e for e in s.lifecycle if e.event == "completed"]
    return frozenset(pull for e in done for pull in e.detail.get("merges") or {})


def _reopened_without_pull(s: Snapshot) -> bool:
    """The Work was reopened and has no new pull request since: none joined, or only earlier
    completions' merges are left after a removal (#6493), and none that had closed unmerged is
    open again, or merged since (#6109)."""
    last = s.lifecycle[-1] if s.lifecycle else None
    counted = earlier_merges(s)
    return (
        last is not None
        and last.event == "reopened"
        and (
            s.membership_seq == int(last.detail.get("membership_seq") or 0)
            or all(link.pull in counted for link in s.links)
        )
        and _none_open(s)
        and not any(s.pulls[k.pull].state == "MERGED" and k.pull not in counted for k in s.links)
    )


def _none_open(s: Snapshot) -> bool:
    """Every pull request of the Work was read, and each is merged or closed."""
    facts = [s.pulls.get(link.pull) for link in s.links]
    return all(fact is not None and fact.state != "OPEN" for fact in facts)


def _release(s: Snapshot, answer: _Answer) -> str:
    """Gate the merges, then complete. Returns the display status."""
    if not s.links or _reopened_without_pull(s):
        if s.issue_state == "closed":
            # A Work with no pull request completes when its issue closes, with no live
            # check (owner, 2026-12-19); reopening the issue continues it. A reopened Work
            # whose issue closes again with no new pull request completes the same way:
            # nothing is merged or checked on what it merged before.
            answer.actions.append(Complete(s.membership_seq, {}))
            return "completing"
        # Stops a wrong release: a reopened Work never completes again on what it merged before.
        answer.block("no pull request", s.work_id, "agent", NO_PULL_STEP)
        _slots(s, answer, None)
        return "working"
    ready_seq = s.ready.seq if s.ready else 0
    merges: dict[str, str] = {}
    gate: list[Blocker] = []
    outstanding: list[tuple[Link, PullFact]] = []
    #: Coverage is unknown, not wrong: a pull request unread or an update not proven yet.
    unknown: set[str] = set()
    # [Help] The issue is closed and nothing is open: a pull request closed unmerged was given
    # up with it, so it holds nothing (#6109). What did merge still gets its live check.
    given_up = s.issue_state == "closed" and _none_open(s)
    for link in s.links:
        fact = s.pulls.get(link.pull)
        if fact is None:
            gate.append(Blocker("pull request unreadable", link.pull, "deck", "read again"))
            unknown.add(link.pull)
            continue
        merge_attempts = _merge_attempts(s, link.pull)
        unsettled = any(a.outcome is None and a.phase == "sent" for a in merge_attempts)
        if fact.state == "MERGED":
            confirmed = next(
                (a for a in merge_attempts if a.outcome == "done" and a.result.get("sha")), None
            )
            if confirmed is not None:
                merges[link.pull] = str(confirmed.result["sha"])
            elif _merged_outside(s, link, fact) or (
                unsettled and fact.base == link.target and fact.merge_sha
            ):
                # Observed merged counts as merged, an unanswered merge too (spec 5, #5827).
                # Counts as merged; ``_warn_merged_outside`` tells the agent (owner, #5838).
                merges[link.pull] = fact.merge_sha
            else:
                gate.append(
                    Blocker("merged elsewhere", link.pull, "owner", "merged into another target")
                )
            continue
        if unsettled:
            # Never sent again, whatever its head or target became (owner, 2026-12-18).
            why = "the merge was sent and no answer came; check it on GitHub by hand"
            gate.append(Blocker("merge outcome unknown", link.pull, "owner", why))
        elif fact.state == "CLOSED" and given_up:
            continue
        elif fact.state == "CLOSED":
            why = (
                "reopen it or remove it from the Work using its main chat "
                "(DELETE $AGENTDECK_URL/api/sessions/<session-key>/work/pull-requests"
                f"?pull={link.pull.replace('#', '%23')}). Session DELETE only clears the chat list"
            )
            gate.append(Blocker("closed unmerged", link.pull, "agent", why))
        elif fact.base != link.target:
            # Retargeted on GitHub after it joined: never merged into another branch.
            why = (
                f"it joined the Work for {link.target}; retarget it back. If {fact.base} is the"
                " branch of the issue's epic, remove it from the Work (DELETE $AGENTDECK_URL/api/"
                "sessions/<session-key>/work/pull-requests"
                f"?pull={link.pull.replace('#', '%23')}), attach it again and report Ready"
            )
            gate.append(Blocker("target changed", link.pull, "agent", why))
        else:
            if fact.draft:
                gate.append(Blocker("draft", link.pull, "agent", ""))
            if _update(s, answer, gate, link, fact):
                unknown.add(link.pull)
            outstanding.append((link, fact))
    ok, why = ready_covers(s, frozenset(unknown))
    if not ok and outstanding:
        # Helps the agent: asked only on a real mismatch, never for a fact not read yet.
        gate.append(Blocker("needs Ready", s.work_id, "agent", why))
    elif outstanding:
        gate.extend(_older_passes(s, unknown))
    pending_review = False
    for intent, pull in _review_intents(s):
        found = s.attempts.get(intent)
        if found is not None and found.result.get("verdict"):
            continue
        if found is not None and found.outcome == "failed":
            # Refused before it started: told once; a new ask moves it (#5818 section 4).
            why = f"{found.reason or 'refused'}; ask for a new review with review-request"
            gate.append(Blocker("review did not start", pull, "agent", why))
        else:
            pending_review = True
            gate.append(Blocker("review pending", pull, "deck", "wait for the reviewer"))
    for link, fact in outstanding:
        # Stops a wrong release: each pull request meets its own repository's checks (§5).
        repo = s.repo_of(link.pull)
        repository = link.pull.partition("#")[0]
        why = "not managed by this deck" if repo is None else unsupported(repo)
        if why:
            gate.append(Blocker("unsupported policy", repository, "owner", why))
            continue
        proof = repo.required_checks or repo.tests or repo.review_only or repo.agent_tests
        if not proof:
            # Stops a wrong release: with nothing required, nothing would prove the head.
            # The agent's own tests count where the owner chose them (#5908).
            why = "configure the required CI or tests"
            gate.append(Blocker("no required checks", repository, "owner", why))
            continue
        _tests(s, answer, gate, repo, link, fact)
        checks = s.checks.get(link.pull)
        if checks is None:
            gate.append(Blocker("checks unreadable", link.pull, "deck", "read again"))
            continue
        for name in repo.required_checks:
            conclusion = checks.get(name)
            if conclusion is None and _never_started(s, answer, link.pull, fact.head):
                # Helps the agent: its CI lost the commit, and only a new push or run brings it.
                why = (
                    "it never started on this commit. If the pull request conflicts with its"
                    " base, merge the base in; otherwise re-run its CI, or push an empty commit"
                    " and report Ready again"
                )
                gate.append(Blocker("check never started", f"{link.pull}:{name}", "agent", why))
            elif conclusion not in CHECK_PASSING:
                waiting = conclusion in (None, "", "pending")
                gate.append(
                    Blocker(
                        f"check {conclusion or 'missing'}",
                        f"{link.pull}:{name}",
                        "deck" if waiting else "agent",
                        "wait for CI" if waiting else "fix it and push, or rerun the check",
                    )
                )
        found = s.attempts.get(merge_intent(link.pull, fact.head, fact.base, ready_seq))
        if found is not None and found.outcome == "failed":
            why = f"GitHub refused it: {found.reason}; fix it if needed and report Ready again"
            gate.append(Blocker("merge refused", link.pull, "agent", why))
    # A reply may change every pull. Only a Ready after its delivery can be released.
    replies = [
        a for i, a in s.attempts.items() if i.startswith("wc-standin:") and a.outcome != "failed"
    ]
    if s.repo and not s.repo.standin_hold:
        replies = []
    if outstanding and replies:
        if any(a.outcome is None for a in replies):
            gate.append(
                Blocker(
                    "stand-in delivery uncertain",
                    s.work_id,
                    "owner",
                    "check in its chat whether the answer arrived",
                )
            )
        elif any(ready_seq <= a.result["ready_floor"] for a in replies):
            gate.append(
                Blocker(
                    "stand-in reply", s.work_id, "agent", "check the answer and report Ready again"
                )
            )
    # The owner releases a big stand-in choice, and two options built for them to compare.
    big = any(a.result.get("big") for a in replies)
    if outstanding and (big or _needs_press(s, outstanding)):
        found = s.attempts.get(press_intent(s.work_id, ready_seq))
        if found is None or found.outcome != "done":
            answer.press_left = True
            # Stops wrong code: on a project that needs it, only the owner's press approves.
            if not gate:
                answer.block(NEEDS_PRESS, s.work_id, "owner", "press Merge on the Work page")
                _slots(s, answer, _selected(s))
                return "waiting for Merge"
            # [Help] Offer the same press from the first running code review without
            # turning pending checks into an owner blocker (#6008).
            open_pulls = {link.pull for link, _ in outstanding}
            answer.early_merge = (
                all(a.outcome and a.result["ready_floor"] < ready_seq for a in replies)
                and not unknown
                and len(outstanding) == len(_outstanding(s))
                and all(s.repo_of(link.pull) for link, _ in outstanding)
                and (ok or _ready_heads(s)[0])
                and any(
                    (intent in s.bound or attempt.result.get("verdict"))
                    and attempt.result.get("pull") in open_pulls
                    for intent, attempt in s.attempts.items()
                    if intent.startswith("wc-review:") and not is_design(intent)
                )
            )
    answer.blockers.extend(gate)
    held = _slots(s, answer, _selected(s), take=bool(outstanding) and not gate)
    if gate:
        if pending_review:
            return "in review"
        return "blocked" if not answer.actions else "working"
    if outstanding:
        if not held:
            taking = any(isinstance(a, HoldSlot) for a in answer.actions)
            return "taking the release slot" if taking else "waiting to release"
        link, fact = outstanding[0]  # one merge at a time; the next after this one's outcome
        slot = slot_name(link.pull, link.target)
        compared = s.compare.get(link.pull)
        if compared is None or compared[0] not in UP_TO_DATE | OUT_OF_DATE:
            answer.block("target unreadable", link.pull, "deck", "read again")
            return "releasing"
        if compared[0] in OUT_OF_DATE:
            # Stops a wrong release: the head is retested with the target before it merges.
            intent = update_intent(s.work_id, link.pull, fact.head, ready_seq)
            found = s.attempts.get(intent)
            if _update_out(s, answer, link.pull, fact.head, intent):
                return "updating"  # an earlier Ready's update of this head may still land
            if found is None or (found.outcome is None and found.phase == "new"):
                answer.actions.append(
                    UpdateBranch(intent, link.pull, fact.head, fact.base, compared[1], slot)
                )
            return "updating"
        intent = merge_intent(link.pull, fact.head, fact.base, ready_seq)
        found = s.attempts.get(intent)
        if found is None or found.outcome is None:
            answer.actions.append(MergePR(intent, link.pull, fact.head, fact.base, slot))
        return "merging"  # a confirmed one: GitHub's merged state arrives on the next read
    if not merges and not given_up:
        return "working"
    # [Help] A part merged into its epic's branch is live nowhere yet: nothing to check (#6372).
    targets = {link.pull: link.target for link in s.links}
    live = {
        pull: sha
        for pull, sha in merges.items()
        if (r := s.repo_of(pull)) is None or not _into_epic(r, targets[pull])
    }
    if live and _live_check(s, answer, live):
        return "checking live"
    if not live and s.issue_state != "closed" and any(_own_epic(s, targets[p]) for p in merges):
        # Stops an early close: the epic goes on until its branch reaches the base (#6372).
        answer.block(EPIC_GOES_ON, s.work_id, "agent", EPIC_GOES_ON_STEP)
        return "working"
    answer.actions.append(Complete(s.membership_seq, merges))
    return "completing"


def _selected(s: Snapshot) -> str | None:
    """The slot of the pull request released next: the first linked one not merged. ``""``
    while it is unread (nothing moves on); ``None`` when every one is merged."""
    for link in s.links:
        fact = s.pulls.get(link.pull)
        if fact is None:
            return ""
        if fact.state != "MERGED":
            return slot_name(link.pull, link.target)
    return None


def _slots(s: Snapshot, answer: _Answer, selected: str | None, take: bool = False) -> bool:
    """Hold the selected release slot only while the deck can go on alone; True while this
    Work holds it and may send. Stops a wrong release: two Works never update or merge into
    one target at once, and a Work waiting on a person or its agent holds no one up."""
    mine = sorted(n for n, w in s.slots.items() if w == s.work_id)
    keep = not any(b.party != "deck" for b in answer.blockers)
    for name in mine:
        if selected is None or (selected and name != selected):
            answer.actions.append(FreeSlot(name))
        elif selected == "":
            # The next pull request is unread: nothing moves on, and the slot is kept
            # (renewed) while the deck alone waits, freed once a person must act.
            answer.actions.append(HoldSlot(name) if keep else FreeSlot(name))
    if not selected:
        return False
    holder = s.slots.get(selected)
    if holder == s.work_id:
        if take or keep:
            answer.actions.append(HoldSlot(selected))
            return True
        answer.actions.append(FreeSlot(selected))
        return False
    if not take:
        return False
    if holder:
        why = f"another Work ({issue_of(holder)}) releases into this target first"
        answer.block(SLOT_TAKEN, selected, "deck", why)
        return False
    # Taking it is a pass of its own: the compare is read again with the slot held, so the
    # update-or-merge choice never rests on a target read before another Work merged.
    answer.actions.append(HoldSlot(selected))
    return False


def _update_out(s: Snapshot, answer: _Answer, pull: str, head: str, intent: str) -> bool:
    """Whether another update of ``head`` was sent and may still land within its grace."""
    prefix = f"wc-update:{s.work_id}:{pull}:{head}:"
    return any(
        i.startswith(prefix)
        and i != intent
        and a.phase == "sent"
        and a.outcome != "failed"
        and not answer.passed(float(a.result.get("sent_at") or 0) + UPDATE_GRACE_S)
        for i, a in s.attempts.items()
    )


def _update(s: Snapshot, answer: _Answer, gate: list[Blocker], link: Link, fact: PullFact) -> bool:
    """Judge the deck's base update of the head the Ready named, by what GitHub shows now.
    True while coverage is unknown (an update not proven yet), so no Ready is asked for."""
    named = s.ready.pulls.get(link.pull) if s.ready is not None else None
    if named is None:
        return False
    intent = update_intent(s.work_id, link.pull, named[0], s.ready.seq)
    found = s.attempts.get(intent)
    if found is None or (found.outcome is None and found.phase == "new"):
        return False  # an unsent reservation proves nothing
    if fact.head != named[0]:
        if found.result.get("carried_to") == fact.head:
            return False
        if found.outcome == "failed" or s.ready.membership_seq != s.membership_seq:
            # Stops wrong code: after a refused update the new head is the agent's own merge,
            # even with the same two parents; and a carry needs the Ready's own membership.
            return False  # the ordinary Ready rule
        parents = s.parents.get(fact.head)
        if parents is None:
            gate.append(Blocker("update not proven", link.pull, "deck", "read its parents again"))
            return True
        if parents == (named[0], str(found.result.get("target_sha") or "")):
            # Stops wrong code: only the deck's own merge of exactly these two inherits.
            answer.actions.append(CarryReady(intent, link.pull, named[0], fact.head, s.ready.seq))
            gate.append(Blocker("carrying Ready", link.pull, "deck", "decide again"))
            return True
        return False  # another push: the ordinary Ready rule
    target = link.target
    if found.outcome == "failed":
        status = int(found.result.get("status") or 0)
        if status in (403, 404):
            why = f"GitHub refused the deck's update: {found.reason}; let the deck update it"
            gate.append(Blocker("base update refused", link.pull, "owner", why))
        else:
            why = (
                f"GitHub could not update it with {target}: {found.reason}. Merge {target}"
                " into the branch, fix the conflicts, push, and send Ready again"
            )
            gate.append(Blocker("base update conflict", link.pull, "agent", why))
        return False
    sent = float(found.result.get("sent_at") or 0)
    if not answer.passed(sent + UPDATE_GRACE_S):
        gate.append(Blocker("updating branch", link.pull, "deck", "wait for GitHub's update"))
        return True
    why = (
        f"the deck's update with {target} did not show within {UPDATE_GRACE_S / 60:.0f}"
        f" minutes. Merge {target} into the branch, push, and send Ready again"
    )
    gate.append(Blocker("base update did not land", link.pull, "agent", why))
    return False


def _tests(
    s: Snapshot,
    answer: _Answer,
    gate: list[Blocker],
    repo: WorkControllerRepository,
    link: Link,
    fact: PullFact,
) -> None:
    """Each configured test must pass on the exact head (#5824, §4)."""
    for test in repo.tests:
        subject = f"{link.pull}:{test.name}"
        prefix = test_prefix(s.work_id, link.pull, test.name, fact.head)
        runs = [(i, a) for i, a in s.attempts.items() if i.startswith(prefix)]
        # Stops a wrong release: only a run proven green on this very head counts.
        if any(a.outcome == "done" for _, a in runs):
            continue
        running = next(((i, a) for i, a in runs if a.outcome is None and a.result.get("job")), None)
        if running is not None:
            intent, run = running
            job = s.jobs.get(str(run.result["job"]))
            if job is not None and job.get("final"):
                # Helps the agent: the queue's verdict is kept on the run's own row.
                proven = str(job.get("proven") or "")
                result = dict(job)
                if proven and proven != fact.head:
                    result["note"] = (
                        f"it passed on {proven[:12]}, not on the head {fact.head[:12]}: put the"
                        " Work's checkout at the pushed head"
                    )
                outcome = "done" if proven == fact.head else "failed"
                answer.actions.append(Settle(intent, outcome, result))
            gate.append(Blocker("tests running", subject, "deck", "wait for the test run"))
            continue
        failed = [a for _, a in runs if a.outcome == "failed"]
        ready_seq = s.ready.seq if s.ready else 0
        intent = test_intent(s.work_id, link.pull, test.name, fact.head, ready_seq)
        # Helps the agent: tests start with the first review after a Ready naming this very
        # head, and a new Ready reruns a failed one; nothing reruns by itself.
        named = s.ready.pulls.get(link.pull) if s.ready is not None else None
        if named is not None and named[0] == fact.head and not fact.draft:
            found = s.attempts.get(intent)
            if found is None or found.outcome is None:
                retest = any(
                    a.result.get("carried_to") == fact.head
                    for i, a in s.attempts.items()
                    if i.startswith(f"wc-update:{s.work_id}:{link.pull}:")
                )
                answer.actions.append(RunTest(intent, link.pull, fact.head, test.name, retest))
                gate.append(Blocker("tests running", subject, "deck", "wait for the test run"))
                continue
        if failed:
            # Helps the agent: told once (``_tell_agent``) with the job to read.
            last = failed[-1]
            job = str(last.result.get("job") or "")
            if reason := last.result.get("uncredited"):
                why = (
                    f"Job {job} passed, but {reason}. "
                    "Send Ready again for the latest pushed commit and keep the checkout "
                    "clean and unchanged until the rerun finishes"
                )
                gate.append(Blocker("test result unverified", subject, "agent", why))
                continue
            said = str(last.result.get("note") or last.reason or last.result.get("state") or "")
            read = f"read it with `~/agentdeck/.venv/bin/agentdeck job logs {job}`; " if job else ""
            why = f"{said[:300]}; {read}fix it and push, or send Ready again to rerun it"
            gate.append(Blocker("test failed", subject, "agent", why.lstrip("; ")))
        else:  # draft and missing Ready both wait silently (#5952, #5982)
            gate.append(Blocker("tests not started", subject, "deck", "start after the next Ready"))


def _never_started(s: Snapshot, answer: _Answer, pull: str, head: str) -> bool:
    """A check with no report on ``head`` is lost, not slow: the Ready naming that very head
    is ``CHECK_START_S`` old. A head pushed after the Ready has no clock yet (#6332)."""
    named = s.ready.pulls.get(pull) if s.ready is not None else None
    return named is not None and named[0] == head and answer.passed(s.ready.at + CHECK_START_S)


def _needs_press(s: Snapshot, outstanding: list[tuple[Link, PullFact]]) -> bool:
    """A press is per Work: one pull request whose project needs it holds the others too."""
    return any(
        (r := s.repo_of(link.pull)) is not None and needs_press(r, link.target)
        for link, _ in outstanding
    )


def needs_press(repo: WorkControllerRepository, target: str) -> bool:
    """[Help] A part of an epic merges into its epic's branch without the owner's press, which
    comes at the epic's release (owner, #6372). A review-only project keeps it: its proof."""
    return repo.review_only or (repo.merge_press and not _into_epic(repo, target))


def _into_epic(repo: WorkControllerRepository, target: str) -> bool:
    return target != repo.base and epic_number(target) is not None


def _own_epic(s: Snapshot, target: str) -> bool:
    """``target`` is the branch of the epic this Work itself is, not of its parent."""
    return str(epic_number(target)) == s.issue.partition("#")[2]


EPIC_GOES_ON = "epic not released"
EPIC_GOES_ON_STEP = (
    "Its own pull requests are merged into its epic branch and the Work stays open. Go on with"
    " the epic; at the end attach the pull request from the epic branch to the default branch."
    " If the epic ends without one, ask once in the question box to close the issue"
)


#: Helps the agent: a merge of documents or tests alone waits for no deploy (#4500, #6717). The
#: agent knows its files, so the deck reads none; the paths follow ``live_check_scope.docs_only``.
NOTHING_LIVE_TEXT = (
    " First go through every file of every pull request named here. If all are documents or tests"
    " that nothing running or published reads, nothing runs differently: do not wait for the"
    " deploy, record `nothing_to_check` now as below, and count the change as in use already for"
    " what this message says about conversations and questions. In this deck those files are"
    " `docs/`, `tests/`, `.claude/` and the guides in the root, but never `skills/`,"
    " `docs/agents/lessons.md`, `docs/diagrams/`, `.claude/skills/`, `.claude/commands/` or"
    " `tests/test_poller_*`. With any other file, or in doubt, do the whole check:"
)

LIVE_CHECK_TEXT = (
    "AgentDeck: {merged} merged. Check that it works live now."
    + NOTHING_LIVE_TEXT
    + " Wait until the deployed version contains {shas} (for this deck, a `deck_deploy`"
    " wake-on on the merge commit; elsewhere the repository guide's deploy check), then make the"
    " changed path run once."
    " If it runs only when something happens to come along, set that off yourself now when you"
    " can with nothing sent to a person, no real data changed and next to nothing spent, such as"
    " one marked test question in your own box, removed right after. If you cannot, but the change"
    " is one step that needs no other running part, run that step in the deployed code on real"
    " stored input, its output in a temporary folder. Say in the note what real use has not shown"
    " yet. Otherwise wait for the real event: a copy does not show live timing, a message arriving"
    " and being handled, or how often it works in real use."
    " Record the result with `PUT $AGENTDECK_URL/api/sessions/<your session key>/live-check`"
    ' and `{{"result": "<verified|failed|not_live|nothing_to_check|'
    'waiting|needs_action>",'
    ' "note": "<what you saw>"}}`. The note is one or two sentences, at most'
    f" {MAX_LIVE_NOTE} characters: a longer one is refused. Record `verified` only for that"
    " version; if it is not deployed when your wait ends, record `not_live`. The Work completes"
    " on `verified` or `nothing_to_check`. For external approval, reuse or set a wake-on naming"
    " the dependency. Confirm it before recording `waiting` with that"
    " reason. On wake, read the current Work and live check before acting. A wake is not"
    " approval. Keep secrets and private content out of reports and wake commands."
    " If the owner must act first (e.g. sign in), record"
    " `needs_action` with the exact step and ask them to reply here. Then recheck the deployed"
    " version and test it yourself. A fallback alone is not success. If only a person can"
    " judge part of it, check the rest, record `verified` and say in the note what you could"
    " not check: the Work does not wait for a try."
    " The Work closes then, and a question, an offer (\"shall I file an issue?\") or a step you"
    " leave the person only in your reply is lost. Once the check is recorded, ask it in your"
    " question box, or list it with `PUT $AGENTDECK_URL/api/sessions/<your session key>/"
    'person-steps` and `{{"questions": ["<one question>"]}}`: both stay until answered or removed.'
)

#: Helps the agent: the Work's conversations, and when a draft is due there (#6515).
CONVERSATIONS_TEXT = (
    " Conversations of this Work: {places}. Your first step once the change is deployed, not"
    " earlier, and before you try it: read each whole as `GET $AGENTDECK_URL/api/guide/messages`"
    " says. If a person there reported or asked for this and still waits to hear, leave one draft"
    " there, one short sentence as the owner would write it: the change is in use. Normally do not"
    " ask them to try it. Say that it works only once you have seen it. The check waits for no"
    " answer and no Send: where only they can try it, record `verified` with a note that nobody has"
    " tried it yet, not `waiting` or `needs_action`. When the check passes or fails while the draft"
    " is still unsent, replace the draft with what is true then. If it fails after the message was"
    " sent, leave a draft that says so, and one more when the new fix is in use. Otherwise one"
    " message a person: none where somebody, also the owner, has told them already, where what they"
    " asked was answered or settled, for bots, or for a talk about something else."
)


def _live_check(s: Snapshot, answer: _Answer, merges: Mapping[str, str]) -> bool:
    """Ask the agent for the live check of these merges once, then wait for its result.
    True while the Work may not complete yet (#5825). Helps the agent: the deck asks, the
    agent's own deploy wait decides how long an older or unreadable version is waited for."""
    if not any((r := s.repo_of(pull)) is not None and r.live_check for pull in merges):
        return False
    intent = live_check_intent(s.work_id, merges)
    found = s.attempts.get(intent)
    merged = ", ".join(f"{pull} ({sha[:12]})" for pull, sha in sorted(merges.items()))
    text = LIVE_CHECK_TEXT.format(merged=merged, shas=", ".join(merges.values()))
    if s.conversations:
        text += CONVERSATIONS_TEXT.format(places=", ".join(f"`{one}`" for one in s.conversations))
    _send(s, answer, intent, text)
    if found is None or found.outcome != "done":
        return True
    if s.closed_since_ask:
        # [Help] Closed while the check was awaited: a person's word that the Work is over
        # (#6109). A close by the merge itself comes before the ask and skips no check.
        return False
    if s.live_check is None or s.live_check[0] != intent:
        why = "the agent checks the merged version live and records the result"
        answer.block("live check pending", s.work_id, "agent", why)
        return True
    _, result, note = s.live_check
    if result in LIVE_PASSED:
        return False
    # [Help] Keep the test with the agent.
    if result == "waiting":
        answer.block("waiting to check live", s.work_id, "agent", note)
        return True
    if result == "needs_action":
        answer.block(LIVE_ACTION, s.work_id, "owner", note)
        return True
    # Helps the agent: it recorded the failure, and hears once what the deck does next.
    _send(
        s,
        answer,
        delivery_intent(s.work_id, "live-failed", f"{intent}:{result}"),
        f"The live check reads {result}: {note or 'no note'}. The Work stays open. "
        + (
            "Wait for the deploy again and record the live check once that version is live."
            if result == "not_live"
            else "Fix it with a new pull request in this Work, or record the live check again"
            " once it passes."
        ),
    )
    answer.block("live check failed", s.work_id, "agent", f"{result}: {note}")
    return True


def epic_intent(work_id: str, completed_seq: int) -> str:
    return delivery_intent(work_id, "epic-done", str(completed_seq))


def _tell_epic(s: Snapshot, answer: _Answer) -> None:
    """Helps the epic's agent (#5910): it waits for its parts to finish, and nothing else
    tells it. Sent once per completion, to the epic Work's chat only while that Work runs and
    began before the part completed: a later or finished epic gets no stale news."""
    if s.epic is None:
        return
    epic, lifecycle = s.epic
    done = s.lifecycle[-1]
    if not lifecycle or lifecycle[-1].event == "completed" or work_id_of(epic) == s.work_id:
        return
    if lifecycle[-1].seq > done.seq:
        return
    merges = done.detail.get("merges") or {}
    how = (
        "merged " + ", ".join(sorted(merges)) if merges else "its issue closed with no pull request"
    )
    _send(
        s,
        answer,
        epic_intent(s.work_id, done.seq),
        f"Part {s.issue} of your epic {epic} finished: its Work completed ({how}). Read its"
        f" closing comments on {s.issue} for the result and the open parts as page `epics` says,"
        " then measure against the epic's goal and file or start the next part if one is needed.",
        to_work=work_id_of(epic),
    )


def _completed(s: Snapshot, answer: _Answer) -> Decision:
    """Close the issue once. Open again after that close: the Work continues (§2)."""
    _tell_epic(s, answer)
    intent = close_intent(s.work_id, s.lifecycle[-1].seq)
    found = s.attempts.get(intent)
    #: Its issue was closed already when it completed: the deck owes no close.
    detail = s.lifecycle[-1].detail
    closed_first = not detail.get("merges") or bool(detail.get("issue_closed"))
    if s.issue_state == "closed":
        if found is not None and found.outcome is None:
            answer.actions.append(Settle(intent, "done", {"seen": "closed"}))
    elif s.issue_state is not None and (
        closed_first or (found is not None and found.outcome == "done")
    ):
        if s.issue_state == "open":
            # Helps the agent: reopening the issue continues the same Work and chat.
            done = s.lifecycle[-1]
            answer.actions.append(Reopen(done.seq, int(done.detail.get("membership_seq") or 0)))
    elif s.issue_state is None:
        answer.block("issue unreadable", s.issue, "deck", "read again")
    elif found is not None and found.outcome is None and found.phase == "sent":
        # A send with no answer is never repeated (#5827): the issue still reads open, so a
        # person closes it or decides the Work goes on.
        why = "the deck's close got no answer and the issue still reads open; close it by hand"
        answer.block("close unknown", s.issue, "owner", why)
    elif found is None or found.outcome is None:
        answer.actions.append(CloseIssue(intent, s.issue))
    else:
        answer.block("close refused", s.issue, "owner", found.reason)
    return _done(answer, "completed")
