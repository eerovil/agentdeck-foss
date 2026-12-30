"""Where the persistent runtime's Unix socket lives (#2597).

A leaf module on purpose: the web process, the runtime and the Poller Engine's launcher all
name this one path, and the engine must not pay for importing the providers package to learn it.
"""

from __future__ import annotations

import os
from pathlib import Path

# The event loop every served deck process runs on: plain asyncio, never uvloop (#5196).
# uvicorn picks uvloop by itself when it is installed, and uvloop starts a subprocess by
# running Python's after-fork cleanup in the child before exec. In a process with threads
# that cleanup can run a finaliser (a read connection's ``close``) that waits on a SQLite
# lock another thread held at the fork, which nothing in the child ever releases. The
# parent waits on the child holding the GIL, so the whole process stops answering and the
# loop watchdog cannot even say so: the Work services process froze that way for minutes on
# 2026-12-07. asyncio's own subprocess start runs no Python code in the child.
EVENT_LOOP = "asyncio"


def runtime_socket_path() -> Path:
    """Return the user-local socket shared by the web and runtime services."""
    configured = os.environ.get("AGENTDECK_CODEX_SOCKET")
    if configured:
        return Path(configured).expanduser()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime_dir) if runtime_dir else Path("~/.cache").expanduser()
    return base / "agentdeck" / "codex-runtime.sock"


def runner_socket_path() -> Path:
    """Where the new core's runner answers what is not a message (#6694).

    In a folder of its own beside the runtime's: that one is the runtime service's
    ``RuntimeDirectory``, so its life is that service's to decide, and the runner goes on when
    the service stops. ``scripts/claude_permission_hook.py`` works out the same path."""
    folder = runtime_socket_path().parent
    return folder.with_name(f"{folder.name}-runner") / "runner.sock"


#: The runtime's paths that ask or touch agents: with the new core they are the runner's.
RUNNER_PATHS = ("/claude/", "/chat-scopes", "/containers/stop", "/live-prototypes/viewed")
