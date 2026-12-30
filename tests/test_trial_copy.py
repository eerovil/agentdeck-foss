"""A trial copy of the deck shares nothing it can write with the live one (#6604)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from agentdeck.config import AppConfig
from agentdeck.core.command import _report
from agentdeck.core.importing import gather
from agentdeck.staging import config_paths


def _script(name: str):
    path = Path(__file__).parents[1] / f"scripts/{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


trial_copy, trial_model = _script("trial_copy"), _script("trial_model")

LIVE = AppConfig.model_validate(
    {
        "server": {"port": 8756},
        "inject": {"enabled": True},
        "work_controller": {"enabled": True},
        "accounts": [{"provider": "codex", "label": "main", "config_dir": "~/.codex"}],
    }
)


def test_every_folder_is_its_own_and_nothing_acts(tmp_path):
    folder = tmp_path / "trial"
    trial_copy.prepare(folder, LIVE, 18604, empty=True)
    copy = AppConfig.model_validate(tomllib.loads((folder / "config.toml").read_text()))
    paths = config_paths(copy)
    assert paths and all(path.is_relative_to(folder) for path in paths.values()), paths
    assert (copy.server.bind, copy.server.port) == ("127.0.0.1", 18604)
    assert copy.server.trial_chats and not LIVE.server.trial_chats
    assert [a.label for a in copy.accounts] == ["main"]
    acting = (copy.inject, copy.work_controller, copy.helpers, copy.jobs, copy.github_webhook)
    assert not any(part.enabled for part in (*acting, copy.assistant, copy.claude_workers))
    assert not copy.poller.file_issues and copy.poller.issue_refresh_interval_s == 0
    assert sorted(p.name for p in (folder / "bin").iterdir()) == ["gh", "git"]
    assert subprocess.run([folder / "bin/gh", "api", "user"], capture_output=True).returncode == 1


def test_it_starts_with_its_own_address_and_nothing_inherited(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:8756")
    argv = trial_copy.command("one", tmp_path, tmp_path / "checkout", 18604)
    clean = argv.index("/usr/bin/env")
    assert argv[clean + 1] == "-i"
    given = dict(item.split("=", 1) for item in argv[clean + 2 : argv.index(sys.executable)])
    assert given["AGENTDECK_URL"] == "http://127.0.0.1:18604"
    assert given["PATH"] == str(tmp_path / "bin")
    own = {name for name, value in given.items() if value.startswith(str(tmp_path))}
    assert {"AGENTDECK_CONFIG", "AGENTDECK_GITHUB_CACHE", "XDG_RUNTIME_DIR", "TMPDIR"} <= own
    assert {"AGENTDECK_CODEX_SOCKET", "AGENTDECK_SERVICES_SOCKET"} <= own
    fence = argv[:clean]
    assert {"--property=ProtectSystem=strict", "--property=ProtectHome=read-only"} <= set(fence)
    assert f"--property=ReadWritePaths={tmp_path} /tmp" in fence
    assert f"--property=BindPaths={tmp_path}/tmp:/tmp" in fence
    assert f"--property=InaccessiblePaths=/run/user/{os.getuid()}" in fence


def test_it_does_not_start_when_the_live_folder_is_writable(tmp_path):
    serve = trial_copy.SERVE.replace(str(trial_copy.staging.DATA), str(tmp_path))
    ran = subprocess.run([sys.executable, "-c", serve], capture_output=True, text=True)
    assert ran.returncode == 1 and "not starting" in ran.stderr


def test_the_new_cores_copy_has_only_an_account_of_its_own_and_a_model_on_this_computer(tmp_path):
    folder = tmp_path / "trial"
    trial_copy.prepare(folder, LIVE, 18604, empty=True)
    trial_copy.prepare_core(folder, *[Path("/usr/bin/true")] * 2)
    copy = AppConfig.model_validate(tomllib.loads((folder / "config.toml").read_text()))
    accounts = [(account.provider, account.label) for account in copy.accounts]
    assert accounts == [("claude_code", "trial"), ("claude_code", "spare"), ("codex", "trial")]
    assert all(Path(account.config_dir).is_relative_to(folder) for account in copy.accounts)
    assert all(path.is_relative_to(folder) for path in config_paths(copy).values())
    assert copy.inject.enabled and copy.claude_workers.enabled
    told = trial_copy.core_environment(folder, 1234)
    assert told["HOME"] == str(folder / "home") and "127.0.0.1" in told["ANTHROPIC_BASE_URL"]
    scoped = [folder / "bin/systemd-run", "--user", "--scope", "--", "/usr/bin/echo", "it runs"]
    env = {"XDG_RUNTIME_DIR": str(folder / "run")}
    ran = subprocess.run(scoped, capture_output=True, text=True, env=env)
    assert ran.stdout == "it runs\n"
    chats = trial_copy.core_chats(folder)
    assert [chat["key"] for chat in chats] == list(trial_copy.CORE_CHATS)
    assert _report(gather(copy)) == 0, "agentdeck core use new takes them all over"


def test_the_stand_in_model_reads_only_what_the_person_wrote():
    said = trial_model.last_words(
        {
            "messages": [
                {"role": "user", "content": "work 900"},
                {"role": "assistant", "content": "done"},
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "<system-reminder>x</system-reminder>"}],
                },
                {"role": "user", "content": [{"type": "text", "text": "work 20 on it"}]},
                {"role": "system", "content": "work 30"},
            ]
        }
    )
    assert said == ["work 20 on it"] and trial_model.seconds(said) == 20


def _copies(tmp_path, monkeypatch, *, opened="", asked=(1, ""), database=None):
    """A trials folder, and a stand-in for what ``ss`` and the journal say."""
    monkeypatch.setattr(trial_copy, "TRIALS", tmp_path)
    ended = []

    def run(argv, **_kwargs):
        code, said = {"ss": (0, opened), "journalctl": asked}.get(argv[0], (0, ""))
        return subprocess.CompletedProcess(argv, code, said, "")

    monkeypatch.setattr(trial_copy.subprocess, "run", run)
    monkeypatch.setattr(trial_copy, "stop", ended.append)

    def copy(name, days, *, kept=False):
        folder = tmp_path / name
        (folder / "bin").mkdir(parents=True)
        (folder / "config.toml").write_text(
            f'[server]\nport = 18604\n[history]\ndb_path = "{folder}/agentdeck.db"\n'
        )
        if database:
            (folder / "agentdeck.db").write_bytes(database)
        made = time.time() - days * 86400
        os.utime(folder / "bin", (made, made))
        if kept:
            (folder / trial_copy.KEPT).touch()
        return folder

    return copy, ended


def test_a_throwaway_copy_ends_after_two_days_unless_it_is_kept(tmp_path, monkeypatch):
    copy, ended = _copies(tmp_path, monkeypatch)
    copy("younger", 1.99)
    copy("older", 2.01)
    copy("kept", 9, kept=True)
    trial_copy.sweep()
    assert ended == ["older"]


@pytest.mark.parametrize(
    "said",
    [
        {"opened": "ESTAB 0 0 127.0.0.1:18604 127.0.0.1:5000"},
        {"asked": (0, '"GET /chats HTTP/1.1" 200')},
        {"asked": (2, "")},  # the journal could not be read
        {"database": b"not a database" * 100},
    ],
)
def test_a_throwaway_copy_in_use_or_that_cannot_be_asked_stays(tmp_path, monkeypatch, said):
    copy, ended = _copies(tmp_path, monkeypatch, **said)
    copy("older", 3)
    trial_copy.sweep()
    assert ended == []


def test_a_throwaway_copy_with_an_agent_at_work_stays(tmp_path, monkeypatch):
    copy, ended = _copies(tmp_path, monkeypatch)
    copy("older", 3)
    monkeypatch.setattr(trial_copy.staging, "agents_at_work", lambda db, runtime: "1 at work")
    trial_copy.sweep()
    assert ended == []


def _systemd(monkeypatch, running, *, stuck=False):
    """As the real one: a list with a name it does not have stops nothing at all."""

    def run(argv, **_kwargs):
        names = [name for name in argv[3:] if not name.startswith("-")]
        known = all(name in running or "*" in name for name in names)
        if argv[2] == "stop" and known and not stuck:
            running.difference_update(names)
        return subprocess.CompletedProcess(argv, 0 if known else 5, "", "")

    monkeypatch.setattr(trial_copy.subprocess, "run", run)


@pytest.mark.parametrize("model", [set(), {"agentdeck-trial-broken-model"}])
def test_every_program_of_a_copy_ends_before_its_files_go(tmp_path, monkeypatch, model):
    """Also of a copy without the stand-in model, or that failed before its settings."""
    monkeypatch.setattr(trial_copy, "TRIALS", tmp_path)
    running = {"agentdeck-trial-broken", *model}
    _systemd(monkeypatch, running)
    (tmp_path / "broken/run").mkdir(parents=True)
    trial_copy.stop("broken")
    assert running == set()
    assert not (tmp_path / "broken").exists()


def test_a_copy_that_would_not_stop_keeps_its_files(tmp_path, monkeypatch):
    monkeypatch.setattr(trial_copy, "TRIALS", tmp_path)
    _systemd(monkeypatch, {"agentdeck-trial-broken"}, stuck=True)
    (tmp_path / "broken/run").mkdir(parents=True)
    with pytest.raises(SystemExit, match="still runs"):
        trial_copy.stop("broken")
    assert (tmp_path / "broken/run").is_dir()


def test_the_stand_in_model_asks_when_told_and_then_answers_with_what_it_heard():
    assert len(trial_model.asks(["ask pick"], codex=False)) == 2
    assert trial_model.asks(["ask password"], codex=True)[0]["isSecret"]
    assert trial_model.asks(["ask password"], codex=False) == []
    result = {"type": "tool_result", "content": "Red"}
    claude = [
        {"role": "user", "content": "ask pick"},
        {"role": "assistant", "content": []},
        {"role": "user", "content": [result]},
    ]
    assert trial_model.last_words({"messages": claude}) == ["(answer) Red"]
    codex = [
        {"role": "user", "content": "ask password"},
        {"type": "function_call", "name": "request_user_input"},
        {"type": "function_call_output", "output": "a ticket"},
    ]
    said = trial_model.last_words({"input": codex})
    assert said == ["(answer) a ticket"] and not trial_model.asks(said, codex=True)
