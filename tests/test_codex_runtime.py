from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from public_copy import shipped

import agentdeck.__main__ as entry
from agentdeck.action_context import client_action_context
from agentdeck.config import (
    AccountConfig,
    AppConfig,
    HistoryConfig,
    KeyedWorkersConfig,
    RestartNudgeConfig,
)
from agentdeck.db import Db
from agentdeck.local_bin import ensure_local_bin_on_path
from agentdeck.models import (
    SNAPSHOT_CONTEXT_MANAGEMENT_V1,
    Account,
    InjectResult,
    PendingInteraction,
)
from agentdeck.providers.codex.runtime_client import CodexRuntimeClient
from agentdeck.providers.delivery import SessionDeliveryFence
from agentdeck.providers.usage import shared_cache_dir
from agentdeck.restart_nudge import RestartNudgeRegistry
from agentdeck.runtime import (
    CodexRuntime,
    StartRequest,
    create_runtime_app,
)


def _account(tmp_path: Path) -> Account:
    return Account("codex:local", "codex", "local", tmp_path)


async def test_runtime_client_reconnects_to_shared_backend_state(tmp_path):
    state = {
        "thread-1": {
            "active_turn": "turn-1",
            "status": "active",
            "interaction": {
                "id": "question-1",
                "kind": "question",
                "thread_id": "thread-1",
                "turn_id": "turn-1",
                "title": "Codex needs your answer",
                "message": None,
                "questions": [
                    {
                        "id": "database",
                        "header": "Database",
                        "prompt": "Which database?",
                        "options": [
                            {"label": "SQLite", "description": "Local", "value": None}
                        ],
                        "allow_other": False,
                        "secret": False,
                    }
                ],
                "command": None,
                "cwd": None,
                "url": None,
                "decisions": [],
            },
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/healthz":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/accounts/local/state":
            return httpx.Response(200, json={"threads": state})
        raise AssertionError(request.url.path)

    transport = httpx.MockTransport(handler)
    first = CodexRuntimeClient(_account(tmp_path), transport=transport)
    await first.start()
    assert first.owns("thread-1")
    assert first.active_turn("thread-1") == "turn-1"
    assert first.interaction("thread-1").questions[0].prompt == "Which database?"
    await first.stop()

    # A fresh web-side client sees the state that stayed in the runtime.
    second = CodexRuntimeClient(_account(tmp_path), transport=transport)
    await second.start()
    assert second.active_turn("thread-1") == "turn-1"
    assert second.interaction("thread-1").id == "question-1"
    await second.stop()


# --- not re-decoding a state snapshot already ingested (#1362) ---

async def test_an_unchanged_runtime_state_snapshot_is_not_decoded_again(tmp_path):
    # The provider re-reads this once a second per account and it is
    # byte-identical whenever no thread moved. Decoding it to derive an empty
    # changed-set is the waste, so the bytes are compared before the parse.
    body = json.dumps({"threads": {"thread-1": {"status": "running"}}})
    served = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal served
        served += 1
        return httpx.Response(
            200, content=body, headers={"content-type": "application/json"}
        )

    client = CodexRuntimeClient(_account(tmp_path), transport=httpx.MockTransport(handler))
    assert await client.refresh() == {"thread-1"}
    assert await client.refresh() == set()
    assert served == 2
    assert client.thread_status("thread-1") == "running"

    # A body that actually moved is still ingested and still reported.
    body = json.dumps({"threads": {"thread-1": {"status": "idle"}}})
    assert await client.refresh() == {"thread-1"}
    assert client.thread_status("thread-1") == "idle"


async def test_cancelled_runtime_request_closes_web_side_socket(tmp_path):
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/accounts/local/queue":
            started.set()
            await asyncio.Future()
        raise AssertionError(request.url.path)

    client = CodexRuntimeClient(_account(tmp_path), transport=httpx.MockTransport(handler))
    task = asyncio.create_task(client.queue_turn("thread-1", "Queued work"))
    await started.wait()

    task.cancel()
    result = await asyncio.gather(task, return_exceptions=True)

    assert isinstance(result[0], asyncio.CancelledError)
    assert client._http.is_closed


async def test_runtime_activity_reports_codex_and_claude_active_turns():
    app = create_runtime_app(AppConfig())
    codex = MagicMock()
    codex.owned_threads.return_value = {"busy", "idle"}
    codex.active_turn.side_effect = lambda thread_id: "turn-1" if thread_id == "busy" else None
    codex.blocking_interaction.return_value = None
    codex.turns_a_restart_would_cut.return_value = 1
    app.state.runtime.clients["local"] = codex
    claude = MagicMock()
    claude.snapshot.return_value = {
        "workers": {
            "issue-1": {
                "session_id": "busy",
                "turn_active": True,
                "effective_activity": True,
            },
            "issue-2": {
                "session_id": "background",
                "turn_active": False,
                "effective_activity": True,
            },
            "issue-3": {
                "session_id": "idle",
                "turn_active": False,
                "effective_activity": False,
            },
        }
    }
    # One of the two is held and outlives a restart (#3248); the Codex turn has no
    # persistent backend, so it would be cut.
    claude.turns_a_restart_would_cut.return_value = 1
    app.state.claude_workers.hosts["main"] = claude

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.get("/activity")

    assert response.json() == {
        "active": True,
        "cut_by_restart": 2,
        "active_turns": {"codex": 1, "claude": 2},
        "active_sessions": [
            "claude_code:main:background",
            "claude_code:main:busy",
            "codex:local:busy",
        ],
        "live_worker_processes": 0,
        "unfinished_jobs": 0,
    }


async def test_runtime_activity_excludes_a_codex_turn_parked_on_interaction(tmp_path):
    app = create_runtime_app(
        AppConfig(
            restart_nudge=RestartNudgeConfig(file=str(tmp_path / "restart-nudge.json"))
        )
    )
    codex = MagicMock()
    codex.owned_threads.return_value = {"parked"}
    codex.active_turn.return_value = "turn-1"
    codex.turns_a_restart_would_cut.return_value = 0
    codex.interaction.return_value = PendingInteraction(
        id="interaction-1",
        kind="mcp_form",
        thread_id="parked",
        turn_id="turn-1",
        title="Input requested by an app",
    )
    app.state.runtime.clients["local"] = codex

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.get("/activity")

    assert response.json() == {
        "active": False,
        "cut_by_restart": 0,
        "active_turns": {"codex": 0, "claude": 0},
        "active_sessions": [],
        "live_worker_processes": 0,
        "unfinished_jobs": 0,
    }


async def test_runtime_reports_an_active_codex_thread_without_registering_it(tmp_path):
    """Nothing is registered ahead of a restart any more (#1547) — /activity only reports."""
    config = AppConfig(
        restart_nudge=RestartNudgeConfig(file=str(tmp_path / "restart-nudge.json"))
    )
    app = create_runtime_app(config)
    codex = MagicMock()
    codex.owned_threads.return_value = {"busy"}
    codex.active_turn.return_value = "turn-1"
    codex.blocking_interaction.return_value = None
    app.state.runtime.clients["local"] = codex

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.get("/activity")

    assert response.json()["active_sessions"] == ["codex:local:busy"]
    registry = RestartNudgeRegistry(config.restart_nudge.path, ttl_s=config.restart_nudge.ttl_s)
    assert registry.entries() == []


async def test_runtime_refuses_to_skip_an_active_claude_worker_without_a_session_id(
    tmp_path,
):
    config = AppConfig(
        restart_nudge=RestartNudgeConfig(file=str(tmp_path / "restart-nudge.json"))
    )
    app = create_runtime_app(config)
    claude = MagicMock()
    claude.snapshot.return_value = {
        "workers": {"issue-1509": {"effective_activity": True, "session_id": None}}
    }
    app.state.claude_workers.hosts["main"] = claude

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://runtime",
    ) as client:
        response = await client.get("/activity")

    assert response.status_code == 500
    registry = RestartNudgeRegistry(config.restart_nudge.path, ttl_s=config.restart_nudge.ttl_s)
    assert registry.entries() == []


async def test_provider_neutral_worker_route_dispatches_to_codex(tmp_path):
    app = create_runtime_app(
        AppConfig(
            accounts=[AccountConfig(provider="codex", label="codex", config_dir=str(tmp_path))]
        )
    )
    host = MagicMock()
    from agentdeck.providers.claude_code.delivery import DeliverResult

    host.deliver = AsyncMock(return_value=DeliverResult(True, "spawned", session_id="thread-1"))
    app.state.codex_workers.hosts["codex"] = host

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/workers/accounts/codex/codex/deliver",
            json={
                "key": "owner/repo#12",
                "message": "go",
                "cwd": "/work",
                "delivery_id": "poller:d1",
                "delegated": True,
                "require_idle": True,
                "context_maintenance": True,
                "expected_session_id": "thread-1",
            },
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "thread-1"
    host.deliver.assert_awaited_once()
    assert host.deliver.await_args.kwargs["context_maintenance"] is True
    assert host.deliver.await_args.kwargs["expected_session_id"] == "thread-1"


async def test_new_thread_route_passes_the_session_role_to_codex(tmp_path):
    app = create_runtime_app(
        AppConfig(
            accounts=[
                AccountConfig(provider="codex", label="codex", config_dir=str(tmp_path))
            ]
        )
    )
    client = MagicMock()
    client.start_thread = AsyncMock(return_value=InjectResult(True, session_id="thread-1"))
    app.state.runtime.clients["codex"] = client
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as http_client:
        response = await http_client.post(
            "/accounts/codex/start",
            json={
                "cwd": str(tmp_path),
                "message": "Work on the issue",
                "delegated": False,
                "role": "work",
            },
        )
    assert response.status_code == 200
    assert client.start_thread.await_args.kwargs["role"] == "work"


def test_no_session_addressed_idle_route_is_left(tmp_path):
    """The idle-only ``revive-session`` route and its ``session-version`` probe served the
    poller's kanban workers alone, and no client calls either any more (#3741): a follow-up to
    an owned worker goes to its keyed ``/deliver``, whose own idle fence context delivery uses."""
    app = create_runtime_app(
        AppConfig(
            accounts=[AccountConfig(provider="codex", label="codex", config_dir=str(tmp_path))]
        )
    )
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/workers/accounts/{provider}/{label}/deliver" in paths
    assert not any(path.endswith(("/revive-session", "/session-version")) for path in paths)


async def test_client_reopens_after_cancellation_close(tmp_path):
    # A cancelled turn closes the shared client (see the test above). A still-running
    # web process must reopen it on the next call; otherwise refresh() dies silently
    # and the cached runtime state freezes, pinning finished sessions as "working".
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/accounts/local/queue":
            started.set()
            await asyncio.Future()
        if request.url.path == "/accounts/local/state":
            return httpx.Response(200, json={"threads": {"thread-1": {}}})
        raise AssertionError(request.url.path)

    client = CodexRuntimeClient(_account(tmp_path), transport=httpx.MockTransport(handler))
    task = asyncio.create_task(client.queue_turn("thread-1", "Queued work"))
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert client._http.is_closed

    # refresh() must transparently rebuild the closed client and resync state.
    await client.refresh()
    assert not client._http.is_closed
    assert client.owns("thread-1")
    await client.stop()


async def test_runtime_client_negotiates_keyed_context_capability(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/accounts/local/state"
        return httpx.Response(
            200,
            json={
                "threads": {"thread-1": {}},
                "workers": {"issue-1": {"session_id": "thread-1"}},
                "snapshot_capabilities": [SNAPSHOT_CONTEXT_MANAGEMENT_V1],
            },
        )

    client = CodexRuntimeClient(
        _account(tmp_path), transport=httpx.MockTransport(handler)
    )
    await client.refresh()

    assert client.supports(SNAPSHOT_CONTEXT_MANAGEMENT_V1)
    assert client.worker_key("thread-1") == "issue-1"
    await client.stop()


async def test_runtime_client_sends_compact_action(tmp_path):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/accounts/local/compact":
            requests.append(request)
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/accounts/local/state":
            return httpx.Response(200, json={"threads": {"thread-1": {}}})
        raise AssertionError(request.url.path)

    client = CodexRuntimeClient(
        _account(tmp_path), transport=httpx.MockTransport(handler)
    )
    result = await client.compact("thread-1")

    assert result.accepted
    assert json.loads(requests[0].content) == {"thread_id": "thread-1"}
    await client.stop()


async def test_runtime_client_forwards_browser_action_id(tmp_path):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/accounts/local/queue":
            requests.append(request)
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/accounts/local/state":
            return httpx.Response(200, json={"threads": {"thread-1": {}}})
        raise AssertionError(request.url.path)

    client = CodexRuntimeClient(
        _account(tmp_path), transport=httpx.MockTransport(handler)
    )
    with client_action_context("browser-action-123"):
        result = await client.queue_turn("thread-1", "Queued work", effort="high")

    assert result.accepted
    assert json.loads(requests[0].content) == {
        "thread_id": "thread-1",
        "message": "Queued work",
        "images": [],
        "effort": "high",
        "client_action_id": "browser-action-123",
    }
    await client.stop()


async def test_runtime_queue_forwards_effort_to_app_server(tmp_path):
    app = create_runtime_app(AppConfig())
    runtime_client = MagicMock()
    runtime_client.account = _account(tmp_path)
    runtime_client.queue_turn = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/queue",
            json={"thread_id": "thread-1", "message": "Next", "effort": "ultra"},
        )

    assert response.status_code == 200
    runtime_client.queue_turn.assert_awaited_once_with(
        "thread-1", "Next", images=[], effort="ultra"
    )


async def test_runtime_queue_replays_action_receipt_and_refuses_conflict(tmp_path, caplog):
    caplog.set_level("INFO", logger="agentdeck.runtime")
    app = create_runtime_app(
        AppConfig(keyed_workers={"state_dir": str(tmp_path / "workers")})
    )
    runtime_client = MagicMock()
    runtime_client.account = _account(tmp_path)
    runtime_client.queue_turn = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        payload = {
            "thread_id": "thread-1",
            "message": "Next",
            "effort": "ultra",
            "client_action_id": "browser-action-123",
        }
        first = await client.post("/accounts/local/queue", json=payload)
        receipt = await client.get(
            "/workers/accounts/codex/local/delivery-receipt",
            params={
                "key": "opaque",
                "delivery_id": payload["client_action_id"],
                "queue_thread": payload["thread_id"],
            },
        )
        assert receipt.json()["receipt"]["action"] == "queued"
        assert receipt.json()["queue_thread"] == "thread-1"
        replay = await client.post("/accounts/local/queue", json=payload)
        conflict = await client.post(
            "/accounts/local/queue",
            json={**payload, "message": "Different"},
        )
    # The deck's own client reads that receipt as proof, and names its process (#5625).
    deck = CodexRuntimeClient(_account(tmp_path), transport=httpx.ASGITransport(app=app))
    assert await deck.delivered("thread-1", "browser-action-123")
    assert not await deck.delivered("thread-1", "never-sent")
    await deck._http.post("/accounts/local/queue", json=payload)
    await deck.stop()
    sent = "queue of browser-action-123 to codex:local thread-1 from "
    lines = [line for line in caplog.messages if line.startswith(sent)]
    assert lines[0] == sent + "unknown sender"
    assert f"pid={os.getpid()} cwd=/" in lines[-1]

    assert first.json() == replay.json() == {
        "accepted": True,
        "action": "queued",
        "reason": None,
        "session_id": "thread-1",
    }
    assert conflict.json() == {
        "accepted": False,
        "action": "rejected",
        "reason": "delivery_id_conflict",
        "session_id": None,
    }
    runtime_client.queue_turn.assert_awaited_once_with(
        "thread-1", "Next", images=[], effort="ultra"
    )




async def test_runtime_session_delivery_replays_uncertain_without_resending(tmp_path):
    app = create_runtime_app(
        AppConfig(keyed_workers={"state_dir": str(tmp_path / "workers")})
    )
    runtime_client = MagicMock()
    runtime_client.account = _account(tmp_path)
    runtime_client.queue_turn = AsyncMock(side_effect=RuntimeError("transport vanished"))
    app.state.runtime.clients["local"] = runtime_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        payload = {
            "thread_id": "thread-1",
            "message": "Next",
            "client_action_id": "browser-action-123",
        }
        first = await client.post("/accounts/local/queue", json=payload)
        replay = await client.post("/accounts/local/queue", json=payload)
    deck = CodexRuntimeClient(_account(tmp_path), transport=httpx.ASGITransport(app=app))
    assert not await deck.delivered("thread-1", "browser-action-123")  # (#5625)
    await deck.stop()

    assert first.json() == replay.json() == {
        "accepted": True,
        "action": "uncertain",
        "reason": None,
        "session_id": "thread-1",
    }
    runtime_client.queue_turn.assert_awaited_once()


async def test_runtime_session_delivery_replays_uncertain_after_restart(tmp_path):
    config = AppConfig(keyed_workers={"state_dir": str(tmp_path / "workers")})
    first_app = create_runtime_app(config)
    first_runtime_client = MagicMock()
    first_runtime_client.account = _account(tmp_path)
    first_runtime_client.queue_turn = AsyncMock(
        side_effect=RuntimeError("transport vanished")
    )
    first_app.state.runtime.clients["local"] = first_runtime_client
    payload = {
        "thread_id": "thread-1",
        "message": "Next",
        "client_action_id": "browser-action-123",
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=first_app), base_url="http://runtime"
    ) as client:
        first = await client.post("/accounts/local/queue", json=payload)

    second_app = create_runtime_app(config)
    second_runtime_client = MagicMock()
    second_runtime_client.account = _account(tmp_path)
    second_runtime_client.queue_turn = AsyncMock(return_value=InjectResult(True))
    second_app.state.runtime.clients["local"] = second_runtime_client
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=second_app), base_url="http://runtime"
    ) as client:
        replay = await client.post("/accounts/local/queue", json=payload)

    assert first.json() == replay.json()
    first_runtime_client.queue_turn.assert_awaited_once()
    second_runtime_client.queue_turn.assert_not_awaited()


async def test_runtime_steer_uses_the_session_delivery_receipt_fence(tmp_path):
    app = create_runtime_app(
        AppConfig(keyed_workers={"state_dir": str(tmp_path / "workers")})
    )
    runtime_client = MagicMock()
    runtime_client.account = _account(tmp_path)
    runtime_client.steer = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        payload = {
            "thread_id": "thread-1",
            "message": "Correct course",
            "client_action_id": "browser-action-123",
        }
        first = await client.post("/accounts/local/steer", json=payload)
        replay = await client.post("/accounts/local/steer", json=payload)

    assert first.json() == replay.json() == {
        "accepted": True,
        "action": "steered",
        "reason": None,
        "session_id": "thread-1",
    }
    runtime_client.steer.assert_awaited_once_with(
        "thread-1", "Correct course", images=[]
    )


async def test_runtime_exposes_compact_endpoint():
    app = create_runtime_app(AppConfig())
    runtime_client = MagicMock()
    runtime_client.compact = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/compact", json={"thread_id": "thread-1"}
        )

    assert response.status_code == 200
    assert response.json() == {"accepted": True, "reason": None, "session_id": None}
    runtime_client.compact.assert_awaited_once_with("thread-1")


async def test_runtime_persists_permission_prompt_override(tmp_path):
    app = create_runtime_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "control.db")),
            accounts=[
                AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))
            ],
        )
    )
    runtime_client = MagicMock()
    runtime_client.current_approval_policy = AsyncMock(return_value="never")
    runtime_client.set_permission_prompts = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/permission-prompts",
            json={"thread_id": "thread-1", "enabled": True},
        )
        disabled = await client.post(
            "/accounts/local/permission-prompts",
            json={"thread_id": "thread-1", "enabled": False},
        )

    assert response.status_code == 200
    assert response.json()["accepted"] is True
    assert disabled.json()["accepted"] is True
    assert runtime_client.set_permission_prompts.await_args_list == [
        call("thread-1", True, previous_policy="never"),
        call("thread-1", False, previous_policy="never"),
    ]
    runtime_client.current_approval_policy.assert_awaited_once_with("thread-1")
    assert not app.state.runtime._budget_db.permission_prompts_allowed(
        "codex:local:thread-1"
    )
    assert (
        app.state.runtime._budget_db.permission_prompts_previous_policy(
            "codex:local:thread-1"
        )
        is None
    )


def _bypass_app(tmp_path, *, start_bypassed=False):
    app = create_runtime_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "control.db")),
            accounts=[
                AccountConfig(
                    provider="codex",
                    label="local",
                    config_dir=str(tmp_path),
                    start_bypassed=start_bypassed,
                )
            ],
        )
    )
    previous = {"approvalPolicy": "on-request", "sandboxPolicy": {"type": "readOnly"}}
    runtime_client = MagicMock()
    runtime_client.current_permission_settings = AsyncMock(return_value=previous)
    runtime_client.set_bypass_permissions = AsyncMock(return_value=InjectResult(True))
    runtime_client.set_permission_prompts = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client
    return app, runtime_client, previous


async def test_runtime_remembers_bypass_and_what_to_put_back(tmp_path):
    app, runtime_client, previous = _bypass_app(tmp_path)
    db = app.state.runtime._budget_db
    key = "codex:local:thread-1"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        async def switch(path, enabled):
            response = await client.post(
                f"/accounts/local/{path}", json={"thread_id": "thread-1", "enabled": enabled}
            )
            return response.json()

        assert (await switch("bypass-permissions", True))["accepted"] is True
        assert db.bypass_permissions_on(key)
        assert db.bypass_permissions_previous(key) == previous
        # Ticking it again must not save the bypass as the thing to put back.
        assert (await switch("bypass-permissions", True))["accepted"] is True
        # The other switch would move the approval policy out from under the bypass.
        refused = await switch("permission-prompts", True)
        assert refused["accepted"] is False
        assert "Bypass permissions" in refused["reason"]
        runtime_client.set_permission_prompts.assert_not_awaited()
        assert (await switch("bypass-permissions", False))["accepted"] is True

    assert runtime_client.set_bypass_permissions.await_args_list == [
        call("thread-1", True, previous_settings=previous),
        call("thread-1", False, previous_settings=previous),
    ]
    assert not db.bypass_permissions_on(key)

    # Two ticks at once: the later one must not save the bypass as what to put back.
    reads = iter([previous, {"approvalPolicy": "never", "sandboxPolicy": {"type": "x"}}])

    async def read_settings(_thread_id):
        settings = next(reads)
        await asyncio.sleep(0)
        return settings

    runtime_client.current_permission_settings = read_settings
    runtime = app.state.runtime
    both = await asyncio.gather(
        runtime.set_bypass_permissions("local", "thread-1", True),
        runtime.set_bypass_permissions("local", "thread-1", True),
    )
    assert [result.accepted for result in both] == [True, True]
    assert db.bypass_permissions_previous(key) == previous


@pytest.mark.parametrize("bypass_first", [False, True])
async def test_a_thread_s_two_permission_switches_take_turns(tmp_path, bypass_first):
    app, runtime_client, _previous = _bypass_app(tmp_path)
    runtime = app.state.runtime
    sent = []

    async def read_policy(_thread_id):
        await asyncio.sleep(0)
        return "never"

    async def record(name):
        await asyncio.sleep(0)
        sent.append(name)
        return InjectResult(True)

    runtime_client.current_approval_policy = read_policy
    runtime_client.set_permission_prompts = lambda *_a, **_k: record("prompts")
    runtime_client.set_bypass_permissions = lambda *_a, **_k: record("bypass")
    prompts = runtime.set_permission_prompts("local", "thread-1", True)
    bypass = runtime.set_bypass_permissions("local", "thread-1", True)

    results = await asyncio.gather(*((bypass, prompts) if bypass_first else (prompts, bypass)))

    # Whichever came first, Codex ends on the bypass the deck has saved.
    assert sent == (["bypass"] if bypass_first else ["prompts", "bypass"])
    assert [result.accepted for result in results] == [True, not bypass_first]
    assert runtime._budget_db.bypass_permissions_on("codex:local:thread-1")


async def test_runtime_undoes_bypass_it_could_not_save(tmp_path, monkeypatch):
    app, runtime_client, previous = _bypass_app(tmp_path)
    monkeypatch.setattr(
        app.state.runtime._budget_db, "set_bypass_permissions", lambda *_a: False
    )

    result = await app.state.runtime.set_bypass_permissions("local", "thread-1", True)

    assert not result.accepted
    assert runtime_client.set_bypass_permissions.await_args_list == [
        call("thread-1", True, previous_settings=previous),
        call("thread-1", False, previous_settings=previous),
    ]


@pytest.mark.parametrize(
    ("start_bypassed", "request_body", "expected"),
    [
        (True, {"delegated": False}, True),
        (False, {"delegated": False}, False),
        (True, {"delegated": True}, False),
        (True, {"delegated": False, "sandbox": "read-only"}, False),
        (True, {"delegated": False, "fork_thread_id": "a", "fork_turn_id": "b"}, False),
    ],
)
async def test_a_new_thread_keeps_its_role_and_starts_bypassed_only_when_set(
    tmp_path, start_bypassed, request_body, expected
):
    app, runtime_client, _previous = _bypass_app(tmp_path, start_bypassed=start_bypassed)

    async def start_thread(*_args, before_first_turn, **_kwargs):
        return await before_first_turn("thread-1")

    runtime_client.start_thread = start_thread
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/start",
            json={"cwd": str(tmp_path), "message": "go", "role": "work", **request_body},
        )

    assert response.json()["accepted"] is True
    db = app.state.runtime._budget_db
    assert db.session_role("codex:local:thread-1") == "work"
    assert db.bypass_permissions_on("codex:local:thread-1") is expected


@pytest.mark.parametrize(
    ("claude_flag", "codex_flag"), [(True, False), (False, True)]
)
def test_start_bypassed_reads_only_the_codex_account_of_a_shared_label(
    tmp_path, claude_flag, codex_flag
):
    # Labels are unique per provider, so a Claude account can be called the same.
    app = create_runtime_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "control.db")),
            accounts=[
                AccountConfig(
                    provider="claude_code",
                    label="local",
                    config_dir=str(tmp_path),
                    start_bypassed=claude_flag,
                ),
                AccountConfig(
                    provider="codex",
                    label="local",
                    config_dir=str(tmp_path),
                    start_bypassed=codex_flag,
                ),
            ],
        )
    )
    body = StartRequest(cwd=str(tmp_path), message="go", delegated=False)

    assert app.state.runtime.starts_bypassed("local", body) is codex_flag


async def test_runtime_reverts_permission_override_when_persistence_fails(
    tmp_path, monkeypatch
):
    app = create_runtime_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "control.db")),
            accounts=[
                AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))
            ],
        )
    )
    runtime_client = MagicMock()
    runtime_client.current_approval_policy = AsyncMock(return_value="never")
    runtime_client.set_permission_prompts = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client
    monkeypatch.setattr(
        app.state.runtime._budget_db,
        "set_permission_prompts",
        lambda *_args, **_kwargs: False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/permission-prompts",
            json={"thread_id": "thread-1", "enabled": True},
        )

    assert response.status_code == 200
    assert response.json() == {
        "accepted": False,
        "reason": "could not save permission prompt setting",
        "session_id": None,
    }
    assert runtime_client.set_permission_prompts.await_args_list == [
        call("thread-1", True, previous_policy="never"),
        call("thread-1", False, previous_policy="never"),
    ]


async def test_runtime_persistence_failure_restores_actual_prior_routing(
    tmp_path, monkeypatch
):
    app = create_runtime_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "control.db")),
            accounts=[
                AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))
            ],
        )
    )
    runtime_client = MagicMock()
    runtime_client.set_permission_prompts = AsyncMock(return_value=InjectResult(True))
    app.state.runtime.clients["local"] = runtime_client
    monkeypatch.setattr(
        app.state.runtime._budget_db,
        "set_permission_prompts",
        lambda *_args, **_kwargs: False,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/permission-prompts",
            json={"thread_id": "thread-1", "enabled": False},
        )

    assert response.json()["accepted"] is False
    assert runtime_client.set_permission_prompts.await_args_list == [
        call("thread-1", False, previous_policy=None),
        call("thread-1", False, previous_policy=None),
    ]


def test_runtime_snapshot_serializes_owned_turn_and_interaction(tmp_path):
    class FakeClient:
        def owned_threads(self):
            return frozenset({"thread-1"})

        def active_turn(self, thread_id):
            assert thread_id == "thread-1"
            return "turn-1"

        def thread_status(self, thread_id):
            return "active"

        def pending_ids(self, thread_id):
            return ["approval-1", "questions-1"]

        def interaction(self, thread_id):
            return PendingInteraction(
                id="approval-1",
                kind="command_approval",
                thread_id=thread_id,
                turn_id="turn-1",
                title="Approve command?",
                command="uv run pytest -q",
                decisions=("accept", "decline"),
            )

    runtime = CodexRuntime(
        AppConfig(
            accounts=[
                AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))
            ]
        ),
        Db(tmp_path / "agentdeck.db"),
    )
    runtime.clients = {"local": FakeClient()}

    snapshot = runtime.snapshot("local")

    assert snapshot["threads"]["thread-1"] == {
        "active_turn": "turn-1",
        "status": "active",
        "interaction": asdict(FakeClient().interaction("thread-1")),
        "pending_ids": ["approval-1", "questions-1"],
        "permission_prompts": False,
        "permission_prompts_available": True,
        "bypass_permissions": False,
        "bypass_permissions_available": True,
        "role": None,
    }


async def test_runtime_keeps_upload_copy_until_accepted_turn_finishes(tmp_path):
    runtime = CodexRuntime(AppConfig(), Db(tmp_path / "agentdeck.db"))
    release = asyncio.Event()

    class FakeClient:
        async def wait_for_thread(self, thread_id):
            assert thread_id == "thread-1"
            await release.wait()

    upload_root = tmp_path / "preserved-upload"
    upload_root.mkdir()
    (upload_root / "image.png").write_bytes(b"image")

    runtime.defer_upload_cleanup(FakeClient(), "thread-1", upload_root)
    await asyncio.sleep(0)
    assert upload_root.exists()

    release.set()
    for _ in range(10):
        await asyncio.sleep(0)
        if not upload_root.exists():
            break

    assert not upload_root.exists()
    await asyncio.sleep(0)  # let the task's discard callback run
    assert not runtime._cleanup_tasks


def test_systemd_services_keep_web_and_codex_in_separate_control_groups():
    root = Path(__file__).parents[1]
    web = (root / "systemd" / "agentdeck.service").read_text()
    web_socket = (root / "systemd" / "agentdeck.socket").read_text()
    runtime = (root / "systemd" / "agentdeck-codex.service").read_text()

    assert "Wants=agentdeck-codex.service" in web
    assert "agentdeck codex-runtime" not in web
    assert ".venv/bin/python -m agentdeck.web_supervisor" in web
    assert "Sockets=agentdeck.socket" in web
    assert "ExecReload=/bin/kill -HUP $MAINPID" in web
    assert "ListenStream=127.0.0.1:8756" in web_socket
    assert "PartOf=agentdeck.service" not in web_socket
    assert ".venv/bin/agentdeck codex-runtime" in runtime
    assert "uv run" not in web + runtime
    assert "PartOf=agentdeck.service" not in runtime


def test_a_runtime_that_fails_to_start_exits_non_zero(tmp_path, monkeypatch):
    # #3151: uvicorn's Server.run returns quietly after a failed startup, so the
    # runtime exited 0 and Restart=on-failure never brought it back.
    async def app(scope, receive, send):
        assert scope["type"] == "lifespan"
        await receive()
        await send({"type": "lifespan.startup.failed", "message": "no codex"})

    monkeypatch.setattr(entry, "initialize_error_reporting", lambda _name: None)
    monkeypatch.setattr(entry, "install_redaction_filter", lambda: None)
    monkeypatch.setattr("agentdeck.github_accounts.check_at_start", lambda _name: None)
    monkeypatch.setattr(entry, "runtime_socket_path", lambda: tmp_path / "rt.sock")
    monkeypatch.setattr(entry.os, "umask", lambda _mask: 0o022)
    monkeypatch.setattr(entry, "load_config", lambda _path: AppConfig())
    monkeypatch.setattr("agentdeck.runtime.create_runtime_app", lambda _config, _door: app)

    (tmp_path / "uploads/main/left").mkdir(parents=True)
    (tmp_path / "usage-main.json").touch()
    with pytest.raises(SystemExit) as exited:
        entry._codex_runtime([])
    assert exited.value.code == 3
    assert (tmp_path / "usage-main.json").exists()
    assert not (tmp_path / "uploads").exists()


def test_services_put_local_bin_on_a_bare_boot_path(tmp_path, monkeypatch):
    # #3151: the user manager boots without ~/.local/bin, where gh and codex live.
    # It goes first, and nothing the host already put on PATH is dropped.
    monkeypatch.setenv("HOME", str(tmp_path))
    local_bin = str(tmp_path / ".local" / "bin")
    environ = {"PATH": "/opt/gcloud/bin:/usr/bin"}
    ensure_local_bin_on_path(environ)
    assert environ["PATH"] == f"{local_bin}:/opt/gcloud/bin:/usr/bin"
    ensure_local_bin_on_path(environ)
    assert environ["PATH"].count(local_bin) == 1

    bare: dict[str, str] = {}
    ensure_local_bin_on_path(bare)
    assert bare["PATH"].startswith(f"{local_bin}:")
    assert "/usr/bin" in bare["PATH"].split(":")


@shipped("systemd/agentdeck-staging.service")
def test_staging_web_has_its_own_stable_listener_and_supervisor():
    root = Path(__file__).parents[1]
    web = (root / "systemd" / "agentdeck-staging.service").read_text()
    web_socket = (root / "systemd" / "agentdeck-staging.socket").read_text()

    assert "Sockets=agentdeck-staging.socket" in web
    assert ".venv/bin/python -m agentdeck.web_supervisor" in web
    assert "agentdeck-staging-web/worker.pid" in web
    assert "ListenStream=127.0.0.1:8757" in web_socket
    assert "PartOf=agentdeck-staging.service" not in web_socket
    setup = (root / "scripts" / "staging-setup.sh").read_text()
    checkout = (root / "scripts" / "staging-checkout.sh").read_text()
    assert "agentdeck-staging.socket" in setup
    assert "agentdeck-staging.socket" in checkout


def test_web_service_stays_responsive_under_worker_resource_pressure():
    root = Path(__file__).parents[1]
    web = (root / "systemd" / "agentdeck.service").read_text()
    runtime = (root / "systemd" / "agentdeck-codex.service").read_text()

    assert "CPUWeight=1000" in web
    assert "IOWeight=1000" in web
    assert "MemoryLow=2G" in web
    assert "CPUWeight=1000" not in runtime
    assert "IOWeight=1000" not in runtime
    assert "MemoryLow=2G" not in runtime


def test_unknown_account_404_names_the_labels_the_runtime_knows(tmp_path):
    # #788: renaming a label and restarting only one service split the
    # namespace, and the bare "unknown Codex account" 404 read as an outage.
    runtime = CodexRuntime(AppConfig(), Db(tmp_path / "agentdeck.db"))
    runtime.clients = {"cursor-a": MagicMock(), "cursor-b": MagicMock()}
    try:
        runtime.client("main")
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 404
        assert "'main'" in exc.detail
        assert "['cursor-a', 'cursor-b']" in exc.detail
        assert "restart both" in exc.detail
    else:
        raise AssertionError("expected a 404")


async def test_runtime_defaults_to_stdio_codex_backend(tmp_path, monkeypatch):
    # The service of its own is opt-in (#6670): the owner turns it on. By default the
    # runtime spins up each CodexAppServer as its own `--stdio` child.
    config = AppConfig(
        accounts=[
            AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))
        ]
    )
    assert config.keyed_workers.persistent_backend is False

    runtime = CodexRuntime(config, Db(tmp_path / "agentdeck.db"))
    assert runtime._persistent_backend is False

    captured: dict = {}

    calls: list[str] = []

    class FakeClient:
        def __init__(self, _account, **kwargs):
            captured["kwargs"] = kwargs

        async def start(self):
            calls.append("start")

        def resume_answers(self):
            calls.append("resume_answers")

        async def cancel_answers(self):
            calls.append("cancel_answers")

        async def stop(self):
            calls.append("stop")

    monkeypatch.setattr("agentdeck.runtime.CodexAppServer", FakeClient)
    await runtime.start()
    assert captured["kwargs"]["persistent_backend"] is False
    # Where a Codex refusal is made known (#6894): the folder every account pick reads.
    assert captured["kwargs"]["usage_cache_dir"] == shared_cache_dir(config.usage.shared_cache_dir)
    # Box answers a stopped runtime left unsent go again once the client runs (#5400),
    # through the runtime's own delivery fence, staged until the write may begin.
    assert calls == ["start", "resume_answers"]
    deliver = captured["kwargs"]["deliver_answer"]
    # The config's own state path outlives one test run; this fence is the test's own.
    runtime._session_deliveries = SessionDeliveryFence(tmp_path / "deliveries.json")
    writes = []

    async def send(arm):
        arm()
        writes.append("answer")
        return InjectResult(True)

    first = await deliver("thread-1", "answer", "question-answer:x", send)
    again = await deliver("thread-1", "answer", "question-answer:x", send)
    assert first.accepted and again.accepted and writes == ["answer"]
    await runtime.stop()
    assert calls[2:] == ["cancel_answers", "stop"]


def test_runtime_honors_opt_in_persistent_backend(tmp_path):
    # The knob still exists for when the proxy path is fixed: setting it in config
    # threads through to the runtime.
    config = AppConfig(
        accounts=[
            AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))
        ],
        keyed_workers=KeyedWorkersConfig(persistent_backend=True),
    )
    runtime = CodexRuntime(config, Db(tmp_path / "agentdeck.db"))
    assert runtime._persistent_backend is True


async def test_runtime_activity_counts_a_live_worker_process_no_turn_is_running_on():
    """The idle web watchdog must not stop a runtime holding a live worker process."""
    app = create_runtime_app(AppConfig())
    host = MagicMock()
    host.snapshot.return_value = {
        "workers": {
            "parked": {"live": True, "turn_active": False, "effective_activity": False},
            "gone": {"live": False, "turn_active": False, "effective_activity": False},
        }
    }
    app.state.claude_workers.all_hosts = lambda: {"main": host}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        payload = (await client.get("/activity")).json()

    assert payload["active"] is False
    assert payload["live_worker_processes"] == 1


async def test_runtime_unloads_idle_threads_past_a_failing_account(tmp_path, monkeypatch):
    runtime = CodexRuntime(AppConfig(), Db(tmp_path / "agentdeck.db"))
    swept = []

    class FakeClient:
        def __init__(self, key, fails):
            self.account = Account(key, "codex", key, tmp_path)
            self.fails = fails

        async def unload_idle(self):
            swept.append(self.account.key)
            if self.fails:
                raise RuntimeError("boom")
            return []

    sleeps = 0

    async def sleep(_seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    runtime.clients = {
        "bad": FakeClient("codex:bad", True),
        "ok": FakeClient("codex:ok", False),
    }
    monkeypatch.setattr("agentdeck.runtime.asyncio.sleep", sleep)

    try:
        await runtime._unload_idle_forever()
    except asyncio.CancelledError:
        pass

    assert swept == ["codex:bad", "codex:ok"]


async def test_a_web_only_start_is_locked_before_its_turn_and_takes_no_switch(tmp_path):
    """#4381: the row is written before the first turn; bypass and prompts are refused."""
    from agentdeck.providers.codex.web_only import WEB_ONLY_SWITCH_REFUSAL

    app, runtime_client, _previous = _bypass_app(tmp_path, start_bypassed=True)
    seen: dict = {}

    async def start_thread(*_args, before_first_turn, **kwargs):
        seen.update(kwargs)
        return await before_first_turn("thread-1")

    runtime_client.start_thread = start_thread
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        response = await client.post(
            "/accounts/local/start-web-only",
            json={"cwd": str(tmp_path), "message": "go", "delegated": True},
        )
        forked = await client.post(
            "/accounts/local/start-web-only",
            json={"cwd": str(tmp_path), "message": "go", "fork_thread_id": "a",
                  "fork_turn_id": "b"},
        )  # fmt: skip

    assert response.json()["accepted"] is True
    assert forked.json()["accepted"] is False
    assert seen["web_only"] is True
    runtime = app.state.runtime
    db = runtime._budget_db
    assert db.web_only("codex:local:thread-1") is True
    assert db.web_only("codex:local:thread-2") is False
    assert db.bypass_permissions_on("codex:local:thread-1") is False
    for refused in (
        await runtime.set_permission_prompts("local", "thread-1", True),
        await runtime.set_bypass_permissions("local", "thread-1", True),
    ):
        assert (refused.accepted, refused.reason) == (False, WEB_ONLY_SWITCH_REFUSAL)
    runtime_client.set_permission_prompts.assert_not_awaited()
    runtime_client.set_bypass_permissions.assert_not_awaited()


async def test_a_runtime_without_the_web_only_route_starts_nothing(tmp_path):
    """#4381: an older runtime answers 404 to the new route and no chat starts."""
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/accounts/local/start-web-only":
            return httpx.Response(404, json={"detail": "Not Found"})
        raise AssertionError(request.url.path)

    client = CodexRuntimeClient(_account(tmp_path), transport=httpx.MockTransport(handler))
    result = await client.start_thread(tmp_path, "go", delegated=True, web_only=True)

    assert not result.accepted
    assert paths == ["/accounts/local/start-web-only"]
    await client.stop()


async def test_mac_retry_reads_prepared_then_refused_under_the_same_session_lock(tmp_path):

    from agentdeck.providers.delivery import SessionDeliveryFence

    path = tmp_path / "receipt.json"
    fence = SessionDeliveryFence(path)
    entered, finish = asyncio.Event(), asyncio.Event()
    writes = []

    async def refuse():
        entered.set()
        await finish.wait()
        return InjectResult(False, "turn refused")

    async def send():
        writes.append("one")
        return InjectResult(True)

    def attempt(sender):
        return fence.deliver(
            "local",
            "thread-1",
            "result",
            images=[],
            operation="queue",
            delivery_id="mac-runner:run",
            send=sender,
        )

    identity = ("local", "thread-1", "mac-runner:run")
    first = asyncio.create_task(attempt(refuse))
    await asyncio.wait_for(entered.wait(), 0.3)
    assert fence.receipt(*identity) is not None
    finish.set()
    assert not (await first).accepted
    assert fence.receipt(*identity) is None
    await asyncio.gather(attempt(send), attempt(send))
    assert writes == ["one"]
    assert SessionDeliveryFence(path).receipt(*identity)["action"] == "queued"
    path.write_text("{")
    with pytest.raises(ValueError):
        SessionDeliveryFence(path).receipt(*identity)


@pytest.mark.parametrize("own_service", [True, False])
def test_the_core_programs_codex_connection_follows_the_settings(
    tmp_path, monkeypatch, own_service
):
    """#6894: a refusal seen there must reach every account pick, as the runtime's does.
    #6849: without a service of its own Codex is the runner's child, not left out."""
    from agentdeck.core import connect

    made = {}

    def chats(account, client, **kwargs):
        assert kwargs["own_service"] is own_service
        made[account.key] = client()

    monkeypatch.setattr(connect, "CodexChats", chats)
    config = AppConfig(
        accounts=[AccountConfig(provider="codex", label="local", config_dir=str(tmp_path))],
        keyed_workers={"persistent_backend": own_service, "state_dir": str(tmp_path / "state")},
        usage={"shared_cache_dir": str(tmp_path / "usage")},
    )
    connect.codex_hosts(config, SimpleNamespace(read=lambda *_: []))["codex:local"]()
    assert made["codex:local"]._usage_cache_dir == tmp_path / "usage"
    assert made["codex:local"]._persistent_backend is own_service
