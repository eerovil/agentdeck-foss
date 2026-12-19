"""The answer of a Work route whose automation was removed for the Work rewrite (#5829).

The old Work controller (router, release, review progression, design gate, epic release)
is gone from this branch until its replacement lands. A route a page, an agent or an old
client may still call answers HTTP 503 with this text before it reads or writes anything,
so a stale control or a replayed request never starts, reviews or merges a Work.
"""

from __future__ import annotations

from typing import NoReturn

from fastapi import HTTPException

WORK_AUTOMATION_UNAVAILABLE = (
    "Work automation is unavailable: the old Work controller was removed for its rewrite"
    " (#5829), so the deck starts, reviews and merges no Work from this route."
)


def work_automation_unavailable() -> NoReturn:
    """Refuse the request with HTTP 503 and the reason."""
    raise HTTPException(status_code=503, detail=WORK_AUTOMATION_UNAVAILABLE)
