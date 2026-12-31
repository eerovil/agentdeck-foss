"""The runtime's change feed (#2865): the web reads runtime state when it moved.

Driven through the real pieces — the runtime app's routes and a web-side client over an
in-process transport — and asserting the reaction, never seconds.
"""

from __future__ import annotations

import asyncio
import time

import httpx
from fastapi import FastAPI
from worker_harness import settle as _settle

from agentdeck import runtime_feed
from agentdeck.config import AppConfig
from agentdeck.runtime import create_runtime_app
from agentdeck.runtime_feed import (
    FEED,
    JOBS,
    LEGACY,
    ChangeCheck,
    ChangeFeed,
    RuntimeFeedClient,
)

#: Another part of the runtime's state than the jobs.
ITEM = "tokens"


async def test_a_held_read_is_answered_by_a_bump_and_names_what_moved():
    feed = ChangeFeed()
    first = await feed.wait(None, None, timeout=5)
    assert first["reset"] is True

    held = asyncio.create_task(feed.wait(first["revision"], first["epoch"], timeout=30))
    await _settle()
    assert not held.done()
    feed.bump(JOBS)
    answer = await asyncio.wait_for(held, 1)
    assert answer["changed"] == [JOBS] and answer["reset"] is False


async def test_a_read_from_another_runtime_is_a_reset():
    feed = ChangeFeed()
    feed.bump(JOBS)
    answer = await feed.wait(1, "an-older-runtime", timeout=30)
    assert answer["reset"] is True


async def test_a_keep_alive_with_nothing_changed_names_nothing():
    feed = ChangeFeed()
    answer = await feed.wait(0, feed.epoch, timeout=0.01)
    assert answer == {"epoch": feed.epoch, "revision": 0, "reset": False, "changed": []}


async def test_shutdown_answers_held_reads_at_once():
    feed = ChangeFeed()
    held = asyncio.create_task(feed.wait(0, feed.epoch, timeout=30))
    await _settle()
    feed.shutdown_soon()
    answer = await asyncio.wait_for(held, 1)
    assert answer["changed"] == []
    # And a read arriving during the shutdown is not held at all.
    assert (await asyncio.wait_for(feed.wait(0, feed.epoch, timeout=30), 1))["changed"] == []


async def test_a_check_bumps_only_when_its_projection_moves():
    values = {"a": 1, "b": 2}
    feed = ChangeFeed()
    feed.add_check(ChangeCheck("x", lambda: list(values), values.get))
    feed.mark("x", "a")
    assert feed.run_checks() == []
    values["a"] = 3
    feed.mark("x", "a")
    assert feed.run_checks() == ["x"]
    del values["b"]
    feed.mark("x")
    assert feed.run_checks() == ["x"]
    assert feed.revision == 2


def _runtime_app(tmp_path):
    cfg = AppConfig.model_validate(
        {
            "claude_workers": {"enabled": True, "state_dir": str(tmp_path / "workers")},
            "accounts": [
                {"provider": "claude_code", "label": "main", "config_dir": str(tmp_path)}
            ],
            "history": {"db_path": str(tmp_path / "deck.db")},
            "jobs": {"state_dir": str(tmp_path / "jobs")},
            "keyed_workers": {"state_dir": str(tmp_path / "keyed")},
        }
    )
    return create_runtime_app(cfg)


async def _changes_app(feed: ChangeFeed) -> FastAPI:
    app = FastAPI()

    @app.get(runtime_feed.CHANGES_PATH)
    async def changes(since: int | None = None, epoch: str | None = None, wait: float = 0):
        return await feed.wait(since, epoch, min(wait, 5))

    return app


async def test_the_web_wakes_only_the_readers_of_what_moved():
    feed = ChangeFeed()
    client = RuntimeFeedClient(transport=httpx.ASGITransport(app=await _changes_app(feed)))
    published: list[frozenset[str]] = []
    client.add_listener(published.append)
    jobs = client.subscribe(JOBS)
    workers = client.subscribe(ITEM)
    try:
        # Connecting is the catch-up: every reader reads once.
        await asyncio.wait_for(jobs.wait(60), 2)
        await asyncio.wait_for(workers.wait(60), 2)
        assert client.mode == FEED
        published.clear()

        feed.bump(JOBS)
        await asyncio.wait_for(jobs.wait(60), 2)
        await _settle()
        assert not workers._event.is_set()
        assert published == [frozenset({JOBS})]

        # A runtime from before #6445 also names the reply being written: nothing reads it.
        feed.bump("drafts:claude_code:test")
        await _settle()
        assert published == [frozenset({JOBS})]
        assert not jobs._event.is_set() and not workers._event.is_set()

        feed.bump(ITEM)
        await asyncio.wait_for(workers.wait(60), 2)
        assert not jobs._event.is_set()
    finally:
        jobs.close()
        workers.close()


async def test_a_runtime_without_the_feed_keeps_the_old_cadence():
    client = RuntimeFeedClient(transport=httpx.ASGITransport(app=FastAPI()))
    sub = client.subscribe(JOBS)
    try:
        for _ in range(50):
            if client.mode == LEGACY:
                break
            await asyncio.sleep(0.01)
        assert client.mode == LEGACY
        started = time.monotonic()
        await asyncio.wait_for(sub.wait(0.05), 2)  # the fallback, not a hang
        assert time.monotonic() - started < 1.5
    finally:
        sub.close()
    assert client._task is None
