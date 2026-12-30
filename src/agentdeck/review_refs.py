"""Review references and reads every edition of the deck uses (#3623): the names a review is
about (``owner/repo#n``), a chat title's first line, and one GitHub read as JSON."""

from __future__ import annotations

import json
import logging
import re

from . import gh_cli

log = logging.getLogger(__name__)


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
and consider one shared decision across routes. Keep existing exceptions and owner choice."""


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


class ReviewFault(ReviewError):
    """Git failed on the review's checkout, often only for a moment (#6887)."""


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
