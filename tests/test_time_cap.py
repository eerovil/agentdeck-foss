"""The per-test time limits a pod run enforces on non-browser tests (#3053)."""

from __future__ import annotations

import itertools
import re
import subprocess
import sys
import time
from pathlib import Path

import conftest
import pytest
from conftest import (
    TIME_CAP_ENV,
    TIME_WARN_ENV,
    charged_wait,
    cpu_wait_s,
    machine_cpu_s,
    over_time_cap,
    seconds_from_env,
    slow_test_summary,
)
from public_copy import shipped

#: `be_slow.py` for the inner test files below. Now and then the kernel counts nearly a whole
#: sleep as waiting for a CPU, which the cap takes off (#5801: 13 of 19,200 sleeps of 0.07 s),
#: so one plain sleep past the cap can look fast. This goes on until the cap's own clock has
#: charged the time. It stops after 5 s, so a cap that charges no sleep cannot hang the run.
BE_SLOW = """
import time

from conftest_under_test import _clock, since, unloaded_s

def be_slow(seconds):
    start = _clock()
    while unloaded_s(*since(start)) < seconds and time.perf_counter() - start[0] < 5:
        time.sleep(seconds / 5)
"""


def test_a_test_over_the_cap_twice_fails_naming_itself_and_its_times() -> None:
    assert over_time_cap("tests/t.py::fast", [(1.0, 0.0)], 1.0) is None
    # One stall, then fast on the second run: not the test's fault.
    assert over_time_cap("tests/t.py::stalled", [(4.2, 0.0), (0.1, 0.0)], 1.0) is None
    reason = over_time_cap("tests/t.py::slow", [(1.24, 0.0), (1.31, 0.0)], 1.0)
    assert reason is not None
    assert "tests/t.py::slow took 1.24 s, then 1.31 s, over the 1 s per-test cap" in reason


def test_time_spent_waiting_for_a_cpu_is_not_charged_to_the_test() -> None:
    # A 0.9 s test that sat 0.3 s behind the run's other workers.
    assert over_time_cap("tests/t.py::busy_pod", [(1.2, 0.3)], 1.0) is None
    # A wait the kernel could not report never makes a test look slower.
    assert "took 1.20 s" in over_time_cap("tests/t.py::x", [(1.2, -1.0)], 1.0)
    assert cpu_wait_s() >= 0.0


def test_the_wait_of_the_processes_a_test_starts_is_not_charged_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deploy script's processes used 0.2 s of CPU on a node whose tasks waited 3 s
    # for every second they ran; the test's own thread, blocked on them, waited only
    # 0.03 s (#4033).
    assert charged_wait(own=0.03, children=0.2, wait_per_run=3.0, idle=0.9) == pytest.approx(0.63)
    # A test that sleeps uses no CPU in child processes: a busy node takes nothing off.
    assert charged_wait(own=0.0, children=0.0, wait_per_run=9.0, idle=2.0) == 0.0
    # Never more than the time the test was not running itself.
    assert charged_wait(own=0.03, children=0.4, wait_per_run=9.0, idle=0.5) == 0.5
    assert charged_wait(own=0.03, children=0.4, wait_per_run=9.0, idle=-0.1) == 0.03

    assert machine_cpu_s(tmp_path, {0}) == (0.0, 0.0)
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc/schedstat").write_text(
        "version 15\ntimestamp 5740416880\n"
        "cpu0 0 0 0 0 0 0 3000000000 1000000000 5\n"
        "domain0 0000000f 0 0 0 0 0 0 0 0 0 0\n"
        "cpu1 0 0 0 0 0 0 1000000000 500000000 5\n"
    )
    assert machine_cpu_s(tmp_path, {0, 1}) == (4.0, 1.5)
    assert machine_cpu_s(tmp_path, {1}) == (1.0, 0.5)
    # macOS has no CPU affinity: plain wall time, not a crash.
    monkeypatch.delattr(conftest.os, "sched_getaffinity", raising=False)
    assert machine_cpu_s(tmp_path) == (0.0, 0.0)


def test_a_sleeping_test_beside_busy_processes_is_charged_its_sleep() -> None:
    # Two busy processes, standing in for the run's other workers, while this test only
    # sleeps. Each is started inside the `try`, so a failed start still stops the others.
    hogs: list[subprocess.Popen] = []
    try:
        for _ in range(2):
            hogs.append(subprocess.Popen([sys.executable, "-c", "while True: pass"]))
        # The kernel itself can count a sleep as a wait now and then (see `BE_SLOW`), so one
        # sleep in three charged in full is enough. A cap that let sleeps off fails them all.
        charged: list[float] = []
        while len(charged) < 3 and max(charged, default=0.0) < 0.19:
            start = conftest._clock()
            time.sleep(0.2)
            charged.append(conftest.unloaded_s(*conftest.since(start)))
    finally:
        for hog in hogs:
            hog.kill()
            hog.wait()
    assert max(charged) >= 0.19, charged


def test_tests_over_the_warning_are_named_slowest_first() -> None:
    assert slow_test_summary({}, 0.5, 1.0) == []
    lines = slow_test_summary({"tests/a.py::a": 0.61, "tests/b.py::b": 0.93}, 0.5, 1.0)
    assert (
        lines[0] == "2 tests took over 0.5 s without failing the 1 s cap (#3053). Make them faster:"
    )
    assert lines[1:] == ["  0.93 s  tests/b.py::b", "  0.61 s  tests/a.py::a"]


def test_the_limits_are_measured_only_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TIME_CAP_ENV, raising=False)
    assert seconds_from_env(TIME_CAP_ENV) is None
    monkeypatch.setenv(TIME_CAP_ENV, " ")
    assert seconds_from_env(TIME_CAP_ENV) is None
    monkeypatch.setenv(TIME_CAP_ENV, "0.5")
    assert seconds_from_env(TIME_CAP_ENV) == 0.5
    for bad in ("fast", "0", "-1", "nan", "inf"):
        monkeypatch.setenv(TIME_CAP_ENV, bad)
        with pytest.raises(pytest.UsageError):
            seconds_from_env(TIME_CAP_ENV)


@shipped("scripts/kube_pytest.sh")
def test_pods_set_the_limits_and_browser_and_listed_tests_are_exempt() -> None:
    script = (Path(__file__).parents[1] / "scripts" / "kube_pytest.sh").read_text()
    assert f'- name: {TIME_CAP_ENV}\n          value: "1"' in script
    assert f'- name: {TIME_WARN_ENV}\n          value: "0.5"' in script

    class Item:
        def __init__(self, nodeid: str, browser: bool) -> None:
            self.nodeid = nodeid
            self.stash = pytest.Stash()
            self.browser = browser
            self.markers: list = []

        def get_closest_marker(self, name: str):
            return object() if self.browser and name == "browser" else None

        def add_marker(self, marker) -> None:
            self.markers.append(marker)

    listed = conftest._TOO_SLOW_LIST.read_text().splitlines()[-1].strip()
    items = [Item(listed, False), Item("tests/t.py::b", True), Item("tests/t.py::plain", False)]

    class Config:
        def getoption(self, name: str, default=None):
            return default

    conftest._skip_too_slow(Config(), items)
    assert [item.stash.get(conftest._CAP_EXEMPT, False) for item in items] == [True, True, False]


def test_a_second_run_that_raises_anything_never_fails_the_test() -> None:
    def raising(exc: BaseException):
        def run() -> None:
            raise exc

        return run

    for exc in (
        AssertionError(),
        pytest.fail.Exception("failed"),
        pytest.skip.Exception("skipped"),
        pytest.xfail.Exception("xfailed"),
    ):
        assert conftest.retimed(raising(exc)) is None

    def with_a_deploy() -> None:
        with conftest.deploy_off_the_clock():
            time.sleep(0.02)

    (wall, waited), (whole, _) = conftest.retimed(with_a_deploy)
    assert wall >= 0.0 and waited >= 0.0
    assert whole >= wall + 0.02


def test_the_slow_list_does_not_count_the_time_of_reading_the_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every reading of this clock costs a second, and the body none: one reading after it
    # gives both times, in the first run and in the second.
    class Item:
        stash = pytest.Stash()

        def runtest(self) -> None:
            pass

    class Passed:
        excinfo = None

    monkeypatch.setenv(TIME_CAP_ENV, "0.5")
    with monkeypatch.context() as patched:
        reads = itertools.count()
        patched.setattr(conftest, "_clock", lambda: (float(next(reads)), 0.0, 0.0, 0.0, 0.0, 0.0))
        patched.setattr(conftest, "_deploys", None)  # Put back for this test's own body.
        hook = conftest.pytest_runtest_call(Item())
        next(hook)
        with pytest.raises(StopIteration):
            hook.send(Passed())
    assert Item.stash[conftest._TIMINGS] == [(1.0, 0.0), (1.0, 0.0)]
    assert Item.stash[conftest._WHOLE] == [(1.0, 0.0), (1.0, 0.0)]


pytest_plugins = ["pytester"]


def test_a_capsys_test_slow_twice_fails_on_time_not_on_its_output(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second run happens inside pytest's capture, so a test reading its own output
    # still passes it and is failed for its time, not let off by a capture error.
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    pytester.makeconftest(
        "from conftest_under_test import pytest_runtest_call, pytest_runtest_makereport\n"
    )
    (pytester.path / "conftest_under_test.py").write_text(
        Path(conftest.__file__).read_text(encoding="utf-8")
    )
    pytester.makepyfile(
        """
        from be_slow import be_slow

        def test_prints(capsys):
            print("hello")
            be_slow(0.03)
            assert capsys.readouterr().out == "hello\\n"
        """,
        be_slow=BE_SLOW,
    )
    monkeypatch.setenv(TIME_CAP_ENV, "0.01")
    result = pytester.runpytest_inprocess("-p", "no:xdist", "-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*took *, then *, over the 0.01 s per-test cap each time*"])


def test_a_deploy_is_counted_and_listed_but_not_timed(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner's decision on #5600: a body's deploys are off the cap, at most five of them;
    the rest of the body is still timed, and the slow list shows the whole time."""
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    pytester.makeconftest(
        "from conftest_under_test import (\n"
        "    note_slow_test, pytest_runtest_call, pytest_runtest_makereport,\n"
        "    pytest_terminal_summary,\n"
        ")\n\n"
        "pytest_runtest_logreport = lambda report: note_slow_test(report)\n"
    )
    (pytester.path / "conftest_under_test.py").write_text(
        Path(conftest.__file__).read_text(encoding="utf-8")
    )
    pytester.makepyfile(
        """
        import pytest
        from be_slow import be_slow
        from conftest_under_test import deploy_off_the_clock

        def deploy(seconds=0.0):
            with deploy_off_the_clock():
                be_slow(seconds)

        @pytest.fixture
        def deployed_often():
            for _ in range(6):
                deploy()

        def test_slow_deploy():
            deploy(0.07)

        def test_slow_beside_a_deploy():
            deploy(0.01)
            be_slow(0.07)

        def test_five(deployed_often):
            for _ in range(5):
                deploy()

        def test_six():
            for _ in range(6):
                deploy()
        """,
        be_slow=BE_SLOW,
    )
    args = ("-p", "no:xdist", "-p", "no:cacheprovider")
    monkeypatch.setenv(TIME_CAP_ENV, "0.05")
    monkeypatch.setenv(TIME_WARN_ENV, "0.05")
    result = pytester.runpytest_inprocess(*args)
    result.assert_outcomes(passed=2, failed=2)
    result.stdout.fnmatch_lines(
        [
            "*::test_slow_beside_a_deploy took *, then *, over the 0.05 s per-test cap each time*",
            "*more than 5 deploys in one test*",
            "*took over 0.05 s*",
            "* s  *::test_slow_deploy",
        ]
    )
    # The count holds where nothing is timed, so a sixth deploy fails before a pod sees it.
    monkeypatch.delenv(TIME_CAP_ENV)
    monkeypatch.delenv(TIME_WARN_ENV)
    pytester.runpytest_inprocess(*args, "-k", "five or six").assert_outcomes(passed=1, failed=1)


def test_a_sixth_deploy_fails_the_test_however_its_error_is_lost(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count holds on every run (#5600 review), also where pytest ignores the error the
    sixth deploy raises, or reports the test as skipped or as an expected failure."""
    pytester.makeini("[pytest]\nasyncio_default_fixture_loop_scope = function\n")
    pytester.makeconftest(
        "from conftest_under_test import pytest_runtest_call, pytest_runtest_makereport\n"
    )
    (pytester.path / "conftest_under_test.py").write_text(
        Path(conftest.__file__).read_text(encoding="utf-8")
    )
    pytester.makepyfile(
        """
        import pytest
        from be_slow import be_slow
        from conftest_under_test import deploy_off_the_clock

        @pytest.fixture
        def runs():
            return []

        def deploy(times):
            for _ in range(times):
                with deploy_off_the_clock():
                    pass

        def slow_then(runs, second):
            runs.append(1)
            be_slow(0.02)
            deploy(5 if len(runs) == 1 else second)

        def test_second_run(runs):
            slow_then(runs, 6)

        def test_second_run_behind_another_error(runs):
            try:
                slow_then(runs, 6)
            finally:
                assert len(runs) == 1

        def test_hidden_in_the_body():
            try:
                deploy(6)
            except BaseException:
                pass

        def test_hidden_by_a_skip():
            try:
                deploy(6)
            finally:
                pytest.skip()

        def test_hidden_by_an_expected_failure():
            try:
                deploy(6)
            finally:
                pytest.xfail()

        @pytest.mark.xfail
        def test_hidden_by_a_marker():
            deploy(6)

        @pytest.mark.xfail
        def test_expected_failure():
            deploy(5)
            assert False

        def test_skip():
            deploy(5)
            pytest.skip()

        def test_second_run_five_then_an_error(runs):
            slow_then(runs, 5)
            assert len(runs) == 1
        """,
        be_slow=BE_SLOW,
    )
    args = ("-p", "no:xdist", "-p", "no:cacheprovider")
    monkeypatch.setenv(TIME_CAP_ENV, "0.01")
    result = pytester.runpytest_inprocess(*args)
    result.assert_outcomes(passed=1, skipped=1, xfailed=1, failed=6)
    result.stdout.fnmatch_lines(["more than 5 deploys in one test*"] * 6)
    monkeypatch.delenv(TIME_CAP_ENV)
    result = pytester.runpytest_inprocess(*args, "-k", "hidden")
    result.assert_outcomes(failed=4)


def test_every_skip_list_entry_names_a_test_that_exists() -> None:
    """A stale entry silently puts its test back in the per-change gate (#3623)."""
    root = Path(__file__).parents[1]
    missing = []
    for nodeid in conftest._too_slow_ids():
        path, _, name = nodeid.partition("::")
        function = re.split(r"[\[:]", name)[0]
        source = root / path
        # The public copy leaves some test files out but keeps this list whole (#3623).
        public_copy = not (root / "scripts" / "export_public.py").exists()
        if public_copy and not source.is_file():
            continue
        if not source.is_file() or not re.search(
            rf"^\s*(?:async )?def {re.escape(function)}\(", source.read_text(), re.MULTILINE
        ):
            missing.append(nodeid)
    assert not missing, missing
