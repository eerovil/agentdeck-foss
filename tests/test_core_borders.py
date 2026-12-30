"""What the new core's runner may load, and which files restart it (#6692, #6685)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from agentdeck.agent_guide.publish import publish
from agentdeck.core import records
from agentdeck.core.door import Door
from agentdeck.core.ownership import AgentsLock, Taken, own_agents, without_agents
from agentdeck.providers import PROVIDER_IDS, PROVIDERS
from agentdeck.providers.claude_code.held import HolderStore, kill_holder
from agentdeck.saving import Statement, Step

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "runtime_paths.py"

# Every file here restarts the runner when it changes, so each one is a decision. A new name
# means that an import grew: take the import away, or add the name with its reason in the
# pull request. No guide for agents and nothing of the web may ever be here.
REVIEWED = """
__init__ approval_cache chat_cwd chat_scopes chat_use chats classifier_grants claude_env
command_artifacts config containers core/__init__ core/answering core/asking
core/codex_chats core/connect core/moves core/ownership core/reading core/records core/rules
core/runner core/starting core/waking deck_notices default_db error_reporting gh_shim/__init__
gh_shim/install github_accounts github_identity github_webhook_log guarded_commands
heavy_shim/__init__ heavy_shim/classify heavy_shim/claude heavy_shim/install heavy_shim/timeout
images job_scratch live_prototype local_bin mac_runner models note_text pid_watch
poller_engine/__init__ poller_engine/credentials poller_engine/github_authority poller_engine/paths
poller_engine/rate_limits poller_engine/workspace providers/__init__ providers/account_health
providers/base providers/claude_code/__init__ providers/claude_code/held
providers/claude_code/locked providers/claude_code/permission_rules providers/claude_code/registry
providers/claude_code/rules_in_log providers/claude_code/transcripts providers/claude_code/worker
providers/codex/__init__ providers/codex/appserver providers/codex/diagnostics
providers/codex/guide_context providers/codex/open_questions providers/codex/rules_in_log
providers/codex/service_socket providers/codex/transcripts providers/codex/web_only
providers/delivery providers/session_guide_markers providers/session_roles
providers/transcript_reader providers/usage public_origin restart_nudge rule_shelf rule_teller
rule_text runtime_socket saving session_secrets
sqlite_open standin voice/__init__ voice/chat voice/parts voice/timeline
voice_lines work worker_cuts worker_limits
""".split()


def _walker():
    spec = spec_from_file_location("runtime_paths", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _names(paths: list[str]) -> set[str]:
    at = "src/agentdeck/"
    return {path.removeprefix(at).removesuffix(".py") for path in paths if path.startswith(at)}


def test_a14_the_files_that_restart_the_runner_are_the_reviewed_ones():
    listed = subprocess.run(
        [sys.executable, SCRIPT, "--runner", REPO], capture_output=True, text=True, check=True
    ).stdout.split()
    assert _names(listed) == set(REVIEWED)
    assert not {name for name in REVIEWED if name.startswith("web") or "instructions" in name}
    assert "systemd/agentdeck-runner.service" in listed
    assert (REPO / "systemd/agentdeck-runner.service").is_file()


def test_a14_a_chats_record_can_be_read_without_the_runner():
    walker = _walker()
    records_only = _names(walker.runtime_paths(REPO, ("src/agentdeck/core/records.py",), ()))
    assert records_only == {"__init__", "core/records", "saving", "sqlite_open"}


def test_the_provider_ids_are_those_of_the_providers():
    assert PROVIDER_IDS == PROVIDERS.keys()


CONFIG = """
[history]
db_path = "{folder}/deck.db"
[claude_workers]
enabled = true
state_dir = "{folder}/state"
memory_max = ""
hold_across_restarts = false
[containers]
enabled = false
[[accounts]]
provider = "claude_code"
label = "test"
config_dir = "{folder}/claude"
[inject]
enabled = true
"""


@pytest.fixture
def program(tmp_path, monkeypatch):
    """The runner as the program that the service starts, with one resting chat."""
    door = Door(tmp_path / "deck.db")
    assert publish(tmp_path / "deck.rules"), "as the web program does when it starts"
    chat = tmp_path / "c1"
    chat.mkdir()
    (chat / "go").touch()
    worker = {"key": "w1", "cwd": str(chat), "session_id": "s1", "role": "primary"}
    (tmp_path / "state").mkdir()
    (tmp_path / "state/test.json").write_text(json.dumps({"workers": [worker]}))
    columns = "(id, account, worker_key, session, role)"
    values = ("c1", "claude_code:test", "w1", "s1", "primary")
    insert = Statement(f"INSERT INTO core_chats {columns} VALUES (?, ?, ?, ?, ?)", values, 1)
    door.saver.save(Step((insert,)))
    # Only the runner itself puts this folder on its PATH: a service's own has not got it (#3151).
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/claude").symlink_to(Path(__file__).with_name("fake_claude_cli.py"))
    (tmp_path / "config.toml").write_text(CONFIG.format(folder=tmp_path))
    env = os.environ | {
        "HOME": str(tmp_path),
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "AGENTDECK_CONFIG": str(tmp_path / "config.toml"),
        "PYTHONPATH": str(REPO / "src"),
    }
    env.pop("AGENTDECK_SENTRY_DSN", None)
    code = (
        "import sys, agentdeck.core.runner as runner; code = runner.main();"
        "print(*(m.__file__ for n, m in sys.modules.items() if n.startswith('agentdeck')"
        " and getattr(m, '__file__', None)), sep='\\n'); raise SystemExit(code)"
    )

    def start() -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, text=True
        )

    yield door, start
    for info in HolderStore(tmp_path / "state/test.holders.json").load().values():
        kill_holder(info)


def test_a14_a_real_runner_hands_over_a_message_with_only_those_files_loaded(program):
    door, start = program
    door.saver.save(records.choose_mode(records.NEW))
    door.send("m1", chat="c1", sender="me", text="hello")
    running = start()
    try:
        end = time.monotonic() + 20
        while door.fates({"m1": time.time()})["m1"].state != records.READ:
            assert time.monotonic() < end and running.poll() is None
            time.sleep(0.01)
        with pytest.raises(Taken):
            AgentsLock(door.database).take(wait=False)
        running.send_signal(signal.SIGTERM)
        output, _ = running.communicate(timeout=20)
    finally:
        running.kill()
    assert running.returncode == 0
    loaded = {path.partition("src/")[2] for path in output.split()}
    assert "agentdeck/providers/claude_code/worker.py" in loaded
    assert {name.removeprefix("agentdeck/").removesuffix(".py") for name in loaded} <= set(REVIEWED)


def test_with_sending_off_the_runner_joins_nobody_and_hands_over_nothing(program, tmp_path):
    """A test deck's copy of the live data may hold a chat whose turn was cut (#6843)."""
    door, start = program
    config = tmp_path / "config.toml"
    on, off = "[inject]\nenabled = true\n", "[inject]\nenabled = false\n"
    assert on in config.read_text()
    config.write_text(config.read_text().replace(on, off))
    door.saver.save(records.choose_mode(records.NEW))
    door.send("m1", chat="c1", sender="me", text="hello")
    running = start()
    try:
        end = time.monotonic() + 20
        while not (tmp_path / "deck.db.agents.lock").exists():
            assert time.monotonic() < end and running.poll() is None
            time.sleep(0.01)
        time.sleep(0.3)  # what it would need to begin
        running.send_signal(signal.SIGTERM)
        running.communicate(timeout=20)
    finally:
        running.kill()
    assert door.fates({"m1": time.time()})["m1"].state == records.WAITING
    assert not (tmp_path / "state/test.holders.json").exists()
    assert not door.saver.read("SELECT account FROM core_joined", ())


def test_a12_the_runner_ends_at_once_while_todays_core_is_chosen(program):
    door, start = program
    running = start()
    running.communicate(timeout=20)
    assert running.returncode == 0 and door.chat("c1").known == 0


def test_a12_only_the_chosen_core_gets_the_lock_and_only_one_at_a_time(tmp_path):
    database = tmp_path / "deck.db"
    lock = own_agents(database, records.OLD)
    assert lock is not None, "no database yet: today's core"
    door = Door(database)
    assert own_agents(database, records.NEW) is None, "and it does not wait for the lock"
    with pytest.raises(Taken):
        AgentsLock(database).take(wait=False)
    door.saver.save(records.choose_mode(records.NEW))
    assert own_agents(database, records.OLD) is None
    lock.release()
    new = own_agents(database, records.NEW)
    assert new is not None
    new.release()
    door.saver.save(
        Step((Statement("UPDATE core_mode SET mode = 'something else'", (), 1),), durable=True)
    )
    for core in (records.OLD, records.NEW):
        with pytest.raises(ValueError):
            own_agents(database, core)


def test_a12_todays_core_without_agents_knows_no_account(tmp_path):
    from agentdeck.config import AppConfig

    config = AppConfig.model_validate(
        {
            "accounts": [{"provider": "claude_code", "label": "a", "config_dir": str(tmp_path)}],
            "claude_workers": {"enabled": True},
            "containers": {"enabled": True},
        }
    )
    bare = without_agents(config)
    assert bare.restart_nudge.path != config.restart_nudge.path, "the runner wakes those chats"
    assert not bare.build_accounts() and not bare.claude_workers.enabled
    assert not bare.containers.enabled
    assert config.build_accounts() and config.claude_workers.enabled, "the original is untouched"
