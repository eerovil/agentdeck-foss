"""How far each usage window has run, and the projected-overspend flag (#1137, #2181).

The dollar capacity estimate this file once tested was removed in #2864; what is left
reads only the provider's own meter and reset time.
"""

from datetime import UTC, datetime, timedelta

import pytest

from agentdeck.models import FIVE_HOUR, MONTH, SEVEN_DAY
from agentdeck.usage_pace import elapsed_share, overspend_pace, sufficiency_level

T0 = datetime(2026, 7, 29, 8, 0, tzinfo=UTC)
RESET = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)


def _pace(pct, *, remaining, window=FIVE_HOUR):
    return overspend_pace(window, pct=pct, resets_at=T0 + remaining, now=T0)


def test_a_meter_matching_the_elapsed_share_of_its_window_is_not_flagged():
    assert _pace(20.0, remaining=timedelta(hours=4)) is None
    assert _pace(30.0, remaining=timedelta(hours=4)) is None  # 1.5x is the edge, not over it


def test_a_meter_running_ahead_of_its_window_warns_then_goes_critical():
    warn = _pace(31.0, remaining=timedelta(hours=4))
    crit = _pace(51.0, remaining=timedelta(hours=4))

    assert warn.level == "warn"
    assert (warn.part, warn.on_pace_pct) == (2, 20.0)
    assert crit.level == "crit"


def test_a_late_window_is_allowed_to_be_nearly_full():
    """The whole point of pacing: 80% with an hour of a five-hour window left is a
    window being spent, not an overspend. A flat threshold cannot tell them apart."""
    assert _pace(80.0, remaining=timedelta(hours=1)) is None
    assert _pace(45.0, remaining=timedelta(hours=4, minutes=30)).level == "crit"


def test_the_weekly_window_is_paced_against_its_own_length():
    early = overspend_pace(SEVEN_DAY, pct=60.0, resets_at=T0 + timedelta(days=6), now=T0)
    late = overspend_pace(SEVEN_DAY, pct=60.0, resets_at=T0 + timedelta(days=2), now=T0)

    assert (early.part, early.on_pace_pct) == (2, 20.0)  # a day in of seven
    assert early.level == "crit"
    assert late is None  # five days in, on pace is ~80%


def _lasts(pct, *, left, window=SEVEN_DAY):
    return sufficiency_level(window, pct=pct, resets_at=T0 + left, now=T0)


def test_a_week_meter_is_coloured_by_whether_it_lasts_until_the_reset():
    """#5413. 99% an hour before the reset is green; 40% on the first day is not."""
    assert _lasts(99.0, left=timedelta(hours=1)) == ""
    assert _lasts(100.0, left=timedelta(hours=1)) == "crit"  # nothing left
    # A day in of seven: on pace is the exact 14.3%; red past the flag's 2.5x of
    # its coarse 20% part (50%), so the colour and the red flag agree.
    assert _lasts(14.0, left=timedelta(days=6)) == ""
    assert _lasts(20.0, left=timedelta(days=6)) == "warn"  # runs out on day five
    assert _lasts(50.0, left=timedelta(days=6)) == "warn"
    assert _lasts(9.0, left=timedelta(days=6, hours=23)) == ""  # first tenth: headroom
    assert _lasts(51.0, left=timedelta(days=6)) == "crit"
    # The 5h window, a billing cycle and an unknown reset keep the plain thresholds.
    assert _lasts(99.0, left=timedelta(minutes=10), window=FIVE_HOUR) is None
    assert _lasts(99.0, left=timedelta(days=1), window=MONTH) is None
    assert sufficiency_level(SEVEN_DAY, pct=99.0, resets_at=None, now=T0) is None
    assert sufficiency_level(SEVEN_DAY, pct=None, resets_at=T0 + timedelta(days=1), now=T0) is None


def test_pacing_needs_a_meter_a_boundary_and_a_known_window_length():
    assert _pace(None, remaining=timedelta(hours=4)) is None
    assert overspend_pace(FIVE_HOUR, pct=90.0, resets_at=None, now=T0) is None
    # Cursor's billing cycle has no nominal length, so it is never flagged rather
    # than flagged against a guessed month (#730).
    assert overspend_pace(MONTH, pct=99.0, resets_at=T0 + timedelta(days=28), now=T0) is None


def test_elapsed_share_is_how_far_through_the_window_the_clock_is():
    """#2181. The time layer drawn inside each meter."""
    assert elapsed_share(FIVE_HOUR, resets_at=T0 + timedelta(hours=4), now=T0) == pytest.approx(0.2)
    assert elapsed_share(SEVEN_DAY, resets_at=T0 + timedelta(days=7), now=T0) == 0.0
    # No boundary, no known length, or a boundary our clock disagrees with: no guess.
    assert elapsed_share(FIVE_HOUR, resets_at=None, now=T0) is None
    assert elapsed_share(MONTH, resets_at=T0 + timedelta(days=28), now=T0) is None
    assert elapsed_share(FIVE_HOUR, resets_at=T0 - timedelta(minutes=1), now=T0) is None
    assert elapsed_share(FIVE_HOUR, resets_at=T0 + timedelta(hours=6), now=T0) is None


def test_a_boundary_our_clock_disagrees_with_is_not_paced():
    """Providers recompute the reset time from their own clock on every poll. A
    boundary in the past, or further out than a whole window, means we cannot say
    how far into the window we are — and a guess would flag accounts at random."""
    assert _pace(99.0, remaining=timedelta(hours=-1)) is None
    assert _pace(99.0, remaining=timedelta(hours=6)) is None


def test_week_chart_draws_each_hours_rise_and_treats_a_fall_as_a_new_baseline():
    """#5167: one bar per hour, the points of the week that hour used."""
    from agentdeck.usage_week_chart import week_chart, week_start

    now = datetime(2026, 12, 6, 12, 30, tzinfo=UTC)
    start, known = week_start(now + timedelta(days=2, minutes=15), now)
    assert known and start == now + timedelta(days=2, minutes=15) - timedelta(days=7)
    # No reset known, or a stale one: the last 7 days, whose first reading is only a baseline.
    assert week_start(None, now) == (now - timedelta(days=7), False)
    assert week_start(now - timedelta(hours=1), now)[1] is False
    # A reset more than a week away is not this week's: no start in the future.
    assert week_start(now + timedelta(days=7, minutes=1), now) == (now - timedelta(days=7), False)
    assert week_start(now + timedelta(days=7), now) == (now, True)

    t = start + timedelta(minutes=10)
    readings = [
        (start - timedelta(minutes=5), 95.0),  # last week's: left out
        (t, 2.0),  # the first reading: only the starting point
        (t + timedelta(minutes=3), 3.0),
        (t + timedelta(hours=2), 2.0),  # a drop: marked, not negative use
        (t + timedelta(hours=2, minutes=2), 7.0),
        (now + timedelta(minutes=1), 50.0),  # after now: left out
    ]
    chart = week_chart(readings, start, now)
    used = {i: b.used for i, b in enumerate(chart.bars) if b.used is not None}
    first = int((t - chart.bars[0].start) // timedelta(hours=1))
    assert used == {first: 1.0, first + 2: 5.0}
    assert chart.peak.used == 5.0 and chart.peak.week_pct == 7.0
    assert [(i, b.fell) for i, b in enumerate(chart.bars) if b.fell] == [(first + 2, (3.0, 2.0))]
    assert chart.bar_top == 5.0
    assert max(b.height for b in chart.bars) == 100
    assert len(chart.bars) == 169  # the start falls mid-hour: one slot more
    assert all(d.label for d in chart.days) and len(chart.days) == 7
    # The week meter's line: its figure at the end of each hour with a reading (at the last
    # reading in the last one), and the drop straight down at its own moment (#5710).
    assert first == 0 and chart.line == "3.67,98 4,97 11.67,97 11.67,98 11.8,93"
    assert chart.bars[first + 2].fell_x == 11.67
    assert all(d.label_x is None or d.label_x <= chart.width for d in chart.days)
    assert 0 < chart.now_x < chart.width

    rolling = week_chart(readings[1:2], now - timedelta(days=7), now, known_start=False)
    assert [b.used for b in rolling.bars if b.used is not None] == [0.0]
    assert rolling.bar_top == 1.0  # the bars' scale never goes under 1% per hour


def _used(readings, start, now, **kw):
    from agentdeck.usage_week_chart import week_chart

    return [b.used for b in week_chart(readings, start, now, **kw).bars if b.used is not None]


def test_week_chart_baseline_resets_and_dips():
    """#5167: bars are what the meter showed: the first reading starts, a drop is not counted."""
    start = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    now = start + timedelta(days=3)
    before = (start - timedelta(minutes=10), 96.0)  # last week's: left out
    at = [start + timedelta(hours=h, minutes=5) for h in range(4)]
    # The first reading is only the starting point, also when history reaches back.
    assert _used([before, (at[0], 2.0)], start, now) == [0.0]
    # A database that starts mid-week (or a deck that was down): no hour gets the whole week.
    assert _used([(at[0], 60.0), (at[1], 61.0)], start, now) == [0.0, 1.0]
    # A planned reset mid-week: rises after it count from the new reading.
    planned = [before, (at[0], 90.0), (at[1], 3.0), (at[2], 5.0)]
    assert _used(planned, start, now) == [0.0, 0.0, 2.0]
    # Codex switching from a 90% limit to another at 40%: its 40% is not new use.
    switch = [before, (at[0], 90.0), (at[1], 40.0), (at[2], 45.0)]
    assert _used(switch, start, now) == [0.0, 0.0, 5.0]
    # A dip that comes back up shows the rise the meter showed (none in 30 days here).
    dip = [before, (at[0], 50.0), (at[1], 40.0), (at[2], 50.0)]
    assert _used(dip, start, now) == [0.0, 0.0, 10.0]


def test_week_chart_labels_each_hour_in_its_own_offset_across_dst(monkeypatch):
    """#5167 helper checks: after a DST switch an hour's label keeps its real local time."""
    import time

    from agentdeck.usage_week_chart import week_chart

    monkeypatch.setenv("TZ", "Europe/Helsinki")
    time.tzset()
    try:
        start = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)  # DST ends 2026-10-25
        reading = datetime(2026, 10, 26, 11, 5, tzinfo=UTC)  # 13:05 EET
        chart = week_chart([(reading, 5.0)], start, start + timedelta(days=6), known_start=False)
        assert [b.start.strftime("%H:%M") for b in chart.bars if b.used is not None] == ["13:00"]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_week_chart_counts_a_reading_at_the_windows_end():
    """#5169 helper: a past week reads up to its end; a reading exactly there counts."""
    from agentdeck.usage_week_chart import week_chart

    start = datetime(2026, 11, 2, 10, tzinfo=UTC)
    end = start + timedelta(days=7)
    readings = [
        (start + timedelta(hours=1), 10.0),
        (end - timedelta(minutes=30), 20.0),
        (end, 30.0),
    ]
    chart = week_chart(readings, start, end)
    assert chart.bars[-1].used == 20.0 and chart.bars[-1].week_pct == 30.0
    # #5167: even use runs from the week's start to its reset, the chart's full width.
    assert chart.pace == f"0,100 {chart.width},0"
    assert week_chart(readings, start, end, known_start=False).pace == ""


def test_summed_week_chart_adds_each_accounts_rise_and_meter():
    """#5167: several accounts summed; a meter holds its last reading between them."""
    from agentdeck.usage_week_chart import summed_week_chart

    start = datetime(2026, 11, 2, 10, tzinfo=UTC)
    at = lambda hours: start + timedelta(hours=hours, minutes=10)  # noqa: E731
    one = [(at(0), 10.0), (at(1), 15.0), (at(3), 20.0)]
    two = [(at(1), 50.0), (at(2), 60.0), (at(3), 40.0)]
    chart = summed_week_chart([one, two], start, start + timedelta(days=7))
    assert [b.used for b in chart.bars[:4]] == [0.0, 5.0, 10.0, 5.0]
    # Two, first seen at hour 1, joins the sum there: nothing is backdated.
    assert [b.week_pct for b in chart.bars[:5]] == [10.0, 65.0, 75.0, 60.0, None]
    assert chart.bars[3].fell == (60.0, 40.0) and chart.line_top == 200.0
    # #5170 review: an account first read days into the window adds nothing before.
    late = [(at(100), 70.0)]
    chart = summed_week_chart([one, late], start, start + timedelta(days=7))
    assert chart.bars[3].week_pct == 20.0 and chart.bars[100].week_pct == 90.0
    # A silent account counts at its last reading before the window; one with no
    # reading at all adds nothing, not even to the scale.
    week_end = start + timedelta(days=7)
    chart = summed_week_chart([one, two, [], []], start, week_end, before=[None, None, 30.0])
    assert chart.line_top == 300.0
    chart = summed_week_chart([one, two, []], start, week_end, before=[None, 45.0])
    assert chart.line_top == 200.0 and chart.bars[0].week_pct == 10.0 + 45.0
    assert summed_week_chart([one, []], start, start + timedelta(days=1)).line_top == 100.0
    # Even use summed: no line unless every metered account's reset is known.
    week_end = start + timedelta(days=7)
    assert summed_week_chart([one], start, week_end).pace == ""
    resets = [start + timedelta(days=2), start + timedelta(days=12), None]
    chart = summed_week_chart([one, two, []], start, week_end, before=[9.0, 45.0], resets=resets)
    # 5/7 + 2/7 of the way at the start: 100 of 200; at day 2 the first account
    # turns over from 100% to 0% while the second is at 4/7.
    assert chart.pace == "0,50 192,21.43 192,71.43 480,28.57 480,78.57 672,50"
    assert summed_week_chart([one, two], start, week_end, resets=resets[:1]).pace == ""
    # #5412: a silent account's held figure ends at its known reset; a reset with
    # no zone is read as UTC.
    quiet = [(at(1), 90.0)]
    later = [(at(20), 5.0)]
    naive = (start + timedelta(hours=10, minutes=30)).replace(tzinfo=None)
    chart = summed_week_chart([quiet, later], start, week_end, resets=[naive, None])
    assert chart.bars[1].week_pct == 90.0 and chart.bars[20].week_pct == 5.0
    # #5412 review: the last reading earlier in the reset's own hour ends there too;
    # a reading at or after the reset is the new week's and stays.
    same_hour = [(at(1), 90.0), (at(10), 92.0)]  # 10:10, reset 10:30
    chart = summed_week_chart([same_hour, later], start, week_end, resets=[naive, None])
    assert chart.bars[10].week_pct == 0.0 and chart.bars[20].week_pct == 5.0
    fresh = [(at(1), 90.0), (start + timedelta(hours=10, minutes=40), 3.0)]
    chart = summed_week_chart([fresh, later], start, week_end, resets=[naive, None])
    assert chart.bars[10].week_pct == 3.0 and chart.bars[20].week_pct == 8.0
    # A reading days after the reset does not keep the old figure in between.
    late_read = [(at(1), 90.0), (at(50), 4.0)]
    chart = summed_week_chart([late_read, later], start, week_end, resets=[naive, None])
    assert chart.bars[20].week_pct == 5.0
    # Two meters falling in one hour are one drop of the sum.
    three = [(at(2), 30.0), (at(3), 10.0)]
    chart = summed_week_chart([two, three], start, start + timedelta(days=1))
    assert chart.bars[3].fell == (90.0, 50.0)


def _points(text):
    return [tuple(float(v) for v in point.split(",")) for point in text.split()]


def _drops(text):
    """Where a drawn line goes straight down the chart: its figure falls."""
    from itertools import pairwise

    return [a[0] for a, b in pairwise(_points(text)) if a[0] == b[0] and b[1] > a[1]]


def test_week_chart_lines_drop_at_the_same_moment():
    """#5710: the owner saw green where use was over: the solid line slanted for an hour."""
    from agentdeck.usage_week_chart import summed_week_chart, week_chart, week_starts

    end = datetime(2026, 12, 16, 10, tzinfo=UTC)
    start = end - timedelta(days=7)
    reset = start + timedelta(days=3)

    def poll(level, since=start, until=end):
        steps = int((until - since) / timedelta(minutes=30))
        at = [since + timedelta(minutes=30 * i) for i in range(steps + 1)]
        return [(t, float(level(t))) for t in at]

    # W1: used up until the reset, then nothing: over even use before it, under it after.
    full = poll(lambda t: 100 if t < reset else 0)
    chart = summed_week_chart([full], start, end, resets=[reset + timedelta(days=7)])
    assert _drops(chart.line) == _drops(chart.pace) == [3 * 24 * 4]
    assert max(_points(chart.over[1:-1].replace("zM", " ")))[0] == 288
    assert min(_points(chart.under[1:-1].replace("zM", " ")))[0] == 288
    # The meter may show the reset some minutes late: both lines drop when it was seen.
    seen = [reset + timedelta(minutes=7)]
    late = [r for r in full if not reset <= r[0] < seen[0]]
    late = sorted([*late, (reset + timedelta(minutes=2), 100.0), (seen[0], 0.0)])
    chart = summed_week_chart([late], start, end, resets=[reset], zeroed=[seen])
    assert _drops(chart.line) == _drops(chart.pace) == [round(288 + 7 / 15, 2)]

    # W2: reset early twice, each moving the next one: even use starts again at each.
    early = [start + timedelta(days=d, hours=1) for d in (2, 4)]
    used = poll(lambda t: 30 if t < early[0] else 0 if t == early[0] else 20 if t < early[1] else 0)
    moved = early[1] + timedelta(days=7)
    chart = summed_week_chart([used], start, end, resets=[moved], zeroed=[early])
    assert _drops(chart.pace) == _drops(chart.line) == [2 * 96 + 4, 4 * 96 + 4]
    single = week_chart(used, start, end, reset=moved, zeroed=early)
    assert _drops(single.pace) == _drops(single.line) == [2 * 96 + 4, 4 * 96 + 4]
    # The same week seen later, from a newer reset: the way back is the same.
    again = summed_week_chart(
        [used],
        start,
        end,
        resets=[moved + timedelta(days=7)],
        zeroed=[[*early, moved]],
        today=moved + timedelta(days=1),
    )
    assert again.pace == chart.pace

    # W3: set to zero mid-week with the weekly reset still in place: even use climbs on.
    gift = start + timedelta(days=5)
    used = poll(lambda t: 60 if t < reset else 0 if t == reset else 40 if t < gift else 0)
    for zeroed in ([reset, gift], [gift]):
        chart = summed_week_chart(
            [used], start, end, resets=[reset + timedelta(days=7)], zeroed=[zeroed]
        )
        assert _drops(chart.pace) == [288] and _drops(chart.line) == [288, 480]
    last_week = summed_week_chart(
        [used],
        start,
        end,
        resets=[reset + timedelta(days=14)],
        zeroed=[[reset, gift, reset + timedelta(days=7)]],
        today=reset + timedelta(days=8),
    )
    assert _drops(last_week.pace) == [288]

    # A reset seen late does not carry over to the week before (review): neither a regular
    # one, nor one that moved the weeks and was itself seen late.
    minutes = lambda at, late: at + timedelta(minutes=late)  # noqa: E731
    due = [reset - timedelta(days=7), reset]
    seen = [minutes(due[0], 1), due[0] + timedelta(days=3), minutes(reset, 8)]
    assert week_starts(reset + timedelta(days=7), seen, seen[0], end) == [seen[0], seen[2]]
    cut = reset + timedelta(days=2)
    seen = [minutes(due[0], 1), due[0] + timedelta(days=3), minutes(reset, 8), minutes(cut, 1)]
    found = week_starts(cut + timedelta(days=7), seen, seen[0], end)
    assert found == [seen[0], seen[2], cut + timedelta(minutes=1)]

    # W4: an account first read two days in joins both lines at that reading.
    first = start + timedelta(days=2)
    joined = poll(lambda t: 50, since=first)
    chart = summed_week_chart(
        [poll(lambda t: 10), joined], start, end, resets=[end + timedelta(minutes=1)] * 2
    )
    assert [p[1] for p in _points(chart.line) if p[0] == 192] == [95, 70]
    before, after = [100 - p[1] for p in _points(chart.pace) if p[0] == 192]
    assert after == pytest.approx(2 * before, abs=0.05)

    # W5: one account's dashed line starts at the week's start and runs on to its reset.
    half_gone = week_chart(full[:100], start, start + timedelta(days=3), reset=end, today=start)
    assert half_gone.pace == "0,100 672,0"
    assert max(_points(half_gone.over[1:-1].replace("zM", " ")))[0] <= half_gone.now_x
    # W6: no reset known: no dashed line and no colour, the solid line stays.
    for chart in (
        summed_week_chart([full, joined], start, end, resets=[end, None]),
        week_chart(full, start, end, known_start=False),
    ):
        assert chart.line and (chart.pace, chart.over, chart.under) == ("", "", "")


def test_gap_chart_shows_how_far_over_even_use_and_the_last_five_hours():
    """#5710: the top bar's small chart and its number."""
    from agentdeck.usage_week_chart import GapMeter, gap_chart

    now = datetime(2026, 12, 16, 12, tzinfo=UTC)
    ago = lambda hours: now - timedelta(hours=hours)  # noqa: E731

    # G1: 0, 34 and 30 % used with 0, 21 and 11 % of the weeks gone.
    rose = [(ago(2), 32.0), (ago(1), 34.0)]
    meters = [GapMeter(0.0, 0.0, []), GapMeter(34.0, 0.21, rose, 30.0), GapMeter(30.0, 0.11, [])]
    chart = gap_chart(meters, 3, now)
    # Three accounts are 32% over in all, a mean of 10.7% of a week: 18 hours.
    assert (chart.hours, chart.counted, chart.used, chart.even) == (18, 3, 4, 9)
    # Both lines share one scale: the solid one ends 32 above the dashed one.
    use, pace = _points(chart.line), _points(chart.pace)
    assert [p[0] for p in use] == [0, 60, 60, 80, 80, 100] and [p[0] for p in pace] == [0, 100]
    even = 3 * 100 * 5 / 168
    assert (pace[-1][1] - use[-1][1]) / (pace[0][1] - pace[1][1]) == pytest.approx(32 / even, 0.01)
    assert chart.over and not chart.under
    # G2: less used than the week gone.
    behind = gap_chart([GapMeter(10.0, 0.34, [])], 1, now)
    assert behind.hours == -40 and behind.under and not behind.over
    assert gap_chart([GapMeter(20.0, 0.2, [])], 1, now).hours == 0
    # G3: a used-up week's reset in the span is in neither line; the rise after it counts.
    reset = [(ago(4), 100.0), (ago(3), 0.0), (ago(2), 3.0)]
    chart = gap_chart([GapMeter(3.0, 0.018, reset, 97.0, [ago(171), ago(3)])], 1, now)
    assert chart.used == 6 and chart.hours == 2 and _drops(chart.line) == _drops(chart.pace) == []

    def at_start(chart, gap):
        """The gap the drawn lines show five hours ago, in %, where it is ``gap`` now."""
        use, pace = _points(chart.line), _points(chart.pace)
        scale = (use[-1][1] - pace[-1][1]) / -gap
        return (pace[0][1] - use[0][1]) / scale

    # A reset that left 10% unused: under even use before it, over after it (helper check).
    weeks = [ago(170), ago(2)]
    reset = [(ago(4), 90.0), (ago(2), 0.0), (ago(1), 11.19)]
    chart = gap_chart([GapMeter(11.19, 2 / 168, reset, 90.0, weeks)], 1, now)
    assert chart.hours == 17 and at_start(chart, 10) == pytest.approx(90 - 165 / 1.68, abs=0.5)
    assert chart.under and chart.over and _drops(chart.pace) == [60] and _drops(chart.line) == []
    # Nothing read since before the reset, or a hole before the first reading: the same.
    quiet = gap_chart([GapMeter(0.0, 2 / 168, [], 90.0, weeks)], 1, now)
    assert _drops(quiet.pace) == [60] and quiet.used == 0 and quiet.under
    assert gap_chart([GapMeter(9.0, 0.01, [(ago(1), 9.0)], 4.0)], 1, now).used == 5
    # Set to zero with the weekly reset still in place: the gap was higher before it.
    gift = gap_chart([GapMeter(0.0, 0.1, [(ago(2), 0.0)], 40.0, [ago(17)])], 1, now)
    assert at_start(gift, -10) == pytest.approx(40 - 12 / 1.68, abs=0.5)
    # An unused Codex week starts at its first use: nothing was lost there.
    idle = gap_chart([GapMeter(2.0, 1 / 168, [(ago(1), 2.0)], 0.0, [ago(50), ago(1)])], 1, now)
    assert _drops(idle.pace) == []
    # A whole week nobody used was lost at its reset, read at once or late (review).
    for weeks in ([ago(170), ago(2)], [ago(169.9), ago(2)]):
        unused = gap_chart([GapMeter(0.0, 2 / 168, [(ago(2), 0.0)], 0.0, weeks)], 1, now)
        assert at_start(unused, -2 / 1.68) == pytest.approx(-165 / 1.68, abs=1) and unused.under
        assert _drops(unused.pace) == [60] and not unused.over
    # G4: nothing known, nothing drawn.
    assert gap_chart([], 3, now) is None
