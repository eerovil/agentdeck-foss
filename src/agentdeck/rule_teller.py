"""Which rules a running chat lacks, told with its next message (#6674).

What a chat holds is read from its own log each time: the start text in force, then every
telling since. So a compaction, a roll back or a new session needs no record kept in step.
One row a message (``Db.rule_messages``) gives a retry the same text and covers a message
still on its way to the log. Any doubt means the message goes without rules: telling a rule
late or twice is harmless, and this never sends, holds or repeats a message.

The program that will hand messages over (#6661) calls ``rules_for`` and ``refused``, so this
file and what it imports hold no rule and no page code.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Protocol

from .public_origin import public_origin
from .rule_shelf import Shelf
from .rule_text import entries, lacking, marked, split_rules, told

log = logging.getLogger(__name__)

#: How long a message's row is kept: longer than any retry of it.
KEEP_S = 30 * 24 * 3600

#: Rules worked out slower than this stay behind: the message goes without them.
SLOW_S = 5.0


@dataclass(frozen=True)
class ChatRules:
    """What a chat's log shows since its last compaction."""

    #: The start text in force.
    start: str
    #: When the history was compacted, or 0.
    since: float
    #: Each telling the chat read: its name, and its parts.
    tellings: list[tuple[str, list[str]]] = field(default_factory=list)
    #: The names of all tellings in the log, those a person rolled back too.
    seen: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RuledChat:
    """A chat whose rules can be told with a message."""

    role: str
    program: str
    #: Reads the log; None when it does not show what the chat holds.
    rules: Callable[[], ChatRules | None]
    #: Whether the chat has read any message since a time.
    read_since: Callable[[float], bool]


def _name(message_id: str) -> str:
    """What a message's rules are called in the log and the store: its id may be a secret."""
    return hashlib.sha256(message_id.encode()).hexdigest()[:12]


class Store(Protocol):
    def rule_message(self, message_id: str) -> str | None: ...
    def add_rule_message(
        self, message_id: str, session_key: str, rules: str, at: float
    ) -> None: ...
    def forget_rule_message(self, message_id: str) -> None: ...
    def rules_sent(self, session_key: str, since: float) -> list[tuple[str, float]]: ...
    def prune_rule_messages(self, before: float) -> None: ...


class RuleTeller:
    def __init__(
        self,
        shelf: Shelf,
        store: Store,
        *,
        token_of: Callable[[str], str | None],
        mac_on: Callable[[str | None], bool] = lambda _token: False,
        address: Callable[[], str] = public_origin,
    ) -> None:
        self.shelf = shelf
        self.store = store
        self.token_of = token_of
        self.mac_on = mac_on
        self.address = address
        # A steer and a queued message must not both take the same change.
        self._one_at_a_time = threading.Lock()

    def rules_for(
        self,
        message_id: str,
        session_key: str,
        chat: RuledChat | None,
        fits: Callable[[str], bool] = lambda _rules: True,
    ) -> str:
        """What goes in front of this message, or "". The same id gets the same answer until
        ``refused``. ``fits`` turns down a text the message cannot carry: it then waits."""
        if chat is None:
            return ""
        name = _name(message_id)
        begun = time.monotonic()
        try:
            with self._one_at_a_time:
                kept = self.store.rule_message(name)
                if kept is not None:
                    return kept
                body = self._lacking(session_key, chat)
                rules = marked(name, body) if body else ""
                if rules and not fits(rules):
                    log.warning("the rules %s lacks do not fit in its message", session_key)
                    rules = ""
                if rules and time.monotonic() - begun > SLOW_S:
                    log.warning("the rules %s lacks took too long to work out", session_key)
                    rules = ""
                self.store.add_rule_message(name, session_key, rules, time.time())
        except Exception:  # noqa: BLE001 - a rule never stops the message it rides on
            log.warning("the rules %s lacks were not worked out", session_key, exc_info=True)
            return ""
        if rules:
            log.info("message %s to %s carries rules", name, session_key)
        return rules

    def refused(self, message_id: str) -> None:
        """This message was surely not sent: its rules are untold."""
        try:
            self.store.forget_rule_message(_name(message_id))
        except Exception:  # noqa: BLE001 - then it counts as on its way, and is told later
            log.warning("the rules of a refused message were not taken back", exc_info=True)

    def prune(self) -> None:
        try:
            self.store.prune_rule_messages(time.time() - KEEP_S)
        except Exception:  # noqa: BLE001 - old rows are only untidy
            log.warning("old rule messages not pruned", exc_info=True)

    def _lacking(self, session_key: str, chat: RuledChat) -> str:
        shown = chat.rules()
        token = self.token_of(session_key)
        if shown is None or token is None:  # without its token today's text would be another's
            return ""
        held = entries(shown.start)
        for _name, parts in shown.tellings:
            held = told(held, parts)
        for parts in self._on_the_way(session_key, chat, shown):
            held = told(held, parts)
        today = self.shelf.start(
            chat.role,
            chat.program,
            token=token,
            address=self.address(),
            mac=self.mac_on(token),
            otherwise="",
        )
        return "".join(lacking(held, entries(today.text))) if today.text else ""

    def _on_the_way(
        self, session_key: str, chat: RuledChat, shown: ChatRules
    ) -> Iterable[list[str]]:
        """Tellings sent but not in the log. One is lost once the chat has read a later
        message: messages are read in the order they were sent."""
        for rules, at in self.store.rules_sent(session_key, shown.since):
            [(name, body)] = split_rules(rules)[0]
            if name not in shown.seen and not chat.read_since(at):
                yield [body]
