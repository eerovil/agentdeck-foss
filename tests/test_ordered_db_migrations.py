import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier

import pytest
from chat_rows import reports

from agentdeck import db as db_module
from agentdeck.db import Db, _declared_columns, open_db
from agentdeck.db_migrations import MIGRATIONS, applied_versions, apply_ordered_migrations
from agentdeck.sqlite_open import OPEN_LOCK_WAIT_S


def _legacy_database(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE session_budgets (
            session_key TEXT PRIMARY KEY,
            limit_micros INTEGER NOT NULL,
            spent_micros INTEGER,
            unpriced_tokens INTEGER NOT NULL DEFAULT 0,
            partial INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            default_kind TEXT
        );
        CREATE TABLE generated_titles (
            session_key TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            evidence_signature TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE delegated_sessions (
            session_key TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );
        CREATE TABLE assistant_handled (
            session_key TEXT PRIMARY KEY,
            evidence_signature TEXT NOT NULL,
            handled_at TEXT NOT NULL
        );
        CREATE TABLE session_permission_prompts (
            session_key TEXT PRIMARY KEY,
            enabled_at TEXT NOT NULL
        );
        CREATE TABLE usage_history (
            account_key TEXT NOT NULL,
            ts TEXT NOT NULL,
            five_hour_pct REAL,
            seven_day_pct REAL
        );
        """
    )
    now = datetime.now(UTC).isoformat()
    connection.execute(
        "INSERT INTO generated_titles VALUES (?, ?, ?, ?)",
        ("codex:test:old", "Old title", "sig", now),
    )
    connection.execute(
        "INSERT INTO delegated_sessions VALUES (?, ?)",
        ("codex:test:child", now),
    )
    connection.execute(
        "INSERT INTO assistant_handled VALUES (?, ?, ?)",
        ("codex:test:old", "evidence", now),
    )
    connection.execute(
        "INSERT INTO session_permission_prompts VALUES (?, ?)",
        ("codex:test:old", now),
    )
    connection.commit()
    connection.close()


def test_ordered_migrations_are_idempotent(tmp_path):
    path = tmp_path / "idempotent.db"
    _legacy_database(path)
    first = Db(path)
    versions = applied_versions(first._conn)
    first.close()

    second = Db(path)
    try:
        assert applied_versions(second._conn) == versions
        count = second._conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert count == len(MIGRATIONS)
    finally:
        second.close()


def test_ordered_migrations_tolerate_two_processes_opening_together(tmp_path):
    path = tmp_path / "concurrent.db"
    _legacy_database(path)
    barrier = Barrier(2)
    expected = tuple(m.version for m in MIGRATIONS)

    def migrate() -> tuple[int, ...]:
        connection = sqlite3.connect(path, timeout=OPEN_LOCK_WAIT_S)
        try:
            barrier.wait()
            with connection:
                apply_ordered_migrations(connection)
            return applied_versions(connection)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(migrate) for _ in range(2)]
        results = tuple(future.result() for future in futures)

    assert results == (expected, expected)


def test_opening_waits_out_another_openers_upgrade_but_running_does_not(tmp_path, monkeypatch):
    """The other opener's upgrade outlasted SQLite's default 5 s on a busy disk (#4144)."""
    waits = []

    def record_the_wait(connection):
        waits.append(connection.execute("PRAGMA busy_timeout").fetchone()[0])
        apply_ordered_migrations(connection)

    monkeypatch.setattr(db_module, "apply_ordered_migrations", record_the_wait)
    db = Db(tmp_path / "wait.db")
    try:
        assert waits == [OPEN_LOCK_WAIT_S * 1000]
        assert db._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        db.close()


def test_the_oldest_database_on_the_host_gains_the_columns_once_inferred(tmp_path):
    """Migration 10 states the columns the removed inferred upgrader still added (#2601).

    The tables are in the shape of the #1254 spike database, the oldest on the host.
    """
    path = tmp_path / "spike.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE sessions_seen (
            session_key TEXT PRIMARY KEY, account_key TEXT, title TEXT, cwd TEXT,
            first_seen TEXT, last_seen TEXT
        );
        CREATE TABLE session_attention_reports (
            session_key TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE session_open_questions (
            session_key TEXT PRIMARY KEY, question TEXT NOT NULL, asked_at TEXT NOT NULL,
            source TEXT NOT NULL, asked_seq INTEGER NOT NULL, observed_seq INTEGER NOT NULL,
            answered_seq INTEGER
        );
        INSERT INTO session_attention_reports
            VALUES ('codex:test:a', 'waiting', '2026-09-01T00:00:00+00:00');
        """
    )
    connection.commit()
    connection.close()

    db = Db(path)
    try:
        declared = _declared_columns()
        for table in ("sessions_seen", "session_attention_reports", "session_open_questions"):
            actual = tuple(
                (str(name), str(decl), bool(notnull), default)
                for _cid, name, decl, notnull, default, _pk in db._conn.execute(
                    f"PRAGMA table_info({table})"
                )
            )
            assert {c[0]: c[1:] for c in actual} == {c[0]: c[1:] for c in declared[table]}
        assert reports(db)["codex:test:a"].detail == ""
        assert 10 in applied_versions(db._conn)
    finally:
        db.close()


def test_an_old_question_claim_survives_and_names_no_question(tmp_path):
    """#5753: a claim from before holds its answer, and no epic is told of it."""
    from agentdeck.question_answer_store import NewClaim

    path = tmp_path / "claims.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE question_answer_claims (
            chat_id TEXT NOT NULL, question_key TEXT NOT NULL, answer_digest TEXT NOT NULL,
            answer TEXT NOT NULL, claimed_at TEXT NOT NULL, PRIMARY KEY (chat_id, question_key)
        );
        """
    )
    connection.execute(
        "INSERT INTO question_answer_claims VALUES ('c', 'old', 'd', 'yes', ?)",
        (datetime.now(UTC).isoformat(),),
    )
    connection.commit()
    connection.close()
    db = Db(path)
    try:
        assert db.claim_answers("c", {"old": NewClaim("other", "no")})[0].answer == "yes"
        assert db.claim_answers("c", {"new": NewClaim("d", "no", "Which?", "box-1")})[0] is None
        # The old one names no question, so only the new one is there for an epic.
        assert [row[3:5] for row in db.untold_answers(datetime.min.replace(tzinfo=UTC))] == [
            ("Which?", "no")
        ]
        assert db._query("SELECT DISTINCT source FROM question_answer_claims") == [("unknown",)]
    finally:
        db.close()


def test_joined_pull_requests_on_no_list_are_put_on_their_chats_once(tmp_path):
    """#6016: only ones still joined and registered nowhere; existing rows stay as they are."""
    path = tmp_path / "joined.db"
    Db(path).close()
    connection = sqlite3.connect(path)
    connection.execute("DELETE FROM schema_migrations WHERE version = 31")
    connection.executemany(
        "INSERT INTO work_pull_links(work_id, pull, target, event, at, by_chat)"
        " VALUES ('w', ?, 'main', ?, 't', ?)",
        [
            ("o/r#1", "add", "chat"),
            ("o/r#2", "add", "chat"),
            ("o/r#2", "remove", "chat"),
            ("o/r#3", "add", "chat"),
            ("o/r#4", "add", ""),
            ("o/r#5", "add", "chat"),
            ("o/r#5", "remove", "chat"),
            ("o/r#5", "add", "chat"),
        ],
    )
    connection.execute("INSERT INTO session_pull_requests VALUES ('other', 'O/R', 3, 't0', '')")
    connection.commit()
    connection.close()
    for _ in range(2):
        db = Db(path)
        try:
            rows = db._conn.execute(
                "SELECT session_key, repository, number, work_id FROM session_pull_requests"
                " ORDER BY number"
            ).fetchall()
            db._conn.execute("DELETE FROM schema_migrations WHERE version = 31")
            db._conn.commit()
        finally:
            db.close()
        assert [tuple(r) for r in rows] == [
            ("chat", "o/r", 1, "w"),
            ("other", "O/R", 3, ""),
            ("chat", "o/r", 5, "w"),
        ]


def test_open_db_applies_every_migration(tmp_path):
    db = open_db(str(tmp_path / "control.db"), 30)
    try:
        assert applied_versions(db._conn) == tuple(m.version for m in MIGRATIONS)
    finally:
        db.close()


def test_open_db_refuses_rather_than_running_without_a_store(tmp_path):
    corrupt = tmp_path / "agentdeck.db"
    corrupt.write_bytes(b"not a database" * 100)
    with pytest.raises(RuntimeError, match="control-plane storage unavailable"):
        open_db(str(corrupt), 30)


def test_an_old_database_keeps_its_boss_windows_and_loses_the_secretary_tables(tmp_path):
    """Migration 11 replaces the Secretary cleanup that ran on every open (#1851, #2601).

    The windows are copied into ``boss_turn_windows`` before the drop, including
    when that table does not exist yet, and a window already there is kept.
    Migration 17 drops the removed message pins the same way (#3478), and 21 the Ship now
    follow-up records, replaced by ``shipped_heads`` (#4212).
    """
    path = tmp_path / "secretary.db"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE secretary_attempt_windows (
            session_key TEXT PRIMARY KEY, opened_at TEXT NOT NULL
        );
        INSERT INTO secretary_attempt_windows
            VALUES ('codex:test:old', '2026-08-01T00:00:00+00:00');
        CREATE TABLE secretary_desks (id TEXT PRIMARY KEY);
        CREATE TABLE secretary_issue_nudges (id TEXT PRIMARY KEY);
        CREATE TABLE message_pins (session_key TEXT, event_seq INTEGER);
        INSERT INTO message_pins VALUES ('codex:test:old', 1);
        CREATE TABLE shipped_follow_ups (pull TEXT, head TEXT, follow_up TEXT);
        """
    )
    connection.commit()
    connection.close()

    db = Db(path)
    try:
        tables = {
            str(row[0])
            for row in db._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert not {t for t in tables if t.startswith(("secretary_", "desk_"))}
        assert "message_pins" not in tables
        assert "shipped_follow_ups" not in tables and "shipped_heads" in tables
        assert db._conn.execute(
            "SELECT session_key, opened_at FROM boss_turn_windows"
        ).fetchall() == [("codex:test:old", "2026-08-01T00:00:00+00:00")]
        assert 11 in applied_versions(db._conn)
    finally:
        db.close()

    reopened = Db(path)  # the ledger makes the second open a no-op
    try:
        assert reopened._conn.execute("SELECT COUNT(*) FROM boss_turn_windows").fetchone() == (1,)
    finally:
        reopened.close()
