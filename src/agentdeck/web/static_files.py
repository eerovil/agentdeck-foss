"""HTTP caching policy for web assets."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import parse_qs

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.staticfiles import NotModifiedResponse
from starlette.types import Scope

from .routes_files import _single_byte_range

# One ordered list for assembly and the version hash. A root travels with its pane.
PAGE_SCOPES: dict[str, str] = {
    "voice": ".voice-live",
    "processes": ".processes",
    "pollers": ".pollers",
    "voice_log": "body.voice-log-page",
    "local_file": "body.local-file-page",
    "accounts": ".accounts-index",
    "account": '.account-settings[aria-labelledby="account-title"]',
    "settings": '.account-settings[aria-labelledby="settings-title"]',
    "helpers": ".hu",
    "standin": "main:has(> #si-live)",
    "browser": ".browser-signin",
    "inbox": ".ib-main",
    "works": ".works-page .work-main",
    "messages": ".ms-page",
    "chats": ":is(main, .session-sidebar):has(> #chat-list)",
    "work": ".work-main[data-work-id]:not(.ms-page, [data-other-deck])",
    "chats_front": ":is(main, .session-sidebar):has(> #front-chats)",
}


def _rules(path: Path) -> str:
    rules = path.read_text(encoding="utf-8")
    if not rules.strip():
        raise ValueError(f"Empty stylesheet: {path}")
    return rules


def stylesheet(directory: Path) -> bytes:
    """Hold the complete sheet across a deploy, even if the next worker fails to start."""
    shared = _rules(directory / "app.css")
    parts = ["@layer shared, page;", "@layer shared {", shared, "}", "@layer page {"]
    for name, root in PAGE_SCOPES.items():
        rules = _rules(directory / "pages" / f"{name}.css")
        parts.extend((f"@scope ({root}) {{", rules, "}"))
    parts.append("}")
    return "\n".join(parts).encode()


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

    def __init__(
        self, *, directory: str, version: str, marks: dict[str, tuple[int, int]], css: bytes
    ) -> None:
        super().__init__(directory=directory)
        self._version = version
        self._marks = marks
        self._css = css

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

    def _stylesheet_response(self, scope: Scope) -> Response:
        request = Headers(scope=scope)
        etag = f'"{self._version}"'
        headers = {"ETag": etag, "Accept-Ranges": "bytes"}
        if self.is_not_modified(Headers(headers), request):
            return NotModifiedResponse(Headers(headers))
        data = self._css
        size = len(data)
        status = 200
        if request.get("if-range", etag) == etag:
            span = _single_byte_range(request.get("range"), size)
            if span is False:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            if span is not None:
                start, end = span
                headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
                data = data[start:end]
                status = 206
        headers["Content-Length"] = str(len(data))
        return Response(
            b"" if scope["method"] == "HEAD" else data,
            status_code=status,
            media_type="text/css",
            headers=headers,
        )

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path == "app.css" and scope["method"] in ("GET", "HEAD"):
            response = self._stylesheet_response(scope)
        else:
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
