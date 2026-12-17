"""The current week's usage, hour by hour, for the account page (#5167).

Every usage poll already lands in ``usage_history`` (minutes apart). This
turns the week meter's readings since the week began into one bar per hour: how
many % the meter rose that hour. Only the provider's own meter is read.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise

WEEK = timedelta(days=7)
HOUR = timedelta(hours=1)

# The SVG's own units: one hour is BAR_STEP wide, so the drawing is 168 hours wide
# and the browser scales it to the section's width.
BAR_STEP = 4
CHART_HEIGHT = 100

# A week meter's reading can come a little before or after the reset time the
# provider names, so a fall this near to it is that reset (#5710).
RESET_EARLY = timedelta(minutes=2)
RESET_LATE = timedelta(minutes=15)
# How long before a window its first week can have begun.
ZEROED_LOOKBACK = WEEK + RESET_LATE

Reading = tuple[datetime, float]
# A drawn line: (x, %), left to right; the same x twice is a straight drop or step.
Line = list[tuple[float, float]]


@dataclass(frozen=True)
class HourBar:
    start: datetime  # local time
    used: float | None  # how many % the week meter rose this hour; None: no reading
    week_pct: float | None  # the week meter at the hour's last reading
    fell: tuple[float, float] | None  # the meter dropped this hour: (from, to)
    x: float
    height: float
    fell_x: float = 0.0  # where in the hour it dropped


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
    # SVG paths of the area between the two lines (#5710, the owner's ask): ``over``
    # where more is used than even use, ``under`` where less.
    over: str = ""
    under: str = ""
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


def week_starts(
    reset: datetime | None, zeroed: Sequence[datetime], since: datetime, today: datetime
) -> list[datetime] | None:
    """When each of an account's weeks began, oldest first, back to the one running at
    ``since``; ``None`` with no reset time (#5710).

    The history keeps no reset times, so they are read back from the newest one and the
    moments the meter went to zero (``zeroed``, oldest first). A week before a known start
    there was a reset, unless the meter went to zero in between with none there: then the
    provider moved the reset (Codex does), and the week began at that zero. A zero with the
    usual reset still in place a week back did not move it (Claude's early resets).
    """
    if reset is None:
        return None
    reset, since, today = _utc(reset), _utc(since), _utc(today)

    def seen(at: datetime, early: timedelta) -> datetime | None:
        return next((z for z in zeroed if -early <= z - at <= RESET_LATE), None)

    # ``current`` is when the week was due to begin, ``starts`` when the meter showed it.
    # Counting back from the second would carry a late poll over to the week before.
    current = today - (today - reset) % WEEK
    early = RESET_EARLY
    starts = []
    while True:
        starts.append(seen(current, early) or current)
        if starts[-1] <= since:
            return starts[::-1]
        before = current - WEEK
        between = [z for z in zeroed if before + RESET_LATE < z < current - early]
        if between and seen(before, early) is None:
            # A moved reset is known only by its zero, which a poll may have seen late: the
            # resets a week apart from it can have been seen that much earlier.
            before, early = between[-1], RESET_LATE
        current = before


def _utc(value: datetime) -> datetime:
    """A time with no zone is UTC (#5412 helper check)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


@dataclass
class _Meter:
    """One account's week meter over the window: its figure after each change."""

    steps: list[Reading]
    starts: list[datetime] | None  # when its weeks began; None: not known
    even_from: datetime | None = None  # its even use counts from here, else from its first figure
    times: list[datetime] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.times = [at for at, _ in self.steps]

    def level(self, at: datetime, after: bool) -> float | None:
        """The meter's figure at ``at``: after what happened then, or just before it."""
        i = (bisect_right if after else bisect_left)(self.times, at)
        return self.steps[i - 1][1] if i else None

    def even(self, at: datetime, after: bool) -> float | None:
        """The same for even use: 0% where the week began, 100% a week later."""
        joined = self.even_from or self.times[0]
        if at < joined or (at == joined and not after):
            return None
        i = (bisect_right if after else bisect_left)(self.starts or [], at)
        return min(100.0, (at - self.starts[i - 1]) / WEEK * 100) if self.starts and i else 0.0


def _meter(
    readings: list[Reading],
    held: float | None,
    starts: list[datetime] | None,
    start: datetime,
    end: datetime,
) -> _Meter:
    """``held`` is the last figure from before the window. A meter only falls at its reset,
    so a silent account's figure stands until then, and goes to 0% there (#5412)."""
    steps = ([(start, held)] if held is not None else []) + readings
    for began in starts or []:
        if not start <= began <= end:
            continue
        # A reading taken at the reset itself is the new week's already.
        i = bisect_left(readings, began, key=lambda r: r[0])
        was = readings[i - 1][1] if i else held
        # Read right after the reset and not lower: the meter did not start over there.
        stayed = i < len(readings) and readings[i][0] - began <= RESET_LATE
        if was is None or (stayed and readings[i][1] >= was):
            continue
        at = bisect_left(steps, began, key=lambda r: r[0])
        steps.insert(at + (at == 0 and held is not None), (began, 0.0))
    return _Meter(steps, starts)


def week_chart(
    readings: Iterable[Reading],
    start: datetime,
    now: datetime,
    *,
    known_start: bool = True,
    reset: datetime | None = None,
    zeroed: Sequence[datetime] = (),
    today: datetime | None = None,
) -> WeekChart:
    """One bar per hour from ``start``'s hour for seven days.

    An hour's bar is how many % the week meter rose between the readings that end
    in it: what the meter showed, not a claim about use. The history keeps only the
    number, not which limit it came from, so the chart never infers more (#5167,
    the owner's pick). The first reading is only the starting point. A fall is
    never counted: the hour is marked with it, and rises after it count from the
    new reading. ``reset``, ``zeroed`` and ``today`` are as in ``summed_week_chart``; the
    dashed line runs on to the week's end.
    """
    readings = _within(readings, start, now)
    used, fell = _hours(readings, start)
    starts = None
    if known_start:
        found = week_starts(reset, zeroed, start, today or now) or [start]
        # The week this chart begins with starts at its edge, not minutes inside it.
        starts = [start if abs(at - start) <= RESET_LATE else at for at in found]
    meter = _meter(readings, None, starts, start, now) if readings else None
    if meter is None and starts:
        meter = _Meter([], starts)
    if meter is not None:
        meter.even_from = start
    return _chart([meter] if meter else [], used, fell, start, now, known_start=known_start)


def _within(readings: Iterable[Reading], start: datetime, now: datetime) -> list[Reading]:
    return [(at, pct) for at, pct in readings if start <= at <= now]


def _slots(start: datetime) -> tuple[datetime, int]:
    first_hour = _floor_hour(start.astimezone(UTC))
    return first_hour, 7 * 24 + (1 if first_hour < start else 0)


Fall = tuple[float, float, datetime]  # from, to, when


def _hours(
    readings: list[Reading], start: datetime
) -> tuple[list[float | None], list[Fall | None]]:
    """How much the meter rose in each hour, and the drop in it, if any."""
    first_hour, slots = _slots(start)
    used: list[float | None] = [None] * slots
    fell: list[Fall | None] = [None] * slots
    prev: float | None = None
    for fetched, pct in readings:
        # A reading exactly at the window's end closes its last hour; the next
        # window takes it as its starting point, so nothing counts twice.
        index = min(int((fetched - first_hour) // HOUR), slots - 1)
        if prev is None:
            prev = pct
        if pct < prev:
            fell[index] = ((fell[index] or (prev,))[0], pct, fetched)
        used[index] = (used[index] or 0.0) + max(0.0, pct - prev)
        prev = pct
    return used, fell


def summed_week_chart(
    series: Iterable[Iterable[Reading]],
    start: datetime,
    now: datetime,
    *,
    before: Iterable[float | None] = (),
    resets: Iterable[datetime | None] = (),
    zeroed: Iterable[Sequence[datetime]] = (),
    today: datetime | None = None,
) -> WeekChart:
    """Several accounts' week meters added up (#5167, the owner's ask): each hour's
    bar is every account's rise that hour, and the line is the meters' sum, its top
    100% per account that has a meter. ``before`` is each account's last reading
    before the window. A meter counts at its last reading until a new one: it only
    falls at its reset, so a silent account's last figure is still its best until
    its known reset, where it drops to 0%. With no earlier reading, an account joins
    both lines at its first reading: neither shows a figure from before anything was read.

    ``resets`` is each account's newest known reset time, ``zeroed`` the times its meter
    went to zero since a week before the window, and ``today`` the real time when the
    window is an older one (#5710)."""
    series = [_within(readings, start, now) for readings in series]

    def each(values: Iterable) -> list:
        values = list(values)[: len(series)]
        return values + [None] * (len(series) - len(values))

    meters = []
    _, slots = _slots(start)
    used: list[float | None] = [None] * slots
    fell: list[Fall | None] = [None] * slots
    for readings, held, reset, zeros in zip(
        series, each(before), each(resets), each(zeroed), strict=True
    ):
        rose, dropped = _hours(readings, start)
        for i in range(slots):
            if rose[i] is not None:
                used[i] = (used[i] or 0.0) + rose[i]
            if dropped[i]:
                # Every meter that fell this hour, as one drop of the sum.
                was = fell[i] or (0.0, 0.0)
                fell[i] = (was[0] + dropped[i][0], was[1] + dropped[i][1], dropped[i][2])
        # Every account with a meter, in the window or just before it, sets the scale.
        if readings or held is not None:
            starts = week_starts(reset, zeros or (), start, today or now)
            meters.append(_meter(readings, held, starts, start, now))
    line_top = 100.0 * max(len(meters), 1)
    return _chart(meters, used, fell, start, now, known_start=False, line_top=line_top)


def _sum(values: Iterable[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def _chart(
    meters: list[_Meter],
    used: list[float | None],
    fell: list[Fall | None],
    start: datetime,
    now: datetime,
    *,
    known_start: bool,
    line_top: float = 100.0,
) -> WeekChart:
    first_hour, slots = _slots(start)

    def x(at: datetime) -> float:
        return round((at - first_hour) / HOUR * BAR_STEP, 2)

    def level(at: datetime, after: bool) -> float | None:
        return _sum(m.level(at, after) for m in meters)

    def even(at: datetime, after: bool) -> float | None:
        return _sum(m.even(at, after) for m in meters)

    # The line has a point at each hour's end, and both ends of everything sudden (a drop, a
    # reset, an account's first figure) at its own moment. An hour with no reading has none.
    tail = max((m.times[-1] for m in meters if m.times), default=start)
    week_pct: list[float | None] = [None] * slots
    use: Line = []
    sudden = {m.times[0] for m in meters if m.times}
    for m in meters:
        sudden |= {at for (_, was), (at, pct) in pairwise(m.steps) if pct < was}
        sudden |= {at for at in m.starts or [] if m.times and m.times[0] <= at <= tail}
    ends = set()
    for i, rise in enumerate(used):
        if rise is not None:
            end = first_hour + (i + 1) * HOUR
            # The last hour takes a reading at the window's very end.
            week_pct[i] = level(end, i == slots - 1)
            ends.add(min(end, tail))
    for at in sorted(sudden | ends):
        sides = (False, True) if at in sudden else (True,)
        use += [(x(at), pct) for pct in (level(at, side) for side in sides) if pct is not None]

    # Even use, straight between the resets; only when every account's reset is known.
    pace: Line = []
    if meters and all(m.starts for m in meters):
        end = start + WEEK
        turns = {m.even_from or m.times[0] for m in meters}
        turns |= {at for m in meters for at in m.starts or []}
        for at in sorted({start} | {at for at in turns if start < at < end}):
            sides = (even(at, False), even(at, True))
            pace += [(x(at), pct) for pct in sides if pct is not None]
        pace.append((x(end), even(end, False) or 0.0))
    over, under = _areas(use, pace, line_top)

    bar_top = max(max((u for u in used if u is not None), default=0.0), 1.0)
    scale = CHART_HEIGHT / bar_top
    bars = [
        HourBar(
            # Each hour converted on its own, so a DST switch mid-week labels right.
            start=(first_hour + i * HOUR).astimezone(),
            used=used[i],
            week_pct=week_pct[i],
            fell=drop[:2] if (drop := fell[i]) else None,
            x=i * BAR_STEP,
            height=round((used[i] or 0.0) * scale, 2),
            fell_x=x(drop[2]) if drop else 0.0,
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
    return WeekChart(
        start=start.astimezone(),
        end=(start + WEEK).astimezone(),
        known_start=known_start,
        bars=bars,
        days=days,
        peak=peak,
        now_x=min(x(now), slots * BAR_STEP),
        bar_top=bar_top,
        line_top=line_top,
        line=_points(use, line_top),
        pace=_points(pace, line_top),
        over=over,
        under=under,
        width=slots * BAR_STEP,
    )


def _points(line: Line, top: float, bottom: float = 0.0) -> str:
    """A line as SVG points, ``top`` % at the chart's top edge."""
    height = CHART_HEIGHT / (top - bottom)
    return " ".join(f"{x:g},{round((top - min(pct, top)) * height, 2):g}" for x, pct in line)


def _at(line: Line, x: float, after: bool) -> float:
    """A line's % at ``x``; where it steps, the figure after the step or before it."""
    i = (bisect_right if after else bisect_left)(line, x, key=lambda p: p[0])
    near = i - 1 if after else i
    if 0 <= near < len(line) and line[near][0] == x:
        return line[near][1]
    (x0, y0), (x1, y1) = line[i - 1], line[i]
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def _areas(use: Line, pace: Line, top: float, bottom: float = 0.0) -> tuple[str, str]:
    """The area between the lines as two SVG paths: over even use, and under it."""
    if not use or not pace:
        return "", ""
    first, last = max(use[0][0], pace[0][0]), min(use[-1][0], pace[-1][0])
    edges = sorted({x for x, _ in use + pace if first <= x <= last} | {first, last})
    runs: list[tuple[bool, float, float]] = []

    def add(over: bool, a: float, b: float) -> None:
        if runs and runs[-1][0] == over and runs[-1][2] == a:
            runs[-1] = (over, runs[-1][1], b)
        else:
            runs.append((over, a, b))

    for a, b in pairwise(edges):
        left = _at(use, a, True) - _at(pace, a, True)
        right = _at(use, b, False) - _at(pace, b, False)
        if left * right < 0:  # the lines cross in between
            cross = a + (b - a) * left / (left - right)
            add(left > 0, a, cross)
            add(right > 0, cross, b)
        elif left + right:
            add(left + right > 0, a, b)

    def cut(line: Line, a: float, b: float) -> Line:
        inside = line[bisect_right(line, a, key=lambda p: p[0]) :]
        inside = inside[: bisect_left(inside, b, key=lambda p: p[0])]
        ends = (round(a, 2), _at(line, a, True)), (round(b, 2), _at(line, b, False))
        return [ends[0], *inside, ends[1]]

    paths = {True: "", False: ""}
    for over, a, b in runs:
        outline = cut(use, a, b) + cut(pace, a, b)[::-1]
        paths[over] += f"M{_points(outline, top, bottom)}z"
    return paths[True], paths[False]


# The top bar's small chart (#5710): the last hours, long enough to see a slope in a
# meter that only reports whole percents.
GAP_SPAN = timedelta(hours=5)


@dataclass(frozen=True)
class GapMeter:
    pct: float  # used of the week, now
    elapsed: float  # of the week gone, 0 to 1
    readings: Sequence[Reading]  # in the chart's span
    held: float | None = None  # the last reading from before it
    starts: Sequence[datetime] = ()  # when its weeks began, from the one running at its start


@dataclass(frozen=True)
class GapChart:
    """How far all accounts together are over even use, and how the last five hours went.
    The lines are in a square of ``CHART_HEIGHT``."""

    # How far ahead of even use, as the accounts' mean in hours: with no use at all they are
    # together back on it after this long, unless a week resets first. Below 0: behind it.
    hours: int
    counted: int  # the accounts it is worked out from
    accounts: int  # accounts with a week meter
    used: int  # % the meters rose together in the span
    even: int  # what even use would have been
    line: str
    pace: str
    over: str
    under: str


def gap_chart(meters: Sequence[GapMeter], accounts: int, now: datetime) -> GapChart | None:
    """The small chart, or ``None`` with no account to count. Its solid line ends at the gap
    as it is now and goes back by the meters' rises alone. A reset takes both use and even use
    away, so only the difference shows, as a step of the dashed line: the part of the week
    nobody used. A week all used up has none."""
    if not meters:
        return None
    start = now - GAP_SPAN
    # What each moment adds to the solid and to the dashed line.
    turns: dict[float, list[float]] = {}

    def turn(at: datetime, use: float, pace: float) -> None:
        was = turns.setdefault(round((at - start) / GAP_SPAN * CHART_HEIGHT, 2), [0.0, 0.0])
        was[0] += use
        was[1] += pace

    for meter in meters:
        readings = _within(meter.readings, start, now)
        week = _meter(readings, meter.held, list(meter.starts), start, now)
        for (_, was), (at, pct) in pairwise(week.steps):
            turn(at, max(0.0, pct - was), max(0.0, was - pct))
        for before, began in pairwise(meter.starts):
            level, gone = week.level(began, False), began - before
            # A meter at 0% lost a whole week, or nothing when the week was cut short: an
            # unused Codex week only starts at its first use.
            if start < began <= now and (level or (level == 0 and gone >= WEEK - RESET_LATE)):
                turn(began, 0.0, -min(100.0, gone / WEEK * 100))
    total = sum(use for use, _ in turns.values())
    even = len(meters) * 100 * (GAP_SPAN / WEEK)
    gap = sum(meter.pct - meter.elapsed * 100 for meter in meters)
    ends = even + sum(step for _, step in turns.values())
    level, moved = ends + gap - total, 0.0
    use: Line = [(0.0, level)]
    pace: Line = [(0.0, 0.0)]
    for x, (rise, step) in sorted(turns.items()):
        if rise:
            use += [(x, level), (x, level + rise)]
            level += rise
        if step:
            here = even * x / CHART_HEIGHT + moved
            pace += [(x, here), (x, here + step)]
            moved += step
    use.append((float(CHART_HEIGHT), level))
    pace.append((float(CHART_HEIGHT), ends))
    levels = [pct for _, pct in use + pace]
    top, bottom = max(levels), min(levels)
    over, under = _areas(use, pace, top, bottom)
    return GapChart(
        hours=round(gap / 100 / len(meters) * (WEEK / timedelta(hours=1))),
        counted=len(meters),
        accounts=accounts,
        used=round(total),
        even=round(even),
        line=_points(use, top, bottom),
        pace=_points(pace, top, bottom),
        over=over,
        under=under,
    )
