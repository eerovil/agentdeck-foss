"""Stand-in Work replies. Reservations survive both restarts and claim cleanup."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS standin_turns (
    id TEXT PRIMARY KEY, generation INTEGER NOT NULL, work_id TEXT NOT NULL,
    chat TEXT NOT NULL, leg TEXT NOT NULL, snapshot TEXT NOT NULL, questions TEXT NOT NULL,
    created TEXT NOT NULL, advice TEXT, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS standin_targets (
    chat TEXT NOT NULL, question_key TEXT NOT NULL, turn TEXT NOT NULL,
    PRIMARY KEY(chat,question_key)
);
CREATE TABLE IF NOT EXISTS standin_sends (
    operation TEXT PRIMARY KEY, turn TEXT NOT NULL, previous TEXT NOT NULL UNIQUE,
    sent TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL
);
"""


class Changed(sqlite3.IntegrityError):
    """Refuse an obsolete answer without starting another operation."""


@dataclass(frozen=True)
class Target:
    work_id: str
    chat: str
    leg: str
    snapshot: str
    keys: tuple[str, ...]
    questions: list


#: How its operations start (#6595). Older ones are of the stand-in it replaced (#6997).
HELPER = "wc-standin:auto:helper:"
#: ``question_advice.work_id`` of a question it left to the owner; ``why`` is its reason.
LEFT = "standin-left"


def digest(box):
    return hashlib.sha256(json.dumps(asdict(box), sort_keys=True).encode()).hexdigest()


def now():
    return datetime.now(UTC).isoformat()


def eligible(c, work, asked_at=0.0):
    """A completed Work can still receive a new box, never a pre-completion reply."""
    row = c.execute(
        "SELECT seq,event,at FROM work_lifecycle WHERE work_id=? ORDER BY seq DESC LIMIT 1", (work,)
    ).fetchone()
    if row and row[1] in ("started", "reopened"):
        return row
    if row and row[1] == "completed" and asked_at and math.isfinite(asked_at):
        if asked_at > max(0, datetime.fromisoformat(row[2]).timestamp()):
            return row
    return None


def available(c, chat, keys):
    for key in keys:
        if c.execute(
            "SELECT 1 FROM question_advice WHERE chat_id=? AND question_key=?"
            " UNION ALL SELECT 1 FROM question_answer_claims WHERE chat_id=? AND question_key"
            " IN (?,?)",
            (chat, key, chat, key, key.split(":")[1]),
        ).fetchone():
            return False
    return True


def merge_sent(c, work):
    return c.execute(
        "SELECT 1 FROM work_actions WHERE work_id=? AND action='wc_merge' AND"
        " outcome IS NULL AND json_extract(result,'$.phase')='sent'",
        (work,),
    ).fetchone()


def check_claim(c, operation, chat, keys):
    row = c.execute(
        "SELECT s.payload,t.chat,t.work_id FROM standin_sends s JOIN standin_turns t ON"
        " t.id=s.turn JOIN work_actions a ON a.action_id=s.operation AND a.work_id=t.work_id"
        " AND a.action='wc_standin' WHERE s.operation=? AND s.status='Sending'",
        (operation,),
    ).fetchone()
    if not row or row[1] != chat or not available(c, chat, keys):
        raise Changed("The question changed.")
    payload = json.loads(row[0])
    if (
        not eligible(c, row[2], payload.get("asked_at"))
        or c.execute(
            "SELECT 1 FROM work_lifecycle WHERE work_id=? AND event='completed' AND seq>?",
            (row[2], payload.get("lifecycle", 0)),
        ).fetchone()
    ):
        raise Changed("The Work finished after this answer.")
    if c.execute(
        "SELECT 1 FROM work_actions a JOIN work_actions m ON m.work_id=a.work_id"
        " AND m.action='question-mirror' AND json_extract(m.result,'$.id')="
        " json_extract(a.result,'$.data.id') JOIN json_each(m.result,'$.box.questions') q"
        " WHERE a.action='board-answer' AND a.outcome IS NULL AND a.work_id=?"
        " AND json_extract(m.result,'$.chat')=? AND json_extract(q.value,'$.id') IN"
        " (SELECT json_extract(item.value,'$.id') FROM standin_turns t"
        " JOIN standin_sends s ON t.id=s.turn JOIN json_each(t.questions) item"
        " WHERE s.operation=?)",
        (row[2], chat, operation),
    ).fetchone():
        raise Changed("An answer is already waiting on the issue.")
    expected = {
        r[0]
        for r in c.execute(
            "SELECT question_key FROM standin_targets WHERE turn IN (SELECT turn FROM"
            " standin_sends WHERE operation=?)",
            (operation,),
        )
    }
    if set(keys) != expected:
        raise Changed("These questions changed.")


class Journal:
    def __init__(self, db):
        self.db = db

    @contextmanager
    def write(self):
        with self.db._lock, self.db._conn as c:
            c.execute("BEGIN IMMEDIATE")
            yield c

    def answer(self, t, payload):
        """Reserve the helper's answer to the whole box ``t`` before anything is sent, with its
        hold on the merge (#6595). A question whose last send was refused may be sent again."""
        marks = ",".join("?" * len(t.keys))
        with self.write() as c:
            current = eligible(c, t.work_id, payload["asked_at"])
            if not current or not available(c, t.chat, t.keys):
                raise Changed("The question is answered or left, or its Work has finished.")
            if merge_sent(c, t.work_id):
                raise Changed("The Work is being merged.")
            if c.execute(
                "SELECT 1 FROM standin_targets g JOIN standin_sends s ON s.turn=g.turn"
                f" WHERE g.chat=? AND g.question_key IN ({marks}) AND s.status!='Refused'",
                (t.chat, *t.keys),
            ).fetchone():
                raise Changed("An answer was already sent. It is not sent again.")
            turn, op, stamp = uuid4().hex, HELPER + uuid4().hex, now()
            advice = [dict(reply=text, reason=payload["why"]) for text in payload["text"]]
            c.execute(
                "INSERT INTO standin_turns VALUES(?,0,?,?,?,?,?,?,?,'Automatic')",
                (turn, t.work_id, t.chat, t.leg, t.snapshot, json.dumps(t.questions), stamp)
                + (json.dumps(advice),),
            )
            c.executemany(
                "INSERT OR REPLACE INTO standin_targets VALUES(?,?,?)",
                [(t.chat, key, turn) for key in t.keys],
            )
            c.execute(
                "INSERT INTO standin_sends VALUES(?,?,?,?,?,'Sending')",
                (op, turn, turn, stamp, json.dumps(dict(payload, lifecycle=current[0]))),
            )
            c.execute(
                "INSERT INTO work_actions(action_id,work_id,action,reserved_at,result)"
                " VALUES(?,?,'wc_standin',?,?)",
                (op, t.work_id, stamp, json.dumps({"phase": "new", "big": payload["big"]})),
            )
            return op

    def settle(self, op, status):
        with self.write() as c:
            if not c.execute(
                "UPDATE standin_sends SET status=? WHERE operation=? AND status='Sending'",
                (status, op),
            ).rowcount:
                return
            c.execute(
                "UPDATE work_actions SET outcome=?,settled_at=?,result=json_set(result"
                ",'$.ready_floor',"
                "(SELECT COALESCE(MAX(seq),0) FROM work_ready WHERE"
                " work_id=work_actions.work_id)) WHERE action_id=?",
                ("failed" if status == "Refused" else "done", now(), op),
            )


def holds(config, work_id):
    """Only explicit opt-out by the issue repository removes stand-in holds."""
    from .work import WorkRef

    work = WorkRef.from_work_id(work_id)
    return not any(
        not repo.standin_hold and work and repo.repository.lower() == work.repository.lower()
        for repo in config.repositories
    )


def big_choice(db, work_id, config):
    """Whether the owner still has a big choice or a comparison here to release."""
    return holds(config, work_id) and bool(
        db._query_or_raise(
            "SELECT 1 FROM work_actions WHERE work_id=? AND action='wc_standin'"
            " AND outcome IS NOT 'failed' AND json_extract(result,'$.big')",
            (work_id,),
        )
    )
