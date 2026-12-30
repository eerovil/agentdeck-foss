"""Which rules a Claude chat's log shows it holds (#6674).

Claude Code writes the start text in force as a ``prompt_snapshot`` when a chat starts and
after each compaction, what a hook added as ``hook_additional_context``, and each message when
the chat reads it. Of a copied chat's log the first part is the other chat's: its hook's text
stands after it and replaces it.
"""

from __future__ import annotations

import json
import mmap
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ...rule_teller import ChatRules
from ...rule_text import MARK, split_rules, starts_with_rule
from ..transcript_reader import parse_ts

#: How the start texts from before rules had names begin (``instructions.GUIDE_OPENING``).
UNNAMED = "You are running in an AgentDeck-owned session."


def read_rules(path: Path, hidden: Callable[[int], bool] | None = None) -> ChatRules | None:
    """``hidden`` tells by line number what a roll back took out; None when nothing was."""
    try:
        with path.open("rb") as handle:
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as log:
                return _read(log, hidden)
    except (OSError, ValueError):  # an empty file cannot be mapped
        return None


def _read(log: mmap.mmap, hidden: Callable[[int], bool] | None) -> ChatRules | None:
    def shown(at: int) -> bool:
        return hidden is None or not hidden(log[:at].count(b"\n") + 1)

    compacted, boundary = next(
        (
            (at, row)
            for at, row in _backwards(log, b'"compact_boundary"')
            if row.get("subtype") == "compact_boundary" and shown(at)
        ),
        (0, {}),
    )
    start = None
    for at, row in _backwards(log, b'"prompt_snapshot"'):
        shot = _attachment(row, "prompt_snapshot")
        if at < compacted:
            return None  # the one after the compaction is not written yet
        if shot is not None and shown(at):
            start = _start_text(shot)
            break
    if start is None:
        return None
    tellings: list[tuple[str, list[str]]] = []
    seen: set[str] = set()
    for at, row in _forwards(log, MARK, compacted):
        found = _tellings(row)
        seen.update(name for name, _parts in found)
        if found and shown(at):
            tellings += found
    stamp = parse_ts(boundary.get("timestamp"))
    return ChatRules(start, stamp.timestamp() if stamp else 0.0, tellings, frozenset(seen))


def _start_text(shot: dict[str, Any]) -> str | None:
    parts = shot.get("systemPrompt")
    for part in parts if isinstance(parts, list) else ():
        if isinstance(part, str) and (starts_with_rule(part) or part.startswith(UNNAMED)):
            return part
    return None


def _attachment(row: dict[str, Any], kind: str) -> dict[str, Any] | None:
    found = row.get("attachment")
    return found if isinstance(found, dict) and found.get("type") == kind else None


def _tellings(row: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """The tellings one line shows the chat read, not one that a tool's result quotes."""
    if (added := _attachment(row, "hook_additional_context")) is not None:
        content = added.get("content")
        texts = content if isinstance(content, list) else [content]
        found = [block for text in texts if isinstance(text, str) for block in split_rules(text)[0]]
        return [("hook", [body for _name, body in found])] if found else []
    if (queued := _attachment(row, "queued_command")) is not None:
        content = queued.get("prompt")
    elif row.get("type") == "user" and isinstance(row.get("message"), dict):
        content = row["message"].get("content")
    else:
        return []
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    return [
        (name, [body])
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
        for name, body in split_rules(str(block.get("text") or "").lstrip())[0]
    ]


def _row(log: mmap.mmap, begin: int, stop: int) -> dict[str, Any] | None:
    try:
        row = json.loads(log[begin : stop if stop >= 0 else len(log)])
    except ValueError:
        return None
    return row if isinstance(row, dict) and not row.get("isSidechain") else None


def _backwards(log: mmap.mmap, word: bytes) -> Iterator[tuple[int, dict[str, Any]]]:
    """The lines holding ``word`` with where each begins, newest first."""
    end = len(log)
    while (at := log.rfind(word, 0, end)) >= 0:
        end = log.rfind(b"\n", 0, at) + 1
        if (row := _row(log, end, log.find(b"\n", at))) is not None:
            yield end, row


def _forwards(log: mmap.mmap, word: bytes, begin: int) -> Iterator[tuple[int, dict[str, Any]]]:
    while (at := log.find(word, begin)) >= 0:
        first = log.rfind(b"\n", 0, at) + 1
        stop = log.find(b"\n", at)
        if (row := _row(log, first, stop)) is not None:
            yield first, row
        if stop < 0:
            return
        begin = stop
