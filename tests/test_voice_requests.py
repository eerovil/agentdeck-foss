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
from agentdeck.voice.mind import MindFailed, pieces, whole
from agentdeck.voice.parts import History, HistoryFailed, Reply
from agentdeck.voice.places import DECK, KITCHEN
from agentdeck.voice.requests import Requests
from agentdeck.voice.talk import Facts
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
        self.finnish = []  # how the English ones go in Finnish, in turn
        self.put = []  # and those that were asked for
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
        deck.finnish = self.in_finnish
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
        numbered = text.split("[The deck chat now wrote]\n")[-1].split("\n\n")[0]
        return verdict or " ".join(f"{n} new" for n in range(1, len(numbered.splitlines()) + 1))

    async def in_finnish(self, text):
        self.put.append(text)
        found = self.finnish.pop(0)
        if isinstance(found, asyncio.Event):
            await found.wait()
            found = self.finnish.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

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


async def heard_again(phone, words, answer, again=None, late=True, then="Selvä."):
    """A small sound comes while their words are answered, and they are made into words once more
    with it: ``again``, else the same. ``late``: those come back after the answer is written.
    ``then``: the answer to them, if they are asked again."""
    gate = asyncio.Event()
    await phone.ask(words, (gate, answer))
    phone.mind.answers.append(then)
    phone.deck.gate.clear()
    await phone.speak(again or words, 0.5)
    for opened in (gate, phone.deck.gate) if late else (phone.deck.gate, gate):
        opened.set()
        await phone.settle()


@pytest.mark.usefixtures("no_remarks")
@pytest.mark.parametrize("late", [True, False])
async def test_the_same_words_heard_again_hold_no_request(phone, late):
    """#7031, A1, A4."""
    asked = len(phone.mind.asked)
    await heard_again(phone, "korjaa se zoomi", FIX, late=late)
    await phone.play()
    await phone.quiet(1.75)
    assert phone.deck.chat.words == ["korjaa se zoomi"]
    await phone.quiet(10)
    assert len(phone.deck.chat.sent) == 1 and len(phone.mind.asked) == asked + 1
    assert phone.said == ["Joo, korjataan se zoomi."]


async def test_the_same_words_heard_again_before_an_answer_begins_hold_no_request(phone):
    """#7031, A3: that answer has no request in it, so their words still wait for it to begin."""
    await takes(phone)
    n = phone.talk.timeline.of("request")[0].n
    await heard_again(phone, "paljonko kello on", f"Kello on kolme.\n>> keep {n}")
    await phone.play()
    await phone.quiet(1.75)
    assert phone.deck.chat.words == ["korjaa se zoomi"]


@pytest.mark.parametrize(
    ("more", "answer", "state"),
    [
        ("ei kun älä", ">> withdraw {n}", "withdrawn"),
        ("ja se toinen", ">> change {n}: Both\nJoo, molemmat.", "sent"),
    ],
)
async def test_words_added_to_answered_ones_still_count(phone, more, answer, state):
    """#7031, A5, A6."""
    ask = phone.mind.ask

    def with_number(asked):  # the request has its number only once the first answer is written
        if requests := phone.talk.timeline.of("request"):
            phone.mind.answers = [answer.format(n=requests[0].n)]
        return ask(asked)

    phone.mind.ask = with_number
    await heard_again(phone, "korjaa se zoomi", FIX, f"korjaa se zoomi {more}")
    assert phone.mind.asked[-1].words == f"korjaa se zoomi {more}"
    await phone.play()
    await phone.quiet(3)
    assert len(phone.deck.chat.sent) == (state == "sent")
    assert all(more in words for words in phone.deck.chat.words)
    assert states(phone) == [state]


async def test_a_no_heard_again_before_it_was_asked_about_still_counts(phone):
    """#7031, A9: a third sound begins before the "no" could be asked about."""
    gate, words = asyncio.Event(), "korjaa se zoomi ei kun älä"
    await phone.ask("korjaa se zoomi", (gate, FIX))
    phone.deck.gate.clear()
    await phone.speak(words, 0.5)
    await phone.sound(0.5, 0.9)
    phone.deck.gate.set()
    await phone.settle()
    phone.deck.gate.clear()
    phone.deck.words.append(words)
    await phone.sound(0.45)
    for opened in (gate, phone.deck.gate):
        opened.set()
        await phone.settle()
    assert phone.mind.asked[-1].words == words
    await phone.play()
    await phone.quiet(5)
    assert not phone.deck.chat.sent


async def test_the_same_words_heard_again_after_an_empty_answer_are_answered(phone):
    """#7031, A7."""
    await heard_again(phone, "korjaa se zoomi", "...", then=FIX)
    await phone.play()
    await phone.quiet(1.75)
    assert phone.deck.chat.words == ["korjaa se zoomi"]


async def test_the_same_sentence_said_again_by_itself_is_answered(phone):
    """#7031, A8."""
    await takes(phone)
    asked = len(phone.mind.asked)
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask("korjaa se zoomi", f">> keep {n}")
    assert len(phone.mind.asked) == asked + 1
    await phone.quiet(2)
    assert phone.deck.chat.words == ["korjaa se zoomi"]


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


async def test_a_line_lost_in_the_same_process_asks_when_it_is_back(phones, phone):  # noqa: F811
    """#6958 A8: such a line is noticed late, so a "no" may have been lost."""
    await takes(phone)
    await phone.hang_up()
    phone.got.clear()
    await phone.call()
    await phone.quiet(2)
    assert phone.said == [asks.ASK_LOST.format(words="korjaa se zoomi")]
    # An update now, with that question open, does not settle it.
    back = await updated(phones, phone)
    await back.quiet(3)
    assert back.said == phone.said and not back.deck.chat.sent
    await back.play()
    await back.speak("joo")
    await back.quiet(1)
    assert back.deck.chat.words == ["korjaa se zoomi"]


# --- cut off by an update of the deck (#6958)


async def updated(phones, phone, after=2.0, answers=()):  # noqa: F811
    """The page of ``phone`` is with a new process ``after`` seconds."""
    if phone.talk.send is not None:
        await phone.hang_up(update=True)
    kept = read_file(phone.talk.timeline.path)
    for entry in kept["entries"]:
        if "sure" in entry["more"]:
            entry["more"]["sure"] -= after
    back = phones(kept=kept, parts=both)
    back.mind.answers[:] = answers
    return await back.call()


@pytest.mark.parametrize("cut", ["its line", "the quiet", "ready"])
async def test_an_update_does_not_ask_again_what_was_taken(phones, phone, cut):  # noqa: F811
    """A1, A2, A9."""
    await phone.ask("korjaa se zoomi", FIX)
    if cut != "its line":
        await phone.play()
    if cut == "ready":
        phone.talk.timeline.of("request")[0].state = "ready"
    back = await updated(phones, phone)
    await back.quiet(2)
    assert back.said == [asks.GOES_ON] and not back.deck.chat.sent
    await back.play()
    await back.quiet(1)
    assert not back.deck.chat.sent  # a moment for "no, hold on"
    await back.quiet(3)
    ((words, note, _),) = back.deck.chat.sent
    assert words == "korjaa se zoomi" and asks.RESUMED in note
    assert back.said == [asks.GOES_ON] and states(back) == ["sent"]
    await takes(back)
    await back.quiet(2)
    assert len(back.deck.chat.sent) == 2 and asks.RESUMED not in back.deck.chat.sent[1][1]


@pytest.mark.parametrize("after, goes", [(asks.UPDATE_S - 1, True), (asks.UPDATE_S, False)])
async def test_only_a_short_break_goes_on_by_itself(phones, phone, after, goes):  # noqa: F811
    """A3."""
    await takes(phone)
    back = await updated(phones, phone, after)
    await back.quiet(2)
    await back.play()
    await back.quiet(3)
    question = asks.ASK_LOST.format(words="korjaa se zoomi")
    assert back.said[0] == (asks.GOES_ON if goes else question)
    assert len(back.deck.chat.sent) == goes


@pytest.mark.parametrize("heard", [False, True])  # that it goes on
@pytest.mark.parametrize("verb", ["withdraw", "change"])
async def test_what_they_say_after_an_update_counts(phones, phone, verb, heard):  # noqa: F811
    """A4."""
    await takes(phone)
    n = phone.talk.timeline.of("request")[0].n
    back = await updated(phones, phone)
    if heard:
        await back.quiet(2)
        await back.play()
    words = {"withdraw": "eiku älä", "change": "ja se lista"}[verb]
    await back.ask(words, f"Selvä homma.\n>> {verb} {n}: the list too")
    for _ in range(4):
        await back.play()
        await back.quiet(2)
    assert back.deck.chat.words == ([] if verb == "withdraw" else [f"korjaa se zoomi {words}"])


@pytest.mark.parametrize("doubt", ["speaking", "no words yet", "unanswered", "unsure", "bare"])
async def test_an_update_in_doubt_still_asks(phones, phone, doubt):  # noqa: F811
    """A5."""
    words = {
        "unsure": {"segments": [{"text": "korjaa se zoomi", "unsure": True}]},
        "bare": "joo",
    }.get(doubt, "korjaa se zoomi")
    if doubt == "bare":
        await phone.ask("entä se zoomi", "Korjataanko se?")
        await phone.play()
    await takes(phone, words)
    assert states(phone) == ["settling"]
    if doubt == "speaking":
        await phone.sound(0.4, 0.9)
    elif doubt == "no words yet":
        phone.deck.gate.clear()
        await phone.speak("eiku älä")
    elif doubt == "unanswered":
        await phone.ask("eiku älä", (asyncio.Event(), ""))
    answers = ["Hetkinen."] if doubt == "unanswered" else []
    back = await updated(phones, phone, answers=answers)
    for _ in range(3):
        await back.quiet(2)
        await back.play()
    assert asks.GOES_ON not in back.said and not back.deck.chat.sent
    assert any("Hoidanko sen" in line for line in back.said)


async def test_a_network_drop_just_before_an_update_asks(phones, phone):  # noqa: F811
    """A8: with the page gone, an update that waited for a pause goes on at once."""
    await takes(phone)
    await phone.hang_up()
    back = await updated(phones, phone)
    await back.quiet(3)
    assert back.said == [asks.ASK_LOST.format(words="korjaa se zoomi")]
    assert not back.deck.chat.sent


async def test_a_look_at_the_chat_that_ends_after_the_update_sends_nothing(phones, phone):  # noqa: F811
    phone.deck.chat.writes("Suljetaanko se vanha työ?")
    await phone.quiet(2)
    await phone.play()
    gate, look = asyncio.Event(), phone.deck.history

    async def slow():
        await gate.wait()
        return await look()

    await phone.ask("joo suljetaan se", "Selvä, suljetaan.\n>> Yes, close it")
    await phone.play()
    for part in phone.talk.parts:
        part.ports.history = slow
    await phone.quiet(2)
    assert states(phone) == ["ready"] and phone.talk.parts[0].checking
    await phone.hang_up(update=True)
    gate.set()
    await phone.settle()
    assert states(phone) == ["ready"] and not phone.deck.chat.sent
    back = await updated(phones, phone)
    back.deck.chat.replies = phone.deck.chat.replies
    for _ in range(3):
        await back.quiet(2)
        await back.play()
    assert back.deck.chat.words == ["joo suljetaan se"]


@pytest.mark.parametrize("late", ["the talk", "its request"])
async def test_a_late_save_of_the_old_process_brings_nothing_back(phones, phone, late):  # noqa: F811
    await takes(phone)
    old = phone.talk.timeline.of("request")[0]
    back = await updated(phones, phone)
    await back.ask("eiku älä", f"Selvä, jätetään.\n>> withdraw {old.n}")
    await back.play()
    assert states(back) == ["withdrawn"]
    if late == "the talk":
        phone.talk.save()
    else:  # it was about to send it
        phone.talk.parts[0]._attempt(phone.talk.parts[0].all[0], None, "", lambda: False)
        await phone.settle()
    assert phone.talk.timeline.taken and not phone.deck.chat.sent
    third = await updated(phones, back)
    await third.quiet(3)
    assert states(third) == ["withdrawn"] and not third.said and not third.deck.chat.sent


async def test_a_yes_to_its_going_on_does_not_have_it_said_again(phones, phone):  # noqa: F811
    """A4."""
    await takes(phone)
    back = await updated(phones, phone)
    await back.quiet(2)
    await back.play()
    await back.speak("joo")
    for _ in range(3):
        await back.quiet(2)
        await back.play()
    assert back.said == [asks.GOES_ON] and back.deck.chat.words == ["korjaa se zoomi"]


@pytest.mark.parametrize("first", ["doubtful", "clear"])
async def test_a_doubtful_request_puts_no_clear_one_in_doubt(phones, phone, first):  # noqa: F811
    """A13."""
    unsure = {"segments": [{"text": "korjaa se zoomi", "unsure": True}]}
    asked = [(unsure, FIX), ("ja se lista", "Joo, listakin.\n>> Fix the list")]
    for words, answer in asked if first == "doubtful" else asked[::-1]:
        open_now = "".join(f"\n>> keep {r.n}" for r in phone.talk.parts[0].open())
        await phone.ask(words, answer + open_now)
    back = await updated(phones, phone, answers=["Korjataanko se zoomi?"])
    for _ in range(3):
        await back.quiet(2)
        await back.play()
    assert back.said == [asks.GOES_ON, "Korjataanko se zoomi?"]
    clear = next(e for e in back.talk.timeline.of("request") if e.text == "ja se lista")
    assert clear.state == ("ready" if first == "doubtful" else "sent")
    await back.speak("joo")
    await back.quiet(2)
    assert sorted(back.deck.chat.words) == ["[unsure: korjaa se zoomi]", "ja se lista"]


async def test_two_requests_go_on_with_one_word(phones, phone):  # noqa: F811
    await takes(phone)
    n = phone.talk.timeline.of("request")[0].n
    await phone.ask("ja se lista", f"Joo, listakin.\n>> keep {n}\n>> Fix the list")
    assert states(phone) == ["settling"] * 2
    back = await updated(phones, phone)
    for _ in range(3):
        await back.quiet(2)
        await back.play()
    assert back.said == [asks.GOES_ON]
    assert back.deck.chat.words == ["korjaa se zoomi", "ja se lista"]


async def test_a_process_killed_before_it_noted_the_break_asks(phones, phone):  # noqa: F811
    """A6; for one killed as it sends, see above."""
    await takes(phone)
    kept = read_file(phone.talk.timeline.path)
    back = await phones(kept=kept, parts=both).call()
    await back.quiet(3)
    assert back.said == [asks.ASK_LOST.format(words="korjaa se zoomi")]
    assert not back.deck.chat.sent


async def test_a_second_update_sends_it_once(phones, phone):  # noqa: F811
    """A7."""
    await takes(phone)
    first = await updated(phones, phone)
    await first.quiet(2)
    second = await updated(phones, first)
    await second.quiet(2)
    await second.play()
    await second.quiet(3)
    third = await updated(phones, second)
    await third.quiet(3)
    assert first.said == second.said == [asks.GOES_ON] and not third.said
    sent = [len(page.deck.chat.sent) for page in (phone, first, second, third)]
    assert sent == [0, 0, 1, 0]


async def test_the_kitchen_goes_on_at_once_after_an_update(phones):  # noqa: F811
    """A11."""

    def parts(deck):
        return both(deck, KITCHEN.pauses, KITCHEN.checked)

    kitchen = await phones(place=KITCHEN, parts=parts).call()
    kitchen.mind.answers.clear()
    kitchen.talk.post("press")
    await kitchen.ask("lisää maito", "Joo, maito listalle.\n>> Add milk")
    assert states(kitchen) == ["settling"]
    await kitchen.hang_up(update=True)
    kept = read_file(kitchen.talk.timeline.path)
    back = await phones(place=KITCHEN, kept=kept, parts=parts).call()
    await back.quiet(1)
    assert back.deck.chat.words == ["lisää maito"] and asks.GOES_ON not in back.said


async def test_it_asks_in_a_question_of_its_own(phones, phone):  # noqa: F811
    """A10."""
    await takes(phone)
    back = await updated(phones, phone, after=60, answers=["Yhteys pätki. Korjataanko se zoomi?"])
    await back.quiet(2)
    assert back.said == ["Korjataanko se zoomi?"]  # only the question
    note = back.mind.asked[0].notes[-1]
    assert '"korjaa se zoomi" (read as: Fix the zoom)' in note
    await back.play()
    await back.quiet(2)
    assert len(back.said) == 1 and not back.deck.chat.sent
    await back.speak("joo")
    await back.quiet(1)
    assert back.deck.chat.words == ["korjaa se zoomi"]


async def test_its_own_question_cut_by_a_cough_is_asked_again(phones, phone):  # noqa: F811
    await takes(phone)
    answers = ["Korjataanko se zoomi?", "Korjataanko zoomi?"]
    back = await updated(phones, phone, after=60, answers=answers)
    await back.quiet(2)
    await back.speak("", 1.0)
    await back.quiet(3)
    assert back.said == answers and not back.deck.chat.sent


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


ROWS = "Kannassa on 17 väärää siirtoa. Poistetaanko ne?"


@pytest.mark.parametrize("words", ["poistetaan ne joo", "kyllä poista ne kaikki"])
@pytest.mark.parametrize("way", ["heard", "spoken over", "deck chat"])
async def test_a_yes_in_a_sentence_carries_the_question_and_the_second_ask(phone, way, words):
    """#6951: as a bare yes does, to the helper and again to the deck chat."""
    if way == "deck chat":
        await reads(phone, f"🔊 {ROWS}")
    else:
        await phone.ask("seuraava", ROWS)
    if way != "spoken over":
        await phone.play()
    await phone.ask(words, "Selvä, poistetaan.\n>> Yes, delete the rows")
    (note,) = [n for n in phone.mind.asked[-1].notes if n.startswith("Before the words below")]
    assert "Poistetaanko ne?" in note and "ask once more now" in note
    await phone.play()
    await phone.quiet(2)
    ((sent, note, _),) = phone.deck.chat.sent
    assert sent == words and "Poistetaanko ne?" in note
    assert "ask them once more before you do it" in note


@pytest.mark.parametrize("asker", ["helper", "deck chat"])
@pytest.mark.parametrize(
    "words, reply",
    [
        ("joo", "Sano vielä kokonaisella lauseella, mitä haluat."),
        ("joo", "Selvä.\n>> Yes"),  # the talk itself then says WHOLE_ANSWER
        ("mitä siirtoja", "Ne tulivat kahteen kertaan."),
    ],
)
@pytest.mark.parametrize("second", [False, True])
async def test_a_line_that_asks_nothing_does_not_hide_the_question(
    phone, asker, words, reply, second
):
    """#6951: they are told to say it in a whole sentence, and do."""
    if asker == "helper":
        await phone.ask("seuraava", ROWS)
    else:
        await reads(phone, f"🔊 {ROWS}")
    question = "Poistetaanko ne?"
    if second:
        question = "Varmistan vielä: häviävätkö ne?"
        await phone.play()
        await phone.ask("poistetaan ne joo", question)
    await phone.ask(words, reply)  # over the question
    await phone.play()
    await phone.quiet(2)
    if ">>" in reply:
        assert phone.said[-1] == asks.WHOLE_ANSWER
        await phone.play()
    assert not phone.deck.chat.sent
    await phone.ask("joo poistetaan ne", "Selvä, poistetaan.\n>> Yes, delete the rows")
    (note,) = [n for n in phone.mind.asked[-1].notes if n.startswith("Before the words below")]
    assert question in note
    await phone.play()
    await phone.quiet(2)
    ((_, note, _),) = phone.deck.chat.sent
    assert "asked aloud" in note and question in note


async def test_a_second_yes_goes_with_the_second_question(phone):
    """#6951: the deck chat sees that they were asked twice, and need not ask a third time."""
    await phone.ask("seuraava", ROWS)
    await phone.play()
    await phone.ask("poistetaan ne joo", "Varmistan vielä: 17 siirtoa häviää. Poistetaanko?")
    await phone.play()
    assert not phone.deck.chat.sent
    await phone.ask("joo poistetaan", "Selvä, poistetaan.\n>> Yes, delete the rows")
    await phone.play()
    await phone.quiet(2)
    ((_, note, _),) = phone.deck.chat.sent
    assert "Varmistan vielä: 17 siirtoa häviää. Poistetaanko?" in note


async def test_words_after_no_question_carry_no_second_ask(phone):
    await phone.ask("mitä kuuluu", "Kaikki on hyvin.")
    await phone.play()
    await phone.ask("korjaa se zoomi", FIX)
    assert "one yes" not in str(phone.mind.asked[-1].notes)
    await phone.play()
    await phone.quiet(2)
    ((_, note, _),) = phone.deck.chat.sent
    assert "asked aloud" not in note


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


@pytest.mark.parametrize("yes", ["joo", "joo suljetaan se"])
async def test_the_note_keeps_its_start_with_a_long_question_and_a_long_talk(phone, yes):
    long = "Vanha raporttityö on ollut auki jo pitkään ja uusi korvaa sen. " * 8
    for n in range(8):
        await phone.ask(f"kerro lisää {n}", "Se on se vanha raporttityö, jonka uusi korvaa.")
        await phone.play()
    await phone.ask("seuraava", f"{long}Suljetaanko se?")
    await phone.play()
    await phone.ask(yes, f"Selvä, suljetaan.\n>> {'Yes, close the old Work. ' * 14}")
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


@pytest.mark.parametrize("prefix", ["💡 ", "💡 IDEA: ", "🔊 ", ""])
async def test_sonnet_tells_only_the_new_finding_once(phone, prefix):
    phone.deck.chat.verdicts.append("1 heard 2 new 3 outdated SAY: Vika löytyi zoomista.")
    await reads(phone, prefix + "Lista on rikki. Vika on zoomissa. Korjaus alkaa.")
    await phone.play()
    await phone.quiet(3)
    assert phone.said == ["Vika löytyi zoomista."]
    (reply,) = phone.talk.timeline.of("reply", "read")
    assert reply.more["spoken"] == phone.said[0] and not reply.more["whole"]


async def test_a_yes_cannot_approve_sonnets_finding(phone):
    phone.deck.chat.verdicts.append("1 new SAY: Raportti on valmis.")
    await reads(phone, "💡 Raportti valmistui.")
    await phone.play()
    await takes(phone, "joo", "Selvä.\n>> Yes")
    await phone.quiet(2)
    assert phone.said[0] == "Raportti on valmis." and not phone.deck.chat.sent


@pytest.mark.parametrize("price", ["new", "heard"])
async def test_sonnet_cannot_replace_the_question_or_its_terms(phone, price):
    phone.deck.chat.verdicts.append(f"1 {price} 2 new SAY: Se on ilmainen.")
    await reads(phone, "🔊 Hinta on sata euroa. Tilataanko?")
    assert phone.said == ["Hinta on sata euroa.", "Tilataanko?"]
    await phone.play()
    await takes(phone, "joo", "Selvä.\n>> Yes, order it")
    await phone.quiet(2)
    assert phone.deck.chat.sent[0][2].spoken == "Hinta on sata euroa. Tilataanko?"


async def test_a_withdrawn_price_leaves_no_question_to_approve(phone):
    phone.deck.chat.verdicts.append("1 outdated 2 new")
    phone.deck.chat.writes("🔊 Hinta on sata euroa. Tilataanko?")
    await phone.quiet(2)
    assert not phone.said


@pytest.mark.parametrize("final", [False, True])
async def test_an_unrelated_write_does_not_repeat_the_sonnet_check(phone, final):
    chat = phone.deck.chat

    async def check(text):
        chat.checked.append(text)
        if len(chat.checked) == 1:
            chat.version += 1
            chat.replies[0] = chat.replies[0]._replace(final=final)
        return "1 new SAY: Löysin sen."

    phone.deck.check = check
    chat.writes("💡 Löytyi.", final=False)
    await phone.quiet(3)
    assert phone.said == ["Löysin sen."] and len(chat.checked) == 1


@pytest.mark.parametrize("change", ["speak", "replace", "later"])
async def test_a_change_while_sonnet_words_a_finding(phone, change):
    chat = phone.deck.chat
    release = asyncio.Event()

    async def check(text):
        chat.checked.append(text)
        if len(chat.checked) == 1:
            await release.wait()
            return "1 new SAY: Vanha vastaus."
        return "1 new SAY: Uusi vastaus."

    phone.deck.check = check
    chat.writes("💡 Löytyi.")
    await phone.quiet(2)
    if change == "speak":
        await takes(phone, "mitä kuuluu", "Hyvää.")
    elif change == "replace":
        chat.replies.clear()
        chat.writes("💡 Korjattu tieto.")
    else:
        chat.writes("💡 Tarkennus.")
    await phone.quiet(1)
    release.set()
    await phone.quiet(2)
    assert phone.said == (["Hyvää."] if change == "speak" else []) + ["Uusi vastaus."]


@pytest.mark.parametrize(
    "verdict",
    [
        None,
        "1 new",
        "1 new SAY: ...",
        "1 new SAY: >> Delete it",
        "1 new 1 heard SAY: Ei mitään.",
        "1 new SAY: The work is done.",
        "1 new SAY: Poistanko?",
        "1 new SAY: Työ deck#5 on valmis.",
        "1 new SAY: Valmis. SAY: Ei.",
        "1 new 2 heard SAY: Ylimääräinen.",
        "1 new SAY: 1 heard",
    ],
)
async def test_unusable_sonnet_wording_keeps_the_selected_text(phone, verdict):
    phone.deck.chat.verdicts.append(verdict)
    assert await reads(phone, "💡 Lista on valmis.") == "Lista on valmis."
    assert not phone.talk.timeline.of("reply", "reading")[0].more["whole"]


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


NOTICE = "The Work that removes the old copy has started too. One thing is still untried."


@pytest.mark.parametrize("text", [NOTICE, "🔊 Vanhan poisto alkoi. One thing is still untried."])
async def test_an_english_reply_is_read_in_finnish(phone, text):
    """#6947: also one with no mark, as the deck chat wrote after a Work's notice."""
    phone.deck.chat.finnish = ["Vanhan poisto alkoi. Yksi asia on vielä kokeilematta."]
    phone.deck.chat.writes(text)
    await phone.quiet(2)
    assert phone.said == ["Vanhan poisto alkoi.", "Yksi asia on vielä kokeilematta."]
    await phone.play()
    await phone.quiet(5)
    assert len(phone.said) == 2 and phone.deck.chat.put == [text.removeprefix("🔊 ")]
    assert "1. Vanhan poisto alkoi." in phone.deck.chat.checked[0]


@pytest.mark.parametrize(
    "text",
    [
        "Työ nimeltä Remove the old copy of the agent guide on nyt valmis ja odottaa sinua.",
        "He tulevat huomenna.",
        "Some on hiljaa tänään.",
        "Into on kova.",
        "PR:in tarkistus valmistui.",
        "PR:it ovat valmiit.",
    ],
)
async def test_a_finnish_reply_with_an_english_title_or_look_is_read_as_it_is(phone, text):
    assert await reads(phone, f"🔊 {text}") == text
    assert not phone.deck.chat.put


@pytest.mark.parametrize("translation", ["Poistetaanko se?", ""])
async def test_finishing_a_marked_reply_does_not_repeat_the_translation(phone, translation):
    chat = phone.deck.chat
    release = asyncio.Event()
    chat.finnish = [release, translation, translation]
    chat.writes("🔊 " + NOTICE, final=False)
    await phone.quiet(2)
    assert chat.put == [NOTICE] and not phone.said
    chat.replies[0] = chat.replies[0]._replace(final=True)
    chat.version += 1
    await phone.quiet(1)
    release.set()
    await phone.quiet(2)
    await phone.play()
    assert chat.put == [NOTICE] and phone.said == [translation or chats.NOT_FINNISH]
    if translation:
        assert not phone.talk.timeline.of("reply", "read")[0].more["whole"]


async def test_they_speak_while_the_finnish_is_made(phone):
    made = asyncio.Event()
    phone.deck.chat.finnish = [made, "Vanhan poisto alkoi."]
    phone.deck.chat.writes(NOTICE)
    await phone.quiet(2)
    assert not phone.said
    await phone.ask("mitä kuuluu", "Hyvää.")
    made.set()
    await phone.play()
    await phone.quiet(3)
    assert phone.said == ["Hyvää.", "Vanhan poisto alkoi."] and len(phone.deck.chat.put) == 1


@pytest.mark.parametrize("found", [TimeoutError(), NOTICE, ""])
async def test_english_that_cannot_be_put_in_finnish_is_not_read(phone, found):
    phone.deck.chat.finnish = [found]
    phone.deck.chat.writes(NOTICE)
    await phone.quiet(2)
    assert phone.said == [chats.NOT_FINNISH]
    await phone.play()
    phone.deck.chat.writes("🔊 Lista on valmis.")
    await phone.quiet(5)
    assert phone.said == [chats.NOT_FINNISH, "Lista on valmis."] and len(phone.deck.chat.put) == 1


async def test_a_yes_to_a_question_put_in_finnish_answers_nothing(phone):
    """The words they heard were not the deck chat's."""
    phone.deck.chat.finnish = ["Poistetaanko se vanha?"]
    assert await reads(phone, "Shall we delete the old one?") == "Poistetaanko se vanha?"
    await phone.play()
    await phone.ask("joo", "Selvä.\n>> Yes")
    await phone.play()
    await phone.quiet(2)
    assert not phone.deck.chat.sent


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
    assert "mitä se tekee" in chat.followed[-1]
    chat.writes("💡")
    await phone.quiet(1)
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
    await phone.quiet(14)  # the lines of the talk go only now
    assert endings(phone) == (before == "a request")
    if before != "a request":
        phone.talk.post("listen")  # nor when they wake it later
        await phone.quiet(6)
        assert not phone.talk.ear.resting and endings(phone) == 0


def waits(phone, *asks):
    """What the deck's facts say waits for the owner, from now on."""
    phone.deck.known = Facts(("WAITING",), frozenset({"waiting"}), {("asks", a) for a in asks})
    phone.talk.facts_at = 0.0


def offers(phone):
    """What the quick voice was asked to offer, each time."""
    start = chats.OFFER.partition("{}")[0]
    notes = [note for ask in phone.mind.asked for note in ask.notes if note.startswith(start)]
    return [note[len(start) :].partition(" (End")[0] for note in notes]


SEARCH, MAC = "acme/games#1: Otetaanko haku?", "acme/games#2: Onko Mac auki?"
OFFERED = "Sua odottaa vielä se hidas hakusivu, käydäänkö se?"


async def small_talk(phone, answer=OFFERED):
    """They say something, nothing comes of it, and it is quiet until what waits is offered."""
    chat = phone.deck.chat
    await phone.ask("onpa kiva ilma", "No niin on.")
    await phone.play()
    await phone.quiet(4.5)
    phone.mind.answers = [answer]
    chat.writes("💡")
    await phone.quiet(3)


async def test_what_waits_is_offered_once_in_a_quiet_spell(phones, phone):  # noqa: F811
    """#6959, G1 and G2."""
    waits(phone, SEARCH)
    await small_talk(phone)
    assert phone.said[-1] == OFFERED and offers(phone) == [SEARCH]
    await phone.play()
    await phone.quiet(20)
    assert offers(phone) == [SEARCH] and endings(phone) == 0
    # The next quiet: the same is not offered again, but what came since is.
    phone.talk.post("listen")
    await small_talk(phone, "Ei mulla tästä muuta nyt.")
    await phone.play()
    assert offers(phone) == [SEARCH] and endings(phone) == 1
    waits(phone, SEARCH, MAC)
    await small_talk(phone)
    assert offers(phone) == [SEARCH, MAC]
    await phone.play()
    # Nor after a restart.
    await phone.hang_up()
    again = phones(kept=read_file(phone.talk.timeline.path), parts=both)
    again.deck.chat.replies = phone.deck.chat.replies
    again.deck.chat.written = phone.deck.chat.written
    await again.call()
    waits(again, SEARCH, MAC)
    await small_talk(again, "Ei mulla tästä muuta nyt.")
    assert offers(again) == [] and endings(again) == 1
    phone.talk.post("page", send=phone.send)


@pytest.mark.parametrize("how", ["cut by them", "never begun", "three dots"])
async def test_an_offer_counts_once_they_have_heard_some_of_it(phone, how):
    """#6959, G3: the failure case. What they never heard is offered in the next quiet."""
    waits(phone, SEARCH)
    if how == "never begun":
        await small_talk(phone, (gate := asyncio.Event(), OFFERED))
        phone.deck.chat.writes("🔊 Zoomi on korjattu.")
        await phone.quiet(1.5)
        gate.set()
    else:
        await small_talk(phone, "..." if how == "three dots" else OFFERED)
    if how == "cut by them":
        await phone.sound(1.0, 0.9)
        phone.deck.words.append("odota")
        await phone.sound(0.45)
    await phone.quiet(1)
    await phone.play()
    await small_talk(phone)
    assert offers(phone) == [SEARCH] * (1 if how == "cut by them" else 2)


@pytest.mark.parametrize(
    "written, said",
    [
        (OFFERED, True),
        ("Ei mulla tästä muuta nyt.", True),  # they had talked of all that waits
        ("...", False),
        ("The owner said goodbye, so the answer is three dots.", False),
        ("Haluatko, että teen siitä työn?", False),
    ],
)
async def test_only_an_offer_or_that_nothing_comes_is_said(phone, written, said):
    """#6959, G4."""
    waits(phone, SEARCH)
    await small_talk(phone, written)
    assert offers(phone) == [SEARCH] and phone.said[-1] == (written if said else "No niin on.")


@pytest.mark.parametrize("waiting", [(), (SEARCH,)])
@pytest.mark.parametrize("after, told", [(0.25, True), (1.0, True), (6.0, False)])
async def test_a_check_that_ends_as_it_falls_asleep_is_not_met_with_silence(
    phone, waiting, after, told
):
    """#6959, G5: the talk of 30 December, 18:39."""
    waits(phone, *waiting)
    chat = phone.deck.chat
    await phone.ask("onpa kiva ilma", "No niin on.")
    await phone.play()
    while not chat.followed:
        await phone.quiet(0.25)
    chat.working = True
    while not phone.talk.ear.resting:
        await phone.quiet(0.25)
    await phone.quiet(after)
    phone.mind.answers = [OFFERED if waiting else "Ei mulla tästä muuta nyt."]
    chat.working = False
    chat.writes("💡")
    await phone.quiet(12)
    assert endings(phone) + len(offers(phone)) == told
    assert phone.said[-1] == (
        "No niin on." if not told else OFFERED if waiting else "Ei mulla tästä muuta nyt."
    )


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
    phone.deck.chat.verdicts.append("1 new 2 new SAY: Eka asia. Toka asia.")
    text = "🔊 Ensimmäinen asia. Toinen asia."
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
        assert not page.talk.timeline.of("reply", "reading")[-1].more["whole"]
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
    """V7: a correction while busy goes with the name. Later corrections stop stale replies."""
    chat = phone.deck.chat
    chat.working = True
    await phone.ask("mitä Kallelle kuuluu", "Katsotaan.")
    await phone.play()
    await phone.quiet(3)
    await phone.ask("ei kun Mallelle", "Ai Mallelle.")
    await phone.play()
    assert not chat.followed
    chat.working = False
    await phone.quiet(4.5)
    assert "Kallelle" in chat.followed[0] and "Mallelle" in chat.followed[0]
    # Said only once the batch had gone: the reply does not know of it.
    chat.working = True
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


@pytest.mark.parametrize(
    "text, verdict, why",
    [
        ("💡 Lista on rikki. Vika löytyi.", "1 heard 2 outdated", "heard, outdated"),
        ("🔊 Hinta on sata euroa. Tilataanko?", "1 outdated 2 new", "outdated"),
        ("💡IDEA Tee silta. Tehdäänkö se?", "1 new 2 new", "question in an idea"),
        ("💡IDEA Tee silta.", None, "not checked"),
        ("💡 Vika löytyi.", "1 new", ""),
    ],
)
async def test_the_log_says_why_something_was_not_read(phone, text, verdict, why):
    rows = []
    phone.deck.record = rows.append
    phone.deck.chat.verdicts.append(verdict)
    phone.deck.chat.writes(text)
    await phone.quiet(2)
    (row,) = [row for row in rows if "left_out" in row]
    assert row["why"] == why and bool(row["left_out"]) is bool(why)


@pytest.mark.parametrize(
    "words, read",
    [
        ("siis miten se jatkuu", True),
        ("en mä tiedä", True),
        ("ei, kerro lisää", True),
        ("ei vaan Pallelle", False),
        ("ei, kun Pallelle", False),
        ("eiku Pallelle", False),
        ("väärin, tarkoitin Pallea", False),
    ],
)
async def test_a_failed_check_drops_only_what_they_clearly_corrected(phone, words, read):
    """#7079: "siis" threw away the answer to the very question it began, and no row told of it."""
    chat, rows = phone.deck.chat, []
    phone.deck.record = rows.append
    chat.working = True
    await phone.ask("mitä Kallelle kuuluu", "Katsotaan.")
    await phone.play()
    chat.working = False
    await phone.quiet(1)
    chat.working = True
    await phone.ask(words, "No niin.")
    await phone.play()
    chat.verdicts.append(None)
    chat.writes("💡 Kalle on lomalla.")
    await phone.quiet(2)
    assert ("Kalle on lomalla." in phone.said) is read
    (row,) = [row for row in rows if "left_out" in row]
    left, why = ([], "") if read else (["Kalle on lomalla."], "corrected")
    assert row == {"reply": "💡 Kalle on lomalla.", "left_out": left, "checked": False, "why": why}


async def two_answers(phone):
    """Both wait when the pause comes, each after the question it answers, and a notice's too."""
    chat = phone.deck.chat
    await phone.ask("miten alkuun", "No niin.")
    await phone.quiet(0.25)
    chat.writes("💡 Aloita napista.")
    await phone.play()
    await phone.quiet(0.25)
    await phone.ask("miten pidemmälle", "No niin.")
    await phone.quiet(0.25)
    chat.writes("💡 Lisää toinen mäntä.")
    chat._gets("AgentDeck wake-on: merged")
    chat.writes("💡 Korjaus on julkaistu.")
    chat.writes("💡IDEA Tee silta.")
    assert len(chat.followed) == 2


async def test_the_answer_to_the_newest_question_is_read_first(phone):
    """#7079: five waited, and the one they asked for came last, half a minute later."""
    await two_answers(phone)
    for _ in range(5):
        await phone.play()
        await phone.quiet(2)
    assert phone.said[-4:] == [
        "Lisää toinen mäntä.",
        "Aloita napista.",
        "Korjaus on julkaistu.",
        "Tee silta.",
    ]
    checked = phone.deck.chat.checked
    assert "Korjaus on julkaistu. Tee silta." in checked[0] and "Aloita" not in checked[0]
    assert "Deck chat: Lisää toinen mäntä." in checked[1]
    state = phone.talk.timeline.state
    assert not state["ahead"] and state["upto"][1] == phone.deck.chat.replies[-1].seq


@pytest.mark.parametrize("older", [False, True])
async def test_an_older_idea_waits_for_the_answers(phone, older):
    """Also when one answer alone waits, and when one is left after the newest."""
    chat = phone.deck.chat
    await phone.ask("miten alkuun", "No niin.")
    await phone.quiet(0.25)
    chat.writes("💡IDEA Tee silta.")
    if older:
        chat.writes("💡 Aloita napista.")
    await phone.play()
    await phone.quiet(0.25)
    await phone.ask("miten pidemmälle", "No niin.")
    await phone.quiet(0.25)
    chat.writes("💡 Lisää toinen mäntä.")
    for _ in range(4):
        await phone.play()
        await phone.quiet(2)
    answers = ["Lisää toinen mäntä.", *(["Aloita napista."] if older else [])]
    assert phone.said == ["No niin.", "No niin.", *answers, "Tee silta."]


async def test_an_older_answer_passed_over_is_read_once_after_a_restart(phones, phone):  # noqa: F811
    await two_answers(phone)
    await phone.play()
    await phone.quiet(2)
    await phone.play()
    assert phone.said[-1] == "Lisää toinen mäntä." and phone.talk.timeline.state["ahead"]
    replies, written = phone.deck.chat.replies, phone.deck.chat.written
    back = await updated(phones, phone)
    back.deck.chat.replies, back.deck.chat.written = replies, written
    for _ in range(4):
        await back.quiet(2)
        await back.play()
    assert back.said == ["Aloita napista.", "Korjaus on julkaistu.", "Tee silta."]


async def test_a_reply_done_while_the_chat_is_away_passes_no_older_one(phone):
    await two_answers(phone)
    await phone.play()
    await phone.quiet(2)
    phone.deck.chat.lost = True
    await phone.quiet(1)
    await phone.play()
    phone.deck.chat.lost = False
    await phone.quiet(3)
    assert phone.said[-2:] == ["Lisää toinen mäntä.", "Aloita napista."]


@pytest.mark.parametrize(
    "texts, late, answer",
    [
        (["1 heard 2 new SAY:", "Vika löytyi."], False, "1 heard 2 new SAY: Vika löytyi."),
        (["1 heard 2 new SAY:", "Vika"], True, "1 heard 2 new "),
        (["Lista on"], True, None),
        ([], True, None),
    ],
)
async def test_verdicts_in_time_count_though_their_wording_is_late(texts, late, answer):
    async def pieces():
        for text in texts:
            yield SimpleNamespace(text=text)
        if late:
            await asyncio.Event().wait()

    if answer is None:
        with pytest.raises(TimeoutError):
            await whole(pieces(), 0.01)
    else:
        assert await whole(pieces(), 0.01) == answer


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


async def early(phone, words="pelaan", answer="Joo."):
    gate = asyncio.Event()
    await phone.ask(words, (gate, answer))
    await phone.quiet(0.25)
    assert phone.deck.chat.followed == [f"Owner: {words}"]
    return gate


async def play_answer(phone, gate):
    gate.set()
    await phone.settle()
    await phone.play()


async def test_early_words_go_before_sonnet_and_answers_ride_along(phone):
    chat = phone.deck.chat
    gate = await early(phone, "miten pelataan", "Nosta kortti. Heitä noppaa.")
    assert not phone.said
    chat.writes("💡")
    await play_answer(phone, gate)
    await phone.quiet(1)
    assert len(chat.followed) == 1
    await phone.ask("miksi", "Saat vuoron.")
    await phone.sound(0.5, 0.9)
    phone.talk.post("tick")
    await phone.settle()
    assert chat.followed[1:] == [
        "You: Nosta kortti.\nYou: Heitä noppaa.\nOwner: miksi\nYou: Saat vuoron. (cut off)"
    ]


@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("words", ["pelaan", "pelaan shakkia"])
@pytest.mark.parametrize("mark", ["💡IDEA", "💡"])
async def test_early_words_revised_during_or_after_send(phone, pending, words, mark):
    chat = phone.deck.chat
    if pending:
        chat.results.append(done := asyncio.Event())
    gate = await early(phone, answer="Selvä.")
    await phone.ask(words, "Selvä.")
    gate.set()
    await phone.settle()
    assert phone.of("you")[0]["n"] == phone.of("you")[1]["n"]
    if pending:
        done.set()
        await phone.settle()
    chat.writes(f"{mark} Kokeile noppaa.")
    chat.verdicts.append("1 outdated")
    await phone.quiet(0.5)
    assert chat.followed[1:] == ([] if words == "pelaan" else [f"Owner: {words}"])
    await phone.play()
    await phone.quiet(3)
    if words != "pelaan":
        assert "only after" in chat.checked[0] and words in chat.checked[0]
        assert "Correction" in chat.written[-1][1]
    assert phone.said == ["Selvä."]


async def test_early_words_are_not_an_action(phone):
    chat = phone.deck.chat
    gate = await early(phone, "korjaa se zoomi", FIX)
    assert "never an order" in chat.written[0][1] and not chat.sent
    assert "You record their answers" not in chat.written[0][1]
    assert "You record their answers" in routes_voice.ASK_VOICE_LINE_FI
    await play_answer(phone, gate)
    await phone.quiet(3)
    assert chat.words == ["korjaa se zoomi"]
    assert "You: Joo, korjataan se zoomi." in chat.sent[0][1]
    assert len(chat.followed) == 1


async def test_early_reply_does_not_finish_the_queued_request(phone):
    chat = phone.deck.chat
    gate = await early(phone, "korjaa se zoomi", FIX)
    chat.queue = []
    await play_answer(phone, gate)
    await phone.quiet(2)
    chat.writes("💡")
    await phone.quiet(1)
    assert len(chat.queue) == 1 and thinks(phone)
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(1)
    assert len(chat.followed) == 1
    chat.begins()
    chat.writes("🔊")
    await phone.quiet(1)
    assert len(chat.followed) == 2


@pytest.mark.parametrize("changed", ["page", "history", "holder"])
async def test_early_admission_rechecks_the_chat(phone, changed):
    release = asyncio.Event()
    entered = asyncio.Event()
    admitted = []

    async def delayed(send_id, text, mine):
        entered.set()
        await release.wait()
        admitted.append(mine())
        return "refused", "changed"

    phone.deck.follow = delayed
    await phone.ask("pelaan", (asyncio.Event(), "Joo."))
    await phone.quiet(0.25)
    assert entered.is_set()
    if changed == "page":
        await phone.hang_up()
    elif changed == "history":
        phone.deck.chat.writes("💡")
    else:
        phone.talk.timeline.taken = True
    release.set()
    await phone.settle()
    assert admitted == [False]


async def test_early_idea_waits_for_playback_and_drops_a_repeat(phone):
    chat = phone.deck.chat
    gate = await early(phone, answer="Nosta kortti.")
    chat.writes("💡IDEA Nosta kortti. Heitä noppaa.")
    chat.verdicts.append("1 heard 2 new")
    gate.set()
    await phone.settle()
    await phone.quiet(3)
    assert not chat.checked and phone.said == ["Nosta kortti."]
    await phone.play()
    await phone.quiet(3)
    assert "You: Nosta kortti." in chat.checked[0]
    assert phone.said == ["Nosta kortti.", "Heitä noppaa."]


@pytest.mark.parametrize("first", ["korjaa", "korjaa se zoomi"])
async def test_early_refusal_cannot_release_words_carried_by_a_request(phone, first):
    chat = phone.deck.chat
    release = asyncio.Event()

    async def refuse(send_id, text, mine):
        chat.followed.append(text.partition("\n\n")[0])
        await release.wait()
        return "refused", "busy"

    phone.deck.follow = refuse
    gate = await early(phone, first, FIX)
    if first == "korjaa":
        await takes(phone)
    else:
        await play_answer(phone, gate)
    await phone.quiet(3)
    assert chat.words == ["korjaa se zoomi"]
    if first == "korjaa":
        assert "Owner: korjaa se zoomi" in chat.sent[0][1]
    release.set()
    await phone.settle()
    await phone.quiet(4)
    assert chat.followed == [f"Owner: {first}"]


async def test_early_history_returning_after_disconnect_cannot_send(phone):
    history = phone.deck.history
    release = asyncio.Event()

    async def delayed():
        await release.wait()
        return await history()

    phone.deck.history = delayed
    await phone.ask("pelaan", (asyncio.Event(), "Joo."))
    await phone.quiet(0.25)
    await phone.hang_up()
    release.set()
    await phone.settle()
    assert not phone.deck.chat.followed


async def test_early_send_survives_restart_without_a_repeat(phones, phone):  # noqa: F811
    phone.deck.chat.results.append(asyncio.Event())
    await early(phone)
    back = await updated(phones, phone, answers=["Selvä."])
    await back.quiet(1)
    assert not back.deck.chat.followed


async def test_a_later_correction_goes_with_the_next_words(phone):
    chat = phone.deck.chat
    await phone.ask("montako", "Kaksi.")
    phone.mind.answers.append("Korjaan, niitä on kolme.")
    phone.talk.post("facts", facts=Facts(("RUNNING: 3",), frozenset({"running"}), {("r", "x")}))
    await phone.settle()
    await phone.play()
    await phone.quiet(2)
    assert chat.followed == ["Owner: montako\nYou: Kaksi."]
    assert phone.said[-1] == "Korjaan, niitä on kolme."
    chat.writes("💡")
    await phone.play()
    await phone.quiet(1)
    await phone.ask("vieläkö", "Joo.")
    await phone.quiet(1)
    assert chat.followed[1:] == ["You: Korjaan, niitä on kolme.\nOwner: vieläkö"]
    await phone.play()
    await phone.quiet(1)
    assert len(chat.followed) == 2


async def test_a_cut_exchange_goes_before_the_next_request(phone):
    await phone.ask("miten pelataan", "Nosta kortti.")
    phone.talk.post("press")
    await phone.quiet(0.25)
    await takes(phone)
    await phone.quiet(2)
    assert phone.deck.chat.followed == ["Owner: miten pelataan\nYou: Nosta kortti. (cut off)"]
    assert phone.deck.chat.words == ["korjaa se zoomi"]


@pytest.mark.parametrize("blocked", ["lost", "working"])
async def test_follow_catches_up_without_a_pause(phone, blocked):
    chat = phone.deck.chat
    setattr(chat, blocked, True)
    await phone.quiet(1)
    await takes(phone, "ota kortti", "Joo.")
    await phone.quiet(0.5)
    await takes(phone, "ei vaan noppa", "Ai noppa.")
    await phone.quiet(0.5)
    assert not chat.followed
    setattr(chat, blocked, False)
    await phone.quiet(1)
    assert chat.followed == ["Owner: ota kortti\nYou: Joo.\nOwner: ei vaan noppa\nYou: Ai noppa."]
    assert "discussion idea" in chats.CHECK_PROMPT


async def test_refused_follow_waits_and_unknown_is_not_replayed(phones, phone):  # noqa: F811
    chat = phone.deck.chat
    chat.results += [("refused", "busy"), ("unknown", "")]
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(0.25)
    assert len(chat.followed) == 1
    part = phone.talk.parts[1]
    for elapsed, count in [(0, 1), (2.79, 1), (2.8, 2), (2.81, 2)]:
        part.tick(elapsed, calm=True)
        await phone.settle()
        assert len(chat.followed) == count
    back = await updated(phones, phone)
    await back.quiet(5)
    assert not back.deck.chat.followed


@pytest.mark.parametrize("label", ["💡IDEA", "💡 IDEA", "💡IDEA:", "💡 IDEA:"])
async def test_follow_invites_an_idea_but_only_plays_it_in_a_pause(phone, label):
    chat = phone.deck.chat
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(0.25)
    assert "one fresh idea" in chat.written[-1][1] and "never an order" in chat.written[-1][1]
    assert "never claim" in DECK.prompt
    chat.writes("💡")
    await phone.quiet(2)
    assert phone.said == ["Joo."]
    await takes(phone, "jatkan", "Hyvä.")
    chat.writes(f"{label} Kokeile kahta noppaa.")
    await phone.quiet(1)
    assert phone.said == ["Joo.", "Hyvä."]
    await phone.quiet(2)
    assert phone.said[-1] == "Kokeile kahta noppaa."


@pytest.mark.parametrize("verdict", ["1 outdated", None])
async def test_an_old_idea_neither_prompts_the_helper_nor_drowns_out_a_result(phone, verdict):
    chat = phone.deck.chat
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(0.5)
    chat.writes("💡 IDEA: Kokeile noppaa.")
    await phone.quiet(0.75)
    await takes(phone, "entä sää", "Pilvistä.")
    assert all("Kokeile noppaa" not in note for note in phone.mind.asked[-1].notes)
    chat.verdicts += ["1 new", verdict]
    chat.writes("🔊 Haku on korjattu.")
    await phone.quiet(3)
    await phone.play()
    await phone.quiet(3)
    assert any("Discussion idea" in check and "entä sää" in check for check in chat.checked)
    assert phone.said == ["Joo.", "Pilvistä.", "Haku on korjattu."]


async def test_a_partial_idea_check_cannot_restore_an_unchecked_work_name(phone):
    phone.deck.chat.verdicts.append("2 new")
    phone.deck.chat.writes("💡IDEA Vika on työssä deck#7. Yhdistetäänkö se?")
    await phone.quiet(2)
    assert not phone.said


async def test_a_follow_still_sending_is_not_replayed_on_restart(phones, phone):  # noqa: F811
    chat = phone.deck.chat
    chat.results.append(done := asyncio.Event())
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(0.5)
    await takes(phone, "jatkan", "Hyvä.")
    await phone.quiet(1)
    assert chat.followed == ["Owner: pelaan\nYou: Joo."]
    back = await updated(phones, phone)
    done.set()
    await back.quiet(1)
    assert back.deck.chat.followed == ["Owner: jatkan\nYou: Hyvä."]


@pytest.mark.parametrize("blocked", ["working", "lost", "changed"])
async def test_early_words_catch_up_during_a_new_answer(phone, blocked):
    chat = phone.deck.chat
    history = chat.history

    async def changed():
        return (await history())._replace(unchanged=lambda: False)

    if blocked == "changed":
        phone.deck.history = changed
    else:
        setattr(chat, blocked, True)
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(1)
    await phone.ask("jatkan", (gate := asyncio.Event(), "Hyvä."))
    await phone.quiet(0.5)
    assert not chat.followed
    phone.deck.history = history
    chat.working = chat.lost = False
    await phone.quiet(1)
    assert chat.followed == ["Owner: pelaan\nYou: Joo.\nOwner: jatkan"]
    await play_answer(phone, gate)
    await phone.quiet(1)
    assert len(chat.followed) == 1  # accepted, but no reply yet
    chat.writes("💡")
    await phone.quiet(1)
    assert len(chat.followed) == 1


async def test_an_identical_exchange_waiting_in_the_queue_is_still_pending(phone):
    chat = phone.deck.chat
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(1)
    chat.writes("💡")
    chat.queue = []
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(1)
    await takes(phone, "jatkan", "Hyvä.")
    await phone.quiet(1)
    assert len(chat.followed) == 2 and len(chat.queue) == 1
    chat.begins()
    chat.writes("💡")
    await phone.quiet(1)
    assert chat.followed[2:] == ["Owner: jatkan\nYou: Hyvä."]


async def test_no_follow_on_a_failed_save(phone, monkeypatch):
    await takes(phone, "pelaan", "Joo.")
    monkeypatch.setattr(phone.talk.timeline, "save", lambda: False)
    await phone.quiet(1)
    assert not phone.deck.chat.followed
    assert phone.talk.timeline.of("batch", "refused")


async def test_a_timed_out_follow_releases_the_next_exchange(phone, monkeypatch):
    chat = phone.deck.chat
    cancelled = asyncio.Event()

    class Hung(asyncio.Event):
        async def wait(self):
            try:
                await super().wait()
            finally:
                cancelled.set()

    chat.results.append(Hung())
    monkeypatch.setattr(chats, "SEND_S", 0.001)
    await takes(phone, "pelaan", "Joo.")
    await phone.quiet(1)
    await asyncio.wait_for(cancelled.wait(), 1)
    await phone.settle()
    assert phone.talk.timeline.of("batch", "lost")
    await takes(phone, "jatkan", "Hyvä.")
    await phone.quiet(1)
    assert chat.followed == ["Owner: pelaan\nYou: Joo.", "Owner: jatkan\nYou: Hyvä."]


async def test_kitchen_still_waits_for_quiet_to_follow(kitchen):
    await takes(kitchen, "pelataan", "Joo.")
    await kitchen.quiet(3.75)
    assert not kitchen.deck.chat.followed
    await kitchen.quiet(1)
    assert kitchen.deck.chat.followed == ["Family: pelataan\nYou: Joo."]
    assert chats.FOLLOW_KITCHEN in kitchen.deck.chat.written[-1][1]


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


def remarks(phone):
    """How many times the quick voice was asked to tell what is being done."""
    start = chats.DOING.partition("{}")[0]
    return sum(any(note.startswith(start) for note in ask.notes) for ask in phone.mind.asked)


async def kitchen_waits(phone, words="imuroi olohuone", answer=None):
    """They ask for something, hear it named, and the kitchen chat is at work on it."""
    phone.deck.chat.working, phone.deck.chat.steps = True, ("Vacuum: living room",)
    await phone.ask(words, answer or "Joo, imuroidaan olohuone.\n>> Vacuum the living room")
    await phone.play()


async def test_the_kitchen_names_the_matter_and_passes_it_on_once(kitchen):
    """#6915, T1."""
    await kitchen_waits(kitchen)
    await kitchen.quiet(1)
    assert kitchen.said == ["Joo, imuroidaan olohuone."]
    assert kitchen.deck.chat.words == ["imuroi olohuone"]


async def test_the_kitchen_tells_once_what_is_done_in_a_long_wait(kitchen):
    """#6915, T2 and T4."""
    await kitchen_waits(kitchen)
    await kitchen.quiet(2.5)
    assert not remarks(kitchen)
    kitchen.mind.answers = ["Käynnistän just imuria."]
    await kitchen.quiet(1.5)
    assert kitchen.said[1:] == ["Käynnistän just imuria."]
    await kitchen.play()
    await kitchen.quiet(30)
    assert remarks(kitchen) == 1
    kitchen.talk.post("press")
    await kitchen_waits(kitchen, "ja keittiö", "Selvä, keittiökin.\n>> The kitchen too")
    kitchen.mind.answers = ["Lisään siihen keittiötä."]
    await kitchen.quiet(4)
    await kitchen.play()
    await kitchen.quiet(30)
    assert remarks(kitchen) == 2 and kitchen.said[-1] == "Lisään siihen keittiötä."


async def test_the_kitchen_waits_longer_when_nothing_has_been_done_yet(kitchen):
    """#6915, T2."""
    await kitchen_waits(kitchen)
    kitchen.deck.chat.steps = ()
    await kitchen.quiet(6.5)
    assert not remarks(kitchen)
    await kitchen.quiet(1.5)
    assert remarks(kitchen) == 1


async def test_a_wait_the_kitchen_said_nothing_in_is_told_of_later(kitchen):
    """#6915, T2: the quick model had nothing to say yet, and then they talked over it."""
    await kitchen_waits(kitchen)
    kitchen.mind.answers = ["...", (asyncio.Event(), "Ei tätä."), "...", "...", "Etsin imuria."]
    await kitchen.quiet(7)
    assert remarks(kitchen) == 2 and len(kitchen.said) == 1
    await kitchen.speak("missä mun sukat on")
    await kitchen.quiet(12)
    assert kitchen.said[1:] == ["Etsin imuria."]


@pytest.mark.parametrize("when", ["before", "written", "begun"])
async def test_the_answer_goes_before_the_word_on_the_work(kitchen, when):
    """#6915, T3."""
    await kitchen_waits(kitchen)
    gate = asyncio.Event()
    kitchen.mind.answers = [(gate, "Käynnistän just imuria.")]
    await kitchen.quiet(2.5 if when == "before" else 4)
    assert remarks(kitchen) == (when != "before")
    if when == "begun":
        gate.set()
        await kitchen.settle()
    kitchen.deck.chat.writes("🔊 Imuri lähti.")
    kitchen.deck.chat.working = False
    await kitchen.quiet(1)
    gate.set()
    for _ in range(8):
        await kitchen.play()
        await kitchen.quiet(1.5)
    told = ["Käynnistän just imuria."] if when == "begun" else []
    assert kitchen.said[1:] == [*told, "Imuri lähti."]
    assert remarks(kitchen) == (when != "before")


@pytest.mark.parametrize("what", ["followed", "refused", "answered", "lost"])
async def test_the_kitchen_tells_of_no_work_that_they_do_not_wait_for(kitchen, what):
    """#6915, T5."""
    chat = kitchen.deck.chat
    if what == "followed":
        chat.steps = ("Search: something",)
        await kitchen.ask("onpa kiva ilma", "No niin on.")
        await kitchen.play()
        await kitchen.quiet(4.5)
        assert chat.followed
        chat.working = True
    else:
        chat.results = [("refused", "")] if what == "refused" else []
        await kitchen_waits(kitchen)
        chat.lost = what == "lost"
        if what == "answered":
            await kitchen.quiet(1)
            chat.writes("🔊 Imuri lähti.")
    for _ in range(8):
        await kitchen.quiet(2)
        await kitchen.play()
    assert not remarks(kitchen)


async def test_the_kitchen_waits_for_quiet_to_tell_of_its_work(kitchen):
    """#6915, T6."""
    await kitchen_waits(kitchen)
    for _ in range(3):
        await kitchen.quiet(1.5)
        kitchen.mind.answers = ["..."]
        await kitchen.speak("missä mun sukat on")
    assert not remarks(kitchen)
    kitchen.mind.answers = ["...", "Etsin imuria."]
    await kitchen.quiet(8)
    assert remarks(kitchen) == 1 and kitchen.said[-1] == "Etsin imuria."


# --- an answer they asked for, while people talk in the room (#6940)


async def talk_goes_on(phone, seconds, chance=0.9):
    """The room, with the ticks that come in it."""
    for _ in range(round(seconds / 0.25)):
        await phone.sound(0.25, chance)
        phone.talk.post("tick")
        await phone.settle()


async def answered(phone, text="🔊 Imuri lähti."):
    """They have asked for something, and its answer is there; the room says nothing to it."""
    await kitchen_waits(phone)
    await phone.quiet(0.5)
    phone.deck.words = [f"huoneen puhetta {n}" for n in range(40)]
    phone.mind.answers = ["..."] * 40
    phone.deck.chat.writes(text)
    phone.deck.chat.working = False


def readings(phone):
    return phone.said.count("Imuri lähti.")


async def test_an_answer_goes_over_talk_that_does_not_stop(kitchen):
    """T1, T4: and what the room said is neither lost nor taken for a request."""
    await answered(kitchen)
    await talk_goes_on(kitchen, 11.5)
    assert not readings(kitchen)
    await talk_goes_on(kitchen, 1.5)  # its last half second was on its way as the reading began
    assert readings(kitchen) == 1 and not kitchen.of("stop")
    asked = len(kitchen.mind.asked)
    await kitchen.quiet(1)  # the page sends silence while the voice speaks
    assert len(kitchen.mind.asked) == asked and not kitchen.of("stop")
    await kitchen.play()
    await kitchen.quiet(0.5)
    assert [ask.words for ask in kitchen.mind.asked[asked:]] == ["huoneen puhetta 0"]
    await talk_goes_on(kitchen, 15)
    await kitchen.quiet(15)
    assert readings(kitchen) == 1 and kitchen.deck.chat.words == ["imuroi olohuone"]
    assert not kitchen.talk.mouth.over


async def test_the_same_words_heard_again_hold_no_answer(kitchen):
    """#7031, A2: wordless noise goes on in the room."""
    await kitchen_waits(kitchen)
    await kitchen.quiet(0.5)
    kitchen.deck.chat.writes("🔊 Imuri lähti.")
    kitchen.deck.chat.working = False
    await heard_again(kitchen, "tarkista se nimi", "Joo, tarkistan nimen.\n>> Check the name")
    await kitchen.play()
    for _ in range(3):
        await kitchen.quiet(3.5)
        await kitchen.sound(0.5, 0.9)
    assert kitchen.deck.chat.words == ["imuroi olohuone", "tarkista se nimi"]
    assert readings(kitchen) == 1


async def test_an_english_answer_goes_over_talk_in_finnish(kitchen):
    """#6947"""
    kitchen.deck.chat.finnish = ["Imuri lähti."]
    await answered(kitchen, "The vacuum has started and it is in the living room.")
    await talk_goes_on(kitchen, 15)
    assert readings(kitchen) == 1 and not any("vacuum" in line for line in kitchen.said)
    assert len(kitchen.deck.chat.put) == 1


async def test_an_answer_goes_in_the_first_gap_after_ten_seconds(kitchen):
    """T2."""
    await answered(kitchen)
    for _ in range(3):
        await talk_goes_on(kitchen, 2.5)
        await kitchen.quiet(0.75)
    assert not readings(kitchen)
    await talk_goes_on(kitchen, 1)
    assert not readings(kitchen)
    await kitchen.quiet(0.75)
    assert readings(kitchen) == 1
    await kitchen.play()
    await kitchen.quiet(15)
    assert readings(kitchen) == 1


async def test_an_answer_in_a_quiet_room_is_read_as_before(kitchen):
    """T3."""
    await answered(kitchen)
    await talk_goes_on(kitchen, 3)
    await kitchen.quiet(5)  # it waits a moment for them to go on
    assert readings(kitchen) == 1 and not kitchen.talk.mouth.over
    await kitchen.play()
    await talk_goes_on(kitchen, 15)
    assert readings(kitchen) == 1


@pytest.mark.parametrize("mark", ["🔊", "💡"])
async def test_a_reading_held_back_as_it_began_is_let_out(kitchen, monkeypatch, mark):
    """T5: the talk goes on before the sound of it is made."""
    await answered(kitchen, f"{mark} Imuri lähti.")
    if mark == "💡":
        kitchen.mind.answers.insert(0, "Imuri lähti.")
    made, say = asyncio.Event(), kitchen.deck.say

    async def slowly(text):
        await made.wait()
        return await say(text)

    monkeypatch.setattr(kitchen.deck, "say", slowly)
    await kitchen.quiet(1.5)
    assert kitchen.talk.mouth.busy
    await talk_goes_on(kitchen, 1)
    made.set()
    await talk_goes_on(kitchen, 8)
    assert not readings(kitchen)
    await talk_goes_on(kitchen, 3)
    assert readings(kitchen) == 1
    await kitchen.play()
    await kitchen.quiet(15)
    assert readings(kitchen) == 1


async def test_a_thought_on_the_talk_does_not_hold_or_cut_the_reading(kitchen):
    """T6."""
    await answered(kitchen)
    gate = asyncio.Event()
    kitchen.mind.answers = [(gate, "..."), *["..."] * 40]
    await talk_goes_on(kitchen, 9)
    await kitchen.quiet(1.5)
    assert readings(kitchen) == 1 and kitchen.talk.answer is not None
    gate.set()
    await kitchen.quiet(0.5)
    assert not kitchen.of("stop")
    await kitchen.play()
    await kitchen.quiet(15)
    assert readings(kitchen) == 1


@pytest.mark.parametrize("how", ["tap", "line"])
async def test_a_reading_over_talk_that_is_stopped(phones, kitchen, how):  # noqa: F811
    """T7, T8: a tap ends it for good, and one the line cut is read again."""
    await answered(kitchen)
    await talk_goes_on(kitchen, 12.5)
    assert readings(kitchen) == 1
    if how == "tap":
        kitchen.talk.post("press")
    else:
        await kitchen.hang_up()
        await kitchen.call()
        await talk_goes_on(kitchen, 1)
        await kitchen.play()
    await talk_goes_on(kitchen, 15)
    await kitchen.quiet(15)
    assert readings(kitchen) == (1 if how == "tap" else 2)


async def test_what_nobody_asked_for_waits_for_quiet(kitchen):
    """T9: the kitchen chat's word on talk that it only follows."""
    kitchen.mind.answers = ["No niin on."]
    await kitchen.speak("onpa kiva ilma")
    await kitchen.play()
    await kitchen.quiet(4.5)
    assert kitchen.deck.chat.followed
    kitchen.deck.words, kitchen.mind.answers = ["puhetta"] * 9, ["..."] * 9
    kitchen.deck.chat.writes("💡 Huomenna sataa.")
    await talk_goes_on(kitchen, 25)
    assert kitchen.said == ["No niin on."]
    kitchen.mind.answers = ["...", "...", "Huomenna sataa."]
    await kitchen.quiet(6)
    assert kitchen.said[1:] == ["Huomenna sataa."]


async def test_the_deck_chat_never_talks_over_them(phone):
    """T10."""
    await takes(phone)
    await phone.quiet(5)
    phone.deck.words, phone.mind.answers = ["puhetta"] * 9, ["..."] * 9
    phone.deck.chat.writes("🔊 Zoomi on korjattu.")
    await talk_goes_on(phone, 25)
    assert "Zoomi on korjattu." not in phone.said


async def test_the_kitchen_is_told_the_time(kitchen):
    """#6915, T7."""
    await kitchen.ask("paljonko kello on", "Kello on yksi.")
    note = next(n for n in kitchen.mind.asked[-1].notes if n.startswith("The clock: "))
    told = datetime.strptime(note, "The clock: %A %d %B %Y, %H:%M")
    assert abs((datetime.now() - told).total_seconds()) < 120


async def test_the_deck_is_not_told_the_time(phone):
    """#6915, T7."""
    await phone.ask("paljonko kello on", "En tiedä.")
    assert not any(n.startswith("The clock") for n in phone.mind.asked[-1].notes)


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
