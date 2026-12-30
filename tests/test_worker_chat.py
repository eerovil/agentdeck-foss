import asyncio
import json
import os
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from agentdeck import worker_chat as chat
from agentdeck.db import Db
from agentdeck.models import Account, UsageSnapshot
from agentdeck.providers.claude_code.usage import ClaudeUsagePoller, UsageRateLimited, parse_usage
from agentdeck.providers.usage import write_shared_cache


@pytest.fixture
def slot(tmp_path):
    a = Account(key="claude_code:test", provider_id="claude_code", label="test", root=tmp_path)
    now = datetime.now(UTC)
    snapshot = UsageSnapshot(a.key, 3, now + timedelta(hours=3), 5, now + timedelta(days=5), now)
    write_shared_cache(snapshot, a, tmp_path)
    return chat.Slot(a, tmp_path, tmp_path, tmp_path / "deck.db")


def test_filters(slot):
    s = slot.snapshot()
    now = datetime.now(UTC)
    assert chat.room(s, now)
    for change in (
        dict(stale=True),
        dict(fetched_at=now - timedelta(minutes=7)),
        dict(five_hour_pct=90),
        dict(seven_day_pct=28),
        dict(seven_day_resets_at=now),
        dict(five_hour_pct=None),
        dict(seven_day_pct=float("nan")),
        dict(five_hour_resets_at=None),
    ):
        assert not chat.room(replace(s, **change), now)


async def test_failed_poll_blocks_admission(slot):
    # A file's time can lag the clock by a kernel tick, so the poll must fail well after
    # the reading, as a real one does (#6298).
    s = slot.snapshot()
    earlier = replace(s, fetched_at=s.fetched_at - timedelta(seconds=1))
    write_shared_cache(earlier, slot.account, slot.cache)
    poller = ClaudeUsagePoller(slot.account, Mock(), cache_dir=slot.cache)
    await poller._on_error(UsageRateLimited("429"), None)
    assert slot.snapshot() is None
    assert not slot.acquire()


def test_exclusion_settlement_and_reset(slot):
    other = chat.Slot(slot.account, slot.cache, slot.cache, slot.history)
    assert slot.acquire() and not other.acquire()
    slot.release()
    assert other.acquire()
    other.before_call()
    s = other.snapshot()
    write_shared_cache(
        replace(s, five_hour_resets_at=s.five_hour_resets_at + timedelta(minutes=5)),
        slot.account,
        slot.cache,
    )
    with pytest.raises(ValueError):
        other.before_call()
    other.release()
    assert not slot.acquire()
    old = s.fetched_at.timestamp() - 45
    os.utime(slot.path, (old, old))
    assert slot.acquire()
    slot.release()
    assert slot.path.stat().st_mtime == old


@pytest.mark.parametrize(
    "part", [{"url": "file:///tmp/x"}, {"jpeg": "aGVsbG8="}, {"type": "control"}, 1]
)
def test_bad_input(part):
    with pytest.raises(ValueError):
        chat.content([part])


async def test_order_and_disconnect(slot, monkeypatch):
    running = asyncio.Event()
    cancelled = asyncio.Event()

    async def hang(self, parts):
        self.slot.before_call()
        running.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(chat.Conversation, "ask", hang)
    host, client = socket.socketpair()
    task = asyncio.create_task(chat.serve(host, [slot]))
    r, w = await asyncio.open_unix_connection(sock=client)

    def send(seq, role, turn):
        w.write(
            json.dumps(dict(version=1, seq=seq, role=role, turn=turn, parts=["data"])).encode()
            + b"\n"
        )

    send(1, "begin", 0)
    assert json.loads(await r.readline())["ready"]
    send(2, "controller", 2)
    assert json.loads(await r.readline())["error"]
    send(3, "begin", 0)
    assert json.loads(await r.readline())["ready"]
    send(4, "controller", 1)
    await asyncio.wait_for(running.wait(), 2)
    w.close()
    await asyncio.wait_for(task, 2)
    assert cancelled.is_set() and not slot.lock and not slot.acquire()


async def test_cli_isolation(slot, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")

    async def spawn(*args, **kwargs):
        assert args[args.index("--tools") + 1] == ""
        assert "--safe-mode" in args and "--strict-mcp-config" in args
        assert "--no-session-persistence" in args and "--restricted" in args
        assert kwargs["env"]["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"
        assert "ANTHROPIC_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
        assert not os.listdir(kwargs["cwd"])
        raise OSError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert slot.acquire()
    c = chat.Conversation(slot, "controller")
    with pytest.raises(OSError):
        await c.ask(["data"])
    await c.close()
    slot.release()


def test_idle_window_can_start_once(slot):
    active = slot.snapshot()
    idle = replace(active, five_hour_pct=0, five_hour_resets_at=None)
    write_shared_cache(idle, slot.account, slot.cache)
    assert slot.acquire()
    slot.before_call()
    write_shared_cache(active, slot.account, slot.cache)
    slot.before_call()
    write_shared_cache(idle, slot.account, slot.cache)
    with pytest.raises(ValueError):
        slot.before_call()
    slot.release()


async def test_restart_keeps_slot_and_turn_sequence(slot, monkeypatch):
    async def ask(self, parts):
        assert self.tokens == 0
        self.tokens = 150_000
        return {}

    monkeypatch.setattr(chat.Conversation, "ask", ask)
    session = chat.Session([slot])
    assert (await session.handle(dict(role="begin")))["restart"]
    await session.handle(dict(role="controller", turn=1, parts=["first"]))
    old = session.chat
    await session.handle(dict(role="controller", turn=2, restart=True, parts=["short"]))
    assert old is not session.chat and session.slot is slot and session.turn == 2
    await session.close()


def publish(slot, five_hour, *, age=timedelta(), used=5, db=None):
    """One meter answer through the real parser, history and cache."""
    now = datetime.now(UTC)
    week = chat.read_shared_cache(slot.account, slot.cache).seven_day_resets_at
    data = {"seven_day": {"utilization": used, "resets_at": str(week)}}
    if five_hour != "missing":
        data["five_hour"] = five_hour
    s = replace(parse_usage(slot.account.key, data), fetched_at=now - age)
    if db:
        db.record_usage(s)
    write_shared_cache(s, slot.account, slot.cache)


def test_account_without_five_hour_limit(slot):
    publish(slot, None)
    assert not slot.acquire()  # no history yet: no proof
    db = Db(slot.history, 30)
    publish(slot, None, db=db)
    assert not slot.acquire()  # a history that just began proves nothing either
    publish(slot, None, age=timedelta(days=8), db=db)
    publish(slot, None, db=db)
    assert slot.acquire()
    slot.before_call()
    # A window that appears in the middle of a job is judged and then held to its reset time.
    reset = str(datetime.now(UTC) + timedelta(hours=3))
    publish(slot, {"utilization": 3, "resets_at": reset})
    slot.before_call()
    publish(slot, None)
    with pytest.raises(ValueError):
        slot.before_call()
    slot.release()


@pytest.mark.parametrize(
    "five_hour, change",
    [
        ("missing", {}),
        ({"utilization": "?"}, {}),
        (None, {"used": 28}),  # ahead of the week's pace
        (None, {"used": None}),
        (None, {"age": timedelta(minutes=7)}),
    ],
)
def test_no_five_hour_figure_still_refuses(slot, five_hour, change):
    db = Db(slot.history, 30)
    publish(slot, None, age=timedelta(days=8), db=db)
    publish(slot, five_hour, db=db, **change)
    assert not slot.acquire()


def test_idle_window_seen_during_a_job_cannot_vanish(slot):
    db = Db(slot.history, 30)
    publish(slot, None, age=timedelta(days=8), db=db)
    publish(slot, None, db=db)
    assert slot.acquire()
    publish(slot, {"utilization": 0, "resets_at": None}, db=db)
    slot.before_call()
    publish(slot, None, db=db)
    with pytest.raises(ValueError):
        slot.before_call()
    slot.release()


def test_vanished_five_hour_window_refuses(slot):
    db = Db(slot.history, 30)
    publish(slot, None, age=timedelta(days=8), db=db)
    publish(slot, {"utilization": 3, "resets_at": None}, age=timedelta(days=6), db=db)
    publish(slot, None, db=db)
    assert not slot.acquire()
