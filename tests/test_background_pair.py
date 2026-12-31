"""The pair of programs (#6909): what the pages show is a copy of what the background works out.

Names follow the Acceptance in the issue. Two states over one database stand for the programs."""

from __future__ import annotations

import asyncio
import tempfile
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from chat_rows import give_chats

from agentdeck import (
    background,
    github_silence,
    github_suspension,
    live_chats,
    page_copy,
    pair_link,
    usage_move,
    wayfinder_map,
)
from agentdeck.assistant import AssistantService
from agentdeck.background import Background, LastWorks
from agentdeck.chat_door import ChatDoor, is_known
from agentdeck.chat_facts import Follower
from agentdeck.chat_state import State, Why, Word
from agentdeck.chats import Kind
from agentdeck.config import AppConfig, AssistantConfig
from agentdeck.db import Db
from agentdeck.git_context import GitContext, PullRequestContext
from agentdeck.models import Account, IssueRef, PullRequestRef, Session, SessionStatus
from agentdeck.page_copy import CopiedAssistant, CopiedCollector, CopiedWorks, PageCopy
from agentdeck.pair_link import NotLive, Peer
from agentdeck.providers.codex import provider as codex
from agentdeck.providers.codex.provider import CodexProvider
from agentdeck.saving import NotRead
from agentdeck.state import AppState, chat_topic
from agentdeck.triage import CAUSE_PENDING_INTERACTION, AssistantInsight, AssistantView
from agentdeck.usage_move import SPENT, STARTED, Move, MovePlanner, UsageMoveService, move_token
from agentdeck.usage_move import TOPIC as MOVES_TOPIC
from agentdeck.web import work_view
from agentdeck.web.work_view import WorkOverview
from agentdeck.work import WorkRef

A, B, C = (f"claude_code:main:{name}" for name in "abc")
NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)
pytestmark = pytest.mark.real_chat_state
WORKS = State(Word.WORKING, Why.TURN, A, since=NOW)
RESTS = State(Word.RESTING, Why.FINISHED, A, since=NOW)
STOPPED = State(Word.RESTING, Why.STOPPED, A, since=NOW)


def session(key: str = A, **facts) -> Session:
    account, _, id = key.rpartition(":")
    return Session(key, account, id, SessionStatus.IDLE, **facts)


class Table:
    """The live list of chats, as the background program keeps it."""

    def __init__(self) -> None:
        self.ready, self.turned = asyncio.Event(), asyncio.Event()
        self.ready.set()
        self.old_since, self.rows = None, {}

    def told(self):
        return self.rows, {}

    def state_of(self, id: str, earlier=None) -> tuple[State | None, None]:
        row = self.rows.get(self.chat_of(id))
        return row and (row.earlier.get(earlier) if earlier else row.state), None

    def turn(self, id: str, state: State) -> None:
        self.rows[id] = SimpleNamespace(state=state, earlier={})
        turned, self.turned = self.turned, asyncio.Event()
        turned.set()


class Scans:
    """The background program's collector."""

    def __init__(self) -> None:
        self.done, self.loads, self.answers = asyncio.Event(), [], asyncio.Event()
        self.done.set()
        self.answers.set()

    def initial_scans_finished(self) -> bool:
        return self.done.is_set()

    async def wait_initial_scans(self, timeout: float) -> bool:
        await asyncio.wait([asyncio.create_task(self.done.wait())], timeout=timeout)
        return self.done.is_set()

    async def load_sessions(self, account: str, ids: frozenset[str]) -> bool:
        self.loads.append(ids)
        await self.answers.wait()
        self.state.sessions[C] = session(C)
        self.state.sessions_changed((C,))
        return True


class Lookups:
    """What GitHub says of a chat's pull requests, and the chats it was asked of."""

    def __init__(self) -> None:
        self.asked, self.answers = [], asyncio.Event()
        self.answers.set()

    async def resolve(self, sessions):
        self.asked += [one.key for one in sessions]
        await self.answers.wait()
        return {one.key: labels(*(ref.number for ref in one.pull_requests)) for one in sessions}

    def reconcile_cached_pulls(self, context):
        return None

    def reconcile_cached_pulls_many(self, contexts):
        return {}


def labels(*numbers: int) -> GitContext:
    pulls = tuple(PullRequestContext("owner/repo", n, "One", "u", "open") for n in numbers)
    return GitContext(None, None, False, pulls)


class Pair:
    def __init__(self, path: Path, socket: Path) -> None:
        self.socket, self.ended = socket, []
        self.dbs = [Db(path), Db(path)]
        give_chats(self.dbs[0], [A, B, C])
        self.lookups = Lookups()
        self.back, self.page = (self._app(db) for db in self.dbs)
        self.scans = self.back.state.collector = Scans()
        self.scans.state = self.back_state = self.back.state.app_state
        self.page_state = self.page.state.app_state
        self.table = self.back.state.chat_door.table = Table()
        self.table.chat_of = self.back_state.chat_identity_key
        self.back.state.work_overview = LastWorks(self.back)
        self.collector = self.page.state.collector = CopiedCollector(AppConfig(), self.page_state)
        self.collector.accounts = [SimpleNamespace(key="claude_code:main")]
        self.page.state.work_overview = CopiedWorks(self.page)
        self.copy = self.page.state.page_copy = PageCopy(self.page, socket)
        self.collector.bind(self.copy)
        self.labels, self.shown = self.back.state.assistant, self.page.state.assistant
        self.shown.bind(self.copy)
        self.looks = 0
        self.page.state.scheduled_messages = SimpleNamespace(note_stored=self._look)
        self.door, self.back_door = self.page.state.chat_door, self.back.state.chat_door
        self.door.table = self.copy.table
        self.server = None

    def _app(self, db: Db):
        state = AppState(db=db)
        config = SimpleNamespace(
            history=SimpleNamespace(db_path=db.path),
            accounts=[],
        )
        assistant = (CopiedAssistant if db is self.dbs[1] else AssistantService)(
            AppConfig(assistant=AssistantConfig(enabled=True)),
            state,
            context_resolver=self.lookups,
        )
        assistant.accounts = []
        return SimpleNamespace(
            state=SimpleNamespace(
                app_state=state,
                chat_door=ChatDoor(state, config),
                assistant=assistant,
                accounts=[],
                revision="one",
                chat_facts=Follower(state, db.saves),
            )
        )

    def _look(self) -> None:
        self.looks += 1

    async def serve(self) -> None:
        self.background = Background(self.back, self.ended.append)
        self.server = await self.background.serve(self.socket)

    async def die(self) -> None:
        self.server.close()
        self.background._serving.cancel()

    def scan(self, *sessions: Session) -> None:
        for one in sessions:
            self.back_state.sessions[one.key] = self.back_state._admit(one)
        self.back_state.sessions_changed([one.key for one in sessions])

    def says(self, key: str = A) -> State:
        return self.page.state.chat_door.for_pages()(self.page_state.sessions[key])


async def until(true, limit: float = 3.0) -> None:
    async with asyncio.timeout(limit):
        while not true():
            await asyncio.sleep(0.005)


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(page_copy, "CONNECT_AGAIN_S", 0.01)
    monkeypatch.setattr(page_copy, "LOOK_AT_FACTS_S", 0.02)
    monkeypatch.setattr(background, "AT_MOST_EVERY_S", 0.01)


@pytest.fixture
def pair(tmp_path, quick):
    @asynccontextmanager
    async def made(serve: bool = True):
        # A socket's path may have 107 letters, and a test folder's name is longer than that.
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            pair = Pair(tmp_path / "deck.db", Path(folder) / "pair")
            pair.table.turn(pair.back_state.chat_identity_key(A), WORKS)
            pair.scan(session(A), session(B))
            pair.copy.start()
            try:
                if serve:
                    await pair.serve()
                    await until(pair.collector.initial_scans_finished)
                    await until(lambda: pair.copy.silent_since is None)
                yield pair
            finally:
                await pair.copy.stop()
                if pair.server:
                    await pair.die()
                for db in pair.dbs:
                    db.close()

    return made


def run(test) -> None:
    asyncio.run(test())


def test_a1_a_moved_chat_is_equal_and_wakes_only_its_own_page(pair):
    async def test():
        async with pair() as p:
            assert p.page_state.sessions == p.back_state.sessions
            assert p.says() == WORKS
            identity = p.page_state.chat_identity_key
            with (
                p.page_state.bus.subscribe(chat_topic(identity(A))) as mine,
                p.page_state.bus.subscribe(chat_topic(identity(B))) as others,
            ):
                await asyncio.sleep(0.05)
                assert mine.queue.empty()
                p.scan(session(A, title="moved"))
                await asyncio.wait_for(mine.get(), 3)
                assert p.page_state.sessions[A] == p.back_state.sessions[A]
                assert p.page_state.sessions[A].title == "moved"
                assert others.queue.empty()
            del p.back_state.sessions[B]
            p.back_state.sessions_changed((B,))
            await until(lambda: B not in p.page_state.sessions)
            stopped = replace(WORKS, word=Word.RESTING, why=Why.FINISHED)
            p.table.turn(identity(A), stopped)
            await until(lambda: p.says() == stopped)

    run(test)


def test_the_page_program_learns_where_a_chats_file_is_and_searches_for_none(
    pair, monkeypatch, tmp_path
):
    """It never scans, so each owned Codex chat cost a listing of every file: 31 s of held loop."""
    file = tmp_path / "rollout-x.jsonl"
    file.write_text("{}\n")
    account = SimpleNamespace(key="codex:main", provider_id="codex", root=tmp_path)
    scanned, pages = CodexProvider(), CodexProvider()
    scanned._paths[(str(tmp_path), "x")] = file
    read_by = {}
    for name in ("_cached_meta", "_cached_last_event"):
        read = getattr(pages, name)
        monkeypatch.setattr(
            pages,
            name,
            lambda path, name=name, read=read: (
                read_by.setdefault(name, threading.current_thread()),
                read(path),
            )[1],
        )
    monkeypatch.setattr(codex, "_list_rollouts", lambda root: pytest.fail("searched"))
    monkeypatch.setattr(background, "PROVIDERS", {"codex": scanned})
    pages._clients[account.key] = SimpleNamespace(owns=lambda id: False)

    async def test():
        async with pair(serve=False) as p:
            p.back.state.accounts = p.page.state.accounts = [account]
            monkeypatch.setattr(p.collector, "_provider", lambda account: pages)
            p.scan(session("codex:main:x", kind="appServer"))
            await p.serve()
            await until(lambda: "codex:main:x" in p.page_state.sessions)
            assert pages.known_file(account, "x") == file
            assert set(read_by) == {"_cached_meta", "_cached_last_event"}
            assert threading.main_thread() not in read_by.values()

    run(test)


def test_a2_when_nothing_moves_only_a_sign_of_life_is_sent(pair, monkeypatch):
    monkeypatch.setattr(pair_link, "SIGN_OF_LIFE_S", 0.03)
    sent = []
    send = Peer.send

    async def heard(self, kind, body=None):
        sent.append(kind)
        await send(self, kind, body)

    async def test():
        async with pair() as p:
            await asyncio.sleep(0.05)
            monkeypatch.setattr(Peer, "send", heard)
            p.back_state.sessions_changed()  # "anything may have moved", and nothing has
            await asyncio.sleep(0.03)
            sent.clear()
            revision = p.page_state.sessions_revision
            await asyncio.sleep(0.15)
            assert set(sent) == {"alive"}
            assert p.page_state.sessions_revision == revision

    run(test)


def test_a3_a_message_that_is_missing_brings_a_new_whole_copy(pair):
    async def test():
        async with pair() as p:
            p.page_state.sessions["claude_code:main:ghost"] = session("claude_code:main:ghost")
            p.copy._peer._read += 1  # as if one had been lost
            p.scan(session(A, title="after the gap"))
            await until(lambda: p.page_state.sessions[A].title == "after the gap")
            assert set(p.page_state.sessions) == {A, B}

    run(test)


def test_a4_the_other_program_dies_and_returns(pair):
    async def test():
        async with pair() as p:
            assert p.copy.not_live_since() is None
            with p.page_state.bus.subscribe("deployment", "sessions") as pages:
                await p.die()
                await until(lambda: p.copy.not_live_since() is not None)
                assert pages.changed_topics() == {"deployment", "sessions"}
            assert set(p.page_state.sessions) == {A, B}, "the last list stays"
            assert p.says() == replace(WORKS, confirmed=False)
            p.scan(session(A, title="while away"))
            await p.serve()
            await until(lambda: p.copy.not_live_since() is None)
            assert p.page_state.sessions[A].title == "while away"
            assert p.says() == WORKS

    run(test)


@pytest.mark.parametrize(("pause", "marked"), [(0.02, False), (0.25, True)])
def test_a5_silence_is_marked_only_past_its_limit(pair, monkeypatch, pause, marked):
    monkeypatch.setattr(page_copy, "SILENT_AFTER_S", 0.1)
    monkeypatch.setattr(pair_link, "SIGN_OF_LIFE_S", 0.02)

    async def test():
        async with pair() as p:
            monkeypatch.setattr(pair_link, "SIGN_OF_LIFE_S", pause)
            await asyncio.sleep(0.04)  # the last look at the old limit
            seen = set()
            for _ in range(18):
                seen.add(p.copy.not_live_since() is not None)
                await asyncio.sleep(0.01)
            assert (True in seen) is marked
            await until(lambda: p.copy.not_live_since() is None)  # heard again: the mark goes

    run(test)


def test_a6_before_the_first_whole_copy_the_pages_are_not_ready(pair):
    async def test():
        async with pair(serve=False) as p:
            p.scans.done.clear()  # one account has not been read yet
            await p.serve()
            await until(lambda: p.copy._peer is not None)
            await asyncio.sleep(0.05)
            assert not p.collector.initial_scans_finished()
            assert not p.page_state.sessions
            p.page_state.sessions[A] = session(A)
            assert p.says().why is Why.NOT_READ
            p.scans.done.set()
            await until(p.collector.initial_scans_finished)
            assert set(p.page_state.sessions) == {A, B}

    run(test)


def test_a7_what_was_saved_here_stands_over_an_older_copy(pair):
    async def test():
        async with pair() as p:
            assert p.page_state.set_generated_title(A, "Given here", "sign")
            p.scan(session(A, title="older"))  # its program has not heard of the title
            assert p.back_state.sessions[A].generated_title is None
            await until(lambda: p.page_state.sessions[A].title == "older")
            assert p.page_state.sessions[A].generated_title == "Given here"

    run(test)


def test_a_mute_ends_when_the_person_writes_elsewhere_and_not_by_a_message_from_here(pair):
    def says(text: str) -> Session:
        return session(A, last_role="user", last_prompt=text)

    async def test():
        async with pair() as p:
            back, page = p.back_state, p.page_state

            async def mute() -> None:
                assert page.grant_mute_lease(A, source="boss")
                await until(lambda: back.sessions[A].muted)

            await mute()
            p.scan(says("typed in a terminal"))
            await until(lambda: not page.sessions[A].muted)
            await until(lambda: not back.sessions[A].muted)

            page.note_boss_turn(A, "sent from the deck")
            await mute()
            p.scan(says("sent from the deck"))
            await until(lambda: page.sessions[A].last_prompt == "sent from the deck")
            assert page.sessions[A].muted and back.sessions[A].muted
            # Another chat's message sends the same list again: what was seen is not new.
            page.note_boss_turn(A, "and one more")
            await mute()
            p.scan(session(B, last_role="user", last_prompt="other"))
            await until(lambda: page.sessions[B].last_prompt == "other")
            assert page.sessions[A].muted and back.sessions[A].muted
            # Typed while the two were apart.
            await p.die()
            await until(lambda: p.copy.not_live_since() is not None)
            p.scan(says("typed meanwhile"))
            await p.serve()
            await until(lambda: not page.sessions[A].muted and not back.sessions[A].muted)

    run(test)


def test_a_copied_chat_has_the_name_a_scan_gives_it(pair):
    async def test():
        async with pair() as p:
            for state in (p.back_state, p.page_state):
                state.add_issue(A, IssueRef("o/tasks", 12))
                state.set_generated_title(A, "Named", "sign")
            p.scan(session(A, title="scanned"))
            await until(lambda: p.page_state.sessions[A].title == "scanned")
            assert p.page_state.sessions[A] == p.back_state.sessions[A]

    run(test)


def test_a8_an_old_chat_is_there_once_the_load_is_answered(pair):
    async def test():
        async with pair() as p:
            assert await live_chats.load(p.page_state, p.collector, (C,))
            assert C in p.page_state.sessions
            assert C in p.back_state.live_window.opened(), "or the next scan lets it go again"

    run(test)


@pytest.mark.parametrize("how", ["no answer", "it dies"])
def test_a8_without_an_answer_it_is_not_confirmed_and_asked_once(pair, monkeypatch, how):
    monkeypatch.setattr(page_copy, "ANSWER_S", 0.1)
    monkeypatch.setattr(live_chats, "_failed", {})

    async def test():
        async with pair() as p:
            p.scans.answers.clear()
            asked = asyncio.create_task(live_chats.load(p.page_state, p.collector, (C,)))
            await until(lambda: p.scans.loads)
            if how == "it dies":
                await p.die()
            with pytest.raises(NotLive):
                await asked
            assert not live_chats._failed, "it is not known to be missing"
            if how == "it dies":
                await p.serve()
                await until(lambda: p.copy.silent_since is None)
            await asyncio.sleep(0.05)
            assert len(p.scans.loads) == 1

    run(test)


def test_a9_the_page_program_decides_when_the_works_are_built_and_does_the_rest(pair, monkeypatch):
    built = []

    async def load(app, *, now=None, changed_since=None):
        built.append((app, changed_since, app.state.app_state.mac_waiting))
        app.state.let_go_works = {"work": 1}
        if len(built) == 3:
            await asyncio.sleep(0.03)  # longer than the limit below
        return WorkOverview(degraded=("board",) if len(built) > 2 else ())

    monkeypatch.setattr(work_view, "load_work_overview", load)

    async def test():
        async with pair() as p:
            p.page_state.mac_waiting = 3
            works = p.page.state.work_overview
            overview = await works._build(now=NOW, changed_since=NOW)
            # Only there, and with what the page program knew when it asked.
            assert built == [(p.back, NOW, 3)]
            assert (overview, p.page.state.let_go_works) == (WorkOverview(), {"work": 1})
            works.overview = overview
            same = await works._build(now=NOW, changed_since=None)
            assert same == overview, "the same: not sent"
            assert same is not overview, "Later and a Work's date know a pass by its new object"
            with monkeypatch.context() as slow:
                slow.setattr(page_copy, "WORKS_ANSWER_S", 0.01)
                with pytest.raises(NotLive):
                    await works._build(now=NOW, changed_since=None)
            await asyncio.sleep(0.05)
            again = await works._build(now=NOW, changed_since=None)
            assert again.degraded == ("board",), "sent whole: the last answer never came"
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            with pytest.raises(NotLive):
                await works._build(now=NOW, changed_since=None)
            assert len(built) == 4

    run(test)


def test_mark_all_read_works_when_nothing_moved_since_the_page_was_drawn(pair, monkeypatch):
    async def load(app, *, now=None, changed_since=None):
        return WorkOverview()

    monkeypatch.setattr(work_view, "load_work_overview", load)
    read = []

    async def test():
        async with pair() as p:
            p.page.state.control_db = SimpleNamespace(
                note_works_opened=lambda marks: read.append(marks) or True
            )
            await p.page.state.work_overview.refresh()
            assert await work_view.note_works_read(p.page, {"work": NOW})
            assert read == [{"work": NOW}]
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            assert not await work_view.note_works_read(p.page, {"work": NOW}), "nobody checked"
            assert len(read) == 1

    run(test)


def test_a_work_is_asked_of_the_background_program_and_a_page_waits_only_so_long(pair, monkeypatch):
    """#6910: with what the page program knew when it asked. While one is late no other is asked."""
    asked, answers = [], asyncio.Event()

    async def read(app, ref, *, workspace=False, since=None):
        asked.append((app, ref, workspace, since, app.state.app_state.mac_waiting))
        await answers.wait()
        return "part"

    monkeypatch.setattr(work_view, "read_work_part", read)
    ref = WorkRef("owner/repo", 7)

    async def test():
        async with pair() as p:
            answers.set()
            p.page_state.mac_waiting = 3
            assert await p.copy.work_part(ref, since=5.0) == "part"
            assert asked == [(p.back, ref, False, 5.0, 3)]
            answers.clear()
            monkeypatch.setattr(page_copy, "WORK_ANSWER_S", 0.02)
            with pytest.raises(NotLive):
                await p.copy.work_part(ref)
            with pytest.raises(NotLive):
                await p.copy.work_part(ref)
            assert len(asked) == 2, "one is late, so the other was not asked"
            answers.set()
            await until(lambda: not p.copy._late)
            assert len(asked) == 2, "the late answer is dropped, and it is not asked again"
            monkeypatch.setattr(page_copy, "WORK_ANSWER_S", 3.0)
            assert await p.copy.work_part(ref) == "part"
            assert len(asked) == 3
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            with pytest.raises(NotLive):
                await p.copy.work_part(ref)
            assert len(asked) == 3

    run(test)


def test_a_page_waits_no_longer_on_a_partner_that_does_not_read(pair, monkeypatch):
    """#6910: the send itself is held up then. What it was sending still arrives, once."""
    reads, held = asyncio.Event(), asyncio.Event()
    reads.set()
    whole = Peer.read
    asked = []

    async def read(self):
        message = await whole(self)
        if not reads.is_set() and self is not page_side[0]:
            held.set()
            await reads.wait()
        return message

    async def part(app, ref, **how):
        asked.append(ref)
        return "part"

    page_side = [None]
    monkeypatch.setattr(Peer, "read", read)
    monkeypatch.setattr(work_view, "read_work_part", part)
    ref = WorkRef("owner/repo", 7)
    contexts = {str(n): "x" * 100_000 for n in range(40)}  # far more than a socket holds

    async def test():
        async with pair() as p:
            page_side[0] = p.copy._peer
            reads.clear()
            p.page_state.mac_waiting = 3
            await asyncio.wait_for(held.wait(), 3)
            p.page_state.open_pages = contexts
            monkeypatch.setattr(page_copy, "WORK_ANSWER_S", 0.05)
            with pytest.raises(NotLive):
                await asyncio.wait_for(p.copy.work_part(ref), 1)
            assert p.copy._late and not asked
            with pytest.raises(NotLive):
                await asyncio.wait_for(p.copy.work_part(ref), 1)
            reads.set()
            await until(lambda: p.back_state.open_pages == contexts)
            await until(lambda: not p.copy._late)
            assert asked == [ref] and p.copy.silent_since is None
            monkeypatch.setattr(page_copy, "WORK_ANSWER_S", 3.0)
            assert await p.copy.work_part(ref) == "part"

    run(test)


def test_a11_programs_of_two_versions_do_not_talk(pair):
    async def test():
        async with pair(serve=False) as p:
            p.page.state.revision = "two"
            await p.serve()
            await until(lambda: p.ended)
            assert p.ended[0] == pair_link.OTHER_VERSION_EXIT
            assert not p.page_state.sessions

    run(test)


def test_a_session_that_its_chat_has_left_keeps_its_own_state(pair):
    async def test():
        async with pair() as p:
            chat = p.back_state.chat_identity_key(A)
            earlier = p.door.of_earlier
            p.table.rows[chat] = SimpleNamespace(state=WORKS, earlier={A: RESTS})
            p.back_state.sessions_changed()
            await until(lambda: earlier(p.page_state.sessions[A]) == RESTS)
            assert p.says() == WORKS
            # Only what the earlier one says has moved: it is sent too.
            p.table.rows[chat] = SimpleNamespace(state=WORKS, earlier={A: STOPPED})
            p.back_state.sessions_changed()
            await until(lambda: earlier(p.page_state.sessions[A]) == STOPPED)
            assert earlier(p.page_state.sessions[B]).word is Word.NOT_KNOWN
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            assert not is_known(earlier(p.page_state.sessions[A]))

    run(test)


def test_no_job_acts_on_a_state_while_the_chat_table_is_away(pair):
    async def test():
        async with pair() as p:
            await until(lambda: is_known(p.door.of(p.page_state.sessions[A])))
            p.table.ready.clear()  # it has ended, or has only just started
            p.back_state.sessions_changed()
            await until(lambda: not is_known(p.door.of(p.page_state.sessions[A])))
            await p.door.heard()
            assert p.door.table is p.copy.table, "the page program makes none of its own"
            p.table.ready.set()
            p.back_state.sessions_changed()
            await until(lambda: p.door.of(p.page_state.sessions[A]) == WORKS)

    run(test)


def test_the_new_chat_page_opens_a_chat_that_is_not_at_hand(pair):
    async def test():
        async with pair(serve=False) as p:
            opened = []

            async def open_(id):
                opened.append(id)
                p.table.turn(id, WORKS)

            p.table.open = open_
            await p.serve()
            chat, other = (p.page_state.chat_identity_key(key) for key in (A, B))
            await until(lambda: p.copy.table.one(chat))
            assert p.copy.table.one(chat).row.state == WORKS
            assert p.copy.table.one(other) is None
            assert (await p.copy.table.open(other)).row.state == WORKS
            assert opened == [other]
            await p.die()
            await until(lambda: p.copy.table.one(chat).old_since)
            with pytest.raises(NotRead):
                await p.copy.table.open(other)

    run(test)


def test_the_background_knows_which_chat_pages_are_open(pair):
    """It wakes an open chat's page at each written line, and does nothing for the others."""

    async def test():
        async with pair() as p:
            topic = chat_topic(p.page_state.chat_identity_key(A))
            assert not p.back_state.bus.subscribers(topic)
            with p.page_state.bus.subscribe(topic) as page:
                await until(lambda: p.back_state.bus.subscribers(topic))
                p.back_state.wake_chat_pages((A,), only_open=True)
                await asyncio.wait_for(page.get(), 3)
            await until(lambda: not p.back_state.bus.subscribers(topic))

    run(test)


# The assistant and the jobs that only look, note and plan (#6911). Names: its Acceptance.


@asynccontextmanager
async def looking(p):
    """With the background program's assistant at work."""
    await p.labels.start()
    p.labels.request_refresh()  # as the first scan does
    try:
        await until(lambda: p.labels.view.state == "ready")
        yield
    finally:
        await p.labels.stop()


def stop(p) -> None:
    p.table.turn(p.back_state.chat_identity_key(A), RESTS)
    p.scan(session(A, last_activity=NOW, last_role="assistant", last_text="Done."))


def cards(service) -> list[str]:
    return [card.session_key for card in service.view.insights]


def test_j1_j2_a_stopped_chats_card_is_told_once_and_a_look_that_finds_the_same_is_not(pair):
    async def test():
        async with pair() as p, looking(p):
            with p.page_state.bus.subscribe("assistant") as heard:
                stop(p)
                await until(lambda: cards(p.shown) == [A])
                await asyncio.sleep(0.05)
                heard.changed_topics()
                while heard.get_nowait():
                    pass
                before, sent = p.labels.view, p.copy._peer._read
                p.labels.request_refresh()
                await until(lambda: p.labels.view is not before)
                await asyncio.sleep(0.05)
                assert heard.queue.empty() and p.copy._peer._read == sent

    run(test)


def test_j3_j4_only_labels_that_moved_cross_and_a_new_connection_brings_all(pair, monkeypatch):
    taken = []
    take = CopiedAssistant.take

    def noted(self, view, labels, gone):
        taken.append((set(labels), gone if gone is None else set(gone)))
        take(self, view, labels, gone)

    monkeypatch.setattr(CopiedAssistant, "take", noted)

    async def test():
        async with pair(serve=False) as p:
            held = p.labels._contexts
            held.show({A: labels(1), B: labels(2), C: labels(3)})
            await p.serve()
            await until(lambda: p.shown.contexts == p.labels.contexts and taken)
            assert taken == [({A, B, C}, None)]
            held.update({B: labels(20)})
            held.retain({A, B})
            p.back_state.assistant_changed()
            await until(lambda: len(taken) == 2)
            assert taken[1] == ({B}, {C})
            assert p.shown.contexts == {A: labels(1), B: labels(20)}
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            assert set(p.shown.contexts) == {A, B}, "they stay while it is away"
            await p.serve()
            await until(lambda: len(taken) == 3)
            assert taken[2] == ({A, B}, None)

    run(test)


def test_a_background_program_that_has_just_started_does_not_empty_the_cards(pair):
    async def test():
        async with pair() as p:
            async with looking(p):
                stop(p)
                await until(lambda: cards(p.shown) == [A])
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            p.labels.view = AssistantView()  # another process, before its first look
            await p.serve()
            await until(lambda: p.copy.silent_since is None)
            assert cards(p.shown) == [A]

    run(test)


def test_j5_a_chat_at_work_again_after_a_message_loses_its_card(pair):
    async def test():
        async with pair() as p, looking(p):
            stop(p)
            await until(lambda: cards(p.shown) == [A])
            works = replace(WORKS, turn_open=True, turn_sure=True)
            p.table.turn(p.back_state.chat_identity_key(A), works)
            p.scan(session(A, last_activity=NOW, thinking=True))
            p.shown.handle_boss_turn(A)
            await until(lambda: cards(p.shown) == [])

    run(test)


def test_j6_a_chat_opens_with_old_labels_and_one_question_brings_the_new(pair):
    ref = PullRequestRef("owner/repo", 7)

    async def test():
        async with pair() as p:
            p.lookups.answers.clear()
            await asyncio.to_thread(p.page_state.add_pull_request, A, ref)
            one = p.page_state.sessions[A]
            topic = chat_topic(p.page_state.chat_identity_key(A))
            with p.page_state.bus.subscribe(topic) as chat_page:
                assert p.shown.session_context(one) is None
                assert p.shown.session_context(one) is None, "drawn from what is held"
                await until(lambda: p.lookups.asked == [A])
                chat_page.changed_topics()
                p.lookups.answers.set()
                await until(lambda: A in p.shown.contexts)
                assert chat_page.changed_topics() == {topic}
            await until(lambda: not p.shown._context_tasks)
            assert p.shown.session_context(p.page_state.sessions[A]) == labels(7)
            assert p.lookups.asked == [A]

    run(test)


def test_j7_without_the_background_program_a_chat_opens_with_the_labels_held(pair):
    async def test():
        async with pair() as p:
            p.shown.take(None, {A: labels(1)}, None)
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            assert p.shown.session_context(p.page_state.sessions[A]) == labels(1)
            await until(lambda: not p.shown._context_tasks)
            assert p.lookups.asked == []

    run(test)


def test_j8_the_page_program_ends_mutes_also_alone(pair):
    async def test():
        async with pair() as p:
            await p.shown.start()  # as the page program does: J11 in test_old_version.py
            try:
                p.page_state.grant_mute_lease(A)
                p.page_state.grant_mute_lease(B)
                await until(lambda: p.back_state.sessions[B].muted)
                await asyncio.sleep(0.05)
                assert p.page_state.sessions[A].muted, "not before its limit"
                asks = AssistantInsight(B, "waiting", "Asks", cause=CAUSE_PENDING_INTERACTION)
                p.labels.view = AssistantView("ready", (replace(asks, cause=""),))
                p.back_state.assistant_changed()
                await until(lambda: cards(p.shown) == [B])
                assert p.page_state.sessions[B].muted
                p.labels.view = AssistantView("ready", (asks,))  # equal, but for its cause
                p.back_state.assistant_changed()
                await until(lambda: not p.page_state.sessions[B].muted)
                await until(lambda: not p.back_state.sessions[B].muted)
                await p.die()
                lease = p.page_state.mute_leases[A]
                p.page_state.mute_leases[A] = replace(lease, expires_at=datetime.now(UTC))
                await until(lambda: not p.page_state.sessions[A].muted)
            finally:
                await p.shown.stop()

    run(test)


def test_the_background_program_knows_where_a_talk_is_on(pair):
    """Question boxes there are turned down (#6947), and it is where they are first seen."""
    from agentdeck import voice_lines
    from agentdeck.web.work_view import voice_mode_on

    async def test():
        async with pair() as p:
            voice_lines.talk_on(A, "talk-1")
            await until(lambda: p.back_state.talks == (A,))
            assert voice_mode_on(p.back_state, (A,)) and not voice_mode_on(p.back_state, (B,))
            voice_lines.talk_off(A, "talk-1")
            await until(lambda: p.back_state.talks == ())
            assert not voice_mode_on(p.back_state, (A,))
            voice_lines.talk_on(A, "talk-2")
            await until(lambda: p.back_state.talks == (A,))
            await p.die()
            await until(lambda: p.back_state.talks == ())

    run(test)


def test_j10_a_retry_saved_in_the_background_program_is_looked_at_at_once_and_after_a_gap(pair):
    async def test():
        async with pair() as p:
            await until(lambda: p.looks == 1)  # with the whole copy
            p.back_state.bus.publish("scheduled")
            await until(lambda: p.looks == 2)
            await p.die()
            await until(lambda: p.copy.silent_since is not None)
            p.back_state.bus.publish("scheduled")
            assert p.looks == 2
            await p.serve()
            await until(lambda: p.looks == 3)

    run(test)


def test_what_the_background_program_saw_of_github_reaches_the_pages(pair, monkeypatch):
    quiet = github_silence.Silence("Owner/Repo", NOW, NOW)
    refused = github_suspension.Suspension("agent", "bot", ("owner",), 1.0, "suspended")
    # Both programs are this one process, so what each holds is told apart here.
    monkeypatch.setattr(github_silence, "silences", lambda: (quiet,))
    monkeypatch.setattr(github_silence, "_silent", {})
    held = [(refused,)]
    monkeypatch.setattr(github_suspension, "held", lambda: held[0])
    monkeypatch.setattr(github_suspension, "_suspended", {})

    async def test():
        async with pair() as p:
            assert github_silence._silent == {"owner/repo": quiet}
            assert github_suspension._suspended == {"agent": refused}
            generation = wayfinder_map.generation()
            held[0] = ()
            p.back_state.bus.publish(wayfinder_map.TOPIC)
            with p.page_state.bus.subscribe("works") as works:
                await asyncio.wait_for(works.get(), 3)
            assert wayfinder_map.generation() == generation + 1
            assert github_suspension._suspended == {}

    run(test)


@asynccontextmanager
async def movers(p, tmp_path, start):
    """The two halves of the usage moves, as ``create_app`` puts them together."""

    def planner(state, door):
        return MovePlanner(
            lambda: tuple(state.sessions.values()),
            state.chat_current_session_key,
            lambda session: "owner/repo",
            lambda repository: [
                Account(f"claude_code:{name}", "claude_code", name, tmp_path)
                for name in ("main", "alt")
            ],
            lambda: tmp_path / "usage",
            p.dbs[0],
            look=door.look,
        )

    async def plan(now, but):
        return await p.copy.ask("usage_moves", but)

    p.back.state.move_planner = planner(p.back_state, p.back_door)
    service = UsageMoveService(
        plan,
        planner(p.page_state, p.door).still,
        p.dbs[1],
        start,
        bus=p.page_state.bus,
        topic=MOVES_TOPIC,
    )
    watch = asyncio.create_task(p.back.state.move_planner.watch(p.back_state.bus))
    service.start()
    try:
        yield service
    finally:
        watch.cancel()
        await service.stop()


def limit(p, tmp_path, **facts) -> None:
    """Chat A stops at its account's limit."""
    until_ = datetime.now(UTC) + timedelta(hours=2)
    p.table.turn(
        p.back_state.chat_identity_key(A), State(Word.LIMITED, Why.LIMIT, A, limit_until=until_)
    )
    p.scan(session(A, owned_role="work", cwd=tmp_path, **facts))


def test_j13_a_limited_chat_is_planned_there_and_started_here_once(pair, tmp_path):
    async def test():
        async with pair() as p:
            started = []

            async def start(move):
                chats = p.dbs[1].chats
                await asyncio.to_thread(chats.claim, Kind.CONTINUATION, move.token, A)
                await asyncio.to_thread(chats.hand_over, move.token)
                started.append(move.account.key)
                return STARTED

            async with movers(p, tmp_path, start) as service:
                limit(p, tmp_path)
                await until(lambda: started)
                p.back_state.bus.publish(MOVES_TOPIC)
                await p.die()
                await until(lambda: p.copy.silent_since is not None)
                await p.serve()
                await until(lambda: p.copy.silent_since is None)
                await asyncio.sleep(0.05)
            async with movers(p, tmp_path, start) as service:  # both programs are new
                assert await service.reconcile() == 0
            assert started == ["claude_code:alt"]

    run(test)


def test_j14_a_chat_that_went_on_since_the_plan_is_not_moved(pair, tmp_path):
    async def test():
        async with pair() as p:
            service = MovePlanner(
                lambda: tuple(p.page_state.sessions.values()),
                lambda key: current.get(key, key),
                None,
                None,
                None,
                None,
                look=p.door.look,
            )
            current = {}
            limit(p, tmp_path)
            await until(lambda: p.says().word is Word.LIMITED)
            one = p.page_state.sessions[A]
            move = Move(one, None, move_token(one, p.says()), "")
            assert service.still(move)
            current[A] = B
            assert not service.still(move), "a newer leg"
            current.clear()
            p.table.turn(p.back_state.chat_identity_key(A), WORKS)
            await until(lambda: p.says() == WORKS)
            assert not service.still(move), "it goes on"
            del p.page_state.sessions[A]
            assert not service.still(move)

    run(test)


def test_j15_a_plan_that_does_not_come_is_asked_for_again_at_its_time(pair, tmp_path, monkeypatch):
    monkeypatch.setattr(usage_move, "RETRY_AFTER", timedelta(milliseconds=50))

    async def test():
        async with pair() as p:
            started = []

            async def start(move):
                started.append(move)
                return SPENT

            asked, real = [], p.copy.ask

            async def ask(what, *args, **how):
                asked.append(what)
                if len(asked) == 1:
                    raise NotLive()
                return await real(what, *args, **how)

            p.copy.ask = ask
            limit(p, tmp_path)
            await until(lambda: p.says().word is Word.LIMITED)
            async with movers(p, tmp_path, start):
                p.page_state.bus._subs.pop(MOVES_TOPIC, None)  # no ring reaches it
                await until(lambda: started)
            assert asked[:2] == ["usage_moves"] * 2 and len(started) == 1

    run(test)
