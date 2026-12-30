"""Which podman containers agent chats started, and stopping them once unneeded (#4884).

On 2026-11-30 containers agent Works had started and never stopped (prototypes, test
databases, screenshot servers, some weeks old) filled the host's swap, and the deck's own
SQLite calls stalled for seconds (#4876). Nothing knew whose they were.

A container is given an owner by three signals, first match wins:

1. **Tag.** Each Claude worker's environment names a small podman config file through
   ``CONTAINERS_CONF_OVERRIDE`` that adds two annotations to every container it creates:
   ``agentdeck.deck`` (which deck instance) and ``agentdeck.owner`` (a hash of the chat's
   session token). The token's binding to its session is durable (``session_tokens``), so
   the owner outlives the worker's record. The path is the same on every spawn of a
   record, so a spare booted for it keeps matching (``_take_spare`` compares the env).
2. **Compose folder.** ``docker compose`` stacks go through podman's socket and never see a
   worker's env, but carry ``com.docker.compose.project.working_dir``.
3. **Bind mount.** A mount source inside a ``.worktrees/<name>`` folder.

For 2 and 3 the owners are the chats this deck holds whose folder is that worktree. A
container no signal names, or whose named owner this deck cannot find, is *unowned*: it is
listed for a person, never stopped by the deck. One tagged by another deck instance is
*foreign* and left alone entirely. The keep list wins over every signal.

The owner says who made a container, not who runs it now. One a systemd service runs
(``running_service``) is meant to outlive its chat and is never swept, and a pod is stopped
only when every running container in it may be (``whole_pods``, #6463).

The web decides (``web.container_sweep``); the runtime makes every stop
(``runtime_stop``), under the shared delivery lock, after checking again.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DECK_ANNOTATION = "agentdeck.deck"
OWNER_ANNOTATION = "agentdeck.owner"
OVERRIDE_ENV = "CONTAINERS_CONF_OVERRIDE"
COMPOSE_DIR_LABEL = "com.docker.compose.project.working_dir"
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
WORKTREES = ".worktrees"

STOP_LOG = Path("~/.local/share/agentdeck/containers/stopped.jsonl")

# Podman clients have hung for days on this host (#4884's `soi-verify` runs).
LIST_TIMEOUT_S = 30.0
STOP_TIMEOUT_S = 25.0
STOP_GRACE_S = 10

CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_ROOT = Path("/proc")

# Services that run containers for whoever asks, so say nothing of one being wanted: the user
# manager itself, podman's socket, the deck's own, and unnamed ``systemd-run`` ones.
ASKED_SERVICES = ("user@*.service", "podman.service", "agentdeck*.service", "run-*.service")


def deck_id(state_path: Path | str) -> str:
    """This deck instance's name on its containers: a hash of its worker state folder.

    The canary and staging decks share this podman host but have their own state folders,
    so their tags never match production's."""
    resolved = os.path.realpath(os.path.expanduser(str(state_path)))
    return hashlib.sha256(resolved.encode()).hexdigest()[:12]


def owner_id(session_token: str) -> str:
    """The chat's name on its containers: a hash, so the token itself is never shown."""
    return hashlib.sha256(session_token.encode()).hexdigest()[:24]


def tag_file(directory: Path, deck: str, owner: str) -> Path | None:
    """The podman config file that tags a worker's containers, written if it changed.

    Returns None when it cannot be written: the worker then goes untagged, and its
    containers may still be found by their folder. Never fails a spawn."""
    path = directory / f"{owner}.conf"
    text = (
        "# Written by agentdeck.containers (#4884): names the chat that made a container.\n"
        "[containers]\n"
        f'annotations = ["{DECK_ANNOTATION}={deck}", "{OWNER_ANNOTATION}={owner}"]\n'
    )
    try:
        if path.is_file() and path.read_text() == text:
            return path
        directory.mkdir(parents=True, exist_ok=True)
        scratch = path.with_suffix(".tmp")
        scratch.write_text(text)
        scratch.replace(path)
    except OSError:
        log.warning("could not write container tag file %s", path, exc_info=True)
        return None
    return path


_warned_inherited = False


def tag_env(env: dict[str, str], directory: Path | None, deck: str, token: str | None) -> None:
    """Point ``env``'s podman at this chat's tag file, unless it already names one."""
    global _warned_inherited
    if directory is None or not deck or not token:
        return
    if env.get(OVERRIDE_ENV):
        if not _warned_inherited:
            _warned_inherited = True
            log.warning(
                "%s is set in the runtime's environment: chats' containers go untagged",
                OVERRIDE_ENV,
            )
        return
    path = tag_file(directory, deck, owner_id(token))
    if path is not None:
        env[OVERRIDE_ENV] = str(path)


# --- reading podman ------------------------------------------------------------------------


@dataclass(frozen=True)
class Container:
    id: str
    name: str
    running: bool
    started_at: datetime | None
    annotations: Mapping[str, str] = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    mounts: tuple[str, ...] = ()
    cgroup: str = ""
    memory_bytes: int | None = None  # RAM plus swap, from the container's cgroup
    pod: str = ""
    monitor_pid: int = 0  # its ``conmon``, which stays in the cgroup of whoever started it
    service: str | None = ""  # the systemd service that runs it; None when unread

    @property
    def short_id(self) -> str:
        return self.id[:12]

    @property
    def compose_project(self) -> str:
        return self.labels.get(COMPOSE_PROJECT_LABEL, "")

    @property
    def hint(self) -> str:
        """Where it came from, for a person: its compose folder or first mount."""
        return self.labels.get(COMPOSE_DIR_LABEL, "") or (self.mounts[0] if self.mounts else "")

    @property
    def hint_short(self) -> str:
        """The hint's last two folders, which fit a phone; the page shows the rest on hover."""
        parts = [part for part in self.hint.split("/") if part]
        return "/".join(parts[-2:])


def _stamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or value.startswith("0001-"):
        return None
    text = value.replace("Z", "+00:00")
    # podman writes nanoseconds; fromisoformat takes at most six digits.
    head, dot, rest = text.partition(".")
    if dot:
        digits = rest[: len(rest) - len(rest.lstrip("0123456789"))]
        text = f"{head}.{digits[:6]}{rest[len(digits) :]}"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def parse_inspect(rows: object) -> list[Container]:
    """``podman inspect`` output as containers; a row of another shape is skipped."""
    found = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or not isinstance(row.get("Id"), str):
            continue
        state = row.get("State") if isinstance(row.get("State"), dict) else {}
        conf = row.get("Config") if isinstance(row.get("Config"), dict) else {}
        mounts = row.get("Mounts") if isinstance(row.get("Mounts"), list) else []
        found.append(
            Container(
                id=row["Id"],
                name=str(row.get("Name") or "").lstrip("/"),
                running=bool(state.get("Running")),
                started_at=_stamp(state.get("StartedAt")),
                annotations=dict(conf.get("Annotations") or {}),
                labels=dict(conf.get("Labels") or {}),
                mounts=tuple(
                    str(m["Source"]) for m in mounts if isinstance(m, dict) and m.get("Source")
                ),
                cgroup=str(state.get("CgroupPath") or ""),
                pod=str(row.get("Pod") or ""),
                monitor_pid=pid if isinstance(pid := state.get("ConmonPid"), int) else 0,
            )
        )
    return found


def cgroup_memory(cgroup: str, root: Path = CGROUP_ROOT) -> int | None:
    """RAM plus swap a container's cgroup holds; ``podman stats`` leaves swap out."""
    if not cgroup:
        return None
    total = 0
    base = root / cgroup.lstrip("/")
    for name in ("memory.current", "memory.swap.current"):
        try:
            total += int((base / name).read_text().strip())
        except (OSError, ValueError):
            if name == "memory.current":
                return None
    return total


def service_of(cgroup: str) -> str:
    """The systemd service of its own a cgroup path lies in, or "" (a chat's scope, a login)."""
    for part in reversed(cgroup.strip().split("/")):
        if part.endswith(".service"):
            asked = any(fnmatch.fnmatchcase(part, pattern) for pattern in ASKED_SERVICES)
            return "" if asked else part
    return ""


def running_service(monitor_pid: int, root: Path = PROC_ROOT) -> str | None:
    """The service that runs a container, by its monitor's cgroup; None when unread.

    The container's own cgroup is always podman's, whoever started it."""
    if monitor_pid <= 0:
        return None
    try:
        lines = (root / str(monitor_pid) / "cgroup").read_text().splitlines()
    except OSError:
        return None
    path = next((line[3:] for line in lines if line.startswith("0::")), None)
    return None if path is None else service_of(path)


async def _podman(*args: str, timeout: float) -> tuple[int, str]:
    """Run podman off the event loop, killed at ``timeout``. (-1, why) on any failure."""
    try:
        process = await asyncio.create_subprocess_exec(
            "podman",
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return -1, str(exc)
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        return -1, f"podman {args[0]} timed out after {timeout:.0f} s"
    code = process.returncode if process.returncode is not None else -1
    return code, (out if code == 0 else err).decode(errors="replace")


async def inspect(ids: Sequence[str]) -> list[Container]:
    """These containers as podman sees them now, with memory. Raises when podman fails."""
    if not ids:
        return []
    code, text = await _podman("inspect", "--type", "container", *ids, timeout=LIST_TIMEOUT_S)
    if code != 0:
        raise RuntimeError(text.strip() or f"podman inspect exited {code}")
    containers = parse_inspect(json.loads(text or "[]"))
    return [
        replace(
            c,
            memory_bytes=await asyncio.to_thread(cgroup_memory, c.cgroup),
            service=await asyncio.to_thread(running_service, c.monitor_pid),
        )
        for c in containers
    ]


async def list_running() -> list[Container]:
    """Every running container. Raises when podman fails, so a sweep skips rather than guesses."""
    code, text = await _podman("ps", "-q", "--no-trunc", timeout=LIST_TIMEOUT_S)
    if code != 0:
        raise RuntimeError(text.strip() or f"podman ps exited {code}")
    ids = text.split()
    try:
        found = await inspect(ids)
    except RuntimeError:
        # One container gone since ``ps`` fails the whole batch (``--rm`` runs end often):
        # read them one by one, and skip the ones that are gone.
        found = []
        for one in ids:
            try:
                found.extend(await inspect([one]))
            except RuntimeError:
                continue
    return [c for c in found if c.running]


async def stop(container_id: str) -> tuple[bool, str]:
    code, text = await _podman(
        "stop", "-t", str(STOP_GRACE_S), container_id, timeout=STOP_TIMEOUT_S
    )
    return code == 0, text.strip()


def log_stop(entry: Mapping[str, Any], path: Path = STOP_LOG) -> None:
    """One line per stop the deck made, for a person asking where a container went."""
    target = path.expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as handle:
            handle.write(json.dumps({"at": datetime.now(UTC).isoformat(), **entry}) + "\n")
    except OSError:
        log.warning("could not append to %s", target, exc_info=True)


# --- who owns it ---------------------------------------------------------------------------


def worktree_root(path: str) -> str | None:
    """The ``…/.worktrees/<name>`` folder ``path`` lies in, resolved; or None."""
    if not path:
        return None
    parts = Path(os.path.realpath(os.path.expanduser(path))).parts
    for index, part in enumerate(parts[:-1]):
        if part == WORKTREES:
            return str(Path(*parts[: index + 2]))
    return None


def kept(container: Container, patterns: Iterable[str]) -> bool:
    """Whether the keep list names it, by container name or compose project."""
    names = [container.name, container.compose_project]
    return any(name and fnmatch.fnmatchcase(name, p) for p in patterns for name in names)


# Attribution kinds.
KEPT = "kept"
FOREIGN = "foreign"
TAGGED = "tag"
COMPOSE = "compose"
MOUNT = "mount"
UNOWNED = "unowned"


@dataclass(frozen=True)
class Owner:
    kind: str
    session_keys: tuple[str, ...] = ()
    detail: str = ""  # the worktree, or why it is unowned


def attribute(
    container: Container,
    *,
    deck: str,
    sessions_by_owner: Mapping[str, str],
    sessions_by_worktree: Mapping[str, Sequence[str]],
    keep: Iterable[str],
) -> Owner:
    """Who this container belongs to, by the three signals in this module's docstring."""
    if kept(container, keep):
        return Owner(KEPT)
    tag_deck = container.annotations.get(DECK_ANNOTATION)
    tag_owner = container.annotations.get(OWNER_ANNOTATION)
    if tag_deck and tag_deck != deck:
        return Owner(FOREIGN, detail=tag_deck)
    if tag_deck and tag_owner:
        session = sessions_by_owner.get(tag_owner)
        if session:
            return Owner(TAGGED, (session,))
        # The tag names who made it; a folder never overrides that with another chat.
        return Owner(UNOWNED, detail="its chat is not known to this deck")
    lonely = ""
    for kind, paths in (
        (COMPOSE, (container.labels.get(COMPOSE_DIR_LABEL, ""),)),
        (MOUNT, container.mounts),
    ):
        for path in paths:
            root = worktree_root(path)
            if root is None:
                continue
            keys = tuple(sessions_by_worktree.get(root, ()))
            if keys:
                return Owner(kind, keys, root)
            lonely = lonely or root
    if lonely:
        return Owner(UNOWNED, detail=f"no chat of this deck works in {lonely}")
    return Owner(UNOWNED)


# --- whether to stop it --------------------------------------------------------------------


@dataclass(frozen=True)
class ChatFacts:
    """What the web knows of one owning chat, read fresh for the sweep."""

    working: bool
    last_activity: datetime | None  # None: unknown, so nothing is decided on it
    work_ids: tuple[str, ...] = ()
    works_known: bool = True  # False: its Works could not be told apart (ambiguous)


STOP_FINISHED = "work_finished"
STOP_CLOSED = "work_closed"
STOP_IDLE = "chat_idle"


@dataclass(frozen=True)
class Verdict:
    container: Container
    owner: Owner
    stop: str = ""  # STOP_FINISHED, STOP_CLOSED, STOP_IDLE, or "" to leave it
    why: str = ""


def service_reason(container: Container) -> str:
    """Why the sweep leaves a container to the service that runs it, or ""; unread leaves it."""
    if container.service is None:
        return "what runs it could not be read"
    return f"{container.service} runs it" if container.service else ""


def whole_pods(verdicts: Sequence[Verdict]) -> list[Verdict]:
    """The verdicts with no pod stopped in part: one container left keeps its whole pod."""
    left = {v.container.pod: v for v in reversed(verdicts) if v.container.pod and not v.stop}
    return [
        replace(v, stop="", why=f"{held.container.name} in its pod is left running")
        if v.stop and (held := left.get(v.container.pod))
        else v
        for v in verdicts
    ]


def decide(
    container: Container,
    owner: Owner,
    *,
    now: datetime,
    chat: Callable[[str], ChatFacts | None],
    work_done: Callable[[str], bool | None],
    work_closed: Callable[[str], bool | None],
    idle_after_s: float,
    closed_quiet_s: float,
    min_age_s: float,
    waiting: bool,
) -> Verdict:
    """Whether the deck should stop this owned container, and why; unknown never stops.

    Few Works get a Finish press (16% in December 2026), so for a container, unlike a chat's
    leftover programs, a closed issue is enough once every owning chat has been quiet for
    ``closed_quiet_s`` and none is ``waiting`` on a wake-on (#6385)."""
    if owner.kind not in (TAGGED, COMPOSE, MOUNT):
        return Verdict(container, owner)
    if held := service_reason(container):
        return Verdict(container, owner, why=held)
    started = container.started_at
    if started is None or (now - started).total_seconds() < min_age_s:
        return Verdict(container, owner, why="started recently")
    stop, why = chat_verdict(
        owner.session_keys, now=now, chat=chat, work_done=work_done, idle_after_s=idle_after_s
    )
    if stop or waiting:
        return Verdict(container, owner, stop, why)
    lasts = [facts.last_activity if (facts := chat(key)) else None for key in owner.session_keys]
    if all(last is not None and (now - last).total_seconds() >= closed_quiet_s for last in lasts):
        # The finish rule's own checks, with a closed issue in place of the press.
        closed, _ = chat_verdict(
            owner.session_keys, now=now, chat=chat, work_done=work_closed, idle_after_s=idle_after_s
        )
        if closed:
            return Verdict(
                container,
                owner,
                STOP_CLOSED,
                "every Work it belongs to is closed and its chats quiet",
            )
    return Verdict(container, owner, stop, why)


def chat_verdict(
    session_keys: Sequence[str],
    *,
    now: datetime,
    chat: Callable[[str], ChatFacts | None],
    work_done: Callable[[str], bool | None],
    idle_after_s: float,
) -> tuple[str, str]:
    """``(stop, why)`` from the owning chats alone: the rule containers and the programs a
    chat leaves in its process group (#4926) share. Unknown never stops."""
    facts = [chat(key) for key in session_keys]
    if not facts:
        return "", "it has no owning chat"
    if any(item is None for item in facts):
        return "", "an owning chat's state is unknown"
    known = [item for item in facts if item is not None]
    if any(item.working for item in known):
        return "", "an owning chat is working"
    # Every Work of every owning chat, its issue closed and Finish pressed for that close.
    work_ids = {work_id for item in known for work_id in item.work_ids}
    if (
        work_ids
        and all(item.works_known and item.work_ids for item in known)
        and all(work_done(work_id) is True for work_id in sorted(work_ids))
    ):
        return STOP_FINISHED, "every Work it belongs to is finished"
    lasts = [item.last_activity for item in known]
    if lasts and all(
        last is not None and (now - last).total_seconds() >= idle_after_s for last in lasts
    ):
        hours = idle_after_s / 3600
        return STOP_IDLE, f"its chats were idle over {hours:g} h"
    return "", "its chats are still in use"


# --- the runtime's half: check again under the delivery lock, then stop ---------------------


def worker_rows(hosts: Mapping[tuple[str, str], Any], session_keys: Iterable[str]) -> list[dict]:
    """Every runtime worker row, on any account host, that serves one of these chats."""
    wanted = set(session_keys)
    rows = []
    for host in hosts.values():
        try:
            snapshot = host.snapshot()
        except Exception:  # noqa: BLE001 -- an unreadable host must refuse, not pass
            raise RuntimeError(f"worker host {host.account.key} could not be read") from None
        for row in (snapshot.get("workers") or {}).values():
            session_id = row.get("session_id")
            if session_id and f"{host.account.key}:{session_id}" in wanted:
                rows.append(row)
    return rows


def busy_reason(
    rows: Iterable[Mapping[str, Any]], *, idle_after_s: float | None, now: float
) -> str:
    """Why a chat's worker still needs its container, or "" when none does."""
    for row in rows:
        if row.get("effective_activity") or row.get("turn_active"):
            return "a turn is running"
        if row.get("pending_interaction") or row.get("open_questions"):
            return "a question is waiting for a person"
        if row.get("pending_context_delivery_id"):
            return "a delivery is pending"
        if row.get("turn_open_at"):
            return "a turn is still owed an answer"
        if idle_after_s is not None:
            last = max(
                float(row.get(name) or 0.0)
                for name in ("last_activity_at", "last_delivery_at", "last_result_at")
            )
            if now - last < idle_after_s:
                return "the chat was active since the sweep looked"
    return ""


async def runtime_stop(
    hosts: Mapping[tuple[str, str], Any],
    *,
    container_id: str,
    session_keys: Sequence[str],
    expect_owner: str,
    idle_after_s: float | None,
    reason: str,
    actor: str,
    log_path: Path = STOP_LOG,
) -> dict[str, Any]:
    """Check once more, then stop one container. The caller holds the delivery lock.

    ``expect_owner`` is the ``agentdeck.owner`` annotation the web saw ("" for none): a
    container whose annotation changed, or that no longer runs, is not this request's."""
    try:
        rows = worker_rows(hosts, session_keys)
    except RuntimeError as exc:
        return {"stopped": False, "reason": str(exc)}
    busy = busy_reason(rows, idle_after_s=idle_after_s, now=time.time())
    if busy:
        return {"stopped": False, "reason": busy}
    try:
        current = await inspect([container_id])
    except (RuntimeError, ValueError) as exc:
        return {"stopped": False, "reason": f"could not read the container: {exc}"}
    if not current or not current[0].running:
        return {"stopped": False, "reason": "it is not running"}
    if current[0].annotations.get(OWNER_ANNOTATION, "") != expect_owner:
        return {"stopped": False, "reason": "it is not the container the request named"}
    # A person's press on the unowned list is their own word; only the sweep is held back.
    if actor == "sweep" and (held := service_reason(current[0])):
        return {"stopped": False, "reason": held}
    ok, detail = await stop(container_id)
    if ok:
        log_stop(
            {
                "id": container_id,
                "name": current[0].name,
                "reason": reason,
                "by": actor,
                "chats": list(session_keys),
            },
            log_path,
        )
        return {"stopped": True, "name": current[0].name}
    return {"stopped": False, "reason": detail or "podman stop failed"}
