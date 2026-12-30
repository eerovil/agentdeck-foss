"""The start text a Claude chat holds now, read from its transcript (#6669).

Claude Code writes the whole system prompt in force as a ``prompt_snapshot`` attachment when
a chat starts and right after each compaction. In nine days of chats (1,668, Dec 2026) it
never changed in between, restarts included, so the newest one is what the model reads.
Apart from ``transcripts.py``, whose source versions the history caches.
"""

from __future__ import annotations

import json
import mmap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..base import HeldStartText
from ..instructions import GUIDE_OPENING


def _lines_backwards(log: mmap.mmap, word: bytes) -> Iterator[tuple[int, dict[str, Any]]]:
    """The transcript's lines holding ``word`` with where each begins, newest first."""
    end = len(log)
    while (at := log.rfind(word, 0, end)) >= 0:
        end = log.rfind(b"\n", 0, at) + 1
        stop = log.find(b"\n", at)
        try:
            row = json.loads(log[end : stop if stop >= 0 else len(log)])
        except ValueError:
            continue
        if isinstance(row, dict) and not row.get("isSidechain"):
            yield end, row


def held_start_text(path: Path) -> HeldStartText | None:
    """The deck's text in the newest snapshot since the last compaction; None in any doubt."""
    try:
        with path.open("rb") as handle:
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as log:
                rows = _lines_backwards(log, b'"compact_boundary"')
                compacted, since = next(
                    ((at, r) for at, r in rows if r.get("subtype") == "compact_boundary"), (0, {})
                )
                for at, row in _lines_backwards(log, b'"prompt_snapshot"'):
                    shot = row.get("attachment")
                    if not isinstance(shot, dict) or shot.get("type") != "prompt_snapshot":
                        continue
                    if at < compacted:
                        return None  # the compaction's own is not written yet
                    parts = shot.get("systemPrompt")
                    text = next(
                        (
                            part
                            for part in (parts if isinstance(parts, list) else ())
                            if isinstance(part, str) and part.startswith(GUIDE_OPENING)
                        ),
                        None,
                    )
                    return HeldStartText(str(since.get("uuid") or "start"), text) if text else None
    except (OSError, ValueError):  # an empty file cannot be mapped
        return None
    return None
