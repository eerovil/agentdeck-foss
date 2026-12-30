import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentdeck import collector as collector_mod
from agentdeck.collector import Collector
from agentdeck.config import AppConfig
from agentdeck.db import HOST_MEMORY_KEEP_DAYS, Db
from agentdeck.host_stats import DiskUsage, HostStats, HostStatsSampler, _names, weak_memory_group
from agentdeck.state import AppState


def _write_proc(root: Path, *, stat: str, meminfo: str) -> None:
    (root / "stat").write_text(stat)
    (root / "meminfo").write_text(meminfo)


def test_host_stats_uses_cpu_delta_and_available_memory(tmp_path):
    _write_proc(
        tmp_path,
        stat="cpu  100 0 100 700 100 0 0 0\n",
        meminfo="MemTotal: 1000 kB\nMemAvailable: 400 kB\n",
    )
    sampler = HostStatsSampler(tmp_path)
    first = sampler.sample()

    assert first.cpu_pct is None
    assert first.memory_used_bytes == 600 * 1024
    assert first.memory_total_bytes == 1000 * 1024
    assert first.memory_pct == pytest.approx(60.0)

    _write_proc(
        tmp_path,
        stat="cpu  200 0 150 750 100 0 0 0\n",
        meminfo=("MemTotal: 1000 kB\nMemAvailable: 250 kB\nSwapTotal: 500 kB\nSwapFree: 200 kB\n"),
    )
    second = sampler.sample()

    assert (first.swap_used_bytes, second.swap_used_bytes) == (None, 300 * 1024)

    assert second.cpu_pct == pytest.approx(75.0)
    assert second.memory_pct == pytest.approx(75.0)


def test_host_stats_falls_back_when_mem_available_is_missing(tmp_path):
    _write_proc(
        tmp_path,
        stat="cpu  1 0 1 8\n",
        meminfo=("MemTotal: 1000 kB\nMemFree: 100 kB\nBuffers: 100 kB\nCached: 200 kB\n"),
    )

    sample = HostStatsSampler(tmp_path).sample()

    assert sample.memory_pct == pytest.approx(60.0)


def _statvfs(sizes):
    class _St:
        def __init__(self, blocks, free, available):
            self.f_frsize = 1024
            self.f_blocks = blocks
            self.f_bfree = free
            self.f_bavail = available

    def statvfs(path):
        if path not in sizes:
            raise OSError(5, "stalled", path)
        return _St(*sizes[path])

    return statvfs


def test_host_stats_reads_each_disk_once_under_its_shortest_mount(tmp_path):
    # #5212: one bar per block device. A btrfs device mounted at several subvolumes shows
    # once, boot partitions and the ostree /etc and /sysroot binds never, nor anything that
    # is not a /dev device (a FUSE or network mount can hang a statvfs).
    _write_proc(
        tmp_path, stat="cpu  1 0 1 8\n", meminfo="MemTotal: 1000 kB\nMemAvailable: 400 kB\n"
    )
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "mounts").write_text(
        "/dev/nvme0n1p3 /etc btrfs rw 0 0\n"
        "/dev/nvme0n1p3 /sysroot btrfs ro 0 0\n"
        "/dev/nvme0n1p3 /var/home btrfs rw 0 0\n"
        "/dev/nvme0n1p3 /var btrfs rw 0 0\n"
        "/dev/nvme0n1p2 /boot ext4 rw 0 0\n"
        "/dev/nvme0n1p1 /boot/efi vfat rw 0 0\n"
        "/dev/sda1 /var/mnt/my\\040ssd ext4 rw 0 0\n"
        "/dev/loop3 /var/lib/snapd/snap/core squashfs ro 0 0\n"
        # Mounted over /dev/sdd1: the path now reads sde1, so only sde1 gets it.
        "/dev/sdd1 /var/mnt/usb ext4 rw 0 0\n"
        "/dev/sde1 /var/mnt/usb ext4 rw 0 0\n"
        "tmpfs /tmp tmpfs rw 0 0\n"
        "remote: /mnt/remote fuse.sshfs rw 0 0\n"
        # Covered by a FUSE mount and a loop image: never stat'ed through what covers it.
        "/dev/sdf1 /var/mnt/covered ext4 rw 0 0\n"
        "remote: /var/mnt/covered fuse.sshfs rw 0 0\n"
        "/dev/sdg1 /var/mnt/image ext4 rw 0 0\n"
        "/dev/loop4 /var/mnt/image squashfs ro 0 0\n"
    )
    sizes = {
        "/var": (1000, 60, 10),
        "/var/mnt/my ssd": (400, 100, 100),
        "/var/mnt/usb": (10, 5, 5),
        "/var/lib/snapd/snap/core": (10, 0, 0),
    }

    stat_calls = []

    def statvfs(path):
        stat_calls.append(path)
        return _statvfs(sizes)(path)

    sampler = HostStatsSampler(tmp_path, statvfs=statvfs)
    disks = sampler.disks()
    assert "/var/mnt/covered" not in stat_calls and "/var/mnt/image" not in stat_calls

    assert [(d.mount, d.used_bytes, d.total_bytes) for d in disks] == [
        ("/var", 940 * 1024, 1000 * 1024),
        ("/var/mnt/my ssd", 300 * 1024, 400 * 1024),
        ("/var/mnt/usb", 5 * 1024, 10 * 1024),
    ]
    # The CPU and memory sample never stats a disk: a stalled one must not hold it.
    assert sampler.sample().disks == ()
    # As `df` counts it: the 50 blocks reserved for root are left out of the whole.
    assert disks[0].pct == pytest.approx(100.0 * 940 / 950)
    assert disks[1].pct == pytest.approx(75.0)
    assert [d.name for d in disks] == ["/var", "my ssd", "usb"]


def test_disk_names_are_the_shortest_path_end_no_other_disk_shares():
    # #5212: two disks whose last folders match must still read apart on the bar.
    assert _names(["/", "/mnt/a/backup", "/mnt/b/backup", "/srv/backup-a", "/srv/backup-b"]) == [
        "/",
        "a/backup",
        "b/backup",
        "backup-a",
        "backup-b",
    ]
    assert _names(["/data", "/mnt/data"]) == ["/data", "/mnt/data"]


async def test_stalled_disk_read_never_freezes_cpu_and_memory(monkeypatch):
    # #5212: the collector reads disks apart from CPU and memory. After a good read, a read
    # that hangs leaves samples going out with the last disk figures marked stale, and no
    # second read is started; once it answers, the figures are fresh again.
    release = threading.Event()
    first = DiskUsage(mount="/", used_bytes=1, total_bytes=2, available_bytes=1)
    second = DiskUsage(mount="/", used_bytes=2, total_bytes=2, available_bytes=0)

    class _Sampler:
        reads = 0
        samples = 0

        def disks(self):
            self.reads += 1
            if self.reads == 1:
                return (first,)
            release.wait(5)
            return (second,)

        def sample(self):
            self.samples += 1
            return HostStats(None, 1.0, 1, 2, datetime.now(UTC))

    monkeypatch.setattr(collector_mod, "DISK_READ_WAIT_S", 0.01)
    config = AppConfig()
    config.polling.host_interval_s = 0.01
    collector = Collector(config, AppState())
    collector._host_sampler = sampler = _Sampler()

    async def until(check):
        async with asyncio.timeout(2):
            while not check():
                await asyncio.sleep(0.005)

    task = asyncio.create_task(collector._host_loop())
    try:
        await until(lambda: sampler.samples >= 1)
        host = collector.state.host_stats
        assert (host.disks, host.disks_stale) == ((first,), False)
        await until(lambda: sampler.samples >= 4)
        host = collector.state.host_stats
        assert (host.disks, host.disks_stale) == ((first,), True)
        assert sampler.reads == 2
        release.set()
        await until(lambda: collector.state.host_stats.disks == (second,))
        assert collector.state.host_stats.disks_stale is False
    finally:
        release.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_disk_or_mount_table_that_cannot_be_read_marks_the_last_figures_stale(
    tmp_path, monkeypatch
):
    # #5212, the owner's narrow fix: the real sampler, through the collector. A disk whose
    # stat fails, or a mount table that cannot be read, is a failed read, never a shorter
    # list: every bar keeps its last figures, marked stale, until a whole read lands.
    _write_proc(
        tmp_path, stat="cpu  1 0 1 8\n", meminfo="MemTotal: 1000 kB\nMemAvailable: 400 kB\n"
    )
    (tmp_path / "self").mkdir()
    mounts = tmp_path / "self" / "mounts"
    mounts.write_text("/dev/sda1 /a ext4 rw 0 0\n/dev/sdb1 /b ext4 rw 0 0\n")
    sizes = {"/a": (100, 50, 50), "/b": (100, 10, 10)}
    sampler = HostStatsSampler(tmp_path, statvfs=_statvfs(sizes))
    stamps = []
    real_sample = sampler.sample

    def sample():
        stamps.append(None)
        return real_sample()

    sampler.sample = sample
    monkeypatch.setattr(collector_mod, "DISK_READ_WAIT_S", 0.5)
    config = AppConfig()
    config.polling.host_interval_s = 0.005
    collector = Collector(config, AppState())
    collector._host_sampler = sampler

    async def after_next_samples():
        seen = len(stamps)
        async with asyncio.timeout(2):
            while len(stamps) < seen + 2:
                await asyncio.sleep(0.002)
        host = collector.state.host_stats
        return [d.mount for d in host.disks], host.disks_stale

    task = asyncio.create_task(collector._host_loop())
    try:
        assert await after_next_samples() == (["/a", "/b"], False)
        del sizes["/b"]  # its stat now raises, as an I/O error or an unmount would
        assert await after_next_samples() == (["/a", "/b"], True)
        sizes["/b"] = (100, 10, 10)
        mounts.unlink()
        assert await after_next_samples() == (["/a", "/b"], True)
        mounts.write_text("/dev/sda1 /a ext4 rw 0 0\n")
        assert await after_next_samples() == (["/a"], False)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _memory_rows(db):
    rows = db._query_or_raise(
        "SELECT minute, memory_used_bytes, swap_used_bytes, running_chats"
        " FROM host_memory_samples ORDER BY minute"
    )
    return [(minute, used, swap, json.loads(chats)) for minute, used, swap, chats in rows]


_NOON = datetime(2026, 12, 15, 12, 0, 5, tzinfo=UTC)


def _sample(used, at=_NOON):
    return HostStats(None, 1.0, used, 100, at, swap_used_bytes=7)


@pytest.mark.parametrize("answered_first", [True, False])
def test_two_processes_keep_one_memory_row_a_minute_and_the_one_with_chat_counts(
    tmp_path, answered_first
):
    # #5598: two web processes sample the same minute during a deploy. The one whose runtime
    # answered is kept in either order, and among equals the first write is.
    old, new = Db(tmp_path / "deck.db"), Db(tmp_path / "deck.db")
    counted = lambda: old.record_host_memory(_sample(1), {"a": 3, "b": 0})  # noqa: E731
    blank = lambda: new.record_host_memory(  # noqa: E731
        _sample(2, _NOON + timedelta(seconds=30)), {"a": None, "b": None}
    )
    for write in (counted, blank) if answered_first else (blank, counted):
        write()
    new.record_host_memory(_sample(3, _NOON + timedelta(seconds=40)), {"a": 4, "b": 4})

    minute = "2026-12-15T12:00:00+00:00"
    assert _memory_rows(old) == [(minute, 1, 7, {"a": 3, "b": 0})]

    # The next minute is a row of its own; one past its keep is dropped by the next write.
    for db, used in ((new, 4), (old, 6)):  # neither got an answer: one row, and no count
        db.record_host_memory(_sample(used, _NOON + timedelta(minutes=1)), {"a": None})
    assert [row[3] for row in _memory_rows(old)] == [{"a": 3, "b": 0}, {"a": None}]
    new.record_host_memory(_sample(5, _NOON + timedelta(days=HOST_MEMORY_KEEP_DAYS, minutes=1)), {})
    assert [row[1] for row in _memory_rows(old)] == [4, 5]


async def test_the_host_loop_records_memory_and_outlives_a_failed_write(tmp_path, monkeypatch):
    # #5598: each Claude account's running chats go beside the memory figures, an account whose
    # runtime does not answer reads null, and a write that fails stops neither bars nor loop.
    db = Db(tmp_path / "deck.db")
    config = AppConfig()
    config.polling.host_interval_s = 0.005
    collector = Collector(config, AppState(db=db))
    samples = []

    class _Sampler:
        def disks(self):
            return ()

        def sample(self):
            samples.append(_sample(len(samples) + 1, _NOON + timedelta(minutes=len(samples))))
            return samples[-1]

    class _Claude:
        def running_chats(self, account):
            return {"one": 2, "two": None}[account.key]

    collector._host_sampler = _Sampler()
    collector.accounts = [SimpleNamespace(key=key) for key in ("one", "two", "codex")]
    monkeypatch.setattr(
        collector, "_provider", lambda acc: object() if acc.key == "codex" else _Claude()
    )
    record, calls = db.record_host_memory, []

    def failing_once(sample, chats):
        calls.append(sample)
        if len(calls) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        record(sample, chats)

    monkeypatch.setattr(db, "record_host_memory", failing_once)
    task = asyncio.create_task(collector._host_loop())
    try:
        async with asyncio.timeout(2):
            while len(calls) < 3:
                await asyncio.sleep(0.002)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert collector.state.host_stats.memory_used_bytes >= 3
    assert _memory_rows(db)[0] == ("2026-12-15T12:01:00+00:00", 2, 7, {"one": 2, "two": None})


DECK_GROUPS = ("user.slice", "user-1000.slice", "user@1000.service", "app.slice", "deck.service")


def _groups(root: Path, *lows: str) -> dict:
    """A process in deck.service, under groups with these ``memory.low`` values from the top."""
    proc, cgroup = root / "proc", root / "cgroup"
    (proc / "self").mkdir(parents=True, exist_ok=True)
    (proc / "self" / "cgroup").write_text("0::/" + "/".join(DECK_GROUPS) + "\n")
    group = cgroup
    for name, low in zip(DECK_GROUPS, lows, strict=True):
        group = group / name
        group.mkdir(parents=True, exist_ok=True)
        (group / "memory.low").write_text(low + "\n")
    return {"proc_root": proc, "cgroup_root": cgroup}


@pytest.mark.parametrize(
    ("lows", "weak"),
    [
        (("2147483648",) * 5, None),
        (("max", "max", "2147483648", "3000000000", "2147483648"), None),
        (("0", "0", "0", "0", "2147483648"), "app.slice"),  # the live deck on 26 Dec 2026
        (("0", "2147483648", "2147483648", "2147483648", "2147483648"), "user.slice"),
        (("0", "0", "0", "0", "0"), None),  # staging asks for no protection
    ],
)
def test_weak_memory_group_names_what_undoes_the_protection(tmp_path, lows, weak):
    assert weak_memory_group(**_groups(tmp_path, *lows)) == weak


def test_weak_memory_group_is_quiet_without_groups(tmp_path):
    assert weak_memory_group(tmp_path, tmp_path) is None


async def test_lost_memory_protection_is_logged_once_per_change(monkeypatch, caplog):
    seen = iter([None, "user.slice", "user.slice", None, "user.slice"])
    done = asyncio.Event()

    def weak():
        try:
            return next(seen)
        except StopIteration:
            done.set()
            return "user.slice"

    monkeypatch.setattr(collector_mod, "weak_memory_group", weak)
    config = AppConfig()
    config.polling.host_interval_s = 0.001
    task = asyncio.create_task(Collector(config, AppState())._host_loop())
    try:
        async with asyncio.timeout(2):
            await done.wait()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    assert all("user.slice" in message for message in errors)


URESOURCED = """[Global]
MaxMemoryMin=10%
#MaxMemoryLow=0

[ActiveUser]
MemoryMin=250M
#MemoryLow=0M

[SessionSlice]
#MemoryMin=250M
#MemoryLow=0M
#
"""


@pytest.mark.parametrize("case", ["done", "no root", "missing key"])
def test_host_memory_protection_script(tmp_path, case):
    root = Path(__file__).parents[1]
    conf = tmp_path / "uresourced.conf"
    conf.write_text(
        URESOURCED.replace("#MaxMemoryLow=0\n", "") if case == "missing key" else URESOURCED
    )
    bin_dir, cgroup = tmp_path / "bin", tmp_path / "cgroup"
    bin_dir.mkdir()
    uid = 1000  # never the real one: test pods run as root, which the script refuses (#6769)
    (bin_dir / "id").write_text(f"#!/bin/sh\necho {uid}\n")
    groups = ["user.slice", f"user-{uid}.slice", f"user@{uid}.service", "app.slice"]
    (cgroup / "/".join(groups)).mkdir(parents=True)
    # Stands in for uresourced: user.slice gets MaxMemoryLow, the two below it [ActiveUser]'s.
    (bin_dir / "systemctl").write_text(f"""#!/bin/sh
cd {cgroup}/user.slice
low() {{ if grep -q "$1" {conf}; then echo 2147483648; else echo 0; fi; }}
case "$*" in
  "--user daemon-reload") echo 2147483648 > {"/".join(groups[1:])}/memory.low ;;
  "restart uresourced.service")
    low '^MaxMemoryLow=2G' > memory.low
    low '^MemoryLow=2G' > {groups[1]}/memory.low
    low '^MemoryLow=2G' > {groups[1]}/{groups[2]}/memory.low ;;
esac
""")
    (bin_dir / "sudo").write_text("#!/bin/sh\n" + ("exit 1" if case == "no root" else 'exec "$@"'))
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "AGENTDECK_URESOURCED_CONF": str(conf),
        "AGENTDECK_CGROUP_ROOT": str(cgroup),
        "AGENTDECK_SETTLE_S": "0",
    }

    def run():
        script = root / "scripts" / "host_memory_protection.sh"
        return subprocess.run([script], env=env, capture_output=True, text=True, timeout=20)

    result = run()
    link = tmp_path / "config/systemd/user/app.slice.d/50-agentdeck-memory.conf"
    assert "MemoryLow=2G" in link.read_text()
    if case == "no root":
        assert result.returncode == 1
        assert "need root" in result.stderr
        assert conf.read_text() == URESOURCED
        return
    if case == "missing key":
        assert result.returncode == 1
        assert result.stderr.strip() == "Still under 2 GB: user.slice"
        return
    assert result.returncode == 0, result.stderr
    changed = conf.read_text()
    assert changed == URESOURCED.replace("#MaxMemoryLow=0", "MaxMemoryLow=2G").replace(
        "#MemoryLow=0M", "MemoryLow=2G", 1
    ).replace("#MemoryLow=0M", "MemoryLow=0M")
    assert run().returncode == 0
    assert conf.read_text() == changed
    assert (tmp_path / "uresourced.conf.before-agentdeck").read_text() == URESOURCED
