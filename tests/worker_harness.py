"""A `ClaudeWorkerHost` over a fake `claude` child process, for the worker tests.

`KeyedWorkerHarness` adds the write count, a hook that fires at the moment of the child
write, and a reload from disk, which the receipt tests need.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from told_texts import SHELF

from agentdeck.models import Account
from agentdeck.providers.claude_code.worker import ClaudeWorkerHost
from agentdeck.providers.claude_code.worker_client import ClaudeWorkerClient, _entry
from agentdeck.providers.codex.runtime_client import CodexRuntimeClient

# --- Claude: a fake `claude` child process ---------------------------------


class FakeStdin:
    def __init__(self):
        self.lines: list[dict] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.lines.append(json.loads(data))

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class FakeStdout:
    def __init__(self):
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def emit(self, event: dict) -> None:
        self.queue.put_nowait(json.dumps(event).encode() + b"\n")

    async def readline(self) -> bytes:
        return await self.queue.get()


class FakeProcess:
    def __init__(self):
        self.returncode: int | None = None
        self.stdin = FakeStdin()
        self.stdout = FakeStdout()

    def terminate(self) -> None:
        self.returncode = 0
        self.stdout.queue.put_nowait(b"")

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else 0


def claude_host(tmp_path: Path, **kwargs) -> tuple[ClaudeWorkerHost, list]:
    spawned: list[dict] = []

    async def factory(*args, **fkwargs):
        process = FakeProcess()
        spawned.append({"args": args, "kwargs": fkwargs, "process": process})
        session_id = f"sid-auto-{len(spawned)}"
        asyncio.get_running_loop().call_soon(
            process.stdout.emit,
            {"type": "system", "subtype": "init", "session_id": session_id},
        )
        return process

    host = ClaudeWorkerHost(
        Account("claude_code:test", "claude_code", "test", tmp_path / "cfg"),
        state_dir=tmp_path / "state",
        process_factory=factory,
        **{"shelf": SHELF, **kwargs},
    )
    return host, spawned


def leave_command_running(tmp_path: Path, session_id: str, *, started_ago: float = 0.0) -> None:
    """The transcript of a chat that ended its turn with one background command running."""
    path = tmp_path / "cfg" / "projects" / "project" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    at = datetime.fromtimestamp(time.time() + 1 - started_ago, UTC).isoformat()
    call = {"type": "tool_use", "id": "toolu_1", "name": "Bash",
            "input": {"command": "make film", "description": "Review the film"}}
    lines = [
        {"type": "assistant", "message": {"role": "assistant", "content": [call]}},
        {"type": "user", "timestamp": at, "toolUseResult": {"backgroundTaskId": "bfilm1"},
         "message": {"role": "user",
                     "content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


# --- the harness the receipt tests drive -----------------------------------


@dataclass
class KeyedWorkerHarness:
    """One host behind the vocabulary the receipt tests need."""

    host: ClaudeWorkerHost
    cwd: str
    #: Messages this host has actually written to its child, in order.
    writes: list[str]
    #: Callables invoked immediately before each write is recorded.
    write_hooks: list[Callable[[], None]] = field(default_factory=list)
    #: Rebuild the host from its persisted state, as a runtime restart would.
    _reload: Callable[[], ClaudeWorkerHost] = None  # type: ignore[assignment]

    def record(self, key: str) -> Any:
        """The durable worker record for ``key``."""
        return self.host._records[key]

    def receipts(self, key: str) -> dict[str, dict]:
        return self.record(key).deliveries

    def persisted_receipts(self, key: str) -> dict[str, dict]:
        """The receipts as currently written to disk, not as held in memory."""
        state = json.loads(self.host._state_path.read_text())
        for worker in state["workers"]:
            if worker["key"] == key:
                return worker["deliveries"]
        return {}

    def reload(self) -> ClaudeWorkerHost:
        self.host = self._reload()
        return self.host

    async def stop(self) -> None:
        """Shut the host down as a stop of its program would."""
        await self.host.stop()


def claude_harness(tmp_path: Path) -> KeyedWorkerHarness:
    writes: list[str] = []
    hooks: list[Callable[[], None]] = []

    class HookedStdin(FakeStdin):
        def write(self, data: bytes) -> None:
            for hook in hooks:
                hook()
            payload = json.loads(data)
            content = payload.get("message", {}).get("content") or [{}]
            writes.append(content[0].get("text", ""))
            self.lines.append(payload)

    def make_host() -> ClaudeWorkerHost:
        spawned: list[FakeProcess] = []

        async def factory(*args, **kwargs):
            process = FakeProcess()
            process.stdin = HookedStdin()
            spawned.append(process)
            session_id = f"sid-auto-{len(spawned)}"
            asyncio.get_running_loop().call_soon(
                process.stdout.emit,
                {"type": "system", "subtype": "init", "session_id": session_id},
            )
            return process

        return ClaudeWorkerHost(
            Account("claude_code:test", "claude_code", "test", tmp_path / "cfg"),
            state_dir=tmp_path / "state",
            process_factory=factory,
            shelf=SHELF,
        )

    return KeyedWorkerHarness(
        host=make_host(),
        cwd=str(tmp_path),
        writes=writes,
        write_hooks=hooks,
        _reload=make_host,
    )


class SeenClaude(ClaudeWorkerClient):
    """The web's Claude client, seeing ``workers`` as the runner last saved them."""

    def __init__(self, account, workers=None, *, can=(), **also):
        super().__init__(account, **also)
        self.workers, self.can = workers or {}, can

    async def refresh(self) -> bool:
        self._owned = {
            worker["session_id"]: _entry(key, worker) for key, worker in self.workers.items()
        }
        self._live_workers = sum(bool(worker.get("live")) for worker in self.workers.values())
        self._capabilities = frozenset(self.can)
        self.available = self.answered = True
        return True


class SeenCodex(CodexRuntimeClient):
    """The same for Codex: ``threads`` by their id."""

    def __init__(self, account, threads=None, **also):
        super().__init__(account, **also)
        self.threads = threads or {}

    @property
    def _base(self) -> str:
        return f"/codex/accounts/{self.account.label}"

    async def refresh(self) -> set[str]:
        before, self._state = self._state, {key: dict(row) for key, row in self.threads.items()}
        changed = {k for k in before.keys() | self._state if before.get(k) != self._state.get(k)}
        for thread in changed:
            self._on_change(thread)
        return changed
