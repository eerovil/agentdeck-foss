"""A trial copy of the deck shares nothing it can write with the live one (#6604)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from agentdeck.config import AppConfig
from agentdeck.staging import config_paths

SCRIPT = Path(__file__).parents[1] / "scripts/trial_copy.py"
spec = importlib.util.spec_from_file_location("trial_copy", SCRIPT)
trial_copy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial_copy)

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
    assert f"--property=ReadWritePaths={tmp_path}" in fence
    assert f"--property=InaccessiblePaths=/run/user/{os.getuid()}" in fence


def test_it_does_not_start_when_the_live_folder_is_writable(tmp_path):
    serve = trial_copy.SERVE.replace(str(trial_copy.staging.DATA), str(tmp_path))
    ran = subprocess.run([sys.executable, "-c", serve], capture_output=True, text=True)
    assert ran.returncode == 1 and "not starting" in ran.stderr
