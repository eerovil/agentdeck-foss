"""Questions and the header on the new page (#6737)."""

import time
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_chat_page import A, page  # noqa: F401
from test_core import deck  # noqa: F401

from agentdeck.models import InteractionOption, InteractionQuestion, PendingInteraction
from agentdeck.providers import PROVIDERS

CHOICE = InteractionQuestion("q1", "Paint", "Which colour?", (InteractionOption("Red"),), True)
BOX = PendingInteraction("r1", "question", "thread", "turn", "Choose", questions=(CHOICE,))


def show(page, monkeypatch, box):  # noqa: F811
    from agentdeck.models import Capability

    session = page.state.sessions[A]
    monkeypatch.setattr(page.state, "chat_reachable_leg_key", lambda _: A)
    monkeypatch.setattr(
        page.state, "current_session_for_chat", lambda *a, **k: page.state.sessions[A]
    )
    page.state.sessions[A] = replace(
        session, capabilities=session.capabilities | {Capability.INTERACT}
    )
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: box)
    return page.ask("GET", f"/sessions/{A}").text


def test_q1_questions_are_independent(page, monkeypatch):  # noqa: F811
    box = replace(BOX, dismissible=True, questions=(CHOICE, replace(CHOICE, id="q2")))
    assert show(page, monkeypatch, box).count("data-answer-key=") == 2


def test_q2_changed_request_or_options(page, monkeypatch):  # noqa: F811
    import re

    keys = [
        re.search('data-answer-key="([^"]+)', show(page, monkeypatch, box))[1]
        for box in (
            BOX,
            replace(BOX, id="r2"),
            replace(BOX, questions=(replace(CHOICE, options=()),)),
        )
    ]
    assert len(set(keys)) == 3


def test_q3_work_and_front_row_use_a_working_form(page, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from agentdeck.web import routes_works

    async def detail(*args, **kwargs):
        return SimpleNamespace(
            card=SimpleNamespace(href="/works/test"),
            message_target=None,
            chats=(),
            resolution=None,
            attention=None,
        )

    show(page, monkeypatch, BOX)
    monkeypatch.setattr(routes_works, "load_held_detail", detail)
    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    monkeypatch.setattr(routes_works, "_open_asks", lambda *_: [(A, "title", "prompt", BOX)])
    monkeypatch.setattr(routes_works, "_row_parts", lambda *_: [])
    monkeypatch.setattr(routes_works, "_later_parts", lambda *_: [])
    for part in ("questions", "inbox"):
        reply = page.ask("GET", f"/works/github_issue:o/r%231/{part}")
        assert reply.status_code == 200
        assert "data-answer-key=" in reply.text
        assert f'data-give-url="/sessions/{A}/answers"' in reply.text


def test_q2_same_asking_follows_the_chat(page):  # noqa: F811
    from agentdeck.web.chat.questions import forms

    def key(chat, leg):
        return next(forms(chat, leg, BOX)).key

    assert key(page.chat, A) == key(page.chat, "another:leg") != key("another", A)


@pytest.mark.parametrize(
    ("who", "option", "shown"),
    [
        ("standin-left", "", "The stand-in left this to you."),
        ("epic", "Red", "The epic recommends: Red"),
    ],
)
def test_q5_advice(page, who, option, shown):  # noqa: F811
    from agentdeck.question_answer_store import Advice

    html = page.app.state.templates.get_template("partials/chat_questions.html").render(
        session_key=A, interaction=BOX, advice={"q1": Advice(who, option, "Because.")}
    )
    assert shown in html and "Because." in html
    assert ("question-advice-mark" in html) == bool(option)


def test_q5_app_can_omit_an_optional_field(page, monkeypatch):  # noqa: F811
    import re

    from agentdeck.providers.codex.appserver import _mcp_questions

    fields = _mcp_questions(
        {
            "requestedSchema": {
                "properties": {"colour": {}, "notes": {}},
                "required": ["colour"],
            }
        }
    )
    html = show(page, monkeypatch, replace(BOX, kind="mcp_form", questions=fields))
    key = re.search('data-answer-key="([^"]+)', html)[1]
    result = page.ask(
        "POST",
        f"/sessions/{A}/answers",
        data={
            "decision": "accept",
            "text:colour": "Red",
            "text:notes": "",
            "key": key,
            "press": "1" * 32,
        },
    )
    assert result.status_code == 200
    assert page.pages.door.send_of("answer:" + "1" * 32).asked["answers"] == {"colour": ["Red"]}


def test_q4_password_has_no_draft(page, monkeypatch):  # noqa: F811
    secret = replace(CHOICE, options=(), secret=True)
    html = show(page, monkeypatch, replace(BOX, questions=(secret,)))
    assert "data-private-answer" in html and 'type="password"' in html


@pytest.mark.parametrize("kind", ["mcp_url", "permission", "classifier_block", "mcp_form"])
def test_q5_allowed_choices(page, monkeypatch, kind):  # noqa: F811
    html = show(
        page, monkeypatch, replace(BOX, kind=kind, questions=(), decisions=("accept", "decline"))
    )
    assert 'data-give="accept"' in html and 'data-give="cancel"' not in html


@pytest.mark.parametrize("seconds", [599, 600, 601])
def test_q6_quiet_at_ten_minutes(seconds):
    from agentdeck.web.chat.details import quiet

    assert quiet(100, 100 + seconds) == (seconds >= 600)
    assert not quiet(100 + seconds, 100 + seconds)


def test_q7_details(page):  # noqa: F811
    html = page.ask("GET", f"/sessions/{A}").text
    for name in ("chat-more", "chat-choices", "chat-background", "session-title-editor"):
        assert f'id="{name}"' in html


def test_q8_navigation_observer(page):  # noqa: F811
    html = page.ask("GET", f"/sessions/{A}").text
    from pathlib import Path

    assert "/static/action_timing.js" in html
    observer = (Path(__file__).parents[1] / "src/agentdeck/web/static/action_timing.js").read_text()
    assert "navigationHeaders" in observer and "finishNavigation" in observer
    assert "retryForm" not in observer and "client_action_id" not in observer


@pytest.mark.parametrize("details", ["", "but darker"])
def test_q9_two_pages_one_press(page, monkeypatch, details):  # noqa: F811
    """#7027: a choice and its details are one answer."""
    import re

    html = show(page, monkeypatch, BOX)
    key = re.search('data-answer-key="([^"]+)', html)[1]
    data = {"key": key, "decision": "accept", "pick:q1": "Red", "press": "1" * 32}
    data["text:q1"] = f" {details} "
    given = ["Red", details] if details else ["Red"]

    def send(**change):
        return page.ask("POST", f"/sessions/{A}/answers", data=data | change)

    for obj, name in [
        (page.state, "note_boss_turn"),
        (page.state, "note_person_message"),
        (page.app.state.assistant, "handle_boss_turn"),
    ]:
        monkeypatch.setattr(obj, name, Mock())
    first = send()
    assert first.status_code == 200, first.text
    assert send().json() == first.json()
    assert page.pages.door.send_of("answer:" + "1" * 32).asked["answers"] == {"q1": given}
    assert send(press="2" * 32).status_code == 409
    assert send(**{"pick:q1": "No"}).status_code == 409
    assert send(**{"text:q1": "but lighter"}).status_code == 409
    assert send(press="3" * 32, **{"pick:q1": "No"}).status_code == 422
    page.state.note_boss_turn.assert_called_once_with(A, "Which colour?: " + ", ".join(given))
    page.state.note_person_message.assert_called_once_with(A)
    page.app.state.assistant.handle_boss_turn.assert_called_once_with(A)
    assert page.app.state.control_db.pending_forms() == ["answer:" + "1" * 32]


@pytest.mark.parametrize(
    ("picks", "text", "change"),
    [
        (["Red", "Blue"], "", {}),
        (["Red", "Blue"], "but darker", {}),
        (["Red"], "but darker", {"allow_other": False}),
        (["Green"], "but darker", {}),
        (["Red"], "/secret example", {}),
        ([], " ", {}),
    ],
)
def test_a_one_choice_question_refuses(page, monkeypatch, picks, text, change):  # noqa: F811
    """#7027: details come with one offered pick, and every other check stays."""
    import re

    options = (InteractionOption("Red"), InteractionOption("Blue"))
    box = replace(BOX, questions=(replace(CHOICE, options=options, **change),))
    key = re.search('data-answer-key="([^"]+)', show(page, monkeypatch, box))[1]
    data = {"key": key, "decision": "accept", "press": "1" * 32, "pick:q1": picks, "text:q1": text}
    assert page.ask("POST", f"/sessions/{A}/answers", data=data).status_code == 422
    assert page.pages.door.send_of("answer:" + "1" * 32) is None


@pytest.mark.parametrize("epic", [False, True])
def test_q3_restart_between_two_pages_and_delivery(page, monkeypatch, epic):  # noqa: F811
    import json
    import re
    from types import SimpleNamespace

    from test_core import until

    from agentdeck.providers.claude_code.provider import _pending_from_dict

    core = page.deck
    folder = core.folder / "c1"
    (folder / "ask").touch()
    core.start()
    core.send("ask", chat=page.chat)
    until(lambda: core.door.chat(page.chat).question)
    box = _pending_from_dict(json.loads(core.door.chat(page.chat).question))
    core.stop()
    chat = show(page, monkeypatch, box)

    async def detail(*_):
        return SimpleNamespace(card=None)

    monkeypatch.setattr("agentdeck.web.routes_works.load_held_detail", detail)
    monkeypatch.setattr(
        "agentdeck.web.routes_works._open_asks", lambda *_: [(A, "title", "prompt", box)]
    )
    work = page.ask("GET", "/works/github_issue:o/r%231/questions")
    assert work.status_code == 200, work.text
    other = work.text
    target = ("github_issue:o/r#2", "keeper", "github_issue:o/r#1", page.chat, A)
    if epic:
        from agentdeck import chat_owners
        from agentdeck.step_questions import StepQuestion

        monkeypatch.setattr(chat_owners, "issue_open", lambda *_: True)
        monkeypatch.setattr(chat_owners, "open_parent", lambda *_: target[0])
        monkeypatch.setattr(
            chat_owners,
            "owner_chat",
            lambda _, ref, projection=None: "keeper" if ref.number == 2 else page.chat,
        )
        monkeypatch.setattr(chat_owners, "current_leg", lambda *_: page.state.sessions[A])
        step = StepQuestion("Step 1", "Title", "/chat", "prompt", target, box)
        other = page.app.state.templates.get_template("partials/step_questions.html").render(
            step_questions=[step], new_questions=True
        )
        assert other.count('name="step"') == 5
    from agentdeck.step_questions import question_keys
    from agentdeck.web.chat import questions

    db = page.app.state.control_db
    clear = Mock(return_value=True)
    monkeypatch.setattr(db, "clear_answer_notices", clear)
    for i, html in enumerate((other, chat), 1):
        key = re.search('data-answer-key="([^"]+)', html)[1]
        q = box.questions[0]
        data = {
            "key": key,
            "decision": "accept",
            "press": str(i) * 32,
            "pick:" + q.id: q.options[0].label,
            "text:" + q.id: "but darker",
        }
        if epic and i == 1:
            data["step"] = list(target)
            with monkeypatch.context() as moved:
                moved.setattr(chat_owners, "open_parent", lambda *_: None)
                assert page.ask("POST", f"/sessions/{A}/answers", data=data).status_code == 409
        reply = page.ask("POST", f"/sessions/{A}/answers", data=data)
        assert reply.status_code == (200 if i == 1 else 409), reply.text
    questions.settle(db, core.door)
    clear.assert_not_called()
    core.start()
    core.becomes("answer:" + "1" * 32, "read")
    assert questions.settle(db, core.door) == {page.chat}
    assert not questions.settle(db, core.door)
    clear.assert_called_once_with(page.chat, A, set(question_keys(box).values()))
    until(lambda: (folder / "answers").exists())
    winner = db.form_outcome(page.chat, list(question_keys(box).values()))
    assert winner == f"Answered: {q.options[0].label}; but darker"
    (told,) = (folder / "answers").read_text().splitlines()
    assert f"{q.options[0].label}, but darker" in told


@pytest.mark.parametrize("accepted", [False, True])
def test_q4_password_never_goes_through_the_saved_sender(page, monkeypatch, accepted):  # noqa: F811
    import re
    from types import SimpleNamespace

    from agentdeck.web.core_page import CoreCodex

    secret = replace(CHOICE, options=(), secret=True)
    box = replace(BOX, questions=(secret,), dismissible=True)
    html = show(page, monkeypatch, box)
    key = re.search('data-answer-key="([^"]+)', html)[1]
    password = " test-only-private-words "

    def post(number):
        return page.ask(
            "POST",
            f"/sessions/{A}/answers",
            data={"text:q1": password, "key": key, "decision": "accept", "press": str(number) * 32},
        )

    assert post(1).status_code == 422
    client = object.__new__(CoreCodex)
    monkeypatch.setattr(
        PROVIDERS["claude_code"], "delivery_client", lambda _: client, raising=False
    )
    monkeypatch.setattr(client, "interaction", lambda _: box)
    calls = []
    turn = Mock()
    monkeypatch.setattr(page.state, "note_boss_turn", turn)

    async def give(self, session, request, *, answers, decision):
        assert answers == {"q1": [password]}
        calls.append(request)
        success = accepted and len(calls) > 1
        return SimpleNamespace(
            accepted=success, reason="Runner away", write_uncertain=not success and len(calls) > 1
        )

    monkeypatch.setattr(CoreCodex, "answer", give)
    assert post(2).json() == {"state": "not sent", "reason": "Runner away"}
    turn.assert_not_called()
    if accepted:
        assert post(3).json() == {"state": "read", "reason": ""}
    else:
        assert post(3).json() == {"state": "not known"}
    assert post(3).status_code == 409
    dismiss = page.ask(
        "POST",
        f"/sessions/{A}/answers",
        data={"key": key, "decision": "dismiss:q1", "press": "4" * 32},
    )
    assert dismiss.status_code == 409
    if accepted:
        turn.assert_called_once_with(A, "Private answer")
    else:
        turn.assert_not_called()
    assert len(calls) == 2
    assert page.app.state.control_db.pending_forms() == []
    assert all(
        password.strip().encode() not in path.read_bytes()
        for path in page.deck.folder.glob("deck.db*")
    )


@pytest.mark.parametrize("gone", ["", "answered", "closed", "all"])
def test_one_press_answers_what_is_still_open(page, monkeypatch, gone):  # noqa: F811
    """#6799, 9: a question that was settled elsewhere does not take the others with it."""
    import re

    from agentdeck.saving import Statement, Step

    parts = tuple(replace(CHOICE, id=f"q{n}", prompt=f"Which {n}?") for n in (1, 2))
    box = replace(BOX, dismissible=True, questions=parts)
    html = show(page, monkeypatch, box)
    assert html.count("data-give-all") == 1
    keys = re.findall('data-answer-key="([^"]+)', html)

    def send(press, *which, **also):
        said = {"key": [keys[n] for n in which], "decision": "accept", "press": press * 32}
        said |= {f"pick:q{n + 1}": "Red" for n in which} | also
        return page.ask("POST", f"/sessions/{A}/answers", data=said)

    def deliver(press):
        id = "answer:" + press * 32
        said = "UPDATE core_sends SET state = 'read' WHERE id = ?"
        page.deck.door.saver.save(Step((Statement(said, (id,), 1),)))

    if gone in ("answered", "all"):
        assert send("1", 0).json()["given"] == ["q1"]
        deliver("1")
    if gone == "all":
        assert send("2", 1).status_code == 200
        deliver("2")
    if gone == "closed":
        show(page, monkeypatch, replace(box, id="r2", questions=parts[1:]))
    both = send("3", 0, 1)
    if gone == "all":
        assert both.status_code == 409
        return
    assert both.status_code == 200, both.text
    assert both.json()["given"] == (["q2"] if gone else ["q1", "q2"])
    assert send("3", 0, 1).json() == both.json(), "the same press again gives nothing new"
    status = {"press": "4" * 32, "at": time.time()}
    never = page.ask("POST", "/chat/answer-status", data=status).json()
    assert never["state"] == "never seen" and never["given"] is None
    cleaned = "UPDATE core_sends SET options = NULL WHERE id = ?"
    page.deck.door.saver.save(Step((Statement(cleaned, ("answer:" + "3" * 32,), 1),)))
    after = page.ask("POST", "/chat/answer-status", data=status | {"press": "3" * 32}).json()
    assert after["given"] is None
    assert send("3", 0, 1, **{"pick:q2": [], "text:q2": "Blue"}).status_code == 409


@pytest.mark.parametrize("asks", [False, True])
def test_a_resting_chat_with_a_question_waits_for_an_answer(asks):
    """#6799, 13. The records rest: a question that is asked "for later" ends no turn."""
    from types import SimpleNamespace

    from agentdeck.chat_state import Why, Word
    from agentdeck.web.chat.details import status

    state = SimpleNamespace(word=Word.RESTING, why=Why.FINISHED, confirmed=True)
    one = SimpleNamespace(old_since=None, row=SimpleNamespace(state=state))
    told = status(one, None, asks=asks)
    assert told == ("Asks · waits for your answer" if asks else "Resting · its last turn ended", "")
