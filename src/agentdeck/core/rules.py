"""The rules a chat lacks, put in front of its next message (#6674), for the runner.

``rule_teller`` works them out. This gives it the chat as the core knows it, and keeps the rows in
the table that today's core uses, so a switch between the cores tells no rule twice.
"""

from __future__ import annotations

from pathlib import Path

from .. import mac_runner
from ..chats import CoreChats
from ..config import AppConfig
from ..providers.claude_code.locked import LOCKED_ROLE
from ..providers.claude_code.rules_in_log import read_rules
from ..providers.claude_code.transcripts import read_messages
from ..providers.delivery import DROPPED_BY_CLAUDE
from ..rule_shelf import Shelf
from ..rule_teller import RuledChat, RuleTeller
from ..saving import ANY_NUMBER, Saver, Statement, Step
from .records import Chat


class Rows:
    """``rule_teller.Store`` over the core's own way to the database."""

    def __init__(self, saver: Saver) -> None:
        self.saver = saver

    def token_of(self, session_key: str) -> str | None:
        where = "SELECT token FROM core_chats WHERE account || ':' || session = ?"
        rows = self.saver.read(where, (session_key,))
        return rows[0][0] if rows else None

    def rolled_back(self, session_key: str) -> list[tuple[int, int]]:
        """The lines that a person took out of the chat's log, from first to last."""
        return CoreChats(self.saver).hidden_lines(session_key)

    def rule_message(self, message_id: str) -> str | None:
        where = "SELECT rules FROM rule_messages WHERE message_id = ?"
        rows = self.saver.read(where, (message_id,))
        return rows[0][0] if rows else None

    def add_rule_message(self, message_id: str, session_key: str, rules: str, at: float) -> None:
        row = (message_id, session_key, rules, at)
        self._save("INSERT INTO rule_messages VALUES (?, ?, ?, ?)", row, 1)

    def forget_rule_message(self, message_id: str) -> None:
        self._save("DELETE FROM rule_messages WHERE message_id = ?", (message_id,), ANY_NUMBER)

    def rules_sent(self, session_key: str, since: float) -> list[tuple[str, float]]:
        where = (
            "SELECT rules, at FROM rule_messages WHERE session_key = ? AND at > ? AND rules != ''"
            " ORDER BY at"
        )
        return [(rules, at) for rules, at in self.saver.read(where, (session_key, since))]

    def prune_rule_messages(self, before: float) -> None:
        self._save("DELETE FROM rule_messages WHERE at < ?", (before,), ANY_NUMBER)

    def _save(self, sql: str, values: tuple, rows: int) -> None:
        self.saver.save(Step((Statement(sql, values, rows),)))


class Rules:
    def __init__(self, saver: Saver, config: AppConfig) -> None:
        self._rows = Rows(saver)
        self._limits = config.inject
        self._teller = RuleTeller(
            Shelf(config.history.rules_path),
            self._rows,
            token_of=self._rows.token_of,
            mac_on=mac_runner.switched_on,
        )
        self._teller.prune()

    def ask(self, send_id: str, chat: Chat, log: Path | None, words: str) -> str:
        role = chat.role or "primary"
        if log is None or role == LOCKED_ROLE:
            return ""
        session_key = f"{chat.account}:{chat.session}"
        gone = self._rows.rolled_back(session_key)

        def hidden(line: int) -> bool:
            return any(first <= line <= last for first, last in gone)

        def fits(rules: str) -> bool:
            whole = rules + words
            return not self._limits.too_long(whole) and not DROPPED_BY_CLAUDE.search(whole)

        ruled = RuledChat(
            role,
            "claude_code",
            rules=lambda: read_rules(log, hidden if gone else None),
            read_since=lambda at: bool(read_messages(log, since=at)),
        )
        return self._teller.rules_for(send_id, session_key, ruled, fits)

    def refused(self, send_id: str) -> None:
        self._teller.refused(send_id)
