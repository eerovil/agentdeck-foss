"""Reads one conversation file on from where each of its facts had come."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from hashlib import blake2b
from pathlib import Path
from typing import BinaryIO, NamedTuple

from .facts import Fact, Note, Program

log = logging.getLogger(__name__)

_MARKED = 4096

type Lines = tuple[tuple[int, int], ...]  # first and last line of each stretch


class Seen(NamedTuple):
    """How a file was when it was read. While it is the same, there is nothing to read."""

    size: int
    written_ns: int

    @classmethod
    def of(cls, stat: os.stat_result) -> Seen:
        return cls(stat.st_size, stat.st_mtime_ns)


class Row(NamedTuple):
    """How far one fact has come in one file."""

    version: int
    seen: Seen
    place: int  # bytes, always after a whole line
    line: int  # the number of that line
    mark: str  # tells whether the file is still the one that was read up to the place
    skipped: int  # lines that nobody understood
    note: Note

    def hides(self, hidden: Lines) -> bool:
        """Whether it was made with just these lines left out."""
        return self.mark.endswith(f":{hidden}")


def read_on(
    path: Path,
    program: Program,
    had: Mapping[str, Row],
    *,
    hidden: Lines = (),
    helper: bool = False,
    first_line_only: bool = False,
) -> dict[str, Row]:
    """Every fact at the end of the last whole line, or raises ``OSError``.

    A fact without a usable row begins at the start of the file, and the others go on from
    their own place, so that one raised version costs one pass that only looks for that fact.
    With ``first_line_only`` just the opening is read, and the others are left out.
    """
    facts = [fact for fact in program.facts if not first_line_only or fact.name == "opening"]
    with path.open("rb") as file:
        stat = os.fstat(file.fileno())
        seen = Seen.of(stat)  # before reading, so that what comes meanwhile is read next time
        marks: dict[int, str] = {0: _mark(file, 0, stat, hidden)}
        going: list[_Going] = []
        for fact in facts:
            row = had.get(fact.name)
            if row and (row.version != fact.version or row.place > seen.size):
                row = None
            if row and row.place not in marks:
                marks[row.place] = _mark(file, row.place, stat, hidden)
            if not row or row.mark != marks[row.place]:
                row = Row(fact.version, seen, 0, 0, "", 0, {})
            going.append(_Going(fact, row))
        going.sort(key=lambda one: one.row.place)
        place, number = going[0].row.place, going[0].row.line
        file.seek(place)
        wanted = _Wanted(program, going, place)
        while not (first_line_only and number):
            raw = file.readline(seen.size - place)  # what is written meanwhile waits
            if not raw.endswith(b"\n"):
                break  # half-written, or the end
            number += 1
            wanted.read(raw, place, number, helper, hidden)
            place += len(raw)
        mark = _mark(file, place, stat, hidden)
    return {
        one.fact.name: Row(one.fact.version, seen, place, number, mark, one.skipped, one.note)
        for one in going
    }


class _Going:
    def __init__(self, fact: Fact, row: Row) -> None:
        self.fact, self.row = fact, row
        # Its own copy: the row in hand stays true if this reading fails.
        self.note: Note = json.loads(json.dumps(row.note))
        self.skipped = row.skipped


class _Wanted:
    """Shows each line to the facts that look at its kind and have not read it yet."""

    def __init__(self, program: Program, going: list[_Going], place: int) -> None:
        self._program, self._waiting = program, going
        self._active: list[_Going] = []
        self._start(place)

    def _start(self, place: int) -> None:
        """Those further on in the file join when their place comes. The list is in order."""
        while self._waiting and self._waiting[0].row.place <= place:
            self._active.append(self._waiting[0])
            self._waiting = self._waiting[1:]
        self._by_kind: dict[str, list[_Going]] = {}
        for one in self._active:
            for kind in one.fact.kinds:
                self._by_kind.setdefault(kind, []).append(one)
        marks = {self._program.marks(kind) for kind in self._by_kind}
        self._any = re.compile(b"|".join(map(re.escape, sorted(marks))))

    def read(self, raw: bytes, place: int, number: int, helper: bool, hidden: Lines) -> None:
        if self._waiting and self._waiting[0].row.place <= place:
            self._start(place)
        if any(first <= number <= last for first, last in hidden) or not self._any.search(raw):
            return
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if not isinstance(obj, dict):
            for one in self._active:
                one.skipped += 1
            return
        line = self._program.line(obj, number, helper)
        for one in self._by_kind.get(line.kind, ()):
            try:
                one.fact.read(one.note, line)
            except Exception:  # a new shape must not stop the rest from being read
                one.skipped += 1
                log.debug("line %d not understood for %s", number, one.fact.name, exc_info=True)


def _mark(file: BinaryIO, place: int, stat: os.stat_result, hidden: Lines) -> str:
    """Of the file's identity, the bytes before ``place`` and the lines hidden while reading.
    A change of equal length further back is not noticed."""
    start = max(0, place - _MARKED)
    file.seek(start)
    digest = blake2b(file.read(place - start), digest_size=8).hexdigest()
    return f"{stat.st_ino}:{digest}:{hidden}"
