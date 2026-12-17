"""The Work router, the merge release and the backstop out of the web process (#4016)."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agentdeck import services_link, session_copy, work_release, work_services
from agentdeck.db import Db
from agentdeck.models import Capability, IssueRef, PullRequestRef, Session, SessionStatus
from agentdeck.state import AppState
from agentdeck.webhook_tailer import WebhookTailer
from agentdeck.work_router import (
    AgainBusy,
    AgainRefused,
    owner_of_issue,
    owner_of_pull,
    pulls_by_work,
    work_asking,
    work_busy,
    work_pulls,
)

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
SEVEN = IssueRef("eerovil/agentdeck", 7)
EIGHT = IssueRef("eerovil/agentdeck", 8)


# --- the web starts none of them (#3999's first guard) ----------------------------------


def test_the_web_starts_none_of_the_work_services(tmp_path, monkeypatch):
    """Outside the tests' stand-in the web builds and starts none of the three: it keeps
    stand-ins that send every act to the services socket (#4016, #4017)."""
    from fastapi.testclient import TestClient
    from test_web import _app_with_state

    from agentdeck.work_backstop import MissedStartBackstop
    from agentdeck.work_release import WorkReleaseService
    from agentdeck.work_router import WorkRouterService

    started = []
    for cls in (WorkRouterService, WorkReleaseService, MissedStartBackstop):
        monkeypatch.setattr(cls, "start", lambda self, *a, **k: started.append(type(self)))
    monkeypatch.setattr(services_link, "IN_PROCESS", False)
    built = []
    real_build = work_services.build
    monkeypatch.setattr(
        work_services, "build", lambda *a, **k: built.append(1) or real_build(*a, **k)
    )
    app = _app_with_state(tmp_path)
    with TestClient(app):
        pass

    assert isinstance(app.state.work_router, services_link.RouterLink)
    assert isinstance(app.state.work_release, services_link.ReleaseLink)
    assert built == [] and started == [] and app.state.work_services is None
    assert isinstance(app.state.session_copy, session_copy.SessionCopyFeed)


# --- the session copy (#4001) ---------------------------------------------------------------


def _session(key: str, *, minutes: int, **fields) -> Session:
    account, _, session_id = key.rpartition(":")
    return Session(
        key=key,
        account_key=account,
        session_id=session_id,
        status=SessionStatus.IDLE,
        last_activity=NOW - timedelta(minutes=minutes),
        **fields,
    )


@pytest.fixture
def web(tmp_path):
    db = Db(tmp_path / "control.db")
    state = AppState(db=db, budget_db=db)
    keys = ("claude_code:main:a", "claude_code:main:b", "codex:main:c")
    db.ensure_session_chats(keys)
    state.sessions = {
        "claude_code:main:a": _session("claude_code:main:a", minutes=5, cwd=tmp_path),
        "claude_code:main:b": _session(
            "claude_code:main:b",
            minutes=1,
            thinking=True,
            activity="Working",
            issue_url="https://github.com/eerovil/agentdeck/issues/8",
        ),
        "codex:main:c": _session(
            "codex:main:c", minutes=9, stalled=True, capabilities=frozenset({Capability.INTERACT})
        ),
    }
    state.set_issues("claude_code:main:a", (SEVEN,))
    state.set_issues("codex:main:c", (SEVEN, EIGHT))
    state.set_pull_requests("claude_code:main:a", (PullRequestRef("eerovil/agentdeck", 9),))
    state.set_pull_requests("claude_code:main:b", (PullRequestRef("EeroVil/AgentDeck", 10),))
    state.set_pull_requests(
        "codex:main:c",
        (PullRequestRef("eerovil/agentdeck", 11, "github_issue:eerovil/agentdeck#7"),),
    )
    try:
        yield state
    finally:
        db.close()


def _copied(web) -> AppState:
    feed = session_copy.SessionCopyFeed(web)
    copy = AppState(db=web.db, budget_db=web.db)
    changed, registrations = session_copy.apply(copy, feed.answer(None, None))
    assert changed == frozenset(web.sessions) and registrations
    return copy


def test_the_copy_answers_the_moved_code_as_the_live_chats_do(web):
    copy = _copied(web)

    assert pulls_by_work(copy) == pulls_by_work(web)
    assert pulls_by_work(web), "the fixture places pull requests"
    for number in (7, 8):
        work_id = f"github_issue:eerovil/agentdeck#{number}"
        assert work_pulls(copy, work_id) == work_pulls(web, work_id)
        assert work_busy(copy, work_id) == work_busy(web, work_id)
        assert work_asking(copy, work_id) == work_asking(web, work_id)
        assert owner_of_issue(copy, "eerovil/agentdeck", number) == owner_of_issue(
            web, "eerovil/agentdeck", number
        )
    for number in (9, 10, 11, 12):
        assert owner_of_pull(copy, "eerovil/agentdeck", number) == owner_of_pull(
            web, "eerovil/agentdeck", number
        )
    assert work_busy(web, "github_issue:eerovil/agentdeck#8"), "a thinking member holds it"
    # A question box open in the codex chat, a member of both Works (#5201).
    assert work_asking(web, "github_issue:eerovil/agentdeck#7")
    assert work_asking(copy, "github_issue:eerovil/agentdeck#8")


def test_a_question_the_reply_ends_on_also_asks_the_person():
    """#5201: the reply's own question waits on a person as a question box does."""
    assert not _session("claude_code:main:q", minutes=1).asks_the_person
    assert _session("claude_code:main:q", minutes=1, question="Which one?").asks_the_person


def test_a_field_the_copy_does_not_carry_is_an_error_not_a_default(web):
    copy = _copied(web).sessions["claude_code:main:a"]
    assert copy.cwd == web.sessions["claude_code:main:a"].cwd
    with pytest.raises(session_copy.CopyFieldError):
        getattr(copy, "title", None)  # a Session field: never quietly None
    assert getattr(copy, "provider_id", "") == "", "not a Session field: as on the real one"


def test_the_feed_sends_only_what_moved_and_starts_over_on_another_epoch(web):
    feed = session_copy.SessionCopyFeed(web)
    first = feed.answer(None, None)
    assert first["reset"] and len(first["sessions"]) == 3
    since = first["revision"]
    assert not feed.compare(), "nothing moved"

    web.sessions["claude_code:main:a"].thinking = True
    del web.sessions["codex:main:c"]
    assert feed.compare()
    moved = feed.answer(since, feed.epoch)
    assert [entry["key"] for entry in moved["sessions"]] == ["claude_code:main:a"]
    assert moved["removed"] == ["codex:main:c"] and not moved["registrations"]

    web.set_pull_requests("claude_code:main:a", (PullRequestRef("eerovil/agentdeck", 12),))
    assert feed.compare()
    assert feed.answer(moved["revision"], feed.epoch)["registrations"]
    assert feed.answer(moved["revision"], "another web worker")["reset"]


def test_registrations_are_sorted_again_only_once_one_moved(web, monkeypatch):
    sorts: list[int] = []
    real = session_copy.registrations_of
    monkeypatch.setattr(
        session_copy, "registrations_of", lambda state: (sorts.append(1), real(state))[1]
    )
    feed = session_copy.SessionCopyFeed(web)
    feed.answer(None, None)
    feed.compare()
    web.sessions["claude_code:main:a"].thinking = True
    feed.compare()
    assert len(sorts) == 1
    web.set_pull_requests("claude_code:main:a", (PullRequestRef("eerovil/agentdeck", 12),))
    assert feed.compare() and len(sorts) == 2
    # The same pull request registered for another Work is equal, and still a change.
    moved = (PullRequestRef("eerovil/agentdeck", 12, work_id="github_issue:eerovil/agentdeck#8"),)
    web.session_pull_requests["claude_code:main:a"] = moved
    assert feed.compare() and len(sorts) == 3
    web.set_issues("claude_code:main:a", (IssueRef("eerovil/agentdeck", 99),))
    assert feed.compare() and len(sorts) == 4


async def test_a_held_read_answers_once_a_chat_moves(web):
    feed = session_copy.SessionCopyFeed(web)
    first = feed.answer(None, None)
    held = asyncio.create_task(feed.wait(first["revision"], feed.epoch, 5.0))
    await asyncio.sleep(0)
    assert not held.done()
    web.sessions["codex:main:c"].stalled = False
    feed.compare()
    answer = await asyncio.wait_for(held, 1.0)
    assert [entry["key"] for entry in answer["sessions"]] == ["codex:main:c"]


# --- an act crosses the socket (#4003) -------------------------------------------------------


class _Services:
    def __init__(self) -> None:
        self.calls = []

    async def call(self, target, method, args, kwargs):
        self.calls.append((target, method, args, kwargs))
        if method == "ask_again" and args[2] == "held":
            raise AgainBusy("not started yet", hold={"held": "the cap", "retry_at": 5.0})
        if method == "ask_again":
            raise AgainRefused("a review of abc is already asked for")
        if method == "release_press":
            raise work_release.ReleaseOver("already released")
        return {"outcome": "asked"}


async def test_an_act_reaches_the_services_and_its_refusal_comes_back_by_name(tmp_path):
    from agentdeck.services_process import create_services_app

    app = create_services_app(work_services_config(tmp_path), watchdog=False)
    app.state.services = _Services()
    transport = services_link.SocketTransport(
        lambda: tmp_path / "unused.sock", transport=httpx.ASGITransport(app=app)
    )
    router = services_link.RouterLink(work_services_config(tmp_path), transport, _NoState())

    assert await router.pre_review_done("eerovil/agentdeck", 9) == {"outcome": "asked"}
    assert "check_request" in work_services.CALLS["router"]
    with pytest.raises(AgainRefused, match="already asked"):
        await router.ask_again("eerovil/agentdeck", 9, "the owner kept it")
    assert app.state.services.calls[1] == (
        "router",
        "ask_again",
        ["eerovil/agentdeck", 9, "the owner kept it"],
        {},
    )
    # #5532: a held start's reason crosses with its AgainBusy; a plain one carries none.
    with pytest.raises(AgainBusy) as busy:
        await router.ask_again("eerovil/agentdeck", 9, "held")
    assert busy.value.hold == {"held": "the cap", "retry_at": 5.0}
    assert str(busy.value) == "not started yet"
    assert AgainBusy("plain").hold is None
    # #4478: a timed-out review wait's verdict read-back crosses too.
    assert "recover_review" in work_services.CALLS["router"]
    assert await router.recover_review("eerovil/agentdeck", 9) == {"outcome": "asked"}
    recovered = app.state.services.calls[-1][:3]
    assert recovered == ("router", "recover_review", ["eerovil/agentdeck", 9])
    # A narrower refusal arrives as the one the web knows, never as a failed call (#5317).
    with pytest.raises(work_release.PressRefused, match="already released"):
        await transport.call("release", "release_press", ("w", [], {}), {})


async def test_a_call_waits_for_a_whole_chat_copy_and_says_restarting_without_one(
    tmp_path, monkeypatch
):
    """#4738: a ``pre-review-done`` sent two seconds after the services restarted was
    answered from an empty chat copy, as a pull request no Work's chat registered."""
    from agentdeck import services_process
    from agentdeck.services_process import SessionFollower, create_services_app

    monkeypatch.setattr(services_process, "COPY_WAIT_S", 0.05)
    app = create_services_app(work_services_config(tmp_path), watchdog=False)
    app.state.services = _Services()
    state = AppState()
    follower = SessionFollower(None, state, None, on_registered=lambda *ref: None)
    app.state.whole_copy = follower.whole
    transport = services_link.SocketTransport(
        lambda: tmp_path / "unused.sock", transport=httpx.ASGITransport(app=app)
    )
    router = services_link.RouterLink(work_services_config(tmp_path), transport, _NoState())

    with pytest.raises(services_link.ServicesUnavailable, match="restarting; try again"):
        await router.pre_review_done("eerovil/agentdeck", 9)
    assert app.state.services.calls == [], "nothing ran, so sending it again is safe"
    # A filing hold places no chat, so it never waits. Nor does a call the web sends without
    # waiting for its answer: refused, a filed issue's start would be dropped unsaid.
    await transport.call("services", "hold_filing", ["eerovil/agentdeck", "k", 5], {})
    link_later = services_link.Later(transport)
    for target, method in sorted(services_process.UNWAITED):
        link_later.send(target, method, "eerovil/agentdeck", 9)
    await link_later.flush()
    assert [call[1] for call in app.state.services.calls] == [
        "hold_filing",
        "star",
        "note_filed",
        "note_published",
        "note_registered",
    ]
    app.state.services.calls.clear()

    # The copy lands while a call waits: the call runs, as the retry on #4734 should have.
    monkeypatch.setattr(services_process, "COPY_WAIT_S", 5.0)
    waiting = asyncio.create_task(router.pre_review_done("eerovil/agentdeck", 9))
    await asyncio.sleep(0.01)
    assert not waiting.done()
    follower.apply({"scanned": True, "sessions": [], "removed": []})
    assert await waiting == {"outcome": "asked"}
    # A web that restarted refills the copy before it has scanned (#4458): not whole again.
    follower.apply({"reset": True, "sessions": [], "removed": []})
    assert not await follower.whole(0.01)
    # A first scan that never ends does not refuse every call for good.
    monkeypatch.setattr(work_services, "START_SCAN_WAIT_SECONDS", 0.0)
    assert await follower.whole(0.01)


def test_the_web_says_a_filed_issue_starts_only_when_it_is_this_decks(tmp_path):
    """#4455: `starting` came from the label alone; an issue filed to nobody, where another
    deck takes those, was said to start and never did."""

    sent: list = []
    router = services_link.RouterLink(
        work_services_config(tmp_path),
        services_link.SocketTransport(lambda: tmp_path / "x"),
        _NoState(),
        later=SimpleNamespace(send=lambda *args, **kwargs: sent.append((args, kwargs))),
    )
    router.starts_on = lambda repository, labels: "agent" if "agent" in labels else ""
    router.claims = lambda repository, assignee: assignee == "me"

    assert router.note_filed("o/r", 7, ["agent"]) is False
    assert router.note_filed("o/r", 8, ["agent"], assignee="them") is False
    assert router.note_filed("o/r", 9, ["bug"], assignee="me") is False
    assert sent == []
    assert router.note_filed("o/r", 10, ["agent"], assignee="Me") is True
    assert sent == [(("router", "note_filed", "o/r", 10, ["agent"]), {"assignee": "me"})]


async def test_an_act_with_the_service_down_says_it_is_restarting(tmp_path, monkeypatch):
    monkeypatch.setattr(services_link, "CONNECT_WAIT_S", 0.0)
    release = services_link.ReleaseLink(
        work_services_config(tmp_path),
        services_link.SocketTransport(lambda: tmp_path / "gone.sock"),
        _NoState(),
    )
    with pytest.raises(services_link.ServicesUnavailable, match="restarting"):
        await release.request_merge("github_issue:eerovil/agentdeck#7")


def test_the_web_reads_merge_from_the_pull_requests_the_page_shows(tmp_path):
    """#4172 review: the web's release reader cannot list a Work's pull requests (that port
    raises), so the Work page hands it the ones it shows, and Merge and its reason still read."""
    from dataclasses import replace

    from agentdeck.work_release import Policy

    release = services_link.ReleaseLink(
        work_services_config(tmp_path), services_link.SocketTransport(lambda: tmp_path / "x"),
        _NoState(),
    )
    reader = release._reader
    reader._enabled = True
    reader.ports = replace(
        reader.ports,
        switched=lambda repository: True,
        policy=lambda repository: Policy(auto_release_repos=frozenset({"o/robot"})),
    )
    with pytest.raises(RuntimeError):
        reader.ports.pulls("github_issue:o/issues#1")
    work = "github_issue:o/issues#1"
    robot, store = ("o/robot#2", "open", False), ("O/Store#3", "OPEN", False)
    assert release.approval(work, [robot]) == "", "robot alone merges on its own"
    assert release.approval(work, [robot, (store[0], "open", True)]) == "", "a draft holds nothing"
    assert release.approval(work, [robot, (store[0], "merged", False)]) == ""
    assert release.approval(work, [robot, store]) == "offered"
    assert release.approval(work, [robot, (store[0], "", False)]) == "offered", "unknown holds"
    assert release.approval(work) == "offered", "not told which: a press stays possible"
    assert release.approval_reason(work, [robot, store]) == (
        "robot merges on its own, but this Work also has a pull request in store, so all of"
        " them wait for your Merge."
    )
    assert release.approval_reason(work, [robot]) == release.approval_reason(work) == ""


async def test_only_the_listed_calls_run_and_a_router_call_reads_the_registrations_first():

    seen = []
    router = SimpleNamespace(note_registered=lambda *ref: seen.append(("registered", *ref)))
    services = work_services.WorkServices(
        router=router, release=None, backstop=None, hooks=None, state=None
    )
    services.before_router_call = lambda: seen.append("reloaded")
    with pytest.raises(LookupError):
        await services.call("release", "merge", [], {})
    with pytest.raises(LookupError):
        await services.call("router", "_start", [], {})
    # A pull request registered a moment ago is known to the call it caused (#4016).
    await services.call("router", "note_registered", ["eerovil/agentdeck", 9], {})
    assert seen == ["reloaded", ("registered", "eerovil/agentdeck", 9)]
    # An epic's Release registers its pull requests in the web, then has the release read
    # them: those calls read the registrations first too (#5261, review r-742aa65daeb0).
    services.release = SimpleNamespace(
        release_press=lambda *a: seen.append("press"),
        prepare_release=lambda *a: seen.append("prepare"),
        request_merge=lambda *a, **k: seen.append("merge"),
        evaluate=lambda *a: seen.append("evaluate"),
    )
    seen.clear()
    await services.call("release", "release_press", ["w", [], {}], {})
    await services.call("release", "prepare_release", ["w", [], {}], {})
    await services.call("release", "request_merge", ["w"], {"only": ["a#1"]})
    await services.call("release", "evaluate", ["w"], {})
    assert seen == [
        *("reloaded", "press", "reloaded", "prepare", "reloaded", "merge", "evaluate")
    ]
    # The web's note of a deployed Work is a listed call too (#4384).
    assert "note_deployed" in work_services.CALLS["router"]


class _NoState:
    def review_events(self, pull):
        return []


def work_services_config(tmp_path: Path):
    from agentdeck.config import AppConfig, HistoryConfig, PollerConfig

    return AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "budgets.db")),
        poller=PollerConfig(root=str(tmp_path / "poller")),
    )


# --- one reader per consumer name (#4002) ------------------------------------------------------


async def test_a_second_reader_of_a_consumer_waits_for_the_first(tmp_path, monkeypatch):
    monkeypatch.setattr("agentdeck.webhook_tailer.LOCK_POLL_S", 0.01)
    first = WebhookTailer(tmp_path / "streams", consumer="work-router")
    second = WebhookTailer(tmp_path / "streams", consumer="work-router")
    stop = asyncio.Event()
    async with first.held() as holding:
        assert holding
        waiting = asyncio.create_task(_hold(second, stop))
        await asyncio.sleep(0.05)
        assert not waiting.done(), "the first still reads"
    assert await asyncio.wait_for(waiting, 1.0) is True
    stop.set()
    async with second.held(stop) as holding:
        assert holding, "let go again once the block ended"


async def _hold(tailer, stop) -> bool:
    async with tailer.held(stop) as holding:
        return holding


# --- a deck-wide walk once per event (#3999's second guard) --------------------------------


def _hooks(tmp_path) -> work_services.Hooks:
    from agentdeck.wake_on import WakeOnRegistry

    async def nothing(*_args, **_kwargs):
        return None

    return work_services.Hooks(
        start_work=nothing,
        review_chat=nothing,
        # The reviewer's own ports, for one built at start (#4458).
        reviewer=lambda: {"start": nothing, "alive": lambda token: None, "checkout_of": list},
        interrupt=nothing,
        load_work=nothing,
        schedule=lambda message: message,
        exists=lambda message_id: True,
        board_row=lambda number: None,
        runtime_http=lambda: None,
        scanned=nothing,
        wake_registry=WakeOnRegistry(tmp_path / "wake-on.json"),
        register_pull=nothing,
    )


class _Issues:
    def cached(self):
        return None

    def cached_issues(self, refs):
        return {}

    def cached_pulls(self, refs):
        return {}


async def test_one_commit_status_walks_the_deck_once_however_many_works(web, tmp_path):
    """The release's walks over every registered pull request froze the web for up to 88 s
    (#3993, #4016): one commit status, and the start's look at every reviewed Work, each walk
    the registrations once, through the real router and release over the real chats."""
    from test_work_router import SHA, deliver

    from agentdeck import work_counter
    from agentdeck.config import GitHubWebhookConfig

    config = work_services_config(tmp_path)
    config.github_webhook = GitHubWebhookConfig(state_dir=str(tmp_path / "hooks" / "streams"))
    services = work_services.build(
        config, state=web, db=web.db, issues=_Issues(), hooks=_hooks(tmp_path)
    )
    services.release.ports.switched = lambda repository: True
    services.router._switched = lambda repository: True
    for number in (7, 8, 12, 13):
        services.release.store.put(f"github_issue:eerovil/agentdeck#{number}", {"seen": 1})
    deliver(config.github_webhook.path, event="status", delivery="d-1", sha=SHA, state="success")
    batch = WebhookTailer(config.github_webhook.path, consumer="count").read()

    with work_counter.counting() as spent:
        await services.router.apply(batch)
    assert spent[work_counter.PULL_WALK] == 1

    with work_counter.counting() as spent:
        await services.release.look_at_reviewed()
    assert spent[work_counter.PULL_WALK] == 1


async def test_a_works_ready_pull_request_in_an_undeclared_repository_is_the_decks(web, tmp_path):
    """#5315: the backstop's candidates and the real registrations, placed by the router."""
    lib = "eerovil/lib"
    web.set_pull_requests(
        "codex:main:c",
        (
            PullRequestRef("eerovil/agentdeck", 11, "github_issue:eerovil/agentdeck#7"),
            PullRequestRef("Eerovil/Lib", 3, "github_issue:eerovil/agentdeck#7"),
        ),
    )
    issues = _Issues()
    issues.cached_pulls = lambda refs: {
        ref: {"state": "OPEN", "headRefOid": "a" * 40, "isDraft": ref[1] == 11} for ref in refs
    }
    router = work_services.build(
        work_services_config(tmp_path), state=web, db=web.db, issues=issues, hooks=_hooks(tmp_path)
    ).router
    router._switched = lambda repository: repository == "eerovil/agentdeck"
    assert (lib, 3, "a" * 40) in router._ready_pulls()
    assert router.runs_pull(lib, 3) and not router.runs_pull(lib, 4)


@pytest.mark.parametrize("one_batch", [False, True])
async def test_a_pull_request_reopened_after_its_issue_counts_again(
    web, tmp_path, monkeypatch, one_batch
):
    """#5300: an issue is reopened, then its pull request. The round files the pull request,
    still closed in the cache; GitHub then says it is open, and the release looks at it."""
    from test_work_router import deliver

    from agentdeck import work_published
    from agentdeck.config import GitHubWebhookConfig

    work, pull = "github_issue:eerovil/agentdeck#7", "eerovil/agentdeck#11"
    states, evaluated = {pull: "CLOSED"}, []

    async def live(ref):
        return states[ref]

    issues = _Issues()
    issues.cached_pulls = lambda refs: {("eerovil/agentdeck", 11): {"state": "CLOSED"}}
    monkeypatch.setattr(work_published, "gh_pull_state", live)
    config = work_services_config(tmp_path)
    config.github_webhook = GitHubWebhookConfig(state_dir=str(tmp_path / "hooks" / "streams"))

    async def evaluate(self, work_id, **kwargs):
        evaluated.append((work_id, pull in self.ports.pulls(work_id)))

    monkeypatch.setattr(work_services.work_release.WorkReleaseService, "evaluate", evaluate)
    services = work_services.build(
        config, state=web, db=web.db, issues=issues, hooks=_hooks(tmp_path)
    )
    router = services.router
    router._switched = lambda repository: True
    tailer = WebhookTailer(config.github_webhook.path, consumer="rounds")
    person = {"login": "someone", "type": "User"}
    work_published.configure(router.pending)
    try:
        deliver(config.github_webhook.path, event="issues", delivery="d-1", action="reopened",
                sender=person, issue={"number": 7, "state": "open", "labels": []})
        if not one_batch:
            await router.apply(tailer.read())
            tailer.commit()
            assert pull in web.db.load_work_rounds()[work].earlier
        states[pull] = "OPEN"
        deliver(config.github_webhook.path, event="pull_request", delivery="d-2",
                action="reopened", sender=person,
                pull_request={"number": 11, "state": "open", "merged": False})
        await router.apply(tailer.read())
        evaluated.clear()
        router.pending.hurry(["reopened-pull:"], 0.0)  # a filed one waits 10 s
        await router.retry_pending()
        await router._published_task
    finally:
        work_published.configure(None)
    assert web.db.load_work_rounds()[work].earlier == frozenset()
    assert (work, True) in evaluated
    assert f"reopened-pull:{pull}" not in router.pending.entries


async def test_what_is_stored_of_a_part_is_read_past_its_chat_and_its_rounds(web, tmp_path):
    """#5304: no chat of the part is in the deck's view; an unread database is no answer."""
    from agentdeck.models import PullRequestRef

    work, pull = "github_issue:eerovil/agentdeck#70", "eerovil/agentdeck#71"
    # Only the database has them: the web's own copy can be behind.
    refs = (
        PullRequestRef("Eerovil/AgentDeck", 71, work_id=work),
        PullRequestRef("eerovil/agentdeck", 72),
    )
    for ref in refs:
        web.db.record_session_pull_request("claude_code:gone", ref)
    assert "claude_code:gone" not in web.session_pull_requests
    config = work_services_config(tmp_path)
    services = work_services.build(
        config, state=web, db=web.db, issues=_Issues(), hooks=_hooks(tmp_path)
    )
    ports = services.release.ports
    assert ports.pulls(work) == ()
    assert ports.stored_part(work) == ({pull}, frozenset(), 0.0)
    # An answer that ends no round moves nothing; one that ends it may have been followed by one.
    web.db.set_work_live_check(work, "not_live", "", "k")
    assert ports.stored_part(work).since == 0.0
    checked = web.db.set_work_live_check(work, "verified", "", "k").checked_at
    assert ports.stored_part(work).since == checked.timestamp()
    web.db.start_work_round(work, [pull], "reopened")
    stored = ports.stored_part(work)
    assert stored.earlier == {pull} and stored.since > checked.timestamp()
    web.db._conn.execute("UPDATE work_rounds SET started_at = 'x'")
    web.db._conn.commit()
    with pytest.raises(ValueError):
        ports.stored_part(work)
    web.db._conn.execute("DELETE FROM work_rounds")
    web.db._conn.commit()
    assert ports.stored_part(work).pulls == {pull}
    web.db._conn.execute("DROP TABLE session_pull_requests")
    web.db._conn.commit()
    with pytest.raises(sqlite3.Error):
        ports.stored_part(work)


@pytest.mark.parametrize(
    ("reviewer", "allowed"),
    [("chatgpt", False), ("claude", False), ("codex", False), ("chatgpt", True)],
)
async def test_a_deck_with_no_pool_opens_no_review_chat_by_itself(
    web, tmp_path, monkeypatch, reviewer, allowed
):
    """#5601: the default reviewer, or one whose pool setting is missing, opens no chat for a
    ready head until the deck says chats are allowed; the router keeps the reason it gives."""
    opened = []

    async def review_chat(pull, work, **kwargs):
        opened.append(pull)

    monkeypatch.setattr(work_services, "work_reviewer", lambda config: config.review.reviewer)
    config = work_services_config(tmp_path)
    config.services.enabled = True
    config.review.reviewer = reviewer
    config.review.chat_reviews = allowed
    config.review.ledger_file = str(tmp_path / "agent-reviews.json")
    hooks = _hooks(tmp_path)
    hooks.review_chat = review_chat
    services = work_services.build(config, state=web, db=web.db, issues=_Issues(), hooks=hooks)
    start = services.router._start_review
    if allowed:
        await start("o/r#7", "github_issue:o/r#3")
    else:
        with pytest.raises(work_services.review_refs.ReviewError, match="chat_reviews = true"):
            await start("o/r#7", "github_issue:o/r#3")
    assert opened == (["o/r#7"] if allowed else [])


async def test_the_design_review_takes_the_code_reviewers_places(web, tmp_path, monkeypatch):
    """#4332 review: the design reviewer is the code reviewer, or, when ChatGPT reviews code,
    one Claude reviewer on the same ledger and cap. #4458: made at start, told what stopped,
    and swept on a tick once the chats are copied, a failed sweep tried again."""
    made = []

    class Reviewer:
        def __init__(self, **kwargs):
            made.append(kwargs)
            self.kind = kwargs["kind"]
            self.sweeps = 0

        async def start_design(self, issue, url, *, checkout="", earlier=""):
            return (self.kind, issue, checkout)

        async def sweep_now(self):
            self.sweeps += 1
            if self.sweeps == 1:
                raise OSError("the ledger is unreadable")
            return [{"token": "running"}]

    monkeypatch.setattr(work_services.agent_review, "AgentReviewer", Reviewer)
    for kind in ("claude", "chatgpt"):
        made.clear()
        config = work_services_config(tmp_path)
        config.services.enabled = True
        monkeypatch.setattr(work_services, "work_reviewer", lambda config, kind=kind: kind)
        services = work_services.build(
            config, state=web, db=web.db, issues=_Issues(), hooks=_hooks(tmp_path)
        )
        assert len(made) == 1 and made[0]["ledger"] == config.review.ledger_path
        assert made[0]["max_reviewers"] == config.review.max_reviewers
        assert made[0]["kind"] == "claude"
        assert made[0]["on_stopped"] is not None and services.reviewer is not None
        start = services.router._design._start
        assert await start("o/r#7", "u", checkout="/c") == ("claude", "o/r#7", "/c")
        await start("o/r#7", "u")
        assert len(made) == 1

    monkeypatch.setattr(work_services, "REVIEWER_SWEEP_S", 0)
    copied = asyncio.Event()

    async def scanned():
        await copied.wait()

    services.hooks.scanned = scanned
    retold = []

    async def retell(running):
        retold.append(running)

    services.design_dropped.retell = retell
    told = []

    async def notices():
        told.append(services.reviewer.sweeps)
        raise OSError("no chat")

    async def recover():
        pass

    services.recovery = SimpleNamespace(tick=recover, notices=notices)
    task = asyncio.create_task(services._sweep_reviewers())
    for _ in range(3):
        await asyncio.sleep(0)
    assert services.reviewer.sweeps == 0, "no sweep before the chats are copied"
    copied.set()
    for _ in range(6):
        await asyncio.sleep(0)
    assert services.reviewer.sweeps >= 2, "a failed sweep stops no tick"
    assert retold and retold[0] == [{"token": "running"}], "unheard notices tried again"
    assert told[:2] == [1, 2], "the owner's notices go out after a failed sweep too (#5624)"
    task.cancel()

    monkeypatch.setattr(work_services, "work_reviewer", lambda config: "off")
    services = work_services.build(
        config, state=web, db=web.db, issues=_Issues(), hooks=_hooks(tmp_path)
    )
    assert services.reviewer is None
    assert (await services.router.design_review("o/r#7"))["status"] == 409
    monkeypatch.setattr(work_services, "work_reviewer", lambda config: "claude")
    config.services.enabled = False
    services = work_services.build(
        config, state=web, db=web.db, issues=_Issues(), hooks=_hooks(tmp_path)
    )
    assert services.reviewer is None, "no tick where the services do not run"


# --- the services process reads the web's copy through the internal route (#4013) -------


def test_the_services_call_their_own_decks_web_whatever_agentdeck_url_says(monkeypatch):
    """The user's service manager sets ``AGENTDECK_URL`` to the live deck for every unit: the
    staging twin once called the live web with it (#4016)."""
    from agentdeck.config import AppConfig, ServerConfig
    from agentdeck.services_process import web_base_url

    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:8756")
    assert web_base_url(AppConfig(server=ServerConfig(port=8757))) == "http://127.0.0.1:8757"
    assert web_base_url(AppConfig(server=ServerConfig(bind="::1", port=1))) == "http://[::1]:1"


async def test_the_services_follow_the_webs_chats_with_the_caller_key_only(tmp_path, monkeypatch):
    from test_web import _app_with_state

    from agentdeck.services_process import (
        SessionFollower,
        WebCalls,
        caller_key_path,
        write_caller_key,
    )

    monkeypatch.setattr(services_link, "IN_PROCESS", False)
    app = _app_with_state(tmp_path)
    web = app.state.app_state
    web.sessions = {"claude_code:test:a": _session("claude_code:test:a", minutes=2, thinking=True)}
    key = write_caller_key(caller_key_path(app.state.config))
    transport = httpx.ASGITransport(app=app)

    stranger = WebCalls("http://deck", "not the key", transport=transport)
    with pytest.raises(httpx.HTTPStatusError):
        await stranger.get("sessions", {}, timeout=5.0)
    calls = WebCalls("http://deck", key, transport=transport)
    copy = AppState(db=web.db, budget_db=web.db)
    follower = SessionFollower(calls, copy, web.db, on_registered=lambda *ref: None)
    follower.apply(await calls.get("sessions", {}, timeout=5.0))

    assert list(copy.sessions) == ["claude_code:test:a"]
    assert copy.sessions["claude_code:test:a"].thinking is True
    assert follower.copied.is_set(), "a web whose collector never started has scanned"
    # A let-go Work's chats the web just loaded are waited for before the news is routed.
    assert await follower.holds(("claude_code:test:a",), 0.01)
    assert not await follower.holds(("claude_code:test:gone",), 0.01)
    await stranger.aclose()
    await calls.aclose()


async def test_ship_nows_new_pull_request_is_registered_by_the_web_not_the_copy(
    tmp_path, monkeypatch
):
    """The services' copy of a chat cannot be republished (#4212: Ship now's split stopped at
    ``CopyFieldError``), so the web registers the opened pull request with the same Work."""
    from test_web import _app_with_state

    from agentdeck.services_process import (
        SessionFollower,
        WebCalls,
        caller_key_path,
        remote_hooks,
        write_caller_key,
    )
    from agentdeck.work_services import register_split

    monkeypatch.setattr(services_link, "IN_PROCESS", False)
    app = _app_with_state(tmp_path)
    web = app.state.app_state
    leg = "claude_code:test:a"
    web.db.ensure_session_chats((leg,))
    web.sessions = {leg: _session(leg, minutes=2)}
    work = "github_issue:eerovil/agentdeck#7"
    web.set_pull_requests(
        leg,
        (
            PullRequestRef("eerovil/agentdeck", 9, work_id=work),
            PullRequestRef("eerovil/agentdeck", 4, work_id=work),
        ),
    )
    key = write_caller_key(caller_key_path(app.state.config))
    calls = WebCalls("http://deck", key, transport=httpx.ASGITransport(app=app))
    copy = AppState(db=web.db, budget_db=web.db)
    SessionFollower(calls, copy, web.db, on_registered=lambda *ref: None).apply(
        await calls.get("sessions", {}, timeout=5.0)
    )
    with pytest.raises(session_copy.CopyFieldError):
        copy.add_pull_request(leg, PullRequestRef("eerovil/agentdeck", 30))  # the old path

    async def nothing(*_args, **_kwargs):
        return None

    hooks = remote_hooks(
        app.state.config,
        web=calls,
        state=copy,
        db=web.db,
        feed=None,
        scanned=nothing,
        runtime_http=lambda: None,
        wake_registry=None,
        copied=nothing,
    )

    # The store refuses the write once (SQLite busy): no registration is answered, and the
    # chat's other registrations stay stored, so a web restart still has them; the next
    # press stores it.
    def stored():
        return {
            (key, ref.number, ref.work_id)
            for key, refs in web.db.load_session_pull_requests().items()
            for ref in refs
        }

    def refuse(number: int | None) -> None:
        """SQLite rejects inserting ``number`` (``None``: lets it again), mid-transaction."""
        with web.db._lock, web.db._conn:
            web.db._conn.execute("DROP TRIGGER IF EXISTS refuse_pull")
            if number is not None:
                web.db._conn.execute(
                    "CREATE TRIGGER refuse_pull BEFORE INSERT ON session_pull_requests"
                    f" WHEN NEW.number = {number} BEGIN SELECT RAISE(ABORT, 'busy'); END"
                )

    before = stored()
    assert {(leg, 9, work), (leg, 4, work)} <= before
    refuse(20)
    assert not await register_split(copy, hooks.register_pull, "EerOvil/AgentDeck", 9, 20)
    assert stored() == before, "nothing deleted"
    assert 20 not in {ref.number for ref in web.pull_requests_for(leg)}
    restarted = AppState(db=web.db, budget_db=web.db)
    restarted.session_pull_requests = web.db.load_session_pull_requests()
    assert {9, 4} <= {ref.number for ref in restarted.pull_requests_for(leg)}
    refuse(None)
    assert await register_split(copy, hooks.register_pull, "EerOvil/AgentDeck", 9, 20)
    assert stored() == before | {(leg, 20, work)}, "stored with its Work"
    assert [(ref.number, ref.work_id) for ref in web.pull_requests_for(leg)][-1] == (20, work)
    assert web.sessions[leg].pull_requests[-1].number == 20, "the web's chat shows it"
    assert (("eerovil/agentdeck", 20)) in {
        ref.identity for refs in copy.session_pull_requests.values() for ref in refs
    }, "the copy reads it at once"
    assert not await register_split(copy, hooks.register_pull, "eerovil/agentdeck", 8, 21)
    # Already registered with no Work (an earlier press, or the chat itself): the same one
    # statement sets the Work on it, never a second row.
    web.set_pull_requests(
        leg, (*web.pull_requests_for(leg), PullRequestRef("eerovil/agentdeck", 21))
    )
    assert (leg, 21, "") in stored()
    assert await register_split(copy, hooks.register_pull, "eerovil/agentdeck", 9, 21)
    assert (leg, 21, work) in stored() and (leg, 21, "") not in stored()
    assert (21, work) in {(ref.number, ref.work_id) for ref in web.pull_requests_for(leg)}

    # A chat that moved to a new leg: its older leg still registers the new number, for
    # another Work or none. The one transaction leaves it on the working leg alone, for the
    # original's Work, so the web, the copy and a restarted web all place it there.
    old, new = "claude_code:test:o", "claude_code:test:n"
    other = "github_issue:eerovil/agentdeck#8"
    web.db.ensure_session_chats((old,))
    for key, minutes in ((old, 40), (new, 1)):
        web.update_session(_session(key, minutes=minutes))
    for key in web.db.append_chat_leg(old, new).legs:
        web.update_session(web.sessions[key])
    assert web.chat_session_keys(new) == (old, new) and web.chat_current_session_key(old) == new
    web.set_issues(new, (EIGHT,))
    web.set_pull_requests(new, (PullRequestRef("eerovil/agentdeck", 12, work_id=other),))
    # Rows the older leg wrote before the chat moved on, as a restarted web reads them.
    web.db.record_session_pull_request(old, PullRequestRef("eerovil/agentdeck", 22, work))
    web.db.record_session_pull_request(old, PullRequestRef("eerovil/agentdeck", 23))
    web.session_pull_requests = web.db.load_session_pull_requests()
    assert {(old, 22, work), (old, 23, ""), (new, 12, other)} <= stored()
    app.state.session_copy.compare()  # what the web announces on its bus
    SessionFollower(calls, copy, web.db, on_registered=lambda *ref: None).apply(
        await calls.get("sessions", {}, timeout=5.0)
    )
    # The insert fails after the older leg's row was deleted in the same transaction: the
    # whole change rolls back, so the older leg still holds it, after a restart too.
    refuse(22)
    with_old = stored()
    assert not await register_split(copy, hooks.register_pull, "eerovil/agentdeck", 12, 22)
    assert stored() == with_old and (old, 22, work) in with_old
    assert (old, 22, work) in {
        (key, ref.number, ref.work_id)
        for key, refs in AppState(db=web.db, budget_db=web.db).session_pull_requests.items()
        for ref in refs
    }
    refuse(None)
    for number in (22, 23):
        assert await register_split(copy, hooks.register_pull, "eerovil/agentdeck", 12, number)
        assert {row for row in stored() if row[1] == number} == {(new, number, other)}
        restarted = AppState(db=web.db, budget_db=web.db)  # reads what was stored
        for session in web.sessions.values():
            restarted.update_session(session)
        for state in (web, copy, restarted):
            assert [
                (key, ref.work_id)
                for key, refs in state.session_pull_requests.items()
                for ref in refs
                if ref.number == number
            ] == [(new, other)]
            assert owner_of_pull(state, "eerovil/agentdeck", number) == owner_of_pull(
                web, "eerovil/agentdeck", 12
            )
    assert owner_of_pull(web, "eerovil/agentdeck", 12) is not None
    # Asked from the older leg, and with no Work named: the chat's own Work stays.
    assert await hooks.register_pull(old, PullRequestRef("eerovil/agentdeck", 22))
    assert {row for row in stored() if row[1] == 22} == {(new, 22, other)}
    await calls.aclose()


def test_a_services_change_or_reconnect_is_republished_on_the_webs_bus():
    """The web's follower turns the services' kinds into its own topics; a reconnect names
    every kind, which is the catch-up after the services process restarted (#4003)."""

    from agentdeck.events import EventBus
    from agentdeck.state import REVIEWS_TOPIC
    from agentdeck.web.work_view import WORK_INPUTS_TOPIC

    bus = EventBus()
    woken, reread = [], []
    follower = services_link.ServicesFollower(
        lambda: Path("/nonexistent"),
        state=SimpleNamespace(bus=bus),
        scheduled_messages=SimpleNamespace(note_stored=lambda: woken.append(1)),
        wake_on=SimpleNamespace(registry=SimpleNamespace(all=lambda: reread.append(1))),
    )
    follower.moved(frozenset({services_link.SCHEDULED}))
    assert woken == [1] and reread == [] and bus.revision(WORK_INPUTS_TOPIC) == (0,)
    follower.moved(services_link.KINDS)
    assert woken == [1, 1] and reread == [1]
    assert bus.revision(WORK_INPUTS_TOPIC, REVIEWS_TOPIC) == (1, 1)


def test_a_reviewer_reads_alive_from_its_chat_and_a_web_restart_never_reads_stopped(tmp_path):
    """#4458: the copy carries ``shown_thinking`` only when the web is built to, so a design
    reviewer read as stopped once ChatGPT reviewed code; and a copy refilled before a fresh
    web's first scan lacks running chats, which must not read as stopped either."""
    from agentdeck.config import AppConfig
    from agentdeck.services_process import SessionFollower, remote_hooks

    db = Db(tmp_path / "control.db")
    web = AppState(db=db, budget_db=db)
    key = "claude_code:test:reviewer"
    web.sessions = {key: _session(key, minutes=1, thinking=True)}
    web.bind_session_token("tok", key)
    copy = AppState(db=db, budget_db=db)
    follower = SessionFollower(None, copy, db, on_registered=lambda *ref: None)

    async def nothing(*_args, **_kwargs):
        return None

    alive = remote_hooks(
        AppConfig(),
        web=None,
        state=copy,
        db=db,
        feed=None,
        scanned=nothing,
        runtime_http=lambda: None,
        wake_registry=None,
        copied=nothing,
        complete=lambda: follower.complete,
    ).reviewer()["alive"]

    # A web that sends no ``shown_thinking``: the chat's own ``thinking`` answers.
    follower.apply(session_copy.SessionCopyFeed(web, shown=False).answer(None, None))
    assert copy.sessions[key].shown_thinking is None and follower.complete
    assert alive("tok") is True
    web.sessions = {key: _session(key, minutes=1, thinking=False)}
    follower.apply(session_copy.SessionCopyFeed(web, shown=False).answer(None, None))
    assert alive("tok") is False

    # The web restarts: its first answer is a reset from a web that has not scanned yet.
    web.sessions = {}
    scanned = [False]
    feed = session_copy.SessionCopyFeed(web, scanned=lambda: scanned[0])
    follower.apply(feed.answer(None, None))
    assert key not in copy.sessions and not follower.complete
    assert alive("tok") is True, "missing from a partial copy is not stopped"
    scanned[0] = True
    follower.apply(feed.answer(feed.revision, feed.epoch))
    assert follower.complete and alive("tok") is None, "missing from a whole copy: unknown"


def test_the_web_reads_the_routers_handed_over_works(tmp_path):
    """#4450: the Works' status runs in the web, whose router is a ``RouterLink``; it reads the
    file the router in the services process writes, or a handed-over Work ends as a bug."""
    from agentdeck.work_router import HANDED_OVER, KeyFile, handed_over_path

    config = work_services_config(tmp_path)
    link = services_link.RouterLink(config, None, _NoState())
    key = f"{HANDED_OVER}github_issue:eerovil/agentdeck#9"
    assert key not in link.handed_over
    KeyFile(handed_over_path(config.github_webhook.path)).add(key)
    assert key in link.handed_over


async def test_a_services_process_out_of_reach_shows_in_the_top_bar_and_healthz(tmp_path):
    """A deck whose services socket never answers (a Mac with no services job, #4454) says so
    after a minute, in the top bar and in /healthz; a short restart shows nothing, and the
    pill goes once the feed answers, even with a 404. Each change republishes the top-bar
    fragment. A deck with the services switched off says nothing."""

    from fastapi.templating import Jinja2Templates

    from agentdeck import runtime_feed
    from agentdeck.web.render import render_deployment_status
    from agentdeck.web.routes_pages import _services_health

    now = [1000.0]
    published = []
    follower = services_link.ServicesFollower(
        lambda: tmp_path / "services.sock",
        state=SimpleNamespace(deployment_changed=lambda: published.append(1)),
        scheduled_messages=None,
        wake_on=None,
        clock=lambda: now[0],
    )
    templates = Jinja2Templates(
        directory=str(Path(services_link.__file__).parent / "web" / "templates")
    )
    templates.env.globals.update(
        deployment_status=lambda: SimpleNamespace(available=False),
        github_suspensions=lambda: [],
        services_unreachable=follower.unreachable,
    )
    app_state = SimpleNamespace(services_follower=follower)
    request = SimpleNamespace(app=SimpleNamespace(state=app_state))

    follower.start()  # the real wiring: the feed's mode listener and the one-minute timer
    timer = follower._timer
    assert timer is not None and timer.when() - asyncio.get_running_loop().time() > 60
    now[0] += 59
    assert follower.unreachable() is None
    assert "services down" not in render_deployment_status(templates)
    now[0] += 2 * 60 + 1
    timer._run()  # the timer falling due, without the minute's wait
    bar = " ".join(render_deployment_status(templates).split())
    assert "services down" in bar and f"at {tmp_path / 'services.sock'} for 3 min" in bar
    assert "agentdeck-launchd" in bar
    assert _services_health(request) == {
        "state": "unreachable",
        "minutes": 3,
        "socket": str(tmp_path / "services.sock"),
    }
    assert published == [1]

    follower.feed._set_mode(runtime_feed.LEGACY)  # a 404 on /changes: it answered
    assert "services down" not in render_deployment_status(templates)
    assert _services_health(request) == {"state": "ok"} and published == [1, 1]
    assert follower._timer is None
    # Lost again: the minute starts over.
    follower.feed._set_mode(runtime_feed.DOWN)
    now[0] += 30
    follower._publish_if_moved()
    assert follower.unreachable() is None and published == [1, 1]
    now[0] += 31
    follower.enabled = False  # `[services] enabled = false`: nothing is expected there
    assert follower.unreachable() is None and _services_health(request) == {"state": "off"}
    follower.stop()
    assert follower._timer is None
    app_state.services_follower = None
    assert _services_health(request) == {"state": "in_web"}


def test_a_second_services_process_sees_the_first_and_a_stale_socket_is_not_one():
    """`agentdeck services` refuses to start beside one already serving its socket (#4454: a
    hand-run one beside the new launchd job); a socket file nobody listens on is taken. Two
    starting together are decided by a lock held for the process's life, never by the probe
    alone, and the lock goes with its holder."""
    import os
    import socket as sockets
    import subprocess
    import sys
    import tempfile

    from agentdeck.services_process import _answering, _hold_lock

    with tempfile.TemporaryDirectory() as folder:
        sock = Path(folder) / "s.sock"
        held = _hold_lock(sock)
        assert held is not None and _hold_lock(sock) is None  # the second start loses
        # Another process too, not only another descriptor of this one.
        take = "import fcntl, os, sys; fcntl.flock(os.open(sys.argv[1], os.O_RDWR), 6)"
        other = subprocess.run([sys.executable, "-c", take, f"{sock}.lock"], capture_output=True)
        assert other.returncode != 0 and b"BlockingIOError" in other.stderr
        os.close(held)  # what the holder's exit does
        again = _hold_lock(sock)
        assert again is not None
        os.close(again)

    with tempfile.TemporaryDirectory() as folder:  # short: a Unix socket path is capped
        path = Path(folder) / "s.sock"
        assert not _answering(path)
        server = sockets.socket(sockets.AF_UNIX, sockets.SOCK_STREAM)
        server.bind(str(path))
        server.listen(1)
        assert _answering(path)
        server.close()
        assert path.exists() and not _answering(path)


async def test_astra_crosses_the_web_once_and_rechecks_at_launch(tmp_path, monkeypatch):

    from fastapi import FastAPI

    from agentdeck.config import AccountConfig
    from agentdeck.services_process import (
        WebCalls,
        WebNoAnswer,
        WebUnreachable,
        caller_key_path,
        remote_hooks,
        write_caller_key,
    )
    from agentdeck.web.routes_services import router

    monkeypatch.setattr(services_link, "IN_PROCESS", False)
    account = AccountConfig(provider="codex", label="test", config_dir=str(tmp_path))
    app = FastAPI()
    app.include_router(router)
    config = app.state.config = work_services_config(tmp_path)
    config.accounts = [account]
    app.state.accounts = config.build_accounts()
    app.state.control_db = Db(tmp_path / "control.db")
    app.state.app_state = AppState(db=app.state.control_db, budget_db=app.state.control_db)
    app.state.injector = SimpleNamespace(start_new=None)
    key = write_caller_key(caller_key_path(config))
    calls = WebCalls("http://deck", key, transport=httpx.ASGITransport(app=app))
    choice = dict(
        account="codex:test", repository="owner/repo", model="gpt-6.3-astra", effort="low"
    )
    eligible = choice
    monkeypatch.setattr(work_services, "work_reviewer", lambda _: "chatgpt")
    monkeypatch.setattr(work_services.agent_review, "astra_choice", lambda *_: eligible)
    from agentdeck import review_fallback

    monkeypatch.setattr(review_fallback, "active", lambda _: False)
    starts = []

    async def launch(account, provider, cwd, text, **kwargs):
        starts.append((account.key, kwargs))
        return SimpleNamespace(accepted=True, reason="")

    monkeypatch.setattr(app.state.injector, "start_new", launch)
    hooks = remote_hooks(
        config,
        web=calls,
        state=app.state.app_state,
        db=app.state.control_db,
        feed=None,
        scanned=None,
        runtime_http=None,
        wake_registry=None,
        copied=None,
    ).reviewer()
    start = hooks["start"]
    for _ in range(2):
        assert (await start("codex", tmp_path, "brief", "first", astra=choice))[0]
    assert starts == [
        ("codex:test", dict(model="gpt-6.3-astra", effort="low", session_token="first"))
    ]
    eligible = None
    assert not (await start("codex", tmp_path, "brief", "second", astra=choice))[0]
    assert app.state.control_db.work_action("review-start:second").outcome == "failed"
    # Switch both ends to the managed policy. The same transport now pins Sol
    # and Astra and refuses a legacy start from an old services process.
    from unittest.mock import AsyncMock

    from agentdeck import review_cutover, review_pool

    config.review.reviewer = "codex"
    config.review.pool_account = "codex:test"
    config.chat_board.nudge_state_file = str(tmp_path / "nudges")
    pool = review_pool.Pool(app.state.control_db.path, config.review.pool_account)
    pool.activate()
    with review_cutover.fence(config.chat_board, True) as path:
        review_cutover.mark(path, "active")
    monkeypatch.setattr(review_pool, "current", AsyncMock(return_value=True))
    eligible = choice
    app.state.injector.new_start_answer = AsyncMock(
        return_value=SimpleNamespace(accepted=True, reason="")
    )
    assert not (await start("codex", tmp_path, "brief", "legacy"))[0]
    # A code review without its prepared package starts no chat (#5601).
    token, options = pool.plan(config, "owner/repo#7", "abc", "", {})
    pool.checkout(token, tmp_path, tmp_path)
    pool.bind(token, options, "brief")
    assert not (await start("codex", tmp_path, "brief", token, astra=options))[0]
    assert len(starts) == 1
    for target, model in (
        ("design:owner/repo#4", "gpt-6.3-astra"),
        ("design:owner/repo#3", "gpt-6.3-astra"),
    ):
        token, options = pool.plan(config, target, "abc", "", {})
        pool.checkout(token, tmp_path, tmp_path)
        pool.bind(token, options, "brief")
        for _ in range(2):
            assert (await start("codex", tmp_path, "brief", token, astra=options))[0]
        assert starts[-1] == ("codex:test", dict(model=model, effort="low", session_token=token))
    assert len(starts) == 3
    from agentdeck.models import InjectResult

    for uncertain in (False, True):
        app.state.injector.new_start_answer.return_value = InjectResult(
            False, "provider refused", write_uncertain=uncertain
        )
        token, options = pool.plan(config, f"design:owner/repo#{5 + uncertain}", "abc", "", {})
        pool.checkout(token, tmp_path, tmp_path)
        pool.bind(token, options, "brief")
        assert not (await start("codex", tmp_path, "brief", token, astra=options))[0]
        attempt = pool.get(token)
        assert attempt["status"] == ("dispatching" if uncertain else "refused")
        assert not attempt["cost"]
        assert work_services.failed_start(app.state.control_db, token) == (not uncertain)
    await calls.aclose()
    attempts = []

    async def lost(act, body, **kwargs):
        attempts.append(body["token"])
        if len(attempts) % 2:
            raise WebNoAnswer()
        if body["token"] != "lost":
            return {"started": False, "why": "refused"}
        raise WebUnreachable()

    monkeypatch.setattr(calls, "post", lost)
    assert (await start("codex", tmp_path, "brief", "lost", astra=choice))[0]
    assert attempts == ["lost", "lost"]
    assert (await start("codex", tmp_path, "brief", "unknown", astra=choice))[0]
    assert await start("codex", tmp_path, "brief", "second", astra=choice) == (False, "refused")


@pytest.mark.parametrize("light", [False, True])
@pytest.mark.parametrize("unread", ["/jobs", "/job-evidence", "old", "old-jobs", "old-evidence"])
async def test_release_retries_unread_proof_and_respects_the_live_override(
    web, tmp_path, light, unread
):
    from test_review_paperwork import _job
    from test_work_release import HEAD, PR, WORK, Fake, _light, passed, timed

    fake = Fake(tmp_path)
    if light:
        _light(fake)
    tick, _ = timed(fake)
    green = dict(_job("j", "done", HEAD, work=WORK), command=["bin/test.sh"])
    live = [dict(green, state="unresolved", result_class="")]

    def handle(request):
        assert request.url.params["work_id"] == WORK
        if request.url.path == unread:
            return httpx.Response(503)
        assert request.url.params["strict"] == "true"
        # A previous Runtime ignores the query and returns ordinary 200 lists.
        if request.url.path == "/job-evidence":
            reply = {"evidence": [green]}
            old = unread in ("old", "old-evidence")
        else:
            reply = {"jobs": [] if unread else live}
            old = unread in ("old", "old-jobs")
        if not old:
            reply["strict_proof"] = True
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://rt"
    ) as client:
        hooks = _hooks(tmp_path)
        hooks.runtime_http = lambda: client
        ports = work_services.build(
            work_services_config(tmp_path), state=web, db=web.db, issues=_Issues(), hooks=hooks
        ).release.ports
        fake.service.ports.green_heads = ports.green_heads
        fake.service.ports.script_green_heads = ports.script_green_heads
        if light:
            await fake.service.evaluate(WORK)
        else:
            await passed(fake)
        assert not fake.merged and fake.entry["retry"]
        unread = None
        await tick(work_release.RETRY_FIRST_S)
        assert not fake.merged and fake.entry["waiting_tests"]
        live.clear()
        await fake.service.on_tests(jobs=True, chats=False)
        assert fake.merged == [(PR, "merge")]
