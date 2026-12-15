"""The deck's server loop runs no other thread's cleanup in a subprocess child (#5197).

Which servers take ``EVENT_LOOP`` is checked in ``test_loop_watchdog`` (#5196); this file shows
why it matters.

uvloop starts a subprocess through libuv and runs Python's after-fork cleanup in the child: the
other threads' ``threading.local`` values are freed there, and a thread's SQLite reader closing
in the child waited forever on a lock another thread held at the fork. The services process then
hung on that child.
"""

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from agentdeck.loop_watchdog import EVENT_LOOP

_SCRIPT = """
import asyncio, os, sys, threading
from uvicorn.config import Config

class Slot:
    def __del__(self):
        os.write(1, f"{os.getpid()}\\n".encode())

local = threading.local()
held, done = threading.Event(), threading.Event()

def worker():
    local.slot = Slot()
    held.set()
    done.wait()

thread = threading.Thread(target=worker)
thread.start()
held.wait()

async def main():
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "")
    await process.wait()

factory = Config(app=None, loop=sys.argv[1]).get_loop_factory()
with asyncio.Runner(loop_factory=factory) as runner:
    runner.run(main())
os.write(1, f"parent {os.getpid()}\\n".encode())
done.set()
thread.join()
"""


def _cleanup_pids(tmp_path: Path, loop: str) -> tuple[str, list[str]]:
    """The freeze's shape: a thread holds a ``threading.local`` value whose cleanup prints its
    pid, and the loop thread starts a subprocess. The parent's pid and every pid that ran it."""
    script = tmp_path / "child.py"
    script.write_text(textwrap.dedent(_SCRIPT), encoding="utf-8")
    out = subprocess.run(
        [sys.executable, str(script), loop], capture_output=True, text=True, timeout=30, check=True
    ).stdout.split()
    at = out.index("parent")
    return out[at + 1], out[:at] + out[at + 2 :]


def test_the_servers_loop_runs_no_cleanup_in_a_subprocess_child(tmp_path):
    parent, ran = _cleanup_pids(tmp_path, EVENT_LOOP)
    assert ran == [parent]


def test_uvloop_runs_other_threads_cleanup_in_the_child(tmp_path):
    """The mechanism behind the freeze, so the test above is known to tell the loops apart."""
    pytest.importorskip("uvloop")
    parent, ran = _cleanup_pids(tmp_path, "uvloop")
    assert parent in ran
    assert [pid for pid in ran if pid != parent], ran
