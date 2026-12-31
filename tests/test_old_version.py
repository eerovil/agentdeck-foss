"""An update runs two web versions at once: what the new one leaves to the old one until it
has really exited (#6659, scenarios S1-S11 of Acceptance v1)."""

import asyncio
import logging
import threading
from collections import Counter
from types import SimpleNamespace

import pytest
from older_deck import OlderDeck

import agentdeck.old_version as old_version
from agentdeck import chats, work_status_log
from agentdeck.app import ALONE, BACKGROUND, PAGES, create_app
from agentdeck.assistant import AssistantService
from agentdeck.auto_dream import AutoDream
from agentdeck.chat_notes import ChatNotesService
from agentdeck.config import (
    AppConfig,
    AutoDreamConfig,
    HelpersConfig,
    HistoryConfig,
    PollerConfig,
)
from agentdeck.epic_preview import EpicPreviewService
from agentdeck.helpers import HelperService
from agentdeck.issue_latest_comment import LatestCommentService
from agentdeck.issue_marks import IssueMarksService
from agentdeck.issue_refresh import IssueRefreshService
from agentdeck.memory_retry import MemoryRetryService
from agentdeck.old_version import OldVersion
from agentdeck.page_copy import CopiedAssistant
from agentdeck.push import PushService
from agentdeck.quota_retry import QuotaRetryService
from agentdeck.scheduled_messages import ScheduledMessageService
from agentdeck.staging_deploys import StagingDeployService
from agentdeck.usage_move import MovePlanner, UsageMoveService
from agentdeck.wake_on import WakeOnService
from agentdeck.web.container_sweep import ContainerSweep
from agentdeck.web.start_spares import StartSpares
from agentdeck.web.work_view import WorkOverviewService
from agentdeck.webhook_status_cache import WebhookStatusCacheService

ACTING = {
    "messages": ScheduledMessageService,
    "moves": UsageMoveService,
    "waits": WakeOnService,
    "epics": EpicPreviewService,
    "spares": StartSpares,
    "leftover": AutoDream,
    "helpers": HelperService,
}
NOTING = (
    QuotaRetryService,
    MemoryRetryService,
    IssueRefreshService,
    WebhookStatusCacheService,
    LatestCommentService,
    IssueMarksService,
    StagingDeployService,
    ChatNotesService,
    ContainerSweep,
)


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


ALL_ONCE = dict.fromkeys([*ACTING, "catch-up", "open notes"], 1)


async def _look():
    """The last look at what the old one saved, which found nothing."""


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
        await _until(lambda: deck.started == ALL_ONCE)
        refresh_shared_files()
        await asyncio.sleep(0.02)
        assert deck.started == ALL_ONCE


async def test_with_no_old_version_the_jobs_start_during_startup(deck, monkeypatch):
    """S2: a first start, or the next one after a crash."""
    legs, whole = chats._legs, []

    def read_legs(read, ids):
        if ids is None:
            whole.append(threading.current_thread() is threading.main_thread())
        return legs(read, ids)

    monkeypatch.setattr(chats, "_legs", read_legs)
    async with deck.app.router.lifespan_context(deck.app):
        assert whole == [False]  # every chat there ever was is read, and not on the main loop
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
    await old.start_jobs([lambda: started_at.append(now[0])], _look)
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
        assert OldVersion(tuple).start_jobs(jobs, _look) is None
        assert started == ["next"] and "did not start" in caplog.text
        caplog.clear()
        old = OldVersion(lambda: ["old"], lambda _: running[0])
        later = old.start_jobs(jobs, _look)
        running[0] = False
        await later
    assert started == ["next", "next"] and "no store" in caplog.text


async def test_no_job_acts_before_the_last_look_has_succeeded(monkeypatch):
    """#6721 V18: also a pass that asks by itself."""
    monkeypatch.setattr(old_version, "POLL_S", 0.005)
    running, looked, started = [True], asyncio.Event(), []
    old = OldVersion(lambda: ["old"], lambda _: running[0])
    later = old.start_jobs([lambda: started.append("job")], looked.wait)
    assert not old.may_act
    running[0] = False
    await asyncio.sleep(0.02)
    assert old.gone and not old.may_act and started == []
    looked.set()
    await later
    assert old.may_act and started == ["job"]


async def test_not_ready_before_the_first_look_has_succeeded(deck, monkeypatch):
    """#6721 V19: an update waits for the start to end, so the old version goes on serving."""
    from agentdeck import chat_facts

    monkeypatch.setattr(chat_facts, "RETRY_S", 0.001)
    look, fails = chat_facts.Follower.look, [1, 2, 3]
    ready = []

    async def failing(self):
        assert not ready and deck.started == {} or not fails
        if fails:
            fails.pop()
            raise OSError("disk I/O error")
        await look(self)

    monkeypatch.setattr(chat_facts.Follower, "look", failing)
    async with deck.app.router.lifespan_context(deck.app):
        ready.append(True)
        assert not fails
        await _until(lambda: deck.started == ALL_ONCE)


async def test_what_the_runtime_tells_of_makes_the_deck_look(deck, tmp_path, monkeypatch):
    """#6721 V20: a program of an older version saves without ringing."""
    from agentdeck import app as app_module
    from agentdeck import chat_facts, runtime_feed

    async def silent(_database):
        """No ring at all: the one at the start can come late on a slow machine."""
        await asyncio.Event().wait()
        yield

    monkeypatch.setattr(chat_facts, "rings", silent)
    monkeypatch.setattr(app_module, "UNRUNG_SAVES_LOOK_S", 60.0)
    state = deck.app.state.app_state
    async with deck.app.router.lifespan_context(deck.app):
        await asyncio.sleep(0.05)
        OlderDeck(tmp_path / "deck.db").record_session_token("secret", "codex:main:a")
        await asyncio.sleep(0.05)
        assert "secret" not in state.session_tokens
        runtime_feed.shared()._deliver([runtime_feed.RELATIONS])
        await _until(lambda: state.session_tokens.get("secret") == "codex:main:a")


@pytest.mark.parametrize("part", [ALONE, PAGES, BACKGROUND])
async def test_j11_each_job_has_one_home_in_a_pair(deck, monkeypatch, tmp_path, part):
    """#6911: what sends or starts something is the page program's, what notes and plans the
    background program's, and one program alone does both."""
    noted: Counter = Counter()
    for service in NOTING:
        monkeypatch.setattr(
            service, "start", lambda _self, name=service.__name__: noted.update([name])
        )

    async def assistant(self):
        noted[type(self).__name__] += 1

    async def prune(_db):
        noted["pruner"] += 1

    async def watch(_self, _bus):
        noted["move plans"] += 1

    monkeypatch.setattr(AssistantService, "start", assistant)
    monkeypatch.setattr(CopiedAssistant, "start", assistant)  # it has a start of its own
    monkeypatch.setattr(work_status_log, "prune_forever", prune)
    monkeypatch.setattr(MovePlanner, "watch", watch)
    app = create_app(deck.app.state.config, part, tmp_path / "pair")
    app.state.old_version = OldVersion(lambda: (), lambda name: False)
    notes = {service.__name__: 1 for service in NOTING} | {"AssistantService": 1, "pruner": 1}
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.02)
        assert deck.started == ({} if part == BACKGROUND else ALL_ONCE)
        if part == BACKGROUND:
            notes["move plans"] = 1
        # The page program's own assistant is what ends mutes (J8).
        assert noted == ({"CopiedAssistant": 1} if part == PAGES else notes)
