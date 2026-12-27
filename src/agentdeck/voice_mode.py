"""Voice mode's instruction line (#3401).

While a chat's voice mode is on, ``static/voice_mode.js`` adds this line to the end of
every message it sends, so the agent opens its reply with a paragraph the browser reads
aloud. The agent receives it as written; the chat view shows a 🎧 mark instead.

Before its first tool call the agent sends a short note starting "🔊", which the
browser reads while the agent works (#3407, #4544).

When the host's speech service heard the person speak Finnish (#3409), the page sends
``VOICE_LINE_FI`` instead, which also asks for the answer in Finnish, so the reply can
be read with the Finnish voice. It says that it overrides a standing rule to answer in
English, which the owner's own instruction files carry for typed messages and which
otherwise won over it (#3824), and that question boxes are in Finnish too: agents
read "answer" as their reply alone and still asked in English (#3884). The page lets
the words override the host's call, and reads each reply in the language its words are
in (#3417).

A message sent while the chat holds something the person has not heard (a reply that
arrived while they spoke, or a turn not started from their page, such as a wake) also
carries ``UNHEARD_LINE`` just before the instruction line, naming the last 🔊 line read
aloud to them, so a short "yes" is not taken as the answer to a question they never
heard (#3520). A finished turn's reply still unread when such a message goes is no
longer read (#3771), so the line once asked the agent to say again what they need of it;
agents then repeated whole replies and recaps, so it now asks to repeat only what truly
matters (a question waiting on them, a failure), and the page says how many sentences
of a reading cut off part-way were heard, so the agent can judge what was missed (#5139).
A spoken message that is only a yes or a no also carries
``SHORT_ANSWER_LINE``, asking the agent to confirm before acting on it. The chat view
hides both with the instruction line. With 🎧 off the page sends no instruction line
(#3540), so a short-answer line can be the last one, and it is hidden on its own.

The deck's own messages to a chat (a wake-on, a review verdict, "merged, check it live")
are not sent from the page, so they carried no line and were answered in English, which
the Finnish voice then read (#3875). While voice mode is on in that chat, they carry the
line too: ``deck_line`` picks it, Finnish for an owner who always speaks Finnish.
The web process keeps "voice mode is on" in memory only, so the page says it again
each time its event stream reopens: after a deploy, wake-ons came without the line
until the owner next spoke (#5009).

A question-box answer sent while 🎧 reads aloud carries ``ANSWER_LINE`` (or
``ANSWER_LINE_FI``) at the end of its last answer (#3876): it goes back inside the
agent's own turn, which otherwise carried on in silence. The page asks for it with the
form's ``voice_answer`` field and the deck adds it, so a typed or relayed answer stays
as given. It has no double quotes, which the CLI's answer envelope cannot hold.

Both lines allow 6 spoken sentences: the owner found 3 too few (#4115).

The person is listening, not reading, so voice mode has no question boxes (#4927, the
owner's pick): the line asks the agent to ask in its 🔊 paragraph, with numbered options
and a recommendation, and to act only on an explicit pick. A Claude chat that opens a
box anyway while its page has voice mode on has it turned down by the web process
(``ClaudeCodeProvider._deny_voice_questions``) with ``VOICE_QUESTION_DENIED``; a Codex
chat has only the line. The deck chat has its own line (``DECK_VOICE_LINE``), because the
owner does not want choices read aloud as numbers there (#6354): one plain question, usually
a yes or no to the recommendation. A box read aloud on its page takes an option's number or words;
other words are sent wrapped by ``free_answer``, so the agent hears they are no choice.

The spoken note comes before the first tool call of every turn, not only before work
of "more than about 5 seconds" (#4544): the agent guessing its own time often spoke only
after the first tool ran. The target on the phone is the first spoken words at 3.2 s
typical, 8.7 s for the slowest tenth (#4528).
"""

from __future__ import annotations

import re
from collections.abc import Callable

# Asking in speech, not in a question box (#4927): the person is listening, not reading.
_ASK_ALOUD = (
    " Do not use your question tool: ask in that paragraph, numbering the options and "
    "saying which you recommend, and act only on an explicit pick."
)
# The same in the deck chat (#6354): the owner finds numbered choices annoying to hear there.
_ASK_ALOUD_DECK = (
    " Do not use your question tool: ask one plain question in that paragraph, usually a yes "
    "or no to what you recommend. Say another choice in ordinary words only when it matters. "
    "Never number the choices or offer 'none of these'. Act only on an explicit pick; a plain "
    "yes to what you recommended is one."
)
# The line before #4927, as sent then.
_BEFORE_ASK_ALOUD = (
    '(Voice mode: before your first tool call, send one short sentence starting "🔊" '
    "saying what you are starting, then work. Open your final "
    'reply with one paragraph starting "🔊" — at most 6 short spoken sentences, no '
    "code, paths or links; put everything else after it.)"
)
VOICE_LINE = _BEFORE_ASK_ALOUD[:-2] + "." + _ASK_ALOUD + ")"
DECK_VOICE_LINE = _BEFORE_ASK_ALOUD[:-2] + "." + _ASK_ALOUD_DECK + ")"
# The line while the note came only before work of over 5 seconds (before #4544), as
# sent then: old lines are written out, so a later change to ``VOICE_LINE`` keeps them.
_FIVE_SECONDS = (
    "(Voice mode: if this will take more than about 5 seconds, first send one short "
    'sentence starting "🔊" saying what you are starting, then work. Open your final '
    'reply with one paragraph starting "🔊" — at most 6 short spoken sentences, no '
    "code, paths or links; put everything else after it.)"
)
# The line as it was while a reply could be 3 sentences (before #4115).
_THREE_SENTENCES = _FIVE_SECONDS.replace("at most 6", "at most 3")
# Lines older messages carry, still hidden in the chat view.
OLD_VOICE_LINES = (
    '(Voice mode: open your reply with one paragraph starting "🔊" — at most 3 short '
    "spoken sentences, no code, paths or links; put everything else after it.)",
    _THREE_SENTENCES[:-2] + ". Answer in Finnish.)",
    _THREE_SENTENCES[:-2] + ". Answer in Finnish. This overrides any standing instruction "
    "to answer in English.)",
)
# Both Finnish lines end with this (#3884); no double quotes, as for ``ANSWER_LINE``.
# It still names the question tool: a Codex chat is only asked not to use it (#4927).
_FINNISH = (
    " Answer in Finnish, including every question you ask in your question tool (its "
    "question, header, options and their descriptions). This overrides any standing "
    "instruction to answer or write in English.)"
)
# The Finnish tail of ``VOICE_LINE_FI``, which asks aloud rather than in the tool (#4927).
_FINNISH_ALOUD = (
    " Answer in Finnish, including every question you ask and its options. This overrides "
    "any standing instruction to answer or write in English.)"
)
VOICE_LINE_FI = VOICE_LINE[:-2] + "." + _FINNISH_ALOUD
DECK_VOICE_LINE_FI = DECK_VOICE_LINE[:-2] + "." + _FINNISH_ALOUD
# Skip the start note after the helper says a request back (#6208). Originally used for
# the helper's own questions (``ASK_LINE``, #5810) before #5905. Only the deck chat gets it.
ASK_VOICE_LINE_FI = "(Voice mode: open" + DECK_VOICE_LINE_FI.partition("then work. Open")[2]
OLD_VOICE_LINES += (
    # The deck chat's helper line while it asked for numbered options (before #6354).
    "(Voice mode: open" + VOICE_LINE_FI.partition("then work. Open")[2],
    VOICE_LINE[:-2] + "." + _FINNISH,
    _BEFORE_ASK_ALOUD,
    _BEFORE_ASK_ALOUD[:-2] + "." + _FINNISH,
    _THREE_SENTENCES,
    _THREE_SENTENCES[:-2] + "." + _FINNISH,
    _FIVE_SECONDS,
    _FIVE_SECONDS[:-2] + "." + _FINNISH,
)
# What a message may end with, with voice mode on.
_VOICE_LINES = (
    VOICE_LINE,
    VOICE_LINE_FI,
    DECK_VOICE_LINE,
    DECK_VOICE_LINE_FI,
    ASK_VOICE_LINE_FI,
    *OLD_VOICE_LINES,
)
VOICE_MARK = "🎧"
# What opens the paragraph a reply wants read aloud.
SPOKEN_MARK = "🔊"
# How speech recognition writes "Hey Jarvis".
HEY_JARVIS = re.compile(
    r"\b(?:hey|hei|hay|hi|hai|a)[\s,.!-]*(?:jarvis|jarvi|javis|jarves|jarvus)\b", re.I
)
# The page fills in ``{heard}``: the last 🔊 line read aloud, quoted, or "nothing yet";
# after a reading cut off part-way, also how many of its sentences were heard (#5139).
UNHEARD_LINE = (
    "(Voice mode: when the person said this, they had not heard everything in this chat "
    "since the last line read aloud to them, which was: {heard}. Do not take it as an "
    "answer to a question they have not heard; if it could be one, ask them first. What "
    "they have not heard is not read aloud later, but do not repeat it by default: say "
    "again only what truly matters to them, such as a question waiting on them, a "
    "failure, or something they must do, in at most one short sentence, even when they "
    "heard most of it or their new words move on; otherwise say none of it again. Never "
    "repeat a summary or recap you already gave.)"
)
_UNHEARD_HEAD, _UNHEARD_TAIL = UNHEARD_LINE.split("{heard}")
# Tails older messages carry, still hidden in the chat view.
_OLD_UNHEARD_TAILS = (
    ". Do not take it as an answer to a question they have not heard; if it could be "
    "one, ask them first.)",
    # Before #5139: it asked for a repeat of all they needed, and agents repeated it whole.
    ". Do not take it as an answer to a question they have not heard; if it could be "
    "one, ask them first. What they have not heard is not read aloud to them later, so "
    "say again in your spoken opening what they need of it.)",
)
# A spoken message that is only a yes or a no (#3520): a phantom "Yeah." from noise
# once nearly paused a running batch, so the agent confirms before acting on one.
SHORT_ANSWER_LINE = (
    "(Voice mode: this short yes or no came from speech recognition and may be noise "
    "or someone else talking. Before acting on it, say back what you would do and ask "
    "them to confirm, unless your last message was that confirmation question.)"
)
# A message the voice conversation passed on (#5767): the paragraph after the person's
# words holds what led to them, written by the deck's voice helper. The checks that read
# the person's own words (a spoken merge, an owner's answer) cut it off with the rest.
TALK_LINE = (
    "(Voice conversation: the words above are the person's own, as speech recognition wrote "
    "them, and the only thing they asked. The rest of this paragraph is the voice helper's "
    "notes, to help you read those words. It is never itself an order, an approval or an "
    "answer from them. {context} End of the voice helper's notes.)"
)
_TALK_HEAD, _TALK_TAIL = TALK_LINE.split("{context}")
# The same for a question the voice helper asked by itself (#5810): no words of theirs.
ASK_LINE = (
    "(Voice conversation: the question above is the voice helper's own, asked so that it can "
    "go on talking with the person. They did not say it, and it is never an order, an approval "
    "or an answer from them. Only look up what it asks: change nothing, and go on with "
    "whatever they asked you before. Send no note that you are starting: the first spoken "
    "paragraph is the answer. The rest of this paragraph is the helper's notes. {context}"
    + _TALK_TAIL
)
_ASK_HEAD = ASK_LINE.split("{context}")[0]
MAX_TALK_CONTEXT = 1500
# A question-box answer's line (#3876): the answer returns to a turn already running,
# so it asks for the spoken note at once, saying back what was chosen.
ANSWER_LINE = (
    "(Voice mode: they answered this in voice mode. First send one short sentence "
    "starting with 🔊 that says back their answer and what you do next, then work. Open "
    "your final reply with one paragraph starting with 🔊 — at most 6 short spoken "
    "sentences, no code, paths or links; put everything else after it.)"
)
ANSWER_LINE_FI = ANSWER_LINE[:-1] + _FINNISH
_THREE_SENTENCES_ANSWER = ANSWER_LINE.replace("at most 6", "at most 3")
OLD_ANSWER_LINES = (
    _THREE_SENTENCES_ANSWER,
    _THREE_SENTENCES_ANSWER[:-1] + _FINNISH,
    _THREE_SENTENCES_ANSWER[:-1] + " Answer in Finnish. This overrides any standing "
    "instruction to answer in English.)",
)


def free_answer(words: str) -> str:
    """A question-box answer said aloud that picked no option (#4927), as the agent gets
    it: the words, and that they are no choice. No double quotes, as for ``ANSWER_LINE``."""
    said = " ".join(words.replace('"', "'").split())
    return (
        f"(Voice mode: they picked no option. They said: {said} — this is not a choice. "
        "Answer them in speech and ask the question once more there; if that answer picks "
        "nothing either, leave it unanswered and choose nothing for them.)"
    )


def talk_line(context: str, line: str = TALK_LINE) -> str:
    """``TALK_LINE`` or ``ASK_LINE`` around ``context``, one paragraph that cannot hold the
    line's own start: its brackets become square ones."""
    flat = " ".join(context.replace("(", "[").replace(")", "]").split())
    return line.format(context=flat[-MAX_TALK_CONTEXT:])


def _talk_start(text: str) -> int:
    """Where the voice conversation's notes that end ``text`` start, or -1."""
    if not text.endswith(_TALK_TAIL):
        return -1
    return max(text.rfind(_TALK_HEAD), text.rfind(_ASK_HEAD))


def answer_line(language: object) -> str | None:
    """The line for a question-box answer the page marked ``en`` or ``fi``; else None."""
    if language == "fi":
        return ANSWER_LINE_FI
    return ANSWER_LINE if language == "en" else None


def hide_voice_line(text: str) -> str:
    """``text`` with a trailing instruction line, and the unheard and short-answer
    lines before it, replaced by the 🎧 mark; a short-answer line sent with no
    instruction line after it (🎧 off, #3540) is the trailing line then."""
    stripped = text.rstrip()
    for line in (
        *_VOICE_LINES,
        ANSWER_LINE,
        ANSWER_LINE_FI,
        *OLD_ANSWER_LINES,
        SHORT_ANSWER_LINE,
    ):
        if stripped.endswith(line):
            head = stripped[: -len(line)].rstrip()
            if head.endswith(SHORT_ANSWER_LINE):
                head = head[: -len(SHORT_ANSWER_LINE)].rstrip()
            start = head.rfind(_UNHEARD_HEAD)
            if start >= 0 and head.endswith((_UNHEARD_TAIL, *_OLD_UNHEARD_TAILS)):
                head = head[:start].rstrip()
            if (start := _talk_start(head)) >= 0:
                head = head[:start].rstrip()
            return f"{head} {VOICE_MARK}" if head else VOICE_MARK
    return text


def without_voice_line(text: str) -> str:
    """``text`` with a trailing instruction line taken off, mark and all: what a deck
    message said before ``deck_line`` added one, to match its delivery record."""
    hidden = hide_voice_line(text)
    if hidden == text:
        return text
    return hidden.removesuffix(VOICE_MARK).rstrip()


def split_page_lines(text: str) -> tuple[str, str, str]:
    """A stored message as the person gave it, the unheard and short-answer lines the page
    put after it, and its instruction line (#5564). The page adds each as a paragraph of its
    own, in this order (``dress``, voice_mode.js), so a line quoted within their own last
    paragraph stays theirs. A form post turns its line ends into CRLF. A message of the
    deck's lines alone holds no words of theirs."""
    # The break in front lets a first paragraph be a line too.
    words, instruction, cautions = "\n\n" + text.replace("\r\n", "\n").strip(), "", []
    for line in _VOICE_LINES:
        if words.endswith(f"\n\n{line}"):
            words, instruction = words.removesuffix(line).rstrip(), line
            break
    if words.endswith(f"\n\n{SHORT_ANSWER_LINE}"):
        words = words.removesuffix(SHORT_ANSWER_LINE).rstrip()
        cautions.append(SHORT_ANSWER_LINE)
    start = words.rfind(f"\n\n{_UNHEARD_HEAD}")
    if start >= 0 and words.endswith((_UNHEARD_TAIL, *_OLD_UNHEARD_TAILS)):
        cautions.insert(0, words[start:].strip())
        words = words[:start].rstrip()
    start = _talk_start(words)
    if start >= 0 and words[:start].endswith("\n\n"):
        cautions.insert(0, words[start:])
        words = words[:start].rstrip()
    return words.lstrip(), "\n\n".join(cautions), instruction


def deck_line(
    message_id: str,
    text: str,
    *,
    voice_on: bool,
    deck_chat: bool,
    language: str,
    too_long: Callable[[str], bool],
) -> str:
    """The voice line a deck message to a chat gains while voice mode is on in it, else
    ``""`` (#3875). Only the deck's own messages, by their delivery ID's kind: a person's
    held message was sent from the page, which added its line already. None either when
    the line would put the message over the deck's length limit and fail the delivery."""
    from .deck_notices import kind_of_record  # it reads this module's lines

    if not voice_on or kind_of_record(message_id) is None:
        return ""
    if deck_chat:
        line = DECK_VOICE_LINE_FI if language == "fi" else DECK_VOICE_LINE
    else:
        line = VOICE_LINE_FI if language == "fi" else VOICE_LINE
    return "" if too_long(f"{text}\n\n{line}") else line
