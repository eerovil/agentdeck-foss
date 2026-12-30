"""Write each test's result to the file the job queue named (#6859).

The queue used to read test names back out of printed text. This writes them as pytest knows
them, one JSON line each, to ``$AGENTDECK_TEST_RESULTS``; ``agentdeck.test_results`` reads the
file and says when it may be trusted.

pytest finds this through the entry point beside it when the folder is on ``PYTHONPATH``. Unlike
``-p``, a pytest that cannot see the folder (in a container, say) then runs without it instead of
failing. Standalone: the project under test may not have ``agentdeck`` installed.
"""

import json
import os
import time
import uuid

import pytest

ENV = "AGENTDECK_TEST_RESULTS"
_HERE = os.path.dirname(os.path.abspath(__file__))


def pytest_configure(config):
    # Taken out of the environment, so a pytest started by a test, or an xdist worker, does not
    # write its own results into this run's file. xdist's main process sees every report.
    path = os.environ.pop(ENV, "")
    kept = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p != _HERE]
    if any(kept):
        os.environ["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        os.environ.pop("PYTHONPATH", None)
    if path and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Results(config, path), "agentdeck_results_writer")


class _Results:
    def __init__(self, config, path):
        self._config = config
        self._run = uuid.uuid4().hex
        self._outcomes = {}
        self._written = 0
        try:
            self._fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        except OSError:
            self._fd = None

    def _write(self, event, **record):
        if self._fd is None:
            return
        record = {"event": event, **record, "at": time.time(), "run": self._run}
        try:
            line = (json.dumps(record, separators=(",", ":")) + "\n").encode()
            if os.write(self._fd, line) != len(line):
                raise OSError("short write")
        except (OSError, TypeError, ValueError):
            # Never fail the tests. No end line follows, so the file is not trusted.
            os.close(self._fd)
            self._fd = None

    def pytest_sessionstart(self):
        # Which words of the command name tests, as pytest itself read them: a repeat swaps
        # exactly those.
        named = [str(word) for word in getattr(self._config.option, "file_or_dir", None) or ()]
        self._write("begin", named=named)

    def _name(self, nodeid):
        return self._config.cwd_relative_nodeid(nodeid)  # as pytest's own summary prints it

    def pytest_runtest_logstart(self, nodeid):
        self._write("start", test=self._name(nodeid), worker="")

    def pytest_runtest_logreport(self, report):
        if report.outcome == "rerun":  # pytest-rerunfailures: only the last try counts
            self._outcomes.pop(report.nodeid, None)
            return
        before = self._outcomes.get(report.nodeid)
        if before in ("failed", "error"):
            return
        if report.failed:
            now = "error" if report.when in ("setup", "teardown") else "failed"
        elif hasattr(report, "wasxfail"):
            now = "xfailed" if report.skipped else "xpassed"
        elif report.skipped:
            now = "skipped"
        elif report.when == "call":
            now = "passed"
        else:
            return
        self._outcomes[report.nodeid] = now

    def pytest_collectreport(self, report):
        if report.failed:
            self._stop(report.nodeid, "error")

    def _stop(self, nodeid, outcome):
        self._written += 1
        self._write("stop", test=self._name(nodeid), worker="", outcome=outcome)

    def pytest_runtest_logfinish(self, nodeid):
        self._stop(nodeid, self._outcomes.pop(nodeid, "unknown"))

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session):
        yield
        for nodeid, outcome in self._outcomes.items():  # its worker crashed: no finish came
            self._stop(nodeid, outcome)
        self._write("end", exit=int(session.exitstatus), tests=self._written)
