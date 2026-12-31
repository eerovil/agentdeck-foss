"""What became of the old automatic runs (#2159): history the Work pages still read.

The runtime wrote these rows while it ran the agents itself. Nothing has written one since the
old core went (#6849).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

# Nothing in one of these states can still write the Work's workspace. Everything else,
# ``uncertain`` included, is treated as if it could.
SAFE_STATES = frozenset({"ended", "died", "stopped", "not_started"})
# The longest chain of Continues one observation follows.
MAX_CONTINUATIONS = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_execution_outcomes (
    work_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    execution_state TEXT NOT NULL,
    reason_code TEXT NOT NULL DEFAULT '',
    last_activity_at REAL,
    terminal_result_at REAL,
    stop_requested_at REAL,
    stop_reason TEXT NOT NULL DEFAULT '',
    stopped_at REAL,
    observed_at REAL NOT NULL,
    PRIMARY KEY (work_id, run_id)
);
-- The outcomes that may still be executing, so asking which Works are current reads only
-- those rows and never the retained history (#2201).
CREATE INDEX IF NOT EXISTS run_execution_outcomes_open
    ON run_execution_outcomes (work_id, run_id)
    WHERE stopped_at IS NULL
    AND execution_state IN ('abandoned', 'running', 'uncertain', 'waiting_human');
"""


@dataclass(frozen=True)
class StoredOutcome:
    """One row of ``run_execution_outcomes``: the last recorded observation."""

    run_id: str
    execution_state: str
    reason_code: str = ""
    last_activity_at: float | None = None
    terminal_result_at: float | None = None
    stop_requested_at: float | None = None
    stop_reason: str = ""
    stopped_at: float | None = None
    observed_at: float = 0.0


_OUTCOME_COLUMNS = (
    "run_id, execution_state, reason_code, last_activity_at, terminal_result_at,"
    " stop_requested_at, stop_reason, stopped_at, observed_at"
)


def read_outcomes(db_path: Path | str, work_id: str) -> list[StoredOutcome] | None:
    """This Work's recorded Run outcomes, read-only, from the web process.

    ``[]`` when nothing was ever recorded; None when the store could not be read, which is
    unknown, never "not running".
    """
    path = Path(db_path).expanduser()
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(
            f"SELECT {_OUTCOME_COLUMNS} FROM run_execution_outcomes WHERE work_id = ?"
            " ORDER BY observed_at DESC",
            (work_id,),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        return [] if "no such table" in str(exc) else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return [
        StoredOutcome(
            run_id=str(row[0]),
            execution_state=str(row[1]),
            reason_code=str(row[2] or ""),
            last_activity_at=row[3],
            terminal_result_at=row[4],
            stop_requested_at=row[5],
            stop_reason=str(row[6] or ""),
            stopped_at=row[7],
            observed_at=float(row[8] or 0.0),
        )
        for row in rows
    ]
