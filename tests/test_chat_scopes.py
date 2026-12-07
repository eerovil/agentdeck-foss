"""Stopping the programs a chat leaves in its process group (#4926)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentdeck import chat_scopes, containers, live_prototype
from agentdeck.chat_scopes import Claims, StopRequest
from agentdeck.containers import ChatFacts
from agentdeck.providers.claude_code.worker import ClaudeWorkerHost

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
UNIT = "agentdeck-worker-main-chat-abc-r0000aaaa-3.scope"
OWNER = containers.owner_id("tok-1")


def _proc_tree(root: Path, procs: dict[int, tuple[str, str, str | None]]) -> Path:
    """A fake ``/proc``: pid -> (start ticks, command, token)."""
    (root / "stat").parent.mkdir(parents=True, exist_ok=True)
    (root / "stat").write_text("cpu 0\nbtime 1700000000\n")
    for pid, (start, command, token) in procs.items():
        base = root / str(pid)
        base.mkdir(parents=True, exist_ok=True)
        fields = ["S"] + ["0"] * 18 + [start] + ["0"] * 5
        (base / "stat").write_text(f"{pid} (x) " + " ".join(fields))
        (base / "cmdline").write_bytes(command.replace(" ", "\0").encode())
        (base / "statm").write_text("100 10 0 0 0 0 0")
        env = b"PATH=/bin\0" + (f"{chat_scopes.TOKEN_ENV}={token}".encode() if token else b"")
        (base / "environ").write_bytes(env)
    return root


def _scope_dir(base: Path, unit: str, pids: list[int]) -> Path:
    path = base / "app.slice" / unit
    path.mkdir(parents=True, exist_ok=True)
    (path / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))
    return path


# --- who owns it -----------------------------------------------------------------------------


def test_the_spawn_entry_names_the_owner_and_the_environment_only_when_unanimous(tmp_path):
    """Design review gap 1: never the unit name. An entry wins; a scope with no entry (from
    before this shipped) is owned through one token every program carries, else nobody."""
    ledger = tmp_path / "ledger"
    chat_scopes.note(ledger, UNIT, account="claude_code:main", key="chat-abc", token="tok-1")
    entry = chat_scopes.read_entry(ledger, UNIT)
    assert entry["owner"] == OWNER and entry["key"] == "chat-abc"
    assert "tok-1" not in json.dumps(entry)  # only its hash is kept
    one = chat_scopes.Proc(1, "5", "python3 -m http.server", 0, "tok-2")
    plain = chat_scopes.Proc(2, "6", "sleep 1", 0, None)
    assert chat_scopes.owner_of(entry, [one]) == (OWNER, "entry")
    assert chat_scopes.owner_of(None, [one]) == (containers.owner_id("tok-2"), "environment")
    # Every program must carry it: one without (a cleared or hidden environment) is nobody's.
    assert chat_scopes.owner_of(None, [one, plain]) == ("", "")
    other = chat_scopes.Proc(3, "7", "x", 0, "tok-3")
    assert chat_scopes.owner_of(None, [one, other]) == ("", "")
    assert chat_scopes.owner_of(None, [plain]) == ("", "")
    # A tokenless spawn (a locked chat's record before its token): known, owned by nobody.
    chat_scopes.note(ledger, "u2.scope", account="a", key="k", token=None)
    assert chat_scopes.owner_of(chat_scopes.read_entry(ledger, "u2.scope"), [one]) == ("", "")


def test_the_worker_host_notes_each_scope_before_its_spawn(tmp_path, monkeypatch):
    from agentdeck import worker_limits

    async def available(_max):
        return True

    monkeypatch.setattr(worker_limits, "available", available)
    host = SimpleNamespace(
        memory_max="8G",
        account=SimpleNamespace(label="main", key="claude_code:main"),
        _scope_ledger=tmp_path,
    )
    unit, prefix = asyncio.run(ClaudeWorkerHost._memory_scope(host, "chat-abc", "tok-1"))
    assert prefix and chat_scopes.read_entry(tmp_path, unit)["owner"] == OWNER


def test_claims_cover_live_starting_held_and_spare_workers():
    def live(unit, code=None):
        return SimpleNamespace(scope_unit=unit, process=SimpleNamespace(returncode=code))

    host = SimpleNamespace(
        _live={"a": live("ua"), "dead": live("ud", code=0)},
        _records={
            "a": SimpleNamespace(session_token="tok-a"),
            "dead": SimpleNamespace(session_token="tok-dead"),
            "s": SimpleNamespace(session_token="tok-s"),
        },
        _starting={"s"},
        _holders={"h": SimpleNamespace(scope_unit="uh")},
        _spares={"shape": SimpleNamespace(scope_unit="usp", session_token="tok-sp")},
        _spare_boots={"k-boot": "tok-boot"},
    )
    units, owners = ClaudeWorkerHost.scope_claims(host)
    assert units == {"ua", "ud", "uh", "usp"}
    assert owners == {containers.owner_id(t) for t in ("tok-a", "tok-s", "tok-sp", "tok-boot")}


def test_the_claude_host_names_every_leg_and_spare_of_the_chat_with_its_lock():
    """Design review: a spare is a leg from before its boot, and its key lock is the
    one the boot holds."""
    locks: dict[str, asyncio.Lock] = {}
    rec = lambda sid, tok: SimpleNamespace(session_id=sid, session_token=tok)  # noqa: E731
    host = SimpleNamespace(
        account=SimpleNamespace(key="claude_code:main"),
        _records={"a": rec("s1", "tok-1"), "b": rec("s2", "tok-2"), "c": rec("s3", None)},
        _spares={"shape": SimpleNamespace(key="sp", session_token="tok-1")},
        _spare_boots={"boot": "tok-1"},
        _snapshot_rows=lambda records: {key: {"key": key} for key, _rec in records},
        _key_lock=lambda key: locks.setdefault(key, asyncio.Lock()),
    )
    legs = ClaudeWorkerHost.scope_legs(host, ("claude_code:main:s3",), {OWNER})
    assert [(owner, row.get("key")) for owner, _lock, row in legs] == [
        (OWNER, "a"), ("", "c"), (OWNER, None), (OWNER, None)
    ]  # fmt: skip
    assert [lock for _o, lock, _r in legs] == [locks[k] for k in ("a", "c", "boot", "sp")]


async def test_a_spare_is_claimed_while_it_boots():
    """Every boot, a start's spare or a watcher's reboot, goes through ``_boot_spare``."""
    seen = []

    async def boot_now(shape, key, **fields):
        seen.append(dict(host._spare_boots))
        raise RuntimeError("boot failed")

    host = SimpleNamespace(_spare_boots={}, _boot_spare_now=boot_now)
    with pytest.raises(RuntimeError):
        await ClaudeWorkerHost._boot_spare(host, "s", "k", session_token="tok", cwd="/")
    assert seen == [{"k": "tok"}] and host._spare_boots == {}


def test_a_codex_chat_claims_only_while_a_turn_or_a_start_runs():
    """Design review: a stored record, or a thread the app-server merely owns, is idle; a
    record with no thread and no token is no leg of a chat with one."""
    from agentdeck.providers.codex.worker import CodexWorkerHost

    rec = lambda sid, tok: SimpleNamespace(session_id=sid, session_token=tok)  # noqa: E731
    busy_lock = asyncio.Lock()
    busy_lock._locked = True  # a thread start under way holds its key lock
    locks = {"start": busy_lock}
    host = SimpleNamespace(
        account=SimpleNamespace(key="codex:main"),
        _records={
            "idle": rec("t1", "tok-1"),
            "turn": rec("t2", "tok-2"),
            "start": rec(None, "tok-3"),
            "failed": rec(None, "tok-4"),  # a rejected start, kept: not busy
            "bare": rec(None, None),
        },
        _key_locks=locks,
        _key_lock=lambda key: locks.setdefault(key, asyncio.Lock()),
        client=SimpleNamespace(owns=lambda t: True, active_turn=lambda t: t == "t2"),
        _snapshot_rows=lambda records: {key: {"key": key} for key, _rec in records},
    )
    units, owners = CodexWorkerHost.scope_claims(host)
    assert units == set()
    assert owners == {containers.owner_id("tok-2"), containers.owner_id("tok-3")}
    legs = CodexWorkerHost.scope_legs(host, ("codex:main:t1",), {containers.owner_id("tok-4")})
    assert [row["key"] for _o, _l, row in legs] == ["failed", "idle"]


# --- the runtime's list ----------------------------------------------------------------------


def test_the_list_skips_held_empty_and_running_chats_scopes_and_prunes_entries(tmp_path):
    proc = _proc_tree(
        tmp_path / "proc",
        {
            10: ("100", "python3 -m http.server", "tok-1"),
            11: ("200", "mysqld", None),
            12: ("300", "python3 serve.py", "tok-2"),
            13: ("400", "node dev", "tok-3"),
        },
    )
    base = tmp_path / "cg"
    ledger = tmp_path / "ledger"
    _scope_dir(base, UNIT, [10, 11])
    _scope_dir(base, "agentdeck-worker-held-1.scope", [12])
    _scope_dir(base, "agentdeck-worker-empty-1.scope", [])
    _scope_dir(base, "agentdeck-worker-live-1.scope", [13])
    chat_scopes.note(ledger, UNIT, account="a", key="k", token="tok-1")
    chat_scopes.note(ledger, "agentdeck-worker-gone-1.scope", account="a", key="k", token="t")
    old = ledger / "agentdeck-worker-gone-1.scope.json"
    os.utime(old, (1, 1))
    # Written just before its spawn: systemd has not made the scope yet, so it is kept.
    chat_scopes.note(ledger, "agentdeck-worker-new-1.scope", account="a", key="k", token="t")
    held = Claims(
        frozenset({"agentdeck-worker-held-1.scope"}), frozenset({containers.owner_id("tok-3")})
    )
    found = chat_scopes.list_scopes(held, ledger, base=base, proc_root=proc)
    assert [scope.unit for scope in found] == [UNIT]
    payload = found[0].payload()
    assert payload["owner"] == OWNER and payload["source"] == "entry"
    assert [p["pid"] for p in payload["procs"]] == [10, 11]
    assert payload["oldest_at"] < payload["newest_at"]
    assert not payload["has_container"]
    assert not old.exists()
    assert (ledger / "agentdeck-worker-new-1.scope.json").exists()
    # Outside the user manager it sees no scope: an error, never an empty list that prunes.
    with pytest.raises(RuntimeError):
        chat_scopes.list_scopes(held, ledger, base=None, proc_root=proc)
    assert (ledger / f"{UNIT}.json").exists()


def test_user_root_is_the_user_managers_cgroup(tmp_path):
    text = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/agentdeck-codex.service\n"
    assert chat_scopes.user_root(text, tmp_path) == (
        tmp_path / "user.slice" / "user-1000.slice" / "user@1000.service"
    )
    assert chat_scopes.user_root("0::/system.slice/x.service\n", tmp_path) is None


# --- the runtime's stop ----------------------------------------------------------------------


class _Host:
    """A worker host as the stop reads it: claims, and each leg with its lock and row."""

    account = SimpleNamespace(key="a")

    def __init__(self, *, units=(), owners=(), rows=(), locks=()):
        self.units, self.owners, self.rows, self.locks = set(units), set(owners), rows, locks

    def scope_claims(self):
        return self.units, self.owners

    def scope_legs(self, session_keys, owners):
        legs = []
        for row in self.rows:
            token = row.get("session_token")
            owner = containers.owner_id(token) if token else ""
            named = row.get("session_id") and f"a:{row['session_id']}" in session_keys
            if named or owner in owners:
                legs.append((owner, asyncio.Lock(), row))
        locks = self.locks if isinstance(self.locks, dict) else {OWNER: self.locks}
        for owner in sorted(owners):
            legs.extend((owner, lock, {}) for lock in locks.get(owner, ()))
        return legs


class _Handle:
    def __init__(self, pid, sent):
        self.pid, self.sent, self.closed = pid, sent, False

    def send_signal(self, sig):
        self.sent.append((self.pid, sig))

    def close(self):
        self.closed = True


class _Deliveries:
    """The runtime's delivery lock, as ``serialized`` takes it."""

    def __init__(self):
        self.lock = asyncio.Lock()

    async def serialized(self, send):
        async with self.lock:
            return await send()


def _setup(tmp_path, procs=None):
    proc = _proc_tree(tmp_path / "proc", procs or {10: ("100", "python3 -m http.server", None)})
    base = tmp_path / "cg"
    _scope_dir(base, UNIT, list((procs or {10: None}).keys()))
    ledger = tmp_path / "ledger"
    chat_scopes.note(ledger, UNIT, account="a", key="k", token="tok-1")
    return proc, base, ledger


async def _stop(
    tmp_path,
    hosts,
    *,
    pids=((10, "100"),),
    procs=None,
    idle=None,
    unit_ok=True,
    views=None,
    **extra,
):
    proc, base, ledger = _setup(tmp_path, procs)
    calls: list[str] = []

    async def stop_unit(unit):
        calls.append(unit)
        return unit_ok, "" if unit_ok else "boom"

    answer = await chat_scopes.runtime_stop(
        hosts,
        ledger,
        StopRequest(UNIT, OWNER, list(pids), idle, "chat_idle", session_keys=("a:s1",), **extra),
        serialized=_Deliveries().serialized,
        base=base,
        views=views,
        proc_root=proc,
        log_path=tmp_path / "stopped.jsonl",
        stop_unit=stop_unit,
    )
    return answer, calls


@pytest.fixture
def signals(monkeypatch):
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(chat_scopes, "_pin_process", lambda pid: _Handle(pid, sent))
    monkeypatch.setattr(os, "kill", lambda pid, sig: pytest.fail("a signal by PID alone"))
    monkeypatch.setattr(chat_scopes, "STOP_GRACE_S", 0.0)
    monkeypatch.setattr(os, "fsync", lambda fd: None)  # a slow disk is not under test
    return sent


async def test_the_runtime_checks_again_before_any_signal(tmp_path, signals, monkeypatch):
    running = {"h": _Host(owners={OWNER})}
    assert (await _stop(tmp_path / "1", running))[0]["reason"] == "its chat is running"
    held = {"h": _Host(units={UNIT})}
    assert (await _stop(tmp_path / "2", held))[0]["reason"] == "its chat is running"
    turn = {"h": _Host(rows=[{"session_token": "tok-1", "turn_active": True}])}
    assert (await _stop(tmp_path / "3", turn))[0]["reason"] == "a turn is running"
    fresh = {"h": _Host(rows=[{"session_token": "tok-1", "last_activity_at": 9e12}])}
    answer, _ = await _stop(tmp_path / "4", fresh, idle=3600.0)
    assert answer["reason"] == "the chat was active since the sweep looked"
    two = {10: ("100", "python3 -m http.server", None), 11: ("150", "node", None)}
    answer, _ = await _stop(tmp_path / "5", {}, procs=two)
    assert answer["reason"] == "it started programs since the sweep looked"
    reused = await _stop(tmp_path / "6", {}, pids=((10, "99"),))
    assert reused[0]["reason"] == "it started programs since the sweep looked"
    box = {10: ("100", "/usr/bin/conmon --api-version 1", None)}
    assert (await _stop(tmp_path / "7", {}, procs=box))[0]["reason"] == "it holds a container"
    # Another leg of the chat (a rollover) runs under its own token: the chat is running.
    leg = containers.owner_id("tok-leg")
    legs = {"h": _Host(owners={leg}, rows=[{"session_id": "s1", "session_token": "tok-leg"}])}
    assert (await _stop(tmp_path / "8", legs))[0]["reason"] == "its chat is running"
    # A person opened the live prototype after the web looked.
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "live")
    live_prototype.set_link("chat:x", "https://example.test/")
    live_prototype.mark_viewed("chat:x")
    viewed = dict(chat_ids=("chat:x",), keep_if_viewed_after=time.time() - 3600)
    answer, _ = await _stop(tmp_path / "9", {}, **viewed)
    assert answer["reason"] == "its live prototype page was open lately"
    # Every read that cannot be made refuses (design review, Ship-now finding).
    blind = {"h": SimpleNamespace(scope_claims=lambda: (set(), set()))}
    answer, _ = await _stop(tmp_path / "10", blind)
    assert answer["reason"] == "a worker host cannot be checked"
    (tmp_path / "a-file").write_text("")
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "a-file")  # its marker: unreadable
    answer, _ = await _stop(tmp_path / "11", {}, **viewed)
    assert answer["reason"] == "its live page state could not be read"
    read_bytes = Path.read_bytes

    def unreadable(name):
        def read(path):
            if path.name == name:
                raise PermissionError(name)  # not "exited": an error
            return read_bytes(path)

        return read

    monkeypatch.setattr(Path, "read_bytes", unreadable("cmdline"))
    answer, _ = await _stop(tmp_path / "12", {})
    assert answer["reason"].startswith("its programs could not all be read")
    # A hidden environment only drops the token (``owner_of`` then names nobody).
    monkeypatch.setattr(Path, "read_bytes", unreadable("environ"))
    proc = _proc_tree(tmp_path / "13", {10: ("100", "x", "tok-1")})
    assert chat_scopes._read_proc(proc, 10).token is None
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    # Activity after the sweep looked refuses on every reason, a finished Work's too.
    late = {"h": _Host(rows=[{"session_token": "tok-1", "last_result_at": 100.0}])}
    answer, _ = await _stop(tmp_path / "14", late, looked_at=50.0)
    assert answer["reason"] == "the chat was active since the sweep looked"
    assert signals == []
    assert not (tmp_path / "12" / "stopped.jsonl").exists()


async def test_each_signal_goes_through_a_pidfd_checked_after_it_opened(
    tmp_path, signals, monkeypatch
):
    """Design review: a PID reused between the check and the signal never gets it."""

    def reused(pid):
        stat = tmp_path / "1" / "proc" / str(pid) / "stat"
        stat.write_text(stat.read_text().replace(" 100 ", " 999 "))
        return _Handle(pid, signals)

    monkeypatch.setattr(chat_scopes, "_pin_process", reused)
    answer, calls = await _stop(tmp_path / "1", {})
    assert answer["reason"] == "it started programs since the sweep looked"

    def exited(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(chat_scopes, "_pin_process", exited)
    assert (await _stop(tmp_path / "2", {}))[0]["reason"] == "it is not running"

    def refused(pid):
        raise PermissionError("no")

    monkeypatch.setattr(chat_scopes, "_pin_process", refused)
    answer, _ = await _stop(tmp_path / "3", {})
    assert answer["reason"].startswith("its programs could not be pinned")
    assert signals == [] and calls == []
    assert not any((tmp_path / n / "stopped.jsonl").exists() for n in ("1", "2", "3"))
    handles = []
    monkeypatch.setattr(
        chat_scopes,
        "_pin_process",
        lambda pid: handles.append(_Handle(pid, signals)) or handles[-1],
    )
    assert (await _stop(tmp_path / "4", {}))[0]["stopped"]
    assert signals == [(10, 15)] and all(handle.closed for handle in handles)


def test_a_scope_read_in_part_is_never_read_as_complete(tmp_path, monkeypatch):
    """Design review: an unreadable sub-group or tree refuses, never reads as empty."""
    proc = _proc_tree(tmp_path / "proc", {10: ("100", "x", None)})
    path = _scope_dir(tmp_path / "cg", UNIT, [10])
    assert [p.pid for p in chat_scopes.read_procs(path, proc)] == [10]
    assert chat_scopes.read_procs(tmp_path / "cg" / "gone.scope", proc) is None
    real_walk = os.walk

    def walk(top, onerror=None):
        onerror(PermissionError("sub-group"))
        return real_walk(top)

    monkeypatch.setattr(os, "walk", walk)
    with pytest.raises(chat_scopes.IncompleteRead):
        chat_scopes.read_procs(path, proc)
    monkeypatch.setattr(os, "walk", real_walk)
    # Every cgroup directory has a process list: one without it was not read.
    (path / "sub").mkdir()
    with pytest.raises(chat_scopes.IncompleteRead, match="no process list"):
        chat_scopes.read_procs(path, proc)
    (path / "sub").rmdir()
    # A stat line that does not parse is not an exited process.
    for broken in ("10 (x", "10 (x) S 0", "10 (x) " + " ".join(["S"] + ["0"] * 18 + ["?"])):
        (proc / "10" / "stat").write_text(broken)
        with pytest.raises(chat_scopes.IncompleteRead, match="does not parse"):
            chat_scopes.read_procs(path, proc)
    with pytest.raises(chat_scopes.IncompleteRead):
        chat_scopes.scope_dirs(tmp_path / "missing")
    with pytest.raises(chat_scopes.IncompleteRead):
        chat_scopes.scope_dirs(None)
    assert set(chat_scopes.scope_dirs(tmp_path / "cg")) == {UNIT}


async def test_a_stop_signals_the_seen_programs_then_stops_the_scope_and_logs_both(
    tmp_path, signals
):
    answer, calls = await _stop(tmp_path, {})
    assert answer == {"stopped": True, "unit": UNIT, "programs": 1}
    assert signals == [(10, 15)] and calls == [UNIT]
    lines = [json.loads(line) for line in (tmp_path / "stopped.jsonl").read_text().splitlines()]
    assert [line["state"] for line in lines] == ["stopping", "stopped"]
    assert lines[0]["id"] == lines[1]["id"] and lines[0]["chats"] == ["a:s1"]
    assert lines[0]["programs"][0]["command"].startswith("python3")


async def test_a_failed_scope_stop_is_logged_and_reported(tmp_path, signals):
    answer, _ = await _stop(tmp_path, {}, unit_ok=False)
    assert answer == {"stopped": False, "reason": "boom"}
    last = json.loads((tmp_path / "stopped.jsonl").read_text().splitlines()[-1])
    assert last["state"] == "failed" and last["error"] == "boom"


async def test_the_stop_signals_under_every_lock_of_the_chat_and_waits_under_none(
    tmp_path, signals, monkeypatch
):
    """Design review gap 3: a voice wake takes only the worker's own lock, so the stop takes
    it too, for every leg of the chat. Review round 1: a send takes the delivery lock and
    then the worker lock, so neither is held through the grace wait and the scope stop,
    and a worker lock already held refuses instead of stalling the delivery lock."""
    lock, leg_lock = asyncio.Lock(), asyncio.Lock()
    deliveries = _Deliveries()
    views = live_prototype.Views()
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "live")
    at_signal, at_stop = [], []
    state = lambda: (  # noqa: E731
        lock.locked(),
        leg_lock.locked(),
        deliveries.lock.locked(),
        views.lock.locked(),
    )

    class Handle(_Handle):
        def send_signal(self, sig):
            at_signal.append(state())

    monkeypatch.setattr(chat_scopes, "_pin_process", lambda pid: Handle(pid, []))

    async def stop_unit(unit):
        at_stop.append(state())
        return True, ""

    leg = containers.owner_id("tok-leg")
    host = _Host(
        rows=[{"session_id": "s2", "session_token": "tok-leg"}],
        locks={OWNER: [lock], leg: [leg_lock]},
    )

    async def stop(path):
        proc, base, ledger = _setup(path)
        return await chat_scopes.runtime_stop(
            {"h": host},
            ledger,
            StopRequest(UNIT, OWNER, [(10, "100")], None, "work_finished", session_keys=("a:s2",)),
            serialized=deliveries.serialized,
            base=base,
            views=views,
            proc_root=proc,
            log_path=path / "stopped.jsonl",
            stop_unit=stop_unit,
        )

    answer = await stop(tmp_path / "1")
    assert answer["stopped"] and at_signal == [(True, True, False, True)]
    assert at_stop == [(False, False, False, False)]
    # A send to the other leg holds its lock: refused at once, nothing signalled or held.
    async with leg_lock:
        answer = await stop(tmp_path / "2")
    assert answer == {"stopped": False, "reason": "its chat is busy"}
    assert len(at_signal) == 1 and not lock.locked() and not deliveries.lock.locked()
    # Released to a woken waiter, a lock reads unlocked yet an acquire would queue.
    await leg_lock.acquire()
    waiter = asyncio.ensure_future(leg_lock.acquire())
    await asyncio.sleep(0)
    leg_lock.release()
    assert not leg_lock.locked() and not chat_scopes._free(leg_lock)
    await waiter
    leg_lock.release()
    assert chat_scopes._free(leg_lock)


def test_a_stop_a_restart_cut_short_gets_its_result_on_the_next_start(tmp_path, monkeypatch):
    """Design review gap 4: the intent line is on disk before any signal."""
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    log = tmp_path / "stopped.jsonl"
    base = tmp_path / "cg"
    _scope_dir(base, "agentdeck-worker-still-1.scope", [1])
    rows = [
        {"id": "a", "unit": "agentdeck-worker-gone-1.scope", "state": "stopping"},
        {"id": "b", "unit": "agentdeck-worker-still-1.scope", "state": "stopping"},
        {"id": "c", "unit": "x", "state": "stopping"},
        {"id": "c", "unit": "x", "state": "stopped"},
    ]
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert chat_scopes.reconcile(log, base) == 2
    states = {
        line["id"]: line["state"]
        for line in map(json.loads, log.read_text().splitlines()[len(rows) :])
    }
    assert states == {"a": "stopped", "b": "unfinished"}
    assert chat_scopes.reconcile(log, base) == 0
    # The user manager's tree unknown or missing: the open stop is left as it is.
    log.write_text(json.dumps(rows[0]) + "\n")
    assert chat_scopes.reconcile(log, None) == 0
    assert chat_scopes.reconcile(log, tmp_path / "missing") == 0
    assert log.read_text() == json.dumps(rows[0]) + "\n"


# --- the web's decision ----------------------------------------------------------------------


def _decide(scope=None, *, facts=None, done=None, waiting=False, viewed=None):
    scope = {"oldest_at": (NOW - timedelta(days=2)).timestamp(), **(scope or {})}
    facts = facts or {"a:s1": ChatFacts(False, NOW - timedelta(days=2), ("w1",))}
    return chat_scopes.decide(
        scope,
        list(facts),
        now=NOW,
        chat=facts.get,
        work_done=lambda work_id: (done or {}).get(work_id),
        idle_after_s=24 * 3600,
        min_age_s=3600,
        waiting=waiting,
        viewed_at=viewed,
    )


def test_the_rule_is_the_containers_and_what_keeps_a_chat_alive_wins():
    assert _decide()[0] == containers.STOP_IDLE
    assert _decide(done={"w1": True})[0] == containers.STOP_FINISHED
    recent = {"a:s1": ChatFacts(False, NOW - timedelta(hours=2), ("w1",))}
    assert _decide(facts=recent) == ("", "its chats are still in use")
    assert _decide(facts=recent, done={"w1": True})[0] == containers.STOP_FINISHED
    assert _decide({"has_container": True})[0] == ""
    assert _decide({"oldest_at": (NOW - timedelta(minutes=5)).timestamp()})[0] == ""
    assert _decide({"oldest_at": None})[0] == ""
    # A program that keeps starting children (a reloader) does not keep its scope young.
    assert _decide({"newest_at": (NOW - timedelta(minutes=5)).timestamp()})[0] != ""
    assert _decide(waiting=True) == ("", "its chat waits on a wake-on")
    viewed = (NOW - timedelta(hours=3)).timestamp()
    assert _decide(viewed=viewed) == ("", "its live prototype page was open lately")
    assert _decide(viewed=(NOW - timedelta(days=3)).timestamp())[0] == containers.STOP_IDLE
    assert _decide(facts={"a:s1": None})[0] == ""


def test_an_open_live_page_marks_its_prototype_viewed(tmp_path, monkeypatch):
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path)
    live_prototype.mark_viewed("chat:x")  # no prototype: nothing to keep alive
    assert live_prototype.viewed_at("chat:x") is None
    live_prototype.set_link("chat:x", "https://example.test/")
    live_prototype.mark_viewed("chat:x")
    assert live_prototype.viewed_at("chat:x") is not None


def test_a_view_the_marker_cannot_hold_still_counts(tmp_path, monkeypatch):
    """Design review: an unreadable marker is not "never viewed", an unwritable one is
    kept by the runtime, and an unreadable record still gets the view."""
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "file")
    (tmp_path / "file").write_text("")
    assert live_prototype.has_record("chat:x")
    assert live_prototype.mark_viewed("chat:x") is False
    with pytest.raises(OSError):
        live_prototype.viewed_at("chat:x")
    views = live_prototype.Views()
    with pytest.raises(OSError):
        views.at("chat:x")
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "ro")
    monkeypatch.setattr(live_prototype, "_touch_viewed", lambda chat_key: False)
    assert views.record("chat:x", now=5.0) is False  # so the web writes it itself
    assert views.at("chat:x") == 5.0


async def test_a_fresh_runtime_keeps_a_prototype_until_its_page_could_report(
    tmp_path, monkeypatch, signals
):
    """Review: a view only in a restarted runtime's memory is gone, so for ``SETTLE_S``
    after a start (a page reports every 15 s) a chat with a prototype counts as viewed."""
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path)
    live_prototype.set_link("chat:x", "https://example.test/")
    views = live_prototype.Views(now=0.0)
    assert views.settling("chat:x", now=60.0)
    assert not views.settling("chat:none", now=60.0)  # no prototype: nothing to keep
    assert not views.settling("chat:x", now=views.SETTLE_S)
    fresh = live_prototype.Views()
    answer, calls = await _stop(
        tmp_path / "s", {}, views=fresh, chat_ids=("chat:x",), keep_if_viewed_after=1.0
    )
    assert answer["reason"] == "the runtime started too lately to know" and calls == []
    fresh._started -= fresh.SETTLE_S
    answer, _ = await _stop(
        tmp_path / "t", {}, views=fresh, chat_ids=("chat:x",), keep_if_viewed_after=1.0
    )
    assert answer["stopped"]


async def test_the_web_tells_the_runtime_of_a_view_and_marks_it_itself_only_without_it(
    tmp_path, monkeypatch
):
    from agentdeck.web import container_sweep, routes_live_prototype

    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path)
    live_prototype.set_link("chat:x", "https://example.test/")
    posted = []

    class Client:
        def __init__(self, status):
            self.status = status

        async def post(self, path, json, timeout):
            posted.append((path, json))
            if self.status is None:
                raise OSError("down")
            kept = self.status == 200
            return SimpleNamespace(status_code=200, json=lambda: {"recorded": kept})

    def request(client):
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtime_http=client)))

    await routes_live_prototype._record_view(request(Client(200)), "chat:x")
    assert posted == [("/live-prototypes/viewed", {"chat_key": "chat:x"})]
    assert live_prototype.viewed_at("chat:x") is None
    # The runtime answered but could not keep it: written here instead.
    await routes_live_prototype._record_view(request(Client(201)), "chat:x")
    assert live_prototype.viewed_at("chat:x") is not None
    live_prototype._viewed_path("chat:x").unlink()
    await routes_live_prototype._record_view(request(Client(None)), "chat:x")
    assert live_prototype.viewed_at("chat:x") is not None
    await routes_live_prototype._record_view(request(Client(200)), "chat:none")
    assert len(posted) == 3  # no prototype: nothing to keep
    # The web's own decision keeps a page whose marker cannot be read.
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "chat%3Ax.json")
    assert await container_sweep.ContainerSweep._viewed_at("chat:x", NOW) == NOW.timestamp()


def test_the_runtime_routes_stop_under_the_delivery_lock_and_are_off_on_a_canary(
    monkeypatch, tmp_path
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentdeck import runtime

    order = []

    class Deliveries:
        def hosts(self):
            return {"h": _Host()}

        async def serialized(self, send):
            order.append("lock")
            return await send()

    async def fake_stop(hosts, ledger, request, *, serialized, base, views):
        assert views.at("chat:x") >= 7.0  # memory, or the marker written just now

        async def check():
            order.append(("stop", request.unit, request.pids, request.chat_ids))

        await serialized(check)
        return {"stopped": True}

    monkeypatch.setattr(chat_scopes, "runtime_stop", fake_stop)
    body = {
        "unit": UNIT,
        "owner": OWNER,
        "pids": [[10, "100"]],
        "reason": "chat_idle",
        "chat_ids": ["chat:x"],
        "keep_if_viewed_after": 1.0,
    }
    on, off = FastAPI(), FastAPI()
    monkeypatch.setattr(live_prototype, "LIVE_DIR", tmp_path / "live")
    (tmp_path / "live").mkdir()
    monkeypatch.setattr(time, "time", lambda: 7.0)
    runtime.chat_scope_routes(on, Deliveries(), ledger=tmp_path, base=lambda: None)
    viewed = TestClient(on).post("/live-prototypes/viewed", json={"chat_key": "chat:x"})
    assert viewed.json() == {"recorded": True}
    runtime.chat_scope_routes(off, Deliveries(), ledger=None, base=lambda: None)
    assert TestClient(on).post("/chat-scopes/stop", json=body).json() == {"stopped": True}
    assert order == ["lock", ("stop", UNIT, [(10, "100")], ["chat:x"])]
    listed = TestClient(on).get("/chat-scopes").json()
    assert listed["scopes"] == [] and "systemd manager" in listed["error"]
    order.clear()
    assert "off" in TestClient(off).post("/chat-scopes/stop", json=body).json()["reason"]
    assert TestClient(off).get("/chat-scopes").json()["enabled"] is False
    assert order == []
    bad = TestClient(on).post("/chat-scopes/stop", json={**body, "unit": "sshd.service"})
    assert bad.status_code == 422


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="pidfd is Linux")
def test_a_real_pin_works_on_a_python_without_the_pidfd_calls(monkeypatch):
    """uv's CPython 3.12 has neither ``os.pidfd_open`` nor ``signal.pidfd_send_signal``;
    the stop still pins and signals the program through the system calls (#5107 review)."""
    import signal
    import subprocess

    from agentdeck import pid_watch

    monkeypatch.setattr(pid_watch, "_NATIVE_PIDFD_OPEN", None)
    monkeypatch.setattr(pid_watch, "_NATIVE_PIDFD_SEND_SIGNAL", None)
    program = subprocess.Popen(["sleep", "30"])
    handle = None
    try:
        handle = chat_scopes._pin_process(program.pid)
        handle.send_signal(signal.SIGTERM)
        assert program.wait() == -signal.SIGTERM
    finally:
        if handle is not None:
            handle.close()
        if program.poll() is None:
            program.kill()
            program.wait()
