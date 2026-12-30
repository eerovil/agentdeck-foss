"""The shared staging deck, backed by a copy of production's state (#2250, spec #2249).

``scripts/staging.sh`` is the only entry point; this module is what it runs. One shared
staging deck (``~/agentdeck-staging`` on :8757) gets a writable copy of production's state
on request, runs any branch or commit on it, and reports every Work's classification so a
change to the Work read model is seen against the real Work population before it merges.

* ``refresh``  copies production's history database, GitHub cache and poller files into
  staging's own paths, scrubbing what would make staging act on production's behalf.
* ``deploy``   checks a ref out on staging (``staging-checkout.sh``).
* ``works save|diff``  saves ``/api/works/population`` and compares two saves.
* ``status`` / ``release`` / ``fence``  the lease, the snapshot, and the wall.

Production is only ever read. A wall that systemd puts around each staging program keeps it to
its own two folders, whatever commit it runs (``wall``, #6843); a ``gh`` that refuses keeps it off
GitHub, and ``check_isolation`` refuses the settings that act by themselves. Nothing in the
application itself asks whether it is staging.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

HOME = Path.home()
DATA = HOME / ".local" / "share" / "agentdeck"
CONFIG_DIR = HOME / ".config" / "agentdeck"
PROD_CONFIG = CONFIG_DIR / "config.toml"
STAGING_CONFIG = CONFIG_DIR / "config-staging.toml"
STAGING_DIR = Path(os.environ.get("AGENTDECK_STAGING_DIR", HOME / "agentdeck-staging"))
PROD_CHECKOUT = Path(os.environ.get("AGENTDECK_REPO", HOME / "agentdeck"))
UNIT_DIR = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "systemd" / "user"
LEASE_FILE = DATA / "staging-lease.json"
MANIFEST_FILE = DATA / "staging-snapshot.json"
WORKS_DIR = DATA / "staging-works"
#: The only two folders the test deck can write (the wall, below). Nothing of the live deck's.
OWN = HOME / ".local" / "share" / "agentdeck-staging"
OWN_CACHE = HOME / ".cache" / "agentdeck-staging"
STUB_DIR = OWN / "bin"
CODEX_OWN_FILES = ("installation_id", "auth.json")
RUNTIME_SOCKET = OWN / "run/runtime/codex-runtime.sock"

STAGING_WEB_UNIT = "agentdeck-staging.service"
STAGING_RUNTIME_UNIT = "agentdeck-staging-codex.service"
# The staging Work services twin (#4016, #4018): fenced like the web, started by hand.
STAGING_SERVICES_UNIT = "agentdeck-staging-services.service"
# The new core's hand-over of messages: it ends at once while today's core is the chosen one.
STAGING_RUNNER_UNIT = "agentdeck-staging-runner.service"
STAGING_UNITS = (
    STAGING_WEB_UNIT,
    STAGING_RUNTIME_UNIT,
    STAGING_RUNNER_UNIT,
    STAGING_SERVICES_UNIT,
)
#: The two that run agents' programs, which may write more with sending on.
AGENT_UNITS = (STAGING_RUNTIME_UNIT, STAGING_RUNNER_UNIT)
FENCE_DROPIN = "staging-fence.conf"
WALL_DROPIN = "staging-wall.conf"
GITHUB_CACHE = "github_metadata.sqlite3"

LEASE_TTL = timedelta(minutes=60)
#: The web supervisor gives a new version this long to start.
START_WITHIN_S = 300.0
STUB_REFUSAL = "staging: GitHub disabled"
# What would make a copy act on production's behalf, by table: deliver its scheduled messages or
# the new core's unsent ones, wake its chats, notify its phones, or accept its session tokens.
SCRUBS = {
    "scheduled_messages": "DELETE FROM scheduled_messages",
    "push_subscriptions": "DELETE FROM push_subscriptions",
    "push_vapid": "DELETE FROM push_vapid",
    "session_tokens": "DELETE FROM session_tokens",
    "core_sends": "DELETE FROM core_sends WHERE state IN ('waiting', 'handing over', 'taken')",
    "core_reasons": "DELETE FROM core_reasons",
    "core_joined": "DELETE FROM core_joined",
    # A chat that worked when it was copied would be woken as one whose turn was cut.
    "core_chats": "UPDATE core_chats SET working_since = NULL WHERE working_since IS NOT NULL",
}
# Copied from each poller instance, and nothing else from it: never `jobs/`, tokens,
# `card-control/`, `generations/`, `cycle.log` or turn files.
INSTANCE_FILES = ("poller.toml", "overlay.toml", "state.json", "controls.json")
#: The copy `refresh` made, which `deploy --same-data` starts a version from again.
COPY = OWN / "copy"
#: What the last copy put in use took the place of (`put-back`).
REPLACED = OWN / "replaced"
#: There while a copy is being put in use: no program of the test deck starts on half of one.
HALF_PLACED = OWN / "half-placed"
#: In the folder that covers a live one: a program that sees it is behind the wall.
WALL_MARK = ".the-test-decks-own"
# Config paths staging is meant to share with production: the agent accounts it monitors.
SHARED_FIELDS = {"accounts"}
_PATH_NAME = re.compile(r"(^|_)(path|dir|file|root)$")
_WORKS_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class StagingError(RuntimeError):
    """A refusal: printed as it is, and the command exits non-zero."""


# --- the wall -------------------------------------------------------------------------


def _expand_specifiers(value: str) -> str:
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    out, i = [], 0
    while i < len(value):
        if value[i] == "%" and i + 1 < len(value):
            spec = value[i + 1]
            out.append({"h": str(HOME), "t": runtime, "%": "%"}.get(spec, value[i : i + 2]))
            i += 2
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def unit_environment(unit: str, unit_dir: Path = UNIT_DIR) -> dict[str, str]:
    """The ``Environment=`` a user unit ends up with: its file, then its drop-ins in order."""
    files = [unit_dir / unit]
    dropins = unit_dir / f"{unit}.d"
    if dropins.is_dir():
        files += sorted(dropins.glob("*.conf"))
    env: dict[str, str] = {}
    for path in files:
        try:
            text = path.read_text()
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("Environment="):
                continue
            for item in shlex.split(line.removeprefix("Environment=")):
                key, sep, value = item.partition("=")
                if sep:
                    env[key] = _expand_specifiers(value)
    return env


def _wall_folders(own: Path, own_cache: Path) -> dict[Path, Path]:
    """The live deck's folders the test deck sees one of its own in place of."""
    return {
        DATA: own / "in-place-of-live/data",
        HOME / ".cache/agentdeck": own_cache / "in-place-of-live",
    }


def _codex_home(config: Any) -> Path | None:
    """The first Codex account's: ``CODEX_SQLITE_HOME`` is one folder, whatever their number."""
    homes = (Path(a.config_dir).expanduser() for a in config.accounts if a.provider == "codex")
    return next(homes, None)


def copy_codex_login(home: Path | None, target: Path = OWN / "codex") -> None:
    """Give the test deck's Codex its own copy of the two files it needs from its home.

    It does not start where it cannot write ``installation_id``. The login goes without its
    renewal key: a renewal that Codex could not save in the real home would log the live
    deck out, as the key works once. The copy is good until the login's next renewal is due.
    """
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in CODEX_OWN_FILES:
        if home is None or not (home / name).is_file():
            continue
        text = (home / name).read_text()
        if name == "auth.json":
            login = json.loads(text)
            if isinstance(login.get("tokens"), dict):
                login["tokens"]["refresh_token"] = ""
            text = json.dumps(login)
        (target / name).touch(mode=0o600)
        (target / name).write_text(text)  # in place: a running Codex has this very file mounted


def wall(unit: str, config: Any, *, own: Path = OWN, own_cache: Path = OWN_CACHE) -> str:
    """The drop-in that lets ``unit`` write its own folders and nothing else (#6843).

    The computer enforces it, whatever commit runs: the disk is read-only, the live deck's
    folders are covered by empty ones of the test deck's own, so a path nobody thought of lands
    there, and the live deck's sockets, systemd's and podman's are out of sight. The sockets the
    test deck's programs share are in its own folder: one in ``%t`` would be a stale mount after
    the other program's restart. With sending on, the runtime's agents may write the home folder,
    where they work and keep their logs, but still not the live deck's folders.
    """
    run = own / "run"
    env = {
        "XDG_RUNTIME_DIR": run,
        "TMPDIR": own / "tmp",
        # The user manager's names the live deck, and an agent works through its address.
        "AGENTDECK_URL": f"http://127.0.0.1:{config.server.port}",
        "AGENTDECK_WEB_WORKER_PID": run / "web/worker.pid",
        "AGENTDECK_CODEX_SOCKET": own / RUNTIME_SOCKET.relative_to(OWN),
        "AGENTDECK_SERVICES_SOCKET": run / "services/services.sock",
    }
    agents = config.inject.enabled and unit in AGENT_UNITS
    binds = _wall_folders(own, own_cache)
    codex = _codex_home(config)
    if not agents and codex is not None:
        # Codex keeps databases in its home and does not start without writing them.
        env["CODEX_SQLITE_HOME"] = own / "codex"
        binds |= {codex / name: own / "codex" / name for name in CODEX_OWN_FILES}
    writable = [own, own_cache, *((HOME, Path("/tmp"), Path("/var/tmp")) if agents else ())]
    kept = (PROD_CHECKOUT, CONFIG_DIR, UNIT_DIR, own / STUB_DIR.name)  # the last: the refusing gh
    # systemd skips a protection it cannot give without an error, so each program proves it first.
    proof = " && ".join(
        [f"test -e {live}/{WALL_MARK}" for live in _wall_folders(own, own_cache)]
        + [f"test ! -w {path}" for path in kept]
        + ["test ! -e %t/bus"]
        # An older checkout's `fence` names a stub that the wall hides, and the real gh is next.
        + [f"command -v gh | grep -qxF {own}/bin/gh"] * (unit not in AGENT_UNITS)
    )
    missing = "the wall or its refusing gh is missing: run scripts/staging.sh fence"
    lines = [
        "# Written by scripts/staging.sh fence (#6843): the wall. See docs/staging.md.",
        "[Service]",
        "RuntimeDirectory=",
        *(f"Environment={key}={value}" for key, value in env.items()),
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        *(f"ReadWritePaths={path.resolve()}" for path in writable),
        *(f"ReadOnlyPaths=-{path.resolve()}" for path in kept),
        *(f"BindPaths=-{ours.resolve()}:{live.resolve()}" for live, ours in binds.items()),
        "TemporaryFileSystem=%t",
        "BindPaths=-%t/agentdeck-speech.sock -%t/agentdeck-wake.sock",
        f"ExecStartPre=/bin/sh -c '{proof} || {{ echo \"{missing}\" >&2; exit 1; }}'",
        f"ExecStartPre=/usr/bin/test ! -e {own}/{HALF_PLACED.name}",
    ]
    return "\n".join(lines) + "\n"


def walls(
    config: Any, *, unit_dir: Path = UNIT_DIR, own: Path = OWN, own_cache: Path = OWN_CACHE
) -> dict[Path, str]:
    """Every staging unit's wall for ``config``, by the drop-in it belongs in."""
    return {
        unit_dir / f"{unit}.d" / WALL_DROPIN: wall(unit, config, own=own, own_cache=own_cache)
        for unit in STAGING_UNITS
    }


def install_wall(
    wanted: dict[Path, str], *, own: Path = OWN, own_cache: Path = OWN_CACHE
) -> list[Path]:
    for name in ("run/runtime", "run/web", "run/services", "tmp", "codex"):
        (own / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    (own / "run").chmod(0o700)  # the deck keeps no file cache in a folder others can write
    for ours in _wall_folders(own, own_cache).values():
        ours.mkdir(parents=True, exist_ok=True)
        (ours / WALL_MARK).touch()
    for path, text in wanted.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return list(wanted)


def config_paths(config: BaseModel, prefix: str = "") -> dict[str, Path]:
    """Every resolved path field in a config, by dotted name.

    A field counts as a path by its name (``*_path``, ``*_dir``, ``*_file``, ``root``,
    ``file``), so a section added later is compared without anyone editing this. An empty
    ``usage.shared_cache_dir`` resolves the way the deck resolves it.
    """
    from .providers.usage import shared_cache_dir

    found: dict[str, Path] = {}
    for name in type(config).model_fields:
        dotted = f"{prefix}{name}"
        if dotted in SHARED_FIELDS:
            continue
        value = getattr(config, name)
        if isinstance(value, BaseModel):
            found.update(config_paths(value, f"{dotted}."))
        elif isinstance(value, str) and _PATH_NAME.search(name):
            if dotted == "usage.shared_cache_dir":
                found[dotted] = shared_cache_dir(value)
            elif value:
                found[dotted] = Path(value).expanduser()
    return found


def _gh_on(path_value: str) -> Path | None:
    found = shutil.which("gh", path=path_value)
    return Path(found) if found else None


def check_isolation(
    staging_config: BaseModel, *, unit_dir: Path = UNIT_DIR, manager_path: str = ""
) -> tuple[list[str], list[str]]:
    """``(refusals, warnings)``: what would act for the live deck in spite of the wall.

    The wall keeps files, sockets and systemd away, but not the network. Refused: a staging
    ``gh`` that is not the refusing stub, and the settings that act by themselves.
    """
    refusals = []
    # The web and the Work services twin both run `gh` (#4016): each the refusing stub.
    for unit, name in ((STAGING_WEB_UNIT, "web's"), (STAGING_SERVICES_UNIT, "services twin's")):
        if unit == STAGING_SERVICES_UNIT and not (unit_dir / unit).exists():
            continue
        env = unit_environment(unit, unit_dir)
        # A unit without its own PATH runs with the service manager's.
        gh = _gh_on(env.get("PATH") or manager_path or os.environ.get("PATH", os.defpath))
        try:
            stubbed = gh is not None and STUB_REFUSAL in gh.read_text()
        except (OSError, UnicodeDecodeError):
            stubbed = False
        # One under a folder the wall covers is out of the program's sight: it runs the next one.
        covered = _wall_folders(OWN, OWN_CACHE)
        hidden = gh is not None and any(gh.is_relative_to(live) for live in covered)
        if hidden or not stubbed:
            refusals.append(
                f"the staging {name} gh is {gh or 'missing'}, not a refusing stub that it can see:"
                " run `scripts/staging.sh fence`"
            )
    settings = {
        "github_webhook.enabled": (staging_config.github_webhook.enabled, False),
        # It would force-push production's epic preview branches and comment on their issues.
        "epic_preview.enabled": (staging_config.epic_preview.enabled, False),
        # Production's podman containers are on this host too; staging holds none of its chats.
        "containers.enabled": (staging_config.containers.enabled, False),
        "poller.issue_refresh_interval_s": (staging_config.poller.issue_refresh_interval_s, 0),
        # Its copied project state may name the services loop, which opens real issues.
        "poller.file_issues": (staging_config.poller.file_issues, False),
        # It starts agents, sends them messages and submits jobs on the real accounts.
        "work_controller.enabled": (staging_config.work_controller.enabled, False),
    }
    for name, (value, wanted) in settings.items():
        if value != wanted:
            refusals.append(f"staging {name} is {value!r}; it must be {wanted!r}")
    warnings = []
    if staging_config.inject.enabled:
        warnings.append(
            "staging inject is ON: Send from staging reaches real chats. Turn it back off"
            " after the execution-canary test that needed it."
        )
    return refusals, warnings


def install_fence(
    *, unit_dir: Path = UNIT_DIR, stub_dir: Path = STUB_DIR, path_value: str
) -> list[Path]:
    """Write the refusing ``gh`` and the staging units' fence drop-ins; returns what it wrote.

    Drop-ins rather than the units themselves: the units are symlinked out of the staging
    worktree, so deploying an older commit would otherwise deploy an unfenced unit too.
    """
    stub_dir.mkdir(parents=True, exist_ok=True)
    stub = stub_dir / "gh"
    stub.write_text(
        "#!/bin/sh\n"
        "# The staging web's gh (#2250): staging never writes to or reads from GitHub.\n"
        f'echo "{STUB_REFUSAL}" >&2\n'
        "exit 1\n"
    )
    stub.chmod(0o755)
    entries = [
        str(stub_dir),
        *(p for p in path_value.split(os.pathsep) if p and p != str(stub_dir)),
    ]
    written = [stub]
    for unit, lines in {
        STAGING_WEB_UNIT: [
            f"Environment=AGENTDECK_GITHUB_CACHE={OWN_CACHE / GITHUB_CACHE}",
            f'Environment="PATH={os.pathsep.join(entries)}"',
        ],
        **dict.fromkeys(
            AGENT_UNITS, [f"Environment=AGENTDECK_GITHUB_CACHE={OWN_CACHE / GITHUB_CACHE}"]
        ),
        STAGING_SERVICES_UNIT: [
            f"Environment=AGENTDECK_GITHUB_CACHE={OWN_CACHE / GITHUB_CACHE}",
            f'Environment="PATH={os.pathsep.join(entries)}"',
        ],
    }.items():
        directory = unit_dir / f"{unit}.d"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / FENCE_DROPIN
        path.write_text(
            "# Written by scripts/staging.sh fence (#2250). Staging's own GitHub cache, and a\n"
            "# gh that refuses on the web's PATH, whatever commit the staging worktree is on.\n"
            "[Service]\n" + "\n".join(lines) + "\n"
        )
        written.append(path)
    return written


# --- the copy ------------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_entry(path: Path) -> dict[str, Any]:
    return {"path": str(path), "size": path.stat().st_size, "sha256": _sha256(path)}


def _remove_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def copy_sqlite(
    source: Path, target: Path, *, scrub: Mapping[str, str] | None = None
) -> dict[str, int]:
    """Online-backup ``source`` (opened read-only) to ``target``; returns rows scrubbed per table.

    The backup lands in a temporary file beside the target, is scrubbed with
    ``secure_delete`` so deleted rows do not survive in free pages, and replaces the target
    atomically after the target's own ``-wal``/``-shm`` are removed.
    """
    if not source.is_file():
        raise StagingError(f"no production database at {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.refresh-{os.getpid()}")
    temporary.unlink(missing_ok=True)
    _remove_sidecars(temporary)
    scrubbed: dict[str, int] = {}
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
            dst.execute("PRAGMA secure_delete = ON")
            present = {
                row[0] for row in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            for table, statement in (scrub or {}).items():
                if table not in present:
                    scrubbed[table] = 0
                    continue
                scrubbed[table] = dst.execute(statement).rowcount
            dst.commit()
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            dst.close()
    finally:
        src.close()
    _remove_sidecars(temporary)
    _remove_sidecars(target)
    os.replace(temporary, target)
    return scrubbed


@contextlib.contextmanager
def instance_lock(base: Path) -> Iterator[None]:
    """The poller engine's own exclusive lock on an instance's state (``state.json.lock``)."""
    from .poller_engine.state import file_lock

    with file_lock(base / "state.json.lock"):
        yield


def _spellings(path: Path) -> list[str]:
    """How a path may be written in an overlay: absolute, and ``~/``-relative under home."""
    expanded = path.expanduser()
    found = [str(expanded), str(expanded.resolve(strict=False))]
    for home in {HOME, HOME.resolve(strict=False)}:
        with contextlib.suppress(ValueError):
            found.append("~/" + str(expanded.relative_to(home)))
    # Longest first, so a spelling is never rewritten through a shorter one inside it.
    return sorted(set(found), key=len, reverse=True)


def _strings(value: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str):
                yield key, item
            else:
                yield from ((k, v) for k, v in _strings(item))
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def rewrite_overlay(text: str, prod_root: Path, staging_root: Path) -> str:
    """Point an instance's TOML at the staging root, in every spelling of production's.

    The result is re-read, and anything still resolving under production's root refuses the
    refresh.
    """
    for old in _spellings(prod_root):
        new = str(staging_root.expanduser())
        text = re.sub(re.escape(old) + r"(?=[/\"'])", lambda _m, new=new: new, text)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise StagingError(f"rewritten overlay no longer parses: {exc}") from exc
    root = prod_root.expanduser().resolve(strict=False)
    for key, value in _strings(data):
        if value.startswith(("/", "~")) and Path(value).expanduser().resolve(
            strict=False
        ).is_relative_to(root):
            raise StagingError(f"overlay key {key} still points into production: {value}")
    return text


def copy_poller(prod_root: Path, staging_root: Path, target: Path) -> list[Path]:
    """Copy production's poller instances to the new folder ``target``, each while holding its
    lock. Their settings name ``staging_root``, where the copy is put in use."""
    prod_root = prod_root.expanduser()
    target.mkdir()
    written: list[Path] = []
    for base in sorted(p for p in (prod_root / "instances").glob("*") if p.is_dir()):
        (target / base.name).mkdir()
        with instance_lock(base):
            for name in INSTANCE_FILES:
                source, copied = base / name, target / base.name / name
                if not source.is_file():
                    continue
                if name.endswith(".toml"):
                    copied.write_text(rewrite_overlay(source.read_text(), prod_root, staging_root))
                else:
                    shutil.copyfile(source, copied)  # follows the generation symlinks
                written.append(copied)
    return written


def copy_codex_chats(home: Path | None, target: Path) -> list[Path]:
    """Copy Codex's list of its chats, which it cannot write in its real home (the wall).

    Without one it reads every chat's log again at its start, which takes longer than the deck
    waits for it.
    """
    copied = []
    for source in sorted(home.glob("state_*.sqlite")) if home else []:
        copy_sqlite(source, target / source.name)
        copied.append(target / source.name)
    return copied


def _places(staging: Any, copy: Path) -> dict[str, Path]:
    """Where each part of ``copy`` is used, by its place in it. This tool runs outside the wall,
    so what it writes is checked here."""
    db = own_path(staging.history.db_path, "history.db_path")
    poller = own_path(staging.poller.root, "poller.root")
    codex = {f"codex/{p.name}": OWN / "codex" / p.name for p in copy.glob("codex/*.sqlite")}
    return {
        "agentdeck.db": db,
        "instances": poller / "instances",
        GITHUB_CACHE: OWN_CACHE / GITHUB_CACHE,
        **codex,
    }


def _move(source: Path, target: Path) -> None:
    """Put a database with its side files, or a folder, in ``target``'s place."""
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
    _remove_sidecars(target)
    for suffix in ("-wal", "-shm", ""):  # the file last: without it nothing is taken for whole
        if Path(f"{source}{suffix}").exists():
            Path(f"{source}{suffix}").rename(f"{target}{suffix}")


def place_copy(staging: Any) -> None:
    """Put the kept copy in use, with every program stopped. What was in use is kept once."""
    if not COPY.is_dir():
        raise StagingError("there is no copy to start from: run `scripts/staging.sh refresh`")
    places = _places(staging, COPY)
    if not HALF_PLACED.exists():  # else what is in use is half of a copy, and not worth keeping
        shutil.rmtree(REPLACED, ignore_errors=True)
        HALF_PLACED.touch()
        for name, used in places.items():
            if used.exists():
                _move(used, REPLACED / name)
    for name, used in places.items():
        fresh = used.with_name(f".{used.name}.new")
        shutil.rmtree(fresh) if fresh.is_dir() else fresh.unlink(missing_ok=True)
        used.parent.mkdir(parents=True, exist_ok=True)
        # Takes no room of its own where the disk can share it.
        subprocess.run(["cp", "-a", "--reflink=auto", COPY / name, fresh], check=True)
        _move(fresh, used)
    _write_json(MANIFEST_FILE, copy_record() | {"used_by": []})  # with the mark, never without
    HALF_PLACED.unlink()


def put_back(staging: Any) -> None:
    """Swap what the last copy took the place of with what is in use."""
    if not REPLACED.is_dir() or HALF_PLACED.exists():
        raise StagingError("there is nothing whole to put back")
    HALF_PLACED.touch()
    for name, used in _places(staging, REPLACED).items():
        if (REPLACED / name).exists():
            aside = used.with_name(f".{used.name}.new")
            if used.exists():
                _move(used, aside)
            _move(REPLACED / name, used)
            if aside.exists():
                _move(aside, REPLACED / name)
    HALF_PLACED.unlink()


# --- the lease -----------------------------------------------------------------------------


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{path}.lock", "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _parse_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _live(lease: dict | None, now: datetime) -> bool:
    expires = _parse_time((lease or {}).get("expires_at"))
    return expires is not None and expires > now


def describe_lease(lease: dict) -> str:
    who = lease.get("holder") or "someone"
    session = lease.get("session")
    ref = lease.get("ref")
    return (
        f"{who}{f' (session {session})' if session else ''}"
        f"{f' on {ref}' if ref else ''} until {lease.get('expires_at')}"
    )


def acquire_lease(
    path: Path,
    holder: str,
    *,
    session: str = "",
    ref: str = "",
    take: bool = False,
    now: datetime | None = None,
    ttl: timedelta = LEASE_TTL,
) -> dict:
    """Take or renew staging for ``holder``; another holder's unexpired lease refuses by name."""
    if not holder.strip():
        raise StagingError("a staging lease needs a holder")
    now = now or datetime.now(UTC)
    with _locked(path):
        current = _read_json(path)
        mine = current is not None and current.get("holder") == holder and _live(current, now)
        if current is not None and _live(current, now) and not mine and not take:
            raise StagingError(
                f"staging is leased to {describe_lease(current)}; pass --take to take it over"
            )
        kept = current if mine and current is not None else {}
        lease = {
            "holder": holder,
            "session": session or kept.get("session", ""),
            "ref": ref or kept.get("ref", ""),
            "started_at": kept.get("started_at") or now.isoformat(),
            "expires_at": (now + ttl).isoformat(),
        }
        _write_json(path, lease)
    return lease


def release_lease(
    path: Path, holder: str, *, take: bool = False, now: datetime | None = None
) -> bool:
    """Clear the lease if it is ``holder``'s, expired, or ``take`` says so."""
    now = now or datetime.now(UTC)
    with _locked(path):
        current = _read_json(path)
        if current is None:
            return False
        if current.get("holder") != holder and _live(current, now) and not take:
            raise StagingError(
                f"staging is leased to {describe_lease(current)}; pass --take to release it"
            )
        path.unlink(missing_ok=True)
    return True


def default_holder(cwd: Path) -> str:
    """The Work a worktree belongs to (``.worktrees/issue-<n>``), else the directory itself.

    A deck-started Work's worktree may carry its press's name (``new-work-<hash>``, #5868), so
    its ``agent/issue-<n>`` branch names the Work instead.
    """
    configured = os.environ.get("AGENTDECK_STAGING_HOLDER", "").strip()
    if configured:
        return configured
    match = re.search(r"/\.worktrees/issue-(\d+)(?:/|$)", str(cwd))
    if match is None and "/.worktrees/" in str(cwd):
        branch = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        match = re.fullmatch(r"agent/issue-(\d+)", branch)
    if match:
        remote = subprocess.run(
            ["git", "-C", str(cwd), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        slug = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", remote)
        if slug:
            return f"github_issue:{slug.group(1)}#{match.group(1)}"
    return str(cwd)


# --- the Work population ---------------------------------------------------------------------


def _short(work_id: str) -> str:
    return work_id.removeprefix("github_issue:")


def _line(row: dict) -> str:
    parts = [row.get("bucket") or row.get("section") or "?"]
    if row.get("reason"):
        parts.append(row["reason"])
    actions = row.get("actions") or []
    return " · ".join(parts) + (f" · [{', '.join(actions)}]" if actions else "")


COMPARED = ("section", "bucket", "attention", "reason", "actions")


def bucket_counts(rows: list[dict]) -> Counter:
    return Counter(row.get("bucket") or row.get("section") or "?" for row in rows)


def works_diff(before: dict, after: dict) -> str:
    """Bucket counts, then every Work whose bucket, attention, reason or actions changed."""
    a = {row["work_id"]: row for row in before.get("works", [])}
    b = {row["work_id"]: row for row in after.get("works", [])}
    lines = [
        f"Works: {len(a)} → {len(b)}"
        f"  ({before.get('name', 'before')} {str(before.get('commit', ''))[:8]}"
        f" → {after.get('name', 'after')} {str(after.get('commit', ''))[:8]})"
    ]
    snap_a, snap_b = before.get("snapshot") or {}, after.get("snapshot") or {}
    if snap_a.get("captured_end") != snap_b.get("captured_end"):
        lines.append(
            "WARNING: the two saves come from different refreshes, so production state moved"
            " between them as well as the code."
        )
    for save, snapshot in ((before, snap_a), (after, snap_b)):
        if len(used := snapshot.get("used_by") or []) > 1:
            lines.append(
                f"WARNING: {save.get('name')} is from data that {len(used)} versions have used, so"
                " an earlier one may have changed it. For the same data under both, deploy each"
                " with --same-data."
            )
        if save.get("unsettled"):
            lines.append(f"WARNING: {save.get('name')} was saved while Works still changed.")
    counts_a, counts_b = bucket_counts(list(a.values())), bucket_counts(list(b.values()))
    lines.append("Buckets:")
    for name in sorted(set(counts_a) | set(counts_b)):
        was, now = counts_a.get(name, 0), counts_b.get(name, 0)
        mark = "" if was == now else "   *"
        lines.append(f"  {name:<28} {was:>4} → {now:<4}{mark}")
    changed, unchanged = [], 0
    for work_id in sorted(set(a) | set(b)):
        old, new = a.get(work_id), b.get(work_id)
        if old is not None and new is not None:
            if all(old.get(key) == new.get(key) for key in COMPARED):
                unchanged += 1
                continue
        changed.append(f"  {_short(work_id)}")
        if old is not None:
            changed.append(f"    - {_line(old)}")
        if new is not None:
            changed.append(f"    + {_line(new)}")
    lines.append(f"Changed: {sum(1 for c in changed if not c.startswith('    '))}")
    lines.extend(changed)
    lines.append(f"Unchanged: {unchanged}")
    return "\n".join(lines)


def works_summary(saved: dict) -> str:
    snapshot = saved.get("snapshot") or {}
    rows = saved.get("works", [])
    lines = [
        f"Saved {saved.get('name')}: {len(rows)} Works on {str(saved.get('commit', ''))[:8]}"
        f" {saved.get('subject', '')}".rstrip(),
        f"Snapshot: refreshed {snapshot.get('captured_end', 'never')}"
        f" from production {str(snapshot.get('production_revision', '?'))[:8]}",
    ]
    for name, count in sorted(bucket_counts(rows).items()):
        lines.append(f"  {name:<28} {count:>4}")
    return "\n".join(lines)


def _save_path(name: str, directory: Path = WORKS_DIR) -> Path:
    """Where ``works save <name>`` writes: always a plain file directly in ``directory``."""
    if not _WORKS_NAME.fullmatch(name) or set(name) == {"."}:
        raise StagingError(f"a save name is letters, digits, '.', '_' or '-': {name!r}")
    target = directory / f"{name}.json"
    if target.resolve(strict=False).parent != directory.resolve(strict=False):
        raise StagingError(f"a save name must stay in {directory}: {name!r}")
    return target


def _saved_path(name: str, directory: Path = WORKS_DIR) -> Path:
    """What ``works diff`` reads: a save's name, or the path of an existing save file."""
    candidate = Path(name)
    if candidate.suffix == ".json" and candidate.is_file():
        return candidate
    return _save_path(name, directory)


# --- talking to staging and systemd ----------------------------------------------------------


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def _systemctl(run: Runner, *args: str) -> None:
    done = run(["systemctl", "--user", *args])
    if done.returncode != 0:
        raise StagingError(f"systemctl --user {' '.join(args)} failed: {done.stderr.strip()}")


def _http_get(url: str, *, timeout: float = 30.0) -> Any:
    import httpx

    response = httpx.get(url, timeout=timeout)
    response.raise_for_status()
    return response.json()


def runtime_activity(socket_path: Path) -> dict | None:
    """The staging runtime's ``/activity``, or None when it is not running."""
    import httpx

    if not socket_path.exists():
        return None
    try:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(socket_path)), timeout=5.0
        ) as client:
            response = client.get("http://runtime/activity")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError):
        return None


def agents_at_work(db: Path, runtime: Path | None = RUNTIME_SOCKET) -> str | None:
    """What a stop of a test deck's programs would cut, or None."""
    activity = runtime_activity(runtime) if runtime else None
    if activity and activity.get("active"):
        return f"the staging runtime has an active turn ({activity.get('active_turns')})"
    with contextlib.suppress(sqlite3.Error):  # none yet, or from before the new core
        with contextlib.closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            # A runner that is gone, which says that it lives every minute, has none at work.
            (cuts,) = conn.execute(
                "SELECT count(*) FROM core_chats WHERE working_since IS NOT NULL"
                " AND EXISTS (SELECT 1 FROM core_joined WHERE alive_at > ?)",
                (time.time() - 150,),
            ).fetchone()
            if cuts:
                return f"the runner has {cuts} agents at work"
    return None


def refuse_active_runtime(staging: Any) -> None:
    working = agents_at_work(Path(staging.history.db_path).expanduser())
    if working:
        raise StagingError(f"{working}; stopping it would cut that. Try again when it is idle.")


def last_words(unit: str, lines: int = 6) -> str:
    """The end of a unit's journal, for a start that gave no answer."""
    argv = ["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"]
    with contextlib.suppress(OSError):
        return subprocess.run(argv, capture_output=True, text=True, check=False).stdout.strip()
    return ""


def _served(answer: dict, expect: str | None) -> str | None:
    """Why ``answer`` came from other code than ``expect``, or None when it cannot tell that.

    A web process older than #2628 reports no ``revision`` and is not refused for it.
    """
    served = answer.get("revision")
    if not expect or not served or str(served).lower() == expect.lower():
        return None
    return f"staging is still serving {str(served)[:8]}, not {expect[:8]}"


def wait_healthy(
    port: int,
    *,
    expect: str | None = None,
    timeout_s: float = START_WITHIN_S,
    fetch: Callable[[str], Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> dict:
    """Ask ``/healthz`` until it answers, from ``expect``'s code when one is given.

    The first request also starts the socket-activated web. A reload keeps the old worker
    answering until the new one is ready, so any answer is not yet the new code (#2628).
    """
    url = f"http://127.0.0.1:{port}/healthz"
    fetch = fetch or (lambda target: _http_get(target, timeout=10.0))
    started = told = time.monotonic()
    deadline = started + timeout_s
    last: Exception | None = None
    stale: str | None = None
    while True:
        try:
            health = fetch(url)
        except Exception as exc:  # noqa: BLE001 - still starting; retried until the deadline
            last = exc
        else:
            stale = _served(health, expect)
            if stale is None:
                if expect and not health.get("revision"):
                    out(
                        "WARNING: staging's web does not report its revision (older than #2628);"
                        " not checked"
                    )
                return health
        if time.monotonic() >= deadline:
            break
        if time.monotonic() - told >= 20:
            told = time.monotonic()
            out(f"    still waiting ({told - started:.0f}s): {stale or last}")
        sleep(2.0)
    problem = stale or f"staging did not answer /healthz on :{port}: {last}"
    raise StagingError(
        f"{problem}, after {timeout_s:.0f}s. Its last words:\n{last_words(STAGING_WEB_UNIT)}"
    )


def _git(*args: str, cwd: Path = STAGING_DIR) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False
    )
    return done.stdout.strip() if done.returncode == 0 else ""


# --- the commands ----------------------------------------------------------------------------


@dataclass
class Context:
    holder: str
    session: str = ""
    take: bool = False
    prod_config_path: Path = PROD_CONFIG
    staging_config_path: Path = STAGING_CONFIG
    unit_dir: Path = UNIT_DIR
    run: Runner = _run
    out: Callable[[str], None] = lambda line: print(line, flush=True)
    warnings: list[str] = field(default_factory=list)

    def configs(self) -> tuple[Any, Any]:
        from .config import load_config

        return load_config(self.prod_config_path), load_config(self.staging_config_path)

    def lease(self, ref: str = "") -> dict:
        lease = acquire_lease(
            LEASE_FILE, self.holder, session=self.session, ref=ref, take=self.take
        )
        self.out(f"lease: {describe_lease(lease)}")
        return lease

    def manager_path(self) -> str:
        """The ``PATH`` the user service manager gives a unit that sets none."""
        manager = self.run(["systemctl", "--user", "show-environment"]).stdout
        return next(
            (
                line.removeprefix("PATH=")
                for line in manager.splitlines()
                if line.startswith("PATH=")
            ),
            os.environ.get("PATH", os.defpath),
        )

    def raise_wall(self, staging: Any) -> None:
        """Put the wall of this checkout's tool up, if another one stands."""
        copy_codex_login(_codex_home(staging))
        wanted = walls(staging, unit_dir=self.unit_dir)
        if all(path.is_file() and path.read_text() == text for path, text in wanted.items()):
            return
        refuse_active_runtime(staging)
        install_wall(wanted)
        self.out("==> the wall changed: stop staging, so that it starts behind the new one")
        _systemctl(self.run, "daemon-reload")
        _systemctl(self.run, "stop", *_running_units(self.unit_dir))

    def isolate(self) -> tuple[Any, Any]:
        prod, staging = self.configs()
        self.raise_wall(staging)
        refusals, warnings = check_isolation(
            staging, unit_dir=self.unit_dir, manager_path=self.manager_path()
        )
        for warning in warnings:
            self.out(f"WARNING: {warning}")
        if refusals:
            raise StagingError(
                "staging could act for production; refusing:\n  " + "\n  ".join(refusals)
            )
        return prod, staging


def own_path(value: str | Path, name: str) -> Path:
    """``value``, one of the staging config's paths, if it is in the test deck's own folder."""
    path = Path(value).expanduser()
    if not path.resolve(strict=False).is_relative_to(OWN.resolve(strict=False)):
        raise StagingError(
            f"staging {name} is in {path}, which is not in {OWN}: give it a place there in"
            f" {STAGING_CONFIG} (config.staging.example.toml has them all)"
        )
    return path


def live_github_cache(unit_dir: Path) -> Path:
    env = unit_environment("agentdeck.service", unit_dir)
    return Path(
        env.get("AGENTDECK_GITHUB_CACHE") or HOME / ".cache/agentdeck" / GITHUB_CACHE
    ).expanduser()


def build_copy(prod: Any, staging: Any, unit_dir: Path) -> dict:
    """Copy production's state to ``COPY``: whole, or the one before stays. Returns its record."""
    _places(staging, COPY)  # refuses a place outside the test deck's folder before any work
    started = datetime.now(UTC)
    fresh = COPY.with_name("copy.new")
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir(parents=True, mode=0o700)
    copy_poller(Path(prod.poller.root), Path(staging.poller.root).expanduser(), fresh / "instances")
    scrubbed = copy_sqlite(
        Path(prod.history.db_path).expanduser(), fresh / "agentdeck.db", scrub=SCRUBS
    )
    copy_codex_chats(_codex_home(staging), fresh / "codex")
    copy_sqlite(live_github_cache(unit_dir), fresh / GITHUB_CACHE)
    record = {
        "captured_start": started.isoformat(),
        "captured_end": datetime.now(UTC).isoformat(),
        "production_revision": _git("rev-parse", "HEAD", cwd=PROD_CHECKOUT),
        "scrubbed_rows": scrubbed,
        "files": [_file_entry(p) for p in sorted(fresh.rglob("*")) if p.is_file()],
    }
    _write_json(fresh / "record.json", record)  # goes with the copy, whenever that is put in use
    shutil.rmtree(COPY, ignore_errors=True)
    fresh.rename(COPY)
    return record


def copy_record() -> dict:
    """What the kept copy is. One from before it had a record is what is in use."""
    return _read_json(COPY / "record.json") or _read_json(MANIFEST_FILE) or {}


def _stop_all(ctx: Context) -> None:
    ctx.out("==> stop staging")
    _systemctl(ctx.run, "stop", "agentdeck-staging.socket", *_running_units(ctx.unit_dir))


def refresh(ctx: Context) -> dict:
    """Copy production's state into staging. Staging goes on with what it has until it is whole."""
    ctx.lease()
    prod, staging = ctx.isolate()
    refuse_active_runtime(staging)
    ctx.out("==> copy the poller's instances, the database, the GitHub cache and Codex's list")
    manifest = build_copy(prod, staging, ctx.unit_dir)
    refuse_active_runtime(staging)
    _stop_all(ctx)
    place_copy(staging)
    manifest["used_by"] = [_git("rev-parse", "HEAD")]
    _write_json(MANIFEST_FILE, manifest)
    ctx.out("==> start staging")
    _systemctl(ctx.run, "start", "agentdeck-staging.socket")
    wait_healthy(staging.server.port, out=ctx.out)
    ctx.out(
        f"refreshed from production {manifest['production_revision'][:8]} at"
        f" {manifest['captured_end']}; scrubbed rows: {manifest['scrubbed_rows']}\n"
        "What it replaced is kept until the next time: `scripts/staging.sh put-back`"
    )
    return manifest


def bring_back(ctx: Context) -> None:
    ctx.lease()
    _, staging = ctx.isolate()
    refuse_active_runtime(staging)
    _stop_all(ctx)
    put_back(staging)
    manifest = _read_json(MANIFEST_FILE) or {}
    _write_json(MANIFEST_FILE, manifest | {"used_by": ["put back", _git("rev-parse", "HEAD")]})
    _systemctl(ctx.run, "start", "agentdeck-staging.socket")
    wait_healthy(staging.server.port, out=ctx.out)
    ctx.out("the data from before is in use again; put-back once more swaps them")


def moves_back_past_schema(target: str, cwd: Path = STAGING_DIR) -> bool:
    """Deploying ``target`` leaves a database change the current checkout already ran."""
    head = _git("rev-parse", "HEAD", cwd=cwd)
    if not head:
        return False
    ahead = (
        subprocess.run(
            ["git", "-C", str(cwd), "merge-base", "--is-ancestor", head, target],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )
    if ahead:
        return False
    return bool(_git("diff", "--name-only", target, head, "--", "src/agentdeck/db.py", cwd=cwd))


def deploy(
    ctx: Context, ref: str, *, restart_runtime: bool = False, same_data: bool = False
) -> None:
    # Before the ref is looked up: `origin/master` is what the last fetch says it is.
    _git("fetch", "--quiet", "origin", cwd=PROD_CHECKOUT)
    # Resolved here, in the caller's checkout: ``HEAD`` or a worktree's own ref would mean
    # something else inside the staging worktree. The object store is shared, so the commit
    # itself is there without a push.
    ref = _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=Path.cwd()) or ref
    ctx.lease(ref)
    _, staging = ctx.isolate()
    behind = _git("rev-list", "--count", f"{ref}..origin/master", cwd=PROD_CHECKOUT)
    if behind not in ("", "0"):
        ctx.out(f"NOTE: this version lacks {behind} commits of origin/master")
    working = agents_at_work(Path(staging.history.db_path).expanduser())
    if HALF_PLACED.exists() and not same_data:
        ctx.out("NOTE: the last copy was only half put in use; starting from it again")
        same_data = True
    if working and (restart_runtime or same_data):
        refuse_active_runtime(staging)
    if same_data:
        _stop_all(ctx)
        place_copy(staging)
        ctx.out("starting from the copy; `scripts/staging.sh put-back` returns what was in use")
    else:
        ctx.out("the data stays as earlier versions left it (--same-data starts from the copy)")
        if moves_back_past_schema(ref):
            ctx.out(
                "WARNING: this moves staging back past a database change it has already migrated;"
                " use --same-data, or `scripts/staging.sh refresh` if that misbehaves."
            )
    if manifest := _read_json(MANIFEST_FILE):
        used = manifest.get("used_by") or []
        used = [*used, *([] if ref in used else [ref])]
        _write_json(MANIFEST_FILE, manifest | {"used_by": used})
    script = Path(__file__).resolve().parents[2] / "scripts" / "staging-checkout.sh"
    # The programs that run agents take the new code too, unless that would cut one.
    argv = [str(script), *([] if working else ["--restart-runtime"]), ref]
    done = subprocess.run(argv, check=False)
    if done.returncode != 0:
        raise StagingError(
            f"staging-checkout.sh exited {done.returncode}. The web's last words:\n"
            + last_words(STAGING_WEB_UNIT)
        )
    # staging-checkout.sh's own probe can be answered by the worker the reload is replacing
    # (#2628).
    health = wait_healthy(
        staging.server.port, expect=_git("rev-parse", "HEAD") or None, out=ctx.out
    )
    if working:
        ctx.out(f"WARNING: {working}, so the programs that run agents still have the code before")
    ctx.out(
        f"staging healthy on {_git('log', '-1', '--format=%h %s')}"
        f" (serving {str(health.get('revision') or '?')[:8]})"
    )


def settled_population(
    port: int,
    *,
    timeout_s: float = START_WITHIN_S,
    interval_s: float = 5.0,
    fetch: Callable[[str], Any] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> dict:
    """The population once the deck has scanned every account and two reads agree.

    Right after a deploy or a refresh the deck is still scanning, and the overview it serves
    grows as chats are found; a save taken then would put that warm-up into the diff. Two reads
    served by different code do not agree, however alike their Works (#2628).
    """
    import httpx

    url = f"http://127.0.0.1:{port}/api/works/population"
    fetch = fetch or (lambda target: _http_get(target, timeout=120.0))
    deadline = time.monotonic() + timeout_s
    previous: dict | None = None
    while True:
        try:
            current = fetch(url)
        except (httpx.HTTPError, OSError, ValueError) as exc:  # it restarts, or was cut
            if time.monotonic() >= deadline:
                raise StagingError(f"staging does not give its Works: {exc}") from exc
            previous = None
            sleep(interval_s)
            continue
        ready = current.get("ready", True)
        if (
            ready
            and previous is not None
            and previous.get("works") == current.get("works")
            and previous.get("revision") == current.get("revision")
        ):
            return current
        if time.monotonic() >= deadline:
            if not ready:
                raise StagingError(
                    f"staging still reads its chats after {timeout_s:.0f}s, so Works would be"
                    " missing; not saved. Try again."
                )
            out("WARNING: Works still change; saving them, and `works diff` will say so")
            return current | {"unsettled": True}
        previous = current if ready else None
        sleep(interval_s)


def works_save(ctx: Context, name: str) -> dict:
    target = _save_path(name)
    ctx.lease()
    holder = (_read_json(target) or {}).get("holder")
    if holder and holder != ctx.holder:
        raise StagingError(f"{name!r} is a save of {holder}; use another name")
    _, staging = ctx.configs()
    head = _git("rev-parse", "HEAD")
    wait_healthy(staging.server.port, expect=head or None, out=ctx.out)
    population = settled_population(staging.server.port, out=ctx.out)
    stale = _served(population, head or None)
    if stale:
        raise StagingError(f"{stale}; not saving {name!r}")
    manifest = _read_json(MANIFEST_FILE) or {}
    saved = {
        "name": name,
        "holder": ctx.holder,
        "unsettled": bool(population.get("unsettled")),
        "saved_at": datetime.now(UTC).isoformat(),
        "commit": head,
        "revision": population.get("revision"),
        "subject": _git("log", "-1", "--format=%s"),
        "snapshot": {
            "captured_end": manifest.get("captured_end"),
            "production_revision": manifest.get("production_revision"),
            "used_by": manifest.get("used_by"),
        },
        "generated_at": population.get("generated_at"),
        "works": population.get("works", []),
    }
    _write_json(target, saved)
    ctx.out(works_summary(saved))
    ctx.out(f"wrote {target}")
    return saved


def status(ctx: Context) -> None:
    now = datetime.now(UTC)
    lease = _read_json(LEASE_FILE)
    ctx.out(f"lease: {describe_lease(lease)}" if lease and _live(lease, now) else "lease: free")
    ctx.out(f"staging: {_git('log', '-1', '--format=%h %s') or 'no checkout'} ({STAGING_DIR})")
    manifest = _read_json(MANIFEST_FILE)
    if manifest:
        end = _parse_time(manifest.get("captured_end"))
        age = f"{(now - end).total_seconds() / 3600:.1f} h ago" if end else "at an unknown time"
        ctx.out(
            f"snapshot: refreshed {age} from production"
            f" {str(manifest.get('production_revision'))[:8]}"
        )
    else:
        ctx.out("snapshot: never refreshed from production")
    active = ctx.run(["systemctl", "--user", "is-active", STAGING_WEB_UNIT]).stdout.strip()
    if active == "active":
        _, staging = ctx.configs()
        try:
            health = _http_get(f"http://127.0.0.1:{staging.server.port}/healthz", timeout=5.0)
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            health = f"unhealthy ({exc})"
        ctx.out(f"web: active, /healthz {health}")
    else:
        ctx.out(f"web: {active or 'unknown'} (starts on the first request to staging)")


def _running_units(unit_dir: Path) -> tuple[str, ...]:
    """The staging units to stop: those that are installed (#4016)."""
    return tuple(unit for unit in STAGING_UNITS if (unit_dir / unit).exists())


def fence(ctx: Context) -> None:
    ctx.lease()  # it stops staging
    _, staging = ctx.configs()
    refuse_active_runtime(staging)
    written = install_fence(unit_dir=ctx.unit_dir, path_value=ctx.manager_path())
    copy_codex_login(_codex_home(staging))
    written += install_wall(walls(staging, unit_dir=ctx.unit_dir))
    for path in written:
        ctx.out(f"wrote {path}")
    _systemctl(ctx.run, "daemon-reload")
    # A running staging keeps the environment it started with; stop it so the next request
    # starts it fenced. The socket keeps listening.
    _systemctl(ctx.run, "stop", *_running_units(ctx.unit_dir))


def check(ctx: Context) -> None:
    ctx.isolate()
    ctx.out("isolation check passed: the wall is up, and nothing acts for production")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scripts/staging.sh", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--holder", default="", help="who holds the lease (default: this Work)")
    parser.add_argument("--session", default=os.environ.get("AGENTDECK_SESSION_KEY", ""))
    parser.add_argument("--take", action="store_true", help="take over another holder's lease")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("refresh", help="copy production's state into staging")
    deploy_cmd = commands.add_parser("deploy", help="check a ref out on staging")
    deploy_cmd.add_argument("ref")
    deploy_cmd.add_argument(
        "--restart-runtime", action="store_true", help="refuse rather than leave it on older code"
    )
    deploy_cmd.add_argument(
        "--same-data",
        action="store_true",
        help="start from the copy `refresh` made; data made by hand since is replaced (put-back)",
    )
    commands.add_parser("put-back", help="swap back the data the last copy replaced")
    works = commands.add_parser("works", help="save or compare the Work population")
    works_cmds = works.add_subparsers(dest="works_command", required=True)
    works_cmds.add_parser("save").add_argument("name")
    diff_cmd = works_cmds.add_parser("diff")
    diff_cmd.add_argument("before")
    diff_cmd.add_argument("after")
    commands.add_parser("status", help="lease, checkout, snapshot and health")
    commands.add_parser("release", help="give the lease back")
    commands.add_parser("check", help="put the wall up and check the settings")
    commands.add_parser("fence", help="put the wall and the refusing gh up again")
    for sub in (*commands.choices.values(), *works_cmds.choices.values()):
        sub.add_argument("--take", action="store_true", default=argparse.SUPPRESS)
        sub.add_argument("--holder", default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    ctx = Context(
        holder=args.holder or default_holder(Path.cwd()), session=args.session, take=args.take
    )
    try:
        with one_command(args.command):
            _do(ctx, args)
    except StagingError as exc:
        print(f"staging: {exc}", file=sys.stderr)
        return 1
    return 0


@contextlib.contextmanager
def one_command(name: str) -> Iterator[None]:
    """Commands that change staging run one at a time, whoever holds the lease."""
    if name in ("status", "release"):
        yield
        return
    LEASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LEASE_FILE.with_name("staging-command.lock"), "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StagingError("another staging command is running; try again after it") from None
        yield


def _do(ctx: Context, args: argparse.Namespace) -> None:
    if args.command == "refresh":
        refresh(ctx)
    elif args.command == "put-back":
        bring_back(ctx)
    elif args.command == "deploy":
        deploy(ctx, args.ref, restart_runtime=args.restart_runtime, same_data=args.same_data)
    elif args.command == "works" and args.works_command == "save":
        works_save(ctx, args.name)
    elif args.command == "works":
        before = _read_json(_saved_path(args.before))
        after = _read_json(_saved_path(args.after))
        if before is None or after is None:
            raise StagingError("both saves must exist; see `works save <name>`")
        ctx.out(works_diff(before, after))
    elif args.command == "status":
        status(ctx)
    elif args.command == "release":
        ctx.out(
            "lease released"
            if release_lease(LEASE_FILE, ctx.holder, take=ctx.take)
            else "lease: free"
        )
    elif args.command == "check":
        check(ctx)
    elif args.command == "fence":
        fence(ctx)


if __name__ == "__main__":
    sys.exit(main())
