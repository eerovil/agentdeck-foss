"""The folder that keeps test runs' temp files off the deck's disk (#4143).

Tests are full of small synced writes. On the deck's btrfs disk they queue with its state
writes and stretch its commits to seconds, so ``AGENTDECK_JOB_SCRATCH`` names a folder on
another disk. A queued job waits, or moves to a remote lane, while that folder cannot be
used (``JobQueue._start_what_fits``). A chat cannot wait, so it starts with the runtime's
own ``TMPDIR`` then, and its runs there are the small focused ones.

Keep the path short: a Unix socket path has room for 107 characters, and
``/var/mnt/ssd/agentdeck-scratch`` was already too long for the suite's own sockets.

Queued jobs may instead use a fixed folder on the deck's own disk, chosen in a settings
file read at each start pass, so switching needs no runtime restart (#5148). On this host
the same suite took 2–3 min there against 15–19 min on the SATA scratch disk. Only the
production runtime reads that file: it does so only while ``AGENTDECK_JOB_SCRATCH`` is in
its own environment, which every job, chat and test run has stripped. Chats keep the
environment's folder: a Codex app-server is shared and outlives any one chat.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

JOB_SCRATCH_ENV = "AGENTDECK_JOB_SCRATCH"
# That disk may hold other things too (here podman's storage), so jobs leave it this much.
JOB_SCRATCH_MIN_FREE_BYTES = 10 * 10**9
_MOUNTS = Path("/proc/self/mountinfo")

# The settings file for queued jobs (#5148): ``place = "default"`` (the folder above) or
# ``place = "deck-disk"`` (``DECK_DISK_SCRATCH``). The file only picks one of the two, never
# names a path, so nothing a person types can point a job or the janitor elsewhere.
SETTINGS_ENV = "AGENTDECK_JOB_SCRATCH_SETTINGS"
DEFAULT_SETTINGS = Path("~/.config/agentdeck/job-scratch.toml")
DECK_DISK_SCRATCH = "/var/tmp/adjs"
DEFAULT_PLACE = "default"
DECK_DISK_PLACE = "deck-disk"
_PLACES = (DEFAULT_PLACE, DECK_DISK_PLACE)
_settings_cache: tuple[tuple[str, int, int, int], str, str | None] | None = None


@dataclass(frozen=True)
class ScratchChoice:
    """The folder a queued job would get now, checked once: bind it to the start."""

    folder: str
    problem: str | None


def scratch_root() -> str:
    """The configured folder, empty when this host sets none."""
    return os.environ.get(JOB_SCRATCH_ENV, "").strip()


def _disk_of(path: str) -> str:
    """What ``path`` is stored on: the device of its mount, or its ``st_dev`` off Linux.

    Not ``st_dev`` alone: two btrfs subvolumes of one disk report different ones.
    """
    real, mount_point, device = os.path.realpath(path), "", ""
    try:
        lines = _MOUNTS.read_text(encoding="utf-8").splitlines()
    except OSError:
        return str(os.stat(path).st_dev)
    for line in lines:
        before, _, after = line.partition(" - ")
        fields, tail = before.split(), after.split()
        if len(fields) < 5 or len(tail) < 2:
            continue
        mount = fields[4]
        inside = real == mount or real.startswith(mount.rstrip("/") + "/")
        if inside and len(mount) >= len(mount_point):  # A later mount hides an earlier one.
            mount_point, device = mount, tail[1]
    return device or str(os.stat(path).st_dev)


def settings_path() -> Path:
    return Path(os.environ.get(SETTINGS_ENV) or DEFAULT_SETTINGS).expanduser()


def _place() -> tuple[str, str | None]:
    """The settings file's place, or why it cannot be read; re-parsed only on a change."""
    global _settings_cache
    path = settings_path()
    try:
        info = path.stat()
    except FileNotFoundError:
        if path.is_symlink():  # a link to nothing is a setting gone wrong, not no setting
            return "", f"{path} links to a file that is not there"
        return DEFAULT_PLACE, None
    except OSError as exc:
        return "", f"{path} cannot be read: {exc}"
    key = (str(path), info.st_ino, info.st_mtime_ns, info.st_size)
    if _settings_cache is not None and _settings_cache[0] == key:
        return _settings_cache[1], _settings_cache[2]
    place, problem = "", None
    try:
        # An existing file must say its place: an empty one or a misspelt key is a setting
        # gone wrong, not a choice of the default.
        value = tomllib.loads(path.read_text(encoding="utf-8")).get("place")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        problem = f"{path} cannot be read: {exc}"
    else:
        if value in _PLACES:
            place = value
        else:
            problem = (
                f'{path}: place must be "{DEFAULT_PLACE}" or "{DECK_DISK_PLACE}", not {value!r}'
            )
    _settings_cache = (key, place, problem)
    return place, problem


def job_scratch_choice(deck_path: Path) -> ScratchChoice:
    """The folder a queued job gets now, and why it cannot have one if it cannot.

    No folder in this process's environment means this host sets none, or this is a job,
    chat or test run that had it stripped: then the settings file is never read.
    """
    root = scratch_root()
    if not root:
        return ScratchChoice("", None)
    place, problem = _place()
    if problem is not None:
        return ScratchChoice("", problem)
    if place == DECK_DISK_PLACE:
        folder = DECK_DISK_SCRATCH
        parent = os.path.dirname(folder)
        try:
            # Made only where its parent is on the deck's own disk, so never beneath an
            # unmounted mount point, nor on some other disk this place does not mean.
            if _disk_of(parent) != _disk_of(str(deck_path)):
                return ScratchChoice("", f"{parent} is not on the deck's own disk")
            os.makedirs(folder, mode=0o700, exist_ok=True)
            mine = private_folder(folder)
        except OSError as exc:
            return ScratchChoice("", f"{folder} cannot be made: {exc}")
        if not mine:
            return ScratchChoice("", f"{folder} is not a private folder of this user")
        return ScratchChoice(folder, _folder_problem(folder, deck_path, on_deck_disk=True))
    return ScratchChoice(root, _folder_problem(root, deck_path, on_deck_disk=False))


def private_folder(folder: str) -> bool:
    """Whether ``folder`` is a real folder (not a link) of this user that nobody else can
    reach. ``/var/tmp`` is shared, so anyone could plant the name first: as a link, jobs would
    write and the janitor would delete wherever it points (#5148). The janitor checks the same."""
    info = os.lstat(folder)
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def scratch_problem(deck_path: Path) -> str | None:
    """Why the environment's folder cannot take temp files now, or None when it can or none
    is set. Chats use this one; queued jobs use ``job_scratch_choice``.

    It is never created here: with the disk unmounted, that would put it on the disk
    beneath the mount point, which may well be the deck's own.
    """
    root = scratch_root()
    if not root:
        return None
    return _folder_problem(root, deck_path, on_deck_disk=False)


def _folder_problem(root: str, deck_path: Path, *, on_deck_disk: bool) -> str | None:
    try:
        if not os.path.isdir(root):
            return f"{root} is not there; is its disk mounted?"
        if (_disk_of(root) == _disk_of(str(deck_path))) != on_deck_disk:
            if on_deck_disk:
                return f"{root} is not on the deck's own disk"
            return f"{root} is on the deck's own disk; is its disk mounted?"
        if not os.access(root, os.W_OK | os.X_OK):
            return f"{root} is not writable"
        if shutil.disk_usage(root).free < JOB_SCRATCH_MIN_FREE_BYTES:
            return f"{root} is short of room"
    except OSError as exc:
        return f"{root} is unusable: {exc}"
    return None


def point_chat_temp_files(env: dict[str, str]) -> None:
    """Send a chat's own commands, direct test runs included, to the folder.

    The variable itself stays behind: a test run inside the chat must not read this
    host's setting, or its throwaway queues would judge their own temp folders by it.
    """
    root = scratch_root()
    env.pop(JOB_SCRATCH_ENV, None)
    if not root:
        return
    problem = scratch_problem(Path.home())
    if problem is None:
        env["TMPDIR"] = root
    else:
        log.warning("a chat keeps its TMPDIR: %s", problem)
