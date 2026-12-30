"""What the voice conversation's quick talker knows beforehand (#5767): short lines from the
deck's own read routes. Each source says whether it answered, apart from how many rows it
gave: only one that answered, complete, with no rows may be told as "nothing"."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

#: The front-page sections told besides the Works that wait for the owner.
RUNNING = ("active", "waiting", "live")
MAX_WAITING = 10
MAX_RUNNING = 15
MAX_MERGED = 25
MERGED_HOURS = 12
WAITING_HOURS = 72
NOT_KNOWN = "NOT KNOWN now: say so or ask the deck chat, never that there is nothing"


class Facts(NamedTuple):
    lines: tuple[str, ...] = ()
    #: The sources that answered, complete.
    known: frozenset[str] = frozenset()
    #: What an answer may rest on, as (source, row): each waiting question, running Work and
    #: merge, without the running Works' status, which changes all the time.
    rows: frozenset[tuple[str, str]] = frozenset()


class Merges:
    """The merges read so far. Reading twelve hours of notices takes the deck seconds, so only
    the first read asks for them all, and later ones for the notices that came since."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.upto: datetime | None = None  # everything before this is read

    async def read(self, get: Callable[..., Awaitable[dict | None]]) -> tuple[list[dict], bool]:
        """The merges of the last hours, oldest first, and whether they are all there."""
        now = datetime.now(UTC)
        oldest = now - timedelta(hours=MERGED_HOURS)
        since = max(oldest, self.upto or oldest)
        report = await get(
            "/api/activity", since=since.isoformat(), merged_since=oldest.isoformat()
        )
        for row in (report or {}).get("merged_pull_requests") or []:
            self.rows[row["ref"]] = row
        self.rows = {
            ref: row
            for ref, row in self.rows.items()
            if not row.get("merged_at") or datetime.fromisoformat(row["merged_at"]) >= oldest
        }
        # The report names what it could not read; any of these and it is no whole account.
        whole = report is not None and not any(
            report.get(gap) for gap in ("unreadable_streams", "status_log", "webhook_streams")
        )
        if whole:
            self.upto = now
        return sorted(self.rows.values(), key=lambda row: str(row.get("merged_at") or "")), whole


def clip(text: Any, size: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= size else flat[: size - 1] + "…"


async def read(
    get: Callable[..., Awaitable[dict | None]], complete: Callable[[], bool], merges: Merges
) -> Facts:
    """The facts now. ``get(path, **query)`` is one of the deck's read routes, None when it
    failed; ``complete`` whether the Works it holds are all read; ``merges`` what earlier
    reads found."""
    needs, people, (merged, merges_whole) = await asyncio.gather(
        get("/api/works/needs-you", finish=0, max_age_hours=WAITING_HOURS),
        get("/api/works/population"),
        merges.read(get),
    )
    whole = complete()
    lines: list[str] = []
    known: set[str] = set()

    def head(name: str, what: str, answered: bool, count: int, more: str = "") -> None:
        if answered:
            known.add(name)
        state = f"known and complete, {count}{more}" if answered else NOT_KNOWN
        lines.append(f"{what}: {state}")

    waiting = (needs or {}).get("works") or []
    older = (needs or {}).get("older") or 0
    head(
        "waiting",
        "WAITING FOR THE OWNER",
        bool(needs and needs.get("ready") and whole),
        len(waiting) + older,
        f", {older} of them older than three days and not listed" if older else "",
    )
    told = waiting[:MAX_WAITING]
    for work, details in zip(
        told, await asyncio.gather(*(_details(get, work["ref"]) for work in told)), strict=True
    ):
        lines.append(f"- {work['ref']} {work['title']}: {clip(_asks(work), 250)}")
        lines.extend(f"- {work['ref']} {line}" for line in details)
    lines.extend(f"- {work['ref']} {clip(work['title'], 100)}" for work in waiting[MAX_WAITING:])
    rows = {("waiting", line) for line in lines if line.startswith("- ")}
    rows.update(("asks", f"{w['ref']}: {clip(_asks(w), 250)}") for w in waiting)

    running = [w for w in (people or {}).get("works") or [] if w["section"] in RUNNING]
    head("running", "RUNNING", bool(people and people.get("ready") and whole), len(running))
    shown: dict[str, int] = {}
    for work in running:
        shown[work["headline"]] = shown.get(work["headline"], 0) + 1
        if shown[work["headline"]] <= MAX_RUNNING:
            ref = work["work_id"].removeprefix("github_issue:")
            lines.append(
                f"- {work['headline']}: {ref} {clip(work['title'], 100)} {clip(work['line'], 120)}"
            )
    for headline, count in shown.items():
        if count > MAX_RUNNING:
            lines.append(f"- {headline}: {count - MAX_RUNNING} more, not listed")

    head(
        "merged",
        # A merge whose notice GitHub never delivered is not in the report, nor named.
        f"MERGED IN THE LAST {MERGED_HOURS} HOURS, THAT THE DECK SAW",
        merges_whole,
        len(merged),
        f", the newest {MAX_MERGED} listed" if len(merged) > MAX_MERGED else "",
    )
    lines.extend(
        f"- {row['ref']} {clip(row['title'], 100)} {str(row.get('merged_at') or '')[11:16]} UTC"
        for row in merged[-MAX_MERGED:]
    )
    rows.update(("running", f"{work['work_id']} {work['title']}") for work in running)
    rows.update(("merged", f"{row['ref']} {row['title']}") for row in merged)
    rows.update(("waiting", f"older {n}") for n in range(older))
    return Facts(tuple(lines), frozenset(known), frozenset(rows))


def _asks(work: dict) -> str:
    return work.get("question") or work.get("waits_for") or ""  # such as "Ready for merge"


async def _details(get: Callable[..., Awaitable[dict | None]], ref: str) -> list[str]:
    owner, _, rest = ref.partition("/")
    repo, _, number = rest.partition("#")
    work = await get(f"/api/works/{owner}/{repo}/{number}")
    if work is None:
        return ["its details are not known now"]
    summary = work.get("summary") or {}
    lines = [
        f"{what}: {clip(summary.get(part), 350)}"
        for part, what in (("background", "what it is"), ("problem", "problem"))
        if summary.get(part)
    ]
    if work.get("questions"):
        asked = [question.get("question") for question in work["questions"]]
        lines.append("asks: " + clip(json.dumps(asked, ensure_ascii=False), 900))
    return lines


def changes(facts: Facts, told: frozenset[str] | None) -> str:
    """What the talker, who holds the lines ``told`` (None: nothing yet), must hear."""
    if not facts.lines:
        return f"[FACTS]\nAll facts: {NOT_KNOWN}."
    if told is None:
        return "[FACTS]\n" + "\n".join(facts.lines)
    parts = []
    if gone := sorted(told - set(facts.lines)):
        parts.append("[FACTS no longer true]\n" + "\n".join(gone))
    if new := [line for line in facts.lines if line not in told]:
        parts.append("[FACTS changed or new]\n" + "\n".join(new))
    return "\n\n".join(parts)
