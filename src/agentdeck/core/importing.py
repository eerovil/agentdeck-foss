"""Takes today's chats and unsettled messages into the core's rows, and gives back what still
waits when today's core gets the agents again.

``gather`` only reads the old records. ``chosen`` and ``handed_back`` make the whole change with
the choice of the core in one step, so a stop in the middle leaves the core that was. Both cores
keep a chat's program and its receipts in the same files, so those need no way back. What an
import cannot place is listed, never guessed, and stays where it is. Words of messages never go
into the list.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..providers.claude_code.held import HolderStore
from ..providers.codex.appserver import own_session_meta
from ..providers.session_roles import resolve_session_role, stored_session_role
from ..saving import ANY_NUMBER, Saver, Statement, Step, Value
from ..scheduled_messages import RUNTIME_HOLD, SCHEDULED_RIDER_PREFIX
from ..voice_lines import without_voice_line
from . import records

IMPORTED = "import"
OLD_CORE_DELIVERED = "Today's core handed it over."
OLD_CORE_UNSURE = "Today's core could not tell whether the agent got it."
WENT_BACK = "Not sent: the deck went back to today's core first."
CUT_BY_SWITCH = "The deck went back to today's core while this was being handed over."


@dataclass
class Found:
    chats: list[dict[str, Value]] = field(default_factory=list)
    sends: list[dict[str, Value]] = field(default_factory=list)
    unplaced: list[str] = field(default_factory=list)
    # A record that cannot be read: nobody knows what it holds, so the change waits for it.
    unreadable: list[str] = field(default_factory=list)
    left_out: Counter[str] = field(default_factory=Counter)


@dataclass
class _Worker:
    account: str
    key: str
    record: dict[str, Any]
    running: bool

    @property
    def worked_at(self) -> tuple[bool, float]:
        times = (self.record.get("last_delivery_at"), self.record.get("last_result_at"))
        return self.running, max(float(at or 0.0) for at in times)


def gather(config: AppConfig) -> Found:
    """Read everything there is to take over. Changes nothing."""
    found = Found()
    database = Path(config.history.db_path).expanduser()
    conn = sqlite3.connect(f"{database.absolute().as_uri()}?mode=ro", uri=True, timeout=30.0)
    try:
        legs = conn.execute(
            "SELECT chat_id, session_key FROM chat_legs ORDER BY chat_id, position"
        ).fetchall()
        dismissed = conn.execute("SELECT action_id, session_key FROM dismissed_deliveries")
        dismissed = dict(dismissed.fetchall())
        held = conn.execute(
            # Those on their way. One that waits stays there: the deck sends it through the door.
            "SELECT id, chat_id, message, updated_at,"
            " attachments IS NOT NULL OR interaction_answer IS NOT NULL FROM scheduled_messages"
            " WHERE state = 'dispatching' AND COALESCE(reason, '') NOT LIKE ?",
            (SCHEDULED_RIDER_PREFIX + "%",),
        ).fetchall()
        # After a time with today's core: what this one handed over has a row that knows more.
        made = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'core_sends'").fetchone()
        own = conn.execute("SELECT id FROM core_sends").fetchall() if made else []
        # A chat's first token is the one it was started with.
        tokens = conn.execute(
            "SELECT session_key, token FROM session_tokens ORDER BY created_at DESC, rowid DESC"
        )
        tokens = dict(tokens.fetchall())
        roles = dict(conn.execute("SELECT session_key, role FROM session_roles").fetchall())
    finally:
        conn.close()
    dealt_with = {records.provider_id(send_id) for (send_id,) in own}
    chat_of = {session: chat for chat, session in legs}
    workers = _workers(config, found)
    _place_chats(found, legs, workers, _codex_logs(config), tokens, roles)
    for (account, _), worker in workers.items():
        chat = chat_of.get(f"{account}:{worker.record.get('session_id')}")
        _place_receipts(found, worker, chat, set(dismissed), dealt_with)
    taken = {send["id"] for send in found.sends}
    for action, session in dismissed.items():
        if action not in taken and (chat := chat_of.get(session)):
            found.sends.append(_send(action, chat, records.DISMISSED, "", 0.0))
    # The connection's own word on a message goes before that of the list it waited in.
    receipts = {name for worker in workers.values() for name in _receipts(worker)}
    sends = {send["id"]: send for send in found.sends}
    for row in held:
        known = sends.get(row[0])
        if known is None and row[0] not in receipts:
            send = _send(row[0], row[1], records.NOT_KNOWN, OLD_CORE_UNSURE, _seconds(row[3]))
            found.sends.append(send | {"text": None if row[-1] else row[2]})
        elif known is not None and known["state"] == records.NOT_KNOWN and not row[-1]:
            known["text"] = row[2]  # for the person's "Send again"
    return found


def _workers(config: AppConfig, found: Found) -> dict[tuple[str, str], _Worker]:
    workers = {}
    for account in config.build_accounts():
        if account.provider_id != "claude_code":
            continue
        folder = config.claude_workers.for_account(account.label).state_path
        path = folder / f"{account.label}.json"
        if not path.exists():
            continue
        try:
            rows = json.loads(path.read_text())["workers"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            found.unreadable.append(f"{path} cannot be read: {type(exc).__name__}")
            continue
        holders = HolderStore(folder / f"{account.label}.holders.json").load()
        running = {key for key, info in holders.items() if info.alive()}
        for row in rows:
            worker = _Worker(account.key, row["key"], row, row["key"] in running)
            workers[account.key, worker.key] = worker
        for key in running:
            known = workers.get((account.key, key))
            if known is None or not known.record.get("session_id"):
                found.unplaced.append(f"a running program of {account.key} ({key}) has no chat")
    return workers


def _codex_logs(config: AppConfig) -> dict[str, Path]:
    """The newest log of each Codex session, by session key."""
    return {
        # rollout-<time>-<thread id>.jsonl; the id is a UUID, and the newest log is the last.
        f"{account.key}:{path.stem[-36:]}": path
        for account in config.build_accounts()
        if account.provider_id == "codex"
        for folder in ("archived_sessions", "sessions/*/*/*")
        for path in sorted(account.root.glob(f"{folder}/rollout-*.jsonl"))
    }


def _codex_thread(log: Path, token: str | None, role: str | None) -> dict[str, Value]:
    """What the runner needs to write to a Codex chat; nothing for one the deck did not start."""
    meta = own_session_meta(log)
    if meta is None:
        return {}
    return {
        "worker_key": log.stem[-36:], "folder": meta.get("cwd"), "token": token,
        "role": stored_session_role(role),
    }  # fmt: skip


def _place_chats(
    found: Found,
    legs: list[tuple[str, str]],
    workers: dict[tuple[str, str], _Worker],
    codex_logs: dict[str, Path],
    tokens: dict[str, str],
    roles: dict[str, str],
) -> None:
    by_session: dict[str, _Worker] = {}
    for worker in workers.values():
        session = worker.record.get("session_id")
        if not session:
            found.left_out["workers that never got a session"] += 1
            continue
        known = by_session.get(f"{worker.account}:{session}")
        if known is None or worker.worked_at > known.worked_at:
            by_session[f"{worker.account}:{session}"] = worker
    chats: dict[str, list[str]] = {}
    for chat, session in legs:
        chats.setdefault(chat, []).append(session)
    placed = set()
    for chat, sessions in chats.items():
        owned = [by_session[session] for session in sessions if session in by_session]
        placed.update(id(worker) for worker in owned)
        account, _, session = sessions[-1].rpartition(":")
        row: dict[str, Value] = {"id": chat, "account": account}
        # Not always the newest one: a chat can have gone back to an earlier account.
        worker = max(owned, key=lambda item: item.worked_at, default=None)
        # The newest session is Codex's, but the chat may have gone on in an earlier Claude one:
        # it works where work was last done.
        log = codex_logs.get(sessions[-1])
        if account.startswith("codex:") and (
            worker is None or worker.worked_at[1] <= (log.stat().st_mtime if log else 0.0)
        ):
            row["session"] = session
            if log is not None and "archived_sessions" not in log.parts:
                row |= _codex_thread(log, tokens.get(sessions[-1]), roles.get(sessions[-1]))
        elif worker is not None:
            record = worker.record
            row |= {
                "account": worker.account,
                "worker_key": worker.key,
                "session": record["session_id"],
                "token": record.get("session_token"),
                "folder": record.get("cwd"),
                "model": record.get("model"),
                "effort": record.get("effort"),
                "permission_mode": record.get("permission_mode"),
                "role": resolve_session_role(
                    delegated=bool(record.get("delegated")), role=record.get("role")
                ),
                "last_end_at": record.get("last_result_at") or None,
                "last_end": record.get("last_result_subtype") or None,
            }
        else:
            # No row is the right answer for these: not known, and nobody may write to them.
            found.left_out["chats that the deck does not run"] += 1
            continue
        found.chats.append(row)
    for worker in by_session.values():
        if id(worker) not in placed:
            found.unplaced.append(f"worker {worker.key} of {worker.account} is in no chat")


def _receipts(worker: _Worker) -> dict[str, dict]:
    return worker.record.get("deliveries") or {}


def _place_receipts(
    found: Found, worker: _Worker, chat: str | None, dismissed: set[str], dealt_with: set[str]
) -> None:
    for send_id, receipt in _receipts(worker).items():
        if send_id in dealt_with:
            continue
        settled = bool(receipt.get("action"))
        at = float(receipt.get("at") or 0.0)
        if settled and at < time.time() - records.ROW_KEPT_S:
            continue  # nobody asks with this id any more
        if chat is None:
            if not settled:
                found.unplaced.append(f"unsettled message {send_id} of {worker.account}: no chat")
            continue
        if send_id in dismissed:
            state, reason = records.DISMISSED, ""
        elif settled:
            accepted = receipt.get("accepted", True) and receipt["action"] != "rejected"
            state, reason = (
                (records.READ, OLD_CORE_DELIVERED)
                if accepted
                else (records.NOT_SENT, str(receipt.get("reason") or ""))
            )
        else:
            state, reason = records.NOT_KNOWN, OLD_CORE_UNSURE
        found.sends.append(_send(send_id, chat, state, reason, at))


def _send(send_id: str, chat: str, state: str, reason: str, at: float) -> dict[str, Value]:
    return {
        "id": send_id,
        "chat": chat,
        "sender": "person",
        "kind": records.MESSAGE,
        "text": None,
        # The old records keep no comparable one, so this id is never sent again at all.
        "fingerprint": "",
        "state": state,
        "reason": reason,
        "format": records.FORMAT,
        "created_at": at,
        "deadline_at": at + records.DEADLINE_S[records.MESSAGE],
        "changed_at": at,
        "carried_by": IMPORTED,
    }


def _seconds(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def chosen(found: Found) -> Step:
    """Take the rows over and choose the new core. After a time with today's core the chats are
    as that core left them; a message's row stays, but for one that was not settled here."""
    reset = (
        "UPDATE core_chats SET worker_key = NULL, known = 0, moving_to = NULL, trouble = '',"
        " working_since = NULL, question = NULL, background = 0, stopped_by_person = 0,"
        " orderly_stop = 0, view = NULL"
    )
    return Step(
        (
            Statement(reset, (), ANY_NUMBER),
            *(_chat_moved(row) for row in found.chats),
            *(_chat(row) for row in found.chats),
            *(_message(row) for row in sorted(found.sends, key=lambda row: row["created_at"])),
            *records.choose_mode(records.NEW).statements,
        ),
        durable=True,
    )


def _insert(table: str, row: dict[str, Value], on_conflict: str) -> Statement:
    marks = ", ".join("?" * len(row))
    return Statement(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks}) ON CONFLICT (id) {on_conflict}",
        tuple(row.values()),
        ANY_NUMBER,
    )


def _chat(row: dict[str, Value]) -> Statement:
    names = ", ".join(f"{name} = excluded.{name}" for name in row if name != "id")
    return _insert("core_chats", row, f"DO UPDATE SET {names}")


def _chat_moved(row: dict[str, Value]) -> Statement:
    """The chat's move, if it went on in another session since the new core last had it."""
    now = f"{row['account']}:{row['session']}"
    return Statement(
        "INSERT INTO chat_moves SELECT id,"
        " (SELECT COALESCE(MAX(n), 0) + 1 FROM chat_moves WHERE chat_id = id),"
        " account || ':' || session, NULL, ?, NULL, ?, 'with today''s core' FROM core_chats"
        " WHERE id = ? AND session IS NOT NULL AND account || ':' || session != ?",
        (now, time.time(), row["id"], now),
        ANY_NUMBER,
    )


def _message(row: dict[str, Value]) -> Statement:
    settled = (
        ""
        if row["state"] == records.NOT_KNOWN
        else (
            "DO UPDATE SET state = excluded.state, reason = excluded.reason,"
            " changed_at = excluded.changed_at WHERE state IN ('not known', 'taken')"
        )
    )
    return _insert("core_sends", row, settled or "DO NOTHING")


def handed_back(saver: Saver) -> tuple[Step, list[str]]:
    """Choose today's core, and give it what the new one had not handed over: a message goes to
    the list it keeps for a chat it cannot reach, under the same id. Also what to tell."""
    waiting = records.sends(saver, "state = 'waiting' ORDER BY number")
    reachable = "worker_key IS NOT NULL AND session IS NOT NULL"
    reached = {chat.id for chat in records.chats(saver, reachable)}
    now = time.time()
    statements: list[Statement] = []
    told = []
    for place, send in enumerate(waiting):
        if send.kind == records.MESSAGE and send.chat in reached and send.text is not None:
            # From now, as that list gives one up after half an hour; in the order they came.
            at = datetime.fromtimestamp(now + place / 1000, tz=UTC).isoformat()
            accepted = datetime.fromtimestamp(send.created_at, UTC).isoformat()
            images, files = send.paths
            kept = [{"path": path, "kind": "image"} for path in images]
            kept += [{"path": path, "kind": "file"} for path in files]
            statements += [
                Statement(
                    "INSERT INTO scheduled_messages (id, chat_id, message, due_at, created_at,"
                    " updated_at, state, hold_reason, attachments)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'scheduled', ?, ?)"
                    # Its row there says that the deck had handed it to the new core.
                    " ON CONFLICT (id) DO UPDATE SET state = 'scheduled', reason = NULL,"
                    " hold_reason = excluded.hold_reason, due_at = excluded.due_at,"
                    " created_at = excluded.created_at, updated_at = excluded.updated_at,"
                    " attachments = excluded.attachments, sent_leg = NULL, sent_by = NULL,"
                    # The scheduler marks its handoff delivered as soon as the door
                    # accepts it. Never reset a prior delivery or an unrelated row.
                    " sent_at = NULL WHERE scheduled_messages.chat_id = excluded.chat_id"
                    # The scheduler can append a voice instruction before the door
                    # strips outer whitespace. A shared prefix alone is not a match.
                    " AND trim(scheduled_messages.message, char(9, 10, 13, 32))"
                    " IN (excluded.message, ?)"
                    " AND scheduled_messages.interaction_answer IS NULL"
                    " AND scheduled_messages.state IN ('dispatching', 'delivered')"
                    " AND scheduled_messages.sent_at <= ?"
                    " AND (scheduled_messages.state = 'dispatching'"
                    " OR scheduled_messages.updated_at >= ?)",
                    (send.id, send.chat, send.text, at, at, at, RUNTIME_HOLD,
                     json.dumps(kept) if kept else None,
                     without_voice_line(send.text), accepted, accepted),
                    1,
                ),
                Statement(
                    "DELETE FROM core_sends WHERE id = ? AND state = 'waiting'", (send.id,), 1
                ),
            ]  # fmt: skip
            told.append(f"goes on with today's core: message {send.id} of chat {send.chat}")
        else:
            statements.append(records.move(send, records.NOT_SENT, WENT_BACK))
            told.append(f"not sent: {send.kind} {send.id} of chat {send.chat}")
    for send in records.sends(saver, "state = 'handing over' ORDER BY number"):
        statements.append(records.move(send, records.NOT_KNOWN, CUT_BY_SWITCH))
    unsure = records.sends(saver, "state IN ('handing over', 'not known') ORDER BY number")
    told += [f"not known: {send.kind} {send.id} of chat {send.chat}" for send in unsure]
    # Today's core wakes chats by its own signs, so nothing here is told later.
    statements.append(
        Statement(
            "UPDATE core_reasons SET carried_by = ? WHERE carried_by IS NULL",
            (WENT_BACK,),
            ANY_NUMBER,
        )
    )
    mode = records.choose_mode(records.OLD).statements
    return Step((*statements, records.moves_over(), *mode), durable=True), told
