"""Web research for an agent whose own search cannot reach a site, through Codex (#4290).

Claude's web search refuses reddit.com and its fetch cannot open it; Codex's live web search
reads Reddit threads. ``agentdeck research`` hands a question to an AgentDeck-owned Codex chat
with a brief that asks for the page URL and a verbatim quote behind every claim, and prints
Codex's answer as it is. The owner chose to trust Codex here rather than re-read each quoted
page: an agent that needs a page itself opens it with ``agentdeck read``.
"""

from __future__ import annotations

from .agent_guide.composer import Composer


def build_prompt(question: str) -> str:
    return f"{Composer().start_text('research', 'codex').text}\n{question.strip()}\n"


_WINDOWS = ("five_hour_pct", "seven_day_pct")


def roomiest_account(usage: list[dict], provider: str) -> str | None:
    """Of ``provider``'s accounts in the deck's ``/api/usage`` rows, the usable one whose
    fullest window has most room, or ``None`` when none has room (#4437)."""
    rows = [
        row
        for row in usage
        if str(row.get("account_key", "")).startswith(f"{provider}:")
        and row.get("full") == ""  # a row that does not say cannot be told to have room
    ]
    if not rows:
        return None

    def used(row: dict) -> tuple[int, float]:
        known = [float(row[window]) for window in _WINDOWS if row.get(window) is not None]
        return (1, 0.0) if not known or row.get("stale") else (0, max(known))

    return min(rows, key=used)["account_key"]


def research_account(usage: list[dict], under: float | None = None) -> str | None:
    """The Codex account to research on: the usable one whose fullest window has most room.

    An account the deck says is full is skipped, as ``scripts/upstream_upgrade.py`` skips it:
    a delegation there is refused. One whose usage is unknown or stale sorts after
    every known one. ``None`` when no Codex account has room.

    With ``under``, only an account known now to have used less than that percentage of each
    window: a batch that leaves the rest to other chats.
    """
    if under is not None:
        known = [(row, [row[w] for w in _WINDOWS if row.get(w) is not None]) for row in usage]
        usage = [r for r, used in known if used and not r.get("stale") and max(used) < under]
    return roomiest_account(usage, "codex")
