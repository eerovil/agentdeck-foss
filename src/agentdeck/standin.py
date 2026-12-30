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
CREATE TABLE IF NOT EXISTS standin_switch (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), generation INTEGER NOT NULL,
    enabled INTEGER NOT NULL, session TEXT NOT NULL, account TEXT NOT NULL, started INTEGER NOT NULL
);
INSERT OR IGNORE INTO standin_switch SELECT 1,0,0,'','',0
 WHERE NOT EXISTS (SELECT 1 FROM sqlite_master WHERE name='standin_turns');
CREATE TABLE IF NOT EXISTS standin_auto (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO standin_auto VALUES(1,0);
CREATE TABLE IF NOT EXISTS standin_limit (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), hours REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS standin_turns (
    id TEXT PRIMARY KEY, generation INTEGER NOT NULL, work_id TEXT NOT NULL,
    chat TEXT NOT NULL, leg TEXT NOT NULL, snapshot TEXT NOT NULL, questions TEXT NOT NULL,
    created TEXT NOT NULL, advice TEXT, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS standin_targets (
    chat TEXT NOT NULL, question_key TEXT NOT NULL, turn TEXT NOT NULL,
    PRIMARY KEY(chat,question_key)
);
CREATE TABLE IF NOT EXISTS standin_seen (
    chat TEXT, question_key TEXT, PRIMARY KEY(chat,question_key)
);
CREATE TABLE IF NOT EXISTS standin_sends (
    operation TEXT PRIMARY KEY, turn TEXT NOT NULL, previous TEXT NOT NULL UNIQUE,
    sent TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL
);
"""


class Changed(sqlite3.IntegrityError):
    """Refuse an obsolete form without starting another operation."""


@dataclass(frozen=True)
class Switch:
    generation: int
    enabled: int
    session: str
    account: str
    started: int


@dataclass(frozen=True)
class Target:
    work_id: str
    chat: str
    leg: str
    snapshot: str
    keys: tuple[str, ...]
    questions: list


#: How the operation of the stand-in that is a helper starts (#6595). It needs no switch here:
#: a helper that is off starts no looks.
HELPER = "wc-standin:auto:helper:"
#: ``question_advice.work_id`` of a question it left to the owner; ``why`` is its reason.
LEFT = "standin-left"

#: One send of a whole box: its operation, and ``<operation>#1`` onward for the box's other
#: suggestions. Takes the operation twice.
SEND = "(operation=? OR operation GLOB ?||'#*')"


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


def automatic_revision(c):
    row = c.execute("SELECT revision FROM standin_auto WHERE singleton=1").fetchone()
    if not row or type(row[0]) is not int or row[0] < 0:
        raise Changed("Automatic replies unavailable.")
    return row[0]


def check_claim(c, operation, chat, keys):
    row = c.execute(
        "SELECT s.payload,t.chat,t.work_id FROM standin_sends s JOIN standin_turns t ON"
        " t.id=s.turn JOIN work_actions a ON a.action_id=s.operation AND a.work_id=t.work_id"
        " AND a.action='wc_standin'"
        " JOIN standin_switch w ON (w.enabled=1 AND w.generation=t.generation) OR ? WHERE"
        " s.operation=? AND s.status='Sending'",
        (operation.startswith(HELPER), operation),
    ).fetchone()
    if not row or row[1] != chat or not available(c, chat, keys):
        raise Changed("The switch or question changed.")
    payload = json.loads(row[0])
    if (
        not eligible(c, row[2], payload.get("asked_at"))
        or c.execute(
            "SELECT 1 FROM work_lifecycle WHERE work_id=? AND event='completed' AND seq>?",
            (row[2], payload.get("lifecycle", 0)),
        ).fetchone()
    ):
        raise Changed("The Work finished after this suggestion.")
    if operation.startswith("wc-standin:auto:") and not operation.startswith(HELPER):
        revision = automatic_revision(c)
        if not revision % 2 or revision != payload.get("automatic"):
            raise Changed("Automatic replies switched off.")
    if c.execute(
        "SELECT 1 FROM work_actions a JOIN work_actions m ON m.work_id=a.work_id"
        " AND m.action='question-mirror' AND json_extract(m.result,'$.id')="
        " json_extract(a.result,'$.data.id') JOIN json_each(m.result,'$.box.questions') q"
        " WHERE a.action='board-answer' AND a.outcome IS NULL AND a.work_id=?"
        " AND json_extract(m.result,'$.chat')=? AND json_extract(q.value,'$.id') IN"
        " (SELECT json_extract(item.value,'$.id') FROM standin_turns t"
        f" JOIN standin_sends s ON t.id=s.turn JOIN json_each(t.questions) item WHERE {SEND})",
        (row[2], chat, operation, operation),
    ).fetchone():
        raise Changed("An answer is already waiting on the issue.")
    expected = {
        r[0]
        for r in c.execute(
            "SELECT question_key FROM standin_targets WHERE turn IN (SELECT turn FROM"
            f" standin_sends WHERE {SEND})",
            (operation, operation),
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

    def switch(self):
        rows = self.db._query_or_raise(
            "SELECT generation,enabled,session,account,started FROM standin_switch"
        )
        if len(rows) != 1:
            raise Changed("Stand-in status unavailable.")
        s = Switch(*rows[0])
        if (
            s.enabled not in (0, 1)
            or s.started not in (0, 1)
            or s.generation < 0
            or s.enabled != s.generation % 2
            or (s.generation and not (s.session and s.account))
        ):
            raise Changed("Stand-in status unavailable.")
        return s

    def automatic(self):
        with self.db._reading() as c:
            return automatic_revision(c)

    def limit(self):
        """Token pressure, in hours, below which it sends large answers and asks for second
        versions (#6496). Even weekly use until the owner picks another."""
        rows = self.db._query_or_raise("SELECT hours FROM standin_limit")
        return rows[0][0] if rows else 0.0

    def set_limit(self, hours):
        with self.write() as c:
            c.execute("INSERT OR REPLACE INTO standin_limit VALUES(1,?)", (hours,))

    def toggle_auto(self, generation, revision):
        with self.write() as c:
            s = self.switch()
            if not s.enabled or s.generation != generation or revision != automatic_revision(c):
                raise Changed("Check both switches.")
            c.execute("UPDATE standin_auto SET revision=revision+1")

    def toggle(self, generation, account):
        with self.write() as c:
            s = self.switch()
            if s.generation != generation or not (s.account or account):
                raise Changed("Check the switch and Claude account.")
            c.execute("UPDATE standin_auto SET revision=revision+1 WHERE revision%2=1")
            c.execute(
                "UPDATE standin_switch SET generation=generation+1,enabled=1-enabled"
                ",session=?,account=?",
                (s.session or str(uuid4()), s.account or account),
            )
            c.execute(
                "UPDATE standin_turns SET status='Expired' WHERE status IN ('Preparing'"
                ",'Suggested')"
            )

    def reserve(self, s, t, asked_at=0.0):
        with self.write() as c:
            if (
                not s.enabled
                or self.switch() != s
                or not eligible(c, t.work_id, asked_at)
                or not available(c, t.chat, t.keys)
            ):
                return None
            if any(
                c.execute(
                    "SELECT 1 FROM standin_targets WHERE chat=? AND question_key=?", (t.chat, k)
                ).fetchone()
                for k in t.keys
            ):
                return None
            turn = uuid4().hex
            c.execute(
                "INSERT INTO standin_turns VALUES(?,?,?,?,?,?,?,?,NULL,'Preparing')",
                (
                    turn,
                    s.generation,
                    t.work_id,
                    t.chat,
                    t.leg,
                    t.snapshot,
                    json.dumps(t.questions),
                    now(),
                ),
            )
            c.executemany(
                "INSERT INTO standin_targets VALUES(?,?,?)", [(t.chat, k, turn) for k in t.keys]
            )

            return turn

    def initialized(self, session):
        with self.write() as c:
            c.execute("UPDATE standin_switch SET started=1 WHERE session=?", (session,))

    def finish(self, turn, t, advice, asked_at=0.0):
        with self.write() as c:
            if not available(c, t.chat, t.keys) or not eligible(c, t.work_id, asked_at):
                advice = None
            c.execute(
                "UPDATE standin_turns SET advice=?,status=? WHERE id=? AND status='Preparing'",
                (json.dumps(advice), "Suggested" if advice else "Unavailable", turn),
            )

    def turns(self):
        rows = self.db._query_or_raise(
            "SELECT id,generation,work_id,chat,leg,snapshot,questions,created,advice,status"
            " FROM standin_turns ORDER BY rowid DESC"
        )
        keys = {}
        for turn, key in self.db._query_or_raise(
            "SELECT turn,question_key FROM standin_targets ORDER BY rowid"
        ):
            keys.setdefault(turn, []).append(key)
        sends = {}
        for op, turn, sent, payload, status in self.db._query_or_raise(
            "SELECT operation,turn,sent,payload,status FROM standin_sends ORDER BY rowid"
        ):
            sends.setdefault(turn, []).append(
                dict(operation=op, time=sent, payload=json.loads(payload), status=status)
            )
        for turn, g, w, chat, leg, snap, questions, created, advice, status in rows:
            yield dict(
                id=turn,
                generation=g,
                # A question sent again belongs to the newer turn, so an older one may have none.
                target=Target(
                    w, chat, leg, snap, tuple(keys.get(turn, ())), json.loads(questions)
                ),
                created=created,
                advice=json.loads(advice or "null"),
                status=status,
                sends=sends.get(turn, []),
            )

    def feedback(self):
        return [
            json.loads(p)
            for (p,) in self.db._query_or_raise(
                "SELECT payload FROM standin_sends WHERE status IN ('Accepted','Queued') AND"
                " json_extract(payload,'$.feedback') IS NOT NULL ORDER BY rowid DESC LIMIT 20"
            )
        ]

    def begin(self, row, previous, payload, rest=()):
        """Install the hold before the provider can see anything, serialized with mark_sent.

        ``rest`` holds the ``(row, payload)`` of the box's other suggestions, which go in the
        same send: all are reserved here or none is."""
        t = row["target"]
        with self.write() as c:
            s = self.switch()
            current = eligible(c, t.work_id, payload.get("asked_at"))
            if (
                not current
                or (previous == row["id"] and current[0] != payload.get("lifecycle"))
                or merge_sent(c, t.work_id)
            ):
                raise Changed("Publication started or the Work is closed.")
            if previous == row["id"]:
                for one in (row, *(r for r, _ in rest)):
                    if (
                        not s.enabled
                        or s.generation != one["generation"]
                        or not available(c, t.chat, one["target"].keys)
                        or not c.execute(
                            "UPDATE standin_turns SET status=? WHERE id=? AND status='Suggested'",
                            ("Automatic" if "automatic" in payload else "Approved", one["id"]),
                        ).rowcount
                    ):
                        raise Changed("This suggestion is no longer available.")
            elif not c.execute(
                "SELECT 1 FROM standin_sends WHERE operation=? AND turn=? AND status IN"
                " ('Accepted','Queued','Refused') AND EXISTS (SELECT 1 FROM standin_sends prior"
                " WHERE prior.turn=standin_sends.turn AND prior.status IN ('Accepted','Queued'))",
                (previous, row["id"]),
            ).fetchone():
                raise Changed("Check delivery before correcting.")
            if c.execute("SELECT 1 FROM standin_sends WHERE previous=?", (previous,)).fetchone():
                raise Changed("Already submitted.")
            auto = payload.get("automatic")
            if auto is not None and (auto != automatic_revision(c) or not auto % 2):
                raise Changed("Check automatic replies.")
            op = ("wc-standin:auto:" if auto is not None else "wc-standin:") + uuid4().hex
            stamp = now()
            c.executemany(
                "INSERT INTO standin_sends VALUES(?,?,?,?,?,'Sending')",
                [
                    (op, row["id"], previous, stamp, json.dumps(payload)),
                    *(
                        (f"{op}#{n}", r["id"], r["id"], stamp, json.dumps(p))
                        for n, (r, p) in enumerate(rest, 1)
                    ),
                ],
            )
            c.execute(
                "INSERT INTO work_actions(action_id,work_id,action,reserved_at,result)"
                " VALUES(?,?,'wc_standin',?,?)",
                (
                    op,
                    t.work_id,
                    stamp,
                    json.dumps(
                        {
                            "phase": "new" if previous == row["id"] else "sent",
                            **({"big": True} if payload.get("big") else {}),
                        }
                    ),
                ),
            )
            return op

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
                "INSERT INTO standin_turns VALUES(?,(SELECT generation FROM standin_switch)"
                ",?,?,?,?,?,?,?,'Automatic')",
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
                f"UPDATE standin_sends SET status=? WHERE {SEND}"
                " AND (status='Sending' OR (status='Pending' AND ?!='Pending'))",
                (status, op, op, status),
            ).rowcount or status in ("Pending", "Uncertain"):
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


def suggestions(db, chat, leg, box):
    from dataclasses import replace

    if box.kind != "question" or box.decisions or any(q.secret for q in box.questions):
        return
    snapshots = (
        {digest(replace(box, questions=(q,), id=q.id, asked_at=0)) for q in box.questions}
        if box.dismissible
        else {digest(box)}
    )
    for snapshot, questions, advice in db._query_or_raise(
        "SELECT snapshot,questions,advice FROM standin_turns JOIN standin_switch USING(generation)"
        " WHERE enabled=1 AND status='Suggested' AND chat=? AND leg=?",
        (chat, leg),
    ):
        if snapshot in snapshots:
            for q, a in zip(json.loads(questions), json.loads(advice), strict=True):
                yield q["id"], a
