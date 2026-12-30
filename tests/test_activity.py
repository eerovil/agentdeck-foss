"""What happened since a time, from the webhook streams and the status log alone (#4829)."""

from __future__ import annotations

import gzip
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from deck_chat_guide import guide_holds

from agentdeck import activity
from agentdeck.github_webhook_log import Repository, build_record
from agentdeck.work_status_log import StatusPoint

NOW = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
SINCE = NOW - timedelta(hours=10)


def _line(event, body, at, repo=("Owner", "Repo")):
    repository = Repository(*repo)
    body = {"repository": {"full_name": repository.slug}, **body}
    record = build_record(
        body=json.dumps(body).encode(),
        headers={"X-GitHub-Event": event, "X-GitHub-Delivery": f"d-{at.timestamp()}"},
        repository=repository,
        received_at=at.isoformat(),
    )
    return json.dumps(record, separators=(",", ":")) + "\n"


def _pull(number, at, *, merged=True, action="closed", title="A pull", received=None):
    return _line(
        "pull_request",
        {
            "action": action,
            "pull_request": {
                "number": number,
                "title": title,
                "html_url": f"https://github.com/Owner/Repo/pull/{number}",
                "merged": merged,
                "merged_at": at.isoformat().replace("+00:00", "Z") if merged else None,
                "user": {"login": "bot"},
            },
        },
        received or at,
    )


def _issue(number, at, action, title="An issue", reason="completed", received=None):
    return _line(
        "issues",
        {
            "action": action,
            "issue": {
                "number": number,
                "title": title,
                "html_url": f"https://github.com/Owner/Repo/issues/{number}",
                "closed_at": at.isoformat() if action == "closed" else None,
                "state_reason": reason if action == "closed" else None,
                "updated_at": at.isoformat(),
            },
        },
        received or at,
    )


def _filler(start, count):
    # Big enough that the seek halves the file several times before it reads.
    return "".join(
        _line("push", {"ref": "x" * 900}, start + timedelta(seconds=i)) for i in range(count)
    )


def test_merges_and_closes_after_since_are_read_from_a_seek_into_the_live_stream(tmp_path):
    live = tmp_path / "Owner" / "Repo.jsonl"
    live.parent.mkdir()
    old = SINCE - timedelta(hours=5)
    live.write_text(
        _filler(old, 400)
        + _pull(1, old + timedelta(hours=1))  # merged before since
        + _issue(2, old + timedelta(hours=1), "closed")
        + _pull(3, SINCE + timedelta(hours=1), title="Merged one")
        + _pull(4, SINCE + timedelta(hours=1), merged=False)  # closed unmerged
        + _issue(5, SINCE + timedelta(hours=2), "closed", title="Closed one")
        + _issue(6, SINCE + timedelta(hours=2), "closed")
        + _issue(6, SINCE + timedelta(hours=3), "reopened")
        + _issue(7, SINCE + timedelta(hours=3), "opened", title="A new Work's issue")
        # Reopened at 4 h, closed at 3 h but delivered after: the payload's time decides.
        + _issue(8, SINCE + timedelta(hours=4), "reopened")
        + _issue(8, SINCE + timedelta(hours=3), "closed", received=SINCE + timedelta(hours=5))
    )
    assert live.stat().st_size > 4 * activity.SEEK_FLOOR

    found = activity.read_github(tmp_path, SINCE)

    assert list(found.merged) == [("owner/repo", 3)]
    assert found.merged[("owner/repo", 3)]["title"] == "Merged one"
    closed = [row for _at, is_closed, row in found.issues.values() if is_closed]
    assert [row["ref"] for row in closed] == ["owner/repo#5"]
    assert closed[0]["reason"] == "completed"
    assert found.titles[("owner/repo", 7)] == "A new Work's issue"
    assert activity.read_github(tmp_path, SINCE, repo="owner/other").merged == {}
    assert list(activity.read_github(tmp_path, SINCE, repo="OWNER/repo").merged) == [
        ("owner/repo", 3)
    ]
    # A reader that goes on from its last read gets a merge whose notice came late.
    with live.open("a") as out:
        out.write(_pull(9, SINCE + timedelta(hours=1), received=SINCE + timedelta(hours=9)))
    late = SINCE + timedelta(hours=8)
    assert not activity.read_github(tmp_path, late).merged
    assert ("owner/repo", 9) in activity.read_github(tmp_path, late, merged_since=SINCE).merged


def test_archives_are_read_only_back_to_the_one_that_starts_before_since(tmp_path):
    live = tmp_path / "Owner" / "Repo.jsonl"
    live.parent.mkdir()
    live.write_text(_pull(3, SINCE + timedelta(hours=5)))
    with gzip.open(live.with_name("Repo.jsonl.1.gz"), "wt") as handle:
        handle.write(_pull(2, SINCE + timedelta(hours=1)))
    with gzip.open(live.with_name("Repo.jsonl.2.gz"), "wt") as handle:
        handle.write(_pull(9, SINCE - timedelta(hours=1)) + _pull(1, SINCE + timedelta(minutes=1)))
    # Older than the one that starts before since: never opened, so unreadable is harmless.
    live.with_name("Repo.jsonl.3.gz").write_bytes(b"not gzip")

    found = activity.read_github(tmp_path, SINCE)

    assert sorted(number for _repo, number in found.merged) == [1, 2, 3]
    assert found.unreadable == []

    # Just after a rotation the live file is empty: the newest archive is still read.
    live.write_text("")
    assert sorted(number for _repo, number in activity.read_github(tmp_path, SINCE).merged) == [
        1,
        2,
    ]


def test_a_damaged_archive_the_window_needs_is_named_and_the_rest_still_read(tmp_path):
    live = tmp_path / "Owner" / "Repo.jsonl"
    live.parent.mkdir()
    live.write_text(_pull(3, SINCE + timedelta(hours=5)))
    with gzip.open(live.with_name("Repo.jsonl.2.gz"), "wt") as handle:
        handle.write(_pull(1, SINCE - timedelta(hours=1)) + _pull(2, SINCE + timedelta(hours=1)))
    good = gzip.compress(_pull(5, SINCE + timedelta(hours=2)).encode() * 50)
    # A sound header with corrupt data past it: ``zlib.error``, neither OSError nor EOFError.
    damaged = good[:20] + bytes(b ^ 0xFF for b in good[20:60]) + good[60:]
    live.with_name("Repo.jsonl.1.gz").write_bytes(damaged)

    found = activity.read_github(tmp_path, SINCE)

    assert found.unreadable == ["Owner/Repo.jsonl.1.gz"]
    assert 3 in {number for _repo, number in found.merged}
    body = activity.report(SINCE, NOW, found, [], titles={}, needs_you_now=[])
    assert body["unreadable_streams"] == ["Owner/Repo.jsonl.1.gz"]


def _point(work, minutes, section, prev="active", category="", prev_category="", headline=""):
    return StatusPoint(
        work,
        SINCE + timedelta(minutes=minutes),
        section,
        category,
        headline=headline,
        prev_section=prev,
        prev_category=prev_category,
    )


A = "github_issue:owner/repo#7"
B = "github_issue:owner/repo#8"
C = "github_issue:other/repo#9"


def test_the_report_tells_new_works_and_new_needs_with_titles_and_leaves_finish_only_out():
    github = activity.GitHubActivity(titles={("owner/repo", 7): "From the stream"})
    points = [
        _point(A, 1, "active", prev=""),
        _point(A, 2, "needs_you", category="needs_answer", headline="Needs answer"),
        _point(A, 3, "needs_you", "needs_you", "ready_for_merge", "needs_answer", "Ready"),
        _point(B, 4, "needs_you", category="issue_closed", headline="Issue closed"),
        _point(B, 5, "active", prev="needs_you"),
        _point(C, 6, "needs_you", category="needs_answer"),
    ]
    assert [activity.is_activity(p) for p in points] == [True, True, True, False, False, True]

    body = activity.report(
        SINCE,
        NOW,
        github,
        points,
        titles={C: "From the overview"},
        needs_you_now=[A],
    )

    assert body["new_works"] == [
        {"ref": "owner/repo#7", "title": "From the stream", "at": points[0].at.isoformat()}
    ]
    assert body["needed_you"] == [
        {
            "ref": "owner/repo#7",
            "title": "From the stream",
            "at": points[2].at.isoformat(),
            "waits_for": "Ready",
            "still_needs_you": True,
        },
        {
            "ref": "other/repo#9",
            "title": "From the overview",
            "at": points[5].at.isoformat(),
            "waits_for": "",
            "still_needs_you": False,
        },
    ]
    one = activity.report(
        SINCE, NOW, github, points, titles={}, needs_you_now=[], repo="Other/Repo"
    )
    assert [row["ref"] for row in one["needed_you"]] == ["other/repo#9"]
    assert one["new_works"] == []


def test_the_route_answers_from_the_streams_and_the_status_log(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agentdeck.app import create_app
    from agentdeck.config import AppConfig

    app = create_app(AppConfig(accounts=[], db_path=tmp_path / "deck.db"))
    streams = tmp_path / "streams"
    (streams / "Owner").mkdir(parents=True)
    now = datetime.now(UTC)
    (streams / "Owner" / "Repo.jsonl").write_text(
        _pull(3, now - timedelta(minutes=30), title="Merged one")
        + _issue(7, now - timedelta(minutes=20), "closed", title="Done one")
    )
    app.state.config.github_webhook.state_dir = str(streams)
    app.state.control_db.append_work_status_log(
        [
            StatusPoint(A, now - timedelta(hours=3), "active"),  # before since
            StatusPoint(B, now - timedelta(minutes=50), "active"),
            StatusPoint(B, now - timedelta(minutes=40), "active", kind="x", prev_section="active"),
            StatusPoint(
                B,
                now - timedelta(minutes=30),
                "needs_you",
                "needs_answer",
                headline="Needs answer",
                prev_section="active",
            ),
        ]
    )
    rows = app.state.control_db.work_status_activity(since=now - timedelta(hours=1))
    assert [(row.work_id, row.section) for row in rows] == [(B, "active"), (B, "needs_you")]
    # A folded parent in Needs you: the log keys its row on the parent, the actor is the child.
    parent = SimpleNamespace(work_id=B, title="The parent")
    child = SimpleNamespace(work_id="github_issue:owner/repo#99", title="The child")
    front = SimpleNamespace(needs_you=(SimpleNamespace(card=parent, actor=child),))

    async def current():
        return SimpleNamespace(cards=(), front=front)

    app.state.work_overview = SimpleNamespace(current=current)
    client = TestClient(app)

    body = client.get(
        "/api/activity", params={"since": (now - timedelta(hours=1)).isoformat()}
    ).json()

    assert [row["title"] for row in body["merged_pull_requests"]] == ["Merged one"]
    guide_holds("GET /api/activity", body)
    assert [row["ref"] for row in body["closed_issues"]] == ["owner/repo#7"]
    assert [row["ref"] for row in body["new_works"]] == ["owner/repo#8"]
    assert [
        (row["waits_for"], row["title"], row["still_needs_you"]) for row in body["needed_you"]
    ] == [("Needs answer", "The parent", True)]
    assert "unreadable_streams" not in body
    assert "status_log" not in body and "webhook_streams" not in body and "ready" not in body
    # Before the first account scans end, an empty Needs you is not "handled" (#4840 review).
    app.state.collector = SimpleNamespace(initial_scans_finished=lambda: False)
    cold = client.get(
        "/api/activity", params={"since": (now - timedelta(hours=1)).isoformat()}
    ).json()
    assert cold["ready"] is False
    assert [row["still_needs_you"] for row in cold["needed_you"]] == [None]
    del app.state.collector
    since = {"since": (now - timedelta(hours=1)).isoformat()}
    monkeypatch.setattr("agentdeck.web.routes_works.ACTIVITY_ROWS", 1)
    partial = client.get("/api/activity", params=since).json()
    assert partial["status_log"] == "partial"
    newest = app.state.control_db.work_status_activity(since=now - timedelta(hours=1), limit=1)
    assert {row["at"] for row in partial["needed_you"] + partial["new_works"]} == {
        newest[0].at.isoformat()
    }

    # A busier repository's newer rows cannot crowd the asked one out of the limit (#4840).
    app.state.control_db.append_work_status_log(
        [StatusPoint(C, now - timedelta(minutes=5), "active")]
    )
    crowded = client.get("/api/activity", params={**since, "repo": "Owner/Repo"}).json()
    assert [row["ref"] for row in crowded["needed_you"]] == ["owner/repo#8"]
    assert "other/repo#9" not in str(crowded)
    # A newer move into Finish-only is not told, so it cannot take the limit's place (#4840).
    app.state.control_db.append_work_status_log(
        [
            StatusPoint(
                "github_issue:owner/repo#11",
                now - timedelta(minutes=4),
                "needs_you",
                category=activity.FINISH_ONLY,
                prev_section="active",
            )
        ]
    )
    kept = app.state.control_db.work_status_activity(
        since=now - timedelta(hours=1), limit=1, repo="owner/repo"
    )
    assert [(row.work_id, row.section) for row in kept] == [(B, "needs_you")]
    # ``_`` in a repository name is a character, not LIKE's any-one-character.
    assert (
        app.state.control_db.work_status_activity(since=now - timedelta(hours=1), repo="owner/rep_")
        == []
    )
    assert app.state.control_db.work_status_activity(
        since=now - timedelta(hours=1), repo="other/repo"
    )

    def broken(**_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(app.state.control_db, "work_status_activity", broken)
    app.state.config.github_webhook.enabled = False
    gap = client.get("/api/activity", params=since).json()
    assert gap["status_log"] == "unreadable" and gap["webhook_streams"] == "off"
    assert gap["new_works"] == [] and len(gap["merged_pull_requests"]) == 1
    assert client.get("/api/activity").status_code == 422
    assert client.get("/api/activity", params={"since": "last night"}).status_code == 400
    old = (now - timedelta(days=8)).isoformat()
    assert client.get("/api/activity", params={"since": old}).status_code == 400


def test_an_unreadable_stream_is_named_not_fatal(tmp_path, monkeypatch):
    good = tmp_path / "Owner" / "Repo.jsonl"
    good.parent.mkdir()
    good.write_text(_pull(3, SINCE + timedelta(hours=1)))
    bad = tmp_path / "Owner" / "Bad.jsonl"
    bad.write_text("")
    real = activity.stream_lines

    def lines(live, since, failed=None):
        if live == bad:
            raise PermissionError("no")
        return real(live, since, failed)

    monkeypatch.setattr(activity, "stream_lines", lines)
    found = activity.read_github(tmp_path, SINCE)
    assert list(found.merged) == [("owner/repo", 3)]
    assert found.unreadable == ["Owner/Bad"]
    body = activity.report(SINCE, NOW, found, [], titles={}, needs_you_now=[])
    assert body["unreadable_streams"] == ["Owner/Bad"]
