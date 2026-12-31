"""sessions/<pid>.json registry parsing + /proc liveness.

Claude Code writes one registry file per process under
$CLAUDE_CONFIG_DIR/sessions/. Files linger after process death, so liveness
must be verified against /proc: the pid is alive *and* /proc/<pid>/stat
field 22 (starttime) matches the recorded ``procStart`` (pid-reuse guard).

Observed schema (CLI v2.1.198), all fields optional for us:
{pid, sessionId, cwd, startedAt, procStart, version, kind, entrypoint}
"""

from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

PROC_ROOT = Path("/proc")


@dataclass
class RegistryEntry:
    pid: int
    session_id: str
    cwd: Path | None
    started_at: datetime | None
    proc_start: str | None
    version: str | None
    kind: str | None
    entrypoint: str | None
    raw: dict = field(default_factory=dict, repr=False)
    # Its process has been seen gone, so nobody writes its file any more.
    ended: bool = field(default=False, compare=False, repr=False)


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# A file or folder this young may change again within the same clock tick, so what was read
# of it is not kept.
_SETTLED_S = 2.0
# How often the files of ended processes are looked at too, in case one was missed.
_EVERY_FILE_S = 300.0


@dataclass
class _Folder:
    """One sessions folder as last read."""

    lock: threading.Lock = field(default_factory=threading.Lock)  # one reader at a time
    signature: tuple | None = None  # None: list it again
    names: list[str] = field(default_factory=list)
    #: name -> (stat signature, entry, no more to be looked at); a None entry is malformed.
    files: dict[str, tuple[tuple, RegistryEntry | None, bool]] = field(default_factory=dict)
    entries: list[RegistryEntry] | None = None
    every_file_at: float = float("-inf")


_READ: dict[str, _Folder] = {}


def read_registry(config_dir: Path) -> list[RegistryEntry]:
    """Parse all sessions/*.json; malformed files are skipped, never fatal.

    The CLI leaves a file behind for every process that was killed, over 10,000 of them
    (#6889). Each look at a file lets go of the interpreter lock, and beside one busy thread
    waits to get it back: 37 ms became 20 s. So this looks only at the files of processes
    that may still run, at those whose number a new file carries, as a new process can get
    an ended one's number and its file, and at all of them now and then. Never call it on
    the event loop: ``known_registry`` is for there.
    """
    sessions_dir = config_dir / "sessions"
    folder = _READ.setdefault(str(sessions_dir), _Folder())
    with folder.lock:
        folder.entries = _read_folder(sessions_dir, folder)
        return folder.entries


def known_registry(config_dir: Path) -> list[RegistryEntry]:
    """What ``read_registry`` last gave, without looking at any file. Reads only the first time."""
    folder = _READ.get(str(config_dir / "sessions"))
    if folder is None or folder.entries is None:
        return read_registry(config_dir)
    return folder.entries


def _read_folder(sessions_dir: Path, folder: _Folder) -> list[RegistryEntry]:
    try:
        stat = os.stat(sessions_dir)
        signature = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
        fresh: set[str] = set()
        if signature != folder.signature:
            names = os.listdir(sessions_dir)
            # ``<pid>.json`` and ``<pid>.<hash>.key``: a start always makes a new key file.
            fresh = {name.partition(".")[0] for name in set(names).difference(folder.names)}
            folder.names = names
            settled = time.time() - stat.st_mtime > _SETTLED_S
            folder.signature = signature if settled else None
    except OSError:
        folder.signature, folder.names, folder.files = None, [], {}
        return []
    every_file = time.monotonic() - folder.every_file_at > _EVERY_FILE_S
    if every_file:
        folder.every_file_at = time.monotonic()
    before, kept = folder.files, {}
    entries: list[RegistryEntry] = []
    for name in sorted(name for name in folder.names if name.endswith(".json")):
        known = before.get(name)
        if known and known[1] and name.partition(".")[0] in fresh:
            known[1].ended = False  # its number runs again: look until its file is written
        elif known and known[2] and not every_file:
            kept[name] = known
            entries.append(known[1])
            continue
        path = os.path.join(sessions_dir, name)
        # Before the look: what the process wrote last is then in what is read.
        ended = known is not None and known[1] is not None and known[1].ended
        try:
            stat = os.stat(path)
        except OSError:
            continue
        signature = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        if known is not None and known[0] == signature:
            entry = known[1]
            kept[name] = (signature, entry, ended)
        else:
            try:
                entry = _read_entry(Path(path))
            except OSError as exc:
                log.debug("skipping unreadable registry file %s: %s", name, exc)
                continue
            if time.time() - stat.st_ctime > _SETTLED_S:
                kept[name] = (signature, entry, False)
        if entry is not None:
            entries.append(entry)
    folder.files = kept
    return entries


def _read_entry(path: Path) -> RegistryEntry | None:
    """One file parsed, ``None`` when malformed. Raises ``OSError`` when it cannot be read."""
    raw = path.read_bytes()
    try:
        data = json.loads(raw)
        pid = int(data["pid"])
        session_id = str(data["sessionId"])
    except (ValueError, TypeError, KeyError) as exc:
        log.debug("skipping malformed registry file %s: %s", path.name, exc)
        return None
    cwd = data.get("cwd")
    proc_start = data.get("procStart")
    return RegistryEntry(
        pid=pid,
        session_id=session_id,
        cwd=Path(cwd) if isinstance(cwd, str) else None,
        started_at=_parse_ts(data.get("startedAt")),
        proc_start=str(proc_start) if proc_start is not None else None,
        version=data.get("version"),
        kind=data.get("kind"),
        entrypoint=data.get("entrypoint"),
        raw=data,
    )


def proc_starttime(pid: int, proc_root: Path = PROC_ROOT) -> str | None:
    """Read /proc/<pid>/stat field 22 (starttime); None if the pid is gone."""
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
    except OSError:
        return None
    # comm (field 2) may contain spaces/parens — split after the last ')'
    _, _, rest = stat.rpartition(")")
    fields = rest.split()
    if len(fields) < 20:  # fields[0] is field 3; starttime (22) is fields[19]
        return None
    return fields[19]


# Up to this many processes are read one by one: listing all of ``/proc`` costs more.
_FEW = 50


def alive_among(
    entries: Iterable[RegistryEntry], proc_root: Path = PROC_ROOT
) -> list[RegistryEntry]:
    """Those of ``entries`` whose process runs, reading ``/proc`` only for numbers in use.

    ``is_alive`` for each of the 15,000 files left behind took 0.15 s alone, and over a
    minute beside a busy thread, at every start (#6753).
    """
    entries = [entry for entry in entries if not entry.ended]
    if len(entries) <= _FEW:
        return [entry for entry in entries if is_alive(entry, proc_root)]
    try:
        used = set(os.listdir(proc_root))
    except OSError:
        return [entry for entry in entries if is_alive(entry, proc_root)]
    running = []
    for entry in entries:
        if str(entry.pid) not in used:
            entry.ended = True  # as ``is_alive`` marks it, so its file is not read again
        elif is_alive(entry, proc_root):
            running.append(entry)
    return running


def session_deep_link(pid: int, proc_root: Path = PROC_ROOT) -> str | None:
    """The claude.ai/code URL for a live session, or None.

    Derived from the process's ``CLAUDE_CODE_SESSION_ACCESS_TOKEN`` — an
    ``sk-ant-si-<jwt>`` whose payload carries ``session_id`` as ``cse_<id>``;
    the web URL uses the ``session_<id>`` form. Only cloud/RC-spawned sessions
    carry the token, so a plain local ``claude`` returns None (no link). Mirrors
    the kanban poller's ``kanban_board.py:_session_url`` decode.

    We read the target's own environment (same uid), never a shared credential —
    this is navigation, not the send path.
    """
    try:
        environ = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    tok = ""
    for kv in environ.split(b"\0"):
        if kv.startswith(b"CLAUDE_CODE_SESSION_ACCESS_TOKEN="):
            tok = kv.split(b"=", 1)[1].decode("utf-8", "replace")
            break
    if "sk-ant-si-" not in tok:
        return None
    parts = tok.split("sk-ant-si-")[-1].split(".")
    if len(parts) < 2:
        return None
    pad = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        sid = json.loads(base64.urlsafe_b64decode(pad)).get("session_id", "")
    except (ValueError, json.JSONDecodeError):
        return None
    return f"https://claude.ai/code/session_{sid.split('_', 1)[-1]}" if sid else None


def is_alive(entry: RegistryEntry, proc_root: Path = PROC_ROOT) -> bool:
    """True iff the pid exists AND its starttime matches procStart."""
    if entry.ended:
        return False
    starttime = proc_starttime(entry.pid, proc_root)
    if starttime is None:
        # Not after a failed read, nor when the number has gone to another process: that
        # one may be about to write this file.
        entry.ended = not os.path.lexists(proc_root / str(entry.pid))
        return False
    # Without a procStart pid reuse cannot be ruled out: treat as dead (conservative).
    return starttime == entry.proc_start
