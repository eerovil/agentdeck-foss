"""Private, immutable uploads. Publish, take in, repeat and collect under the same lock."""

from __future__ import annotations

import asyncio
import fcntl
import filecmp
import hashlib
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException, Request

from ...config import InjectConfig
from ...core import records
from ...core.door import Door
from ...images import sniff_suffix
from ..uploads import _safe_file_name


def folder(door: Door) -> Path:
    return door.database.parent / ".chat-uploads" / door.database.name


@contextmanager
def protected(door: Door):
    base = folder(door)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (base / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield base


def location(door: Door, id: str) -> Path:
    return folder(door) / hashlib.sha256(id.encode()).hexdigest()


def publish(door: Door, id: str, temp: Path) -> None:
    with protected(door):
        dest = location(door, id)
        if dest.exists():
            old = dest / temp.name
            if not old.is_file() or not filecmp.cmp(temp, old, shallow=False):
                raise HTTPException(409)
            old.touch()
        else:
            temp.parent.rename(dest)


async def upload(request: Request, door: Door, id: str, name: str, limit: int):
    base = folder(door)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix=".part-") as work:
        path = Path(work) / _safe_file_name(name)
        size = 0
        with path.open("wb") as target:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413)
                await asyncio.to_thread(target.write, chunk)
        await asyncio.to_thread(publish, door, id, path)
        return {"id": id, "name": path.name}


def prepare(door: Door, ids: list[str], config: InjectConfig, text: str):
    images, files = [], []
    total = pictures = 0
    for id in ids:
        (path,) = location(door, id).iterdir()
        size = path.stat().st_size
        total += size
        if size > config.max_file_bytes or total > config.max_file_total_bytes:
            raise ValueError
        with path.open("rb") as file:
            if (
                size <= config.max_image_bytes
                and len(images) < config.max_images
                and pictures + size <= config.max_image_total_bytes
                and sniff_suffix(file.read(32))
            ):
                images.append(path)
                pictures += size
        files.append(path)
    if files:
        text = (text + "\n\n" if text else "") + "Attached files:\n" + "\n".join(map(str, files))
    return text, images, files


def clean(door: Door, now: float) -> None:
    if not folder(door).exists():
        return
    with protected(door) as base:
        used = set()
        for row in records.sends(door.saver, "files IS NOT NULL"):
            used.update(Path(path).parent for path in row.paths[1])
        for child in base.iterdir():
            if child in used or not child.is_dir():
                continue
            if (
                max((p.stat().st_mtime for p in child.iterdir()), default=child.stat().st_mtime)
                < now - 14 * 86400
            ):
                shutil.rmtree(child)
