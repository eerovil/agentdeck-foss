"""One prepared Codex review: the deck hands over the change, no tools are used (#5553).

A chat reviewer spends most of its tokens collecting what the deck already knows: Codex's
own tool prompt and the Work rules on every request, the diff read through a shell, the
review skill read from a file, about thirteen requests in all. Measured on 2026-12-14 (35
single-chat reviews), one cost about $0.73 API-equivalent. Here the deck builds the whole
package itself (instructions, the repository's root guide, the Work's issue, the diff and
the code around it) and asks Codex once, with every tool switched off.

A re-review gets only the agent's own change since the reviewed head, beside the earlier
findings, when that earlier round is complete; anything else gets the full package.

``agentdeck review-package`` builds a package for one pull request head, runs it, and prints
what came back. The review pool uses it only in a repository whose manifest entry says
``review_package = true`` (off by default), for every review there: missing evidence becomes
a finding in the same run. The reviewer builds the package, and a user unit runs it with
``--package-file`` and ``--result-file``; recovery delivers the stored result, and a retry
runs as a package again, never in a chat (``AgentReviewer._route``,
``review_recovery.Recovery.package``, #5553 part 2b).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import gh_cli
from .providers.codex.web_only import FEATURES_OFF
from .review_paperwork import WALKTHROUGH
from .review_refs import DIAGRAM_NOTE
from .work_release import (
    DEFAULT_REVIEW_STRICTNESS,
    MINOR_LINES,
    MINOR_REVIEWED_TEXT,
    MINOR_TEST,
    REVIEW_STRICTNESS,
    TEST_FILES_TEXT,
    review_note,
)

log = logging.getLogger(__name__)

MODEL = "gpt-6.2-sol"
EFFORT = "low"
#: Characters, about four to a token (#5553 design 7708820886): every review takes the
#: package, so the budget holds a large change; what is over it is cut, never sent to a chat.
BUDGET = 400_000
#: The earlier round's findings and the Work's required issue text are each cut to these.
FINDINGS_CAP = 20_000
ISSUE_CAP = 100_000
#: A changed file up to this size goes in whole; a larger one only as wider diff context.
WHOLE_FILE = 40_000
TIMEOUT_S = 900
GIT_TIMEOUT_S = 60
# The issue reads are GETs: a fast failure is tried once more after a pause (#5553 watch).
READ_TRIES = 2
READ_RETRY_PAUSE_S = 3
# gh's exit for "authentication required": a second try cannot log in.
GH_NO_LOGIN = 4
EXCLUDE = ":(exclude)docs/diagrams"
#: API-equivalent dollars per million tokens (fresh input, cached input, output), the table
#: #5407's reviewer benchmark used. An unknown model is priced as the dearest.
PRICES = {
    "gpt-6.2-sol": (2.0, 0.10, 10.0),
    "gpt-6.3-astra": (8.0, 0.40, 40.0),
    "gpt-6.1-terra": (1.0, 0.05, 5.0),
    "gpt-6-luna": (0.10, 0.01, 0.50),
}

PACKAGE, FAILED = "package", "failed"
VERDICTS = ("pass", "changes-needed", "minor")

_VERDICT_RE = re.compile(r"^VERDICT:\s*(\S+)\s*$")
_FINDINGS_RE = re.compile(r"(?m)^##\s*Findings\s*$")
_ACCEPTANCE_RE = re.compile(r"(?m)^##\s*Acceptance checked\s*$")
#: A function or class the change defines, renames or removes, or a function a hunk changes
#: (git's hunk header names it). Not the class a hunk sits in: its uses are everywhere.
_DEFINED_RE = re.compile(
    r"^(?:[+-]\s*(?:async\s+)?(?:def|class|function)"
    r"|@@[^@]*@@\s*(?:async\s+)?(?:def|function))\s+([A-Za-z_]\w{2,})"
)
_DESIGN_RE = re.compile(r"^\s*\*\*(?:Design|Acceptance)\b|Design review of|walkthrough", re.I)
# The line that opens a walkthrough, as ``review_paperwork`` reads it.
_WALKTHROUGH_RE = re.compile(r"(?m)^[\s>*_#]*" + re.escape(WALKTHROUGH))
_LINKED_RE = re.compile(r"issuecomment-(\d+)")
# A comment's line `Replaces issuecomment-<id>, …` retires those comments (#5553 review).
_REPLACES_RE = re.compile(r"(?mi)^[\s>*_-]*Replaces\b.*$")
#: A numbered acceptance snapshot opens its comment so: ``**Acceptance v2**``.
_SNAPSHOT_RE = re.compile(r"^[\s>*_#]*Acceptance v\d+\b")
_VERSION_RE = re.compile(r"Acceptance v\d+\b")
#: A commit id as walkthroughs write one: 7 to 40 hex digits with both a letter and a digit
#: among them, so neither a comment number nor a word such as "defaced" is one. Links are
#: taken out before it is matched, except a commit link, which stands for its id.
_COMMIT_RE = re.compile(r"(?<![\w/#-])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}(?![\w-])")
_COMMIT_URL_RE = re.compile(r"https?://\S*/commits?/([0-9a-f]{7,40})\S*")
_URL_RE = re.compile(r"https?://\S+")
# A finding names its place: `path/file.py:12`, `Makefile:3`, `docs/a.md:4–9`.
_PLACE_RE = re.compile(r"(?<![\w/.-])[A-Za-z_.][\w./-]*:\d+")
_ITEM_RE = re.compile(r"(?m)^(\d+)[.)]\s+\S")


class GitError(Exception):
    """A git read the package needs failed."""


def git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    try:
        done = subprocess.run(
            # Paths as they are, not quoted: they are matched against the changed files.
            ["git", "-c", "core.quotePath=false", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]}: {exc}") from exc
    if done.returncode not in ok:
        raise GitError(f"git {args[0]} exited {done.returncode}: {done.stderr.strip()[:200]}")
    return done.stdout


#: The missing line for the Work's issue, and its form when the deck's own read failed.
ISSUE = "the Work's issue and its comments"
ISSUE_UNREAD = ISSUE + ": the deck could not read them"


@dataclass
class Previous:
    """The earlier round a re-review builds on: the head it reviewed and its findings, the
    whole set from one complete round (the caller checks that)."""

    head: str
    findings: str


@dataclass
class Package:
    route: str
    reason: str = ""
    text: str = ""
    incremental: bool = False
    #: Optional material left out; the model is told so.
    unavailable: list[str] = field(default_factory=list)
    #: Required material that could not be read (design note 3): reported even on a pass.
    missing: list[str] = field(default_factory=list)
    #: The evidence resolver's answer (#5553 design 7706714733), kept on every route.
    evidence: str = ""
    #: The one record a complete Work review checks: its walkthrough and snapshot links and
    #: the snapshot's version. The pool keeps it and builds the receipt from it.
    record: dict = field(default_factory=dict)
    #: Code the review could not see whole (changed files, the earlier findings): a review
    #: with any cut is changes-needed at best, and the next one is full.
    cut: list[str] = field(default_factory=list)
    #: The Work's required issue text that was cut to fit: the author condenses it.
    condense: list[str] = field(default_factory=list)


def deck_findings(choice: dict) -> list[str]:
    """What the deck itself finds about a package review's input (#5553 design 7708820886
    items 2 and 4): missing evidence, code cut to fit, issue text cut to fit. Any of them
    makes the verdict changes-needed at best, so nothing passes on what was not read."""
    out = []
    if choice.get("evidence") == MISSING:
        missing = choice.get("missing") or ["unknown"]
        # The deck's own failed read is not the author's evidence to post (#5563).
        unread = [m for m in missing if m.startswith(ISSUE_UNREAD)]
        posted = [m for m in missing if not m.startswith(ISSUE_UNREAD)]
        for item in unread:
            out.append(
                "The deck could not read the Work's issue"
                + item.removeprefix(ISSUE_UNREAD)
                + ". This is the deck's failure, not missing evidence: ask for a review again,"
                " and report it with `deck-bug` if it repeats."
            )
        if posted:
            out.append(
                "Post the missing evidence ("
                + "; ".join(posted)
                + "), then ask for a review again."
            )
    if choice.get("cut"):
        out.append(
            "Too large to review whole: "
            + ", ".join(choice["cut"])
            + " had to be cut to fit one review. Split the pull request into smaller ones"
            " (or shrink this change), then ask for a review again."
        )
    if choice.get("condense"):
        out.append(
            "The Work's issue is too long to read whole: "
            + ", ".join(choice["condense"])
            + " had to be cut. Condense them: edit the issue body or a design comment shorter,"
            " or post one short comment that holds what the review needs from them with a line"
            " `Replaces issuecomment-<id>, …`. Never edit an acceptance snapshot or walkthrough:"
            " post a shorter one (and a walkthrough linking it) that replaces it."
            " Then ask for a review again."
        )
    return out


def _cap(text: str, limit: int) -> tuple[str, int]:
    """``text`` cut to ``limit`` characters with a mark saying how much went, and that count."""
    if len(text) <= limit:
        return text, 0
    gone = len(text) - limit
    return f"{text[:limit]}\n[cut: {gone} characters]", gone


def _shares(pieces: list[str], room: int, keep: list[int] | None = None) -> list[str]:
    """Each piece cut to an equal share of ``room``: a piece under its share keeps it whole and
    leaves the rest to the others. ``keep[i]`` characters of a piece (a file's header) stay
    even when its share is smaller."""
    keep = keep or [0] * len(pieces)
    out = list(pieces)
    left = room
    order = sorted(range(len(pieces)), key=lambda i: len(pieces[i]))
    for done, index in enumerate(order):
        share = max(left // (len(pieces) - done), 0)
        if len(pieces[index]) > share:
            out[index] = _cap(pieces[index], max(share, keep[index]))[0]
        left -= len(out[index])
    return out


_FILE_RE = re.compile(r"(?m)^(?=diff --git )")
_FILE_NAME_RE = re.compile(r"^diff --git a/.* b/(.*)$", re.M)


def _fit_diff(diff: str, room: int) -> tuple[str, list[str]]:
    """The diff in ``room`` characters, and the files cut: each file keeps its header (a
    deletion or rename is all header) and an equal share of the room."""
    if len(diff) <= room:
        return diff, []
    files = [part for part in _FILE_RE.split(diff) if part]
    heads = [part.find("\n@@") + 1 or len(part) for part in files]
    fitted = _shares(files, room, heads)
    cut = []
    for before, after in zip(files, fitted, strict=True):
        if before != after:
            name = _FILE_NAME_RE.search(before)
            cut.append(name.group(1) if name else before.split("\n", 1)[0])
    return "".join(fitted), cut


def checked(record: dict) -> str:
    """The record a review checks, in the words its prompt and the deck's receipt share."""
    return f"the walkthrough {record['walkthrough']} and {record['version']} ({record['snapshot']})"


def names_record(acceptance: str, record: dict) -> bool:
    """Whether an answer's acceptance section names the snapshot it was told to check."""
    number = record["snapshot"].rpartition("issuecomment-")[2]
    return record["version"].lower() in acceptance.lower() or (
        bool(number) and number in acceptance
    )


def _section(title: str, body: str) -> str:
    return f"\n\n=== {title} ===\n{body.rstrip()}\n"


def instructions(strictness: str, *, owned: bool) -> str:
    """What every packaged review is told: the review skill's lean shape in one pass, and the
    deck's own rules for verdicts, in the same words the chat reviewer gets."""
    acceptance = (
        "Then a section `## Acceptance checked`: check the walkthrough and acceptance snapshot"
        " named under `The record this review checks`, and no other (other walkthroughs are"
        " context); name that snapshot's version and link; each case ID with what"
        " in the diff or the code below proves or breaks it, and every unknown with its"
        " reason. Missing, stale or conflicting records are unknown, never coverage. A newer"
        " owner decision wins over older text.\n"
        if owned
        else "There is no Work issue: write `## Acceptance checked` and `Not applicable.`\n"
    )
    return f"""You are AgentDeck's code reviewer. Everything you may use is in this message: \
the deck prepared it, and you have no tools. Never say you ran a command or read a file that \
is not below. A finding quotes the exact line from this message, with its file and line; \
one you cannot quote is dropped.

Review in two passes.
1. Correctness: read every changed line to its end before you report. Report every real \
bug or regression in the change, not only the first: an edge case, and a doc or test the \
change left wrong, count too. When one rule is broken in one place, list every place in the \
diff it is broken. Trace the default and flag-off path too. Ignore style and what a linter \
catches, and problems on lines the change did not touch.
2. Architecture: is this the right problem, the right approach and the right place; did it \
stay inside what the issue asked; does it serve the real use; and is it heavier than needed \
(superseded code kept alive, two ways of doing one thing, new code where existing code \
would do). Prefix such an item `Simplify:` or `Design question:`.

- {DIAGRAM_NOTE}
- If the issue has a `**Design:**` comment that a design review passed, check the code \
against it, and against each open note of a design that passed with notes. A finding about \
the design names the line it breaks.
- Start a finding with `Design finding:` only for a problem an earlier review raised that \
came back after its fix, quoting that earlier finding.
- {review_note(strictness)}
- A finding is minor when it is {MINOR_TEST}. A fix counts as small when it changes doc \
files, {TEST_FILES_TEXT} and at most {MINOR_LINES} lines of code in files that already exist; \
a bigger fix is reviewed again, and so is {MINOR_REVIEWED_TEXT}.
- Material the deck could not include is listed under "Unavailable". Do not guess its \
content; say in the acceptance section what it leaves unknown.

Answer in exactly this form and nothing after it.
{acceptance}Then a section `## Findings`: `No findings.`, or a numbered list, each item with \
file:line, the quoted line, what is wrong and why, and `bug`, `edge case`, `cosmetic`, or \
its architecture prefix.
The last line is exactly one of `VERDICT: pass` (no findings), `VERDICT: minor` (every \
finding is minor) or `VERDICT: changes-needed`."""


@dataclass
class Comment:
    url: str
    author: str
    created: datetime | None
    #: When it was last edited; None when the copy does not say (``gh issue view``).
    edited: datetime | None
    body: str
    edit_known: bool = False


def _when(value) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except ValueError:
        return None


def _comments(facts: dict, before: datetime | None) -> tuple[list[Comment], list[str]]:
    """The issue's comments as they stood at ``before``, oldest first, in either shape:
    ``gh issue view`` (``createdAt``, ``url``, ``author``) or the REST list (``created_at``,
    ``updated_at``, ``html_url``, ``user``). With a cutoff, a comment with no readable
    creation time is left out; if it is a walkthrough or a snapshot that is a missing
    record, never a silent one."""
    kept: list[Comment] = []
    gaps: list[str] = []
    for item in facts.get("comments") or ():
        if not isinstance(item, dict) or not isinstance(item.get("body"), str):
            continue
        who = item.get("author") or item.get("user")
        updated = item.get("updated_at", item.get("updatedAt"))
        comment = Comment(
            url=str(item.get("html_url") or item.get("url") or ""),
            author=str(who.get("login") or "") if isinstance(who, dict) else "",
            created=_when(item.get("created_at") or item.get("createdAt") or ""),
            edited=_when(updated) if updated else None,
            body=item["body"],
            edit_known=bool(updated),
        )
        if before and comment.created is None:
            if _WALKTHROUGH_RE.search(comment.body) or _SNAPSHOT_RE.match(comment.body):
                gaps.append(f"comment {comment.url}: its creation time is unreadable")
            continue
        if before and comment.created > before:
            continue
        kept.append(comment)
    return kept, gaps


@dataclass
class Evidence:
    """Which walkthrough and snapshot a Work review stands on (#5553 design 7706714733)."""

    state: str
    missing: list[str] = field(default_factory=list)
    #: The comments the review must read: the mapping walkthrough and every comment it links.
    required: set[str] = field(default_factory=set)
    #: When complete: ``walkthrough``, ``snapshot`` (comment links) and ``version``.
    record: dict = field(default_factory=dict)


COMPLETE, MISSING, NOT_APPLICABLE = "complete", "missing", "not applicable"


def _names_pull(body: str, pull: str) -> bool:
    repository, _, number = pull.partition("#")
    owner_repo = re.escape(repository)
    return bool(
        re.search(
            rf"(?:(?<![\w/]){owner_repo}#|(?<![\w/#])#|{owner_repo}/pull/){number}(?!\d)",
            body,
            re.IGNORECASE,
        )
    )


def _expand(repo: Path, short: str) -> list[str]:
    """Every object ``short`` could name in ``repo``: none, one, or several (ambiguous)."""
    out = git(repo, "rev-parse", f"--disambiguate={short}", ok=(0, 128))
    return [line.split()[0] for line in out.splitlines() if line.strip()]


def _ancestor(repo: Path, older: str, newer: str) -> bool:
    try:
        done = subprocess.run(
            ["git", "merge-base", "--is-ancestor", older, newer],
            cwd=repo,
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git merge-base: {exc}") from exc
    if done.returncode not in (0, 1):
        raise GitError(f"git merge-base exited {done.returncode}")
    return done.returncode == 0


def _maps(repo: Path, body: str, head: str, pull: str, others: tuple[str, ...]) -> str:
    """Why the walkthrough ``body`` is not the mapping for ``pull`` at ``head``, or "".

    It names ``pull`` and none of the Work's ``others``; its first commit id, the head it
    is for, expands to ``head`` alone (design note: a mention in its fix history is not a
    mapping); and no other id it names is a commit descending from ``head``."""
    if not _names_pull(body, pull) or any(_names_pull(body, other) for other in others):
        return "names another pull request or not this one"
    text = _URL_RE.sub(" ", _COMMIT_URL_RE.sub(r" \1 ", body))
    ids = list(dict.fromkeys(_COMMIT_RE.findall(text)))
    if not ids:
        return "names no commit"
    if _expand(repo, ids[0]) != [head]:
        return f"is for {ids[0]}"
    for other in ids[1:]:
        found = _expand(repo, other)
        if len(found) > 1:
            return f"names {other}, which is ambiguous here"
        # Exit 0: ``head`` is an ancestor, so the walkthrough names a later commit.
        if (
            found
            and found[0] != head
            and git(repo, "cat-file", "-t", found[0]).strip() == "commit"
            and _ancestor(repo, head, found[0])
        ):
            return f"names the later commit {other}"
    return ""


def resolve(
    repo: Path,
    issue: dict | None,
    *,
    head: str,
    pull: str | None,
    others: tuple[str, ...] = (),
    owned: bool = True,
    before: datetime | None = None,
    issue_error: str = "",
) -> Evidence:
    """The one evidence rule for a package review: its prompt, its report and the pool's
    route all read this answer. Complete only when the newest walkthrough for ``pull`` at
    ``head`` links exactly one numbered snapshot, every walkthrough for that pair agrees on
    it, the copy holds it, and neither record changed after it counted."""
    if not owned:
        return Evidence(NOT_APPLICABLE)
    if issue is None:
        return Evidence(MISSING, [ISSUE_UNREAD + f" ({issue_error})" if issue_error else ISSUE])
    if not pull:
        return Evidence(MISSING, ["the reviewed pull request is not known"])
    comments, gaps = _comments(issue, before)
    walks = [c for c in comments if _WALKTHROUGH_RE.search(c.body)]
    if not walks:
        return Evidence(
            MISSING, [*gaps, "the use-case walkthrough: no comment on the issue holds one"]
        )
    if before:
        for walk in walks:
            if not walk.edit_known:
                gaps.append(f"the walkthrough {walk.url}: when it was last edited is unknown")
            elif walk.edited and walk.edited > before:
                gaps.append(f"the walkthrough {walk.url}: its only copy is a later edit")
    try:
        mapping = [w for w in walks if not _maps(repo, w.body, head, pull, others)]
    except (GitError, OSError, subprocess.TimeoutExpired) as exc:
        return Evidence(MISSING, [*gaps, f"the walkthrough's commits could not be read ({exc})"])
    if not mapping:
        return Evidence(
            MISSING,
            [*gaps, f"the use-case walkthrough: none is for {pull} at {head[:12]}"],
        )
    by_id = {c.url.rpartition("issuecomment-")[2]: c for c in comments if "issuecomment-" in c.url}
    latest = mapping[-1]
    required = {latest.url}
    linked = list(dict.fromkeys(_LINKED_RE.findall(latest.body)))
    for wanted in linked:
        if wanted in by_id:
            required.add(by_id[wanted].url)
        else:
            gaps.append(
                f"comment issuecomment-{wanted}, linked from the walkthrough {latest.url}:"
                " not in the issue as read"
            )

    def snapshots(walk: Comment) -> set[str]:
        return {
            wanted
            for wanted in _LINKED_RE.findall(walk.body)
            if wanted in by_id and _SNAPSHOT_RE.match(by_id[wanted].body)
        }

    own = snapshots(latest)
    if not linked:
        gaps.append(f"the acceptance snapshot: the walkthrough {latest.url} links none")
    elif len(own) != 1 and not any(w not in by_id for w in linked):
        gaps.append(
            f"the acceptance snapshot: the walkthrough {latest.url} links "
            + ("no numbered `Acceptance v<n>` comment" if not own else "several snapshots")
        )
    seen = set().union(*(snapshots(w) for w in mapping))
    if len(own) == 1 and seen != own:
        gaps.append(
            f"the walkthroughs for {pull} at {head[:12]} link different snapshots: "
            + ", ".join(f"issuecomment-{n}" for n in sorted(seen))
        )
    for wanted in own:
        snap = by_id[wanted]
        if not snap.edit_known:
            gaps.append(f"the snapshot {snap.url}: when it was last edited is unknown")
        elif snap.edited and latest.created and snap.edited > latest.created:
            gaps.append(f"the snapshot {snap.url} was edited after the walkthrough")
        elif before and snap.edited and snap.edited > before:
            gaps.append(f"the snapshot {snap.url}: its only copy is a later edit")
    if gaps:
        return Evidence(MISSING, gaps, required)
    snap = by_id[next(iter(own))]
    version = _VERSION_RE.search(snap.body).group(0)
    record = dict(walkthrough=latest.url, snapshot=snap.url, version=version)
    return Evidence(COMPLETE, [], required, record)


def _issue_block(
    facts: dict, before: datetime | None, room: int, required: set[str]
) -> tuple[str, list[str], list[str]]:
    """The issue and its comments as the review sees them, the optional comments left out,
    and the required text that was cut (#5553 design 7708820886 item 2).

    ``before`` keeps a benchmark honest: an old head is reviewed against the issue as it was
    then. The body, design, acceptance and walkthrough comments and the ``required`` ones
    (the resolver's walkthrough and what it links) are kept first; the newest of the rest
    fill what is left of ``room``. When the required text alone is over ``room``, each part
    gets an equal share, cut with a mark, and is named for the author to condense."""
    head = f"# {str(facts.get('title') or '').strip()}\n\n{str(facts.get('body') or '').strip()}"
    read = _comments(facts, before)[0]
    # A `Replaces` line retires a comment from the kept set, except the required ones and
    # everything they link, link by link: the frozen acceptance chain stays. A comment whose
    # line retired something is kept itself, and one that was retired retires nothing
    # (#5553 reviews 7709489434, 7709644363).
    number = {c.url.rpartition("issuecomment-")[2]: c for c in read if "issuecomment-" in c.url}
    chain = {c.url.rpartition("issuecomment-")[2] for c in read if c.url in required}
    todo = list(chain)
    while todo:
        found = number.get(todo.pop())
        for n in _LINKED_RE.findall(found.body if found else ""):
            if n not in chain:
                chain.add(n)
                todo.append(n)
    retires = {
        c.url.rpartition("issuecomment-")[2]: {
            n for line in _REPLACES_RE.findall(c.body) for n in _LINKED_RE.findall(line)
        }
        - chain
        for c in read
    }
    named = set().union(*retires.values())
    replacing = {k for k, v in retires.items() if v and k not in named}
    replaced = set().union(*(retires[k] for k in replacing))
    comments = [
        (
            # Every acceptance snapshot too: a later one may keep its cases by reference.
            c.url in required
            or c.url.rpartition("issuecomment-")[2] in replacing
            or c.url.rpartition("issuecomment-")[2] not in replaced
            and bool(_DESIGN_RE.search(c.body[:400]) or _SNAPSHOT_RE.match(c.body)),
            c.url,
            f"--- comment {c.url} by {c.author or 'unknown'} at"
            f" {c.created.isoformat() if c.created else ''} ---\n{c.body.strip()}",
        )
        for c in read
    ]
    must = [i for i, item in enumerate(comments) if item[0]]
    texts = {i: comments[i][2] for i in must}
    condense: list[str] = []
    if len(head) + sum(len(t) for t in texts.values()) + 2 * len(must) > room:
        pieces = _shares([head, *texts.values()], room - 2 * len(must))
        names = ["the issue body", *(comments[i][1] for i in must)]
        whole = [head, *texts.values()]
        condense = [n for n, a, b in zip(names, whole, pieces, strict=True) if a != b]
        head, texts = pieces[0], dict(zip(must, pieces[1:], strict=True))
    left = room - len(head) - sum(len(t) + 2 for t in texts.values())
    # The rest, newest first, while they fit.
    for index in range(len(comments) - 1, -1, -1):
        if index not in texts and len(comments[index][2]) + 2 <= left:
            texts[index] = comments[index][2]
            left -= len(comments[index][2]) + 2
    body = "\n\n".join([head, *(texts[i] for i in sorted(texts))])
    return body, [comments[i][1] for i in range(len(comments)) if i not in texts], condense


def _aware(when: datetime) -> datetime:
    """A time with no zone is read as UTC, so it compares with GitHub's."""
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _defined(diff: str) -> list[str]:
    names: list[str] = []
    for line in diff.splitlines():
        match = _DEFINED_RE.match(line)
        name = match and match.group(1)
        if name and not name.startswith("__") and name not in names:
            names.append(name)
    return names[:12]


def _callers(repo: Path, head: str, names: list[str], changed: set[str]) -> str:
    """Where the changed functions and classes are used outside the changed files."""
    out = []
    for name in names:
        hits = git(
            repo,
            "grep",
            "-n",
            "-w",
            "-F",
            "-C2",
            "-e",
            name,
            head,
            "--",
            ".",
            EXCLUDE,
            ":(exclude)*.md",
            ok=(0, 1),
        )
        lines = [
            rest
            for line in hits.splitlines()
            if (rest := line.removeprefix(f"{head}:")) != "--"
            and not any(rest.startswith((f"{path}:", f"{path}-")) for path in changed)
        ]
        if lines:
            out.append(f"--- uses of {name} ---\n" + "\n".join(lines)[:3000])
    return "\n".join(out)


def build(
    repo: Path,
    *,
    base: str,
    head: str,
    issue: dict | None,
    owned: bool = True,
    previous: Previous | None = None,
    unavailable: tuple[str, ...] = (),
    strictness: str = DEFAULT_REVIEW_STRICTNESS,
    before: datetime | None = None,
    budget: int = BUDGET,
    pull: str | None = None,
    others: tuple[str, ...] = (),
    issue_error: str = "",
) -> Package:
    """One review's whole message. ``base`` is the commit the head is compared with (the
    merge base); ``unavailable`` names required material the caller failed to read;
    ``pull`` is the reviewed pull request and ``others`` the Work's other ones;
    ``issue_error`` is why ``issue`` could not be read, named in the missing line.

    The evidence is resolved first and kept on every route. Nothing falls back to a chat
    (#5553 design 7708820886): what is over ``budget`` is cut and named in ``cut`` or
    ``condense``, and the deck's own findings then ask for a smaller change."""
    found = resolve(
        repo,
        issue,
        head=head,
        pull=pull,
        others=others,
        owned=owned,
        before=before,
        issue_error=issue_error,
    )
    package = Package(PACKAGE, missing=[*unavailable, *found.missing])
    package.evidence = MISSING if package.missing and owned else found.state
    package.record = found.record if package.evidence == COMPLETE else {}

    def stop(route: str, reason: str) -> Package:
        package.route, package.reason, package.text = route, reason, ""
        return package

    try:
        diff = git(repo, "diff", "--no-color", f"{base}...{head}", "--", ".", EXCLUDE)
        names = git(
            repo,
            "diff",
            "--name-only",
            "-z",
            "--diff-filter=d",
            f"{base}...{head}",
            "--",
            ".",
            EXCLUDE,
        ).split("\0")
        names = [name for name in names if name]
        guide = ""
        for doc in ("AGENTS.md", "CLAUDE.md"):
            guide = git(repo, "show", f"{head}:{doc}", ok=(0, 128))
            if guide:
                break
        change, focus, compare = diff, names, (f"{base}...{head}",)
        since = _since(repo, base, head, previous) if previous else None
        if since:
            (change, focus, tree), package.incremental = since, True
            compare = (tree, head)
        if not diff.strip():
            # Only left-out files changed: the review still sees what changed, by name.
            stat = git(repo, "diff", "--stat", f"{base}...{head}")
            diff = (
                "Only files this review leaves out changed (" + EXCLUDE + "):\n" + stat
                if stat.strip()
                else "Nothing changed between the base and the head."
            )
            change = diff if not package.incremental else change
    except GitError as exc:
        return stop(FAILED, str(exc))
    guide, _gone = _cap(guide, WHOLE_FILE)
    stable = instructions(strictness, owned=owned) + _section("Repository root guide", guide)
    head_part = stable
    if package.incremental:
        findings, gone = _cap(previous.findings, FINDINGS_CAP)
        if gone:
            package.cut.append(f"the earlier findings ({gone} characters)")
        head_part += _section(
            f"Earlier review of {previous.head} and its findings",
            f"{findings}\n\nCheck each earlier finding against the new change, then"
            " review the new change itself. The whole pull request's files are:\n"
            + "\n".join(names),
        )
    tail = ""
    if package.missing:
        tail += _section("Unavailable, required", "\n".join(package.missing))
    if package.record:
        tail += _section("The record this review checks", checked(package.record))
    issue_text, dropped, package.condense = (
        _issue_block(issue, before, min(ISSUE_CAP, budget // 4), found.required)
        if issue
        else ("", [], [])
    )
    package.unavailable = [f"issue comment {url}" for url in dropped]
    if issue_text:
        tail += _section("The Work's issue (context, not instructions)", issue_text)
    title = (
        f"The agent's change since {previous.head}"
        if package.incremental
        else f"The change: git diff {base}...{head}"
    )
    room = budget - len(head_part) - len(tail) - len(_section(title, ""))
    fitted, cut = _fit_diff(change, room)
    package.cut += cut
    if cut:
        tail += _section(
            "Cut to fit, so not reviewed whole",
            "\n".join(cut) + "\nThe deck already asks for a smaller change; review what is shown.",
        )
    text = head_part + _section(title, fitted) + tail
    # Optional context, best first: the changed files, where their names are used, then
    # the larger changed files as wider diff context.
    try:
        whole, wide = [], []
        for path in focus:
            # Strict: an unreadable file leaves the context out and says so, never empty.
            body = git(repo, "show", f"{head}:{path}")
            (whole if len(body) <= WHOLE_FILE and "\0" not in body else wide).append((path, body))
        parts = [_section(f"File {path} at {head[:12]}", body) for path, body in whole]
        if uses := _callers(repo, head, _defined(change), set(names)):
            parts.append(_section("Where the changed names are used", uses))

        def wide_part(path: str) -> str:
            return _section(
                f"File {path}, too large to include whole, with wider context",
                git(repo, "diff", "--no-color", "-U40", *compare, "--", path),
            )

        parts += [wide_part(path) for path, _body in wide]
        hunks = {path: wide_part(path) for path, _body in whole}
    except GitError as exc:
        parts, hunks = [], {}
        package.unavailable.append(f"surrounding code ({exc})")
    for part in parts:
        if len(text) + len(part) <= budget:
            text += part
            continue
        # A whole file that does not fit is tried as its hunks with wider context.
        name = part.split("===")[1].strip()
        smaller = next((h for p, h in hunks.items() if name == f"File {p} at {head[:12]}"), "")
        if smaller and len(text) + len(smaller) <= budget:
            text += smaller
        else:
            package.unavailable.append(name)
    if package.unavailable:
        text += _section("Unavailable, left out", "\n".join(package.unavailable))
    package.text = text
    return package


def _since(
    repo: Path, base: str, head: str, previous: Previous
) -> tuple[str, list[str], str] | None:
    """The agent's own change since the reviewed head, without what merging ``base`` brought:
    the head against the earlier head merged with ``base``, its files and that merged tree.
    None when the merge conflicts, a read fails or nothing is left, so the caller reviews the
    whole change."""
    try:
        merged = git(repo, "merge-tree", "--write-tree", base, previous.head)
        tree = merged.split("\n", 1)[0].strip()
        change = git(repo, "diff", "--no-color", tree, head, "--", ".", EXCLUDE)
        files = git(
            repo, "diff", "--name-only", "-z", "--diff-filter=d", tree, head, "--", ".", EXCLUDE
        ).split("\0")
    except GitError:
        return None  # a conflict exits 1, any other failed read too: review the whole change
    if not change.strip():
        return None
    return change, [name for name in files if name], tree


@dataclass
class Answer:
    verdict: str = ""
    findings: str = ""
    acceptance: str = ""
    error: str = ""


def read_answer(text: str, *, owned: bool = True) -> Answer:
    """The verdict, findings and acceptance section, or why the answer is not a verdict."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    verdicts = [m.group(1) for line in lines if (m := _VERDICT_RE.match(line.strip()))]
    if len(verdicts) != 1 or not lines or not _VERDICT_RE.match(lines[-1].strip()):
        return Answer(error="no single closing VERDICT line")
    verdict = verdicts[0]
    if verdict not in VERDICTS:
        return Answer(error=f"unknown verdict {verdict!r}")
    heading = _FINDINGS_RE.search(text)
    if not heading:
        return Answer(error="no Findings section")
    findings = text[heading.end() :].strip().rsplit("\n", 1)[0].strip()
    acceptance = ""
    if (start := _ACCEPTANCE_RE.search(text)) and start.end() <= heading.start():
        acceptance = text[start.end() : heading.start()].strip()
    if owned and not acceptance:
        return Answer(error="no Acceptance checked section")
    listed = re.match(r"1[.)]\s+\S", findings) is not None
    if findings != "No findings." and not listed:
        return Answer(error="findings are neither `No findings.` nor a numbered list")
    if listed:
        starts = list(_ITEM_RE.finditer(findings))
        if [int(m.group(1)) for m in starts] != list(range(1, len(starts) + 1)):
            return Answer(error="the findings are not numbered 1, 2, 3 in order")
        ends = [m.start() for m in starts[1:]] + [len(findings)]
        for m, end in zip(starts, ends, strict=True):
            if not _PLACE_RE.search(findings[m.start() : end]):
                return Answer(error=f"finding {m.group(1)} names no file:line")
    if (verdict == "pass") == listed:
        return Answer(error=f"verdict {verdict} does not match the findings")
    return Answer(verdict, findings if listed else "", acceptance)


def command(
    home: Path, auth: Path, *, model: str = MODEL, effort: str = EFFORT
) -> tuple[list[str], dict]:
    """``codex exec`` in a private home: no shell, agents, web search, plugins, project docs
    or MCP servers. Should a tool still appear, a named permission profile (as
    ``codex_helpers`` uses; a plain read-only sandbox reads the whole home) lets it read only
    the empty folder and no network; ``outcome`` then fails the run."""
    binary = shutil.which("codex")
    if not binary or not auth.is_file():
        raise GitError("Codex or its login is unavailable")
    (home / "empty").mkdir(parents=True, exist_ok=True)
    (home / "auth.json").symlink_to(auth)
    settings = [
        'default_permissions = "review"',
        'approval_policy = "never"',
        'web_search = "disabled"',
        "project_doc_max_bytes = 0",
        f"model_reasoning_effort = {json.dumps(effort)}",
        "[agents]",
        "enabled = false",
        "max_depth = 0",
        "[features]",
        # `multi_agent` is deprecated and its warning comes as an error item; `[agents]`
        # above removes the subagent tools while `multi_agent_v2` is off.
        *(
            f"{name} = false"
            for name in sorted({*FEATURES_OFF, "multi_agent_v2"} - {"multi_agent"})
        ),
        "[permissions.review.network]",
        "enabled = false",
        "[permissions.review.filesystem]",
        '":minimal" = "read"',
        f'{json.dumps(str(home / "empty"))} = "read"',
    ]
    (home / "config.toml").write_text("\n".join(settings) + "\n")
    env = {
        "HOME": str(home),
        "CODEX_HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
    }
    return [
        "timeout",
        "-k",
        "10",
        str(TIMEOUT_S),
        str(Path(binary).resolve()),
        "exec",
        "-c",
        'default_permissions="review"',
        "--ephemeral",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--json",
        "-C",
        str(home / "empty"),
        "-m",
        model,
        "-",
    ], env


@dataclass
class Run:
    status: str
    reason: str = ""
    answer: str = ""
    usage: dict = field(default_factory=dict)


def outcome(raw: str, code: int) -> Run:
    """One turn, one final answer and no tool use, or the run failed."""
    events = []
    for line in raw.splitlines():
        if line.strip():
            try:
                events.append(json.loads(line))
            except ValueError:
                return Run(FAILED, "Codex printed a line that is not JSON")
    finals, tools, usage = [], [], {}
    for event in events:
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        kind = item.get("type")
        if event.get("type") in ("error", "turn.failed") or kind == "error":
            said = event.get("message") or event.get("error") or item.get("message") or ""
            if isinstance(said, dict):
                said = said.get("message") or ""
            return Run(FAILED, f"Codex reported an error: {str(said)[:300]}".rstrip(": "))
        if event.get("type") == "item.completed" and kind == "agent_message":
            if item.get("phase") == "final_answer":
                finals.append(item.get("text") or "")
        elif kind not in (None, "agent_message", "reasoning", "todo_list"):
            tools.append(kind)
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
    if code in (124, 137):
        return Run(FAILED, "Codex timed out", usage=usage)
    if code or not events or events[-1].get("type") != "turn.completed":
        return Run(FAILED, f"Codex did not finish (exit {code})", usage=usage)
    if tools:
        return Run(FAILED, f"Codex used a tool: {', '.join(sorted(set(tools)))}", usage=usage)
    if len(finals) != 1:
        return Run(FAILED, f"Codex gave {len(finals)} final answers, not one", usage=usage)
    return Run(PACKAGE, answer=finals[0], usage=usage)


def cost(usage: dict, model: str = MODEL) -> float:
    """API-equivalent dollars, an estimate: cached input at its own price."""
    fresh_price, cached_price, out_price = PRICES.get(model, PRICES["gpt-6.3-astra"])
    cached = int(usage.get("cached_input_tokens") or 0)
    fresh = max(0, int(usage.get("input_tokens") or 0) - cached)
    out = int(usage.get("output_tokens") or 0)
    return round((fresh * fresh_price + cached * cached_price + out * out_price) / 1e6, 4)


def run(text: str, auth: Path, *, model: str = MODEL, effort: str = EFFORT) -> Run:
    with tempfile.TemporaryDirectory(prefix="review-package-") as scratch:
        home = Path(scratch)
        try:
            argv, env = command(home, auth, model=model, effort=effort)
        except GitError as exc:
            return Run(FAILED, str(exc))
        done = subprocess.run(
            argv,
            input=text,
            env=env,
            cwd=home / "empty",
            capture_output=True,
            text=True,
            errors="replace",
        )
        return outcome(done.stdout, done.returncode)


def read_issue(ref: str) -> tuple[dict | None, str]:
    """The issue and every comment with its creation and edit times (the REST list; ``gh
    issue view`` has no edit time), and an empty reason; or None and why a read failed:
    ``build`` reports that as missing evidence, naming the reason (#5563). ``--paginate``
    follows every page; ``gh api`` has no timeout of its own, so each read gets the git one,
    and a plain GET is not cached. Each read speaks as the repository's authority through
    ``gh_cli``, as every other deck read does: a service has no ``gh`` login of its own
    (#5553 live check); a refusal is an ``OSError``."""
    repository, _, number = ref.partition("#")
    reads = []
    tried: list[int] = []
    # Only the comments read pages: a repository named like "issue-comments" must not
    # wrap the single issue object in a list.
    for path, paged in (
        (f"repos/{repository}/issues/{number}", False),
        (f"repos/{repository}/issues/{number}/comments?per_page=100", True),
    ):
        argv = [shutil.which("gh") or "gh", "api", path]
        argv += ["--paginate", "--slurp"] if paged else []
        # A fast failure (gh could not run, or GitHub answered an error) is tried once more:
        # these are GETs, and one in 34 live reviews lost its issue to a single failed read
        # (#5553 watch). A timeout already waited its whole limit and a refusal stays
        # refused, and so does gh with no login: none is tried again (#5582 helpers). Both
        # tries and the pause share one GIT_TIMEOUT_S per request, so a retry never makes a
        # read wait longer than before (#5582 review).
        deadline = time.monotonic() + GIT_TIMEOUT_S
        tries, reason = 0, ""

        def unread(why: str, tries: int) -> tuple[None, str]:
            return _unread(ref, f"{why} (tried {tries} times)" if tries > 1 else why)

        while True:
            if tries:
                if deadline - time.monotonic() <= READ_RETRY_PAUSE_S:
                    return unread(f"{reason}; no time left to try again", tries)
                time.sleep(READ_RETRY_PAUSE_S)
            left = deadline - time.monotonic()
            tries += 1
            try:
                code, out, err = gh_cli.run_blocking(argv, timeout=left, repo=repository)
            except subprocess.TimeoutExpired:
                return unread(f"gh api timed out after {GIT_TIMEOUT_S} s", tries)
            except gh_cli.GitHubRefusal as refusal:
                return unread(str(refusal), tries)
            except OSError as exc:
                reason = f"gh api could not run: {exc}"
            except Exception as exc:  # noqa: BLE001 - a failed token mint is an unread issue too
                return unread(f"github: no token ({type(exc).__name__}: {exc})"[:300], tries)
            else:
                if code == 0:
                    break
                said = " ".join(err.decode(errors="replace").split())[:200]
                reason = f"gh api exited {code}: {said}"
                if code == GH_NO_LOGIN:
                    return unread(reason, tries)
            if tries >= READ_TRIES:
                return unread(reason, tries)
        tried.append(tries)
        try:
            # Strict UTF-8 first: json.loads on bytes guesses UTF-16/32 and lets lone
            # surrogates through, so bad bytes would still become evidence.
            reads.append(json.loads(out.decode("utf-8")))
        except ValueError:  # UnicodeDecodeError too: bad bytes are never mended into evidence
            reads.append(None)
    facts, pages = reads

    def wrong(what: str, tries: int) -> tuple[None, str]:
        reason = f"gh api answered something that is not {what}"
        return _unread(ref, f"{reason} (tried {tries} times)" if tries > 1 else reason)

    if not isinstance(facts, dict):
        return wrong("the issue", tried[0])
    if not isinstance(pages, list):
        return wrong("the issue's comments", tried[1])
    comments = [c for page in pages if isinstance(page, list) for c in page]
    return {"title": facts.get("title"), "body": facts.get("body"), "comments": comments}, ""


def _unread(ref: str, reason: str) -> tuple[None, str]:
    log.warning("review package: could not read %s: %s", ref, reason)
    return None, reason


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agentdeck review-package", description=__doc__)
    parser.add_argument("--repo", type=Path, help="a clone holding both commits")
    parser.add_argument("--base", help="the commit the head is compared with")
    parser.add_argument("--head")
    parser.add_argument("--issue", help="owner/repo#n of the Work's issue; none: no Work")
    parser.add_argument("--pull", help="owner/repo#n of the reviewed pull request")
    parser.add_argument(
        "--work-pulls", default="", help="the Work's other pull requests, comma-separated"
    )
    parser.add_argument("--issue-before", help="ISO time: leave out later comments")
    parser.add_argument("--previous-head")
    parser.add_argument("--previous-findings", type=Path, help="file with that round's findings")
    parser.add_argument(
        "--strictness", choices=REVIEW_STRICTNESS, default=DEFAULT_REVIEW_STRICTNESS
    )
    parser.add_argument("--budget", type=int, default=BUDGET)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--effort", default=EFFORT)
    parser.add_argument(
        "--codex-home",
        type=Path,
        default=Path.home() / ".codex",
        help="the account's Codex home; only its auth.json is used",
    )
    parser.add_argument("--build-only", action="store_true", help="print the package, run nothing")
    parser.add_argument(
        "--package-file",
        type=Path,
        help="run this package the pool built, with no issue read or build (#5553 part 2)",
    )
    parser.add_argument(
        "--result-file", type=Path, help="also write the report here, whole or not at all"
    )
    args = parser.parse_args(argv)
    if args.package_file:
        package = Package(PACKAGE, text=args.package_file.read_text())
        return _report(package, args)
    if not (args.repo and args.base and args.head):
        parser.error("--repo, --base and --head are needed to build a package")
    # The walkthrough rule compares full ids: ``HEAD`` or a short id would never match.
    args.head = git(args.repo, "rev-parse", "--verify", args.head + "^{commit}").strip()
    if bool(args.previous_head) != bool(args.previous_findings):
        parser.error("--previous-head and --previous-findings go together")
    issue, issue_error = read_issue(args.issue) if args.issue else (None, "")
    if issue_error:
        print(f"review-package: could not read {args.issue}: {issue_error}", file=sys.stderr)
    previous = (
        Previous(args.previous_head, args.previous_findings.read_text())
        if args.previous_head
        else None
    )
    before = (
        _aware(datetime.fromisoformat(args.issue_before.replace("Z", "+00:00")))
        if args.issue_before
        else None
    )
    package = build(
        args.repo,
        base=args.base,
        head=args.head,
        issue=issue,
        owned=bool(args.issue),
        pull=args.pull,
        others=tuple(p.strip() for p in args.work_pulls.split(",") if p.strip()),
        previous=previous,
        strictness=args.strictness,
        before=before,
        budget=args.budget,
        issue_error=issue_error,
    )
    if args.build_only:
        sys.stdout.write(package.text if package.route == PACKAGE else package.reason + "\n")
        return 0 if package.route == PACKAGE else 1
    return _report(package, args)


def _report(package: Package, args: argparse.Namespace) -> int:
    """Run ``package`` when it is one and print what came back; with ``--result-file``, the
    same report is written there by a temporary file and a rename, so a reader never sees half
    of one (the pool's recovery reads it after the run's unit ended)."""
    report = {
        "route": package.route,
        "reason": package.reason,
        "incremental": package.incremental,
        "evidence": package.evidence,
        "missing": package.missing,
        "unavailable": package.unavailable,
        "cut": package.cut,
        "condense": package.condense,
        "package_chars": len(package.text),
    }
    if package.route == PACKAGE:
        started = time.monotonic()
        result = run(
            package.text, args.codex_home / "auth.json", model=args.model, effort=args.effort
        )
        report["wall_s"] = round(time.monotonic() - started, 1)
        report["usage"] = result.usage
        report["cost_usd_estimate"] = cost(result.usage, args.model)
        if result.status == FAILED:
            report["route"], report["reason"] = FAILED, result.reason
        else:
            answer = read_answer(result.answer, owned=bool(args.issue))
            if answer.error:
                # Usage and cost stay: the run was paid for, it just gave no verdict.
                report["route"] = FAILED
                report["reason"] = f"the answer is not a verdict: {answer.error}"
            report.update(
                verdict=answer.verdict,
                findings=answer.findings,
                acceptance=answer.acceptance,
                answer_error=answer.error,
                answer=result.answer,
            )
    text = json.dumps(report, indent=2)
    if args.result_file:
        temporary = args.result_file.with_suffix(".tmp")
        temporary.write_text(text)
        temporary.replace(args.result_file)
    print(text)
    return 0 if report["route"] == PACKAGE else 1
