"""Notice when GitHub has stopped telling the deck about a repository (#6840).

Everything the deck shows of GitHub follows the notices it sends (``github_webhook_log``).
When a repository's notices stop, nothing fails: its pages just fall behind (#2338, five
days). The ten-minute list read is the second witness: a change in it that no notice has
followed says the notices are not coming. A quiet repository changes nothing, so its silence
says nothing, and one that never sent a notice was never set up to.

Held in memory, in a pair by the background program, which tells the pages (#6911): a restart
works it out again from the lists and the log.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .github_cache import parse_time

log = logging.getLogger(__name__)

# A notice comes within seconds of its change; the clocks differ by less than SLACK.
SLACK = timedelta(seconds=60)
# How long a change waits for its notice before the silence is told.
GRACE = timedelta(minutes=10)


@dataclass(frozen=True)
class Silence:
    repository: str
    heard: datetime  # when its last notice came
    changed: datetime  # the first change since then that brought none


_silent: dict[str, Silence] = {}


def silences() -> tuple[Silence, ...]:
    return tuple(_silent[key] for key in sorted(_silent))


def show(found: Iterable[Silence]) -> None:
    """What the background program of a pair found, for the pages (#6911)."""
    _silent.clear()
    _silent.update((one.repository.lower(), one) for one in found)


def last_heard(root: Path, repository: str) -> datetime | None:
    """When the repository's last notice was stored: its log file is only written by one."""
    owner, _, name = repository.lower().partition("/")
    # The files keep the repository's own case, which a configured name may not have.
    for path in root.glob("*/*.jsonl"):
        if path.parent.name.lower() == owner and path.stem.lower() == name:
            return datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return None


def check(
    repository: str, changes: Iterable[object], heard: datetime | None, now: datetime
) -> bool:
    """Whether the repository's silence began or ended, from its lists' change times."""
    key = repository.lower()
    before = _silent.get(key)
    # Only a notice ends a silence: a later change to the same row hides the one missed.
    if before is not None and heard is not None and heard <= before.heard:
        return False
    _silent.pop(key, None)
    missed = [
        at
        for at in map(parse_time, changes)
        if heard is not None and at is not None and at > heard + SLACK and now - at >= GRACE
    ]
    if not missed or heard is None:
        return before is not None
    found = _silent[key] = Silence(repository, heard, min(missed))
    log.error(
        "GitHub sends no notices for %s: last one %s, changed %s",
        repository,
        found.heard.isoformat(timespec="seconds"),
        found.changed.isoformat(timespec="seconds"),
    )
    return True


def check_all(changes: dict[str, list[object]], root: Path) -> bool:
    """``check`` for every watched repository. A worker thread's call."""
    now = datetime.now(UTC)
    moved = [check(name, times, last_heard(root, name), now) for name, times in changes.items()]
    return any(moved)
