"""The Usage page: what used the accounts' weeks, by project, kind of work and Work (#6996)."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ..usage_split import BUILDING, DAYS, KINDS, OTHER, Split
from ..work_tree import MAX_DEPTH, ancestors, parent_ref
from .deps import get_accounts, get_templates

router = APIRouter()

NO_CHAT, NO_WORK = "Not in any chat", "Work not recognised"
PARTS = ("Writing", "Reading new", "Rereading")
NAMED_PROJECTS = 3  # with a colour of their own; the rest share the fourth
SMALLEST_BOX, MOST_BOXES = 0.8, 22  # % of the shown use: under it a name has no room
EPIC_PREFIX = re.compile(r"^epic\s*[:—–-]\s*", re.I)  # the row says it is one
MAP_HEIGHT = 130.0  # against a width of 100


@dataclass(frozen=True)
class Group:
    """An epic with its Works, or a Work that is in none."""

    work: str
    project: str
    share: float
    works: list[tuple[str, float]]

    @property
    def epic(self) -> bool:
        return self.works[0][0] != self.work or len(self.works) > 1

    @property
    def anchor(self) -> str:
        return "work-" + self.work.replace("/", "-").replace("#", "-")


def rise(readings: Iterable[float], before: float | None) -> float:
    """How far a week meter rose. A fall of over 2 is a new week; a smaller one is rounding."""
    total, high = 0.0, before
    for value in readings:
        if high is None:
            high = value
        elif value < high - 2:
            total, high = total + value, value
        elif value > high:
            total, high = total + value - high, value
    return total


@dataclass(frozen=True)
class Period:
    """Whole clock hours, from ``first`` up to and without ``end``, in hours since 1970."""

    first: int
    end: int

    def day(self, hour: int) -> int:
        """Which 24 hours an hour is in, counted back from the end."""
        return (self.end - 1 - hour) // 24


def clock(hour: int) -> str:
    """An hour since 1970 as date fields and links write it, in this host's time."""
    return f"{datetime.fromtimestamp(hour * 3600):%Y-%m-%dT%H:%M}"


def period(when: float, days: int, start: str, end: str) -> Period:
    """The hours asked for, kept inside the week that was read; the last ``days`` when none are."""
    last = int(when // 3600) + 1
    week = last - DAYS * 24
    try:
        first, stop = (datetime.fromisoformat(text).timestamp() / 3600 for text in (start, end))
    except (ValueError, OverflowError, OSError):
        return Period(last - days * 24, last)
    first = min(max(int(first), week), last - 1)
    return Period(first, max(first + 1, min(-int(-stop // 1), last)))


def meter_rises(db, accounts: Iterable[str], over: Period) -> dict[tuple[str, int], float]:
    """Each account's rise in each day of the period, by ``(account, day)``; an account whose
    meter was never read is absent."""
    found = {}
    start, end = (datetime.fromtimestamp(h * 3600, UTC) for h in (over.first, over.end))
    for account in accounts:
        days: dict[int, list[float]] = defaultdict(list)
        for when, value in db.week_usage_since(account, start, end):
            if (hour := int(when.timestamp() // 3600)) < over.end:
                days[over.day(hour)].append(value)
        last = db.week_usage_before(account, start)
        for day in sorted(days, reverse=True):
            found[account, day] = rise(days[day], last)
            last = days[day][-1]
    return found


def scaled(
    rows: Iterable[Split], rises: Mapping[tuple[str, int], float], over: Period
) -> list[Split]:
    """The period's rows in % of one account's week: together they are what the meters rose."""
    rows = [row for row in rows if over.first <= row.hour < over.end]
    sums = Counter()
    for row in rows:
        sums[row.account, over.day(row.hour)] += sum(row.parts)
    found = [
        Split(account, over.first, "other", NO_CHAT, "", (value, 0.0, 0.0))
        for (account, day), value in rises.items()
        if value and not sums[account, day]
    ]
    for row in rows:
        day = over.day(row.hour)
        if total := sums[row.account, day]:
            scale = rises.get((row.account, day), 0.0) / total
            found.append(replace(row, parts=tuple(part * scale for part in row.parts)))
    return found


def titles_and_epics(issues, works: Iterable[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Each Work's title, and its top-most epic, from the deck's own issue cache."""
    records: dict[str, dict] = {}
    parents: dict[str, str] = {}
    ask = set(works)
    for _ in range(MAX_DEPTH):
        refs = [(name, int(number)) for name, number in (ref.split("#") for ref in ask)]
        found = issues.cached_issues(refs) if refs else {}
        read = {f"{name}#{number}".lower(): record for (name, number), record in found.items()}
        above = {ref: p.source_key for ref, record in read.items() if (p := parent_ref(record))}
        records |= read
        parents |= above
        ask = set(above.values()) - records.keys()
    epics = {work: (work, *ancestors(work, parents))[-1] for work in works}
    titles = {
        ref: EPIC_PREFIX.sub("", str(record.get("title") or "")) or ref
        for ref, record in records.items()
    }
    return titles, epics


def boxes(shares: Sequence[float], top: float, height: float) -> list[tuple[float, ...]]:
    """Boxes ``(left, top, width, height)``, as near to squares as they go, that fill a strip
    100 wide; ``shares`` are positive and biggest first."""
    x, y, w, h = 0.0, top, 100.0, height
    left, out = list(shares), []
    while left:
        scale, side = w * h / sum(left), min(w, h)
        count, best = 0, float("inf")
        for size in range(1, len(left) + 1):
            thick = sum(left[:size]) * scale / side
            sides = [share * scale / thick for share in left[:size]]
            worst = max(max(thick / long, long / thick) for long in sides)
            if worst > best:
                break
            count, best = size, worst
        row, left = left[:count], left[count:]
        thick, along = sum(row) * scale / side, 0.0
        for share in row:
            long = share * scale / thick
            out.append((x, y + along, thick, long) if w > h else (x + along, y, long, thick))
            along += long
        if w > h:
            x, w = x + thick, w - thick
        else:
            y, h = y + thick, h - thick
    return out


def biggest(rows: Iterable[Split]) -> list[str]:
    """The projects with a colour of their own."""
    by_project = Counter()
    for row in rows:
        by_project[row.project] += sum(row.parts)
    return [name for name, _ in by_project.most_common(NAMED_PROJECTS)]


def figures(
    period: Sequence[Split], epics: Mapping[str, str], named: list[str], project: str
) -> dict:
    """Everything the page shows, in % of the use shown."""
    shown = [row for row in period if not project or row.project == project]
    everything = sum(sum(row.parts) for row in period)
    used = sum(sum(row.parts) for row in shown)
    total = used or 1.0
    projects: dict[str, Counter] = defaultdict(Counter)
    for row in period:
        projects[row.project][row.kind if row.kind in KINDS else OTHER] += sum(row.parts)
    kinds, parts, loose, works = Counter(), Counter(), Counter(), Counter()
    homes: dict[str, Counter] = defaultdict(Counter)
    for row in shown:
        share = sum(row.parts) / total * 100
        kinds[row.kind if row.kind in KINDS else OTHER] += share
        for name, value in zip(PARTS, row.parts, strict=True):
            parts[name] += value / total * 100
        if row.work:
            works[row.work] += share
            homes[epics[row.work]][row.project] += share
        else:
            loose[NO_WORK if row.kind == BUILDING else row.kind] += share
    members: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for work, share in works.most_common():
        if share:
            members[epics[work]].append((work, share))
    groups = [
        Group(work, homes[work].most_common(1)[0][0], sum(share for _, share in inside), inside)
        for work, inside in members.items()
    ]
    groups.sort(key=lambda group: -group.share)
    big = [group for group in groups if group.share >= SMALLEST_BOX][:MOST_BOXES]
    small = groups[len(big) :]
    grey = [
        (sum(group.share for group in small), f"{sum(len(g.works) for g in small)} smaller Works"),
        (sum(loose.values()), "No Work: helpers, tests, other chats"),
    ]
    grey = [box for box in grey if box[0]]
    # The boxes that stand for many get a strip of their own under the named ones.
    line = MAP_HEIGHT * sum(group.share for group in big) / 100
    widest = max((sum(each.values()) for each in projects.values()), default=0.0) or 1.0
    return {
        "everything": everything,
        "part": used / everything * 100 if everything else 0.0,
        "projects": [
            (name, sum(each.values()) / everything * 100, [each[k] / widest * 100 for k in KINDS])
            for name, each in sorted(projects.items(), key=lambda item: -sum(item[1].values()))
            if sum(each.values()) > everything * 0.0005  # under that it would read 0.0
        ],
        "kinds": [(kind, kinds[kind]) for kind in KINDS],
        "parts": [(name, parts[name]) for name in PARTS],
        "named": named,
        "big": list(zip(big, boxes([group.share for group in big], 0.0, line), strict=True)),
        "grey": list(
            zip(grey, boxes([share for share, _ in grey], line, MAP_HEIGHT - line), strict=True)
        ),
        "loose": loose.most_common(),
    }


def _figures(request: Request, when: float, rows: list[Split], over: Period, project: str) -> dict:
    """Reads the database and the issue cache: call it in a worker thread."""
    app = request.app
    accounts = [account.key for account in get_accounts(request)]
    week = period(when, DAYS, "", "")
    rises = meter_rises(app.state.control_db, accounts, week)
    # Named from the whole week, so a colour stays with its project whatever is chosen.
    named = biggest(scaled(rows, rises, week))
    metered = {account for account, _ in rises}
    if over != week:
        rises = meter_rises(app.state.control_db, accounts, over)
    titles, epics = titles_and_epics(app.state.issues, {row.work for row in rows if row.work})
    return {
        "d": figures(scaled(rows, rises, over), epics, named, project),
        "titles": titles,
        "at": datetime.fromtimestamp(when, UTC).astimezone(),
        "even": len(metered) * 100 * (over.end - over.first) / (DAYS * 24),
        "left_out": sorted({r.account.split(":")[1] for r in rows if r.account not in metered}),
    }


async def _page(request: Request, template: str, reading, **more):
    asked = request.query_params
    days, project = 1 if asked.get("days") == "1" else DAYS, asked.get("project", "")
    when = reading[0] if reading else time.time()
    over = period(when, days, asked.get("from", ""), asked.get("to", ""))
    chosen = over != period(when, days, "", "")
    found = await asyncio.to_thread(_figures, request, *reading, over, project) if reading else {}
    context = {
        "days": 0 if chosen else days,
        "over": over,
        "clock": clock,
        "asks": f"from={clock(over.first)}&to={clock(over.end)}" if chosen else f"days={days}",
        "project": project,
        "kinds": KINDS,
    }
    return get_templates(request).TemplateResponse(request, template, context | found | more)


@router.get("/usage", response_class=HTMLResponse)
async def usage(request: Request) -> HTMLResponse:
    """At once: with the figures when they are at hand, else it asks for them itself."""
    return await _page(request, "usage.html", request.app.state.usage_split.kept())


@router.get("/partials/usage", response_class=HTMLResponse)
async def usage_figures(request: Request) -> HTMLResponse:
    reading = await request.app.state.usage_split.read()
    return await _page(request, "partials/usage_figures.html", reading, failed=reading is None)
