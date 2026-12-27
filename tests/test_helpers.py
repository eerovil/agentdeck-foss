"""Helpers (#6270): when a look starts, that one is never doubled, and the front page's row."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from public_copy import shipped
from test_meta_chat import KEY, _app, _client

from agentdeck import helpers
from agentdeck.models import Capability, InjectResult, Session, SessionStatus
from agentdeck.providers import PROVIDERS

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
SAMPLES = Path(__file__).parents[1] / "docs" / "helpers"
MINUTE = timedelta(minutes=1)


def write(root, slug, *, on=True, limit=-10, trigger='every = 60\nname = "hourly"', extra=""):
    folder = root / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "helper.toml").write_text(
        f'name = "{slug.title()}"\nemoji = "⏳"\non = {str(on).lower()}\nlimit = {limit}\n'
        f'projects = ["org/shop"]\n{extra}\n[[trigger]]\n{trigger}\n'
    )
    (folder / "prompt.md").write_text(f"Study {slug}.")
    return folder


class Deck:
    """The service over real folders, with the provider and the chats faked."""

    def __init__(self, root):
        self.root = root
        self.pressure = -20
        self.busy: set[str] = set()
        self.asking: set[str] = set()
        self.others: tuple = ()
        self.answer = (True, "")
        self.started = []
        self.service = self.new_service()

    def new_service(self):
        async def start(look):
            self.started.append(look)
            if isinstance(self.answer, BaseException):
                raise self.answer
            return self.answer

        return helpers.HelperService(
            self.root,
            pressure=lambda: self.pressure,
            start=start,
            busy=lambda key: key in self.busy,
            waits_for_owner=lambda key: key in self.asking,
            chat_of=lambda token: f"chat-{token}",
            others=lambda: self.others,
        )

    async def at(self, minutes=0, service=None):
        """The name of the helper the pass at NOW + ``minutes`` started, or None."""
        look = await (service or self.service).check(NOW + minutes * MINUTE)
        return look.helper.slug if look else None

    @property
    def circle(self):
        return {circle.slug: circle for circle in self.service.circles}


@pytest.fixture
def deck(tmp_path):
    return Deck(tmp_path / "helpers")


@pytest.mark.parametrize(
    ("pressure", "starts"), [(-10, False), (-11, True), (20, False), (None, False)]
)
async def test_pressure_must_be_below_the_helpers_own_limit(deck, pressure, starts):
    write(deck.root, "time")
    deck.pressure = pressure
    assert await deck.at() == ("time" if starts else None)
    assert deck.circle["time"].state == ("working" if starts else "resting")


async def test_a_trigger_waits_for_pressure_and_makes_one_look_with_its_reasons(deck):
    folder = write(
        deck.root,
        "time",
        trigger='every = 60\nname = "hourly"\n[[trigger]]\nname = "news"\ncommand = "echo 12 new"',
    )
    (folder / "own.md").write_text("Look at tests first.")
    deck.pressure = 5
    for minute in range(0, 200, 20):  # both fire many times over
        assert await deck.at(minute) is None
    assert "starts only below −10 h" in deck.circle["time"].why
    assert "5 h now" in deck.circle["time"].why
    deck.pressure = -30
    assert await deck.at(201) == "time"
    (look,) = deck.started
    assert "- hourly\n- news: 12 new" in look.message
    for part in ("Study time.", "Look at tests first.", "org/shop", str(folder), helpers.RULES):
        assert part in look.message
    assert look.chat is None
    # The next look carries on the same chat.
    assert await deck.at(262) == "time"
    assert deck.started[1].chat == f"chat-{look.token}"


async def test_helpers_run_side_by_side_but_each_has_one_look_and_its_own_rest(deck):
    write(deck.root, "load")
    write(deck.root, "time", trigger='every = 5\nname = "often"')
    assert await deck.at() == "load"
    # The other starts in the next pass, though the first still runs.
    deck.busy = {f"chat-{deck.started[0].token}"}
    assert await deck.at(1) == "time"
    assert await deck.at(30) is None  # 29 minutes after its own last start
    assert await deck.at(31) == "time"
    # A look past an hour is left to finish, and is not joined by a second one.
    deck.pressure = 5  # keeps the other out of the way
    assert await deck.at(70) is None
    deck.pressure = -20
    deck.busy |= {f"chat-{look.token}" for look in deck.started}
    assert await deck.at(120) is None
    assert deck.circle["load"].state == "working"
    deck.busy = set()
    assert await deck.at(121) == "load"


async def test_a_question_to_the_owner_holds_only_its_own_helper(deck):
    write(deck.root, "load")
    write(deck.root, "time")
    assert await deck.at() == "load"
    deck.asking = {f"chat-{deck.started[0].token}"}
    assert await deck.at(31) == "time"
    assert await deck.at(65) is None
    load = deck.circle["load"]
    assert (load.state, load.why) == ("calling", "Waiting for your answer in its chat.")
    deck.service.opened(load)  # reading a question does not answer it
    assert deck.circle["load"].state == "calling"


async def test_news_for_the_owner_is_blue_until_its_chat_is_opened(deck):
    news = write(deck.root, "load") / "tell-owner"
    assert await deck.at() == "load"
    news.write_text("The disk fills up on Sundays.\n")
    deck.busy = {f"chat-{deck.started[0].token}"}
    await deck.at(5)
    assert deck.circle["load"].state == "working"
    deck.busy = set()
    await deck.at(6)
    load = deck.circle["load"]
    assert (load.state, load.why) == ("calling", "The disk fills up on Sundays.")
    assert await deck.at(65) == "load"  # news does not hold the next look
    await deck.at(70)
    deck.service.opened(deck.circle["load"])
    assert deck.circle["load"].state == "resting" and not news.exists()
    await deck.at(71)
    assert deck.circle["load"].state == "resting"


async def test_a_look_is_never_doubled_by_a_crash_a_deploy_or_an_unknown_answer(deck):
    write(deck.root, "time")
    deck.others = ("the web process being replaced",)
    assert await deck.at() is None
    deck.others = ()
    # The process dies while the start is under way: it counts as started after the restart.
    deck.answer = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await deck.at()
    deck.answer = (True, "no answer from the provider")
    after = deck.new_service()
    assert [await deck.at(minute, after) for minute in (1, 29)] == [None] * 2
    assert len(deck.started) == 1
    # While its chat cannot be found it may still be on its way, so "run now" waits too.
    after._chat_of = lambda token: None
    folder = deck.root / "time"
    (folder / "run-now").touch()
    touched = (NOW + MINUTE).timestamp()
    os.utime(folder / "run-now", (touched, touched))
    assert await deck.at(29, after) is None
    after._chat_of = lambda token: f"chat-{token}"
    # An unreadable record is no licence to start.
    deck.service.state_path.write_text("{")
    with pytest.raises(ValueError):
        await deck.at(120, after)
    assert len(deck.started) == 1


async def test_only_one_of_two_web_processes_makes_a_pass(deck):
    write(deck.root, "time")
    other, gate = deck.new_service(), asyncio.Event()

    async def slow(look):
        deck.started.append(look)
        await gate.wait()
        return True, ""

    deck.service._start_look = slow
    first = asyncio.create_task(deck.at())
    while not deck.started:
        await asyncio.sleep(0)
        await asyncio.sleep(0.001)
    assert await deck.at(0, other) is None
    gate.set()
    assert await first == "time"
    assert len(deck.started) == 1


async def test_a_clean_refusal_is_tried_again_with_the_same_reasons(deck):
    write(deck.root, "time")
    deck.answer = (False, "no account has room now")
    assert await deck.at() is None
    assert deck.circle["time"].why == "Could not start: no account has room now"
    entry = json.loads(deck.service.state_path.read_text())["time"]
    assert "started" not in entry and entry["waiting"] == {"hourly": "hourly"}
    deck.answer = (True, "")
    assert await deck.at(1) == "time"


async def test_run_now_skips_pressure_and_off_but_not_a_running_look(deck):
    folder = write(deck.root, "time", on=False)
    deck.pressure = 20
    assert await deck.at() is None
    assert deck.circle["time"].state == "off"

    def ask(minute):
        (folder / "run-now").touch()
        touched = (NOW + minute * MINUTE).timestamp()
        os.utime(folder / "run-now", (touched, touched))

    ask(1)
    assert await deck.at(2) == "time"
    assert "You were asked to run now." in deck.started[0].message
    deck.busy = {f"chat-{deck.started[0].token}"}
    ask(5)
    assert await deck.at(6) is None
    assert deck.circle["time"].state == "working"
    deck.busy = set()
    assert await deck.at(7) == "time"
    # Once, though the file is still there.
    assert await deck.at(60) is None


@pytest.mark.parametrize(
    ("break_it", "why"),
    [
        (lambda folder: (folder / "helper.toml").write_text("name = "), "its files cannot be read"),
        (lambda folder: write(folder.parent, folder.name, extra="speed = 1"), "helper.toml: speed"),
        (lambda folder: (folder / "prompt.md").unlink(), "prompt.md is missing"),
        (
            lambda folder: write(
                folder.parent, folder.name, trigger='name = "new"\ncommand = "echo no; exit 7"'
            ),
            "the trigger “new” failed: exit 7",
        ),
    ],
)
async def test_a_broken_helper_says_so_and_the_others_run(deck, break_it, why):
    break_it(write(deck.root, "broken"))
    write(deck.root, "time")
    assert await deck.at() == "time"
    circle = deck.circle["broken"]
    assert circle.state == "trouble" and why.lower() in circle.why.lower()


@shipped("docs/helpers/wasted-time")
async def test_finished_works_are_counted_since_the_last_look(deck, tmp_path):
    """The Wasted time helper's own files: nine do nothing, ten start one look."""
    shutil.copytree(SAMPLES / "wasted-time", deck.root / "time")
    settings = deck.root / "time" / "helper.toml"
    settings.write_text(settings.read_text().replace("on = false", "on = true"))
    path = tmp_path / "deck.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE work_lifecycle (work_id TEXT, event TEXT, at TEXT)")

    def finish(numbers, minute):
        at = (NOW + minute * MINUTE).isoformat()
        rows = [(f"github_issue:org/shop#{n}", "completed", at) for n in numbers]
        with db:
            db.executemany("INSERT INTO work_lifecycle VALUES (?, ?, ?)", rows)

    deck.service._env = {"HELPER_DECK_DB": str(path)}
    # Its last look was at NOW.
    deck.service._write_state({"time": {"started": NOW.isoformat()}})
    finish(range(50), -1)
    finish(range(9), 10)
    assert await deck.at(35) is None
    finish([8], 36)  # the same Work again
    assert await deck.at(41) is None
    finish([9], 42)
    assert await deck.at(47) == "time"
    assert "10 Works finished since" in deck.started[0].message
    # Two hours with none finished cost no model.
    assert [await deck.at(47 + minutes) for minutes in (60, 121, 242)] == [None] * 3
    finish([10], 300)
    assert await deck.at(410) == "time"
    db.close()


@shipped("docs/helpers/host-load/load.py")
async def test_the_load_command_keeps_a_log_and_tells_what_was_busy(tmp_path):
    script = shutil.copy(SAMPLES / "host-load" / "load.py", tmp_path)
    log = tmp_path / "load.jsonl"
    rows = [
        {"at": "2026-12-26T10:00:00+00:00", "load": 30.5, "cores": {"pytest": 14.0}},
        {"at": "2026-12-26T11:00:00+00:00", "load": 3.0, "cores": {}},
    ]
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))

    async def seen(last):
        env = {"HELPER_LAST_LOOK": last}
        return await helpers.run_check(f"python3 {script} seen 24", str(tmp_path), 10, env)

    async def sample(limit):
        return (await helpers.run_check(f"python3 {fast} sample {limit}", str(tmp_path), 10, {}))[0]

    code, output, _ = await seen("")
    assert code == 0 and "load 30.5" in output and "pytest 14.0 cores" in output
    assert (await seen("2026-12-26T10:30:00+00:00"))[0] == 3
    # Rising above the limit fires once, staying above it does not.
    fast = tmp_path / "fast.py"
    fast.write_text(Path(script).read_text().replace("time.sleep(1)", "time.sleep(0)"))
    log.write_text("")
    assert [await sample(limit) for limit in (-1, -1)] == [0, 3]


def _circle(slug, state="resting", chat=None):
    return helpers.Circle(slug, slug.title(), "⏳", state, "Nothing new to look at.", chat)


async def test_the_front_page_row_and_what_a_press_opens(tmp_path):
    app, _, _ = _app(tmp_path, idle_minutes=1)
    assert app.state.helpers is None  # off unless the config asks
    async with _client(app) as client:
        await client.get("/?front=chats")
        assert "/helpers/" not in (await client.get("/")).text
        service = app.state.helpers = Deck(tmp_path / "helpers").service
        service._on_change = lambda: app.state.app_state.bus.publish(helpers.TOPIC)
        service._show((_circle("time", "working", KEY), _circle("load"), _circle("bad", "trouble")))
        page = (await client.get("/")).text
        assert 'class="hp is-working" href="/helpers/time" aria-label="Time: working"' in page
        opened = await client.get("/helpers/time")
        assert opened.status_code == 303
        assert opened.headers["location"] == app.state.app_state.chat_path_for_session(KEY)
        new = (await client.get("/helpers/load")).text
        assert "has not run yet" in new and "Nothing new to look at." in new
        assert (await client.get("/helpers/nobody")).status_code == 404
        # Blue for one that has something to say, until its chat is opened from here.
        service._show((_circle("time", "calling", KEY),))
        page = (await client.get("/")).text
        assert 'class="hp is-calling"' in page and "Time: has something for you" in page
        assert (await client.get("/helpers/time")).status_code == 303
        assert "is-calling" not in (await client.get("/")).text
        # In trouble the reason comes first, with the chat one press on.
        service._show((_circle("time", "trouble", KEY),))
        assert "Open its chat" in (await client.get("/helpers/time")).text


def _look(root, token, chat):
    return helpers.Look(helpers.read_helper(write(root, "time")), token, "Study.", chat)


@pytest.mark.parametrize("second", ["codex:other", "claude_code:main"])
async def test_a_look_is_the_next_leg_of_one_chat_on_any_account(tmp_path, monkeypatch, second):
    app, starts, _ = _app(tmp_path, idle_minutes=60)
    state, answers = app.state.app_state, []

    async def answer(account):
        answers.append(account)
        return InjectResult(True)

    async def start_new(account, provider, cwd, message, **kwargs):
        starts.append((account.key, cwd, kwargs))
        return InjectResult(True)

    monkeypatch.setattr(app.state.injector, "new_start_answer", answer)
    monkeypatch.setattr(app.state.injector, "start_new", start_new)
    chosen = next(account for account in app.state.accounts if account.key == second)
    monkeypatch.setattr("agentdeck.usage_move.pick_account", lambda *args: chosen)
    look = _look(tmp_path / "helpers", "t" * 32, KEY)
    assert (await helpers.start_look(app, None, look))[0]
    ((account, cwd, sent),) = starts
    assert (account, cwd) == (second, look.helper.path)
    assert (sent["origin"], sent["source_session_key"]) == ("continue", KEY)
    assert state.pending_chat_successor(KEY)[0] == look.token
    # Once its chat exists, both legs are one chat.
    new = f"{second}:new"
    state.update_session(Session(new, second, "new", SessionStatus.IDLE, cwd=cwd))
    state.bind_session_token(look.token, new)
    assert state.chat_newest_leg_key(KEY) == new


async def test_a_lost_connection_counts_as_started(tmp_path, monkeypatch):
    app, _, _ = _app(tmp_path, idle_minutes=60)

    async def lost(account):
        return InjectResult(False, "connection lost", write_uncertain=True)

    monkeypatch.setattr(app.state.injector, "new_start_answer", lost)
    look = _look(tmp_path / "helpers", "t" * 32, KEY)
    assert await helpers.start_look(app, None, look) == (True, "")
    assert app.state.app_state.pending_chat_successor(KEY)[0] == look.token


async def test_a_message_the_provider_would_drop_is_not_sent(tmp_path, monkeypatch):
    app, starts, _ = _app(tmp_path, idle_minutes=60)
    main = next(a for a in app.state.accounts if a.key == "claude_code:main")
    monkeypatch.setattr("agentdeck.usage_move.pick_account", lambda *args: main)
    look = _look(tmp_path / "helpers", "t" * 32, KEY)
    started, why = await helpers.start_look(app, None, replace(look, message="Is it Stuck?"))
    assert not started and "Stuck?" in why
    assert not starts and app.state.app_state.pending_chat_successor(KEY) is None


async def test_a_refused_look_frees_its_chat_and_a_full_deck_starts_nothing(tmp_path, monkeypatch):
    app, _, _ = _app(tmp_path, idle_minutes=60)
    look = _look(tmp_path / "helpers", "t" * 32, KEY)

    async def refuse(*args, **kwargs):
        return InjectResult(False, "at_capacity")

    monkeypatch.setattr(app.state.injector, "start_new", refuse)
    assert await helpers.start_look(app, None, look) == (False, "at_capacity")
    assert app.state.app_state.pending_chat_successor(KEY) is None

    # The best account at its limit gives way to the next; with all at it, nothing starts.
    def full(cache, key, **_):
        return ("weekly window at 100%", None) if key in at_limit else ("", None)

    tried = []

    async def start_new(account, *args, **kwargs):
        tried.append(account.key)
        return InjectResult(False, "stop here")

    monkeypatch.setattr("agentdeck.poller_engine.github.account_refusal_detail", full)
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: True)
    monkeypatch.setattr(app.state.injector, "start_new", start_new)
    at_limit = {"claude_code:main"}
    await helpers.start_look(app, None, look)
    at_limit = {"codex:other"}
    await helpers.start_look(app, None, look)
    assert tried == ["codex:other", "claude_code:main"]
    at_limit = {"codex:other", "claude_code:main"}
    assert await helpers.start_look(app, None, look) == (False, "no account has room now")
    assert len(tried) == 2


async def test_the_live_service_reads_a_chats_state(tmp_path):
    app, _, _ = _app(tmp_path, idle_minutes=60)
    state = app.state.app_state

    async def ready():
        return True

    service = helpers.service_for(
        app, pressure=lambda: -50, usage_cache=lambda: None, others=tuple, ready=ready
    )
    assert service.directory == tmp_path / "helpers"

    def chat(*capabilities):
        session = state.sessions[KEY]
        state.update_session(
            Session(
                KEY, session.account_key, "sid1", SessionStatus.LIVE, cwd=tmp_path,
                capabilities=frozenset({Capability.INJECT, *capabilities}),
            )
        )  # fmt: skip
        return service._busy(KEY), service._waits_for_owner(KEY)

    assert chat() == (False, False)
    assert chat(Capability.STEER) == (True, False)
    assert chat(Capability.STEER, Capability.INTERACT) == (False, True)
    service._name_chat(KEY, "⏳ Wasted time")
    assert state.generated_title_for(KEY).title == "⏳ Wasted time"
