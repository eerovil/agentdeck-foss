"""The deck opens an epic's release before any press, and shows where it stands (#5269)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentdeck import epic_prepare, work_keeper
from agentdeck.db import open_db
from agentdeck.epic_branch import Layout
from agentdeck.epic_prepare import EpicPrepareService, release_epic
from agentdeck.models import PullRequestRef
from agentdeck.web import services_hooks
from agentdeck.web.work_view import _release_facts, _release_line
from agentdeck.webhook_tailer import Delivery
from agentdeck.work import WorkRef
from agentdeck.work_facts import OutputFact, work_facts

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
EPIC = WorkRef("o/code", 7)
PULLS = ["o/code#20", "o/app#21"]


class Release:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.answer = {"refs": PULLS, "text": "AgentDeck: opened.", "approve": False}
        self.store = SimpleNamespace(works={}, get=lambda work_id: self.store.works.get(work_id))

    def handles(self, work_id):
        return work_id.startswith("github_issue:o/code#")

    async def prepare_release(self, work_id, repositories, trackers=None):
        self.calls.append(("prepare", work_id, repositories))
        return dict(self.answer)

    async def release_press(self, *_args):
        raise AssertionError("pressed")

    async def request_merge(self, *_args, **_kwargs):
        raise AssertionError("a Merge with no press")

    async def evaluate(self, work_id):
        self.calls.append(("evaluate", work_id))
        return "in review"


@pytest.fixture
def app(monkeypatch):
    registered: list[PullRequestRef] = []
    noted = []
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_release=Release(),
            work_router=SimpleNamespace(note_registered=lambda *ref: noted.append(ref)),
            app_state=SimpleNamespace(pull_requests_for=lambda key: tuple(registered)),
        ),
        registered=registered,
        noted=noted,
        stored=True,
    )

    def register(app_, leg, refs):
        assert leg == "epic-leg"
        if app.stored:
            registered.extend(refs)
        return app.stored

    monkeypatch.setattr(services_hooks, "register_pulls", register)
    monkeypatch.setattr(work_keeper, "owner_chat", lambda state, ref: "chat")
    monkeypatch.setattr(
        work_keeper, "current_leg", lambda state, chat: SimpleNamespace(key="epic-leg")
    )
    return app


async def opened(app):
    return await release_epic(app, EPIC, Layout(), press=False)


async def test_with_no_press_the_release_is_opened_and_registered_once_and_never_merged(app):
    outcome, text = await opened(app)
    assert outcome == "done" and "in review" in text
    assert [(ref.number, ref.work_id) for ref in app.registered] == [
        (20, EPIC.work_id),
        (21, EPIC.work_id),
    ]
    assert len(app.noted) == 2, "each is reviewed now"
    assert await opened(app) == (outcome, text)
    assert len(app.registered) == 2 and len(app.noted) == 2, "a repeat writes nothing"


async def test_a_release_not_all_open_or_not_stored_registers_nothing(app, monkeypatch):
    app.state.work_release.answer["unfinished"] = "sub-issue o/code#8 has no pull request"
    outcome, text = await opened(app)
    assert outcome == "waiting" and "o/code#8" in text and app.registered == []
    app.state.work_release.answer.pop("unfinished")
    app.stored = False
    outcome, text = await opened(app)
    assert outcome == "uncertain" and "not stored" in text and app.noted == []
    assert "press" not in text, "nobody pressed Release"
    monkeypatch.setattr(work_keeper, "owner_chat", lambda state, ref: None)
    app.state.work_release.calls.clear()
    assert (await opened(app))[0] == "failed" and app.state.work_release.calls == []


async def test_the_sweep_and_a_changed_pull_request_prepare_the_open_epics(app, monkeypatch):
    """Only the epics of issue repositories whose Works this deck releases."""
    asked, done = [], []

    async def read_open_epics(repository):
        asked.append(repository)
        if len(asked) == 3:
            raise OSError("502")
        return [7, 9]

    async def prepare(app_, ref, layout, *, press):
        done.append((ref.work_id, press))
        if ref.number == 7:
            raise OSError("one epic's failure does not stop the next")
        return "done", ""

    monkeypatch.setattr(epic_prepare, "read_open_epics", read_open_epics)
    monkeypatch.setattr(epic_prepare, "release_epic", prepare)
    layout = Layout(trackers={"o/code": (), "o/elsewhere": ()})
    service = EpicPrepareService(app, None, layout=lambda: layout)
    await service.sweep()
    await service.run_due()
    assert asked == ["o/code"]
    assert done == [("github_issue:o/code#7", False), ("github_issue:o/code#9", False)]

    def change(base, head, event="pull_request"):
        pull = {"base": {"ref": base}, "head": {"ref": head}}
        done.clear()
        service.apply(
            Delivery("o/app", "1", event, "", {}, json.dumps({"pull_request": pull}).encode(), 0)
        )

    change("epic/7", "agent/issue-8")  # a part merged
    await service.run_due()
    assert [work for work, _press in done] == ["github_issue:o/code#7"]
    change("master", "epic/9")  # the release itself, closed or a draft
    await service.run_due()
    assert [work for work, _press in done] == ["github_issue:o/code#9"]
    for args in (("epic/8", "x"), ("master", "x"), ("epic/7", "x", "push")):
        change(*args)
        await service.run_due()
        assert done == [], args
    # An unread list keeps the last one, so a change is still heard.
    await service.sweep()
    await service.sweep()
    await service.run_due()
    change("epic/7", "x")
    await service.run_due()
    assert len(done) == 1


@pytest.mark.parametrize("webhook", [True, False])
async def test_the_service_runs_by_its_timer_and_stops(app, monkeypatch, tmp_path, webhook):
    ran = asyncio.Event()

    async def read_open_epics(repository):
        return [7]

    async def prepare(*_args, **_kwargs):
        ran.set()
        return "done", ""

    monkeypatch.setattr(epic_prepare, "read_open_epics", read_open_epics)
    monkeypatch.setattr(epic_prepare, "release_epic", prepare)
    service = EpicPrepareService(
        app,
        tmp_path if webhook else None,
        layout=lambda: Layout(trackers={"o/code": ()}),
        settle_s=0,
    )
    service.start()
    await asyncio.wait_for(ran.wait(), 2)
    await service.stop()
    assert service._tasks == []


def test_registrations_are_stored_all_or_none(tmp_path):
    db = open_db(str(tmp_path / "db.sqlite"), 30)
    one, two = (PullRequestRef("o/code", n, work_id=EPIC.work_id) for n in (20, 21))

    def stored():
        return {
            (key, ref.number) for key, refs in db.load_session_pull_requests().items()
            for ref in refs
        }  # fmt: skip

    with db._lock, db._conn:
        db._conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON session_pull_requests"
            " WHEN NEW.number = 21 BEGIN SELECT RAISE(ABORT, 'busy'); END"
        )
    assert not db.register_chat_pull_requests("leg", ("old", "leg"), (one, two))
    assert stored() == set()
    with db._lock, db._conn:
        db._conn.execute("DROP TRIGGER refuse")
    assert db.register_chat_pull_requests("old", (), (one,))
    assert db.register_chat_pull_requests("leg", ("old", "leg"), (one, two))
    assert stored() == {("leg", 20), ("leg", 21)}


# --- what the Work page says ---


def card(*numbers, state="open", over=False, **fields):
    outputs = tuple(
        SimpleNamespace(
            is_open=state == "open",
            state=state,
            repository="O/Code",
            number=n,
            label=f"code#{n}",
        )
        for n in numbers
    )
    derived = SimpleNamespace(kind=fields.pop("kind", ""), ready_pr=None)
    return SimpleNamespace(
        work_id=EPIC.work_id,
        epic_release=not over,
        epic_merges="by Merge" if over else "",
        outputs=outputs,
        derived=derived,
        **fields,
    )


@pytest.mark.parametrize(
    "entry, shown, said",
    [
        ({}, card(), "Release not open yet: the deck opens it once every part is in epic/7."),
        (
            {"release_prepare": {"text": "the epic is not finished: sub-issue o/code#8 is open"}},
            card(),
            "Release not open yet: the epic is not finished: sub-issue o/code#8 is open.",
        ),
        (
            {"release_prepare": {"text": "already released"}},
            card(31, over=True),
            "Release done: everything in epic/7 is released.",
        ),
        (
            {"release_prepare": {"text": "epic/7 has commits after its release", "over": True}},
            card(31, over=True),
            "Release done, but epic/7 has commits after its release.",
        ),
        (  # ahead again while a later pull request is open: that one merges first
            {"release_prepare": {"text": "the Work has other open pull requests: o/code#31"}},
            card(31, over=True),
            "Release not open yet: the Work has other open pull requests: o/code#31.",
        ),
        ({"release_set": {"pulls": ["o/code#20"]}}, card(20, state="merged"), "Release merged."),
        (
            {"release_set": {"pulls": ["o/code#20"]}},
            card(20, 31),
            "Release under review: code#20. Nothing merges until you press Release.",
        ),
        (
            {"release_set": {"pulls": ["o/code#20"]}},
            card(20, kind="ready"),
            "Release ready: one press of Release merges code#20.",
        ),
        (
            {"release_set": {"pulls": ["o/code#20"], "after": ["o/code#8"]}},
            card(20, kind="ready"),
            "Release ready: one press of Release merges code#20."
            " Left for after the release: o/code#8.",
        ),
        (  # its label came off since: it holds the release, so it is not left for after it
            {
                "release_set": {"pulls": ["o/code#20"], "after": ["o/code#8"]},
                "release_prepare": {"text": "o/code#8 is missing"},
            },
            card(20),
            "Release open, but it waits: o/code#8 is missing. Nothing merges before that.",
        ),
        (
            {"release_set": {"pulls": ["o/code#20"]}, "asked": {"pulls": {}, "at": 1}},
            card(20, kind="ready"),
            "Release pressed: code#20 merges once it is reviewed and green.",
        ),
        (
            {"release_set": {"pulls": ["o/code#20", "o/code#21"]}, "asked": {"pulls": {}, "at": 1}},
            card(20, 21),
            "Release pressed: code#20, code#21 merge once every one is reviewed and green.",
        ),
        (
            {"release_set": {"pulls": ["o/code#20"]}, "release_prepare": {"text": "a late part"}},
            card(20),
            "Release open, but it waits: a late part. Nothing merges before that.",
        ),
    ],
)
def test_the_page_says_where_the_release_stands(app, entry, shown, said):
    app.state.work_release.store.works[EPIC.work_id] = entry
    assert _release_line(app, shown) == said
    shown.epic_release, shown.epic_merges = False, ""
    assert _release_line(app, shown) == ""


def test_an_epic_the_deck_releases_has_release_as_its_merge(app):
    facts = work_facts(EPIC, record={"labels": ["epic-branch"], "state": "open"})
    assert _release_facts(app, facts, EPIC.work_id, None).epic_release is True
    # Nothing is left to release (#5317): a later pull request of the epic merges by Merge.
    over = _release_facts(app, facts, EPIC.work_id, {"release_prepare": {"text": "", "over": True}})
    assert over.epic_release is False and "release is done" in over.epic_merges
    # Not its release either: ahead or not released yet, an ordinary pull request is open, and
    # Release refuses until it is in. Never while its release, or one unread, is open.
    for branches, state, release in [
        (["agent/issue-9"], "open", False),
        (["agent/issue-9"], "merged", True),
        (["epic/8"], "open", False),
        (["epic/7"], "open", True),
        (["agent/issue-9", "epic/7"], "open", True),
        (["agent/issue-9", ""], "open", True),
    ]:
        opened = tuple(
            OutputFact(f"u{n}", "o/code", n, "registered", state, "a" * 40, head_branch=branch)
            for n, branch in enumerate(branches, 30)
        )
        seen = _release_facts(app, replace(facts, outputs=opened), EPIC.work_id, {})
        assert (seen.epic_release, not seen.epic_merges) == (release, release), branches
    plain = work_facts(WorkRef("o/code", 8), record={"labels": ["work"], "state": "open"})
    assert _release_facts(app, plain, plain.ref.work_id, None).epic_release is False
