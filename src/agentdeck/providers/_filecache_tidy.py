"""Bound the shared transcript cache's folders, as a small program of its own (#6753).

A pass looks at every record of every parser version: 153,000 files on 30 Dec 2026, half a
second alone. Inside the web program each look gives up Python's lock and queues to get it
back, so beside one busy thread the same pass takes minutes and slows every page meanwhile.
Only the standard library is imported, so it starts at once.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def prune(cache_dir: Path, max_entries: int, max_bytes: int) -> None:
    """Keep one parser's newest records within its count and size."""
    records: list[tuple[int, int, Path]] = []
    for path in cache_dir.glob("*.pickle"):
        try:
            stat = path.stat()
        except OSError:
            continue
        records.append((stat.st_mtime_ns, stat.st_size, path))
    records.sort(reverse=True)
    total = 0
    for index, (_mtime_ns, size, path) in enumerate(records):
        total += size
        if index >= max_entries or total > max_bytes:
            try:
                path.unlink()
            except OSError:
                pass


def prune_versions(cache_dir: Path, max_dirs: int, max_root_bytes: int) -> None:
    """Bound parser-version directories across long-running deployments."""
    versions: list[tuple[int, int, Path]] = []
    if not cache_dir.is_dir():
        return
    for directory in cache_dir.parent.iterdir():
        if not directory.is_dir():
            continue
        try:
            mtime_ns = directory.stat().st_mtime_ns
            size = sum(path.stat().st_size for path in directory.glob("*.pickle") if path.is_file())
        except OSError:
            continue
        versions.append((mtime_ns, size, directory))
    versions.sort(reverse=True)
    total = 0
    for index, (_mtime_ns, size, directory) in enumerate(versions):
        total += size
        if directory == cache_dir:
            continue
        if index >= max_dirs or total > max_root_bytes:
            shutil.rmtree(directory, ignore_errors=True)


def main(argv: list[str]) -> None:
    """``<cache dir> <max entries> <max bytes> [<max version dirs> <max root bytes>]``"""
    cache_dir = Path(argv[0])
    prune(cache_dir, int(argv[1]), int(argv[2]))
    if len(argv) > 3:
        prune_versions(cache_dir, int(argv[3]), int(argv[4]))


if __name__ == "__main__":
    main(sys.argv[1:])
