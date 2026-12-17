"""Deck issue links open at the issue's newest comment (#2424).

Deliveries go through `WebhookLog` and `WebhookTailer`, the same appender and reader the
live path uses, so the consumer is asserted over real stream bytes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.templating import Jinja2Templates

from agentdeck.github_cache import GitHubMetadataCache
from agentdeck.github_webhook_log import Repository, WebhookLog
from agentdeck.issue_latest_comment import (
    CONSUMER,
    LatestCommentService,
    cache_key,
    issue_href,
)
from agentdeck.web import render
from agentdeck.webhook_tailer import WebhookTailer

AGENTDECK = Repository(owner="eerovil", name="agentdeck")
ISSUE = "https://github.com/eerovil/agentdeck/issues/3"


def comment_body(
    comment_id: int,
    *,
    number: int = 3,
    action: str = "created",
    pull_request: bool = False,
    repository: Repository = AGENTDECK,
) -> bytes:
    issue: dict = {"number": number, "title": "Links", "state": "open", "comments": 1}
    if pull_request:
        issue["pull_request"] = {"url": "https://api.github.com/x"}
    return json.dumps(
        {
            "action": action,
            "issue": issue,
            "comment": {
                "id": comment_id,
                "html_url": f"https://github.com/{repository.slug}/issues/{number}"
                f"#issuecomment-{comment_id}",
            },
            "repository": {
                "full_name": repository.slug,
                "name": repository.name,
                "owner": {"login": repository.owner},
            },
        }
    ).encode()


@pytest.fixture
def root(tmp_path):
    return tmp_path / "github-webhooks"


@pytest.fixture
def cache(tmp_path) -> GitHubMetadataCache:
    return GitHubMetadataCache(tmp_path / "github-cache.sqlite3")


@pytest.fixture
def service(root, cache) -> LatestCommentService:
    return LatestCommentService(root, cache=cache)


counter = iter(range(1_000_000))


def deliver(root, body: bytes, *, event: str = "issue_comment") -> None:
    WebhookLog(root).append(
        body=body,
        headers={"X-GitHub-Delivery": f"d-{next(counter)}", "X-GitHub-Event": event},
    )


def apply_stream(root, service: LatestCommentService) -> None:
    tailer = WebhookTailer(root, consumer="test-apply")
    service.apply_batch(tailer.read())
    tailer.commit()


def test_a_new_comment_anchors_the_issue_link(root, cache, service):
    deliver(root, comment_body(501))
    apply_stream(root, service)

    assert issue_href(ISSUE, cache) == f"{ISSUE}#issuecomment-501"


def test_an_older_comment_arriving_later_never_moves_the_anchor_back(root, cache, service):
    # Same-second comments and replays arrive in any order; the larger id is the newer one.
    deliver(root, comment_body(502))
    deliver(root, comment_body(501))
    apply_stream(root, service)

    assert issue_href(ISSUE, cache) == f"{ISSUE}#issuecomment-502"


def test_a_pull_request_comment_stores_nothing(root, cache, service):
    deliver(root, comment_body(501, pull_request=True))
    apply_stream(root, service)

    assert cache.peek(cache_key("eerovil/agentdeck#3")).value is None
    assert issue_href(ISSUE, cache) == ISSUE


def test_deleting_the_newest_comment_clears_the_anchor_for_good(root, cache, service):
    deliver(root, comment_body(501))
    deliver(root, comment_body(501, action="deleted"))
    # A replay of the deleted comment's own creation cannot bring it back.
    deliver(root, comment_body(501))
    apply_stream(root, service)

    assert issue_href(ISSUE, cache) == ISSUE

    deliver(root, comment_body(503))
    apply_stream(root, service)
    assert issue_href(ISSUE, cache) == f"{ISSUE}#issuecomment-503"


def test_deleting_another_comment_or_editing_keeps_the_anchor(root, cache, service):
    deliver(root, comment_body(502))
    deliver(root, comment_body(501, action="deleted"))
    deliver(root, comment_body(502, action="edited"))
    deliver(root, comment_body(900), event="issues")
    apply_stream(root, service)

    assert issue_href(ISSUE, cache) == f"{ISSUE}#issuecomment-502"


def test_repositories_and_case_do_not_mix(root, cache, service):
    other = Repository(owner="eerovil", name="menu-app")
    deliver(root, comment_body(501))
    deliver(root, comment_body(777, repository=other))
    apply_stream(root, service)

    assert issue_href("https://github.com/EeroVil/AgentDeck/issues/3", cache).endswith(
        "#issuecomment-501"
    )
    assert issue_href("https://github.com/eerovil/menu-app/issues/3", cache).endswith(
        "#issuecomment-777"
    )
    assert issue_href("https://github.com/eerovil/agentdeck/issues/33", cache).endswith("/33")


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "/sessions/claude_code:main:abc",
        "https://github.com/eerovil/agentdeck/pull/3",
        "https://github.com/eerovil/agentdeck/issues/3#new_comment_field",
        "https://example.com/eerovil/agentdeck/issues/3",
    ],
)
def test_anything_but_a_plain_issue_url_passes_through(root, cache, service, url):
    deliver(root, comment_body(501))
    apply_stream(root, service)

    assert issue_href(url, cache) == url


def test_a_new_consumer_replays_the_streams_already_on_disk(root, cache, service):
    # Written before the service ever ran: its own consumer name starts at offset 0.
    deliver(root, comment_body(501))
    tailer = WebhookTailer(root, consumer=CONSUMER)
    service.apply_batch(tailer.read())

    assert issue_href(ISSUE, cache) == f"{ISSUE}#issuecomment-501"


def test_templates_anchor_issue_links_and_leave_the_reply_box_link(root, service):
    # The filter reads the deck's default cache, which conftest points at a temp file.
    live = LatestCommentService(root, cache=GitHubMetadataCache())
    deliver(root, comment_body(501))
    apply_stream(root, live)

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    page = templates.env.from_string(
        '<a href="{{ a|issue_href }}"></a><a href="{{ b|issue_href }}"></a>'
    ).render(a=ISSUE, b=f"{ISSUE}#new_comment_field")

    assert f'href="{ISSUE}#issuecomment-501"' in page
    assert f'href="{ISSUE}#new_comment_field"' in page


def repeat_row(cid=32):
    from agentdeck.poller_engine.bug_reports import update
    from agentdeck.poller_engine.github import BOT_MARKER
    from agentdeck.work_signals import SPEC_MARKER

    text = update("agent_report:spec_only_next_step", [{"expected": SPEC_MARKER, "observed": "x"}])
    return {
        "id": cid,
        "user": {"login": "Deck-Bot"},
        "created_at": "2026-10-29T08:00:00Z",
        "updated_at": "2026-10-29T08:00:00Z",
        "body": f"{text}\n\n[Issue #3]({ISSUE})\n\n{BOT_MARKER}",
        "html_url": f"{ISSUE}#issuecomment-{cid}",
    }


def malformed_repeat(second=False):
    first, footer = repeat_row()["body"].split("\n\n[Issue")
    extra = first.split("\n\n", 1)[1].replace("Observed:", "Missing:") if second else "Please wait."
    return first + "\n\n" + extra + "\n\n[Issue" + footer


def test_entire_report_must_match_the_writer():
    from agentdeck.poller_engine.bug_reports import MAX_EVIDENCE, update
    from agentdeck.spec_comments import repeat

    own = frozenset({"deck-bot"})
    row = repeat_row()
    footer = "\n\n[Issue" + row["body"].split("\n\n[Issue")[1]
    for size in (1, 2, MAX_EVIDENCE, MAX_EVIDENCE + 2):
        text = update("agent_report:topic", [{"expected": "a\n```", "observed": "b"}] * size)
        assert repeat(dict(row, body=text + footer), own)
    for bad in (
        malformed_repeat(),
        malformed_repeat(True),
        row["body"].replace("issues/3", "issues/4"),
        row["body"].replace("[Issue", "- … and 1 more\n\n[Issue"),
    ):
        assert not repeat(dict(row, body=bad), own)


def _report(cid=32, action="created", **fields):
    data = json.loads(comment_body(cid, action=action))
    data["comment"] = {**repeat_row(cid), **fields}
    return json.dumps(data).encode()


@pytest.mark.parametrize("reverse", [True, False])
def test_repeat_positions(root, cache, service, monkeypatch, reverse):
    from test_issue_marks import SPEC, body

    from agentdeck import work_router
    from agentdeck.issue_latest_comment import comment_positions
    from agentdeck.issue_marks import IssueMarksService, issue_marks

    monkeypatch.setattr(work_router, "configured_own_logins", lambda: frozenset({"deck-bot"}))
    ref = "eerovil/agentdeck#3"
    rows = [body(30, SPEC), _report(), _report(33)]
    for row in reversed(rows) if reverse else rows:
        deliver(root, row)
    marks = IssueMarksService(root, cache=cache)
    events = WebhookTailer(root, consumer="both").read()
    assert service.apply_batch(events)
    marks.apply_batch(events)
    assert issue_marks(ref, cache).spec.id == 30
    assert comment_positions(ref, cache) == (33, 30)
    assert issue_href(ISSUE, cache).endswith("-33")
    deliver(root, _report(31, body=malformed_repeat(reverse)))
    apply_stream(root, service)
    assert comment_positions(ref, cache) == (33, 31)
    deliver(root, _report(action="edited"))
    apply_stream(root, service)
    assert comment_positions(ref, cache) == (33, 32)
    deliver(root, comment_body(32, action="deleted"))
    deliver(root, _report())
    apply_stream(root, service)
    assert comment_positions(ref, cache) == (33, None)


@pytest.mark.parametrize(
    "gap",
    [
        "missing",
        "corrupt",
        "complete",
        "newer",
        "crash",
        "overlap",
        "missing_duplicate",
        "corrupt_duplicate",
        "corrupt_fresh",
        "missing_fresh",
        "complete_removed",
        "complete_reordered",
        "complete_deleted",
        "complete_reply",
        "complete_malformed",
    ],
)
def test_repeat_history(root, cache, monkeypatch, gap):
    import gzip

    gap, _, duplicate = gap.partition("_")

    from test_issue_marks import SPEC, body

    from agentdeck import issue_marks, spec_history, work_router
    from agentdeck.github_cache import GitHubMetadata
    from agentdeck.issue_latest_comment import comment_positions

    monkeypatch.setattr(work_router, "configured_own_logins", lambda: frozenset({"deck-bot"}))
    ref = "eerovil/agentdeck#3"
    tailer = WebhookTailer(root, consumer="rebuild")
    path = tailer.path_for(AGENTDECK)
    deliver(root, body(30, SPEC))
    # A late delivery on this issue can have a lower id than an unrelated issue.
    deliver(root, body(99, SPEC, number=4))
    path.with_suffix(".jsonl.2.gz").write_bytes(gzip.compress(path.read_bytes()))
    path.unlink()
    if gap != "missing":
        path.with_suffix(".jsonl.1.gz").write_bytes(
            gzip.compress(b"broken\n" if gap == "corrupt" else b"")
        )
    if duplicate == "fresh":
        deliver(root, body(31, SPEC))
    elif duplicate in ("removed", "reordered", "deleted"):
        action = "deleted" if duplicate == "deleted" else "edited"
        deliver(root, body(30, "Gone", action=action))
        if duplicate != "removed":
            deliver(root, body(30, SPEC))
    elif duplicate in ("reply", "malformed"):
        deliver(root, _report(31, body=malformed_repeat(duplicate == "malformed")))
    elif duplicate:
        # A redelivery cannot prove the gap didn't contain a human reply (31).
        deliver(root, body(30, SPEC))
    deliver(root, _report())
    deliver(root, _report(33))
    cache.offer(cache_key(ref), GitHubMetadata({"id": 33, "seen": 33}))
    cid = 40 if gap == "newer" else 33
    mark = {"id": cid, "at": repeat_row()["created_at"], "url": repeat_row(cid)["html_url"]}
    key = issue_marks.cache_key(ref)
    heads = {"abcdef0": {"id": 17, "kind": "passed"}}
    cache.offer(key, GitHubMetadata({"spec": mark, "heads": heads}))
    if gap == "overlap":
        from agentdeck.issue_latest_comment import advance

        legacy = advance({"id": 33, "seen": 33}, 34, "created", True)
        cache.offer(cache_key(ref), GitHubMetadata(advance(legacy, 31, "created", False)))
    if gap == "crash":
        update = cache.update

        def crash(k, decide):
            if k == cache_key(ref):
                raise OSError
            return update(k, decide)

        with monkeypatch.context() as patch:
            patch.setattr(cache, "update", crash)
            with pytest.raises(OSError):
                spec_history.rebuild(tailer, cache)
        assert comment_positions(ref, cache) == (33, 33)
    assert spec_history.rebuild(tailer, cache)
    assert not spec_history.rebuild(tailer, cache)
    assert cache.peek(key).value["heads"] == heads
    deliver(root, _report(34))
    apply_stream(root, LatestCommentService(root, cache=cache))
    found = issue_marks.issue_marks(ref, cache).spec
    if duplicate == "fresh":
        assert found.id == 31 and comment_positions(ref, cache) == (34, 31)
    elif gap in ("missing", "corrupt") or duplicate:
        assert found is None and comment_positions(ref, cache) == (34, 33)
    else:
        assert found.id == (40 if gap == "newer" else 30)
        assert comment_positions(ref, cache) == (34, 31 if gap == "overlap" else 30)
    if duplicate in ("removed", "reordered", "deleted"):
        deliver(root, body(30, SPEC))
        marks = issue_marks.IssueMarksService(root, cache=cache)
        marks.apply_batch(WebhookTailer(root, consumer="redelivered").read())
        assert issue_marks.issue_marks(ref, cache).spec is None
    deliver(root, body(41, SPEC))
    apply_stream(root, LatestCommentService(root, cache=cache))
    assert comment_positions(ref, cache) == (41, 41)
