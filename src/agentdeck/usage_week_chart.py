"""The current week's usage, hour by hour, for the account page (#5167).

Every usage poll already lands in ``usage_history`` (minutes apart). This
turns the week meter's readings since the week began into one bar per hour: how
many % the meter rose that hour. Only the provider's own meter is read.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

WEEK = timedelta(days=7)
HOUR = timedelta(hours=1)

# The SVG's own units: one hour is BAR_STEP wide, so the drawing is 168 hours wide
# and the browser scales it to the section's width.
BAR_STEP = 4
CHART_HEIGHT = 100


@dataclass(frozen=True)
class HourBar:
    start: datetime  # local time
    used: float | None  # how many % the week meter rose this hour; None: no reading
    week_pct: float | None  # the week meter at the hour's last reading
    fell: tuple[float, float] | None  # the meter dropped this hour: (from, to)
    x: float
    height: float


@dataclass(frozen=True)
class DayMark:
    x: float  # the midnight line
    label: str
    label_x: float | None  # the day's midday, where its name goes; None: off the chart


@dataclass(frozen=True)
class WeekChart:
    start: datetime  # local time
    end: datetime
    known_start: bool  # False: no reset time known, so these are the last 7 days
    bars: list[HourBar]
    days: list[DayMark]
    peak: HourBar | None
    now_x: float
    line: str  # SVG points of the week meter, 0-100% over the chart's height
    bar_top: float  # the points per hour at the top of the bars' own scale
    line_top: float = 100.0  # the line's top: 100%, or 100% per account when summed
    # Even use (#5167, the owner's ask): SVG points of a line rising from 0% to 100%
    # by each reset, summed over the accounts; empty when a reset is not known.
    pace: str = ""
    width: int = 168 * BAR_STEP
    height: int = CHART_HEIGHT


def week_start(resets_at: datetime | None, now: datetime) -> tuple[datetime, bool]:
    """When the current week began: a week before its reset, else a week ago."""
    if resets_at is not None:
        if resets_at.tzinfo is None:
            resets_at = resets_at.replace(tzinfo=UTC)
        # A reset more than a week away is not this week's (as in usage_pace.py).
        if now < resets_at <= now + WEEK:
            return resets_at - WEEK, True
    return now - WEEK, False


def _floor_hour(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def week_chart(
    readings: Iterable[tuple[datetime, float]],
    start: datetime,
    now: datetime,
    *,
    known_start: bool = True,
) -> WeekChart:
    """One bar per hour from ``start``'s hour for seven days.

    An hour's bar is how many % the week meter rose between the readings that end
    in it: what the meter showed, not a claim about use. The history keeps only the
    number, not which limit it came from, so the chart never infers more (#5167,
    the owner's pick). The first reading is only the starting point. A fall is
    never counted: the hour is marked with it, and rises after it count from the
    new reading.
    """
    first_hour, slots = _slots(start)
    used: list[float | None] = [None] * slots
    last_pct: list[float | None] = [None] * slots
    fell: list[tuple[float, float] | None] = [None] * slots
    prev: float | None = None
    for fetched, pct in readings:
        if fetched < start or fetched > now:
            continue
        # A reading exactly at the window's end closes its last hour; the next
        # window takes it as its starting point, so nothing counts twice.
        index = min(int((fetched - first_hour) // HOUR), slots - 1)
        if not 0 <= index < slots:
            continue
        if prev is None:
            prev = pct
        if pct < prev:
            fell[index] = (fell[index] or (prev, pct))[0], pct
        rise = max(0.0, pct - prev)
        prev = pct
        used[index] = (used[index] or 0.0) + rise
        last_pct[index] = pct
    return _chart(used, last_pct, fell, start, now, known_start=known_start)


def _slots(start: datetime) -> tuple[datetime, int]:
    first_hour = _floor_hour(start.astimezone(UTC))
    return first_hour, 7 * 24 + (1 if first_hour < start else 0)


def summed_week_chart(
    series: Iterable[Iterable[tuple[datetime, float]]],
    start: datetime,
    now: datetime,
    *,
    before: Iterable[float | None] = (),
    resets: Iterable[datetime | None] = (),
) -> WeekChart:
    """Several accounts' week meters added up (#5167, the owner's ask): each hour's
    bar is every account's rise that hour, and the line is the meters' sum, its top
    100% per account that has a meter. ``before`` is each account's last reading
    before the window. A meter counts at its last reading until a new one: it only
    falls at its reset, so a silent account's last figure is still its best until
    its known reset, where it drops to 0%. With no earlier reading, an account joins
    the sum at its first reading: the line never shows a figure from before anything was read."""
    series = [list(readings) for readings in series]
    charts = [week_chart(readings, start, now) for readings in series]
    first_hour, slots = _slots(start)
    # A reset with no zone is UTC, as in week_start (#5412 helper check).
    resets = [
        r.replace(tzinfo=UTC) if r is not None and r.tzinfo is None else r
        for r in list(resets)[: len(charts)]
    ]
    resets += [None] * (len(charts) - len(resets))
    # The hour each account's meter turns over inside the window: a silent account's
    # held figure ends there, as its meter went back to 0% (#5412 helper check).
    turns = [None if r is None else start + (r - start) % WEEK for r in resets]
    turn_hour = [None if t is None else int((t - first_hour) // HOUR) for t in turns]
    # A reading at or after the reset within its hour is already the new week's.
    read_after = [
        t is not None
        and h is not None
        and any(t <= at < first_hour + (h + 1) * HOUR for at, _ in readings)
        for t, h, readings in zip(turns, turn_hour, series, strict=True)
    ]
    used: list[float | None] = [None] * slots
    total: list[float | None] = [None] * slots
    fell: list[tuple[float, float] | None] = [None] * slots
    held = list(before)[: len(charts)]
    held += [None] * (len(charts) - len(held))
    # Every account with a meter, in the window or just before it, sets the scale.
    meters = sum(
        1
        for h, c in zip(held, charts, strict=True)
        if h is not None or any(b.week_pct is not None for b in c.bars)
    )
    for i in range(slots):
        seen = False
        for n, chart in enumerate(charts):
            bar = chart.bars[i]
            if bar.used is not None:
                used[i] = (used[i] or 0.0) + bar.used
            if bar.week_pct is not None:
                held[n], seen = bar.week_pct, True
            if i == turn_hour[n] and held[n] is not None and not read_after[n]:
                held[n] = 0.0
            if bar.fell:
                # Every meter that fell this hour, as one drop of the sum.
                was = fell[i] or (0.0, 0.0)
                fell[i] = (was[0] + bar.fell[0], was[1] + bar.fell[1])
        if seen:
            total[i] = sum(h for h in held if h is not None)
    line_top = 100.0 * max(meters, 1)
    chart = _chart(used, total, fell, start, now, known_start=False, line_top=line_top)
    # Even use summed: each account with a meter rises from 0% to 100% by its own
    # reset and starts again there; only when every one of their resets is known.
    metered = [
        resets[n]
        for n, (h, c) in enumerate(zip(held, charts, strict=True))
        if h is not None or any(b.week_pct is not None for b in c.bars)
    ]
    if metered and all(r is not None for r in metered):
        chart = replace(chart, pace=_even_use(start, [r for r in metered if r], line_top))
    return chart


def _even_use(start: datetime, resets: list[datetime], line_top: float) -> str:
    """The summed even-use line over the week from ``start``: straight between the
    resets, dropping by 100% at each one."""
    first_hour, _ = _slots(start)

    def level(at: datetime) -> float:
        return sum(100 * (((at - r) % WEEK) / WEEK) for r in resets)

    def point(at: datetime, pct: float) -> str:
        x = round((at - first_hour) / HOUR * BAR_STEP, 2)
        return f"{x:g},{round(CHART_HEIGHT * (1 - min(pct, line_top) / line_top), 2):g}"

    # Where each account's week turns over inside this one; at ``start`` itself an
    # account begins at 0% and reaches 100% at the window's end.
    turns = [start + ((r - start) % WEEK) for r in resets]
    points = [point(start, level(start))]
    for at in sorted({t for t in turns if t > start}):
        points.append(point(at, level(at) + 100 * turns.count(at)))
        points.append(point(at, level(at)))
    points.append(point(start + WEEK, level(start + WEEK) + 100 * turns.count(start)))
    return " ".join(points)


def _chart(
    used: list[float | None],
    last_pct: list[float | None],
    fell: list[tuple[float, float] | None],
    start: datetime,
    now: datetime,
    *,
    known_start: bool,
    line_top: float = 100.0,
) -> WeekChart:
    first_hour, slots = _slots(start)
    top = max((u for u in used if u is not None), default=0.0)
    bar_top = max(top, 1.0)
    scale = CHART_HEIGHT / bar_top
    bars = [
        HourBar(
            # Each hour converted on its own, so a DST switch mid-week labels right.
            start=(first_hour + i * HOUR).astimezone(),
            used=used[i],
            week_pct=last_pct[i],
            fell=fell[i],
            x=i * BAR_STEP,
            height=round((used[i] or 0.0) * scale, 2),
        )
        for i in range(slots)
    ]
    days = []
    for bar in bars:
        local = bar.start.astimezone()
        if local.hour == 0:
            mid = bar.x + 12 * BAR_STEP
            days.append(
                DayMark(
                    x=bar.x,
                    label=local.strftime("%a %d"),
                    label_x=mid if mid <= slots * BAR_STEP else None,
                )
            )
    peak = max((b for b in bars if b.used), key=lambda b: b.used or 0.0, default=None)
    now_x = round((now - first_hour) / HOUR * BAR_STEP, 2)
    line = " ".join(
        f"{b.x + BAR_STEP / 2:g},"
        f"{round(CHART_HEIGHT * (1 - min(b.week_pct, line_top) / line_top), 2):g}"
        for b in bars
        if b.week_pct is not None
    )
    return WeekChart(
        start=start.astimezone(),
        end=(start + WEEK).astimezone(),
        known_start=known_start,
        bars=bars,
        days=days,
        peak=peak,
        now_x=min(now_x, slots * BAR_STEP),
        bar_top=bar_top,
        line_top=line_top,
        line=line,
        pace=_even_use(start, [start], line_top) if known_start else "",
        width=slots * BAR_STEP,
    )
