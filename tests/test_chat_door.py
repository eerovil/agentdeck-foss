"""What a chat is doing, and saves by two programs (#6721, #6869).

Names follow the Acceptance in the first; those with an ``a`` the one in the second."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from chat_rows import continue_chat, give_chats, reserve_next

from agentdeck import chat_door, work_counter
from agentdeck.assistant import AssistantService
from agentdeck.chat_door import ChatDoor, is_known, reset_of
from agentdeck.chat_facts import Follower, SaveLine
from agentdeck.chat_owners import pulls_by_work
from agentdeck.chat_state import State, Why, Word, Work
from agentdeck.chats import Chats, Kind
from agentdeck.config import AppConfig
from agentdeck.db import Db
from agentdeck.memory_retry import EXIT_MEMORY_CAP, MemoryRetryService
from agentdeck.meta_chat import needs_fresh_leg
from agentdeck.models import Capability, IssueRef, PullRequestRef, Session, SessionStatus
from agentdeck.providers import PROVIDERS
from agentdeck.quota_retry import QuotaRetryService
from agentdeck.saving import NotKnown, NotRead
from agentdeck.scheduled_messages import ScheduledMessageService
from agentdeck.state import ALL_CHATS_TOPIC, AppState
from agentdeck.web import work_view
from agentdeck.web.chat_successor import reserve_successor
from agentdeck.web.render import SESSION_FRAGMENTS_BY_NAME, SessionView
from agentdeck.web.work_view import background_waits, stopped_ask_wanted
from agentdeck.work import WorkRef
from agentdeck.work_overview import _leg_working, other_activity, work_candidates, work_chats

pytestmark = pytest.mark.real_chat_state

A, B, C = (f"claude_code:main:{name}" for name in "abc")
RESET = datetime(2026, 12, 30, 17, tzinfo=UTC)


def session(key: str = A, **facts) -> Session:
    account, _, id = key.rpartition(":")
    return Session(key, account, id, SessionStatus.IDLE, **facts)


class Table:
    """The answers, by chat."""

    def __init__(self, **facts) -> None:
        self.ready = asyncio.Event()
        self.ready.set()
        self.turned = asyncio.Event()
        self.old_since = None
        self.state = State(Word.LIMITED, Why.LIMIT, A, **facts)
        self.earlier: dict[str, State] = {}
        self.moves: dict[str, int] = {}

    def one(self, id: str):
        row = SimpleNamespace(state=self.state, earlier=self.earlier)
        return SimpleNamespace(row=row, old_since=self.old_since)

    def state_of(self, id: str, earlier: str | None = None):
        return self.earlier.get(earlier) if earlier else self.state, self.old_since

    def state_numbers(self) -> dict[str, int]:
        return dict(self.moves)

    async def keep(self, sessions) -> None:
        self.kept = set(sessions)

    def turn(self) -> None:
        turned, self.turned = self.turned, asyncio.Event()
        turned.set()


@pytest.fixture
def deck(tmp_path):
    db = Db(tmp_path / "deck.db")
    give_chats(db, [A, B])
    state = AppState(db=db)
    config = SimpleNamespace(
        history=SimpleNamespace(db_path=str(tmp_path / "deck.db")),
        accounts=[],
    )
    other = Chats(tmp_path / "deck.db")
    yield SimpleNamespace(
        db=db, state=state, door=ChatDoor(state, config), other=other, path=tmp_path / "deck.db"
    )
    other.close()
    db.close()


def test_only_a_sure_limit_of_this_very_session_has_a_retry():
    limited = session(turn_failed=True, automatic_retry_at=RESET)
    said = State(Word.LIMITED, Why.LIMIT, A, limit_until=RESET)
    assert reset_of(limited, said) == RESET
    # An open question does not take the retry away.
    asks = replace(said, word=Word.ASKS, why=Why.QUESTION, question="Which?")
    assert reset_of(limited, asks) == RESET
    for change in (
        {"confirmed": False},
        {"session": B},
        {"turn_open": True},
        {"why": Why.SENT},
        {"limit_until": None},
    ):
        assert reset_of(limited, replace(said, **change)) is None


async def test_the_table_starts_once_and_ends_with_the_program(deck, monkeypatch):
    made = []

    class Following(Table):
        async def read_apart(self):
            raise OSError("no more programs can be started")  # then it is read here

        async def follow(self):
            made.append(self)
            await asyncio.Event().wait()

        def close(self):
            made.append("closed")

    monkeypatch.setattr(chat_door, "_new_table", lambda config: Following())
    deck.state.update_session(session())
    drawn = deck.state.bus.subscribe("sessions")
    await deck.door.heard()
    table = deck.door.table
    await deck.door.heard()
    for _ in range(20):
        await asyncio.sleep(0)
    assert made == [table] and deck.door.table is table and table.kept == {A}
    assert drawn.get_nowait() is not None  # pages drawn before it are drawn again
    drawn.close()
    await deck.door.close()
    assert made[-1] == "closed" and deck.door.of(session()).word is Word.NOT_KNOWN


async def test_v8_what_cannot_be_read_is_not_known_and_no_job_acts_on_it(deck):
    deck.door.table = table = Table(limit_until=RESET)
    stopped = session(
        turn_failed=True, automatic_retry_at=RESET, owned_role="work",
        worker_exit_reason=EXIT_MEMORY_CAP, worker_exit_at=datetime.now(UTC),
        last_message_at=datetime.now(UTC),
    )  # fmt: skip
    planned = []

    def jobs() -> int:
        scheduled = (planned.append, lambda _id: False)
        quota = QuotaRetryService(
            lambda: [stopped], lambda key: key, *scheduled, look=deck.door.look
        )
        memory = MemoryRetryService(
            lambda: [stopped], lambda key: key, lambda _s: "w", *scheduled,
            lambda *_: [], look=deck.door.look,
        )  # fmt: skip
        planned.clear()
        quota.reconcile()
        memory.reconcile()
        return len(planned)

    assert jobs() == 2
    table.old_since = RESET  # the records behind the picture cannot be read
    assert not deck.door.of(stopped).confirmed and jobs() == 1  # its worker is still gone
    table.ready.clear()
    assert deck.door.of(stopped).word is Word.NOT_KNOWN and jobs() == 0
    deck.door.table = None
    assert deck.door.of(stopped).word is Word.NOT_KNOWN and jobs() == 0


async def test_v8_a_retry_is_neither_sent_nor_dropped_while_nothing_is_known(deck):
    limited = session(
        turn_failed=True, automatic_retry_at=RESET, capabilities=frozenset({Capability.INJECT})
    )
    scheduled = ScheduledMessageService(
        deck.db, None, lambda _chat: None, current_session=lambda _chat: limited, doing=deck.door.of
    )
    quota = QuotaRetryService(
        lambda: [limited], lambda key: key, scheduled.schedule, scheduled.exists,
        look=deck.door.look,
    )  # fmt: skip
    deck.door.table = table = Table(limit_until=RESET)
    assert quota.reconcile() == 1
    assert len(scheduled.visible(A)) == 1
    table.state = State(Word.RESTING, Why.FINISHED, A)
    assert scheduled.visible(A) == ()
    # A picture whose records cannot be read now proves nothing.
    table.old_since = RESET
    assert len(scheduled.visible(A)) == 1


async def test_v8_an_old_picture_or_an_ended_table_is_no_reason_to_act(deck):
    deck.door.table = table = Table()
    table.state = State(Word.RESTING, Why.FINISHED, A)
    quiet = session(last_activity=RESET)
    late = {"busy": False, "now": datetime.now(UTC) + timedelta(days=9), "minutes": 1}
    assert is_known(deck.door.of(quiet)) and needs_fresh_leg(quiet, deck.door.of(quiet), **late)
    table.old_since = RESET
    assert not is_known(deck.door.of(quiet))
    assert not needs_fresh_leg(quiet, deck.door.of(quiet), **late)
    table.old_since = None

    async def fails():
        raise OSError("no file watches left")

    deck.door._follower = asyncio.create_task(fails())
    assert is_known(deck.door.of(quiet))
    await asyncio.wait([deck.door._follower])
    assert deck.door.of(quiet).word is Word.NOT_KNOWN


@pytest.mark.parametrize(
    "setting",
    [
        "UPDATE chat_state_shown SET shows = 'today'",
        "UPDATE chat_state_shown SET shows = 'beside'",
        "UPDATE chat_state_shown SET shows = 'new'",
        "DELETE FROM chat_state_shown",
        "DROP TABLE chat_state_shown",
    ],
)
async def test_a1_the_old_setting_is_neither_read_nor_changed(deck, setting, monkeypatch):
    def rows():
        with sqlite3.connect(deck.path) as conn:
            with suppress(sqlite3.OperationalError):  # the table is not there
                return conn.execute("SELECT * FROM chat_state_shown").fetchall()

    with sqlite3.connect(deck.path) as conn:
        conn.execute(setting)
    before = rows()
    monkeypatch.setattr(chat_door, "_new_table", lambda config: Table(limit_until=RESET))
    monkeypatch.setattr(ChatDoor, "_follow", lambda door, table: asyncio.Event().wait())
    await deck.door.heard()
    assert deck.door.of(session()).word is Word.LIMITED
    await deck.state.sure(lambda: deck.state.add_issue(A, IssueRef("o/r", 1)))
    assert [link.number for link in deck.db.chats.chat_of(A).issues] == [1]
    assert rows() == before
    deck.door.table = None  # the fake has nothing to close


async def test_v25_when_the_chats_cannot_be_read_nobody_guesses(deck, monkeypatch):
    limited = session(turn_failed=True, automatic_retry_at=RESET)
    deck.door.table = Table(limit_until=RESET)

    def fails(*_):
        raise NotRead("busy")

    monkeypatch.setattr(deck.state, "chat_snapshot", fails)
    with pytest.raises(NotRead):
        deck.door.look()
    assert deck.door.of(limited).word is Word.NOT_KNOWN
    assert deck.door.for_pages()(limited).word is Word.NOT_KNOWN
    assert deck.door.of_earlier(limited).word is Word.NOT_KNOWN
    planned = []
    quota = QuotaRetryService(
        lambda: [limited], lambda key: key, planned.append, lambda _id: False, look=deck.door.look
    )
    with pytest.raises(NotRead):
        quota.reconcile()
    await quota._run()  # the job itself lives on
    assert planned == []


# --- what pages show ---


async def _show_new(deck, *sessions) -> Table:
    for one in sessions:
        deck.state.update_session(one)
    deck.door.table = table = Table()
    return table


@pytest.mark.parametrize(
    ("said", "word", "own", "waits"),
    [
        (State(Word.WORKING, Why.TURN, A, turn_open=True), "thinking", True, False),
        (State(Word.WORKING, Why.SENT, A), "thinking", True, False),
        (State(Word.WORKING, Why.OTHERS, A, others=Work(RESET, RESET)), "thinking", False, False),
        (State(Word.ASKS, Why.QUESTION, A, question="Which?", turn_open=True), "live", False, True),
        (State(Word.ASKS, Why.QUESTION, A, question=""), "live", False, True),
        (State(Word.ASKS, Why.REPORT, A, others=Work(RESET, RESET)), "live", False, False),
        (State(Word.FAILED, Why.FAILURE, A), "failed", False, False),
        (State(Word.LIMITED, Why.LIMIT, A, limit_until=RESET), "failed", False, False),
        (State(Word.RESTING, Why.FINISHED, A), "live", False, False),
        (State(Word.RESTING, Why.WENT_QUIET, A, confirmed=False), "live", False, False),
        (State(Word.RESTING, Why.FINISHED, A, confirmed=False), "not known", False, False),
        (State(Word.NOT_KNOWN, Why.NOT_READ, A, confirmed=False), "not known", False, False),
    ],
)
async def test_pages_show_the_word_whatever_the_scan_says(deck, said, word, own, waits):
    for found in (session(thinking=True, activity="Working"), session(turn_failed=True)):
        found.status = SessionStatus.LIVE
        deck.state.update_session(found)
        table = await _show_new(deck)
        table.state = said
        deck.state.sessions_changed()
        page = deck.state.session_presentation()
        current = page.own(deck.state.sessions[A])
        shown = page.display(current)
        assert shown.display_state == {"live": "idle"}.get(word, word)
        assert (current.thinking, current.is_waiting) == (own, waits)
        assert current.automatic_retry_at == said.limit_until


async def test_v8_v25_nothing_reads_as_resting_when_it_cannot_be_told(deck):
    found = session(show_when_idle=True)
    table = await _show_new(deck, found)
    table.state = State(Word.RESTING, Why.FINISHED, A)

    sent: dict = {}

    def word() -> str:
        """As an open page gets it: only when its status is sent again."""
        page = deck.state.session_presentation()
        view = SessionView(current=page.own(found), effective=page.display(found))
        assert SESSION_FRAGMENTS_BY_NAME["status"].changed(view, sent)
        return view.effective.display_state

    assert word() == "idle"
    table.ready.clear()
    deck.state.sessions_changed()
    assert word() == "not known" and deck.state.told(found).state_unknown
    table.ready.set()
    deck.state.sessions_changed()
    assert word() == "idle"
    table.state = State(Word.FAILED, Why.FAILURE, A)
    deck.state.sessions_changed()
    assert word() == "failed"


async def test_only_the_pages_of_a_chat_that_moved_are_drawn_again(deck, monkeypatch):
    table = await _show_new(deck, session(A), session(B))
    a, b = (deck.state.chat_identity_key(key) for key in (A, B))
    table.moves = {a: 1, b: 1}
    telling = asyncio.create_task(deck.door._tell_pages(table))
    await asyncio.sleep(0)
    pages = {id: deck.state.bus.subscribe(f"chat:{id}") for id in (a, b)}
    table.turn()
    await asyncio.sleep(0)
    assert all(page.get_nowait() is None for page in pages.values())
    table.moves = {a: 2, b: 1}
    table.turn()
    await asyncio.sleep(0)
    assert pages[a].get_nowait() is not None and pages[b].get_nowait() is None
    # One failed read ends nothing: what moved is told on the next try.
    read, fails = deck.state.chat_snapshot, [NotRead("busy")]
    monkeypatch.setattr(chat_door, "RETRY_S", 0)
    monkeypatch.setattr(
        deck.state, "chat_snapshot", lambda: (_ for _ in ()).throw(fails.pop()) if fails else read()
    )
    table.moves = {a: 3, b: 1}
    table.turn()
    for _ in range(4):
        await asyncio.sleep(0)
    assert not fails and not telling.done()
    assert pages[a].get_nowait() is not None and pages[b].get_nowait() is None
    everything = deck.state.bus.subscribe(ALL_CHATS_TOPIC)
    table.old_since = RESET  # the records cannot be read any more: that is about every chat
    table.turn()
    await asyncio.sleep(0)
    assert everything.get_nowait() is not None
    telling.cancel()
    everything.close()
    for page in pages.values():
        page.close()


async def test_a_chat_that_went_on_elsewhere_does_not_borrow_the_new_ones_state(deck):
    table = await _show_new(deck, session(A), session(B))
    table.state = State(Word.WORKING, Why.TURN, B, turn_open=True)
    assert deck.state.told(session(B)).thinking
    old = session(A)
    deck.state.chat_current_session_key = lambda key, *_: B
    assert deck.state.told(old).state_unknown  # its file has not been read
    # A failure in the old session is not the chat's, which went on and ended well.
    table.state = State(Word.RESTING, Why.FINISHED, B)
    table.earlier = {A: State(Word.FAILED, Why.FAILURE, A)}
    assert deck.state.told(old).turn_failed and not deck.state.told(session(B)).turn_failed
    table.old_since = RESET
    assert not deck.state.told(old).told.confirmed


@pytest.mark.parametrize("unread", ["earlier", "present"])
async def test_only_the_present_session_makes_a_chat_and_its_work_not_known(deck, unread):
    now, old, new = datetime.now(UTC), f"{C}-1", f"{C}-2"
    chat = continue_chat(deck.db, old, new).chat_id
    ago = {"last_activity": now - timedelta(minutes=5)}
    table = await _show_new(deck, session(old, **ago), session(new, **ago))
    rests, lost = (State(Word.RESTING, Why.FINISHED, new), State(Word.NOT_KNOWN, Why.NOT_READ, new))
    table.state = lost if unread == "present" else rests
    table.earlier = {} if unread == "earlier" else {old: replace(rests, session=old)}
    page, legs = deck.state.session_presentation(), {chat: (old, new)}
    told = {key: page.own(deck.state.sessions[key]).state_unknown for key in (old, new)}
    assert told == {old: unread == "earlier", new: unread == "present"}

    member = SimpleNamespace(chat_id=chat, direct=True, provenance=())
    ref = WorkRef("o/r", 1)
    work = SimpleNamespace(memberships=[member], chat_ids=[chat], ref=ref, work_id=ref.work_id)
    works = SimpleNamespace(works=[work], works_for_chat=lambda _: [work])
    snapshot = SimpleNamespace(legs=legs, chats=None, presentation=page, state=deck.state)
    waits = background_waits(SimpleNamespace(), snapshot, work, now)
    assert [wait.kind for wait in waits] == ["not_told"] * (unread == "present")
    (row,) = work_chats(deck.state, work, works, legs_by_chat=legs, presentation=page)
    (found,) = work_candidates(deck.state, works, legs_by_chat=legs, presentation=page)
    (other,), _ = other_activity(deck.state, SimpleNamespace(works=[]), now=now, presentation=page)
    assert [row.unclear, found.live, other.unknown] == [unread == "present"] * 3


SERVER = Work(RESET, RESET, command=True)


@pytest.mark.parametrize(
    ("said", "working", "command", "busy", "waits"),
    [
        (State(Word.WORKING, Why.TURN, A, turn_open=True), True, False, True, []),
        (State(Word.WORKING, Why.SENT, A), True, False, False, []),
        (State(Word.WORKING, Why.OTHERS, A, others=Work(RESET, RESET)), True, False, False, []),
        # A command it left running is no work, but its Work waits for it, however quiet.
        (
            State(Word.WORKING, Why.OTHERS, A, others=SERVER, command=True),
            False, True, False, ["unknown"],
        ),
        (State(Word.RESTING, Why.FINISHED, A, command=True), False, True, False, ["unknown"]),
        (State(Word.ASKS, Why.QUESTION, A, command=True, others=SERVER), False, False, False, []),
        (State(Word.RESTING, Why.FINISHED, A), False, False, False, []),
        # Nobody can tell: the Work waits, its agent did not stop, and nothing is sent again.
        (State(Word.NOT_KNOWN, Why.NOT_READ, A, confirmed=False), False, False, True, ["not_told"]),
    ],
)  # fmt: skip
async def test_works_show_the_word_too(deck, said, working, command, busy, waits):
    found = session(last_activity=datetime.now(UTC), last_message_at=RESET)
    table = await _show_new(deck, found)
    table.state = said
    page = deck.state.session_presentation()
    assert _leg_working(found, page) is working
    assert page.own(found).only_command is command
    assert deck.state.session_has_a_turn_running(A) is busy
    row = SimpleNamespace(id=f"work-stopped:x:{RESET.isoformat()}")
    rests = said.word is not Word.WORKING or said.why is Why.OTHERS
    assert stopped_ask_wanted(row, deck.state.told(found)) is (rests and not busy)
    work = SimpleNamespace(memberships=[SimpleNamespace(chat_id=A, direct=True)])
    snapshot = SimpleNamespace(legs={A: (A,)}, chats=None, presentation=page, state=deck.state)
    app = SimpleNamespace(state=SimpleNamespace(accounts=[]))
    listed = background_waits(app, snapshot, work, datetime.now(UTC))
    assert [wait.kind for wait in listed] == waits


@pytest.mark.parametrize(
    ("word", "why"),
    [
        (Word.RESTING, Why.WENT_QUIET),
        (Word.FAILED, Why.FAILURE),
        (Word.LIMITED, Why.LIMIT),
    ],
)
async def test_v8_nothing_is_sent_again_on_an_answer_that_is_not_confirmed(deck, word, why):
    table = await _show_new(deck, session())
    for sure in (True, False):
        table.state = State(word, why, A, confirmed=sure)
        assert deck.state.session_has_a_turn_running(A) is not sure


async def test_one_pass_over_every_chat_reads_the_chat_list_once(deck, monkeypatch):
    await _show_new(deck, *(session(f"claude_code:main:{n}") for n in range(20)))
    read, reads = deck.db.chats.members, []
    monkeypatch.setattr(deck.db.chats, "members", lambda: reads.append(1) or read())
    assert len(deck.state.shown_sessions()) == len(deck.state.all_shown()) == 20
    look = deck.door.look()
    assert all(look(one) for one in deck.state.sessions.values())
    assert len(reads) <= 5


def _spent(run) -> int:
    with work_counter.counting() as spent:
        run()
    return spent[work_counter.CHAT_TOLD]


# --- copies for pages are made once (#6885) ---


async def test_k1_passes_copy_nothing_again_and_reads_do_not_grow_with_the_chats(deck, monkeypatch):
    triage = AssistantService(AppConfig(assistant={"enabled": True}), deck.state)
    read, reads = deck.db.chats.members, []
    monkeypatch.setattr(deck.db.chats, "members", lambda: reads.append(1) or read())
    seen = {}
    for count in (5, 40):
        many = [
            session(f"claude_code:main:{n}", last_activity=datetime.now(UTC)) for n in range(count)
        ]
        table = await _show_new(deck, *many)
        table.state = State(Word.RESTING, Why.FINISHED, None)
        first = _spent(deck.state.shown_sessions)
        reads.clear()

        def passes():
            deck.state.shown_sessions()
            deck.state.all_shown()
            triage._attention_input_signature()
            deck.state.sessions_changed()  # everything is drawn again
            deck.state.session_presentation()

        again = _spent(passes)
        with work_counter.counting() as spent:
            await triage.refresh()
        assert len(triage.view.insights) == count  # it did look at each of them
        seen[count] = (first, again, spent[work_counter.CHAT_TOLD], len(reads))
    assert seen[40][:3] == (40, 0, 0), seen
    assert seen[5][3] == seen[40][3] <= 8, seen


@pytest.mark.parametrize("moved", ["nothing", "a session", "the chat map"])
async def test_p6_a_pass_uses_the_states_its_check_worked_out_unless_something_moved(
    deck, monkeypatch, moved
):
    """A check and its pass each looked up every session's state (#6922)."""
    triage = AssistantService(AppConfig(assistant={"enabled": True}), deck.state)
    table = await _show_new(deck, session(A, last_activity=datetime.now(UTC)))
    table.state = State(Word.RESTING, Why.FINISHED, None)
    walks, walk = [], deck.state.shown_sessions
    monkeypatch.setattr(deck.state, "shown_sessions", lambda *a: walks.append(1) or walk(*a))
    triage._attention_input_signature()
    if moved == "a session":  # it began to work between the two
        table.state = State(Word.WORKING, Why.TURN, None, turn_open=True)
        deck.state.sessions_changed({A})
    elif moved == "the chat map":
        chats = replace(deck.state.chat_snapshot())
        monkeypatch.setattr(deck.state, "chat_snapshot", lambda: chats)
    await triage.refresh()
    assert len(walks) == (1 if moved == "nothing" else 2)
    assert len(triage.view.insights) == (0 if moved == "a session" else 1)
    await triage.refresh()  # only the pass that follows the check may use them
    assert len(walks) == (2 if moved == "nothing" else 3)


async def test_k2_only_what_moved_is_copied_again(deck):
    table = await _show_new(deck, *(session(key) for key in (A, B, C)))
    table.state = State(Word.RESTING, Why.FINISHED, None)
    before = dict(deck.state.shown_sessions())
    # The providers change the very object, and nothing may have been announced yet.
    deck.state.sessions[B].last_text = "a newer answer"
    assert _spent(deck.state.shown_sessions) == 1
    after = deck.state.shown_sessions()
    assert after[B].last_text == "a newer answer" and before[B].last_text != "a newer answer"
    assert after[A] is before[A] and after[C] is before[C]
    # A scan that found the same gives an equal object: nothing to copy.
    deck.state.sessions[A] = replace(deck.state.sessions[A])
    assert deck.state.told(deck.state.sessions[A]) is before[A]


async def test_k3_another_answer_is_shown_at_once_also_not_known(deck):
    table = await _show_new(deck, session())
    table.state = State(Word.WORKING, Why.TURN, A, turn_open=True)
    assert deck.state.shown_sessions()[A].thinking
    table.state = State(Word.RESTING, Why.FINISHED, A)
    assert not deck.state.shown_sessions()[A].thinking
    table.old_since = RESET  # the records behind it cannot be read
    assert deck.state.shown_sessions()[A].state_unknown
    table.old_since = None
    assert not deck.state.shown_sessions()[A].state_unknown
    table.ready.clear()
    assert deck.state.shown_sessions()[A].state_unknown


async def test_k4_a_failed_read_of_the_chats_is_not_known_and_is_not_kept(deck, monkeypatch):
    table = await _show_new(deck, session())
    table.state = State(Word.RESTING, Why.FINISHED, A)
    assert not deck.state.shown_sessions()[A].state_unknown

    def fails():
        raise NotRead("busy")

    with monkeypatch.context() as patch:
        patch.setattr(deck.db.chats, "members", fails)
        assert deck.state.shown_sessions()[A].state_unknown
        assert deck.state.told(deck.state.sessions[A]).state_unknown
    assert not deck.state.shown_sessions()[A].state_unknown


async def test_k5_the_other_program_gives_a_chat_a_new_session(deck):
    table = await _show_new(deck, session(A), session(B, last_activity=RESET))
    table.state = State(Word.WORKING, Why.TURN, B, turn_open=True)
    deck.state.sessions[B].status = SessionStatus.LIVE
    deck.state.shown_sessions()
    with sqlite3.connect(deck.path) as conn:
        found = conn.execute("SELECT chat_id FROM chat_legs WHERE session_key = ?", (A,))
        (chat,) = found.fetchone()
        conn.execute("DELETE FROM chat_legs WHERE session_key = ?", (B,))
        conn.execute("INSERT INTO chat_legs VALUES (?, 1, ?, ?)", (chat, B, RESET.isoformat()))
    # The answer is about B now, so A shows its own.
    assert deck.state.shown_sessions()[A].state_unknown
    table.earlier[A] = State(Word.RESTING, Why.FINISHED, A)
    own = deck.state.shown_sessions()[A]
    assert own.told.session == A and not own.thinking and not own.state_unknown
    assert deck.state.shown_sessions()[B].thinking


async def test_p1_a_pass_looks_for_a_chats_present_session_once_however_many_it_has(
    deck, monkeypatch
):
    """The longest live chat had 138 sessions: each pass walked them 138 times (#6922)."""
    find, looked = deck.state.chat_current_session_key, []
    monkeypatch.setattr(
        deck.state,
        "chat_current_session_key",
        lambda key, chats=None: looked.append(key) or find(key, chats),
    )
    for count in (5, 40):
        legs = [f"claude_code:main:{count}-{n}" for n in range(count)]
        with sqlite3.connect(deck.path) as conn:
            conn.execute("INSERT INTO chats VALUES (?, ?)", (f"long-{count}", RESET.isoformat()))
            conn.executemany(
                "INSERT INTO chat_legs VALUES (?, ?, ?, ?)",
                [(f"long-{count}", n, key, RESET.isoformat()) for n, key in enumerate(legs)],
            )
        deck.state.sessions.clear()
        table = await _show_new(deck, *(session(key, last_activity=RESET) for key in legs))
        # The answer is about a session that is not the one at hand, for every one of them.
        table.state = State(Word.WORKING, Why.TURN, "claude_code:main:gone", turn_open=True)
        looked.clear()
        shown = deck.state.shown_sessions()
        assert len(looked) == 1, looked
        assert [key for key in legs if shown[key].thinking] == legs[-1:]
        assert shown[legs[0]].state_unknown, "what its own file says, and that is not at hand"
        # Nothing is kept for the next pass: another session may be the present one by then.
        went_on = deck.state.sessions[legs[1]]
        went_on.status, went_on.last_activity = SessionStatus.LIVE, RESET + timedelta(hours=1)
        again = deck.state.shown_sessions()
        assert [key for key in legs if again[key].thinking] == [legs[1]]


@pytest.mark.parametrize("away", [False, True], ids=["reached", "away"])
async def test_p2_p3_only_a_session_with_a_box_has_its_state_worked_out_for_the_list(
    deck, monkeypatch, away
):
    """``away``: the runtime cannot be reached, and the box last seen stands (#4106)."""
    box = SimpleNamespace(kind="question", questions=(SimpleNamespace(id="r.0"),))
    claude, own = PROVIDERS["claude_code"], A.rpartition(":")[2]
    read = "_last_seen_interaction" if away else "_actionable_interaction"
    monkeypatch.setattr(claude, "runtime_unreachable", lambda account, one: away)
    monkeypatch.setattr(claude, read, lambda account, id: box if id == own else None)
    can = {} if away else {"capabilities": frozenset({Capability.INTERACT})}
    monkeypatch.setattr(work_view, "owner_of_issue", lambda *_: (A,))
    account = SimpleNamespace(key=A.rpartition(":")[0], provider_id="claude_code")
    app = SimpleNamespace(state=SimpleNamespace(assistant=SimpleNamespace(accounts=[account])))
    work = SimpleNamespace(repository="o/r", number=1, work_id="github_issue:o/r#1")
    for count in (5, 40):
        many = [session(f"claude_code:main:{n}", thinking=True, **can) for n in range(count)]
        table = await _show_new(deck, session(A, thinking=True, **can), *many)

        def listed():
            page, asked = deck.state.session_presentation(), []
            drawing = SimpleNamespace(own=lambda one: asked.append(one.key) or page.own(one))
            snapshot = SimpleNamespace(
                state=deck.state,
                presentation=drawing,
                chats=deck.state.chat_snapshot(),
                projection=SimpleNamespace(works_for_chat=lambda chat: [work]),
            )
            found = work_view.boxes_while_working(app, snapshot)
            assert asked == [A]
            return found

        # Listed while its chat works, by the state that pages show, not by what the scan found.
        table.state = State(Word.WORKING, Why.TURN, A, turn_open=True)
        deck.state.sessions[A].thinking = False
        deck.state.sessions_changed()
        assert listed() == {work.work_id.casefold(): (A, work_view.box_question_ids(A, box))}
        table.state = State(Word.RESTING, Why.FINISHED, A)
        deck.state.sessions[A].thinking = True
        deck.state.sessions_changed()
        assert listed() == {}


async def test_k7_placing_every_pull_request_reads_the_chats_once(deck, monkeypatch):
    for number, key in enumerate((A, B, C)):
        deck.state.update_session(session(key))
        deck.state.session_pull_requests[key] = (PullRequestRef("o/r", number + 1),)
    read, reads = deck.db.chats.members, []
    monkeypatch.setattr(deck.db.chats, "members", lambda: reads.append(1) or read())
    joined = SimpleNamespace(repository="o/r", number=9)
    projection = SimpleNamespace(works_chat_joined=lambda chat: [joined])
    assert pulls_by_work(deck.state, projection) == {"o/r#9": ("o/r#1", "o/r#2", "o/r#3")}
    assert len(reads) == 1


async def test_k6_what_is_gone_is_not_kept(deck):
    await _show_new(deck, session(A), session(B))
    deck.state.shown_sessions()
    del deck.state.sessions[B]
    deck.state.sessions_changed()
    deck.state.session_presentation()
    assert set(deck.state._told_cache) == {A}


# --- saves by two programs, and saves that fail ---


@pytest.mark.parametrize("first", [0, 1])
@pytest.mark.parametrize("drop", [False, True])
async def test_v15_two_programs_change_different_issues_and_both_changes_stay(deck, first, drop):
    if drop:
        await asyncio.to_thread(deck.other.add_links, A, [], [("o/r", 9)])
    changes = [
        deck.state.sure(lambda: deck.state.add_issue(A, IssueRef("o/r", 1))),
        asyncio.to_thread(deck.other.remove_links, A, issues=[("o/r", 9)])
        if drop
        else asyncio.to_thread(deck.other.add_links, A, [], [("o/r", 2)]),
    ]
    await asyncio.gather(changes[first], changes[1 - first])
    found = {link.number for link in deck.db.chats.chat_of(A).issues}
    assert found == ({1} if drop else {1, 2})


async def test_v16_a_fix_is_noted_and_registered_together_or_not_at_all(deck):
    deck.db._conn.execute(
        "INSERT INTO shipped_heads (pull, head, work, at, shipped, fix)"
        " VALUES ('o/r#1', 'h', 'o/r#7', 1, 1, '')"
    )
    deck.db._conn.commit()
    fix = PullRequestRef("o/r", 2)

    follower = Follower(deck.state, deck.state.saves)

    def saved():
        [(note,)] = deck.db._query("SELECT fix FROM shipped_heads")
        return note, [link.number for link in deck.db.chats.chat_of(A).pull_requests]

    assert not await deck.state.register_fix(A, fix, "o/r#5", "o/r#7", infer=False)
    await follower.look()
    assert saved() == ("", []) and deck.state.pull_requests_for(A) == ()
    deck.db._conn.execute(
        "CREATE TRIGGER full BEFORE INSERT ON session_pull_requests"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    deck.db._conn.commit()
    with pytest.raises(Exception, match="disk full"):
        await deck.state.register_fix(A, fix, "o/r#1", "o/r#7", infer=False)
    assert saved() == ("", [])
    deck.db._conn.execute("DROP TRIGGER full")
    deck.db._conn.commit()
    assert await deck.state.register_fix(A, fix, "o/r#1", "o/r#7", infer=False)
    assert saved() == ("o/r#2", [2])


async def test_v23_a_late_note_of_the_persons_message_keeps_newer_steps(deck):
    puts, put = [], SaveLine.put
    deck.state.saves.put = lambda *a: puts.append(a) or put(deck.state.saves, *a)
    chat = deck.state.chat_identity_key(A)
    assert deck.db.set_person_steps("w", chat, ["old"], [])
    deck.state.note_person_message(A)
    steps = "SELECT steps FROM work_person_steps"
    assert deck.db._query(steps) == []
    assert deck.db.set_person_steps("w", chat, ["new"], [])
    put(deck.state.saves, *puts[0]).result()  # the same message once more
    assert [json.loads(row[0]) for row in deck.db._query(steps)] == [["new"]]


@pytest.mark.parametrize("landed", [True, False])
async def test_v14_after_an_uncertain_save_the_page_shows_what_is_saved(deck, monkeypatch, landed):
    add = Chats.add_links

    def uncertain(chats, *args, **facts):
        if landed:
            add(chats, *args, **facts)
        raise NotKnown("commit failed")

    monkeypatch.setattr(Chats, "add_links", uncertain)
    with pytest.raises(NotKnown):
        await deck.state.sure(lambda: deck.state.add_issue(A, IssueRef("o/r", 1)))
    assert deck.state.issues_for(A) == ((IssueRef("o/r", 1),) if landed else ())


async def test_v14_an_answer_that_may_have_been_saved_says_read_it_back(tmp_path):
    from fastapi.testclient import TestClient

    from agentdeck.app import create_app
    from agentdeck.config import AppConfig, HistoryConfig

    app = create_app(AppConfig(history=HistoryConfig(db_path=str(tmp_path / "deck.db"))))

    @app.get("/uncertain")
    async def uncertain():
        raise NotKnown("commit failed")

    app.router.routes.insert(0, app.router.routes.pop())
    answer = TestClient(app).get("/uncertain")
    assert answer.status_code == 503
    assert "read it back" in answer.json()["detail"]
    assert "same call again" not in answer.json()["detail"]


# --- V26: two programs, one agent -----------------------------------------------------------------


@pytest.fixture
def two(deck):
    """This program and another one, each with its own copies and its own line."""
    db = Db(deck.path)
    yield deck.state, AppState(db=db)
    db.close()


ALIVE = SimpleNamespace(
    started_chat=lambda token: SimpleNamespace(status=SimpleNamespace(state="queued"))
)


async def _start(state, token: str) -> bool:
    """One program's whole way to a start; whether its agent program was asked."""
    said = await reserve_successor(state, lambda: ALIVE, A, token)
    return said in ("new", "reserved") and await state.hand_over_start(token)


@pytest.mark.parametrize("tokens", [("t1", "t2"), ("same", "same")])
async def test_v26_two_programs_start_one_next_session(two, tokens):
    """Two presses of Continue, and one account move seen by both."""
    asked = await asyncio.gather(*map(_start, two, tokens))
    assert sorted(asked) == [False, True]
    assert sorted(await asyncio.gather(*map(_start, two, tokens))) == [False, False]


async def test_v26_a_start_handed_over_by_a_stopped_program_is_not_made_again(two):
    first, second = two
    assert await _start(first, "t")
    assert not await _start(second, "t")
    assert await reserve_successor(second, lambda: ALIVE, A, "t") == "dispatched"


async def test_v26_nothing_starts_when_the_start_cannot_be_saved(two, deck):
    first, second = two
    assert reserve_next(deck.db, "t", A) == "new"
    for table in ("continued_chat_starts", "chat_successors", "chat_forks"):
        for event in ("INSERT", "UPDATE"):
            deck.db._conn.execute(
                f"CREATE TRIGGER no_{event}_{table} BEFORE {event} ON {table}"
                " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
            )
    deck.db._conn.commit()
    assert not await _start(first, "t") and not await _start(second, "t2")
    assert (start := deck.other.start("t")) and start.kind is Kind.NEXT and start.session is None
