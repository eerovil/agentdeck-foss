import base64
import itertools
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from agentdeck.models import Account
from agentdeck.providers.claude_code import registry
from agentdeck.providers.claude_code.provider import ClaudeCodeProvider
from agentdeck.state import AppState


def _si_token(session_id: str) -> str:
    """An ``sk-ant-si-<jwt>`` whose payload carries ``session_id``."""
    payload = base64.urlsafe_b64encode(json.dumps({"session_id": session_id}).encode())
    return b"sk-ant-si-hdr.".decode() + payload.rstrip(b"=").decode() + ".sig"


def _write_environ(make_proc, pid: int, **env: str) -> None:
    make_proc(pid, "19")  # creates /proc/<pid>/ (and its stat)
    blob = b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items())
    (make_proc.root / str(pid) / "environ").write_bytes(blob)


def test_read_registry_parses_and_skips_malformed(fake_config_dir):
    entries = registry.read_registry(fake_config_dir.path)
    assert len(entries) == 1  # the malformed bad.json is skipped
    e = entries[0]
    assert e.pid == 4242
    assert e.session_id == fake_config_dir.live_sid
    assert str(e.cwd) == "/tmp/proj"
    assert e.proc_start == "19"
    assert e.kind == "interactive"


def test_read_registry_missing_dir(tmp_path):
    assert registry.read_registry(tmp_path / "nope") == []


def test_is_alive_matching_starttime(fake_config_dir, make_proc):
    make_proc(4242, "19")
    (e,) = registry.read_registry(fake_config_dir.path)
    assert registry.is_alive(e, proc_root=make_proc.root) is True


def test_is_alive_dead_when_pid_absent(fake_config_dir, make_proc):
    # no proc entry created
    (e,) = registry.read_registry(fake_config_dir.path)
    assert registry.is_alive(e, proc_root=make_proc.root) is False


def test_is_alive_dead_on_pid_reuse(fake_config_dir, make_proc):
    make_proc(4242, "99999")  # pid exists but different starttime → reused
    (e,) = registry.read_registry(fake_config_dir.path)
    assert registry.is_alive(e, proc_root=make_proc.root) is False


def test_proc_starttime_none_when_missing(make_proc):
    assert registry.proc_starttime(12345, proc_root=make_proc.root) is None


def test_session_deep_link_from_token(make_proc):
    _write_environ(make_proc, 4242, CLAUDE_CODE_SESSION_ACCESS_TOKEN=_si_token("cse_abc123"))
    assert (
        registry.session_deep_link(4242, proc_root=make_proc.root)
        == "https://claude.ai/code/session_abc123"
    )


def test_session_deep_link_none_without_token(make_proc):
    _write_environ(make_proc, 4242, PATH="/usr/bin")
    assert registry.session_deep_link(4242, proc_root=make_proc.root) is None


def test_session_deep_link_none_on_garbled_token(make_proc):
    _write_environ(make_proc, 4242, CLAUDE_CODE_SESSION_ACCESS_TOKEN="sk-ant-si-notajwt")
    assert registry.session_deep_link(4242, proc_root=make_proc.root) is None


def test_session_deep_link_none_when_proc_missing(make_proc):
    assert registry.session_deep_link(9999, proc_root=make_proc.root) is None


_STAMPS = itertools.count(1_700_000_000)


def _stamp(*paths):
    """Give what was just changed a time of its own.

    These tests jump the clock past the wait for a file or folder to settle, but not the
    filesystem's: two changes within one of its ticks carry the same time (#6937).
    """
    for path in paths:
        stamp = next(_STAMPS)
        os.utime(path, (stamp, stamp))


def test_a_settled_file_is_read_once_until_it_moves(tmp_path, monkeypatch):
    """#4639: the liveness sweep re-read every process file the CLI ever left behind."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    reads: list[str] = []
    real = registry._read_entry
    monkeypatch.setattr(registry, "_read_entry", lambda p: (reads.append(p.name), real(p))[1])
    clock = [time.time()]
    monkeypatch.setattr(registry.time, "time", lambda: clock[0])

    def write(name, session_id):
        text = json.dumps({"pid": 7, "sessionId": session_id})
        (sessions / name).write_text(text)
        _stamp(sessions / name, sessions)

    def ids():
        reads.clear()
        return [entry.session_id for entry in registry.read_registry(tmp_path)]

    write("2.json", "bb")
    write("1.json", "aa")
    (sessions / "bad.json").write_text("{")
    # Just written: it may be written again within one clock tick, so it is not kept yet.
    assert ids() == ["aa", "bb"] and ids() == ["aa", "bb"]
    assert reads == ["1.json", "2.json", "bad.json"]

    clock[0] += 60
    ids()
    assert ids() == ["aa", "bb"] and reads == []
    # Rewritten in place, replaced by rename, deleted and recreated each read afresh.
    write("1.json", "cc")
    assert ids() == ["cc", "bb"] and "1.json" in reads
    write("new.tmp", "dd")
    os.replace(sessions / "new.tmp", sessions / "2.json")
    _stamp(sessions)
    assert ids() == ["cc", "dd"]
    (sessions / "bad.json").write_text('{"pid": 8, "sessionId": "ff"}')
    assert ids() == ["cc", "dd", "ff"]
    (sessions / "bad.json").unlink()
    (sessions / "1.json").unlink()
    _stamp(sessions)
    assert ids() == ["dd"]
    write("1.json", "ee")
    assert ids() == ["ee", "dd"]


def _look_counter(monkeypatch):
    looked: list[str] = []
    real = registry.os.stat
    monkeypatch.setattr(
        registry.os, "stat", lambda p, *a, **k: (looked.append(str(p)), real(p, *a, **k))[1]
    )
    return looked


def _process_file(sessions, pid, session_id, started="1"):
    path = sessions / f"{pid}.json"
    path.write_text(json.dumps({"pid": pid, "sessionId": session_id, "procStart": started}))
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path


@pytest.fixture(params=["each", "among"])
def folder(tmp_path, monkeypatch, make_proc, request):
    """Files of ended processes and one that runs (4242), read until nothing is new."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    clock = [time.time() + 60]
    monkeypatch.setattr(registry.time, "time", lambda: clock[0])
    make_proc(4242, starttime="1")
    monkeypatch.setattr(registry, "_FEW", 0)

    def alive():
        entries = registry.read_registry(tmp_path)
        if request.param == "among":
            running = registry.alive_among(entries, make_proc.root)
        else:
            running = [e for e in entries if registry.is_alive(e, make_proc.root)]
        return {e.session_id for e in running}

    return SimpleNamespace(root=tmp_path, sessions=sessions, clock=clock, alive=alive)


@pytest.mark.parametrize("ended", [3, 300])
def test_a_look_costs_the_same_however_many_processes_have_ended(folder, monkeypatch, ended):
    """#6889: 10,000 left-over files were looked at on each change, on the event loop."""
    for pid in range(100_000, 100_000 + ended):
        _process_file(folder.sessions, pid, f"s{pid}")
    _process_file(folder.sessions, 4242, "runs")
    for _ in range(3):
        assert folder.alive() == {"runs"}
    looked = _look_counter(monkeypatch)
    assert folder.alive() == {"runs"}
    assert len(registry.read_registry(folder.root)) == ended + 1  # what they said is kept
    assert looked == [str(folder.sessions), str(folder.sessions / "4242.json")] * 2
    looked.clear()
    assert len(registry.known_registry(folder.root)) == ended + 1 and looked == []


def test_a_first_look_reads_no_process_that_has_ended(tmp_path, monkeypatch, make_proc):
    """A start read ``/proc`` once per left-over file, 15,000 times (#6753)."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    make_proc(4242, starttime="1")
    for pid in (4242, *range(100_000, 100_050)):
        _process_file(sessions, pid, f"s{pid}")
    read = []
    real = registry.proc_starttime
    monkeypatch.setattr(
        registry, "proc_starttime", lambda pid, root: (read.append(pid), real(pid, root))[1]
    )
    running = registry.alive_among(registry.read_registry(tmp_path), make_proc.root)
    assert [e.session_id for e in running] == ["s4242"] and read == [4242]

    # Later looks have few left to ask about, and do not list every process for them.
    monkeypatch.setattr(registry.os, "listdir", lambda *_a: pytest.fail("listed /proc"))
    assert registry.alive_among([*running, registry.RegistryEntry(
        100_051, "gone", None, None, "1", None, None, None
    )], make_proc.root) == running


def test_a_new_process_with_an_ended_ones_number_is_seen(folder, make_proc):
    """The CLI writes over the ended one's file, first or only after its new key file."""
    file = _process_file(folder.sessions, 4300, "old", started="5")
    for _ in range(3):
        assert folder.alive() == set()
    make_proc(4300, starttime="9")
    (folder.sessions / "4300.abc.key").write_text("")
    _stamp(folder.sessions)
    assert folder.alive() == set() == folder.alive()  # not written over yet
    file.write_text(json.dumps({"pid": 4300, "sessionId": "new", "procStart": "9"}))
    assert folder.alive() == {"new"}


def test_an_ended_file_that_changed_unseen_is_found_by_the_look_at_all(folder, monkeypatch):
    file = _process_file(folder.sessions, 4300, "old")
    for _ in range(3):
        folder.alive()
    file.write_text(json.dumps({"pid": 4242, "sessionId": "late", "procStart": "1"}))
    assert folder.alive() == set()
    now = time.monotonic()
    monkeypatch.setattr(registry.time, "monotonic", lambda: now + registry._EVERY_FILE_S + 1)
    assert folder.alive() == {"late"}


def test_a_failed_read_of_a_process_does_not_end_it(folder, monkeypatch):
    _process_file(folder.sessions, 4242, "runs")
    with monkeypatch.context() as patch:
        patch.setattr(registry, "proc_starttime", lambda *a: None)
        assert folder.alive() == set()
    assert folder.alive() == {"runs"}


async def test_a_start_reads_the_files_off_the_main_loop(fake_config_dir, monkeypatch):
    """The start's own sweep was the first to ask, so it read every file on the loop (#6889)."""
    readers, swept = [], []
    read = registry._read_folder

    def noted(*args):
        readers.append(threading.current_thread())
        return read(*args)

    monkeypatch.setattr(registry, "_read_folder", noted)

    class Client:
        def __init__(self, on_change):
            self.on_change = on_change

        async def probe(self):
            self.on_change()
            swept.append(True)

        def supports(self, _):
            return False

        async def watch(self):
            pass

        async def stop(self):
            pass

    provider = ClaudeCodeProvider()
    monkeypatch.setattr(provider, "make_client", lambda account, on_change, **_: Client(on_change))
    account = Account("claude_code:main", "claude_code", "main", fake_config_dir.path)
    await provider.start_account(account, AppState())
    await provider.stop_account(account)
    assert swept and readers
    assert threading.main_thread() not in readers
