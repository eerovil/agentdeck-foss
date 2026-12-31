"""Codex chats go on while the core restarts: the ten situations of #6670, one test each.

``Service`` stands in for ``codex app-server --listen``. It speaks WebSocket on a real
socket and outlives its callers; the shapes are those Codex 0.180.0 sent on 29 Dec 2026.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from told_texts import SHELF
from websockets.asyncio.server import unix_serve

from agentdeck.models import Account
from agentdeck.providers.codex import appserver
from agentdeck.providers.codex.appserver import AppServerError, CodexAppServer

GUARD_S = 10


async def until(ready):
    async with asyncio.timeout(GUARD_S):
        while not ready():
            await asyncio.sleep(0.005)


class Service:
    def __init__(self, root):
        self.root = root
        # A socket's path has a length limit that pytest's own folders pass.
        self.folder = tempfile.TemporaryDirectory(prefix="ad-", dir="/tmp")
        self.path = Path(self.folder.name) / "control.sock"
        self.version = "0.180.0"
        self.turns: dict[str, list[dict]] = {}
        self.waiting: dict[int, dict] = {}
        self.sent: list[tuple[str, dict]] = []
        self.answers: list[dict] = []
        self.silent: set[str] = set()  # does it, never says yes
        self.callers: set = set()
        self.joined: dict[str, set] = {}
        self.lists_turns = True
        self.on_resume = lambda _thread: None
        self._server = None

    async def start(self):
        self._server = await unix_serve(self._serve, str(self.path), compression=None)

    async def crash(self):
        """The service dies: its running turns and open questions die with it."""
        self._server.close()
        for caller in list(self.callers):
            caller.transport.abort()
        await self._server.wait_closed()
        self.path.unlink(missing_ok=True)
        self.waiting.clear()
        self.joined.clear()
        for turns in self.turns.values():
            for turn in turns:
                if turn["status"] == "inProgress":
                    turn["status"] = "interrupted"

    async def _serve(self, socket):
        self.callers.add(socket)
        try:
            async for raw in socket:
                message = json.loads(raw)
                if "method" not in message:
                    self.answers.append(message)
                    asked = self.waiting.pop(message["id"], None)
                    if asked is not None:
                        params = {"threadId": asked["params"]["threadId"]}
                        await self.tell(
                            "serverRequest/resolved", {**params, "requestId": message["id"]}
                        )
                elif "id" in message:
                    method, params = message["method"], message["params"]
                    self.sent.append((method, params))
                    result = self._answer(socket, method, params)
                    if method in self.silent:
                        continue
                    await socket.send(json.dumps({"id": message["id"], "result": result}))
                    if method == "thread/resume":
                        for asked in self.waiting.values():
                            if asked["params"]["threadId"] == params["threadId"]:
                                await socket.send(json.dumps(asked))
        finally:
            self.callers.discard(socket)

    def _answer(self, socket, method, params):
        thread = params.get("threadId")
        if method == "initialize":
            return {"userAgent": f"agentdeck/{self.version} (Fedora 45.0.0; x86_64)"}
        if method == "thread/list":
            return {"data": [self.thread(name) for name in self.turns]}
        if method == "thread/resume":
            self.joined.setdefault(thread, set()).add(socket)
            turns = list(self.turns[thread]) if self.lists_turns else []
            result = {"thread": self.thread(thread) | {"turns": turns}}
            self.on_resume(thread)
            return result
        if method == "thread/turns/list":
            return {"data": self.turns[thread][::-1][: params["limit"]]}
        if method == "turn/start":
            return {"turn": self.begin(thread)}
        return {}

    def thread(self, name):
        busy = any(turn["status"] == "inProgress" for turn in self.turns[name])
        status = {"type": "active", "activeFlags": []} if busy else {"type": "idle"}
        return {"id": name, "path": str(self.rollout(name)), "status": status}

    def rollout(self, name):
        path = self.root / "sessions" / f"rollout-{name}.jsonl"
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            head = {"type": "session_meta", "payload": {"originator": "agentdeck"}}
            path.write_text(json.dumps(head) + "\n")
        return path

    def begin(self, name):
        turns = self.turns.setdefault(name, [])
        turn = {"id": f"{name}-turn-{len(turns) + 1}", "status": "inProgress", "items": []}
        turns.append(turn)
        return turn

    def end(self, name, status="completed"):
        self.turns[name][-1].update(status=status, completedAt=int(time.time()))
        return {"threadId": name, "turn": self.turns[name][-1]}

    def ask(self, name, number=7):
        params = {
            "threadId": name,
            "turnId": self.turns[name][-1]["id"],
            "itemId": f"item-{number}",
            "questions": [{"id": "q", "header": "H", "question": "Which?", "options": []}],
        }
        self.waiting[number] = {
            "id": number, "method": "item/tool/requestUserInput", "params": params,
        }
        return self.waiting[number]

    async def tell(self, method, params):
        for caller in list(self.callers):
            await caller.send(json.dumps({"method": method, "params": params}))

    async def tell_request(self, request):
        for caller in list(self.callers):
            await caller.send(json.dumps(request))

    def count(self, method):
        return sum(name == method for name, _ in self.sent)


@pytest_asyncio.fixture(loop_scope="session")
async def service(tmp_path, monkeypatch):
    monkeypatch.setattr(appserver, "RECONNECT_FIRST_S", 0.01)
    monkeypatch.setattr(appserver, "APP_SERVER_SOCKET_WAIT_S", 2.0)
    root = tmp_path / "home"
    root.mkdir()
    service = Service(root)
    await service.start()
    yield service
    await service.crash()
    service.folder.cleanup()


@pytest_asyncio.fixture(loop_scope="session")
async def core(service, monkeypatch):
    """``core()`` is a new core process's connection to the same, still running service."""
    made = []
    monkeypatch.setattr(
        CodexAppServer,
        "_backend_identity",
        lambda _self: ("codex-test.service", service.path),
    )
    monkeypatch.setattr(
        CodexAppServer, "_ensure_persistent_backend", AsyncMock(return_value=service.path)
    )
    monkeypatch.setattr(
        CodexAppServer, "_backend_version_stale", AsyncMock(return_value=False)
    )

    async def connect(**options):
        account = Account("codex:main", "codex", "main", service.root)
        client = CodexAppServer(account, persistent_backend=True, **options, shelf=SHELF)
        made.append(client)
        await client.start()
        return client

    yield connect
    # One left open would connect again, to the next test's service.
    for client in made:
        await client.stop()


async def test_s1_a_long_chat_whose_turns_codex_leaves_out_still_works_on(service, core):
    turn = service.begin("chat")["id"]
    service.lists_turns = False
    new = await core()
    assert new.active_turn("chat") == turn


async def test_s7_a_turn_that_ends_as_the_core_joins_again_shows_as_ended(service, core):
    service.begin("chat")
    client = await core()
    answer = service._answer

    def ends_first(socket, method, params):
        if method == "thread/resume":
            service.end("chat")
        return answer(socket, method, params)

    service._answer = ends_first
    for caller in list(service.callers):
        caller.transport.abort()
    await until(lambda: client.active_turn("chat") is None)
    assert client.last_result("chat")[1] == "completed"


@pytest.mark.parametrize("listed", ["running", "ended"])
async def test_s1_a_turn_that_ends_while_the_core_joins_it_is_not_shown_as_working(
    service, core, listed
):
    service.begin("chat")
    loop = asyncio.get_running_loop()
    ended = []

    async def tell():
        await service.tell("turn/completed", service.end("chat"))

    def end(_thread):
        if listed == "ended":
            service.end("chat")
        ended.append(loop.create_task(tell()))

    service.on_resume = end
    new = await core()
    await until(lambda: new.last_result("chat"))
    assert new.active_turn("chat") is None
    assert new.thread_status("chat") == "idle"


async def test_s2_a_waiting_question_is_still_there_and_answered_once(service, core):
    service.begin("chat")
    old = await core()
    await service.tell_request(service.ask("chat"))
    await until(lambda: old.interaction("chat"))
    before = old.interaction("chat")
    await old.stop()

    new = await core()
    await until(lambda: new.interaction("chat"))
    assert new.interaction("chat") == before
    assert not {"turn/start", "turn/steer"} & {name for name, _ in service.sent}

    first, second = await asyncio.gather(
        *(new.answer("chat", before.id, answers={"q": [text]}) for text in ("red", "blue"))
    )
    assert (first.accepted, second.accepted) == (True, False)
    await until(lambda: service.answers)
    assert service.answers == [{"id": 7, "result": {"answers": {"q": {"answers": ["red"]}}}}]
    assert new.interaction("chat") is None


async def test_s3_a_question_asked_while_the_core_is_away_shows_when_it_is_back(service, core):
    service.begin("chat")
    old = await core()
    await old.stop()
    service.ask("chat")

    new = await core()
    await until(lambda: new.interaction("chat"))
    assert new.interaction("chat").questions[0].prompt == "Which?"


@pytest.mark.parametrize("arrived", [True, False])
async def test_s6_an_answer_given_as_the_core_goes_away_counts_once(service, core, arrived):
    service.begin("chat")
    old = await core()
    await service.tell_request(service.ask("chat"))
    await until(lambda: old.interaction("chat"))
    box = old.interaction("chat").id
    if arrived:
        await old.answer("chat", box, answers={"q": ["red"]})
        await until(lambda: service.answers)
    await old.stop()
    if not arrived:
        with pytest.raises(AppServerError):
            await old.answer("chat", box, answers={"q": ["red"]})

    new = await core()
    # The question comes right after the chat is joined: ask once more to be past it.
    await new._request("thread/turns/list", {"threadId": "chat", "limit": 1})
    assert (new.interaction("chat") is None) is arrived
    again = await new.answer("chat", box, answers={"q": ["blue"]})
    assert again.accepted is not arrived
    await until(lambda: service.answers)
    assert len(service.answers) == 1


async def test_s7_a_crash_of_the_service_ends_its_turns_and_the_core_comes_back(
    service, core
):
    service.turns["chat"] = []
    client = await core()
    await client.queue_turn("chat", "one")
    waiting = asyncio.create_task(client.wait_for_thread("chat"))
    await service.tell_request(service.ask("chat"))
    await until(lambda: client.interaction("chat"))

    await service.crash()
    await service.start()

    result = await asyncio.wait_for(waiting, GUARD_S)
    assert (result.accepted, result.reason) == (False, "turn interrupted")
    assert client.active_turn("chat") is None
    assert client.interaction("chat") is None
    assert client.last_result("chat")[1] == "interrupted"
    assert (await client.queue_turn("chat", "two")).accepted
    assert client.active_turn("chat") == "chat-turn-2"


@pytest.mark.parametrize("ended", [False, True])
async def test_s7_a_broken_connection_alone_loses_nothing(service, core, ended):
    turn = service.begin("chat")["id"]
    client = await core()
    waiting = asyncio.create_task(client.wait_for_thread("chat"))
    service.silent.add("turn/steer")
    message = asyncio.create_task(client.queue_turn("chat", "in flight"))
    await until(lambda: service.count("turn/steer"))
    if ended:
        service.end("chat")
    for caller in list(service.callers):
        caller.transport.abort()

    with pytest.raises(AppServerError) as unknown:
        await message
    assert unknown.value.rpc_error is None  # not a refusal, so nobody sends it again
    await until(lambda: service.count("initialize") == 2)
    if not ended:
        await until(lambda: service.count("thread/resume") == 2)
        await asyncio.sleep(0.02)
        assert client.active_turn("chat") == turn
        await service.tell("turn/completed", service.end("chat"))
    assert (await asyncio.wait_for(waiting, GUARD_S)).accepted
    assert service.count("turn/steer") == 1
    assert service.count("turn/start") == 0


@pytest.mark.parametrize("meanwhile", ["ended", "crashed", "went on"])
async def test_s7_a_message_answered_during_a_break_starts_no_turn(service, core, meanwhile):
    turn = service.begin("chat")["id"]
    client = await core()
    assert (await client.queue_turn("chat", "hello")).accepted
    written = {"id": "m", "type": "userMessage", "clientId": appserver.STEERED_CLIENT_ID}
    await service.tell("item/started", {"threadId": "chat", "turnId": turn, "item": written})
    await until(lambda: "chat" in client._unread_steers)

    # What would have cleared the mark is told to nobody.
    if meanwhile == "crashed":
        await service.crash()
        await service.start()
    else:
        if meanwhile == "ended":
            service.end("chat")
        for caller in list(service.callers):
            caller.transport.abort()
    if meanwhile == "went on":
        await until(lambda: service.count("thread/resume") == 2 and service.joined["chat"])
        await asyncio.sleep(0.02)
        assert client.active_turn("chat") == turn
        await service.tell("turn/completed", service.end("chat"))
    await until(lambda: client.last_result("chat") is not None)
    await asyncio.sleep(0.05)

    assert service.count("turn/start") == 0
    assert client.active_turn("chat") is None


async def test_s7_a_stopped_core_does_not_connect_again(service, core):
    client = await core()
    await client.stop()
    await asyncio.sleep(0.05)
    assert service.count("initialize") == 1


async def test_s8_an_outdated_service_works_on_and_is_replaced_when_quiet(
    service, core, monkeypatch
):
    service.begin("busy")
    service.turns["chat"] = []
    client = await core()
    client._backend_env_stale = True
    stopped = []

    async def systemctl(*command, **_options):
        stopped.append(command)
        await service.crash()
        await service.start()
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", systemctl)

    assert (await client.queue_turn("chat", "one")).accepted
    assert stopped == []
    for name in ("chat", "busy"):
        await service.tell("turn/completed", service.end(name))
        await until(lambda name=name: client.active_turn(name) is None)
        if name == "chat":
            await service.tell_request(service.ask("busy"))  # waiting for a person counts
            await until(lambda: client.interaction("busy"))
            assert (await client.queue_turn("chat", "two")).accepted
            assert stopped == []
            await service.tell("turn/completed", service.end("chat"))
            await until(lambda: client.active_turn("chat") is None)

    assert (await client.queue_turn("chat", "three")).accepted
    assert stopped == [("systemctl", "--user", "stop", "codex-test.service")]
    # The new service had to load the chat before it could take the message.
    assert [name for name, _ in service.sent][-2:] == ["thread/resume", "turn/start"]


@pytest.mark.parametrize(
    ("running", "stale"), [("0.180.0", False), ("0.179.2", True), ("", False)]
)
async def test_s8_a_new_codex_version_makes_the_service_outdated(
    tmp_path, monkeypatch, running, stale
):
    codex = SimpleNamespace(communicate=AsyncMock(return_value=(b"codex-cli 0.180.0\n", None)))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=codex))
    client = CodexAppServer(Account("codex:main", "codex", "main", tmp_path), shelf=SHELF)
    hello = {"userAgent": f"agentdeck/{running} (Fedora 45.0.0; x86_64)"} if running else {}
    assert await client._backend_version_stale(hello, {}) is stale


async def test_s10_with_the_setting_off_a_left_over_service_is_stopped_first(
    tmp_path, monkeypatch
):
    calls = []

    async def spawn(*command, **_options):
        calls.append(command)
        return SimpleNamespace(wait=AsyncMock(return_value=0))

    async def child(*command, **_options):
        calls.append(command)
        raise OSError("enough")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    client = CodexAppServer(
        Account("codex:main", "codex", "main", tmp_path),
        persistent_backend=False,
        process_factory=child,
        shelf=SHELF,
    )
    socket = tmp_path / "run" / "control.sock"
    monkeypatch.setattr(client, "_backend_identity", lambda: ("codex-test.service", socket))
    for left_over in (False, True):
        calls.clear()
        if left_over:
            socket.parent.mkdir()
        with pytest.raises(AppServerError):
            await client.start()
        assert [command[0] for command in calls] == ["systemctl"] * left_over + ["codex"]
        assert calls[-1][-1] == "--stdio"
