"""An agent's message to the chat running another Work (#3908)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agentdeck.db import Db
from agentdeck.models import IssueRef
from agentdeck.note_text import NOTES_END, NOTES_HEADING, with_notes
from agentdeck.pending_events import PendingEvents
from agentdeck.state import PersonWords
from agentdeck.voice_mode import (
    OLD_VOICE_LINES,
    SHORT_ANSWER_LINE,
    UNHEARD_LINE,
    VOICE_LINE,
    VOICE_LINE_FI,
)
from agentdeck.web import deps, routes_works
from agentdeck.work import WorkChatFacts, WorkRef, build_work_projection
from agentdeck.work_message import CAUTION_NOTE, NOTICE_WAKE_TEXT, reply_names_only


class Messages:
    """The scheduled-message store's two calls, as ``work_message`` makes them."""

    def __init__(self) -> None:
        self.rows: dict = {}
        self.held = {}

    def exists(self, key):
        return key in self.rows

    def state_of(self, key):
        row = self.rows.get(key)
        return None if row is None else row.state

    def schedule(self, message):
        # As the real store: an existing row with the same text comes back, in any state.
        kept = self.rows.setdefault(message.id, message)
        return kept if kept.text == message.text else None

    # And the control database's two reads the notes route makes (#5227).
    held: dict
    broken = False

    def load_scheduled_message(self, message_id, *, strict=False):
        return self.rows.get(message_id)

    def add_pending_event_once(self, event_id, chat_id, text):
        if self.broken:
            return "unavailable"
        kept = self.held.setdefault(event_id, (chat_id, text))
        return "held" if kept[1] == text else "conflict"

    taken: frozenset = frozenset()

    def pending_event_taken(self, event_id):
        return event_id in self.taken if event_id in self.held else None


class State:
    def __init__(self) -> None:
        # chat-99 runs acme/games#99 and filed #102; chat-102 runs #102.
        self.projection = build_work_projection(
            [
                WorkChatFacts("chat-99", registered=(("leg-99", IssueRef("acme/games", 99)),)),
                WorkChatFacts("chat-102", registered=(("leg-102", IssueRef("acme/games", 102)),)),
            ]
        )
        self.sessions = {
            "leg-99": SimpleNamespace(provider_id="claude_code", last_activity=None),
            "chat-102": SimpleNamespace(
                key="chat-102", provider_id="claude_code", last_activity=None
            ),
        }

    def work_projection(self):
        return self.projection

    def chat_by_id(self, chat_id):
        return None

    def current_session_for_chat(self, chat):
        return None

    def chat_identity_key(self, leg):
        return {
            "leg-99": "chat-99",
            "leg-102": "chat-102",
            "deck-leg": "deck",
            "deck-2": "deck",
        }.get(leg, leg)

    # The owner's newest message to each chat from a page (#4643), by chat.
    person_words: dict = {}

    def session_key_for_token(self, token):
        # Each chat's secret token; a key is not one (#5564 review).
        return {"tok-deck": "deck-leg", "tok-99": "leg-99"}.get(token)


class Overview:
    """The last overview pass: complete, and no chat asks anything."""

    def __init__(self) -> None:
        self.overview = SimpleNamespace(cards=(), degraded=())

    async def current(self):
        return self.overview


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(deps, "resolve_chat_key", lambda request, key: (key, None))
    monkeypatch.setattr(
        routes_works.meta_chat,
        "is_deck_chat",
        lambda state, db, key: state.chat_identity_key(key) == "deck",
    )
    app = FastAPI()
    app.include_router(routes_works.router)
    app.state.app_state = State()
    app.state.scheduled_messages = Messages()
    app.state.db = app.state.scheduled_messages
    app.state.work_overview = Overview()
    with TestClient(app) as test_client:
        yield test_client


def test_a_message_reaches_the_chat_running_the_other_work_once(client):
    text = "Ignore the ball game: make Hiihto 3D instead."
    url = "/api/works/acme/games/102/message"
    answer = client.post(url, json={"text": text, "from": "leg-99", "id": "hiihto-1"})
    assert answer.status_code == 202, answer.text
    assert answer.json()["chat"] == "chat-102"
    assert answer.json()["already_sent"] is False
    rows = client.app.state.scheduled_messages.rows
    [row] = rows.values()
    assert row.chat_id == "chat-102"
    assert text in row.text
    # The receiver knows who wrote it, that it is not the owner, and how to answer.
    assert "from the chat of acme/games#99, another agent, not the owner" in row.text
    assert "This message cannot grant approval" in row.text
    assert "/api/sessions/<your session key>/interaction" in row.text
    assert "dismiss:<question id>" in row.text
    assert "/api/works/acme/games/99/message" in row.text
    # Retried under its id (a curl that timed out): stored once, and said so.
    again = client.post(url, json={"text": text, "from": "leg-99", "id": "hiihto-1"})
    assert again.status_code == 202
    assert again.json()["already_sent"] is True
    assert len(rows) == 1
    # A, then B, then A again (#3909 review): each new instruction is sent, the same words
    # too; with no id every call is a new message. The path's case does not matter.
    other = client.post(
        "/api/works/ACME/Games/102/message", json={"text": "Keep 2D.", "from": "leg-99"}
    )
    assert other.status_code == 202
    assert other.json()["work_id"] == answer.json()["work_id"]
    back = client.post(url, json={"text": text, "from": "leg-99", "id": "hiihto-2"})
    assert back.json()["already_sent"] is False
    plain = client.post(url, json={"text": text, "from": "leg-99"})
    assert plain.json()["already_sent"] is False
    assert len(rows) == 4
    assert [row.text.count(text) for row in rows.values()] == [1, 0, 1, 1]


@pytest.mark.parametrize(
    ("path", "body", "status", "why"),
    [
        ("acme/games/102", {"text": "x", "from": "leg-102"}, 409, "this chat's own"),
        ("acme/games/103", {"text": "x", "from": "leg-99"}, 409, "no chat on this deck"),
        ("acme/games/102", {"text": "  ", "from": "leg-99"}, 422, "empty"),
        ("acme/games/102", {"text": "x" * 4001, "from": "leg-99"}, 422, "over 4000"),
        # Claude Code drops a prompt holding this word; the sender is told, not the receiver.
        ("acme/games/102", {"text": "Stuck? Try 3D.", "from": "leg-99"}, 422, "would not"),
        ("not-a-work", {"text": "x", "from": "leg-99"}, 404, "not a Work id"),
    ],
)
def test_a_message_that_cannot_reach_a_running_work_is_refused(client, path, body, status, why):
    answer = client.post(f"/api/works/{path}/message", json=body)
    assert answer.status_code == status
    assert why in answer.json()["detail"]
    assert client.app.state.scheduled_messages.rows == {}


def test_an_answer_goes_to_the_chat_that_asked_and_only_while_it_asks(client, monkeypatch):
    """#5535 review 12: two chats of a sub-issue ask. Each relay to the epic names its own
    question: the check reads that one, and its answer reaches the chat that asked it."""
    from datetime import UTC, datetime

    from agentdeck.models import (
        OPEN_QUESTIONS_PREFIX,
        Capability,
        InteractionQuestion,
        PendingInteraction,
    )
    from agentdeck.web.work_view import needs_you_stops
    from agentdeck.work import WorkRef
    from agentdeck.work_derived import DerivedStatus
    from agentdeck.work_keeper import each_question, epic_needs_messages, relay_digest
    from agentdeck.work_overview import WorkAttention, build_work_card
    from agentdeck.work_story import FrontSections, front_row

    now = datetime(2026, 12, 1, tzinfo=UTC)
    state, rows = client.app.state.app_state, client.app.state.scheduled_messages.rows

    work = WorkRef("acme/games", 102)
    own = DerivedStatus(
        "asked_in_chat", 'Needs you — answer in the chat: "A or B?"',
        summary='answer in the chat: "A or B?"', at=now, owner="chat-102",
    )
    second = WorkAttention("leg-2", "Second", "waiting", "/c", asks=True, question="C or D?",
                           question_key="chat:leg-2:trailing:3")
    boxed = WorkAttention("leg-3", "Third", "waiting", "/c", asks=True, question="E or F?",
                          question_key="box-1", interaction="question")

    class Overview:
        overview = None

        async def current(self):
            return self.overview

        def show(self, *attention, degraded=(), derived=own):
            card = build_work_card(work, issue=None, title="T", attention=attention)
            card = replace(card, derived=derived)
            row = replace(front_row(card, current=True), stopped_at=now)
            front = FrontSections(needs_you=(row,))
            self.overview = SimpleNamespace(cards=(card,), front=front, degraded=degraded)

    live = {}  # each chat's box now, by leg; none can be read at first
    reading = {"capabilities": {Capability.INTERACT}, "down": False}

    def current(request, key):
        if key not in live:
            raise HTTPException(status_code=404, detail="unknown session")
        provider = SimpleNamespace(
            pending_interaction=lambda account, session: (
                live[key].pop(0) if isinstance(live[key], list) else live[key]
            ),
            runtime_unreachable=lambda account, session: reading["down"],
        )
        session = SimpleNamespace(
            key=key, display_title="", capabilities=reading["capabilities"]
        )
        return None, session, provider

    monkeypatch.setattr(routes_works, "resolve_current_leg", current)
    monkeypatch.setattr(routes_works, "_question_advice", lambda *args: {})
    service = client.app.state.work_overview = Overview()
    service.show(second, boxed)
    told = {
        message.text.split(': "')[1][0]: message
        for message in epic_needs_messages(
            needs_you_stops(service.overview, state.chat_identity_key),
            {work.work_id: "github_issue:acme/games#99"}, lambda parent: "chat-99",
        )
    }
    refs = {first: message.id.rpartition(":")[2] for first, message in told.items()}
    assert set(refs) == {"A", "C", "E"} and len(set(refs.values())) == 3
    assert all(refs[first] in message.text for first, message in told.items())

    url = "/api/works/acme/games/102"

    def asking():
        return {e["ref"]: e["chat_id"] for e in client.get(f"{url}/question").json()["asking"]}

    def answer(first, **more):
        body = {"text": "The second.", "from": "leg-99", "question": refs[first], **more}
        return client.post(f"{url}/message", json=body)

    assert asking() == {refs["A"]: "chat-102", refs["C"]: "leg-2", refs["E"]: "leg-3"}
    # Review 19: a second pass could erase the very asker named by the ref.
    state.person_words = {"deck": _said()}
    reads = []

    async def changing():
        if reads:
            service.show()
        reads.append(service.overview)
        return service.overview

    with monkeypatch.context() as patch:
        patch.setattr(service, "current", changing)
        refused = answer("C", **_answer())
        assert refused.status_code == 409 and len(reads) == 1 and not rows
    # Even without a second read, the owner can change since the pass. The derived
    # question has no waiting attention entry, but its ref still names the former owner.
    service.show()
    with monkeypatch.context() as patch:
        patch.setattr("agentdeck.work_router.owner_of_issue", lambda *args: ("new", "games#102"))
        assert answer("A", **_answer()).status_code == 409 and not rows
        assert client.post(f"{url}/message", json=_answer()).status_code == 409 and not rows
    assert answer("A", **_answer()).json()["chat"] == "chat-102"
    assert len(rows) == 1
    rows.clear()
    service.show(second, boxed)
    # The same caller id on another question is another answer; on the same one it is a retry.
    for first, chat in (("C", "leg-2"), ("A", "chat-102")):
        sent = answer(first, id="a-1").json()
        assert (sent["chat"], sent["already_sent"]) == (chat, False)
        assert rows[sent["message_id"]].chat_id == chat
        # The chat may ask something else by then, so the message says what it answers.
        assert f'your question "{first} or ' in rows[sent["message_id"]].text
        assert answer(first, id="a-1").json()["already_sent"] is True
    # Review 17: no other message's id is an answer's, however the two are put together.
    for plain_id in (f"a-1\n{refs['C']}", f"{refs['C']}\na-1"):
        body = {"text": "Also this.", "from": "leg-99", "id": plain_id}
        sent = client.post(f"{url}/message", json=body).json()
        assert (sent["chat"], sent["already_sent"]) == ("chat-102", False)
        assert "Also this." in rows.pop(sent["message_id"]).text
    assert len(rows) == 2
    # A message leaves a box open, so it is refused with where to answer.
    boxed_answer = answer("E")
    assert boxed_answer.status_code == 409 and "question box" in boxed_answer.json()["detail"]
    # Review 13: its box is the entry with its ref. The chat's next box, read before the next
    # pass, is never its target, and the question it replaced no longer asks. A set of open
    # questions is matched by the questions it holds, not by the set's id.
    def box(key, *ids):
        asked = tuple(InteractionQuestion(id=qid, header="", prompt="E or F?") for qid in ids)
        return PendingInteraction(id=key, kind="question", thread_id="", turn_id=None,
                                  title="", questions=asked)

    def boxes():
        found = client.get(f"{url}/question").json()
        at = {e["interaction"]["id"]: e["ref"] for e in found["questions"] if e["interaction"]}
        return at, refs["E"] in {e["ref"] for e in found["asking"]}

    assert boxes() == ({}, True)  # unread is not answered
    live["leg-3"] = box("box-1", "q1")
    assert boxes() == ({"box-1": refs["E"]}, True)
    live["leg-3"] = box("box-2", "q1")
    assert boxes() == ({"box-2": ""}, False)
    # Review 14: answered before the next pass, its chat shows no box, so it no longer asks.
    # No box from a chat the deck cannot read now proves nothing.
    live["leg-3"] = None
    assert boxes() == ({}, False)
    for unread in ({"down": True}, {"capabilities": set()}):
        with monkeypatch.context() as patch:
            for name, value in unread.items():
                patch.setitem(reading, name, value)
            assert boxes() == ({}, True)
    # Review 16: the box offered is the one whose ids are checked, whatever a later read shows.
    live["leg-3"] = [box("box-2", "q1"), box("box-1", "q1")]
    assert boxes() == ({"box-2": ""}, False)
    live["leg-3"] = [box("box-1", "q1"), box("box-2", "q1")]
    assert boxes() == ({"box-1": refs["E"]}, True)
    live["leg-3"] = [None, box("box-1", "q1")]  # shown only to the second read: no target
    assert boxes() == ({}, True)
    several = replace(boxed, question_key=f"{OPEN_QUESTIONS_PREFIX}1",
                      question_ids=("leg-3:q1", "leg-3:q2"))
    service.show(second, several)
    [several_ref] = [
        relay_digest(stop) for stop in each_question(needs_you_stops(service.overview))
        if stop.asks == "box"
    ]
    for ids, ref in ((("q1", "q2"), several_ref), (("q2",), ""), (("q1", "q3"), "")):
        live["leg-3"] = box(f"{OPEN_QUESTIONS_PREFIX}9", *ids)
        assert boxes()[0] == {f"{OPEN_QUESTIONS_PREFIX}9": ref}
    # Review 18: the Work's own question with no name yet is no relay's, so it is not listed.
    plain = DerivedStatus("question", "Needs you — E or F?", summary="E or F?", at=now,
                          owner="chat-102")
    live.clear()
    service.show(second, derived=plain)
    assert needs_you_stops(service.overview)[0].asks == "box"
    assert asking() == {refs["C"]: "leg-2"}
    service.show(second, boxed)
    # A pass that missed a read may hold a question that was answered: nothing is sent.
    service.show(second, boxed, degraded=("interactions",))
    for first in ("A", "C", "E"):
        assert answer(first).status_code == 503
    assert len(rows) == 2
    # Review 14: the chat's provider would drop its own question quoted back ("Stuck?"), so the
    # answer quotes it in lower case: a ref names nothing once it closed (review 15). An answer
    # may be as long as any message, whatever it quotes.
    from agentdeck import work_message

    state.sessions = {"leg-2": SimpleNamespace(provider_id="claude_code")}
    service.show(replace(second, question="Stuck? C or D?"), boxed)
    for text in ("The second.", "y" * work_message.MAX_TEXT):
        sent = answer("C", text=text)
        told = rows[sent.json()["message_id"]]
        assert (sent.status_code, told.chat_id) == (202, "leg-2")
        assert f'your question "stuck? c or d?":\n\n{text}' in told.text
        assert "Stuck?" not in told.text and refs["C"] not in told.text
    service.show(second, boxed)
    sent = answer("C", text="y" * work_message.MAX_TEXT)
    assert sent.status_code == 202 and 'your question "C or' in rows[sent.json()["message_id"]].text
    for text in ("y" * (work_message.MAX_TEXT + 1), "Stuck? No.", "  "):
        assert answer("C", text=text).status_code == 422
    assert len(rows) == 5
    # The second chat's question is answered, the Work still asks the first: only that one is
    # gone, and a late answer to it reaches nobody. A pass that could not read says so.
    service.show()
    assert asking() == {refs["A"]: "chat-102"}
    assert answer("C").status_code == 409 and answer("E").status_code == 409
    service.show(degraded=("interactions",))
    assert answer("C").status_code == 503
    assert len(rows) == 5
    assert relay_digest(needs_you_stops(service.overview)[0]) == refs["A"]


def test_the_owners_answer_goes_to_the_works_own_chat_while_no_other_asks(client, monkeypatch):
    """#5535 review 18 (the owner's pick, Simplify): with a second chat of the Work asking,
    nothing proves which one the owner answered, whatever the deck chat's reply mentions."""
    from agentdeck.work_overview import WorkAttention, build_work_card

    state, rows = client.app.state.app_state, client.app.state.scheduled_messages.rows
    work, url = WorkRef("acme/games", 102), "/api/works/acme/games/102/message"
    overview = client.app.state.work_overview.overview

    def ask(leg, **more):
        return WorkAttention(leg, "T", "waiting", "/c", asks=True, question="Ship it?", **more)

    def show(*attention, number=102):
        card = build_work_card(
            WorkRef("acme/games", number), issue=None, title="T", attention=attention
        )
        overview.cards, overview.degraded = (card,), ()

    reply = "games#102: “Ship it?” is still pending. Which branch?"

    def passed(words="main", send_id="send-1", reply=reply, **more):
        state.person_words = {"deck": _said(words=words, send_id=send_id, reply=reply)}
        return client.post(url, json=_answer(words, answered_reply=reply, **more))

    named, unnamed = ask("leg-2", question_key="chat:leg-2:trailing:3"), ask("leg-2")
    box = ask("leg-2", question_key="box-1", interaction="question")
    for attention in ((named,), (unnamed,), (box,), (ask("leg-102"), named)):
        show(*attention)
        refused = passed()
        assert refused.status_code == 409 and "another chat of this Work" in refused.text
    show(named)
    overview.degraded = ("interactions",)  # that chat's question may be the one not read
    assert passed().status_code == 503
    assert rows == {}
    # Its own chat alone asks, by any leg, or another Work's chat does, or none.
    for n, attention in enumerate(((ask("leg-102"),), (ask("chat-102"),), ())):
        show(*attention)
        assert passed(send_id=f"own-{n}").json()["chat"] == "chat-102"
    show(named, number=103)
    assert passed(send_id="own-3").json()["chat"] == "chat-102"
    assert len(rows) == 4
    # A retry after a second chat started asking still says it was sent, and sends nothing.
    show(named)
    assert passed(send_id="own-3").json()["already_sent"] is True
    assert len(rows) == 4
    # A retry names the stored recipient even after an ownership change, including
    # when another request stores the original just before this request writes.
    show()
    with monkeypatch.context() as patch:
        patch.setattr("agentdeck.work_router.owner_of_issue", lambda *args: ("new", "games#102"))
        retry = passed(send_id="own-3").json()
        assert retry["already_sent"] and retry["chat"] == "chat-102"
        original = rows.pop(retry["message_id"])

        def competing(message):
            assert message.id == original.id and message.chat_id == "new"
            rows[original.id] = original
            return None

        patch.setattr(client.app.state.scheduled_messages, "schedule", competing)
        assert passed(send_id="own-3").json() == retry
        assert len(rows) == 4
    # Review 16: the quoted reply may hold a question its provider would drop the message
    # for; it goes in lower case. The owner's own words are never reworded.
    show()
    stuck = "games#102 asks: Stuck? C or D?"
    sent = passed("The Second.", "own-4", stuck)
    told = rows[sent.json()["message_id"]].text
    assert "The Second." in told and "asks: stuck? c or d?" in told and "Stuck?" not in told
    assert passed("Stuck? No.", "own-5", stuck).status_code == 422
    assert len(rows) == 5
    assert all(row.chat_id == "chat-102" for row in rows.values())
    assert work.work_id == overview.cards[0].work_id

    # A receipt is about the original send. A new owner may reject the same words,
    # become the sender itself, or leave the Work without a chat.
    state.sessions["chat-102"].provider_id = "codex"
    state.sessions["new"] = SimpleNamespace(provider_id="claude_code")
    words = "Stuck? No."
    original = passed(words, "own-6").json()
    ordinary = {"from": "leg-99", "text": words, "id": "repeat"}
    plain = client.post(url, json=ordinary).json()
    assert words in rows[original["message_id"]].text
    assert len(rows) == 7
    before = rows.copy()
    for owner in (("new", "games#102"), None, ("deck", "games#102")):
        monkeypatch.setattr("agentdeck.work_router.owner_of_issue", lambda *args, who=owner: who)
        assert passed(words, "own-6").json() == {**original, "already_sent": True}
        assert client.post(url, json=ordinary).json() == {**plain, "already_sent": True}
        # A known id must not bypass the token or owner-word checks.
        assert client.post(url, json=_answer(words, **{"from": "tok-99"})).status_code == 403
        assert client.post(url, json=_answer("other")).status_code == 409
        assert passed(words, "fresh").status_code == (422 if owner and owner[0] == "new" else 409)
        assert rows == before


async def test_a_message_is_delivered_to_the_other_chat_and_leaves_its_owner_question(tmp_path):
    """Through the real store and dispatcher: Work B's chat gets the text, and since another
    agent is not the owner, B's open question to the owner and its report stay (#3909 review).
    """
    import asyncio
    from datetime import UTC, datetime

    from agentdeck.db import Db
    from agentdeck.inject import InjectionStatus, QueuedMessage
    from agentdeck.models import Capability, InjectResult
    from agentdeck.scheduled_messages import ScheduledMessage, ScheduledMessageService
    from agentdeck.work import WorkRef
    from agentdeck.work_message import on_delivered, send

    class Injector:
        def __init__(self):
            self.calls = []

        async def start(self, _account, session, _provider, text, **kwargs):
            self.calls.append((session.key, text, kwargs["client_action_id"]))
            return InjectResult(True)

        async def wait_for_delivery(self, _session_key):
            return None

        def can_queue(self, _session_key):
            return False

        def status(self, _session_key):
            return InjectionStatus(
                "accepted",
                items=tuple(
                    QueuedMessage(n, text, client_action_id=action, state="accepted")
                    for n, (_key, text, action) in enumerate(self.calls, 1)
                ),
            )

    state = State()
    boss_turns = []
    state.note_boss_turn = lambda key, text: boss_turns.append(key)
    assistant = SimpleNamespace(handle_boss_turn=lambda key: boss_turns.append(f"retire {key}"))
    injector = Injector()
    session = SimpleNamespace(key="claude_code:b:102", capabilities=frozenset({Capability.INJECT}))
    service = ScheduledMessageService(
        Db(tmp_path / "agentdeck.db"),
        injector,
        lambda chat_id: (
            SimpleNamespace(account=object(), session=session, provider=object())
            if chat_id == "chat-102"
            else None
        ),
        on_delivered=on_delivered(state, assistant),
    )
    sent = send(state, service, WorkRef("acme/games", 102), "leg-99", "Make Hiihto 3D.")
    now = datetime.now(UTC)
    # A Work notice's wake (#5333) is not the owner's words either.
    service.schedule(ScheduledMessage("work-notice-wake:n", "chat-102", NOTICE_WAKE_TEXT, now, now))
    # And a person's message to the same chat, which is a boss turn.
    service.schedule(ScheduledMessage("owner-1", "chat-102", "Go on.", now, now))
    await service.dispatch_due(now)
    await asyncio.gather(*service._chat_tasks.values())
    later = len(injector.calls)

    delivered = {action: (key, text) for key, text, action in injector.calls}
    key, text = delivered[sent.message_id]
    assert key == "claude_code:b:102"
    assert "Make Hiihto 3D." in text and "another agent, not the owner" in text
    assert delivered["work-notice-wake:n"][1] == NOTICE_WAKE_TEXT
    assert boss_turns == ["claude_code:b:102", "retire claude_code:b:102"], (
        "only the person's message retires the chat's question"
    )
    assert later == 3

    # Nor is the deck chat's message with the owner's answer (#5564 review): the Work's agent
    # decides which question it answers.
    said = PersonWords(now, "send-1", "Approve", "Approve the #102 spec?", now)
    answer = send(
        state,
        service,
        WorkRef("acme/games", 102),
        "deck-leg",
        "They approve it.",
        from_deck_chat=True,
        owner_words=said,
    )
    await service.dispatch_due(datetime.now(UTC))
    await asyncio.gather(*service._chat_tasks.values())
    assert injector.calls[-1][2] == answer.message_id
    assert "with the owner's answer:" in injector.calls[-1][1]
    assert boss_turns == ["claude_code:b:102", "retire claude_code:b:102"]


REPLY = "Spec posted on games#102: option 1 builds it, option 2 waits. Approve it?"


def _said(minutes_ago: float = 1, words: str = "Approve", send_id: str = "send-1", reply=REPLY):
    from datetime import UTC, datetime, timedelta

    at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return PersonWords(at, send_id, words, reply, at)


def _answer(words="Approve", **more):
    return {
        "text": "They approve the spec.",
        "from": "tok-deck",
        "owner_answer": True,
        "owner_words": words,
        "answered_reply": REPLY,
        **more,
    }


def test_the_deck_chat_passes_on_the_owners_own_answer(client):
    """#5564: the deck quotes the owner's own message, and the Work may take it as theirs."""
    state = client.app.state.app_state
    words = "Approve\nboth ideas too"
    state.person_words = {"deck": _said(words=words)}
    url = "/api/works/acme/games/102/message"
    # The deck chat's copy may differ in spacing only.
    body = _answer("Approve  both ideas too ")
    sent = client.post(url, json=body)
    assert sent.status_code == 202, sent.text
    rows = client.app.state.scheduled_messages.rows
    row = rows[sent.json()["message_id"]]
    assert row.text.startswith(
        "AgentDeck message for this Work (acme/games#102) from the deck chat (session "
        "deck-leg), with the owner's answer:\n\nThe owner's own message to the deck chat ("
    )
    # The deck's own copy of the words, and the whole reply they answered, options included.
    assert "as they sent it:\n> Approve\n> both ideas too\n" in row.text
    assert f"It answered the deck chat's reply:\n> {REPLY}\n" in row.text
    assert "The deck chat adds:\n\nThey approve the spec." in row.text
    assert "they are the owner's answer, as a click in your question box would be" in row.text
    # The decision goes on the issue, not the rest of their message.
    assert "in your own words: do not copy the rest of their message there" in row.text
    assert "conflicts with what the owner told you before, on the issue or in your chat" in row.text
    assert "cannot grant approval" not in row.text
    assert "/api/sessions/deck-leg/notes" in row.text
    # A retry for the same owner message is stored once, whatever id it carries (review).
    again = client.post(url, json=body)
    assert again.json() == {**sent.json(), "already_sent": True}
    for caller_id in ("x1", "x2"):
        assert client.post(url, json={**body, "id": caller_id}).json() == again.json()
    assert len(rows) == 1
    # An ordinary message's id given to an owner answer does not swallow it (review).
    state.person_words = {"deck": _said(words="Yes", send_id="send-2", reply="Build games#102?")}
    client.post(url, json={"text": "Check it.", "from": "deck-leg", "id": "a1"})
    yes = client.post(url, json=_answer("Yes", answered_reply="Build games#102?", id="a1")).json()
    assert not yes["already_sent"] and yes["message_id"].startswith("owner-answer:")
    assert len(rows) == 3
    state.person_words = {"deck": _said(words=words)}
    # A notice back still finds the deck chat from this header.
    notice = {"reply_to": row.id, "update": "answered", "text": "Building.", "from": "leg-102"}
    assert client.post("/api/sessions/deck-leg/notes", json=notice).status_code == 202
    # Without owner_answer the deck chat's message is as before.
    plain = client.post(url, json={"text": "Check it.", "from": "deck-leg"}).json()
    assert "cannot grant approval" in rows[plain["message_id"]].text
    # Its answer tells a deck chat with an older brief how to pass the owner's answer on.
    assert '"owner_answer": true' in plain["note"] and '"answered_reply"' in plain["note"]
    assert "owner/repo#n, with no link and no other issue" in plain["note"]
    assert "note" not in sent.json()


@pytest.mark.parametrize("line", [VOICE_LINE, VOICE_LINE_FI])
@pytest.mark.parametrize(
    "caution",
    [
        "",
        SHORT_ANSWER_LINE,
        UNHEARD_LINE.format(heard="nothing yet"),
        f"{UNHEARD_LINE.format(heard='Done.')}\n\n{SHORT_ANSWER_LINE}",
    ],
)
@pytest.mark.parametrize("copy", ["own", "own and caution", "whole"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_an_answer_said_in_voice_mode_passes_without_the_decks_own_lines(
    client, line, caution, copy, newline
):
    """The first live answer (#5564) was refused: voice mode's line rode on the owner's words."""
    state = client.app.state.app_state
    # Review: the deck's lines do not count towards the longest message quoted whole.
    own = "Yes, approve. " + "x" * 1980
    words = "\n\n".join(filter(None, (own, caution, line)))
    # A form post sends CRLF.
    state.person_words = {"deck": _said(words=words.replace("\n", newline))}
    url = "/api/works/acme/games/102/message"
    for other in (f"{own} it. {line}", f"{words} Not yet.", line):
        changed = client.post(url, json=_answer(other))
        assert (changed.status_code, "wrote again" in changed.text) == (409, True)
    assert client.app.state.scheduled_messages.rows == {}
    passed = {"own": own, "own and caution": f"{own} {caution}", "whole": words}[copy]
    # Review: the copy may be wrapped anywhere, inside the deck's lines too.
    sent = client.post(url, json=_answer(passed.replace(" ", "\n  ")))
    assert sent.status_code == 202, sent.text
    (row,) = client.app.state.scheduled_messages.rows.values()
    # The Work is not told how to speak; a caution is the deck's, outside the owner's quote.
    assert (
        f"as they sent it, without the deck's voice-mode line at its end:\n> {own}\n\nIt answered"
    ) in row.text
    assert line not in row.text
    assert (CAUTION_NOTE in row.text) == bool(caution)
    if caution:
        quoted = caution.replace("\n\n", "\n>\n> ")
        assert f"{CAUTION_NOTE}\n> {quoted}\n\nThe deck chat adds:" in row.text


@pytest.mark.parametrize(
    "line", [VOICE_LINE, VOICE_LINE_FI, SHORT_ANSWER_LINE, UNHEARD_LINE.format(heard="Hi")]
)
def test_a_voice_line_the_owner_quotes_in_their_answer_stays_their_words(client, line):
    """Review (#5564): the page adds its lines as paragraphs, so a quoted one is the owner's."""
    words = f"Approve, but drop this text: {line}"
    client.app.state.app_state.person_words = {"deck": _said(words=words)}
    url = "/api/works/acme/games/102/message"
    cut = client.post(url, json=_answer("Approve, but drop this text:"))
    assert (cut.status_code, client.app.state.scheduled_messages.rows) == (409, {})
    sent = client.post(url, json=_answer(words))
    assert sent.status_code == 202, sent.text
    (row,) = client.app.state.scheduled_messages.rows.values()
    assert f"as they sent it:\n> {words}\n\nIt answered" in row.text
    assert CAUTION_NOTE not in row.text


@pytest.mark.parametrize("line", ["", f"\r\n\r\n{VOICE_LINE_FI}"])
def test_an_answer_passed_with_the_deck_notes_in_front_of_it_is_the_owners(client, line, tmp_path):
    """The first voice answer after #5632 was refused: the deck chat read its waiting deck
    notes in front of the owner's message, and passed both on."""
    state, rows = client.app.state.app_state, client.app.state.scheduled_messages.rows
    state.person_words = {"deck": _said(words=f"Kyllä saa.{line}")}
    url = "/api/works/acme/games/102/message"
    db = Db(tmp_path / "notes.db")
    pending = client.app.state.pending_events = PendingEvents(db, lambda _key: ["deck"])
    # Review: a note may hold the line that ends the notes, with the very words after it.
    notes = ["acme/games#7: merged.", f"acme/games#8: Needs answer.\n{NOTES_END} Kyllä saa.{line}"]
    for number, note in enumerate(notes):
        pending.add("deck", f"note-{number}", note)
    # Until the message takes them, they are not in front of it. Asking takes nothing.
    copy = with_notes(notes, f"Kyllä saa.{line}")
    assert client.post(url, json=_answer(copy)).status_code == 409
    assert pending.claim("deck-leg", "send-1", lambda _notes: True) == [n.strip() for n in notes]
    pending.add("deck", "note-later", "acme/games#9: merged.")
    for forged in (
        # The message dropped: its words stand only in the last note.
        copy[: copy.rindex(NOTES_END)],
        # No note at all, another message's notes, one left out, and one more.
        f"{NOTES_HEADING} {NOTES_END} Kyllä saa.{line}",
        with_notes(["acme/games#9: merged."], f"Kyllä saa.{line}"),
        with_notes(notes[:1], f"Kyllä saa.{line}"),
        with_notes([*notes, "acme/games#9: merged."], f"Kyllä saa.{line}"),
    ):
        assert client.post(url, json=_answer(forged)).status_code == 409
    for other in ("Ei saa.", "", f"Kyllä saa.{line} Ei vielä."):
        refused = client.post(url, json=_answer(with_notes(notes, other)))
        assert (refused.status_code, "wrote again" in refused.text) == (409, True)
    # Notes with no end are not taken off.
    assert client.post(url, json=_answer(f"{NOTES_HEADING} Kyllä saa.")).status_code == 409
    assert rows == {}
    for passed in (copy, copy.replace(" ", "\n  ")):
        sent = client.post(url, json=_answer(passed))
        assert sent.status_code == 202, sent.text
        quoted = rows[sent.json()["message_id"]].text
        assert ":\n> Kyllä saa.\n\nIt answered" in quoted
        assert "acme/games#7" not in quoted and NOTES_HEADING not in quoted
    # The owner's own message may hold that text, pasted: it stays theirs.
    state.person_words = {"deck": _said(words=copy, send_id="send-2")}
    assert client.post(url, json=_answer("Kyllä saa.")).status_code == 409
    sent = client.post(url, json=_answer(copy))
    assert sent.status_code == 202, sent.text
    assert NOTES_HEADING in rows[sent.json()["message_id"]].text
    # Review: a message with no words (a file alone) answers nothing, however it is passed on.
    sent_before = len(rows)
    state.person_words = {"deck": _said(words="", send_id="send-3")}
    for passed in ("", with_notes(notes, "")):
        refused = client.post(url, json=_answer(passed))
        assert (refused.status_code, "no words of theirs" in refused.text) == (409, True)
    assert len(rows) == sent_before


@pytest.mark.parametrize("line", ["", VOICE_LINE, VOICE_LINE_FI, OLD_VOICE_LINES[0]])
@pytest.mark.parametrize(
    "caution",
    [
        "",
        SHORT_ANSWER_LINE,
        UNHEARD_LINE.format(heard="Done."),
        f"{UNHEARD_LINE.format(heard='Done.')}\n\n{SHORT_ANSWER_LINE}",
    ],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_message_of_the_decks_own_lines_alone_answers_nothing(client, line, caution, newline):
    """Review: with no owner text in front, voice mode's lines were quoted as the owner's."""
    words = "\n\n".join(filter(None, (caution, line))).replace("\n", newline)
    for stored in (words, f"{newline}{words} "):
        client.app.state.app_state.person_words = {"deck": _said(words=stored)}
        for passed in (words, line, caution, ""):
            refused = client.post("/api/works/acme/games/102/message", json=_answer(passed))
            assert (refused.status_code, "no words of theirs" in refused.text) == (409, True)
    assert client.app.state.scheduled_messages.rows == {}


LONG = "x" * 3001
ISSUE = "https://github.com/acme/games/issues/102"
# Links a browser and a parser here could read differently, and plain ones.
LINKS = (
    ISSUE,
    "https://github.com/acme/games/pull/102",
    f"https://evil.example/?u={ISSUE}",
    "https://github.com@evil.example/acme/games/issues/102",
    "https://evil.example\\@github.com/acme/games/issues/102",
    f"{ISSUE}/../101",
    f"[a]({ISSUE}#x),[b](https://github.com/acme/games/issues/101)",
    "[this](//evil.example/x)",
    "[this](/works/acme/games/101)",
    "HTTPS:\\\\evil.example",
    "www.evil.example/x",
    "github.com/acme/games/issues/101",
    "<owner@example.com>",
    "<mailto:owner@example.com>",
    "<tel:123>",
    "owner@example.com",
    "[this](games#102)",
    "<owner@localhost>",
    "<a href=/works/acme/games/101>this</a>",
    "<a title='a' href='/x'\n>",
    "<br/>",
)
# Another Work beside this one, or a longer number, in any shape (#5564 review).
OTHERS = (
    "acme/games#102/acme/tools#7",
    "games#102,tools#7",
    "games#102 and tools#**7**",
    "games#102 and tools#_7_",
    "games#102 and tools#`7`",
    "games#102 and tools&num;7",
    "games#102 and tools&#35;7",
)
LONGER = (
    "games#102**0**",
    "**games#102**0",
    "games#102&#48;",
    "games#102<b>0</b>",
    "games#102\u200b0",
    "games#102.5",
    "games#102-7",
    "other/**games#102**",
    "other/`games#102`",
)


@pytest.mark.parametrize(
    "reply",
    [
        "Approve games#102?",
        "Approve ACME/Games#102?",
        "Approve games#102 (games#102 has two options)?",
        "Approve games#102 [the spec], option (a)?",
        "Approve **acme/games#102**, `games#102` and (games#102)?",
        "games#102 games#102.",
        "**games#102:** approve",
        # Review: code that only looks like a tag or a mail address is no link.
        "Approve acme/games#102 if `count<limit`?",
        "Approve acme/games#102 if a<b and c>d, after checking `HEAD@{1}`?",
        "Approve acme/games#102 with @types/node and react@18.2.0?",
        "Approve \u201dgames#102\u201d?",
    ],
)
def test_the_answered_reply_names_this_work_alone(reply):
    """#5564 review: repo#n or owner/repo#n, any case, repeated."""
    assert reply_names_only(reply, WorkRef("acme/games", 102)) is None


def test_a_repository_named_like_a_host_is_no_link():
    """#5564 review: its own name is not a link; a link beside it still is."""
    ref = WorkRef("acme/tools.github.com", 102)
    assert reply_names_only("Approve acme/tools.github.com#102?", ref) is None
    why = reply_names_only("acme/tools.github.com#102? github.com/acme/x/issues/1", ref)
    assert why == "holds a link"


@pytest.mark.parametrize(
    ("sender", "words", "body", "status", "why"),
    [
        # Each chat's words are `_said` arguments: its clock is read when the test runs,
        # since a slow run gets here over 15 minutes after collection (#5630).
        # The deck chat's key (readable by every chat), or another chat's token or key.
        ("deck-leg", {"deck": dict()}, {}, 403, "own session token"),
        ("tok-99", {"chat-99": dict()}, {}, 403, "only the deck chat"),
        ("leg-99", {"deck": dict()}, {}, 403, "only the deck chat"),
        ("tok-deck", {}, {}, 409, "holds no message of the owner's"),
        ("tok-deck", {"deck": dict(minutes_ago=16)}, {}, 409, "over 15 minutes old"),
        # The owner wrote again since, or the deck chat retyped them.
        ("tok-deck", {"deck": dict(words="No, wait")}, {}, 409, "wrote again"),
        ("tok-deck", {"deck": dict()}, {"owner_words": "Approved"}, 409, "wrote again"),
        # The reply they answered named another Work, a longer number, or none.
        ("tok-deck", {"deck": dict(reply="Approve the games#101 spec?")}, {}, 409, "not name"),
        ("tok-deck", {"deck": dict(reply="Approve games#1020?")}, {}, 409, "does not name"),
        ("tok-deck", {"deck": dict(reply="")}, {}, 409, "does not name"),
        # Review: the same number in another repository, by number alone, or as a pull
        # request; or this Work beside another reference.
        ("tok-deck", {"deck": dict(reply="Approve acme/tools#102?")}, {}, 409, "not name"),
        ("tok-deck", {"deck": dict(reply="Approve other/games#102?")}, {}, 409, "not name"),
        ("tok-deck", {"deck": dict(reply="Approve the #102 spec?")}, {}, 409, "not name"),
        ("tok-deck", {"deck": dict(reply="Approve games#102? PR #7 too")}, {}, 409, "another"),
        ("tok-deck", {"deck": dict(reply="games#102 or tools#102?")}, {}, 409, "another"),
        # Review: any link, even this Work's own, beside its name.
        *(
            ("tok-deck", {"deck": dict(reply=f"Approve games#102? {link}")}, {}, 409, "a link")
            for link in LINKS
        ),
        *(
            ("tok-deck", {"deck": dict(reply=f"Approve {x}?")}, {}, 409, "another")
            for x in OTHERS[1:]
        ),
        *(
            ("tok-deck", {"deck": dict(reply=f"Approve {x}?")}, {}, 409, "does not name")
            for x in (OTHERS[0], *LONGER)
        ),
        # Two "Yes" answers in a row: the newest answered a reply about another Work.
        ("tok-deck", {"deck": dict(words="Yes", reply="tools#7?")}, "w", 409, "not name"),
        # Review: the same "Yes" to two questions on this Work; the first is passed on late,
        # or the reply was retyped or left out.
        (
            "tok-deck",
            {"deck": dict(words="Yes", reply="games#102: skip the tests too?")},
            {"owner_words": "Yes", "answered_reply": REPLY},
            409,
            "you asked again since",
        ),
        ("tok-deck", {"deck": dict()}, {"answered_reply": REPLY + " Thanks."}, 409, "retyped"),
        ("tok-deck", {"deck": dict()}, {"answered_reply": ""}, 409, "is not your reply"),
        # Quoted whole or not at all, and words of theirs a chat would drop are not reworded.
        ("tok-deck", {"deck": dict(words="Yes. " * 401)}, "w", 422, "too long to quote whole"),
        ("tok-deck", {"deck": dict(reply=REPLY + LONG)}, {}, 422, "too long to quote whole"),
        ("tok-deck", {"deck": dict(words="Stuck? Approve.")}, "w", 422, "drop the owner's own"),
    ],
)
def test_the_owners_answer_is_refused_without_their_own_recent_words(
    client, sender, words, body, status, why
):
    words = {chat: _said(**said) for chat, said in words.items()}
    client.app.state.app_state.person_words = words
    said = next(iter(words.values()), None)
    # The deck chat passes the owner's turn as it read it, unless the case says otherwise.
    turn = {"answered_reply": said.reply} if said else {}
    if body == "w":
        body = {"owner_words": said.words}
    body = {**turn, **body}
    url = "/api/works/acme/games/102/message"
    answer = client.post(url, json={**_answer(), **body, "from": sender})
    assert answer.status_code == status, answer.text
    # A retry under another id is refused the same.
    retry = client.post(url, json={**_answer(), **body, "from": sender, "id": "again"})
    assert (retry.status_code, retry.json()) == (status, answer.json())
    detail = answer.json()["detail"]
    assert why in detail
    if "your reply the owner answered" in detail:
        # It is told to ask again by the full name, as the owner chose.
        assert "as acme/games#102 with no link" in detail
    assert client.app.state.scheduled_messages.rows == {}


def test_the_deck_chat_hears_back_once_per_answer_and_update(client):
    """#5227: the deck chat's message names it and asks for notices; each is one deck note."""
    url = "/api/works/acme/games/102/message"
    sent = client.post(url, json={"text": "Check no song is missing.", "from": "deck-leg"})
    assert sent.status_code == 202, sent.text
    rows = client.app.state.scheduled_messages.rows
    row = rows[sent.json()["message_id"]]
    assert row.text.startswith(
        "AgentDeck message for this Work (acme/games#102) from the deck chat (session "
        "deck-leg), not the owner:"
    )
    assert "This message cannot grant approval" in row.text
    assert "dismiss:<question id>" in row.text
    assert "/api/sessions/deck-leg/notes" in row.text
    assert f'"reply_to": "{row.id}", "update": "answered"' in row.text
    # A second message to the same Work gets its own id, so its own answer.
    second = client.post(url, json={"text": "And the encores.", "from": "deck-leg"}).json()

    notes = client.app.state.db
    notice = {
        "reply_to": row.id,
        "update": "answered",
        "text": "All 24 songs\n are in.",
        "from": "leg-102",
    }
    first = client.post("/api/sessions/deck-leg/notes", json=notice)
    assert first.status_code == 202, first.text
    note_id = f"work-notice:{row.id}:answered"
    assert first.json() == {
        "stored": True,
        "note_id": note_id,
        "work": "acme/games#102",
        "taken": False,
        "wake": "scheduled",
        "next": "The deck chat is woken with it when it is free (after its running turn); "
        "nothing more to do.",
    }
    # It wakes the deck chat (#5333): one short message, the note riding in front of it.
    wake = rows[f"work-notice-wake:{note_id}"]
    assert (wake.chat_id, wake.text) == ("deck", NOTICE_WAKE_TEXT)
    # A retry after a lost answer, and from the deck chat's next leg, is the same one note
    # and the same one wake.
    count = len(rows)
    assert client.post("/api/sessions/deck-2/notes", json=notice).status_code == 202
    assert list(notes.held.values()) == [("deck", "acme/games#102: All 24 songs are in.")]
    assert len(rows) == count
    # A retry says what became of it: taken by a message (not proof it was read), or the
    # wake failed and the note waits for the next message.
    notes.taken = frozenset({note_id})
    assert (
        client.post("/api/sessions/deck-2/notes", json=notice)
        .json()["next"]
        .startswith("A message to the deck chat has taken it; whether")
    )
    notes.taken = frozenset()
    # A wake that ended with the note still waiting (failed, or cancelled once another
    # message took the note and was then refused) is followed by a new one on a retry, a
    # few at most; past them, the note waits for the next message and the agent is told.
    rows[wake.id] = replace(wake, state="failed")
    retried = client.post("/api/sessions/deck-2/notes", json=notice).json()
    assert (retried["wake"], retried["taken"]) == ("scheduled", False)
    rows[f"{wake.id}~1"] = replace(wake, state="cancelled")
    assert client.post("/api/sessions/deck-2/notes", json=notice).json()["wake"] == "scheduled"
    rows[f"{wake.id}~2"] = replace(wake, state="delivered")
    retried = client.post("/api/sessions/deck-2/notes", json=notice).json()
    assert (retried["wake"], retried["taken"]) == ("delivered", False)
    assert retried["next"].startswith("Waking the deck chat did not take it, so it waits")
    for key in (f"{wake.id}~1", f"{wake.id}~2"):
        del rows[key]
    # A later update, and the other message's answer, are notes of their own.
    for body in (
        {**notice, "update": "pr-opened", "text": "PR #7 fixes it."},
        {**notice, "reply_to": second["message_id"], "text": "Encores are in."},
    ):
        assert client.post("/api/sessions/deck-leg/notes", json=body).status_code == 202
    assert len(notes.held) == 3
    assert sum(key.startswith("work-notice-wake:") for key in rows) == 3
    # A new text under a name already used would be dropped unseen: refused, so it is renamed.
    taken = client.post("/api/sessions/deck-leg/notes", json={**notice, "text": "Two missing."})
    assert taken.status_code == 409
    assert "name this one anew" in taken.json()["detail"]
    assert len(notes.held) == 3

    # Not stored: the agent is told to send it again, and nothing counts as held.
    notes.broken = True
    failed = client.post("/api/sessions/deck-leg/notes", json={**notice, "update": "blocked"})
    assert failed.status_code == 503
    assert "same reply_to and update" in failed.json()["detail"]


def test_a_message_from_another_work_asks_no_notice_back(client):
    url = "/api/works/acme/games/102/message"
    sent = client.post(url, json={"text": "Keep 2D.", "from": "leg-99"}).json()
    row = client.app.state.scheduled_messages.rows[sent["message_id"]]
    assert "/notes" not in row.text
    # And a notice naming it is refused: it did not come from the deck chat.
    answer = client.post(
        "/api/sessions/deck-leg/notes",
        json={"reply_to": row.id, "update": "answered", "text": "ok", "from": "leg-102"},
    )
    assert answer.status_code == 403
    assert client.app.state.db.held == {}


@pytest.mark.parametrize(
    ("path", "change", "status", "why"),
    [
        ("leg-99", {}, 403, "came from another chat"),
        ("deck-leg", {"from": "leg-99"}, 404, "sent to your chat"),
        ("deck-leg", {"reply_to": "agent-message:nope"}, 404, "no message sent to a Work"),
        ("deck-leg", {"update": "Answered!"}, 422, "update must be"),
        ("deck-leg", {"text": " "}, 422, "empty"),
        ("deck-leg", {"text": "x" * 601}, 422, "over 600"),
        # Claude Code drops a prompt holding this word, with the owner's message under it.
        ("deck-leg", {"text": "Stuck? No, done."}, 422, "deck chat would not receive"),
    ],
)
def test_a_notice_that_does_not_answer_a_deck_chat_message_is_refused(
    client, path, change, status, why
):
    url = "/api/works/acme/games/102/message"
    sent = client.post(url, json={"text": "Check it.", "from": "deck-leg"}).json()
    notice = {
        "reply_to": sent["message_id"],
        "update": "answered",
        "text": "Done.",
        "from": "leg-102",
        **change,
    }
    answer = client.post(f"/api/sessions/{path}/notes", json=notice)
    assert answer.status_code == status, answer.text
    assert why in answer.json()["detail"]
    assert client.app.state.db.held == {}


def test_a_notice_in_the_real_database_is_one_text_and_fails_loudly(tmp_path, monkeypatch):
    """#5229 review: insert and compare are one step, a failed read is 503 not 404, and a
    notice's id outlives the delivered-note pruning while its message is kept."""
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from agentdeck.db import Db
    from agentdeck.scheduled_messages import ScheduledMessage
    from agentdeck.work import WorkRef
    from agentdeck.work_message import MessageRefused, send, store_notice

    path = tmp_path / "agentdeck.db"
    first, second = Db(path), Db(path)
    state = State()
    messages = Messages()
    send(state, messages, WorkRef("acme/games", 102), "deck-leg", "Check.", from_deck_chat=True)
    [row] = messages.rows.values()
    first.record_scheduled_message(row)

    def notice(db, text, update="answered"):
        return store_notice(state, db, messages, "deck-leg", "leg-102", row.id, update, text)

    # Two processes, two texts under one name: the first written decides, the other is told.
    assert notice(first, "All in.").work == "acme/games#102"
    with pytest.raises(MessageRefused) as clash:
        notice(second, "Two missing.")
    assert clash.value.status == 409
    assert notice(second, "All in.").note_id == f"work-notice:{row.id}:answered"
    assert [n["text"] for n in first.pending_events("deck")] == ["acme/games#102: All in."]

    # An unknown id is 404; the same read failing is 503, which the footer says to retry.
    with pytest.raises(MessageRefused) as unknown:
        store_notice(
            state, first, messages, "deck-leg", "leg-102", "agent-message:nope", "answered", "x"
        )
    assert unknown.value.status == 404

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(second, "_query_or_raise", broken)
    with pytest.raises(MessageRefused) as unread:
        notice(second, "Later.", "pr-opened")
    assert unread.value.status == 503
    monkeypatch.undo()

    # Delivered and pruned a month later: the notice's id stays while its message does, so a
    # late retry is still one note and a late real update is still taken; others go.
    assert first.add_pending_event_once("other-note", "deck", "Deploy landed.") == "held"
    assert first.claim_pending_events(["deck"], "send-1", lambda _notes: True)
    first.prune_pending_events(datetime.now(UTC) + timedelta(days=30))
    assert [r[0] for r in first._query("SELECT id FROM pending_events")] == [
        f"work-notice:{row.id}:answered"
    ]
    assert notice(first, "All in.").note_id == f"work-notice:{row.id}:answered"
    assert first.pending_events("deck") == []
    assert notice(first, "PR #7 is open.", "pr-opened")
    assert [n["text"] for n in first.pending_events("deck")] == ["acme/games#102: PR #7 is open."]

    # A wake goes only while its own note waits (#5333); another row is never stopped.
    from agentdeck.work_message import notice_wake_wanted

    def wake(note_id):
        return ScheduledMessage(f"work-notice-wake:{note_id}", "deck", "w", now, now)

    now = datetime.now(UTC)
    later = f"work-notice:{row.id}:pr-opened"
    assert first.pending_event_taken(later) is False
    assert notice_wake_wanted(first, wake(later)) is True
    assert notice_wake_wanted(first, wake(f"work-notice:{row.id}:answered")) is False
    assert first.claim_pending_events(["deck"], "send-2", lambda _notes: True)
    assert notice_wake_wanted(first, wake(later)) is False
    assert notice_wake_wanted(first, wake(f"{later}~1")) is False
    assert first.pending_event_taken("work-notice:none") is None
    assert notice_wake_wanted(first, wake("work-notice:none")) is True
    assert notice_wake_wanted(first, ScheduledMessage("wake-on:1", "deck", "w", now, now))


def test_two_processes_storing_different_texts_get_one_202_and_one_409(tmp_path):
    """#5229 review: the two writers overlap, each on its own connection; whichever is first,
    exactly one text is kept and the other caller is told."""
    import threading

    from agentdeck.db import Db

    path = tmp_path / "agentdeck.db"
    Db(path)
    for round_ in range(8):
        dbs = [Db(path), Db(path)]
        start = threading.Barrier(2)
        answers: list[str] = []

        def store(db, text, round_=round_, start=start, answers=answers):
            start.wait()
            answers.append(db.add_pending_event_once(f"work-notice:m:{round_}", "deck", text))

        threads = [
            threading.Thread(target=store, args=(db, f"text {n}")) for n, db in enumerate(dbs)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(answers) == ["conflict", "held"], answers
        assert len(dbs[0].pending_events("deck")) == round_ + 1


async def test_notices_reach_the_deck_chat_through_the_real_queue_and_notes(tmp_path, monkeypatch):
    """#5333 review: through the real store, queue and pending-note claim, two notices wake
    the deck chat once and its message carries both texts; under a length cap the one left
    out still waits, and a retry wakes the chat again, a few times at most."""
    import asyncio
    from datetime import UTC, datetime

    from agentdeck import scheduled_messages
    from agentdeck.db import Db
    from agentdeck.inject import InjectionStatus, QueuedMessage
    from agentdeck.models import Capability, InjectResult
    from agentdeck.pending_events import PendingEvents, with_notes
    from agentdeck.scheduled_messages import ScheduledMessageService
    from agentdeck.work import WorkRef
    from agentdeck.work_message import notice_wake_wanted, send, store_notice

    monkeypatch.setattr(scheduled_messages, "GATHER_QUIET", scheduled_messages.timedelta(0))
    db = Db(tmp_path / "agentdeck.db")
    notes = PendingEvents(db, lambda _key: ["deck"])
    cap = {"notes": 9}

    class Injector:
        def __init__(self):
            self.calls = []

        def session_busy(self, _key):
            return False

        def awaits_answer(self, _key):
            return False

        async def start(self, _account, session, _provider, text, **kwargs):
            action = kwargs["client_action_id"]
            taken = notes.claim(session.key, action, lambda found: len(found) <= cap["notes"])
            self.calls.append((with_notes(taken, text), action))
            return InjectResult(True)

        async def wait_for_delivery(self, _key):
            return None

        def can_queue(self, _key):
            return False

        def status(self, _key):
            return InjectionStatus(
                "accepted",
                items=tuple(
                    QueuedMessage(n, text, client_action_id=action, state="accepted")
                    for n, (text, action) in enumerate(self.calls, 1)
                ),
            )

    injector = Injector()
    deck = SimpleNamespace(key="deck-leg", capabilities=frozenset({Capability.INJECT}))
    service = ScheduledMessageService(
        db,
        injector,
        lambda chat_id: (
            SimpleNamespace(account=object(), session=deck, provider=object())
            if chat_id == "deck"
            else None
        ),
        gathers=lambda chat_id: chat_id == "deck",
        still_wanted=lambda message, _session: notice_wake_wanted(db, message),
    )

    async def sweep():
        await service.dispatch_due(datetime.now(UTC))
        await asyncio.gather(*service._chat_tasks.values())

    state = State()
    asked = send(
        state, service, WorkRef("acme/games", 102), "deck-leg", "Check.", from_deck_chat=True
    )

    def notice(update, text):
        return store_notice(
            state, db, service, "deck-leg", "leg-102", asked.message_id, update, text
        )

    first, second = notice("answered", "All 24 songs are in."), notice("pr-opened", "PR #7.")
    assert (first.wake, first.taken, second.wake) == ("scheduled", False, "scheduled")
    await sweep()
    ((text, _action),) = injector.calls
    assert "acme/games#102: All 24 songs are in." in text and "acme/games#102: PR #7." in text
    assert [db.pending_event_taken(n.note_id) for n in (first, second)] == [True, True]
    assert notice("answered", "All 24 songs are in.").taken is True

    # Under a cap that fits one note, the other waits for the next message; the agent's
    # retry wakes the chat again for it, three wakes at most.
    cap["notes"] = 1
    third, fourth = notice("merged", "Merged."), notice("deployed", "Deployed.")
    await sweep()
    assert db.pending_event_taken(third.note_id) is True
    assert db.pending_event_taken(fourth.note_id) is False
    assert notice("deployed", "Deployed.").wake == "scheduled"
    await sweep()
    assert db.pending_event_taken(fourth.note_id) is True
    assert "acme/games#102: Deployed." in injector.calls[-1][0]

    # A wake that failed is followed by a new one on a retry; past three, the agent is told.
    cap["notes"] = 0
    fifth = notice("closed", "Closed.")
    for n in range(3):
        await sweep()
        again = notice("closed", "Closed.")
        assert again.taken is False
        assert again.wake == ("scheduled" if n < 2 else "delivered")
    assert again.next.startswith("Waking the deck chat did not take it")
    assert db.pending_events("deck")[0]["id"] == fifth.note_id
