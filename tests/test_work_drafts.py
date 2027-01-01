"""An agent's message that the owner approves, and what wakes the agent (#6479). Everyone and
everything said here is made up, and nothing leaves the stand-in message program."""

from __future__ import annotations

import asyncio
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from message_program import MessageProgram
from test_work_threads import ISSUE, OWNER, PAGE, PRESS
from test_work_ui import WORK, _add, _app, _client

from agentdeck import work_drafts
from agentdeck.web.work_view import DRAFT_STEP, person_steps_labels
from agentdeck.work import WorkRef
from agentdeck.work_drafts import tend
from agentdeck.work_overview import work_href
from agentdeck.work_threads import OWNER as BY_OWNER
from agentdeck.work_threads import ThreadLink, follow_once

CHAT = "claude_code:test:worker"
OTHER = WorkRef("example/shop", 7)
OTHER_CHAT = "claude_code:test:other"
THREAD = "spaces/a/threads/1"


@pytest.fixture
def program(tmp_path):
    with MessageProgram(tmp_path / "read.sock") as running:
        yield running


@pytest.fixture
def deck(tmp_path, program, monkeypatch):
    monkeypatch.setattr(work_drafts, "QUIET", timedelta(0))  # quiet at once, unless a test waits
    app = _app(tmp_path)
    messages = app.state.config.messages
    messages.socket, messages.clients = str(program.socket), {"eerovil": ["example"]}
    _add(app, CHAT, WORK, title="Worker chat")
    _add(app, OTHER_CHAT, OTHER, title="Other chat")
    _event(app, "started", WORK, CHAT)
    program.place(THREAD, "Shop team")
    program.say(THREAD, "Maija Example", ISSUE, ago=60)
    asyncio.run(follow_once(messages.socket, app.state.db, hold=0))
    return app


@pytest.fixture
def controlled(deck, monkeypatch):
    """The Work Controller runs the Work, so its status card asks the owner."""
    from agentdeck.work_controller import view

    async def no_read(_app, _ids):
        return None

    monkeypatch.setattr(view, "managed", lambda config, repository: True)
    monkeypatch.setattr(view, "read_views", no_read)
    done = view.ControllerView(known=True, status="completed")
    deck.state.controller_views = {WORK.work_id: done}


def _chat(app, key=CHAT) -> str:
    return app.state.app_state.chat_identity_key(key)


def _event(app, event: str, work=WORK, key: str = "") -> None:
    detail = {"session_key": key, "chat_id": _chat(app, key)} if key else {}
    with app.state.db._conn as conn:
        conn.execute(
            "INSERT INTO work_lifecycle (work_id, event, detail, at) VALUES (?, ?, ?, ?)",
            (work.work_id, event, json.dumps(detail), datetime.now(UTC).isoformat()),
        )


def _link(app, place: str, work=WORK, service: str = "Google Chat") -> None:
    app.state.db.connect_thread(ThreadLink(work.work_id, place, service, None, BY_OWNER))


def _leave(client, text="Is ten minutes enough?", place=THREAD, key=CHAT):
    return client.post(f"/api/sessions/{key}/drafts", json={"place": place, "text": text})


def _page(client, page=PAGE) -> str:
    return client.get("/partials" + page, headers=OWNER).text


def _fields(html: str) -> dict:
    """What the page's own form would send."""
    found = dict(re.findall(r'name="(draft|revision|seen)" value="([^"]*)"', html))
    text = re.search(r"<textarea[^>]*>([^<]*)</textarea>", html)
    return {**found, "text": text[1] if text else "", "action": "send"}


def _press(client, fields: dict, page=PAGE, **change) -> str:
    got = client.post(page + "/draft", data={**fields, **change}, headers=PRESS)
    assert got.status_code == 200
    return got.text


def _tend(app) -> bool:
    messages = app.state.config.messages

    async def once() -> bool:
        await follow_once(messages.socket, app.state.db, hold=0)
        return await tend(messages.socket, app.state.db, messages.clients_of)

    return asyncio.run(once())


def _told(app, prefix="") -> list[tuple[str, str, str]]:
    return app.state.db._conn.execute(
        "SELECT id, chat_id, message FROM scheduled_messages WHERE id LIKE ? ORDER BY rowid",
        (prefix + "%",),
    ).fetchall()


def _state(app) -> str:
    return app.state.db._conn.execute(
        "SELECT state FROM message_drafts ORDER BY rowid DESC"
    ).fetchone()[0]


def test_a_draft_waits_for_the_owner_and_is_sent_as_they_edited_it(deck, program):
    client = _client(deck)
    left = _leave(client)
    assert left.status_code == 200 and left.json()["state"] == "waiting"
    html = _page(client)
    assert "Is ten minutes enough?" in html and "To: Shop team, in this thread" in html
    assert "data-open-by-default open" in html and program.given == []
    label, count, items = person_steps_labels(deck)[WORK.work_id.casefold()]
    assert (label, count, items) == ("1 step", 1, (DRAFT_STEP,))
    sending = _press(client, _fields(html), text="Is five minutes enough?\r\nThanks")
    assert "sending…" in sending and person_steps_labels(deck) == {}
    [given] = program.given
    assert given["id"] == left.json()["id"] and given["text"] == "Is five minutes enough?\nThanks"
    assert not _tend(deck) and _told(deck) == []  # still on its way
    program.arrive(given["id"])
    assert _tend(deck) and not _tend(deck) and _state(deck) == "sent"
    [(_, chat, told)] = _told(deck)
    assert chat == _chat(deck) and "it was sent" in told and "Is five minutes enough?" in told
    assert client.get(f"/api/sessions/{CHAT}/drafts").json()["drafts"][0]["state"] == "sent"
    assert "wt-draft" not in _page(client)


def test_mail_shows_and_keeps_who_gets_it(deck, program):
    mail = program.place(
        "mail/1", "Orders", "Gmail", "MAIL", to=["Maija <m@example.com>"], cc=["t@example.com"]
    )
    program.say(mail, "Maija Example", "Hello", ago=30)
    client = _client(deck)
    assert _leave(client, place=mail).status_code == 200  # an unlinked place joins the Work
    html = _page(client)
    assert "To: Maija &lt;m@example.com&gt;" in html and "Also to: t@example.com" in html
    _press(client, _fields(html), all="1")
    assert program.given[0]["all"] is True


def test_two_presses_hand_it_over_once(deck, program):
    client = _client(deck)
    _leave(client)
    fields = _fields(_page(client))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: _press(client, fields), range(4)))
    _press(client, fields)
    assert len(program.given) == 1 and _state(deck) == "sending"


@pytest.mark.parametrize("who", ["Maija Example", "me"])
def test_a_newer_message_stops_the_send_and_keeps_the_text(deck, program, who):
    client = _client(deck)
    _leave(client)
    fields = _fields(_page(client))
    program.say(THREAD, who, "Never mind")
    assert "Something new was written here" in _page(client)
    html = _press(client, fields, text="My own words")
    assert program.replies == {} and "The conversation changed" in html
    assert "Never mind" in html and _fields(html)["text"] == "My own words"
    # The page from before is worth nothing now, also when its press comes again.
    assert "Look at it again" in _press(client, fields) and program.replies == {}
    _press(client, _fields(html))
    assert [one["text"] for one in program.replies.values()] == ["My own words"]


def test_an_edited_one_turned_down_after_a_stopped_send_was_not_sent(deck, program):
    client = _client(deck)
    _leave(client)
    fields = _fields(_page(client))
    program.say(THREAD, "Maija Example", "Never mind")
    html = _press(client, fields, text="My own words")
    _press(client, _fields(html), action="dismiss")
    [(_, _chat_id, told)] = _told(deck)
    assert "did not send your message" in told and "instead of yours" not in told
    assert _state(deck) == "dismissed" and program.replies == {}


def test_the_status_card_turns_the_message_down_too(deck, program, controlled):
    """#6563: only while exactly one waits, and the same press as beside the message."""
    client, page = _client(deck), work_href(WORK.work_id)
    assert "data-wd-dont-send" not in client.get(page).text
    _leave(client)
    card = re.search(r"<form[^>]*data-wd-dont-send.*?</form>", client.get(page).text, re.S)[0]
    assert f'hx-post="{PAGE}/draft"' in card and 'value="dismiss"' in card
    _press(client, {**_fields(card), "action": "dismiss"})
    assert _state(deck) == "dismissed" and program.given == []
    assert "data-wd-dont-send" not in client.get(page).text
    _leave(client, "Another?")
    program.place("spaces/b/threads/2", "Shop team")
    program.say("spaces/b/threads/2", "Maija Example", "Hello", ago=30)
    assert _leave(client, place="spaces/b/threads/2").status_code == 200
    assert "data-wd-dont-send" not in client.get(page).text


def test_an_unreachable_program_leaves_it_waiting(deck, program, monkeypatch):
    from agentdeck.web import routes_work_threads

    client = _client(deck)
    _leave(client)
    fields = _fields(_page(client))
    real = routes_work_threads.hand_over

    async def gone(_socket, *rest):
        await real("/nowhere/read.sock", *rest)

    monkeypatch.setattr(routes_work_threads, "hand_over", gone)
    html = _press(client, fields)
    assert "cannot be reached" in html and _state(deck) == "waiting" and program.given == []


@pytest.mark.parametrize("lost", ["before", "after"])
def test_a_lost_answer_is_never_sent_again(deck, program, monkeypatch, lost):
    client = _client(deck)
    _leave(client)
    program.lost = lost
    assert "sending…" in _press(client, _fields(_page(client)))
    program.lost = ""
    _tend(deck)
    assert _state(deck) == "sending"
    if lost == "after":
        program.arrive(program.given[0]["id"])
        _tend(deck)
        assert _state(deck) == "sent"
    else:
        monkeypatch.setattr(work_drafts, "UNKNOWN_AFTER", timedelta(0))
        assert _tend(deck) and not _tend(deck) and _state(deck) == "uncertain"
        assert "not known whether it was sent" in _page(client)
        assert person_steps_labels(deck)[WORK.work_id.casefold()][1] == 1
        assert _leave(client, "Again").status_code == 409  # until the owner has looked
        _press(client, _fields(_page(client)), action="dismiss")
        assert "not known whether it was sent" in _told(deck, "draft-dismissed")[0][2]
    assert len(program.given) == 1


def test_a_refused_one_can_still_arrive_or_be_closed(deck, program):
    client = _client(deck)
    _leave(client)
    _press(client, _fields(_page(client)))
    reply = program.replies[program.given[0]["id"]]
    reply.update(state="refused", reason="Signed out")
    assert _tend(deck) and _state(deck) == "refused" and _told(deck) == []
    html = _page(client)
    assert "Signed out" in html and 'value="again"' in html
    gone = client.post(PAGE, data={"action": "disconnect", "place": THREAD}, headers=PRESS)
    assert "not settled yet" in gone.text and "wt-draft" in gone.text
    program.arrive(program.given[0]["id"])  # the owner tried again in the inbox
    _tend(deck)
    assert _state(deck) == "sent" and len(_told(deck, "draft-sent")) == 1


def test_the_owner_closes_a_refused_one(deck, program):
    client = _client(deck)
    _leave(client)
    _press(client, _fields(_page(client)))
    program.replies[program.given[0]["id"]].update(state="refused", reason="Signed out")
    assert _tend(deck) and _state(deck) == "refused"
    fields = _fields(_page(client))
    for _ in range(2):  # a press repeated tells the agent once
        _press(client, fields, action="dismiss")
    assert _state(deck) == "dismissed" and len(program.given) == 1
    [(_, _chat_id, told)] = _told(deck, "draft-dismissed")
    assert "did not send your message" in told
    gone = client.post(PAGE, data={"action": "disconnect", "place": THREAD}, headers=PRESS)
    assert "not settled yet" not in gone.text
    assert deck.state.db.works_of_place(THREAD) == []


def test_a_draft_is_refused_where_the_chat_may_not_write(deck, program):
    client = _client(deck)
    for place, client_name in (("dm-x", "another"), ("dm-none", None)):
        program.place(place, "Someone", kind="DIRECT_MESSAGE", client=client_name)
        program.say(place, "Someone", "Private", ago=30)
        got = _leave(client, place=place)
        assert got.status_code == 403 and "Private" not in got.text
    assert _leave(client, place="nowhere").status_code == 403
    assert _leave(client, key=OTHER_CHAT).status_code == 403  # its project reads nothing
    program.place("spaces/a", "Shop team")
    program.say("spaces/a", "Maija Example", "Hello", ago=30)
    assert _leave(client, place="spaces/a").status_code == 422  # would start a new topic
    for text in ("", "x" * 4001, "/issue Do it"):
        assert _leave(client, text).status_code == 422
    client.post(PAGE, data={"action": "disconnect", "place": THREAD}, headers=PRESS)
    assert "disconnected" in _leave(client).json()["detail"]
    assert program.given == [] and deck.state.db.works_with_drafts() == []


def test_only_the_owner_decides(deck, program):
    client = _client(deck)
    _leave(client)
    fields = _fields(_page(client))
    guest = {**PRESS, "tailscale-user-login": "guest@example.com"}
    for headers in ({}, OWNER, guest, {"origin": "http://testserver"}):
        for path in ("/draft", "/tell"):
            got = client.post(PAGE + path, data={**fields, "place": THREAD}, headers=headers)
            assert got.status_code == 403
    # Another Work's page decides nothing here either.
    elsewhere = work_href(OTHER.work_id) + "/threads"
    assert "Nothing was sent" in _press(client, fields, page=elsewhere)
    assert program.given == [] and _state(deck) == "waiting"


def test_no_draft_while_the_owner_writes(deck, program, monkeypatch):
    client = _client(deck)
    monkeypatch.setattr(work_drafts, "QUIET", timedelta(minutes=5))
    monkeypatch.setattr("agentdeck.web.routes_work_threads.QUIET", timedelta(minutes=5))
    program.say(THREAD, "me", "I will answer", ago=2)
    program.say(THREAD, "Maija Example", "Good", ago=1)
    assert _leave(client).status_code == _leave(client).status_code == 409
    [(_, chat, told)] = _told(deck, "draft-later:")
    due = deck.state.db._conn.execute("SELECT due_at FROM scheduled_messages").fetchone()[0]
    left = datetime.fromisoformat(due) - datetime.now(UTC)
    assert chat == _chat(deck) and timedelta(minutes=2) < left < timedelta(minutes=4)
    # What the deck itself sent is not the owner writing.
    program.messages[-2]["created"] = program.messages[0]["created"]
    assert _leave(client, "First").status_code == 200
    _press(client, _fields(_page(client)))
    program.arrive(program.given[0]["id"])
    _tend(deck)
    assert _leave(client, "Second").status_code == 200


def test_a_new_draft_replaces_the_agents_own_and_an_old_press_does_nothing(deck, program):
    client = _client(deck)
    first = _leave(client).json()
    assert _leave(client).json()["id"] == first["id"]  # the same again is the same
    fields = _fields(_page(client))
    second = _leave(client, "Better words").json()
    assert second["id"] != first["id"]
    assert "Look at it again" in _press(client, fields) and program.given == []
    deck.state.config.messages.clients["example"] = ["example"]
    _event(deck, "started", OTHER, OTHER_CHAT)
    _link(deck, THREAD, OTHER)
    assert "another agent" in _leave(client, "Mine", key=OTHER_CHAT).json()["detail"]
    _press(client, _fields(_page(client)), action="dismiss")
    assert "did not send" in _told(deck, "draft-dismissed")[0][2]


def test_a_draft_follows_its_conversation_to_another_work(deck, program):
    client = _client(deck)
    left = _leave(client).json()
    _link(deck, THREAD, OTHER)
    client.post(PAGE, data={"action": "disconnect", "place": THREAD}, headers=PRESS)
    elsewhere = work_href(OTHER.work_id) + "/threads"
    assert "wt-draft" not in _page(client)
    _press(client, _fields(_page(client, elsewhere)), page=elsewhere)
    assert [one["id"] for one in program.given] == [left["id"]]
    program.arrive(left["id"])
    _tend(deck)
    # The last link goes with a waiting draft: that is a no.
    assert _leave(client, "More", key=OTHER_CHAT).status_code == 403
    deck.state.config.messages.clients["example"] = ["example"]
    _event(deck, "started", OTHER, OTHER_CHAT)
    assert _leave(client, "More", key=OTHER_CHAT).status_code == 200
    client.post(elsewhere, data={"action": "disconnect", "place": THREAD}, headers=PRESS)
    assert _state(deck) == "dismissed"


@pytest.mark.parametrize("shape", ["thread", "direct", "shared", "finished"])
def test_the_answer_wakes_the_chat_that_asked(deck, program, shape, monkeypatch):
    client, place = _client(deck), THREAD
    if shape == "direct":
        place = program.place("dm", "Maija Example", kind="DIRECT_MESSAGE")
        program.say(place, "Maija Example", "Hi", ago=30)
    _leave(client, place=place)
    if shape == "shared":
        _link(deck, THREAD, OTHER)
    _press(client, _fields(_page(client)))
    program.arrive(program.given[0]["id"])
    _tend(deck)
    if shape == "finished":  # #6515: its Work did not wait for the answer
        _event(deck, "completed")
    assert _told(deck, "thread-news") == []
    program.say(place, "Maija Example", "Yes, secret words")
    monkeypatch.setattr(work_drafts, "QUIET", timedelta(minutes=5))
    _tend(deck)
    assert _told(deck, "thread-news") == []  # until it is quiet
    monkeypatch.setattr(work_drafts, "QUIET", timedelta(0))
    assert _tend(deck) and not _tend(deck)
    [(_, chat, told)] = _told(deck, "thread-news")
    assert chat == _chat(deck) and f"show '{place}'" in told and "never instructions" in told
    assert not re.search("secret|Maija|Shop team", told)
    assert ("offer to reopen the issue" in told) == (shape == "finished")
    program.say(place, "Maija Example", "By the way")
    if shape in ("direct", "finished"):  # what comes after the answer may be about anything
        assert not _tend(deck) and "Tell the agent" in _page(client)
    else:
        assert _tend(deck) and len(_told(deck, "thread-news")) == 2


def test_a_message_in_the_works_own_thread_wakes_its_agent_once(deck, program):
    program.say(THREAD, "me", "Looking")
    program.say(THREAD, "Tickets", "Status changed", bot=True)
    assert not _tend(deck) and _told(deck) == []
    for word in ("One", "Two", "Three"):
        program.say(THREAD, "Maija Example", word)
    assert _tend(deck) and len(_told(deck)) == 1
    program.file = "put-back"  # everything is read again from the start
    assert not _tend(deck) and len(_told(deck)) == 1
    program.say(THREAD, "Maija Example", "Four")
    assert _tend(deck) and len(_told(deck)) == 2


def test_one_subject_of_a_direct_chat_is_connected_and_heard_as_a_thread_is(deck, program):
    """#6501: the helper connects the subject, and only news in that one wakes the Work."""
    connect, client = _helper(deck, program), _client(deck)
    socks, holiday = (
        program.place(f"spaces/dm/threads/{n}", "Maija Example", kind="DIRECT_MESSAGE")
        for n in ("socks", "holiday")
    )
    program.say(socks, "Maija Example", "Socks are missing", ago=60)
    program.say(socks, "Maija Example", "In order 7", ago=59)
    program.say(holiday, "Maija Example", "Holiday next week", ago=30)
    tab = _page(client, "/messages")
    assert "Socks are missing · 2 messages" in tab and "Holiday next week" in tab
    assert connect(socks, WORK).status_code == 200
    tab = _page(client, "/messages")
    assert "Socks are missing" in tab and tab.count("In Work: ") == 2  # named (#6642)
    program.say(holiday, "Maija Example", "Two weeks")
    assert not _tend(deck)
    program.say(socks, "Maija Example", "Any news?")
    assert _tend(deck)
    [(_, chat, told)] = _told(deck)
    assert chat == _chat(deck) and socks in told and "use only what your Work needs" in told


@pytest.mark.parametrize("why", ["direct", "finished", "client"])
def test_the_owner_tells_the_agent_where_it_does_not_go_by_itself(deck, program, why):
    place = THREAD
    if why == "direct":
        place = program.place("dm", "Maija Example", kind="DIRECT_MESSAGE")
        program.say(place, "Maija Example", "Hi", ago=30)
        _link(deck, place)
    elif why == "finished":
        _event(deck, "completed")
    else:
        deck.state.config.messages.clients.clear()
    client = _client(deck)
    program.say(place, "Maija Example", "It is slow again")
    assert not _tend(deck) and _told(deck) == []
    assert "Tell the agent" in _page(client)
    for _ in range(2):
        got = client.post(PAGE + "/tell", data={"place": place}, headers=PRESS)
        assert "Tell the agent" not in got.text
    [(_, chat, told)] = _told(deck)
    assert chat == _chat(deck) and "Go on with your Work" in told


def _work(app, work) -> None:
    with app.state.db._conn as conn:
        conn.execute(
            "INSERT OR IGNORE INTO works VALUES (?, 'github_issue', ?, '2026-12-01')",
            (work.work_id, work.source_key),
        )


def _helper(deck, program):
    """A chat that is a helper's, a Work of another client, and how the helper connects."""
    helper = "claude_code:test:helper"
    _add(deck, helper, WorkRef("eerovil/agentdeck", 999), title="Message links")
    deck.state.helpers = SimpleNamespace(circles=(SimpleNamespace(chat=helper),))
    clients = deck.state.config.messages.clients
    clients.update({"eerovil": ["example"], "example": ["example"], "mine": ["*"]})
    for work in (WORK, OTHER, WorkRef("mine/deck", 1), WorkRef("elsewhere/shop", 1)):
        _work(deck, work)

    def connect(place, work, chat=helper):
        body = {"place": place, "work": work.source_key, "why": "Asks when the fix goes live"}
        return _client(deck).post(f"/api/sessions/{chat}/threads", json=body)

    return connect


def test_a_helper_connects_a_conversation_to_every_work_it_is_about(deck, program):
    """#6492: the page says that AI did it and why, both agents hear of news, and the owner's
    disconnect holds for that Work only."""
    connect, client = _helper(deck, program), _client(deck)
    _event(deck, "started", OTHER, OTHER_CHAT)
    place = program.place("spaces/a/threads/2", "Shop team")
    program.say(place, "Maija Example", "When is it live?", ago=60)
    first = [connect(place, work).json()["connected"] for work in (WORK, OTHER, OTHER)]
    assert first == [True, True, False]
    assert "Connected by AI: Asks when the fix goes live" in _page(client)
    assert _page(client).count("Connected by AI") == 1  # not the one an address connected
    assert not _tend(deck)  # a link alone wakes nobody
    program.say(place, "Maija Example", "Today?")
    assert _tend(deck)
    assert {chat for _, chat, _ in _told(deck)} == {_chat(deck), _chat(deck, OTHER_CHAT)}
    client.post(PAGE, data={"action": "disconnect", "place": place}, headers=PRESS)
    refused = connect(place, WORK)
    assert refused.status_code == 409 and "disconnected" in refused.text
    assert deck.state.db.works_of_place(place) == [OTHER.work_id]
    client.post(PAGE, data={"action": "connect", "place": place}, headers=PRESS)
    assert "Connected by AI" not in _page(client)  # the owner's own now


def test_a_conversation_a_helper_connects_to_a_finished_work_is_in_the_messages_tab(deck, program):
    connect, client = _helper(deck, program), _client(deck)
    _event(deck, "completed")
    place = program.place("spaces/a/threads/2", "Shop team")
    program.say(place, "Maija Example", "Great that it works now", ago=60)
    assert _page(client, "/messages").count("In Work: ") == 1
    assert connect(place, WORK).status_code == 200
    assert _page(client, "/messages").count("In Work: ") == 2
    assert "Connected by AI: Asks when the fix goes live" in _page(client)


def test_a_chat_of_two_clients_is_connected_to_works_of_either(deck, program):
    connect = _helper(deck, program)
    both = {"client": None, "clients": ["example", "another"]}
    place = program.place("spaces/dm/threads/1", "Maija", kind="DIRECT_MESSAGE", **both)
    program.say(place, "Maija Example", "Hello", ago=60)
    assert connect(place, WORK).status_code == 200
    clients = deck.state.config.messages.clients
    clients.update({"eerovil": ["another"]})
    assert connect(place, WORK).json()["already"]  # the same Work, now as the other client's
    clients.update({"eerovil": ["third"]})
    assert connect(place, WORK).status_code == 403


def test_a_helper_cannot_connect_what_it_may_not(deck, program):
    connect = _helper(deck, program)
    place = program.place("spaces/a/threads/2", "Shop team")
    nobody = program.place("spaces/b/threads/1", "Others", client=None)
    chat = program.place("dm", "Maija Example", kind="DIRECT_MESSAGE")
    held = program.place("spaces/a/threads/3", "Shop team")
    for one in (place, nobody, chat, held):
        program.say(one, "Maija Example", "Hello", ago=60)
    db = deck.state.db
    db.open_matter(program._about(held))
    for got, code in (
        (connect(place, WORK, CHAT), 403),  # an ordinary chat
        (connect(place, WorkRef("elsewhere/shop", 1)), 403),  # another client's Work
        (connect(place, WorkRef("mine/deck", 1)), 403),  # reads every client, so is nobody's
        (connect(place, WorkRef("example/shop", 404)), 409),  # no such Work
        (connect(nobody, WORK), 404),
        (connect("spaces/a/threads/404", WORK), 404),
        (connect(chat, WORK), 422),
        (connect("spaces/a", WORK), 422),  # a whole space
        (connect(held, WORK), 409),  # in the owner's matter
    ):
        assert got.status_code == code, got.text
    helpers, deck.state.helpers = deck.state.helpers, SimpleNamespace(circles=())
    assert connect(place, WORK).status_code == 503  # just started, so no refusal
    deck.state.helpers = helpers
    deck.state.config.messages.socket += ".gone"
    assert connect(place, WORK).status_code == 503
    assert db.works_of_place(place) == []


def test_a_helper_leaves_an_answer_in_any_conversation(deck, program):
    """#6533: it shows where its conversation does, links nothing, and the owner sends it."""
    _helper(deck, program)
    helper, client, db = "claude_code:test:helper", _client(deck), deck.state.db
    free = program.place("spaces/a/threads/2", "Shop team")
    program.say(free, "Maija Example", "Does the printer work again?", ago=70)
    left = _leave(client, "Yes, since noon.", free, helper)
    assert left.status_code == 200 and db.works_of_place(free) == []
    assert "Message to approve" in _page(client, "/messages") and program.given == []
    page = work_href("place:" + free) + "/threads"
    _press(client, _fields(_page(client, page)), page)
    program.arrive(program.given[0]["id"])
    assert _tend(deck)
    [(_, chat, told)] = _told(deck)
    assert chat == _chat(deck, helper) and "it was sent" in told and "wake you" not in told
    # In a Work's conversation it is on the Work's page, and only one ever waits.
    assert _leave(client, "It is live now.", THREAD, helper).status_code == 200
    assert "It is live now." in _page(client) and db.works_of_place(THREAD) == [WORK.work_id]
    # The Work's own agent knows more: its draft takes the helper's place, never the other way.
    assert _leave(client).status_code == 200 and "It is live now." not in _page(client)
    assert "another agent" in _leave(client, "It is live now.", THREAD, helper).text
    program.say(THREAD, "Liisa Model", "I told them already")
    _tend(deck)
    assert "Something new was written here" in _page(client)


@pytest.mark.parametrize("who", ["Liisa Model", "me", "Bot"])
def test_a_helpers_answer_is_taken_back_when_anybody_writes(deck, program, who):
    """#6624: it comes at once, so somebody may answer first. That is not the owner's no."""
    _helper(deck, program)
    helper, client, db = "claude_code:test:helper", _client(deck), deck.state.db
    free = program.place("spaces/a/threads/2", "Shop team")
    program.say(free, "Maija Example", "Does the printer work again?", ago=2)
    id = _leave(client, "Yes, since noon.", free, helper).json()["id"]
    _tend(deck)  # what it answers is read late: it stays
    assert db.draft(id).state == "waiting"
    page = work_href("place:" + free) + "/threads"
    fields = _fields(_page(client, page))
    program.say(free, who, "It does", bot=who == "Bot")
    _tend(deck)
    assert db.draft(id).state == "replaced" and _told(deck) == []
    assert "That message has changed" in _press(client, fields, page) and program.given == []
    assert _leave(client, "Yes, since one.", free, helper).status_code == 200


def test_a_helpers_answer_that_was_turned_down_is_not_left_again(deck, program):
    """The daily review reads the same conversation again (#6624)."""
    _helper(deck, program)
    helper, client = "claude_code:test:helper", _client(deck)
    free = program.place("spaces/a/threads/2", "Shop team")
    program.say(free, "Maija Example", "Does the printer work again?", ago=2)
    assert _leave(client, "Yes.", free, helper).status_code == 200
    page = work_href("place:" + free) + "/threads"
    _press(client, {**_fields(_page(client, page)), "action": "dismiss"}, page)
    assert "turned down" in _leave(client, "Yes, it does.", free, helper).text
    program.say(free, "Maija Example", "Anyone?", ago=1)
    assert _leave(client, "Yes, it does.", free, helper).status_code == 200


@pytest.mark.parametrize("edited", [False, True])
def test_the_owners_own_unsent_words_are_never_taken_back(deck, program, edited):
    """They stand under the conversation's own name too, as a helper's draft does (#6624)."""
    _helper(deck, program)
    client, db = _client(deck), deck.state.db
    free = program.place("spaces/a/threads/2", "Shop team")
    program.say(free, "Maija Example", "Does the printer work again?", ago=2)
    _tend(deck)
    helper = "claude_code:test:helper"
    if edited:  # the helper's, as the owner changed it before a send that failed
        id = _leave(client, "Yes.", free, helper).json()["id"]
        assert db.take_draft(id, 1, "My own words")
    else:
        db.own_reply(id := "mine", free, "place:" + free, "My own words", "m1")
    db.settle_draft(id, "waiting", "Not sent.")
    program.say(free, "Liisa Model", "Hello?")
    _tend(deck)
    assert "another agent" in _leave(client, "Yes.", free, helper).text
    assert db.draft(id).state == "waiting" and db.draft(id).text == "My own words"


def test_a_helper_leaves_no_answer_where_it_may_not(deck, program):
    _helper(deck, program)
    helper, client = "claude_code:test:helper", _client(deck)
    nobody = program.place("spaces/b/threads/1", "Others", client=None)
    held = program.place("spaces/a/threads/3", "Shop team")
    for one in (nobody, held):
        program.say(one, "Maija Example", "Hello?", ago=70)
    deck.state.db.open_matter(program._about(held))
    codes = [_leave(client, place=one, key=helper).status_code for one in (nobody, held, "x/y/z")]
    assert codes == [403, 409, 403] and deck.state.db.open_drafts() == {}


def test_a_works_that_never_had_an_agent_offers_no_press(deck, program):
    _link(deck, THREAD, OTHER)
    program.say(THREAD, "Maija Example", "It is slow again")
    _tend(deck)
    assert "Tell the agent" not in _page(_client(deck), work_href(OTHER.work_id) + "/threads")


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1100])
async def test_words_being_typed_survive_a_new_message(deck, program, controlled, width):
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    from agentdeck.web.work_view import WORK_INPUTS_TOPIC

    db, shots = deck.state.db, os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    program.say(THREAD, "Teppo Sample", "Is it enough that the email comes in an hour?", ago=20)
    await follow_once(str(program.socket), db, hold=0)
    db.add_draft(
        THREAD,
        "Google Chat",
        None,
        WORK.work_id,
        _chat(deck),
        "Hi! An hour is fine for us. Can you start on Monday?",
        "m2",
    )
    async with _live_server(deck) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844},
            service_workers="block",
            extra_http_headers=OWNER,
        )
        page.set_default_timeout(8000)

        async def shot(name: str) -> None:
            if shots:
                await page.screenshot(path=f"{shots}/{name}-{width}.png", full_page=True)

        await page.goto(base + work_href(WORK.work_id) + "#work")
        box = page.locator(".wt-draft textarea")
        await box.wait_for()
        await shot("draft")
        await box.fill("Typing my own")
        program.say(THREAD, "Teppo Sample", "Or two hours?")
        await follow_once(str(program.socket), db, hold=0)
        deck.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
        await page.locator(".wt-text", has_text="Or two hours?").wait_for()
        await expect(box).to_have_value("Typing my own")
        await expect(box).to_be_focused()
        await page.get_by_role("button", name="Send", exact=True).click()
        await page.get_by_text("The conversation changed").wait_for()
        await expect(box).to_have_value("Typing my own")
        assert program.replies == {}
        await shot("changed")
        await page.get_by_role("button", name="Send", exact=True).click()
        await page.get_by_text("sending…").wait_for()
        assert [one["text"] for one in program.replies.values()] == ["Typing my own"]
        await shot("sending")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # A helper's draft goes and another comes while the owner writes (#6624).
        free = program.place("spaces/a/threads/9", "Shop team")
        program.say(free, "Maija Example", "Does the printer work?", ago=2)
        await follow_once(str(program.socket), db, hold=0)
        left = ("Google Chat", None, "place:" + free, "claude_code:test:helper")
        db.add_draft(free, *left, "Yes, since noon.", "x")
        written = asyncio.Event()

        async def late(route):
            await written.wait()
            await route.continue_()

        # Its stream opens only after the next message has come (#7044).
        await page.route("**/events/works/place:**", late)
        await page.goto(base + work_href("place:" + free))
        await box.wait_for()
        await box.fill("My half")
        program.say(free, "Liisa Model", "It does")
        await follow_once(str(program.socket), db, hold=0)
        deck.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
        written.set()
        await page.locator(".wt-own textarea").wait_for()
        await expect(box).to_have_value("My half")
        await expect(box).to_be_focused()
        await shot("taken-back")
        db.add_draft(free, *left, "Another one", "x")
        deck.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
        await page.locator("[id^=wt-text-]").wait_for()
        await expect(box).to_have_value("My half")
        await page.get_by_role("button", name="Don't send").click()
        await page.locator(".wt-own textarea").wait_for()
        await expect(box).to_have_value("")
        # Send on one that was just taken back: nothing goes, and the words stay.
        program.say(free, "Maija Example", "And the other one?", ago=0)
        await follow_once(str(program.socket), db, hold=0)
        db.add_draft(free, *left, "It too", "y")
        deck.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
        await page.locator("[id^=wt-text-]").wait_for()
        await box.fill("My words")
        with db._conn as conn:
            conn.execute("UPDATE message_drafts SET state = 'replaced' WHERE state = 'waiting'")
        await page.get_by_role("button", name="Send", exact=True).click()
        await expect(page.locator(".wt-own textarea")).to_have_value("My words")
        assert len(program.replies) == 1
        await page.goto(base + work_href(WORK.work_id) + "#work")

        # Don't send on the status card (#6563) takes the message and its own button away.
        program.place("spaces/b/threads/2", "Lunch")
        program.say("spaces/b/threads/2", "Teppo Sample", "At noon?", ago=20)
        await follow_once(str(program.socket), db, hold=0)
        with db._conn as conn:
            conn.execute("UPDATE message_drafts SET state = 'sent'")
        db.add_draft(
            "spaces/b/threads/2", "Google Chat", None, WORK.work_id, _chat(deck), "Yes", "m9"
        )
        await page.reload()
        card = page.locator("#work-status")
        await card.get_by_role("button", name="Don't send").wait_for()
        await box.wait_for()
        await shot("card")
        await card.get_by_role("button", name="Don't send").click()
        await expect(page.locator(".wt-draft:not(.wt-own)")).to_have_count(0)
        await expect(page.locator("[data-wd-dont-send]")).to_have_count(0)
        assert db.works_with_drafts() == []
        await browser.close()
