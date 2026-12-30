"""The generic enforcement half of #1287: the Claude PreToolUse hook.

`tests/conftest.py` caps a direct `pytest` in this repo, but the other projects
on this host run Node and Playwright and never load it. This hook is what makes
the cap reach them, so its matching is worth pinning: a false negative is the
pile-up back again, and a false positive stops someone testing at all.
"""

from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "scripts" / "heavy_command_hook.py"


def _module():
    spec = importlib.util.spec_from_file_location("heavy_command_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hook = _module()


@pytest.fixture(autouse=True)
def _no_slow_switch(monkeypatch):
    """The rule reads this switch from the environment too (#6603)."""
    monkeypatch.delenv("AGENTDECK_RUN_TOO_SLOW", raising=False)


@pytest.fixture
def runtime_socket(tmp_path):
    path = tmp_path / "rt.sock"  # Short: 107 characters, and a job's TMPDIR is long (#4143).
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen()
    yield path
    listener.close()


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q",
        "uv run pytest -q -m 'not browser'",
        ".venv/bin/pytest tests/",
        "npm test",
        "npm run test",
        "pnpm test -- --reporter dot",
        "npx playwright test",
        "npx vitest run",
        "cargo test",
        "go test ./...",
        "make test",
        "cd /home/me/menu-app && npm test",
        "python3 -m pytest -q",
        "uv run python -m pytest -q",
        "/usr/bin/python3 -m pytest -q",
    ],
)
def test_a_whole_suite_is_recognised(command):
    assert hook.classify.is_heavy(command)


@pytest.mark.parametrize(
    "command",
    [
        "rg pytest_helpers.py",
        "cat tests/test_jobs.py",
        "git commit -m 'add a test'",
        "ls node_modules",
        "echo 'x; pytest -q'",
        "printf '%s' 'agentdeck job status; pytest -q'",
        "echo 'x | npm test'",
    ],
)
def test_ordinary_commands_are_left_alone(command):
    assert not hook.classify.is_heavy(command)


@pytest.mark.parametrize(
    "command",
    [
        "agentdeck job submit --cwd . -- pytest -q",
        "AGENTDECK_HEAVY_SLOT_HELD=1 pytest -k one_thing",
    ],
)
def test_the_queue_and_the_escape_hatch_are_exempt(command):
    assert hook.EXEMPT.search(command)


@pytest.mark.parametrize(
    "command",
    [
        "echo AGENTDECK_HEAVY_SLOT_HELD; pytest -q",
        "AGENTDECK_HEAVY_SLOT_HELD=0 pytest -q",
        "AGENTDECK_HEAVY_SLOT_HELD=1 echo ok; pytest -q",
        "agentdeck job status; pytest -q",
    ],
)
def test_text_and_a_disabled_hatch_do_not_exempt_a_suite(command, runtime_socket):
    output = _run(
        {"tool_name": "Bash", "tool_input": {"command": command}},
        env={"AGENTDECK_CODEX_SOCKET": str(runtime_socket), "PATH": "/usr/bin:/bin"},
    )

    assert json.loads(output)["hookSpecificOutput"]["permissionDecision"] == "deny"


def _run(payload: dict, env: dict | None = None) -> str:
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


# A direct run that names one to three test files needs no slot (#6603).
SHORT_RUNS = [
    ".venv/bin/pytest tests/test_jobs.py",
    "uv run pytest -q tests/test_a.py -k 'x or y' 2>&1 | tail -5; git status --short",
    "cd /x && timeout 280 python3 -m pytest -q -n 4 tests/test_a.py::test_b > /tmp/o 2>&1",
    "podman exec web bash -lc 'cd /code && pytest shop/tests/test_a.py' | tail",
    "uv run pytest tests/test_a.py tests/test_b.py; uv run pytest tests/test_c.py",
    "uv run pytest tests/test_a.py tests/test_b.py\nuv run pytest tests/test_c.py tests/test_a.py",
    "uv run pytest -q -m 'not browser' tests/test_a.py",
    "AGENTDECK_RUN_TOO_SLOW=0 pytest tests/test_a.py",
]

NOT_SHORT = [
    "uv run pytest tests/test_a.py tests/test_b.py tests/test_c.py tests/test_d.py",
    "pytest a/test_a.py a/test_b.py; pytest a/test_c.py a/test_d.py",
    "pytest a/test_a.py a/test_b.py | tail\npytest a/test_c.py a/test_d.py",
    "pytest tests/test_a.py tests/more",
    "pytest tests/test_*.py",
    "pytest tests/test_{a,b}.py",
    "pytest $FILES tests/test_a.py",
    "pytest -k test_a.py",
    "pytest --gate-skipped tests/test_a.py",
    "pytest --whole-suite tests/test_a.py",
    "pytest -m browser tests/test_a.py",
    "pytest -m 'browser or not browser' tests/test_a.py",
    "pytest --browser chromium tests/test_a.py",
    "AGENTDECK_RUN_TOO_SLOW=1 pytest tests/test_a.py",
    "AGENTDECK_RUN_TOO_SLOW=1 timeout 300 uv run pytest tests/test_a.py",
    "env AGENTDECK_RUN_TOO_SLOW=1 pytest tests/test_a.py",
    "export AGENTDECK_RUN_TOO_SLOW=1; pytest tests/test_a.py",
    "export AGENTDECK_RUN_TOO_SLOW=1\ncd /x; pytest tests/test_a.py",
    "podman exec -e AGENTDECK_RUN_TOO_SLOW=1 web pytest tests/test_a.py",
    # A short run beside a whole suite must not carry it through.
    "pytest tests/test_a.py; npm test",
    "pytest tests/test_a.py 2>&1 | tail -5\nuv run pytest -q",
    "pytest tests/test_a.py; (uv run pytest -q)",
    "pytest tests/test_a.py; (npm test)",
    "pytest tests/test_a.py; (bash -c 'npm test')",
    "pytest tests/test_a.py; for i in 1 2; do pytest -q; done",
    "pytest tests/test_a.py; out=$(pytest -q)",
    # A continued line reads like a finished one, so it is not judged.
    "pytest tests/test_a.py \\\n tests/more",
]


@pytest.mark.parametrize("command", SHORT_RUNS)
def test_a_run_of_a_few_named_files_is_left_alone(command):
    assert not hook.classify.is_heavy(command)


@pytest.mark.parametrize("command", NOT_SHORT)
def test_more_than_a_few_named_files_is_still_a_suite(command):
    assert hook.classify.is_heavy(command)


@pytest.mark.parametrize(
    ("command", "heavy"),
    [
        ("export AGENTDECK_HEAVY_SLOT_HELD=1; pytest -q", False),
        ("cd /x\nexport A=b AGENTDECK_HEAVY_SLOT_HELD=1\npytest -q & npm test & wait", False),
        ("pytest tests/test_a.py; export AGENTDECK_HEAVY_SLOT_HELD=1; pytest -q", False),
        ("export AGENTDECK_HEAVY_SLOT_HELD=0; pytest -q", True),
        ("pytest -q; export AGENTDECK_HEAVY_SLOT_HELD=1", True),
        ("echo export AGENTDECK_HEAVY_SLOT_HELD=1; pytest -q", True),
        ("AGENTDECK_HEAVY_SLOT_HELD=1; pytest -q", True),
    ],
)
def test_an_exported_escape_hatch_covers_the_commands_after_it(command, heavy):
    assert hook.classify.is_heavy(command) is heavy


def test_a_heavy_bash_call_is_denied_with_the_command_to_run_instead(runtime_socket):
    output = _run(
        {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}, "cwd": "/home/me/hass"},
        env={"AGENTDECK_CODEX_SOCKET": str(runtime_socket), "PATH": "/usr/bin:/bin"},
    )
    decision = json.loads(output)["hookSpecificOutput"]

    assert decision["permissionDecision"] == "deny"
    assert (
        "agentdeck job submit --cwd /home/me/hass -- pytest -q"
        in (decision["permissionDecisionReason"])
    )


def test_it_fails_open_when_the_runtime_is_not_running(tmp_path):
    """Denying while the queue is down would stop every project testing at all."""
    output = _run(
        {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}, "cwd": "/home/me/hass"},
        env={"AGENTDECK_CODEX_SOCKET": str(tmp_path / "absent.sock"), "PATH": "/usr/bin:/bin"},
    )

    assert output == ""


def test_it_fails_open_when_only_a_stale_runtime_socket_remains(tmp_path):
    stale = tmp_path / "stale.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(stale))
    listener.close()
    output = _run(
        {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}},
        env={"AGENTDECK_CODEX_SOCKET": str(stale), "PATH": "/usr/bin:/bin"},
    )

    assert output == ""


def test_a_non_bash_tool_is_never_touched(runtime_socket):
    output = _run(
        {"tool_name": "Read", "tool_input": {"file_path": "pytest.ini"}},
        env={"AGENTDECK_CODEX_SOCKET": str(runtime_socket), "PATH": "/usr/bin:/bin"},
    )

    assert output == ""
