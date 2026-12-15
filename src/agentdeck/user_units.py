"""Named transient systemd user services: start one that outlives this process, and ask
whether one still runs. Shared by the ChatGPT nudges and the review package runs (#5553)."""

from __future__ import annotations

import subprocess

LAUNCH_TIMEOUT_S = 8
_LAUNCH_TIMEOUT_S = LAUNCH_TIMEOUT_S
_PROBE_TIMEOUT_S = 5
# What `systemctl is-active` prints for a unit that has not finished. `deactivating` is included
# deliberately: the run is on its way out but its browser has not let go of the profile lock yet.
_LIVE_STATES = frozenset({"active", "activating", "reloading", "deactivating", "refreshing"})
# And for one that has. A unit systemd has never heard of prints `inactive` or `unknown`, which is
# the same fact here, because `--collect` reaps a finished unit including a failed one.
_DEAD_STATES = frozenset({"inactive", "failed", "unknown", "deactivated"})


def unit_active(unit: str) -> bool | None:
    """Is this transient service still running? ``None`` when systemd could not be asked.

    ``None`` is not "no": a host without a user manager, a missing `systemctl`, a call that hung
    — none of them are evidence that the browser stopped, so the caller falls back to the clock
    rather than freeing the button under a run that is still going.
    """
    try:
        done = subprocess.run(  # noqa: S603 - a fixed program, and the unit name is ours
            ["systemctl", "--user", "is-active", "--", unit],  # noqa: S607
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    state = (done.stdout or "").strip().splitlines()
    word = state[-1].strip() if state else ""
    if word in _LIVE_STATES:
        return True
    if word in _DEAD_STATES:
        return False
    return None


def launch_detached(
    argv: list[str], unit: str, *, env: dict[str, str], limit_s: int | None = None
) -> bool:
    """Start one browser run in its own named transient user service, as the extension does.

    The web process may be restarted by a deploy at any moment, and a browser run outlives a
    request by minutes, so the run must not stay in this process's control group. The name is
    what makes the run findable afterwards, and it is also a lock: a second launch under a name
    systemd is already using is refused, which is exactly what the caller wants to hear.

    ``env`` is how the run answers back — a press names its receipt, a status check names the
    file it writes its reading to (#1836). Nothing else about the two launches differs, which
    is why they share this. ``limit_s`` is a hard limit systemd keeps on the unit (a package
    review run, #5553).
    """
    command = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--service-type=exec",
        # A browser run is about a core for half a minute. At low priority it gives the
        # deck the CPU when the host is busy and costs nothing when it is idle (#2666).
        "--property=CPUWeight=10",
        "--nice=10",
        f"--unit={unit}",
        *([f"--property=RuntimeMaxSec={limit_s}"] if limit_s else []),
        *(f"--setenv={name}={value}" for name, value in env.items()),
        "--",
        *argv,
    ]
    try:
        done = subprocess.run(  # noqa: S603 - the operator names this program in their own overlay
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_LAUNCH_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        # systemd may already have accepted the service even though its client stopped answering.
        # Treat that uncertainty as launched, so the press is not repeated into a second browser.
        return True
    except OSError:
        return False
    return done.returncode == 0
