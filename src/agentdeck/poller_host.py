"""Where a host keeps its Poller Instances, and turning one on (#178, #6096).

Each project has one directory under the root, holding its state, lock, log and overlay (this
machine's half of the settings). Its ``poller.toml`` is a link straight to the settings file
the project is written in, so there is no second copy to go out of date. The services process
visits every directory that has both files; nothing is installed per project.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

DEFAULT_ROOT = "~/.local/share/agentdeck/poller"
DEFAULT_UNIT_DIR = "~/.config/systemd/user"


def instance_dir(root: Path, instance_id: str) -> Path:
    """Per-project state, logs and lock live under the root, one directory per project."""
    return root / "instances" / instance_id


def link_manifest(instance: Path, manifest: Path) -> None:
    """Point the project's ``poller.toml`` at ``manifest``, in one step for whoever reads it."""
    fresh = instance / "poller.toml.new"
    fresh.unlink(missing_ok=True)
    fresh.symlink_to(manifest.expanduser().resolve())
    os.replace(fresh, instance / "poller.toml")


def stop_old_timer(instance_id: str) -> None:
    """Switch off the timer a project set up before #6096 still has.

    Best effort: the timer starts a script that no longer exists, so one left on does nothing.
    """
    if sys.platform == "darwin":
        label = f"com.agentdeck.poller.{instance_id}"
        command = ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"]
        (Path.home() / "Library" / "LaunchAgents" / f"{label}.plist").unlink(missing_ok=True)
    else:
        timer = f"agentdeck-poller@{instance_id}.timer"
        command = ["systemctl", "--user", "disable", "--now", timer]
    try:
        subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError:
        pass
