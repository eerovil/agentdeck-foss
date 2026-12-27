"""The one loop that files every poller project's issues (#6096).

It runs in ``agentdeck-services`` and visits each project in turn, reading its settings files
afresh each time. A visit is the poller engine's own ``cycle``: its state file, lock, saved
intent and look-up before an issue is created are what stop an issue being filed twice.

A thread rather than a task: a visit reads GitHub, Sentry and Alertmanager with blocking calls,
and must not hold up the Work Controller. It is a daemon, so a visit still running at shutdown
is cut off like a crash: the saved intent makes the next visit look before it creates.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

from .poller_engine import __main__ as engine

log = logging.getLogger(__name__)

#: After a start, before the first pass: a deploy restarts the process, and often twice.
FIRST_PASS_S = 10.0
#: How long a stop waits for the visit under way. systemd kills the process after 15 s.
STOP_WAIT_S = 8.0


def projects(root: Path) -> list[Path]:
    """The projects set up on this host: each has its settings and this machine's overlay."""
    return [
        overlay.parent
        for overlay in sorted(root.glob("instances/*/overlay.toml"))
        # Also a link whose file is gone: that project then reports what is missing.
        if os.path.lexists(overlay.with_name("poller.toml"))
    ]


def visit(project: Path) -> int:
    """One wake of one project. Returns the engine's exit code."""
    args = engine.build_parser().parse_args(
        [
            "cycle",
            "--manifest",
            str(project / "poller.toml"),
            "--overlay",
            str(project / "overlay.toml"),
        ]
    )
    return int(args.handler(args))


class IssueFiler:
    def __init__(self, root: Path, interval_s: float) -> None:
        self._root = root
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="issue-filer", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(STOP_WAIT_S)

    def _run(self) -> None:
        wait = FIRST_PASS_S
        while not self._stop.wait(wait):
            wait = self._interval_s
            try:
                self.run_once()
            except Exception:
                log.exception("issue filer: a pass failed")

    def run_once(self) -> None:
        """Visit every project; one that fails never keeps the next from its turn."""
        for project in projects(self._root):
            if self._stop.is_set():
                return
            try:
                code = visit(project)
            except Exception:
                log.exception("issue filer: %s failed", project.name)
                continue
            if code:
                log.warning("issue filer: %s stopped early (exit %s)", project.name, code)
