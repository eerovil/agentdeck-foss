"""The services process, kept with no Work services (#4016, #5829)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentdeck import services_link
from agentdeck.models import IssueRef, Session, SessionStatus
from agentdeck.webhook_tailer import WebhookTailer

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
SEVEN = IssueRef("eerovil/agentdeck", 7)
EIGHT = IssueRef("eerovil/agentdeck", 8)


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


def test_a_question_the_reply_ends_on_also_asks_the_person():
    """#5201: the reply's own question waits on a person as a question box does."""
    assert not _session("claude_code:main:q", minutes=1).asks_the_person
    assert _session("claude_code:main:q", minutes=1, question="Which one?").asks_the_person


# --- an act crosses the socket (#4003) -------------------------------------------------------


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


class _Issues:
    def cached(self):
        return None

    def cached_issues(self, refs):
        return {}

    def cached_pulls(self, refs):
        return {}


# --- the services process reads the web's copy through the internal route (#4013) -------


def test_a_services_change_or_reconnect_is_republished_on_the_webs_bus():
    """The web's follower turns the services' kinds into its own topics; a reconnect names
    every kind, which is the catch-up after the services process restarted (#4003)."""

    from agentdeck.events import EventBus
    from agentdeck.state import REVIEWS_TOPIC
    from agentdeck.web.work_view import WORK_INPUTS_TOPIC

    bus = EventBus()
    woken = []
    follower = services_link.ServicesFollower(
        lambda: Path("/nonexistent"),
        state=SimpleNamespace(bus=bus),
        scheduled_messages=SimpleNamespace(note_stored=lambda: woken.append(1)),
    )
    follower.moved(frozenset({services_link.SCHEDULED}))
    assert woken == [1] and bus.revision(WORK_INPUTS_TOPIC) == (0,)
    follower.moved(services_link.KINDS)
    assert woken == [1, 1]
    assert bus.revision(WORK_INPUTS_TOPIC, REVIEWS_TOPIC) == (1, 1)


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
        clock=lambda: now[0],
    )
    templates = Jinja2Templates(
        directory=str(Path(services_link.__file__).parent / "web" / "templates")
    )
    templates.env.filters["reltime_ago"] = str
    templates.env.globals.update(
        deployment_status=lambda: SimpleNamespace(available=False),
        github_suspensions=lambda: [],
        github_silences=lambda: (),
        not_live_since=lambda: None,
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


def test_a_call_to_a_removed_work_service_answers_unknown(tmp_path):
    """#5829 P0-02: the router, release and backstop are gone, so a web process from before
    the rewrite that still calls one hears an unknown call, and nothing runs."""
    from fastapi.testclient import TestClient

    from agentdeck.config import AppConfig
    from agentdeck.services_process import create_services_app

    client = TestClient(create_services_app(AppConfig(), watchdog=False))
    for target, method in (
        ("router", "start"),
        ("release", "press"),
        ("backstop", "run"),
        ("controller", "ready"),  # the Work Controller is off unless configured (#5822)
    ):
        answer = client.post(f"/call/{target}/{method}", json={"args": [], "kwargs": {}})
        assert answer.status_code == 404
        assert answer.json()["error"] == {
            "type": "LookupError",
            "message": f"unknown services call {target}.{method}",
        }


async def test_idle_connections_are_dropped_before_the_services_process_closes_them():
    """#6699: uvicorn closes an idle connection after 5 seconds; a call sent then was lost."""
    transport = services_link.SocketTransport(lambda: Path("/nowhere"))
    assert transport._http()._transport._pool._keepalive_expiry == 2.0
    await transport.aclose()
