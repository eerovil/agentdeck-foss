"""One message from the chat page to the core's door, and how each one stands (#6735).

The core's row is the only truth about a message; nothing about it is kept here. Everything
blocks, so call it through ``asyncio.to_thread``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from itertools import batched

from ...core.door import FATES_AT_ONCE, Door, Fate, Refused, can_put_away, can_repeat, shown_words
from ...providers.codex.runtime_client import runtime_socket_path
from ...saving import NotRead
from ...session_secrets import (
    IssuedSecret,
    SecretCommand,
    SecretRuntimeError,
    issue_runtime_secret,
    parse_secret_command,
    revoke_runtime_secret,
    secret_notice,
)
from . import attachments

# As the browser's Outbox looks for it. Wherever it stands: what follows may be a secret.
_SECRET = re.compile(r"(?:^|[\s\ufeff])/secret(?=[\s\ufeff]|$)")
NO_SECRET = "Put /secret NAME VALUE on a line of its own. Nothing was sent."
_ID = re.compile(r"[A-Za-z0-9-]{16,64}")


class NotTaken(Exception):
    """Surely not saved, for the reason in the words."""


class Conflict(NotTaken):
    """The winning message may have been delivered."""


@dataclass(frozen=True)
class Row:
    """A message that the page shows below the lines."""

    id: str
    text: str
    state: str
    words: str
    cancel: bool
    again: bool
    dismiss: bool
    seen: str | None


@dataclass(frozen=True)
class Standing:
    """The chat as the core knows it. ``working`` None: not known. ``session`` is the key of the
    one it is in now, and ``turn`` names the turn that Stop may stop, if one is open."""

    working: bool | None
    rows: tuple[Row, ...]
    session: str = ""
    turn: str = ""


def turn_of(record) -> str:
    """The open turn as the runner's view of the chat names it."""
    view = json.loads(record.view or "{}") if record and record.working else {}
    if not record or not record.worker_key or not view.get("turn_active"):
        return ""
    return f"{record.account}:{view.get('session_id')}|{view.get('turn_open_at')!r}"


def split(text: str, secret: bool) -> tuple[str, SecretCommand | None]:
    lines = text.split("\n")
    found = [i for i, line in enumerate(lines) if _SECRET.search(line)]
    if not secret and not found:
        return text, None
    if not secret or len(found) != 1:
        raise NotTaken(NO_SECRET)
    index = found[0]
    try:
        command = parse_secret_command(lines[index].strip())
    except ValueError:
        raise NotTaken(NO_SECRET) from None
    if not command:
        raise NotTaken(NO_SECRET)
    lines[index] = "/secret " + command.name
    return "\n".join(lines), command


async def issue(session: str, id: str, command: SecretCommand) -> IssuedSecret:
    try:
        return await issue_runtime_secret(
            runtime_socket_path(),
            session_key=session,
            action_id=id,
            name=command.name,
            value=command.value,
        )
    except SecretRuntimeError:
        raise NotTaken("Secret storage is unavailable. Nothing was sent.") from None


async def revoke(ticket: IssuedSecret) -> None:
    await revoke_runtime_secret(runtime_socket_path(), ticket.ticket)


def signature(asked: dict, text: str) -> str:
    # For messages the core's question slot can identify the original request, even
    # after the words and files expire. It never includes a password, even in a hash.
    data = [
        text,
        *[
            asked.get(key)
            for key in (
                "chat",
                "files",
                "work",
                "action",
                "handoff",
                "source",
                "cut",
                "wake",
                "tail",
                "line",
                "account",
                "instead",
                "repository",
                "question",
                "deck",
            )
        ],
        # Named only when chosen, so that a press saved before these came still matches.
        *[[key, asked[key]] for key in ("model", "effort") if asked.get(key)],
    ]
    return ("ticket:" if _SECRET.search(text) else "box:") + hashlib.sha256(
        json.dumps(data, sort_keys=True).encode()
    ).hexdigest()


def send(
    door: Door,
    *,
    id: str,
    chat: str,
    text: str,
    signature: str,
    ids: list[str],
    session: str,
    ticket: IssuedSecret | None,
    config,
    refusal: Callable[[str], str | None],
    heard=None,
) -> tuple[Fate, str | None]:
    with attachments.protected(door):
        if known := earlier(door, id, signature):
            return known, None
        record = door.chat(chat)
        if not record or record.moving_to or f"{record.account}:{record.session}" != session:
            raise NotTaken("The chat moved. Open it again before sending.")
        if ticket:
            text = text.replace(
                "/secret " + ticket.name, secret_notice(ticket.name, ticket.ticket), 1
            )
        try:
            text, images, files = attachments.prepare(door, ids, config, text)
        except (ValueError, OSError):
            raise NotTaken("A file is missing or too large. Attach it again.") from None
        if not text.strip():
            raise NotTaken("The message is empty.")
        if config.too_long(text):
            raise NotTaken("The message is too long.")
        if (words := refusal(text)) is not None:
            raise NotTaken(words)
        try:
            fate = door.send(
                id,
                chat=chat,
                sender="person",
                text=text,
                files=files,
                images=images,
                question=signature,
            )
            if heard:
                heard()
            return fate, text
        except Refused as exc:
            raise NotTaken(str(exc)) from exc


def standing(door: Door, chat: str) -> Standing:
    """What waits, is on its way, or ended in a way the person should know of."""
    try:
        record = door.chat(chat)
        working = record.working if record else None
        rows = door.open_sends(chat)
    except sqlite3.Error as exc:
        raise NotRead(str(exc)) from exc
    return Standing(
        working,
        tuple(
            Row(
                row.id,
                row.text or "(The words of this message were not kept.)",
                row.shown_state,
                shown_words(row, working=working),
                row.state == "waiting",
                can_repeat(row, working=working)
                and not (row.question or "").startswith("ticket:")
                and "agentdeck secret-run " not in (row.text or ""),
                can_put_away(row, working=working),
                door.last_repeat(row.id) if can_put_away(row, working=working) else None,
            )
            for row in rows
        ),
        f"{record.account}:{record.session}" if record and record.session else "",
        turn_of(record),
    )


def fates(door: Door, pressed: Mapping[str, float]) -> dict[str, dict[str, str]]:
    """How the page's own presses stand, by their ids. It settles what waited too long."""
    if not pressed:
        return {}
    try:
        answer = {}
        for group in batched(pressed.items(), FATES_AT_ONCE):
            for id, fate in door.fates(dict(group)).items():
                item = answer[id] = asdict(fate)
                if fate.state in ("never seen", "cancelled"):
                    continue
                row = door.send_of(id)
                if row and row.kind == "start" and row.asked.get("box"):
                    if row.session and row.state not in ("handing over", "not sent"):
                        item["session"] = f"{row.asked['account']}:{row.session}"
                    elif row.state != "not sent":
                        item["starting"] = id
        return answer
    except sqlite3.Error as exc:
        raise NotRead(str(exc)) from exc


def earlier(door: Door, id: str, signature: str) -> Fate | None:
    """A reset or reassignment must not turn a repeat into a message to another chat."""
    if not _ID.fullmatch(id):
        raise NotTaken("The message has no proper id.")
    row = door.send_of(id)
    if row is None:
        if door.fates({id: None})[id].reason == "Given up":
            raise NotTaken("This press was already closed.")
        return None
    if row.question != signature and row.asked.get("box") != signature:
        raise Conflict("This id belongs to an earlier message.")
    return Fate(row.shown_state, row.reason)


def act(door: Door, chat: str, operation: str, id: str, seen: str | None) -> dict:
    row = door.send_of(id)
    if row and row.chat != chat and row.asked.get("parent") != chat:
        raise NotTaken("This message belongs to another chat.")
    try:
        if operation == "close" and _ID.fullmatch(id):
            fate = door.give_up(id)
        elif row and operation == "cancel":
            fate = door.cancel(id)
        elif row and operation == "dismiss":
            fate = door.dismiss(id)
        elif (
            row
            and operation == "again"
            and not (row.question or "").startswith("ticket:")
            and "agentdeck secret-run " not in (row.text or "")
        ):
            with attachments.protected(door):
                id, fate = door.send_again(id, seen=seen)
        else:
            raise NotTaken("This action is unavailable.")
    except Refused as exc:
        raise NotTaken(str(exc)) from exc
    return {"id": id, **asdict(fate)}
