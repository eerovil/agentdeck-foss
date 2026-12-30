"""What the core saves of a chat: how its program is, which session it works in, and each move
to another one: a row in ``chat_moves``, saved in the same step and only ever added to."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ..saving import ANY_NUMBER, Statement, Value
from . import records


def lines_of(log: Path | None) -> int | None:
    """How many whole lines a log has now. None: not known."""
    if log is None:
        return None
    try:
        with open(log, "rb") as file:
            return sum(block.count(b"\n") for block in iter(lambda: file.read(1 << 20), b""))
    except OSError:
        return None


def added(
    chat: str,
    to: str,
    why: str,
    *,
    source: str | None = None,
    from_line: int | None = None,
    to_line: int | None = None,
    at: float | None = None,
) -> Statement:
    """The row of one move. Its number is worked out while it is saved."""
    return Statement(
        "INSERT INTO chat_moves SELECT ?, COALESCE(MAX(n), 0) + 1, ?, ?, ?, ?, ?, ?"
        " FROM chat_moves WHERE chat_id = ?",
        (chat, source, from_line, to, to_line, at or time.time(), why, chat),
        1,
    )


def session_changed(chat: str, account: str, worker: str, session: Value) -> Statement:
    """The row for a program that goes on in a new session by itself, as after ``/clear``.
    Nothing when the session is the one already saved."""
    return Statement(
        "INSERT INTO chat_moves SELECT c.id,"
        " (SELECT COALESCE(MAX(n), 0) + 1 FROM chat_moves WHERE chat_id = c.id),"
        " c.account || ':' || c.session, NULL, c.account || ':' || ?, 0, ?, 'new session'"
        " FROM core_chats c WHERE c.id = ? AND c.account = ? AND c.worker_key = ?"
        " AND c.session IS NOT NULL AND c.session != ?",
        (session, time.time(), chat, account, worker, session),
        ANY_NUMBER,
    )


def chat_change(
    chat_id: str, account: str, key: str, row: dict[str, Any], view: str, seen_at: float,
    set_aside: bool, boot: str,
) -> Statement:  # fmt: skip
    """Nothing changes when the chat has moved to another program meanwhile."""
    question = row["pending_interaction"]
    working = row["effective_activity"]
    return Statement(
        "UPDATE core_chats SET known = ?, session = ?, model = coalesce(?, model),"
        " effort = coalesce(?, effort), permission_mode = coalesce(?, permission_mode),"
        " orderly_stop = 0, boot = ?, working_since = ?,"
        " last_end_at = coalesce(?, last_end_at), last_end = coalesce(?, last_end),"
        " question = ?, background = ?, trouble = ?, view = ?, seen_at = ?"
        " WHERE id = ? AND account = ? AND worker_key = ?",
        (
            int(not set_aside),
            row["session_id"],
            row["model"],
            row["effort"],
            row["permission_mode"],
            boot,
            (row["turn_open_at"] or time.time()) if working else None,
            row["last_result_at"] or None,
            row["last_result_subtype"] or None,
            json.dumps(question) if question else None,
            row["background_agent_count"],
            records.SET_ASIDE if set_aside else "",
            view,
            seen_at or time.time(),
            chat_id,
            account,
            key,
        ),
        ANY_NUMBER,
    )
