import asyncio
import json
import os
import socket
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from agentdeck import worker_chat as chat
from agentdeck.db import Db
from agentdeck.models import Account, UsageSnapshot
from agentdeck.providers.claude_code.usage import ClaudeUsagePoller, UsageRateLimited, parse_usage
from agentdeck.providers.usage import clear_shared_cache, write_shared_cache


@pytest.fixture
def slot(tmp_path):
    a = Account(key="claude_code:test", provider_id="claude_code", label="test", root=tmp_path)
    now = datetime.now(UTC)
    snapshot = UsageSnapshot(a.key, 3, now + timedelta(hours=3), 5, now + timedelta(days=5), now)
    write_shared_cache(snapshot, a, tmp_path)
    return chat.Slot(a, tmp_path, tmp_path, tmp_path / "deck.db")


def reading(slot, **change):
    s = chat.read_shared_cache(slot.account, slot.cache)
    write_shared_cache(replace(s, fetched_at=datetime.now(UTC), **change), slot.account, slot.cache)


def places(slot, count):
    return [chat.Slot(slot.account, slot.cache, slot.cache, slot.history) for _ in range(count)]


CLOSE = {"five_hour_pct": 85}  # room for a call, but not clear room


def test_four_chats_share_an_account_with_clear_room(slot):
    *four, fifth = places(slot, 5)
    for s in four:
        assert s.acquire()  # also right after the others' calls
        s.before_call()
    assert not fifth.acquire() and fifth.why == "account_busy"
    four[1].release()
    assert fifth.acquire()


@pytest.mark.parametrize(
    ("change", "clear"),
    [
        ({"five_hour_pct": 79}, True),
        ({"five_hour_pct": 80}, False),
        ({"five_hour_pct": 81}, False),
        ({"seven_day_pct": 46}, True),  # half the week is gone: 50, less 1, less 2
        ({"seven_day_pct": 47}, False),
        ({"seven_day_pct": 48}, False),
    ],
)
def test_where_clear_room_ends(slot, change, clear):
    now = datetime.now(UTC)
    half = replace(slot.snapshot(), fetched_at=now, seven_day_resets_at=now + timedelta(days=3.5))
    assert chat.room(replace(half, **change), now)
    assert chat.room(replace(half, **change), now, chat.CLEAR) is clear


def test_close_to_a_limit_one_chat_waits_for_every_earlier_call(slot):
    *four, fifth = places(slot, 5)
    for s in four:
        assert s.acquire()
        s.before_call()
    reading(slot, **CLOSE)
    four[0].before_call()  # only the first goes on, and nobody joins
    for s in four[1:]:
        with pytest.raises(chat.Failed, match="no_room"):
            s.before_call()
    assert not fifth.acquire() and fifth.why == "account_busy"
    for s in four:
        s.release()
    now = datetime.now(UTC).timestamp()
    for path, age in zip(slot.paths, (90, 90, 20, 90), strict=True):
        os.utime(path, (now - age, now - age))
    assert not fifth.acquire() and fifth.why == "usage_not_renewed"
    os.utime(slot.paths[2], (now - 40, now - 40))
    assert fifth.acquire()
    fifth.before_call()
    assert not four[0].acquire() and four[0].why == "account_busy"
    reading(slot, five_hour_pct=3)
    assert four[0].acquire()  # clear room again


def test_every_running_chat_stops_at_the_limit(slot):
    four = places(slot, 4)
    assert all(s.acquire() for s in four)
    reading(slot, five_hour_pct=90)
    for s in four:
        with pytest.raises(chat.Failed, match="no_room"):
            s.before_call()


def test_two_starts_at_once_close_to_a_limit(slot):
    first, second = places(slot, 2)
    reading(slot, **CLOSE)
    settled, answers = first.settled, []
    # The second starts while the first is still deciding.
    first.settled = lambda *a: answers.append(second.acquire()) or settled(*a)
    assert first.acquire() and answers == [False] and second.why == "account_busy"


def test_a_killed_helper_frees_its_place(slot):
    reading(slot, **CLOSE)
    code = "import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.flock(f,2); print(flush=True); input()"
    helper = subprocess.Popen([sys.executable, "-c", code, slot.path], stdin=-1, stdout=-1)
    with helper:
        helper.stdout.readline()
        assert not slot.acquire() and slot.why == "account_busy"
        helper.kill()
    assert slot.acquire()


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
    reading(slot, **CLOSE)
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


async def test_a_refused_begin_says_whether_waiting_a_moment_helps(slot):
    full = Mock(why="no_room", acquire=lambda: False)
    other = chat.Slot(slot.account, slot.cache, slot.cache, slot.history)
    begin = dict(role="begin")
    reading(slot, **CLOSE)
    assert slot.acquire()
    refused = {"ready": False, "restart": True, "web": True}
    for slots in ([full, other], [other, full]):
        reply = await chat.Session(slots).handle(begin)
        assert reply == dict(refused, reason="account_busy")
    slot.before_call()
    slot.release()  # its own call is newer than the last reading
    reply = await chat.Session([full, other]).handle(begin)
    assert reply == dict(refused, reason="usage_not_renewed")
    assert await chat.Session([full]).handle(begin) == dict(refused, reason="no_room")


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
    reading(slot, **CLOSE)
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


@pytest.mark.parametrize(
    ("spoil", "reason"),
    [
        (lambda s, r: clear_shared_cache(s.account, s.cache), "usage_missing"),
        (lambda s, r: r(fetched_at=datetime.now(UTC) - timedelta(seconds=361)), "usage_old"),
        (lambda s, r: r(seven_day_pct=99), "no_room"),
        (
            lambda s, r: r(five_hour_resets_at=datetime.now(UTC) + timedelta(hours=4)),
            "limit_window_changed",
        ),
        (
            lambda s, r: r(five_hour_resets_at=datetime.now(UTC) - timedelta(seconds=5)),
            "limit_window_ended",
        ),
        (lambda s, r: (clear_shared_cache(s.account, s.cache), _touch(s)), "usage_read_failed"),
        (
            lambda s, r: os.utime(_touch(s), (2**31, 2**31)),
            "usage_read_failed",
        ),
    ],
)
async def test_a_refused_call_names_its_reason(slot, spoil, reason):
    before = slot.snapshot()
    session = chat.Session([slot])
    assert (await chat.handle(session, dict(role="begin")))["ready"]
    slot.before_call()  # the reading is now older than the account's last call
    spoil(slot, lambda **c: write_shared_cache(replace(before, **c), slot.account, slot.cache))
    reply = await chat.handle(session, dict(role="controller", turn=1, parts=["page"]))
    wait = {} if reason == "no_room" else {"wait": True}
    assert reply == {"error": True, "reason": reason, **wait}
    await session.close()


async def test_a_conversation_outlives_the_end_of_a_limit_window(slot, monkeypatch):
    out = asyncio.StreamReader()
    starts = []

    async def start(self):
        starts.append(self)
        self.proc = Mock(stdout=out, stdin=Mock(drain=AsyncMock()), wait=AsyncMock(), pid=0)

    monkeypatch.setattr(chat.Conversation, "start", start)
    monkeypatch.setattr(chat.os, "killpg", Mock())
    a, b = socket.socketpair()
    server = asyncio.create_task(chat.serve(b, [slot]))
    r, w = await asyncio.open_unix_connection(sock=a)
    answered = dict(type="result", subtype="success", result="{}", usage={})
    seq = 0

    async def send(role, **more):
        nonlocal seq
        seq += 1
        w.write(json.dumps(dict(more, version=1, seq=seq, role=role)).encode() + b"\n")
        return json.loads(await asyncio.wait_for(r.readline(), 5))

    before = slot.snapshot()

    def read(age, **change):
        at = datetime.now(UTC) - timedelta(seconds=age)
        write_shared_cache(replace(before, fetched_at=at, **change), slot.account, slot.cache)

    assert (await send("begin"))["ready"]
    out.feed_data(json.dumps(answered).encode() + b"\n")
    assert (await send("controller", turn=1, parts=["page"]))["answer"] == "{}"
    called = datetime.now(UTC).timestamp() - 60
    os.utime(slot.path, (called, called))

    read(90, five_hour_resets_at=datetime.now(UTC) - timedelta(seconds=5))
    ended = await send("controller", turn=2, parts=["page"])
    assert (ended["reason"], ended["wait"]) == ("limit_window_ended", True) and slot.lock
    new = dict(five_hour_pct=0, five_hour_resets_at=None)
    read(40, **new)  # only 20 s after the last call: it may not count that call yet
    early = await send("controller", turn=3, parts=["page"])
    assert (early["reason"], early["wait"]) == ("limit_window_changed", True) and slot.lock
    read(0, **new)
    out.feed_data(json.dumps(answered).encode() + b"\n")
    assert (await send("controller", turn=4, parts=["page"]))["answer"] == "{}"
    assert len(starts) == 1
    read(0, five_hour_pct=95)
    full = await send("controller", turn=5, parts=["page"])
    assert full["reason"] == "no_room" and "wait" not in full and not slot.lock
    w.close()
    await server


def _touch(slot):
    marker = chat.usage_cache_path(slot.account, slot.cache).with_suffix(".failed")
    marker.touch()
    return marker


CUT = {
    "type": "assistant",
    "error": "max_output_tokens",
    "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "API Error: x"}]},
}
DONE = {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: x"}


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        ([CUT, DONE], "max_output_tokens"),
        ([dict(CUT, error="Secret page text!"), DONE], "unknown"),
        ([dict(CUT, error=None), dict(DONE, is_error=False)], "claude_error"),
        ([DONE], "claude_error"),
        ([dict(DONE, subtype="error_during_execution")], "error_during_execution"),
        ([dict(DONE, is_error=False, stop_reason="max_tokens")], "max_output_tokens"),
        ([dict(DONE, is_error=False, result="")], "answer_empty_or_too_long"),
        ([], "claude_exited"),
    ],
)
async def test_a_failed_answer_names_its_reason_without_text(slot, monkeypatch, events, reason):
    """The events are the shapes Claude Code 2.1.358 gave on 30 December."""
    out = asyncio.StreamReader()
    out.feed_data(b"".join(json.dumps(e).encode() + b"\n" for e in events))
    out.feed_eof()

    async def start(self):
        self.proc = Mock(stdout=out, stdin=Mock(drain=AsyncMock()), wait=AsyncMock(), pid=0)

    monkeypatch.setattr(chat.Conversation, "start", start)
    monkeypatch.setattr(chat.os, "killpg", Mock())
    session = chat.Session([slot])
    await chat.handle(session, dict(role="begin"))
    reply = await chat.handle(session, dict(role="controller", turn=1, parts=["page"]))
    assert reply == {"error": True, "reason": reason}
    await session.close()


@pytest.mark.parametrize(
    ("budget", "seconds"),
    [(None, 85), ("60", 85), (90, 85), (60, 55), (5.05, 0.05), (5, 0), (1, 0)],
)
def test_an_answer_ends_before_the_robot_stops_listening(budget, seconds):
    assert chat.answer_s({"budget_s": budget}) == pytest.approx(seconds)
    summary = chat.answer_s({"budget_s": budget, "role": "summary"})
    assert summary == pytest.approx(min(seconds, 55))


async def test_a_slow_answer_is_named_and_the_next_job_can_begin(slot, monkeypatch):
    async def hang(self, parts):
        await asyncio.Future()

    monkeypatch.setattr(chat.Conversation, "ask", hang)
    host, client = socket.socketpair()
    task = asyncio.create_task(chat.serve(host, [slot]))
    r, w = await asyncio.open_unix_connection(sock=client)

    async def send(**request):
        w.write(json.dumps(dict(version=1, **request)).encode() + b"\n")
        return json.loads(await asyncio.wait_for(r.readline(), 2))

    for seq in (1, 3):
        assert (await send(seq=seq, role="begin"))["ready"]
        late = await send(seq=seq + 1, role="summary", turn=1, parts=["x"], budget_s=5.05)
        assert late == {"error": True, "reason": "timeouterror", "seq": seq + 1}
        assert not slot.lock
    w.close()
    await asyncio.wait_for(task, 2)


def test_the_usage_folder_outlives_its_service():
    unit = Path(__file__).parents[1] / "systemd/agentdeck-codex.service"
    assert "\nRuntimeDirectoryPreserve=yes\n" in unit.read_text()


async def _web_session(slot, monkeypatch, tmp_path, script):
    """A served conversation whose research command is ``script``, a shell line."""
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\n{script}\n")
    fake.chmod(0o755)
    monkeypatch.setattr(chat.sys, "executable", str(fake))

    async def ask(self, parts):
        return {"answer": "{}", "usage": {}}

    monkeypatch.setattr(chat.Conversation, "ask", ask)
    host, client = socket.socketpair()
    task = asyncio.create_task(chat.serve(host, [slot]))
    r, w = await asyncio.open_unix_connection(sock=client)
    seq = 0

    async def send(role, **more):
        nonlocal seq
        seq += 1
        w.write(json.dumps(dict(more, version=1, seq=seq, role=role)).encode() + b"\n")
        return json.loads(await asyncio.wait_for(r.readline(), 10))

    assert (await send("begin"))["web"] is True
    assert (await send("controller", turn=1, parts=["x"]))["answer"] == "{}"
    return send, w, task


def _gone(tmp_path):
    return not Path(f"/proc/{(tmp_path / 'pid').read_text().strip()}").exists()


@pytest.mark.parametrize(
    ("script", "budget", "reply"),
    [
        (
            'echo "$@"; cat',
            60,
            {"answer": "-m agentdeck research --web-only --effort low --under 80\nwhere?"},
        ),
        ("sleep 0.2; echo late but in time", 11.5, {"answer": "late but in time"}),
        ("echo early; exec sleep 30", 10.4, {"answer": "", "reason": "search_too_slow"}),
        ("sleep 30", 10, {"answer": "", "reason": "search_too_slow"}),
        ("echo no quota >&2; exit 1", 60, {"answer": "", "reason": "search_failed"}),
        ("echo half an answer; exit 1", 60, {"answer": "", "reason": "search_failed"}),
        ("exit 0", 60, {"answer": "", "reason": "search_failed"}),
    ],
)
async def test_a_web_question_never_costs_the_conversation(
    slot, monkeypatch, tmp_path, script, budget, reply
):
    """Under, at and over its time, failed or empty: the next AI question still works."""
    send, w, task = await _web_session(slot, monkeypatch, tmp_path, script)
    got = await send("web", question="where?", budget_s=budget)
    got.pop("seq")
    assert got == reply
    if budget > 10:  # else it was stopped before it could write its pid
        assert _gone(tmp_path)
    assert (await send("controller", turn=2, parts=["x"]))["answer"] == "{}"
    w.close()
    await task


async def test_a_robot_that_leaves_ends_its_web_question(slot, monkeypatch, tmp_path):
    send, w, task = await _web_session(slot, monkeypatch, tmp_path, "sleep 30")
    asking = asyncio.create_task(send("web", question="where?", budget_s=60))
    async with asyncio.timeout(5):
        while not (tmp_path / "pid").exists() or not (tmp_path / "pid").read_text().strip():
            await asyncio.sleep(0.01)
    w.close()
    await asyncio.wait_for(task, 5)
    assert _gone(tmp_path) and not slot.lock
    asking.cancel()


async def test_a_web_question_needs_no_account(monkeypatch):
    """A robot searches before it takes a job, also while every account is busy."""
    monkeypatch.setattr(chat, "web_answer", AsyncMock(return_value={"answer": "the page"}))
    full = Mock(why="no_room", acquire=lambda: False)
    reply = await chat.handle(chat.Session([full]), dict(role="web", question="where?"))
    assert reply == {"answer": "the page"}


def test_a_web_question_has_its_own_time_limit():
    assert chat.answer_s({"role": "web"}) == chat.WEB_S
    assert chat.answer_s({"role": "web", "budget_s": 60}) == 55
