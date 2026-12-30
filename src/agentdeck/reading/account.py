"""Finds and follows the conversation files of one agent account."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
import time
from collections.abc import AsyncIterator, Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path

from watchfiles._rust_notify import RustNotify

from .facts import Facts, Opening, Program
from .keep import Keep
from .on import Lines, Row, Seen, read_on

log = logging.getLogger(__name__)

LOOK_EVERY_S = 300.0


@dataclass(frozen=True)
class Fault:
    """Something that could not be read, a folder or a file inside the account's folder."""

    where: str
    why: str
    since: datetime


class CouldNotRead(Exception):
    """It is not known whether there is such a conversation, or what is in it."""

    def __init__(self, fault: Fault) -> None:
        super().__init__(f"{fault.where or 'the account'}: {fault.why}")
        self.fault = fault


@dataclass(frozen=True)
class Conversation:
    """One conversation file: a chat's session, or a helper."""

    id: str
    path: Path
    parent_id: str | None
    written_at: datetime
    size: int
    opening: Opening | None = None  # None: not read, or not there yet
    facts: Facts | None = None  # None: an old one that nobody has opened
    skipped: int = 0  # lines that nobody understood
    confirmed: bool = True  # False: as last known, and it could not be read now
    gone: bool = False  # the file is deleted; the facts stay until ``let_go``


def keep_path(database: Path, account: str) -> Path:
    """Named after the database file: a test copy lies in the same folder as the real one."""
    plain = "".join(c if c.isalnum() or c in "-_" else "-" for c in account)
    return database.with_name(f"{database.name}.{plain}.reading")


class Reading:
    """The conversations of one account.

    ``look``, ``open`` and the others block while they read, so call them in a thread. What
    they learn is given by ``conversations`` and ``conversation``, which never wait.
    ``follow`` does the looking by itself and tells which conversations moved.

    Read whole are the files written in the last ``recent`` days, the ``newest`` chats, those
    in ``want`` and those opened with ``open``. Set ``want`` and ``hidden`` before the first look.
    """

    def __init__(
        self,
        program: Program,
        folder: Path,
        keep: Path,
        *,
        recent: timedelta = timedelta(days=7),
        newest: int = 200,
        hidden: Mapping[str, Lines] | None = None,
    ) -> None:
        self._program, self._folder, self._keep = program, folder, Keep(keep, program)
        self._keep_path = keep
        self._recent, self._newest = recent, newest
        self._hidden = {id: _plain(lines) for id, lines in (hidden or {}).items()}
        self._wanted: frozenset[str] = frozenset()
        # Held for one file at a time, so that opening one chat does not wait for all others.
        self._lock = threading.RLock()
        self._looking = threading.Lock()
        self._files: dict[str, dict[str, Row]] | None = None  # by the path inside the folder
        self._unsaved: set[str] = set()
        self._found: dict[str, Conversation] = {}
        self._faults: dict[str, Fault] = {}

    @property
    def root(self) -> Path:
        return self._folder / self._program.folder

    @property
    def faults(self) -> tuple[Fault, ...]:
        """What cannot be read now. One with an empty ``where`` is the whole account."""
        return tuple(dict(self._faults).values())

    def conversations(self) -> dict[str, Conversation]:
        return dict(self._found)

    def conversation(self, id: str) -> Conversation | None:
        return self._found.get(id)

    def why(self, id: str) -> Fault | None:
        """Why a conversation that is not confirmed could not be read, and since when."""
        found = self._found.get(id)
        return self._fault_over(self._inside(found.path)) if found else None

    def want(self, ids: Collection[str]) -> None:
        """Those to be read whole besides the recent ones, from the next look on."""
        self._wanted = frozenset(ids)

    def hide(self, id: str, lines: Lines) -> Conversation | None:
        """Leave these lines out of the facts, or show them again with ``()``."""
        with self._lock:
            self._hidden[id] = _plain(lines)
            found = self._found.get(id)
            if found and found.facts and not found.gone:
                self._read(id, self._inside(found.path))
            return self._found.get(id)

    def let_go(self, id: str) -> None:
        """What was known of a deleted file is saved elsewhere now."""
        with self._lock:
            found = self._found.get(id)
            if found and found.gone:  # it may have come back
                del self._found[id]
                where = self._inside(found.path)
                self._known().pop(where, None)
                self._unsaved.discard(where)
                self._keep.save({}, drop=[where])

    def look(self) -> frozenset[str]:
        """Compare all files by size and time, read what has changed, and tell which moved."""
        with self._looking:
            before, at_start = self.conversations(), self._files is None
            listed = self._list()
            old = []
            for id, where in self._to_read(listed):
                with self._lock:
                    found = self._found.get(id)
                    rows = self._known().get(listed[id], {})
                    if where is not None or (found and found.facts and not at_start):
                        self._read(id, listed[id])
                    elif rows.keys() - {"opening"}:  # not recent any more
                        if "opening" not in rows:  # its version was raised
                            self._read(id, listed[id])
                            rows = self._known()[listed[id]]
                        if "opening" in rows:  # else it could not be read, and stays
                            self._known()[listed[id]] = {"opening": rows["opening"]}
                            self._give(id, listed[id])
                            old.append(listed[id])
            self.save()
            self._keep.tidy(old)
            after = self.conversations()
            return frozenset(
                id for id in before.keys() | after.keys() if before.get(id) != after.get(id)
            )

    def open(self, id: str) -> Conversation | None:
        """One conversation read whole, however old. ``None``: there is none."""
        with self._lock:
            if id not in self._found:
                self._list()
            found = self._found.get(id)
            if found is None:
                if fault := self._may_hide(id):
                    raise CouldNotRead(fault)
                return None
            if not found.gone:
                self._read(id, self._inside(found.path))
                found = self._found[id]
            if found.facts is None and not found.gone:
                raise CouldNotRead(self._fault_of(self._inside(found.path)))
            return found

    def save(self) -> None:
        """Save how far the reading has come. Without it a little is read again."""
        with self._lock:
            rows = {where: self._known()[where] for where in self._unsaved}
            if rows and self._keep.save(rows):
                self._unsaved.clear()

    async def read_apart(self) -> None:
        """The first read of a whole account, in a program of its own. It takes a minute or more,
        and in a thread here it slowed the main loop so that pages stood still for seconds: Python
        runs one thread at a time. Call it before the first look, which reads what is missing."""
        if await asyncio.to_thread(self._keep.is_begun):
            return
        asked = (self._folder, self._keep_path, self._recent.total_seconds(), self._newest)
        reader = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agentdeck.reading", self._program.name, *map(str, asked)
        )
        try:
            if code := await reader.wait():
                log.warning("reading %s apart ended with %s; reading it here", self.root, code)
        finally:
            if reader.returncode is None:
                reader.terminate()
                await reader.wait()

    async def follow(self) -> AsyncIterator[frozenset[str]]:
        """The ids that moved: at first all of them, then those of each change.

        It listens before it looks, so nothing falls between. All files are looked at again
        every ``LOOK_EVERY_S``, as a change can go unannounced."""
        stop = threading.Event()
        try:
            while True:
                listener = await asyncio.to_thread(self._listen)
                yield await asyncio.to_thread(self.look)
                due = time.monotonic() + LOOK_EVERY_S
                while (left := due - time.monotonic()) > 0:
                    if listener is None:  # not even the account's folder is there
                        await asyncio.sleep(left)
                        break
                    try:
                        heard = await asyncio.to_thread(
                            listener.watch, 200, 50, int(left * 1000) + 1, stop
                        )
                    except (OSError, RuntimeError):
                        log.warning("listening to %s ended", self.root, exc_info=True)
                        listener = None
                        continue
                    if not isinstance(heard, set):
                        break
                    moved = await asyncio.to_thread(self._changed, {path for _, path in heard})
                    if moved is None:
                        break
                    if moved:
                        yield moved
        finally:
            stop.set()  # the thread that listens ends too
            await asyncio.shield(asyncio.to_thread(self.save))

    def _listen(self) -> RustNotify | None:
        """Listen to the conversations, or to the account's folder until it has some."""
        for folder in (self.root, self._folder):
            if os.path.isdir(folder):
                try:
                    return RustNotify([str(folder)], False, False, 0, folder == self.root, True)
                except (OSError, RuntimeError):
                    log.warning("cannot listen to %s", folder, exc_info=True)
        return None

    def _changed(self, paths: set[str]) -> frozenset[str] | None:
        """Read these files on. ``None``: a folder came or went, so all must be looked at."""
        moved = set()
        for path in sorted(paths):
            where = os.path.relpath(path, self.root)
            parts = tuple(where.split(os.sep))
            if parts[0] == "..":
                continue
            if not self._is_file(parts):
                if where == "." or (self._leads_to_files(parts) and not os.path.isfile(path)):
                    return None
                continue
            name = self._program.name_of(parts)
            if name is None:
                continue
            with self._lock:
                before = self._found.get(name.id)
                if before is None or before.gone or self._inside(before.path) != where:
                    return None  # new, back again, or the same chat in another folder
                if not os.path.exists(path):
                    return None  # deleted, or moved to another folder
                self._read(name.id, where)
                if self._found[name.id] != before:
                    moved.add(name.id)
        return frozenset(moved)

    def _is_file(self, parts: tuple[str, ...]) -> bool:
        return any(
            len(parts) == len(pattern) and all(map(fnmatchcase, parts, pattern))
            for pattern in self._program.patterns
        )

    def _leads_to_files(self, parts: tuple[str, ...]) -> bool:
        return any(
            len(parts) < len(pattern) and all(map(fnmatchcase, parts, pattern))
            for pattern in self._program.patterns
        )

    def _known(self) -> dict[str, dict[str, Row]]:
        if self._files is None:
            self._files = self._keep.load()
        return self._files

    def _inside(self, path: Path) -> str:
        return os.path.relpath(path, self.root)

    def _list(self) -> dict[str, str]:
        """Bring what is known in line with the files there are, without reading more than
        openings. Returns where the file of each conversation lies."""
        faults: dict[str, str] = {}
        there: dict[str, tuple[str, os.stat_result]] = {}
        for where, stat in _walk(self.root, self._program.patterns, faults):
            name = self._program.name_of(tuple(where.split(os.sep)))
            # The same chat in two folders: the one written last, as after a move.
            if name and (
                name.id not in there
                or (stat.st_mtime_ns, where) > (there[name.id][1].st_mtime_ns, there[name.id][0])
            ):
                there[name.id] = (where, stat)
        with self._lock:
            if self._files is None:
                self._remember()
            if "" in faults and not self._found and self._has_none():
                del faults[""]
            self._note_faults(faults)
            for id, (where, stat) in there.items():
                self._meet(id, where, stat)
            for id, found in list(self._found.items()):
                if id not in there and not found.gone:
                    if self._fault_over(self._inside(found.path)):
                        self._found[id] = replace(found, confirmed=False)
                    else:
                        self._found[id] = replace(found, confirmed=True, gone=True)
            listed = {id: where for id, (where, _) in there.items()}
            self._forget_earlier_places(listed)
            return listed

    def _forget_earlier_places(self, listed: Mapping[str, str]) -> None:
        """The rows of a file that is deleted, while its chat goes on in another folder."""
        earlier = []
        for where in self._known():
            name = self._program.name_of(tuple(where.split(os.sep)))
            moved = name and listed.get(name.id, where) != where
            if moved and not os.path.exists(self.root / where) and not self._fault_over(where):
                earlier.append(where)
        for where in earlier:
            del self._known()[where]
            self._unsaved.discard(where)
        if earlier:
            self._keep.save({}, drop=earlier)

    def _has_none(self) -> bool:
        """An account that is there and has no conversations yet."""
        try:
            return not any(entry.name == self.root.name for entry in os.scandir(self._folder))
        except OSError:
            return False

    def _remember(self) -> None:
        """Begin from the disposable file, so that what cannot be read now is still known."""
        newest: dict[str, tuple[int, str]] = {}
        for where, rows in self._known().items():
            name = self._program.name_of(tuple(where.split(os.sep)))
            if name and rows:
                written = max(row.seen.written_ns for row in rows.values())
                newest[name.id] = max(newest.get(name.id, (0, "")), (written, where))
        for id, (_, where) in newest.items():
            self._give(id, where, confirmed=False)

    def _meet(self, id: str, where: str, stat: os.stat_result) -> None:
        """A file that is there. Its opening is read if the first line is enough for it."""
        found = self._found.get(id)
        rows = self._known().get(where, {})
        if self._program.opens_with_first_line and "opening" not in rows:
            self._read(id, where, whole=False)
            found = self._found.get(id)
        if found is None or found.path != self.root / where or found.facts is None or found.gone:
            self._give(id, where, stat=stat, confirmed=where not in self._faults)
        elif not found.confirmed and Seen.of(stat) == _seen(rows):
            self._found[id] = replace(found, confirmed=where not in self._faults)

    def _to_read(self, listed: Mapping[str, str]) -> Iterator[tuple[str, str | None]]:
        """Each conversation, newest first, and where it lies if it is to be read whole."""
        since, chats = datetime.now(UTC) - self._recent, 0
        for found in sorted(self._found.values(), key=lambda one: one.written_at, reverse=True):
            if found.id not in listed:
                continue
            kind = found.opening.kind if found.opening else "chat"
            is_chat = not found.parent_id and kind == "chat"
            chats += is_chat
            whole = (
                found.written_at > since
                or (is_chat and chats <= self._newest)
                or found.id in self._wanted
            )
            yield found.id, listed[found.id] if whole else None

    def _read(self, id: str, where: str, *, whole: bool = True) -> None:
        """Read a file on, if it has changed. If that fails, it stays as last known."""
        rows = self._known().get(where, {})
        path, hidden = self.root / where, self._hidden.get(id, ())
        needed = {fact.name for fact in self._program.facts} if whole else {"opening"}
        try:
            stat = path.stat()
            if not needed <= rows.keys() or any(
                rows[name].seen != Seen.of(stat) or not rows[name].hides(hidden) for name in needed
            ):
                rows = (rows if not whole else {}) | read_on(
                    path,
                    self._program,
                    rows,
                    hidden=hidden,
                    helper=len(where.split(os.sep)) > 2 and bool(self._parent(where)),
                    first_line_only=not whole,
                )
                if any(row.line for row in rows.values()) or whole:
                    self._known()[where] = rows
                    self._unsaved.add(where)
        except FileNotFoundError:
            return  # deleted just now; the next look tells whether it lies elsewhere
        except OSError as exc:
            self._faults[where] = self._fault(where, _why(exc))
            if found := self._found.get(id):
                self._found[id] = replace(found, confirmed=False)
            else:
                log.warning("could not read %s: %s", path, exc)
            return
        self._faults.pop(where, None)
        self._give(id, where, stat=stat)

    def _parent(self, where: str) -> str | None:
        name = self._program.name_of(tuple(where.split(os.sep)))
        return name.parent if name else None

    def _give(
        self,
        id: str,
        where: str,
        *,
        stat: os.stat_result | None = None,
        confirmed: bool = True,
    ) -> None:
        """Make the conversation from the rows of its file."""
        rows = self._known().get(where, {})
        seen = Seen.of(stat) if stat else _seen(rows)
        assert seen is not None
        given = {}
        for fact in self._program.facts:
            if row := rows.get(fact.name):
                try:
                    given[fact.name] = fact.give(row.note)
                except Exception:  # a note left half by a line that was not understood
                    log.warning("no %s from %s", fact.name, where, exc_info=True)
        opening = given.get("opening") if "opening" in rows and rows["opening"].line else None
        whole = len(rows) == len(self._program.facts)
        if whole:
            given["opening"] = opening or Opening()
            given["folder"] = given.get("folder") or given["opening"].folder
        self._found[id] = Conversation(
            id,
            self.root / where,
            self._parent(where) or (opening.parent_id if opening else None),
            datetime.fromtimestamp(seen.written_ns / 1e9, UTC),
            seen.size,
            opening,
            Facts(**given) if whole else None,
            max((row.skipped for row in rows.values()), default=0),
            confirmed,
        )

    def _fault(self, where: str, why: str) -> Fault:
        earlier = self._faults.get(where)
        return Fault(where, why, earlier.since if earlier else datetime.now(UTC))

    def _note_faults(self, folders: Mapping[str, str]) -> None:
        """Folders that failed in this look. A file's own fault stays until it is read."""
        files = {
            where: fault
            for where, fault in self._faults.items()
            if self._is_file(tuple(where.split(os.sep))) and os.path.exists(self.root / where)
        }
        self._faults = files | {where: self._fault(where, why) for where, why in folders.items()}
        for where, why in folders.items():
            log.warning("could not list %s: %s", self.root / where, why)

    def _fault_over(self, where: str) -> Fault | None:
        """The fault of the file or of a folder above it."""
        parts = where.split(os.sep)
        above = (os.sep.join(parts[:count]) for count in range(len(parts), -1, -1))
        return next((self._faults[one] for one in above if one in self._faults), None)

    def _may_hide(self, id: str) -> Fault | None:
        """A fault that this conversation may lie behind. A file tells by its name which one
        it is, so another's fault says nothing; a folder's may hide any."""
        for where, fault in self._faults.items():
            parts = tuple(where.split(os.sep))
            name = self._program.name_of(parts) if self._is_file(parts) else None
            if name is None or name.id == id:
                return fault
        return None

    def _fault_of(self, where: str) -> Fault:
        return self._fault_over(where) or self._fault(where, "the file went away")


def _seen(rows: Mapping[str, Row]) -> Seen | None:
    return max((row.seen for row in rows.values()), key=lambda seen: seen.written_ns, default=None)


def _plain(lines: Lines) -> Lines:
    return tuple((int(first), int(last)) for first, last in lines)


def _why(exc: OSError) -> str:
    return exc.strerror or type(exc).__name__


def _walk(
    root: Path, patterns: Collection[tuple[str, ...]], faults: dict[str, str], inside: str = ""
) -> Iterator[tuple[str, os.stat_result]]:
    """The files that match, with the folders that could not be listed put in ``faults``."""
    try:
        with os.scandir(root / inside) as entries:
            listed = list(entries)
    except NotADirectoryError:
        return  # a file where another chat has a folder
    except OSError as exc:
        if not (inside and isinstance(exc, FileNotFoundError)):  # deleted just now
            faults[inside] = _why(exc)
        return
    for entry in listed:
        where = os.path.join(inside, entry.name)
        further = {
            pattern[1:]
            for pattern in patterns
            if len(pattern) > 1 and fnmatchcase(entry.name, pattern[0])
        }
        if any(len(p) == 1 and fnmatchcase(entry.name, p[0]) for p in patterns):
            try:
                yield where, entry.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                faults[where] = _why(exc)
        elif further and entry.is_dir():
            yield from _walk(root, further, faults, where)
