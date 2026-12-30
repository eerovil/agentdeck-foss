import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from chat_rows import save
from scan_state import from_scan, retry_for

from agentdeck.chats import Kind
from agentdeck.db import Db
from agentdeck.inject import InjectionStatus, QueuedMessage
from agentdeck.models import Capability, InjectResult, Session, SessionStatus
from agentdeck.quota_retry import QuotaRetryService
from agentdeck.scheduled_messages import ScheduledMessageService


def _session(reset: datetime, *, key: str = "claude_code:main:source") -> Session:
    return Session(
        key=key,
        account_key="claude_code:main",
        session_id=key.rpartition(":")[2],
        status=SessionStatus.LIVE,
        turn_failed=True,
        automatic_retry_at=reset,
        chat_id="chat-1",
        capabilities=frozenset({Capability.INJECT}),
    )


def test_quota_retry_is_one_durable_message_for_the_provider_boundary(tmp_path):
    now = datetime(2026, 10, 12, 16, 10, tzinfo=UTC)
    reset = now + timedelta(hours=1)
    session = _session(reset)
    store = Db(tmp_path / "agentdeck.db")
    scheduled = ScheduledMessageService(store, None, lambda _chat: None, doing=from_scan)
    service = QuotaRetryService(
        lambda: (session,),
        lambda key: key,
        scheduled.schedule,
        scheduled.exists,
        look=lambda: from_scan,
    )

    assert service.reconcile(now=now) == 1
    assert service.reconcile(now=now + timedelta(minutes=1)) == 0

    (message,) = store.load_visible_scheduled_messages("chat-1")
    assert message.due_at == reset
    assert message.quota_retry == (session.key, reset.timestamp())
    assert "continue from the latest user message" in message.text.lower()
    assert message.id in scheduled.pending_ids()
    assert scheduled.cancel(message.id, message.chat_id)
    assert message.id not in scheduled.pending_ids()
    # #4074: the person's cancel stands, through the next pass and a restart.
    assert message.id in scheduled.cancelled_retry_ids()
    assert service.reconcile(now=now + timedelta(minutes=2)) == 0
    restarted = ScheduledMessageService(store, None, lambda _chat: None, doing=from_scan)
    assert message.id in restarted.cancelled_retry_ids()
    # A later limit stop is a new retry, which the old cancel says nothing about.
    later = retry_for(_session(reset + timedelta(hours=5)), now=now)
    assert later is not None and scheduled.schedule(later) is not None
    assert later.id in scheduled.pending_ids()
    assert later.id not in scheduled.cancelled_retry_ids()


def test_j9_two_programs_that_plan_the_same_retry_at_once_save_one(tmp_path):
    """#6911: at an update the old background program and the new one both plan."""
    now = datetime(2026, 10, 12, 16, 10, tzinfo=UTC)
    session = _session(now + timedelta(hours=1))
    stores = [Db(tmp_path / "agentdeck.db") for _ in range(3)]
    programs = [ScheduledMessageService(store, None, lambda _chat: None) for store in stores]

    def plans(scheduled, exists):
        return QuotaRetryService(
            lambda: (session,),
            lambda key: key,
            scheduled.schedule,
            exists,
            look=lambda: from_scan,
        )

    # Neither sees the other's row before it saves its own.
    for scheduled in programs[:2]:
        plans(scheduled, lambda _id: False).reconcile(now=now)
    (message,) = stores[2].load_visible_scheduled_messages("chat-1")
    assert programs[2].cancel(message.id, message.chat_id)
    for exists in (lambda _id: False, programs[2].exists):  # a restarted one
        plans(programs[2], exists).reconcile(now=now)
    assert message.id not in programs[0].pending_ids()


def test_quota_retry_is_only_scheduled_for_the_current_chat_leg(tmp_path):
    session = _session(datetime(2026, 10, 12, 17, 10, tzinfo=UTC))
    store = Db(tmp_path / "agentdeck.db")
    scheduled = ScheduledMessageService(store, None, lambda _chat: None, doing=from_scan)
    service = QuotaRetryService(
        lambda: (session,),
        lambda _key: "claude_code:main:newer-leg",
        scheduled.schedule,
        scheduled.exists,
        look=lambda: from_scan,
    )

    assert service.reconcile() == 0
    assert store.load_visible_scheduled_messages("chat-1") == ()


def test_a_chat_without_a_retry_is_never_looked_up(tmp_path):
    """#6753: the lookup ran for every chat on the loop, and almost none has a retry."""
    failed = _session(datetime(2026, 10, 12, 17, 10, tzinfo=UTC))
    quiet = _session(failed.automatic_retry_at, key="claude_code:main:quiet")
    quiet.turn_failed = False
    store = Db(tmp_path / "agentdeck.db")
    scheduled = ScheduledMessageService(store, None, lambda _chat: None, doing=from_scan)
    looked_up = []
    service = QuotaRetryService(
        lambda: (quiet, failed),
        lambda key: looked_up.append(key) or key,
        scheduled.schedule,
        scheduled.exists,
        look=lambda: from_scan,
    )

    assert service.reconcile() == 1
    assert looked_up == [failed.key]


def test_only_scheduled_or_dispatching_quota_rows_are_pending(tmp_path):
    session = _session(datetime(2026, 10, 12, 17, 10, tzinfo=UTC))
    store = Db(tmp_path / "agentdeck.db")
    scheduled = ScheduledMessageService(store, None, lambda _chat: None, doing=from_scan)
    retry = retry_for(session)
    assert retry is not None
    assert scheduled.schedule(retry) is not None
    assert retry.id in scheduled.pending_ids()

    assert store.claim_scheduled_message(retry.id)
    assert retry.id in scheduled.pending_ids()
    store.settle_scheduled_message(retry.id, "failed", "refused")

    assert retry.id not in scheduled.pending_ids()
    # A retry that failed to send was nobody's choice: still a death, so still a bug (#4074).
    assert retry.id not in scheduled.cancelled_retry_ids()
    # Removing the failed row from the chat ends in the same state, but it is still no choice.
    assert scheduled.cancel(retry.id, retry.chat_id)
    assert retry.id not in scheduled.cancelled_retry_ids()


class _Injector:
    saves_at_once = False

    def __init__(self) -> None:
        self.calls = []

    async def start(self, _account, session, _provider, text, **kwargs):
        self.calls.append((session.key, text, kwargs["client_action_id"]))
        return InjectResult(True)

    async def wait_for_delivery(self, _session_key):
        return None

    def status(self, _session_key):
        identity = self.calls[-1][2]
        return InjectionStatus(
            "accepted",
            items=(QueuedMessage(1, "retry", client_action_id=identity, state="accepted"),),
        )

    def can_queue(self, _session_key):
        return False


async def _dispatch(store, target):
    injector = _Injector()
    service = ScheduledMessageService(
        store,
        injector,
        lambda _chat: SimpleNamespace(account=object(), session=target, provider=object()),
        doing=from_scan,
    )
    await service.dispatch_due(datetime.now(UTC) + timedelta(days=2))
    await asyncio.gather(*service._chat_tasks.values())
    return injector


async def test_due_quota_retry_continues_the_same_still_failed_chat(tmp_path):
    reset = datetime.now(UTC) - timedelta(seconds=1)
    session = _session(reset)
    store = Db(tmp_path / "agentdeck.db")
    assert store.record_scheduled_message(retry_for(session)) is not None

    injector = await _dispatch(store, session)

    assert len(injector.calls) == 1
    assert store.load_visible_scheduled_messages("chat-1") == ()


async def test_due_quota_retry_is_cancelled_after_the_chat_moves_on(tmp_path):
    reset = datetime.now(UTC) - timedelta(seconds=1)
    source = _session(reset)
    successor = _session(reset, key="claude_code:alt:successor")
    store = Db(tmp_path / "agentdeck.db")
    assert store.record_scheduled_message(retry_for(source)) is not None

    injector = await _dispatch(store, successor)

    assert injector.calls == []
    assert store.load_visible_scheduled_messages("chat-1") == ()


def test_a_retry_that_would_not_be_sent_is_hidden_but_kept(tmp_path):
    from dataclasses import replace

    from agentdeck.scheduled_messages import RUNTIME_HOLD, ScheduledMessage

    reset = datetime.now(UTC) + timedelta(hours=1)
    source = _session(reset)
    retry = retry_for(source)
    store = Db(tmp_path / "agentdeck.db")
    current = [source]
    unscanned = set()
    scheduled = ScheduledMessageService(
        store,
        None,
        # The chat cannot take a message now, as a leg in the middle of a turn may not.
        lambda _chat: None,
        current_session=lambda _chat: current[0],
        session_known=lambda key: key not in unscanned,
        doing=from_scan,
    )
    assert scheduled.schedule(retry) is not None
    held = ScheduledMessage(
        id="held-1",
        chat_id="chat-1",
        text="from a person",
        due_at=datetime.now(UTC),
        created_at=datetime.now(UTC),
        hold_reason=RUNTIME_HOLD,
    )
    assert scheduled.schedule(held) is not None

    def shown():
        return {message.id for message in scheduled.visible("chat-1")}

    both = {retry.id, held.id}
    for session, expected in (
        (source, both),
        # The chat moved on, also when the new leg stopped on a limit of its own.
        (_session(reset, key="claude_code:alt:successor"), {held.id}),
        (replace(source, turn_failed=False, automatic_retry_at=None), {held.id}),
        (replace(source, turn_failed=False), {held.id}),
        (replace(source, automatic_retry_at=None), {held.id}),
        (replace(source, automatic_retry_at=reset + timedelta(hours=5)), {held.id}),
        # Not known yet, right after a restart.
        (None, both),
        # Found on disk before its runtime has reported it.
        (
            replace(source, turn_failed=False, automatic_retry_at=None, capabilities=frozenset()),
            both,
        ),
        # A moved chat's new leg is known by its key alone.
        (
            replace(_session(reset, key="claude_code:alt:b"), capabilities=frozenset()),
            {held.id},
        ),
        # Back on the same failure: the same retry stands.
        (source, both),
    ):
        current[0] = session
        assert shown() == expected
        assert retry.id in scheduled.pending_ids()

    # An older leg stands in while the one the limit stopped is not scanned yet.
    current[0] = _session(reset, key="claude_code:alt:older")
    unscanned.add(source.key)
    assert shown() == both
    unscanned.clear()
    assert shown() == {held.id}

    # One being sent, or one that failed, is shown wherever the chat is.
    current[0] = _session(reset, key="claude_code:alt:successor")
    assert store.claim_scheduled_message(retry.id)
    assert shown() == both
    store.settle_scheduled_message(retry.id, "failed", "why")
    assert shown() == both


# --- a Work's chat moves to another listed account (#3362) -------------------


def _account(key: str):
    from pathlib import Path

    from agentdeck.models import Account

    provider, _, label = key.partition(":")
    return Account(key=key, provider_id=provider, label=label, root=Path("/nonexistent"))


def _moves(tmp_path, session, accounts, *, repository="owner/repo", started=None, choice=None):
    from agentdeck.usage_move import MovePlanner, UsageMoveService

    started = [] if started is None else started
    store = Db(tmp_path / "agentdeck.db")

    async def start(move):
        # As ``start_moved_leg`` does at the provider boundary.
        source = move.session.key
        save(store, lambda chats: chats.claim(Kind.CONTINUATION, move.token, source))
        save(store, lambda chats: chats.hand_over(move.token))
        started.append(move)
        return "started"

    planner = MovePlanner(
        lambda: (session,),
        lambda key: key,
        lambda _session: repository,
        lambda _repository: [_account(key) for key in accounts],
        lambda: tmp_path / "usage",
        store,
        start_choice=lambda _session: choice,
        look=lambda: from_scan,
    )

    async def plan(now, but):
        return planner.plan(now, but)

    service = UsageMoveService(plan, planner.still, store, start)
    service.planner = planner
    return service, started


def _work_session(tmp_path, reset, **changes):
    from dataclasses import replace

    return replace(
        _session(reset, key="claude_code:alt:source"),
        account_key="claude_code:alt",
        owned_role="work",
        cwd=tmp_path,
        **changes,
    )


async def test_a_work_chat_the_limit_stopped_moves_once_to_the_next_listed_account(tmp_path):
    now = datetime.now(UTC)
    session = _work_session(tmp_path, now + timedelta(hours=2))
    accounts = ["claude_code:alt", "claude_code:main"]
    service, started = _moves(tmp_path, session, accounts)

    assert await service.reconcile(now=now) == 1
    (move,) = started
    assert move.account.key == "claude_code:main"
    assert "The previous account (alt) reached its usage limit" in move.message
    # The same stop never starts a second chat, not even after a restart.
    assert await service.reconcile(now=now) == 0
    again, started_again = _moves(tmp_path, session, accounts)
    assert await again.reconcile(now=now) == 0
    assert started_again == []
    # A restart between the reservation and the start resumes it: nothing was started.
    from dataclasses import replace

    from agentdeck.usage_move import move_token

    later = replace(session, automatic_retry_at=now + timedelta(hours=3))
    save(
        Db(tmp_path / "agentdeck.db"),
        lambda chats: chats.claim(
            Kind.CONTINUATION, move_token(later, from_scan(later)), later.key
        ),
    )
    resumed, started_resumed = _moves(tmp_path, later, accounts)
    assert await resumed.reconcile(now=now) == 1
    assert len(started_resumed) == 1


async def test_a_stopped_chat_waits_when_it_cannot_usefully_move(tmp_path, monkeypatch):
    from dataclasses import replace

    from agentdeck.poller_engine import github

    now = datetime.now(UTC)
    far = _work_session(tmp_path, now + timedelta(hours=2))
    both = ["claude_code:alt", "claude_code:main"]
    for session, accounts in (
        (_work_session(tmp_path, now + timedelta(minutes=10)), both),  # resets soon
        (replace(far, owned_role=None), both),  # not a Work's agent
        (far, ["claude_code:alt"]),  # its project lists no other account
    ):
        service, started = _moves(tmp_path, session, accounts)
        assert await service.reconcile(now=now) == 0
        assert started == []
    # A Work keeper (#4865) is still its Work's chat, so it moves too.
    service, started = _moves(tmp_path, replace(far, owned_role="keeper"), both)
    assert await service.reconcile(now=now) == 1
    service, started = _moves(tmp_path, far, both, repository=None)
    assert await service.reconcile(now=now) == 0
    # #4181: an account picked in New work is waited for, never left; a picked model
    # alone does not stop the move.
    from agentdeck.db import StartChoice

    service, started = _moves(tmp_path, far, both, choice=StartChoice("claude_code:alt"))
    assert await service.reconcile(now=now) == 0
    assert started == []
    # A pick that cannot be read is not "no pick" (#6838): the next pass asks again.
    unread = replace(far, automatic_retry_at=now + timedelta(hours=4))
    service, started = _moves(tmp_path, unread, both)
    read, service.planner._start_choice = service.planner._start_choice, lambda _session: 1 / 0
    assert await service.reconcile(now=now) == 0
    service.planner._start_choice = read
    assert await service.reconcile(now=now) == 1
    later = replace(far, automatic_retry_at=now + timedelta(hours=3))
    picked = StartChoice(model="opus", effort="high")
    service, started = _moves(tmp_path, later, both, choice=picked)
    assert await service.reconcile(now=now) == 1
    assert started[0].account.key == "claude_code:main"
    monkeypatch.setattr(
        github, "account_refusal_detail", lambda _cache, _account, **_: ("5h at 100%", None)
    )
    service, started = _moves(tmp_path, far, both)
    assert await service.reconcile(now=now) == 0
    assert started == []


async def test_a_move_that_started_nothing_is_tried_again_after_a_pause(tmp_path):
    from agentdeck.usage_move import RETRY, RETRY_AFTER, STARTED

    now = datetime.now(UTC)
    session = _work_session(tmp_path, now + timedelta(hours=2))
    service, started = _moves(tmp_path, session, ["claude_code:alt", "claude_code:main"])
    outcomes = [RETRY, STARTED]
    start = service._start

    async def flaky(move):
        await start(move)
        outcome = outcomes.pop(0)
        if outcome == RETRY:  # as ``start_moved_leg`` frees its fence when nothing started
            save(service._db, lambda chats: chats.let_go(move.token))
        return outcome

    service._start = flaky
    service._clock = lambda: now
    assert await service.reconcile(now=now) == 0
    assert await service.reconcile(now=now + RETRY_AFTER / 2) == 0
    assert await service.reconcile(now=now + RETRY_AFTER) == 1
    assert len(started) == 2


async def test_a_retry_is_made_at_its_time_with_no_chat_changing(tmp_path, monkeypatch):
    from agentdeck import usage_move
    from agentdeck.events import EventBus

    monkeypatch.setattr(usage_move, "RETRY_AFTER", timedelta(milliseconds=20))
    session = _work_session(tmp_path, datetime.now(UTC) + timedelta(hours=2))
    service, started = _moves(tmp_path, session, ["claude_code:alt", "claude_code:main"])
    outcomes = [usage_move.RETRY, usage_move.STARTED]
    start, moved = service._start, asyncio.Event()

    async def flaky(move):
        await start(move)
        outcome = outcomes.pop(0)
        if outcome == usage_move.RETRY:
            # A refusal slower than the retry pause: its deadline counts from here.
            await asyncio.sleep(0.05)
            save(service._db, lambda chats: chats.let_go(move.token))
        else:
            moved.set()
        return outcome

    service._start = flaky
    service._bus = EventBus()  # nothing is ever published on it
    service.start()
    try:
        # Only a guard against a retry that never comes: a pass returns as soon as the
        # move starts. Each of the five store writes on the way waits on the disk, and on
        # a busy host each took up to 0.9 s, so 2 s timed out a retry that worked (#3979).
        await asyncio.wait_for(moved.wait(), timeout=30)
    finally:
        await service.stop()
    assert len(started) == 2


async def test_auto_effort_never_moves_to_another_provider(tmp_path):
    from agentdeck.db import StartChoice

    now = datetime.now(UTC)
    far = _work_session(tmp_path, now + timedelta(hours=2))
    accounts = ["claude_code:alt", "codex:other"]
    for choice in (StartChoice(effort="high"), StartChoice(model="opus")):
        service, started = _moves(tmp_path, far, accounts, choice=choice)
        assert await service.reconcile(now=now) == 0
        assert started == []
    service, started = _moves(tmp_path, far, accounts)
    assert await service.reconcile(now=now) == 1
    assert started[0].account.key == "codex:other"
