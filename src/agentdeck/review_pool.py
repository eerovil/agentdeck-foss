"""Host-wide durable launch decisions in the control DB."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import (
    review_authority,
    review_history,
    review_limit,
    work_actions,
)
from .review_refs import ReviewBusy

log = logging.getLogger(__name__)

POLICY = "sol-astra-low-v1"
#: Starts the request id of an ask after no verdict; other ids are hex (#3453).
NO_VERDICT = "nv"
#: How many times one head may be reviewed again because its review ended with no verdict.
MAX_NO_VERDICT = 2
#: How long a package run's row is kept (#5553): long enough to compare weeks of reviews.
RUN_DAYS = 90
#: A package run's unit may outlive the run's own limit by this much, then systemd ends it.
RUN_SLACK_S = 60
#: How long a launching package row may have no unit before recovery calls it failed.
RUN_GRACE_S = 120
SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
#: A run's unit may start its call only this long before recovery could give it up: a later
#: one ends without a call, for another attempt may already run (#5749).
RUN_START_MARGIN_S = 30
#: A Claude pool (#5749): code reviews are the prepared call the owner chose by measurement,
#: a design review is a chat on the larger model at its own default effort.
CLAUDE_POLICY = "sonnet-high-opus-v1"
CLAUDE_DESIGN = "claude-opus-5-5"
DRAIN = "Review handoff pending. New reviews are queued."

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_pool(
 id INTEGER PRIMARY KEY CHECK(id=1), account TEXT, phase TEXT, boundary REAL,
 seed INTEGER, paused INTEGER, reading TEXT, since REAL, policy TEXT);
CREATE TABLE IF NOT EXISTS review_attempt(
 token TEXT PRIMARY KEY, target TEXT, head TEXT, generation TEXT, context TEXT,
 status TEXT, path TEXT DEFAULT '', root TEXT DEFAULT '', prompt TEXT DEFAULT '',
 choice TEXT DEFAULT '', boundary REAL, cost INTEGER DEFAULT 0, started REAL, stopped REAL,
 measured INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS review_target ON review_attempt(target,head,generation);
CREATE UNIQUE INDEX IF NOT EXISTS review_owned ON review_attempt(target,head)
 WHERE status IN ('waiting','prepared','dispatching','running','stopped');
CREATE TABLE IF NOT EXISTS review_retry(
 target TEXT, head TEXT, generation TEXT, note TEXT, parent_seq INTEGER,
 PRIMARY KEY(target,head));
CREATE TABLE IF NOT EXISTS review_alert(
 id TEXT PRIMARY KEY, reason TEXT, scope TEXT, sent INTEGER DEFAULT 0);
-- A problem that often clears by itself (#5624, review_trouble.py): told only once it has
-- lasted a while. state: open, sending (message holds the fixed id), sent. No row: no problem.
CREATE TABLE IF NOT EXISTS review_trouble(
 key TEXT PRIMARY KEY, since REAL, text TEXT, state TEXT DEFAULT 'open', message TEXT DEFAULT '');
-- processed: 0 pending, 1 complete, 2 obsolete, 3 recorded with Work delivery pending
CREATE TABLE IF NOT EXISTS review_answer(
 action TEXT PRIMARY KEY, token TEXT, command TEXT, at REAL, processed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS review_reply(
 token TEXT PRIMARY KEY, action_id TEXT UNIQUE, command TEXT);
CREATE TABLE IF NOT EXISTS review_transfer(
 source TEXT PRIMARY KEY, payload TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS review_revision(
 pull TEXT PRIMARY KEY, revision INTEGER, published INTEGER DEFAULT 0, recovered INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS review_creation(
 pull TEXT PRIMARY KEY, head TEXT, external TEXT, state TEXT, fingerprint TEXT);
CREATE TABLE IF NOT EXISTS review_merge(
 pull TEXT PRIMARY KEY, head TEXT, base TEXT, action TEXT);
-- One code review's route where the package switch is on (#5553 part 2), kept 90 days apart
-- from the ledger lines cleanup removes. state: chat (the package was not used, reason says
-- why), launching, result, delivered, failed, undelivered. Unknown usage stays NULL.
CREATE TABLE IF NOT EXISTS review_run(
 token TEXT PRIMARY KEY, target TEXT, head TEXT, route TEXT, state TEXT, reason TEXT DEFAULT '',
 unit TEXT DEFAULT '', started REAL, ended REAL, input INTEGER, cached INTEGER, output INTEGER,
 cost REAL, result TEXT DEFAULT '');
""" + "".join(
    f"""
CREATE TRIGGER IF NOT EXISTS review_dirty_{op} AFTER {op} ON review_events BEGIN
 INSERT INTO review_revision(pull,revision) VALUES({row}.pull,1)
 ON CONFLICT(pull) DO UPDATE SET revision=revision+1;
END;
"""
    for op, row in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
)


def missing_event(pull, head, note, request="", generation="", why=""):
    """The owner alert after ``MAX_NO_VERDICT + 1`` reviews of one head gave no verdict."""
    text = (
        f"The review of {pull} at {head} ended {MAX_NO_VERDICT + 1} times with no verdict"
        " the deck could take in."
        + (f" Reason: {why}." if why else "")
        + " Its last closing line:\n\n"
        + (note.strip() or "(none given)")
    )
    # The managed owner alert has its own receipt. It never tells the Work agent.
    data = {"told": False, "text": review_history.clip_findings(text), "closed": True}
    if request:
        data.update(request=request, again=generation)
    return review_history.missing_verdict_key(pull, head, request, generation), data


def alert(c, scope, reason):
    row = c.execute(
        "SELECT id FROM review_alert WHERE scope=? AND reason=?", (scope, reason)
    ).fetchone()
    if row:
        return row[0]
    ident = "review-" + uuid.uuid4().hex
    c.execute("INSERT INTO review_alert(id,scope,reason) VALUES(?,?,?)", (ident, scope, reason))
    return ident


def outstanding_start(c, token):
    if c.execute(
        """SELECT 1 FROM work_actions WHERE action_id=? AND work_id='' AND action=?
           AND settled_at IS NULL AND outcome IS NULL""",
        ("review-start:" + token, work_actions.NEW_CHAT),
    ).fetchone():
        return True
    alert(c, token, "Unmatched review start action. Check " + token)
    return False


def provider_of(account):
    """The provider whose accounts and models a pool named ``account`` uses."""
    return str(account).partition(":")[0]


def on_claude(account):
    return provider_of(account) == "claude_code"


def policy_of(account):
    return CLAUDE_POLICY if on_claude(account) else POLICY


def paired(review, reviewer=None):
    """Whether ``[review] reviewer`` and ``pool_account`` name the same provider."""
    from .agent_review import PROVIDERS

    provider, _, label = str(review.pool_account).partition(":")
    return bool(label.strip()) and provider == PROVIDERS.get(reviewer or review.reviewer)


class Admission:
    """Final Work checks shared by the managed pool and direct reviewer."""

    def __init__(self, path, work_pulls, publish=None):
        self.publish = publish
        self.path = path
        self.work_pulls = work_pulls

    @contextmanager
    def write(self):
        with closing(sqlite3.connect(self.path, timeout=2)) as c, c:
            c.row_factory = sqlite3.Row
            c.execute("BEGIN IMMEDIATE")
            yield c

    @contextmanager
    def read(self):
        """One moment of the store, for a look that changes nothing.

        Under WAL it waits on nobody and nobody waits on it. ``write`` holds the whole deck
        database's one write lock: the look at every review after a restart held it for 5 to
        10 s, and the web pages froze with it (#5629)."""
        with closing(sqlite3.connect(self.path, timeout=2)) as c:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA query_only = ON")
            c.execute("BEGIN")
            yield c

    work_pulls = None
    recipient = None

    def blocked(
        self, c, pull, work, expected=None, *, starting=False, retry=False, head="", generation=""
    ):
        # Runs in the write transaction after any network validation. A handoff
        # or membership change invalidates that validation.
        if work == "github_issue:" + pull:
            return generation.startswith("grant-")  # A standalone review has no owner action.
        refs = set(self.work_pulls(work)) if work and self.work_pulls else {pull}
        if expected is not None and refs != set(expected):
            return True
        if work and self.work_pulls and pull not in refs:
            return True
        since = review_limit.since(c, work) if work else 0
        target = review_limit.history(c, pull)
        own = review_limit.decision(target, since)
        # A final review's grant went with the old Work review (#5829): none starts now.
        if own.granted or generation.startswith("grant-"):
            return True
        landed = review_limit.landed(c, refs - {pull})
        for ref in (refs | {pull}) - landed:
            events = review_limit.history(c, ref)
            limit = review_limit.decision(events, since)
            if not starting and limit.granted:
                return True
            if (not starting or ref != pull) and limit.holds_merge:
                return True
            if limit.stopped or (starting and ref == pull and limit.needs_grant):
                return True
            if starting and ref == pull:
                if limit.reserved or (limit.pending and limit.defer and not retry):
                    return True
                if (
                    limit.count
                    and c.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='review_attempt'"
                    ).fetchone()
                    and review_limit.outstanding(c, pull)
                ):
                    return True
        return False

    def merged(self, pull):
        # Merge ends dispatch. Authenticated answers still have to reach their original Work.
        with self.write() as c:
            c.execute("DELETE FROM review_merge WHERE pull=?", (pull,))

    def reserve_direct(self, work, pull, head, again, now):
        with self.write() as c:
            retry = again.startswith(NO_VERDICT)
            if c.execute("SELECT 1 FROM review_merge WHERE pull=?", (pull,)).fetchone():
                return ""
            if self.blocked(c, pull, work, starting=True, retry=retry, head=head, generation=again):
                return ""
            rows = review_limit.history(c, pull)
            if any(e.kind == "dispatch" or e.key == f"asked:{pull}@{head}+{again}" for e in rows):
                return ""
            if retry:
                parent = next((e for e in reversed(rows) if e.kind == review_history.ASKED), None)
                if (
                    not parent
                    or parent.head != head
                    or review_history.standing_verdict(review_history.at_head(rows, head))
                ):
                    return ""
            token = uuid.uuid4().hex
            c.execute(
                "INSERT INTO review_events(pull,head,at,kind,key,data) "
                "VALUES(?,?,?,'dispatch',?,?)",
                (
                    pull,
                    head,
                    now,
                    "dispatch:" + token,
                    json.dumps(dict(request=token, again=again)),
                ),
            )
            return token

    def settle_direct(self, pull, token, key="", data=None):
        with self.write() as c:
            review_limit.settle(c, pull, token, key, data)
        if self.publish:
            self.publish()


class Pool(Admission):
    def __init__(self, path, account, *, initialize=True):
        self.path = path
        self.account = account
        if not initialize:
            return
        with self.write() as c:
            c.executescript(SCHEMA)
            c.execute(
                "INSERT OR IGNORE INTO review_pool(id,account,phase,since,policy) "
                "VALUES(1,?,'draining',?,?)",
                (account, time.time(), policy_of(account)),
            )

    def rows(self, sql, args=()):
        with closing(sqlite3.connect(self.path)) as c:
            c.row_factory = sqlite3.Row
            return list(c.execute(sql, args))

    def due(self, worker):
        assert worker in ("published", "recovered")
        return dict(self.rows(f"SELECT pull,revision FROM review_revision WHERE {worker}<revision"))

    def ack(self, worker, pull, revision):
        assert worker in ("published", "recovered")
        with self.write() as c:
            c.execute(
                f"UPDATE review_revision SET {worker}=revision WHERE pull=? AND revision=?",
                (pull, revision),
            )

    def get(self, token):
        return self.rows("SELECT * FROM review_attempt WHERE token=?", (token,))[0]

    def active(self, c):
        return bool(
            c.execute(
                "SELECT 1 FROM review_pool WHERE phase='active' AND account=? AND policy=?",
                (self.account, policy_of(self.account)),
            ).fetchone()
        )

    def ready(self):
        with closing(sqlite3.connect(self.path)) as c:
            return self.active(c)

    def adopt(self):
        """Take the configured account and rules into the pool's row, whatever its phase, once
        no review is starting or running under the old ones (#5749). Whether the row has them."""
        mine = (self.account, policy_of(self.account))
        with self.write() as c:
            row = c.execute("SELECT account,policy FROM review_pool").fetchone()
            if tuple(row) == mine:
                return True
            if c.execute(
                "SELECT 1 FROM review_attempt WHERE status IN ('prepared','dispatching','running')"
            ).fetchone():
                return False
            c.execute("UPDATE review_pool SET account=?,policy=?", mine)
            log.info("review pool moved from %s to %s", row["account"], self.account)
            return True

    def activate(self):
        """Under the cutover fence, including replay after a failed file rename."""
        with self.write() as c:
            c.execute(
                "UPDATE review_pool SET phase='active'"
                " WHERE phase='draining' AND account=? AND policy=?",
                (self.account, policy_of(self.account)),
            )
            if not self.active(c):
                raise ValueError("Pool identity or phase changed")

    def merged(self, pull):
        with self.write() as c:
            c.execute("DELETE FROM review_merge WHERE pull=?", (pull,))
            c.execute("DELETE FROM review_retry WHERE target=?", (pull,))
            c.execute("DELETE FROM review_events WHERE pull=? AND kind='diff_changed'", (pull,))
            c.execute(
                "UPDATE review_attempt SET status='cancelled' WHERE target=? AND status='waiting'",
                (pull,),
            )

    def suspend(self, pull):
        with self.write() as c:
            if not c.execute("SELECT 1 FROM review_attempt WHERE target=?", (pull,)).fetchone():
                return False
            c.execute(
                "DELETE FROM review_events WHERE pull=? AND kind=?", (pull, review_history.SEEN)
            )
            return True

    def save_answer(self, pull, token, action, command, *, plain=False):
        with self.write() as c:
            old = c.execute("SELECT * FROM review_answer WHERE action=?", (action,)).fetchone()
            row = c.execute(
                """SELECT * FROM review_attempt a WHERE target=? AND token=?
                AND status IN ('dispatching','running','stopped','retried','done','exhausted')
                AND NOT EXISTS (SELECT 1 FROM review_attempt b WHERE b.target=a.target
                AND b.head=a.head AND b.rowid>a.rowid AND b.status NOT IN
                ('waiting','prepared','refused','cancelled'))""",
                (pull, token),
            ).fetchone()
            if not row or (old and (old["command"], old["token"]) != (command, token)):
                return None
            if plain:
                return row if not old else None  # The comment ledger owns delivery.
            if not old:
                c.execute(
                    "INSERT INTO review_answer VALUES(?,?,?,?,0)",
                    (action, token, command, time.time()),
                )
            return row

    def changed(self, verdict, digest):
        pull, head = verdict.pull, verdict.head
        with self.write() as c:
            if review_history.standing_verdict(self.events(c, pull, head)) != verdict:
                return
            if (
                not self.pending_answer(c, pull, head)
                and not c.execute(
                    "SELECT 1 FROM review_retry WHERE target=? AND head=?", (pull, head)
                ).fetchone()
            ):
                self._replace_diff(c, pull, head, verdict.seq, digest)

    @staticmethod
    def _replace_diff(c, pull, head, seq, digest):
        row = c.execute(
            """SELECT * FROM review_attempt WHERE target=? AND head=?
            AND status IN ('waiting','prepared','dispatching')""",
            (pull, head),
        ).fetchone()
        if row and row["status"] != "waiting":
            return False
        claim = c.execute(
            "SELECT generation FROM review_retry WHERE target=? AND head=?", (pull, head)
        ).fetchone()
        if claim and claim[0].startswith("diff-") and claim[0].endswith("-" + digest):
            return True
        if row or claim:
            Pool.retire(c, pull, head, row["generation"] if row else claim[0])
        again = f"diff-{seq}-{digest}"
        c.execute(
            """INSERT INTO review_events(pull,head,at,kind,key,data)
            VALUES(?,?,?,'diff_changed',?, '{}')""",
            (pull, head, time.time(), again),
        )
        c.execute(
            "INSERT INTO review_retry VALUES(?,?,?,?,?)",
            (pull, head, again, "The base changed the reviewed diff.", seq),
        )

        if row:
            ctx = json.loads(row["context"])
            ctx["digest"] = digest
            if "observed" in ctx:
                Pool._observe(c, pull, ctx)
            Pool._waiting(c, pull, head, again, ctx)
        return True

    def obsolete_answer(self, row, digest):
        """Exchange the unprocessed-answer dispatch hold for a changed-diff claim."""
        pull, head = row["target"], row["head"]
        with self.write() as c:
            events = self.events(c, pull, head)
            ask = next((e for e in reversed(events) if e.kind == review_history.ASKED), None)
            if (
                not ask
                or ask.data.get("again", "") != row["generation"]
                or any(e.kind == "dispatch" for e in events)
            ):
                return
            if not self._replace_diff(c, pull, head, ask.seq, digest):
                return
            c.execute("UPDATE review_answer SET processed=2 WHERE token=?", (row["token"],))

    def request(self, target, head, generation, context):
        with self.write() as c:
            row = c.execute(
                """SELECT * FROM review_attempt WHERE target=? AND head=?
              AND (generation=? OR status IN
                  ('waiting','prepared','dispatching','running','stopped'))
              AND status NOT IN ('refused','cancelled')
              AND (status!='retried' OR target NOT LIKE 'design:%')
              ORDER BY (generation=?) DESC,rowid DESC LIMIT 1""",
                (target, head, generation, generation),
            ).fetchone()
            if context.get("checklist_scope"):
                # The pre-review checklist went with the old Work review (#5829).
                raise ReviewBusy("Registration changed before review")
            if (
                row
                and row["status"] == "waiting"
                and generation.startswith("grant-")
                and row["generation"] != generation
            ):
                if self.blocked(
                    c, target, context.get("work"), starting=True, head=head, generation=generation
                ):
                    raise ReviewBusy("The grant changed")
                self.retire(c, target, head, row["generation"])
                row = None
            if row:
                return row
            if not target.startswith("design:"):
                claim = c.execute(
                    "SELECT generation FROM review_retry WHERE target=? AND head=?", (target, head)
                ).fetchone()
                if (claim and generation != claim[0]) or (
                    not claim and generation.startswith((NO_VERDICT, "diff-"))
                ):
                    raise ReviewBusy("This generation does not own the review retry")
            return self._waiting(c, target, head, generation, context)

    @staticmethod
    def _waiting(c, target, head, generation, context):
        token = uuid.uuid4().hex
        c.execute(
            """INSERT INTO review_attempt(token,target,head,generation,context,status,started)
                   VALUES(?,?,?,?,?,'waiting',?)""",
            (token, target, head, generation, json.dumps(context), time.time()),
        )
        return c.execute("SELECT * FROM review_attempt WHERE token=?", (token,)).fetchone()

    def join(self, pull, head, work, note, boundary, *, redelivery=False):
        with self.write() as c:
            row = c.execute(
                """SELECT * FROM review_attempt WHERE target=? AND head=?
                AND status IN ('waiting','prepared')""",
                (pull, head),
            ).fetchone()
            if not row:
                return False
            ctx = json.loads(row["context"])
            if ctx.get("work") != work:
                return False
            if redelivery:
                return True
            if not ctx.get("asked"):
                ctx.update(boundary, asked=True)
            elif ctx.get("note") == note:
                return True
            ctx.pop("observed", None)
            ctx.update(note=note, revision=uuid.uuid4().hex)
            c.execute(
                "UPDATE review_attempt SET context=? WHERE token=?", (json.dumps(ctx), row["token"])
            )
            return True

    def waiting(self, *key):
        """The code reviews waiting to start, with the retries not yet made an attempt; only the
        one at ``key`` (target, head, generation) when given."""
        return self.rows(
            """SELECT * FROM (SELECT target,head,generation,token,context FROM review_attempt
            WHERE status='waiting' AND target NOT LIKE 'design:%'
            UNION ALL SELECT target,head,generation,NULL,json_object('asked',1,'note',note)
            FROM review_retry r WHERE NOT EXISTS (SELECT 1 FROM review_attempt a
            WHERE a.target=r.target AND a.head=r.head AND a.status IN
            ('waiting','prepared','dispatching')))"""
            + (" WHERE target=? AND head=? AND generation=?" if key else ""),
            key,
        )

    @staticmethod
    def projection(row):
        ctx = json.loads(row["context"])
        return dict(ctx, intent=row["token"], again=row["generation"])

    @staticmethod
    def satisfied(c, row):
        ctx = json.loads(row["context"])
        if "since" not in ctx:
            return False
        events = Pool.events(c, row["target"], row["head"])
        verdict = review_history.standing_verdict(e for e in events if e.kind != "diff_changed")
        return bool(
            verdict
            and (
                (
                    not ctx.get("asked")
                    and not row["generation"]
                    and review_authority.derived(verdict)
                )
                or (
                    review_history.passed(verdict)
                    and (verdict.at, verdict.seq) > (ctx["since"], ctx["seq"])
                )
            )
            and not (ctx.get("asked") and review_authority.derived(verdict))
            and (not verdict.data.get("digest") or ctx.get("digest") == verdict.data["digest"])
        )

    @staticmethod
    def revision(c, pull):
        row = c.execute("SELECT revision FROM review_revision WHERE pull=?", (pull,)).fetchone()
        return row[0] if row else 0

    @staticmethod
    def _observe(c, pull, ctx):
        events = review_authority.history(c, pull)
        before, _ = review_history.last_digest(events)
        standing = review_history.standing_verdict(review_history.at_head(events, before))
        if standing and standing.data.get("proof") == "copy":
            before = standing.data["carried_from"]
        before = review_history.waiting_on(events, before) or before
        marker = review_authority.latest(events, before, ("dispatch", review_history.ASKED))
        ctx.update(
            observed=Pool.revision(c, pull),
            candidate=before,
            candidate_ask=marker.key if marker else "",
        )
        return events

    def observe(self, row):
        """Fence the router's asynchronous reuse proof against later history and joins."""
        with self.write() as c:
            pull = row["target"]
            ctx = json.loads(row["context"])
            events = self._observe(c, pull, ctx)
            if not c.execute(
                "UPDATE review_attempt SET context=? WHERE token=? "
                "AND context=? AND status='waiting'",
                (json.dumps(ctx), row["token"], row["context"]),
            ).rowcount:
                return False
            return not any(e.kind == "dispatch" for e in events) and not review_authority.blocked(
                events, row["head"]
            )

    @staticmethod
    def stale(c, pull, ctx):
        return "observed" in ctx and (
            ctx["observed"] != Pool.revision(c, pull)
            or Pool.pending_answer(c, pull, ctx["candidate"], delivery=False)
        )

    def disposition(self, pull, head):
        """Read the request and its standing outcome in one snapshot."""
        with self.write() as c:
            row = c.execute(
                "SELECT * FROM review_attempt WHERE target=? AND head=? "
                "AND status!='refused' ORDER BY rowid DESC LIMIT 1",
                (pull, head),
            ).fetchone()
            ctx = self.projection(row) if row else {}
            verdict = review_history.standing_verdict(self.events(c, pull, head))
            if row and row["status"] in ("waiting", "prepared", "dispatching"):
                return ctx, "pending"
            if verdict:
                return ctx, "reviewed"
            return ctx, "asked" if row and row["status"] == "running" else ""

    def reconcile(self, token, digest, *, request=None):
        """Keep, satisfy, or atomically exchange this unlaunched input."""
        with self.write() as c:
            row = c.execute(
                "SELECT * FROM review_attempt WHERE token=? AND status='waiting'", (token,)
            ).fetchone()
            if not row:
                return False
            pull, head, again = row["target"], row["head"], row["generation"]
            pending = (
                self.unresolved_answer if again.startswith(NO_VERDICT) else self.pending_answer
            )
            if pending(c, pull, head):
                return False
            claim = c.execute(
                "SELECT * FROM review_retry WHERE target=? AND head=?", (pull, head)
            ).fetchone()
            if claim and claim["generation"] != again:
                return False
            ctx = json.loads(row["context"])
            if request and request.get("revision") != ctx.get("revision"):
                return False
            expected = ctx.get("digest")
            if claim and not again.startswith("diff-"):
                parent = c.execute(
                    "SELECT data FROM review_events WHERE pull=? AND head=? AND seq=?",
                    (pull, head, claim["parent_seq"]),
                ).fetchone()
                if not parent:
                    return False
                expected = json.loads(parent[0]).get("digest")
            elif claim:
                expected = again.split("-", 2)[2]
            if expected and not digest:
                return False
            changed = expected and digest != expected
            if digest:
                row = dict(row, context=json.dumps(dict(ctx, digest=digest)))
            satisfied = self.satisfied(c, row)
            if not changed and not satisfied:
                if self.stale(c, pull, ctx):
                    return False
                if digest and not ctx.get("digest"):
                    c.execute(
                        "UPDATE review_attempt SET context=json_set(context,'$.digest',?) "
                        "WHERE token=?",
                        (digest, token),
                    )
                return True
            if satisfied:
                verdict = review_history.standing_verdict(
                    e for e in self.events(c, pull, head) if e.kind != "diff_changed"
                )
                if not again and not ctx.get("asked") and review_authority.origin(verdict):
                    c.execute(
                        "UPDATE review_attempt SET context=json_set(context,'$.notice',?) "
                        "WHERE token=?",
                        (verdict.key, token),
                    )
                self.retire(c, pull, head, again)
            else:
                seq = claim["parent_seq"] if claim else token
                self._replace_diff(c, pull, head, seq, digest)
            return False

    @staticmethod
    def pending_answer(c, pull, head, *, delivery=True):
        return Pool.pending_answers(c, pull, head, delivery=delivery).fetchone()

    @staticmethod
    def pending_answers(c, pull, head, *, delivery=True):
        return c.execute(
            """SELECT processed, command FROM review_answer JOIN review_attempt USING(token)
                        WHERE target=? AND head=? AND (processed=0 OR (? AND processed=3))""",
            (pull, head, delivery),
        )

    @staticmethod
    def unresolved_answer(c, pull, head):
        """Unprocessed inputs and undelivered verdicts can still decide a stopped review."""
        from .poller_engine.intake import parse_verdicts

        return any(
            stage == 0 or parse_verdicts(command)
            for stage, command in Pool.pending_answers(c, pull, head)
        )

    def hold(self, scope, why):
        with self.write() as c:
            alert(c, scope, why)

    def authorized(self, token, issue, comment):
        return bool(
            self.rows(
                """SELECT 1 FROM review_attempt WHERE token=? AND target=? AND head=?
                    AND status IN ('dispatching','running','stopped')""",
                (token, "design:" + issue.lower(), "comment-" + comment),
            )
        )

    def reserve_reply(self, token, action, command, work_id):
        from .db import REVIEWER_COMMENT_ACTION

        with self.write() as c:
            prior = c.execute("SELECT * FROM review_reply WHERE token=?", (token,)).fetchone()
            if prior and prior["action_id"] == action and prior["command"] == command:
                return False
            if (
                prior
                or not c.execute(
                    """SELECT 1 FROM review_attempt WHERE token=?
                    AND status IN ('dispatching','running','stopped')""",
                    (token,),
                ).fetchone()
            ):
                raise ReviewBusy("This design attempt is settled or already has a reply")
            if not c.execute(
                """INSERT OR IGNORE INTO work_actions(action_id,work_id,action,reserved_at)
                    VALUES(?,?,?,?)""",
                (action, work_id, REVIEWER_COMMENT_ACTION, datetime.now(UTC).isoformat()),
            ).rowcount:
                raise ReviewBusy("Unrelated comment action")
            c.execute("INSERT INTO review_reply VALUES(?,?,?)", (token, action, command))
            return True

    def checkout(self, token, path, root):
        with self.write() as c:
            c.execute(
                "UPDATE review_attempt SET path=?,root=? WHERE token=? AND status='waiting'",
                (str(path), str(root), token),
            )

    def cleaned(self, token):
        with self.write() as c:
            c.execute(
                "UPDATE review_attempt SET path='',root='' WHERE token=? "
                "AND status NOT IN ('prepared','dispatching','running')",
                (token,),
            )

    def bind(self, token, choice, text, digest=""):
        with self.write() as c:
            if not c.execute(
                """UPDATE review_attempt SET choice=?,prompt=?,
                 context=CASE WHEN ?!=''
                              THEN json_set(context,'$.digest',?)
                              ELSE context END
                 WHERE token=? AND status='waiting' AND path!=''
                 AND json_extract(context,'$.revision') IS ?""",
                (
                    json.dumps(choice),
                    hashlib.sha256(text.encode()).hexdigest(),
                    digest,
                    digest,
                    token,
                    choice.get("revision"),
                ),
            ).rowcount:
                raise ReviewBusy("Review is already reserved")

    def reserve(self, token, choice, cwd, text):
        """The web can replay a prepared reservation, never a dispatch."""
        action = "review-start:" + token
        with self.write() as c:
            row = c.execute("SELECT * FROM review_attempt WHERE token=?", (token,)).fetchone()
            if (
                not row
                or row["path"] != str(cwd)
                or not row["choice"]
                or json.loads(row["choice"]) != choice
                or row["prompt"] != hashlib.sha256(text.encode()).hexdigest()
            ):
                return "mismatched review request"
            if row["status"] != "waiting":
                return row["status"]
            if not self.active(c):
                return DRAIN
            if not c.execute(
                """INSERT OR IGNORE INTO work_actions(action_id,work_id,action,reserved_at)
               VALUES(?,?,?,?)""",
                (action, "", work_actions.NEW_CHAT, datetime.now(UTC).isoformat()),
            ).rowcount:
                alert(c, token, "Unmatched review start action. Check " + token)
                return "orphan"
            c.execute(
                "UPDATE review_attempt SET status='prepared',started=? WHERE token=?",
                (time.time(), token),
            )
            return "prepared"

    @staticmethod
    def events(c, pull, head):
        return [e for e in review_authority.history(c, pull) if e.head == head]

    @staticmethod
    def saved_verdict(c, token, pull, head):
        from .poller_engine.intake import CommandKind, parse_verdicts
        from .review_text import _match_in, same_commit

        repository = pull.partition("#")[0].lower()
        for (command,) in c.execute(
            "SELECT command FROM review_answer WHERE token=? AND processed=1", (token,)
        ):
            items = parse_verdicts(command)
            if not items or len(items) != 1:
                continue
            item = items[0]
            if (
                item.kind == CommandKind.REVIEWED
                and same_commit(head, item.head)
                and (not item.owner or item.owner == repository.partition("/")[0])
                and (not item.targets or _match_in(repository, item.targets[0]) == pull.lower())
            ):
                return True
        return False

    @staticmethod
    def retry_state(c, pull, head, *, ignore_close=None):
        events = [
            e
            for e in Pool.events(c, pull, head)
            if not (e.kind == review_history.ESCALATED and e.key == ignore_close)
        ]
        asks = [e for e in events if e.kind == review_history.ASKED]
        last = review_authority.latest(events, head, (review_history.ASKED,))
        if (
            not last
            or last != max(asks, key=lambda e: (e.at, e.seq))
            or Pool.saved_verdict(c, last.data.get("request"), pull, head)
            or review_history.recovery_verdict(events)
            or review_authority.broken(events, head)
            or any(e.kind == "diff_changed" for e in events)
        ):
            return None, False
        return last, sum(bool(e.data.get("no_verdict")) for e in asks) >= MAX_NO_VERDICT

    def unanswered_stop(self, c, pull, head, token, generation):
        # The stop's own terminal event is not a reviewer answer.
        key = review_history.missing_verdict_key(pull, head, token, generation)
        last, _ = self.retry_state(c, pull, head, ignore_close=key)
        if (
            last
            and last.data.get("request") == token
            and last.data.get("again", "") == generation
            and not self.unresolved_answer(c, pull, head)
            and c.execute(
                "SELECT 1 FROM review_attempt WHERE target=? AND head=? AND token=? "
                "AND generation=? AND status IN ('retried','exhausted')",
                (pull, head, token, generation),
            ).fetchone()
        ):
            return last
        return None

    def claim_retry(self, pull, head, note, *, parent=None, legacy=False, stop=None):
        """Decide the stopped request and its follow-up in the same write as answer intake."""

        with self.write() as c:
            last, exhausted = self.retry_state(c, pull, head)
            if not last or (exhausted and not stop) or self.unresolved_answer(c, pull, head):
                return None
            claim = c.execute(
                "SELECT * FROM review_retry WHERE target=? AND head=?", (pull, head)
            ).fetchone()
            if claim:
                return claim["generation"] if last.seq == claim["parent_seq"] else None
            row = c.execute(
                """SELECT * FROM review_attempt WHERE target=? AND head=?
                    AND status NOT IN ('refused','cancelled') ORDER BY rowid DESC LIMIT 1""",
                (pull, head),
            ).fetchone()
            if row:
                if (
                    legacy
                    or row["status"] != "stopped"
                    or (parent and row["token"] != parent)
                    or last.data.get("request") != row["token"]
                    or any(e.kind == "dispatch" for e in self.events(c, pull, head))
                    or last.data.get("again", "") != row["generation"]
                ):
                    return None
                parent = row["token"]
                if stop:
                    current, closing = stop
                    why = failure(c, parent)
                    if why:
                        note = f"The previous review gave no verdict the deck could use: {why}."
                    if current != head:
                        data = dict(last.data, ended_without_verdict=True)
                        if current:
                            data["resume_head"] = current
                        c.execute(
                            "UPDATE review_events SET data=? WHERE seq=?",
                            (json.dumps(data), last.seq),
                        )
                    if exhausted:
                        generation = row["generation"]
                        key, data = missing_event(pull, head, closing, parent, generation, why)
                        data["owner_alert"] = alert(
                            c,
                            parent,
                            f"{pull} at {head} stopped without a verdict. "
                            + (f"Reason: {why}. " if why else "")
                            + "Retries exhausted.",
                        )
                        c.execute(
                            "INSERT INTO review_events(pull,head,at,kind,key,data) "
                            "VALUES(?,?,?,?,?,?)",
                            (
                                pull,
                                head,
                                time.time(),
                                review_history.ESCALATED,
                                key,
                                json.dumps(data),
                            ),
                        )
                        c.execute(
                            "UPDATE review_attempt SET status='exhausted' WHERE token=?", (parent,)
                        )
                        return None
                c.execute("UPDATE review_attempt SET status='retried' WHERE token=?", (parent,))
            elif parent:
                return None
            generation = NO_VERDICT + (parent or f"legacy-{last.seq}")
            c.execute(
                "INSERT INTO review_retry VALUES(?,?,?,?,?)",
                (pull, head, generation, note, last.seq),
            )
            return generation

    def cancel_retry(self, pull, head, generation):
        with self.write() as c:
            args = (pull, head, generation)
            if c.execute(
                """SELECT 1 FROM review_attempt WHERE target=? AND head=? AND generation=?
                        AND status IN ('prepared','dispatching')""",
                args,
            ).fetchone():
                return
            self.retire(c, *args)

    @staticmethod
    def retire(c, pull, head, generation):
        args = (pull, head, generation)
        c.execute("DELETE FROM review_retry WHERE target=? AND head=? AND generation=?", args)
        if generation.startswith("diff-"):
            c.execute(
                "DELETE FROM review_events WHERE kind='diff_changed' AND key=?", (generation,)
            )
            c.execute(
                """INSERT INTO review_events(pull,head,at,kind,key,data)
                    VALUES(?,?,?,'refresh',?, '{}')""",
                (pull, head, time.time(), "refresh:" + uuid.uuid4().hex),
            )
        c.execute(
            """UPDATE review_attempt SET status='cancelled' WHERE target=? AND head=?
                    AND generation=? AND status='waiting'""",
            args,
        )

    def dispatch(self, token, choice, unit=""):
        """Move a prepared attempt on. With ``unit`` (a package run, #5553) the same write
        also asks, runs and records the run row, so no `dispatching` row waits for a chat."""
        with self.write() as c:
            now = time.time()
            row = c.execute(
                """SELECT * FROM review_attempt
              WHERE token=? AND choice=? AND status='prepared'""",
                (token, json.dumps(choice)),
            ).fetchone()
            if not row or not outstanding_start(c, token) or not self.active(c):
                return False
            pull, head, again = row["target"], row["head"], row["generation"]
            if not pull.startswith("design:"):
                if c.execute("SELECT 1 FROM review_merge WHERE pull=?", (pull,)).fetchone():
                    return False
                events = review_authority.history(c, pull)
                if any(e.kind == "dispatch" for e in events) or review_authority.blocked(
                    events, head
                ):
                    return False
                ctx = json.loads(row["context"])
                # Automatic intents persisted before upgrade have asked=False
                # but no scope. They must return through preparation.
                automatic = not again or again.startswith("diff-")
                group = choice.get("group")
                if (
                    not group
                    and not ctx.get("asked")
                    and automatic
                    and ctx.get("checklist_required") is not False
                    and "checklist_scope" not in ctx
                ):
                    # A chat-less check names the pull itself as its Work. It
                    # needs no checklist unless a Work has since taken it over.
                    if ctx.get("asked") is False and ctx.get("work") != "github_issue:" + pull:
                        return False
                    repo, _, number = pull.partition("#")
                    if c.execute(
                        "SELECT 1 FROM session_pull_requests "
                        "WHERE lower(repository)=? AND number=?",
                        (repo, number),
                    ).fetchone():
                        return False
                # A checklist or a Work's membership went with the old Work review (#5829).
                if ("checklist_scope" in ctx and not ctx.get("asked")) or choice.get("membership"):
                    return False
                if not group and self.blocked(
                    c,
                    pull,
                    ctx.get("work"),
                    starting=True,
                    retry=again.startswith(NO_VERDICT),
                    head=head,
                    generation=again,
                ):
                    return False
                pending = (
                    self.unresolved_answer if again.startswith(NO_VERDICT) else self.pending_answer
                )
                if not again and not ctx.get("asked"):
                    resume_stop = ctx.get("resume_stop")
                    origin = review_history.waiting_on(events, head)
                    stop = next(
                        (
                            e
                            for e in reversed(events)
                            if e.kind == review_history.ASKED
                            and e.data.get("resume_head") == head
                            and (e.seq == resume_stop if resume_stop else e.head == origin)
                        ),
                        None,
                    )
                    if resume_stop and not stop:
                        return False
                    if stop and not self.unanswered_stop(
                        c, pull, stop.head, stop.data["request"], stop.data.get("again", "")
                    ):
                        return False
                if (
                    choice.get("revision") != ctx.get("revision")
                    or self.stale(c, pull, ctx)
                    or self.satisfied(c, row)
                    or pending(c, pull, head)
                ):
                    return False
                if (
                    again.startswith("diff-")
                    and not c.execute(
                        "SELECT 1 FROM review_retry WHERE target=? AND head=? AND generation=?",
                        (pull, head, again),
                    ).fetchone()
                ):
                    return False
                if again.startswith(NO_VERDICT):
                    # The head's single claim includes this slot until confirmation.
                    last, exhausted = self.retry_state(c, pull, head)
                    if (
                        not last
                        or exhausted
                        or not c.execute(
                            """SELECT 1 FROM review_retry
                        WHERE target=? AND head=? AND generation=? AND parent_seq=?""",
                            (pull, head, again, last.seq),
                        ).fetchone()
                    ):
                        return False
                if group:
                    return False  # A joint Work review went with the old Work review (#5829).
                c.execute(
                    """INSERT INTO review_events(pull,head,at,kind,key,data)
                  VALUES (?,?,?,'dispatch',?,?)""",
                    (
                        pull,
                        head,
                        now,
                        "dispatch:" + token,
                        json.dumps(dict(request=token, again=again)),
                    ),
                )
            c.execute("UPDATE review_attempt SET status='dispatching' WHERE token=?", (token,))
            if unit:
                self._accepted(c, row, "package review started")
                c.execute("DELETE FROM review_run WHERE started<?", (now - RUN_DAYS * 86400,))
                c.execute(
                    """INSERT OR REPLACE INTO review_run(token,target,head,route,state,unit,started)
                    VALUES(?,?,?,'package','launching',?,?)""",
                    (token, pull, head, unit, now),
                )
            return True

    @staticmethod
    def refresh(c, row):
        c.execute(
            """INSERT OR IGNORE INTO review_events(pull,head,at,kind,key,data)
            VALUES(?,?,?,'refresh',?, '{}')""",
            (row["target"], row["head"], time.time(), "refresh:" + row["token"]),
        )

    @staticmethod
    def asked(c, row):
        pull, head, again = row["target"], row["head"], row["generation"]
        if pull.startswith("design:"):
            return
        context = json.loads(row["context"])
        data = dict(
            again=again,
            note=context.get("note", ""),
            digest=context.get("digest", ""),
            uncertain=False,
            no_verdict=again.startswith(NO_VERDICT),
        )
        # Promote in place: a verdict may already follow the dispatch at the same timestamp.
        if review_limit.settle(c, pull, row["token"], f"asked:{pull}@{head}+{again}", data):
            Pool.refresh(c, row)
            c.execute("DELETE FROM review_events WHERE kind='diff_changed' AND key=?", (again,))
        c.execute(
            "DELETE FROM review_retry WHERE target=? AND head=? AND generation=?",
            (pull, head, again),
        )

    def settle(self, token, accepted, why="", *, expected="dispatching", choice=None):
        with self.write() as c:
            row = c.execute("SELECT * FROM review_attempt WHERE token=?", (token,)).fetchone()
            if (
                not row
                or row["status"] != expected
                or (expected == "prepared" and not outstanding_start(c, token))
                or (choice and json.loads(row["choice"]) != choice)
            ):
                return False
            if accepted:
                self._accepted(c, row, why)
                return True
            if review_limit.settle(c, row["target"], token):
                self.refresh(c, row)
            c.execute("UPDATE review_attempt SET status='refused' WHERE token=?", (token,))
            ctx = json.loads(row["context"])
            if "since" in ctx or row["target"].startswith("design:"):
                self._waiting(c, row["target"], row["head"], row["generation"], ctx)
            c.execute(
                """UPDATE work_actions SET settled_at=?,outcome='failed',result=?
                WHERE action_id=?""",
                (datetime.now(UTC).isoformat(), why, "review-start:" + token),
            )
            return True

    def _accepted(self, c, row, why):
        self.asked(c, row)
        c.execute("UPDATE review_attempt SET status='running' WHERE token=?", (row["token"],))
        c.execute(
            "UPDATE work_actions SET settled_at=?,outcome='done',result=? WHERE action_id=?",
            (datetime.now(UTC).isoformat(), why, "review-start:" + row["token"]),
        )

    # --- package runs (#5553 part 2) ---

    def run(self, token):
        rows = self.rows("SELECT * FROM review_run WHERE token=?", (token,))
        return rows[0] if rows else None

    def run_ended(self, token, state, reason="", report=None):
        """A package run's unit ended: ``result`` keeps its report for delivery; ``failed``
        also stops the attempt, so the no-verdict path retries it as a package."""
        report = report or {}
        usage = report.get("usage") if isinstance(report.get("usage"), dict) else {}

        def number(key):
            value = usage.get(key)
            return value if isinstance(value, int) else None

        with self.write() as c:
            if not c.execute(
                """UPDATE review_run SET state=?,reason=?,ended=?,input=?,cached=?,output=?,
                cost=?,result=? WHERE token=? AND state='launching'""",
                (
                    state,
                    reason,
                    time.time(),
                    number("input_tokens"),
                    number("cached_input_tokens"),
                    number("output_tokens"),
                    report.get("cost_usd_estimate") if usage else None,
                    json.dumps(report) if state == "result" else "",
                    token,
                ),
            ).rowcount:
                return False
            if state == "failed":
                self._stop(c, token)
            return True

    def run_delivered(self, token):
        with self.write() as c:
            c.execute(
                "UPDATE review_run SET state='delivered' WHERE token=? AND state='result'",
                (token,),
            )
            self._stop(c, token)

    def run_undelivered(self, token, why):
        """A part was refused for good: the attempt ends with no retry, and the owner is told
        what it found, so nothing is reviewed again or posted twice."""
        with self.write() as c:
            row = c.execute("SELECT * FROM review_run WHERE token=?", (token,)).fetchone()
            if not row or row["state"] != "result":
                return
            c.execute(
                "UPDATE review_run SET state='undelivered',reason=? WHERE token=?", (why, token)
            )
            c.execute(
                "UPDATE review_attempt SET status='exhausted',stopped=? WHERE token=? "
                "AND status='running'",
                (time.time(), token),
            )
            report = json.loads(row["result"] or "{}")
            alert(
                c,
                token,
                f"Package review of {row['target']} at {row['head']} was not delivered: {why}. "
                f"Its verdict was {report.get('verdict') or 'unknown'}; findings: "
                f"{report.get('findings') or 'none'}",
            )

    def _stop(self, c, token):
        row = c.execute("SELECT * FROM review_attempt WHERE token=?", (token,)).fetchone()
        if row and row["status"] in ("running", "dispatching"):
            self.asked(c, row)
            c.execute(
                "UPDATE review_attempt SET status='stopped',stopped=? WHERE token=?",
                (time.time(), token),
            )

    def previous_round(self, target, head):
        """The earlier head's round a re-review may build on (#5553 design note 6), as
        ``(head, findings)``, or None: the newest settled attempt at another head, whose own
        answers hold one ``changes-needed`` or ``minor`` verdict that still stands there and
        the whole findings text. Anything less reviews the whole change."""
        from .poller_engine.intake import CommandKind, parse_verdicts

        rows = self.rows(
            """SELECT * FROM review_attempt WHERE target=? AND head!=?
            AND status NOT IN ('waiting','refused','cancelled') ORDER BY rowid DESC LIMIT 1""",
            (target, head),
        )
        if not rows or rows[0]["status"] != "done":
            return None
        # A round asked again on its own head reviews it whole (#5553 design 7708820886
        # item 5), as does one after a round that could not see it all: cut code or issue
        # text, or missing evidence, is checked again from the start.
        if self.rows(
            "SELECT 1 FROM review_attempt WHERE target=? AND head=? AND status='done'",
            (target, head),
        ):
            return None
        earlier = rows[0]
        partial = json.loads(earlier["choice"] or "{}")
        if partial.get("cut") or partial.get("condense") or partial.get("evidence") == "missing":
            return None
        answers = self.rows(
            "SELECT * FROM review_answer WHERE token=? AND processed=1", (earlier["token"],)
        )
        verdicts = [(a, parse_verdicts(a["command"])) for a in answers]
        verdicts = [(a, v[0]) for a, v in verdicts if v]
        # A findings answer's first line is its heading; a round counts only with a body
        # under it, so an incremental review always has the earlier findings to check.
        findings = [
            a["command"].partition("\n")[2].strip()
            for a in answers
            if a["command"].lower().startswith("/claude review of")
        ]
        if (
            len(verdicts) != 1
            or len(findings) != 1
            or not findings[0]
            or verdicts[0][1].kind != CommandKind.REVIEWED
            or verdicts[0][1].verdict not in ("changes-needed", "minor")
        ):
            return None
        with self.write() as c:
            standing = review_history.standing_verdict(self.events(c, target, earlier["head"]))
        key = f"request:{verdicts[0][0]['action']}:{target}"
        if not standing or not (standing.key == key or standing.key.startswith(key + ":")):
            return None
        return earlier["head"], findings[0]

    def stopped(self, token):
        with self.write() as c:
            self._stop(c, token)

    def plan(self, config, target, head, generation, context, *, intent=""):
        row = self.get(intent) if intent else self.request(target, head, generation, context)
        if intent and (
            not row
            or (row["target"], row["head"], row["generation"], row["status"])
            != (target, head, generation, "waiting")
        ):
            raise ReviewBusy("Review request superseded")
        spent = row["status"] in ("running", "done") or (
            not target.startswith("design:")
            and row["status"] in ("stopped", "retried", "exhausted")
        )
        if spent and generation == row["generation"]:
            if not target.startswith("design:") and not self.rows(
                "SELECT 1 FROM review_events WHERE key=? AND kind=?",
                (f"asked:{target}@{head}+{generation}", review_history.ASKED),
            ):
                why = f"Missing review history for {target} at {head}. Reconcile before retrying."
                if row["status"] != "stopped":  # recovery still works on a stopped one
                    self.hold(row["token"], why)
                raise ReviewBusy(why)
            return row["token"], None
        if row["status"] != "waiting" or row["generation"] != generation:
            raise ReviewBusy(f"{target} review is {row['status']}")
        with self.write() as c:
            active = self.active(c)
            if not active:
                alert(c, "handoff", DRAIN)
        if not active:
            raise ReviewBusy(DRAIN)
        choice = choose(config, target)
        if not choice:
            model = model_for(target, config.review.pool_account)
            why = without_account(config, target)
            raise ReviewBusy(f"{target} is waiting for an eligible {model} account: {why}")
        ctx = json.loads(row["context"])
        if ctx.get("revision"):
            choice = dict(choice, revision=ctx["revision"])
        return row["token"], dict(choice, preparation=uuid.uuid4().hex)


def model_for(target, account=""):
    """The model that reviews ``target`` in the pool ``account`` names."""
    from .review_package import CLAUDE_MODEL

    design = target.startswith("design:")
    if on_claude(account):
        return CLAUDE_DESIGN if design else CLAUDE_MODEL
    return ASTRA if design else SOL


def _asked_of(config, target):
    """The repository whose accounts may review ``target``, and the account for one no project
    gives an account: a code review runs on the pool's own (#5601); a design review there
    still waits, for it is a chat."""
    design = target.startswith("design:")
    repo = target.removeprefix("design:").partition("#")[0]
    return repo, "" if design else config.review.pool_account


def choose(config, target):
    from .agent_review import astra_choice
    from .review_package import CLAUDE_EFFORT

    pool = config.review.pool_account
    choice = astra_choice(config, *_asked_of(config, target))
    if choice:
        if on_claude(pool):
            choice = dict(choice, effort=None if target.startswith("design:") else CLAUDE_EFFORT)
        return dict(
            choice,
            model=model_for(target, pool),
            managed=target,
            pool=pool,
            policy=policy_of(pool),
        )
    return None


def without_account(config, target):
    """Why ``choose`` finds ``target`` no account, for the person."""
    from .agent_review import no_account_reason

    return no_account_reason(config, *_asked_of(config, target))


def matches(config, choice):
    return choose(config, choice["managed"]) == {
        k: v for k, v in choice.items() if k not in _PACKAGE_KEYS
    }


#: What a package route adds to a choice; the account and model choice is the rest.
_PACKAGE_KEYS = (
    "group",
    "membership",
    "preparation",
    "revision",
    "route",
    "record",
    "evidence",
    "missing",
    "cut",
    "condense",
    "failed",
)


async def current(config, row):
    from . import agent_review, review_refs

    target = row["target"]
    repo, _, number = target.removeprefix("design:").partition("#")
    if target.startswith("design:") or json.loads(row["choice"] or "{}").get("group"):
        return False  # Design and joint Work reviews went with the old Work review (#5829).
    facts = await agent_review.read_pull(repo, int(number)) or {}
    if (
        facts.get("state") != "OPEN"
        or facts.get("isDraft") is not False
        or facts.get("headRefOid") != row["head"]
    ):
        return False
    digest, _ = await review_refs.target_digest(repo, int(number), row["head"])
    return bool(digest and digest == json.loads(row["context"]).get("digest"))


async def launch(app, cwd, text, token, choice, start):
    """Only this web process can cross the dispatch boundary."""
    config = app.state.config
    account = config.review.pool_account
    if not account or not paired(config.review) or choice.get("pool") != account:
        return False, "Review policy mismatch"
    from .review_cutover import active

    if not active(config.chat_board):
        return False, DRAIN
    pool = Pool(app.state.control_db.path, account, initialize=False)
    status = pool.reserve(token, choice, cwd, text)
    if status != "prepared":
        return status in ("running", "dispatching", "stopped", "done"), status
    row = pool.get(token)
    if json.loads(row["choice"] or "{}") != choice:
        return False, "Superseded preparation"
    if (
        choice.get("managed") != row["target"]
        or not await current(config, row)
        or not matches(config, choice)
    ):
        why = "Review target or account changed before dispatch"
        pool.settle(token, False, why, expected="prepared", choice=choice)
        return False, why
    package = choice.get("route") == "package"
    if not package and not row["target"].startswith("design:"):
        # The last gate before a chat (#5601): a code review is one prepared call or nothing.
        why = "A code review runs only as a prepared package, never as a chat"
        pool.settle(token, False, why, expected="prepared", choice=choice)
        return False, why
    unit = package_unit(token) if package else ""
    if not pool.dispatch(token, choice, unit):
        pool.settle(token, False, "Dispatch no longer eligible", expected="prepared", choice=choice)
        return pool.get(token)["status"] in (
            "dispatching",
            "running",
            "stopped",
            "done",
        ), "Concurrent launch"
    if package:
        # Committed as running before the unit exists: a crash here leaves a row naming its
        # unit, which recovery reads, and never a second launch (systemd refuses the name).
        import asyncio

        if choice.get("failed"):
            # The package could not be built: a failed run with no unit, which the
            # no-verdict path retries as a package (#5553 design 7708820886 item 3).
            pool.run_ended(token, "failed", "the package was not built: " + choice["failed"])
            return True, "package review failed before it ran"
        latest = pool.run(token)["started"] + RUN_GRACE_S - RUN_START_MARGIN_S
        if not await asyncio.to_thread(start_package, config, row, choice, latest):
            pool.run_ended(token, "failed", "the package run's unit did not start")
        return True, "package review started"

    try:
        accepted, why = await start(config.review.reviewer, Path(cwd), text, token, astra=choice)
    except ReviewBusy as exc:
        return False, str(exc)
    pool.settle(token, accepted, why)
    return accepted, why


def package_unit(token):
    return "agentdeck-review-package-" + token


def package_files(config, token):
    """The package the pool built for ``token`` and the run's result, beside the ledger."""
    folder = Path(config.review.ledger_path).parent / "review-package"
    return folder / f"{token}.txt", folder / f"{token}.json"


def start_package(config, row, choice, latest=None):
    """Run ``agentdeck review-package`` on the built package in its own user unit, so a web
    restart or deploy never ends it; its hard limit sits just above the run's own. Started
    after ``latest`` it makes no call."""
    import sys

    from .review_package import TIMEOUT_S
    from .user_units import launch_detached

    text, result = package_files(config, row["token"])
    accounts = {a.key: a for a in config.build_accounts()}
    account = accounts.get(choice.get("account"))
    if account is None or not text.is_file():
        return False
    work = json.loads(row["context"]).get("work", "")
    issue = work.removeprefix("github_issue:")
    owned = work.startswith("github_issue:") and issue.lower() != row["target"].lower()
    argv = [
        sys.executable,
        "-m",
        "agentdeck",
        "review-package",
        "--package-file",
        str(text),
        "--result-file",
        str(result),
        "--claude-home" if on_claude(choice["account"]) else "--codex-home",
        str(account.root),
        "--model",
        choice.get("model") or SOL,
        "--effort",
        choice.get("effort") or "low",
        *(["--issue", issue] if owned else []),
        *(["--not-after", str(latest)] if latest else []),
    ]
    # The user manager's own PATH may not hold `codex` or `claude`; the deck's does.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    return launch_detached(
        argv, package_unit(row["token"]), env=env, limit_s=TIMEOUT_S + RUN_SLACK_S
    )


#: How much of a failed run's reason a message repeats.
REASON_CHARS = 300
_OWNING = {
    "waiting": "queued",
    "prepared": "starting",
    "dispatching": "starting",
    "running": "last recorded running",
    "stopped": "stopped with recovery unresolved",
}
_CHECK = " Check the Work’s pull request once and report unresolved delivery to the person."


def valid_head(head):
    return isinstance(head, str) and bool(re.fullmatch("[0-9a-f]{40}", head))


def failure(c, token):
    """Why the package run of ``token`` gave no usable verdict, on one short line for the next
    reviewer, the waiting chat and the owner (#5768); "" when nothing recorded says."""
    row = c.execute(
        "SELECT reason FROM review_run WHERE token=? AND state='failed'", (token,)
    ).fetchone()
    why = " ".join(((row[0] if row else "") or "").split()).rstrip(".")
    return why if len(why) <= REASON_CHARS else why[: REASON_CHARS - 1] + "…"
