"""A command cut by its ``timeout`` still shows what it had printed (#6370, #6454)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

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
        "timeout --foreground 20 {show} pytest x",
        "timeout 20 {show} job submit -- pytest x",
        # On a terminal: from another group the command could not read what is typed.
        f'{sys.executable} -c \'import pty; pty.spawn(["timeout", "20", "{{show}}"])\''
        " | tr -d '\\r'",
    ],
)
def test_other_commands_reach_the_real_program_untouched(launcher, tmp_path, command):
    (tmp_path / "show").write_text('#!/bin/sh\necho "[$PYTHONPATH$PYTHONUNBUFFERED]"\n')
    (tmp_path / "show").chmod(0o755)
    done = _shell(launcher, command.format(show="./show"), tmp_path)
    assert (done.stdout, done.stderr) == ("[]\n", "")


# What `timeout` hears from its clock at the limit, sent by the command: no waiting for one.
AT_LIMIT = "kill -ALRM $PPID"
CUT = "The time limit stopped this command. Its output ends where it was stopped.\n"


@pytest.mark.parametrize(
    "command",
    [
        "timeout 20 ./slow | tail -3",
        "timeout 20 ./slow 2>/dev/null | tail -3",
        "timeout 20 ./slow 2>&1 | grep -v limit",
        "timeout -s INT -k 5 20 ./slow | sort | tail -3",
    ],
)
def test_the_limit_leaves_what_any_command_had_printed_and_says_so(launcher, tmp_path, command):
    (tmp_path / "slow").write_text(f"#!/bin/sh\necho early\n{AT_LIMIT}\nexec sleep 30\n")
    (tmp_path / "slow").chmod(0o755)
    done = _shell(launcher, f'{command}; echo "rc ${{PIPESTATUS[0]}}"', tmp_path)
    assert (done.stdout, done.stderr) == ("early\nrc 124\n", CUT)


def test_the_notice_spoils_neither_a_plain_log_nor_the_exit_code(launcher, tmp_path):
    (tmp_path / "slow").write_text(f"#!/bin/sh\necho early\n{AT_LIMIT}\nexec sleep 30\n")
    (tmp_path / "slow").chmod(0o755)
    # A log opened with `>`, not `>>`; then a reader that has gone before the limit.
    done = _shell(
        launcher,
        "bash -c 'timeout 20 ./slow 2>&1 | tail -3; echo b' >log 2>&1; cat log\n"
        "{ sleep 0.1; timeout 20 ./slow >/dev/null 2>&1; echo rc $? >rc; } 2>&1 | true; cat rc",
        tmp_path,
    )
    assert done.stdout == f"early\n{CUT}b\nrc 124\n"


@pytest.mark.parametrize("options", ["", "-I"])
def test_a_cut_python_shows_what_it_had_not_flushed(launcher, tmp_path, options):
    (tmp_path / "slow.py").write_text(
        "import os, signal, time\nprint('early')\n"
        "os.kill(os.getppid(), signal.SIGALRM)\ntime.sleep(30)\n"
    )
    done = _shell(
        launcher, f"timeout 20 {sys.executable} {options} slow.py | tail -3; echo end", tmp_path
    )
    assert (done.stdout, done.stderr) == ("early\nend\n", CUT)


def test_any_command_that_ends_in_time_is_as_without_the_launcher(launcher, tmp_path):
    script = "cat; echo $limit-$tests-$PYTHONPATH; exit 3"
    done = _shell(
        launcher,
        f"export limit=a tests=b; echo typed | timeout 20 sh -c '{script}'; echo rc $?",
        tmp_path,
    )
    assert (done.stdout, done.stderr) == ("typed\na-b-\nrc 3\n", "")


def test_a_command_killed_by_something_else_is_not_blamed_on_the_limit(launcher, tmp_path):
    done = _shell(launcher, "timeout 20 sh -c 'kill -KILL $$'; echo rc $?", tmp_path)
    assert done.stdout == "rc 137\n"
    assert "or by something else" in done.stderr and CUT not in done.stderr


@pytest.mark.parametrize("signal", ["INT", "TERM"])
def test_a_stop_reaches_the_command_as_the_same_signal(launcher, tmp_path, signal):
    (tmp_path / "waits").write_text(
        "#!/bin/bash\ntrap 'echo got INT; exit 5' INT\ntrap 'echo got TERM; exit 5' TERM\n"
        "touch ready\nwhile :; do sleep 0.02; done\n"
    )
    (tmp_path / "waits").chmod(0o755)
    done = _shell(
        launcher,
        "timeout 20 ./waits & while [ ! -e ready ]; do sleep 0.02; done\n"
        f"kill -{signal} $!; wait $!; echo rc $?",
        tmp_path,
    )
    assert done.stdout == f"got {signal}\nrc 5\n"
    assert "time limit" not in done.stderr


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


STUCK = """
import subprocess, threading
def test_bad(): assert 1 == 2
def test_hang():
    child = subprocess.Popen(["sleep", "60"])
    open("child", "w").write(str(child.pid))
    threading.Event().wait(30)
"""
IN_LINE = """
import time
def take_a_slot(): time.sleep(0.2)
def test_waits_its_turn(): take_a_slot()
"""


def _limited(launcher, tmp_path, suite, options="", limit="0.1"):
    (tmp_path / "test_long.py").write_text(suite)
    return _shell(
        launcher,
        # Only this plugin: loading the others takes most of a short run's time.
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 "
        f"PYTHONPATH={launcher / 'python'} AGENTDECK_TEST_LIMIT={limit} {sys.executable} "
        f"-m pytest -p agentdeck_cut -q {options} -c /dev/null --rootdir . "
        '-p no:cacheprovider test_long.py 2>&1 | tail -12; echo "rc ${PIPESTATUS[0]}"',
        tmp_path,
    ).stdout


@pytest.mark.parametrize(
    ("options", "code"), [("", 1), ("-p xdist -n 1", 2)], ids=["one process", "workers"]
)
def test_a_hanging_test_is_named_and_ends_the_run_with_all_it_started(
    launcher, tmp_path, options, code
):
    out = _limited(launcher, tmp_path, STUCK, options)
    assert "FAILED test_long.py::test_bad" in out
    assert "1 test failed to end in 0.1 s: test_long.py::test_hang" in out
    assert f"rc {code}\n" in out
    child = Path("/proc", (tmp_path / "child").read_text(), "stat")
    assert not child.exists() or ") Z " in child.read_text()


@pytest.mark.parametrize(
    ("suite", "limit"),
    [
        (IN_LINE, "0.1"),
        (IN_LINE.replace("take_a_slot", "wait_for_card"), "0.1"),
        (IN_LINE.replace("take_a_slot", "slow"), "0"),
    ],
    ids=["waits in line", "waits for the graphics card", "no limit"],
)
def test_a_slow_healthy_test_is_left_alone(launcher, tmp_path, suite, limit):
    assert "1 passed" in _limited(launcher, tmp_path, suite, limit=limit)


def test_the_plugin_folder_comes_after_the_chats_own_pythonpath(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_HEAVY_SHIM_DIR", str(tmp_path / "heavy-shim"))
    plugin = str(tmp_path / "timeout-shim" / "python")
    assert timeout.plugin_pythonpath({}) == plugin
    both = timeout.plugin_pythonpath({"PYTHONPATH": "/given"})
    assert both == f"/given{os.pathsep}{plugin}"
    assert timeout.plugin_pythonpath({"PYTHONPATH": both}) == both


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
