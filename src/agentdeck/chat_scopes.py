"""Stopping the programs a chat leaves running in its process group (#4926).

Every Claude worker runs in a transient systemd scope of its own (``worker_limits``,
#1546). What the chat starts lands in the same scope: preview web servers, a local
database, a dev server. Killing the worker's process group at release or park leaves any
program that detached itself (``setsid``, ``nohup … &``) running, and the scope with it. On
2026-11-30 26 such scopes held 36 programs, 1–31 days old, about 1.35 GB of RAM.

Who a scope belongs to is never read from its name: names are sanitized and cut, so two
worker keys can share one. Before each spawn the worker host writes a small entry per unit
(``note``) under ``<claude_workers.state_path>/chat-scopes/``: the account, the worker key
and the hash of the chat's session token (``containers.owner_id``). It outlives the worker
record, so a released chat still owns what it left. A scope spawned before that entry
existed is owned through ``AGENTDECK_SESSION_TOKEN`` in its programs' environment, only
when every program carries the same one; otherwise it is never stopped.

The web decides (``web.container_sweep``, the same pass and rule as the containers, #4884).
The runtime lists (``list_scopes``) and stops (``runtime_stop``): under the shared delivery
lock and every worker lock of the chat, so no send, spawn or voice wake starts the chat in
between, it checks again, sends SIGTERM to the programs the web saw, then stops the scope.
Each stop is logged to ``stopped.jsonl`` before its first signal and again after it, and a
runtime that died in between writes the missing result on its next start (``reconcile``).

Every read a stop rests on fails closed: a worker host that cannot answer, a process or
sub-group that cannot be read, a live page marker that cannot be read, or a user manager's
tree that is missing refuses the stop rather than reading as "nothing there". Each signal
goes through a pidfd opened and checked under the locks, so a reused PID never gets it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import containers, live_prototype
from .pid_watch import _pidfd_open, pidfd_send_signal

log = logging.getLogger(__name__)

LEDGER_DIR = "chat-scopes"
STOP_LOG = Path("~/.local/share/agentdeck/chat-scopes/stopped.jsonl")
SCOPE_PREFIX = "agentdeck-worker-"
TOKEN_ENV = "AGENTDECK_SESSION_TOKEN"
# A container's own processes: its container sweep stops it first (#4884).
CONTAINER_COMMANDS = frozenset({"conmon", "podman", "rootlessport", "slirp4netns", "pasta"})

STOP_GRACE_S = 10.0
SYSTEMCTL_TIMEOUT_S = 30.0
_POLL_S = 0.2
# An entry is written just before systemd makes its scope: a younger one is never pruned.
PRUNE_AFTER_S = 300.0

PROC_ROOT = Path("/proc")


class IncompleteRead(RuntimeError):
    """A scope, its processes or the user manager's tree could not all be read. Never act
    on part of it: what was not read may be a newer program or a container."""


def _gone_error(exc: OSError) -> bool:
    return isinstance(exc, (FileNotFoundError, ProcessLookupError))


def _is_scope(name: str) -> bool:
    return name.startswith(SCOPE_PREFIX) and name.endswith(".scope")


# --- who owns a scope: the entry written before each spawn ----------------------------------


def note(directory: Path | None, unit: str, *, account: str, key: str, token: str | None) -> None:
    """Remember who runs in ``unit``, before the spawn. Never fails a spawn."""
    if directory is None or not unit:
        return
    entry = {
        "unit": unit,
        "account": account,
        "key": key,
        "owner": containers.owner_id(token) if token else "",
        "at": time.time(),
    }
    path = directory / f"{unit}.json"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        scratch = path.with_suffix(".tmp")
        scratch.write_text(json.dumps(entry))
        scratch.replace(path)
    except OSError:
        log.warning("could not write chat scope entry %s", path, exc_info=True)


def read_entry(directory: Path, unit: str) -> dict[str, Any] | None:
    try:
        entry = json.loads((directory / f"{unit}.json").read_text())
    except (OSError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


def prune(directory: Path, loaded: Iterable[str], *, now: float | None = None) -> None:
    """Drop the entries of scopes systemd no longer holds, past ``PRUNE_AFTER_S``: an
    entry is written before its scope exists, so a young one may be for a spawn under way."""
    keep = set(loaded)
    cutoff = (time.time() if now is None else now) - PRUNE_AFTER_S
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if name.endswith(".json") and name[: -len(".json")] not in keep:
            path = directory / name
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < cutoff:
                    path.unlink()


# --- reading the scopes ----------------------------------------------------------------------


def user_root(cgroup_text: str, root: Path = containers.CGROUP_ROOT) -> Path | None:
    """The user manager's cgroup (``…/user@<uid>.service``) this process runs under."""
    for line in cgroup_text.splitlines():
        if line.startswith("0::"):
            parts = [part for part in line[3:].split("/") if part]
            for index, part in enumerate(parts):
                if part.startswith("user@") and part.endswith(".service"):
                    return root.joinpath(*parts[: index + 1])
    return None


def own_user_root() -> Path | None:
    try:
        return user_root((PROC_ROOT / "self" / "cgroup").read_text())
    except OSError:
        return None


def scope_dirs(base: Path | None) -> dict[str, Path]:
    """Every worker scope under the user manager, by unit name: at its top, or one group
    down. Raises ``IncompleteRead`` when the tree is unknown, missing, or any directory of
    it could not be read, since an empty or partial answer reads as scopes gone."""
    if base is None:
        raise IncompleteRead("the runtime does not run under the user's systemd manager")
    found: dict[str, Path] = {}
    try:
        with os.scandir(base) as listing:
            groups = [entry for entry in listing if entry.is_dir(follow_symlinks=False)]
        nested: list[os.DirEntry] = []
        for group in groups:
            if _is_scope(group.name):
                found.setdefault(group.name, Path(group.path))
                continue
            with os.scandir(group.path) as listing:
                nested.extend(listing)
        for entry in nested:
            if _is_scope(entry.name) and entry.is_dir(follow_symlinks=False):
                found.setdefault(entry.name, Path(entry.path))
    except OSError as exc:
        raise IncompleteRead(f"the user manager's tree could not be read: {exc}") from exc
    return found


def _loaded(unit: str, base: Path | None) -> bool | None:
    """Whether systemd still holds the scope, or None when that could not be read."""
    try:
        return unit in scope_dirs(base)
    except IncompleteRead:
        return None


@dataclass(frozen=True)
class Proc:
    pid: int
    start: str  # clock ticks after boot: with the pid, names one process for good
    command: str
    rss_bytes: int
    token: str | None = None  # AGENTDECK_SESSION_TOKEN in its environment

    @property
    def container(self) -> bool:
        head = self.command.split(" ", 1)[0]
        return os.path.basename(head) in CONTAINER_COMMANDS


def _start(proc_root: Path, pid: int) -> str | None:
    """The process's start ticks; None once it has exited. Raises ``IncompleteRead`` on
    any other read error, a ``stat`` line that does not parse included: only "no such
    process" means exited."""
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
    except OSError as exc:
        if _gone_error(exc):
            return None
        raise IncompleteRead(f"process {pid} could not be read: {exc}") from exc
    fields = stat[stat.rfind(")") + 2 :].split()
    if ")" not in stat or len(fields) <= 19 or not fields[19].isdigit():
        raise IncompleteRead(f"process {pid} has a stat line that does not parse")
    return fields[19]


def _read_proc(proc_root: Path, pid: int) -> Proc | None:
    start = _start(proc_root, pid)
    if start is None:
        return None
    base = proc_root / str(pid)
    try:
        command = (base / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        statm = (base / "statm").read_text().split()
        rss = int(statm[1]) * os.sysconf("SC_PAGE_SIZE") if len(statm) > 1 else 0
    except OSError as exc:
        if _gone_error(exc):
            return None
        raise IncompleteRead(f"process {pid} could not be read: {exc}") from exc
    except ValueError as exc:
        raise IncompleteRead(f"process {pid} could not be read: {exc}") from exc
    token = None
    try:
        for item in (base / "environ").read_bytes().split(b"\0"):
            if item.startswith(TOKEN_ENV.encode() + b"="):
                token = item.split(b"=", 1)[1].decode(errors="replace") or None
    except OSError as exc:
        if _gone_error(exc):
            return None
        # A process that is not dumpable hides its environment: no token, and so
        # (``owner_of``) no owner through the environment, which needs every program's.
    return Proc(pid, start, command.strip(), rss, token)


def read_procs(cgroup_dir: Path, proc_root: Path = PROC_ROOT) -> list[Proc] | None:
    """The processes in a scope and its sub-groups; None when the scope is gone. Raises
    ``IncompleteRead`` when any sub-group or process could not be read: every directory of a
    cgroup tree has a ``cgroup.procs``, so one without it was not read either. Only a process
    that exited is left out."""
    try:
        os.stat(cgroup_dir)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise IncompleteRead(f"{cgroup_dir.name} could not be read: {exc}") from exc
    errors: list[OSError] = []
    pids: list[int] = []
    for root, _dirs, files in os.walk(cgroup_dir, onerror=errors.append):
        if "cgroup.procs" not in files:
            raise IncompleteRead(f"{root} has no process list")
        try:
            pids.extend(int(word) for word in (Path(root) / "cgroup.procs").read_text().split())
        except (OSError, ValueError) as exc:
            raise IncompleteRead(f"{root} could not be read: {exc}") from exc
    if errors:
        raise IncompleteRead(f"{cgroup_dir.name} could not be read: {errors[0]}")
    return [proc for pid in dict.fromkeys(pids) if (proc := _read_proc(proc_root, pid))]


def boot_epoch(proc_root: Path = PROC_ROOT) -> float | None:
    try:
        for line in (proc_root / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def started_at(start: str, btime: float | None) -> float | None:
    if btime is None:
        return None
    try:
        return btime + int(start) / os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        return None


def owner_of(entry: Mapping[str, Any] | None, procs: Sequence[Proc]) -> tuple[str, str]:
    """``(owner hash, source)``: the spawn's entry, else one token every program agrees on."""
    if entry and entry.get("owner"):
        return str(entry["owner"]), "entry"
    tokens = {proc.token for proc in procs}
    if len(tokens) == 1 and None not in tokens and not entry:
        return containers.owner_id(tokens.pop()), "environment"
    return "", ""


@dataclass(frozen=True)
class Claims:
    """What running workers hold now: their scopes, and the chats they serve."""

    units: frozenset[str] = frozenset()
    owners: frozenset[str] = frozenset()


def claims(hosts: Mapping[Any, Any]) -> Claims:
    """Every account host's live, starting, held and spare workers, on every provider.
    Raises when one cannot be read or cannot answer: an unread host must refuse, not pass."""
    units: set[str] = set()
    owners: set[str] = set()
    for host in hosts.values():
        read = getattr(host, "scope_claims", None)
        if read is None:
            raise RuntimeError("a worker host cannot be checked")
        try:
            held_units, held_owners = read()
        except Exception:  # noqa: BLE001
            raise RuntimeError("a worker host could not be read") from None
        units.update(held_units)
        owners.update(held_owners)
    return Claims(frozenset(units), frozenset(owners))


@dataclass(frozen=True)
class Scope:
    unit: str
    owner: str
    source: str  # "entry" or "environment"
    procs: tuple[Proc, ...]
    memory_bytes: int | None = None
    oldest_at: float | None = None  # epoch seconds of its oldest and newest program
    newest_at: float | None = None
    account: str = ""
    key: str = ""

    @property
    def has_container(self) -> bool:
        return any(proc.container for proc in self.procs)

    def payload(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "owner": self.owner,
            "source": self.source,
            "account": self.account,
            "key": self.key,
            "memory_bytes": self.memory_bytes,
            "oldest_at": self.oldest_at,
            "newest_at": self.newest_at,
            "has_container": self.has_container,
            "procs": [
                {"pid": p.pid, "start": p.start, "command": p.command[:300], "rss": p.rss_bytes}
                for p in self.procs
            ],
        }


def _scope(
    unit: str,
    path: Path,
    entry: Mapping[str, Any] | None,
    procs: Sequence[Proc],
    *,
    btime: float | None,
) -> Scope:
    owner, source = owner_of(entry, procs)
    stamps = [stamp for p in procs if (stamp := started_at(p.start, btime)) is not None]
    relative = str(path).removeprefix(str(containers.CGROUP_ROOT))
    memory = containers.cgroup_memory(relative) if relative != str(path) else None
    return Scope(
        unit,
        owner,
        source,
        tuple(procs),
        memory,
        min(stamps) if len(stamps) == len(procs) and stamps else None,
        max(stamps) if len(stamps) == len(procs) and stamps else None,
        str((entry or {}).get("account") or ""),
        str((entry or {}).get("key") or ""),
    )


def list_scopes(
    held: Claims,
    ledger: Path,
    *,
    base: Path | None,
    proc_root: Path = PROC_ROOT,
) -> list[Scope]:
    """The scopes no running worker holds (``held``, read on the event loop by
    ``claims``), that hold programs and name a chat no running worker serves. Raises
    when this process is not under the user's systemd manager, or its tree could not all
    be read: an empty or partial list would prune entries. A scope whose programs could not
    all be read is left out, so it is never offered for a stop."""
    dirs = scope_dirs(base)
    prune(ledger, dirs)
    btime = boot_epoch(proc_root)
    found = []
    for unit, path in sorted(dirs.items()):
        if unit in held.units:
            continue
        try:
            procs = read_procs(path, proc_root)
        except IncompleteRead as exc:
            log.warning("chat scope %s is left alone: %s", unit, exc)
            continue
        if not procs:
            continue
        scope = _scope(unit, path, read_entry(ledger, unit), procs, btime=btime)
        if scope.owner and scope.owner not in held.owners:
            found.append(scope)
    return found


# --- the stop log ----------------------------------------------------------------------------


def _append(path: Path, entry: Mapping[str, Any]) -> None:
    target = path.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a") as handle:
        handle.write(json.dumps({"at": datetime.now(UTC).isoformat(), **entry}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def reconcile(path: Path, base: Path | None) -> int:
    """Write the result a stop never got because the runtime died during it. Returns how
    many it wrote."""
    target = path.expanduser()
    try:
        lines = target.read_text().splitlines()
    except OSError:
        return 0
    open_stops: dict[str, dict] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if entry.get("state") == "stopping":
            open_stops[entry["id"]] = entry
        else:
            open_stops.pop(entry["id"], None)
    if not open_stops:
        return 0
    try:
        loaded = scope_dirs(base)
    except IncompleteRead as exc:
        # Left open: "stopped" is written only for a unit a full read shows is gone.
        log.warning("left %d unfinished chat scope stops as they are: %s", len(open_stops), exc)
        return 0
    for stop_id, entry in open_stops.items():
        unit = entry.get("unit", "")
        try:
            _append(
                target,
                {
                    "id": stop_id,
                    "unit": unit,
                    "state": "unfinished" if unit in loaded else "stopped",
                    "note": "written after a runtime restart cut the stop short",
                },
            )
        except OSError:
            log.warning("could not append to %s", target, exc_info=True)
    return len(open_stops)


# --- the runtime's stop ----------------------------------------------------------------------


def _gone(proc_root: Path, pid: int, start: str) -> bool:
    try:
        return _start(proc_root, pid) != start
    except IncompleteRead:
        return False  # not shown gone: the scope stop after the grace wait ends it


class _Pidfd:
    """One process held by a pidfd: a signal through it reaches that process or none."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def send_signal(self, sig: int) -> None:
        pidfd_send_signal(self.fd, sig)

    def close(self) -> None:
        os.close(self.fd)


def _pin_process(pid: int) -> Any:
    """A handle on the process now holding ``pid``; ProcessLookupError once it exited."""
    return _Pidfd(_pidfd_open(pid))


async def _systemctl_stop(unit: str) -> tuple[bool, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            "systemctl",
            "--user",
            "stop",
            unit,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return False, str(exc)
    try:
        _, err = await asyncio.wait_for(process.communicate(), SYSTEMCTL_TIMEOUT_S)
    except TimeoutError:
        process.kill()
        await process.wait()
        return False, f"systemctl stop timed out after {SYSTEMCTL_TIMEOUT_S:.0f} s"
    if process.returncode != 0:
        return False, err.decode(errors="replace").strip() or "systemctl stop failed"
    return True, ""


@dataclass
class StopRequest:
    unit: str
    owner: str
    pids: Sequence[tuple[int, str]]
    idle_after_s: float | None
    reason: str
    actor: str = "sweep"
    session_keys: Sequence[str] = field(default_factory=tuple)
    # The chat ids whose live prototype page keeps the programs, if viewed after this time.
    chat_ids: Sequence[str] = field(default_factory=tuple)
    keep_if_viewed_after: float | None = None
    # When the web read the chats: a leg active since then refuses, on every stop reason.
    looked_at: float | None = None


async def runtime_stop(
    hosts: Mapping[Any, Any],
    ledger: Path,
    request: StopRequest,
    *,
    serialized: Any,
    base: Path | None,
    views: Any = None,
    proc_root: Path = PROC_ROOT,
    log_path: Path = STOP_LOG,
    stop_unit: Any = _systemctl_stop,
) -> dict[str, Any]:
    """Check once more, then stop one scope's programs. The check runs under the delivery
    lock (``serialized``) and takes the worker lock of every leg of the chat, on every
    provider and spare, as a voice wake does; a lock already held (a send, a start or a
    wake under way) refuses rather than waits. It then takes the live page view lock
    (``views``), so a page view lands either before the check or after the signals. The
    SIGTERMs go out under those locks, each through a pidfd pinned and checked in the
    check; the grace wait and the scope stop run under no lock at all, since a send takes
    the delivery lock and then the worker lock, so either held through a slow stop would
    stall every delivery on the deck. A respawn meanwhile gets a scope of its own, so
    nothing it starts is in the one being stopped."""
    taken: list[asyncio.Lock] = []
    plan: dict[str, Any] = {}

    async def check() -> None:
        try:
            owners, legs = _chat_legs(hosts, request)
        except Exception as exc:  # noqa: BLE001 -- unread: refuse
            plan.update(stopped=False, reason=str(exc) or "the workers could not be read")
            return
        seen: set[int] = set()
        for _owner, lock, _row in legs:
            if id(lock) in seen:
                continue
            seen.add(id(lock))
            if not _free(lock):
                plan.update(stopped=False, reason="its chat is busy")
                return
            await lock.acquire()  # free: it does not wait
            taken.append(lock)
        if views is not None:
            await views.lock.acquire()  # held only for a moment by a page view
            taken.append(views.lock)
        plan.update(
            _check(hosts, ledger, request, owners, [row for *_, row in legs], views=views,
                   base=base, proc_root=proc_root, log_path=log_path)
        )  # fmt: skip

    try:
        await serialized(check)
        if "targets" not in plan:
            return plan
        _signal(plan["handles"])
    finally:
        for handle in plan.get("handles", ()):
            with contextlib.suppress(OSError):
                handle.close()
        while taken:
            taken.pop().release()
    return await _finish(request, plan, base=base, proc_root=proc_root, log_path=log_path,
                         stop_unit=stop_unit)  # fmt: skip


def _free(lock: asyncio.Lock) -> bool:
    """Whether ``acquire`` takes the lock without waiting. ``locked()`` alone is False in
    the moment after a release that already woke a waiter, and an acquire then queues
    behind it under the delivery lock; any waiter, even a cancelled one, counts as busy."""
    return not lock.locked() and not getattr(lock, "_waiters", None)


def _chat_legs(
    hosts: Mapping[Any, Any], request: StopRequest
) -> tuple[set[str], list[tuple[str, Any, Mapping[str, Any]]]]:
    """Every record, on every provider's host, that serves the chat: one the web named by
    session key, or one under a token hash already found, until no new hash turns up. A
    chat that moved to a new leg may still use what its old leg started. Each leg is
    ``(token hash or "", key lock, snapshot row)``. Raises when a host cannot answer."""
    owners = {request.owner}
    while True:
        legs: list[tuple[str, Any, Mapping[str, Any]]] = []
        for host in hosts.values():
            read = getattr(host, "scope_legs", None)
            if read is None:
                raise RuntimeError("a worker host cannot be checked")
            try:
                legs.extend(read(tuple(request.session_keys), frozenset(owners)))
            except Exception:  # noqa: BLE001
                raise RuntimeError("a worker host could not be read") from None
        more = {owner for owner, _lock, _row in legs if owner} - owners
        if not more:
            return owners, legs
        owners |= more


def _viewed(views: Any, chat_id: str) -> float | None:
    """The last live page view: the runtime's own record when there is one."""
    return views.at(chat_id) if views is not None else live_prototype.viewed_at(chat_id)


def _check(
    hosts: Mapping[Any, Any],
    ledger: Path,
    request: StopRequest,
    owners: set[str],
    rows: Sequence[Mapping[str, Any]],
    *,
    views: Any,
    base: Path | None,
    proc_root: Path,
    log_path: Path,
) -> dict[str, Any]:
    """A refusal, or ``targets``, their pinned ``handles`` and ``id`` once the stop's
    intent is on disk."""
    try:
        held = claims(hosts)
    except Exception as exc:  # noqa: BLE001 -- unread: refuse
        return {"stopped": False, "reason": str(exc) or "the workers could not be read"}
    if request.unit in held.units or owners & held.owners:
        return {"stopped": False, "reason": "its chat is running"}
    busy = containers.busy_reason(rows, idle_after_s=request.idle_after_s, now=time.time())
    if busy:
        return {"stopped": False, "reason": busy}
    if request.looked_at is not None and any(
        float(row.get(name) or 0.0) >= request.looked_at
        for row in rows
        for name in ("last_activity_at", "last_delivery_at", "last_result_at")
    ):
        return {"stopped": False, "reason": "the chat was active since the sweep looked"}
    if request.keep_if_viewed_after is not None:
        try:
            seen = [_viewed(views, chat_id) for chat_id in request.chat_ids]
            settling = views is not None and any(map(views.settling, request.chat_ids))
        except OSError:
            return {"stopped": False, "reason": "its live page state could not be read"}
        if settling:
            return {"stopped": False, "reason": "the runtime started too lately to know"}
        if any(stamp is not None and stamp >= request.keep_if_viewed_after for stamp in seen):
            return {"stopped": False, "reason": "its live prototype page was open lately"}
    try:
        path = scope_dirs(base).get(request.unit)
        procs = read_procs(path, proc_root) if path is not None else None
    except IncompleteRead as exc:
        return {"stopped": False, "reason": f"its programs could not all be read: {exc}"}
    if not procs:
        return {"stopped": False, "reason": "it is not running"}
    if owner_of(read_entry(ledger, request.unit), procs)[0] != request.owner:
        return {"stopped": False, "reason": "it is not the chat the request named"}
    if any(proc.container for proc in procs):
        return {"stopped": False, "reason": "it holds a container"}
    wanted = {(int(pid), str(start)) for pid, start in request.pids}
    current = {(proc.pid, proc.start) for proc in procs}
    if current - wanted:
        return {"stopped": False, "reason": "it started programs since the sweep looked"}
    pinned = _pin((proc for proc in procs if (proc.pid, proc.start) in wanted), proc_root)
    if isinstance(pinned, str):
        return {"stopped": False, "reason": pinned}
    if not pinned:
        return {"stopped": False, "reason": "it is not running"}
    targets = [proc for proc, _handle in pinned]
    handles = [handle for _proc, handle in pinned]
    stop_id = uuid.uuid4().hex[:12]
    entry = {
        "id": stop_id,
        "unit": request.unit,
        "chats": list(request.session_keys),
        "reason": request.reason,
        "by": request.actor,
        "programs": [{"pid": p.pid, "command": p.command[:300]} for p in targets],
        "rss_bytes": sum(p.rss_bytes for p in targets),
    }
    try:
        _append(log_path, {**entry, "state": "stopping"})
    except OSError as exc:
        _close(handles)
        return {"stopped": False, "reason": f"could not write the stop log: {exc}"}
    return {"targets": targets, "handles": handles, "id": stop_id}


def _pin(targets: Iterable[Proc], proc_root: Path = PROC_ROOT) -> list[tuple[Proc, Any]] | str:
    """A pidfd on each target, its start ticks read again after opening it: the pidfd then
    names that very process. One that exited is left out. Any other failure, or a PID now
    held by a different process, closes them all and answers the refusal."""
    pinned: list[tuple[Proc, Any]] = []
    for proc in targets:
        try:
            handle = _pin_process(proc.pid)
        except ProcessLookupError:
            continue
        except OSError as exc:
            _close(held for _proc, held in pinned)
            return f"its programs could not be pinned: {exc}"
        try:
            start = _start(proc_root, proc.pid)
        except IncompleteRead as exc:
            _close([handle, *(held for _proc, held in pinned)])
            return f"its programs could not all be read: {exc}"
        if start is None:
            _close([handle])
            continue
        if start != proc.start:
            _close([handle, *(held for _proc, held in pinned)])
            return "it started programs since the sweep looked"
        pinned.append((proc, handle))
    return pinned


def _close(handles: Iterable[Any]) -> None:
    for handle in handles:
        with contextlib.suppress(OSError):
            handle.close()


def _signal(handles: Sequence[Any]) -> None:
    for handle in handles:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            handle.send_signal(signal.SIGTERM)


async def _finish(
    request: StopRequest,
    plan: Mapping[str, Any],
    *,
    base: Path | None,
    proc_root: Path,
    log_path: Path,
    stop_unit: Any,
) -> dict[str, Any]:
    targets: list[Proc] = plan["targets"]
    deadline = time.monotonic() + STOP_GRACE_S
    while time.monotonic() < deadline and not all(
        _gone(proc_root, p.pid, p.start) for p in targets
    ):
        await asyncio.sleep(_POLL_S)
    ok, detail = True, ""
    if _loaded(request.unit, base) is not False:
        ok, detail = await stop_unit(request.unit)
        if not ok and _loaded(request.unit, base) is False:
            ok, detail = True, ""  # it emptied and was collected meanwhile
    with contextlib.suppress(OSError):
        _append(
            log_path,
            {"id": plan["id"], "unit": request.unit, "state": "stopped" if ok else "failed",
             **({"error": detail} if detail else {})},
        )  # fmt: skip
    if ok:
        return {"stopped": True, "unit": request.unit, "programs": len(targets)}
    return {"stopped": False, "reason": detail}


# --- the web's decision ----------------------------------------------------------------------


def decide(
    scope: Mapping[str, Any],
    session_keys: Sequence[str],
    *,
    now: datetime,
    chat: Any,
    work_done: Any,
    idle_after_s: float,
    min_age_s: float,
    waiting: bool,
    viewed_at: float | None,
) -> tuple[str, str]:
    """``(stop, why)`` for one listed scope (its ``Scope.payload``): the containers' rule
    (``containers.chat_verdict``), after what keeps a chat's programs needed. Unknown never
    stops."""
    if scope.get("has_container"):
        return "", "it holds a container, which the container sweep stops first"
    # Its oldest program: one that keeps starting children (a reloader) still gets old.
    oldest = scope.get("oldest_at")
    if not isinstance(oldest, int | float) or now.timestamp() - oldest < min_age_s:
        return "", "it has not run long enough"
    if waiting:
        return "", "its chat waits on a wake-on"
    if viewed_at is not None and now.timestamp() - viewed_at < idle_after_s:
        return "", "its live prototype page was open lately"
    return containers.chat_verdict(
        session_keys, now=now, chat=chat, work_done=work_done, idle_after_s=idle_after_s
    )


def stop_pids(scope: Mapping[str, Any]) -> list[tuple[int, str]]:
    return [
        (int(proc["pid"]), str(proc["start"]))
        for proc in scope.get("procs") or ()
        if isinstance(proc, dict) and "pid" in proc and "start" in proc
    ]
