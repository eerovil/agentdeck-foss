"""pytest plugin: say how far a run got before its time limit ends it (#6370).

Copied beside the ``timeout`` launcher by ``agentdeck.heavy_shim.timeout`` and loaded
into whatever pytest the project has, so it imports nothing of AgentDeck's. A run that
finishes in time never reaches ``_report_and_end``.
"""

import os
import signal

_HERE = os.path.dirname(os.path.abspath(__file__))
_running = {}

# Only pytest itself needs this folder: what the tests start sees PYTHONPATH as it was.
_kept = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p != _HERE]
if any(_kept):
    os.environ["PYTHONPATH"] = os.pathsep.join(_kept)
else:
    os.environ.pop("PYTHONPATH", None)


def pytest_configure(config):
    if signal.getsignal(signal.SIGURG) is not signal.SIG_DFL:
        return  # A pytest run inside a test: the outer run is the one to report.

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
        # Worded so that the usual `grep "passed|failed"` keeps it. A test cut in its teardown
        # may already be counted above.
        for nodeid in list(_running) or ["(between tests)"]:
            reporter.write_line(
                "CUT OFF before it finished, passed or failed only if above: " + nodeid
            )
        reporter.flush()


def pytest_runtest_logstart(nodeid):
    _running[nodeid] = True


def pytest_runtest_logfinish(nodeid):
    _running.pop(nodeid, None)
