"""The review gate: retired ChatGPT reviews stay refused (#5829 removed the handoff)."""

from __future__ import annotations

import fcntl
import os
import re
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from .review_refs import ReviewBusy

DESIGN = re.compile(r"Design review of (\S+#\d+) \((\d+)\)", re.I)


class Passing(ReviewBusy):
    """A wait that ends by itself within minutes, so the owner is not told of it."""


HELD = "ChatGPT reviews are retired on this deck. Use the managed review queue."


@contextmanager
def fence(board, exclusive=False):
    base = Path(board.nudge_state_file).expanduser().parent
    base.mkdir(parents=True, exist_ok=True)
    with (base / "review-cutover.lock").open("a") as lock:
        try:
            fcntl.flock(lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Passing("Review handoff in progress") from exc
        yield base / "review-cutover"


def phase(path):
    try:
        return path.read_text().strip() or "draining"
    except FileNotFoundError:
        return "legacy"


def mark(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def active(board):
    with fence(board) as path:
        return phase(path) == "active"


def begin(board):
    with fence(board, True) as path:
        if phase(path) == "legacy":
            mark(path, "draining")


@contextmanager
def allow(board, *, ordinary=False, create=False):
    with fence(board) as path:
        state = phase(path)
        if state == "draining" and ordinary:
            if not create:
                raise ReviewBusy("Worker starts paused during review handoff. The chat is queued.")
        elif state != "legacy" and not (state == "active" and ordinary):
            raise ReviewBusy(HELD)
        yield


def legacy(fn):
    @wraps(fn)
    async def guarded(config, *args, **kwargs):
        with allow(config):
            return await fn(config, *args, **kwargs)

    return guarded


def fallback(fn):
    @wraps(fn)
    async def guarded(self, *args, **kwargs):
        try:
            with allow(self._config):
                return await fn(self, *args, **kwargs)
        except ReviewBusy:
            return None if fn.__name__ == "tick" else (False, HELD)

    return guarded
