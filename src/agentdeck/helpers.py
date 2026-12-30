"""Helpers: chats that keep investigating one subject each, by themselves (#6270).

A helper is a folder of text files beside the deck's database, ``helpers/<name>/``: its
settings (``helper.toml``), base prompt (``prompt.md``), own part (``own.md``) and notes
(``notes.md``). Agents write there; the deck reads it, and removes only a
``tell-owner`` the owner has opened. A *look* goes to the helper's running conversation while
that is in use, by the deck chat's rule (#6594). After an hour without a message it is the
next leg of the chat, with a clean context and on whichever account has room.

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
import hashlib
import json
import logging
import re
import shutil
import subprocess
import tomllib
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .events import EventBus, Subscription
from .models import Capability
from .pending_events import refused_before_write
from .titles import title_evidence_signature
from .wake_on import CHECK_NOT_YET, run_check
from .work_derived import clock

log = logging.getLogger(__name__)

TOPIC = "helpers"
CHECK_INTERVAL_S = 30.0
#: A trigger with a command and no ``every`` is asked this often.
COMMAND_EVERY_MIN = 5.0
COMMAND_TIMEOUT_S = 60.0
#: Between two looks of one helper that start by themselves, unless its ``gap`` says otherwise.
START_GAP = timedelta(minutes=30)
#: A look just started counts as running until its chat can be seen working: this long once
#: the chat is known, and ``START_GAP`` while it is not, when the start may still be on its way.
#: Once it was seen working, the look is over as soon as it stops (#6898).
SETTLING = timedelta(minutes=2)
#: How long a send into the running conversation may take before it counts as unclear.
SEND_TIMEOUT_S = 60.0
#: Why a look counts as started when the running conversation took it.
CONTINUED = "continued"
#: The same when nobody knows whether that conversation got it.
UNCLEAR = "not known whether its conversation got it"
#: How much of a trigger's output the look is told.
MAX_DETAIL = 600

#: What ends the loop's sleep at once: a question box changed, or the owner left a page (#6595).
SIGNALS = ("standin-observe", "page-left")

WORKING, RESTING, OFF, TROUBLE = "working", "resting", "off", "trouble"
#: It has a question, or left something to say in ``NEWS_FILE``: the blue ring (#6351).
CALLING = "calling"
#: One sentence for the owner. The helper writes it, and a press on its button removes it.
NEWS_FILE = "tell-owner"


class Trigger(BaseModel):
    """Minutes, a command, or both: "every 2 hours, if the command says anything is new".

    With ``questions`` the command is asked in every pass while the helper rests, and a pass
    comes at once when a question box changes, the owner leaves a page or its look ends (#6595).
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    every: float | None = Field(default=None, gt=0)
    command: str = ""
    questions: bool = False

    @model_validator(mode="after")
    def _something(self) -> Trigger:
        if self.questions and (self.every is not None or not self.command.strip()):
            raise ValueError("a trigger with `questions` needs `command` and no `every`")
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
    #: Minutes from the start of one look to the next that starts by itself.
    gap: float = Field(default=START_GAP / timedelta(minutes=1), gt=0)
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
    """One start: the message, and the chat it carries on (none for a helper's first).

    ``more`` is the message for the chat's running conversation, or empty when what that
    conversation was told is not known.
    """

    helper: Helper
    token: str
    message: str
    chat: str | None
    more: str = ""


@dataclass(frozen=True)
class Circle:
    """What the front page shows of one helper."""

    slug: str
    name: str
    emoji: str
    state: str
    why: str
    chat: str | None
    #: Switched on. ``state`` can say trouble or calling of one that is off too.
    on: bool = False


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


LIMIT_LINE = re.compile(r"^[ \t]*limit[ \t]*=.*$", re.M)


def set_limit(directory: Path, slug: str, limit: float) -> None:
    """Write the owner's limit into ``helper.toml`` and commit it (#6496): the rest of the file
    is the agents', so only that line changes. ``LookupError`` for no such helper, ``ValueError``
    when the file cannot be changed so."""
    helper = next((item for item in read_helpers(directory) if item.slug == slug), None)
    if helper is None:
        raise LookupError(slug)
    if helper.settings is None:
        raise ValueError(helper.error)
    if helper.settings.limit == limit:
        return
    path = helper.path / "helper.toml"
    # The old line's comment may explain the old limit, so it goes too.
    line = f"limit = {limit:g}  # the owner picked this on the deck's Helpers page"
    text = LIMIT_LINE.sub(line, path.read_text(), count=1)
    wanted = helper.settings.model_copy(update={"limit": limit})
    if Settings.model_validate(tomllib.loads(text)) != wanted:
        raise ValueError("helper.toml: its limit is not on a line of its own")
    temporary = path.with_suffix(".toml.tmp")
    temporary.write_text(text)
    shutil.copymode(path, temporary)
    temporary.replace(path)
    if not (directory / ".git").exists():
        return
    message = f"{helper.settings.name}: the owner set its limit to {limit:g} h"
    try:
        subprocess.run(
            ["git", "-C", str(directory), "commit", "-qm", message, "--", f"{slug}/helper.toml"],
            check=True,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # The limit holds all the same; the helper's next commit can take the line along.
        log.warning("helper %s: its new limit was not committed: %s", slug, exc)


def _parts(helper: Helper, rules: str) -> dict[str, str]:
    """What a look is told besides why it was woken."""
    assert helper.settings is not None
    return {
        "Projects you may file Works in": ", ".join(helper.settings.projects)
        or "none, so file nothing",
        "Common rules": rules,
        "Base prompt (prompt.md)": helper.prompt,
        "Your own part (own.md)": helper.own,
    }


def _told(helper: Helper, rules: str) -> dict[str, str]:
    """A fingerprint of each part, to tell later which have changed."""
    return {
        name: hashlib.sha256(text.encode()).hexdigest()[:16]
        for name, text in _parts(helper, rules).items()
    }


def brief(helper: Helper, rules: str, reasons: Sequence[str]) -> str:
    """The first message of a conversation."""
    settings = helper.settings
    assert settings is not None
    why = "\n".join(f"- {reason}" for reason in reasons)
    (projects, listed), _, *files = _parts(helper, rules).items()
    told = "".join(f"\n\n## {name}\n\n{text}" for name, text in files if text)
    return (
        f"{settings.emoji} {settings.name}: a new look\n\nWhy now:\n{why}\n\n"
        f"Your folder: {helper.path}\n{projects}: {listed}\n\n{rules}{told}"
    )


def brief_more(
    helper: Helper, rules: str, reasons: Sequence[str], told: dict[str, str]
) -> str:
    """The message of a look that goes on in a conversation that was ``told`` the rest."""
    settings, now = helper.settings, _told(helper, rules)
    assert settings is not None
    why = "\n".join(f"- {reason}" for reason in reasons)
    changed = "".join(
        f"## {name}: changed, this replaces the old\n\n{text or 'Empty now.'}\n\n"
        for name, text in _parts(helper, rules).items()
        if told.get(name) != now[name]
    )
    return (
        f"{settings.emoji} {settings.name}: the next look, in the same conversation\n\n"
        f"Why now:\n{why}\n\nYour folder: {helper.path}\n\n{changed}"
        "Everything else you were told still holds. If this conversation has been shortened "
        "since, read `prompt.md`, `own.md` and `projects` in `helper.toml` in your folder again, "
        "and the common rules at the end of `GET $AGENTDECK_URL/api/guide/helpers`. Update "
        "`notes.md` before you end: after an hour's pause you start without this conversation."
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
        rules: str,
        pressure: Callable[[], float | None],
        start: Callable[[Look], Awaitable[tuple[bool, str]]],
        busy: Callable[[str], bool],
        waits_for_owner: Callable[[str], bool],
        chat_of: Callable[[str], str | None],
        name_chat: Callable[[str, str], None] = lambda key, title: None,
        ready: Callable[[], Awaitable[bool]] | None = None,
        on_change: Callable[[], None] = lambda: None,
        env: dict[str, str] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        bus: EventBus | None = None,
    ):
        self.directory = directory
        self.circles: tuple[Circle, ...] = ()
        self._rules = rules  # what every helper is told: ``helper-rules`` in the rule folder
        self._pressure = pressure
        self._start_look = start
        self._busy = busy
        self._waits_for_owner = waits_for_owner
        self._chat_of = chat_of
        self._name_chat = name_chat
        self._ready = ready
        self._on_change = on_change
        self._env = env or {}
        self._sleep = sleep
        self._task: asyncio.Task | None = None
        self._refused: dict[str, str] = {}
        self._bus = bus
        # The entries, as the last pass left them, of the helpers that wake for questions and
        # of those with a look under way: its end starts the next pass at once (#6898).
        self._prompt: dict[str, dict] = {}
        # The ``started`` of each helper's look once its chat was seen working. A pass keeps it
        # in the entry too, as ``seen``, for the process after this one.
        self._seen: dict[str, str] = {}
        self._working: set[str] = set()  # kept over a pass, so a look that ends in one is noticed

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
            self._at_work(helper.slug, entry)
            if self._was_seen(helper.slug, entry):
                entry["seen"] = entry["started"]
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
        self._prompt = {
            helper.slug: state[helper.slug]
            for helper in helpers
            if not helper.error
            and (
                helper.settings.on
                and any(trigger.questions for trigger in helper.settings.trigger)
                or self._running(helper.slug, state[helper.slug], now)
            )
        }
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
            if trigger.questions:
                # What it said before may be answered by now, and during a look it may be soon.
                waiting.pop(name, None)
                if self._running(helper.slug, entry, now):
                    continue
            # From the look or the last asking, whichever is later: after a look, "every two
            # hours" means two hours from it.
            since = max(filter(None, (last, _when(checked, name))), default=None)
            every = timedelta(minutes=trigger.every or COMMAND_EVERY_MIN)
            if not trigger.questions and since is not None and now - since < every:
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

    def _running(self, slug: str, entry: dict, now: datetime) -> bool:
        started = _when(entry, "started")
        if self._at_work(slug, entry):
            return True
        if self._was_seen(slug, entry):
            return False  # its chat was seen working and has stopped, so the look is over
        known = entry.get("token") and self._chat_of(entry["token"])
        return started is not None and now - started < (SETTLING if known else START_GAP)

    def _was_seen(self, slug: str, entry: dict) -> bool:
        started = entry.get("started")
        return bool(started) and started in (self._seen.get(slug), entry.get("seen"))

    def _at_work(self, slug: str, entry: dict) -> bool:
        # By its token: a new chat is not in the entry before the next pass.
        own, started = entry.get("token") and self._chat_of(entry["token"]), entry.get("started")
        chat = own or entry.get("chat")
        working = bool(chat) and self._busy(chat)
        # While a new chat is on its way, work in the one before it is not this look's.
        if working and started and (own or entry.get("unclear") == started):
            self._seen[slug] = started
        return working

    def _prompt_at_work(self) -> set[str]:
        return {slug for slug, entry in self._prompt.items() if self._at_work(slug, entry)}

    def _next(self, helpers: list[Helper], state: dict, now: datetime) -> Look | None:
        """The one to start in this pass; another that is due starts in the next."""
        pressure = self._pressure()
        due = []
        for helper in helpers:
            entry = state[helper.slug]
            chat = entry.get("chat")
            if helper.error or self._running(helper.slug, entry, now):
                continue
            if chat and self._waits_for_owner(chat):
                continue
            last = _when(entry, "started")
            asked = self._asked(helper, entry)
            by_itself = (
                (last is None or now - last >= timedelta(minutes=helper.settings.gap))
                and helper.settings.on
                and entry.get("waiting")
                and pressure is not None
                and pressure < helper.settings.limit
            )
            if asked or by_itself:
                # A waiting question goes first: the others can take the next half minute.
                later = not any(trigger.questions for trigger in helper.settings.trigger)
                due.append((later, not asked, entry.get("started") or "", helper))
        if not due:
            return None
        _, not_asked, _, helper = min(due, key=lambda item: item[:3])
        entry = state[helper.slug]
        reasons = list(entry.get("waiting", {}).values())
        if not not_asked:
            reasons.insert(0, "You were asked to run now.")
        # What was told holds for the chat of the last start. When that chat is not known, or
        # the last send was unclear, neither is what the conversation has read.
        told = entry.get("told") if entry.get("token") and self._chat_of(entry["token"]) else None
        more = brief_more(helper, self._rules, reasons, told) if told else ""
        text = brief(helper, self._rules, reasons)
        return Look(helper, uuid.uuid4().hex, text, entry.get("chat"), more)

    async def _begin(self, look: Look, state: dict, now: datetime) -> Look | None:
        slug = look.helper.slug
        before = copy.deepcopy(state[slug])
        state[slug].update(
            token=look.token,
            started=now.isoformat(),
            waiting={},
            told=_told(look.helper, self._rules),
        )
        self._write_state(state)
        started, why = await self._start_look(look)
        if started:
            self._refused.pop(slug, None)
            if why == CONTINUED:  # no new chat will show up under the look's own token
                state[slug]["token"] = before["token"]
                self._write_state(state)
            elif why == UNCLEAR:  # it went to the known chat or nowhere
                state[slug]["unclear"] = state[slug]["started"]
                self._write_state(state)
            log.info("helper %s: a look started%s", slug, f" ({why})" if why else "")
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
            last = _when(entry, "started")
            rests_till = last + timedelta(minutes=settings.gap) if last and settings else None
            if helper.slug == starting or self._running(helper.slug, entry, now):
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
            elif rests_till and now < rests_till:
                kind = RESTING
                why = f"Has something to look at. Resting until {clock(rests_till)}."
            else:
                kind, why = RESTING, "Has something to look at. Starts soon."
            name, emoji = (settings.name, settings.emoji) if settings else (helper.slug, "❔")
            on = bool(settings and settings.on)
            circles.append(Circle(helper.slug, name, emoji, kind, why, chat, on))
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

    async def show_saved(self) -> None:
        """Draw what the last version left, changing nothing (#6659): the front page and a
        look's own links read the circles while this one's passes still wait for its exit."""
        try:
            while self._ready is not None and not await self._ready():
                pass
            helpers = await asyncio.to_thread(read_helpers, self.directory)
            saved = self._read_state()
            if self._task is None:
                state = {helper.slug: saved.get(helper.slug, {}) for helper in helpers}
                self._draw(helpers, state, datetime.now(UTC))
        except Exception:  # noqa: BLE001 - the first pass draws them
            log.exception("helpers: the saved circles were not drawn")

    async def _run(self) -> None:
        # Before the first scans no chat reads as working, so nothing may start.
        while self._ready is not None and not await self._ready():
            pass
        # Subscribed before the pass, so a signal that comes during it ends the next sleep.
        topics = (*SIGNALS, "sessions")
        with self._bus.subscribe(*topics) if self._bus else contextlib.nullcontext() as signals:
            while True:
                try:
                    await self.check()
                except Exception:
                    log.exception("helpers: a pass failed")
                if signals is None or not self._prompt:
                    await self._sleep(CHECK_INTERVAL_S)
                    continue
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._signal(signals), CHECK_INTERVAL_S)

    async def _signal(self, signals: Subscription) -> None:
        """Until something a helper may start for: a question's signal, or the end of a look."""
        self._working |= self._prompt_at_work()
        while True:
            await signals.get()
            while signals.get_nowait() is not None:
                pass
            before, self._working = self._working, self._prompt_at_work()
            if before - self._working or signals.changed_topics() & set(SIGNALS):
                return

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="helpers")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def continue_look(app: Any, usage_cache: Path | None, look: Look) -> str:
    """Send ``look`` to the chat's running conversation (#6594): "Accepted", "Uncertain", or
    "Refused" when it certainly got nothing, so the look may start clean instead."""
    from . import meta_chat
    from .providers import PROVIDERS
    from .usage_move import pick_account

    state, injector, db = app.state.app_state, app.state.injector, app.state.db
    session = state.sessions.get(look.chat) if look.chat and look.more else None
    if session is None or {
        state.chat_reachable_leg_key(session.key),
        state.chat_newest_leg_key(session.key),
    } != {session.key}:  # moved on since, to a leg that was told something else
        return "Refused"
    if meta_chat.needs_fresh_leg(
        session,
        app.state.chat_door.of(session),
        busy=injector.session_busy(session.key),
        now=datetime.now(UTC),
        minutes=app.state.config.meta_chat.idle_reset_minutes,
    ):
        return "Refused"
    own = [account for account in app.state.accounts if account.key == session.account_key]
    account = pick_account(own, "", usage_cache, db.planned_resets())
    if account is None:
        return "Refused"
    provider = PROVIDERS[account.provider_id]
    if provider.user_message_refusal(look.more):
        return "Refused"
    outcome: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    result = await injector.start(
        account,
        session,
        provider,
        look.more,
        client_action_id=look.token,
        allow_over_budget=True,
        delivery_notice=lambda status: None if outcome.done() else outcome.set_result(status),
    )
    if not result.accepted:
        return "Refused" if refused_before_write(result) else "Uncertain"
    try:
        return await asyncio.wait_for(outcome, SEND_TIMEOUT_S)
    except TimeoutError:
        return "Uncertain"


async def start_look(app: Any, usage_cache: Path | None, look: Look) -> tuple[bool, str]:
    """Start ``look``: whether it counts as started, and why not.

    It goes to the running conversation when that can take it, and otherwise starts clean on
    the account with most room. A clean look after the first is the next leg of the helper's
    chat, on either provider, behind the same one-successor fence as Continue and the usage move.
    """
    from .providers import PROVIDERS
    from .usage_move import pick_account
    from .web.account_settings import saved_chat_defaults
    from .web.chat_successor import reserve_successor

    sent = await continue_look(app, usage_cache, look)
    if sent != "Refused":
        # An unclear send is held like a start whose chat never shows up: never sent again.
        return True, CONTINUED if sent == "Accepted" else UNCLEAR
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
        reservation = await reserve_successor(state, lambda: injector, source, look.token)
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
        await state.let_go_start(look.token)
    return started, why


def service_for(
    app: Any,
    *,
    rules: str,
    pressure: Callable[[], float | None],
    usage_cache: Callable[[], Path | None],
    ready: Callable[[], Awaitable[bool]],
    deck_url: str = "",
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
        # The record last: a message is read only once its turn is on it, so between the
        # questions no look can seem over while it runs (#6898).
        return capable(key, Capability.STEER) or any(
            injector.session_busy(leg)
            or injector.awaits_answer(leg)
            or injector.turn_on_record(leg)
            for leg in legs(key)
        )

    def name_chat(key: str, title: str) -> None:
        # Kept as a hand-typed name, as the deck chat's is, so a look cannot rename the chat.
        session, standing = state.sessions.get(key), state.generated_title_for(key)
        if session is not None and (standing is None or standing.source != "user"):
            state.set_generated_title(key, title, title_evidence_signature(session), source="user")

    return HelperService(
        db_path.parent / "helpers",
        rules=rules,
        pressure=pressure,
        start=lambda look: start_look(app, usage_cache(), look),
        busy=busy,
        waits_for_owner=waits_for_owner,
        chat_of=state.session_key_for_token,
        name_chat=name_chat,
        ready=ready,
        on_change=lambda: state.bus.publish(TOPIC),
        env={"HELPER_DECK_DB": str(db_path), "AGENTDECK_URL": deck_url},
        bus=state.bus,
    )
