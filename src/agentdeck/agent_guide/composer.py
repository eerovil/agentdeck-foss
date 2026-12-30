"""Makes the finished texts from the rule folder and a few facts (#6673).

No network, clock, database or log of a chat: the same facts always give the same text. What
only the program that holds a chat knows stays marked in the text, for it to fill in:
``{{token}}`` in Codex's texts (Claude's name the shell variable, so that all its chats share
one text) and ``{{address}}``, the deck's public address, where that is known.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache

from .folder import Entry, read_folder

log = logging.getLogger(__name__)

PROGRAMS = ("claude_code", "codex")
#: Each kind of chat and the files its start text is made of, in this order. A rule or page
#: whose `also` names the kind comes before them, from whatever file it is in.
KINDS: dict[str, tuple[str, ...]] = {
    "work": ("shared", "work"),
    "reviewer": ("reviewer",),
    "general": ("shared", "general"),
    "deck": ("shared", "deck"),  # the owner's always-on helper
    "delegated": ("shared", "delegated"),
    "limited": ("limited",),
    "research": ("research",),  # Codex's web-only research
    "claude-helper": (),  # what a Claude chat's own helpers are told: the rules `also` for it
}
#: These know nothing of the deck: no names, pages or neighbours' paragraphs.
BARE = ("limited", "research")
ONLY_ON = {"limited": "claude_code", "research": "codex", "claude-helper": "claude_code"}
#: The stored roles of today's program that have another name here (F8, #4865).
STORED = {"primary": "general", "keeper": "work", "locked": "limited"}

TOKEN_MARK = "{{token}}"
ADDRESS_MARK = "{{address}}"
TOKEN_VARIABLE = "$AGENTDECK_SESSION_TOKEN"
_MARK = re.compile(r"\{\{(> )?([a-z-]+)\}\}")


@dataclass(frozen=True)
class Facts:
    """What this host has and what is known of the chat."""

    token: bool = True
    address: bool = True
    messages: bool = False
    #: The Mac tool: "" where it is not set up, else "off" or "on" for this chat.
    mac: str = ""
    mac_address: str = ""
    mac_wrapper: bool = False

    def flags(self) -> frozenset[str]:
        named = {
            "token": self.token,
            "address": self.address,
            "no-address": not self.address,
            "messages": self.messages,
            "mac": bool(self.mac),
            "mac-off": self.mac == "off" and self.token,
            "mac-on": self.mac == "on" and self.token,
            "mac-wrapper": self.mac_wrapper,
            "no-mac-wrapper": not self.mac_wrapper,
        }
        return frozenset(name for name, true in named.items() if true)


NO_FACTS = Facts()


@dataclass(frozen=True)
class WorkFacts:
    """What a Work's first message says about its issue and repository."""

    issue: str
    branch: str
    #: The repository the issue is in, and the one its pull request goes into.
    repository: str
    into: str
    base: str
    asked: str = ""
    checks: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    copy_questions: bool = False
    agent_tests: bool = False
    nightly_tests: bool = False

    def flags(self) -> frozenset[str]:
        own = self.agent_tests and not self.tests
        named = {
            "filed": bool(self.issue),
            "not-filed": not self.issue,
            "copied-questions": self.copy_questions,
            "agent-tests": own,
            "nightly-tests": own and self.nightly_tests,
            "no-nightly-tests": own and not self.nightly_tests,
            "deck-tests": not own,
        }
        return frozenset(name for name, true in named.items() if true)


@dataclass(frozen=True)
class StartText:
    text: str
    #: The text's rules by name, each in its finished wording, to tell one from its older form.
    entries: dict[str, str] = field(default_factory=dict)


@cache
def _whole_folder() -> dict[str, Entry]:
    return read_folder()


class Composer:
    def __init__(self, entries: Mapping[str, Entry] | None = None) -> None:
        self.entries = _whole_folder() if entries is None else entries

    def start_text(self, kind: str, program: str, facts: Facts = NO_FACTS) -> StartText:
        kind = self.kind(kind)
        if program not in PROGRAMS:
            raise ValueError(f"no agent program {program!r}")
        if ONLY_ON.get(kind, program) != program:
            raise ValueError(f"a {kind} chat runs only on {ONLY_ON[kind]}")
        flags, values = facts.flags(), {"mac-address": facts.mac_address}
        if program == "claude_code":
            values["token"] = TOKEN_VARIABLE
        entries: dict[str, str] = {}
        for entry in self._chosen(kind):
            if self._holds(entry, program, flags) and not _left_out(entry, kind, program):
                if _is_page(entry):
                    entries[f"page {entry.name}"] = entry.when
                else:
                    entries[entry.name] = self._filled(entry.text, program, flags, values)
        if kind in BARE:
            return StartText("\n\n".join(entries.values()), entries)
        return StartText("\n".join(f"[{n}] {text}" for n, text in entries.items()), entries)

    def kind(self, stored: str) -> str:
        """A chat's kind from its stored name: one this version does not have is general."""
        kind = STORED.get(stored, stored)
        if kind not in KINDS:
            log.warning("unknown kind of chat %r gets the general start text", stored)
            return "general"
        return kind

    def pages(self) -> dict[str, Entry]:
        return {e.name: e for e in self.entries.values() if _is_page(e)}

    def page(self, topic: str, facts: Facts = NO_FACTS) -> str | None:
        """One guide page's text, or None when there is no page of that name."""
        entry = self.pages().get(topic)
        if entry is None:
            return None
        if entry.otherwise and not facts.flags().issuperset(entry.needs):
            return entry.otherwise
        return self._filled(entry.text, "", facts.flags(), {})

    def page_index(self) -> str:
        """Every page with the moment to read it, for a chat that asked for none by name."""
        return "\n".join(f"/api/guide/{e.name}: {e.when}" for e in self.pages().values())

    def first_message(self, work: WorkFacts) -> str:
        values = {
            "issue": work.issue or "<the issue the deck names>",
            "branch": work.branch,
            "repository": work.repository,
            "into": work.into,
            "base": work.base,
            "checks": ", ".join(work.checks) or "none",
            "tests": ", ".join(work.tests) or "none",
        }
        flags = work.flags()
        parts = [
            self._filled(entry.text, "", flags, values)
            for entry in self.entries.values()
            if entry.file == "first-message" and self._holds(entry, "", flags)
        ]
        # What was asked is the person's own text: put in last, so nothing in it is filled in.
        return "\n\n".join(parts).replace("{{asked}}", work.asked.strip()) + "\n"

    def _chosen(self, kind: str) -> list[Entry]:
        files = KINDS[kind]
        order = {file: at for at, file in enumerate(files)}
        rules = [
            e
            for e in self.entries.values()
            if e.file in order or (kind in e.also and not _is_page(e))
        ]
        rules.sort(key=lambda e: order.get(e.file, -1))
        pages = [
            e for e in self.pages().values() if e.listed and ("shared" in files or kind in e.also)
        ]
        neighbours = [e for e in self.entries.values() if e.file == "neighbours"]
        return rules + pages + (neighbours if "shared" in files else [])

    @staticmethod
    def _holds(entry: Entry, program: str, flags: frozenset[str]) -> bool:
        return (not entry.only or program in entry.only) and flags.issuperset(entry.needs)

    def _filled(
        self, text: str, program: str, flags: frozenset[str], values: Mapping[str, str]
    ) -> str:
        def fill(mark: re.Match[str]) -> str:
            name = mark[2]
            if not mark[1]:
                return values.get(name, mark[0])
            pulled = self.entries.get(name)
            if pulled is None:
                raise ValueError(f"no rule {name!r} to pull in")
            # A page's limits say who hears of it; its text reads the same for everyone.
            if not _is_page(pulled) and not self._holds(pulled, program, flags):
                return ""
            return self._filled(pulled.text, program, flags, values)

        return _MARK.sub(fill, text).strip()


def _is_page(entry: Entry) -> bool:
    return entry.file.startswith("pages/")


def _left_out(entry: Entry, kind: str, program: str) -> bool:
    return kind in entry.not_for or f"{kind}/{program}" in entry.not_for
