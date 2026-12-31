"""The Usage page: what used the accounts' weeks (#6996). Numbers are the issue's Acceptance v1."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_meta_chat import _app, _client

from agentdeck import usage_split
from agentdeck.models import UsageSnapshot
from agentdeck.usage_split import Split, UsageSplit, _read, split
from agentdeck.web.routes_usage import boxes, figures, rise, scaled, titles_and_epics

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


def test_days_are_whole_and_older_calls_are_left_out(tmp_path):
    hours = (23.9, 24, 25, 167.9, 168.1)
    path = _file(tmp_path / "p/a.jsonl", *(_call(f"m{h}", h) for h in hours))
    days = {row.day: round(row.parts[0] / usage_split.OUTPUT) for row in _split(tmp_path, path)}
    assert days == {0: 1000, 1: 2000, 6: 1000}


def test_a_codex_call_told_twice_counts_once(tmp_path):
    def count(total, hours=1):
        last = {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 5}
        info = {"total_token_usage": {"total_tokens": total}, "last_token_usage": last}
        return {"timestamp": _at(hours), "payload": {"type": "token_count", "info": info}}

    said = {"payload": {"role": "user", "content": [{"type": "input_text", "text": WORK}]}}
    meta = {"type": "session_meta", "payload": {"cwd": str(tmp_path / "shop/.worktrees/x")}}
    path = _file(
        tmp_path / "rollout-a.jsonl",
        meta, said, count(1), {**count(1), "timestamp": _at(0.9)}, count(2, 2), count(3, 200),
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


def _row(project, weight, day=0, kind="Building", work="", account="a:1"):
    return Split(account, day, project, kind, work, (weight, 0.0, 0.0))


def test_the_meters_rise_is_shared_out_by_weight():
    rows = [_row("A", 300), _row("B", 100), _row("A", 7, day=1), _row("C", 9, account="a:unread")]
    found = scaled(rows, {("a:1", 0): 20.0, ("a:1", 1): 0.0, ("a:2", 0): 4.0})
    used = {(r.project, r.kind, r.account, r.day): r.parts[0] for r in found if r.parts[0]}
    assert used == {
        ("A", "Building", "a:1", 0): 15.0,
        ("B", "Building", "a:1", 0): 5.0,
        ("other", "Not in any chat", "a:2", 0): 4.0,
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
    found = figures(rows, epics, 1, "")
    groups = {g.work: (round(g.share, 1), len(g.works), g.epic) for g, _ in found["big"]}
    assert groups == {
        "a/shop#1": (69.9, 2, True),
        "a/shop#4": (10.1, 1, False),
        epics["a/shop#8"]: (10.0, 1, True),
        "a/shop#77": (10.0, 1, False),
    }
    assert found["everything"] == pytest.approx(100)
    only = figures(rows, epics, 7, "B")
    assert only["part"] == pytest.approx(90.01, abs=0.1)
    assert only["named"] == found["named"] == ["B", "A"]
    assert figures([], {}, 7, "")["everything"] == 0
    assert figures([_row("A", 40), _row("B", 9, day=1)], {}, 1, "B")["part"] == 0
    still = scaled([_row("A", 5)], {("a:1", 0): 0.0})  # it ran, and the meter did not move
    assert figures(still, {}, 1, "")["projects"] == []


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
    assert [(r.account, r.day, r.project) for r in rows] == [("claude_code:main", 0, "other")]
    monkeypatch.setattr(usage_split, "TIMEOUT_S", 0.0)
    killpg = Mock(wraps=usage_split.os.killpg)
    monkeypatch.setattr(usage_split.os, "killpg", killpg)
    assert await UsageSplit({"claude_code:main": tmp_path}).read() is None
    assert killpg.call_count == 1


async def test_the_page_asks_for_the_figures_and_says_when_it_cannot(tmp_path, monkeypatch):
    app, _, _ = _app(tmp_path, idle_minutes=1)
    account = next(a.key for a in app.state.accounts if a.provider_id == "claude_code")
    rows = [
        _row("shop", 3, work="a/shop#3", account=account),
        _row("shop", 1, work="a/shop#1", account=account),
        _row("shop", 1, account="codex:unread"),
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
        assert 'href="/usage"' in (await client.get("/accounts")).text
