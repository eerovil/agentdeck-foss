"""The one ordered list of what was heard, said, asked and noted in a talk, and its file.

An entry's number says when it began, so "did anything come after this" is a comparison of
numbers. The file also names who holds the talk: two devices, or two web processes during a
deploy, never both go on with it."""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)

KEPT = 150  # entries kept: what the deck chat has not got yet waits here while it works
#: States that wait for nothing more: only such an entry may be forgotten.
SETTLED = frozenset("answered played cut done sent refused lost withdrawn read".split())


@dataclass
class Entry:
    n: int
    # "heard" (the owner), "said" (the voice), "ask" (the quick model was asked), "request",
    # "batch" (lines the deck chat follows) and "reply" (one of the deck chat's).
    kind: str
    text: str = ""
    state: str = ""
    at: float = 0.0
    more: dict = field(default_factory=dict)


def told(entry: Entry, speaker: str) -> str:
    """A line of the talk as the models get it."""
    who = speaker if entry.kind == "heard" else "You"
    if entry.more.get("source", "").startswith("reply:"):
        who = "Deck chat"
    return f"{who}: {entry.text}" + (" (cut off)" if entry.state == "cut" else "")


def read_file(path: Path) -> dict | None:
    """The talk on disk; None when there is none or it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data["id"], str) and isinstance(data["entries"], list) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Timeline:
    def __init__(self, path: Path, kept: dict | None = None) -> None:
        """``kept``: the talk to go on with, as ``read_file`` gave it."""
        self.path = path
        self.id: str = kept["id"] if kept else uuid.uuid4().hex
        self.by = uuid.uuid4().hex  # this object, as the file's holder
        self.entries = [Entry(**entry) for entry in kept["entries"]] if kept else []
        #: What each part keeps over a restart, under its own name.
        self.state: dict = dict(kept.get("state") or {}) if kept else {}
        self.position: int = max((entry.n for entry in self.entries), default=0)
        self.taken = False  # another talk holds the file

    def add(self, kind: str, text: str = "", state: str = "", **more) -> Entry:
        self.position += 1
        entry = Entry(self.position, kind, text, state, time.time(), more)
        self.entries.append(entry)
        while len(self.entries) > KEPT:
            oldest = next((e for e in self.entries if e.state in SETTLED), None)
            if oldest is None:
                break
            self.entries.remove(oldest)
        return entry

    def remove(self, entry: Entry) -> None:
        if entry in self.entries:
            self.entries.remove(entry)

    def of(self, kind: str, *states: str) -> list[Entry]:
        return [e for e in self.entries if e.kind == kind and (not states or e.state in states)]

    def after(self, n: int, kind: str) -> bool:
        return any(e.n > n and e.kind == kind for e in self.entries)

    def shift(self, frames: int) -> None:
        """Sound is counted from nothing again: what was heard before comes before it."""
        for entry in self.entries:
            for name in ("frame", "ended"):
                if name in entry.more:
                    entry.more[name] -= frames

    def unsent(self, *, early: bool = False, context: bool = False) -> list[Entry]:
        """The talk's lines the deck chat has not got: each goes to it once. What it wrote
        itself is none of them, nor what was told of its work, nor what was said before their
        first words."""
        heard = {
            e.n
            for e in self.of("heard")
            if e.state == "answered" or early and e.state == "waiting" and e.more.get("eligible")
        }
        if not heard:
            return []
        first = min(heard)
        lines = [
            e
            for e in self.entries
            if e.n >= first
            and e.text
            and "went" not in e.more
            and "requested" not in e.more
            and (e.n in heard or e.kind == "said" and e.state in SETTLED)
            and not e.more.get("source", "").startswith(("reply:", "doing:"))
        ]
        return lines if context or any(e.kind == "heard" for e in lines) else []

    @staticmethod
    def now() -> str:
        """The time as the deck chat's replies have it."""
        return datetime.now(UTC).isoformat()

    def mine(self) -> bool:
        """Whether this talk holds the chat now, read from the file."""
        return not self.taken and (read_file(self.path) or {}).get("by") == self.by

    def claim(self) -> bool:
        """Take the talk, whoever has it."""
        return self._write()

    def save(self) -> bool:
        """Whether the talk is on disk and still this one's. With the file gone nobody knows
        whose it is, so it is not written and nothing may rest on it."""
        now = read_file(self.path)
        if self.taken or now is None:
            return False
        if now.get("by") != self.by:
            self.taken = True
            return False
        return self._write()

    def _write(self) -> bool:
        data = {
            "id": self.id,
            "by": self.by,
            "entries": [asdict(entry) for entry in self.entries],
            "state": self.state,
        }
        fresh = self.path.with_name(f"{self.path.stem}.{self.by}.tmp")
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # What the owner said is theirs alone.
            with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
                json.dump(data, out)
            os.replace(fresh, self.path)
        except OSError:
            log.exception("voice: the talk was not saved")
            return False
        return True
