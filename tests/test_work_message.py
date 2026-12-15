"""An agent's message to the chat running another Work (#3908)."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentdeck.models import IssueRef
from agentdeck.web import deps, routes_works
from agentdeck.work import WorkChatFacts, build_work_projection
from agentdeck.work_message import NOTICE_WAKE_TEXT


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
            "chat-102": SimpleNamespace(provider_id="claude_code", last_activity=None),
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

    delivered = {action: (key, text) for key, text, action in injector.calls}
    key, text = delivered[sent.message_id]
    assert key == "claude_code:b:102"
    assert "Make Hiihto 3D." in text and "another agent, not the owner" in text
    assert delivered["work-notice-wake:n"][1] == NOTICE_WAKE_TEXT
    assert boss_turns == ["claude_code:b:102", "retire claude_code:b:102"], (
        "only the person's message retires the chat's question"
    )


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
