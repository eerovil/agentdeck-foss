from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentdeck.github_cache import (
    NOT_FETCHED,
    Drop,
    GitHubMetadata,
    GitHubMetadataCache,
    Offer,
    Revise,
)
from agentdeck.sqlite_open import wait_allowance


async def test_open_value_is_shared_for_five_minutes_and_force_bypasses_ttl(tmp_path):
    path = tmp_path / "github.sqlite3"
    first = GitHubMetadataCache(path)
    second = GitHubMetadataCache(path)
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"state": "open", "title": f"value {calls}"})

    initial = await first.resolve("issue:v1:o/r#1", fetch, now=1000.0)
    shared = await second.resolve("issue:v1:o/r#1", fetch, now=1299.0)
    forced = await second.resolve("issue:v1:o/r#1", fetch, now=1300.0, force=True)

    assert initial.value == {"state": "open", "title": "value 1"}
    assert shared.value == initial.value
    assert shared.refreshed is False
    assert forced.value == {"state": "open", "title": "value 2"}
    assert calls == 2


async def test_manual_refresh_boundary_deduplicates_same_key(tmp_path):
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"title": f"value {calls}"})

    first = await cache.resolve(
        "pr-ref:v1:o/r:1",
        fetch,
        force=True,
        fresh_after=2000.0,
        now=2001.0,
    )
    reused = await cache.resolve(
        "pr-ref:v1:o/r:1",
        fetch,
        force=True,
        fresh_after=2000.0,
        now=2002.0,
    )

    assert first.value == reused.value
    assert calls == 1


async def test_cross_instance_lease_prevents_duplicate_refresh(tmp_path):
    path = tmp_path / "github.sqlite3"
    first = GitHubMetadataCache(path)
    second = GitHubMetadataCache(path)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_fetch():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return GitHubMetadata({"title": "one fetch"})

    first_task = asyncio.create_task(
        first.resolve("pr-ref:v1:o/r:2", slow_fetch, now=2000.0)
    )
    await started.wait()
    competing = await second.resolve("pr-ref:v1:o/r:2", slow_fetch, now=2000.0)
    release.set()
    resolved = await first_task

    assert calls == 1
    assert competing.value is None
    assert competing.complete is False
    assert resolved.value == {"title": "one fetch"}


async def test_expired_lease_owner_cannot_overwrite_newer_result(tmp_path):
    path = tmp_path / "github.sqlite3"
    slow = GitHubMetadataCache(path)
    takeover = GitHubMetadataCache(path)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fetch():
        started.set()
        await release.wait()
        return GitHubMetadata({"title": "late"})

    async def current_fetch():
        return GitHubMetadata({"title": "current"})

    slow_task = asyncio.create_task(
        slow.resolve("pr-ref:v1:o/r:5", slow_fetch, now=6000.0)
    )
    await started.wait()
    current = await takeover.resolve(
        "pr-ref:v1:o/r:5", current_fetch, now=6000.0 + slow.LEASE_S + 1
    )
    release.set()
    late = await slow_task

    assert current.value == {"title": "current"}
    assert late.value == current.value
    assert slow.peek("pr-ref:v1:o/r:5").value == current.value


async def test_a_fetch_that_outlived_its_lease_still_returns_its_answer(tmp_path):
    """Its lease was taken over by a fetch still running: nothing newer is stored (#3344).

    The row holds an older answer, which must not replace the one just fetched (#3347 review).
    """
    path = tmp_path / "github.sqlite3"
    slow = GitHubMetadataCache(path)
    takeover = GitHubMetadataCache(path)

    async def old_fetch():
        return GitHubMetadata({"title": "old"})

    await slow.resolve("pr-ref:v1:o/r:6", old_fetch, now=7000.0 - slow.OPEN_TTL_S - 1)
    started = asyncio.Event()
    release = asyncio.Event()
    taken = asyncio.Event()

    async def slow_fetch():
        started.set()
        await release.wait()
        return GitHubMetadata({"title": "late"})

    async def stuck_fetch():
        taken.set()
        await asyncio.Event().wait()

    slow_task = asyncio.create_task(slow.resolve("pr-ref:v1:o/r:6", slow_fetch, now=7000.0))
    await started.wait()
    stuck = asyncio.create_task(
        takeover.resolve("pr-ref:v1:o/r:6", stuck_fetch, now=7000.0 + slow.LEASE_S + 1)
    )
    await taken.wait()
    release.set()
    late = await slow_task
    stuck.cancel()

    assert late.value == {"title": "late"}


async def test_a_key_says_whether_it_is_leased_or_backing_off(tmp_path):
    path = tmp_path / "github.sqlite3"
    cache = GitHubMetadataCache(path)
    other = GitHubMetadataCache(path)
    calls = 0

    async def fails():
        nonlocal calls
        calls += 1
        return None

    async def succeeds():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"title": "fetched"})

    await cache.resolve("issue:v1:o/r#7", fails, now=time.time())
    backed_off = await other.resolve("issue:v1:o/r#7", succeeds)
    assert (backed_off.value, backed_off.reason, calls) == (None, "backoff", 1)
    assert backed_off.failed_s is not None and backed_off.failed_s < 5

    through = await other.resolve("issue:v1:o/r#7", succeeds, ignore_backoff=True)
    assert (through.value, calls) == ({"title": "fetched"}, 2)

    token, _ = cache._claim("issue:v1:o/r#8", force=False, fresh_after=None, now=time.time())
    leased = await other.resolve("issue:v1:o/r#8", succeeds, ignore_backoff=True)
    assert (leased.value, leased.reason, calls) == (None, "leased", 2)


def test_waiting_on_a_lease_serves_the_other_fetch_or_gives_up(tmp_path):
    path = tmp_path / "github.sqlite3"
    cache = GitHubMetadataCache(path)
    other = GitHubMetadataCache(path)
    now = time.time()
    token, _ = cache._claim("issue:v1:o/r#9", force=False, fresh_after=None, now=now)
    ticks = iter(range(100))

    def store_then_sleep(_seconds):
        if next(ticks) == 2:
            cache._store("issue:v1:o/r#9", GitHubMetadata({"title": "theirs"}), now, token)

    served = other.wait_for("issue:v1:o/r#9", 15.0, sleep=store_then_sleep, clock=lambda: 0.0)
    assert (served.value, served.reason) == ({"title": "theirs"}, "")

    cache._claim("issue:v1:o/r#10", force=False, fresh_after=None, now=time.time())
    clock = iter([0.0, 1.0, 20.0])
    gave_up = other.wait_for(
        "issue:v1:o/r#10", 15.0, sleep=lambda _s: None, clock=lambda: next(clock)
    )
    assert (gave_up.value, gave_up.reason) == (None, "leased")


async def test_transient_failure_preserves_trusted_stale_value(tmp_path):
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")

    async def succeeds():
        return GitHubMetadata({"state": "open", "title": "trusted"})

    async def fails():
        return None

    await cache.resolve("issue:v1:o/r#3", succeeds, now=3000.0)
    stale = await cache.resolve("issue:v1:o/r#3", fails, now=3301.0)
    backed_off = await cache.resolve("issue:v1:o/r#3", fails, now=3302.0)

    assert stale.value == {"state": "open", "title": "trusted"}
    assert stale.complete is False
    assert backed_off.value == stale.value
    assert backed_off.complete is False


async def test_terminal_value_uses_long_ttl(tmp_path):
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"state": "closed"}, terminal=True)

    await cache.resolve("issue:v1:o/r#4", fetch, now=4000.0)
    result = await cache.resolve("issue:v1:o/r#4", fetch, now=4500.0)

    assert result.value == {"state": "closed"}
    assert calls == 1


async def test_terminal_value_is_not_refetched_on_an_hourly_timer(tmp_path):
    """A merged PR is finished, so elapsed hours must not re-read it.

    The deck keeps every pull request and issue it has ever seen, so an hourly
    terminal TTL turns accumulated history into a permanent bill against a
    shared 5000/hour budget (#1394).
    """
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"state": "closed"}, terminal=True)

    await cache.resolve("pr-ref:v1:o/r:9", fetch, now=1000.0)
    hours_later = 1000.0 + 6 * 3600.0
    result = await cache.resolve("pr-ref:v1:o/r:9", fetch, now=hours_later)

    assert calls == 1
    assert result.value == {"state": "closed"}
    assert result.complete is True
    assert cache.is_fresh("pr-ref:v1:o/r:9", now=hours_later) is True


async def test_a_closed_issue_reopened_outside_the_host_is_seen_after_the_ttl(tmp_path):
    """An external reopen has no local write to invalidate the key (#1395).

    The shim only invalidates state changes this host caused, so a permanently
    fresh terminal value would leave a stale ``closed`` authoritative for ever.
    Here the backing GitHub state flips to open without anything touching
    ``invalidate``, and the bounded terminal TTL is what eventually notices.
    """
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    github_state = {"state": "closed"}
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata(
            dict(github_state), terminal=github_state["state"] == "closed"
        )

    closed_at = 1000.0
    first = await cache.resolve("issue:v1:o/r#12", fetch, now=closed_at)
    assert first.value == {"state": "closed"}

    # Reopened straight in GitHub: no shim write, so no invalidation.
    github_state["state"] = "open"

    inside_ttl = closed_at + cache.TERMINAL_TTL_S - 1
    held = await cache.resolve("issue:v1:o/r#12", fetch, now=inside_ttl)
    assert held.value == {"state": "closed"}
    assert calls == 1

    past_ttl = closed_at + cache.TERMINAL_TTL_S + 1
    assert cache.is_fresh("issue:v1:o/r#12", now=past_ttl) is False
    observed = await cache.resolve("issue:v1:o/r#12", fetch, now=past_ttl)

    assert calls == 2
    assert observed.value == {"state": "open"}
    assert observed.refreshed is True


async def test_open_value_still_expires_on_its_short_ttl(tmp_path):
    """The day-long terminal TTL must not leak into things that still move."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"state": "open"}, terminal=False)

    await cache.resolve("pr-ref:v1:o/r:10", fetch, now=1000.0)
    await cache.resolve("pr-ref:v1:o/r:10", fetch, now=1000.0 + cache.OPEN_TTL_S + 1)

    assert calls == 2


async def test_a_forced_refresh_still_re_reads_a_terminal_value(tmp_path):
    """A day of freshness is not a day of waiting: a manual refresh reads live.

    A reopen the TTL has not reached yet is exactly the case the operator's
    explicit refresh has to remain a way through.
    """
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return GitHubMetadata({"state": "closed"}, terminal=True)

    await cache.resolve("issue:v1:o/r#11", fetch, now=1000.0)
    await cache.resolve("issue:v1:o/r#11", fetch, now=1100.0, force=True)

    assert calls == 2


async def test_batch_bounds_actual_refreshes_but_reuses_fresh_entries(tmp_path):
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    calls = []

    def request(key):
        async def fetch():
            calls.append(key)
            return GitHubMetadata({"key": key})

        return (key, fetch)

    requests = [request(f"issue:v1:o/r#{number}") for number in range(4)]
    first = await cache.resolve_many(requests, now=5000.0, max_refreshes=2)
    second = await cache.resolve_many(requests, now=5001.0, max_refreshes=2)

    assert len([result for result in first.values() if result.refreshed]) == 2
    assert len([result for result in second.values() if result.refreshed]) == 2
    assert calls == [
        "issue:v1:o/r#0",
        "issue:v1:o/r#1",
        "issue:v1:o/r#2",
        "issue:v1:o/r#3",
    ]


async def test_reads_reuse_one_connection_per_thread(tmp_path, monkeypatch):
    """A session card asks for its issue badge on every render (#1088).

    Each of those reads used to open a fresh SQLite connection on the event
    loop; a single scan did several hundred. Reuse is per thread because a
    connection may not cross threads, and the cross-process lease in the file is
    untouched.
    """
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")

    async def fetch():
        return GitHubMetadata({"state": "open", "title": "t"})

    await cache.resolve("issue:v1:o/r#1", fetch, now=1000.0)

    opens = 0
    real_connect = sqlite3.connect

    def counting_connect(*args, **kwargs):
        nonlocal opens
        opens += 1
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    for _ in range(20):
        assert cache.peek("issue:v1:o/r#1").value == {"state": "open", "title": "t"}

    assert opens == 0

    def in_another_thread() -> int:
        cache.peek("issue:v1:o/r#1")
        return opens

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(in_another_thread).result() == 1


def test_every_instance_on_one_file_shares_the_threads_connection(tmp_path):
    """The web's nine instances held up to nine connections in each thread (#6398)."""
    path = tmp_path / "github.sqlite3"
    (tmp_path / "link").symlink_to(tmp_path)
    first = GitHubMetadataCache(path)
    second = GitHubMetadataCache(tmp_path / "link" / "github.sqlite3")
    other = GitHubMetadataCache(tmp_path / "other.sqlite3")
    assert first.offer("k", GitHubMetadata("v"))

    here = first._connect()
    assert second._connect() is here
    assert other._connect() is not here
    assert other.peek("k").value is None
    with ThreadPoolExecutor(max_workers=1) as pool:
        there = pool.submit(first._connect).result()
        assert there is not here
        assert pool.submit(second._connect).result() is there

    # A connection that broke under one instance is dropped for them all.
    here.close()
    assert first.peek("k").value is None
    assert second.peek("k").value == "v"
    assert first._connect() is second._connect() is not here

    # With its last instance gone, a file's connections are let go (#6395).
    kept = weakref.ref(first._connections)
    del first
    assert kept() is not None
    del second
    assert kept() is None


async def test_resolving_never_touches_sqlite_on_the_event_loop(tmp_path):
    """#3739: the shared file is in rollback-journal mode, so a claim can wait out another
    process's write and each store syncs to disk. On the loop, a map's 25 re-reads stalled
    every page for up to 2.8 s; each statement now runs in a worker thread.

    Off the loop a statement waits out a slow disk instead of losing the write: one
    commit took 14 s (#4144), and a store that gave up at two seconds left the next
    read saying "not cached" (#4206). A read on the loop still gives up at two."""
    import threading

    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    loop_thread = threading.get_ident()
    seen, waits = [], set()
    for name in ("_claim", "_store", "_back_off"):
        real = getattr(cache, name)

        def spy(*args, _real=real, _name=name, **kwargs):
            seen.append((_name, threading.get_ident() != loop_thread))
            try:
                return _real(*args, **kwargs)
            finally:
                handle = cache._connect(cache.THREAD_WAIT_S)
                waits.add(handle.execute("PRAGMA busy_timeout").fetchone()[0])

        setattr(cache, name, spy)

    async def found():
        return GitHubMetadata({"title": "t"})

    async def failed():
        return None

    await cache.resolve("issue:v1:o/r#1", found, now=1000.0)
    await cache.resolve("issue:v1:o/r#2", failed, now=1000.0)
    assert sorted(seen) == [
        ("_back_off", True),
        ("_claim", True),
        ("_claim", True),
        ("_store", True),
    ]
    assert waits == {int(GitHubMetadataCache.THREAD_WAIT_S * 1000)}
    cache.peek("issue:v1:o/r#1")
    on_loop = cache._connect().execute("PRAGMA busy_timeout").fetchone()[0]
    assert on_loop == int(GitHubMetadataCache.LOOP_WAIT_S * 1000)


async def test_a_claim_that_timed_out_still_keeps_the_fetched_answer(tmp_path):
    """#3914: under load a claim waited out its busy timeout on another thread's write,
    fetched without a lease, and threw the answer away, so the next peek said "not
    cached" for a list GitHub had just returned."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    real_claim = cache._claim

    def locked_claim(key, **kwargs):
        # What `_claim` returns once "database is locked" outlasts the busy timeout.
        blocker = sqlite3.connect(cache.path, timeout=0)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            cache._connect(cache.THREAD_WAIT_S).execute("PRAGMA busy_timeout = 0")
            return real_claim(key, **kwargs)
        finally:
            blocker.rollback()
            blocker.close()

    cache._claim = locked_claim

    async def fetch():
        return GitHubMetadata([{"number": 990}])

    lookup = await cache.resolve("pull-list:v1:o/r", fetch)

    assert lookup.value == [{"number": 990}]
    peeked = cache.peek("pull-list:v1:o/r")
    assert peeked.value == [{"number": 990}]
    assert peeked.complete is True

    # Such a fetch never replaces what landed while it was out (#3917 review): a
    # webhook's newer row, or another fetch's live lease, stays as it is.
    async def outrun_by_a_webhook():
        cache.offer("pull-list:v1:o/r", GitHubMetadata([{"number": 991}]))
        return GitHubMetadata([{"number": 990}])

    await cache.resolve("pull-list:v1:o/r", outrun_by_a_webhook, force=True)
    assert cache.peek("pull-list:v1:o/r").value == [{"number": 991}]

    # A revise keeps the row's age and an expire only ages it; neither may be undone.
    async def outrun_by_a_revise():
        cache.revise("pull-list:v1:o/r", [{"number": 992}])
        return GitHubMetadata([{"number": 990}])

    await cache.resolve("pull-list:v1:o/r", outrun_by_a_revise, force=True)
    assert cache.peek("pull-list:v1:o/r").value == [{"number": 992}]

    async def outrun_by_an_expire():
        cache.expire("pull-list:v1:o/r")
        return GitHubMetadata([{"number": 990}])

    await cache.resolve("pull-list:v1:o/r", outrun_by_an_expire, force=True)
    expired = cache.peek("pull-list:v1:o/r")
    assert (expired.value, expired.complete) == ([{"number": 992}], False)

    # With nothing written meanwhile, an expired row is the one the answer replaces.
    await cache.resolve("pull-list:v1:o/r", fetch)
    assert cache.peek("pull-list:v1:o/r").value == [{"number": 990}]

    other = GitHubMetadataCache(cache.path)

    async def outrun_by_a_lease():
        other._claim("issue:v1:o/r#1", force=False, fresh_after=None, now=time.time())
        return GitHubMetadata({"title": "older"})

    await cache.resolve("issue:v1:o/r#1", outrun_by_a_lease)
    token, held = other._claim("issue:v1:o/r#1", force=False, fresh_after=None, now=time.time())
    assert (token, held.reason, held.value) == (None, "leased", None)

    # A lease past its time still belongs to a fetch that may store a newer answer.
    slow = {}

    async def outrun_by_a_slow_fetch():
        long_ago = time.time() - other.LEASE_S - 60
        slow["token"], _ = other._claim(
            "pull-list:v1:o/r", force=True, fresh_after=None, now=long_ago
        )
        return GitHubMetadata([{"number": 989}])

    await cache.resolve("pull-list:v1:o/r", outrun_by_a_slow_fetch, force=True)
    assert slow["token"]
    assert cache.peek("pull-list:v1:o/r").value == [{"number": 990}]
    newer = GitHubMetadata([{"number": 993}])
    assert other._store("pull-list:v1:o/r", newer, time.time(), slow["token"])
    assert cache.peek("pull-list:v1:o/r").value == [{"number": 993}]


async def test_writers_in_one_process_queue_instead_of_timing_out(tmp_path):
    """#3914: two caches on one file share one write queue, so a claim made while the
    other is mid-write waits its turn instead of failing on SQLite's busy timeout."""
    import threading

    path = tmp_path / "github.sqlite3"
    writer, cache = GitHubMetadataCache(path), GitHubMetadataCache(path)
    assert writer._write_lock is cache._write_lock
    holding, done = threading.Event(), threading.Event()

    def other_write():
        with writer._writing():
            blocker = sqlite3.connect(path)
            blocker.execute("BEGIN IMMEDIATE")
            holding.set()
            time.sleep(0.05)
            blocker.rollback()
            blocker.close()
        done.set()

    real_claim, tokens = cache._claim, []

    def impatient_claim(key, **kwargs):
        # SQLite alone would fail at once.
        cache._connect(cache.THREAD_WAIT_S).execute("PRAGMA busy_timeout = 0")
        result = real_claim(key, **kwargs)
        tokens.append(result[0])
        return result

    cache._claim = impatient_claim

    async def fetch():
        return GitHubMetadata([{"number": 990}])

    thread = threading.Thread(target=other_write)
    thread.start()
    holding.wait()
    await cache.resolve("pull-list:v1:o/r", fetch)
    thread.join()

    assert done.is_set()
    assert tokens and tokens[0]  # a real lease, not the failed-claim fallback
    assert cache.peek("pull-list:v1:o/r").value == [{"number": 990}]


async def test_a_sqlite_failure_throws_the_reused_handle_away(tmp_path):
    """A failed statement can leave the handle mid-transaction.

    Before reuse each caller opened its own connection, so an error could not
    outlive the call. Dropping the handle keeps that true.
    """
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")

    async def fetch():
        return GitHubMetadata({"title": "t"})

    await cache.resolve("issue:v1:o/r#1", fetch, now=1000.0)
    poisoned = cache._connect()
    poisoned.close()  # every later statement on this handle now raises

    assert cache.peek("issue:v1:o/r#1").value is None  # the failed read
    assert cache._connect() is not poisoned
    assert cache.peek("issue:v1:o/r#1").value == {"title": "t"}  # recovered


async def test_a_lookup_carries_how_old_its_value_is(tmp_path):
    """`complete` says "inside the TTL". A caller deciding whether an *absence*
    from the value is evidence needs to know how far outside it fell, because
    minutes past and days past are not the same claim (#1115)."""
    path = tmp_path / "github.sqlite3"
    cache = GitHubMetadataCache(path)

    async def fetch():
        return GitHubMetadata([{"number": 1}])

    refreshed = await cache.resolve("issue-list:v1:o/r", fetch)
    assert refreshed.age_s == 0.0

    peeked = cache.peek("issue-list:v1:o/r")
    assert peeked.complete is True
    assert peeked.age_s is not None and peeked.age_s < 60.0

    # Backdate the row: the value survives, and its age says why it is no longer
    # the answer to "what is open here".
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE github_metadata_v1 SET fetched_at = fetched_at - ?",
            (5 * 24 * 3600,),
        )
    rotten = GitHubMetadataCache(path).peek("issue-list:v1:o/r")
    assert rotten.value == [{"number": 1}]
    assert rotten.complete is False
    assert rotten.age_s is not None and rotten.age_s > 4 * 24 * 3600


async def test_a_missing_key_has_no_age(tmp_path):
    """No value, so no age — never a zero that reads as "just now"."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    assert cache.peek("issue-list:v1:o/missing").age_s is None


def test_an_update_decides_and_writes_with_the_file_locked(tmp_path):
    """#4876: read, compare and write are one transaction, so no other writer lands a row
    between a webhook's read and its write."""
    path = tmp_path / "github.sqlite3"
    cache = GitHubMetadataCache(path)
    key = "issue:v1:o/r#1"
    assert cache.update(key, lambda held: Revise({"n": 0})) == Revise({"n": 0})
    assert cache.peek(key).value is None  # a revise leaves an absent key absent

    def decide(held):
        assert held is None
        other = sqlite3.connect(path, timeout=0.05)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            with other:
                other.execute("DELETE FROM github_metadata_v1")
        other.close()
        return Offer(GitHubMetadata({"n": 1}, terminal=True))

    assert isinstance(cache.update(key, decide), Offer)
    assert cache.peek(key).value == {"n": 1}
    assert cache.update(key, lambda held: Revise({"n": held["n"] + 1})) is not None
    assert cache.update(key, lambda held: None) is None
    assert cache.peek(key).value == {"n": 2}
    assert cache.update(key, lambda held: Drop()) == Drop()
    assert cache.peek(key).value is None


def test_a_strict_read_or_write_says_it_failed_rather_than_no_row(tmp_path):
    """#4876: a webhook consumer must tell "no row" from "could not read or write", or it
    commits a batch whose writes never landed."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    key = "issue:v1:o/r#1"
    for strict_call in (
        lambda: cache.peek(key, strict=True),
        lambda: cache.expire(key, strict=True),
        lambda: cache.invalidate(key, strict=True),
        lambda: cache.update(key, lambda held: None),
    ):
        cache._connect(cache.THREAD_WAIT_S).close()  # every statement on it now raises
        with pytest.raises(sqlite3.Error):
            strict_call()
    cache._connect().close()
    assert cache.peek(key).value is None and cache.expire(key) is False
    assert cache.invalidate(key) == 0


def test_the_cache_file_moves_to_wal_once_it_can_and_keeps_full_sync_until_then(tmp_path):
    """#4894: in the old journal mode every write, from any process, held the event loop's
    reads for its disk syncs. A switch refused while another process reads is tried again
    later, not only when a cache object is built; until it lands, commits still sync."""
    path = tmp_path / "github.sqlite3"
    seed = GitHubMetadataCache(tmp_path / "seed.sqlite3")._connect()
    (schema,) = seed.execute("SELECT sql FROM sqlite_master WHERE type = 'table'").fetchone()
    sqlite3.connect(path).execute(schema).connection.commit()
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM github_metadata_v1").fetchall()  # another process reads
    cache = GitHubMetadataCache(path)
    connection = cache._connect()
    assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert connection.execute("PRAGMA synchronous").fetchone() == (2,)  # FULL, as before
    reader.rollback()
    cache._connect()
    assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)  # not yet
    cache._wal.last_try -= cache._wal.RETRY_S

    def fresh_handle():  # a new handle on another thread, and its sync mode
        handle = cache._connect()
        try:
            return handle.execute("PRAGMA synchronous").fetchone()
        finally:
            handle.close()  # it would otherwise keep the file open below

    cache._wal.guard.acquire()  # another thread is mid-switch: a new handle never waits
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(fresh_handle).result(timeout=5) == (2,)  # back at once, FULL
    finally:
        cache._wal.guard.release()
    assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    cache.peek("issue:v1:o/r#1")  # the retry it left is still due
    assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    assert connection.execute("PRAGMA synchronous").fetchone() == (1,)  # NORMAL
    assert connection.execute("PRAGMA busy_timeout").fetchone() == (2000,)
    with ThreadPoolExecutor(max_workers=1) as pool:  # another thread's handle follows it
        assert pool.submit(fresh_handle).result() == (1,)
    connection.close()
    raw = sqlite3.connect(path)  # the file is replaced in the old mode meanwhile
    assert raw.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    raw.close()
    cache._wal.last_try = time.monotonic()
    with ThreadPoolExecutor(max_workers=1) as pool:  # a new handle reads the file's own mode
        assert pool.submit(fresh_handle).result() == (2,)


def test_a_write_that_says_github_changed_reaches_the_disk_and_a_fetch_does_not_wait(tmp_path):
    """#4894: a power cut that undid an invalidation could bring back a day-fresh closed
    issue, so those writes commit under FULL; a fetched value commits under NORMAL."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    key = "issue:v1:o/r#1"
    statements: list[str] = []

    def traced(call):
        connection = cache._connect(cache.THREAD_WAIT_S)
        connection.set_trace_callback(statements.append)
        statements.clear()
        call()
        connection.set_trace_callback(None)
        return [s for s in statements if s.startswith("PRAGMA synchronous")]

    durable = ["PRAGMA synchronous = FULL", "PRAGMA synchronous = NORMAL"]
    assert traced(lambda: cache.invalidate(key, strict=True)) == durable
    assert traced(lambda: cache.expire(key, strict=True)) == durable
    offer = Offer(GitHubMetadata({"n": 1}))
    assert traced(lambda: cache.update(key, lambda held: offer)) == durable

    async def fetch():
        return GitHubMetadata({"n": 2})

    def resolve_here():
        cache._connect().set_trace_callback(statements.append)
        asyncio.run(cache.resolve("issue:v1:o/r#2", fetch, now=1000.0))

    assert traced(resolve_here) == []  # the fetch's claim and store keep NORMAL
    assert cache.peek("issue:v1:o/r#2").value == {"n": 2}
    for loop_write, synced in (
        (lambda: cache.offer(key, GitHubMetadata({"n": 3})), durable),  # a webhook's value
        (lambda: cache.revise(key, {"n": 4}), []),  # a derived link, written again next pass
    ):
        connection = cache._connect()
        connection.set_trace_callback(statements.append)
        statements.clear()
        loop_write()
        assert [s for s in statements if s.startswith("PRAGMA synchronous")] == synced
    assert cache.peek(key).value == {"n": 4}
    assert cache._connect().execute("PRAGMA synchronous").fetchone() == (1,)


def test_a_fetch_that_declines_leaves_no_back_off_and_a_locked_claim_serves_a_fresh_row(
    tmp_path,
):
    """#5198: a gate refusing inside the fetch is not GitHub failing, and a file locked by
    another writer still serves what it holds fresh instead of asking GitHub."""
    path = tmp_path / "github.sqlite3"
    cache = GitHubMetadataCache(path)
    key = "issue:v1:o/r#1"

    async def declined():
        # Another writer takes the file for a moment while the gate decides, after one
        # lock error already left this call no wait: the release still gets its own.
        briefly = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        briefly.execute("BEGIN IMMEDIATE")
        threading.Timer(0.1, briefly.execute, ("ROLLBACK",)).start()
        return NOT_FETCHED

    with wait_allowance(1.0) as allowance:
        allowance.saw(sqlite3.OperationalError("database is locked"))
        assert asyncio.run(cache.resolve(key, declined)).value is None

    async def fetched():
        return GitHubMetadata({"n": 1})

    # A back-off would have answered this without fetching.
    assert asyncio.run(cache.resolve(key, fetched)).value == {"n": 1}
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:

        async def never():
            raise AssertionError("a fresh row is served, not fetched")

        with wait_allowance(0.1) as allowance:
            lookup = asyncio.run(cache.resolve(key, never, force=True, fresh_after=0.0))
        assert lookup.value == {"n": 1} and allowance.busy
    finally:
        holder.execute("ROLLBACK")
        holder.close()



def test_an_invalidation_outside_the_shim_keeps_its_whole_wait_after_the_queue(tmp_path):
    """#5202 review: the deck's own invalidations wait out this process's write queue and
    then still give SQLite their whole wait, as before the shim's allowance."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    cache._write_lock.acquire()
    threading.Timer(0.05, cache._write_lock.release).start()
    with cache._writing(budgeted=False) as wait:
        assert wait == cache.LOOP_WAIT_S


# --- a notice against an answer (#6840) ---------------------------------------------------------


def _at(minute, **fields):
    return {"url": "u1", "updatedAt": f"2026-12-30T12:{minute:02}:00Z", **fields}


OPEN = {"state": "OPEN", "mergedAt": None}
MERGED = {"state": "MERGED", "mergedAt": "2026-12-30T12:05:00Z"}


@pytest.mark.parametrize(
    ("held", "answer", "stands"),
    [
        (_at(5, title="new"), _at(1, title="old"), "held"),
        (_at(1, title="old"), _at(5, title="new"), "answer"),
        (_at(5, title="a"), _at(5, title="b"), "answer"),
        (_at(5, title="a"), {"title": "b"}, "answer"),
        ({"title": "a"}, _at(5, title="b"), "answer"),
        (_at(5, **MERGED), _at(9, **OPEN), "held"),
        (_at(5, **MERGED), OPEN, "held"),
        (_at(5, state="closed", is_pr=True, merged=True), _at(9, **OPEN), "held"),
        (_at(5, **MERGED), _at(9, **MERGED), "answer"),
        (_at(5, state="closed"), _at(9, **OPEN), "answer"),  # reopened
    ],
)
async def test_the_newer_of_a_notice_and_an_answer_stands(tmp_path, held, answer, stands):
    """B1-B3: by GitHub's own time, whichever arrived last; a merge is final."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    key = "pr-ref:v1:o/r:1"
    cache.offer(key, GitHubMetadata(held))

    async def fetch():
        return GitHubMetadata(answer)

    found = await cache.resolve(key, fetch, force=True)
    assert found.value == cache.peek(key).value == {"held": held, "answer": answer}[stands]


@pytest.mark.parametrize("stale_already", [False, True])
@pytest.mark.parametrize(
    ("notice", "left"),
    [
        (lambda cache, key: cache.update(key, lambda held: Revise(_at(5))), _at(5)),
        (lambda cache, key: cache.offer(key, GitHubMetadata(_at(5))), _at(5)),
        (lambda cache, key: cache.update(key, lambda held: Drop()), None),
        (lambda cache, key: cache.expire(key), _at(1)),
        (lambda cache, key: cache.invalidate(key), None),
    ],
    ids=["revise", "offer", "drop", "expire", "invalidate"],
)
async def test_a_notice_lets_go_of_a_question_under_way(tmp_path, notice, left, stale_already):
    """B4: the late answer, here without a time to compare, does not write over it, and the
    next reader asks at once."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    key = "issue:v1:o/r#1"
    cache.offer(key, GitHubMetadata(_at(1)))
    if stale_already:
        cache.expire(key)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return GitHubMetadata({"title": "late"})

    async def fresh():
        return GitHubMetadata(_at(9))

    asking = asyncio.create_task(cache.resolve(key, slow, force=True))
    await started.wait()
    notice(cache, key)
    release.set()
    await asking
    assert cache.peek(key).value == left
    assert (await cache.resolve(key, fresh, force=True)).value == _at(9)


async def test_a_list_keeps_the_rows_that_are_newer_than_its_answer(tmp_path):
    """B5: item by item; which items there are is the answer's to say."""
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    key = "issue-list:v1:o/r"
    one, two, three = _at(5, title="one"), _at(1, url="u2"), _at(1, url="u3")
    cache.offer(key, GitHubMetadata([one, two, three]))
    changed = _at(3, url="u2", title="two")

    async def fetch():
        return GitHubMetadata([_at(1, title="old"), changed])

    await cache.resolve(key, fetch, force=True)
    assert cache.peek(key).value == [one, changed]
