"""An agent's own trial run loads no connected services (#6679)."""

from __future__ import annotations

import json
import os
import socket
import subprocess

import pytest

from agentdeck.heavy_shim import claude

FLAG = "--strict-mcp-config"


@pytest.fixture
def run(tmp_path):
    """Call ``claude`` as a chat's shell does; the real one prints its arguments and input."""
    launcher = claude.ensure_claude(tmp_path / "a deck" / "claude-shim")
    real = tmp_path / "real bin"
    real.mkdir()
    (real / "claude").write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        "print(json.dumps([sys.argv[1:], sys.stdin.read()]))\nsys.exit(3)\n"
    )
    (real / "claude").chmod(0o755)

    def call(*args, path=f"{launcher}:{real}:/usr/bin:/bin", **kwargs):
        kwargs = {"stderr": subprocess.PIPE, **kwargs}
        return subprocess.run(
            ["claude", *args],
            env={**os.environ, "PATH": path},
            input="a\nb",
            stdout=subprocess.PIPE,
            text=True,
            timeout=30,
            **kwargs,
        )

    call.launcher = launcher
    return call


@pytest.mark.parametrize(
    "args",
    [
        ["-p", "--tools", ""],
        ["-p", "--tools", "Read,Grep", "--allowedTools", "Read", "Bash(git log:*)"],
        ["--tools=Bash", "--print", "--model", "haiku", "two  words * $HOME"],
        # Talking about a service in the prompt is not asking for one.
        ["-p", "--tools", "Bash", "--model", "haiku", "is mcp__x or ToolSearch there?"],
        ["-p", "--allowedTools", "Read", "--tools", "Read", "--", "why mcp__x?"],
    ],
)
def test_a_trial_with_a_tool_list_gets_the_flag(run, args):
    done = run(*args)
    assert json.loads(done.stdout) == [[FLAG, *args], "a\nb"]
    assert done.returncode == 3
    assert FLAG in done.stderr and "add ToolSearch to --tools" in done.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["-p", "--tools", "", FLAG],
        ["-p", "--mcp-config", "x.json", "--tools", "Read"],
        ["-p", "--mcp-config=x.json", "--tools", "Read"],
        ["-p", "--safe-mode", "--tools", ""],
        ["-p", "--tools", "Read,ToolSearch"],
        ["-p", "--tools", "Read", "ToolSearch"],
        ["-p", "--tools=default"],
        # How chats send an approved message through a connected service.
        ["-p", "--tools", "", "--allowedTools", "mcp__chat__send"],
        ["-p", "--tools", "", "--allowed-tools=Read,mcp__chat__send"],
        ["-p", "hello"],
        ["mcp", "list"],
        [],
    ],
)
def test_every_other_call_is_left_alone(run, args):
    done = run(*args)
    assert json.loads(done.stdout) == [args, "a\nb"]
    assert (done.returncode, done.stderr) == (3, "")


@pytest.mark.parametrize("form", [["--output-format", "json"], ["--output-format=stream-json"]])
def test_the_note_stays_out_of_json_that_is_parsed(run, form):
    joined = run("-p", "--tools", "", *form, stderr=subprocess.STDOUT)
    assert json.loads(joined.stdout)[0][0] == FLAG
    assert FLAG in run("-p", "--tools", "", *form).stderr
    assert "AgentDeck added" in run("-p", "--tools", "", stderr=subprocess.STDOUT).stdout


def test_without_a_real_claude_it_says_so(run):
    done = run("-p", "--tools", "", path=f"{run.launcher}:/nonexistent")
    assert (done.returncode, done.stderr) == (127, "claude: command not found\n")


def test_a_chat_starts_as_the_real_program(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_HEAVY_SHIM_DIR", str(tmp_path / "heavy-shim"))
    real = tmp_path / "bin" / "claude"
    real.parent.mkdir()
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    once = claude.claude_path({"PATH": str(real.parent)})
    assert once == f"{tmp_path / 'claude-shim'}:{real.parent}"
    assert claude.claude_path({"PATH": once}) == once
    assert claude.real_claude({"PATH": once}) == str(real)
    assert claude.real_claude({"PATH": str(tmp_path / "claude-shim")}) == "claude"


def test_an_uninstallable_launcher_leaves_the_path(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("AGENTDECK_HEAVY_SHIM_DIR", str(tmp_path / "file" / "heavy-shim"))
    assert claude.claude_path({"PATH": "/usr/bin"}) == "/usr/bin"


def _shell(command, environment):
    """Run ``command`` as Claude Code does, on an input that stays open and silent."""
    before = open(environment["CLAUDE_ENV_FILE"]).read()
    ours, theirs = socket.socketpair()
    with ours, theirs:
        return subprocess.run(
            ["bash", "-c", f"{before}\n{command}"],
            stdin=theirs,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout


def test_a_command_waiting_for_input_ends_and_real_input_still_arrives(tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "shim_dir", lambda: tmp_path / "deck" / "shim")
    environment = {}
    claude.give_empty_input(environment)
    claude.give_empty_input(environment)  # the next chat's start finds the file there

    heredoc = "cat <<'E'\nblock\nE\n"
    assert _shell(heredoc + "f=; sed -n 1,40p $f; echo end", environment) == "block\nend\n"
    (tmp_path / "file").write_text("from file\n")
    scripts = f"bash -c cat < {tmp_path}/file; echo piped | bash -c cat; bash -s <<'E'\necho s\nE"
    assert _shell(scripts, environment) == "from file\npiped\ns\n"


def test_a_chat_with_its_own_shell_file_keeps_it():
    environment = {"CLAUDE_ENV_FILE": "/mine"}
    claude.give_empty_input(environment)
    assert environment == {"CLAUDE_ENV_FILE": "/mine"}
