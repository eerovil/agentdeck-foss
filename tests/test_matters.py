"""Matters without a ticket (#6480): the owner asks an agent about conversations no Work holds,
and the matter can become a Work. Everyone and everything said here is made up."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_messages_tab import LUNCH, _at, _rows, _tab
from test_work_drafts import (  # noqa: F401
    CHAT,
    OTHER,
    OTHER_CHAT,
    _chat,
    _tend,
    _told,
    deck,
    program,
)
from test_work_threads import ISSUE, OWNER, PRESS
from test_work_ui import WORK, _add, _client

from agentdeck import new_work, work_drafts
from agentdeck.agent_guide import first_message
from agentdeck.config import WorkControllerConfig
from agentdeck.poller_ops import BoardScope, BoardView
from agentdeck.web import new_work_start
from agentdeck.web.routes_controller import controller_store
from agentdeck.work_overview import work_href
from agentdeck.work_threads import ThreadLink

REPO = "eerovil/agentdeck"
AGENT = "claude_code:test:asked"
CAKE = "spaces/shop/threads/cake"


@pytest.fixture
def asked(deck, program, monkeypatch):  # noqa: F811
    """A deck with one project whose agents may read the made-up client, and two loose threads."""
    deck.state.config.work_controller = WorkControllerConfig(
        enabled=True,
        dispatch=True,
        repositories=[{"repository": REPO, "checkout": "/nowhere", "account": "claude_code:test"}],
    )
    scope = BoardScope(
        instance="agentdeck",
        org="eerovil",
        ownership_label="agent",
        ownership_labels=("agent",),
        issue_repositories=(REPO,),
    )
    deck.state.issues.read_board = lambda: BoardView(scopes=(scope,))
    for place, text in ((LUNCH, "Lunch at 11:30?"), (CAKE, "Who brings the cake?")):
        program.place(place, "Shop team")
        program.say(place, "Liisa Model", text, ago=60)
    deck.starts = []
    deck.outcome = {"early": "started"}

    async def start_agent(request, repo, into, press, body, *, brief="", chosen=None):
        deck.starts.append((press, brief))
        return dict(deck.outcome)

    monkeypatch.setattr(new_work_start, "start_agent", start_agent)
    return deck


def _ask(client, place=LUNCH, text="Is it 11:30?", page="", **change):
    page = page or _at(place)
    return client.post(
        page + "/ask", data={"text": text, "repository": REPO, **change}, headers=PRESS
    )


def _bind(app, key=AGENT) -> None:
    """The started chat names itself by its token."""
    _add(app, key, title="Asked chat")
    app.state.app_state.bind_session_token(f"wc-new:{app.starts[-1][0]}", key)


def _asked(app, client) -> str:
    """Ask about the lunch, and the address of its matter."""
    page = _ask(client).headers["hx-redirect"]
    _bind(app)
    return page + "/threads"


def _side(client, page: str) -> str:
    return client.get("/partials" + page + "/agent", headers=OWNER).text


def _join(client, place: str, key=AGENT):
    return client.post(f"/api/sessions/{key}/matter", json={"place": place})


def test_asking_starts_one_agent_and_makes_one_matter(asked):
    client = _client(asked)
    side = _side(client, _at(LUNCH))
    assert f"Asks an agent of {REPO}" in side and "<select" not in side
    first = _ask(client)
    assert first.status_code == 204
    [(press, brief)] = asked.starts
    assert "Is it 11:30?" in brief and f"show '{LUNCH}'" in brief and REPO in brief
    again = _ask(client, text="Pressed from another tab")
    assert "Pressed from another tab" in again.text and len(asked.starts) == 1
    page = first.headers["hx-redirect"]
    assert _rows(_tab(client)).count(f"place:{LUNCH}") == 0
    assert "starting" in _side(client, page + "/threads")
    _bind(asked)
    assert "Open the agent's chat" in _side(client, page + "/threads")
    assert (
        client.get(work_href(f"place:{LUNCH}"), follow_redirects=False).headers["location"] == page
    )
    assert "Agent asked" in _tab(client) and "Liisa" not in client.get(page).text
    # Beside its chat it names the state it was drawn at too, so it is not read twice (#7044).
    chat = client.get(f"/sessions/{AGENT}").text
    assert f'&amp;sig={asked.state.db.messages_mark()}"' in chat


def test_a_start_that_was_refused_keeps_the_words_and_can_be_asked_again(asked):
    client = _client(asked)
    asked.outcome = {"early": "none", "reason": "no room"}
    page = _ask(client).headers["hx-redirect"] + "/threads"
    html = _side(client, page)
    assert "did not start: no room" in html and "Is it 11:30?</textarea>" in html
    asked.outcome = {"early": "uncertain", "reason": "no answer"}
    assert _ask(client, page=page).status_code == 204
    assert len({press for press, _ in asked.starts}) == 2
    assert "not known whether" in _side(client, page)
    assert _ask(client, page=page).status_code == 200 and len(asked.starts) == 2
    _bind(asked)  # it had started after all
    assert "Open the agent's chat" in _side(client, page)


def test_only_projects_that_may_read_it_are_offered(asked, program):  # noqa: F811
    client = _client(asked)
    program.places[LUNCH]["client"] = None  # nobody has said whose it is
    assert "No project's agents may read" in _side(client, _at(LUNCH))
    assert "Pick a project" in _ask(client).text and asked.starts == []
    asked.state.config.messages.clients = {REPO: ["*"]}
    assert _ask(client).status_code == 204


def test_the_clients_own_project_is_asked_without_a_choice(asked, program):  # noqa: F811
    """One that may read every client's messages is no client's own; of several own ones it is
    the one with most of the connected conversations, and without such the owner picks."""
    client, db, config = _client(asked), asked.state.db, asked.state.config
    whose = program.places[LUNCH]["client"]
    first = config.work_controller.repositories[0]
    more = [first.model_copy(update={"repository": f"Example/{n}"}) for n in ("shop", "app")]
    config.work_controller.repositories += more

    def offered() -> list[str]:
        html = _side(client, _at(LUNCH))
        return re.findall(r"<option>(.*?)</option>", html) or re.findall(
            r"Asks an agent of ([\w/]+)", html
        )

    config.messages.clients = {REPO: ["*"], "example/shop": [whose]}
    assert offered() == ["Example/shop"]
    config.messages.clients = {REPO: ["*"], "example": [whose]}
    assert offered() == [REPO, "Example/shop", "Example/app"]
    for number, name in enumerate(("app", "shop", "app")):
        work = f"github_issue:example/{name}#{number}"
        db.connect_thread(ThreadLink(work, f"{CAKE}{number}", "Google Chat", None, "owner"))
        assert (len(offered()) == 3) == (number == 1)  # as many in each: no main one
    assert offered() == ["Example/app"]
    # The server decides it too: a page from before still sends another one.
    page = _ask(client, repository=REPO).headers["hx-redirect"]
    assert "Example/app" in asked.starts[-1][1] and REPO not in asked.starts[-1][1]
    assert db.matter(page.removeprefix("/works/")).repository == "Example/app"


def test_the_agent_joins_what_it_finds_by_the_same_rules_as_the_owner(asked, program):  # noqa: F811
    client = _client(asked)
    page = _asked(asked, client)
    program.place("other", "Another shop", client="someone-else")
    program.say("other", "Eve Else", "Hello")
    assert _join(client, "other").status_code == 403
    assert _join(client, "nowhere").status_code == 403
    assert _join(client, "spaces/a/threads/1").status_code == 409  # a Work has it
    assert _join(client, CAKE, key=OTHER_CHAT).status_code == 404  # not a matter's chat
    assert _join(client, CAKE).json()["places"] == [LUNCH, CAKE]
    assert "2 conversations" in _tab(client)
    remove = {"place": CAKE, "action": "disconnect"}
    client.post(page, data=remove, headers=PRESS)
    assert _join(client, CAKE).status_code == 409  # the owner took it out
    client.post(page, data={**remove, "action": "connect"}, headers=PRESS)
    assert _join(client, CAKE).json()["places"] == [LUNCH, CAKE]
    client.post(page, data=remove, headers=PRESS)
    last = client.post(page, data={**remove, "place": LUNCH}, headers=PRESS)
    assert "at least one conversation" in last.text


def test_the_owner_adds_a_conversation_before_asking(asked):
    client = _client(asked)
    added = client.post(_at(LUNCH), data={"place": CAKE, "action": "connect"}, headers=PRESS)
    assert added.headers["hx-redirect"].startswith("/works/matter:") and asked.starts == []
    [row] = [one for one in _rows(_tab(client)) if one.startswith("matter:")]
    assert _ask(client, page=work_href(row) + "/threads").status_code == 204
    assert CAKE in asked.starts[0][1] and LUNCH in asked.starts[0][1]


def test_a_chat_of_two_clients_never_joins_one_clients_to_the_others(asked, program):  # noqa: F811
    """It goes with either client's conversation, whose project is then asked without a choice."""
    client, db, config = _client(asked), asked.state.db, asked.state.config
    whose = program.places[LUNCH]["client"]
    first = config.work_controller.repositories[0]
    config.work_controller.repositories.append(first.model_copy(update={"repository": "Other/app"}))
    config.messages.clients = {REPO: [whose], "other": ["another"]}
    for name, clients in (("both", [whose, "another"]), ("again", [whose, "another"])):
        program.place(name, "Matti", kind="DIRECT_MESSAGE", client=None, clients=clients)
        program.say(name, "Matti Model", "Hello", ago=50)
    program.place("theirs", "Their team", client="another")
    program.say("theirs", "Eve Else", "Hello", ago=50)

    def add(page: str, place: str):
        return client.post(page, data={"place": place, "action": "connect"}, headers=PRESS)

    assert "<select" in _side(client, _at("both"))  # alone it may be either's: the owner picks
    matter = add(_at("both"), "again").headers["hx-redirect"]
    page, id = matter + "/threads", matter.removeprefix("/works/")
    assert json.loads(db.matter(id).client) == sorted([whose, "another"])
    assert "not known to be of the same" not in add(page, CAKE).text
    assert db.matter(id).client == whose
    assert "not known to be of the same client" in add(page, "theirs").text
    side = _side(client, page)
    assert f"Asks an agent of {REPO}" in side and "<select" not in side


def test_an_asked_agents_matter_takes_only_what_its_project_may_read(asked, program):  # noqa: F811
    client, config = _client(asked), asked.state.config
    whose = program.places[LUNCH]["client"]
    program.places[LUNCH] |= {"client": None, "clients": [whose, "another"]}
    config.messages.clients = {REPO: [whose]}
    page = _asked(asked, client)
    program.place("theirs", "Their team", client="another")
    program.say("theirs", "Eve Else", "Hello")
    assert _join(client, "theirs").status_code == 403
    added = client.post(page, data={"place": "theirs", "action": "connect"}, headers=PRESS)
    assert "project may not read" in added.text
    assert _join(client, CAKE).status_code == 200


def test_its_agent_drafts_and_hears_the_answer(asked, program):  # noqa: F811
    client = _client(asked)
    page = _asked(asked, client)
    body = {"place": CAKE, "text": "I bring it"}
    assert client.post(f"/api/sessions/{AGENT}/drafts", json=body).status_code == 409
    _join(client, CAKE)
    left = client.post(f"/api/sessions/{AGENT}/drafts", json=body)
    assert left.status_code == 200 and "Message to approve" in _tab(client)
    html = client.get("/partials" + page, headers=OWNER).text
    fields = dict(re.findall(r'name="(draft|revision|seen)" value="([^"]*)"', html))
    client.post(
        page + "/draft", data={**fields, "text": body["text"], "action": "send"}, headers=PRESS
    )
    program.arrive(program.given[0]["id"])
    _tend(asked)
    program.say(CAKE, "Liisa Model", "Thank you")
    _tend(asked)
    told = _told(asked)
    assert {chat for _, chat, _ in told} == {_chat(asked, AGENT)} and len(told) == 2
    assert "Someone wrote after your message" in told[1][2]


@pytest.mark.parametrize("ticket", [False, True], ids=["matter", "work"])
def test_a_new_topic_becomes_a_thread_of_the_same_matter(asked, program, ticket):  # noqa: F811
    client = _client(asked)
    page = work_href(WORK.work_id) + "/threads" if ticket else _asked(asked, client)
    agent, space = CHAT if ticket else AGENT, "spaces/shop"
    drafts = f"/api/sessions/{agent}/drafts"
    body = {"place": space, "text": "Lunch is at noon from now on", "topic": True}
    assert client.post(drafts, json={**body, "topic": False}).status_code in (409, 422)
    assert client.post(drafts, json={**body, "place": CAKE}).status_code == 422
    assert ticket or _join(client, space).status_code == 422

    def shown() -> str:
        return client.get("/partials" + page, headers=OWNER).text

    def press(action: str) -> None:
        fields = dict(re.findall(r'name="(draft|revision|seen)" value="([^"]*)"', shown()))
        data = {**fields, "text": body["text"], "action": action}
        assert client.post(page + "/draft", data=data, headers=PRESS).status_code == 200

    assert client.post(drafts, json=body).status_code == 200
    assert "To: Shop team, as a new topic everyone there sees" in shown()
    press("dismiss")
    assert "new topic" not in shown() and program.given == []
    assert client.post(drafts, json=body).status_code == 200
    press("send")
    assert program.given[0]["place"] == space
    program.arrive(program.given[0]["id"])
    _tend(asked)
    landed = program.replies[program.given[0]["id"]]["place"]
    assert landed.startswith(space + "/threads/")
    owner = WORK.work_id if ticket else page.split("/works/")[1].removesuffix("/threads")
    linked = {one.place for one in asked.state.db.work_threads(owner)}
    assert landed in linked and space not in linked
    assert body["text"] in shown() and "new topic" not in shown()
    program.say(landed, "Liisa Model", "Fine")
    _tend(asked)
    assert "Someone wrote after your message" in _told(asked)[-1][2]


def test_news_wakes_the_agent_of_a_quiet_thread_only(asked, program, monkeypatch):  # noqa: F811
    client = _client(asked)
    _asked(asked, client)
    monkeypatch.setattr(work_drafts, "QUIET", timedelta(minutes=5))
    program.say(LUNCH, "Liisa Model", "Or 12?")
    _tend(asked)
    assert _told(asked) == []
    monkeypatch.setattr(work_drafts, "QUIET", timedelta(0))
    _tend(asked)
    _tend(asked)
    assert [chat for _, chat, _ in _told(asked, "thread-news")] == [_chat(asked, AGENT)]


def _filing(monkeypatch, *answers) -> list:
    """GitHub's answers to each create; an issue is there once one was ``done``."""
    made: list = []
    answers = list(answers)

    async def create(target, title, body, spec_only, assignee="", labels=None):
        made.append((title, body, labels))
        return answers.pop(0)

    async def find(repository, press):
        return _filing.there

    _filing.there = ""
    monkeypatch.setattr(new_work, "_create", create)
    monkeypatch.setattr(new_work, "find_by_marker", find)
    return made


DONE = new_work.Outcome("done", "Filed", f"https://github.com/{REPO}/issues/9001")
NEW = "github_issue:eerovil/agentdeck#9001"
TEXT = {"title": "Lunch time is wrong", "body": "The calendar says 11."}


def test_it_becomes_a_work_with_the_same_agent(asked, program, monkeypatch):  # noqa: F811
    client = _client(asked)
    page = _asked(asked, client)
    client.post(f"/api/sessions/{AGENT}/drafts", json={"place": LUNCH, "text": "Yes, 11:30"})
    made = _filing(monkeypatch, DONE)
    work = f"/api/sessions/{AGENT}/matter/work"
    assert client.post(work, json=TEXT).status_code == 409 and made == []  # nobody asked for it
    for _ in range(2):
        client.post(page + "/work", headers=PRESS)
    [(_, chat, told)] = _told(asked, "matter-work")
    assert chat == _chat(asked, AGENT) and "matter/work" in told
    got = client.post(work, json=TEXT).json()
    assert got["issue"] == f"{REPO}#9001" and f"Work agent for {REPO}#9001" in got["next"]
    repo = asked.state.config.work_controller.repositories[0]
    branch = new_work_start.start_detail(repo, asked.starts[0][0])["branch"]
    folder = first_message.write(got["issue"], repo, branch=branch)
    assert got["next"].endswith(folder), "the rule folder's words"
    again = client.post(work, json=TEXT).json()
    assert again["work_id"] == NEW and "Go on with it" in again["next"]
    [(title, body, labels)] = made
    assert title == TEXT["title"] and labels == ["agent"] and "Lunch at" not in body
    db = asked.state.db
    assert [link.place for link in db.work_threads(NEW)] == [LUNCH]
    assert db.open_drafts([LUNCH])[LUNCH].work_id == NEW
    assert work_drafts._agent(db._conn, NEW)[0] == _chat(asked, AGENT)
    start = controller_store(SimpleNamespace(app=asked)).new_work(asked.starts[0][0])
    assert start.outcome == "done"
    # The account its chat runs on, which the start chose itself (#6838).
    assert start.result["account"] == "claude_code:test"
    assert _rows(_tab(client)) == [f"place:{CAKE}"]
    assert client.get(page.removesuffix("/threads"), follow_redirects=False).headers[
        "location"
    ] == work_href(NEW)


def test_a_lost_answer_from_github_files_no_second_issue(asked, monkeypatch):
    client = _client(asked)
    page = _asked(asked, client)
    made = _filing(monkeypatch, new_work.Outcome("uncertain", "no answer"))
    client.post(page + "/work", headers=PRESS)
    lost = client.post(f"/api/sessions/{AGENT}/matter/work", json=TEXT)
    assert lost.status_code == 502 and len(made) == 1
    _filing.there = DONE.url  # it had been made
    pressed = client.post(page + "/work", headers=PRESS)
    assert pressed.headers["hx-redirect"] == work_href(NEW) and len(made) == 1
    assert [link.place for link in asked.state.db.work_threads(NEW)] == [LUNCH]


def test_one_filed_but_not_moved_is_finished_when_looked_at(asked, monkeypatch):
    client = _client(asked)
    page = _asked(asked, client)
    _filing(monkeypatch, DONE)
    client.post(page + "/work", headers=PRESS)
    become = asked.state.db.become
    monkeypatch.setattr(asked.state.db, "become", lambda *_: "")  # the deck stopped here
    client.post(f"/api/sessions/{AGENT}/matter/work", json=TEXT)
    assert asked.state.db.work_threads(NEW) == []
    monkeypatch.setattr(asked.state.db, "become", become)
    looked = client.get("/partials" + page + "/agent", headers=OWNER)
    assert looked.headers["hx-redirect"] == work_href(NEW)
    assert [link.place for link in asked.state.db.work_threads(NEW)] == [LUNCH]


def _overview(app, *works) -> None:
    One = SimpleNamespace
    cards = [One(work_id=w.work_id, source_label=w.source_key, title="Orders") for w in works]
    app.state.work_overview = One(overview=One(cards=cards, projection=None))


def test_moving_to_a_work_tells_its_agent(asked, program):  # noqa: F811
    client = _client(asked)
    page = _asked(asked, client)
    earlier = f"/chats/{_chat(asked, AGENT)}"
    assert client.get(earlier, headers=OWNER).status_code == 200
    client.post(f"/api/sessions/{AGENT}/drafts", json={"place": LUNCH, "text": "Yes, 11:30"})
    _overview(asked, WORK, OTHER)
    for wrong, why in (
        ("nonsense", "not a Work"),
        ("eerovil/agentdeck#1", "not a Work"),
        (f"{OTHER.repository}#7", "may not read"),
    ):
        got = client.post(page + "/move", data={"work": wrong}, headers=PRESS)
        assert why in got.text
    got = client.post(page + "/move", data={"work": ISSUE}, headers=PRESS)
    assert got.headers["hx-redirect"] == work_href(WORK.work_id)
    db = asked.state.db
    assert LUNCH in [link.place for link in db.work_threads(WORK.work_id)]
    assert db.open_drafts([LUNCH])[LUNCH].chat_id == _chat(asked, CHAT)
    [(_, chat, text)] = _told(asked, "matter-moved")
    assert chat == _chat(asked, CHAT) and earlier in text
    assert _join(client, CAKE).status_code == 409  # its old agent changes nothing now
    program.say(LUNCH, "Liisa Model", "Or 12?")
    _tend(asked)
    assert [c for _, c, _ in _told(asked, "thread-news")] == [_chat(asked, CHAT)]


def test_an_open_matter_is_kept_whole_and_offers_the_work_a_message_names(
    asked,
    program,  # noqa: F811
):
    client, db = _client(asked), asked.state.db
    page = _asked(asked, client)
    matter = page.split("/works/")[1].removesuffix("/threads")
    _join(client, CAKE)
    _overview(asked, WORK)
    program.say(LUNCH, "Liisa Model", f"It is {ISSUE}")
    _tend(asked)
    assert db.works_of_place(LUNCH) == [matter] and "2 conversations" in _tab(client)
    assert [c for _, c, _ in _told(asked, "thread-news")] == [_chat(asked, AGENT)]
    # Neither the owner's Connect nor another agent's draft takes one of them.
    threads = work_href(WORK.work_id) + "/threads"
    pressed = client.post(threads, data={"place": LUNCH, "action": "connect"}, headers=PRESS)
    assert "Not connected: it is in a matter" in pressed.text
    left = client.post(f"/api/sessions/{CHAT}/drafts", json={"place": LUNCH, "text": "Yes"})
    assert left.status_code == 409 and "in a matter" in left.json()["detail"]
    assert db.works_of_place(LUNCH) == [matter]
    side = _side(client, page)
    assert "names the Work" in side and "Move all of this there" in side
    client.post(page + "/move", data={"work": ISSUE}, headers=PRESS)
    assert {LUNCH, CAKE} <= {link.place for link in db.work_threads(WORK.work_id)}


def test_a_new_topic_that_names_an_issue_stays_in_its_matter(asked, program):  # noqa: F811
    client, db = _client(asked), asked.state.db
    page = _asked(asked, client)
    body = {"place": "spaces/shop", "text": f"See {ISSUE}", "topic": True}
    assert client.post(f"/api/sessions/{AGENT}/drafts", json=body).status_code == 200
    html = client.get("/partials" + page, headers=OWNER).text
    fields = dict(re.findall(r'name="(draft|revision|seen)" value="([^"]*)"', html))
    client.post(
        page + "/draft", data={**fields, "text": body["text"], "action": "send"}, headers=PRESS
    )
    program.arrive(program.given[0]["id"])
    _tend(asked)
    landed = program.replies[program.given[0]["id"]]["place"]
    matter = page.split("/works/")[1].removesuffix("/threads")
    assert db.works_of_place(landed) == [matter]
    assert db.matter(matter).named == WORK.work_id


def test_a_conversation_a_work_has_is_asked_about_there(asked, program):  # noqa: F811
    client, db = _client(asked), asked.state.db
    program.say(LUNCH, "Liisa Model", ISSUE)
    _tend(asked)  # linked while its own page was open
    got = _ask(client, text="Is it noon?")
    assert "belongs to the Work" in got.text and work_href(WORK.work_id) in got.text
    assert "Is it noon?" in got.text and asked.starts == []
    assert db.places_of_matters() == {} and db.works_of_place(LUNCH) == [WORK.work_id]
    add = {"place": CAKE, "action": "connect"}
    assert "belongs to a Work" in client.post(_at(LUNCH), data=add, headers=PRESS).text


def test_words_stay_while_the_messages_cannot_be_read(asked, program):  # noqa: F811
    client = _client(asked)
    page = _asked(asked, client)
    program.__exit__()
    for at in (_at(CAKE), page):
        for press, slot in (
            ("ask", "agent"),
            ("move", "agent"),
            ("work", "agent"),
            ("reply", "people"),
            ("draft", "people"),
            ("tell", "people"),
            ("handled", "people"),
        ):
            data = {"text": "Words", "place": CAKE, "id": "0" * 32, "repository": REPO}
            got = client.post(f"{at}/{press}", data=data, headers=PRESS)
            assert got.headers["hx-retarget"] == f"#work-{slot}-note", press
            assert got.headers["hx-reswap"] == "innerHTML" and "unavailable" in got.text
    looked = client.get("/partials" + page + "/agent", headers=OWNER)
    assert looked.headers["hx-retarget"] == "#work-agent-note" and "No project" not in looked.text
    assert len(asked.starts) == 1 and asked.state.db.open_drafts() == {}


def test_one_moved_after_make_it_a_work_ends_its_agent(asked, monkeypatch):
    client = _client(asked)
    page = _asked(asked, client)
    made = _filing(monkeypatch, DONE)
    client.post(page + "/work", headers=PRESS)
    _overview(asked, WORK)
    client.post(page + "/move", data={"work": ISSUE}, headers=PRESS)
    got = client.post(f"/api/sessions/{AGENT}/matter/work", json=TEXT).json()
    assert got["work_id"] == WORK.work_id and "whose own agent goes on" in got["next"]
    assert "Go on with it" not in got["next"] and made == []


def test_one_gone_is_said_on_a_matters_page(asked):
    client = _client(asked)
    page = _asked(asked, client)
    got = client.post(page, data={"place": "gone", "action": "connect"}, headers=PRESS)
    assert "not kept any more, so it was not connected" in got.text


def test_a_lone_conversation_moves_to_a_work_too(asked):
    client = _client(asked)
    _overview(asked, WORK)
    got = client.post(_at(LUNCH) + "/move", data={"work": ISSUE}, headers=PRESS)
    assert got.headers["hx-redirect"] == work_href(WORK.work_id)
    assert _rows(_tab(client)) == [f"place:{CAKE}"]


def test_a_matter_is_done_only_with_all_its_conversations(asked, program):  # noqa: F811
    client = _client(asked)
    page = _asked(asked, client)
    _join(client, CAKE)
    html = client.get("/partials" + page, headers=OWNER).text
    shown = re.findall(r'name="(place|up_to)" value="([^"]*)"', html.split("/handled")[1])
    data = {name: [v for n, v in shown if n == name] for name in ("place", "up_to")}
    assert len(data["place"]) == 2
    client.post(page + "/handled", data={k: v[:1] for k, v in data.items()}, headers=PRESS)
    assert len(_rows(_tab(client))) == 1
    client.post(page + "/handled", data=data, headers=PRESS)
    assert _rows(_tab(client)) == []
    program.say(CAKE, "Liisa Model", "Anyone?")
    assert "2 conversations" in _tab(client)


def test_only_the_owner_presses(asked):
    client = _client(asked)
    page = _asked(asked, client)
    other = {"tailscale-user-login": "x@example.com", "origin": "http://testserver"}
    for press in ("ask", "work", "move", "handled"):
        got = client.post(f"{page}/{press}", data={"text": "x", "work": ISSUE}, headers=other)
        assert got.status_code == 403, press
    assert client.get("/partials" + page + "/agent", headers=other).status_code == 403
