"""What a Codex thread's rollout says of a guide from before the rules had names (#5703).

The role the thread began with, whether it is a side chat (a copy of another thread, #5709),
and whether a text is such a guide. What a thread's context holds now is read in
``rules_in_log``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any

from ..session_guide_markers import SESSION_GUIDE_CLOSE, SESSION_GUIDE_OPEN
from ..session_roles import GUIDE_OPENING, SessionRole, role_of_guide

#: The guide is among a thread's first lines, after Codex's own opening messages.
HEAD_LINES = 12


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
