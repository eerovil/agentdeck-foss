"""The Work Controller's own rows in the deck database (#5822).

One connection, opened by the services process alone. Every state change that must not
happen twice runs in one short ``BEGIN IMMEDIATE`` transaction with no network call inside:
the reservation of an attempt, the phase flip just before a send, the completion. Attempts
live in the existing ``work_actions`` table (a sent, unsettled row may have landed and is never
repeated, but for a review ``take_back_lost`` proves never ran); their ``result`` column holds a
JSON object with the attempt's ``phase``, what it was for and, for a review, its verdict and
findings (#5842).

Besides the deck's ``works`` row of each Work (its id comes from its issue), the tables are
defined in ``schema.py``:

- ``work_lifecycle``: started and completed, in order. A completion's seq names the close it
  owes (``policy.close_intent``).
- ``work_pull_links``: add and remove events per pull request. A pull request is active while
  its newest event is ``add``; the Work's membership seq is its newest event's.
- ``work_ready``: each Ready the agent reported, with the heads and targets it was checked
  against. Only the newest counts.
- ``work_shown``: what the screens last showed of each Work, kept for the next process (#6076).
  Never read to decide anything.
- ``work_claims``: who runs a pass now; the lock lives here, never in a process's memory, so
  two processes are safe (#5838).
"""

from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from ..chats import ChatReads
from ..core.door import never_started
from ..db import StartChoice, ensure_deck_schema
from ..sqlite_open import OPEN_LOCK_WAIT_S, sync_by_journal_mode, use_wal
from . import policy as p


def new_token(attempt: str) -> str:
    """A review attempt's one-time session token: its id and a secret (#5838)."""
    return f"{attempt}.{secrets.token_hex(16)}"


class Refused(Exception):
    """A command the stored facts do not allow; ``str`` is the reason shown to the caller."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _load(text: str | None) -> dict:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class WorkStore:
    def __init__(self, path: Path | str) -> None:
        # The deck's default names its file under ``~`` (#2199): unexpanded, it is a folder
        # named ``~`` in the working directory, a second database nobody else reads.
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=OPEN_LOCK_WAIT_S,
            check_same_thread=False,
            isolation_level=None,
        )
        use_wal(self._conn)
        # The deck's one schema, with its ordered migrations: never a copy of its own.
        ensure_deck_schema(self._conn)
        self._conn.execute(f"PRAGMA busy_timeout = {int(OPEN_LOCK_WAIT_S * 1000)}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self, *, durable: bool = False) -> Iterator[sqlite3.Connection]:
        """One write transaction. A power cut may lose the last ones (#6614), except a
        ``durable`` one: its commit waits for the disk, and saves every commit before it too.

        Only the writes that stop a second agent from starting are durable. Two agents would
        work in one checkout, and nothing outside the deck stops the second. The rest is safe
        to lose: the next pass works it out again, GitHub refuses a repeated merge, branch
        update or pull request, and a repeated message is what the owner accepted on #4894.
        """
        with self._lock:
            if durable:
                self._conn.execute("PRAGMA synchronous = FULL")
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    yield self._conn
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise
                self._conn.execute("COMMIT")
            finally:
                if durable:
                    sync_by_journal_mode(self._conn)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # --- Works and lifecycle ---------------------------------------------------------------

    def ensure_work(self, issue: str) -> str:
        """The Work of ``owner/repo#n``: its id is its issue's, so it never moves."""
        work_id = p.work_id_of(issue)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO works(work_id, source_kind, source_key, created_at)"
                " VALUES (?, 'github_issue', ?, ?)",
                (work_id, p.issue_of(work_id), _now()),
            )
        return work_id

    def active_works(self) -> list[str]:
        """Every Work the Controller acted for; one not acted for yet comes from intake."""
        rows = self._rows(
            "SELECT work_id FROM work_lifecycle UNION"
            " SELECT work_id FROM work_actions WHERE substr(action_id, 1, 3) = 'wc-'"
        )
        return sorted(str(r[0]) for r in rows)

    def completed_works(self) -> set[str]:
        """Every Work whose last event is its completion: over until it is reopened."""
        rows = self._rows(
            "SELECT work_id FROM work_lifecycle WHERE event = 'completed' AND seq IN"
            " (SELECT MAX(seq) FROM work_lifecycle GROUP BY work_id)"
        )
        return {str(r[0]) for r in rows}

    def unsent_starts(self) -> set[str]:
        """Every Work with an agent's or a reviewer's start recorded and not sent yet."""
        rows = self._rows(
            "SELECT work_id, result FROM work_actions WHERE outcome IS NULL"
            " AND (substr(action_id, 1, 9) = 'wc-start:'"
            " OR substr(action_id, 1, 10) = 'wc-review:')"
        )
        return {str(w) for w, result in rows if _load(result).get("phase") == "new"}

    def keep_shown(self, work_id: str, decision: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO work_shown(work_id, decision) VALUES (?, ?)",
                (work_id, json.dumps(decision)),
            )

    def kept_shown(self) -> dict[str, dict]:
        """What the screens last showed of every Work the Controller acted for (#6076). The
        first scan comes by every unfinished one; a finished one stays as it was (#6368)."""
        acted = set(self.active_works())
        rows = self._rows("SELECT work_id, decision FROM work_shown")
        return {str(w): _load(text) for w, text in rows if w in acted}

    def held_by(self, issue: str) -> list[str]:
        """Every Work whose last kept decision waits for ``issue`` to close (#6578). Read from
        the rows: after a restart memory holds no Work the Controller has not acted for yet."""
        rows = self._rows(
            "SELECT DISTINCT work_id FROM work_shown, json_each(decision, '$.blockers') AS b"
            " WHERE json_extract(b.value, '$.cause') = ?"
            " AND json_extract(b.value, '$.subject') = ? ORDER BY work_id",
            (p.BLOCKED_BY, issue.lower()),
        )
        return [str(r[0]) for r in rows]

    def lifecycle(self, work_id: str) -> tuple[p.LifecycleEvent, ...]:
        return tuple(
            p.LifecycleEvent(int(seq), str(event), _load(detail))
            for seq, event, detail in self._rows(
                "SELECT seq, event, detail FROM work_lifecycle WHERE work_id = ? ORDER BY seq",
                (work_id,),
            )
        )

    def work_of_session(self, session_key: str, chat_id: str = "") -> str | None:
        """The newest of ``works_of_session``, for what only looks; a report asks for all."""
        return next(iter(self.works_of_session(session_key, chat_id)), None)

    def works_of_session(self, session_key: str, chat_id: str = "") -> tuple[str, ...]:
        """The Works, newest first, whose main chat ``session_key`` is or continued as
        ``chat_id`` (a restart continues a chat under a new session key). A leg of the same
        chat counts too, its alias followed: a usage move continues the chat on another
        account before ``note_chat`` may have named it, and it must keep the Work (#5827)."""
        with self._lock:
            legs = {session_key, *ChatReads(self._conn).sessions_beside(session_key)}
        found = []
        for work_id, detail in self._rows(
            "SELECT work_id, detail FROM work_lifecycle WHERE event = 'started' ORDER BY seq DESC"
        ):
            data = _load(detail)
            if data.get("session_key") in legs or (chat_id and data.get("chat_id") == chat_id):
                found.append(str(work_id))
        return tuple(dict.fromkeys(found))

    def record_started(self, work_id: str, attempt: str, session_key: str, chat: str = "") -> bool:
        with self._tx() as c:
            if c.execute(
                "SELECT 1 FROM work_lifecycle WHERE work_id = ? AND event = 'started'",
                (work_id,),
            ).fetchone():
                return False
            detail = {"session_key": session_key, "attempt": attempt, "chat_id": chat}
            _lifecycle(c, work_id, "started", detail)
            _settle(c, attempt, "done", {"session_key": session_key})
        return True

    def note_chat(self, work_id: str, chat: str) -> bool:
        """Fill in the started chat's id once the runtime reports it, so a Continue under a new
        session key still finds the Work (helps the agent). Set once, never changed."""
        with self._tx() as c:
            row = c.execute(
                "SELECT seq, detail FROM work_lifecycle WHERE work_id = ? AND event = 'started'",
                (work_id,),
            ).fetchone()
            if row is None or not chat or _load(row[1]).get("chat_id"):
                return False
            detail = {**_load(row[1]), "chat_id": chat}
            c.execute(
                "UPDATE work_lifecycle SET detail = ? WHERE seq = ?", (json.dumps(detail), row[0])
            )
        return True

    def reopen(self, work_id: str, completed_seq: int, membership_seq: int) -> bool:
        """Continue a completed Work whose issue was reopened, if that completion is still the
        newest event. ``membership_seq`` is the completion's: only a pull request joined after
        it lets the Work complete again."""
        with self._tx() as c:
            last = c.execute(
                "SELECT seq, event FROM work_lifecycle WHERE work_id = ? ORDER BY seq DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            if last is None or (int(last[0]), last[1]) != (completed_seq, "completed"):
                return False
            detail = {"completed_seq": completed_seq, "membership_seq": membership_seq}
            _lifecycle(c, work_id, "reopened", detail)
        return True

    def complete(
        self,
        work_id: str,
        membership_seq: int,
        merges: Mapping[str, str],
        epic: str = "",
        issue_closed: bool = False,
    ) -> bool:
        """Record the completion, and with it the close it owes, if nothing moved meanwhile.
        ``issue_closed``: the issue was closed already, so none is owed (#6109).
        ``epic`` is the issue's parent read at completion: its chat is told once (#5910)."""
        with self._tx() as c:
            last = c.execute(
                "SELECT event FROM work_lifecycle WHERE work_id = ? ORDER BY seq DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            if last is None or last[0] == "completed" or _membership(c, work_id) != membership_seq:
                return False
            detail = {"merges": dict(merges), "membership_seq": membership_seq, "epic": epic}
            if issue_closed:
                detail["issue_closed"] = True
            _lifecycle(c, work_id, "completed", detail)
        return True

    # --- pull requests -------------------------------------------------------------------

    def links(self, work_id: str) -> tuple[tuple[p.Link, ...], int]:
        with self._lock:
            active = _active(self._conn, work_id)
            membership = _membership(self._conn, work_id)
        return tuple(p.Link(pull, target) for pull, target in active.items()), membership

    def work_of_pull(self, pull: str) -> str | None:
        rows = self._rows(
            "SELECT work_id, event FROM work_pull_links WHERE pull = ? ORDER BY seq DESC LIMIT 1",
            (pull,),
        )
        return str(rows[0][0]) if rows and rows[0][1] == "add" else None

    def add_pull(
        self, work_id: str, pull: str, target: str, by_chat: str, check: Callable[[], str]
    ) -> None:
        """Associate a pull request. Refuses one active in another Work and whatever ``check``
        (read in the same transaction) names. A Work may hold several, in any repository (§5)."""
        with self._tx() as c:
            why = check()
            if why:
                raise Refused(why)
            _add_link(c, work_id, pull, target, by_chat)

    def link_created(self, work_id: str, pull: str, target: str, by_chat: str, attempt: str) -> str:
        """Link a created pull request and settle its create ``done``, together. A link the
        Work refuses still settles the create with the number, so it is never posted again;
        the reason comes back (empty: linked). A create settled meanwhile links nothing."""
        with self._tx() as c:
            row = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (attempt,)
            ).fetchone()
            if row is None or row[0] is not None:
                done = _load(row[1]).get("pull") if row else None
                return "" if done == pull else "the create was settled meanwhile"
            why = ""
            c.execute("SAVEPOINT link")
            try:
                _add_link(c, work_id, pull, target, by_chat)
            except Refused as exc:
                c.execute("ROLLBACK TO link")
                why = str(exc)
            c.execute("RELEASE link")
            _settle(c, attempt, "done", {"pull": pull, **({"conflict": why} if why else {})})
            return why

    def remove_pull(self, work_id: str, pull: str, by_chat: str) -> None:
        with self._tx() as c:
            target = _active(c, work_id).get(pull)
            if target is None:
                raise Refused(f"{pull} is not in this Work")
            for (result,) in c.execute(
                "SELECT result FROM work_actions WHERE substr(action_id, 1, ?) = ?"
                " AND outcome IS NULL",
                (len(p.merge_prefix(pull)), p.merge_prefix(pull)),
            ).fetchall():
                if _load(result).get("phase") == "sent":
                    raise Refused(f"a merge of {pull} may have happened; it stays until checked")
            _link_event(c, work_id, pull, target, "remove", by_chat)

    def creates_in_flight(self, work_id: str) -> list[str]:
        """The Work's pull-request creates not settled yet."""
        return [
            str(r[0])
            for r in self._rows(
                "SELECT action_id FROM work_actions WHERE work_id = ? AND outcome IS NULL"
                " AND substr(action_id, 1, 6) = 'wc-pr:'",
                (work_id,),
            )
        ]

    def creates(self, work_id: str) -> int:
        return len(
            self._rows(
                "SELECT 1 FROM work_actions WHERE work_id = ?"
                " AND substr(action_id, 1, 6) = 'wc-pr:'",
                (work_id,),
            )
        )

    # --- Ready and reviews ---------------------------------------------------------------

    def store_ready(
        self,
        work_id: str,
        chat: str,
        pulls: Mapping[str, tuple[str, str]],
        membership_seq: int,
        considered: frozenset[str],
        attestation: str,
        *,
        previous: int,
        bases: Mapping[str, str] | None = None,
        carry_press: bool = False,
        standin_hold: bool = True,
    ) -> None:
        """Store one Ready; the latest one counts, so a repeated Ready is harmless (#5838). A
        membership that moved since it was checked is refused."""
        with self._tx() as c:
            if _membership(c, work_id) != membership_seq:
                raise Refused("the Work's pull requests changed meanwhile; send it again")
            latest = c.execute(
                "SELECT coalesce(max(seq), 0) FROM work_ready WHERE work_id = ?", (work_id,)
            ).fetchone()[0]
            if latest != previous:
                raise Refused("another Ready arrived meanwhile; check the heads and send it again")
            # Keep the original head and branch positions for older readers and the timeline.
            recorded = {k: [*v, (bases or {}).get(k, "")] for k, v in pulls.items()}
            cursor = c.execute(
                "INSERT INTO work_ready(work_id, chat, pulls, membership_seq, considered,"
                " attestation, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    work_id,
                    chat,
                    json.dumps(recorded, sort_keys=True),
                    membership_seq,
                    json.dumps(sorted(considered)),
                    attestation,
                    _now(),
                ),
            )

            if carry_press:
                _carry_press(c, work_id, previous, int(cursor.lastrowid), standin_hold)

    def ready(self, work_id: str) -> p.Ready | None:
        rows = self._rows(
            "SELECT seq, chat, pulls, membership_seq, considered, at FROM work_ready"
            " WHERE work_id = ? ORDER BY seq DESC LIMIT 1",
            (work_id,),
        )
        if not rows:
            return None
        seq, chat, pulls, membership, considered, at = rows[0]
        recorded = _load(pulls)
        return p.Ready(
            int(seq),
            str(chat),
            {k: (str(v[0]), str(v[1])) for k, v in recorded.items()},
            int(membership),
            frozenset(json.loads(considered or "[]")),
            {k: str(v[2]) for k, v in recorded.items() if len(v) > 2},
            datetime.fromisoformat(at).timestamp(),
        )

    def handed_over(self, work_id: str, head: str) -> bool:
        """Whether the Work's latest Ready names ``head`` for one of its pull requests: its
        agent has handed that commit over (#5953). The deck's one answer to it: a pull
        request's draft flag is a GitHub fact to show, never this."""
        rows = self._rows(
            "SELECT pulls FROM work_ready WHERE work_id = ? COLLATE NOCASE"
            " ORDER BY seq DESC LIMIT 1",
            (work_id.strip(),),
        )
        named = {str(v[0]).lower() for v in _load(rows[0][0]).values()} if rows else set()
        return bool(head) and head.lower() in named

    def note_findings(self, attempt: str, token: str, text: str) -> str:
        """A reviewer's findings, kept on its attempt until its verdict carries them. Empty
        when kept, else why not: only the attempt's own open review speaks for it."""
        with self._tx() as c:
            why, outcome, result = _speaker(c, attempt, token)
            if why:
                return why
            if outcome is not None:
                return "this review already has a result"
            result["findings"] = text[:16000]
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(result), attempt),
            )
            return ""

    def record_verdict(self, attempt: str, token: str, verdict: str) -> str:
        """A reviewer's verdict settles its review's own row: ``recorded``, ``again`` (the
        same verdict replayed), or the reason it is refused. The token, its binding and the
        attempt are checked in the write's own transaction (#5838)."""
        with self._tx() as c:
            why, outcome, result = _speaker(c, attempt, token)
            if why:
                return why
            if outcome is not None:
                same = result.get("verdict") == verdict
                return "again" if same else "this review already has another result"
            _settle(c, attempt, "done", {"verdict": verdict})
            return "recorded"

    def record_revised(self, attempt: str, token: str, text: str) -> str:
        """A design reviewer's revised design settles its ask's own row (#5943): ``recorded``,
        ``again`` (the same text replayed), or why it is refused. Checked as a verdict is."""
        text = text[:16000]
        with self._tx() as c:
            why, outcome, result = _speaker(c, attempt, token)
            if why:
                return why
            if outcome is not None:
                same = result.get("revised") == text
                return "again" if same else "this design review already has its revised design"
            _settle(c, attempt, "done", {"revised": text})
            return "recorded"

    def review_open(self, token: str) -> bool:
        """Whether the review a reviewer's ledger line names may still run: its record is
        missing, unreadable or unsettled. Only a verdict or a refusal frees its checkout."""
        try:
            rows = self._rows(
                "SELECT outcome FROM work_actions WHERE action_id = ?", (p.attempt_of_token(token),)
            )
        except sqlite3.Error:
            return True
        return not rows or rows[0][0] is None

    def unsent(self, token: str) -> bool:
        """Whether the attempt of ``token`` is still ``new``: nothing was sent for it. An
        unreadable database raises."""
        found = self.attempt(p.attempt_of_token(token))
        return found is not None and found[1].outcome is None and found[1].phase == "new"

    # --- claims ----------------------------------------------------------------------------

    def claim(self, name: str, holder: str, ttl: float, now: float) -> bool:
        """Take the claim ``name`` unless another holder has it unexpired. A pass is the only
        holder; the new-to-sent flip still guards each send (#5842)."""
        with self._tx() as c:
            row = c.execute("SELECT until FROM work_claims WHERE name = ?", (name,)).fetchone()
            if row is not None and float(row[0]) > now:
                return False
            c.execute(
                "INSERT OR REPLACE INTO work_claims(name, holder, until) VALUES (?, ?, ?)",
                (name, holder, now + ttl),
            )
            return True

    def drop(self, name: str, holder: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM work_claims WHERE name = ? AND holder = ?", (name, holder))

    def drop_dead_passes(self) -> int:
        """[Help] Frees the Works whose pass a restart cut off; until its claim ran out, 30
        minutes, a recorded verdict was read by nobody (#6284). Only for the services process
        as it starts: it is the one process that runs passes, so each claim is a dead one's."""
        with self._tx() as c:
            return c.execute(
                "DELETE FROM work_claims WHERE substr(name, 1, 10) = 'reconcile:'"
            ).rowcount

    # --- release slots (#5825) -------------------------------------------------------------
    # Stops a wrong release: one Work at a time updates and merges into a target. A slot is
    # a claim held by the Work, renewed by each of its passes and changed only by the pass
    # that holds ``reconcile:<work>``, so a stale pass changes nothing.

    def slots(self, work_id: str, names: list[str], now: float) -> dict[str, str]:
        """``slot -> holding Work`` of each unexpired slot in ``names`` or held by the Work."""
        marks = ",".join("?" * len(names)) or "''"
        return {
            str(n): str(h)
            for n, h in self._rows(
                "SELECT name, holder FROM work_claims WHERE until > ? AND substr(name, 1, 8) ="
                f" 'release:' AND (name IN ({marks}) OR holder = ?)",
                (now, *names, work_id),
            )
        }

    def hold_slot(self, name: str, work_id: str, holder: str, ttl: float, now: float) -> bool:
        """Take or renew the slot for the Work; False when another Work holds it or the
        pass is no longer the Work's current one."""
        with self._tx() as c:
            if not pass_current(c, work_id, holder, now):
                return False
            row = c.execute(
                "SELECT holder, until FROM work_claims WHERE name = ?", (name,)
            ).fetchone()
            if row is not None and row[0] != work_id and float(row[1]) > now:
                return False
            c.execute(
                "INSERT OR REPLACE INTO work_claims(name, holder, until) VALUES (?, ?, ?)",
                (name, work_id, now + ttl),
            )
            return True

    def free_slot(self, name: str, work_id: str, holder: str, now: float) -> bool:
        with self._tx() as c:
            if not pass_current(c, work_id, holder, now):
                return False
            cursor = c.execute(
                "DELETE FROM work_claims WHERE name = ? AND holder = ?", (name, work_id)
            )
            return cursor.rowcount == 1

    def may_send(self, work_id: str, holder: str, slot: str, now: float) -> bool:
        """For a send's check inside its write transaction: the pass is the Work's current
        one and the Work holds ``slot`` (#5825)."""
        with self._lock:
            c = self._conn
            return pass_current(c, work_id, holder, now) and holds_slot(c, slot, work_id, now)

    def carry_ready(
        self,
        work_id: str,
        source_seq: int,
        pull: str,
        head: str,
        new_head: str,
        update: str,
        *,
        standin_hold: bool = True,
    ) -> bool:
        """Carry the Ready ``source_seq`` and its Merge press over to ``new_head``, the head
        the deck's own update ``update`` made: once, and only while that Ready is still the
        latest for the same membership; otherwise nothing is written (#5825, gap 1)."""
        with self._tx() as c:
            row = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (update,)
            ).fetchone()
            result = _load(row[1]) if row else {}
            if row is None or row[0] == "failed" or result.get("phase") != "sent":
                return False
            if result.get("carried_to"):
                return False
            latest = c.execute(
                "SELECT seq, chat, pulls, membership_seq, considered, attestation"
                " FROM work_ready WHERE work_id = ? ORDER BY seq DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            if latest is None or int(latest[0]) != source_seq:
                return False
            pulls = _load(latest[2])
            if int(latest[3]) != _membership(c, work_id) or (pulls.get(pull) or [""])[0] != head:
                return False
            pulls[pull] = [new_head, pulls[pull][1], result.get("target_sha") or ""]
            cursor = c.execute(
                "INSERT INTO work_ready(work_id, chat, pulls, membership_seq, considered,"
                " attestation, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    work_id,
                    latest[1],
                    json.dumps(pulls, sort_keys=True),
                    latest[3],
                    latest[4],
                    f"carried from Ready {source_seq}: the deck updated {head} to {new_head}",
                    _now(),
                ),
            )
            seq = int(cursor.lastrowid or 0)
            # A base update is no evidence the agent addressed the correction.
            c.execute(
                "UPDATE work_actions SET result=json_set(result,'$.ready_floor',?)"
                " WHERE work_id=? AND action='wc_standin' AND outcome='done'"
                " AND json_extract(result,'$.ready_floor')>=?",
                (seq, work_id, source_seq),
            )
            _carry_press(c, work_id, source_seq, seq, standin_hold)
            result.update(carried_to=new_head, carried_seq=seq)
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(result), update),
            )
            return True

    def deliver(self, attempt: str, work_id: str, chat: str, text: str) -> bool:
        """Hand a message to the web's delivery loop: the attempt and the scheduled message
        are written together, keyed by the attempt id, so a repeat sends nothing new."""
        from ..db import Db
        from ..scheduled_messages import ScheduledMessage

        now = datetime.now(UTC)
        with self._tx() as c:
            row = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (attempt,)
            ).fetchone()
            if row is not None and row[0] is not None:
                return False
            # A bot observation cannot follow the issue through completion and reopening.
            if row and (observed := _load(row[1]).get("observation_at")) is not None:
                latest = c.execute(
                    "SELECT MAX(seq) FROM work_lifecycle WHERE work_id = ?", (work_id,)
                ).fetchone()[0]
                if latest != observed:
                    return False
            if row is None:
                _insert(c, attempt, work_id, "wc_deliver", {"chat_id": chat})
            message = ScheduledMessage(
                id=attempt, chat_id=chat, text=text, due_at=now, created_at=now
            )
            stored = Db.reserve_scheduled_message(c, message)
            _settle(
                c,
                attempt,
                "done" if stored else "failed",
                {"chat_id": chat} if stored else {"reason": "another message holds its id"},
            )
        return True

    # --- New work's early start (#5868) ---------------------------------------------------
    # A New work press starts its agent while GitHub creates the issue. Its record, ``nw:<press>``
    # (not ``wc-``, so no scan reads it as a Work), keeps what a retry of the create needs and
    # what the early start gave, until the issue is linked.

    def note_new_work(self, press: str, repository: str, detail: Mapping) -> bool:
        with self._tx(durable=True) as c:
            return _insert(c, f"nw:{press}", f"new-work:{repository}", "wc_new_work", detail)

    def new_work(self, press: str) -> p.Attempt | None:
        found = self.attempt(f"nw:{press}")
        return found[1] if found else None

    def link_new_work(self, press: str, issue: str) -> str:
        """Settle the press on its issue and, unless its agent is known not to have started,
        make that agent the Work's start: the start attempt is written ``sent`` with the
        agent's token, branch and checkout, so the Controller never sends one of its own.
        What the press picked (``choice``) is saved for the Work in the same transaction, so
        every later start of it follows the pick (#6838). Empty when linked; else why not."""
        work_id = p.work_id_of(issue)
        intent = p.start_intent(work_id)
        with self._tx(durable=True) as c:
            row = c.execute(
                "SELECT result FROM work_actions WHERE action_id = ? AND outcome IS NULL",
                (f"nw:{press}",),
            ).fetchone()
            if row is None:
                return "this press has no open record"
            record = _load(row[0])
            _settle(c, f"nw:{press}", "done", {"issue": issue})
            early = record.get("early") != "none"
            choice = StartChoice(**(record.get("choice") or {}))
            if not early and not any(choice):
                return ""  # nothing started: the Controller starts the agent
            start = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (intent,)
            ).fetchone()
            reserved = _load(start[1]) if start else {}
            if start is not None and (start[0] is not None or reserved.get("phase") != "new"):
                return "the Work Controller had already started an agent for it"
            if any(choice):
                c.execute(
                    "INSERT OR REPLACE INTO work_start_choices"
                    " (work_id, account_key, model, effort, created_at) VALUES (?, ?, ?, ?, ?)",
                    (work_id, *choice, _now()),
                )
            if not early:
                if start is not None:
                    # Reserved before the pick was known: its account is chosen again.
                    c.execute(
                        "UPDATE work_actions SET result = ? WHERE action_id = ?",
                        (
                            json.dumps({**reserved, "account": "", "waits": "", "retry_at": 0}),
                            intent,
                        ),
                    )
                return ""
            c.execute(
                "INSERT OR IGNORE INTO works(work_id, source_kind, source_key, created_at)"
                " VALUES (?, 'github_issue', ?, ?)",
                (work_id, p.issue_of(work_id), _now()),
            )
            detail = {k: record.get(k) for k in _EARLY_START_KEYS}
            detail.update(new_work=press, phase="sent")
            if start is None:
                _insert(c, intent, work_id, "wc_start", {})
            # A start the Controller reserved but has not sent yet is taken over: its send
            # is refused, as the phase is no longer ``new``.
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(detail), intent),
            )
            # Its agent's token already bound: the link is its start, in this same
            # transaction (#5880). One bound later starts it at its bind (``start_on_bind``).
            token = str(detail.get("token") or "")
            session = ChatReads(c).session_of(token)
            if token and session:
                chat = ChatReads(c).ids_of([session]).get(session, "")
                start_on_bind(c, token, session, chat)
        return ""

    def start_choice(self, work_id: str) -> StartChoice | None:
        """The account, model and effort a person picked for the Work (#4181), or None. A
        failed read raises: read as "no pick", it would start or move the Work elsewhere."""
        rows = self._rows(
            "SELECT account_key, model, effort FROM work_start_choices WHERE work_id = ?",
            (work_id,),
        )
        return StartChoice(*rows[0]) if rows else None

    def finish_new_work(self, press: str, outcome: Mapping) -> None:
        """Record what the early start gave. One known not to have started, already linked
        to its issue, hands the start back to the Controller (phase ``new``): nothing was
        sent under it, and no chat holds its token."""
        with self._tx() as c:
            row = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (f"nw:{press}",)
            ).fetchone()
            if row is None:
                return
            record = {**_load(row[1]), **outcome}
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(record), f"nw:{press}"),
            )
            issue = str(record.get("issue") or "")
            if row[0] != "done" or not issue or outcome.get("early") != "none":
                return
            intent = p.start_intent(p.work_id_of(issue))
            start = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (intent,)
            ).fetchone()
            data = _load(start[1]) if start else {}
            bound = ChatReads(c).session_of(str(data.get("token") or ""))
            if start is None or start[0] is not None or data.get("new_work") != press or bound:
                return
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps({"phase": "new"}), intent),
            )

    # --- attempts ------------------------------------------------------------------------

    def reserve(
        self,
        attempt: str,
        work_id: str,
        action: str,
        detail: Mapping | None = None,
        check: Callable[[], bool] | None = None,
    ) -> bool:
        """Reserve one attempt in phase ``new``; ``check`` is read in the same transaction.
        False: the id is spent or not allowed now."""
        with self._tx() as c:
            if check is not None and not check():
                return False
            return _insert(c, attempt, work_id, action, detail or {})

    def mark_sent(
        self,
        attempt: str,
        detail: Mapping | None = None,
        check: Callable[[], bool] | None = None,
        durable: bool = False,
    ) -> bool:
        """Flip ``new`` to ``sent`` right before the send. False: someone else sent it, it is
        settled, or ``check`` (the caller's comparison of the facts it decided on, read on this
        same connection inside the write transaction) failed; the caller must not send.
        ``durable``: the flip survives a power cut (``_tx``)."""
        with self._tx(durable=durable) as c:
            if check is not None and not check():
                return False
            row = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (attempt,)
            ).fetchone()
            if row is None or row[0] is not None:
                return False
            result = _load(row[1])
            if result.get("phase") != "new":
                return False
            result.update(detail or {})
            result["phase"] = "sent"
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(result), attempt),
            )
        return True

    def unsend(self, attempt: str) -> bool:
        """Put a sent start back to ``new`` after a refusal that wrote nothing, so a later pass
        sends it (#6022). False when it is settled or a chat holds its token."""
        with self._tx() as c:
            row = c.execute(
                "SELECT outcome, result FROM work_actions WHERE action_id = ?", (attempt,)
            ).fetchone()
            result = _load(row[1]) if row else {}
            token = str(result.get("token") or attempt)
            bound = ChatReads(c).session_of(token)
            if row is None or row[0] is not None or result.get("phase") != "sent" or bound:
                return False
            result["phase"] = "new"
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(result), attempt),
            )
        return True

    def take_back_lost(self, attempt: str) -> bool:
        """[Help] Put a review whose start surely never ran back to ``new``, once; lost again, it
        is settled failed and the agent is told (#6917). Stops a second reviewer: only with no
        chat on its token and the core's own word, and the id stays, which the core starts once."""
        with self._tx(durable=True) as c:
            row = c.execute(
                "SELECT outcome, result, reserved_at FROM work_actions WHERE action_id = ?",
                (attempt,),
            ).fetchone()
            result = _load(row[1]) if row else {}
            if row is None or row[0] is not None or result.get("phase") != "sent":
                return False
            # A row from before ``sent_at`` may have been sent a second ago, by a closing worker.
            age = datetime.now(UTC) - datetime.fromisoformat(row[2])
            if "sent_at" not in result and age.total_seconds() < p.LOST_START_S:
                return False
            token = str(result.get("token") or attempt)
            if ChatReads(c).session_of(token) or not never_started(c, attempt):
                return False
            if result.get("lost"):
                why = "its start was lost twice on the way to the agents"
                return _settle(c, attempt, "failed", {"reason": why})
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps({**result, "phase": "new", "lost": True}), attempt),
            )
        return True

    def start_again(self, work_id: str) -> bool:
        """The owner's "Try the start again" (#6887): the refused start is ``new`` once more.
        Stops a second agent: it keeps its ticket, for which the runtime starts one chat at
        most. After a conflict over that ticket it keeps its account too, whose runtime alone
        knows what the ticket did. False when it was not refused, or an agent is there."""
        with self._tx(durable=True) as c:
            row = _refused_start(c, work_id)
            if row is None or row[0] != "failed":
                return False
            keep = {k: v for k, v in row[1].items() if k in ("checkout", "account", "pinned")}
            if row[1].get("reason") == "client_action_conflict":
                keep["pinned"] = True
            if not keep.get("pinned"):
                keep.pop("account", None)
            c.execute(
                "UPDATE work_actions SET outcome = NULL, settled_at = NULL, result = ?"
                " WHERE action_id = ?",
                (json.dumps({**keep, "phase": "new"}), p.start_intent(work_id)),
            )
        return True

    def join(self, work_id: str, session_key: str, chat: str) -> str:
        """Make a chat started by hand the main chat of a Work whose own start was refused
        (#6887); why not, or empty. Stops a second agent: only a refused start is taken, and
        it settles in the same transaction, so nothing sends it afterwards."""
        intent = p.start_intent(work_id)
        with self._tx(durable=True) as c:
            token = ChatReads(c).token_of(session_key)
            if not token or token.startswith("wc-review:"):
                return "this chat cannot be a Work's main chat; start one from the deck"
            row = _refused_start(c, work_id)
            if row is None:
                return "its start was not refused, so it has its own agent or will get one"
            detail = {"session_key": session_key, "attempt": intent, "chat_id": chat}
            _lifecycle(c, work_id, "started", {**detail, "joined": True})
            c.execute(
                "UPDATE work_actions SET outcome = NULL WHERE action_id = ?",
                (intent,),
            )
            _settle(c, intent, "done", {"session_key": session_key, "token": token})
        return ""

    def settle(self, attempt: str, outcome: str, detail: Mapping | None = None) -> None:
        with self._tx() as c:
            _settle(c, attempt, outcome, detail or {})

    def settle_unsent(self, attempt: str, outcome: str, detail: Mapping) -> bool:
        """Settle an attempt only while nothing was sent for it (phase ``new``)."""
        with self._tx() as c:
            return _settle(c, attempt, outcome, detail, unsent_only=True)

    def note_unsent(self, attempt: str, detail: Mapping) -> bool:
        """Add to an unsent, unsettled attempt's detail (its head, why it has not started)."""
        with self._tx() as c:
            row = c.execute(
                "SELECT result FROM work_actions WHERE action_id = ? AND outcome IS NULL",
                (attempt,),
            ).fetchone()
            result = _load(row[0]) if row else {}
            if result.get("phase") != "new" or all(result.get(k) == v for k, v in detail.items()):
                return False
            result.update(detail)
            c.execute(
                "UPDATE work_actions SET result = ? WHERE action_id = ?",
                (json.dumps(result), attempt),
            )
            return True

    def attempt(self, attempt: str) -> tuple[str, p.Attempt] | None:
        rows = self._rows(
            "SELECT work_id, outcome, result FROM work_actions WHERE action_id = ?", (attempt,)
        )
        if not rows:
            return None
        work_id, outcome, result = rows[0]
        return str(work_id), _attempt(attempt, outcome, result)

    def planned_resets(self) -> dict[str, datetime]:
        """Each account's planned reset still ahead (``Db.planned_resets``'s read), for the
        account choice of a start (#5928)."""
        moment = datetime.now(UTC)
        plans: dict[str, datetime] = {}
        for account, value in self._rows("SELECT account_key, reset_at FROM planned_resets"):
            try:
                at = datetime.fromisoformat(str(value))
            except ValueError:
                continue
            if at.tzinfo is not None and at > moment:
                plans[str(account)] = at
        return plans

    def mirrors(self, work_id: str, action="question-mirror") -> list[p.Attempt]:
        return [
            _attempt(*row)
            for row in self._rows(
                "SELECT action_id, outcome, result FROM work_actions"
                " WHERE work_id = ? AND action = ?"
                " AND (action = 'question-mirror' OR outcome IS NULL) ORDER BY rowid",
                (work_id, action),
            )
        ]

    def note_mirror(self, attempt: str, **fields) -> None:
        """Keep the post id even if the web restarts before the label or edit."""
        with self._tx() as c:
            row = self.attempt(attempt)
            if row:
                c.execute(
                    "UPDATE work_actions SET result = ? WHERE action_id = ?",
                    (json.dumps({**row[1].result, **fields}), attempt),
                )

    def attempts(self, work_id: str) -> dict[str, p.Attempt]:
        """``intent -> attempt`` of the Work, in the order they were reserved."""
        return {
            str(action_id): _attempt(str(action_id), outcome, result)
            for action_id, outcome, result in self._rows(
                "SELECT action_id, outcome, result FROM work_actions WHERE work_id = ?"
                " AND substr(action_id, 1, 3) = 'wc-' ORDER BY rowid",
                (work_id,),
            )
        }

    def live_check_after(self, work_id: str, request: str) -> tuple[str, str] | None:
        """``(result, note)`` of the agent's live check (the deck's ``work_metadata``, #3141)
        when it was recorded after ``request`` was delivered; an older one is another
        version's (#5825)."""
        rows = self._rows(
            "SELECT m.live_check_result, m.live_check_note FROM work_metadata m"
            " JOIN work_actions a ON a.action_id = ? AND a.outcome = 'done'"
            " WHERE m.work_id = ? AND m.live_check_result IS NOT NULL"
            " AND m.live_check_at > a.settled_at",
            (request, work_id),
        )
        return (str(rows[0][0]), str(rows[0][1] or "")) if rows else None

    def conversations(self, work_id: str) -> tuple[str, ...]:
        """The conversations connected to the Work, the oldest first (``work_threads``, #6515)."""
        rows = self._rows(
            "SELECT place FROM work_threads WHERE work_id = ? AND removed_at IS NULL"
            " ORDER BY linked_at, place",
            (work_id,),
        )
        return tuple(str(row[0]) for row in rows)

    def settled_before(self, request: str, at: str) -> bool:
        """Whether ``request`` was delivered before ``at``, a time GitHub gave."""
        rows = self._rows(
            "SELECT settled_at FROM work_actions WHERE action_id = ? AND outcome = 'done'",
            (request,),
        )
        return bool(rows) and datetime.fromisoformat(rows[0][0]) < datetime.fromisoformat(at)

    def press_merge(
        self, work_id: str, ready_seq: int, *, offered: bool = False, standin_hold: bool = True
    ) -> bool:
        """Record the owner's Merge press for the Ready they saw; False when it already
        stands. A press for a Ready that is no longer the latest is refused (#5825)."""
        intent = p.press_intent(work_id, ready_seq)
        with self._tx() as c:
            latest = c.execute(
                "SELECT seq, membership_seq FROM work_ready WHERE work_id = ?"
                " ORDER BY seq DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            if latest is None or latest[0] is None or int(latest[0]) != ready_seq:
                raise Refused("the Work has a newer Ready than the page showed; look again")
            active = c.execute(
                "SELECT event FROM work_lifecycle WHERE work_id = ? ORDER BY seq DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            if not active or active[0] == "completed" or latest[1] != _membership(c, work_id):
                raise Refused("the Work changed; look again")
            if standin_hold and _reply_blocks_press(c, work_id, ready_seq):
                raise Refused("Wait for a new Ready after the stand-in reply")
            if not _insert(c, intent, work_id, "wc_press", {"ready_seq": ready_seq}):
                return False
            if not offered:
                raise Refused("Merge is not offered for this Ready; look again")
            # One press settles every bigger choice that was in the work it was pressed on
            # (#6595). One made after that Ready keeps its mark, and so do the marks of the
            # stand-in that is not a helper.
            c.execute(
                "UPDATE work_actions SET result=json_set(result,'$.big',json('false'))"
                " WHERE work_id=? AND action_id GLOB 'wc-standin:auto:helper:*'"
                " AND outcome='done' AND json_extract(result,'$.big')"
                " AND json_extract(result,'$.ready_floor')<?",
                (work_id, ready_seq),
            )
            return _settle(c, intent, "done", {})

    def starts_bound_since(self, since: str) -> list[tuple[str, str]]:
        """``(attempt, work id)`` of each Work start or open review bound at or after
        ``since`` (#5880), for the pass that shows it."""
        return [
            (str(attempt), str(work_id))
            for attempt, work_id, result in self._rows(
                "SELECT action_id, work_id, result FROM work_actions WHERE action = 'wc_start'"
                " AND outcome = 'done' AND settled_at >= ?",
                (since,),
            )
            if _load(result).get("bound")
        ] + self._reviews_bound_since(datetime.fromisoformat(since))

    def _reviews_bound_since(self, since: datetime) -> list[tuple[str, str]]:
        reviews = {
            str(token): (str(attempt), str(work_id))
            for attempt, work_id, token in self._rows(
                "SELECT action_id, work_id, json_extract(result, '$.token') FROM work_actions"
                " WHERE action = 'wc_review' AND outcome IS NULL"
            )
        }
        with self._lock:
            return [reviews[t] for t in ChatReads(self._conn).sessions_of(reviews, since=since)]

    def open_test_jobs(self) -> dict[str, set[str]]:
        """``work id -> job ids`` of each test run sent to the queue and not settled (#5893)."""
        found: dict[str, set[str]] = {}
        for work_id, result in self._rows(
            "SELECT work_id, result FROM work_actions WHERE action = 'wc_test' AND outcome IS NULL"
        ):
            job = str(_load(result).get("job") or "")
            if job:
                found.setdefault(str(work_id), set()).add(job)
        return found

    def bound(self, tokens: list[str]) -> dict[str, str]:
        """``token -> session key`` for each token the runtime bound to a chat."""
        with self._lock:
            return ChatReads(self._conn).sessions_of(tokens)


#: What New work's early start gives the Work's start attempt (#5868).
_EARLY_START_KEYS = ("account", "checkout", "cwd", "branch", "token")


def _refused_start(c: sqlite3.Connection, work_id: str) -> tuple[str | None, dict] | None:
    """The outcome and detail of the Work's start when it was refused and surely no agent
    runs: the runtime or the deck said no, no chat holds its ticket, nothing started."""
    row = c.execute(
        "SELECT outcome, result FROM work_actions WHERE action_id = ?", (p.start_intent(work_id),)
    ).fetchone()
    result = _load(row[1]) if row else {}
    asked = result.get("reason") and (result.get("party") or "owner") == "owner"
    if row is None or not (
        row[0] == "failed" or (row[0] is None and asked and result["phase"] == "new")
    ):
        return None
    begun = c.execute(
        "SELECT 1 FROM work_lifecycle WHERE work_id = ? AND event = 'started'", (work_id,)
    ).fetchone()
    token = str(result.get("token") or p.start_intent(work_id))
    return None if begun or ChatReads(c).session_of(token) else (row[0], result)


def start_on_bind(c: sqlite3.Connection, token: str, session_key: str, chat: str = "") -> str:
    """Make the bind of a Work's start token that Work's start, in the caller's write
    transaction (#5880). The runtime binds the token the moment the chat has a key, so the
    agent's own Work routes accept it from then on, not from the Controller's next pass.

    Only a start attempt that holds ``token`` (its id, or a ``token`` it stores), was sent and
    is not settled counts, and only while the Work has no ``started`` row: a bind repeated by
    a restart writes nothing. Returns the Work id when it wrote the start, else empty."""
    if not token.startswith("wc-"):
        return ""  # never a Controller token: no read on an ordinary chat's bind
    rows = c.execute(
        "SELECT action_id, work_id, result FROM work_actions"
        " WHERE action = 'wc_start' AND outcome IS NULL"
    ).fetchall()
    for attempt, work_id, result in rows:
        data = _load(result)
        held = str(data.get("token") or attempt)
        if held != token or data.get("phase") != "sent":
            continue
        if c.execute(
            "SELECT 1 FROM work_lifecycle WHERE work_id = ? AND event = 'started'", (work_id,)
        ).fetchone():
            return ""
        detail = {"session_key": session_key, "attempt": str(attempt), "chat_id": chat}
        _lifecycle(c, str(work_id), "started", detail)
        _settle(c, str(attempt), "done", {"session_key": session_key, "bound": True})
        return str(work_id)
    return ""


def _reply_blocks_press(c: sqlite3.Connection, work_id: str, seq: int) -> bool:
    return (
        c.execute(
            "SELECT 1 FROM work_actions WHERE work_id=? AND action='wc_standin'"
            " AND (outcome IS NULL OR (outcome='done' AND "
            "json_extract(result,'$.ready_floor')>=?))",
            (work_id, seq),
        ).fetchone()
        is not None
    )


def _carry_press(
    c: sqlite3.Connection, work_id: str, source_seq: int, seq: int, standin_hold: bool
) -> None:
    if standin_hold and _reply_blocks_press(c, work_id, source_seq):
        return
    pressed = c.execute(
        "SELECT 1 FROM work_actions WHERE action_id = ? AND outcome = 'done'",
        (p.press_intent(work_id, source_seq),),
    ).fetchone()
    if pressed is not None:
        press = p.press_intent(work_id, seq)
        _insert(c, press, work_id, "wc_press", {"ready_seq": seq, "carried": source_seq})
        _settle(c, press, "done", {})


def _attempt(action_id: str, outcome: str | None, result: str | None) -> p.Attempt:
    data = _load(result)
    return p.Attempt(action_id, outcome, str(data.get("phase") or "new"), data)


def _insert(
    c: sqlite3.Connection, attempt: str, work_id: str, action: str, detail: Mapping
) -> bool:
    cursor = c.execute(
        "INSERT OR IGNORE INTO work_actions"
        "(action_id, work_id, action, reserved_at, settled_at, outcome, result)"
        " VALUES (?, ?, ?, ?, NULL, NULL, ?)",
        (attempt, work_id, action, _now(), json.dumps({**detail, "phase": "new"})),
    )
    return cursor.rowcount == 1


def _speaker(c: sqlite3.Connection, attempt: str, token: str) -> tuple[str, str | None, dict]:
    """Why ``token`` may not speak for review ``attempt`` (empty when it may: the attempt's
    own stored token, bound to a chat, on an attempt sent and not refused, #5838), and the
    attempt's outcome and result."""
    row = c.execute(
        "SELECT outcome, result FROM work_actions WHERE action_id = ?", (attempt,)
    ).fetchone()
    if row is None:
        return "this session token names no review the Controller started", None, {}
    outcome, result = row[0], _load(row[1])
    stored = str(result.get("token") or "")
    if not stored or not hmac.compare_digest(stored.encode(), token.encode()):
        why = "this session token is not this review's own"
    elif outcome == "failed":
        why = "this review attempt was refused; it cannot report"
    elif result.get("phase") != "sent":
        why = "this review was never started"
    elif ChatReads(c).session_of(token) is None:
        why = "no reviewer chat holds this review yet"
    else:
        why = ""
    return why, outcome, result


def _lifecycle(c: sqlite3.Connection, work_id: str, event: str, detail: Mapping) -> None:
    c.execute(
        "INSERT INTO work_lifecycle(work_id, event, at, detail) VALUES (?, ?, ?, ?)",
        (work_id, event, _now(), json.dumps(detail)),
    )


def _settle(
    c: sqlite3.Connection, attempt: str, outcome: str, detail: Mapping, unsent_only: bool = False
) -> bool:
    row = c.execute(
        "SELECT result FROM work_actions WHERE action_id = ? AND outcome IS NULL", (attempt,)
    ).fetchone()
    if row is None:
        return False
    result = _load(row[0])
    if unsent_only and result.get("phase") != "new":
        return False
    result.update(detail)
    c.execute(
        "UPDATE work_actions SET settled_at = ?, outcome = ?, result = ? WHERE action_id = ?",
        (_now(), outcome, json.dumps(result), attempt),
    )
    return True


def _add_link(c: sqlite3.Connection, work_id: str, pull: str, target: str, by_chat: str) -> None:
    other = c.execute(
        "SELECT work_id, event FROM work_pull_links WHERE pull = ? ORDER BY seq DESC LIMIT 1",
        (pull,),
    ).fetchone()
    if other is not None and other[1] == "add":
        if other[0] == work_id:
            return
        # Stops a wrong release: one pull request is released by one Work only.
        raise Refused(f"{pull} belongs to another Work")
    _link_event(c, work_id, pull, target, "add", by_chat)


def _link_event(
    c: sqlite3.Connection, work_id: str, pull: str, target: str, event: str, by_chat: str
) -> None:
    c.execute(
        "INSERT INTO work_pull_links(work_id, pull, target, event, at, by_chat)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (work_id, pull, target, event, _now(), by_chat),
    )


def _active(c: sqlite3.Connection, work_id: str) -> dict[str, str]:
    """``pull -> target`` of the pull requests whose newest event in this Work is ``add``."""
    newest: dict[str, tuple[str, str]] = {}
    for pull, target, event in c.execute(
        "SELECT pull, target, event FROM work_pull_links WHERE work_id = ? ORDER BY seq",
        (work_id,),
    ).fetchall():
        newest[str(pull)] = (str(event), str(target))
    return {pull: target for pull, (event, target) in newest.items() if event == "add"}


def _membership(c: sqlite3.Connection, work_id: str) -> int:
    row = c.execute("SELECT MAX(seq) FROM work_pull_links WHERE work_id = ?", (work_id,)).fetchone()
    return int(row[0] or 0)


def pass_current(c: sqlite3.Connection, work_id: str, holder: str, now: float) -> bool:
    """Whether ``holder`` is still the Work's current, unexpired reconcile pass (#5825)."""
    row = c.execute(
        "SELECT holder, until FROM work_claims WHERE name = ?", (f"reconcile:{work_id}",)
    ).fetchone()
    return row is not None and row[0] == holder and float(row[1]) > now


def holds_slot(c: sqlite3.Connection, name: str, work_id: str, now: float) -> bool:
    row = c.execute("SELECT holder, until FROM work_claims WHERE name = ?", (name,)).fetchone()
    return row is not None and row[0] == work_id and float(row[1]) > now
