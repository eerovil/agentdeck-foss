"""How a scheduled send ends is read from its own message, by its id."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck.models import Capability
from agentdeck.scheduled_messages import ScheduledMessage, ScheduledMessageService

pytestmark = pytest.mark.asyncio


class _Store:
    def __init__(self, *messages):
        self.rows = {message.id: message for message in messages}

    def load_due_scheduled_messages(self, now):
        return tuple(
            row for row in self.rows.values()
            if row.state in ("scheduled", "dispatching") and row.due_at <= now
        )

    def claim_scheduled_message(self, identity, leg=None, owner=None, **_seen):
        row = self.rows[identity]
        if row.state not in ("scheduled", "dispatching"):
            return False
        self.rows[identity] = replace(
            row, state="dispatching", sent_leg=leg, sent_by=owner
        )
        return True

    def settle_scheduled_message(self, identity, state, reason=None, *, seen=None):
        self.rows[identity] = replace(self.rows[identity], state=state, reason=reason)
        return True


class _Injector:
    """One saved message per id."""

    def __init__(self, outcome="failed", *, missing=False):
        self.outcome = outcome
        self.missing = missing
        self.ids = []
        self.waits = 0
        self.current = None

    async def start(self, _account, _session, _provider, _text, **kwargs):
        identity = kwargs["client_action_id"]
        self.ids.append(identity)
        self.current = SimpleNamespace(client_action_id=identity, state="queued", reason=None)
        return SimpleNamespace(accepted=True, reason=None)

    def can_queue(self, _key):
        return False

    async def wait_for_delivery(self, _key):
        self.waits += 1
        # Let the scheduler's caller run while this send is still outstanding.
        await asyncio.sleep(0)
        self.current.state = self.outcome
        self.current.reason = "provider refused" if self.outcome == "failed" else None

    def find_item(self, _key, action_id):
        if self.missing or self.current is None or self.current.client_action_id != action_id:
            return None
        return self.current


def _setup(injector):
    now = datetime.now(UTC)
    message = ScheduledMessage(
        "scheduled-outcome", "chat-1", "Continue", now - timedelta(seconds=1), now
    )
    store = _Store(message)
    delivered = []
    target = SimpleNamespace(
        account=object(), session=SimpleNamespace(
            key="codex:test:session-1", capabilities=frozenset({Capability.INJECT})
        ), provider=object()
    )
    service = ScheduledMessageService(
        store, injector, lambda _chat_id: target,
        on_delivered=lambda key, text: delivered.append((key, text)),
    )
    return service, store, message, delivered


async def _settled(*awaitables, timeout=10.0):
    """Wait for the awaitables and judge by their state, not by the clock (#5540).

    `asyncio.wait_for` raises when its deadline fires, even when a stalled test process wakes
    up with the work already done. `asyncio.wait` reports what finished, so only real
    unfinished work fails; the deadline is a hang guard, not a speed check.
    """
    tasks = [asyncio.ensure_future(item) for item in awaitables]
    if not tasks:
        return []
    _done, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    assert not pending, f"{len(pending)} task(s) still running after {timeout} s"
    return [task.result() for task in tasks]


async def _dispatch(service):
    await service.dispatch_due()
    await _settled(*tuple(service._chat_tasks.values()))


@pytest.mark.parametrize("outcome", ["failed", "accepted", "observed", "complete"])
async def test_a_send_ends_as_its_message_did(outcome):
    injector = _Injector(outcome)
    service, store, message, delivered = _setup(injector)
    try:
        await _dispatch(service)
        assert store.rows[message.id].state == ("failed" if outcome == "failed" else "delivered")
        expected_reason = "provider refused" if outcome == "failed" else None
        assert store.rows[message.id].reason == expected_reason
        assert delivered == ([] if outcome == "failed" else [("codex:test:session-1", "Continue")])
        await _dispatch(service)
        assert injector.ids == [message.id]
    finally:
        await service.stop()


async def test_missing_evidence_stays_dispatching_and_recovers_with_same_id():
    injector = _Injector("complete", missing=True)
    service, store, message, delivered = _setup(injector)
    try:
        await _dispatch(service)
        assert store.rows[message.id].state == "dispatching"
        assert delivered == []
        assert injector.waits == 1
        # Recovery reuses the original action ID, never a fresh provider write ID.
        injector.missing = False
        await _dispatch(service)
        assert injector.ids == [message.id, message.id]
        assert store.rows[message.id].state == "delivered"
        assert delivered == [("codex:test:session-1", "Continue")]
    finally:
        await service.stop()


@pytest.mark.parametrize("outcome", ["queued", "running", "unknown"])
async def test_unsettled_item_is_not_delivery_evidence(outcome):
    injector = _Injector(outcome)
    service, store, message, delivered = _setup(injector)
    try:
        await _dispatch(service)
        assert store.rows[message.id].state == "dispatching"
        assert delivered == []
    finally:
        await service.stop()


async def test_admission_refusal_does_not_wait_or_report_delivery():
    class RefusingInjector(_Injector):
        async def start(self, *_args, **_kwargs):
            return SimpleNamespace(accepted=False, reason="injection disabled")

        def find_item(self, _key, _action_id):
            pytest.fail("a refused admission has no delivery item")

    injector = RefusingInjector()
    service, store, message, delivered = _setup(injector)
    try:
        await _dispatch(service)
        assert store.rows[message.id].state == "failed"
        assert store.rows[message.id].reason == "injection disabled"
        assert injector.waits == 0
        assert delivered == []
    finally:
        await service.stop()


async def test_cancellation_preserves_dispatching_row_for_same_id_recovery():
    waiting = asyncio.Event()
    release = asyncio.Event()

    class BlockingInjector(_Injector):
        async def wait_for_delivery(self, key):
            waiting.set()
            await release.wait()
            await super().wait_for_delivery(key)

    injector = BlockingInjector("complete")
    service, store, message, delivered = _setup(injector)
    try:
        await service.dispatch_due()
        await _settled(waiting.wait())
        await service.stop()
        assert store.rows[message.id].state == "dispatching"
        assert delivered == []
        release.set()
        await _dispatch(service)
        assert injector.ids == [message.id, message.id]
        assert store.rows[message.id].state == "delivered"
        assert delivered == [("codex:test:session-1", "Continue")]
    finally:
        await service.stop()
