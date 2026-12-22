"""HTTP caching policy for web assets."""

from __future__ import annotations

import os
from urllib.parse import parse_qs

from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope


def file_marks(directory: str) -> dict[str, tuple[int, int]]:
    """When each file directly in ``directory`` was written, and its size."""
    with os.scandir(directory) as entries:
        return {
            entry.name: ((stat := entry.stat()).st_mtime_ns, stat.st_size)
            for entry in entries
            if entry.is_file()
        }


class VersionedStaticFiles(StaticFiles):
    """Let a browser keep this deploy's own files; have it ask about every other one.

    A page names its scripts with ``?v=<version>``. Asking about each of about 50 files on
    every opening cost a phone some 0.5 s (#6046), so a file whose address carries the running
    version is kept without asking again.

    The checkout is updated before the web process restarts, so the old process can be asked
    for its version and find new bytes on disk. Kept, that mismatch would last. So a file is
    kept only while it is still the one that was there when ``version`` was worked out:
    ``marks`` is read before the version, and a file written since differs from it.
    """

    def __init__(self, *, directory: str, version: str, marks: dict[str, tuple[int, int]]) -> None:
        super().__init__(directory=directory)
        self._version = version
        self._marks = marks

    def _may_be_kept(self, path: str, scope: Scope) -> bool:
        # Files in subfolders are not part of the version, so they have no mark either.
        mark = self._marks.get(path)
        if mark is None:
            return False
        if parse_qs(scope["query_string"].decode("latin-1")).get("v") != [self._version]:
            return False
        try:
            stat = os.stat(os.path.join(str(self.directory), path))
        except OSError:
            return False
        return (stat.st_mtime_ns, stat.st_size) == mark

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable"
            if response.status_code in (200, 304) and self._may_be_kept(path, scope)
            else "public, no-cache"
        )
        if path.startswith("vendor/"):
            # A diagram frame has no origin of its own, so it loads modules with CORS (#3822).
            response.headers["Access-Control-Allow-Origin"] = "*"
        return response
