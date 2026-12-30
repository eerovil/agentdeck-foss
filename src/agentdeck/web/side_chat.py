"""The words a side chat starts with (#2485).

A side chat is a new chat started as a copy of another chat's history, cut after one
finished turn. A reply's button starts one to file new work from there (#3171): the
side chat writes the issue from the conversation so far and stops. ``chat/starts.py``
starts them.
"""

from __future__ import annotations

from fastapi import Request

from ..chat_transcript import chat_event_id
from ..chats import Start
from .deps import (
    get_state,
)

SUMMARY_PROMPT = (
    "Summarise what this side chat concluded, for the original chat: only the "
    "conclusions and anything it should act on."
)


def new_work_brief(text: str, repository: str, label: str, chat_url: str = "") -> str:
    """The side chat's first message when it files new work from a reply (#3171).

    It must not ask anything: nobody is watching a side chat started this way, so a
    question would leave the work unfiled. Anything unclear goes on the issue instead.
    """
    filed_from = f"\n- End the body with: Filed from {chat_url}" if chat_url else ""
    return (
        "Start new work from here: file it as one GitHub issue, then stop.\n\n"
        f"The work, in my words:\n{text}\n\n"
        "- Write the issue from this conversation up to here, so an agent can start on it "
        "without this chat: a short title, then the problem, what was already decided, and "
        "what done looks like.\n"
        f"- File it with `gh issue create --repo {repository} --label {label}` and a title "
        "and body. When this chat's issue is an epic or a step of one, link the new issue "
        "under it as `GET $AGENTDECK_URL/api/guide/epics` says.\n"
        "- Ask me nothing and do not start the work. Anything unclear goes on the issue as "
        f"an open question.{filed_from}\n"
        "- Reply with the issue's link and nothing else."
    )


# The chat's one side chat in its message box (#4313). The box's switch sends a message
# there instead of to the chat; the first one starts it as a copy of the chat cut at its
# newest finished turn, and every later one goes to that same side chat while it lasts.

def side_brief(main_key: str) -> str:
    """The line a message-box side chat's first message opens with (#4556).

    The copy holds the main chat's whole history and the same role brief, so without this a
    Work chat's side chat took itself for the Work agent: it pushed, marked pull requests
    ready and answered the main chat's notices while the main chat did the same.
    """
    return (
        f"(From the deck: you are the side chat of chat {main_key}, a copy of it up to its"
        " newest finished reply. That chat keeps working in this folder and still owns its"
        " tasks: answer the person, and do not carry on its work, push, change its pull"
        " requests or issues, or act on its notices unless the person asks you to. Read its"
        f" newer turns with `~/agentdeck/.venv/bin/agentdeck chat-read {main_key}`.)\n\n"
    )


def moved_on(
    request: Request, fork: Start, main_key: str, newest: tuple[int, str] | None
) -> str:
    """The line a side message opens with when the chat has finished turns since (decision 9).

    The side chat keeps its own history; the line only says where to read what it missed.
    ``newest`` is the main chat's newest finished turn, ``(line, cut)``, as ``newest_fork``
    gives it.
    """
    if newest is None:
        return ""
    same_leg = fork.heard_session == main_key
    if same_leg and fork.heard_line is not None and newest[0] <= fork.heard_line:
        return ""
    after = ""
    if same_leg and fork.heard_line:
        legs = get_state(request).chat_session_keys(main_key)
        index = legs.index(main_key) if main_key in legs else 0
        after = f" --after {chat_event_id(index, fork.heard_line)}"
    return (
        "(From the deck: the main chat has moved on since you last heard from it. If you"
        " need its newer turns, read them with `~/agentdeck/.venv/bin/agentdeck chat-read"
        f" {main_key}{after}`.)\n\n"
    )

