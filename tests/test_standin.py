"""Which questions the stand-in may take, its one send, and what the deck chat hears of them."""

import asyncio
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from weakref import WeakSet

import pytest
from test_web import _app_with_state, _client

from agentdeck.db import open_db
from agentdeck.helpers import RESTING, TROUBLE, Circle
from agentdeck.models import (
    Capability,
    InjectResult,
    InteractionOption,
    InteractionQuestion,
    PendingInteraction,
)
from agentdeck.question_answer_store import Advice, NewClaim
from agentdeck.standin import LEFT, Changed, Journal, big_choice
from agentdeck.web import standin as ui
from agentdeck.web import standin_helper, work_view
from agentdeck.web.work_view import (
    WorkOverview,
    WorkOverviewService,
    needs_you_rows,
    standin_answers,
)
from agentdeck.work import WorkRef
from agentdeck.work_controller.store import WorkStore
from agentdeck.work_overview import WorkAttention, work_href

WORK = "github_issue:acme/widgets#7"
LEG = "claude_code:test:sid1"


_states = WeakSet()


@pytest.fixture(autouse=True)
def close_databases():
    """An open page's timer stays on the loop that all tests share and holds its app, so these
    tests piled up open files until a worker had none left (#6721)."""
    yield
    while _states:
        state = _states.pop()
        state.saves.close()
        state.db.close()


def example(tmp_path, monkeypatch):
    app = _app_with_state(tmp_path)
    state = app.state.app_state
    _states.add(state)
    app.state.draft_start = 0.0
    state.update_session(
        replace(
            state.sessions[LEG],
            capabilities=frozenset({Capability.INTERACT, Capability.TRANSCRIPT}),
        )
    )
    j = Journal(app.state.control_db)
    store = WorkStore(j.db.path)
    store.record_started(WORK, "first", LEG, state.chat_identity_key(LEG))
    store.close()
    box = PendingInteraction(
        "questions-1",
        "question",
        "sid1",
        None,
        "Claude is asking",
        questions=(
            InteractionQuestion(
                "r1.0",
                "Notifications",
                "Where should we show the status?",
                (
                    InteractionOption("Page only", "Keep it on the page"),
                    InteractionOption("Email", ""),
                ),
                allow_other=True,
            ),
        ),
        dismissible=True,
    )
    boxes = [box]
    provider = ui.PROVIDERS["claude_code"]
    for name in ("pending_interaction", "live_interaction"):
        monkeypatch.setattr(provider, name, lambda *_: boxes[0])
    monkeypatch.setattr(provider, "pending_ids", lambda *_: {boxes[0].id})
    monkeypatch.setattr(provider, "interactions_unknown", lambda *_: False)
    monkeypatch.setattr(provider, "runtime_unreachable", lambda *_: False)
    send = AsyncMock(return_value=InjectResult(True))
    monkeypatch.setattr(provider, "answer_interaction", send)
    return app, j, boxes, send


async def questions(client):
    return (await client.get("/api/standin/questions")).json()["boxes"]


async def answer(client, box):
    body = {"id": box["id"], "replies": ["Page only"], "mark": "small", "why": "w", "note": "n"}
    return await client.post("/api/standin/answer", json=body)


@pytest.mark.parametrize("release", ["leave", "idle", "lost"])
async def test_an_open_page_keeps_the_box_until_it_is_left(tmp_path, monkeypatch, release):
    app, _, _, send = example(tmp_path, monkeypatch)
    state = app.state.app_state
    async with _client(app) as client:

        async def report(page, seq, work="", leg="", idle=0):
            response = await client.post(
                "/api/presence",
                json=dict(page=page, seq=seq, work=work, leg=leg, work_idle=idle, chat_idle=idle),
            )
            assert response.status_code == 200

        await report("phone", 1, work=WORK)
        assert not await questions(client)
        await report("laptop", 1, leg=LEG)
        await report("phone", 3, work=WORK + "0")
        await report("phone", 2, work=WORK)
        assert not await questions(client) and state.last_operator_input_at is None
        with state.bus.subscribe("page-left") as left:
            if release == "leave":
                await report("laptop", 3)
                await report("laptop", 2, leg=LEG)
            else:
                timers = []
                loop = asyncio.get_running_loop()
                original = loop.call_later

                def capture(delay, callback, *args, **kwargs):
                    if callback.__name__ == "expire":
                        timers.append((delay, callback))
                    return original(delay, callback, *args, **kwargs)

                monkeypatch.setattr(loop, "call_later", capture)
                await report("laptop", 2, leg=LEG, idle=299 if release == "idle" else 0)
                ((delay, expire),) = timers
                assert delay == (1 if release == "idle" else 50)
                expire()
            await asyncio.wait_for(left.get(), 1)
        [box] = await questions(client)
        assert (await answer(client, box)).status_code == 200
    send.assert_awaited_once()


def complete(j, boxes):
    store = WorkStore(j.db.path)
    assert store.complete(WORK, 0, {}, issue_closed=True)
    store.close()
    boxes[0] = replace(boxes[0], asked_at=datetime.now(UTC).timestamp() + 1)


async def test_a_finished_works_question_is_taken_only_when_asked_after_it(tmp_path, monkeypatch):
    app, j, boxes, send = example(tmp_path, monkeypatch)
    complete(j, boxes)
    fresh = boxes[0]
    at = j.db._query_or_raise("SELECT at FROM work_lifecycle WHERE event='completed'")[0][0]
    finished = datetime.fromisoformat(at).timestamp()
    for stamp in (0, finished - 60, finished, float("inf")):
        boxes[0] = replace(fresh, asked_at=stamp)
        assert not await ui.live_threaded(app)
    boxes[0] = fresh
    async with _client(app) as client:
        [box] = await questions(client)
        with j.write() as c:
            c.execute("DELETE FROM work_lifecycle")
        assert (await answer(client, box)).status_code == 409
    assert not send.called


async def test_active_chat_takes_precedence_over_history(tmp_path, monkeypatch):
    app, j, boxes, _ = example(tmp_path, monkeypatch)
    state = app.state.app_state
    chat = state.chat_identity_key(LEG)
    complete(j, boxes)
    store = WorkStore(j.db.path)
    other = "github_issue:acme/widgets#8"
    store.record_started(other, "next", LEG, chat)
    store.close()
    # Both starts are explicit joins, so the destination is ambiguous.
    assert len(state.work_projection().works_chat_joined(chat)) == 2
    assert not await ui.live_threaded(app)
    # When only the running Work is joined, historical starts cannot displace it.
    joined = SimpleNamespace(works_chat_joined=lambda _: (WorkRef.from_work_id(other),))
    monkeypatch.setattr(state, "work_projection", lambda **_: joined)
    ((target, _),) = (await ui.live_threaded(app)).values()
    assert target.work_id == other
    monkeypatch.setattr(state, "chat_reachable_leg_key", lambda _: None)
    assert not await ui.live_threaded(app)


@pytest.mark.parametrize("reopen", [False, True])
async def test_completion_between_reservation_and_claim(tmp_path, monkeypatch, reopen):
    app, j, _, _ = example(tmp_path, monkeypatch)
    ((t, _),) = (await ui.live_threaded(app)).values()
    op = j.answer(t, dict(text=["Email"], why="w", asked_at=0.0, big=False))
    store = WorkStore(j.db.path)
    assert store.complete(WORK, 0, {}, issue_closed=True)
    answers = {t.keys[0]: NewClaim("plain", "Email")}
    assert store.reserve("board-answer:test", WORK, "board-answer", {"phase": "new"})
    with pytest.raises(sqlite3.IntegrityError, match="board answer already claimed"):
        j.db.claim_answers(t.chat, answers, board_id="board-answer:test")
    if reopen:
        assert store.reopen(WORK, store.lifecycle(WORK)[-1].seq, 0)
    store.close()
    with pytest.raises(Changed, match="finished"):
        j.db.claim_answers(t.chat, answers, board_id=op)
    assert not j.db._query_or_raise("SELECT 1 FROM question_answer_claims")


async def test_only_plain_questions_of_a_running_work_are_listed(tmp_path, monkeypatch):
    app, j, boxes, _ = example(tmp_path, monkeypatch)
    box = boxes[0]
    secret = replace(box.questions[0], secret=True, id="secret")
    for bad in (
        replace(box, kind="permission"),
        replace(box, kind="form"),
        replace(box, decisions=("accept",)),
        replace(box, questions=(*box.questions, secret)),
    ):
        boxes[0] = bad
        assert not await ui.live_threaded(app)
    boxes[0] = box
    assert await ui.live_threaded(app)
    with j.write() as c:
        c.execute("UPDATE work_lifecycle SET event='completed'")
    assert not await ui.live_threaded(app)


@pytest.mark.parametrize("first", ["epic", "owner"])
async def test_an_answer_or_pick_that_came_first_wins(tmp_path, monkeypatch, first):
    app, j, _, send = example(tmp_path, monkeypatch)
    ((t, _),) = (await ui.live_threaded(app)).values()
    async with _client(app) as client:
        [box] = await questions(client)
        if first == "epic":
            j.db.put_question_advice(t.chat, t.keys[0], Advice(WORK, "Email", "because"))
        else:
            j.db.claim_answers(t.chat, {t.keys[0]: NewClaim("plain", "Page only")})
        assert (await answer(client, box)).status_code == 409
    assert not send.called
    assert not j.db._query_or_raise("SELECT 1 FROM work_actions WHERE action='wc_standin'")


async def test_no_open_question_reads_nothing_and_an_open_one_reads_off_the_loop(
    tmp_path, monkeypatch
):
    """#6340: each chat or Work change ran these reads on the loop every page waits for."""
    app, _, boxes, _ = example(tmp_path, monkeypatch)
    seen = []

    def noted(name, real):
        def read(*args):
            seen.append((name, threading.get_ident()))
            return real(*args)

        monkeypatch.setattr(ui, name, read)

    noted("read_works", ui.read_works)
    noted("answerable", ui.answerable)
    box, boxes[0] = boxes[0], None
    assert not await ui.live_threaded(app) and seen == []
    boxes[0] = box
    assert await ui.live_threaded(app)
    assert {name for name, _ in seen} == {"read_works", "answerable"}
    assert threading.get_ident() not in {ident for _, ident in seen}


@pytest.mark.parametrize("change", ["closed", "asked again", "new leg"])
async def test_a_question_that_changes_during_the_reads_is_not_answered(
    tmp_path, monkeypatch, change
):
    app, _, boxes, send = example(tmp_path, monkeypatch)
    box, real = boxes[0], ui.answerable
    leg = app.state.app_state.chat_reachable_leg_key
    other = replace(box, questions=(replace(box.questions[0], prompt="Different?"),))

    def answerable(app, found):
        kept = real(app, found)
        if change == "new leg":
            monkeypatch.setattr(app.state.app_state, "chat_reachable_leg_key", lambda _: "other")
        else:
            boxes[0] = None if change == "closed" else other
        return kept

    async with _client(app) as client:
        [listed] = await questions(client)
        monkeypatch.setattr(ui, "answerable", answerable)
        assert (await answer(client, listed)).status_code == 409
        assert not send.called
        # Unchanged again, the same answer still goes out.
        boxes[0] = box
        monkeypatch.setattr(ui, "answerable", real)
        monkeypatch.setattr(app.state.app_state, "chat_reachable_leg_key", leg)
        assert (await answer(client, listed)).status_code == 200
    send.assert_awaited_once()


async def test_two_answers_at_once_are_sent_once(tmp_path, monkeypatch):
    app, _, _, send = example(tmp_path, monkeypatch)
    both, real = asyncio.Barrier(2), standin_helper._find

    async def find(request, box_id):
        found = await real(request, box_id)
        await asyncio.wait_for(both.wait(), 10)  # both hold the box before either sends
        return found

    monkeypatch.setattr(standin_helper, "_find", find)
    async with _client(app) as client:
        [box] = await questions(client)
        sent = await asyncio.gather(answer(client, box), answer(client, box))
    assert sorted(one.status_code for one in sent) == [200, 409]
    send.assert_awaited_once()


async def test_no_page_leads_to_the_page_of_the_one_before(tmp_path, monkeypatch):
    """#6997: the Work page's row leads to the chat, whose list of choices says the rest."""
    app, _, _, _ = example(tmp_path, monkeypatch)
    async with _client(app) as client:
        [box] = await questions(client)
        await answer(client, box)
        work = work_href(WORK)
        pages = [(await client.get(path)).text for path in ("/", "/settings", "/helpers", work)]
        assert not [page for page in pages if "/standin" in page]
        chat = app.state.app_state.chat_identity_key(LEG)
        assert f'<a href="/chats/{chat}">Automatic · Accepted</a>' in pages[-1]
        for path in ("/standin", "/standin/events", "/standin/limit"):
            assert (await client.get(path)).status_code == 404


OLD_TABLES = """
CREATE TABLE standin_switch (singleton INTEGER PRIMARY KEY, generation INTEGER);
CREATE TABLE standin_auto (singleton INTEGER PRIMARY KEY, revision INTEGER);
CREATE TABLE standin_limit (singleton INTEGER PRIMARY KEY, hours REAL);
CREATE TABLE standin_seen (chat TEXT, question_key TEXT);
INSERT INTO standin_switch VALUES(1,2); INSERT INTO standin_auto VALUES(1,2);
INSERT INTO standin_limit VALUES(1,0); INSERT INTO standin_seen VALUES('c','q');
"""


async def test_the_data_of_the_one_before_stays_and_still_holds_its_work(tmp_path, monkeypatch):
    """#6997: its tables are not made for a new file, nor dropped or changed in an old one."""
    app, j, _, _ = example(tmp_path, monkeypatch)
    names = "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'standin%'"
    used = {"standin_turns", "standin_targets", "standin_sends"}
    assert {name for (name,) in j.db._query_or_raise(names)} == used
    with sqlite3.connect(j.db.path) as old:
        old.executescript(OLD_TABLES)
        old.execute(
            "INSERT INTO standin_turns VALUES('t',1,?,'c','l','s','[]','','','Expired')",
            (WORK,),
        )
        old.execute(
            "INSERT INTO work_actions(action_id,work_id,action,reserved_at,outcome,result)"
            " VALUES('wc-standin:auto:x#1',?,'wc_standin','2026-12-24','done','{\"big\":true}')",
            (WORK,),
        )
    old.close()
    open_db(str(j.db.path), 30).close()
    rows = [
        j.db._query_or_raise(f"SELECT count(*) FROM {table}")
        for table in ("standin_switch", "standin_auto", "standin_limit", "standin_seen")
        + ("standin_turns",)
    ]
    assert rows == [[(1,)]] * 5
    assert big_choice(j.db, WORK, app.state.config.work_controller)
    async with _client(app) as client:
        [box] = await questions(client)
        assert (await answer(client, box)).status_code == 200


HELD = ("unseen", "answered", "refused", "just closed")


@pytest.mark.parametrize(
    "case",
    [*HELD, "left", "off", "secret", "next box", "late", "in text", "permission", "two chats"]
    + ["epic", "unreadable"],
)
async def test_deck_chat_hears_only_what_the_stand_in_leaves(tmp_path, monkeypatch, case):
    """#6417: no needs-you message and no list row while the stand-in may still answer."""
    app, j, boxes, send = example(tmp_path, monkeypatch)
    asked_at = datetime.now(UTC).timestamp() - (ui.ANSWERING_S + 1 if case == "late" else 1)
    boxes[0] = replace(boxes[0], asked_at=asked_at)
    asked = boxes[0].questions[0].prompt
    # One that is off can still show an old trouble.
    off = case == "off"
    circle = Circle(ui.HELPER_SLUG, "", "", TROUBLE if off else RESTING, "", None, on=not off)
    app.state.helpers = SimpleNamespace(circles=(circle,))
    item = WorkAttention(LEG, "Chat", "waiting", "", True, asked, "question")
    if case == "in text":
        item = replace(item, interaction="")
    elif case == "permission":
        item = replace(item, asks=False, interaction="approval")
    items = (item,)
    if case == "two chats":
        items += (replace(item, session_key="claude_code:test:other"),)
    row = SimpleNamespace(
        card=SimpleNamespace(
            work_id=WORK,
            title="Status page",
            chat_key=LEG,
            attention=items,
            href="/works/7",
            source_label="acme/widgets#7",
            source_url="https://github.com/acme/widgets/issues/7",
        ),
        attention=SimpleNamespace(category="needs_answer", label="Needs answer", reason=asked),
        reason="",
        stopped_at=datetime.now(UTC),
        status=SimpleNamespace(kind="", headline="Needs answer"),
    )
    row.actor = row.card
    overview = SimpleNamespace(
        front=SimpleNamespace(needs_you_works=[row], needs_you=[row]), cards=(), degraded=False,
        open_parents={WORK: "github_issue:acme/widgets#1"},
    )  # fmt: skip
    told, epic_told = [], []
    monkeypatch.setattr(work_view, "tell_asked", lambda _app, stops: epic_told.extend(stops))

    async def deck_chat_hears():
        """What one Works pass tells the deck chat, and whether its list names the Work."""
        told.clear()
        epic_told.clear()
        await service._wake_needs_you(overview)
        assert epic_told == told  # #7058 A7: an epic's chat waits for the stand-in too
        listed, _ = needs_you_rows(overview, skip=await standin_answers(app, overview))
        assert bool(told) == bool(listed)
        assert (service._standin_until is None) == bool(told)
        return bool(told)

    def needs_you(stops, *, quiet, **_):
        told.extend(stop for stop in stops if stop.work_id not in quiet)

    app.state.wake_on = SimpleNamespace(needs_you=needs_you, needs_you_waited=lambda: True)
    service = WorkOverviewService(app)
    service.overview = overview
    if case == "secret":
        boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], secret=True),))
    elif case == "unreadable":
        monkeypatch.setattr(ui, "read_works", lambda app: 1 / 0)
    elif case == "refused":
        send.return_value = InjectResult(False, "gone")
    if case in ("answered", "just closed", "next box", "refused"):
        async with _client(app) as client:
            [box] = await questions(client)
            assert (await answer(client, box)).is_success == (case != "refused")
        send.assert_awaited_once()
    elif case in ("left", "epic"):
        ((t, _),) = (await ui.live_threaded(app)).values()
        advice = Advice(LEFT if case == "left" else "github_issue:acme/widgets#1", "", "why")
        j.db.put_question_advice(t.chat, t.keys[0], advice)
    if case == "just closed":
        boxes[0] = None  # the Works list was read before the answer arrived
    elif case == "next box":
        # A box the stand-in may not take opened right after the one it answered.
        boxes[0] = None
        row.card.attention = (replace(item, question="Which password?"),)
    assert await deck_chat_hears() == (case not in HELD)


async def test_a_question_held_for_the_stand_in_is_looked_at_again_by_itself(tmp_path, monkeypatch):
    """#6417: with nothing else changing, the end of the hold runs a pass."""
    app = _app_with_state(tmp_path)
    app.state.wake_on = SimpleNamespace(needs_you_waited=lambda: True)
    service = WorkOverviewService(app)
    service.DEBOUNCE_S = service.MIN_INTERVAL_S = 0
    ran = asyncio.Event()

    async def refresh():
        assert service._standin_until is None  # spent: a failing pass does not spin
        ran.set()

    monkeypatch.setattr(service, "refresh", refresh)
    service._stale = False
    service.overview = WorkOverview()
    service._standin_until = datetime.now(UTC)
    service.start()
    try:
        await asyncio.wait_for(ran.wait(), 5)
    finally:
        await service.stop()
