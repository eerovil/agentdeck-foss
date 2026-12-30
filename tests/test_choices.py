"""The questions asked in a chat and what was chosen, read afterwards (#6604)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_web import _app_with_state, _client

from agentdeck.models import AskedQuestion
from agentdeck.providers.claude_code import transcripts as claude
from agentdeck.providers.codex import transcripts as codex
from agentdeck.question_answer_store import Advice, NewClaim
from agentdeck.standin import LEFT
from agentdeck.step_questions import DISMISSED, FOR_OWNER_NOTE
from agentdeck.voice_lines import ANSWER_LINE_FI
from agentdeck.web import choices

LEG = "claude_code:test:sid1"
START = datetime(2026, 12, 20, 8, tzinfo=UTC)
OPTIONS = (("Yes, both", "Two"), ("Yes", "One"), ("None of these", ""))


def test_a_claude_transcript_gives_each_question_once_with_its_answer(tmp_path):
    ask = {
        "timestamp": "2026-12-20T08:00:00Z",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "AskUserQuestion",
                    "input": {
                        "questions": [
                            {
                                "question": 'Build "it"?',
                                "options": [
                                    {"label": "Yes", "description": "Now"},
                                    {"label": "No"},
                                ],
                            },
                            {"question": "When?", "options": []},
                        ]
                    },
                }
            ]
        },
    }
    answer = {
        "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]},
        "toolUseResult": {"questions": [], "answers": {'Build "it"?': "Yes"}},
    }
    # The CLI can write one call on two lines, a broken line is skipped, and prose that only
    # names the tool asks nothing.
    prose = {"message": {"content": 'see "AskUserQuestion" and "answers"'}}
    lines = [json.dumps(prose), json.dumps(ask), json.dumps(ask), '{"AskUserQuestion"']
    path = tmp_path / "chat.jsonl"
    path.write_text("\n".join([*lines, json.dumps(answer)]) + "\n")

    assert claude.asked_questions(path) == [
        AskedQuestion(START, 'Build "it"?', (("Yes", "Now"), ("No", "")), "Yes"),
        AskedQuestion(START, "When?", ()),
    ]


def test_a_codex_rollout_gives_its_questions(tmp_path):
    questions = [{"title": "Which?", "options": ["A", {"label": "B", "description": "Bee"}]}]
    call = {
        "type": "function_call",
        "name": "request_user_input_async",
        "arguments": json.dumps({"questions": questions}),
    }
    path = tmp_path / "rollout.jsonl"
    lines = [
        {"payload": {"text": "request_user_input_async"}},
        {"timestamp": "2026-12-20T08:00:00Z", "payload": call},
        {"payload": dict(call, arguments="request_user_input_async {")},
    ]
    path.write_text("\n".join(map(json.dumps, lines)))

    asked = codex.asked_questions(path)
    assert asked == [AskedQuestion(START, "Which?", (("A", ""), ("B", "Bee")))]


@pytest.mark.parametrize(
    "answer, picked, words",
    [
        ("Yes, both", ["Yes, both"], ""),
        ("Yes", ["Yes"], ""),
        ("Yes; and tell me", ["Yes"], "and tell me"),
        ("Yes, both + None of these", ["Yes, both", "None of these"], ""),
        ("Yesterday", [], "Yesterday"),
    ],
)
def test_the_chosen_options_are_told_from_own_words(answer, picked, words):
    options, rest = choices._picked(OPTIONS, answer)
    assert ([label for label, _, chosen in options if chosen], rest) == (picked, words)


@pytest.fixture
def chat(tmp_path, monkeypatch):
    app = _app_with_state(tmp_path)
    db = app.state.control_db
    asks = []
    monkeypatch.setattr(choices, "_asked", lambda *_: asks)

    def ask(prompt, hour, answer=""):
        at = START + timedelta(hours=hour)
        asks.append(AskedQuestion(at, prompt, OPTIONS, answer))

    def claim(key, prompt, answer, hour, source="unknown"):
        at = START + timedelta(hours=hour)
        db.claim_answers(identity, {key: NewClaim("d" + key, answer, prompt)}, at)
        db._write_many(
            "UPDATE question_answer_claims SET source=? WHERE question_key=?", [(source, key)]
        )

    def standin(prompt, text, hour, *, chat="", operation="wc-standin:auto:helper:1", **payload):
        at = (START + timedelta(hours=hour)).isoformat()
        options = [dict(label=label, description=about) for label, about in OPTIONS]
        turn = f"turn-{prompt}-{hour}"
        db._write_many(
            "INSERT INTO standin_turns VALUES(?,1,?,?,?,'',?,?,?,'Automatic')",
            [
                (turn, "github_issue:acme/widgets#7", chat or identity, LEG)
                + (json.dumps([dict(prompt=prompt, options=options)]), at)
                + (json.dumps([dict(reply=text, reason="It is easy to undo.")]),)
            ],
        )
        db._write_many(
            "INSERT INTO standin_sends VALUES(?,?,?,?,?,'Accepted')",
            [(operation + turn, turn, turn, at, json.dumps(dict(payload, text=[text])))],
        )

    identity = app.state.app_state.chat_identity_key(LEG)
    return SimpleNamespace(app=app, db=db, id=identity, ask=ask, claim=claim, standin=standin)


def rows(chat):
    return asyncio.run(choices.chat_choices(chat.app, LEG))


def test_each_choice_says_who_made_it_newest_first(chat):
    for hour, prompt in enumerate(["owner", "standin", "epic", "unknown", "closed", "old", "none"]):
        chat.ask(prompt, hour, "Yes, both" if prompt == "old" else "")
    chat.claim("k0", "owner", "Yes; but soon", 0.5, "owner_form")
    chat.standin("standin", "Yes", 1.5, big=True)
    chat.claim("k2", "epic", "Yes" + FOR_OWNER_NOTE + "acme/widgets#1)", 2.5)
    chat.claim("k3", "unknown", "Yes", 3.5)
    chat.claim("k4", "closed", DISMISSED, 4.5)

    found = rows(chat)

    assert [(r.prompt, r.answer, r.who, r.state) for r in found] == [
        ("none", "", "", "No answer recorded"),
        ("old", "Yes, both", choices.UNKNOWN, ""),
        ("closed", "", "", "Closed without an answer"),
        ("unknown", "Yes", choices.UNKNOWN, ""),
        ("epic", "Yes", "The epic's chat, for you", ""),
        ("standin", "Yes", choices.STANDIN, ""),
        ("owner", "Yes · but soon", choices.OWNER, ""),
    ]
    standin = found[5]
    assert (standin.why, standin.big) == ("It is easy to undo.", True)


def test_the_decks_note_after_an_answer_says_who_gave_it(chat):
    voice = "Yes\n\n" + ANSWER_LINE_FI
    chat.ask("spoken, old", 0, voice)
    chat.ask("spoken", 1)
    chat.claim("k1", "spoken", voice, 2)
    chat.ask("epic, old", 3, "Yes" + FOR_OWNER_NOTE + "acme/widgets#1)")
    assert [(r.answer, r.who) for r in rows(chat)] == [
        ("Yes", "The epic's chat, for you"),
        ("Yes", choices.OWNER),
        ("Yes", choices.OWNER),
    ]


def test_a_question_asked_again_keeps_each_answer_with_its_own_asking(chat):
    chat.ask("Again?", 0)
    chat.ask("Again?", 2)
    chat.claim("k1", "Again?", "Yes", 1, "owner_form")
    chat.claim("k2", "Again?", "None of these", 3, "owner_form")
    assert [r.answer for r in rows(chat)] == ["None of these", "Yes"]


def test_a_long_question_matches_its_shortened_record_and_a_lost_one_still_shows(chat):
    long = "Why? " * 200
    chat.ask(long, 0)
    chat.claim("k1", long[:500], "Yes", 1, "owner_form")
    chat.claim("k2", "Not in the transcript", "Yes", 2, "owner_form")
    chat.standin("Nor this", "Yes", 3)
    assert [(r.prompt, r.who) for r in rows(chat)] == [
        ("Nor this", choices.STANDIN),
        ("Not in the transcript", choices.OWNER),
        (long, choices.OWNER),
    ]


def test_what_the_stand_in_left_says_why(chat, monkeypatch):
    chat.ask("Allow?", 0)
    chat.db.put_question_advice(chat.id, "k1", Advice(LEFT, "", "Yours to allow."), START)
    monkeypatch.setattr(choices, "_open_now", lambda _: {(chat.id, "k1"): "Allow?"})
    (row,) = rows(chat)
    assert (row.state, row.left) == ("Waiting for your answer", "Yours to allow.")

    chat.claim("k1", "Allow?", "Yes", 1, "owner_form")
    (row,) = rows(chat)
    assert (row.answer, row.who, row.left) == ("Yes", choices.OWNER, "Yours to allow.")


def test_the_stand_ins_own_list_covers_every_chat(chat):
    chat.standin("Here", "Yes", 1)
    chat.standin("There", "None of these", 2, chat="another-chat")
    chat.db.put_question_advice("third-chat", "k", Advice(LEFT, "", "Look yourself."), START)
    found = asyncio.run(choices.standin_choices(chat.app))
    assert [(r.prompt, r.answer or r.state, r.chat_id) for r in found] == [
        ("There", "None of these", "another-chat"),
        ("Here", "Yes", chat.id),
        ("", "Left for you, not answered yet", "third-chat"),
    ]
    assert found[0].work_id == "github_issue:acme/widgets#7"


def test_the_panel_lists_the_chats_choices(chat):
    chat.ask("<b>Which?</b>", 0)
    chat.standin("<b>Which?</b>", "Yes", 1, big=True)

    async def get():
        async with _client(chat.app) as client:
            page = await client.get(f"/sessions/{LEG}")
            return page.text, (await client.get(f"/partials/sessions/{LEG}/choices")).text

    page, listed = asyncio.run(get())
    assert 'popovertarget="chat-choices"' in page
    assert "&lt;b&gt;Which?&lt;/b&gt;" in listed
    assert "bigger choice" in listed and "It is easy to undo." in listed
    # A closed row, so the list opens short.
    assert '<details class="choice-row">' in listed


def test_the_stand_ins_own_chat_opens_the_list_of_every_work(chat, monkeypatch):
    chat.standin("There", "Yes", 2, chat="another-chat")
    monkeypatch.setattr("agentdeck.web.routes_partials.helper_of_chat", lambda *_: "stand-in")

    async def get():
        async with _client(chat.app) as client:
            return (await client.get(f"/partials/sessions/{LEG}/choices")).text

    listed = asyncio.run(get())
    assert "in every Work." in listed and "widgets#7" in listed
    assert 'href="/chats/another-chat"' in listed
