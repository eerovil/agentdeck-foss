"""A deck of the version before #6721, for tests of two versions side by side.

It saves with that version's own statements, by its own functions' names, and rings no bell.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from agentdeck.db import Db


def _now() -> str:
    return datetime.now(UTC).isoformat()


class OlderDeck(Db):
    def _change(self, sql: str, *values) -> None:
        with self._lock, self._conn:
            self._conn.execute(sql, values)

    def _reads(self, sql: str, *values) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, values).fetchall()

    def ensure_session_chats(self, keys) -> None:
        for key in keys:
            if self._reads("SELECT 1 FROM chat_legs WHERE session_key = ?", key):
                continue
            chat = uuid.uuid4().hex
            with self._lock, self._conn:
                self._conn.execute(
                    "INSERT INTO chats(chat_id, created_at) VALUES (?, ?)", (chat, _now())
                )
                self._conn.execute(
                    "INSERT INTO chat_legs(chat_id, position, session_key, added_at)"
                    " VALUES (?, 0, ?, ?)",
                    (chat, key, _now()),
                )

    def append_chat_leg(self, source: str, target: str) -> None:
        self.ensure_session_chats([source])
        [(chat,)] = self._reads("SELECT chat_id FROM chat_legs WHERE session_key = ?", source)
        own = self._reads("SELECT chat_id FROM chat_legs WHERE session_key = ?", target)
        with self._lock, self._conn:
            for (alone,) in own:
                self._conn.execute("DELETE FROM chat_legs WHERE session_key = ?", (target,))
                self._conn.execute(
                    "INSERT INTO chat_aliases(alias_chat_id, chat_id) VALUES (?, ?)", (alone, chat)
                )
                self._conn.execute("DELETE FROM chats WHERE chat_id = ?", (alone,))
            self._conn.execute(
                "INSERT INTO chat_legs(chat_id, position, session_key, added_at)"
                " SELECT ?1, count(*), ?2, ?3 FROM chat_legs WHERE chat_id = ?1",
                (chat, target, _now()),
            )

    def record_session_token(self, token: str, key: str) -> None:
        self._change(
            "INSERT INTO session_tokens(token, session_key, created_at) VALUES (?, ?, ?)"
            " ON CONFLICT(token) DO UPDATE SET session_key=excluded.session_key",
            token, key, _now(),
        )  # fmt: skip
        source = self._reads(
            "SELECT source_session_key FROM chat_successors WHERE token = ?", token
        )
        if not source:
            return self.ensure_session_chats([key])
        self.append_chat_leg(source[0][0], key)
        self._change(
            "UPDATE chat_successors SET target_session_key = ?, linked_at = ?"
            " WHERE token = ? AND target_session_key IS NULL",
            key, _now(), token,
        )  # fmt: skip

    def reserve_continued_chat_start(self, token: str, source: str) -> None:
        self._change(
            "INSERT OR IGNORE INTO continued_chat_starts"
            " (token, source_session_key, state, reserved_at) VALUES (?, ?, 'reserved', ?)",
            token, source, _now(),
        )  # fmt: skip

    def mark_continued_chat_dispatched(self, token: str) -> None:
        self._change(
            "UPDATE continued_chat_starts SET state = 'dispatched'"
            " WHERE token = ? AND state = 'reserved'",
            token,
        )

    def reserve_chat_successor(self, token: str, source: str) -> None:
        self.ensure_session_chats([source])
        self._change(
            "INSERT INTO chat_successors(source_session_key, token, reserved_at) VALUES (?, ?, ?)",
            source, token, _now(),
        )  # fmt: skip

    def chat_successor(self, source: str) -> tuple | None:
        """The next session, None while it starts, and when it was asked for."""
        found = self._reads(
            "SELECT target_session_key, reserved_at FROM chat_successors"
            " WHERE source_session_key = ?",
            source,
        )
        return found[0] if found else None

    def reserve_chat_fork(self, token: str, source: str, seq: int, action: str | None) -> None:
        self._change(
            "INSERT INTO chat_forks(token, source_session_key, source_seq, action_id, reserved_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            token, source, seq, action, _now(),
        )  # fmt: skip

    def record_transcript_rollback(self, key: str, first: int, last: int) -> None:
        self._change(
            "INSERT INTO transcript_rollbacks(session_key, first_seq, last_seq, rolled_back_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            key, first, last, _now(),
        )  # fmt: skip

    def record_session_opened(self, key: str, at: datetime | None = None) -> None:
        self._change(
            "INSERT INTO session_last_opened(session_key, opened_at) VALUES (?, ?)"
            " ON CONFLICT(session_key) DO UPDATE SET opened_at=excluded.opened_at",
            key, at.isoformat() if at else _now(),
        )  # fmt: skip

    def record_generated_title(self, key: str, title: str, signature: str, source="deckhand"):
        self._change(
            "INSERT INTO generated_titles(session_key, title, evidence_signature,"
            " updated_at, source) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(session_key) DO UPDATE SET"
            " title=excluded.title, evidence_signature=excluded.evidence_signature,"
            " updated_at=excluded.updated_at, source=excluded.source",
            key, title, signature, _now(), source,
        )  # fmt: skip

    def record_session_pull_request(self, key: str, ref) -> None:
        self._change(
            "INSERT INTO session_pull_requests"
            "(session_key, repository, number, added_at, work_id) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(session_key, repository, number) DO NOTHING",
            key, ref.repository, ref.number, _now(), ref.work_id,
        )  # fmt: skip

    def record_session_issue(self, key: str, ref) -> None:
        self._change(
            "INSERT INTO session_issues(session_key, repository, number, added_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(session_key, repository, number) DO NOTHING",
            key, ref.repository, ref.number, _now(),
        )  # fmt: skip

    def record_session_attention_report(self, key: str, state: str, detail: str = "") -> None:
        self._change(
            "INSERT INTO session_attention_reports(session_key, state, updated_at, detail)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(session_key) DO UPDATE SET"
            " state=excluded.state, updated_at=excluded.updated_at, detail=excluded.detail",
            key, state, _now(), detail,
        )  # fmt: skip

    def record_delegated_session(self, key: str, parent: str) -> None:
        self._change(
            "INSERT INTO delegated_sessions(session_key, created_at, parent_session_id)"
            " VALUES (?, ?, ?) ON CONFLICT(session_key) DO UPDATE SET"
            " parent_session_id = excluded.parent_session_id",
            key, _now(), parent,
        )  # fmt: skip

    def note_person_message(self, chat: str, at: str) -> None:
        self._change(
            "INSERT INTO chat_person_messages(chat_id, at) VALUES (?, ?)"
            " ON CONFLICT(chat_id) DO UPDATE SET at=MAX(at, excluded.at)",
            chat, at,
        )  # fmt: skip
        self._change("DELETE FROM work_person_steps WHERE chat_id = ?", chat)

    def forget(self, table: str, key: str) -> None:
        self._change(f"DELETE FROM {table} WHERE session_key = ?", key)
