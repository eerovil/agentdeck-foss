"""Helpers: chats that keep investigating one subject each, by themselves (#6270).

A helper is a folder of text files beside the deck's database, ``helpers/<name>/``: its
settings (``helper.toml``), base prompt (``prompt.md``), own part (``own.md``) and notes
(``notes.md``). Agents write there; the deck reads it, and removes only a
``tell-owner`` the owner has opened. Each *look* is the next leg of the
helper's one chat, with a clean context and on whichever account has room.

One loop decides: a look starts when one of the helper's triggers has fired and token pressure
is below its limit. Helpers run side by side, each at most one look at a time. ``state.json``
beside the folders holds what the deck decided. It is written before a start is sent, so a crash
can lose a look but never makes two.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import fcntl
import json
import logging
import tomllib
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .helper_guide import RULES
from .models import Capability
from .pending_events import refused_before_write
from .titles import title_evidence_signature
from .wake_on import CHECK_NOT_YET, run_check

log = logging.getLogger(__name__)

TOPIC = "helpers"
CHECK_INTERVAL_S = 30.0
#: A trigger with a command and no ``every`` is asked this often.
COMMAND_EVERY_MIN = 5.0
COMMAND_TIMEOUT_S = 60.0
#: Between two looks of one helper that start by themselves.
START_GAP = timedelta(minutes=30)
#: A look just started counts as running until its chat can be seen working: this long once
#: the chat is known, and ``START_GAP`` while it is not, when the start may still be on its way.
SETTLING = timedelta(minutes=2)
#: How much of a trigger's output the look is told.
MAX_DETAIL = 600

WORKING, RESTING, OFF, TROUBLE = "working", "resting", "off", "trouble"
#: It has a question, or left something to say in ``NEWS_FILE``: the blue ring (#6351).
CALLING = "calling"
#: One sentence for the owner. The helper writes it, and a press on its button removes it.
NEWS_FILE = "tell-owner"


class Trigger(BaseModel):
    """Minutes, a command, or both: "every 2 hours, if the command says anything is new"."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    every: float | None = Field(default=None, gt=0)
    command: str = ""

    @model_validator(mode="after")
    def _something(self) -> Trigger:
        if self.every is None and not self.command.strip():
            raise ValueError("a trigger needs `every`, `command` or both")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    emoji: str = Field(min_length=1, max_length=8)
    on: bool = False
    #: Starts by itself only while token pressure, in the top bar's whole hours, is below this.
    limit: float
    projects: list[str] = []
    trigger: list[Trigger] = Field(min_length=1)

    @model_validator(mode="after")
    def _names(self) -> Settings:
        if len({trigger.name for trigger in self.trigger}) != len(self.trigger):
            raise ValueError("two triggers have the same name")
        return self


@dataclass(frozen=True)
class Helper:
    """One folder as it reads now. ``error`` says why it cannot run."""

    slug: str
    path: Path
    settings: Settings | None = None
    prompt: str = ""
    own: str = ""
    asked_at: datetime | None = None  # when its ``run-now`` file was last touched
    error: str = ""
    news: str = ""  # what it left in ``NEWS_FILE``


@dataclass(frozen=True)
class Look:
    """One start: the message, and the chat it carries on (none for a helper's first)."""

    helper: Helper
    token: str
    message: str
    chat: str | None


@dataclass(frozen=True)
class Circle:
    """What the front page shows of one helper."""

    slug: str
    name: str
    emoji: str
    state: str
    why: str
    chat: str | None


def _text(path: Path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


def read_helper(path: Path) -> Helper:
    try:
        settings = Settings.model_validate(tomllib.loads((path / "helper.toml").read_text()))
        prompt, own = _text(path / "prompt.md"), _text(path / "own.md")
        news = _text(path / NEWS_FILE)[:MAX_DETAIL]
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        return Helper(path.name, path, error=f"helper.toml: {where} {first['msg']}".strip())
    except (OSError, ValueError) as exc:
        return Helper(path.name, path, error=f"its files cannot be read: {exc}")
    try:
        asked = datetime.fromtimestamp((path / "run-now").stat().st_mtime, UTC)
    except OSError:
        asked = None
    error = "" if prompt else "prompt.md is missing or empty"
    return Helper(path.name, path, settings, prompt, own, asked, error, news)


def read_helpers(directory: Path) -> list[Helper]:
    if not directory.is_dir():
        return []
    return [read_helper(file.parent) for file in sorted(directory.glob("[!.]*/helper.toml"))]


def brief(helper: Helper, reasons: Sequence[str]) -> str:
    """The first message of a look."""
    settings = helper.settings
    assert settings is not None
    why = "\n".join(f"- {reason}" for reason in reasons)
    projects = ", ".join(settings.projects) or "none, so file nothing"
    own = f"\n\n## Your own part (own.md)\n\n{helper.own}" if helper.own else ""
    return (
        f"{settings.emoji} {settings.name}: a new look\n\nWhy now:\n{why}\n\n"
        f"Your folder: {helper.path}\nProjects you may file Works in: {projects}\n\n"
        f"{RULES}\n\n## Base prompt (prompt.md)\n\n{helper.prompt}{own}"
    )


def _when(entry: dict, key: str) -> datetime | None:
    value = entry.get(key)
    return datetime.fromisoformat(value) if value else None


def hours(value: float) -> str:
    return f"{value:g} h".replace("-", "−")


class HelperService:
    """The loop, and what the front page shows of it."""

    def __init__(
        self,
        directory: Path,
        *,
        pressure: Callable[[], float | None],
        start: Callable[[Look], Awaitable[tuple[bool, str]]],
        busy: Callable[[str], bool],
        waits_for_owner: Callable[[str], bool],
        chat_of: Callable[[str], str | None],
        name_chat: Callable[[str, str], None] = lambda key, title: None,
        others: Callable[[], Iterable[Any]] = tuple,
        ready: Callable[[], Awaitable[bool]] | None = None,
        on_change: Callable[[], None] = lambda: None,
        env: dict[str, str] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.directory = directory
        self.circles: tuple[Circle, ...] = ()
        self._pressure = pressure
        self._start_look = start
        self._busy = busy
        self._waits_for_owner = waits_for_owner
        self._chat_of = chat_of
        self._name_chat = name_chat
        self._others = others
        self._ready = ready
        self._on_change = on_change
        self._env = env or {}
        self._sleep = sleep
        self._task: asyncio.Task | None = None
        self._refused: dict[str, str] = {}

    @property
    def state_path(self) -> Path:
        return self.directory / "state.json"

    def _read_state(self) -> dict[str, dict]:
        """An unreadable file raises: guessing "never started" could start a look twice."""
        try:
            return json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return {}

    def _write_state(self, state: dict) -> None:
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False))
        temporary.replace(self.state_path)

    async def check(self, now: datetime | None = None) -> Look | None:
        """One pass: read the folders, ask the triggers, start at most one look."""
        helpers = await asyncio.to_thread(read_helpers, self.directory)
        if not helpers:
            self._show(())
            return None
        with open(self.directory / ".lock", "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None  # another web process is in its own pass
            return await self._pass(helpers, now or datetime.now(UTC))

    async def _pass(self, helpers: list[Helper], now: datetime) -> Look | None:
        state = self._read_state()
        for helper in helpers:
            entry = state.setdefault(helper.slug, {})
            if entry.get("token") and (key := self._chat_of(entry["token"])):
                entry["chat"] = key
                if helper.settings is not None:
                    self._name_chat(key, f"{helper.settings.emoji} {helper.settings.name}")
        await asyncio.gather(
            *(
                self._ask_triggers(helper, state[helper.slug], now)
                for helper in helpers
                if not helper.error and helper.settings.on
            )
        )
        self._write_state(state)
        look = self._next(helpers, state, now)
        if look is not None:
            self._draw(helpers, state, now, starting=look.helper.slug)
            look = await self._begin(look, state, now)
        self._draw(helpers, state, now)
        return look

    async def _ask_triggers(self, helper: Helper, entry: dict, now: datetime) -> None:
        checked = entry.setdefault("checked", {})
        last = _when(entry, "started")
        waiting: dict[str, str] = {}
        trouble: dict[str, str] = {}
        for trigger in helper.settings.trigger:
            name = trigger.name
            if name in entry.get("waiting", {}):
                waiting[name] = entry["waiting"][name]
            if name in entry.get("trouble", {}):
                trouble[name] = entry["trouble"][name]
            # From the look or the last asking, whichever is later: after a look, "every two
            # hours" means two hours from it.
            since = max(filter(None, (last, _when(checked, name))), default=None)
            every = timedelta(minutes=trigger.every or COMMAND_EVERY_MIN)
            if since is not None and now - since < every:
                continue
            checked[name] = now.isoformat()
            if not trigger.command:
                waiting[name] = name
                continue
            env = {**self._env, "HELPER_LAST_LOOK": last.isoformat() if last else ""}
            code, output, why = await run_check(
                trigger.command, str(helper.path), COMMAND_TIMEOUT_S, env
            )
            trouble.pop(name, None)
            if code == 0:
                detail = output.strip()[-MAX_DETAIL:]
                waiting[name] = f"{name}: {detail}" if detail else name
            elif code != CHECK_NOT_YET:
                trouble[name] = f"the trigger “{name}” failed: {why}"
                log.warning("helper %s: %s", helper.slug, trouble[name])
        entry["waiting"], entry["trouble"] = waiting, trouble

    @staticmethod
    def _asked(helper: Helper, entry: dict) -> bool:
        """The ``run-now`` file is newer than the last look, so nothing has to delete it."""
        last = _when(entry, "started")
        return helper.asked_at is not None and (last is None or helper.asked_at > last)

    def _running(self, entry: dict, now: datetime) -> bool:
        started = _when(entry, "started")
        known = entry.get("token") and self._chat_of(entry["token"])
        if started is not None and now - started < (SETTLING if known else START_GAP):
            return True
        return bool(entry.get("chat")) and self._busy(entry["chat"])

    def _next(self, helpers: list[Helper], state: dict, now: datetime) -> Look | None:
        """The one to start in this pass; another that is due starts in the next."""
        pressure = self._pressure()
        due = []
        for helper in helpers:
            entry = state[helper.slug]
            chat = entry.get("chat")
            if helper.error or self._running(entry, now):
                continue
            if chat and self._waits_for_owner(chat):
                continue
            last = _when(entry, "started")
            asked = self._asked(helper, entry)
            by_itself = (
                (last is None or now - last >= START_GAP)
                and helper.settings.on
                and entry.get("waiting")
                and pressure is not None
                and pressure < helper.settings.limit
            )
            if asked or by_itself:
                due.append((not asked, entry.get("started") or "", helper))
        if not due or tuple(self._others()):  # a replaced web process may still start one
            return None
        not_asked, _, helper = min(due, key=lambda item: item[:2])
        entry = state[helper.slug]
        reasons = list(entry.get("waiting", {}).values())
        if not not_asked:
            reasons.insert(0, "You were asked to run now.")
        return Look(helper, uuid.uuid4().hex, brief(helper, reasons), entry.get("chat"))

    async def _begin(self, look: Look, state: dict, now: datetime) -> Look | None:
        slug = look.helper.slug
        before = copy.deepcopy(state[slug])
        state[slug].update(token=look.token, started=now.isoformat(), waiting={})
        self._write_state(state)
        started, why = await self._start_look(look)
        if started:
            self._refused.pop(slug, None)
            log.info("helper %s: a look started", slug)
            return look
        # Proven that nothing started, so the next pass may try again.
        state[slug] = before
        self._write_state(state)
        if self._refused.get(slug) != why:
            log.warning("helper %s: the look did not start: %s", slug, why)
        self._refused[slug] = why
        return None

    def _draw(self, helpers: list[Helper], state: dict, now: datetime, starting="") -> None:
        pressure = self._pressure()
        circles = []
        for helper in helpers:
            entry, settings = state[helper.slug], helper.settings
            waiting, asked = entry.get("waiting"), self._asked(helper, entry)
            trouble = helper.error or "; ".join(entry.get("trouble", {}).values())
            chat = entry.get("chat")
            if helper.slug == starting or self._running(entry, now):
                kind, why = WORKING, "Working now."
            elif trouble:
                kind, why = TROUBLE, trouble[:1].upper() + trouble[1:]
            elif chat and self._waits_for_owner(chat):
                kind, why = CALLING, "Waiting for your answer in its chat."
            elif chat and helper.news:
                kind, why = CALLING, helper.news
            elif not settings.on and not asked:
                kind, why = OFF, "Off."
            elif (waiting or asked) and helper.slug in self._refused:
                kind, why = RESTING, f"Could not start: {self._refused[helper.slug]}"
            elif asked:
                kind, why = RESTING, "Asked to run. Starts in a moment."
            elif not waiting:
                kind, why = RESTING, "Nothing new to look at."
            elif pressure is None:
                kind, why = RESTING, "Token pressure is not known, so it does not start."
            elif pressure >= settings.limit:
                kind = RESTING
                why = (
                    f"Has something to look at, but starts only below {hours(settings.limit)}"
                    f" of token pressure. It is {hours(pressure)} now."
                )
            else:
                kind, why = RESTING, "Has something to look at. Starts soon."
            name, emoji = (settings.name, settings.emoji) if settings else (helper.slug, "❔")
            circles.append(Circle(helper.slug, name, emoji, kind, why, chat))
        self._show(tuple(circles))

    def _show(self, circles: tuple[Circle, ...]) -> None:
        if circles != self.circles:
            self.circles = circles
            self._on_change()

    def opened(self, circle: Circle) -> None:
        """The owner opened its chat, so what it had to say is read. A question stays blue."""
        if circle.state != CALLING or not circle.chat or self._waits_for_owner(circle.chat):
            return
        with contextlib.suppress(OSError):
            (self.directory / circle.slug / NEWS_FILE).unlink(missing_ok=True)
            read = replace(circle, state=RESTING, why="You have read what it had to say.")
            self._show(tuple(read if item is circle else item for item in self.circles))

    async def _run(self) -> None:
        # Before the first scans no chat reads as working, so nothing may start.
        while self._ready is not None and not await self._ready():
            pass
        while True:
            try:
                await self.check()
            except Exception:
                log.exception("helpers: a pass failed")
            await self._sleep(CHECK_INTERVAL_S)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="helpers")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def start_look(app: Any, usage_cache: Path | None, look: Look) -> tuple[bool, str]:
    """Start ``look`` on the account with most room: whether it counts as started, and why not.

    A look after the first is the next leg of the helper's chat, on either provider, behind the
    same one-successor fence as Continue and the usage move.
    """
    from .providers import PROVIDERS
    from .usage_move import pick_account
    from .web.account_settings import saved_chat_defaults
    from .web.chat_successor import reserve_successor

    state, injector, db = app.state.app_state, app.state.injector, app.state.db
    able = [a for a in app.state.accounts if PROVIDERS[a.provider_id].can_start_session(a)]
    # No current account to leave out: a look may stay where the last one ran.
    account = pick_account(able, "", usage_cache, db.planned_resets())
    if account is None:
        return False, "no account has room now"
    if refusal := PROVIDERS[account.provider_id].user_message_refusal(look.message):
        return False, refusal
    continued: dict[str, str] = {}
    if look.chat:
        source = state.chat_newest_leg_key(look.chat)
        reservation = reserve_successor(state, lambda: injector, source, look.token)
        if reservation not in ("new", "reserved"):
            return False, f"its chat could not be continued ({reservation})"
        continued = {"origin": "continue", "source_session_key": source}
    saved = saved_chat_defaults(db, account)
    result = await injector.start_new(
        account,
        PROVIDERS[account.provider_id],
        look.helper.path,
        look.message,
        model=saved.model,
        effort=saved.effort,
        session_token=look.token,
        allow_over_budget=True,
        **continued,
    )
    answer = await injector.new_start_answer(account.key) if result.accepted else result
    # No answer, or a connection lost after the start was sent, may be a running look.
    started = not refused_before_write(answer)
    why = "" if started else str(answer.reason or "the start was refused")
    if not started and continued:
        state.release_chat_successor(look.token)
    return started, why


def service_for(
    app: Any,
    *,
    pressure: Callable[[], float | None],
    usage_cache: Callable[[], Path | None],
    others: Callable[[], Iterable[Any]],
    ready: Callable[[], Awaitable[bool]],
) -> HelperService:
    """The live deck's service, with its folders beside the deck's database."""
    state, injector, db_path = app.state.app_state, app.state.injector, Path(app.state.db.path)

    def legs(key: str) -> set[str]:
        return {state.chat_current_session_key(key), state.chat_newest_leg_key(key)}

    def capable(key: str, capability: Capability) -> bool:
        return any(
            (session := state.sessions.get(leg)) is not None and capability in session.capabilities
            for leg in legs(key)
        )

    def waits_for_owner(key: str) -> bool:
        return capable(key, Capability.INTERACT)

    def busy(key: str) -> bool:
        """Mid-turn, or owing an answer. A question to the owner is not work."""
        if waits_for_owner(key):
            return False
        return capable(key, Capability.STEER) or any(
            injector.session_busy(leg) or injector.awaits_answer(leg) for leg in legs(key)
        )

    def name_chat(key: str, title: str) -> None:
        # Kept as a hand-typed name, as the deck chat's is, so a look cannot rename the chat.
        session, standing = state.sessions.get(key), state.generated_title_for(key)
        if session is not None and (standing is None or standing.source != "user"):
            state.set_generated_title(key, title, title_evidence_signature(session), source="user")

    return HelperService(
        db_path.parent / "helpers",
        pressure=pressure,
        start=lambda look: start_look(app, usage_cache(), look),
        busy=busy,
        waits_for_owner=waits_for_owner,
        chat_of=state.session_key_for_token,
        name_chat=name_chat,
        others=others,
        ready=ready,
        on_change=lambda: state.bus.publish(TOPIC),
        env={"HELPER_DECK_DB": str(db_path)},
    )
