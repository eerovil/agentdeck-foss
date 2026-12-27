"""Lightweight Linux host CPU, memory and disk sampling from procfs."""

from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

# Mounts that are not a disk of their own worth a bar (#5212): boot partitions are small and
# fixed, and on an ostree host /etc and /sysroot are the root disk's own subvolume again.
_SKIPPED_MOUNTS = ("/boot", "/efi", "/etc", "/sysroot")


@dataclass(frozen=True)
class DiskUsage:
    """One block device's filesystem, named by where it is mounted."""

    mount: str
    used_bytes: int
    total_bytes: int
    # What an ordinary user may still write: less than total minus used by the blocks
    # reserved for root. Required, since a missing one would read as a full disk.
    available_bytes: int
    # What the bar calls it: the shortest end of the mount path no other disk shares.
    name: str = ""

    @property
    def pct(self) -> float:
        """Full as `df` counts it, so the deck and a shell agree: reserved blocks left out."""
        usable = self.used_bytes + self.available_bytes
        return 100.0 * self.used_bytes / usable if usable else 0.0


@dataclass(frozen=True)
class HostStats:
    cpu_pct: float | None
    memory_pct: float
    memory_used_bytes: int
    memory_total_bytes: int
    sampled_at: datetime
    disks: tuple[DiskUsage, ...] = field(default_factory=tuple)
    # The disk figures are from an earlier read: the latest one failed or has not answered.
    disks_stale: bool = False
    # None where the kernel lists no swap figures; 0 is a host that has none in use.
    swap_used_bytes: int | None = None


def _unescape_mount(raw: str) -> str:
    """`/proc/mounts` writes a space in a path as `\\040`, and likewise tab, newline, `\\`."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), raw)


def _names(mounts: list[str]) -> list[str]:
    """Each mount's shortest path end no other mount shares (#5212): `ssd` beside `hdd`,
    `a/backup` beside `b/backup`, and the whole path when that is all there is."""
    parts = [mount.strip("/").split("/") if mount.strip("/") else [] for mount in mounts]
    names = []
    for i, own in enumerate(parts):
        k = len(own)
        for k in range(1, len(own) + 1):
            end = own[-k:]
            if all(other[-k:] != end for j, other in enumerate(parts) if j != i):
                break
        # A name that is the whole path reads as one: `/data` beside `mnt/data`.
        names.append("/".join(own[-k:]) if k < len(own) else "/" + "/".join(own))
    return names


def _skipped(mount: str) -> bool:
    return any(mount == skip or mount.startswith(skip + "/") for skip in _SKIPPED_MOUNTS)


def weak_memory_group(
    proc_root: Path = Path("/proc"), cgroup_root: Path = Path("/sys/fs/cgroup")
) -> str | None:
    """The group above this process's own that undoes its ``MemoryLow`` (#6320), or None.

    Linux limits a group's memory protection by the same setting on every group above it, so
    one 0 there leaves the deck with none. None too when the own group asks for no protection
    or there are no such groups to read (a Mac).
    """

    def low(group: Path) -> float:
        raw = (group / "memory.low").read_text().strip()
        return float("inf") if raw == "max" else int(raw)

    try:
        lines = (proc_root / "self" / "cgroup").read_text().splitlines()
        path = next((line[3:] for line in lines if line.startswith("0::/")), "/").strip("/")
        if not path:
            return None
        group = cgroup_root / path
        wanted = low(group)
        for parent in group.parents:
            if parent == cgroup_root:
                return None
            if low(parent) < wanted:
                return parent.name
    except (OSError, ValueError):
        pass
    return None


class HostStatsSampler:
    def __init__(self, proc_root: Path = Path("/proc"), statvfs=os.statvfs) -> None:
        self.proc_root = proc_root
        self._statvfs = statvfs
        self._previous_cpu: tuple[int, int] | None = None

    def _cpu_counters(self) -> tuple[int, int]:
        line = (self.proc_root / "stat").read_text().splitlines()[0]
        fields = line.split()
        if not fields or fields[0] != "cpu" or len(fields) < 5:
            raise ValueError("invalid /proc/stat cpu row")
        values = [int(value) for value in fields[1:]]
        # guest/guest_nice are already included in user/nice, so only the first
        # eight Linux CPU fields belong in the aggregate total.
        total = sum(values[:8])
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return total, idle

    def _memory(self) -> tuple[int, int, int | None]:
        values = {}
        for line in (self.proc_root / "meminfo").read_text().splitlines():
            key, separator, raw = line.partition(":")
            if separator:
                values[key] = int(raw.split()[0]) * 1024
        total = values["MemTotal"]
        available = values.get("MemAvailable")
        if available is None:
            available = sum(values.get(key, 0) for key in ("MemFree", "Buffers", "Cached"))
        used = min(total, max(0, total - available))
        swap = None
        if "SwapTotal" in values and "SwapFree" in values:
            swap = max(0, values["SwapTotal"] - values["SwapFree"])
        return used, total, swap

    def disks(self) -> tuple[DiskUsage, ...]:
        """Each block device once (#5212), under its shortest mount point.

        Only `/dev/` sources: a network or FUSE mount can hang a `statvfs`, and tmpfs and
        overlays are not disks; nor are loop devices, whose read-only images are always
        full. A device mounted several times (btrfs subvolumes, bind mounts) shares one
        filesystem, so it gets one bar. This stats every disk, so it may block on a stalled
        one: `sample` leaves it out, and the collector runs it on its own.

        Returns only a whole read: a mount table or a disk that cannot be read raises
        `OSError`, so the collector keeps the last figures and marks them stale rather
        than showing a list with that disk missing (the owner's pick on #5212).
        """
        table = (self.proc_root / "self" / "mounts").read_text()
        # Later lines mount over earlier ones, and `statvfs` on a path reads the topmost
        # mount there, so a path belongs to the device listed last for it.
        # Every source counts here, a tmpfs or FUSE mount on top included, so a covered
        # disk's path is dropped below rather than stat'ed through what covers it.
        on_path: dict[str, str] = {}
        for line in table.splitlines():
            fields = line.split()
            if len(fields) >= 2:
                on_path[_unescape_mount(fields[1])] = fields[0]
        mounts: dict[str, str] = {}
        for mount, device in on_path.items():
            if not device.startswith("/dev/") or device.startswith("/dev/loop"):
                continue
            if _skipped(mount):
                continue
            known = mounts.get(device)
            if known is None or (len(mount), mount) < (len(known), known):
                mounts[device] = mount
        disks = []
        for mount in sorted(mounts.values()):
            st = self._statvfs(mount)
            total = st.f_blocks * st.f_frsize
            if not total:
                continue
            used = (st.f_blocks - st.f_bfree) * st.f_frsize
            available = st.f_bavail * st.f_frsize
            disks.append(
                DiskUsage(
                    mount=mount, used_bytes=used, total_bytes=total, available_bytes=available
                )
            )
        names = _names([disk.mount for disk in disks])
        return tuple(dataclasses.replace(d, name=n) for d, n in zip(disks, names, strict=True))

    def sample(self) -> HostStats:
        total, idle = self._cpu_counters()
        cpu_pct = None
        if self._previous_cpu is not None:
            previous_total, previous_idle = self._previous_cpu
            total_delta = total - previous_total
            idle_delta = idle - previous_idle
            if total_delta > 0:
                cpu_pct = min(100.0, max(0.0, 100.0 * (total_delta - idle_delta) / total_delta))
        self._previous_cpu = (total, idle)

        memory_used, memory_total, swap_used = self._memory()
        memory_pct = 100.0 * memory_used / memory_total if memory_total else 0.0
        return HostStats(
            cpu_pct=cpu_pct,
            memory_pct=memory_pct,
            memory_used_bytes=memory_used,
            memory_total_bytes=memory_total,
            sampled_at=datetime.now(UTC),
            swap_used_bytes=swap_used,
        )
