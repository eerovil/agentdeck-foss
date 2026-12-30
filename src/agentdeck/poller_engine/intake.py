"""Reads the ``/reviewed`` verdicts in an issue comment (#2108).

The grammar is strict: a verdict must start at the first non-whitespace character, so
examples in prose or code never fire, and a comment carrying the bot marker never counts.
A malformed one comes back as ``INVALID_REVIEWED``, so the caller can say so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

# One named release target: `repo#12`, or `owner/repo#12` for the same thing spelled in full.
# The owner is dropped, because a card's targets all live under the project's own org and the
# rest of the engine keys a pull request as `repo#number`.
_REF_RE = re.compile(r"^(?:(?P<owner>[A-Za-z0-9._-]+)/)?(?P<repo>[A-Za-z0-9._-]+)#(?P<number>\d+)$")
# An outside reviewer's verdict on one pull request (#2108):
# `/reviewed pass <head> <digest>`, optionally naming the pull request when the card has more
# than one. The digest was a hash of the diff the reviewer read. The deck neither computes nor
# compares one since #6764: its own reviewers answer through `deck-request`, and the commit
# they answer for is on the review's record. This reads comments on GitHub, where a pass from
# an older deck still states one. `changes-needed` needs none.
# `no-code` (#3322) is a review whose findings need no code change, and states the digest as a
# pass does: on a Work the deck merges, fixing them needs no new review. `minor` (#4474) is the
# same with small code fixes allowed: the deck checks the fix push's size itself.
_REVIEWED_RE = re.compile(
    r"^\s*/reviewed\s+(?P<verdict>pass|changes-needed|no-code|minor)\s+(?P<head>[0-9a-fA-F]{7,40})"
    r"(?:\s+(?P<digest>[0-9a-fA-F]{64}))?"
    r"(?:\s+(?P<ref>\S+))?\s*$",
    re.IGNORECASE,
)
# HTML comments trailing a verdict, such as the ChatGPT reviewer's `<!-- chatgpt-review -->`
# marker line (#2673). They render as nothing, so they are dropped before the verdict is
# matched; only trailing ones, so anything visible after the reference is still refused.
_TRAILING_HTML_COMMENTS_RE = re.compile(r"(?:\s*<!--(?:(?!-->).)*-->)+\s*$", re.DOTALL)


class CommandKind(Enum):
    REVIEWED = "reviewed"  # an external reviewer's verdict on a commit (#2108)
    INVALID_REVIEWED = "invalid-reviewed"


@dataclass(frozen=True)
class Command:
    """One parsed ``/reviewed`` line.

    ``verdict``, ``head`` and ``digest`` are what an outside reviewer decided, the commit it
    decided about, and the hash of the diff it actually read. ``targets`` names the one pull
    request the verdict covers, which a card with a single open one never has to spell out.
    """

    kind: CommandKind
    targets: tuple[str, ...] = ()
    verdict: str = ""
    head: str = ""
    digest: str = ""
    # Why an ``INVALID_REVIEWED`` did not read, for the reviewer's chat (#4856): without it
    # a cut-short digest was blamed on the short pull request name beside it.
    reason: str = ""
    # The owner a ``REVIEWED`` target was written with, lowercased, or "" when it named none:
    # a verdict posted on an issue in another repository must not land on a namesake (#5188).
    owner: str = ""

    @property
    def is_valid(self) -> bool:
        return self.kind is not CommandKind.INVALID_REVIEWED


def parse_verdicts(body: str | None, *, bot_marker: str = "") -> tuple[Command, ...] | None:
    """Every ``/reviewed`` verdict in a comment, one per line, or None if it carries none.

    A Work with more than one pull request gets one verdict line for each, and a reviewer may
    send them in one comment (#3161). Every non-blank line must be a verdict: one line that is
    not makes the whole comment a single ``INVALID_REVIEWED``, so a half-read comment never
    records some of its verdicts and drops the rest without a word.
    """
    if bot_marker and bot_marker in (body or ""):
        return None
    text = _TRAILING_HTML_COMMENTS_RE.sub("", (body or "").strip())
    if not text.lower().startswith("/reviewed"):
        return None
    # Numbered as the comment's own lines, blank ones counted, the leading ones too, so the
    # chat finds the right one.
    raw = body or ""
    skipped = raw[: len(raw) - len(raw.lstrip())].count("\n")
    numbered = [
        (n, line.strip()) for n, line in enumerate(text.splitlines(), skipped + 1) if line.strip()
    ]
    commands = tuple(_reviewed(line) for _n, line in numbered)
    for (number, _line), command in zip(numbered, commands, strict=True):
        if not command.is_valid:
            where = f"line {number}: " if len(numbered) > 1 else ""
            return (Command(CommandKind.INVALID_REVIEWED, reason=where + command.reason),)
    return commands


def _reviewed(text: str) -> Command:
    """One ``/reviewed`` verdict, or ``INVALID_REVIEWED`` when it does not read as one."""
    reviewed = _REVIEWED_RE.match(text)
    if not reviewed:
        return Command(CommandKind.INVALID_REVIEWED, reason=_why_unread(text))
    verdict = reviewed.group("verdict").lower()
    digest = (reviewed.group("digest") or "").lower()
    if verdict in ("pass", "no-code", "minor") and not digest:
        return Command(CommandKind.INVALID_REVIEWED, reason=_why_unread(text))
    named = reviewed.group("ref")
    targets: tuple[str, ...] = ()
    owner = ""
    if named:
        ref = _REF_RE.match(named)
        if not ref:
            return Command(CommandKind.INVALID_REVIEWED, reason=_why_unread(text))
        targets = (f"{ref.group('repo')}#{int(ref.group('number'))}",)
        owner = (ref.group("owner") or "").lower()
    return Command(
        CommandKind.REVIEWED,
        targets=targets,
        owner=owner,
        verdict=verdict,
        head=reviewed.group("head").lower(),
        digest=digest,
    )


_VERDICT_WORDS = ("pass", "changes-needed", "no-code", "minor")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def _why_unread(text: str) -> str:
    """The first word of a ``/reviewed`` line that is not what it should be, in plain words.

    It names the word by its place and shape and never quotes it: the reason goes to an agent's
    chat, and the comment's text is not the deck's to relay there.
    """
    words = text.split()
    if not words or words[0].lower() != "/reviewed":
        return "it does not start with `/reviewed`"
    if len(words) < 2:
        return f"the verdict word after `/reviewed` is missing ({', '.join(_VERDICT_WORDS)})"
    if words[1].lower() not in _VERDICT_WORDS:
        return f"the word after `/reviewed` is not one of {', '.join(_VERDICT_WORDS)}"
    if len(words) < 3 or not _HEX_RE.match(words[2]) or not 7 <= len(words[2]) <= 40:
        return "the commit id after the verdict is missing or not 7 to 40 hex characters"
    rest = words[3:]
    token = rest[0] if rest else ""
    if token and not _REF_RE.match(token):
        if _HEX_RE.match(token) and len(token) != 64:
            return f"the diff digest is {len(token)} characters long, not 64"
        if not _HEX_RE.match(token):
            return (
                "the word after the commit id is neither a 64-character hex diff digest"
                " nor a pull request such as owner/repo#12"
            )
    if _HEX_RE.match(token):
        rest = rest[1:]
    elif words[1].lower() != "changes-needed":
        return "the 64-character diff digest after the commit id is missing"
    if rest and not _REF_RE.match(rest[0]):
        return "the word after the digest is not a pull request such as owner/repo#12"
    if len(rest) > 1:
        return "there is more after the pull request"
    return "it does not read as a verdict"
