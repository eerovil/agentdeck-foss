"""A new Work's first message names the epics its issue may belong under (#5594)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentdeck import epic_offer, work_start
from agentdeck.epic_branch import EpicBase, Layout
from agentdeck.github_cache import GitHubMetadata, GitHubMetadataCache
from agentdeck.issue_context import IssueResolver
from agentdeck.work import WorkRef

TRACKER = "Acme/issues"


def _record(title: str, done: int, total: int, *labels: str, state: str = "open", **more) -> dict:
    # ``kanban._ISSUE_JQ``'s shape, as the cache holds it.
    counts = {"completed": done, "percent_completed": 0, "total": total}
    return {"title": title, "state": state, "labels": list(labels), "subIssues": counts, **more}


@pytest.fixture
def deck(tmp_path, monkeypatch):
    cache = GitHubMetadataCache(tmp_path / "cache.db")
    rows = {
        "acme/issues#10": _record("EPIC: chat", 27, 39, "parked"),
        "acme/issues#11": _record("Receiving", 5, 6, "epic-branch"),
        # Closed at its release, still gathering follow-ups; and closed with nothing left.
        "acme/issues#12": _record("EPIC: robot", 23, 27, state="closed"),
        "acme/issues#13": _record("Old epic", 4, 4, state="closed"),
        "acme/issues#14": _record("A map", 1, 3, "wayfinder:map"),
        "acme/issues#15": _record(
            "A part", 0, 1, parent="https://api.github.com/repos/Acme/issues/issues/10"
        ),
        # Opted in and open, its counts unread: an epic still.
        "acme/issues#19": {"title": "N", "state": "open", "labels": ["epic-branch"]},
        "acme/issues#16": _record("Plain", 0, 0),
        "acme/issues#17": {"title": "Unread counts", "state": "open", "subIssues": None},
        "acme/issues2#18": _record("Another repository", 0, 2),
    }
    for key, row in rows.items():
        assert cache.offer(f"issue:v1:{key}", GitHubMetadata(row, terminal=False))
    layout = Layout(trackers={"acme/web": (TRACKER,), "acme/issues": (TRACKER,)})
    monkeypatch.setattr(work_start, "epic_layout", lambda app: layout)
    issues = IssueResolver(poller_root=tmp_path, metadata_cache=cache)
    return SimpleNamespace(state=SimpleNamespace(issues=issues)), cache


async def _offer(app, ref: WorkRef, epic: EpicBase | None = None, labels=()) -> str:
    return await epic_offer.epic_offer(app, ref, labels=labels, epic=epic or EpicBase())


@pytest.mark.parametrize(
    ("repository", "branch"),
    # ``epic_base`` gives a part in another repository no epic branch, so none is named there.
    [(TRACKER, " (own branch `epic/11`)"), ("Acme/web", "")],
    ids=["tracker", "code repository"],
)
async def test_the_epics_in_use_are_named_newest_first(deck, repository, branch):
    text = await _offer(deck[0], WorkRef(repository, 99))

    named = text.partition("in use here: ")[2].partition(". Once")[0]
    assert named.lower() == (
        f"acme/issues#19{branch.replace('11', '19')}; acme/issues#12; "
        f"acme/issues#11{branch}; acme/issues#10"
    )
    loop = "for epic in acme/issues/issues/19 acme/issues/issues/12 "
    assert loop in text.lower()
    # Its author can edit a title, so none is put among the agent's instructions.
    assert not any(title in text for title in ("robot", "Receiving", "EPIC: chat"))
    # Its own issue is the child, by database id; a link alone never moves its branch.
    assert f"gh api repos/{repository.lower()}/issues/99 -q .id" in text
    assert ("Linking does not change the branch" in text) == bool(branch)
    assert (f"/api/works/{repository.lower()}/99/epic-base" in text) == bool(branch)


async def test_an_epic_opted_in_before_its_first_part_is_named_while_open(deck):
    app, cache = deck
    unread = {"title": "x", "labels": ["epic-branch"], "state": "closed", "subIssues": None}
    rows = {
        21: _record("New", 0, 0, "epic-branch"),
        22: _record("New", 0, 0, "epic-branch", state="closed"),
        23: unread | {"state": "open"},
        24: unread,
    }
    for number, row in rows.items():
        cache.offer(f"issue:v1:acme/issues#{number}", GitHubMetadata(row, terminal=False))
    text = (await _offer(app, WorkRef(TRACKER, 99))).lower()
    assert [n for n in rows if f"acme/issues#{n}" in text] == [21, 23]


@pytest.mark.parametrize(
    ("ref", "epic", "labels"),
    [
        (WorkRef(TRACKER, 99), EpicBase(parent=f"{TRACKER}#10"), ()),
        (WorkRef(TRACKER, 99), EpicBase(problem="its parent issue could not be read"), ()),
        (WorkRef("acme/issues", 10), EpicBase(), ()),
        (WorkRef(TRACKER, 13), EpicBase(), ()),
        (WorkRef(TRACKER, 14), EpicBase(), ()),
        (WorkRef(TRACKER, 19), EpicBase(), ()),
        (WorkRef(TRACKER, 99), EpicBase(), ("wayfinder:map",)),
        (WorkRef("acme/other", 99), EpicBase(), ()),
    ],
    ids=[
        "has a parent",
        "parent unread",
        "is an epic",
        "is a finished epic",
        "is a cached map",
        "opted in, counts unread",
        "is a map",
        "no epics here",
    ],
)
async def test_no_line_for_an_issue_with_nowhere_to_go(deck, ref, epic, labels):
    assert await _offer(deck[0], ref, epic, labels) == ""


async def test_a_failed_read_leaves_the_line_out(deck, monkeypatch):
    app, _cache = deck

    def broken(*_args, **_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(app.state.issues, "cached_parents", broken)
    assert await _offer(app, WorkRef(TRACKER, 99)) == ""
    assert await _offer(SimpleNamespace(state=SimpleNamespace()), WorkRef(TRACKER, 99)) == ""


def test_the_cached_rows_are_found_by_their_stored_text(deck):
    found = deck[0].state.issues.cached_parents([TRACKER], label="epic-branch")
    assert sorted(number for _repository, number in found) == [10, 11, 12, 13, 14, 15, 16, 19]
