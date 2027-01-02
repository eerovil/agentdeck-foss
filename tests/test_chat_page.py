"""The rewritten chat page's server side (#6735). The names p1–p12 are those of the issue's
"Acceptance v1"; the browser's half is in ``test_chat_page_browser.py``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import unescape
from types import SimpleNamespace

import pytest
from test_core import deck, until  # noqa: F401 -- ``deck`` is a fixture
from test_core_page import Page

from agentdeck.chats import Chats, Seen
from agentdeck.config import AccountConfig
from agentdeck.core.records import TAKEN
from agentdeck.db import Db
from agentdeck.providers import PROVIDERS
from agentdeck.providers._tailcache import TranscriptTailCache
from agentdeck.providers.claude_code.transcripts import fork_ref, read_events
from agentdeck.providers.claude_code.worker_client import ClaudeWorkerClient
from agentdeck.saving import NotSaved, Saver, Statement, Step
from agentdeck.web.chat import watch as watch_module
from agentdeck.web.chat.story import FORM, Senders
from agentdeck.web.side_chat import side_brief
from agentdeck.work_message import HEADER

A, B = "claude_code:test:s-c1", "claude_code:test:s-c2"
CODEX_CHAT = "01a27a6e-ac84-7b01-957c-e29bf6cffc9b"


COMPACTION = {"type": "system", "subtype": "compact_boundary", "isSidechain": False}


def line(text: str, role: str = "assistant", **also) -> dict:
    """A line as Claude Code writes it."""
    content = [{"type": "text", "text": text}] if role == "assistant" else text
    return {
        "type": role,
        "uuid": f"u-{text}",
        "timestamp": "2026-12-28T07:41:00Z",
        "message": {"role": role, "content": content} | also.pop("message", {}),
    } | also


class Viewer:
    """An open page: what reader.js does with the news, on a list."""

    def __init__(self, page: ChatPage, lines: list[list[str]] | None = None) -> None:
        self.page = page
        self.lines = lines if lines is not None else page.first_lines()
        self.news: list[dict] = []
        self.sends: list[dict] = []
        self.id = ""
        self._stream = None

    async def connect(self) -> None:
        self._stream = self.page.pages.watches.stream(self.page.chat)
        while not self.id:
            await self._one()
        self.say(shown=[[name, print_] for name, print_, _ in self.lines])

    async def leave(self) -> None:
        await self._stream.aclose()
        self.id = ""

    def say(self, shown=None, earlier=None, presses=None) -> None:
        self.page.pages.watches.asked(self.page.chat, self.id, shown, earlier, presses or {})

    async def _one(self) -> dict:
        raw = await anext(self._stream)
        assert raw.startswith("event: story\ndata: ") and raw.count("\n") == 3
        news = json.loads(raw.split("data: ", 1)[1])
        self.news.append(news)
        self.id = news.get("hello", self.id)
        self.sends = news.get("sends", self.sends)
        if "lines" in news:
            self._apply(news)
        return news

    def _apply(self, news: dict) -> None:
        known = {name: (print_, html) for name, print_, html in self.lines}
        told = [item["name"] for item in news["lines"]]
        rest = [item for item in self.lines if item[0] not in {*told, *news["gone"]}]
        names = [name for name, _, _ in rest]
        at = len(rest) if news["next"] is None else names.index(news["next"])
        made = [
            [item["name"], item["print"], item["html"]]
            if "html" in item
            else [item["name"], *known[item["name"]]]
            for item in news["lines"]
        ]
        self.lines = rest[:at] + made + rest[at:]

    async def until(self, true, seconds: float = 8) -> None:
        async with asyncio.timeout(seconds):
            while not true():
                await self._one()

    def words(self) -> list[str]:
        return [words(html) for _, _, html in self.lines]


def words(html: str) -> str:
    """A line's text, and its writer in front when the page names one."""
    if 'class="ev-line' in html or "leg-switch" in html:
        return "--moved--"
    writer = re.search(r'ev-from">([^<]*)<', html)
    text = re.search(r'<div class="ev-text">([^<]*)</div>', html)
    return (f"{writer[1]}: " if writer else "") + (text[1] if text else "")


class ChatPage(Page):
    """The deck's web part with one chat of two sessions, A and B."""

    at = A  # the session whose address is opened

    def log(self, session: str = "s-c1"):
        return self.deck.folder / "claude/projects/fake" / f"{session}.jsonl"

    def write(self, *lines: dict, session: str = "s-c1") -> None:
        with self.log(session).open("a") as log:
            log.writelines(json.dumps(item) + "\n" for item in lines)

    def moves(self, *moves: tuple[str, int | None, str, int]) -> None:
        """What #6661's core will save of a chat's moves."""
        with sqlite3.connect(self.deck.folder / "deck.db") as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS chat_moves (chat_id TEXT, n INTEGER,"
                " from_session_key TEXT, from_line INTEGER, to_session_key TEXT, to_line INTEGER,"
                " at TEXT, why TEXT, PRIMARY KEY (chat_id, n))"
            )
            count = db.execute("SELECT count(*) FROM chat_moves").fetchone()[0]
            now = datetime.now(UTC).isoformat()
            for number, move in enumerate(moves, count + 1):
                db.execute(
                    "INSERT INTO chat_moves VALUES (?, ?, ?, ?, ?, ?, ?, 'limit')",
                    (self.chat, number, *move, now),
                )

    @property
    def pages(self):
        return self.app.state.chat_pages

    def first_lines(self) -> list[list[str]]:
        """The lines a new page is opened with, read from its HTML as reader.js does."""
        html = self.ask("GET", f"/sessions/{self.at}").text
        inside = html.split('<div class="transcript"', 1)[1].split('<div class="chat-bubbles"')[0]
        parts = re.split(r"<!--line (\S+) (\S+) (.*?)-->", inside)[1:]
        return [
            [parts[n], parts[n + 1], parts[n + 3].removesuffix("</div>\n  ").strip()]
            for n in range(0, len(parts), 4)
        ]

    def fresh(self) -> list[tuple[str, str]]:
        """What a page opened now would show."""

        async def read():
            part, _ = await self.pages.watches._make(self.chat).first()
            return [(block.name, block.print) for block in part.blocks]

        return self.run(read())

    def post(self, send_id: str, text: str = "hello", **also):
        return self.ask(
            "POST", f"/sessions/{A}/messages", json={"id": send_id, "text": text}, **also
        )


@pytest.fixture
def page(deck, monkeypatch):  # noqa: F811
    monkeypatch.setattr(watch_module, "LOOK_S", 0.02)
    monkeypatch.setattr(watch_module, "AGAIN_S", 0.02)
    deck.chat()
    deck.workers.clear()
    runner = asyncio.Runner()
    made = ChatPage(deck, runner)
    made.log().parent.mkdir(parents=True)
    head = {"cwd": str(deck.folder / "c1")}
    made.write(line("start", "user", **head))
    made.write(line("in b", "user", **head), session="s-c2")
    provider = PROVIDERS["claude_code"]
    workers = dict(provider._workers)
    old = Db(deck.folder / "deck.db")
    old.close()
    chats = Chats(deck.folder / "deck.db")
    chats.saw([Seen(A, "claude_code:test", "a", str(deck.folder / "c1"), "interactive")])
    chats.add_session(A, B)
    chats.close()
    made.open()
    made.chat = deck.name = made.state.chat_identity_key(A)
    deck.door.saver.save(
        Step((Statement("UPDATE core_chats SET id = ? WHERE id = 'c1'", (deck.name,), 1),))
    )
    yield made
    runner.close()
    provider.make_client = ClaudeWorkerClient
    provider._workers = workers


@pytest.mark.parametrize("asked", ("", "?chat_page=today", "?chat_page=new", "?as=today"))
def test_r2_an_old_link_or_choice_opens_the_chat(page, asked):
    """Links and a browser's cookie from when there were two chat pages (#6948)."""
    old = {"cookie": "agentdeck_chat_page=today"}
    answer = page.ask("GET", f"/sessions/{A}{asked}", headers=old)
    assert answer.status_code == 200 and "set-cookie" not in answer.headers
    assert "chat-page" in answer.text and "/static/chat/page.js" in answer.text


def test_what_the_person_writes_carries_the_decks_waiting_notes(page):
    """#7035: an epic's chat reads that a part was answered before the owner's next words."""
    page.app.state.pending_events.add(page.chat, "epic-answer:x", "It was answered.")
    for _ in range(2):  # the second is the browser's repeat of the same press
        assert page.post("note-press-00001", "What next?").status_code == 200
    assert page.post("note-press-00002", "And then?").status_code == 200
    first, second = (page.deck.door.send_of(f"note-press-0000{n}") for n in (1, 2))
    assert (first.text, first.notes) == ("What next?", ["It was answered."])
    assert (second.text, second.notes) == ("And then?", [])


def test_p1_a_chat_that_came_back_reads_in_the_order_it_happened(page):
    """A, then B, then A again: with the moves saved, and a line that came late to A's first
    stretch stays there. Without them, the sessions follow each other whole."""
    page.write(line("a2"))
    page.write(line("b2"), session="s-c2")
    page.write(line("late a"), line("a4"))
    plain = [words(html) for _, _, html in page.first_lines()]
    a, b = ["Start text: start", "a2", "late a"], ["Start text: in b", "b2"]
    assert plain == [*b, "--moved--", *a, "a4"]
    page.moves(("", None, A, 0), (A, 2, B, 0), (B, 2, A, 3))
    told = [words(html) for _, _, html in page.first_lines()]
    assert told == [*a, "--moved--", *b, "--moved--", "a4"]
    names = [name for name, _, _ in page.first_lines()]
    assert names[3] == "move-2" and names[6] == "move-3" and len(set(names)) == 8


def test_p2_a_page_that_was_away_catches_up_over_moves(page):
    """901 lines came to two sessions meanwhile, and a line the page shows had changed."""
    page.moves(("", None, A, 0))
    page.write(*(line(f"a{n}") for n in range(3)))
    viewer = Viewer(page)
    before = len(viewer.lines)
    page.write(*(line(f"a-more{n}") for n in range(450)))
    page.write(*(line(f"b{n}") for n in range(450)), session="s-c2")
    page.moves((A, 454, B, 1), (B, 451, A, 454))
    page.write(line("last"))
    text = page.log().read_text().replace('"text": "a1"', '"text": "A1"')
    page.log().write_text(text)

    async def away():
        await viewer.connect()
        await viewer.until(lambda: len(viewer.lines) >= before + 901)
        await viewer.until(lambda: "A1" in viewer.words())
        await viewer.leave()

    page.run(away())
    fresh = page.fresh()
    assert [(name, print_) for name, print_, _ in viewer.lines][-len(fresh) :] == fresh
    shown = viewer.words()
    assert shown[:4] == ["Start text: start", "a0", "A1", "a2"]
    assert shown.index("a-more449") < shown.index("b0") < shown.index("last")
    assert len({name for name, _, _ in viewer.lines}) == len(viewer.lines) == before + 901 + 1


@pytest.mark.parametrize("how", ("fails", "reads as empty"))
def test_p3_a_failed_read_takes_nothing_away(page, monkeypatch, how):
    page.moves(("", None, A, 0), (A, 1, B, 1), (B, 1, A, 1))
    page.write(line("a2"))
    provider = PROVIDERS["claude_code"]
    load = provider.load_transcript
    broken = True

    async def fails(account, session, **also):
        if broken and session.key == B:
            if how == "reads as empty":
                return replace(await load(account, session, **also), events=[], total_events=0)
            raise OSError("gone for now")
        return await load(account, session, **also)

    viewer = Viewer(page)
    lines = list(viewer.lines)
    monkeypatch.setattr(provider, "load_transcript", fails)

    async def look():
        nonlocal broken
        await viewer.connect()
        await viewer.until(lambda: any(news.get("trouble") for news in viewer.news))
        assert viewer.lines == lines
        page.write(line("a3"))
        broken = False
        await viewer.until(lambda: viewer.news[-1].get("trouble") == "")
        await viewer.until(lambda: "a3" in viewer.words())
        await viewer.leave()

    page.run(look())
    assert not any(news.get("more") for news in viewer.news), "there is nothing earlier"
    assert viewer.lines[: len(lines)] == lines and len(viewer.lines) == len(lines) + 1


@pytest.mark.parametrize("error", (NotSaved, RuntimeError))
def test_p3_a_look_that_breaks_is_done_again(page, monkeypatch, error):
    """The log does not grow again, so the line that it was about must not be lost."""
    copy, left = Senders.copy, [error("database is locked")]

    def breaks(senders):
        if left:
            raise left.pop()
        copy(senders)

    viewer = Viewer(page)

    async def look():
        await viewer.connect()
        await viewer.until(lambda: viewer.news[-1].get("trouble") == "")
        monkeypatch.setattr(Senders, "copy", breaks)
        page.write(line("mine", "user", uuid="g-mine"))
        await viewer.until(lambda: any("mine" in text for text in viewer.words()))
        await viewer.until(lambda: viewer.news[-1].get("trouble") == "")
        await viewer.leave()

    page.run(look())
    assert any(news.get("trouble") for news in viewer.news)


def test_p3_a_chat_that_cannot_be_read_does_not_count_as_opened(page, monkeypatch):
    opened = []

    async def note(_app, work_id, at=None):
        opened.append(work_id)

    monkeypatch.setattr(
        "agentdeck.web.work_view.chat_work_id", lambda *_, **__: "github_issue:o/r#1"
    )
    monkeypatch.setattr("agentdeck.web.work_view.note_work_opened", note)
    with monkeypatch.context() as broken:
        broken.setattr(Senders, "copy", lambda _: (_ for _ in ()).throw(NotSaved("locked")))
        page.write(line("mine", "user", uuid="g-mine"))
        answer = page.ask("GET", f"/sessions/{A}")
        assert answer.status_code == 200 and "mine" not in answer.text
    assert opened == []
    assert "mine" in page.ask("GET", f"/sessions/{A}").text
    assert opened == ["github_issue:o/r#1"]


def test_no_contact_shows_from_the_start(page):
    assert page.deck.door.chat(page.chat).working is None
    html = page.ask("GET", f"/sessions/{A}").text
    assert re.search(r"data-chat-working[^>]*>\s*No contact<", html)


def test_p4_earlier_lines_come_once_also_over_a_break(page):
    page.write(*(line(f"a{n}") for n in range(900)))
    viewer = Viewer(page)
    assert len(viewer.lines) == 400
    top = viewer.lines[0][0]

    async def look():
        await viewer.connect()
        viewer.say(earlier=top)
        await viewer.until(lambda: any(news.get("earlier") == top for news in viewer.news))
        assert len(viewer.lines) == 800
        # The answer was lost on the way for the page: it connects and asks for the same again.
        await viewer.leave()
        viewer.news.clear()
        await viewer.connect()
        viewer.say(earlier=top)
        await viewer.until(lambda: any(news.get("earlier") == top for news in viewer.news))
        assert len(viewer.lines) == 800
        while len(viewer.lines) < 903:
            viewer.news.clear()
            viewer.say(earlier=viewer.lines[0][0])
            await viewer.until(lambda: any("earlier" in news for news in viewer.news))
        await viewer.leave()

    page.run(look())
    head = ["Start text: in b", "--moved--", "Start text: start"]
    assert viewer.words() == head + [f"a{n}" for n in range(900)]
    assert viewer.news[-1].get("more", False) is False


def test_p5_a_message_goes_from_bubble_to_line_in_one_step(page):
    """The states on the way; then a line, joined of three messages, takes their bubbles."""
    deck = page.deck  # noqa: F811
    viewer = Viewer(page)

    async def on_its_way():
        await viewer.connect()
        await viewer.until(lambda: len(viewer.sends) == 3)

    for n in (1, 2, 3):
        assert page.post(f"press-00000000000{n}", f"words {n}").json()["state"] == "waiting"
    page.run(on_its_way())
    assert [row["words"] for row in viewer.sends] == [viewer.sends[0]["words"]] * 3
    assert viewer.sends[0]["words"].startswith("On its way")
    for n in (1, 2, 3):
        deck.door.saver.save(
            Step(
                (
                    Statement(
                        "UPDATE core_sends SET state = ?, provider_id = ?, session = ?"
                        " WHERE id = ?",
                        (TAKEN, f"given-{n}", A, f"press-00000000000{n}"),
                        1,
                    ),
                )
            )
        )
    page.write(
        line(
            "words 1 2 3", "user", uuid="given-3", mergedSendUuids=["given-1", "given-2", "given-3"]
        )
    )

    async def read():
        await viewer.until(lambda: viewer.sends == [])
        await viewer.leave()

    page.run(read())
    with_line = next(
        news for news in viewer.news if news.get("lines") and news["lines"][-1].get("sends")
    )
    assert with_line["lines"][-1]["sends"] == [f"press-00000000000{n}" for n in (1, 2, 3)]
    assert viewer.news.index(with_line) < next(
        at for at, news in enumerate(viewer.news) if news.get("sends") == []
    )


def test_p6_p7_the_same_press_twice_is_one_message(page):
    """The answer of the first was lost after the save: a repeat gives how it stands, and so
    does the question about it. One that never came is told as such."""
    deck = page.deck  # noqa: F811
    for _ in range(2):
        assert page.post("press-000000000001").json() == {"state": "waiting", "reason": ""}
    assert len(deck.door.open_sends(deck.name)) == 1
    viewer = Viewer(page)

    async def ask():
        await viewer.connect()
        now = datetime.now(UTC).timestamp()
        viewer.say(presses={"press-000000000001": now, "press-000000000002": now})
        await viewer.until(lambda: any("fates" in news for news in viewer.news))
        await viewer.leave()

    page.run(ask())
    fates = next(news["fates"] for news in viewer.news if "fates" in news)
    assert {id: fate["state"] for id, fate in fates.items()} == {
        "press-000000000001": "waiting",
        "press-000000000002": "never seen",
    }


def test_p8_what_is_refused_was_not_saved_and_a_secret_leaves_no_trace(page, caplog):
    deck = page.deck  # noqa: F811
    caplog.set_level(logging.DEBUG)
    secret = "hunter2-value"
    for text in ("", "  \n", f"look\n/secret NAME {secret}", f"in the middle /secret X {secret}"):
        answer = page.post("press-000000000001", text)
        assert answer.status_code == 422 and answer.json()["refused"], text
        assert secret not in answer.text
    assert page.post("short").status_code == 422
    assert page.post("press-000000000001", "Stuck?").status_code == 422
    assert deck.door.open_sends(deck.name) == []
    for file in deck.folder.glob("deck.db*"):
        assert secret.encode() not in file.read_bytes()
    assert secret not in caplog.text
    assert page.post("press-000000000001", "fine").status_code == 200
    # The same id with other words: refused, and the first one stands.
    assert page.post("press-000000000001", "other").status_code == 422
    assert [row.text for row in deck.door.open_sends(deck.name)] == ["fine"]


def test_p9_who_wrote_a_line(page):
    deck = page.deck  # noqa: F811
    for id, sender in (("one", "person"), ("two", "agent:x"), ("three", "agent:y")):
        deck.door.send(id, chat=deck.name, sender=sender, text=id)
        deck.door.saver.save(
            Step(
                (
                    Statement(
                        "UPDATE core_sends SET provider_id = ? WHERE id = ?", (f"g-{id}", id), 1
                    ),
                )
            )
        )
    page.write(
        line("one", "user", uuid="g-one"),
        line("two", "user", uuid="g-two"),
        line("both", "user", uuid="g-two", mergedSendUuids=["g-two", "g-three"]),
        line("typed", "user", entrypoint="cli"),
        line("who knows", "user"),
        line("by the deck's own start", "user", entrypoint="sdk-cli"),
        session="s-c2",
    )
    shown = [words(html) for _, _, html in page.first_lines()]
    for expected in (
        "one",
        "Another agent: two",
        "Another agent: both",
        "Written outside the deck: typed",
        "Sender not known: who knows",
        "Sender not known: by the deck's own start",
    ):
        assert expected in [text.replace("&#39;", "'") for text in shown]


def read(html: str) -> str:
    """All that a person can read of a line, folded parts too."""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


STAND_IN = "This answer is from the owner's stand-in, an AI helper, not from the owner. Act on it."
LOOK = (
    "🙋 Stand-in: the next look, in the same conversation\n\nWhy now:\n- open questions: one"
    "\n\nYour folder: /x\n\nEverything else you were told still holds."
)
FROM_AGENT = (
    HEADER.format(target="o/r#1", sender="the chat of o/r#2") + "\n\nUse mGBA.\n\nAct on it."
)


@pytest.mark.parametrize(
    ("id", "text", "shown"),
    [
        # A1: the core saves the deck's own messages as a person's; the id tells.
        ("wc-msg:w:merged", "AgentDeck: o/r#1 (abc) merged. Check it.", "● Merged r#1"),
        (
            "mac-runner:x",
            "Your Mac command finished (run x, exit 0).",
            "● Your Mac command finished",
        ),
        ("agent-message:x", FROM_AGENT, "● From r#2: Use mGBA. Act on it."),
        ("press-1", LOOK, "● 🙋 Stand-in · open questions: one"),
        # F1: a person's words stay theirs, however they begin.
        ("press-1", "AgentDeck: is slow. " * 60, "AgentDeck: is slow."),
        ("voice-1", "Review of o/r#1 at abc: what?", "Review of o/r#1 at abc: what?"),
        # A6, A7: only the words are in the bubble.
        ("press-1", side_brief("k") + "Why so slow?", "Why so slow?"),
        ("press-1", f"My answer:\n\nYes\n\n{STAND_IN}", "My answer: Yes"),
    ],
)
def test_automatic_text_of_a_sent_message_is_folded(page, id, text, shown):
    handed(page.deck, id, "person")
    page.write(line(text, "user", uuid=f"g-{id}"), session="s-c2")
    html = [html for name, _, html in page.first_lines() if name.startswith("1.")][-1]
    folds, _, bubble = html.partition('<div id="event-')
    if shown.startswith("● "):
        assert not bubble and 'class="ev deck-notice"' in folds
        assert read(folds).startswith(shown)
    else:
        assert 'class="ev user"' in bubble and "deck-notice-label" not in bubble
        assert shown in read(bubble) and "stand-in, an AI" not in read(bubble)
        assert ("deck-notes" in folds) is (id == "press-1" and "slow. A" not in text)
    # Nothing is taken away: the whole message is behind the tap.
    assert read(text) in read(html)


def test_a_stand_ins_answer_in_the_question_box_is_named_as_its(page):
    given = {"type": "tool_result", "tool_use_id": "t", "content": "Your questions have been"}
    result = {"questions": [{"question": "Which?"}], "answers": {"Which?": f"Red\n\n{STAND_IN}"}}
    page.write(line([given], "user", toolUseResult=result), session="s-c2")
    html = [html for name, _, html in page.first_lines() if name.startswith("1.")][-1]
    fold, _, bubble = html.partition('<div id="event-')
    assert STAND_IN in unescape(fold) and STAND_IN not in unescape(bubble)
    assert "Your stand-in" in bubble and "<bdi>Red</bdi>" in bubble


def test_words_joined_to_automatic_text_stay_in_sight(page):
    for id in ("press-1", "press-2"):
        handed(page.deck, id, "person")
    for text in (f"Yes\n\n{STAND_IN}", LOOK):
        page.write(
            line(
                f"{text}\n\nAnd fix this too.",
                "user",
                uuid="g-press-1",
                mergedSendUuids=["g-press-1", "g-press-2"],
            ),
            session="s-c2",
        )
    for html in [html for name, _, html in page.first_lines() if name.startswith("1.")][-2:]:
        assert "<details" not in html and "And fix this too." in html


def test_automatic_text_is_folded_without_a_record(page):
    page.log().write_text("")
    page.write(
        line("Describe the architecture. " * 30, "user", cwd=str(page.deck.folder / "c1")),
        line(FROM_AGENT, "user"),
        line("Fix it. " * 100, "user"),
    )
    first, agent, later = [html for name, _, html in page.first_lines() if name.isdigit()]
    assert "ev deck-notice" in first and read(first).startswith("● Start text: Describe")
    assert "ev deck-notice" in agent and read(agent).startswith("● From r#2: Use mGBA.")
    assert words(later).startswith("Sender not known: Fix it.")


def handed(deck, id: str, sender: str) -> None:  # noqa: F811
    """A message that the core gave to an agent under the id ``g-<id>``."""
    deck.door.send(id, chat=deck.name, sender=sender, text=id)
    given = Statement("UPDATE core_sends SET provider_id = ? WHERE id = ?", (f"g-{id}", id), 1)
    deck.door.saver.save(Step((given,)))


def codex_message(text: str, given: str | None) -> tuple[dict, dict]:
    """The two lines that Codex 0.180.0 writes of a message."""
    at, turn = "2026-12-28T07:41:00Z", "01a27a6e-ac84-7b01-957c-000000000001"
    said = {
        "type": "message",
        "id": f"msg-{text}",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "internal_chat_message_metadata_passthrough": {"turn_id": turn},
    }
    item = {
        "type": "UserMessage",
        "id": f"item-{text}",
        "content": [{"type": "text", "text": text}],
    }
    done = {
        "type": "item_completed",
        "thread_id": CODEX_CHAT,
        "turn_id": turn,
        "item": item | ({"client_id": given} if given else {}),
        "started_at_ms": 1,
        "completed_at_ms": 1,
    }
    return (
        {"timestamp": at, "type": "response_item", "payload": said},
        {"timestamp": at, "type": "event_msg", "payload": done},
    )


@pytest.fixture
def codex_log(page, deck):  # noqa: F811
    """A Codex chat's log; ``page`` opens that chat."""
    root = deck.folder / "codex"
    log = root / f"sessions/2026/12/28/rollout-2026-12-28T07-40-00-{CODEX_CHAT}.jsonl"
    log.parent.mkdir(parents=True)
    head = {
        "id": CODEX_CHAT,
        "timestamp": "2026-12-28T07:40:00Z",
        "cwd": str(deck.folder / "c1"),
        "originator": "agentdeck",
        "cli_version": "0.180.0",
    }

    def write(*lines: dict) -> None:
        with log.open("a") as file:
            file.writelines(json.dumps(item) + "\n" for item in lines)

    write({"timestamp": head["timestamp"], "type": "session_meta", "payload": head})
    write(*codex_message("begin", None))
    page.config.accounts.append(AccountConfig(provider="codex", label="main", config_dir=str(root)))
    page.open()
    (account,) = [one for one in page.app.state.accounts if one.root == root]
    (session,) = page.run(PROVIDERS["codex"].scan_sessions(account))
    page.state.update_session(session)
    page.at, page.chat = session.key, page.state.chat_identity_key(session.key)
    return write


def test_s1_s3_a_codex_message_says_who_sent_it(page, codex_log):
    for id, sender in (("mine", "person"), ("theirs", "agent:x"), ("lost", "person")):
        handed(page.deck, id, sender)
    codex_log(
        *codex_message("mine", "g-mine"),
        *codex_message("theirs", "g-theirs"),
        *codex_message("steered", "agentdeck-steer"),
        *codex_message("no id", None),
        codex_message("cut off", "g-lost")[0],
        codex_message("lost", "g-lost")[1],  # of other words: it names nothing
    )
    for _ in range(2):  # the second is a reload
        assert [words(html) for _, _, html in page.first_lines()][1:] == [
            "mine",
            "Another agent: theirs",
            "Sender not known: steered",
            "Sender not known: no id",
            "Sender not known: cut off",
        ]


def test_s2_a_codex_message_drawn_before_its_id_gets_its_name(page, codex_log):
    handed(page.deck, "mine", "person")
    said, done = codex_message("mine", "g-mine")
    viewer = Viewer(page)

    async def look():
        await viewer.connect()
        codex_log(said)
        await viewer.until(lambda: "Sender not known: mine" in viewer.words())
        before = len(viewer.news)
        codex_log(done)
        await viewer.until(lambda: "mine" in viewer.words())
        told = [item["name"] for news in viewer.news[before:] for item in news.get("lines", ())]
        await viewer.leave()
        return told

    told = page.run(look())
    assert told == [viewer.lines[-1][0]], "only that line was told again"
    assert [text for text in viewer.words() if "mine" in text] == ["mine"]


def test_s5_a_line_that_the_agents_program_wrote_has_no_sender(page):
    stopped = ("[Request interrupted by user]", "[Request interrupted by user for tool use]")
    handed(page.deck, "same words", "agent:x")
    page.write(
        *(
            line(
                text, "user", entrypoint=how, message={"content": [{"type": "text", "text": text}]}
            )
            for text in stopped
            for how in ("sdk-cli", "cli")
        ),
        line(stopped[0], "user", uuid="g-same words"),
        line(f"{stopped[0]} why?", "user"),
    )
    shown = [words(html) for _, _, html in page.first_lines()]
    assert shown[-6:] == [
        *(text for text in stopped for _ in range(2)),
        f"Another agent: {stopped[0]}",
        f"Sender not known: {stopped[0]} why?",
    ]


def test_p9_a_first_line_from_outside_the_deck_is_no_start_text(page):
    page.log().write_text("")
    page.write(line("typed first", "user", entrypoint="cli", cwd=str(page.deck.folder / "c1")))
    shown = [words(html) for _, _, html in page.first_lines()]
    assert "Written outside the deck: typed first" in shown
    assert "Start text: in b" in shown


def test_p9_senders_are_copied_with_no_page_open_and_by_two_programs(page):
    """What the core has forgotten is still told, and the row is copied once."""
    deck = page.deck  # noqa: F811
    path = deck.folder / "deck.db"

    def give(*numbers: int) -> None:
        for n in numbers:
            deck.door.send(f"send-{n}", chat=deck.name, sender="person", text=f"m{n}")
            deck.door.saver.save(
                Step(
                    (
                        Statement(
                            "UPDATE core_sends SET provider_id = ? WHERE id = ?",
                            (f"g-{n}", f"send-{n}"),
                            1,
                        ),
                    )
                )
            )

    give(*range(5))
    one, two = (Senders(Saver(path, (FORM,))) for _ in range(2))

    async def both():
        await asyncio.gather(*(asyncio.to_thread(copier.copy) for copier in (one, two)))

    page.run(both())
    give(5)
    following = page.pages.follow

    async def follow():
        task = asyncio.create_task(following())
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(5):
                while len(one.of([f"g-{n}" for n in range(6)])) < 6:
                    await asyncio.sleep(0.02)
        task.cancel()

    page.run(follow())
    deck.door.saver.save(Step((Statement("DELETE FROM core_sends", (), 6),)))
    assert two.of([f"g-{n}" for n in range(6)]) == {
        f"g-{n}": (f"send-{n}", "person") for n in range(6)
    }


def test_p12_a_page_goes_on_over_a_restart_of_the_web_program(page):
    viewer = Viewer(page)
    page.run(viewer.connect())
    page.run(viewer.leave())
    page.write(line("meanwhile", session="s-c1"))
    page.post("press-000000000001")
    page.open()  # another web program: it knows nothing of the page

    async def back():
        await viewer.connect()
        await viewer.until(lambda: "meanwhile" in viewer.words() and viewer.sends)
        await viewer.leave()

    page.run(back())
    assert [row["id"] for row in viewer.sends] == ["press-000000000001"]
    assert page.ask("POST", f"/sessions/{A}/story", json={"stream": "old"}).status_code == 410


def action(page, id, operation):
    return page.ask("POST", f"/sessions/{A}/messages/{operation}", json={"id": id})


def test_w1_close_before_save_or_after_waiting_or_handover(page):
    first, second, third = (f"press-00000000000{i}" for i in range(3))
    for _ in range(2):
        assert action(page, first, "close").json()["state"] == "cancelled"
    assert page.post(first).status_code == 422
    assert page.post(second).status_code == 200
    assert action(page, second, "close").json()["state"] == "cancelled"
    assert page.post(third).status_code == 200
    page.deck.door.saver.save(
        Step((Statement("UPDATE core_sends SET state = 'handing over' WHERE id = ?", (third,), 1),))
    )
    assert action(page, third, "close").json()["state"] == "handing over"


def test_w4_cancel_and_repeat_are_core_decisions(page):
    first, second = "press-000000000001", "press-000000000002"
    assert page.post(first).status_code == 200
    assert action(page, first, "cancel").json()["state"] == "cancelled"
    assert page.post(second).status_code == 200
    assert action(page, second, "again").status_code == 422
    page.deck.door.saver.save(
        Step((Statement("UPDATE core_sends SET state = 'not sent' WHERE id = ?", (second,), 1),))
    )
    for _ in range(2):
        assert action(page, second, "again").json()["id"] == second + ":again"
    assert [row.id for row in page.deck.door.open_sends(page.chat)] == [second + ":again"]


def test_w8_deck_reset_id_before_target(page, monkeypatch):
    id = "press-000000000003"
    assert page.post(id).status_code == 200
    monkeypatch.setattr("agentdeck.web.chat.page.resolve_session", lambda *_: pytest.fail("reset"))
    assert page.post(id).json()["state"] == "waiting"
    assert page.post(id, "changed").status_code == 422
    assert len(page.deck.door.open_sends(page.chat)) == 1


def test_w5_file_alone_immutable_and_missing(page):
    upload = "upload-000000000001"
    path = f"/sessions/{A}/uploads/{upload}?name=sample.txt"
    data = {"id": "message-0000000001", "chat": page.chat, "files": [upload]}
    for content, status in [(b"words", 200), (b"words", 200), (b"other", 409)]:
        assert page.ask("PUT", path, content=content).status_code == status

    def send(**changes):
        return page.ask("POST", f"/sessions/{A}/messages", json=data | changes)

    assert send().status_code == 200
    row = page.deck.door.send_of(data["id"])
    from pathlib import Path

    from agentdeck.web.uploads import is_private_upload_path

    file = Path(row.paths[1][0])
    assert file.read_bytes() == b"words" and str(file) in row.text
    assert is_private_upload_path(file)
    file.unlink()
    assert send().status_code == 200
    assert send(files=[]).status_code == 422
    assert send(id="message-0000000002").status_code == 422


def test_w6_secret_line_goes_to_the_ticket_service_only(page, monkeypatch, caplog):
    from agentdeck.session_secrets import IssuedSecret

    calls = []

    async def issue(socket, **args):
        calls.append(args)
        return IssuedSecret("the-ticket", "KEY")

    monkeypatch.setattr("agentdeck.web.chat.sending.issue_runtime_secret", issue)
    id = "message-0000000003"
    for _ in range(2):
        result = page.ask(
            "POST",
            f"/sessions/{A}/secret",
            json={
                "id": id,
                "chat": page.chat,
                "text": "before\n/secret KEY hidden-value\nafter",
            },
        )
        assert result.status_code == 200 and "hidden-value" not in result.text
    assert calls == [dict(session_key=A, action_id=id, name="KEY", value="hidden-value")]
    text = page.deck.door.send_of(id).text
    assert text.startswith("before\n") and text.endswith("\nafter") and "the-ticket" in text
    assert "hidden-value" not in text + caplog.text
    assert action(page, id, "again").status_code == 422


def test_w7_continue_from_returning_account_uses_newest_leg(page):
    id = "a" * 32

    def ask(id):
        return page.ask(
            "POST",
            f"/sessions/{B}/messages",
            json={
                "id": id,
                "text": "first words",
                "chat": page.chat,
                "action": "next",
                "source": A,
                "tail": B,
            },
        )

    # #7035: it is the same chat, so it carries the deck's waiting notes.
    page.app.state.pending_events.add(page.chat, "epic-answer:x", "It was answered.")
    for _ in range(2):
        assert ask(id).status_code == 200
        row = page.deck.door.send_of(id)
        assert row.notes == ["It was answered."]
        assert row.kind == "start" and row.chat == page.chat
        assert row.asked["session_token"] == id and "first words" in row.text
        assert page.pages.chats.start(id).source == B
    assert ask("b" * 32).status_code == 422
    assert page.deck.door.send_of("b" * 32) is None

    async def pressed():
        """Its link, pressed before the new session has a name, waits for it."""
        from agentdeck.web import routes_pages

        request = SimpleNamespace(app=page.app, query_params={})
        context = {"session_key": None, "starting_state": "lost"}
        return routes_pages._start_under_way(request, id, context)

    assert page.run(pressed()) == (True, "/")
    assert action(page, id, "close").json()["state"] == "cancelled"
    assert page.pages.chats.start(id) is None
    assert page.run(pressed()) == (False, "/"), "nothing to wait for"
    assert ask("c" * 32).status_code == 200
    notes = page.deck.door.send_of("c" * 32).notes
    assert notes == ["It was answered."], "the closed start gave them back"


@pytest.mark.parametrize("deck_chat", [False, True])
def test_w7_continue_starts_as_todays_page_does(page, monkeypatch, tmp_path, deck_chat):
    """The folder is gone, the account has saved choices, and the words answer the old chat."""
    from agentdeck import meta_chat
    from agentdeck.providers.base import NewSessionDefaults
    from agentdeck.web import routes_actions

    repository = tmp_path / "project"
    (repository / ".git").mkdir(parents=True)
    gone = repository / ".worktrees/issue-1"
    page.config.meta_chat.cwd = str(tmp_path)
    saved = NewSessionDefaults(model="opus", effort="high")
    monkeypatch.setattr(routes_actions, "saved_new_session_defaults", lambda *_: saved)
    monkeypatch.setattr(meta_chat, "is_deck_chat", lambda *_: deck_chat)
    page.first_lines()
    for key in (A, B):
        page.state.sessions[key] = replace(page.state.sessions[key], cwd=gone)
    asked = dict(chat=page.chat, action="next", source=A, tail=B, deck=deck_chat)

    def start(id, **change):
        sent = page.ask("POST", f"/sessions/{A}/messages", json=asked | {"id": id} | change)
        assert sent.status_code == 200, sent.text
        return page.deck.door.send_of(id)

    assert page.state.person_message_at([page.chat]) is None
    row = start("a" * 32, text="")
    assert page.state.person_message_at([page.chat]) is None, "a press without words answers none"
    assert row.asked["model"] == "opus" and row.asked["effort"] == "high"
    assert row.asked["past_cap"] is True
    assert row.asked["cwd"] == str(tmp_path if deck_chat else repository)
    assert (f"That chat ran in {gone}, which no longer exists" in row.text) is not deck_chat
    assert action(page, "a" * 32, "close").json()["state"] == "cancelled"
    row = start("b" * 32, text="my answer", model="sonnet", effort="low")
    assert row.asked["model"] == "sonnet" and row.asked["effort"] == "low"
    assert page.state.person_message_at([page.chat])
    assert (page.chat in page.state.person_words) is deck_chat


@pytest.mark.parametrize("quiet_minutes, starts_next", [(59, False), (60, True)])
def test_words_to_the_deck_chat_go_on_or_start_its_next_part(
    page, monkeypatch, tmp_path, quiet_minutes, starts_next
):
    page.config.meta_chat.cwd = str(tmp_path)
    page.config.meta_chat.idle_reset_minutes = 60
    monkeypatch.setattr("agentdeck.meta_chat.is_deck_chat", lambda *_: True)
    page.deck.start()
    until(lambda: page.deck.door.chat(page.chat).working is False)
    quiet_since = datetime.now(UTC) - timedelta(minutes=quiet_minutes)
    page.state.sessions[A] = replace(page.state.sessions[A], last_activity=quiet_since)
    asked = dict(id="a" * 32, text="hello", chat=page.chat, deck=True)
    sent = page.ask("POST", f"/sessions/{A}/messages", json=asked)
    assert sent.status_code == 200, sent.text
    assert (page.deck.door.send_of("a" * 32).kind == "start") is starts_next


def test_w7_history_shortened_before_send(page, monkeypatch):
    monkeypatch.setattr(PROVIDERS["claude_code"], "fork_refusal", lambda *_: None)
    page.write(line("done"), line("next", "user"))
    link = f"/sessions/{A}?writing=cut&line=2"
    assert "New Work from reply 2" in page.ask("GET", link).text

    def submit(send):
        return page.ask(
            "POST",
            f"/sessions/{A}/messages",
            json=dict(
                id=send, text="hello", chat=page.chat, action="cut", source=A, line=2, cut="u-done"
            ),
        )

    accepted = "a" * 32
    assert submit(accepted).status_code == 200
    page.write(COMPACTION)
    assert submit(accepted).status_code == 200
    assert len(page.pages.chats.chat(page.chat).starts) == 1
    send = "c" * 32
    response = submit(send)
    assert response.status_code == 422
    assert "history was shortened" in response.text
    assert page.deck.door.send_of(send) is None
    assert page.pages.chats.start(send) is None


def test_w7_marker_during_cold_read_and_failed_append(page, monkeypatch):
    def append_after_read(path, **cursor):
        read = read_events(path, **cursor)
        if not cursor:
            page.write(COMPACTION)
        return read

    cache = TranscriptTailCache(append_after_read, 4)
    path = page.log()
    assert cache.read_tail(path).total_events == 1
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("read failed")

        patch.setattr(type(path), "open", fail)
        with pytest.raises(OSError):
            cache.read_tail(path)
    assert cache.read_tail(path).fork_after == 2


def test_w7_concurrent_reads_count_one_append_once(page):
    def overlap(path, **cursor):
        read = read_events(path, **cursor)
        if cursor:
            cache.read_events = read_events
            assert cache.read_tail(path).total_events == 2
        return read

    cache = TranscriptTailCache(overlap, 4)
    path = page.log()
    assert cache.read_tail(path).total_events == 1
    page.write(line("done"), COMPACTION)
    assert cache.read_tail(path).total_events == 2
    assert cache.read_tail(path).fork_after == 3


def test_w7_only_complete_main_compaction_limits_forks(page):
    cache = TranscriptTailCache(read_events, 4)
    path = page.log()
    page.write(line("finished"), line("next", "user"))

    with path.open("a") as log:
        log.write(json.dumps(COMPACTION))
    assert fork_ref(path, 2) == "u-finished"
    assert cache.read_tail(path).fork_after == 0
    with path.open("a") as log:
        log.write("\n")
    assert cache.read_tail(path).fork_after == 4
    assert fork_ref(path, 2) is None
    page.write(COMPACTION | {"isSidechain": True}, line("<local-command-stdout>x", "user"))
    assert cache.read_tail(path).fork_after == 4
    assert fork_ref(path, 2) is None


@pytest.mark.parametrize("kind", ["side", "cut"])
def test_w7_one_fork_from_the_displayed_reply(page, monkeypatch, kind):
    provider = PROVIDERS["claude_code"]
    monkeypatch.setattr(provider, "fork_refusal", lambda *args: None)
    monkeypatch.setattr(provider, "fork_choice", lambda *args: ("finished", None))
    monkeypatch.setattr(provider, "newest_fork", lambda *args: (5, "finished"))
    id = "c" * 32

    def ask(id):
        return page.ask(
            "POST",
            f"/sessions/{A}/messages",
            json={
                "id": id,
                "text": "side question",
                "chat": page.chat,
                "action": kind,
                "source": A,
                "line": 5,
                "cut": "finished",
            },
        )

    page.app.state.pending_events.add(page.chat, "epic-answer:x", "It was answered.")
    assert ask(id).status_code == 200
    row = page.deck.door.send_of(id)
    assert row.kind == "start" and row.chat != page.chat
    assert row.notes == [], "another chat: the notes wait for this one's next message"
    assert row.asked["fork"] == ["s-c1", "finished"]
    assert row.asked["delegated"] is False
    assert page.pages.chats.start(id).handed_over
    if kind == "side":
        assert ask("d" * 32).status_code == 422
    # The runner finished while the web was away. Only the missing link is repaired.
    from agentdeck.web.chat import starts

    at = starts.reconcile(page.deck.door, page.pages.chats)
    assert at and page.pages.chats.session_of(id) is None
    page.deck.door.saver.save(
        Step(
            (
                Statement(
                    "UPDATE core_sends SET session = ?, state = ? WHERE id = ?",
                    ("side", TAKEN, id),
                    1,
                ),
            )
        )
    )
    for _ in range(2):  # what moved since then, then nothing new
        at = starts.reconcile(page.deck.door, page.pages.chats, at)
        assert page.pages.chats.session_of(id) == "claude_code:test:side"
    if kind == "side":
        request = SimpleNamespace(app=page.app)
        talk = page.pages.chats.chat_of("claude_code:test:side").id
        assert starts.context(request, page.pages, talk) == ("", None)
        monkeypatch.setattr(provider, "newest_fork", lambda *args: (9, "later"))
        told, heard = starts.context(request, page.pages, talk)
        assert re.search(rf"chat-read {A} --after \S*5`", told), told
        heard()
        assert starts.context(request, page.pages, talk) == ("", None)
    assert ask(id).status_code == 200
    assert len(page.pages.chats.chat(page.chat).starts) == 1
    if kind == "cut":
        assert ask("d" * 32).status_code == 200
        assert page.deck.door.send_of("d" * 32).chat != row.chat


def test_w7_close_interrupted_claim_without_dispatch(page):
    token = "e" * 32
    from agentdeck.chats import Kind

    page.pages.chats.claim(Kind.NEXT, token, B)
    assert action(page, token, "close").json()["state"] == "cancelled"
    assert page.pages.chats.start(token) is None


def test_w8_deck_first_message_has_one_start(page):
    html = page.ask("GET", "/meta").text
    assert "data-chat-box" in html and "/meta/new" not in html
    data = {"action": "deck", "id": "a" * 32, "text": "first words", "chat": "deck"}

    def ask(**change):
        return page.ask("POST", "/sessions/deck/messages", json=data | change)

    assert ask().status_code == 200
    assert ask().status_code == 200
    assert ask(id="b" * 32).status_code == 422
    row = page.deck.door.send_of(data["id"])
    assert "first words" in row.text and row.asked["role"] == "deck"
    assert len(page.app.state.db.deck_chat_starts()) == 1


def test_w8_work_reassigned(page, monkeypatch):

    from agentdeck.web import routes_works

    target = SimpleNamespace(session_key=A)

    async def detail(app, ref):
        return SimpleNamespace(message_target=target)

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    data = {"work": "demo/project#123", "id": "a" * 32, "text": "hello", "chat": page.chat}

    def send(**change):
        return page.ask("POST", f"/sessions/{A}/messages", json=data | change)

    assert send().status_code == 200
    target.session_key = "elsewhere"
    assert send().status_code == 200
    assert send(id="b" * 32).status_code == 422
    assert len(page.deck.door.open_sends(page.chat)) == 1


def test_w7_handoff_has_one_stable_callback(page):
    id = "c" * 32
    asked = dict(id=id, chat=page.chat, handoff=True, source=A, tail=B, text="")
    for _ in range(2):
        result = page.ask("POST", f"/sessions/{A}/messages", json=asked)
        assert result.status_code == 200, result.text
        text = page.deck.door.send_of(id).text
        assert "mode=handoff-complete" in text
        assert f"session_token={id}" in text and f"/starting/{id}" in text
    asked["handoff"] = False
    assert page.ask("POST", f"/sessions/{A}/messages", json=asked).status_code == 422


def test_the_page_hears_of_a_jump_and_of_its_side_chats_reply(page, monkeypatch):
    """#6799: what today's stream told of other chats. Another's jump moves nothing. While
    the stream is open the owner is in the chat, which a needs-you wait asks (#6956)."""

    from agentdeck.chats import Kind
    from agentdeck.state import chat_topic
    from agentdeck.web.chat import page as chat_page
    from agentdeck.web.work_view import owner_in_chat

    waits = SimpleNamespace(session_key=A, chat_id=page.chat)
    side = "claude_code:test:s-side"
    talk = replace(
        page.state.sessions[A], key=side, last_role="user", last_message_at=datetime.now(UTC)
    )
    page.state.sessions[side] = talk
    saved = SimpleNamespace(starts=[SimpleNamespace(kind=Kind.SIDE, session=side)])
    monkeypatch.setattr(page.pages.chats, "chat", lambda _: saved)
    jumps = page.app.state.chat_jumps

    async def heard():
        assert not owner_in_chat(page.state, waits)
        stream = chat_page._beside(SimpleNamespace(app=page.app), page.chat)
        first = asyncio.create_task(anext(stream))
        while not jumps.listening(page.chat):
            await asyncio.sleep(0.001)
        assert owner_in_chat(page.state, waits)
        jumps.jump("another", "/sessions/x", "x")
        page.state.bus.publish(chat_topic(side))  # the person's own words light nothing
        page.state.sessions[side] = replace(talk, last_role="agent")
        page.state.bus.publish(chat_topic(side))
        dot = await first
        jumps.jump(page.chat, "/sessions/y", "y")
        for _ in range(100):  # more than a queue holds: it drops its oldest
            page.state.bus.publish(chat_topic(page.chat))
        jump = await anext(stream)
        await stream.aclose()
        assert not owner_in_chat(page.state, waits)
        return dot, jump

    dot, jump = page.run(asyncio.wait_for(heard(), 3))
    assert dot.startswith("event: side_reply") and "new reply" in dot
    assert jump.startswith("event: chat_jump") and "/sessions/y" in jump
