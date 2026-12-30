"""What is saved about chats (#6719); names follow Acceptance v1 there.

``OlderDeck`` stands for a program that does not save through ``Chats`` yet."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from older_deck import OlderDeck

from agentdeck import chats as module
from agentdeck.chats import NOT_KNOWN, By, Chats, Kind, Question, Refused, Seen
from agentdeck.models import IssueRef, PullRequestRef
from agentdeck.saving import ANY_NUMBER, NotMatched, NotRead, Statement

A, B, C, D = (f"claude_code:main:{name}" for name in "abcd")
T0 = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
NOTHING = Statement("DELETE FROM chats WHERE chat_id = 'none'", (), 1)


@pytest.fixture
def old(tmp_path):
    db = OlderDeck(tmp_path / "deck.db")
    yield db
    db.close()


@pytest.fixture
def chats(old, tmp_path):
    opened = Chats(tmp_path / "deck.db")
    yield opened
    opened.close()


def seen(*keys: str) -> list[Seen]:
    return [
        Seen(key, "claude_code:main", f"file {key[-1]}", "/work", "interactive") for key in keys
    ]


def two_sessions(chats: Chats) -> str:
    chats.saw(seen(A))
    return chats.add_session(A, B)


def keys(chat) -> list[str]:
    return [session.key for session in chat.sessions]


def test_c1_a_chat_is_found_by_id_old_address_and_session(chats, old):
    ids = chats.saw(seen(A, C))
    assert chats.add_session(A, C) == ids[A]
    for number in range(136):
        chats.add_session(C if not number else f"x:y:{number - 1}", f"x:y:{number}")
    chat = chats.chat(ids[A])
    assert keys(chat) == [A, C, *(f"x:y:{number}" for number in range(136))]
    assert chat.addresses == (ids[C],)
    assert chats.chat(ids[C]) == chats.chat_of(C) == chats.chat_of("x:y:135") == chat
    assert chats.chats([ids[C], "never", ids[A]]) == {ids[C]: chat, ids[A]: chat}
    first = chat.sessions[0]
    assert (first.file_title, first.folder, first.kind) == ("file a", "/work", "interactive")
    assert chat.sessions[2].file_title is None
    assert old.chat_by_id(ids[C]).legs == tuple(keys(chat))


def test_c2_none_not_known_and_not_read_are_three_answers(chats, tmp_path):
    chats.saw(seen(A, B, C))
    assert chats.chat("never") is None and chats.chat_of("x:y:z") is None
    assert chats.session_of("t") is None and chats.token_of(A) is None and chats.start("t") is None
    chat = chats.chat_of(A)
    assert (chat.titles, chat.title, chat.report, chat.question, chat.opened_at) == ((),) + (
        None,
    ) * 4
    assert chat.helper_of is None and chat.origin is None and chat.side_chat is None
    assert chat.moves is NOT_KNOWN
    chats.helper(B, None)
    chats.helper(C, "gone")
    assert chats.chat_of(B).helper_of is NOT_KNOWN and chats.chat_of(C).helper_of is NOT_KNOWN
    with pytest.raises(TypeError):
        bool(NOT_KNOWN)

    with sqlite3.connect(tmp_path / "deck.db") as conn:
        conn.execute("ALTER TABLE chat_legs RENAME TO away")
        conn.execute("ALTER TABLE session_tokens RENAME TO away_too")
        conn.execute("ALTER TABLE moved_count RENAME TO away_as_well")
    for read in (
        lambda: chats.chat("never"),
        lambda: chats.chat_of(A),
        lambda: chats.chats([A]),
        lambda: chats.ids_of([A]),
        lambda: chats.session_of("t"),
        lambda: chats.token_of(A),
        lambda: chats.start("t"),
        lambda: chats.moved_since(0),
    ):
        with pytest.raises(NotRead):
            read()


def test_c2_a_broken_time_is_not_read_and_the_next_read_works(chats, old):
    id = chats.saw(seen(A))[A]
    old._conn.execute("UPDATE chat_legs SET added_at = 'soon'")
    old._conn.commit()
    with pytest.raises(NotRead, match="soon"):
        chats.chat(id)
    old._conn.execute("UPDATE chat_legs SET added_at = ?", (T0.isoformat(),))
    old._conn.commit()
    assert chats.chat(id).sessions[0].added_at == T0


def test_c3_what_moved_covers_saves_by_todays_program(chats, old):
    ids = chats.saw(seen(A, B, C))
    question = Question(A, "Go?", "interaction", T0, 5, 5, A, None, None)
    number = chats.moved_since(0)[1]

    def moved(*changed: str) -> None:
        nonlocal number
        found, number = chats.moved_since(number)
        assert found == {ids[key] for key in changed}

    moved()
    for save in (
        lambda: old.record_generated_title(A, "t", "e"),
        lambda: old.record_session_pull_request(A, PullRequestRef("o/r", 1)),
        lambda: old.record_session_issue(A, IssueRef("o/r", 2)),
        lambda: old.record_session_attention_report(A, "waiting"),
        lambda: old.record_session_opened(A),
        lambda: old.record_transcript_rollback(A, 1, 2),
        lambda: old.note_person_message(ids[A], T0.isoformat()),
        lambda: chats.ask(question),
        lambda: chats.claim(Kind.SIDE, "side", A, line=3),
        lambda: chats.hand_over("side"),
        lambda: chats.heard("side", A, 9),
        lambda: chats.claim(Kind.CONTINUATION, "on", A),
        lambda: chats.let_go("on"),
        lambda: chats.clear_name(A, By.PERSON),
        lambda: chats.saw([Seen(A, "claude_code:main", "new", None, "interactive")]),
    ):
        before = chats.chat_of(A)
        save()
        assert chats.chat_of(A) != before
        moved(A)
    old.record_delegated_session(B, "a")  # the parent as an agent names itself
    moved(A, B)
    assert chats.chat_of(A).helpers == (ids[B],) and chats.chat_of(B).helper_of == ids[A]
    old.record_session_token("side", C)
    moved(A, C)
    assert chats.chat_of(C).origin == chats.chat_of(A).side_chat
    # Seen again unchanged, and a question read a little further: signs of life.
    chats.saw(seen(B))
    old._conn.execute("UPDATE session_open_questions SET observed_seq = 6")
    old._conn.commit()
    moved()
    chats.claim(Kind.NEXT, "next", A)
    chats.tie("next", D)
    moved(A)
    # The chat that came of a start reads it too.
    chats.heard("side", D, 12)
    assert chats.chat_of(C).origin.heard_line == 12
    moved(A, C)
    chats.claim(Kind.CUT, "cut", A, line=4)
    chats.tie("cut", B)
    moved(A, B)
    assert chats.hand_over("cut") and chats.chat_of(B).origin.handed_over is True
    moved(A, B)


@pytest.mark.parametrize("parent", [B, "b"])
def test_c3_a_helper_and_its_parent_hear_of_each_others_new_chat(chats, old, parent):
    ids = chats.saw(seen(A))
    number = chats.moved_since(0)[1]
    chats.helper(C, parent)
    assert chats.moved_since(number)[0] == set()  # neither has a chat yet
    ids |= chats.saw(seen(C))
    assert chats.chat_of(C).helper_of is NOT_KNOWN
    number = chats.moved_since(number)[1]
    ids |= chats.saw(seen(B))  # the parent's chat comes last
    assert chats.chat_of(C).helper_of == ids[B]
    found, number = chats.moved_since(number)
    assert found == {ids[B], ids[C]}
    chats.add_session(A, B)  # the parent's chat is joined to another
    assert chats.chat_of(C).helper_of == ids[A]
    found, number = chats.moved_since(number)
    assert found == {ids[A], ids[C]}
    old.record_delegated_session(D, parent)
    number = chats.moved_since(number)[1]
    old.ensure_session_chats([D])  # a new helper's chat comes last
    assert chats.moved_since(number)[0] == {ids[A], chats.chat_of(D).id}
    assert chats.chat_of(D).id in chats.chat_of(A).helpers


def test_c4_two_programs_give_a_new_session_one_chat(chats, tmp_path, monkeypatch):
    others = [Chats(tmp_path / "deck.db") for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        found = list(pool.map(lambda other: other.saw(seen(A, B, C)), others))
    assert all(ids == found[0] for ids in found) and len(set(found[0].values())) == 3

    # The other program saves between this one's reading and saving.
    new_chat = module._new_chat

    def late(session, at):
        monkeypatch.setattr(module, "_new_chat", new_chat)
        others[0].saw(seen(session))
        return new_chat(session, at)

    monkeypatch.setattr(module, "_new_chat", late)
    assert chats.saw(seen(D)) == others[1].saw(seen(D))
    with sqlite3.connect(tmp_path / "deck.db") as conn:
        assert conn.execute("SELECT count(*) FROM chats").fetchone() == (4,)
    for other in others:
        other.close()


def test_c5_a_session_seen_before_its_start_was_tied_joins_the_right_chat(chats, old):
    ids = chats.saw(seen(A, B))
    chats.name(B, "kept", By.AGENT)
    chats.person_wrote(ids[B], at=T0)
    chats.claim(Kind.NEXT, "next", A)
    assert chats.tie("next", B) == ids[A]
    chat = chats.chat(ids[B])
    assert chat == chats.chat(ids[A]) == chats.chat_of(B)
    assert keys(chat) == [A, B] and chat.addresses == (ids[B],)
    assert chat.title.text == "kept" and chat.person_wrote_at == T0
    assert chats.session_of("next") == B and chats.token_of(B) == "next"
    assert old.chat_successor(A)[0] == B

    assert chats.tie("next", B) == ids[A] and chats.add_session(A, B) == ids[A]
    assert chats.chat_of(A) == chat
    for refused in (
        lambda: chats.tie("next", C),
        lambda: chats.add_session(A, C),  # A is not the newest any more
        lambda: chats.add_session(B, A),
        lambda: chats.add_session(B, B),
        lambda: chats.add_session("x:y:z", C),
    ):
        with pytest.raises(Refused):
            refused()
    chats.saw(seen(C))
    chats.add_session(C, D)
    chats.claim(Kind.NEXT, "again", B)
    for taken in (C, D):
        with pytest.raises(Refused):
            chats.tie("again", taken)
    assert chats.session_of("again") is None and keys(chats.chat_of(A)) == [A, B]
    # A start of another kind keeps its own chat, and its secret name may be tied anew.
    own = chats.tie("plain", "x:y:1")
    assert chats.tie("plain", "x:y:2") != own and chats.session_of("plain") == "x:y:2"


def test_c5_another_program_goes_on_from_the_session_in_between(chats, old, monkeypatch):
    chats.saw(seen(A))
    append = Chats._append

    def late(read, source, session, now):
        statements = append(read, source, session, now)
        monkeypatch.setattr(Chats, "_append", staticmethod(append))
        old.append_chat_leg(A, C)
        return statements

    monkeypatch.setattr(Chats, "_append", staticmethod(late))
    with pytest.raises(Refused, match="already went on"):
        chats.add_session(A, B)
    assert keys(chats.chat_of(A)) == [A, C] and chats.chat_of(B) is None


def test_c6_the_persons_name_for_a_chat_stands(chats, old):
    two_sessions(chats)
    assert chats.name(A, "made up", By.MADE_UP) and chats.name(B, "agent", By.AGENT)
    assert [t.text for t in chats.chat_of(A).titles] == ["agent"]
    assert chats.name(A, "mine", By.PERSON)
    assert not chats.name(B, "agent", By.AGENT) and not chats.clear_name(B, By.AGENT)
    also = [Statement("DELETE FROM chats", (), ANY_NUMBER)]  # saved only with the clearing
    assert not chats.clear_name(B, By.AGENT, also=also) and not chats.clear_report(B, also=also)
    assert not chats.clear_question(B, also=also)
    assert chats.chat_of(B).title.text == "mine"
    old.record_generated_title(B, "saved past the rule", "", "agent")
    assert chats.chat_of(B).title.text == "mine"
    assert chats.name(B, "mine too", By.PERSON) and chats.chat_of(A).title.text == "mine too"
    assert chats.clear_name(A, By.PERSON) and chats.chat_of(B).titles == ()
    assert not chats.clear_name(A, By.PERSON) and chats.name(A, "agent", By.AGENT)


def test_c7_a_start_is_claimed_and_handed_over_once(chats, tmp_path):
    two_sessions(chats)
    first = chats.claim(Kind.CUT, "t1", A, line=7, cut="u", request="press")
    assert first.new and first.start.handed_over is False
    assert (first.start.line, first.start.cut, first.start.request) == (7, "u", "press")
    again = chats.claim(Kind.CUT, "t2", A, line=7, cut="u", request="press")
    assert again == (first.start, False)
    assert chats.claim(Kind.CUT, "t3", A, line=8, request="another").new
    assert chats.hand_over("t1") and not chats.hand_over("t1") and not chats.hand_over("t2")
    assert chats.start("t1").handed_over is True

    assert chats.claim(Kind.CONTINUATION, "c", B).new
    assert not chats.claim(Kind.CONTINUATION, "c", B).new
    chats.let_go("c")
    assert chats.start("c") is None and chats.claim(Kind.CONTINUATION, "c", B).new
    for kind, line in ((Kind.CUT, None), (Kind.NEXT, 3)):
        with pytest.raises(ValueError):
            chats.claim(kind, "v", B, line=line)
    with pytest.raises(Refused):
        chats.claim(Kind.NEXT, "c", B)  # the token is in use
    with pytest.raises(Refused):
        chats.claim(Kind.NEXT, "n0", A)  # not the newest session

    others = [Chats(tmp_path / "deck.db") for _ in range(4)]
    for kind in (Kind.NEXT, Kind.SIDE):
        with ThreadPoolExecutor(4) as pool:
            claims = list(
                pool.map(
                    lambda number, kind=kind: others[number].claim(
                        kind, f"{kind}{number}", B, line=5 if kind is Kind.SIDE else None
                    ),
                    range(4),
                )
            )
        assert sum(claim.new for claim in claims) == 1
        assert len({claim.start.token for claim in claims}) == 1
    for other in others:
        other.close()

    side = chats.chat_of(A).side_chat
    assert not chats.claim(Kind.SIDE, "s2", A, line=5).new
    assert chats.claim(Kind.SIDE, "s2", A, line=5, instead_of=side.token).new
    assert chats.claim(Kind.SIDE, "s3", B, line=5, instead_of=side.token) == (
        chats.start("s2"),
        False,
    )
    chats.tie("s2", C)
    chats.let_go("s2")
    assert chats.chat_of(A).side_chat.session == C


def test_c7_starts_of_todays_program_read_as_what_they_were(chats, old):
    id = two_sessions(chats)
    old.reserve_chat_fork("cut", A, 4, "press")
    old.reserve_chat_successor("next", B)
    old.reserve_continued_chat_start("next", B)
    old.mark_continued_chat_dispatched("next")
    old.reserve_continued_chat_start("on", B)
    old.record_session_token("on", C)
    old.record_session_token("next", D)
    chat = chats.chat(id)
    assert [(s.kind, s.token, s.handed_over, s.session) for s in chat.starts] == [
        (Kind.CUT, "cut", NOT_KNOWN, None),
        (Kind.NEXT, "next", True, D),
        (Kind.CONTINUATION, "on", False, C),
    ]
    assert chat.origin is None and keys(chat) == [A, B, D]
    assert chats.chat_of(C).origin == chat.starts[2]


def test_c8_links_show_once_and_keep_a_known_work(chats, old):
    two_sessions(chats)
    old.record_session_pull_request(A, PullRequestRef("O/r", 1))
    old.record_session_pull_request(B, PullRequestRef("o/R", 1, "w1"))

    def pulls():
        return [(p.repository, p.number, p.work) for p in chats.chat_of(A).pull_requests]

    assert pulls() == [("o/R", 1, "w1")]
    chats.add_links(B, [("o/r", 1, "guess"), ("o/r", 2, "guess"), ("o/r", 3, "")], guessed=True)
    assert pulls() == [("o/R", 1, "w1"), ("o/r", 2, "guess"), ("o/r", 3, "")]
    chats.add_links(A, [("o/r", 1, "w2"), ("o/r", 2, "")], [("o/r", 9), ("O/R", 9)])
    assert [work for *_, work in pulls()] == ["w2", "guess", ""]
    assert len(chats.chat_of(A).pull_request_links) == 4
    assert [i.number for i in chats.chat_of(B).issues] == [9]
    chats.remove_links(B, [("o/r", 1)])
    assert [number for _, number, _ in pulls()] == [2, 3]
    chats.replace_links(B, pull_requests=[("o/r", 3, ""), ("o/r", 4, "w")])
    assert [number for _, number, _ in pulls()] == [3, 4]
    assert len(chats.chat_of(B).issues) == 1
    chats.replace_links(A, issues=[])
    assert chats.chat_of(B).issues == () and len(pulls()) == 2


def test_c9_facts_of_an_earlier_session_belong_to_the_chat(chats, old):
    id = two_sessions(chats)
    old.record_session_attention_report(A, "waiting", "help")
    chats.ask(Question(A, "Go?", "interaction", T0, 5, 6, B, None, None))
    chat = chats.chat_of(B)
    assert (chat.report.state, chat.report.detail, chat.report.session) == ("waiting", "help", A)
    assert chat.question == Question(A, "Go?", "interaction", T0, 5, 6, B, None, None)
    chats.report(B, "finished")
    assert [r.state for r in chats.chat_of(A).reports] == ["finished"]
    with pytest.raises(ValueError):
        chats.report(B, "maybe")
    earlier = T0 - timedelta(seconds=1)  # what a late clean-up had read
    assert not chats.clear_report(A, until=earlier)
    assert not chats.clear_question(B, until=earlier) and chats.chat_of(A).question
    assert chats.clear_question(B, until=T0)
    assert chats.clear_report(A) and not chats.clear_report(A) and not chats.clear_question(B)
    assert chats.chat_of(A).report is None and chats.chat_of(A).question is None
    old._conn.execute(
        "INSERT INTO session_open_questions (session_key, question, asked_at, source, asked_seq,"
        " observed_seq) VALUES (?, '?', ?, 'trailing', 1, 1)",
        (A, T0.isoformat()),
    )
    old._conn.commit()
    assert chats.chat_of(A).questions == ()

    for minutes in (5, 0):
        chats.opened(A, at=T0 + timedelta(minutes=minutes))
        chats.opened(B, at=T0 + timedelta(minutes=minutes - 1))
        chats.person_wrote(id, at=T0 + timedelta(minutes=minutes))
    chat = chats.chat(id)
    assert chat.opened_at == chat.person_wrote_at == T0 + timedelta(minutes=5)
    chats.hide_lines(B, 4, 6)
    chats.hide_lines(B, 1, 2)
    assert chats.chat(id).hidden == {B: ((1, 2), (4, 6))}


def test_c10_nothing_is_saved_when_the_callers_own_statement_does_not_match(chats):
    chats.saw(seen(A))
    chats.claim(Kind.NEXT, "next", A)
    before, number = chats.chat_of(A), chats.moved_since(0)[1]
    for save in (
        lambda: chats.saw(seen(C), also=[NOTHING]),
        lambda: chats.tie("next", B, also=[NOTHING]),
        lambda: chats.add_session(A, B, also=[NOTHING]),
        lambda: chats.name(A, "t", By.AGENT, also=[NOTHING]),
        lambda: chats.claim(Kind.CUT, "t", A, line=1, also=[NOTHING]),
        lambda: chats.hand_over("next", also=[NOTHING]),
    ):
        with pytest.raises(NotMatched) as error:
            save()
        assert error.value.expected == 1 and error.value.found == 0
    assert chats.chat_of(A) == before and chats.moved_since(number) == (set(), number)
    assert chats.chat_of(C) is None


def test_moves_are_read_once_the_core_makes_them(chats, old):
    id = two_sessions(chats)
    old._conn.executescript(
        "CREATE TABLE chat_moves (chat_id TEXT, n INTEGER, from_session_key TEXT, from_line"
        " INTEGER, to_session_key TEXT, to_line INTEGER, at REAL, why TEXT,"
        " PRIMARY KEY (chat_id, n));"
        "INSERT INTO chat_moves VALUES"
        f" ('{id}', 1, '', NULL, '{A}', 0, {T0.timestamp()}, 'start'),"
        f" ('{id}', 2, '{A}', 12, '{B}', NULL, '{T0.isoformat()}', 'limit');"
    )
    first, second = chats.chat(id).moves
    assert (first.source, first.line, first.target, first.why) == (None, NOT_KNOWN, A, "start")
    assert (second.number, second.source, second.line, second.target) == (2, A, 12, B)
    assert first.target_line == 0 and second.target_line is NOT_KNOWN
