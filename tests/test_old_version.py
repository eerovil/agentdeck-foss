"""An update runs two web versions at once: what the new one leaves to the old one until it
has really exited (#6659, scenarios S1-S11 of Acceptance v1)."""

import asyncio
import logging
from collections import Counter
from types import SimpleNamespace

import pytest

import agentdeck.old_version as old_version
from agentdeck.app import create_app
from agentdeck.auto_dream import AutoDream
from agentdeck.config import (
    AppConfig,
    AutoDreamConfig,
    HelpersConfig,
    HistoryConfig,
    PollerConfig,
)
from agentdeck.epic_preview import EpicPreviewService
from agentdeck.helpers import HelperService
from agentdeck.models import PullRequestRef
from agentdeck.old_version import OldVersion
from agentdeck.push import PushService
from agentdeck.scheduled_messages import ScheduledMessageService
from agentdeck.state import AppState
from agentdeck.usage_move import UsageMoveService
from agentdeck.wake_on import WakeOnService
from agentdeck.web import standin
from agentdeck.web.start_spares import StartSpares
from agentdeck.web.work_view import WorkOverviewService

ACTING = {
    "messages": ScheduledMessageService,
    "moves": UsageMoveService,
    "waits": WakeOnService,
    "epics": EpicPreviewService,
    "spares": StartSpares,
    "leftover": AutoDream,
    "helpers": HelperService,
}


@pytest.fixture
def deck(tmp_path, monkeypatch):
    """The whole app, the processes beside it, and what each acting job's start counted."""
    monkeypatch.setattr(old_version, "POLL_S", 0.005)
    monkeypatch.setenv("AGENTDECK_GITHUB_CACHE", str(tmp_path / "github.sqlite3"))
    monkeypatch.setenv("AGENTDECK_DEPLOY_STATE", str(tmp_path / "deploy"))
    started: Counter = Counter()
    for name, service in ACTING.items():
        monkeypatch.setattr(service, "start", lambda _self, name=name: started.update([name]))

    # What a wait leaves owed: the phone's catch-up (S8) and the Android app's open notes.
    monkeypatch.setattr(
        WorkOverviewService, "old_version_gone", lambda _self: started.update(["catch-up"])
    )
    monkeypatch.setattr(PushService, "seed", lambda _self: started.update(["open notes"]))

    async def adviser(_app):
        started["stand-in"] += 1

    monkeypatch.setattr(standin, "run", adviser)
    config = AppConfig(
        accounts=[],
        history=HistoryConfig(db_path=str(tmp_path / "deck.db")),
        poller=PollerConfig(root=str(tmp_path / "poller")),
        auto_dream=AutoDreamConfig(enabled=True),
        helpers=HelpersConfig(enabled=True),
    )
    app = create_app(config)
    running: dict[str, bool] = {}

    def beside(*names):
        running.update(dict.fromkeys(names, True))
        app.state.old_version = OldVersion(lambda: names, lambda name: running[name])

    return SimpleNamespace(app=app, started=started, running=running, beside=beside)


ALL_ONCE = dict.fromkeys([*ACTING, "catch-up", "open notes", "stand-in"], 1)


async def _until(done):
    for _ in range(400):
        if done():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("it never came")


async def test_an_ordinary_update_starts_every_acting_job_once_and_only_after_the_exit(deck):
    """S1, and S5: the supervisor's message about it changes nothing, before or after."""
    from agentdeck.shared_file import refresh_shared_files

    deck.beside("old")
    async with deck.app.router.lifespan_context(deck.app):
        refresh_shared_files()  # the drained command, too early
        await asyncio.sleep(0.05)
        assert deck.started == {}
        deck.running["old"] = False  # and no command at all this time
        await _until(lambda: "stand-in" in deck.started)
        refresh_shared_files()
        await asyncio.sleep(0.02)
        assert deck.started == ALL_ONCE


async def test_with_no_old_version_the_jobs_start_during_startup(deck):
    """S2: a first start, or the next one after a crash."""
    async with deck.app.router.lifespan_context(deck.app):
        assert {name: deck.started[name] for name in ACTING} == dict.fromkeys(ACTING, 1)
        await _until(lambda: deck.started == ALL_ONCE)


async def test_after_two_quick_updates_the_newest_waits_for_both(deck):
    """S3 and S4: the middle one's exit is no permission; a later one is not waited for."""
    deck.beside("oldest", "middle")
    async with deck.app.router.lifespan_context(deck.app):
        deck.running["later"] = True
        deck.running["middle"] = False
        await asyncio.sleep(0.05)
        assert deck.started == {}
        deck.running["oldest"] = False
        await _until(lambda: deck.started == ALL_ONCE)


@pytest.mark.parametrize("exits_after_stop", [True, False])
async def test_a_hung_old_version_is_stopped_at_the_limit_and_still_waited_for(
    monkeypatch, exits_after_stop
):
    """S6: untouched just before ten minutes, stopped once at ten, and only its exit counts."""
    now, stopped, started_at = [0.0], [], []

    async def sleep(seconds):
        now[0] += seconds
        await asyncio.sleep(0)

    clock = SimpleNamespace(time=lambda: now[0])
    monkeypatch.setattr(
        old_version,
        "asyncio",
        SimpleNamespace(
            get_running_loop=lambda: clock, sleep=sleep, create_task=asyncio.create_task
        ),
    )
    exit_at = 900.0 if exits_after_stop else 599.0
    old = OldVersion(
        lambda: ["old"], lambda _: now[0] < exit_at, lambda name: stopped.append((name, now[0]))
    )
    await old.start_jobs([lambda: started_at.append(now[0])])
    assert stopped == ([("old", 600.0)] if exits_after_stop else [])
    assert started_at == [exit_at]


async def test_a_version_replaced_while_it_waits_has_done_nothing(deck):
    """S7: it stops cleanly, and no job starts though the old one exits meanwhile."""
    deck.beside("old")
    async with deck.app.router.lifespan_context(deck.app):
        pass
    deck.running["old"] = False
    await asyncio.sleep(0.03)
    assert deck.started == {}


async def test_one_job_that_fails_to_start_keeps_no_other_from_starting(caplog):
    """S10, alone and after a wait."""
    started = []

    def broken():
        raise RuntimeError("no store")

    running = [True]
    jobs = [broken, lambda: started.append("next")]
    with caplog.at_level(logging.ERROR, old_version.__name__):
        assert OldVersion(tuple).start_jobs(jobs) is None
        assert started == ["next"] and "did not start" in caplog.text
        caplog.clear()
        old = OldVersion(lambda: ["old"], lambda _: running[0])
        later = old.start_jobs(jobs)
        running[0] = False
        await later
    assert started == ["next", "next"] and "no store" in caplog.text


async def test_a_pull_request_registered_with_the_old_version_is_known_after_its_exit(deck):
    """S11 (#3244): the new one had loaded its list before the registration."""
    deck.beside("old")
    state = deck.app.state.app_state
    pull = PullRequestRef("eerovil/agentdeck", 9)
    AppState(db=deck.app.state.db).add_pull_request("claude_code:main:a", pull)
    async with deck.app.router.lifespan_context(deck.app):
        assert state.pull_requests_for("claude_code:main:a") == ()
        deck.running["old"] = False
        await _until(lambda: state.pull_requests_for("claude_code:main:a") == (pull,))
