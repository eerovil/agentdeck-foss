"""What every reviewer is told, and how a findings comment names its pull requests.

The review strictness levels and their notes, the minor-fix and test-file rules, the
owner's-call test, and the heading a findings or escalation comment opens with. Shared by
the chat reviewer and the deck's own reviewer. Moved out of the old merge release (#5829),
which no longer exists; the texts are unchanged.
"""

from __future__ import annotations

import re

from .rare_fault import ASK_TEST, HOW_OFTEN, LEAVE_TEST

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


DOC_FILES_TEXT = "`*.md`, `*.mdx`, `*.mdc`, `*.rst` or anything under `docs/`"


#: The most lines a fix push after a ``minor`` verdict may add plus remove outside doc and test
#: files and still need no new review (#4474; assumed, the owner may move it).
MINOR_LINES = 100


#: The folders whose test files a ``minor`` fix may change at any size (#4474): a module named
#: ``test_*`` elsewhere, such as ``src/agentdeck/test_timings.py``, is code. ``testing`` and
#: ``specs`` since #4575: a Django project keeps its tests in ``<app>/testing/``, and a new
#: ``testing/test_*.py`` in a minor fix cost a pull request nine hours.
MINOR_TEST_DIRS = frozenset({"tests", "test", "testing", "__tests__", "spec", "specs"})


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
        " use (a wrong result, a broken feature, a stopped service) and "
        + ALWAYS_REPORTED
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


#: How a review treats a design comment marked as not for the pull request it reviews (#5181).
NOT_FOR_REVIEW_NOTE = (
    "A `**Design:**` comment with a `Not for:` line naming the pull request you review"
    " is not for it (#5181): check applicable amendments and corrections, including notes and"
    " legacy gaps. Owner answers win. Ignore withdrawals. Check the newest applicable design"
    " without such a line, not against that one. But if its code does what that design"
    " describes, send a finding that the `Not for:` line is wrong."
)
