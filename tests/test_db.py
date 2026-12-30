import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from chat_rows import continue_chat, give_chats, save
from review_rows import add_review_event

from agentdeck.chats import By
from agentdeck.context_delivery import ContextDelivery
from agentdeck.db import Db, _declared_columns, open_db
from agentdeck.db_migrations import applied_versions
from agentdeck.models import (
    IssueRef,
    PullRequestRef,
    Session,
    SessionStatus,
    UsageSnapshot,
)
from agentdeck.scheduled_messages import RUNTIME_HOLD, HeldAnswer, ScheduledMessage
from agentdeck.state import AppState


def _snap(pct):
    return UsageSnapshot(
        account_key="claude_code:main",
        five_hour_pct=pct,
        five_hour_resets_at=None,
        seven_day_pct=1.0,
        seven_day_resets_at=None,
        fetched_at=datetime.now(UTC),
    )


def _context_row(action_id="action-1", worker_key="worker-1", delivery_id="delivery-1"):
    return ContextDelivery(
        action_id=action_id,
        attempt=1,
        provider_id="codex",
        account_key="codex:main",
        worker_key=worker_key,
        delivery_id=delivery_id,
        request_sha256="a" * 64,
        chat_id="chat-1",
        source_session_key="codex:main:source",
        source_session_id="source",
        mode="observe",
        proposed_action="compact",
        executed_action="none",
        reason="threshold",
    )


def test_context_delivery_ledger_reserves_reloads_and_transitions(tmp_path):
    db = Db(tmp_path / "context.db")
    try:
        row = db.reserve_context_delivery(_context_row())
        assert row is not None
        assert db.reserve_context_delivery(_context_row()) == row
        assert db.mark_context_pending(row.action_id)
        assert db.mark_message_pending(row.action_id)
        assert db.mark_completed(
            row.action_id,
            final_accepted=True,
            final_action="queued",
            provider_write_state="started",
        )
        stored = db.get_context_delivery(
            "codex", "codex:main", "worker-1", "delivery-1"
        )
        assert stored is not None
        assert stored.status == "completed"
        assert stored.final_accepted is True
        assert stored.provider_write_state == "started"
        assert db.list_chat_context_deliveries("chat-1") == (stored,)
    finally:
        db.close()


def test_context_delivery_identity_includes_worker_key(tmp_path):
    db = Db(tmp_path / "identity.db")
    try:
        first = db.reserve_context_delivery(_context_row())
        second = db.reserve_context_delivery(_context_row("action-2", "worker-2"))
        assert first is not None and second is not None
        assert first.action_id != second.action_id
    finally:
        db.close()


def test_context_delivery_rearm_and_retention_keep_uncertain(tmp_path):
    db = Db(tmp_path / "retention.db")
    try:
        cancelled = db.reserve_context_delivery(_context_row())
        uncertain = db.reserve_context_delivery(
            _context_row("action-2", delivery_id="delivery-2")
        )
        retryable = db.reserve_context_delivery(
            replace(
                _context_row("action-3", delivery_id="delivery-3"),
                executed_action="compact",
            )
        )
        assert cancelled is not None and uncertain is not None and retryable is not None
        assert db.mark_cancelled(cancelled.action_id, "worker_changed")
        assert db.rearm_cancelled_context_delivery(cancelled.action_id)
        rearmed = db.get_context_delivery(
            "codex", "codex:main", "worker-1", "delivery-1"
        )
        assert rearmed is not None and rearmed.attempt == 2
        assert db.mark_uncertain(uncertain.action_id, provider_write_state="unknown")
        assert db.mark_clean_failed(
            retryable.action_id,
            retryable_same_delivery=True,
            provider_write_state="not_started",
        )
        old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        db._write("UPDATE context_deliveries SET updated_at=?", (old,))
        assert db.prune_context_deliveries(30) == 0
        assert (
            db.get_context_delivery("codex", "codex:main", "worker-1", "delivery-2")
            is not None
        )
        assert (
            db.get_context_delivery("codex", "codex:main", "worker-1", "delivery-3")
            is not None
        )
    finally:
        db.close()


def test_context_delivery_rearm_requires_clean_worker_changed_without_target(tmp_path):
    db = Db(tmp_path / "rearm-guards.db")
    try:
        wrong_reason = db.reserve_context_delivery(_context_row())
        linked = db.reserve_context_delivery(
            _context_row("action-2", delivery_id="delivery-2")
        )
        assert wrong_reason is not None and linked is not None
        assert db.mark_cancelled(wrong_reason.action_id, "other")
        assert not db.rearm_cancelled_context_delivery(wrong_reason.action_id)
        assert db.link_target(linked.action_id, "codex:main:target")
        assert db.mark_cancelled(linked.action_id, "worker_changed")
        assert not db.rearm_cancelled_context_delivery(linked.action_id)
    finally:
        db.close()


def test_a_clean_failure_rearms_under_the_retrys_own_request(tmp_path):
    """#1491: an `at_capacity` refusal must not make its delivery ID undeliverable.

    The poller reuses one delivery ID for a card and re-renders its brief on every attempt,
    so the retry's request hash legitimately differs from the refused attempt's. Frozen
    against the old hash, that read as `delivery_id_conflict` for good.
    """
    db = Db(tmp_path / "clean-rearm.db")
    try:
        row = db.reserve_context_delivery(_context_row())
        assert row is not None
        assert db.mark_clean_failed(
            row.action_id,
            final_accepted=False,
            final_action="rejected",
            final_reason="at_capacity",
            provider_write_state="not_started",
        )

        assert db.rearm_clean_failed_context_delivery(row.action_id)
        retry = replace(_context_row(), request_sha256="b" * 64)
        assert db.refresh_rearmed_context_delivery(row.action_id, retry, request_hash=True)

        stored = db.get_context_delivery("codex", "codex:main", "worker-1", "delivery-1")
        assert stored is not None
        assert stored.status == "reserved"
        assert stored.attempt == 2
        assert stored.request_sha256 == "b" * 64
        assert stored.final_reason is None
        assert stored.final_accepted is None
    finally:
        db.close()


def test_only_a_provably_unwritten_refusal_rearms(tmp_path):
    """At-most-once: a delivery that may have written is `uncertain`, and stays fenced."""
    db = Db(tmp_path / "clean-rearm-guards.db")
    try:
        wrote = db.reserve_context_delivery(_context_row())
        unknown = db.reserve_context_delivery(
            _context_row("action-2", delivery_id="delivery-2")
        )
        linked = db.reserve_context_delivery(
            _context_row("action-3", delivery_id="delivery-3")
        )
        assert wrote is not None and unknown is not None and linked is not None

        assert db.mark_clean_failed(wrote.action_id, provider_write_state="started")
        assert not db.rearm_clean_failed_context_delivery(wrote.action_id)

        assert db.mark_uncertain(unknown.action_id, provider_write_state="unknown")
        assert not db.rearm_clean_failed_context_delivery(unknown.action_id)

        assert db.link_target(linked.action_id, "codex:main:target")
        assert db.mark_clean_failed(linked.action_id, provider_write_state="not_started")
        assert not db.rearm_clean_failed_context_delivery(linked.action_id)
    finally:
        db.close()


def test_a_refusal_the_provider_wants_resumed_is_not_rearmed(tmp_path):
    """#1493's own clean failure keeps its delivery: re-rendering would drop what it began.

    ``retryable_same_delivery`` says the provider refused before writing but wants this
    exact delivery resumed, because context maintenance it started is standing behind it.
    That row belongs to the resume path, not to #1491's re-arm.
    """
    db = Db(tmp_path / "resume-not-rearm.db")
    try:
        row = db.reserve_context_delivery(_context_row())
        assert row is not None
        assert db.mark_clean_failed(
            row.action_id,
            provider_write_state="not_started",
            retryable_same_delivery=True,
        )
        assert not db.rearm_clean_failed_context_delivery(row.action_id)
        stored = db.get_context_delivery("codex", "codex:main", "worker-1", "delivery-1")
        assert stored is not None and stored.status == "clean_failed"
    finally:
        db.close()


def test_a_worker_change_rearm_keeps_its_request_hash(tmp_path):
    """That rearm re-decides the *same* request, so its hash stays immutable."""
    db = Db(tmp_path / "worker-change-hash.db")
    try:
        row = db.reserve_context_delivery(_context_row())
        assert row is not None
        assert db.mark_cancelled(row.action_id, "worker_changed")
        assert db.rearm_cancelled_context_delivery(row.action_id)
        assert db.refresh_rearmed_context_delivery(
            row.action_id, replace(_context_row(), request_sha256="b" * 64)
        )
        stored = db.get_context_delivery("codex", "codex:main", "worker-1", "delivery-1")
        assert stored is not None and stored.request_sha256 == "a" * 64
    finally:
        db.close()


def test_latest_context_cycle_ignores_unexecuted_rows(tmp_path):
    db = Db(tmp_path / "cycles.db")
    try:
        reserved = replace(_context_row(), executed_action="compact")
        row = db.reserve_context_delivery(reserved)
        assert row is not None
        assert db.latest_executed_context_cycle(
            "codex", "codex:main", "worker-1", "source"
        ) is None
        assert db.mark_completed(
            row.action_id,
            maintenance_result="succeeded",
            provider_write_state="started",
        )
        assert db.latest_executed_context_cycle(
            "codex", "codex:main", "worker-1", "source"
        ).action_id == row.action_id
    finally:
        db.close()


def test_context_observations_are_newer_exact_leg_and_monotonic(tmp_path):
    db = Db(tmp_path / "observations.db")
    try:
        row = db.reserve_context_delivery(
            replace(_context_row(), mode="enforce", executed_action="compact")
        )
        assert row is not None
        assert db.mark_completed(
            row.action_id,
            maintenance_result="succeeded",
            provider_write_state="started",
        )
        completed = db.get_context_delivery(
            "codex", "codex:main", "worker-1", "delivery-1"
        )
        assert completed is not None and completed.maintenance_completed_at
        completion = datetime.fromisoformat(completed.maintenance_completed_at)
        db._write(
            "UPDATE context_deliveries SET maintenance_completed_at=NULL WHERE action_id=?",
            (row.action_id,),
        )

        assert not db.record_context_observation(
            "codex", "codex:main", "worker-1", "source", 55_000,
            observed_at=completion, source_version=1, rearm_below_tokens=60_000,
        )
        assert not db.record_context_observation(
            "codex", "codex:main", "worker-1", "different-leg", 55_000,
            observed_at=completion + timedelta(seconds=1),
            source_version=1, rearm_below_tokens=60_000,
        )
        assert not db.record_context_observation(
            "codex", "codex:main", "worker-1", "source", None,
            observed_at=completion + timedelta(seconds=1),
            source_version=1, rearm_below_tokens=60_000,
        )
        assert db.record_context_observation(
            "codex", "codex:main", "worker-1", "source", 55_000,
            observed_at=completion + timedelta(seconds=1),
            source_version=1, rearm_below_tokens=60_000,
        )
        assert not db.record_context_observation(
            "codex", "codex:main", "worker-1", "source", 40_000,
            observed_at=completion + timedelta(seconds=2),
            source_version=1, rearm_below_tokens=60_000,
        )
        assert db.record_context_observation(
            "codex", "codex:main", "worker-1", "source", 90_000,
            observed_at=completion + timedelta(seconds=3),
            source_version=2, rearm_below_tokens=60_000,
        )

        observed = db.get_context_delivery(
            "codex", "codex:main", "worker-1", "delivery-1"
        )
        assert observed is not None
        assert observed.after_tokens == 90_000
        assert observed.maintenance_completed_at is not None
        assert observed.after_observation_version == 2
        assert observed.after_observed_at == (
            completion + timedelta(seconds=3)
        ).isoformat()
        assert observed.rearmed is True
    finally:
        db.close()


def test_pending_context_delivery_fences_worker_until_terminal_state(tmp_path):
    db = Db(tmp_path / "pending-context.db")
    try:
        row = db.reserve_context_delivery(
            replace(_context_row(), executed_action="rollover")
        )
        assert row is not None
        assert db.mark_context_pending(row.action_id)
        assert db.pending_context_delivery("codex", "codex:main", "worker-1") == (
            db.get_context_delivery(
                "codex", "codex:main", "worker-1", "delivery-1"
            )
        )
        assert db.mark_clean_failed(
            row.action_id,
            retryable_same_delivery=True,
            provider_write_state="not_started",
        )
        assert db.pending_context_delivery("codex", "codex:main", "worker-1") is not None
        assert db.mark_context_pending(row.action_id)
        retried = db.get_context_delivery(
            "codex", "codex:main", "worker-1", "delivery-1"
        )
        assert retried is not None and retried.attempt == 2
        assert db.mark_uncertain(row.action_id, provider_write_state="unknown")
        assert db.pending_context_delivery("codex", "codex:main", "worker-1") is not None
    finally:
        db.close()


def test_uncertain_context_resolution_is_exact_idempotent_and_audited(tmp_path):
    db = Db(tmp_path / "resolution.db")
    try:
        row = db.reserve_context_delivery(_context_row())
        assert row is not None
        assert db.mark_uncertain(
            row.action_id,
            provider_write_state="unknown",
            delivery_stage="irreducibly_uncertain",
        )

        resolved = db.resolve_context_delivery(
            row.action_id,
            row.delivery_id,
            "not_written",
            "provider log proves no request",
        )
        assert resolved is not None
        assert resolved.status == "clean_failed"
        assert resolved.retryable_same_delivery is True
        assert resolved.resolution_choice == "not_written"
        assert resolved.resolution_rationale == "provider log proves no request"
        assert resolved.resolved_at is not None
        assert (
            db.resolve_context_delivery(
                row.action_id,
                row.delivery_id,
                "not_written",
                "provider log proves no request",
            )
            == resolved
        )
        assert (
            db.resolve_context_delivery(
                row.action_id, row.delivery_id, "accepted", "different claim"
            )
            is None
        )
        assert (
            db.resolve_context_delivery(
                row.action_id, "wrong-delivery", "not_written", "same proof"
            )
            is None
        )
    finally:
        db.close()


def test_usage_history_roundtrip(tmp_path):
    db = open_db(str(tmp_path / "h.db"), 30)
    try:
        for pct in (10.0, 20.0, 30.0):
            db.record_usage(_snap(pct))
        recent = db.recent_five_hour("claude_code:main", limit=10)
        assert recent == [10.0, 20.0, 30.0]  # chronological
        # #5167: the week meter's readings since a time, oldest first.
        week = db.week_usage_since("claude_code:main", datetime.now(UTC) - timedelta(hours=1))
        assert [pct for _, pct in week] == [1.0, 1.0, 1.0]
        assert all(ts.tzinfo is not None for ts, _ in week)
        assert db.week_usage_since("claude_code:main", datetime.now(UTC) + timedelta(hours=1)) == []
        hour_ago = datetime.now(UTC) - timedelta(hours=1)
        assert db.week_usage_since("claude_code:main", hour_ago, hour_ago) == []
        assert db.oldest_week_usage("claude_code:main") == week[0][0]
        assert db.oldest_week_usage("claude_code:nobody") is None
        assert db.week_usage_before("claude_code:main", datetime.now(UTC)) == 1.0
        assert db.week_usage_before("claude_code:main", hour_ago) is None
        # #5710: the moments the meter went back to zero; a dip, 1% to 0% and the first
        # reading are not.
        points = (0.0, 40.0, 38.0, 1.0, 0.0, 90.0, 0.0)
        at = [hour_ago - timedelta(hours=9 - i) for i in range(len(points))]
        for when, pct in zip(at, points, strict=True):
            snap = replace(_snap(1.0), account_key="codex:z", seven_day_pct=pct, fetched_at=when)
            db.record_usage(snap)
        assert db.week_usage_zeroed("codex:z", at[0]) == [at[3], at[6]]
        assert db.week_usage_zeroed("codex:z", at[4]) == [at[6]]
        # #6894: with reset times kept, a reset that moved starts a week where it says so, at
        # any figure; one that wobbles by a minute does not, and an early zero still does.
        due = at[2] - timedelta(minutes=20)
        minute = timedelta(minutes=1)
        for when, pct, resets in (
            (at[0], 40.0, due),
            (at[1], 41.0, due + minute),
            (at[2], 4.0, due + timedelta(days=7)),
            (at[3], 30.0, due + timedelta(days=7)),
            (at[4], 0.0, due + timedelta(days=7)),
        ):
            snap = replace(_snap(1.0), account_key="codex:m", seven_day_pct=pct, fetched_at=when)
            db.record_usage(replace(snap, seven_day_resets_at=resets))
        assert db.week_usage_zeroed("codex:m", at[0]) == [due, at[4]]
    finally:
        db.close()


def test_latest_usage_returns_most_recent_snapshot(tmp_path):
    db = open_db(str(tmp_path / "h.db"), 30)
    try:
        for pct in (10.0, 20.0, 30.0):
            db.record_usage(_snap(pct))
        latest = db.latest_usage("claude_code:main")
        assert latest is not None
        assert latest.five_hour_pct == 30.0
        assert latest.five_hour_resets_at is None  # a reading without one has none
        # #6894: a reading's reset times come back with it.
        now = datetime.now(UTC) + timedelta(minutes=1)
        kept = replace(
            _snap(40.0),
            fetched_at=now,
            five_hour_resets_at=now + timedelta(hours=1),
            seven_day_resets_at=now + timedelta(days=2),
            month_resets_at=now + timedelta(days=20),
        )
        db.record_usage(kept)
        assert db.latest_usage("claude_code:main") == kept
    finally:
        db.close()


def test_latest_usage_none_when_empty(tmp_path):
    db = open_db(str(tmp_path / "h.db"), 30)
    try:
        assert db.latest_usage("claude_code:main") is None
    finally:
        db.close()


def test_a_database_with_the_removed_spend_tables_still_opens(tmp_path):
    """#2864 removed spend and capacity, but kept their tables: an old database that
    still holds rows in them must open and keep working, and nothing deletes them."""
    import sqlite3

    path = tmp_path / "h.db"
    Db(path).close()
    raw = sqlite3.connect(path)
    raw.execute(
        "INSERT INTO session_projects(account_key, session_id, project, updated_at)"
        " VALUES ('claude_code:main', 'sid', 'agentdeck', 1.0)"
    )
    raw.execute(
        "INSERT INTO capacity_history(account_key, window, changed_at, capacity_micros,"
        " previous_micros, reason) VALUES ('claude_code:main', 'seven_day', 1.0, 5, 4, 'r')"
    )
    raw.commit()
    raw.close()

    reopened = Db(path)
    try:
        save(reopened, lambda chats: chats.name("codex:test:sid", "Still works", By.PERSON))
        assert [title.text for title in reopened.chats.facts().titles] == ["Still works"]
    finally:
        reopened.close()
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("SELECT count(*) FROM session_projects").fetchone() == (1,)
        assert raw.execute("SELECT count(*) FROM capacity_history").fetchone() == (1,)
    finally:
        raw.close()


def test_generated_titles_migration_adds_source_to_an_existing_db(tmp_path):
    path = tmp_path / "history.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE generated_titles (session_key TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " evidence_signature TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO generated_titles VALUES (?, ?, ?, ?)",
        ("codex:test:old", "Fix refund errors", "sig-1", datetime.now(UTC).isoformat()),
    )
    connection.commit()
    connection.close()

    db = Db(path)
    try:
        # Titles that predate agent authorship are Deckhand's own.
        [title] = db.chats.facts().titles
        assert (title.text, title.by) == ("Fix refund errors", By.MADE_UP)
        save(db, lambda chats: chats.name("codex:test:old", "Name chosen by the chat", By.AGENT))
        assert [title.by for title in db.chats.facts().titles] == [By.AGENT]
    finally:
        db.close()


def test_registered_pull_requests_reattach_to_a_rescanned_session(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    state = AppState(db=db)
    state.add_pull_request("codex:test:sid", PullRequestRef("eerovil/agentdeck", 230))
    db.close()

    reopened = Db(path)
    try:
        restored = AppState(db=reopened)
        restored.replace_account_sessions(
            "codex:test",
            [
                Session(
                    key="codex:test:sid",
                    account_key="codex:test",
                    session_id="sid",
                    status=SessionStatus.IDLE,
                )
            ],
        )
        assert restored.sessions["codex:test:sid"].pull_requests == (
            PullRequestRef("eerovil/agentdeck", 230),
        )
    finally:
        reopened.close()


def test_registered_and_inferred_issues_reattach_without_duplicates(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    state = AppState(db=db)
    state.add_issue("codex:test:sid", IssueRef("eerovil/agentdeck", 961))
    db.close()

    reopened = Db(path)
    try:
        restored = AppState(db=reopened)
        restored.replace_account_sessions(
            "codex:test",
            [
                Session(
                    key="codex:test:sid",
                    account_key="codex:test",
                    session_id="sid",
                    status=SessionStatus.IDLE,
                    issue_url="https://github.com/eerovil/agentdeck/issues/961",
                )
            ],
        )
        assert restored.sessions["codex:test:sid"].issues == (
            IssueRef("eerovil/agentdeck", 961),
        )
    finally:
        reopened.close()


def test_manual_new_chat_cwd_round_trip_survives_reopen(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    assert db.load_manual_new_chat_cwd() is None
    db.record_manual_new_chat_cwd("/srv/first")
    db.record_manual_new_chat_cwd("/srv/last")
    db.close()

    reopened = Db(path)
    try:
        assert reopened.load_manual_new_chat_cwd() == "/srv/last"
    finally:
        reopened.close()


def test_account_new_chat_defaults_round_trip_survives_reopen(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    assert db.load_account_new_chat_defaults("codex:test") == {}
    db.record_account_new_chat_defaults("codex:test", "gpt-5.6-luna", "high")
    db.close()

    reopened = Db(path)
    try:
        assert reopened.load_account_new_chat_defaults("codex:test") == {
            "model": "gpt-5.6-luna",
            "effort": "high",
        }
    finally:
        reopened.close()


def test_chat_model_preference_round_trips_and_outlives_the_leg(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    # The preference is keyed by chat because a leg is exactly what it has to
    # outlive: the boundary that spends it also retires the session key (#1665).
    chat = give_chats(db, ["claude_code:main:sid-one"])[0].chat_id
    assert db.chat_model_preference(chat) == ""
    # Nothing writes these any more (#6948), and the kept rows are still read.
    db._write("INSERT INTO chat_model_preferences VALUES (?, 'opus', '')", (chat,))
    db.close()

    reopened = Db(path)
    try:
        assert reopened.chat_model_preference(chat) == "opus"
        # A second leg of the same chat reads the same preference.
        continue_chat(reopened, "claude_code:main:sid-one", "claude_code:alt:sid-two")
        successor = reopened.chat_for_session("claude_code:alt:sid-two")
        assert successor is not None and successor.chat_id == chat
        assert reopened.chat_model_preference(successor.chat_id) == "opus"
    finally:
        reopened.close()


def test_delegated_session_marker_survives_reopen_and_rescan(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    state = AppState(db=db)
    state.mark_delegated_session("codex:test:child")
    db.close()

    reopened = Db(path)
    try:
        restored = AppState(db=reopened)
        session = Session(
            key="codex:test:child",
            account_key="codex:test",
            session_id="child",
            status=SessionStatus.IDLE,
        )
        restored.replace_account_sessions("codex:test", [session])
        assert restored.sessions[session.key].is_delegated is True
    finally:
        reopened.close()


def test_delegation_parent_survives_reopen_and_nests(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    state = AppState(db=db)
    state.mark_delegated_session("codex:test:child", parent_session_id="p")
    db.close()

    reopened = Db(path)
    try:
        # The raw parent session_id is persisted, not a resolved key.
        assert reopened.chats.facts().helpers == {"codex:test:child": "p"}
        restored = AppState(db=reopened)
        assert restored.recorded_delegation_parents == {"codex:test:child": "p"}
        for s in (
            Session(
                key="claude_code:main:p",
                account_key="claude_code:main",
                session_id="p",
                status=SessionStatus.LIVE,
            ),
            Session(
                key="codex:test:child",
                account_key="codex:test",
                session_id="child",
                status=SessionStatus.LIVE,
            ),
        ):
            restored.update_session(s)
        children = restored.session_presentation().children_of
        assert [c.key for c in children["claude_code:main:p"]] == ["codex:test:child"]
    finally:
        reopened.close()


def test_delegated_sessions_migration_adds_parent_column_to_existing_db(tmp_path):
    path = tmp_path / "history.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE delegated_sessions (session_key TEXT PRIMARY KEY, created_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO delegated_sessions VALUES (?, ?)",
        ("codex:test:old", datetime.now(UTC).isoformat()),
    )
    connection.commit()
    connection.close()

    db = Db(path)
    try:
        # Old row survives the ALTER, with a NULL (thus unlisted) parent.
        assert db.chats.facts().helpers == {"codex:test:old": None}
        # The new column is usable: a parent can now be recorded and read back.
        save(db, lambda chats: chats.helper("codex:test:new", "parent-uuid"))
        assert db.chats.facts().helpers["codex:test:new"] == "parent-uuid"
    finally:
        db.close()


def test_assistant_checkpoint_round_trip(tmp_path):
    db = Db(tmp_path / "history.db")
    try:
        assert db.load_assistant_checkpoint() is None
        checkpoint = {
            "version": 1,
            "view": {"state": "ready", "summary": "One item."},
            "analysis_signature": "material-evidence",
        }
        db.record_assistant_checkpoint(checkpoint)
        assert db.load_assistant_checkpoint() == checkpoint

        replacement = {"version": 1, "view": {"state": "ready", "summary": "Clear."}}
        db.record_assistant_checkpoint(replacement)
        assert db.load_assistant_checkpoint() == replacement
    finally:
        db.close()


def test_opening_an_existing_db_drops_deckhands_acknowledgement_tables(tmp_path):
    """Done, Snooze and Pin are gone (#2599); the checkpoint they sat beside stays."""
    path = tmp_path / "history.db"
    connection = sqlite3.connect(path)
    for table in (
        "assistant_handled",
        "assistant_snooze",
        "assistant_pinned",
        "assistant_triage_stamps",
    ):
        connection.execute(f"CREATE TABLE {table} (session_key TEXT PRIMARY KEY)")
        connection.execute(f"INSERT INTO {table} VALUES ('codex:test:old')")
    connection.execute(
        "CREATE TABLE assistant_checkpoint (singleton INTEGER PRIMARY KEY"
        " CHECK (singleton = 1), payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO assistant_checkpoint VALUES (1, ?, ?)",
        ('{"version": 10, "working": ["codex:test:old"]}', datetime.now(UTC).isoformat()),
    )
    connection.commit()
    connection.close()

    db = Db(path)
    try:
        assert db.load_assistant_checkpoint() == {
            "version": 10,
            "working": ["codex:test:old"],
        }
    finally:
        db.close()
    connection = sqlite3.connect(path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()
    assert "assistant_checkpoint" in tables
    versions = applied_versions(sqlite3.connect(path))
    assert 4 in versions  # the retired step keeps its number (#2599)
    assert 12 in versions
    assert not tables & {
        "assistant_handled",
        "assistant_snooze",
        "assistant_pinned",
        "assistant_triage_stamps",
    }


def test_write_and_query_degrade_on_sqlite_error(tmp_path):
    # The durability seam swallows sqlite errors and degrades — this pins the one
    # consolidated contract instead of an arbitrary per-method except.
    db = Db(tmp_path / "degrade.db")

    class _Boom:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *a, **k):
            raise sqlite3.OperationalError("forced")

    db._conn = _Boom()
    db.record_usage(_snap(1.0))  # a write must degrade (not raise)
    assert db.recent_five_hour("claude_code:main") == []  # a query returns its default


def test_a_plain_read_never_waits_on_the_write_lock(tmp_path):
    """#4881: a slow read held every other thread's read, the event loop's included, behind
    the one lock. A plain read now uses its thread's own connection: it answers while the lock
    is held, and still sees a write that committed before it."""
    db = Db(tmp_path / "readers.db")
    assert db.set_work_title("github_issue:o/r#1", "First")
    with db._lock, ThreadPoolExecutor(max_workers=1) as pool:
        titles = pool.submit(db.work_titles).result(timeout=5)
        rows = pool.submit(db._query, "SELECT title FROM work_metadata").result(timeout=5)
    assert titles == {"github_issue:o/r#1": "First"}
    assert rows == [("First",)]
    # #4894: a commit does not wait on a disk sync; 1 is NORMAL, where 2 (FULL) synced each.
    assert db._conn.execute("PRAGMA synchronous").fetchone() == (1,)
    with pytest.raises(sqlite3.OperationalError):
        db._reader().execute("DELETE FROM work_metadata")  # a read connection cannot write


def test_a_failed_read_drops_its_connection_and_close_ends_them_all(tmp_path):
    db = Db(tmp_path / "readers.db")
    first = db._reader()
    assert db._query("SELECT nothing FROM no_such_table") == []
    assert db._reader() is not first  # the failure dropped it; this read reopened
    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(db._reader).result()
    assert other is not db._reader()
    db.close()
    for conn in (db._reader(), other):
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    assert db.work_titles() == {}  # a closed store reads as empty, as it did before


def test_close_waits_for_a_read_under_way_in_another_thread(tmp_path):
    """#5590: shutdown cancels a task but not its worker thread, and closing the connection
    under that thread's running read crashed the process."""
    db = Db(tmp_path / "readers.db")
    assert db.set_work_title("github_issue:o/r#1", "First")
    with db._reading() as conn:
        closer = threading.Thread(target=db.close)
        closer.start()
        deadline = time.monotonic() + 5
        while not db._closed and time.monotonic() < deadline:
            closer.join(0.001)
        assert db._closed  # ``close`` has begun, so what follows tells waiting from not
        closer.join(0.05)
        rows = conn.execute("SELECT title FROM work_metadata").fetchall()
        assert closer.is_alive()
    closer.join(5)
    assert not closer.is_alive()
    assert rows == [("First",)]
    with pytest.raises(sqlite3.ProgrammingError):
        db._query_or_raise("SELECT title FROM work_metadata")


def test_a_threads_read_connection_closes_when_the_thread_ends(tmp_path):
    """Not at the next cycle collection: threads come and go, and their files piled up."""
    db = Db(tmp_path / "readers.db")
    conns = []

    def read() -> None:
        db.work_titles()
        conns.append(db._reader())

    threads = [threading.Thread(target=read) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(conns) == 5
    for conn in conns:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def test_usage_history_pruned_on_open(tmp_path):
    from datetime import timedelta

    path = tmp_path / "prune.db"
    db = Db(path, retention_days=1)
    old_ts = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    db._write(
        "INSERT INTO usage_history(account_key, ts, five_hour_pct, seven_day_pct)"
        " VALUES (?, ?, ?, ?)",
        ("claude_code:main", old_ts, 5.0, None),
    )
    db.record_usage(_snap(9.0))
    db.close()
    reopened = Db(path, retention_days=1)  # prune runs on open
    assert reopened.recent_five_hour("claude_code:main") == [9.0]  # old row pruned
    reopened.close()


def test_retention_zero_keeps_everything(tmp_path):
    from datetime import timedelta

    path = tmp_path / "keep.db"
    db = Db(path, retention_days=0)
    old_ts = (datetime.now(UTC) - timedelta(days=100)).isoformat()
    db._write(
        "INSERT INTO usage_history(account_key, ts, five_hour_pct, seven_day_pct)"
        " VALUES (?, ?, ?, ?)",
        ("claude_code:main", old_ts, 5.0, None),
    )
    db.close()
    reopened = Db(path, retention_days=0)  # 0 disables pruning
    assert reopened.recent_five_hour("claude_code:main") == [5.0]
    reopened.close()


def test_session_token_binding_survives_reopen(tmp_path):
    path = tmp_path / "h.db"
    db = Db(path)
    state = AppState(db=db)
    state.bind_session_token("tok-abc", "codex:test:thread-1")
    # Re-binding the same pair is a no-op; a re-used token follows the new session.
    state.bind_session_token("tok-abc", "codex:test:thread-1")
    # A Continue armed on a bound token still needs its bind (#6753).
    state.bind_session_token("tok-armed", "codex:test:thread-2")
    db._write(
        "INSERT INTO chat_successors(token, source_session_key, reserved_at)"
        " VALUES ('tok-armed', 'codex:test:source', '2026-12-29')"
    )
    assert db.settled_session_tokens() == {"tok-abc": "codex:test:thread-1"}
    db.close()

    reopened = Db(path)
    try:
        restored = AppState(db=reopened)
        assert restored.session_key_for_token("tok-abc") == "codex:test:thread-1"
        assert restored.session_key_for_token("tok-missing") is None
    finally:
        reopened.close()


def test_live_state_finds_a_token_written_by_the_runtime_connection(tmp_path):
    path = tmp_path / "control.db"
    web_db = Db(path)
    runtime_db = Db(path)
    state = AppState(db=web_db, budget_db=web_db)
    try:
        runtime_db.record_session_token("tok-runtime", "claude_code:main:sid-1")

        assert state.session_key_for_token("tok-runtime") == "claude_code:main:sid-1"
        assert state.session_tokens["tok-runtime"] == "claude_code:main:sid-1"
    finally:
        runtime_db.close()
        web_db.close()


# The exact shape the live database carried before #579: created by a build whose
# session_budgets had no boss_granted, plus a column that build added and current
# code knows nothing about.
_PRE_GRANT_BUDGETS = """
CREATE TABLE session_budgets (
    session_key TEXT PRIMARY KEY,
    limit_micros INTEGER NOT NULL,
    spent_micros INTEGER,
    unpriced_tokens INTEGER NOT NULL DEFAULT 0,
    partial INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    default_kind TEXT
)
"""


def test_a_column_added_to_the_schema_reaches_every_existing_table(tmp_path):
    """The general form of #579: no declared column may be unreachable on reopen."""
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.execute(_PRE_GRANT_BUDGETS)
    # generated_titles.source and delegated_sessions.parent_session_id were both
    # added after their tables shipped, so they exercise the same seam.
    connection.execute(
        "CREATE TABLE generated_titles (session_key TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " evidence_signature TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE delegated_sessions (session_key TEXT PRIMARY KEY, created_at TEXT NOT NULL)"
    )
    connection.commit()
    connection.close()

    db = Db(path)
    try:
        for table, columns in _declared_columns().items():
            present = {
                row[1] for row in db._conn.execute(f"PRAGMA table_info({table})")
            }
            assert {name for name, *_ in columns} <= present, table
    finally:
        db.close()


def test_an_upgrade_drops_the_removed_tables_and_keeps_the_rest(tmp_path):
    """Pausing a Work (#5707) and guessing a thread's Work (#6491) were removed, so their tables
    go with the rows still in them."""
    path = tmp_path / "legacy.db"
    Db(path).close()
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE work_paused (work_id TEXT PRIMARY KEY, paused_at TEXT)")
    connection.execute("INSERT INTO work_paused VALUES ('acme/app#1', '2026-12-01')")
    connection.execute("CREATE TABLE message_matches (place TEXT PRIMARY KEY, work_id TEXT)")
    connection.execute("INSERT INTO message_matches VALUES ('spaces/a', 'acme/app#1')")
    connection.execute(
        "INSERT INTO work_threads (work_id, place, service, source, linked_at)"
        " VALUES ('acme/app#1', 'spaces/a', 'Google Chat', 'owner', '2026-12-28')"
    )
    connection.execute("DELETE FROM schema_migrations WHERE version >= 28")
    connection.commit()
    connection.close()

    for _ in range(2):  # the upgrade, then an ordinary start after it
        db = Db(path)
        try:
            tables = {r[0] for r in db._conn.execute("SELECT name FROM sqlite_master")}
            linked = db.linked_places()
        finally:
            db.close()
        assert not {"work_paused", "message_matches"} & tables and "work_starred" in tables
        assert set(linked) == {"spaces/a"}  # what the owner linked stays


def test_a_schema_error_is_logged_loudly_not_swallowed(tmp_path, caplog):
    db = Db(tmp_path / "h.db")
    try:
        with caplog.at_level(logging.DEBUG, logger="agentdeck.db"):
            assert db._query("SELECT nope FROM session_budgets") == []
            db._write("INSERT INTO no_such_table(a) VALUES (1)")
    finally:
        db.close()
    levels = {record.levelno for record in caplog.records}
    assert levels == {logging.ERROR}


def test_a_save_dropped_for_a_locked_database_is_a_warning_naming_the_table(tmp_path, caplog):
    """#6753: after the whole wait the save is lost, and only a debug line said so."""
    db = Db(tmp_path / "h.db")
    other = sqlite3.connect(tmp_path / "h.db")
    try:
        db._conn.execute("PRAGMA busy_timeout = 1")
        other.execute("BEGIN IMMEDIATE")
        with caplog.at_level(logging.DEBUG, logger="agentdeck.db"):
            assert db._write("DELETE FROM session_budgets WHERE session_key = ?", ("s1",)) is False
            db._write_many("DELETE FROM session_budgets WHERE session_key = ?", [("s1",)])
            # Saves that open their own transaction say it too.
            now = datetime.now(UTC)
            assert db.finish_work("s1", now) is False
            assert db.note_work_opened(["s1"], now) is False
            assert db.set_work_title("s1", "Title") is False
            db.start_work_stops(now)
    finally:
        other.close()
        db.close()
    assert {record.levelno for record in caplog.records} == {logging.WARNING}
    said = [r.getMessage().removesuffix(" failed: database is locked") for r in caplog.records]
    assert said == [
        *["db write DELETE FROM session_budgets WHERE session_key"] * 2,
        "db work_signoff write",
        "db work_opened write",
        "db work_metadata write",
        "db work_stops_started write",
    ], "each names its table and never a value"


def test_saved_quick_phrases_survive_a_reopen_and_reset_restores_the_builtins(tmp_path):
    """The edited ⚡ list is one ordered setting: order is part of the value, and
    forgetting it is what hands the composer back to the built-in vocabulary."""
    from agentdeck.composer_phrases import (
        DEFAULT_COMPOSER_PHRASES,
        ComposerPhrase,
        composer_phrases,
    )

    path = tmp_path / "phrases.db"
    db = open_db(str(path), 30)
    try:
        assert db.load_composer_phrases() == ()
        assert composer_phrases(db) == DEFAULT_COMPOSER_PHRASES
        db.record_composer_phrases(
            [
                ComposerPhrase("Ship", "Merge it and deploy."),
                ComposerPhrase("Hold", "Stop and wait for me."),
            ]
        )
    finally:
        db.close()

    reopened = open_db(str(path), 30)
    try:
        assert [phrase.label for phrase in reopened.load_composer_phrases()] == [
            "Ship",
            "Hold",
        ]
        # A later save replaces the whole list rather than merging into it, so a
        # removed phrase cannot linger behind the one that replaced it.
        reopened.record_composer_phrases([ComposerPhrase("Hold", "Stop and wait.")])
        assert reopened.load_composer_phrases() == (
            ComposerPhrase("Hold", "Stop and wait."),
        )
        reopened.clear_composer_phrases()
        assert composer_phrases(reopened) == DEFAULT_COMPOSER_PHRASES
    finally:
        reopened.close()


def test_scheduled_message_survives_reopen_and_retries_a_dispatching_row(tmp_path):
    path = tmp_path / "scheduled.db"
    created_at = datetime.now(UTC)
    message = ScheduledMessage(
        id="scheduled-action-123",
        chat_id="chat-1",
        text="Check the build",
        effort="high",
        due_at=created_at + timedelta(minutes=5),
        created_at=created_at,
        # Only a send held for a restarting runtime is drawn in its chat (#2847).
        hold_reason=RUNTIME_HOLD,
        interaction_answer=HeldAnswer(
            "codex:test:sid", "tok-1", "question", "print", {"q": ["yes"]}, "accept"
        ),
    )
    db = Db(path)
    try:
        assert db.record_scheduled_message(message) == message
        # A safe client retry keeps the first due time instead of postponing it.
        replay = db.record_scheduled_message(
            replace(message, due_at=created_at + timedelta(minutes=6))
        )
        assert replay == message
        assert db.claim_scheduled_message(message.id) is True
    finally:
        db.close()

    reopened = Db(path)
    try:
        visible = reopened.load_visible_scheduled_messages("chat-1")
        assert len(visible) == 1
        assert visible[0].state == "dispatching"
        # A restart retries a claim whose provider outcome was uncertain.
        assert reopened.load_due_scheduled_messages(
            created_at + timedelta(minutes=10)
        ) == visible
        assert reopened.claim_scheduled_message(message.id) is True
        reopened.settle_scheduled_message(message.id, "delivered")
        assert reopened.load_visible_scheduled_messages("chat-1") == ()
    finally:
        reopened.close()


def test_the_next_scheduled_due_time_is_the_earliest_waiting_row_after_now(tmp_path):
    """#2865: the scheduler sleeps until this instead of looking every second."""
    now = datetime.now(UTC)
    db = Db(tmp_path / "scheduled.db")
    try:
        assert db.next_scheduled_message_due(now) is None
        for name, minutes in (("due", -1), ("soon", 5), ("later", 9)):
            db.record_scheduled_message(
                ScheduledMessage(name, "chat-1", name, now + timedelta(minutes=minutes), now)
            )
        assert db.next_scheduled_message_due(now) == now + timedelta(minutes=5)
        # A claimed row is no longer waiting for its time.
        db.claim_scheduled_message("soon")
        assert db.next_scheduled_message_due(now) == now + timedelta(minutes=9)
    finally:
        db.close()


def test_scheduled_message_handoffs_name_each_chat_being_sent_to(tmp_path):
    """#3084: a due row still to send or one delivered, from its newest moment, per chat; one
    that stays unsent past ``since`` (a target that never resolves) counts no longer."""
    now = datetime.now(UTC)
    db = Db(tmp_path / "scheduled.db")
    try:
        for name, chat, minutes in (
            ("due", "chat-1", -1), ("future", "chat-2", 5), ("sent", "chat-3", -1),
            ("stuck", "chat-4", -10),
        ):
            db.record_scheduled_message(
                ScheduledMessage(name, chat, name, now + timedelta(minutes=minutes), now)
            )
        db.claim_scheduled_message("sent")
        db.settle_scheduled_message("sent", "delivered")
        since = now - timedelta(minutes=2)
        found = db.scheduled_message_handoffs(now, since)
        # A row counts from its due time or its last move, whichever is later.
        assert set(found) == {"chat-1", "chat-3", "chat-4"}
        assert all(at >= now for at in found.values())
        later = datetime.now(UTC) + timedelta(minutes=10)
        assert db.scheduled_message_handoffs(later, later - timedelta(minutes=2)) == {}
        # A keep-warm ping hands its chat nothing to do (#4737): no handoff, never due,
        # never shown, stored once, and a refusal stays on the row.
        assert not db.chat_has_undelivered_message("chat-5")
        assert db.chat_has_undelivered_message("chat-2")
        assert db.record_keep_warm("keep-warm:chat-5:1", "chat-5", "ping")
        assert not db.record_keep_warm("keep-warm:chat-5:1", "chat-5", "ping")
        now = datetime.now(UTC)
        assert "chat-5" not in db.scheduled_message_handoffs(now, since)
        assert "keep-warm:chat-5:1" not in {m.id for m in db.load_due_scheduled_messages(later)}
        assert db.load_visible_scheduled_messages("chat-5") == ()
        assert not db.chat_has_undelivered_message("chat-5")
        assert db.deck_message_ids("chat-5", ["ping"])["ping"][0][0] == "keep-warm:chat-5:1"
        db.fail_keep_warm("keep-warm:chat-5:1", "worker_not_live")
        db.fail_keep_warm("sent", "never a ping")
        assert db.deck_message_ids("chat-5", ["ping"]) == {}
        assert db.load_visible_scheduled_messages("chat-5") == ()
        assert not db.record_keep_warm("keep-warm:chat-5:1", "chat-5", "ping")
        assert "chat-3" in db.scheduled_message_handoffs(now, since)
    finally:
        db.close()


def test_scheduled_message_ids_since_find_the_releases_notices_in_one_chat(tmp_path):
    """#4253: a merge wait asks whether the release's merge notice reached its chat lately."""
    now = datetime.now(UTC)
    db = Db(tmp_path / "scheduled.db")
    try:
        for name, chat, minutes in (
            ("work-release:o/r#1:live-check:o/r#2", "chat-1", 0),
            ("work-release:o/r#1:old", "chat-1", -60),
            ("wake-on:abc", "chat-1", 0),
            ("work-release:o/r#3:live-check:o/r#4", "chat-2", 0),
        ):
            at = now + timedelta(minutes=minutes)
            db.record_scheduled_message(ScheduledMessage(name, chat, name, at, at))
        since = now - timedelta(minutes=30)
        found = db.scheduled_message_ids_since("chat-1", "work-release:", since)
        assert found == ["work-release:o/r#1:live-check:o/r#2"]
    finally:
        db.close()


def test_only_the_owning_chat_can_cancel_a_scheduled_message(tmp_path):
    db = Db(tmp_path / "scheduled-cancel.db")
    message = ScheduledMessage(
        id="scheduled-action-456",
        chat_id="chat-1",
        text="Do this later",
        due_at=datetime.now(UTC) + timedelta(minutes=5),
        created_at=datetime.now(UTC),
    )
    try:
        assert db.record_scheduled_message(message) == message
        assert db.cancel_scheduled_message(message.id, "other-chat") is False
        assert db.cancel_scheduled_message(message.id, "chat-1") is True
        assert db.load_visible_scheduled_messages("chat-1") == ()
    finally:
        db.close()


def test_permission_prompt_override_defaults_off_and_roundtrips(tmp_path):
    path = tmp_path / "permission-prompts.db"
    db = Db(path, 30)
    key = "codex:main:thread-1"

    assert not db.permission_prompts_allowed(key)
    assert db.permission_prompts_previous_policy(key) is None
    original_policy = {"reject": {"rules": [{"type": "network"}]}}
    db.set_permission_prompts(key, True, original_policy)
    assert db.permission_prompts_allowed(key)
    assert db.permission_prompts_previous_policy(key) == original_policy
    db.close()

    reopened = Db(path, 30)
    try:
        assert reopened.permission_prompts_allowed(key)
        assert reopened.permission_prompts_previous_policy(key) == original_policy
        reopened.set_permission_prompts(key, False)
        assert not reopened.permission_prompts_allowed(key)
        assert reopened.permission_prompts_previous_policy(key) is None
    finally:
        reopened.close()


def test_legacy_permission_prompt_table_gains_restorable_policy(tmp_path):
    path = tmp_path / "legacy-permission-prompts.db"
    key = "codex:main:thread-1"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE session_permission_prompts (
                session_key TEXT PRIMARY KEY,
                enabled_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO session_permission_prompts(session_key, enabled_at) VALUES (?, ?)",
            (key, "2026-08-21T06:24:47+00:00"),
        )

    db = Db(path, 30)
    try:
        columns = {
            row[1]
            for row in db._conn.execute(
                "PRAGMA table_info(session_permission_prompts)"
            )
        }
        assert "previous_policy_json" in columns
        assert db.permission_prompts_allowed(key)
        # The old table did not record this value. Preserve that fact instead of
        # inventing a policy that may make an autonomous session more permissive.
        assert db.permission_prompts_previous_policy(key) is None
        assert db.set_permission_prompts(key, False) is True
        assert not db.permission_prompts_allowed(key)
    finally:
        db.close()


# --- poller review history, keyed by repository and commit (#1122) ---

def _verdict(sha="a" * 40, verdict="pass", result="release", repo="org/store", at=None):
    from agentdeck.models import PollerReviewVerdict

    return PollerReviewVerdict(
        repo=repo,
        sha=sha,
        verdict=verdict,
        result=result,
        pull_request=f"{repo}#7",
        issue_repo="org/store",
        issue_number=5,
        auto=True,
        generation="gen1",
        reviewed_at=datetime(2026, 7, 25, 12, tzinfo=UTC),
        recorded_at=at or datetime(2026, 7, 25, 12, 1, tzinfo=UTC),
    )


def test_a_review_verdict_round_trips(tmp_path):
    db = Db(tmp_path / "h.db", 30)
    db.record_poller_review_verdict(_verdict())

    found = db.poller_review_verdict("org/store", "a" * 40)
    assert found is not None
    assert (found.verdict, found.result, found.auto) == ("pass", "release", True)
    assert found.pull_request == "org/store#7" and found.issue_number == 5
    assert found.reviewed_at == datetime(2026, 7, 25, 12, tzinfo=UTC)
    db.close()


def test_re_reviewing_a_commit_replaces_its_row_rather_than_adding_one(tmp_path):
    """The poller may hand the same record over twice when its own cleanup failed."""
    db = Db(tmp_path / "h.db", 30)
    db.record_poller_review_verdict(_verdict(verdict="changes-needed", result="handback"))
    db.record_poller_review_verdict(_verdict())

    rows = db.load_poller_review_verdicts()
    assert len(rows) == 1 and rows[0].verdict == "pass"
    db.close()


def test_the_same_commit_in_two_repositories_is_two_reviews(tmp_path):
    db = Db(tmp_path / "h.db", 30)
    db.record_poller_review_verdict(_verdict(repo="org/store"))
    db.record_poller_review_verdict(_verdict(repo="org/other"))

    assert len(db.load_poller_review_verdicts()) == 2
    assert [r.repo for r in db.load_poller_review_verdicts(repo="org/other")] == ["org/other"]
    db.close()


def test_review_history_reads_newest_first(tmp_path):
    db = Db(tmp_path / "h.db", 30)
    db.record_poller_review_verdict(
        _verdict(sha="b" * 40, at=datetime(2026, 7, 25, 12, tzinfo=UTC))
    )
    db.record_poller_review_verdict(
        _verdict(sha="c" * 40, at=datetime(2026, 7, 25, 13, tzinfo=UTC))
    )

    assert [r.sha[0] for r in db.load_poller_review_verdicts()] == ["c", "b"]
    assert [r.sha[0] for r in db.load_poller_review_verdicts(limit=1)] == ["c"]
    db.close()


def test_old_review_rows_survive_a_reopened_database(tmp_path):
    """#6096: nothing writes these rows any more, but what is stored stays."""
    path = tmp_path / "h.db"
    db = Db(path, 30)
    head = "a" * 40
    assert add_review_event(db, "Org/Store#9", head, "asked", "k1", 1.0, {"chat": "org/r#4"})
    assert add_review_event(db, "org/store#9", head, "findings", "k2", 2.0, {"text": "one"})
    assert not add_review_event(db, "org/store#9", head, "findings", "k2", 2.0)
    db._conn.execute("INSERT INTO review_events_kept SELECT * FROM review_events")
    db._conn.commit()
    db.close()

    db = Db(path, 30)
    rows = db._conn.execute("SELECT pull, head, kind, at FROM review_events ORDER BY at")
    assert rows.fetchall() == [
        ("org/store#9", head, "asked", 1.0),
        ("org/store#9", head, "findings", 2.0),
    ]
    assert db._conn.execute("SELECT COUNT(*) FROM review_events_kept").fetchone()[0] == 2
    db.close()


def test_the_old_chat_review_heads_table_is_dropped_with_its_rows(tmp_path):
    """#3956: migration 19 drops it; nothing is copied into the review history."""
    path = tmp_path / "h.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE chat_review_heads (chat_repository TEXT NOT NULL,"
        " chat_number INTEGER NOT NULL, target_repo TEXT NOT NULL,"
        " target_number INTEGER NOT NULL, head_sha TEXT NOT NULL, recorded_at TEXT NOT NULL,"
        " PRIMARY KEY (chat_repository, chat_number))"
    )
    old.execute(
        "INSERT INTO chat_review_heads VALUES (?, ?, ?, ?, ?, ?)",
        ("org/review-chats", 40, "Org/Store", 3300, "e" * 40, "2026-09-01T00:00:00+00:00"),
    )
    old.commit()
    old.close()

    Db(path, 30).close()
    connection = sqlite3.connect(path)
    try:
        assert {13, 19} <= set(applied_versions(connection))
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    finally:
        connection.close()
    assert "chat_review_heads" not in tables and "chat_review_heads_2637" not in tables
    Db(path, 30).close()  # opening again is a no-op


def test_latest_context_delivery_keeps_the_run_from_a_completed_noop(tmp_path):
    db = Db(tmp_path / "generations.db")
    try:
        row = db.reserve_context_delivery(
            replace(_context_row(), run_id="generation-1")
        )
        assert row is not None
        assert db.mark_completed(row.action_id, final_accepted=True, final_action="queued")

        latest = db.latest_context_delivery(
            "codex", "codex:main", "worker-1", "source"
        )
        assert latest is not None and latest.run_id == "generation-1"
        assert (
            db.latest_executed_context_cycle(
                "codex", "codex:main", "worker-1", "source"
            )
            is None
        )
    finally:
        db.close()
