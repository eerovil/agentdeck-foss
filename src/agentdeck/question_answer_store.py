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
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from .standin import SCHEMA as STANDIN_SCHEMA

SCHEMA = (
    STANDIN_SCHEMA
    + """
-- The first answer the deck sent to one asking of one question (#4980).
CREATE TABLE IF NOT EXISTS question_answer_claims (
    chat_id TEXT NOT NULL,
    question_key TEXT NOT NULL,
    answer_digest TEXT NOT NULL,
    answer TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    -- The question's words, and the id an epic is told it by (``work_hidden.box_question_ids``):
    -- "" on a row from before #5753 and for a box with a secret, which no epic hears of.
    question TEXT NOT NULL DEFAULT '',
    question_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'unknown',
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
)

KEEP = timedelta(days=14)


class Claim(NamedTuple):
    answer: str
    claimed_at: datetime


class NewClaim(NamedTuple):
    """One question's answer as ``claim_answers`` writes it."""

    digest: str
    answer: str
    question: str = ""
    question_id: str = ""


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
        self,
        chat_id: str,
        answers: dict[str, NewClaim],
        now: datetime | None = None,
        *,
        board_id: str = "",
    ) -> tuple[Claim | None, dict[str, NewClaim]]:
        """Claim every question in ``answers`` (by question key) at once.

        ``(None, written)`` when all are claimed: ``written`` are the new rows, never a row
        an earlier same answer holds, so releasing them cannot drop that answer's claim.
        Else ``(the first other answer found, {})``, and nothing is written. The check and
        the write are one transaction, so of two answers at once only one gets None.
        """
        now = now or datetime.now(UTC)
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                "DELETE FROM question_answer_claims WHERE claimed_at < ?"
                " AND answer_digest NOT LIKE 'board-answer:%' AND answer_digest NOT LIKE"
                " 'wc-standin:%' AND source != 'pending_form'",
                ((now - KEEP).isoformat(),),
            )
            written = {}
            for key, claim in answers.items():
                digest = claim.digest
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
                if row is not None and (board_id or row[0] != digest):
                    return Claim(str(row[1]), _when(row[2])), {}
                if row is None:
                    written[key] = claim
            if board_id:
                if board_id.startswith("wc-standin:"):
                    from .standin import check_claim

                    check_claim(self._conn, board_id, chat_id, answers)
                # The inbox and all its question claims cross the send boundary together.
                # A local retry with identical text must not match this operation.
                if not self._conn.execute(
                    "UPDATE work_actions SET result=json_set(result, '$.phase', 'sent')"
                    " WHERE action_id=? AND action IN ('board-answer','wc_standin') AND"
                    " outcome IS NULL"
                    " AND json_extract(result, '$.phase')='new'"
                    # check_claim above checked the stand-in's box against completion in
                    # this same transaction. Ordinary board answers still need an active Work.
                    " AND ((action='wc_standin' AND ?=1) OR (SELECT event FROM work_lifecycle"
                    " WHERE work_id=work_actions.work_id"
                    " ORDER BY seq DESC LIMIT 1) IN ('started', 'reopened'))",
                    (board_id, board_id.startswith("wc-standin:")),
                ).rowcount:
                    raise sqlite3.IntegrityError("board answer already claimed")
                written = {k: c._replace(digest=board_id) for k, c in written.items()}
            self._conn.executemany(
                "INSERT OR IGNORE INTO question_answer_claims"
                " (chat_id, question_key, answer_digest, answer, claimed_at, question, question_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (chat_id, key, c.digest, c.answer, now.isoformat(), c.question, c.question_id)
                    for key, c in written.items()
                ],
            )
        return None, written

    def claimed_answers(
        self, chat_id: str, question_ids: Iterable[str]
    ) -> list[tuple[str, str, str]]:
        """(id, question, answer) of each question claimed under ``question_ids``, oldest
        first (#5753); of two claims on one question, only the newest. A box of several
        questions answered at once has one id for them all.

        Raises when the store cannot be read: no rows means nobody answered."""
        ids = tuple(filter(None, question_ids))
        marks = ",".join("?" for _ in ids)
        rows = self._query_or_raise(
            "SELECT question_id, question, answer FROM question_answer_claims"
            f" WHERE source != 'pending_form' AND chat_id = ? AND question_id IN ({marks})"
            " ORDER BY claimed_at, rowid",
            (chat_id, *ids),
        )
        newest = {(str(name), str(question)): str(answer) for name, question, answer in rows}
        return [(*question, answer) for question, answer in newest.items()]

    def release_answers(self, chat_id: str, answers: dict[str, NewClaim]) -> None:
        """Drop the claims ``claim_answers`` made for an answer the agent refused outright."""
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM question_answer_claims"
                " WHERE chat_id = ? AND question_key = ? AND answer_digest = ?",
                [(chat_id, key, claim.digest) for key, claim in answers.items()],
            )

            for operation in {claim.digest for claim in answers.values()}:
                if operation.startswith("board-answer:"):
                    self._conn.execute(
                        "UPDATE work_actions SET result=json_set(result, '$.phase', 'new')"
                        " WHERE action_id=? AND outcome IS NULL",
                        (operation,),
                    )

    def form_outcome(self, chat: str, keys: list[str]) -> str:
        """A waiting answer excludes a second press but is not yet a choice."""
        keys += [key.split(":")[1] for key in keys if key.startswith("v2:")]
        marks = ",".join("?" for _ in keys)
        rows = self._query_or_raise(
            "SELECT source,answer FROM question_answer_claims WHERE chat_id=?"
            f" AND question_key IN ({marks}) ORDER BY rowid",
            (chat, *keys),
        )
        if any(source == "pending_form" for source, _ in rows):
            return "An answer was submitted. Waiting for confirmation."
        return " ".join("Answered: " + answer for _, answer in rows)

    def pending_forms(self) -> list[str]:
        return [
            row[0]
            for row in self._query_or_raise(
                "SELECT DISTINCT answer_digest FROM question_answer_claims"
                " WHERE source='pending_form' AND answer_digest LIKE 'answer:%'"
            )
        ]

    def settle_form(self, press: str, delivered: bool) -> set[str]:
        """A missing send or an uncertain result must never come here."""
        change = (
            "UPDATE question_answer_claims SET source='owner_form'"
            if delivered
            else "DELETE FROM question_answer_claims"
        )
        with self._lock, self._conn:
            rows = self._conn.execute(
                change + " WHERE source='pending_form' AND answer_digest=? RETURNING question_key",
                (press,),
            )
            return {key for (key,) in rows}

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


def reserve_form(chat: str, press: str, claims: dict[str, NewClaim]):
    """Statements for Door.answer. A collision, including an old key, rolls back the send."""
    from .saving import Statement

    now = datetime.now(UTC).isoformat()
    return tuple(
        Statement(
            "INSERT INTO question_answer_claims"
            " (chat_id,question_key,answer_digest,answer,claimed_at,question,question_id,source)"
            " SELECT ?,?,?,?,?,?,?,'pending_form' WHERE NOT EXISTS"
            " (SELECT 1 FROM question_answer_claims WHERE chat_id=? AND question_key=?)",
            (
                chat,
                key,
                press,
                claim.answer,
                now,
                claim.question,
                claim.question_id,
                chat,
                key.split(":")[1] if key.startswith("v2:") else key,
            ),
            1,
        )
        for key, claim in claims.items()
    )
