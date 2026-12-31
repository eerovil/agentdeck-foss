"""What the new core's runner may load, and which files restart it (#6692, #6685)."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

from agentdeck.agent_guide.publish import publish
from agentdeck.core import records
from agentdeck.core.door import Door
from agentdeck.core.ownership import AgentsLock, NotMoved, ready
from agentdeck.providers import PROVIDER_IDS, PROVIDERS
from agentdeck.providers.claude_code.held import HolderStore, kill_holder
from agentdeck.saving import Statement, Step

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "runtime_paths.py"

# Every file here restarts the runner when it changes, so each one is a decision. A new name
# means that an import grew: take the import away, or add the name with its reason in the
# pull request. No guide for agents and nothing of the web may ever be here.
REVIEWED = """
__init__ chat_cwd chat_scopes chat_use chats classifier_grants claude_env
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
    door.send("m1", chat="c1", sender="me", text="hello")
    running = start()
    try:
        end = time.monotonic() + 20
        while door.fates({"m1": time.time()})["m1"].state != records.READ:
            assert time.monotonic() < end and running.poll() is None
            time.sleep(0.01)
        with AgentsLock(door.database).path.open() as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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


def test_a12_only_one_runner_has_the_agents_at_a_time(tmp_path):
    first, second = AgentsLock(tmp_path / "deck.db"), AgentsLock(tmp_path / "deck.db")
    first.take()
    waiting = threading.Thread(target=second.take)
    waiting.start()
    waiting.join(0.1)
    assert waiting.is_alive()
    first.release()
    waiting.join(10)
    assert not waiting.is_alive()
    second.release()


def _old_deck(database: Path, *rows: str) -> bytes:
    """A deck as an earlier version left it: the core's tables, and those of the old one."""
    Door(database).saver.close()
    conn = sqlite3.connect(database)
    conn.execute("CREATE TABLE chat_legs (session_key TEXT)")
    for row in rows:
        conn.execute(row)
    conn.commit()
    conn.close()
    return database.read_bytes()


OLD_CHAT = "INSERT INTO chat_legs VALUES ('claude_code:test:s1')"


@pytest.mark.parametrize("choice", [None, "old"])
def test_r3_a_deck_that_was_not_moved_is_refused_and_left_as_it_was(tmp_path, choice):
    database = tmp_path / "deck.db"
    chosen = [f"INSERT INTO core_mode VALUES (0, '{choice}')"] if choice else []
    before = _old_deck(database, OLD_CHAT, *chosen)
    with pytest.raises(NotMoved, match="agentdeck-init"):
        ready(database)
    assert database.read_bytes() == before


def test_r3_every_program_of_the_deck_refuses_it_before_it_does_anything(tmp_path):
    """Each with the words that say what to do, and with an error for its service."""
    database = tmp_path / "deck.db"
    before = _old_deck(database, OLD_CHAT)
    (tmp_path / "config.toml").write_text(CONFIG.format(folder=tmp_path))
    env = os.environ | {
        "HOME": str(tmp_path),
        "AGENTDECK_CONFIG": str(tmp_path / "config.toml"),
        "AGENTDECK_CODEX_SOCKET": str(tmp_path / "runtime.sock"),
        "PYTHONPATH": str(REPO / "src"),
    }
    env.pop("AGENTDECK_SENTRY_DSN", None)
    fds = ["--listener-fd=0", "--ready-fd=1", "--command-fd=0", "--acknowledgement-fd=1"]
    programs = [
        ["agentdeck.core.runner"],
        ["agentdeck", "codex-runtime"],
        ["agentdeck", "services"],
        ["agentdeck", "core", "show"],
        ["agentdeck.web_worker", *fds],
        ["agentdeck.background", f"--socket={tmp_path / 'back.sock'}"],
    ]
    pipe = subprocess.PIPE
    running = [
        subprocess.Popen(
            [sys.executable, "-m", *words], env=env, stdin=pipe, stdout=pipe, stderr=pipe, text=True
        )
        for words in programs
    ]
    for words, program in zip(programs, running, strict=True):
        _, errors = program.communicate(timeout=60)
        assert program.returncode == 1 and "still has its chats in the old core" in errors, words
    assert database.read_bytes() == before


@pytest.mark.parametrize("kind", ["no database", "no chats", "moved"])
def test_r2_a_new_deck_and_a_moved_one_start_and_an_earlier_version_can_have_them_back(
    tmp_path, kind
):
    """R7: the version before this one runs the chats only of a deck whose choice says ``new``."""
    database = tmp_path / "deck.db"
    if kind == "no chats":
        _old_deck(database)
    elif kind == "moved":
        _old_deck(database, OLD_CHAT, "INSERT INTO core_mode VALUES (0, 'new')")
    ready(database)
    ready(database)
    conn = sqlite3.connect(database)
    assert conn.execute("SELECT mode FROM core_mode").fetchall() == [("new",)]
    conn.close()
