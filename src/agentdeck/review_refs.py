"""Review references and diff reads every edition of the deck uses (#3623).

The names a review is about (``owner/repo#n``), a chat title's first line, a pull request's
facts and the digest of its diff at a head are plain GitHub reads and text rules. The
release needs them to record a person's Merge (``work_release``), new issues need the
title rule, and the Work page reads the references.
"""

from __future__ import annotations

import json
import logging
import re

from . import gh_cli
from .review_history import head_digest

log = logging.getLogger(__name__)


DIGEST_UNREADABLE = "unreadable"

#: In every review of a pull request (#4721): the reviewer does not read diagrams. Until then
#: it checked each one against the head and its issue comment (#3860, #4254), which caught no
#: bug and cost review rounds: 32 in the week of 18-25 Nov 2026 were only about a diagram's
#: `classDef` lines. A Work now draws one only when the owner asks.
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


_TIMEOUT_S = 20.0


class ReviewError(Exception):
    """The review could not be requested, with a sentence an operator can act on."""


class ReviewBusy(ReviewError):
    """No review could start now, though nothing is wrong with the request. Ask again later."""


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
