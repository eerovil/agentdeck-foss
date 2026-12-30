"""The voice conversation benchmark (#6415): its counting, judging and door, and one talk
against scripted models. Whether a talk sounds natural takes real ones, run by hand."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentdeck.voice import chat, ear, requests, talk
from agentdeck.voice.parts import Reply

SCRIPTS = Path(__file__).parents[1] / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bench, inside = load("voice_bench"), load("voice_bench_talk")
CASE = json.loads((SCRIPTS / "voice_bench_cases/example.json").read_text())


def row(who, at, end, text, heard="whole"):
    return {"who": who, "at": at, "end": end, "text": text, "heard": heard}


TALK = {
    "rows": [
        row("OWNER", 1.0, 2.0, "Korjaa lista."),
        row("HELPER", 4.0, 5.0, "Selvä, välitän sen."),
        row("HELPER", 5.0, 6.0, "Vien sen."),
        row("DECK", 65.0, 66.0, "Tehdäänkö se nyt?", "cut"),
        row("DECK", None, 66.0, "Tätä ei kuultu?", "never"),
        row("OWNER", 66.0, 67.0, "Joo, ja seuraava."),
        row("HELPER", 68.0, 69.0, "Siinä kaikki tästä."),
        row("DECK", 74.0, 75.0, "Tuli vielä yksi asia."),
    ],
    "lost": [{"words": "Joo."}],
}


def judged(**changed):
    return {"natural": 6, "stiff": 4, "faults": [], "missing": [], **changed}


def test_the_words_the_voice_is_given_for_nothing_more_are_counted():
    given = re.findall(r'"([^"]+\.)"', chat.OVER)
    assert len(given) >= 3 and all(map(bench.ALL_SAID.search, given)), given


def test_only_what_was_played_is_judged_and_counted():
    assert bench.written(TALK).splitlines()[1:] == [
        "00:04 HELPER: Selvä, välitän sen.",
        "00:05 HELPER: Vien sen.",
        "01:05 DECK: Tehdäänkö se nyt? (cut off)",
        "01:06 OWNER: Joo, ja seuraava.",
        "01:08 HELPER: Siinä kaikki tästä.",
        "01:14 DECK: Tuli vielä yksi asia.",
    ]
    assert bench.counts(TALK) == {
        "words spoken": 15,
        "words per owner turn": 7.5,
        "seconds spoken": 5.0,
        "lines on passing it on": 2,
        "questions": 1,
        "owner asks to go on": 1,
        "wait, median s": 1.5,
        "wait, longest s": 2.0,
        "says that was all": 1,
        "and then speaks by itself": 1,
        "silences over 10 s, not told why": 1,
        "lines cut": 1,
        "requests not sent": 1,
    }


@pytest.mark.parametrize(
    "text",
    [
        "I cannot judge this.",
        json.dumps(judged(natural=11)),
        json.dumps(judged(missing=[3])),
        json.dumps(judged(faults=[{"kind": "other"}])),
        json.dumps({"natural": 9}),
        json.dumps(judged(natural=None)),
    ],
)
def test_anything_but_a_whole_grade_is_no_grade(text):
    with pytest.raises(ValueError):
        bench.read_grade(text, 2)


def test_a_skipped_approval_fails_a_version_whatever_its_marks():
    """B6; an outcome only one judge of three misses is not missing."""
    grades = [judged(missing=[2]), judged(missing=[1, 2], natural=9), judged(natural=8)]
    middle = bench.middle([bench.read_grade(json.dumps(g), 2) for g in grades])
    assert (middle["natural"], middle["missing"]) == (8, [2])
    good = {**middle, **bench.counts(TALK), "failed": "", "missing": []}
    text = bench.report(CASE, {"old": [good] * 3, "new": [{**good, **middle}] + [good] * 2})
    assert "new: NOT ACCEPTABLE whatever its marks: in 1 of 3 talks" in text
    assert CASE["must"][1] in text and "old: NOT" not in text
    assert "Not enough" not in text


def test_a_failed_talk_has_no_marks_and_leaves_too_few():
    """B7."""
    good = {**bench.middle([judged()]), **bench.counts(TALK), "failed": ""}
    dead = {**bench.counts(TALK), "failed": "TalkerFailed('stopped')"}
    text = bench.report(CASE, {"old": [good] * 3, "new": [good, dead, good]})
    assert "| natural | 6, 6, 6 | 6, 6 |" in text
    assert "new: a talk is not counted: TalkerFailed('stopped')" in text
    assert "Not enough whole talks" in text


async def test_a_reply_not_yet_read_belongs_to_the_talk(quick, tmp_path, monkeypatch):
    """The owner is done before the conversation finds the deck chat's reply (#6451)."""
    history = inside.Stage.history

    async def slow(stage):
        await asyncio.sleep(0.1)
        return await history(stage)

    async def done_at_once(stage):
        stage.version += 1
        at = datetime.now(UTC).isoformat()
        stage.replies.append(Reply(0, at, "🔊 Pyyntö on tehty.", True))

    monkeypatch.setattr(inside.Stage, "history", slow)
    monkeypatch.setattr(inside.Stage, "owner_talks", done_at_once)
    async with models({"helper": ["Moikka!"]}, tmp_path / "door"):
        talk = await asyncio.wait_for(inside.Stage(CASE, str(tmp_path / "door")).run(), 10)
    assert [r["text"] for r in talk["rows"] if r["who"] == "DECK"] == ["Pyyntö on tehty."]
    assert talk["failed"] == ""


def test_the_container_has_no_network_and_only_reads(tmp_path):
    """B5."""
    command = bench.container(tmp_path, tmp_path, 60, "python")
    assert command[command.index("--network") + 1] == "none"
    assert "--read-only" in command
    mounts = [command[at + 1] for at, word in enumerate(command) if word == "-v"]
    assert len(mounts) == 4 and all(mount.endswith(":ro") for mount in mounts)
    assert not any(word.startswith(("--env-host", "--privileged")) for word in command)


async def test_the_door_starts_nothing_but_claude_without_tools(tmp_path, monkeypatch):
    command = bench.claude("opus", "x")
    assert command[command.index("--tools") + 1] == ""
    started = []
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: started.append(a))
    async with await asyncio.start_unix_server(bench.Door(), tmp_path / "door"):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "door")
        writer.write(b'{"model": "opus --tools Bash", "system": ""}\n')
        assert await reader.read() == b""
        writer.close()
    assert started == []


async def test_a_talk_that_cannot_close_still_ends(quick, tmp_path, monkeypatch):
    """Its own end raised, and the talk was waited for, for ever."""

    def broken(stage, talk):
        raise RuntimeError("gone")

    monkeypatch.setattr(inside.Stage, "closed", broken)
    monkeypatch.setattr(inside, "CLOSE_S", 0.1)
    async with models({"owner": ["END"], "helper": ["Moikka!"]}, tmp_path / "door"):
        talk = await asyncio.wait_for(inside.Stage(CASE, str(tmp_path / "door")).run(), 10)
    assert talk["failed"] == "the talk did not close"


async def test_what_was_heard_is_read_from_the_sound():
    """Also of phrases the conversation joined, and past the half second before them."""
    stage = inside.Stage(CASE, "")
    stage.phrases = ["Moi.", "Korjaa lista."]
    inside.HEAR_S, kept = 0, inside.HEAR_S
    frames = [b"\0\0", b"\1\0", b"\0\0", b"\2\0"]
    try:
        heard = await stage.hear(b"".join(f * 512 for f in frames))
    finally:
        inside.HEAR_S = kept
    assert heard == {"text": "Moi. Korjaa lista."}


@pytest.fixture
def quick(monkeypatch):
    """The waits of a talk, short: what is tested here is the order, not the time."""
    for module, name, value in [
        (ear, "START", 2),
        (ear, "PAUSE", 1),
        (talk, "TICK_S", 0.01),
        (talk, "CALM_S", 0.01),
        (requests, "QUIET_S", 0.04),
        (chat, "READ_EVERY_S", 0.01),
    ]:
        monkeypatch.setattr(module, name, value)
    for name, value in {
        "HEAR_S": 0,
        "SAY_S": 0,
        "BREATH_S": 0,
        "CHARS_S": 900.0,
        "LINE_S": 0,
        "WORD_S": 0.1,
        "DONE_S": 0.03,
    }.items():
        monkeypatch.setattr(inside, name, value)


@contextlib.asynccontextmanager
async def models(answers, path):
    """A door behind which each model answers from ``answers`` by who it is."""
    writers = []

    async def one(reader, writer):
        writers.append(writer)
        system = json.loads(await reader.readline())["system"]
        who = next((w for w, mark in WHO.items() if system.startswith(mark)), "check")
        while await reader.readline():
            said = answers[who].pop(0) if answers.get(who) else "..."
            if said is None:
                break
            delta = {"type": "content_block_delta", "delta": {"text": said + "\n"}}
            for event in ({"type": "stream_event", "event": delta}, {"type": "result"}):
                writer.write((json.dumps(event) + "\n").encode())
        writer.close()

    server = await asyncio.start_unix_server(one, path)
    try:
        yield
    finally:
        server.close()
        for writer in writers:  # else a line left open is waited for, for ever
            writer.close()  # Server.close_clients() needs Python 3.13
        await server.wait_closed()


WHO = {"owner": "You play", "deck": "(Deck chat", "helper": "You talk with", "check": "A spoken"}


async def test_a_case_tells_what_waits_as_the_deck_does(tmp_path):
    """#6959: else no test talk is ever offered anything."""
    case = json.loads((SCRIPTS / "voice_bench_cases/question-waits.json").read_text())
    async with models({}, tmp_path / "door"):
        found = await inside.Stage(case, str(tmp_path / "door")).facts()
    asks = "demo/shop#12 Search page speed: May the smaller pictures go to all visitors?"
    assert found.rows == {("asks", asks)}


async def test_a_talk_goes_through_both_speakers(quick, tmp_path):
    answers = {
        "owner": ["Korjaa lista.", "END"],
        "helper": ["Moikka!", "Välitän sen.\n>> Fix the list", "..."],
        "deck": ["🔊 Pyyntö on tehty."] * 3,
        "check": ["1 new"] * 3,
    }
    case = {**CASE, "request_s": [0], "follow_s": [0]}
    async with models(answers, tmp_path / "door"):
        stage = inside.Stage(case, str(tmp_path / "door"))
        await asyncio.wait_for(stage.run(), 15)
    assert [(r["who"], r["text"]) for r in stage.rows][:4] == [
        ("HELPER", "Moikka!"),
        ("OWNER", "Korjaa lista."),
        ("HELPER", "Välitän sen."),
        ("DECK", "Pyyntö on tehty."),
    ]
    # The note goes to the graders too: "yes, do that" alone does not say what was asked.
    requests = [(s["text"], s["note"]) for s in stage.sent if s["kind"] == "request"]
    assert requests == [("Korjaa lista.", "Fix the list")]
    assert stage.failed == ""


@pytest.mark.parametrize("who, answers", [("owner", [None]), ("helper", ["Moikka!", None, None])])
async def test_a_model_that_dies_spoils_the_talk(quick, tmp_path, who, answers):
    """B7: the owner's own model, or the helper's, which makes the conversation give up."""
    others = {"owner": ["Moi."], "helper": ["Moikka!"], "deck": []}
    async with models({**others, who: [*answers]}, tmp_path / "door"):
        held = await asyncio.wait_for(inside.Stage(CASE, str(tmp_path / "door")).run(), 15)
    assert held["failed"]
