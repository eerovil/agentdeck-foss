"""Put ``~/.local/bin`` on a service process's PATH (#3151).

The systemd user manager boots with a bare PATH, before any login shell has run,
and ``gh`` and ``codex`` live in ``~/.local/bin``. Every long-running service then
failed each ``gh`` call, and the Codex runtime could not start its app-server,
until someone restarted it by hand. A fixed ``Environment=PATH=`` in the unit
would fix that but drop whatever else the host put on the manager's PATH, which
the agents these services start rely on, so each entry point adds just this one
directory to the PATH it was given.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import MutableMapping
from pathlib import Path


def ensure_local_bin_on_path(environ: MutableMapping[str, str] = os.environ) -> None:
    local_bin = str(Path.home() / ".local" / "bin")
    entries = [entry for entry in environ.get("PATH", "").split(os.pathsep) if entry]
    present = {os.path.realpath(entry) for entry in entries}
    if os.path.realpath(local_bin) in present:
        return
    environ["PATH"] = os.pathsep.join([local_bin, *(entries or os.defpath.split(os.pathsep))])


def extra_tool_dirs(known: list[str]) -> list[str]:
    """The folders outside ``known`` where this shell finds the programs the deck runs (#6064):
    nvm, npm and Homebrew keep them where no service looks. ``node`` is one, as an
    npm-installed CLI starts through it. The deck's own ``gh`` shim comes first in a deck
    chat, so the search looks past it for the real one."""
    seen = {os.path.realpath(entry) for entry in known}
    path = os.environ.get("PATH", os.defpath).split(os.pathsep)
    search = os.pathsep.join(e for e in path if os.path.basename(e.rstrip("/")) != "gh-shim")
    found = []
    for tool in ("claude", "codex", "gh", "git", "node"):
        program = shutil.which(tool, path=search)
        folder = os.path.realpath(os.path.dirname(program)) if program else ""
        if folder and folder not in seen:
            seen.add(folder)
            found.append(folder)
    return found


def raise_open_file_limit(wanted: int = 8192) -> None:
    """macOS starts a launchd job with 256 open files, which the web process passes within
    hours; every GitHub read then failed (agentdeck-foss#2). Raised in the process itself, so
    a Mac already set up is fixed by an update alone. Linux starts with more."""
    if sys.platform != "darwin":
        return
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY:
        wanted = min(wanted, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
