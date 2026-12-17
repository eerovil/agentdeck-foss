"""Review references and diff reads every edition of the deck uses (#3623).

The names a review is about (``owner/repo#n``), a chat title's first line, a pull request's
facts and the digest of its diff at a head are plain GitHub reads and text rules. The
release needs them to record a person's Merge (``work_release``), new issues need the
title rule, and the Work page reads the references. They lived in ``chat_review``, which
the public copy replaces with a stand-in, so they live here and ``chat_review`` re-exports
them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from functools import lru_cache

from . import code_lines, gh_cli

log = logging.getLogger(__name__)


def reviewer_available() -> bool:
    """Whether this edition of the deck has a reviewer at all.

    The public copy has none: ``chat_review`` is its stand-in there (``PUBLIC_STUB``), so a
    person's Merge press stands for the review pass, and no review is offered (#3623).
    """
    from . import chat_review

    return not getattr(chat_review, "PUBLIC_STUB", False)


# What a review issue is called. Also how a later call recognises one it already opened, so
# it is a fixed sentence naming the exact target rather than anything time-varying.
TITLE = "Review {repository}#{issue}"


DIGEST_UNREADABLE = "unreadable"

#: In every review of a pull request (#4721): the reviewer does not read diagrams. Until then
#: it checked each one against the head and its issue comment (#3860, #4254), which caught no
#: bug and cost review rounds: 32 in the week of 18-25 Nov 2026 were only about a diagram's
#: `classDef` lines. A Work now draws one only when the owner asks. It lives here, not in
#: ``chat_review``, because the agent reviewer's brief says it too and the public copy keeps
#: that one.
DIAGRAM_NOTE = (
    "Do not review diagrams: leave `docs/diagrams/` files and the issue's comment ending"
    " `<!-- agentdeck-diagram -->` unread. A missing diagram, one that no longer matches the"
    " code, and a diagram comment that differs from its file are never a finding."
)


# Both code review routes use the same issue record, even on a clean pass (#5458).
ACCEPTANCE_NOTE = """For each Work PR under review (skip background), freeze the latest
unambiguous walkthrough mapping for that PR and full commit at your first issue read.
Follow its exact numbered acceptance snapshot link, including on “not applicable”.
Read needed omitted comments where allowed. Check each case ID against actual assertions
on every route, including alternate names and event orders. A newer owner decision wins.
Missing, stale, conflicting, inconsistently edited or unreadable records and unproved
paths are unknown, never coverage. Identify any mapping that needs refreshing.

Within existing scope and severity rules, label each finding after any required prefix:
spec violation (cite version and case ID), implementation bug, or missing requirement.
Cite the violated case or explain the new failure and impact. Flag added scope explicitly.
New correctness or safety risks can still block. Optional suggestions never require changes.
If allowed, label them optional outside findings. Cite the snapshot version in every finding.
On the first qualifying repeat keep the Design finding: prefix, compare earlier fixes
and consider one shared decision across routes. Keep existing exceptions and owner choice.

Before reporting findings or a verdict, even on a clean pass, send one separate plain
comment on the Work issue opening “Acceptance checked”. Include round, PR, full commit,
intended outcome, frozen snapshot version and mapping (both comment links and IDs),
and unknowns with reasons. Never substitute a later mapping. Use no commands, findings
header or verdict syntax in it. It proves no verdict. A missing receipt is unknown.
Follow normal delivery rules, keeping identical text on retries. Report uncertain
delivery in the review chat. Do not duplicate the comment."""


# `owner/repo#123`, or the URL of that issue or its pull request. A person pasting from the
# address bar and the poller passing a card reference are the same call.
_TARGET_RE = re.compile(
    r"^(?P<repository>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)"
    r"(?:#|/(?:issues|pull)/)(?P<issue>\d+)/?$"
)


# `TITLE` read backwards: which target a chat on the board is about. A round-trip test pins
# this to `TITLE` itself, because the two have to agree and only one of them is a sentence.
_TITLE_RE = re.compile(r"^Review (?P<repository>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#(?P<issue>\d+)$")


_TIMEOUT_S = 20.0


class ReviewError(Exception):
    """The review could not be requested, with a sentence an operator can act on."""


class ReviewOff(ReviewError):
    """This deck has no Work reviewer at all (``[review] reviewer`` is off, #3849).

    Unlike a busy or refused start this never changes on its own, so the Work router keeps
    nothing pending for it: a person reviews the pull request and presses Merge.
    """


#: Why a deck with no review pool starts no code review (#5601): it could only be a chat, and
#: on 2026-12-14 those used a day's tokens twice over. A missing or misspelt setting ends
#: here, held with this reason, and only ``[review] chat_reviews = true`` lets a chat through.
NO_REVIEW_CHATS = (
    "no code review was started: this deck has no review pool, so it would have been a chat."
    ' Set [review] reviewer = "codex" and pool_account in config.toml to run code reviews as'
    " one prepared call, or chat_reviews = true to allow review chats"
)

REVIEWER_OFF_TEXT = (
    "this deck has no Work reviewer ([review] reviewer is off): a person reviews the pull"
    " request and presses Merge on the Work page"
)


class ReviewBusy(ReviewError):
    """Somebody else holds this review chat and would not let go. Ask again later.

    Deliberately not the same answer as a refusal. A refusal is the deck saying no — the target
    is malformed, there is no chat board here — and #1824 made that terminal for the poller, so
    a head refused is a head not asked about again. A lock that could not be taken is the
    opposite: nothing is wrong with the question, and the next wake is exactly when to put it
    again. So the route answers this 503 rather than 400, which is what keeps the poller coming
    back (`chat-review` marks 4xx refused and 5xx retryable).
    """


class ReviewTooBig(ReviewBusy):
    """The review's text does not fit, and only a shorter change or issue helps (#5727).
    ``key`` names the cause, so it is told once."""

    def __init__(self, why: str, *, key: str) -> None:
        super().__init__(why)
        self.key = key


def normalise(target: str) -> tuple[str, int]:
    """`owner/repo` and an issue number, or a refusal naming what was given.

    Checked before anything is written, because every later step names this target in text a
    worker will act on: an issue titled `Review ../..#0` is work somebody has to undo.

    A pull request URL is accepted and read as its number. GitHub numbers issues and pull
    requests in one sequence, and the reviewer resolves one from the other anyway, so
    refusing the link somebody actually had open would be pedantry.
    """
    value = (target or "").strip().removeprefix("https://github.com/").strip("/")
    match = _TARGET_RE.match(value)
    if not match:
        raise ReviewError(f"{target!r} is not an owner/repo#number reference")
    repository = match.group("repository")
    # A dot is legal in a repository name, so the pattern alone lets `../..` through — and
    # that is the one shape worth naming, because it looks like a path rather than a repo.
    if any(not part.strip(".") for part in repository.split("/")):
        raise ReviewError(f"{target!r} is not an owner/repo#number reference")
    issue = int(match.group("issue"))
    if issue <= 0:
        raise ReviewError(f"{target!r} does not name an issue")
    return repository, issue


@lru_cache(maxsize=16384)
def review_target(title: str) -> tuple[str, int] | None:
    """Which `owner/repo#N` a chat title is a review of, or None if it is not one (#1881).

    The exact inverse of `TITLE`, and deliberately strict: a chat somebody typed into the
    New chat box carries whatever words they used, and reading one of those as a review of
    the card it happens to mention would put a chip on a session about nothing.

    Remembered: one page build asks about every chat on the board (#4639).
    """
    match = _TITLE_RE.match((title or "").strip())
    if match is None:
        return None
    return match.group("repository"), int(match.group("issue"))


async def target_head(repository: str, number: int) -> str:
    """The commit the target's pull request points at right now, or an empty string.

    Read once, when a review chat is being written, because that is the head the chat is
    about: the poller opens a chat per ready head, and a later push gets a later chat.

    Empty is an ordinary answer and never an error. The target may be an issue with no
    pull request yet, and a review is worth opening either way — a chip that cannot say
    which commit was reviewed says less, while a refused review says nothing at all.
    """
    try:
        code, stdout = await gh_cli.run(
            [
                "gh",
                "pr",
                "view",
                str(number),
                "--repo",
                repository,
                "--json",
                "headRefOid",
            ],
            timeout=_TIMEOUT_S,
        )
    except gh_cli.GitHubRefusal as exc:
        log.warning("chat review: %s#%s head unreadable: %s", repository, number, exc)
        return ""
    if code != 0:
        log.info("chat review: %s#%s has no pull request head to record", repository, number)
        return ""
    try:
        value = json.loads(stdout or b"null")
    except ValueError:
        return ""
    head = value.get("headRefOid") if isinstance(value, dict) else None
    return head if isinstance(head, str) else ""


async def target_digest(
    repository: str, number: int, head: str, *, capture=None
) -> tuple[str, str]:
    """The review digest of the pull request's diff at ``head`` and, without one, why (#2272).

    The diff endpoint names no commit, so the head is read again afterwards and the digest kept
    only when it did not move: a push between the two reads would pair this head with the next
    commit's diff, and a verdict stating that pair would pass content nobody reviewed. The
    engine re-hashes at intake and refuses a mismatch either way; this keeps the chat from
    carrying a pair that could only ever be refused.

    Empty is fail-closed, never a guess: no head, an unreadable diff, a binary
    section the digest cannot identify, or a head that moved. A reviewer handed no digest
    posts no verdict, so nothing merges on it.

    A diff GitHub refuses as over its size limit gets ``head_digest`` instead (#3804), so its
    review can still post a verdict the release checks, and its project merges on its own.

    The second value is why there is no digest (#2478): `DIGEST_UNREADABLE`, or "" with a
    digest or with no head to read one at.
    """
    if not head:
        return "", ""
    # Imported here: the engine's GitHub adapter is a large module this one otherwise never needs.
    from .poller_engine.github import review_diff_digest, review_diff_too_large

    try:
        # `run_once` rather than `run` only for its stderr, which is where GitHub says the diff
        # is too large. Neither retries, so a read through it is still exactly one read.
        code, stdout, stderr = await gh_cli.run_once(
            ["gh", "pr", "diff", str(number), "--repo", repository], timeout=_TIMEOUT_S
        )
    except (OSError, TimeoutError) as exc:
        # A digest the chat lacks costs one verdict; a review refused over it costs the review.
        code, stdout, stderr = 1, b"", str(exc).encode()
    if code != 0:
        if review_diff_too_large((stderr or b"").decode("utf-8", "replace")):
            log.info("chat review: %s#%s diff too large; digest pinned to head", repository, number)
            return head_digest(repository, number, head), ""
        # Why is the only trace of a read nobody can repeat (#4124).
        why = (stderr or b"").decode("utf-8", "replace").strip()[:500]
        log.warning(
            "chat review: %s#%s diff unreadable; no review digest: %s",
            repository,
            number,
            why or f"gh exited {code}",
        )
        return "", DIGEST_UNREADABLE
    try:
        text = (stdout or b"").decode("utf-8")
    except UnicodeDecodeError:
        return "", DIGEST_UNREADABLE
    # Read the way the engine's own `gh` read reads it — a text-mode subprocess, whose universal
    # newlines turn `\r\n` and `\r` into `\n` — or a file with CRLF endings digests differently
    # here and every verdict about it is refused.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    digest = review_diff_digest(text)
    if not digest:
        return "", DIGEST_UNREADABLE
    try:
        again = await target_head(repository, number)
    except (OSError, TimeoutError):
        again = ""
    if again.lower() != head.lower():
        log.info("chat review: %s#%s moved while its diff was read; no digest", repository, number)
        return "", DIGEST_UNREADABLE
    if capture is not None:
        capture.append(text)
    return digest, ""


def head_digest(repository: str, number: int, head: str) -> str:
    """The review digest of a pull request whose diff GitHub will not serve (#3804).

    Over 20,000 lines GitHub refuses the diff for good, so no digest of its content can exist,
    and a clean review used to dead-end: no verdict could be posted or checked, and a Merge
    press was refused too. A head names the diff exactly (its base's later commits are not
    ancestors of it, so the merge base stays put), so this pins the verdict to that one commit
    instead. Unlike a content digest it carries over to no other head: a push, or a base
    merged in, needs a new review. Retargeting the pull request to another base branch keeps
    the head and changes the diff; that rare case is not caught.
    """
    ref = f"{repository}#{number}".lower()
    return hashlib.sha256(f"head-v1\n{ref}\n{head.lower()}".encode()).hexdigest()


async def _read_json(argv: list[str], what: str, *, owner: str | None = None) -> dict | None:
    """One `gh` read answering a JSON object, or None however it failed.

    None is an ordinary answer: a number that is not a pull request makes `gh pr view` fail,
    and a review is worth opening whatever could not be read about its neighbours.
    """
    try:
        # Only a read that names no repository in its argv says whose it is.
        extra = {"owner": owner} if owner else {}
        code, stdout = await gh_cli.run(argv, timeout=_TIMEOUT_S, **extra)
    except gh_cli.GitHubRefusal as exc:
        log.warning("chat review: %s unreadable: %s", what, exc)
        return None
    if code != 0:
        return None
    try:
        value = json.loads(stdout or b"null")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


async def target_closed(repository: str, number: int) -> bool | None:
    """Whether a review's target, an issue or a pull request, is closed; None if unreadable.

    The issues endpoint answers for both, and a merged pull request reads as closed (#2838).
    """
    value = await _read_json(
        ["gh", "api", f"repos/{repository}/issues/{number}"],
        f"{repository}#{number}'s state",
    )
    state = (value or {}).get("state")
    return None if state not in ("open", "closed") else state == "closed"


async def pull_facts(repository: str, number: int) -> dict | None:
    """A pull request's state, draft flag, head and base commits and the issues it closes;
    None if it is none."""
    return await _read_json(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--repo",
            repository,
            "--json",
            "number,state,isDraft,isCrossRepository,headRefOid,baseRefOid,baseRefName,"
            "closingIssuesReferences",
        ],
        f"{repository}#{number}",
    )


# GitHub's compare lists at most this many files, so a diff this wide has no full count.
_COMPARE_FILES = 300


async def _compared_lines(
    repository: str, base: str, head: str
) -> tuple[str, dict[str, int]] | None:
    """GitHub's ``base...head`` compare: the commit the two share, and the changed lines (added
    plus removed) of each file. None when it is unread or too wide to list whole."""
    compare = await _read_json(
        [
            "gh",
            "api",
            f"repos/{repository}/compare/{base}...{head}",
            "--jq",
            "{base: .merge_base_commit.sha,"
            " files: [.files[] | [.filename, .additions + .deletions]]}",
        ],
        f"{repository}@{head}",
    )
    files = (compare or {}).get("files")
    if not isinstance(files, list) or len(files) >= _COMPARE_FILES:
        return None
    return str(compare.get("base") or ""), {str(name): int(lines) for name, lines in files}


async def _code_lines(
    repository: str, head: str, compared: tuple[str, dict[str, int]]
) -> dict[str, int] | None:
    """The compare's files with their code lines, whole-line comments left out (#4812); None
    when no local checkout holds its commits. A diff from the shared commit is the compare's."""
    shared, files = compared
    counted = await code_lines.COUNTER.count(repository, shared, head)
    if counted is None:
        return None
    sizes = counted.sizes()
    return {name: sizes.get(name, 0) for name in files}


async def own_lines(
    repository: str, base: str, heads: tuple[str, ...]
) -> dict[str, dict[str, int]] | None:
    """Changed lines per file of a pull request into ``base`` at each of ``heads``, without what
    came in only by merging the default branch (#5301).

    An epic's branch (``epic/<n>``) lags the default branch, so once a part merges the default
    branch in, GitHub's diff against the epic's branch holds those commits too. A file counts
    only when the head changes it against both branches, with the smaller of the two counts: one
    the head holds exactly as the default branch or the epic's branch does is not the pull
    request's. Whole-line comments are left out when a local checkout can count every head.

    Known gaps: a file changed on both branches and not by the pull request counts; one the
    pull request turns back into the default branch's version (a file the epic added and it
    deletes) does not, as a merge of the default branch looks the same.

    None when ``base`` is the default branch, whose diff needs no narrowing, or when any read
    failed or was too wide: the caller then counts the whole diff, for every head alike."""
    if not base:
        return None
    try:
        facts = await _read_json(
            ["gh", "api", f"repos/{repository}", "--jq", "{default: .default_branch}"],
            f"{repository}'s default branch",
        )
        default = (facts or {}).get("default")
        if not isinstance(default, str) or not default or default == base:
            return None
        compares = []
        for head in heads:
            for branch in (base, default):
                compared = await _compared_lines(repository, branch, head)
                if compared is None:
                    return None
                compares.append((head, compared))
        # All counted locally or none, as in ``diff_sizes``: sizes of two kinds do not compare.
        local = [await _code_lines(repository, *item) for item in compares]
        sizes = [lines for _head, (_shared, lines) in compares] if None in local else local
        return {
            head: {name: min(n, main[name]) for name, n in whole.items() if name in main}
            for head, whole, main in zip(heads, sizes[::2], sizes[1::2], strict=True)
        }
    except (OSError, TimeoutError) as exc:
        log.warning("chat review: %s's own files unread: %s", repository, exc)
        return None


async def diff_sizes(repository: str, number: int, heads: tuple[str, ...]) -> dict[str, int]:
    """Changed lines (added plus removed) of a pull request's diff at each of ``heads``, against
    its base branch as GitHub shows it (#4220), whole-line comments left out when a local
    checkout can count it (#4812). A head left out was unread or too wide. Into a branch other
    than the default one, what only a merge of the default branch brought is left out too
    (``own_lines``, #5301)."""
    facts = await _read_json(
        ["gh", "pr", "view", str(number), "--repo", repository, "--json", "baseRefName,baseRefOid"],
        f"{repository}#{number}",
    )
    base = (facts or {}).get("baseRefName")
    if not isinstance(base, str) or not base:
        return {}
    base_oid = (facts or {}).get("baseRefOid")
    wanted = tuple(dict.fromkeys(heads))
    own = await own_lines(repository, base, wanted)
    if own is not None:
        return {head: sum(lines.values()) for head, lines in own.items()}
    # Code lines without whole-line comments, counted locally when a checkout here holds
    # every head (#4812); else GitHub's compare for all of them, as sizes of two kinds
    # compared with each other would show growth that is only comments.
    local = [
        await code_lines.COUNTER.count(
            repository, base_oid if isinstance(base_oid, str) else "", head
        )
        for head in wanted
    ]
    if all(counted is not None for counted in local):
        return {head: counted.total for head, counted in zip(wanted, local, strict=True) if counted}
    sizes: dict[str, int] = {}
    for head in wanted:
        compared = await _compared_lines(repository, base, head)
        if compared is not None:
            sizes[head] = sum(compared[1].values())
    return sizes


# Long enough for a real sentence, short enough that the board's rows stay one line on a
# phone. A first line past this is cut at a word rather than mid-word.
_TITLE_LIMIT = 72


def first_line_title(body: str) -> str:
    """The chat's name, taken from the first line of what somebody typed (#1827).

    Asking for a title and then for the request itself is asking for the same thing twice,
    and the answer was "I don't want to give a title". The first line of a request is the
    request in short — so that is the name, and the whole text is still the body.
    """
    for line in (body or "").splitlines():
        # Markdown headings and list bullets are how people start a request; they read as
        # noise in an issue title, so the words are kept and the punctuation is not.
        subject = line.strip().lstrip("#*-•").strip()
        if not subject:
            continue
        if len(subject) <= _TITLE_LIMIT:
            return subject
        # One character past the limit, so a line that ends exactly on it keeps its last
        # word. A first line with no space in it at all — a pasted URL, say — has no word
        # boundary to cut at, so it is cut at the limit itself.
        head = subject[: _TITLE_LIMIT + 1]
        cut = head.rsplit(" ", 1)[0].rstrip(",;:.") if " " in head else ""
        return f"{cut or subject[:_TITLE_LIMIT]}…"
    return ""
