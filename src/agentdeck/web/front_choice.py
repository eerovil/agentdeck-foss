"""Which front page a browser opens at ``/`` (#5763): the chats, or the older status page.

Kept in a cookie rather than in the page's own storage, since the server draws the page.
"""

from __future__ import annotations

from typing import Any

CHATS = "chats"
CLASSIC = "classic"
CHOICES = frozenset({CHATS, CLASSIC})
DEFAULT = CHATS
COOKIE = "agentdeck_front"
_YEAR_S = 365 * 24 * 3600


def front_choice(request: Any) -> str:
    """The kept choice; one this version does not know opens the default."""
    kept = request.cookies.get(COOKIE, "")
    return kept if kept in CHOICES else DEFAULT


def keep_choice(response: Any, choice: str) -> None:
    response.set_cookie(COOKIE, choice, max_age=_YEAR_S, path="/", samesite="lax", httponly=True)
