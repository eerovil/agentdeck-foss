"""The name a worker gives its Work when it reports (#2474): stored on the deck, never on GitHub.

A Work's title was its issue's, which is whatever the requester typed first — one was a pasted
chat link, and nothing could ever replace it but a person's own ✎ name.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from agentdeck.models import IssueRef
from agentdeck.work_overview import work_title

WORK_ID = "github_issue:eerovil/agentdeck#2147"


def titles(db):
    """Each Work's own chat's name, without the key it started under."""
    return {work_id: title for work_id, (title, _key) in db.work_start_chats().items()}
KEY = "claude_code:test:sid1"
URL = f"/api/sessions/{KEY}/work-title"


# --- the store -----------------------------------------------------------------------------------


def test_a_worker_name_survives_a_reopen_and_never_touches_the_operators(tmp_path):
    from agentdeck.db import Db

    db = Db(tmp_path / "control.sqlite3")
    assert db.work_agent_titles() == {}
    assert db.set_work_title(WORK_ID, "Mine")
    assert db.set_work_agent_title(WORK_ID, "Worker's name", KEY)

    reopened = Db(tmp_path / "control.sqlite3")
    assert reopened.work_agent_titles() == {WORK_ID: "Worker's name"}
    assert reopened.work_titles() == {WORK_ID: "Mine"}
    session = reopened._conn.execute(
        "SELECT agent_title_session_key FROM work_metadata WHERE work_id = ?", (WORK_ID,)
    ).fetchone()[0]
    assert session == KEY

    assert reopened.set_work_agent_title(WORK_ID, "", KEY)
    assert reopened.work_agent_titles() == {}
    assert reopened.work_titles() == {WORK_ID: "Mine"}


def test_the_operator_beats_the_worker_who_beats_the_issue_and_the_state_stays():
    from test_work_ui import WORK

    record = {"title": "https://deck/chats/abc", "state": "OPEN", "is_pr": False}
    assert work_title(WORK, record=record) == ("https://deck/chats/abc", "open")
    assert work_title(WORK, record=record, agent="Trip video") == ("Trip video", "open")
    assert work_title(WORK, record=record, custom="Mine", agent="Trip video") == ("Mine", "open")
    assert work_title(WORK, record=None, agent="Trip video") == ("Trip video", "")
    # The Work's own chat's name sits between the worker's and GitHub's (#3597).
    assert work_title(WORK, record=record, chat="Spec: cut it") == ("Cut it", "open")
    assert work_title(WORK, record=record, chat="zoined: spec") == ("zoined: spec", "open")
    assert work_title(WORK, record=record, chat="Spec:") == ("Spec:", "open")
    assert work_title(WORK, record=record, agent="Trip video", chat="Cut") == ("Trip video", "open")


def test_a_chat_in_several_works_names_none_of_them():
    """#3964: v1's chat, asked for v2 and v3, renamed itself "v3" and the v1 card read "v3".
    Its other Work registered on a later leg counts, since the projection keys the chat."""
    from agentdeck.web.work_view import own_chat_titles

    v1, v3 = WORK_ID, "github_issue:eerovil/agentdeck#2150"
    chat_of = {"k:own": "chat-1", "k:next": "chat-1", "k:alone": "chat-2"}
    works = {"chat-1": (v1,), "chat-2": (v3,)}
    projection = SimpleNamespace(works_for_chat=lambda chat: works.get(chat, ()))
    starts = {v1: ("Pilkkiminen v3", "k:own"), v3: ("Own name", "k:alone")}

    def titles():
        return own_chat_titles(starts, projection, chat_of.__getitem__)

    assert titles() == {v1: "Pilkkiminen v3", v3: "Own name"}
    works["chat-1"] = (v1, v3)  # registered from the leg "k:next"
    assert titles() == {v3: "Own name"}


# --- the worker's write --------------------------------------------------------------------------


def _history_deck(tmp_path):
    from test_web import _app_with_state

    app = _app_with_state(tmp_path, with_transcript=True)
    app.state.app_state.add_issue(KEY, IssueRef.parse(WORK_ID.removeprefix("github_issue:")))
    return app


@pytest.mark.asyncio
async def test_the_worker_names_its_own_work_and_a_repeat_changes_nothing(tmp_path):
    app = _history_deck(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        empty = (await client.get(URL)).json()
        assert empty == {"work_id": WORK_ID, "title": None, "agent_title": None, "source": None}

        first = await client.put(URL, json={"title": "  Work title   stuck on a link "})
        again = await client.put(URL, json={"title": "Work title stuck on a link"})
        read = (await client.get(URL)).json()

    named = {
        "work_id": WORK_ID,
        "title": "Work title stuck on a link",
        "agent_title": "Work title stuck on a link",
        "source": "agent",
    }
    assert first.status_code == 200 and first.json() == named
    assert again.json() == named and read == named
    assert app.state.control_db.work_agent_titles() == {WORK_ID: "Work title stuck on a link"}
    count = app.state.control_db._conn.execute("SELECT COUNT(*) FROM work_metadata").fetchone()
    assert count[0] == 1


@pytest.mark.asyncio
async def test_the_operators_name_still_shows_and_the_worker_cannot_clear_it(tmp_path):
    app = _history_deck(tmp_path)
    app.state.control_db.set_work_title(WORK_ID, "Mine")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        put = (await client.put(URL, json={"title": "Worker's"})).json()
        deleted = (await client.delete(URL)).json()

    assert put == {"work_id": WORK_ID, "title": "Mine", "agent_title": "Worker's", "source": "user"}
    assert deleted == {"work_id": WORK_ID, "title": "Mine", "agent_title": None, "source": "user"}
    assert app.state.control_db.work_titles() == {WORK_ID: "Mine"}
    assert app.state.control_db.work_agent_titles() == {}


@pytest.mark.asyncio
async def test_an_empty_name_is_refused(tmp_path):
    app = _history_deck(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.put(URL, json={"title": "  \n "})
    assert response.status_code == 422 and "must not be empty" in response.json()["detail"]
    assert app.state.control_db.work_agent_titles() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
async def test_a_chat_in_no_run_cannot_name_a_work(tmp_path, method):
    from test_web import _app_with_state

    app = _app_with_state(tmp_path, with_transcript=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        kwargs = {"json": {"title": "x"}} if method == "PUT" else {}
        response = await client.request(method, URL, **kwargs)
    assert response.status_code == 409 and "not part of any Work" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_rescue_chat_that_registered_the_issue_names_its_work(tmp_path):
    """#2552: the same rule as the resolution — a registered issue is the chat's own act."""
    from test_web import _app_with_state

    app = _app_with_state(tmp_path, with_transcript=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        registered = await client.post(
            f"/api/sessions/{KEY}/issues", json={"issue": WORK_ID.split(":", 1)[1]}
        )
        assert registered.status_code == 200, registered.text
        response = await client.put(URL, json={"title": "Rescued"})
    assert response.status_code == 200 and response.json()["work_id"] == WORK_ID
    assert app.state.control_db.work_agent_titles() == {WORK_ID: "Rescued"}


@pytest.mark.asyncio
async def test_a_chat_in_two_works_names_one_in_the_title_body(tmp_path):
    from test_web import _app_with_state

    other = "github_issue:eerovil/agentdeck#99"
    app = _app_with_state(tmp_path, with_transcript=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for work in (WORK_ID, other):
            registered = await client.post(
                f"/api/sessions/{KEY}/issues", json={"issue": work.split(":", 1)[1]}
            )
            assert registered.status_code == 200, registered.text
        unnamed = await client.put(URL, json={"title": "Which?"})
        named = await client.put(URL, json={"title": "This one", "work_id": other})
        stranger = await client.put(
            URL, json={"title": "No", "work_id": "github_issue:eerovil/agentdeck#12345"}
        )
    assert unnamed.status_code == 409
    assert named.status_code == 200 and named.json()["work_id"] == other
    assert stranger.status_code == 409
    assert app.state.control_db.work_agent_titles() == {other: "This one"}


# --- on the deck ---------------------------------------------------------------------------------


def _front_titles(overview) -> set[str]:
    front = overview.front
    return {row.card.title for row in (*front.needs_you, *front.active, *front.finished)}


