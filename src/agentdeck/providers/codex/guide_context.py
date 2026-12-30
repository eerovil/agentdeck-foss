"""Whether a Codex thread's context holds its own AgentDeck guide (#5703, #5709).

Read from the thread's rollout: a ``compacted`` line carries the whole context that
replaced the older one, so a guide missing there and not given since is gone.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any

from ..instructions import (
    GUIDE_OPENING,
    OWN_GUIDE_NOTICE,
    SessionRole,
    role_of_guide,
)
from ..session_guide_markers import SESSION_GUIDE_CLOSE, SESSION_GUIDE_OPEN

#: The guide is among a thread's first lines, after Codex's own opening messages.
HEAD_LINES = 12

#: Where a guide names the session token of the chat it was written for.
TOKEN_FIELD = re.compile(r"AgentDeck session token\s+`([^`]+)`")


def _guide_in(text: str) -> str | None:
    """The guide a message is or opens with, without the person's own text after it."""
    # A relocation notice is a block of its own and may stand before the guide's (#2524).
    while text.startswith(SESSION_GUIDE_OPEN):
        block, closed, text = text.partition(SESSION_GUIDE_CLOSE)
        block = block.removeprefix(SESSION_GUIDE_OPEN).strip()
        if block.startswith(GUIDE_OPENING):
            return block
        if not closed:
            return None
        text = text.lstrip("\n")
    return text if text.lstrip().startswith(GUIDE_OPENING) else None


def holds_guide(text: str) -> bool:
    """Whether a message is the guide or opens with it; one only quoting it is not."""
    return _guide_in(text) is not None


def _guides(item: Any) -> Iterator[str]:
    """The guide texts in one model-visible message; a tool result quoting one is no guide."""
    if not isinstance(item, dict) or item.get("role") not in ("developer", "user"):
        return
    content = item.get("content")
    for part in content if isinstance(content, list) else ():
        text = part.get("text") if isinstance(part, dict) else None
        guide = _guide_in(text) if isinstance(text, str) else None
        if guide is not None:
            yield guide


def _record(line: str) -> tuple[str, dict[str, Any]]:
    try:
        record = json.loads(line)
    except ValueError:
        return "", {}
    payload = record.get("payload") if isinstance(record, dict) else None
    return (str(record.get("type")), payload) if isinstance(payload, dict) else ("", {})


def _is_side_chat(line: str) -> bool:
    if '"forked_from_id"' not in line:
        return False
    kind, payload = _record(line)
    return kind == "session_meta" and bool(payload.get("forked_from_id"))


def is_side_chat(rollout: Path | None) -> bool:
    """Whether the thread is a copy of another; its first line says so."""
    if rollout is None:
        return False
    try:
        with rollout.open(encoding="utf-8", errors="replace") as handle:
            return _is_side_chat(handle.readline())
    except OSError:
        return False


def _guide_role(guide: str) -> SessionRole:
    return role_of_guide(guide) or "primary"


def _guide_token(guide: str) -> str | None:
    field = TOKEN_FIELD.search(guide)
    return field[1] if field else None


def context_lost_guide(rollout: Path, token: str | None) -> bool | None:
    """Whether the thread's context lacks its own guide: dropped, or never there.

    The last compaction dropped it and nothing restated it since, or the thread is a side
    chat, whose copied history holds its parent's guide (#5709). In a side chat only a
    primary guide with the chat's own ``token`` counts, and while its parent's is in view
    (a compaction keeps one that stood in a person's message) it must also say that it
    replaces that one. A chat with no saved token owns only a guide that names none.

    A compaction that does not say what it kept reads as "no": a missing answer must not
    repeat a long guide. ``None`` when the rollout cannot be read, so it is asked again.
    """
    lost = side_chat = parents_in_view = False

    def own(guide: str) -> bool:
        if not side_chat:
            return True
        return _guide_token(guide) == token and _guide_role(guide) == "primary"

    def counts(guide: str) -> bool:
        return own(guide) and (not parents_in_view or OWN_GUIDE_NOTICE in guide)

    try:
        with rollout.open(encoding="utf-8", errors="replace") as handle:
            for number, line in enumerate(handle):
                if number == 0 and _is_side_chat(line):
                    lost = side_chat = parents_in_view = True
                    continue
                compacted = '"compacted"' in line[:200]
                if not compacted and not (lost and GUIDE_OPENING in line):
                    continue
                kind, payload = _record(line)
                if kind == "compacted":
                    history = payload.get("replacement_history")
                    if isinstance(history, list):
                        guides = [guide for item in history for guide in _guides(item)]
                        parents_in_view = not all(map(own, guides))
                        lost = not any(map(counts, guides))
                elif kind == "response_item" and any(map(counts, _guides(payload))):
                    lost = False
    except OSError:
        return None
    return lost


def started_role(rollout: Path | None) -> SessionRole | None:
    """The role in the guide a thread began with, for a chat with no saved one.

    ``None`` when the rollout does not show it: the role is then unknown, not primary. A
    side chat is primary whatever its parent was.
    """
    if rollout is None:
        return None
    try:
        with rollout.open(encoding="utf-8", errors="replace") as handle:
            for line in islice(handle, HEAD_LINES):
                if _is_side_chat(line):
                    return "primary"
                if GUIDE_OPENING in line:
                    for guide in _guides(_record(line)[1]):
                        return _guide_role(guide)
    except OSError:
        return None
    return None
