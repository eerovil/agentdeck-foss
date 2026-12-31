"""A request to the runner is made once, whatever became of it (#2662, #4303).

The answer says whether it may have arrived; the "Not sent" row and its button are the
core's (``test_core_page``).
"""

import json
from pathlib import Path

import httpx
import pytest
from worker_harness import SeenClaude, SeenCodex

from agentdeck.action_context import client_action_context
from agentdeck.app import create_app
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, InjectConfig
from agentdeck.models import (
    Account,
    Capability,
    Session,
    SessionStatus,
)
from agentdeck.providers.delivery import DeliveryReceipts

KEY = "claude_code:test:sid"


# --- the client asks once ------------------------------------------------------


def _account(tmp_path: Path, provider="claude_code") -> Account:
    return Account(f"{provider}:main", provider, "main", tmp_path)


@pytest.mark.parametrize("kind", [SeenClaude, SeenCodex])
@pytest.mark.parametrize(
    ("outcome", "uncertain", "unreachable"),
    [
        # It never connected, so nothing was written (#4303).
        (httpx.ConnectError("No such file or directory"), False, True),
        # Any of these may mean that the runner has the request.
        (httpx.RemoteProtocolError("Server disconnected"), True, True),
        (httpx.ReadTimeout("still running"), True, False),
        (httpx.Response(500, text="boom"), True, False),
    ],
)
async def test_a_failed_request_is_never_made_twice(
    tmp_path, kind, outcome, uncertain, unreachable
):
    asked: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    client = kind(_account(tmp_path), transport=httpx.MockTransport(handler))
    with client_action_context("act-9"):
        result = await client._post("interrupt", {"key": "key-1"})

    assert not result.accepted
    assert (result.write_uncertain, result.runtime_unreachable) == (uncertain, unreachable)
    assert [body["client_action_id"] for body in asked] == ["act-9"]
    await client.stop()


def test_idle_connections_are_dropped_before_the_runtime_closes_them(tmp_path):
    client = SeenClaude(_account(tmp_path), transport=None)
    pool = client._http._transport._pool
    # uvicorn's default keep-alive is 5 seconds; the pool must give up first.
    assert pool._keepalive_expiry == 2.0


def test_a_resent_id_whose_write_began_is_never_written_again():
    """A started write replays as uncertain."""
    store: dict = {}
    receipts = DeliveryReceipts(store)
    receipts.prepare("act-1", "fp", session_id="sid")
    receipts.begin_write("act-1", "fp", session_id="sid")

    replay = receipts.lookup("act-1", "fp", live_session_id="sid")

    assert replay is not None
    assert replay.action == "uncertain"
    assert replay.accepted is True


# --- the chat page ---------------------------------------------------------------


def _app(tmp_path):
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "history.db")),
        inject=InjectConfig(enabled=True, max_message_chars=200),
        accounts=[
            AccountConfig(provider="claude_code", label="test", config_dir=str(tmp_path / "claude"))
        ],
    )
    app = create_app(config)
    app.state.app_state.update_session(
        Session(
            KEY,
            "claude_code:test",
            "sid",
            SessionStatus.IDLE,
            cwd=tmp_path,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
        )
    )
    return app
