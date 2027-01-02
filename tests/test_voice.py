"""The voice conversation written anew (`agentdeck.voice`, #6440)."""

import array
import ast
import asyncio
import contextlib
import json
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import pytest_asyncio
from public_copy import shipped

from agentdeck.voice import ear as hearing
from agentdeck.voice import talk as talks
from agentdeck.voice.ear import Ear, Phrase, is_echo
from agentdeck.voice.mind import Ask, Mind, MindFailed, Sentence, Wish, pieces
from agentdeck.voice.parts import Part
from agentdeck.voice.places import CALLED, CORRECT, DECK, GREET, KITCHEN, NUDGE
from agentdeck.voice.requests import left
from agentdeck.voice.talk import Facts, SpeechFailed, Talk
from agentdeck.voice.timeline import KEPT, Timeline, read_file
from agentdeck.web import routes_voice
from agentdeck.web_supervisor import WebSupervisor

PACKAGE = Path(__file__).parents[1] / "src/agentdeck/voice"
#: The design's table (#6440): what each module may use of the others.
MAY_USE = {
    "__init__": set(),
    "timeline": set(),
    "ear": set(),
    "mind": set(),
    "places": set(),
    "mouth": {"timeline"},
    "parts": {"timeline"},
    "requests": {"timeline", "parts"},
    "chat": {"timeline", "parts"},
    "talk": {"timeline", "ear", "mouth", "requests", "chat", "mind", "places", "parts"},
}


def imported(tree):
    """The names of what a module of the package imports, inside it and outside it."""
    inside, outside = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            outside |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 1:
            inside |= {node.module} if node.module else {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            outside.add("." * node.level + (node.module or ""))
    return inside, outside


def test_a_phrase_is_not_cut_at_a_pause_shorter_than_it_was_made_for():
    # 0.4 s is 12.5 frames; at 12, about 3 of 100 saved real phrases were cut in two.
    assert hearing.PAUSE * hearing.FRAME_S >= 0.4 > (hearing.PAUSE - 1) * hearing.FRAME_S


@pytest.mark.parametrize("path", sorted(PACKAGE.glob("*.py")), ids=lambda path: path.stem)
def test_a_module_uses_only_what_the_design_allows(path):
    inside, outside = imported(ast.parse(path.read_text()))
    assert inside <= MAY_USE[path.stem]
    assert not [name for name in outside if name.startswith((".", "agentdeck"))]


def test_the_import_test_sees_each_way_to_import():
    tree = ast.parse("from . import ear\nfrom .mind import Mind\nfrom ..web import app\nimport os")
    assert imported(tree) == ({"ear", "mind"}, {"..web", "os"})


# --- timeline


def test_a_talk_comes_back_from_its_file(tmp_path):
    first = Timeline(tmp_path / "voice/deck.json")
    assert first.claim()
    first.add("heard", "mitä odottaa", "waiting", frame=7)
    first.state["resting"] = True
    assert first.save()
    assert first.path.stat().st_mode & 0o777 == 0o600
    back = Timeline(first.path, read_file(first.path))
    assert (back.id, back.position, back.state) == (first.id, 1, {"resting": True})
    assert back.of("heard", "waiting")[0].more == {"frame": 7}


def test_only_the_last_to_claim_a_talk_writes_it(tmp_path):
    old, new = Timeline(tmp_path / "deck.json"), Timeline(tmp_path / "deck.json")
    assert old.claim() and new.claim()
    old.add("said", "vanha", "played")
    assert not old.save() and old.taken
    assert read_file(new.path)["id"] == new.id and new.save()


def test_a_talk_whose_file_is_gone_is_not_known_to_be_ours(tmp_path):
    talk = Timeline(tmp_path / "deck.json")
    assert talk.claim()
    talk.path.write_text("half a wri")
    assert not talk.save() and not talk.taken


def test_what_still_waits_is_never_forgotten(tmp_path):
    talk = Timeline(tmp_path / "deck.json")
    waits = talk.add("heard", "tee se", "waiting")
    for n in range(KEPT * 2):
        talk.add("said", str(n), "played")
    assert len(talk.entries) == KEPT and talk.entries[0] is waits
    assert talk.after(waits.n, "said") and not talk.after(waits.n, "heard")


# --- the talk


class Detector:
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


class Deck:
    """The ports: what is heard next, and everything that came out."""

    def __init__(self):
        self.words, self.names, self.detectors, self.records = [], [], [], []
        self.heard = []  # the sound that was made into words
        self.down = False
        self.gate = asyncio.Event()  # until it is set, no words come back
        self.gate.set()
        self.known = Facts(("RUNNING: known and complete, 0",), frozenset({"running"}))

    async def open_detector(self):
        if self.down:
            raise SpeechFailed("away")
        self.detectors.append(Detector())
        return self.detectors[-1]

    async def hear(self, pcm):
        self.heard.append(pcm)
        await self.gate.wait()
        said = self.words.pop(0) if self.words else ""
        if self.down or said is None:
            raise SpeechFailed("away")
        return said if isinstance(said, dict) else {"text": said}

    async def called(self, pcm):
        return self.names.pop(0) if self.names else (False, False)

    async def say(self, text):
        if self.down:
            raise SpeechFailed("away")
        return b"RIFF"

    async def facts(self):
        return self.known

    def record(self, line):
        self.records.append(line)

    def closed(self, talk):
        pass


class FakeMind:
    """Answers with the next of ``answers``, read as the real one reads its process."""

    def __init__(self):
        self.answers, self.asked, self.interrupted, self.closed = ["Moikka!"], [], 0, 0

    async def warm(self):
        pass

    async def ask(self, ask):
        self.asked.append(ask)
        answer = self.answers.pop(0) if self.answers else "Selvä."
        if isinstance(answer, tuple):
            gate, answer = answer
            await gate.wait()
        if answer is None:
            raise MindFailed("away")
        for piece in pieces(answer, end=True)[0]:
            yield piece

    def interrupt(self):
        self.interrupted += 1

    async def close(self):
        self.closed += 1


class Phone:
    """A page on the line of one talk, on a clock of its own."""

    def __init__(self, path, kept=None, place=DECK, parts=()):
        self.deck, self.mind, self.got, self.time = Deck(), FakeMind(), [], 1000.0
        timeline = Timeline(path, kept)
        timeline.claim()
        parts = parts(self.deck) if callable(parts) else parts
        self.talk = Talk(place, self.deck, timeline, self.mind, parts, now=lambda: self.time)
        self.running = asyncio.create_task(self.talk.run())

    async def settle(self):
        for _ in range(60):
            await asyncio.sleep(0)

    async def call(self):
        self.send = self.got.append
        self.talk.post("page", send=self.send)
        await self.settle()
        return self

    async def closes(self):
        """They tap the talk off."""
        self.talk.post("close", reason="stopped", by_them=True)
        await self.talk.over.wait()

    async def hang_up(self, update=False):
        self.talk.post("gone", send=self.send, update=update)
        await self.settle()

    def of(self, kind):
        return [message for message in self.got if message["type"] == kind]

    @property
    def said(self):
        return [message["text"] for message in self.of("say")]

    async def play(self):
        """Everything on the page is played to its end."""
        limit = time.monotonic() + 15
        while lines := [line for line in self.talk.mouth.lines if line.state == "out"]:
            assert time.monotonic() < limit, "it does not stop talking"
            for line in lines:
                self.talk.post("played", n=line.n)
            await self.settle()

    async def sound(self, seconds, chance=0.0):
        for _ in range(round(seconds / 0.032)):
            self.time += 0.032
            self.talk.post("sound", pcm=bytes(1024))
            await asyncio.sleep(0)
            self.deck.detectors[-1].out.put_nowait([chance])
        await self.settle()

    async def speak(self, words, seconds=1.0):
        self.deck.words.append(words)
        await self.sound(seconds, 0.9)
        await self.sound(0.45)

    async def quiet(self, seconds):
        """Quiet with the ticks that come in it."""
        for _ in range(round(seconds / 0.25)):
            await self.sound(0.25)
            self.talk.post("tick")
            await self.settle()

    async def ask(self, words, answer):
        self.mind.answers.append(answer)
        await self.speak(words)


@pytest_asyncio.fixture(loop_scope="session")
async def phones(tmp_path, monkeypatch):
    """Makes phones on one voice folder, and ends their talks."""
    monkeypatch.setattr(talks, "RETRY_S", 0)
    monkeypatch.setattr(talks, "TICK_S", 3600)  # the tests tick themselves
    made = []

    def phone(**kwargs):
        made.append(Phone(tmp_path / "deck.json", **kwargs))
        return made[-1]

    yield phone
    for one in made:
        one.running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(one.running, 15)


@pytest_asyncio.fixture(loop_scope="session")
async def phone(phones):
    phone = await phones().call()
    await phone.play()
    phone.got.clear()
    return phone


async def test_a_talk_greets_and_answers_from_the_facts(phones):
    phone = await phones().call()
    assert [m["type"] for m in phone.got][:2] == ["started", "listening"]
    assert phone.said == ["Moikka!"] and GREET in phone.mind.asked[0].notes
    await phone.play()
    await phone.quiet(1.5)  # the facts are read meanwhile
    await phone.ask("mitä on kesken", "Ei mitään. Kaikki on valmista.")
    assert phone.said[1:] == ["Ei mitään.", "Kaikki on valmista."]
    asked = phone.mind.asked[1]
    assert (asked.words, asked.facts) == ("mitä on kesken", phone.deck.known.lines)
    assert asked.so_far == ("You: Moikka!",)
    assert phone.of("you")[0]["text"] == "mitä on kesken"
    assert phone.deck.records[0]["heard"] == "mitä on kesken"


async def test_a_wish_that_no_part_takes_says_nothing(phone):
    await phone.ask("korjaa se zoomi", ">> Fix the zoom")
    assert not phone.said
    assert phone.deck.records[0]["reply"] == ">> Fix the zoom"
    assert not phone.talk.timeline.of("heard", "waiting") and phone.talk.answer is None


async def test_talking_over_it_stops_it_and_the_rest_counts_as_not_heard(phone):
    await phone.ask("mitä on kesken", "Eka juttu. Toka juttu.")
    phone.talk.post("played", n=phone.of("say")[0]["n"])
    await phone.settle()
    await phone.sound(0.3, 0.9)
    assert not phone.of("stop")  # not long enough to mean it
    await phone.ask("ei kun se toinen", "Ai se.")
    assert len(phone.of("stop")) == 1 and phone.said[-1] == "Ai se."
    asked = phone.mind.asked[-1]
    assert asked.notes == ("They talked over it. Heard: Eka juttu. Not heard: Toka juttu.",)
    assert asked.so_far[-1] == "You: Toka juttu. (cut off)"


async def test_a_cough_over_it_changes_nothing(phone):
    await phone.ask("mitä on kesken", "Eka juttu.")
    await phone.sound(0.25, 0.9)
    await phone.sound(0.5)
    assert not phone.of("stop") and len(phone.deck.heard) == 1
    # The page is not left at "Thinking", even when the last line ended meanwhile.
    assert phone.got[-1] == {"type": "status", "text": "no_words"}
    await phone.play()
    assert phone.talk.answer is None and not phone.talk.timeline.of("heard", "open")


async def test_the_microphone_off_over_a_line_gives_it_its_volume_back(phone):
    await phone.ask("mitä on kesken", "Eka juttu.")
    await phone.sound(0.25, 0.9)
    assert phone.got[-1] == {"type": "hearing", "on": True, "duck": True}
    phone.talk.post("mic_off")
    await phone.settle()
    assert phone.got[-2:] == [
        {"type": "hearing", "on": False, "duck": False},
        {"type": "status", "text": "no_words"},
    ]
    assert phone.talk.mouth.speaking and not phone.of("stop")


async def test_with_interrupting_off_it_talks_on(phone):
    phone.talk.post("interrupts", on=False)
    await phone.ask("mitä on kesken", "Eka juttu.")
    await phone.sound(1, 0.9)
    await phone.sound(0.5)
    assert not phone.of("stop") and len(phone.deck.heard) == 1
    await phone.play()
    assert phone.talk.answer is None


async def test_more_words_before_the_answer_are_answered_together(phone):
    gate = asyncio.Event()
    await phone.ask("mitä on", (gate, "Vanha vastaus."))
    await phone.ask("mitä on kesken", "Uusi vastaus.")
    gate.set()
    await phone.settle()
    assert phone.said == ["Uusi vastaus."] and phone.mind.interrupted
    assert phone.mind.asked[-1].words == "mitä on kesken"
    assert len(phone.deck.heard[1]) > len(phone.deck.heard[0])  # heard again as one


async def test_a_noise_while_it_thinks_loses_no_answer(phone):
    gate = asyncio.Event()
    await phone.ask("mitä on kesken", (gate, "Ei mitään."))
    await phone.sound(0.5, 0.9)
    gate.set()
    await phone.settle()
    assert not phone.said  # held while somebody speaks
    await phone.sound(0.5)
    assert phone.said == ["Ei mitään."] and len(phone.mind.asked) == 2


async def test_its_own_voice_heard_back_is_not_answered(phone):
    await phone.ask("mitä on", "Yksi vanha raportti odottaa sinua.")
    await phone.play()
    await phone.speak("yksi vanha raportti odottaa")
    assert len(phone.mind.asked) == 2


@pytest.mark.parametrize(
    ("heard", "said", "echo"),
    [
        ("poistetaanko se vanha", "Poistetaanko se vanha raportti?", True),
        ("ei poisteta sitä", "Poistetaanko se vanha raportti?", False),
        ("joo poista se", "Poistetaanko se vanha raportti?", False),
        ("joo", "Joo.", False),
    ],
)
def test_what_is_an_echo(heard, said, echo):
    assert is_echo(heard, [said]) is echo


async def test_an_unfinished_thought_waits_and_is_asked_once(phone):
    await phone.ask("mietin että", "...")
    assert not phone.said
    phone.mind.answers.append("Niin mitä?")
    await phone.quiet(2)
    assert len(phone.mind.asked) == 2
    await phone.quiet(1.5)
    assert phone.said == ["Niin mitä?"] and NUDGE in phone.mind.asked[-1].notes
    await phone.play()
    await phone.quiet(5)
    assert len(phone.mind.asked) == 3


async def test_words_that_grow_keep_their_number_and_a_new_matter_gets_its_own(phone):
    # Heard, and met with silence on purpose; then a new matter (#6444).
    phone.mind.answers += ["...", "..."]
    await phone.speak("aha hyvä juttu")
    await phone.quiet(12)
    assert phone.of("resting")
    phone.talk.post("listen")
    phone.mind.answers.append((asyncio.Event(), "Ei tule."))  # still being thought of
    await phone.speak("ei mitään")
    phone.mind.answers.append("Selvä.")
    await phone.speak("ei mitään tänään")
    first, second, grown = phone.of("you")
    assert first["n"] < second["n"] == grown["n"]
    assert (second["text"], grown["text"]) == ("ei mitään", "ei mitään tänään")


async def test_noise_asked_about_once_is_let_go(phone):
    phone.mind.answers += ["...", "..."]
    await phone.speak("hmm")
    await phone.quiet(5)
    assert len(phone.mind.asked) == 3 and not phone.talk.timeline.of("heard", "waiting")
    assert phone.talk.nudge is None


async def test_a_short_answer_not_made_out_is_asked_for_again_once(phone):
    await phone.ask("mitä odottaa", "Poistetaanko se?")
    await phone.play()
    await phone.speak("")
    await phone.quiet(1.5)
    assert phone.said[-1] == DECK.again
    await phone.play()
    await phone.speak("")
    await phone.quiet(3)
    assert phone.said.count(DECK.again) == 1


@pytest.mark.parametrize("when", ["before", "while they speak", "as it is made"])
async def test_words_after_a_sound_without_words_are_not_asked_for_again(phone, when):
    """It had sent the request, and then asked them to say it again (#6897)."""
    await phone.ask("mitä tehdään", "Imuroidaanko olohuone?")
    await phone.play()
    say, made = phone.deck.say, asyncio.Event()

    async def slow(text):
        if text == DECK.again:
            await made.wait()
        return await say(text)

    phone.deck.say = slow
    if when == "while they speak":
        phone.deck.gate.clear()
    await phone.speak("")
    if when == "as it is made":
        await phone.quiet(1.5)
        assert [line.text for line in phone.talk.mouth.lines if line.state == "making"]
    phone.mind.answers.append("Selvä, imuroidaan.")
    phone.deck.words.append("niin, imuroi olohuone")
    await phone.sound(0.5, 0.9)
    phone.deck.gate.set()
    await phone.settle()
    await phone.sound(0.5, 0.9)
    await phone.sound(0.45)
    made.set()
    await phone.settle()
    await phone.play()
    await phone.quiet(4)
    assert phone.said[-1] == "Selvä, imuroidaan." and DECK.again not in phone.said
    assert DECK.again not in phone.talk.tell


@pytest.mark.parametrize("when", ["before the sound", "as it is made", "during it", "after it"])
@pytest.mark.parametrize("answer", ["Selvä.", "Selvä.\n>> Vacuum the living room"])
async def test_a_sound_after_the_words_that_answered_is_not_asked_about(phone, answer, when):
    """With a request in the answer, their words count as answered before it is said (#7086)."""
    await phone.ask("mitä tehdään", "Imuroidaanko olohuone?")
    await phone.play()
    gate, made, say = asyncio.Event(), asyncio.Event(), phone.deck.say

    async def slow(text):
        await made.wait()
        return await say(text)

    if when == "as it is made":
        phone.deck.say = slow
    await phone.ask("joo", (gate, answer))
    if when in ("before the sound", "as it is made"):
        gate.set()
        await phone.settle()
    await phone.sound(0.5, 0.9)
    if when == "during it":
        gate.set()
        await phone.settle()
    await phone.sound(0.5, 0.9)
    await phone.sound(0.45)
    gate.set()
    made.set()
    await phone.settle()
    await phone.play()
    await phone.quiet(3)
    assert phone.said[-1] == "Selvä." and DECK.again not in phone.said


async def test_a_second_sound_being_made_out_is_no_words_that_answered(phone):
    await phone.ask("mitä odottaa", "Poistetaanko se?")
    await phone.play()
    phone.deck.gate.clear()
    await phone.speak("")
    await phone.sound(0.5, 0.9)
    phone.deck.gate.set()
    await phone.settle()
    assert DECK.again in phone.talk.tell


async def test_what_was_lost_after_the_words_is_still_asked_for(phone):
    phone.deck.gate.clear()
    await phone.ask("laita musiikkia", "Laitan.")
    await phone.sound(0.5, 0.9)
    phone.talk.post("mic_off")  # in the middle of their next sentence
    await phone.settle()
    phone.deck.gate.set()
    await phone.settle()
    await phone.play()
    await phone.quiet(2)
    assert phone.said == ["Laitan.", DECK.again]


@pytest.mark.parametrize("age, again", [(50, 1), (70, 0)])
@pytest.mark.parametrize("deploy", [False, True])
async def test_a_sound_long_after_a_question_is_no_answer_to_it(phones, phone, age, again, deploy):
    """A call that came back after 17 minutes asked the room to repeat (#6541)."""
    await phone.ask("mitä odottaa", "Poistetaanko se?")
    await phone.play()
    question = phone.talk.timeline.of("said")[-1]
    question.at -= 600  # a long one: its age is counted from its end
    question.more["over"] -= age
    if deploy:
        await phone.hang_up()
        phone = await phones(kept=read_file(phone.talk.timeline.path)).call()
    await phone.speak("")
    await phone.quiet(1.5)
    assert phone.said.count(DECK.again) == again


async def test_another_persons_voice_is_not_answered(phone):
    await phone.ask("mitä odottaa", "Poistetaanko se?")
    await phone.play()
    await phone.speak({"text": "", "dropped_voice": [{"start": 0.0, "end": 1.0}]})
    await phone.quiet(2)
    assert phone.of("status")[-1]["text"] == "other_voice"
    assert DECK.again not in phone.said and len(phone.mind.asked) == 2


async def test_facts_that_change_under_an_answer_are_put_right_after_it(phone):
    await phone.quiet(0.5)
    await phone.ask("mitä on kesken", "Ei mitään.")
    phone.mind.answers.append("Tai siis yksi alkoi just.")
    phone.talk.post("facts", facts=Facts(("RUNNING: 1",), frozenset({"running"}), {("r", "x")}))
    await phone.settle()
    assert phone.said == ["Ei mitään."] and not phone.of("stop")
    await phone.play()
    await phone.quiet(2)
    assert phone.said[-1] == "Tai siis yksi alkoi just."
    assert CORRECT in phone.mind.asked[-1].notes


# --- resting


async def rests(phone):
    await phone.quiet(9)
    assert phone.talk.ear.resting


async def test_eight_quiet_seconds_and_it_rests(phone):
    await phone.quiet(7)
    assert not phone.of("resting")
    await phone.quiet(2)
    assert phone.of("resting") == [{"type": "resting", "beep": True}]
    await phone.quiet(2)
    await phone.speak("ei sinulle")
    assert len(phone.mind.asked) == 1 and not phone.deck.heard


async def falls_asleep(phones, place):
    """A phone that has just beeped and fallen asleep."""
    phone = await phones(place=place).call()
    await phone.play()
    phone.talk.post("press")
    await phone.settle()
    phone.got.clear()
    while not phone.of("resting"):
        await phone.quiet(0.25)
    return phone


@pytest.mark.parametrize("place", [DECK, KITCHEN])
@pytest.mark.parametrize("begins", [-0.2, -0.1, -0.03, 0.0, 0.03, 0.1, 0.5, 1.5])
async def test_words_begun_as_it_falls_asleep_are_answered_once(phones, place, begins):
    """In 4 of 97 sleeps they began within 1.4 seconds after it, and were lost (#6587)."""
    phone = await phones(place=place).call()
    await phone.play()
    phone.talk.post("press")
    await phone.settle()
    asked = len(phone.mind.asked)
    phone.got.clear()
    await phone.quiet(7.75)
    await phone.sound(0.25 + min(begins, 0))
    if begins >= 0:
        phone.talk.post("tick")
        await phone.sound(begins)
    phone.deck.words.append("mitä odottaa")
    phone.mind.answers[:] = ["Ei mitään."]
    for _ in range(4):  # the ticks come while they speak
        await phone.sound(0.25, 0.9)
        phone.talk.post("tick")
        await phone.settle()
    await phone.sound(0.45)
    assert phone.said == ["Ei mitään."] and len(phone.mind.asked) == asked + 1
    assert len(phone.of("awake")) == len(phone.of("resting"))
    await phone.play()
    await phone.quiet(12)
    assert phone.talk.ear.resting and len(phone.mind.asked) == asked + 1


@pytest.mark.parametrize("place", [DECK, KITCHEN])
@pytest.mark.parametrize("what", ["late", "an hour later", "no words", "other voice", "fails"])
async def test_asleep_it_stays_so_for_what_is_not_said_to_it(phones, place, what):
    phone = await falls_asleep(phones, place)
    asked = len(phone.mind.asked)
    if what == "late":
        await phone.sound(3)
    if what == "an hour later":  # the page sends no sound of a quiet room
        phone.time += 3600
    words = {
        "no words": "",
        "fails": None,
        "other voice": {"text": "", "dropped_voice": [{"start": 0.0, "end": 1.0}]},
    }
    await phone.speak(words.get(what, "ei sinulle"))
    assert phone.talk.ear.resting and len(phone.mind.asked) == asked
    assert not phone.of("awake") and not phone.of("you") and not phone.of("status")
    assert len(phone.deck.heard) == (what not in ("late", "an hour later"))
    await phone.quiet(3)
    assert phone.talk.ear.resting and not phone.said


@pytest.mark.parametrize("when", ["speaking", "looked at"])
async def test_a_tap_keeps_what_they_began_as_it_fell_asleep(phones, when):
    phone = await falls_asleep(phones, DECK)
    phone.deck.words.append("mitä odottaa")
    phone.mind.answers.append("Ei mitään.")
    asked = len(phone.mind.asked)
    looked, called = asyncio.Event(), phone.deck.called

    async def looks(pcm):
        await looked.wait()
        return await called(pcm)

    phone.deck.called = looks
    await phone.sound(1, 0.9)
    if when == "looked at":
        await phone.sound(0.45)
    phone.talk.post("listen")
    await phone.settle()
    if when == "speaking":
        await phone.sound(0.45)
    looked.set()
    await phone.settle()
    assert phone.said == ["Ei mitään."] and len(phone.mind.asked) == asked + 1
    assert len(phone.of("awake")) == 1 and len(phone.deck.heard) == 1


@pytest.mark.parametrize("speaks", [False, True])
async def test_a_deck_update_waits_for_words_begun_as_it_falls_asleep(phones, monkeypatch, speaks):
    """It hands over once a talk has fallen asleep, and so cut off just these words."""
    phone = await falls_asleep(phones, DECK)
    monkeypatch.setattr(routes_voice, "_talks", {"deck": phone.talk})

    def goes_on():
        """Whether the update goes on now, by the supervisor's own wait."""
        waits = []
        asks = {b"T": routes_voice.awake, b"P": routes_voice.mid_phrase}
        update = SimpleNamespace(
            talk_timeout_s=60,
            phrase_timeout_s=60,
            _send_worker_command=lambda _old, ask: ask.lower() if asks[ask]() else b"n",
            _stop=SimpleNamespace(wait=lambda _s: waits.append(1) or True),
        )
        WebSupervisor._wait_for_a_pause(update, SimpleNamespace(pid=1))
        return not waits

    assert not goes_on()  # they may be about to speak
    await phone.sound(1.5)
    assert not goes_on()
    if speaks:
        phone.deck.gate.clear()
        phone.deck.words.append("")
        await phone.sound(3, 0.9)
        assert not goes_on()
        await phone.sound(0.45)
        assert phone.deck.heard and not goes_on()  # its words are being made out
        phone.deck.gate.set()
        await phone.settle()
    else:
        await phone.sound(1.6)
    assert phone.talk.ear.resting and goes_on()
    await phone.sound(1, 0.9)  # the room, not for it
    assert goes_on()


async def test_its_name_as_it_falls_asleep_wakes_it_as_ever(phones):
    phone = await falls_asleep(phones, DECK)
    phone.deck.names.append((True, True))
    await phone.ask("Hei Jarvis, mitä odottaa", "Ei mitään.")
    assert phone.said == ["Ei mitään."] and phone.mind.asked[-1].words == "mitä odottaa"
    assert len(phone.of("awake")) == 1 and len(phone.deck.heard) == 1


async def test_a_tap_wakes_it(phone):
    await rests(phone)
    phone.talk.post("listen")
    await phone.ask("mitä kuuluu", "Hyvää.")
    assert phone.of("awake") == [{"type": "awake", "beep": True}] and phone.said == ["Hyvää."]


async def test_a_press_stops_it_wakes_it_and_holds_what_is_on_its_way(phones):
    class Requests(Part):
        def __init__(self):
            self.told = []

        def speech(self, frame):
            self.told.append("speech")

        def unheard(self, frame, *_why):
            self.told.append("unheard")

    requests = Requests()
    phone = await phones(parts=[requests]).call()  # it greets
    phone.got.clear()
    phone.talk.post("press")
    await phone.settle()
    assert [m["type"] for m in phone.got if m["type"] in ("stop", "awake")] == ["stop", "awake"]
    assert phone.of("awake") == [{"type": "awake", "beep": True}]
    assert not [line for line in phone.talk.mouth.lines if line.state in ("out", "waiting")]
    assert requests.told == ["speech", "unheard"]

    await rests(phone)
    phone.got.clear()
    phone.talk.post("press")
    await phone.settle()
    assert not phone.talk.ear.resting and phone.of("awake") == [{"type": "awake", "beep": True}]


async def test_the_kitchen_starts_resting_answers_anyone_and_reads_no_facts(phones):
    phone = await phones(place=KITCHEN).call()
    assert phone.talk.ear.resting and not phone.said and not phone.mind.asked
    phone.talk.post("press")
    phone.mind.answers[:] = ["Pariisi."]
    await phone.speak({"text": "mikä on Ranskan pääkaupunki", "owner": False})
    assert phone.said == ["Pariisi."] and phone.mind.asked[0].facts is None


async def test_its_name_wakes_it_and_the_rest_of_the_breath_is_answered(phone):
    await rests(phone)
    phone.deck.names += [(True, False), (True, True)]
    await phone.sound(1, 0.9)
    await phone.sound(0.5)
    assert phone.of("awake") and not phone.deck.heard
    await rests(phone)
    await phone.ask({"segments": [{"text": "Hei Charvis, mitä odottaa?"}]}, "Ei mitään.")
    assert phone.mind.asked[-1].words == "mitä odottaa?" and phone.said == ["Ei mitään."]


async def test_its_name_right_as_it_rests_has_the_quiet_before_it(phone):
    await rests(phone)
    sent = []

    async def called(pcm):
        sent.append(len(pcm) / 32000)
        return True, False

    phone.deck.called = called
    await phone.sound(0.6, 0.9)
    await phone.sound(0.5)
    assert phone.of("awake") and sent[0] > 0.6 + 0.4 + 1


async def test_a_television_does_not_keep_it_awake(phone):
    await phone.quiet(7)
    for _ in range(12):
        await phone.sound(0.5, 0.9)
        phone.talk.post("tick")
        await phone.settle()
        if phone.talk.ear.resting:
            break
    await phone.sound(0.5)
    await phone.quiet(0.5)
    assert phone.talk.ear.resting


async def test_a_microphone_that_is_off_rests_by_the_clock(phone):
    phone.talk.post("mic_off")
    for _ in range(9):
        phone.time += 1
        phone.talk.post("tick")
    await phone.settle()
    assert phone.talk.ear.resting


# --- the line, and what fails


async def test_an_answer_the_line_cut_is_given_when_it_is_back(phone):
    await phone.ask("mitä on kesken", "Kaksi juttua.")
    await phone.hang_up()
    phone.mind.answers.append("Kaksi juttua siis.")
    await phone.call()
    assert phone.mind.asked[-1].words == "mitä on kesken"
    assert "Not heard: Kaksi juttua." in phone.mind.asked[-1].notes[0]
    assert phone.said[-1] == "Kaksi juttua siis."


async def test_words_the_line_cut_are_asked_for_again(phone):
    await phone.sound(1, 0.9)
    await phone.hang_up()
    await phone.call()
    await phone.quiet(1.5)
    assert phone.said == [DECK.again]


async def test_a_deck_update_waits_for_what_is_being_said(phone, monkeypatch):
    """A talk with no rest in two minutes was cut off in the middle of a sentence (#6536)."""
    monkeypatch.setattr(routes_voice, "_talks", {"deck": phone.talk})
    assert not routes_voice.mid_phrase()
    phone.deck.words.append("kirjoita se luonnos")
    phone.deck.gate.clear()
    gate = asyncio.Event()
    phone.mind.answers.append((gate, "Kirjoitan."))
    await phone.sound(0.07, 0.9)
    assert routes_voice.mid_phrase()  # they are just beginning
    await phone.sound(1, 0.9)
    assert routes_voice.mid_phrase()
    await phone.sound(0.45)
    assert not phone.talk.ear.speaking and routes_voice.mid_phrase()  # no words yet
    phone.deck.gate.set()
    await phone.settle()
    assert phone.of("you")[-1]["text"] == "kirjoita se luonnos"
    assert routes_voice.mid_phrase()  # and no answer
    gate.set()
    await phone.settle()
    assert phone.said == ["Kirjoitan."] and routes_voice.awake() and not routes_voice.mid_phrase()
    kept = read_file(phone.talk.timeline.path)["entries"]
    assert "kirjoita se luonnos" in [entry["text"] for entry in kept]
    await phone.play()
    await rests(phone)
    await phone.quiet(2)
    await phone.sound(1, 0.9)  # the room, not for it
    assert not routes_voice.mid_phrase()
    phone.talk.post("listen")
    await phone.sound(1, 0.9)
    assert routes_voice.mid_phrase()
    await phone.hang_up()
    assert not routes_voice.mid_phrase()


@pytest.mark.parametrize("spoken", [False, True])
async def test_words_an_update_cut_are_asked_for_again_by_the_next_process(phones, phone, spoken):
    phone.deck.gate.clear()
    await phone.sound(1, 0.9)
    if spoken:  # to its end, and its words are not back
        await phone.sound(0.45)
    await phone.hang_up()
    back = await phones(kept=read_file(phone.talk.timeline.path)).call()
    await back.quiet(1.5)
    assert back.said == [DECK.again]


async def test_a_new_process_goes_on_with_the_talk(phones, phone):
    await phone.ask("mitä on kesken", "Ei mitään.")
    await phone.play()
    await rests(phone)
    await phone.hang_up()
    path = phone.talk.timeline.path
    back = await phones(kept=read_file(path)).call()
    assert back.of("started")[0]["id"] == phone.talk.timeline.id
    assert back.of("resting") == [{"type": "resting", "beep": False}] and not back.said
    back.talk.post("listen")
    await back.ask("entä nyt", "Ei vieläkään.")
    assert back.mind.asked[0].so_far[-2:] == ("Owner: mitä on kesken", "You: Ei mitään.")
    # The old process may live on for a while: it never writes over the new one's talk.
    assert not phone.talk.timeline.save() and phone.talk.timeline.taken


async def test_the_speech_service_down_is_told_and_ends_the_talk(phone):
    phone.deck.down = True
    phone.deck.detectors[-1].close()
    await phone.settle()
    assert phone.got[-1]["type"] == "fallback" and phone.got[-1]["text"].startswith(DECK.fell)
    assert phone.talk.over.is_set() and phone.mind.closed


async def test_a_line_whose_sound_failed_is_made_again(phone):
    failed = [SpeechFailed("busy")]

    async def say(text):
        if failed:
            raise failed.pop()
        return b"RIFF"

    phone.deck.say = say
    await phone.ask("mitä on kesken", "Eka. Toka.")
    assert phone.said == ["Eka.", "Toka."]


async def test_the_quick_model_gets_one_more_try(phone):
    phone.mind.answers.append(None)
    await phone.ask("mitä on kesken", "Ei mitään.")
    assert phone.said == ["Ei mitään."] and phone.mind.asked[-1].words == "mitä on kesken"
    phone.mind.answers += [None, None]
    await phone.play()
    await phone.speak("entä nyt")
    assert phone.of("fallback")[0]["text"] == f"{DECK.fell} {talks.UNANSWERED}"


# --- quiet, measured in sound


def test_quiet_counts_only_sound_that_came_and_was_judged():
    ear = Ear()
    now = 0.0

    def hear(seconds, chance=0.0, judged=True):
        nonlocal now
        events = []
        for _ in range(round(seconds / 0.032)):
            now += 0.032
            ear.sound(bytes(1024), now)
            if judged:
                events += ear.judged(chance, over=False)
        return events

    hear(1)
    since = ear.received
    hear(1.2, judged=False)
    assert ear.quiet(since) == 0  # it came, but nobody has judged it
    for _ in range(ear.received - ear.done):
        ear.judged(0.0, over=False)
    assert ear.quiet(since) == pytest.approx(1.2, abs=0.04)
    phrase = [event for event in [*hear(0.5, 0.9), *hear(0.5)] if isinstance(event, Phrase)][0]
    assert phrase.frame > since and ear.quiet(since) is None  # its words are not back
    ear.heard(phrase.frame)
    assert ear.quiet(ear.received) == 0
    # The microphone stalls: no quiet, and after two seconds of ticks a gap.
    since, events = ear.received, []
    for _ in range(20):
        now += 0.25
        events += ear.tick(now, idle=False)
    assert len(events) == 1 and not events[0].speaking
    hear(2)
    assert ear.quiet(since) is None and ear.quiet(ear.received - 10) is not None


# --- a part


async def test_a_part_hears_of_everything_and_can_take_it(phones):
    class Taker(Part):
        def __init__(self):
            self.seen = []

        def speech(self, frame):
            self.seen.append(("speech", frame))

        def heard(self, entry, frame):
            self.seen.append((entry.text, entry.more["frame"]))
            return entry.text == "joo"

        def written(self, wishes, entries, lines):
            for text in wishes:
                self.seen.append((text, [entry.text for entry in entries]))
                self.host.say("Joo, korjataan se.", "request:1")
            return bool(wishes)

        def played(self, line):
            self.seen.append(("played", line.source))

    part = Taker()
    phone = await phones(parts=[part]).call()
    await phone.play()
    await phone.ask("korjaa se", ">> Fix it")
    assert phone.said[-1] == "Joo, korjataan se." and phone.talk.answer is None
    await phone.play()
    ended = phone.talk.ear.received
    assert ("Fix it", ["korjaa se"]) in part.seen and part.seen[-1] == ("played", "request:1")
    asked = len(phone.mind.asked)
    await phone.speak("joo")
    assert part.seen[-1][0] == "joo" and part.seen[-1][1] > ended
    assert len(phone.mind.asked) == asked


# --- the quick model


def test_an_answer_is_read_sentence_by_sentence():
    assert pieces("Joo. Kaksi odo") == ([Sentence("Joo.")], "Kaksi odo")
    assert pieces("...", end=True) == ([], "")
    assert pieces(">> Fix the zoom. Now\nLoput", end=True) == (
        [Wish("Fix the zoom. Now"), Sentence("Loput")],
        "",
    )


STAND_IN = """
import json, sys, time
for line in sys.stdin:
    told = json.loads(line)
    if told["type"] != "user":
        continue
    text = told["message"]["content"]
    print("not json", flush=True)
    for piece in ("Kuulin", " sen. ", str(text.count("[FACTS]")), " kpl"):
        delta = {"type": "content_block_delta", "delta": {"text": piece}}
        print(json.dumps({"type": "stream_event", "event": delta}), flush=True)
    if "kaadu" in text:
        sys.exit(1)
    print(json.dumps({"type": "result"}), flush=True)
"""


async def test_the_process_is_told_facts_once_and_replaced_when_it_ends():
    starts = []

    async def start():
        starts.append(1)
        pipe = asyncio.subprocess.PIPE
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c", STAND_IN, stdin=pipe, stdout=pipe
        )

    async def ask(words):
        return [p.text async for p in mind.ask(Ask(words, facts=("RUNNING: 0",)))]

    mind = Mind(start)
    try:
        assert await ask("hei") == ["Kuulin sen.", "1 kpl"]
        assert await ask("hei") == ["Kuulin sen.", "0 kpl"]
        with pytest.raises(MindFailed):
            await ask("kaadu")
        assert await ask("hei") == ["Kuulin sen.", "1 kpl"] and len(starts) == 2
        stale = asyncio.create_task(ask("vanha"))
        await asyncio.sleep(0)
        mind.interrupt()
        assert await stale == [] and await ask("uusi") == ["Kuulin sen.", "0 kpl"]
    finally:
        await mind.close()


# --- the way in: the real routes, with stand-in models behind the speech service

ANSWERS = """
import json, sys
for line in sys.stdin:
    told = json.loads(line)
    if told["type"] != "user":
        continue
    text = told["message"]["content"]
    said = "Moikka!" if text.endswith("no question.]") else "Kuulin sen. Kerronko lisää?"
    if "The facts changed after" in text:  # read late on a busy host: nothing to put right
        said = "..."
    delta = {"type": "content_block_delta", "delta": {"text": said}}
    print(json.dumps({"type": "stream_event", "event": delta}), flush=True)
    print(json.dumps({"type": "result"}), flush=True)
"""


@pytest.fixture
def voice_deck(tmp_path, monkeypatch):
    """The app with a speech service: any loud sound is speech, and says "hei maailma"."""
    from test_composer_speech import _host_voice_app, _silent_wav, _speech_server, _wake_server

    monkeypatch.setattr(routes_voice, "_talks", {})
    monkeypatch.setattr(routes_voice, "_starting", asyncio.Lock())

    async def start_mind(_app, _prompt):
        pipe = asyncio.subprocess.PIPE
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c", ANSWERS, stdin=pipe, stdout=pipe
        )

    monkeypatch.setattr(routes_voice, "_start_mind", start_mind)
    app = _host_voice_app(tmp_path)
    app.state.config.voice.state_dir = str(tmp_path / "voice")
    speech = app.state.config.speech
    speech.socket, speech.wake_socket = str(tmp_path / "s.sock"), str(tmp_path / "w.sock")
    speech.wake_log_dir = str(tmp_path / "wake")
    server, waker = _speech_server(tmp_path / "s.sock"), _wake_server(tmp_path / "w.sock")
    server.line_s = 0.2
    monkeypatch.setattr(
        server.speech, "say", lambda *_args, **_kw: _silent_wav(server.line_s), raising=False
    )

    class Listener:
        rest = b""

        def __init__(self, far=False):
            pass

        def feed(self, audio):
            audio = self.rest + audio
            whole = len(audio) // 1024 * 1024
            self.rest = audio[whole:]
            chunks = [array.array("h", audio[at : at + 1024]) for at in range(0, whole, 1024)]
            return [0.9 if max(chunk) > 1000 else 0.0 for chunk in chunks]

    server.module.Listener = Listener
    yield app, server
    for one in (server, waker):
        one.shutdown()
        one.server_close()


@pytest.fixture
def fifteen_seconds():
    """A page that waits for a message which never comes would wait for ever."""

    def late(*_args):
        raise TimeoutError("the talk sent nothing for too long")

    before = signal.signal(signal.SIGALRM, late)
    signal.alarm(15)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


@pytest.mark.usefixtures("fifteen_seconds")
def test_the_route_runs_a_talk_and_only_a_tap_takes_it(voice_deck, tmp_path):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    app, server = voice_deck

    @contextlib.asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan
    url, seen = "/api/voice/live", []

    def until(page, kind):
        while (got := page.receive_json())["type"] != kind:
            seen.append(got["type"])
            assert got["type"] not in ("ended", "fallback"), got
        return got

    def plays(page):
        line = until(page, "say")
        assert line["wav"]
        page.send_json({"type": "played", "n": line["n"]})
        return line["text"]

    with TestClient(app) as client:
        assert "data-voice-start" in client.get("/voice").text
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(url, headers={"origin": "http://evil.test"}) as page:
                page.receive_json()
        with client.websocket_connect(url + "?place=moon") as page:
            assert page.receive_json()["type"] == "ended"
        with client.websocket_connect(url + "?mic=Pixel") as page:
            mine = until(page, "started")["id"]
            assert plays(page) == "Moikka!" and routes_voice.awake()
            if "listening" not in seen:  # the detector opens before or after the greeting
                until(page, "listening")
            page.send_text("nonsense")
            page.send_bytes(bytes(1024 * 10) + b"\x01\x60" * 512 * 30 + bytes(1024 * 13))
            assert until(page, "you")["text"] == "hei maailma"
            assert server.speech.owners[-1] == (True, "Pixel")
            assert [plays(page), plays(page)] == ["Kuulin sen.", "Kerronko lisää?"]
        with client.websocket_connect(f"{url}?resume={mine}") as page:
            assert until(page, "started")["id"] == mine  # its own page came back
            with client.websocket_connect(url) as other:  # a tap on another phone
                theirs = until(other, "started")["id"]
                assert until(page, "ended")["reason"] == "taken" and theirs != mine
                with client.websocket_connect(f"{url}?resume={mine}") as page:
                    assert page.receive_json() == {"type": "ended", "reason": "taken", "text": ""}
                until(other, "say")  # and the other one goes on
                other.send_json({"type": "end"})
                assert until(other, "ended")["reason"] == "stopped"
        for _ in range(100):  # the page is told just before the talk is put away
            if not routes_voice.awake():
                break
            time.sleep(0.02)
        assert not routes_voice.awake()
        path = tmp_path / "voice" / "deck.json"
        kept = json.loads(path.read_text())
        assert kept["id"] == theirs
        kept["state"]["untold"] = ["Edellinen pyyntö ei lähtenyt."]  # by a talk they tapped off
        path.write_text(json.dumps(kept))
        with client.websocket_connect(url) as page:
            assert [plays(page), plays(page)] == ["Moikka!", "Edellinen pyyntö ei lähtenyt."]
            before = routes_voice._talks["deck"].timeline.state["before"]
            assert before[1:-1] == ["You: Moikka! (cut off)"]  # the helper knows it
            page.send_json({"type": "end"})
        for _ in range(100):
            if not routes_voice.awake():
                break
            time.sleep(0.02)
        assert left(json.loads(path.read_text())) == []  # and it is said once
        app.state.config.speech.socket = ""
        with client.websocket_connect(url) as page:
            assert page.receive_json()["type"] == "fallback"
    folder = tmp_path / "voice"
    assert "Kuulin sen." in (folder / "log" / "deck.jsonl").read_text()


async def test_a_new_call_knows_the_one_that_ended_just_now(phones):
    """#6527: "what was I asked?", in a call begun right after one ended by accident."""
    said = [
        {"n": 1, "kind": "heard", "text": "Mitä nyt?", "state": "answered", "at": time.time()},
        {"n": 2, "kind": "request", "text": "Mitä nyt?", "state": "sent", "at": time.time()},
        {
            "n": 3,
            "kind": "said",
            "text": "Paina Merge-nappia.",
            "state": "cut",
            "at": time.time() - 60,
            "more": {"source": "reply:9"},
        },
    ]
    lines = ["Owner: Mitä nyt?", "Deck chat: Paina Merge-nappia. (cut off)"]
    before = routes_voice._before({"entries": said}, "Owner")
    assert before[1:-1] == lines
    said[-1]["at"] -= routes_voice.BEFORE_S
    assert routes_voice._before({"entries": said}, "Owner") == []
    phone = phones()
    phone.talk.timeline.state["before"] = before
    await phone.call()
    await phone.ask("mitä multa pyydettiin", "Merge-nappia.")
    assert phone.mind.asked[-1].so_far[: len(before)] == tuple(before)


@pytest.mark.usefixtures("fifteen_seconds")
def test_a_talk_ends_with_its_chat_and_a_page_that_starts_by_itself_takes_none(
    voice_deck, monkeypatch
):
    """The kitchen's way in: `chat_now` names the chat its tablet shows."""
    from fastapi import WebSocket
    from fastapi.testclient import TestClient

    app, _server = voice_deck
    monkeypatch.setattr(routes_voice, "CHAT_CHECK_S", 0.05)
    shown = {"chat": "monday"}

    @app.websocket("/kitchen")
    async def kitchen(websocket: WebSocket):
        await websocket.accept()
        await routes_voice.serve(websocket, KITCHEN, lambda: shown["chat"])

    # The files' catch-all takes every path that comes after it.
    app.router.routes.insert(0, app.router.routes.pop())

    @contextlib.asynccontextmanager
    async def no_lifespan(_app):
        yield

    app.router.lifespan_context = no_lifespan

    def until(page, kind):
        while (got := page.receive_json())["type"] != kind:
            assert got["type"] not in ("ended", "fallback"), got
        return got

    with TestClient(app) as client:
        with client.websocket_connect("/kitchen?auto=1") as tablet:
            first = until(tablet, "started")["id"]
            until(tablet, "resting")
            with client.websocket_connect("/kitchen?auto=1") as other:
                assert other.receive_json()["reason"] == "taken"  # it only opened the page
            tablet.send_json({"type": "press"})
            assert until(tablet, "awake")["beep"]  # the talk is the tablet's still
            shown["chat"] = None  # it cannot be told which chat it is: nothing changed
            time.sleep(0.15)
            shown["chat"] = "tuesday"
            assert until(tablet, "ended")["reason"] == "changed"
        with client.websocket_connect(f"/kitchen?auto=1&resume={first}") as tablet:
            second = until(tablet, "started")["id"]  # nothing of the old one goes on
        shown["chat"] = "wednesday"  # while its page is away
        with client.websocket_connect("/kitchen?auto=1") as tablet:
            third = until(tablet, "started")["id"]
            assert len({first, second, third}) == 3
            with client.websocket_connect("/kitchen") as other:  # a tap there takes it
                until(other, "started")
                assert until(tablet, "ended")["reason"] == "taken"
                other.send_json({"type": "end"})
                until(other, "ended")
        shown["chat"] = None
        with client.websocket_connect("/kitchen?auto=1") as tablet:
            assert tablet.receive_json()["reason"] == "no chat"


async def resting_kitchen(phones):
    phone = await phones(place=KITCHEN).call()
    assert phone.talk.ear.resting
    asked, called = [], phone.deck.called

    async def looks(pcm):
        asked.append(len(pcm) / hearing.FRAME_BYTES * hearing.FRAME_S)
        return await called(pcm)

    phone.deck.called = looks
    return phone, asked


async def test_the_kitchens_name_is_found_while_they_still_speak(phones):
    """At the end of a long sentence, or with a radio on, it came ten seconds late (#6365)."""
    phone, asked = await resting_kitchen(phones)
    phone.deck.names += [(False, False), (True, False)]
    phone.deck.words.append("Se oli hyvä. Alexa, soita se albumi kokonaan")
    phone.mind.answers = ["Soitan."]
    await phone.sound(0.8, 0.9)
    assert phone.talk.ear.resting and len(asked) == 1
    await phone.sound(0.64, 0.9)
    assert phone.of("awake") == [{"type": "awake", "beep": True}] and len(asked) == 2
    await phone.sound(6, 0.9)
    await phone.sound(0.45)
    assert len(asked) == 2 and phone.said == ["Soitan."]  # not looked for again at its end
    assert phone.mind.asked[-1].words == "soita se albumi kokonaan"


@pytest.mark.parametrize("after", [True, False])
async def test_the_kitchens_name_alone_wakes_and_a_short_word_after_it_counts(phones, after):
    phone, _ = await resting_kitchen(phones)
    phone.deck.names.append((True, after))
    phone.deck.words += ["Alexa, seis"] if after else []
    phone.mind.answers = ["Selvä."]
    await phone.sound(0.8, 0.9)
    await phone.sound(0.45)
    assert len(phone.of("awake")) == 1 and phone.said == (["Selvä."] if after else [])
    await phone.play()
    await phone.quiet(9)  # nothing is left being heard: it rests
    assert phone.talk.ear.resting and not phone.talk.timeline.of("heard", "open")


def nudges(phone):
    return [note for ask in phone.mind.asked for note in ask.notes if note in (NUDGE, CALLED)]


@pytest.mark.parametrize("breath", ["one", "two"])
async def test_the_first_words_after_the_kitchens_name_are_not_met_with_silence(phones, breath):
    """A misheard request was, twice over, and they had to call again (#6897)."""
    phone, _ = await resting_kitchen(phones)
    phone.mind.answers = ["...", "Imuroidaanko jotain?", "...", "..."]
    phone.deck.names.append((True, breath == "one"))
    if breath == "two":
        await phone.sound(0.8, 0.9)
        await phone.sound(0.45)
    await phone.speak("Alexa, vimuroidaan poltari" if breath == "one" else "vimuroidaan poltari")
    await phone.quiet(5)
    assert nudges(phone) == [CALLED] and phone.said == ["Imuroidaanko jotain?"]
    await phone.play()
    await phone.speak("mennään jo syömään")  # the room's own talk
    await phone.quiet(5)
    assert nudges(phone) == [CALLED, NUDGE] and len(phone.said) == 1


async def test_room_talk_after_an_answered_call_may_be_met_with_silence(phones):
    phone, _ = await resting_kitchen(phones)
    phone.deck.names.append((True, True))
    phone.mind.answers = ["Pariisi.", "...", "..."]
    await phone.speak("Alexa, mikä on Ranskan pääkaupunki")
    await phone.play()
    await phone.speak("mennään jo syömään")
    await phone.quiet(5)
    assert nudges(phone) == [NUDGE] and phone.said == ["Pariisi."]


@pytest.mark.parametrize("woken", ["tap", "just asleep", "tap after a call with no words"])
async def test_what_is_said_without_its_name_may_be_met_with_silence(phones, woken):
    if woken == "just asleep":
        phone = await falls_asleep(phones, KITCHEN)
    else:
        phone, _ = await resting_kitchen(phones)
        if "call" in woken:
            phone.deck.names.append((True, False))
            await phone.sound(0.8, 0.9)
            await phone.quiet(9)
            assert phone.talk.ear.resting
        phone.talk.post("press")
        await phone.settle()
    phone.mind.answers = ["...", "..."]
    await phone.speak("mennään jo syömään")
    await phone.quiet(5)
    assert nudges(phone) == [NUDGE] and not phone.said


async def test_the_decks_name_changes_nothing_in_its_silence(phone):
    await rests(phone)
    phone.deck.names.append((True, True))
    phone.mind.answers = ["...", "..."]
    await phone.speak({"segments": [{"text": "Hei Charvis, hmm"}]})
    await phone.quiet(5)
    assert nudges(phone) == [NUDGE]


@pytest.mark.parametrize("ends", ["fails", "tap", "gap"])
async def test_an_early_look_for_the_name_that_comes_to_nothing(phones, ends):
    phone, asked = await resting_kitchen(phones)
    gate, first = asyncio.Event(), phone.deck.called

    async def called(pcm):
        phone.deck.called = first  # only the first look is slow
        asked.append(0)
        await gate.wait()
        if ends == "fails":
            raise SpeechFailed("away")
        return True, True

    phone.deck.called = called
    phone.deck.words, phone.mind.answers = ["Alexa, mikä sää"], ["Sataa."]
    await phone.sound(0.8, 0.9)
    await phone.sound(1.5, 0.9)
    assert len(asked) == 1  # one look at a time
    if ends == "tap":
        phone.talk.post("press")
    elif ends == "gap":
        phone.talk.post("mic_off")
    gate.set()
    await phone.settle()
    assert len(phone.of("awake")) == (ends == "tap")
    if ends == "fails":
        phone.deck.names.append((True, True))
        await phone.sound(0.45)
        assert len(phone.of("awake")) == 1 and phone.said == ["Sataa."]


@pytest.mark.parametrize(
    "early, more, at_end, said",
    [
        ((True, False), 0, None, []),  # only the name
        ((True, True), 0, None, ["Sataa."]),
        ((True, False), 0.6, None, ["Sataa."]),  # the rest of it was said after that look
        ((False, False), 0, (True, True), ["Sataa."]),
        (None, 0, (True, True), ["Sataa."]),  # that look failed
        ((False, False), 0, (False, False), None),
        ((True, True), 0, "tap", []),  # what the room said before a tap is not for it
    ],
)
async def test_a_look_for_the_name_answered_after_the_phrase_counts(
    phones, early, more, at_end, said
):
    """ "Alexa" was heard in time and the answer came 0.3 s after the phrase: nobody woke."""
    phone, asked = await resting_kitchen(phones)
    gate, looks = asyncio.Event(), phone.deck.called

    async def called(pcm):
        phone.deck.called = looks  # only the first look is slow
        await gate.wait()
        if early is None:
            raise SpeechFailed("away")
        return early

    phone.deck.called = called
    phone.deck.words, phone.mind.answers = ["Alexa, mikä sää"], ["Sataa."]
    await phone.sound(0.8 + more, 0.9)
    await phone.sound(0.45)
    assert phone.talk.ear.resting and not asked  # the end's own look waits for that one
    if at_end == "tap":
        phone.talk.post("press")
        await phone.settle()
    elif at_end:
        phone.deck.names.append(at_end)
    gate.set()
    await phone.settle()
    assert len(asked) == isinstance(at_end, tuple)
    assert len(phone.of("awake")) == (said is not None) and phone.said == (said or [])
    assert len(phone.deck.heard) == bool(said)


async def test_the_owners_name_for_it_is_looked_for_once_a_phrase_is_over(phone):
    await phone.quiet(9)
    assert phone.talk.ear.resting
    phone.deck.names.append((True, False))
    await phone.sound(3, 0.9)
    assert phone.deck.names
    await phone.sound(0.45)
    assert not phone.deck.names and phone.of("awake")


@pytest.mark.parametrize(
    "place, peak, sent",
    [(KITCHEN, 1000, 4000), (KITCHEN, 10000, 22937), (KITCHEN, 30000, 30000), (DECK, 1000, 1000)],
)
async def test_the_kitchen_hears_from_across_the_room_and_anyone(monkeypatch, place, peak, sent):
    """A quiet phrase is raised for its name and its words, and kept as it was heard."""
    got, kept, names, opened = [], [], [], []

    def loudest(wav):
        return max(map(abs, array.array("h", wav[44:])))

    async def forward(_ws, _path, content=b"", **_kw):
        got.append(loudest(content))
        return SimpleNamespace(json=lambda: {"text": "Moi"})

    async def keep(_ws, wav, *_rest):
        kept.append(loudest(wav))

    async def check(_ws, word, wav, threshold=None):
        names.append((word, loudest(wav), threshold))
        return True, False

    async def opens(socket, far=False):
        opened.append((socket, far))

    speech = SimpleNamespace(socket="s", wake_socket="w")
    monkeypatch.setattr(routes_voice, "get_config", lambda _ws: SimpleNamespace(speech=speech))
    monkeypatch.setattr(routes_voice, "_forward", forward)
    monkeypatch.setattr(routes_voice, "_keep_phrase", keep)
    monkeypatch.setattr(routes_voice, "wake_check", check)
    monkeypatch.setattr(routes_voice, "_mic", lambda _ws: "")
    monkeypatch.setattr(routes_voice.DetectorStream, "open", opens)
    ports = routes_voice.DeckPorts(SimpleNamespace(app=None), place)
    pcm = array.array("h", [0, peak, -peak, 0] * 200).tobytes()
    await ports.hear(pcm)
    assert await ports.called(pcm) == (True, False)
    await ports.open_detector()
    await asyncio.sleep(0)
    far = place is KITCHEN
    assert abs(got[0] - sent) <= 1 and kept == [peak] and opened == [("s", far)]
    assert names == [(place.wake, got[0], 0.5 if far else None)]


@pytest.mark.parametrize("place, chat", [(DECK, ""), (KITCHEN, "chat-1")])
async def test_the_deck_knows_which_chat_a_talk_is_in(voice_deck, monkeypatch, place, chat):
    """Its own messages there ask for a spoken Finnish answer, and a question box is turned
    down (`voice_mode_on`), from the talk's start to whatever end it has. No page needs to
    listen to the chat's topic: the new chat page does not (#6947)."""
    from starlette.datastructures import QueryParams

    from agentdeck import voice_lines
    from agentdeck.voice_lines import DECK_NEWS_LINE_FI, VOICE_LINE_FI, deck_line
    from agentdeck.web.work_view import voice_mode_on

    app, _server = voice_deck
    state = app.state.app_state
    legs, woken = ["codex:test:sid"], []
    monkeypatch.setattr(state, "sessions", {legs[0]: state.sessions[legs[0]]})
    monkeypatch.setattr(state, "chat_identity_key", lambda _key, *_: "chat-1")
    monkeypatch.setattr(
        routes_voice.meta_chat, "deck_chat_session_key", lambda *_args: legs[-1] if legs else None
    )
    monkeypatch.setattr(routes_voice, "_wake_chat", lambda _ws, key: woken.append(key))
    page = SimpleNamespace(app=app, query_params=QueryParams(""), headers={}, url=None)

    def line():
        return deck_line(
            "work-notice-wake:7",
            "AgentDeck: a Work sent you a notice.",
            voice_on=voice_mode_on(state, ("chat-1", legs[-1])),
            deck_chat=place is DECK,
            language="fi",
            too_long=lambda _text: False,
        )

    wanted = DECK_NEWS_LINE_FI if place is DECK else VOICE_LINE_FI
    assert line() == ""
    first = await routes_voice._talk(page, place, chat)
    assert line() == wanted and woken == legs
    assert first.save()
    second = await routes_voice._talk(page, place, chat)  # another page takes it
    assert first.over.is_set() and line() == wanted
    # It knows since when nothing was read aloud (#6502), also after a web restart.
    since = first.timeline.state["upto"][2]
    assert since and second.ports.away[0] == since < second.ports.away[1]
    assert list(second.ports.away) == read_file(second.timeline.path)["state"]["away"]
    legs.append("codex:test:next")  # the chat goes on in another session
    state.sessions = {legs[-1]: state.sessions[legs[0]]}
    second.ports._chat_key()
    assert list(voice_lines.voice_on) == [legs[-1]] and line() == wanted
    assert woken == [legs[0], *legs]
    await second.end("stopped")
    assert line() == "" and not voice_lines.voice_on
    second.ports._chat_key()  # what was still on its way
    assert line() == ""
    third = await routes_voice._talk(page, place, chat)
    assert line() == wanted
    third.post("fail", reason="error")
    await asyncio.wait_for(third.over.wait(), 15)
    assert line() == ""
    kept, state.sessions = state.sessions, {}
    found, legs[:] = list(legs), []
    last = await routes_voice._talk(page, place, chat)  # the chat is not known yet
    assert not voice_lines.voice_on
    state.sessions, legs[:] = kept, found
    last.ports._chat_key()
    assert line() == wanted
    await last.end("stopped")


async def test_a_chats_voice_log_shows_its_talks_and_what_the_old_voice_mode_saved(voice_deck):
    import httpx

    from agentdeck import voice_log

    app, _server = voice_deck
    key, folder = "codex:test:sid", app.state.config.voice.state_path
    old = voice_log.LOG_DIR / f"{quote(key, safe='')}.jsonl"
    old.write_text(
        "".join(
            json.dumps(line) + "\n"
            for line in (
                {"at": 1.0, "heard": "Fix the log in bag.", "outcome": "answered", "say": "On it."},
                {
                    "at": 2.0,
                    "heard": "Check it.",
                    "outcome": "answered",
                    "say": "Not said.",
                    "held": True,
                },
                {"at": 3.0, "timing_for": "h", "timing": {"words": 1400}},
            )
        )
        + "half a li"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
        voice_log.save(folder, key, {"heard": "Mitä kuuluu?", "reply": "Hyvää."})
        voice_log.save(folder, key, {"dropped": "Garden.", "why": "echo"})
        note = {"follow": "f", "sent": "Moi, moi.", "how": "refused", "why": "no chat"}
        voice_log.save(folder, key, note)
        row = {"reply": "🔊 Lista.", "left_out": ["Lista."], "checked": False, "why": "corrected"}
        voice_log.save(folder, key, row)
        voice_log.save(folder, "codex:test:other", {"heard": "Toinen."})
        page = (await client.get(f"/sessions/{key}/voice-log")).text
        chat = (await client.get(f"/sessions/{key}")).text
    order = ["corrected", "Not read", "refused no chat", "Moi, moi.", "not sent: echo", "Garden."]
    order += ["Mitä kuuluu?", "Hyvää.", "Check it.", "On it."]
    places = [page.index(text) for text in order]
    assert places == sorted(places) and page.count("voice-log-phrase") == 6
    assert "Not said." not in page and "Toinen." not in page
    assert f"/sessions/{key}/voice-log" in chat


@shipped("src/agentdeck/kiosk.py")
async def test_no_page_loads_the_old_voice_programs(tmp_path):
    import httpx
    from test_voice_page import DECK as DECK_PAGE
    from test_voice_page import OTHER, _deck_app

    from agentdeck import kiosk

    app = _deck_app(tmp_path)
    key = "codex:test:sid"
    app.state.app_state.sessions[key].owned_role = kiosk.LOCKED_ROLE
    app.state.kiosk = SimpleNamespace(
        kiosks={"keittio": SimpleNamespace(quiet="21:00-07:00")},
        current=lambda name: {"key": key, "chat": "chat-1"},
    )
    new = ("/static/voice.js", "/static/voice/voice_mode.js", "data-voice-live")
    old = ("/static/voice_mode.js", "/static/voice_talk.js", "data-voice-button")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for url in (DECK_PAGE, OTHER, "/kiosk/keittio"):
            page = (await client.get(url)).text
            assert not any(name in page for name in old), url
            assert ("data-voice-live" in page) is (url != OTHER), url
        page = (await client.get(DECK_PAGE)).text
        assert all(name in page for name in new)
        for path in ("/api/voice/talk", "/api/voice/warm", "/api/voice/answer", *old[:2]):
            assert (await client.post(path, json={})).status_code in (404, 405), path
