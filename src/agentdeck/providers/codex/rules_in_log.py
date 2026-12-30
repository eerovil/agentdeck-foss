"""Which rules a Codex chat's log shows it holds (#6675).

The log (its rollout) has the start text and each later telling as an instruction message, and
each compaction with the whole context that is left: the start text the chat was last opened
with, and what people sent. Before rules had names a changed guide went inside a person's
message, so an old one can stand there after newer rules. Read in order, the last word counts.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any

from ...rule_text import MARK, entries, split_rules, started_as, told
from ..session_roles import GUIDE_OPENING
from .guide_context import HEAD_LINES, holds_guide

_WORDS = (MARK.decode(), GUIDE_OPENING)


@dataclass(frozen=True)
class CodexRules:
    held: dict[str, str] = field(default_factory=dict)
    #: A chat copied from another, whose rules and identity its history also holds.
    copied: bool = False


def read_rules(rollout: Path) -> CodexRules | None:
    """What the chat holds now; None when its log does not show it."""
    held: dict[str, str] = {}
    copied: bool | None = None  # until the first line is read
    try:
        with rollout.open(encoding="utf-8", errors="replace") as log:
            for number, line in enumerate(log):
                if number == 0:
                    kind, payload = _record(line)
                    if kind != "session_meta":
                        return None
                    copied = bool(payload.get("forked_from_id"))
                elif '"compacted"' in line[:200]:
                    kind, payload = _record(line)
                    left = payload.get("replacement_history")
                    # One that does not say what it kept changes nothing: a missing answer
                    # must not repeat the rules at every turn.
                    if kind == "compacted" and isinstance(left, list):
                        held = {}
                        for item in left:
                            held = _after(held, item)
                elif any(word in line for word in _WORDS):
                    kind, payload = _record(line)
                    if kind == "response_item":
                        held = _after(held, payload)
    except OSError:
        return None
    return None if copied is None else CodexRules(held, copied)


def _after(held: dict[str, str], item: Any) -> dict[str, str]:
    """What the chat holds once it has read one more message."""
    for role, text in _texts(item):
        if holds_guide(text):  # from before rules had names: all are told again
            held = {}
        elif role == "developer":  # a person's message that quotes rules gives none
            for name, body in split_rules(text)[0]:
                held = entries(body) if started_as(name) else told(held, [body])
    return held


def _texts(item: Any) -> Iterator[tuple[str, str]]:
    if not isinstance(item, dict) or item.get("role") not in ("developer", "user"):
        return
    content = item.get("content")
    for part in content if isinstance(content, list) else ():
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            yield item["role"], part["text"]


def _record(line: str) -> tuple[str, dict[str, Any]]:
    try:
        record = json.loads(line)
    except ValueError:  # a line still being written
        return "", {}
    payload = record.get("payload") if isinstance(record, dict) else None
    return (str(record.get("type")), payload) if isinstance(payload, dict) else ("", {})


def role_in_log(rollout: Path) -> str | None:
    """The role in the start text a chat began with, for one with no saved role."""
    try:
        with rollout.open(encoding="utf-8", errors="replace") as log:
            for line in islice(log, HEAD_LINES):
                if _WORDS[0] in line:
                    for role, text in _texts(_record(line)[1]):
                        for name, _body in split_rules(text)[0] if role == "developer" else ():
                            if found := started_as(name):
                                return found
    except OSError:
        return None
    return None
