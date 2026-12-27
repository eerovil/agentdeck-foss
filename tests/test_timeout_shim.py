"""A test run cut by its ``timeout`` still says what it had found (#6370)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from agentdeck.heavy_shim import install, timeout

SUITE = """
import os, pathlib, pytest, signal, time
def test_ok(): pass
def test_bad(): assert 1 == 2
def test_inner(tmp_path):
    # A pytest inside the test must not take over the outer run's report.
    (tmp_path / "test_in.py").write_text("def test_in(): pass")
    pytest.main(["-q", "-c", "/dev/null", "-p", "no:cacheprovider", str(tmp_path)])
def test_hang():
    # An xdist worker is ahead of the main process, which reports: let it hear of this test.
    while not pathlib.Path("hang-started").exists():
        time.sleep(0.01)
    # The signal the limit sends, without waiting for one.
    os.killpg(os.getpgid({parent}), signal.SIGURG)
    time.sleep(30)
"""

# `trylast`: after the plugin under test has noted the start.
CONFTEST = """
import os, pathlib, pytest
@pytest.hookimpl(trylast=True)
def pytest_runtest_logstart(nodeid):
    if nodeid.endswith("::test_hang") and "PYTEST_XDIST_WORKER" not in os.environ:
        pathlib.Path("hang-started").touch()
"""


@pytest.fixture
def launcher(tmp_path):
    directory = timeout.ensure_timeout(tmp_path / "timeout-shim")
    if directory is None:
        pytest.skip("this host has no timeout program")
    return directory


def _shell(launcher, script, cwd):
    """Run ``script`` as Claude's Bash tool does: job control on, launcher first on PATH."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "PYTHONPATH"))}
    env["PATH"] = f"{launcher}{os.pathsep}/usr/bin{os.pathsep}/bin"
    return subprocess.run(
        ["bash", "-c", f"set -m\n{script}"],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _program(tmp_path, body):
    path = tmp_path / "pytest"
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


def test_the_limit_spares_the_filter_and_the_rest_of_the_command(launcher, tmp_path):
    _program(
        tmp_path,
        "trap 'echo 1 failed; trap - TERM; kill -TERM 0' URG\nwhile :; do sleep 0.02; done",
    )
    done = _shell(
        launcher, 'timeout 0.2 ./pytest -q | tail -3; echo "rc ${PIPESTATUS[0]}"', tmp_path
    )
    assert done.stdout.splitlines() == ["1 failed", "rc 124"]
    assert "agentdeck job submit" in done.stderr


def test_a_run_killed_by_something_else_is_not_blamed_on_the_limit(launcher, tmp_path):
    _program(tmp_path, "kill -KILL $$")
    done = _shell(launcher, "timeout 20 ./pytest -q; echo rc $?", tmp_path)
    assert done.stdout == "rc 137\n"
    assert "or by something else" in done.stderr and "job submit" not in done.stderr


def test_a_run_that_ends_in_time_keeps_its_input_output_and_exit_code(launcher, tmp_path):
    _program(tmp_path, "cat; exit 3")
    done = _shell(launcher, "echo typed | timeout 20 ./pytest -q; echo rc $?", tmp_path)
    assert (done.stdout, done.stderr) == ("typed\nrc 3\n", "")


@pytest.mark.parametrize(
    "command",
    [
        "timeout 20 {show}",
        "timeout --foreground 20 {show} pytest x",
        "timeout 20 {show} job submit -- pytest x",
    ],
)
def test_other_commands_reach_the_real_program_untouched(launcher, tmp_path, command):
    (tmp_path / "show").write_text('#!/bin/sh\necho "[$PYTHONPATH]"\n')
    (tmp_path / "show").chmod(0o755)
    done = _shell(launcher, command.format(show="./show"), tmp_path)
    assert (done.stdout, done.stderr) == ("[]\n", "")


@pytest.mark.parametrize("workers", ["", "-n 1"])
def test_a_cut_pytest_names_its_failures_and_the_running_test(launcher, tmp_path, workers):
    parent = "os.getppid()" if workers else "os.getpid()"
    (tmp_path / "test_cut.py").write_text(SUITE.format(parent=parent))
    (tmp_path / "conftest.py").write_text(CONFTEST)
    done = _shell(
        launcher,
        f"timeout 50 {sys.executable} -m pytest -q {workers} -c /dev/null --rootdir . "
        "-p no:cacheprovider test_cut.py 2>&1 | tail -5",
        tmp_path,
    )
    assert "FAILED test_cut.py::test_bad" in done.stdout
    assert "1 failed, 2 passed" in done.stdout
    assert (
        "CUT OFF before it finished, passed or failed only if above: test_cut.py::test_hang"
        in done.stdout
    )


def test_the_tests_see_pythonpath_and_ctrl_c_as_they_were(launcher, tmp_path):
    (tmp_path / "test_env.py").write_text(
        "import os, signal\n"
        "def test_env(): assert os.environ['PYTHONPATH'] == '/given'\n"
        "def test_int(): assert signal.getsignal(signal.SIGINT) is signal.default_int_handler\n"
    )
    done = _shell(
        launcher,
        f"PYTHONPATH=/given timeout 50 {sys.executable} -m pytest -q -c /dev/null --rootdir . "
        "-p no:cacheprovider test_env.py",
        tmp_path,
    )
    assert done.returncode == 0, done.stdout


def test_the_path_gets_the_launcher_once(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_HEAVY_SHIM_DIR", str(tmp_path / "heavy-shim"))
    once = timeout.timeout_path({"PATH": "/usr/bin"})
    assert once == f"{tmp_path / 'timeout-shim'}{os.pathsep}/usr/bin"
    assert timeout.timeout_path({"PATH": once}) == once


def test_codex_keeps_its_refusal_and_a_permitted_run_reaches_the_launcher(tmp_path, monkeypatch):
    """Codex already shadows ``timeout`` to refuse whole suites; that one must stay first."""
    monkeypatch.setenv("AGENTDECK_HEAVY_SHIM_DIR", str(tmp_path / "heavy-shim"))
    path = install.worker_path({"PATH": timeout.timeout_path({"PATH": "/usr/bin"})})
    assert path.split(os.pathsep)[:2] == [
        str(tmp_path / "heavy-shim"),
        str(tmp_path / "timeout-shim"),
    ]
    assert install.real_program("timeout", {"PATH": path}) == str(
        tmp_path / "timeout-shim" / "timeout"
    )
