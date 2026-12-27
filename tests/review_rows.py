"""Old review rows for tests: nothing in the deck writes `review_events` any more (#6096)."""

from __future__ import annotations

import json


def add_review_event(db, pull, head, kind, key, at, data=None) -> bool:
    """Write one row as the removed review code did; True when it was not there already."""
    cursor = db._conn.execute(
        "INSERT OR IGNORE INTO review_events(pull, head, at, kind, key, data)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (pull.lower(), head.lower(), at, kind, key, json.dumps(data or {})),
    )
    db._conn.commit()
    return cursor.rowcount > 0
