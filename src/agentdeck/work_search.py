"""Find a Work by topic from what the deck already holds (#4828).

The deck chat looked Works up with ``gh search issues`` or keyword filters over several API
reads. This ranks the deck's own Works by the search's words in each Work's title, its
summary and its issue's body, with no GitHub call. The issue bodies are the ones webhook
deliveries carried (``ISSUE_TEXT_KEY``) and the wayfinder maps' cached bodies.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

#: The shared GitHub cache's row for an issue's body as its last webhook delivery carried it:
#: ``{"body", "updatedAt"}``, written by ``webhook_status_cache`` only, read here.
ISSUE_TEXT_KEY = "issue-text:v1:"
#: The most of a body one row keeps: GitHub's own limit on an issue body, so a topic named
#: anywhere in it is found (#4839 review: a smaller cap lost a long body's tail).
MAX_BODY_CHARS = 65_536
#: What a hit in each place is worth: a ref names the Work itself, a title names the topic,
#: a body may only mention it.
WEIGHTS = (("ref", 4), ("title", 3), ("summary", 2), ("body", 1))
DEFAULT_LIMIT = 10
MAX_LIMIT = 50

#: An issue ref in the search: ``owner/repo#n``, ``repo#n`` or ``#n``.
_REF = re.compile(r"(?:[\w.-]+/)?[\w.-]*#\d+")
#: A word: letters and digits only, so ``map-layout`` is ``map`` and ``layout``.
_WORD = re.compile(r"[^\W_]+")
#: Filler words a spoken question carries; dropped unless the search has nothing else.
STOP_WORDS = frozenset(
    "a about all an and any are as at be been by can did do does for from has have how i if"
    " in is it its me my no not of on or our so than that the their then there this to was"
    " we what when where which who why will with you your".split()
)


@dataclass(frozen=True)
class Query:
    refs: tuple[str, ...]
    words: tuple[str, ...]

    def __bool__(self) -> bool:
        return bool(self.refs or self.words)

    def text(self) -> str:
        return " ".join((*self.refs, *self.words))


def parse(query: str) -> Query:
    """The search's issue refs and distinct words, lowercased, in order. One-letter words and
    filler words are dropped; filler words stay when they are all the search has and it names
    no ref."""
    lowered = query.casefold()
    refs = tuple(dict.fromkeys(_REF.findall(lowered)))
    found = [word for word in dict.fromkeys(_WORD.findall(_REF.sub(" ", lowered))) if len(word) > 1]
    topical = [word for word in found if word not in STOP_WORDS]
    return Query(refs, tuple(topical or ([] if refs else found)))


def words(query: str) -> tuple[str, ...]:
    """``parse``'s refs and words together, as the response echoes them."""
    parsed = parse(query)
    return (*parsed.refs, *parsed.words)


@dataclass(frozen=True)
class SearchText:
    """One Work's searchable text: ``summary`` is its Work summary's parts joined."""

    work_id: str
    title: str
    summary: str = ""
    body: str = ""


@dataclass(frozen=True)
class Match:
    work_id: str
    #: How many of the search's refs and words the Work has anywhere.
    hits: int
    score: int
    #: Where any word was found, in ``WEIGHTS`` order.
    matched: tuple[str, ...]


def _ref_names(work_id: str) -> frozenset[str]:
    """The spellings a ref in the search may name this Work by, exactly."""
    source = work_id.partition(":")[2].casefold()
    repository, _, number = source.rpartition("#")
    if not number.isdigit():
        return frozenset()
    return frozenset({source, f"{repository.rpartition('/')[2]}#{number}", f"#{number}"})


def _number(work_id: str) -> int:
    """The Work's issue number, or 0 for an id without one."""
    number = work_id.rpartition("#")[2]
    return int(number) if number.isdigit() else 0


def rank(
    texts: Iterable[SearchText], query: str, *, recency: Mapping[str, float] | None = None
) -> list[Match]:
    """Every Work with at least one of the search's refs or words, best first.

    A ref matches a Work's own ref exactly (``#41`` never ``#410``); a word matches the start
    of a word in its title, summary or body (``use`` finds ``usage``, never ``because``).
    A Work its ref names comes first; then more of the words, then the weighted places they
    were found in, then the Work most recently active (``recency``, a timestamp by Work id),
    then the newer issue (the higher number: Works the deck holds no date for tie on that
    alone), then the Work id.
    """
    wanted = parse(query)
    if not wanted:
        return []
    patterns = [re.compile(r"(?<![^\W_])" + re.escape(word)) for word in wanted.words]
    recency = recency or {}
    found: list[Match] = []
    for text in texts:
        names = _ref_names(text.work_id)
        places = {
            "title": text.title.casefold(),
            "summary": text.summary.casefold(),
            "body": text.body.casefold(),
        }
        hits = sum(1 for ref in wanted.refs if ref in names)
        score = 4 * hits
        matched: set[str] = {"ref"} if hits else set()
        for pattern in patterns:
            seen = False
            for place, weight in WEIGHTS[1:]:
                if pattern.search(places[place]):
                    score += weight
                    matched.add(place)
                    seen = True
            hits += seen
        if hits:
            found.append(
                Match(
                    text.work_id,
                    hits,
                    score,
                    tuple(place for place, _ in WEIGHTS if place in matched),
                )
            )
    found.sort(
        key=lambda m: (
            -("ref" in m.matched),
            -m.hits,
            -m.score,
            -recency.get(m.work_id, 0.0),
            -_number(m.work_id),
            m.work_id,
        )
    )
    return found


def body_row(issue: object) -> dict | None:
    """The ``ISSUE_TEXT_KEY`` row for a webhook payload's issue, or None for a pull request
    or a payload without a body and time."""
    if not isinstance(issue, dict) or issue.get("pull_request") is not None:
        return None
    body, updated = issue.get("body"), issue.get("updated_at")
    if not isinstance(updated, str) or not updated:
        return None
    if body is None:
        body = ""
    if not isinstance(body, str):
        return None
    return {"body": body[:MAX_BODY_CHARS], "updatedAt": updated}
