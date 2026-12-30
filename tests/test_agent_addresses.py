"""What an agent hears from the addresses it calls about its own chat (#6732): the limits are
told beforehand, a guessed address names real ones, "saved" means saved, and a wait for a merge
that already happened wakes the chat. The cases are the issue's Acceptance v2."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from agentdeck.agent_guide.composer import Composer
from agentdeck.app import create_app
from agentdeck.config import (
    AccountConfig,
    AppConfig,
    GitHubWebhookConfig,
    HistoryConfig,
    RestartNudgeConfig,
)
from agentdeck.wake_on import read_live
from agentdeck.web import routes_api
from agentdeck.webhook_tailer import WebhookTailer
from agentdeck.work_controller.policy import LIVE_CHECK_TEXT
from agentdeck.work_resolution import (
    MAX_LIVE_NOTE,
    MAX_TITLE,
    ResolutionError,
    normalize_live_check,
)

pytestmark = pytest.mark.anyio

KEY = "claude_code:alt:fresh"
CHAT = f"/api/sessions/{KEY}"
PULL = "eerovil/agentdeck#12"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def app(tmp_path):
    app = create_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "budgets.db")),
            restart_nudge=RestartNudgeConfig(file=str(tmp_path / "restart-nudge.json")),
            github_webhook=GitHubWebhookConfig(state_dir=str(tmp_path / "github-webhooks")),
            accounts=[
                AccountConfig(provider="claude_code", label="alt", config_dir=str(tmp_path / "alt"))
            ],
        )
    )
    app.state.app_state.session_key_has_token = lambda candidate: candidate == KEY
    return app


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


# --- A1: the limits are told beforehand ----------------------------------------------------------


async def test_the_texts_tell_the_limits_the_checks_enforce():
    sent = LIVE_CHECK_TEXT.format(merged="o/r#1", shas="abc")
    assert f"at most {MAX_LIVE_NOTE} characters" in sent
    assert normalize_live_check("verified", "x" * MAX_LIVE_NOTE)
    with pytest.raises(ResolutionError, match=f"it has {MAX_LIVE_NOTE + 1}"):
        normalize_live_check("verified", "x" * (MAX_LIVE_NOTE + 1))
    steps = f"At most {routes_api.PERSON_STEPS_MAX} of each, {routes_api.PERSON_STEP_CHARS} char"
    waits = " ".join(Composer().page("waits").split())
    assert steps in waits
    assert "the deck itself reads at once whether it already is" in waits


# --- A2, A3: guessed and removed addresses -------------------------------------------------------


async def test_a_guessed_address_names_real_ones_and_a_wrong_method_the_right_ones(client):
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        guessed = await client.request(method, f"{CHAT}/wake_on")
        assert guessed.status_code == 404
        assert guessed.json()["detail"].startswith("no such API route. Nearest: ")
        assert "POST /api/sessions/{session_key}/wake-on;" in guessed.json()["detail"]
    other = await client.post("/api/works/eerovil/agentdeck/5/dates")
    assert "/api/works/{owner}/{repo}/{number}/date" in other.json()["detail"]
    wrong = await client.put(f"{CHAT}/pre-review-done")
    assert (wrong.status_code, wrong.headers["allow"]) == (405, "POST")
    assert "takes POST" in wrong.json()["detail"]
    # What an older gh shim still calls: refused in words, and it goes on (it catches any answer).
    for gone in ("filed", "pr-ready", "pr-ready/received"):
        assert (await client.post(f"/api/works/{gone}", json={})).status_code == 404
    kept = await client.post("/api/works/close-check", json={"issue": "eerovil/agentdeck#5"})
    assert kept.json() == {"current": False}


# --- A4: a wait is cancelled with its id at the end of the address --------------------------------


async def test_a_wait_is_cancelled_by_its_id_at_the_end_of_the_address(client):
    ids = []
    for minutes in (30, 40):
        made = await client.post(
            f"{CHAT}/wake-on", json={"after_minutes": minutes, "waiting_for": str(minutes)}
        )
        ids.append(made.json()["registered"]["id"])
    wrong = await client.delete(f"{CHAT}/wake-on/000000000000")
    assert wrong.status_code == 404 and all(i in wrong.json()["detail"] for i in ids)
    left = await client.delete(f"{CHAT}/wake-on/{ids[0]}")
    assert [wait["id"] for wait in left.json()["waits"]] == [ids[1]]


# --- A5, A6: misspelt fields and long names -------------------------------------------------------


async def test_a_misspelt_field_is_refused_by_name_and_empties_no_list(client, caplog):
    caplog.set_level("INFO")
    await client.put(f"{CHAT}/issues", json={"issues": ["eerovil/agentdeck#5"]})
    refused = await client.put(f"{CHAT}/issues", json={"issue": ["eerovil/agentdeck#6"]})
    assert refused.status_code == 422
    assert "unknown field issue; this address takes issues" in refused.text
    assert "IssuesRequest refused unknown fields: issue" in caplog.text
    # Without the list at all nothing is emptied either; an empty list still empties it.
    for path in ("issues", "pull-requests"):
        assert (await client.put(f"{CHAT}/{path}", json={})).status_code == 422
    assert (await client.get(f"{CHAT}/issues")).json()["issues"][0]["number"] == 5
    assert (await client.put(f"{CHAT}/issues", json={"issues": []})).json()["issues"] == []
    # A check outside its own field was dropped in silence, and the wait never looked.
    wait = {"after_minutes": 60, "waiting_for": "x", "command": "true", "every_minutes": 5}
    dropped = await client.post(f"{CHAT}/wake-on", json=wait)
    assert dropped.status_code == 422 and "command, every_minutes" in dropped.text
    assert (await client.get(f"{CHAT}/wake-on")).json()["waits"] == []


async def test_a_name_over_the_limit_is_refused_not_cut(client, monkeypatch):
    assert (await client.put(f"{CHAT}/title", json={"title": "a" * 80})).status_code == 200
    long = await client.put(f"{CHAT}/title", json={"title": "b" * 81})
    assert long.status_code == 422 and "it has 81" in long.json()["detail"]
    assert (await client.get(f"{CHAT}/title")).json()["title"] == "a" * 80
    monkeypatch.setattr(routes_api, "report_job", lambda *a, **k: "github_issue:o/r#1")
    work = await client.put(f"{CHAT}/work-title", json={"title": "c" * MAX_TITLE})
    assert work.json()["title"] == "c" * MAX_TITLE
    long = await client.put(f"{CHAT}/work-title", json={"title": "d" * (MAX_TITLE + 1)})
    assert long.status_code == 422


@pytest.fixture
def scanned(monkeypatch):
    """A mark is taken only for a chat the deck has read; stand in for that read."""
    leg = (None, SimpleNamespace(key=KEY), None)
    monkeypatch.setattr(routes_api, "resolve_current_leg", lambda request, key: leg)


# --- A7: "saved" only when it is ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "table", "old", "new"),
    [
        ("issues", "session_issues", {"issues": ["o/r#1"]}, {"issues": ["o/r#2"]}),
        (
            "pull-requests",
            "session_pull_requests",
            {"pull_requests": ["o/r#1"]},
            {"pull_requests": ["o/r#2"]},
        ),
        ("title", "generated_titles", {"title": "Old"}, {"title": "New"}),
        ("attention", "session_attention_reports", {"state": "waiting"}, {"state": "finished"}),
    ],
)
async def test_a_refused_write_answers_not_saved_and_changes_nothing(
    app, client, scanned, path, table, old, new
):
    db = app.state.app_state.db
    url = f"{CHAT}/{path}"
    assert (await client.put(url, json=old)).status_code == 200
    before = (await client.get(url)).json()
    rows = db._conn.execute(f"SELECT * FROM {table}").fetchall()
    # The delete before it goes through, so a half-done save would lose the old row.
    db._conn.execute(
        f"CREATE TRIGGER full BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    db._conn.commit()
    failed = await client.put(url, json=new)
    assert failed.status_code == 503 and failed.json()["detail"].startswith("not saved")
    assert (await client.get(url)).json() == before
    assert db._conn.execute(f"SELECT * FROM {table}").fetchall() == rows
    db._conn.execute("DROP TRIGGER full")
    db._conn.commit()
    again = await client.put(url, json=new)
    assert again.status_code == 200 and again.json() != before
    assert db._conn.execute(f"SELECT * FROM {table}").fetchall() != rows


async def test_a_mark_that_cannot_be_cleared_raises_only_for_the_agent(app, client, scanned):
    """The same clear follows a person's sent message, where an error would invite a resend."""
    state = app.state.app_state
    for method in ("title", "attention"):
        await client.put(
            f"{CHAT}/{method}", json={"title": "T"} if method == "title" else {"state": "waiting"}
        )
    for table in ("generated_titles", "session_attention_reports"):
        state.db._conn.execute(
            f"CREATE TRIGGER keep_{table} BEFORE DELETE ON {table}"
            " BEGIN SELECT RAISE(ABORT, 'locked'); END"
        )
    state.db._conn.commit()
    assert (await client.delete(f"{CHAT}/title")).status_code == 503
    assert (await client.delete(f"{CHAT}/attention")).status_code == 503
    assert (await client.get(f"{CHAT}/attention")).json()["state"] == "waiting"
    assert state.clear_attention_report(KEY) is True
    # The lock is free again after a failed save, and ordinary writes are not in it.
    assert state.db._write("DELETE FROM no_such_table") is False
    with pytest.raises(sqlite3.Error), state.db.saving():
        state.db._write("DELETE FROM no_such_table")


# --- A8 to A11: a wait for a merge looks first ----------------------------------------------------


class GitHub:
    """GitHub's answer for the pull request, with what happens while it is read."""

    def __init__(self, app, tmp_path):
        self.service = app.state.wake_on
        self.root = tmp_path / "github-webhooks"
        self.answer: object = {"state": "open"}
        self.meanwhile = lambda: None
        self.sent: list[str] = []
        self.service._live_read = lambda request: read_live(request, self.fetch)
        self.service._message_exists = lambda message_id: False
        self.service._schedule = self.schedule

    def schedule(self, message):
        self.sent.append(message.text)
        return message

    async def fetch(self, path):
        assert path == "repos/eerovil/agentdeck/pulls/12"
        self.meanwhile()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def merge(self):
        """GitHub merges it now: its event is stored and read by the wait's own consumer."""
        from agentdeck.github_webhook_log import WebhookLog

        self.answer = MERGED
        body = {
            "action": "closed",
            "number": 12,
            "pull_request": MERGED,
            "repository": {
                "full_name": "eerovil/agentdeck",
                "name": "agentdeck",
                "owner": {"login": "eerovil"},
            },
        }
        WebhookLog(self.root).append(
            body=json.dumps(body).encode(),
            headers={"X-GitHub-Delivery": "m1", "X-GitHub-Event": "pull_request"},
        )
        self.deliver()

    def deliver(self):
        tailer = WebhookTailer(self.root, consumer="wake-on")
        self.service.apply(list(tailer.deliveries()))


MERGED = {"number": 12, "state": "closed", "merged": True, "merge_commit_sha": "a" * 40}


@pytest.fixture
def github(app, tmp_path):
    return GitHub(app, tmp_path)


async def wait_for_merge(client, github) -> dict:
    """Register the wait, and let the deck's own look at GitHub end."""
    reply = (await client.post(f"{CHAT}/wake-on", json={"pull_request": PULL})).json()
    assert reply["registered"]["id"]
    for task in list(github.service._side_tasks):
        await task
    return (await client.get(f"{CHAT}/wake-on")).json()["waits"]


async def test_a_merge_before_the_wait_wakes_the_chat_once(client, github):
    github.answer = MERGED
    assert await wait_for_merge(client, github) == []
    github.merge()  # its event arrives late
    github.service.expire_due()
    assert len(github.sent) == 1 and "was merged" in github.sent[0]
    assert "had already happened" in github.sent[0] and "timed out" not in github.sent[0]


async def test_a_merge_event_during_the_look_wakes_the_chat_once(client, github):
    github.meanwhile = github.merge
    assert await wait_for_merge(client, github) == []
    assert len(github.sent) == 1 and "was merged" in github.sent[0]


async def test_a_wait_cancelled_during_the_look_wakes_nobody(client, github):
    github.answer = MERGED
    registry = github.service.registry
    github.meanwhile = lambda: registry.remove([wait.id for wait in registry.all()])
    assert await wait_for_merge(client, github) == []
    assert github.sent == []


@pytest.mark.parametrize("owed_by", ["event", "look"])
async def test_a_wake_the_store_refused_is_owed_and_sent_once(client, github, owed_by):
    github.service._schedule = lambda message: None
    if owed_by == "event":
        github.meanwhile = github.merge
    else:
        github.answer = MERGED
    assert len(await wait_for_merge(client, github)) == 1
    github.service._schedule = github.schedule
    clock = github.service._clock
    github.service._clock = lambda: clock() + 60
    github.service.expire_due()
    github.service.expire_due()
    assert len(github.sent) == 1 and "was merged" in github.sent[0]


@pytest.mark.parametrize("answer", [{"state": "open"}, RuntimeError("gh api exited 1")])
async def test_an_open_or_unread_pull_request_keeps_the_wait(client, github, answer):
    github.answer = answer
    assert len(await wait_for_merge(client, github)) == 1
    assert github.sent == []
    github.merge()
    github.deliver()
    assert len(github.sent) == 1


async def test_a_pull_request_closed_unmerged_is_said_so(client, github):
    github.answer = {**MERGED, "merged": False, "merge_commit_sha": None}
    assert await wait_for_merge(client, github) == []
    assert len(github.sent) == 1 and "closed without merging" in github.sent[0]
    assert "timed out" not in github.sent[0]
