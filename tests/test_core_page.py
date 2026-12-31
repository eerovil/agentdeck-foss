"""The chat page on the new core (#6692): sending, opening again, taking back, sending again."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from public_copy import private_feature
from test_core import Deck, deck, until  # noqa: F401 -- ``deck`` is a fixture
from test_core_door import PIXEL
from test_web import _client

from agentdeck import app, helpers, mac_runner, worker_limits
from agentdeck.action_context import client_action_context
from agentdeck.app import create_app
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, InjectConfig
from agentdeck.core import asking, records, runner
from agentdeck.core.connect import ClaudeChats
from agentdeck.core.door import Refused
from agentdeck.core.records import CANCELLED, NOT_KNOWN, NOT_SENT, READ
from agentdeck.core.runner import Runner
from agentdeck.memory_retry import DELAY
from agentdeck.models import IssueRef, TranscriptEvent
from agentdeck.providers import PROVIDERS
from agentdeck.providers.claude_code.worker import ClaudeWorkerHost
from agentdeck.providers.claude_code.worker_client import ClaudeWorkerClient
from agentdeck.providers.codex.runtime_client import CodexRuntimeClient
from agentdeck.runtime_socket import runner_socket_path
from agentdeck.saving import SaveError, Statement, Step
from agentdeck.scheduled_messages import ScheduledMessage
from agentdeck.session_secrets import IssuedSecret
from agentdeck.web import core_page, routes_actions
from agentdeck.web.core_page import BothPrograms, CoreMessages

KEY = "claude_code:test:s-c1"


class Page:
    """The deck's web part over a ``Deck``, with the person's presses. Its own event loop runs
    only inside a press, so that a test may wait for the disk as other processes do."""

    def __init__(self, core: Deck, runner: asyncio.Runner) -> None:
        self.deck, self.run = core, runner.run
        self.config = AppConfig(
            history=HistoryConfig(db_path=str(core.folder / "deck.db")),
            inject=InjectConfig(enabled=True),
            accounts=[
                AccountConfig(
                    provider="claude_code", label="test", config_dir=str(core.folder / "claude")
                )
            ],
        )

    def open(self) -> None:
        """Start the web part."""
        self.app = create_app(self.config)
        self.state = self.app.state.app_state
        self.injector = self.app.state.injector
        self.provider = PROVIDERS["claude_code"]
        (account,) = [one for one in self.app.state.accounts if one.label == "test"]
        self.client = self.provider.make_client(account, on_change=lambda *_: None)
        self.provider._workers[account.key] = self.client
        self.look()

    def look(self) -> None:
        """What the web part does by itself when the chats' rows moved."""
        self.run(self.client.probe())
        for session in self.run(self.provider.scan_sessions(self.client.account)):
            self.state.update_session(session)

    def ask(self, method: str, path: str, **also):
        headers = {"origin": "http://t", "hx-request": "true"} | also.pop("headers", {})

        async def ask():
            async with _client(self.app) as client:
                return await client.request(method, path, headers=headers, **also)

        return self.run(ask())

    def send(self, send_id: str, text: str = "hello", **data):
        return self.ask(
            "POST",
            f"/sessions/{KEY}/inject",
            data={"message": text} | data,
            headers={"x-agentdeck-action-id": send_id},
        )


@pytest.fixture
def page(deck):  # noqa: F811
    project = deck.folder / "claude" / "projects" / "fake"
    project.mkdir(parents=True)
    (project / "s-c1.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "u0",
                "cwd": str(deck.folder / "c1"),
                "timestamp": "2026-12-28T07:41:00Z",
                "message": {"role": "user", "content": "from before"},
            }
        )
        + "\n"
    )
    # The app names a chat itself, so the core's row takes that name.
    runner = asyncio.Runner()
    made = Page(deck, runner)
    provider = PROVIDERS["claude_code"]
    workers = dict(provider._workers)
    deck.chat()
    made.open()
    deck.name = made.state.chat_identity_key(KEY)
    deck.door.saver.save(
        Step((Statement("UPDATE core_chats SET id = ? WHERE id = 'c1'", (deck.name,), 1),))
    )
    yield made
    runner.close()
    provider.make_client = ClaudeWorkerClient
    PROVIDERS["codex"].make_client = CodexRuntimeClient
    provider._workers = workers


def test_a3_a4_the_same_press_twice_is_one_message(page):
    deck = page.deck  # noqa: F811
    deck.start()
    deck.stop()  # the runner has saved how the chat is, and is away now
    page.look()
    assert isinstance(page.injector, CoreMessages)
    sent = page.send("press-001")
    assert sent.status_code == 202, sent.text
    again = page.send("press-001")
    assert again.status_code == 202
    other = page.send("press-001", "other words")
    assert other.status_code == 403 and "another message" in other.text
    assert len(page.injector.status(KEY).items) == 1
    deck.start()
    deck.becomes("press-001", READ)
    assert deck.got() == ["hello"]
    # The line in the log is tied to the press by its id, whatever its words.
    given = deck.door.send_of("press-001").provider_id
    line = TranscriptEvent(7, "user", "message", "other words", message_ids=(given,))
    links = page.injector.observe_transcript(KEY, [line])
    assert links[7].client_action_id == "press-001"


def test_a11_a_page_settles_what_waited_too_long_without_a_runner(page):
    deck = page.deck  # noqa: F811
    deck.start()
    deck.stop()
    page.look()
    page.send("press-001")
    deck.door.saver.save(
        Step((Statement("UPDATE core_sends SET deadline_at = ?", (time.time() - 1,), 1),))
    )
    until(lambda: deck.state("press-001") == NOT_SENT)


@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("first", ["cut", "memory"])
def test_the_two_notices_of_one_memory_stop(page, monkeypatch, first, uncertain):
    """#6999: the cut-off notice carries the memory advice, so the retry behind it is cancelled.
    When the retry goes first the chat is told twice (accepted). Neither is ever sent again."""
    deck, room, made = page.deck, [], []  # noqa: F811
    saver, folder = deck.door.saver, deck.folder / "c1"
    retries, what_became = app.MemoryRetryService, runner.what_became
    oom_kill = AsyncMock(return_value=worker_limits.RESULT_OOM_KILL)
    scope = AsyncMock(return_value=("fake.scope", ["env"]))
    monkeypatch.setattr(ClaudeWorkerHost, "_memory_scope", scope)
    monkeypatch.setattr(worker_limits, "scope_result", oom_kill)
    monkeypatch.setattr(worker_limits, "clear_scope", AsyncMock())
    monkeypatch.setattr(ClaudeChats, "has_place", lambda *_, **__: bool(room))
    monkeypatch.setattr(runner, "TRY_AGAIN_EVERY_S", 0.05)
    monkeypatch.setattr(runner, "TRY_AGAIN_APART_S", 0.05)
    monkeypatch.setattr(core_page, "SETTLED_WITHIN_S", 0.05)
    monkeypatch.setattr(
        app, "MemoryRetryService", lambda *a, **k: made.append(retries(*a, **k)) or made[-1]
    )
    deck.workers[0]["role"] = "work"
    (deck.folder / "state/test.json").write_text(json.dumps({"workers": deck.workers}))
    page.open()
    page.state.add_issue(KEY, IssueRef("owner/repo", 358))
    deck.start()
    (folder / "go").unlink()
    deck.send("m1", "the job", deck.name)
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat(deck.name).working)
    deck.kill_programs()

    def stopped():
        page.look()
        return page.state.sessions[KEY].worker_exit_reason == worker_limits.EXIT_MEMORY_CAP

    until(stopped)
    (folder / "go").touch()
    assert made[0].reconcile() == 1
    until(lambda: records.sends(saver, "kind = 'wake-up'"))
    ((memory,),) = saver.read("SELECT id FROM scheduled_messages WHERE id LIKE 'memory-retry:%'")
    (wake_up,) = records.sends(saver, "kind = 'wake-up'")
    notices = {"cut": wake_up.id, "memory": memory}
    if uncertain:
        unsure = records.provider_id(notices[first])

        def lost_sight(host, key, given):
            return NOT_KNOWN if given == unsure else what_became(host, key, given)

        monkeypatch.setattr(runner, "what_became", lost_sight)
        (folder / "deaf").touch()  # nor does the log ever prove it

    def cut_goes():
        room.append(True)
        deck.becomes(wake_up.id, NOT_KNOWN if uncertain and first == "cut" else READ)

    def memory_comes_due():
        async def due():
            await page.app.state.scheduled_messages.dispatch_due(datetime.now(UTC) + 2 * DELAY)
            await asyncio.gather(*page.app.state.scheduled_messages._chat_tasks.values())

        page.look()
        page.run(due())

    steps = [cut_goes, memory_comes_due]
    for step in steps if first == "cut" else reversed(steps):
        step()
        until(lambda: len(deck.got()) > 1, "the first notice arrives")
        if uncertain:
            until((folder / "unheard").exists)
            (folder / "deaf").unlink(missing_ok=True)
        until(lambda: deck.door.chat(deck.name).working is False)
    memory_comes_due()  # looked at once more, and by a new runner too
    deck.stop()
    deck.start()
    deck.send("m2", "after it", deck.name)
    deck.becomes("m2", READ)

    job, *told, after = deck.got()
    assert (job, after) == ("the job", "after it")
    advice = ["one heavy run at a time" in text for text in told]
    cut = ["your program stopped by itself" in text for text in told]
    state = page.app.state.control_db.load_scheduled_message(memory).state
    if first == "cut":
        assert (cut, advice, state) == ([True], [True], "cancelled")
    else:
        assert (cut, advice, state) == ([False, True], [True, True], "delivered")
    if uncertain:
        assert deck.state(notices[first]) == NOT_KNOWN


@pytest.fixture
def linked(page, monkeypatch):
    """A page whose runner also answers on its private link."""
    sockets = os.environ["XDG_RUNTIME_DIR"]
    monkeypatch.setenv("AGENTDECK_CODEX_SOCKET", f"{sockets}/deck/today.sock")
    monkeypatch.setattr("test_core.Runner", partial(Runner, link=asking.serve))
    page.open()  # the page finds the link beside today's
    page.deck.start()
    until(runner_socket_path().exists)
    page.look()
    yield page
    page.run(page.client.stop())


def test_b4_a_picture_is_shown_while_it_waits_and_reaches_the_agent(page):
    deck = page.deck  # noqa: F811
    deck.start()
    deck.stop()
    page.look()
    sent = page.ask(
        "POST",
        f"/sessions/{KEY}/inject",
        data={"message": "look"},
        files={"images": ("a.png", PIXEL, "image/png")},
        headers={"x-agentdeck-action-id": "press-001"},
    )
    assert sent.status_code == 202, sent.text
    (item,) = page.injector.status(KEY).items
    shown = f"/sessions/{KEY}/pending-images/{item.id}/0"
    assert page.ask("GET", shown).content == PIXEL
    deck.start()
    deck.becomes("press-001", READ)
    assert json.loads((deck.folder / "c1/got").read_text())[1:] == ["look", 1]


def test_b9_a_secrets_value_is_saved_nowhere(page, monkeypatch):
    kept = {}

    async def issue(_socket, *, name, value, **_who):
        kept[name] = value
        return IssuedSecret("ticket-1", name)

    monkeypatch.setattr(routes_actions, "issue_runtime_secret", issue)
    deck = page.deck  # noqa: F811
    deck.start()
    page.look()
    sent = page.send("press-001", "/secret DB_PASSWORD hunter2")
    assert sent.status_code == 202, sent.text
    deck.becomes("press-001", READ)
    (told,) = deck.got("c1")
    assert "agentdeck secret-run ticket-1" in told
    assert kept == {"DB_PASSWORD": "hunter2"}
    assert "hunter2" not in told + sent.text
    assert not any(b"hunter2" in file.read_bytes() for file in deck.folder.glob("deck.db*"))


@private_feature(mac_runner)
def test_a_timed_message_and_a_mac_result_go_through_the_door_once(page):
    deck = page.deck  # noqa: F811
    deck.start()
    page.look()
    timed, db = page.app.state.scheduled_messages, page.app.state.control_db
    now = datetime.now(UTC)
    timed.schedule(ScheduledMessage("timed-1", deck.name, "wake up", now, now))

    async def due():
        await timed.dispatch_due(now)
        await asyncio.gather(*timed._chat_tasks.values())

    page.run(due())
    deck.becomes("timed-1", READ)
    page.run(due())
    assert db.load_scheduled_message("timed-1").state == "delivered"

    session = page.state.sessions[KEY]
    target = SimpleNamespace(account=page.client.account, session=session, provider=page.provider)
    result = mac_runner.parse_callback(
        {"run_id": "r1", "session_key": KEY, "outcome": "finished", "command": "date"}
    )
    for again in (False, True):
        told = page.run(
            mac_runner.deliver(result, control_db=db, injector=page.injector, target=target)
        )
        assert (told.delivered, told.duplicate) == (True, again), told.reason
    deck.becomes("mac-runner:r1", READ)
    first, second = deck.got("c1")
    assert first.startswith("wake up") and "date" in second


def test_b7_the_page_stops_the_turn_and_changes_permissions(linked):
    deck = linked.deck  # noqa: F811
    (deck.folder / "c1/go").unlink()
    linked.send("press-001")
    deck.becomes("press-001", READ)
    linked.look()
    assert linked.run(linked.client.set_bypass_permissions("s-c1", True)).accepted
    assert linked.client.bypass_permissions_on("s-c1")
    stopped = linked.run(linked.client.interrupt("s-c1"))
    assert stopped.accepted, stopped.reason
    until(lambda: deck.door.chat(deck.name).working is False)
    # The page still knows the turn that ended: one it has not heard of goes on.
    linked.look()
    deck.door.send("press-002", chat=deck.name, sender="deck", text="another")
    until(lambda: deck.door.chat(deck.name).working)
    assert not linked.run(linked.client.interrupt("s-c1")).accepted


def test_a_program_is_kept_ready_woken_and_kept_warm_over_the_link(linked):
    deck, client = linked.deck, linked.client  # noqa: F811
    linked.send("press-001")
    deck.becomes("press-001", READ)
    until(lambda: deck.door.chat(deck.name).working is False)
    linked.look()
    ping = partial(client.keep_warm, "s-c1", "ping", delivery_id="warm-1")
    assert [linked.run(ping()).accepted for _ in range(2)] == [True, True]
    until(lambda: deck.got("c1") == ["hello", "ping"])
    assert linked.run(client.wake_worker("s-c1")) == "live"
    folder = deck.folder / "spare"
    folder.mkdir()
    spare = {"session_token": "t-1", "cwd": str(folder), "model": None, "effort": None}
    assert linked.run(client.prepare_spare("chat", "w-new", **spare)) == "booted"
    assert linked.run(client.prepare_spare("chat", "w-new", **spare)) == "kept"
    assert linked.run(client.drop_spare("chat")) == "dropped"


def test_b1_the_page_starts_a_chat_and_waits_for_its_turn(linked):
    folder = linked.deck.folder / "new"
    folder.mkdir()
    provider, account = linked.provider, linked.client.account
    assert provider.can_start_session(account)

    async def start(text="begin"):
        with client_action_context("press-new"):
            return await provider.start_session(
                account, folder, text, timeout_s=5, session_token="token-1"
            )

    first = linked.run(start())
    assert first.accepted and first.session_id, first.reason
    assert linked.run(start()) == first, "the same press again"
    assert linked.run(start("other words")).reason == "client_action_conflict"
    waiting = linked.client.wait_for_turn(first.session_id, timeout_s=0.2)
    assert linked.run(waiting).reason == "The turn timed out"
    (folder / "go").touch()
    assert linked.run(linked.client.wait_for_turn(first.session_id, timeout_s=5)).accepted
    assert linked.deck.got("new") == ["begin"]


def test_b6_the_page_answers_a_question(linked):
    deck = linked.deck  # noqa: F811
    (deck.folder / "c1/ask").touch()
    linked.send("press-001")
    until(lambda: deck.door.chat(deck.name).question)
    linked.look()
    asked = linked.client.pending_interaction("s-c1")["id"]
    answer = partial(linked.client.answer, "s-c1", asked, decision=None)
    box = json.loads(deck.door.chat(deck.name).view)["open_questions"]
    said = {question["id"]: ["blue"] for question in box["questions"]}
    result = linked.run(answer(answers=said))
    assert result.accepted, result.reason
    late = linked.run(answer(answers=said))
    assert not late.accepted and late.reason == "interaction_not_pending"


def test_b6_an_answer_while_no_runner_runs_is_refused_and_can_be_given_again(linked, monkeypatch):
    deck = linked.deck  # noqa: F811
    (deck.folder / "c1/ask").touch()
    linked.send("press-001")
    until(lambda: deck.door.chat(deck.name).question)
    linked.look()
    asked = linked.client.pending_interaction("s-c1")
    question = asked["questions"][0]["id"]

    def answer(word: str):
        body = {"interaction_id": asked["id"], "answers": {question: word}}
        return linked.ask("POST", f"/api/sessions/{KEY}/interaction", json=body)

    deck.stop()
    with monkeypatch.context() as patch:
        patch.setattr("agentdeck.web.core_page.SETTLED_WITHIN_S", 0.05)
        refused = answer("blue")
    assert refused.status_code == 422 and "was not sent" in refused.text
    states = "SELECT state FROM core_sends WHERE kind = 'answer'"
    assert deck.door.saver.read(states) == [(CANCELLED,)], "it never goes by itself later"
    linked.look()
    assert linked.client.pending_interaction("s-c1")["id"] == asked["id"], "still asked"
    deck.start()
    # Nothing holds the question: another answer than the first goes, and goes once.
    assert answer("red").status_code == 200
    answers = deck.folder / "c1/answers"
    until(lambda: answers.exists() and answers.read_text().endswith("\n"))
    assert len(answers.read_text().splitlines()) == 1 and "red" in answers.read_text()


def test_nothing_unread_reads_no_chat(page, monkeypatch):
    monkeypatch.setattr(page.injector.door, "chat", lambda chat: pytest.fail("read a chat"))
    monkeypatch.setattr(page.injector.door, "chats", lambda: pytest.fail("read every chat"))
    assert page.injector.unread_sessions() == ()


def test_only_the_chats_that_moved_are_taken_in_again(page, monkeypatch):
    """Something moves every second and there are thousands of chats (#6661). What the page then
    knows is what it would know from reading all of them."""
    account, door, told, tied = page.client.account, page.app.state.injector.door, [], []

    def client(**also):
        return core_page.CoreClient(door, account, **also)

    def change(chat, view, **fields):
        fields = {"view": json.dumps(view) if view else None} | fields
        names = ", ".join(f"{name} = ?" for name in fields)
        said = f"UPDATE core_chats SET {names} WHERE id = ?"
        door.saver.save(Step((Statement(said, (*fields.values(), chat), 1),)))

    def view(session, **also):
        return {"session_id": session, "session_token": f"t-{session}", "live": True} | also

    for name in ("c2", "c3", "c4"):
        page.deck.chat(name)
        change(name, view(f"s-{name}"), worker_key=f"w-{name}")
    kept = client(on_change=told.append, on_session_token=lambda *one: tied.append(one))
    page.run(kept.probe())
    assert told == [None] and kept.running_chats() >= 3
    loads, read = json.loads, []
    for chat, new, fields, moved in (
        ("c2", view("s-c2", turn_active=True), {}, {"s-c2"}),
        ("c2", view("s-c2", live=False, exit_reason="x"), {}, {"s-c2"}),
        ("c3", view("s-new"), {}, {"s-c3", "s-new"}),  # it goes on in a new session
        ("c4", view("s-c4"), {"account": "claude_code:other"}, {"s-c4"}),
        ("c4", view("s-c4"), {"account": account.key}, {"s-c4"}),
        ("c3", None, {}, {"s-new"}),
    ):
        told.clear(), tied.clear(), read.clear()
        change(chat, new, **fields)
        monkeypatch.setattr(core_page.json, "loads", lambda text: read.append(1) or loads(text))
        assert page.run(kept.refresh())
        monkeypatch.setattr(core_page.json, "loads", loads)
        assert told == [moved] and len(read) <= 1 and len(tied) <= 1
        fresh = client()
        page.run(fresh.probe())
        assert kept._owned == fresh._owned and kept.running_chats() == fresh.running_chats()
    assert not page.run(kept.refresh())
    change("c2", view("s-c2", live=False, exit_reason="x", unshown=1))
    told.clear()
    assert not page.run(kept.refresh()) and not told, "nothing that the pages show moved"


def test_a_programs_paths_go_to_the_one_that_has_them():
    async def asked(path: str) -> str:
        made = BothPrograms()
        said = {}
        for name in ("_runtime", "_runner"):

            def answer(request, name=name):
                said["by"] = name
                return httpx.Response(200)

            setattr(made, name, httpx.MockTransport(answer))
        await made.handle_async_request(httpx.Request("GET", f"http://x{path}"))
        return said["by"]

    assert asyncio.run(asked("/chat-scopes/stop")) == "_runner"
    assert asyncio.run(asked("/containers/stop")) == "_runner"
    assert asyncio.run(asked("/jobs")) == "_runtime"


def test_what_does_not_work_with_the_new_core_is_not_offered(page):
    page.deck.start()
    page.look()
    old = "/api/workers/accounts/claude_code/test/workers"
    assert page.ask("GET", old).status_code == 404  # the old core's address (#2209)
    assert page.ask("POST", old + "/w1/deliver", json={"message": "hi"}).status_code == 404
    assert page.send("press-001", effort="max").status_code == 422


@pytest.fixture
def helper(page, monkeypatch):
    """A helper whose running conversation is the page's chat, and a look for it."""
    page.config.meta_chat.idle_reset_minutes = 10**7
    monkeypatch.setattr("agentdeck.usage_move.pick_account", lambda able, *args: able[0])
    folder = page.deck.folder / "helpers" / "links"
    folder.mkdir(parents=True)
    return helpers.Look(helpers.read_helper(folder), "look-1", "All.", KEY, more="Go on.")


def test_a_look_sent_to_a_running_conversation_is_not_called_unclear(page, helper):
    """#6898, A8: the core has it from then on, so the look belongs to its known chat."""
    page.deck.start()
    page.look()
    assert page.run(helpers.start_look(page.app, None, helper)) == (True, helpers.CONTINUED)
    page.deck.becomes("look-1", READ)
    assert page.deck.got("c1") == ["Go on."]


def test_a_look_the_core_refuses_is_not_called_delivered(page, helper, monkeypatch):
    """#6898, A9."""
    page.deck.start()
    page.look()

    def refuse(*args, **kwargs):
        raise Refused("no")

    monkeypatch.setattr(page.injector.door, "send", refuse)
    assert page.run(helpers.continue_look(page.app, None, helper)) == "Refused"


def test_a_look_that_may_be_saved_starts_no_clean_copy(page, helper, monkeypatch):
    """#6898, A13."""
    page.deck.start()
    page.look()

    def lost(*args, **kwargs):
        raise SaveError("no answer from the disk")

    monkeypatch.setattr(page.injector.door, "send", lost)
    assert page.run(helpers.start_look(page.app, None, helper)) == (True, helpers.UNCLEAR)


def test_a_look_is_not_over_while_the_scans_have_yet_to_show_it(page, helper):
    """#6898, A10: read, and the page still draws the chat at rest. It starts no second look."""
    (page.deck.folder / "c1/go").unlink()
    page.deck.start()
    page.look()
    service = helpers.service_for(
        page.app, pressure=lambda: -50, usage_cache=lambda: None, ready=None, rules=""
    )
    assert not service._busy(KEY)
    page.run(helpers.start_look(page.app, None, helper))
    assert service._busy(KEY)
    page.deck.becomes("look-1", READ)
    assert not page.injector.session_busy(KEY) and not page.injector.awaits_answer(KEY)
    assert service._busy(KEY)
    (page.deck.folder / "c1/go").touch()
    until(lambda: not service._busy(KEY))
