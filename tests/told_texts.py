"""The texts chats are told, as a test reads them: made from the rule folder, marks filled in."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from agentdeck import mac_runner
from agentdeck.agent_guide.composer import KINDS, Composer
from agentdeck.agent_guide.pages import host_facts
from agentdeck.rule_shelf import Shelf, ShelfText, _filled
from agentdeck.rule_text import entries

#: The kinds of chat that get the deck's rules; a reviewer has its own, shorter set.
FULL = ("work", "general", "deck", "delegated")
GUIDED = (*FULL, "reviewer")
assert set(GUIDED) < set(KINDS)


class NamingShelf(Shelf):
    """A shelf for the tests of a host: each text says only for whom it was asked."""

    def start(self, role, program, *, token, address, mac=False, otherwise="") -> ShelfText:
        return ShelfText(told(role, program, token), "", f"{role}/{program}")


def told(role: str, program: str, token: str | None) -> str:
    return f"[job] You are a {role} chat on {program}. Your token: {token}."


SHELF = NamingShelf(Path("/nonexistent"))


class TodaysShelf(Shelf):
    """Today's texts for this host, as a web start publishes them, without the files."""

    def start(self, role, program, *, token, address, mac=False, otherwise="") -> ShelfText:
        host = host_facts()
        tool = ("on" if mac else "off") if host.mac else ""
        facts = replace(host, token=bool(token), address=bool(address), mac=tool)
        text = _filled(Composer().start_text(role, program, facts).text, address, token)
        return ShelfText(text, "", "today")


TODAY = TodaysShelf(Path("/nonexistent"))


def mac_rules(token: str) -> str:
    """The Mac rules in the text a chat with this token starts with."""
    text = TODAY.start(
        "work", "claude_code", token=token, address="", mac=mac_runner.switched_on(token)
    ).text
    return "\n".join(rule for name, rule in entries(text).items() if name.startswith("mac-"))


def start_text(
    role: str,
    provider: str = "claude_code",
    *,
    session_token: str | None = None,
    origin: str = "",
) -> str:
    """What a chat of this kind starts with on this host."""
    known = replace(host_facts(), token=bool(session_token), address=bool(origin))
    return _filled(Composer().start_text(role, provider, known).text, origin, session_token or "")


def pages() -> dict[str, str]:
    composer, facts = Composer(), host_facts()
    return {topic: composer.page(topic, facts) or "" for topic in composer.pages()}
