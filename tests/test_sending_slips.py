"""What a chat's page and the deck do when a send, a draft, the stream or a question meets a
change of account, a lost answer or an answer given elsewhere (#6688)."""

from dataclasses import replace
from types import SimpleNamespace

from test_chat_working_leg import QUIET_KEY, WORKING_KEY, _chat_app, _client

from agentdeck.models import InjectResult, TranscriptEvent
from agentdeck.web import routes_sse


def _moved_chat(tmp_path):
    """A chat of two parts and a switch that makes the other part the one at work."""
    app, _chat = _chat_app(tmp_path)
    state = app.state.app_state
    delivered = []

    async def start(account, session, provider, message, images=None, **kwargs):
        delivered.append((session.key, message, kwargs.get("action_id")))
        return InjectResult(True)

    app.state.injector.start = start

    def move():
        one, two = state.sessions[WORKING_KEY], state.sessions[QUIET_KEY]
        for part, other in ((one, two), (two, one)):
            state.update_session(
                replace(part, status=other.status, last_activity=other.last_activity)
            )
        assert state.chat_current_session_key(WORKING_KEY) == QUIET_KEY

    return app, delivered, move


async def test_a_send_tried_again_after_a_move_is_not_delivered_twice(tmp_path):
    """S1: each account has its own record of what arrived, so the part first handed the
    message is the only one that may take it again. A new press is a new message."""
    app, delivered, move = _moved_chat(tmp_path)
    async with _client(app) as client:

        async def send(action):
            return await client.post(
                f"/sessions/{WORKING_KEY}/inject",
                data={"message": "once"},
                headers={"origin": "http://test", "x-agentdeck-action-id": action},
            )

        assert (await send("press-one-0001")).status_code == 202
        # On the same account a resend goes on, and that account's record tells it apart.
        assert (await send("press-one-0001")).status_code == 202
        move()
        late = await send("press-one-0001")
        assert late.status_code == 504 and "It was not sent again" in late.text
        assert (await send("press-two-0002")).status_code == 202
    assert [key for key, *_ in delivered] == [WORKING_KEY, WORKING_KEY, QUIET_KEY]


async def test_a_send_the_deck_cannot_record_is_refused(tmp_path, monkeypatch):
    app, delivered, _move = _moved_chat(tmp_path)
    monkeypatch.setattr(app.state.budget_db, "claim_page_send", lambda *_: None)
    async with _client(app) as client:
        answer = await client.post(
            f"/sessions/{WORKING_KEY}/inject",
            data={"message": "once"},
            headers={"origin": "http://test", "x-agentdeck-action-id": "press-one-0001"},
        )
    assert answer.status_code == 409 and delivered == []


async def test_a_reader_away_while_the_chat_went_back_gets_the_rest_of_both_parts(
    tmp_path, monkeypatch
):
    """S4: what they missed of the part they were on, then the part the chat went back to."""
    app, _delivered, _move = _moved_chat(tmp_path)
    held = {
        WORKING_KEY: ["one", "two", "after the return"],
        QUIET_KEY: ["seen", "missed on the second"],
    }

    async def cursor(_account, session):
        return 0, len(held[session.key])

    async def read(_account, session, after_seq=0, **_):
        return [
            TranscriptEvent(seq=n, role="assistant", text=text)
            for n, text in enumerate(held[session.key], 1)
            if n > after_seq
        ]

    monkeypatch.setitem(
        routes_sse.PROVIDERS,
        "claude_code",
        SimpleNamespace(transcript_cursor=cursor, read_transcript=read),
    )
    caught = await routes_sse._catch_up_to_leg(
        SimpleNamespace(app=app, url_for=lambda *a, **k: ""),
        chat_keys=(WORKING_KEY, QUIET_KEY),
        from_leg=1,
        from_seq=1,
        to_leg=0,
    )
    places = [
        caught.html.index(text)
        for text in ("missed on the second", "leg-switch", "after the return")
    ]
    assert places == sorted(places)
    assert ">seen<" not in caught.html
    assert caught.seq == 3
