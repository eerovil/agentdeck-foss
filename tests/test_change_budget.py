"""Work per change has a budget, and this counts it (ADR 0007, #2865).

Nothing here measures time. Each test drives one change through the real state and the
real Work overview and asserts how many times the expensive steps ran
(``agentdeck.work_counter``), so a busy host cannot make it flake and a change that starts
rebuilding the whole deck again fails here first.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from chat_rows import continue_chat, give_chats
from test_work_ui import OTHER, WORK, _add, _app, _board, _overview

from agentdeck import work_counter
from agentdeck.chat_use import ChatUse
from agentdeck.models import Session, SessionStatus
from agentdeck.state import AppState, chat_topic

pytestmark = pytest.mark.asyncio


def _chat(key: str, **fields) -> Session:
    account, _, session_id = key.rpartition(":")
    return Session(
        key=key,
        account_key=account,
        session_id=session_id,
        status=SessionStatus.LIVE,
        last_activity=datetime.now(UTC),
        **fields,
    )


async def test_one_chat_change_rebuilds_that_chat_once_and_wakes_no_other_page():
    state = AppState()
    keys = [f"codex:test:chat{index}" for index in range(20)]
    for key in keys:
        state.update_session(_chat(key, title=key))
    state.session_presentation()
    changed = keys[3]
    with (
        state.bus.subscribe(chat_topic(changed)) as mine,
        state.bus.subscribe(*(chat_topic(key) for key in keys if key != changed)) as others,
        work_counter.counting() as spent,
    ):
        state.update_session(replace(state.sessions[changed], title="Renamed"))
        presentation = state.session_presentation()
        assert state.session_presentation() is presentation
    assert spent[work_counter.CHAT_DISPLAY] == 1
    assert spent[work_counter.SESSION_PRESENTATION] == 1
    assert mine.get_nowait() is not None
    assert others.get_nowait() is None
    assert presentation.display(state.sessions[changed]).title == "Renamed"


async def test_a_chat_cost_reading_reaches_only_that_chats_display_copy():
    state = AppState()
    keys = [f"codex:test:chat{index}" for index in range(3)]
    for key in keys:
        state.update_session(_chat(key, title=key))
    state.session_presentation()
    with work_counter.counting() as spent:
        state.set_chat_use({keys[1]: ChatUse("expensive", 170_000, 0.8)})
        presentation = state.session_presentation()
    assert spent[work_counter.CHAT_DISPLAY] == 1
    shown = {session.key: session.chat_use for session in presentation.visible}
    assert shown[keys[1]] == ChatUse("expensive", 170_000, 0.8) and shown[keys[0]] is None


async def test_a_child_change_also_wakes_the_parent_it_shows_on():
    state = AppState()
    state.update_session(_chat("codex:test:parent"))
    state.update_session(_chat("codex:test:child", parent_session_key="codex:test:parent"))
    state.session_presentation()
    with state.bus.subscribe(chat_topic("codex:test:parent")) as parent:
        state.update_session(replace(state.sessions["codex:test:child"], thinking=True))
    assert parent.get_nowait() is not None


async def test_one_chat_change_builds_only_its_own_works_cards(tmp_path):
    app = _app(tmp_path, board=_board())
    mine = _add(app, "claude_code:test:mine", WORK)
    _add(app, "claude_code:test:theirs", OTHER)
    first = await _overview(app)
    assert {card.work_id for card in first.cards} >= {WORK.work_id, OTHER.work_id}

    with work_counter.counting() as idle:
        await _overview(app)
    # Nothing moved: every card is the one already built.
    assert idle[work_counter.WORK_CARD] == 0

    state = app.state.app_state
    state.update_session(replace(state.sessions[mine], last_text="something new"))
    with work_counter.counting() as spent:
        overview = await _overview(app)
    # The light card and the hydrated one of the one Work the chat is in; none of OTHER's.
    assert 1 <= spent[work_counter.WORK_CARD] <= 2
    # A topic that names no Work rebuilds none.
    state.bus.publish("jobs")
    with work_counter.counting() as unscoped:
        await _overview(app)
    assert unscoped[work_counter.WORK_CARD] == 0
    assert next(card for card in overview.cards if card.work_id == OTHER.work_id) is next(
        card for card in first.cards if card.work_id == OTHER.work_id
    )


async def test_a_pass_reads_the_database_as_often_for_many_works_as_for_few(tmp_path, monkeypatch):
    """#6358: each listed Work read its Controller start on its own, up to four times a pass,
    so the read grew with the page. A pass now reads every start at once."""
    import sqlite3

    import agentdeck.work_controller.view as cv
    from agentdeck.work import WorkRef
    from agentdeck.work_controller.store import WorkStore
    from agentdeck.work_workspace_claims import ClaimStore

    monkeypatch.setattr(cv, "managed", lambda config, repository: True)

    async def no_read(_app, _ids):
        return None

    monkeypatch.setattr(cv, "read_views", no_read)
    # Every connection, whoever opens it: a store of its own read claims once per row.
    statements: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    app = _app(tmp_path, board=_board())
    app.state.config.history.db_path = tmp_path / "budgets.db"
    state = app.state.app_state
    db = state.db
    store = WorkStore(db.path)
    ClaimStore(db.path).close()  # the claims table: a read of a missing one is not traced
    app.state.controller_views = {}

    def start(numbers):
        for number in numbers:
            ref = WorkRef(WORK.repository, number)
            key = _add(app, f"claude_code:test:chat{number}", ref, thinking=True)
            (chat,) = give_chats(db, (key,))
            store.record_started(ref.work_id, f"a{number}", key, chat.chat_id)
            app.state.controller_views[ref.work_id] = cv.unknown("restarting")

    async def reads_after_a_change(works: int) -> list[str]:
        await _overview(app)
        key = "claude_code:test:chat1"
        state.update_session(replace(state.sessions[key], last_text=f"with {works}"))
        statements.clear()
        overview = await _overview(app)
        # A thread new to the pool sets its connection up first: not a read.
        read = [sql for sql in statements if not sql.startswith("PRAGMA")]
        mains = {card.main_chat[0] for card in overview.cards if card.main_chat}
        assert len(mains) == works
        return read

    start(range(1, 3))
    few = await reads_after_a_change(2)
    start(range(3, 13))
    many = await reads_after_a_change(12)
    assert len(many) == len(few), many
    # Nothing was linked or started between the two passes, so no link table is read.
    assert any("work_link_stamp" in sql for sql in many)
    link_reads = (
        "SELECT session_key, work_id FROM session_run_bindings",
        "FROM session_work_bindings ORDER BY",
        "FROM work_lifecycle WHERE event = 'started'",
        "FROM chat_legs ORDER BY",
    )
    assert [sql for sql in many if any(read in sql for read in link_reads)] == []


async def test_a_cost_dot_rebuilds_only_when_what_it_shows_moves(tmp_path):
    app = _app(tmp_path, board=_board())
    mine = _add(app, "claude_code:test:mine", WORK)
    _add(app, "claude_code:test:theirs", OTHER)
    await _overview(app)
    state = app.state.app_state
    middling = {mine: ChatUse("middling", 120_000, 0.3)}

    state.set_chat_use(middling)
    with work_counter.counting() as spent:
        overview = await _overview(app)
    assert 1 <= spent[work_counter.WORK_CARD] <= 2
    card = next(card for card in overview.cards if card.work_id == WORK.work_id)
    assert card.use == ChatUse("middling", 120_000, 0.3)

    # A pass that finds what the page already shows announces nothing.
    state.set_chat_use(dict(middling))
    with work_counter.counting() as idle:
        await _overview(app)
    assert idle[work_counter.WORK_CARD] == 0

    # The chat's size is no longer known: the dot goes, on its own row.
    state.set_chat_use({})
    overview = await _overview(app)
    assert next(c for c in overview.cards if c.work_id == WORK.work_id).use is None


async def test_two_tabs_on_one_chat_share_one_read_and_one_render(tmp_path, monkeypatch):
    """Each update is built once and sent to every open tab (#2865): two pages on the same
    chat, one append, one transcript read and one render of each changed fragment."""
    import asyncio

    from test_web import _app_with_state

    from agentdeck.models import TranscriptEvent
    from agentdeck.providers import PROVIDERS
    from agentdeck.web.routes_sse import _tail_session

    app = _app_with_state(tmp_path)
    key = "claude_code:test:sid1"
    provider = PROVIDERS["claude_code"]
    appended: list[TranscriptEvent] = []
    reads = {"n": 0}

    async def cursor(account, session):
        return 0, 0

    async def tail(account, session, offset, seq):
        reads["n"] += 1
        events = [event for event in appended if event.seq > seq]
        if not events:
            return [], offset, seq
        return events, offset + len(events), events[-1].seq

    async def last_event(account, session):
        return None

    monkeypatch.setattr(provider, "transcript_cursor", cursor)
    monkeypatch.setattr(provider, "tail_transcript", tail)
    monkeypatch.setattr(provider, "last_event", last_event)
    monkeypatch.setattr(provider, "pending_interaction", lambda account, session: None)

    class FakeRequest:
        def __init__(self, application):
            self.app = application
            self.query_params = {}

        async def is_disconnected(self):
            return False

    def topic(event):
        return event.split("event: ", 1)[1].split("\n", 1)[0]

    async def until(gen, name):
        for _ in range(20):
            event = await asyncio.wait_for(gen.__anext__(), timeout=5.0)
            if topic(event) == name:
                return event
        pytest.fail(f"no {name} event")

    first = _tail_session(FakeRequest(app), key)
    second = _tail_session(FakeRequest(app), key)
    try:
        # Both tabs primed: each has pushed its tools line, the last prime.
        await until(first, "tools")
        await until(second, "tools")
        appended.append(TranscriptEvent(seq=1, role="assistant", text="hello from the tail"))
        state = app.state.app_state
        with work_counter.counting() as spent:
            state.update_session(replace(state.sessions[key], title="Renamed once"))
            got = [await until(first, "transcript"), await until(second, "transcript")]
            statuses = [await until(first, "status"), await until(second, "status")]
        assert all("hello from the tail" in event for event in got)
        assert got[0] == got[1]
        assert all("Renamed once" in event for event in statuses)
        assert spent[work_counter.CHAT_TAIL] == 1
        # The status fragment moved; built once between the two tabs.
        assert spent[work_counter.CHAT_FRAGMENT] == 1
    finally:
        await first.aclose()
        await second.aclose()


async def test_a_tab_closing_mid_read_does_not_cancel_the_other_tabs_read():
    import asyncio

    from agentdeck.web.chat_renders import ChatRenders

    renders = ChatRenders()
    gate = asyncio.Event()
    calls = {"n": 0}

    async def read():
        calls["n"] += 1
        await gate.wait()
        return "events"

    closing = asyncio.create_task(renders.tail(("leg", 0, 0, 0, (1,)), read))
    staying = asyncio.create_task(renders.tail(("leg", 0, 0, 0, (1,)), read))
    await asyncio.sleep(0)
    closing.cancel()
    await asyncio.sleep(0)
    gate.set()
    assert await asyncio.wait_for(staying, 2.0) == "events"
    assert calls["n"] == 1
    # Kept for the next tab at the same cursor and revision.
    assert await renders.tail(("leg", 0, 0, 0, (1,)), read) == "events"
    assert calls["n"] == 1


async def test_two_tabs_on_one_chat_share_one_replay_at_an_account_switch(tmp_path):
    """An account switch moves every open tab on the chat at once (#2865). The leg being
    left is drained and the new leg replayed once between them, not once per tab."""
    import asyncio

    from test_web import _switching_chat_app

    from agentdeck.web.routes_sse import _tail_session

    app, _chat, old_key, new_key, write = _switching_chat_app(tmp_path)

    class FakeRequest:
        def __init__(self, application):
            self.app = application
            self.query_params = {}

        async def is_disconnected(self):
            return False

    def topic(event):
        return event.split("event: ", 1)[1].split("\n", 1)[0]

    async def until(gen, name):
        for _ in range(30):
            event = await asyncio.wait_for(gen.__anext__(), timeout=5.0)
            if topic(event) == name:
                return event
        pytest.fail(f"no {name} event")

    first = _tail_session(FakeRequest(app), old_key)
    second = _tail_session(FakeRequest(app), old_key)
    try:
        await until(first, "tools")
        await until(second, "tools")
        write("alt", "sid2", [("user", "asked on alt"), ("assistant", "answered on alt")])
        continue_chat(app.state.budget_db, old_key, new_key)
        with work_counter.counting() as spent:
            app.state.app_state.sessions_changed((new_key,))
            got = [await until(first, "transcript"), await until(second, "transcript")]
        assert all("asked on alt" in event and "leg-switch" in event for event in got)
        assert got[0] == got[1]
        assert spent[work_counter.CHAT_CATCH_UP] == 1
        # The drain of the old leg, shared too.
        assert spent[work_counter.CHAT_TAIL] == 1
    finally:
        await first.aclose()
        await second.aclose()


class _EventsRequest:
    """``/events?view=…`` for ``routes_sse._stream``."""

    def __init__(self, app, **query):
        import httpx

        self.app = app
        self.query_params = query
        self.headers = {}
        self.cookies = {}
        self.url = httpx.URL("http://deck/events", params=query)

    async def is_disconnected(self):
        return False


async def _until(stream, prefix: str) -> str:
    import asyncio

    chunks = []
    while not any(chunk.startswith(prefix) for chunk in chunks):
        chunks.append(await asyncio.wait_for(anext(stream), 5))
    return "".join(chunks)


async def test_one_work_change_renders_its_row_once_for_every_tab(tmp_path):
    """#3228: a pass that changed one Work of many renders that one row, once for every tab,
    and each tab is sent only that row: the others go as placeholders it already holds."""
    import agentdeck.web.routes_sse as sse

    app = _app(tmp_path, board=_board())
    # Both working, so both are listed rows.
    _add(app, "claude_code:test:mine", WORK, thinking=True)
    _add(app, "claude_code:test:theirs", OTHER, thinking=True)
    await app.state.work_overview.refresh()
    tabs = [sse._stream(_EventsRequest(app, view="works-chats")) for _ in range(2)]
    # A page that shows no Works neither receives them nor keeps the overview rebuilding.
    settings = sse._stream(_EventsRequest(app))
    for tab in tabs:
        primed = await _until(tab, "event: works-")
        for work in (WORK, OTHER):
            assert f'data-work-id="{work.work_id}"' in primed
        assert "data-work-same" not in primed  # a new connection gets every row
    await _until(settings, "event: usage")
    assert app.state.app_state.bus.subscribers("works") == 2

    with work_counter.counting() as spent:
        _add(app, "claude_code:test:mine", WORK, thinking=True, title="Renamed")
        await app.state.work_overview.refresh()
        pushed = [await _until(tab, "event: works-") for tab in tabs]
    assert spent[work_counter.WORK_ROW] == 1
    for chunk in pushed:
        # The changed row in full, the other as its placeholder.
        assert '<article class="fr ch-row' in chunk and f'data-work-id="{WORK.work_id}"' in chunk
        assert f'data-work-same data-work-id="{WORK.work_id}"' not in chunk
        assert f'data-work-same data-work-id="{OTHER.work_id}"' in chunk
    # A tab that reconnects names the rows it shows (``?sig=``): only what moved comes whole.
    from agentdeck.web.work_view import chats_front, row_sig

    overview = app.state.work_overview.overview
    held = {row.work_id: row.revision for row in chats_front(app, overview)}
    sig = row_sig(OTHER.work_id, held[OTHER.work_id])
    back = sse._stream(_EventsRequest(app, view="works-chats", sig=sig))
    primed = await _until(back, "event: works-")
    assert f'data-work-same data-work-id="{OTHER.work_id}"' in primed
    assert f'data-work-same data-work-id="{WORK.work_id}"' not in primed
    for stream in (*tabs, settings, back):
        await stream.aclose()


@pytest.mark.parametrize("parts", [2, 12])
async def test_an_epics_page_groups_the_works_once_however_many_parts(tmp_path, monkeypatch, parts):
    """#6889: each open part of an open epic's page asked for the grouping again, and each ask
    walks every chat of the deck to see whether it moved."""
    from agentdeck import chat_owners, step_questions
    from agentdeck.work import WorkRef

    app = _app(tmp_path)
    state = app.state.app_state
    keeper = _add(app, "claude_code:test:keeper", WORK)
    steps = [WorkRef(WORK.repository, 9000 + number) for number in range(parts)]
    for step in steps:
        _add(app, f"claude_code:test:part{step.number}", step)
    monkeypatch.setattr(chat_owners, "issue_open", lambda _issues, _ref: True)
    monkeypatch.setattr(chat_owners, "open_parent", lambda *_: WORK.work_id)
    monkeypatch.setattr(
        chat_owners,
        "held_steps",
        lambda _app, _ref: [{"repository": s.repository, "number": s.number} for s in steps],
    )
    asked = []
    real = state.work_projection
    monkeypatch.setattr(state, "work_projection", lambda **kw: (asked.append(1), real(**kw))[1])
    legs: set[str] = set()
    step_questions.for_keeper(app, state.sessions[keeper], legs)
    # Each part's chat was found, all by the one grouping.
    assert {f"claude_code:test:part{step.number}" for step in steps} <= legs
    assert len(asked) == 1
    # And while no link was written the saved rows are the very same, so comparing them is free.
    first, second = state.work_link_rows(), state.work_link_rows()
    assert first[0] is second[0] and first[1] is second[1]
