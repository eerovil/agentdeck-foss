"""What the deck reads about a pull request's required checks and GitHub's merge answer.

The live shape is Northwind/store#3369: `/merge` armed auto-merge, `master` requires
``continuous-integration/drone/pr``, and only ``continuous-integration/drone/push`` ever
reported (#2275).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck import merge_checks
from agentdeck.webhook_status_cache import WebhookStatusCacheService
from agentdeck.work import WorkRef
from agentdeck.work_facts import work_facts
from agentdeck.work_overview import build_work_card

ORG = "eerovil"
WORK = WorkRef(f"{ORG}/agentdeck", 5)
PR = f"https://github.com/{ORG}/agentdeck/pull/7"
HEAD = "abc1234def5678abc1234def5678abc1234def56"


def _row(state: str = "open", *, head: str = HEAD, **extra) -> dict:
    """The cached pull request row ``git_context`` and the webhook write-through keep."""
    row = {"state": state, "headRefOid": head, "baseRefName": "master", **extra}
    if state == "merged":
        row.update(state="closed", mergedAt="2026-09-25T10:00:00+00:00")
    return row

ENABLED = datetime(2026, 9, 26, 19, 19, 33, tzinfo=UTC)
REQUIRED = "continuous-integration/drone/pr"
RAN = "continuous-integration/drone/push"


def _answer(
    *,
    head: str = HEAD,
    auto: bool = True,
    reported=(RAN,),
    required=(REQUIRED,),
    more: bool = False,
    rollup: bool = True,
    state: str = "OPEN",
    mergeable: str | None = None,
    merge_state: str | None = None,
) -> dict:
    """The GraphQL answer, in the shape store#3369 returned it."""
    contexts = {
        "pageInfo": {"hasNextPage": more},
        "nodes": [
            {"__typename": "StatusContext", "context": name} for name in reported
        ],
    }
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "state": state,
                    "headRefOid": head,
                    "mergeable": mergeable,
                    "mergeStateStatus": merge_state,
                    "autoMergeRequest": {"enabledAt": "2026-09-26T19:19:33Z"} if auto else None,
                    "baseRef": {
                        "refUpdateRule": {"requiredStatusCheckContexts": []},
                        "branchProtectionRule": {"requiredStatusCheckContexts": list(required)},
                    },
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": head,
                                    "committedDate": "2026-09-26T19:02:00Z",
                                    "statusCheckRollup": {"contexts": contexts} if rollup else None,
                                }
                            }
                        ]
                    },
                }
            }
        }
    }


def _checked(after: timedelta = timedelta(minutes=30), **answer) -> dict:
    row = merge_checks.parse(_answer(**answer), checked_at=ENABLED + after)
    assert row is not None
    return row


ARMED = {"autoMergeRequest": {"enabledAt": "2026-09-26T19:19:33Z"}}


# --- the read ----------------------------------------------------------------------------------


def test_a_required_check_with_no_report_is_missing_and_one_that_ran_is_not():
    row = _checked()
    assert row["missing"] == [REQUIRED] and row["head"] == HEAD
    assert _checked(reported=(RAN, REQUIRED))["missing"] == []
    # A check run counts as a report just like a commit status.
    answer = _answer()
    nodes = answer["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]
    run = {"__typename": "CheckRun", "name": REQUIRED}
    nodes["statusCheckRollup"]["contexts"]["nodes"].append(run)
    assert merge_checks.parse(answer, checked_at=ENABLED)["missing"] == []


def test_a_cut_off_report_list_never_calls_a_check_missing():
    assert _checked(more=True)["missing"] == []


def test_a_commit_nothing_reported_on_misses_every_required_check():
    assert _checked(rollup=False, required=(REQUIRED, "lint"))["missing"] == [REQUIRED, "lint"]


def test_an_unreadable_answer_is_no_row():
    for value in (None, {}, {"data": {"repository": None}}, {"errors": [{"message": "x"}]}):
        assert merge_checks.parse(value, checked_at=ENABLED) is None


# --- the Work ----------------------------------------------------------------------------------


def _work(tmp_path, *, row: dict, checks: dict | None):
    facts = work_facts(
        WORK,
        rows={PR.lower(): row},
        open_pulls=[{"url": PR, "closes": [WORK.source_key]}],
        checks={PR.lower(): checks} if checks is not None else None,
    )
    return build_work_card(WORK, issue=None, title="Work", facts=facts)


# --- keeping it current ------------------------------------------------------------------------


def test_the_pull_request_row_carries_auto_merge_from_both_writers():
    from agentdeck.git_context import _PR_FIELDS

    assert {"autoMergeRequest", "body"} <= set(_PR_FIELDS.split(","))
    pull = {
        "number": 3369, "title": "t", "html_url": PR, "state": "open",
        "updated_at": "2026-09-26T19:19:34Z", "head": {"ref": "b", "sha": HEAD},
        "base": {"ref": "master"},
        "auto_merge": {"enabled_at": "2026-09-26T19:19:33Z", "merge_method": "merge"},
    }
    value = WebhookStatusCacheService._pull_value(pull)
    assert value["autoMergeRequest"] == {"enabledAt": "2026-09-26T19:19:33Z"}
    assert WebhookStatusCacheService._pull_value({**pull, "auto_merge": None})[
        "autoMergeRequest"
    ] is None
    bare = {key: item for key, item in pull.items() if key != "auto_merge"}
    assert "autoMergeRequest" not in WebhookStatusCacheService._pull_value(bare)


def test_only_armed_open_outputs_are_checked(tmp_path):
    from agentdeck.web.work_view import merge_watch_pulls

    armed = _work(tmp_path, row=_row(**ARMED), checks=None)
    plain = _work(tmp_path, row=_row(), checks=None)
    merged = _work(tmp_path, row=_row("merged", **ARMED), checks=None)

    assert merge_watch_pulls([armed, plain, merged, armed]) == ((f"{ORG}/agentdeck", 7),)


@pytest.mark.asyncio
async def test_the_service_reads_armed_checks_at_most_once_a_minute():
    from agentdeck.web.work_view import WorkOverview, WorkOverviewService

    calls: list[list] = []

    async def refresh(refs, *, limit):
        calls.append(list(refs))
        return len(refs)

    issues = SimpleNamespace(refresh_merge_checks=refresh)
    app = SimpleNamespace(state=SimpleNamespace(issues=issues))
    service = WorkOverviewService(app)
    service.overview = WorkOverview(merge_watch=((f"{ORG}/agentdeck", 7),))

    assert await service.check_merges(0.0) == 1
    assert await service.check_merges(30.0) == 0
    assert await service.check_merges(61.0) == 1
    assert calls == [[(f"{ORG}/agentdeck", 7)]] * 2
    service.overview = WorkOverview()
    assert await service.check_merges(200.0) == 0


# --- GitHub's merge answer, for exactly the head the deck holds (#2332) ----------------------


def test_the_row_carries_githubs_merge_answer_and_is_read_only_for_its_own_head():
    row = merge_checks.parse(
        _answer(mergeable="CONFLICTING", merge_state="dirty"), checked_at=ENABLED
    )

    assert (row["mergeable"], row["mergeState"]) == ("CONFLICTING", "DIRTY")
    assert merge_checks.merge_answer(row, HEAD) == ("CONFLICTING", "DIRTY")
    assert merge_checks.merge_answer(row, "0" * 40) == ("", ""), "an answer about another head"
    assert merge_checks.merge_answer(None, HEAD) == ("", "")
    assert merge_checks.parse(_answer(), checked_at=ENABLED)["mergeable"] == ""
    # And when that head was committed (#3199), likewise only for its own head.
    assert merge_checks.head_committed_at(row, HEAD) == datetime(2026, 9, 26, 19, 2, tzinfo=UTC)
    assert merge_checks.head_committed_at(row, "0" * 40) is None
    assert merge_checks.head_committed_at({**row, "headAt": None}, HEAD) is None


async def test_an_answer_with_one_refused_field_is_still_read(tmp_path, monkeypatch):
    """#3199: an App installation is refused ``branchProtectionRule``; gh exits 1 but GitHub
    answered the rest, and dropping it left every App-read pull request with no row."""
    from agentdeck.git_context import GitContextResolver
    from agentdeck.github_cache import GitHubMetadataCache

    answer = _answer()
    answer["data"]["repository"]["pullRequest"]["baseRef"]["branchProtectionRule"] = None
    answer["errors"] = [{"type": "FORBIDDEN", "path": ["repository", "pullRequest", "baseRef",
                                                       "branchProtectionRule"]}]
    replies = [(1, json.dumps(answer)), (1, "")]
    resolver = GitContextResolver(metadata_cache=GitHubMetadataCache(tmp_path / "c.sqlite3"))
    resolver._gh = "gh"

    async def fake_run(*args, owner=None):
        return replies.pop(0)

    monkeypatch.setattr(resolver, "_run", fake_run)
    row = await resolver._merge_checks_for("Acme/App", 7)
    assert row is not None and row["head"] == HEAD
    assert merge_checks.head_committed_at(row, HEAD) == datetime(2026, 9, 26, 19, 2, tzinfo=UTC)
    # A failure with no answer at all is still no row.
    assert await resolver._merge_checks_for("Acme/App", 8) is None


def test_a_row_cached_before_it_carried_the_merge_answer_is_never_found():
    assert merge_checks.cache_key("Acme/App", 7) == "pr-merge-checks:v2:acme/app:7"


def test_a_merge_candidate_is_watched_for_its_merge_answer(tmp_path):
    from agentdeck.web.work_view import merge_watch_pulls

    plain = _work(tmp_path, row=_row(), checks=None)

    assert merge_watch_pulls([plain]) == ()


# --- a conflict found after Ready for merge (#4217) -------------------------------------------


def _release(awaiting: dict[str, dict]):
    """The release as the Work page reads it: each Work's ``awaiting_merge`` and its looks."""
    looked: list[str] = []

    async def evaluate(work_id):
        looked.append(work_id)
        return ""

    store = SimpleNamespace(get=lambda work_id: {"awaiting_merge": awaiting.get(work_id, {})})
    return SimpleNamespace(store=store, evaluate=evaluate), looked


@pytest.mark.asyncio
async def test_merge_answers_are_read_oldest_first_past_the_limit(tmp_path, monkeypatch):
    """#4217: with more candidates than ``limit``, the same first few took every place, fresh
    or not, and a pull request past them never had its conflict read."""
    from agentdeck import issue_context
    from agentdeck.github_cache import GitHubMetadata, GitHubMetadataCache

    cache = GitHubMetadataCache(tmp_path / "c.sqlite3")
    refs = [(f"{ORG}/store", n) for n in (1, 2, 3)]

    async def fetch():
        return GitHubMetadata({"head": HEAD}, terminal=False)

    for ref in refs[:2]:
        await cache.resolve(merge_checks.cache_key(*ref), fetch)
    asked: list = []

    class Resolver:
        def __init__(self, **kwargs):
            pass

        async def refresh_merge_checks(self, wanted, *, limit):
            asked.extend(list(wanted)[:limit])
            return 0

    monkeypatch.setattr(issue_context, "GitContextResolver", Resolver)
    context = issue_context.IssueResolver.__new__(issue_context.IssueResolver)
    context._metadata = cache
    await context.refresh_merge_checks(refs, limit=1)
    assert asked == [refs[2]], "the one never read goes first"


def _live(*, reported=(RAN,), head: str = HEAD, base: str = "master", refused: bool = True):
    """The answer the deck's own merge login got for the #5536 pull request: a ruleset names
    the required check in ``refUpdateRule``; the App is refused ``branchProtectionRule``."""
    answer = {
        "data": {
            "repository": {
                "pullRequest": {
                    "state": "OPEN",
                    "headRefOid": head,
                    "baseRef": {
                        "name": base,
                        "refUpdateRule": {"requiredStatusCheckContexts": [REQUIRED]},
                        "branchProtectionRule": None,
                    },
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": head,
                                    "statusCheckRollup": {
                                        "contexts": {
                                            "pageInfo": {"hasNextPage": False},
                                            "nodes": [
                                                {"__typename": "StatusContext", "context": name}
                                                for name in reported
                                            ],
                                        }
                                    },
                                }
                            }
                        ]
                    },
                }
            }
        }
    }
    if refused:
        answer["errors"] = [
            {
                "type": "FORBIDDEN",
                "path": ["repository", "pullRequest", "baseRef", "branchProtectionRule"],
                "message": "Resource not accessible by integration",
            }
        ]
    return answer


def test_release_evidence_counts_only_a_whole_answer_about_this_head_and_base():
    """#5536: only drone/push reported, the ruleset requires drone/pr, and the deck called the
    head green; GitHub refused the merge. The release reads the missing check, and anything
    short of a whole answer about exactly this head and base is unknown, never green."""
    read = merge_checks.release_evidence
    known, unknown = merge_checks.KNOWN, merge_checks.UNKNOWN
    assert read(_live(), head=HEAD, base="master") == (known, (REQUIRED,))
    assert read(_live(reported=(RAN, REQUIRED)), head=HEAD, base="master") == (known, ())
    # The App's refused classic field alone is no gap; a readable classic rule still counts.
    classic = _answer(reported=(RAN,), required=(REQUIRED,))
    classic["data"]["repository"]["pullRequest"]["baseRef"]["name"] = "master"
    assert read(classic, head=HEAD, base="master") == (known, (REQUIRED,))
    # No rule at all on an unprotected base clears, from a whole answer.
    bare = _live(refused=False)
    bare["data"]["repository"]["pullRequest"]["baseRef"]["refUpdateRule"] = None
    assert read(bare, head=HEAD, base="master") == (known, ())
    # A list cut off at 100 checks holds nothing, whether or not the first page holds every
    # required check: the approved exception (#5536 design point 2, #5552 review).
    cut = _live(reported=(RAN, REQUIRED))
    rollup = cut["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]
    rollup["statusCheckRollup"]["contexts"]["pageInfo"]["hasNextPage"] = True
    assert read(cut, head=HEAD, base="master") == (merge_checks.CUT_OFF, ())
    rollup["statusCheckRollup"]["contexts"]["nodes"].pop()
    assert read(cut, head=HEAD, base="master") == (merge_checks.CUT_OFF, ())
    # A rule whose list is null requires no status check (#5552 helpers), as ``parse`` reads it.
    empty = _live(refused=False)
    empty["data"]["repository"]["pullRequest"]["baseRef"]["refUpdateRule"] = {
        "requiredStatusCheckContexts": None
    }
    assert read(empty, head=HEAD, base="master") == (known, ())
    # Nothing reported yet is a whole answer: every required check is missing.
    none = _live()
    none["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"][
        "statusCheckRollup"
    ] = None
    assert read(none, head=HEAD, base="master") == (known, (REQUIRED,))
    # Unknown: no answer, another base (a retarget), another head, another last commit, an
    # error on anything but the classic field, a rule field not asked for.
    assert read(None, head=HEAD, base="master") == (unknown, ())
    assert read({"data": {"repository": None}}, head=HEAD, base="master") == (unknown, ())
    assert read(_live(), head=HEAD, base="release") == (unknown, ())
    assert read(_live(), head="0" * 40, base="master") == (unknown, ())
    moved = _live()
    moved["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["oid"] = "1" * 40
    assert read(moved, head=HEAD, base="master") == (unknown, ())
    other = _live()
    other["errors"][0]["path"] = ["repository", "pullRequest", "baseRef", "refUpdateRule"]
    assert read(other, head=HEAD, base="master") == (unknown, ())
    unasked = _live()
    del unasked["data"]["repository"]["pullRequest"]["baseRef"]["refUpdateRule"]
    assert read(unasked, head=HEAD, base="master") == (unknown, ())
    assert "name" in merge_checks.QUERY.split("baseRef {", 1)[1].split("}", 1)[0]
