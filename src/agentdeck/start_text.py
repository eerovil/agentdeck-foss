"""What changed in a running Claude chat's start text, told with its next message (#6669).

Claude Code keeps the start text a chat was born with until the chat's history is compacted,
whatever a restarted process is given. It writes the text in force to the transcript, so what
a chat holds is read, not guessed: that text, plus the newest change told since the last
compaction (``Db.refresh_start_note``). Any doubt means no note: the message goes as it is.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .providers.base import HeldStartText
from .providers.instructions import (
    RELOCATION_OPENING,
    TOKEN_VARIABLE,
    WORK_ROLES,
    agentdeck_session_instructions,
    role_of_guide,
    session_guide_fingerprint,
)

#: How the note opens, so a rolled-back message's note is told from the deck's other notes.
NOTE_OPENING = "Your AgentDeck start text has changed."
GONE = "These earlier parts no longer hold (replaced by the above, or removed). They began:"
#: How many of its first words name such a part.
OPENING_WORDS = 10


@dataclass(frozen=True)
class StartText:
    """One chat's start text: what its transcript holds, and what a chat like it gets today."""

    #: The chat leg and the compaction ``held`` counts from.
    base: str
    held: str
    today: str

    @property
    def held_id(self) -> str:
        return session_guide_fingerprint(self.held)

    @property
    def today_id(self) -> str:
        return session_guide_fingerprint(self.today)


def compare(
    session_key: str, owned_role: str | None, held: HeldStartText, token: Callable[[], str | None]
) -> StartText | None:
    """``held`` beside today's text for the same chat, or None when that is not known."""
    text = held.text.split(f"\n\n{RELOCATION_OPENING}", 1)[0]
    role = role_of_guide(text)
    # A side chat's history can hold the text of the chat it was copied from.
    expected = {"work"} if owned_role in WORK_ROLES else {owned_role or "primary"}
    if owned_role is None:
        expected.add("delegated")  # an old record says only that no role was named
    if role not in expected:
        return None
    named = token() if TOKEN_VARIABLE in text else None
    if TOKEN_VARIABLE in text and not named:
        return None
    today = agentdeck_session_instructions(role=role, provider="claude_code", session_token=named)
    return StartText(f"{session_key}:{held.since}", text, today)


def _rules(text: str) -> list[str]:
    """The text's paragraphs, each top-level bullet one of its own."""
    rules: list[str] = []
    for paragraph in text.split("\n\n"):
        for number, line in enumerate(paragraph.strip("\n").split("\n")):
            if number and not line.startswith("- "):
                rules[-1] += f"\n{line}"
            else:
                rules.append(line)
    return [rule.strip() for rule in rules if rule.strip()]


def _opening(rule: str) -> str:
    return " ".join(rule.removeprefix("- ").split()[:OPENING_WORDS])


def change_note(old: str, new: str) -> str | None:
    """What a chat holding ``old`` must read to follow ``new``; None when nothing changed."""
    before, after = _rules(old), _rules(new)
    added = [rule for rule in after if rule not in before]
    reworded = {_opening(rule) for rule in added}
    gone = [
        _opening(rule) for rule in before if rule not in after and _opening(rule) not in reworded
    ]
    if not added and not gone:
        return None
    parts = [f"{NOTE_OPENING} Follow this from now on; the rest of that text still holds."]
    if added:
        parts += ["It now says, in place of any earlier wording:", *added]
    if gone:
        parts += [GONE, "\n".join(f"- “{o} …”" for o in gone)]
    return "\n\n".join(parts)
