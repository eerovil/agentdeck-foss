"""Find the Work a person describes in their own words (#6179).

The front page's search filters by words in the title. Someone who remembers only what a Work
was about, often in Finnish while its title is English, finds nothing that way. Two short
model calls, made when the typing pauses, close the gap: the first turns the description into
search words in both languages, the deck ranks its own Works by them, and the second picks
from the best ``POOL``.

The model only ever returns words and numbers: a number picks a row of the list it was given,
so nothing written in a title can make it name anything else. Measured on 24 descriptions of
known Works: the right one in the top five 5 times by words alone, 20 with Sonnet (about 5 s,
$0.025 at list price) and 22 with Haiku (about 10 s).
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence

from .work_search import Match, SearchText, parse

MODEL = "sonnet"
#: How many ranked Works the model picks from, and how many the person sees.
POOL = 100
SHOWN = 5
MAX_QUERY_CHARS = 300
#: Of an issue's body: its start says what it is about, and a long log matches everything.
BODY_CHARS = 4000
MAX_PROJECTS = 60
_TITLE, _SUMMARY, _BODY = 3.0, 1.5, 0.7
_GAP = re.compile(r"[\W_]+")

_WORDS_PROMPT = """\
A person looks for a task (a GitHub issue) they remember only roughly. Tasks are titled in \
English or Finnish. Write 12 to 20 single search words likely to be in its title or text: what \
they mean, in both English and Finnish, with synonyms and other ways to name the same thing. A \
word matches the start of a word, so cut Finnish words to the part that stays the same in every \
form (verkkokaup, hinno, tilau). Skip words almost every task has. One line, words separated by \
spaces.

The projects: {projects}

What they wrote: {query}"""

_PICK_PROMPT = """\
A person looks for a task they remember roughly. From the numbered list pick those it could be, \
best first, at most {shown}; fewer when few fit, {none} when none fits. Reply with the numbers \
only, separated by spaces.

What they wrote: {query}

{rows}"""


def words_prompt(query: str, projects: Iterable[str]) -> str:
    return _WORDS_PROMPT.format(projects=", ".join(list(projects)[:MAX_PROJECTS]), query=query)


def pick_prompt(query: str, rows: Sequence[Mapping]) -> str:
    """``rows`` are the Work search's own, in ranked order. "None fits" is 0, which names no
    row: ``guess_cli`` turns its own word for none into the same None as a failed call."""
    listed = "\n".join(
        f"{n}. {row['title']} ({row['ref'].rpartition('/')[2]})" for n, row in enumerate(rows, 1)
    )
    return _PICK_PROMPT.format(shown=SHOWN, none=0, query=query, rows=listed)


def _spaced(text: str) -> str:
    """Lowercased words, one space before each, so `` word`` finds a word's start."""
    return " " + _GAP.sub(" ", text.casefold())


def candidates(
    texts: Iterable[SearchText], query: str, *, recency: Mapping[str, float] | None = None
) -> list[Match]:
    """The Works with any of the words, best first. A rare word counts for more than a common
    one, and each counts once, by the best place it is in: the title or project, the summary,
    the body's start. ``work_search.rank`` counts words alike, which suits the few someone
    typed; among twenty guessed ones it puts long texts first."""
    words = parse(query).words
    held = [
        (
            text.work_id,
            _spaced(f"{text.title} {text.work_id.partition(':')[2].rpartition('#')[0]}"),
            _spaced(text.summary),
            _spaced(text.body[:BODY_CHARS]),
        )
        for text in texts
    ]
    scores: dict[str, float] = {}
    hits: dict[str, int] = {}
    for word in words:
        start = " " + word
        found = [
            (work_id, _TITLE if start in title else _SUMMARY if start in summary else _BODY)
            for work_id, title, summary, body in held
            if start in title or start in summary or start in body
        ]
        rarity = math.log(1 + len(held) / len(found)) if found else 0.0
        for work_id, weight in found:
            scores[work_id] = scores.get(work_id, 0.0) + weight * rarity
            hits[work_id] = hits.get(work_id, 0) + 1
    recency = recency or {}
    order = sorted(scores, key=lambda one: (-scores[one], -recency.get(one, 0.0), one))
    return [Match(one, hits[one], round(scores[one]), ()) for one in order]


def picked(reply: str | None, rows: Sequence[Mapping]) -> list[Mapping]:
    """The rows the model named, in its order, then the best-ranked others up to ``SHOWN``: in
    the measurement a Work ranked first was sometimes not named."""
    named = [int(number) for number in re.findall(r"\d+", reply or "") if len(number) < 5]
    order = dict.fromkeys(n - 1 for n in named if 0 < n <= len(rows))
    return [rows[at] for at in list(dict.fromkeys((*order, *range(len(rows)))))[:SHOWN]]
