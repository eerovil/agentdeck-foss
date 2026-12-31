"""The outcomes the old automatic runs left (#2159), which the Work pages still read."""

from __future__ import annotations

import sqlite3

from agentdeck.run_execution import SCHEMA, StoredOutcome, read_outcomes


def test_the_old_outcomes_are_read_and_never_written(tmp_path):
    database = tmp_path / "deck.db"
    assert read_outcomes(database, "o/r#1") == []
    assert not database.exists()
    conn = sqlite3.connect(database)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO run_execution_outcomes (work_id, run_id, execution_state, observed_at)"
        " VALUES ('o/r#1', 'g1', 'ended', 5.0), ('o/r#2', 'g2', 'running', 6.0)"
    )
    conn.commit()
    conn.close()
    assert read_outcomes(database, "o/r#1") == [StoredOutcome("g1", "ended", observed_at=5.0)]
    database.write_bytes(b"not a database" * 100)
    assert read_outcomes(database, "o/r#1") is None, "unknown, never none"
