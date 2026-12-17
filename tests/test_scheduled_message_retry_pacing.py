"""Scheduler-loop regressions with synthetic storage and injection boundaries."""

import asyncio
import logging
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck.events import EventBus
from agentdeck.models import Capability
from agentdeck.scheduled_messages import ScheduledMessage, ScheduledMessageService

pytestmark = pytest.mark.asyncio


class _Store:
    def __init__(self, *messages):
        self.rows = {message.id: message for message in messages}

    def record_scheduled_message(self, message):
        self.rows[message.id] = message
        return message

    def load_due_scheduled_messages(self, now):
        return tuple(
            row
            for row in self.rows.values()
            if row.state in ("scheduled", "dispatching") and row.due_at <= now
        )

    def claim_scheduled_message(self, message_id, leg=None, owner=None, **_seen):
        row = self.rows[message_id]
        if row.state not in ("scheduled", "dispatching"):
            return False
        self.rows[message_id] = replace(
            row, state="dispatching", sent_leg=leg, sent_by=owner
        )
        return True

    def settle_scheduled_message(self, message_id, state, reason=None, *, seen=None):
        self.rows[message_id] = replace(self.rows[message_id], state=state, reason=reason)
        return True

    def load_scheduled_message(self, message_id):
        return self.rows.get(message_id)

    def cancel_scheduled_message(self, message_id, chat_id):
        row = self.rows.get(message_id)
        if row is None or row.chat_id != chat_id or row.state != "scheduled":
            return False
        self.rows[message_id] = replace(row, state="cancelled")
        return True


class _Injector:
    def __init__(self):
        self.ids = []
        self.items = []

    async def start(self, _account, _session, _provider, _text, **kwargs):
        action_id = kwargs["client_action_id"]
        self.ids.append(action_id)
        self.items.append(SimpleNamespace(client_action_id=action_id, state="accepted"))
        return SimpleNamespace(accepted=True, reason=None)

    def can_queue(self, _key):
        return False

    async def wait_for_delivery(self, _session_key):
        pass

    def status(self, _session_key):
        return SimpleNamespace(items=tuple(self.items))


async def _wait_for_event(event, timeout=10.0):
    """Hang guard judged by the event, not the clock: a stalled runner may wake late (#5540)."""
    waiter = asyncio.ensure_future(event.wait())
    await asyncio.wait({waiter}, timeout=timeout)
    waiter.cancel()
    assert event.is_set(), f"event not set after {timeout} s"


def _message(identity="scheduled-retry-1"):
    now = datetime.now(UTC)
    return ScheduledMessage(identity, "chat-1", "Continue", now - timedelta(seconds=1), now)


def _target():
    return SimpleNamespace(
        account=object(),
        session=SimpleNamespace(
            key="codex:test:session-1", capabilities=frozenset({Capability.INJECT})
        ),
        provider=object(),
    )


@pytest.mark.parametrize("resolver_raises", [False, True])
async def test_unavailable_target_does_not_hot_loop(resolver_raises, caplog):
    # Both a missing target and an exception leave the same row due. A completed
    # attempt must not wake the scheduler into an immediate repetition.
    caplog.set_level(logging.CRITICAL, logger="agentdeck.scheduled_messages")
    message = _message()
    store = _Store(message)
    injector = _Injector()
    first_attempt = asyncio.Event()
    attempts = 0

    def resolve(_chat_id):
        nonlocal attempts
        attempts += 1
        first_attempt.set()
        if resolver_raises:
            raise RuntimeError("synthetic discovery failure")
        return None

    service = ScheduledMessageService(store, injector, resolve)
    service.start()
    try:
        await _wait_for_event(first_attempt)
        # Much shorter than the existing one-second tick. Allow one extra
        # attempt for a heavily delayed test runner, but never a busy loop.
        await asyncio.sleep(0.05)
    finally:
        await service.stop()
    assert 1 <= attempts <= 2, f"{attempts} attempts without a target or external wake"
    assert store.rows[message.id].state == "scheduled"
    assert injector.ids == []


async def test_a_waiting_row_is_tried_again_on_a_chat_change_not_a_tick():
    """#2865: no target yet is waiting on discovery, and discovery is a chat change."""
    message = _message()
    store = _Store(message)
    injector = _Injector()
    bus = EventBus()
    attempts = 0
    attempted = asyncio.Event()
    delivered = asyncio.Event()
    target = None

    def resolve(_chat_id):
        nonlocal attempts
        attempts += 1
        attempted.set()
        return target

    service = ScheduledMessageService(
        store, injector, resolve, on_delivered=lambda _key, _text: delivered.set(), bus=bus
    )
    service.start()
    try:
        await _wait_for_event(attempted)
        target = _target()
        # Nothing retries on its own: no deadline is armed for the waiting row, so only a
        # wake can bring the loop back, and a short wait sees none.
        assert service.next_due(datetime.now(UTC)) is None
        await asyncio.sleep(0.05)
        assert attempts == 1 and not delivered.is_set()
        bus.publish("sessions")
        await _wait_for_event(delivered)
    finally:
        await service.stop()
    assert store.rows[message.id].state == "delivered"
    assert injector.ids == [message.id]


async def test_the_loop_sleeps_until_the_next_row_is_due():
    """#2865: a row due later is a deadline, not something a tick finds."""
    now = datetime.now(UTC)
    later = ScheduledMessage("later", "chat-1", "Continue", now + timedelta(seconds=0.4), now)
    store = _Store(later)
    store.next_scheduled_message_due = lambda moment: min(
        (
            row.due_at
            for row in store.rows.values()
            if row.state == "scheduled" and row.due_at > moment
        ),
        default=None,
    )
    delivered = asyncio.Event()
    service = ScheduledMessageService(
        store,
        _Injector(),
        lambda _chat_id: _target(),
        on_delivered=lambda _key, _text: delivered.set(),
    )
    assert service.next_due(now) == later.due_at
    service.start()
    try:
        await _wait_for_event(delivered)
    finally:
        await service.stop()
    assert store.rows["later"].state == "delivered"


async def test_schedule_and_cancel_still_signal_immediate_wake():
    store = _Store()
    service = ScheduledMessageService(store, _Injector(), lambda _chat_id: None)
    message = _message()
    assert service.schedule(message) == message
    assert service._wake.is_set()
    service._wake.clear()
    assert service.cancel(message.id, message.chat_id)
    assert service._wake.is_set()
    assert store.rows[message.id].state == "cancelled"


async def test_due_batch_keeps_order_and_stable_delivery_ids():
    messages = (_message("scheduled-first"), _message("scheduled-second"))
    store = _Store(*messages)
    injector = _Injector()
    service = ScheduledMessageService(store, injector, lambda _chat_id: _target())
    try:
        await service.dispatch_due()
        await asyncio.gather(*tuple(service._chat_tasks.values()))
    finally:
        await service.stop()
    assert injector.ids == [message.id for message in messages]
    assert all(store.rows[message.id].state == "delivered" for message in messages)


async def test_a_new_web_worker_sends_nothing_until_every_worker_it_replaced_exited(monkeypatch):
    """Quick consecutive deploys (#5107): C starts while A is still draining and B is being
    replaced. B's exit is no permission; only once A has exited too does C send, once."""
    import agentdeck.scheduled_messages as scheduled

    monkeypatch.setattr(scheduled, "PREDECESSOR_POLL_S", 0.01)
    message = _message()
    store = _Store(message)
    injector = _Injector()
    running = {101: True, 102: True}  # A, B
    taken = []

    def predecessors():
        taken.append(dict(running))
        return [pid for pid, up in running.items() if up]

    service = ScheduledMessageService(
        store,
        injector,
        lambda _chat_id: _target(),
        predecessors=predecessors,
        alive=lambda pid: running.get(pid, False),
    )
    service.start()
    try:
        await asyncio.sleep(0.05)
        running[102] = False  # B drained and exited
        running[103] = True  # a later worker is a replacement, never a predecessor
        await asyncio.sleep(0.05)
        assert injector.ids == []
        assert store.rows[message.id].state == "scheduled"
        running[101] = False  # A exits at last
        for _ in range(200):
            if injector.ids:
                break
            await asyncio.sleep(0.01)
    finally:
        await service.stop()
    assert injector.ids == [message.id]
    assert store.rows[message.id].state == "delivered"
    assert taken == [{101: True, 102: True}]  # asked once, at start


async def test_a_worker_that_never_leaves_is_stopped_and_only_then_replaced(monkeypatch):
    """A replaced worker hung on its way out is stopped after the limit, and nothing is
    sent while it still runs, even past the limit: never two senders (#5107)."""
    import agentdeck.scheduled_messages as scheduled

    monkeypatch.setattr(scheduled, "PREDECESSOR_POLL_S", 0.01)
    monkeypatch.setattr(scheduled, "PREDECESSOR_WAIT_LIMIT_S", 0.05)
    message = _message()
    store = _Store(message)
    injector = _Injector()
    running = {101: True}
    stopped = []
    service = ScheduledMessageService(
        store,
        injector,
        lambda _chat_id: _target(),
        predecessors=lambda: [101],
        alive=lambda pid: running[pid],
        stop_predecessor=stopped.append,
    )
    service.start()
    try:
        await asyncio.sleep(0.2)  # well past the limit; the signal has not landed yet
        assert stopped == [101]  # stopped once, not on every pass
        assert injector.ids == []
        assert store.rows[message.id].state == "scheduled"
        running[101] = False
        for _ in range(200):
            if injector.ids:
                break
            await asyncio.sleep(0.01)
    finally:
        await service.stop()
    assert injector.ids == [message.id]
    assert stopped == [101]


async def test_only_a_web_worker_waits_and_only_for_web_workers(monkeypatch):
    """A test run or a bare web process never waits; a sibling that merely runs from the
    same venv (an xdist worker) is no web worker (#5107)."""
    import os

    import agentdeck.scheduled_messages as scheduled

    me = os.getpid()
    commands = {
        me: b"python\0-m\0agentdeck.web_worker\0--listener-fd\0003",
        11: b"python\0-m\0agentdeck.web_worker\0",
        12: b"/home/x/agentdeck/.venv/bin/python\0-c\0import sys",
    }
    monkeypatch.setattr(scheduled, "_command", lambda pid: commands.get(pid, b""))
    monkeypatch.setattr(scheduled, "_start_time", lambda pid: 7000 + pid)
    monkeypatch.setattr(scheduled, "_sibling_pids", lambda: {11, 12})
    assert scheduled.replaced_web_workers() == frozenset({(11, 7011)})
    commands[me] = b"python\0-m\0pytest"
    assert scheduled.replaced_web_workers() == frozenset()


def _stat(pid: int, state: bytes, started: int) -> bytes:
    # A name holding a space and a bracket, as /proc may show one.
    rest = [state] + [b"0"] * 18 + [str(started).encode()] + [b"0"] * 30
    return b"%d (web w) rk) " % pid + b" ".join(rest) + b"\n"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux")
async def test_a_reused_pid_is_neither_waited_for_nor_stopped(monkeypatch, tmp_path):
    """Once the replaced worker is gone its pid may go to another AgentDeck worker; that
    one is not the predecessor, so it is neither waited for nor killed (#5107)."""
    import builtins
    import os
    import signal

    import agentdeck.scheduled_messages as scheduled

    stats = {101: _stat(101, b"S", 5000)}
    real_open = builtins.open

    def fake_open(path, mode="r", *args, **kwargs):
        if isinstance(path, str) and path.startswith("/proc/") and path.endswith("/stat"):
            pid = int(path.split("/")[2])
            if pid not in stats:
                raise FileNotFoundError(path)
            target = tmp_path / f"stat-{pid}"
            target.write_bytes(stats[pid])
            return real_open(target, mode, *args, **kwargs)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    kills = []
    monkeypatch.setattr(scheduled, "_pidfd_open", lambda pid: os.open(os.devnull, os.O_RDONLY))
    monkeypatch.setattr(scheduled, "pidfd_send_signal", lambda fd, sig: kills.append(sig))
    monkeypatch.setattr(scheduled.os, "kill", lambda *_args: pytest.fail("killed by pid"))
    worker = (101, 5000)
    assert scheduled.still_running(worker)
    scheduled.stop_process(worker)
    assert kills == [signal.SIGKILL]
    kills.clear()
    stats[101] = _stat(101, b"Z", 5000)  # killed, not yet reaped: gone
    assert not scheduled.still_running(worker)
    stats[101] = _stat(101, b"S", 9000)  # the pid went to another worker
    assert not scheduled.still_running(worker)
    scheduled.stop_process(worker)
    del stats[101]
    assert not scheduled.still_running(worker)
    scheduled.stop_process(worker)
    assert kills == []


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc is Linux")
async def test_a_worker_that_exits_between_the_check_and_the_signal_takes_nobody_with_it(
    monkeypatch,
):
    """The replaced worker exits and is reaped after its identity was checked: the
    signal goes through the handle on that very process, so it reaches nobody
    (#5107 review)."""
    import signal
    import subprocess

    import agentdeck.scheduled_messages as scheduled

    old = subprocess.Popen(["sleep", "30"])
    bystander = subprocess.Popen(["sleep", "30"])
    try:
        worker = (old.pid, scheduled._start_time(old.pid))
        real_check = scheduled.still_running

        def check_then_exit(process):
            alive = real_check(process)
            old.kill()
            old.wait()  # reaped: its pid is free for the next process
            return alive

        monkeypatch.setattr(scheduled, "still_running", check_then_exit)
        sent = []
        real_send = scheduled.pidfd_send_signal

        def send(fd, sig):
            sent.append(sig)
            real_send(fd, sig)  # ESRCH: the pinned process is gone

        monkeypatch.setattr(scheduled, "pidfd_send_signal", send)
        scheduled.stop_process(worker)
        assert sent == [signal.SIGKILL]
        assert old.returncode == -signal.SIGKILL  # our own kill() above, nothing else
        assert bystander.poll() is None
    finally:
        for process in (old, bystander):
            process.kill()
            process.wait()
