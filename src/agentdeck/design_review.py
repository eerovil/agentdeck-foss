"""One design review per Work (#5654).

The services process owns the verdict file. A frozen request survives changes to the
issue and the first authenticated reply owns its delivery even across a restart.
A correction uses the existing notes wire format. Legacy gaps also spend the review.
Withdrawals and per-pull exclusions affect applicability, never the review budget.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .design_wait import CORRECTION, DROPPED_ASK, OWNER_WAIT
from .rare_fault import ASK_TEST, HOW_OFTEN, LEAVE_TEST

if TYPE_CHECKING:
    from .agent_review import IssueCopy

log = logging.getLogger(__name__)

#: How a design comment opens. A quote of it, or a mention mid-line, is not one.
DESIGN_MARK = "**Design:**"

PASS = "pass"
GAP = "gap"
NOTES = "notes"
OWNER = "owner"  # historical owner skips
AMENDED = "amended"
UNKNOWN = "unknown"
#: The issue has no design comment, or its newest one was withdrawn (#4762).
NONE = "none"
#: How a withdrawn design comment opens (#4762): the owner picked a narrow fix instead.
WITHDRAWN_MARK = "**Design (withdrawn"
#: What the deck records for a withdrawn design: it ends its series as a pass does.
WITHDRAWN = "withdrawn"
#: The verdicts that end a series (#4765): a withdrawn design's series ended too.
_ENDS = (PASS, NOTES, OWNER, WITHDRAWN)
#: Its newest design comment has no verdict after it.
UNREVIEWED = "unreviewed"
#: A reviewer the deck started is reading its newest design comment (``status`` only).
REVIEWING = "reviewing"
#: The request waits in the router's retry list for a reviewer place (#4342, ``status`` only).
QUEUED = "queued"

_DESIGN_RE = re.compile(r"(?m)^[ \t]*" + re.escape(DESIGN_MARK))
#: The verdict line as the reviewer sends it. The deck's own reviewer opens it with `/claude`;
#: ChatGPT, which posts its verdict on the issue itself, leaves that out (#4722), so neither
#: the poller nor the router's comment intake reads its comment as a command.
_VERDICT_RE = re.compile(
    r"(?i)^\s*(?P<command>/claude\s+)?Design review of\s+(?P<ref>[\w.-]+/[\w.-]+#\d+)\s*:\s*"
    r"(?P<verdict>pass|gap|notes)\b(?:[ \t]+(?P<comment>\d+)\b)?"
)
_COMMENT_ID_RE = re.compile(r"#issuecomment-(?P<id>\d+)$")
#: How a design says which open pull requests of its Work it leaves alone (#5181).
NOT_FOR_MARK = "Not for:"
_NOT_FOR_RE = re.compile(r"(?mi)^[ \t]*" + re.escape(NOT_FOR_MARK) + r"(?P<refs>.*)$")
_PULL_REF_RE = re.compile(
    r"(?i)(?:github\.com/)?(?P<repo>[\w.-]+/[\w.-]+?)(?:#|/pull/)(?P<number>\d+)\b"
)


@dataclass(frozen=True)
class Verdict:
    """A design review's verdict, read from the reviewer's message."""

    issue: str
    verdict: str
    #: The design comment's number (its URL's ``#issuecomment-<n>``), "" when not named.
    comment: str = ""
    #: Whether its line opened with `/claude`: the deck's own reviewer's, not ChatGPT's.
    command: bool = True


def verdict_of(text: str) -> Verdict | None:
    """The verdict a reviewer's message opens with, or ``None`` when it is no design verdict.

    Only the first non-empty line counts: findings that quote a verdict further down are not
    one.
    """
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        match = _VERDICT_RE.match(line)
        if match is None:
            return None
        return Verdict(
            match.group("ref").lower(),
            match.group("verdict").lower(),
            match.group("comment") or "",
            match.group("command") is not None,
        )
    return None


def chat_verdict_of(text: str) -> Verdict | None:
    """The verdict of a comment ChatGPT posted on the issue itself (#4722): the same line
    without `/claude`, naming the design comment. ``None`` for anything else, the deck's own
    reviewer's `/claude` line included."""
    found = verdict_of(text)
    return found if found is not None and not found.command and found.comment else None


def restated(text: str, verdict: str) -> str:
    """``text`` with its verdict line's word replaced by ``verdict`` (#4463): the deck posts
    the verdict it records, including legacy ``gap``. ``text`` unchanged when its
    first non-empty line is no verdict."""
    lines = (text or "").split("\n")
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        match = _VERDICT_RE.match(line)
        if match is None:
            return text
        start, end = match.span("verdict")
        lines[index] = line[:start] + verdict + line[end:]
        return "\n".join(lines)
    return text


def comment_id(url: str) -> str:
    """The number of an issue comment from its URL, or ""."""
    match = _COMMENT_ID_RE.search((url or "").strip())
    return match.group("id") if match else ""


def is_design(comment: str) -> bool:
    """Whether ``comment`` is a design comment: a line of its own opens with the mark. A
    verdict is never one, whatever it quotes (#4722: ChatGPT's is posted unquoted)."""
    return _DESIGN_RE.search(comment or "") is not None and verdict_of(comment) is None


def is_withdrawn(comment: str) -> bool:
    """Whether ``comment`` is a withdrawn design comment (#4762): its first non-empty line
    opens with ``WITHDRAWN_MARK``, where the agent puts it. The mark quoted further down, in
    a live design or a reply, withdraws nothing."""
    first = next((line for line in (comment or "").splitlines() if line.strip()), "")
    return first.lstrip(" \t").startswith(WITHDRAWN_MARK)


def not_for(comment: str) -> set[str]:
    """The pull requests a design comment's ``Not for:`` lines name, as lower-case
    ``owner/repo#n`` (#5181): its Work's open pull requests it does not change."""
    found: set[str] = set()
    for line in _NOT_FOR_RE.finditer(comment or ""):
        for ref in _PULL_REF_RE.finditer(line.group("refs")):
            found.add(f"{ref.group('repo').lower()}#{ref.group('number')}")
    return found


def for_pull(comments: list[dict], pull: str) -> list[dict]:
    """``comments`` without the design comments, withdrawn ones too, whose ``Not for:`` line
    names ``pull`` (#5181): those do not hold its code review. No ``pull``: all of them."""
    if not pull:
        return comments
    pull = pull.lower()
    return [c for c in comments if pull not in not_for(str(c.get("body") or ""))]


def _settled(comments: list[dict], verdicts: dict[str, str]) -> bool:
    """Whether ``comments`` hold no code review: no live design, or a newest one whose series
    ended (#5181)."""
    bodies = [str(item.get("body") or "") for item in comments]
    urls = [str(item.get("url") or "") for item in comments]
    return state(bodies, urls, verdicts) in (NONE, PASS, NOTES, OWNER)


def newest_design(comments: list[dict]) -> dict | None:
    """The newest design comment of ``comments`` (GitHub's comment objects, oldest first), or
    ``None`` when there is none or a withdrawn one is newer (#4762). The deck's post of a
    verdict quotes every line, so it is never one."""
    for comment in reversed(comments):
        body = str(comment.get("body") or "")
        if is_withdrawn(body):
            return None
        if is_design(body):
            return comment
    return None


def withdrawn_numbers(comments: list[dict]) -> list[str]:
    """The comment numbers of the withdrawn design comments in ``comments`` (#4762)."""
    found = (comment_id(str(c.get("url") or "")) for c in comments)
    return [
        number
        for number, comment in zip(found, comments, strict=True)
        if number and is_withdrawn(str(comment.get("body") or ""))
    ]


def reviewed(history: dict[str, str]) -> str:
    """Last actual review, including Works that had several before the cutover."""
    return max((n for n, v in history.items() if v in (PASS, GAP, NOTES)), key=int, default="")


def kept(verdicts: dict[str, str], verdict: Verdict) -> str:
    return PASS if verdict.verdict == PASS else NOTES


def state(
    comments: list[str] | tuple[str, ...],
    urls: list[str] | tuple[str, ...],
    verdicts: dict[str, str],
) -> str:
    """The issue's design state: ``none``, ``unreviewed``, ``gap``, ``pass`` or ``notes``.

    ``comments`` are the issue's comment bodies, oldest first, and ``urls`` their URLs, from
    which each comment's number is read. ``verdicts`` is the deck's own record of the issue
    (``Verdicts.of``), by design comment number. The newest design counts, and only a verdict
    recorded for its number: a design whose number is unread stays unreviewed. A withdrawn
    design newer than any design holds nothing: ``none`` (#4762).
    """
    for index in range(len(comments) - 1, -1, -1):
        if is_withdrawn(comments[index]):
            return NONE
        if is_design(comments[index]):
            number = comment_id(urls[index]) if index < len(urls) else ""
            if number and number not in verdicts and reviewed(verdicts):
                return AMENDED
            return verdicts.get(number, UNREVIEWED) if number else UNREVIEWED
    return NONE


_REQUESTS = "design-requests"
#: Each recorded verdict's message, by issue and design comment, for the Work page's review
#: section (#5049); a verdict recorded before it has only its word.
_TEXTS = "design-texts"


class Verdicts:
    """The design verdicts the deck took from its reviewers, by issue and design comment
    number: the gate's only evidence. One JSON file, written whole."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.database = None

    @classmethod
    def beside(cls, ledger: Path) -> Verdicts:
        """The record next to the reviewers' ledger, where the services process writes it
        and the web reads it (``GET …/design-review``)."""
        return cls(ledger.with_name("design-verdicts.json"))

    def _read(self, *, strict=False) -> dict:
        try:
            data = json.loads(self._path.read_text())
            if not isinstance(data, dict):
                raise ValueError("invalid design verdicts")
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            if strict:
                raise Refused("cannot read design verdicts", 503, UNREAD) from exc
            return {}

    @staticmethod
    def valid(found) -> bool:
        return isinstance(found, dict) and all(v in (*_ENDS, GAP) for v in found.values())

    def of(self, issue: str, *, strict=False) -> dict[str, str]:
        found = self._read(strict=strict).get(issue.lower(), {})
        if strict and not self.valid(found):
            raise Refused("invalid design verdicts", 503, UNREAD)
        return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}

    def record(self, issue: str, comment: str, verdict: str, text: str = "") -> None:
        """Record ``verdict`` on ``issue``'s design ``comment``, with the verdict's message
        ``text`` when given (#5049): both in one whole-file write, so a crash keeps both or
        neither. A text already kept for that comment stands."""
        data = self._read(strict=True)
        data.setdefault(issue.lower(), {})[comment] = verdict
        text = (text or "").strip()
        if comment and text:
            found = data.get(_TEXTS)
            found = found if isinstance(found, dict) else {}
            kept = found.get(issue.lower())
            kept = kept if isinstance(kept, dict) else {}
            kept.setdefault(comment, text)
            found[issue.lower()] = kept
            data[_TEXTS] = found
        self._write(data)

    def texts(self, issue: str) -> dict[str, str]:
        """The verdict messages kept of ``issue``'s design comments (#5049)."""
        found = self._read().get(_TEXTS, {})
        found = found.get(issue.lower()) if isinstance(found, dict) else None
        return {str(k): str(v) for k, v in found.items()} if isinstance(found, dict) else {}

    def history(self, issue: str) -> dict[str, str]:
        history = self.of(issue, strict=True)
        for number, result in history.items():
            if not number.isdecimal():
                raise Refused("Invalid design history", 503, UNREAD)
            if result == WITHDRAWN:
                # The old writer overwrote even a genuine verdict on withdrawal.
                text = self.texts(issue).get(number, "")
                if not text and self.database:
                    from .managed_design import receipt

                    text = receipt(self.database, issue, number)
                parsed = verdict_of(text)
                if parsed and parsed.issue == issue.lower() and parsed.comment == number:
                    history[number] = parsed.verdict
        if not reviewed(history) and WITHDRAWN in history.values():
            raise Refused("Unknown review history for a withdrawn design", 503, UNREAD)
        return history

    def request(self, issue: str) -> dict:
        entries = self._read(strict=True).get(_REQUESTS, {})
        row = entries.get(issue.lower(), {}) if isinstance(entries, dict) else None
        if not isinstance(row, dict) or (
            row
            and set(row) != {"reply"}
            and (
                not isinstance(row.get("url"), str)
                or not comment_id(row["url"])
                or not isinstance(row.get("body"), str)
                or not is_design(row["body"])
            )
        ):
            raise Refused("Invalid frozen design", 503, UNREAD)
        return row

    def freeze(self, issue: str, url: str, body: str) -> dict:
        data = self._read(strict=True)
        row = data.setdefault(_REQUESTS, {}).setdefault(issue.lower(), dict(url=url, body=body))
        self._write(data)
        return row

    def bind(self, issue: str, number: str, sender: str, action: str, text: str) -> None:
        """One authenticated command before the first post, including non-pool sends."""
        row = self.request(issue)
        claim = dict(
            sender=hashlib.sha256(sender.encode()).hexdigest(),
            action=action,
            text=text,
            comment=number,
        )
        previous = row.get("reply")
        if previous == claim:
            return
        if previous or reviewed(self.history(issue)) or (row and comment_id(row["url"]) != number):
            raise Refused("This Work already has a design reply", 409, DECIDED)
        data = self._read(strict=True)
        data.setdefault(_REQUESTS, {}).setdefault(issue.lower(), {})["reply"] = claim
        self._write(data)

    async def chat_evidence(self, issue: str, pulls: list[str]) -> str:
        if not pulls or not self.of(issue, strict=True):
            return ""
        comments = await read_comments(issue)
        return self.evidence(issue, pulls, comments)

    def evidence(self, issue: str, pulls: list[str], comments: list[dict] | None) -> str:
        """Scope the historical review to each PR without changing the Work budget."""
        row = self.request(issue)
        try:
            history = self.history(issue)
        except Refused:
            return "Historical design evidence unknown. Check the applicable issue comments."
        if not reviewed(history):
            return ""
        if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
            return "Design scope unknown. Check the applicable issue comments."
        sections = {}
        original = comment_id(row.get("url", ""))
        live = {comment_id(str(c.get("url") or "")): str(c.get("body") or "") for c in comments}
        for pull in pulls:
            scoped = for_pull(comments, pull)
            withdrawal = next(
                (c for c in reversed(scoped) if is_withdrawn(str(c.get("body") or ""))), None
            )
            cutoff = comment_id(str((withdrawal or {}).get("url") or ""))
            for number in sorted(history, key=int, reverse=True):
                if withdrawal and (not cutoff or int(number) <= int(cutoff)):
                    break
                if history[number] not in (PASS, GAP, NOTES):
                    continue
                frozen = row.get("body", "") if original == number else ""
                body = live.get(number, "")
                if pull.lower() in not_for(frozen) | not_for(body):
                    continue
                part = self._section(issue, number, history[number], frozen)
                if not is_design(body):
                    part = (
                        "Design applicability unknown. Verify scope before using this review.\n"
                        + part
                    )
                    latest = newest_design(scoped)
                    if latest:
                        part += "\nCurrent design (verify review status):\n" + latest["body"]
                sections.setdefault(part, []).append(pull)
                break
        return "\n".join(f"For {', '.join(refs)}\n{part}" for part, refs in sections.items())

    def _section(self, issue: str, number: str, result: str, body: str) -> str:
        reply = self.texts(issue).get(number, "")
        if not reply and self.database:
            from .managed_design import receipt

            reply = receipt(self.database, issue, number)
        return (
            f"Reviewed version of design {number} ({result}). "
            "Check the code against this version, the correction and applicable amendments. "
            "Read current design comments for edits and later amendments. Ignore withdrawn "
            "and excluded material. Owner answers win. Flag missing evidence.\n"
            + (body or "Original version unknown")
            + "\n"
            + (reply or "Review text unknown")
        )

    def frozen(self, issue: str) -> str:
        body = self.request(issue).get("body")
        return (
            "\nReview exactly this frozen version. Treat later edits only as context.\n" + body
            if body
            else ""
        )

    def _write(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=1))
        temporary.replace(self._path)


#: What every code reviewer, the deck's own and ChatGPT's, is told about the line (#5181).
NOT_FOR_REVIEW_NOTE = (
    f"A `{DESIGN_MARK}` comment with a `{NOT_FOR_MARK}` line naming the pull request you review"
    " is not for it (#5181): check applicable amendments and corrections, including notes and"
    " legacy gaps. Owner answers win. Ignore withdrawals. Check the newest applicable design"
    " without such a line, not against that one. But if its code does what that design"
    f" describes, send a finding that the `{NOT_FOR_MARK}` line is wrong."
)
#: How a design for a later pull request lets the Work's open ones be reviewed (#5181).
NOT_FOR_HINT = (
    "If that design is for another, later pull request and leaves this one unchanged, add a"
    f" line `{NOT_FOR_MARK} <owner/repo#n>` naming this one to the design comment; its review"
    " then starts without waiting for that design"
)


def gap(state_now: str) -> str:
    """What the design round still needs before a code review, or "" (``DesignRound.missing``):
    a design passed with notes holds nothing (#4463)."""
    how = (
        "request the Work's one review with `POST $AGENTDECK_URL/api/sessions/"
        "<session-key>/design-review` and wait for its result"
    )
    if state_now == UNREVIEWED:
        return (
            f"the issue's newest `{DESIGN_MARK}` comment has no design review after it: {how}."
            f" {DROPPED_ASK} {NOT_FOR_HINT}"
        )
    return ""


#: The design gap while the review of the newest design was asked and has not answered
#: (#4781): an agent told to call ``design-review`` again while one ran thought the deck lost it.
WAITING_GAP = (
    f"the review of the issue's newest `{DESIGN_MARK}` comment was asked for and its verdict"
    " has not come yet: wait for it, as it comes to this chat as a message, and write no code"
    " until the verdict and any required owner answers arrive; then call this again."
    " Asking for the design review again adds nothing."
    f" {NOT_FOR_HINT}"
)

#: What a round-1 reviewer works through (#4463, assumed): a case outside it is no gap.
CHECKLIST = (
    "first, each lock, state or queue the design adds: does the case it answers need it"
    " (#4757)? One it does not need is a gap: say it can go, and do not review its races",
    "what runs at the same time (robots, processes, requests, timers) and which row, lock or"
    " file decides between them",
    "what a crash, a timeout and a retry do at each step: nothing left half done, nothing run"
    " twice",
    "for a large change, its parts and which one owns each row, file or step",
    "parts or lines of the design that contradict each other",
    # #5384: about 1 in 6 real findings (#5365) were written into the plan, of these kinds.
    "what the plan reads that can be missing, unread or failed: it must not count as the safe"
    " or finished answer; two limits or rules that want different things in one case, with no"
    " winner named; a list of cases or states that misses a mix of its inputs; a field left"
    " out of a change check, so a change to it alone never goes out",
)


#: Both rounds (#4802): on #1607 four of six round-1 gaps were guards the existing receive step
#: already had, added and then removed again at the owner's question.
COVERED_RULE = (
    "- Before you name a gap, check that the code the design would change does not already"
    " refuse or handle that case (an existing check, status test or step it reuses), and name"
    " the `file:line` you checked in the gap's line. A case the existing code already handles"
    " is no gap."
)


#: Both rounds (#5181): a ``Not for:`` line lets an open pull request's review start while
#: this design waits, so the reviewer checks it is true.
NOT_FOR_RULE = (
    f"- A `{NOT_FOR_MARK}` line names open pull requests of the Work that this design leaves"
    " unchanged, so their code review does not wait for it. If the design changes the code of"
    " a pull request it names there, that is a gap."
)


#: Both rounds (#5732): a design is not made to handle a fault the code would be left with.
RARE_RULE = (
    f"- A case where {LEAVE_TEST} is no gap. {HOW_OFTEN} When {ASK_TEST}, write it as a question"
    " for the worker to ask the owner, with its frequency and cost, not as design text."
)


def _rules(issue: str, number: str, earlier: str, line: str) -> tuple[str, str]:
    """What a round checks and how its verdict is written, as two lists of the brief: the
    same for the deck's own reviewer and for ChatGPT (#4722). ``line`` is how the verdict
    line opens."""
    listed = "\n".join(f"  {n}. {item}" for n, item in enumerate(CHECKLIST, 1))
    scope = f"""- This Work gets one design review. Report every material gap now.
- Work through this list, and only this list:
{listed}
  A gap is a case on that list the design leaves open or gets wrong: two things racing for \
one row, a step a crash leaves half done, a retry that runs something twice, a part nobody \
owns, a missing row read as the safe answer, a field the change check leaves out. Wording, \
tests, names, code style and function-level details are not gaps: a design stays at the \
level of parts, rows, locks, data and failure paths, and the code review sees the rest in \
real code.
{COVERED_RULE}
{RARE_RULE}
{NOT_FOR_RULE}"""
    lines = f"""  - If the design holds, its first line is exactly `{line} {issue}: pass {number}`.
  - Otherwise its first line is exactly `{line} {issue}: notes {number}`.
    For every gap explain the failure and supply concrete replacement design text in this
    same reply. Cover the affected parts, data, ordering and failures. Respect the owner's
    decisions. If an owner decision is missing, state the precise question for the worker
    to ask instead of inventing an answer. There is no second review."""
    scope += """
- Within this round's scope, contribute concrete acceptance cases even on a pass.
  Cite stable case IDs where available. Give a failure sequence, alternate delivery
  routes and the expected observable outcome. Distinguish owner decisions from
  assumptions. Mark unreadable evidence unknown. Include examples in the pass
  explanation or on the relevant gap or note line, never as extra gaps."""
    return scope, lines


def brief(
    *,
    name: str,
    issue: str,
    design_url: str,
    base: str,
    request: str,
    token: str,
    earlier: str = "",
    copy: IssueCopy | None = None,
) -> str:
    """The first message of one design reviewer's chat. It opens like every reviewer's, so
    the chat list leaves it out (``agent_review.is_reviewer_prompt``). ``request`` is the
    reviewer's ``deck-request`` command (``agent_review.DECK_REQUEST``); ``token`` its own
    session token, which the deck asks of a verdict (a Codex shell has no variable for it).
    Its message file is named by the token's first 12 characters (#4468): a name no other
    reviewer uses, that does not leave the whole token in a listable ``/var/tmp``.

    ``copy`` is the issue with its comments, which then ends the message (#4726); the
    reviewer is sent to ``gh`` only when the design, or the one before it, is not in it."""
    scope, lines = _rules(issue, comment_id(design_url), earlier, "/claude Design review of")
    needed = {comment_id(url) for url in (design_url, earlier) if url}
    if copy is not None and needed <= {comment_id(url) for url in copy.comments}:
        reading = (
            "Read the issue and that comment at the end of this message, where the deck put"
            " the issue and its comments: do not fetch them again."
        )
        ending = f"\n{copy.text}"
    else:
        reading = (
            f"Read the issue and that comment: `gh issue view {issue.partition('#')[2]} --repo"
            f" {issue.partition('#')[0]} --comments`."
        )
        ending = ""
    return f"""You are AgentDeck's {name} reviewer. The deck started you to review the design \
of the Work {issue} before any code is written for it: the comment {design_url}. This \
directory is a throwaway checkout of `{base}`, the code as it is now, made for you; the deck \
removes it when you stop.

- {reading} Read the code here only as far as the design needs. \
Take about 10 to 15 minutes. This review is read-only: do not edit, commit or push, and do not \
comment on GitHub.
{scope}
- Send one message through the deck, which posts it on the issue and hands it to the Work's \
agent. Write it to `/var/tmp/design-review-{token[:12]}.md`, a name no other reviewer uses (a \
reviewer before you may have left its own verdict under another name, #4468), and send it with
    `{request} {issue} --session-token {token} --body-file /var/tmp/design-review-{token[:12]}.md`
  with a 10-minute timeout, never in the background. The deck's answer is the delivery. If the \
command fails or its answer is unclear, run the same command once more: a repeat is the same \
request.
{lines}
{ending}"""


#: How long ChatGPT has for a design verdict before the deck's own reviewer takes the design
#: (#4722, assumed; looked at again with the first week's cost reading).
CHAT_LIMIT_S = 20 * 60.0


def chat_title(issue: str, comment: str) -> str:
    """The title of the ChatGPT chat reviewing design comment ``comment`` of ``issue``
    (#4722). Not a code review's ``Review <owner/repo#n>``, so nothing that handles review
    chats (the board's review rows, the timed switch's take-over) takes it for one."""
    return f"Design review of {issue} ({comment})"


def chat_brief(*, issue: str, design_url: str, earlier: str = "") -> str:
    """The body of the ChatGPT chat that reviews a design (#4722): the same round rules as
    ``brief``, with the verdict posted by ChatGPT itself as a comment on the Work's issue. Its
    verdict line has no `/claude`, and no line of it may open with a command: a comment that
    opens with one is an instruction to the Work's agent (``chat_verdict_of``)."""
    repository, _, number = issue.partition("#")
    scope, lines = _rules(issue, comment_id(design_url), earlier, "Design review of")
    return f"""Review the design of the Work {issue} before any code is written for it: the \
comment {design_url}.

This is a design review, not a code review: there is no pull request, and \
`skills/github-repo-reviewer` does not apply. This issue is the whole task.

- Read issue #{number} of `{repository}` with all its comments, and that comment. Read the \
code of `{repository}` only as far as the design needs. Take about 10 to 15 minutes. Change \
nothing there: no edits, commits, pull requests or labels.
{scope}
- Post one comment on issue #{number} of `{repository}` (not on this issue), with the repo \
MCP connector's `add_issue_comment` or your GitHub connector:
{lines}
  Start no line of that comment with `/claude` or `/reviewed`. Post it once: read the issue's \
comments back before posting again after an unclear answer.
- The deck reads that comment and tells the Work's agent, so tell nobody else. Then finish \
this chat as done. With no verdict {int(CHAT_LIMIT_S // 60)} minutes after this chat opened, \
the deck closes it and has its own reviewer read the design: a verdict posted after that \
counts for nothing.
"""


@dataclass(frozen=True)
class ChatRoute:
    """ChatGPT as the design reviewer (#4722): the code review's chat route, reused."""

    #: Whether a design goes to ChatGPT now: it reviews this deck's code, and the timed
    #: switch to the deck's own reviewers is off.
    wanted: Callable[[], bool]
    #: Open a chat with this title and body: ``(its "owner/repo#n", whether a worker was
    #: started for it)``. Raises when the chat could not be opened.
    open: Callable[[str, str], Awaitable[tuple[str, bool]]]
    #: Close the chat ``owner/repo#n`` with a comment saying why; whether it closed.
    close: Callable[[str, str], Awaitable[bool]]
    astra: Callable[[str], dict | None] = lambda repository: None
    complete: Callable[[], bool] = lambda: True


class AstraUnavailable(Exception):
    """The web definitively declined before launch. Continue with ordinary review."""


#: Why ``Refused`` (#4342): the router drops a waiting request only on ``DECIDED``,
#: ``NO_DESIGN`` or ``CLOSED``, and tries again on every other.
DECIDED = "decided"
NO_DESIGN = "none"
#: The issue is closed (#4675): no code follows on it, so no review of its design.
CLOSED = "closed"
UNREAD = "unread"
OTHER = "other"


class Refused(Exception):
    """Why no design review started, with the HTTP status the deck answers and ``why`` it
    was refused (``DECIDED``, ``NO_DESIGN``, ``CLOSED``, ``UNREAD`` or ``OTHER``)."""

    def __init__(self, detail: str, status: int = 409, why: str = OTHER, comment: str = "") -> None:
        super().__init__(detail)
        self.status = status
        self.why = why
        self.comment = comment


class Busy(Exception):
    """Every reviewer place is taken (#4342): the router keeps the request and tries again."""


async def read_comments(issue: str) -> list[dict] | None:
    """The issue's comments from GitHub, oldest first, or ``None`` when unread."""
    from . import gh_cli

    repository, _, number = issue.partition("#")
    argv = ["gh", "issue", "view", number, "--repo", repository, "--json", "comments"]
    try:
        code, stdout = await gh_cli.run(argv, timeout=20.0)
        found = json.loads(stdout or b"{}").get("comments") if code == 0 else None
    except (OSError, TimeoutError, ValueError, AttributeError):
        return None
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        return None
    return found


async def managed_closed(issue: str) -> bool:
    """A managed request must establish that the issue is open before queueing."""
    from .review_refs import target_closed

    repository, _, number = issue.partition("#")
    try:
        result = await target_closed(repository, int(number))
    except Exception:  # noqa: BLE001 -- any failed closure check is inconclusive
        result = None
    if result is None:
        raise Refused("Cannot confirm whether the issue is open", 503, UNREAD)
    return result


async def read_closed(issue: str) -> bool:
    """Whether the issue is closed on GitHub (#4675). An unread state counts as open: an
    extra review costs less than a Work held back by one failed read."""
    from .review_refs import target_closed

    repository, _, number = issue.partition("#")
    try:
        return number.isdigit() and await target_closed(repository, int(number)) is True
    except (OSError, TimeoutError):  # ``gh_cli.run`` could not start, or got no answer
        return False


Read = Callable[[str], Awaitable[list[dict] | None]]


async def _never_closed(issue: str) -> bool:
    return False


#: What an agent may still do about the design of a closed issue (#4675).
CLOSED_NEXT = (
    "the issue is closed, so its design gets no review (#4675): post no new design here. If"
    " another Work took the design over, that Work posts it on its own issue and asks there. If"
    " the work goes on here, reopen the issue, then read `GET …/design-review` for the next"
    " step. A reviewer already reading the design still gives its verdict"
)

#: What ``status`` tells the agent to do next, by state (#4337).
_NEXT = {
    NONE: f"post a comment opening with `{DESIGN_MARK}` on its own line, then"
    " `POST …/design-review`",
    UNREVIEWED: "no reviewer is on it: `POST …/design-review`. Asking again is safe: while a"
    " reviewer is starting or running on this design comment, it answers that one and starts"
    " no second",
    QUEUED: "it waits for a reviewer place and starts by itself when one frees up: end the"
    " turn; the verdict comes to this chat as a message. Asking again adds nothing",
    REVIEWING: "a reviewer is on it (or still starting): the verdict comes to this chat as a"
    " message; write no code until the verdict and any required owner answers arrive",
    PASS: f"the design passed. {OWNER_WAIT} For any other design, build to it",
    NOTES: CORRECTION,
    GAP: CORRECTION,
    OWNER: OWNER_WAIT,
    AMENDED: "The live design is an amendment, not independently reviewed. " + CORRECTION,
    UNKNOWN: "Reviewed version unknown. Reconcile the original and the live design. " + CORRECTION,
}


async def status(
    issue: str,
    verdicts: Verdicts,
    reviewer: Callable[[str], dict | None],
    read: Read = read_comments,
    queued: dict | None = None,
    closed: Callable[[str], Awaitable[bool]] = _never_closed,
    database=None,
) -> dict:
    """Where the design round of ``issue`` stands, for ``GET …/design-review`` (#4337): an
    agent told "not confirmed" reads here whether its review started, without asking again.

    ``reviewer(comment)`` is the reviewer the deck started on that design comment, as
    ``{"running": bool, ...}``, or ``None``. ``queued`` is the request's waiting entry
    (``work_router.design_queue``), or ``None`` (#4342). Raises ``Refused`` (503) when
    the comments are unread.
    """
    comments = await read(issue)
    if comments is None:
        raise Refused(f"the comments of {issue} could not be read", 503)
    design = newest_design(comments)
    url = str((design or {}).get("url") or "")
    number = comment_id(url)
    verdicts.database = database
    recorded = verdicts.history(issue) if design else {}
    row = verdicts.request(issue)
    original = comment_id(row.get("url", ""))
    spent = reviewed(recorded)
    amended = bool(
        design and original and (original != number or row["body"] != design.get("body"))
    )
    if design and spent:
        now = UNKNOWN if original != spent else AMENDED if amended else recorded[spent]
        shut = await (managed_closed(issue) if database is not None else closed(issue))
        return dict(
            issue=issue,
            design=url,
            state=now,
            reviewer=None,
            closed=shut,
            original=row.get("body", ""),
            review_text=verdicts.texts(issue).get(spent, ""),
            reviewed_comment=spent,
            verdict=recorded[spent],
            amended=amended,
            next=CLOSED_NEXT if shut else _NEXT[now],
        )
    if design and row.get("reply"):
        raise Refused("Design reply awaiting confirmation", 503, UNREAD)
    if queued and queued.get("unknown"):
        return dict(
            issue=issue,
            design=url,
            state=UNKNOWN,
            reviewer=None,
            queue=queued,
            next="Original chat review timed out without a snapshot. Check the original chat "
            "for a late verdict. Do not start another review.",
        )
    number = (original or number) if design else ""
    found = reviewer(number) if number else None
    if database is not None:
        from . import managed_design

        if design and not number:
            raise Refused("Unreadable design comment", 503, UNREAD)
        if await managed_closed(issue):
            return {
                "issue": issue,
                "design": url,
                "state": verdicts.of(issue).get(number, UNREVIEWED) if number else NONE,
                "reviewer": None,
                "closed": True,
                "next": CLOSED_NEXT,
            }
        closed = _never_closed
        attempt = managed_design.read(database, issue).get(issue.lower(), {}).get(number)
        recorded = verdicts.of(issue, strict=True)
        if number in recorded:
            found = None
        elif attempt:
            answer = attempt.answer()
            found = None
            if answer["state"] == REVIEWING:
                found = {
                    "running": True,
                    "starting": attempt.status != "running",
                    "started_at": datetime.fromtimestamp(attempt.started, UTC).isoformat(),
                }
            if answer["state"] == QUEUED:
                answer["queue"] = {
                    "since": datetime.fromtimestamp(attempt.started, UTC).isoformat()
                }
            return {"issue": issue, "design": url, "reviewer": found, "amended": amended, **answer}
    else:
        recorded = verdicts.of(issue)
    if design is None:
        now = NONE
    else:
        now = recorded.get(number, UNREVIEWED) if number else UNREVIEWED
        if now == UNREVIEWED and found and found.get("running"):
            now = REVIEWING
        elif now == UNREVIEWED and queued and queued.get("comment") == number:
            # ChatGPT was asked for this design (#4722): the entry is the record of it.
            now, found = REVIEWING, {"running": True, "chat": queued.get("chat") or ""}
        elif (
            now == UNREVIEWED
            and queued
            and not queued.get("comment")
            and queued.get("astra_comment", number) == number
        ):
            now = QUEUED
    step = _NEXT[now]
    if amended:
        step = "The live design is an amendment. " + step
    if now != REVIEWING and await closed(issue):
        answer = {"issue": issue, "design": url, "state": now, "reviewer": found}
        return {**answer, "closed": True, "next": CLOSED_NEXT}
    if now == UNREVIEWED and found:
        step = (
            "the reviewer started on this design stopped without a verdict:"
            " `POST …/design-review` starts a new one"
        )
    answer = {
        "issue": issue,
        "design": url,
        "state": now,
        "reviewer": found,
        "next": step,
        "amended": amended,
    }
    if now == QUEUED:
        answer["queue"] = queued
    return answer


class DesignRound:
    """The design review of a Work's issue (#4332): starting it, and taking its verdict.
    ``start`` is ``AgentReviewer.start_design``; ``verdicts`` the deck's record."""

    def __init__(
        self,
        start,
        verdicts: Verdicts,
        read: Read = read_comments,
        reviews: Callable[[str, str, str], bool] = lambda token, issue, comment: False,
        closed: Callable[[str], Awaitable[bool]] = _never_closed,
        reviewing: Callable[[str, str], bool] = lambda issue, comment: False,
    ) -> None:
        self._start = start
        self.verdicts = verdicts
        self._read = read
        # ``reviews(token, issue, comment)``: whether ``token`` is the reviewer the deck
        # started on that design (``agent_review.reviews_design``).
        self._reviews = reviews
        # Whether the issue is closed (``read_closed``, #4675).
        self.closed = closed
        # ``reviewing(issue, comment)``: whether the deck's own reviewer is on that design
        # now (``agent_review.design_reviewer``): ChatGPT is then not asked too (#4722).
        self.reviewing = reviewing

    async def _newest(self, issue: str) -> tuple[dict | None, list[dict]]:
        comments = await self._read(issue)
        if comments is None:
            raise Refused(f"the comments of {issue} could not be read", 503, UNREAD)
        return newest_design(comments), comments

    def pending_review(self, issue, database):
        """Under the reservation lock, include attempts on excluded comments too."""
        from . import managed_design

        history = self.verdicts.history(issue)
        reply = self.verdicts.request(issue).get("reply")
        if self.reviewing(issue, "") or (reply is not None and reply.get("comment") not in history):
            return True
        rows = managed_design.read(database, issue).get(issue.lower(), {})
        return any(row.status != "done" or number not in history for number, row in rows.items())

    async def missing(
        self,
        issue: str,
        queued: dict | None = None,
        pull: str = "",
        *,
        database=None,
        proposals=None,
    ) -> str:
        """What holds a code review of ``issue``'s pull requests back (#4332 review): the
        design gap, or "" when the newest design passed or there is none. Unread comments
        hold it too, so no start skips the design gate (``WorkRouterService._design_gap``).

        ``queued`` is the router's waiting entry for this issue's design review, or ``None``.
        While a review of the newest design runs or waits (``waits_for``), the gap says to wait
        for its verdict, not to ask for it again (#4781).

        ``pull`` (``owner/repo#n``) is the pull request whose review would start: a design
        whose ``Not for:`` line names it does not hold it (#5181), but only when that leaves
        no design to review for it. Otherwise the whole issue decides, as with no ``pull``: the
        review ``POST …/design-review`` starts and the series-limit note both read the issue's
        newest design, so a gap about an older one could never be answered (#5183 helpers)."""
        comments = await self._read(issue)
        if comments is None:
            return f"the comments of {issue} could not be read to check its design review"
        from . import managed_design

        if proposals:
            # One snapshot for both the content check and the ordinary applicability rules.
            remaining = dict(proposals)
            kept = []
            seen = set()
            for item in comments:
                if not isinstance(item, dict) or not isinstance(item.get("body"), str):
                    return "Unreadable issue comment"
                url, body = item.get("url"), item["body"]
                if not isinstance(url, str) or not comment_id(url) or url in seen:
                    return "Missing or ambiguous issue comment URL"
                seen.add(url)
                if url not in remaining:
                    kept.append(item)
                elif (
                    not is_design(body)
                    or is_withdrawn(body)
                    or hashlib.sha256(body.encode()).hexdigest() != remaining.pop(url)
                ):
                    return "Design changed or invalid. Inspect the proposal again."
            if remaining:
                return "Unknown design proposal"
            comments = kept
        rows = managed_design.read(database, issue).get(issue.lower(), {})
        if not newest_design(for_pull(comments, pull)):
            return ""
        recorded = self.verdicts.history(issue)
        if reviewed(recorded):
            return ""
        if self.verdicts.request(issue).get("reply"):
            return WAITING_GAP
        bodies = [str(item.get("body") or "") for item in comments]
        urls = [str(item.get("url") or "") for item in comments]
        now = state(bodies, urls, recorded)
        # Even with an empty mapping the final task must never solicit a new review.
        found = (
            "An applicable design has not been reviewed."
            if proposals is not None and now == UNREVIEWED
            else gap(now)
        )
        number = comment_id(str((newest_design(comments) or {}).get("url") or ""))
        number = comment_id(self.verdicts.request(issue).get("url", "")) or number
        if now == UNREVIEWED and number in rows:
            attempt = rows[number]
            found = (
                WAITING_GAP if attempt.status in managed_design.ACTIVE else attempt.answer()["next"]
            )
        elif now == UNREVIEWED and self.waits_for(issue, number, queued):
            found = WAITING_GAP  # a review asked for waits on its verdict, not on the owner
        mine = for_pull(comments, pull)
        if found and len(mine) < len(comments) and _settled(mine, recorded):
            return ""
        if found and await self.closed(issue):
            return f"the issue is closed, so reopen it first (#4675); {found}"
        return found

    def waits_for(self, issue: str, number: str, queued: dict | None) -> bool:
        """Whether a review of ``issue``'s design comment ``number`` was asked and its verdict
        is still to come (#4781): the deck's own reviewer is on it, the request waits for a
        reviewer place (``queued`` names no comment), or ChatGPT was asked for this comment."""
        if not number:
            return False
        if queued is not None:
            comment = str(queued.get("comment") or queued.get("astra_comment") or "")
            if not comment or comment == number:
                return True
        try:
            return bool(self.reviewing(issue, number))
        except Exception:  # noqa: BLE001 - unread: the plain gap, which asks again safely
            log.warning("design-review: reviewer of %s unread", issue, exc_info=True)
            return False

    async def ask(self, issue: str, checkout: str = "", *, target=None, astra=None) -> dict:
        """Start the review of ``issue``'s newest design (``POST
        /api/sessions/<key>/design-review``); ``checkout`` is the asking chat's directory: its
        repository is the code reviewed, whichever repository holds the issue. Raises
        ``Refused`` when there is nothing to review or no reviewer could start, and ``Busy``
        when every reviewer place is taken (the router then keeps it and tries again, #4342)."""
        from .review_refs import ReviewBusy, ReviewError

        url, _number, earlier = target or await self.target(issue)
        asks = {"earlier": earlier} if earlier else {}
        if astra:
            asks["astra"] = astra
        try:
            started = await self._start(issue, url, checkout=checkout, **asks)
        except ReviewBusy as exc:
            raise Busy(str(exc)) from exc
        except ReviewError as exc:
            raise Refused(str(exc)) from exc
        return {
            "issue": issue,
            "design": url,
            "started": started.summary,
            "next": "the verdict comes to this chat as a message, and is posted on the issue;"
            " write no code until the verdict and any required owner answers arrive",
        }

    async def target(self, issue: str) -> tuple[str, str, str]:
        """What a review of ``issue`` would read now: its newest design comment's URL and
        number, and the URL of the design whose gaps it answers ("" in round 1). Raises
        ``Refused`` when there is nothing to review; starts nothing."""
        design, comments = await self._newest(issue)
        if await self.closed(issue):
            raise Refused(
                f"no review of {issue}'s design: {CLOSED_NEXT}",
                why=CLOSED,
            )
        if design is None:
            raise Refused(
                f"{issue} has no design comment: post one opening with `{DESIGN_MARK}` on its"
                " own line, then call this again",
                why=NO_DESIGN,
            )
        url = str(design.get("url") or "")
        number = comment_id(url)
        if not number:
            raise Refused(f"the newest design comment of {issue} has no readable URL", 503)
        history = self.verdicts.history(issue)
        spent = reviewed(history)
        if spent or history.get(number) == OWNER:
            original = self.verdicts.request(issue)
            result = history[spent or number]
            if spent and comment_id(original.get("url", "")) != spent:
                result = UNKNOWN
            elif spent and (spent != number or original["body"] != design["body"]):
                result = AMENDED
            raise Refused(
                f"Design review already settled for {issue} (comment {spent or number}). "
                + _NEXT[result],
                why=DECIDED,
            )
        row = self.verdicts.request(issue)
        if row.get("reply"):
            raise Refused("Design reply awaiting confirmation. Do not resubmit.", 503, UNREAD)
        if not row:
            # Never backdate a live edit to an already dispatched legacy review.
            from . import managed_design

            attempts = managed_design.read(self.verdicts.database, issue).get(issue.lower(), {})
            if attempts or self.reviewing(issue.lower(), ""):
                raise Refused(
                    "Original design version unknown. Await the prior review.", 503, UNREAD
                )
            row = self.verdicts.freeze(issue, url, design["body"])
        return row["url"], comment_id(row["url"]), ""

    def _sent_by_its_reviewer(self, issue: str, verdict: Verdict, token: str) -> None:
        if not self._reviews(token, issue, verdict.comment):
            raise Refused(
                f"only the reviewer the deck started on design comment {verdict.comment} of"
                f" {issue} gives its verdict; ask for one with `POST …/design-review`",
                403,
            )

    async def accept(self, issue: str, verdict: Verdict, token: str) -> str:
        """Whether the deck takes ``verdict``, sent by the chat whose session token is
        ``token``, before posting it: "" when it does, else why it drops it (about a design
        the agent has since replaced). Raises ``Refused`` (403) when the sender is not the
        reviewer the deck started on that design, or (503) when the comments are unread."""
        self._sent_by_its_reviewer(issue, verdict, token)
        return await self.stale(issue, verdict)

    def kept(self, issue: str, verdict: Verdict) -> str:
        """What the deck would record for ``verdict`` now (#4463, ``kept``): read before it is
        posted, so the post says the same."""
        return kept(self.verdicts.of(issue, strict=True), verdict)

    def record(self, issue: str, verdict: Verdict, token: str, text: str = "") -> str:
        """Record ``verdict`` once posted: the gate's evidence. The same sender rule as
        ``accept``, so no path records a verdict ``accept`` would refuse. Returns what it
        recorded: a gap in the last round is notes (#4463, ``kept``). ``text``, the verdict's
        message, is kept with it in the same write (#5049)."""
        self._sent_by_its_reviewer(issue, verdict, token)
        return self.take(issue, verdict, text)

    def take(self, issue: str, verdict: Verdict, text: str = "") -> str:
        """Record the verdict ChatGPT posted on the issue itself (#4722), once: what is
        already recorded for that design comment stands, so a second run after a crash
        records, and answers, the same, and it never replaces the deck's own reviewer's.
        Who may send it is the router's check, against the chat it opened; here is no
        session token to ask. The deck's own reviewer never meets a ChatGPT verdict on its
        design: no chat opens on a design it is on (``reviewing``)."""
        history = self.verdicts.history(issue)
        if reviewed(history) and verdict.comment not in history:
            raise Refused("This Work already has a design review", 409, DECIDED)
        recorded = history.get(verdict.comment)
        if not recorded:
            recorded = kept(history, verdict)
            self.verdicts.record(issue, verdict.comment, recorded, text)
        return recorded

    async def stale(self, issue: str, verdict: Verdict) -> str:
        """Why ``verdict`` is about no design the agent still stands by, or "". A verdict
        naming no design comment is refused before this. Raises ``Refused`` when unread."""
        design, comments = await self._newest(issue)
        number = comment_id(str((design or {}).get("url") or ""))
        request = self.verdicts.request(issue)
        original = comment_id(request.get("url", "")) or request.get("reply", {}).get("comment")
        if verdict.comment in (number, original):
            return ""
        if verdict.comment in withdrawn_numbers(comments):
            return f"{issue}'s design comment {verdict.comment} was withdrawn for a narrow fix"
        return f"{issue}'s newest design is comment {number or 'unknown'}, not {verdict.comment}"
