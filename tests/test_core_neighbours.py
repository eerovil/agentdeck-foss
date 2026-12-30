"""What stays in today's program once the new core has the agents (#6694): it reaches a chat only
through the new core's door, and asks the new core who works where."""

# ruff: noqa: F811 -- a fixture is an argument by its own name
from __future__ import annotations

import asyncio
import importlib.util
import re
from pathlib import Path

import httpx
import pytest
from public_copy import shipped
from test_core import deck  # noqa: F401 -- ``deck`` is a fixture
from test_work_workspace_claims import WORK, CountingHost, checkout  # noqa: F401 -- a fixture

from agentdeck import work_workspace_claims as work_claims
from agentdeck.config import AppConfig
from agentdeck.core.ownership import without_agents
from agentdeck.core.records import NOT_SENT, READ, WAITING
from agentdeck.runtime import create_runtime_app
from agentdeck.runtime_socket import runner_socket_path, runtime_socket_path
from agentdeck.saving import Statement, Step

OWNED = re.compile(r"^RuntimeDirectory=(.+)$", re.M)
HOOK = Path(__file__).resolve().parents[1] / "scripts" / "claude_permission_hook.py"


@pytest.fixture
def today(deck, tmp_path):
    config = AppConfig.model_validate(
        {
            "keyed_workers": {"state_dir": str(tmp_path / "keyed")},
            "restart_nudge": {"file": str(tmp_path / "restart-nudge.json")},
            "history": {"db_path": str(tmp_path / "today.db")},
        }
    )
    return create_runtime_app(without_agents(config), deck.door)


def tell(today, session_key: str, send_id: str, text: str = "the job ended"):
    nudges = today.state.restart_nudges
    return asyncio.run(nudges.deliver_to_session(session_key, message=text, delivery_id=send_id))


def test_a_finished_jobs_notice_goes_through_the_door_once(deck, today):
    deck.chat()
    told = [tell(today, "claude_code:test:s-c1", "job-finished:1") for _ in range(2)]
    assert [answer.accepted for answer in told] == [True, True]
    assert deck.door.send_of("job-finished:1").state == WAITING
    deck.start()
    deck.becomes("job-finished:1", READ)
    assert deck.got("c1") == ["the job ended"]
    assert tell(today, "claude_code:test:s-c1", "job-finished:1").accepted
    assert deck.got("c1") == ["the job ended"]


def test_a_notice_that_cannot_go_says_why(deck, today):
    deck.chat()
    assert "no chat" in tell(today, "claude_code:test:elsewhere", "n1").reason
    assert tell(today, "claude_code:test:s-c1", "n2").accepted
    other = tell(today, "claude_code:test:s-c1", "n2", "other words")
    assert not other.accepted and "another message" in other.reason
    ended = "UPDATE core_sends SET state = 'not sent', reason = 'no' WHERE id = 'n2'"
    deck.door.saver.save(Step((Statement(ended, (), 1),)))
    assert deck.door.send_of("n2").state == NOT_SENT
    assert tell(today, "claude_code:test:s-c1", "n2").reason == "no"


@pytest.mark.parametrize(("working", "given_back"), [(0, True), (1, False), (None, False)])
def test_a_folder_is_given_back_only_when_the_new_core_knows_it_is_at_rest(
    deck, today, checkout, working, given_back
):
    """``None``: the runner is away, so nobody knows whether the chat works."""
    folder = checkout / ".worktrees" / "issue-7"
    today.state.work_workspaces.host = CountingHost()
    body = {
        "work_id": WORK, "run_id": "gen-1", "repository": "example/store",
        "purpose": "implementation", "checkout": str(checkout), "path": str(folder),
        "branch": "agent/issue-7", "base_ref": "master", "legacy_paths": [],
    }  # fmt: skip
    deck.chat()
    put = "UPDATE core_chats SET folder = ?, known = 1, working_since = ?"
    alive = "INSERT OR REPLACE INTO core_joined (account, alive_at) VALUES (?, ?)"
    at = 0.0 if working is None else 9e12
    deck.door.saver.save(
        Step(
            (
                Statement(put, (str(folder), 1.0 if working else None), 1),
                Statement(alive, ("claude_code:test", at), 1),
            )
        )
    )

    async def release() -> dict:
        transport = httpx.ASGITransport(app=today)
        async with httpx.AsyncClient(transport=transport, base_url="http://runtime") as client:
            await client.post(work_claims.ENSURE_PATH, json=body)
            asked = {"work_id": WORK, "paths": [str(folder)]}
            return (await client.post(work_claims.RELEASE_PATH, json=asked)).json()

    (claim,) = asyncio.run(release())["released"]
    assert claim["released"] is given_back
    assert folder.exists() is not given_back


def test_the_permission_hook_asks_the_program_that_has_the_chats(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("claude_permission_hook", HOOK)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    todays = tmp_path / "deck/codex-runtime.sock"
    monkeypatch.setenv("AGENTDECK_CODEX_SOCKET", str(todays))
    assert hook._asked_program() == str(todays)
    runner_socket_path().parent.mkdir()
    runner_socket_path().touch()
    assert hook._asked_program() == str(runner_socket_path())


@shipped("systemd/agentdeck-staging-codex.service")
def test_no_service_owns_the_folder_of_the_runners_socket(monkeypatch):
    """systemd removes a service's ``RuntimeDirectory`` whenever that service stops."""
    services = (HOOK.parents[1] / "systemd").glob("*.service")
    units = {path.name: path.read_text() for path in services}
    owned = {f"/run/{name}" for text in units.values() for name in OWNED.findall(text)}
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run")
    asked = {"live": None, "staging": "/run/agentdeck-staging/codex-runtime.sock"}
    assert f"=%t{asked['staging'][4:]}" in units["agentdeck-staging-codex.service"]
    found = set()
    for todays in asked.values():
        if todays is None:
            monkeypatch.delenv("AGENTDECK_CODEX_SOCKET", raising=False)
        else:
            monkeypatch.setenv("AGENTDECK_CODEX_SOCKET", todays)
        assert str(runtime_socket_path().parent) in owned, "the folder systemd removes"
        found.add(runner_socket_path())
        assert not owned & {str(folder) for folder in runner_socket_path().parents}
    assert len(found) == len(asked), "each deck has its own"
