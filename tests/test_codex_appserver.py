from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from agentdeck import github_identity
from agentdeck.models import (
    Account,
    InjectResult,
    PendingInteraction,
    question_parts,
    waits_on_person,
)
from agentdeck.providers.codex import (
    APPROVALS_REVIEWER_CONFIG_OVERRIDE,
    LOGIN_SHELL_CONFIG_OVERRIDE,
    WRITABLE_ROOTS_CONFIG_OVERRIDE,
    appserver,
)
from agentdeck.providers.codex.appserver import (
    STDOUT_LINE_LIMIT,
    STEERED_CLIENT_ID,
    THREAD_LIST_PAGE_SIZE,
    AppServerError,
    CodexAppServer,
    _PendingRequest,
    _turn_input,
)
from agentdeck.providers.codex.diagnostics import redact_diagnostic
from agentdeck.providers.delivery import DELIVERY_RETRY_HORIZON_S, SessionDeliveryFence
from agentdeck.providers.instructions import (
    agentdeck_session_instructions,
    relocation_notice,
    wrap_session_guide,
)
from agentdeck.providers.session_guide_markers import strip_session_guide

#: Only a guard against a hang: these waits take milliseconds, but a loaded full-suite
#: run once stalled one past a 1 s limit after its work had finished (#5488, #5490).
HANG_GUARD_S = 30


def _server(tmp_path: Path) -> CodexAppServer:
    return CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
    )


def test_turn_input_builds_text_and_local_images(tmp_path):
    images = [tmp_path / "one.png", tmp_path / "two.webp"]
    assert _turn_input("Inspect these", images) == [
        {"type": "text", "text": "Inspect these"},
        {"type": "localImage", "path": str(images[0])},
        {"type": "localImage", "path": str(images[1])},
    ]


@pytest.mark.parametrize(
    "credential",
    [
        "Bearer secret-token",
        "Basic dXNlcjpwYXNz",
        "Authorization: Basic dXNlcjpwYXNz",
        "ghp_abcdefghijklmnopqrstuvwxyz",
        "github_pat_abcdefghijklmnopqrstuvwxyz",
        "password=hunter2",
    ],
)
def test_diagnostics_redact_common_credentials(credential):
    assert credential not in redact_diagnostic(f"failure: {credential}")


async def test_app_server_enables_live_web_search(tmp_path, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.setenv("AGENTDECK_HEAVY_SHIM_DIR", str(tmp_path / "heavy-shim"))
    monkeypatch.setattr(
        "agentdeck.providers.codex.appserver.gh_shim.real_gh",
        lambda _environment: "/usr/bin/gh",
    )

    class IdleStdout:
        async def readline(self):
            await asyncio.Future()

        async def read(self, _size):
            await asyncio.Future()

    class Stdin:
        def close(self):
            pass

    class Process:
        def __init__(self):
            self.returncode = None
            self.stdin = Stdin()
            self.stdout = IdleStdout()
            self.stderr = IdleStdout()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    spawned = {}

    async def factory(*args, **kwargs):
        spawned["args"] = args
        spawned["kwargs"] = kwargs
        return Process()

    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        process_factory=factory,
        persistent_backend=False,
        artifact_root=tmp_path / "artifacts",
    )
    server._request = AsyncMock(return_value={})
    server._notify = AsyncMock()
    server._recover_owned = AsyncMock()

    await server.start()
    assert spawned["args"] == (
        "codex",
        "app-server",
        "--config",
        'web_search="live"',
        "--config",
        "sandbox_workspace_write.network_access=true",
        "--config",
        WRITABLE_ROOTS_CONFIG_OVERRIDE,
        "--config",
        APPROVALS_REVIEWER_CONFIG_OVERRIDE,
        "--config",
        LOGIN_SHELL_CONFIG_OVERRIDE,
        "--stdio",
    )
    assert spawned["kwargs"]["env"]["CODEX_HOME"] == str(tmp_path)
    assert spawned["kwargs"]["env"]["AGENTDECK_GH_CONSUMER"] == "codex:test"
    # Codex has no PreToolUse hook, so the heavy-command queue reaches its
    # workers only because this directory shadows `pytest` and friends (#1346).
    path = spawned["kwargs"]["env"]["PATH"].split(os.pathsep)
    assert str(tmp_path / "heavy-shim") in path
    assert str(tmp_path / "timeout-shim") in path
    pythonpath = spawned["kwargs"]["env"]["PYTHONPATH"].split(os.pathsep)
    assert str(tmp_path / "heavy-shim" / "python") in pythonpath
    git_env = spawned["kwargs"]["env"]
    # Every GitHub transport goes through AgentDeck's helper, never the host login (#2289).
    assert [
        (git_env[f"GIT_CONFIG_KEY_{i}"], git_env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(git_env["GIT_CONFIG_COUNT"]))
    ] == github_identity.git_config_entries()
    assert not any(
        "gh auth git-credential" in value for value in git_env.values()
    )
    assert spawned["kwargs"]["stderr"] == asyncio.subprocess.PIPE
    stderr_task = server._stderr_task
    assert stderr_task is not None and not stderr_task.done()
    # No base_url configured on this server → no self-discovery env leaks in.
    assert "AGENTDECK_URL" not in spawned["kwargs"]["env"]
    await server.stop()
    assert server._stderr_task is None
    assert stderr_task.done()


async def test_persistent_app_server_connects_through_a_replaceable_proxy(tmp_path):
    class IdleStream:
        async def readline(self):
            await asyncio.Future()

        async def read(self, _size):
            await asyncio.Future()

    class Stdin:
        def close(self):
            pass

    class Process:
        returncode = None
        stdin = Stdin()
        stdout = IdleStream()
        stderr = IdleStream()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    spawned = {}

    async def factory(*args, **_kwargs):
        spawned["args"] = args
        return Process()

    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        process_factory=factory,
    )
    socket = tmp_path / "persistent.sock"
    server._ensure_persistent_backend = AsyncMock(return_value=socket)
    server._request = AsyncMock(return_value={})
    server._notify = AsyncMock()
    server._recover_owned = AsyncMock()

    await server.start()

    assert spawned["args"] == (
        "codex",
        "app-server",
        "proxy",
        "--sock",
        str(socket),
    )
    server._ensure_persistent_backend.assert_awaited_once()
    await server.stop()


async def test_persistent_backend_runs_as_a_separate_redacted_user_service(
    tmp_path, monkeypatch
):
    (tmp_path / "config.toml").write_text(
        """
[mcp_servers.abacus]
url = "https://abacus.example/mcp/"
bearer_token_env_var = "ABACUS_MCP_TOKEN"
""".lstrip()
    )
    socket = tmp_path / "agentdeck-app-server-test" / "control.sock"
    socket.parent.mkdir()
    socket.touch()
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    monkeypatch.setattr(
        server,
        "_backend_identity",
        lambda: ("agentdeck-codex-app-server-test.service", socket),
    )
    monkeypatch.setattr(
        "agentdeck.providers.codex.appserver.shutil.which",
        lambda _command, *, path: "/opt/codex/bin/codex",
    )

    calls = []
    call_kwargs = []

    class Process:
        def __init__(self, returncode):
            self.returncode = returncode

        async def wait(self):
            return self.returncode

    async def create_subprocess_exec(*args, **kwargs):
        calls.append(args)
        call_kwargs.append(kwargs)
        return Process(1 if args[0] == "systemctl" else 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    env = {
        "AGENTDECK_GH_CONSUMER": "codex:test",
        "AGENTDECK_URL": "http://127.0.0.1:8420",
        "PATH": "/opt/codex/bin:/usr/bin",
        "PYTHONPATH": "/opt/agentdeck/heavy-shim/python",
        "TMPDIR": "/mnt/other-disk/tmp",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_0": "!gh auth git-credential",
        "ABACUS_MCP_TOKEN": "token-must-not-reach-command-line",
        "UNRELATED_SECRET": "not-forwarded",
    }

    assert await server._ensure_persistent_backend(env) == socket
    assert calls[0] == (
        "systemctl",
        "--user",
        "is-active",
        "--quiet",
        "agentdeck-codex-app-server-test.service",
    )
    command = calls[1]
    assert command[:3] == ("systemd-run", "--user", "--collect")
    assert "--property=Restart=on-failure" in command
    assert "--property=StandardOutput=null" in command
    assert "--property=StandardError=null" in command
    assert "--property=LimitNOFILE=65536" in command
    assert "--property=UnsetEnvironment=SSH_ASKPASS SUDO_ASKPASS GIT_ASKPASS" in command
    assert "--setenv=GIT_TERMINAL_PROMPT=0" in command
    assert "--setenv=SSH_ASKPASS_REQUIRE=never" in command
    assert "--property=RuntimeDirectory=agentdeck-app-server-test" in command
    assert "--setenv=CODEX_HOME=" + str(tmp_path) in command
    assert "--setenv=AGENTDECK_GH_CONSUMER=codex:test" in command
    assert "--setenv=PYTHONPATH=/opt/agentdeck/heavy-shim/python" in command
    assert "--setenv=TMPDIR=/mnt/other-disk/tmp" in command
    assert "--setenv=GIT_CONFIG_VALUE_0=!gh auth git-credential" in command
    assert "--setenv=ABACUS_MCP_TOKEN" in command
    assert not any("token-must-not-reach-command-line" in arg for arg in command)
    assert not any("UNRELATED_SECRET" in arg for arg in command)
    assert call_kwargs[1]["env"] is env
    assert command[-14:] == (
        "/opt/codex/bin/codex",
        "app-server",
        "--config",
        'web_search="live"',
        "--config",
        "sandbox_workspace_write.network_access=true",
        "--config",
        WRITABLE_ROOTS_CONFIG_OVERRIDE,
        "--config",
        APPROVALS_REVIEWER_CONFIG_OVERRIDE,
        "--config",
        LOGIN_SHELL_CONFIG_OVERRIDE,
        "--listen",
        "unix://" + str(socket),
    )


async def test_active_persistent_backend_detects_missing_mcp_credentials(
    tmp_path, monkeypatch
):
    (tmp_path / "config.toml").write_text(
        """
[mcp_servers.abacus]
url = "https://abacus.example/mcp/"
bearer_token_env_var = "ABACUS_MCP_TOKEN"
""".lstrip()
    )
    socket = tmp_path / "control.sock"
    socket.touch()
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    monkeypatch.setattr(server, "_backend_identity", lambda: ("backend.service", socket))

    class Process:
        returncode = 0

        async def wait(self):
            return self.returncode

        async def communicate(self):
            return b"CODEX_HOME=/tmp PATH=/usr/bin\n", b""

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=Process())
    )

    assert await server._ensure_persistent_backend(
        {"ABACUS_MCP_TOKEN": "secret"}
    ) == socket
    assert server._backend_env_stale is True

    Process.communicate = AsyncMock(
        return_value=(b'ABACUS_MCP_TOKEN="secret"\n', b"")
    )
    assert await server._ensure_persistent_backend(
        {"ABACUS_MCP_TOKEN": "secret"}
    ) == socket
    assert server._backend_env_stale is False


async def test_active_persistent_backend_detects_stale_worker_interception(
    tmp_path, monkeypatch
):
    socket = tmp_path / "control.sock"
    socket.touch()
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    monkeypatch.setattr(server, "_backend_identity", lambda: ("backend.service", socket))

    class Process:
        returncode = 0

        async def wait(self):
            return self.returncode

        async def communicate(self):
            return b"PATH=/old/bin PYTHONPATH=/old/python\n", b""

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=Process())
    )

    assert (
        await server._ensure_persistent_backend(
            {"PATH": "/shim:/usr/bin", "PYTHONPATH": "/shim/python"}
        )
        == socket
    )
    assert server._backend_env_stale is True


@pytest.mark.parametrize(
    ("shown", "stale"),
    [
        (b"PATH=/usr/bin\n", True),
        (b"PATH=/usr/bin TMPDIR=/var/tmp\n", True),
        (b"PATH=/usr/bin TMPDIR=/mnt/other-disk/tmp\n", False),
    ],
)
async def test_a_running_backend_with_another_temp_folder_is_replaced_when_idle(
    tmp_path, monkeypatch, shown, stale
):
    """It outlives a deploy, so only this check moves its temp files (#4143)."""
    socket = tmp_path / "control.sock"
    socket.touch()
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    monkeypatch.setattr(server, "_backend_identity", lambda: ("backend.service", socket))

    class Process:
        returncode = 0

        async def wait(self):
            return self.returncode

        async def communicate(self):
            return shown, b""

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=Process())
    )
    monkeypatch.setattr(
        server, "_persistent_backend_nofile_stale", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        server, "_persistent_backend_args_stale", AsyncMock(return_value=False)
    )

    await server._ensure_persistent_backend(
        {"PATH": "/usr/bin", "TMPDIR": "/mnt/other-disk/tmp"}
    )
    assert server._backend_env_stale is stale


async def test_the_idle_refresh_does_not_compare_this_process_temp_folder(
    tmp_path, monkeypatch
):
    """The runtime's TMPDIR differs from a chat's: comparing it would never settle."""
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    run = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", run)

    assert not await server._persistent_backend_env_stale(
        {"TMPDIR": "/var/tmp"}, "backend.service"
    )
    run.assert_not_called()


async def test_stale_persistent_backend_refreshes_only_after_threads_are_idle(
    tmp_path, monkeypatch
):
    server = _server(tmp_path)
    server._persistent_backend = True
    server._backend_env_stale = False
    server._persistent_backend_env_stale = AsyncMock(return_value=True)
    server._owned.add("thread-existing")
    server._threads["thread-existing"] = {
        "id": "thread-existing",
        "status": {"type": "active"},
    }
    server.stop = AsyncMock()
    server.start = AsyncMock()
    subprocess_exec = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", subprocess_exec)

    assert await server._refresh_persistent_backend_if_idle() is False
    server._persistent_backend_env_stale.assert_awaited_once()
    server.stop.assert_not_awaited()
    subprocess_exec.assert_not_awaited()

    server._threads["thread-existing"]["status"] = {"type": "idle"}

    class Process:
        async def wait(self):
            return 0

    subprocess_exec.return_value = Process()
    assert await server._refresh_persistent_backend_if_idle() is True
    server.stop.assert_awaited_once()
    subprocess_exec.assert_awaited_once_with(
        "systemctl", "--user", "stop", server._backend_identity()[0]
    )
    server.start.assert_awaited_once()


async def test_existing_turn_waits_for_stale_backend_refresh(tmp_path):
    server = _server(tmp_path)
    server._persistent_backend = True
    server.start = AsyncMock()
    server._refresh_persistent_backend_if_idle = AsyncMock(return_value=False)
    server._owned.add("thread-existing")
    server._loaded.add("thread-existing")
    server._request = AsyncMock()

    result = await server.start_turn("thread-existing", "continue", wait=False)

    assert result.accepted is False
    assert result.reason == (
        "Codex app-server environment changed while an existing thread is active; "
        "retry after it becomes idle"
    )
    server._request.assert_not_awaited()


async def test_backend_refresh_cannot_race_an_accepting_turn(tmp_path, monkeypatch):
    server = _server(tmp_path)
    server._persistent_backend = True
    server._backend_env_stale = False
    server._owned.add("thread-existing")
    server._loaded.add("thread-existing")
    server._threads["thread-existing"] = {
        "id": "thread-existing",
        "status": {"type": "idle"},
    }
    server.start = AsyncMock()
    turn_request_started = asyncio.Event()
    accept_turn = asyncio.Event()

    async def request(method, params, **kwargs):
        if method == "turn/start":
            turn_request_started.set()
            await accept_turn.wait()
            return {"turn": {"id": "turn-new"}}
        raise AssertionError(method)

    server._request = request
    subprocess_exec = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", subprocess_exec)

    turn = asyncio.create_task(
        server.start_turn("thread-existing", "continue", wait=False)
    )
    await turn_request_started.wait()
    # Drift discovered while a turn is crossing the backend boundary must wait
    # for that acceptance, then refuse to refresh over the active turn.
    server._backend_env_stale = True
    create = asyncio.create_task(server.create_thread(tmp_path))
    await asyncio.sleep(0)
    accept_turn.set()

    assert (await turn).accepted is True
    rejected = await create
    assert rejected.accepted is False
    assert "existing thread is active" in rejected.reason
    subprocess_exec.assert_not_awaited()


def test_persistent_backend_identity_is_isolated_by_runtime_scope(tmp_path):
    account = Account("codex:test", "codex", "test", tmp_path)
    live = CodexAppServer(account, backend_scope="/run/user/1000/agentdeck/runtime.sock")
    staging = CodexAppServer(
        account, backend_scope="/run/user/1000/agentdeck-staging/runtime.sock"
    )

    live_unit, live_socket = live._backend_identity()
    staging_unit, staging_socket = staging._backend_identity()

    assert live_unit != staging_unit
    assert live_socket != staging_socket


def test_a_codex_worker_pushes_through_the_agentdeck_helper_never_the_host_login(tmp_path):
    """#2289: the Codex spawn used `gh auth git-credential` — the host's human login."""
    ambient_helper_called = tmp_path / "ambient-helper-called"
    ambient_helper = tmp_path / "ambient-helper"
    ambient_helper.write_text(
        "#!/bin/sh\n"
        f"touch {ambient_helper_called}\n"
        "printf 'username=ambient\\npassword=wrong-token\\n'\n"
    )
    ambient_helper.chmod(0o700)
    (tmp_path / ".gitconfig").write_text(
        "[credential \"https://github.com\"]\n"
        f"\thelper = !{ambient_helper}\n"
    )
    repository = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:eerovil/repo.git"],
        cwd=repository,
        check=True,
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if key.startswith(("AGENTDECK_", "PYTHONPATH"))
    }
    environment.update(
        HOME=str(tmp_path),
        PATH="/usr/bin:/bin",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GH_TOKEN="inherited-human-token",
        GITHUB_TOKEN="inherited-human-token",
    )
    github_identity.configure_github_git(environment)

    assert "GH_TOKEN" not in environment and "GITHUB_TOKEN" not in environment
    remote = subprocess.run(
        ["git", "remote", "get-url", "--push", "origin"],
        cwd=repository, env=environment, check=True, capture_output=True, text=True,
    )
    credential = subprocess.run(
        ["git", "credential", "fill"],
        env=environment,
        input="protocol=https\nhost=github.com\npath=eerovil/repo.git\n\n",
        check=True, capture_output=True, text=True, timeout=30,
    )

    assert remote.stdout.strip() == "https://github.com/eerovil/repo.git"
    assert "username=eerovil-agent" in credential.stdout
    assert "password=test-agent-token" in credential.stdout
    assert not ambient_helper_called.exists()


async def test_app_server_injects_agentdeck_url(tmp_path):
    class IdleStdout:
        async def readline(self):
            await asyncio.Future()

        async def read(self, _size):
            await asyncio.Future()

    class Stdin:
        def close(self):
            pass

    class Process:
        def __init__(self):
            self.returncode = None
            self.stdin = Stdin()
            self.stdout = IdleStdout()
            self.stderr = IdleStdout()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    spawned = {}

    async def factory(*args, **kwargs):
        spawned["kwargs"] = kwargs
        return Process()

    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        base_url="http://127.0.0.1:8756",
        process_factory=factory,
        persistent_backend=False,
    )
    server._request = AsyncMock(return_value={})
    server._notify = AsyncMock()
    server._recover_owned = AsyncMock()

    await server.start()
    # One app-server process hosts many threads, so only the base is injected.
    assert spawned["kwargs"]["env"]["AGENTDECK_URL"] == "http://127.0.0.1:8756"
    assert "AGENTDECK_SESSION_KEY" not in spawned["kwargs"]["env"]
    await server.stop()


async def test_app_server_does_not_inherit_another_sessions_identity(
    tmp_path, monkeypatch
):
    """Started from inside an owned session, the ambient AGENTDECK_* name *that*
    session — every thread this server hosts would otherwise claim its key."""

    class IdleStdout:
        async def readline(self):
            await asyncio.Future()

        async def read(self, _size):
            await asyncio.Future()

    class Stdin:
        def close(self):
            pass

    class Process:
        def __init__(self):
            self.returncode = None
            self.stdin = Stdin()
            self.stdout = IdleStdout()
            self.stderr = IdleStdout()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    spawned = {}

    async def factory(*args, **kwargs):
        spawned["kwargs"] = kwargs
        return Process()

    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("AGENTDECK_PUBLIC_URL", "https://live.example")
    monkeypatch.setenv("AGENTDECK_SESSION_KEY", "codex:other:thread-xyz")

    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        base_url="http://127.0.0.1:8756",
        process_factory=factory,
        persistent_backend=False,
    )
    server._request = AsyncMock(return_value={})
    server._notify = AsyncMock()
    server._recover_owned = AsyncMock()

    await server.start()
    env = spawned["kwargs"]["env"]
    assert "AGENTDECK_PUBLIC_URL" not in env
    assert env["AGENTDECK_URL"] == "http://127.0.0.1:8756"  # ours, not the ambient one
    assert "AGENTDECK_SESSION_KEY" not in env
    await server.stop()


async def test_app_server_logs_bounded_stderr_with_account_context(tmp_path, caplog):
    class Stderr:
        def __init__(self):
            self.chunks = [
                b"startup failed: Bear",
                b"er secret-token\n",
                b"x" * (8 * 1024),
                b"x" * (8 * 1024),
                (b"x" * 4_000) + b"\nlate create failure\n",
                b"",
            ]
            self.read_sizes = []

        async def read(self, size):
            self.read_sizes.append(size)
            return self.chunks.pop(0)

    class Process:
        stderr = Stderr()

    server = _server(tmp_path)
    server._process = Process()

    with caplog.at_level(logging.WARNING):
        await server._stderr_loop()

    records = [record for record in caplog.records if "app-server stderr" in record.message]
    assert records
    assert all(size <= 8 * 1024 for size in Process.stderr.read_sizes)
    assert all(len(record.message) < 9_000 for record in records)
    assert "codex:test" in caplog.text
    assert "startup failed" in caplog.text
    assert "Bearer [redacted]" in caplog.text
    assert "secret-token" not in caplog.text
    assert "omitted oversized stderr line" in caplog.text
    assert "late create failure" in caplog.text


async def test_cancelled_app_server_start_stops_the_process_and_readers(tmp_path):
    class IdleStream:
        async def readline(self):
            await asyncio.Future()

        async def read(self, _size):
            await asyncio.Future()

    class Stdin:
        def close(self):
            pass

    class Process:
        def __init__(self):
            self.returncode = None
            self.stdin = Stdin()
            self.stdout = IdleStream()
            self.stderr = IdleStream()

        def terminate(self):
            self.returncode = 0

        async def wait(self):
            return self.returncode

    process = Process()
    initialize_started = asyncio.Event()

    async def factory(*_args, **_kwargs):
        return process

    async def request(*_args, **_kwargs):
        initialize_started.set()
        await asyncio.Future()

    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        process_factory=factory,
        persistent_backend=False,
    )
    server._request = request
    start_task = asyncio.create_task(server.start())
    await initialize_started.wait()
    stdout_task = server._reader_task
    stderr_task = server._stderr_task

    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task

    assert process.returncode == 0
    assert server._process is None
    assert server._reader_task is None
    assert server._stderr_task is None
    assert stdout_task is not None and stdout_task.done()
    assert stderr_task is not None and stderr_task.done()


async def test_request_user_input_round_trip(tmp_path):
    server = _server(tmp_path)
    server._owned.add("thread-1")
    server._server_request(
        41,
        "item/tool/requestUserInput",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "item-1",
            "questions": [
                {
                    "id": "database",
                    "header": "Database",
                    "question": "Which database should we use?",
                    "isOther": True,
                    "options": [
                        {"label": "Postgres", "description": "Relational"},
                        {"label": "SQLite", "description": "Embedded"},
                    ],
                }
            ],
        },
    )

    interaction = server.interaction("thread-1")
    assert interaction is not None
    assert interaction.kind == "question"
    assert interaction.questions[0].prompt == "Which database should we use?"
    assert [option.label for option in interaction.questions[0].options] == [
        "Postgres",
        "SQLite",
    ]

    writes = []

    async def write(message):
        writes.append(message)

    server._write = write
    result = await server.answer(
        "thread-1",
        interaction.id,
        answers={"database": ["Postgres"]},
    )
    assert result.accepted
    assert writes == [
        {"id": 41, "result": {"answers": {"database": {"answers": ["Postgres"]}}}}
    ]
    assert server.interaction("thread-1") is None


async def test_recover_owned_includes_vscode_persisted_agentdeck_threads(tmp_path):
    ours = tmp_path / "sessions" / "2026" / "07" / "14" / "ours.jsonl"
    theirs = tmp_path / "sessions" / "2026" / "07" / "14" / "theirs.jsonl"
    ours.parent.mkdir(parents=True)
    ours.write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"originator": "agentdeck"}}
        )
        + "\n"
    )
    theirs.write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"originator": "codex-tui"}}
        )
        + "\n"
    )
    server = _server(tmp_path)

    async def request(method, params):
        if method == "thread/resume":
            server._server_request(
                "pending-1",
                "mcpServer/elicitation/request",
                {
                    "threadId": params["threadId"],
                    "turnId": "turn-1",
                    "serverName": "codex_apps",
                    "mode": "form",
                    "message": "Choose an account",
                },
            )
            return {"thread": {"id": params["threadId"], "status": {"type": "active"}}}
        return {
            "data": [
                {
                    "id": "ours",
                    "source": "vscode",
                    "threadSource": None,
                    "path": str(ours),
                    "status": {"type": "active"},
                },
                {
                    "id": "theirs",
                    "source": "vscode",
                    "threadSource": None,
                    "path": str(theirs),
                },
            ]
        }

    server._request = AsyncMock(side_effect=request)

    await server._recover_owned()

    assert server._request.await_args_list == [
        call(
            "thread/list",
            {
                "sourceKinds": ["appServer", "vscode"],
                "limit": THREAD_LIST_PAGE_SIZE,
                "useStateDbOnly": True,
            },
        ),
        call(
            "thread/resume",
            {"threadId": "ours", "approvalsReviewer": "auto_review"},
        ),
    ]
    assert server.owns("ours")
    assert "ours" in server._loaded
    assert server.active_turn("ours") == "turn-1"
    assert server.interaction("ours") is not None
    assert server.interaction("ours").message == "Choose an account"
    assert not server.owns("theirs")


async def test_recover_owned_follows_next_cursor_past_the_first_page(tmp_path):
    """A deck-owned chat older than the newest page is owned again (#2650)."""
    rollouts = tmp_path / "sessions" / "2026" / "10" / "05"
    rollouts.mkdir(parents=True)
    for name, originator in (("new", "agentdeck"), ("old", "agentdeck"), ("cli", "codex-tui")):
        (rollouts / f"{name}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"originator": originator}})
            + "\n"
        )
    pages = {
        None: {"data": [{"id": "new", "path": str(rollouts / "new.jsonl")}], "nextCursor": "c1"},
        "c1": {"data": [{"id": "cli", "path": str(rollouts / "cli.jsonl")}], "nextCursor": "c2"},
        "c2": {"data": [{"id": "old", "path": str(rollouts / "old.jsonl")}], "nextCursor": None},
    }
    server = _server(tmp_path)
    server._request = AsyncMock(side_effect=lambda method, params: pages[params.get("cursor")])

    await server._recover_owned()

    assert [c.args[1].get("cursor") for c in server._request.await_args_list] == [None, "c1", "c2"]
    assert server.owned_threads() == {"new", "old"}


async def test_recover_owned_stops_on_a_repeated_cursor(tmp_path):
    server = _server(tmp_path)
    server._request = AsyncMock(return_value={"data": [], "nextCursor": "same"})

    await server._recover_owned()

    assert server._request.await_count == 2


def test_adopt_owned_recovers_a_persisted_thread_outside_the_list_page(tmp_path):
    thread_id = "019fa1b9-older-thread"
    rollout = (
        tmp_path
        / "sessions"
        / "2026"
        / "07"
        / "14"
        / f"rollout-2026-07-14T10-00-00-{thread_id}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"originator": "agentdeck"}})
        + "\n"
    )
    server = _server(tmp_path)

    server.adopt_owned({thread_id})

    assert server.owns(thread_id)
    assert thread_id in server.owned_threads()


async def test_recover_owned_rejects_transcript_outside_account(tmp_path):
    outside = tmp_path.parent / "outside-agentdeck.jsonl"
    outside.write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"originator": "agentdeck"}}
        )
        + "\n"
    )
    server = _server(tmp_path)
    server._request = AsyncMock(
        return_value={"data": [{"id": "outside", "path": str(outside)}]}
    )

    await server._recover_owned()

    assert not server.owns("outside")


async def test_recover_owned_rejects_subagent_rollout(tmp_path):
    helper = tmp_path / "sessions" / "2026" / "07" / "14" / "helper.jsonl"
    helper.parent.mkdir(parents=True)
    helper.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "originator": "agentdeck",
                    "thread_source": "subagent",
                    "source": {"subagent": {"other": "guardian"}},
                },
            }
        )
        + "\n"
    )
    server = _server(tmp_path)
    server._request = AsyncMock(
        return_value={"data": [{"id": "helper", "path": str(helper)}]}
    )

    await server._recover_owned()

    assert not server.owns("helper")


async def test_command_approval_and_permission_response(tmp_path):
    server = _server(tmp_path)
    server._owned.add("thread-1")
    writes = []

    async def write(message):
        writes.append(message)

    server._write = write
    server._server_request(
        "approval-1",
        "item/commandExecution/requestApproval",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "item-1",
            "startedAtMs": 1,
            "command": "uv run pytest -q",
            "cwd": str(tmp_path),
        },
    )
    interaction = server.interaction("thread-1")
    assert interaction is not None
    assert interaction.command == "uv run pytest -q"
    result = await server.answer(
        "thread-1", interaction.id, answers={}, decision="acceptForSession"
    )
    assert result.accepted
    assert writes[-1] == {
        "id": "approval-1",
        "result": {"decision": "acceptForSession"},
    }

    requested = {"network": {"enabled": True}}
    server._server_request(
        42,
        "item/permissions/requestApproval",
        {
            "threadId": "thread-1",
            "turnId": "turn-1",
            "itemId": "item-2",
            "startedAtMs": 2,
            "cwd": str(tmp_path),
            "permissions": requested,
        },
    )
    interaction = server.interaction("thread-1")
    assert interaction is not None
    result = await server.answer(
        "thread-1", interaction.id, answers={}, decision="accept"
    )
    assert result.accepted
    assert writes[-1] == {
        "id": 42,
        "result": {"permissions": requested, "scope": "turn"},
    }


async def test_permission_prompt_override_updates_thread_and_replays_on_resume(tmp_path):
    allowed = {"thread-1"}
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        permission_prompts_allowed=lambda thread_id: thread_id in allowed,
    )
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._request = AsyncMock(return_value={"approvalPolicy": "never"})

    result = await server.set_permission_prompts("thread-1", True)

    assert result.accepted
    assert server._request.await_args_list == [
        call(
            "thread/resume",
            {
                "threadId": "thread-1",
                "approvalsReviewer": "user",
                "approvalPolicy": "on-request",
            },
        ),
        call(
            "thread/settings/update",
            {
                "threadId": "thread-1",
                "approvalsReviewer": "user",
                "approvalPolicy": "on-request",
            },
        ),
    ]
    assert server.approval_policy("thread-1") == "on-request"

    server._request.reset_mock()
    result = await server.set_permission_prompts(
        "thread-1", False, previous_policy="never"
    )

    assert result.accepted
    server._request.assert_awaited_once_with(
        "thread/settings/update",
        {
            "threadId": "thread-1",
            "approvalsReviewer": "auto_review",
            "approvalPolicy": "never",
        },
    )
    assert server.approval_policy("thread-1") == "never"


async def test_bypass_lifts_the_sandbox_replays_on_resume_and_puts_it_back(tmp_path):
    bypassed = {"thread-1"}
    sandbox = {"type": "workspaceWrite", "writableRoots": ["/home/me"]}
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        bypass_permissions_on=lambda thread_id: thread_id in bypassed,
    )
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._request = AsyncMock(
        return_value={"approvalPolicy": "on-request", "sandbox": sandbox}
    )

    # A reload after the runtime restarts asks for the bypass again.
    assert (await server.set_bypass_permissions("thread-1", True, previous_settings={})).accepted
    assert server._request.await_args_list == [
        call(
            "thread/resume",
            {
                "threadId": "thread-1",
                "approvalsReviewer": "auto_review",
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
            },
        ),
        call(
            "thread/settings/update",
            {
                "threadId": "thread-1",
                "approvalPolicy": "never",
                "sandboxPolicy": {"type": "dangerFullAccess"},
            },
        ),
    ]

    server._request.reset_mock()
    previous = {"approvalPolicy": "on-request", "sandboxPolicy": sandbox}
    assert (
        await server.set_bypass_permissions("thread-1", False, previous_settings=previous)
    ).accepted
    server._request.assert_awaited_once_with(
        "thread/settings/update", {"threadId": "thread-1", **previous}
    )
    assert await server.current_permission_settings("thread-1") == previous

    # Nothing known to put back: the sandbox stays as it is, not half restored.
    server._request.reset_mock()
    assert not (await server.set_bypass_permissions("thread-1", False)).accepted
    server._request.assert_not_awaited()


async def test_permission_settings_are_unknown_until_codex_has_said_both(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    assert await server.current_permission_settings("thread-1") is None
    server._owned.add("thread-1")
    server._request = AsyncMock(return_value={"approvalPolicy": "never"})
    assert await server.current_permission_settings("thread-1") is None


async def test_a_new_thread_is_prepared_before_its_first_message(tmp_path):
    server = _server(tmp_path)
    order: list[str] = []
    server.create_thread = AsyncMock(return_value=InjectResult(True, session_id="thread-1"))

    async def first_turn(*_args, **_kwargs):
        order.append("turn")
        return InjectResult(True)

    async def prepare(thread_id):
        order.append(f"prepare {thread_id}")
        return InjectResult(True)

    server.start_turn = first_turn
    result = await server.start_thread(tmp_path, "hello", before_first_turn=prepare)
    assert result.accepted and result.session_id == "thread-1"
    assert order == ["prepare thread-1", "turn"]

    async def refuse(_thread_id):
        return InjectResult(False, "could not save the chat's role")

    order.clear()
    result = await server.start_thread(tmp_path, "hello", before_first_turn=refuse)
    assert result.reason == "could not save the chat's role"
    assert order == []


async def test_permission_prompt_override_loads_idle_policy_before_enabling(tmp_path):
    granular_policy = {"reject": {"rules": [{"type": "network"}]}}
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._request = AsyncMock(return_value={"approvalPolicy": granular_policy})

    policy = await server.current_approval_policy("thread-1")

    assert policy == granular_policy
    server._request.assert_awaited_once_with(
        "thread/resume",
        {"threadId": "thread-1", "approvalsReviewer": "auto_review"},
    )
    assert "thread-1" in server._loaded


async def test_app_server_disconnect_forgets_connection_loaded_threads(tmp_path):
    class EmptyStdout:
        async def readline(self):
            return b""

    class Process:
        stdout = EmptyStdout()

    server = _server(tmp_path)
    process = Process()
    server._process = process
    server._loaded.add("idle-thread")

    await server._read_loop()

    assert server._process is None
    assert not server._loaded




async def test_a_thread_start_receives_its_role_block(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        return {"thread": {"id": "thread-work", "status": {"type": "idle"}}}

    server._request = request

    result = await server.create_thread(tmp_path, role="work")

    assert result.accepted and result.session_id == "thread-work"
    assert calls[0][1]["developerInstructions"] == agentdeck_session_instructions(provider="codex",
        role="work"
    )
    # No subagent cap of our own: Codex's default applies (#2482), so a thread with
    # nothing else to configure sends no config at all.
    assert "config" not in calls[0][1]


async def test_a_primary_thread_installs_no_worker_hooks(tmp_path):
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        artifact_root=tmp_path / "artifacts",
    )
    server.start = AsyncMock()
    server._ensure_command_artifact_hooks = AsyncMock(return_value=InjectResult(True))
    server._request = AsyncMock(
        return_value={"thread": {"id": "thread-1", "status": {"type": "idle"}}}
    )

    assert (await server.create_thread(tmp_path)).accepted
    server._ensure_command_artifact_hooks.assert_not_awaited()


async def test_existing_codex_thread_can_receive_artifact_hooks_before_next_turn(tmp_path):
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        artifact_root=tmp_path / "artifacts",
    )
    server.start = AsyncMock()
    server._owned.add("thread-1")
    capture = str(Path(__file__).parents[1] / "scripts" / "command_output_hook.py")
    approvals = str(Path(__file__).parents[1] / "scripts" / "approval_cache_hook.py")
    hook_entries = [
        {
            "key": f"hook-{index}",
            "currentHash": f"sha256:{index}",
            "command": command,
            "source": "sessionFlags",
            "trustStatus": "untrusted",
            "eventName": event,
            "handlerType": "command",
            "matcher": "Bash",
            "enabled": True,
        }
        for index, (event, command) in enumerate(
            (
                ("preToolUse", capture),
                ("postToolUse", capture),
                ("postToolUse", approvals),
                ("permissionRequest", approvals),
            )
        )
    ]
    trusted_entries = [dict(hook, trustStatus="trusted") for hook in hook_entries]
    server._request = AsyncMock(
        side_effect=[
            {"data": [{"hooks": hook_entries}]},
            {"data": [{"hooks": trusted_entries}]},
        ]
    )

    result = await server.set_command_artifacts(
        "thread-1",
        worker_key="repo#1484",
        session_token="opaque-session-token",
        artifact_root=tmp_path / "artifacts",
        artifact_policy={"mode": "observe"},
    )

    assert result.accepted
    calls = server._request.await_args_list
    assert [entry.args[0] for entry in calls] == [
        "hooks/list",
        "hooks/list",
    ]
    assert server._artifact_hook_states == {
        "hook-0": "sha256:0",
        "hook-1": "sha256:1",
        "hook-2": "sha256:2",
        "hook-3": "sha256:3",
    }


async def test_disabling_artifacts_does_not_activate_codex_hooks(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")

    result = await server.set_command_artifacts(
        "thread-1",
        worker_key="repo#1484",
        session_token="opaque-session-token",
        artifact_root=tmp_path / "artifacts",
        artifact_policy={"mode": "off"},
    )

    assert result.accepted
    server.start.assert_not_awaited()
    assert server._artifact_hooks_requested is False


async def test_new_thread_receives_current_mcp_servers(tmp_path):
    """A long-lived app-server must not freeze the MCP config it started with."""
    (tmp_path / "config.toml").write_text(
        """
[mcp_servers.sentry]
command = "podman"
args = ["exec", "-i", "sentry_mcp", "sentry-mcp"]
""".lstrip()
    )
    server = _server(tmp_path)
    server.start = AsyncMock()
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        return {"thread": {"id": "thread-mcp", "status": {"type": "idle"}}}

    server._request = request

    result = await server.create_thread(tmp_path, role="work")

    assert result.accepted and result.session_id == "thread-mcp"
    assert calls[0][1]["config"] == {
        "mcp_servers": {
            "sentry": {
                "command": "podman",
                "args": ["exec", "-i", "sentry_mcp", "sentry-mcp"],
            }
        },
    }


async def test_new_thread_rejects_unreadable_current_codex_config(tmp_path):
    (tmp_path / "config.toml").write_text("[mcp_servers.sentry\n")
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._request = AsyncMock()

    with pytest.raises(AppServerError, match="could not read current Codex config"):
        await server.create_thread(tmp_path)

    server._request.assert_not_awaited()





def _thread_in_deleted_worktree(tmp_path: Path, *, loaded: bool):
    """An owned, idle thread whose issue worktree a merge removed (#2524)."""
    repository = tmp_path / "project"
    (repository / ".git").mkdir(parents=True)
    worktree = repository / ".worktrees" / "issue-1"
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._threads["thread-1"] = {
        "id": "thread-1",
        "cwd": str(worktree),
        "status": {"type": "idle"},
    }
    if loaded:
        server._loaded.add("thread-1")
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn-1", "status": "inProgress"}}
        return {}

    server._request = request
    return server, calls, repository, worktree


async def test_a_thread_whose_worktree_is_gone_resumes_in_its_repository(tmp_path):
    server, calls, repository, worktree = _thread_in_deleted_worktree(
        tmp_path, loaded=False
    )

    result = await server.start_turn("thread-1", "one more thing", wait=False)

    assert result.accepted
    assert calls[0][0] == "thread/resume"
    assert calls[0][1]["cwd"] == str(repository)
    method, params = calls[1]
    assert method == "turn/start"
    assert params["cwd"] == str(repository)
    text = params["input"][0]["text"]
    # Told once, in the block the transcript reader strips: the turn still reads as
    # the person's own message.
    assert text == wrap_session_guide(
        relocation_notice(str(worktree), str(repository)), "one more thing"
    )
    assert strip_session_guide(text) == "one more thing"
    # A guide refresh in front of it is stripped as well.
    assert strip_session_guide(wrap_session_guide("guide", text)) == "one more thing"

    server._active_turn.pop("thread-1")
    calls.clear()
    await server.start_turn("thread-1", "and another", wait=False)
    assert calls[0][1]["input"][0]["text"] == "and another"
    assert "cwd" not in calls[0][1]


async def test_a_loaded_thread_whose_worktree_is_gone_moves_on_its_next_turn(tmp_path):
    server, calls, repository, _worktree = _thread_in_deleted_worktree(
        tmp_path, loaded=True
    )

    await server.start_turn("thread-1", "one more thing", wait=False)

    assert [method for method, _params in calls] == ["turn/start"]
    assert calls[0][1]["cwd"] == str(repository)


async def test_a_thread_whose_directory_is_there_is_not_moved(tmp_path):
    server, calls, _repository, worktree = _thread_in_deleted_worktree(
        tmp_path, loaded=True
    )
    worktree.mkdir(parents=True)

    await server.start_turn("thread-1", "one more thing", wait=False)

    assert "cwd" not in calls[0][1]
    assert calls[0][1]["input"][0]["text"] == "one more thing"


async def test_owned_thread_start_steer_and_interrupt(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "thread/start":
            return {"thread": {"id": "thread-1", "status": {"type": "idle"}}}
        if method == "turn/start":
            return {"turn": {"id": "turn-1", "status": "inProgress"}}
        return {}

    server._request = request
    image = tmp_path / "screen.png"
    result = await server.start_thread(
        tmp_path,
        "Build it",
        images=[image],
        sandbox="workspace-write",
        model="gpt-test",
        effort="high",
        approval_policy="on-request",
        delegated=True,
    )
    assert result.accepted
    assert result.session_id == "thread-1"
    assert calls[0] == (
        "thread/start",
        {
            "cwd": str(tmp_path),
            "developerInstructions": agentdeck_session_instructions(
                provider="codex", role="delegated"
            ),
            "ephemeral": False,
            "threadSource": "agentdeck",
            "sandbox": "workspace-write",
            "model": "gpt-test",
            "approvalPolicy": "on-request",
        },
    )
    assert calls[0][1]["developerInstructions"] == agentdeck_session_instructions(provider="codex",
        role="delegated"
    )
    assert server.active_turn("thread-1") == "turn-1"
    assert calls[1] == (
        "turn/start",
        {
            "threadId": "thread-1",
            "input": [
                {"type": "text", "text": "Build it"},
                {"type": "localImage", "path": str(image)},
            ],
            "effort": "high",
        },
    )
    result = await server.steer("thread-1", "Use SQLite instead", images=[image])
    assert result.accepted
    assert calls[-1] == (
        "turn/steer",
        {
            "threadId": "thread-1",
            "expectedTurnId": "turn-1",
            "input": [
                {"type": "text", "text": "Use SQLite instead"},
                {"type": "localImage", "path": str(image)},
            ],
            "clientUserMessageId": STEERED_CLIENT_ID,
        },
    )

    result = await server.interrupt("thread-1")
    assert result.accepted
    assert calls[-1] == (
        "turn/interrupt",
        {"threadId": "thread-1", "turnId": "turn-1"},
    )


async def test_thread_start_treats_an_invalid_response_as_ambiguous(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()

    async def request(method, params, **kwargs):
        if method == "thread/start":
            return {"thread": {"id": "thread-1", "status": {"type": "idle"}}}
        return {"turn": {}}

    server._request = request

    with pytest.raises(AppServerError, match="response was ambiguous"):
        await server.start_thread(tmp_path, "Build it")


def test_turn_completion_exposes_a_result_for_keyed_worker_observation(tmp_path):
    server = _server(tmp_path)
    server._owned.add("thread-1")
    server._active_turn["thread-1"] = "turn-1"

    server._notification(
        "turn/completed",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-1", "status": "completed"},
        },
    )

    finished = server.last_result("thread-1")
    assert finished is not None
    assert finished[0] > 0
    assert finished[1] == "completed"
    assert finished[2] == "", "nothing refused a turn that completed"


def _completed(server, turn: dict) -> tuple:
    server._owned.add("thread-1")
    server._active_turn["thread-1"] = "turn-1"
    server._notification("turn/completed", {"threadId": "thread-1", "turn": turn})
    result = server.last_result("thread-1")
    assert result is not None
    return result


def test_a_turn_the_account_refused_names_the_refusal(tmp_path):
    """#1519, against the payload codex 0.150.0 actually sends: a `failed` turn carries a
    `TurnError` whose `codexErrorInfo` names the cause, and exactly one cause means the
    account could not run a turn at all."""
    refused = _completed(_server(tmp_path), {
        "id": "turn-1",
        "status": "failed",
        "error": {
            "message": (
                "You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage "
                "to purchase more credits or try again at Sep 11th, 2026 7:48 AM."
            ),
            "codexErrorInfo": "usageLimitExceeded",
            "additionalDetails": None,
        },
    })

    assert refused[1] == "failed"
    assert refused[2].startswith("usage_limit_exceeded: You've hit your usage limit.")


async def test_waiting_on_a_refused_turn_names_the_usage_limit(tmp_path):
    """#3210: the upgrade check read only "status failed" and blamed a Codex release for an
    account that was out of usage."""
    server = _server(tmp_path)
    server._owned.add("thread-1")
    server._active_turn["thread-1"] = "turn-1"
    server._completed_turns["turn-1"] = {
        "id": "turn-1",
        "status": "failed",
        "error": {"message": "limit", "codexErrorInfo": "usageLimitExceeded"},
    }

    result = await server.wait_for_thread("thread-1")

    assert not result.accepted
    assert result.reason == "Codex turn ended with status failed: usage_limit_exceeded: limit"


def test_the_rollouts_snake_case_spelling_of_the_same_cause_is_read_too(tmp_path):
    """Two wires carry this turn: the app-server's camelCase JSON-RPC and the snake_case
    rollout the same turn writes to disk. Neither spelling may be the one that is missed."""
    refused = _completed(_server(tmp_path), {
        "id": "turn-1",
        "status": "failed",
        "error": {"message": "limit", "codex_error_info": "usage_limit_exceeded"},
    })

    assert refused[2] == "usage_limit_exceeded: limit"


@pytest.mark.parametrize("turn", [
    # Every other cause is a turn that ran and went wrong, not an account that turned it
    # away — including the two that sound closest.
    {"id": "turn-1", "status": "failed",
     "error": {"message": "too long", "codexErrorInfo": "contextWindowExceeded"}},
    {"id": "turn-1", "status": "failed",
     "error": {"message": "spent", "codexErrorInfo": "sessionBudgetExceeded"}},
    {"id": "turn-1", "status": "failed", "error": {"message": "boom"}},
    {"id": "turn-1", "status": "failed"},
    {"id": "turn-1", "status": "interrupted"},
    # A shape a later Codex invents reads as unknown, never as a refusal.
    {"id": "turn-1", "status": "failed", "error": {"message": "?", "codexErrorInfo": 7}},
    {"id": "turn-1", "status": "failed", "error": "usageLimitExceeded"},
])
def test_only_a_usage_limit_is_reported_as_a_refusal(tmp_path, turn):
    assert _completed(_server(tmp_path), turn)[2] == ""


async def test_wait_for_owned_thread_completion(tmp_path):
    server = _server(tmp_path)
    server._owned.add("thread-1")
    server._active_turn["thread-1"] = "turn-1"
    server._completed_turns["turn-1"] = {"id": "turn-1", "status": "completed"}

    result = await server.wait_for_thread("thread-1")

    assert result.accepted


async def test_idle_only_queue_refuses_inside_the_thread_operation_lock(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    server._active_turn["thread-1"] = "turn-old"
    server._request = AsyncMock()

    result = await server.queue_turn("thread-1", "continue", require_idle=True)

    assert not result.accepted
    assert result.reason == "active_turn"
    server._request.assert_not_awaited()


async def test_queued_turn_is_acknowledged_when_followup_starts(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    server._active_turn["thread-1"] = "turn-old"
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        assert method == "turn/start"
        assert params["threadId"] == "thread-1"
        return {"turn": {"id": "turn-new", "status": "inProgress"}}

    server._request = request
    queued = asyncio.create_task(
        server.queue_turn("thread-1", "Next message", effort="xhigh")
    )
    await asyncio.sleep(0)
    assert not queued.done()

    server._notification(
        "turn/completed",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-old", "status": "completed"},
        },
    )
    result = await asyncio.wait_for(queued, timeout=HANG_GUARD_S)

    assert result.accepted
    assert calls[-1] == (
        "turn/start",
        {
            "threadId": "thread-1",
            "input": [{"type": "text", "text": "Next message"}],
            "effort": "xhigh",
        },
    )
    assert server.active_turn("thread-1") == "turn-new"
    # No turn/completed notification for turn-new was needed: acceptance of
    # turn/start is the point where the message has finished sending.


async def test_compact_waits_for_current_turn_and_compaction_completion(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    server._active_turn["thread-1"] = "turn-old"
    requested = asyncio.Event()
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        requested.set()
        return {}

    server._request = request
    compacting = asyncio.create_task(server.compact("thread-1"))
    await asyncio.sleep(0)
    assert calls == []

    server._notification(
        "turn/completed",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-old", "status": "completed"},
        },
    )
    await requested.wait()
    assert calls == [("thread/compact/start", {"threadId": "thread-1"})]
    assert not compacting.done()

    server._notification(
        "turn/started",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-compact", "status": "inProgress"},
        },
    )
    server._notification(
        "turn/completed",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-compact", "status": "completed"},
        },
    )

    result = await asyncio.wait_for(compacting, timeout=HANG_GUARD_S)
    assert result.accepted
    assert server.active_turn("thread-1") is None


async def test_maintained_queue_compacts_before_starting_batch(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    compact_requested = asyncio.Event()
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "thread/compact/start":
            compact_requested.set()
            return {}
        if method == "turn/start":
            return {"turn": {"id": "turn-batch", "status": "inProgress"}}
        raise AssertionError(method)

    server._request = request
    queued = asyncio.create_task(
        server.queue_turn(
            "thread-1",
            "Attention batch",
            maintain_context=True,
            after_maintenance=lambda status, reason: calls.append(
                (f"maintenance/{status}", {"reason": reason})
            ),
            before_start=lambda: calls.append(("receipt/prepare", {})),
        )
    )
    await compact_requested.wait()
    assert [method for method, _params in calls] == ["thread/compact/start"]

    server._notification(
        "turn/started",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-compact", "status": "inProgress"},
        },
    )
    server._notification(
        "turn/completed",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-compact", "status": "completed"},
        },
    )

    result = await asyncio.wait_for(queued, timeout=HANG_GUARD_S)

    assert result.accepted
    assert [method for method, _params in calls] == [
        "thread/compact/start",
        "maintenance/succeeded",
        "receipt/prepare",
        "turn/start",
    ]
    assert calls[-1][1]["input"] == [
        {"type": "text", "text": "Attention batch"}
    ]


async def test_queued_followup_does_not_retarget_concurrent_steer(tmp_path):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "turn/start":
            return {"turn": {"id": "turn-b", "status": "inProgress"}}
        raise AssertionError(method)

    server._request = request
    server._notification(
        "turn/started",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-a", "status": "inProgress"},
        },
    )
    queued = asyncio.create_task(server.queue_turn("thread-1", "queued batch", effort="high"))
    await asyncio.sleep(0)
    steered = asyncio.create_task(server.steer("thread-1", "amend turn A"))
    await asyncio.sleep(0)

    server._notification(
        "turn/completed",
        {
            "threadId": "thread-1",
            "turn": {"id": "turn-a", "status": "completed"},
        },
    )

    assert (await queued).accepted
    steer_result = await steered
    assert not steer_result.accepted
    assert calls == [
        (
            "turn/start",
            {
                "threadId": "thread-1",
                "input": [{"type": "text", "text": "queued batch"}],
                "effort": "high",
            },
        )
    ]


def _busy_server(tmp_path, answer=None):
    """An owned thread with ``turn-a`` running; ``answer`` may raise for ``turn/steer``."""
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    server._active_turn["thread-1"] = "turn-a"
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "turn/steer" and answer is not None:
            answer(server)
        if method == "turn/start":
            return {"turn": {"id": "turn-b", "status": "inProgress"}}
        return {}

    server._request = request
    return server, calls


def _turn_ended(server, turn_id="turn-a", status="completed"):
    server._notification(
        "turn/completed", {"threadId": "thread-1", "turn": {"id": turn_id, "status": status}}
    )


def _item_started(server, item, turn_id="turn-a"):
    server._notification(
        "item/started", {"threadId": "thread-1", "turnId": turn_id, "item": item}
    )


# The shape Codex 0.179.0 sends for a message put into a running turn (#6026).
STEERED_ITEM = {
    "type": "userMessage",
    "id": "item-1",
    "clientId": STEERED_CLIENT_ID,
    "content": [{"type": "text", "text": "stop that", "text_elements": []}],
}


async def test_a_burst_of_messages_joins_the_running_turn_in_order(tmp_path):
    server, calls = _busy_server(tmp_path)
    texts = ["one", "two", "three", "four"]

    results = await asyncio.wait_for(
        asyncio.gather(*(server.queue_turn("thread-1", text) for text in texts)),
        timeout=HANG_GUARD_S,
    )

    assert all(result.accepted for result in results)
    assert [(method, params["expectedTurnId"]) for method, params in calls] == [
        ("turn/steer", "turn-a")
    ] * 4
    assert [params["input"][0]["text"] for _, params in calls] == texts


@pytest.mark.parametrize("result_taken", [False, True])
async def test_a_refused_steer_starts_its_own_turn_once(tmp_path, result_taken):
    """The turn ended while Codex refused the steer, with or without another waiter."""

    def refuse(server):
        if result_taken:
            server._turn_waiters["turn-a"] = asyncio.get_running_loop().create_future()
        _turn_ended(server)
        error = AppServerError("no active turn to steer")
        error.rpc_error = {"code": -32600, "message": "no active turn to steer"}
        raise error

    server, calls = _busy_server(tmp_path, refuse)
    armed = []

    result = await asyncio.wait_for(
        server.queue_turn("thread-1", "next", before_start=lambda: armed.append(1)),
        timeout=HANG_GUARD_S,
    )

    assert result.accepted and armed == [1]
    assert [method for method, _ in calls] == ["turn/steer", "turn/start"]
    assert calls[1][1]["input"] == [{"type": "text", "text": "next"}]


async def test_a_message_waits_for_a_compaction_that_cannot_be_steered(tmp_path):
    def refuse(_server):
        error = AppServerError("cannot steer a compact turn")
        error.rpc_error = {"code": -32600, "message": "cannot steer a compact turn"}
        raise error

    server, calls = _busy_server(tmp_path, refuse)
    waiting = asyncio.create_task(server.queue_turn("thread-1", "next"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not waiting.done()
    _turn_ended(server)

    assert (await asyncio.wait_for(waiting, timeout=HANG_GUARD_S)).accepted
    assert [method for method, _ in calls] == ["turn/steer", "turn/start"]


async def test_a_message_sent_after_stop_gets_its_own_turn(tmp_path):
    server, calls = _busy_server(tmp_path)
    await server.interrupt("thread-1", by_person=True)
    waiting = asyncio.create_task(server.queue_turn("thread-1", "do this instead"))
    for _ in range(5):
        await asyncio.sleep(0)
    _turn_ended(server, status="interrupted")

    assert (await asyncio.wait_for(waiting, timeout=HANG_GUARD_S)).accepted
    assert [method for method, _ in calls] == ["turn/interrupt", "turn/start"]


async def test_a_steer_with_no_answer_is_never_written_again(tmp_path):
    def silent(_server):
        raise AppServerError("Codex app-server turn/steer timed out")

    server, calls = _busy_server(tmp_path, silent)

    with pytest.raises(AppServerError):
        await server.queue_turn("thread-1", "next")

    assert [method for method, _ in calls] == ["turn/steer"]


@pytest.mark.parametrize(
    ("later_item", "by_person", "status", "answered"),
    [
        (None, True, "interrupted", True),
        (None, None, "failed", True),
        ({"type": "agentMessage", "id": "item-2"}, True, "interrupted", False),
        ({"type": "commandExecution", "id": "item-2"}, True, "interrupted", False),
        (None, False, "interrupted", False),
    ],
    ids=["person-stop", "failed", "replied", "acted", "runtime-stop"],
)
async def test_a_message_the_ended_turn_never_read_gets_one_turn(
    tmp_path, later_item, by_person, status, answered
):
    server, calls = _busy_server(tmp_path)
    assert (await server.queue_turn("thread-1", "stop that")).accepted
    assert calls[0][1]["clientUserMessageId"] == STEERED_CLIENT_ID
    _item_started(server, STEERED_ITEM)
    if later_item is not None:
        _item_started(server, later_item)
    if by_person is not None:
        assert (await server.interrupt("thread-1", by_person=by_person)).accepted
    _turn_ended(server, status=status)
    await asyncio.gather(*server._unread_tasks)

    started = [params for method, params in calls if method == "turn/start"]
    assert started == ([{"threadId": "thread-1", "input": []}] if answered else [])
    if answered:
        # A second Stop ends the chat's work: nothing is unread any more.
        assert (await server.interrupt("thread-1", by_person=True)).accepted
        _turn_ended(server, "turn-b", "interrupted")
        assert not server._unread_tasks


async def test_stopping_a_turn_before_its_first_reply_starts_nothing(tmp_path):
    server, _calls = _busy_server(tmp_path)
    _item_started(server, {**STEERED_ITEM, "clientId": None})
    await server.interrupt("thread-1", by_person=True)
    _turn_ended(server, status="interrupted")
    assert not server._unread_tasks


def test_unsafe_mcp_url_is_not_exposed(tmp_path):
    server = _server(tmp_path)
    server._owned.add("thread-1")
    server._server_request(
        43,
        "mcpServer/elicitation/request",
        {
            "threadId": "thread-1",
            "serverName": "example",
            "mode": "url",
            "message": "Open this",
            "url": "javascript:alert(1)",
            "elicitationId": "e-1",
        },
    )
    interaction = server.interaction("thread-1")
    assert interaction is not None
    assert interaction.url is None


class _RunningProcess:
    returncode = None


def _idle_server(tmp_path: Path, *thread_ids: str, since: float = 0.0) -> CodexAppServer:
    server = _server(tmp_path)
    server._process = _RunningProcess()
    server._request = AsyncMock(return_value={"status": "unsubscribed"})
    for thread_id in thread_ids:
        server._owned.add(thread_id)
        server._loaded.add(thread_id)
        server._threads[thread_id] = {"id": thread_id, "status": {"type": "idle"}}
        server._idle_since[thread_id] = since
    return server


async def test_idle_thread_is_unsubscribed_and_resumed_on_its_next_turn(tmp_path):
    server = _idle_server(tmp_path, "thread-idle")

    assert await server.unload_idle(idle_for=600, now=601) == ["thread-idle"]
    server._request.assert_awaited_once_with(
        "thread/unsubscribe", {"threadId": "thread-idle"}
    )
    assert "thread-idle" not in server._loaded
    assert "thread-idle" not in server._idle_since
    # Unloaded once: a second sweep has nothing left to ask.
    assert await server.unload_idle(idle_for=600, now=1_000) == []

    server.start = AsyncMock()
    server._request = AsyncMock(
        side_effect=[{"thread": {"id": "thread-idle"}}, {"turn": {"id": "turn-1"}}]
    )
    assert (await server.start_turn("thread-idle", "continue", wait=False)).accepted
    assert [c.args[0] for c in server._request.await_args_list] == [
        "thread/resume",
        "turn/start",
    ]


async def test_busy_waiting_recent_and_foreign_threads_stay_loaded(tmp_path):
    server = _idle_server(
        tmp_path, "thread-active", "thread-waiting", "thread-locked", "thread-recent"
    )
    server._active_turn["thread-active"] = "turn-1"
    server._interactions["token"] = _PendingRequest(
        1,
        "item/tool/requestUserInput",
        {},
        PendingInteraction(
            id="token", kind="question", thread_id="thread-waiting", turn_id=None, title="?"
        ),
    )
    server._idle_since["thread-recent"] = 500.0
    server._loaded.add("thread-foreign")
    server._idle_since["thread-foreign"] = 0.0
    lock = server._thread_operation_lock("thread-locked")
    await lock.acquire()

    assert await server.unload_idle(idle_for=600, now=601) == []
    server._request.assert_not_awaited()
    assert server._loaded == {
        "thread-active",
        "thread-waiting",
        "thread-locked",
        "thread-recent",
        "thread-foreign",
    }
    lock.release()


async def test_unload_error_keeps_that_thread_and_unloads_the_rest(tmp_path):
    server = _idle_server(tmp_path, "thread-bad", "thread-good")

    async def request(method, params):
        if params["threadId"] == "thread-bad":
            raise AppServerError("boom")
        return {"status": "unsubscribed"}

    server._request = AsyncMock(side_effect=request)

    assert await server.unload_idle(idle_for=600, now=601) == ["thread-good"]
    assert server._loaded == {"thread-bad"}


async def test_idle_clock_starts_at_turn_end_or_resume_never_at_thread_start(tmp_path):
    server = _server(tmp_path)
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    # A thread with no turn yet has no rollout, so it could not be resumed.
    assert "thread-1" not in server._idle_since

    server._notification("turn/started", {"threadId": "thread-1", "turn": {"id": "t1"}})
    assert "thread-1" not in server._idle_since
    server._notification(
        "turn/completed", {"threadId": "thread-1", "turn": {"id": "t1", "status": "completed"}}
    )
    assert "thread-1" in server._idle_since
    server._notification("thread/closed", {"threadId": "thread-1"})
    assert "thread-1" not in server._idle_since and "thread-1" not in server._loaded

    server._request = AsyncMock(return_value={})
    await server._ensure_loaded("thread-1")
    assert "thread-1" in server._idle_since


async def test_persistent_backend_below_the_file_limit_is_stale(tmp_path, monkeypatch):
    socket = tmp_path / "control.sock"
    socket.touch()
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    monkeypatch.setattr(server, "_backend_identity", lambda: ("backend.service", socket))
    shown = []

    class Process:
        returncode = 0
        limit = b"1024\n"
        started = f"{{ argv[]=codex app-server --config {LOGIN_SHELL_CONFIG_OVERRIDE} }}".encode()

        def __init__(self, args=()):
            self.args = args

        async def wait(self):
            return self.returncode

        async def communicate(self):
            if "--property=ExecStart" in self.args:
                return Process.started, b""
            return Process.limit, b""

    async def create_subprocess_exec(*args, **kwargs):
        shown.append(args)
        return Process(args)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    # The askpass read takes the faked answer as a PID: give it no such process.
    monkeypatch.setattr("agentdeck.providers.codex.appserver._PROC_ROOT", tmp_path / "proc")

    assert await server._ensure_persistent_backend({}) == socket
    assert server._backend_env_stale is True
    assert (
        "systemctl", "--user", "show", "--property=LimitNOFILESoft", "--value",
        "backend.service",
    ) in shown

    for limit in (b"65536\n", b"infinity\n"):
        Process.limit = limit
        assert await server._ensure_persistent_backend({}) == socket
        assert server._backend_env_stale is False

    # A backend started before #3350 still runs its commands in a login shell, whose
    # profile hides the gh shim, so it is refreshed once idle too; an unreadable
    # answer keeps it.
    Process.started = b"{ argv[]=codex app-server --listen unix:///x }"
    assert await server._ensure_persistent_backend({}) == socket
    assert server._backend_env_stale is True
    Process.started = b""
    assert await server._ensure_persistent_backend({}) == socket
    assert server._backend_env_stale is False


@pytest.mark.parametrize(
    ("environ", "stale"),
    [
        (b"HOME=/h\0SSH_ASKPASS=/usr/bin/ksshaskpass\0SSH_ASKPASS_REQUIRE=never\0", True),
        (b"HOME=/h\0GIT_ASKPASS=/x\0SSH_ASKPASS_REQUIRE=never\0", True),
        # With DISPLAY set, ssh runs its built-in askpass unless told never to.
        (b"HOME=/h\0DISPLAY=:0\0", True),
        (b"HOME=/h\0NOT_SSH_ASKPASS=1\0SSH_ASKPASS_REQUIRE=never\0", False),
        (None, False),  # gone or unreadable: keep a working backend
    ],
)
async def test_a_backend_with_an_askpass_variable_is_replaced_when_idle(
    tmp_path, monkeypatch, environ, stale
):
    """The host guard never restarts it: only its owner knows its threads are idle (#4340)."""
    socket = tmp_path / "control.sock"
    socket.touch()
    server = CodexAppServer(Account("codex:test", "codex", "test", tmp_path))
    monkeypatch.setattr(server, "_backend_identity", lambda: ("backend.service", socket))
    monkeypatch.setattr("agentdeck.providers.codex.appserver._PROC_ROOT", tmp_path / "proc")
    if environ is not None:
        (tmp_path / "proc" / "4242").mkdir(parents=True)
        (tmp_path / "proc" / "4242" / "environ").write_bytes(environ)
    shown = []

    class Process:
        returncode = 0

        def __init__(self, args):
            self.args = args

        async def wait(self):
            return 0

        async def communicate(self):
            if "--property=MainPID" in self.args:
                return b"4242\n", b""
            return b"", b""

    async def create_subprocess_exec(*args, **kwargs):
        shown.append(args)
        return Process(args)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    for check in ("_persistent_backend_nofile_stale", "_persistent_backend_args_stale"):
        monkeypatch.setattr(server, check, AsyncMock(return_value=False))

    assert await server._ensure_persistent_backend({}) == socket
    assert server._backend_env_stale is stale
    assert (
        "systemctl", "--user", "show", "--property=MainPID", "--value", "backend.service"
    ) in shown
    # A stale backend is then replaced only through the idle-only refresh, which
    # test_stale_persistent_backend_refreshes_only_after_threads_are_idle pins.


async def test_a_thread_list_page_of_large_first_messages_fits_on_one_line():
    """Chats opened with 400 KB prompts made a 38 MB reply that stopped the runtime."""
    preview = "x" * 425_000
    reply = json.dumps(
        {"id": 1, "result": {"data": [{"preview": preview}] * THREAD_LIST_PAGE_SIZE}}
    ).encode()
    reader = asyncio.StreamReader(limit=STDOUT_LINE_LIMIT)
    reader.feed_data(reply + b"\n")

    assert await reader.readline() == reply + b"\n"
    assert len(reply) * 8 < STDOUT_LINE_LIMIT


# --- Web-only research chats (#4381) ------------------------------------------------


def _web_only_server(tmp_path: Path, web_only=lambda _thread_id: False):
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.from-file]\ncommand = "true"\n', encoding="utf-8"
    )
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        web_only=web_only,
    )
    server.start = AsyncMock()
    calls: list[tuple[str, dict]] = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "config/read":
            return {"config": {"mcp_servers": {"from-process": {"url": "http://x"}}}}
        if method == "thread/start":
            return {"thread": {"id": "thread-1", "status": {"type": "idle"}}}
        if method == "turn/start":
            return {"turn": {"id": "turn-1", "status": "inProgress"}}
        return {}

    server._request = request
    research = tmp_path / "research"
    research.mkdir()
    return server, calls, research


async def test_a_web_only_chat_starts_locked_and_takes_only_its_first_turn(tmp_path):
    from agentdeck.models import ForkFrom
    from agentdeck.providers.codex.web_only import (
        WEB_ONLY_CUT_OFF,
        WEB_ONLY_FORK_REFUSAL,
        WEB_ONLY_INSTRUCTIONS,
        WEB_ONLY_RELOAD_REFUSAL,
        WEB_ONLY_SWITCH_REFUSAL,
        WEB_ONLY_TURN_REFUSAL,
        web_only_config,
    )

    server, calls, research = _web_only_server(tmp_path)

    result = await server.start_thread(
        research, "Ask Reddit", sandbox="workspace-write", approval_policy="on-request",
        session_token="secret-token-4381", web_only=True,
    )  # fmt: skip

    assert result.accepted
    assert calls[0] == ("config/read", {"cwd": str(research)})
    method, params = calls[1]
    assert method == "thread/start"
    # Both the account file's server and the long-lived process's are switched off.
    assert params["config"] == web_only_config({"from-file", "from-process"})
    assert params["config"]["mcp_servers"] == {
        "from-file": {"enabled": False},
        "from-process": {"enabled": False},
    }
    assert params["config"]["features"]["shell_tool"] is False
    assert params["config"]["features"]["unified_exec"] is False
    assert params["config"]["agents"] == {"enabled": False, "max_depth": 0}
    assert (params["sandbox"], params["approvalPolicy"]) == ("read-only", "never")
    # No session token or deck guide reaches an untrusted question's model.
    assert params["developerInstructions"] == WEB_ONLY_INSTRUCTIONS
    assert "secret-token-4381" not in json.dumps(calls)
    assert calls[2][0] == "turn/start"
    sent = len(calls)

    for later in (
        lambda: server.start_turn("thread-1", "and one more", wait=False),
        lambda: server.queue_turn("thread-1", "and one more"),
        lambda: server.steer("thread-1", "and one more"),
        lambda: server.compact("thread-1"),
    ):
        refused = await later()
        assert (refused.accepted, refused.reason) == (False, WEB_ONLY_TURN_REFUSAL)
    for switch in (
        lambda: server.set_permission_prompts("thread-1", True),
        lambda: server.set_bypass_permissions("thread-1", True),
    ):
        refused = await switch()
        assert (refused.accepted, refused.reason) == (False, WEB_ONLY_SWITCH_REFUSAL)
    forked = await server.start_thread(
        tmp_path, "side chat", fork_from=ForkFrom("thread-1", "turn-1")
    )
    assert (forked.accepted, forked.reason) == (False, WEB_ONLY_FORK_REFUSAL)
    assert len(calls) == sent

    server._loaded.discard("thread-1")
    with pytest.raises(AppServerError, match=WEB_ONLY_RELOAD_REFUSAL):
        await server._ensure_loaded("thread-1")
    waited = await server.wait_for_thread("thread-1")
    assert (waited.accepted, waited.reason) == (False, WEB_ONLY_CUT_OFF)
    assert not any(method == "thread/resume" for method, _ in calls)


async def test_a_web_only_chat_starts_nothing_without_codexs_own_config(tmp_path):
    server, calls, research = _web_only_server(tmp_path)

    async def no_config(method, params, **kwargs):
        calls.append((method, params))
        return {}

    server._request = no_config

    result = await server.start_thread(research, "Ask Reddit", web_only=True)

    assert not result.accepted
    assert [method for method, _ in calls] == ["config/read"]


async def test_a_web_only_chat_refuses_a_folder_with_files_in_it(tmp_path):
    server, calls, research = _web_only_server(tmp_path)
    (research / "secret.env").write_text("TOKEN=1")

    result = await server.start_thread(research, "Ask Reddit", web_only=True)

    assert not result.accepted
    assert "not empty" in result.reason
    assert calls == []


@pytest.mark.parametrize("web_only_read", ["locked", "broken"])
async def test_recovery_cuts_off_a_running_web_only_chat_instead_of_resuming_it(
    tmp_path, monkeypatch, web_only_read
):
    from agentdeck.providers.codex.web_only import WEB_ONLY_CUT_OFF

    def web_only(thread_id):
        if web_only_read == "broken":
            if thread_id == "research":
                raise RuntimeError("database is locked")
            return False
        return thread_id == "research"

    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        web_only=web_only,
    )
    calls: list[tuple[str, dict]] = []
    rollouts = tmp_path / "sessions" / "2026" / "11" / "14"
    rollouts.mkdir(parents=True)
    for thread_id in ("ordinary", "research"):
        (rollouts / f"{thread_id}.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"originator": "agentdeck"}})
            + "\n"
        )

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "thread/resume":
            return {"thread": {"id": params["threadId"], "status": {"type": "active"}}}
        if method == "thread/list":
            return {
                "data": [
                    {
                        "id": thread_id,
                        "path": str(rollouts / f"{thread_id}.jsonl"),
                        "status": {"type": "active"},
                        "turns": [{"id": f"{thread_id}-turn", "status": "inProgress"}],
                    }
                    for thread_id in ("ordinary", "research")
                ]
            }
        return {}

    server._request = request

    await server._recover_owned()

    resumed = [params["threadId"] for method, params in calls if method == "thread/resume"]
    assert resumed == ["ordinary"]
    assert ("turn/interrupt", {"threadId": "research", "turnId": "research-turn"}) in calls
    assert "research" not in server._loaded
    assert server.thread_status("research") == "notLoaded"
    waited = await server.wait_for_thread("research")
    assert (waited.accepted, waited.reason) == (False, WEB_ONLY_CUT_OFF)
    assert server.last_result("research")[1:] == ("failed", WEB_ONLY_CUT_OFF)
    # Its stale `active` no longer holds back a credential refresh of the backend.
    server._persistent_backend = True
    server._backend_env_stale = True
    server._owned.discard("ordinary")
    server.stop = AsyncMock()
    server.start = AsyncMock()

    class _Stopped:
        async def wait(self):
            return 0

    async def fake_exec(*_args, **_kwargs):
        return _Stopped()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert await server._refresh_persistent_backend_if_idle()


def _asks(server: CodexAppServer, item_id: str, *titles: str, thread_id: str = "thread-1"):
    """The app-server telling the deck a chat called ``request_user_input_async`` (#5400)."""
    server._notification(
        "item/completed",
        {
            "threadId": thread_id,
            "turnId": "turn-1",
            "item": {
                "type": "agentMessage",
                "id": item_id,
                "text": "",
                "questions": [
                    {"title": title, "options": ["Red", {"label": "Blue", "description": "Sky"}]}
                    for title in titles
                ],
            },
        },
    )


def _questions_server(tmp_path: Path) -> CodexAppServer:
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        open_questions_path=tmp_path / "open-questions" / "test.json",
    )
    server.start = AsyncMock()
    server._owned.add("thread-1")
    return server


@pytest.mark.parametrize("standin", [False, True])
async def test_an_async_question_opens_a_box_its_answer_reaches_codex_once(tmp_path, standin):
    server = _questions_server(tmp_path)
    server._loaded.add("thread-1")
    _asks(server, "msg-1", "Which colour?")

    box = server.interaction("thread-1")
    assert box is not None and box.dismissible and box.kind == "question"
    assert box.id.startswith("questions-")
    [question] = box.questions
    assert (question.id, question.prompt) == ("msg-1:0", "Which colour?")
    assert question.allow_other
    assert [(o.label, o.description) for o in question.options] == [("Red", ""), ("Blue", "Sky")]
    # An async question blocks no turn: while one runs the box stays answerable, and the
    # chat counts as working, not waiting (#5409 review).
    assert server.blocking_interaction("thread-1") is None
    server._active_turn["thread-1"] = "turn-0"
    assert server.interaction("thread-1").id == box.id
    assert not waits_on_person(server.interaction("thread-1"), active_turn=True)
    assert waits_on_person(server.interaction("thread-1"), active_turn=False)
    assert server._unloadable("thread-1") is False
    del server._active_turn["thread-1"]
    # An idle chat with an open box can still be unloaded: the answer reloads it.
    assert server._unloadable("thread-1") is True
    # The box outlives the runtime: a new client reads it from the store.
    assert _questions_server(tmp_path).interaction("thread-1").id == box.id

    sent = _record_starts(server)
    steered = asyncio.Event()

    async def steer(thread_id, turn_id, message, images):
        await steered.wait()
        sent.append(message)
        return InjectResult(True)

    server._steer_unlocked = steer
    server._active_turn["thread-1"] = "turn-1"
    from agentdeck.standin import digest

    stale = await server.answer(
        "thread-1", box.id, answers={"msg-1:0": ["Teal"]}, decision="standin:stale"
    )
    assert not stale.accepted and server.interaction("thread-1") == box
    # The box's Submit button sends ``decision=accept`` with the pick, here an "Other" text.
    # The answer is taken at once, though Codex is still working (#5400 Simplify).
    result = await asyncio.wait_for(
        server.answer(
            "thread-1",
            box.id,
            answers={"msg-1:0": ["Teal"]},
            decision="standin:" + digest(box) if standin else "accept",
        ),
        timeout=30,
    )

    assert result.accepted
    assert server.interaction("thread-1") is None
    # Kept on disk until sent: a restart before then cannot lose it.
    [(thread_id, pending)] = _questions_server(tmp_path)._open_questions.pending()
    assert thread_id == "thread-1"
    assert pending["message"] == "My answer to your question:\n\n> Which colour?\n\nTeal"
    await asyncio.sleep(0)
    assert sent == []
    steered.set()  # it joins the running turn, as a typed message does (#6026)
    await _answers_settled(server)
    assert sent == [pending["message"]]
    del server._active_turn["thread-1"]
    assert _questions_server(tmp_path)._open_questions.pending() == []
    # The same item again (a reconnect, a re-sent item) cannot reopen it, here or after
    # a restart; a second answer is refused with nothing written.
    _asks(server, "msg-1", "Which colour?")
    assert server.interaction("thread-1") is None
    restarted = _questions_server(tmp_path)
    _asks(restarted, "msg-1", "Which colour?")
    assert restarted.interaction("thread-1") is None
    again = await server.answer("thread-1", box.id, answers={"msg-1:0": ["Red"]})
    assert not again.accepted and not again.write_uncertain
    dismissed = await server.answer("thread-1", box.id, answers={}, decision="dismiss:msg-1:0")
    assert not dismissed.accepted
    await _answers_settled(server)
    assert len(sent) == 1
    # Those refused repeats kept the closed record: a replay, here or after a restart,
    # still opens nothing (#5409 review).
    _asks(server, "msg-1", "Which colour?")
    assert server.interaction("thread-1") is None
    after = _questions_server(tmp_path)
    _asks(after, "msg-1", "Which colour?")
    assert after.interaction("thread-1") is None


def _record_starts(server: CodexAppServer, *outcomes) -> list[str]:
    """Stand in for the turn start; each outcome (a result or an exception) is used once,
    then every start is taken. Returns the messages of the starts taken."""
    sent: list[str] = []
    left = list(outcomes)

    async def start(
        thread_id, message, *, images=None, effort=None, wait=True, on_started=None,
        still_current=None, effort_switches=None,
    ):
        assert still_current is None
        outcome = left.pop(0) if left else InjectResult(True)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome.accepted:
            sent.append(message)
        return outcome

    server._start_turn_unlocked = start
    return sent


async def _answers_settled(server: CodexAppServer) -> None:
    # The deadline only stops a hang: a working send ends at once, but on a busy host the
    # loop can wake past a short limit before it runs the finished task (#5490). Waiting
    # never cancels a send, so a slow host fails nothing but a real hang.
    deadline = asyncio.get_running_loop().time() + 30
    while tasks := list(server._answer_tasks.values()):
        left = deadline - asyncio.get_running_loop().time()
        assert left > 0, "answer sends still running after 30 s"
        done, _ = await asyncio.wait(tasks, timeout=left)
        for task in done:
            task.result()  # a send that raised fails the test here


async def test_an_async_questions_context_keeps_its_paragraphs(tmp_path):
    """#5755: a question's title carries its context, in the box and in the answer's quote."""
    server = _questions_server(tmp_path)
    server._loaded.add("thread-1")
    told = "Fix it now?\n\n- Logs\n  - 9 errors\n\n```\na\n\n\n  b   c\n```"
    _asks(server, "msg-1", told, "Which colour?", " \n\n ")  # one with no text is skipped
    box = server.interaction("thread-1")
    assert [q.prompt for q in box.questions] == [told, "Which colour?"]
    sent = _record_starts(server)
    # The box keeps the first line's own indent, as the answer's quote does.
    assert question_parts("\n    a\n    b\n\n\nNine.\n") == ("    a\n    b", "Nine.")
    both = {"msg-1:0": ["Red"], "msg-1:1": ["Blue"]}
    await server.answer("thread-1", box.id, answers=both, decision="accept")
    await _answers_settled(server)
    assert sent == [
        "My answers to your questions:\n\n> Fix it now?\n> \n> - Logs\n>   - 9 errors\n> \n"
        "> ```\n> a\n> \n> \n>   b   c\n> ```\n\nRed\n\n> Which colour?\n\nBlue"
    ]


async def test_a_dismissed_async_question_closes_without_a_message(tmp_path):
    server = _questions_server(tmp_path)
    _asks(server, "msg-1", "Which colour?", "Which size?")
    box = server.interaction("thread-1")
    server._request = AsyncMock()

    result = await server.answer("thread-1", box.id, answers={}, decision="dismiss:msg-1:0")

    assert result.accepted
    server._request.assert_not_awaited()
    assert [q.id for q in server.interaction("thread-1").questions] == ["msg-1:1"]
    # A proposal withdrawn after a decision elsewhere stays gone on replay (#5423).
    reopened = _questions_server(tmp_path)
    _asks(reopened, "msg-1", "Which colour?", "Which size?")
    remaining = reopened.interaction("thread-1")
    assert [q.id for q in remaining.questions] == ["msg-1:1"]
    assert reopened._open_questions.pending() == []
    reopened._loaded.add("thread-1")
    sent = _record_starts(reopened)
    answer = await reopened.answer("thread-1", remaining.id, answers={"msg-1:1": ["Large"]})
    assert answer.accepted
    await _answers_settled(reopened)
    assert sent == ["My answer to your question:\n\n> Which size?\n\nLarge"]
    assert _questions_server(tmp_path).interaction("thread-1") is None


async def test_an_answer_codex_plainly_refused_is_tried_again_and_stays_closed(
    tmp_path, monkeypatch
):
    """A failure known to have written nothing never reopens the box the person was told
    was answered; the same answer is tried again (#5400 design review)."""
    monkeypatch.setattr(appserver, "ANSWER_RETRY_FIRST_S", 0.0)
    server = _questions_server(tmp_path)
    _asks(server, "msg-1", "Which colour?")
    box = server.interaction("thread-1")
    # Codex refuses it for the running turn, and goes away while the answer then waits
    # for that turn: nothing was written, so that is a refusal.
    server._active_turn["thread-1"] = "turn-1"
    turn_done = asyncio.get_running_loop().create_future()
    server._turn_waiters["turn-1"] = turn_done
    rejected = AppServerError("no")
    rejected.rpc_error = {"message": "no"}
    server._steer_unlocked = AsyncMock(side_effect=rejected)
    # Then a JSON-RPC error reply and a plain refusal, both after the arm.
    sent = _record_starts(server, rejected, InjectResult(False, "Codex is busy"))

    result = await server.answer("thread-1", box.id, answers={"msg-1:0": ["Red"]})
    assert result.accepted
    await asyncio.sleep(0)  # the send now waits on the running turn
    [sending] = server._answer_tasks.values()
    assert not sending.done()
    del server._active_turn["thread-1"]
    turn_done.set_exception(AppServerError("Codex app-server stopped"))
    await _answers_settled(server)

    assert sent == ["My answer to your question:\n\n> Which colour?\n\nRed"]
    assert server.interaction("thread-1") is None
    assert server._open_questions.pending() == []


@pytest.mark.parametrize("error", [AppServerError("timed out"), ConnectionResetError("gone")])
async def test_an_answer_that_may_have_landed_stays_closed_and_is_not_tried_again(
    tmp_path, error
):
    server = _questions_server(tmp_path)
    _asks(server, "msg-1", "Which colour?")
    box = server.interaction("thread-1")
    sent = _record_starts(server, error)

    result = await server.answer("thread-1", box.id, answers={"msg-1:0": ["Red"]})
    await _answers_settled(server)

    assert result.accepted
    assert sent == []
    assert server.interaction("thread-1") is None
    assert server._open_questions.pending() == []


async def test_an_answer_left_waiting_by_a_stopped_runtime_is_sent_once_after(tmp_path):
    """The runtime stops while the answer waits behind another send: its fence was never
    armed, so the next runtime sends it, once (#5400 design review)."""
    fence = SessionDeliveryFence(tmp_path / "deliveries.json")

    def fenced(server):
        async def deliver(thread_id, message, delivery_id, send):
            result = await fence.deliver_staged(
                "test", thread_id, message, delivery_id=delivery_id, send=send
            )
            return InjectResult(result.accepted, result.reason)

        server._deliver_answer = deliver
        return server

    server = fenced(_questions_server(tmp_path))
    _asks(server, "msg-1", "Which colour?")
    box = server.interaction("thread-1")
    sent = _record_starts(server)
    async with server._thread_operation_lock("thread-1"):
        assert (await server.answer("thread-1", box.id, answers={"msg-1:0": ["Red"]})).accepted
        await asyncio.sleep(0)
        await server.cancel_answers()
    assert sent == []

    fence = SessionDeliveryFence(tmp_path / "deliveries.json")
    restarted = fenced(_questions_server(tmp_path))
    resent = _record_starts(restarted)
    restarted.resume_answers()
    await _answers_settled(restarted)
    assert resent == ["My answer to your question:\n\n> Which colour?\n\nRed"]
    # Settled: a third runtime has nothing left to send.
    third = fenced(_questions_server(tmp_path))
    third_sent = _record_starts(third)
    third.resume_answers()
    await _answers_settled(third)
    assert third_sent == []


async def test_an_answer_whose_fence_could_not_be_saved_is_tried_again_not_settled(
    tmp_path, monkeypatch
):
    """After the box said "answered", a failed save of the fence, before the write or
    at its arm, is a known-unsent refusal: tried again, sent once (#5409 review)."""
    monkeypatch.setattr(appserver, "ANSWER_RETRY_FIRST_S", 0.0)
    fence = SessionDeliveryFence(tmp_path / "deliveries.json")
    real_save = fence._save
    saves = []

    def save():
        # Save 1: the first try's prepare. Save 2: the second try's prepare,
        # save 3: its arm. Both 1 and 3 fail; the third try goes through.
        stages = [
            receipt.get("delivery_stage")
            for threads in fence._accounts.values()
            for receipts in threads.values()
            for receipt in receipts.values()
        ]
        saves.append(stages)
        if len(saves) in (1, 3):
            raise OSError("disk full")
        real_save()

    fence._save = save

    async def deliver(thread_id, message, delivery_id, send):
        result = await fence.deliver_staged(
            "test", thread_id, message, delivery_id=delivery_id, send=send
        )
        return InjectResult(result.accepted, result.reason)

    server = _questions_server(tmp_path)
    server._deliver_answer = deliver
    _asks(server, "msg-1", "Which colour?")
    box = server.interaction("thread-1")
    sent = _record_starts(server)

    assert (await server.answer("thread-1", box.id, answers={"msg-1:0": ["Red"]})).accepted
    await _answers_settled(server)

    assert sent == ["My answer to your question:\n\n> Which colour?\n\nRed"]
    # The third save was the arm's: it failed, and the try was a refusal.
    assert saves[2] == ["write_may_have_started"] and saves[3] == []
    assert len(sent) == 1 and len(saves) >= 5
    assert server._open_questions.pending() == []


async def test_a_settled_answer_whose_removal_cannot_be_saved_is_never_sent_again(
    tmp_path, monkeypatch
):
    """The removal is saved again until it lands; and an answer left pending on disk
    past ``ANSWER_GIVE_UP_S`` is never sent, as by then the fence may have let go of
    its receipt (#5409 review)."""
    monkeypatch.setattr(appserver, "ANSWER_RETRY_FIRST_S", 0.0)
    server = _questions_server(tmp_path)
    _asks(server, "msg-1", "Which colour?")
    box = server.interaction("thread-1")
    sent = _record_starts(server)
    store = server._open_questions
    real_save = store.save
    fails = [True]

    def save():
        if fails and len(store.pending()) == 0:
            fails.pop()
            raise OSError("disk full")
        real_save()

    store.save = save
    assert (await server.answer("thread-1", box.id, answers={"msg-1:0": ["Red"]})).accepted
    await _answers_settled(server)
    assert len(sent) == 1 and not fails
    assert _questions_server(tmp_path)._open_questions.pending() == []

    # A pending answer on disk that is older than that is dropped, not sent.
    old = _questions_server(tmp_path)
    old._open_questions.hold_answer(
        "thread-1", {"msg-1:0"}, "late", time.time() - appserver.ANSWER_GIVE_UP_S - 1
    )
    old._open_questions.save()
    restarted = _questions_server(tmp_path)
    late = _record_starts(restarted)
    restarted.resume_answers()
    await _answers_settled(restarted)
    assert late == []
    assert _questions_server(tmp_path)._open_questions.pending() == []


def test_answers_are_dropped_well_before_the_fence_forgets_them():
    assert appserver.ANSWER_GIVE_UP_S < DELIVERY_RETRY_HORIZON_S


async def test_an_answer_whose_write_may_have_begun_is_never_sent_after_a_restart(tmp_path):
    path = tmp_path / "deliveries.json"
    fence = SessionDeliveryFence(path)
    writes = []

    async def dies_mid_write(arm):
        arm()
        writes.append("first")
        raise asyncio.CancelledError  # the runtime stopping mid-write

    with pytest.raises(asyncio.CancelledError):
        await fence.deliver_staged(
            "test", "thread-1", "answer", delivery_id="question-answer:x", send=dies_mid_write
        )

    async def send(arm):
        arm()
        writes.append("again")
        return InjectResult(True)

    result = await SessionDeliveryFence(path).deliver_staged(
        "test", "thread-1", "answer", delivery_id="question-answer:x", send=send
    )
    assert (result.accepted, result.action) == (True, "uncertain")
    assert writes == ["first"]


async def test_a_request_codex_waits_on_comes_before_the_open_questions(tmp_path):
    server = _questions_server(tmp_path)
    _asks(server, "msg-1", "Which colour?")
    before = server.interaction("thread-1")
    _asks(server, "msg-2", "Which size?")
    both = server.interaction("thread-1")
    result = await server.answer(
        "thread-1", before.id, answers={"msg-1:0": ["Red"]}, decision="answer-all"
    )
    assert not result.accepted and server.interaction("thread-1") == both
    server._server_request(
        7,
        "item/commandExecution/requestApproval",
        {"threadId": "thread-1", "turnId": "turn-1", "command": "ls"},
    )
    assert server.interaction("thread-1").kind == "command_approval"
    assert server.blocking_interaction("thread-1").kind == "command_approval"
    assert both.id in server.pending_ids("thread-1")


async def _reader_eof(server):
    server._process = SimpleNamespace(stdout=AsyncMock(readline=AsyncMock(return_value=b"")))
    await server._read_loop()


@pytest.mark.parametrize("case", ["crash", "cancel", "failed", "replaced", "persistent", "stop"])
async def test_only_a_drained_local_child_can_publish_on_shutdown(tmp_path, case):
    server = _server(tmp_path)
    server._persistent_backend = case == "persistent"
    server._owned.add("thread")
    server._note_turn("thread", "cut")
    writes = []

    async def read():
        if case == "replaced":
            server._process = None
        if case == "cancel":
            raise asyncio.CancelledError
        if case == "failed":
            raise OSError
        return b""

    server._process = SimpleNamespace(stdout=SimpleNamespace(readline=read))
    if case != "crash":
        server.capture_shutdown(lambda: writes.append(server.shutdown_turns()))
    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await server._read_loop()
    else:
        await server._read_loop()
    if case == "stop":
        with pytest.raises(AppServerError, match="shutting down"):
            await server.interrupt("thread")
        assert writes == [{"thread": "cut"}]
    else:
        assert not writes


@pytest.mark.parametrize("status", ["completed", "failed", "unknown", None])
async def test_shutdown_does_not_revive_a_finish_or_requested_stop(tmp_path, status):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._request = AsyncMock(side_effect=TimeoutError)
    server._owned.update({"early", "late", "done", "web", "waiting"})
    for thread in server.owned_threads():
        server._note_turn(thread, "cut")
    with pytest.raises(TimeoutError):
        await server.interrupt("early")
    writes = []
    server.capture_shutdown(lambda: writes.append(server.shutdown_turns()))
    with pytest.raises(TimeoutError):
        await server.interrupt("late")
    with pytest.raises(TimeoutError):
        await server._cut_off_web_only_thread(
            "web", {"turns": [{"id": "cut", "status": "inProgress"}]}
        )
    server._notification(
        "turn/completed",
        {
            "threadId": "done",
            "turn": {"id": "cut", "status": status},
        },
    )
    server.blocking_interaction = lambda thread: thread == "waiting"
    server.capture_shutdown()
    await _reader_eof(server)
    assert writes == [{}]


@pytest.mark.parametrize("status", ["completed", "failed", "unknown", None, "interrupted"])
@pytest.mark.parametrize("wait", [False, True])
async def test_completion_before_start_reply_wins_at_shutdown(tmp_path, status, wait):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    server._loaded.add("thread-1")
    writes = []
    started = {"threadId": "thread-1", "turn": {"id": "cut"}}

    async def request(method, params):
        assert method == "turn/start"
        server._notification("turn/started", started)
        server._notification(
            "turn/completed",
            {"threadId": "thread-1", "turn": {"id": "older", "status": "completed"}},
        )
        assert server.active_turn("thread-1") == "cut"
        server.capture_shutdown(lambda: writes.append(server.shutdown_turns()))
        if wait:
            # A second observer can already be waiting and consume the completion.
            observer = asyncio.get_running_loop().create_future()
            server._turn_waiters["cut"] = observer
        turn = {"id": "cut"}
        if status is not None:
            turn["status"] = status
        server._notification("turn/completed", {"threadId": "thread-1", "turn": turn})
        if wait:
            assert observer.result() == turn
        await _reader_eof(server)
        assert writes == [{}]
        return started

    server._request = AsyncMock(side_effect=request)
    result = await asyncio.wait_for(server.start_turn("thread-1", "go", wait=wait), 1)
    assert result.accepted == (not wait or status == "completed")
    assert server.active_turn("thread-1") is None
    assert server.shutdown_turns() == ({"thread-1": "cut"} if status == "interrupted" else {})
    assert writes == [{}, server.shutdown_turns()]
