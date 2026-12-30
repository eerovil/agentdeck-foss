"""The loop that keeps the shared issue/pull cache warm (#1115)."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck import github_silence
from agentdeck.git_context import GitContextResolver
from agentdeck.github_cache import GitHubMetadata, GitHubMetadataCache
from agentdeck.issue_context import _PULL_FIELDS_TAG, IssueResolver
from agentdeck.issue_refresh import IssueRefreshService

# This file is the refresher's own test: let it actually refresh (see conftest).
pytestmark = pytest.mark.issue_refresh


class _Resolver:
    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail
        self.called = asyncio.Event()
        self.called_again = asyncio.Event()

    async def resolve(self, *, force: bool = False):
        self.calls += 1
        self.called.set()
        if self.calls > 1:
            self.called_again.set()
        if self.fail:
            raise RuntimeError("GitHub is unreachable")
        return object()


@pytest.mark.asyncio
async def test_it_refreshes_before_its_first_sleep():
    """A web restart is when the operator is most likely to be looking at the
    front page, so an interval-first loop would show them the old cache."""
    resolver = _Resolver()
    service = IssueRefreshService(resolver, interval_s=3600.0)
    service.start()
    try:
        await asyncio.wait_for(resolver.called.wait(), timeout=2.0)
    finally:
        await service.stop()
    assert resolver.calls == 1


@pytest.mark.asyncio
async def test_a_failed_refresh_does_not_kill_the_loop():
    """GitHub being unreachable costs freshness, not the refresher."""
    resolver = _Resolver(fail=True)
    service = IssueRefreshService(resolver, interval_s=0.01)
    service.start()
    try:
        # Wait for the second call itself: a busy host can spend any fixed sleep
        # on logging the first failure (#4677).
        await asyncio.wait_for(resolver.called_again.wait(), timeout=10.0)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_a_zero_interval_turns_it_off():
    """The operator switching it off is not a busy loop to guess a default for."""
    resolver = _Resolver()
    service = IssueRefreshService(resolver, interval_s=0)
    assert service.enabled is False
    service.start()
    await asyncio.sleep(0.05)
    await service.stop()
    assert resolver.calls == 0


@pytest.mark.asyncio
async def test_stopping_before_it_started_is_harmless():
    service = IssueRefreshService(_Resolver(), interval_s=60.0)
    await service.stop()


# --- the rounds' small duties (#6840) -----------------------------------------------------------

HOUR = 3600.0
DAY = 24 * HOUR


def _held(cache, key, age_s, value=None, *, terminal=False, leased=False):
    cache.offer(key, GitHubMetadata(value or {"state": "open"}, terminal=terminal))
    now = time.time()
    with cache._connect() as connection:
        connection.execute(
            "UPDATE github_metadata_v1 SET fetched_at = ?, lease_until = ? WHERE key = ?",
            (now - age_s, now + 60 if leased else 0, key),
        )


@pytest.fixture
def resolver(tmp_path):
    return IssueResolver(
        poller_root=tmp_path, metadata_cache=GitHubMetadataCache(tmp_path / "cache.sqlite3")
    )


@pytest.fixture
def asked(monkeypatch):
    """The pull requests read from GitHub; every read fails, so no row moves."""
    asked: list[tuple[str, int]] = []

    async def refresh_pulls(self, refs, *, limit):
        asked.extend(list(refs)[:limit])
        return 0

    monkeypatch.setattr(GitContextResolver, "refresh_pulls", refresh_pulls)
    return asked


async def test_quiet_open_pull_requests_are_read_again_longest_unread_first(resolver, asked):
    """B6: only those unread for an hour, a few a round, and one that cannot be read waits an
    hour so that it never keeps the others from their turn."""
    cache = resolver._metadata
    _held(cache, "pr-ref:v1:o/r:1", 59 * 60)
    _held(cache, "pr-ref:v1:o/r:2", 61 * 60)
    _held(cache, "pr-ref:v1:o/r:3", 600 * 60)
    _held(cache, "pr-ref:v1:o/r:4", 900 * 60, {"state": "merged"}, terminal=True)
    for number in range(10, 18):
        _held(cache, f"pr-ref:v1:o/r:{number}", 120 * 60 + number)
    told: list[int] = []
    service = IssueRefreshService(resolver, interval_s=600.0, on_pulls=lambda: told.append(1))

    await service.read_quiet_pulls()
    assert asked == [("o/r", n) for n in (3, 17, 16, 15, 14, 13, 12, 11)]
    asked.clear()
    await service.read_quiet_pulls()
    assert asked == [("o/r", 10), ("o/r", 2)]
    asked.clear()
    await service.read_quiet_pulls()
    assert asked == [] and told == [1, 1]
    service._asked = {key: at - HOUR for key, at in service._asked.items()}
    await service.read_quiet_pulls()
    assert asked[0] == ("o/r", 3)


async def test_old_answers_go_and_everything_else_stays(resolver):
    """B7: a week after it was read, and only the forms the clean-up names."""
    cache = resolver._metadata
    current = f"pull-list:v1:{_PULL_FIELDS_TAG}:o/r"
    old, new = 7 * DAY + HOUR, 7 * DAY - HOUR
    gone = ("gh-shim:v1:a", "gh-shim:v2:a", "pr-branch:v1:a", "issue-list:v2:a",
            "sub-issues:v1:a", "issue-thread:v1:a", "pr-merge-checks:v2:a",
            "pull-list:v1:0000aaaa:o/r")  # fmt: skip
    for key in gone:
        _held(cache, key, old)
    kept = ("issue:v1:o/r#1", "pr-ref:v1:o/r:1", "issue-list:v1:o/r", "sub-issues:v2:o/r#1",
            "gh-shim:v3:a", "nobody-listed:v1:a", current)  # fmt: skip
    for key in kept:
        _held(cache, key, 90 * DAY)
    _held(cache, "gh-shim:v1:young", new)
    _held(cache, "gh-shim:v1:asked-now", old, leased=True)

    await IssueRefreshService(resolver, interval_s=600.0).clean_up()

    with cache._connect() as connection:
        left = {key for (key,) in connection.execute("SELECT key FROM github_metadata_v1")}
    assert left == {*kept, "gh-shim:v1:young", "gh-shim:v1:asked-now"}


async def test_the_clean_up_runs_once_a_day():
    runs: list[int] = []
    service = IssueRefreshService(
        SimpleNamespace(clean_up=lambda: runs.append(1) or 0), interval_s=600.0
    )
    await service.clean_up()
    await service.clean_up()
    assert runs == [1]
    service._cleaned_at -= DAY
    await service.clean_up()
    assert runs == [1, 1]


async def test_one_failing_duty_never_stops_the_others():
    done = asyncio.Event()

    def clean_up():
        loop.call_soon_threadsafe(done.set)
        return 0

    async def broken(**_):
        raise RuntimeError("locked")

    loop = asyncio.get_running_loop()
    resolver = _Resolver(fail=True)
    resolver.refresh_quiet_pulls, resolver.clean_up = broken, clean_up
    service = IssueRefreshService(resolver, interval_s=3600.0)
    service.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=5.0)
    finally:
        await service.stop()


NOON = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _at(minutes):
    return NOON + timedelta(minutes=minutes)


@pytest.fixture
def silent(monkeypatch):
    monkeypatch.setattr(github_silence, "_silent", {})


def test_a_change_without_its_notice_is_told_once_until_a_notice_comes(silent, caplog):
    """B8: the last notice at 12:32 and a comment at 12:44, as on a real day of silence."""

    def check(now, *changes, heard=32):
        rows = [_at(minute).isoformat().replace("+00:00", "Z") for minute in changes]
        return github_silence.check("o/r", rows, _at(heard), _at(now))

    assert not check(53, 20, 44)  # nine minutes: its notice may still come
    assert check(54, 20, 44)
    (silence,) = github_silence.silences()
    assert (silence.repository, silence.heard, silence.changed) == ("o/r", _at(32), _at(44))
    # Later changes keep it, and it is reported once.
    assert not check(90, 20, 88)
    assert github_silence.silences() == (silence,)
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    # A notice came: over.
    assert check(100, 20, 88, heard=95)
    assert github_silence.silences() == ()


def test_steady_changes_do_not_put_the_alarm_off(silent):
    changes = [_at(minute).isoformat() for minute in range(40, 61, 5)]
    assert github_silence.check("o/r", changes, _at(32), _at(60))


@pytest.mark.parametrize(
    ("changed", "heard"),
    [
        (_at(0), _at(0) + timedelta(seconds=4)),  # its notice came seconds later
        (_at(0), _at(0) - timedelta(seconds=50)),  # the clocks differ
        (_at(0) - timedelta(days=7), _at(1) - timedelta(days=7)),  # a week with nothing new
        (_at(0), None),  # never sent one: never set up to
    ],
)
def test_a_quiet_or_unwatched_repository_is_no_silence(silent, changed, heard):
    rows = [changed.isoformat(), None, "nonsense"]
    assert not github_silence.check("o/r", rows, heard, _at(600))
    assert github_silence.silences() == ()


async def test_the_lists_and_the_log_file_tell_of_a_silence(resolver, silent, tmp_path):
    """The real rows and the real log path, whose case may differ from the configured name."""
    resolver.read_board = lambda: SimpleNamespace(issue_repositories=("o/r", "o/new"))
    changed = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    rows = [{"number": 1, "updatedAt": changed}]
    resolver._metadata.offer(resolver._pull_cache_key("o/r"), GitHubMetadata(rows))
    resolver._metadata.offer("issue-list:v1:o/new", GitHubMetadata(rows))
    log_file = tmp_path / "hooks" / "O" / "R.jsonl"
    log_file.parent.mkdir(parents=True)
    log_file.write_text(json.dumps({"event": "push"}) + "\n")
    os.utime(log_file, (time.time() - HOUR,) * 2)
    told: list[int] = []
    service = IssueRefreshService(
        resolver, interval_s=600.0, notices=tmp_path / "hooks", on_silence=lambda: told.append(1)
    )

    await service.check_silence()
    await service.check_silence()
    assert [item.repository for item in github_silence.silences()] == ["o/r"] and told == [1]
    os.utime(log_file)
    await service.check_silence()
    assert github_silence.silences() == () and told == [1, 1]
