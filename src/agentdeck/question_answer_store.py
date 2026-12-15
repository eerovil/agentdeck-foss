"""One answer per question, and an epic's pick beside it (#4980).

A child card of an epic asks the owner a question in its own box. Before #4980 the epic's
keeper asked it again in a box of its own, and the owner answered both, sometimes
differently. Now the question has one place to answer, and two tables back that:

- ``question_answer_claims``: the first answer to a question, written in one insert before
  the deck hands the answer to the agent. A different later answer finds the row and is
  refused; the same answer again (a retry) passes. The row survives a crash between the
  delivery and the provider closing the question, so a second answer cannot slip in then.
- ``question_advice``: the epic's pick for a question and why, shown in the question's box.

Both are keyed by the asking chat's durable identity and ``step_questions.question_key``,
which names one asking of one question (see there). Rows older than ``KEEP`` are pruned
on write: a question that waits longer than that is asked again anyway.

Mixed into ``db.Db``: every method runs under the store's one lock and connection.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

SCHEMA = """
-- The first answer the deck sent to one asking of one question (#4980).
CREATE TABLE IF NOT EXISTS question_answer_claims (
    chat_id TEXT NOT NULL,
    question_key TEXT NOT NULL,
    answer_digest TEXT NOT NULL,
    answer TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, question_key)
);
-- An epic chat's pick for a step's question, shown in that question's box (#4980).
CREATE TABLE IF NOT EXISTS question_advice (
    chat_id TEXT NOT NULL,
    question_key TEXT NOT NULL,
    work_id TEXT NOT NULL,
    option TEXT NOT NULL,
    why TEXT NOT NULL,
    given_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, question_key)
);
"""

KEEP = timedelta(days=14)


class Claim(NamedTuple):
    answer: str
    claimed_at: datetime


class Advice(NamedTuple):
    work_id: str
    option: str
    why: str


def _when(value: object) -> datetime:
    when = datetime.fromisoformat(str(value))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class QuestionAnswerStore:
    """The claim and advice reads and writes; ``db.Db`` supplies the lock and connection."""

    _lock: Any
    _conn: sqlite3.Connection

    def _query_or_raise(self, sql: str, params: tuple = ()) -> list[tuple]:  # pragma: no cover
        raise NotImplementedError

    def claim_answers(
        self, chat_id: str, answers: dict[str, tuple[str, str]], now: datetime | None = None
    ) -> tuple[Claim | None, dict[str, tuple[str, str]]]:
        """Claim every question in ``answers`` (question key → (digest, answer)) at once.

        ``(None, written)`` when all are claimed: ``written`` are the new rows, never a row
        an earlier same answer holds, so releasing them cannot drop that answer's claim.
        Else ``(the first other answer found, {})``, and nothing is written. The check and
        the write are one transaction, so of two answers at once only one gets None.
        """
        now = now or datetime.now(UTC)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "DELETE FROM question_answer_claims WHERE claimed_at < ?",
                ((now - KEEP).isoformat(),),
            )
            written = {}
            for key, (digest, answer) in answers.items():
                if key.startswith("v2:"):
                    legacy = self._conn.execute(
                        "SELECT answer, claimed_at FROM question_answer_claims"
                        " WHERE chat_id = ? AND question_key = ? AND answer_digest != ?",
                        (chat_id, key.split(":")[1], digest),
                    ).fetchone()
                    if legacy:
                        return Claim(str(legacy[0]), _when(legacy[1])), {}
                row = self._conn.execute(
                    "SELECT answer_digest, answer, claimed_at FROM question_answer_claims"
                    " WHERE chat_id = ? AND question_key = ?",
                    (chat_id, key),
                ).fetchone()
                if row is not None and row[0] != digest:
                    return Claim(str(row[1]), _when(row[2])), {}
                if row is None:
                    written[key] = (digest, answer)
            self._conn.executemany(
                "INSERT OR IGNORE INTO question_answer_claims"
                " (chat_id, question_key, answer_digest, answer, claimed_at)"
                " VALUES (?, ?, ?, ?, ?)",
                [
                    (chat_id, key, digest, answer, now.isoformat())
                    for key, (digest, answer) in written.items()
                ],
            )
        return None, written

    def release_answers(self, chat_id: str, answers: dict[str, tuple[str, str]]) -> None:
        """Drop the claims ``claim_answers`` made for an answer the agent refused outright."""
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM question_answer_claims"
                " WHERE chat_id = ? AND question_key = ? AND answer_digest = ?",
                [(chat_id, key, digest) for key, (digest, _answer) in answers.items()],
            )

    def put_question_advice(
        self,
        chat_id: str,
        question_key: str,
        advice: Advice,
        now: datetime | None = None,
    ) -> None:
        now = now or datetime.now(UTC)
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM question_advice WHERE given_at < ?", ((now - KEEP).isoformat(),)
            )
            self._conn.execute(
                "INSERT INTO question_advice"
                " (chat_id, question_key, work_id, option, why, given_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (chat_id, question_key) DO UPDATE SET work_id = excluded.work_id,"
                " option = excluded.option, why = excluded.why, given_at = excluded.given_at",
                (chat_id, question_key, advice.work_id, advice.option, advice.why, now.isoformat()),
            )

    def question_advice(self, chat_id: str, keys: tuple[str, ...]) -> dict[str, Advice]:
        """The advice held for these question keys of one chat, by key."""
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        rows = self._query_or_raise(
            "SELECT question_key, work_id, option, why FROM question_advice"
            f" WHERE chat_id = ? AND question_key IN ({marks})",
            (chat_id, *keys),
        )
        return {str(key): Advice(str(w), str(o), str(y)) for key, w, o, y in rows}
