"""What a chat, or a Work's chats, have running or scheduled in the background (#6137).

One list for the chat page and the Work page, read each time a person opens it and never on
a stream. Its rows come from three places: the chat's wake-ons, its ``agentdeck job``s, and
the shell commands its CLI reports it left running. It only reads: nothing here starts,
retries or ends anything.

No row carries a command, a path or any output. A row is named by the words the agent gave
for it (``waiting_for``, a job's label, a Bash call's description), with credential shapes
blanked, else by what kind of thing it is.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import time
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any

import httpx

from .. import error_reporting
from ..jobs import FINAL_STATES
from ..models import BACKGROUND_TASK_ACTIVITY, Session
from ..poller_engine import verification, workspace
from ..providers import PROVIDERS
from ..providers.base import BackgroundCommand
from ..wake_on import (
    ENDED_KEEP_S,
    ENDINGS,
    KIND_NEEDS_YOU,
    KIND_TIME,
    KIND_WATCH,
    EndedWait,
    WakeRequest,
)
from ..work import WorkRef
from ..work_overview import work_href
from .work_view import _runtime_rows, wait_works

log = logging.getLogger(__name__)

MAX_TITLE = 120
#: Finished jobs listed, newest first; the Runtime keeps a day of them.
MAX_ENDED_JOBS = 10

_JOB_STATES = {
    "queued": ("Queued", "waiting"),
    "running": ("Running now", "running"),
    "done": ("Finished", "ok"),
    "failed": ("Failed", "bad"),
    "cancelled": ("Cancelled", "ended"),
    "interrupted": ("Interrupted", "bad"),
}
_ENDING_TONES = {"finished": "ok", "failed": "bad"}
_PROGRAM_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,40}")


@dataclass(frozen=True)
class Entry:
    """One row, already in words a page may show."""

    title: str
    kind: str
    state: str
    tone: str  # running, waiting, ok, bad or ended: the state's colour
    active: bool
    order: float
    #: ("next run", a time) and the like; a plain word pair when the second is text.
    facts: tuple[tuple[str, datetime | str], ...] = ()
    chat_title: str = ""
    chat_path: str = ""
    works: tuple[tuple[str, str], ...] = ()  # (label, address)


@dataclass(frozen=True)
class BackgroundList:
    active: tuple[Entry, ...]
    ended: tuple[Entry, ...]
    unread: tuple[str, ...]
    read_at: datetime


@dataclass(frozen=True)
class _Chat:
    chat_id: str
    keys: frozenset[str]
    session: Session | None
    title: str
    path: str
    works: tuple[str, ...]


def safe_words(text: str, fallback: str) -> str:
    """The agent's own description on one line, with credential shapes blanked."""
    # Bearer tokens first: the other filter blanks "Authorization: Bearer" and not the token.
    words = workspace.redact(error_reporting.redact(" ".join(str(text or "").split())))
    if len(words) > MAX_TITLE:
        words = words[: MAX_TITLE - 1] + "…"
    return words or fallback


def program_name(command: object) -> str:
    """The program a command starts, never its arguments or a variable set before it."""
    shell = not isinstance(command, list)
    try:
        parts = shlex.split(str(command or "")) if shell else command
    except ValueError:
        return ""
    for part in parts:
        if "=" in str(part):
            if shell and any(mark in part for mark in "(`"):
                return ""  # $(…), `…` or an array: its later words are still the value
            continue
        name = PurePath(str(part)).name
        return name if _PROGRAM_RE.fullmatch(name) else ""
    return ""


def command_title(command: BackgroundCommand) -> str:
    program = program_name(command.command)
    return safe_words(command.description, f"A {program} command" if program else "A shell command")


def every_words(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes % 60:
        return f"every {minutes} min"
    hours = minutes // 60
    return "every hour" if hours == 1 else f"every {hours} h"


def _at(stamp: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(stamp), UTC) if stamp else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _facts(*pairs: tuple[str, datetime | str | None]) -> tuple[tuple[str, datetime | str], ...]:
    return tuple((name, value) for name, value in pairs if value)


def has_background(app: Any, session: Session) -> bool:
    """Whether the chat's header shows its timer: held in memory only, as it is asked on
    every live update. A needs-you wait stays for as long as the chat lives, so it does not
    light the timer."""
    if session.activity == BACKGROUND_TASK_ACTIVITY:
        return True
    state = app.state.app_state
    keys = set(state.chat_session_keys(session.key))
    if any(row.session_key in keys for row in state.job_queue_rows()):
        return True
    service = getattr(app.state, "wake_on", None)
    if service is None:
        return False
    waits = service.registry.for_chat(state.chat_identity_key(session.key))
    return any(wait.kind not in (KIND_NEEDS_YOU, KIND_WATCH) for wait in waits)


def wait_entry(wait: WakeRequest, now: float) -> dict:
    title = safe_words(wait.target, "a wait")
    checked = bool(wait.check_command)
    if wait.kind == KIND_TIME and not wait.note:
        title = "A check it gave no description for" if checked else "A reminder"
    kind = "Recurring check" if checked else "Reminder" if wait.kind == KIND_TIME else "Wait"
    state, tone = ("Scheduled", "waiting") if wait.kind == KIND_TIME else ("Waiting", "waiting")
    facts: tuple = ()
    if wait.pending_text or wait.held_text:
        # It has ended; its message to the chat is not saved yet.
        state = ENDINGS.get(wait.outcome, "Ended")
        tone = _ENDING_TONES.get(wait.outcome, "ended")
        facts = _facts(("message to the chat", "on its way"))
    elif checked:
        if wait.check_running(now):
            state, tone = "Running now", "running"
        more = wait.check_at < wait.deadline
        facts = _facts(
            ("", every_words(wait.check_every_s)),
            ("next run", _at(wait.check_at) if more else "none before it ends"),
            ("ends", _at(wait.deadline)),
            ("runs so far", str(wait.check_runs) if wait.check_runs else ""),
        )
    elif wait.kind == KIND_TIME:
        facts = _facts(("due", _at(wait.deadline)))
    elif wait.kind != KIND_NEEDS_YOU:
        facts = _facts(("gives up", _at(wait.deadline)))
    return dict(
        title=title,
        kind=kind,
        state=state,
        tone=tone,
        active=True,
        order=wait.deadline,
        facts=facts,
    )


def ended_entry(wait: EndedWait) -> dict:
    checked = wait.every_s > 0
    return dict(
        title=safe_words(
            wait.note, "A check it gave no description for" if checked else "A reminder"
        ),
        kind="Recurring check" if checked else "Reminder",
        state=ENDINGS.get(wait.outcome, "Ended"),
        tone=_ENDING_TONES.get(wait.outcome, "ended"),
        active=False,
        order=wait.ended_at,
        facts=_facts(
            ("", every_words(wait.every_s) if checked else ""), ("ended", _at(wait.ended_at))
        ),
    )


def job_entry(row: dict) -> dict:
    name = str(row.get("state") or "")
    state, tone = _JOB_STATES.get(name, ("Result unknown", "ended"))
    program = program_name(row.get("command"))
    test = row.get("purpose") == verification.PURPOSE
    fallback = "A test run" if test else f"A {program} command" if program else "A command"
    active = name in ("queued", "running")
    since = row.get("started_at") if name == "running" else row.get("submitted_at")
    facts = (
        _facts(("started" if name == "running" else "queued", _at(since)))
        if active
        else _facts(("ended", _at(row.get("finished_at"))))
    )
    return dict(
        title=safe_words(str(row.get("label") or ""), fallback),
        kind="Test run" if test else "Queued command",
        state=state,
        tone=tone,
        active=active,
        facts=facts,
        order=float((since if active else row.get("finished_at")) or 0),
    )


def _chat(app: Any, chat_id: str, keys: Collection[str], projection: Any) -> _Chat:
    state = app.state.app_state
    current = state.chat_current_session_key(next(iter(keys))) if keys else ""
    session = state.sessions.get(current)
    return _Chat(
        chat_id=chat_id,
        keys=frozenset(keys),
        session=session,
        title=session.display_title if session is not None else "A chat no longer listed",
        path=state.chat_path_for_session(current) if session is not None else "",
        works=tuple(projection.direct_works_for_chat(chat_id)),
    )


def _work_links(work_ids: Iterable[str]) -> tuple[tuple[str, str], ...]:
    refs = [ref for work_id in sorted(work_ids) if (ref := WorkRef.from_work_id(work_id))]
    return tuple((ref.source_key, work_href(ref.work_id)) for ref in refs)


async def chat_background(app: Any, session_key: str) -> BackgroundList:
    """Everything of one chat, whichever of its legs ``session_key`` names."""
    state = app.state.app_state
    chat_id = state.chat_identity_key(session_key)
    # Built now, not the front page's: that one may be older than the chat's joining a Work.
    projection = state.work_projection()
    chat = _chat(app, chat_id, state.chat_session_keys(session_key), projection)
    return await _read(app, (chat,))


async def work_background(app: Any, ref: WorkRef) -> BackgroundList | None:
    """The Work's: its direct chats' rows that may be for it; None for a Work not known."""
    state = app.state.app_state
    projection = state.work_projection()
    work = projection.get(ref)
    if work is None:
        return None
    members = {m.chat_id for m in work.memberships if m.direct}
    legs: dict[str, tuple[str, ...]] = {}
    snapshot = state.chat_snapshot()
    for key in state.sessions:
        chat_id = state.chat_identity_key(key, snapshot)
        if chat_id in members and chat_id not in legs:
            legs[chat_id] = tuple(state.chat_session_keys(key))
    chats = [_chat(app, chat_id, legs.get(chat_id, ()), projection) for chat_id in sorted(members)]
    return await _read(app, chats, work_id=ref.work_id)


async def _read(app: Any, chats: Sequence[_Chat], *, work_id: str = "") -> BackgroundList:
    now = time.time()
    state = app.state.app_state
    by_id = {chat.chat_id: chat for chat in chats}
    by_key = {key: chat for chat in chats for key in chat.keys}
    entries: list[Entry] = []
    unread: list[str] = []

    def add(fields: dict, chat: _Chat | None, works: Collection[str]) -> None:
        if work_id and work_id not in works:
            return
        entries.append(
            Entry(
                **fields,
                chat_title=chat.title if chat else "",
                chat_path=chat.path if chat else "",
                works=_work_links(works),
            )
        )

    registry = getattr(getattr(app.state, "wake_on", None), "registry", None)
    if registry is not None:
        try:
            waits = await asyncio.to_thread(registry.read_strict)
        except (OSError, ValueError):
            unread.append("its scheduled checks and waits")
        else:
            for wait in waits:
                chat = by_id.get(wait.chat_id)
                if chat is not None and wait.kind != KIND_WATCH:
                    add(wait_entry(wait, now), chat, wait_works(state, wait, chat.works))
        try:
            ended = await asyncio.to_thread(registry.ended)
        except (OSError, ValueError):
            unread.append("the checks that ended lately")
        else:
            for item in ended:
                chat = by_id.get(item.chat_id)
                if chat is not None and item.ended_at > now - ENDED_KEEP_S:
                    works = (item.work_id,) if item.work_id else chat.works
                    add(ended_entry(item), chat, works)

    client = getattr(app.state, "runtime_http", None)
    try:
        if client is None:
            raise ValueError("no Runtime")
        rows = await _runtime_rows(client, "/jobs", "jobs", strict=True)
    except (httpx.HTTPError, ValueError):
        unread.append("its queued commands")
        rows = []
    rows.sort(key=lambda row: -float(row.get("finished_at") or 0))
    finished = 0
    for row in rows:
        chat = by_key.get(str(row.get("session_key") or ""))
        named = str(row.get("owner_work_id") or row.get("work_id") or "").lower()
        works = (named,) if named else chat.works if chat else ()
        if chat is None and not (work_id and named == work_id):
            continue
        if work_id and work_id not in works:
            continue
        if str(row.get("state") or "") in FINAL_STATES:
            finished += 1
            if finished > MAX_ENDED_JOBS:
                continue
        add(job_entry(row), chat, works)

    accounts = {account.key: account for account in app.state.accounts}
    for chat in chats:
        session = chat.session
        account = accounts.get(session.account_key) if session is not None else None
        if account is None:
            continue
        try:
            provider = PROVIDERS[account.provider_id]
            commands = await asyncio.to_thread(provider.background_commands, account, session)
        except Exception:  # noqa: BLE001 -- one unreadable transcript hides no other row
            log.warning("background: could not read %s's commands", session.key, exc_info=True)
            unread.append("the commands its agent left running")
            continue
        for command in commands:
            fields = dict(
                title=command_title(command),
                kind="Shell command",
                state="Running",
                tone="running",
                active=True,
                order=command.started_at.timestamp() if command.started_at else 0.0,
                facts=_facts(("started", command.started_at)),
            )
            add(fields, chat, chat.works)

    running = [entry for entry in entries if entry.active]
    done = [entry for entry in entries if not entry.active]
    return BackgroundList(
        active=tuple(sorted(running, key=lambda e: (e.tone != "running", e.order))),
        ended=tuple(sorted(done, key=lambda e: -e.order)),
        unread=tuple(dict.fromkeys(unread)),
        read_at=datetime.fromtimestamp(now, UTC),
    )
