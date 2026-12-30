"""pytest plugin: say how far a run got before its time limit ends it (#6370), and end a run
whose test hangs (#6612).

Copied beside the ``timeout`` launcher by ``agentdeck.heavy_shim.timeout`` and loaded
into whatever pytest the project has, so it imports nothing of AgentDeck's. A run that
finishes in time never reaches ``_report_and_end`` or ``_end_stuck``.
"""

import os
import signal
import sys
import threading
import time
import traceback

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_running = {}  # Test id: when it started.

# How long one test may take. The cluster runs' number (scripts/kube_pytest.sh); the longest
# healthy test seen in a chat's own runs took 164 s (15-29 Dec 2026).
_LIMIT_ENV = "AGENTDECK_TEST_LIMIT"
_LIMIT_S = 300.0
_TICKS = 60
_TURN_WAITS = ("take_a_slot", "wait_for_card")
_limit = 0.0
_config = None
_stderr = None
_current = None  # The test this process runs, as an object of its own for each run of it.

# Only pytest itself needs this folder: what the tests start sees PYTHONPATH as it was.
_kept = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p != _HERE]
if any(_kept):
    os.environ["PYTHONPATH"] = os.pathsep.join(_kept)
else:
    os.environ.pop("PYTHONPATH", None)


def pytest_configure(config):
    if signal.getsignal(signal.SIGURG) is not signal.SIG_DFL:
        return  # A pytest run inside a test: the outer run is the one to report.
    _set_limit(config)

    def _report_and_end(signum, frame):
        signal.signal(signum, signal.SIG_IGN)
        try:
            _report(config)
        finally:
            # The end `timeout` gives by itself: SIGTERM to the run's own group. Not a
            # KeyboardInterrupt, whose fixture teardown hangs in a cut Playwright test.
            os.killpg(0, signal.SIGTERM)

    try:
        # In an xdist worker, do nothing: the main process knows what every worker runs. It is
        # still a handler, so a pytest run inside a worker's test does not set its own.
        worker = hasattr(config, "workerinput")
        signal.signal(signal.SIGURG, (lambda *_: None) if worker else _report_and_end)
    except ValueError:
        pass  # Not the main thread.


def _set_limit(config):
    global _limit, _config, _stderr
    try:
        limit = float(os.environ.get(_LIMIT_ENV) or _LIMIT_S)
        _stderr = os.dup(2)  # Now, before the tests' output is captured.
    except (ValueError, OSError):
        return
    if limit > 0 and not config.getoption("usepdb", False):
        _limit, _config = limit, config


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_protocol(item):
    """Only the process that runs the test gets here: with ``-n``, a worker."""
    global _current
    outer = _current
    if _limit and outer is None and not _watcher.is_alive():
        _watcher.start()
    _current = (item.nodeid, threading.get_ident(), object())
    yield
    _current = outer


def _watch():
    # Waiting on a lock, and counting the waits: a test may replace the clock and `sleep`.
    never = threading.Lock()
    never.acquire()
    seen, ticks = None, 0
    while True:
        never.acquire(timeout=_limit / _TICKS)
        now = _current
        if now is None or now is not seen:
            seen, ticks = now, 0
            continue
        frame = sys._current_frames().get(now[1])
        stack = traceback.extract_stack(frame) if frame else []
        # Waiting for a turn inside the test: AgentDeck's browser tests (host_slots.py), and
        # another project's 3D tests for room on the graphics card (its `wait_for_card`).
        ticks = 0 if any(f.name in _TURN_WAITS for f in stack) else ticks + 1
        if ticks >= _TICKS:
            _end_stuck(now[0], stack)


_watcher = threading.Thread(target=_watch, name="agentdeck-test-limit", daemon=True)


def _end_stuck(nodeid, stack):
    # A test looping in Python would otherwise hold up every file read below by 5 ms.
    sys.setswitchinterval(1e-6)
    try:
        where = "".join(traceback.format_list(stack[-8:]))
        os.write(_stderr, f"\n{nodeid} is stuck here:\n{where}".encode())
        if not hasattr(_config, "workerinput"):
            _report(_config)
            reporter = _config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(_stuck(nodeid))
                reporter.flush()
    finally:
        # No teardown: it would wait for the stuck test. What the test started goes with it.
        _kill_children()
        os._exit(1)


def _stuck(nodeid):
    return (
        f"Run stopped, 1 test failed to end in {_limit:g} s: {nodeid} "
        f"(does it need longer? {_LIMIT_ENV}=<seconds>, 0 for no limit)"
    )


def _kill_children():
    children = {}
    for name in os.listdir("/proc") if os.path.isdir("/proc") else ():
        try:
            with open(f"/proc/{name}/stat") as stat:
                parent = int(stat.read().rpartition(")")[2].split()[1])
            children.setdefault(parent, []).append(int(name))
        except (OSError, ValueError, IndexError):
            continue  # Not a process, or one that has just ended.
    found = [os.getpid()]
    for pid in found:
        found += children.get(pid, [])
    for pid in found[1:]:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.hookimpl(optionalhook=True)
def pytest_handlecrashitem(crashitem, report):
    """The main process of ``-n``: a worker has ended. End the run if its test was stuck.

    xdist would start a new worker, which could spend the whole limit on the next stuck test.
    """
    if not _limit or time.monotonic() - _running.pop(crashitem, float("inf")) < _limit * 0.9:
        return
    _config.hook.pytest_runtest_logreport(report=report)
    reporter = _config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line("")
        _name_running(reporter)
    raise pytest.Session.Interrupted(_stuck(crashitem))


def _report(config):
    capture = config.pluginmanager.get_plugin("capturemanager")
    if capture is not None:
        capture.suspend_global_capture(in_=True)
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter is None:
        return
    try:
        reporter.ensure_newline()
        reporter.summary_errors()
        reporter.summary_failures()
        reporter.short_test_summary()
        reporter.summary_stats()
    finally:
        if not _running:
            _running["(between tests)"] = 0
        _name_running(reporter)
        reporter.flush()


def _name_running(reporter):
    # Worded so that the usual `grep "passed|failed"` keeps it. A test cut in its teardown
    # may already be counted above.
    for nodeid in list(_running):
        reporter.write_line("CUT OFF before it finished, passed or failed only if above: " + nodeid)


def pytest_runtest_logstart(nodeid):
    _running[nodeid] = time.monotonic()


def pytest_runtest_logfinish(nodeid):
    _running.pop(nodeid, None)
