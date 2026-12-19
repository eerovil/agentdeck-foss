"""Voice mode's fast agent (#3444): it answers at once and passes the message on.

By the owner's decisions on #3444, voice mode runs two agents. The chat itself (the
slow agent) does the work and knows nothing of this one. The fast agent talks as if
it were the chat: every phrase heard goes to it first, it writes a short sentence at
once ("Starting on the login bug."), said only if the chat stays quiet, and the page
sends its cleaned-up version of the phrase to the chat through the composer's own
Send. It fixes words speech
recognition misheard and drops only what is plainly not meant for the agent (noise,
a stray "thanks for watching"). The chat shows only the cleaned-up text. The chat's
replies are still heard through their own 🔊 paragraph, as before.

The fast agent's memory is only what was said by voice: the person's words, its own
answers, and the chat's 🔊 lines the page read aloud, which the page passes along
with the next phrase. It is one Haiku process per chat, kept open between phrases
(``claude -p`` with stream-json in and out), so each answer reads the conversation
so far from the prompt cache and costs about a second once warm (measured 0.8-1.4 s).
When a turn misses its timeout the process is closed, and the next phrase starts a
fresh one, given the voice conversation so far, which this module keeps — every
phrase heard, answered or not, and the 🔊 lines sent with it. Voice mode turning
off, ``IDLE_S`` without a phrase, a fourth chat needing one (``MAX_AGENTS``) and a
web restart close the process and forget that conversation too, by the owner's
decision on #3444: after a quiet spell a fresh start is fine, and the words still
reach the chat unchanged; only the fast agent's fixes lose their context.

The page asks as soon as a phrase's words come back, before its one-second send wait
(#3765), and throws the answer away when more words join the phrase. Its next ask, the
whole phrase, names the thrown-away one (``drop``): its lines leave the history, and a
process that answered it is told that answer was never spoken. The process keeps the
turn in its own transcript; closing it would cost a fresh start (about 1 s).

The page asks for the process (``warm``) when voice mode turns on and while each
phrase is transcribed, so a phrase rarely waits for one to start: the first saved
conversations (#3507) showed a fresh process at 2.5 s against 1.5 s warm, most of
them after a web restart. Haiku itself takes 1-2 s of that.

What it says is a bare acknowledgement that may name the topic but never promises an
action or states content, which the chat's own 🔊 reply would then say again
(#3507). Its instructions carry the owner's words (``WORDS``), the projects the deck
knows and the chat's title, so it can tell "Agent Dick" was AgentDeck.

No Claude account with room, a failure or a timeout means no answer: the page sends
the words as heard.

Words that plainly stop mid-thought get a third line, ``MORE`` (#3934): the page then
sends nothing, listens on with the words kept and waits up to 6 s of quiet for the
rest, rather than sending half a thought at a pause. It is dropped on noise and on
the way back to the deck chat, which send nothing.

Its SAY line is no longer spoken at once (#3799): the chat usually says the same in
its own 🔊 note, so the owner heard it twice. The page holds it, and when the chat
says nothing aloud for 5 s after a send while it works, it asks ``narrate``: the
same process is told the steps the agent took since the person last spoke (its tool
calls and what it wrote, from the transcript) and says in one sentence what the agent
is doing. A last call with no result after it is told as still running, and for how long,
so it is said to go on rather than to start (#3806). With nothing from that, the page
says the held SAY line, or its own "Got it, working on it.". While the agent keeps
working, every 30 s with nothing said asks again, and with nothing new the page says
"Still working on it.". Each
narration is saved in the voice log too, and the page reports which lines it really
said (``spoken``), so the log can tell a proposed line from one heard.

Every phrase is also saved, one JSON line per phrase in a file per chat under
``LOG_DIR`` (#3475), so the owner can read back how well the fast agent works: the
words heard, the 🔊 lines it was given, its reply as written, what it said and
proposed to send, and whether it timed out or failed. The page then reports what it
really sent under the phrase's ``id`` (``sent``): a send by hand meanwhile, an edit
or a disabled Send changes it. It also reports how long after the end of speech the
words came back, the send went and the first voice was heard (``timed``, #3765).
Since #4360 those are a voice turn's every step the page can see — the host's speech
model, the wait for more words, the fast agent, the Send press, the chat's answer
landing and its voice starting — and the host adds two it reads from the chat's own
transcript: how long the agent took to take the message (``agent``: the deck handing it
over, and a Claude process started cold when it was not running) and to write its first
words back (``answer``). ``/sessions/{key}/voice-log`` shows them per phrase, split into
parts, with the median and the slowest of the recent ones. The saved file is only read
back; the fast agent's memory is still the one above.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import statistics
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from . import guess, guess_cli, meta_chat
from .models import Account

log = logging.getLogger(__name__)

MODEL = "haiku"
# A phrase the fast agent has not answered by then goes to the chat as heard.
TURN_TIMEOUT_S = 6.0
IDLE_S = 15 * 60
# Each one is a CLI process on the host that runs every deck-owned agent.
MAX_AGENTS = 3
# The voice conversation a fresh process is given, newest last.
HISTORY_LINES = 40
MAX_HEARD_CHARS = 2000
MAX_ALOUD_CHARS = 1200
MAX_SAY_CHARS = 300
# A cleaned-up phrase this far from the words heard was reworded, not corrected.
MIN_RELAY_SHARE = 0.5
MAX_RELAY_SHARE = 1.5
NONE = "NONE"
# The saved voice conversations, one file per chat; past the size, the older half goes.
LOG_DIR = Path("~/.local/share/agentdeck/voice-log")
MAX_LOG_BYTES = 2 * 1024 * 1024
# The page's measured waits for a phrase (#3765, #4360), in ms from the end of speech,
# but ``stt``: how long of ``words`` the host's speech model took.
TIMINGS = ("words", "stt", "sent", "pressed", "shown", "voice")
# The host's, from the chat's transcript (#4360): the Send report to the person's
# message in it, and that to the agent's first words.
HOST_TIMINGS = ("agent", "answer")
# Why the page held a reply it could have read while it was being written (#4543):
# a reading already going, someone talking, a fast-helper line, a question box, or
# voice mode resting. Such a phrase waited on purpose and stays out of the summary.
WAITED = ("speaking", "talking", "relaying", "question", "resting")
# The parts such a wait lengthens, left out of the summary for it.
WAITED_PARTS = ("Voice made", "Total")
# How a phrase's words were made, or why it had no early pass, as the page says
# beside its waits (#4540), and how the voice log names each.
EARLY_WAYS = {
    "early": "early pass",
    "checked": "early pass, tail checked",
    "tail": "heard whole: speech after the early pass",
    "failed": "heard whole: early pass or tail check failed",
    "question": "no early pass: question box",
    "other": "no early pass: not a message",
    "cap": "no early pass: phrase too long",
    "noise": "no early pass: noise after the words",
    "cut": "no early pass: cut short",
}
MAX_TIMING_MS = 120_000
# A transcript line is stamped a moment apart from the deck's clock reading of a send.
SENT_CLOCK_SLACK_S = 2.0
# The recent timed phrases the voice log's median and slowest are of.
TIMED_SUMMARY = 20
# How a phrase fared: answered, or why the words went to the chat as heard.
ANSWERED, TIMED_OUT, FAILED, NO_ACCOUNT, ENDED = (
    "answered",
    "timed out",
    "failed",
    "no account",
    "ended",
)

SYSTEM_PROMPT = """\
You are the voice of a coding agent, talking with the person it works for while they \
are away from the screen. Speak as that agent, in the first person. Another process \
does the actual work: you never do it, never say it is done, and never answer \
questions about the work yourself.

Each message gives you what speech recognition heard the person say, and sometimes \
what the agent said aloud since. Answer with two lines, or three with MORE:
SAY: one short spoken acknowledgement, {say_language}. You may name what \
it is about in a few words, such as "The login bug, got it." or "Passing that on." \
Never promise or describe an action, never say what you or the agent will do, and \
never give an answer, plan or opinion: the agent's own reply says all that. Vary the \
wording, and do not open with "Okay" or other filler. No code, file paths or links.
RELAY: their words with speech-recognition mistakes fixed, using the conversation and \
the words below to tell what they meant. Change only words that were clearly \
misheard; keep everything else exactly as heard, in the language heard. Write NONE \
only when it is plainly not speech meant for the agent: noise, a stray "thanks for \
watching", a half word. Then write "SAY:" with nothing after it. A one-word answer \
such as "juu", "joo", "yes", "no" or "ei" is never NONE, and a lone "you" right after \
the agent asked a question is the Finnish "juu".
Words in "[unsure: …]" are words speech recognition itself doubted. Copy each such \
part into RELAY exactly as heard, brackets included, so the agent can ask what was \
meant; never fix or drop it, and never write NONE for a phrase with one.
When the words plainly stop in the middle of a thought, so the person is surely about \
to go on (a sentence cut off after "että", "ja", "koska" or "and", or "there are three \
options" with none of them named yet), add a third line with only MORE. A finished \
sentence, a question or a command never gets it.

Never add, guess or promise anything beyond what was heard.

A message that starts "Agent working quietly" is not the person: the agent has said \
nothing aloud for a while and the person is waiting, and it lists what the agent did \
since they last spoke. Answer it with one line only: SAY: one short spoken sentence, \
in the first person and {say_language}, saying what you are doing now, such as \
"I'm reading the voice mode code." or "Running the tests now." Base it only on those \
steps, say it plainly, and do not repeat what you or the agent already said aloud. \
Write "SAY:" with nothing after it when the steps tell nothing new. A step marked \
still running, or one you already said aloud, goes on: say it continues, such as \
"Still waiting for the tests." or "Odotan edelleen.", never as if it were starting.

{back}Words this person often uses, which speech recognition mishears: {words}. A word that \
makes no sense where it was heard but sounds like one of these is that word: "Agent \
Dick" is AgentDeck, "high go" is Haiku, "Xing Xiong" is sing song, "Finish" said of \
a language is Finnish.\
{title}"""
# In any chat but the deck chat, the way back to it (#3816): the fast agent spots the ask
# and the page opens the deck chat, without sending the words to the chat it is in.
BACK = "BACK"
# The fast agent's third line for words that stop mid-thought (#3934).
MORE = "MORE"
BACK_RULE = """\
When the person asks to go back to the deck chat, in any words or language ("back to \
the deck chat", "go to deck chat", "takaisin deck chattiin"), answer with the one line \
BACK and nothing else. Only an ask to move there is BACK, never a message about the \
deck chat.

"""
# The owner's own words (#3507); the projects the deck knows and the chat's title
# are added to them when a process starts.
WORDS = (
    "AgentDeck",
    "Deckhand",
    "Work",
    "Works",
    "poller",
    "Claude",
    "Codex",
    "Haiku",
    "Sonnet",
    "Opus",
    "Jarvis",
    "Whisper",
    "Parakeet",
    "sing song",
    "Finnish",
    "voice mode",
    "spec-only",
    "pull request",
    "MuseScore",
)
MAX_PROJECT_WORDS = 30
# A spoken line opening with this filler loses it (#3507): heard every time, it grates.
_FILLER = re.compile(r"^(?:okay|ok)\b[\s,.!-]*", re.IGNORECASE)
# A phrase of only these words is a real answer, never noise, however the fast
# agent took it (#3521). Sounds such as "uh-huh" and "mm" are not here: the owner
# never answers with them.
ANSWER_WORDS = frozenset("juu joo jep jees kyllä ei en yes yeah yep yup no nope".split())
MAX_ANSWER_WORDS = 3
# Speech recognition writes the owner's Finnish "juu" as these: they are never
# dropped either, and right after a question they go on as "Juu.".
MISHEARD_JUU = frozenset({"you", "jo", "yo"})


# Words Whisper doubted, as the page marks them (#3817): kept as heard all the way to
# the chat, which can then ask what was meant.
UNSURE = re.compile(r"\[unsure: ([^\]]*)\]")


# A phrase the fast agent calls noise goes to the chat anyway when it holds a request
# or a question (#4542, word rule from #4535): a stray message costs less than a lost
# request, so the check leans to sending.
_FI_QUESTION = frozenset(
    "mikä mitä mitkä mikset miksi miten missä mistä mihin milloin kuka kenen keneltä "
    "kuinka kumpi millainen millaisia montako paljonko entä entäs minkä millä mille "
    "miltä missäs kenelle ketä".split()
)
_FI_ASK = frozenset(
    "kerro kerropa katso katsopa katopas näytä laita tee avaa lisää tarkista etsi hae "
    "sammuta soita lue kirjoita poista korjaa vaihda jatka lopeta siirrä mene anna "
    "voisitko voitaisiin pitäisi pitäis haluan haluaisin tarvitsen".split()
)
# The question ending -ko/-kö (+ -han/-hän, -s, -pa): "voitko", "onko", "meneekö".
_FI_KO = re.compile(r"[^\W\d_]{2,}(?:ko|kö)(?:han|hän|s|pa)?")
_NOT_KO = frozenset({"jako", "tikko", "mikko", "kakko", "kokko", "sukko", "rako"})
# The "let's" form: "katsotaan", "tehdään", "jätetään".
# A doubled-consonant ending takes a short stem: "mennään", "tullaan".
_FI_LETS = re.compile(
    r"[^\W\d_]{3,}(?:taan|tään|daan|dään)|[^\W\d_]{2,}(?:llaan|llään|nnaan|nnään|rraan|rrään)"
)
# A goodbye, not an ask.
_NOT_LETS = frozenset({"nähdään"})
_EN_ASK = re.compile(
    r"\b(?:can|could|would|will|do|did|have)\s+you\b|\bplease\b|\blet'?s(?:\W+\w+){2}"
    r"|\b(?:tell|show|give)\s+me\b"
    # A question opening the phrase, maybe after one lead-in word ("So what now").
    r"|^\W*(?:(?:so|but|ok|okay|well|and)\W+)?(?:what|how|why|when|where|who|which"
    r"|is|are|does|should|can\s+we|shall\s+we)\b",
    re.IGNORECASE,
)
# Speech recognition's well-known hallucinations on silence ("Please like, share and
# subscribe.", "Thanks for watching."): whole clauses of these words holding a core
# word are taken out before the check where they open or end the phrase, so they
# alone ask nothing. A clause with any other word is never cut into, since "please"
# and "subscribe" are real ask words too ("Please subscribe me to the newsletter").
_HALLUCINATION_WORDS = frozenset(
    "please like comment share and subscribe don t dont forget to hit the my our this"
    " channel bell notification notifications button thanks thank you so much for"
    " watching".split()
)
_HALLUCINATION_CORE = frozenset({"subscribe", "channel", "watching", "bell"})
_WAKE_NAMES = frozenset({"jarvis", "alexa", "hey"})
_WAKE = re.compile(r"\b(?:jarvis|alexa)\b", re.IGNORECASE)
# Not a request but the agent's own voice heard back: this many words or more, and
# this share of them in its last lines said aloud.
ECHO_MIN_WORDS = 6
ECHO_SHARE = 0.8
ECHO_LINES = 4


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_]+", text.casefold())


# Where clauses end: punctuation, and quote marks but not an apostrophe inside a word.
_CLAUSE_END = re.compile(r"([,;:.!?…\"“”«»‘]|(?<![^\W\d_])['’]|['’](?![^\W\d_]))")


def _without_hallucinations(heard: str) -> str:
    """The phrase with hallucination clauses taken out of its start and its end."""
    parts = _CLAUSE_END.split(heard)
    clauses = range(0, len(parts), 2)

    def run(order: Iterable[int]) -> list[int]:
        taken = []
        for i in order:
            words = _words(parts[i])
            if not all(w in _HALLUCINATION_WORDS or w in _WAKE_NAMES for w in words):
                break
            taken.append(i)
        words = [w for i in taken for w in _words(parts[i])]
        return taken if any(w in _HALLUCINATION_CORE for w in words) else []

    for i in {*run(clauses), *run(reversed(clauses))}:
        parts[i] = " " + " ".join(w for w in _words(parts[i]) if w in _WAKE_NAMES) + " "
    return "".join(parts)


def request(heard: str) -> bool:
    """Whether a phrase holds a Finnish or English request or question."""
    heard = _without_hallucinations(heard)
    words = _words(heard)
    if _WAKE.search(heard) and len(_words(_WAKE.sub(" ", heard))) >= 2:
        return True
    for word in words:
        if word in _FI_QUESTION or word in _FI_ASK:
            return True
        if re.sub(r"(?:han|hän)$", "", word) in _FI_QUESTION:
            return True
        if word not in _NOT_KO and _FI_KO.fullmatch(word):
            return True
        if word not in _NOT_LETS and _FI_LETS.fullmatch(word):
            return True
    return bool(_EN_ASK.search(heard))


def echo(heard: str, said: list[str]) -> bool:
    """Whether a phrase is mostly the agent's own last lines said aloud, heard back."""
    words = _words(heard)
    spoken = set(_words(" ".join(said[-ECHO_LINES:])))
    return len(words) >= ECHO_MIN_WORDS and sum(w in spoken for w in words) >= (
        ECHO_SHARE * len(words)
    )


# How the voice conversation's history marks a line the agent's chat had read aloud, and
# the fast agent's own lines: its answer, said if the chat stays quiet, and its
# narration of the quiet agent's work. Both are proposals the page may never speak.
ALOUD = "Agent said aloud: "
SAID, NARRATED_HEAD = "You: ", "You, while it worked: "


# What the agent did since the person last spoke, as the fast agent is told it (#3799).
MAX_STEPS = 12
MAX_STEP_CHARS = 160
QUIET = "Agent working quietly for {seconds} seconds. What it did since the person last spoke:"
NARRATED = "narrated"


@dataclass(frozen=True)
class Answer:
    """What to say now, and what to send the chat (None: send nothing)."""

    say: str
    relay: str | None
    # The person asked to go back to the deck chat (#3816): nothing is sent or said.
    back: bool = False
    # The words stop mid-thought (#3934): the page waits a little for the rest.
    more: bool = False
    # Called noise, but sent as heard: it holds a request or a question (#4542).
    rescued: bool = False


@dataclass
class _Agent:
    key: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    proc: asyncio.subprocess.Process | None = None
    history: list[str] = field(default_factory=list)
    used: float = field(default_factory=time.monotonic)
    # Closes it ``IDLE_S`` after its last phrase, whether or not another one comes.
    timer: asyncio.TimerHandle | None = None
    # Forgotten (voice mode off, idle, evicted): a process started for it after
    # that is closed at once rather than left running untracked.
    gone: bool = False
    # The process has not been given a phrase yet, so the next one carries the past.
    new: bool = True
    # The last phrase asked and how many lines it added to ``history``, taken out
    # again when the page throws its answer away (#3765).
    last_id: str = ""
    last_lines: int = 0
    # Its process was told the way back to the deck chat (#3816).
    back: bool = False
    # The lines really said aloud, newest last, for the echo guard (#4542): the chat's
    # read aloud, and the fast agent's own once the page reports it spoke them.
    # Known limit, accepted by the owner (#4542): the page reports a line when it starts
    # to read it, before the sound plays, and the fallback line twice, so a line never
    # heard can count. It only matters for a 6+ word phrase repeating 80 % of one.
    voiced: list[str] = field(default_factory=list)
    # How many of them the last phrase added, taken out with its answer (#3765).
    last_voiced: int = 0


_agents: dict[str, _Agent] = {}
# Idle closes under way, kept so they are not collected before they finish.
_closing: set[asyncio.Task] = set()
# Each voice mode spell the page has ended, newest last: a ``warm`` for one of them
# arrived after its ``end`` and starts nothing (#3510 review).
_ended_runs: dict[str, None] = {}
MAX_ENDED_RUNS = 100
# Chats whose page has voice mode on, by the key the page sent, each with its voice
# mode spells still on, one per tab (#3875): the deck's own messages to them ask for a
# spoken answer too. Kept apart from ``_agents``, which an idle fast agent leaves; a
# web restart forgets it until the page's next ``warm``.
_voice_on: dict[str, set[str]] = {}


def voice_on_keys() -> tuple[str, ...]:
    """The chats whose page has voice mode on, as the keys their pages sent."""
    return tuple(_voice_on)


def system_prompt(projects=(), title: str = "", finnish: bool = False, back: bool = False) -> str:
    """The instructions with the owner's words, ``projects`` and the chat's ``title``.

    ``finnish``: the owner always speaks Finnish, English words mixed in (#3525), so
    the acknowledgement is always Finnish. ``back``: a chat other than the deck chat,
    which the person can ask to leave for the deck chat (#3816)."""
    words = dict.fromkeys((*WORDS, *list(projects)[:MAX_PROJECT_WORDS]))
    title = _clip(title, 200)
    return SYSTEM_PROMPT.format(
        back=BACK_RULE if back else "",
        words=", ".join(words),
        say_language="in Finnish" if finnish else "in the language they spoke",
        title=f"\n\nThe chat you speak for is titled: {title}" if title else "",
    )


def fast_command(binary: str, prompt: str | None = None) -> list[str]:
    """One Haiku process that takes phrase after phrase on stdin, with nothing loaded."""
    return [
        binary,
        "-p",
        "--model",
        MODEL,
        "--tools",
        "",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--system-prompt",
        prompt or system_prompt(),
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]


async def start_process(
    account: Account, prompt: str | None = None
) -> asyncio.subprocess.Process | None:
    """A fresh fast-agent process on ``account``, or None when it cannot start."""
    binary = shutil.which("claude")
    if binary is None:
        log.info("voice agent skipped: claude is not on PATH")
        return None
    try:
        return await asyncio.create_subprocess_exec(
            *fast_command(binary, prompt),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd="/",
            env=guess_cli._guess_env(account),
            limit=4 * 1024 * 1024,
        )
    except OSError as exc:
        log.info("voice agent skipped: %s", exc)
        return None


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


UNSPOKEN = (
    "Your last answer was never spoken: the person went on talking. Below is all they "
    "said; answer it as one."
)


def message(
    heard: str, aloud: list[str], history: list[str] | None = None, unspoken: bool = False
) -> str:
    """One phrase as the fast agent is told it; a fresh process also gets the past.
    ``unspoken``: its last answer was thrown away, as more words joined (#3765)."""
    parts = []
    if history:
        parts.append("Earlier in this voice conversation:\n" + "\n".join(history))
    if unspoken:
        parts.append(UNSPOKEN)
    if aloud:
        parts.append("Said aloud by the agent since:\n" + "\n".join(aloud))
    parts.append(f"Heard: {heard}")
    return "\n\n".join(parts)


def parse(
    reply: str,
    heard: str,
    question: bool = False,
    back: bool = False,
    said: list[str] | None = None,
) -> Answer:
    """The two lines of a reply. A missing or reworded RELAY sends the words heard;
    a short yes or no is always sent, a lone "you" after a ``question`` as "Juu.".
    ``back``: a BACK line is the ask to go back to the deck chat (#3816).
    A phrase with doubted words reaches the chat as heard, marks and all, whatever the
    reply: never as a guessed "Juu.", a jump to the deck chat or noise (#3817).
    A phrase called noise that holds a request or a question is sent as heard too,
    unless it is mostly the agent's own lines in ``said`` heard back (#4542)."""
    more = any(line.strip().strip(".").upper() == MORE for line in reply.splitlines())
    answer = _parse_short(reply, heard, question, back)
    if answer.relay is None and not answer.back and request(heard) and not echo(heard, said or []):
        answer = Answer(answer.say, heard, rescued=True)
    # Noise and a jump send nothing, so nothing waits for more of them.
    return replace(answer, more=True) if more and answer.relay is not None else answer


def _parse_short(reply: str, heard: str, question: bool, back: bool) -> Answer:
    if UNSURE.search(heard):
        return _parse(reply, heard)
    if back and any(line.strip().strip(".").upper() == BACK for line in reply.splitlines()):
        return Answer("", None, back=True)
    answer = _parse(reply, heard)
    words = set(re.findall(r"[^\W\d_]+", heard.casefold()))
    short = 0 < len(re.findall(r"[^\W\d_]+", heard)) <= MAX_ANSWER_WORDS
    if short and question and words <= MISHEARD_JUU:
        return Answer(answer.say, "Juu.")
    if short and words <= ANSWER_WORDS | MISHEARD_JUU and answer.relay is None:
        return Answer(answer.say, heard)
    return answer


def _parse(reply: str, heard: str) -> Answer:
    say, relay = "", None
    found = False
    for line in reply.splitlines():
        head, _, rest = line.strip().partition(":")
        if head.strip().upper() == "SAY":
            say = _clip(rest.strip().strip("\"'“”"), MAX_SAY_CHARS)
            unfilled = _FILLER.sub("", say)
            if unfilled:
                say = unfilled[0].upper() + unfilled[1:]
            # "(no reply)" and the like are stage directions, not words to speak.
            if say.startswith(("(", "[")):
                say = ""
        elif head.strip().upper() == "RELAY":
            found = True
            relay = rest.strip().strip("\"'“”") or None
    if not found:
        return Answer(say, heard)
    if relay is not None and relay.upper().rstrip(".") == NONE:
        # Someone who said "none" meant it; noise gets no answer either.
        if heard.upper().rstrip(".") == NONE:
            return Answer(say, heard)
        # Doubted words are marked, never dropped: the agent asks what was meant (#3817).
        if UNSURE.search(heard):
            return Answer(say, heard)
        return Answer("", None)
    if relay is None:
        return Answer(say, heard)
    if not MIN_RELAY_SHARE * len(heard) <= len(relay) <= MAX_RELAY_SHARE * len(heard) + 20:
        return Answer(say, heard)
    # A doubted part fixed or dropped would reach the chat as a sure guess (#3817).
    if UNSURE.findall(relay) != UNSURE.findall(heard):
        return Answer(say, heard)
    return Answer(say, relay)


async def _ask(proc: asyncio.subprocess.Process, text: str) -> str | None:
    """One turn: the phrase in, the result's text out."""
    line = {"type": "user", "message": {"role": "user", "content": text}}
    proc.stdin.write((json.dumps(line) + "\n").encode())
    await proc.stdin.drain()
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            return None
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            if event.get("is_error"):
                return None
            usage = event.get("usage") or {}
            log.info(
                "voice agent turn: %s ms, cache read %s, write %s",
                event.get("duration_ms"),
                usage.get("cache_read_input_tokens"),
                usage.get("cache_creation_input_tokens"),
            )
            return str(event.get("result") or "")


async def _close(agent: _Agent) -> None:
    proc, agent.proc = agent.proc, None
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def _forget(agent: _Agent) -> None:
    """``agent`` gone: its timer, its process and its memory."""
    agent.gone = True
    if agent.timer is not None:
        agent.timer.cancel()
        agent.timer = None
    if _agents.get(agent.key) is agent:
        _agents.pop(agent.key)
    await _close(agent)


def _idle(agent: _Agent) -> None:
    """The idle timer fired: close ``agent``, unless a phrase is being answered."""
    agent.timer = None
    if _agents.get(agent.key) is not agent:
        return
    if agent.lock.locked():
        _arm(agent)
        return
    task = asyncio.get_running_loop().create_task(_forget(agent))
    _closing.add(task)
    task.add_done_callback(_closing.discard)


def _arm(agent: _Agent) -> None:
    if agent.timer is not None:
        agent.timer.cancel()
    agent.timer = asyncio.get_running_loop().call_later(IDLE_S, _idle, agent)


async def _tidy(keep: str) -> None:
    """Close the least recently used agents past ``MAX_AGENTS``."""
    while len(_agents) > MAX_AGENTS:
        oldest = min((a for a in _agents.values() if a.key != keep), key=lambda a: a.used)
        await _forget(oldest)


async def heard(
    app,
    key: str,
    text: str,
    aloud: list[str],
    phrase_id: str = "",
    run: str = "",
    drop: str = "",
) -> Answer | None:
    """The fast agent's answer to ``text`` heard in chat ``key``, or None for none:
    also for a phrase of a voice mode spell (``run``) already ended. ``drop`` names
    the phrase asked before whose answer the page threw away (#3765)."""
    text = _clip(text, MAX_HEARD_CHARS)
    if not text or (run and run in _ended_runs):
        return None
    aloud = [str(line) for line in aloud if str(line or "").strip()]
    agent = _agents.setdefault(key, _Agent(key))
    # Before clipping, which can cut a long line's closing question mark.
    question = _asked(agent, aloud)
    aloud = [_clip(line, MAX_ALOUD_CHARS) for line in aloud]
    agent.used = time.monotonic()
    _arm(agent)
    await _tidy(key)
    # Waiting on a start ``warm`` began is part of the wait the person hears.
    started = time.monotonic()
    async with agent.lock:
        # The thrown-away ask ran first, under this lock: its lines are the last ones.
        dropped = bool(drop) and drop == agent.last_id and agent.last_lines > 0
        if dropped:
            del agent.history[-agent.last_lines :]
            # The page sends the thrown-away ask's lines read aloud again.
            del agent.voiced[len(agent.voiced) - agent.last_voiced :]
        agent.last_id, agent.last_lines, agent.last_voiced = "", 0, 0
        fresh = not _running(agent)
        answer, outcome, reply = await _turn(app, agent, text, aloud, question, dropped)
        await asyncio.to_thread(
            _save,
            key,
            {
                "at": time.time(),
                "id": phrase_id,
                "heard": text,
                "aloud": aloud,
                "outcome": outcome,
                "reply": reply,
                "say": answer.say if answer else None,
                **({"more": True} if answer is not None and answer.more else {}),
                # Counted a month on, to narrow a word that sends noise (#4542).
                **({"rescued": True} if answer is not None and answer.rescued else {}),
                "relay": answer.relay if answer else text,
                **({"back": True} if answer is not None and answer.back else {}),
                "fresh": fresh,
                "ms": round((time.monotonic() - started) * 1000),
                # Its line is said only if the chat stays quiet (#3799).
                "held": True,
                **({"replaces": drop} if dropped else {}),
            },
        )
        if agent.gone:
            # Forgotten while this turn ran, its process maybe started meanwhile.
            await _close(agent)
        # Every phrase heard is the voice conversation, answered or not: the page
        # sent it to the chat either way, and a fresh process needs it for what follows.
        agent.voiced = (agent.voiced + aloud)[-ECHO_LINES:]
        agent.last_voiced = min(len(aloud), len(agent.voiced))
        added = [ALOUD + line for line in aloud]
        added.append(f"Person: {text}")
        if answer is not None and answer.say:
            added.append(SAID + answer.say)
        agent.history = (agent.history + added)[-HISTORY_LINES:]
        if phrase_id:
            agent.last_id, agent.last_lines = phrase_id, min(len(added), len(agent.history))
        return answer


def talk_on(key: str, run: str) -> None:
    """The voice conversation is on in chat ``key`` (#5767): the deck's own messages to it
    ask for a spoken answer, as in voice mode. It has its own talker, so no fast agent
    starts; ``talk_off`` takes it off."""
    _voice_on.setdefault(key, set()).add(run)


def talk_off(key: str, run: str) -> None:
    """That conversation ended. Voice mode on another tab of the chat, or the one this page
    changes to, keeps its fast agent, which ``end`` would take."""
    spells = _voice_on.get(key, set())
    spells.discard(run)
    if not spells:
        _voice_on.pop(key, None)


async def warm(app, key: str, run: str = "") -> None:
    """Voice mode is listening in chat ``key``: start its fast agent now, so a phrase
    does not wait for a process to start (#3507). A web restart closes it and forgets
    that voice mode is on, and the page asks again as its event stream reopens (#5009)
    and with its next phrase, while that phrase is transcribed. ``run``
    names the voice mode spell; one already ended starts nothing."""
    if run and run in _ended_runs:
        return
    _voice_on.setdefault(key, set()).add(run)
    agent = _agents.setdefault(key, _Agent(key))
    agent.used = time.monotonic()
    _arm(agent)
    await _tidy(key)
    if agent.lock.locked():
        return  # a phrase is being answered, or a start is under way
    async with agent.lock:
        if not _running(agent) and await _start(app, agent) == ENDED:
            await _close(agent)


def steps(events, now: datetime | None = None) -> list[str]:
    """What the agent did since the person's last message, oldest first: its tool
    calls and what it wrote, from the chat's transcript ``events`` (#3799). A last
    tool call with no result after it yet is marked as still running, with how long
    it has run by ``now`` (#3806): told only the step, the fast agent described a
    40-second wait 30 s into it as just starting."""
    since = []
    # The last step, while it is a tool call with no result after it. Results carry no
    # call id, so with calls in parallel any result clears it: one may be the last
    # call's, and a step said to run on after it ended is worse than one not said to.
    last_call = None
    for event in events:
        if event.role == "user" and not event.subagent and not event.queued:
            since, last_call = [], None
            continue
        if event.subagent or event.failed:
            continue
        if event.role == "tool" and not event.tool_name:
            last_call = None
            continue
        if event.tool_name:
            name = event.tool_display_name or event.tool_name
            summary = event.tool_summary or ""
            since.append(_clip(f"{name}: {summary}" if summary else name, MAX_STEP_CHARS))
            last_call = None if event.role == "system" else event
        elif event.role == "assistant" and (event.text or "").strip():
            since.append(_clip(f"Wrote: {event.text}", MAX_STEP_CHARS))
            last_call = None
    since = since[-MAX_STEPS:]
    if since and last_call is not None:
        ran = ""
        if last_call.ts is not None:
            started = last_call.ts if last_call.ts.tzinfo else last_call.ts.replace(tzinfo=UTC)
            seconds = int(((now or datetime.now(UTC)) - started).total_seconds())
            ran = f" for {seconds} seconds" if seconds > 0 else ""
        since[-1] += f" (still running{ran}, no result yet)"
    return since


async def narrate(
    app,
    key: str,
    done: list[str],
    seconds: int,
    run: str = "",
    finnish: bool = False,
    narration_id: str = "",
) -> str | None:
    """What the fast agent says about the chat's quiet work (#3799): one sentence on
    what the agent is doing, from the steps it ``done``, or None for nothing to say.
    The page asks once the agent has been silent ``seconds`` after a send, and again
    after each long silence while it works. ``finnish``: the person's last message
    asked for Finnish."""
    if not done or (run and run in _ended_runs):
        return None
    agent = _agents.setdefault(key, _Agent(key))
    agent.used = time.monotonic()
    _arm(agent)
    await _tidy(key)
    started = time.monotonic()
    async with agent.lock:
        agent.last_id, agent.last_lines = "", 0
        fresh = not _running(agent)
        said, outcome, reply = await _narrate_turn(app, agent, done, seconds, finnish)
        await asyncio.to_thread(
            _save,
            key,
            {
                "at": time.time(),
                "id": narration_id,
                NARRATED: done,
                "quiet": seconds,
                "outcome": outcome,
                "reply": reply,
                "say": said,
                "fresh": fresh,
                "ms": round((time.monotonic() - started) * 1000),
            },
        )
        if agent.gone:
            await _close(agent)
        if said:
            agent.history = (agent.history + [NARRATED_HEAD + said])[-HISTORY_LINES:]
        return said or None


async def _narrate_turn(
    app, agent: _Agent, done: list[str], seconds: int, finnish: bool
) -> tuple[str, str, str | None]:
    if not _running(agent):
        why = await _start(app, agent)
        if why is not None:
            return "", why, None
    parts = []
    if agent.new and agent.history:
        parts.append("Earlier in this voice conversation:\n" + "\n".join(agent.history))
    parts.append(QUIET.format(seconds=seconds) + "\n" + "\n".join(f"- {step}" for step in done))
    parts.append(
        "Say it in Finnish." if finnish else "Say it in the language of their last message."
    )
    agent.new = False
    outcome = FAILED
    try:
        reply = await asyncio.wait_for(_ask(agent.proc, "\n\n".join(parts)), timeout=TURN_TIMEOUT_S)
    except TimeoutError:
        reply, outcome = None, TIMED_OUT
    except (OSError, ConnectionError):
        reply = None
    if reply is None:
        await _close(agent)
        return "", outcome, None
    return _parse(reply, "").say, ANSWERED, reply


def _running(agent: _Agent) -> bool:
    return agent.proc is not None and agent.proc.returncode is None


# Checks ``(app, key) -> bool`` that name a chat whose page must stay on that chat: a
# page that shows nothing else, for people who must not reach the rest of the deck.
# Such a chat is never offered the way back to the deck chat, and its fast agent is
# told no project names or chat title. Optional modules add theirs at import.
closed_chat_checks: list = []


def _closed(app, key: str) -> bool:
    for check in closed_chat_checks:
        try:
            if check(app, key):
                return True
        except Exception:  # noqa: BLE001 -- a broken check keeps the chat closed
            log.exception("closed-chat check failed for %s", key)
            return True
    return False


def _prompt(app, key: str, back: bool = False) -> str:
    """The instructions for chat ``key``: the projects the deck knows and its title, and
    with ``back`` the way back to the deck chat."""
    if _closed(app, key):
        finnish = app.state.config.speech.language == "fi"
        return system_prompt((), "", finnish=finnish, back=False)
    sessions = getattr(app.state.app_state, "sessions", None) or {}
    projects = sorted(
        {
            session.project_name
            for session in sessions.values()
            if session.project.authoritative and session.project_name
        }
    )
    session = sessions.get(key)
    title = session.display_title if session is not None else ""
    finnish = app.state.config.speech.language == "fi"
    return system_prompt(projects, title, finnish=finnish, back=back)


def _can_go_back(app, key: str) -> bool:
    """Whether chat ``key`` is not the deck chat while one exists (#3816)."""
    if _closed(app, key):
        return False
    state = app.state.app_state
    db = getattr(app.state, "db", None)
    return meta_chat.deck_chat_session_key(state, db) is not None and not meta_chat.is_deck_chat(
        state, db, key
    )


async def _start(app, agent: _Agent) -> str | None:
    """A process for ``agent``: None once started, else why not."""
    account = guess.guess_account(app.state.accounts, app.state.app_state.usage)
    if account is None:
        return NO_ACCOUNT
    agent.back = _can_go_back(app, agent.key)
    agent.proc = await start_process(account, _prompt(app, agent.key, agent.back))
    if agent.proc is None:
        return FAILED
    agent.new = True
    return ENDED if agent.gone else None


def _asked(agent: _Agent, aloud: list[str]) -> bool:
    """Whether the agent's last line read aloud was a question."""
    lines = aloud or [line for line in agent.history if line.startswith(ALOUD)][-1:]
    return bool(lines) and lines[-1].rstrip().endswith("?")


async def _turn(
    app, agent: _Agent, text: str, aloud: list[str], question: bool = False, dropped: bool = False
) -> tuple[Answer | None, str, str | None]:
    """The answer, how the phrase fared (``ANSWERED`` and the rest) and the raw reply.
    ``dropped``: the page threw the last answer away; a process that gave it is told."""
    if not _running(agent):
        why = await _start(app, agent)
        if why is not None:
            return None, why, None
    history = agent.history[-HISTORY_LINES:] if agent.new else None
    said = message(text, aloud, history, unspoken=dropped and not agent.new)
    agent.new = False
    outcome = FAILED
    try:
        reply = await asyncio.wait_for(_ask(agent.proc, said), timeout=TURN_TIMEOUT_S)
    except TimeoutError:
        reply, outcome = None, TIMED_OUT
    except (OSError, ConnectionError):
        reply = None
    if reply is None:
        # Its answer may still come; a fresh process is told the conversation instead.
        await _close(agent)
        return None, outcome, None
    said = agent.voiced + aloud
    return parse(reply, text, question, back=agent.back, said=said), ANSWERED, reply


def log_path(key: str) -> Path:
    return LOG_DIR.expanduser() / f"{quote(key, safe='')}.jsonl"


def _save(key: str, record: dict) -> None:
    """Add one phrase to chat ``key``'s saved voice conversation; never raises."""
    path = log_path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
        if path.stat().st_size > MAX_LOG_BYTES:
            lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            kept = path.with_suffix(".tmp")
            kept.write_text("".join(lines[len(lines) // 2 :]), encoding="utf-8")
            kept.replace(path)
    except OSError as exc:
        log.warning("voice log not saved for %s: %s", key, exc)


async def sent(key: str, phrase_id: str, text: str | None, how: str, to: str = "") -> None:
    """The page's report of what it really sent for phrase ``phrase_id``; ``to``, the
    chat it went to when that is not ``key``'s (the side chat, #4349, #4360)."""
    record = {"at": time.time(), "sent_for": phrase_id, "sent": text, "how": how}
    if to and to != key:
        record["to"] = to
    await asyncio.to_thread(_save, key, record)


async def dropped(key: str, phrase_id: str, text: str, why: str) -> None:
    """Words the page heard in chat ``key`` and let go of without sending, and why
    (#4825): an echo of the reading, talk without the wake word, the name misheard.
    Every final result is then either sent or saved here."""
    record = {"at": time.time(), "id": phrase_id, "dropped": text, "why": why}
    await asyncio.to_thread(_save, key, record)


MAX_PRESS_ROWS = 60
PRESS_FIELDS = ("source", "audio", "route")


async def pressed(key: str, rows: list) -> None:
    """AirPods press records for chat ``key`` (#5003): what the Android app saw of each
    key (the media session going on or off, a key received, dropped, passed on) and
    what the page did with it, so a press that started nothing shows where it was lost.
    ``at`` is the row's own time in milliseconds, kept when plausible."""
    now = time.time()
    records = []
    for row in rows[:MAX_PRESS_ROWS]:
        if not isinstance(row, dict) or not isinstance(row.get("what"), str):
            continue
        at = row.get("at")
        at = at / 1000 if isinstance(at, int | float) and abs(at / 1000 - now) < 86400 else now
        record = {"at": at, "press": str(row["what"])[:200]}
        for name in PRESS_FIELDS:
            if isinstance(row.get(name), str):
                record[name] = row[name][:200]
        if isinstance(row.get("n"), int) and not isinstance(row.get("n"), bool):
            record["n"] = row["n"]
        records.append(record)
    for record in records:
        await asyncio.to_thread(_save, key, record)


async def spoken(key: str, phrase_id: str, text: str) -> None:
    """The fast agent's line the page really said for ``phrase_id`` (#3799): it is held
    back until the chat stays quiet, so a line proposed is often never heard."""
    record = {"at": time.time(), "spoken_for": phrase_id, "spoken": text}
    await asyncio.to_thread(_save, key, record)
    agent = _agents.get(key)
    if agent is not None and text.strip():
        agent.voiced = (agent.voiced + [text])[-ECHO_LINES:]
        # Said after its phrase's ask, so no thrown-away answer can take it out.
        agent.last_voiced = 0


def _kept_timing(timing: dict, names) -> dict:
    return {
        name: round(value)
        for name, value in timing.items()
        if name in names
        and isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_TIMING_MS
    }


async def timed(key: str, phrase_id: str, timing: dict, host: dict | None = None) -> None:
    """The page's measured waits for phrase ``phrase_id`` (#3765, #4360): ms from the
    end of speech to each step, and ``host``'s from the chat's transcript (see
    ``host_waits``). Unknown keys go."""
    kept = _kept_timing(timing, TIMINGS)
    if kept:
        kept.update(_kept_timing(host or {}, HOST_TIMINGS))
        if timing.get("waited") in WAITED:
            kept["waited"] = timing["waited"]
        if isinstance(timing.get("early"), str) and timing["early"] in EARLY_WAYS:
            kept["early"] = timing["early"]
        # The answer was read from its draft, while the agent wrote it (#4543).
        if timing.get("draft") is True:
            kept["draft"] = True
        record = {"at": time.time(), "timing_for": phrase_id, "timing": kept}
        await asyncio.to_thread(_save, key, record)


def sent_reports(key: str, phrase_id: str) -> list[dict]:
    """The page's reports of what it sent in chat ``key`` up to and including
    ``phrase_id``'s, in send order: each ``{"at", "sent_for", "sent", "how"}`` and
    ``to`` when it went to the side chat (the last report of each phrase). Only the
    ones sent to the same chat, and recent enough that their answer could still have
    been taking lines when ``phrase_id``'s was sent; empty without its report."""
    try:
        lines = log_path(key).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    reports: dict[str, dict] = {}
    for line in lines:
        if '"sent_for": ' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(record, dict)
            and isinstance(record.get("sent_for"), str)
            and isinstance(record.get("at"), int | float)
        ):
            reports[record["sent_for"]] = record
    mine = reports.get(phrase_id)
    if mine is None:
        return []
    window = MAX_TIMING_MS / 1000 + SENT_CLOCK_SLACK_S
    ordered = []
    for record in reports.values():
        if record.get("to") == mine.get("to") and mine["at"] - window <= record["at"]:
            ordered.append(record)
        if record is mine:
            break
    return ordered


def _own_line(lines: list, start: int, sent_at: float, head: str) -> int | None:
    """The line the agent took in the phrase sent at ``sent_at`` with words ``head``:
    the first of the chat's timed ``lines`` from ``start`` on with its words, stamped
    no earlier than the send (less the clock slack) and within ``MAX_TIMING_MS`` of
    it, or None while there is none.

    A queued line (the CLI's enqueue behind a busy turn) is never the agent taking
    it, nor any phrase's line: every queued copy is passed over, as the page's
    ``phraseLine`` passes over ``data-queued`` rows, and the phrase's line is the
    later one the chat really took in (delivered into the open turn, or the real line
    once the turn ended). So two identical phrases queued together each wait for
    their own delivery, in order."""
    for index in range(start, len(lines)):
        at, event = lines[index]
        if event.role != "user" or event.queued or at < sent_at - SENT_CLOCK_SLACK_S:
            continue
        if at > sent_at + MAX_TIMING_MS / 1000:
            break
        parts = event.text_parts or (event.text or "",)
        if any(head in " ".join(part.split()) for part in parts):
            return index
    return None


def host_waits(events, reports: list[dict], phrase_id: str) -> dict:
    """How long the chat took over phrase ``phrase_id``, from its transcript
    ``events`` and the page's send ``reports`` (``sent_reports``, at the deck's clock)
    (#4360): ``agent``, ms until the agent took the message in — the deck handing it
    over, a Claude process started when none was running, a turn it waited behind —
    and ``answer``, ms from there to its first words. Either is left out when the
    transcript does not show it.

    One rule binds each sent phrase to its own turn, here and in the page's
    ``phraseLine`` (``voice_mode.js``): phrases in send order take the chat's lines in
    transcript order, each line one phrase's at most, and a queued copy is no
    phrase's line (``_own_line``). So the same
    question asked twice close together binds the second send to the second line,
    never to the first line or the first answer, which came before it was sent."""
    lines = []
    for event in events:
        if event.ts is None or event.subagent:
            continue
        at = (event.ts if event.ts.tzinfo else event.ts.replace(tzinfo=UTC)).timestamp()
        lines.append((at, event))
    start = 0
    for report in reports:
        sent = report.get("sent")
        head = " ".join(sent.split())[:40] if isinstance(sent, str) else ""
        taken = _own_line(lines, start, report["at"], head) if head else None
        if report.get("sent_for") != phrase_id:
            if taken is not None:
                start = taken + 1
            continue
        if taken is None:
            return {}
        asked = lines[taken][0]
        waits = {"agent": max(0.0, asked - report["at"]) * 1000}
        for at, event in lines[taken + 1 :]:
            if event.role == "assistant" and not event.failed and (event.text or "").strip():
                waits["answer"] = (at - asked) * 1000
                break
        return waits
    return {}


# The parts a timed phrase is shown in, in order: a label, and how it is worked out
# from the saved waits; None when the waits it needs were not measured.
def _between(later: str, earlier: str | None):
    def part(t: dict) -> int | None:
        if later not in t or (earlier and earlier not in t):
            return None
        return max(0, t[later] - (t[earlier] if earlier else 0))

    return part


def _to_page(t: dict) -> int | None:
    """The answer's way from the transcript to the page: what the page waited from its
    Send press to the answer, less the host's two parts of it."""
    if not all(name in t for name in ("pressed", "shown", "agent", "answer")):
        return None
    return max(0, t["shown"] - t["pressed"] - t["agent"] - t["answer"])


TIMING_PARTS = (
    ("Speech to words", _between("words", None)),
    ("of which speech model", lambda t: t.get("stt")),
    ("Wait for more words", _between("sent", "words")),
    ("Fast helper", _between("pressed", "sent")),
    ("Agent takes it", lambda t: t.get("agent")),
    ("Agent answers", lambda t: t.get("answer")),
    ("Answer to the page", _to_page),
    ("Voice made", _between("voice", "shown")),
    ("Total", _between("voice", None)),
    # An answer not read aloud (🎤 alone, or cut off) has no voice: its time ends on
    # the page.
    ("Total to the page", _between("shown", None)),
)


def timing_parts(timing: dict | None) -> list[tuple[str, int]]:
    """A phrase's saved waits as the parts of its time, in order, each in ms."""
    if not timing:
        return []
    parts = []
    for label, part in TIMING_PARTS:
        value = part(timing)
        if value is not None:
            parts.append((label, value))
    return parts


def early_summary(phrases: list[dict]) -> list[dict]:
    """How the recent timed phrases' words were made (#4540): per way, how many and
    their median from the end of speech to the words, most common first, over the
    phrases ``timing_summary`` counts."""
    timings = [p["timing"] for p in phrases if p.get("timing")]
    timings = [t for t in timings if "voice" in t or "shown" in t][:TIMED_SUMMARY]
    ways: dict[str, list[int]] = {}
    for timing in timings:
        way = timing.get("early")
        if way in EARLY_WAYS and isinstance(timing.get("words"), int):
            ways.setdefault(way, []).append(timing["words"])
    return [
        {"label": EARLY_WAYS[way], "count": len(words), "median": round(statistics.median(words))}
        for way, words in sorted(ways.items(), key=lambda item: -len(item[1]))
    ]


def timing_summary(phrases: list[dict]) -> list[dict]:
    """Each part's median and slowest over the newest ``TIMED_SUMMARY`` phrases whose
    answer reached the page, read aloud or not (``phrases`` newest first, as ``saved``
    gives them). A phrase whose reply voice mode held on purpose (``waited``, #4543)
    keeps its parts up to the page; its voice parts are left out, since that wait says
    nothing about how fast the way is."""
    timed_parts = []
    for p in phrases:
        if not p.get("timing"):
            continue
        parts = dict(timing_parts(p["timing"]))
        if p["timing"].get("waited"):
            for label in WAITED_PARTS:
                parts.pop(label, None)
        timed_parts.append(parts)
    timed_parts = [p for p in timed_parts if "Total" in p or "Total to the page" in p]
    timed_parts = timed_parts[:TIMED_SUMMARY]
    summary = []
    for label, _part in TIMING_PARTS:
        values = sorted(parts[label] for parts in timed_parts if label in parts)
        if values:
            summary.append(
                {
                    "label": label,
                    "median": round(statistics.median(values)),
                    "slowest": values[-1],
                    "count": len(values),
                }
            )
    return summary


def saved(keys) -> list[dict]:
    """Every saved phrase of the chats ``keys``, newest first, each with the page's
    report of what it sent as ``report`` (None when the page never said) and its
    measured waits as ``timing`` (None when not measured) and the line the page
    really said for it as ``spoken`` (None when it said none)."""
    records, reports, timings, spoken_lines = [], {}, {}, {}
    for key in keys:
        try:
            lines = log_path(key).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or not isinstance(record.get("at"), (int, float)):
                continue
            if record.get("sent_for"):
                reports[record["sent_for"]] = record
            elif record.get("timing_for") and isinstance(record.get("timing"), dict):
                # A phrase is timed when its answer reaches the page and again with its
                # voice, and the two requests can land in either order (#4360): every
                # wait either measured is kept, the newer line's value on a clash.
                timings[record["timing_for"]] = {
                    **timings.get(record["timing_for"], {}),
                    **record["timing"],
                }
            elif record.get("spoken_for"):
                spoken_lines[record["spoken_for"]] = record.get("spoken")
            elif any(name in record for name in ("heard", NARRATED, "dropped", "press")):
                records.append(record)
    for record in records:
        record["report"] = reports.get(record.get("id")) if record.get("id") else None
        record["timing"] = timings.get(record.get("id")) if record.get("id") else None
        record["spoken"] = spoken_lines.get(record.get("id")) if record.get("id") else None
    return sorted(records, key=lambda record: record["at"], reverse=True)


def has_saved(keys) -> bool:
    return any(log_path(key).is_file() for key in keys)


async def end(key: str, run: str = "") -> None:
    """Voice mode turned off in chat ``key``: its fast agent and memory go."""
    if run:
        _ended_runs[run] = None
        while len(_ended_runs) > MAX_ENDED_RUNS:
            _ended_runs.pop(next(iter(_ended_runs)))
    # Only the spell that ended: one on another tab of the chat stays on. An end with
    # no spell named ends them all.
    spells = _voice_on.get(key, set())
    if run:
        spells.discard(run)
    if not run or not spells:
        _voice_on.pop(key, None)
    agent = _agents.get(key)
    if agent is not None:
        await _forget(agent)
