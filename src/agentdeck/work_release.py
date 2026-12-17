"""A Work merges its own pull requests: the release, step 2 (#2895, ADR 0008).

Before this, every merge went through a Poller: the deck left a request file and the engine
read it on its next wake, checked the release bits on its card record, armed GitHub's
auto-merge and watched it, all on a 30-second timer. For every project (#3732) this module
merges in the web process instead, for any Work **no Poller card holds** (read live from the
Poller's board). A
Work the Poller carries finishes under the Poller, so the two never both merge one pull
request (D17).

**It merges directly, never arms** (operator decision, review round 7). A merge happens only at
a moment every condition holds at the exact head, as a merge pinned to that head (``sha``), so
GitHub refuses it if the head moved in between. Nothing is left armed that a later push, turn
or label could make stale, so there is nothing to watch or call off.

A press and its conditions are per Work, not per pull request: nothing merges, or joins a merge
queue, until every open pull request of the Work passes them, so a reviewed, green pull request
waits for its siblings and the hold names each one that lacks something (#4089).

The conditions, read on every wake (``_hold_reason``, in this order): no Poller card holds the
Work; its issue carries no spec-only label; no
chat of it is mid-turn; no pull request is a draft or conflicts with its base (#4217); each
open one has a review pass at its head and green tests there (a verification job of the
Work, green GitHub checks for a ``github_checks`` repository, or the review alone for a
``review_only`` one), and outside a ``review_only`` repository none of its GitHub checks
still running (#3132). Then, per pull request: it is up to date with its base (read as the
Poller's ``classify_pr``, with ``behind_by``), does not conflict and has no red checks.
``auto_release`` merges at once; any other project waits for the Work page's Merge press.
``review_only`` repositories (the review chats') merge first.

A verdict is a ``/reviewed pass <head> <digest>`` from a login holding the tier the Poller
asks of one (``authorization.required_tier``): Release where ``auto_release`` lets a pass merge,
Work where a person's Merge press still follows it (#2375, #3157), or from the deck's own
reviewer through ``/api/deck-request``; it counts only at the pull request's current head and
diff (``review_refs.target_digest``). A pass whose pull request or diff could not be read is no
refusal: it is held and read again (``held_passes``, #4124), and a pass refused for good is told
to the Work's chat. ``changes-needed`` clears the pass. ``no-code`` (#3322)
holds as ``changes-needed`` does, about findings that need no code change; once the router sees
them fixed (``no_code_fixed``) that review counts as a pass, with no new one; a push of doc
files alone after a standing pass keeps that pass the same way (#4257). ``minor`` (#4474) is
``no-code`` with small code fixes allowed: the router lets a fix push through only when it
stays small (``work_router.MINOR_LINES``). A recorded verdict,
either way, is one message to the Work's chat naming the pull request, the head and the review
chat (#2992): it is never posted on GitHub, so the agent would otherwise read "no review yet"
there.

Problems go to the Work's agent (operator decision, 2026-10-12): a conflict, red checks, a
branch the deck could not bring up to date, or a merge GitHub refused is one message to the
Work's chat, once per head. A branch behind its base is updated first, one per repository at a
time (#3022): reviewed pull requests wait in a merge queue, and only the first in line is
brought up to its base and re-tested, so each merge costs one re-test rather than one per
pull request behind it (operator decisions, 2026-10-13).

Woken by the router's deliveries (verdicts, pull request, label and check events), a job or a
chat moving (``jobs``, ``sessions``: only Works waiting on tests or on a turn)
and the Merge press. No timer (ADR 0007). Best effort, as the router is (ADR 0008 point
6): the store is replaced atomically but not fsynced, and a lost wake is covered by the next
event on the pull request. The one exception is a look that stopped on a read that failed (the
issue's labels, a pull request, the Poller's board): nothing else would look again, so it
leaves a ``retry`` mark and is looked at again on a growing back-off until a look ends on
something else (#3023).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from . import (
    final_review,
    follow_up_review,
    live_check_scope,
    mechanism_check,
    merge_checks,
    review_authority,
    review_history,
    review_limit,
    work_review,
    work_rounds,
)
from .design_wait import CORRECTION, DROPPED_ASK, OWNER_WAIT
from .epic_branch import AFTER_LABEL
from .epic_release import EPIC_BRANCH, PRESS_BY
from .epic_waits import (
    DEFERRED,
    NO_MERGE,
    SETTLED,
    EpicWaits,
    StoredPart,
    earlier_text,
    wait_row,
)
from .rare_fault import ASK_TEST, COSTLY, HOW_OFTEN, LEAVE_TEST
from .shared_file import SharedFile
from .watch_retry import Backoff

log = logging.getLogger(__name__)

STORE_FILENAME = "work-release.json"
#: A reviewer's findings are sent to the Work's chat up to this long, with a link to the rest.
MAX_FINDINGS = 8000

MERGED = "merged"
ALREADY_MERGED = "already-merged"
FAILED = "failed"
#: An epic part's reviewed head landed in its epic branch, and GitHub does not yet read the pull
#: request as merged (#5260): not counted as merged, its branch kept, until a look reads it so.
LANDED = "landed"

#: The open pull requests a look found to be parts of their Work's opted-in epic, merging into
#: ``epic/<n>`` with no person's Merge press (#5260). Rewritten by every look; the Work page and
#: the merge step read it, and the merge step checks each one live again before its write.
EPIC_PARTS = "epic_parts"
#: Set by a look in a project that merges on its own when an epic's release (an ``epic/<n>``
#: head) is offered: it waits for a person's Merge there too (#5260), and the page offers one.
RELEASE_WAITS = "release_waits"
#: An epic's release as the deck last found or opened it (#5269): ``{"pulls", "repositories",
#: "trackers"}``, one pull request per repository that is ahead, and those already merged.
#: None of them merges unless every one may. ``RELEASE_PREPARE`` is why the deck has not
#: opened it yet, ``{"at", "text"}``, "" once it has; ``over`` is set in it when no release is
#: left to make, so the epic's later pull requests merge by Merge (#5317). ``after`` in the set
#: names the parts left for after the release (``epic_branch.AFTER_LABEL``), which the Work page
#: shows (#5305).
RELEASE_SET = "release_set"
RELEASE_PREPARE = "release_prepare"
#: What a prepare of an epic with nothing left to release answers.
ALREADY_RELEASED = "already released"
#: The mergeable states GitHub gives a pull request whose required checks and approvals are met
#: (``mergeable_state``): a part merged into its branch by name must be one (#5260 design
#: review), since such a merge skips the pull request's own protection rules.
PART_MERGEABLE = frozenset({"clean", "has_hooks", "unstable"})

#: The pull request a hold's reason opens with, when it opens with one.
_HOLD_PULL_RE = re.compile(r"[\w.-]+/[\w.-]+#\d+")
#: A cleared press is the one hold only a person ends, and the agent is the one they ask.
PRESS_CLEARED_TEXT = (
    "AgentDeck: {ref} {why} at {head}, so the person's Merge press no longer stands: it was for"
    " the diffs they saw. Nothing of this Work merges until they press Merge again. Tell them,"
    " and do not say the merge is armed."
)

#: Why a held press was dropped (#4574): its CI fix's review asked for changes.
FIX_REFUSED = "had a CI fix whose review asked for changes"
#: Why a press was dropped by a refusal of a head it never stood for (#4574).
REVIEW_REFUSED = "had a new head whose review asked for changes"
#: Added to the red-checks message while a person's Merge press stands (#4574).
RED_PRESS_TEXT = (
    " The person's Merge press stands through your fix: once the fix's review passes and its"
    " checks are green, the deck merges with no second press. A review of the fix that asks"
    " for changes drops the press."
)
#: How many of a pull request's own commits ``replaced_checks`` walks back (#4574).
FIX_WALK_MAX = 10

#: ``WorkReleaseService.approval``: a Merge press may be made, or one stands (#3320).
MERGE_OFFERED = "offered"
MERGE_APPROVED = "approved"


class PressRefused(Exception):
    """A Merge press the release did not record (#3320), in words for the person who pressed."""


class NotOpenEpic(PressRefused):
    """The epic closed, lost its label or did not read, so only a press opens its release."""


class ReleaseOver(PressRefused):
    """The epic's release merged and no repository is left to release (#5317)."""


class PartsIdle(PressRefused):
    """The epic's release waits only for ``parts``: open sub-issues with no pull request that
    counts and no chat, so nothing the deck does brings them in (#5304)."""

    def __init__(self, problem: str, parts: list[str]) -> None:
        super().__init__(problem)
        self.parts = parts


#: How long the same idle parts hold a release before its epic's chat is told (#5304): just
#: under one ``epic_prepare`` sweep, so a part about to start on its own is not named.
PARTS_IDLE_S = 840.0
PARTS_IDLE_TEXT = (
    "AgentDeck: epic/{number} has changes to release, but the deck does not open its release yet."
    " These sub-issues hold it, and nothing is going to move them: {parts}. Each is open, has no"
    " chat in the deck's view and no merged pull request the deck can count. For each one: if it"
    " runs only after the release (a go-live step, say), add the `{label}` label to it"
    " (`gh label create {label}` first if the repository has none); if it still has code to"
    " write, start it, taking off a `blocked by` link to a part that closes only after the"
    " release; if its code is in, write to its chat, which brings its pull requests back into"
    " view; if it is dropped, close it. The release then opens by itself within 15 minutes, is"
    " reviewed, and the epic reads ready for Release."
)

#: What ``evaluate`` answers for a Work that only waits for a person's Merge press.
AWAITING_MERGE = "reviewed and tested; waiting for a person's Merge"
LABELS_UNREADABLE = "the issue's labels could not be read"
NO_PULLS_KNOWN = "no pull request is known yet"
#: A passing run at the head that proves nothing, as an answer ends (#3097).
TREE_MOVED = "but the tree changed during the run, so they do not count"
MOVED_TEXT = (
    "AgentDeck: a verification of {ref} passed at {head}, but it does not count: the checkout"
    " changed while it ran, so a test or a tool wrote to it. Keep the checkout still and run"
    " this Work's verification job on that head again; the deck merges once it is green."
)
#: A passing run at the head that started on an unclean tree, as an answer ends (#3397).
TREE_UNCLEAN = "but the checkout had uncommitted or untracked files, so they do not count"
UNCLEAN_TEXT = (
    "AgentDeck: a verification of {ref} passed at {head}, but it does not count: the checkout"
    " had uncommitted or untracked files when it started. Run `git status --porcelain -uall`"
    " there, commit or remove what it lists (left-over build or cache files may belong in"
    " .gitignore), and run this Work's verification job on that head again; the deck merges"
    " once it is green."
)
#: A verdict the review history would not store (#3956 review): nothing merges on it.
UNRECORDED = "could not be recorded, so nothing merges on it until a newer verdict is"
#: A pass that came while its pull request or diff could not be read (#4124): no refusal, as
#: nothing says it is wrong, so it waits under this entry key and is read again.
HELD_PASSES = "held_passes"
PASS_HELD = "is held until its diff can be read"
#: Ends the answer about a pass refused and told to the Work's chat, so the comment itself,
#: which reads as a pass, is not forwarded beside it (#4124).
REFUSAL_TOLD = "the Work's chat was told"
#: What the answers of a failed read say: a pull request, its diff (``DIGEST_UNREADABLE``) or
#: its comparison with its base.
PROOF_UNREADABLE = "verification jobs could not be read"
_UNREADABLE_WORDS = (" could not be read", " could not be compared with its base")

#: A look stopped by a failed read is tried again after this, doubling up to the ceiling, the
#: router's pending-action back-off (#3023); given up a day after the first failure.
RETRY_FIRST_S = 60.0
RETRY_MAX_S = 30 * 60.0
RETRY_MAX_AGE_S = 24 * 3600.0
#: The one message to a Work's agent whose review passed at a head no job tests (#2999).
SUBMIT_TEXT = (
    " Use ~/agentdeck/.venv/bin/agentdeck job submit --verification --if-needed"
    " --session-token <token> --cwd <checkout> -- <selected command>."
    " If a result could not be saved, check storage and retry without --if-needed."
)
VERIFY_TEXT = (
    "Run this Work's verification job on that head now, as a test run the deck can see; the"
    " deck merges once it is green." + SUBMIT_TEXT
)
#: A light pull request (#4399) whose bench said no worse, with no green run of its test
#: command (``Policy.light_command``, #5068) the deck could start itself.
LIGHT_TESTS_TEXT = (
    "AgentDeck: the bench verdict for {ref} at {head} is no worse than master, so it merges with"
    " no reviewer once a run of exactly `{command}` is green there. Run it as a verification"
    " job from a checkout of that head. Replace <token> after --session-token with this"
    " chat's session token exactly as given in its instructions (a literal token or a shell"
    " variable). If missing or the variable expands to nothing, report the missing token"
    " and do not submit. If a result could not be saved, check storage and retry without"
    " --if-needed. Run `~/agentdeck/.venv/bin/agentdeck job submit"
    ' --verification --session-token "<token>" --if-needed --work {work} --cwd'
    " <checkout> -- {command}`, with no other arguments and no shell around it."
)
#: A final report with its checklist done, whose commit no counting test run covers (#5724). Sent
#: only once the agent's turn is over, so it is not already on its way to start them.
FINAL_TESTS_TEXT = (
    "AgentDeck: your final report on {ref} at {head} stands, but it still lacks {what}, started"
    " after you were given the last findings. The owner is asked once every open pull request of"
    " this Work is ready to merge, with its report, checklist and green tests."
    " {how} Change nothing else."
)
#: Each missing kind of test in ``FINAL_TESTS_TEXT``, and how to start it. No promise to merge:
#: the owner decides after a final report.
FINAL_TESTS = {
    final_review.CI: ("a run of its GitHub checks", "Rerun its GitHub checks."),
    final_review.JOB: (
        "a verification job on a clean checkout of that commit",
        "Run this Work's verification job on that commit now." + SUBMIT_TEXT,
    ),
}
#: A final report that lacks no test while its checklist is not confirmed (#5731). Nothing else
#: wakes the agent then: a green run ends its CI wait quietly. It claims no green run, as a
#: review-only repository has none.
FINAL_CHECKLIST_TEXT = (
    "AgentDeck: your final report on {ref} at {head} stands and no test is missing, but its"
    " checklist is not confirmed, so the Work still waits for it. Finish the checklist now and POST"
    " action=checked to this session's /final-review, as the final review task says."
    " Change nothing else."
)
REVIEW_PASSED_TEXT = "AgentDeck: the review of {ref} passed at {head}. " + VERIFY_TEXT
#: A pass whose digest could not be read at the new head: no answer, so a place in the merge
#: queue stands (#3022 review).
DIGEST_UNREADABLE = "could not be read to carry its review pass over"
#: How long the deck waits for an update it made to show on GitHub, and how many times it asks
#: for one head, before a pull request that stays behind leaves the merge queue (#3033).
UPDATE_GRACE_S = 600.0
#: When a light pull request's read failed, the release looks again this much later (#4399).
LIGHT_UNREAD_S = 60.0
UPDATE_TRIES = 2
#: How often the release reads, locally, whether a base update's review pass was carried over
#: while the first in line keeps its place for it (#5526).
CARRY_LOOK_S = 20.0
#: How long the first in a merge queue may go unevaluated while it carries no wake mark of its
#: own (#3034): an evaluation that ended on an unreadable GitHub answer, or one a reorder raced,
#: leaves the line's head waiting on nothing.
QUEUE_LOOK_S = 120.0
#: How long after a finished check the deck reads a Work's checks again when they still read
#: pending (#3911): GitHub sends a suite's ``completed`` before its rollup shows the last run done
#: (19 s late once), and no later delivery moves the Work.
CHECKS_SETTLE_S = 60.0
#: How long after something landed on a base the deck reads a Work's merge answers again
#: (#4217): GitHub works out ``mergeable`` lazily after the base moves, so a read made at once
#: still says ``UNKNOWN`` or the answer from before.
MERGEABLE_SETTLE_S = 60.0
#: How long a pull request's checks may read pending before the deck says its CI never
#: reported (#4328). A CI can finish its build and lose the status write that ends it: Drone
#: built a pull request in minutes and its ``drone/push`` status read pending for good, so the Work
#: waited on it until its agent's wake-on ran out a day later. Drone's runs here take 15
#: minutes at most; an hour is four of them.
CHECKS_STUCK_S = 3600.0
#: Ends ``_hold_reason``'s answer for checks pending past ``CHECKS_STUCK_S`` (#4328).
CHECKS_NEVER_REPORTED = "and have not reported for over an hour"
#: The release entry's ``ref@head@base:names -> first seen`` of a head read missing those
#: required checks on that base (#5536). Kept across holds and through unknown reads; a new
#: head, base or set of missing names starts its own grace.
REQUIRED_SEEN = "required_seen"
#: The entry's ``ref@head@base -> first seen`` of a head whose required checks read unknown
#: on every read since; any other answer drops it. Kept apart from ``REQUIRED_SEEN`` (#5552
#: review): unknown time never counts as a missing check's grace, nor the reverse.
REQUIRED_UNKNOWN = "required_unknown"
#: The entry's current back-off, in seconds, for a required-check read that gave no answer.
REQUIRED_RETRY = "required_retry"
#: How long a required check may stay unreported (or unknown) before its agent is told and the
#: Work leaves the merge queue (#5536): a CI that took the event posts ``pending`` in seconds.
REQUIRED_GRACE_S = merge_checks.GRACE.total_seconds()
#: The first and the longest wait before a required-check read that gave no answer is made
#: again (#5536).
REQUIRED_RETRY_FIRST_S = 60.0
REQUIRED_RETRY_MAX_S = 600.0
#: Its own timer, beside the Work's main one, so neither replaces the other (#4847, #5536).
REQUIRED_SLOT = "required"
#: The status line words for a required check that has not reported (#5536).
REQUIRED_WAIT_WORDS = "waiting for its required check {names} to start"
REQUIRED_NEVER_WORDS = (
    "required check {names} never started; push an empty commit or re-run its CI"
)
REQUIRED_UNKNOWN_WORDS = "its required checks could not be confirmed; looking again"
#: The one message per head once a required check is past its grace (#5536).
REQUIRED_TEXT = (
    "AgentDeck: {ref}'s required check {names} never started at {head} (its CI likely missed"
    " the event), so GitHub will not merge it. Push an empty commit"
    ' (`git commit --allow-empty -m "Re-run CI"`) to start it again, or ask a person to re-run'
    " it."
)
#: The release entry's ``ref@head -> first seen`` for checks pending with no start time GitHub
#: gave (#4328 review): kept only while each still reads pending, so a re-run starts afresh.
PENDING_SEEN = "pending_seen"
#: How a status line says it: only a person moves it, by re-running that CI or merging by hand.
CHECKS_NEVER_REPORTED_WORDS = (
    "held: its checks never reported (pending over an hour); re-run its CI or merge by hand"
)
#: The one message to a Work's agent when a pull request conflicts with its base (#4217), once
#: per head, whether the deck found it before offering Merge or while merging.
CONFLICT_TEXT = (
    "AgentDeck: {ref} conflicts with its base at {head}, so it cannot merge. Merge the base"
    " in, resolve the conflict, verify, push, and mark it ready again."
)
#: Added when the head that conflicts is one the owner shipped with Ship now (#4576): a base
#: merge that leaves its code as it was keeps that pass, so no new review is needed.
SHIP_CONFLICT_TEXT = (
    " The owner shipped this commit with Ship now: resolve it with a merge commit of the base"
    " only (`git merge`, no rebase) and push nothing else, keeping its code changes as they"
    " are. Then the Ship now pass carries over to the merge and no new review starts; any"
    " other code change is reviewed again. A person's Merge press, where one is needed, is"
    " separate: it can stand only if the merge changes nothing in the pull request's diff, or"
    " is one merge commit that leaves every file as it was and undoes nothing of the base;"
    " otherwise the deck tells you they must press Merge again."
)

#: The one message to a Work's agent once its pull requests wait only for a person's Merge
#: (#3199): that person reads the Work's summary first, so its evidence must be the final one.
READY_TEXT = (
    "AgentDeck: ready for merge: {refs}. Its review passed and its tests are green at that"
    " head (or its review alone proves it), so only a person's Merge is left. That person"
    " reads this Work's summary before pressing Merge, so rewrite its `correctness` part"
    " now, in Finnish like the rest, with the final evidence: the review, the test run or CI"
    " build, and the head commit."
    " Send the whole record again, all five parts, in one"
    " `PUT $AGENTDECK_URL/api/sessions/<your session key>/work-resolution`."
    " Change nothing else."
)
#: How a reviewer marks a problem that came back after a fix (#4208): the earlier findings, their
#: patches and the one question they all answer. On store#3943 the agent was asked twice whether
#: to accept such a problem and recommended one more narrow fix both times; on issues#796 it
#: answered three escalations itself with three more patches. The owner chose (#4476) that the
#: agent writes a redesign at once and asks them to approve it before building it; the design
#: comment also holds code review until the deck's design reviewer passes it (#4332). A narrow
#: fix is the fourth choice (#4762): 34 of #4757's 48 design findings named a case a few lines
#: closed, so the owner may pick it, and the agent then withdraws the redesign.
#: Simplify is the fifth (#4809), and the agent first estimates how often a year the case
#: happens, from one read of real data where it can: in one Work a recommended 120-line
#: redesign, past two design reviews, met a case production had never had, and the owner
#: picked removing 60 lines instead.
#: For a case of about none a year the owner chose that the agent asks before writing the
#: redesign at all (#4809), lifting #4762's always-written redesign for that case alone.
DESIGN_FINDING_MARK = "Design finding:"
#: A finding line a reviewer marked as a design finding, however it dressed the mark: a list
#: number, bullet or heading, bold, plural, and a note in brackets before the colon (one
#: reviewer sent ``1. **Design finding (safety), `file:line`**``). Quoted lines (``>``), prose
#: ("Design finding procedure ...") and "Design finding: none" are not findings.
_DESIGN_FINDING_RE = re.compile(
    r"^[ \t]*(?:#+[ \t]*|[-*+][ \t]+(?:\[[ xX]?\][ \t]*)?)?[*_`\[]{0,3}[ \t]*"
    r"(?:\d+[.)][ \t]*)?[*_`\[]{0,3}[ \t]*design[- ]findings?[*_`\]]{0,3}[ \t]*"
    r"(?:(?<=[*_`\]])|(?=[:(,\u2014-]))(?![: \t\u2014-]*(?:none|n/?a)\b)",
    re.IGNORECASE | re.MULTILINE,
)


def _one_commit(one: str, other: str) -> bool:
    """Whether two commit ids, either of them abbreviated to at least 7, name one commit."""
    one, other = (one or "").lower(), (other or "").lower()
    return min(len(one), len(other)) >= 7 and (one.startswith(other) or other.startswith(one))


def has_design_finding(text: str) -> bool:
    """Whether findings ``text`` holds a design finding (#4858): one asks for a redesign the
    owner approves first, so the round it is in is never a minor or no-code one."""
    return bool(_DESIGN_FINDING_RE.search(text or ""))


#: Ends ``SIBLING_SWEEP_ASK`` (#4497): a finding that comes back is fixed at the cause it
#: shares with the earlier one. In #4490's 16 costliest Works, fixes that brought a flaw back
#: cost 47 rounds; #4360 patched one text-and-time match four times before its shared cause
#: was fixed. A repeat the reviewer marks as a design finding follows ``DESIGN_FINDING_ASK``
#: instead (#4497 helper checks): a redesign the owner approves, not a code change at once.
SHARED_CAUSE_ASK = (
    "When a finding repeats an earlier round's finding (the same flaw, or the same code or"
    " mechanism flagged again), fix the cause they share, not only the place named, and say in"
    " your reply which cause that was; a finding whose line starts"
    f' "{DESIGN_FINDING_MARK}" is not fixed this way: the owner picks how it is answered'
    " first, unless it is a rare case left as it is."
)
#: The one message to a Work's agent once its last open pull request merged (#3141): check the
#: change live, then record the result, which the Work's status line and its Finish read.
LIVE_CHECK_TEXT = (
    "AgentDeck: {refs} merged. Check that it works live now. {deploy} Then check the change"
    " yourself with what you can reach: try it in the live app the way a person would use it,"
    " or read production's logs, Sentry, its data or its API. When you can make the changed"
    " path run yourself (start a test or trial job, load the page, call the endpoint), run it"
    " now and check that run: wait for real use only for what you cannot start yourself"
    " (#4309). When the changed path is a scheduled or nightly job, do not register a time"
    " wait for its schedule: offer to run that job once now in production, the repository's"
    " own way (its guide, a saved Mac script, or a Mac command such as `kubectl create job"
    " --from=cronjob/<name> <name>-manual-<date>`), run it only once the person allowed it,"
    " then check that run. A Mac request that answers `pending` is allowed by its tap, so"
    " name the job and the merged pull request in it and post its approval link; before any"
    " other route, a Mac script marked safe included (`scripts.json` says which: it starts"
    " with no tap), ask the person"
    " to allow that run once with your question tool. First check that the job is not"
    " already running, so the two runs do not overlap"
    " (#4320). Unit tests and a deploy alone do not prove a fix: for a backend or Sentry fix"
    " whose path you cannot start, look in production now for the evidence. Once that first"
    " check passes and a command can tell the problem is back (the error recurs, the job fails,"
    " the number is wrong again), register a `watch` wake-on of about 3 days with that command"
    " (`GET $AGENTDECK_URL/api/guide/waits` gives its body), record `verified` and close the"
    " issue: the deck runs the command, and reopens the issue and messages you only if the"
    " problem comes back (#4466). Only when you need to see the fixed path run, or a result no"
    " command can judge, register a time wait (about a day), with a `check` command when one"
    " can tell (the deck then wakes you only when it finds it). If no evidence shows in 3 days"
    " because the path simply did not run, record `verified`, say no evidence showed, and"
    " close (#4210). When only the owner's Mac reaches"
    " the evidence, propose a read-only Mac command (reading a log or the database) as the last"
    " resort, once Sentry, the log service and your data tools are not enough. Post what you"
    " checked on the issue (with a screenshot if it shows in the UI), and record the result"
    " with `PUT $AGENTDECK_URL/api/sessions/<your session key>/live-check` and"
    ' `{{"result": "verified" | "failed" | "nothing_to_check" | "not_live" | "needs_person",'
    ' "note": "<one line>"}}`. Record `verified` only once every one of them runs live; if any'
    " is merged but not running yet, record `not_live` and name it, which keeps the Work open"
    " (#3220). Once you record `verified`, close the issue yourself with a one-line summary;"
    " do not ask anyone whether to close it (#3437). When the repository's guide says how to"
    " open a page behind a login (such as a staging copy with production data and a test"
    " login), open it that way and look before you record: only look, change no data, and"
    " use no login the guide does not name (#5329). When the deploy, the logs"
    " or the data"
    " show it works and only a look at a page you cannot open is left (one behind a"
    " production login), record `verified` and name in the note what you could not see"
    " (#5325). Record `needs_person` only for what a person alone can judge (voice, sound,"
    " touch or flicker on their own phone) or a try that changes real data or needs another"
    " person, with a note saying what to try, and end your turn with no question: the"
    " Work then waits for a try outside Needs you, and the person's Works, close finishes it"
    " (#4210). If a person asked for more work on the issue after the merge, record `verified`"
    " all the same, keep the issue open and carry on with that work (#3905). If a step the"
    " issue needs is left for a person to do (switch on a key, type a password), also record"
    " `verified` and keep the issue open, and make that step the question in your reply's last"
    " paragraph, which shows the Work as Needs you (#4151); trying it is not such a step. Work"
    " moved to another filed issue is not left: link it when you close. If it failed, reopen"
    " the issue, say there what failed, and fix it in a new pull request."
)
#: The live check of a merge that changes only tests or docs (#4500,
#: ``live_check_scope.docs_only``): nothing runs differently live, so no deploy wait and no
#: probe. ``{close}`` is ``DOCS_ONLY_CLOSE``, or "" when a Ship now addition keeps it open.
DOCS_ONLY_TEXT = (
    "AgentDeck: {refs} merged. It changes only tests or docs, so nothing runs differently"
    " live, and there is no deploy to wait for. Record the live check with"
    " `PUT $AGENTDECK_URL/api/sessions/<your session key>/live-check` and"
    ' `{{"result": "nothing_to_check", "note": "<one line naming the files, under 500'
    ' characters>"}}`{close}.'
)
DOCS_ONLY_CLOSE = (
    ", then close the issue yourself with a one-line summary; do not ask anyone whether to"
    " close it (#3437). If a person asked for more work on the issue after the merge, keep"
    " it open and carry on with that work (#3905). If a step the issue needs is left for a"
    " person to do (switch on a key, type a password), keep the issue open and make that step"
    " the question in your reply's last paragraph (#4151)"
)
#: A part of an epic merged into the epic's branch (#5238, plan in #5236): nothing deploys that
#: branch, so no deploy wait and no live check; the change goes live with the epic's one
#: release to master. The Work waits for it (``epic_waits``), and is asked to check live then.
EPIC_PART_TEXT = (
    "AgentDeck: {refs} merged into the epic branch {branches}, not the default branch. No"
    " deploy follows this merge: the change goes live with the epic's release, one pull"
    " request from that branch to the default branch, whose merge is checked live then. Do"
    " not wait for a deploy and do not check it live now. A check of the epic branch on a"
    " staging copy is optional: only when the repository guide has one and the change is"
    " worth seeing there (in this deck, the staging script's `deploy origin/<the epic"
    " branch>`); if it shows the change broken, fix it in a new pull request into the same"
    " epic branch before you go on. Leave the issue open and record no live check: the Work"
    " waits for the release, and the deck asks you to check the change live once it merged"
    " (#5269). End your turn now."
)
#: Added to the batch's live-check message for an epic part merged beside other pull requests
#: (#5240 review): the message, its deploy wait and its close stay the others'.
EPIC_BESIDE_TEXT = (
    " {refs} merged into the epic branch {branches} instead: no deploy follows it, and it goes"
    " live with the epic's release, so leave it out of this live check. The result you record"
    " is for the others; keep the issue open, as the deck asks for that one's live check once"
    " the release merged (#5269)."
)
#: Added when the deck could not read a merged pull request (#5240 review): its base unknown,
#: it might be an epic part whose deploy never comes.
UNREAD_BASE_TEXT = (
    " The deck could not read {refs}: first check its base (`gh pr view <pr> --json"
    " baseRefName`). If it merged into an epic branch (`epic/<n>`), no deploy follows it: wait"
    " for none, leave it out of the live check and keep the issue open."
)
#: The live check of any other merge into this deck (#4500): a short one. #4489 found the
#: cost in a few long checks, while the one live-only fault (#4474) showed on real use after
#: a short probe passed. So: one run of the changed path, no staging by hand, a wait for
#: real use when the probe shows nothing, and ``verified`` still only once the path ran.
DECK_SHORT_TEXT = (
    "AgentDeck: {refs} merged. Check that it works live now, in a short check of about 10"
    " tool calls (#4500). {deploy}{processes}{skills} Then make the changed path run once"
    " yourself and check that run (#4309): one request to the endpoint, one page load with a"
    " screenshot cropped to the change, or one log line or database row it writes. Do not"
    " stage a path only real use starts: no throwaway pull requests, seeded rows or fake"
    " webhooks. At about 10 calls, stop and record by what you have, with"
    " `PUT $AGENTDECK_URL/api/sessions/<your session key>/live-check` and"
    ' `{{"result": "verified" | "failed" | "not_live" | "needs_person", "note": "<one line>"}}`.'
    " The path ran and works: `verified`; when a command can tell the problem is back, first"
    " register a `watch` wake-on of about 3 days with it (`GET $AGENTDECK_URL/api/guide/waits`"
    " gives its body), and the deck reopens the issue if it comes back (#4466). Merged but"
    " not running yet: `not_live`, naming what (#3220). The probe could not make the path"
    " run, or its result does not show whether it works: record nothing yet, register a"
    " time wait with a `check` command that finds the path's next real run (or a `watch`"
    " when a command can tell the fault), end the turn, and check that run when it wakes"
    " you; if no evidence shows in 3 days because the path did not run, record `verified`"
    " and say no evidence showed (#4210). A page behind a login that the repository's guide"
    " says how to open (such as a staging copy with production data and a test login): open"
    " it and look; only look, change no data, and use no login the guide does not name"
    " (#5329)."
    " Only a look at a page you cannot open is left:"
    " `verified`, naming in the note what you could not see (#5325). Only a person's senses"
    " or phone can judge it (voice, sound, touch, flicker), or the try changes real data or"
    " needs another person: `needs_person` with a note saying what to try, and end your turn"
    " with no question (#4210). Post what you"
    " checked on the issue in one comment. Once you record `verified`, close the issue"
    " yourself with a one-line summary; do not ask anyone whether to close it (#3437). If a"
    " person asked for more work on the issue after the merge, record `verified` all the"
    " same, keep the issue open and carry on with that work (#3905). If a step the issue"
    " needs is left for a person to do (switch on a key, type a password), also record"
    " `verified`, keep the issue open, and make that step the question in your reply's last"
    " paragraph (#4151); trying it is not such a step. If it failed, record `failed`, reopen"
    " the issue, say there what failed, and fix it in a new pull request."
)
#: ``{processes}`` of ``DECK_SHORT_TEXT``, from ``live_check_scope.loading_processes``.
PROCESSES_TEXT = (
    " It changes code the {names}: confirm {which} restarted after the merge (start time)"
    " before you probe (#2835)."
)
PROCESSES_UNREAD_TEXT = (
    " The deck could not read which process loads it: before you probe, confirm that each"
    " of the web, services and runtime processes the change touches restarted after the"
    " merge (their start times, #2835)."
)
#: ``{skills}``: a merge the deploy's skills install carries to every agent (#4500).
SKILLS_TEXT = (
    " It changes what the deploy installs into every agent (bundled skills or the lessons):"
    " confirm the deploy's `deploy.log` (in `$AGENTDECK_DEPLOY_STATE`, by default"
    " `~/.local/share/agentdeck/deploy/`) says `deployed bundled skills at <sha>`, where"
    " `<sha>` is the merge commit or a later master commit that contains it (one deploy can"
    " carry several merges; `git merge-base --is-ancestor <merge> <sha>` tells)."
)
#: Also in ``{skills}``: a merge into the poller, the deploy or a service unit, which a deploy
#: can break with no page showing it (#4500 helper checks).
DEPLOY_TEXT = (
    " It changes the poller, the deploy or a service unit: confirm the deploy's `deploy.log`"
    " shows the deploy of this merge finished with no refusal, and for the poller its next"
    " cycle in its own log."
)
#: Part of ``SIBLING_SWEEP_ASK`` and ``MINOR_TEXT``, so every message that asks for a code fix
#: carries it (#4499, from #4492):
#: the fixes that swapped one mechanism for another drew their later bugs from the new call's
#: own defaults, which nobody had looked up.
OUTSIDE_DEFAULTS_ASK = (
    "If your fix starts calling an outside API, library or operating-system feature it did not"
    " call before, look up that call's defaults first (timeouts, retries, caching, limits,"
    " encodings), and say in your reply which defaults you checked and why each fits."
)
#: In every message that asks a Work's agent to fix review findings or a design gap (#4802):
#: on #1607 four guards added for design gaps duplicated checks the code already had.
EXISTING_GUARD_ASK = (
    "Before you add a guard for a gap or finding, look for one the code already has. If an"
    " existing check already refuses or handles that case, add no second one: answer"
    ' "already covered: <file:line>, <test>", with a test that shows it (add the test if'
    " none does), in your reply and in the pull request body, where the code review checks"
    " that line."
)
#: What makes a finding a rare case, for the reviewer and the agent (#3574). Widened in #5144 to the
#: rule the Work's agent uses to recommend "Accept as is" (``ACCEPT_RECOMMEND``): in 11 rounds
#: the owner accepted as is on 2026-12-03..05, 4 (6 findings) were rare cases with no data,
#: security or money at stake, each sent as a design finding and asked about, because the old
#: test named only failures and races. Since #5732 a fault under once a year is one on the
#: shared rule alone (``rare_fault``), small sums of money included; the harmless test stays for
#: one that happens up to a few times a year.
EDGE_CASE_TEST = (
    LEAVE_TEST
    + "; or it happens a few times a year at most and does no real harm (it cannot lose or"
    " corrupt data, leak personal data, weaken security or lose money, reaches no person (sends"
    " or posts nothing) and is not the owner's call)"
)
#: Put before "push" in every message that asks a Work's agent to fix review findings
#: (#4406, #4430): 37 later-round findings in five days were the same flaw at another place,
#: and a sweep of real fix commits found 6 of 10 of them in about a minute each.
#: Opens with the price of a round (#5506, the owner's pick): since #5420 every review runs on
#: the Codex week, and 1,000 of 1,628 rounds on 1-14 Dec 2026 came after a fix (counted from
#: ``review_events_kept`` on #5506).
SIBLING_SWEEP_ASK = (
    "A push that needs a new review costs a full paid review whatever its size. An eligible"
    " fix after a minor or no-code verdict can skip that review. Cover each finding's"
    " variants in this one push to avoid paying for another round. This is not for a design"
    " finding, however it is marked (the owner picks how it is answered first), nor for a"
    " rare case, one where " + EDGE_CASE_TEST + " (list it as a known limit, not fixed)."
    " One your session guide says to ask the user about is not fixed before they answer."
    " Before you push, look for the same"
    " flaw elsewhere: in other"
    " places, inputs and states the code reaches, and in your own fix. Fix only the cases"
    " you confirm with a test or a concrete code path, and name them in the commit message."
    " For each bug you fix, check the patched code against the reported case and one plausible"
    " variant per shared cause. Change the route, input or timing most likely to bypass the fix."
    " Check the actual outcome (e.g. zero writes even with an earlier update pending), not"
    " just the guard or exit status. Reuse tests. In the walkthrough give the assertion and"
    " result or explain the gap. If no distinct variant applies, skip it."
    " " + SHARED_CAUSE_ASK + " " + OUTSIDE_DEFAULTS_ASK + " " + EXISTING_GUARD_ASK
)
#: Added to ``LIVE_CHECK_TEXT`` when a merged pull request shipped with Ship now (#4212
#: review): its findings are this Work's to fix, so recording the live check must not close it.
SHIPPED_LIVE_CHECK = (
    " But {refs} shipped with Ship now, its review findings left to fix in this same Work,"
    " and that fix has not merged yet: record the live check as above, then keep the issue"
    " open, whatever the result. Fix those findings in a pull request for this issue. "
    + SIBLING_SWEEP_ASK
    + ' Register it with `"fixes": "<the shipped pull request>"` (POST …/pull-requests) unless'
    " the deck already named it. Close the issue only once that fix has merged and its own"
    " live check is recorded. If that fix is a draft kept until this merge, merge its base"
    " into it now and mark it ready. If the owner chooses to leave those findings as shipped,"
    " with no fix, record it with `review-accepted` on the shipped pull request, quoting"
    " their decision as posted on the issue; then the issue may close once the live check"
    " is verified."
)
FINAL_DECIDES = "Use the final review decision on the Work page"
#: Added instead when the deck could not read what this Work shipped with Ship now (#4212
#: review): unknown is not "nothing left", so the close is not authorized.
SHIPPED_UNREAD_LIVE_CHECK = (
    " The deck could not read whether this Work shipped a pull request with Ship now whose"
    " review findings are still to fix: record the live check as above, but before closing"
    " the issue, check the Work's pull requests yourself and keep it open while any shipped"
    " one's findings are unfixed."
)
#: This deck's own repository, whose merges its deploy timer ships (``work_bugs.HOME``). Spelled
#: here rather than imported: ``work_bugs`` reaches most of the deck, and this module is loaded
#: by every test through ``poller_ops``.
DECK_REPOSITORY = "eerovil/agentdeck"
#: How the merged change reaches production, by where it merged (``deploy_sentence``).
DECK_DEPLOY_TEXT = (
    "This deck deploys it by itself within minutes: register a wake-on with"
    ' `{"deck_deploy": "<the merge commit>"}` (`gh pr view <pr> --json mergeCommit`) and end'
    " the turn; it wakes you once the running deck includes it."
)
AUTO_DEPLOY_TEXT = (
    "Its production deploy follows the merge: register a `deployment` wake-on for {repos} and"
    " end the turn; its reply shows the latest deploy the deck has seen. Or follow the"
    " repository guide's deploy check. Do not read the GitHub deployments API: the AgentDeck"
    " App cannot read it in every organization."
)
NO_DEPLOY_TEXT = (
    "Nothing on this host watches its deploy: follow the repository guide to see when it is"
    " live. If it is not running yet because it only takes effect at a later deploy (done by"
    " hand, or another repository's deploy applies it, as a chart or infra repository's change"
    " does), do not wait for that next deploy, and do not just mention it as a step someone"
    " could take: redeploy it now through the route the repository guide gives (#4320)."
    " If that deploy is done from the boss's Mac, switch the Mac tool on (free, no tap) and"
    " ask for that repository's production deploy script by name, naming the merged pull"
    " request in the explanation. One that needs approval answers `pending`, so post its"
    " approval link: its tap is the person's yes (#4285). A script marked safe starts at once,"
    " with no tap, so before you request it, ask the person to allow that one deploy once"
    " with your question tool: every production deploy is asked first (#4320). If the route"
    " is one your own tools refuse for production (a Drone promote, which the `drone` helper"
    " refuses), a yes does not make the tool do it: use the Mac deploy script if there is"
    " one, or ask the person to make that promote themselves, naming the repository, build"
    " and target, and follow its outcome. Before you"
    " redeploy, check that it will not cut a running job (a cron job mid-run, an import):"
    " wait for it to finish first. Wait for the outcome, then check the change live"
    " as below. One that waits on a deploy by hand is `not_live` until it runs;"
    " `nothing_to_check` is only for a change with no live behaviour at all."
)

#: Said in place of ``deploy_sentence`` when the deck registered the deploy waits itself
#: (#4253): the live-check request then rides on the wait, and reaches the chat once it lands.
DEPLOY_WAITED_TEXT = (
    "The deck registered the wait for its deploy when it merged, and this message is that"
    " wait's answer: it is live now."
)
#: The one sentence the deck appends to a ready Work's summary (#4253), in Finnish as the rest
#: of the summary is, in place of asking the agent to rewrite it (``READY_TEXT``).
EVIDENCE_TEXT = (
    "Pakka tarkisti ennen yhdistämistä: katselmointi hyväksyi muutoksen ja testit ovat"
    " vihreät samassa commitissa (tai katselmointi yksin todistaa sen): {refs}."
)

_GREEN = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_RED = frozenset(
    {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}
)


@dataclass(frozen=True)
class Pull:
    """One pull request as GitHub has it now."""

    ref: str  # lowercased owner/repo#n
    state: str = ""  # OPEN, CLOSED, MERGED
    draft: bool = False
    head: str = ""
    mergeable: str = ""  # MERGEABLE, CONFLICTING, UNKNOWN
    merge_state: str = ""  # CLEAN, BEHIND, BLOCKED, DIRTY, ...
    checks: str = ""  # green, red, pending, none
    #: When the oldest check still pending started, as epoch seconds; ``None`` when none is
    #: pending or GitHub gave no time (#4328).
    pending_since: float | None = None
    #: Commits the base has that the head lacks (the Poller's ``behind_by``, #2101); ``None``
    #: when the comparison could not be read, which is never "up to date".
    behind_by: int | None = 0
    base: str = ""  # the branch it merges into, as GitHub names it
    #: The branch it merges from, as GitHub names it; an ``epic/<n>`` head is an epic's
    #: release when its base is the default branch (#5239).
    head_branch: str = ""
    #: The commit its merge made on the base, lowercased; "" until it merged or when unread.
    merge_commit: str = ""
    #: Its head lives in a fork; unread reads as one, which keeps an epic part's press (#5260).
    cross: bool = True
    #: When it merged, as epoch seconds; ``None`` until then or when unread (#5304).
    merged_at: float | None = None
    #: The base's required checks with no report at this head (#5536): its ``checks`` then
    #: read ``pending``. Set by the release's own live read, never by ``read_pull``.
    required_missing: tuple[str, ...] = ()
    #: That live read gave no whole answer about this head and base (#5536): never green.
    required_unknown: bool = False
    ci_since: float = 0
    ci_id: str = ""

    def rerun_target(self) -> dict[str, str]:
        return {"branch": self.head_branch} if self.head_branch and not self.cross else {}

    @property
    def required_held(self) -> bool:
        """A required check is missing at this head, or whether one is cannot be known."""
        return bool(self.required_missing) or self.required_unknown

    @property
    def conflicting(self) -> bool:
        """GitHub says this head conflicts with its base: nothing can merge it as it is."""
        return self.mergeable == "CONFLICTING" or self.merge_state == "DIRTY"

    @property
    def behind(self) -> bool:
        """Behind its base, read as the Poller's ``classify_pr`` reads it."""
        return self.merge_state == "BEHIND" or (self.behind_by or 0) > 0

    @property
    def repository(self) -> str:
        return self.ref.partition("#")[0]

    @property
    def number(self) -> int:
        return int(self.ref.partition("#")[2])


#: The light path's command where a repository names none (#4399).
LIGHT_SCRIPT = ("bin/test.sh",)


def command_text(command: Iterable[str]) -> str:
    """A command as the chat should type it (#5068)."""
    import shlex

    return shlex.join(list(command))


@dataclass(frozen=True)
class Policy:
    """What a project's manifest says about merging (``poller_ops.release_policies``)."""

    auto_release: bool = False
    merge_method: str = "merge"
    review_only: frozenset[str] = frozenset()  # lowercased owner/repo
    github_checks: frozenset[str] = frozenset()
    #: Verification-job repositories whose GitHub checks must also be present and green
    #: (``github_checks_required``, #3919): no reported check is not a pass there.
    checks_required: frozenset[str] = frozenset()
    #: The manifest's ``[authorization]`` slot (``authorization.parse_policy``): who holds
    #: Release, by allowlist or by GitHub permission at the tier's role bar. ``None`` admits no
    #: login, only the deck's own reviewer.
    authorization: object | None = None
    #: The manifest's ``spec_only_label``: a Work carrying it is a spec, never merged (D12).
    spec_only_label: str = ""
    #: The repositories whose merges deploy by themselves (``auto_deploys``), lowercased
    #: ``owner/repo``: the message after a merge says how to wait for that deploy (#3141).
    deploys: frozenset[str] = frozenset()
    #: The production deploy's name in each of ``deploys`` that gives one (``[[repos]]
    #: deploy_name``, #4445), by lowercased ``owner/repo``: the deck's deploy wait on a merge
    #: there is named by it, so it reads commit statuses and counts a later deploy containing
    #: the merge.
    deploy_names: tuple[tuple[str, str], ...] = ()
    #: The manifest's ``[staging]`` (#3180): its branch copies (``StagingSite``), and the
    #: repositories, lowercased ``owner/repo``, that deploy into them.
    staging: object | None = None
    staging_repos: frozenset[str] = frozenset()
    #: The manifest's ``[testing] marker`` (#5109): the newest ``<!-- <marker>=<email> -->`` the
    #: deck's own account posted on a Work's issue hands it to that person for testing, and an
    #: empty value takes it back. ``""`` when the project hands nothing over.
    testing_marker: str = ""
    #: The repositories that merge on their own (``[[repos]] auto_release = true``, #4172),
    #: lowercased ``owner/repo``, in a project whose own ``auto_release`` is off: a pass there
    #: merges with nobody pressing Merge, while the project's other repositories still wait.
    auto_release_repos: frozenset[str] = frozenset()
    #: The repositories whose pre-review-done also checks the tests (``[[repos]] check_tests
    #: = true``, #4326), lowercased ``owner/repo``: read by the router, not the release.
    tests_checked: frozenset[str] = frozenset()
    #: The label kept on a Work's issue while every pull request registered for it has
    #: merged (``[[repos]] published_label``, #4794), by lowercased ``owner/repo`` of the
    #: issue: read by the router's ``work_published``, not the release.
    published_labels: tuple[tuple[str, str], ...] = ()
    #: The repositories with lighter review outside their guarded code (#4399): ``(lowercased
    #: owner/repo, guarded list's path, review point limit, checkout on this host or "")``.
    light_review: tuple[tuple[str, str, int, str], ...] = ()
    #: The repositories that name their pull-request test command (``[[repos]]
    #: test_command``, #5068): ``(lowercased owner/repo, command)``. After a base update the
    #: deck runs it itself, and a light pull request merges on it in place of ``bin/test.sh``.
    test_commands: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: The manifest's ``[policy] review_strictness`` (#5344): one of ``REVIEW_STRICTNESS``.
    review_strictness: str = "strict"

    def test_command(self, repository: str) -> tuple[str, ...]:
        """The command ``repository`` names for its pull requests, ``()`` when none (#5068)."""
        return dict(self.test_commands).get(repository.lower(), ())

    def light_command(self, repository: str) -> tuple[str, ...]:
        """The command a light pull request in ``repository`` merges on (#4399, #5068)."""
        return self.test_command(repository) or LIGHT_SCRIPT

    def light_commands(self, repository: str) -> tuple[tuple[str, ...], ...]:
        """Every command whose run counts for a light head there: the named one and plain
        ``bin/test.sh``, the stronger run (#5068 design). The deck's own rerun of a bare
        ``pytest`` goes through ``uv run`` in its fresh checkout, so that form counts too."""
        from .jobs import _fresh_checkout_command

        named = self.light_command(repository)
        fresh = tuple(_fresh_checkout_command(list(named)) or named)
        return tuple(dict.fromkeys((named, fresh, LIGHT_SCRIPT)))

    def light(self, repository: str) -> tuple[str, int, str] | None:
        """``(guarded path, limit, checkout)`` where lighter review is on, else ``None``."""
        wanted = repository.lower()
        for repo, path, limit, checkout in self.light_review:
            if repo == wanted:
                return path, limit, checkout
        return None

    def merges_itself(self, pulls: Iterable[str]) -> bool:
        """Do these pull requests (``owner/repo#n``) merge with nobody pressing Merge (#4172)?

        Yes on a project that merges on its own; otherwise only when there is at least one and
        every one is in a repository that does. A press is per Work, so one pull request that
        needs it holds the Work's others too.
        """
        if self.auto_release:
            return True
        repositories = {str(pull).partition("#")[0].lower() for pull in pulls}
        return bool(repositories) and repositories <= self.auto_release_repos

    def for_pulls(self, pulls: Iterable[str]) -> Policy:
        """This policy with ``auto_release`` as it holds for these pull requests (#4172)."""
        merges = self.merges_itself(pulls)
        return self if merges == self.auto_release else replace(self, auto_release=merges)


NEEDS_PASS = "needs_pass"
#: The words of the release's hold on a pull request no review passed at its head.
NO_PASS = " has no review pass at "
#: The deck's base update of a passed head waits for the router to carry that pass over: the
#: pull request keeps its place in line meanwhile (#5526).
CARRY_WAIT = "'s review pass is being carried to the base update at "
#: ``{ref: {"head", "until"}}``: this look's pull requests that keep their place for a carry.
WAITING_CARRY = "waiting_carry"
#: What a pull request in a carry wait lacks in the Work's hold line (#5526).
CARRY_LACKS = "review pass being carried to its base update"
#: ``{ref: [head, bool]}``: whether that head is one merge on top of the updated head.
CARRY_HEADS = "carry_heads"
#: Whether the tests of the head ``NO_PASS`` stopped at were green, from the look that stopped
#: there; ``_note_hold`` keeps it on that hold as ``green`` (#4579).
UNREVIEWED_GREEN = "unreviewed_green"
#: The open pull requests whose review waits on their agent's ``pre-review-done`` this look
#: (#4589); ``_note_hold`` words a ``NO_PASS`` hold at one of them so.
PRE_REVIEW_OWED = "pre_review_owed"
#: Set by a look that got past the holds that keep the chat quiet (a holding label,
#: a Ship now press, its agent's turn): only then is it told it owes ``pre-review-done``.
#: Read and dropped by ``_evaluate`` in the same look.
PRE_REVIEW_SAYABLE = "pre_review_sayable"
#: What a pull request lacks while its review waits on its agent's checklist (#4589).
PRE_REVIEW_WORDS = "its review waits on its agent's pre-review-done"
#: What it lacks instead while the Work's design review runs or waits (#4781): no
#: ``PRE_REVIEW_HOLD_TEXT`` goes then, as ``pre-review-done`` would be refused until it passes.
DESIGN_WAIT_WORDS = "its review waits on the Work's design review"
#: How long the chat must read idle, with a head's checklist owed, before
#: ``PRE_REVIEW_HOLD_TEXT`` goes (#4847). The checklist reaches the chat as its last turn
#: ends (later than it was noted, when it queued behind that turn), and the look that turn's
#: end starts read the chat idle before its new turn showed: the agent was told it owed
#: ``pre-review-done`` seconds after the checklist, on every round of one pull request, while
#: it was calling it. So the wait runs from the first look that read the chat idle, not from
#: the checklist's note, and a look that reads it busy starts it again.
PRE_REVIEW_GRACE_S = 60.0
#: ``{"<ref>@<head>": epoch}``: when a look first read the chat idle with that checklist owed.
PRE_REVIEW_IDLE = "pre_review_idle"
#: Set by a look that held the reminder for an open question box (#5201): a chat move that
#: finds the box closed and the chat idle looks again, as ``waiting_turn`` does for a turn.
#: A box answered starts a turn no look may have read busy, so ``waiting_turn`` is not set.
WAITING_ANSWER = "waiting_answer"
#: The one message to a Work's agent whose turn ended with a pull request's review waiting on
#: its ``pre-review-done`` (#4589). One pull request's checklist was printed in a ``gh pr
#: ready`` reply among others, its agent waited on a deploy, and its sibling, reviewed and
#: green, sat unmerged with nothing telling the chat why. Once per head.
PRE_REVIEW_HOLD_TEXT = (
    "AgentDeck: the review of {ref} at {head} has not started: it waits on you. Read its"
    " pre-review checklist in this chat. No review runs until you go through it and call"
    " `POST $AGENTDECK_URL/api/sessions/<session-key>/pre-review-done` with"
    ' `{{"pull_request": "{ref}", "prepare": true}}`. Check the head, then replace prepare'
    " with the returned action and POST again. Reuse that action on retry."
    " That is the call after a fix push, not `review-request`,"
    " which asks again at a commit already reviewed.{siblings}"
)
#: Said beside a hold that one pull request's review or tests decide for the others (#4589):
#: the deck merges a Work's open pull requests together, so a reviewed and green one waits.
SIBLINGS_TEXT = (
    " This Work's pull requests merge together, so {names} {verb} for it too, though {pron}"
    " reviewed."
)
#: Beside the call to verify, when another open pull request of the Work has no pass yet.
VERIFY_SIBLINGS_TEXT = (
    " This Work's pull requests merge together, so it also waits for the review of {names}."
)


def _needs_pass(entry: dict, ref: str) -> None:
    """Mark ``ref`` as needing a new review or bench pass at its head this look; the merge
    queue then lets it go whatever its checks say (``_queue_hold``)."""
    needs = entry.setdefault(NEEDS_PASS, [])
    if ref not in needs:
        needs.append(ref)


def light_hold_words(verdict: str, cases: Iterable[str]) -> str:
    """What holds a light pull request on its bench verdict (#4399)."""
    if verdict == "pending":
        named = ", ".join(cases)
        return f"waits for its bench verdict (pending: {named or 'master'})"
    if verdict == "unrun":
        return "has a bench verdict that could not run"
    if verdict == "worse":
        return "has a bench verdict of worse; its agent calls pre-review-done for a review"
    if verdict == "running":
        return "waits for its bench verdict (running)"
    if verdict == "limit":
        return (
            "no longer merges light (the review point is reached); its agent calls pre-review-done"
        )
    return "waits for its bench verdict"


def deploy_sentence(policy: Policy, refs: Iterable[str]) -> str:
    """How the agent waits for each of ``refs``' merges to go live, for ``LIVE_CHECK_TEXT``.

    One sentence per way of deploying, naming its pull requests (#3220): one sentence for the
    lot told #3192's agent that this deck deploys a connector it never runs.
    """
    ways: dict[str, list[str]] = {}
    for ref in sorted(set(refs)):
        repository = ref.partition("#")[0].lower()
        if repository == DECK_REPOSITORY:
            ways.setdefault(DECK_DEPLOY_TEXT, []).append(ref)
        elif repository in policy.deploys:
            ways.setdefault(AUTO_DEPLOY_TEXT, []).append(ref)
        else:
            ways.setdefault(NO_DEPLOY_TEXT, []).append(ref)
    said = []
    for text, pulls in ways.items():
        if text is AUTO_DEPLOY_TEXT:
            repositories = sorted({ref.partition("#")[0].lower() for ref in pulls})
            # A named deploy is the only one the wait takes when it reports as a commit status
            # or a check run (#4662): an unnamed wait never fired on one.
            names = dict(policy.deploy_names)
            text = text.format(
                repos=", ".join(
                    f'{repository} (with `"name": "{names[repository]}"`)'
                    if names.get(repository)
                    else repository
                    for repository in repositories
                )
            )
        said.append(f"{', '.join(pulls)}: {text}")
    return " ".join(said)


#: A deploy's status, not a test's (#4975): Drone's
#: ``continuous-integration/drone/promote/<target>`` and ``.../rollback/<target>``, named for
#: Drone's own promote and rollback events. A promote to staging read pending for good after
#: Drone had finished it, and held the first in a merge queue for hours. Only Drone's own
#: status paths: a check named ``deploy`` or ``ci/rollback/unit`` may well be a test (#4976
#: helper checks and review).
_DEPLOY_CHECK_RE = re.compile(r"^continuous-integration/drone/(?:promote|rollback)/", re.I)


def _not_ci(item: object) -> bool:
    """A rollup entry no merge waits on: the deck's own review check, or a deploy (#4975)."""
    if not isinstance(item, dict):
        return False
    # The deck's own review check is no CI: read as CI it would wait on itself, and tell an
    # agent its tests failed when a review only asked for changes (#4152).
    if review_history.deck_check(item.get("name")):
        return True
    name = item.get("context") or item.get("name")
    return isinstance(name, str) and bool(_DEPLOY_CHECK_RE.search(name.strip()))


def checks_state(rollup: object) -> str:
    """``green``, ``red``, ``pending`` or ``none`` for a ``statusCheckRollup``; the deck's
    review check and deploy statuses are left out (``_not_ci``)."""
    if not isinstance(rollup, list):
        return "none"
    # Deploys alone read ``none`` (#4976 review): a green promote is no passing test, and a
    # repository whose checks gate the merge holds on ``none`` as on no CI at all.
    rollup = [item for item in rollup if not _not_ci(item)]
    if not rollup:
        return "none"
    states = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        value = str(item.get("conclusion") or item.get("state") or "").upper()
        states.append(value)
    if any(value in _RED for value in states):
        return "red"
    if states and all(value in _GREEN for value in states):
        return "green"
    return "pending"


def pending_since(rollup: object) -> float | None:
    """When the oldest still-pending check in a ``statusCheckRollup`` started, as epoch
    seconds; ``None`` when none is pending or none says when (#4328).

    A commit status gives ``startedAt`` (its creation), a check run ``startedAt``; the deck's
    own review check and deploy statuses are left out, as in ``checks_state``.
    """
    if not isinstance(rollup, list):
        return None
    found: list[float] = []
    for item in rollup:
        if not isinstance(item, dict) or _not_ci(item):
            continue
        value = str(item.get("conclusion") or item.get("state") or "").upper()
        if value in _GREEN or value in _RED:
            continue
        stamp = item.get("startedAt") or item.get("createdAt")
        if not isinstance(stamp, str) or not stamp.strip():
            continue
        try:
            when = datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None or when.year < 2000:
            continue  # GitHub's zero time for a run not started yet says nothing
        found.append(when.timestamp())
    return min(found, default=None)


class ProofUnreadable(Exception):
    """The release cannot reconcile retained evidence with the live queue."""


def verifies(
    rows: Iterable[object], work_id: str, commands: Iterable[Iterable[str]] | None = None
) -> bool:
    """Is a verification job of this Work queued or running among the queue's ``rows``?

    The queue's per-Work read answers every unfinished job (``jobs.rows_for_work``), so only
    the ones naming this Work, compared case-folded, count. With ``commands``, only a job of
    exactly one of them (#4401 review, #5068).
    """
    wanted_commands = (
        None if commands is None else {tuple(str(part) for part in c) for c in commands}
    )
    from .jobs import QUEUED, RUNNING, VERIFICATION

    wanted = work_id.strip().casefold()
    return bool(wanted) and any(
        isinstance(row, dict)
        and str(row.get("work_id") or "").strip().casefold() == wanted
        and row.get("purpose") == VERIFICATION
        and (row.get("state") in {QUEUED, RUNNING} or row.get("preparing"))
        and (
            wanted_commands is None
            or tuple(str(part) for part in row.get("command") or []) in wanted_commands
        )
        for row in rows
    )


#: How ``on_verdict`` answers a pass it recorded, and findings about a commit the branch left.
PASS_RECORDED = "review pass recorded for"
#: Why a Ship now pass holds the merge (#4212 review).
SHIP_UNFINISHED = "is not finished; press Ship now again"
#: While the press itself still runs (#4558): pressing again only joins it.
SHIP_UNDER_WAY = "is under way; the Work's agent hears when it ends"
FINDINGS_DROPPED = "findings dropped"
FINAL_RECEIPT = "Evidence recorded for the original final review"
#: What the agent does once the owner settled every finding at a head with no code change
#: (#3828): the review counts as a pass there, with no new review. Asking for a fresh review
#: instead held a head already tested green for a second review round the owner never wanted.
ACCEPTED_ASK = (
    "When their answer settles every finding without a code change, tell the deck so: `POST"
    " $AGENTDECK_URL/api/sessions/<session-key>/review-accepted` with"
    ' `{"pull_request": "<owner/repo#number>", "note": "<their decision>"}`. That review then'
    " counts as a pass at the same commit and no new review runs. A fix you push needs no"
    " request: once its pull request is ready, go through the pre-review checklist the deck"
    " then gives for that commit and call `pre-review-done`, which starts its review."
    " Ask for a fresh review of the same commit (`review-request`) only when you changed"
    " something the reviewer should read again without a push, such as the pull request body."
)
#: When "Accept as is" is the recommended answer to a review finding (#5120, the owner's goal):
#: on #5113 a rare case (a Work titled with a time word, plus that word spoken) was asked about
#: with three fixes and no accept option, and the deck chat recommended the 40-line fix. The
#: same line as ``RECOMMEND_JUDGEMENT``'s, for every question about a finding, not only a design
#: finding's, and for the deck chat's view of one (``meta_chat``). Since #5732 a fault under
#: once a year is settled by ``rare_fault`` with no question, so this is for one that happens
#: once to a few times a year, and for a rare one that is costly, which the owner must see:
#: the runtime answers a recommended "Accept as is" itself (#5248).
ACCEPT_RECOMMEND = (
    'Recommend "Accept as is", with how often the case happens, whenever the case is rare (a'
    " few times a year or less), unless the case can lose or corrupt data, leaks personal"
    f" data, weakens security, or {COSTLY}: the deck"
    " picks a recommended"
    ' "Accept as is" by itself, so the owner would never see such a case. A fault under once a'
    " year that your session guide says to leave unfixed needs no question at all."
)
#: What each option in a question about a finding likely costs in all (#5539, the owner's goal):
#: on a client project's Work options gave only lines, and the owner had to ask which
#: was cheapest, since any code change starts another review round. The figures are estimates
#: (assumed in #5539, not the owner's pick), measured again on 15 Dec 2026 once every review
#: in the projects polled here ran as one prepared Codex call (#5553), at every strictness:
#: ``review_run``'s 70 delivered runs cost $0.08 on average, where 1 % of a Codex weekly limit
#: was about $6 to $12 at the same prices. Where a review still runs as one chat (no package
#: switch, or a stand-in), 45 such Codex chats since 14 Dec cost $0.55 to $1.57. The 32 rounds
#: after findings in ``review_events_kept`` since 14 Dec took a median 12 minutes to the next
#: verdict, 90th percentile 24, and 3 passed (26 % of 568 in 1-14 Dec). Review point: measure
#: again when the way reviews run changes, and drop the figures if owners' picks show they
#: are often wrong.
REVIEW_ROUND_COST = (
    "In every question to the owner about a finding, give each option its likely total cost,"
    " not only its lines: an option that changes code starts a new review round once pushed."
    " By the deck's records (estimates), a round is usually one prepared Codex call, about"
    " $0.08 or 0.01 % of a Codex weekly limit. When the next review will run as a chat instead"
    " (its project has no prepared reviews, or a stand-in reviewer takes it), it is about $1,"
    " or 0.1 to 0.2 % of that limit if Codex runs it; when you cannot tell, give the first"
    " figure. The larger cost is time: about 10 to 25 minutes to the next verdict, before any"
    " merge. At most about one review in four after findings passes, so call a code fix one"
    " review round or more. Write it like this for a prepared call, with the chat's figure in"
    " its place for a chat: `~10 lines + 1 review round or more (~$0.08 and ~10 to 25 min each,"
    ' estimate)`. Say "no new review round" for an option that changes no code (Accept as is,'
    " a note in the pull request body with no `review-request`, an edit to the issue) and for a"
    " fix that stays within what a minor or no-code verdict's message lets through without one."
    ' "Ship now, fix later" costs no round now,'
    " but the pull request that later fixes the findings is reviewed as usual."
)
#: Under a ``changes-needed`` verdict's message (#5120): the one message about a round that
#: always reaches the agent. On #5113 the findings comment itself, which carries the full ask,
#: reached no chat for four rounds, and the agent asked the owner with no accept option.
ACCEPT_OPTION_ASK = (
    'When you ask the owner about any finding, the question always offers "Accept as is" (no'
    " code change for it: say which case stays open). " + ACCEPT_RECOMMEND
    + " "
    + REVIEW_ROUND_COST
)
#: The owner's Ship now offered in the agent's own question (#4212): the owner chose it as
#: one more choice beside the reviewer's options, with the Work page's button for findings
#: the agent never asks about. It ships the commit with its findings left to this Work.
SHIP_ASK = (
    'That question always offers "Accept as is" (no code change for it: say which case'
    ' stays open) and "Ship now, fix later", added when the options lack them. '
    + ACCEPT_RECOMMEND
    + " A question box"
    " may hold only four options: then keep these two, fill the other two with your"
    " recommendation and the next choice, and name every choice left out in the question"
    " text, so the owner can type it as their own answer. Accept as is goes on as their"
    ' answer that settles every finding without a code change, above. "Ship now, fix later"'
    " merges this commit as it is once its tests are green"
    " and leaves the findings to a new pull request of this"
    " same Work. When the owner picks it, post their decision on the issue and `POST"
    " $AGENTDECK_URL/api/sessions/<session-key>/ship-now` with"
    ' `{"pull_requests": [{"pull_request": "<owner/repo#number>", "head": "<full commit id>"}]}`,'
    " one entry for each of this Work's pull requests whose findings the question showed, at"
    " the commit those findings were on, as the Work page's Ship now button ships them all."
    " A commit you pushed a fix on top of since ships in a pull request the deck opens for"
    " it; the reply names it. The reply's `state` is `recorded` (it merges once its tests are"
    " green) or `running` (this chat hears when it ends), and its `next` says what to do; a"
    " repeat with the same body is safe and never ships twice. Then fix the findings in a new"
    " pull request once it merges."
)
#: What makes a finding the owner's call, shared by the reviewer's prompt and the agent's
#: message so both draw the line in one place. Narrowed in #3845: a reviewer escalated a test
#: the build had dropped from an approved spec, twice, and the owner only picked the
#: recommended option. Approving a spec does not make its decisions chosen (session guide).
OWNER_CALL_TEST = (
    "it is the owner's decision rather than a defect: it costs money or quota, accepts a known"
    " risk to data, a live system or a person, goes against a decision the owner chose"
    " themselves (picked or wrote, on the issue or in their question box), changes another"
    " requester's work, or is a fault where "
    + ASK_TEST
    + ". Leaving a fault as it is where "
    + LEAVE_TEST
    + " is not the owner's call. Except for a rare fault the owner is asked about (above), a"
    " detail the spec or the agent settled without the owner"
    " picking it is not the owner's, even in an approved spec, and neither is a missing"
    " or too narrow test with a cheap fix: those are ordinary findings the agent"
    " settles, fixing them or giving its reason in the pull request body"
)
#: Which option the agent recommends on a design finding is its own judgement (#5115, the owner's
#: pick), for every case the rule for faults under once a year (#5732) leaves open. #4966 had said
#: never to recommend accepting, which beat the deck guide's rule from #5095; on #5109 the agent
#: recommended a redesign for a rare case that only showed a wrong status for one pass and sent one
#: notice, and the owner accepted it.
RECOMMEND_JUDGEMENT = (
    "For a design finding the rare-case rule does not settle, use your judgement: recommend"
    " the option you judge best: weigh how often"
    " the case happens, the harm each"
    " time (how long it lasts, who sees it, whether it undoes itself) and the size of each"
    " fix, and say in the question why you recommend it. For a rare case (a few times a year"
    " or less), accepting it as is is the usual recommendation (#5120, the owner's goal). When"
    " you would fix it, recommend the redesign over a narrow fix unless the narrow fix closes"
    " every case the earlier rounds found and the redesign is much larger: the problem already"
    " came back after a narrow fix, and each fix push that needs a new review costs a full"
    " paid review whatever its size (#5506). Never recommend accepting a"
    f" case that can lose or corrupt data, leaks personal data, weakens security, or {COSTLY}."
    " When you"
    " recommend anything but the redesign, keep it as the way forward if the case becomes"
    " common."
)
DESIGN_FINDING_ASK = (
    f'A finding whose line starts "{DESIGN_FINDING_MARK}" (or "Design finding (...)", however'
    " numbered or bolded) is a problem that came back after"
    " an earlier fix. Do not patch the new case, and do not apply any standing rule to make the"
    " narrow fix without asking (such as doing the narrow fix you recommend). First, before"
    " you write"
    " anything, estimate how many times a year the case the finding names will happen. Base"
    " it on real data or logs with one read-only read when the project allows it (how often"
    " the case has happened, or for a new feature how often the things that trigger it appear"
    " per month), say what the estimate rests on, and call it a guess when no read was"
    " possible; no past cases for a feature too new to have any is not an estimate of none."
    " When it is less than once a year, the rare-case rule below decides first: a case it"
    " leaves unfixed gets no redesign and no question, only its line under Known limits, and"
    " one it sends to the owner is asked about before you write any redesign."
    " When you would recommend anything but the redesign (below), write no"
    " redesign and ask for no design review yet: ask the"
    " owner in your question box first, with a short sketch of the redesign and its size"
    " beside the other options below; write it only if they pick it, and then go on as"
    " below, asking again once it is posted. Otherwise write a"
    " redesign: one rule or change that answers the question the finding names and replaces"
    " the patches it lists, listing every case the earlier rounds found. Post it on the issue"
    " as a comment opening with `**Design:**`. Only if this Work has had no design review call"
    " `POST"
    " $AGENTDECK_URL/api/sessions/<session-key>/design-review`. In either case ask the"
    " owner in your question box: build this redesign, make a narrow fix, simplify, accept"
    " it as is, or rethink it together (with Ship now, fix later below, as"
    " the limit below on how many fit says)."
    " Put the yearly estimate and what it rests on in the"
    " question, and give each option its rough size in changed lines. Name the narrow fix so"
    " they can pick it without reading the code: the lines it changes, the test that proves"
    " it, and which case the finding named it leaves open. Simplify removes or narrows the"
    " behaviour that creates the problem; offer it when it is smaller than the redesign, and"
    " say what the owner loses. Accept as is changes no code for it: say which case stays"
    f" open. {RECOMMEND_JUDGEMENT} Change no code for"
    " that problem until they answer (fix the message's other findings as usual), and post"
    " their answer on the issue. If they pick the narrow fix or simplify, make it and"
    " withdraw the redesign if you wrote one: edit its comment so its first line opens"
    " `**Design (withdrawn, the owner chose a narrow fix):**` (or"
    " `**Design (withdrawn, the owner chose to simplify):**`)"
    " instead, and it no longer holds the code review. If they accept it as is, change no"
    " code for it, name the case left open in the pull request body, and withdraw the"
    " redesign the same way if you wrote one"
    " (`**Design (withdrawn, the owner chose to accept it as is):**`)."
    " If the design review finds a gap, fix"
    " the design, and ask the owner again only if what they would approve changed."
)
#: What the Work's agent does with a rare edge case (#5144, the owner's word 2026-12-05):
#: ``ACCEPT_RECOMMEND``'s rule, narrowed as the owner worded it to reach no person and not be
#: the owner's call, so it is listed, not fixed, and the owner is asked only when the agent is
#: unsure. Each message carrying it already says how a round with no push ends (draft and ready
#: for ``minor``/``no-code``, ``ACCEPTED_ASK``'s ``review-request`` for findings), so it adds no
#: step of its own (#5144 review). Before it, ``NO_CODE_TEXT`` said to accept these while
#: ``REVIEW_FIX_PRICE_ASK`` sent every rare-case fix over 30 lines to the owner (#5048).
#: A costly rare fault is asked about and never fixed first (#5732, the owner's word).
EDGE_CASE_ASK = (
    "A rare case (one where "
    + EDGE_CASE_TEST
    + ') is not fixed, however small the fix, and needs no question: list it under "Known'
    ' limits" in the pull request body with how often it happens and what it costs each time. '
    + HOW_OFTEN
    + " A fault where "
    + ASK_TEST
    + " is never fixed directly either: ask the owner in your question box, with its"
    " frequency, its cost each time and the size of the fix, and write no fix before they"
    " answer."
)
#: The most changed lines a review fix of a rare case may take without evidence or the owner's
#: word (#5048, chosen by the owner from #5047's sample: rare-case fixes over it were 46 % of
#: all review-fix lines, and 10 of 14 started another review round on their own code).
REVIEW_FIX_LINES = 30
#: How the Work's agent prices each other finding's fix before making it (#5048), in its
#: findings message and a ``minor`` verdict's. A bug in normal use is fixed whatever its size,
#: and lines count as the ``minor`` push check counts them (``code_lines``: no test or doc
#: file, no comment-only line): both assumed in #5048, not picked by the owner. An
#: ``Edge case:`` finding over the limit was asked about too (#5048 helper checks) until
#: the owner chose, on #5144, that a rare case is listed under Known limits (``EDGE_CASE_ASK``).
#: #5732 moves only faults under once a year: one that does harm once to a few times a year is
#: still fixed without a question when the fix is this small (#5048, the owner's pick).
REVIEW_FIX_PRICE_ASK = (
    EDGE_CASE_ASK
    + " For every finding that is neither such a fault nor a design finding, before you fix it,"
    " price its fix in changed lines: added plus removed, not counting test files, doc files or"
    f" lines that hold only a comment. Make a fix of {REVIEW_FIX_LINES} lines or less"
    " as usual, and fix"
    " a bug that happens in normal use, or make a fix that only removes code (such as a"
    ' "Simplify:" finding), whatever its size. Make any other fix over'
    f" {REVIEW_FIX_LINES} lines (hardening or a refactor) without asking only on evidence: it"
    " closes a security hole, prevents lost data or money or fixes a broken live system, or"
    " production data shows the case happens; name that evidence in your reply. Otherwise do"
    " not fix it yet: ask the owner in your question box, with the price in lines, an"
    " estimate of how many times a year the case happens and what it rests on, and the harm"
    " when it does, offering: fix it, a smaller fix (name it and its size), or a note in the"
    ' pull request ("Accept as is"). '
    + ACCEPT_RECOMMEND
    + " Fix the message's other findings meanwhile. If they pick the note, write"
    ' one line per such finding under "Known limits" in the pull request body, with its'
    " reason; that settles it"
    " without a code change."
)
#: Under every reviewer's findings the Work's agent hears (#3314): a finding only the owner can
#: settle, sent as one to fix, held a Work in review for two days until it repeated.
OWNER_CALL_ASK = (
    DESIGN_FINDING_ASK
    + " "
    + REVIEW_FIX_PRICE_ASK
    + " A finding is the owner's call only when "
    + OWNER_CALL_TEST
    + ". For such a finding, do not work around it: ask the owner in your question box"
    " now, with the options. Once they answer, post their decision on the issue. "
    + ACCEPTED_ASK
    + " "
    + SHIP_ASK
    + " "
    + REVIEW_ROUND_COST
)

#: The verdict a reviewer sends when none of its findings needs a change to code or tests
#: (#3322): a walkthrough, the pull request body, staging evidence or doc files. It holds the
#: merge as ``changes-needed`` does, and fixing it needs no new review.
NO_CODE = "no-code"
#: The verdict a reviewer sends when every finding is minor (#4474): a nitpick, wording, a
#: comment or docstring, a doc file, or a small code fix the finding spells out. It holds the
#: merge as ``no-code`` does, and is kept as a ``no_code`` row marked ``minor``: its fix needs
#: no new review either, when the push stays as small as the router checks.
MINOR = "minor"
#: What counts as a doc file for a ``no-code`` fix (#3322): by name alone. Not ``.txt``, which
#: is also ``requirements.txt`` and ``tests/too_slow.txt``; a comment or docstring in a code
#: file is code.
DOC_SUFFIXES = (".md", ".mdx", ".mdc", ".rst")
DOC_DIRS = ("docs/",)
DOC_FILES_TEXT = "`*.md`, `*.mdx`, `*.mdc`, `*.rst` or anything under `docs/`"
#: The most lines a fix push after a ``minor`` verdict may add plus remove outside doc and test
#: files and still need no new review (#4474; assumed, the owner may move it).
MINOR_LINES = 100
#: The folders whose test files a ``minor`` fix may change at any size (#4474): a module named
#: ``test_*`` elsewhere, such as ``src/agentdeck/test_timings.py``, is code. ``testing`` and
#: ``specs`` since #4575: a Django project keeps its tests in ``<app>/testing/``, and a new
#: ``testing/test_*.py`` in a minor fix cost a pull request nine hours.
MINOR_TEST_DIRS = frozenset({"tests", "test", "testing", "__tests__", "spec", "specs"})
#: A test file by its name alone, wherever it sits (#4604): a Nuxt project keeps
#: ``frontend/admin/a.test.ts`` beside its code. Not ``.spec.``: ``openapi.spec.ts`` is code.
MINOR_TEST_NAME = re.compile(r"[^/]+\.test\.[cm]?[jt]sx?", re.IGNORECASE)
#: How the reviewers and the agent are told which test files count (#4575): the same folders
#: and names.
TEST_FILES_TEXT = (
    "test files (one inside a "
    + ", ".join(f"`{name}/`" for name in sorted(MINOR_TEST_DIRS))
    + " folder, or a JavaScript or TypeScript file named like `a.test.ts` anywhere)"
)
#: The fixes ``work_router._minor_between`` reviews whatever their size (#4593, #5296), in the
#: same words for both reviewers and the agent.
MINOR_REVIEWED_TEXT = (
    "one that creates, renames or moves a code file, or, in a code file the pull request had"
    " not changed before, deletes it or makes a change with no lines to count (a binary file,"
    " a file's mode alone or a submodule)"
)
#: When every finding is minor (#4474), one test for every reviewer: the chat reviewer's
#: ``chat_review.NO_CODE_NOTE`` and the deck's own reviewer's brief (``agent_review``).
MINOR_TEST = (
    "a nitpick, wording, a comment or docstring, a doc file (" + DOC_FILES_TEXT + "), the pull"
    " request body, a use-case walkthrough, staging evidence, test-only, or a small code fix"
    " whose exact change the finding spells out (which line, what to change) and that raises"
    " no design question. It is never minor when it could lose data, is about security,"
    " reaches a person (sends, posts, emails), changes a database migration, locking or"
    " concurrency, is the owner's call, or is a design finding (#4858)"
)
#: In every reviewer's brief (#3574, #5144): the owner chose (2026-12-05) that the reviewer
#: leaves out what the Work's agent would accept as is, not even marked, as a human reviewer
#: would not dig up findings the other side then ignores. The chat reviewer's ``chat_review``
#: and the deck's own reviewer's ``agent_review`` both send it.
EDGE_CASE_NOTE = (
    "Do not report a finding where "
    + EDGE_CASE_TEST
    + ": the Work's agent would leave it as it is. "
    + HOW_OFTEN
    + ' Take the frequency and cost the pull request body gives under "Known limits", unless'
    " the code or data you read shows they are wrong. Where "
    + ASK_TEST
    + ", report the finding with both figures and say it is the owner's to decide, not a fix"
    " to make. When unsure, report it; when unsure only whether a harmless case is rare, it"
    " counts as minor."
)
#: How strict a review is (#5344, the owner's pick: a project's level, overridden for one Work by
#: a label on its issue). ``strict`` is the review as it was before; the default, so a project
#: that names no level reviews as it always did. In a sample of 60 findings from 5-12 Dec, 30
#: were low harm and 5 were about money, data, security or a live outage.
REVIEW_STRICTNESS = ("strict", "normal", "light")
DEFAULT_REVIEW_STRICTNESS = "strict"
#: The issue label that sets one Work's level: ``review:normal`` and so on.
REVIEW_STRICTNESS_LABEL = "review:"
#: What every level still reports, whatever else it leaves out; the rare-case rule
#: comes first at every level (#5732).
ALWAYS_REPORTED = (
    "(unless the rare-case rule above leaves it out) a finding about security, personal data or"
    " money,"
    " or one that loses or corrupts data, takes a live"
    " service down, sends or posts something wrong to a person, or is the owner's call"
)
#: Added to ``EDGE_CASE_NOTE`` at each level above ``strict``.
_STRICTNESS_NOTES = {
    "normal": (
        "This Work's review strictness is normal (#5344): also leave out a finding that"
        " changes nothing a person or program relies on (wording, a comment or docstring, a"
        " doc file, the pull request body, a missing or narrower test, style), a small"
        " annoyance that gives no wrong result, and a case that needs input nothing in this"
        " project produces. Always report " + ALWAYS_REPORTED + "."
    ),
    "light": (
        "This Work's review strictness is light (#5344): report only what breaks in normal"
        " use (a wrong result, a broken feature, a stopped service) and " + ALWAYS_REPORTED
        + ". Leave out the rest: wording, docs, tests, style, small annoyances, and a case"
        " that needs a rare event (a crash between two steps, a race, an odd input) unless it"
        " is one of those always reported."
    ),
}


def review_note(strictness: str) -> str:
    """What a reviewer is told to leave out at ``strictness`` (#5344): ``EDGE_CASE_NOTE``,
    and more above ``strict``. An unknown level reads as ``strict``."""
    extra = _STRICTNESS_NOTES.get(strictness, "")
    return f"{EDGE_CASE_NOTE} {extra}" if extra else EDGE_CASE_NOTE


def strictness_from(labels: Iterable[str] | None, project: str) -> str:
    """A Work's review strictness: its issue's ``review:<level>`` label, else ``project``'s,
    else ``strict`` (#5344). Two level labels take the stricter, so a label added to tighten
    a Work is never undone by one left behind."""
    named = {
        label.strip().casefold().removeprefix(REVIEW_STRICTNESS_LABEL).strip()
        for label in labels or ()
        if label.strip().casefold().startswith(REVIEW_STRICTNESS_LABEL)
    }
    for level in REVIEW_STRICTNESS:
        if level in named:
            return level
    return project if project in REVIEW_STRICTNESS else DEFAULT_REVIEW_STRICTNESS


async def review_strictness(
    work_id: str,
    policy: Callable[[str], Policy],
    labels: Callable[[str], Awaitable[set[str] | None]] | None,
) -> str:
    """``strictness_from`` for a Work: its issue's labels when they read, and the level of
    the project its issue's repository belongs to. Any failure reads as ``strict``."""
    # ``Policies`` reads an unreadable manifest as an empty policy; its ``read`` raises.
    read = getattr(policy, "read", policy)
    try:
        project = read(_repository_of(work_id)).review_strictness
    except Exception:  # noqa: BLE001 - a review is never made lighter by a failed read
        log.warning("could not read the review strictness of %s", work_id, exc_info=True)
        return DEFAULT_REVIEW_STRICTNESS
    found: set[str] | None = None
    if labels is not None:
        try:
            found = await labels(work_id)
        except Exception:  # noqa: BLE001 - read as unreadable, below
            log.warning("could not read the labels of %s", work_id, exc_info=True)
        if found is None:
            # A label may have tightened this Work: unread, it is reviewed strictly.
            return DEFAULT_REVIEW_STRICTNESS
    return strictness_from(found, project)


#: The one message a ``no-code`` verdict sends the Work's chat (#3322).
#: Why a ``changes`` or ``no-code`` verdict about a settled round moves nothing (#4386).
SETTLED_ROUND = (
    "that review round is settled (the owner accepted it, or a newer review was asked since),"
    " so this verdict moves nothing"
)
NO_CODE_TEXT = (
    "AgentDeck: the review of {pull} at {head} ({reviewer}) asks only for fixes that need no"
    " change to code or tests, so it will not merge yet. Fix them on GitHub (a walkthrough, the"
    " pull request body, staging evidence) or in doc files (" + DOC_FILES_TEXT + ") and push."
    " If you pushed nothing, turn the pull request to draft and mark it ready again. No new"
    " review runs: that review then counts as a pass. A push that changes any other file is"
    " reviewed again as usual. " + EDGE_CASE_ASK + " " + ACCEPT_OPTION_ASK
)

#: The one message a ``minor`` verdict sends the Work's chat (#4474).
MINOR_TEXT = (
    "AgentDeck: the review of {pull} at {head} ({reviewer}) asks only for minor fixes, so it"
    " will not merge yet. Fix them in one push that changes only doc files, "
    + TEST_FILES_TEXT
    + " and other files that already exist, with at most {lines} lines of other code"
    " added plus removed. No new review runs then: that review counts as a pass, and the merge"
    " still waits for the tests wherever it does. Prefer a push within these limits, since a"
    " bigger one costs a full paid review (#5506); but when the fix rules below call for a"
    " bigger push, follow them and take the new review. A bigger push"
    " is reviewed again as usual, and"
    " so is " + MINOR_REVIEWED_TEXT + ": the deck then tells you why, and that head's review"
    " starts only once you call `pre-review-done`. If you pushed nothing, turn the pull request"
    " to draft and mark it ready again. "
    + REVIEW_FIX_PRICE_ASK
    + " "
    + ACCEPT_OPTION_ASK
    + " "
    + OUTSIDE_DEFAULTS_ASK
    + " "
    + EXISTING_GUARD_ASK
)


#: The data key of a pass a doc-only push kept from a standing pass (#4257): that pass's head.
DOC_ONLY = "doc-only"
#: Per pull request, ``[head, proven]``: whether that head is the deck's base update of a
#: doc-only pull request, which merges with no new test run (#5066).
DOC_UPDATES = "doc_updates"


def _doc_update_known(entry: dict, pull: Pull) -> bool:
    """Did a look prove ``pull``'s head a doc-only base update (#5066, ``_doc_update``)?"""
    row = (entry.get(DOC_UPDATES) or {}).get(pull.ref)
    return isinstance(row, list) and len(row) == 2 and row[0] == pull.head and row[1] is True


def is_doc_path(path: str) -> bool:
    """Whether a changed file is a doc file a ``no-code`` fix may touch (#3322)."""
    name = (path or "").strip().lower()
    return bool(name) and (name.endswith(DOC_SUFFIXES) or name.startswith(DOC_DIRS))


def _hold_unrecorded(entry: dict, pull: str, head: str, now: float) -> None:
    """Hold ``pull``: findings about it at ``head`` were not written to its history, where an
    older pass may still read as the answer (#3956 review). The hold stands at any head a base
    update moves it to, until a newer verdict (not a carried pass) is written."""
    held = entry.setdefault("unrecorded", {})
    # The newest failed verdict holds: one made earlier, arriving later, never lowers the bar
    # a stored verdict must pass to lift it (#3956 review).
    if not isinstance(held.get(pull), dict) or float(held[pull].get("at") or 0) < now:
        held[pull] = {"head": head, "at": now}


def _older_than_held(entry: dict, pull: str, at: float | None) -> bool:
    """Is a verdict dated ``at`` older than the pass ``entry`` holds for ``pull`` (#4124)?"""
    held_at = ((entry.get(HELD_PASSES) or {}).get(pull) or {}).get("at")
    return at is not None and held_at is not None and at < held_at


#: How ``on_verdict`` answers a ``minor`` or ``no-code`` verdict it took after the fix push
#: (#4474): the router then checks that push against the verdict, as a ready press does.
LATE_TAKEN = "late verdict taken"

#: What the Work's chat hears of such a verdict (#4474): its fix is already pushed.
LATE_TEXT = (
    "AgentDeck: the review of {pull} at {head} ({reviewer}) asks only for {what}, and its"
    " verdict came after you pushed {live}. The deck checks that push against it now: if it"
    " stays within the limit, no new review runs and that review counts as a pass. Otherwise"
    " the review of {live} goes on as usual."
)


def verdict_settled(answer: str) -> bool:
    """Whether ``on_verdict``'s answer leaves nothing for the comment itself to tell the chat
    (#3192): a pass the release already told it about, one it told it is held or refused
    (#4124), or findings about a commit it left."""
    return answer.startswith((PASS_RECORDED, LATE_TAKEN, FINAL_RECEIPT)) or answer.endswith(
        (FINDINGS_DROPPED, PASS_HELD, REFUSAL_TOLD)
    )


#: The heading a reviewer's findings open with, naming the pull request and the commit read:
#: ``Review findings for PR #12 at abc1234`` (ChatGPT) or ``Review of owner/repo#12 at abc1234``
#: (the deck's reviewer, #3004).
_HEAD_TARGET = (
    r"`?(?:PR\s+)?`?(?P<repository>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)?#(?P<number>\d+)`?"
    r"\s+at\s+`?(?P<head>[0-9a-fA-F]{7,40})\b"
)
_FINDINGS_HEAD_RE = re.compile(
    r"\A\s*(?:/claude\s+)?Review\s+(?:findings\s+for\s+|of\s+)?" + _HEAD_TARGET, re.IGNORECASE
)
#: The first line of a reviewer's escalation (#4069):
#: ``Review loop escalated to the operator for PR owner/repo#12 at abc1234``.
_ESCALATION_HEAD_RE = re.compile(
    r"\A\s*(?:/claude\s+)?Review(?:\s+loop)?\s+(?:was\s+)?escalated\b[^\n#]*?\s" + _HEAD_TARGET,
    re.IGNORECASE,
)


#: A further pull request on the same line.
_MORE_TARGETS_RE = re.compile(r"(?<![\w/#.-])" + _HEAD_TARGET, re.IGNORECASE)


def _head_target(found: re.Match | None, repository: str) -> tuple[str, str] | None:
    if found is None:
        return None
    named = (found.group("repository") or repository).lower()
    if "/" not in named:
        named = f"{repository.lower().partition('/')[0]}/{named}"
    return f"{named}#{found.group('number')}", found.group("head").lower()


def findings_target(text: str, repository: str) -> tuple[str, str] | None:
    """``("owner/repo#12", head)`` that a findings text says it reviewed, or ``None``.

    ``#12`` alone is in ``repository``, the repository the findings were posted in, and
    ``repo#12`` is in that repository's owner.
    """
    return _head_target(_FINDINGS_HEAD_RE.match(text or ""), repository)


def heading_targets(text: str, repository: str) -> dict[str, str]:
    """``{"owner/repo#12": head}``, what the first line of a findings or escalation comment
    says it is about (#4069), or ``{}`` with no such heading. One review covers all a Work's
    pull requests, so the line may go on: ``… #12 at abc1234 and other/repo#3 at def5678``.
    Whatever older heads the body retells, only these count.
    """
    text = text or ""
    found = _ESCALATION_HEAD_RE.match(text) or _FINDINGS_HEAD_RE.match(text)
    if found is None:
        return {}
    rest = text[found.end() :].partition("\n")[0]
    return dict(
        target
        for each in (found, *_MORE_TARGETS_RE.finditer(rest))
        if (target := _head_target(each, repository))
    )


def same_commit(full: str, given: str) -> bool:
    """A full sha and an abbreviation of it (at least 7 characters) name one commit."""
    full, given = (full or "").lower(), (given or "").lower()
    return len(given) >= 7 and bool(full) and full.startswith(given)


def checklist_owed(history: Iterable[review_history.ReviewEvent], head: str) -> bool:
    """Does a review at ``head`` (full or at least 7 characters) wait on its agent's
    ``pre-review-done`` (#4589)? The pull request's checklist waits (``checklist_waits``), and
    so does ``head``'s own: its newest checklist, checklist-done or ask is a checklist with no
    pass or acceptance at ``head`` after it. A head already asked or passed owes nothing, even
    while a later head's checklist waits (#5519 review). The release look and the delivery of
    its reminder (``pre_review_notice_wanted``) both ask this."""
    history = list(history)
    own = review_history.at_head(history, head)
    return review_history.checklist_waits(history) and review_history.checklist_waits(own)


def effective_history(
    events: Iterable[review_history.ReviewEvent], pooled: bool
) -> list[review_history.ReviewEvent]:
    """A pull request's review history as the release reads it: resolved through
    ``review_authority`` only while the review pool runs (#5519 review)."""
    events = list(events)
    return review_authority.resolve(events) if pooled else events


#: ``PRE_REVIEW_HOLD_TEXT``'s scheduled row: ``work-release:<work>:pre-review:<ref>@<head>``.
_PRE_REVIEW_ROW = re.compile(
    r"^work-release:.+:pre-review:(?P<ref>[^@:]+#\d+)@(?P<head>[0-9a-f]+)$"
)


def pre_review_notice_wanted(
    reviews: Callable[[str], Iterable[review_history.ReviewEvent]],
    message: object,
    *,
    pooled: bool,
) -> bool:
    """Whether a queued "waits on you" reminder still goes, read just before it is sent (#5519).

    The release look queues it while the chat runs a turn; in that turn the agent may call
    ``pre-review-done``, and the reminder then told it to call what it had just called. Dropped
    once the checklist at its head is no longer owed. True for every other message, and when
    the history is unread: a needless reminder, never a lost one, so ``reviews`` must raise on
    a failed read rather than answer no events (``review_events_or_raise``)."""
    found = _PRE_REVIEW_ROW.match(str(getattr(message, "id", "") or ""))
    if found is None:
        return True
    try:
        events = effective_history(reviews(found["ref"].lower()), pooled)
    except Exception:  # noqa: BLE001 - unread: sent, as before
        log.warning("work-release: %s's review history unreadable", found["ref"], exc_info=True)
        return True
    return checklist_owed(events, found["head"])


def note_escalation(
    chat_repository: str,
    heads: dict[int, dict[tuple[str, int], str]],
    note: review_history.Note,
    chat: int,
    named: Iterable[str],
    url: str,
    comment: str,
    at: float,
    *,
    full_head: Callable[[str, str], str] = lambda pull, sha: "",
) -> bool:
    """Write a review chat's escalation into the history of each pull request it names, at the
    head its line says was reviewed (``[owner/]repo#n@<sha>``, #3957); of each one the chat
    covers, at the head it was opened about, when it names none.

    ``True`` only once every such pull request has its row stored (now, or before under its
    key): ``False`` has the board keep the escalation and write it again later (#3956 review).
    A short sha is made full from the chat's recorded head, else from the pull request's own
    history (``full_head``); one it cannot make full, or a name it cannot place, is ``False``,
    never a guess at another head and never zero rows called a success. ``heads`` is
    ``AppState.chat_review_heads``.
    """
    covered = {
        f"{repo}#{number}".lower(): head for (repo, number), head in (heads.get(chat) or {}).items()
    }
    targets: list[tuple[str, str]] = []
    for item in named:
        name, _, sha = item.lower().partition("@")
        # Placed only on proof: a covered pull request whose recorded head is the commit the
        # line names, or, for a ``repo#n`` whose own row was not written, the one owner whose
        # pull request has that commit in its own history. Anything else waits (#3956 review).
        matches = [pull for pull in covered if _match(pull, name)]
        if sha:
            matches = [pull for pull in matches if same_commit(covered[pull], sha)]
        found = matches[0] if len(matches) == 1 else ""
        if not found and "/" in name.partition("#")[0]:
            found = name
        elif not found and sha:
            repo, _, number = name.partition("#")
            owners = {pull.partition("#")[0].rpartition("/")[0] for pull in covered}
            proven = [
                f"{owner}/{repo}#{number}"
                for owner in owners
                if number.isdigit() and full_head(f"{owner}/{repo}#{number}", sha)
            ]
            found = proven[0] if len(proven) == 1 else ""
        if not found:
            return False
        targets.append((found, sha))
    if not targets:
        targets = [(pull, head) for pull, head in covered.items()]
    if not targets:
        return False
    chat_ref = f"{chat_repository}#{chat}".lower()
    every = True
    for pull, sha in targets:
        recorded = covered.get(pull, "")
        if not sha:
            head = recorded
        elif len(sha) == 40:
            head = sha
        elif same_commit(recorded, sha):
            head = recorded
        else:
            head = full_head(pull, sha)
        if len(head) != 40:
            every = False
            continue
        key = f"escalated:{chat_ref}:{pull}:{comment or at}"
        data = {"chat": chat_ref, "url": url}
        stored = note(pull, head, review_history.ESCALATED, key, at=at, data=data) is not False
        every = every and stored
    return every


def _round_key(entry: dict, plain: str, chat: str | None) -> str:
    """The message key of one review's verdict on a head (#3183).

    A head is reviewed again on request in a new review chat, and its verdict must reach the
    agent even when the first review's verdict was the same. The first review of a head keeps
    the plain key and notes its chat; a verdict from another chat is keyed by that chat, so it
    is a new message, while a replay of the same review's verdict is the same one. A plain key
    told before chats were noted counts as another chat's: a repeat message beats a lost one.
    """
    if not chat:
        return plain
    chats = entry.setdefault("told_chats", {})
    if plain not in (entry.get("told") or []) or chats.get(plain) == chat:
        chats[plain] = chat
        # Bounded like ``told``: the keys of heads long merged or abandoned go first.
        while len(chats) > 200:
            del chats[next(iter(chats))]
        return plain
    return f"{plain}@{chat}"


def _saw_merge(entry: dict, ref: str) -> None:
    """Note in the Work's ``reread`` that ``ref`` merged (#5032, #5215): a merged pull request
    never reopens, so a look believes this over GitHub reading it open. Its last 200."""
    done = entry.setdefault("reread", [])
    if ref not in done:
        done.append(ref)
        del done[:-200]


def merge_outcome(code: int, blob: str) -> str:
    """What the merge call (``PUT …/pulls/<n>/merge`` with ``sha``) answered."""
    if code == 0:
        return MERGED
    blob = blob.lower()
    if "already" in blob and "merged" in blob:
        return ALREADY_MERGED
    return FAILED


def offered_pulls(policy: Policy, pulls: Iterable[tuple[str, str, bool]]) -> list[str]:
    """The pull requests a Work offers to merge, from ``(ref, state, draft)`` (#4172 review).

    Open ones, and a draft only in a ``review_only`` repository, where it holds the Work so
    the reviewer's repository merges first (D8). A state the deck never read counts as open,
    so an unknown pull request holds rather than lets the rest merge by themselves. The
    release's own look and the Work page's Merge read this one rule.
    """
    offered = set()
    for ref, state, draft in pulls:
        ref = str(ref).lower()
        if (state or "OPEN").upper() != "OPEN":
            continue
        if draft and ref.partition("#")[0] not in policy.review_only:
            continue
        offered.add(ref)
    return sorted(offered)


class ReleaseStore:
    """Each Work's release facts, in one small JSON file keyed by work id.

    Per Work: ``asked`` (a person pressed Merge: ``{"at", "pulls": pull ->
    {"digest", "head"}}``, the diffs it was pressed for, #3175 and #3320; ``pull -> digest`` and
    ``True`` from older decks), ``asked_cleared`` (the pull request whose changed diff cleared a
    press, and its head, #3320), ``awaiting_merge`` (pull -> head, set while every open pull
    request is reviewed and tested and only a person's Merge is missing, #2960), ``updated``
    (pull -> head a behind branch was updated from), ``update_at`` (pull -> ``[when, tries]`` of
    that update, #3033), ``unlanded`` (pull -> head whose update never landed, so it waits out
    of line), ``told`` (message keys already sent to the Work's chat), the
    ``waiting_tests``/``waiting_turn`` marks that let a finished job or an idle chat look again,
    ``queued`` (the pulls held only by their place in a merge queue, looked at again once one is
    first, #3034), ``retry`` (first failure ``since``, last wait ``delay``), set while the
    last look stopped on a failed read (#3023), and ``held_passes`` (pull -> a pass that came
    while its diff could not be read and its back-off, #4124). Recorded passes and findings are
    not here: each pull request head's review history holds them (``review_history``, #3956).

    An epic's row (#5269): ``release_set`` (its release pull requests, with the repositories and
    trackers they were opened for) and ``release_prepare`` (why they are not open yet). A part's:
    ``epic_wait``, ``check_open``, ``live_deferred`` and ``epic_settled`` (``epic_waits``).

    Beside the Works, ``queues``: the merge queue (#3022), per repository (lowercased
    ``owner/repo``) a list of ``{"pull", "work", "at", "rounds"}``, first in line first.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser()
        # Two web workers share the file during a hot reload (#3070): re-read it whenever
        # the other one wrote, and lock each read-modify-write.
        self._file = SharedFile(
            self.path, prefix=".work-release.", on_foreign_write=self._foreign_write
        )
        self._works: dict[str, dict] = {}
        self._queues: dict[str, list[dict]] = {}
        #: Told after every write, so a page that reads the release rebuilds (#2895 step 3).
        self.on_change: Callable[[], None] | None = None

    def _foreign_write(self) -> None:
        self._works = self._load()
        if self.on_change is not None:
            self.on_change()

    @property
    def works(self) -> dict[str, dict]:
        if self._file.stale():
            self._works = self._load()
        return self._works

    @property
    def queues(self) -> dict[str, list[dict]]:
        """The merge queue per repository (#3022); edit it in place, then ``put_queues``."""
        self.works  # noqa: B018 -- loads the file, queues included
        return self._queues

    def _load(self) -> dict[str, dict]:
        try:
            raw = self._file.read()
        except (OSError, ValueError):
            log.warning("work-release: ignoring unreadable %s", self.path)
            return {}
        queues = raw.get("queues") if isinstance(raw, dict) else None
        self._queues = {}
        if isinstance(queues, dict):
            self._queues = {
                repository: [
                    row
                    for row in rows
                    if isinstance(row, dict) and isinstance(row.get("pull"), str)
                ]
                for repository, rows in queues.items()
                if isinstance(repository, str) and isinstance(rows, list)
            }
        works = raw.get("works") if isinstance(raw, dict) else None
        if not isinstance(works, dict):
            return {}
        found = {k: v for k, v in works.items() if isinstance(k, str) and isinstance(v, dict)}
        for entry in found.values():
            # Kept by decks before #3956: each head's review history holds these now, and the
            # old ones are dropped rather than copied, so the next write leaves them out.
            for retired in ("passes", "findings", "no_code"):
                entry.pop(retired, None)
        return found

    def get(self, work_id: str) -> dict:
        entry = self.works.get(work_id) or {}
        return json.loads(json.dumps(entry))  # a copy the caller may edit

    def put(self, work_id: str, entry: dict) -> None:
        with self._file.locked():
            works = dict(self.works)
            if entry:
                works[work_id] = entry
            else:
                works.pop(work_id, None)
            self._write(works)

    def put_queues(self) -> None:
        """Write the merge queue as it now stands in ``queues``.

        The queue edited in place wins; the Works are re-read first if another web worker
        wrote them since (#3070)."""
        with self._file.locked():
            queues = self._queues
            works = dict(self.works)
            self._queues = queues
            self._write(works)

    def place(self, work_id: str) -> list[tuple[str, int, int, int]]:
        """``(pull, place, size, rounds)`` for each of this Work's pulls in a queue; place 1 is
        first in line."""
        found = []
        for rows in self.queues.values():
            for index, row in enumerate(rows):
                if row.get("work") == work_id:
                    found.append((row["pull"], index + 1, len(rows), int(row.get("rounds") or 0)))
        return found

    def _write(self, works: dict[str, dict]) -> None:
        queues = {repository: rows for repository, rows in self._queues.items() if rows}
        self._queues = queues
        self._file.write({"works": works, "queues": queues})
        self._works = works
        if self.on_change is not None:
            self.on_change()


@dataclass
class Ports:
    """What the release reads and writes outside itself; ``app.py`` wires the real ones."""

    switched: Callable[[str], bool]
    policy: Callable[[str], Policy]
    #: The Work's registered pull requests, lowercased ``owner/repo#n``.
    pulls: Callable[[str], Iterable[str]]
    #: The chat that owns the Work, for the messages to its agent.
    chat: Callable[[str], str | None]
    read_pull: Callable[[str], Awaitable[Pull | None]]
    #: The review digest of ``ref``'s diff at ``head``; "" when it could not be read just now.
    #: A diff GitHub will never serve has one pinned to its head (``review_refs.head_digest``).
    digest: Callable[[str, str], Awaitable[str]]
    #: The heads a green verification job of this Work proves.
    green_heads: Callable[[str], Awaitable[set[str]]]
    #: Merge ``ref`` at exactly ``head`` with ``method``; a ``merge_outcome`` and GitHub's words.
    #: Called with ``epic=<base>`` for an ``epic/<n>`` head only: the base its pass was checked
    #: against (#5239), which must be the default branch; its ``epic/<n>`` is kept (#5261).
    merge: Callable[[str, str, str], Awaitable[tuple[str, str]]]
    update_branch: Callable[[str], Awaitable[bool]]
    #: (chat id, message id, text). ``False`` is a store that holds nothing under the id: not
    #: told, so asked again; anything else (``None`` too) is taken as stored.
    tell: Callable[[str, str, str], bool | None]
    #: ``(ref)``: the deck just merged ``ref``, or first read it live as merged (a merge by
    #: hand, auto-merge or the agent); read its cached pull request row again, once (#5032). GitHub
    #: may send no ``pull_request`` webhook for a merge, and the row then reads open for up to
    #: the backfill's hour, so a closed, verified Work reads as ending without a next step.
    #: It should return at once and read off the release's lock. ``None`` reads nothing.
    reread_pull: Callable[[str], Awaitable[object]] | None = None
    #: ``(ref)``: GitHub's live answer to ``merge_checks.QUERY`` for that pull request, read
    #: as the merge's login reads it, uncached (#5536); ``None`` or a raise when unread. A port
    #: of ``None`` reads nothing, and no required check holds a merge.
    required_checks: Callable[[str], Awaitable[object]] | None = None
    #: (chat id, note id, text): keep a note for the chat's next message without waking it
    #: (#4303). Whether it is held; ``None`` stores nothing.
    note: Callable[[str, str, str], bool] | None = None
    #: ``(issue repository, issue number, base, pull repository)``: "" when a pull request of
    #: that repository into ``base`` is a part of the issue's opted-in epic, else why not
    #: (``epic_branch.part_checker``, #5260). Read live, fails closed. ``None``: no part merges
    #: without a press.
    epic_part: Callable[[str, int, str, str], Awaitable[str]] | None = None
    #: Is one of the Work's chats mid-turn? Then its agent may still push: hold the merge.
    busy: Callable[[str], bool] = lambda work_id: False
    #: Does one of the Work's chats have a question box or permission prompt open (#5201)?
    #: Then its agent waits on a person, and is not told it owes ``pre-review-done``.
    asking: Callable[[str], bool] = lambda work_id: False
    #: Did a person star the Work (#3116)? Its pull requests join behind the starred ones.
    starred: Callable[[str], bool] = lambda work_id: False
    #: ``pulls`` for every Work from one walk taken now (#3993), for a look at many Works;
    #: ``None`` asks ``pulls`` once per Work.
    pulls_lookup: Callable[[], Callable[[str], Iterable[str]]] | None = None
    #: The Work's current round (``work_rounds``, #4585), ``None`` for none: an entry's keys
    #: about an earlier round's merge and live check are dropped once a newer one starts.
    round_of: Callable[[str], object] | None = None
    #: The Work's issue labels, casefolded; ``None`` when unreadable (which holds the merge).
    issue_labels: Callable[[str], Awaitable[set[str] | None]] | None = None
    #: A login's collaborator permission on a repository (``admin``, ``maintain``, ...), or
    #: ``None`` when unreadable: the live half of the Poller's Release check.
    permission: Callable[[str, str], Awaitable[str | None]] | None = None
    #: Is a verification job of this Work queued or running? Then its agent already ran it,
    #: and is not told to (#2999).
    verifying: Callable[[str], Awaitable[bool]] | None = None
    #: True in an edition with no reviewer (the public copy, #3623): a person's Merge press
    #: is then also the review pass for each pull request at the head it was pressed for.
    press_is_review: bool = False
    #: Is the Ship now press that passed ``pull`` at ``head`` not finished (#4212 review)? Its
    #: pass then holds the merge until a press finishes it: its findings' Work recorded, the head
    #: marked shipped and, where the Work waits for one, its Merge press recorded.
    ship_unfinished: Callable[[str, str], bool] = lambda pull, head: False
    #: The head a Ship now press of ``pull`` is running at now, or "" (#4558,
    #: ``work_router.ShipRuns.head_of``). The hold line then says so before any other hold.
    ship_running_head: Callable[[str], str] = lambda pull: ""
    #: What this Work (``work_id``) shipped with Ship now, its findings left to fix in it
    #: (#4212 review): ``(pull, fix)`` per shipped head, ``fix`` the pull request named as
    #: fixing them or "". Every live check keeps the issue open until each ``fix`` merged.
    shipped_findings: Callable[[str], list[tuple[str, str]]] = lambda work_id: []
    #: The files of ``pull``'s diff now, or ``None`` when unread (#3322): kept with a
    #: ``no-code`` verdict, so a fix that reverts one of them is not taken for a base merge.
    pull_files: Callable[[str], Awaitable[set[str] | None]] | None = None
    #: The deck's processes that load these merges (``(merge commit, files)`` each), or
    #: ``None`` when unread (#4500, ``live_check_scope.loading_processes``); ``None`` here
    #: tells the agent to confirm every process restarted.
    loading_processes: (
        Callable[[list[tuple[str, set[str]]]], Awaitable[frozenset[str] | None]] | None
    ) = None
    #: For a ``minor`` or ``no-code`` verdict naming a head its fix push already left (#4474):
    #: ``(pull, old, live)`` -> whether ``live`` descends from ``old``, and the pull request's
    #: files at ``old`` (``None`` when unread: then only doc files pass its fix).
    late_read: Callable[[str, str, str], Awaitable[tuple[bool, set[str] | None]]] | None = None
    #: ``(pull, old, new)``: the checks state (``checks_state``) of each of the pull request's
    #: own commits a push to ``new`` replaced, ``old`` included, by sha (#4574). ``None`` when
    #: unread, or when ``new`` does not reach ``old`` along first parents within the walk.
    replaced_checks: Callable[[str, str, str], Awaitable[dict[str, str] | None]] | None = None
    #: ``(pull, old, new)``: whether ``new`` only merged the base into ``old`` and left every
    #: file as it was (#4635, ``work_router.same_files_merge``): a Merge press then stands.
    same_files: Callable[[str, str, str], Awaitable[bool]] | None = None
    #: ``(pull, old, new)``: whether ``new`` is one merge of a base-branch commit into ``old``
    #: that differs from that commit only in doc files (#5066,
    #: ``work_router.doc_only_base_merge``): the deck's base update of a doc-only pull request
    #: then waits for no new test run. ``None`` when unread.
    doc_base_merge: Callable[[str, str, str], Awaitable[bool | None]] | None = None
    #: Is ``new`` one merge commit whose first parent is ``old`` (``ref``, ``old``, ``new``;
    #: ``work_router.base_merge_of``)? Only such a head is the deck's own base update, whose
    #: review pass the router is still carrying over (#5526). ``None`` when unread.
    base_merge: Callable[[str, str, str], Awaitable[bool | None]] | None = None
    #: ``reviews``, but raising when the read fails instead of answering no events
    #: (``review_events_or_raise``): a carry wait is decided on one read (#5526).
    strict_reviews: Callable[[str], Iterable[review_history.ReviewEvent]] | None = None
    #: The heads a settled, failed verification job of this Work proves red (#3022): the first
    #: pull request in the merge queue leaves it when its re-test fails there.
    failed_heads: Callable[[str], Awaitable[set[str]]] | None = None
    #: The heads a passing verification of this Work ran on while its tree changed under it
    #: (#3097): it proves nothing, and the Work's line says so.
    moved_heads: Callable[[str], Awaitable[set[str]]] | None = None
    #: The heads a passing verification of this Work ran on from a tree with uncommitted or
    #: untracked files (#3397): it proves nothing, and the Work's line says so.
    unclean_heads: Callable[[str], Awaitable[set[str]]] | None = None
    #: The chat's provider's ``user_message_refusal`` for a text, or ``None`` when it would pass
    #: the words on: a reviewer's findings it would drop are sent as a link instead (#3004).
    refusal: Callable[[str, str], str | None] = lambda chat, text: None
    #: Each head's review history (#3957): append one event (``review_history.Note``), read a
    #: pull request's events at every head, and forget them once it merged or closed. A head's
    #: pass, findings and review chat are read from it alone (#3956).
    review_event: review_history.Note = review_history.no_note
    reviews: Callable[[str], Iterable[review_history.ReviewEvent]] = lambda pull: ()
    forget_reviews: Callable[[str], object] = lambda pull: None
    clock: Callable[[], float] = time.time
    #: Register, for the Work's chat, one wake-on wait per body (``wake_on.parse_request``'s
    #: keywords: ``deck_deploy`` or ``deployment``) carrying ``then`` for when it ends
    #: (#4253); whether every one was stored. ``None``: the chat is told to register them.
    #: Its waits on these merged pull requests end quietly: this wait answers them.
    wait_deploy: Callable[[str, list[str], list[dict], str], bool] | None = None
    #: ``merge_told(chat, refs)``: the release told the chat these merged (#4753), so the
    #: chat's own waits on those merges end without a wake of their own.
    merge_told: Callable[[str, list[str]], object] | None = None
    #: Append one sentence of evidence to the Work's summary's ``correctness`` part (#4253);
    #: whether it was written. ``None``: the chat is asked to rewrite it (``READY_TEXT``).
    note_evidence: Callable[[str, str], bool] | None = None
    #: Run this Work's last verification of a repository again at a head (#4253); whether a
    #: run was queued. ``None`` or ``False``: the chat is told to run it.
    #: Called as ``(work_id, repository, head)``, and with ``command=[...]``: a light pull
    #: request's command (#4399), or the repository's ``test_command`` (#5068).
    rerun_verification: Callable[..., Awaitable[bool]] | None = None
    #: Whether a design review of the Work's issue was asked for and has not answered yet
    #: (#4781), a local read: its review then waits on that, not on ``pre-review-done``,
    #: which the design gate refuses until the design passes.
    design_waits: Callable[[str], bool | None] = lambda work_id: False
    #: Lighter review (#4399, ``light_review.LightReview``): ``None`` where it is off.
    light: object | None = None
    #: The heads a green verification of exactly one of the commands proves (#4399), called
    #: as ``(work_id, commands)``: ``Policy.light_commands`` of the pull request's repository.
    script_green_heads: Callable[[str, tuple], Awaitable[set[str]]] | None = None
    #: The heads a verification of one of the commands failed at, and whether one runs
    #: (#4401 review): only these hold off the light rerun and its tell, never another run.
    script_failed_heads: Callable[[str, tuple], Awaitable[set[str]]] | None = None
    script_verifying: Callable[[str, tuple], Awaitable[bool]] | None = None
    #: Run a coroutine function after a delay in seconds (#3033 review): the one wake on a
    #: clock, for a branch update that has not shown on GitHub. ``None`` uses the event loop.
    later: Callable[[float, Callable[[], Awaitable[object]]], object] | None = None
    #: An epic's Release press (#5261, ``epic_release_press.ReleaseGitHub``): its GitHub
    #: reads and the pull requests it opens. ``None`` refuses every press.
    release_github: object | None = None
    #: ``(issue repository, number, pull repository)``: ``epic/<n>`` of the opted-in epic the
    #: issue is a part of, "" for none, and why it could not be read (#5269,
    #: ``epic_branch.stack_reader``). ``None``: a merge into another branch is an ordinary one.
    epic_of: Callable[[str, int, str], Awaitable[tuple[str, str]]] | None = None
    #: The Work's recorded live check, ``(result, when in epoch seconds)`` (#5269).
    live_answer: Callable[[str], tuple[str, float] | None] = lambda work_id: None
    #: What the deck's database keeps of a part after its chat left the deck's view (#5304);
    #: raises when unread. ``None``: only what ``pulls`` sees counts.
    stored_part: Callable[[str], StoredPart] | None = None
    #: When the message with this id was first stored, in epoch seconds (#5269).
    told_at: Callable[[str], float | None] = lambda message_id: None
    #: When the owner pressed Finish, in epoch seconds (#5269).
    finished_at: Callable[[str], float | None] = lambda work_id: None
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)


class WorkReleaseService:
    """Merge each switched Work, from its events, once it may."""

    def __init__(self, store: ReleaseStore, ports: Ports, *, enabled: bool = True) -> None:
        self.store = store
        self.ports = ports
        self._enabled = bool(enabled)
        #: ``(work_id, pull)``: check the fix pushed before a late ``minor`` or ``no-code``
        #: verdict came against it (#4474); the router's ``late_fixed``, set once it is made.
        self.on_late: Callable[[str, str], Awaitable[object]] | None = None
        self._task: asyncio.Task | None = None
        self._sweep: asyncio.Task | None = None
        #: Works that became first in a merge queue, evaluated once the lock that moved them up
        #: is let go (#3022).
        self._wakes: set[str] = set()
        #: The one timed look per Work, for an update that has not landed (#3033 review).
        self._timers: dict[str, object] = {}
        self._looks: set[asyncio.Task] = set()
        #: The bench's queued look per Work, removed once it starts (#4399, rev 11).
        self._bench_look_queued: dict[str, asyncio.Task] = {}
        #: When each Work was last evaluated (this process's clock), for the look at each
        #: line's first (#3034).
        self._looked: dict[str, float] = {}
        self._jobs_revision = 0
        #: Told the chat a verdict reached and which pull requests it is about (``None``: the
        #: whole Work), so those review waits end quietly (#3183).
        self.on_review_answer: Callable[[str, Iterable[str] | None, str], object] | None = None
        #: The head each deck reviewer's findings stand at, by request id, from
        #: ``stale_findings`` until ``on_findings`` writes them with whether they were told.
        self._findings_heads: dict[str, tuple[str, str, str]] = {}
        #: The parts that merged into an epic's branch and wait for its release (#5269).
        self.waits = EpicWaits(self)

    def _review_answered(
        self,
        work_id: str,
        entry: dict,
        key: str,
        pulls: Iterable[str] | None,
        *,
        recorded=False,
        answer_at=None,
    ) -> None:
        """A verdict or findings were taken and told: the chat waits on no review of ``pulls``.

        Only once the message under ``key`` is stored (#3183 review): a message the store
        refused leaves the wait, whose timeout still wakes the agent.
        """
        chat = self.ports.chat(work_id)
        if (
            not chat
            or self.on_review_answer is None
            or (not recorded and key not in (entry.get("told") or []))
        ):
            return
        try:
            if answer_at is None:
                self.on_review_answer(chat, pulls, work_id)
            elif pulls:
                self.on_review_answer(chat, pulls, work_id, answer_at=answer_at)
        except Exception:  # noqa: BLE001 - a stale wait times out on its own
            log.warning("work-release: ending review waits of %s failed", work_id, exc_info=True)

    # --- who this is for ---

    def handles(self, work_id: str) -> bool:
        """Does the deck release this Work?"""
        repository = _repository_of(work_id)
        return self._enabled and bool(repository) and self.ports.switched(repository)

    async def review_strictness(self, work_id: str) -> str:
        """How strict this Work's review is (#5344), for the review chat a request opens."""
        return await review_strictness(work_id, self.ports.policy, self.ports.issue_labels)

    # --- lifecycle: the watch on jobs and chats ---

    def start(
        self,
        bus: object | None = None,
        scanned: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        """``scanned`` waits for the first scan of the chats, which tell a Work's pull requests."""
        if self._enabled and self._task is None and bus is not None:
            self._task = asyncio.create_task(self.watch_jobs(bus), name="work-release-jobs")
            # Its own task, so the watch subscribes at once rather than after the reads.
            self._sweep = asyncio.create_task(
                self.look_at_reviewed(scanned), name="work-release-start"
            )
            self.waits.start()

    async def stop(self) -> None:
        for timer in self._timers.values():
            with contextlib.suppress(Exception):
                timer.cancel()  # type: ignore[attr-defined]
        self._timers.clear()
        await self.waits.stop()
        sweep, self._sweep = self._sweep, None
        if sweep is not None:
            sweep.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweep
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def watch_jobs(self, bus: object) -> None:
        """Look again at waiting Works when the job queue or a chat moves."""
        with bus.subscribe("jobs", "sessions") as subscription:
            while True:
                await subscription.get()
                while subscription.get_nowait() is not None:
                    pass  # a burst of moves is one look
                # From the revisions, not the queued events: a full queue drops the oldest
                # event, and a dropped ``jobs`` would strand a Work waiting on its tests.
                topics = subscription.changed_topics()
                try:
                    await self.on_tests(jobs="jobs" in topics, chats="sessions" in topics)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("work-release: looking again after a job failed")

    async def look_at_reviewed(
        self, scanned: Callable[[], Awaitable[object]] | None = None
    ) -> None:
        """Evaluate every Work holding a review pass once, at start (#2960).

        ``awaiting_merge`` is written only by an evaluation, which runs on an event; a Work
        that was reviewed and tested before a restart would otherwise wait for its next event
        to read Ready for merge. After ``scanned``: before the chats are scanned a Work reads no
        pull requests, and would wait for its next event to merge (#2982).
        """
        if scanned is not None:
            await scanned()
        # One walk of the deck for the whole look, never one per Work: asking each Work for
        # its pull requests walked every registration a thousand times, 88 s on 2026-11-02
        # (#4016).
        lookup = self.ports.pulls_lookup
        pulls = lookup() if lookup is not None else None
        recover = final_review.recovering(self.final_pool) if self.final_pool else set()
        works = dict.fromkeys(self.store.works)
        for ref in recover:
            repo, _, n = ref.partition("#")
            if n.isdigit() and (owner := self.final_router._owner_of_pull(repo, int(n))):
                works["github_issue:" + owner[1]] = None
        for work_id in works:
            # A skipped Work awaits nothing else: without this the whole run of them is one
            # block of the event loop, seconds long on a deck with many Works (#3975).
            await asyncio.sleep(0)
            if not self.handles(work_id):
                continue
            # A held pass too: the restart lost the timer that would read it again (#4124).
            # A required-check wait too (#5552 review): its deadline lived in the lost timer,
            # and a CI that missed the event sends no webhook to bring it back.
            if (
                not self._holds_pass(work_id)
                and not self._waits_required(work_id)
                and not self._has_pass(work_id, pulls)
                and not (recover and recover.intersection((pulls or self.ports.pulls)(work_id)))
            ):
                continue
            try:
                answer = await self.evaluate(work_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("work-release: evaluating %s at start failed", work_id, exc_info=True)
                # The restart lost its timer, and nothing else may come by.
                await self._retry_raised_look(work_id, pulls)
                continue
            # Every answer, so a reviewed Work that did not turn Ready for merge can be read
            # off the journal: a label, an unreadable pull request or none known yet (#3080).
            log.info("work-release: %s at start: %s", work_id, answer)

    def _mark_retry(self, work_id: str, entry: dict, reason: str) -> None:
        """Look again after the back-off: the look stopped on a failed read (#3023).

        A timed look (``_look_later``), not a stored due time: a restart loses the timer, and
        the start's look at every reviewed Work or one holding a pass, the only Works marked,
        sets it again."""
        now = self.ports.clock()
        mark = entry.get("retry") if isinstance(entry.get("retry"), dict) else {}
        since = float(mark.get("since", now))
        if now - since > RETRY_MAX_AGE_S:
            log.warning(
                "work-release: giving up looking again at %s after a day of failed reads (%s)",
                work_id,
                reason,
            )
            entry.pop("retry", None)
            return
        backoff = Backoff(first=RETRY_FIRST_S, cap=RETRY_MAX_S)
        backoff.next_s = float(mark.get("delay", 0.0))
        delay = backoff.failed()
        entry["retry"] = {"since": since, "delay": delay}
        log.info("work-release: %s: %s; looking again in %.0fs", work_id, reason, delay)
        self._look_later(work_id, delay)

    async def _retry_raised_look(
        self, work_id: str, pulls: Callable[[str], Iterable[str]] | None = None
    ) -> None:
        """A look that raised is a failed read too: looked at again after the back-off."""
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            if self._holds_pass(work_id) or self._has_pass(work_id, pulls):
                self._mark_retry(work_id, entry, "the look raised")
                self.store.put(work_id, entry)

    async def look_after_ship(self, work_id: str) -> str:
        """The one look a Ship now press makes once it left the running list (#4558
        redesign), on success, refusal or crash alike. One that raises leaves the Work due for
        a timed look, with a pass or without one: nothing else may come by, as every look
        during the press was spent on "under way"."""
        try:
            return await self.evaluate(work_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - looked at again after the back-off
            log.warning(
                "work-release: the look after Ship now of %s failed", work_id, exc_info=True
            )
            async with self._lock(work_id):
                entry = self._round_entry(work_id)
                self._mark_retry(work_id, entry, "the look after a Ship now press raised")
                self.store.put(work_id, entry)
            return ""

    # --- entry points ---

    async def on_unreadable_verdict(
        self, work_id: str, where: str, *, by: str, why: str = ""
    ) -> str:
        """Tell the Work's chat a ``/reviewed`` comment from ``by`` could not be read (#3161).

        Only from a login that may send a verdict here, so anyone's malformed comment does not
        reach the agent; once per comment (``where``, its URL). ``why`` is the word that did not
        read (#4856), so the chat does not guess at the wrong one.
        """
        if not self.handles(work_id):
            return "not released by the deck"
        if not await self._holds(work_id, by, self._verdict_tier(work_id)):
            return f"{by} may not send a review verdict here"
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            told = self._tell(
                work_id,
                entry,
                f"verdict:unreadable:{where}",
                f"AgentDeck: {by}'s review verdict at {where} could not be read"
                + (f" ({why})" if why else "")
                + ", so no verdict was recorded from it. Each line must read `/reviewed pass"
                " <head> <64-character digest> [owner/repo#n]` or `/reviewed changes-needed"
                " <head> [owner/repo#n]`; a trailing HTML comment is fine, other text is not.",
            )
            self.store.put(work_id, entry)
        return "told the Work's chat" if told else "not told (no chat, or already told)"

    async def _answers_deck_ask(self, work_id: str, by: str, chosen: list[str], head: str) -> bool:
        """Does the reviewer's verdict answer a review the deck itself asked for at ``head``?

        Where Release is needed only because the pull request's repository merges on its own
        (#4172), the deck's ``[reviewers]`` account counts at Work tier for the one pull
        request and commit the deck sent it to review (owner's choice on #4187): the ChatGPT
        review chats post as that bot, and without this a clean review there never counted.
        It is no grant of Release, so its ``/reviewed`` about any other head or repository is
        refused as before; the pass is still checked against the head and digest.
        """
        from .poller_engine.authorization import Tier, reviewer_logins

        if len(chosen) != 1 or by.casefold() not in reviewer_logins():
            return False
        events = review_history.at_head(self._history(chosen[0]), head)
        if not any(event.kind == review_history.ASKED for event in events):
            return False
        return await self._holds(work_id, by, Tier.WORK)

    async def _tell_untrusted_reviewer(
        self, work_id: str, by: str, head: str, tier: str, *, repository_only: bool = False
    ) -> None:
        """Tell the Work's chat once per head that the reviewer's own verdict was refused (#3901).

        Only the ``[reviewers]`` account, so anyone else's ``/reviewed`` stays unheard. Without
        it the chat read "no verdict reached this chat" and asked for review after review.
        """
        from .poller_engine.authorization import reviewer_logins

        if by.casefold() not in reviewer_logins():
            return
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            told = self._tell(
                work_id,
                entry,
                f"verdict:untrusted:{by.casefold()}:{head[:12]}",
                (
                    f"AgentDeck: {by}'s review verdict at {head[:12]} was not recorded, because"
                    f" its pull request is in a repository that merges on its own"
                    f" (`auto_release` on its `[[repos]]` entry), where a verdict needs the"
                    f" {tier} tier, and {by} does not hold it. There its verdict counts only"
                    " when it answers a review the deck asked for at that exact commit. Do not"
                    " ask for it to be given Release: that would let it merge the project's"
                    " other repositories too. Ask the deck for a review of the current head"
                    " (`review-request`) instead."
                    if repository_only
                    else f"AgentDeck: {by}'s review verdict at {head[:12]} was not recorded,"
                    f" because on this project a verdict needs the {tier} tier and {by} does"
                    " not hold it. Another review will end the same way. Ask the owner to add"
                    " it to `allow` under `[authorization.release]` in the project's poller"
                    " file and run `agentdeck-project update`, then ask for the review again. A"
                    " Merge press does not stand in for the missing pass."
                ),
            )
            if told:
                self.store.put(work_id, entry)

    def capture_final(self, work, pull, head, request, text, *, at=None, verdict=False):
        """Keep late evidence on its original request. None leaves ordinary routing intact."""
        if not self.final_pool or not text or not request:
            return None
        limit = self.review_decision(work, pull)
        if limit.request != request or not same_commit(limit.head, head):
            return None
        if limit.granted and final_review.current(self._history(pull), limit):
            # The durable grant superseded this task, even before the next ask.
            return True
        if not review_limit.final_receipt(limit, self._history(pull), work):
            return None
        body = final_review.content(text)
        stored = self._note(
            pull,
            limit.head,
            review_history.FINDINGS,
            "final-evidence:" + final_review.digest(pull, request, body),
            dict(
                request=request,
                final_evidence=work,
                told=False,
                text=review_history.clip_findings(body),
                full_text=body,
            ),
            at=at,
        )
        if stored:
            self._look_soon(work, 1)
        # The first verdict still needs classification after a findings-only receipt.
        if stored and verdict and limit.kind == review_history.FINDINGS:
            return limit
        return stored

    async def capture_verdict(
        self, work, pull, head, request, command, at, word, digest, *, expected="", by=None
    ):
        """Finish a findings-only receipt on its original input even during a draft."""
        receipt = self.capture_final(work, pull, head, request, command, at=at, verdict=True)
        if not request or not self.final_pool:
            return receipt
        key = "final-verdict:" + final_review.digest(pull, request)
        if not isinstance(receipt, review_limit.Decision):
            return receipt
        original = receipt.head
        history = self._history(pull)
        facts = await self.ports.read_pull(pull)
        design = word in (NO_CODE, MINOR) and any(
            has_design_finding(text) for text in final_review.source(history, receipt)
        )
        if not design and facts and not facts.draft and same_commit(facts.head, original):
            return None  # Keep ordinary delivery and live proof checks on a ready head.
        asks = [
            e
            for e in history
            if e.kind == review_history.ASKED
            and e.head == original
            and e.data.get("request") == request
        ]
        reviewed = review_history.last_digest(asks)[1] or expected
        data = dict(request=request, final_evidence=work, digest=reviewed, by=by)
        kind = review_history.CHANGES
        if design:
            word = "changes-needed"
        if word != "changes-needed":
            if (
                not reviewed
                or reviewed != (digest or "").lower()
                or (expected and reviewed != expected)
            ):
                return False
            if (
                facts
                and facts.head == original
                and await self.ports.digest(pull, original) != reviewed
            ):
                return False
            if word == "pass":
                kind = review_history.PASS
            elif word in (NO_CODE, MINOR):
                kind = review_history.NO_CODE
                data["minor"] = word == MINOR
            else:
                return False
        stored = self._note(pull, original, kind, key, data, at=at)
        if stored:
            self._look_soon(work, 1)
        return stored

    async def on_verdict(
        self,
        work_id: str,
        verdict: str,
        head: str,
        digest: str,
        targets: Iterable[str] = (),
        *,
        by: str | None = None,
        source: str = "",
        at: float | None = None,
        stamp: str = "",
        command: str = "",
        handoff=None,
        delivery_key="",
        answer_at=None,
    ) -> str:
        """Take a reviewer's verdict; answer what became of it, for a log or a receipt.

        ``by`` is the GitHub login that posted it; ``None`` is the deck's own reviewer through
        ``/api/deck-request``, which the deck trusts as the Poller trusts its request file. A
        login must hold the tier the Poller asks of a ``/reviewed`` here (``_verdict_tier``).
        ``source`` is the comment's or the request's own id, which keys its history event, and
        ``at`` the comment's own time, which dates it (the deck's clock when ``None``).
        ``stamp`` is the round id the comment was stamped with (#4386), "" when none.
        """
        if not self.handles(work_id):
            return "not released by the deck"
        pulls = sorted(set(self.ports.pulls(work_id)))
        targets = tuple(targets)
        named = [_match(pull, target) for target in targets for pull in pulls]
        chosen = sorted({pull for pull in named if pull})
        if not targets:
            # A verdict naming a pull request this Work does not count is not about its only
            # one: beside another verdict in one comment, it names another repository (#3161).
            chosen = pulls if len(pulls) == 1 else []
        if by is not None:
            # The tier of the pull request it is about (#4172), every one of the Work's when it
            # names none this Work counts.
            tier = self._verdict_tier(work_id, chosen)
            if not await self._holds(work_id, by, tier):
                name = tier.value.capitalize()
                # Release only because of a repository's own switch (#4172): granting it
                # project-wide would let this login merge every other repository too.
                alone = not self.ports.policy(_repository_of(work_id)).auto_release
                repository_only = alone and name == "Release"
                if not (
                    repository_only and await self._answers_deck_ask(work_id, by, chosen, head)
                ):
                    await self._tell_untrusted_reviewer(
                        work_id, by, head, name, repository_only=repository_only
                    )
                    return f"{by} may not send a review verdict here (it holds no {name} tier)"
        if len(chosen) != 1:
            return _unplaced(pulls, chosen)
        pull = chosen[0]
        request = self._answer_request(pull, head, stamp, source)
        if request is None:
            return f"{pull} cannot match this answer to the current review; {FINDINGS_DROPPED}"
        captured = await self.capture_verdict(
            work_id, pull, head, request, command, at, verdict, digest, by=by
        )
        if captured is not None:
            if not captured:
                return f"{pull}: final review receipt unavailable"
            return FINAL_RECEIPT
        design = verdict in (NO_CODE, MINOR) and self._design_round(pull, head)
        if design:
            # A design finding asks for a redesign the owner approves before any code
            # (#4858): the round holds as changes-needed whatever the reviewer called it.
            verdict = "changes-needed"
        if verdict in ("changes-needed", NO_CODE, MINOR):
            standing = await self._standing_head(pull, head)
            if standing is None and not handoff and verdict in (NO_CODE, MINOR):
                late = await self._late_hold(pull, head, digest, stamp)
                if late is not None:
                    answer = await self._take_late(
                        work_id, pull, verdict, late, by=by, source=source, at=at, stamp=stamp
                    )
                    if answer.startswith(LATE_TAKEN) and self.on_late is not None:
                        # Outside the lock: the router's check takes it afresh (#4474).
                        try:
                            await self.on_late(work_id, pull)
                        except Exception:  # noqa: BLE001 - unchecked: the live head is reviewed
                            log.warning(
                                "work-release: %s's late fix unchecked", pull, exc_info=True
                            )
                    return answer
            if standing is None:
                if verdict == "changes-needed" and not handoff:
                    # A refusal of a CI fix the agent has pushed past still drops a press held
                    # for that fix (#4574): the newer head would otherwise take its place.
                    await self._refuse_left_fix(work_id, pull, head)
                # Findings about a commit the branch has left are dropped (#3192): the chat
                # that asked for them was replaced, and the current head has its own review.
                return f"{pull} moved past {head[:12]}; {FINDINGS_DROPPED}"
            # A no-code verdict that does not match the diff now holds as changes-needed: its
            # fix is reviewed again (#3322).
            held = (
                await self._no_code_hold(pull, head, digest)
                if verdict in (NO_CODE, MINOR)
                else None
            )
            merged = bool(standing) and await self._merged(pull)
            async with self._lock(work_id):
                if handoff:
                    await handoff()
                replaced = self._replaced(pull, head, stamp)
                if replaced:
                    return replaced
                entry = self._round_entry(work_id)
                # A late comment older than the newest verdict is not the newer word, since
                # history dates each by its own time: only its row is kept.
                late = self._outdated(entry, pull, head, at)
                at_head = standing or self._full_head(pull, head)
                # A verdict answers the newest round at the head it names (#4386), and moves
                # nothing once that round is settled: the reviewer's own line on findings the
                # owner already accepted is kept as a row at its head, where it counts for
                # nothing as a late escalation copy does not (#4069); an old round's answer
                # after a newer review was asked at the head its change was carried to is not
                # written, since at its own head it would read as the newest verdict. A review
                # asked again at the same head is a new chat only once no reviewer holds the
                # old one (``chat_review.ReviewBusy``), so the old round's line was posted before
                # that ask and ``late`` (its comment's own time) already keeps it from moving
                # anything; a line posted after it is the new chat's.
                reviewed = self._full_head(pull, head)
                settled = (
                    ""
                    if late
                    else review_history.settled_round(self._history(pull), reviewed, standing or "")
                )
                if settled:
                    if settled == review_history.ACCEPTED:
                        kind = review_history.NO_CODE if held else review_history.CHANGES
                        data = {"by": by or "", "chat": self.review_chat(pull, head) or ""}
                        if held and verdict == MINOR:
                            data["minor"] = True
                        if not held and verdict in (NO_CODE, MINOR):
                            data[mechanism_check.ASKED] = verdict  # still a minor round (#4596)
                        key = f"{source}:{pull}" if source else f"settled:{pull}@{reviewed}:{at}"
                        self._note(pull, reviewed, kind, key, data, at=at)
                    return f"{pull} at {head[:12]}: {SETTLED_ROUND}"
                if not late:
                    if not (pull in _held_for_fix(entry) and verdict in (NO_CODE, MINOR)):
                        # A held press keeps through a minor fix, whose pass is carried
                        # (#4574); any other refusal drops a press, visibly where it was not for
                        # this head.
                        self._refuse_press(work_id, entry, pull, reviewed)
                        entry.pop("asked", None)
                    self._drop_held(entry, pull)  # not read again
                    # Out of line with all its pull requests, not only this one: the Work
                    # merges nothing without this pass, so another of them first in line would
                    # hold the line until the Work's next event (#3033).
                    self._leave(work_id)
                # Read by the Work's line until a push or a pass answers them (#3097).
                told = bool(self.ports.chat(work_id)) and not late
                word = (MINOR if verdict == MINOR else NO_CODE) if held else "changes-needed"
                message_key = _round_key(
                    entry, f"verdict:{word}:{pull}@{head[:12]}", self.review_chat(pull, head)
                )
                message_key = delivery_key or message_key
                reviewer = self._reviewer(pull, head, by)
                if merged:
                    # The owner merged it by hand while the review ran (#4189): it cannot
                    # be fixed before merging any more, only after.
                    text = (
                        f"AgentDeck: the review of {pull} at {head[:12]} ({reviewer}) asks for"
                        f" changes, but {pull} had already merged before it finished. Fix the"
                        f" findings in a follow-up pull request. {SIBLING_SWEEP_ASK}"
                        f" {ACCEPT_OPTION_ASK}"
                    )
                elif held and verdict == MINOR:
                    text = MINOR_TEXT.format(
                        pull=pull, head=head[:12], reviewer=reviewer, lines=MINOR_LINES
                    )
                elif held:
                    text = NO_CODE_TEXT.format(pull=pull, head=head[:12], reviewer=reviewer)
                else:
                    text = (
                        f"AgentDeck: the review of {pull} at {head[:12]} ({reviewer}) asks for"
                        f" changes, so it will not merge. Fix the findings. {SIBLING_SWEEP_ASK}"
                        f" {ACCEPT_OPTION_ASK} Then push and mark it ready again."
                    )
                    if verdict == "changes-needed" and told:
                        # The reviewer's findings came first, before it said this round is not
                        # minor: its mechanism check goes with this message (#4596).
                        mechanism = self._verdict_mechanism(pull, at_head, reviewed, message_key)
                        text = f"{text}\n\n{mechanism}" if mechanism else text
                limit = self.review_decision(work_id, pull) if not late else review_limit.Decision()
                limited = limit.defer and not merged
                if not late and not limited and not delivery_key:
                    self._tell(work_id, entry, message_key, text)
                self.store.put(work_id, entry)
                kind = review_history.NO_CODE if held else review_history.CHANGES
                data = {"by": by or "", "chat": self.review_chat(pull, head) or ""}
                data["told"] = (
                    message_key in entry.get("told", ()) if delivery_key else told and not limited
                )
                if delivery_key:
                    data["delivery"] = f"work-release:{work_id}:{delivery_key}"
                    if not late and not limited:
                        data["pending_message"] = text
                if limited and held:
                    # Recovery can store the verdict before delivery. Replay by request id.
                    data["resume"] = text
                if held and "files" in held:
                    data["files"] = held["files"]
                if held and verdict == MINOR:
                    data["minor"] = True
                if not held and verdict in (NO_CODE, MINOR):
                    data[mechanism_check.ASKED] = verdict  # still a minor round (#4596)
                data["request"] = request
                key = f"{source}:{pull}" if source else message_key
                if not self._note(pull, at_head, kind, key, data, head, at=at, hold=entry):
                    self.store.put(work_id, entry)
                elif delivery_key and not late and not limited:
                    self._tell(work_id, entry, message_key, text)
                    self.store.put(work_id, entry)
                elif limited:
                    current = self.review_decision(work_id, pull)
                    self._review_answered(
                        work_id, entry, key, [pull], recorded=True, answer_at=answer_at
                    )
                    if self.final_pool:
                        self._look_soon(work_id, 1)
                    if current.kind == review_history.NO_CODE:
                        self._resume_review(work_id, entry, pull, current, text)
                        self.store.put(work_id, entry)
                # Ended only for a verdict taken and told (#3183 review): a refused one leaves
                # the wait to its timeout, so the agent still looks.
                if not late:
                    self._review_answered(work_id, entry, message_key, [pull], answer_at=answer_at)
            if late:
                return f"{pull}'s verdict is older than its newest; {FINDINGS_DROPPED}"
            await self._wake_next(work_id)  # the next in line, once this lock is let go
            if verdict in (NO_CODE, MINOR) and not held:
                return (
                    f"changes needed on {pull}: its {verdict} verdict does not match the diff"
                    f" at {head[:12]}, so a fix is reviewed again"
                )
            if design:
                return (
                    f"changes needed on {pull}: its findings at {head[:12]} hold a design"
                    " finding, which is never a minor or no-code fix"
                )
            return f"{verdict} fixes needed on {pull}" if held else f"changes needed on {pull}"
        return await self._take_pass(
            work_id,
            pull,
            head,
            digest,
            by=by,
            source=source,
            at=at,
            stamp=stamp,
            handoff=handoff,
            delivery_key=delivery_key,
            answer_at=answer_at,
        )

    def _late_ok(self, pull: str, old: str, stamp: str) -> bool:
        """Whether a ``minor`` or ``no-code`` verdict about ``old``, a head the branch left,
        still answers ``pull``'s newest round (#4474): findings stand at ``old``, the stamped
        chat (when stamped) reviewed ``old``, and no head after them has an answer of its own.
        A review asked or a chat opened since is allowed: the fix push started it."""
        history = self._history(pull)
        findings = [
            event
            for event in review_history.at_head(history, old)
            if event.kind == review_history.FINDINGS
        ]
        if not findings:
            return False
        since = max((event.at, event.seq) for event in findings)
        stamp = (stamp or "").lower()
        if stamp:
            own = [
                event
                for event in history
                if event.kind == review_history.CHAT
                and str(event.data.get("round") or "").lower() == stamp
            ]
            if not own or not all(same_commit(event.head, old) for event in own):
                return False
        answers = {
            review_history.PASS,
            review_history.CHANGES,
            review_history.NO_CODE,
            review_history.FINDINGS,
            review_history.ESCALATED,
        }
        return not any(
            event.kind in answers
            and not same_commit(event.head, old)
            and (event.at, event.seq) > since
            for event in history
        )

    async def _late_hold(self, pull: str, head: str, digest: str, stamp: str) -> dict | None:
        """What a ``minor`` or ``no-code`` verdict about ``head`` keeps when the agent pushed
        its fix before the verdict came (#4474), or ``None``: then it is dropped, as any word
        about a head the branch left is. ``_late_ok`` holds, the digest is the one the deck
        gave the reviewer at that head, and the live head descends from it."""
        if self.ports.late_read is None or len(head or "") < 7:
            return None
        old = self._full_head(pull, head)
        if not self._late_ok(pull, old, stamp):
            return None
        given = {
            str(event.data.get("digest") or "").lower()
            for event in review_history.at_head(self._history(pull), old)
            if event.kind == review_history.ASKED
        }
        if not digest or digest.lower() not in given:
            return None
        facts = await self.ports.read_pull(pull)
        if facts is None or facts.state != "OPEN" or not facts.head:
            return None
        live = facts.head.lower()
        if same_commit(live, old):
            return None
        try:
            ahead, files = await self.ports.late_read(pull, old, live)
        except Exception:  # noqa: BLE001 - unread is dropped, and the live head is reviewed
            log.warning("work-release: %s's late verdict unread", pull, exc_info=True)
            return None
        if not ahead:
            return None
        held: dict = {"head": old, "live": live}
        if files is not None:
            held["files"] = sorted(files)
        return held

    async def _take_late(
        self,
        work_id: str,
        pull: str,
        verdict: str,
        late: dict,
        *,
        by: str | None,
        source: str,
        at: float | None,
        stamp: str,
    ) -> str:
        """Keep a late ``minor`` or ``no-code`` verdict at the head it names (#4474) and tell
        the agent its pushed fix is checked against it. The live head's review, its ask and
        the Work's place in line are left alone: the router's check of the fix ends them, or
        that review goes on. The same round rules as ``on_verdict``, read under the lock."""
        old, live = late["head"], late["live"]
        async with self._lock(work_id):
            history = self._history(pull)
            replaced = review_history.replaced_round(history, stamp, late_from=old)
            if replaced:
                return (
                    f"{pull} at {old[:12]}: from review chat {replaced}, which a newer review"
                    f" replaced; {FINDINGS_DROPPED}"
                )
            if not self._late_ok(pull, old, stamp):
                return f"{pull} moved past {old[:12]}; {FINDINGS_DROPPED}"
            entry = self._round_entry(work_id)
            if self._outdated(entry, pull, old, at):
                return f"{pull}'s verdict is older than its newest; {FINDINGS_DROPPED}"
            reviewer = self._reviewer(pull, old, by)
            data: dict = {"by": by or "", "chat": self.review_chat(pull, old) or ""}
            data["late"] = live
            if "files" in late:
                data["files"] = late["files"]
            if verdict == MINOR:
                data["minor"] = True
            word = MINOR if verdict == MINOR else NO_CODE
            message_key = _round_key(
                entry, f"verdict:{word}:{pull}@{old[:12]}", self.review_chat(pull, old)
            )
            key = f"{source}:{pull}" if source else f"late:{pull}@{old}:{at}"
            settled = review_history.settled_round(history, old, "")
            if settled == review_history.ACCEPTED:
                self._note(pull, old, review_history.NO_CODE, key, data, at=at)
                return f"{pull} at {old[:12]}: {SETTLED_ROUND}"
            data["told"] = bool(self.ports.chat(work_id))
            if not self._note(pull, old, review_history.NO_CODE, key, data, at=at):
                return f"{pull}'s verdict at {old[:12]} {UNRECORDED}"
            what = (
                f"minor fixes (at most {MINOR_LINES} lines of code)"
                if verdict == MINOR
                else "fixes that need no code"
            )
            text = LATE_TEXT.format(
                pull=pull, head=old[:12], reviewer=reviewer, what=what, live=live[:12]
            )
            self._tell(work_id, entry, message_key, text)
            self.store.put(work_id, entry)
        return f"{LATE_TAKEN} on {pull} at {old[:12]}; its fix at {live[:12]} is checked"

    def _answer_request(self, pull, head, stamp, source):
        token = ""
        if self.review_pool and source:
            rows = self.review_pool.rows(
                "SELECT token FROM review_answer WHERE action=?", (source.removeprefix("request:"),)
            )
            if rows:
                token = rows[0]["token"]
        return review_limit.answer_request(self._history(pull), head, stamp, token)

    def _replaced(self, pull: str, head: str, stamp: str) -> str:
        """Why a verdict stamped ``stamp`` answers nothing, when its review chat was replaced
        by a newer one (#4386), else "". One rule for every verdict, a pass as findings, read
        under the Work's lock: an old round's answer, whatever its time or head, writes no
        row, so the new round stays unanswered and its reviewer still starts, and ends with
        ``FINDINGS_DROPPED``, so its comment is not handed on either."""
        replaced = review_history.replaced_round(self._history(pull), stamp)
        if not replaced:
            return ""
        return (
            f"{pull} at {head[:12]}: from review chat {replaced}, which a newer review"
            f" replaced; {FINDINGS_DROPPED}"
        )

    async def _take_pass(
        self,
        work_id: str,
        pull: str,
        head: str,
        digest: str,
        *,
        by: str | None,
        source: str,
        at: float | None,
        stamp: str = "",
        handoff=None,
        delivery_key="",
        answer_at=None,
    ) -> str:
        """Record a pass at ``pull``'s current head and diff; answer what became of it.

        A read that failed says nothing about the pass, so it is held and read again (#4124).
        Anything that does say no is told to the Work's chat, which otherwise reads the pass
        comment and waits for a merge that will not come.

        A pass from a review chat a newer one replaced is dropped (#4386), unless that newer
        chat was opened for another pull request and nothing since asked about or answered this
        one at this head (``review_history.kept_pass``, #4665). A kept pass is then the stamped
        chat's throughout: its row, its key and every message name that chat, not the newer one.
        """
        args = (work_id, pull, head, digest, by, source, at, stamp)
        async with self._lock(work_id):
            # A pass delivered late neither replaces a newer one held here nor is announced
            # over newer findings, which history keeps first whatever becomes of it.
            entry = self._round_entry(work_id)
            replaced = self._replaced(pull, head, stamp)
            kept = (
                review_history.kept_pass(self._history(pull), stamp, pull, head)
                if replaced
                else ""
            )
            if kept:
                log.info("work-release: %s's pass at %s kept from %s", pull, head[:12], kept)
                replaced = ""
            refuse = functools.partial(self._refuse_pass, chat=kept or None)
            if replaced:
                # A pass held for a read goes only when it is this same replaced chat's: the
                # newer chat's own held pass is its round's answer, read again later (#4386).
                held = (entry.get(HELD_PASSES) or {}).get(pull) or {}
                if str(held.get("stamp") or "").lower() == stamp.lower() and self._drop_held(
                    entry, pull
                ):
                    self.store.put(work_id, entry)
                return replaced
            if self._outdated(entry, pull, head, at):
                # A hold no newer than this pass was overtaken too: a read would only find so.
                if not _older_than_held(entry, pull, at) and self._drop_held(entry, pull):
                    self.store.put(work_id, entry)
                return f"{pull}'s pass is older than its newest verdict; {FINDINGS_DROPPED}"
            facts = await self.ports.read_pull(pull)
            if handoff:
                await handoff()
            if facts is None:
                return self._hold_pass(*args, chat=kept or None)
            if facts.state == "MERGED":  # needs no pass any more
                entry = self._round_entry(work_id)
                changed = self._drop_held(entry, pull)
                told = ""
                # Told only for the diff that merged: a wrong digest passed nothing (#4189).
                if same_commit(facts.head, head):
                    current = await self.ports.digest(pull, facts.head)
                    if current and current == digest.lower():
                        told = self._tell_late_pass(
                            work_id, entry, pull, facts.head, head, by, chat=kept or None
                        )
                if changed or told:
                    self.store.put(work_id, entry)
                if told:
                    self._review_answered(work_id, entry, told, [pull])
                return f"{pull} is not open at {head[:12]}" + ("; told as merged" if told else "")
            if facts.state != "OPEN":
                return refuse(
                    work_id,
                    pull,
                    head,
                    f"{pull} is not open at {head[:12]}",
                    "the pull request was closed without merging. Reopen it and ask for the"
                    " review again (`review-request`) if it should still merge",
                )
            current = await self.ports.digest(pull, facts.head)
            if handoff:
                await handoff()
            if not same_commit(facts.head, head) and not self._same_change(pull, facts.head, head):
                # A pass about a head the branch left counts only where the router proved the
                # new head a base merge away and reviewed nothing new for it (#3314).
                return refuse(
                    work_id,
                    pull,
                    head,
                    f"{pull} is not open at {head[:12]}",
                    f"the branch has moved on to {facts.head[:12]}, and only a review of that"
                    " head counts",
                    ends_wait=False,
                )
            if not current:
                return self._hold_pass(*args, chat=kept or None)
            if current != digest.lower():
                return refuse(
                    work_id,
                    pull,
                    head,
                    f"the digest does not match {pull}'s diff at {facts.head[:12]}",
                    f"the digest it states does not match the diff at {facts.head[:12]}. Ask for"
                    " the review again (`review-request`)",
                )
            request = self._answer_request(pull, head, stamp, source)
            if request is None:
                return f"{pull} cannot match this pass to the current review; {FINDINGS_DROPPED}"
            passed = {
                "request": request,
                "head": facts.head,
                "digest": current,
                "at": self.ports.clock(),
            }
            chat = kept or self.review_chat(pull, facts.head) or self.review_chat(pull, head)
            if delivery_key:
                passed["pending_pass"] = True
                passed["delivery"] = f"work-release:{work_id}:{delivery_key}"
            if chat:
                passed["chat"] = chat
            if by:
                passed["by"] = by
            key = f"{source}:{pull}" if source else f"verdict:pass:{pull}@{facts.head}@{chat or ''}"
            if not self._note(pull, facts.head, review_history.PASS, key, passed, head, at=at):
                return refuse(
                    work_id,
                    pull,
                    head,
                    f"{pull}'s pass at {facts.head[:12]} {UNRECORDED}",
                    "the deck could not write it to the review history. Ask for the review again"
                    " (`review-request`)",
                )
            entry = self._round_entry(work_id)
            if self._drop_held(entry, pull):
                self.store.put(work_id, entry)
        lead = (
            f"AgentDeck: the review of {pull} at {facts.head[:12]}"
            f" ({self._reviewer(pull, facts.head, by, chat=kept or None)}) passed clean."
        )
        return await self._announce_pass(
            work_id,
            pull,
            facts.head,
            lead,
            chat=kept or None,
            handoff=handoff,
            delivery_key=delivery_key,
            answer_at=answer_at,
        )

    def _hold_pass(
        self,
        work_id: str,
        pull: str,
        head: str,
        digest: str,
        by: str | None,
        source: str,
        at: float | None,
        stamp: str = "",
        *,
        chat: str | None = None,
    ) -> str:
        """Keep a pass nothing could be read about, to read again after the back-off (#4124).
        ``chat`` is the replaced review chat whose pass is kept (#4665), named in its messages.

        Under the Work's lock. Kept in the entry, so a restart loses only the timer, and the
        start's look sets it again. A day of failed reads ends in a refusal, told to the chat.
        """
        now = self.ports.clock()
        entry = self._round_entry(work_id)
        before = (entry.get(HELD_PASSES) or {}).get(pull) or {}
        if before.get("head") != head or before.get("digest") != digest:
            before = {}
        since = float(before.get("since", now))
        if now - since > RETRY_MAX_AGE_S:
            return self._refuse_pass(
                work_id,
                pull,
                head,
                f"{pull}'s diff at {head[:12]} could not be read for a day",
                "the deck could not read the pull request's diff for a day. Ask for the review"
                " again (`review-request`)",
                chat=chat,
            )
        backoff = Backoff(first=RETRY_FIRST_S, cap=RETRY_MAX_S)
        backoff.next_s = float(before.get("delay", 0.0))
        delay = backoff.failed()
        entry.setdefault(HELD_PASSES, {})[pull] = {
            "head": head,
            "digest": digest,
            "by": by,
            "source": source,
            "stamp": stamp,  # read again with the pass: its chat may be replaced by then
            # A verdict with no time of its own is dated now, not when a read finally works.
            "at": now if at is None else at,
            "since": since,
            "delay": delay,
        }
        reviewer = self._reviewer(pull, head, by, chat=chat)
        self._tell(
            work_id,
            entry,
            f"verdict:held:{pull}@{head[:12]}",
            f"AgentDeck: the review of {pull} at {head[:12]}"
            f" ({reviewer}) sent a pass, but the deck could not read the"
            " diff to check it, so it is not recorded yet. The deck keeps the pass and reads the"
            " diff again by itself, and you will hear what became of it. Nothing merges until"
            " then, and nothing is needed from you or the owner.",
        )
        self.store.put(work_id, entry)
        log.info("work-release: %s's pass at %s held; reading in %.0fs", pull, head[:12], delay)
        self._look_later(work_id, delay)
        return f"{pull}'s pass at {head[:12]} {PASS_HELD}"

    def _refuse_pass(
        self,
        work_id: str,
        pull: str,
        head: str,
        answer: str,
        why: str,
        *,
        ends_wait: bool = True,
        chat: str | None = None,
    ) -> str:
        """Tell the Work's chat a pass was not recorded, and why; ``answer`` for the log (#4124).

        Under the Work's lock. This message is what the chat's wait on the review waited for,
        unless the branch left the head: its wait is then on the new head's review. ``chat``
        is the review chat the pass came from when it is not the head's newest (#4665).
        """
        entry = self._round_entry(work_id)
        self._drop_held(entry, pull)
        chat = chat or self.review_chat(pull, head)
        key = _round_key(entry, f"verdict:refused:{pull}@{head[:12]}", chat)
        self._tell(
            work_id,
            entry,
            key,
            f"AgentDeck: the review pass of {pull} at {head[:12]} was not recorded, so nothing"
            f" merges on it: {why}.",
        )
        self.store.put(work_id, entry)
        if ends_wait:
            self._review_answered(work_id, entry, key, [pull])
        told = key in (entry.get("told") or [])
        return f"{answer}; {REFUSAL_TOLD}" if told else answer

    @staticmethod
    def _drop_held(entry: dict, pull: str) -> bool:
        """Forget ``pull``'s held pass; whether there was one."""
        held = entry.get(HELD_PASSES)
        if not isinstance(held, dict) or held.pop(pull, None) is None:
            return False
        if not held:
            entry.pop(HELD_PASSES)
        return True

    def _waits_required(self, work_id: str) -> bool:
        """Does this Work keep a required-check sighting or unknown run (#5536)?"""
        entry = self.store.works.get(work_id) or {}
        return bool(entry.get(REQUIRED_SEEN) or entry.get(REQUIRED_UNKNOWN))

    def _holds_pass(self, work_id: str) -> bool:
        """Does this Work keep a pass waiting for a read (#4124)?"""
        return bool((self.store.works.get(work_id) or {}).get(HELD_PASSES))

    async def _read_held(self, work_id: str) -> None:
        """Try each pass this Work holds again (#4124). Outside the Work's lock, which taking
        one needs. The tier was checked when it came, so a login's lookup failing now loses
        nothing; each is looked up again, as a pass recorded here looks at the Work and may
        take the next one too."""
        for pull in sorted((self.store.works.get(work_id) or {}).get(HELD_PASSES) or ()):
            held = ((self.store.works.get(work_id) or {}).get(HELD_PASSES) or {}).get(pull)
            if not isinstance(held, dict):
                continue
            answer = await self._take_pass(
                work_id,
                pull,
                str(held.get("head") or ""),
                str(held.get("digest") or ""),
                by=held.get("by"),
                source=str(held.get("source") or ""),
                at=held.get("at"),
                stamp=str(held.get("stamp") or ""),
            )
            log.info("work-release: held pass of %s: %s", pull, answer)

    async def _announce_pass(
        self,
        work_id: str,
        pull: str,
        head: str,
        lead: str,
        *,
        chat: str | None = None,
        handoff=None,
        delivery_key="",
        answer_at=None,
    ) -> str:
        """Evaluate a pass just recorded at ``head`` and tell the Work's chat, once per head.
        ``chat`` is the review chat the pass came from when it is not the head's newest (#4665):
        its message is keyed by that chat, as its row is."""
        # Its own message carries the call to verify, so the agent hears one, not two (#2999).
        answer = await self.evaluate(work_id, tell_untested=False)
        # The Work's chat hears the pass once per head, with what the release made of it, so
        # its agent never reads "no verdict yet" off GitHub while the deck holds one (#2992).
        async with self._lock(work_id):
            if handoff:
                await handoff()
            entry = self._round_entry(work_id)
            key = f"{pull}@{head[:12]}"
            untested = entry.pop("untested", None) == key
            text = (
                f"{lead} The deck records the pass; it is not posted on GitHub."
                f" Release: {_held_now(entry, answer) or 'nothing holds it'}."
            )
            # Only a pass message this verdict sends carries the call to verify: a repeat pass
            # at a head already told about sends nothing, so the call goes on its own.
            # Each review of the head is its own message (#3183): a head reviewed again on
            # request passes again under that review chat's key, so its agent hears it.
            message_key = _round_key(
                entry, f"verdict:pass:{key}", chat or self.review_chat(pull, head)
            )
            message_key = delivery_key or message_key
            fresh = message_key not in (entry.get("told") or [])
            if not untested:
                # Tested, or the deck runs its tests again itself (#4253): the merge, the Merge
                # press or the run's own result follows, and anything that holds it has its
                # own message. Nothing to wake the chat for, but the pass counts as told, so
                # the chat's review wait ends quietly and a later pass at this head is a
                # repeat. Its agent still hears it, with its next message (#4303). A note
                # the deck could not keep is sent as a message instead, as before #4253, and
                # one it could not send either stays untold, for the next pass to try again.
                if fresh:
                    if self._keep_note(work_id, f"work-release:{work_id}:{message_key}", text):
                        told = entry.setdefault("told", [])
                        told.append(message_key)
                        del told[:-200]
                    else:
                        self._tell(work_id, entry, message_key, text)
                self.store.put(work_id, entry)
                self._review_answered(work_id, entry, message_key, [pull], answer_at=answer_at)
                return f"{PASS_RECORDED} {pull} at {head[:12]}"
            if fresh:
                text += " " + VERIFY_TEXT
            self._tell(work_id, entry, message_key, text)
            if untested:
                if fresh and message_key in (entry.get("told") or []):
                    entry["told"].append(f"verify:{key}")
                elif not delivery_key:
                    self._tell(
                        work_id,
                        entry,
                        f"verify:{key}",
                        REVIEW_PASSED_TEXT.format(ref=pull, head=head[:12]),
                    )
            if delivery_key and fresh and message_key not in entry.get("told", ()):
                entry["untested"] = key
            self.store.put(work_id, entry)
            self._review_answered(work_id, entry, message_key, [pull], answer_at=answer_at)
        return f"{PASS_RECORDED} {pull} at {head[:12]}"

    async def _no_code_hold(self, pull: str, head: str, digest: str) -> dict | None:
        """What a ``no-code`` verdict about ``pull`` at ``head`` keeps, or ``None`` (#3322).

        Only for the open pull request's current head, or one waiting on ``head``'s review
        (#5190), and the diff the reviewer read, as a pass is; anything unread or different is
        ``None``, and holds as ``changes-needed``. What it keeps is about the current head,
        where the fix is pushed.
        """
        facts = await self.ports.read_pull(pull)
        if facts is None or facts.state != "OPEN" or not facts.head:
            return None
        waited = review_history.waiting_on(self._history(pull), facts.head)
        if not same_commit(facts.head, head) and not same_commit(waited, head):
            return None
        current = await self.ports.digest(pull, facts.head)
        if not current or current != (digest or "").lower():
            return None
        files = None
        if self.ports.pull_files is not None:
            with contextlib.suppress(Exception):
                files = await self.ports.pull_files(pull)
        held: dict = {"head": facts.head.lower(), "at": self.ports.clock()}
        if files is not None:
            held["files"] = sorted(files)
        return held

    def _outdated(self, entry: dict, pull: str, head: str, at: float | None) -> bool:
        """Is a verdict dated ``at`` about ``head`` older than the newest word there: a verdict
        held or recorded, findings, or a review asked for since (#4124)? The one rule for a
        late verdict: it moves nothing, and a held pass it describes ends at its next read."""
        if at is None:
            return False
        if _older_than_held(entry, pull, at):
            return True
        events = review_history.at_head(self._history(pull), head)
        newest = review_history.newest_verdict(events)
        times = [event.at for event in events if event.kind == review_history.ASKED]
        return at < max(times + ([newest.at] if newest else []), default=at)

    def review_decision(self, work_id, pull):
        pool = self.review_pool or self.final_pool
        if pool and getattr(pool, "work_pulls", None):
            with pool.write() as c:
                grouped = work_review.state(c, work_id) or work_review.legacy_hold(c, work_id)
                if grouped:
                    return work_review.decision(grouped)
        history = (self.ports.strict_reviews or self.ports.reviews)(pull)
        return review_limit.decision(
            history,
            work_rounds.started_epoch(self._work_round(work_id)) or 0,
        )

    def _history(self, pull: str) -> list[review_history.ReviewEvent]:
        """``pull``'s review history at every head; none when unreadable, which passes nothing."""
        try:
            return effective_history(self.ports.reviews(pull.lower()), bool(self.review_pool))
        except Exception:  # noqa: BLE001 - unread: no pass, so nothing merges on it
            log.warning("work-release: %s's review history unreadable", pull, exc_info=True)
            return []

    def _full_head(self, pull: str, head: str) -> str:
        """The full commit an abbreviated ``head`` names in ``pull``'s history, else ``head``:
        findings about a head the pull request could not be read at still replace a pass
        recorded there (#3956)."""
        found = review_history.at_head(self._history(pull), head)
        return found[-1].head if found else head

    def _same_change(self, pull: str, head: str, older: str) -> bool:
        """Whether the router proved ``head`` only base merges away from ``older`` and reviewed
        nothing new for it (#3314): ``older``'s verdict stands for it, findings and pass alike."""
        return review_history.same_change(self._history(pull), head, older)

    def _verdict_at(self, pull: str, head: str) -> review_history.ReviewEvent | None:
        """The newest verdict on ``pull`` at ``head`` (#3956): a pass there is its review pass.
        ``None`` once a review of that head was asked for again after it: its pass then waits
        for that review's own verdict (#3956 review). A review chat opened since is not an
        ask: one that lists an already passed pull request beside others posts no verdict on
        it (#3341). A Ship now pass counts only once its press finished (#4212 review)."""
        history = self._history(pull)
        verdict = review_history.standing_verdict(review_history.at_head(history, head))
        shipped = review_history.ship_pass_head(history, head)
        if shipped and self._ship_unfinished(pull, shipped):
            return None
        return verdict

    def _ship_running_head(self, pull: str) -> str:
        try:
            return str(self.ports.ship_running_head(pull) or "")
        except Exception:  # noqa: BLE001 - unread: the line says press again, which joins it
            log.warning("work-release: running Ship now of %s unreadable", pull, exc_info=True)
            return ""

    def _ship_under_way(self, refs: Iterable[str]) -> str:
        """The hold line of the first of ``refs`` a Ship now press runs for now, or ""."""
        for ref in refs:
            running_at = self._ship_running_head(ref)
            if running_at:
                return f"{ref}'s Ship now at {running_at[:12]} {SHIP_UNDER_WAY}"
        return ""

    def _ship_unfinished(self, pull: str, head: str) -> bool:
        try:
            return bool(self.ports.ship_unfinished(pull, head))
        except Exception:  # noqa: BLE001 - unread is not finished: the merge holds
            log.warning("work-release: Ship now of %s unreadable", pull, exc_info=True)
            return True

    def review_chat(self, pull: str, head: str) -> str | None:
        """The newest review chat (``owner/repo#n``) opened about ``pull`` at ``head``, or
        ``None``: named in a verdict's message and on the Ready for merge (#2992)."""
        events = self._history(pull)
        chats = [e for e in review_history.at_head(events, head) if e.kind == "chat"]
        if not chats and (waited := review_history.waiting_on(events, head)):
            # A head waiting on an older head's running review has that review's chat (#5190).
            chats = [e for e in review_history.at_head(events, waited) if e.kind == "chat"]
        newest = max(chats, key=lambda event: (event.at, event.seq), default=None)
        return str(newest.data.get("chat") or "") or None if newest is not None else None

    def _has_pass(self, work_id: str, pulls: Callable[[str], Iterable[str]] | None = None) -> bool:
        """Whether the newest verdict on any pull request of the Work, at any head, is a pass.

        ``pulls`` is a lookup a caller asking about many Works took once (``pulls_lookup``)."""
        return any(
            review_history.passed(review_history.newest_verdict(self._history(ref)))
            for ref in set((pulls or self.ports.pulls)(work_id))
        )

    def passed_since(self, work_id: str, pull: str, head: str, since: float) -> bool:
        """Whether ``pull``'s verdict at ``head`` is a pass dated ``since`` or later (#3324)."""
        del work_id  # a pull request's history is its own, whichever Work holds it
        verdict = self._verdict_at(pull, head)
        return review_history.passed(verdict) and verdict.at >= since

    def _doc_fix_verdict(self, pull: str) -> review_history.ReviewEvent | None:
        """The verdict a push of doc files alone keeps for ``pull``: its newest verdict at any
        head, when that is a ``no-code`` one (#3322) or a pass still standing at its head
        (#4257). A pass a review was asked for again after keeps nothing: that review decides."""
        history = self._history(pull)
        held = review_history.newest_verdict(history)
        if held is None or held.kind == review_history.NO_CODE:
            return held
        if not review_history.passed(held):
            return None
        standing = review_history.standing_verdict(review_history.at_head(history, held.head))
        return held if standing is not None and standing.key == held.key else None

    def no_code_head(
        self, work_id: str, pull: str
    ) -> tuple[str, frozenset[str] | None] | tuple[str, frozenset[str] | None, bool] | None:
        """The head whose verdict a doc-only push keeps (``_doc_fix_verdict``), and its diff's
        files then (``None`` when unread, and always for a pass: then only doc files count), or
        ``None`` when ``pull``'s newest verdict is neither a ``no-code`` one nor a standing pass.
        A ``minor`` verdict (#4474) adds a third item, ``True``: its fix may change a little
        code in the files of that diff."""
        del work_id
        held = self._doc_fix_verdict(pull)
        if held is None:
            return None
        files = held.data.get("files") if held.kind == review_history.NO_CODE else None
        found = frozenset(files) if isinstance(files, list) else None
        if held.kind == review_history.NO_CODE and held.data.get("minor"):
            return held.head, found, True
        return held.head, found

    async def no_code_fixed(self, work_id: str, pull: str, head: str, source: str = "") -> str:
        """The agent fixed a ``no-code`` review's findings at ``head`` (#3322): the router saw
        it marked ready at that verdict's head, or proved the push to ``head`` touched only
        doc files. That review counts as a pass at ``head``, with no new review. A push of doc
        files alone after a standing pass keeps that pass the same way (#4257): the reviewer
        reads those files again at the pull request's next code round. ``source`` is the key of
        the verdict the router's proof was made for (#5509 review): a different one held now
        is not answered."""
        if not self.handles(work_id):
            return "not released by the deck"
        pull = pull.lower()
        async with self._lock(work_id):
            held = self._doc_fix_verdict(pull)
            if held is None:
                return f"no {NO_CODE} verdict or standing pass holds {pull}"
            if source and held.key != source:
                return f"{pull}'s verdict changed while its push was compared"
            kept = held.kind != review_history.NO_CODE
            if kept and same_commit(held.head, head):
                return f"{pull} already passed at {head[:12]}"
            facts = await self.ports.read_pull(pull)
            if facts is None or facts.state != "OPEN" or not same_commit(facts.head, head):
                return f"{pull} is not open at {head[:12]}"
            current = await self.ports.digest(pull, facts.head)
            if not current:
                return f"{pull}'s diff at {facts.head[:12]} {DIGEST_UNREADABLE}"
            passed = {
                "head": facts.head,
                "digest": current,
                "at": self.ports.clock(),
                (DOC_ONLY if kept else NO_CODE): held.head,
            }
            minor = not kept and bool(held.data.get("minor"))
            if minor:
                passed["minor"] = True
            for name in ("chat", "by", "note"):
                if held.data.get(name):
                    passed[name] = held.data[name]
            # Keyed by the verdict it answers, so a second one at the same head is a row of its
            # own rather than the first one's, read as already stored.
            word = "doc-only" if kept else "minor-fixed" if minor else "no-code-fixed"
            key = f"{word}:{held.key}@{facts.head}"
            # Carried from the no-code head, so a later base merge keeps it too (#3314).
            if not self._note(
                pull, facts.head, review_history.PASS, key, passed, held.head, expected=held
            ):
                return f"{pull}'s pass at {facts.head[:12]} {UNRECORDED}"
        old = held.head
        if kept:
            lead = (
                f"AgentDeck: {pull} at {facts.head[:12]} changed only doc or test files since"
                f" {old[:12]}, which passed review, so no new review was started and that pass"
                " carries over. The reviewer reads those files at this pull request's next"
                " code round; a push that changes any other file is reviewed as usual."
            )
            return await self._announce_pass(work_id, pull, facts.head, lead)
        if minor:
            lead = (
                f"AgentDeck: {pull} at {facts.head[:12]} fixes a review that asked only for minor"
                f" fixes at {old[:12]}, and any push since stayed small, so no new review was"
                " started and that review counts as a pass here."
            )
            return await self._announce_pass(work_id, pull, facts.head, lead)
        since = ""
        if not same_commit(facts.head, old):
            since = f" changed only doc files since {old[:12]} and"
        lead = (
            f"AgentDeck: {pull} at {facts.head[:12]}{since} answers a review that asked only for"
            " fixes needing no code, so no new review was started and that review counts as a"
            " pass here."
        )
        return await self._announce_pass(work_id, pull, facts.head, lead)

    def older_stop(self, work_id: str, pull: str, head: str = "") -> bool:
        """``final_review.older_stop``; unreadable is not one."""
        try:
            return final_review.older_stop(self.final_pool, work_id, pull, head)
        except Exception:  # noqa: BLE001 - never accepted on a guess
            log.warning("work-release: %s's stop unreadable", pull, exc_info=True)
            return False

    def _final_decides(self, work_id: str, pull: str, head: str) -> bool:
        """Whether only the final review's decision may settle ``pull``'s stop (#5670)."""
        if not self.final_pool:
            return False
        with self.final_pool.write() as c:
            return final_review.decides(c, work_id, pull, head)

    async def owner_accepted(self, work_id: str, pull: str, head: str, note: str) -> str:
        """The owner settled the review's findings on ``pull`` at ``head`` with no code change
        (#3828): that review counts as a pass there, with no new review. The router checks
        the reviewer read this head; ``note`` is the owner's decision, kept with the pass."""
        if not self.handles(work_id):
            return "not released by the deck"
        pull = pull.lower()
        async with self._lock(work_id):
            if self._final_decides(work_id, pull, head):
                return FINAL_DECIDES
            facts = await self.ports.read_pull(pull)
            if facts is None or facts.state != "OPEN" or not same_commit(facts.head, head):
                return f"{pull} is not open at {head[:12]}"
            current = await self.ports.digest(pull, facts.head)
            if not current:
                return f"{pull}'s diff at {facts.head[:12]} {DIGEST_UNREADABLE}"
            at = self.ports.clock()
            chat = self.review_chat(pull, facts.head)
            key = f"accepted:{pull}@{facts.head}@{at}"
            data = {"note": note.strip(), "chat": chat or "", "digest": current}
            if self.final_pool:  # Asked again after the reads, in the write itself.
                if not final_review.accept(
                    self.final_pool, work_id, pull, facts.head, key, data, at
                ):
                    return FINAL_DECIDES
            elif not self._note(pull, facts.head, review_history.ACCEPTED, key, data, at=at):
                return f"{pull}'s pass at {facts.head[:12]} {UNRECORDED}"
        lead = (
            f"AgentDeck: the owner accepted the review's findings on {pull} at"
            f" {facts.head[:12]} with no code change, so no new review was started and that"
            " review counts as a pass here."
        )
        return await self._announce_pass(work_id, pull, facts.head, lead)

    def _tell_late_pass(
        self,
        work_id: str,
        entry: dict,
        pull: str,
        merged_head: str,
        head: str,
        by: str | None,
        *,
        chat: str | None = None,
    ) -> str:
        """Tell the Work's chat a pass came after ``pull`` merged; the message key, or "".

        ``chat`` is a kept pass's own chat (#4665); else the chat reviewing ``head`` now.

        The owner may merge by hand while a review still runs (#4189): its pass then counts for
        nothing, but the agent waiting on it must still hear that the review found nothing to
        follow up. Only for the head that merged, and only when the newest verdict told there is
        not a pass already: a second copy of the pass the deck merged on says nothing new.
        """
        if not same_commit(merged_head, head):
            return ""
        # The told keys, not the history: a merge forgets the pull request's history
        # (``forget_reviews``), so a replay of the pass the deck merged on would read as new.
        # The newest verdict told at this head decides, so a pass after findings is told.
        mark = f":{pull}@{head[:12]}"
        told = [k for k in entry.get("told") or [] if k.startswith("verdict:") and mark in k]
        if told and told[-1].startswith(("verdict:pass:", "verdict:late-pass:")):
            return ""
        chat = chat or self.review_chat(pull, head)
        key = _round_key(entry, f"verdict:late-pass:{pull}@{head[:12]}", chat)
        text = (
            f"AgentDeck: the review of {pull} at {head[:12]}"
            f" ({self._reviewer(pull, head, by, chat=chat)})"
            f" passed after {pull} had already merged, so nothing needs a follow-up."
        )
        return key if self._tell(work_id, entry, key, text) else ""

    async def _merged(self, pull: str) -> bool:
        """Whether ``pull`` reads as merged; unreadable is not merged."""
        facts = await self.ports.read_pull(pull)
        return facts is not None and facts.state == "MERGED"

    async def _standing_head(self, pull: str, head: str) -> str | None:
        """The full head that findings about ``pull`` at ``head`` stand at ("" when unread), or
        ``None`` when its branch has left ``head``, on a positive read only (#3192).

        A reviewer still running on a review chat that a newer head replaced can only report
        on the old commit. A short or missing head, or an unreadable pull request, is not
        called moved: those findings are kept, as before. Nor is a branch that only merged its
        base since (#3314): the router proved it and reviews no new head, so these findings are
        the ones that stand, at the current head.
        """
        if len(head or "") < 7:
            return ""
        facts = await self.ports.read_pull(pull)
        if facts is None or not facts.head:
            return ""
        if same_commit(facts.head, head) or self._same_change(pull, facts.head, head):
            return facts.head
        return None

    def _note(
        self,
        pull: str,
        head: str,
        kind: str,
        key: str,
        data: dict,
        about: str = "",
        *,
        at: float | None = None,
        hold: dict | None = None,
        expected=None,
    ) -> bool:
        """Append ``kind`` to ``pull``'s history at ``head`` (#3957), dated ``at`` (the event's
        own time; the clock when ``None``); ``about`` is the head the reviewer read, kept when a
        base merge carried it to ``head``. Whether it is stored, now or under its key before:
        the history is the only record of a verdict (#3956), so a caller fails closed on
        ``False``. Findings pass the Work's entry as ``hold``: one not stored holds the pull
        request there, dated as its row would have been, so only a verdict made after it lifts
        the hold, however late either arrives (#3956 review)."""
        data = {
            name: value
            for name, value in data.items()
            if value not in ("", None) and name not in ("head", "at")
        }
        if about and not same_commit(head, about):
            data["carried_from"] = about
        when = self.ports.clock() if at is None else at
        try:
            if self.review_pool and (expected or data.get("carried_from")):
                stored = review_authority.link(
                    self.review_pool, pull, head, kind, key, data, when, expected
                )
            else:
                stored = (
                    self.ports.review_event(pull, head, kind, key, at=when, data=data) is not False
                )
        except Exception:  # noqa: BLE001 - not stored: the caller fails closed
            log.warning("work-release: writing %s's %s failed", pull, kind, exc_info=True)
            stored = False
        if not stored:
            log.warning("work-release: %s's %s at %s not written", pull, kind, head[:12])
            if hold is not None:
                _hold_unrecorded(hold, pull, head, when)
        return stored

    async def stale_findings(
        self, work_id: str, text: str, repository: str, source: str = ""
    ) -> str:
        """Why findings ``text`` posted in ``repository`` are about a commit its branch left,
        or ``""`` to hand them on (#3192). Only a pull request of this Work is read: a bare
        ``#12`` may name another repository's pull request than the one it was posted in.
        Findings handed on are a ``findings`` event in their head's history once ``on_findings``
        with the same ``source`` (the reviewer's request id) knows whether its agent heard them
        (#3957), which a base merge after them may keep (#3314 review).

        Findings or an escalation stamped by a review chat a newer review replaced, on any pull
        request of this Work its heading names, are an old round's too (#4386): dropped whole,
        before anything else reads them."""
        pulls = {pull.lower() for pull in self.ports.pulls(work_id)}
        stamp = review_history.round_stamp(text)
        for named in heading_targets(text, repository) if stamp else ():
            replaced = named in pulls and review_history.replaced_round(self._history(named), stamp)
            if replaced:
                return f"{named}: from review chat {replaced}, which a newer review replaced"
        target = findings_target(text, repository)
        if target is None or target[0] not in pulls:
            return ""
        if self._answer_request(*target, stamp, source) is None:
            return (
                f"{target[0]} cannot match these findings to the current review; {FINDINGS_DROPPED}"
            )
        limit = self.review_decision(work_id, target[0])
        if (
            self.final_pool
            and limit.stopped
            and same_commit(limit.head, target[1])
            and not limit.pending
            and self._answer_request(*target, stamp, source) == limit.request
        ):
            standing = limit.head
        else:
            standing = await self._standing_head(*target)
        if standing is not None:
            if source:
                while len(self._findings_heads) >= 100:
                    del self._findings_heads[next(iter(self._findings_heads))]
                at_head = standing or self._full_head(*target)
                self._findings_heads[source] = (target[0], at_head, target[1])
            return ""
        pull, head = target
        return f"{pull} moved past {head[:12]}; {FINDINGS_DROPPED}"

    async def on_findings(
        self,
        work_id: str,
        key: str,
        text: str,
        url: str,
        *,
        at: float | None = None,
        handoff=None,
        request="",
    ) -> bool:
        """Hand the deck's reviewer's findings to the Work's chat once; ``False`` with no chat,
        or when the store would not keep the message (then nothing records them as told, and
        the same ``key`` sent again tries again, #3183 review).

        ``key`` is the reviewer's request id, so a resent request is the same message. ``url``
        is where the findings are on GitHub, sent in place of a text the chat's provider would
        drop (#3004).
        """
        found = self._findings_heads.get(key)
        if found and self.final_pool:
            pull, _, about = found
            request = self._answer_request(pull, about, review_history.round_stamp(text), key)
            captured = self.capture_final(work_id, pull, about, request, text, at=at)
            if captured is not None:
                if captured:
                    self._review_answered(
                        work_id, {}, key, [pull], recorded=True, answer_at=at if handoff else None
                    )
                return captured
        chat = self.ports.chat(work_id)
        if not chat:
            # Kept, so the Work's line says they never reached its agent (#3097).
            async with self._lock(work_id):
                if handoff:
                    await handoff()
                entry = self._round_entry(work_id)
                self._note_findings(entry, key, False, text, at=at, request=request)
                self.store.put(work_id, entry)
            return False
        body = text.strip()
        if len(body) > MAX_FINDINGS:
            body = body[:MAX_FINDINGS].rstrip() + " …"
        # Findings on a pull request merged by hand while its review ran can only be fixed
        # after it, in a follow-up pull request (#4189).
        merged = found is not None and await self._merged(found[0])
        if found and not merged:
            async with self._lock(work_id):
                if handoff:
                    await handoff()
                pull, head, about = found
                limit = self.review_decision(work_id, pull)
                if limit.defer:
                    request = self._answer_request(
                        pull, about, review_history.round_stamp(text), key
                    )
                    if request is None:
                        return False
                    # A separate receipt allows recovery to process the verdict next.
                    stored = self._note(
                        pull,
                        head,
                        review_history.FINDINGS,
                        f"findings:{key}:deferred",
                        {
                            "request": request,
                            "told": False,
                            "text": review_history.clip_findings(text),
                            **({"full_text": text} if self.final_pool else {}),
                            "url": url,
                        },
                        about,
                        at=at,
                    )
                    if stored:
                        if self.final_pool:
                            self._look_soon(work_id, 1)
                        self._review_answered(
                            work_id,
                            {},
                            key,
                            [pull],
                            recorded=True,
                            answer_at=at if handoff else None,
                        )
                    return stored
        ask = (
            f"Fix the findings. {SIBLING_SWEEP_ASK} Then push and mark the pull request ready"
            " again."
        )
        if found and merged:
            ask = (
                f"{found[0]} had already merged before the review finished: fix the findings"
                f" in a follow-up pull request. {SIBLING_SWEEP_ASK}"
            )
        async with self._lock(work_id):
            if handoff:
                await handoff()
            # Nothing below drops the message: a refused store sends it again under this key.
            # Findings never carry the mechanism check: their verdict's message does (#4596).
            message = (
                f"AgentDeck: the deck's reviewer asks for changes on {_ref_of(work_id)}:"
                f"\n\n{body}\n\n{url}\n\n{ask} {OWNER_CALL_ASK}"
            )
            if self.ports.refusal(chat, message) is not None:
                message = (
                    f"AgentDeck: the deck's reviewer asks for changes on {_ref_of(work_id)}. Its"
                    " text cannot be passed on here, because this chat's CLI would drop it before"
                    f" the model saw it; read it on GitHub: {url}"
                    f"\n\n{ask} {OWNER_CALL_ASK}"
                )
            entry = self._round_entry(work_id)
            message_key = f"review-answer:{key}" if handoff else f"findings:{key}"
            self._tell(work_id, entry, message_key, message)
            told = message_key in (entry.get("told") or [])
            self._note_findings(entry, key, told, text, at=at, request=request)
            self.store.put(work_id, entry)
            # The deck's reviewer reviews the Work's one chat, which covers all its pull
            # requests; told first, so a refused message keeps the wait (#3183 review).
            self._review_answered(
                work_id,
                entry,
                message_key,
                [found[0]] if handoff and found else None,
                answer_at=at if handoff else None,
            )
        return told

    def _design_round(self, pull: str, head: str) -> bool:
        """Whether the newest findings the reviewer sent about ``pull`` at ``head`` hold a
        design finding (#4858). Unread history reads as none: the verdict then stands."""
        try:
            history = self._history(pull)
        except Exception:  # noqa: BLE001 - unread: the reviewer's own word stands
            log.warning("work-release: %s's findings unread", pull, exc_info=True)
            return False
        # A base merge carries the findings to the standing head, naming the head read.
        found = [
            event
            for event in history
            if event.kind == review_history.FINDINGS
            and event.data.get("text")
            and any(
                _one_commit(name, head)
                for name in (event.head, str(event.data.get("carried_from") or ""))
            )
        ]
        if not found:
            return False
        newest = max(found, key=lambda event: (event.at, event.seq))
        return has_design_finding(str(newest.data["text"]))

    def _verdict_mechanism(self, pull: str, head: str, reviewed: str, key: str) -> str:
        """The mechanism check's ask for the message of a ``changes-needed`` verdict about
        ``pull`` at ``head`` (#4596), or ``""``: the findings the reviewer sent before it, read
        back from their ``findings`` row there, or at ``reviewed``, the head it read, where the
        router keeps them when a base merge moved the branch since, checked under the verdict
        message's ``key``."""
        if len(head or "") != 40:
            return ""
        try:
            history = self._history(pull)
            text = mechanism_check.findings_at(history, head) or (
                mechanism_check.findings_at(history, reviewed) if reviewed else ""
            )
        except Exception:  # noqa: BLE001 - the verdict goes on without the ask
            log.warning("work-release: %s's findings unread", pull, exc_info=True)
            return ""
        if not text:
            return ""
        target = mechanism_check.Target(
            pull,
            head,
            lambda: self._history(pull),
            lambda data: self._note(
                pull, head, review_history.MECHANISM, f"mechanism:{pull}", data
            ),
        )
        return mechanism_check.asks([target], text, key)

    async def on_design_review(
        self,
        work_id: str,
        key: str,
        text: str,
        url: str,
        *,
        gap: bool,
        notes: bool = False,
        closed: bool = False,
    ) -> bool:
        """Hand a design review's verdict to the Work's chat once (#4332); ``False`` with no
        chat, or when the store would not keep the message, so the same ``key`` sent again
        tries again. ``key`` is the reviewer's request id; ``url`` where it is on GitHub;
        ``gap`` whether the verdict found one (the route has read it, ``design_review``);
        ``notes`` whether the deck recorded it as passed with notes after the last round
        (#4463); ``closed`` whether the issue is closed, so nothing follows here (#4675)."""
        chat = self.ports.chat(work_id)
        if not chat:
            return False
        body = text.strip()
        if len(body) > MAX_FINDINGS:
            body = body[:MAX_FINDINGS].rstrip() + " …"
        ref = _ref_of(work_id)
        if gap or notes:
            head = f"AgentDeck: the design review of {ref} found a gap."
            ask = CORRECTION + " " + EXISTING_GUARD_ASK + " " + DROPPED_ASK
        else:
            head = f"AgentDeck: the design review of {ref} passed."
            ask = (
                f"{OWNER_WAIT} Do not resubmit. Record later amendments. For any other design,"
                " build to it; the code review checks the"
                " code against it."
            )
        ask = (
            "This verdict covers only the original version. Check `GET …/design-review` "
            "for amendments and ignore withdrawn material. " + ask
        )
        if closed:
            ask = (
                "The issue is closed, so this asks nothing more of you here: post no new design"
                " and write no code for it. If another Work took the design over, make sure that"
                " Work has this verdict. If the work goes on here, reopen the issue, then read"
                " `GET …/design-review` for the next step."
            )
        message = f"{head}\n\n{body}\n\n{url}\n\n{ask}"
        if self.ports.refusal(chat, message) is not None:
            message = f"{head} Read it on GitHub: {url}\n\n{ask}"
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            self._tell(work_id, entry, f"design:{key}", message)
            told = f"design:{key}" in (entry.get("told") or [])
            self.store.put(work_id, entry)
        return told

    async def on_design_dropped(
        self, work_id: str, comment: str, token: str, *, unconfirmed=False
    ) -> bool:
        """Tell the Work's chat its design reviewer on ``comment`` stopped with no verdict
        (#4458): once per reviewer start ``token``, so asking again and that one stopping too
        is told again, and a sweep after a crash tells nothing twice. Whether it was told now."""
        ref = _ref_of(work_id)
        message = (
            f"AgentDeck: the design reviewer of {ref} (design comment {comment}) stopped"
            " without a verdict. Call `POST $AGENTDECK_URL/api/sessions/<session-key>"
            "/design-review` again to resume this request. Wait for the verdict"
            " and any owner decisions before coding."
        )
        event = "design-dropped"
        if unconfirmed:
            event = "design-unconfirmed"
            message = (
                f"AgentDeck cannot confirm Astra start {token[:8]} for {ref}, design {comment}."
                " The reviewer place and checkout remain reserved. Ask the operator to check"
                " the start record and session before releasing them. Do not retry."
            )
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            told = self._tell(work_id, entry, f"{event}:{comment}:{token}", message)
            if told:
                self.store.put(work_id, entry)
        return told

    def _note_findings(
        self,
        entry: dict,
        key: str,
        told: bool,
        text: str = "",
        *,
        at: float | None = None,
        request="",
    ) -> None:
        """The ``findings`` event of request ``key`` at the head ``stale_findings`` found
        (#3957): keyed by whether they were told, so a resend that reaches the agent is newer.
        Findings whose text names no head have none, and write nothing; ones not written hold
        that head in ``entry`` (#3956 review)."""
        found = self._findings_heads.get(key)
        if found is not None:
            pull, head, about = found
            told_key = f"findings:{key}:{'told' if told else 'untold'}"
            data = {"told": told, "text": review_history.clip_findings(text)}
            if request:
                data["request"] = request
            self._note(
                pull, head, review_history.FINDINGS, told_key, data, about, at=at, hold=entry
            )
            if told:
                del self._findings_heads[key]

    def _reviewer(self, pull: str, head: str, by: str | None, *, chat: str | None = None) -> str:
        """Who reviewed, for a message: the review chat (``chat`` when the verdict came from
        one the head's newest replaced, #4665), else the login, else the deck's own."""
        chat = chat or self.review_chat(pull, head)
        if chat:
            return f"review chat {chat}"
        return f"by {by}" if by else "by the deck's reviewer"

    async def request_merge(
        self, work_id: str, *, fresh: bool = False, only: list[str] | None = None
    ) -> str:
        """A person pressed Merge, or Merge when ready (#3320), on the Work page.

        The press is for each open pull request's diff as it is now, draft or ready: it stands
        through any number of updates to base that leave those diffs the same (#3175), and a
        changed diff needs a new press. On a Work not yet ready the deck merges once the review
        passes the same diffs and the tests are green. ``PressRefused`` when nothing was
        recorded: no pull request is open, or a diff could not be read. ``fresh`` (Merge when
        ready) is refused too while a press already stands, checked under the Work's lock so two
        presses at once record one (#3320 review); a second Merge on a ready Work may retry.
        ``only`` (an epic's Release, #5261): the press is for exactly those pull requests, and
        is refused when the Work's open ones are any other set.
        """
        if not self.handles(work_id):
            return "not released by the deck"
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            if fresh and entry.get("asked"):
                raise PressRefused("Merge is already approved, so nothing new was recorded")
            refs = sorted(set(self.ports.pulls(work_id)))
            pulls: dict[str, dict] = {}
            for ref in refs:
                pull = await self.ports.read_pull(ref)
                if pull is None:
                    raise PressRefused(f"{ref} could not be read, so no Merge was recorded")
                if pull.state != "OPEN":
                    continue
                if only is not None and ref.lower() not in {str(o).lower() for o in only}:
                    raise PressRefused(
                        f"{ref} is open on the Work but is not one of the release's"
                        f" {', '.join(sorted(only))}, so no Merge was recorded"
                    )
                verdict = self._verdict_at(ref, pull.head)
                digest = str(verdict.data.get("digest") or "") if verdict is not None else ""
                if not review_history.passed(verdict) or not digest:
                    digest = await self.ports.digest(ref, pull.head)
                if not digest:
                    raise PressRefused(f"{ref}'s diff could not be read, so no Merge was recorded")
                pulls[ref] = {"digest": digest, "head": pull.head}
            if not pulls:
                raise PressRefused("no pull request is open, so no Merge was recorded")
            missing = sorted({str(o).lower() for o in only or ()} - set(pulls))
            if missing:
                raise PressRefused(
                    f"{', '.join(missing)} is not open and registered on the Work yet, so no"
                    " Merge was recorded"
                )
            pressed_at = self.ports.clock()
            if self.ports.press_is_review:
                # Nothing else here can review: the person pressing Merge has looked at these
                # diffs, so the press passes them at the heads it was for (#3623). Tests must
                # still be green there before anything merges. A pass not stored records no
                # press either, so the person can press again (#3956 review).
                for ref, pressed in pulls.items():
                    key = f"press:{ref}@{pressed['head']}@{pressed_at}"
                    data = {"digest": pressed["digest"], "by": PRESS_BY}
                    if not self._note(ref, pressed["head"], review_history.PASS, key, data):
                        raise PressRefused(
                            f"{ref}'s review pass could not be recorded, so no Merge was"
                            " recorded; press Merge again"
                        )
            entry["asked"] = {"at": pressed_at, "pulls": pulls}
            entry.pop("asked_cleared", None)
            self.store.put(work_id, entry)
        return await self.evaluate(work_id)

    async def release_press(
        self, work_id: str, repositories: list[str], trackers: dict | None = None
    ) -> dict:
        """A person's Release press on an epic (#5261): open or find the release pull request
        in every code repository where ``epic/<n>`` is ahead, for the web to register to the
        epic's chat. ``{"refs": [...], "text": what to say, "approve": bool}``; refused with
        ``PressRefused`` and the reason. ``trackers`` maps each lowercased code repository
        to its project's trackers, for the check that this epic alone owns ``epic/<n>`` there.

        The deck normally opened them before (``prepare_release``), so the press approves what
        is already reviewed. Only the release set is recorded here: they merge as any Work's pull
        requests do, all once every one is ready. ``approve`` says the web records the press
        as their Merge, which every release waits for (``_epic_rule``). A press cut off partway
        is pressed again: a released repository reads as released, and an open release pull
        request is found."""
        answer = await self._open_release(work_id, repositories, trackers)
        if answer["approve"]:
            for ref in answer["refs"]:
                read = await self.ports.read_pull(ref)
                if read is not None and read.draft:
                    # A draft is neither reviewed nor merged, so the press would never go on.
                    raise PressRefused(
                        f"{ref} is a draft; mark it ready for review, then press Release again"
                    )
            log.info("work-release: %s: Release pressed for %s", work_id, answer["refs"])
        return answer

    async def prepare_release(
        self, work_id: str, repositories: list[str], trackers: dict | None = None
    ) -> dict:
        """Open the epic's release pull requests with no press once its parts are all in
        (#5269), so they are reviewed before the owner presses Release. ``release_press``'s
        answer, with ``approve`` False always; a refusal is ``unfinished``, and kept for the
        Work page. One that only says the epic is closed or unlabelled is not kept: a kept
        reason holds the Merge too, and a press already made still stands."""
        idle: list[str] = []
        over = False
        try:
            answer = await self._open_release(work_id, repositories, trackers, pressed=False)
        except NotOpenEpic as exc:
            return {"refs": [], "unfinished": str(exc), "approve": False}
        except PressRefused as exc:
            answer = {"refs": [], "unfinished": str(exc)}
            idle = exc.parts if isinstance(exc, PartsIdle) else []
            over = isinstance(exc, ReleaseOver)
        text = str(answer.get("unfinished") or "")
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            kept = entry.get(RELEASE_PREPARE)
            kept = kept if isinstance(kept, dict) else {}
            now = self.ports.clock()
            row = {"at": now, "text": text} if kept.get("text") != text else {**kept}
            # The idle set has a time of its own: the text names five parts at most, and stays
            # the same when a part's chat goes.
            names = ", ".join(sorted(idle))
            held = kept.get("idle") or {}
            row.pop("idle", None)
            row.pop("over", None)
            if over:
                row["over"] = True
            if names:
                row["idle"] = held if held.get("parts") == names else {"at": now, "parts": names}
            if row != kept:
                entry[RELEASE_PREPARE] = row
                self.store.put(work_id, entry)
            if names and now - float(row["idle"]["at"]) >= PARTS_IDLE_S:
                key = f"parts-idle:{hashlib.sha256(names.lower().encode()).hexdigest()[:12]}"
                number = work_id.rpartition("#")[2]
                said = PARTS_IDLE_TEXT.format(
                    number=number, parts=names, label=AFTER_LABEL
                )
                if self._tell(work_id, entry, key, said):
                    self.store.put(work_id, entry)
        return {**answer, "approve": False}

    async def _open_release(
        self, work_id: str, repositories: list[str], trackers: dict | None, *, pressed: bool = True
    ) -> dict:
        """Both: check the epic may be released, open what is missing and keep the whole set."""
        github = self.ports.release_github
        if github is None or not self.handles(work_id):
            raise PressRefused("the deck does not release this Work")
        from . import epic_release_press as press

        epic = work_id.partition(":")[2] or work_id  # owner/repo#n, as GitHub names it
        number = int(epic.rpartition("#")[2])
        async with self._lock(work_id):
            plan = await press.plan(github, number, repositories)
            if plan.problem:
                raise PressRefused(plan.problem)
            landed: dict[str, dict] = {}
            after = (self._round_entry(work_id).get(RELEASE_SET) or {}).get("after") or []
            if not plan.under_way:
                # Once one repository's release merged the others must follow at what was
                # approved, so a part that comes now holds nothing (#5269).
                problem, landed, idle, after = await self._epic_unfinished(
                    epic, number, repositories
                )
                if idle and plan.ahead:
                    raise PartsIdle(problem, idle)
                if problem:
                    raise PressRefused(problem)
            new = f"epic/{number} has commits after its release merged in {', '.join(plan.new)}"
            if not plan.ahead:
                if plan.new or plan.released:
                    over = (
                        f"{new}; they need a pull request into the default branch"
                        if plan.new
                        else ALREADY_RELEASED
                    )
                    if not pressed:
                        raise ReleaseOver(over)  # the sweep keeps it for the page
                    # Kept here too, so the page offers Merge now, not at the next sweep (#5317).
                    entry = self._round_entry(work_id)
                    now = self.ports.clock()
                    entry[RELEASE_PREPARE] = {"at": now, "text": over, "over": True}
                    self.store.put(work_id, entry)
                    raise ReleaseOver(f"{over}. A later pull request of the epic merges by Merge")
                raise PressRefused(f"epic/{number} holds nothing to release yet")
            why = await press.owner_problem(
                github, epic, number, [repo.repository for repo in plan.ahead], trackers
            )
            if why:
                raise PressRefused(why)
            # The press is the owner's word for the release pull requests only: a Work with
            # another open pull request is refused rather than have that one approved too.
            # Only this epic's branch in a repository it releases may be open here; the Merge
            # recorded after registering checks the exact set again.
            ahead = {repo.repository.lower() for repo in plan.ahead}
            others = []
            for ref in sorted(set(self.ports.pulls(work_id))):
                read = await self.ports.read_pull(ref)
                if read is None:
                    raise PressRefused(f"{ref} could not be read")
                ours = (
                    read.head_branch == f"epic/{number}" and ref.partition("#")[0].lower() in ahead
                )
                if read.state == "OPEN" and not ours:
                    others.append(ref)
            if others:
                raise PressRefused(
                    f"the epic's Work has other open pull requests: {', '.join(others)}"
                )
            if not pressed:  # the last read before the first write
                why = await github.not_open_epic(epic.partition("#")[0], number)
                if why:
                    raise NotOpenEpic(why)
            refs: list[str] = []
            for repo in plan.ahead:
                ref, why = await github.open_release(repo.repository, number, repo.default, epic)
                if why:
                    stopped = (
                        f"the release pull request in {repo.repository} could not be opened ({why})"
                    )
                    if not refs:
                        raise PressRefused(stopped)
                    # GitHub was written: those opened are named and the press is unfinished,
                    # not refused; none is registered, and pressing again finds them.
                    refs.sort()
                    return {
                        "refs": refs,
                        "unfinished": f"{stopped}; already open: {', '.join(refs)}",
                        "approve": False,
                    }
                refs.append(ref)
            refs.sort()
            # Kept before the web registers any of them: until it registered them all, and at
            # every later look, one missing member holds the rest (``_release_gap``, #5269).
            entry = self._round_entry(work_id)
            merged = {name.lower() for name in (*plan.new, *(r.repository for r in plan.released))}
            entry[RELEASE_SET] = {
                "pulls": sorted(
                    {
                        *refs,
                        *(
                            ref
                            for ref in (entry.get(RELEASE_SET) or {}).get("pulls", ())
                            if ref.partition("#")[0] in merged
                        ),
                    }
                ),
                "repositories": list(repositories),
                "trackers": {key: list(value) for key, value in (trackers or {}).items()},
                **({"after": after} if after else {}),
            }
            entry.pop(RELEASE_PREPARE, None)
            self.store.put(work_id, entry)
        await self.waits.backfill(landed)
        # Every release waits for a person's Merge, even where the project merges on its
        # own (#5260, the owner's word on #5236): a press is that Merge.
        done, then = (
            ("Release pressed", "They merge one after another once every one is reviewed and green")
            if pressed
            else (
                "Release opened",
                "They are reviewed now; nothing merges until Release is pressed",
            )
        )
        text = (
            f"AgentDeck: {done} for {epic}. Release pull requests: {', '.join(refs)}. {then}."
            + (f" Left out: {new}." if plan.new else "")
            + after_text(after)
        )
        return {"refs": refs, "text": text, "approve": True}

    async def _epic_unfinished(
        self, epic: str, number: int, repositories: Iterable[str]
    ) -> tuple[str, dict[str, dict], list[str], list[str]]:
        """Why the epic's parts are not all in ``epic/<n>`` (#5269), or "", the parts that are
        in with no wait for the release kept yet (``EpicWaits.parts``), the idle parts when
        only those hold it (``PartsIdle``), and those left for after the release."""
        from . import epic_release_press as press

        missing, why, landed, idle, after = await self.waits.parts(epic, number)
        if why:
            return why, {}, [], []
        found, why = await press.unfinished(self.ports.release_github, number, repositories)
        if why:
            return why, {}, [], []
        # A part's own line already names its open pull request.
        said = " ".join(missing).lower().split()
        found = missing + [line for line in found if line.split()[2].lower() not in said]
        if not found:
            return "", landed, [], after
        more = f" and {len(found) - 5} more" if len(found) > 5 else ""
        # ``found`` is the missing parts and every other open pull request into the branch.
        alone = idle if len(idle) == len(found) else []
        hint = (
            f" (a part that runs only after the release gets the label {AFTER_LABEL})"
            if any(line.endswith(NO_MERGE) for line in missing)
            else ""
        )
        return f"the epic is not finished: {', '.join(found[:5])}{more}{hint}", {}, alone, []

    def _release_gap(
        self, work_id: str, entry: dict, facts: dict[str, Pull], open_pulls: list[str]
    ) -> str:
        """Why nothing of an epic's release may merge or be offered for Release, or "" (#5269).

        Every pull request of the release set must be registered here and merged already, or
        open and out of draft, so a standing press never carries one repository alone."""
        number = _ref_of(work_id).rpartition("#")[2]
        ours = [ref for ref in open_pulls if facts[ref].head_branch == f"epic/{number}"]
        if self.ports.release_github is None or not ours:
            return ""
        members = (entry.get(RELEASE_SET) or {}).get("pulls") or []
        if any(ref not in members for ref in ours):
            return "the epic's release is being prepared"
        for ref in members:
            pull = facts.get(ref)
            if pull is None:
                return f"{ref}, part of the epic's release, is not registered yet"
            if pull.state == "CLOSED":
                return f"{ref}, part of the epic's release, was closed; the deck opens a new one"
            if pull.draft and pull.state == "OPEN":
                return f"{ref}, part of the epic's release, is a draft"
        problem = str((entry.get(RELEASE_PREPARE) or {}).get("text") or "")
        if any(facts[ref].state == "MERGED" for ref in members) or _failed_read(problem):
            return ""
        return problem

    async def _release_moved(self, work_id: str, entry: dict, facts: dict[str, Pull]) -> str:
        """Why the epic's release must not begin now, or "": read live right before its first
        repository merges (#5269 design review). A part that is not in, or a repository that
        is ahead since the set was made, holds every one, and the press stands. Once one has
        merged the release is under way and only ``_release_gap`` holds the others."""
        kept = entry.get(RELEASE_SET) or {}
        members = kept.get("pulls") or []
        if not any(facts[ref].state == "OPEN" for ref in members if ref in facts) or any(
            facts[ref].state == "MERGED" for ref in members if ref in facts
        ):
            return ""
        from . import epic_release_press as press

        epic = _ref_of(work_id)
        number = int(epic.rpartition("#")[2])
        plan = await press.plan(self.ports.release_github, number, kept["repositories"])
        if plan.problem:
            return f"what the epic's release holds could not be read ({plan.problem})"
        if not plan.under_way:
            problem, *_ = await self._epic_unfinished(epic, number, kept["repositories"])
            if problem:
                return problem
        covered = {ref.partition("#")[0] for ref in members}
        lacking = [repo.repository for repo in plan.ahead if repo.repository.lower() not in covered]
        if lacking:
            return (
                f"epic/{number} is now ahead in {', '.join(lacking)} too; the epic's release is"
                " being prepared"
            )
        return ""

    async def withdraw_merge(self, work_id: str) -> str:
        """A person took their Merge press back (#3320): the Work waits for a new one.

        Under the Work's lock, so a merge already under way finishes first and is answered.
        """
        if not self.handles(work_id):
            return "not released by the deck"
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            if not entry.get("asked"):
                refs = sorted(set(self.ports.pulls(work_id)))
                states = [getattr(await self.ports.read_pull(ref), "state", "") for ref in refs]
                if "MERGED" in states and "OPEN" not in states:
                    return "already merged; nothing changed"
                return "no Merge approval stands; nothing changed"
            for key in ("asked", "press_waits", "asked_cleared"):
                entry.pop(key, None)
            self.store.put(work_id, entry)
        log.info("work-release: %s: Merge approval withdrawn", work_id)
        answer = await self.evaluate(work_id)
        return f"Merge approval withdrawn; {answer}" if answer else "Merge approval withdrawn"

    def approval(self, work_id: str, pulls: Iterable[tuple[str, str, bool]] | None = None) -> str:
        """What the Work page offers for an early Merge (#3320): "" for nothing (not released
        here, or a Work that merges on its own), ``offered`` when no press stands, and
        ``approved`` while one does.

        ``pulls`` are the Work's pull requests as the page shows them, ``(ref, state,
        draft)``: the web cannot ask the services process for them (#4172 review), and the
        page and the release judge them by one rule (``offered_pulls``). Without them only a
        project that merges on its own offers nothing.
        """
        if not self.handles(work_id):
            return ""
        try:
            policy = self.ports.policy(_repository_of(work_id))
            entry = self.store.works.get(work_id) or {}
            if policy.auto_release and not entry.get(RELEASE_WAITS):
                return ""
            if pulls is not None and not entry.get(RELEASE_WAITS):
                offered = offered_pulls(policy, pulls)
                parts = set(entry.get(EPIC_PARTS) or ())
                # An epic part merges with no press (#5260), as the last look found it.
                rest = [ref for ref in offered if ref not in parts]
                if offered and (not rest or policy.merges_itself(rest)):
                    return ""
        except Exception:  # noqa: BLE001 -- unreadable: nothing offered
            return ""
        return MERGE_APPROVED if entry.get("asked") else MERGE_OFFERED

    def approval_reason(self, work_id: str, pulls: Iterable[tuple[str, str, bool]] = ()) -> str:
        """Why this Work waits for a person's Merge though one of its repositories merges on
        its own (#4172), else "": its pull requests elsewhere hold them all. ``pulls`` as for
        ``approval``."""
        if not self.handles(work_id):
            return ""
        try:
            policy = self.ports.policy(_repository_of(work_id))
            if policy.auto_release or not policy.auto_release_repos:
                return ""
            offered = offered_pulls(policy, pulls)
            repositories = sorted({pull.partition("#")[0] for pull in offered})
        except Exception:  # noqa: BLE001 -- unreadable: no line
            return ""
        owner = _repository_of(work_id).partition("/")[0].lower() + "/"

        def name(repo: str) -> str:  # the project's own repositories by their short name
            return repo.removeprefix(owner)

        own = [name(repo) for repo in repositories if repo in policy.auto_release_repos]
        held = [name(repo) for repo in repositories if repo not in policy.auto_release_repos]
        if not own or not held:
            return ""
        return (
            f"{', '.join(own)} merges on its own, but this Work also has a pull request in"
            f" {', '.join(held)}, so all of them wait for your Merge."
        )

    def approval_waits(self, work_id: str) -> str:
        """The Work page's line while a press stands and something still holds it (#3869).

        A press made early, or one a base update carried to a new head, looks ignored while a
        long CI run goes: this says it is armed and what it waits for now. "" with no press,
        or once nothing holds it.
        """
        try:
            entry = self.store.works.get(work_id) or {}
        except Exception:  # noqa: BLE001 -- unreadable: no line
            return ""
        hold = entry.get("hold")
        if not entry.get("asked"):
            return ""
        words = hold_line(hold) if isinstance(hold, dict) else ""
        if _held_for_fix(entry):
            # Held for the agent's CI fix (#4574): says so even before a hold is kept.
            fixed = ", ".join(_short(ref) for ref in _held_for_fix(entry))
            line = (
                f"Merge held: CI failed after your press and the agent fixed it ({fixed})."
                " It merges with no second press once the fix's review passes and its checks"
                " are green"
            )
            return f"{line}. Now: {words}." if words else f"{line}."
        if not words:
            return ""
        return f"Merge armed: it merges with no second press once nothing holds it. Now: {words}."

    def approval_cleared(self, work_id: str) -> str:
        """The Work page's line once a changed diff cleared a press (#3320), else ""."""
        try:
            cleared = (self.store.works.get(work_id) or {}).get("asked_cleared")
        except Exception:  # noqa: BLE001 -- unreadable: no line
            return ""
        if not isinstance(cleared, dict) or not cleared.get("pull"):
            return ""
        if cleared.get("why") == "changed":
            what = f"{cleared['pull']} changed at {str(cleared.get('head') or '')[:12]}"
        elif cleared.get("why") == FIX_REFUSED:
            head = str(cleared.get("head") or "")[:12]
            what = f"{cleared['pull']}'s CI fix at {head} did not pass review"
        elif cleared.get("why") == REVIEW_REFUSED:
            head = str(cleared.get("head") or "")[:12]
            what = f"{cleared['pull']}'s review at {head} asked for changes"
        else:
            what = f"{cleared['pull']} joined the Work"
        return f"Merge approval cleared: {what}. Press Merge again to merge it."

    async def _check_press(self, work_id: str, entry: dict, facts: dict[str, Pull]) -> None:
        """Clear a person's Merge press once a diff it was for changed (#3320).

        A head that moved is read once: the same digest (a merge of the base) moves the
        press's head, a changed one clears it, and a failed read changes nothing.
        An open pull request the press never covered clears it too. A changed digest moves the
        press as well when the push only merged the base and left every file as it was (#4635);
        that proof unread clears it, as a press is never kept on a guess.

        A diff changed after CI failed on a head the press stood for is the agent's CI fix
        (#4574): the press is held instead, until the fix's head passes review (``_evaluate``
        takes that pass as the press's own) or a review since the hold began asks for changes,
        which drops it.
        """
        pulls = _asked_pulls(entry)
        if pulls is None:
            return
        for ref in sorted(facts):
            pull = facts[ref]
            if pull.state != "OPEN":
                continue
            row = pulls.get(ref)
            if row is None:
                return self._clear_press(work_id, entry, ref, pull.head, "joined the Work")
            held = row.get("held")
            if isinstance(held, dict):
                # Read from every head's verdicts since the hold began, so a push made after
                # the fix was refused cannot hide it.
                refused = self._refused_since(ref, entry, held)
                if refused:
                    return self._clear_press(work_id, entry, ref, refused, FIX_REFUSED)
                row["head"] = pull.head  # more pushes while held: the hold stands for them
                continue
            if row.get("head") and same_commit(pull.head, str(row["head"])):
                continue
            current = await self.ports.digest(ref, pull.head)
            if not current:
                continue
            if current == row.get("digest"):
                row["head"] = pull.head
                continue
            old = str(row.get("head") or "")
            if old and await self._same_files(ref, old, pull.head):
                log.info("work-release: %s: %s has the pressed files; press stands", work_id, ref)
                row.update(digest=current, head=pull.head)
                continue
            replaced = await self._ci_fix(work_id, ref, old, pull.head) if old else []
            if replaced:
                log.info(
                    "work-release: %s: %s fixed CI at %s after the press; press held",
                    work_id,
                    ref,
                    pull.head,
                )
                row["held"] = held = {"from": old, "at": self.ports.clock(), "replaced": replaced}
                row["head"] = pull.head
                # A refusal of the fix written before this look saw it counts at once.
                refused = self._refused_since(ref, entry, held)
                if refused:
                    return self._clear_press(work_id, entry, ref, refused, FIX_REFUSED)
                continue
            return self._clear_press(work_id, entry, ref, pull.head, "changed")
        return None

    async def _same_files(self, ref: str, old: str, new: str) -> bool:
        """``Ports.same_files``; unread is False, and so is a press that is itself the review
        (#3623): its pass is at the old diff, so the person must look again."""
        if self.ports.same_files is None or self.ports.press_is_review:
            return False
        try:
            return await self.ports.same_files(ref, old, new)
        except Exception:  # noqa: BLE001 - unread: the press is cleared as before
            log.warning("work-release: files of %s at %s unread", ref, new, exc_info=True)
            return False

    def _refused_since(self, ref: str, entry: dict, held: dict) -> str:
        """The first head of ``ref`` the press never stood for whose standing verdict, written
        since the press, asks for changes or escalated, else "" (#4574).

        Every head is read, so a push after the refusal cannot hide it, and by the head's own
        standing verdict, so an escalation the owner then accepted is no refusal. A refusal
        written before the look that began the hold counts too: the press's time bounds it.
        """
        asked = entry.get("asked")
        since = asked.get("at") if isinstance(asked, dict) else None
        since = float(since if isinstance(since, (int, float)) else held.get("at") or 0)
        covered = [str(held.get("from") or ""), *(str(h) for h in held.get("replaced") or ())]
        history = list(self._history(ref))
        for head in dict.fromkeys(event.head for event in history):
            if any(same_commit(head, old) for old in covered if old):
                continue
            verdict = review_history.standing_verdict(review_history.at_head(history, head))
            if (
                verdict is not None
                and verdict.kind in (review_history.CHANGES, review_history.ESCALATED)
                and verdict.at >= since
            ):
                return head
        return ""

    def _refuse_press(self, work_id: str, entry: dict, pull: str, head: str) -> None:
        """A review of ``pull`` at ``head`` asked for changes: a press held for its CI fix is
        dropped as such, and a press that stood for another head of it as refused; a press for
        exactly this head goes silently as before (#4574)."""
        row = (_asked_pulls(entry) or {}).get(pull)
        if row is None:
            return
        if isinstance(row.get("held"), dict):
            self._clear_press(work_id, entry, pull, head, FIX_REFUSED)
        elif row.get("head") and not same_commit(head, str(row["head"])):
            self._clear_press(work_id, entry, pull, head, REVIEW_REFUSED)

    async def _refuse_left_fix(self, work_id: str, pull: str, head: str) -> None:
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            row = (_asked_pulls(entry) or {}).get(pull)
            held = row.get("held") if row else None
            if not isinstance(held, dict):
                return
            replaced = [str(held.get("from") or ""), *(str(h) for h in held.get("replaced") or ())]
            if any(old and same_commit(head, old) for old in replaced):
                return  # a head the fix replaced: not a verdict on the fix
            self._clear_press(work_id, entry, pull, head, FIX_REFUSED)
            self.store.put(work_id, entry)

    async def _ci_fix(self, work_id: str, ref: str, old: str, new: str) -> list[str]:
        """Did CI fail on a commit of ``ref`` the push to ``new`` replaced (#4574)?

        Read now, when the changed diff is seen: the pull request's own commits from ``new``
        back along first parents to ``old``, ``old`` itself included (a look may have moved
        the press to the base-merged head that went red). Red GitHub checks there, or a failed
        verification of this Work, make it a CI fix. Anything unread is not one: the press is
        cleared as before.
        """
        if not self._holds_fixes():
            return []
        try:
            checks = await self.ports.replaced_checks(ref, old, new)
        except Exception:  # noqa: BLE001 - unread: not a CI fix
            log.warning("work-release: checks before %s of %s unread", new, ref, exc_info=True)
            return []
        if not checks:
            return []
        replaced = sorted(checks)
        if any(state == "red" for state in checks.values()):
            return replaced
        if self.ports.failed_heads is None:
            return []
        try:
            failed = await self.ports.failed_heads(work_id)
        except Exception:  # noqa: BLE001 - unread: not a CI fix
            return []
        if any(same_commit(sha.lower(), head) for sha in failed for head in checks):
            return replaced
        return []

    def _holds_fixes(self) -> bool:
        """Can a press be held for a CI fix here (#4574)? Not where the press is the review
        (#3623): nothing would ever review the fix."""
        return not self.ports.press_is_review and self.ports.replaced_checks is not None

    def _clear_press(self, work_id: str, entry: dict, ref: str, head: str, why: str) -> None:
        log.info("work-release: %s: %s %s at %s; Merge approval cleared", work_id, ref, why, head)
        entry.pop("asked", None)
        entry.pop("press_waits", None)
        entry["asked_cleared"] = {"pull": ref, "head": head, "why": why, "at": self.ports.clock()}
        # Its agent would otherwise go on saying the merge is armed (#4089).
        self._tell(
            work_id,
            entry,
            f"press-cleared:{ref}@{head[:12]}",
            PRESS_CLEARED_TEXT.format(ref=ref, head=head[:12], why=why),
        )

    final_pool = None

    async def final_action(self, work_id, ref, body, *, owner=False):
        pool = self.final_pool
        if not pool or ref not in self.ports.pulls(work_id):
            return {"error": "No such active pull"}
        action = body.get("action")
        generation = body.get("generation")
        if action == "read":
            with pool.write() as c:
                return final_review.task(c, work_id, ref, generation)
        if owner and action in ("approve", "ship"):
            if await self.evaluate(work_id) != final_review.WAITING:
                return {"error": "Work is no longer ready"}
        async with self._lock(work_id):
            if owner:
                if not final_review.decide(
                    pool, work_id, ref, generation, body.get("offer", ""), action
                ):
                    return {"error": "Decision is no longer available"}
                result = {"ok": True}
            else:
                pull = await self.ports.read_pull(ref)
                if not pull or ref not in self.ports.pulls(work_id):
                    return {"error": "Pull unavailable"}
                proposals = {}
                reservation = contextlib.nullcontext()
                if action == "checked":
                    router = self.final_router
                    repo, _, n = ref.partition("#")
                    work = work_id.removeprefix("github_issue:")
                    chat = router._owner_of_pull(repo, int(n))
                    if not chat or chat[1] != work:
                        return {"error": "Work changed"}
                    gaps = (
                        list(await router._paperwork(repo, int(n), work, first=True, final=True))
                        if router._paperwork
                        else ["Final review paperwork checker unavailable"]
                    )
                    gaps += await router._evidence_gaps(chat, ref, pull.head, final=True)
                    if "unimplemented" in body:
                        with pool.write() as c:
                            proposals = final_review.proposals(c, work_id, ref, body)
                        if not proposals:
                            return {
                                "error": "Invalid proposal or report. " + final_review.PROPOSAL_HELP
                            }
                        reservation = router.final_design_lock(work)
                    missing = await router._design_gap(chat, ref, proposals=proposals)
                    if missing:
                        gaps.append(missing + " " + final_review.PROPOSAL_HELP)
                    if gaps:
                        return {"error": " ".join(gaps)}
                diff = await self.ports.digest(ref, pull.head)
                if action == "checked":
                    # Large diffs use a head-only digest, without a second GitHub read.
                    latest = await self.ports.read_pull(ref)
                    if not latest or latest.head != pull.head:
                        return {"error": "Final pull changed or unavailable"}
                    pull = latest
                async with reservation:
                    if proposals and router.final_design_pending(work):
                        return {"error": "Design review pending or unreadable"}
                    with final_review.write(pool) as c:
                        if ref not in pool.work_pulls(work_id):
                            return {"error": "Work changed"}
                        result = final_review.submit(c, work_id, pull, diff, body)
        await self.evaluate(work_id)
        return result

    admission = None
    review_pool = None
    validate_review = None

    async def on_pull_event(self, work_id: str, pull: str, action: str, merged: bool) -> None:
        """A ``pull_request`` delivery on a pull request this Work registered."""
        if action == "closed":
            with contextlib.suppress(Exception):  # its history only; the release goes on
                if merged and (self.review_pool or self.admission):
                    (self.review_pool or self.admission).merged(pull.lower())
                if merged or not self.review_pool or not self.review_pool.suspend(pull.lower()):
                    self.ports.forget_reviews(pull.lower())
        if action == "closed" and not merged:
            # Not looked at again, so its call to verify goes with it (#2999 review); and a
            # closed pull request first in line held every merge behind it until the Work's
            # next event (#3033).
            async with self._lock(work_id):
                entry = self._round_entry(work_id)
                if entry.pop("needs_verify", None) is not None:
                    self.store.put(work_id, entry)
                if self.handles(work_id):
                    self._leave(work_id, refs=[pull.lower()])
            await self._wake_next(work_id)
            return
        if action == "closed" and merged and self.ports.light is not None:
            # Counted toward the review point only when the deck merged it light (#4399).
            with contextlib.suppress(Exception):
                await self.ports.light.merged(pull.lower())
        if action == "closed" and merged and self.handles(work_id):
            # A merge seen as it happened, by the deck or by hand: once the Work has nothing
            # open, its agent checks it live (#3141). Only a fresh merge, never an evaluation
            # of a Work that merged long ago.
            # An earlier round's merge delivered late is no fresh merge (#4585): checking it
            # live again would ask about the current round's merges instead.
            async with self._lock(work_id):
                entry = self._round_entry(work_id)
                if not self._is_earlier(work_id, pull):
                    entry["merged_now"] = True
                # GitHub's own word that it merged: a look reading it open a moment later is
                # GitHub lagging, by hand, auto-merge or the deck alike (#5215).
                _saw_merge(entry, pull.lower())
                self.store.put(work_id, entry)
            self.waits.merged(work_id)
        await self.evaluate(work_id)
        if action == "closed" and merged and self.handles(work_id):
            # Its base moved, so a sibling pull request may conflict now, and GitHub says so
            # only a while after (#4217): one more look then.
            self._look_soon(work_id, MERGEABLE_SETTLE_S)

    def on_base_moved(self, repository: str, branch: str) -> list[str]:
        """A push to ``branch`` in ``repository``: look again at each Work waiting on a Merge
        whose pull request there merges into it (#4217).

        Whatever moved the branch (another Work's merge, a hand push, a pull request no Work
        registered), a pull request waiting on a person's Merge may conflict now, and nothing
        on that pull request says so: the Work page would read Ready for merge while nobody
        has a dashboard open. GitHub works ``mergeable`` out lazily, so the look is one timed
        look after ``MERGEABLE_SETTLE_S``, at most one held per Work however many pushes land,
        and no read happens here. A pull request whose base was never read is looked at too.
        Returns the Works it will look at.
        """
        repository = repository.lower()
        looked = []
        for work_id in sorted(self.store.works):
            entry = self.store.get(work_id)  # read only; the look reads it through the round
            awaiting = entry.get("awaiting_merge")
            if not isinstance(awaiting, dict) or not self.handles(work_id):
                continue
            bases = entry.get("awaiting_bases")
            bases = bases if isinstance(bases, dict) else {}
            if any(
                str(ref).partition("#")[0].lower() == repository
                and str(bases.get(ref) or branch) == branch
                for ref in awaiting
            ):
                self._look_soon(work_id, MERGEABLE_SETTLE_S)
                looked.append(work_id)
        return looked

    async def on_label(self, work_id: str, label: str, added: bool) -> None:
        """A label went on or off the Work's issue: the conditions are read again."""
        del label, added  # ``_hold_reason`` reads the issue's labels itself
        await self.evaluate(work_id)

    async def on_status(self, repository: str, sha: str) -> None:
        """A commit status on ``sha`` in ``repository``: look again at the Works it gates (#3019).

        Drone reports through commit statuses, not check suites, and a status names a commit,
        not a pull request. Only a Work holding a review pass at that commit on a pull request
        whose checks gate it — any repository but a ``review_only`` one, as a running check
        holds every other merge (#3132) — can be moved by it, so only those are read.
        """
        repository = repository.lower()
        if len(sha) < 7:
            return
        pulls = None
        for work_id in sorted(self.store.works):
            policy = self.ports.policy(_repository_of(work_id))
            if repository in policy.review_only:
                continue
            if pulls is None:
                # One walk of the deck for the whole status, never one per Work (#3993).
                lookup = self.ports.pulls_lookup
                pulls = lookup() if lookup is not None else self.ports.pulls
            if any(
                ref.partition("#")[0].lower() == repository
                and review_history.passed(self._verdict_at(ref, sha))
                for ref in set(pulls(work_id))
            ):
                try:
                    answer = await self.on_checks_done(work_id)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - one Work's failure must not skip the next
                    log.warning(
                        "work-release: evaluating %s on a status failed", work_id, exc_info=True
                    )
                    continue
                log.info(
                    "work-release: %s on a status of %s@%s: %s",
                    work_id,
                    repository,
                    sha[:12],
                    answer,
                )

    async def on_checks_done(self, work_id: str) -> str:
        """A check or a commit status finished on one of this Work's pull requests (#3911).

        GitHub sends a suite's ``completed`` before its rollup reads the last run done, so a
        look that still reads the checks pending looks once more after ``CHECKS_SETTLE_S``.
        Nothing else would: a Work waiting on its checks is in no queue and carries no other
        wake mark, and that was the last delivery its CI sends.
        """
        answer = await self.evaluate(work_id)
        if (self.store.works.get(work_id) or {}).get("waiting_checks"):
            self._look_later(work_id, CHECKS_SETTLE_S)
        return answer

    async def on_tests(self, *, jobs: bool = True, chats: bool = True) -> None:
        """A job or a chat moved: look again at the Works that move could release.

        A Work waiting on its tests is looked at only when a job moved, and one waiting on a
        turn only when a chat moved and its chats are now idle (a cheap local check), so the
        deck's stream of chat changes costs no GitHub read for a Work waiting on a suite.
        """
        if jobs:
            self._jobs_revision += 1
        for work_id in sorted(self.store.works):
            entry = self.store.works.get(work_id) or {}
            if chats and entry.get(PRE_REVIEW_IDLE) and self._asking(work_id):
                entry = await self._question_opened(work_id)
            if (
                (jobs and entry.get("waiting_tests"))
                or (chats and entry.get("waiting_turn") and not self.ports.busy(work_id))
                or (
                    chats
                    and entry.get(WAITING_ANSWER)
                    and not self._asking(work_id)
                    and not self.ports.busy(work_id)
                )
                or self._moved_up(work_id, entry)
            ):
                await self.evaluate(work_id)
        await self._look_at_firsts()

    async def _question_opened(self, work_id: str) -> dict:
        """A question box opened while a pre-review grace runs (#5203 review): the grace is
        dropped and the box's closing wakes a look, as a look that read it open does. Else a
        box opened and answered between two looks left the old grace, and its timer told the
        chat at once. A local write; no GitHub read."""
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            if entry.pop(PRE_REVIEW_IDLE, None):
                entry[WAITING_ANSWER] = True
                self.store.put(work_id, entry)
            return entry

    def _moved_up(self, work_id: str, entry: dict) -> bool:
        """Is a pull request held only by its place in line now first in it (#3034)?"""
        queued = entry.get("queued") or ()
        return any(ref in queued for ref in self._first(work_id))

    async def _look_at_firsts(self) -> None:
        """Evaluate each line's first that no wake mark of its own will bring back (#3034).

        Waiting on its tests or its turn, it has its own trigger. Otherwise nothing may: an
        evaluation that read GitHub badly, or that a reorder raced, leaves no mark, and the
        whole line waits behind it. Looked at again at most every ``QUEUE_LOOK_S``.
        """
        now = self.ports.clock()
        for rows in list(self.store.queues.values()):
            first = str(rows[0].get("work") or "") if rows else ""
            if not first:
                continue
            entry = self.store.works.get(first) or {}
            if entry.get("waiting_tests") or entry.get("waiting_turn"):
                continue
            if now - self._looked.get(first, float("-inf")) < QUEUE_LOOK_S:
                continue
            self._looked[first] = now
            self._wakes.add(first)
        await self._wake_next("")

    # --- the decision ---

    async def evaluate(self, work_id: str, *, tell_untested: bool = True) -> str:
        """Merge whatever this Work may merge now; answer what holds it, for a receipt.

        ``tell_untested=False`` leaves a reviewed head nothing tests marked ``untested`` rather
        than telling the agent: the caller's own message says it (#2999).

        A look that stops on a failed read leaves a ``retry`` mark, so it is looked at again
        on its own; any other answer clears it (#3023). Every answer is logged, so "why is
        this not Ready for merge?" can be read from the journal.
        """
        if not self.handles(work_id):
            await self._not_handled(work_id)
            return "not released by the deck"
        await self._read_held(work_id)
        async with self._lock(work_id):
            self._looked[work_id] = self.ports.clock()
            entry = self._round_entry(work_id)
            jobs_revision = self._jobs_revision
            was_waiting = entry.get("waiting_tests")
            answer = await self._evaluate(work_id, entry, tell_untested)
            log.info("work-release: %s: %s", work_id, answer or "nothing holds it")
            _note_hold(entry, answer, self.ports.clock(), entry.pop("pull_waits", None))
            # A light release has no review pass to wake it after a failed proof read.
            if PROOF_UNREADABLE in answer or (_failed_read(answer) and self._has_pass(work_id)):
                self._mark_retry(work_id, entry, answer)
            else:
                # Not marked again, so not left due: a due mark would spin the retry loop.
                entry.pop("retry", None)
            self.store.put(work_id, entry)
            # The subscriber can miss a new wait while the robot fetches. Admission
            # may reuse a finished job, so there need not be another event.
            if (
                not was_waiting
                and entry.get("waiting_tests")
                and jobs_revision != self._jobs_revision
            ):
                self._look_later(work_id, 1, slot="jobs")
        places = self.store.place(work_id)
        if places:
            # Every hold of a Work in line, so a stalled queue can be read off the journal.
            log.info(
                "work-release: %s held in the merge queue (%s): %s",
                work_id,
                "; ".join(f"{ref} {place} of {size}" for ref, place, size, _r in places),
                answer,
            )
        await self._wake_next(work_id)
        return answer

    async def _not_handled(self, work_id: str) -> None:
        """A Work the deck no longer releases is not looked at again (#3023)."""
        if "retry" not in (self.store.works.get(work_id) or {}):
            return
        async with self._lock(work_id):
            entry = self._round_entry(work_id)
            entry.pop("retry", None)
            self.store.put(work_id, entry)

    async def _green_now(self, work_id: str, policy: Policy, pull: Pull) -> bool:
        """``pull``'s head has green tests, read as the merge reads them past its review
        (#4579): GitHub's checks, else a green verification there; True with no tests asked.
        A failed read is not green."""
        if pull.repository in policy.review_only:
            return True
        if pull.repository in policy.github_checks:
            return pull.checks == "green"
        try:
            green = await self.ports.green_heads(work_id)
        except Exception:  # noqa: BLE001 -- unknown is not green
            log.warning("work-release: %s: green heads unread", work_id, exc_info=True)
            return False
        return any(same_commit(str(sha).lower(), pull.head) for sha in green)

    async def _hold_reason(
        self,
        work_id: str,
        entry: dict,
        policy: Policy,
        facts: dict[str, Pull],
        open_pulls: list[str],
        tell_untested: bool = True,
        finals=(),
    ) -> str:
        """The first reason this Work may not merge now, or "" for none.

        In order: it carries the spec-only label; one of its chats is mid-turn; a pull request is
        a draft; one conflicts with its base (#4217); one has no review pass at its head; one
        has no green tests at its head. Only
        the reason that stops it now leaves its wake mark (``waiting_turn``, ``waiting_tests``).
        """
        entry.pop("waiting_turn", None)
        entry.pop("waiting_tests", None)
        entry.pop("waiting_checks", None)
        entry.pop(WAITING_ANSWER, None)
        entry.pop(NEEDS_PASS, None)
        entry.pop(WAITING_CARRY, None)
        entry.pop(UNREVIEWED_GREEN, None)
        entry.pop(PRE_REVIEW_OWED, None)
        entry.pop(PRE_REVIEW_SAYABLE, None)
        # Only the pull requests read pending in this look keep their first-seen time.
        seen = entry.pop(PENDING_SEEN, None)
        seen = seen if isinstance(seen, dict) else {}
        if policy.spec_only_label and self.ports.issue_labels is not None:
            labels = await self.ports.issue_labels(work_id)
            if labels is None:
                return LABELS_UNREADABLE
            if policy.spec_only_label.casefold() in labels:
                return f"the issue carries {policy.spec_only_label}, so nothing merges"
        # A Ship now press running says so before the holds it outlasts (#4559 review): the
        # agent's turn, a split's source kept a draft, a pass not yet recorded, at whichever
        # head its caller sent or it resolved to. They hold again once it ends, as a press
        # that ends looks again.
        under_way = self._ship_under_way(open_pulls)
        if under_way:
            return under_way
        if self.ports.busy(work_id):
            # Its agent may still push (#2481): looked at again once its chats are idle.
            entry["waiting_turn"] = True
            entry.pop(PRE_REVIEW_IDLE, None)  # a busy chat may be reading its checklist
            return "the Work's agent is still working"
        entry[PRE_REVIEW_SAYABLE] = True
        if any(facts[ref].draft for ref in open_pulls):
            return "a pull request in the reviewer's repository is still a draft"
        conflicts = [facts[ref] for ref in open_pulls if facts[ref].conflicting]
        if conflicts:
            # Never offered for Merge, nor kept in line, while GitHub says it cannot merge
            # (#4217): its agent is told now, not when a person presses Merge. Before the
            # review and the tests, as a pull request that conflicts may run no CI at all.
            for pull in conflicts:
                self._tell_conflict(work_id, entry, pull)
            first = conflicts[0]
            return f"{first.ref} conflicts with its base at {first.head[:12]}"
        # Before any pull request below can stop the look (#5526 design review): each one's
        # wait for a carried pass is decided on its own, so a sibling's missing pass still
        # takes that sibling out of its line in this look.
        carrying = await self._carry_waits(work_id, entry, policy, facts, open_pulls)
        carry_hold = ""
        green: set[str] | None = None
        for ref in open_pulls:
            pull = facts[ref]
            history = self._history(ref)
            here = review_history.at_head(history, pull.head)
            newest = review_history.newest_verdict(history)
            unrecorded = (entry.get("unrecorded") or {}).get(ref)
            if isinstance(unrecorded, dict):
                # Findings that were not written hold the whole pull request, whatever head a
                # base update moved it to, until a newer verdict is written; a carried pass is
                # not one, as it only copies the older answer (#3956 review).
                reviewed = review_history.newest_verdict(
                    event
                    for event in history
                    if not (
                        review_authority.derived(event)
                        if self.review_pool
                        else event.key.startswith("carried:")
                    )
                )
                if reviewed is None or reviewed.at <= float(unrecorded.get("at") or 0):
                    held = str(unrecorded.get("head") or "")[:12]
                    return f"{ref}'s last verdict at {held} {UNRECORDED}"
                entry["unrecorded"].pop(ref, None)
                if not entry["unrecorded"]:
                    entry.pop("unrecorded")
            if ref not in finals and self._light_on(policy, pull):
                light = await self._light_hold(work_id, entry, pull, seen, policy)
                if light is None:
                    pass  # not light at this head: held on its review as anywhere else
                elif light:
                    return light
                else:
                    continue
            if (
                not self.review_pool  # managed carries require the router's ancestry proof
                and review_history.newest_verdict(here) is None
                and review_history.passed(newest)
                # A review asked for after the pass, at any head of the pull request, waits for
                # its own verdict, so no base update can carry the pass past it.
                and not any(
                    event.kind in (review_history.ASKED, *review_authority.BARRIERS)
                    and (event.at, event.seq) > (newest.at, newest.seq)
                    for event in history
                )
                and newest.data.get("digest")
                and not same_commit(newest.head, pull.head)
            ):
                # A branch brought up to its base moves the head but not the diff the reviewer
                # read: the pass carries over when the digest at the new head is the same,
                # written as that head's own row, so a head's answer reads only its own rows.
                current = await self.ports.digest(ref, pull.head)
                if not current:
                    # A failed diff read, or a head that moved between reads: not a changed
                    # diff, so not a lost pass either. Read again when a job moves, as its
                    # re-test finishing is what it waits on next.
                    entry["waiting_tests"] = True
                    return f"{ref}'s diff at {pull.head[:12]} {DIGEST_UNREADABLE}"
                # Read again after the last wait, with none before the row is written: a review
                # asked for, or a newer verdict, while the digest was read stops the carry, as
                # a pass written over that ask would merge past it (#4658).
                history = self._history(ref)
                fresh = review_history.newest_verdict(history)
                asked = fresh is None or any(
                    event.kind in (review_history.ASKED, *review_authority.BARRIERS)
                    and (event.at, event.seq) > (fresh.at, fresh.seq)
                    for event in history
                )
                if (
                    not asked
                    and fresh.key == newest.key
                    and fresh.head == newest.head
                    and review_history.newest_verdict(review_history.at_head(history, pull.head))
                    is None
                    and current == newest.data["digest"]
                ):
                    key = f"carried:{ref}@{pull.head}"
                    self._note(
                        ref,
                        pull.head,
                        review_history.PASS,
                        key,
                        newest.data,
                        newest.head,
                        expected=newest,
                    )
                    here = review_history.at_head(self._history(ref), pull.head)
            if ref in carrying:
                if pull.checks == "red":
                    # Red checks lose the place whatever the pass says (#3163): told now.
                    (entry.get(WAITING_CARRY) or {}).pop(ref, None)
                    self._tell_red(work_id, entry, pull)
                    return f"{ref}'s checks are red at {pull.head[:12]}"
                # Its place is kept, its tests are not asked for: they wait for the pass.
                carry_hold = carry_hold or f"{ref}{CARRY_WAIT}{pull.head[:12]}"
                continue
            if ref not in finals and not review_history.passed(self._verdict_at(ref, pull.head)):
                held_pass = (entry.get(HELD_PASSES) or {}).get(ref) or {}
                if same_commit(pull.head, str(held_pass.get("head") or "")):
                    return f"{ref}'s review pass at {pull.head[:12]} {PASS_HELD}"
                passed_at = review_history.ship_pass_head(self._history(ref), pull.head)
                if passed_at:
                    return f"{ref}'s Ship now at {pull.head[:12]} {SHIP_UNFINISHED}"
                _needs_pass(entry, ref)
                entry[UNREVIEWED_GREEN] = await self._green_now(work_id, policy, pull)
                return f"{ref}{NO_PASS}{pull.head[:12]}"
            if pull.repository in policy.review_only:
                continue
            if pull.checks == "red":
                # Before anything else waits on it (#3163): no merge press, re-test or person
                # turns red checks green, so only the agent told here moves the Work.
                self._tell_red(work_id, entry, pull, final=ref in finals)
                return f"{ref}'s checks are red at {pull.head[:12]}"
            if pull.repository in policy.github_checks:
                if pull.checks == "pending":
                    return self._checks_pending(work_id, entry, pull, seen)
                if pull.checks != "green":
                    return f"{ref}'s checks are {pull.checks} at {pull.head[:12]}"
                continue
            if ref in finals:
                continue
            if green is None:
                green = {sha.lower() for sha in await self.ports.green_heads(work_id)}
            if not any(same_commit(sha, pull.head) for sha in green) and not (
                await self._doc_update(work_id, entry, pull, green)
            ):
                # Only a Work stopped here is looked at again when a job finishes.
                entry["waiting_tests"] = True
                if not await self._tested(work_id, pull.head):
                    # Only while nothing runs or failed there since: a red run is the answer
                    # then, not the green one that proved nothing (#3097 review).
                    moved = await self._moved(work_id, pull.head)
                    unclean = await self._unclean(work_id, pull.head)
                    # Read by the deck's next-step request, which then names this one ending.
                    entry["needs_verify"] = True
                    # Its review passed and nothing tests it: the agent may still be waiting
                    # for the review, or its job was cut off (#2999). Once per head.
                    key = f"{ref}@{pull.head[:12]}"
                    # The deck runs the Work's last verification again there itself when it
                    # can (#4253): its result tells the chat, so nothing is told now.
                    rerun = await self._rerun(work_id, entry, pull, key, policy)
                    if not rerun and tell_untested:
                        # "Merges once it is green" was all one agent heard while its
                        # unreviewed sibling held it too (#4589).
                        unpassed = await self._awaiting_review(policy, facts, open_pulls, ref)
                        also = (
                            VERIFY_SIBLINGS_TEXT.format(names=", ".join(unpassed))
                            if unpassed
                            else ""
                        )
                        self._tell(
                            work_id,
                            entry,
                            f"verify:{key}",
                            REVIEW_PASSED_TEXT.format(ref=ref, head=pull.head[:12]) + also,
                        )
                    elif not rerun:
                        entry["untested"] = key
                    if unclean:
                        # Before ``moved``: a run on a clean tree is the first thing it needs.
                        # The deck's own run is one, in a fresh checkout (#4253).
                        if not rerun:
                            self._tell(
                                work_id,
                                entry,
                                f"unclean:{key}",
                                UNCLEAN_TEXT.format(ref=ref, head=pull.head[:12]),
                            )
                        return f"{ref}'s tests passed at {pull.head[:12]} {TREE_UNCLEAN}"
                    if moved:
                        # Its own message, once per head: the call to verify above is usually
                        # spent by the pass before any run could move (#3097 review).
                        if not rerun:
                            self._tell(
                                work_id,
                                entry,
                                f"moved:{key}",
                                MOVED_TEXT.format(ref=ref, head=pull.head[:12]),
                            )
                        return f"{ref}'s tests passed at {pull.head[:12]} {TREE_MOVED}"
                return f"{ref} has no green verification at {pull.head[:12]}"
            if pull.checks == "pending":
                # The verification job is narrow by design; the pull request's own CI at the
                # head is the rest of the proof, so a run still going holds it (#3132). A red
                # one was refused, and its agent told, above.
                return self._checks_pending(work_id, entry, pull, seen)
            if pull.repository in policy.checks_required and pull.checks != "green":
                # Its CI has not reported on this head yet (#3919): the job proves only part.
                entry["waiting_checks"] = True
                return f"{ref}'s checks are {pull.checks} at {pull.head[:12]}"
        return carry_hold

    def _review_snapshot(self, pull: str) -> list[review_history.ReviewEvent]:
        """``_history``, but a failed read raises: a carry is decided on one read (#5526).
        Without ``strict_reviews`` an unread table cannot be told from no events, so it
        raises then too: no carry wait at all."""
        if self.ports.strict_reviews is None:
            raise LookupError("no strict review history read")
        return effective_history(self.ports.strict_reviews(pull.lower()), bool(self.review_pool))

    @staticmethod
    def _carry_open(events: list[review_history.ReviewEvent], head: str) -> bool:
        """Whether nothing is decided yet at ``head``: no pass carried there, and no review
        asked, waited on, dispatched or refused there (#5526). A link held only for its
        source (``blocked``) is still open: its repair writes it."""
        here = review_history.at_head(events, head)
        if review_history.passed(review_history.standing_verdict(here)):
            return False
        decided = (
            review_history.ASKED,
            review_history.WAITS,
            review_authority.INVALID,
            *review_authority.BARRIERS,
            *review_history.VERDICTS,
        )
        if any(event.kind in decided for event in here):
            return False
        held = [event for event in here if event.kind == review_authority.HELD]
        return not held or bool(review_authority.blocked(events, head))

    async def _carry_waits(
        self,
        work_id: str,
        entry: dict,
        policy: Policy,
        facts: dict[str, Pull],
        open_pulls: list[str],
    ) -> set[str]:
        """The pull requests that keep their place in line while the router carries their
        review pass to the deck's own base update (#5526), written as ``WAITING_CARRY``.

        Only with the review pool, where the router alone writes the carried row after a
        compare read, so a look can come first. Each needs: a head the deck's update
        (``updated``, timed in ``update_at``, not given up as ``unlanded``) made, proven one
        merge on top of that passed head; ``UPDATE_GRACE_S`` not yet over; and nothing decided
        at the new head, all read from one history snapshot. Anything unread or missing is
        no wait: the pull request leaves the line as before. Each kept one is read again
        locally every ``CARRY_LOOK_S`` (``_carry_tick``)."""
        if not self.review_pool or self.ports.base_merge is None:
            return set()
        now = self.ports.clock()
        waits: dict[str, dict] = {}
        for ref in open_pulls:
            pull = facts[ref]
            if pull.repository in policy.review_only or self._light_on(policy, pull):
                continue
            old = str((entry.get("updated") or {}).get(ref) or "")
            record = (entry.get("update_at") or {}).get(ref)
            if (
                not old
                or same_commit(old, pull.head)
                or ref in (entry.get("unlanded") or {})
                or not (isinstance(record, list) and record and record[0] is not None)
            ):
                continue
            until = float(record[0]) + UPDATE_GRACE_S
            if now >= until:
                continue
            try:
                events = self._review_snapshot(ref)
            except Exception:  # noqa: BLE001 - unread: no wait, it leaves the line
                log.warning("work-release: %s's review history unreadable", ref, exc_info=True)
                continue
            old_verdict = review_history.standing_verdict(review_history.at_head(events, old))
            if not review_history.passed(old_verdict) or not self._carry_open(events, pull.head):
                continue
            known = entry.setdefault(CARRY_HEADS, {})
            row = known.get(ref)
            if isinstance(row, list) and len(row) == 3 and row[:2] == [old, pull.head]:
                merged = row[2]
            else:
                try:
                    merged = await self.ports.base_merge(ref, old, pull.head)
                except Exception:  # noqa: BLE001 - unread: unproven, asked again next look
                    log.warning("work-release: parents of %s unread", pull.head, exc_info=True)
                    merged = None
                if merged is not None:
                    known[ref] = [old, pull.head, bool(merged)]
            if not merged:
                continue
            waits[ref] = {"head": pull.head, "until": until}
        if waits:
            entry[WAITING_CARRY] = waits
            nearest = min(row["until"] for row in waits.values()) - now
            self._look_later(
                work_id, min(CARRY_LOOK_S, nearest), slot="carry", run=self._carry_tick
            )
        return set(waits)

    def on_carried(self, work_id: str) -> bool:
        """The router wrote a carried pass for one of this Work's pull requests (#5526): its
        carry wait is read again now rather than at the next ``CARRY_LOOK_S`` look. Only a
        Work that waits; the look itself stays local until something was decided."""
        if not (self.store.works.get(work_id) or {}).get(WAITING_CARRY):
            return False
        self._look_later(work_id, 0, slot="carry", run=self._carry_tick)
        return True

    async def _carry_tick(self, work_id: str) -> None:
        """Read each carry wait again from the local history, with no GitHub read (#5526):
        the Work is evaluated only once a pass was carried, a review was asked for or
        started, a read failed, or the wait's time is up; otherwise read again later."""
        waits = (self.store.works.get(work_id) or {}).get(WAITING_CARRY) or {}
        if not waits:
            return
        now = self.ports.clock()
        nearest = CARRY_LOOK_S
        for ref, row in waits.items():
            until = float(row.get("until") or 0)
            try:
                still = now < until and self._carry_open(
                    self._review_snapshot(ref), str(row.get("head") or "")
                )
            except Exception:  # noqa: BLE001 - unread: the look decides, and it leaves
                still = False
            if not still:
                await self.evaluate(work_id)
                return
            nearest = min(nearest, until - now)
        self._look_later(work_id, nearest, slot="carry", run=self._carry_tick)

    def _light_on(self, policy: Policy, pull: Pull) -> bool:
        return self.ports.light is not None and policy.light(pull.repository) is not None

    async def _light_hold(
        self, work_id: str, entry: dict, pull: Pull, seen: dict, policy: Policy
    ) -> str | None:
        """A light pull request's hold (#4399): ``None`` when its head is not light, "" when
        its bench said no worse and its test command is green there with checks not
        pending, else what holds it. No reviewer is asked or waited for."""
        ref, head = pull.ref, pull.head
        try:
            updated = str((entry.get("updated") or {}).get(ref) or "")
            look = await self.ports.light.look(ref, head, updated)
        except Exception:  # noqa: BLE001 - unread: held, never merged on a guess
            log.warning("work-release: light review of %s unread", ref, exc_info=True)
            look = {"verdict": "unread", "cases": []}
        out = entry.setdefault("light_out", {})
        if look is None:
            out.pop(ref, None)  # the reviewed path: only a light hold reads it
            return None
        verdict = look.get("verdict") or ""
        if verdict == "unread":
            # Its place is kept (``_failed_read``), and it is looked at again (rule 1).
            self._look_later(work_id, LIGHT_UNREAD_S)
            why = look.get("why") or "a read failed"
            return f"{ref}'s light review could not be read at {head[:12]} ({why})"
        if verdict == "agent":
            # It cannot merge before its agent answers: out of line (``NEEDS_PASS``).
            out[ref] = head
            _needs_pass(entry, ref)
            return f"{ref}@{head[:12]} is a new head; its agent calls pre-review-done"
        if verdict == "running":
            # The first in line keeps its place while its bench runs (rule 5).
            entry["waiting_tests"] = True
            return f"{ref} {light_hold_words(verdict, [])} at {head[:12]}"
        if verdict != "pass":
            # Out of the merge queue at once (rule 5): the way back is the agent's
            # pre-review-done, or the one retry out of line.
            out[ref] = head
            _needs_pass(entry, ref)
            return f"{ref} {light_hold_words(verdict, look.get('cases') or [])} at {head[:12]}"
        out.pop(ref, None)
        if pull.checks == "red":
            self._tell_red(work_id, entry, pull)
            return f"{ref}'s checks are red at {head[:12]}"
        commands = policy.light_commands(pull.repository)
        command = policy.light_command(pull.repository)
        green = set()
        if self.ports.script_green_heads is not None:
            green = {sha.lower() for sha in await self.ports.script_green_heads(work_id, commands)}
        # A doc-only base update needs no new test run either (#5067 review).
        if not any(same_commit(sha, head) for sha in green) and not (
            await self._doc_update(work_id, entry, pull, green, light=True, commands=commands)
        ):
            entry["waiting_tests"] = True
            if not await self._script_tested(work_id, head, commands):
                key = f"{ref}@{head[:12]}"
                told = entry.setdefault("told", [])
                rerun = False
                if self.ports.rerun_verification is not None and f"light-rerun:{key}" not in told:
                    told.append(f"light-rerun:{key}")
                    del told[:-200]
                    try:
                        rerun = bool(
                            await self.ports.rerun_verification(
                                work_id,
                                pull.repository,
                                head,
                                command=list(command),
                                **pull.rerun_target(),
                            )
                        )
                    except Exception:  # noqa: BLE001 - the chat is told to run it instead
                        log.warning("work-release: test run of %s not queued", ref, exc_info=True)
                if not rerun:
                    self._tell(
                        work_id,
                        entry,
                        f"light-tests:{key}",
                        LIGHT_TESTS_TEXT.format(
                            ref=ref,
                            head=head[:12],
                            work=work_id.partition(":")[2],
                            command=command_text(command),
                        ),
                    )
            return f"{ref} has no green {command_text(command)} run at {head[:12]}"
        if pull.checks == "pending":
            return self._checks_pending(work_id, entry, pull, seen)
        if pull.repository in policy.checks_required and pull.checks != "green":
            # The repository's required checks hold a light merge too (#4401 review).
            entry["waiting_checks"] = True
            return f"{ref}'s checks are {pull.checks} at {head[:12]}"
        return ""

    def queue_bench_look(self, work_id: str) -> None:
        """One look at ``work_id`` after a bench answer (#4399, rev 10, 11), never awaited by
        the caller: a call joins a queued look that has not started yet, so a burst of answers
        is one look, and an answer that lands while a look runs gets its own."""
        if not self._enabled:
            return
        queued = self._bench_look_queued.get(work_id)
        if queued is not None and not queued.done():
            return

        async def run() -> None:
            task = asyncio.current_task()
            if self._bench_look_queued.get(work_id) is task:
                self._bench_look_queued.pop(work_id, None)
            try:
                await self.evaluate(work_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("work-release: a bench look at %s failed", work_id, exc_info=True)
                await self._retry_raised_look(work_id)

        task = asyncio.get_running_loop().create_task(run(), name=f"bench-look:{work_id}")

        def done(finished: asyncio.Task) -> None:
            if self._bench_look_queued.get(work_id) is finished:
                self._bench_look_queued.pop(work_id, None)

        self._bench_look_queued[work_id] = task
        self._looks.add(task)
        task.add_done_callback(self._looks.discard)
        task.add_done_callback(done)

    def _checks_pending(self, work_id: str, entry: dict, pull: Pull, seen: dict) -> str:
        """``_hold_reason``'s answer for checks that read pending at ``pull``'s head.

        Past ``CHECKS_STUCK_S`` since the oldest pending one started, the answer says its CI
        never reported, which only a person moves (#4328); before that, a timed look comes
        when it would, since a lost status sends no delivery that would bring one. ``seen`` is
        the entry's ``PENDING_SEEN`` before this look.
        """
        entry["waiting_checks"] = True
        if pull.required_held:
            # Not the hour rule (#5536): a required check with no report at all has its own
            # grace, timed by ``_read_required``, and a status arriving still looks again.
            return self._required_reason(entry, pull)
        said = f"{pull.ref}'s checks are pending at {pull.head[:12]}"
        now = self.ports.clock()
        since = pull.pending_since
        if since is None:
            # No start time from GitHub (#4328 review): the hour runs from the first look that
            # read this head pending, so it never waits silently either.
            key = f"{pull.ref}@{pull.head}"
            before = seen.get(key)
            since = float(before) if isinstance(before, (int, float)) else now
            entry.setdefault(PENDING_SEEN, {})[key] = since
        left = since + CHECKS_STUCK_S - now
        if left <= 0:
            return f"{said} {CHECKS_NEVER_REPORTED}"
        self._look_soon(work_id, left + 1.0)
        return said

    async def _pull_waits(
        self,
        work_id: str,
        policy: Policy,
        facts: dict[str, Pull],
        open_pulls: list[str],
        seen: dict | None = None,
        entry: dict | None = None,
    ) -> list[dict[str, str]]:
        """What each open pull request lacks now, as ``{"pull": ref, "lacks": "not reviewed"}``
        (#4089); ``hold_line`` words it.

        ``_hold_reason`` stops at the first thing it meets, and an agent's turn comes first of
        all, so on its own the hold named one pull request or none, and changed as chats moved.
        This only reads: it tells nobody and marks no wake. A failed read of the tests leaves
        them out, as nothing is known about them.
        """
        said: list[dict[str, str]] = []
        green: set[str] | None = None
        unread = False
        for ref in open_pulls:
            pull = facts[ref]
            missing = ""
            if pull.draft:
                missing = "still a draft"
            elif pull.conflicting:
                missing = "conflicts with its base"
            elif self._light_now(policy, pull):
                missing = await self._light_lacks(work_id, pull, policy, entry)
            elif ref in ((entry or {}).get(WAITING_CARRY) or {}):
                missing = CARRY_LACKS
            elif not review_history.passed(self._verdict_at(ref, pull.head)):
                missing = (
                    self._checklist_reason(work_id)
                    if self._checklist_owed(ref, pull.head)
                    else "not reviewed"
                )
            elif pull.repository in policy.review_only:
                pass
            elif pull.checks == "red":
                missing = "checks are red"
            elif pull.required_held:
                missing = self._required_lacks(entry or {}, pull)
            elif pull.repository in policy.github_checks:
                missing = (
                    ""
                    if pull.checks == "green"
                    else CHECKS_NEVER_REPORTED_WORDS
                    if pull.checks == "pending" and self._checks_stuck(pull, seen)
                    else f"checks are {pull.checks}"
                )
            else:
                if green is None and not unread:
                    try:
                        green = {sha.lower() for sha in await self.ports.green_heads(work_id)}
                    except Exception:  # noqa: BLE001 - this line only: the hold itself stands
                        log.warning("work-release: %s tests unread", work_id, exc_info=True)
                        unread = True
                if green is None:
                    continue
                if not any(same_commit(sha, pull.head) for sha in green) and not (
                    _doc_update_known(entry or {}, pull)  # its look's answer (#5066)
                ):
                    missing = "tests are not green"
                elif pull.checks == "pending" and self._checks_stuck(pull, seen):
                    missing = CHECKS_NEVER_REPORTED_WORDS
                elif pull.checks == "pending" or (
                    pull.repository in policy.checks_required and pull.checks != "green"
                ):
                    missing = f"checks are {pull.checks}"
            if missing:
                said.append({"pull": ref, "lacks": missing})
        return said

    def _asking(self, work_id: str) -> bool:
        """Whether one of the Work's chats has a question box open (#5201)."""
        try:
            return bool(self.ports.asking(work_id))
        except Exception:  # noqa: BLE001 - unread: the reminder goes, as before
            log.warning("work-release: open questions of %s unread", work_id, exc_info=True)
            return False

    def _checklist_reason(self, work_id: str) -> str:
        """Only a confirmed absence of a design hold permits a checklist reminder."""
        try:
            waiting = self.ports.design_waits(work_id)
        except Exception:
            log.warning("work-release: design review of %s unread", work_id, exc_info=True)
            waiting = None
        if waiting is None:
            return "the design review needs attention"
        return DESIGN_WAIT_WORDS if waiting else PRE_REVIEW_WORDS

    def _checklist_owed(self, ref: str, head: str) -> bool:
        """Does ``ref``'s review at ``head`` wait on its agent's ``pre-review-done`` (#4589)?

        Only a checklist sent for this head counts: one left at an older head says nothing
        about the commit the agent would be told to name."""
        return checklist_owed(self._history(ref), head)

    async def _awaiting_review(
        self, policy: Policy, facts: dict[str, Pull], open_pulls: list[str], ref: str
    ) -> list[str]:
        """The Work's other open pull requests still waiting for a review pass (#4589).

        A light head needs none (#4399). One whose newest pass would carry to its head (the
        same diff, no review asked since, as ``_hold_reason`` carries it) is left out, as is
        one whose diff is unread: naming it would send the agent after a review that may never
        be needed. A pass for a diff the new head changed is no carry, so that one is named."""
        waiting = []
        for other in open_pulls:
            pull = facts[other]
            if other == ref or self._light_now(policy, pull):
                continue
            if review_history.passed(self._verdict_at(other, pull.head)):
                continue
            history = self._history(other)
            newest = review_history.newest_verdict(history)
            if (
                review_history.passed(newest)
                and newest.data.get("digest")
                and not any(
                    event.kind == review_history.ASKED
                    and (event.at, event.seq) > (newest.at, newest.seq)
                    for event in history
                )
            ):
                try:
                    current = await self.ports.digest(other, pull.head)
                except Exception:  # noqa: BLE001 - unread: not named, as nothing is known
                    continue
                if not current or current == newest.data["digest"]:
                    continue
            waiting.append(other)
        return waiting

    def _tell_pre_review(
        self,
        work_id: str,
        entry: dict,
        policy: Policy,
        facts: dict[str, Pull],
        open_pulls: list[str],
    ) -> None:
        """Tell an idle chat, once per head, that a review waits on its ``pre-review-done``.

        Read from every open pull request, not only the one the hold stopped at: a reviewed
        sibling with red or untested checks earlier in line would otherwise hide it, and the
        Work stalls as before (#4589 review). Only once the look got past the holds that keep
        the chat quiet (``PRE_REVIEW_SAYABLE``): never while its agent works, nor under
        a holding label or a Ship now press, nor within ``PRE_REVIEW_GRACE_S`` of the head's
        checklist."""
        owed = [
            row["pull"]
            for row in entry.get("pull_waits") or ()
            if row.get("lacks") == PRE_REVIEW_WORDS
        ]
        if not owed:
            entry.pop(PRE_REVIEW_IDLE, None)
            return
        entry[PRE_REVIEW_OWED] = owed
        if self._asking(work_id):
            # Its agent waits on a person's answer (#5201): on robot#208 the owner's pick about
            # a design finding replaced the head this reminder sent to review. The grace starts
            # again once the box closes, as after a busy turn, on the chat move that shows it
            # closed and the chat idle (``WAITING_ANSWER``, ``on_tests``).
            entry.pop(PRE_REVIEW_IDLE, None)
            entry[WAITING_ANSWER] = True
            return
        now = self.ports.clock()
        before = entry.get(PRE_REVIEW_IDLE)
        before = before if isinstance(before, dict) else {}
        idle = {}
        due: list[float] = []
        for ref in owed:
            head = facts[ref].head
            mark = f"{ref}@{head}"
            idle[mark] = since = float(before.get(mark) or now)
            if now - since < PRE_REVIEW_GRACE_S:
                # Its agent may only now be reading the checklist: looked at again once the
                # grace is over, on a timer of its own that no other look replaces or delays.
                due.append(since + PRE_REVIEW_GRACE_S)
                continue
            if not self._checklist_owed(ref, head):
                continue  # its pre-review-done landed during this look's reads
            reviewed = [
                other
                for other in open_pulls
                if other not in owed
                and not self._light_now(policy, facts[other])
                and review_history.passed(self._verdict_at(other, facts[other].head))
            ]
            siblings = (
                SIBLINGS_TEXT.format(
                    names=", ".join(reviewed),
                    verb="waits" if len(reviewed) == 1 else "wait",
                    pron="it is" if len(reviewed) == 1 else "they are",
                )
                if reviewed
                else ""
            )
            short = head[:12]
            self._tell(
                work_id,
                entry,
                f"pre-review:{ref}@{short}",
                PRE_REVIEW_HOLD_TEXT.format(
                    ref=ref,
                    head=short,
                    siblings=siblings,
                ),
            )
        entry[PRE_REVIEW_IDLE] = idle
        if due:
            # One slot for every owed head: the earliest grace sets it, as a later one set
            # after it would cancel it (#4848 review); that look sets the next.
            self._look_later(work_id, min(due) - now, slot="pre-review")

    def _light_now(self, policy: Policy, pull: Pull) -> bool:
        """Is ``pull``'s head light (#4399)? A local read; never GitHub."""
        if not self._light_on(policy, pull):
            return False
        try:
            return bool(self.ports.light.is_light(pull.ref, pull.head))
        except Exception:  # noqa: BLE001 - unread: not light, so its review holds it
            return False

    async def _light_lacks(
        self, work_id: str, pull: Pull, policy: Policy, entry: dict | None = None
    ) -> str:
        """``_pull_waits``' words for a light pull request (#4399)."""
        from .light_review import head_cases, head_state

        answer = self.ports.light.answer_at(pull.ref, pull.head)
        verdict = head_state(answer)
        if verdict != "pass":
            return light_hold_words(verdict, head_cases(answer))
        if pull.checks == "red":
            return "checks are red"
        green: set[str] = set()
        commands = policy.light_commands(pull.repository)
        if self.ports.script_green_heads is not None:
            with contextlib.suppress(Exception):
                green = {
                    sha.lower() for sha in await self.ports.script_green_heads(work_id, commands)
                }
        if not any(same_commit(sha, pull.head) for sha in green) and not (
            _doc_update_known(entry or {}, pull)
        ):
            return f"{command_text(policy.light_command(pull.repository))} is not green"
        if pull.required_held:
            return self._required_lacks(entry or {}, pull)
        if pull.checks == "pending" or (
            pull.repository in policy.checks_required and pull.checks != "green"
        ):
            return f"checks are {pull.checks}"
        return ""

    async def _read_required(
        self, work_id: str, entry: dict, policy: Policy, facts: dict[str, Pull], open_pulls
    ) -> None:
        """Read each open pull request's required checks live and mark ``facts`` (#5536).

        GitHub's rollup lists only the checks that reported, so a required one its CI never
        started was read as green: the deck said "ready for merge" and GitHub refused it. A
        missing one, or no whole answer, makes ``checks`` read ``pending``. Keeps
        ``REQUIRED_SEEN`` for every such head, tells its agent once past the grace, and sets
        the ``required`` timer to the next thing due, since a lost event sends no webhook.
        """
        if self.ports.required_checks is None:
            return
        now = self.ports.clock()
        before = entry.get(REQUIRED_SEEN)
        before = before if isinstance(before, dict) else {}
        before_unknown = entry.get(REQUIRED_UNKNOWN)
        before_unknown = before_unknown if isinstance(before_unknown, dict) else {}
        seen: dict[str, float] = {}
        unknown_seen: dict[str, float] = {}
        for ref in open_pulls:
            pull = facts[ref]
            if (
                pull.draft
                or pull.conflicting  # its conflict hold and message come first; a PR CI may
                # skip a conflicting head, so its grace starts once the conflict is gone
                or pull.repository in policy.review_only
                or pull.checks not in ("green", "none", "pending")
            ):
                continue
            try:
                value = await self.ports.required_checks(ref)
            except Exception:  # noqa: BLE001 - unread is not green
                log.warning("work-release: required checks of %s unread", ref, exc_info=True)
                value = None
            answer, missing = merge_checks.release_evidence(value, head=pull.head, base=pull.base)
            stem = _required_stem(pull)
            if pull.checks == "pending":
                # A running CI keeps the ordinary pending hold (design note 4, #5552 review): its
                # read only retires an earlier sighting once the named check has appeared.
                if answer == merge_checks.UNKNOWN:
                    seen.update((k, v) for k, v in before.items() if k.startswith(f"{stem}:"))
                elif answer == merge_checks.KNOWN and missing:
                    key = _required_key(replace(pull, required_missing=missing))
                    if key in before:
                        seen[key] = before[key]
                continue
            if answer == merge_checks.KNOWN and missing:
                facts[ref] = replace(pull, checks="pending", required_missing=missing)
                key = _required_key(facts[ref])
                seen[key] = _first_seen(before.get(key), now)
            elif answer == merge_checks.UNKNOWN:
                facts[ref] = replace(pull, checks="pending", required_unknown=True)
                unknown_seen[stem] = _first_seen(before_unknown.get(stem), now)
                # An unknown read says nothing new about a check already seen missing here.
                seen.update((k, v) for k, v in before.items() if k.startswith(f"{stem}:"))
        for key, value in ((REQUIRED_SEEN, seen), (REQUIRED_UNKNOWN, unknown_seen)):
            if value:
                entry[key] = value
            else:
                entry.pop(key, None)
        unknown = bool(unknown_seen)
        due: list[float] = []
        for ref in open_pulls:
            pull = facts[ref]
            first = self._required_since(entry, pull)
            if first is None:
                continue
            deadline = first + REQUIRED_GRACE_S
            told_key = f"missing-check:{ref}@{pull.head[:12]}"
            if now < deadline:
                due.append(deadline)  # the message, or leaving the queue, comes then
                continue
            if not pull.required_missing or told_key in (entry.get("told") or ()):
                continue
            self._tell(
                work_id,
                entry,
                told_key,
                REQUIRED_TEXT.format(
                    ref=ref, names=", ".join(pull.required_missing), head=pull.head[:12]
                ),
            )
            if told_key not in (entry.get("told") or ()):
                due.append(now + REQUIRED_RETRY_FIRST_S)  # not confirmed: the same id again
        if unknown:
            delay = float(entry.get(REQUIRED_RETRY) or 0.0)
            delay = (
                REQUIRED_RETRY_FIRST_S if delay <= 0 else min(delay * 2, REQUIRED_RETRY_MAX_S)
            )
            entry[REQUIRED_RETRY] = delay
            due.append(now + delay)
        else:
            entry.pop(REQUIRED_RETRY, None)
        if due:
            self._look_later(work_id, min(due) - now + 1.0, slot=REQUIRED_SLOT)
        else:
            self._drop_timer(work_id, REQUIRED_SLOT)

    def _drop_timer(self, work_id: str, slot: str) -> None:
        """Cancel the Work's timer in ``slot``, if any."""
        old = self._timers.pop(f"{work_id}\x00{slot}", None)
        if old is not None:
            with contextlib.suppress(Exception):
                old.cancel()  # type: ignore[attr-defined]

    def _required_since(self, entry: dict, pull: Pull) -> float | None:
        """When ``pull``'s current hold began (#5536): its missing checks' first sighting on
        this head and base, or the start of its unbroken run of unknown reads."""
        if pull.required_missing:
            first = (entry.get(REQUIRED_SEEN) or {}).get(_required_key(pull))
        elif pull.required_unknown:
            first = (entry.get(REQUIRED_UNKNOWN) or {}).get(_required_stem(pull))
        else:
            return None
        return float(first) if isinstance(first, (int, float)) else None

    def _required_overdue(self, entry: dict, pull: Pull) -> bool:
        """Has ``pull``'s required check stayed unreported, or unknown, past its grace?"""
        since = self._required_since(entry, pull)
        return (
            pull.required_held
            and since is not None
            and self.ports.clock() >= since + REQUIRED_GRACE_S
        )

    def _required_reason(self, entry: dict, pull: Pull) -> str:
        """The hold for a pull request whose required check has not reported (#5536)."""
        head = pull.head[:12]
        if not pull.required_missing:
            return f"{pull.ref}'s required checks are unknown at {head}"
        names = ", ".join(pull.required_missing)
        if self._required_overdue(entry, pull):
            return f"{pull.ref}'s required check {names} never started at {head}"
        return f"{pull.ref}'s required check {names} has not started at {head}"

    def _required_lacks(self, entry: dict, pull: Pull) -> str:
        """``_pull_waits``' words for the same (#5536)."""
        if not pull.required_missing:
            return REQUIRED_UNKNOWN_WORDS
        names = ", ".join(pull.required_missing)
        if self._required_overdue(entry, pull):
            return REQUIRED_NEVER_WORDS.format(names=names)
        return REQUIRED_WAIT_WORDS.format(names=names)

    def _checks_stuck(self, pull: Pull, seen: dict | None = None) -> bool:
        """Have ``pull``'s checks read pending past ``CHECKS_STUCK_S`` (#4328)? ``seen`` is the
        entry's ``PENDING_SEEN``, read when GitHub gave no start time. Never for a required
        check that has not reported (#5536), which has its own grace."""
        if pull.required_held:
            return False
        since = pull.pending_since
        if since is None and seen:
            first = seen.get(f"{pull.ref}@{pull.head}")
            since = float(first) if isinstance(first, (int, float)) else None
        return since is not None and self.ports.clock() >= since + CHECKS_STUCK_S

    async def _doc_update(
        self,
        work_id: str,
        entry: dict,
        pull: Pull,
        green: set[str],
        light: bool = False,
        commands: tuple = (),
    ) -> bool:
        """Is ``pull``'s head the deck's base update of a tested head, with nothing but doc
        files changed from the base (#5066)? Then no file it touches is run, so it merges once
        the update lands with no new test run (its CI checks still count), rather than holding
        the merge queue for a whole re-test turn.

        The head it was updated from must be green, or itself such an update: a test may read
        a doc file, and that run tested the pull request's own doc changes (#5067 helpers). A
        failed run at the new head still holds it, and drops the head's stored answer so the
        Work page says what it lacks. ``green`` is the runs that count: the Work's
        verification, or one of ``commands`` for a ``light`` pull request (#5067 review, #5068).
        Each head is asked once; an unread answer is not kept, so the next look asks again,
        waiting for its test run meanwhile."""
        old = str((entry.get("updated") or {}).get(pull.ref) or "")
        if self.ports.doc_base_merge is None or not old or same_commit(old, pull.head):
            return False
        if light:
            script_failed = self.ports.script_failed_heads
            failed = None if script_failed is None else lambda w: script_failed(w, commands)
        else:
            failed = self.ports.failed_heads
        if failed is not None:
            red = await failed(work_id)
            if any(same_commit(sha.lower(), pull.head) for sha in red):
                (entry.get(DOC_UPDATES) or {}).pop(pull.ref, None)
                return False
        if _doc_update_known(entry, pull):
            return True
        known = entry.setdefault(DOC_UPDATES, {})
        row = known.get(pull.ref)
        if isinstance(row, list) and len(row) == 2 and row[0] == pull.head:
            return False  # proven not one
        tested = any(same_commit(sha, old) for sha in green) or (
            isinstance(row, list) and len(row) == 2 and row[0] == old and row[1] is True
        )
        if not tested:
            return False
        try:
            proven = await self.ports.doc_base_merge(pull.ref, old, pull.head)
        except Exception:  # noqa: BLE001 - unread: it waits for its test run
            log.warning("work-release: base update of %s unread", pull.ref, exc_info=True)
            proven = None
        if proven is None:
            return False
        known[pull.ref] = [pull.head, bool(proven)]
        if proven:
            log.info(
                "work-release: %s at %s is a doc-only base update: no re-test",
                pull.ref,
                pull.head[:12],
            )
        return bool(proven)

    async def _rerun(
        self, work_id: str, entry: dict, pull: Pull, key: str, policy: Policy | None = None
    ) -> bool:
        """Have the runtime run this Work's last verification again at ``pull``'s head (#4253).

        Where the repository names its pull-request test command (``test_command``, #5068),
        that command runs in place of the last one, whatever the last one was.

        Once per head: asked only while nothing runs there and nothing failed (``_tested``), so
        a second ask means the first run ended with no result (cut off), and the chat is then
        told to run it as before. Whether a run was queued now.
        """
        if self.ports.rerun_verification is None:
            return False
        told = entry.setdefault("told", [])
        mark = f"rerun:{key}"
        if mark in told:
            return False
        told.append(mark)
        del told[:-200]
        try:
            named = policy.test_command(pull.repository) if policy is not None else ()
            if named:
                return bool(
                    await self.ports.rerun_verification(
                        work_id,
                        pull.repository,
                        pull.head,
                        command=list(named),
                        **pull.rerun_target(),
                    )
                )
            return bool(
                await self.ports.rerun_verification(
                    work_id, pull.repository, pull.head, **pull.rerun_target()
                )
            )
        except Exception:  # noqa: BLE001 - the chat is told to run it instead
            log.warning("work-release: re-run of %s not queued", work_id, exc_info=True)
            return False

    async def _tested(self, work_id: str, head: str) -> bool:
        """Is a verification of this Work running, or did one fail at ``head`` (#2999)?

        Either way its agent knows: a running job tells it when it ends, a failed one already
        did, and asking it to run the same head again would be wrong.
        """
        if self.ports.verifying is not None and await self.ports.verifying(work_id):
            return True
        if self.ports.failed_heads is None:
            return False
        red = await self.ports.failed_heads(work_id)
        return any(same_commit(sha.lower(), head) for sha in red)

    async def _script_tested(self, work_id: str, head: str, commands: tuple) -> bool:
        """``_tested`` for exactly one of ``commands`` (#4401 review, #5068): a run of another
        command proves nothing about them, so it neither runs one nor tells the agent to."""
        if self.ports.script_verifying is not None and await self.ports.script_verifying(
            work_id, commands
        ):
            return True
        if self.ports.script_failed_heads is None:
            return False
        red = await self.ports.script_failed_heads(work_id, commands)
        return any(same_commit(sha.lower(), head) for sha in red)

    async def _moved(self, work_id: str, head: str) -> bool:
        """Did a passing verification run at ``head`` while its tree changed (#3097)?"""
        if self.ports.moved_heads is None:
            return False
        moved = await self.ports.moved_heads(work_id)
        return any(same_commit(sha.lower(), head) for sha in moved)

    async def _unclean(self, work_id: str, head: str) -> bool:
        """Did a passing verification run at ``head`` from an unclean tree (#3397)?"""
        if self.ports.unclean_heads is None:
            return False
        unclean = await self.ports.unclean_heads(work_id)
        return any(same_commit(sha.lower(), head) for sha in unclean)

    def _work_round(self, work_id: str) -> object:
        """The Work's current round; ``None`` for none or unread (#4585)."""
        if self.ports.round_of is None:
            return None
        try:
            return self.ports.round_of(work_id)
        except Exception:  # noqa: BLE001 - unread: no round, everything counts as before
            log.warning("work-release: %s round unread", work_id, exc_info=True)
            return None

    def _is_earlier(self, work_id: str, pull: str) -> bool:
        return work_rounds.is_earlier(pull, self._work_round(work_id))

    def _round_entry(self, work_id: str) -> dict:
        """The Work's entry, with an earlier round's merge and live-check keys dropped (#4585).

        Every locked read of an entry goes through here, before anything is read or written
        in it, so an old round's ask, Merge press or ``merged_now`` never acts on the new
        round's pull requests, and a key written in the new round is never cleared as an old
        one's. The services process is the store's only writer; the caller puts it back."""
        entry = self.store.get(work_id)
        if work_rounds.drop_release_keys(entry, self._work_round(work_id)):
            log.info("work-release: %s: a new round cleared its entry", work_id)
        return entry

    def _resume_review(self, work_id, entry, pull, limit, instruction=""):
        if limit.pending:
            return
        instruction = instruction or limit.instruction
        if not instruction:
            instruction = (
                "AgentDeck: the owner allows one more review of this Work. "
                "Address the findings below, respecting any decisions still needed from the owner. "
                f"{SIBLING_SWEEP_ASK} {ACCEPT_OPTION_ASK} "
                "Then mark all the Work's pull requests ready. "
                "If unchanged, request review with a note."
            )
        text = instruction + "\n\n" + (limit.findings or "Read the review on the Work page.")
        chat = self.ports.chat(work_id)
        if chat and self.ports.refusal(chat, text):
            text = instruction + " Read the findings on the Work page."
        prefix = "review-fix:" if instruction == limit.instruction else "review-resume:"
        self._tell(work_id, entry, prefix + limit.revision, text)

    async def _evaluate(self, work_id: str, entry: dict, tell_untested: bool = True) -> str:
        # Set again only where a reviewed head is found untested now (#2999 review): a pull
        # request gone back to draft, closed or unreadable asks for no verification.
        entry.pop("untested", None)
        entry.pop("needs_verify", None)
        # Set again by ``_merge_one`` for each pull request still behind another in line. Gone
        # on an unreadable answer too, so a failed read is not retried on every chat move: the
        # look at each line's first brings it back (#3034).
        entry.pop("queued", None)
        policy = self.ports.policy(_repository_of(work_id))
        refs = sorted(set(self.ports.pulls(work_id)))
        if not refs:
            # Not knowing the pull requests is not knowing they landed: a web process that
            # has not scanned the Work's chats yet reads none, and acting on that
            # lost every reviewed Work at a restart (#2982). Nothing changes until it knows.
            return NO_PULLS_KNOWN
        admission = self.review_pool or self.admission
        members = tuple(refs)
        grouped, sources = None, set()
        if admission and getattr(admission, "work_pulls", None):
            with admission.write() as c:
                actual, revision = work_review.membership(c, work_id)
                if not revision or actual != members:
                    self._leave(work_id)
                    entry.pop("awaiting_merge", None)
                    return "Waiting for current Work registrations"
                members = work_review.Members(actual, revision)
                grouped = work_review.state(c,work_id)
                sources = work_review.removed_sources(c, work_id)
        facts: dict[str, Pull] = {}
        for ref in refs:
            read = await self.ports.read_pull(ref)
            if read is None:
                # Not an answer: a Ready for merge stands (the card checks its heads itself)
                # rather than turning into an ending nobody asked about (#2960 review).
                return f"{ref} could not be read"
            facts[ref] = read
        if grouped and self.final_pool:
            # Keep the actual remote state with its head. The routing correction
            # below does not establish which commit merged.
            raw = {ref: dict(state=p.state, head=p.head, base=p.base) for ref, p in facts.items()}
            with final_review.write(self.final_pool) as c:
                follow_up_review.renew(c, work_id, grouped, raw)
                grouped = work_review.state(c, work_id)
        seen_merged = entry.get("reread") or ()
        for ref in refs:
            if facts[ref].state == "OPEN" and ref in seen_merged:
                # The deck saw this one merge, and a merged pull request never reopens: GitHub
                # can still answer open for seconds after a merge, and a merged head always
                # reads behind, so believing it sent "merge the base in" for a merged one
                # (#5215).
                log.info(
                    "work-release: %s: %s reads open but the deck saw it merge; taken as merged",
                    work_id,
                    ref,
                )
                facts[ref] = replace(facts[ref], state="MERGED")
        for ref in refs:
            if facts[ref].state == "MERGED":
                self._confirm_shipped(work_id, ref, facts[ref].head)
        merged = [ref for ref in refs if facts[ref].state == "MERGED"]
        for ref in sources:  # Evidence only: never reviewed or merged for this Work (#5671).
            read = await self.ports.read_pull(ref)
            if read and read.state == "MERGED":
                merged.append(ref)
        self._note_landed(work_id, merged, merged == refs)
        if self.final_pool:
            final_review.renew(
                self.final_pool, work_id, [r for r in refs if facts[r].state == "OPEN"]
            )
            if grouped and grouped["granted"]:
                live = {ref: dict(state=p.state, head=p.head) for ref, p in facts.items()}
                with final_review.write(self.final_pool) as c:
                    work_review.retire_grant(c, work_id, work_review.head_identity(live))
        limits = {}
        for ref in refs:
            if facts[ref].state != "OPEN":
                continue
            try:
                limits[ref] = self.review_decision(work_id, ref)
            except Exception:  # noqa: BLE001 - no release on an unreadable review history
                log.warning("work-release: %s's review history unreadable", ref, exc_info=True)
                entry.pop("awaiting_merge", None)
                self._leave(work_id)
                return f"Review history for {ref} could not be read"
        finals = {}
        notices = {}
        notified = set()
        shared = isinstance(members, work_review.Members) and (len(refs) > 1 or grouped)
        if self.final_pool:
            for ref, limit in limits.items():
                if limit.stopped or limit.can_repeat:
                    state = final_review.prepare(
                        self.final_pool,
                        work_id,
                        facts[ref],
                        tuple(limits),
                        getattr(members, "revision", ""),
                    )
                    if state:
                        notified.add(ref)
                        if not state["incomplete"] and not state.get("head"):
                            notices["final:" + state["generation"]] = final_review.notice(state)
                        if not state["grant"]:
                            finals[ref] = state
                        else:
                            entry.pop("awaiting_merge", None)
            # One message for all of a Work's pull requests, so its chat wakes once.
            fresh = [key for key in notices if key not in entry.get("told", ())]
            if fresh and self._tell(
                work_id, entry, fresh[0], "\n\n".join(notices[key] for key in fresh)
            ):
                entry["told"].extend(fresh[1:])
            if notified - finals.keys():
                self._leave(work_id)
                return "Waiting for the extra review"
        for ref, limit in limits.items():
            if ref in finals:
                if not finals[ref].get("report") or facts[ref].draft:
                    entry.pop("awaiting_merge", None)
                    self._leave(work_id)
                    await self._tell_beside(work_id, entry, policy, facts, finals)
                    return finals[ref]["status"]
                continue
            if limit.holds_merge:
                entry.pop("awaiting_merge", None)
                self._leave(work_id)
                await self._tell_beside(work_id, entry, policy, facts, finals)
                if not limit.stopped:
                    return f"{_short(ref)}: not reviewed at its head"
                scope = "this Work" if len(refs) > 1 else ref
                return f"{review_limit.TITLE} on {scope}. Waiting for the owner."
        for ref, limit in limits.items():
            if ref not in notified and (limit.granted or limit.instruction):
                self._resume_review(work_id, entry, ref, limit)
        for ref in refs:
            if facts[ref].state == "MERGED":
                # Read live as merged: by the deck, by hand, by auto-merge or by the agent, and
                # maybe with no webhook to rewrite the Work's cached row (#5032). Once per ref.
                await self._reread(ref, entry)
        # Whether a pass merges by itself is decided by the repositories of the pull requests
        # offered (#4172), the same ones as ``open_pulls`` below, so a draft next step elsewhere
        # holds nothing and every reader below sees the Work's own answer.
        offered = offered_pulls(policy, ((ref, facts[ref].state, facts[ref].draft) for ref in refs))
        policy = await self._epic_rule(work_id, entry, policy.for_pulls(offered), facts, offered)
        if not policy.auto_release:
            await self._check_press(work_id, entry, facts)
        # Set again below only while a person's Merge is all that is missing (#2960).
        awaiting = entry.pop("awaiting_merge", None)
        bases = entry.pop("awaiting_bases", None)
        active = [p for p in facts.values() if p.state == "OPEN"]
        if isinstance(members, work_review.Members):
            members = work_review.Members(
                members.refs,
                members.revision,
                tuple(ref for ref in refs if facts[ref].state in ("MERGED", "CLOSED")),
            )
        if shared and active and any(p.draft for p in active):
            self._leave(work_id)
            await self._tell_beside(work_id, entry, policy, facts, finals)
            return "Waiting for all pull requests in the Work to be ready"
        # A draft is not yet offered (D8): left out of what merges, so a Work whose next step is
        # open as a draft still merges its ready one. A draft in a review-only repository stays
        # in, as a hold, so the reviewer's repository still merges first.
        open_pulls = [
            ref
            for ref in refs
            if facts[ref].state == "OPEN"
            and (not facts[ref].draft or facts[ref].repository in policy.review_only)
        ]
        if not open_pulls:
            # Nothing offered is open: everything landed, or only a draft next step is left. A
            # Merge press or an update was about the pull requests it was made for, never the
            # Work's next ones, so a draft that goes ready later waits for its own press.
            if not any(facts[ref].state == "OPEN" for ref in refs):
                # Everything landed or closed. A press on an open draft stays for it (#3320).
                entry.pop("asked", None)
                entry.pop("asked_cleared", None)
            for key in (
                "updated",
                "update_at",
                DOC_UPDATES,
                "unlanded",
                "waiting_tests",
                "waiting_turn",
                "waiting_checks",
                WAITING_ANSWER,
                NEEDS_PASS,
                WAITING_CARRY,
                CARRY_HEADS,
                "queued",
                REQUIRED_SEEN,
                REQUIRED_UNKNOWN,
                REQUIRED_RETRY,
            ):
                entry.pop(key, None)
            self._leave(work_id)
            if any(facts[ref].state == "OPEN" for ref in refs):
                # A Ship now head merged while its fix waits as a draft for it (#4212 review):
                # its agent hears now, once, rather than when nothing is left open.
                fresh = [
                    ref
                    for ref in refs
                    if facts[ref].state == "MERGED" and ref not in entry.get("merged_pulls", ())
                ]
                if entry.get("merged_now") and self._shipped_merged(work_id, entry, fresh):
                    entry.pop("merged_now", None)
                    await self._ask_live_check(work_id, entry, policy, fresh)
                # A split keeps its source a draft, and opens its new pull request as one,
                # while the press runs (#4559 review): that press is what this waits on.
                drafts = [ref for ref in refs if facts[ref].state == "OPEN"]
                return self._ship_under_way(drafts) or "only drafts are open"
            # A merge seen live is kept through a failed read or a pull request still open,
            # until a look finds the Work with nothing open (#3141).
            if entry.pop("merged_now", None):
                await self._ask_live_check(
                    work_id, entry, policy, [r for r in refs if facts[r].state == "MERGED"]
                )
            return "no open pull request"
        # A pull request that left the Work's offer (closed, landed, a draft again) leaves the
        # merge queue too.
        self._leave(work_id, keep=open_pulls)
        # Before any hold is chosen, so every pull request is read and timed, not only the
        # first one holding the Work (#5536 design review).
        await self._read_required(work_id, entry, policy, facts, open_pulls)
        try:
            reason = await self._hold_reason(
                work_id, entry, policy, facts, open_pulls, tell_untested, finals
            )
        except ProofUnreadable:
            reason = PROOF_UNREADABLE
        reason = reason or self._release_gap(work_id, entry, facts, open_pulls)
        if finals and not policy.auto_release:
            finals = final_review.withdraw(self.final_pool, work_id, finals)
        prior = final_review.partial(self.final_pool, work_id, facts) if self.final_pool else None
        if (
            shared
            and not (finals or prior)
            and not reason
            and (grouped or not all(self._light_now(policy, p) for p in active))
        ):
            inputs = work_review.stored_inputs(grouped) if grouped else {}
            if (
                not grouped
                or grouped["membership"] != members.revision
                or grouped["verdict"] != "pass"
                or grouped["phase"] != "done"
                or any(inputs.get(p.ref, {}).get("head") != p.head for p in active)
            ):
                reason = "Waiting for one review of the current Work"
        sayable = bool(entry.pop(PRE_REVIEW_SAYABLE, None))
        verdicts = {ref: self._verdict_at(ref, facts[ref].head) for ref in open_pulls}
        if finals or prior:
            entry.pop("asked", None)
            for ref, row in finals.items():
                if facts[ref].behind:
                    self._tell(
                        work_id,
                        entry,
                        "final-base:" + row["report"],
                        f"AgentDeck: {ref} needs a base update. Follow the final review task "
                        "and repeat the report and checks. Stop on unsafe conflicts.",
                    )
            for ref in open_pulls:
                if facts[ref].checks == "red":
                    # A review-only repository skips its checks above, but ``_merge_one`` merges
                    # nothing red (#5678). ``final_review.proof`` ends an approval under way.
                    self._tell_red(work_id, entry, facts[ref], final=True)
                    reason = reason or f"{ref}'s checks are red at {facts[ref].head[:12]}"
            reason = reason or await self._release_moved(work_id, entry, facts)
            diffs = {}
            approval = await final_review.ready(
                self, work_id, policy, facts, finals, reason, prior, diffs
            )
            if not (approval or reason) and policy.auto_release:
                # Every finding fixed: a passed review would merge here with no press (#5738).
                approval = final_review.release(self.final_pool, work_id, finals)
            if not approval and sayable:
                # Each one by itself, whatever holds the others, once the agent's turn is over.
                # Also while a pass is announced: that message asks for no tests of a final
                # report, so leaving this to it would lose the call.
                for ref, row in finals.items():
                    await self._tell_untested(work_id, entry, policy, facts[ref], row)
                    await self._tell_unconfirmed(work_id, entry, policy, facts[ref], row, diffs)
            if not approval:
                if any(facts[r].mergeable == "UNKNOWN" for r in open_pulls):
                    self._look_soon(work_id, MERGEABLE_SETTLE_S)
                self._leave(work_id)
                entry["waiting_tests"] = True
                return reason or final_review.WAITING
            verdicts = {ref: replace(approval, verdict=v) for ref, v in verdicts.items()}
        reviewed = not (finals or prior) and all(
            review_history.passed(verdict) for verdict in verdicts.values()
        )
        # The diff each open pull request's pass is for ("" with none), which a press covers.
        digests = {
            ref: str(verdict.data.get("digest") or "")
            if not (finals or prior) and review_history.passed(verdict)
            else ""
            for ref, verdict in verdicts.items()
        }
        for ref in open_pulls:
            if self._light_now(policy, facts[ref]):
                # A light pull request has no reviewer's pass (#4399): its own diff's digest,
                # stored with its decision, is what a press covers.
                reviewed_light = self.ports.light.answer_at(ref, facts[ref].head)
                if reviewed_light.get("verdict") == "pass":
                    digests[ref] = str(reviewed_light.get("digest") or "")
        if not policy.auto_release and entry.get("asked"):
            # A held press takes its CI fix's pass as its own (#4574), before the check below
            # compares the press with the diffs passed now.
            held_rows = _asked_pulls(entry) or {}
            for ref in _held_for_fix(entry):
                if ref in digests and digests[ref]:
                    row = held_rows[ref]
                    row.update(digest=digests[ref], head=facts[ref].head)
                    row.pop("held", None)
                    log.info("work-release: %s: %s's CI fix passed; press stands", work_id, ref)
            if reviewed and not _held_for_fix(entry) and not _press_stands(entry, digests):
                # Reviewed again at a diff the person never pressed Merge for (#3175).
                log.info("work-release: %s: the diff changed since Merge was pressed", work_id)
                entry.pop("asked", None)
            else:
                # Read by the Work's line: a press waiting on its review or re-test (#3175,
                # #3320).
                entry["press_waits"] = True
        if (
            _failed_read(reason)
            and not reason.endswith(DIGEST_UNREADABLE)  # the head moved off the Ready one
            and awaiting is not None
        ):
            entry["awaiting_merge"] = awaiting  # a failed read is no answer either
            if bases is not None:
                entry["awaiting_bases"] = bases
        if reason:
            entry["pull_waits"] = await self._pull_waits(
                work_id, policy, facts, open_pulls, entry.get(PENDING_SEEN), entry
            )
            if sayable:
                self._tell_pre_review(work_id, entry, policy, facts, open_pulls)
            return await self._queue_hold(work_id, entry, policy, facts, reason)
        if any(facts[ref].mergeable == "UNKNOWN" for ref in open_pulls):
            # GitHub is still working its answer out, so whether this merges is not known
            # yet: one more look once it has (#4217).
            self._look_soon(work_id, MERGEABLE_SETTLE_S)
        if not (finals or prior) and not policy.auto_release and not _press_stands(entry, digests):
            # The Work page reads this as Ready for merge (#2960). Not in line until pressed.
            self._leave(work_id)
            entry["awaiting_merge"] = {ref: facts[ref].head for ref in open_pulls}
            # Which branch each merges into, so a push there looks again (#4217).
            entry["awaiting_bases"] = {ref: facts[ref].base for ref in open_pulls}
            heads = [f"{ref}@{facts[ref].head[:12]}" for ref in open_pulls]
            self._ready(work_id, entry, f"ready:{','.join(heads)}", heads)
            return AWAITING_MERGE
        if moved := await self._release_moved(work_id, entry, facts):
            return await self._queue_hold(work_id, entry, policy, facts, moved)
        first = [ref for ref in open_pulls if facts[ref].repository in policy.review_only]
        rest = [ref for ref in open_pulls if ref not in first]
        said: list[str] = []
        for tier in (first, rest):
            if not tier:
                continue
            landed = True
            for ref in tier:
                done, line = await self._merge_one(
                    work_id, entry, policy, facts[ref], verdicts[ref], members
                )
                said.append(line)
                landed = landed and done
                if shared and not done:
                    break
            if not landed:
                if tier is first and rest:
                    said.append("the rest wait for the reviewer's repository to merge first")
                break
        else:
            # Everything this pass was for has landed: any update was for these pull requests.
            # The press stays only for a draft it covered that is still open (#3320 D6), which
            # then merges unchanged with no second press; any other draft waits for its own.
            covered = _asked_pulls(entry) or {}
            if not any(
                facts[ref].state == "OPEN"
                for ref in covered
                if ref in facts and ref not in open_pulls  # these just merged
            ):
                entry.pop("asked", None)
            for key in (
                "asked_cleared",
                "updated",
                "update_at",
                DOC_UPDATES,
                "unlanded",
                "press_waits",
            ):
                entry.pop(key, None)
            if not any(facts[ref].state == "OPEN" for ref in refs if ref not in open_pulls):
                # Nothing is left open, not even a draft next step: the Work merged (#3141).
                entry.pop("merged_now", None)
                merged = [ref for ref in refs if facts[ref].state == "MERGED"]
                await self._ask_live_check(
                    work_id, entry, policy, [*merged, *open_pulls], landed=merged
                )
            elif self._shipped_merged(work_id, entry, open_pulls):
                # A draft is left open: only a Ship now head whose fix waits as that draft is
                # told now (#4212 review); its merge event then finds it asked already.
                entry.pop("merged_now", None)
                await self._ask_live_check(work_id, entry, policy, open_pulls, landed=())
        return "; ".join(said)

    async def _release_diff_changed(self, work_id: str, entry: dict, pull: Pull) -> str:
        """Why an epic's release must not merge on its pass, or "" (#5239).

        A pass is kept by head, and a pull request retargeted to another base keeps its head
        while its diff changes. For an epic's release, which squashes everything since its
        base, the diff is read again right before the merge and must still be the one the
        pass names. A pass with no digest (an owner's acceptance) is the owner's call."""
        ref = pull.ref
        verdict = self._verdict_at(ref, pull.head)
        passed = str((verdict.data if verdict is not None else {}).get("digest") or "")
        if not passed:
            return ""
        current = await self.ports.digest(ref, pull.head)
        if not current:
            return f"{ref}'s diff at {pull.head[:12]} could not be read to check its release"
        if current == passed:
            return ""
        self._tell(
            work_id,
            entry,
            f"release-diff:{ref}@{pull.head[:12]}",
            f"AgentDeck: {ref}'s diff at {pull.head[:12]} is no longer the diff its review"
            " passed (was its base changed?), so the deck will not merge it. Check its base,"
            " then ask for a new review of this head.",
        )
        return f"{ref}'s diff changed since its review passed"

    async def _epic_rule(
        self, work_id: str, entry: dict, policy: Policy, facts: dict[str, Pull], offered: list[str]
    ) -> Policy:
        """``policy`` as an epic branch changes it for this look (#5260, owner's word on #5236).

        An epic's release (an ``epic/<n>`` head) waits for a person's Merge even where the
        project merges on its own. Otherwise, where a Work would wait for one, it merges on its
        own when each offered pull request that waits is a part of its opted-in epic
        (``_part_problem``), not a fork's, and the rest are in repositories that merge on
        their own. Only where the merge style is ``merge``: a part lands by fast-forwarding its
        branch to its head, its own commits kept (#5260 design). Anything unread leaves the
        press as it was."""
        entry.pop(EPIC_PARTS, None)
        entry.pop(RELEASE_WAITS, None)
        if any(EPIC_BRANCH.fullmatch(facts[ref].head_branch or "") for ref in offered):
            if policy.auto_release:
                entry[RELEASE_WAITS] = True
                return replace(policy, auto_release=False)
            return policy
        if policy.auto_release or policy.merge_method != "merge" or not offered:
            return policy
        waiting = [ref for ref in offered if facts[ref].repository not in policy.auto_release_repos]
        for ref in waiting:
            pull = facts[ref]
            # A light head merges on its bench with no reviewer's pass, which a part needs:
            # it keeps its press (#5260 helper checks).
            if pull.cross:
                return policy  # a fork's head is merged through its pull request, on a press
            if self._light_on(policy, pull) and not review_history.passed(
                self._verdict_at(ref, pull.head)
            ):
                return policy
            if await self._part_problem(work_id, pull, strict=False):
                return policy
        entry[EPIC_PARTS] = waiting
        return replace(policy, auto_release=True)

    async def _part_problem(self, work_id: str, pull: Pull, *, strict: bool) -> str:
        """Empty when ``pull`` merges into its epic branch with no press (#5260), else why not.

        It must target ``epic/<n>`` of its Work's opted-in epic, which alone owns that branch
        there (read live); GitHub must not read it blocked by a missing check or approval; and
        its standing pass must be one that may merge on its own (``_pass_problem``). With no
        pass yet, ``strict`` False lets it through: the look's hold waits for one first."""
        if not epic_branch(pull.base) or pull.merge_state == "BLOCKED":
            return f"it is not into an epic branch, or GitHub reads it {pull.merge_state}"
        check = self.ports.epic_part
        if check is None:
            return "this deck reads no epic"
        issue = _ref_of(work_id)
        try:
            problem = await check(
                issue.partition("#")[0],
                int(issue.partition("#")[2]),
                pull.base.strip(),
                pull.repository,
            )
        except Exception as exc:  # noqa: BLE001 - unread is no part
            problem = f"its epic could not be read ({type(exc).__name__})"
        if problem:
            return problem
        return await self._pass_problem(work_id, pull, strict=strict)

    async def _pass_problem(self, work_id: str, pull: Pull, *, strict: bool) -> str:
        """Empty when ``pull``'s standing pass at its head may merge a part with no press (#5260
        design review), else why not: a reviewer's own pass of a known diff, by the deck's own
        reviewer, by a login holding Release now, or by the deck's ``[reviewers]`` account on a
        review the deck asked for (#4187). A Merge press, a Ship now pass and an owner's
        acceptance are a person's word for a press, not a review: their Work waits for one,
        which ``_press_stands`` still checks. A carry keeps its first verdict's ``by``."""
        from .poller_engine.authorization import Tier

        verdict = self._verdict_at(pull.ref, pull.head)
        if not review_history.passed(verdict):
            return "it has no review pass yet" if strict else ""
        data = verdict.data or {}
        if verdict.kind != review_history.PASS or not data.get("digest"):
            return "its pass is an acceptance, not a review of its diff"
        if data.get("by") == PRESS_BY or data.get("note") == review_history.SHIP_NOTE:
            return "its pass is a press"
        by = str(data.get("by") or "")
        if not by:
            return ""
        if await self._holds(work_id, by, Tier.RELEASE):
            return ""
        # The #4187 exception as ``_answers_deck_ask`` decides it, Work tier included, at the
        # head the deck asked about: revoking that login's Work tier ends it here too.
        history = self._history(pull.ref)
        for head in _carry_chain(history, verdict):
            if await self._answers_deck_ask(work_id, by, [pull.ref], head):
                return ""
        return f"its pass is {by}'s, who holds no Release tier"

    async def _merge_one(
        self, work_id: str, entry: dict, policy: Policy, pull: Pull, authorized, members=None
    ) -> tuple[bool, str]:
        """Merge one pull request now if it is mergeable; ``(merged, what happened)``."""
        ref, key = pull.ref, f"{pull.ref}@{pull.head[:12]}"
        if pull.conflicting:
            self._tell_conflict(work_id, entry, pull)
            return False, f"{ref} conflicts"
        if pull.checks == "red":
            self._tell_red(work_id, entry, pull)
            return False, f"{ref}'s checks are red"
        queued = pull.repository not in policy.review_only
        if (entry.get("unlanded") or {}).get(ref) == pull.head:
            # The deck gave up updating this head (#3033): back in line only with a new one.
            return False, f"{ref} is behind its base; its agent merges the base in"
        if queued:
            # One pull request per repository at a time (#3022): only the first in line is
            # brought up to its base and re-tested, so each merge costs one re-test, not one
            # per reviewed pull request waiting behind it.
            place, size = self._join(work_id, pull.repository, ref)
            ahead = self.store.queues.get(pull.repository) or []
            while place > 1 and ahead and not self.handles(str(ahead[0].get("work") or "")):
                # Nothing evaluates a Work the deck stopped releasing: it would hold the line.
                self._leave(str(ahead[0].get("work") or ""))
                place, size = self._join(work_id, pull.repository, ref)
            if place > 1:
                # Its mark: once it is first, however it got there, the next job or chat move
                # looks at it again (#3034).
                queued = entry.setdefault("queued", [])
                if ref not in queued:
                    queued.append(ref)
                return False, f"{ref} is in the merge queue, {place} of {size}"
        if pull.behind_by is None and pull.merge_state != "BEHIND":
            # Whether it is up to date could not be read: never taken as "it is".
            return False, f"{ref} could not be compared with its base"
        if pull.behind:
            if (entry.get("updated") or {}).get(ref) == pull.head:
                return await self._unlanded(work_id, entry, pull, queued)
            if self._light_now(policy, pull):
                # Saved before the update (#4399, rule 6): the head GitHub makes from this one
                # is proven the deck's, so the release decides and benches it without the
                # agent, even when the deck stops before ``updated`` below is written.
                try:
                    noted = await self.ports.light.updating(ref, pull.head)
                except Exception:  # noqa: BLE001
                    log.warning("work-release: light update of %s unread", ref, exc_info=True)
                    noted = False
                if not noted:
                    self._look_later(work_id, LIGHT_UNREAD_S)
                    return False, f"{ref}'s light review could not be read before its update"
            if await self.ports.update_branch(ref):
                # Written only once it worked, so a failed update is tried again.
                entry.setdefault("updated", {})[ref] = pull.head
                entry.setdefault("update_at", {})[ref] = [self.ports.clock(), 1]
                self._look_later(work_id, UPDATE_GRACE_S)
                # Its re-test is what it waits on now: a finished job looks again.
                entry["waiting_tests"] = True
                if queued:
                    self._round(pull.repository, ref)
                # No message (#4253): the new head's CI is what the merge waits on, and where a
                # verification job proves it, the deck runs the Work's last one again there
                # itself once the head lands (``_rerun``), telling the chat only when it cannot.
            else:
                self._leave(work_id, refs=[ref])
                self._tell(
                    work_id,
                    entry,
                    f"update-failed:{key}",
                    f"AgentDeck: {ref} is behind its base and the deck could not update"
                    " it (a conflict or a protected branch). Merge the base in, verify,"
                    " push, and mark it ready again.",
                )
                return False, f"{ref} is behind its base"
            # The Work page's "Merge armed" line reads this until the new head shows (#3869).
            return False, f"{ref} is behind its base; the deck merged the base in for a re-test"
        # In a light-review repository, a head with no review pass merges only through the
        # light check (#4401 review), read again right here, and GitHub merges exactly this
        # head (``sha``, rule 3).
        final = isinstance(authorized, final_review.Approval)
        candidate = final and "generation" in authorized.members[ref]
        light = (
            not candidate
            and self._light_on(policy, pull)
            and not review_history.passed(self._verdict_at(ref, pull.head))
        )
        if light:
            try:
                go, why = await self.ports.light.before_merge(work_id, ref, pull.head)
            except Exception:  # noqa: BLE001 - never merged on a guess
                log.warning("work-release: light check of %s failed", ref, exc_info=True)
                go, why = False, f"{ref}'s light check before the merge failed"
            if not go:
                return False, why
        late = await self.waits.late_part(work_id, entry, pull)
        if late:
            return False, late
        epic = bool(EPIC_BRANCH.fullmatch(pull.head_branch))
        part = ref in (entry.get(EPIC_PARTS) or ())
        if epic or part:
            changed = await self._release_diff_changed(work_id, entry, pull)
            if changed:
                return False, changed
        if part:
            # A final approval stands in for the reviewer's pass a part needs (#5738).
            why = await self._part_problem(work_id, pull, strict=not candidate)
            if why:
                return False, f"{ref} does not merge without a press: {why}"
        if self.validate_review and not candidate:
            verdict = authorized.verdict if final else authorized
            if review_history.passed(verdict):
                if not await self.validate_review(ref, pull.head):
                    return False, f"{ref} is waiting for review validation"
            elif not light or not self._light_now(policy, pull):
                return False, f"{ref} needs a review pass"
            if self._verdict_at(ref, pull.head) != verdict:
                return False, f"{ref}'s review changed before merge"

        async def validate_final(target, head):
            if (
                not candidate
                and self.validate_review
                and not await self.validate_review(target, head)
            ):
                return False
            return await final_review.proofs_current(self, work_id, policy, authorized)

        guard = (
            {
                "guard": (
                    self.review_pool or self.admission,
                    authorized,
                    light,
                    pull.base,
                    validate_final if final else self.validate_review,
                    work_id,
                    members,
                )
            }
            if self.review_pool or self.admission
            else {}
        )
        if part:
            outcome, words = await self.ports.merge(
                ref, policy.merge_method, pull.head, part=pull.base, **guard
            )
        else:
            outcome, words = await self.ports.merge(
                ref,
                policy.merge_method,
                pull.head,
                **guard,
                **({"epic": pull.base or "?"} if epic else {}),
            )
        if outcome == LANDED:
            # GitHub marks it merged once it reads the push (#5260); a look then finds it so.
            self._leave(work_id, refs=[ref])
            self._look_later(work_id, MERGEABLE_SETTLE_S)
            return False, f"{ref} landed in {pull.base}; GitHub does not read it as merged yet"
        if outcome in (MERGED, ALREADY_MERGED):
            self._leave(work_id, refs=[ref])
            await self._reread(ref, entry)
        if outcome == MERGED and light:
            with contextlib.suppress(Exception):
                await self.ports.light.merged(ref, pull.head)
        if outcome == MERGED:
            log.info("work-release: merged %s at %s (Work %s)", ref, pull.head[:12], work_id)
            return True, f"{ref} merged at {pull.head[:12]}"
        if outcome == ALREADY_MERGED:
            return True, f"{ref} was already merged"
        # Out of line, so the next one goes; the next event puts it back at the end.
        self._leave(work_id, refs=[ref])
        self._tell(
            work_id,
            entry,
            f"merge:{key}",
            f"AgentDeck: GitHub refused to merge {ref} at {pull.head[:12]}"
            f" ({words.strip()[:300] or 'no reason given'}). The deck tries again on the next"
            " event; fix what holds it, or merge it by hand.",
        )
        return False, f"GitHub refused to merge {ref}"

    async def _reread(self, ref: str, entry: dict) -> None:
        """Have ``ref``'s cached row read again once after its merge (#5032), kept in the
        Work's ``reread`` so later looks read nothing more; a failure only leaves it to the
        overview's backfill."""
        if ref in (entry.get("reread") or ()):
            return
        if self.admission and not self.review_pool:
            self.admission.merged(ref)
        # Kept with or without the port: it is also the deck's record that this one merged,
        # which a later look believes over a lagging open read (#5215).
        _saw_merge(entry, ref)
        if self.ports.reread_pull is None:
            return
        try:
            await self.ports.reread_pull(ref)
        except Exception:  # noqa: BLE001 - the merge stands; the row is only late
            log.warning("work-release: row of merged %s not read again", ref, exc_info=True)

    async def _unlanded(
        self, work_id: str, entry: dict, pull: Pull, queued: bool
    ) -> tuple[bool, str]:
        """The deck updated this head and GitHub still shows it, behind (#3033).

        ``gh pr update-branch`` can answer success and never move the branch: #3027 kept its
        one commit for hours, first in line, and every merge behind it waited. After
        ``UPDATE_GRACE_S`` the update is asked for once more; after a second grace with no move
        the pull request leaves the line and its agent is told to merge the base in itself
        (operator decision: retry once, then drop). Looked at again when a job moves, as nothing
        else would come by.
        """
        ref, key = pull.ref, f"{pull.ref}@{pull.head[:12]}"
        entry["waiting_tests"] = True
        record = (entry.get("update_at") or {}).get(ref)
        at, tries = record if isinstance(record, list) and len(record) == 2 else (None, 1)
        now = self.ports.clock()
        if at is None:
            # Updated before this was kept (or by a deck that kept no time): start the grace now.
            entry.setdefault("update_at", {})[ref] = [now, int(tries or 1)]
            self._look_later(work_id, UPDATE_GRACE_S)
            return False, f"{ref} is behind its base; GitHub has not shown the update yet"
        if now - float(at) < UPDATE_GRACE_S:
            self._look_later(work_id, UPDATE_GRACE_S - (now - float(at)))
            return False, f"{ref} is behind its base; GitHub has not shown the update yet"
        if int(tries or 1) < UPDATE_TRIES and await self.ports.update_branch(ref):
            entry.setdefault("update_at", {})[ref] = [now, int(tries or 1) + 1]
            self._look_later(work_id, UPDATE_GRACE_S)
            log.info("work-release: updating %s again: its head stayed at %s", ref, pull.head[:12])
            return False, f"{ref} is behind its base; the deck asked GitHub to update it again"
        entry.pop("waiting_tests", None)
        (entry.get("update_at") or {}).pop(ref, None)
        entry.setdefault("unlanded", {})[ref] = pull.head
        if queued:
            self._leave(work_id, refs=[ref])
        self._tell(
            work_id,
            entry,
            f"update-unlanded:{key}",
            f"AgentDeck: {ref} is behind its base and the deck's update of it never landed on"
            f" GitHub (the head is still {pull.head[:12]})"
            + (", so it left the merge queue and the next pull request goes" if queued else "")
            + ". Merge the base in yourself, verify, push, and mark it ready again.",
        )
        return False, f"{ref} is behind its base; the deck's update never landed"

    def _look_soon(self, work_id: str, delay: float) -> None:
        """``_look_later``, unless a timed look at this Work is already held (#4217): that look
        reads the merge answers too, and a shorter one must not replace a longer one."""
        if work_id not in self._timers:
            self._look_later(work_id, delay)

    def _look_later(
        self,
        work_id: str,
        delay: float,
        slot: str = "",
        run: Callable[[str], Awaitable[object]] | None = None,
    ) -> None:
        """Evaluate this Work again after ``delay`` seconds, once (#3033 review).

        A ``slot`` holds a timer of its own beside the Work's main one (#4847), so a look
        that must come by a given time is neither replaced nor held back by another.

        Nothing else comes by on a quiet deck: the pull requests behind it are green and run no
        jobs, so a job moving is no clock. A later call replaces the earlier timer; a restart
        loses it, and the start's look at every reviewed Work sets it again.
        """
        key = f"{work_id}\x00{slot}" if slot else work_id
        old = self._timers.pop(key, None)
        if old is not None:
            with contextlib.suppress(Exception):
                old.cancel()  # type: ignore[attr-defined]

        async def look() -> None:
            self._timers.pop(key, None)
            try:
                await (run or self.evaluate)(work_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("work-release: a timed look at %s failed", work_id, exc_info=True)
                await self._retry_raised_look(work_id)

        delay = max(1.0, float(delay))
        if self.ports.later is not None:
            self._timers[key] = self.ports.later(delay, look)
            return
        loop = asyncio.get_running_loop()

        def fire() -> None:
            task = loop.create_task(look(), name=f"work-release-look:{work_id}")
            self._looks.add(task)  # held, so the running look is not collected
            task.add_done_callback(self._looks.discard)

        self._timers[key] = loop.call_later(delay, fire)

    # --- the merge queue (#3022) ---

    def _join(self, work_id: str, repository: str, ref: str) -> tuple[int, int]:
        """Put ``ref`` at the end of its repository's line unless it is in it; its place.

        A starred Work's pull goes behind the other starred ones instead (#3116).
        """
        rows = self.store.queues.setdefault(repository, [])
        for index, row in enumerate(rows):
            if row.get("pull") == ref:
                return index + 1, len(rows)
        row = {"pull": ref, "work": work_id, "at": self.ports.clock(), "rounds": 0}
        at = self._starred_place(rows) if self.ports.starred(work_id) else len(rows)
        rows.insert(at, row)
        self.store.put_queues()
        return at + 1, len(rows)

    def _starred_place(self, rows: list[dict]) -> int:
        """Where a starred Work's pull goes in ``rows``: behind every starred Work's, but never
        before the first in line, which may already be being brought up to its base (#3116)."""
        at = 1 if rows else 0
        for index, row in enumerate(rows):
            if index and self.ports.starred(str(row.get("work") or "")):
                at = index + 1
        return at

    def star(self, work_id: str) -> None:
        """Move a newly starred Work's queued pulls up behind the starred ones (#3116)."""
        changed = False
        for rows in self.store.queues.values():
            mine = [row for index, row in enumerate(rows) if index and row.get("work") == work_id]
            if not mine:
                continue
            rest = [row for row in rows if row not in mine]
            at = self._starred_place(rest)
            moved = rest[:at] + mine + rest[at:]
            if moved != rows:
                rows[:] = moved
                changed = True
        if changed:
            self.store.put_queues()

    def _round(self, repository: str, ref: str) -> int:
        """Count one more update of the first in line; the round it is now on."""
        for row in self.store.queues.get(repository) or []:
            if row.get("pull") == ref:
                row["rounds"] = int(row.get("rounds") or 0) + 1
                self.store.put_queues()
                return row["rounds"]
        return 0

    def _leave(
        self, work_id: str, *, refs: Iterable[str] | None = None, keep: Iterable[str] = ()
    ) -> None:
        """Take this Work's pull requests out of line: ``refs``, else all but ``keep``.

        A Work that becomes first in its line is evaluated once the caller's lock is let go,
        since nothing else would bring it up to its base.
        """
        named = None if refs is None else set(refs)
        kept = set(keep)
        changed = False
        for rows in self.store.queues.values():
            first = rows[0].get("work") if rows else None
            remaining = [
                row
                for row in rows
                if row.get("work") != work_id
                or row.get("pull") in kept
                or (named is not None and row.get("pull") not in named)
            ]
            if len(remaining) == len(rows):
                continue
            changed = True
            rows[:] = remaining
            if rows and rows[0].get("work") != first:
                self._wakes.add(str(rows[0].get("work") or ""))
        if changed:
            self.store.put_queues()

    def _first(self, work_id: str) -> list[str]:
        """This Work's pull requests that are first in their line."""
        return [
            str(rows[0].get("pull"))
            for rows in self.store.queues.values()
            if rows and rows[0].get("work") == work_id
        ]

    async def _queue_hold(
        self, work_id: str, entry: dict, policy: Policy, facts: dict[str, Pull], reason: str
    ) -> str:
        """What a held Work's place in line becomes; the reason, with its place.

        A pull request that needs a new review or bench pass at its head leaves at once
        (``NEEDS_PASS``), whatever its checks say. Otherwise it keeps its place only while it
        waits on its own tests or turn (the first in line re-testing after an update), on
        GitHub's checks, or on an unreadable label. A failed
        re-test, or anything else that stops it (no pass at the head, a draft), takes it
        out of line and the next one goes (operator decision).
        """
        needs = entry.pop(NEEDS_PASS, None) or []
        if needs:
            # One rule for every head that needs a new pass, reviewed or light (#4401 review):
            # out of line at once, as no pending check can bring that pass.
            self._leave(work_id, refs=list(needs))
        places = self.store.place(work_id)
        if not places:
            return reason
        checked = [
            facts[pull]
            for pull, *_ in places
            if pull in facts
            and facts[pull].repository not in policy.review_only
            and facts[pull].checks == "pending"
        ]
        # Every offered pull request, not only those in line (#5552 review): one not yet in
        # line past its grace keeps the Work from releasing, so its siblings' places go too.
        overdue = [
            pull
            for pull in facts.values()
            if pull.state == "OPEN"
            and pull.repository not in policy.review_only
            and self._required_overdue(entry, pull)
        ]
        if overdue:
            # A required check unreported (or unknown) past its grace waits on a push or a
            # person (#5536): out of line, so the next Work goes. Its agent hears it from
            # ``_read_required``; it joins the end again once its checks report green.
            self._leave(work_id)
            return reason
        seen = entry.get(PENDING_SEEN) or {}
        # Only the pull request the hold itself names as never reported (#4976 helper checks):
        # a Work busy or waiting on its own tests is held by that, not by its CI.
        stuck = [
            pull
            for pull in checked
            if reason.startswith(f"{pull.ref}'s checks are pending at ")
            and reason.endswith(CHECKS_NEVER_REPORTED)
            and self._checks_stuck(pull, seen)
        ]
        if stuck:
            # Checks that never reported wait on a person (#4328), so one held first in line
            # held every pull request behind it for good (#4975): out of line, the next goes,
            # and it joins the end again once its checks report green. The Work's other pull
            # requests leave too (#4976 review): its hold names the stuck one, so a sibling
            # first in another repository's line would hold that line instead.
            self._leave(work_id)
            for pull in stuck:
                self._tell(
                    work_id,
                    entry,
                    f"queue-stuck:{pull.ref}@{pull.head[:12]}",
                    f"AgentDeck: {pull.ref}'s checks have read pending for over an hour at"
                    f" {pull.head[:12]}, so it left the merge queue and the next pull request"
                    " goes. Its CI likely lost the status that ends it: ask the owner to"
                    " re-run that CI or merge it by hand. Once its checks report green it"
                    " joins the end of the queue.",
                )
            return reason
        pending = bool(checked)
        waiting = entry.get("waiting_tests") or entry.get("waiting_turn")
        unreadable = _failed_read(reason)
        # Waiting for its carried pass keeps only that pull request's place (#5526).
        carrying = list(entry.get(WAITING_CARRY) or {})
        if not (waiting or pending or unreadable):
            self._leave(work_id, keep=carrying)
            if not carrying:
                return reason
        if entry.get("waiting_tests") and self.ports.failed_heads is not None:
            first = [pull for pull in self._first(work_id) if pull in facts]
            if first:
                try:
                    red = {sha.lower() for sha in await self.ports.failed_heads(work_id)}
                except ProofUnreadable:
                    return PROOF_UNREADABLE
                for pull in first:
                    head = facts[pull].head
                    if any(same_commit(sha, head) for sha in red):
                        self._leave(work_id, refs=[pull])
                        self._tell(
                            work_id,
                            entry,
                            f"queue-red:{pull}@{head[:12]}",
                            f"AgentDeck: {pull}'s verification failed at {head[:12]}, so it"
                            " left the merge queue and the next pull request goes. Fix it,"
                            " push, and mark it ready again; once reviewed and green it joins"
                            " the end of the queue.",
                        )
        places = self.store.place(work_id)
        said = [f"merge queue {place} of {size}" for _p, place, size, _r in places]
        return reason + (f" ({'; '.join(said)})" if said else "")

    async def _wake_next(self, work_id: str) -> None:
        """Evaluate each Work that became first in a merge queue (#3022)."""
        while self._wakes:
            woken = self._wakes.pop()
            if not woken:
                continue
            if woken == work_id and not self._moved_up(
                work_id, self.store.works.get(work_id) or {}
            ):
                # Its own evaluation moved it up and went on as first. One that still saw it
                # behind (a reorder raced it, #3034) is looked at again.
                continue
            if not self.handles(woken):
                # A Poller card took it, say: the deck never evaluates it again, so it would
                # hold the line for good. Out, and the one behind it goes.
                self._leave(woken)
                continue
            try:
                await self.evaluate(woken)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("work-release: waking %s in the queue failed", woken, exc_info=True)

    def queue(self, repository: str) -> list[dict]:
        """A repository's merge queue, first in line first (copies)."""
        return [dict(row) for row in self.store.queues.get(repository.lower()) or []]

    def reorder(self, repository: str, pulls: list[str]) -> list[dict]:
        """Put a repository's line in the order a person asked for (#3022).

        ``pulls`` names pull requests (``owner/repo#n`` or ``#n``) in their new order; the ones
        it leaves out keep their order after them. Unknown names raise ``ValueError``.
        """
        repository = repository.lower()
        rows = self.store.queues.get(repository) or []
        by_pull = {row["pull"]: row for row in rows}
        wanted: list[str] = []
        for name in pulls:
            ref = _match_in(repository, name)
            if ref not in by_pull:
                raise ValueError(f"{name} is not in {repository}'s merge queue")
            if ref not in wanted:
                wanted.append(ref)
        first = rows[0].get("work") if rows else None
        rows[:] = [by_pull[ref] for ref in wanted] + [r for r in rows if r["pull"] not in wanted]
        self.store.queues[repository] = rows
        self.store.put_queues()
        if rows and rows[0].get("work") != first:
            self._wakes.add(str(rows[0].get("work") or ""))
        return self.queue(repository)

    async def wake_first(self) -> None:
        """Evaluate the Works a reorder moved to the front."""
        await self._wake_next("")

    async def reorder_and_wake(self, repository: str, pulls: list[str]) -> list[dict]:
        """``reorder``, then ``wake_first``: the merge-queue route's one call (#4016)."""
        self.reorder(repository, pulls)
        await self.wake_first()
        return self.queue(repository)

    # --- helpers ---

    def _lock(self, work_id: str) -> asyncio.Lock:
        return self.ports.locks.setdefault(work_id, asyncio.Lock())

    def _verdict_tier(self, work_id: str, pulls: Iterable[str] = ()):
        """The tier a ``/reviewed`` needs on this Work's project, as the Poller decides it.

        Release only where a pass can merge with nobody in the loop (``auto_release``); where a
        person's Merge press still follows it, Work (#2375). #2895 asked Release everywhere, so
        every verdict of one project's Work-tier reviewer was thrown away (#3157).
        """
        from .poller_engine.authorization import Tier, required_tier
        from .poller_engine.intake import CommandKind

        policy = self.ports.policy(_repository_of(work_id))
        # Per pull request (#4172): a pass on one in a repository that merges on its own needs
        # Release there alone. With none named, every pull request of the Work, strictest first.
        named = tuple(pulls) or tuple(self.ports.pulls(work_id))
        merges = policy.auto_release or any(policy.merges_itself([pull]) for pull in named)
        tier = required_tier(CommandKind.REVIEWED.value, reviewed_merges=merges)
        return tier or Tier.RELEASE

    async def _holds(self, work_id: str, login: str, tier) -> bool:
        """Does ``login`` hold ``tier`` on this Work's project, as the Poller decides it?

        The manifest's allowlist first; otherwise GitHub's live collaborator permission at or
        above the tier's role bar (``authorization.decide``). Unreadable is not a grant.
        """
        from .poller_engine.authorization import Verdict, decide

        repository = _repository_of(work_id)
        policy = self.ports.policy(repository).authorization
        if policy is None:
            return False
        verdict = decide(policy, tier, login=login, association=None, permission=None)
        if verdict is Verdict.UNCERTAIN and self.ports.permission is not None:
            level = await self.ports.permission(repository, login)
            verdict = decide(policy, tier, login=login, association=None, permission=level)
        return verdict is Verdict.AUTHORIZED

    async def holds_work(
        self, repository: str, login: str, association: str = "", *, rules_of: str = ""
    ) -> bool:
        """Does ``login`` hold the Work tier on this switched repository (#2895 review)?

        The router asks before forwarding a person's comment to a Work's agent, as the Poller
        asks before acting on a ``/claude``. The allowlist and the reviewer App first, a
        comment author with no relationship to the repository refused without a lookup, then
        GitHub's live permission against the role bar. Unreadable is not a grant.
        ``rules_of`` names the repository whose project's allowlist and role bar apply, when
        ``repository`` is in no project (#5315); the permission read stays ``repository``'s.
        """
        from .poller_engine.authorization import Tier, Verdict, decide

        policy = self.ports.policy((rules_of or repository).lower()).authorization
        if policy is None:
            return False
        verdict = decide(policy, Tier.WORK, login=login, association=association or None)
        if verdict is Verdict.UNCERTAIN and self.ports.permission is not None:
            level = await self.ports.permission(repository.lower(), login)
            verdict = decide(
                policy, Tier.WORK, login=login, association=association or None, permission=level
            )
        return verdict is Verdict.AUTHORIZED

    def _tell_conflict(self, work_id: str, entry: dict, pull: Pull) -> None:
        """Tell the agent once per head that ``pull`` conflicts, and take it out of line."""
        self._tell(
            work_id,
            entry,
            f"conflict:{pull.ref}@{pull.head[:12]}",
            CONFLICT_TEXT.format(ref=pull.ref, head=pull.head[:12])
            + (SHIP_CONFLICT_TEXT if self._shipped_head(pull) else ""),
        )
        self._leave(work_id, refs=[pull.ref])

    def _shipped_head(self, pull: Pull) -> bool:
        """Whether ``pull``'s head stands on a Ship now pass (``ship_pass_head``)."""
        return bool(review_history.ship_pass_head(self._history(pull.ref), pull.head))

    def _tell_red(self, work_id: str, entry: dict, pull: Pull, *, final=False) -> None:
        """Tell the Work's agent once per head that its pull request's checks failed."""
        text = (
            f"AgentDeck: {pull.ref}'s GitHub checks failed at {pull.head[:12]}, so it will not"
            " merge."
            + (
                " Follow the final review task. Only make small, safe fixes and repeat "
                "the report and checks. Do not start a review."
                if final
                else " Fix them, push, and mark it ready again."
            )
        )
        if pull.ref in (_asked_pulls(entry) or {}) and self._holds_fixes():
            text += RED_PRESS_TEXT
        self._tell(work_id, entry, f"red:{pull.ref}@{pull.head[:12]}", text)
        self._leave(work_id, refs=[pull.ref])

    async def _tell_beside(self, work_id, entry, policy, facts, finals) -> None:
        """Say what each standing final report lacks while another pull request ends the look
        before ``_hold_reason`` (#5731): that one is a draft, or has no report or final task.

        The same holds as there keep it quiet, and only a report still to be told of its
        checklist leaves a mark that brings the Work back when a job or a check moves.
        """
        standing = {r: row for r, row in finals.items() if row.get("report") and not facts[r].draft}
        if not standing:
            return
        for mark in ("waiting_turn", "waiting_tests", "waiting_checks"):
            entry.pop(mark, None)
        if self._ship_under_way(facts):
            return
        if self.ports.busy(work_id):
            entry["waiting_turn"] = True
            return
        for ref, row in standing.items():
            await self._tell_untested(work_id, entry, policy, facts[ref], row, beside=True)
            await self._tell_unconfirmed(work_id, entry, policy, facts[ref], row, beside=True)
            if not row.get("checked") and _checklist_key(row) not in entry.get("told", ()):
                entry["waiting_tests"] = True
                if facts[ref].checks == "pending":
                    entry["waiting_checks"] = True

    async def _spec_only(self, work_id, policy) -> bool:
        """Whether the issue is labelled spec-only, or its labels cannot be read."""
        if not policy.spec_only_label or self.ports.issue_labels is None:
            return False
        labels = await self.ports.issue_labels(work_id)
        return labels is None or policy.spec_only_label.casefold() in labels

    async def _tell_untested(self, work_id, entry, policy, pull, row, beside=False) -> None:
        """Tell the Work's agent which tests no run counts for, each once per final report."""
        told = entry.setdefault("told", [])
        keys = {kind: f"final-tests:{row.get('report')}:{kind}" for kind in FINAL_TESTS}
        asked = [kind for kind, key in keys.items() if key in told]
        lacks = await final_review.missing(self, work_id, policy, pull, row, asked)
        if not lacks or (beside and await self._spec_only(work_id, policy)):
            return
        text = FINAL_TESTS_TEXT.format(
            ref=pull.ref,
            head=pull.head[:12],
            what=" and ".join(FINAL_TESTS[k][0] for k in lacks),
            how=" ".join(FINAL_TESTS[k][1] for k in lacks),
        )
        if self._tell(work_id, entry, keys[lacks[0]], text):
            told += [keys[kind] for kind in lacks[1:]]

    async def _tell_unconfirmed(
        self, work_id, entry, policy, pull, row, diffs=None, beside=False
    ) -> None:
        """Tell the Work's agent, once per final report, that only its checklist is missing."""
        key = _checklist_key(row)
        if key in entry.get("told", ()):
            return
        if await final_review.unconfirmed(self, work_id, policy, pull, row, diffs) and not (
            beside and await self._spec_only(work_id, policy)
        ):
            text = FINAL_CHECKLIST_TEXT.format(ref=pull.ref, head=pull.head[:12])
            self._tell(work_id, entry, key, text)

    def _ready(self, work_id: str, entry: dict, key: str, heads: list[str]) -> None:
        """Ready for merge (#3199): the deck writes the evidence into the Work's summary itself
        and wakes nobody (#4253); only when it cannot is the agent asked to (``READY_TEXT``)."""
        told = entry.setdefault("told", [])
        if key in told:
            return
        refs = ", ".join(heads)
        if self.ports.note_evidence is not None:
            try:
                written = self.ports.note_evidence(work_id, EVIDENCE_TEXT.format(refs=refs))
            except Exception:  # noqa: BLE001 - the agent is asked to write it instead
                log.warning("work-release: evidence of %s not written", work_id, exc_info=True)
                written = False
            if written:
                told.append(key)
                del told[:-200]
                # Its agent hears what was added (#4306), so its next summary write keeps it.
                self._keep_note(
                    work_id,
                    f"work-release:{work_id}:evidence:{key}",
                    f"AgentDeck: {refs} is ready for merge. The deck appended this to the Work"
                    " summary's `correctness` part; keep it when you next write the summary:"
                    f" {EVIDENCE_TEXT.format(refs=refs)}",
                )
                return
        self._tell(work_id, entry, key, READY_TEXT.format(refs=refs))

    def _keep_note(self, work_id: str, note_id: str, text: str) -> bool:
        """Keep ``text`` for the Work's chat's next message, waking nothing (#4303)."""
        chat = self.ports.chat(work_id)
        if not chat or self.ports.note is None:
            return False
        try:
            return bool(self.ports.note(chat, note_id, text))
        except Exception:  # noqa: BLE001 - a note lost is a quiet pass, as before #4303
            log.warning("work-release: could not keep a note for %s", work_id, exc_info=True)
            return False

    def _tell(self, work_id: str, entry: dict, key: str, text: str) -> bool:
        """Send ``text`` to the Work's chat once per ``key``; whether it was sent now."""
        told = entry.setdefault("told", [])
        if key in told:
            return False
        chat = self.ports.chat(work_id)
        if not chat:
            return False
        if self.ports.tell(chat, f"work-release:{work_id}:{key}", text) is False:
            log.warning("work-release: could not store %s for %s", key, work_id)
            return False
        told.append(key)
        del told[:-200]
        return True

    async def _ask_live_check(
        self,
        work_id: str,
        entry: dict,
        policy: Policy,
        merged: Iterable[str],
        *,
        landed: Iterable[str] | None = None,
    ) -> None:
        """Ask the Work's agent once to check its merged change live (#3141).

        ``landed`` are the ones that merged, where ``merged`` also names a draft left open:
        only a merge ends the chat's own wait on its pull request (#4753).

        Keyed by the merged pull requests, so the deck's own merge and GitHub's event for it
        are one message. ``live_check_asked`` is what the Work's status line reads: from then
        until the agent records a result, a closed issue is not yet a person's Finish.

        A part of an epic, merged into ``epic/<n>`` or into another part's branch, is not live
        until its epic's release: it waits for that, and is asked then (#5269, ``epic_waits``).

        When the deck watches every one's deploy, it registers those waits itself and the
        request rides on them, so the chat is woken once, when the change is live (#4253).
        """
        # With what was held back before, whichever round merged it: one check of them all.
        held = entry.pop(DEFERRED, None) or {}
        refs = sorted({*merged, *held.get("pulls", ())} - set(entry.get(SETTLED) or ()))
        if not refs:
            return
        # Every pull request of this Work that merged, so a shipped head's fix counts as
        # merged whichever live check it came in (#4212 review).
        seen = entry.setdefault("merged_pulls", [])
        seen.extend(ref for ref in refs if ref not in seen)
        del seen[:-200]
        key = f"live-check:{','.join(refs)}"
        if key in (entry.get("told") or []):
            return
        # Each pull request read once (#5240 review): the epic sort and the deploy wait
        # judge the same answer, so a base read only by the wait cannot disagree.
        facts = {ref: await self._read(ref) for ref in refs}
        # Before the text is written (#5670). GitHub can read one the deck saw merge as open.
        saw = entry.get("reread") or ()
        known = [
            self._confirm_shipped(
                work_id, ref, read.head if read and (read.state == "MERGED" or ref in saw) else ""
            )
            for ref, read in facts.items()
        ]
        shipped = self._findings_left(work_id, entry, refs) if all(known) else None
        waits, unread = await self.waits.sort(work_id, refs, facts)
        self.waits.add(
            work_id,
            entry,
            {ref: wait_row(facts[ref], branch) for ref, branch in waits.items()},  # type: ignore[arg-type]
        )
        rest = [ref for ref in refs if ref not in waits]
        if unread or (rest and self.waits.outstanding(work_id, entry)):
            # Not known yet which check this is, or an earlier one is not answered: the merge
            # is kept and asked about at a later look (#5269).
            log.info("work-release: %s: live check held back (%s)", work_id, unread or "one open")
            self.waits.defer(entry, refs)
            return
        if not rest:
            # Every one merged into an epic's branch (#5238): no deploy follows any of them.
            text = _epic_part_text(refs, sorted(set(waits.values())), shipped)
            if self._tell(work_id, entry, key, text):
                self._end_merge_waits(work_id, refs if landed is None else sorted(set(landed)))
            return
        # One message for the batch (#5240 review): the rest keeps today's check, its
        # deploy wait and its close rule; an epic part beside it is named as left out.
        docs, live = await self._live_text(policy, rest, shipped)
        earlier = self.waits.earlier(entry, refs)
        if docs and earlier:  # nothing of these to check, but the earlier ones still are
            _, live = await self._live_text(policy, sorted({*rest, *earlier}), shipped)
        note = _epic_beside_text(waits) + _unread_base_text(rest, facts) + earlier_text(earlier)

        def text(waited: bool) -> str:
            return live(waited) + note

        # A docs-only merge changes nothing a deploy brings live: no wait for it (#4500).
        if not docs and await self._wait_deploys(work_id, entry, policy, rest, key, text, facts):
            entry["live_check_asked"] = {"at": self.ports.clock(), "pulls": refs + earlier}
            self.waits.asked(entry)
            return
        if self._tell(work_id, entry, key, text(False)):
            at = self.told_at(work_id, key)
            entry["live_check_asked"] = {"at": at, "pulls": refs + earlier}
            self.waits.asked(entry)
            # Only once the message is stored (#4753): one the store refused leaves the
            # chat's own merge wait to wake it.
            self._end_merge_waits(work_id, refs if landed is None else sorted(set(landed)))
        elif held:
            self.waits.defer(entry, refs)  # no chat to tell yet

    async def ask_deferred(self, work_id: str, entry: dict) -> None:
        """Ask for the live check held back until now (#5269)."""
        await self._ask_live_check(work_id, entry, self.ports.policy(_repository_of(work_id)), ())

    def told_at(self, work_id: str, key: str) -> float:
        """When the message just told under ``key`` was first stored. After a crash before the
        row was kept, the same message is told again and the store absorbs it, and its answer
        may already be recorded: the ask is as old as the message (#5269)."""
        stored = self.ports.told_at(f"work-release:{work_id}:{key}")
        return self.ports.clock() if stored is None else stored

    def released_text(self, work_id: str, refs: list[str]) -> str:
        """The live-check message of an epic part once these releases merged (#5269)."""
        policy = self.ports.policy(_repository_of(work_id))
        return _live_check_text(
            policy, refs, self._findings_left(work_id, self.store.get(work_id), refs)
        )

    async def live_recorded(self, work_id: str) -> None:
        """A live check was recorded: what it held back may be asked now (#5269)."""
        await self.waits.look(work_id)

    async def _read(self, ref: str) -> Pull | None:
        """One pull request as GitHub has it now; ``None`` unread."""
        try:
            return await self.ports.read_pull(ref)
        except Exception:  # noqa: BLE001 - unread: today's live check
            log.warning("work-release: %s unreadable", ref, exc_info=True)
            return None

    def _end_merge_waits(self, work_id: str, refs: list[str]) -> None:
        """End the chat's own waits on these merges, which the release just told it of
        (#4753): one merge, one turn."""
        chat = self.ports.chat(work_id)
        if self.ports.merge_told is None or not chat or not refs:
            return
        try:
            self.ports.merge_told(chat, refs)
        except Exception:  # noqa: BLE001 - the wait then wakes the chat as before
            log.warning("work-release: merge waits of %s not ended", work_id, exc_info=True)

    async def _live_text(
        self, policy: Policy, refs: list[str], shipped: list[str] | None
    ) -> tuple[bool, Callable[[bool], str]]:
        """Whether ``refs`` change only docs or tests, and their live-check message by whether
        the deck registered their deploy waits (#4500). Files unread: today's full text."""

        def full(waited: bool) -> str:
            return _live_check_text(policy, refs, shipped, waited=waited)

        files = await self._merged_files(refs)
        if files is None:
            return False, full
        if all(live_check_scope.docs_only(_repository(ref), files[ref]) for ref in refs):
            return True, lambda waited: _docs_only_text(refs, shipped)
        if not all(_repository(ref) == DECK_REPOSITORY for ref in refs):
            return False, full
        processes = await self._loading(refs, files)
        touched = {path for ref in refs for path in files[ref]}

        def short(waited: bool) -> str:
            return _deck_short_text(policy, refs, shipped, touched, processes, waited=waited)

        return False, short

    async def _merged_files(self, refs: list[str]) -> dict[str, set[str]] | None:
        """Each merged pull request's files, or ``None`` when any is unread."""
        if self.ports.pull_files is None:
            return None
        files: dict[str, set[str]] = {}
        for ref in refs:
            try:
                read = await self.ports.pull_files(ref)
            except Exception:  # noqa: BLE001 - unread: today's full live check
                log.warning("work-release: files of %s unreadable", ref, exc_info=True)
                return None
            if read is None:
                return None
            files[ref] = set(read)
        return files

    async def _loading(self, refs: list[str], files: dict[str, set[str]]) -> frozenset[str] | None:
        """The deck's processes that load ``refs``' merges, read from each merge commit's
        own tree (#4500); ``None`` when unread, which names every process."""
        if self.ports.loading_processes is None:
            return None
        try:
            merges = []
            for ref in refs:
                facts = await self.ports.read_pull(ref)
                merged = facts is not None and facts.state == "MERGED"
                merges.append(((facts.merge_commit if merged else "") or "", files[ref]))
            return await self.ports.loading_processes(merges)
        except Exception:  # noqa: BLE001 - unread names every process
            log.warning("work-release: loading processes of %s unread", refs, exc_info=True)
            return None

    async def _wait_deploys(
        self,
        work_id: str,
        entry: dict,
        policy: Policy,
        refs: list[str],
        key: str,
        text: Callable[[bool], str],
        facts: dict[str, Pull | None],
    ) -> bool:
        """Register the deploy waits of ``refs`` for the Work's chat (#4253); whether it did.

        Only for one merged pull request whose deploy the deck watches (this deck's own, or a
        repository in ``auto_deploys``), its merge commit read. Several merged at once would
        need one wake once every deploy landed, which no wait gives: each would wake the chat
        to check all of them while the others are not live yet (#4253 review). Those, and a
        merge nothing watches, are still the chat's to follow, so then it is told as before.
        """
        chat = self.ports.chat(work_id)
        if self.ports.wait_deploy is None or not chat or len(refs) != 1:
            return False
        repositories = [ref.partition("#")[0].lower() for ref in refs]
        if not all(
            repository == DECK_REPOSITORY or repository in policy.deploys
            for repository in repositories
        ):
            return False
        bodies = []
        for ref, repository in zip(refs, repositories, strict=True):
            read = facts.get(ref)
            sha = read.merge_commit if read is not None and read.state == "MERGED" else ""
            if not sha:
                return False
            if repository == DECK_REPOSITORY:
                bodies.append({"deck_deploy": sha})
            else:
                body = {"deployment": f"{repository}@{sha}"}
                name = dict(policy.deploy_names).get(repository, "")
                if name:
                    body["name"] = name
                bodies.append(body)
        try:
            stored = self.ports.wait_deploy(chat, refs, bodies, text(True))
        except Exception:  # noqa: BLE001 - the chat is told to register them instead
            log.warning("work-release: deploy waits of %s not stored", work_id, exc_info=True)
            return False
        if not stored:
            return False
        told = entry.setdefault("told", [])
        told.append(key)
        del told[:-200]
        return True

    def _shipped_merged(self, work_id: str, entry: dict, merged: list[str]) -> bool:
        """Whether one of ``merged`` shipped with Ship now and its fix has yet to merge, so
        its agent must hear of the merge before the Work's draft fix can go on (#4212)."""
        if not merged:
            return False
        left = self._findings_left(work_id, entry, merged)
        return bool(left) and bool({ref.lower() for ref in merged} & set(left))

    def _note_landed(self, work_id: str, refs: list[str], every: bool) -> None:
        """Have the earlier reviews of ``refs``, read live as merged, stop counting (#5671).
        ``every``: they are all the Work's pull requests."""
        pool = self.review_pool or self.final_pool or self.admission
        if not pool or not refs:
            return
        try:
            with final_review.write(pool) as c:
                for ref in refs:
                    review_limit.note_landed(c, ref.lower())
                if every:
                    work_review.release_old(c, work_id, refs)
        except Exception:  # noqa: BLE001 - unmarked: it still counts, and the next look retries
            log.warning("work-release: merges of %s not noted", refs, exc_info=True)

    def _confirm_shipped(self, work_id: str, ref: str, head: str) -> bool:
        """``final_review.confirm_shipped``; ``False`` when what ``ref`` owes is unknown."""
        if not self.final_pool:
            return True
        try:
            return final_review.confirm_shipped(self.final_pool, work_id, ref, head)
        except Exception:  # noqa: BLE001 - unknown, and the live check says so
            log.warning("work-release: what %s shipped with is unread", ref, exc_info=True)
            return False

    def _findings_left(self, work_id: str, entry: dict, refs: list[str]) -> list[str] | None:
        """The pull requests this Work shipped with Ship now whose findings' fix has not
        merged (#4212 review): no fix named yet, or one that is neither among ``refs`` nor
        merged before. Any other pull request merging fixes nothing; only the named one does,
        and never the shipped one itself. One shipped in an earlier round of the Work is that
        round's history (#4585) and holds nothing now. ``None`` when the record could not be
        read."""
        merged = {ref.lower() for ref in (*refs, *entry.get("merged_pulls", ()))}
        try:
            records = list(self.ports.shipped_findings(work_id))
            round_ = self._work_round(work_id)
        except Exception:  # noqa: BLE001 - unread: unknown, not "none left"
            log.warning("work-release: shipped heads of %s unreadable", work_id, exc_info=True)
            return None
        left = {
            pull.lower()
            for pull, fix in records
            if not work_rounds.is_earlier(pull, round_)
            and fix.lower() != review_history.FIX_DECLINED
            and (not fix or fix.lower() == pull.lower() or fix.lower() not in merged)
        }
        return sorted(left)


def _live_check_text(
    policy: Policy, refs: list[str], shipped: Iterable[str] | None = (), *, waited: bool = False
) -> str:
    """``LIVE_CHECK_TEXT`` for these merged pull requests; ``shipped`` are the ones Ship now
    shipped with findings still to fix in this Work (#4212 review), ``None`` when unread.
    ``waited``: the deck registered their deploy waits itself, and this rides on them (#4253)."""
    deploy = DEPLOY_WAITED_TEXT if waited else deploy_sentence(policy, refs)
    text = LIVE_CHECK_TEXT.format(refs=", ".join(refs), deploy=deploy)
    return text + _shipped_suffix(shipped)


def _shipped_suffix(shipped: Iterable[str] | None) -> str:
    """What keeps the issue open after a live check while a Ship now head's findings are
    unfixed (#4212 review), or "" when none is; ``None`` is an unread record."""
    if shipped is None:
        return SHIPPED_UNREAD_LIVE_CHECK
    shipped = list(shipped)
    return SHIPPED_LIVE_CHECK.format(refs=", ".join(shipped)) if shipped else ""


def _docs_only_text(refs: list[str], shipped: Iterable[str] | None) -> str:
    """``DOCS_ONLY_TEXT``: no close while a Ship now addition keeps the issue open."""
    suffix = _shipped_suffix(shipped)
    close = "" if suffix else DOCS_ONLY_CLOSE
    return DOCS_ONLY_TEXT.format(refs=", ".join(refs), close=close) + suffix


def _carry_chain(
    history: list[review_history.ReviewEvent], verdict: review_history.ReviewEvent
) -> list[str]:
    """The heads ``verdict`` was carried through, back to the one its reviewer read (#5260)."""
    heads = [verdict.head.lower()]
    while older := str((verdict.data or {}).get("carried_from") or "").lower():
        if older in heads:
            break
        heads.append(older)
        before = review_history.standing_verdict(review_history.at_head(history, older))
        if before is None:
            break
        verdict = before
    return heads


def epic_branch(base: str) -> bool:
    """Whether ``base`` is an epic's branch, which no deploy ships (#5238)."""
    return EPIC_BRANCH.fullmatch(base.strip()) is not None


def _epic_beside_text(waits: dict[str, str]) -> str:
    """``EPIC_BESIDE_TEXT`` for the epic parts merged beside other pull requests, or ""."""
    if not waits:
        return ""
    return EPIC_BESIDE_TEXT.format(
        refs=", ".join(sorted(waits)),
        branches=", ".join(f"`{branch}`" for branch in sorted(set(waits.values()))),
    )


def _unread_base_text(refs: list[str], facts: dict[str, Pull | None]) -> str:
    """``UNREAD_BASE_TEXT`` for the pull requests whose base the deck could not read, or ""."""
    unread = [ref for ref in refs if facts.get(ref) is None]
    return UNREAD_BASE_TEXT.format(refs=", ".join(unread)) if unread else ""


def _epic_part_text(refs: list[str], branches: list[str], shipped: Iterable[str] | None) -> str:
    """``EPIC_PART_TEXT``, with what a Ship now addition still owes."""
    names = ", ".join(f"`{branch}`" for branch in branches)
    text = EPIC_PART_TEXT.format(refs=", ".join(refs), branches=names)
    return text + _shipped_suffix(shipped)


def _deck_short_text(
    policy: Policy,
    refs: list[str],
    shipped: Iterable[str] | None,
    files: set[str],
    processes: frozenset[str] | None,
    *,
    waited: bool = False,
) -> str:
    """``DECK_SHORT_TEXT`` for merges into this deck (#4500), naming the processes that
    load them (all of them when unread) and the skills install when it carries them."""
    deploy = DEPLOY_WAITED_TEXT if waited else deploy_sentence(policy, refs)
    if processes is None:
        said = PROCESSES_UNREAD_TEXT
    else:
        names = [
            name
            for name in (live_check_scope.SERVICES, live_check_scope.RUNTIME)
            if name in processes
        ]
        plural = len(names) > 1
        noun = f"{' and '.join(names)} " + ("processes load" if plural else "process loads")
        which = "each" if plural else "it"
        said = PROCESSES_TEXT.format(names=noun, which=which) if names else ""
    skills = SKILLS_TEXT if live_check_scope.touches_skills(files) else ""
    if live_check_scope.touches_deploy(files):
        skills += DEPLOY_TEXT
    text = DECK_SHORT_TEXT.format(
        refs=", ".join(refs), deploy=deploy, processes=said, skills=skills
    )
    return text + _shipped_suffix(shipped)


def _repository(ref: str) -> str:
    return ref.partition("#")[0].lower()


def _asked_pulls(entry: dict) -> dict[str, dict] | None:
    """The press's ``pull -> {"digest", "head"}``, in place; ``None`` for no press or one
    from a deck that kept no digests (``True``).

    A press from before #3320 (``pull -> digest``) is rewritten in the new shape with no head,
    so its next look reads each digest once.
    """
    asked = entry.get("asked")
    if not isinstance(asked, dict) or not asked:
        return None
    if not isinstance(asked.get("pulls"), dict):
        asked = {
            "at": None,
            "pulls": {ref: {"digest": str(d), "head": ""} for ref, d in asked.items() if d},
        }
        entry["asked"] = asked
    return asked["pulls"]


def _held_for_fix(entry: dict) -> list[str]:
    """The pull requests whose CI fix a press is held for (#4574), sorted."""
    pulls = _asked_pulls(entry) or {}
    return sorted(
        ref
        for ref, row in pulls.items()
        if isinstance(row, dict) and isinstance(row.get("held"), dict)
    )


def _press_stands(entry: dict, digests: dict[str, str]) -> bool:
    """Does a person's Merge press cover the open pull requests at the diffs passed now
    (``digests``, by pull request; #3175)?"""
    if entry.get("asked") is True:
        return True  # pressed on a deck that kept no digests: for whatever is open
    pulls = _asked_pulls(entry)
    if not pulls:
        return False
    if _held_for_fix(entry):
        return False  # waiting for its CI fix's review (#4574)
    return all(
        (pulls.get(ref) or {}).get("digest") and (pulls.get(ref) or {}).get("digest") == digest
        for ref, digest in digests.items()
    )


def _note_hold(
    entry: dict, answer: str, now: float, pulls: list[dict[str, str]] | None = None
) -> None:
    """Keep what holds the Work now in plain words, and since when it has (#3097).

    The Work's line reads it when the agent's only wait is its own pull request merging, which
    says nothing about what that pull request waits for. ``since`` stays while the answer does,
    so a hold nothing moves for hours reads as stuck. ``pulls`` is what each open pull request
    lacks (``_pull_waits``), read back by ``hold_line``.
    """
    pressed = entry.pop("press_waits", None)
    green = entry.pop(UNREVIEWED_GREEN, None)
    owed = entry.pop(PRE_REVIEW_OWED, None)
    if answer == NO_PULLS_KNOWN or _failed_read(answer):
        return  # no answer: the last one stands, and so does its time
    if not answer or answer == AWAITING_MERGE:
        entry.pop("hold", None)
        return
    words, person = hold_words(answer, needs_verify=bool(entry.get("needs_verify")))
    named = unreviewed_at(answer)
    if named and isinstance(owed, list) and named[0] in {ref.lower() for ref in owed}:
        words = PRE_REVIEW_WORDS
    if pressed and not person:
        words = f"Merge pressed; {words}"
    old = entry.get("hold")
    kept = isinstance(old, dict) and old.get("why") == answer
    green = bool(green) if green is not None and unreviewed(answer) else None
    if kept and green is not None and old.get("green") is not green:
        # Tests that turned green start the wait for a review afresh (#4579): a red head
        # could not ask for one.
        kept = False
    since = old.get("since") if kept else None
    entry["hold"] = {"why": answer, "words": words, "person": person, "since": since or now}
    if pulls:
        entry["hold"]["pulls"] = pulls
    if green is not None:
        entry["hold"]["green"] = green


def _short(ref: str) -> str:
    """``owner/quarry#77`` as a person says it: ``quarry#77``."""
    return ref.rpartition("/")[2]


def hold_line(hold: dict) -> str:
    """A kept hold as one line naming each pull request it is about (#4089): what stops the
    Work first, then what the others lack, as ``its agent is still working; quarry#77: not
    reviewed``. Two of one short name read in full. A hold from before ``pulls`` was kept has
    only its own words."""
    words = str(hold.get("words") or "").removeprefix("Merge pressed; ")
    found = _HOLD_PULL_RE.match(str(hold.get("why") or ""))
    first = found.group(0).lower() if found else ""
    waits = [(str(w["pull"]).lower(), str(w["lacks"])) for w in hold.get("pulls") or ()]
    shorts = Counter(_short(ref) for ref in {first, *(ref for ref, _ in waits)} - {""})

    def name(ref: str) -> str:
        return _short(ref) if shorts[_short(ref)] == 1 else ref

    if words and first and first not in words.lower():
        words = f"{name(first)}: {words}"
    others = [f"{name(ref)}: {lacks}" for ref, lacks in waits if ref != first]
    return "; ".join(part for part in (words, *others) if part)


def _held_now(entry: dict, answer: str) -> str:
    """``answer`` as the Work's chat reads it: the line naming every pull request while the
    look left that answer's hold, else the answer."""
    hold = entry.get("hold")
    if answer and isinstance(hold, dict) and hold.get("why") == answer:
        return hold_line(hold) or answer
    return answer


def unreviewed(answer: str) -> bool:
    """The release holds the Work on a pull request with no review pass at its head (#4579).

    Reached only past the earlier holds: not labelled, its agent idle, out of draft,
    not conflicting with its base.
    """
    return NO_PASS in answer


def unreviewed_at(answer: str) -> tuple[str, str] | None:
    """The pull request (lowercased ``owner/repo#n``) and head prefix an ``unreviewed``
    answer names, or None for any other answer."""
    ref, found, head = answer.partition(NO_PASS)
    if not found or not _HOLD_PULL_RE.fullmatch(ref) or not head:
        return None
    return ref.lower(), head.lower()


def hold_words(answer: str, *, needs_verify: bool = False) -> tuple[str, bool]:
    """``evaluate``'s answer as a status line says it, and whether only a person moves it."""
    if answer.startswith("the issue carries ") and answer.endswith(", so nothing merges"):
        label = answer.removeprefix("the issue carries ").removesuffix(", so nothing merges")
        return f"held: {label} label", True
    if answer == "the Work's agent is still working":
        return "its agent is still working", False
    if "still a draft" in answer:
        return "still a draft", False
    if unreviewed(answer):
        return "not reviewed at its head", False
    if PASS_HELD in answer:
        return "review passed; waiting to read its diff", False
    if TREE_MOVED in answer:  # a place in the merge queue may follow it
        return "tests passed but the tree changed during the run, so they don't count", False
    if TREE_UNCLEAN in answer:
        return "tests passed but the checkout had uncommitted or untracked files", False
    if " has no green verification at " in answer:
        return ("no test run started" if needs_verify else "its tests are not green"), False
    if " conflicts with its base" in answer:
        return "conflicts with its base; its agent merges the base in", False
    if answer.endswith(CHECKS_NEVER_REPORTED):
        return CHECKS_NEVER_REPORTED_WORDS, True
    if "'s required checks are unknown at " in answer:
        return REQUIRED_UNKNOWN_WORDS, False
    if "'s required check " in answer:
        names = answer.split("'s required check ", 1)[1]
        if " never started at " in names:
            return REQUIRED_NEVER_WORDS.format(names=names.split(" never started at ")[0]), False
        if " has not started at " in names:
            return REQUIRED_WAIT_WORDS.format(names=names.split(" has not started at ")[0]), False
    if "'s checks are " in answer:
        return "its checks are " + answer.split("'s checks are ", 1)[1].split(" at ")[0], False
    return answer, False


def with_foreign_proof(policies: dict[str, Policy]) -> dict[str, Policy]:
    """``policies`` with every project's test rules read from each repository's own project
    (#5258): the one ``release_policies`` maps it to, the first that declares it.

    A Work's policy is its issue's project's, but its pull request may sit in a repository
    another project declares: a task issue in a tracker, the code elsewhere. What proves that
    pull request (its review alone, its GitHub checks, a lighter review and its command) is
    what that repository's own project says, as the job queue (#5256), a rerun's command
    allowlist and the lighter review already read it. Who may release, whether it merges
    itself and every label stay the Work's own project's. A repository nobody declares keeps
    the default, a verification job.
    """

    def owned(name: str) -> frozenset[str]:
        return frozenset(repo for repo, own in policies.items() if repo in getattr(own, name))

    rules = {
        "review_only": owned("review_only"),
        "github_checks": owned("github_checks"),
        "checks_required": owned("checks_required"),
        "light_review": tuple(
            entry
            for repo, own in policies.items()
            for entry in own.light_review
            if entry[0] == repo
        ),
        "test_commands": tuple(
            entry
            for repo, own in policies.items()
            for entry in own.test_commands
            if entry[0] == repo
        ),
    }
    widened: dict[int, Policy] = {}
    return {
        repo: widened.setdefault(id(own), replace(own, **rules))  # type: ignore[arg-type]
        for repo, own in policies.items()
    }


class Policies:
    """Each switched repository's merge policy, re-read when a manifest moves."""

    def __init__(self, poller_root: Path | str) -> None:
        self.root = Path(poller_root).expanduser()
        self._signature: tuple | None = None
        self._policies: dict[str, Policy] = {}
        self._unread: tuple[str, ...] = ()

    def __call__(self, repository: str) -> Policy:
        self._refresh()
        return self._policies.get(repository.lower(), Policy())

    def read(self, repository: str) -> Policy:
        """``self(repository)``, but raises while a manifest is unreadable (#5344): its
        repository's policy would read as the default rather than as written."""
        self._refresh()
        if self._unread:
            raise OSError(f"unreadable poller manifest: {', '.join(self._unread)}")
        return self._policies.get(repository.lower(), Policy())

    def published_labels(self) -> dict[str, str]:
        """Each issue repository's ``published_label`` (#4794), by lowercased ``owner/repo``.
        Raises while a manifest is unreadable: its labels would read as turned off, and a
        sync would drop its intent rather than wait for the file to read again."""
        self._refresh()
        if self._unread:
            raise OSError(f"unreadable poller manifest: {', '.join(self._unread)}")
        found: dict[str, str] = {}
        for policy in self._policies.values():
            for repository, label in policy.published_labels:
                found.setdefault(repository, label)
        return found

    def _refresh(self) -> None:
        found = []
        for path in sorted(self.root.glob("instances/*/poller.toml")):
            with contextlib.suppress(OSError):
                stat = path.stat()
                found.append((str(path), stat.st_mtime_ns, stat.st_size))
        signature = tuple(found)
        if signature != self._signature:
            from .poller_ops import _manifest, release_policies

            self._policies = with_foreign_proof(release_policies(self.root))  # type: ignore[arg-type]
            self._unread = tuple(path for path, _, _ in found if not _manifest(Path(path)).readable)
            self._signature = signature


# --- GitHub, through the web process's one gh entry point ---

_GH_TIMEOUT_S = 30.0


async def read_pull(ref: str) -> Pull | None:
    """One pull request's state as GitHub has it now, or ``None`` when unreadable."""
    from . import gh_cli

    repository, _, number = ref.partition("#")
    fields = (
        "state,isDraft,headRefOid,baseRefName,headRefName,mergeable,mergeStateStatus,"
        "statusCheckRollup,mergeCommit,mergedAt,isCrossRepository"
    )
    try:
        code, out = await gh_cli.run(
            ["gh", "pr", "view", number, "--repo", repository, "--json", fields],
            timeout=_GH_TIMEOUT_S,
        )
        raw = json.loads(out) if code == 0 else None
    except (OSError, TimeoutError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    head = str(raw.get("headRefOid") or "")
    base = str(raw.get("baseRefName") or "")
    return Pull(
        behind_by=await _behind_by(repository, base, head) if base and head else None,
        ref=ref.lower(),
        base=base,
        head_branch=str(raw.get("headRefName") or ""),
        state=str(raw.get("state") or "").upper(),
        draft=bool(raw.get("isDraft")),
        head=str(raw.get("headRefOid") or "").lower(),
        mergeable=str(raw.get("mergeable") or "").upper(),
        merge_state=str(raw.get("mergeStateStatus") or "").upper(),
        checks=checks_state(raw.get("statusCheckRollup")),
        ci_since=min(
            (
                _epoch(item.get("startedAt") or item.get("createdAt")) or 0
                for item in raw.get("statusCheckRollup") or []
                if isinstance(item, dict) and not _not_ci(item)
            ),
            default=0,
        ),
        ci_id=final_review.digest(
            sorted(
                final_review.digest(item)
                for item in raw.get("statusCheckRollup")
                if not _not_ci(item)
            )
        )
        if raw.get("statusCheckRollup")
        else "",
        pending_since=pending_since(raw.get("statusCheckRollup")),
        merge_commit=_merge_commit(raw.get("mergeCommit")),
        cross=raw.get("isCrossRepository") is not False,
        merged_at=_epoch(raw.get("mergedAt")),
    )


def _required_stem(pull: Pull) -> str:
    return f"{pull.ref}@{pull.head}@{pull.base}"


def _required_key(pull: Pull) -> str:
    return f"{_required_stem(pull)}:{','.join(pull.required_missing)}"


def _first_seen(value: object, now: float) -> float:
    return float(value) if isinstance(value, (int, float)) else now


async def required_checks(ref: str) -> object:
    """GitHub's live answer to ``merge_checks.QUERY`` for ``ref`` (#5536), read as the merge's
    own login, uncached; ``None`` when nothing came back. Read even when ``gh`` failed: an App
    installation is always refused ``branchProtectionRule`` and gets the rest (#3199);
    ``merge_checks.release_evidence`` decides what of it counts."""
    from . import gh_cli

    repository, _, number = ref.partition("#")
    owner, _, name = repository.partition("/")
    try:
        _code, out = await gh_cli.run(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={merge_checks.QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={number}",
            ],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
        return json.loads(out) if out.strip() else None
    except (OSError, TimeoutError, ValueError):
        return None


def _epoch(raw: object) -> float | None:
    """GitHub's time as epoch seconds; ``None`` for none or an unexpected shape."""
    try:
        return datetime.fromisoformat(raw).timestamp() if isinstance(raw, str) else None
    except ValueError:
        return None


def _merge_commit(raw: object) -> str:
    """``mergeCommit``'s sha, lowercased; "" for none or an unexpected shape."""
    oid = raw.get("oid") if isinstance(raw, dict) else None
    return oid.strip().lower() if isinstance(oid, str) else ""


async def permission(repository: str, login: str) -> str | None:
    """A login's collaborator permission on a repository, or ``None`` when unreadable."""
    from . import gh_cli

    try:
        code, out = await gh_cli.run(
            ["gh", "api", f"repos/{repository}/collaborators/{login}/permission"],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
        raw = json.loads(out) if code == 0 else None
    except (OSError, TimeoutError, ValueError):
        return None
    level = raw.get("permission") if isinstance(raw, dict) else None
    return level if isinstance(level, str) else None


def _checklist_key(row: dict) -> str:
    """The sent-once key of the open-checklist message: one per final report (#5731)."""
    return f"final-checklist:{row.get('report')}"


async def issue_labels(work_id: str) -> set[str] | None:
    """The Work's issue labels, casefolded; ``None`` when unreadable."""
    from . import gh_cli

    ref = work_id.partition(":")[2]
    repository, _, number = ref.rpartition("#")
    try:
        code, out = await gh_cli.run(
            ["gh", "issue", "view", number, "--repo", repository, "--json", "labels"],
            timeout=_GH_TIMEOUT_S,
        )
        raw = json.loads(out) if code == 0 else None
    except (OSError, TimeoutError, ValueError):
        return None
    labels = raw.get("labels") if isinstance(raw, dict) else None
    if not isinstance(labels, list):
        return None
    return {
        str(label.get("name") or "").strip().casefold()
        for label in labels
        if isinstance(label, dict)
    }


async def _behind_by(repository: str, base: str, head: str) -> int | None:
    """How many commits ``base`` has that ``head`` lacks (the Poller's comparison, #2101)."""
    from . import gh_cli

    try:
        code, out = await gh_cli.run(
            ["gh", "api", f"repos/{repository}/compare/{base}...{head}", "--jq", ".behind_by"],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
        value = json.loads(out) if code == 0 else None
    except (OSError, TimeoutError, ValueError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def _write(argv: list[str]) -> tuple[int, str]:
    from . import gh_cli

    try:
        code, out, err = await gh_cli.run_once(argv, timeout=_GH_TIMEOUT_S)
    except (OSError, TimeoutError) as exc:
        return 1, str(exc)
    return code, (out + b" " + err).decode("utf-8", "replace")


async def _claim(guard, ref, head, pull):
    if not guard:
        return True
    pool, authorized, light, base, validate, *membership = guard
    if (
        pull.get("sha") != head
        or pull.get("base") != base
        or pull.get("draft")
        or pull.get("open") != "open"
    ):
        return False
    if not light and validate and not await validate(ref, head):
        return False
    return pool.claim_merge(ref, head, base, authorized, light, *membership)


async def merge(
    ref: str, method: str, head: str, *, epic: str = "", part: str = "", guard=None
) -> tuple[str, str]:
    """Merge ``ref`` now, only at ``head``: GitHub refuses it if the head moved.

    Through the REST API, not ``gh pr merge`` (#3728): the CLI refuses a pull request GitHub
    reports as ``BLOCKED`` on its own side, before asking GitHub, so a ruleset the deck's
    account may bypass blocked every merge. GitHub now decides, and ``sha`` is the same head
    guard ``--match-head-commit`` was. ``--admin`` would also get through, but it skips every
    other requirement as well.
    """
    from . import gh_cli
    from .epic_release import merge_method

    repository, _, number = ref.partition("#")
    # One read first, for what ``gh pr merge`` did on its own side: the already-merged answer
    # and the head branch to delete, and for the merge style: an epic's release squashes
    # (#5239). A failed read only skips those, except for an ``epic/<n>`` head (``epic``): it
    # may be a release, merging one in the wrong style cannot be undone, so the merge is
    # refused and the next event tries again.
    #
    # GitHub's merge call guards only the head (``sha``), not the base. A head branch never
    # changes, so a part can never become a release. ``epic`` names the base the release's
    # diff was checked against, and a read naming another refuses (#5242 review); a retarget
    # in the moment between this read and the merge call is the one race left, the same one
    # every merge into a changed base has, and accepted as rare (#5239 design).
    try:
        code, out = await gh_cli.run(
            [
                "gh",
                "api",
                f"repos/{repository}/pulls/{number}",
                "--jq",
                "{merged, ref: .head.ref, repo: .head.repo.full_name, base: .base.ref,"
                " default: .base.repo.default_branch, base_repo: .base.repo.full_name,"
                " state: .mergeable_state, sha: .head.sha, open: .state, draft}",
            ],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
        pull = json.loads(out) if code == 0 else {}
    except (OSError, TimeoutError, ValueError):
        pull = {}
    if not isinstance(pull, dict):
        pull = {}
    if part:
        if pull.get("merged") is True:
            return ALREADY_MERGED, f"Pull request {ref} is already merged"
        return await _merge_part(ref, head, part, pull, guard)
    # With ``epic`` the base is checked before "already merged" too: one merged into another
    # branch is not this merge (#5261 review).
    if epic and not all(pull.get(field) for field in ("ref", "base", "default", "base_repo")):
        return FAILED, f"{ref} could not be read before merging"
    if epic and pull.get("base") != epic:
        # Retargeted since its diff was checked against ``epic`` (#5242 review): that check
        # no longer speaks for what this merge would land.
        return FAILED, f"{ref} now targets {pull.get('base')}, not {epic}; not merged"
    if epic and pull.get("default") != epic:
        # An ``epic/<n>`` head merges only as its release, into the current default branch
        # (#5261): retargeted at the same tip, or a default switched, it waits for a person.
        return FAILED, f"{ref} targets {epic}, not the default branch {pull.get('default')}"
    if pull.get("merged") is True:
        return ALREADY_MERGED, f"Pull request {ref} is already merged"
    method = merge_method(
        method,
        str(pull.get("ref") or ""),
        str(pull.get("base") or ""),
        str(pull.get("default") or ""),
        cross=str(pull.get("repo") or "").casefold() != str(pull.get("base_repo") or "").casefold(),
    )
    action = await _claim(guard, ref, head, pull)
    if not action:
        return FAILED, f"{ref} is awaiting merge or review confirmation"
    code, blob = await _write(
        [
            "gh",
            "api",
            "-X",
            "PUT",
            f"repos/{repository}/pulls/{number}/merge",
            "-f",
            f"merge_method={method}",
            "-f",
            f"sha={head}",
        ]
    )
    if guard and code and merge_outcome(code, blob) == FAILED:
        guard[0].merge_failed(ref, action, blob)
    outcome = merge_outcome(code, blob)
    branch = str(pull.get("ref") or "")
    same_repo = str(pull.get("repo") or "").casefold() == repository.casefold()
    if outcome == MERGED and branch and same_repo and not epic:
        # An epic's release keeps ``epic/<n>`` (#5261): a part merged into it after the
        # release's head stays there for the next release.
        # ``--delete-branch``'s part; a branch already gone (deleted on merge) is fine.
        await _write(
            [
                "gh",
                "api",
                "-X",
                "DELETE",
                f"repos/{repository}/git/refs/heads/{quote(branch, safe='/')}",
            ]
        )
    return outcome, blob


async def _merge_part(ref: str, head: str, part: str, pull: dict, guard=None) -> tuple[str, str]:
    """Merge an epic part's reviewed ``head`` into its branch ``part`` by name (#5260).

    GitHub's pull request merge guards the head only: a part retargeted to the default branch
    in the moment after the last read would land there with no person's press. This write
    fast-forwards the branch by name to ``head``, so it lands in ``part`` or nowhere, and only
    on the tip ``head`` was tested on. It skips the pull request's own protection rules, so
    GitHub must read the pull request open, ready, at ``head``, into ``part`` and mergeable
    with its checks and approvals met (``PART_MERGEABLE``) first, and ``head`` must hold its
    branch's tip; anything unread refuses. Merged only once GitHub reads the pull request
    merged: until then ``LANDED``, and its head branch is kept."""
    from . import gh_cli

    repository, _, number = ref.partition("#")
    if not all(pull.get(field) for field in ("ref", "repo", "base", "base_repo", "state", "sha")):
        return FAILED, f"{ref} could not be read before merging"
    if str(pull["sha"]).lower() != head.lower() or pull.get("open") != "open":
        return FAILED, f"{ref} is no longer open at {head[:12]}; not merged"
    if pull.get("draft") is not False:
        return FAILED, f"{ref} is a draft or its draft flag was not read; not merged"
    if pull.get("base") != part:
        return FAILED, f"{ref} now targets {pull.get('base')}, not {part}; not merged"
    branch = str(pull["ref"])
    if str(pull["repo"]).casefold() != str(pull["base_repo"]).casefold():
        return FAILED, f"{ref} comes from a fork; it waits for a person's Merge"
    if str(pull["state"]).lower() not in PART_MERGEABLE:
        return FAILED, (
            f"GitHub reads {ref} as {pull['state']}: a required check or approval is missing,"
            " so it is not merged into its branch"
        )
    # GitHub reads a stale head as clean when no rule asks for an up-to-date branch: a sibling
    # part that landed this look leaves this head untested on the tip, so it waits for the
    # look that merges the branch in (#5260 helper checks).
    try:
        code, out = await gh_cli.run(
            [
                "gh",
                "api",
                f"repos/{repository}/compare/{quote(part, safe='/')}...{head}",
                "--jq",
                ".behind_by",
            ],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
    except (OSError, TimeoutError):
        code, out = 1, ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if code != 0 or str(out).strip() != "0":
        return FAILED, f"{ref} is behind {part} or its distance was not read; not merged"
    # A fast-forward of ``part`` to the reviewed head, never forced: GitHub refuses it when the
    # branch moved past the tip read above, so only the tested head lands (#5266 review).
    action = await _claim(guard, ref, head, pull)
    if not action:
        return FAILED, f"{ref} is awaiting merge or review confirmation"
    code, blob = await _write(
        [
            "gh",
            "api",
            "-X",
            "PATCH",
            f"repos/{repository}/git/refs/heads/{quote(part, safe='/')}",
            "-f",
            f"sha={head}",
            "-F",
            "force=false",
        ]
    )
    if guard and code and merge_outcome(code, blob) == FAILED:
        guard[0].merge_failed(ref, action, blob)
    if code != 0:
        return FAILED, blob
    try:
        code, out = await gh_cli.run(
            ["gh", "api", f"repos/{repository}/pulls/{number}", "--jq", ".merged"],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
    except (OSError, TimeoutError):
        code, out = 1, ""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if code != 0 or str(out).strip() != "true":
        return LANDED, f"{head[:12]} landed in {part}; {ref} is not read as merged yet"
    gone = f"repos/{repository}/git/refs/heads/{quote(branch, safe='/')}"
    await _write(["gh", "api", "-X", "DELETE", gone])
    return MERGED, blob


def first_parent_walk(parents: dict[str, list[str]], old: str, new: str) -> list[str] | None:
    """The commits from ``new``'s first parent back to ``old``, ``old`` included (#4574).

    ``parents`` holds only the pull request's own commits (GitHub's pull request commit list),
    so a base merge's base-branch commits are never walked. ``None`` when ``old`` is not reached
    within ``FIX_WALK_MAX`` commits of that list.
    """
    old, sha = old.lower(), new.lower()
    walked: list[str] = []
    while len(walked) < FIX_WALK_MAX:
        firsts = parents.get(sha) or []
        if not firsts:
            return None
        sha = firsts[0].lower()
        walked.append(sha)
        if same_commit(sha, old):
            return walked
        if sha not in parents:
            return None
    return None


def rollup_items(nodes: object) -> list[dict]:
    """A GraphQL ``statusCheckRollup.contexts`` node list as ``checks_state`` reads it: check
    runs and commit statuses alike, each with its ``name``."""
    items: list[dict] = []
    for node in nodes if isinstance(nodes, list) else ():
        if not isinstance(node, dict):
            continue
        if "context" in node:
            items.append({"name": node.get("context"), "state": node.get("state")})
        else:
            items.append(
                {
                    "name": node.get("name"),
                    "conclusion": node.get("conclusion"),
                    "state": node.get("status"),
                }
            )
    return items


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPLACED_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {%s}
}"""
_COMMIT_CHECKS = """
    c%d: object(oid: "%s") { ... on Commit { statusCheckRollup { contexts(first: 100) { nodes {
      ... on CheckRun { name conclusion status }
      ... on StatusContext { context state } } } } } }"""


async def replaced_checks(ref: str, old: str, new: str) -> dict[str, str] | None:
    """``Ports.replaced_checks`` from GitHub: the pull request's commit list (with parents),
    then one GraphQL read of the walked commits' checks (#4574)."""
    from . import gh_cli

    repository, _, number = ref.partition("#")
    owner, _, name = repository.partition("/")
    if not number.isdigit() or not owner or not name:
        return None
    try:
        code, out = await gh_cli.run(
            [
                "gh",
                "api",
                "--paginate",
                f"repos/{repository}/pulls/{number}/commits?per_page=100",
                "--jq",
                ".[] | {sha: .sha, parents: [.parents[].sha]}",
            ],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
        if code != 0:
            return None
        parents: dict[str, list[str]] = {}
        for line in out.decode().splitlines():
            if line.strip():
                row = json.loads(line)
                parents[str(row["sha"]).lower()] = [str(sha) for sha in row["parents"]]
    except (OSError, TimeoutError, ValueError, KeyError, TypeError):
        return None
    walked = first_parent_walk(parents, old, new)
    if not walked or not all(_SHA_RE.match(sha) for sha in walked):
        return None
    query = _REPLACED_QUERY % "".join(_COMMIT_CHECKS % (i, sha) for i, sha in enumerate(walked))
    try:
        code, out = await gh_cli.run(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
            ],
            timeout=_GH_TIMEOUT_S,
            repo=repository,
        )
        repo = json.loads(out)["data"]["repository"] if code == 0 else None
    except (OSError, TimeoutError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(repo, dict):
        return None
    states: dict[str, str] = {}
    for i, sha in enumerate(walked):
        commit = repo.get(f"c{i}")
        rollup = commit.get("statusCheckRollup") if isinstance(commit, dict) else None
        contexts = rollup.get("contexts") if isinstance(rollup, dict) else None
        nodes = contexts.get("nodes") if isinstance(contexts, dict) else None
        states[sha] = checks_state(rollup_items(nodes)) if nodes is not None else "none"
    return states


async def update_branch(ref: str) -> bool:
    repository, _, number = ref.partition("#")
    code, _blob = await _write(["gh", "pr", "update-branch", number, "--repo", repository])
    return code == 0


def after_text(parts: Iterable[str]) -> str:
    """The parts an epic's release leaves for after it (#5305), as a sentence to add; or ""."""
    named = ", ".join(parts)
    return f" Left for after the release: {named}." if named else ""


def _failed_read(answer: str) -> bool:
    """Did a look stop on a read that failed rather than on an answer (#3023)?

    Read anywhere in the answer: a merge pass answers one line per pull request, and a Work in
    the merge queue has its place added after the reason. Any one failed read is enough, since
    nothing else would make the deck look at the others again.
    """
    return any(words in answer for words in _UNREADABLE_WORDS)


def _repository_of(work_id: str) -> str:
    """``owner/repo`` of a ``github_issue:owner/repo#n`` work id, lowercased."""
    _, _, ref = work_id.partition(":")
    return ref.partition("#")[0].lower()


def _ref_of(work_id: str) -> str:
    """``owner/repo#n`` of a ``github_issue:owner/repo#n`` work id."""
    return work_id.partition(":")[2]


def _unplaced(pulls: list[str], chosen: list[str]) -> str:
    """Why a verdict placed no single pull request, naming what the deck counts (#3127).

    None counted is the deck's problem, not the review's: a pull request the Work's own chat
    registered lost its place in the Work (#3125), and the reviewer can do nothing about it.
    """
    refused = "the verdict names no single pull request of this Work"
    if not pulls:
        return (
            f"{refused}: the deck counts no pull request for this Work, which is a deck"
            " problem, not the review's"
        )
    named = "it names " + ", ".join(chosen) if chosen else "it names none of them"
    return f"{refused}: the deck counts {', '.join(pulls)}, and {named}"


def _match(pull: str, target: str) -> str:
    """``pull`` when ``target`` (``repo#n`` or ``owner/repo#n``) names it, else ""."""
    target = target.lower()
    repository, _, number = pull.partition("#")
    if target == pull or target == f"{repository.rpartition('/')[2]}#{number}":
        return pull
    return ""


def _match_in(repository: str, name: str) -> str:
    """``repository#n`` for a name of one of its pull requests: ``owner/repo#n``, ``repo#n``,
    ``#n`` or ``n``; "" when it names another repository."""
    name = str(name or "").strip().lower()
    named, _, number = name.rpartition("#") if "#" in name else ("", "", name)
    if not number.isdigit():
        return ""
    if named and named not in (repository, repository.rpartition("/")[2]):
        return ""
    return f"{repository}#{int(number)}"
