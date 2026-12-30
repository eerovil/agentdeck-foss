"""A running Claude chat is told a changed rule once (#6669): scenarios S1-S10, S12 of the
issue's approved Acceptance v1. The transcript lines have the shape Claude Code 2.1 writes."""

import asyncio
import json
import re

import pytest
from test_pending_events import Provider, deck
from test_pending_events import send as send_note

from agentdeck import start_text
from agentdeck.db import Db
from agentdeck.models import Account, InjectResult, Session, SessionStatus
from agentdeck.pending_events import NOTES_HEADING, PendingEvents, split_notes
from agentdeck.providers.claude_code.held_start_text import held_start_text
from agentdeck.providers.claude_code.provider import ClaudeCodeProvider
from agentdeck.providers.codex.provider import CodexProvider
from agentdeck.providers.instructions import (
    GUIDE_OPENING,
    GUIDED_ROLES,
    agentdeck_session_instructions,
    relocation_notice,
)

KEY = "codex:test:sid"
CHAT = "chat-a"


def text(*rules, role="Session role: primary user-facing coordinator."):
    return "\n\n".join([GUIDE_OPENING, "AgentDeck conventions:\n" + "\n".join(rules), role])


TITLE = "- Name this chat yourself; nothing else does. Use `PUT /title`\n  before the turn ends."
SHORT = "- Name this chat yourself; nothing else does. Use at most five words."
POLL = "- Never wait by polling."
MAC = "- Ask before you run anything on the Mac, whatever the reason for it may be."
OLD, NEW = text(TITLE, POLL, MAC), text(SHORT, POLL)


class Log:
    """One chat's transcript."""

    def __init__(self, path):
        self.path = path
        self.rows = []

    def row(self, **row):
        self.rows.append(row)
        self.path.write_text("".join(json.dumps(r) + "\n" for r in self.rows))

    def holds(self, guide):
        shot = {"type": "prompt_snapshot", "systemPrompt": ["You are an agent.", guide]}
        self.row(type="attachment", uuid=f"s{len(self.rows)}", attachment=shot)

    def compact(self):
        self.row(type="system", subtype="compact_boundary", uuid=f"c{len(self.rows)}")


class Claude(Provider):
    def __init__(self, log, *answers):
        super().__init__(*answers)
        self.log = log

    def held_start_text(self, account, session):
        return held_start_text(self.log.path)


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A chat born with ``OLD``, and a switch for the text a new chat gets today."""

    class Chat:
        log = Log(tmp_path / "sid.jsonl")
        role = None

        def __init__(self):
            self.today(OLD)
            self.log.holds(OLD)
            self.notes, self.service = deck(tmp_path)

        def today(self, guide):
            monkeypatch.setattr(
                start_text, "agentdeck_session_instructions", lambda **_kwargs: guide
            )

        async def send(self, message, *answers, action=None):
            """What the provider got for ``message``."""
            provider = Claude(self.log, *answers)
            await send_note(self.service, provider, message, tmp_path=tmp_path, action=action)
            return provider.sent[0]

    return Chat()


async def test_s1_a_changed_rule_goes_once_with_only_its_new_wording(chat):
    chat.today(NEW)
    first = await chat.send("How is it going?")
    second = await chat.send("And now?")

    [note], message = split_notes(first)
    assert message == "How is it going?"
    assert SHORT in note and "Ask before you run anything on the Mac, whatever the" in note
    assert "whatever the reason" not in note, "a removed rule is named by its first words"
    assert "polling" not in note and "before the turn ends" not in note
    assert note.index(SHORT) < note.index(start_text.GONE) < note.index("does. Use `PUT /title` …")
    assert second == "And now?"


async def test_s1_a_message_into_a_running_turn_and_a_mac_result_carry_it_too(chat, tmp_path):
    from test_pending_events import session

    chat.today(NEW)
    account, running = session(tmp_path)
    provider = Claude(chat.log)
    await chat.service.deliver_now(account, running, provider, "stop that", client_action_id="s")
    assert SHORT in provider.steered[0]

    chat.today(OLD)
    from agentdeck.inject import QueuedMessage

    item = QueuedMessage("m", "The Mac command ran.")
    held = chat.service.held_by(provider, account, running)
    assert TITLE in chat.service._with_notes(running.key, item, held)


async def test_s2_only_the_latest_of_several_changes_goes_and_a_change_undone_is_not_told(chat):
    chat.today(NEW)
    refused = InjectResult(False, "busy")
    assert SHORT in await chat.send("one", refused)
    chat.today(OLD)
    assert await chat.send("two", refused) == "two"
    chat.today(text(TITLE, POLL, MAC, "- A third rule."))
    [note], _ = split_notes(await chat.send("three"))
    assert "- A third rule." in note and SHORT not in note


async def test_s3_a_change_told_and_then_undone_is_told_too_every_time(chat):
    for today, told in ((NEW, SHORT), (OLD, TITLE), (NEW, SHORT), (OLD, TITLE)):
        chat.today(today)
        assert told in await chat.send("go on")
        assert await chat.send("go on") == "go on"


async def test_s4_a_clean_refusal_leaves_it_untold_and_an_unknown_outcome_does_not(chat):
    chat.today(NEW)
    assert SHORT in await chat.send("one", InjectResult(False, "busy"))
    lost = await chat.send("two", RuntimeError("connection lost"), action="a2")
    assert SHORT in lost
    chat.today(OLD)
    assert await chat.send("two", action="a2") == lost, "a retry is the same text"
    chat.today(NEW)
    assert await chat.send("three") == "three"


def test_s5_of_two_messages_at_once_one_carries_it(chat, tmp_path):
    """Two processes of the deck, each with its own connection to the database."""
    chat.today(NEW)
    services = [chat.notes, PendingEvents(Db(tmp_path / "control.db"), lambda _k: [CHAT, KEY])]

    async def both():
        def held():
            return None, held_start_text(chat.log.path)

        return await asyncio.gather(
            *(
                asyncio.to_thread(s.claim, KEY, f"a{n}", lambda _n: True, held=held)
                for n, s in enumerate(services)
            )
        )

    assert sorted(map(len, asyncio.run(both()))) == [0, 1]


async def test_s6_a_chat_whose_text_is_not_known_gets_its_message_bare(chat):
    chat.today(NEW)
    work = text(TITLE, role="Session role: Work agent. Own the issue.")
    unknown = {
        "no text": lambda: chat.log.row(
            type="attachment", attachment={"type": "prompt_snapshot", "systemPrompt": ["Hi"]}
        ),
        "another role": lambda: chat.log.holds(work),
        "just compacted": chat.log.compact,
        "half a line": lambda: chat.log.path.write_text('{"type":"attachment","prompt_snapshot"'),
        "empty": lambda: chat.log.path.write_text(""),
        "gone": lambda: chat.log.path.unlink(),
    }
    for why, make in unknown.items():
        make()
        assert await chat.send("go on") == "go on", why


async def test_s7_a_slash_command_goes_unchanged_and_the_next_message_carries_it(chat):
    chat.today(NEW)
    assert await chat.send("/compact") == "/compact"
    assert SHORT in await chat.send("go on")


async def test_s8_a_chat_that_fell_back_to_its_old_text_is_told_again_once(chat):
    chat.today(NEW)
    assert SHORT in await chat.send("one")
    chat.log.compact()
    chat.log.holds(OLD)
    assert SHORT in await chat.send("two")
    assert await chat.send("three") == "three"


async def test_s9_a_chat_that_fell_back_to_todays_text_is_told_nothing(chat):
    chat.today(NEW)
    chat.log.compact()
    chat.log.holds(NEW)
    chat.log.holds(NEW)
    assert await chat.send("one") == "one"


async def test_s10_a_rolled_back_message_leaves_the_rule_as_it_is_then_for_the_next(chat):
    chat.today(NEW)
    notes, message = split_notes(await chat.send("one"))
    assert message == "one"
    newest = text("- Say hello.", POLL)
    chat.today(newest)
    for number, note in enumerate(notes):
        chat.notes.take_back(CHAT, f"rolled-back:{number}", note)
    [note], _ = split_notes(await chat.send("one"))
    assert "- Say hello." in note and SHORT not in note
    assert "Name this chat yourself" in note, "compared with what the chat holds"


async def test_a_continued_leg_starts_with_todays_text_and_no_rule_note(chat):
    """A note a refusal left waiting is dropped, not handed to the new leg."""
    chat.today(NEW)
    await chat.send("one", InjectResult(False, "busy"))
    assert chat.notes.waiting(CHAT)
    assert chat.notes.claim(KEY, "continue", lambda _n: True) == []


def test_what_was_told_outlives_the_weekly_cleanup(chat):
    from datetime import UTC, datetime, timedelta

    def claim(action):
        held = held_start_text(chat.log.path)
        return chat.notes.claim(KEY, action, lambda _n: True, held=lambda: (None, held))

    chat.today(NEW)
    assert claim("a")
    chat.notes.prune(datetime.now(UTC) + timedelta(days=20))
    assert claim("b") == []
    chat.today(OLD)
    assert claim("c"), "and its text is still there to compare with"


def test_the_real_texts_compare_and_can_be_sent():
    """For each role's real text: an unchanged one tells nothing, a note about all of it is
    one note, and Claude Code drops none of it silently."""
    for role in GUIDED_ROLES:
        guide = agentdeck_session_instructions(
            role=role, provider="claude_code", session_token="secret-token"
        )
        assert "secret-token" not in guide
        moved = f"{guide}\n\n{relocation_notice('/gone', '/repo')}"
        held = start_text.HeldStartText("start", moved)
        owned = None if role in ("primary", "delegated") else role
        same = start_text.compare("k", owned, held, lambda: "secret-token")
        assert same is not None and start_text.change_note(same.held, same.today) is None, role
        whole = start_text.change_note(GUIDE_OPENING, guide)
        assert ClaudeCodeProvider.user_message_refusal(whole) is None
        assert not re.search(r"^\d+\. ", whole, re.M), "would read as one more note"


def test_claude_reads_the_chats_own_log_and_codex_keeps_its_own_way(tmp_path):
    root = tmp_path / "cfg"
    folder = root / "projects" / "-p"
    folder.mkdir(parents=True)
    Log(folder / "sid.jsonl").holds(OLD)
    account = Account("claude_code:main", "claude_code", "main", root)
    chat = Session("claude_code:main:sid", account.key, "sid", SessionStatus.IDLE)
    assert ClaudeCodeProvider().held_start_text(account, chat) == ("start", OLD)
    assert CodexProvider().held_start_text(account, chat) is None


def test_the_note_is_shown_apart_from_the_persons_words():
    from agentdeck.pending_events import with_notes, without_notes

    sent = with_notes([start_text.change_note(OLD, NEW)], "my words")
    assert sent.startswith(NOTES_HEADING) and without_notes(sent) == "my words"
