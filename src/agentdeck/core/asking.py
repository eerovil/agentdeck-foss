"""The runner's private link, for what is done at once and is not worth a row: stop, permissions,
programs kept ready, and stops of what chats left running.

It speaks as today's runtime does, on a socket of its own beside it, so the callers stay as they
are. Nothing here sends a message to a chat or starts one: those go through the door. A request
that finds no runner was not done; one whose answer is lost may have been.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import chat_scopes, containers, live_prototype
from ..providers.delivery import DeliverResult
from ..runtime_socket import EVENT_LOOP, runner_socket_path, runtime_socket_path
from ..saving import ANY_NUMBER, Statement, Step
from ..session_secrets import (
    SecretRuntimeError,
    issue_runtime_secret,
    revoke_runtime_secret,
    secret_notice,
)
from .records import CODEX_SWITCHES

if TYPE_CHECKING:
    from .codex_chats import CodexChats
    from .runner import Runner

log = logging.getLogger(__name__)

OPEN_AGAIN_S = 10.0
BUSY = "a chat is being given a message"
MOVED_ON = "The chat has moved on since: nothing was stopped."


class NoStops:
    """Programs that chats left running are not stopped while a chat is given a message, and no
    chat is given one during a stop."""

    def __init__(self) -> None:
        self._stops = asyncio.Lock()
        self._given = 0

    @contextlib.asynccontextmanager
    async def giving(self) -> AsyncIterator[None]:
        async with self._stops:
            self._given += 1
        try:
            yield
        finally:
            self._given -= 1

    async def stopping(self, stop: Callable[[], Awaitable[Any]]) -> Any:
        async with self._stops:
            if self._given:
                raise RuntimeError(BUSY)
            return await stop()


class _Server(uvicorn.Server):
    def capture_signals(self):
        return contextlib.nullcontext()  # the runner has its own way to end


async def serve(runner: Runner, *, scopes: Path | None = None) -> None:
    """Answer until cancelled. ``scopes`` is the ledger of the programs that chats start; None
    turns their stops off, as today's setting does."""
    app = _app(runner, scopes)
    while True:
        try:
            await _serve(app, runner_socket_path())
        except OSError:
            # Messages go on without the link.
            log.exception("the private link does not open; trying again soon")
        await asyncio.sleep(OPEN_AGAIN_S)


async def _serve(app: Starlette, path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        os.chmod(path, 0o600)  # before it listens, so nobody else got in
        config = uvicorn.Config(
            app,
            lifespan="off",
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=1,
            loop=EVENT_LOOP,
        )
        await _Server(config).serve(sockets=[listener])
    finally:
        listener.close()
        path.unlink(missing_ok=True)


def _app(runner: Runner, scopes: Path | None) -> Starlette:
    views = live_prototype.Views()
    switching = asyncio.Lock()

    def host(request: Request):
        program = "codex" if request.url.path.startswith("/codex/") else "claude_code"
        return runner.hosts[f"{program}:{request.path_params['label']}"]

    async def told(request: Request, key: str, done: Awaitable[Any]) -> dict:
        """The answer, once the chat's record shows what was done."""
        result = await done
        await runner._write_chats(host(request).account.key, host(request), {key})
        return asdict(result)

    private, stopping = asyncio.Lock(), asyncio.Lock()

    async def private_answer(request: Request, body: dict) -> dict:
        # Codex writes tool results to the rollout, including isSecret answers.
        # Give it one-use tickets instead. No request or error text in the log.
        connection, key = host(request), body["key"]
        async with private, runner.no_stops.giving():
            box = connection._client.interaction(key)
            answers = body["answers"]
            if (
                not box
                or box.id != body["interaction_id"]
                or box.dismissible
                or not any(q.secret for q in box.questions)
                or set(answers) != {q.id for q in box.questions}
            ):
                return asdict(DeliverResult(False, "rejected", "Question changed"))
            tickets = []
            try:
                for index, q in enumerate(box.questions, 1):
                    if q.secret:
                        notices = []
                        for number, value in enumerate(answers[q.id], 1):
                            ticket = await issue_runtime_secret(
                                runtime_socket_path(),
                                session_key=f"{connection.account.key}:{key}",
                                action_id=uuid.uuid4().hex,
                                name=f"ANSWER_{index}_{number}",
                                value=value,
                                one_shot=True,
                            )
                            tickets.append(ticket.ticket)
                            notices.append(secret_notice(ticket.name, ticket.ticket))
                        answers[q.id] = notices
                result = await connection.answer(
                    key, box.id, answers=answers, decision=body["decision"]
                )
                if result.accepted:
                    tickets.clear()
                    await runner._write_chats(connection.account.key, connection, {key})
                return asdict(result)
            except SecretRuntimeError:
                return asdict(DeliverResult(False, "rejected", "Secret storage unavailable"))
            except Exception:
                tickets.clear()  # a write may have reached Codex
                return asdict(DeliverResult(False, "uncertain", "Answer delivery not known"))
            finally:
                for ticket_id in tickets:
                    with contextlib.suppress(SecretRuntimeError):
                        await revoke_runtime_secret(runtime_socket_path(), ticket_id)

    async def workers(request: Request, _: dict) -> dict:
        return host(request).snapshot()

    async def interrupt(request: Request, body: dict) -> dict:
        key, connection = body["key"], host(request)

        def moved() -> bool:
            now = connection.snapshot_of([key]).get(key, {})
            names = ("session_id", "turn_open_at")
            return any(name in body and body[name] != now.get(name) for name in names)

        async def note(stopped: int) -> None:
            said = (
                "UPDATE core_chats SET stopped_by_person = ? WHERE account = ? AND worker_key = ?"
            )
            of = (stopped, connection.account.key, key)
            await runner._save(Step((Statement(said, of, ANY_NUMBER),), durable=True))

        refused = {"accepted": False, "action": "rejected", "reason": MOVED_ON}
        async with stopping:
            if moved():
                return refused
            # Saved first: whatever wakes chats must know that a person stopped this one.
            await note(1)
            if moved():  # the turn ended while that was saved: the next one was not stopped
                await note(0)
                return refused
            return await told(request, key, connection.interrupt(key))

    async def bypass(request: Request, body: dict) -> dict:
        done = host(request).set_bypass_permissions(body["key"], body["enabled"])
        return await told(request, body["key"], done)

    async def codex_switch(request: Request, body: dict) -> dict:
        name = request.url.path.rpartition("/")[2].replace("-", "_")
        async with switching:
            done = switch(runner, host(request), name, body["key"], body["enabled"])
            return await told(request, body["key"], done)

    async def codex_model(request: Request, body: dict) -> dict:
        key = body.pop("key")
        return await told(request, key, host(request).set_model(key, **body))

    async def keep_warm(request: Request, body: dict) -> dict:
        async with runner.no_stops.giving():
            result = await host(request).deliver(
                body["key"],
                body["message"],
                delivery_id=body["delivery_id"],
                expected_session_id=body["expected_session_id"],
                expected_last_result_at=body["expected_last_result_at"],
                delegated=False,
                automated=True,
                keep_warm=True,
            )
        return asdict(result)

    async def spare(request: Request, body: dict) -> dict:
        if request.method == "DELETE":
            return {"state": await host(request).drop_spare(request.query_params["shape"])}
        wanted = {name: body.get(name) for name in ("session_token", "cwd", "model", "effort")}
        role = body.get("role")
        state = await host(request).prepare_spare(body["shape"], body["key"], **wanted, role=role)
        return {"state": state}

    async def wake(request: Request, body: dict) -> dict:
        # A caller that goes away does not cut a start in half.
        return {"state": await asyncio.shield(host(request).wake(body["key"]))}

    async def block(_: Request, body: dict) -> dict:
        if (connection := runner.hosts.get(body["account_key"])) is None:
            raise LookupError("this account is not ready yet")
        said = {name: body[name] for name in ("session_token", "tool_name", "tool_input", "reason")}
        block_id, refusal = await connection.report_block(body["key"], **said)
        return {"id": block_id, "reason": refusal}

    async def block_answer(request: Request, _: dict) -> dict:
        asked = request.query_params
        if (connection := runner.hosts.get(asked["account_key"])) is None:
            raise LookupError("this account is not ready yet")
        within = max(0.0, float(asked.get("wait", 25.0)))
        block_id = request.path_params["block"]
        return {"state": await connection.wait_block(asked["key"], block_id, timeout_s=within)}

    async def scope_list(_: Request, __: dict) -> dict:
        if scopes is None:
            return {"enabled": False, "scopes": []}
        try:
            held = chat_scopes.claims(runner.all_hosts())
            base = chat_scopes.own_user_root()
            found = await asyncio.to_thread(chat_scopes.list_scopes, held, scopes, base=base)
        except RuntimeError as exc:
            return {"enabled": True, "error": str(exc), "scopes": []}
        return {"enabled": True, "scopes": [scope.payload() for scope in found]}

    async def scope_stop(_: Request, body: dict) -> dict:
        if scopes is None:
            return {"stopped": False, "reason": "chat scope stops are off on this deck"}
        body["pids"] = [(int(pid), str(start)) for pid, start in body["pids"]]
        try:
            return await chat_scopes.runtime_stop(
                runner.all_hosts(), scopes, chat_scopes.StopRequest(**body),
                serialized=runner.no_stops.stopping, base=chat_scopes.own_user_root(), views=views,
            )  # fmt: skip
        except RuntimeError as exc:
            return {"stopped": False, "reason": str(exc)}

    async def container_stop(_: Request, body: dict) -> dict:
        if scopes is None:
            return {"stopped": False, "reason": "container stops are off on this deck"}
        try:
            return await runner.no_stops.stopping(
                lambda: containers.runtime_stop(runner.all_hosts(), **body)
            )
        except RuntimeError as exc:
            return {"stopped": False, "reason": str(exc)}

    async def viewed(_: Request, body: dict) -> dict:
        async with views.lock:
            return {"recorded": views.record(body["chat_key"])}

    of, codex = "/claude/accounts/{label}", "/codex/accounts/{label}"
    return Starlette(
        routes=[
            _route(f"{of}/workers", workers, "GET"),
            _route(f"{of}/interrupt", interrupt),
            _route(f"{of}/bypass-permissions", bypass),
            _route(f"{of}/keep-warm", keep_warm),
            _route(f"{of}/spare", spare, "POST", "DELETE"),
            _route(f"{of}/wake", wake),
            _route(f"{codex}/interrupt", interrupt),
            _route(f"{codex}/private-answer", private_answer),
            _route(f"{codex}/model", codex_model),
            _route(f"{codex}/permission-prompts", codex_switch),
            _route(f"{codex}/bypass-permissions", codex_switch),
            _route("/claude/blocks", block),
            _route("/claude/blocks/{block}", block_answer, "GET"),
            _route("/chat-scopes", scope_list, "GET"),
            _route("/chat-scopes/stop", scope_stop),
            _route("/containers/stop", container_stop),
            _route("/live-prototypes/viewed", viewed),
        ]
    )


async def switch(
    runner: Runner, host: CodexChats, name: str, thread: str, enabled: bool
) -> DeliverResult:
    """Change a Codex chat's permission switch. Its row holds what switching off puts back, so it
    is saved before Codex is asked to switch on, and goes only after Codex has switched off."""
    session = f"{host.account.key}:{thread}"

    def row(of: str) -> list:
        table, before = CODEX_SWITCHES[of]
        return runner.saver.read(f"SELECT {before} FROM {table} WHERE session_key = ?", (session,))

    was = await asyncio.to_thread(row, name)
    if name == "permission_prompts" and await asyncio.to_thread(row, "bypass_permissions"):
        return DeliverResult(False, "rejected", "switch off Bypass permissions first")
    if enabled == bool(was):
        return DeliverResult(True, "set")
    table, column = CODEX_SWITCHES[name]
    away = Statement(f"DELETE FROM {table} WHERE session_key = ?", (session,), ANY_NUMBER)
    before = json.loads(was[0][0]) if was else await host.settings_now(thread, name)
    if before is None:
        return DeliverResult(False, "rejected", "Codex does not say how the chat is set up yet")
    if enabled:
        insert = f"INSERT INTO {table} (session_key, {column}, enabled_at) VALUES (?, ?, ?)"
        values = (session, json.dumps(before), datetime.now(UTC).isoformat())
        await runner._save(Step((Statement(insert, values, 1),), durable=True))
    done = await host.switch(thread, name, enabled, before)
    if done.accepted != enabled:
        await runner._save(Step((away,), durable=True))
    return done


def _route(path: str, does: Callable[[Request, dict], Awaitable[dict]], *methods: str) -> Route:
    async def endpoint(request: Request) -> JSONResponse:
        body = await request.json() if request.method == "POST" else {}
        body.pop("client_action_id", None)
        try:
            return JSONResponse(await does(request, body))
        except LookupError as exc:  # an account without a runner, or a field that is missing
            return JSONResponse({"detail": f"not here: {exc}"}, 503)

    return Route(path, endpoint, methods=list(methods or ("POST",)))
