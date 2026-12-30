from datetime import UTC, datetime, timedelta

from scan_state import from_scan

from agentdeck.db import Db
from agentdeck.memory_retry import (
    DELAY,
    PER_HOUR,
    MemoryRetryService,
    message_id_for,
    wake_wanted,
)
from agentdeck.models import Session, SessionStatus
from agentdeck.scheduled_messages import ScheduledMessageService

NOW = datetime(2026, 12, 7, 12, 29, tzinfo=UTC)
WORK = "github_issue:owner/repo#358"


def _session(key: str, at: datetime, **fields) -> Session:
    base = dict(
        key=key,
        account_key="claude_code:main",
        session_id=key.rpartition(":")[2],
        status=SessionStatus.IDLE,
        worker_exit_reason="memory_cap",
        owned_role="work",
        turn_cut_off_at=at,
        chat_id="chat-" + key.rpartition(":")[2],
    )
    return Session(**{**base, **fields})


def _wanted(message, session, *, work=WORK, current=None, sent=()) -> bool:
    return wake_wanted(
        message,
        session,
        current_key=lambda key: current or key,
        work_of=lambda _session: work,
        sent_since=lambda prefix, since: [i for i in sent if i.startswith(prefix)],
        now=NOW,
    )


def _service(tmp_path, sessions, work_of=lambda session: WORK):
    store = Db(tmp_path / "agentdeck.db")
    scheduled = ScheduledMessageService(store, None, lambda _chat: None)
    service = MemoryRetryService(
        lambda: tuple(sessions),
        lambda key: key,
        work_of,
        scheduled.schedule,
        scheduled.exists,
        scheduled.ids_with_prefix_since,
        look=lambda: from_scan,
    )
    return store, scheduled, service


def test_a_memory_killed_work_chat_gets_one_wake_that_says_why(tmp_path):
    """#5204: a Work's chat its 8G cap killed at 12:29 waited for the owner's screenshot."""
    session = _session("claude_code:main:a", NOW)
    store, scheduled, service = _service(tmp_path, [session])

    assert service.reconcile(now=NOW) == 1
    assert service.reconcile(now=NOW + timedelta(minutes=1)) == 0
    message = store.load_scheduled_message(message_id_for(session, WORK))
    assert message is not None and message.state == "scheduled"
    assert message.due_at == NOW + DELAY
    assert message.chat_id == "chat-a"
    assert "more memory than a chat may" in message.text
    assert "one heavy run at a time" in message.text
    assert "agentdeck job" in message.text
    assert message.memory_wake_source == "claude_code:main:a"
    assert _wanted(message, session)
    # A person's message started the worker again, which cleared the reason: no wake.
    running = _session("claude_code:main:a", NOW, worker_exit_reason="")
    assert not _wanted(message, running)
    # A later death of the same chat is not the death this wake was for.
    assert not _wanted(message, _session("claude_code:main:a", NOW + timedelta(minutes=9)))


def test_a_wake_is_checked_again_just_before_it_is_sent(tmp_path):
    """Review of #5205: what made the wake due at planning must still hold 90 s later."""
    session = _session("claude_code:main:a", NOW)
    store, _scheduled, service = _service(tmp_path, [session])
    service.reconcile(now=NOW)
    message = store.load_scheduled_message(message_id_for(session, WORK))
    # The Work went to another chat, was finished, or the chat was bound to a Run: the
    # Work's check now names no Work for this chat.
    assert not _wanted(message, session, work=None)
    # The same death id under another Work's prefix is not this wake.
    assert not _wanted(message, session, work="github_issue:owner/repo#1")
    # A newer leg of the chat took over meanwhile.
    assert not _wanted(message, session, current="claude_code:main:z")
    # Three of the Work's wakes went out in the hour before, however long ago they were
    # planned (a runtime away held the first): this fourth one is not sent.
    prefix = message.id.rpartition(":")[0] + ":"
    sent = [f"{prefix}x{n}" for n in range(PER_HOUR)]
    assert not _wanted(message, session, sent=sent)
    assert _wanted(message, session, sent=sent[1:] + [message.id, "memory-retry:other:y"])


def test_only_a_work_chat_stopped_by_its_memory_cap_is_woken(tmp_path):
    sessions = [
        _session("claude_code:main:plain", NOW, owned_role=None),
        _session("claude_code:main:other", NOW, worker_exit_reason=""),
        _session("claude_code:main:live", NOW, status=SessionStatus.LIVE),
        _session("claude_code:main:nowork", NOW),
    ]
    _store, _scheduled, service = _service(
        tmp_path, sessions, work_of=lambda s: None if s.key.endswith("nowork") else WORK
    )
    assert service.reconcile(now=NOW) == 0


def test_the_wakes_are_limited_per_work_per_hour_across_its_chats(tmp_path):
    """Three wakes an hour per Work, whichever leg or chat of it died; a refused death stays
    refused once the hour's wakes age out."""
    sessions: list[Session] = []
    store, scheduled, service = _service(tmp_path, sessions)
    for minute in range(PER_HOUR):
        sessions[:] = [_session("claude_code:main:a", NOW + timedelta(minutes=minute))]
        assert service.reconcile(now=NOW + timedelta(minutes=minute)) == 1
    # A new leg of the same Work, on another account, dies within the hour.
    moved = _session("claude_code:alt:b", NOW + timedelta(minutes=10))
    sessions[:] = [moved]
    assert service.reconcile(now=NOW + timedelta(minutes=10)) == 0
    refused = store.load_scheduled_message(message_id_for(moved, WORK))
    assert refused is not None and refused.state == "cancelled"
    assert refused.id not in scheduled.pending_ids()
    # Once the hour's wakes aged out, the same refused death is still not woken.
    assert service.reconcile(now=NOW + timedelta(minutes=90)) == 0
    # Another Work has its own hour.
    other = _session("claude_code:main:c", NOW + timedelta(minutes=11))
    sessions[:] = [other]
    service._work_of = lambda session: "github_issue:owner/repo#1"
    assert service.reconcile(now=NOW + timedelta(minutes=11)) == 1
    # A new death of the first Work after the hour is woken again.
    sessions[:] = [_session("claude_code:main:a", NOW + timedelta(minutes=70))]
    service._work_of = lambda session: WORK
    assert service.reconcile(now=NOW + timedelta(minutes=70)) == 1


def test_a_long_turns_fresh_death_is_dated_by_the_runtime(tmp_path):
    """Review of #5205: a turn last fed three hours ago that the cap kills now is woken, by
    the death time the runtime records; a runtime that does not say falls back."""
    fresh = _session(
        "claude_code:main:long", NOW - timedelta(hours=3), worker_exit_at=NOW - timedelta(minutes=1)
    )
    _store, _scheduled, service = _service(tmp_path, [fresh])
    assert service.reconcile(now=NOW) == 1
    old = _session(
        "claude_code:main:old", NOW - timedelta(hours=9), worker_exit_at=NOW - timedelta(hours=3)
    )
    _store, _scheduled, service = _service(tmp_path / "b", [old])
    assert service.reconcile(now=NOW) == 0


def test_an_old_or_undated_death_is_not_woken(tmp_path):
    """The first pass after a deploy must not wake a chat its cap killed days ago, and a chat
    with no date to tell its deaths apart is never woken under one id for all of them."""
    sessions = [
        _session("claude_code:main:old", NOW - timedelta(days=3)),
        _session("claude_code:main:undated", NOW, turn_cut_off_at=None, last_message_at=None),
    ]
    _store, _scheduled, service = _service(tmp_path, sessions)
    assert service.reconcile(now=NOW) == 0
