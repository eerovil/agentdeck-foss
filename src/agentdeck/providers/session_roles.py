"""The roles of deck-started chats, and the few fixed texts a provider's connection needs.

Apart from the rules (``agent_guide``), which change nearly every day: the runner loads
this module and gets the guide as data, so that a change of a rule does not restart it (#6692).
"""

from __future__ import annotations

import hashlib
from typing import Literal, get_args

from .session_guide_markers import SESSION_GUIDE_CLOSE, SESSION_GUIDE_OPEN

# ``locked``: a chat limited to web search, public pages and its folder's own MCP
# servers, started without this guide (``providers/claude_code/locked.py``). Claude only.
# ``deck``: the deck chat (#3403), a primary chat with a shorter guide that leaves out the
# Work, pull request and delegation text it never acts on (#4831).
# ``reviewer``: a deck-started code or design reviewer (#6669), with a guide of its own.
SessionRole = Literal["primary", "delegated", "work", "locked", "deck", "keeper", "reviewer"]
SESSION_ROLES: frozenset[str] = frozenset(get_args(SessionRole))
# The roles that are a Work's own chat (#4865): a leg of the old keeper chat mode is its
# Work's chat; since #5092 it reads the Work guide.
WORK_ROLES: frozenset[str] = frozenset({"work", "keeper"})
# The start of a ``locked`` chat's system prompt (its folder's guide follows),
# in place of AgentDeck's session guide.
LOCKED_SYSTEM_PROMPT = """
You answer people through a limited chat. You can search the web, read public web
pages, and use the tools of the folder you run in; nothing else. You cannot read or
change files, run commands, or reach anything on the local network.

How to answer is in the guide of your folder, below: follow it. Never say you did
something a tool did not confirm. If someone asks for something your tools cannot do,
say so briefly.
""".strip()


def stored_session_role(role: object) -> SessionRole | None:
    """A role read back from a durable record, mapped onto the roles this version has.

    A worker record written while the poller's ``kanban`` role existed (removed in #3741)
    still carries it. That role was the top-level coordinator of its issue, so such a chat
    resumes as a ``primary`` one rather than failing to load or to compose its guide.
    """
    if not role:
        return None
    if isinstance(role, str) and role in SESSION_ROLES:
        return role  # type: ignore[return-value]
    return "primary"


def resolve_session_role(*, delegated: bool, role: SessionRole | None) -> SessionRole:
    """Bridge legacy provenance callers onto the explicit role seam."""
    return stored_session_role(role) or ("delegated" if delegated else "primary")


def relocation_notice(old_cwd: str, new_cwd: str) -> str:
    """What a chat resumed outside its deleted directory is told, once (#2524).

    The conversation remembers paths and a branch that belonged to the old
    directory, and the new one is usually the repository's main checkout, which
    other chats and the live deck share.
    """
    return (
        f"This chat ran in {old_cwd}, which no longer exists on this host, so it has "
        f"been resumed in {new_cwd}, the repository that held it. Re-check anything "
        "the old directory held before acting on it. Do not switch branches or "
        "commit in this checkout; to change code, make a new worktree under "
        "`.worktrees/` first."
    )


def session_guide_fingerprint(guide: str) -> str:
    """Identify one guide text, so a session can tell its own copy is stale.

    Stored per session rather than compared as whole text: the guide is ~9-13k
    characters and the record it lives in is persisted as JSON on every
    delivery.
    """
    return hashlib.sha256(guide.encode()).hexdigest()[:16]


#: How every guide begins, which tells one from a text that only quotes it (#5703).
GUIDE_OPENING = "You are running in an AgentDeck-owned session."


def wrap_session_guide(guide: str, message: str) -> str:
    """Prefix one outbound user turn with the durable owned-session guide."""
    return f"{SESSION_GUIDE_OPEN}\n{guide}\n{SESSION_GUIDE_CLOSE}\n\n{message}"


#: The words that tell a guide's role (``role_of_guide``).
_ROLE_OPENINGS: tuple[tuple[str, SessionRole], ...] = (
    ("Session role: primary user-facing coordinator.", "primary"),
    ("Session role: delegated worker.", "delegated"),
    ("Session role: Work agent.", "work"),
    ("Session role: the deck chat,", "deck"),
    ("Session role: reviewer.", "reviewer"),
)


def role_of_guide(guide: str) -> SessionRole | None:
    """The role a guide was written for, or None when it names none this version has."""
    return next((role for opening, role in _ROLE_OPENINGS if opening in guide), None)
