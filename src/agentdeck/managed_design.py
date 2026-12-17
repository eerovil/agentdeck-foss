"""Read the pool's design claims even after the reviewer leaves the ledger (#5485)."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import design_review as dr

EXHAUSTED = "Design review retries exhausted. Check the deck's review alert."
RECOVERING = (
    "The reviewer stopped. The deck is checking for a late verdict and will retry if needed."
    " Wait for its message. Do not request another review or start coding."
)
ACTIVE = {"waiting", "prepared", "dispatching", "running", "stopped"}


@dataclass(frozen=True)
class Attempt:
    token: str
    status: str
    started: float
    stopped: float | None

    def answer(self):
        if self.status == "done":
            raise dr.Refused("Completed design review has no recorded verdict", 503, dr.UNREAD)
        if self.status == "exhausted":
            return {"state": "exhausted", "next": EXHAUSTED}
        if self.status == "stopped":
            return {"state": "recovering", "next": RECOVERING}
        if self.status == "waiting":
            return {"state": dr.QUEUED, "queued": True, "next": dr._NEXT[dr.QUEUED]}
        return {"state": dr.REVIEWING, "next": dr._NEXT[dr.REVIEWING]}


def path(app):
    review = getattr(getattr(app.state, "config", None), "review", None)
    if getattr(review, "pool_account", ""):
        return getattr(getattr(app.state, "control_db", None), "path", "")
    return None


def read(database, issue=None):
    """One snapshot. Retain terminal evidence that still blocks a new pool request."""
    if database is None:
        return {}
    sql = """SELECT target, head, token, status, started, stopped FROM review_attempt
             WHERE target LIKE 'design:%'"""
    if issue:
        sql += " AND target=?"
    result = {}
    try:
        uri = Path(database).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            args = ("design:" + issue.lower(),) if issue else ()
            for target, head, token, status, started, stopped in db.execute(sql, args):
                if status in ("refused", "cancelled", "retried"):
                    continue
                comment = head.removeprefix("comment-")
                if not (
                    head == "comment-" + comment
                    and comment.isdecimal()
                    and token
                    and status in ACTIVE | {"done", "exhausted"}
                ):
                    raise ValueError("invalid design attempt")
                datetime.fromtimestamp(started, UTC)
                if status == "stopped":
                    datetime.fromtimestamp(stopped, UTC)
                rows = result.setdefault(target[7:].lower(), {})
                if status in ACTIVE or comment not in rows:
                    rows[comment] = Attempt(token, status, started, stopped)
    except (sqlite3.Error, OSError, TypeError, AttributeError, ValueError, OverflowError) as exc:
        raise dr.Refused("Cannot read managed design reviews", 503, dr.UNREAD) from exc
    return result


def latest(rows, verdicts, queued, starts, newest=""):
    """Match only the newest locally known design. Never promote an older wait."""
    if not isinstance(verdicts, dict):
        raise ValueError("invalid design verdicts")
    known = set(rows) | set(verdicts)
    if queued:
        known.add(queued.get("astra_comment") or queued.get("comment") or "")
    known.add(newest)
    known.update(str(line.get("head") or "").removeprefix("comment-") for line in starts)
    return max((n for n in known if n), key=int, default="")


def receipt(database, issue, number):
    """Only a pool-bound command with a completed posting receipt counts."""
    sql = """SELECT r.command FROM review_attempt a JOIN review_reply r USING(token)
             JOIN work_actions w ON w.action_id=r.action_id
             WHERE a.target=? AND a.head=? AND w.outcome='done'"""
    try:
        uri = Path(database).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            row = db.execute(sql, ("design:" + issue.lower(), "comment-" + number)).fetchone()
            return row[0] if row else ""
    except (sqlite3.Error, OSError) as exc:
        raise dr.Refused("Cannot read design receipts", 503, dr.UNREAD) from exc
