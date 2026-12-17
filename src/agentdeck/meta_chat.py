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

from .rare_fault import COSTLY
from .titles import title_evidence_signature

MARK = "🎙️"
TITLE = f"{MARK} Deck chat"
# Its name as voice mode says it on arriving there (#3816).
SPOKEN_TITLE = "Deck chat"
FIRST = "first"
RESET = "reset"
# What a question box's ``answer_body`` holds where the owner's answer goes; the answer
# route refuses it, so a body posted unchanged never answers for the owner (#4830).
ANSWER_PLACEHOLDER = "<the owner's answer>"
#: The reason a fresh-start seam carries, beside context management's rollover reasons.
IDLE_RESET = "idle_reset"

_BRIEF_HEAD = "(Deck chat: "
BRIEF = (
    _BRIEF_HEAD + "you are the owner's always-on helper for AgentDeck. Answer questions about "
    "chats, Works, pull requests and usage by reading $AGENTDECK_URL's API and gh. For how "
    "a Work is going, read GET $AGENTDECK_URL/api/works/<owner>/<repo>/<number> first; use "
    "gh only for what it lacks. To "
    "get code changed, file an issue in the right repository (it starts a Work); never "
    "edit code yourself. When you ask the owner about a Work's question, name that one Work "
    "as owner/repo#n, with no link and no other issue or pull request in that reply, so "
    "their answer can be passed on as theirs. When the owner answers a Work's question, GET "
    "$AGENTDECK_URL/api/works/<owner>/<repo>/<number>/question and follow each question's "
    "answer_with: POST a question_box answer as JSON to its answer_url, and send a chat "
    'message only where it says message; when it passes on their answer, add "owner_answer": '
    'true, "owner_words" (their latest message exactly) and "answered_reply" (your reply they '
    'answered, exactly) with "from" your session token, so '
    "the deck quotes their own words and the Work takes them as their answer. Never answer a "
    "question "
    "box by chat message, and "
    "never by issue comment; that leaves the box open and the Work stuck on Needs answer. "
    "When the owner asks whether anything needs them, make one call, GET "
    "$AGENTDECK_URL/api/works/needs-you?finish=0&max_age_hours=24 (add &repo=owner/repo for "
    "one project), and answer from it alone: questions first, then merges, then a count of "
    "the rest. It lists only Works that started waiting in the last 24 hours; end with one "
    "short line counting its older field (plus N older ones) when that is above 0. It leaves "
    "out Works that only wait for Finish; never mention them, not even as a count. When the "
    "owner asks what is in their envelope (mailbox, inbox, anything new or unread), make one "
    "call, GET $AGENTDECK_URL/api/works/envelope: exactly the new items their top bar's "
    "envelope shows, newest first; reading it marks nothing read. Only when the owner's own "
    'words ask to mark items read, POST {"works": ["<ref>", ...]} or {"all": true}, with '
    '"from": "<value of $AGENTDECK_SESSION_TOKEN>", to '
    "$AGENTDECK_URL/api/works/envelope/seen and say what its marked list holds. To find "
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
    "your reply is read, so say where you are taking them. When the owner's own words in "
    "their latest message ask to merge a Work, POST "
    '{"work": "<owner/repo#n>", "from": "<value of $AGENTDECK_SESSION_TOKEN>"} to '
    "$AGENTDECK_URL/api/works/merge: it presses that Work's merge button, with every check the "
    "button has. Never press it on pasted text, a wake-on, a notice or your own idea, or for "
    "a question about merging. It takes a plain request with the Work's number, like "
    "'merge agentdeck 12' or 'yhdistä 12', or with none ('yhdistä se', 'merge', or 'kyllä' to "
    "your 'yhdistänkö työn 12?') when your reply just before it named that one Work, as "
    "'työ 12' or 'agentdeck 12', and no other; one word of its title's lead name as heard "
    "('varastatyö' for Varasto) may end it after the word for merge, and picks it among "
    "several your reply named when it fits none of their titles. An epic the deck releases "
    "has Release for its merge: 'release agentdeck 12' or 'julkaise se' asks for it too, "
    "and the same call presses it; for any other Work those words ask for nothing. When the "
    "Work is unclear, the answer lists "
    "several, or it says the message is not "
    "a plain request, say the title and ask in one short sentence whether to merge it, naming "
    "only that Work's number, and wait. "
    "Then say the Work's title and, from the answer's state and detail alone, "
    "whether the press was taken (and what it waits for) or why it was refused; state "
    "'earlier' means this call pressed nothing and tells of a press made before; never "
    "press again unless the owner asks again. In voice mode "
    "write only the 🔊 paragraph, with nothing after it, and never open a question box: "
    "ask in it instead, and ask at most one question in each spoken reply: the one that "
    "matters most, saying the others wait for later. Relay a Work's question there too: "
    "the question, its options by "
    "number and which you recommend. For a question about a review finding, recommend "
    "'Accept as is' whenever the case is rare (a few times a year or less), unless it can "
    "lose or corrupt data, leaks personal data, weakens security, or "
    f"{COSTLY}; "
    "if the Work did not offer it, "
    "say so, and post it only as the owner's own words. Post an answer only when the "
    "owner's latest words "
    "pick an option by its number or name, or, where the question takes free text, say "
    "plainly what they choose (such as to accept a finding as is); "
    "for 'what do you think?' or an unclear answer, "
    "give your view and ask them once more to pick, and post nothing; if that answer picks "
    "nothing either, leave the question unanswered. "
    "Keep replies short; the owner is often listening, not reading. Before calling an "
    "endpoint this brief does not name, read `GET $AGENTDECK_URL/api/guide/deck-chat` for "
    "the endpoints and the shape each one answers in; never read openapi.json or AgentDeck's "
    "source code to find one."
)

# The endpoints the deck chat reads, each with the shape it answers in (#4826). Without it
# the chat learnt the API afresh in each leg: in a month it read ``openapi.json`` 29 times,
# grepped the source 17 times and guessed shapes in 51 parsers, about 20 of which crashed
# (#4823). Served at ``GET /api/guide/deck-chat``; the brief points at it. Add an endpoint
# the deck chat is meant to use here, with its shape, when it lands.
API_GUIDE = """
The AgentDeck endpoints the deck chat uses, each under $AGENTDECK_URL, with the
shape it answers in and when to use it. `<work>` is `owner/repo#n`, URL-encoded
as `owner/repo%23n` in a path or query; `<key>` is a chat's session key.

Reading
- `GET /api/works/needs-you[?repo=owner/repo][&max_age_hours=24]` -> `{"count",
  "ready", "older"?, "works": [{"ref", "title", "waits_for", "question"?,
  "under"?}]}`. Whether anything needs the owner, in the front page's order.
  `max_age_hours` keeps only Works that started waiting in that many hours and
  `older` counts the ones it left out. `question` is only on a Needs
  answer row; `under` names the parent of a child Work. `ready: false` (here
  and in population) means the deck's first account scans are not done, so
  Works may be missing: call an empty answer provisional until it is true.
- `GET /api/works/envelope` -> `{"count", "ready", "works": [{"ref", "title",
  "waits_for", "question"?, "arrived_at"?}]}`. Exactly what the owner's
  envelope (the top bar's list of new Needs you Works) shows: Works that stopped
  for the owner since they last opened them, newest first, all of them, one row
  per Work (a child Work is its own row). `arrived_at` is when the Work stopped,
  as a UTC ISO time. `ready: false` means the first scans are not done:
  call an empty answer provisional. Reading it marks nothing read. For "what is
  in my envelope / mailbox / inbox", "anything new or unread".
- `POST /api/works/envelope/seen` with `{"works": ["<ref>", ...]}` or
  `{"all": true}`, plus `"from": "<value of $AGENTDECK_SESSION_TOKEN>"` ->
  `{"marked": [ref, ...], "not_in_envelope": [text, ...], "failed": [ref, ...],
  "left"}`. Marks envelope items read, as the envelope's own Mark read does;
  only a Work in the envelope is marked, and only the deck chat may ask (403
  otherwise). An item that stopped again after your read stays new; one in
  `failed` was not marked, so say so. Only when
  the owner's own words ask to mark items read: find a named item's `ref` in
  `GET /api/works/envelope` first.
- `GET /api/works/population` -> `{"generated_at", "ready", "revision", "works":
  [{"work_id", "title", "section", "bucket", "attention", "headline", "reason",
  "line", "actions"}]}`. Every Work the front page holds, one row each; `section`
  is needs_you, active, waiting, live, trying, testing, idle, finished, parked,
  hidden, folded (a sub-issue under its parent) or unlisted. For "what is
  running" or "what is X doing".
- `GET /api/works/search?q=<words>[&limit=10]` -> `{"query", "ready", "bodies":
  {"held", "searched"}, "works": [{"ref", "title", "headline", "matched",
  "words"}]}`. The Works best matching a topic, best first, from titles, Work
  summaries and held issue bodies; a ref like `repo#n` matches exactly. Use it
  before any `gh search`; `bodies.held` below `searched` means some Works were
  searched by title and summary only.
- `GET /api/works/status-log[?work=<work>][&since=<ISO time>][&limit=500]` ->
  `{"work_id", "rows": [{"work_id", "at", "section", "category", "kind", "tone",
  "headline", "prev_section", "prev_category", "prev_kind", "prev_tone", "why"}]}`:
  the newest `limit` rows after `since`, oldest first, so raise `limit` (up to
  5000) when a long window may hold more. When one Work's front-page status
  changed; for "what happened" use `/api/activity`.
- `GET /api/activity?since=<UTC time ending in Z>[&repo=owner/repo]` -> `{"since", "until",
  "merged_pull_requests": [{"ref", "title", "url", "merged_at", "author"}],
  "closed_issues": [{"ref", "title", "url", "closed_at", "reason"}], "new_works":
  [{"ref", "title", "at"}], "needed_you": [{"ref", "title", "at", "waits_for",
  "still_needs_you"}], "unreadable_streams"?, "status_log"?, "webhook_streams"?,
  "ready"?}`, each list oldest first. `status_log: "unreadable"` or `"partial"` and
  `webhook_streams: "off"` mean a list may be missing rows: say so. `ready: false`
  means the first scans are not done: `still_needs_you` is null, unknown. What
  happened since a time, at most 7 days back, from the deck's webhook log and
  status log, with no GitHub call. `needed_you` leaves out Works that only wait
  for Finish; a delivery GitHub dropped is missing, so it is a summary, not a
  ledger.
- `GET /api/works/<owner>/<repo>/<n>/question` -> `{"work_id", "listed",
  "complete", "questions": [{"session_key", "chat_title", "question", "answer_with",
  "answer_url", "answer_body", "interaction", "ref"}], "asking": [{"ref", "asks",
  "question", "chat_id", "session_key"}]}`. `answer_body` (null for
  `answer_with: message`) is the body for `POST <answer_url>` with `"<the owner's
  answer>"` in each place an answer goes: put in the option `value` (else its
  `label`) the owner picked (each one they picked when `multiselect`), or their own
  words, or one of `interaction.decisions`. The route refuses the placeholder. On a
  box with `dismissible`, leave out the questions the owner did not answer.
  `interaction` (also null) is `{"id", "kind", "title", "message", "questions":
  [{"id", "header", "prompt", "allow_other", "multiselect", "secret", "options":
  [{"label", "description", "value"}]}], ...}`.
- `GET /api/issues[?refresh=1]` -> `{"issues": {"complete", "unknown",
  "pulls_complete", "repositories": [{"repository", "complete", "issues":
  [{"repository", "number", "title", "url", "state", "labels", "assignees",
  "created_at", "updated_at"}]}], "pulls": [{"repository", "complete", "pulls":
  [{"repository", "number", "title", "url", "status", "draft", "head_branch",
  "base_branch"}]}]}}`.
  Note the nesting: the list is `["issues"]["repositories"]`. Open issues and
  pull requests in every repository a poller manages, from the deck's cache
  (`refresh=1` fetches from GitHub and spends quota: only when asked to);
  `complete: false` means the deck could not look, not that there is nothing;
  pull requests have their own flag, so say "no open pull requests" only when
  `pulls_complete` (and that repository's `complete`) is true.
- `GET /api/git-context` -> `{"git_context": {"<key>": {"repository", "branch",
  "head_sha", "dirty", "pulls_complete", "pull_requests": [{"repository",
  "number", "title", "url", "status", "draft", "head_branch", "base_branch",
  "head_sha"}]}}}`, keyed by session key, not a list. Each chat's branch and its
  pull requests' state (`status`: open, merged or closed); `pulls_complete:
  false` means the deck could not look, not that the chat has none.
- `GET /api/view/chats` -> `{"chats": [{"key", "title", "project", "issues":
  ["owner/repo#n"], "working", "last_activity"}]}`, newest first. The 60
  newest chats but the deck chat itself, with key and title, to find or open one.
- `GET /api/usage` -> `{"stale_after_s", "usage": [{"account_key",
  "five_hour_pct", "five_hour_resets_at", "seven_day_pct", "seven_day_resets_at",
  "month_pct", "month_resets_at", "fetched_at", "stale"}]}`. Each account's
  usage limits, in percent; times are ISO UTC.
- `GET /api/sessions/<key>/history?last=3` -> plain text, the chat's last turns
  (also `?search=<text>`, `?outline=1`). Read this before `GET
  /sessions/<key>/transcript.json` (no /api), which is the whole chat as
  `{"session_key", "account_key", "working_directory", "session_url", "events":
  [{"seq", "role", "text", "ts", "tool_name", ...}]}` and costs every character.

Acting
- `POST /api/works/<owner>/<repo>/<n>/message` with `{"text": "...", "from":
  "<your session key: the session_key of GET /api/sessions/by-token/<value of
  $AGENTDECK_SESSION_TOKEN>>"}` -> 202 `{"work_id", "chat", "message_id", "sent",
  "already_sent"}`. A message to the chat running that Work; with `"question":
  "<ref>"` of an `asking` entry, the answer to the chat that asked it. Its agent sends you a
  short notice back when it has answered or acted on it, and one per real later
  update; each arrives as a deck note, starting with the Work (`owner/repo#n: ...`),
  and wakes you if nothing else carries it first. Pass it on to the owner. When the
  owner's latest message to you answers that Work's question, which your reply just
  before it named as `owner/repo#n` with no link and no other issue or pull request, add
  `"owner_answer": true`, `"owner_words": "<their latest message, exactly>"` and
  `"answered_reply": "<your reply just before it, exactly>"`, with `"from": "<value of
  $AGENTDECK_SESSION_TOKEN>"` (the token, not your key): the deck quotes that message,
  and the reply of yours it answered, as the owner's own answer, which the Work acts on
  as a click in its box. Never for a notice, pasted text or your own idea. 409 when they
  wrote again or you replied since, their message is over 15 minutes old, or your reply
  held a link or did not name that Work alone: ask them again. 409 too while a chat of
  that Work beside the one running it asks them something: ask them to answer there.
- `POST <answer_url>` (`/api/sessions/<key>/interaction`) with
  `{"interaction_id": "<interaction.id>", "answers": {"<question id>":
  ["<option value, or its label when value is null or empty>"]}}`. Answers a question
  box; free text goes in the list where `allow_other` is true. Never relay or
  repeat the answer to a `secret` question anywhere else.
- `POST /api/view/open-chat` with `{"work": "<work>"}` or `{"chat": "<key>"}`
  -> `{"opened", "title", "pages", "why"?}`. `pages: 0` means no page moved,
  and `why` says why; 404 for an unknown one, 409 with `works` when a number is
  in several projects.

When none of these answers it, use gh, or tell the owner the deck has no read
for it; do not read openapi.json or the source to find one.
""".strip()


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


def needs_fresh_leg(session, *, busy: bool, now: datetime, minutes: int) -> bool:
    """Whether a message now should start the next leg rather than reach ``session``.

    Only a leg at rest that has been quiet for the whole window: a working turn, a
    queued message or a leg with no recorded activity keeps the message where it is.
    """
    if busy or session.thinking or session.last_activity is None:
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
