"""What each helper and the stand-in used in the last day and week (#6496).

Read when the owner opens ``/helpers``, never in the background: a helper's looks all run in its
own folder, so their transcripts are the ones Claude Code keeps for that folder. The first read
of a week took 0.2 s for 100 MB on 2026-12-28; later ones read only what is new.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .chat_use import WINDOW_S, ChatUseMeter, model_price

WEEK_S = 7 * WINDOW_S


@dataclass(frozen=True)
class Use:
    """``day`` and ``week`` are percent of one account's week, as on the cost dot."""

    day: float = 0.0
    week: float = 0.0
    day_tokens: int = 0
    week_tokens: int = 0
    runs: int = 0  # chats that used something in the week

    def __add__(self, other: Use) -> Use:
        return Use(
            self.day + other.day,
            self.week + other.week,
            self.day_tokens + other.day_tokens,
            self.week_tokens + other.week_tokens,
            self.runs + other.runs,
        )


class HelperUseMeter:
    def __init__(self) -> None:
        self._meter = ChatUseMeter(WEEK_S)
        self._lock = threading.Lock()  # two open pages read in two threads

    def read(
        self, sources: Mapping[str, Iterable[tuple[Path, float]]], *, now: float
    ) -> dict[str, Use]:
        """``sources`` maps a name to its transcripts, each with its account's week scale."""
        owner = {path: (name, scale) for name, files in sources.items() for path, scale in files}
        with self._lock:
            calls = self._meter.calls(owner, now=now)
        found = dict.fromkeys(sources, Use())
        chats: dict[str, set[Path]] = {}
        for call in calls:
            if call.path not in owner:  # a helper that was removed
                continue
            name, scale = owner[call.path]
            share, today = call.share * model_price(call.model) * scale, now - call.at <= WINDOW_S
            found[name] += Use(
                share if today else 0.0, share, call.tokens if today else 0, call.tokens
            )
            # A subagent's file is part of the look that started it.
            if call.path.parent.name != "subagents":
                chats.setdefault(name, set()).add(call.path)
        return {name: use + Use(runs=len(chats.get(name, ()))) for name, use in found.items()}
