"""Starting a chat's program: a new chat, or a chat's move to a new session or account.

The start's row and what comes of it, the chat's session and its row in ``chat_moves``, are
saved in one step. A start that may have happened is never done again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..chats import CoreChats, Refused
from ..models import ForkFrom, InjectResult
from ..note_text import with_notes
from ..providers.delivery import DeliverResult
from ..providers.session_roles import resolve_session_role
from ..saving import NotKnown, NotMatched, NotSaved, Statement, Step
from . import asking, moves, records
from .codex_chats import CodexChats
from .reading import what_became
from .records import HANDING_OVER, NOT_KNOWN, NOT_SENT, TAKEN, WAITING, Chat, Send

if TYPE_CHECKING:
    from .runner import Runner

log = logging.getLogger(__name__)

# How often a start's end is decided again when the records change under it.
TRIES = 5
AS_ASKED = (
    "cwd", "model", "effort", "permission_mode", "allow_over_budget", "require_idle", "delegated",
    "role", "session_token", "past_cap",
)  # fmt: skip


async def hand_over(runner: Runner, send: Send, chat_id: str) -> bool:
    """Start the program that a waiting row asks for. False: it has to wait."""
    asked = send.asked
    account, key = str(asked["account"]), str(asked["worker_key"])
    host = runner.hosts.get(account)
    if host is None:
        return False
    images, files = send.paths
    if key in host.set_aside:
        return await _ended(runner, send, NOT_SENT, records.SET_ASIDE)
    if not all(Path(name).is_file() for name in (*images, *files)):
        return await _ended(runner, send, NOT_SENT, "A file of this message is gone.")
    given = records.provider_id(send.id)
    claim = records.move(
        send, HANDING_OVER, attempt=send.attempt + 1, provider_id=given, boot=runner.boot
    )
    try:
        if not await runner._moved(Step((claim,), durable=True)):
            return True  # cancelled meanwhile
    except NotKnown:
        if (await runner._reread(send)).attempt != send.attempt + 1:
            return True
    reason = ""
    fork = ForkFrom(*asked["fork"]) if asked.get("fork") else None
    words = with_notes(send.notes, send.text or "")
    try:
        async with runner.no_stops.giving():
            if isinstance(host, CodexChats):
                result = await _codex(runner, send, host, given, words, fork)
            else:
                result = await host.deliver(
                    key,
                    words,
                    fresh=True,
                    delivery_id=given,
                    message_uuid=given,
                    images=images,
                    fork_from=fork,
                    **{name: asked[name] for name in AS_ASKED if name in asked},
                )
        reason = result.reason or ""
    except Exception as exc:
        # What became of it is read from the connection's records, not from this.
        log.exception("starting %s failed", send.id)
        reason = f"{type(exc).__name__}: {exc}"
    done = await settle(runner, await runner._reread(send), chat_id, reason)
    if isinstance(host, CodexChats):
        host.forget(given)
    return done


async def _codex(
    runner: Runner, send: Send, host: CodexChats, given: str, words: str, fork: ForkFrom | None
) -> InjectResult | DeliverResult:
    """The thread first, with nothing said in it, and its id saved. So a start that names no
    thread has said nothing, and of one that does the chat's own log tells."""
    asked = send.asked
    made = await host.create(given, asked, fork)
    thread = made.session_id
    if not made.accepted or thread is None:
        return made
    named = "UPDATE core_sends SET session = ? WHERE id = ? AND state = 'handing over'"
    steps = [Statement(named, (thread, send.id), 1)]
    if asked.get("web_only"):  # its lock, before its only turn
        lock = "INSERT INTO session_web_only (session_key, started_at) VALUES (?, ?)"
        now = datetime.now(UTC).isoformat()
        steps.append(Statement(lock, (f"{host.account.key}:{thread}", now), 1))
    await runner._save(Step(tuple(steps), durable=True))
    limited = any(asked.get(name) for name in ("web_only", "delegated", "sandbox")) or fork
    if host.start_bypassed and not limited:
        done = await asking.switch(runner, host, "bypass_permissions", thread, True)
        if not done.accepted:
            return done
    return await host.deliver(
        thread, words, delivery_id=given, message_uuid=given, images=send.paths[0],
        effort=asked.get("effort"),
    )  # fmt: skip


async def settle(runner: Runner, send: Send, chat_id: str, reason: str = "") -> bool:
    """Find out what became of a start that was being handed over, and save all of it."""
    asked = send.asked
    account, key = str(asked["account"]), str(asked["worker_key"])
    host = runner.hosts.get(account)
    if host is None:
        return False
    if isinstance(host, CodexChats):
        if send.session is None:
            return await _ended(runner, send, NOT_SENT, reason or "The chat was not started.")
        key = send.session
    if key in host.set_aside:
        found = NOT_KNOWN
    elif not host.has_worker(key):
        # The connection saves its record before it starts anything, so none means no start;
        # except after a power cut, which may take a record that was just saved.
        # A saved Codex thread may have received the turn even on this boot.
        found = NOT_KNOWN if isinstance(host, CodexChats) or send.boot != runner.boot else WAITING
    else:
        found = what_became(host, key, send.provider_id or "")
    if found == WAITING:
        return await _ended(runner, send, NOT_SENT, reason or "The chat was not started.")
    tries = 0
    while send.state == HANDING_OVER:
        tries += 1
        chat = await asyncio.to_thread(records.chat_by_id, runner.saver, chat_id)
        row = host.snapshot_of([key]).get(key, {})
        session = row.get("session_id")
        if found == NOT_KNOWN:
            reason = reason or "The runner or the program stopped while the chat was starting."
        if not session or (chat is not None and _same(chat, account, session)):
            return await _ended(runner, send, NOT_KNOWN, reason)
        try:
            if isinstance(host, CodexChats):  # Codex does not say these of a thread
                role = resolve_session_role(
                    delegated=bool(asked.get("delegated")), role=asked.get("role")
                )
                row |= {"model": asked.get("model"), "effort": asked.get("effort"), "role": role}
            chat_id = await _link(runner, send, chat_id, chat, found, reason, row, key)
            break
        except Refused as exc:
            log.error("the start %s ran, but its chat cannot be saved: %s", send.id, exc)
            return await _ended(runner, send, NOT_KNOWN, f"It started in {session}, but {exc}.")
        except (NotMatched, NotSaved, NotKnown):
            # Someone changed the chat or named the session meanwhile, or the answer was lost.
            log.warning("saving the start %s again", send.id, exc_info=True)
            if tries == TRIES:
                said = f"It started in {session}, but its chat could not be saved."
                return await _ended(runner, send, NOT_KNOWN, said)
            await asyncio.sleep(0.1 * tries)
        send = await runner._reread(send)
    runner.linked(chat_id, account, key)
    await runner._write_chats(account, host, {key})
    runner._unread.add(chat_id)
    await runner._check_read(chat_id)
    return True


def _length(runner: Runner, chat: Chat) -> int | None:
    host = runner.hosts.get(chat.account)
    log_file = host.log_of(chat.session) if host and chat.session else None
    return moves.lines_of(log_file)


def _same(chat: Chat, account: str, session: str) -> bool:
    return (chat.account, chat.session) == (account, session)


async def _ended(runner: Runner, send: Send, state: str, reason: str) -> bool:
    """No chat came of it, as far as is known: the chat it was to move stays where it is."""
    step = Step((records.move(send, state, reason), records.moves_over()), durable=True)
    await runner._moved(step)
    return True


async def _link(
    runner: Runner, send: Send, chat_id: str, chat: Chat | None, found: str, reason: str,
    row: dict[str, Any], key: str,
) -> str:  # fmt: skip
    """Save the start's end and the chat's new session together. Returns the chat's id."""
    asked = send.asked
    account = str(asked["account"])
    session, now = row["session_id"], time.time()
    session_key = f"{account}:{session}"
    steps = [records.move(send, found, reason if found == NOT_KNOWN else "", session=session)]
    present = {
        "account": account, "worker_key": key, "session": session,
        "token": asked.get("session_token"), "folder": row.get("cwd") or asked.get("cwd"),
        "model": row.get("model"), "effort": row.get("effort"),
        "permission_mode": row.get("permission_mode"), "role": row.get("role"),
    }  # fmt: skip
    from_line = None
    source = f"{chat.account}:{chat.session}" if chat and chat.session else None
    chats = CoreChats(runner.saver)
    if await asyncio.to_thread(chats.here):
        tie = await asyncio.to_thread(
            chats.tie, session_key, token=present["token"], new_chat=chat_id
        )
        if chat is not None and tie.chat != chat_id:
            raise Refused(f"its session belongs to chat {tie.chat}")
        steps += tie.statements
        chat_id, source = tie.chat, source or tie.source
    if chat is not None:
        steps += await runner.stop_is_over(chat)
    if chat is None:
        names = ", ".join(present)
        marks = ", ".join("?" * len(present))
        insert = f"INSERT INTO core_chats (id, {names}) VALUES (?, {marks})"
        steps.append(Statement(insert, (chat_id, *present.values()), 1))
    else:
        from_line = await asyncio.to_thread(_length, runner, chat)
        sets = ", ".join(f"{name} = ?" for name in present)
        steps.append(
            Statement(
                f"UPDATE core_chats SET {sets}, moving_to = NULL, known = 0, view = NULL,"
                " question = NULL, working_since = NULL, background = 0, trouble = '',"
                " last_end = NULL, last_end_at = NULL, stopped_by_person = 0"
                " WHERE id = ? AND account = ? AND session IS ? AND worker_key IS ?",
                (*present.values(), chat_id, chat.account, chat.session, chat.worker_key),
                1,
            )
        )
    view = {name: value for name, value in row.items() if name != "last_activity_at"}
    steps.append(
        moves.chat_change(
            chat_id,
            account,
            key,
            view,
            json.dumps(view, sort_keys=True),
            row.get("last_activity_at") or now,
            False,
            runner.boot,
        )  # fmt: skip
    )
    steps.append(
        moves.added(
            chat_id,
            session_key,
            str(asked.get("why") or "start"),
            source=source,
            from_line=from_line,
            to_line=None if asked.get("fork") else 0,
            at=now,
        )  # fmt: skip
    )
    await runner._save(Step(tuple(steps), durable=True))
    assert found in (TAKEN, NOT_KNOWN)
    return chat_id
