"""Owner approval, one continuing chat and recovery, with no paid calls."""

import asyncio
import json
import re
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID
from weakref import WeakSet

import pytest
from starlette.requests import Request
from test_web import _app_with_state, _client

from agentdeck.config import WorkControllerRepository
from agentdeck.models import (
    Capability,
    InjectResult,
    InteractionOption,
    InteractionQuestion,
    PendingInteraction,
)
from agentdeck.question_answer_store import Advice
from agentdeck.standin import Changed, Journal, big_choice
from agentdeck.step_questions import FOR_OWNER_NOTE, advice_for
from agentdeck.web import standin as ui
from agentdeck.web.work_view import (
    WorkOverview,
    WorkOverviewService,
    needs_you_rows,
    standin_answers,
)
from agentdeck.work_controller.store import WorkStore
from agentdeck.work_overview import WorkAttention

real_ask = ui.ask
WORK = "github_issue:acme/widgets#7"
LEG = "claude_code:test:sid1"


def page_left_pass(monkeypatch):
    """Set once the pass a closed page starts has ended; it waits for its reads in a thread."""
    ended = asyncio.Event()
    real = ui.send_small

    async def send_small(app, j):
        try:
            await real(app, j)
        finally:
            ended.set()

    monkeypatch.setattr(ui, "send_small", send_small)
    return ended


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
    asks = []

    async def ask(account, folder, s, prompt, lock):
        asks.append((s, prompt))
        return dict(
            turn=prompt["turn"],
            answers=[
                dict(
                    automatic="small",
                    lines=None,
                    reversible=True,
                    reply="Page only",
                    reason="Avoid an extra message.",
                    evidence="The page already shows the status.",
                )
                for _ in prompt["questions"]
            ],
        )

    monkeypatch.setattr(ui, "ask", ask)
    return app, j, boxes, asks, send


@pytest.mark.parametrize("release", ["leave", "idle", "answered", "manual", "lost"])
async def test_visible_page_holds_only_automatic_delivery(tmp_path, monkeypatch, release):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    state = app.state.app_state
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    j.toggle_auto(1, 0)
    async with _client(app) as client:

        async def report(page, seq, work="", leg="", idle=0):
            response = await client.post(
                "/api/presence",
                json=dict(page=page, seq=seq, work=work, leg=leg, work_idle=idle, chat_idle=idle),
            )
            assert response.status_code == 200

        await report("phone", 1, work=WORK)
        await ui.scan(app, j)
        assert not send.called
        await report("laptop", 1, leg=LEG)
        await report("phone", 3, work=WORK + "0")
        await report("phone", 2, work=WORK)
        await ui.scan(app, j)
        assert not send.called and state.last_operator_input_at is None
        assert ui.report(app, None)["left"] == 1
        assert "Waiting because" in (await client.get("/standin")).text
        row = next(j.turns())
        if release == "manual":
            data = dict(turn=row["id"], previous=row["id"], reply0="Email", note=ui.guidance(app))
            assert (await client.post("/standin", data=data)).status_code == 303
            send.assert_awaited_once()
        elif release == "answered":
            boxes[0] = None

        ended = page_left_pass(monkeypatch)
        task = asyncio.create_task(ui.release_pages(app, j))
        try:
            await asyncio.sleep(0)
            with state.bus.subscribe("page-left") as left:
                if release in ("idle", "lost"):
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
                else:
                    await report("laptop", 3)
                    await report("laptop", 2, leg=LEG)
                await asyncio.wait_for(left.get(), 1)
            await asyncio.wait_for(ended.wait(), 10)
            if release == "answered":
                assert not send.called
            else:
                send.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("auto", [False, True])
async def test_switch_approve_once_correct_and_remember(tmp_path, monkeypatch, auto):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    async with _client(app) as client:
        await ui.scan(app, j)
        page = (await client.get("/standin")).text
        assert not asks and "Off. Every question waits for you." in page
        assert (await client.post("/standin", data={"generation": 0})).status_code == 303
        await ui.scan(app, j)
        await ui.scan(app, Journal(j.db))
        assert len(asks) == 1 and not send.called
        page = await client.get("/standin")
        assert "Approve and send" in page.text and "Page only" in page.text
        (row,) = j.turns()
        t = row["target"]
        assert advice_for(j.db, t.chat, boxes[0], leg=LEG)["r1.0"].work_id == "standin"
        assert not advice_for(j.db, t.chat, boxes[0])
        data = dict(
            turn=row["id"],
            previous=row["id"],
            reply0="Check the page first.",
            note=ui.guidance(app),
        )
        monkeypatch.setattr(ui, "guidance", lambda _: "new reading")
        store = WorkStore(j.db.path)
        assert store.reserve("wc-merge:first", WORK, "wc_merge", {})
        store.settle("wc-merge:first", "done", {})
        if auto:
            j.toggle_auto(1, 0)
            await ui.scan(app, j)
            j.toggle_auto(1, 1)
        else:
            response = await client.post("/standin", data=data)
            assert response.status_code == 303, response.text
            assert send.call_args.kwargs["answers"]["r1.0"] == [
                "Check the page first.\n\n" + data["note"]
            ]
        assert (await client.post("/standin", data=data)).status_code == 409
        assert send.call_count == 1
        (row,) = j.turns()
        assert row["sends"][0]["status"] == "Accepted"
        outcome = "Answered by the stand-in" if auto else "You changed its answer"
        assert ui.report(app, None)["rows"][0]["outcome"] == outcome
        from starlette.responses import Response

        from agentdeck.web import routes_works

        messages = []
        receipts = []

        async def message(request, work_id):
            receipts.append(request.state.standin_delivery)
            if len(receipts) == 1:
                return Response(status_code=409, headers={"X-AgentDeck-Action-State": "refused"})
            messages.append((work_id, dict(await request.form())))
            return Response(status_code=202, headers={"X-AgentDeck-Action-State": "queued"})

        monkeypatch.setattr(routes_works, "work_message", message)
        data = dict(
            turn=row["id"],
            previous=row["sends"][0]["operation"],
            correction="No email please",
            post_to_issue="yes",
        )
        refused = await client.post("/standin", data=data)
        assert refused.status_code == 409 and "No email please</textarea>" in refused.text
        last = next(j.turns())["sends"][-1]
        assert last["status"] == "Refused"
        data["previous"] = last["operation"]
        assert (await client.post("/standin", data=data)).status_code == 303
        assert (await client.post("/standin", data=data)).status_code == 409
        op, notice = receipts[-1]
        assert next(j.turns())["sends"][-1]["status"] == "Pending"
        store.store_ready(WORK, LEG, {}, 0, frozenset(), "before delivery", previous=0)
        seq = store.ready(WORK).seq
        from agentdeck.work_controller.store import Refused

        with pytest.raises(Refused, match="new Ready"):
            store.press_merge(WORK, seq, offered=True)
        from test_inject import InjectConfig, _BlockingProvider, _drain

        from agentdeck.inject import InjectionService

        queue = InjectionService(InjectConfig(enabled=True), on_change=lambda _: None)
        provider = _BlockingProvider()
        session = replace(
            app.state.app_state.sessions[LEG], capabilities=frozenset({Capability.INJECT})
        )
        account = next(a for a in app.state.accounts if a.key == session.account_key)
        assert (await queue.start(account, session, provider, "first")).accepted
        assert (
            await queue.start(
                account, session, provider, "test", client_action_id=op, delivery_notice=notice
            )
        ).accepted
        assert next(j.turns())["sends"][-1]["status"] == "Pending"
        provider.release.set()
        await _drain(queue, LEG)
        assert provider.messages == ["first", "test"]
        assert next(j.turns())["sends"][-1]["status"] == "Accepted"
        with pytest.raises(Refused, match="new Ready"):
            store.press_merge(WORK, seq, offered=True)
        store.close()
        assert messages == [(WORK, dict(message=ui.correction_prefix(row) + "No email please"))]
        boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], id="r2.0"),))
        await ui.scan(app, j)
        assert asks[-1][0].session == asks[0][0].session and asks[-1][0].started
        assert asks[-1][1]["corrections"][0]["corrected"] == "No email please"


def complete(j, boxes):
    store = WorkStore(j.db.path)
    assert store.complete(WORK, 0, {}, issue_closed=True)
    store.close()
    boxes[0] = replace(boxes[0], asked_at=datetime.now(UTC).timestamp() + 1)


@pytest.mark.parametrize("case", ["small", "owner", "answered", "approved", "gone", "removed"])
async def test_completed_follow_up(tmp_path, monkeypatch, case):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    complete(j, boxes)
    fresh = boxes[0]
    at = j.db._query_or_raise("SELECT at FROM work_lifecycle WHERE event='completed'")[0][0]
    for stamp in (0, fresh.asked_at - 60, datetime.fromisoformat(at).timestamp(), float("inf")):
        boxes[0] = replace(fresh, asked_at=stamp)
        await ui.scan(app, j)
    assert not asks
    boxes[0] = fresh
    suggest = ui.ask

    async def ask(*args):
        reply = await suggest(*args)
        if case == "owner":
            reply["answers"][0]["owner_only"] = True
        if case == "gone":
            boxes[0] = None
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    await ui.scan(app, j)
    (row,) = j.turns()
    t = row["target"]
    if case == "answered":
        from agentdeck.question_answer_store import NewClaim

        j.db.claim_answers(t.chat, {t.keys[0]: NewClaim("plain", "Email")})
    elif case == "removed":
        with j.write() as c:
            c.execute("DELETE FROM work_lifecycle")
    elif case == "approved":
        await ui.deliver(
            Request({"type": "http", "app": app, "headers": []}), j, row, ui.suggested(row)
        )
    j.toggle_auto(1, 0)
    await ui.scan(app, j)
    await ui.scan(app, j)
    if case == "owner":
        async with _client(app) as client:
            assert "Left for you" in (await client.get("/standin")).text
    if case in ("small", "approved"):
        send.assert_called_once()
        assert "reopen the issue" in send.call_args.kwargs["answers"]["r1.0"][0]
    else:
        send.assert_not_called()


async def test_active_chat_takes_precedence_over_history(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    state = app.state.app_state
    chat = state.chat_identity_key(LEG)
    complete(j, boxes)
    store = WorkStore(j.db.path)
    other = "github_issue:acme/widgets#8"
    store.record_started(other, "next", LEG, chat)
    store.close()
    # Both starts are explicit joins, so the destination is ambiguous.
    assert len(state.work_projection().works_chat_joined(chat)) == 2
    assert not ui.live(app)
    # When only the running Work is joined, historical starts cannot displace it.
    from agentdeck.work import WorkRef

    joined = SimpleNamespace(works_chat_joined=lambda _: (WorkRef.from_work_id(other),))
    monkeypatch.setattr(state, "work_projection", lambda **_: joined)
    ((target, _),) = ui.live(app).values()
    assert target.work_id == other
    monkeypatch.setattr(state, "chat_reachable_leg_key", lambda _: None)
    assert not ui.live(app)


@pytest.mark.parametrize("reopen", [False, True])
async def test_completion_between_reservation_and_claim(tmp_path, monkeypatch, reopen):
    from agentdeck.question_answer_store import NewClaim

    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    (row,) = j.turns()
    t = row["target"]
    store = WorkStore(j.db.path)
    seq = store.lifecycle(WORK)[-1].seq
    op = j.begin(row, row["id"], {"lifecycle": seq, "asked_at": 0.0})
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


async def test_secret_sibling_ordinary_chat_and_stale_suggestion(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    box = boxes[0]
    for bad in (
        replace(box, kind="permission"),
        replace(box, kind="form"),
        replace(box, decisions=("accept",)),
        replace(
            box, questions=box.questions + (replace(box.questions[0], secret=True, id="secret"),)
        ),
    ):
        boxes[0] = bad
        await ui.scan(app, j)
    boxes[0] = box
    with j.write() as c:
        c.execute("UPDATE work_lifecycle SET event='completed'")
    await ui.scan(app, j)
    assert not asks and not list(j.turns())
    with j.write() as c:
        c.execute("UPDATE work_lifecycle SET event='started'")
    await ui.scan(app, j)
    (row,) = j.turns()
    t = row["target"]
    boxes[0] = replace(box, questions=(replace(box.questions[0], prompt="Different?"),))
    assert not await ui.current(app, t)
    boxes[0] = box
    j.toggle(1, "")
    j.toggle(2, "")
    with pytest.raises(Changed):
        j.begin(row, row["id"], {"lifecycle": 1})
    await ui.scan(app, j)
    assert len(asks) == 1 and not send.called
    assert not advice_for(j.db, t.chat, box, leg=LEG)


@pytest.mark.parametrize("case", ["epic", "uncertain", "refused", "competing"])
async def test_delivery(tmp_path, monkeypatch, case):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    (row,) = j.turns()
    t = row["target"]
    if case == "epic":
        j.db.put_question_advice(t.chat, t.keys[0], Advice(WORK, "Email", "because"))
        assert advice_for(j.db, t.chat, boxes[0], leg=LEG)["r1.0"].option == "Email"
    elif case == "competing":
        from agentdeck.question_answer_store import NewClaim

        j.db.claim_answers(t.chat, {t.keys[0]: NewClaim("plain", "Page only")})
    else:
        send.return_value = InjectResult(False, write_uncertain=case == "uncertain")
    async with _client(app) as client:
        data = dict(turn=row["id"], previous=row["id"], reply0="Page only", note=ui.guidance(app))
        response = await client.post("/standin", data=data)
        assert response.status_code in (409, 422, 504)
        assert (await client.post("/standin", data=data)).status_code == 409
    outcomes = j.db._query_or_raise("SELECT outcome FROM work_actions WHERE action='wc_standin'")
    if case in ("epic", "competing"):
        assert not send.called and not outcomes
    else:
        assert outcomes == [("failed" if case == "refused" else None,)] and send.call_count == 1


@pytest.mark.parametrize("independent", [True, False])
async def test_multiple_questions(tmp_path, monkeypatch, independent):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    first = boxes[0].questions[0]
    second = replace(first, id="r2.0", prompt="And where else?")
    boxes[0] = replace(boxes[0], questions=(first, second), dismissible=independent)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    assert not send.called
    rows = list(j.turns())
    assert len(rows) == len(asks) == (2 if independent else 1)
    row = rows[-1]
    data = dict(turn=row["id"], previous=row["id"], reply0="Page only", note=ui.guidance(app))
    async with _client(app) as client:
        if not independent:
            assert (await client.post("/standin", data=data)).status_code == 409
            assert not send.called
            data["reply1"] = "Email"
        response = await client.post("/standin", data=data)
        assert response.status_code == 303, response.text
        assert set(send.call_args.kwargs["answers"]) == (
            {"r1.0"} if independent else {"r1.0", "r2.0"}
        )
        if independent:
            boxes[0] = replace(boxes[0], id="questions-2", questions=(second,))
            assert await ui.current(app, rows[0]["target"]) == boxes[0]


@pytest.mark.parametrize("independent", [True, False])
@pytest.mark.parametrize(
    "case",
    [
        "small",
        "uncertain",
        "refused",
        "owner",
        "unmarked",
        "legacy",
        "joined",
        "left",
        "reworded",
        "answered",
    ],
)
@pytest.mark.parametrize("completed", [False, True])
async def test_automatic_box(tmp_path, monkeypatch, case, independent, completed):
    """A box with several questions is sent once and whole, or left to the owner whole."""
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    if completed:
        complete(j, boxes)
    first = boxes[0].questions[0]
    second = replace(first, id="r1.1", prompt="And where else?")
    boxes[0] = replace(boxes[0], questions=(first, second), dismissible=independent)
    suggest = ui.ask

    async def ask(*args):
        reply = await suggest(*args)
        if args[3]["questions"][-1]["id"] == second.id:
            last = reply["answers"][-1]
            if case == "owner":
                last["owner_only"] = True
            elif case == "unmarked":
                del last["automatic"]
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    rows = list(j.turns())
    if case in ("joined", "left", "reworded"):
        changed = {
            "joined": (first, second, replace(first, id="r2.0", prompt="Third?")),
            "left": (first,),
            "reworded": (first, replace(second, prompt="Changed?")),
        }[case]
        boxes[0] = replace(boxes[0], id="questions-2", questions=changed)
    elif case == "legacy":
        with j.write() as c:
            c.execute("UPDATE standin_turns SET advice=json_remove(advice, '$[0].lines')")
    elif case == "answered":
        from agentdeck.question_answer_store import NewClaim

        t = rows[-1]["target"]
        j.db.claim_answers(t.chat, {t.keys[0]: NewClaim("plain", "Email")})
    elif case in ("uncertain", "refused"):
        send.return_value = InjectResult(False, write_uncertain=case == "uncertain")
    j.toggle_auto(1, 0)
    state = app.state.app_state
    state.report_page("phone", 1, "", LEG, 0)
    await ui.scan(app, j)
    assert not send.called
    state.report_page("phone", 2, "", LEG + "other", 0)
    await ui.scan(app, j)
    await ui.scan(app, Journal(j.db))
    outcomes = j.db._query_or_raise("SELECT outcome FROM work_actions WHERE action='wc_standin'")
    if case not in ("small", "uncertain", "refused"):
        assert not send.called and not outcomes
        return
    assert send.call_count == 1
    answers = send.call_args.kwargs["answers"]
    assert answers["r1.0"] == ["Page only"]
    assert answers["r1.1"][0].startswith("Page only\n\nAll answers in this box are automatic")
    outcome, status = {
        "small": ("done", "Accepted"),
        "uncertain": (None, "Sending"),
        "refused": ("failed", "Refused"),
    }[case]
    assert outcomes == [(outcome,)]
    rows = list(j.turns())
    assert len(rows) == (2 if independent else 1)
    assert {row["status"] for row in rows} == {"Automatic"}
    assert [s["status"] for row in rows for s in row["sends"]] == [status] * len(rows)
    async with _client(app) as client:
        assert (await client.get("/standin")).text.count("Automatic reply") == len(rows)


@pytest.mark.parametrize(
    "case", ["save", "concurrent", "long", "invalid", "no source", "old habit", "failed"]
)
async def test_owner_lessons(tmp_path, monkeypatch, case):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    t = next(j.turns())["target"]
    answer = "Always show status on the page."
    with j.write() as c:
        for i, (text, digest) in enumerate(
            [
                (ui.DISMISSED, "x"),
                ("(Voice mode: they picked no option. They said: Wait.)", "x"),
                ("Page only" + FOR_OWNER_NOTE + "acme/widgets#1.)", "x"),
                ("Page only", "wc-standin:auto:1"),
                ("Page only", "wc-standin:2"),
                (answer, "direct"),
            ]
        ):
            key = t.keys[0] if i == 5 else str(i)
            if i != 5:
                c.execute("INSERT INTO standin_targets VALUES(?,?,?)", (t.chat, key, "past"))
            c.execute(
                "INSERT INTO question_answer_claims VALUES(?,?,?,?,?,?,?,?)",
                (
                    t.chat,
                    key,
                    digest,
                    text,
                    datetime.now(UTC).isoformat(),
                    "Where?",
                    "id",
                    "unknown" if i in (3, 4) else "owner_form",
                ),
            )

    path = Path(j.db.path).parent / "standin" / "notes.md"
    path.write_text("Old line\nKeep this\n")
    suggest = ui.ask

    studies = []

    async def ask(*args):
        new = {"long": "a" * 4000, "invalid": "two\nlines"}.get(case, answer)
        edit = dict(source=2 if case == "no source" else 1, old="Old line", new=new)
        if args[5:]:
            assert args[5:] == (ui.LEARN, ui.LEARN_FORM)
            assert UUID(args[2].session) != UUID(j.switch().session)
            studies.append(args[3])
            if case == "failed":
                raise TimeoutError
            if case == "concurrent":
                path.write_text("My edit")
            return dict(edit=None if case == "old habit" else edit)
        await suggest(*args)
        if len(asks) == 2:
            raise TimeoutError
        bare = dict(reply="Check the cost", owner_only=True, reason="Payment", evidence="Invoice")
        # The never-ending chat can still add the field its older rules asked for.
        return dict(turn=args[3]["turn"], answers=[bare], edit=edit)

    monkeypatch.setattr(ui, "ask", ask)
    for i in range(3):
        boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], id=f"new{i}"),))
        await ui.scan(app, Journal(j.db))
    new = [dict(question="Where?", answer=answer)]
    assert asks[1][1]["owner_answers"] == asks[2][1]["owner_answers"] == new
    # A failed look is repeated with the next question. Any other answer is read once.
    assert asks[3][1]["owner_answers"] == (new if case == "failed" else [])
    study = dict(notes="Old line\nKeep this\n", owner_answers=[dict(new[0], picked=[])])
    assert studies == [study] * (2 if case == "failed" else 1)
    expected = {"save": answer + "\nKeep this\n", "concurrent": "My edit"}.get(
        case, "Old line\nKeep this\n"
    )
    assert asks[3][1]["notes"] == path.read_text() == expected
    if case == "save":
        assert path.with_suffix(".previous").read_text() == "Old line\nKeep this\n"
    assert list(j.turns())[1]["advice"][0]["owner_only"] and not send.called
    path.unlink()
    boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], id="more"),))
    await ui.scan(app, j)
    assert asks[-1][1]["notes"] == "" and not path.exists()


@pytest.mark.parametrize(
    "answer,picked,words",
    [
        ("Close it (Recommended)", None, None),
        ("Close it; Close it (Recommended)", None, None),
        ("None of these; Show me first", ["None of these"], "Show me first"),
        ("Show me first", [], "Show me first"),
        ("Close it later", [], "Close it later"),
        ("Wait; then ask; Why?", [], "Wait; then ask; Why?"),
    ],
)
def test_only_the_owners_own_words_teach(answer, picked, words):
    labels = ["Close it", "Close it (Recommended)", "None of these", ""]
    questions = json.dumps([dict(options=[dict(label=x) for x in labels])])
    found = list(ui.own_words([("chat", "key", "Close?", answer, questions)]))
    assert found == ([dict(question="Close?", picked=picked, answer=words)] if words else [])


async def test_a_click_teaches_nothing_and_is_read_once(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    t = next(j.turns())["target"]
    with j.write() as c:
        c.execute(
            "INSERT INTO question_answer_claims VALUES(?,?,?,?,?,?,?,?)",
            (t.chat, t.keys[0], "x", "Page only", "2026-12-29", "Where?", "id", "owner_form"),
        )
    boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], id="new"),))
    await ui.scan(app, j)
    # The model is not asked what a click shows.
    assert len(asks) == 2 and asks[1][1]["owner_answers"][0]["answer"] == "Page only"
    assert not (Path(j.db.path).parent / "standin" / "notes.md").exists()
    assert not ui.lessons(j)


def test_notes_add_remove_and_bare_answer(tmp_path):
    app = _app_with_state(tmp_path)
    j = Journal(app.state.control_db)
    path = tmp_path / "notes.md"
    for i, (old, new) in enumerate([("", "One"), ("", "Two"), ("One", "")]):
        ui.learn(j, [("c", str(i))], path, ui.read_notes(path), dict(source=1, old=old, new=new))
    assert path.read_text() == "Two\n"
    assert path.with_suffix(".previous").read_text() == "One\nTwo\n"
    bare = dict(reply="Check first", reason="Money", evidence="Fee", owner_only=True)
    with pytest.raises(ValueError):
        ui.parse(bare, "turn", SimpleNamespace(questions=[{}, {}]))
    with pytest.raises(ValueError):
        ui.parse(dict(turn="other", answers=[bare]), "turn", SimpleNamespace(questions=[{}]))
    # One flat answer, with this turn's id or none. Another turn's is refused.
    one = SimpleNamespace(questions=[{"options": [], "prompt": "Pay?"}])
    for flat in (bare, dict(bare, turn="turn")):
        assert ui.parse(dict(flat), "turn", one) == [bare]
    with pytest.raises(ValueError):
        ui.parse(dict(bare, turn="other"), "turn", one)


async def test_restart_after_reservation(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    (target, _) = next(iter(ui.live(app).values()))
    assert j.reserve(j.switch(), target)
    await ui.scan(app, Journal(j.db))
    assert next(j.turns())["status"] == "Interrupted"
    assert not asks and not send.called


async def test_private_cli_resumes_only_saved_identity(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    s = j.switch()
    root = tmp_path / "fake"
    root.mkdir()
    (root / ".credentials.json").touch()
    folder = tmp_path / "standin"
    folder.mkdir()
    proc = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(
            return_value=(
                json.dumps(dict(session_id=s.session, result="```json\nnull\n```")).encode(),
                None,
            )
        ),
    )
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(ui.asyncio, "create_subprocess_exec", spawn)
    with (folder / "test.lock").open("w") as lock:
        for started in (False, True):
            reply = await real_ask(
                SimpleNamespace(root=root), folder, replace(s, started=started), {}, lock
            )
            assert reply is None
            # A resumed chat ignores a new system prompt, so the rules go with each turn.
            assert json.loads(proc.communicate.call_args.args[0])["rules"] == ui.SYSTEM
            args, kw = spawn.call_args
            assert args[args.index("--resume" if started else "--session-id") + 1] == s.session
            assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
            assert json.loads(args[args.index("--json-schema") + 1]) == ui.REPLY_FORM
            assert kw["cwd"] == folder and kw["pass_fds"] == (lock.fileno(),)
            assert kw["env"]["HOME"] == str(folder)

        async def decode(text):
            proc.communicate.return_value = (
                json.dumps(dict(session_id=s.session, result=text)).encode(),
                None,
            )
            return await real_ask(SimpleNamespace(root=root), folder, s, {}, lock)

        for extra in ['"edit":1,"edit":2', '"edit":{"new":"a","new":"b"}']:
            assert await decode('{"reply":"ok",' + extra + "}") == {"reply": "ok"}
        with pytest.raises(ValueError, match="Duplicate"):
            await decode('{"answers":[{"reply":"ok","reply":"no"}]}')

        # The CLI gave up on the form: an error with no result is no reply (#6573).
        proc.communicate.return_value = (
            json.dumps(dict(session_id=s.session, is_error=True)).encode(),
            None,
        )
        with pytest.raises(ValueError, match="no response"):
            await real_ask(SimpleNamespace(root=root), folder, s, {}, lock)

        proc.communicate.return_value = (
            json.dumps(dict(session_id=s.session, result='{"edit":null}')).encode(),
            None,
        )
        monkeypatch.setattr(ui, "ask", real_ask)
        monkeypatch.setattr(ui, "uuid4", lambda: s.session)
        row = ("chat", "key", "Which?", "Keep it short", None)
        await ui.study(SimpleNamespace(root=root, key="a"), folder, j, [row], "", lock)
        args = spawn.call_args.args
        assert json.loads(args[args.index("--json-schema") + 1]) == ui.LEARN_FORM


def test_the_fixed_form_is_the_one_the_deck_reads():
    """Every answer the CLI lets through has fields ``parse`` takes (#6573)."""
    assert ui.REPLY_FORM["required"] == ["turn", "answers"]
    owner, answer = ui.REPLY_FORM["properties"]["answers"]["items"]["anyOf"]
    values = dict.fromkeys(("reply", "reason", "evidence"), "Pick A") | dict(
        owner_only=True, reversible=True, automatic="big", lines=None
    )
    one = SimpleNamespace(questions=[{"options": [], "allow_other": True, "prompt": "Which?"}])

    def read(names, **extra):
        reply = {name: values[name] for name in names} | extra
        return ui.parse({"turn": "t", "answers": [reply]}, "t", one)[0]

    assert read(owner["required"])["owner_only"] is True
    assert read(answer["required"])["automatic"] is True
    assert not read(answer["required"], automatic=None).get("automatic")
    compare = dict(option="Pick B", how="switch")
    assert answer["properties"].keys() - answer["required"] == {"compare"}
    assert answer["properties"]["compare"]["required"] == list(compare)
    assert read(answer["required"], compare=compare)["compare"] == compare


@pytest.mark.parametrize(
    "marks,reply,approve",
    [
        ({"owner_only": True}, "Check the cost first", False),
        # The model forgot every mark, or gave one that does not let the answer go (#6313).
        ({}, "Check the cost first", False),
        ({"reversible": True}, "Check the cost first", False),
        ({"reversible": True, "automatic": "plan", "lines": 4}, "Check the cost first", False),
        ({}, "Page only", True),
        ({"reversible": True, "automatic": "plan", "lines": 4}, "Page only", True),
    ],
)
async def test_failed_first_launch_and_owner_advice(tmp_path, monkeypatch, marks, reply, approve):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    suggest = ui.ask
    monkeypatch.setattr(ui, "ask", AsyncMock(side_effect=FileNotFoundError()))
    await ui.scan(app, j)
    assert not j.switch().started
    boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], id="second"),))

    async def personal(*args):
        answer = await suggest(*args)
        answer["answers"] = [dict(reply=reply, reason="Money", evidence="Fee", **marks)]
        return answer

    monkeypatch.setattr(ui, "ask", personal)
    await ui.scan(app, j)
    assert not asks[-1][0].started and j.switch().started
    row = next(j.turns())
    async with _client(app) as client:
        page = (await client.get("/standin")).text
        assert reply in page and ("Approve and send" in page) == approve
        if approve:
            return
        data = dict(turn=row["id"], previous=row["id"], reply0="Yes", note=ui.guidance(app))
        assert (await client.post("/standin", data=data)).status_code == 409
        assert not send.called


@pytest.mark.parametrize(
    "case", ["waiting", "new", "uncertain", "changed", "off", "main", "missing", "claimed"]
)
async def test_automatic(tmp_path, monkeypatch, case):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    assert j.automatic() == 0
    if case != "new":
        await ui.scan(app, j)
        assert not send.called
    async with _client(app) as client:
        data = {"generation": 1, "revision": 0}
        assert (await client.post("/standin", data=data)).status_code == 303
        assert (await client.post("/standin", data=data)).status_code == 409
        if case == "changed":
            boxes[0] = replace(
                boxes[0], questions=(replace(boxes[0].questions[0], prompt="Changed?"),)
            )
        elif case == "claimed":
            from agentdeck.question_answer_store import NewClaim

            t = next(j.turns())["target"]
            j.db.claim_answers(t.chat, {t.keys[0]: NewClaim("plain", "Email")})
        elif case == "uncertain":
            send.return_value = InjectResult(False, write_uncertain=True)
        elif case in ("off", "main"):
            original = ui._answer_interaction

            async def stop(*args, **kwargs):
                if case == "off":
                    j.toggle_auto(1, 1)
                else:
                    j.toggle(1, "")
                return await original(*args, **kwargs)

            monkeypatch.setattr(ui, "_answer_interaction", stop)
        elif case == "missing":
            with j.write() as c:
                c.execute("DELETE FROM standin_auto")
            await ui.scan(app, j)
            assert not send.called
            return
        await ui.scan(app, Journal(j.db))
        await ui.scan(app, Journal(j.db))
        if case in ("off", "main", "changed", "claimed"):
            assert not send.called
            if case in ("off", "main"):
                assert not j.automatic() % 2
            return
        assert send.call_count == 1
        text = send.call_args.kwargs["answers"]["r1.0"][0]
        assert text.startswith("Page only\n\nAutomatic")
        assert "Owner-approved" not in text
        assert "Automatic reply" in (await client.get("/standin")).text
        assert j.db._query_or_raise(
            "SELECT outcome FROM work_actions WHERE action='wc_standin'"
        ) == [(None if case == "uncertain" else "done",)]


@pytest.mark.parametrize(
    "classification,allowed",
    [
        ({"automatic": "plan", "lines": 12}, True),
        ({"automatic": "plan", "lines": 200}, True),
        ({"automatic": "plan", "lines": 201}, True),
        ({"automatic": "plan", "lines": 1000}, True),
        ({"automatic": "plan", "lines": 1001}, False),
        ({"automatic": "plan"}, False),
        ({"automatic": "small", "lines": 1000}, True),
        ({"automatic": "small", "lines": "2170"}, False),
        ({"automatic": "small"}, False),
        ({"automatic": "small", "owner_only": True}, False),
        ({}, False),
    ],
)
async def test_plan(tmp_path, monkeypatch, classification, allowed):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    j.toggle_auto(1, 0)
    first = boxes[0].questions[0]
    boxes[0] = replace(
        boxes[0],
        questions=(
            replace(
                first,
                id="plan",
                prompt=f"Approve the {int(classification.get('lines', 0)):,}-line plan?",
                options=(),
            ),
        ),
        dismissible=False,
    )
    suggest = ui.ask

    async def plan(*args):
        reply = await suggest(*args)
        reply["answers"][0] = dict(
            reversible=True,
            reply="Approve",
            reason="Easy to undo",
            evidence="Local only",
            **classification,
        )
        return reply

    monkeypatch.setattr(ui, "ask", plan)
    await ui.scan(app, j)
    assert send.called == allowed
    if allowed:
        assert send.call_args.kwargs["answers"]["plan"][0].startswith("Approve\n")
        assert big_choice(j.db, WORK, app.state.config.work_controller) == (
            classification["automatic"] == "plan" and classification["lines"] > 200
        )


@pytest.mark.parametrize("kind,lines", [("plan", 2000), ("small", 2170), ("big", 2170)])
@pytest.mark.parametrize("hours", [-1, 0, 1, None, "failed"])
async def test_large_answer(tmp_path, monkeypatch, kind, lines, hours):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    j.toggle_auto(1, 0)
    first = boxes[0].questions[0]
    large = replace(first, prompt=f"Page only takes {lines:,} changed lines. Proceed?")
    boxes[0] = replace(boxes[0], questions=(replace(first, id="small"), large))
    gap = SimpleNamespace(hours=-1)

    def usage(*_):
        if gap and gap.hours == "failed":
            raise ValueError
        return gap

    monkeypatch.setattr("agentdeck.web.render.usage_gap", usage)
    suggest = ui.ask

    async def ask(*args):
        nonlocal gap
        reply = await suggest(*args)
        if args[3]["questions"][0]["id"] == first.id:
            assert args[3]["separate_allowed"]
            reply["answers"][0].update(automatic=kind, lines=lines)
            gap = None if hours is None else SimpleNamespace(hours=hours)
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    await ui.scan(app, j)
    if hours != -1:
        assert not send.called and not big_choice(j.db, WORK, app.state.config.work_controller)
        async with _client(app) as client:
            page = (await client.get("/standin")).text
        assert "Left for you" in page and "until token pressure is below" in page
        gap = SimpleNamespace(hours=-1)
        await ui.scan(app, Journal(j.db))
    assert len(asks) == 2 and send.call_count == 1
    assert set(send.call_args.kwargs["answers"]) == {"small", first.id}
    assert big_choice(j.db, WORK, app.state.config.work_controller)


@pytest.mark.parametrize(
    "fields,hours,sent,says",
    [
        ({}, -30, True, ""),
        ({"compare": {"option": "Email", "how": "switch"}}, 5, True, "switch between the"),
        ({"compare": {"option": "Email", "how": "separate"}}, -30, True, "a second version"),
        # No spare usage, or unknown: the pick goes alone.
        ({"compare": {"option": "Email", "how": "separate"}}, 0, True, ""),
        ({"compare": {"option": "Email", "how": "separate"}}, None, True, ""),
        # Not something to compare: the owner answers.
        ({"compare": {"option": "SMS", "how": "switch"}}, -30, False, ""),
        ({"compare": {"option": "Page only", "how": "switch"}}, -30, False, ""),
        ({"compare": {"option": "Email", "how": "both"}}, -30, False, ""),
        ({"compare": "Email"}, -30, False, ""),
        ({"automatic": "small", "compare": {"option": "Email", "how": "switch"}}, -30, False, ""),
        ({"owner_only": True}, -30, False, ""),
        ({"reversible": False}, -30, False, ""),
    ],
)
@pytest.mark.parametrize("siblings", [False, True])
@pytest.mark.parametrize("completed", [False, True])
async def test_big_choice(tmp_path, monkeypatch, fields, hours, sent, says, siblings, completed):
    """A big choice is sent, marks the Work for a Merge press, and may name one alternative."""
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    if completed:
        complete(j, boxes)
    first = boxes[0].questions[0]
    if siblings:  # A small question first: the box is still big.
        small = replace(first, id="r0.0", prompt="Which heading?")
        boxes[0] = replace(boxes[0], questions=(small, first))
    gap = None if hours is None else SimpleNamespace(hours=hours)
    monkeypatch.setattr("agentdeck.web.render.usage_gap", lambda *_: gap)
    suggest = ui.ask

    async def ask(*args):
        reply = await suggest(*args)
        if args[3]["questions"][0]["id"] == first.id:
            reply["answers"][0].update({"automatic": "big", **fields})
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    j.toggle(0, "claude_code:test")
    j.toggle_auto(1, 0)
    limits = []
    for limit in (-1000.0, 1000.0, 0.0):  # the owner's (#6496); the last is the default
        j.set_limit(limit)
        limits.append(ui.separate_allowed(app))
    assert limits == [False, hours is not None, hours is not None and hours < 0]
    await ui.scan(app, j)
    assert asks[0][1]["separate_allowed"] is (hours is not None and hours < 0)
    assert send.called == sent == big_choice(j.db, WORK, app.state.config.work_controller)
    if not sent:
        return
    text = send.call_args.kwargs["answers"][first.id][0]
    assert text.startswith("Page only\n\n") and ui.BIG in text
    assert ("“Email”" in text) == bool(says) and says in text
    async with _client(app) as client:
        page = (await client.get("/standin")).text
    assert "being built, then waits for your Merge" in page and (
        "Asked to build to compare" in page
    ) == bool(says)


@pytest.mark.parametrize("how", ["switch", "separate"])
@pytest.mark.parametrize("independent", [False, True])
@pytest.mark.parametrize("hold", [True, False])
async def test_one_send_compares_one_question(tmp_path, monkeypatch, how, independent, hold):
    """Two big questions in a box, both with another option: two versions at most."""
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    first = boxes[0].questions[0]
    app.state.config.work_controller.repositories = [
        WorkControllerRepository(repository="Acme/Widgets", standin_hold=hold)
    ]
    second = replace(first, id="r1.1", prompt="And where else?")
    boxes[0] = replace(boxes[0], questions=(first, second), dismissible=independent)
    monkeypatch.setattr("agentdeck.web.render.usage_gap", lambda *_: SimpleNamespace(hours=-30))
    suggest = ui.ask

    async def ask(*args):
        reply = await suggest(*args)
        for a in reply["answers"]:
            a.update(automatic="big", compare={"option": "Email", "how": how})
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    j.toggle(0, "claude_code:test")
    j.toggle_auto(1, 0)
    await ui.scan(app, j)
    text = send.call_args.kwargs["answers"][second.id][0]
    assert "standin_hold" not in asks[0][1]
    assert "standin_hold" not in ui.SYSTEM
    assert ("Merge press" in text) == hold
    assert text.count("also build “Email”") == int(hold) == text.count(f"For “{first.prompt}”")
    async with _client(app) as client:
        page = (await client.get("/standin")).text
    assert page.count("Asked to build to compare") == int(hold)
    assert ("Exception for Acme/Widgets" in page) != hold
    assert ("then waits for your Merge" in page) == hold


@pytest.mark.parametrize("compare", [False, True])
@pytest.mark.parametrize("reply", ["Page only", "Email"])
async def test_owner_approved_big_choice_waits_only_to_compare(
    tmp_path, monkeypatch, compare, reply
):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    suggest = ui.ask

    async def ask(*args):
        answer = await suggest(*args)
        answer["answers"][0]["automatic"] = "big"
        if compare:
            answer["answers"][0]["compare"] = {"option": "Email", "how": "switch"}
        return answer

    monkeypatch.setattr(ui, "ask", ask)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    row = next(j.turns())
    data = dict(ui.suggested(row), turn=row["id"], reply0=reply)
    async with _client(app) as client:
        assert ("Would also build to compare" in (await client.get("/standin")).text) == compare
        assert (await client.post("/standin", data=data)).status_code == 303
        page = (await client.get("/standin")).text
    held = compare and reply == "Page only"
    text = send.call_args.kwargs["answers"]["r1.0"][0]
    assert ui.BIG not in text
    assert (
        (ui.HELD in text)
        == ("“Email”" in text)
        == held
        == big_choice(j.db, WORK, app.state.config.work_controller)
    )
    assert ("Asked to build to compare" in page) == ("then waits for your Merge" in page) == held


async def test_card_and_page_say_what_became_of_each_question(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    question = boxes[0].questions[0]
    controller = SimpleNamespace(owner_blockers=())
    card = SimpleNamespace(work_id=WORK, title="Status page", controller=controller)
    app.state.work_overview = SimpleNamespace(overview=WorkOverview(cards=(card,)))
    fields = {}
    suggest = ui.ask

    async def ask(*args):
        reply = await suggest(*args)
        reply["answers"][0].update(fields)
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    request = Request({"type": "http", "app": app, "headers": []})

    def said():
        """The button's line and its three numbers, then the newest question's fate."""
        app.state.app_state.bus.publish("works")
        html = ui.render_card(request)
        title = re.search(r'title="Stand-in: ([^"]*) \((.*?)\)"', html)
        line, numbers = title[1], [int(n) for n in re.findall(r"\d+", title[2])]
        assert re.findall(r'hp-count">(\d+)<', html) == [str(n) for n in numbers[:1] if n]
        rows = ui.report(app, app.state.work_overview.overview)["rows"]
        return line, numbers, rows[0]["outcome"] if rows else ""

    def asks_next(n):
        boxes[0] = replace(boxes[0], questions=(replace(question, id=f"r{n}.0"),))

    def answered(text):
        t = next(j.turns())["target"]
        with j.write() as c:
            c.execute(
                "INSERT INTO question_answer_claims (chat_id,question_key,answer_digest,answer,"
                "claimed_at) VALUES (?,?,'x',?,?)",
                (t.chat, t.keys[0], text, datetime.now(UTC).isoformat()),
            )

    assert said() == ("Off. Every question waits for you.", [0, 0, 0], "")
    j.toggle(0, "claude_code:test")
    assert said() == ("On. No answers yet.", [0, 0, 0], "")
    await ui.scan(app, j)
    assert said()[1:] == ([1, 0, 0], "Left for you")
    for text, outcome in (
        ("Page only", "You picked the same"),
        ("Email", "You picked something else"),
        (ui.DISMISSED, "Closed without an answer"),
        ("Page only" + FOR_OWNER_NOTE + "acme/widgets#1.)", "Answered by the epic's chat"),
    ):
        answered(text)
        assert said()[1:] == ([0, 0, 0], outcome)
        assert ui.report(app, None)["rows"][0]["answer"] in ("Page only", "Email", "")
        async with _client(app) as client:  # The advice stays readable afterwards.
            assert "Avoid an extra message." in (await client.get("/standin")).text
        asks_next(text)
        await ui.scan(app, j)

    j.toggle_auto(1, 0)
    send.return_value = InjectResult(False)
    await ui.scan(app, j)
    # A refused reply answered nothing.
    assert next(j.turns())["sends"][0]["status"] == "Refused"
    assert said()[1:] == ([1, 0, 0], "Left for you")

    send.return_value = InjectResult(True)
    fields.update(automatic="big")
    asks_next(8)
    await ui.scan(app, j)
    building = "Bigger choice · being built, then waits for your Merge"
    assert said() == ("Answered #7: “Page only”", [0, 0, 1], building)
    controller.owner_blockers = (SimpleNamespace(cause=ui.NEEDS_PRESS),)
    assert said()[1:] == ([0, 1, 1], "Bigger choice · waits for your Merge")
    async with _client(app) as client:
        page = (await client.get("/standin")).text
        assert '#work">Try it and merge</a>' in page and "Status page" in page
    app.state.config.work_controller.repositories = [
        WorkControllerRepository(repository="Acme/Widgets", standin_hold=False)
    ]
    assert said()[1:] == ([0, 0, 1], "Answered by the stand-in")
    app.state.config.work_controller.repositories = []
    store = WorkStore(j.db.path)
    assert store.reserve("wc-merge:big", WORK, "wc_merge", {})
    store.settle("wc-merge:big", "done", {})
    store.close()
    assert said()[1:] == ([0, 0, 1], "Answered by the stand-in")

    # A correction counts only when it was not refused.
    replied = next(j.turns())["id"]
    for n, (status, outcome) in enumerate(
        (("Refused", "Answered by the stand-in"), ("Accepted", "You corrected it"))
    ):
        with j.write() as c:
            c.execute(
                "INSERT INTO standin_sends (operation,turn,sent,previous,payload,status)"
                " VALUES (?,?,?,?,?,?)",
                (
                    f"c{n}",
                    replied,
                    datetime.now(UTC).isoformat(),
                    f"p{n}",
                    '{"text":["No"]}',
                    status,
                ),
            )
        assert said()[2] == outcome

    # A Work page links to a reply of any age, so it outlives the list's limit.
    monkeypatch.setattr(ui, "SHOWN", 1)
    ids = [row["id"] for row in j.turns()]
    asks_next(9)
    send.return_value = InjectResult(False)
    await ui.scan(app, j)
    async with _client(app) as client:
        page = (await client.get("/standin")).text
    assert f'id="turn-{replied}"' in page and f'id="turn-{next(j.turns())["id"]}"' in page
    assert f'id="turn-{ids[-1]}"' not in page and "every older one it replied to" in page

    monkeypatch.setattr(ui, "report", lambda *_: 1 / 0)
    app.state.app_state.bus.publish("standin")
    html = ui.render_card(request)
    assert "is-trouble" in html and "Status unavailable." in html


@pytest.mark.browser
async def test_page_follows_by_itself_but_never_under_the_reader(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server

    app, j, boxes, *_ = example(tmp_path, monkeypatch)
    question = boxes[0].questions[0]
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)

    async def next_question(n):
        boxes[0] = replace(boxes[0], questions=(replace(question, id=f"r{n}.0"),))
        await ui.scan(app, j)
        app.state.app_state.bus.publish("standin")

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        j.toggle_auto(1, 0)
        async with page.expect_response("**/api/presence"):
            await page.goto(base + "/sessions/" + LEG)
        await page.locator(".session-detail").wait_for()
        assert app.state.app_state.viewing(WORK, app.state.app_state.chat_identity_key(LEG))
        owner = page
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + "/standin", wait_until="domcontentloaded")
        await page.get_by_text("Waiting because", exact=False).first.wait_for(timeout=3000)
        j.toggle_auto(1, 1)
        await owner.close()
        await page.reload(wait_until="domcontentloaded")
        rows, link = page.locator(".si-row"), page.locator("#new-advice")
        assert await rows.count() == 1
        box = page.locator('textarea[name="reply0"], select[name="reply0"]').first
        await box.wait_for()
        # An open row holds the swap and says there is more; closing it lets the news in.
        await rows.first.locator("summary").first.click()
        await next_question(2)
        await link.wait_for()
        assert await rows.count() == 1 and await rows.first.get_attribute("open") is not None
        await rows.first.locator("summary").first.click()
        await page.wait_for_function("document.querySelectorAll('.si-row').length === 2")
        assert not await link.is_visible()
        # The chosen list stays chosen over a swap.
        await page.locator('[data-si="gone"]').click()
        await next_question(3)
        await page.wait_for_function("document.querySelectorAll('.si-row').length === 3")
        assert await page.locator('[data-si="gone"]').get_attribute("aria-pressed") == "true"
        # A link to one answer opens that row.
        turn = next(j.turns())["id"]
        await page.goto(base + f"/standin#turn-{turn}", wait_until="domcontentloaded")
        await page.locator(f"#turn-{turn}[open]").wait_for()
        await browser.close()


@pytest.mark.parametrize(
    "case", ["away", "exempt", "restart", "return", "claimed", "uncertain", "mixed", "wrong"]
)
async def test_finished_draft(tmp_path, monkeypatch, case):
    from datetime import timedelta

    from agentdeck.question_answer_store import NewClaim

    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    state = app.state.app_state
    loop = asyncio.get_running_loop()
    if case == "exempt":
        app.state.config.work_controller.repositories = [
            WorkControllerRepository(repository="acme/widgets", standin_hold=False)
        ]
    app.state.draft_start = loop.time() - (60 if case == "restart" else 600)
    app.state.draft_wake = None
    suffix = " now" if case in ("away", "wrong") else ""
    if case == "return":
        suffix = " (https://github.com/acme/widgets/pull/12)"
    question = replace(
        boxes[0].questions[0],
        prompt=f"Let this draft go ahead{suffix}? It will be reviewed and then merged.",
        options=(InteractionOption("Go ahead"), InteractionOption("Change something")),
    )
    questions = (question,)
    if case == "mixed":
        questions += (replace(question, id="r1.1", prompt="Publish it too?"),)
    boxes[0] = replace(boxes[0], questions=questions)
    suggest = ui.ask

    async def ask(*args):
        reply = await suggest(*args)
        if args[3]["questions"][0]["id"] == "r1.0":
            reply["answers"][0].update(
                automatic="small" if case == "wrong" else "draft", reply="Go ahead"
            )
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    assert not send.called
    j.toggle_auto(1, 0)
    wakes = []
    original = loop.call_later

    def later(delay, callback, *args, **kwargs):
        if delay > 200:
            wakes.append(callback)
        return original(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", later)
    if case in ("return", "claimed"):
        state.report_operator_input()
    if case == "uncertain":
        send.return_value = InjectResult(False, write_uncertain=True)
    await ui.scan(app, j)
    if case in ("mixed", "wrong", "restart", "return", "claimed"):
        assert not send.called
        assert ui.report(app, None)["left"]
        if case in ("mixed", "wrong"):
            return
        timer = app.state.draft_wake
        assert 230 < timer.when() - loop.time() <= 300
        if case == "restart":
            return
        if case == "claimed":
            t = next(j.turns())["target"]
            j.db.claim_answers(t.chat, {t.keys[0]: NewClaim("plain", "Change something")})
        state.last_operator_input_at -= timedelta(minutes=5)
        ended = page_left_pass(monkeypatch)
        listener = asyncio.create_task(ui.release_pages(app, j))
        await asyncio.sleep(0)
        timer.cancel()
        wakes.pop()()
        await asyncio.wait_for(ended.wait(), 10)
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        if case == "claimed":
            assert not send.called
            return
        assert send.call_count == 1
    await ui.scan(app, j)
    assert len(asks) == send.call_count == 1
    text = send.call_args.kwargs["answers"]["r1.0"][0]
    assert text.startswith("Go ahead") and "not seen it yet" in text
    if case == "exempt":
        assert "Merge press" not in text and "may merge automatically" in text
        assert not big_choice(j.db, WORK, app.state.config.work_controller)
        return
    assert "Never release drafts" not in text and ui.HELD in text
    assert big_choice(j.db, WORK, app.state.config.work_controller)
    if case == "away":
        controller = SimpleNamespace(owner_blockers=(SimpleNamespace(cause=ui.NEEDS_PRESS),))
        card = SimpleNamespace(work_id=WORK, title="Status page", controller=controller)
        app.state.work_overview = SimpleNamespace(overview=WorkOverview(cards=(card,)))
        async with _client(app) as client:
            page = (await client.get("/standin")).text
            assert "hadn’t seen this draft" in page and "Try it and merge" in page
            assert "5 minutes without activity" in page


def reads_of(monkeypatch, j):
    """Which thread ran each of the stand-in's larger reads, by name."""
    seen = []
    real_works, real_turns = ui.read_works, Journal.turns

    def works(app):
        seen.append(("works", threading.get_ident()))
        return real_works(app)

    def turns(self):
        seen.append(("turns", threading.get_ident()))
        yield from real_turns(self)

    monkeypatch.setattr(ui, "read_works", works)
    monkeypatch.setattr(Journal, "turns", turns)
    return seen


async def test_no_open_question_reads_nothing_and_an_open_one_reads_off_the_loop(
    tmp_path, monkeypatch
):
    """#6340: each chat or Work change ran these reads on the loop every page waits for."""
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    j.toggle_auto(1, 0)
    seen = reads_of(monkeypatch, j)
    box, boxes[0] = boxes[0], None
    await ui.scan(app, j)
    await ui.send_small(app, j)
    assert seen == []
    boxes[0] = box
    await ui.scan(app, j)
    send.assert_awaited_once()
    assert {name for name, _ in seen} == {"works", "turns"}
    assert threading.get_ident() not in {ident for _, ident in seen}


@pytest.mark.parametrize("change", ["closed", "asked again", "new leg"])
async def test_a_question_that_changes_during_the_reads_is_not_answered(
    tmp_path, monkeypatch, change
):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    j.toggle_auto(1, 0)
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

    monkeypatch.setattr(ui, "answerable", answerable)
    await ui.send_small(app, j)
    assert not send.called
    # Unchanged again, the same suggestion still goes out.
    boxes[0] = box
    monkeypatch.setattr(ui, "answerable", real)
    monkeypatch.setattr(app.state.app_state, "chat_reachable_leg_key", leg)
    await ui.send_small(app, j)
    send.assert_awaited_once()


async def test_two_passes_with_the_same_suggestion_send_it_once(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    await ui.scan(app, j)
    j.toggle_auto(1, 0)
    both = asyncio.Barrier(2)
    real = ui.current

    async def current(app, t):
        box = await real(app, t)
        await asyncio.wait_for(both.wait(), 10)  # both hold the suggestion before either sends
        return box

    monkeypatch.setattr(ui, "current", current)
    await asyncio.gather(ui.send_small(app, j), ui.send_small(app, j))
    send.assert_awaited_once()
    assert next(j.turns())["status"] == "Automatic"


async def test_a_turn_cut_by_a_restart_ends_with_no_question_open(tmp_path, monkeypatch):
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    j.toggle(0, "claude_code:test")
    ((target, _),) = ui.live(app).values()
    assert j.reserve(j.switch(), target)
    boxes[0] = None
    await ui.scan(app, j)
    assert next(j.turns())["status"] == "Interrupted"


HELD = ("unseen", "reading", "answered", "suggested", "just closed")


@pytest.mark.parametrize(
    "case",
    [*HELD, "owner_only", "failed", "refused", "draft", "off", "manual", "secret", "next box"]
    + ["late", "in text", "permission", "two chats", "unreadable"],
)
async def test_deck_chat_hears_only_what_the_stand_in_leaves(tmp_path, monkeypatch, case):
    """#6417: no needs-you message and no list row while the stand-in may still answer."""
    app, j, boxes, asks, send = example(tmp_path, monkeypatch)
    state = app.state.app_state
    asked_at = datetime.now(UTC).timestamp() - (ui.ANSWERING_S + 1 if case == "late" else 1)
    boxes[0] = replace(boxes[0], asked_at=asked_at)
    asked = boxes[0].questions[0].prompt
    if case != "off":
        j.toggle(0, "claude_code:test")
        if case != "manual":
            j.toggle_auto(1, 0)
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
            work_id=WORK, title="Status page", chat_key=LEG, attention=items, href="/works/7",
            source_label="acme/widgets#7", source_url="https://github.com/acme/widgets/issues/7",
        ),
        attention=SimpleNamespace(category="needs_answer", label="Needs answer", reason=asked),
        reason="",
        stopped_at=datetime.now(UTC),
        status=SimpleNamespace(kind="", headline="Needs answer"),
    )
    row.actor = row.card
    overview = SimpleNamespace(
        front=SimpleNamespace(needs_you_works=[row], needs_you=[row]), cards=(), degraded=False
    )
    told = []

    async def deck_chat_hears():
        """What one Works pass tells the deck chat, and whether its list names the Work."""
        told.clear()
        await service._wake_needs_you(overview)
        listed, _ = needs_you_rows(overview, skip=await standin_answers(app, overview))
        assert bool(told) == bool(listed)
        assert (service._standin_until is None) == bool(told)
        return bool(told)

    def needs_you(stops, *, quiet, **_):
        told.extend(stop for stop in stops if stop.work_id not in quiet)

    app.state.wake_on = SimpleNamespace(needs_you=needs_you, needs_you_waited=lambda: True)
    service = WorkOverviewService(app)
    service.overview = overview
    suggest = ui.ask

    async def ask(*args):
        # The model is reading: the deck chat hears nothing yet.
        assert not await deck_chat_hears()
        reply = await suggest(*args)
        if case == "failed":
            raise ValueError("no response")
        if case == "owner_only":
            answer = reply["answers"][0]
            reply["answers"] = [
                {k: answer[k] for k in ("reply", "reason", "evidence")} | {"owner_only": True}
            ]
        if case == "draft":
            reply["answers"][0].update(automatic="draft", reply="Go ahead")
        return reply

    monkeypatch.setattr(ui, "ask", ask)
    if case == "secret":
        boxes[0] = replace(boxes[0], questions=(replace(boxes[0].questions[0], secret=True),))
    elif case == "unreadable":
        monkeypatch.setattr(ui, "read_works", lambda app: 1 / 0)
    elif case == "refused":
        send.return_value = InjectResult(False, "gone")
    elif case == "draft":
        app.state.draft_start, app.state.draft_wake = asyncio.get_running_loop().time(), None
        question = replace(
            boxes[0].questions[0],
            prompt="Let this draft go ahead?",
            options=(InteractionOption("Go ahead"), InteractionOption("Change something")),
        )
        boxes[0] = replace(boxes[0], questions=(question,))
    elif case == "suggested":
        # Ready to send, but the owner has the Work open just now.
        monkeypatch.setattr(state, "viewing", lambda *_: True)
    if case in ("answered", "suggested", "just closed", "owner_only", "failed", "refused") or (
        case in ("reading", "draft", "next box")
    ):
        await ui.scan(app, j)
        assert len(asks) == 1
        assert send.called == (case not in ("suggested", "owner_only", "failed", "draft"))
    if case == "just closed":
        boxes[0] = None  # the Works list was read before the answer arrived
    elif case == "next box":
        # A box the stand-in may not take opened right after the one it answered.
        boxes[0] = None
        row.card.attention = (replace(item, question="Which password?"),)
    assert await deck_chat_hears() == (case not in HELD)


async def test_a_question_held_for_the_stand_in_is_looked_at_again_by_itself(
    tmp_path, monkeypatch
):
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


@pytest.mark.parametrize(
    "reply,kept",
    [
        ("Allow once", True),
        ("Allow once (Recommended)", True),
        ("allow once — merge it myself", True),
        ("Don't", False),
        ("Fix the rule first", False),
    ],
)
@pytest.mark.parametrize("automatic,lines", [("small", None), ("big", None), ("plan", 12)])
def test_setting_a_rule_aside_is_always_the_owners(reply, kept, automatic, lines):
    """The model sent "Allow once (Recommended)" by itself on 28 December 2026 (#6558)."""
    question = dict(
        prompt="May I open the pull request by hand? 12 lines.",
        options=[dict(label=reply, description="")],
        allow_other=True,
    )
    answer = dict(reply=reply, reason="Safe", evidence="Pushed")
    marks = dict(reversible=True, automatic=automatic, lines=lines)
    [a] = ui.parse(
        dict(turn="t", answers=[answer | marks]), "t", SimpleNamespace(questions=[question])
    )
    assert (a.get("owner_only"), a.get("automatic")) == ((True, None) if kept else (None, True))
