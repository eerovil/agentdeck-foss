"""What a chat's own log and the connection's records prove of a message, by its id and nothing
else."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..providers.claude_code.transcripts import message_ids
from .records import NOT_KNOWN, TAKEN, WAITING

# In every line that can hold what somebody sent: two of Claude's, one of Codex's.
MESSAGE_MARKS = (b'"user"', b'"queued_command"', b'"UserMessage"')


def _codex_message(data: dict[str, Any]) -> dict[str, Any] | None:
    """The person's message that a line of a Codex log records, or None."""
    payload = data.get("payload")
    item = payload.get("item") if isinstance(payload, dict) else None
    if isinstance(item, dict) and item.get("type") == "UserMessage":
        return item
    return None


def _ids(data: dict[str, Any]) -> Iterable[str]:
    item = _codex_message(data)
    if item is not None:
        given = item.get("client_id")
        return (given,) if isinstance(given, str) else ()
    return message_ids(data)


def _words(data: dict[str, Any]) -> str:
    """What a line says that somebody sent."""
    item = _codex_message(data) or data.get("message") or data.get("attachment")
    content = item.get("content", item.get("prompt")) if isinstance(item, dict) else None
    if isinstance(content, list):
        parts = [part.get("text") for part in content if isinstance(part, dict)]
        content = "\n".join(part for part in parts if isinstance(part, str))
    return content if isinstance(content, str) else ""


def holds_words(path: Path, place: int, text: str) -> bool:
    """Whether a message with these words is in the log from ``place`` on."""
    with open(path, "rb") as log:
        log.seek(place)
        for line in log:
            if not any(mark in line for mark in MESSAGE_MARKS):
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and f"\n{text}\n" in f"\n{_words(data)}\n":
                return True
    return False


def log_of(root: Path, session: str) -> Path | None:
    """The chat's log. None: it has none yet, or none any more."""
    found = list((root / "projects").glob(f"*/{session}.jsonl"))
    return max(found, key=lambda path: path.stat().st_mtime_ns, default=None)


@dataclass
class LogReader:
    """Reads one log onwards from a place, and remembers the ids it met and where."""

    path: Path
    place: int
    ids: dict[str, int] = field(default_factory=dict)
    # A chat's lane and what follows the agents may both read at the same moment.
    _one_at_a_time: threading.Lock = field(default_factory=threading.Lock)

    def read_on(self) -> None:
        """Take in the whole lines written since. An error means *not known*, not "no id"."""
        with self._one_at_a_time, open(self.path, "rb") as log:
            if log.seek(0, 2) < self.place:
                self.place = 0  # it was written anew
            log.seek(self.place)
            for line in log:
                if not line.endswith(b"\n"):
                    break
                if any(mark in line for mark in MESSAGE_MARKS):
                    self._take(line)
                self.place += len(line)

    def _take(self, line: bytes) -> None:
        try:
            data = json.loads(line)
        except ValueError:
            return
        if isinstance(data, dict):
            for found in _ids(data):
                self.ids.setdefault(found, self.place)


def what_became(host: Any, key: str, given: str) -> str:
    """What the connection's own records prove of a message: *waiting* means that it was surely
    never written."""
    if not host.has_worker(key):
        return NOT_KNOWN  # its records are gone, so what is missing there says nothing
    receipt = host.delivery_receipt(key, given)
    if receipt is None or receipt.get("action") == "rejected":
        return WAITING
    if receipt.get("action"):
        return NOT_KNOWN if receipt["action"] == "uncertain" else TAKEN
    return WAITING if receipt.get("delivery_stage") == "prepared_before_write" else NOT_KNOWN
