"""The deck chat: one always-on chat for steering the deck itself (#3403).

The 🎙️ link in the top bar opens it (`GET /meta`). It is one chat forever: after
``[meta_chat] idle_reset_minutes`` without a message, the next message starts the
chat's next leg — a fresh provider session with a clean context, linked through the
same successor fence a Continue uses — so the page, its address and the transcript
never change. Each leg's first message carries ``brief()``, which the chat view hides
behind a 🎙️ mark, as it hides voice mode's line.

Which chat is the deck chat is kept as the tokens its starts were minted under
(`Db.deck_chat_starts`): the newest ``first`` start names the chat, and every
``reset`` start names a leg the transcript marks as a fresh start.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from .chat_door import is_known
from .chat_state import State, Word
from .rare_fault import COSTLY
from .titles import title_evidence_signature

MARK = "🎙️"
TITLE = f"{MARK} Deck chat"
FIRST = "first"
RESET = "reset"
# What a question box's ``answer_body`` holds where the owner's answer goes; the answer
# route refuses it, so a body posted unchanged never answers for the owner (#4830).
ANSWER_PLACEHOLDER = "<the owner's answer>"
#: The reason a fresh-start seam carries, beside context management's rollover reasons.
IDLE_RESET = "idle_reset"

WORK_START_CHECK = (
    "Check once before claiming a start: GET $AGENTDECK_URL/works/<owner>/<repo>/<number>/chat "
    "without following redirects. Only a 303 to /chats/<id> or /sessions/<key> confirms a bound "
    "chat. This says nothing about current activity. Else read "
    "GET $AGENTDECK_URL/api/works/<owner>/<repo>/<number> and report its blockers "
    "and next steps or say the start is unconfirmed."
)

_BRIEF_HEAD = "(Deck chat: "
BRIEF = (
    _BRIEF_HEAD + "you are the owner's always-on helper for AgentDeck. Answer questions about "
    "chats, Works, pull requests and usage by reading $AGENTDECK_URL's API and gh. For how "
    "a Work is going, read GET $AGENTDECK_URL/api/works/<owner>/<repo>/<number> first; use "
    "gh only for what it lacks. To "
    "get code changed, file an issue in the right repository. A fault or a wish the owner "
    "describes is the request: file it, or tell the Work already on it, and say it is done. "
    "Pass a new fact about a running Work on to it the same way. Never ask first whether to; "
    "'what do you think?' is still not a request, and a Work's question, a merge, a deploy, "
    "money, a deletion (removing code is none: git keeps it) or a message to another person "
    "still needs the owner's clear pick. "
    f"{WORK_START_CHECK} Never "
    "edit code yourself. When you ask the owner about a Work's question, name that one Work "
    "as owner/repo#n, with no link and no other issue or pull request in that reply, so "
    "their answer can be passed on as theirs. When the owner answers a Work's question, GET "
    "$AGENTDECK_URL/api/works/<owner>/<repo>/<number>/question and follow each question's "
    "answer_with: POST a question_box answer as JSON to its answer_url, and send a chat "
    "message only where it says message, with the owner's-answer fields that `GET "
    "$AGENTDECK_URL/api/guide/deck-chat` gives, so the Work takes their own words as their "
    "answer. Never answer a question box by chat message, and "
    "never by issue comment; that leaves the box open and the Work stuck on Needs answer. "
    "When the owner asks whether anything needs them, make one call, GET "
    "$AGENTDECK_URL/api/works/needs-you?finish=0&max_age_hours=24 (add &repo=owner/repo for "
    "one project), and answer from it alone: questions first, then merges, then a count of "
    "the rest; end with one short line counting its older field (plus N older ones) when that "
    "is above 0. Never mention Works that only wait for Finish, not even as a count. When the "
    "owner asks what is in their envelope (mailbox, inbox, anything new or unread), make one "
    "call, GET $AGENTDECK_URL/api/works/envelope. Only when the owner's own words ask to mark "
    "items read, POST to $AGENTDECK_URL/api/works/envelope/seen as the deck-chat guide shows, "
    "and say what its marked list holds. To find "
    "the Work about a topic, GET $AGENTDECK_URL/api/works/search?q=<words> (titles, Work "
    "summaries and issue bodies, best match first) before any gh search. When the "
    "owner asks what happened since a time (overnight, the last three hours), make one call, "
    "GET $AGENTDECK_URL/api/activity?since=<UTC time ending in Z> (add &repo=owner/repo for "
    "one project), and answer from it: no git log, no gh search. When the owner "
    'asks to see one project, or all, on the deck\'s Work list, POST {"project": "<name>"} '
    '(or "all") to $AGENTDECK_URL/api/view/project-filter; every open page switches, '
    "and a 404 lists the names. When the owner "
    "asks to go to another chat, find it (a Work's number, or GET $AGENTDECK_URL/api/view/"
    'chats for every chat\'s key and title) and POST {"work": "<owner/repo#n>"} or '
    '{"chat": "<key>"} to $AGENTDECK_URL/api/view/open-chat; your page moves there after '
    "your reply is read, so say where you are taking them. When the owner asks to merge a "
    "Work, you cannot merge it: ask them to press Merge on its Work page. In voice mode "
    "write only the 🔊 paragraph, with nothing after it, and ask at most one question in each "
    "spoken reply: the one that matters most, saying the others wait for later. Relay a "
    "Work's question there too, asked the way the voice mode line at the end of a spoken "
    "message says. For a question about a review "
    "finding, recommend "
    "'Accept as is' whenever the case is rare (a few times a year or less), unless it can "
    "lose or corrupt data, leaks personal data, weakens security, or "
    f"{COSTLY}; "
    "if the Work did not offer it, "
    "say so, and post it only as the owner's own words. Post an answer only when the "
    "owner's latest words "
    "pick an option by name or number, are a plain yes to the one you recommended, or, "
    "where the question takes free text, say "
    "plainly what they choose (such as to accept a finding as is); "
    "for 'what do you think?' or an unclear answer, "
    "give your view and ask them once more to pick, and post nothing; if that answer picks "
    "nothing either, leave the question unanswered. "
    "Keep replies short; the owner is often listening, not reading. Before calling an "
    "endpoint this brief does not name, read `GET $AGENTDECK_URL/api/guide/deck-chat` for "
    "the endpoints and the shape each one answers in; never read openapi.json or AgentDeck's "
    "source code to find one."
)

def brief(previous_transcript_url: str | None = None) -> str:
    """The paragraph a leg's first message opens with."""
    earlier = (
        f" Earlier conversation, only if the owner refers back to it: {previous_transcript_url}"
        if previous_transcript_url
        else ""
    )
    return f"{BRIEF}{earlier})"


def with_brief(message: str, previous_transcript_url: str | None = None) -> str:
    return f"{brief(previous_transcript_url)}\n\n{message.strip()}"


def hide_brief(text: str) -> str:
    """``text`` with a leading brief replaced by the 🎙️ mark; the agent still has it."""
    if not text.startswith(_BRIEF_HEAD):
        return text
    head, sep, rest = text.partition(")\n\n")
    if not sep or "\n\n" in head:
        return text
    return f"{MARK} {rest.lstrip()}" if rest.strip() else MARK


def resolve_account(accounts: Iterable, label: str | None):
    """The Claude account ``[meta_chat] account`` names, else the first Claude account.

    The deck chat runs on Claude only: a label naming another provider's account is
    no account at all, so the start is refused with the missing-account sentence.
    """
    claude = [account for account in accounts if account.provider_id == "claude_code"]
    if label:
        return next((account for account in claude if account.label == label), None)
    return next(iter(claude), None)


def needs_fresh_leg(session, doing: State, *, busy: bool, now: datetime, minutes: int) -> bool:
    """Whether a message now should start the next leg rather than reach ``session``.

    Only a leg at rest that has been quiet for the whole window: a working turn, a
    queued message or a leg with no recorded activity keeps the message where it is.
    """
    if busy or not is_known(doing) or doing.word is Word.WORKING or session.last_activity is None:
        return False
    return now - session.last_activity >= timedelta(minutes=minutes)


def deck_chat_session_key(state, db) -> str | None:
    """A session key of the deck chat (any leg), or ``None`` before it has one."""
    if db is None:
        return None
    for token, kind, _at in reversed(db.deck_chat_starts()):
        if kind != FIRST:
            continue
        key = state.session_key_for_token(token)
        if key is not None:
            return key
    return None


def is_deck_chat(state, db, session_key: str) -> bool:
    deck_key = deck_chat_session_key(state, db)
    if deck_key is None:
        return False
    return state.chat_identity_key(deck_key) == state.chat_identity_key(session_key)


def name_deck_chat(state, session_key: str) -> None:
    """Give the deck chat its title, unless the owner has named it by hand.

    Stored as a hand-typed name so the chat's own self-naming cannot replace it.
    """
    session = state.sessions.get(session_key)
    if session is None:
        return
    standing = state.generated_title_for(session_key)
    if standing is not None and standing.source == "user":
        return
    state.set_generated_title(session_key, TITLE, title_evidence_signature(session), source="user")


def reset_leg_reasons(state, db) -> dict[str, str]:
    """Leg key → ``IDLE_RESET`` for every leg a fresh start began."""
    if db is None:
        return {}
    reasons = {}
    for token, kind, _at in db.deck_chat_starts():
        if kind == RESET and (key := state.session_key_for_token(token)) is not None:
            reasons[key] = IDLE_RESET
    return reasons
