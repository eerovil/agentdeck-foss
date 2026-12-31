"""ClaudeWorkerClient: what it asks of the runner, and how it reads what the runner saved."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
from worker_harness import SeenClaude

from agentdeck.action_context import client_action_context
from agentdeck.models import (
    SNAPSHOT_KEEP_WARM_V1,
    SNAPSHOT_VOICE_DENY_V1,
    Account,
)


def _account(tmp_path: Path) -> Account:
    return Account("claude_code:main", "claude_code", "main", tmp_path)


async def test_worker_client_reopens_after_cancellation_close(tmp_path):
    # A web deploy cancels an in-flight deliver; the base closes the socket so
    # uvicorn can shut down. A still-running web process must be able to open it again.
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deliver"):
            started.set()
            await asyncio.Future()  # hang until cancelled
        return httpx.Response(200, json={"accepted": True})

    client = SeenClaude(_account(tmp_path), transport=httpx.MockTransport(handler))
    task = asyncio.create_task(client.deliver("key-1", "hello"))
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert client._http.is_closed

    assert (await client.interrupt_key("key-1")).accepted, "the next call opens it again"
    assert not client._http.is_closed


async def test_a_keep_warm_ping_waits_for_a_runtime_that_can_refuse_it(tmp_path):
    """#4737, #4752: an older runtime would deliver the ping as a message, so it is never
    asked, and the ping names the session and the finished turn it was judged on."""
    capabilities: list[str] = []
    posts: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        posts.append({"path": request.url.path, **json.loads(request.content)})
        return httpx.Response(
            200, json={"accepted": False, "action": "rejected", "reason": "active_turn"}
        )

    workers = {
        "issue-1": {"session_id": "sid-1", "last_result_at": 12.5},
        "issue-2": {"session_id": "sid-new", "last_result_at": 0.0},
    }
    client = SeenClaude(
        _account(tmp_path), workers, can=capabilities, transport=httpx.MockTransport(handler)
    )
    await client.refresh()
    assert not (await client.keep_warm("sid-1", "ping", delivery_id="keep-warm:1")).accepted
    assert not (await client.keep_warm("sid-other", "ping", delivery_id="keep-warm:2")).accepted
    assert posts == []

    capabilities.append(SNAPSHOT_KEEP_WARM_V1)
    await client.refresh()
    assert not (await client.keep_warm("sid-new", "ping", delivery_id="keep-warm:3")).accepted
    assert posts == []  # a chat that finished no turn has no cache to keep
    refused = await client.keep_warm("sid-1", "ping", delivery_id="keep-warm:1")
    assert not refused.accepted and "active_turn" in (refused.reason or "")
    assert posts == [
        {
            "path": "/claude/accounts/main/keep-warm",
            "key": "issue-1",
            "message": "ping",
            "delivery_id": "keep-warm:1",
            "expected_session_id": "sid-1",
            "expected_last_result_at": 12.5,
        }
    ]


async def test_worker_client_forwards_client_action_id(tmp_path):
    seen: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deliver"):
            seen["payload"] = json.loads(request.content)
            return httpx.Response(200, json={"accepted": True, "session_id": "s-1"})
        raise AssertionError(request.url.path)

    client = SeenClaude(_account(tmp_path), transport=httpx.MockTransport(handler))
    with client_action_context("act-42"):
        result = await client.deliver("key-1", "hello", effort="high")

    assert result.accepted
    assert result.session_id == "s-1"
    assert seen["payload"]["client_action_id"] == "act-42"
    assert seen["payload"]["effort"] == "high"


async def test_worker_client_preserves_effective_background_activity(tmp_path):
    workers = {
                    "key-1": {
                        "session_id": "sid-1",
                        "live": True,
                        "turn_active": False,
                        "effective_activity": True,
                        # A question the turn has moved past is still open (#3451).
                        "open_questions": {"id": "questions-1", "kind": "question"},
                    },
                    # A rolling web/runtime restart may briefly pair this client
                    # with an older snapshot that has no effective field.
                    "key-2": {
                        "session_id": "sid-2",
                        "live": True,
                        "turn_active": True,
                        "pending_interaction": {"id": "req-2", "kind": "question"},
                    },
                    # A permission prompt the CLI is stuck on comes before the questions.
                    "key-3": {
                        "session_id": "sid-3",
                        "live": True,
                        "turn_active": True,
                        "pending_interaction": {"id": "g-3", "kind": "permission"},
                        "open_questions": {"id": "questions-3", "kind": "question"},
                    },
                }
    client = SeenClaude(_account(tmp_path), workers)
    await client.refresh()

    assert client.turn_active("sid-1") is False
    assert client.effective_activity("sid-1") is True
    assert client.effective_activity("sid-2") is True
    assert [client.pending_interaction(sid)["id"] for sid in ("sid-1", "sid-2", "sid-3")] == [
        "questions-1", "req-2", "g-3"
    ]
    assert [client.turn_held(sid) for sid in ("sid-1", "sid-2", "sid-3")] == [False, True, True]


async def test_worker_client_reads_the_provider_quota_reset_boundary(tmp_path):
    reset = datetime(2026, 10, 12, 17, 50, tzinfo=UTC)

    workers = {
                    "key-1": {
                        "session_id": "sid-1",
                        "last_result_limit_reset_at": reset.timestamp(),
                        "live": True,
                        "role": "work",
                    },
                    # Its memory cap killed this one, and the runtime says when (#5204).
                    "key-2": {
                        "session_id": "sid-2",
                        "live": False,
                        "exit_reason": "memory_cap",
                        "exit_at": reset.timestamp(),
                    },
                }
    client = SeenClaude(_account(tmp_path), workers)
    await client.refresh()

    assert client.automatic_retry_at("sid-1") == reset
    # The role reaches the normalized session, where the usage move reads it (#3362).
    from agentdeck.models import Session, SessionStatus
    from agentdeck.providers.claude_code.provider import ClaudeCodeProvider
    from agentdeck.state import AppState

    provider = ClaudeCodeProvider()
    provider._workers["claude_code:main"] = client
    session = Session(
        key="claude_code:main:sid-1",
        account_key="claude_code:main",
        session_id="sid-1",
        status=SessionStatus.IDLE,
    )
    killed = Session(
        key="claude_code:main:sid-2",
        account_key="claude_code:main",
        session_id="sid-2",
        status=SessionStatus.LIVE,  # it was running until the cap killed it
    )
    provider.sweep_liveness(_account(tmp_path), [session, killed], AppState())
    assert session.owned_role == "work"
    assert session.worker_exit_at is None
    assert (killed.worker_exit_reason, killed.worker_exit_at) == ("memory_cap", reset)


async def test_worker_client_omits_client_action_id_without_a_context(tmp_path):
    seen: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/deliver"):
            seen["payload"] = json.loads(request.content)
            return httpx.Response(200, json={"accepted": True})
        raise AssertionError(request.url.path)

    client = SeenClaude(_account(tmp_path), transport=httpx.MockTransport(handler))
    await client.deliver("key-1", "hello")
    assert "client_action_id" not in seen["payload"]


async def test_worker_client_reads_and_sets_bypass_permissions(tmp_path):
    posted: dict[str, object] = {}
    workers = {
        "issue-1": {
            "session_id": "sid-1",
            "bypass_permissions": True,
            "bypass_permissions_available": True,
        },
        # Nothing said: not offered, and never "already on".
        "issue-2": {"session_id": "sid-2"},
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/bypass-permissions"):
            posted.update(json.loads(request.content))
            return httpx.Response(200, json={"accepted": True})
        raise AssertionError(request.url.path)

    client = SeenClaude(_account(tmp_path), workers, transport=httpx.MockTransport(handler))
    await client.refresh()

    assert client.bypass_permissions_on("sid-1") is True
    assert client.bypass_permissions_available("sid-1") is True
    assert client.bypass_permissions_on("sid-2") is False
    assert client.bypass_permissions_available("sid-2") is False
    result = await client.set_bypass_permissions("sid-1", False)

    assert result.accepted
    # The runtime is addressed by worker key, not by the session id.
    assert posted["key"] == "issue-1"
    assert posted["enabled"] is False
    missing = await client.set_bypass_permissions("ghost", True)
    assert not missing.accepted


async def test_a_dead_worker_owing_an_answer_reads_as_cut_off(tmp_path):
    """#3008: a runtime restart killed a chat with its question open. Its record still owes
    an answer, which is a death the revival answers, not an ending the deck may judge."""
    workers = {
        # Killed mid-turn: an open turn, no process.
        "cut": {"session_id": "sid-cut", "live": False, "turn_open_at": 100.0,
                "last_delivery_at": 100.0},
        # Still running its turn: a live worker is never cut off.
        "live": {"session_id": "sid-live", "live": True, "turn_open_at": 100.0},
        # The turn ended with a result: nothing owed.
        "done": {"session_id": "sid-done", "live": False, "turn_open_at": 0.0,
                 "last_delivery_at": 100.0},
        # Stopped on purpose after the turn opened: a person's ending, not a death.
        "stopped": {"session_id": "sid-stopped", "live": False, "turn_open_at": 100.0,
                    "last_delivery_at": 100.0, "turn_closed_at": 150.0},
        # A message after that stop reopened the chat's claim.
        "reopened": {"session_id": "sid-reopened", "live": False, "turn_open_at": 200.0,
                     "last_delivery_at": 100.0, "turn_closed_at": 150.0},
        # An older runtime publishes no marker at all.
        "old": {"session_id": "sid-old", "live": False},
    }

    client = SeenClaude(_account(tmp_path), workers)
    await client.refresh()
    assert client.turn_cut_off("sid-cut")
    assert client.turn_cut_off("sid-reopened")
    # Revival's staleness window runs from the later of the two stamps.
    assert client.turn_cut_off_at("sid-cut") == 100.0
    assert client.turn_cut_off_at("sid-reopened") == 200.0
    assert client.turn_cut_off_at("sid-done") == 0.0
    for session_id in ("sid-live", "sid-done", "sid-stopped", "sid-old", "sid-unknown"):
        assert not client.turn_cut_off(session_id), session_id


async def test_live_questions_only_from_a_runtime_that_can_turn_one_down(tmp_path):
    """#4927: the question a turn is inside, by its live request id; none from a runtime
    without the ``voice`` decision, which would read it as an empty answer."""
    capabilities: list[str] = []
    question = {"id": "req-1", "kind": "question", "questions": []}
    gate = {"id": "req-2", "kind": "permission"}

    workers = {
                    "chat-1": {"session_id": "sid-1", "pending_interaction": question},
                    "chat-2": {"session_id": "sid-2", "pending_interaction": gate},
                    "chat-3": {"session_id": "sid-3"},
                }
    client = SeenClaude(_account(tmp_path), workers, can=capabilities)
    await client.refresh()
    assert client.live_questions() == {}
    capabilities.append(SNAPSHOT_VOICE_DENY_V1)
    await client.refresh()
    assert client.live_questions() == {"sid-1": "req-1"}
