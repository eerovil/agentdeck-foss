"""Host-shared, best-effort cache for GitHub metadata lookups.

The production and staging web processes monitor the same agent account data,
so they also ask many of the same GitHub questions.  This module keeps that
coordination out of callers: a short SQLite lease lets one process refresh a
stale key while the other continues using the last trusted value.

The table name is versioned rather than migrated in place.  Adjacent AgentDeck
versions can therefore share the v1 contract without one process rewriting the
schema under another; a future incompatible format can use a new table.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from .sqlite_open import is_lock_error, note_write_error, try_wal_once, write_wait

log = logging.getLogger(__name__)

# One writer at a time per cache file within this process, keyed by its resolved path.
_WRITE_LOCKS: dict[Path, threading.Lock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


class _WalSwitch:
    """When this process last tried to move a cache file to WAL (#4894).

    In the old rollback-journal mode every commit, from any process (a worker's `gh` shim
    included), locked the event loop's reads out for the length of its disk syncs. WAL lets a
    read go on beside a write. The mode is stored in the file, so one process's switch holds
    for all; until one succeeds, each process tries again at most once a ``RETRY_S``.
    Each new handle reads the mode from the file itself, so a file replaced in the old mode
    is never synced as if it were in WAL.
    """

    RETRY_S = 60.0

    def __init__(self) -> None:
        self.last_try = float("-inf")
        self.guard = threading.Lock()


_WAL_SWITCHES: dict[Path, _WalSwitch] = {}
# Each thread's one connection per cache file, whichever instance asks (#6398). Kept per
# instance, the web's nine instances opened up to nine in every thread, two files each.
# Weak, so a file's connections close with its last instance: a test run makes hundreds of
# files, and ran out of open files (#6395).
_CONNECTIONS: WeakValueDictionary[Path, threading.local] = WeakValueDictionary()
# A row read that failed, as against a row that is absent.
_UNREAD = object()

#: What a ``resolve`` fetch returns when it chose not to ask GitHub (#5198): the lease is
#: let go with no failure back-off, and the caller gets the row as it stood.
NOT_FETCHED: Any = object()


@dataclass(frozen=True)
class Offer:
    """``update``'s answer: store ``metadata`` as ``offer`` would."""

    metadata: GitHubMetadata


@dataclass(frozen=True)
class Revise:
    """``update``'s answer: replace a held row's value as ``revise`` would."""

    value: Any


@dataclass(frozen=True)
class Drop:
    """``update``'s answer: delete the row, so its next read fetches it again."""


@dataclass(frozen=True)
class GitHubMetadata:
    """A successful fetch result and whether it can still change on GitHub."""

    value: Any
    terminal: bool = False


def _after(prefix: str) -> str:
    """The first key past every key that starts with ``prefix``."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


def parse_time(value: object) -> datetime | None:
    """One of GitHub's own timestamps, or None when there is none to compare."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except (AttributeError, ValueError):
        return None


def newest(held: Any, answer: Any) -> Any:
    """Which of two readings of one issue or pull request stands: ``held`` or ``answer``.

    By GitHub's own ``updatedAt``, never by which arrived last (#1625), and the same for a
    notice and for an answer (#6840): an answer asked for before a change can come after its
    notice. A merge is final, so nothing takes it back. With no time to compare, or the same
    one, ``answer`` stands. Of two lists each item is compared with itself, by its
    address, and ``answer`` says which items there are.
    """
    if isinstance(held, list) and isinstance(answer, list):
        rows = {row["url"]: row for row in held if isinstance(row, dict) and row.get("url")}
        return [
            newest(rows.get(row.get("url")), row) if isinstance(row, dict) else row
            for row in answer
        ]
    if not isinstance(held, dict) or not isinstance(answer, dict):
        return answer
    if _merged(held) and not _merged(answer):
        return held
    held_at, answer_at = parse_time(held.get("updatedAt")), parse_time(answer.get("updatedAt"))
    return held if held_at and answer_at and answer_at < held_at else answer


def _merged(row: dict) -> bool:
    return bool(row.get("mergedAt") or row.get("merged"))


@dataclass(frozen=True)
class GitHubLookup:
    """Resolved metadata.

    ``complete`` is false when ``value`` is stale (or absent) because another
    process owns the refresh lease or the fetch failed.  A stale value remains
    trustworthy historical evidence; callers must not reinterpret an
    incomplete empty result as proof that remote metadata disappeared.
    """

    value: Any | None
    complete: bool
    refreshed: bool = False
    # How long ago this value was read from GitHub, in seconds. ``complete`` only
    # answers "is it inside the TTL"; a caller deciding whether an *absence* from
    # the value is evidence needs to know how far outside it fell, because a
    # value minutes past its TTL and one days past it are not the same claim
    # (#1115). None means there is no value, so there is no age either.
    age_s: float | None = None
    # Why there was no refresh, when nobody fetched (#3344): ``"leased"`` while another
    # process holds the refresh lease, ``"backoff"`` while the key waits out a failed
    # fetch. A caller that has nothing to serve says which, because "GitHub did not
    # answer" is wrong for both: this process never asked.
    reason: str = ""
    # For ``"backoff"``: how long ago the failed fetch gave up, in seconds.
    failed_s: float | None = None


class GitHubMetadataCache:
    """Resolve opaque GitHub metadata through a process-safe shared cache."""

    OPEN_TTL_S = 300.0
    # A merged pull request and a closed issue are finished, so re-reading one
    # is nearly always a call spent on an answer already held. The deck
    # accumulates these for ever — 1036 of the 1137 pull requests it tracked
    # were terminal — and an hourly TTL turned that history into ~520 GraphQL
    # calls an hour, a tenth of the 5000/hour budget, growing with every merge
    # (#1394). Hence a day rather than an hour: ~43 calls an hour for the same
    # history, which is under 1% of the budget.
    #
    # But not for ever. An issue can be reopened straight in GitHub, and the
    # `gh` shim's write invalidation only hears about state changes this host
    # caused, so a permanently fresh `closed` would let the poller act on a
    # reopened issue as if it were still closed with nothing able to correct it
    # (#1395). Local invalidation stays the fast path; this TTL is the bound on
    # how long a state change nobody told us about can go unnoticed.
    TERMINAL_TTL_S = 24 * 3600.0
    NEGATIVE_TTL_S = 6 * 3600.0
    FAILURE_BACKOFF_S = 60.0
    LEASE_S = 15.0
    # How long a read or write may wait out another writer. Two seconds where it can
    # run on the event loop, where a longer wait stalls every page. A resolve's own
    # claims, stores and row reads run only in worker threads (#3739), so they wait as
    # long as opening a shared file does: on this host's busy disk one commit's syncs
    # took 14 s (#4144), and a two-second wait lost the write, which the next read then
    # showed as "not cached" (#4206).
    LOOP_WAIT_S = 2.0
    # A lease release's own wait, outside a `gh` shim call's allowance (#5198).
    RELEASE_WAIT_S = 0.5
    THREAD_WAIT_S = 30.0
    PURGE_BATCH = 100
    PURGE_PAUSE_S = 0.05

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(
            os.environ.get(
                "AGENTDECK_GITHUB_CACHE",
                "~/.cache/agentdeck/github_metadata.sqlite3",
            )
        ).expanduser()
        self._locks: dict[str, asyncio.Lock] = {}
        with _WRITE_LOCKS_GUARD:
            self._connections = _CONNECTIONS.setdefault(self.path.resolve(), threading.local())
            self._write_lock = _WRITE_LOCKS.setdefault(self.path.resolve(), threading.Lock())
            self._wal = _WAL_SWITCHES.setdefault(self.path.resolve(), _WalSwitch())
        self._prepare()

    def _connect(self, wait_s: float | None = None, *, budgeted: bool = True) -> sqlite3.Connection:
        """This thread's connection to the shared cache file.

        Opening SQLite is cheap but not free, and this cache is read on the hot
        paths: a session card asks for its issue badge on every render, and a
        scan peeks and claims once per referenced issue. That was several
        hundred fresh connections per scan on the event loop, which is time no
        page could be rendered in (#1088).

        The handle is kept per thread because a SQLite connection may not cross
        threads, and only for reuse — the cross-process coordination is still
        the lease in the file itself, unchanged. Every instance on the file shares
        it (#6398). Each caller keeps its own
        ``with connection:`` transaction, which commits as before and does not
        close the handle.
        """
        wanted = self.LOOP_WAIT_S if wait_s is None else wait_s
        # Reads wait on a file not yet in WAL too, so a `gh` shim call caps them by its
        # allowance like its writes (#5198); ``budgeted`` is ``_writing``'s.
        wait_ms = int((write_wait(wanted) if budgeted else wanted) * 1000)
        connection = getattr(self._connections, "handle", None)
        new = connection is None
        if new:
            connection = sqlite3.connect(self.path, timeout=wait_ms / 1000)
            self._connections.handle = connection
            self._connections.wait_ms = None
            self._connections.wal = False
        if self._connections.wait_ms != wait_ms:
            connection.execute(f"PRAGMA busy_timeout = {wait_ms}")
            self._connections.wait_ms = wait_ms
        if not self._connections.wal and (
            new or time.monotonic() - self._wal.last_try >= self._wal.RETRY_S
        ):
            self._use_wal(connection, wait_ms)
        return connection

    def _use_wal(self, connection: sqlite3.Connection, wait_ms: int) -> None:
        """Switch the file to WAL if it is not yet, and stop syncing every commit once it is.

        A connection on a file still in the old mode keeps SQLite's ``FULL``: there,
        ``NORMAL`` could leave the file damaged after a power cut (#4894).
        """
        if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            switch = self._wal
            # Another thread already switching: never wait for it on the loop.
            if not switch.guard.acquire(blocking=False):
                return
            try:
                now = time.monotonic()
                if now - switch.last_try < switch.RETRY_S:
                    return
                switch.last_try = now
                if not try_wal_once(connection, wait_ms):
                    return
            except sqlite3.Error as exc:
                log.debug("GitHub metadata cache WAL switch failed: %s", exc)
                return
            finally:
                switch.guard.release()
        connection.execute("PRAGMA synchronous = NORMAL")
        self._connections.wal = True

    @contextmanager
    def _durable(self, connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """One transaction that reaches the disk before it returns, as every commit did (#4894).

        For a write that tells the cache GitHub changed (an invalidation after a `gh` write,
        a webhook's value, an expiry): a power cut that undid it could bring back an older
        row that still looks fresh, a terminal one for a day. A lost fetch result or lease
        only brings back an older row with its own older age, so those skip the sync.
        """
        wal = getattr(self._connections, "wal", False)
        if wal:
            connection.execute("PRAGMA synchronous = FULL")
        try:
            with connection:
                yield connection
        finally:
            if wal:
                try:
                    connection.execute("PRAGMA synchronous = NORMAL")
                except sqlite3.Error:
                    pass

    @contextmanager
    def _writing(self, wait_s: float | None = None, *, budgeted: bool = True) -> Iterator[float]:
        """Queue this process's writers to the file before SQLite sees them (#3914).

        Since #3739 a resolve's claims and stores run on several worker threads at once,
        each on its own connection, so they met only in SQLite's busy handler. Under load
        one commit outlasted the other's two-second busy timeout, and that write was
        lost. Waiting here is bounded by the same timeout; past it the write goes on to
        SQLite, which still decides, so a caller never waits longer than twice that.

        Yields the wait to give SQLite too. In a process with a ``wait_allowance`` (the
        `gh` shim, #5198) that is what is left of it, none once a write met the lock;
        ``budgeted=False`` keeps the full wait for the one write that must still be tried,
        an invalidation after a `gh` write.
        """
        wanted = self.LOOP_WAIT_S if wait_s is None else wait_s
        acquired = self._write_lock.acquire(timeout=write_wait(wanted) if budgeted else wanted)
        # Inside a `gh` shim call what the queue took comes off SQLite's wait, so the two
        # never add up past the allowance. An unbudgeted write (invalidation, also the
        # deck's own) keeps its whole wait for SQLite, as before #5198.
        wait = write_wait(wanted) if budgeted else wanted
        try:
            yield wait
        except sqlite3.Error as exc:
            note_write_error(exc)
            raise
        finally:
            if acquired:
                self._write_lock.release()

    @contextmanager
    def _thread_writer(
        self, *, durable: bool = False, budgeted: bool = True
    ) -> Iterator[sqlite3.Connection]:
        """A write made only from a worker thread, with ``THREAD_WAIT_S`` to wait.

        ``durable`` is ``_durable``'s, ``budgeted`` is ``_writing``'s."""
        with self._writing(self.THREAD_WAIT_S, budgeted=budgeted) as wait:
            connection = self._connect(wait, budgeted=budgeted)
            with self._durable(connection) if durable else connection:
                yield connection

    @contextmanager
    def _writer(
        self, strict: bool, *, durable: bool = False, budgeted: bool = True
    ) -> Iterator[sqlite3.Connection]:
        """A write's lock and connection: a worker thread's wait when ``strict``, else the
        event loop's. ``budgeted`` is ``_writing``'s."""
        if strict:
            with self._thread_writer(durable=durable, budgeted=budgeted) as connection:
                yield connection
        else:
            with self._writing(budgeted=budgeted) as wait:
                connection = self._connect(wait, budgeted=budgeted)
                with self._durable(connection) if durable else connection:
                    yield connection

    def _discard_connection(self) -> None:
        """Throw this thread's handle away after a SQLite error.

        A failure can leave the connection mid-transaction, and a reused handle
        would carry that into every later call. Dropping it restores exactly the
        old behaviour of the error path — the next caller opens a fresh one.
        """
        connection = getattr(self._connections, "handle", None)
        self._connections.handle = None
        if connection is None:
            return
        try:
            connection.close()
        except sqlite3.Error:
            pass

    def _prepare(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._writing() as wait, self._connect(wait) as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS github_metadata_v1 (
                        key TEXT PRIMARY KEY,
                        payload TEXT,
                        terminal INTEGER NOT NULL DEFAULT 0,
                        fetched_at REAL NOT NULL DEFAULT 0,
                        lease_until REAL NOT NULL DEFAULT 0,
                        lease_token TEXT
                    )
                    """
                )
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache init failed: %s", exc)

    @staticmethod
    def _decode(payload: str | None) -> Any | None:
        if payload is None:
            return None
        try:
            return json.loads(payload)
        except (TypeError, ValueError):
            return None

    def _ttl(self, value: Any | None, terminal: bool) -> float:
        """How long this row may be reused.

        Read off the instance, not the class: callers (and tests) narrow these
        windows per resolver, and a classmethod would silently ignore them.
        """
        if value is None:
            return self.NEGATIVE_TTL_S
        return self.TERMINAL_TTL_S if terminal else self.OPEN_TTL_S

    def is_fresh(self, key: str, *, now: float | None = None) -> bool:
        """Would resolving ``key`` answer without calling GitHub?

        Callers that must charge a budget for a live fetch need to know this
        *before* claiming the lease: a gate applied inside the fetch would
        record its refusal as GitHub's failure and back the shared key off for
        every other process too.  A racing refresh only makes this answer
        pessimistic, which costs a lookup rather than correctness.
        """
        moment = time.time() if now is None else now
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT payload, terminal, fetched_at
                    FROM github_metadata_v1 WHERE key = ?
                    """,
                    (key,),
                ).fetchone()
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache freshness read failed: %s", exc)
            return False
        if row is None or not row[2]:
            return False
        return moment - float(row[2]) < self._ttl(self._decode(row[0]), bool(row[1]))

    def peek(self, key: str, *, wait_s: float | None = None, strict: bool = False) -> GitHubLookup:
        """Return the last shared value without refreshing it.

        ``complete`` says the value is still fresh and no failed/in-flight refresh
        has put the key in its lease window. The value itself remains useful
        historical evidence when incomplete. ``wait_s`` is as ``peek_values``' one.

        A failed read is an absent value unless ``strict``, for a worker thread that must
        tell "no row" from "could not read" (#4876): it waits ``THREAD_WAIT_S`` and raises.
        """
        if strict and wait_s is None:
            wait_s = self.THREAD_WAIT_S
        try:
            with self._connect(wait_s) as connection:
                row = connection.execute(
                    """SELECT payload, terminal, fetched_at, lease_until
                    FROM github_metadata_v1 WHERE key = ?""",
                    (key,),
                ).fetchone()
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache read failed: %s", exc)
            if strict:
                raise
            return GitHubLookup(None, False)
        if row is None or not row[2]:
            return GitHubLookup(None, False)
        value = self._decode(row[0])
        now = time.time()
        age = max(0.0, now - float(row[2]))
        fresh = age < self._ttl(value, bool(row[1]))
        available = float(row[3]) <= now
        return GitHubLookup(value, fresh and available, age_s=age)

    def wait_for(
        self,
        key: str,
        timeout_s: float,
        *,
        poll_s: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> GitHubLookup:
        """Wait, reading only this file, for another process's lease on ``key`` to end.

        For a caller with nothing cached that found the key leased (#3344): the other
        fetch's answer is the one it wants, and waiting for it costs no GitHub call.
        Returns the row once no live lease holds it, with ``reason="backoff"`` when that
        fetch failed, or ``reason="leased"`` when ``timeout_s`` passed first.
        """
        deadline = clock() + timeout_s
        while True:
            try:
                with self._connect() as connection:
                    row = connection.execute(
                        "SELECT lease_until, lease_token FROM github_metadata_v1 WHERE key = ?",
                        (key,),
                    ).fetchone()
            except sqlite3.Error as exc:
                self._discard_connection()
                log.debug("GitHub metadata cache wait failed: %s", exc)
                return self.peek(key)
            now = time.time()
            leased = row is not None and bool(row[1]) and float(row[0]) > now
            if not leased:
                lookup = self.peek(key)
                if row is not None and float(row[0]) > now:
                    failed = max(0.0, now - (float(row[0]) - self.FAILURE_BACKOFF_S))
                    lookup = GitHubLookup(
                        lookup.value,
                        False,
                        age_s=lookup.age_s,
                        reason="backoff",
                        failed_s=failed,
                    )
                return lookup
            if clock() >= deadline:
                lookup = self.peek(key)
                return GitHubLookup(lookup.value, False, age_s=lookup.age_s, reason="leased")
            sleep(poll_s)

    def peek_values(
        self, keys: Iterable[str], *, strict: bool = False, wait_s: float | None = None
    ) -> dict[str, Any]:
        """The last shared value of each key that has one, in one read per 500 keys.

        ``peek`` without the freshness answer, for a caller that reads a set of keys on a
        cadence and wants no query per key (#2219). A key never fetched is absent.

        A failed read is empty unless ``strict``, which raises it instead: a caller that
        reads absence as a fact (an issue not closed, no parked label) must be able to
        tell "none" from "could not read" (#3553). ``wait_s`` is how long it waits out a
        writer, ``LOOP_WAIT_S`` unless given.
        """
        wanted = list(dict.fromkeys(keys))
        found: dict[str, Any] = {}
        try:
            with self._connect(wait_s) as connection:
                for start in range(0, len(wanted), 500):
                    chunk = wanted[start : start + 500]
                    marks = ", ".join("?" for _ in chunk)
                    for key, payload, fetched_at in connection.execute(
                        f"SELECT key, payload, fetched_at FROM github_metadata_v1"
                        f" WHERE key IN ({marks})",
                        chunk,
                    ):
                        if fetched_at:
                            found[str(key)] = self._decode(payload)
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache read failed: %s", exc)
            if strict:
                raise
            return {}
        return found

    def offer(self, key: str, metadata: GitHubMetadata) -> bool:
        """Store a value produced without a fetch, as if it had just been fetched.

        The webhook write-through path (#1627): a delivery's payload already holds the
        row a fetch would produce, so it lands with a fresh ``fetched_at`` and restarts
        the ordinary TTL. Any lease in flight is released — the offer supersedes the
        fetch it raced, whose late answer is then dropped (``newest``).
        """
        try:
            payload = json.dumps(metadata.value, separators=(",", ":"), sort_keys=True)
            with self._writer(False, durable=True) as connection:
                connection.execute(
                    """
                    INSERT INTO github_metadata_v1
                        (key, payload, terminal, fetched_at, lease_until, lease_token)
                    VALUES (?, ?, ?, ?, 0, NULL)
                    ON CONFLICT(key) DO UPDATE SET
                        payload = excluded.payload, terminal = excluded.terminal,
                        fetched_at = excluded.fetched_at,
                        lease_until = 0, lease_token = NULL
                    """,
                    (key, payload, int(metadata.terminal), time.time()),
                )
            return True
        except (TypeError, sqlite3.Error) as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache offer failed: %s", exc)
            return False

    def revise(self, key: str, value: Any) -> bool:
        """Replace a held row's value and nothing else: its age, TTL and lease stay.

        For a writer that knows one part of a cached value changed, not that the whole value
        was re-read (#2226): the row keeps the age of its last real fetch, so it goes stale
        and is re-read exactly when it would have. A key with no row is left absent.
        """
        try:
            payload = json.dumps(value, separators=(",", ":"), sort_keys=True)
            # Not durable: its one caller rewrites a derived link it would write again (#4894).
            with self._writer(False) as connection:
                cursor = connection.execute(
                    "UPDATE github_metadata_v1 SET payload = ? WHERE key = ? AND fetched_at > 0",
                    (payload, key),
                )
            return cursor.rowcount == 1
        except (TypeError, sqlite3.Error) as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache revise failed: %s", exc)
            return False

    def expire(self, key: str, *, strict: bool = False) -> bool:
        """Mark a held row stale and keep its value: the next resolve reads it again (#3622).

        For a writer that knows a row's facts moved without knowing to what, where dropping
        the row would leave its readers with nothing meanwhile. A terminal row too, whose day
        long TTL would otherwise hold the old value. A key with no row is left absent.

        A fetch under way is let go of, on a row already stale too: it
        asked before the change, so its answer is dropped. ``strict`` is ``peek``'s: a write
        that did not land raises rather than reads as "no row"."""
        try:
            with self._writer(strict, durable=True) as connection:
                cursor = connection.execute(
                    "UPDATE github_metadata_v1 SET fetched_at = 1 WHERE key = ? AND fetched_at > 1",
                    (key,),
                )
                connection.execute(
                    "UPDATE github_metadata_v1 SET lease_until = 0, lease_token = NULL"
                    " WHERE key = ? AND lease_until > 0",
                    (key,),
                )
            return cursor.rowcount == 1
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache expire failed: %s", exc)
            if strict:
                raise
            return False

    def invalidate(self, prefix: str, *, strict: bool = False) -> int:
        """Drop every cached key under ``prefix``, returning how many went.

        A write makes the reads around it stale immediately, and the caller
        knows that before any TTL does.  Dropping the rows rather than marking
        them keeps the next read on the ordinary miss path, lease and all. ``strict`` is
        ``expire``'s.

        Never cut short by a ``wait_allowance`` (#5198): skipping it would leave the
        written item's old row looking fresh, a terminal one for a day.
        """
        try:
            return self._invalidate(prefix, strict)
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache invalidate failed: %s", exc)
            if strict:
                raise
            return 0

    def try_invalidate(self, prefix: str) -> bool:
        """``invalidate`` with the event loop's wait, saying whether the rows went."""
        try:
            self._invalidate(prefix, False)
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache invalidate failed: %s", exc)
            return False
        return True

    def _invalidate(self, prefix: str, strict: bool) -> int:
        with self._writer(strict, durable=True, budgeted=False) as connection:
            cursor = connection.execute(
                "DELETE FROM github_metadata_v1 WHERE key LIKE ? ESCAPE '\\'",
                (prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",),
            )
        return cursor.rowcount or 0

    def update(
        self, key: str, decide: Callable[[Any | None], Offer | Revise | Drop | None]
    ) -> Offer | Revise | Drop | None:
        """Read ``key``'s value, let ``decide`` choose a write, and make it, in one transaction.

        For a writer whose write depends on the row it read, the webhook consumers' "only
        if newer" (#4876): read, compare and write apart let another writer (a fetch's
        store, another process) land a newer row in between, which the older one then
        replaced. ``BEGIN IMMEDIATE`` takes the file's write lock before the read, so no
        other writer runs until this commits. ``decide`` gets the held value (None when no
        row has one) and must be quick and pure: the lock is held while it runs. It returns
        an ``Offer`` (stored as ``offer`` stores), a ``Revise`` (as ``revise``: a key with
        no value stays absent, but a fetch under way is let go of), a ``Drop`` (the row
        deleted) or None for no write, and this returns that answer.

        Worker threads only: it waits ``THREAD_WAIT_S``, and a read or write that fails
        raises, so a caller that must not lose the write can try again.
        """
        try:
            with self._thread_writer(durable=True) as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT payload, fetched_at FROM github_metadata_v1 WHERE key = ?", (key,)
                ).fetchone()
                held = self._decode(row[0]) if row is not None and row[1] else None
                write = decide(held)
                if isinstance(write, Offer):
                    connection.execute(
                        """
                        INSERT INTO github_metadata_v1
                            (key, payload, terminal, fetched_at, lease_until, lease_token)
                        VALUES (?, ?, ?, ?, 0, NULL)
                        ON CONFLICT(key) DO UPDATE SET
                            payload = excluded.payload, terminal = excluded.terminal,
                            fetched_at = excluded.fetched_at,
                            lease_until = 0, lease_token = NULL
                        """,
                        (
                            key,
                            json.dumps(write.metadata.value, separators=(",", ":"), sort_keys=True),
                            int(write.metadata.terminal),
                            time.time(),
                        ),
                    )
                elif isinstance(write, Revise):
                    connection.execute(
                        "UPDATE github_metadata_v1 SET payload = ?, lease_until = 0,"
                        " lease_token = NULL WHERE key = ? AND fetched_at > 0",
                        (json.dumps(write.value, separators=(",", ":"), sort_keys=True), key),
                    )
                elif isinstance(write, Drop):
                    connection.execute("DELETE FROM github_metadata_v1 WHERE key = ?", (key,))
            return write
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache update failed: %s", exc)
            raise

    def _claim(
        self,
        key: str,
        *,
        force: bool,
        fresh_after: float | None,
        now: float,
        ignore_backoff: bool = False,
    ) -> tuple[str | None, GitHubLookup]:
        try:
            with self._thread_writer() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    """
                    SELECT payload, terminal, fetched_at, lease_until, lease_token
                    FROM github_metadata_v1 WHERE key = ?
                    """,
                    (key,),
                ).fetchone()
                fresh = self._fresh_lookup(row, force=force, fresh_after=fresh_after, now=now)
                if fresh is not None:
                    return (None, fresh)
                value = self._decode(row[0]) if row and row[2] else None
                age = max(0.0, now - float(row[2])) if row and row[2] else None
                if row and float(row[3]) > now:
                    # `_back_off` clears the token; a live lease always holds one.
                    if row[4]:
                        return (None, GitHubLookup(value, False, age_s=age, reason="leased"))
                    if not ignore_backoff:
                        failed = max(0.0, now - (float(row[3]) - self.FAILURE_BACKOFF_S))
                        return (
                            None,
                            GitHubLookup(
                                value, False, age_s=age, reason="backoff", failed_s=failed
                            ),
                        )
                token = uuid.uuid4().hex
                connection.execute(
                    """
                    INSERT INTO github_metadata_v1 (key, lease_until, lease_token)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        lease_until = excluded.lease_until,
                        lease_token = excluded.lease_token
                    """,
                    (key, now + self.LEASE_S, token),
                )
                return (token, GitHubLookup(value, False, age_s=age))
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache claim failed: %s", exc)
            if is_lock_error(exc):
                # Another process holds the write lock, which never stops a reader: a
                # row still fresh is the answer the claim would have given, and asking
                # GitHub for it would be a call no gate admitted (#5198).
                fresh = self._fresh_read(key, force=force, fresh_after=fresh_after, now=now)
                if fresh is not None:
                    return (None, fresh)
            # Cache failure must not disable GitHub-backed behavior.  Fetch
            # directly; storing the result below remains best-effort.
            return ("", GitHubLookup(None, False))

    def _fresh_lookup(
        self, row: Any, *, force: bool, fresh_after: float | None, now: float
    ) -> GitHubLookup | None:
        """``row`` (payload, terminal, fetched_at, ...) as a complete answer if fresh."""
        if not row or not row[2]:
            return None
        value = self._decode(row[0])
        forced_stale = force and (fresh_after is None or float(row[2]) < fresh_after)
        if forced_stale or now - float(row[2]) >= self._ttl(value, bool(row[1])):
            return None
        return GitHubLookup(value, True, age_s=max(0.0, now - float(row[2])))

    def _fresh_read(
        self, key: str, *, force: bool, fresh_after: float | None, now: float
    ) -> GitHubLookup | None:
        """``_claim``'s freshness answer without the write lock, or None."""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT payload, terminal, fetched_at FROM github_metadata_v1 WHERE key = ?",
                    (key,),
                ).fetchone()
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache read failed: %s", exc)
            return None
        return self._fresh_lookup(row, force=force, fresh_after=fresh_after, now=now)

    def _store(self, key: str, metadata: GitHubMetadata, now: float, token: str) -> Any:
        """Store a fetch's answer under its lease and return what now stands: the answer, or
        the held value when that is newer (``newest``), which keeps its own age.
        ``_UNREAD`` when the lease is gone or the write failed, and nothing was stored."""
        try:
            with self._thread_writer() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT payload, fetched_at FROM github_metadata_v1"
                    " WHERE key = ? AND lease_token = ?",
                    (key, token),
                ).fetchone()
                if row is None:
                    return _UNREAD
                held = self._decode(row[0]) if row[1] else None
                value = newest(held, metadata.value)
                if held is not None and value is held:
                    connection.execute(
                        "UPDATE github_metadata_v1 SET lease_until = 0, lease_token = NULL"
                        " WHERE key = ?",
                        (key,),
                    )
                    return value
                payload = json.dumps(value, separators=(",", ":"), sort_keys=True)
                connection.execute(
                    """
                    UPDATE github_metadata_v1 SET
                        payload = ?, terminal = ?, fetched_at = ?,
                        lease_until = 0, lease_token = NULL
                    WHERE key = ?
                    """,
                    (payload, int(metadata.terminal), now, key),
                )
            return value
        except (TypeError, sqlite3.Error) as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache save failed: %s", exc)
            return _UNREAD

    def overdue(self, prefix: str, older_than_s: float) -> list[str]:
        """Held keys under ``prefix`` that may still change and were last read at least
        ``older_than_s`` ago, longest unread first. Worker threads only."""
        with self._connect(self.THREAD_WAIT_S) as connection:
            rows = connection.execute(
                "SELECT key FROM github_metadata_v1 WHERE key >= ? AND key < ? AND terminal = 0"
                " AND fetched_at > 0 AND fetched_at <= ? AND payload LIKE '{%'"
                " ORDER BY fetched_at, key",
                (prefix, _after(prefix), time.time() - older_than_s),
            ).fetchall()
        return [str(key) for (key,) in rows]

    def purge(self, prefix: str, older_than_s: float, *, keep: str = "") -> int:
        """Delete the rows under ``prefix`` last read over ``older_than_s`` ago, except those
        under ``keep`` and any being fetched right now; how many went (#6840).

        A few at a time, so another process's write waits for one short batch and never for
        the whole clean-up. Stopped half way, the next one goes on. Worker threads only."""
        now = time.time()
        old = "fetched_at < ? AND lease_until < ?"
        limits = (now - older_than_s, now)
        with self._connect(self.THREAD_WAIT_S) as connection:
            keys = [
                (key, *limits)
                for (key,) in connection.execute(
                    f"SELECT key FROM github_metadata_v1 WHERE key >= ? AND key < ? AND {old}",
                    (prefix, _after(prefix), *limits),
                )
                if not (keep and key.startswith(keep))
            ]
        gone = 0
        for start in range(0, len(keys), self.PURGE_BATCH):
            with self._thread_writer() as connection:
                cursor = connection.executemany(
                    f"DELETE FROM github_metadata_v1 WHERE key = ? AND {old}",
                    keys[start : start + self.PURGE_BATCH],
                )
            gone += cursor.rowcount
            time.sleep(self.PURGE_PAUSE_S)
        return gone

    def _row_version(self, key: str) -> tuple[str | None, float] | None | object:
        """``key``'s row as ``(payload, fetched_at)``, None when there is no row, or
        ``_UNREAD`` when the file could not be read."""
        try:
            with self._connect(self.THREAD_WAIT_S) as connection:
                row = connection.execute(
                    "SELECT payload, fetched_at FROM github_metadata_v1 WHERE key = ?", (key,)
                ).fetchone()
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache read failed: %s", exc)
            return _UNREAD
        return None if row is None else (row[0], float(row[1]))

    def _store_unleased(
        self,
        key: str,
        metadata: GitHubMetadata,
        started: float,
        seen: tuple[str | None, float] | None,
    ) -> bool:
        """Store a fetch made without a lease only over the row ``seen`` before it began.

        Any write since then (a webhook's offer, revise or expire, another fetch's store)
        changed the payload or ``fetched_at``, and any lease token, even one past its
        time, belongs to a fetch that may still store a newer answer; either keeps the row
        as it is, so an older snapshot never replaces a newer one (#3917 review). That
        fetch, or the next ordinary claim, settles the row instead.
        """
        try:
            held = self._decode(seen[0]) if seen is not None and seen[1] else None
            value = newest(held, metadata.value)
            if held is not None and value is held:
                return False
            payload = json.dumps(value, separators=(",", ":"), sort_keys=True)
            with self._thread_writer() as connection:
                if seen is None:
                    cursor = connection.execute(
                        """
                        INSERT INTO github_metadata_v1
                            (key, payload, terminal, fetched_at, lease_until, lease_token)
                        VALUES (?, ?, ?, ?, 0, NULL)
                        ON CONFLICT(key) DO NOTHING
                        """,
                        (key, payload, int(metadata.terminal), started),
                    )
                else:
                    cursor = connection.execute(
                        """
                        UPDATE github_metadata_v1 SET
                            payload = ?, terminal = ?, fetched_at = ?,
                            lease_until = 0, lease_token = NULL
                        WHERE key = ? AND payload IS ? AND fetched_at = ?
                            AND lease_token IS NULL
                        """,
                        (payload, int(metadata.terminal), started, key, seen[0], seen[1]),
                    )
            return cursor.rowcount == 1
        except (TypeError, sqlite3.Error) as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache save failed: %s", exc)
            return False

    def _fetched_at(self, key: str) -> float:
        """When ``key``'s stored value was fetched, or 0 when it has none or is unreadable."""
        try:
            with self._connect(self.THREAD_WAIT_S) as connection:
                row = connection.execute(
                    "SELECT fetched_at FROM github_metadata_v1 WHERE key = ?", (key,)
                ).fetchone()
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache read failed: %s", exc)
            return 0.0
        return float(row[0]) if row and row[0] else 0.0

    def _back_off(self, key: str, now: float, token: str) -> None:
        try:
            with self._thread_writer() as connection:
                connection.execute(
                    """
                    UPDATE github_metadata_v1
                    SET lease_until = ?, lease_token = NULL
                    WHERE key = ? AND lease_token = ?
                    """,
                    (now + self.FAILURE_BACKOFF_S, key, token),
                )
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache backoff failed: %s", exc)

    def _release(self, key: str, token: str) -> None:
        """Give up a lease whose fetch never asked GitHub, without a back-off.

        Tried with a short wait of its own even once the file is busy: a lease left
        behind makes other callers wait out ``LEASE_S`` for a fetch nobody makes (#5198).
        """
        try:
            with (
                self._writing(self.RELEASE_WAIT_S, budgeted=False) as wait,
                self._connect(wait, budgeted=False) as connection,
            ):
                connection.execute(
                    """
                    UPDATE github_metadata_v1 SET lease_until = 0, lease_token = NULL
                    WHERE key = ? AND lease_token = ?
                    """,
                    (key, token),
                )
        except sqlite3.Error as exc:
            self._discard_connection()
            log.debug("GitHub metadata cache release failed: %s", exc)

    async def resolve(
        self,
        key: str,
        fetch: Callable[[], Awaitable[GitHubMetadata | None]],
        *,
        force: bool = False,
        fresh_after: float | None = None,
        now: float | None = None,
        ignore_backoff: bool = False,
    ) -> GitHubLookup:
        """Resolve ``key``, refreshing it once across all sharing processes.

        ``fetch`` returns ``None`` only when GitHub is unavailable, and
        ``NOT_FETCHED`` when it decided not to ask.  A successful negative lookup is
        represented by ``GitHubMetadata(None)``.
        ``ignore_backoff`` fetches through a failed fetch's back-off, never through
        another process's live lease (#3344).
        """
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            results = await self.resolve_many(
                [(key, fetch)],
                force=force,
                fresh_after=fresh_after,
                now=now,
                max_refreshes=1,
                ignore_backoff=ignore_backoff,
            )
            return results[key]

    async def resolve_many(
        self,
        requests: list[
            tuple[str, Callable[[], Awaitable[GitHubMetadata | None]]]
        ],
        *,
        force: bool = False,
        fresh_after: float | None = None,
        now: float | None = None,
        max_refreshes: int | None = None,
        ignore_backoff: bool = False,
    ) -> dict[str, GitHubLookup]:
        """Resolve a batch while optionally bounding its actual GitHub calls.

        Every SQLite statement runs in a worker thread, never on the event loop (#3739):
        the file is shared across processes in rollback-journal mode, so one claim or store
        can wait up to its busy timeout and each commit syncs to disk. A Work page's map
        re-reading its 25 rows on the loop stalled every request for up to 2.8 s."""
        checked_at = time.time() if now is None else now
        results: dict[str, GitHubLookup] = {}
        claimed: list[
            tuple[
                str,
                Callable[[], Awaitable[GitHubMetadata | None]],
                GitHubLookup,
                str,
            ]
        ] = []
        for key, fetch in dict(requests).items():
            if max_refreshes is not None and len(claimed) >= max_refreshes:
                results[key] = await asyncio.to_thread(self.peek, key)
                continue
            token, cached = await asyncio.to_thread(
                self._claim,
                key,
                force=force,
                fresh_after=fresh_after,
                now=checked_at,
                ignore_backoff=ignore_backoff,
            )
            if token is not None:
                claimed.append((key, fetch, cached, token))
            else:
                results[key] = cached

        async def finish(
            key: str,
            fetch: Callable[[], Awaitable[GitHubMetadata | None]],
            cached: GitHubLookup,
            token: str,
        ) -> tuple[str, GitHubLookup]:
            # Without a lease, note the row as it stands before fetching: the answer may
            # replace only that row, never one a webhook revised or expired meanwhile.
            seen = await asyncio.to_thread(self._row_version, key) if not token else None
            metadata = await fetch()
            if metadata is NOT_FETCHED:
                # The caller decided not to ask GitHub after all (a gate refused it):
                # nothing failed, so the key gets no back-off (#5198).
                if token:
                    await asyncio.to_thread(self._release, key, token)
                return (key, cached)
            if metadata is None:
                await asyncio.to_thread(self._back_off, key, checked_at, token)
                return (key, cached)
            if not token:
                # The claim timed out on a busy file, so no row holds our lease. Keep
                # GitHub's answer anyway: dropping it left the next peek with nothing, a
                # spent fetch shown as "not cached" (#3914).
                if seen is not _UNREAD:
                    await asyncio.to_thread(self._store_unleased, key, metadata, checked_at, seen)
                return (key, GitHubLookup(metadata.value, True, True, age_s=0.0))
            stands = await asyncio.to_thread(self._store, key, metadata, checked_at, token)
            if stands is _UNREAD:
                # Our lease ran out mid-fetch, or a notice took it. A result stored later
                # wins; otherwise the newer of the row and our answer, since handing back an
                # empty or older row turned an answer into "GitHub did not answer" or a stale
                # value (#3344, #3347 review).
                current = await asyncio.to_thread(self.peek, key)
                if await asyncio.to_thread(self._fetched_at, key) > checked_at:
                    return (key, current)
                stands = newest(current.value, metadata.value)
            return (key, GitHubLookup(stands, True, True, age_s=0.0))

        if claimed:
            refreshed = await asyncio.gather(
                *(
                    finish(key, fetch, cached, token)
                    for key, fetch, cached, token in claimed
                )
            )
            results.update(refreshed)
        return results
