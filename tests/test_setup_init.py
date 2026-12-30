"""``agentdeck-init`` writes files the deck's own readers accept (#3623)."""

from __future__ import annotations

import io
import json
import urllib.request
from pathlib import Path

import pytest

from agentdeck import setup_init
from agentdeck.config import load_config
from agentdeck.core.ownership import AgentsLock, saved_mode
from agentdeck.db import Db
from agentdeck.poller_engine import config as poller_config
from agentdeck.poller_engine import github_authority

ROOT = Path(__file__).resolve().parent.parent
KEY = (ROOT / "tests" / "fixtures" / "rsa_2048_test_key.pem").read_text()


def test_the_written_files_pass_the_deck_and_poller_readers(tmp_path, monkeypatch):
    """The config, the accounts file and the poller project are read by the real parsers."""
    (tmp_path / ".claude").mkdir()
    accounts = setup_init.detected_accounts(tmp_path)
    assert accounts == [("claude_code", "main", "~/.claude")]

    config_file = tmp_path / "config.toml"
    text = setup_init.config_text((ROOT / "config.example.toml").read_text(), accounts)
    assert "# One [[accounts]] block per" in text  # the comment naming it is kept whole
    config_file.write_text(text.replace("~/.claude", str(tmp_path / ".claude")))
    config = load_config(config_file)
    assert config.inject.enabled is True
    # A Work's agent is a deck Claude agent, in Claude Code's auto mode, written out (#3623).
    assert (config.claude_workers.enabled, config.claude_workers.permission_mode) == (True, "auto")
    assert "[claude_workers]\nenabled = true" in text and 'permission_mode = "auto"' in text
    assert [(a.provider, a.label) for a in config.accounts] == [("claude_code", "main")]
    # Codex as a service of its own goes on over an update (#6849); a Mac has no systemd.
    assert config.keyed_workers.persistent_backend is True
    with monkeypatch.context() as mac:
        mac.setattr("sys.platform", "darwin")
        assert "\n[keyed_workers]" not in setup_init.config_text(
            (ROOT / "config.example.toml").read_text(), accounts
        )

    # The Work Controller is on for the repository (#6064): a second one is added after it, a
    # rerun changes nothing, and one the person switched off is said, not overridden.
    monkeypatch.setenv("AGENTDECK_CONFIG", str(config_file))
    answers = setup_init.Answers("alice", "Alice", "agent-tasks")
    for answer, base in ((answers, "trunk"), (setup_init.Answers("a", "Alice", "two"), "main")):
        setup_init.step_controller(answer, tmp_path / answer.repo, base, "claude_code:main")
        written = config_file.read_text()
        setup_init.step_controller(answer, tmp_path / answer.repo, "other", "claude_code:main")
        assert config_file.read_text() == written
    controller = load_config(config_file).work_controller
    assert (controller.enabled, controller.dispatch) == (True, True)
    assert [(r.repository, r.base) for r in controller.repositories] == [
        ("Alice/agent-tasks", "trunk"),
        ("Alice/two", "main"),
    ]
    first = controller.repositories[0]
    assert (first.checkout, first.account) == (str(tmp_path / "agent-tasks"), "claude_code:main")
    # A review and the person's press, and never a merge without them.
    assert (first.review_only, first.merge_press, first.merge_method) == (True, True, "squash")
    config_file.write_text(written.replace("dispatch = true", "dispatch = false"))
    with pytest.raises(setup_init.SetupError, match="dispatch = true"):
        setup_init.step_controller(answers, checkout=tmp_path, base="main", account="x")

    authority = github_authority.parse_accounts(
        setup_init.authority_text("Alice", 123, "agentdeck-alice", 456)
    )
    assert authority.owners == {"alice": "app:alice"}
    assert authority.app.installations == {"alice": 456}

    checkout = tmp_path / "agent-tasks"
    checkout.mkdir()
    manifest = tmp_path / "poller.toml"
    manifest.write_text(setup_init.manifest_text("Alice", "agent-tasks"))
    overlay = tmp_path / "overlay.toml"
    overlay.write_text(
        setup_init.overlay_text(tmp_path, "agent-tasks", str(checkout), "claude_code:main")
    )
    inspected = poller_config.inspect(manifest, overlay)
    assert inspected.ok, inspected.report.render()
    # Works start from either label, like this deck's own projects (#3753).
    assert inspected.manifest.board.accepted_ownership_labels == ("agent", "claude")
    # An earlier setup's file is upgraded on a re-run; a hand-edited one is left alone.
    old = setup_init.manifest_text("Alice", "agent-tasks").replace(
        'ownership_label = ["agent", "claude"]', 'ownership_label = "agent"'
    )
    assert setup_init.upgrade_manifest(old) == setup_init.manifest_text("Alice", "agent-tasks")
    edited = old.replace('"agent"\n', '"todo"\n')
    assert setup_init.upgrade_manifest(edited) == edited


def test_the_app_comes_back_from_the_code_github_sends(monkeypatch):
    """The callback's code is checked against this run's state and traded for the App,
    whose installation on the owner is then found with the App's own JWT."""
    page = setup_init.creation_page(
        setup_init.app_creation_url("acmecorp", True, "s1"),
        setup_init.app_manifest("alice", "https://github.com/alice/agent-tasks", "http://x/cb"),
    )
    assert 'action="https://github.com/organizations/acmecorp/settings/apps/new?state=s1"' in page
    assert "&quot;issues&quot;: &quot;write&quot;" in page
    # App names are unique on GitHub: each setup's gets its own tail, within GitHub's 34.
    names = {setup_init.app_manifest("a" * 40, "u", "r")["name"] for _ in range(3)}
    assert len(names) == 3 and all(len(n) <= 34 and n.startswith("AgentDeck aaa") for n in names)

    monkeypatch.setattr(setup_init.socket, "gethostname", lambda: "devbox")
    monkeypatch.setattr(setup_init.getpass, "getuser", lambda: "alice")
    prompt = setup_init.app_prompt(41234, 15)
    # Each link and command on a line of its own, so an agent can pass it on as a link.
    assert prompt.splitlines()[1:3] == [
        "OPEN: http://127.0.0.1:41234/",
        # A browser on another machine reaches the page, and GitHub's return to it, by a tunnel.
        "TUNNEL: ssh -L 41234:127.0.0.1:41234 alice@devbox",
    ]

    assert setup_init.code_from("/callback?code=abc123def&state=s1", "s1") == "abc123def"
    with pytest.raises(setup_init.SetupError):
        setup_init.code_from("http://127.0.0.1:9/callback?code=abc123def&state=other", "s1")

    seen: list[urllib.request.Request] = []

    class Answer(io.BytesIO):
        def __init__(self, status, body):
            super().__init__(json.dumps(body).encode())
            self.status = status

    def opener(request, timeout):
        seen.append(request)
        if request.full_url.endswith("/conversions"):
            return Answer(201, {"id": 7, "slug": "agentdeck-alice", "pem": KEY})
        return Answer(200, [{"id": 99, "account": {"login": "Alice"}}])

    app = setup_init.convert_manifest("abc123def", opener=opener)
    assert setup_init.find_installation(app["id"], app["pem"], "alice", opener=opener) == 99
    assert seen[1].get_header("Authorization").startswith("Bearer ey")


def test_a_run_stops_at_a_persons_step_with_what_to_ask_and_what_to_run(monkeypatch, capsys):
    """An agent runs it: no prompt, and a step only a person can do ends the run with exit 3,
    one PERSON line to relay and the THEN command to run once the person has done it."""
    monkeypatch.setattr(setup_init, "step_machine", lambda: None)
    monkeypatch.setattr(setup_init, "step_config", lambda home, then: "codex:codex")
    monkeypatch.setattr(setup_init, "step_repository", lambda answers: False)

    def app(answers, *, repository_ready):
        assert (answers.full, repository_ready) == ("alice/agent-tasks", False)
        raise setup_init.NeedsPerson(
            "Ask the person to install it", answers.command(), ("https://github.com/apps/x",)
        )

    monkeypatch.setattr(setup_init, "step_app", app)
    assert setup_init.run(["--login", "alice"]) == setup_init.NEEDS_PERSON
    out = capsys.readouterr().out.splitlines()
    assert out[-3:-1] == ["PERSON: Ask the person to install it", "OPEN: https://github.com/apps/x"]
    assert out[-1] == (
        "THEN: ~/agentdeck/.venv/bin/agentdeck-init --login alice --repo alice/agent-tasks"
    )


def test_on_macos_the_services_are_launchd_agents(tmp_path, monkeypatch):
    """macOS has no systemd: the web supervisor, the runtime, the runner (#6849) and the Work
    services (#4454) become launchd agents with the PATH Homebrew's tools need, loaded
    fresh on a rerun; the repair adds only a job launchd is not running."""
    import plistlib
    import subprocess

    from agentdeck import launchd

    repo = Path("/opt/agentdeck")
    jobs = launchd.deck_jobs(repo, tmp_path)
    calls: list[list[str]] = []
    # What launchd did on a real Mac (#6849): the old runner still ends after its bootout, and
    # until then its label cannot be loaded.
    ending = {"runner": 2}
    monkeypatch.setattr(launchd.time, "sleep", lambda _s: None)

    def run(command):
        calls.append(command)
        name = command[-1].removesuffix(".plist").rpartition(".")[2]
        if command[1] == "print":
            ending[name] = ending.get(name, 0) - 1
            return subprocess.CompletedProcess(command, 0 if ending[name] >= 0 else 113, "", "")
        failed = command[1] == "bootstrap" and (name == "services" or ending[name] >= 0)
        return subprocess.CompletedProcess(command, 5 if failed else 0, "", "Input/output error")

    failures = launchd.install(jobs, tmp_path, run=run)

    agents = tmp_path / "Library" / "LaunchAgents"
    web = plistlib.loads((agents / "com.agentdeck.web.plist").read_bytes())
    assert web["ProgramArguments"] == [
        "/opt/agentdeck/.venv/bin/python",
        "-m",
        "agentdeck.web_supervisor",
    ]
    assert web["KeepAlive"] is True
    assert "/opt/homebrew/bin" in web["EnvironmentVariables"]["PATH"].split(":")
    services = plistlib.loads((agents / "com.agentdeck.services.plist").read_bytes())
    assert services["ProgramArguments"] == ["/opt/agentdeck/.venv/bin/agentdeck", "services"]
    assert services["KeepAlive"] is True
    assert services["ExitTimeOut"] == 90
    assert services["EnvironmentVariables"]["GIT_TERMINAL_PROMPT"] == "0"
    assert services["StandardOutPath"] == str(tmp_path / "Library/Logs/agentdeck/services.log")
    assert "XDG_RUNTIME_DIR" not in services["EnvironmentVariables"]  # the web's socket path
    assert [c[1] for c in calls] == ["bootout"] * 4 + ["print"] * 6 + ["bootstrap"] * 4
    assert len(failures) == 1 and "agentdeck.services" in failures[0]
    runner = plistlib.loads((agents / "com.agentdeck.runner.plist").read_bytes())
    assert runner["ProgramArguments"][1:] == ["-m", "agentdeck.core.runner"]
    # On the old core it ends well, and launchd must not start it for ever.
    assert runner["KeepAlive"] == {"SuccessfulExit": False} and runner["RunAtLoad"] is True

    # A Mac set up before the services job: only that one is installed, nothing is unloaded.
    (agents / "com.agentdeck.services.plist").unlink()
    calls.clear()

    def running(command):
        calls.append(command)
        missing = command[1] == "print" and command[-1].endswith("com.agentdeck.services")
        return subprocess.CompletedProcess(command, 113 if missing else 0, "", "")

    installed, failures = launchd.install_missing(
        launchd.deck_jobs(repo, tmp_path), tmp_path, run=running
    )
    assert installed == ["com.agentdeck.services"] and failures == []
    assert [c[1] for c in calls] == ["print"] * 4 + ["bootout", "print", "bootstrap"]
    assert calls[-3][-1].endswith("/com.agentdeck.services")
    assert (agents / "com.agentdeck.services.plist").exists()
    # An unknown answer is not "missing": nothing is unloaded, the failure is said.
    calls.clear()
    installed, failures = launchd.install_missing(
        launchd.deck_jobs(repo, tmp_path),
        tmp_path,
        run=lambda c: calls.append(c) or subprocess.CompletedProcess(c, 5, "", "I/O error"),
    )
    assert installed == [] and len(failures) == 4 and {c[1] for c in calls} == {"print"}
    # The command itself refuses off a Mac, naming the systemd unit instead.
    monkeypatch.setattr("sys.platform", "linux")
    assert launchd.main([]) == 2


def test_an_app_that_reaches_too_far_is_sent_back_to_the_person():
    """The App never asks for `workflows` (an agent could run CI code with the repository's
    secrets), and an App or installation that reaches further is a person's step to fix."""
    import io as _io

    assert "workflows" not in setup_init.APP_PERMISSIONS

    def opener_for(permissions, selection):
        class Answer(_io.BytesIO):
            def __init__(self, body):
                super().__init__(json.dumps(body).encode())
                self.status = 200

        def opener(request, timeout):
            if request.full_url.endswith("/app"):
                return Answer(
                    {
                        "slug": "deck",
                        "owner": {"login": "acmecorp", "type": "Organization"},
                        "permissions": permissions,
                    }
                )
            return Answer(
                {
                    "repository_selection": selection,
                    "html_url": "https://github.com/organizations/acmecorp/settings/installations/9",
                }
            )

        return opener

    fine = setup_init.least_privilege_problems(
        7, KEY, 9, opener=opener_for({"contents": "write"}, "selected")
    )
    assert fine == []
    both = setup_init.least_privilege_problems(
        7, KEY, 9, opener=opener_for({"workflows": "write"}, "all")
    )
    assert both[0][1].endswith("organizations/acmecorp/settings/apps/deck/permissions")
    assert "Only select repositories" in both[1][0] and both[1][1].endswith("/installations/9")


def test_on_macos_the_deck_asks_claude_for_the_persons_own_login(tmp_path, monkeypatch):
    """agentdeck-foss#1: on macOS, CLAUDE_CONFIG_DIR=~/.claude reads another Keychain item, so
    the deck leaves it unset there; setup asks `claude auth status` exactly as an agent would,
    and stops at a person's step when that reads as logged out."""
    import sys

    from agentdeck import claude_env

    env = {"CLAUDE_CONFIG_DIR": "/elsewhere"}
    monkeypatch.setattr(sys, "platform", "linux")
    claude_env.point_at(env, Path.home() / ".claude")
    assert env["CLAUDE_CONFIG_DIR"] == str(Path.home() / ".claude")  # Linux: unchanged
    monkeypatch.setattr(sys, "platform", "darwin")
    claude_env.point_at(env, "~/.claude")
    assert "CLAUDE_CONFIG_DIR" not in env  # macOS default: the person's own login
    claude_env.point_at(env, tmp_path / "alt")
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "alt")  # another account keeps its folder

    seen = tmp_path / "seen"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(
        f'#!/bin/sh\necho "${{CLAUDE_CONFIG_DIR:-unset}}" > {seen}\n'
        "echo '{\"loggedIn\": false}'\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:/usr/bin:/bin")
    with pytest.raises(setup_init.NeedsPerson) as stop:
        setup_init.logged_in_accounts([("claude_code", "main", "~/.claude")], "THEN")
    assert seen.read_text().strip() == "unset"
    assert "`claude auth login`" in stop.value.ask
    # The deck's own login panel asks with the same environment its agents get.
    from agentdeck.providers.claude_code import auth, credentials

    assert "CLAUDE_CONFIG_DIR" not in auth._account_env(Path.home() / ".claude")
    # The usage bars read the login from the Keychain where macOS keeps it, for ~/.claude only.
    token = json.dumps({"claudeAiOauth": {"accessToken": "tok"}})
    asked: list[str] = []

    def keychain(service):
        asked.append(service)
        return token

    assert credentials.read_access_token(tmp_path / "home" / ".claude", keychain=keychain) is None
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    assert credentials.read_access_token(tmp_path / "home" / ".claude", keychain=keychain) == "tok"
    assert asked == ["Claude Code-credentials"]


def _tool(folder: Path, name: str, script: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(f"#!/bin/sh\n{script}\n")
    (folder / name).chmod(0o755)


def test_only_a_logged_in_account_runs_the_works(tmp_path, monkeypatch, capsys):
    """#6064: a leftover ~/.claude beat a logged-in Codex, and a logged-out Codex passed. Each
    CLI is asked, only those logged in are written, and with none the person is asked."""
    tools = tmp_path / "bin"
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("AGENTDECK_CONFIG", str(tmp_path / "config.toml"))
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".codex").mkdir()
    _tool(tools, "claude", "echo '{\"loggedIn\": false}'")
    _tool(tools, "codex", "echo 'Not logged in' >&2; exit 1")
    with pytest.raises(setup_init.NeedsPerson) as stop:
        setup_init.step_config(tmp_path, "THEN")
    assert "claude auth login` or `" in stop.value.ask and "codex login`" in stop.value.ask
    assert not (tmp_path / "config.toml").exists()

    _tool(tools, "codex", "echo 'Logged in using ChatGPT'")
    assert setup_init.step_config(tmp_path, "THEN") == "codex:codex"
    config = load_config(tmp_path / "config.toml")
    assert [(a.provider, a.label) for a in config.accounts] == [("codex", "codex")]
    # A rerun reads the file back, and still asks.
    assert setup_init.step_config(tmp_path, "THEN") == "codex:codex"
    # An older setup wrote the logged-out Claude too, and reviews would go to it.
    text = (tmp_path / "config.toml").read_text()
    leftover = f'[[accounts]]\nprovider = "claude_code"\nlabel = "main"\nconfig_dir = "{tmp_path}'
    (tmp_path / "config.toml").write_text(f'{text}\n{leftover}/.claude"\n')
    with pytest.raises(setup_init.NeedsPerson) as stop:
        setup_init.step_config(tmp_path, "THEN")
    assert "claude_code:main" in stop.value.ask and "codex:codex" not in stop.value.ask
    (tmp_path / "config.toml").write_text(text)
    # A CLI that cannot answer is a failure to fix, not a login to ask for.
    _tool(tools, "codex", "echo 'bad config' >&2; exit 1")
    with pytest.raises(setup_init.SetupError, match="bad config"):
        setup_init.step_config(tmp_path, "THEN")


def test_the_machine_is_checked_first_and_lingering_is_a_persons_step(tmp_path, monkeypatch):
    """#6064: a missing ``gh`` stopped the run only after the App was made, and a host that
    refuses lingering failed a setup that already ran."""
    monkeypatch.setattr("sys.platform", "linux")
    tools = tmp_path / "bin"
    _tool(tools, "git", "")
    _tool(tools, "systemctl", "exit 0")
    monkeypatch.setenv("PATH", str(tools))
    with pytest.raises(setup_init.SetupError, match="install gh first"):
        setup_init.step_machine()
    _tool(tools, "gh", "")
    setup_init.step_machine()
    _tool(tools, "systemctl", "exit 1")
    with pytest.raises(setup_init.SetupError, match="own login session"):
        setup_init.step_machine()

    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    _tool(tools, "loginctl", '[ "$1" = show-user ] && echo no || exit 1')
    with pytest.raises(setup_init.NeedsPerson, match="sudo loginctl enable-linger"):
        setup_init.step_linger("THEN")
    _tool(tools, "loginctl", '[ "$1" = show-user ] && echo yes || exit 1')
    setup_init.step_linger("THEN")


def test_the_services_find_tools_kept_outside_the_system_folders(tmp_path, monkeypatch):
    """#6064: a CLI installed with nvm or npm passed setup and was missing for the deck. The
    deck's own gh shim is never put there but the real gh behind it is, the folders systemd
    gave stay, and a rerun without such tools takes the file away."""
    from agentdeck import launchd

    npm, shim = tmp_path / "node 100%" / "bin", tmp_path / "gh-shim"
    _tool(npm, "claude", "")
    _tool(shim, "gh", "")
    real_gh, system = tmp_path / "gh-real", tmp_path / "system"
    _tool(real_gh, "gh", "")
    _tool(system, "systemctl", "echo LANG=C; echo \"PATH=\\$'/usr/bin:/opt/my own/bin'\"")
    monkeypatch.setenv("PATH", f"{system}:{shim}:{npm}:{real_gh}")
    setup_init.write_path_dropins(tmp_path, tmp_path)
    dropins = sorted(tmp_path.glob("*.service.d/agentdeck-init-path.conf"))
    assert [d.parent.name for d in dropins] == [
        "agentdeck-codex.service.d",
        "agentdeck-runner.service.d",
        "agentdeck-services.service.d",
        "agentdeck.service.d",
    ]
    text = dropins[0].read_text()
    folders = f"{tmp_path}/node 100%%/bin:{real_gh}:/usr/local/bin:/usr/bin:/bin:/opt/my own/bin"
    assert f'{folders}"' in text and "gh-shim" not in text
    assert str(npm) in launchd.environment(tmp_path)["PATH"].split(":")
    monkeypatch.setenv("PATH", f"{system}:/usr/bin")
    setup_init.write_path_dropins(tmp_path, tmp_path)
    assert not list(tmp_path.glob("*.service.d/agentdeck-init-path.conf"))


def test_only_the_review_skill_is_installed(tmp_path, monkeypatch):
    """#6064: reviews run the rate-my-pr skill, which setup never installed. Each configured
    account gets it, with no other bundled skill and no lessons."""
    claude, codex = tmp_path / "claude", tmp_path / "codex"
    claude.mkdir()
    codex.mkdir()
    config = tmp_path / "config.toml"
    accounts = [("claude_code", "main", str(claude)), ("codex", "codex", str(codex))]
    config.write_text(setup_init.config_text((ROOT / "config.example.toml").read_text(), accounts))
    monkeypatch.setenv("AGENTDECK_CONFIG", str(config))
    monkeypatch.setenv("HOME", str(tmp_path))
    setup_init.step_review_skill()
    for home in (claude, codex):
        assert [p.name for p in home.iterdir()] == ["skills"]
        assert [p.name for p in (home / "skills").iterdir()] == ["rate-my-pr"]
        assert (home / "skills" / "rate-my-pr" / "SKILL.md").is_file()


def test_a_mac_process_raises_its_open_file_limit(monkeypatch):
    """agentdeck-foss#2: launchd's 256 is passed within hours. Never above the hard limit,
    never lowered, and Linux is left alone."""
    import resource

    from agentdeck.local_bin import raise_open_file_limit

    unlimited = resource.RLIM_INFINITY
    limits, seen = [(256, unlimited), (256, 1024), (9000, unlimited)], []
    monkeypatch.setattr(resource, "getrlimit", lambda which: limits.pop(0))
    monkeypatch.setattr(resource, "setrlimit", lambda which, value: seen.append(value))
    monkeypatch.setattr("sys.platform", "linux")
    raise_open_file_limit()
    assert seen == [] and len(limits) == 3
    monkeypatch.setattr("sys.platform", "darwin")
    for _ in range(3):
        raise_open_file_limit()
    assert seen == [(8192, unlimited), (1024, 1024)]


def test_a_project_is_turned_on_without_a_timer_and_a_rerun_ends_an_old_one(tmp_path, monkeypatch):
    """P15: a fresh install and a rerun over one from before #6096 end the same way."""
    import subprocess
    from types import SimpleNamespace

    root, projects = tmp_path / "poller", tmp_path / "projects"
    monkeypatch.setattr(setup_init, "PROJECTS", projects)
    monkeypatch.setattr(setup_init.poller_host, "DEFAULT_ROOT", str(root))
    stopped, asked = [], []
    monkeypatch.setattr(setup_init.poller_host, "stop_old_timer", stopped.append)
    code = 78

    def run(argv, **_):
        asked.append(argv[2])
        return subprocess.CompletedProcess(argv, code, "", "no such checkout")

    monkeypatch.setattr(setup_init.subprocess, "run", run)
    answers = SimpleNamespace(owner="alice", repo="Agent-Tasks", full="alice/Agent-Tasks")
    instance = root / "instances" / "agent-tasks"

    with pytest.raises(setup_init.SetupError, match="no such checkout"):
        setup_init.step_project(answers, tmp_path / "clone", "claude_code:main")
    assert not (instance / "poller.toml").exists() and stopped == []

    code = 0
    for _run in range(2):
        setup_init.step_project(answers, tmp_path / "clone", "claude_code:main")
    assert asked == ["set-up"] * 3
    assert (instance / "poller.toml").readlink() == projects / "agent-tasks" / "poller.toml"
    assert poller_config.inspect(instance / "poller.toml", instance / "overlay.toml").ok
    assert stopped == ["agent-tasks"] * 2


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A machine with its own home and database, whose service manager only notes its orders."""
    import subprocess
    from types import SimpleNamespace

    database, units = tmp_path / "deck.db", tmp_path / "units"
    config = tmp_path / "config.toml"
    config.write_text(f'[history]\ndb_path = "{database}"\n')
    monkeypatch.setenv("AGENTDECK_CONFIG", str(config))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("AGENTDECK_SESSION_TOKEN", "AGENTDECK_SESSION_KEY", "AGENTDECK_GH_CONSUMER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(setup_init.poller_host, "DEFAULT_UNIT_DIR", str(units))
    monkeypatch.setattr(setup_init, "step_linger", lambda then: None)
    orders: list[tuple[str, str]] = []

    def run(command, **_):
        if command[0] == "systemctl" and command[2] != "show-environment":
            orders.append((command[2], saved_mode(database)))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(setup_init.subprocess, "run", run)
    return SimpleNamespace(database=database, units=units, orders=orders, config=config)


NEW_DECK = [("daemon-reload", "old"), ("stop", "old"), ("try-restart", "new"), ("enable", "new")]


def test_setup_puts_a_new_deck_on_the_new_core_and_a_rerun_stops_nothing(host):
    """A1, A4, A7 (#6849): chosen while all is stopped; the runner gets the runtime's settings."""
    runtime = host.units / "agentdeck-codex.service.d"
    runtime.mkdir(parents=True)
    (runtime / "address.conf").write_text("[Service]")
    (runtime / "own.conf").write_text("[Service]")
    runner = host.units / "agentdeck-runner.service.d"
    runner.mkdir()
    (runner / "own.conf").write_text("the runner's own")
    for _ in range(2):
        setup_init.step_services("again")
    assert host.orders == [*NEW_DECK, *[(name, "new") for name, _ in NEW_DECK if name != "stop"]]
    assert (host.units / "agentdeck-runner.service").is_symlink()
    assert (runner / "address.conf").resolve() == runtime / "address.conf"
    assert (runner / "own.conf").read_text() == "the runner's own"
    assert not (runner / setup_init.PATH_DROPIN).is_symlink()


def test_setup_moves_an_old_deck_with_its_chats(host, capsys):
    """A3 (#6849): the chat and the message that was under way are the new core's."""
    import contextlib
    import sqlite3

    claude = host.config.parent / "claude"
    claude.mkdir()
    state = host.config.parent / "workers"
    state.mkdir()
    host.config.write_text(
        host.config.read_text()
        + f'[claude_workers]\nstate_dir = "{state}"\n[[accounts]]\nprovider = "claude_code"\n'
        f'label = "main"\nconfig_dir = "{claude}"\n'
    )
    worker = {"key": "w1", "cwd": "/x", "session_id": "s1", "session_token": "t", "role": "primary"}
    (state / "main.json").write_text(json.dumps({"workers": [worker]}))
    Db(host.database).close()
    with contextlib.closing(sqlite3.connect(host.database)) as conn, conn:
        conn.execute("INSERT INTO chats VALUES ('c1', '2026-12-30')")
        conn.execute("INSERT INTO chat_legs VALUES ('c1', 0, 'claude_code:main:s1', '2026-12-30')")
    setup_init.step_services("again")
    assert host.orders == NEW_DECK
    with contextlib.closing(sqlite3.connect(host.database)) as conn:
        assert conn.execute("SELECT id, worker_key FROM core_chats").fetchall() == [("c1", "w1")]


@pytest.mark.parametrize("why", ["a core runs", "unreadable", "a stop that fails"])
def test_a_deck_that_cannot_move_is_started_again_on_the_core_that_was(host, monkeypatch, why):
    """A5 (#6849)."""
    if why == "a core runs":
        lock = AgentsLock(host.database)
        lock.take(wait=False)
    elif why == "unreadable":
        monkeypatch.setattr("agentdeck.core.importing.gather", lambda config: 1 / 0)
    else:
        order = setup_init._systemctl

        def refused(*words):
            order(*words)
            if words[0] == "stop":
                raise setup_init.SetupError("no stop")

        monkeypatch.setattr(setup_init, "_systemctl", refused)
    with pytest.raises(setup_init.SetupError, match="not moved|no stop"):
        setup_init.step_services("again")
    assert host.orders == [(name, "old") for name, _ in NEW_DECK]


def test_setup_in_a_chat_of_the_deck_stops_nothing(host, monkeypatch):
    """A6 (#6849): it would stop the program it runs under. On the new core it may run there,
    but not on a Mac, where every run stops them all."""
    with monkeypatch.context() as chat:
        chat.setenv("AGENTDECK_GH_CONSUMER", "codex:main")
        with pytest.raises(setup_init.SetupError, match="outside the deck"):
            setup_init.step_services("again")
        assert host.orders == [] and not host.units.exists()
    setup_init.step_services("again")
    monkeypatch.setenv("AGENTDECK_SESSION_TOKEN", "x")
    setup_init.step_services("again")
    from agentdeck import launchd

    monkeypatch.setattr("sys.platform", "darwin")
    for name in ("stop", "install"):
        monkeypatch.setattr(launchd, name, lambda *_a, **_k: pytest.fail("a job was stopped"))
    with pytest.raises(setup_init.SetupError, match="outside the deck"):
        setup_init.step_services("again")


def test_a_mac_chooses_the_core_when_launchd_has_let_the_old_programs_go(host, monkeypatch):
    """A2 (#6849): ``bootout`` answers before the program has ended."""
    import subprocess

    from agentdeck import launchd

    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(launchd.time, "sleep", lambda _s: None)
    calls, alive = [], {"runtime": 2}

    def run(command):
        name = command[-1].removesuffix(".plist").rpartition(".")[2]
        calls.append((command[1], name, saved_mode(host.database)))
        if command[1] != "print":
            return subprocess.CompletedProcess(command, 0, "", "")
        alive[name] = alive.get(name, 0) - 1
        return subprocess.CompletedProcess(command, 0 if alive[name] >= 0 else 113, "", "")

    for name in ("stop", "install"):
        plain = getattr(launchd, name)
        monkeypatch.setattr(launchd, name, lambda *a, plain=plain, **_: plain(*a, run=run))
    setup_init.step_services("again")
    jobs = ["runtime", "runner", "services", "web"]
    assert calls[:4] == [("bootout", name, "old") for name in jobs]
    assert calls.count(("print", "runtime", "old")) == 3
    assert [c for c in calls if c[0] == "bootstrap"] == [("bootstrap", n, "new") for n in jobs]
