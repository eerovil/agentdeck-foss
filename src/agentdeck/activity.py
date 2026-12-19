"""What happened since a time (#4829): merged pull requests, closed issues, new Works, and
Works that started needing the owner, with titles, read only from this host.

"What was done overnight" used to cost the deck chat a ``git log`` and several ``gh search``
calls across owners. Everything it needs is already here: the raw webhook streams
(``github_webhook_log.py``) carry each merge and close with its title, and the Work status
log (``work_status_log.py``) carries each Work's first sighting and every move into Needs you.

The streams are at-most-once (``webhook_tailer.py``): a delivery GitHub dropped is missing
here too, so this is a summary to answer from, not a ledger.
"""

from __future__ import annotations

import gzip
import json
import logging
import zlib
from base64 import b64decode
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any

from .work import WorkRef
from .work_status_log import NEEDS_YOU, StatusPoint

logger = logging.getLogger(__name__)

#: The furthest back a read may start: older archives are whole gzip files to unpack.
MAX_LOOKBACK = timedelta(days=7)
#: ``received_at`` is stamped before the append's lock, so neighbouring lines can be out of
#: order by a little; the seek starts this much earlier and the payload's own time decides.
SEEK_SLACK = timedelta(minutes=10)
#: Below this many bytes the seek stops halving and reads on.
SEEK_FLOOR = 64 * 1024
#: A Work whose issue closed waits only for Finish; the owner does not want those told (#4823).
FINISH_ONLY = "issue_closed"
_EVENTS = (b'"event":"pull_request"', b'"event":"issues"')


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _received_at(line: bytes) -> datetime | None:
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return _parse_time(record.get("received_at")) if isinstance(record, dict) else None


def _seek(handle: IO[bytes], size: int, since: datetime) -> int:
    """A byte offset at or before the first line received after ``since``."""
    lo, hi = 0, size
    while hi - lo > SEEK_FLOOR:
        mid = (lo + hi) // 2
        handle.seek(mid)
        handle.readline()  # the rest of a line cut in the middle
        stamp = _received_at(handle.readline())
        if stamp is not None and stamp < since:
            lo = mid
        else:
            hi = mid
    return lo


def _lines(handle: IO[bytes], start: int) -> Iterator[bytes]:
    handle.seek(start)
    if start:
        handle.readline()
    # Not ``yield from``: closing this generator early would close the file with it.
    for line in handle:  # noqa: UP028
        yield line


def _first_stamp(lines: Iterable[bytes]) -> datetime | None:
    for line in lines:
        if line.strip():
            return _received_at(line)
    return None


def stream_lines(live: Path, since: datetime, failed: list[str] | None = None) -> Iterator[bytes]:
    """The lines of one repository's stream received after about ``since``.

    The live file is seeked into by halving; archives (``<repo>.jsonl.N.gz``, 1 newest) are
    read when the live file starts after ``since``, or says nothing of when it starts (empty
    just after a rotation, or a first line that does not parse), stopping at the first that
    starts before it. An archive that will not unpack is named in ``failed`` and skipped, so
    the rest is still read and the gap is still told.
    """
    start = since - SEEK_SLACK
    try:
        with live.open("rb") as handle:
            size = live.stat().st_size
            first = _first_stamp(_lines(handle, 0))
            if first is None or first > start:
                yield from _archived(live, start, failed)
            yield from _lines(handle, _seek(handle, size, start))
    except FileNotFoundError:
        yield from _archived(live, start, failed)


#: What a damaged gzip file raises: a bad header or short file is ``OSError``/``EOFError``,
#: corrupt compressed data is ``zlib.error``, which is neither.
_GZIP_ERRORS = (OSError, EOFError, zlib.error)


def _archived(live: Path, start: datetime, failed: list[str] | None) -> Iterator[bytes]:
    needed: list[Path] = []
    index = 1
    while True:
        path = live.with_name(f"{live.name}.{index}.gz")
        if not path.exists():
            break
        needed.append(path)
        try:
            with gzip.open(path, "rb") as handle:
                first = _first_stamp(handle)
        except _GZIP_ERRORS:
            break  # read below, where its failure is told
        if first is None or first <= start:
            break
        index += 1
    for path in reversed(needed):
        try:
            with gzip.open(path, "rb") as handle:
                yield from handle
        except _GZIP_ERRORS as exc:
            logger.warning("activity: archive %s unreadable: %s", path, exc)
            if failed is not None:
                failed.append(f"{path.parent.name}/{path.name}")


def streams(root: Path, repo: str = "") -> list[Path]:
    """Every live stream under ``root``, or the one ``repo`` names (case-insensitively)."""
    wanted = repo.strip().lower()
    found = []
    for path in sorted(root.glob("*/*.jsonl")):
        name = f"{path.parent.name}/{path.stem}"
        if not wanted or name.lower() == wanted:
            found.append(path)
    return found


@dataclass
class GitHubActivity:
    merged: dict[tuple[str, int], dict] = field(default_factory=dict)
    # (repository, number) -> (the payload's updated_at, closed?, row)
    issues: dict[tuple[str, int], tuple[str, bool, dict]] = field(default_factory=dict)
    titles: dict[tuple[str, int], str] = field(default_factory=dict)
    unreadable: list[str] = field(default_factory=list)


def _payload(line: bytes) -> tuple[str, str, dict] | None:
    if not any(marker in line for marker in _EVENTS):
        return None
    try:
        record = json.loads(line)
        body = json.loads(b64decode(str(record.get("raw_body_base64", ""))))
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict) or not isinstance(body, dict):
        return None
    return str(record.get("event") or ""), str(record.get("received_at") or ""), body


def read_github(
    root: Path, since: datetime, repo: str = "", merged_since: datetime | None = None
) -> GitHubActivity:
    """Merges and closes after ``since`` from the webhook streams, and every title seen. With
    ``merged_since``, a merge after that counts in every notice received after ``since``."""
    found = GitHubActivity()
    for live in streams(root, repo):
        try:
            for line in stream_lines(live, since, found.unreadable):
                parsed = _payload(line)
                if parsed is not None:
                    _apply(found, since, merged_since or since, *parsed)
        except OSError as exc:
            logger.warning("activity: stream %s unreadable: %s", live, exc)
            found.unreadable.append(f"{live.parent.name}/{live.stem}")
    return found


def _apply(
    found: GitHubActivity,
    since: datetime,
    merged_since: datetime,
    event: str,
    received: str,
    body: dict,
) -> None:
    repository = body.get("repository")
    name = repository.get("full_name") if isinstance(repository, dict) else None
    if not isinstance(name, str):
        return
    name = name.lower()
    action = body.get("action")
    if event == "pull_request":
        pull = body.get("pull_request")
        if not isinstance(pull, dict) or not isinstance(pull.get("number"), int):
            return
        key = (name, pull["number"])
        merged_at = _parse_time(pull.get("merged_at"))
        if action == "closed" and pull.get("merged") and merged_at and merged_at >= merged_since:
            found.merged[key] = {
                "ref": f"{name}#{pull['number']}",
                "title": str(pull.get("title") or ""),
                "url": str(pull.get("html_url") or ""),
                "merged_at": merged_at.isoformat(),
                "author": str((pull.get("user") or {}).get("login") or ""),
            }
        return
    issue = body.get("issue")
    if event != "issues" or not isinstance(issue, dict) or not isinstance(issue.get("number"), int):
        return
    key = (name, issue["number"])
    if issue.get("title"):
        found.titles[key] = str(issue["title"])
    if action not in ("closed", "reopened"):
        return
    # Deliveries can arrive out of order: the payload's own time decides (webhook_tailer).
    stamp = str(issue.get("updated_at") or issue.get("closed_at") or received)
    held = found.issues.get(key)
    if held is not None and held[0] > stamp:
        return
    closed_at = _parse_time(issue.get("closed_at"))
    closed = action == "closed" and closed_at is not None and closed_at >= since
    row = {
        "ref": f"{name}#{issue['number']}",
        "title": str(issue.get("title") or ""),
        "url": str(issue.get("html_url") or ""),
        "closed_at": closed_at.isoformat() if closed_at else "",
        "reason": str(issue.get("state_reason") or ""),
    }
    found.issues[key] = (stamp, closed, row)


def is_activity(point: StatusPoint) -> bool:
    """A status-log row this report tells: a Work's first sighting, or a new need of the owner."""
    if not point.prev_section:
        return True
    return (
        point.section == NEEDS_YOU
        and point.category != FINISH_ONLY
        and (point.prev_section != NEEDS_YOU or point.prev_category != point.category)
    )


def report(
    since: datetime,
    until: datetime,
    github: GitHubActivity,
    points: Iterable[StatusPoint],
    *,
    titles: Mapping[str, str],
    needs_you_now: Iterable[str] | None,
    repo: str = "",
) -> dict[str, Any]:
    """The answer of ``GET /api/activity``: four lists, oldest first, each with titles.

    ``titles`` are the overview's, by Work id; a Work it does not list takes its issue's
    title from the streams. ``needs_you_now`` are the Work ids in Needs you at this moment, or
    None when the deck cannot tell yet (its first scans still running): then every
    ``still_needs_you`` is None rather than a false that reads as handled.
    """
    wanted = repo.strip().lower()
    now_needing = None if needs_you_now is None else set(needs_you_now)
    new_works: dict[str, dict] = {}
    needed: dict[str, dict] = {}
    for point in points:
        ref = WorkRef.from_work_id(point.work_id)
        if ref is None or (wanted and ref.repository != wanted) or not is_activity(point):
            continue
        title = titles.get(point.work_id) or github.titles.get((ref.repository, ref.number), "")
        if not point.prev_section:
            new_works.setdefault(
                point.work_id, {"ref": ref.source_key, "title": title, "at": point.at.isoformat()}
            )
        if point.section == NEEDS_YOU and point.category != FINISH_ONLY:
            needed[point.work_id] = {
                "ref": ref.source_key,
                "title": title,
                "at": point.at.isoformat(),
                "waits_for": point.headline,
                "still_needs_you": None if now_needing is None else point.work_id in now_needing,
            }
    closed = [row for _at, is_closed, row in github.issues.values() if is_closed]
    found: dict[str, Any] = {
        "since": since.isoformat(),
        "until": until.isoformat(),
        "merged_pull_requests": sorted(github.merged.values(), key=lambda r: r["merged_at"]),
        "closed_issues": sorted(closed, key=lambda r: r["closed_at"]),
        "new_works": sorted(new_works.values(), key=lambda r: r["at"]),
        "needed_you": sorted(needed.values(), key=lambda r: r["at"]),
    }
    if github.unreadable:
        found["unreadable_streams"] = github.unreadable
    return found


def with_caveats(
    body: dict[str, Any], *, status_log: str = "", streams_off: bool = False, ready: bool = True
) -> dict[str, Any]:
    """``body`` with what could not be read named, so a gap never reads as a quiet night:
    ``status_log`` is ``"unreadable"`` or ``"partial"`` (only the newest rows kept), and
    ``ready`` false while the deck's first scans run and today's Needs you is not known."""
    if not ready:
        body["ready"] = False
    if status_log:
        body["status_log"] = status_log
    if streams_off:
        body["webhook_streams"] = "off"
    return body
