"""The Usage page: what used the accounts' weeks (#6996). Numbers are the issue's Acceptance v2."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import async_playwright
from test_meta_chat import _app, _client
from test_web import _live_server

from agentdeck import usage_split
from agentdeck.db import Db
from agentdeck.models import UsageSnapshot
from agentdeck.usage_split import Split, UsageSplit, _read, split
from agentdeck.web.routes_usage import (
    Period,
    biggest,
    boxes,
    clock,
    figures,
    meter_rises,
    period,
    rise,
    scaled,
    titles_and_epics,
)

NOW = datetime(2026, 12, 30, 20, tzinfo=UTC).timestamp()
SINCE = NOW - usage_split.DAYS * usage_split.DAY_S
WORK = "You are the Work agent for a/shop#1. Read the issue"
REVIEW = "You are AgentDeck's first reviewer. Read for the Work a/shop#1."


def _at(hours):
    return datetime.fromtimestamp(NOW - hours * 3600, UTC).isoformat()


def _said(text, cwd):
    return {"type": "user", "cwd": cwd, "message": {"content": text}}


def _call(name, hours, output=1000):
    usage = {"output_tokens": output, "cache_read_input_tokens": 1000}
    message = {"id": name, "model": "claude-opus-5-6", "usage": usage}
    return {"timestamp": _at(hours), "requestId": "r", "message": message}


def _file(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            (r if isinstance(r, str) else json.dumps(r, separators=(",", ":"))) + "\n" for r in rows
        )
    )
    return path


def _split(home, *files, account="claude_code:main"):
    return split([_read((account, path, SINCE)) for path in files], NOW, home)


def _output(rows):
    """Each place's written tokens."""
    found = {}
    for row in rows:
        key = (row.project, row.kind, row.work)
        found[key] = found.get(key, 0) + round(row.parts[0] / usage_split.OUTPUT)
    return found


def test_a_call_counts_once_with_its_last_figure_and_subagents_with_their_chat(tmp_path):
    cwd = str(tmp_path / "shop/.worktrees/issue-1")
    chat = _file(
        tmp_path / "p/one.jsonl",
        _said(WORK, cwd), _call("m1", 1, 10), _call("m1", 1, 300),
        "{broken", json.dumps(["usage"]), {"message": "usage", "usage": 1},
        {"timestamp": _at(1), "message": {"id": "x", "usage": "many"}},
    )  # fmt: skip
    resumed = _file(tmp_path / "p/two.jsonl", _said(WORK, cwd), _call("m1", 1, 500))
    helper = _file(
        tmp_path / "p/one/subagents/agent-a.jsonl", _said("Find it", "/tmp"), _call("m2", 2, 70)
    )
    rows = _split(tmp_path, helper, resumed, chat)
    assert _output(rows) == {("shop", "Building", "a/shop#1"): 570}
    assert _read(("claude_code:main", tmp_path / "gone.jsonl", SINCE)) is None


def test_a_review_belongs_to_the_project_that_builds_the_repository(tmp_path):
    files = [
        _file(tmp_path / f"p/{i}.jsonl", _said(text, str(tmp_path / cwd)), _call(f"m{i}", 1))
        for i, (text, cwd) in enumerate([
            (WORK, "store/.worktrees/new-work-1"),
            ("See https://github.com/A/Shop/issues/2", "store/.worktrees/issue-2"),
            (REVIEW, ".cache/review"),
            ("A new Work, see https://github.com/a/other/issues/5", "store/.worktrees/new-work-2"),
            ("Look at the load", ".local/share/agentdeck/helpers/load"),
            ("Hi", "store"),
            ("Hi", "/tmp/try"),
        ])
    ]  # fmt: skip
    # The deck names a new Work's issue later, as an attachment.
    late = {"type": "attachment", "attachment": {"prompt": "Your Work's issue is a/shop#3 now."}}
    with files[3].open("a") as file:
        file.write(json.dumps(late) + "\n")
    assert _output(_split(tmp_path, *files)) == {
        ("store", "Building", "a/shop#3"): 1000,
        ("store", "Building", "a/shop#1"): 1000,
        ("store", "Building", "a/shop#2"): 1000,
        ("store", "Reviews", "a/shop#1"): 1000,
        ("agentdeck", "Helpers", ""): 1000,
        ("store", "Tests and other chats", ""): 1000,
        ("other", "Tests and other chats", ""): 1000,
    }


def test_a_call_counts_in_its_clock_hour_and_older_ones_are_left_out(tmp_path):
    hours = (0, 1, 1, 167.9, 168.1)
    path = _file(tmp_path / "p/a.jsonl", *(_call(f"m{i}", h) for i, h in enumerate(hours)))
    found = {
        int(NOW // 3600) - r.hour: round(r.parts[0] / usage_split.OUTPUT)
        for r in _split(tmp_path, path)
    }
    assert found == {0: 1000, 1: 2000, 168: 1000}


def test_a_codex_call_told_twice_counts_once(tmp_path):
    def count(total, hours=1):
        last = {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 5}
        info = {"total_token_usage": {"total_tokens": total}, "last_token_usage": last}
        return {"timestamp": _at(hours), "payload": {"type": "token_count", "info": info}}

    said = {"payload": {"role": "user", "content": [{"type": "input_text", "text": WORK}]}}
    meta = {"type": "session_meta", "payload": {"cwd": str(tmp_path / "shop/.worktrees/x")}}
    path = _file(
        tmp_path / "rollout-a.jsonl",
        meta, said, count(1), {**count(1), "timestamp": _at(0.9)}, count(2, 0.8), count(3, 200),
        {"payload": {"type": "token_count", "info": None}},
    )  # fmt: skip
    (row,) = _split(tmp_path, path, account="codex:codex")
    assert (row.project, row.work, row.parts) == ("shop", "a/shop#1", (80.0, 80.0, 12.0))
    # A subagent copies its parent's first row after its own, and counts for the parent.
    parent = {"type": "session_meta", "payload": meta["payload"] | {"id": "one", "source": "exec"}}
    source = {"subagent": {"thread_spawn": {"parent_thread_id": "one", "depth": 1}}}
    own = {"type": "session_meta", "payload": {"id": "two", "cwd": "/tmp", "source": source}}
    files = (
        _file(tmp_path / "rollout-0.jsonl", own, parent, count(1)),
        _file(tmp_path / "rollout-1.jsonl", parent, said, count(1)),
    )
    (row,) = _split(tmp_path, *files, account="codex:codex")
    assert (row.project, row.work, row.parts) == ("shop", "a/shop#1", (80.0, 80.0, 12.0))


def test_a_rise_counts_on_over_a_reset_and_past_rounding():
    assert rise([90, 95, 2, 6], 90) == 11
    assert rise([50, 49, 50, 51], 50) == 1
    assert rise([40, 42], None) == 2
    assert rise([], 5) == 0


WEEK = Period(1000, 1168)


def _row(project, weight, day=0, kind="Building", work="", account="a:1"):
    return Split(account, WEEK.end - 1 - day * 24, project, kind, work, (weight, 0.0, 0.0))


def test_the_meters_rise_is_shared_out_by_weight():
    rows = [_row("A", 300), _row("B", 100), _row("A", 7, day=1), _row("C", 9, account="a:unread")]
    found = scaled(rows, {("a:1", 0): 20.0, ("a:1", 1): 0.0, ("a:2", 0): 4.0}, WEEK)
    used = {
        (r.project, r.kind, r.account, WEEK.day(r.hour)): r.parts[0] for r in found if r.parts[0]
    }
    assert used == {
        ("A", "Building", "a:1", 0): 15.0,
        ("B", "Building", "a:1", 0): 5.0,
        ("other", "Not in any chat", "a:2", 6): 4.0,  # no chat says when: the first hour
    }


class _Issues:
    """The issue cache: #3 is in #2, which is in epic #1; #8 and #9 name each other."""

    parents = {1: None, 2: 1, 3: 2, 4: None, 8: 9, 9: 8}

    def cached_issues(self, refs):
        url = "https://api.github.com/repos/A/Shop/issues/"
        return {
            (name, n): {"title": f"Epic: Job {n}", "parent": url + str(p) if p else None}
            for name, n in refs
            if n in self.parents
            for p in [self.parents[n]]
        }


def test_works_of_one_epic_are_one_group():
    works = [f"a/shop#{n}" for n in (1, 3, 4, 8, 77)]
    titles, epics = titles_and_epics(_Issues(), works)
    assert epics["a/shop#3"] == epics["a/shop#1"] == "a/shop#1"
    assert epics["a/shop#4"] == "a/shop#4" and epics["a/shop#77"] == "a/shop#77"
    assert titles["a/shop#1"] == "Job 1" and "a/shop#77" not in titles
    rows = [_row("A", 10, work=work) for work in works] + [
        _row("A", 49.9, kind="Reviews", work="a/shop#3"),
        _row("B", 0.1, work="a/shop#4"),
        _row("B", 900, day=1),
    ]
    named = biggest(rows)
    found = figures(rows[:-1], epics, named, "")
    groups = {g.work: (round(g.share, 1), len(g.works), g.epic) for g, _ in found["big"]}
    assert groups == {
        "a/shop#1": (69.9, 2, True),
        "a/shop#4": (10.1, 1, False),
        epics["a/shop#8"]: (10.0, 1, True),
        "a/shop#77": (10.0, 1, False),
    }
    assert found["everything"] == pytest.approx(100)
    only = figures(rows, epics, named, "B")
    assert only["part"] == pytest.approx(90.01, abs=0.1)
    assert only["named"] == found["named"] == ["B", "A"]
    assert figures([], {}, [], "")["everything"] == 0
    assert figures([_row("A", 40)], {}, ["B"], "B")["part"] == 0
    still = scaled([_row("A", 5)], {("a:1", 0): 0.0}, WEEK)  # it ran, and the meter did not move
    assert figures(still, {}, [], "")["projects"] == []


def test_a_period_is_whole_hours_inside_the_week_that_was_read():
    when = datetime(2026, 12, 30, 20, 40).timestamp()
    last = int(when // 3600) + 1

    def asked(start, end):
        found = period(when, 7, start, end)
        return clock(found.first)[5:], clock(found.end)[5:]

    assert asked("2026-12-29T08:30", "2026-12-29T09:10") == ("12-29T08:00", "12-29T10:00")
    assert asked("2026-12-29T08:00", "2026-12-29T10:00") == ("12-29T08:00", "12-29T10:00")
    assert asked("2026-12-01T08:00", "2027-01-05T09:00") == ("12-23T21:00", "12-30T21:00")
    assert asked("2026-12-29T08:00", "2026-12-28T08:00") == ("12-29T08:00", "12-29T09:00")
    assert asked("2027-01-05T08:00", "2027-01-05T09:00") == ("12-30T20:00", "12-30T21:00")
    for bad in (("", ""), ("x", "2026-12-29T09:00"), ("0001-01-01T00:00", "9999-12-31T23:00")):
        assert period(when, 7, *bad) == Period(last - 168, last)
    assert period(when, 1, "", "") == Period(last - 24, last)


def test_periods_side_by_side_share_no_rise(tmp_path):
    db = Db(tmp_path / "agentdeck.db")
    for hour, pct in ((9.5, 10.0), (10.5, 12.0), (12.0, 15.0), (13.5, 16.0)):
        at = datetime.fromtimestamp(hour * 3600, UTC)
        db.record_usage(UsageSnapshot("a", None, None, pct, None, at))

    def rises(first, end):
        return meter_rises(db, ["a"], Period(first, end))

    assert rises(10, 12) == {("a", 0): 2.0} and rises(12, 14) == {("a", 0): 4.0}
    assert rises(14, 16) == {}
    assert rises(9, 14) == {("a", 0): 6.0}
    # 30 hours: the last 24, and the 6 before them.
    assert rises(-18, 12) == {("a", 0): 2.0} and rises(6, 36) == {("a", 0): 4.0, ("a", 1): 2.0}


def test_the_boxes_fill_the_strip_without_overlap():
    shares = [40, 20, 10, 5, 5, 1]
    made = boxes(shares, 10, 81)
    for share, (x, y, w, h) in zip(shares, made, strict=True):
        assert w * h == pytest.approx(share * 100)
        assert -1e-6 <= x and x + w <= 100 + 1e-6 and 10 - 1e-6 <= y and y + h <= 91 + 1e-6
    for i, (x, y, w, h) in enumerate(made):
        for a, b, c, d in made[i + 1 :]:
            apart = min(x + w, a + c) - max(x, a) < 1e-6 or min(y + h, b + d) - max(y, b) < 1e-6
            assert apart


async def test_two_openings_share_a_reading_that_is_kept_ten_minutes(monkeypatch):
    now, runs = [0.0], []
    usage = UsageSplit({"claude_code:main": Path("/x"), "other:x": Path("/y")}, lambda: now[0])

    async def run(asked):
        runs.append(json.loads(asked)["accounts"])
        await asyncio.sleep(0)
        return None if len(runs) == 2 else []

    monkeypatch.setattr(usage, "_run", run)
    first, second = await asyncio.gather(usage.read(), usage.read())
    assert first is second and runs == [{"claude_code:main": "/x"}]
    now[0] = 9 * 60
    assert usage.kept() is first and await usage.read() is first
    now[0] = 11 * 60
    assert usage.kept() is None
    assert await usage.read() is None  # it failed, so the next one reads again
    assert await usage.read() == (now[0], []) and len(runs) == 3


async def test_the_program_reads_real_files_and_is_stopped_when_it_is_slow(tmp_path, monkeypatch):
    now = datetime.now(UTC)
    row = _call("m1", 0) | {"timestamp": now.isoformat()}
    _file(tmp_path / "projects/p/a.jsonl", row)
    usage = UsageSplit({"claude_code:main": tmp_path})
    _, rows = await usage.read()
    assert [(r.account, r.hour, r.project) for r in rows] == [
        ("claude_code:main", int(now.timestamp() // 3600), "other")
    ]
    monkeypatch.setattr(usage_split, "TIMEOUT_S", 0.0)
    killpg = Mock(wraps=usage_split.os.killpg)
    monkeypatch.setattr(usage_split.os, "killpg", killpg)
    assert await UsageSplit({"claude_code:main": tmp_path}).read() is None
    assert killpg.call_count == 1


async def test_the_page_asks_for_the_figures_and_says_when_it_cannot(tmp_path, monkeypatch):
    app, _, _ = _app(tmp_path, idle_minutes=1)
    account = next(a.key for a in app.state.accounts if a.provider_id == "claude_code")
    this_hour = int(datetime.now(UTC).timestamp() // 3600)
    rows = [
        replace(row, hour=this_hour - 1)
        for row in (
            _row("shop", 3, work="a/shop#3", account=account),
            _row("shop", 1, work="a/shop#1", account=account),
            _row("shop", 1, account="codex:unread"),
        )
    ]
    monkeypatch.setattr(app.state.usage_split, "_run", AsyncMock(side_effect=[None, rows]))
    monkeypatch.setattr(app.state.issues, "cached_issues", _Issues().cached_issues)
    now = datetime.now(UTC)
    for minutes, pct in ((60, 10.0), (30, 18.0)):
        at = now - timedelta(minutes=minutes)
        app.state.control_db.record_usage(UsageSnapshot(account, 1.0, None, pct, None, at))
    async with _client(app) as client:
        page = (await client.get("/usage?days=1")).text
        assert 'hx-get="/partials/usage?days=1&project="' in page and "Reading the week" in page
        failed = (await client.get("/partials/usage?days=1")).text
        assert "could not be read" in failed and "Try again" in failed and "hx-get" not in failed
        part = (await client.get("/partials/usage?days=1")).text
        assert "used 8&nbsp;% of one account" in part
        assert '<details id="work-a-shop-1">' in part and "epic, 2 Works" in part
        assert 'href="/works/a/shop/3"' in part and "Job 3 <b>75&nbsp;%</b>" in part
        assert "has not been read: unread" in part
        page = (await client.get("/usage")).text  # at hand now: no second request
        assert "Reading the week" not in page and "Job 1" in page
        assert "took 100&nbsp;% of all use" in (await client.get("/usage?project=shop")).text
        old = f"/usage?from={clock(this_hour - 60)}&to={clock(this_hour - 50)}"
        page = (await client.get(old)).text
        assert "Nothing was used" in page and "aria-current" not in page.split("up-when")[0][-600:]
        assert f'value="{clock(this_hour - 60)}"' in page
        assert 'href="/usage"' in (await client.get("/accounts")).text


@pytest.mark.browser
async def test_a_period_is_picked_on_the_chart(tmp_path, monkeypatch):
    """Acceptance v2, 16-20, on a phone in another time zone than the deck."""
    app, _, _ = _app(tmp_path, idle_minutes=1)
    account = next(a.key for a in app.state.accounts if a.provider_id == "claude_code")
    now = datetime.now(UTC)
    for hours in range(150, 0, -10):
        at = now - timedelta(hours=hours)
        app.state.control_db.record_usage(
            UsageSnapshot(account, 1.0, None, 90 - hours / 2, None, at)
        )
    app.state.usage_split._kept = (now.timestamp(), [])
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 390, "height": 800}, has_touch=True, timezone_id="Asia/Tokyo"
        )
        page = await context.new_page()
        page.set_default_timeout(5000)
        bars = page.locator("#limit-bars .usage-mini").first
        await page.goto(f"{base}/usage")
        await bars.wait_for()  # they come late, and move the chart down
        times = (await page.locator(".up-when").get_attribute("data-times")).split()
        assert len(times) in (169, 170) and times[-1] == clock(int(now.timestamp() // 3600) + 1)
        fields = page.locator(".up-fields input")

        async def picked(act):
            """The hours chosen, as places in ``times``, once the figures are in."""
            async with page.expect_response(lambda reply: "/partials/usage" in reply.url):
                await act
            await page.wait_for_selector(".up-figures:not(.up-old)")
            ends = [await fields.nth(i).input_value() for i in (0, 1)]
            assert ends[0].replace(":", "%3A") in page.url and ends[1][-5:-3] in page.url
            said = await page.locator(".up-said").inner_text()
            assert f"{ends[0][11:]} –" in said and f"{ends[1][11:]}," in said
            return [times.index(end) for end in ends]

        async def drag(chart, start, end):
            box = await chart.bounding_box()
            y = box["y"] + 20
            await page.mouse.move(box["x"] + box["width"] * start, y)
            await page.mouse.down()
            await page.mouse.move(box["x"] + box["width"] * end, y, steps=5)
            await page.mouse.up()

        week, zoom = page.locator(".usage-chart .up-pick"), page.locator(".up-zoom .up-pick")
        assert await zoom.count() == 0
        hours = len(times) - 1
        low, high = await picked(drag(week, 0.2, 0.8))
        assert abs(low - hours * 0.2) <= 1 and abs(high - hours * 0.8) <= 1
        assert not await zoom.is_visible()
        assert await page.locator(".up nav [aria-current]").count() == 0
        moved = await picked(drag(week, high / hours, 0.5))
        assert moved[0] == low and abs(moved[1] - hours * 0.5) <= 1

        box = await week.bounding_box()
        day = await picked(page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + 20))
        assert [times[hour][11:] for hour in day] == ["00:00", "00:00"]
        assert day[1] - day[0] in (23, 24, 25)  # the days the clocks change
        inside = await picked(drag(zoom, 0.25, 0.5))
        assert abs(inside[0] - day[0] - 6) <= 1 and abs(inside[1] - day[0] - 12) <= 1
        assert await zoom.is_visible()
        await zoom.locator("[aria-label=To]").focus()
        assert await picked(page.keyboard.press("ArrowRight")) == [inside[0], inside[1] + 1]
        assert await picked(fields.nth(0).fill(times[day[0] + 2])) == [day[0] + 2, inside[1] + 1]
        minutes = times[day[0]][:-2] + "10"
        assert await picked(fields.nth(0).fill(minutes)) == [day[0], inside[1] + 1]
        minutes = times[day[0] + 14][:-2] + "10"
        assert await picked(fields.nth(1).fill(minutes)) == [day[0], day[0] + 15]
        await page.reload()
        await bars.wait_for()
        assert await fields.nth(1).input_value() == times[day[0] + 15]

        # A finger that goes down the page scrolls it, and the period stays: on an edge too.
        finger, url = await context.new_cdp_session(page), page.url
        for spot in (week, week.locator("[aria-label=From]")):
            await page.goto(url)  # still, and at the top: a swipe glides on
            await bars.wait_for()
            box = await spot.bounding_box()
            x = box["x"] + min(50, box["width"] / 2)
            for kind, y in (("Start", 60), ("Move", 30), ("Move", -20), ("Move", -80), ("End", 0)):
                points = [{"x": x, "y": box["y"] + y}] if kind != "End" else []
                await finger.send(
                    "Input.dispatchTouchEvent", {"type": f"touch{kind}", "touchPoints": points}
                )
            await page.wait_for_function("scrollY > 20")
            assert page.url == url and await fields.nth(1).input_value() == times[day[0] + 15]
        await page.goto(url)
        await bars.wait_for()

        # Today is at the chart's right end: a press beside its last edge is the last hour.
        box = await week.bounding_box()
        today = await picked(page.mouse.click(box["x"] + box["width"] - 1, box["y"] + 20))
        assert today[1] == hours
        if today[1] - today[0] > 1:
            box = await zoom.bounding_box()
            last = await picked(page.mouse.click(box["x"] + box["width"] + 6, box["y"] + 20))
            assert last == [hours - 1, hours]

        # Stretched past three days with the keys, a period no longer shows enlarged.
        await picked(fields.nth(0).fill(times[midnight := day[0] - 24]))
        await picked(fields.nth(1).fill(times[midnight + 72]))
        assert await zoom.is_visible()
        await week.locator("[aria-label=To]").focus()
        await picked(page.keyboard.press("ArrowRight"))
        assert not await zoom.is_visible()

        # Two picks in a row: the first one's figures stay dimmed when the second fails.
        async def answer(route):
            if len(asked := [*answers, route.request.url]) == 1:
                await asyncio.sleep(0.3)
                await route.continue_()
            else:
                await route.fulfill(status=500)
            answers[:] = asked

        answers = []
        await page.route("**/partials/usage*", answer)
        await fields.nth(0).fill(times[day[0]])
        async with page.expect_response(lambda reply: reply.status == 500):
            await fields.nth(0).fill(times[day[0] + 1])
        await page.wait_for_timeout(100)
        assert len(answers) == 2 and await page.locator(".up-figures.up-old").count() == 1
        await browser.close()
