"""Messages the deck sent into a chat render as one-line markers (#3200)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.templating import Jinja2Templates
from public_copy import shipped

from agentdeck import deck_notices, new_work
from agentdeck.chat_read import continuation_note
from agentdeck.db import Db
from agentdeck.jobs import (
    CANCELLED,
    DONE,
    FAILED,
    HIDDEN_FAILURES_NOTE,
    INTERRUPTED,
    Job,
    job_message,
    progress_message,
)
from agentdeck.models import TranscriptEvent
from agentdeck.pending_events import with_notes
from agentdeck.scheduled_messages import ScheduledMessage
from agentdeck.voice.chat import FOLLOW
from agentdeck.voice_lines import VOICE_LINE_FI
from agentdeck.web.render import register_filters, render_transcript_events
from agentdeck.web.side_chat import new_work_brief, side_brief

TS = datetime(2026, 10, 16, 14, 23, tzinfo=UTC)
WAKE = (
    "AgentDeck wake-on: commit status continuous-integration/drone/pr on"
    " northwind/abacus@33b286bcbbd6 finished: success (https://ci.example/6733)."
    " You asked to be woken for CI. Webhooks are a hint, so confirm it with one read."
)


@pytest.mark.parametrize(
    ("text", "kind", "expected"),
    [
        (WAKE, "wake-on", "CI passed · drone/pr"),
        (
            "AgentDeck wake-on: pull request northwind/abacus#2120 was merged as"
            " 529d1c4df6d8. You asked to be woken for it.",
            "wake-on",
            "Merged abacus#2120",
        ),
        (
            "AgentDeck wake-on: deployment to prod on northwind/abacus@144ba46ba125"
            " finished: success. You asked to be woken.",
            "wake-on",
            "Deployed to prod",
        ),
        (
            "AgentDeck wake-on: the web worker serving this deck now runs 1234567890ab, which"
            " includes commit abcdef1, and bundled skills are installed at 1234567890ab.",
            "wake-on",
            "Deck now runs 12345678",
        ),
        (
            "AgentDeck watch: your check for the sync TypeError says the problem is back"
            " (exit 0 at 14:00). The deck reopened o/r#1 with its output.",
            "wake-on",
            "Problem back · the sync TypeError",
        ),
        (
            "AgentDeck watch: your check for the sync TypeError itself failed 3 runs in a row.",
            "wake-on",
            "Watch check failing · the sync TypeError",
        ),
        (
            "AgentDeck: the review of eerovil/x#7 at 56b13fc14b26 (review chat"
            " eerovil/review-chats#5792) passed clean. The deck records the pass.",
            "work-release",
            "Review passed · review-chats#5792",
        ),
        (
            "AgentDeck: store/a#1, store/a#2 merged. Check that it works live now.",
            "work-release",
            "Merged a#1, a#2",
        ),
        (
            "AgentDeck event: eerovil commented on issue eerovil/agentdeck#3186:\n\nhello",
            "work-event",
            "Eerovil commented on agentdeck#3186",
        ),
        (
            "AgentDeck event: the ChatGPT reviewer's model changed from `gpt-5-2` to"
            " `gpt-5-3`; the first press asking for `gpt-5-3` was at 4 Dec 07:10 EET.",
            "work-event",
            "ChatGPT model changed · gpt-5-2 → gpt-5-3",
        ),
        (
            "AgentDeck: your last turn on o/r#1 ended without a next step.",
            "work-ending",
            "Turn ended without a next step",
        ),
        (
            deck_notices.STOPPED_PREFIX + "on o/r#1, so the person would be told.",
            "work-stopped",
            "Turn ended without a next step",
        ),
        (
            "AgentDeck: something new happened to o/r#1. Do a thing.",
            "work-release",
            "Something new happened to r#1",
        ),
        (deck_notices.KEEP_WARM_TEXT, "keep-warm", "Cache kept warm"),
        (
            "AgentDeck: 3 deck messages arrived together. Name each one in your reply."
            "\n\nMessage 1 of 3:\nAgentDeck wake-on: pull request o/r#1 was merged.",
            "batch",
            "3 deck messages together",
        ),
    ],
)
def test_each_deck_message_gets_a_one_line_label(text, kind, expected):
    assert deck_notices.label(text, kind) == expected
    # Only the ping itself is the ping (#4737): a prompt that opens with its words is a person's.
    assert deck_notices.is_keep_warm(deck_notices.KEEP_WARM_TEXT)
    assert deck_notices.notice_kind(deck_notices.KEEP_WARM_TEXT, {}) == "keep-warm"
    assert not deck_notices.is_keep_warm("AgentDeck keep-warm: why do I see this?")
    assert deck_notices.notice_kind("AgentDeck keep-warm: why do I see this?", {}) is None
    # A success notice opens with the routine line (#4253); its label and sender read the same.
    routine = deck_notices.routine(text)
    assert routine.startswith(deck_notices.ROUTINE_LINE)
    assert deck_notices.label(routine, kind) == expected
    if kind not in ("work-start",):
        assert deck_notices.notice_kind(routine, {}) == deck_notices.notice_kind(text, {})


def test_deck_messages_render_as_markers_and_a_persons_own_stay_messages(tmp_path):
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    store.record_scheduled_message(
        ScheduledMessage(id="wake-on:abc", chat_id="c", text=WAKE, due_at=TS, created_at=TS)
    )
    store.claim_scheduled_message("wake-on:abc")
    store.settle_scheduled_message("wake-on:abc", "delivered")
    # A person's held send is in the same table, but it is theirs.
    store.record_scheduled_message(
        ScheduledMessage(
            id="action-1",
            chat_id="c",
            text="Continue",
            due_at=TS,
            created_at=TS,
            hold_reason="runtime",
        )
    )
    store.claim_scheduled_message("action-1")
    store.settle_scheduled_message("action-1", "delivered")
    # Without the usual prefix the record alone decides, and only this chat's record.
    for record, chat, text in (
        ("work-release:y", "c", "Looks done"),
        ("work-release:z", "x", "Ship it"),
    ):
        store.record_scheduled_message(
            ScheduledMessage(id=record, chat_id=chat, text=text, due_at=TS, created_at=TS)
        )
        store.claim_scheduled_message(record)
        store.settle_scheduled_message(record, "delivered")
    brief = (
        "Context: Work for eerovil/agentdeck#3200.\n\nThis chat is the Work for this issue."
        " Read the issue, then do what it asks."
    )
    side_chat = "Context: Work for eerovil/agentdeck#3200.\n\nplease look at the CSS"
    events = [
        TranscriptEvent(seq=1, role="user", text=brief, ts=TS),
        # Sent while voice mode was on, so it ends in the voice line (#3875).
        TranscriptEvent(seq=2, role="user", text=f"{WAKE}\n\n{VOICE_LINE_FI}", ts=now),
        TranscriptEvent(seq=3, role="user", text="Continue", ts=TS),
        TranscriptEvent(seq=4, role="user", text=side_chat, ts=TS),
        TranscriptEvent(seq=5, role="user", text="Pick one", answer="A", ts=TS),
        TranscriptEvent(seq=6, role="assistant", text="Done.", ts=TS),
        # Records are stamped with the real clock when they are handed over.
        TranscriptEvent(seq=7, role="user", text="Looks done", ts=now),
        TranscriptEvent(seq=8, role="user", text="Ship it", ts=now),
        # The person repeating the deck's words later is still the person.
        TranscriptEvent(seq=9, role="user", text="Looks done", ts=now + timedelta(hours=7)),
    ]
    templates = Jinja2Templates(
        directory=str(Path(__file__).parents[1] / "src/agentdeck/web/templates")
    )
    register_filters(templates)
    html = render_transcript_events(templates, events, session_key="k", store=store, chat_id="c")

    rows = html.split('id="event-')[1:]
    assert 'class="ev deck-notice"' in rows[0] and "Work started" in rows[0]
    assert 'class="ev deck-notice"' in rows[1] and "CI passed · drone/pr" in rows[1]
    # The full text is still there behind the tap.
    assert "Webhooks are a hint" in rows[1]
    for row in rows[2:5]:
        assert "deck-notice" not in row and 'class="ev user' in row
    assert 'class="ev assistant' in rows[5]
    assert 'class="ev deck-notice"' in rows[6] and "Looks done" in rows[6]
    assert "deck-notice" not in rows[7]  # the deck sent this text to another chat
    assert "deck-notice" not in rows[8]  # not the turn the record wrote
    # Notes ahead of a message (#4618): one line above the person's own words, and the
    # deck's message keeps its marker, by its record as much as by its prefix.
    notes = ["AgentDeck: job 1 passed.\n\nIts log.", "AgentDeck: job 2 passed."]
    noted = [
        TranscriptEvent(seq=10, role="user", text=with_notes(notes, "Why so slow?"), ts=now),
        TranscriptEvent(seq=11, role="user", text=with_notes(notes[:1], "Looks done"), ts=now),
        TranscriptEvent(
            seq=12,
            role="user",
            text=with_notes(notes[:1], "").rstrip(),
            ts=now,
            image_media_types=("image/png",),
        ),
    ]
    html = render_transcript_events(templates, noted, session_key="k", store=store, chat_id="c")
    person, deck, image = html.split('id="event-')[1:]
    line = html.split('id="event-')[0]
    assert 'class="deck-notes"' in line and "2 deck notes" in line and "Its log." in line
    assert '<div class="ev-text">Why so slow?</div>' in person
    assert "job 1" not in person and "job 2" not in person.split('class="deck-notes"')[0]
    assert 'class="ev deck-notice"' in deck and "job 1 passed" in deck and "Looks done" in deck
    assert "1 deck note<" in html and "The message itself follows" not in html
    assert 'class="ev user' not in deck
    marker = deck.split("</details>")[0]
    # Each note once: the marker's text row leaves the notes out, as they are listed.
    assert marker.count("job 1 passed") == 1 and marker.count("Looks done") == 2
    assert "Deck notes that came" not in html
    assert "ev-image" in image and "ev-text" not in image

    # A job's message is the deck's too, and the routine line is for the agent alone.
    def told(**changes):
        return job_message(replace(queued, **changes))

    queued = Job("1d57623dd536", ["pytest"], "/tmp", "/nonexistent.log", 0.0, state=DONE)
    for text, label in (
        (told(), "Job finished successfully · 1d57623d"),
        (with_notes(notes[:1], told()), "Job finished successfully · 1d57623d"),
        (told(state=FAILED), "Job failed · 1d57623d"),
        (told(state=FAILED, note=HIDDEN_FAILURES_NOTE), "Job failed · 1d57623d"),
        (told(state=CANCELLED), "Job was cancelled · 1d57623d"),
        (told(state=INTERRUPTED), "Job did not run · 1d57623d"),
        (
            told(state=INTERRUPTED, started_at=1.0, finished_at=61.0),
            "Job was cut off by a runtime restart after 1 min · 1d57623d",
        ),
        (progress_message(queued, 120.0), "Job is still running · 1d57623d"),
    ):
        event = [TranscriptEvent(seq=14, role="user", text=text, ts=now)]
        html = render_transcript_events(templates, event, session_key="k")
        assert 'class="ev deck-notice"' in html and f">{label}<" in html
        assert 'class="ev user' not in html and "Routine notice" not in html
        assert "Your queued job" in html
    # A person may begin that way too, and an agent may quote the routine line.
    for own in ("is stuck, please cancel it", "1d57623dd536 failed. Why?"):
        assert deck_notices.notice_kind(f"Your queued job {own}", {}) is None
    for role, shown in (("user", False), ("assistant", True)):
        said = deck_notices.routine("Some other notice.")
        event = [TranscriptEvent(seq=15, role=role, text=said, ts=now)]
        html = render_transcript_events(templates, event, session_key="k")
        assert "Some other notice." in html and ("Routine notice" in html) is shown
    # A turn whose notes are not listed beside it keeps them in its text.
    quoted = [TranscriptEvent(seq=13, role="assistant", text=noted[0].text, ts=now)]
    html = render_transcript_events(templates, quoted, session_key="k")
    assert "deck-notes" not in html and "job 2 passed" in html
    # No store, no records: the text prefix alone still marks the deck's message.
    plain = render_transcript_events(templates, events[1:3], session_key="k")
    assert plain.count("deck-notice-label") == 1
    # One only queued behind a running turn says so, as a person's queued line does: it
    # ends no turn for voice mode (#5228 review).
    queued = [replace(events[1], queued=True), replace(events[3], queued=True)]
    html = render_transcript_events(templates, queued, session_key="k")
    deck, person = html.split('id="event-')[1:]
    assert 'class="ev deck-notice" data-queued' in deck and "data-queued" in person


STAND_IN_FILE = "docs/helpers/stand-in/after-answer.md"
ASKED = "Fold it.\n\nAll of it."
FIRST = (Path(deck_notices.__file__).parent / "agent_guide/rules/first-message.txt").read_text()
NOT_FILED = FIRST.split("needs: not-filed\n\n")[1].split("\n\n===")[0]


@pytest.mark.parametrize(
    ("text", "who"),
    [
        (
            NOT_FILED.replace("{{repository}}", "o/r").replace(
                "{{asked}}", f"{ASKED}\n\n{new_work.marker('p')}"
            ),
            "What was asked",
        ),
        (new_work_brief(ASKED, "o/r", "agent"), "You"),
        (side_brief("k") + ASKED, None),
        (f"{ASKED}\n\n[Discussion reference voice-1]\n\n{FOLLOW}", "Voice talk"),
        (f"{side_brief('k')}{ASKED}\n\n{FOLLOW}", "Voice talk"),
        (f"{ASKED}\n\n{continuation_note('k')}", None),
    ],
)
def test_words_are_told_from_the_text_around_them(text, who):
    """#7061, from what the deck really writes, so a changed wording shows here."""
    found = deck_notices.unwrap(text)
    assert (found.words, found.who) == (ASKED, who)


@shipped(STAND_IN_FILE)
def test_words_are_told_from_the_stand_ins_text():
    tail = (Path(__file__).parents[1] / STAND_IN_FILE).read_text().strip()
    test_words_are_told_from_the_text_around_them(f"{ASKED}\n\n{tail}", "Your stand-in")


@pytest.mark.parametrize(
    "text", [ASKED, "(Voice conversation) is broken", "Why (From the deck: x)?"]
)
def test_words_with_nothing_around_them_stay_as_they_are(text):
    assert deck_notices.unwrap(text) is None and deck_notices.machine_label(text) is None


def test_only_the_decks_and_agents_ids_tell_of_no_person():
    for person in ("press-000000000001", "voice-8377976e", "kiosk:k:1", "question-answer:1"):
        assert deck_notices.sent_kind(person) is None
    assert deck_notices.sent_kind("wc-msg:w:merged:1") == "wc-msg"
    # Showing it folded gives it no voice line.
    assert deck_notices.kind_of_record("wc-msg:w:merged:1") is None
