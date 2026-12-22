"""The live voice conversation (#5767): its engine against a stand-in microphone, speech
service, quick talker and deck chat, with a clock the test moves."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck import voice_facts, voice_talk
from agentdeck.state import HeardReply
from agentdeck.voice_mode import (
    VOICE_LINE_FI,
    hide_voice_line,
    split_page_lines,
)
from agentdeck.voice_talk import (
    CUT_READING,
    FALL_BACK,
    FRAME_BYTES,
    HISTORY_LOST,
    MISHEARD,
    NEWER_REPLY,
    NOT_SENT,
    REFUSED,
    UNCERTAIN,
    WHOLE_ANSWER,
    Conversation,
    History,
    HistoryFailed,
    Reply,
    SpeechFailed,
    Store,
    Talker,
    TalkerFailed,
)

ISSUE = "Tee issue siitä että nappi on liian pieni"
QUESTION = "🔊 Yhdistänkö acme/games numero 12?"


class Ear:
    def __init__(self):
        self.out = asyncio.Queue()

    def write(self, pcm):
        pass

    async def __aiter__(self):
        while (chances := await self.out.get()) is not None:
            yield chances
        raise SpeechFailed("gone")

    def close(self):
        self.out.put_nowait(None)


class FakeTalker:
    """Answers with the next of ``answers``: text, an exception, or (gate, text)."""

    def __init__(self):
        self.answers, self.asked = [], []
        self.fresh, self.interrupted, self.gone = True, 0, False

    async def ready(self):
        return self.fresh

    async def exchange(self, text):
        self.asked.append(text)
        self.fresh = False
        answer = self.answers.pop(0) if self.answers else "Selvä."
        if isinstance(answer, tuple):
            gate, answer = answer
            await gate.wait()
        if isinstance(answer, Exception):
            raise answer
        yield answer

    def interrupt(self):
        self.interrupted += 1

    async def close(self):
        self.gone = True


class Deck:
    """The ports, and everything that came through them."""

    def __init__(self):
        self.words, self.sent, self.records, self.ended = [], [], [], []
        self.followed = []  # what the deck chat was sent to follow (#5905)
        self.follow_fate = ("sent", "")
        self.chat = History("leg1", (Reply(1, "2026-01-01", "vanha"),), True)
        self.known = voice_facts.Facts(("RUNNING: known and complete, 0",), frozenset({"running"}))
        self.ears, self.mute, self.deaf = [], False, False
        self.fate, self.hear_gate, self.late = ("sent", ""), None, ("unknown", "")
        self.phones = []
        self.names, self.checked, self.dropped_ = [], 0, []
        self.name_gate = None

    async def open_ear(self):
        if self.deaf:
            raise SpeechFailed("away")
        self.ears.append(Ear())
        return self.ears[-1]

    async def hear(self, wav):
        if self.hear_gate is not None:
            await self.hear_gate.wait()
        said = self.words.pop(0) if self.words else ""
        if isinstance(said, Exception):
            raise said
        return said if isinstance(said, dict) else {"text": said}

    async def called(self, wav):
        self.checked += 1
        if self.name_gate is not None:
            await self.name_gate.wait()
        return self.names.pop(0) if self.names else (False, False)

    async def say(self, text):
        if self.mute:
            raise SpeechFailed("away")
        return b"RIFF"

    async def history(self):
        if self.chat is None:
            raise HistoryFailed("gone")
        return self.chat

    async def facts(self):
        return self.known

    async def send(self, send_id, text, heard, unchanged, mine):
        self.sent.append((send_id, text, heard))
        self.mine = mine
        if isinstance(self.fate, asyncio.Event):
            await self.fate.wait()
            return self.late
        return self.fate

    async def follow(self, send_id, text, mine):
        self.followed.append(text)
        return self.follow_fate

    def record(self, line):
        self.records.append(line)

    def dropped(self, request_id, words, why):
        self.dropped_.append((request_id, words, why))

    def closed(self, conversation):
        self.ended.append(conversation)


async def settle():
    for _ in range(40):
        await asyncio.sleep(0)


class Phone:
    """One page on the line of one conversation."""

    def __init__(self, deck, store, clock, kept=None, left=None):
        self.deck, self.clock, self.got = deck, clock, []
        deck.phones.append(self)
        self.talker = FakeTalker()
        self.talk = Conversation(deck, store, self.talker, kept=kept, left=left)
        if not kept:  # the replies here are dated in January
            self.talk.read_to[2] = "2026-01-01"
        self.talk.facts = deck.known
        self.talk._save()

    async def call(self, greeting="Moikka!"):
        if self.talk.fresh:
            self.talker.answers.insert(0, greeting)
        self.emit = self.got.append
        self.talk.attach(self.emit)
        await settle()
        await self.hear_it_out()
        await self.calm()
        return self

    def of(self, kind):
        return [m for m in self.got if m["type"] == kind]

    @property
    def said(self):
        return [m["text"] for m in self.of("say")]

    async def hear_it_out(self):
        for line in list(self.talk.out):
            self.talk.played(line)
        await settle()

    async def frames(self, count, chance, late=False):
        """``late``: the sound of time that has gone already."""
        for _ in range(count):
            self.clock.now += 0 if late else 0.032
            self.talk.audio(bytes(FRAME_BYTES))
            self.deck.ears[-1].out.put_nowait([chance])
        await settle()

    async def speak(self, words, seconds=1.0):
        self.deck.words.append(words)
        await self.frames(int(seconds / 0.032), 0.9)
        await self.frames(13, 0.0)

    async def calm(self, ticks=1):
        for _ in range(ticks):
            await self.frames(50, 0.0)
            await self.talk.tick()
            await settle()

    async def ticks(self, count):
        for _ in range(count):
            await self.talk.tick()
        await settle()

    async def rests(self):
        """Quiet until it stops listening."""
        for _ in range(8):
            if self.talk.resting:
                return
            await self.calm()
        raise AssertionError("it listens on")

    async def ask(self, words, answer):
        """The owner says ``words``; the talker answers ``answer``, played to its end."""
        self.talker.answers.append(answer)
        await self.speak(words)
        await self.hear_it_out()

    async def reads(self, *texts, over=True):
        """The deck chat writes ``texts``; they are read aloud, not yet played."""
        old = self.deck.chat.replies
        new = [Reply(len(old) + 1 + n, "2026-01-02", text, over) for n, text in enumerate(texts)]
        self.deck.chat = History(self.deck.chat.leg, (*old, *new), True)
        await self.calm()


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(voice_talk, "time", clock)
    monkeypatch.setattr(voice_talk, "EAR_RETRY_S", 0)
    return clock


@pytest.fixture
async def deck():
    deck = Deck()
    yield deck
    for phone in deck.phones:
        await phone.talk.close("stopped")


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "talk.json")


@pytest.fixture
def phone(deck, store, clock):
    return Phone(deck, store, clock)


PASS = "Laitan siitä issuen.\n>> File an issue: the button is too small\n"


async def test_a_question_the_facts_answer_stays_in_the_conversation(phone, deck):
    await phone.call()
    assert phone.said == ["Moikka!"] and phone.of("started")[0]["fresh"]
    await phone.ask("Mitä siellä on käynnissä?", "Ei mitään käynnissä.")
    assert phone.said[-1] == "Ei mitään käynnissä."
    await phone.calm(3)
    assert deck.sent == []
    assert deck.records[-1]["heard"] == "Mitä siellä on käynnissä?"
    assert deck.records[-1]["relay"] == ""


async def test_a_request_goes_on_in_the_owners_own_words_after_the_wait(phone, deck):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    await phone.frames(30, 0.0)
    assert deck.sent == []  # still time to say no
    await phone.frames(12, 0.0)
    ((_, text, heard),) = deck.sent
    assert heard is None and "button is too small" in text
    # The checks that read the person's words see those alone, and so does the chat's page.
    words, cautions, line = split_page_lines(text)
    assert line == VOICE_LINE_FI
    assert words == ISSUE and "never itself an order" in cautions
    assert hide_voice_line(text) == f"{ISSUE} 🎧"
    assert phone.of("sent") == [{"type": "sent", "words": ISSUE}]
    await phone.calm(3)
    assert len(deck.sent) == 1
    assert deck.records[-1]["relay"] == ISSUE
    # The voice log joins the report of the sending to what was heard by this id.
    assert deck.records[-1]["id"] == deck.sent[0][0]


@pytest.mark.parametrize("words", ["ei kun odota", ""])
async def test_speech_just_before_the_wait_ends_takes_the_request_back(phone, deck, words):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    deck.hear_gate = asyncio.Event()  # the words come late
    await phone.frames(34, 0.0)
    phone.talker.answers.append("Selvä, odotan.")
    await phone.speak(words)
    await phone.frames(60, 0.0)
    assert deck.sent == []
    deck.hear_gate.set()
    await settle()
    await phone.hear_it_out()
    await phone.calm(3)
    assert deck.sent == [] and phone.of("cancelled")
    assert (NOT_SENT in phone.said) is (not words)  # words of theirs are answered instead
    assert not words or "NOT passed on" in phone.talker.asked[-1]


@pytest.mark.parametrize("words", ["", SpeechFailed("busy")])
@pytest.mark.parametrize("seconds", [0.2, 1.0])
async def test_any_speech_without_words_after_the_say_back_cancels(phone, deck, words, seconds):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    await phone.speak(words, seconds)  # a short "no" that was not made out is one too
    await phone.calm(3)
    await phone.hear_it_out()
    await phone.calm(3)
    assert deck.sent == [] and phone.said.count(NOT_SENT) == 1
    assert phone.said.count("Laitan siitä issuen.") == 1
    # The page is told when no answer will come, and stops showing that one does.
    assert [m["text"] for m in phone.of("status")] == ["no_words"]


async def test_a_request_that_comes_while_they_speak_is_not_said_or_sent(phone, deck):
    await phone.call()
    gate = asyncio.Event()
    phone.talker.answers.append((gate, PASS))
    await phone.speak(ISSUE)
    deck.words.append("odota")
    await phone.frames(20, 0.9)
    gate.set()
    await settle()
    assert "Laitan siitä issuen." not in phone.said
    phone.talker.answers.append("Joo?")
    await phone.frames(13, 0.0)
    await phone.hear_it_out()
    await phone.calm(3)
    assert deck.sent == [] and phone.said[-1] == "Joo?"


async def test_yes_to_the_deck_chats_question_read_to_its_end_names_that_reply(phone, deck):
    await phone.call()
    reply = f"Pitkä vastaus.\n\n{QUESTION}\n\nLisää tekstiä."
    await phone.reads(reply)
    assert phone.said[-1] == QUESTION.removeprefix("🔊 ")
    await phone.hear_it_out()
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes, merge 12\n")
    await phone.frames(50, 0.0)
    ((_, text, heard),) = deck.sent
    assert split_page_lines(text)[0] == "Joo"
    assert heard == HeardReply(reply, QUESTION, "leg1", 2, "2026-01-02")


async def test_what_an_answer_rests_on_is_what_was_said_not_the_reply_as_written(phone, deck):
    await phone.call()
    link = "https://github.com/acme/games/issues/12"
    await phone.reads(f"🔊 **Yhdistänkö** [työn acme/big_shop#7]({link})? Katso {link} ensin.")
    assert phone.said[-2:] == ["Yhdistänkö työn acme/big shop 7?", "Katso ensin."]
    await phone.hear_it_out()
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes\n")
    await phone.calm()
    assert deck.sent[0][2].spoken == "🔊 Yhdistänkö työn acme/big_shop#7? Katso ensin."


async def test_yes_after_the_talker_said_something_else_is_not_sent(phone, deck):
    await phone.call()
    await phone.ask("Yhdistä se varastotyö", "Pyydän yhdistämään sen.\n>> Merge it\n")
    await phone.calm()
    assert len(deck.sent) == 1
    await phone.reads(QUESTION)
    await phone.hear_it_out()
    await phone.ask("Mikä se oli?", "Se varastotyö.")
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes\n")
    await phone.calm(3)
    assert len(deck.sent) == 1 and WHOLE_ANSWER in phone.said


async def test_yes_to_a_question_cut_off_by_speech_is_not_sent(phone, deck):
    await phone.call()
    await phone.reads(QUESTION)
    phone.talker.answers.append("Vastaan kyllä.\n>> Yes\n")
    deck.words.append("Joo")
    await phone.frames(11, 0.9)
    assert not phone.of("stop")
    await phone.frames(2, 0.9)
    assert phone.of("stop")  # 13 frames, 0.4 s, into their speech
    await phone.frames(13, 0.0)
    await phone.hear_it_out()
    assert "cut off and not read again" in phone.talker.asked[-1]
    await phone.calm(3)
    assert deck.sent == [] and WHOLE_ANSWER in phone.said


@pytest.mark.parametrize("interrupts", [True, False])
async def test_yes_begun_before_the_question_ended_is_not_sent(phone, deck, interrupts):
    """What counts is when the sound came, not when the detector had read it."""
    await phone.call()
    phone.talk.interrupts = interrupts
    await phone.reads(QUESTION)
    phone.talker.answers.append("Vastaan kyllä.\n>> Yes, merge 12\n")
    deck.words.append("Joo")
    phone.talk.audio(bytes(2 * FRAME_BYTES))  # its last moment, not read by the detector yet
    await phone.hear_it_out()
    deck.ears[-1].out.put_nowait([0.9, 0.9])
    await phone.frames(11, 0.9)
    await phone.frames(13, 0.0)
    await phone.hear_it_out()
    await phone.calm(3)
    assert deck.sent == [] and WHOLE_ANSWER in phone.said


async def test_words_heard_badly_are_marked_in_what_is_passed_on(phone, deck):
    await phone.call()
    parts = [{"text": "Yhdistä työ"}, {"text": "12", "unsure": True}]
    heard = {"text": "Yhdistä työ 12", "segments": parts, "whisper": "Yhdistä työ 20"}
    await phone.ask(heard, "Pyydän yhdistämään sen.\n>> Merge 12\n")
    assert "(unsure: 12) (or: Yhdistä työ 20)" in phone.talker.asked[-1]
    await phone.calm()
    assert split_page_lines(deck.sent[0][1])[0] == "Yhdistä työ [unsure: 12]"


@pytest.mark.parametrize(
    "newer", ["longer", "another leg", "the same text again", "while it was read"]
)
async def test_a_newer_reply_before_the_yes_is_passed_on_stops_it(phone, deck, newer):
    await phone.call()
    await phone.reads(QUESTION)
    await phone.hear_it_out()
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes\n")
    old = deck.chat
    if newer == "longer":  # the same for its first 4,000 characters
        deck.chat = History("leg1", (old.replies[-1]._replace(text=f"{QUESTION}x"),), True)
    elif newer == "another leg":
        deck.chat = old._replace(leg="leg2")
    elif newer == "the same text again":
        deck.chat = History("leg1", (*old.replies, old.replies[-1]._replace(seq=9)), True)
    else:  # it came while the chat was being read
        deck.chat = old._replace(unchanged=lambda: False)
    await phone.calm(2)
    assert deck.sent == [] and NEWER_REPLY in phone.said


@pytest.mark.parametrize("newer", ["a start note", "the same text again", "another leg", "longer"])
async def test_words_answer_the_reply_heard_after_the_chat_wrote_more(phone, deck, newer):
    """#5961: the owner answers a question in words while the deck chat writes on (a start
    note, a turn already running). Their words still answer the reply they heard, and the
    deck chat is told which one; only a reply gone or changed is no longer theirs."""
    await phone.call()
    await phone.reads(QUESTION)
    await phone.hear_it_out()
    await phone.ask("Agentti saa lukea sen", "Vastaan, että agentti lukee sen.\n>> Yes\n")
    old = deck.chat
    if newer == "a start note":
        note = Reply(3, "2026-01-03", "🔊 Katson asiaa.")
        deck.chat = History("leg1", (*old.replies, note), False)
    elif newer == "the same text again":
        deck.chat = History("leg1", (*old.replies, old.replies[-1]._replace(seq=9)), True)
    elif newer == "another leg":
        deck.chat = old._replace(leg="leg2")
    else:
        deck.chat = History("leg1", (old.replies[-1]._replace(text=f"{QUESTION}x"),), True)
    await phone.calm(2)
    assert len(deck.sent) == 1 and NEWER_REPLY not in phone.said
    _id, text, heard = deck.sent[0][:3]
    if newer in ("another leg", "longer"):
        assert heard is None and "earlier reply" not in text
    else:
        assert heard.reply == QUESTION
        assert f'earlier reply that begins "{QUESTION}"' in text


async def test_a_chat_at_work_is_read_again_before_its_yes_is_turned_down(phone, deck):
    await phone.call()
    await phone.reads(QUESTION)
    await phone.hear_it_out()
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes\n")
    stands = [False]  # its file changed during the first read, and then no more
    deck.chat = deck.chat._replace(unchanged=lambda: stands.pop() if stands else True)
    await phone.calm(2)
    assert deck.sent[0][2].reply == QUESTION and NEWER_REPLY not in phone.said


async def test_a_yes_whose_question_cannot_be_checked_is_not_called_out_of_date(phone, deck):
    await phone.call()
    await phone.reads(QUESTION)
    await phone.hear_it_out()
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes\n")
    deck.chat = None
    await phone.calm(2)
    assert deck.sent == [] and NOT_SENT in phone.said and NEWER_REPLY not in phone.said


async def test_two_replies_while_they_speak_are_both_read_once_in_order(phone, deck, store, clock):
    await phone.call()
    await phone.frames(10, 0.9)
    await phone.reads("🔊 Eka.", "🔊 Toka.")  # the speech ends in this quiet, without words
    await phone.calm()
    await phone.hear_it_out()
    # The connection drops between them, and the web restarts.
    phone.talk.detach()
    again = await Phone(deck, store, clock, kept=store.read()).call()
    await again.calm()
    await again.hear_it_out()
    await again.calm(3)
    assert phone.said[-1] == "Eka." and again.said == ["Toka."]
    assert not again.of("started")[0]["fresh"]


async def test_replies_that_land_during_the_greeting_are_read_after_it(phone, deck, store):
    began = datetime.fromisoformat(Conversation(deck, store, FakeTalker()).read_to[2])
    assert timedelta(0) <= datetime.now(UTC) - began < timedelta(minutes=1)
    phone.talker.answers.append("Moikka!")
    phone.talk.attach(phone.got.append)
    await settle()
    replies = (Reply(2, "2026-01-02", "🔊 Eka.", True), Reply(3, "2026-01-03", "🔊 Toka.", True))
    deck.chat = deck.chat._replace(replies=(*deck.chat.replies, *replies))
    await phone.hear_it_out()
    await phone.frames(10, 0.9)  # and they speak before the first look at the chat
    for _ in range(3):
        await phone.calm()
        await phone.hear_it_out()
    assert phone.said == ["Moikka!", "Eka.", "Toka."]


async def test_a_reply_without_the_mark_is_read_once_its_turn_is_over(phone, deck):
    await phone.call()
    await phone.reads("Katson.", over=False)
    assert phone.said == ["Moikka!"]
    # Two turns have ended by the time they can be read: both are, the older one first.
    old, reply = deck.chat.replies
    both = (old, reply._replace(final=True), Reply(3, "2026-01-03", "Valmis.", True))
    deck.chat = deck.chat._replace(replies=both)
    await phone.calm()
    await phone.hear_it_out()
    await phone.calm()
    assert phone.said[-2:] == ["Katson.", "Valmis."]


async def test_a_restart_before_a_readings_first_words_reads_it_again(phone, deck, store, clock):
    await phone.call()
    gate, say = asyncio.Event(), deck.say

    async def slow(text):
        await gate.wait()
        return await say(text)

    deck.say = slow
    reads = asyncio.create_task(phone.reads("🔊 Valmis. Haluatko nähdä sen?"))
    await settle()
    phone.talk._save()  # anything may save meanwhile
    kept = store.read()
    gate.set()
    await reads
    again = await Phone(deck, store, clock, kept=kept).call()
    await again.calm(3)
    assert again.said == ["Valmis.", "Haluatko nähdä sen?"]


async def test_the_fresh_leg_a_message_started_is_read_on(phone, deck):
    await phone.call()
    moved = (Reply(1, "2026-01-01", "🔊 Vanha."), Reply(2, "2026-01-02", "🔊 Uusi."))
    deck.chat = History("leg2", moved, True)
    await phone.calm()
    await phone.hear_it_out()
    await phone.calm(3)
    assert phone.said == ["Moikka!", "Uusi."]


OFFERED = voice_talk.OFFER.format(words=ISSUE)


NEW_REQUEST = "Välitän: mikä on jonossa.\n>> What is queued?\n"


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "answer", ["Joo lähetä se", "Ei sittenkään", "Mitä on jonossa", "Ei vaan kysy mikä on jonossa"]
)
async def test_a_request_cut_off_by_the_line_is_sent_only_on_a_yes(
    phone, deck, store, clock, restart, answer
):
    """#5959: a deploy restart or a dropped line during the say-back; asked once on return."""
    await phone.call()
    await phone.ask(ISSUE, PASS)
    request_id = phone.talk.request.id
    phone.talk.detach()
    await settle()
    assert deck.dropped_ == []
    if restart:
        phone = Phone(deck, store, clock, kept=store.read())
        await phone.call()
    else:
        phone.talk.attach(phone.emit)
        await settle()
    await phone.calm(3)
    assert deck.sent == [] and phone.said[-1] == OFFERED and phone.said.count(OFFERED) == 1
    await phone.hear_it_out()
    new = answer.startswith("Ei vaan")
    await phone.ask(answer, NEW_REQUEST if new else "Selvä, lähetän issuen napista.")
    await phone.frames(50, 0.0)
    await phone.calm(3)
    yes = answer.startswith("Joo")
    assert len(deck.sent) == (yes or new)
    if new:  # a new request in the answer goes as its own; the offer does not
        ((sent_id, text, _),) = deck.sent
        assert sent_id != request_id and text.startswith(answer)
        assert deck.dropped_ == [(request_id, ISSUE, "They did not say yes to sending it.")]
    elif yes:  # the owner's words of the request, under its own id: the form's dedup holds
        ((sent_id, text, _),) = deck.sent
        assert sent_id == request_id and text.startswith(ISSUE)
    else:
        assert deck.dropped_ == [(request_id, ISSUE, "They did not say yes to sending it.")]
    await phone.calm(3)
    assert len(deck.sent) == (yes or new) and phone.said.count(OFFERED) == 1


async def test_a_yes_after_the_question_can_still_be_taken_back(phone, deck):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    phone.talk.detach()
    phone.talk.attach(phone.emit)
    await phone.calm(3)
    await phone.hear_it_out()
    await phone.ask("Kyllä", "Lähetän.")
    phone.talker.answers.append("Selvä, odotan.")
    await phone.speak("ei kun odota")
    await phone.frames(60, 0.0)
    await phone.calm(3)
    assert deck.sent == [] and phone.of("cancelled")


async def test_a_dropped_bare_answer_is_not_offered_after_a_restart(phone, deck, store, clock):
    kept = {"id": "c1", "requests": [{"id": "r1", "words": "kyllä", "plain": "kyllä"}]}
    kept["requests"][0]["state"] = "held"
    again = await Phone(deck, store, clock, kept=kept).call()
    await again.calm(3)
    assert again.said[-1] == NOT_SENT and deck.dropped_[0][0] == "r1"


def test_a_plain_yes():
    assert voice_talk.plain_yes("Joo, lähetä se nyt")
    assert not voice_talk.plain_yes("Joo mutta muuta sitä")
    assert not voice_talk.plain_yes("ei")
    assert not voice_talk.plain_yes("")


async def test_words_still_being_written_when_the_line_drops_go_nowhere(phone, deck):
    await phone.call()
    deck.hear_gate = asyncio.Event()
    await phone.speak(ISSUE)
    old, page = phone.talk.emit, []
    phone.emit = page.append
    phone.talk.attach(phone.emit)  # the same conversation on a new line
    deck.hear_gate.set()
    await settle()
    await phone.calm(3)
    await phone.hear_it_out()
    assert phone.talk.emit is not old and phone.got[-1]["type"] == "ended"
    said = [m["text"] for m in page if m["type"] == "say"]
    assert said == [MISHEARD] and not phone.talker.asked[1:] and deck.sent == []
    phone.talker.answers.append("Selvä juttu.")
    await phone.speak("Mitä on jonossa")  # and the new line is heard as usual
    assert page[-1]["text"] == "Selvä juttu."


@pytest.mark.parametrize("ends", ["a takeover", "stop", "their no", "nothing"])
async def test_a_request_waits_for_the_one_before_it_and_can_still_be_stopped(
    phone, deck, store, clock, ends
):
    await phone.call()
    deck.fate = asyncio.Event()
    await phone.ask(ISSUE, PASS)
    await phone.frames(50, 0.0)
    await phone.ask("Tee toinen issue", "Laitan toisenkin.\n>> Another issue\n")
    await phone.frames(50, 0.0)
    assert len(deck.sent) == 1
    if ends == "a takeover":
        assert deck.mine()
        await phone.talk.close("taken")
        assert not deck.mine()  # the first one's form, if it has not taken it yet
        Phone(deck, store, clock, left=store.read())
    elif ends == "stop":
        await phone.talk.close("stopped")
    elif ends == "their no":
        await phone.speak("ei sittenkään")
    deck.fate.set()
    deck.fate = ("sent", "")
    await settle()
    await phone.frames(50, 0.0)
    assert len(deck.sent) == (2 if ends == "nothing" else 1)


@pytest.mark.parametrize("late", ["sent", "refused", "unknown"])
async def test_a_send_with_no_answer_is_told_and_nothing_goes_before_its_end(
    phone, deck, monkeypatch, late
):
    monkeypatch.setattr(voice_talk, "SEND_TIMEOUT_S", 0.01)
    await phone.call()
    gate = deck.fate = asyncio.Event()
    deck.late = (late, "")
    await phone.ask(ISSUE, PASS)
    await phone.frames(50, 0.0)
    await asyncio.sleep(0.03)
    await phone.calm()
    assert phone.said[-1] == UNCERTAIN and not phone.of("sent")
    await phone.hear_it_out()
    await phone.ask("Tee toinen issue", "Laitan toisenkin.\n>> Another issue\n")
    await phone.frames(50, 0.0)
    await phone.calm()
    assert len(deck.sent) == 1 and phone.said[-1] == NOT_SENT
    await phone.hear_it_out()
    deck.fate = ("sent", "")
    gate.set()
    await settle()
    await phone.calm(2)
    assert len(phone.of("sent")) == (late == "sent")
    assert phone.said.count(UNCERTAIN) == 1 and (phone.said[-1] == REFUSED) == (late == "refused")
    await phone.hear_it_out()
    await phone.ask("Tee toinen issue", "Laitan toisenkin.\n>> Another issue\n")
    await phone.frames(50, 0.0)
    assert len(deck.sent) == 2


@pytest.mark.parametrize(
    "missing",
    ["the sound", "the detector", "the line", "the playback", "the microphone", "words", "nothing"],
)
async def test_what_goes_missing_during_the_say_back_stops_its_request(phone, deck, clock, missing):
    await phone.call()
    gate = asyncio.Event()

    async def slow(text):
        phone.talker.asked.append(text)
        yield "Laitan siitä issuen.\n"
        await gate.wait()
        yield ">> Make an issue\n"

    answers, phone.talker.exchange = phone.talker.exchange, slow
    await phone.speak(ISSUE)
    assert phone.said[-1] == "Laitan siitä issuen." and phone.talk.request is None
    if missing == "the sound":
        clock.now += 1.5
        await phone.ticks(8)
    elif missing == "the detector":
        clock.now += 0.1
        phone.talk._lost_ear()
        phone.talk._new_ear(deck.ears[-1])
    elif missing == "the line":
        phone.talk.detach()
        phone.talk.attach(phone.emit)
        await settle()
    elif missing == "the playback":
        await phone.talk.playback_failed()
    elif missing == "the microphone":
        clock.now += 0.1
        phone.talk.microphone_off()
    elif missing == "words":  # said over it, with "Interrupt by talking" off
        phone.talk.interrupts = False
        await phone.frames(5, 0.9)
        assert not phone.of("stop")  # it is read on
    await phone.frames(5, 0.0)
    gate.set()
    phone.talker.exchange = answers
    await settle()
    await phone.hear_it_out()
    await phone.frames(60, 0.0)
    await phone.calm(3)
    assert len(deck.sent) == (missing == "nothing")
    told = MISHEARD if missing in ("the line", "the playback") else NOT_SENT
    assert (told in phone.said) is (missing != "nothing")


async def test_a_restart_between_the_attempt_and_its_answer_is_told_never_repeated(
    phone, deck, store, clock
):
    await phone.call()
    deck.fate = asyncio.Event()
    await phone.ask(ISSUE, PASS)
    await phone.frames(50, 0.0)
    assert len(deck.sent) == 1
    again = Phone(deck, store, clock, kept=store.read())
    await again.call()
    await again.calm(3)
    assert len(deck.sent) == 1 and UNCERTAIN in again.said
    # The new process is given the conversation so far.
    again.talker.answers.append("Juu.")
    await again.speak("Mitä sanoinkaan?")
    assert f"Owner: {ISSUE}" in again.talker.asked[-1]
    assert "It is not known whether this reached" in again.talker.asked[-1]
    deck.fate.set()
    # One that was still waiting for its quiet was not sent, and the voice log says so.
    waited = {"id": "r1", "words": ISSUE, "state": "held"}
    Phone(deck, store, clock, left={"requests": [waited]})
    assert deck.dropped_ == [("r1", ISSUE, "The deck started again.")]


async def test_a_reading_in_doubt_after_a_restart_is_told_as_incomplete(phone, deck, store, clock):
    await phone.call()
    await phone.reads("🔊 Valmis. Haluatko nähdä sen?")
    again = await Phone(deck, store, clock, kept=store.read()).call()
    await again.calm(3)
    assert again.said == [CUT_READING]


@pytest.mark.parametrize("answer", [TalkerFailed("silent"), None])
async def test_a_talker_that_fails_gives_the_voice_mode_back(phone, deck, answer):
    await phone.call()
    if answer is None:

        async def ready():
            raise TalkerFailed("could not start")

        phone.talker.ready = ready
    else:
        phone.talker.answers.append(answer)
    await phone.speak("Huomenta")
    ((fallback),) = phone.of("fallback")
    assert fallback["text"] == FALL_BACK and fallback["wav"]
    assert phone.talk.closed and phone.talker.gone and deck.ended == [phone.talk]
    assert phone.got[-1] is fallback and not phone.of("ended")


async def test_speech_away_three_times_cancels_tells_and_falls_back(phone, deck):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    deck.deaf = True
    deck.ears[-1].close()
    await settle()
    (fallback,) = phone.of("fallback")
    assert NOT_SENT in fallback["text"] and deck.sent == []


async def test_misheard_three_times_falls_back_and_says_so_before_that(phone, deck):
    await phone.call()
    for _ in range(3):
        assert not phone.of("fallback")
        await phone.speak(SpeechFailed("busy"))
        deck.mute = True
        if not phone.talk.closed:
            assert MISHEARD in phone.talk.tell
    assert phone.of("fallback")


async def test_a_taken_over_conversation_sends_nothing(phone, deck, store, clock):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    other = Phone(deck, store, clock, left=store.read())  # it claims the record
    await phone.frames(50, 0.0)
    assert deck.sent == []
    (ended,) = phone.of("ended")
    assert ended["reason"] == "taken" and ended["text"] == NOT_SENT
    assert store.holder() == other.talk.id
    await other.call()
    await other.calm(3)
    assert NOT_SENT in other.said


# --- the deck chat follows the conversation (#5905)

WHAT = "Mitä se varastotyö minulta tarvitsee?"
FOUND = "Varastotyö odottaa vastaustasi."


async def test_the_deck_chat_follows_each_exchange_but_not_the_greeting(phone, deck):
    await phone.call()
    assert deck.followed == []
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm()
    (text,) = deck.followed
    lines, _, line = text.partition("\n\n")
    assert lines == f"Owner: {WHAT}\nYou: Katsotaan." and line == voice_talk.FOLLOW_LINE
    assert deck.sent == []  # through its own port: not the owner's words, never a request
    await phone.ask("Entä se toinen?", "Se on valmis.")
    await phone.calm(2)
    assert [t.partition("\n\n")[0] for t in deck.followed][1:] == [
        "Owner: Entä se toinen?\nYou: Se on valmis."
    ]


async def test_lines_wait_while_the_deck_chat_works_and_go_together(phone, deck):
    await phone.call()
    deck.chat = deck.chat._replace(working=True)
    await phone.ask(WHAT, "Katsotaan.")
    await phone.ask("Entä se toinen?", "Se on valmis.")
    await phone.calm(3)
    assert deck.followed == []
    deck.chat = deck.chat._replace(working=False)
    await phone.calm(2)
    (text,) = deck.followed
    assert text.partition("\n\n")[0] == (
        f"Owner: {WHAT}\nYou: Katsotaan.\nOwner: Entä se toinen?\nYou: Se on valmis."
    )


async def test_a_request_goes_first_and_carries_the_lines(phone, deck):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    await phone.frames(30, 0.0)
    await phone.talk.tick()
    await settle()
    assert deck.followed == [] and deck.sent == []  # still time to say no: nothing goes
    await phone.calm(3)
    assert len(deck.sent) == 1 and f"Owner: {ISSUE}" in deck.sent[0][1]
    assert deck.followed == []  # its message had them
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm(2)
    assert [t.partition("\n\n")[0] for t in deck.followed] == [f"Owner: {WHAT}\nYou: Katsotaan."]


@pytest.mark.parametrize("reply", [f"💡 {FOUND}", f"Luin sen.\n\n💡 {FOUND}", f"🔊 {FOUND}", FOUND])
async def test_what_it_finds_goes_to_the_talker_who_says_it(phone, deck, reply):
    await phone.call()
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm()
    assert len(deck.followed) == 1
    phone.talker.answers.append("Varastotyö odottaa sinulta vastausta.")
    await phone.reads(reply)
    await phone.calm()
    assert f"[The deck chat found: {FOUND}]" in phone.talker.asked[-1]
    assert FOUND not in phone.said  # not read aloud word for word
    assert phone.said[-1] == "Varastotyö odottaa sinulta vastausta."
    await phone.hear_it_out()
    await phone.calm(3)
    assert phone.said.count("Varastotyö odottaa sinulta vastausta.") == 1
    assert len(deck.followed) == 1  # what it says of a finding is not sent back


async def test_nothing_found_says_nothing(phone, deck):
    await phone.call()
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm()
    asked, said = len(phone.talker.asked), list(phone.said)
    await phone.reads("💡")
    await phone.calm(3)
    assert len(phone.talker.asked) == asked and phone.said == said


async def test_a_reply_to_a_request_is_still_read_aloud(phone, deck):
    await phone.call()
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm()
    await phone.ask(ISSUE, PASS)
    await phone.calm(3)
    assert len(deck.sent) == 1
    await phone.reads("🔊 Tein issuen.")
    assert phone.said[-1] == "Tein issuen."


async def test_a_reply_written_before_the_batch_is_read_aloud(phone, deck):
    """The request's reply is in the chat, not read yet, when the next batch goes."""
    await phone.call()
    await phone.ask(ISSUE, PASS)
    await phone.calm(3)
    old = deck.chat.replies
    deck.chat = deck.chat._replace(replies=(*old, Reply(2, "2026-01-02", "🔊 Tein issuen.", True)))
    phone.talk.follow.append("Owner: jotain")
    await phone.talk._follow_next()
    assert len(deck.followed) == 1
    await phone.calm()
    assert phone.said[-1] == "Tein issuen."


async def test_the_talker_asks_the_deck_chat_nothing(phone, deck):
    assert ">?" not in voice_talk.TALKER_PROMPT
    await phone.call("Moikka!\n>? What waits for the owner?")
    await phone.ask(WHAT, "Katsotaan.\n>? What is 12?\n")
    await phone.calm(3)
    assert deck.sent == [] and phone.said == ["Moikka!", "Katsotaan."]
    assert "What is 12" not in deck.followed[0]


async def test_a_reply_is_read_only_a_moment_after_the_conversations_own_words(phone, deck, clock):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    await phone.calm(3)
    phone.talker.answers.append("Katsotaan.")
    await phone.speak(WHAT)
    await phone.frames(60, 0.0)
    old = deck.chat.replies
    deck.chat = History("leg1", (*old, Reply(2, "2026-01-02", "🔊 Vastaus.", True)), True)
    await phone.hear_it_out()
    await phone.ticks(3)
    assert "Vastaus." not in phone.said
    await phone.calm()
    assert phone.said[-1] == "Vastaus."


@pytest.mark.parametrize("fate", ["refused", "unknown"])
async def test_a_refused_batch_goes_with_the_next_one_but_a_lost_one_not_again(phone, deck, fate):
    await phone.call()
    deck.follow_fate = (fate, "no")
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm()
    assert len(deck.followed) == 1
    deck.follow_fate = ("sent", "")
    await phone.ask("Entä se toinen?", "Se on valmis.")
    await phone.calm(2)
    first = f"Owner: {WHAT}\nYou: Katsotaan.\n" if fate == "refused" else ""
    assert deck.followed[-1].partition("\n\n")[0] == (
        f"{first}Owner: Entä se toinen?\nYou: Se on valmis."
    )


async def test_a_finding_wakes_a_resting_conversation(phone, deck):
    await phone.call()
    await phone.ask(WHAT, "Katsotaan.")
    await phone.calm()
    await phone.rests()
    phone.talker.answers.append("Varastotyö odottaa sinulta vastausta.")
    await phone.reads(f"💡 {FOUND}")
    await phone.calm()
    assert not phone.talk.resting and phone.said[-1] == "Varastotyö odottaa sinulta vastausta."


# --- resting: the owner's eight seconds


@pytest.mark.parametrize("noise", [None, "", "television"])
async def test_eight_quiet_seconds_and_it_stops_listening(phone, deck, clock, noise):
    await phone.call()
    await phone.frames(150, 0.0)
    if noise is not None:  # no words, or somebody else's voice
        await phone.speak({"text": "", "other_voice": True} if noise else "", 0.5)
    await phone.frames(30 if noise is None else 2, 0.0)
    await phone.ticks(1)
    assert not phone.of("resting")
    await phone.frames(60, 0.0)
    await phone.ticks(2)
    assert phone.of("resting") == [{"type": "resting", "beep": True}]
    assert not phone.of("ended") and not phone.talker.gone and phone.said == ["Moikka!"]
    # What the room says now is not shown, answered or recognised.
    seen, asked = len(phone.got), len(phone.talker.asked)
    deck.words.append("Tee issue tästä")
    await phone.speak("Tee issue tästä")
    await phone.calm(3)
    assert deck.checked == 1 and len(deck.words) == 2
    assert len(phone.got) == seen and len(phone.talker.asked) == asked
    # After ten minutes the talker's process goes; the conversation stays.
    clock.now += 601
    await phone.ticks(1)
    assert phone.talker.gone and not phone.talk.closed


async def test_a_sentence_begun_before_the_limit_is_answered(phone, deck):
    await phone.call()
    await phone.frames(195, 0.0)  # 7.9 s with the 50 of the call
    deck.hear_gate = asyncio.Event()
    await phone.speak("Mitä siellä on käynnissä?", 2.0)
    await phone.calm(2)
    assert not phone.of("resting")
    phone.talker.answers.append("Ei mitään.")
    deck.hear_gate.set()
    await settle()
    await phone.calm(1)
    assert phone.said[-1] == "Ei mitään." and not phone.of("resting")
    await phone.hear_it_out()
    await phone.frames(240, 0.0)
    await phone.ticks(1)
    assert not phone.of("resting")  # eight new seconds from the end of the answer
    await phone.frames(12, 0.0)
    await phone.ticks(1)
    assert phone.of("resting")


@pytest.mark.parametrize("ours", [False, True])
async def test_speech_that_goes_on_over_the_limit_is_judged_once(phone, deck, ours):
    """A television with no pause, begun before the limit, must not hold it open."""
    await phone.call()
    await phone.frames(100, 0.0)
    talks = {"text": "Mitä siellä"} if ours else {"text": "", "dropped_voice": True}
    deck.words += [talks, {"text": "Mitä siellä on?"}]
    for _ in range(6):  # from 4.8 s to 12.5 s
        await phone.frames(40, 0.9)
        await phone.ticks(1)
        assert ours or not phone.of("resting") or phone.talk.processed > 310
    assert bool(phone.of("resting")) is not ours and len(deck.words) == 1
    phone.talker.answers.append("Ei mitään.")
    await phone.frames(13, 0.0)
    assert phone.said[-1] == ("Ei mitään." if ours else "Moikka!")
    assert deck.checked == (0 if ours else 1)  # after that it is only asked for its name


async def test_a_tap_hears_nothing_from_before_it(phone, deck):
    """Neither a phrase the room is in the middle of nor one waiting for the name check."""
    await phone.call()
    await phone.rests()
    deck.name_gate = asyncio.Event()
    deck.names += [(False, False), (False, False)]
    deck.words.append("Telkkari puhuu")
    for _ in range(2):
        await phone.frames(30, 0.9)
        await phone.frames(13, 0.0)
    await phone.frames(30, 0.9)
    phone.talk.listen()
    deck.name_gate.set()
    await phone.frames(13, 0.0)
    assert len(deck.words) == 1 and MISHEARD not in phone.talk.tell
    deck.words.clear()
    await phone.ask("Mitä siellä on käynnissä?", "Ei mitään.")
    assert phone.said[-1] == "Ei mitään." and len(phone.of("you")) == 1


@pytest.mark.parametrize("how", ["tap", "microphone", "detector", "line"])
async def test_a_name_said_before_a_tap_or_a_gap_is_not_used(phone, deck, how):
    """Its check is still going on when that happens, and says yes."""
    await phone.call()
    await phone.rests()
    deck.name_gate = asyncio.Event()
    deck.names.append((True, True))
    asked = len(phone.talker.asked)
    await phone.speak("Hei Jarvis, tee issue tästä")
    if how == "tap":
        phone.talk.listen()
    elif how == "microphone":
        phone.talk.microphone_off()
    elif how == "detector":
        deck.ears[-1].close()
    else:
        phone.talk.detach()
        phone.talk.attach(phone.got.append)
    await settle()
    deck.name_gate.set()
    await settle()
    assert deck.checked == 1 and len(deck.words) == 1 and not phone.talk.hearing
    assert not phone.of("you") and len(phone.talker.asked) == asked
    assert phone.talk.resting is (how != "tap")
    deck.words.clear()
    if how != "tap":  # the name said again is heard
        deck.names.append((True, False))
        await phone.speak("")
        assert not phone.talk.resting


@pytest.mark.parametrize("waits", [2, 20])
async def test_the_facts_are_fresh_again_once_it_listens(phone, deck, clock, waits):
    reads = []

    async def facts():
        reads.append(1)
        return deck.known

    deck.facts = facts
    await phone.call()
    await phone.rests()
    phone.talk._spawn(phone.talk._facts_loop())  # its wait of minutes begins
    await settle()
    clock.now += waits
    phone.talk.listen()
    await settle()
    assert len(reads) == 2


async def test_half_a_sentence_is_asked_about_before_it_rests(phone, deck):
    await phone.call()
    gate = asyncio.Event()
    phone.talker.answers += [(gate, "..."), "Mitä jatkoksi?"]
    await phone.speak("Tee issue siitä että")
    await phone.frames(220, 0.0)  # the talker is slow
    gate.set()
    await settle()
    await phone.calm(3)
    assert phone.said[-1] == "Mitä jatkoksi?" and not phone.of("resting")
    await phone.hear_it_out()
    await phone.rests()


@pytest.mark.parametrize("line", ["kept", "lost"])
async def test_a_microphone_turned_off_rests_after_eight_seconds_too(phone, clock, line):
    await phone.call()
    phone.talk.microphone_off()
    if line == "lost":  # the page says it again on the line that comes back
        phone.talk.detach()
        phone.talk.attach(phone.got.append)
        phone.talk.microphone_off()
        await settle()
    clock.now += 7
    await phone.ticks(1)
    assert not phone.of("resting")
    phone.talk.hearing.append(0)  # said before that, its words still being written
    clock.now += 2
    await phone.ticks(1)
    assert not phone.of("resting")
    phone.talk.hearing.clear()
    await phone.ticks(1)
    assert phone.of("resting")


@pytest.mark.parametrize("how", ["name", "tap"])
async def test_its_name_or_a_tap_opens_it_again(phone, deck, how):
    await phone.call()
    await phone.rests()
    if how == "name":
        deck.names.append((True, False))
        await phone.frames(30, 0.9)
        await phone.frames(13, 0.0)
    else:
        phone.talk.listen()
    assert phone.of("awake") == [{"type": "awake", "beep": True}]
    assert phone.said == ["Moikka!"]
    await phone.ask("Mitä siellä on käynnissä?", "Ei mitään.")
    assert phone.said[-1] == "Ei mitään."
    assert len(phone.of("resting")) == 1
    await phone.rests()
    assert len(phone.of("resting")) == 2


@pytest.mark.parametrize(
    ("heard", "left"),
    [
        ({"text": "Hei Jarvis, mitä odottaa minua?"}, "mitä odottaa minua?"),
        (
            {
                "text": "Hey, Jarvis. Mitä odottaa minua?",
                "segments": [
                    {"text": "Hey, Jarvis."},
                    {"text": "Mitä odottaa"},
                    {"text": "minua?", "unsure": True},
                ],
            },
            "Mitä odottaa (unsure: minua?)",
        ),
        (
            {
                "text": "Hey Jarvis, mitä odottaa minua?",
                "segments": [
                    {"text": "Hey"},
                    {"text": "Jarvis, mitä odottaa", "unsure": True},
                    {"text": "minua?"},
                ],
            },
            "(unsure: mitä odottaa) minua?",
        ),
        (  # the name is only in the other engine's words, which have no marks of their own
            {
                "text": "Harvest mitä",
                "whisper": "Hey Jarvis, mitä odottaa?",
                "segments": [{"text": "Harvest mitä", "unsure": True}],
            },
            "(unsure: mitä odottaa?)",
        ),
        ({"text": "Harvest mitä odottaa minua?"}, None),
        ({"text": "Mitä odottaa?", "whisper": "Hey Jarvis, mitä odottaa?"}, "mitä odottaa?"),
    ],
)
async def test_a_question_in_one_breath_with_its_name(phone, deck, heard, left):
    await phone.call()
    await phone.rests()
    asked = len(phone.talker.asked)
    deck.names.append((True, True))
    phone.talker.answers.append("Ei mikään.")
    await phone.speak(heard)
    assert phone.of("awake")
    if left is None:  # the name is not in the words: they may be anything
        await phone.calm()
        assert len(phone.talker.asked) == asked and phone.said[-1] == MISHEARD
        return
    assert phone.said[-1] == "Ei mikään."
    assert left in phone.talker.asked[-1] and "arvis" not in phone.talker.asked[-1]


async def test_words_after_a_pause_wait_for_the_check_of_the_name(phone, deck):
    await phone.call()
    await phone.rests()
    deck.name_gate = asyncio.Event()
    deck.names.append((True, False))
    phone.talker.answers.append("Ei mikään.")
    await phone.frames(30, 0.9)
    await phone.frames(13, 0.0)
    await phone.speak("Mitä odottaa minua?")  # ends before the name is found
    deck.name_gate.set()
    await settle()
    assert phone.said[-1] == "Ei mikään." and "Mitä odottaa minua?" in phone.talker.asked[-1]
    assert deck.checked == 1


@pytest.mark.parametrize("room", [False, True])
async def test_a_deck_chat_reply_is_read_while_it_rests(phone, deck, room):
    await phone.call()
    await phone.rests()
    old = deck.chat.replies
    deck.chat = History("leg1", (*old, Reply(2, "2026-01-02", QUESTION, True)), True)
    phone.clock.now += 2
    if room:  # people talk there; a phrase just begun may be its name
        await phone.frames(60, 0.9)
        await phone.ticks(1)
        assert phone.said[-1] == "Moikka!"
        await phone.frames(130, 0.9)
    await phone.ticks(1)
    assert phone.said[-1] == QUESTION.removeprefix("🔊 ")
    assert phone.of("awake") == [{"type": "awake", "beep": False}]
    await phone.frames(13, 0.0)
    assert deck.checked == 0 and MISHEARD not in phone.said
    await phone.hear_it_out()
    await phone.ask("Joo", "Vastaan kyllä.\n>> Yes, merge 12\n")
    await phone.frames(50, 0.0)
    ((_, text, heard),) = deck.sent
    assert text.startswith("Joo") and heard.seq == 2


@pytest.mark.parametrize("tapped", [False, True])
async def test_a_phrase_begun_after_the_limit_is_not_for_it(phone, deck, tapped):
    """All the sound came at once, so its words are still being written when it rests."""
    await phone.call()
    deck.hear_gate = asyncio.Event()
    await phone.frames(260, 0.0)
    await phone.speak("Tee issue tästä")
    await phone.ticks(1)
    assert phone.of("resting")
    if tapped:
        phone.talk.listen()
    asked = len(phone.talker.asked)
    deck.hear_gate.set()
    await settle()
    assert not phone.of("you") and len(phone.talker.asked) == asked


@pytest.mark.parametrize("queued", [False, True])
async def test_a_chat_that_cannot_be_read_is_told_once_they_talk_again(phone, deck, clock, queued):
    """Also when that was about to be said as the eight seconds ran out."""
    await phone.call()
    if queued:
        await phone.frames(195, 0.0)
        deck.chat = None
        await phone.talk._look_at_chat()
        clock.now += 5
        await phone.talk._look_at_chat()
        assert phone.talk.tell == [HISTORY_LOST]
        await phone.frames(10, 0.0)
        await phone.ticks(1)
    await phone.rests()
    deck.chat = None
    for _ in range(4):
        clock.now += 5
        await phone.calm()
    assert not phone.of("awake")
    phone.talk.listen()
    await phone.calm(3)
    assert phone.said == ["Moikka!", HISTORY_LOST]


async def test_words_lost_just_before_it_rests_are_still_told(phone, deck):
    await phone.call()
    await phone.frames(195, 0.0)
    await phone.speak(SpeechFailed("away"))
    await phone.calm(3)
    assert MISHEARD in phone.said


async def test_it_comes_back_resting(phone, deck, store, clock):
    await phone.call()
    await phone.rests()
    phone.talk.detach()
    phone.got.clear()
    await phone.call()
    assert phone.of("resting") == [{"type": "resting", "beep": False}] and not phone.said
    again = Phone(deck, store, clock, kept=store.read())  # and after a restart
    await again.call()
    assert again.of("resting") == [{"type": "resting", "beep": False}] and not again.said


@pytest.mark.parametrize(
    "what",
    ["sound stops", "sound comes back", "playback fails", "never played", "microphone off"],
)
async def test_a_wait_that_rests_on_nothing_heard_cancels(phone, deck, clock, what):
    await phone.call()
    if what == "never played":
        phone.talker.answers.append(PASS)
        await phone.speak(ISSUE)
        clock.now += 11
        await phone.talk.tick()
    else:
        await phone.ask(ISSUE, PASS)
        await phone.frames(10, 0.0)
        if what == "sound stops":
            clock.now += 1.5
            await phone.ticks(8)
        elif what == "sound comes back":  # but the part between them is missing
            clock.now += 1.5
            await phone.frames(50, 0.0)
            assert deck.sent == [] and not phone.of("cancelled")
            await phone.ticks(8)
        elif what == "microphone off":
            phone.talk.microphone_off()
        else:
            await phone.talk.playback_failed()
    await phone.calm(3)
    assert deck.sent == [] and NOT_SENT in phone.said
    ((_, words, why),) = deck.dropped_  # the voice log names the reason
    assert words == ISSUE and why


@pytest.mark.parametrize("words", [None, "ei kun odota"])
async def test_a_request_waits_for_sound_that_comes_late(phone, deck, clock, words):
    """This process stood still for five seconds: the sound is on its way, not lost."""
    await phone.call()
    await phone.ask(ISSUE, PASS)
    await phone.frames(10, 0.0)
    clock.now += 5
    await phone.ticks(3)
    assert deck.sent == [] and not phone.of("cancelled")
    if words:
        deck.words.append(words)
        phone.talker.answers.append("Selvä, odotan.")
        await phone.frames(20, 0.9, late=True)
    await phone.frames(136 if words else 156, 0.0, late=True)
    await phone.hear_it_out()
    await phone.calm(3)
    assert len(deck.sent) == (words is None)
    assert bool(phone.of("cancelled")) is bool(words) and NOT_SENT not in phone.said


async def test_a_phrase_with_a_hole_in_it_is_thrown_away(phone, deck, clock):
    """Sound is lost while they speak: what is left is no whole sentence to pass on."""
    await phone.call()
    await phone.frames(30, 0.9)
    phone.talk.audio(bytes(FRAME_BYTES))  # the detector has not answered for this one
    clock.now += 1.5
    await phone.ticks(8)
    phone.deck.ears[-1].out.put_nowait([0.9])
    await settle()
    assert not phone.talk.speaking and phone.talk.processed == phone.talk.received
    await phone.frames(13, 0.0)
    await phone.calm()
    assert phone.said[-1] == MISHEARD and not phone.of("you") and deck.words == []
    await phone.hear_it_out()
    await phone.ask(ISSUE, PASS)
    await phone.frames(50, 0.0)
    assert len(deck.sent) == 1


@pytest.mark.parametrize("straddles", [False, True])
async def test_a_frame_begun_before_the_questions_end_is_no_answer(phone, deck, straddles):
    await phone.call()
    await phone.reads(QUESTION)
    half = bytes(FRAME_BYTES // 2)
    if straddles:
        phone.talk.audio(half)
    await phone.hear_it_out()
    phone.talk.audio(half if straddles else bytes(FRAME_BYTES))
    deck.ears[-1].out.put_nowait([0.9])
    phone.talker.answers.append("Vastaan kyllä.\n>> Yes, merge 12\n")
    await phone.speak("Joo")
    await phone.hear_it_out()
    await phone.calm(2)
    assert len(deck.sent) == (not straddles)


async def test_words_over_a_say_back_that_is_read_on_take_the_request_back(phone, deck):
    """With "Interrupt by talking" off the reading goes on, but the request does not."""
    await phone.call()
    phone.talk.interrupts = False
    phone.talker.answers.append(PASS)
    await phone.speak(ISSUE)
    assert phone.talk.request is not None and phone.talk.out
    await phone.frames(5, 0.9)  # a short "ei", over before the reading is
    await phone.frames(20, 0.0)
    assert phone.of("cancelled") and not phone.of("stop")
    await phone.hear_it_out()
    await phone.calm(3)
    assert deck.sent == [] and phone.said.count(NOT_SENT) == 1


async def test_the_microphone_turned_off_mid_phrase_and_on_again(phone, deck):
    """What the detector still says about the sound thrown away is not taken for the new."""
    await phone.call()
    phone.talk.audio(bytes(FRAME_BYTES * 6))  # not answered by the detector yet
    phone.talk.microphone_off()
    deck.ears[-1].out.put_nowait([0.9] * 6)
    await phone.frames(2, 0.0)
    assert not phone.talk.speaking and not phone.talk.loud and not phone.talk.frames
    await phone.ask(ISSUE, PASS)
    await phone.frames(50, 0.0)
    assert len(deck.sent) == 1


async def test_a_lost_record_sends_nothing(phone, deck, store):
    await phone.call()
    await phone.ask(ISSUE, PASS)
    store.path.unlink()
    await phone.calm(3)
    assert deck.sent == [] and NOT_SENT in phone.said
    store.path.write_text("{broken")
    store.path.chmod(0o644)
    store.path.with_suffix(".tmp").write_text("{left by a crash, and longer than the record}" * 99)
    store.path.with_suffix(".tmp").chmod(0o644)
    phone.talk._save()
    assert store.holder() == phone.talk.id and store.path.stat().st_mode & 0o777 == 0o600
    store.path.write_text("{broken")
    assert store.read() is None


async def test_history_that_stays_away_is_told_once(phone, deck, clock):
    deck.chat = None
    await phone.call()
    assert HISTORY_LOST not in phone.said  # a leg just started has none for a moment
    clock.now += 5
    await phone.calm(2)
    await phone.hear_it_out()
    await phone.calm(4)
    assert phone.said.count(HISTORY_LOST) == 1
    # What is there when it can be read again is where the reading starts, not read aloud.
    deck.chat = History("leg1", (Reply(1, "", "🔊 Vanha."),), True)
    await phone.calm(3)
    assert "Vanha." not in phone.said


async def test_an_interrupted_answer_goes_nowhere_and_the_correction_gets_its_own(phone, deck):
    await phone.call()
    gate = asyncio.Event()
    phone.talker.answers += [(gate, "Vanha vastaus.\n>> old\n"), "Uusi vastaus."]
    await phone.speak("Mitä on jonossa")
    await phone.speak("Eiku mitä on valmiina")
    assert phone.talker.interrupted
    gate.set()
    await settle()
    await phone.hear_it_out()
    await phone.calm(3)
    assert "Vanha vastaus." not in phone.said and "Uusi vastaus." in phone.said
    assert deck.sent == []


async def test_a_talker_that_dies_after_it_was_cut_off_keeps_the_talk_going(phone, deck):
    await phone.call()
    gate = asyncio.Event()

    async def dies(text):
        yield "Jonossa on kaksi työtä.\n"
        await gate.wait()
        raise TalkerFailed("gone")

    answers, phone.talker.exchange = phone.talker.exchange, dies
    await phone.speak("Mitä on jonossa")
    phone.talker.exchange = answers
    phone.talker.answers.append("Uusi vastaus.")
    await phone.speak("Eiku mitä on valmiina")
    gate.set()
    await settle()
    await phone.hear_it_out()
    assert "Uusi vastaus." in phone.said and not phone.talk.closed
    assert [line["heard"] for line in deck.records][:1] == ["Mitä on jonossa"]


async def test_an_unfinished_thought_waits_and_is_asked_once(phone, deck):
    await phone.call()
    phone.talker.answers += ["...", "Kerro loput?"]
    await phone.speak("Mä ajattelin että")
    assert phone.said == ["Moikka!"]
    await phone.calm(3)
    assert "They stopped there" in phone.talker.asked[-1] and phone.said[-1] == "Kerro loput?"


async def test_an_answer_resting_on_a_lost_source_is_asked_again(phone, deck, monkeypatch):
    await phone.call()
    gate = asyncio.Event()
    phone.talker.answers += [(gate, "Ei mitään."), "Kysyn sen."]
    await phone.speak("Mitä on käynnissä?")
    deck.known = voice_facts.Facts()
    loop = asyncio.create_task(phone.talk._facts_loop())
    await settle()
    gate.set()
    await settle()
    loop.cancel()
    assert "Ei mitään." not in phone.said and phone.said[-1] == "Kysyn sen."
    assert voice_facts.NOT_KNOWN in phone.talker.asked[-1]


@pytest.mark.parametrize("still", ["written", "played"])
@pytest.mark.parametrize(
    "now", ["gone", "changed", "lost", "one more", "more not known before", "only the status"]
)
async def test_an_answer_begun_on_facts_that_ended_plays_on_and_is_corrected(
    phone, deck, still, now
):
    def facts(*rows, known=("waiting",)):
        return voice_facts.Facts(
            rows, frozenset(known), frozenset(("waiting", row) for row in rows)
        )

    deck.known = phone.talk.facts = facts("- acme/games#1 Nappi: Eka vai toka?")
    await phone.call()
    gate, answers = asyncio.Event(), phone.talker.exchange

    async def slow(text):
        phone.talker.asked.append(text)
        yield "Nappi kysyy ekaa vai tokaa.\n"
        await gate.wait()
        yield "Kumpi niistä?\n"

    phone.talker.exchange = slow
    if still == "played":
        gate.set()
    await phone.speak("Mitä odottaa minua?")
    phone.talker.exchange = answers
    correction = "..." if now == "one more" else "Nappi ei enää odota."  # nothing it said ended
    phone.talker.answers.append(correction)
    kept = phone.talk.facts.rows
    deck.known = {
        "gone": facts(),
        "changed": facts("- acme/games#1 Nappi: Kolmas vai neljäs?"),
        "lost": voice_facts.Facts(),
        "one more": facts("- acme/games#1 Nappi: Eka vai toka?", "- acme/games#2 Uusi: Joko?"),
        "more not known before": voice_facts.Facts(
            (), frozenset({"waiting", "running"}), kept | {("running", "acme/games#3 Kolmas")}
        ),
        "only the status": voice_facts.Facts(("RUNNING: 2",), frozenset({"waiting"}), kept),
    }[now]
    loop = asyncio.create_task(phone.talk._facts_loop())
    await settle()
    gate.set()
    await settle()
    loop.cancel()
    asked = len(phone.talker.asked)
    assert phone.said[-1] == "Kumpi niistä?" and not phone.of("stop")  # played to its end
    await phone.hear_it_out()
    await phone.calm(2)
    if now in ("only the status", "more not known before"):
        assert len(phone.talker.asked) == asked  # nothing to correct
        return
    assert len(phone.talker.asked) == asked + 1
    assert phone.said[-1] == ("Kumpi niistä?" if now == "one more" else "Nappi ei enää odota.")
    assert voice_talk.CORRECT in phone.talker.asked[-1]
    assert "Mitä odottaa minua?" not in phone.talker.asked[-1]  # not answered again
    assert phone.said.count("Nappi kysyy ekaa vai tokaa.") == 1


# --- the quick talker's process


class Process:
    """A stand-in ``claude``: what it is told, and what it answers."""

    def __init__(self, deaf=False):
        self.told, self.stdout, self.returncode = [], asyncio.StreamReader(), None
        self.stdin, self.deaf = self, deaf

    def write(self, line):
        message = json.loads(line)
        self.told.append(message)
        if message["type"] == "control_request" and not self.deaf:
            self.ends()

    async def drain(self):
        pass

    def says(self, text):
        delta = {"type": "content_block_delta", "delta": {"text": text}}
        self._out({"type": "stream_event", "event": delta})

    def ends(self, **more):
        self._out({"type": "result", **more})

    def _out(self, event):
        self.stdout.feed_data((json.dumps(event) + "\n").encode())

    def kill(self):
        self.stdout.feed_eof()

    async def wait(self):  # a killed process has no return code until it is reaped
        self.returncode = -9
        return self.returncode


async def test_the_talker_drains_an_interrupted_answer_and_replaces_one_that_hangs(monkeypatch):
    monkeypatch.setattr(voice_talk, "REPLACE_TALKER_S", 0.01)
    made = []

    async def start():
        made.append(Process(deaf=len(made) == 0))
        return made[-1]

    talker = Talker(start)
    assert await talker.ready()
    made[0].says("Hei")
    pieces = talker.exchange("yksi")
    assert await anext(pieces) == "Hei"
    talker.interrupt()
    with pytest.raises(TalkerFailed):  # its answer never ends
        await anext(pieces)
    assert await talker.ready() and len(made) == 2

    made[1].says("Vanha")
    pieces = talker.exchange("kaksi")
    assert await anext(pieces) == "Vanha"
    talker.interrupt()
    assert [piece async for piece in pieces] == []
    assert not await talker.ready()  # the same process, which remembers
    made[1].says("Uusi")
    made[1].ends()
    assert [piece async for piece in talker.exchange("kolme")] == ["Uusi"]
    made[1].ends(is_error=True, result="limit")
    with pytest.raises(TalkerFailed, match="limit"):
        [piece async for piece in talker.exchange("neljä")]


@pytest.mark.parametrize(
    "busy", ["", "events", "half a sentence", "half a path", "a request", "a full pipe"]
)
async def test_a_silent_talker_is_given_up(monkeypatch, busy):
    monkeypatch.setattr(voice_talk, "SILENT_TALKER_S", 0.05)

    async def start():
        return Process()

    talker = Talker(start)
    await talker.ready()

    async def chatters(proc):
        while busy:
            if busy == "events":
                proc._out({"type": "system"})
            else:
                proc.says(
                    {"half a path": "versio 1.2:", "a request": ">> Make. It: so.\n"}.get(
                        busy, "ja sitten "
                    )
                )
            await asyncio.sleep(0.005)

    if busy == "a full pipe":
        talker.proc.drain = asyncio.Event().wait
    noise = asyncio.create_task(chatters(talker.proc))
    with pytest.raises(TalkerFailed):
        async with asyncio.timeout(2):
            [piece async for piece in talker.exchange("hei")]
    noise.cancel()
    silent = talker.proc
    assert await talker.ready() and talker.proc is not silent


async def test_a_long_answer_and_the_time_to_say_it_are_not_silence(monkeypatch):
    monkeypatch.setattr(voice_talk, "SILENT_TALKER_S", 0.1)

    async def start():
        return Process()

    talker = Talker(start)
    await talker.ready()
    pieces = []
    talker.proc.says("Yksi. ")
    async for piece in talker.exchange("hei"):
        pieces.append(piece)
        await asyncio.sleep(0.15)  # it is being made into sound
        talker.proc.says("Lisää. ") if len(pieces) < 3 else talker.proc.ends()
    assert len(pieces) == 3


# --- the joins to the deck


async def test_a_send_that_lands_late_is_still_reported(monkeypatch):
    from agentdeck import voice_helper
    from agentdeck.web import routes_voice_talk

    gate, reports, posted = asyncio.Event(), [], []

    class Form:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def post(self, *_, headers, **__):
            posted.append(headers)
            await gate.wait()
            return SimpleNamespace(is_success=True)

    async def sent(*report):
        reports.append(report)

    state = SimpleNamespace(voice_send_begins=lambda *_: None, voice_send_ended=lambda *_: None)
    monkeypatch.setattr(routes_voice_talk, "get_state", lambda _: state)
    monkeypatch.setattr(voice_helper, "sent", sent)
    ports = routes_voice_talk.DeckPorts(SimpleNamespace(app=None), "key", "chat")
    ports._deck = Form
    sending = asyncio.create_task(
        ports.send("id1", "Tee se\n\nnotes", None, lambda: True, lambda: True)
    )
    await settle()
    assert reports == [] and not sending.done()  # its end is waited for
    gate.set()
    assert (await sending)[0] == "sent"
    assert reports == [("key", "id1", "Tee se", "conversation")]
    # What the deck chat follows (#5905) goes the same way, but not as the owner's words.
    assert await ports.follow("id2", "Owner: hei\n\nline", lambda: True) == ("sent", "")
    assert reports[-1] == ("key", "id2", "Owner: hei", "follow")
    assert "HX-Request" in posted[0] and "HX-Request" not in posted[1]


def test_a_conversation_that_ends_leaves_the_other_tabs_voice_mode_alone(monkeypatch):
    from agentdeck import voice_helper

    monkeypatch.setattr(voice_helper, "_voice_on", {"key": {"tab"}})
    monkeypatch.setattr(voice_helper, "_agents", {"key": "its fast agent"})
    voice_helper.talk_on("key", "talk")
    voice_helper.talk_off("key", "talk")
    assert voice_helper._voice_on == {"key": {"tab"}} and voice_helper._agents
    voice_helper.talk_off("key", "tab")
    assert voice_helper._voice_on == {}


# --- the facts


async def test_facts_say_what_is_known_apart_from_how_much_there_is():
    work = {"ref": "acme/games#1", "title": "Nappi", "question": "Eka vai toka?"}
    answers = {
        "/api/works/needs-you": {"ready": True, "works": [work], "older": 0},
        "/api/works/population": {"ready": True, "works": []},
        "/api/activity": {"merged_pull_requests": []},
        "/api/works/acme/games/1": {"summary": {"problem": "Se on pieni"}, "questions": []},
    }

    asked = []

    async def get(path, since=None, merged_since=None, **_query):
        if since:
            # Late notices: any received since the last read counts, for a merge of 12 hours.
            whole = datetime.now(UTC) - datetime.fromisoformat(merged_since)
            assert whole > timedelta(hours=11)
            asked.append(datetime.now(UTC) - datetime.fromisoformat(since))
        return answers[path]

    merges = voice_facts.Merges()
    full = await voice_facts.read(get, lambda: True, merges)
    assert full.known == {"waiting", "running", "merged"}
    assert ("waiting", "- acme/games#1 Nappi: Eka vai toka?") in full.rows
    assert "RUNNING: known and complete, 0" in full.lines
    assert "- acme/games#1 problem: Se on pieni" in full.lines
    # A running Work's name and a merge may be told, so a change in either counts.
    busy = {"work_id": "github_issue:acme/games#2", "title": "Uusi", "line": "Testaa"}
    busy |= {"section": next(iter(voice_facts.RUNNING)), "headline": "Testaa"}
    merge = {"ref": "acme/games#3", "title": "Valmis"}
    answers["/api/works/population"] = {"ready": True, "works": [busy]}
    answers["/api/activity"] = {"merged_pull_requests": [merge]}
    seen = [(await voice_facts.read(get, lambda: True, merges)).rows]
    for change in ({"line": "Odottaa"}, {"title": "Toinen"}):
        busy |= change
        seen.append((await voice_facts.read(get, lambda: True, merges)).rows)
    assert full.rows < seen[0] == seen[1] != seen[2] and len(seen[0]) == len(full.rows) + 2
    # The notices of twelve hours are gone through once; what they held is remembered, until
    # it is older than that.
    assert asked[0] > timedelta(hours=11) and max(asked[1:]) < timedelta(minutes=1)
    answers["/api/activity"] = {"merged_pull_requests": []}
    merges.rows["acme/games#4"] = {
        "ref": "acme/games#4",
        "title": "Vanha",
        "merged_at": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
    }
    kept = {row for row in (await voice_facts.read(get, lambda: True, merges)).rows}
    assert ("merged", "acme/games#3 Valmis") in kept and "Vanha" not in str(kept)
    # A part not read is asked again, however long ago it was.
    merges.upto -= timedelta(hours=1)
    answers["/api/activity"] = {"merged_pull_requests": [], "unreadable_streams": ["a/b"]}
    for _ in range(2):
        part = await voice_facts.read(get, lambda: True, merges)
        assert "merged" not in part.known and asked[-1] > timedelta(hours=1)
    # A source that failed, and Works not all read, are not known.
    answers["/api/activity"] = None
    part = await voice_facts.read(get, lambda: False, merges)
    assert part.known == frozenset() and "known and complete" not in " ".join(part.lines)
    # The talker is told what changed, also what is gone.
    answers["/api/works/needs-you"]["works"] = []
    later = await voice_facts.read(get, lambda: True, merges)
    told = voice_facts.changes(later, frozenset(full.lines))
    assert "no longer true]\n- acme/games#1 Nappi: Eka vai toka?" in told
    assert "WAITING FOR THE OWNER: known and complete, 0" in told and not [
        row for source, row in later.rows if source == "waiting"
    ]
    # Works that have waited long are waiting too.
    answers["/api/works/needs-you"]["older"] = 1
    old = await voice_facts.read(get, lambda: True, merges)
    assert "WAITING FOR THE OWNER: known and complete, 1, 1 of them older" in old.lines[0]
    assert voice_facts.NOT_KNOWN in voice_facts.changes(voice_facts.Facts(), None)
    assert voice_facts.changes(full, frozenset(full.lines)) == ""


# --- what the spoken merge check reads


@pytest.mark.parametrize("idle_minutes", [1, 90])  # 90: the message starts a fresh leg
def test_the_deck_keeps_the_reply_they_had_heard_not_the_newest(tmp_path, idle_minutes):
    from urllib.parse import quote

    from fastapi.testclient import TestClient
    from test_meta_chat import KEY, _app

    app, starts, sends = _app(tmp_path, idle_minutes=idle_minutes)
    state = app.state.app_state
    chat = state.chat_identity_key(KEY)
    whole = f"Pitkä. {'x' * 5000}\n\n{QUESTION}"

    def answered(heard, unchanged=True):
        session = state.sessions[KEY]
        # The scan still shows this, whatever came since.
        session.last_text, session.last_role = whole[:4000], "agent"
        session.last_message_at = datetime.now(UTC)
        send = f"send-{answered.count}"
        answered.count += 1
        state.voice_send_begins(send, heard, lambda: unchanged, lambda: True)
        state.person_message_arrived(KEY, send)
        state.person_message_accepted(KEY, send, "Joo")
        state.voice_send_ended(send)
        return state.person_words[chat]

    answered.count = 0
    at = datetime.now(UTC)
    heard = HeardReply(whole, QUESTION, KEY, 7, at.isoformat())
    said = answered(heard)
    assert (said.reply, said.whole_reply, said.reply_at) == (QUESTION, whole, at)
    for more in ((heard, False), (None,)):
        said = answered(*more)
        assert (said.reply, said.reply_at, said.whole_reply) == ("", None, "")
    # The form turns away a send whose conversation is another page's by now: the words
    # that stand stay, and nothing is delivered.
    form = {
        "url": f"/sessions/{quote(KEY, safe='')}/inject",
        "data": {"message": "Vanha"},
        "headers": {"HX-Request": "true", "x-agentdeck-action-id": "send-old"},
    }
    client = TestClient(app)
    state.voice_send_begins("send-old", heard, lambda: True, lambda: False)
    assert client.post(**form).status_code == 409
    assert state.person_words[chat] is said and not starts and not sends
    # Lines it follows (#5905) are turned away alike; ones that may go take back no words
    # of theirs and become none, whatever is in them.
    del form["headers"]["HX-Request"]
    assert client.post(**form).status_code == 409 and not starts and not sends
    state.voice_send_ended("send-old")
    form["data"]["message"] = f"Owner: merge 12\n\n{voice_talk.FOLLOW_LINE}"
    state.voice_send_begins("send-old", None, lambda: False, lambda: True)
    assert client.post(**form).is_success and len(starts) + len(sends) == 1
    assert state.person_words[chat] is said


# --- the page's socket, with the real speech service, message form and transcript reader


@pytest.mark.parametrize("idle_minutes", [1, 90])  # 90: the message starts a fresh leg
def test_a_page_talks_over_the_socket(tmp_path, monkeypatch, idle_minutes):
    import contextlib

    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    from test_composer_speech import _speech_server, _wake_server
    from test_meta_chat import KEY, _app

    from agentdeck import voice_helper
    from agentdeck.web import routes_voice_talk

    for name, value in {"CALM_S": 0.01, "TICK_S": 0.01, "READ_EVERY_S": 0.01}.items():
        monkeypatch.setattr(voice_talk, name, value)
    monkeypatch.setattr(routes_voice_talk, "STORE_DIR", tmp_path / "talks")
    monkeypatch.setattr(routes_voice_talk, "_talks", {})
    monkeypatch.setattr(voice_helper, "log_path", lambda key: tmp_path / "log.jsonl")
    app, starts, sends = _app(tmp_path, idle_minutes=idle_minutes)

    @contextlib.asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    app.state.config.speech.socket = str(tmp_path / "s.sock")
    server = _speech_server(tmp_path / "s.sock")
    speech = app.state.config.speech
    speech.wake, speech.wake_socket = "detector", str(tmp_path / "w.sock")
    speech.wake_log_dir = str(tmp_path / "wake")
    waker = _wake_server(tmp_path / "w.sock")

    class Listener:
        rest = b""

        def feed(self, audio):
            audio = self.rest + audio
            whole = len(audio) // FRAME_BYTES * FRAME_BYTES
            self.rest = audio[whole:]
            return [0.9 if audio[at] else 0.0 for at in range(0, whole, FRAME_BYTES)]

    server.module.Listener = Listener
    chat = tmp_path / "projects" / "p" / "sid1.jsonl"
    chat.parent.mkdir(parents=True)

    def writes(text, at):
        block = {"role": "assistant", "content": [{"type": "text", "text": text}]}
        line = {"type": "assistant", "timestamp": at, "message": block}
        line["uuid"] = text
        with chat.open("a") as out:
            out.write(json.dumps(line) + "\n")

    writes("🔊 Vanha viesti.", "2026-01-01T00:00:00Z")

    class Claude(Process):
        def write(self, line):
            super().write(line)
            if '"control_request"' in line.decode():
                return
            words = json.loads(line)["message"]["content"]
            greets = words.endswith("no question.]")
            self.says("Moikka!" if greets else "Laitan sen.\n>> Say hello\n")
            self.ends()

    async def start_talker(_app):
        return Claude()

    monkeypatch.setattr(routes_voice_talk, "_start_talker", start_talker)
    url = f"/api/voice/talk?session={KEY}"
    quiet, loud = bytes(FRAME_BYTES), b"\x01\x60" * (FRAME_BYTES // 2)

    seen = []

    def until(page, kind):
        while (got := page.receive_json())["type"] != kind:
            seen.append(got["type"])
            assert got["type"] not in ("ended", "fallback"), got
        return got

    def is_quiet(page):
        monkeypatch.setattr(voice_talk, "QUIET_FRAMES", 40)  # not eight seconds of sound
        page.send_bytes(quiet * 45)

    def plays(page):
        line = until(page, "say")
        assert line["wav"]
        page.send_text(json.dumps({"type": "played", "n": line["n"]}))
        return line["text"]

    try:
        with TestClient(app) as client:
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(url, headers={"origin": "http://evil.test"}) as page:
                    page.receive_json()
            with client.websocket_connect("/api/voice/talk?session=claude_code:main:x") as page:
                assert page.receive_json()["type"] == "fallback"
            with client.websocket_connect(url + "&mic=Pixel") as page:
                mine = until(page, "started")["id"]
                assert plays(page) == "Moikka!"
                if "listening" not in seen:  # the ear opens before or after the greeting
                    until(page, "listening")
                page.send_text("nonsense")
                page.send_bytes(quiet * 10 + loud * 30 + quiet * 13)
                assert until(page, "you")["text"] == "hei maailma"
                assert server.speech.owners[-1] == (True, "Pixel")
                assert plays(page) == "Laitan sen."
                for _ in range(5):  # the request may stand a moment after its say-back
                    page.send_bytes(quiet * 45)
                    time.sleep(0.02)
                assert until(page, "sent")["words"] == "hei [unsure: maailma]"
                (message,) = [start["message"] for start in starts] if starts else sends
                assert bool(starts) is (idle_minutes == 90)
                assert "hei [unsure: maailma]\n\n(Voice conversation:" in message
                state = app.state.app_state
                said = state.person_words[state.chat_identity_key(KEY)]
                assert said.words.startswith("hei [unsure: maailma]") and said.reply == ""
                # A live microphone holds up no restart of the speech service.
                assert server.activity()["in_flight"] == 0
                if not starts:
                    now = datetime.now(UTC).isoformat(timespec="milliseconds")
                    writes("🔊 Terve takaisin.", now.replace("+00:00", "Z"))
                    assert plays(page) == "Terve takaisin."
                # The line drops; the page comes back to the same conversation.
            with client.websocket_connect(f"{url}&resume={mine}") as page:
                back = until(page, "started")
                assert back["id"] == mine and not back["fresh"]
                until(page, "listening")
                # Quiet, then its name, as the wake word detector finds it.
                is_quiet(page)
                assert until(page, "resting")["beep"]
                named = quiet * 12 + bytes(FRAME_BYTES - 2) + b"JT"  # what the stand-in hears
                page.send_bytes(quiet * 10 + loud * 30 + quiet * 13)
                page.send_bytes(quiet * 10 + loud * 30 + named)
                assert until(page, "awake")["beep"]
                is_quiet(page)
                until(page, "resting")
                page.send_text(json.dumps({"type": "listen"}))
                assert until(page, "awake")["beep"]
                # The same page on a second line takes it; the first one steers nothing now.
                with client.websocket_connect(f"{url}&resume={mine}") as second:
                    assert until(second, "started")["id"] == mine
                    page.send_text(json.dumps({"type": "end"}))
                    while (ended := page.receive_json())["type"] != "ended":
                        pass
                    assert ended["reason"] == "taken"
                    second.send_text(json.dumps({"type": "end"}))
                    while (ended := second.receive_json())["type"] != "ended":
                        pass
                    assert ended["reason"] == "stopped"
            with client.websocket_connect(url) as page:
                mine = until(page, "started")["id"]
                with client.websocket_connect(url) as other:
                    assert until(other, "started")["id"] != mine
                    while (ended := page.receive_json())["type"] != "ended":
                        pass
                    assert ended["reason"] == "taken"
                    with client.websocket_connect(f"{url}&resume={mine}") as late:
                        assert late.receive_json()["reason"] == "taken"
                    other.send_text(json.dumps({"type": "end"}))
                    while (ended := other.receive_json())["type"] != "ended":
                        pass
                    assert ended["reason"] == "stopped"
    finally:
        for one in (server, waker):
            one.shutdown()
            one.server_close()
    woken = [json.loads(line) for line in (tmp_path / "wake/wake-log.jsonl").open()]
    assert [(line["check"], line["woken"]) for line in woken] == [
        ("detector", False),
        ("detector", True),
    ]
    log = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()]
    (line,) = [line for line in log if line.get("heard")]
    assert line["heard"] == line["relay"] == "hei maailma" and line["say"] == "Laitan sen."
    assert [line["sent"] for line in log if "sent" in line] == ["hei [unsure: maailma]"]


async def test_family_talk_waits_for_alexa_follows_and_sends_actions_once(phone, deck):
    from agentdeck.web.routes_speech import WAKE_SPOKEN

    phone.talk.family_name = WAKE_SPOKEN["alexa"]
    phone.talk.attach(phone.got.append)
    await settle()
    assert phone.talk.resting and not phone.said
    deck.names.append((True, True))
    await phone.ask("Alexa, mikä sää?", "Tarkistan.")
    await phone.calm()
    assert deck.followed == ["Perhe: mikä sää?\nYou: Tarkistan.\n\n" + voice_talk.FAMILY_FOLLOW]
    phone.talker.answers.append("Sataa.")
    await phone.reads("💡 Sataa.")
    await phone.hear_it_out()
    assert phone.said == ["Tarkistan.", "Sataa."]
    await phone.frames(voice_talk.QUIET_FRAMES - 1, 0)
    await phone.ticks(1)
    assert not phone.talk.resting
    await phone.ask("Entä huomenna?", "Tarkistan huomisen.")
    await phone.calm()
    assert len(deck.followed) == 2
    await phone.frames(voice_talk.QUIET_FRAMES, 0)
    await phone.ticks(1)
    assert phone.talk.resting
    phone.talk.listen()
    phone.talker.answers.append(">> valot pois")
    await phone.speak("Sammuta valot")
    assert len(deck.sent) == 1
    assert deck.sent[0][1] == "Sammuta valot\n\n" + VOICE_LINE_FI
    assert phone.said[-1] == "Tarkistan huomisen."
    phone.talk.detach()
    phone.talk.attach(phone.got.append)
    await settle()
    await phone.rests()
    assert len(deck.sent) == 1 and len(deck.followed) == 2


async def test_family_playback_failure_returns_to_alexa(phone, deck):
    from agentdeck.web.routes_speech import WAKE_SPOKEN

    phone.talk.family_name = WAKE_SPOKEN["alexa"]
    phone.talk.attach(phone.got.append)
    await settle()
    phone.talk.listen()
    phone.talker.answers.append("Moi!")
    await phone.speak("Heippa")
    assert phone.said == ["Moi!"]
    await phone.talk.playback_failed()
    phone.talk.played(1)
    assert phone.talk.resting
