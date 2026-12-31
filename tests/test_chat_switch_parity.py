"""Every path that starts a leg elsewhere keeps the chat it came from (#1267).

The deck starts a session on another account by the Continue control (#1263) and when the
Secretary desk leaves an account with no headroom. Each reserves the chat's next place first;
without that the successor is a chat of its own, and one piece of work reads as several
unrelated conversations.

A chat whose next place is held by a *live* start keeps it rather than forking. One whose
start died is stepped over (#1620, #2127).
"""

import sqlite3
from datetime import UTC, datetime

import pytest
from chat_rows import continue_chat, give_chats, pending_next, reserve_next, tie
from httpx import ASGITransport, AsyncClient

from agentdeck.app import create_app
from agentdeck.config import (
    AccountConfig,
    AppConfig,
    HistoryConfig,
    InjectConfig,
)
from agentdeck.models import (
    Capability,
    InjectResult,
    Session,
    SessionStatus,
)

pytestmark = pytest.mark.anyio

CLAUDE_KEY = "claude_code:main:leg-one"


def _app(tmp_path):
    """Two accounts on two providers."""
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "budgets.db")),
        inject=InjectConfig(enabled=True, max_message_chars=200),
        accounts=[
            AccountConfig(
                provider="claude_code", label="main", config_dir=str(tmp_path / "main")
            ),
            AccountConfig(provider="codex", label="alt", config_dir=str(tmp_path / "alt")),
        ],
    )
    app = create_app(config)
    app.state.app_state.update_session(
        Session(
            key=CLAUDE_KEY,
            account_key="claude_code:main",
            session_id="leg-one",
            status=SessionStatus.IDLE,
            title="Card work",
            cwd=tmp_path,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
            last_activity=datetime.now(UTC),
        )
    )
    give_chats(app.state.budget_db, (CLAUDE_KEY,))
    return app


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _register(app, key: str, account_key: str, cwd) -> None:
    """Let the deck's scan catch up with a leg the provider just started."""
    app.state.app_state.update_session(
        Session(
            key=key,
            account_key=account_key,
            session_id=key.rsplit(":", 1)[-1],
            status=SessionStatus.IDLE,
            title="Card work",
            cwd=cwd,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
            last_activity=datetime.now(UTC),
        )
    )


async def test_the_fence_never_promotes_a_leg_the_caller_did_not_name(tmp_path):
    """A frozen leg must fence itself, not wherever the chat has moved on to.

    A replayed context delivery reserves against the leg it originally decided
    about. If the helper quietly resolved that to the chat's newest leg it would
    append a leg that delivery never decided about, so the store's "not the
    newest leg" refusal has to survive the step-over (#2127).
    """
    from agentdeck.web.chat_successor import reserve_chat_successor

    app = _app(tmp_path)
    continue_chat(app.state.budget_db, CLAUDE_KEY, "codex:alt:leg-two")
    _register(app, "codex:alt:leg-two", "codex:alt", tmp_path)
    request = type("R", (), {"app": app})()

    # CLAUDE_KEY is now the *first* of two legs, so it is nobody's fence to take.
    assert await reserve_chat_successor(request, CLAUDE_KEY, "late-token") == "conflict"
    assert app.state.budget_db.chat_for_session(CLAUDE_KEY).legs == (
        CLAUDE_KEY,
        "codex:alt:leg-two",
    )


async def test_an_old_claude_url_controls_the_codex_leg_the_chat_moved_to(tmp_path):
    """Old alias → canonical chat → control on the provider it is on *now*.

    The acceptance case for a chained chat that crossed providers: the URL a
    worker published while the work was on Claude still addresses the chat, the
    canonical chat URL resolves to the same conversation, and a reply through
    either one reaches the Codex session that is actually live.
    """
    app = _app(tmp_path)
    state = app.state.app_state
    chat = app.state.budget_db.chat_for_session(CLAUDE_KEY)

    continue_chat(app.state.budget_db, CLAUDE_KEY, "codex:alt:leg-two")
    _register(app, "codex:alt:leg-two", "codex:alt", tmp_path)

    delivered = []

    async def start(account, session, provider, message, images=None, **kwargs):
        delivered.append((account.key, session.key, message))
        return InjectResult(True)

    app.state.injector.start = start

    async with _client(app) as client:
        old_url = await client.post(
            f"/sessions/{CLAUDE_KEY}/inject",
            data={"message": "through the old url"},
            headers={"origin": "http://test"},
        )
        canonical = await client.get(f"/chats/{chat.chat_id}")
        # A Work row with no leg in its snapshot links the chat id here (#3240).
        by_chat_id = await client.get(f"/sessions/{chat.chat_id}")
        unknown = await client.get("/sessions/" + "0" * 32)

    assert old_url.status_code == 202
    assert by_chat_id.status_code == 200
    assert 'data-session-key="codex:alt:leg-two"' in by_chat_id.text
    assert unknown.status_code == 404
    assert delivered == [("codex:alt", "codex:alt:leg-two", "through the old url")]
    assert canonical.status_code == 200
    assert state.chat_current_session_key(CLAUDE_KEY) == "codex:alt:leg-two"


# --- the Continue control grows the chain, not the working leg (#1582) -------


def _hand_back(app, tmp_path):
    """A chat that moved on and was then handed back to the account it left.

    Its chain ends at leg two while leg one is the leg actually running, which
    is the ordinary shape #1501 describes and not a broken state.
    """
    continue_chat(app.state.budget_db, CLAUDE_KEY, "codex:alt:leg-two")
    _register(app, "codex:alt:leg-two", "codex:alt", tmp_path)
    app.state.app_state.update_session(
        Session(
            key=CLAUDE_KEY,
            account_key="claude_code:main",
            session_id="leg-one",
            status=SessionStatus.LIVE,
            title="Card work",
            cwd=tmp_path,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
            last_activity=datetime.now(UTC),
        )
    )


#: What the old chat's agent sends once it has written its handoff.
HANDOFF = {
    "account_key": "codex:alt",
    "mode": "handoff-complete",
    "handoff": "Where the work stands.",
    "session_token": "c" * 32,
}


@pytest.mark.parametrize("role", ["work", "deck"])
async def test_continue_extends_a_chat_working_on_an_earlier_leg(tmp_path, monkeypatch, role):
    """Pressing Continue on a handed-back chat starts a chat, not a refusal.

    The press resolves the leg that is *working*, which is right for delivering
    a message and wrong for growing the chain. Reserving succession from that
    leg refused the press outright, permanently, for any chat in this shape —
    and the refusal named a chat it gave no way to reach (#1582).
    """
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["codex"], "can_start_session", lambda account: True)
    app = _app(tmp_path)
    _hand_back(app, tmp_path)
    assert app.state.app_state.chat_current_session_key(CLAUDE_KEY) == CLAUDE_KEY
    # A Work's agent keeps the Work role on its new leg (#3362), the deck chat its own (#4831).
    app.state.app_state.sessions[CLAUDE_KEY].owned_role = role
    started = {}

    async def start_new(*args, **kwargs):
        started.update(kwargs)
        return InjectResult(True)

    app.state.injector.start_new = start_new

    async with _client(app) as client:
        response = await client.post(
            f"/sessions/{CLAUDE_KEY}/continue",
            data=HANDOFF,
            headers={"origin": "http://test"},
        )

    assert response.status_code == 202, response.text
    assert started["role"] == role
    # The reservation sits on the end of the chain, so the new leg lands there.
    assert (
        reserve_next(app.state.budget_db, "another", "codex:alt:leg-two")
        == "conflict"
    )


async def test_a_continue_refused_for_a_start_in_flight_says_so_with_a_way_out(
    tmp_path, monkeypatch
):
    """The one conflict left is honest about itself and offers somewhere to go.

    A chat whose chain end is already reserved has a new chat on the way. That
    is worth saying, and worth linking, because the destination only becomes
    reachable once it exists (#1582).
    """
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["codex"], "can_start_session", lambda account: True)
    app = _app(tmp_path)
    assert reserve_next(app.state.budget_db, "in-flight", CLAUDE_KEY) == "new"

    async with _client(app) as client:
        response = await client.post(
            f"/sessions/{CLAUDE_KEY}/continue",
            data=HANDOFF,
            headers={"origin": "http://test"},
        )

    assert response.status_code == 409
    assert "A new chat for this conversation is already starting." in response.text
    assert "Open its current chat instead" not in response.text


def test_a_second_continue_refuses_a_chat_whose_card_was_restarted_elsewhere(tmp_path):
    """#2862: continuing a continued chat again still reads the Run its first leg served —
    the Continue copied it onto the new leg (#2881) — and refuses once a later Run took
    the card."""
    from agentdeck.db import DeliveryRoute

    app = _app(tmp_path)
    db = app.state.budget_db
    work = "github_issue:eerovil/agentdeck#2861"
    db.bind_session_run(CLAUDE_KEY, work, "run-1")
    assert reserve_next(db, "b" * 32, CLAUDE_KEY) == "new"
    second_leg = "codex:alt:leg-two"
    tie(db, "b" * 32, second_leg)
    for index, run_id in enumerate(("run-1", "run-2")):
        assert db.freeze_delivery_route(
            DeliveryRoute(
                f"poller:{run_id}", "f", work, run_id, "claude_code", "main", "agentdeck#2861",
                f"2026-10-11T09:0{index}:00+00:00",
            )
        )
    assert [b.run_id for b in db.session_run_bindings(session_key=second_leg)] == ["run-1"]

    from types import SimpleNamespace

    from agentdeck.web.routes_actions import _continue_refusal

    assert "already restarted" in _continue_refusal(SimpleNamespace(app=app), second_leg)[0]


def test_a_continue_refuses_a_chat_whose_run_cannot_be_read(tmp_path):
    """Review of #2863: an unreadable store or a Run past the walk's cap does not prove the
    chat serves no Run, so Continue is refused rather than let through."""
    from types import SimpleNamespace

    from agentdeck.run_execution import MAX_CONTINUATIONS
    from agentdeck.web.routes_actions import _continue_refusal

    app = _app(tmp_path)
    db = app.state.budget_db
    db.bind_session_run(CLAUDE_KEY, "github_issue:eerovil/agentdeck#2861", "run-1")
    source = CLAUDE_KEY
    for index in range(MAX_CONTINUATIONS):
        token = f"{index:032d}"
        assert reserve_next(db, token, source) == "new"
        source = f"codex:alt:leg{index}"
        tie(db, token, source)
    assert db.chat_run_binding(source, max_legs=1).run_id == "run-1"  # copied on (#2881)
    # Legs linked before #2881 carry no Run of their own; the walk goes back for them.
    db._write("DELETE FROM session_run_bindings WHERE session_key != ?", (CLAUDE_KEY,))

    assert db.chat_run_binding(source, max_legs=MAX_CONTINUATIONS + 1).run_id == "run-1"
    with pytest.raises(LookupError):
        db.chat_run_binding(source, max_legs=MAX_CONTINUATIONS)
    refusal, run = _continue_refusal(SimpleNamespace(app=app), source)
    assert "Could not tell" in refusal and run is None

    # A long chat that served no Run, as a helper's one chat does, goes on (#6334).
    db._write("DELETE FROM session_run_bindings")
    assert _continue_refusal(SimpleNamespace(app=app), source) == (None, None)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    db.chat_run_binding = broken
    assert "Could not tell" in _continue_refusal(SimpleNamespace(app=app), CLAUDE_KEY)[0]


# --- a fence whose start is gone is not a fence (#1620) ----------------------


def _dead_start(state: str):
    """A start record the injector still holds, whose outcome is terminal."""
    from agentdeck.inject import InjectionStatus, StartedChat

    return StartedChat(
        token="in-flight",
        account_key="codex:alt",
        cwd="/tmp",
        message="carry on",
        origin="continue",
        source_session_key=CLAUDE_KEY,
        status=InjectionStatus(state),
    )


async def test_a_continue_steps_over_a_reservation_whose_start_died(tmp_path, monkeypatch):
    """A start that never became a chat must not fence its source forever (#1620).

    The reservation is deleted only when the start is refused up front. One that
    was accepted and then failed left the row behind with nothing to claim it,
    and every later Continue on that chat answered "a new chat for this
    conversation is already starting" — permanently, and the only way out it
    offered was reloading the same dead end.
    """
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["codex"], "can_start_session", lambda account: True)
    app = _app(tmp_path)
    assert reserve_next(app.state.budget_db, "in-flight", CLAUDE_KEY) == "new"
    app.state.injector.started_chat = lambda token: (
        _dead_start("failed") if token == "in-flight" else None
    )

    started: list[dict] = []

    async def start_new(*args, **kwargs):
        started.append(kwargs)
        return InjectResult(True)

    app.state.injector.start_new = start_new

    async with _client(app) as client:
        response = await client.post(
            f"/sessions/{CLAUDE_KEY}/continue",
            data=HANDOFF,
            headers={"origin": "http://test"},
        )

    assert response.status_code == 202, response.text
    assert len(started) == 1
    # The corpse is gone and the live press owns the fence in its place.
    assert pending_next(app.state.budget_db, CLAUDE_KEY) is not None
    assert pending_next(app.state.budget_db, CLAUDE_KEY).token != "in-flight"


async def test_a_reservation_this_process_cannot_name_is_live_only_briefly(tmp_path):
    """A web restart drops the start record while the spawn keeps going (#1620).

    So an unnamed reservation is not evidence of a dead start on its own — until
    the status strip's own give-up window has passed, after which nothing will
    ever claim it.
    """
    from datetime import timedelta

    from agentdeck.web.chat_successor import LOST_RECHECKS as _LOST_RECHECKS
    from agentdeck.web.chat_successor import blocking_start_is_live as _blocking_start_is_live

    app = _app(tmp_path)
    app.state.injector.started_chat = lambda token: None
    injector = app.state.injector
    now = datetime.now(UTC)

    assert _blocking_start_is_live(injector, "in-flight", now)
    assert not _blocking_start_is_live(
        injector, "in-flight", now - timedelta(seconds=_LOST_RECHECKS + 1)
    )
    # Accepted, but the provider never named a session: the status strip calls
    # that a dead end too.
    app.state.injector.started_chat = lambda token: _dead_start("complete")
    assert not _blocking_start_is_live(injector, "in-flight", now)


async def test_the_start_status_releases_the_fence_it_settles_against(tmp_path):
    """The dead end never has to be stepped over if the strip clears it (#1620)."""
    app = _app(tmp_path)
    assert reserve_next(app.state.budget_db, "in-flight", CLAUDE_KEY) == "new"
    app.state.injector.started_chat = lambda token: (
        _dead_start("failed") if token == "in-flight" else None
    )

    async with _client(app) as client:
        page = await client.get("/partials/starting-chat/in-flight")

    assert page.status_code == 200
    assert pending_next(app.state.budget_db, CLAUDE_KEY) is None
