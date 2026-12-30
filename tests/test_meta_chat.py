"""The deck chat (#3403): one always-on chat that starts a fresh leg after an idle hour."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from deck_chat_guide import CALLS, GUIDE, SHAPES, guide_holds, shape_holds
from httpx import ASGITransport, AsyncClient
from public_copy import shipped

from agentdeck import meta_chat, rare_fault
from agentdeck.app import create_app
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, InjectConfig, MetaChatConfig
from agentdeck.inject import StartedChat
from agentdeck.models import Capability, InjectResult, Session, SessionStatus
from agentdeck.web.render import display_chat_message

KEY = "claude_code:main:sid1"


def _app(tmp_path, *, idle_minutes: float, deck_chat: bool = True, cwd=None):
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "history.db")),
        inject=InjectConfig(enabled=True, max_message_chars=4000),
        meta_chat=MetaChatConfig(cwd=str(cwd or tmp_path)),
        accounts=[
            AccountConfig(provider="codex", label="other", config_dir=str(tmp_path / "c")),
            AccountConfig(provider="claude_code", label="main", config_dir=str(tmp_path)),
        ],
    )
    app = create_app(config)
    app.state.app_state.update_session(
        Session(
            KEY,
            "claude_code:main",
            "sid1",
            SessionStatus.IDLE,
            cwd=tmp_path,
            last_activity=datetime.now(UTC) - timedelta(minutes=idle_minutes),
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
        )
    )
    if deck_chat:
        app.state.db.record_deck_chat_start("first-token", meta_chat.FIRST)
        app.state.app_state.budget_db.record_session_token("first-token", KEY)
    starts, sends = [], []
    injector = app.state.injector

    async def start_new(account, provider, cwd, message, images=None, **kwargs):
        starts.append({"account": account.key, "cwd": cwd, "message": message, **kwargs})
        injector._record_start(
            StartedChat(
                token=kwargs["session_token"],
                account_key=account.key,
                cwd=str(cwd),
                message=message,
                origin=kwargs["origin"],
                source_session_key=kwargs.get("source_session_key"),
            )
        )
        return InjectResult(True)

    async def start(_account, _session, _provider, message, images, **_kwargs):
        sends.append(message)
        return InjectResult(True)

    app.state.injector.start_new = start_new
    app.state.injector.start = start
    return app, starts, sends


def _client(app):
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"origin": "http://test"}
    )


def test_a_fresh_leg_only_after_the_whole_quiet_window():
    now = datetime.now(UTC)
    session = Session(KEY, "claude_code:main", "sid1", SessionStatus.IDLE)
    for minutes, expected in ((59, False), (61, True)):
        quiet = replace(session, last_activity=now - timedelta(minutes=minutes))
        assert meta_chat.needs_fresh_leg(quiet, busy=False, now=now, minutes=60) is expected
    stale = replace(session, last_activity=now - timedelta(hours=3))
    # A working turn, a queued message or no recorded activity keeps the message here.
    assert not meta_chat.needs_fresh_leg(
        replace(stale, thinking=True), busy=False, now=now, minutes=60
    )
    assert not meta_chat.needs_fresh_leg(stale, busy=True, now=now, minutes=60)
    assert not meta_chat.needs_fresh_leg(session, busy=False, now=now, minutes=60)
    assert meta_chat.needs_fresh_leg(
        replace(session, last_activity=now - timedelta(minutes=11)), busy=False, now=now, minutes=10
    )


def test_the_chat_view_hides_the_brief_behind_a_mark():
    from agentdeck.voice_lines import (
        ASK_VOICE_LINE_FI,
        DECK_NEWS_LINE_FI,
        DECK_VOICE_LINE,
        DECK_VOICE_LINE_FI,
        VOICE_LINE,
    )

    first = meta_chat.with_brief("What is running?")
    # #3481: answers follow the question API's answer_with, a box never by chat message.
    brief = meta_chat.brief()
    assert meta_chat.WORK_START_CHECK in brief
    assert "/question and follow each question's answer_with" in brief
    assert "chat message only where it says message" in brief
    # #5564: and quotes the owner's own words, so the Work takes them as their answer.
    # The fields themselves are told once, in the guide (#6767).
    assert "with the owner's-answer fields that `GET $AGENTDECK_URL/api/guide/deck-chat`" in brief
    assert "owner_words" not in brief
    guide = " ".join(meta_chat.API_GUIDE.split())
    assert '`"owner_answer": true`, `"owner_words"' in guide
    assert "your reply held a link or did not name that Work alone" in guide
    assert '`"answered_reply": "<your reply just before it, exactly>"`' in guide
    # #5564 review: and the reply that asks them names that one Work, before they answer.
    assert "When you ask the owner about a Work's question, name that one Work" in brief
    assert "as owner/repo#n, with no link and no other issue" in brief
    assert "(the token, not your key)" in meta_chat.API_GUIDE
    assert "Never answer a question box by chat message" in brief
    # #3773: "do you need me?" is one call, answered by the 🔊 paragraph alone.
    assert "make one call, GET $AGENTDECK_URL/api/works/needs-you" in brief
    # #4928: "what is in my envelope" is one read, and marking read only when asked.
    assert "make one call, GET $AGENTDECK_URL/api/works/envelope" in brief
    assert "Reading it marks nothing read" in guide
    assert "envelope/seen as the deck-chat guide shows" in brief
    assert "Only when the owner's own words ask to mark items read" in brief
    # #4828: a Work about a topic is found locally, not with gh search.
    assert "GET $AGENTDECK_URL/api/works/search?q=<words>" in brief
    # #4832: Works waiting only for Finish are left out, with no count either.
    assert "needs-you?finish=0" in brief
    assert "then a count of the rest" in brief
    assert "Never mention Works that only wait for Finish, not even as a count" in brief
    # #4996: only Works waiting under a day are named, the older ones counted in one line.
    assert "needs-you?finish=0&max_age_hours=24" in brief
    assert "end with one short line counting its older field" in brief
    # #4827: how a Work is going is one read of its status, gh only for what it lacks.
    assert "read GET $AGENTDECK_URL/api/works/<owner>/<repo>/<number> first" in brief
    assert "write only the 🔊 paragraph, with nothing after it" in brief
    # #5120: its view of a review-finding question offers and recommends "Accept as is".
    assert "recommend 'Accept as is' whenever the case is rare" in brief
    assert "post it only as the owner's own words" in brief
    assert "say plainly what they choose (such as to accept a finding as is)" in brief
    assert f"or {rare_fault.COSTLY}; if the Work did not offer it" in brief
    # #6354: a question is one plain question, never numbered; a plain yes picks its advice.
    assert "options by number" not in brief
    # Told once, in the line each spoken message ends with, which a relayed question follows.
    assert "number the choices" not in brief
    assert "Relay a Work's question there too, asked the way the voice mode line" in brief
    for line in (DECK_VOICE_LINE, DECK_VOICE_LINE_FI, DECK_NEWS_LINE_FI, ASK_VOICE_LINE_FI):
        assert "Never number the choices or offer 'none of these'" in line
        assert "Do not use your question tool" in line
    assert "are a plain yes to the one you recommended" in brief
    # #3816: the owner can send the deck chat's page to another chat by asking.
    assert "to $AGENTDECK_URL/api/view/open-chat; your page moves there" in brief
    # #4643's spoken merge went with the Work rewrite (#5829): the owner presses Merge (#5826).
    assert "api/works/merge" not in brief
    assert "ask them to press Merge on its Work page" in brief
    # #3814: the owner can switch every open page's project tabs by asking.
    assert "to $AGENTDECK_URL/api/view/project-filter; every open page switches" in brief
    # #4826: an endpoint the brief does not name is looked up in its guide, not the source.
    assert "read `GET $AGENTDECK_URL/api/guide/deck-chat` for the endpoints" in brief
    assert "never read openapi.json or AgentDeck's source code" in brief
    # #4829: "what happened since" is one read of the deck's own logs, not gh searches.
    assert "GET $AGENTDECK_URL/api/activity?since=<UTC time ending in Z>" in brief
    assert "no git log, no gh search" in brief
    later = meta_chat.with_brief("And now?", "https://deck/sessions/x/transcript")
    assert display_chat_message(first) == "🎙️ What is running?"
    assert display_chat_message(later) == "🎙️ And now?"
    assert display_chat_message(f"{later}\n\n{VOICE_LINE}") == "🎙️ And now? 🎧"
    # Only a leading brief is the deck's own.
    assert display_chat_message(f"quote: {first}") == f"quote: {first}"


async def test_the_deck_chat_guide_names_each_endpoint_with_its_shape(tmp_path):
    """#4826: the deck chat guessed response shapes and crashed on them; its guide names
    each endpoint it uses with the shape it answers in, served at /api/guide/deck-chat."""
    app = create_app(AppConfig(accounts=[], db_path=tmp_path / "deck.db"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://deck") as client:
        guide = (await client.get("/api/guide/deck-chat")).text
    assert guide == meta_chat.API_GUIDE
    flat = " ".join(guide.split())
    for endpoint in (
        "GET /api/works/needs-you",
        "GET /api/works/population",
        "GET /works/<owner>/<repo>/<n>/chat",
        "GET /api/works/envelope",
        "POST /api/works/envelope/seen",
        "GET /api/issues",
        "GET /api/view/chats",
        "GET /api/works/status-log",
        "GET /api/activity?since=<UTC time ending in Z>",
        "GET /api/git-context",
        "GET /api/usage",
        "GET /api/works/<owner>/<repo>/<n>/question",
        "POST /api/works/<owner>/<repo>/<n>/message",
        "POST /api/view/open-chat",
        "GET /sessions/<key>/transcript.json",
    ):
        assert f"`{endpoint}" in flat, endpoint
    assert 'the list is `["issues"]["repositories"]`' in flat
    # #4934 review: the message route reads `from` as a session key, never a token.
    assert '"from": "<your session key: the session_key of GET /api/sessions/by-token/' in flat
    assert '{"interaction_id": "<interaction.id>", "answers":' in flat
    # #4833 helpers: an option is answered by its value, as the answer handler matches it.
    assert '["<option value, or its label when value is null or empty>"]' in flat
    # #4830: the question read carries a ready body, so the chat need not look it up.
    assert '"answer_url", "answer_body", "interaction"' in flat
    assert "The route refuses the placeholder." in flat
    # #4833 review: a flag that says the deck could not look is named beside its list.
    assert 'say "no open pull requests" only when `pulls_complete`' in flat
    assert "call an empty answer provisional until it is true" in flat


@shipped("tests/test_staging.py")
def test_every_call_the_rules_name_is_in_the_list_and_every_shape_is_checked():
    """#6767: a call the rules name has its entry, and a test holds each shape in it against
    a real answer. When this fails on a new entry, call ``guide_holds`` where a test has one."""

    def places(paths):
        return {re.sub(r"<(\w+)>", lambda m: f"<{m[1][0]}>", path) for path in paths}

    named = re.findall(r"\$AGENTDECK_URL(/[^\s?;:,`)]+)", meta_chat.BRIEF)
    named = places(path.rstrip(".") for path in named)
    listed = places(call.split(" ", 1)[1] for call in CALLS)
    assert len(named) > 8 and named - listed == {"/api/guide/deck-chat"}
    tests = "".join(path.read_text() for path in Path(__file__).parent.glob("test_*.py"))
    held = set(re.findall(r'guide_holds\(\s*"((?:GET|POST) [^"]+)"', tests))
    assert len(SHAPES) > 14 and held == set(SHAPES)


def test_a_list_that_names_an_absent_field_or_shows_no_row_fails():
    shape = '{"ready", "older"?, "works": [{"ref", "under"?}], "by": {"<key>": {"at"}}}'
    real = {"ready": True, "works": [{"ref": "a#1", "new": 1}], "by": {"k": {"at": 1}}}
    shape_holds(shape, real)
    for wrong in (
        {key: value for key, value in real.items() if key != "ready"},
        {**real, "works": [{"ref": "a#1"}, {"name": "a#2"}]},
        {**real, "works": []},
        {**real, "by": {"k": {}}},
    ):
        with pytest.raises(AssertionError):
            shape_holds(shape, wrong)


async def test_the_list_holds_for_a_works_open_question_box(tmp_path, monkeypatch):
    from agentdeck.models import InteractionOption, InteractionQuestion, PendingInteraction
    from agentdeck.web import routes_works

    box = PendingInteraction(
        "box", "question", "t", None, "Which?",
        questions=(InteractionQuestion("q", "", "Which?", (InteractionOption("Red"),)),),
    )
    monkeypatch.setattr(routes_works, "_open_asks", lambda *_: [(KEY, "A chat", "Which?", box)])
    app, _starts, _sends = _app(tmp_path, idle_minutes=5)
    async with _client(app) as client:
        answer = (await client.get("/api/works/acme/games/7/question")).json()
    guide_holds("GET /api/works/<owner>/<repo>/<n>/question", answer)
    (inner,) = re.findall(r"`interaction` \(also null\) is `(\{.*?\})`", GUIDE)
    shape_holds(inner, answer["questions"][0]["interaction"])


async def test_an_idle_deck_chat_starts_a_fresh_leg_of_the_same_chat(tmp_path):
    app, starts, sends = _app(tmp_path, idle_minutes=61)
    # #4830: the old leg's shell moved into a repository; the new leg starts in
    # [meta_chat] cwd all the same.
    repository = tmp_path / "agentdeck"
    repository.mkdir()
    state = app.state.app_state
    state.update_session(replace(state.sessions[KEY], cwd=repository))
    async with _client(app) as client:
        response = await client.post(
            f"/sessions/{KEY}/inject",
            data={"message": "What is running?"},
            headers={"hx-request": "true", "x-agentdeck-action-id": "send-fresh-leg"},
        )

    assert response.status_code == 202, response.text
    # #4643: the message's own fresh start does not take its words back.
    assert state.person_words[state.chat_identity_key(KEY)].words == "What is running?"
    assert "Fresh start" in response.text and 'id="inject-result"' in response.text
    assert sends == []
    [start] = starts
    assert start["account"] == "claude_code:main" and start["cwd"] == tmp_path
    assert start["origin"] == "deck_chat" and start["source_session_key"] == KEY
    # Its own shorter guide (#4831).
    assert start["role"] == "deck"
    assert start["message"].startswith("(Deck chat: ")
    assert start["message"].endswith("\n\nWhat is running?")
    assert f"/sessions/{KEY}/transcript" in start["message"]
    resets = [
        token for token, kind, _ in app.state.db.deck_chat_starts() if kind == meta_chat.RESET
    ]
    assert resets == [start["session_token"]]
    # The new leg's seam reads as a fresh start once its token resolves.
    app.state.app_state.budget_db.record_session_token(resets[0], "claude_code:main:sid2")
    assert app.state.app_state.chat_rollover_reasons(KEY)["claude_code:main:sid2"] == (
        meta_chat.IDLE_RESET
    )


async def test_an_idle_deck_chat_without_its_folder_keeps_the_message_and_says_why(
    tmp_path, caplog
):
    """#4830: with no [meta_chat] cwd folder the reset is skipped, logged, and the
    message still reaches the old leg rather than being refused."""
    app, starts, sends = _app(tmp_path, idle_minutes=61, cwd=tmp_path / "gone")
    with caplog.at_level("WARNING", logger="agentdeck.web.routes_actions"):
        async with _client(app) as client:
            response = await client.post(
                f"/sessions/{KEY}/inject", data={"message": "What is running?"}
            )
    assert response.status_code == 202, response.text
    assert starts == [] and sends == ["What is running?"]
    assert "deck chat idle reset skipped" in caplog.text and "gone" in caplog.text


async def test_continuing_the_deck_chat_starts_its_next_leg_in_its_own_folder(tmp_path):
    """#4830: Continue is the deck chat's other way to a new leg, so it too starts in
    [meta_chat] cwd rather than the folder the old leg's shell moved into."""
    app, starts, _sends = _app(tmp_path, idle_minutes=5)
    repository = tmp_path / "agentdeck"
    repository.mkdir()
    state = app.state.app_state
    state.update_session(replace(state.sessions[KEY], cwd=repository))
    async with _client(app) as client:
        response = await client.post(
            f"/sessions/{KEY}/continue", data={"account_key": "claude_code:main"}
        )
        assert response.status_code == 202, response.text
        for _ in range(10):
            if starts:
                break
            await asyncio.sleep(0)
    [start] = starts
    assert start["cwd"] == tmp_path
    assert "no longer exists" not in start["message"]


async def test_a_recent_deck_chat_or_any_other_chat_keeps_the_message_where_it_is(tmp_path):
    recent, recent_starts, recent_sends = _app(tmp_path / "a", idle_minutes=5)
    other, other_starts, other_sends = _app(tmp_path / "b", idle_minutes=600, deck_chat=False)
    for app in (recent, other):
        async with _client(app) as client:
            response = await client.post(f"/sessions/{KEY}/inject", data={"message": "hi"})
        assert response.status_code == 202, response.text
    assert recent_starts == other_starts == []
    assert recent_sends == other_sends == ["hi"]


async def test_meta_starts_the_deck_chat_once_then_redirects_to_it(tmp_path):
    app, starts, _sends = _app(tmp_path, idle_minutes=5, deck_chat=False)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "fi"
    async with _client(app) as client:
        page = await client.get("/meta")
        assert page.status_code == 200 and 'hx-post="/meta/new"' in page.text
        # Before it is the deck chat, the chat offers no "Stay on deck chat" (#4959).
        plain = (await client.get(f"/sessions/{KEY}")).text
        assert "data-deck-voice-hold" not in plain and "data-deck-chat" not in plain
        assert "data-voice-start" not in plain
        assert "🎧" not in plain and 'title="Dictate"' in plain
        started = await client.post("/meta/new", data={"message": "Hello deck"})
        assert started.status_code == 202, started.text
        [start] = starts
        # The first Claude account, in the configured folder, with the first-leg brief.
        assert start["account"] == "claude_code:main" and start["cwd"] == tmp_path
        assert start["message"] == meta_chat.with_brief("Hello deck")
        assert start["role"] == "deck"
        assert "Earlier conversation" not in start["message"]
        assert (await client.post("/meta/new", data={"message": "again"})).status_code == 409

        state = app.state.app_state
        state.budget_db.record_session_token(start["session_token"], KEY)
        # The start's "Open it" link lands on the chat itself, which names it, over the
        # chat's own self-chosen title.
        state.set_generated_title(KEY, "Agent's own name", "sig", source="agent")
        deck_page = await client.get(f"/sessions/{KEY}")
        assert deck_page.status_code == 200
        # The deck chat's page is marked as it, and its 🎤 menu offers to keep the talk on it
        # while another chat is open (#4959, deck_voice_hold.js).
        assert f'data-deck-chat="{state.chat_path_for_session(KEY)}"' in deck_page.text
        assert 'role="menuitemcheckbox" aria-checked="false" data-deck-voice-hold' in deck_page.text
        assert state.generated_title_for(KEY).title == meta_chat.TITLE
        # A name the owner typed stands.
        state.set_generated_title(KEY, "My helper", "sig", source="user")
        redirect = await client.get("/meta", follow_redirects=False)
        # The Android app's voice shortcut (#4978): the flag goes on to the deck chat.
        voiced = await client.get("/meta?voice=on", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"].endswith(state.chat_path_for_session(KEY) or KEY)
    assert voiced.headers["location"].endswith(f"{state.chat_path_for_session(KEY)}?voice=on")
    assert state.generated_title_for(KEY).title == "My helper"


def test_the_deck_chat_runs_only_on_a_claude_account():
    from types import SimpleNamespace as Account

    codex = Account(label="work", provider_id="codex")
    first, named = (Account(label=label, provider_id="claude_code") for label in ("a", "b"))
    accounts = [codex, first, named]
    assert meta_chat.resolve_account(accounts, None) is first
    assert meta_chat.resolve_account(accounts, "b") is named
    # A label naming another provider's account is refused, not used.
    assert meta_chat.resolve_account(accounts, "work") is None


async def test_a_first_start_lost_to_a_restart_still_blocks_a_second_one(tmp_path):
    """A web restart drops the start's record, not the start: while the runtime may still
    be spawning it, /meta/new refuses; a start lost for longer frees the way."""
    app, starts, _sends = _app(tmp_path, idle_minutes=5, deck_chat=False)
    db = app.state.db
    db.record_deck_chat_start("lost-now", meta_chat.FIRST)
    async with _client(app) as client:
        refused = await client.post("/meta/new", data={"message": "Hello deck"})
        assert refused.status_code == 409 and starts == []
        # A secret never rides a first message, whatever the fence says.
        secret = await client.post("/meta/new", data={"message": "/secret API_TOKEN abc123"})
        assert secret.status_code == 422 and "abc123" not in secret.text
        long_ago = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        db._write("UPDATE deck_chat_starts SET created_at = ?", (long_ago,))
        accepted = await client.post("/meta/new", data={"message": "Hello deck"})
    assert accepted.status_code == 202, accepted.text
    assert len(starts) == 1


async def test_a_chat_moves_only_its_own_pages_to_another_chat(tmp_path):
    """#3816, #3857: the deck chat, or any chat naming itself as ``from``, names a chat;
    only a stream showing the asking chat carries the jump, once, as it is made and
    never in a prime."""
    import asyncio

    from agentdeck.chat_jump import jump_topic
    from agentdeck.web.routes_sse import _session_stream

    app, _starts, _sends = _app(tmp_path, idle_minutes=5)
    state = app.state.app_state
    other = replace(state.sessions[KEY], key="claude_code:main:sid2", session_id="sid2")
    work = replace(state.sessions[KEY], key="claude_code:main:sid3", session_id="sid3")
    state.update_session(other)
    state.update_session(work)
    state.budget_db.record_session_token("work-token", work.key)
    state.set_generated_title(other.key, "The login bug", "sig", source="agent")

    class Page:
        query_params: dict = {}

        def __init__(self):
            self.app = app

        async def is_disconnected(self):
            return False

    async def frames_until_jump(stream):
        while "event: chat_jump" not in (frame := await asyncio.wait_for(anext(stream), 5)):
            assert "data-chat-jump" not in frame
        return frame

    def listening(key):
        return state.bus.subscribers(jump_topic(state.chat_identity_key(key)))

    deck, elsewhere = _session_stream(Page(), KEY), _session_stream(Page(), other.key)
    working = _session_stream(Page(), work.key)
    try:
        # Each stream subscribes at its first frame, to its own chat's jumps alone.
        for stream in (deck, elsewhere, working):
            await asyncio.wait_for(anext(stream), 5)
        assert [listening(key) for key in (KEY, other.key, work.key)] == [1, 1, 1]
        async with _client(app) as client:
            chats = (await client.get("/api/view/chats")).json()
            guide_holds("GET /api/view/chats", chats)
            chats = chats["chats"]
            title = state.sessions[other.key].display_title
            assert "The login bug" in title
            assert (other.key, title) in [(c["key"], c["title"]) for c in chats]
            for body, status in (
                ({"chat": "nope"}, 404),
                ({"chat": KEY}, 409),
                ({}, 400),
                ({"chat": other.key, "from": "nope"}, 404),
                ({"chat": work.key, "from": "work-token"}, 409),
            ):
                assert (await client.post("/api/view/open-chat", json=body)).status_code == status
            assert app.state.chat_jumps.fresh(state.chat_identity_key(KEY)) is None
            answer = await client.post("/api/view/open-chat", json={"chat": other.key})
            guide_holds("POST /api/view/open-chat", answer.json())
            path = state.chat_path_for_session(other.key)
            assert answer.json() == {"opened": path, "title": title, "pages": 1}
            frame = await frames_until_jump(deck)
            # A Work's chat, named by its token, moves its own page, to the chat
            # ``opened`` named; the deck chat's page has nothing more to hear.
            answer = await client.post(
                "/api/view/open-chat", json={"chat": path, "from": "work-token"}
            )
            assert answer.json() == {"opened": path, "title": title, "pages": 1}
            moved = await frames_until_jump(working)
            assert app.state.chat_jumps.fresh(state.chat_identity_key(other.key)) is None
    finally:
        for stream in (deck, elsewhere, working):
            await stream.aclose()
    assert f"&#34;path&#34;: &#34;{path}&#34;" in frame
    assert frame.count("event: chat_jump") == 1
    assert f"&#34;path&#34;: &#34;{path}&#34;" in moved
    # With no page showing the asking chat, the answer says why none moved.
    async with _client(app) as client:
        answer = (
            await client.post("/api/view/open-chat", json={"chat": other.key, "from": work.key})
        ).json()
    assert answer["pages"] == 0 and "no page is showing" in answer["why"]


def test_a_jump_finds_a_work_by_any_spelling_of_its_reference():
    from types import SimpleNamespace

    from agentdeck.chat_jump import work_matches

    cards = [
        SimpleNamespace(work_id="github_issue:eerovil/agentdeck#3816"),
        SimpleNamespace(work_id="github_issue:eerovil/bazaar#3816"),
        SimpleNamespace(work_id="github_issue:eerovil/agentdeck#38"),
    ]
    one = [cards[0]]
    for ref in ("eerovil/AgentDeck#3816", "agentdeck#3816", cards[0].work_id, " agentdeck#3816 "):
        assert work_matches(cards, ref) == one, ref
    assert work_matches(cards, "#3816") == work_matches(cards, "3816") == cards[:2]
    assert work_matches(cards, "other#3816") == work_matches(cards, "agentdeck") == []
