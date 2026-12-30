"""What the owner says to the new voice reaches the deck chat once, and what the deck chat
writes is read to them once (``agentdeck.voice.requests`` and ``chat``, #6443)."""

import asyncio
import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import pytest_asyncio
from test_voice import phones  # noqa: F401 - a fixture

from agentdeck.models import TranscriptEvent
from agentdeck.voice import chat as chats
from agentdeck.voice import requests as asks
from agentdeck.voice import talk as talks
from agentdeck.voice.chat import Chat
from agentdeck.voice.mind import MindFailed, pieces
from agentdeck.voice.parts import History, HistoryFailed, Reply
from agentdeck.voice.places import DECK, KITCHEN
from agentdeck.voice.requests import Requests
from agentdeck.voice.timeline import read_file
from agentdeck.voice_lines import talk_line
from agentdeck.web import routes_voice

FIX = "Joo, korjataan se zoomi.\n>> Fix the zoom"


class DeckChat:
    """The deck chat behind a test talk's ports."""

    def __init__(self, deck, **how):
        self.sent, self.followed, self.checked = [], [], []
        self.replies, self.version, self.working, self.lost = [], 0, False, False
        self.steps = ()
        self.verdicts = []  # what the check answers next; else all is new
        self.written = []  # what reached it, by the count that its replies have too
        self.queue = None  # a list: what was sent waits there for its turn
        self.results = []  # how the next sends end; else they arrive
        self.how = how
        deck.history, deck.send, deck.follow, deck.check = (
            self.history,
            self.send,
            self.follow,
            self.check,
        )
        deck.chat = self

    def writes(self, text, final=True):
        self.version += 1
        at = datetime.now(UTC).isoformat()
        self.replies.append(Reply(self._next(), at, text, final))

    def _next(self):
        return len(self.replies) + len(self.written)

    def _gets(self, text):
        if self.queue is not None:
            self.queue.append(text)
        else:
            self.written.append((self._next(), text))

    def begins(self):
        """The oldest message that waits gets its turn, which ends the one before it."""
        self.replies = [reply._replace(final=True) for reply in self.replies]
        self.written.append((self._next(), self.queue.pop(0)))

    async def history(self):
        if self.lost:
            raise HistoryFailed("away")
        version = self.version
        return History(
            "leg",
            tuple(self.replies),
            newest_is_reply=bool(self.replies),
            working=self.working,
            written=tuple(self.written),
            steps=self.steps,
            unchanged=lambda: self.version == version,
        )

    async def _end(self):
        result = self.results.pop(0) if self.results else ("sent", "")
        if isinstance(result, asyncio.Event):
            await result.wait()
            return "sent", ""
        return result

    async def send(self, send_id, words, note, heard, unchanged, mine):
        self.sent.append((words, note, heard))
        self._gets(f"[A deck note]\n\n{words}\n\n{note}")
        self.ids = [*getattr(self, "ids", []), send_id]
        assert mine()
        return await self._end()

    async def follow(self, send_id, text, mine):
        self.followed.append(text.partition("\n\n")[0])
        self._gets(text)
        return await self._end()

    async def check(self, text):
        self.checked.append(text)
        verdict = self.verdicts.pop(0) if self.verdicts else ""
        if verdict is None:
            raise TimeoutError
        return verdict or "1 new 2 new 3 new"

    @property
    def words(self):
        return [words for words, _, _ in self.sent]


def both(deck, pauses=True, checked=True):
    DeckChat(deck)
    return [Requests(deck, pauses), Chat(deck, checked)]


@pytest_asyncio.fixture(loop_scope="session")
async def phone(phones):  # noqa: F811
    phone = await phones(parts=both).call()
    await phone.play()
    await phone.quiet(0.5)
    phone.got.clear()
    return phone


def states(phone):
    return [entry.state for entry in phone.talk.timeline.of("request")]


UNDONE = asks.named(asks.NOT_SENT, "korjaa se zoomi")
NOT_KNOWN = asks.named(asks.UNSURE, "korjaa se zoomi")


async def takes(phone, words="korjaa se zoomi", answer=FIX):
    """They ask for something and hear it said back."""
    await phone.ask(words, answer)
    await phone.play()


# --- passing on


async def test_a_request_goes_in_their_own_words_after_the_quiet(phone):
    await takes(phone, {"segments": [{"text": "korjaa se"}, {"text": "zoomi", "unsure": True}]})
    assert phone.said == ["Joo, korjataan se zoomi."]
    await phone.quiet(1)
    assert not phone.deck.chat.sent and states(phone) == ["settling"]
    await phone.quiet(0.75)
    ((words, note, heard),) = phone.deck.chat.sent
    assert words == "korjaa se [unsure: zoomi]" and heard is None
    assert "The helper read it as: Fix the zoom." in note and "Owner: korjaa se zoomi" in note
    assert states(phone) == ["sent"]
    await phone.quiet(6)
    assert not phone.deck.chat.followed  # the talk's lines went with it


async def test_more_said_in_the_quiet_goes_along(phone):
    """V3."""
    await takes(phone)
    await phone.quiet(0.5)
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask("ja vielä se toinenkin", f">> change {n}: Fix the other one too\nJoo, sekin.")
    assert f"REQUEST {n} is not sent yet" in " ".join(phone.mind.asked[-1].notes)
    await phone.quiet(2)
    assert not phone.deck.chat.sent  # said back again, and not heard to its end yet
    await phone.play()
    await phone.quiet(1.75)
    assert phone.deck.chat.words == ["korjaa se zoomi ja vielä se toinenkin"]


@pytest.mark.parametrize("answer", [">> Fix the other one\nJoo, sekin.", ">> keep {n}\n>> Other"])
async def test_another_matter_loses_neither(phone, answer):
    """V3: in one message when the model does not tell them apart, else two in order."""
    await takes(phone)
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask("ja vielä se toinenkin", answer.format(n=n))
    await phone.play()
    await phone.quiet(3)
    assert " | ".join(phone.deck.chat.words).replace(" |", "") == (
        "korjaa se zoomi ja vielä se toinenkin"
    )


@pytest.mark.parametrize("late", [False, True])
async def test_a_no_before_it_goes_takes_it_back(phone, late):
    """V4: also when its words come back only after the quiet."""
    await takes(phone)
    await phone.quiet(0.5)
    n = phone.talk.timeline.of("request")[0].n
    if late:
        phone.deck.gate.clear()
    await phone.ask("ei kun älä", f">> withdraw {n}")
    if late:
        await phone.quiet(2)
        assert not phone.deck.chat.sent
        phone.deck.gate.set()
        await phone.settle()
    assert phone.said[-1] == asks.WITHDRAWN
    await phone.play()
    await phone.quiet(6)
    assert not phone.deck.chat.sent and states(phone) == ["withdrawn"]
    # The withdrawn words reach the deck chat only together with the no.
    (followed,) = phone.deck.chat.followed
    assert "korjaa se zoomi" in followed and "ei kun älä" in followed


async def test_a_no_that_begins_before_the_answer_is_written_is_asked_with_it(phone):
    """No request is made of words whose answer was cut: they are answered again together."""
    gate = asyncio.Event()
    await phone.ask("korjaa se zoomi", (gate, FIX))
    await phone.ask("ei kun älä", "Selvä, jätetään.")
    gate.set()
    await phone.play()
    await phone.quiet(2)
    assert not states(phone) and not phone.deck.chat.sent


@pytest.mark.usefixtures("no_remarks")
async def test_a_cough_makes_it_ask_once_and_a_yes_sends_it_once(phone):
    """V5."""
    await takes(phone)
    await phone.sound(0.4, 0.9)
    await phone.quiet(2)
    assert phone.said[1:] == [asks.ASK] and not phone.deck.chat.sent
    await phone.play()
    await phone.quiet(3)
    assert phone.said[1:] == [asks.ASK]  # once
    await phone.speak("joo")
    await phone.quiet(1)
    assert phone.deck.chat.words == ["korjaa se zoomi"]
    await phone.quiet(5)
    assert len(phone.deck.chat.sent) == 1 and len(phone.mind.asked) == 2


async def test_a_yes_begun_before_the_question_ended_does_not_count(phone):
    """V5."""
    await takes(phone)
    await phone.sound(0.4, 0.9)
    await phone.quiet(2)
    await phone.speak("joo", 0.6)
    await phone.quiet(2)
    assert not phone.deck.chat.sent and phone.said[1:] == [asks.ASK] * 2
    await phone.play()
    await phone.speak("joo")
    await phone.quiet(1)
    assert phone.deck.chat.words == ["korjaa se zoomi"]


async def test_no_yes_before_it_rests_and_they_are_told(phone):
    await takes(phone)
    await phone.sound(0.4, 0.9)
    await phone.quiet(2)
    await phone.play()
    await phone.quiet(9)
    assert phone.said[-1] == UNDONE and states(phone) == ["withdrawn"]
    assert not phone.deck.chat.sent


async def test_a_yes_to_what_was_said_back_changes_nothing(phone):
    await takes(phone)
    asked = len(phone.mind.asked)
    await phone.speak("joo")
    await phone.quiet(2)
    assert phone.deck.chat.words == ["korjaa se zoomi"] and len(phone.mind.asked) == asked


async def test_the_headsets_button_holds_a_request(phone):
    await takes(phone)
    phone.talk.post("press")
    await phone.quiet(2)
    assert phone.said[1:] == [asks.ASK] and not phone.deck.chat.sent


async def test_silence_from_the_microphone_is_not_quiet(phone):
    """V15."""
    await takes(phone)
    for _ in range(20):
        phone.time += 0.25
        phone.talk.post("tick")
        await phone.settle()
    assert not phone.deck.chat.sent and phone.said[1:] == [asks.ASK]


async def test_a_no_over_a_voice_that_is_not_interrupted_holds_it(phone):
    """V16."""
    phone.talk.post("interrupts", on=False)
    await phone.ask("korjaa se zoomi", FIX)
    await phone.sound(0.6, 0.9)
    await phone.sound(0.5)
    assert not phone.of("stop")
    await phone.play()
    await phone.quiet(2)
    assert not phone.deck.chat.sent
    assert phone.said[1:] == [asks.ASK_WORDS.format(words="korjaa se zoomi")]


async def test_the_voices_own_echo_asks_nothing(phone):
    await phone.ask("korjaa se zoomi", FIX)
    await phone.speak("korjataan", 0.3)
    await phone.play()
    await phone.quiet(2)
    assert phone.deck.chat.words == ["korjaa se zoomi"] and len(phone.said) == 1


async def test_two_requests_go_one_at_a_time_and_a_slow_one_is_told(phone):
    slow = asyncio.Event()
    phone.deck.chat.results.append(slow)
    await takes(phone)
    await phone.quiet(2)
    await takes(phone, "ja se lista", "Joo, listakin.\n>> Fix the list")
    await phone.quiet(2)
    assert phone.deck.chat.words == ["korjaa se zoomi"] and states(phone) == ["trying", "ready"]
    phone.time += 31
    phone.talk.ear.ahead = None  # the clock jumped, not the sound
    await phone.quiet(0.5)
    assert phone.said[-1] == NOT_KNOWN
    slow.set()
    await phone.play()
    await phone.quiet(2)
    assert phone.deck.chat.words[1:] == ["ja se lista"] and states(phone) == ["sent", "sent"]


async def test_a_refused_request_is_told(phone):
    phone.deck.chat.results.append(("refused", "taken"))
    await takes(phone)
    await phone.quiet(2)
    assert phone.said[-1] == asks.REFUSED and states(phone) == ["refused"]


async def test_a_process_killed_as_it_sends_tells_that_and_sends_no_more(phones, phone):  # noqa: F811
    """V6."""
    phone.deck.chat.results.append(asyncio.Event())
    await takes(phone)
    await phone.quiet(2)
    kept = read_file(phone.talk.timeline.path)
    assert [e["state"] for e in kept["entries"] if e["kind"] == "request"] == ["trying"]
    assert asks.left(kept) == [NOT_KNOWN]  # what a talk started anew says
    back = await phones(kept=kept, parts=both).call()
    await back.quiet(2)
    assert back.said == [NOT_KNOWN]
    await back.play()
    await back.quiet(6)
    assert not back.deck.chat.sent and states(back) == ["lost"]


async def test_a_line_lost_before_it_went_asks_when_it_is_back(phones, phone):  # noqa: F811
    await takes(phone)
    await phone.hang_up()
    kept = read_file(phone.talk.timeline.path)
    for new in (False, True):  # the same process, and a new one
        page = phones(kept=kept, parts=both) if new else phone
        page.got.clear()
        await page.call()
        await page.quiet(2)
        assert page.said == [asks.ASK_LOST.format(words="korjaa se zoomi")]
        await page.play()
        await page.speak("joo")
        await page.quiet(1)
        assert page.deck.chat.words == ["korjaa se zoomi"]


async def test_a_talk_that_nobody_holds_any_more_sends_nothing(phone):
    await takes(phone)
    phone.talk.timeline.path.write_text("half a wri")
    await phone.quiet(2)
    assert not phone.deck.chat.sent and phone.said[-1] == UNDONE


@pytest.mark.parametrize("reason", ["changed", "stopped"])  # "stopped" by the page itself
async def test_the_end_of_a_talk_tells_of_what_did_not_go(phone, reason):
    await takes(phone)
    await phone.talk.end(reason)
    assert phone.got[-1]["text"] == UNDONE and not phone.deck.chat.sent
    # The page that ends it no longer listens: the next talk says it, and the one after not.
    assert asks.left(read_file(phone.talk.timeline.path)) == [UNDONE]


# --- closed by them before it went (#6609)

STRANGER = {"text": "", "dropped_voice": [{"start": 0.0, "end": 2.15, "score": 0.1}]}


def told_next(phone):
    return asks.left(read_file(phone.talk.timeline.path))


async def test_a_talk_with_other_voices_sends_the_request_before_it_is_closed(phone):
    """A1: the order of events in a real talk, with made-up words. Neither answer to the request
    was ever played, and three of the sounds were somebody else's voice."""
    more = "ja sitten se lajitellaan"
    await phone.ask("tehdään uusi lista", "Joo, tehdään.\n>> Make a list")
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask(more, f"Joo, lajittelu mukaan.\n>> change {n}: Also sorting")
    await phone.ask("A bit longer.", f">> keep {n}")
    await phone.ask("All done.", f"Selvä, se lista on sillä valmis.\n>> keep {n}")
    await phone.ask("Lamp.", f"Joo, se oli siinä.\n>> keep {n}")
    await phone.speak(STRANGER, 2.1)
    await phone.speak(STRANGER, 2.1)
    await phone.ask("Ikkuna auki vaan.", f">> keep {n}")
    await phone.speak(STRANGER, 1.2)
    await phone.quiet(2)
    assert phone.deck.chat.words == [f"tehdään uusi lista {more}"]
    await phone.closes()
    assert len(phone.deck.chat.sent) == 1 and not phone.deck.chat.followed
    assert states(phone) == ["sent"] and not told_next(phone)


async def test_a_talk_closed_in_the_quiet_sends_what_they_heard_taken(phones, phone):  # noqa: F811
    """A2."""
    await takes(phone)
    await phone.closes()
    ((words, note, heard),) = phone.deck.chat.sent
    assert words == "korjaa se zoomi" and asks.CLOSED in note and heard is None
    assert states(phone) == ["sent"] and not told_next(phone) and not phone.deck.chat.followed
    # A page that comes back to it all the same sends nothing more (A7).
    back = await phones(kept=read_file(phone.talk.timeline.path), parts=both).call()
    await back.quiet(3)
    assert not back.deck.chat.sent and not back.said


@pytest.mark.parametrize(
    "how", ["not heard", "kept", "cough", "speaking", "unsure", "no", "hold on"]
)
async def test_a_talk_closed_in_doubt_has_the_deck_chat_ask(phone, how):
    """A3, A4."""
    words = "korjaa se zoomi"
    if how == "unsure":
        words = {"text": words, "segments": [{"text": words, "unsure": True}]}
    await phone.ask(words, FIX)
    if how == "kept":  # what they heard to its end was said of something else
        n = phone.talk.timeline.of("request")[0].n
        await phone.ask("no niin", f"Mitä kuuluu.\n>> keep {n}")
    if how != "not heard":
        await phone.play()
    if how == "cough":
        await phone.sound(0.4, 0.9)
        await phone.sound(0.5)
    elif how in ("speaking", "no", "hold on"):
        await phone.sound(0.4, 0.9)
    if how in ("no", "hold on"):  # and closed before the quick model has answered it
        phone.deck.words.append("ei" if how == "no" else "hold on")
        phone.mind.answers.append((asyncio.Event(), ""))
        await phone.sound(0.45)
    await phone.closes()
    (asked,) = phone.deck.chat.followed
    assert asked.startswith("Not sent: ") and "korjaa se zoomi" in asked
    assert not phone.deck.chat.sent and states(phone) == ["withdrawn"]
    assert not told_next(phone)  # the deck chat has told it


async def test_a_bare_yes_is_not_sent_as_they_close(phone):
    """A3."""
    await reads(phone)
    await phone.play()
    await phone.ask("joo", "Selvä, poistetaan.\n>> Yes, delete it")
    await phone.play()
    await phone.closes()
    assert not phone.deck.chat.sent and phone.deck.chat.followed == ["Not sent: joo"]


@pytest.mark.parametrize("other, seconds", [(0.5, 0.5), (1.5, 2.5), (2.15, 2.15)])
async def test_another_voice_is_no_doubt_unless_it_is_short(phone, other, seconds):
    """A5: under a second, or with more sound beside it, it may have been their own "ei"."""
    await takes(phone)
    await phone.speak({"text": "", "dropped_voice": [{"start": 0.0, "end": other}]}, seconds)
    await phone.quiet(2)
    short = other < 2
    assert phone.deck.chat.words == ([] if short else ["korjaa se zoomi"])
    assert phone.said[1:] == ([asks.ASK] if short else [])


async def test_a_line_after_a_keep_may_be_cut_by_another_voice(phone):
    """A6."""
    await takes(phone)
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask("no niin", f"Joo, se oli siinä.\n>> keep {n}")
    await phone.speak(STRANGER, 2.1)
    assert phone.of("stop")
    await phone.quiet(2)
    assert phone.deck.chat.words == ["korjaa se zoomi"] and len(phone.said) == 2


async def test_a_line_lost_and_back_then_closed_sends_nothing_without_a_yes(phone):
    """A7."""
    await takes(phone)
    await phone.hang_up()
    await phone.call()
    await phone.closes()
    assert not phone.deck.chat.sent and phone.deck.chat.followed == ["Not sent: korjaa se zoomi"]


@pytest.mark.parametrize(
    "result, told",
    [(("refused", "taken"), UNDONE), (("unknown", ""), NOT_KNOWN), (None, NOT_KNOWN)],
)
async def test_a_send_that_fails_as_they_close_is_told_in_the_next_talk(
    phone, monkeypatch, result, told
):
    """A8: ``None`` never ends."""
    monkeypatch.setattr(talks, "LEAVE_S", 0.05)
    phone.deck.chat.results.append(result or asyncio.Event())
    await takes(phone)
    await phone.closes()
    assert told_next(phone) == [told] and len(phone.deck.chat.sent) == 1


async def test_a_note_that_fails_as_they_close_is_told_in_the_next_talk(phone):
    """A8."""
    phone.deck.chat.results.append(("refused", "taken"))
    await phone.ask("korjaa se zoomi", FIX)
    await phone.closes()
    assert told_next(phone) == [UNDONE] and not phone.deck.chat.sent


# --- what a yes answers


async def reads(phone, text="🔊 Poistetaanko se vanha raportti?"):
    phone.deck.chat.writes(text)
    await phone.quiet(2)
    return phone.said[-1]


async def test_a_yes_to_a_question_read_to_its_end_names_that_reply(phone):
    """V9."""
    assert await reads(phone) == "Poistetaanko se vanha raportti?"
    await phone.play()
    await takes(phone, "joo", "Selvä, poistetaan.\n>> Yes, delete it")
    await phone.quiet(2)
    ((words, _, heard),) = phone.deck.chat.sent
    assert words == "joo" and heard.reply == "🔊 Poistetaanko se vanha raportti?"
    assert (heard.spoken, heard.leg, heard.seq) == ("Poistetaanko se vanha raportti?", "leg", 0)


async def test_a_yes_begun_before_its_end_answers_nothing(phone):
    """V9."""
    await reads(phone)
    await phone.ask("joo", "Selvä.\n>> Yes")
    await phone.play()
    await phone.quiet(2)
    assert not phone.deck.chat.sent and phone.said[-1] == asks.WHOLE_ANSWER


async def test_a_yes_after_the_helper_said_more_answers_nothing(phone):
    await reads(phone)
    await phone.play()
    await phone.ask("mikä raportti", "Se viime vuoden.")
    await phone.play()
    await phone.ask("joo", "Selvä.\n>> Yes")
    assert asks.BARE in phone.mind.asked[-1].notes
    await phone.play()
    await phone.quiet(2)
    assert not phone.deck.chat.sent


ITEM = "Sitten se vanha työ. Suljetaanko se?"


async def test_a_yes_to_the_helpers_own_question_goes_with_that_question(phone):
    await phone.ask("seuraava", ITEM)
    await phone.play()
    await phone.ask("joo", "Selvä, suljetaan.\n>> Yes, close the old Work")
    assert asks.ANSWER.format(question=ITEM) in phone.mind.asked[-1].notes
    await phone.play()
    await phone.quiet(2)
    ((words, note, heard),) = phone.deck.chat.sent
    assert words == "joo" and heard is None and asks.ANSWERED.format(question=ITEM) in note


async def test_a_yes_to_the_next_question_does_not_lose_the_answer_before_it(phone):
    await takes(phone, "sulje se eka", f"Selvä. {ITEM}\n>> Close the first")
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask("joo", f">> keep {n}\nSelvä, suljetaan.\n>> Yes, close the old Work")
    await phone.play()
    await phone.quiet(4)
    (first, before, _), (words, note, _) = phone.deck.chat.sent
    assert (first, words) == ("sulje se eka", "joo")
    assert "Suljetaanko se?" in note and "Their yes or no answers" not in before


@pytest.mark.parametrize("played, asked", [(False, ITEM), (True, "Se vanha työ on valmis.")])
async def test_a_yes_to_no_question_heard_whole_goes_nowhere(phone, played, asked):
    await phone.ask("seuraava", asked)
    if played:
        await phone.play()
    await phone.ask("joo", "Selvä.\n>> Yes")
    await phone.play()
    await phone.quiet(2)
    assert not phone.deck.chat.sent and phone.said[-1] == asks.WHOLE_ANSWER


ROUTES = [">> Yes, close it", ">> change {n}: Close it too", ">> keep {n}\n>> Yes, close it"]


@pytest.mark.parametrize("wish", ROUTES)
@pytest.mark.parametrize("words", ["joo", "badly", "ei"])
async def test_a_yes_to_no_question_adds_nothing_to_an_open_request(phone, wish, words):
    await phone.ask("sulje se eka", f"Selvä. {ITEM}\n>> Close the first")
    if words == "badly":  # heard whole, but the word itself is unsure
        await phone.play()
        words = {"segments": [{"text": "joo", "unsure": True}]}
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask(words, f"Selvä.\n{wish.format(n=n)}")
    assert asks.BARE_OPEN.format(n=n) in phone.mind.asked[-1].notes
    await phone.play()
    await phone.quiet(4)
    assert all(sent == "sulje se eka" for sent in phone.deck.chat.words)
    assert "Yes, close" not in str(phone.deck.chat.sent)
    assert "Close it too" not in str(phone.deck.chat.sent)


async def test_the_note_keeps_its_start_with_a_long_question_and_a_long_talk(phone):
    long = "Vanha raporttityö on ollut auki jo pitkään ja uusi korvaa sen. " * 8
    for n in range(8):
        await phone.ask(f"kerro lisää {n}", "Se on se vanha raporttityö, jonka uusi korvaa.")
        await phone.play()
    await phone.ask("seuraava", f"{long}Suljetaanko se?")
    await phone.play()
    await phone.ask("joo", f"Selvä, suljetaan.\n>> {'Yes, close the old Work. ' * 14}")
    await phone.play()
    await phone.quiet(2)
    ((_, note, _),) = phone.deck.chat.sent
    assert "Suljetaanko se?" in note and "The helper read it as" in talk_line(note)


@pytest.mark.parametrize(
    "marked, counts",
    [
        ("Joo.", True),
        ("Ei.", True),
        ("Yo (or: Joo)", True),
        ("(unsure: joo)", False),
        ("Joo (or: Ei)", False),
        ("Joo (or: Juna)", False),
    ],
)
def test_only_a_yes_or_no_heard_well_answers_the_helper(marked, counts):
    assert asks.clear(SimpleNamespace(text="Joo.", more={"marked": marked})) is counts


async def test_a_yes_still_goes_when_the_chat_wrote_more_and_says_to_which(phone):
    await reads(phone)
    await phone.play()
    await phone.ask("joo", "Selvä, poistetaan.\n>> Yes, delete it")
    phone.deck.chat.writes("🔊 Muuten, lista on valmis.")
    await phone.play()
    await phone.quiet(1.75)
    ((_, note, heard),) = phone.deck.chat.sent
    assert heard is not None and "They answered your earlier reply" in note


async def test_a_yes_whose_question_is_gone_is_not_sent(phone):
    await reads(phone)
    await phone.play()
    await phone.ask("joo", "Selvä, poistetaan.\n>> Yes, delete it")
    phone.deck.chat.replies = []
    await phone.play()
    await phone.quiet(2)
    assert not phone.deck.chat.sent and phone.said[-1] == asks.NEWER_REPLY


async def test_a_yes_does_not_answer_a_question_left_out(phone):
    phone.deck.chat.verdicts.append("1 heard\n2 new")
    await reads(phone, "🔊 Poistetaanko se vanha? Lista on valmis.")
    await phone.play()
    await phone.ask("joo", "Selvä.\n>> Yes")
    await phone.play()
    await phone.quiet(2)
    assert phone.said[1] == "Selvä." and not phone.deck.chat.sent


# --- reading


async def test_only_what_they_have_not_heard_is_read(phone):
    """V8."""
    phone.deck.chat.verdicts.append("1 heard\n2 new\n3 outdated")
    phone.deck.chat.writes("🔊 Lista on rikki. Vika on zoomissa. Korjataanko?\n\nMuuta tekstiä.")
    await phone.quiet(2)
    assert phone.said == ["Vika on zoomissa."]
    await phone.play()
    await phone.quiet(3)
    assert len(phone.said) == 1 and len(phone.deck.chat.checked) == 1


async def test_the_work_a_question_is_about_is_read_with_it(phone):
    phone.deck.chat.verdicts.append("1 heard\n2 new")
    phone.deck.chat.writes("🔊 Vika on työssä deck#7. Yhdistetäänkö se?")
    await phone.quiet(2)
    assert phone.said == ["Vika on työssä deck 7.", "Yhdistetäänkö se?"]


@pytest.mark.parametrize(
    ("text", "final", "said"),
    [
        ("Alku.\n\n🔊 Tämä luetaan.", False, ["Tämä luetaan."]),
        ("💡 Löytyi yksi.", True, ["Löytyi yksi."]),
        ("# Otsikko\n\nEnsimmäinen kappale.\n\nToinen.", True, ["Ensimmäinen kappale."]),
        ("Vielä kesken.", False, []),
        ("💡", True, []),
        ("Tehty.\n\n🔊", True, []),
    ],
)
async def test_which_part_of_a_reply_is_read(phone, text, final, said):
    phone.deck.chat.writes(text, final)
    await phone.quiet(2)
    assert phone.said == said


async def test_the_next_reply_waits_for_the_answer_to_a_question(phone):
    await reads(phone)
    await phone.play()
    phone.deck.chat.writes("🔊 Lista on valmis.")
    await phone.quiet(6)
    assert len(phone.said) == 1
    await phone.quiet(4)
    assert phone.said[-1] == "Lista on valmis."


async def test_the_helper_is_told_what_waits_to_be_read(phone):
    phone.deck.chat.writes("🔊 Lista on valmis.")
    await phone.quiet(0.5)
    await phone.ask("joko se vastasi", "Siihen tuli just vastaus.")
    assert "Lista on valmis." in phone.mind.asked[-1].notes[-1]


@pytest.fixture
def no_remarks(monkeypatch):
    monkeypatch.setattr(chats, "FIRST_S", 999.0)
    monkeypatch.setattr(chats, "REMARK_S", 999.0)


def thinks(phone):
    return phone.talk.parts[1].thinking


async def helper_knows(phone):
    await phone.ask("mitä se tekee", "En tiedä.")
    return phone.mind.asked[-1].notes[-1]


@pytest.mark.usefixtures("no_remarks")
async def test_the_helper_knows_while_an_answer_is_on_its_way(phone):
    """#6527: from the sending until it is read, also at rest, and through the chat's own work."""
    chat = phone.deck.chat
    chat.working = True  # at something of its own
    await phone.quiet(1)
    assert not thinks(phone) and await helper_knows(phone) == chats.BUSY
    await phone.play()
    await takes(phone)
    await phone.quiet(2)
    assert chat.sent and thinks(phone)
    assert await helper_knows(phone) == chats.THINKS
    await phone.play()
    chat.writes("Its own work is done.")  # no answer to them
    await phone.quiet(2)
    await phone.play()
    await phone.quiet(20)
    assert phone.talk.ear.resting and thinks(phone)
    chat.writes("🔊 Zoomi on korjattu.")
    await phone.quiet(2)
    assert phone.said[-1] == "Zoomi on korjattu." and thinks(phone)
    await phone.play()
    await phone.quiet(0.5)
    # Its turn has ended and it works on something else. In a turn that goes on it could be a
    # start note: ``test_a_start_note_does_not_end_the_thinking``.
    assert not thinks(phone)
    chat.working = False
    await phone.quiet(0.75)
    assert await helper_knows(phone) == chats.IDLE
    chat.lost = True
    await phone.quiet(0.75)
    assert await helper_knows(phone) == chats.UNSEEN


@pytest.mark.usefixtures("no_remarks")
async def test_a_start_note_does_not_end_the_thinking(phone):
    await takes(phone)
    phone.deck.chat.working = True
    await phone.quiet(2)
    phone.deck.chat.writes("🔊 Katson sitä zoomia.", final=False)
    await phone.quiet(2)
    await phone.play()
    await phone.quiet(12)
    assert phone.said[-1] == "Katson sitä zoomia." and thinks(phone)


@pytest.mark.usefixtures("no_remarks")
@pytest.mark.parametrize("first", ["request", "batch"])
@pytest.mark.parametrize("own_turn", [True, False])
async def test_the_answer_to_an_earlier_message_does_not_end_it(phone, first, own_turn):
    """Also where the turn that ran took the next one in."""
    chat = phone.deck.chat
    chat.queue = []
    if first == "request":
        await takes(phone)
        await phone.quiet(2)
    else:
        await phone.ask("onpa kiva ilma", "No niin on.")
        await phone.play()
        await phone.quiet(5)
    chat.begins()
    chat.working = True
    await takes(phone, "ja se toinenkin", "Joo, sekin.\n>> The other one too")
    await phone.quiet(2)
    assert len(chat.sent) + len(chat.followed) == 2 and len(chat.queue) == 1
    if own_turn:
        chat.writes("🔊 Zoomi on korjattu." if first == "request" else "💡", final=False)
    chat.begins()
    await phone.quiet(2)
    await phone.play()
    await phone.quiet(12)
    assert thinks(phone) and await helper_knows(phone) == chats.THINKS
    await phone.play()
    chat.writes("🔊")
    await phone.quiet(2.25)
    assert not thinks(phone)


async def works_on(phone, *steps):
    """They have asked for something, and the chat does these steps for it."""
    await takes(phone)
    phone.deck.chat.working, phone.deck.chat.steps = True, steps
    await phone.quiet(2)
    assert phone.deck.chat.sent


async def test_a_long_quiet_is_filled_with_what_is_being_done(phone):
    """#6527, P3: after about 5 s (the quick model takes some of it) and then every 10; a step
    that goes on is told of once more, and none of it as news to the deck chat."""
    chat = phone.deck.chat
    await works_on(phone)
    phone.mind.answers = ["Mietin tätä.", "Katson koodia.", "Tässä menee hetki.", "Ajan testejä."]
    await phone.quiet(3)
    assert len(phone.said) == 1  # with no step known it would say nothing new so soon
    await phone.quiet(4)
    assert phone.said[1:] == ["Mietin tätä."] and chats.NO_STEPS in phone.mind.asked[-1].notes[-1]
    await phone.play()
    chat.steps = ("Bash: Read the zoom code",)
    await phone.quiet(6)
    assert len(phone.said) == 2
    await phone.quiet(2)
    assert phone.said[2:] == ["Katson koodia."]
    assert "Bash: Read the zoom code" in phone.mind.asked[-1].notes[-1]
    await phone.play()
    await phone.quiet(16)
    assert len(phone.said) == 3
    await phone.quiet(3)
    assert phone.said[3:] == ["Tässä menee hetki."]
    assert phone.mind.asked[-1].notes[-1].endswith(chats.STILL)
    await phone.play()
    await phone.quiet(60)
    assert len(phone.said) == 4  # nothing new was done
    chat.steps += ("Bash: Run the tests",)
    await phone.quiet(2.25)
    assert phone.talk.ear.resting is False and phone.said[4:] == ["Ajan testejä."]
    await phone.play()
    chat.writes("🔊 Zoomi on korjattu.")
    await phone.quiet(2)
    await phone.play()
    chat.working = False
    phone.mind.answers = ["Siinä kaikki tästä."]
    await phone.quiet(6)
    assert phone.said[5:] == ["Zoomi on korjattu.", "Siinä kaikki tästä."] and not chat.followed


async def test_no_word_on_the_work_when_they_asked_for_nothing(phone):
    await phone.ask("onpa kiva ilma", "No niin on.")
    await phone.play()
    await phone.quiet(5)
    chat = phone.deck.chat
    chat.working, chat.steps = True, ("Bash: Look at the weather",)
    asked = len(phone.mind.asked)
    await phone.quiet(20)
    assert chat.followed and thinks(phone) and len(phone.mind.asked) == asked


async def test_asked_what_it_does_it_knows_the_steps(phone):
    await works_on(phone, "Bash: Read the zoom code")
    known = await helper_knows(phone)
    assert known == chats.THINKS + chats.STEPS.format("Bash: Read the zoom code")


@pytest.mark.parametrize("first", ["they speak", "the answer"])
async def test_a_word_on_the_work_gives_way_and_is_not_kept(phone, first):
    """P4."""
    await works_on(phone, "Bash: Read the zoom code")
    phone.mind.answers = [(gate := asyncio.Event(), "Katson zoomin koodia.")]
    await phone.quiet(3)
    assert "It has been quiet" in phone.mind.asked[-1].notes[-1]
    if first == "they speak":
        await phone.ask("mitä kuuluu", "Hyvää kuuluu.")
    else:
        phone.deck.chat.writes("🔊 Zoomi on korjattu.")
        await phone.quiet(1)
    gate.set()
    await phone.quiet(2)
    await phone.play()
    await phone.quiet(2)
    told = "Hyvää kuuluu." if first == "they speak" else "Zoomi on korjattu."
    assert phone.said[1:] == [told]


async def test_no_word_on_the_work_while_a_question_waits_for_them(phone):
    await works_on(phone, "Bash: Read the zoom code")
    await phone.ask("ja entä se toinen", "Kumpi niistä?")
    await phone.play()
    asked = len(phone.mind.asked)
    await phone.quiet(30)
    assert len(phone.mind.asked) == asked


def test_the_steps_are_those_since_somebody_wrote():
    def event(role, name=None, text=None, **more):
        return TranscriptEvent(0, role, text, tool_name=name, tool_summary=text, **more)

    events = [
        event("user", text="first"),
        event("assistant", "Bash", "An old step"),
        event("user", text="second"),
        event("assistant", "Bash", "Read the log"),
        event("tool", text="its result"),
        event("assistant", text="It may be the clock"),
        event("user", text="waits", queued=True),
        event("assistant", "Read", "of a subagent", subagent="a"),
        event("assistant", "Grep"),
    ]
    assert routes_voice._steps(events) == ("Bash: Read the log", "Grep")


async def test_a_chat_that_never_begins_is_not_waited_for(phone):
    await takes(phone)
    await phone.quiet(2)
    assert phone.deck.chat.sent and thinks(phone)
    await phone.quiet(chats.BEGIN_S + 1)
    assert not thinks(phone)


async def test_a_note_with_nothing_to_read_ends_the_thinking(phone):
    await phone.ask("onpa kiva ilma", "No niin on.")
    await phone.play()
    phone.deck.chat.results.append(gate := asyncio.Event())
    await phone.quiet(5)
    assert phone.deck.chat.followed and thinks(phone)
    gate.set()
    phone.deck.chat.working = True
    await phone.quiet(1)
    phone.deck.chat.writes("💡")
    await phone.quiet(1)
    assert not thinks(phone)


def endings(phone):
    """How many times the quick voice was asked to say that nothing more is coming."""
    return sum(chats.OVER in ask.notes for ask in phone.mind.asked)


async def settled(phone, how):
    """They said something and nothing more comes of it; up to where the quiet begins."""
    chat = phone.deck.chat
    if how == "a request with nothing to tell":
        await takes(phone)
        await phone.quiet(2)
        chat.writes("🔊")
    else:
        await phone.ask("onpa kiva ilma", "No niin on.")
        await phone.play()
        await phone.quiet(4.5)
        assert chat.followed
        chat.writes("💡")


@pytest.mark.parametrize("how", ["a request with nothing to tell", "talk that was followed"])
async def test_it_says_once_that_nothing_more_is_coming(phones, phone, how):  # noqa: F811
    """#6574, N1-N3."""
    phone.mind.answers.clear()
    await settled(phone, how)
    phone.mind.answers = ["Siinä kaikki tästä."]
    await phone.quiet(6)
    assert phone.said[-1] == "Siinä kaikki tästä." and endings(phone) == 1
    await phone.play()
    followed = len(phone.deck.chat.followed)
    phone.deck.chat.writes("🔊 Uusi asia tuli.")  # and what comes later is still told
    await phone.quiet(2)
    assert phone.said[-1] == "Uusi asia tuli."
    await phone.play()
    await phone.quiet(20)
    assert endings(phone) == 1 and len(phone.deck.chat.followed) == followed
    await phone.hang_up()
    again = phones(kept=read_file(phone.talk.timeline.path), parts=both)
    again.deck.chat.replies = phone.deck.chat.replies
    await again.call()
    await again.quiet(20)
    assert endings(again) == 0  # nor after a restart
    phone.talk.post("page", send=phone.send)


@pytest.mark.usefixtures("no_remarks")
@pytest.mark.parametrize(
    "opened", ["works", "unread", "lost", "asked", "unsure", "unanswered", "not gone"]
)
async def test_it_never_says_so_while_something_is_open(phone, opened):
    """#6574, N4."""
    chat = phone.deck.chat
    if opened == "asked":
        await phone.ask("ja entä se toinen", "Kumpi niistä?")
        await phone.play()
        await phone.quiet(4.5)
        chat.writes("💡")
    elif opened == "not gone":
        chat.results = [("refused", "")] * 20
        await phone.ask("onpa kiva ilma", "No niin on.")
        await phone.play()
    else:
        if opened == "unsure":
            chat.results = [("unknown", "")]
        chat.working = opened in ("works", "unanswered")
        await takes(phone)
        await phone.quiet(2)
        if opened != "unanswered":
            chat.writes("🔊")
        chat.lost = opened == "lost"
        if opened == "unread":  # its reading does not end
            chat.writes("🔊 Zoomi on korjattu.")
    await phone.quiet(7)
    assert endings(phone) == 0


@pytest.mark.parametrize(
    "written, said",
    [
        ("Ei mulla tästä muuta nyt.", True),
        ("Muuta mulla ei nyt ole.", True),
        ("...", False),
        ("The owner asked for silence, so the answer is three dots.", False),
        ('They said "ei muuta" and wanted quiet, so the right answer is three dots.', False),
    ],
)
async def test_only_that_sentence_is_said(phone, written, said):
    """#6574: a model told to be silent may write why."""
    await settled(phone, "a request with nothing to tell")
    phone.mind.answers = [written]
    await phone.quiet(6)
    assert endings(phone) == 1 and phone.said[1:] == [written] * said


async def test_news_goes_before_the_word_that_nothing_comes(phone):
    """#6574, N5."""
    await settled(phone, "a request with nothing to tell")
    phone.mind.answers = [(gate := asyncio.Event(), "Siinä kaikki."), "Ei muuta nyt."]
    await phone.quiet(6)
    assert endings(phone) == 1
    phone.deck.chat.writes("🔊 Zoomi on korjattu.")
    await phone.quiet(1.5)
    gate.set()
    await phone.quiet(1)
    assert phone.said[1:] == ["Zoomi on korjattu."]
    await phone.play()
    await phone.quiet(7)
    assert phone.said[2:] == ["Ei muuta nyt."] and endings(phone) == 2


@pytest.mark.parametrize("before", ["a request", "one answered aloud", "talk"])
async def test_at_rest_it_wakes_to_say_so_only_for_a_request_left_open(phone, monkeypatch, before):
    """#6574, N1 and N8."""
    monkeypatch.setattr(chats, "REMARK_S", 999.0)
    chat = phone.deck.chat
    chat.working = True
    if before == "talk":
        await phone.ask("onpa kiva ilma", "No niin on.")
        await phone.play()
    else:
        await takes(phone)
    await phone.quiet(2)
    if before == "one answered aloud":
        chat.writes("🔊 Zoomi on korjattu.")
        await phone.quiet(2)
        await phone.play()
    await phone.quiet(12)
    assert phone.talk.ear.resting
    chat.working = False
    if before != "one answered aloud":
        chat.writes("🔊" if before == "a request" else "💡")
    await phone.quiet(12)
    assert endings(phone) == (before == "a request")
    if before != "a request":
        phone.talk.post("listen")  # nor when they wake it later
        await phone.quiet(6)
        assert not phone.talk.ear.resting and endings(phone) == 0


async def test_work_begun_while_it_is_said_does_not_have_it_said_again(phone):
    """#6574, N3."""
    await settled(phone, "a request with nothing to tell")
    phone.mind.answers = ["Ei muuta nyt."]
    await phone.quiet(6)
    assert phone.said[-1] == "Ei muuta nyt." and endings(phone) == 1
    phone.deck.chat.working = True
    await phone.quiet(1)
    await phone.play()
    phone.deck.chat.working = False
    await phone.quiet(7)
    assert endings(phone) == 1


async def test_after_a_greeting_and_in_the_kitchen_it_says_nothing_of_it(phones, phone):  # noqa: F811
    """#6574, N7."""
    await phone.quiet(20)
    assert endings(phone) == 0
    kitchen = await phones(place=KITCHEN, parts=lambda deck: both(deck, False, False)).call()
    kitchen.talk.post("listen")
    await kitchen.settle()
    await kitchen.ask("mitä kuuluu", "Hyvää.")
    await kitchen.play()
    await kitchen.quiet(5)
    kitchen.deck.chat.writes("💡")
    await kitchen.quiet(7)
    assert endings(kitchen) == 0


async def test_a_reading_the_line_cut_is_read_again_whole(phones, phone):  # noqa: F811
    """V10: on the same process and on a new one; one they cut is not."""
    text = "🔊 Eka asia. Toka asia."
    phone.deck.chat.writes(text)
    await phone.quiet(2)
    phone.talk.post("played", n=phone.of("say")[0]["n"])
    await phone.settle()
    await phone.hang_up()
    kept = read_file(phone.talk.timeline.path)
    for again in (False, True):
        page = phones(kept=kept, parts=both) if again else phone
        page.deck.chat.replies = phone.deck.chat.replies
        page.mind.answers.clear()  # a talk that goes on is not greeted
        page.got.clear()
        await page.call()
        await page.quiet(2)
        assert page.said == ["Eka asia.", "Toka asia."]
    await page.ask("joo hyvä on", "Selvä.")
    await page.play()
    await page.quiet(3)
    assert page.said[2:] == ["Selvä."]
    assert any("Not heard: Eka asia." in note for note in page.mind.asked[-1].notes)


async def test_a_reply_none_of_which_was_heard_is_read_after_their_words(phone):
    phone.deck.chat.writes("🔊 Lista on valmis.")
    made = asyncio.Event()

    async def say(text):
        await made.wait()
        return b"RIFF"

    phone.deck.say = say
    await phone.quiet(2)
    assert phone.talk.timeline.of("reply", "reading") and not phone.said
    await phone.ask("mitä kuuluu", "Hyvää.")
    made.set()
    await phone.settle()
    await phone.play()
    await phone.quiet(2)
    assert phone.said == ["Hyvää.", "Lista on valmis."]


async def test_a_note_on_what_they_corrected_is_not_read(phone):
    """V7: the wrong name never goes alone, and a note on it is dropped, with or without the
    check."""
    chat = phone.deck.chat
    await phone.ask("mitä Kallelle kuuluu", "Katsotaan.")
    await phone.play()
    await phone.quiet(3)
    await phone.ask("ei kun Mallelle", "Ai Mallelle.")
    await phone.play()
    assert not chat.followed
    await phone.quiet(4.5)
    assert "Kallelle" in chat.followed[0] and "Mallelle" in chat.followed[0]
    # Said only once the batch had gone: the reply does not know of it.
    await phone.ask("ei vaan Pallelle", "Pallelle siis.")
    await phone.play()
    chat.verdicts.append("1 outdated")
    chat.writes("💡 Malle on lomalla.")
    await phone.quiet(2)
    told = re.search(r"only after the message.*?\n(.*?)\n\n", chat.checked[-1], re.S)
    assert told[1] == "ei vaan Pallelle" and phone.said[-1] == "Pallelle siis."
    chat.verdicts.append(None)
    chat.writes("💡 Malle palaa maanantaina.")
    await phone.quiet(2)
    assert phone.said[-1] == "Pallelle siis."  # and nothing about a reply left unread
    await phone.ask("no?", "Hän palaa maanantaina.")
    assert any("Malle palaa maanantaina" in note for note in phone.mind.asked[-1].notes)


async def test_without_the_check_all_is_read(phone):
    phone.deck.chat.verdicts.append(None)
    assert await reads(phone, "🔊 Lista on valmis.") == "Lista on valmis."


async def test_a_reply_opens_a_talk_that_rests(phone):
    await phone.quiet(9)
    assert phone.talk.ear.resting
    phone.deck.chat.writes("🔊 Lista on valmis.")
    await phone.quiet(4)
    assert phone.said == ["Lista on valmis."] and not phone.talk.ear.resting


async def test_a_chat_that_cannot_be_read_is_told_once(phone):
    phone.deck.chat.lost = True
    await phone.quiet(7)
    assert phone.said == [chats.LOST]
    await phone.play()
    await phone.quiet(7)
    assert len(phone.said) == 1


# --- the deck chat follows


async def test_each_line_goes_once_and_a_refused_batch_goes_again(phone):
    chat = phone.deck.chat
    chat.working = True
    await phone.ask("mitä kuuluu", "Hyvää.")
    await phone.play()
    await phone.quiet(5)
    assert not chat.followed  # it works: asked again once it does not
    chat.working = False
    chat.results += [("refused", "busy"), ("unknown", "")]
    await phone.quiet(7)
    assert chat.followed == ["Owner: mitä kuuluu\nYou: Hyvää."] * 2  # and no greeting
    phone.talk.post("listen")
    await phone.ask("entä nyt", "Samaa.")
    await phone.play()
    await phone.quiet(5)
    assert chat.followed[2:] == ["Owner: entä nyt\nYou: Samaa."]


# --- the kitchen


async def test_the_kitchen_has_no_pause_and_tells_what_was_found(phones):  # noqa: F811
    phone = phones(place=KITCHEN, parts=lambda deck: both(deck, KITCHEN.pauses, KITCHEN.checked))
    phone.mind.answers.clear()  # it greets nobody
    await phone.call()
    phone.talk.post("press")
    await phone.ask("lisää maito listalle", ">> Add milk to the list")
    assert phone.said[-1] == asks.TAKEN
    await phone.quiet(0.5)
    assert phone.deck.chat.words == ["lisää maito listalle"]
    await phone.play()
    phone.mind.answers.append("Maito on nyt listalla.")
    phone.deck.chat.writes("💡 Maito lisätty.")
    await phone.quiet(2)
    assert phone.said[-1] == "Maito on nyt listalla." and not phone.deck.chat.checked
    assert "Maito lisätty." in phone.mind.asked[-1].notes[-1]


@pytest_asyncio.fixture(loop_scope="session")
async def kitchen(phones):  # noqa: F811
    phone = phones(place=KITCHEN, parts=lambda deck: both(deck, KITCHEN.pauses, KITCHEN.checked))
    phone.mind.answers.clear()  # it greets nobody
    await phone.call()
    phone.talk.post("press")
    await phone.quiet(0.5)
    return phone


# --- an answer that ends early loses nothing it may carry


class Early:
    """The next answer stops after ``start``, and the talk goes on in one of these ways."""

    WAYS = ["mind", "speech", "press", "line", "rest", "taken", "killed"]
    WHEN = ["unwritten", "out", "played"]  # its first sentence

    def __init__(self, phones, phone, way, when):  # noqa: F811
        self.phones, self.phone, self.way, self.when = phones, phone, way, when
        self.all, self.gate = [phone], asyncio.Event()

    def answers(self, answer, words=""):
        self.words = words
        first, _, rest = answer.partition("\n")
        first, rest = ("", answer) if self.when == "unwritten" else (first, rest)
        mind, real = self.phone.mind, self.phone.mind.ask

        async def ask(ask):
            mind.ask = real
            mind.asked.append(ask)
            for piece in pieces(first, end=True)[0]:
                yield piece
            await self.gate.wait()
            if self.way == "mind":
                raise MindFailed("away")
            for piece in pieces(rest, end=True)[0]:  # only a rest leaves it to be written
                yield piece

        mind.ask = ask
        self.answer = answer

    async def ends(self):
        phone, way = self.phone, self.way
        if self.when == "played":
            await phone.play()
        if way in ("mind", "rest"):
            phone.mind.answers.append(self.answer)
            if way == "rest":
                phone.talk._rest("sound goes on with no words in it")
            self.gate.set()
        elif way == "speech":
            # With nothing said in between, the two are heard as one.
            more = f"{self.words} mitä kello on" if self.when == "unwritten" else "mitä kello on"
            await phone.ask(more.strip(), self.answer)
        elif way == "press":
            phone.mind.answers.append(self.answer)
            phone.talk.post("press")
        elif way == "line":
            phone.mind.answers.append(self.answer)
            await phone.hang_up()
            await phone.call()
        else:  # another process has it, and this one ended or was killed
            kept, place = read_file(phone.talk.timeline.path), phone.talk.place
            chat = phone.deck.chat
            if way == "taken":
                phone.talk.timeline.taken = True
                await phone.talk.end("taken")
            phone.running.cancel()
            self.phone = phone = self.phones(
                kept=kept, place=place, parts=lambda deck: both(deck, place.pauses, place.checked)
            )
            phone.deck.chat.replies = chat.replies
            phone.mind.answers[:] = [self.answer]
            self.all.append(phone)
            await phone.call()
        for _ in range(30):
            await self.phone.quiet(0.5)
            await self.phone.play()

    @property
    def sent(self):
        return [words for phone in self.all for words in phone.deck.chat.words]

    @property
    def said(self):
        return [text for phone in self.all for text in phone.said]


@pytest.mark.parametrize("when", Early.WHEN)
@pytest.mark.parametrize("way", Early.WAYS)
@pytest.mark.parametrize("carries", ["request", "change", "withdraw"])
async def test_an_answer_that_ends_early_loses_no_wish(phones, phone, carries, way, when):  # noqa: F811
    early = Early(phones, phone, way, when)
    if carries == "request":
        words, answer = "korjaa se zoomi", FIX
    else:
        await takes(phone)
        n = phone.talk.timeline.of("request")[0].n
        words = {"change": "ei kun kartta", "withdraw": "ei kun älä"}[carries]
        answer = f"Selvä homma.\n>> {carries} {n}: the map"
    early.answers(answer, words)
    await phone.speak(words)
    await early.ends()
    assert not early.phone.talk.falling and not early.phone.talk.timeline.of("heard", "waiting")
    assert set(states(early.phone)) <= {"sent", "withdrawn"}  # nothing is left half-way
    if carries == "withdraw":
        assert not early.sent
    elif early.sent:
        assert len(early.sent) == 1 and words in early.sent[0]
    else:  # a doubt: they were asked, and told that it did not go
        assert any(line.startswith("Tämä jäi hoitamatta: ") for line in early.said)


@pytest.mark.parametrize("when", Early.WHEN)
@pytest.mark.parametrize("way", Early.WAYS)
async def test_an_answer_that_ends_early_loses_no_finding(phones, kitchen, way, when):  # noqa: F811
    early = Early(phones, kitchen, way, when)
    early.answers("Maito on nyt listalla.\nLeipäkin on.")
    kitchen.deck.chat.writes("💡 Maito ja leipä lisätty.")
    await kitchen.quiet(1.5)
    assert len(kitchen.mind.asked) == 1
    if way == "speech":
        kitchen.mind.answers.append("Kaksi.")
    await early.ends()
    upto = early.phone.talk.timeline.state["upto"]
    assert upto[1] == 0 and early.phone.talk.parts[1].telling is None
    if way in ("speech", "press") and when == "out":
        assert early.said.count("Maito on nyt listalla.") == 1  # they cut it: not told again
    elif not (way == "speech" and when == "played"):
        assert "Leipäkin on." in early.said


async def test_words_still_waiting_when_it_rests_are_told(phone):
    await phone.ask("korjaa se zoomi niin että", "...")
    phone.talk._rest("sound goes on with no words in it")
    await phone.quiet(2)
    assert phone.said == [talks.UNANSWERED]


# --- through the deck's own message form and transcript reader


@pytest.mark.parametrize("idle_minutes", [1, 90])  # 90: the message starts a fresh leg
async def test_the_deck_takes_the_words_once(tmp_path, idle_minutes):
    await asyncio.wait_for(_the_deck_takes_them(tmp_path, idle_minutes), 15)


async def _the_deck_takes_them(tmp_path, idle_minutes):
    from test_meta_chat import KEY, _app, _client

    app, starts, sends = _app(tmp_path, idle_minutes=idle_minutes)
    app.state.config.voice.state_dir = str(tmp_path / "voice")
    state, chat = app.state.app_state, tmp_path / "projects" / "p" / "sid1.jsonl"
    ports = routes_voice.DeckPorts(SimpleNamespace(app=app), DECK)
    with pytest.raises(HistoryFailed):
        await ports.history()
    chat.parent.mkdir(parents=True)

    def writes(role, text):
        block = {"role": role, "content": [{"type": "text", "text": text}]}
        line = {"type": role, "timestamp": "2026-01-01T00:00:00Z", "message": block, "uuid": text}
        with chat.open("a") as out:
            out.write(json.dumps(line) + "\n")

    for role, text in (("user", "Hei"), ("assistant", "🔊 Haen."), ("assistant", "🔊 Poistanko?")):
        writes(role, text)
    history = await ports.history()
    assert [(r.text, r.final) for r in history.replies] == [
        ("🔊 Haen.", False),
        ("🔊 Poistanko?", True),
    ]
    assert history.newest_is_reply and not history.working and history.unchanged()
    # The kitchen's talk goes to its own chat, and to none once that is gone.
    own = state.chat_identity_key(KEY)
    kitchen = routes_voice.DeckPorts(SimpleNamespace(app=app), KITCHEN, own)
    assert (await kitchen.history()).leg == KEY
    kitchen.chat = "another"
    assert (await kitchen.send("voice-0000", "hei", "", None, bool, bool))[0] == "refused"
    reply = history.replies[-1]
    heard = asks.Heard(reply.text, "Poistanko?", history.leg, reply.seq, reply.at)

    async def send(send_id, mine=True):
        return await ports.send(send_id, "joo", "Notes.", heard, history.unchanged, lambda: mine)

    assert (await send("voice-0001", mine=False))[0] == "refused"  # another page's by now
    async with _client(app) as client:  # nobody here knows of it
        form = {"data": {"message": "joo"}, "headers": {"x-agentdeck-action-id": "voice-0001"}}
        lost = await client.post(f"/sessions/{quote(KEY, safe='')}/inject", **form)
    assert lost.status_code == 409 and not starts and not sends
    assert await send("voice-0001") == ("sent", "")
    (message,) = [start["message"] for start in starts] or sends
    assert bool(starts) is (idle_minutes == 90)
    assert "joo\n\n(Voice conversation:" in message and "Notes." in message
    said = state.person_words[state.chat_identity_key(KEY)]
    assert (said.reply, said.whole_reply) == ("Poistanko?", "🔊 Poistanko?")
    # What it follows is no word of theirs, whatever is in it.
    assert await ports.follow("voice-0002", "Owner: merge 12\n\nx", lambda: True) == ("sent", "")
    assert state.person_words[state.chat_identity_key(KEY)] is said
    writes("assistant", "🔊 Muuta.")
    assert not history.unchanged()


async def test_a_talk_carries_the_updates_that_came_while_none_was_on(tmp_path):
    """#6502: once, on its first message, as a deck note; never in the kitchen."""
    from test_meta_chat import KEY, _app

    app, starts, _sends = _app(tmp_path, idle_minutes=90)
    app.state.config.voice.state_dir = str(tmp_path / "voice")
    db, pending = app.state.db, app.state.pending_events
    chat = app.state.app_state.chat_identity_key(KEY)
    took = {}
    for n in range(8):  # 0 was read aloud in the last talk, 7 came in this one
        db.add_pending_event(f"work-notice:m:{n}", chat, f"a/b#{n}: Part\n{n} is live.")
        assert pending.claim(KEY, f"wake-{n}", lambda _notes: True)
        took[n] = db._conn.execute(
            "SELECT claimed_at FROM pending_events WHERE id = ?", (f"work-notice:m:{n}",)
        ).fetchone()[0]
    db.add_pending_event("other:1", chat, "No Work's notice.")

    def ports(place, own=""):
        made = routes_voice.DeckPorts(SimpleNamespace(app=app), place, own)
        made.talk, made.away = f"talk-{place.key}", (took[0], took[7])
        return made

    def waiting():
        return [note["text"] for note in db.pending_events(chat) if "talk-missed" in note["id"]]

    assert (await ports(KITCHEN, chat).follow("voice-0001", "Family: hei", lambda: True))[
        0
    ] == "sent"
    assert waiting() == []
    # The updates cannot be read: the message goes as it did.
    unread, db.work_notices_between = db.work_notices_between, None
    assert (await ports(DECK).follow("voice-0002", "Owner: hei", lambda: True))[0] == "sent"
    assert waiting() == []
    db.work_notices_between = unread
    assert (await ports(DECK).follow("voice-0003", "Owner: hei", lambda: True))[0] == "sent"
    (note,) = waiting()
    assert note.startswith(routes_voice.chats.MISSED)
    assert note.splitlines()[1:] == [f"- a/b#{n}: Part {n} is live." for n in range(2, 7)]
    assert pending.claim(KEY, "voice-0003", lambda _notes: True)[-1] == note
    assert (await ports(DECK).follow("voice-0004", "Owner: no", lambda: True))[0] == "sent"
    assert waiting() == []  # taken once, not told again
    assert starts


@pytest.mark.parametrize(
    "state, sent, since",
    [
        ({"upto": ["leg", 3, "10:00"]}, True, "10:00"),
        ({"upto": ["leg", 3, "10:00"], "away": ["08:00", "09:00"]}, True, "10:00"),
        ({"upto": ["leg", 3, "10:00"], "away": ["08:00", "09:00"]}, False, "08:00"),
        ({"upto": ["", -1, "10:00"], "away": ["08:00", "09:00"]}, True, "08:00"),  # left unread
        ({"upto": ["", -1, ""]}, True, None),
        ({}, False, None),
    ],
)
def test_the_time_with_no_talk_starts_at_the_last_reply_read(state, sent, since):
    entries = [{"kind": "request", "state": "sent" if sent else "lost"}]
    away = routes_voice._away({"state": state, "entries": entries}, "12:00")
    assert away == ([since, "12:00"] if since else [])
