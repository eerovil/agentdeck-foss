from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from public_copy import shipped
from worker_harness import SeenCodex

import agentdeck.__main__ as entry
from agentdeck.config import (
    AccountConfig,
    AppConfig,
)
from agentdeck.local_bin import ensure_local_bin_on_path
from agentdeck.models import (
    Account,
)


def _account(tmp_path: Path) -> Account:
    return Account("codex:local", "codex", "local", tmp_path)


async def test_a_new_client_reads_the_state_the_runner_kept(tmp_path):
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

    first = SeenCodex(_account(tmp_path), state)
    await first.refresh()
    assert first.owns("thread-1")
    assert first.active_turn("thread-1") == "turn-1"
    assert first.interaction("thread-1").questions[0].prompt == "Which database?"
    await first.stop()

    # A fresh web-side client sees the state that stayed in the runner.
    second = SeenCodex(_account(tmp_path), state)
    await second.refresh()
    assert second.active_turn("thread-1") == "turn-1"
    assert second.interaction("thread-1").id == "question-1"
    await second.stop()


async def test_cancelled_runtime_request_closes_web_side_socket(tmp_path):
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/codex/accounts/local/queue":
            started.set()
            await asyncio.Future()
        raise AssertionError(request.url.path)

    client = SeenCodex(_account(tmp_path), transport=httpx.MockTransport(handler))
    task = asyncio.create_task(client.queue_turn("thread-1", "Queued work"))
    await started.wait()

    task.cancel()
    result = await asyncio.gather(task, return_exceptions=True)

    assert isinstance(result[0], asyncio.CancelledError)
    assert client._http.is_closed


async def test_client_reopens_after_cancellation_close(tmp_path):
    # A cancelled turn closes the shared client (see the test above). A still-running
    # web process must reopen it on the next call, or no later message gets through.
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if not started.is_set():
            started.set()
            await asyncio.Future()
        return httpx.Response(200, json={"accepted": True})

    client = SeenCodex(_account(tmp_path), transport=httpx.MockTransport(handler))
    task = asyncio.create_task(client.queue_turn("thread-1", "Queued work"))
    await started.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert client._http.is_closed

    assert (await client.queue_turn("thread-1", "Next work")).accepted
    assert not client._http.is_closed
    await client.stop()


async def test_runtime_client_sends_compact_action(tmp_path):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/codex/accounts/local/compact":
            requests.append(request)
            return httpx.Response(200, json={"accepted": True})
        if request.url.path == "/codex/accounts/local/state":
            return httpx.Response(200, json={"threads": {"thread-1": {}}})
        raise AssertionError(request.url.path)

    client = SeenCodex(
        _account(tmp_path), transport=httpx.MockTransport(handler)
    )
    result = await client.compact("thread-1")

    assert result.accepted
    assert json.loads(requests[0].content) == {"thread_id": "thread-1"}
    await client.stop()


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
    monkeypatch.setattr("agentdeck.runtime.create_runtime_app", lambda _config: app)
    monkeypatch.setattr("agentdeck.core.ownership.ready", lambda _database: None)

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


async def test_a_runtime_without_the_web_only_route_starts_nothing(tmp_path):
    """#4381: an older runtime answers 404 to the new route and no chat starts."""
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/codex/accounts/local/start-web-only":
            return httpx.Response(404, json={"detail": "Not Found"})
        raise AssertionError(request.url.path)

    client = SeenCodex(_account(tmp_path), transport=httpx.MockTransport(handler))
    result = await client.start_thread(tmp_path, "go", delegated=True, web_only=True)

    assert not result.accepted
    assert paths == ["/codex/accounts/local/start-web-only"]
    await client.stop()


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
