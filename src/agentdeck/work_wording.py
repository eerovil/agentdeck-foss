"""The front page's words for a Work's wait (#2254): plain sentences, never the engine's.

The operator's category (``work_attention``) keeps the engine's own reason, and the Work page
shows it word for word. A front-page row has one short line, so a few known engine sentences
are rewritten here into what they mean for the person reading; anything not in the table is
shown as it is, so a new engine sentence is never hidden, only not yet shortened.

``question`` picks what a parked Work is asking out of the last thing its worker said, so a
Needs answer row can show the question instead of the column the card rests in.
"""

from __future__ import annotations

import re

# (engine sentence, plain sentence), tried in order on each part of a reason. ``\1`` and the
# like carry a number or name across.
_PLAIN: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), plain)
    for pattern, plain in (
        # ``Not merged:`` since #2327; ``Review stalled:`` is how an older deck said it.
        (r"^(?:Not merged|Review stalled): brought forward (\d+) times? and still not "
         r"merged\b[^;]*$", r"Not merged after \1 update rounds"),
        (r"^(?:Not merged|Review stalled): reviewed, up to date with its base, and still not "
         r"merged$", "Reviewed, up to date, not merged"),
        (r"^(?:Not merged|Review stalled): \d+ commits? behind its base, and GitHub would not "
         r"merge the base in\b[^;]*$", "Conflicts with its base branch"),
        (r"^The reviewer doesn't watch (\S+)$", r"No reviewer watches \1"),
        (r"^Reviewed at (\w+); ready for a person to decide$", r"Reviewed at \1 · your call"),
        (r"^In review; waiting for a person$", "Ready for a human reviewer"),
        (r"^External review gave up\b[^;]*$", "Automatic review gave up; your call"),
        (r"^In review, but no pull request is known$", "In review, but no pull request is linked"),
        (r"^.*\bdelivery never landed\b.*$", "The worker never started"),
        (r"^The worker never started$", "The worker never started"),
        (r"^The card is in Needs More Info$", "Waiting for your answer on the issue"),
        # The engine's release parks (#2332), naming no pull request (#3720).
        (r"^Auto-merge on `?[\w./-]+#\d+`? is no longer armed on GitHub\b.*$",
         "Auto-merge was switched off; merge again"),
        (r"^Auto-merge on `?[\w./-]+#\d+`? did not fire within the time limit\b.*$",
         "Auto-merge did not fire in time; check GitHub"),
        (r"^`?[\w./-]+#\d+`? conflicts with (\S+)$", r"Conflicts with \1"),
        (r"^`?[\w./-]+#\d+`? was closed without merging\b.*$",
         "Its pull request was closed without merging"),
        (r"^`?[\w./-]+#\d+`? now conflicts with its base branch, and this release has already "
         r"spent its repair attempt\b.*$", "Conflicts with its base branch; repair already spent"),
        (r"^CI on `?[\w./-]+#\d+`? went red after auto-merge was armed\b.*?, and this release "
         r"has already spent its repair attempt\b.*$", "CI went red after auto-merge; repair "
         "already spent"),
        (r"^The repair worker finished without pushing a change, and .* still failing\b.*$",
         "The repair changed nothing and checks still fail"),
        (r"^\*\*Production deploy failed\.\*\*.*?(; AgentDeck is re-checking the deploy)?$",
         r"Merged; the production deploy failed\1"),
        (r"^Production deploy did not reach a terminal status in time\b.*$",
         "Merged; the deploy did not finish in time"),
    )
)
# ``owner/repo#n`` → ``repo#n``: the owner is the same on nearly every row.
_OWNED_REF = re.compile(r"\b[\w.-]+/([\w.-]+#\d+)")
# The reviewer's count of several outputs (``work_attention._reviewer_reason``), which names
# none of them (#3720): ``<label> on 2 of 3 pull requests``, maybe ``(+1 more)``.
_COUNTED = re.compile(
    r"^(?P<label>.+?)(?P<tail> on \d+ of \d+ pull requests?(?: \(\+\d+ more\))?)$"
)


def _plain_one(text: str) -> str:
    for pattern, plain in _PLAIN:
        if pattern.match(text):
            return pattern.sub(plain, text)
    return text


def _plain_part(part: str) -> str:
    counted = _COUNTED.match(part)
    if counted:
        return f"{_plain_one(counted['label'])}{counted['tail']}"
    return _plain_one(part)


def plain_reason(reason: str) -> str:
    """The front page's line for an operator reason: known engine sentences made plain."""
    if not reason:
        return ""
    whole = _plain_one(reason)
    if whole == reason:
        # A reason ``work_attention`` joined from several parts is made plain part by part.
        whole = "; ".join(_plain_part(part.strip()) for part in reason.split("; "))
    return _OWNED_REF.sub(r"\1", whole)


# Markdown a chat's text carries that a one-line row must not show.
# A heading's marks need the space after them, so "#5341" keeps its hash; "__" is left
# alone, as agents write bold with stars and "__init__" is a name (#5341).
_MARKUP = re.compile(r"`+|\*\*|^#+\s+|^\s*[-*]\s+|^\s*\d+\.\s+|!?\[([^\]]*)\]\([^)]*\)", re.M)

# Inline code, kept as typed: its marks are code, not markdown (#5341).
_CODE = re.compile(r"(`+)(.+?)\1")

# A line that stands on its own even in lower case: a list item or a table's row.
_ITEM = re.compile(r"^\s*(?:(?:[-*]|\d+\.)\s+|\|)")


def plain_words(text: str, limit: int) -> str:
    """A chat's message as one run of plain words, cut to ``limit`` characters (#5341): no
    markdown marks, and a line that ends without a full stop (a heading, a list item) kept
    apart from the next by " · " rather than run into it; a line that goes on in lower case
    continues the sentence before it."""
    words = ""
    fenced = False
    for raw in (text or "").splitlines():
        if raw.lstrip().startswith(("```", "~~~")):
            fenced = not fenced  # a code block's fence; its lines read as they are
            continue
        if fenced:
            line = " ".join(raw.split())
        else:
            # Inline code is set aside while the marks go, then put back as typed.
            spans = [match.group(2) for match in _CODE.finditer(raw)]
            unmarked = _MARKUP.sub(lambda match: match.group(1) or "", _CODE.sub("\0", raw))
            for span in spans:
                unmarked = unmarked.replace("\0", span, 1)
            line = " ".join(unmarked.split()).strip("| ")
        if not line or set(line) <= set("-:|*_ "):
            continue  # an empty line, a table's rule or a horizontal rule
        if not words:
            words = line
        elif words.endswith((".", "!", "?", ":", ";")) or (
            line[0].islower() and not _ITEM.match(raw)
        ):
            words = f"{words} {line}"
        else:
            words = f"{words} · {line}"
    if len(words) > limit:
        words = words[: limit - 1].rstrip(" ·") + "…"
    return words


_SENTENCE = re.compile(r"[^.!?\n]*[?](?=\s|$)|[^.!?\n]+[.!]?")
QUESTION_LIMIT = 200


_BLOCKED_LINE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?\**blocked\b", re.I | re.M)
REASON_LIMIT = 200


def blocked_reason(text: str) -> str:
    """Why a worker says it is blocked, from its report: the first clause of the first line
    that starts with "Blocked", without the word itself; "" when no line does (#2332)."""
    plain = _MARKUP.sub(lambda match: match.group(1) or "", text or "")
    found = _BLOCKED_LINE.search(plain)
    if found is None:
        return ""
    line = plain[found.start():].splitlines()[0].strip().lstrip("-* ").strip()
    line = re.sub(r"^blocked\b\s*(?:on\b|by\b|:|—|-)?\s*", "", line, flags=re.I)
    first = _SENTENCE.findall(line)
    clause = (first[0] if first else line).split(";", 1)[0]
    picked = " ".join(clause.split()).rstrip(".;:")
    if len(picked) > REASON_LIMIT:
        picked = picked[: REASON_LIMIT - 1].rstrip() + "…"
    return picked


def question(text: str) -> str:
    """What a worker's last message asks, in one line; "" when it says nothing usable.

    The last sentence that ends in a question mark. A message that asks nothing gives "":
    its first sentence is usually what the worker did, not what it needs from a person.
    """
    plain = _MARKUP.sub(lambda match: match.group(1) or "", text or "").strip()
    if not plain:
        return ""
    sentences = [item.strip() for item in _SENTENCE.findall(plain) if item.strip()]
    asked = [item for item in sentences if item.endswith("?")]
    picked = asked[-1] if asked else ""
    picked = " ".join(picked.split())
    if len(picked) > QUESTION_LIMIT:
        picked = picked[: QUESTION_LIMIT - 1].rstrip() + "…"
    return picked
