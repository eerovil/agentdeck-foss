"""The stand-in as a helper (#6595): its list, its one answer, what it leaves, its tries."""

import asyncio
import contextlib
import io
import json
import runpy
import shutil
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import uvicorn
from public_copy import shipped
from test_helpers import SAMPLES
from test_standin import LEG, WORK, complete, example
from test_web import _client

from agentdeck.helpers import RESTING, TROUBLE, Circle
from agentdeck.models import InjectResult
from agentdeck.question_answer_store import Advice
from agentdeck.standin import LEFT, big_choice
from agentdeck.step_questions import question_key
from agentdeck.web import standin as ui
from agentdeck.work_controller.store import Refused, WorkStore


def away(app, minutes=60):
    app.state.draft_start = 0.0
    app.state.app_state.last_operator_input_at = datetime.now(UTC) - timedelta(minutes=minutes)


async def listed(client):
    return (await client.get("/api/standin/questions")).json()["boxes"]


async def answer(client, box_id, *replies, mark="small", note="Not from the owner."):
    body = {"id": box_id, "replies": replies or ("Page only",), "mark": mark, "why": "w"}
    return await client.post("/api/standin/answer", json={**body, "note": note})


def actions(j):
    return [
        (outcome, json.loads(result))
        for outcome, result in j.db._query_or_raise(
            "SELECT outcome,result FROM work_actions WHERE action='wc_standin' ORDER BY rowid"
        )
    ]


@pytest.mark.parametrize("finished", [False, True])
@pytest.mark.parametrize("mark", ["small", "bigger", "draft"])
async def test_one_answer_is_sent_once_with_its_mark(tmp_path, monkeypatch, mark, finished):
    app, j, boxes, _, send = example(tmp_path, monkeypatch)
    if finished:
        complete(j, boxes)
    away(app)
    async with _client(app) as client:
        [box] = await listed(client)
        assert box["work"] == "acme/widgets#7" and box["chat"] == LEG
        assert [o["label"] for o in box["questions"][0]["options"]] == ["Page only", "Email"]
        assert (await answer(client, box["id"], mark=mark)).json() == {"sent": True}
        assert send.call_args.kwargs["answers"] == {"r1.0": ["Page only\n\nNot from the owner."]}
        # The box still shows for a moment, but takes nothing more.
        assert await listed(client) == []
        assert (await answer(client, box["id"])).status_code == 409
        page = (await client.get("/standin")).text
        said = "Answered by the stand-in" if mark == "small" else "waits for your Merge"
        assert said in page or finished
    assert send.call_count == 1
    [(outcome, result)] = actions(j)
    assert outcome == "done" and result["big"] is (mark != "small")
    assert big_choice(j.db, WORK, app.state.config.work_controller) is (mark != "small")
    assert not j.switch().enabled


@pytest.mark.parametrize(
    "case", ["viewing", "draft early", "changed", "missing", "empty", "password", "no such option"]
)
async def test_a_refused_answer_sends_and_records_nothing(tmp_path, monkeypatch, case):
    app, j, boxes, _, send = example(tmp_path, monkeypatch)
    away(app, 4 if case == "draft early" else 60)
    question = boxes[0].questions[0]
    if case == "missing":
        boxes[0] = replace(boxes[0], questions=(question, replace(question, id="r2.0")))
    if case == "no such option":
        boxes[0] = replace(boxes[0], questions=(replace(question, allow_other=False),))
    async with _client(app) as client:
        [box] = await listed(client)
        if case == "viewing":
            monkeypatch.setattr(app.state.app_state, "viewing", lambda *_: True)
            assert await listed(client) == []
            assert (await client.get("/api/standin/questions")).json()["viewed"] == [box["id"]]
        if case == "changed":
            boxes[0] = replace(boxes[0], questions=(replace(question, prompt="Which one now?"),))
        reply = {
            "empty": " ",
            "password": "/secret DEPLOY_KEY abc",
            "no such option": "Neither",
        }.get(case, "Page only")
        mark = "draft" if case == "draft early" else "small"
        refused = await answer(client, box["id"], reply, mark=mark)
    here = case in ("viewing", "draft early")
    assert refused.status_code == 423 if here else refused.status_code in (409, 422), refused.text
    assert not send.called and actions(j) == []


@pytest.mark.parametrize("uncertain", [True, False])
async def test_an_unclear_send_is_never_repeated_and_a_refused_one_may_be(
    tmp_path, monkeypatch, uncertain
):
    app, j, _, _, send = example(tmp_path, monkeypatch)
    away(app)
    send.return_value = InjectResult(False, "gone", write_uncertain=uncertain)
    async with _client(app) as client:
        [box] = await listed(client)
        first = await answer(client, box["id"], mark="bigger")
        send.return_value = InjectResult(True)
        again = await answer(client, box["id"])
        assert (await client.get("/standin")).status_code == 200
    if uncertain:
        assert (first.status_code, again.status_code, send.call_count) == (504, 409, 1)
        assert [outcome for outcome, _ in actions(j)] == [None]  # which holds the merge
    else:
        assert (first.status_code, again.status_code, send.call_count) == (422, 200, 2)
        assert [outcome for outcome, _ in actions(j)] == ["failed", "done"]
        assert not big_choice(j.db, WORK, app.state.config.work_controller)


async def test_a_box_with_several_questions_goes_whole(tmp_path, monkeypatch):
    app, _, boxes, _, send = example(tmp_path, monkeypatch)
    away(app)
    question = boxes[0].questions[0]
    boxes[0] = replace(boxes[0], questions=(question, replace(question, id="r2.0", prompt="And?")))
    async with _client(app) as client:
        [box] = await listed(client)
        assert (await answer(client, box["id"], "Email", "My own words")).status_code == 200
    answers = send.call_args.kwargs["answers"]
    assert answers == {"r1.0": ["Email"], "r2.0": ["My own words\n\nNot from the owner."]}


async def test_a_question_left_shows_why_and_stays_open(tmp_path, monkeypatch):
    app, j, boxes, _, send = example(tmp_path, monkeypatch)
    away(app)
    question = boxes[0].questions[0]
    boxes[0] = replace(boxes[0], questions=(question, replace(question, id="r2.0", prompt="And?")))
    async with _client(app) as client:
        [box] = await listed(client)
        left = await client.post(
            "/api/standin/leave", json={"id": box["id"], "why": "It costs money. Check the price."}
        )
        assert left.json() == {"left": True} and await listed(client) == []
        page = (await client.get(f"/partials/sessions/{LEG}/interaction")).text
        assert page.count("The stand-in left this to you.</strong> It costs money.") == 2
        # A question asked later beside them is its own, and says what else is open.
        boxes[0] = replace(
            boxes[0], questions=(*boxes[0].questions, replace(question, id="r3.0", prompt="New?"))
        )
        [box] = await listed(client)
    assert [q["prompt"] for q in box["questions"]] == ["New?"]
    assert box["also_open"] == [question.prompt, "And?"]
    assert not send.called and actions(j) == []


@pytest.mark.parametrize(
    ("case", "quiet"),
    [("open", True), ("late", False), ("left", False), ("epic", False), ("sent", True)]
    + [("off", False), ("kept by the old one", True)],
)
async def test_the_deck_chat_is_quiet_only_while_it_may_answer(tmp_path, monkeypatch, case, quiet):
    app, j, boxes, _, _ = example(tmp_path, monkeypatch)
    away(app)
    now = datetime.now(UTC).timestamp()
    boxes[0] = replace(boxes[0], asked_at=now - (ui.ANSWERING_S + 1 if case == "late" else 1))
    chat = app.state.app_state.chat_identity_key(LEG)
    # One that is off can still show an old trouble.
    off = case == "off"
    circle = Circle(ui.HELPER_SLUG, "", "", TROUBLE if off else RESTING, "", None, on=not off)
    app.state.helpers = SimpleNamespace(circles=(circle,))
    key = question_key(boxes[0], boxes[0].questions[0])
    if case in ("left", "epic"):
        advice = Advice(LEFT if case == "left" else "github_issue:acme/widgets#1", "", "why")
        j.db.put_question_advice(chat, key, advice)
    if case == "kept by the old one":
        [(target, _)] = (await ui.live_threaded(app)).values()
        j.toggle(0, "claude_code:test")
        turn = j.reserve(j.switch(), target, boxes[0].asked_at)
        j.finish(turn, target, [{"owner_only": True}], boxes[0].asked_at)
        j.toggle(1, "")
    if case == "sent":
        async with _client(app) as client:
            [box] = await listed(client)
            await answer(client, box["id"])
    held = await ui.answering(app, {chat: boxes[0].questions[0].prompt}, now)
    assert (chat in held) is quiet


async def test_one_press_settles_only_the_choices_in_the_work_it_was_pressed_on(
    tmp_path, monkeypatch
):
    app, j, boxes, _, _ = example(tmp_path, monkeypatch)
    away(app)
    store = WorkStore(j.db.path)
    config = app.state.config.work_controller

    def ready():
        last = store.ready(WORK)
        store.store_ready(WORK, LEG, {}, 0, frozenset(), "ok", previous=last.seq if last else 0)
        return store.ready(WORK).seq

    async def choose(number):
        question = replace(boxes[0].questions[0], id=f"r{number}.0", prompt=f"Choice {number}?")
        boxes[0] = replace(boxes[0], id=f"questions-{number}", questions=(question,))
        async with _client(app) as client:
            [box] = await listed(client)
            assert (await answer(client, box["id"], mark="bigger")).status_code == 200

    def press(seq):
        store.press_merge(WORK, seq, offered=True)

    try:
        await choose(1)
        await choose(2)
        seq = ready()
        assert big_choice(j.db, WORK, config)
        press(seq)
        assert not big_choice(j.db, WORK, config)
        await choose(3)
        with pytest.raises(Refused):  # not in the Ready the owner would press on
            press(seq)
        assert big_choice(j.db, WORK, config)
        press(ready())
        assert not big_choice(j.db, WORK, config)
    finally:
        store.close()


class Script:
    """`standin.py wake` with the deck faked; a pass passes it the time of the last look."""

    def __init__(self, tmp_path, monkeypatch):
        self.space = runpy.run_path(str(SAMPLES / "stand-in" / "standin.py"))
        self.monkeypatch, self.left, self.away, self.boxes = monkeypatch, [], 60, []
        self.viewed = []
        self.space["wake"].__globals__.update(MEMORY=tmp_path / "tries.json", deck=self.deck)

    def deck(self, path, body=None):
        if path == "leave":
            self.left.append(body["id"])
            self.boxes = [box for box in self.boxes if box != body["id"]]
        prompts = {"draft": "Let this draft go ahead? Look."}
        boxes = [{"id": b, "questions": [{"prompt": prompts.get(b, "?")}]} for b in self.boxes]
        return {"owner_away_min": self.away, "boxes": boxes, "viewed": self.viewed}

    def wake(self, last_look):
        self.monkeypatch.setenv("HELPER_LAST_LOOK", last_look)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.space["wake"]()
        assert (code == 0) == bool(out.getvalue())
        return out.getvalue().removeprefix("start with ").strip() or None


@shipped("docs/helpers/stand-in")
def test_only_the_named_question_loses_a_try_and_two_leave_it(tmp_path, monkeypatch):
    """The first box always fails; the other waits its turn with all its tries."""
    script = Script(tmp_path, monkeypatch)
    assert script.wake("") is None
    script.boxes = ["a", "b"]
    assert script.wake("") == script.wake("") == "a"  # the start was refused: no try counted
    assert script.wake("look 1") == "a" and not script.left
    assert script.wake("look 2") == "b" and script.left == ["a"]
    assert script.wake("look 3") == "b" and script.left == ["a"]
    script.space["pass_over"]("b", False)  # refused, as the owner had opened its Work
    assert script.wake("look 4") == script.wake("look 5") == "b" and script.left == ["a"]
    assert script.wake("look 6") is None and script.left == ["a", "b"]


@shipped("docs/helpers/stand-in")
def test_a_box_the_owner_reads_keeps_its_tries_and_loses_none(tmp_path, monkeypatch):
    script = Script(tmp_path, monkeypatch)
    script.boxes = ["a"]
    assert script.wake("") == script.wake("look 1") == "a"  # one try used
    script.boxes, script.viewed = [], ["a"]
    assert script.wake("look 2") is None  # that look could not list it
    script.boxes, script.viewed = ["a"], []
    assert script.wake("look 2") == "a" and not script.left
    assert script.wake("look 3") is None and script.left == ["a"]


@shipped("docs/helpers/stand-in")
def test_a_draft_wakes_it_only_when_the_owner_has_been_away(tmp_path, monkeypatch):
    script = Script(tmp_path, monkeypatch)
    script.boxes, script.away = ["draft"], 4.9
    assert script.wake("look 1") is None
    script.boxes = ["draft", "other"]
    assert script.wake("look 1") == "other"
    script.space["pass_over"]("other", True)  # a draft in other words
    assert script.wake("look 2") is None and not script.left
    # The owner opens its Work and closes it: it is still a draft.
    script.boxes, script.viewed = ["draft"], ["other"]
    assert script.wake("look 2") is None
    script.boxes, script.viewed = ["draft", "other"], []
    assert script.wake("look 2") is None
    script.away = 5
    assert script.wake("look 3") == "draft" and not script.left


@shipped("docs/helpers/stand-in")
async def test_the_shipped_commands_speak_to_the_real_routes(tmp_path, monkeypatch):
    app, _, _, _, send = example(tmp_path, monkeypatch)
    away(app)
    folder = tmp_path / "stand-in"
    shutil.copytree(SAMPLES / "stand-in", folder)
    server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    env = {"AGENTDECK_URL": f"http://127.0.0.1:{port}", "PATH": "/usr/bin:/bin"}

    async def run(*args):
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(folder / "standin.py"), *args, env=env, stdout=-1, stderr=-2
        )
        return (await process.communicate())[0].decode(), process.returncode

    try:
        woken, code = await run("wake")
        box = woken.removeprefix("start with ").strip()
        shown, _ = await run("questions")
        assert code == 0 and f"## {box}  acme/widgets#7" in shown
        assert "1. Where should we show the status?\n   - Page only: Keep it on the page" in shown
        sent, code = await run("answer", box, "Page only", "--mark", "bigger", "--why", "w")
        assert sent.startswith("Sent.") and "Nothing is open for you." in sent and code == 0
        [reply] = send.call_args.kwargs["answers"]["r1.0"]
        fixed = [
            (folder / name).read_text().strip() for name in ("after-answer.md", "after-bigger.md")
        ]
        assert reply == "\n\n".join(["Page only", *fixed])
        again, code = await run("answer", box, "Page only", "--mark", "small", "--why", "w")
        assert code == 1 and again.startswith("Not done:")
        assert await run("wake") == ("", 3)
    finally:
        server.should_exit = True
        await serving
