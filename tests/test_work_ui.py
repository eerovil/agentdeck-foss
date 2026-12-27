"""Work is the dashboard's primary object (#2147).

One card per Work however many chats or legs it has; attention, workspace, verification and
outputs at Work level; chats and sessions kept reachable but secondary; activity no Work owns
kept visible.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx
import pytest

from agentdeck.chat_use import ChatUse
from agentdeck.config import WorkControllerConfig
from agentdeck.job_view import build_view
from agentdeck.models import (
    BACKGROUND_AGENT_ACTIVITY,
    BACKGROUND_TASK_ACTIVITY,
    IssueRef,
    PullRequestRef,
    Session,
    SessionStatus,
)
from agentdeck.poller_engine.workspace import WorkspaceSnapshot
from agentdeck.poller_ops import BoardScope, BoardView
from agentdeck.triage import AssistantInsight, AssistantView
from agentdeck.web.render import SESSION_FRAGMENTS_BY_NAME, SessionView
from agentdeck.work import WorkRef
from agentdeck.work_controller.view import Blocker, ControllerView
from agentdeck.work_overview import (
    VerificationSummary,
    WorkChat,
    attribute_insights,
    build_work_card,
    compact_workspace,
    newest_chat_use,
    summarize_verification,
    work_href,
)
from agentdeck.work_story import ATTENTION, CHAT_ACTION, CHAT_QUESTION, work_status
from agentdeck.work_workspace import (
    RepositoryRole,
    RunVerification,
    WorkPullRequest,
    WorkRepositoryContext,
    WorkspaceEvidence,
    WorkspaceProvenance,
    WorkWorkspace,
)
from agentdeck.work_workspace_claims import WorkspaceClaim

WORK = WorkRef("eerovil/agentdeck", 2147)
OTHER = WorkRef("eerovil/agentdeck", 2150)
UNSTARTED = WorkRef("eerovil/agentdeck", 2160)  # an open issue no agent works on yet
NOW = datetime.now(UTC)
_EMPTY = hashlib.sha256(b"").hexdigest()


@pytest.fixture(autouse=True)
def whole_front_page(request, monkeypatch):
    """The front page waits for its Work list however slow this host is (#5773).

    The page gives up on a slow build after 0.3 s, so on a loaded host a test that reads
    rows from it could fail. The wait ends when the list lands, so this costs no time.
    The short wait itself is tested in ``test_work_status_log``, and a browser test keeps it.
    """
    if request.node.get_closest_marker("browser") is None:
        monkeypatch.setattr("agentdeck.web.routes_pages.FRESH_WAIT_S", 30.0)


def _session(key: str, **fields) -> Session:
    account, _, session_id = key.rpartition(":")
    fields.setdefault("status", SessionStatus.IDLE)
    fields.setdefault("last_activity", NOW - timedelta(minutes=5))
    return Session(key=key, account_key=account, session_id=session_id, **fields)


def _board() -> BoardView:
    return BoardView(scopes=(BoardScope("agentdeck", org="eerovil"),))


def _app(tmp_path, *, board: BoardView | None = None):
    from test_web import _app_with_state

    app = _app_with_state(tmp_path)
    app.state.issues.read_board = lambda: board or BoardView()
    # No issue record unless a test gives one: the metadata cache is the host's own.
    app.state.issues.cached_issues = lambda refs: {}
    # No open blocker unless a test gives one: the live read is the host's own gh (#4216).
    app.state.open_blockers = _no_blockers
    return app


async def _no_blockers(repository, number):
    return []


def _closed(app, when_by_number: dict, *, updated: dict | None = None) -> None:
    """Cached issue records for closed issues: ``closedAt`` is GitHub's close time, and
    ``updatedAt`` may be later, as a comment on a closed issue makes it."""
    updated = updated or {}

    def lookup(refs):
        return {
            (repository, number): {
                "title": f"Issue {number}",
                "state": "closed",
                "is_pr": False,
                "closedAt": when_by_number[number].isoformat(),
                "updatedAt": updated.get(number, when_by_number[number]).isoformat(),
            }
            for repository, number in refs
            if number in when_by_number
        }

    app.state.issues.cached_issues = lookup


def _add(app, key: str, *issues: WorkRef, **fields) -> str:
    state = app.state.app_state
    state.update_session(_session(key, **fields))
    if issues:
        state.set_issues(key, tuple(IssueRef(w.repository, w.number) for w in issues))
    return key


def _insight(key: str, kind: str = "needs_input") -> AssistantInsight:
    return AssistantInsight(session_key=key, kind=kind, headline=f"{key} needs you")


def _hold(app, *refs: WorkRef) -> None:
    """The Work Controller holds each Work for the owner: in Needs you, with nothing asked.
    Read as the deck reads it, from the services process's answer; another Work of the
    repository was never run."""
    blocker = {"cause": "Held for a person", "party": "owner", "next_step": "decide on it"}
    held = {ref.work_id: {"status": "blocked", "blockers": [blocker]} for ref in refs}

    class Link:
        async def call(self, _service, _name, _args, kwargs):
            return {w: held.get(w, {"not_run": True}) for w in kwargs["work_ids"]}

    app.state.controller_link = Link()
    app.state.config.work_controller = WorkControllerConfig(
        enabled=True,
        repositories=[{"repository": r} for r in sorted({ref.repository for ref in refs})],
    )


def _attention(app, *insights: AssistantInsight) -> None:
    app.state.assistant.config.enabled = True
    app.state.assistant.view = AssistantView(state="ready", insights=tuple(insights))


def _snap(repository: str, head: str) -> WorkspaceSnapshot:
    return WorkspaceSnapshot(
        root=f"/w/{repository.rsplit('/', 1)[-1]}",
        head=head,
        staged_sha256=_EMPTY,
        tracked_diff_sha256=_EMPTY,
        untracked_sha256=_EMPTY,
        repository=repository,
    )


def _check(run_id: str, *, verified: bool, head: str = "a" * 40, state: str = "done"):
    return RunVerification(
        job_id=f"job-{run_id}-{head[:3]}",
        run_id=run_id,
        state=state,
        verified=verified,
        tested=(("eerovil/agentdeck", _snap("eerovil/agentdeck", head)),),
    )


def _workspace(*heads: str, pulls=()) -> WorkWorkspace:
    return WorkWorkspace(
        work_id=WORK.work_id,
        repositories=(
            WorkRepositoryContext(
                repository="eerovil/agentdeck",
                roles=(RepositoryRole.SOURCE,),
                heads=heads,
                pull_requests=tuple(pulls),
            ),
        ),
    )


async def _overview(app):
    from agentdeck.web.work_view import load_work_overview

    return await load_work_overview(app, now=NOW)


def _card_of(overview, work: WorkRef):
    return next(card for card in overview.cards if card.work_id == work.work_id)


# --- one card per Work ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_work_with_many_chats_is_one_card(tmp_path):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    _add(app, "codex:test:review", WORK)
    _add(app, "claude_code:test:helper", WORK)

    overview = await _overview(app)

    cards = [card for card in overview.cards if card.work_id == WORK.work_id]
    assert len(cards) == 1
    assert (cards[0].chat_count, cards[0].working_count) == (3, 1)
    assert cards[0].href == "/works/github_issue:eerovil%2Fagentdeck%232147"


@pytest.mark.asyncio
async def test_a_command_left_running_in_the_background_is_not_the_work_working(tmp_path):
    """#2783: a dev server a chat started keeps the chat "Background task", never the Work."""
    app = _app(tmp_path)
    _add(app, "claude_code:test:server", WORK, thinking=True, title="Dev server",
         activity=BACKGROUND_TASK_ACTIVITY)
    _add(app, "claude_code:test:worker", WORK, thinking=True, title="Worker",
         activity="Using tools")

    card = _card_of(await _overview(app), WORK)
    assert card.working_count == 1
    assert [title for title, _ in card.working_chats] == ["Worker"]

    app.state.app_state.update_session(
        _session("claude_code:test:worker", thinking=False)
    )
    assert _card_of(await _overview(app), WORK).working_count == 0


@pytest.mark.asyncio
async def test_a_helper_agent_keeps_the_work_working_beside_a_background_command(tmp_path):
    """#2783 review: the chat's own label names the dev server, but its helper agent works."""
    app = _app(tmp_path)
    parent = _add(app, "claude_code:test:server", WORK, thinking=True, title="Dev server",
                  activity=BACKGROUND_TASK_ACTIVITY, status=SessionStatus.LIVE)
    _add(app, "claude_code:test:helper", thinking=True, activity="Using tools",
         parent_session_key=parent, status=SessionStatus.LIVE)

    card = _card_of(await _overview(app), WORK)
    assert card.working_count == 1
    assert [title for title, _ in card.working_chats] == ["Dev server"]

    app.state.app_state.update_session(_session("claude_code:test:helper", thinking=False,
                                                parent_session_key=parent))
    assert _card_of(await _overview(app), WORK).working_count == 0


@pytest.mark.asyncio
async def test_without_a_cached_issue_the_title_is_the_dispatched_chats(tmp_path):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", title="Promote Work to the UI",
         issue_url="https://github.com/eerovil/agentdeck/issues/2147")
    _add(app, "codex:test:helper", WORK, title="A helper", last_activity=NOW)

    assert _card_of(await _overview(app), WORK).title == "Promote Work to the UI"


@pytest.mark.asyncio
async def test_one_chat_in_two_works_shows_on_both_but_owns_neither_attention(tmp_path):
    app = _app(tmp_path)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    _attention(app, _insight(shared))

    overview = await _overview(app)

    assert {card.work_id for card in overview.cards} == {WORK.work_id, OTHER.work_id}
    # The chat cannot say which Work its problem is about, so neither card claims it.
    assert _card_of(overview, WORK).attention == ()
    assert _card_of(overview, OTHER).attention == ()
    projection = app.state.app_state.work_projection()
    assert attribute_insights([_insight(shared)], projection, {}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "shown", "background"),
    [
        ("question", CHAT_QUESTION, None),
        ("command", CHAT_ACTION, None),
        # Claude's own background work keeps the chat thinking after its turn ended.
        ("question", CHAT_QUESTION, BACKGROUND_AGENT_ACTIVITY),
        ("question", CHAT_QUESTION, BACKGROUND_TASK_ACTIVITY),
    ],
)
async def test_an_open_box_of_a_chat_in_two_works_waits_on_both(
    tmp_path, monkeypatch, kind, shown, background
):
    """#5998: the chat registered a second issue, and its open box vanished from both Works,
    which said Waiting for the agent and Nothing needed."""
    from agentdeck.models import InteractionQuestion, PendingInteraction
    from agentdeck.providers import PROVIDERS
    from agentdeck.triage import CAUSE_PENDING_INTERACTION

    app = _app(tmp_path)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    box = PendingInteraction(
        id="box-1", kind=kind, thread_id="shared", turn_id=None, title="Claude is asking",
        questions=(InteractionQuestion("q1", "Scope", "Fix only the retry?"),),
    )
    pending = [box]
    monkeypatch.setattr(
        PROVIDERS["claude_code"], "pending_interaction", lambda account, session: pending[0]
    )
    # The chat stopped on the box with a test job it queued still running, as #5998's did.
    state = app.state.app_state
    session = replace(state.sessions[shared], question="Fix only the retry?")
    state.update_session(
        replace(session, thinking=True, activity=background) if background else session
    )
    state.set_job_queue(build_view([
        {"id": "j1", "state": "running", "command": ["pytest"], "session_key": shared,
         "submitted_at": 1.0, "started_at": 1.0},
    ]))
    app.state.assistant.config.enabled = True
    await app.state.assistant.refresh()
    assert [card.cause for card in app.state.assistant.view.insights] == [CAUSE_PENDING_INTERACTION]
    blocker = Blocker("no pull request", WORK.work_id, "agent", "Open a PR")
    view = ControllerView(known=True, status="blocked", blockers=(blocker,))

    overview = await _overview(app)
    for ref in (WORK, OTHER):
        status = work_status(replace(_card_of(overview, ref), controller=view))
        assert (status.tone, status.kind) == (ATTENTION, shown)
        assert "Fix only the retry?" in status.summary

    pending[0] = None  # answered or dismissed, and its job is done
    state.update_session(replace(session, question=None))
    state.set_job_queue(build_view([]))
    _attention(app)
    status = work_status(replace(_card_of(await _overview(app), WORK), controller=view))
    assert status.headline == "Agent stopped"


@pytest.mark.asyncio
async def test_a_job_its_chat_queued_reaches_the_works_card(tmp_path, monkeypatch):
    """#2573: the live queue reaches the card through the chat that submitted the job; a
    verification job (which reads as Verifying on its own Work), a finished one or another
    chat's does not."""
    from agentdeck.web import work_view

    app = _app(tmp_path, board=_board())
    mine = _add(app, "claude_code:test:mine", WORK, title="Implement it")
    _add(app, "claude_code:test:other", OTHER, title="Something else")
    stamp = NOW.timestamp()
    queue = [
        {"id": "j1", "state": "queued", "session_key": mine, "command": ["pytest", "-q"],
         "submitted_at": stamp - 300, "purpose": ""},
        {"id": "j2", "state": "running", "session_key": mine, "command": ["pytest"],
         "purpose": "verification", "work_id": OTHER.work_id, "run_id": "g"},
        {"id": "j3", "state": "done", "session_key": "claude_code:test:other",
         "command": ["pytest"], "purpose": ""},
    ]

    async def live_queue(_app):
        return queue

    async def with_evidence(_app, _work_ids, *, queue=None, listed=False):
        return list(queue if queue is not None else await live_queue(_app))

    # No Runtime here: the queue is what both the classification and the hydration read.
    monkeypatch.setattr(work_view, "runtime_queue", live_queue)
    monkeypatch.setattr(work_view, "runtime_jobs", with_evidence)

    async def current(_app, _queue):
        # Its turn ended: something current keeps a Work the deck does not run itself listed.
        return frozenset({WORK.work_id})

    monkeypatch.setattr(work_view, "current_work_ids", current)
    overview = await _overview(app)

    work = _card_of(overview, WORK)
    assert [(job.state, job.label) for job in work.jobs] == [("queued", "pytest -q")]
    assert _card_of(overview, OTHER).jobs == ()
    # Its tests are no job line, yet they wake the chat that queued them (#6106). No Run is
    # named, as on every verification job now, so the card has no verification to read.
    assert not _card_of(overview, OTHER).job_pending
    draft = ControllerView(
        known=True, status="blocked", blockers=(Blocker("draft", "o/r#1", "agent", ""),)
    )
    for state, headline in (
        ("queued", "Waiting for the agent"),
        ("running", "Waiting for the agent"),
        ("done", "Agent stopped"),
    ):
        queue[:] = [{"id": "j2", "state": state, "session_key": mine, "command": ["pytest"],
                     "purpose": "verification", "work_id": WORK.work_id}]
        work = _card_of(await _overview(app), WORK)
        assert (work.jobs, work.verification) == ((), None)
        assert work_status(replace(work, controller=draft)).headline == headline


@pytest.mark.asyncio
async def test_a_pass_reads_the_deckhand_states_once_for_every_card(tmp_path, monkeypatch):
    """#2841: the states are the same for every Work, so a pass walks the insights once —
    not once per card — and each card still gets its own chat's attention."""
    from agentdeck.web import render

    app = _app(tmp_path, board=_board())
    mine = _add(app, "claude_code:test:mine", WORK, title="Implement it")
    theirs = _add(app, "claude_code:test:theirs", OTHER, title="Something else")
    _add(app, "claude_code:test:third", WorkRef("eerovil/agentdeck", 2151), title="Third")
    _attention(app, _insight(mine, "waiting"), _insight(theirs, "finished"))
    real = render.assistant_insight_states
    calls: list[int] = []

    def counting(assistant):
        calls.append(1)
        return real(assistant)

    monkeypatch.setattr(render, "assistant_insight_states", counting)
    overview = await _overview(app)

    assert len(calls) == 1
    assert [item.session_key for item in _card_of(overview, WORK).attention] == [mine]
    assert [item.session_key for item in _card_of(overview, OTHER).attention] == [theirs]


@pytest.mark.asyncio
async def test_a_pass_reads_files_and_databases_off_the_event_loop(tmp_path, monkeypatch):
    """#2841: the board, backlog and control-DB reads of a rebuild run in a thread, so they
    do not hold every page request behind them; the in-memory snapshot stays on the loop."""
    import threading

    from agentdeck.web import work_view

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:mine", WORK, title="Implement it")
    loop_thread = threading.get_ident()
    read_on: list[int] = []
    real = work_view._board_and_backlog

    def recording(app_):
        read_on.append(threading.get_ident())
        return real(app_)

    monkeypatch.setattr(work_view, "_board_and_backlog", recording)
    overview = await _overview(app)

    assert read_on and loop_thread not in read_on
    assert _card_of(overview, WORK).title == "Implement it"


@pytest.mark.asyncio
async def test_a_works_attention_is_one_item_naming_its_chats(tmp_path):
    app = _app(tmp_path)
    first = _add(app, "claude_code:test:first", WORK)
    second = _add(app, "codex:test:second", WORK)
    alone = _add(app, "claude_code:test:alone")
    insights = (_insight(first), _insight(alone), _insight(second, "stalled"))
    _attention(app, *insights)

    work = _card_of(await _overview(app), WORK)
    assert [item.session_key for item in work.attention] == [first, second]
    assert work.needs_attention


@pytest.mark.asyncio
async def test_a_works_chats_in_two_projects_are_still_one_item(tmp_path):
    from pathlib import Path

    app = _app(tmp_path)
    here = _add(app, "claude_code:test:here", WORK, cwd=Path("/srv/code/agentdeck"))
    # A helper the Work's chat delegated to, working in another project's checkout.
    there = _add(app, "claude_code:test:there", cwd=Path("/srv/code/bazaar"))
    app.state.app_state.mark_delegated_session(there, here)
    other = _add(app, "claude_code:test:other", cwd=Path("/srv/code/bazaar"))
    insights = (_insight(there), _insight(other), _insight(here))
    _attention(app, *insights)
    assert app.state.app_state.sessions[there].project_name != (
        app.state.app_state.sessions[here].project_name
    )

    # The Work owns both chats' attention whatever project each works in; the loose chat
    # is its own.
    work = _card_of(await _overview(app), WORK)
    assert [item.session_key for item in work.attention] == [there, here]
    assert other not in {item.session_key for item in work.attention}


# --- workspace, verification, outputs ---------------------------------------------------------


def _claim(repository: str, purpose: str = "code", **fields) -> WorkspaceClaim:
    fields.setdefault("confirmed_at", "2026-09-24T08:00:00Z")
    return WorkspaceClaim(
        WORK.work_id, repository, purpose, f"/w/{repository}-{purpose}", branch="agent/x", **fields
    )


def test_the_compact_workspace_is_multi_repository_from_the_claims():
    lines, note = compact_workspace(
        [
            _claim("eerovil/agentdeck"),
            _claim("eerovil/agent-evidence", "evidence", confirmed_at=""),
            _claim("eerovil/trailhead", last_error="clone failed"),
        ],
    )
    assert [(line.repository, line.state, line.problem) for line in lines] == [
        ("eerovil/agent-evidence", "reserved", False),
        ("eerovil/agentdeck", "claimed", False),
        ("eerovil/trailhead", "error", True),
    ]
    assert note == ""  # a card's own worktree list is not read (#2195)
    assert compact_workspace(None) == ((), "workspace claims could not be read")


@pytest.mark.asyncio
async def test_the_card_shows_every_claimed_repository(tmp_path, monkeypatch):
    import agentdeck.web.work_view as view

    app = _app(tmp_path)
    # Working, so it is a listed Active row: only listed rows read their claims (#2219).
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    claims = [_claim("eerovil/agentdeck"), _claim("eerovil/trailhead", "code")]
    monkeypatch.setattr(view, "read_claims_of", lambda db, ids: dict.fromkeys(ids, claims))

    work = _card_of(await _overview(app), WORK)

    assert [line.repository for line in work.workspace] == [
        "eerovil/agentdeck",
        "eerovil/trailhead",
    ]


def test_only_the_current_runs_verified_job_says_verified():
    current = summarize_verification([_check("gen-2", verified=True)], "gen-2")
    assert (current.status, current.label) == (
        "verified", f"Verified eerovil/agentdeck@{'a' * 7}",
    )

    # An earlier Run's green job never covers the current Run.
    earlier = summarize_verification([_check("gen-1", verified=True)], "gen-2")
    assert earlier.status == "earlier"
    assert "the current Run has not" in earlier.label

    # The current Run's own newest job wins, even when an older Run's job was green.
    ours = summarize_verification(
        [_check("gen-2", verified=False, state="running"), _check("gen-1", verified=True)], "gen-2"
    )
    assert ours.status == "running"

    unproven = summarize_verification([_check("gen-2", verified=False)], "gen-2")
    assert unproven.status == "unproven" and "could not be proven" in unproven.label
    assert summarize_verification([], "gen-2") is None


def test_a_verified_commit_the_checkout_has_moved_past_is_stale():
    moved = summarize_verification(
        [_check("gen-2", verified=True, head="a" * 40)], "gen-2", _workspace("b" * 40)
    )
    assert moved.status == "stale"
    assert moved.moved == (("eerovil/agentdeck", "b" * 7),)
    assert "has moved to eerovil/agentdeck@bbbbbbb" in moved.label

    same = summarize_verification(
        [_check("gen-2", verified=True, head="a" * 40)], "gen-2", _workspace("a" * 40)
    )
    assert same.status == "verified"
    # An uninspected checkout proves nothing either way; the label still names the commit.
    unknown = summarize_verification([_check("gen-2", verified=True)], "gen-2", _workspace())
    assert isinstance(unknown, VerificationSummary) and unknown.status == "verified"


def test_a_verified_commit_the_pull_request_has_moved_past_names_both_heads():
    """abacus#1951 (#2327): GitHub merged the base into the branch three times; the checkout
    stayed at the tested commit, so only the pull request says the head moved."""
    from agentdeck.work_facts import OutputFact

    url = "https://github.com/Eerovil/Agentdeck/pull/7"
    moved_on = OutputFact(url, "Eerovil/Agentdeck", 7, "card", "open", head="b" * 40)
    found = summarize_verification(
        [_check("gen-2", verified=True, head="a" * 40)], "gen-2", _workspace("a" * 40),
        (moved_on,),
    )
    assert found.status == "verified"
    # The repository as its pull request spells it, not the lowercased Work id.
    assert found.tested == (("Eerovil/Agentdeck", "a" * 7),)
    assert found.superseded == (("Eerovil/Agentdeck", "b" * 7),)
    assert found.label == (
        "Verified Eerovil/Agentdeck@aaaaaaa; the pull request's head is now "
        "Eerovil/Agentdeck@bbbbbbb"
    )

    for same in (OutputFact(url, "Eerovil/Agentdeck", 7, "card", "open", head="a" * 40),
                 OutputFact(url, "Eerovil/Agentdeck", 7, "card", "open", head="A" * 7),
                 OutputFact(url, "Eerovil/Agentdeck", 7, "card", "open", head=""),
                 OutputFact(url, "Eerovil/Agentdeck", 7, "card", "merged", head="b" * 40),
                 OutputFact(url, "Eerovil/other", 7, "card", "open", head="b" * 40),
                 OutputFact(url, "Eerovil/Agentdeck", 7, "card", "open", head="b" * 5)):
        plain = summarize_verification(
            [_check("gen-2", verified=True, head="a" * 40)], "gen-2", None, (same,)
        )
        assert (plain.superseded, plain.label.startswith("Verified ")) == ((), True), same
        assert "head is now" not in plain.label, same

    # Two open pull requests in the repository: one still on the tested commit is enough.
    both = summarize_verification(
        [_check("gen-2", verified=True, head="a" * 40)], "gen-2", None,
        (moved_on, OutputFact(url + "8", "Eerovil/Agentdeck", 8, "card", "open", head="a" * 40)),
    )
    assert both.superseded == ()

    # A moved checkout is still stale, and says so rather than naming the pull request.
    stale = summarize_verification(
        [_check("gen-2", verified=True, head="a" * 40)], "gen-2", _workspace("c" * 40),
        (moved_on,),
    )
    assert (stale.status, stale.superseded) == ("stale", ())


def test_outputs_are_the_works_facts_whether_or_not_a_workspace_was_inspected():
    """The Work page inspects the checkout and the front page never does, so an inspected
    workspace must not add outputs one page shows and the other cannot (#2229): its pull
    requests stay in the workspace's own section."""
    from agentdeck.work_facts import work_facts

    claimed = WorkPullRequest(
        "eerovil/agent-evidence", 7, "https://github.com/eerovil/agent-evidence/pull/7",
        provenance=(WorkspaceProvenance(WorkspaceEvidence.WORK_CLAIM, WORK.work_id),),
    )
    chat_only = WorkPullRequest(
        "eerovil/agentdeck", 9, "https://github.com/eerovil/agentdeck/pull/9",
        provenance=(WorkspaceProvenance(WorkspaceEvidence.CHAT_SESSION, "claude_code:test:x"),),
    )
    open_pulls = [
        {"url": "https://github.com/eerovil/agentdeck/pull/2200", "closes": [WORK.source_key]}
    ]
    facts = work_facts(WORK, open_pulls=open_pulls)
    inspected = build_work_card(
        WORK, issue=None, title="t", facts=facts, workspace=_workspace(pulls=(claimed, chat_only))
    )
    front = build_work_card(WORK, issue=None, title="t", facts=facts)
    assert [output.label for output in inspected.outputs] == ["eerovil/agentdeck#2200"]
    assert inspected.outputs == front.outputs


@pytest.mark.asyncio
async def test_a_chat_local_pull_request_is_the_chats_not_the_works(tmp_path):
    app = _app(tmp_path)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    app.state.app_state.set_pull_requests(shared, (PullRequestRef("eerovil/agentdeck", 9),))

    overview = await _overview(app)

    assert _card_of(overview, WORK).outputs == ()
    assert _card_of(overview, OTHER).outputs == ()
    from agentdeck.web.work_view import load_work_detail

    detail = await load_work_detail(app, WORK, workspace=False)
    (chat,) = detail.chats
    assert chat.pull_requests == ("https://github.com/eerovil/agentdeck/pull/9",)
    assert chat.other_works == 1


@pytest.mark.asyncio
async def test_one_request_reads_every_listed_works_evidence_and_only_what_changed(tmp_path):
    """#6283: the web's reader against the Runtime's own answer, over real evidence files."""
    from test_run_workspace_evidence import _job as verified_job
    from test_run_workspace_evidence import _snap as evidence_snap

    from agentdeck.run_evidence import RunEvidenceLedger

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    _add(app, "claude_code:test:other", OTHER, thinking=True)
    ledger = RunEvidenceLedger(tmp_path / "evidence")

    def finish(job_id, ref, submitted_at):
        assert ledger.record(verified_job(
            evidence_snap("eerovil/agentdeck", "c" * 40),
            id=job_id, work_id=ref.work_id, run_id="gen-1", submitted_at=submitted_at,
        ))

    asked: list[set] = []
    sent: list[set] = []
    runtime = {"mode": "up"}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/job-evidence":
            return httpx.Response(200, json={"jobs": []})
        if runtime["mode"] == "down":
            raise httpx.ConnectError("gone")
        if request.method == "GET":
            asked.append({request.url.params["work_id"]})
            return httpx.Response(
                200, json={"evidence": ledger.rows(work_id=request.url.params["work_id"])}
            )
        if runtime["mode"] == "old":
            return httpx.Response(405)
        marks = json.loads(request.content)["marks"]
        changed = ledger.changed(marks)
        asked.append(set(marks))
        sent.append(set(changed))
        return httpx.Response(200, json={"changed": changed})

    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="http://agentdeck-runtime"
    )

    async def shown():
        asked.clear()
        sent.clear()
        overview = await _overview(app)
        return [
            getattr(_card_of(overview, ref).verification, "job_id", None) for ref in (WORK, OTHER)
        ]

    both = {WORK.work_id, OTHER.work_id}
    finish("j-1", WORK, 1.0)
    finish("j-2", OTHER, 1.0)
    assert await shown() == ["j-1", "j-2"]
    assert (asked, sent) == ([both], [both])
    # Nothing finished since: still one request, and nothing sent back.
    assert await shown() == ["j-1", "j-2"]
    assert (asked, sent) == ([both], [set()])
    # One Work's job finished: only its evidence is sent.
    finish("j-3", OTHER, 2.0)
    assert await shown() == ["j-1", "j-3"]
    assert (asked, sent) == ([both], [{OTHER.work_id}])
    # An unreachable Runtime shows no verification, never the remembered one.
    runtime["mode"] = "down"
    assert await shown() == [None, None]
    runtime["mode"] = "up"
    assert await shown() == ["j-1", "j-3"]
    # A Work that left the list is no longer held, and is read again if it returns.
    from agentdeck.web.work_view import runtime_jobs

    await runtime_jobs(app, [WORK.work_id], queue=[], listed=True)
    assert set(app.state.work_evidence) == {WORK.work_id}
    assert await shown() == ["j-1", "j-3"]
    assert (asked, sent) == ([both], [{OTHER.work_id}])
    # A Runtime from before the route answers one Work at a time.
    runtime["mode"] = "old"
    assert await shown() == ["j-1", "j-3"]
    assert sorted(map(sorted, asked)) == sorted([work_id] for work_id in both)


@pytest.mark.asyncio
async def test_the_card_names_the_newest_job(tmp_path):
    from test_run_workspace_evidence import _job as verified_job
    from test_run_workspace_evidence import _snap as evidence_snap

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    evidence = {WORK.work_id: [verified_job(evidence_snap("eerovil/agentdeck", "c" * 40),
                                            id="j-old", work_id=WORK.work_id, run_id="gen-1")]}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/job-evidence":
            return httpx.Response(200, json={"changed": {
                work_id: {"mark": "", "rows": rows} for work_id, rows in evidence.items()
            }})
        return httpx.Response(200, json={"jobs": []})

    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="http://agentdeck-runtime"
    )
    work = _card_of(await _overview(app), WORK)
    assert work.verification.status == "earlier"

    evidence[WORK.work_id].append(verified_job(
        evidence_snap("eerovil/agentdeck", "d" * 40),
        id="j-new", work_id=WORK.work_id, run_id="gen-2", submitted_at=2.0,
    ))
    work = _card_of(await _overview(app), WORK)
    # No Run is current any more (#3741): the newest job speaks only for the commit it tested.
    assert (work.verification.status, work.verification.job_id) == ("earlier", "j-new")
    assert work.verification.label == "An earlier Run verified eerovil/agentdeck@ddddddd"


@pytest.mark.asyncio
async def test_the_work_page_reads_only_its_own_rows_of_the_queue(tmp_path):
    """The whole queue is over a megabyte of finished jobs; one Work's page asks for its own
    rows (#2837), and a Runtime from before the filter, which sends everything, gives the same."""
    from test_run_workspace_evidence import _job as verified_job
    from test_run_workspace_evidence import _snap as evidence_snap

    from agentdeck.web.work_view import load_work_detail, runtime_queue

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK)
    mine = verified_job(evidence_snap("eerovil/agentdeck", "c" * 40),
                        id="j-mine", work_id=WORK.work_id, run_id="gen-2")
    queue = [
        mine,
        {"id": "j-other", "state": "done", "work_id": "github_issue:eerovil/agentdeck#1"},
        {"id": "j-plain", "state": "failed", "work_id": ""},
        {"id": "j-run", "state": "done", "work_id": "", "run_id": "gen-2"},
        {"id": "j-busy", "state": "running", "work_id": ""},
    ]
    asked: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/job-evidence":
            return httpx.Response(200, json={"evidence": []})
        asked.append(request.url.params.get("work_id"))
        return httpx.Response(200, json={"jobs": queue})  # an old Runtime: no filter

    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="http://agentdeck-runtime"
    )
    rows = await runtime_queue(app, work_id=WORK.work_id)
    assert [row["id"] for row in rows] == ["j-mine", "j-run", "j-busy"]

    asked.clear()
    await load_work_detail(app, WORK)
    assert asked == [WORK.work_id]


# --- activity no Work owns ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_manual_chat_stays_visible_outside_every_work(tmp_path):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    manual = _add(app, "claude_code:test:manual", thinking=True)
    stale = _add(app, "claude_code:test:ancient", last_activity=NOW - timedelta(days=3))

    overview = await _overview(app)

    assert [card.work_id for card in overview.cards] == [WORK.work_id]
    assert [chat.session_key for chat in overview.other] == [manual]
    assert overview.other[0].working
    assert stale not in {chat.session_key for chat in overview.other}


# --- the canonical route ----------------------------------------------------------------------


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


def test_the_canonical_work_route_and_its_lookups(tmp_path):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    client = _client(app)

    page = client.get(work_href(WORK.work_id))
    assert page.status_code == 200
    assert 'data-work-id="github_issue:eerovil/agentdeck#2147"' in page.text
    # Its own stream (#3228), told each live section's digest; the page's build is stored as
    # the stream's first, so a connect with nothing moved builds nothing.
    stream = re.search(r'sse-connect="(/events/works/[^"]+)"', page.text).group(1)
    assert "?sig=epic-" in stream and "message-" not in stream
    assert 'sse-swap="work-status"' in page.text and 'sse-swap="work-message"' not in page.text
    # The top bar has a stream of its own, and the deploy and job-queue pills ride it (#4852):
    # their slots sit inside that wrapper, still open (more spans opened than closed) at each.
    assert re.search(r'<body[^>]*sse-connect="/events/works/', page.text)
    after = page.text.split('class="topbar-live"', 1)[1]
    assert after.split(">", 1)[0] == ' sse-connect="/events/topbar"'
    for slot in ('id="deployment-status-slot" sse-swap="deployment"', 'id="job-queue-slot"'):
        before = after.split(slot, 1)[0]
        assert before.count("<span") + 1 > before.count("</span>"), slot

    for spelling in ("eerovil/agentdeck/2147", "github_issue:EeroVil/AgentDeck#2147"):
        moved = client.get("/works/" + quote(spelling, safe=":"), follow_redirects=False)
        assert moved.status_code == 307, spelling
        assert moved.headers["location"] == work_href(WORK.work_id)

    assert client.get(work_href(WorkRef("eerovil/agentdeck", 1).work_id)).status_code == 404
    assert client.get("/works/not-a-work").status_code == 404


def test_an_issue_link_opens_its_work_else_github(tmp_path, monkeypatch):
    """A chat's GitHub issue link goes through the deck (#5141): its Work when there is one."""
    app = _app(tmp_path)
    client = _client(app)

    def go(path):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["cache-control"] == "no-store"
        return response.headers["location"]

    # No Work: GitHub, at the comment the link named; a fragment of any other shape is dropped.
    plain = "https://github.com/eerovil/agentdeck/issues/2147"
    assert go("/issue-link/eerovil/agentdeck/2147") == plain
    named = go("/issue-link/eerovil/agentdeck/2147?anchor=issuecomment-9")
    assert named == f"{plain}#issuecomment-9"
    assert go("/issue-link/eerovil/agentdeck/2147?anchor=x%22y") == plain
    # A Work in the inventory, named in any case.
    app.state.app_state.db.record_works([IssueRef("eerovil/agentdeck", 2147)])
    assert go("/issue-link/EeroVil/AgentDeck/2147?anchor=issuecomment-9") == work_href(WORK.work_id)
    # A Work the page draws though no chat named it: an unstarted, parent or sub-issue (#3622).
    from agentdeck.web import routes_works

    drawn = WorkRef("eerovil/agentdeck", 7)

    async def detail(app_, ref, **kwargs):
        assert kwargs == {"wait_for_issue": False}
        return object() if ref == drawn else None

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    assert go("/issue-link/eerovil/agentdeck/7") == work_href(drawn.work_id)
    # Another deck's Work: its read-only page (#3834).
    other = WorkRef("eerovil/agentdeck", 8)
    monkeypatch.setattr(routes_works, "other_deck_work", lambda app_, ref: ref == other or None)
    assert go("/issue-link/eerovil/agentdeck/8") == work_href(other.work_id)
    for bad in ("/issue-link/eerovil/a%20b/7", "/issue-link/eerovil/../7"):
        assert client.get(bad, follow_redirects=False).status_code == 404, bad


def test_a_claim_only_work_opens_from_an_issue_link_as_its_page_does(tmp_path, monkeypatch):
    """A Work known only by its workspace claim (#5141 review): the real lookup, both routes."""
    import agentdeck.web.work_view as view

    app = _app(tmp_path)
    client = _client(app)
    page = work_href(WORK.work_id)
    link = "/issue-link/eerovil/agentdeck/2147"
    # Nothing names it yet: the page is a 404 and the link goes to GitHub.
    assert client.get(page).status_code == 404
    gone = client.get(link, follow_redirects=False).headers["location"]
    assert gone.startswith("https://github.com/")
    # Its workspace claim alone draws the page, so the link opens it too.
    claim = _claim("eerovil/agentdeck")
    monkeypatch.setattr(view, "_read_claims", lambda db, ids: {work_id: [claim] for work_id in ids})
    assert client.get(page).status_code == 200
    assert client.get(link, follow_redirects=False).headers["location"] == page


def test_the_work_page_says_where_its_time_went(tmp_path, monkeypatch, caplog):
    """A Server-Timing header on every open, and a log line for a slow one (#2654)."""
    from agentdeck.web import routes_works

    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    client = _client(app)
    monkeypatch.setattr(routes_works, "SLOW_WORK_PAGE_MS", 1e9)

    page = client.get(work_href(WORK.work_id))
    steps = dict(
        part.strip().split(";dur=") for part in page.headers["Server-Timing"].split(",")
    )
    assert set(steps) == {
        "lag", "pass", "jobs", "stores", "facts", "card", "tree", "rest", "render",
        "total",
    }
    assert all(float(value) >= 0 for value in steps.values())
    assert "slow work page" not in caplog.text

    monkeypatch.setattr(routes_works, "SLOW_WORK_PAGE_MS", -1.0)
    with caplog.at_level("WARNING", logger=routes_works.logger.name):
        client.get(work_href(WORK.work_id))
    assert f"slow work page {WORK.work_id} total=" in caplog.text
    for name in ("full", "_pass_reads.queue", "_pass_reads", "_pass_reads.resume",
                 "runtime_queue", "runtime_jobs", "load1", "full.tree", "sections"):
        assert f"{name}=" in caplog.text
    assert " lag=" in caplog.text and " pass=" in caplog.text and " render=" in caplog.text


def _whole_builds(monkeypatch) -> list[str]:
    """The Works the page's routes build whole from here on, rather than from the last pass."""
    from agentdeck.web import routes_works

    built: list[str] = []
    whole = routes_works.load_work_detail

    async def counted(app, ref, **kwargs):
        built.append(ref.work_id)
        return await whole(app, ref, **kwargs)

    monkeypatch.setattr(routes_works, "load_work_detail", counted)
    return built


@pytest.mark.asyncio
async def test_a_work_opens_from_the_last_front_page_pass(tmp_path, monkeypatch, caplog):
    """#5785: the page waits for no pass of its own when the front page's last one holds the
    Work, and the stream then builds the Work afresh and sends what moved since."""
    from agentdeck.web import routes_works, work_view

    app = _app(tmp_path, board=_board())
    # A record the deck holds: without one the whole build, which waits for GitHub, draws it.
    record = {"title": "As it was", "state": "open", "is_pr": False}
    app.state.issues.cached_issues = lambda refs: {
        (repo, number): record for repo, number in refs if number == WORK.number
    }
    worker = _add(app, "claude_code:test:worker", WORK, thinking=True)
    _add(app, "claude_code:test:cleanup", OTHER, thinking=True)
    client, url = _client(app), work_href(WORK.work_id)
    built = _whole_builds(monkeypatch)

    # No pass yet, as just after a restart: built whole, and kept as the stream's first.
    whole_page = client.get(url)
    assert whole_page.status_code == 200 and "chat=1" not in whole_page.text
    assert built == [WORK.work_id]
    builds = routes_works.work_page_builds(app)
    assert WORK.work_id in builds._builds
    builds._builds.clear()

    await app.state.work_overview.refresh()
    built.clear()
    app.state.control_db.set_work_title(WORK.work_id, "Renamed since")
    monkeypatch.setattr(routes_works, "SLOW_WORK_PAGE_MS", -1)
    page = client.get(url)
    assert "held.tree=" in caplog.text and "held.sections=" in caplog.text
    assert built == [] and page.status_code == 200
    assert "pass;" not in page.headers["Server-Timing"]
    assert f'data-open-chat-key="{worker}"' in page.text and 'id="work-status"' in page.text
    assert "As it was" in page.text
    # What it drew is as old as the pass, so it is never the stream's first build: the
    # stream makes its own, and corrects only what moved.
    assert WORK.work_id not in builds._builds
    signature = re.search(r"[?&;]sig=([^\"&]+)", page.text).group(1)

    class _Request:
        def __init__(self):
            self.app = app

        async def is_disconnected(self):
            return False

    assert "chat=1" in page.text.split("sig=", 1)[1].split('"', 1)[0]
    stream = routes_works._work_stream(
        _Request(), WORK, routes_works._parse_section_signature(signature), name_chat=True
    )
    first = await asyncio.wait_for(anext(stream), 5)
    assert first.startswith("event: work-status") and "Renamed since" in first
    # And it names its own choice of chat, as the page's is as old as the pass.
    while not (event := await asyncio.wait_for(anext(stream), 5)).startswith("event: work-chat"):
        pass
    assert f'data-key="{worker}"' in event
    await stream.aclose()

    # A Work whose issue record was never read is built whole, and so is one no pass holds.
    built.clear()
    client.get(work_href(OTHER.work_id))
    assert built == [OTHER.work_id]
    held = app.state.work_held_pass
    app.state.work_held_pass = replace(held, cards={})
    client.get(url)
    # A pass too old to show is not shown.
    app.state.work_held_pass = replace(held, began_s=held.began_s - work_view.HELD_PASS_S)
    client.get(url)
    assert built == [OTHER.work_id, WORK.work_id, WORK.work_id]
    app.state.work_held_pass = held
    client.get(url)
    assert len(built) == 3
    # A press since the pass is never shown undone.
    app.state.control_db.reserve_work_action("press-5785", WORK.work_id, "later")
    client.get(url)
    assert len(built) == 4
    # Nor is one made before the pass that had not ended when it began.
    app.state.control_db.settle_work_action("press-5785", "done")
    press = app.state.control_db.load_work_actions(WORK.work_id, limit=1)[0]
    ended = datetime.fromisoformat(press.settled_at)
    for began, whole in (
        (press.reserved + (ended - press.reserved) / 2, 5),
        (ended + timedelta(microseconds=1), 5),
    ):
        app.state.work_held_pass = replace(held, began=began)
        client.get(url)
        assert len(built) == whole


def test_work_page_lag_counts_the_wait_before_the_handler(monkeypatch):
    """Time queued between the request reaching the app and the handler starting is
    ``lag``, and it counts in the total (#2654)."""
    from agentdeck.web import work_view

    now = 100.0
    monkeypatch.setattr(work_view.time, "perf_counter", lambda: now)
    times = work_view.StepTimes(received=92.0)
    assert times.steps["lag"] == 8000.0
    assert times.total_ms == 8000.0
    assert times.server_timing().startswith("lag;dur=8000.0")
    assert work_view.StepTimes().steps["lag"] == 0.0
    # A stamp from the future (a clock oddity) is no negative lag.
    assert work_view.StepTimes(received=105.0).steps["lag"] == 0.0


def test_the_work_page_answers_the_operators_questions_in_order(tmp_path):
    app = _app(tmp_path, board=_board())
    state = app.state.app_state
    worker = _add(app, "claude_code:test:worker", WORK, title="Worker chat")
    state.sessions[worker].question = "Merge now?"
    _attention(app, _insight(worker))

    html = _client(app).get(work_href(WORK.work_id)).text

    # The status and its buttons first, the issue and the agent's own summary last. Nothing
    # else (#5785): the owner had these taken off the page, so it opens fast.
    sections = re.findall(r'id="work-sec-([a-z]+)"', html)
    assert sections == [
        "epic", "status", "more", "questions", "tree", "result", "timeline", "screenshots",
        "issue", "resolution",
    ]
    for gone in (
        "work-message", "work-new-chat", "work-keeper", "work-chats", "work-inspector",
        "work-lifecycle", "work-conversation", "work-review", "data-work-side-chat",
        "post_to_issue",
    ):
        assert gone not in html, gone
    assert f'data-wd-attention="{worker}"' in html
    # A chat's question is the Work's human dependency: said at the top.
    status = html.split('id="work-sec-status"', 1)[1].split('id="work-sec-more"', 1)[0]
    assert 'data-wd-tone="attention"' in status and "Worker chat asked: Merge now?" in status
    # The chat is one press away, and its provider id is never text on the page.
    assert f'href="{state.sessions[worker].detail_path}"' in html
    text = re.sub(r"<[^>]+>", " ", html.split("<main", 1)[1])  # what a reader sees
    assert worker not in text


def test_the_front_page_is_work_first(tmp_path):
    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    manual = _add(app, "claude_code:test:manual", thinking=True)
    client = _client(app)

    html = client.get("/").text

    # The counts, then the groups most needing the owner first (#3818), other activity, and
    # the board with the links off the page.
    order = [
        'id="front-summary"',
        'id="front-starred"',
        'id="front-opened"',
        'id="front-needs"',
        'id="works-needs_answer"',
        'id="front-release"',
        'id="works-ready_for_merge"',
        'id="works-needs_review"',
        'id="works-release_blocked"',
        'id="front-stuck"',
        'id="works-needs_retry"',
        'id="works-work_error"',
        'id="works-section"',
        'id="front-cleanup"',
        'id="works-issue_closed"',
        'id="works-unstarted"',
        'id="front-waiting"',
        'id="front-live"',
        'id="front-finished"',
        'id="front-parked"',
        'id="front-stopped"',
        'id="work-other"',
        'id="front-board"',
    ]
    positions = [html.index(marker) for marker in order]
    assert positions == sorted(positions)
    assert f'data-work-id="{WORK.work_id}"' in html
    assert "Other activity" in html and f'data-session-key="{manual}"' in html
    # The top bar's chats say which: the deck chat a speech bubble, not a microphone, and
    # the chat board by a word.
    deck_chat = html.split('class="meta-chat-nav-link"', 1)[1].split("</a>", 1)[0]
    assert "M8 2c-3.31" in deck_chat and "M8 1.5A2.5" not in html
    # The chat board's word is styled small, like the icons beside it.
    css = (Path(__file__).parents[1] / "src/agentdeck/web/static/app.css").read_text()
    assert ".nav-word { font-size: 10px;" in css
    # No Deckhand, no chat list, no board card list: Works are the page. No marks legend
    # either: the owner had it removed (#5324).
    for absent in ('id="assistant-panel"', 'id="chat-list"', 'id="sessions"', 'id="board-strip"',
                   'id="front-legend"', "front-bar-end"):
        assert absent not in html, absent
    board = html.split('id="front-board"', 1)[1].split("</p>", 1)[0]
    # No card counts any more (#3741): only the links off the page.
    assert "data-board-count" not in board and 'href="/pollers"' in board
    # Nothing is waiting on a person: one calm line, not an empty card.
    needs = html.split('id="works-needs_answer"', 1)[1].split("</div>", 1)[0]
    assert "data-front-empty" in needs and "Nothing needs you" in needs
    # Nothing opened yet: Recently opened takes no room (#4962). Opening the Work lists it.
    opened = html.split('id="works-opened"', 1)[1].split("</div>", 1)[0]
    assert "data-work-id" not in opened and "Recently opened" not in opened
    assert client.get(work_href(WORK.work_id)).status_code == 200
    html = client.get("/").text
    opened = html.split('id="works-opened"', 1)[1].split("</div>", 1)[0]
    assert "Recently opened" in opened
    assert f'data-work-id="{WORK.work_id}" ' in opened and 'data-front-in="opened"' in opened
    # A visit that puts a new Work first asks open pages to redraw; the same Work again does
    # not. Unlisted visits after it, however many, never push a listed Work out.
    from datetime import UTC, datetime, timedelta

    from agentdeck.web.work_view import note_work_visited, opened_rows

    published = []
    bus = app.state.app_state.bus
    real_publish = bus.publish
    bus.publish = lambda topic, *a, **k: (published.append(topic), real_publish(topic, *a, **k))
    assert note_work_visited(app, WORK.work_id) and published == []
    assert note_work_visited(app, "github_issue:o/r#1") and published == ["works"]
    control = app.state.control_db
    later = datetime.now(UTC) + timedelta(minutes=1)
    for n in range(40):
        control.note_work_visited(f"github_issue:o/r#{n + 2}", later + timedelta(seconds=n))
    overview = app.state.work_overview.overview
    assert [row.card.work_id for row in opened_rows(app, overview)] == [WORK.work_id]
    # The front page's stream is told to send no Deckhand.
    assert 'sse-connect="/events?view=works"' in html

    # All chats opens the chats view: the board strip and the chat list (#2256).
    assert '<a href="/chats" data-all-chats>' in html
    chats = client.get("/chats").text
    for present in ('id="board-strip"', 'id="chat-list"'):
        assert present in chats, present
    # Rendered at load, on the topbar's stream alone (#2603).
    assert '<a class="session' in chats and 'sse-connect="/events"' in chats
    # The old way to open the front page's chat list goes there.
    moved = client.get("/?chats=1", follow_redirects=False)
    assert moved.status_code == 307 and moved.headers["location"] == "/chats"


def test_a_chat_page_names_the_work_that_owns_it(tmp_path):
    """#2346: a chat page loaded on its own names its Work for the desktop columns; a chat
    no Work owns names none, and the in-page open, which has its columns, is not told."""
    app = _app(tmp_path)
    worker = _add(app, "claude_code:test:worker", WORK)
    manual = _add(app, "claude_code:test:manual")
    client = _client(app)

    page = client.get(f"/sessions/{worker}").text
    sidebar = page.split('<aside class="session-sidebar"', 1)[1].split(">", 1)[0]
    assert f'data-work-path="{work_href(WORK.work_id)}"' in sidebar
    assert 'id="board-strip"' not in page
    unowned = client.get(f"/sessions/{manual}").text
    assert "data-work-path" not in unowned
    detail = client.get(
        f"/sessions/{worker}", headers={"x-agentdeck-session-navigation": "detail"}
    ).text
    assert "data-work-path" not in detail and "session-sidebar" not in detail
    # The chat's header links up to its Work however it was opened (#2512): a phone's
    # front-page row opens the chat in place, so this is its way to the Work.
    link = f'<a class="session-work-link" href="{work_href(WORK.work_id)}"'
    assert link in page and link in detail
    assert page.index('class="chat-more-open"') < page.index(link)  # ⋯, then Work (#6093)
    assert "session-work-link" not in unowned
    # The pane names its Work, so the top bar's list marks it read while it is open (#3289).
    named = f'data-chat-work-id="{WORK.work_id}"'
    assert named in page and named in detail and "data-chat-work-id" not in unowned


def test_a_chat_two_works_share_names_neither(tmp_path):
    app = _app(tmp_path)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    page = _client(app).get(f"/sessions/{shared}").text
    assert "data-work-path" not in page and "session-work-link" not in page


def test_a_shared_chat_names_the_work_it_was_opened_from(tmp_path):
    """#2567: a chat two Works share links up to the Work it was opened from, which its
    address names; a Work the chat is not part of, or a garbled one, names nothing."""
    app = _app(tmp_path)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    client = _client(app)
    link = f'<a class="session-work-link" href="{work_href(OTHER.work_id)}"'
    opened = f"/sessions/{shared}?work={quote(OTHER.work_id, safe=':')}"
    page = client.get(opened).text
    assert link in page and f'data-work-path="{work_href(OTHER.work_id)}"' in page
    detail = client.get(opened, headers={"x-agentdeck-session-navigation": "detail"}).text
    assert link in detail
    # Spelled with the repository's case changed, it is still the same Work.
    shouted = OTHER.work_id.replace("eerovil/agentdeck", "Eerovil/AgentDeck")
    assert link in client.get(f"/sessions/{shared}?work={quote(shouted, safe=':')}").text
    for wanted in (UNSTARTED.work_id, "nonsense", ""):
        page = client.get(f"/sessions/{shared}?work={quote(wanted, safe=':')}").text
        assert "session-work-link" not in page, wanted


def test_a_shared_chat_names_the_work_its_run_was_for(tmp_path):
    """#2567: opened with no Work in its address, a shared chat names the Work its latest
    Run was for, and a Work its address names still wins."""
    app = _app(tmp_path)
    state = app.state.app_state
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    client = _client(app)
    state.bind_session_run(shared, OTHER.work_id, "gen-1")
    page = client.get(f"/sessions/{shared}").text
    assert f'<a class="session-work-link" href="{work_href(OTHER.work_id)}"' in page
    state.bind_session_run(shared, WORK.work_id, "gen-2")
    page = client.get(f"/sessions/{shared}").text
    assert f'<a class="session-work-link" href="{work_href(WORK.work_id)}"' in page
    page = client.get(f"/sessions/{shared}?work={quote(OTHER.work_id, safe=':')}").text
    assert f'<a class="session-work-link" href="{work_href(OTHER.work_id)}"' in page


@pytest.mark.asyncio
async def test_a_shared_chats_address_names_the_work_it_is_listed_under(tmp_path):
    """#2567: the front-page row and the Work page open a shared chat with that Work in its
    address; a chat only one Work owns keeps its plain address."""
    from agentdeck.web.work_view import load_work_detail

    app = _app(tmp_path)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER, thinking=True)
    _add(app, "claude_code:test:own", OTHER)
    await app.state.work_overview.refresh()
    overview = app.state.work_overview.overview
    detail_path = app.state.app_state.sessions[shared].detail_path
    for work in (WORK, OTHER):
        assert _card_of(overview, work).chat_href == (
            f"{detail_path}?work={quote(work.work_id, safe=':')}"
        )
    page = _client(app).get(work_href(WORK.work_id)).text
    assert f'data-open-chat="{detail_path}?work={quote(WORK.work_id, safe=":")}"' in page
    own = app.state.app_state.sessions["claude_code:test:own"].detail_path
    other = await load_work_detail(app, OTHER)
    assert own in {chat.href for chat in other.chats}


def _visible_text(html: str) -> str:
    """What a reader of the page body sees: no tags, attributes, scripts or comments."""
    body = html.split("<main", 1)[1]
    body = re.sub(r"<script\b.*?</script>", " ", body, flags=re.S)
    return re.sub(r"<[^>]+>", " ", body)


def test_all_chats_lists_only_chats_outside_every_work(tmp_path):
    app = _app(tmp_path, board=_board())
    worker = _add(app, "claude_code:test:worker", WORK, show_when_idle=True)
    manual = _add(app, "claude_code:test:manual", show_when_idle=True)
    # Deckhand still triages both, but the old attention panel is shown for neither.
    _attention(app, _insight(worker), _insight(manual))
    client = _client(app)

    pages = {}
    for url in ("/chats", "/chats?chats=1"):
        page = client.get(url)
        assert page.status_code == 200, url
        html = pages[url] = page.text
        # No legacy Attention view, its stream topic or its wording, shut or open.
        assert 'id="assistant-panel"' not in html and 'sse-swap="assistant"' not in html, url
        assert "attention" not in _visible_text(html).lower(), url
        assert "Chats outside Works" in html
        assert f'data-session-key="{worker}"' not in html, url
    # The front page's link opens the list, and it holds only the chat no Work owns.
    assert f'data-session-key="{manual}"' in pages["/chats"]

    # Old deck deep links land on the chats view, never on the old deck.
    moved = client.get("/?chats=1")
    assert moved.url.path == "/chats" and 'id="assistant-panel"' not in moved.text
    assert f'data-session-key="{worker}"' not in moved.text
    assert client.get("/partials/assistant").status_code == 404

    # A chat page carries no list at all (#2603), so closing it never reveals the old deck.
    chat = client.get("/sessions/claude_code:test:sid1").text
    assert 'id="assistant-panel"' not in chat and 'sse-swap="assistant"' not in chat
    sidebar = chat.split('class="session-sidebar"', 1)[1].split("</aside>", 1)[0]
    assert "data-list-empty" in sidebar and "data-session-key" not in sidebar


@pytest.mark.asyncio
async def test_the_chat_list_follows_the_overview_s_work_membership(tmp_path):
    from agentdeck.web.render import session_list_context
    from agentdeck.web.work_view import WorkOverview, work_chat_ids

    app = _app(tmp_path)
    worker = _add(app, "claude_code:test:worker", WORK, show_when_idle=True)
    manual = _add(app, "claude_code:test:manual", show_when_idle=True)
    # A deck-started reviewer's chat is in no Work and still left out (#3101).
    reviewer = _add(
        app,
        "claude_code:test:reviewer",
        show_when_idle=True,
        initial_prompt="You are AgentDeck's Codex reviewer. ChatGPT reviews first on this host",
    )
    state = app.state.app_state

    # Before the refresher's first snapshot the projection itself answers.
    app.state.work_overview.overview = None
    assert work_chat_ids(app) == {state.chat_identity_key(worker)}
    # The snapshot carries the same answer, so a list render builds no projection.
    overview = await _overview(app)
    assert overview.work_chat_ids == {state.chat_identity_key(worker)}
    app.state.work_overview.overview = overview
    assert work_chat_ids(app) is overview.work_chat_ids
    # A chat joining a Work changes the overview, which is what republishes the list.
    assert overview != WorkOverview(**{**overview.__dict__, "work_chat_ids": frozenset()})

    context = session_list_context(
        [],
        state.session_presentation(),
        injector=app.state.injector,
        assistant=app.state.assistant,
        work_chat_ids=work_chat_ids(app),
    )
    listed = [session.key for session in context["sessions"]]
    assert manual in listed and worker not in listed and reviewer not in listed
    assert context["session_total_count"] == len(listed)


def _section_of(overview, work: WorkRef) -> str:
    found = [
        row.section
        for rows in (
            overview.front.needs_you,
            overview.front.active,
            overview.front.waiting,
            overview.front.finished,
        )
        for row in rows
        if row.card.work_id == work.work_id
    ]
    assert len(found) <= 1, found  # a Work is never in two primary sections
    return found[0] if found else ""


@pytest.mark.asyncio
async def test_each_work_is_in_one_section_by_its_human_dependency(tmp_path):
    from agentdeck.work_story import FINISHED, NEEDS_YOU

    question, done, handoff = (WorkRef("eerovil/agentdeck", n) for n in (3001, 3004, 3006))
    app = _app(tmp_path, board=_board())
    asker = _add(app, "claude_code:test:asker", question)
    _add(app, f"claude_code:test:w{done.number}", done)
    finisher = _add(app, "claude_code:test:finisher", handoff)
    # A chat that really asks: a waiting card alone is not a question (#2224).
    app.state.app_state.sessions[asker].question = "Which branch should this go on?"
    _attention(app, _insight(asker, "waiting"), _insight(finisher, "finished"))
    _closed(app, {3004: NOW - timedelta(hours=1)})

    overview = await _overview(app)

    assert _section_of(overview, question) == NEEDS_YOU
    assert _section_of(overview, done) == FINISHED
    # A finished turn nobody acknowledged is not a dependency.
    assert _section_of(overview, handoff) != NEEDS_YOU
    needs = {row.card.work_id: row for row in overview.front.needs_you}
    assert list(needs) == [question.work_id]
    assert needs[question.work_id].action == "Answer"

    page = _client(app).get("/").text
    rows = re.findall(r'<article class="fr fr-(\w+)[^"]*"\s+data-work-id="([^"]+)"', page)
    # Each Work is in one section; Recently stopped only repeats Needs you rows (#2283).
    listed = [work_id for section, work_id in rows if section != "stopped"]
    assert len(set(listed)) == len(listed)
    assert {work_id for section, work_id in rows if section == "stopped"} == set(needs)
    # Recently stopped is listed last (#3578): everything before it lists each Work once.
    html = page.split('id="works-stopped"', 1)[0]
    # Rows never name the chat or session that raised the question.
    ask_row = html.split(f'data-work-id="{question.work_id}"', 1)[1].split("</article>", 1)[0]
    # ...and sit under the operator's category (#2236, grouped by #2254).
    assert asker not in ask_row and 'data-op-category="needs_answer"' in ask_row
    assert html.index('data-front-group="needs_answer"') < html.index(
        f'data-work-id="{question.work_id}"'
    )


@pytest.mark.asyncio
async def test_recently_finished_lists_all_of_them_newest_first(tmp_path):
    # #6268: five newer finishes once hid the Work the owner had just talked in.
    refs = [WorkRef("eerovil/agentdeck", 3100 + n) for n in range(7)]
    app = _app(tmp_path, board=_board())
    for age, ref in enumerate(refs):
        # Chat activity runs the other way round, so only the close time can give this order.
        # Every chat went quiet before its close: a later one would be continued (#2357).
        _add(app, f"claude_code:test:f{ref.number}", ref,
             last_activity=NOW - timedelta(hours=2 * len(refs) - age))
    _closed(app, {ref.number: NOW - timedelta(hours=age + 1) for age, ref in enumerate(refs)})

    overview = await _overview(app)

    assert [row.card.work_id for row in overview.front.finished] == [
        ref.work_id for ref in refs
    ]
    assert overview.front.finished_more == 0
    assert not overview.front.needs_you and not overview.front.active


@pytest.mark.asyncio
async def test_a_finished_work_with_no_loaded_chat_is_listed_for_24_hours(tmp_path):
    """#6268: an old Work closed today has no loaded chat, and is on the front page all the
    same, never asking for Finish; Show older does not repeat it."""
    import json

    from agentdeck.web.work_view import SIGNOFF_CUTOFF, awaiting_work_ids
    from agentdeck.work_controller.store import WorkStore

    now = datetime.now(UTC)
    today, again, before = (WorkRef("eerovil/agentdeck", n) for n in (3301, 3302, 3303))
    app = _app(tmp_path, board=_board())
    control = app.state.control_db
    # Closed after the deck began asking for a Finish, so only the Controller's log settles it.
    assert control._write(
        "UPDATE work_backfills SET summary = ? WHERE name = ?",
        (json.dumps({"cutoff": (now - timedelta(days=9)).isoformat()}), SIGNOFF_CUTOFF),
    )
    store = WorkStore(app.state.config.history.db_path)
    rows = [
        (today, "completed", now - timedelta(hours=2)),
        (again, "completed", now - timedelta(hours=2)),
        (again, "reopened", now - timedelta(hours=1)),
        (before, "completed", now - timedelta(hours=25)),
    ]
    with store._tx() as c:
        for ref, event, at in rows:
            c.execute("INSERT OR IGNORE INTO works VALUES (?, 'github_issue', ?, ?)",
                      (ref.work_id, f"{ref.repository}#{ref.number}", now.isoformat()))
            c.execute("INSERT INTO work_lifecycle(work_id, event, at) VALUES (?, ?, ?)",
                      (ref.work_id, event, at.isoformat()))
    _closed(app, {today.number: now - timedelta(hours=2), before.number: now - timedelta(hours=25)})

    await app.state.work_overview.refresh()
    front = app.state.work_overview.overview.front

    assert [row.card.work_id for row in front.finished] == [today.work_id]
    assert not front.needs_you and awaiting_work_ids(app) == frozenset()
    assert _older_ids(_client(app).get("/works/finished").text)[0] == before.work_id
    assert today.work_id not in _older_ids(_client(app).get("/works/finished").text)


@pytest.mark.asyncio
async def test_a_question_listed_on_a_work_finished_long_ago_stays_until_finish(
    tmp_path, monkeypatch
):
    """#6393: past the finished list's day, with no chat loaded. Finish drops the question and
    is refused on a finished Work with none; a failed removal says so and keeps it."""
    from agentdeck.work_controller import view as cv
    from agentdeck.work_controller.store import WorkStore

    ref = WorkRef("eerovil/agentdeck", 3304)
    at = datetime.now(UTC) - timedelta(days=10)
    app = _app(tmp_path, board=_board())
    db, service = app.state.control_db, app.state.work_overview
    monkeypatch.setattr(cv, "managed", lambda config, repository: True)

    async def no_read(_app, _ids):
        return None

    monkeypatch.setattr(cv, "read_views", no_read)
    app.state.controller_views = {ref.work_id: cv.ControllerView(known=True, status="completed")}
    with WorkStore(app.state.config.history.db_path)._tx() as c:
        c.execute("INSERT INTO works VALUES (?, 'github_issue', ?, ?)",
                  (ref.work_id, f"{ref.repository}#{ref.number}", at.isoformat()))
        c.execute("INSERT INTO work_lifecycle(work_id, event, at) VALUES (?, 'completed', ?)",
                  (ref.work_id, at.isoformat()))
    _closed(app, {ref.number: at})
    assert db.set_person_steps(ref.work_id, "gone", [], ["Shall I file an issue?"])

    async def waiting():
        await service.refresh()
        return [(r.card.work_id, r.attention.reason) for r in service.overview.front.needs_you]

    def finish():
        url = work_href(ref.work_id) + "/visibility"
        return _client(app).post(url, data={"action": "finish"})

    listed = [(ref.work_id, "Shall I file an issue?")]
    assert await waiting() == listed
    page = _client(app).get(work_href(ref.work_id)).text
    assert "Shall I file an issue?" in page and 'value="finish"' in page
    with monkeypatch.context() as broken:
        broken.setattr(db, "set_person_steps", lambda *_args: False)
        assert finish().status_code == 409
    assert await waiting() == listed
    assert finish().status_code == 200
    assert (await waiting(), db.person_steps()) == ([], {})
    assert finish().status_code == 409


@pytest.mark.asyncio
async def test_an_old_question_is_not_crowded_out_by_newer_automation(tmp_path, monkeypatch):
    """#2219 review: sections first, limits after. With more current Works than the Active
    section shows, the oldest of them — the only one waiting on a person — is still listed,
    and only Active is cut, by its own display limit."""
    from agentdeck.work_overview import MAX_DASHBOARD_WORKS
    from agentdeck.work_story import NEEDS_YOU

    busy = [WorkRef("eerovil/agentdeck", 3200 + n) for n in range(MAX_DASHBOARD_WORKS + 5)]
    parked = WorkRef("eerovil/agentdeck", 3199)
    app = _app(tmp_path, board=_board())
    for age, ref in enumerate(busy):
        _add(app, f"claude_code:test:b{ref.number}", ref, thinking=True,
             last_activity=NOW - timedelta(minutes=age + 1))
    # Older than every busy Work: ranked last by raw activity, past the 20th place.
    asker = _add(app, "claude_code:test:parked", parked, last_activity=NOW - timedelta(days=2))
    app.state.app_state.sessions[asker].question = "Which branch?"
    _attention(app, _insight(asker, "waiting"))

    overview = await _overview(app)

    assert _section_of(overview, parked) == NEEDS_YOU
    assert [row.card.work_id for row in overview.front.needs_you] == [parked.work_id]
    # Active shows its limit and counts the rest; nothing was cut before sectioning.
    assert len(overview.front.active) == MAX_DASHBOARD_WORKS
    assert overview.front.active_more == len(busy) - MAX_DASHBOARD_WORKS
    assert len(overview.cards) == len(busy) + 1
    html = _client(app).get("/").text
    assert f'data-work-id="{parked.work_id}"' in html.split('id="works-section"', 1)[0]
    assert f"{len(busy) - MAX_DASHBOARD_WORKS} more active" in html
    # #5885: the search finds the active Works past the limit, which the page does not draw,
    # beside the current rows, where the count line counts them; finished search unchanged.
    client = _client(app)
    past = busy[-1]
    assert f'data-work-id="{past.work_id}"' not in html
    found = client.get(f"/works/finished?search=1&q=%23{past.number}").text
    assert _found_ids(found) == [past.work_id] and _older_ids(found) == []
    assert "No finished Work matches." in found
    assert _found_ids(client.get(f"/works/finished?search=1&q={past.number}").text) == [
        past.work_id
    ]
    shown = overview.front.active[0].card.work_id
    number = shown.rsplit("#")[1]
    assert _found_ids(client.get(f"/works/finished?search=1&q=%23{number}").text) == []
    # Every cut one, newest first; none the page draws; in the chats look too.
    wide = client.get("/works/finished?search=1&q=agentdeck").text
    assert _found_ids(wide) == [ref.work_id for ref in busy[MAX_DASHBOARD_WORKS:]]
    chats = client.get("/works/finished?search=1&q=agentdeck&look=chats").text
    assert _found_ids(chats) == _found_ids(wide) and 'data-front-in="older"' not in chats
    # A later page and an emptied box empty the place, or leave it alone.
    assert 'id="front-found-rows"' in client.get("/works/finished?search=1&q=").text
    assert _found_ids(client.get("/works/finished?search=1&q=").text) == []
    # A found row shows the Controller's decision, asked for by the search itself (#6164).
    _hold(app, past)
    app.state.controller_views = {}
    asked = client.get(f"/works/finished?search=1&q=%23{past.number}").text
    assert _found_ids(asked) == [past.work_id] and "Held for a person" in asked
    # Past its own limit it counts the rest.
    from agentdeck.web import routes_works

    monkeypatch.setattr(routes_works, "FOUND_CURRENT_LIMIT", 2)
    capped = client.get("/works/finished?search=1&q=agentdeck").text
    assert len(_found_ids(capped)) == 2 and "3 more current Works match" in capped


@pytest.mark.asyncio
async def test_only_rendered_rows_are_hydrated_and_an_old_question_is_still_found(
    tmp_path, monkeypatch
):
    """#2223 review: sectioning is one cheap pass, and every expensive Work-scoped reader —
    the workspace claims and the retained job evidence — runs only for the rows the page
    renders. With far more
    Works than the Active limit, the old parked Work past the raw recency boundary is still
    found, and the healthy Works the page does not list are never hydrated."""
    import agentdeck.web.work_view as work_view
    from agentdeck.work_overview import MAX_DASHBOARD_WORKS
    from agentdeck.work_story import NEEDS_YOU

    busy = [WorkRef("eerovil/agentdeck", 3400 + n) for n in range(MAX_DASHBOARD_WORKS + 20)]
    quiet = [WorkRef("eerovil/agentdeck", 3500 + n) for n in range(15)]
    parked = WorkRef("eerovil/agentdeck", 3399)
    app = _app(tmp_path, board=_board())
    for age, ref in enumerate(busy):
        _add(app, f"claude_code:test:e{ref.number}", ref, thinking=True,
             last_activity=NOW - timedelta(minutes=age + 1))
    for age, ref in enumerate(quiet):
        _add(app, f"claude_code:test:q{ref.number}", ref,
             last_activity=NOW - timedelta(hours=age + 1))
    # Older than every busy and quiet Work: past the 20th place by raw recency.
    asker = _add(app, "claude_code:test:parked", parked, last_activity=NOW - timedelta(days=2))
    app.state.app_state.sessions[asker].question = "Which branch?"
    _attention(app, _insight(asker, "waiting"))

    reads: dict[str, list[str]] = {"claims": [], "evidence": []}

    read_claims_of = work_view.read_claims_of

    def claims_of(db, work_ids):
        reads["claims"].extend(work_ids)
        return read_claims_of(db, work_ids)

    monkeypatch.setattr(work_view, "read_claims_of", claims_of)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/job-evidence":
            marks = json.loads(request.content)["marks"]
            reads["evidence"].extend(marks)
            return httpx.Response(200, json={
                "changed": {work_id: {"mark": "none", "rows": []} for work_id in marks}
            })
        return httpx.Response(200, json={"jobs": []})

    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="http://agentdeck-runtime"
    )

    overview = await _overview(app)

    rendered = {
        row.card.work_id
        for row in (*overview.front.needs_you, *overview.front.active, *overview.front.finished)
    }
    # The old question is found and rendered; Active shows its limit and counts the rest.
    assert _section_of(overview, parked) == NEEDS_YOU
    assert len(rendered) == MAX_DASHBOARD_WORKS + 1
    assert overview.front.active_more == len(busy) - MAX_DASHBOARD_WORKS
    assert overview.front.quiet == len(quiet)
    # Every expensive per-Work reader ran exactly once for each rendered row, and never for
    # the 20 busy Works past the Active limit or the 15 quiet ones.
    for name, ids in reads.items():
        assert sorted(ids) == sorted(rendered), name
    assert len(overview.cards) == len(busy) + len(quiet) + 1


@pytest.mark.asyncio
async def test_recently_finished_goes_by_when_the_work_finished(tmp_path):
    """#2219 review: a Work closed today is Recently finished even when its chats went quiet
    a fortnight ago; rows are ordered and dated by GitHub's close time; and a comment on an
    issue closed long ago, which moves ``updatedAt``, does not make it newly finished."""
    from agentdeck.web.work_view import render_work_front
    from agentdeck.work_story import FINISHED

    quiet_long, busy_late = WorkRef("eerovil/agentdeck", 3301), WorkRef("eerovil/agentdeck", 3302)
    old_close, commented = WorkRef("eerovil/agentdeck", 3303), WorkRef("eerovil/agentdeck", 3304)
    app = _app(tmp_path)
    _add(app, "claude_code:test:q", quiet_long, last_activity=NOW - timedelta(days=14))
    _add(app, "claude_code:test:l", busy_late, last_activity=NOW - timedelta(minutes=5))
    _add(app, "claude_code:test:o", old_close, last_activity=NOW - timedelta(minutes=10))
    _add(app, "claude_code:test:c", commented, last_activity=NOW - timedelta(days=20))
    closed = {
        3301: NOW - timedelta(hours=1),
        3302: NOW - timedelta(hours=3),
        3303: NOW - timedelta(days=9),  # finished long ago: off the front page
        3304: NOW - timedelta(days=20),
    }
    # Someone commented on #3304 ten minutes ago, three weeks after it closed.
    _closed(app, closed, updated={3304: NOW - timedelta(minutes=10)})
    state = app.state.app_state
    state.set_chat_use({key: ChatUse("expensive", 170_000) for key in state.sessions})

    overview = await _overview(app)

    # #2357: a chat carried on well after the close goes by that chat instead, so #3302
    # (chat five minutes ago) leads and #3303, closed nine days ago, is listed again.
    assert [row.card.work_id for row in overview.front.finished] == [
        busy_late.work_id,
        old_close.work_id,
        quiet_long.work_id,
    ]
    assert _section_of(overview, quiet_long) == FINISHED
    assert _section_of(overview, old_close) == FINISHED
    assert _section_of(overview, commented) == ""
    row = overview.front.finished[2]
    assert row.card.finished_at == closed[3301] and row.card.title == "Issue 3301"
    assert row.continued is None and overview.front.finished[0].continued is not None
    html = _client(app).get("/").text
    finished = html.split('id="works-finished"', 1)[1].split("</section>", 1)[0]
    # Dated by the closing, not by the chat that went quiet two weeks ago.
    assert closed[3301].isoformat() in finished
    # #4168: size does not expire, and waking a finished Work's chat is what the dot warns of.
    assert finished.count('class="use-dot use-expensive"') == 3

    # #4121: a star keeps a Work closed long ago on the page, in Starred, until the star goes.
    app.state.control_db.star_work(commented.work_id)
    overview = await _overview(app)
    assert [row.card.work_id for row in overview.front.starred] == [commented.work_id]
    assert _section_of(overview, commented) == FINISHED

    # Nor does it take GitHub's close time: a record without ``closedAt`` is listed and drawn.
    records = app.state.issues.cached_issues
    app.state.issues.cached_issues = lambda refs: {
        key: {name: value for name, value in record.items() if name != "closedAt"}
        for key, record in records(refs).items()
    }
    overview = await _overview(app)
    (row,) = overview.front.starred
    assert row.card.work_id == commented.work_id and row.card.finished_at is None
    html = render_work_front(app.state.templates, overview, "starred")
    assert commented.work_id in html and "fr-finished" in html and "fr-idle" in html


def test_a_finish_time_is_the_close_time_and_nothing_else():
    from agentdeck.work_facts import work_finished_at

    closed = {"state": "closed", "closedAt": "2026-09-01T10:00:00Z",
              "updatedAt": "2026-09-25T10:00:00Z"}
    assert work_finished_at(closed) == datetime(2026, 9, 1, 10, tzinfo=UTC)
    # A record cached before it carried ``closedAt`` has no finish time, not ``updatedAt``.
    assert work_finished_at({"state": "closed", "updatedAt": "2026-09-25T10:00:00Z"}) is None
    assert work_finished_at({**closed, "state": "open"}) is None
    assert work_finished_at({**closed, "is_pr": True}) is None


# --- live updates -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_refresher_publishes_only_a_real_change(tmp_path):
    from agentdeck.web.work_view import WorkOverviewService

    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    bus = app.state.app_state.bus
    service = WorkOverviewService(app)

    assert await service.refresh() is True
    before = bus.revision("works")
    assert await service.refresh() is False
    assert bus.revision("works") == before

    _add(app, "claude_code:test:worker", WORK, thinking=True)
    assert await service.refresh() is True
    assert bus.revision("works") != before


@pytest.mark.asyncio
async def test_a_work_change_streams_without_rendering_the_chat_list(tmp_path, monkeypatch):
    import agentdeck.web.routes_sse as sse

    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    await app.state.work_overview.refresh()
    # No stream renders a chat list at all any more (#2603); the stream is checked for
    # the event below.

    class _Request:
        def __init__(self):
            self.app = app
            self.query_params = {"view": "works"}
            self.headers = {}
            self.cookies = {}
            self.url = httpx.URL("http://deck/events?view=works")

        async def is_disconnected(self):
            return False

    stream = sse._stream(_Request())
    primed = []
    while not any(chunk.startswith("event: works") for chunk in primed):
        primed.append(await asyncio.wait_for(anext(stream), 5))
    # The front page's stream sends no Deckhand (#2219).
    assert not any(chunk.startswith("event: assistant") for chunk in primed)
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    await app.state.work_overview.refresh()
    chunk = await asyncio.wait_for(anext(stream), 5)
    while not chunk.startswith("event: works"):
        assert not chunk.startswith("event: sessions")
        chunk = await asyncio.wait_for(anext(stream), 5)
    active = chunk.split("event: works-active", 1)[1].split("event: ", 1)[0]
    # The working chat is named (#2487), not counted.
    assert f'data-work-id="{WORK.work_id}"' in active and "worker is working" in active
    await stream.aclose()


@pytest.mark.asyncio
async def test_an_open_work_page_builds_only_when_its_own_work_moved(tmp_path, monkeypatch):
    """#3228: the Work page's stream builds the Work again only when something of its own
    moved, once for every tab, and sends only the sections that changed. Another Work's chat
    or record costs it a key read."""
    import agentdeck.web.routes_sse as sse
    from agentdeck import work_counter
    from agentdeck.web import routes_works
    from agentdeck.web.work_view import WORK_INPUTS_TOPIC

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK)
    _add(app, "claude_code:test:cleanup", OTHER)
    await app.state.work_overview.refresh()
    monkeypatch.setattr(sse, "HEARTBEAT_S", 0.05)
    monkeypatch.setattr(routes_works, "WORK_PAGE_MIN_INTERVAL_S", 0.0)
    # The sections print ages ("5m ago") from the wall clock; a fresh render a minute boundary
    # later would differ from the kept one for no fault of the build (#3360).
    from agentdeck.web import render

    monkeypatch.setattr(render, "_now", lambda: NOW)
    builds = routes_works.work_page_builds(app)
    # What the page load stores and tells its stream (``work_page``).
    page = await builds.current(app, WORK, app.state.templates)
    shown = {name: digest for name, (digest, _html) in page.sections.items()}

    class _Request:
        def __init__(self):
            self.app = app

        async def is_disconnected(self):
            return False

    tabs = [routes_works._work_stream(_Request(), WORK, dict(shown)) for _ in range(2)]

    async def next_of(tab):
        return await asyncio.wait_for(anext(tab), 5)

    with work_counter.counting() as spent:
        # Nothing moved since the page was built: no build, only the ping.
        for tab in tabs:
            assert await next_of(tab) == ": ping\n\n"
    assert spent[work_counter.WORK_PAGE_BUILD] == 0

    with work_counter.counting() as spent:
        _add(app, "claude_code:test:worker", WORK, thinking=True)
        await app.state.work_overview.refresh()
        for tab in tabs:
            chunk = await next_of(tab)
            assert chunk.startswith("event: work-")
            while chunk != ": ping\n\n":
                assert chunk.startswith("event: work-") and "event: work-message" not in chunk
                chunk = await next_of(tab)
    assert spent[work_counter.WORK_PAGE_BUILD] == 1  # once, for both tabs
    # Only the sections whose inputs moved are rendered again: a chat starting to work moves
    # the card, never the resolution.
    assert 0 < spent[work_counter.WORK_SECTION] < len(routes_works.LIVE_SECTIONS)
    rebuilt = builds._builds[WORK.work_id]
    assert rebuilt.inputs["resolution"] is page.inputs["resolution"]  # kept, not rendered
    # What was kept is what a fresh render shows: no section reads more than its inputs say.
    from agentdeck.web.work_view import load_work_detail, render_work_sections

    detail = await load_work_detail(app, WORK)
    fresh = dict(render_work_sections(app.state.templates, detail))
    for name, (_digest, html) in rebuilt.sections.items():
        assert html == fresh[name], name

    # A change only one section reads re-renders that section, with what a fresh render shows:
    # who set the Work's date.
    from agentdeck.web.work_view import render_changed_sections

    templates = app.state.templates
    before = render_changed_sections(templates, detail, previous={})
    dated = replace(detail, date_by=("/sessions/x", "worker"))
    after = render_changed_sections(templates, dated, previous=before)
    assert after["status"] is not before["status"]
    assert after["status"][1] == dict(render_work_sections(templates, dated))["status"]
    assert after["resolution"] is before["resolution"]

    with work_counter.counting() as spent:
        _add(app, "claude_code:test:cleanup", OTHER, thinking=True)
        await app.state.work_overview.refresh()
        app.state.app_state.bus.publish(WORK_INPUTS_TOPIC)  # another Work's record
        for tab in tabs:
            assert await next_of(tab) == ": ping\n\n"
    assert spent[work_counter.WORK_PAGE_BUILD] == 0
    for tab in tabs:
        await tab.aclose()


def _route_paths(routes) -> set[str]:
    """Every route path, through FastAPI's included-router wrappers."""
    found: set[str] = set()
    for route in routes:
        found.add(getattr(route, "path", ""))
        inner = getattr(getattr(route, "original_router", None), "routes", None)
        found |= _route_paths(inner or getattr(route, "routes", None) or ())
    return found


def test_the_older_slices_routes_are_the_work_page_now(tmp_path):
    paths = _route_paths(_app(tmp_path).routes)
    assert {p for p in paths if "works" in p} == {
        "/works",
        "/works/finished",
        "/works/created",  # Recently created's next twenty (#5064)
        "/works/{work_id:path}",
        "/works/{work_id:path}/message",
        "/works/{work_id:path}/action",  # the one Work action route (#2237)
        "/works/finish-all",  # Finish all (#4623); this deck's record only, no workspace
        "/works/{work_id:path}/visibility",  # Later (#5341) and Finish (#2510)
        "/works/{work_id:path}/inbox",  # a Needs-you row's panel, opened in place (#5341)
        "/works/{work_id:path}/later",  # an epic card's Later (#6113)
        "/works/{work_id:path}/questions",  # the Work page's question boxes (#5400)
        "/works/{work_id:path}/star",  # Star and Unstar (#3116)
        "/api/works/{work_id:path}/star",  # the same for agents (#3116)
        "/api/works/{work_id:path}/message",  # another Work's agent changing its request (#3908)
        "/api/work-controller/works/{work_id:path}",  # the Controller's decision, read-only (#5822)
        "/api/works/{work_id:path}/map-layout",  # a wayfinder map's moved boxes (#3627)
        "/api/works/{work_id:path}/presentation",  # PR sections, no workspace (#6024)
        "/api/works/{work_id:path}/question",  # its question boxes, for agents (#3481)
        "/works/{work_id:path}/title",  # the Work's own name on this deck (#2328)
        "/works/{work_id:path}/new-chat",  # a side chat for the Work (#2388)
        "/works/{work_id:path}/side-chat",  # a copy of its working chat to ask in (#4199)
        "/works/new",  # file a new Work's issue from the deck (#2415)
        "/works/new/retry",  # file it again once its agent started (#5868)
        "/works/new/guess-project",  # New work's project guessed from its text (#3367)
        "/works/new/warm",  # an open New work form keeps a Work spare (#3590)
        "/works/{work_id:path}/chat",  # the New work receipt's link to the Work's chat (#3590)
        "/works/seen",  # mark Works read from the top bar's list (#3246)
        "/api/works/close-check",
        "/api/works/filed",  # an issue the deck filed starts its Work now (#3371)
        "/api/works/pr-ready",  # an agent's `gh pr ready` re-reads its row now (#3903)
        "/api/works/pr-ready/received",  # it printed that press's checklist (#4253)
        "/api/works/population",  # read-only rows for staging comparisons (#2250)
        "/api/works/needs-you",  # what needs the owner, for the deck chat (#3773)
        "/api/works/envelope",  # the owner's envelope, for the deck chat (#4928)
        "/api/works/envelope/seen",  # mark envelope items read when the owner asks (#4928)
        "/works/find",  # find a Work from a description, with a model (#6179)
        "/api/works/search",  # find a Work by topic, for the deck chat (#4828)
        "/api/works/{owner}/{repo}/{number:int}",  # one Work's status, for the deck chat (#4827)
        "/api/works/{owner}/{repo}/{number:int}/date",  # the day it waits for (#5766)
        "/api/works/status-log",  # every logged status change (#2751)
        "/api/works/status-log/flaps",  # the short trips somewhere and back (#2751)
        "/partials/works/{work_id:path}/background",  # what runs or waits, on open (#6137)
        "/partials/works/{work_id:path}/diff",  # the Work's diff, read on open (#2379)
        "/events/works/{work_id:path}",  # the Work page's own stream (#3228)
    }
    assert not any("run-trace" in path for path in paths)


# --- Active, Recent and Archived Works (#2201) ---------------------------------------------------


def _candidate(work: WorkRef = WORK, *, age: timedelta | None, live: bool = False):
    from agentdeck.work_overview import WorkCandidate

    at = NOW - age if age is not None else None
    return WorkCandidate(work, None, at, live)


def test_a_work_is_active_on_evidence_recent_by_activity_and_archived_otherwise():
    from agentdeck.work_overview import ACTIVE, ARCHIVED, RECENT, RECENT_WORK, classify_work

    assert classify_work(_candidate(age=timedelta(days=90), live=True), now=NOW) == ACTIVE
    assert classify_work(_candidate(age=timedelta(hours=30)), now=NOW) == RECENT
    assert classify_work(_candidate(age=RECENT_WORK), now=NOW) == RECENT
    assert classify_work(_candidate(age=RECENT_WORK + timedelta(seconds=1)), now=NOW) == ARCHIVED
    # A Work nothing has ever timed is not recent by default.
    assert classify_work(_candidate(age=None), now=NOW) == ARCHIVED


def _old(app, key: str, work: WorkRef) -> str:
    return _add(app, key, work, last_activity=NOW - timedelta(days=30))


def _active(app, key: str, work: WorkRef) -> str:
    """An old Work still current: its chat is mid-turn."""
    return _add(app, key, work, thinking=True, last_activity=NOW - timedelta(days=30))


def _candidates(app, *, current=()):
    from agentdeck.web.work_view import gather_pass
    from agentdeck.work_overview import bucket_works, work_candidates

    snapshot = gather_pass(app)
    found = work_candidates(
        snapshot.state,
        snapshot.projection,
        owned_insights=snapshot.owned,
        legs_by_chat=snapshot.legs,
        current_work_ids=current,
        presentation=snapshot.presentation,
    )
    buckets = bucket_works(found, now=NOW)
    return {
        item.ref: name
        for name in ("active", "recent", "archived")
        for item in getattr(buckets, name)
    }


def test_current_evidence_keeps_an_old_work_active(tmp_path):
    works = tuple(WorkRef("eerovil/agentdeck", n) for n in (1, 3, 5))
    working, attended, runtime = works
    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:working", working, thinking=True,
         last_activity=NOW - timedelta(days=30))
    for key, work in (("attended", attended), ("runtime", runtime)):
        _old(app, f"claude_code:test:{key}", work)
    _attention(app, _insight("claude_code:test:attended"))
    _old(app, "claude_code:test:archived", OTHER)

    buckets = _candidates(app, current={runtime.work_id})

    for work in works:
        assert buckets[work] == "active", work
    assert buckets[OTHER] == "archived"


def test_a_background_command_alone_does_not_keep_an_old_work_active(tmp_path):
    """#2783 review: a dev server left running is not the Work live; its helper agent is."""
    server_only, with_helper = (WorkRef("eerovil/agentdeck", n) for n in (21, 22))
    app = _app(tmp_path)
    old = NOW - timedelta(days=30)
    _add(app, "claude_code:test:server", server_only, thinking=True, last_activity=old,
         activity=BACKGROUND_TASK_ACTIVITY, status=SessionStatus.LIVE)
    parent = _add(app, "claude_code:test:parent", with_helper, thinking=True,
                  last_activity=old, activity=BACKGROUND_TASK_ACTIVITY,
                  status=SessionStatus.LIVE)
    _add(app, "claude_code:test:helper", thinking=True, last_activity=old,
         activity="Using tools", parent_session_key=parent, status=SessionStatus.LIVE)

    buckets = _candidates(app)

    assert buckets[server_only] == "archived"
    assert buckets[with_helper] == "active"


@pytest.mark.asyncio
async def test_a_running_verification_makes_a_work_current(tmp_path):
    from agentdeck.run_execution import ExecutionOutcome, OutcomeStore
    from agentdeck.web.work_view import current_work_ids

    executing, verifying = (WorkRef("eerovil/agentdeck", n) for n in (11, 13))
    app = _app(tmp_path)
    # A Poller Run's open outcome no longer makes its Work current (#3741).
    store = OutcomeStore(app.state.config.history.db_path)
    store.record(ExecutionOutcome(executing.work_id, "g1", "running",
                                  observed_at=NOW.timestamp()))
    store.close()
    queue = [
        {"id": "j1", "work_id": verifying.work_id.replace("eerovil", "Eerovil"), "run_id": "g",
         "state": "running",
         "purpose": "verification"},
        {"id": "j2", "work_id": OTHER.work_id, "run_id": "g", "state": "running", "purpose": ""},
        {"id": "j3", "work_id": WORK.work_id, "run_id": "g", "state": "done",
         "purpose": "verification"},
    ]

    assert await current_work_ids(app, queue) == {verifying.work_id}


def test_the_works_index_shows_active_and_recent_and_counts_the_archive(tmp_path):
    recent = WorkRef("eerovil/agentdeck", 3)
    app = _app(tmp_path, board=_board())
    _active(app, "claude_code:test:worker", WORK)
    _add(app, "claude_code:test:recent", recent, last_activity=NOW - timedelta(days=3))
    _old(app, "claude_code:test:old", OTHER)
    _old(app, "claude_code:test:older", WorkRef("eerovil/trailhead", 7))
    # Closed issues are in no open-issue list: their titles come from the cached record (#3257).
    _closed(app, {3: NOW - timedelta(hours=1), OTHER.number: NOW - timedelta(days=30)})

    html = _client(app).get("/works").text

    active = html.split('data-works-bucket="active"')[1].split('data-works-bucket="recent"')[0]
    recent_part = html.split('data-works-bucket="recent"')[1]
    assert f'data-work-id="{WORK.work_id}"' in active
    assert f'data-work-id="{recent.work_id}"' in recent_part
    assert "Issue 3" in recent_part
    assert f'data-work-id="{OTHER.work_id}"' not in html
    # The older Works are under the front page's Recently finished now (#4289).
    assert 'href="/#front-finished" data-older-link' in html
    assert f"Issue {OTHER.number}" in _client(app).get("/works/finished").text


@pytest.mark.asyncio
async def test_the_works_index_streams_only_its_changed_rows(tmp_path, monkeypatch):
    """#3228: ``/works`` keeps its list current, and a push carries only the rows that moved."""
    from test_change_budget import _EventsRequest, _until

    import agentdeck.web.routes_sse as sse

    recent = WorkRef("eerovil/agentdeck", 3)
    app = _app(tmp_path, board=_board())
    _active(app, "claude_code:test:worker", WORK)
    _add(app, "claude_code:test:recent", recent, last_activity=NOW - timedelta(days=3))
    await app.state.work_overview.refresh()
    assert 'sse-connect="/events?view=works-index&amp;repo="' in _client(app).get("/works").text

    # A change between the page load and the stream connecting still reaches the tab.
    _add(app, "claude_code:test:recent", recent, title="Moved before the stream connected")
    stream = sse._stream(_EventsRequest(app, view="works-index"))
    primed = await _until(stream, "event: works-index-")
    assert f'data-work-id="{recent.work_id}"' in primed and "data-work-same" not in primed
    assert "Moved before the stream connected" in primed
    assert "event: works-index-recent-count\ndata: 1\n" in primed

    # A chat change alone moves it: no overview pass, no ``works`` publication.
    monkeypatch.setattr(sse, "INDEX_MIN_INTERVAL_S", 0.0)
    _add(app, "claude_code:test:recent", recent, title="Renamed in its chat")
    pushed = await _until(stream, "event: works-index-")
    rows = pushed.split("event: works-index-recent\n", 1)[1].split("event: ", 1)[0]
    assert f'data-work-id="{recent.work_id}"' in rows and "data-work-same" not in rows
    assert f'<li hidden data-work-same data-work-id="{WORK.work_id}"' in pushed
    await stream.aclose()


def test_the_works_index_filters_by_project(tmp_path):
    trailhead = WorkRef("eerovil/trailhead", 7)
    recent = WorkRef("eerovil/agentdeck", 3)
    app = _app(tmp_path, board=_board())
    _active(app, "claude_code:test:worker", WORK)
    _add(app, "claude_code:test:recent", recent, last_activity=NOW - timedelta(days=3))
    _add(app, "claude_code:test:trailhead", trailhead, last_activity=NOW - timedelta(days=2))
    _old(app, "claude_code:test:old", OTHER)
    client = _client(app)

    everything = client.get("/works").text
    assert {WORK.work_id, recent.work_id, trailhead.work_id} <= set(_archived_ids(everything))
    assert re.findall(r'data-works-project="([^"]+)"', everything) == [
        "eerovil/agentdeck", "eerovil/trailhead"
    ]
    assert "All projects" in everything

    # Any spelling of the repository picks its Works in both buckets, and says so while shut.
    only = client.get("/works?repo=EEROVIL/Trailhead").text
    assert _archived_ids(only) == [trailhead.work_id]
    assert 'data-works-project-summary>eerovil/trailhead<' in only
    assert "No other Work moved this week." not in only
    agentdeck = client.get("/works?repo=eerovil/agentdeck").text
    assert set(_archived_ids(agentdeck)) == {WORK.work_id, recent.work_id}

    # A repository with nothing Active or Recent is still offered, so it can be cleared.
    gone = client.get("/works?repo=eerovil/nothing").text
    assert _archived_ids(gone) == []
    assert 'data-works-project="eerovil/nothing"' in gone and 'href="/works"' in gone


def test_one_project_offers_no_filter(tmp_path):
    app = _app(tmp_path, board=_board())
    _active(app, "claude_code:test:worker", WORK)

    html = _client(app).get("/works").text

    assert "data-works-project" not in html


def test_an_archived_work_keeps_its_canonical_page(tmp_path):
    app = _app(tmp_path)
    _old(app, "claude_code:test:old", OTHER)

    response = _client(app).get(work_href(OTHER.work_id))

    assert response.status_code == 200
    assert f'data-work-id="{OTHER.work_id}"' in response.text


def _archive(tmp_path, count: int):
    app = _app(tmp_path)
    for number in range(1, count + 1):
        repo = "eerovil/trailhead" if number % 10 == 0 else "eerovil/agentdeck"
        _add(app, f"claude_code:test:w{number}", WorkRef(repo, number),
             title=f"Task number {number}", last_activity=NOW - timedelta(days=30, hours=number))
    return app


def _archived_ids(html: str) -> list[str]:
    return re.findall(r'<li class="wd-row" data-work-id="([^"]+)"', html)


def _older_ids(html: str) -> list[str]:
    """The Works one Show older page lists (#4289), in order."""
    return re.findall(r'<article [^>]*data-work-id="([^"]+)"[^>]*data-front-in="older"', html)


def _found_ids(html: str) -> list[str]:
    """The current Works a search found past the front page's limit (#5885), in order."""
    place = html.split('id="front-found-rows"', 1)[1].split("</div>\n", 1)[0]
    return re.findall(r'<article [^>]*data-work-id="([^"]+)"', place)


def _older_next(html: str) -> str:
    """The address the page's Show older button asks next, "" when it is hidden at the end."""
    button = re.search(r'<button [^>]*id="front-older-more"[^>]*>', html).group(0)
    found = re.search(r'hx-get="([^"]+)"', button)
    return found.group(1).replace("&amp;", "&") if found and "hidden" not in button else ""


def _backfilled_inventory(app, monkeypatch, tmp_path, *works: WorkRef):
    """A deck upgraded from before the ``works`` table: the Works exist only as old
    ``session_issues`` rows of chats no scan loads any more, and startup backfills the
    inventory from them, stamping every row with the backfill's own time (#2140)."""
    import sqlite3

    from agentdeck.db import Db
    from agentdeck.state import AppState

    path = tmp_path / "upgraded.db"
    old = Db(path)
    for work in works:
        old.record_session_issue(
            f"claude_code:old:{work.number}", IssueRef(work.repository, work.number)
        )
    old.close()
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM works")  # the table did not exist before #2140
    conn.commit()
    conn.close()

    db = Db(path)
    AppState(db=db, budget_db=db)  # startup: the backfill
    backfilled = db.load_works()
    assert {work.work_id for work in works} <= set(backfilled)
    # The backfill is today, although nothing about these Works happened today.
    assert all(
        datetime.fromisoformat(row[2]) >= NOW - timedelta(minutes=5)
        for row in backfilled.values()
    )
    for name in ("load_works", "known_work_ids"):
        monkeypatch.setattr(app.state.app_state.db, name, getattr(db, name), raising=False)
    return db


@pytest.mark.asyncio
async def test_a_backfilled_work_only_the_inventory_remembers_is_archived_and_found(
    tmp_path, monkeypatch
):
    remembered = WorkRef("eerovil/trailhead", 412)
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    # WORK is in the inventory too, and still has a loaded chat: its chat's facts win.
    _backfilled_inventory(app, monkeypatch, tmp_path, remembered, WORK)
    client = _client(app)

    index = client.get("/works").text
    # Backfilled today, but nothing current or recent names it: Archived, not Recent.
    assert f'data-work-id="{remembered.work_id}"' not in index
    assert f'data-work-id="{WORK.work_id}"' in index
    found = client.get("/works/finished?search=1&q=trailhead%23412").text
    assert _older_ids(found) == [remembered.work_id]
    assert _older_ids(client.get("/works/finished?project=eerovil/trailhead").text) == [
        remembered.work_id
    ]
    page = client.get(work_href(remembered.work_id))
    assert page.status_code == 200 and f'data-work-id="{remembered.work_id}"' in page.text
    overview = await _overview(app)
    assert [card.work_id for card in overview.cards] == [WORK.work_id]


@pytest.mark.asyncio
async def test_the_recurring_views_never_read_the_whole_inventory(tmp_path, monkeypatch):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    _backfilled_inventory(app, monkeypatch, tmp_path, *(WorkRef("eerovil/old", n)
                                                        for n in range(1, 40)))

    def forbidden():
        raise AssertionError("the whole inventory was read outside the archive view")

    monkeypatch.setattr(app.state.app_state.db, "load_works", forbidden, raising=False)
    overview = await _overview(app)
    assert [card.work_id for card in overview.cards] == [WORK.work_id]
    assert _client(app).get("/works").status_code == 200
    assert _client(app).get(work_href("github_issue:eerovil/old#7")).status_code == 200


def test_show_older_pages_by_a_cursor_newest_first(tmp_path):
    """#4289: Show older lists ten older Works a press, newest first, each once, and hands out
    the next page as a time and a Work id, so the end of the list has no button."""
    from agentdeck.web.routes_works import OLDER_PAGE_SIZE

    app = _archive(tmp_path, 25)
    # One archived before Archive was removed (#5766) is listed like the others, once.
    from test_work_hidden import _plain_hide

    _plain_hide(app.state.control_db, WorkRef("eerovil/agentdeck", 1).work_id)
    client = _client(app)

    first = client.get("/works/finished").text
    assert len(_older_ids(first)) == OLDER_PAGE_SIZE
    assert _older_ids(first)[0] == WorkRef("eerovil/agentdeck", 1).work_id
    # Same rows as the front page's, without its buttons, and open issues say so.
    assert 'class="fr fr-' in first and "fr-side" not in first
    # No cached record says these issues are open, so none is called open (#4289 review).
    assert "data-older-open" not in first
    seen = _older_ids(first)
    href = _older_next(first)
    while href:
        page = client.get(href).text
        seen += _older_ids(page)
        href = _older_next(page)
    assert len(seen) == 25 and len(set(seen)) == 25
    assert 'id="front-older-more" hx-swap-oob="true" hidden' in page
    # A Work moving newer between presses neither skips nor repeats a row on the next one.
    second = client.get(_older_next(first)).text
    _add(
        app,
        "claude_code:test:w3",
        WorkRef("eerovil/agentdeck", 3),
        title="Task number 3",
        last_activity=NOW - timedelta(days=8),
    )
    again = client.get(_older_next(first)).text
    assert _older_ids(again) == _older_ids(second)


@pytest.mark.asyncio
async def test_show_older_lists_closed_works_by_when_they_closed(tmp_path, monkeypatch):
    """#4289: a Work finished before the front page's 24 hours is under Show older, by its
    close time; the live list's own rows are not repeated."""
    app = _archive(tmp_path, 3)
    closed = WorkRef("eerovil/agentdeck", 2)
    recent = [WorkRef("eerovil/agentdeck", n) for n in range(40, 47)]
    # #40-#44 finished in the last 24 hours; #45 and #46 before.
    ended = {
        work.number: NOW - timedelta(days=1 if work.number > 44 else 0, hours=work.number - 40)
        for work in recent
    }
    for work in recent:
        _add(app, f"claude_code:test:r{work.number}", work, last_activity=ended[work.number])
    _closed(app, {2: NOW - timedelta(days=10), **ended})
    # #1 is still open and was last active after #2 closed; #3 has no record at all.
    _add(app, "claude_code:test:w1", WorkRef("eerovil/agentdeck", 1),
         title="Task number 1", last_activity=NOW - timedelta(days=9))
    # #50 is closed, but its record has no `closedAt` yet: the live list cannot place it, so
    # it is listed here, among the closed ones by its last activity.
    untimed = WorkRef("eerovil/agentdeck", 50)
    _add(app, "claude_code:test:w50", untimed, last_activity=NOW - timedelta(days=2))
    closed_lookup = app.state.issues.cached_issues

    def lookup(refs):
        records = closed_lookup(refs)
        if ("eerovil/agentdeck", 1) in refs:
            records[("eerovil/agentdeck", 1)] = {"title": "Issue 1", "state": "OPEN"}
        if ("eerovil/agentdeck", 50) in refs:
            records[("eerovil/agentdeck", 50)] = {
                "title": "Issue 50", "state": "CLOSED", "is_pr": False
            }
        return records

    app.state.issues.cached_issues = lookup
    # #45 closed over a day ago but still counts as Active: the live list leaves it out, so
    # it is listed here all the same.
    from agentdeck import work_overview

    classify = work_overview.classify_work

    def still_active(candidate, *, now):
        if candidate.ref == recent[5]:
            return work_overview.ACTIVE
        return classify(candidate, now=now)

    monkeypatch.setattr(work_overview, "classify_work", still_active)
    await app.state.work_overview.refresh()

    html = _client(app).get("/works/finished").text

    # The live list draws the last 24 hours'; the rest by close time, then the open ones by
    # activity, however recent; a Work whose issue state is unknown is not called open.
    ids = _older_ids(html)
    assert ids == [
        *(work.work_id for work in recent[5:]),
        untimed.work_id,
        closed.work_id,
        WorkRef("eerovil/agentdeck", 1).work_id,
        WorkRef("eerovil/agentdeck", 3).work_id,
    ]
    assert html.count("data-older-open") == 1
    first_open = html.split('data-work-id="github_issue:eerovil/agentdeck#1"', 1)[1]
    assert "data-older-open" in first_open.split("</article>", 1)[0]
    # An older row opens its Work page on a phone too, never its chat.
    assert "data-chat-href" not in html
    # Page by page, the order is the same: a cursor across the closed/open line goes on.
    monkeypatch.setattr("agentdeck.web.routes_works.OLDER_PAGE_SIZE", 1)
    paged, url = [], "/works/finished"
    client = _client(app)
    for _ in range(len(ids)):
        page_html = client.get(url).text
        paged += _older_ids(page_html)
        url = _older_next(page_html)
        if not url:
            break
    assert paged == ids

    # A search is newest first by the time each row shows, closed or not (#6079), page by page
    # too: #46 closed before #45, and its chat went on after #45's.
    _add(app, "claude_code:test:r46", recent[6], last_activity=NOW - timedelta(hours=20))
    searched, url = [], "/works/finished?search=1&q=agentdeck"
    while url:
        page_html = client.get(url).text
        searched += _older_ids(page_html)
        url = _older_next(page_html)
    first, third = (WorkRef("eerovil/agentdeck", n).work_id for n in (1, 3))
    assert ids[:2] == [recent[5].work_id, recent[6].work_id]
    assert searched == [
        recent[6].work_id, recent[5].work_id, untimed.work_id, first, closed.work_id, third
    ]


def test_show_older_searches_and_filters_by_project(tmp_path):
    app = _archive(tmp_path, 30)
    client = _client(app)

    # Every word must appear, in any case.
    found = _older_ids(client.get("/works/finished?search=1&q=TASK number 7").text)
    assert set(found) == {WorkRef("eerovil/agentdeck", n).work_id for n in (7, 17, 27)}
    trailhead = _older_ids(client.get("/works/finished?project=EEROVIL/Trailhead").text)
    assert set(trailhead) == {WorkRef("eerovil/trailhead", n).work_id for n in (10, 20, 30)}
    # The issue spelling finds the Work too.
    assert _older_ids(client.get("/works/finished?search=1&q=trailhead%2310").text) == [
        WorkRef("eerovil/trailhead", 10).work_id
    ]
    # A Poller project's name finds its repositories' Works, as it does on the page (#4624).
    app.state.issues.read_board = lambda: BoardView(
        scopes=(BoardScope("bazaar", org="eerovil", issue_repositories=("eerovil/trailhead",)),)
    )
    bazaar = _older_ids(client.get("/works/finished?search=1&q=bazaar").text)
    assert set(bazaar) == set(trailhead)
    empty = client.get("/works/finished?search=1&q=nothing-like-this").text
    assert _older_ids(empty) == [] and "No finished Work matches." in empty
    # An emptied box lists nothing and puts the first page's button back.
    cleared = client.get("/works/finished?search=1&q=").text
    assert _older_ids(cleared) == [] and "data-older-none" not in cleared
    assert _older_next(cleared) == "/works/finished"


def _titled(app, **records):
    """Cached open-issue records titled ``Task number <n>``, as the webhooks keep them; a
    keyword ``n<number>`` overrides that issue's fields."""

    def lookup(refs):
        return {
            (repository, number): {
                "title": f"Task number {number}",
                "state": "open",
                "is_pr": False,
                **records.get(f"n{number}", {}),
            }
            for repository, number in refs
        }

    app.state.issues.cached_issues = lookup


def test_the_work_search_finds_a_work_by_topic_in_its_summary_or_issue_body(tmp_path):
    """#4828: a Work is found by words its title lacks, from its summary or its issue's held
    body, with no GitHub call; more of the words rank first, then the newest Work."""
    from agentdeck.work_resolution import WorkResolution

    app = _archive(tmp_path, 12)
    db = app.state.app_state.db
    summary = WorkResolution(
        WorkRef("eerovil/agentdeck", 5).work_id, "Weekly use runs out", "", "", ""
    )
    db.set_work_resolution(replace(summary, background="The Claude usage window.",
                                   rationale="Cheaper than a dashboard."))
    asked = []

    def held(refs):
        refs = list(refs)
        asked.append(len(refs))
        return {("eerovil/agentdeck", 8): "Plan the weekly budget."}

    app.state.issues.held_issue_texts = held
    _titled(app)
    client = _client(app)

    body = client.get("/api/works/search?q=Weekly  USAGE").json()
    assert body["query"] == "weekly usage"
    assert [(row["ref"], row["matched"], row["words"]) for row in body["works"]] == [
        ("eerovil/agentdeck#5", ["summary"], 2),
        ("eerovil/agentdeck#8", ["body"], 1),
    ]
    assert body["works"][0]["title"] == "Task number 5"
    assert body["works"][0]["headline"] == "Not listed"
    assert asked == [12]  # every Work's body in one read
    assert body["bodies"] == {"held": 1, "searched": 12}
    # Filler words are dropped and a word matches a word's start only: "use" finds "usage"
    # in #5's background, never "because"; a ref is exact, so "#1" is not #10, #11 or #12.
    spoken = client.get("/api/works/search?q=what is the weekly use").json()
    assert spoken["query"] == "weekly use"
    assert [row["ref"] for row in spoken["works"]][:2] == [
        "eerovil/agentdeck#5",
        "eerovil/agentdeck#8",
    ]
    exact = client.get("/api/works/search?q=%231").json()["works"]
    assert [(row["ref"], row["matched"]) for row in exact] == [("eerovil/agentdeck#1", ["ref"])]
    # A ref's Work comes first, before Works that only share words; filler beside a ref
    # is no search word. Every part of the summary is searched, its rationale too.
    named = client.get("/api/works/search?q=%233 weekly").json()["works"]
    assert [row["ref"] for row in named] == [f"eerovil/agentdeck#{n}" for n in (3, 5, 8)]
    filler = client.get("/api/works/search?q=%233 is it").json()["works"]
    assert [row["ref"] for row in filler] == ["eerovil/agentdeck#3"]
    assert [row["ref"] for row in client.get("/api/works/search?q=dashboard").json()["works"]] == [
        "eerovil/agentdeck#5"
    ]
    # The ref's words are no topic: "github" or the repository's name alone matches nothing.
    assert client.get("/api/works/search?q=github issue").json()["works"] == []
    # A title hit outranks a body hit; equal ones go newest first; ``limit`` caps the list.
    # The search reads no live chat (#4839 review), and none of these old Works has a stored
    # date, so the newer issue comes first.
    rows = client.get("/api/works/search?q=number&limit=3").json()["works"]
    assert [row["ref"] for row in rows] == [
        "eerovil/agentdeck#12", "eerovil/agentdeck#11", "eerovil/trailhead#10"
    ]
    assert client.get("/api/works/search?q=trailhead%2310").json()["works"][0]["ref"] == (
        "eerovil/trailhead#10"
    )
    assert client.get("/api/works/search?q=nothing-like-this").json()["works"] == []
    assert client.get("/api/works/search?q=%20").status_code == 400


def test_a_description_finds_the_work_a_model_picks(tmp_path, monkeypatch):
    """#6179: a model turns a description into words, the deck ranks its Works by them and
    the model picks; the best-ranked fill the rest, and no answer leaves the typed words."""
    from agentdeck import guess_cli

    app = _archive(tmp_path, 12)
    _titled(app, n4={"title": "Dark theme for the menu"}, n7={"title": "Dark roast"},
            n9={"title": "Theme park <b>"})
    app.state.issues.held_issue_texts = lambda refs: {}
    replies, asked = [], []

    async def runner(account, prompt, **options):
        asked.append((prompt, options))
        return replies.pop(0)

    monkeypatch.setattr(guess_cli, "run_claude", runner)
    client = _client(app)

    def find(q, *answers):
        replies[:] = answers
        asked.clear()
        html = client.post("/works/find", data={"q": q}).text
        return [int(n) for n in re.findall(r'href="/works/[^"]*%23(\d+)"', html)], html

    # Ranked #4 (both words), then #7 and #9; the model names the third, a number past the
    # list and one row twice.
    ids, html = find("tumma ulkoasu", "dark theme", "3, 99 3")
    assert sorted(ids) == [4, 7, 9] and ids[1] == 4
    assert "tumma ulkoasu" in asked[0][0]
    assert "1. Dark theme for the menu (agentdeck#4)" in asked[1][0]
    assert all(options == {"model": "sonnet", "thinking": False} for _, options in asked)
    assert "Theme park &lt;b&gt;" in html and "did not answer" not in html
    # None fits: the ranking stands, and the model did answer. A failed pick says it did not.
    assert "0 when none fits" in asked[1][0]
    ids, html = find("tumma ulkoasu", "dark theme", "0")
    assert ids[0] == 4 and "You may mean" in html and "did not answer" not in html
    ids, html = find("tumma ulkoasu", "dark theme", None)
    assert ids[0] == 4 and "did not answer" in html
    # No words from the model: the typed ones rank, it is not asked to pick, and that is said.
    ids, html = find("dark", None)
    assert sorted(ids) == [4, 7] and "did not answer" in html and len(asked) == 1
    ids, html = find("tumma", "olematon")
    assert ids == [] and "No Work seems to match" in html and "did not answer" not in html
    ids, html = find("tumma", None)
    assert ids == [] and "No Work seems to match" in html and "did not answer" in html
    # A secret or an empty box asks nothing; another site's form is refused.
    assert find("/secret TOKEN dark")[1] == "" and find("  ")[1] == "" and not asked
    refused = client.post("/works/find", data={"q": "dark"}, headers={"origin": "https://x.example"})
    assert refused.status_code == 403 and not asked
    app.state.db.record_guessing_enabled(False)
    ids, html = find("dark")
    assert sorted(ids) == [4, 7] and "is off in Settings" in html and not asked
    ids, html = find("tumma")
    assert ids == [] and "is off in Settings" in html and not asked


def test_the_work_search_keeps_the_newer_archived_work_at_its_limit(tmp_path, monkeypatch):
    """#4839 review: Works only the inventory remembers have no activity. Their cached issue's
    close time dates them, and with no date at all the higher issue number goes first, so a
    tie at the limit never keeps #1 over #12."""
    app = _app(tmp_path)
    _backfilled_inventory(
        app, monkeypatch, tmp_path, *(WorkRef("eerovil/old", n) for n in (1, 2, 12))
    )
    client = _client(app)
    app.state.issues.held_issue_texts = lambda refs: {
        ref: "Redraw the map layout." for ref in refs
    }
    rows = client.get("/api/works/search?q=map&limit=2").json()["works"]
    assert [row["ref"] for row in rows] == ["eerovil/old#12", "eerovil/old#2"]
    # A cached close time is newer than no date: #1 closed recently comes first.
    _closed(app, {1: NOW - timedelta(days=2)})
    rows = client.get("/api/works/search?q=map&limit=2").json()["works"]
    assert [row["ref"] for row in rows] == ["eerovil/old#1", "eerovil/old#12"]


@pytest.mark.asyncio
async def test_the_work_search_reads_off_the_loop_and_never_builds_the_overview(
    tmp_path, monkeypatch
):
    """#4839 review: every stored read runs in a worker thread, the overview is read as
    built (never refreshed), an unstarted Work with no chat is found, and a GitHub rename or
    close the overview has not caught up with shows from the cached record."""
    import agentdeck.web.work_view as work_view
    import agentdeck.work_overview as work_overview

    app = _app(tmp_path)
    _add(app, "claude_code:test:live", WORK, title="Live chat", thinking=True)
    _titled(app)
    reads = []

    def off_loop(name, value):
        def read(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                reads.append(name)
                return value(*args) if callable(value) else value
            raise AssertionError(f"{name} read on the event loop")

        return read

    db = app.state.app_state.db
    for name in ("load_works", "work_resolution_texts"):
        monkeypatch.setattr(db, name, off_loop(name, getattr(db, name)))
    lookup = app.state.issues.cached_issues
    app.state.issues.cached_issues = off_loop("cached_issues", lookup)
    app.state.issues.held_issue_texts = off_loop("held_issue_texts", lambda refs: {})
    fresh = WorkRef("eerovil/agentdeck", 77)
    monkeypatch.setattr(
        work_overview, "unstarted_issues", off_loop("unstarted", {fresh: NOW - timedelta(hours=1)})
    )
    monkeypatch.setattr(
        app.state, "collector", type("Scans", (), {"initial_scans_finished": lambda self: True})()
    )
    client = _client(app)

    # No overview built yet: the search answers from what is stored, and says not ready.
    body = client.get("/api/works/search?q=task").json()
    assert body["ready"] is False
    assert {row["ref"] for row in body["works"]} >= {fresh.source_key}
    assert {"load_works", "cached_issues", "held_issue_texts", "unstarted"} <= set(reads)
    unstarted = next(row for row in body["works"] if row["ref"] == fresh.source_key)
    assert unstarted["headline"] == "Not started"

    await app.state.work_overview.refresh()

    def never(*args, **kwargs):
        raise AssertionError("the search built or refreshed the overview")

    monkeypatch.setattr(work_view, "gather_pass", never)
    monkeypatch.setattr(app.state.work_overview, "current", never)
    monkeypatch.setattr(app.state.work_overview, "refresh", never)
    body = client.get("/api/works/search?q=task&limit=50").json()
    assert body["ready"] is True
    (row,) = [row for row in body["works"] if row["ref"] == WORK.source_key]
    assert row["title"] == f"Task number {WORK.number}"
    # Renamed and closed on GitHub since the overview was built: the record's newer title
    # finds it and names it, and the headline says the issue closed.
    _titled(app, **{f"n{WORK.number}": {"title": "Rename the exporter", "state": "closed"}})
    (row,) = client.get("/api/works/search?q=exporter").json()["works"]
    assert (row["ref"], row["title"], row["headline"]) == (
        WORK.source_key,
        "Rename the exporter",
        "Issue closed",
    )
    # The symmetric case (#4839 review round 3): a Work the built overview holds as finished
    # whose issue was reopened since says so, never its old Finished headline.
    work_overview_service = app.state.work_overview
    finished = [
        replace(card, work_state="done") if card.work_id == WORK.work_id else card
        for card in work_overview_service.overview.cards
    ]
    monkeypatch.setattr(
        work_overview_service, "overview",
        replace(work_overview_service.overview, cards=tuple(finished)),
    )
    _titled(app, **{f"n{WORK.number}": {"title": "Rename the exporter", "state": "open"}})
    (row,) = client.get("/api/works/search?q=exporter").json()["works"]
    assert row["headline"] == "Reopened"
    # Record and card agree: the built headline stands.
    _titled(app, **{f"n{WORK.number}": {"title": "Rename the exporter", "state": "closed"}})
    (row,) = client.get("/api/works/search?q=exporter").json()["works"]
    assert row["headline"] not in ("Reopened", "Issue closed")


def test_the_archived_view_lands_on_recently_finished(tmp_path):
    app = _archive(tmp_path, 2)
    moved = _client(app).get("/works?view=archived&q=x", follow_redirects=False)
    assert moved.status_code == 302 and moved.headers["location"] == "/#front-finished"


def test_recently_created_pages_twenty_newest_first(tmp_path, monkeypatch):
    """#5064: Recently created lists twenty Works a press, newest recorded first, each once,
    open and finished alike, without buttons; its button carries the cursor and the count so
    far, and the project tab narrows it. Its first page loads only when the group scrolls
    into view, so the front page builds none of its rows. Pages of five keep it quick."""
    from agentdeck.web import routes_works

    assert routes_works.CREATED_PAGE_SIZE == 20  # the owner's number
    monkeypatch.setattr(routes_works, "CREATED_PAGE_SIZE", 5)
    app = _archive(tmp_path, 12)
    recorded = {
        WorkRef("eerovil/trailhead" if n % 10 == 0 else "eerovil/agentdeck", n).work_id: (
            "github_issue",
            "x",
            (NOW - timedelta(hours=100 - n)).isoformat(),
        )
        for n in range(1, 13)
    }
    # Rows of one batch share its time: they go by issue number, #11 before #9.
    for n in (1, 2, 9, 11):
        backfill = ("github_issue", "x", "2026-09-23T00:00:00+00:00")
        recorded[WorkRef("eerovil/agentdeck", n).work_id] = backfill
    monkeypatch.setattr(app.state.app_state.db, "load_works", lambda: recorded, raising=False)
    client = _client(app)

    def ids(html: str) -> list[str]:
        return re.findall(r'<article [^>]*data-work-id="([^"]+)"[^>]*data-front-in="created"', html)

    def following(html: str) -> str:
        button = re.search(r'<button [^>]*id="front-created-more"[^>]*>', html).group(0)
        found = re.search(r'hx-get="([^"]+)"', button)
        return found.group(1).replace("&amp;", "&") if found and "hidden" not in button else ""

    first = client.get("/works/created").text
    assert len(ids(first)) == 5
    assert ids(first)[0] == WorkRef("eerovil/agentdeck", 12).work_id
    assert 'class="fr fr-' in first and "fr-side" not in first
    assert 'id="front-created-count" hx-swap-oob="true">5<' in first
    seen, href, page = ids(first), following(first), first
    while href:
        page = client.get(href).text
        seen += ids(page)
        href = following(page)
    assert len(seen) == 12 and len(set(seen)) == 12
    assert seen[-4:] == [WorkRef("eerovil/agentdeck", n).work_id for n in (11, 9, 2, 1)]
    assert 'id="front-created-count" hx-swap-oob="true">12<' in page
    assert 'id="front-created-more" hx-swap-oob="true" hidden' in page
    # A Work created between presses neither skips nor repeats a row on the next one.
    second = client.get(following(first)).text
    recorded[WorkRef("eerovil/agentdeck", 99).work_id] = ("github_issue", "x", NOW.isoformat())
    assert ids(client.get(following(first)).text) == ids(second)
    assert ids(client.get("/works/created").text)[0] == WorkRef("eerovil/agentdeck", 99).work_id

    trailhead = ids(client.get("/works/created?project=eerovil/trailhead").text)
    assert trailhead == [WorkRef("eerovil/trailhead", 10).work_id]

    # The page asks the Controller about its own rows (#6164): one it holds shows its decision,
    # one it has not run is unknown, and none says the Controller is off.
    assert "The Work Controller is off" in client.get("/works/created").text
    _hold(app, WorkRef("eerovil/agentdeck", 99), WorkRef("eerovil/trailhead", 10))
    app.state.controller_views = {}
    asked = client.get("/works/created").text
    assert "Held for a person" in asked and "Status unknown" in asked
    assert "The Work Controller is off" not in asked

    page = client.get("/").text
    section = page.split('id="front-created"', 1)[1].split("</section>", 1)[0]
    assert 'hx-get="/works/created"' in section and "intersect once" in section
    assert "<article" not in section
    # A live push never replaces the rows loaded: nothing in the section is a push target.
    assert "sse-swap" not in section
    # The very last group on the page.
    assert page.index('id="front-created"') > page.index('id="front-stopped"')
    # While the search is open the group hides, like Recently stopped: the search does not
    # filter its rows, so its header would count matches over every loaded row (#5064 review).
    from agentdeck.web import routes_works as works_module

    css = (Path(works_module.__file__).parent / "static" / "app.css").read_text()
    assert ".front-bar.finding ~ :is(.front-stopped, .front-created, .work-other)" in css
    # A tab change during the very first load reloads at once: a spent `intersect once` with
    # unchanged attributes is never re-armed by htmx (#5064 review).
    js = (Path(works_module.__file__).parent / "static" / "front_filters.js").read_text()
    assert "rows.childElementCount > 0 || more.classList.contains('htmx-request')" in js


@pytest.mark.asyncio
async def test_recently_finished_always_shows_with_show_older(tmp_path):
    """#4289: with nothing finished in 24 hours the header still shows, and Show older under it
    is how the archive is reached; the footer no longer links an Archived view."""
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK)
    _old(app, "claude_code:test:old", OTHER)
    _old(app, "claude_code:test:older", WorkRef("eerovil/trailhead", 7))

    overview = await _overview(app)

    assert [card.work_id for card in overview.cards] == [WORK.work_id]
    from agentdeck.web.work_view import render_work_front

    finished = render_work_front(app.state.templates, overview, "finished")
    assert 'data-front-group="finished" data-front-keep' in finished
    assert "Nothing finished in the last 24 hours" in finished
    assert "Archived" not in render_work_front(app.state.templates, overview, "board")
    page = _client(app).get("/").text
    section = page.split('id="front-finished"', 1)[1].split("</section>", 1)[0]
    assert 'id="front-older-rows"' in section and 'hx-get="/works/finished"' in section
    # The search is above the list, outside every part a push replaces (#4624).
    bar = page.split('id="front-bar"', 1)[1].split("</nav>", 1)[0]
    assert 'id="front-find-input"' in bar and "sse-swap" not in bar


#: Set while a test watches the event loop for disk reads (#4845): an audit hook cannot be
#: removed, so it stays installed and records only while this holds a list.
_LOOP_OPENS: list | None = None


def _loop_open_hook(event: str, args: tuple) -> None:
    if _LOOP_OPENS is None or event not in ("open", "sqlite3.connect"):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # a worker thread: the reads belong there
    _LOOP_OPENS.append((event, args[0] if args else None))


def test_the_works_list_and_show_older_read_no_disk_on_the_event_loop(tmp_path, monkeypatch):
    """#4845: ``/works`` and Show older make no SQLite statement and open no file on the
    event loop, the one loop that serves every request: each is read in a thread and handed
    in. ``os.stat`` (``Path.stat``, ``exists``, ``getmtime``) is watched too: an audit hook
    does not see it. The pass is caught at its hardest: a session presentation cache miss,
    which runs ``visible_sessions``; a pull request wait with no Work named, on a chat in two Works,
    which looks up the chat's legs; another process's write to the wake-on file; and a Show
    older search, which builds rows."""
    import os
    import sqlite3
    import sys
    import time

    from agentdeck.wake_on import KIND_PULL_REQUEST, WakeOnRegistry, WakeRequest

    global _LOOP_OPENS
    # Capture this app's connections as they open. Scanning the whole worker heap
    # here made the cost depend on every test before this one (#5619).
    connections = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        connections.append(conn)
        return conn

    with monkeypatch.context() as setup:
        setup.setattr(sqlite3, "connect", connect)
        app = _archive(tmp_path, 2)
        shared = _add(app, "claude_code:test:both", WORK, OTHER)
        client = _client(app)
        paths = ("/works", "/works/finished", "/works/finished?search=1&q=task")
        for path in paths:  # first loads: templates, lazy imports, schema checks
            assert client.get(path).status_code == 200

    statements: list = []

    def traced(statement: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        statements.append(statement)

    assert app.state.app_state.db._conn in connections  # noqa: SLF001
    for conn in connections:
        with contextlib.suppress(sqlite3.ProgrammingError):  # already closed during setup
            conn.set_trace_callback(traced)
    sys.addaudithook(_loop_open_hook)
    _LOOP_OPENS = []
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if _LOOP_OPENS is not None:
            try:
                asyncio.get_running_loop()
                _LOOP_OPENS.append(("stat", os.fspath(path)))
            except (RuntimeError, TypeError):
                pass  # a worker thread's, or a descriptor
        return real_stat(path, *args, **kwargs)

    os.stat = stat
    registry = app.state.wake_on.registry
    try:
        for path in paths:
            # Another process waits on a pull request for neither Work by name.
            WakeOnRegistry(registry.path).add(
                WakeRequest(
                    id=f"w-{len(statements)}-{path}",
                    session_key=shared,
                    chat_id=shared,
                    kind=KIND_PULL_REQUEST,
                    repository="eerovil/agentdeck",
                    number=OTHER.number,
                    registered_at=time.time(),
                    deadline=time.time() + 3600,
                )
            )
            # A session change: the presentation's cache misses.
            _add(app, shared, WORK, OTHER, title=f"Both {path}")
            response = client.get(path)
            assert response.status_code == 200
            if path.startswith("/works/finished"):
                assert _older_ids(response.text)
        # Every page's, not this pass's: Jinja's check that a template file did not change,
        # a ``stat`` per template rendered.
        import agentdeck.web as web

        templates = os.path.join(os.path.dirname(os.path.realpath(web.__file__)), "templates")
        opened = [
            entry
            for entry in _LOOP_OPENS
            if not os.path.realpath(str(entry[1])).startswith(templates + os.sep)
        ]
    finally:
        _LOOP_OPENS = None
        os.stat = real_stat
        for conn in connections:
            with contextlib.suppress(sqlite3.ProgrammingError):
                conn.set_trace_callback(None)
    assert statements == [], statements
    assert opened == [], "\n".join(map(str, opened))
    # The other process's waits were read in the thread and taken on the loop.
    assert {wait.id for wait in registry._requests} >= {"w-0-/works"}  # noqa: SLF001


def test_viewing_and_classifying_works_writes_nothing(tmp_path):
    from pathlib import Path

    from agentdeck.run_execution import ExecutionOutcome, OutcomeStore

    app = _archive(tmp_path, 12)
    db = Path(app.state.config.history.db_path)
    store = OutcomeStore(db)
    store.record(ExecutionOutcome(WORK.work_id, "g", "running", observed_at=NOW.timestamp()))
    store.close()

    def files() -> dict[str, bytes]:
        # The database and its write-ahead log; ``-shm`` is a reader's shared index, not data.
        return {p.name: p.read_bytes() for p in (db, db.with_name(db.name + "-wal")) if p.exists()}

    before = files()
    client = _client(app)
    for path in ("/works", "/works/finished?search=1&q=task", work_href(OTHER.work_id)):
        client.get(path)
    assert files() == before


# --- in the browser -------------------------------------------------------------------------------


def _browser_app(tmp_path, *unstarted: WorkRef):
    """Two Works and a manual chat, with a chat-local pull request; each of ``unstarted`` is
    an open issue no agent works on yet: a Work with no chat (#3558)."""
    app = _app(tmp_path, board=_board())
    if unstarted:
        from agentdeck.issue_context import IssueBacklog, IssueContext, RepositoryIssues

        issues = tuple(
            IssueContext(
                ref.repository, ref.number, f"Issue {ref.number}",
                f"https://github.com/{ref.repository}/issues/{ref.number}", "open",
                created_at=(NOW - timedelta(hours=1)).isoformat(),
            )
            for ref in unstarted
        )
        scope = BoardScope("agentdeck", org="eerovil", ownership_labels=("agent",),
                           issue_repositories=("eerovil/agentdeck",))
        backlog = IssueBacklog(
            repositories=(RepositoryIssues("eerovil/agentdeck", issues, present=True, age_s=60.0),),
            board=BoardView(scopes=(scope,)),
        )
        app.state.issues.read_board = lambda: backlog.board
        app.state.issues.cached = lambda: backlog
    # Mid-turn: something current keeps a Work the deck does not run itself listed. Both
    # Works are, so the front page lists two (#3984): an idle one is only counted as quiet.
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", thinking=True)
    _add(app, "codex:test:review", WORK, title="Review the Work UI")
    _add(app, "claude_code:test:cleanup", OTHER, title="Remove legacy paths", thinking=True)
    _add(app, "claude_code:test:manual", thinking=True, title="A chat started by hand")
    return app


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_chat_page_loaded_on_its_own_opens_in_the_front_page_columns(tmp_path):
    """#2346: on a desktop, a chat page loaded on its own is laid out the way front page →
    Work → chat lays it out — the front page, the chat's Work and the chat side by side, each
    column on its own stream, and Back stepping to the front page: the Work is on the page
    already (#6231). A chat no Work owns gets the front page and an empty Work column."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    work_path = work_href(WORK.work_id)
    chat_path = "/sessions/claude_code:test:worker"
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(_SOURCE_LOG)
        await page.goto(base + chat_path)
        await page.wait_for_function(
            f"""() => document.querySelector('.front-columns > .session-sidebar #front-needs')
              && document.querySelector(
                '.front-columns > .work-column .work-main[data-work-id="{WORK.work_id}"]')
              && document.querySelector('.front-columns > .session-detail')"""
        )
        assert await page.evaluate("location.pathname") == chat_path
        await page.evaluate("() => { window.__samePage = true; }")
        # The chats list, its head and the board strip are gone from the page.
        for gone in ("#chat-list", "#board-strip", "#sessions"):
            assert await page.locator(gone).count() == 0, gone
        await _assert_one_open_row(page, WORK.work_id)
        boxes = await page.evaluate(_column_boxes())
        assert boxes["front"]["right"] <= boxes["work"]["left"]
        assert boxes["work"]["right"] <= boxes["chat"]["left"]
        assert boxes["chat"]["right"] <= 1440
        await page.wait_for_function(
            f"""() => {{ const open = ({_OPEN_STREAMS})();
              return open.filter(u => u === '/events?view=works').length === 1
                && ({_SHARED_STREAM})(open); }}"""
        )
        if screenshot_dir:
            await page.screenshot(
                path=str(Path(screenshot_dir) / "issue-2346-chat-loaded-on-its-own.png"))

        # The Work's own row, with both on the page, adds no step either (#6231).
        length = await page.evaluate("history.length")
        await page.locator(
            f'.session-sidebar [data-work-id="{WORK.work_id}"] a.fr-body').first.click()
        await page.wait_for_function(f"location.pathname === {work_path!r}")
        assert await page.locator(".front-columns > .session-detail").count() == 1
        await page.evaluate("path => AgentDeckSessionNavigation.open(path)", await page.evaluate(
            "document.querySelector('.work-column .work-main').dataset.openChat"))
        await page.wait_for_function(f"location.pathname !== {work_path!r}")
        chat_path = await page.evaluate("location.pathname")
        assert await page.evaluate("history.length") == length
        await page.go_back()
        await page.wait_for_function(
            "() => location.pathname === '/' && !document.querySelector('.session-layout')"
        )
        await page.locator("main #front-needs").wait_for(state="attached")
        assert await page.evaluate("window.__samePage") is True
        assert await page.evaluate("window.__doubled") == []

        # Forward brings the chat and its Work again, and a reload keeps the entries under
        # it rather than stacking them again.
        await page.go_forward()
        await page.wait_for_function(
            f"""() => location.pathname === {chat_path!r}
              && document.querySelector('.front-columns > .work-column .work-main')
              && document.querySelector('.front-columns > .session-detail')"""
        )
        length = await page.evaluate("history.length")
        await page.reload()
        await page.wait_for_function(
            "() => document.querySelector('.front-columns > .work-column .work-main')"
        )
        assert await page.evaluate("history.length") == length
        await page.close()

        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.goto(base + "/sessions/claude_code:test:manual")
        await page.wait_for_function(
            "() => document.querySelector('.front-columns > .session-sidebar #front-needs')"
            " && document.querySelector('.front-columns > .work-column .work-column-empty')"
        )
        await page.go_back()
        await page.wait_for_function(
            "() => location.pathname === '/' && !document.querySelector('.session-layout')"
        )
        await page.close()

        # A phone keeps the chat page as it was: the chat over an empty slot, since a chat
        # page carries no list (#2603).
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + chat_path)
        await page.wait_for_function("window.htmx")
        assert await page.locator(".front-columns").count() == 0
        assert await page.locator(".session-sidebar[data-list-empty]").count() == 1
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_work_left_behind_closes_its_stream(tmp_path):
    """#2359: switching Works from a chat page leaves one Work stream open, the shown one's,
    and a chat opened after a Work still has a working diff control.

    ``htmx.remove`` runs no cleanup, and a Work's stream sends only comments while the Work
    is unchanged, so every Work opened and left kept a stream rebuilding its page on the
    server — and every later click waited behind all of them."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()

    def row(work):
        return page.locator(f'.front-columns > .session-sidebar [data-work-id="{work.work_id}"]'
                            " a.fr-body").first

    async def shown(work):
        await page.wait_for_function(
            f"""() => document.querySelector(
              '.front-columns > .work-column .work-main[data-work-id="{work.work_id}"]')"""
        )

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(_SOURCE_LOG)
        await page.goto(base + "/sessions/claude_code:test:worker")
        await shown(WORK)
        for work in (OTHER, WORK, OTHER):
            await row(work).click(no_wait_after=True)
            await shown(work)
        # Each Work has its stream again (#3228), and a Work left behind closes its own.
        await page.wait_for_function(
            f"""() => {{ const open = ({_OPEN_STREAMS})()
                .filter(u => u.startsWith('/events/works/') || u.includes('sig='));
              return open.length === 1
                && decodeURIComponent(open[0]).includes({OTHER.work_id!r}); }}"""
        )

        # Opening the Work dropped the chat's diff control; the next chat's brings a fresh
        # one, and that one opens the diff without a reload.
        await row(WORK).click(no_wait_after=True)
        await shown(WORK)
        await page.locator(".work-column [data-wd-where]").click(no_wait_after=True)
        await page.locator(".front-columns > .session-detail").wait_for()
        await page.locator("[data-session-diff-open]").click()
        await page.wait_for_function("document.body.classList.contains('diff-open')")
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_work_push_swaps_only_the_changed_card(tmp_path):
    from urllib.parse import parse_qs

    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web.work_view import row_sig

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        # The deck's own default: the chat list shut (conftest opens it for older tests).
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.add_init_script(_SOURCE_LOG)
        await page.goto(base + "/")
        # Each Work's row in its own group, not a copy another group repeats: Recently created
        # loads a snapshot of every Work when it scrolls into view (#5064), and Starred, Recently
        # opened and Recently stopped list some again (#4745, #4962), so an id alone can match two.
        mirrors = ("created", "starred", "opened", "stopped")
        live = "".join(f':not([data-front-in="{group}"])' for group in mirrors)
        this = page.locator(f'[data-work-id="{WORK.work_id}"]{live}')
        other = page.locator(f'[data-work-id="{OTHER.work_id}"]{live}')
        await this.wait_for()
        await page.wait_for_function("() => window.__sseOpen === true")
        await other.evaluate("el => { el.__kept = true; }")
        await this.evaluate("el => { el.__before = true; }")
        before = await this.get_attribute("data-work-rev")
        await other.locator(".fr-body").focus()

        _add(app, "codex:test:review", WORK, thinking=True, title="Review the Work UI")
        await app.state.work_overview.refresh()

        # The changed Work's row is replaced by one at its new revision...
        await page.wait_for_function(
            "([id, rev, live]) => {"
            " const el = document.querySelector(`[data-work-id=\"${id}\"]${live}`);"
            " return el && !el.__before && el.dataset.workRev !== rev; }",
            arg=[WORK.work_id, before, live],
        )
        # ...and the unchanged one is the very same element, focus and all.
        assert await other.evaluate("el => el.__kept === true")
        assert await page.evaluate(
            "() => document.activeElement"
            " && document.activeElement.classList.contains('fr-body')"
            " && document.activeElement.closest('[data-work-id]').dataset.workId"
        ) == OTHER.work_id
        # The chat list stays shut and unrendered through it.
        assert await page.locator("#sessions a.session").count() == 0

        # #3228: a row being typed into is held, and swapped once the person is done.
        await this.evaluate(
            "el => { const box = document.createElement('textarea'); box.value = 'half';"
            " el.appendChild(box); box.focus(); el.__held = true; }"
        )
        held_rev = await this.get_attribute("data-work-rev")
        _add(app, "codex:test:review", WORK, title="Review the Work UI")
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            "([id, live]) =>"
            " document.querySelector(`[data-work-id=\"${id}\"]${live}`)._agentdeckOwed",
            arg=[WORK.work_id, live],
        )
        assert await this.evaluate("el => el.__held === true")
        assert await this.get_attribute("data-work-rev") == held_rev
        # Done typing: the next push brings the owed row, though it is only a placeholder.
        await this.evaluate("el => { el.querySelector('textarea').remove(); }")
        # Another Work's change is the next push; each keeps it mid-turn, so it stays listed.
        _add(app, "claude_code:test:cleanup", OTHER, thinking=True, title="Remove old paths")
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            "([id, rev, live]) => {"
            " const el = document.querySelector(`[data-work-id=\"${id}\"]${live}`);"
            " return el && !el.__held && el.dataset.workRev !== rev; }",
            arg=[WORK.work_id, held_rev, live],
        )
        # A row the page lost comes back: its placeholder reopens the stream, which sends it.
        await this.evaluate("el => el.remove()")
        _add(app, "claude_code:test:cleanup", OTHER, thinking=True, title="Remove legacy paths")
        await app.state.work_overview.refresh()
        await this.wait_for()
        assert await page.locator("[data-work-same]").count() == 0
        # The same swap for any keyed list (#3228): `keyed-rows` on `data-key` and `data-rev`.
        kept = await page.evaluate("""() => {
          const list = document.createElement('div');
          list.innerHTML = '<p data-key="a" data-rev="1">a</p><p data-key="b" data-rev="1">b</p>';
          document.body.appendChild(list);
          const [a, b] = list.children;
          htmx.swap(list,
                    '<p data-key="b" data-rev="2">b2</p>'
                    + '<p data-key="a" data-rev="1" data-same></p>',
                    {swapStyle: 'keyed-rows'}, {contextElement: list});
          return [list.children[1] === a, list.children[0] !== b,
                  list.children[0].textContent, list.children.length];
        }""")
        assert kept == [True, True, "b2", 2]
        # The reconnect named the rows the page still showed, and not the one it lost.
        other_rev = await other.get_attribute("data-work-rev")
        last = await page.evaluate("() => window.__sources[window.__sources.length - 1].url")
        sigs = parse_qs(urlsplit(last).query)["sig"][0].split(".")
        assert row_sig(OTHER.work_id, other_rev) in sigs
        assert all(len(sig) == 8 for sig in sigs) and len(sigs) == len(set(sigs))
        # #3511: a Work shown in one part arrives as a placeholder in another, as one that moved
        # part does. The reconnect leaves it unnamed, so it comes whole, and a second loss
        # waits out the gap instead of reopening the stream at once.
        count = await page.evaluate("() => window.__sources.length")
        swap = (
            "id => { const part = document.getElementById('works-waiting');"
            " htmx.swap(part, part.innerHTML"
            " + `<article hidden data-work-same data-work-id=\"${id}\""
            " data-work-rev=\"x\"></article>`,"
            " {swapStyle: 'keyed-works'}, {contextElement: part}); }"
        )
        await page.evaluate(swap, OTHER.work_id)
        await page.wait_for_function("n => window.__sources.length > n", arg=count)
        last = await page.evaluate("() => window.__sources[window.__sources.length - 1].url")
        assert row_sig(OTHER.work_id, other_rev) not in parse_qs(urlsplit(last).query).get(
            "sig", [""]
        )[0]
        await page.evaluate(swap, OTHER.work_id)
        await page.wait_for_timeout(300)
        assert await page.evaluate("() => window.__sources.length") == count + 1
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "work"])
async def test_the_work_ui_fits_a_320px_phone(tmp_path, path):
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    url = work_href(WORK.work_id) if path == "work" else path
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 320, "height": 640},
                                      service_workers="block")
        await page.goto(base + url)
        root = page.locator("main" if path == "/" else "main.work-main")
        await root.wait_for()
        state = page.locator(f'[data-work-id="{WORK.work_id}"] .fr-line').first
        if path == "work":
            # The status box always carries its tone; its Run state went with Runs in #3741.
            state = page.locator("#work-status[data-wd-tone]")
        assert await state.is_visible()
        overflow = await root.evaluate(
            """el => [...el.querySelectorAll('*')].filter(
                node => node.getClientRects().length
                  && node.getBoundingClientRect().right > window.innerWidth + 1
            ).map(node => node.className || node.tagName)"""
        )
        assert overflow == []
        assert await page.evaluate("() => document.documentElement.scrollWidth") <= 320
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_front_page_stream_fills_a_missing_list(tmp_path, monkeypatch, width):
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web import work_view

    app = _browser_app(tmp_path)
    release = asyncio.Event()
    load = work_view.load_work_overview

    async def blocked(*args, **kwargs):
        await release.wait()
        return await load(*args, **kwargs)

    monkeypatch.setattr(work_view, "load_work_overview", blocked)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844}, service_workers="block"
        )
        try:
            response = await page.goto(base + "/")
            assert response.status == 200
            summary = page.locator("#front-summary")
            assert await summary.is_visible() and await summary.inner_text() == "Loading Works…"
            assert "Nothing needs you" not in await page.locator("body").inner_text()
            assert await page.locator("#front-board [data-all-chats]").is_visible()
            await page.locator("[data-find-open]").click()
            field = page.locator("#front-find-input")
            await field.fill("Promote")
            release.set()
            # Recently created has a separate copy of the same Work.
            row = page.locator(f'#works article.fr[data-work-id="{WORK.work_id}"]')
            await row.wait_for(timeout=5000)
            assert await row.count() == 1
            assert "Loading Works" not in await summary.inner_text()
            assert await field.input_value() == "Promote"
            assert await field.evaluate("el => el === document.activeElement")
        finally:
            release.set()
            await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_first_stream_receives_an_empty_list_completed_before_connect(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web import work_view

    app = _app(tmp_path)
    release = asyncio.Event()
    connect = asyncio.Event()

    async def blocked(*args, **kwargs):
        await release.wait()
        return work_view.WorkOverview()

    async def hold_stream(route):
        await connect.wait()
        await route.continue_()

    monkeypatch.setattr(work_view, "load_work_overview", blocked)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(service_workers="block")
        await page.route("**/events?view=works*", hold_stream)
        try:
            await page.goto(base + "/")
            loading = page.get_by_text("Loading Works…")
            assert await loading.is_visible()
            release.set()
            await app.state.work_overview._soon
            assert await loading.is_visible()
            connect.set()
            await loading.wait_for(state="detached", timeout=5000)
            await page.get_by_text("Nothing finished in the last 24 hours").wait_for(timeout=5000)
        finally:
            release.set()
            connect.set()
            await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_front_page_row_grows_to_fit_its_title_and_detail_line(tmp_path):
    """#2526 gave the title the row's whole width; #3386 lets the row grow until all its text
    fits: the whole title shows, the detail line wraps rather than ending in "...", and the age
    and repo# still end the detail line on the right. A short row stays as tall as before."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        row = page.locator(f'article.fr[data-work-id="{WORK.work_id}"]').first
        await row.wait_for()
        assert await row.locator(".fr-side").count() == 0
        assert await row.locator(".fr-line > .fr-when > .fr-age").is_visible()
        assert await row.locator(".fr-line > .fr-when > .fr-ref").is_visible()
        one_line = await row.evaluate("el => el.offsetHeight")
        layout = await row.evaluate(
            """el => {
                const title = el.querySelector('.fr-title');
                const line = el.querySelector('.fr-line');
                const reason = el.querySelector('.fr-reason');
                const when = el.querySelector('.fr-when');
                const titleRight = (() => {
                  title.textContent = 'Front-page Work titles cut off on a phone: give the title'
                    + ' the whole row and two lines';
                  return title.getBoundingClientRect().right;
                })();
                title.textContent = title.textContent.repeat(3);
                reason.textContent = 'The reviewer asked for changes: '.padEnd(200, ' word');
                const titleHeight = parseFloat(getComputedStyle(title).lineHeight);
                const lineHeight = parseFloat(getComputedStyle(line).lineHeight);
                const box = el.getBoundingClientRect();
                const at = when.getBoundingClientRect();
                return {
                  titleClipped: title.scrollHeight > title.clientHeight + 1,
                  titleLines: Math.round(title.clientHeight / titleHeight),
                  lineClipped: line.scrollHeight > line.clientHeight + 1
                    || line.scrollWidth > line.clientWidth + 1,
                  detailLines: Math.round(line.clientHeight / lineHeight),
                  titleRight,
                  whenInside: at.right <= box.right + 1 && at.bottom <= box.bottom + 1,
                  whenRight: box.right - at.right,
                  rowRight: box.right,
                };
            }"""
        )
        assert layout["titleClipped"] is False, layout
        assert layout["titleLines"] > 2, layout
        assert layout["lineClipped"] is False, layout
        assert layout["detailLines"] > 1, layout
        assert layout["rowRight"] - layout["titleRight"] < 8, layout
        assert layout["whenInside"] and layout["whenRight"] < 8, layout
        assert await row.locator(".fr-line > .fr-when > .fr-age").is_visible()
        assert await row.evaluate("el => el.offsetHeight") > one_line
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_house_reaches_the_front_page_from_a_chat_opened_over_a_work(tmp_path):
    """A chat opened from a Work page layers over that Work. The house goes to the front page,
    skipping the Work: it used to be swallowed as "reveal the list", which was already
    showing, so the tap did nothing (#2266)."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    work_path = work_href(WORK.work_id)
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for width, height in ((390, 844), (1280, 900)):
            page = await browser.new_page(viewport={"width": width, "height": height},
                                          service_workers="block")
            await page.goto(base + work_path + "#page")  # the Work by itself (#6187)
            await page.wait_for_function("window.htmx")
            # Opened in place over the Work, so there is no page load to wait for. Beside the
            # Work a desktop shows the chat already, and the You line links it.
            link = "[data-wd-open-chat]" if width < 1000 else "[data-wd-where]"
            await page.locator(link).click(no_wait_after=True)
            await page.wait_for_function(
                "document.body.classList.contains('session-page')"
                " && !!document.querySelector('.session-layout > .session-detail')"
            )
            if width < 1000:
                await page.wait_for_function(
                    "document.body.classList.contains('mobile-session-stack-ready')"
                )
            await page.locator("a.brand").click()
            await page.wait_for_function(
                "location.pathname === '/' && !!document.body"
                " && !document.body.classList.contains('session-page')"
            )
            await page.locator("#front-needs").wait_for(state="attached")
            if width < 1000 and screenshot_dir:
                await page.screenshot(
                    path=str(Path(screenshot_dir) / "issue-2266-front-after-house.png")
                )
            await page.close()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_pull_requests_text_stays_as_the_reader_left_it(tmp_path):
    """#4137: a waiting pull request's description starts open, a live update does not spring
    it open again once shut, and it folds by itself when the pull request merges."""
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_unstarted import _backlog, _issue, _pull

    app = _browser_app(tmp_path)
    backlog = _backlog(_issue(WORK.number, labels=["agent"]),
                       pulls=[_pull(90, f"agent/issue-{WORK.number}")])
    app.state.issues.read_board = lambda: backlog.board
    app.state.issues.cached = lambda: backlog
    row = {"state": "OPEN", "title": "First words", "body": "**What it does**", "isDraft": False,
           "headRefOid": "a" * 40, "baseRefName": "master"}
    app.state.issues.cached_pulls = lambda wanted: {ref: dict(row) for ref in wanted}
    await app.state.work_overview.refresh()
    fold = ".wd-output-about"

    async def moved(**change):
        row.update(change)
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            f"document.querySelector('{fold} > summary').textContent === {row['title']!r}"
        )

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 800},
                                      service_workers="block")
        await page.goto(base + work_href(WORK.work_id) + "#work")
        assert await page.locator(fold).evaluate("el => el.open")
        assert await page.locator(f"{fold} strong").text_content() == "What it does"

        await page.locator(f"{fold} > summary").click()
        await moved(title="Second words")
        assert not await page.locator(fold).evaluate("el => el.open")

        await page.locator(f"{fold} > summary").click()
        await moved(title="Third words")
        assert await page.locator(fold).evaluate("el => el.open")

        # Shut by the reader, it comes back shut on the next load too.
        await page.locator(f"{fold} > summary").click()
        await page.reload()
        assert not await page.locator(fold).evaluate("el => el.open")
        await page.locator(f"{fold} > summary").click()

        await moved(title="Merged words", state="MERGED")
        assert not await page.locator(fold).evaluate("el => el.open")
        await browser.close()


def test_work_page_disclosures_are_keyed_by_work(tmp_path):
    from test_work_unstarted import _backlog, _issue, _pull

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK)
    backlog = _backlog(_issue(WORK.number, labels=["agent"]),
                       pulls=[_pull(90, f"agent/issue-{WORK.number}")])
    app.state.issues.read_board = lambda: backlog.board
    app.state.issues.cached = lambda: backlog
    row = {"state": "OPEN", "title": "A change", "body": "What it does", "isDraft": False,
           "headRefOid": "a" * 40, "baseRefName": "master"}
    app.state.issues.cached_pulls = lambda wanted: {ref: dict(row) for ref in wanted}
    html = _client(app).get(work_href(WORK.work_id)).text
    keys = re.findall(r'data-keep-open="([^"]+)"', html)
    assert keys
    # No disclosure on the page shares a key another Work's page could also use.
    assert all(WORK.work_id in key for key in keys)


_SOURCE_LOG = """
(() => {
  const Native = window.EventSource;
  window.__sources = [];
  window.EventSource = function (url, init) {
    const source = new Native(url, init);
    window.__sources.push(source);
    return source;
  };
  window.EventSource.prototype = Native.prototype;
  Object.assign(window.EventSource, {CONNECTING: 0, OPEN: 1, CLOSED: 2});
  // A message a stream delivers is one event object; seeing it twice means a live part was
  // bound to that stream twice and swapped the same push twice.
  window.__handled = new Map();
  window.__doubled = [];
  document.addEventListener('htmx:sseBeforeMessage', e => {
    const seen = (window.__handled.get(e.detail) || 0) + 1;
    window.__handled.set(e.detail, seen);
    if (seen > 1) window.__doubled.push(e.detail.type);
  }, true);
})();
"""

# Each open stream's path and query, less the rows a Works stream names on connecting (#3228).
_OPEN_STREAMS = """() => window.__sources.filter(s => s.readyState !== 2)
  .map(s => { const url = new URL(s.url), sig = url.searchParams.has('sig');
              url.searchParams.delete('sig');
              if (sig && url.pathname.startsWith('/events/sessions/'))
                url.searchParams.set('sig', '');
              return url.pathname + url.search; })"""
# A chat beside its own Work brings the Work's changes too, so the Work opens none (#6187).
_SHARED_STREAM = """open => !open.some(u => u.startsWith('/events/works/'))
  && open.filter(u => /^\\/events\\/sessions\\/.*&sig=/.test(u)).length === 1"""


def _open_rows():
    """The open Work's marked rows on the front page beside it, as {group: count}. Since
    Recently opened (#4962) a Work just opened also shows there, marked too, the way a starred
    Work's copy is; the copy can arrive after the open, so callers check its own group."""
    return """() => {
      const marked = {}, all = {};
      document.querySelectorAll('.front-columns > .session-sidebar .fr[data-work-id]')
        .forEach(row => {
          const key = row.dataset.workId + ' ' + (row.dataset.frontIn || '');
          all[key] = (all[key] || 0) + 1;
          if (row.classList.contains('is-open')) marked[key] = (marked[key] || 0) + 1;
        });
      return {marked, all};
    }"""


async def _assert_one_open_row(page, work_id):
    """The open Work's row is marked in its own group, once, and its Recently opened copy, if
    any, too; no other Work's row is marked (#4986). Starred, Recently opened and Recently
    created (#5064) list copies of rows from other groups, so they do not count as its own."""
    rows = await page.evaluate(_open_rows())
    marked = rows["marked"]
    copies = (" opened", " starred", " created")
    own = {k: n for k, n in marked.items() if k.startswith(work_id + " ")
           and not k.endswith(copies)}
    assert sum(own.values()) == 1, rows
    assert all(k.startswith(work_id + " ") for k in marked), rows
    copy = work_id + " opened"
    assert marked.get(copy, 0) == rows["all"].get(copy, 0), rows


def _column_boxes():
    return """() => Object.fromEntries(
      [['front', '.front-columns > .session-sidebar'], ['work', '.front-columns > .work-column'],
       ['chat', '.front-columns > .session-detail'], ['diff', '.front-columns > .session-diff']]
      .map(([name, sel]) => {
        const el = document.querySelector(sel);
        const box = el && el.getBoundingClientRect();
        return [name, box && box.width > 0 && getComputedStyle(el).visibility !== 'hidden'
          ? {left: box.left, right: box.right, width: box.width} : null];
      }))"""


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_desktop_shows_the_front_page_a_work_and_a_chat_side_by_side(tmp_path):
    """#2290: on a desktop, opening a Work from the front page puts it beside the front page,
    and its chat beside both (#2345) — no page load, each column on its own live stream, Back
    stepping chat → Work → front page, and the diff as a fourth column."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", cwd=tmp_path,
         thinking=True)
    await app.state.work_overview.refresh()
    work_path = work_href(WORK.work_id)
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async def shot(page, name):
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / f"issue-2290-{name}.png"))

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(_SOURCE_LOG)
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        # The front page alone is columns (#5131): Working now is one, and none folds.
        assert await page.locator("main > .front-cols > .front-lane #works").count() == 1
        assert await page.locator(".front-cols .fr-chev:visible").count() == 0
        # Recently finished keeps its column, and Show older with it, with no row (#4289), and
        # the switch shows in either layout, counts or none.
        assert await page.locator('[data-front-lane="finished"]').is_visible()
        await page.evaluate("document.getElementById('front-summary').textContent = ''")
        # Where storage refuses a write, the switch still switches.
        await page.evaluate(
            "() => { Storage.prototype.setItem = () => {"
            " throw new DOMException('no', 'SecurityError'); }; }"
        )
        await page.click('[data-front-layout-pick="list"]')
        assert await page.locator(".front-cols").count() == 0
        assert await page.locator('[data-front-layout-pick="columns"]').is_visible()
        await page.click('[data-front-layout-pick="columns"]')
        await page.locator("main > .front-cols").wait_for(state="attached")
        # Gone if anything below loads a page instead of opening a column.
        await page.evaluate("() => { window.__samePage = true; }")
        row = page.locator(f'#front-needs [data-work-id="{WORK.work_id}"] a.fr-body, '
                           f'.front-rows [data-work-id="{WORK.work_id}"] a.fr-body').first
        await row.click(no_wait_after=True)
        await page.wait_for_function(
            f"""() => document.querySelector(
              '.front-columns > .work-column .work-main[data-work-id="{WORK.work_id}"]')"""
        )
        assert await page.evaluate("location.pathname") == work_path
        assert await page.evaluate("window.__samePage") is True
        # The front page stays, live, with the open Work's row marked, as the list (#5131).
        assert await page.locator(".front-columns > .session-sidebar #front-needs").count() == 1
        assert await page.locator(".front-cols").count() == 0
        await _assert_one_open_row(page, WORK.work_id)
        boxes = await page.evaluate(_column_boxes())
        assert boxes["front"] and boxes["work"] and boxes["front"]["right"] <= boxes["work"]["left"]
        # The Work's own chat opens beside it (#2345), at the Work's address and title. No chat
        # takes a message here, so it is the one working.
        await page.wait_for_function(
            """() => document.querySelector(
              '.front-columns > .session-detail[data-session-key="claude_code:test:worker"]')"""
        )
        assert await page.evaluate("location.pathname") == work_path
        assert (await page.title()).startswith("eerovil/agentdeck#2147 · ")
        assert await page.evaluate("window.__samePage") is True
        boxes = await page.evaluate(_column_boxes())
        assert boxes["work"]["right"] <= boxes["chat"]["left"]
        # The list grows with the window between two limits (#6202), and nothing overflows.
        for width, front in ((1000, 320), (1440, 388.8), (1920, 400)):
            await page.set_viewport_size({"width": width, "height": 900})
            boxes = await page.evaluate(_column_boxes())
            assert boxes["front"]["width"] == pytest.approx(front, abs=1)
            assert boxes["chat"]["right"] <= width
            await shot(page, f"list-{width}")
        await page.set_viewport_size({"width": 1440, "height": 900})
        await page.wait_for_function(
            f"""() => {{ const open = ({_OPEN_STREAMS})();
              return open.filter(u => u === '/events?view=works').length === 1
                && ({_SHARED_STREAM})(open); }}"""
        )
        await shot(page, "front-work-and-its-chat")

        # A chat of that Work opened by hand takes the third column; the other two stay put.
        await page.locator(".work-column [data-wd-where]").click(no_wait_after=True)
        # The auto-opened chat is already showing, so wait for the hand-opened one's address.
        await page.wait_for_function(
            "() => document.querySelector('.front-columns > .session-detail')"
            " && /^\\/(chats|sessions)\\//.test(location.pathname)"
        )
        assert await page.evaluate("window.__samePage") is True
        boxes = await page.evaluate(_column_boxes())
        assert boxes["front"]["right"] <= boxes["work"]["left"]
        assert boxes["work"]["right"] <= boxes["chat"]["left"]
        assert boxes["chat"]["right"] <= 1440
        # The front page keeps its own stream; the body's carries the chat and its Work.
        await page.wait_for_function(
            f"""() => {{ const open = ({_OPEN_STREAMS})();
              return open.filter(u => u === '/events?view=works').length === 1
                && ({_SHARED_STREAM})(open); }}"""
        )
        await shot(page, "front-work-chat")

        # The diff is a fourth column, and the chat stays readable beside it.
        await page.locator("[data-session-diff-open]").click()
        await page.wait_for_function("document.body.classList.contains('diff-open')")
        boxes = await page.evaluate(_column_boxes())
        assert boxes["chat"] and boxes["diff"]
        assert boxes["work"]["right"] <= boxes["chat"]["left"]
        assert boxes["chat"]["right"] <= boxes["diff"]["left"]
        assert boxes["diff"]["right"] <= 1440
        await shot(page, "with-diff")

        # Back shuts the diff, then goes to the front page alone: the Work and its chat are
        # one page, with no step between them (#6231).
        await page.go_back()
        await page.wait_for_function("!document.body.classList.contains('diff-open')")
        await page.go_back()
        await page.wait_for_function(
            "() => location.pathname === '/' && !document.querySelector('.session-layout')"
            " && !document.body.classList.contains('session-page')"
        )
        await page.locator("main #front-needs").wait_for(state="attached")
        assert await page.evaluate("window.__samePage") is True

        # A chat no Work owns opens in the chat column and leaves the Work column empty.
        # "Other activity" is open by default since #2283.
        await page.locator(
            '#work-other a[data-session-key="claude_code:test:manual"]'
        ).click(no_wait_after=True)
        await page.wait_for_function(
            "() => document.querySelector('.front-columns > .session-detail')"
        )
        assert await page.locator(".front-columns > .work-column .work-column-empty").count() == 1
        boxes = await page.evaluate(_column_boxes())
        assert boxes["front"]["right"] <= boxes["work"]["left"]
        assert boxes["work"]["right"] <= boxes["chat"]["left"]
        # The house returns to the front page alone.
        await page.locator("a.brand").click()
        await page.wait_for_function(
            "() => location.pathname === '/' && !document.querySelector('.session-layout')"
        )
        assert await page.evaluate("window.__samePage") is True
        # One binding per live part on every stream, all along.
        assert await page.evaluate("window.__doubled") == []
        await page.close()

        # A Work page loaded on its own gets the front page and its chat beside it, and Back
        # under it.
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(_SOURCE_LOG)
        await page.goto(base + work_path)
        await page.wait_for_function(
            "() => document.querySelector('.front-columns > .session-sidebar #front-needs')"
            " && document.querySelector('.front-columns > .work-column .work-main')"
            " && document.querySelector('.front-columns > .session-detail')"
        )
        assert await page.evaluate("location.pathname") == work_path
        await page.wait_for_function(
            f"""() => {{ const open = ({_OPEN_STREAMS})();
              return open.filter(u => u === '/events?view=works').length === 1
                && ({_SHARED_STREAM})(open); }}"""
        )
        await page.go_back()
        await page.wait_for_function(
            "() => location.pathname === '/' && !document.querySelector('.session-layout')"
        )
        await page.locator("main #front-needs").wait_for(state="attached")
        assert await page.evaluate("window.__doubled") == []
        # A phone builds no columns: its row opens the Work's chat over the front page
        # (#2512, ``test_a_phone_opens_a_works_chat_straight_from_the_front_page``).
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_stream_restart_leaves_an_unchanged_other_activity_list_in_place(tmp_path):
    """#2739: every stream the front page opens pushes Other activity at once, and Back to the
    front page opens one. Replacing an unchanged list under a press loses the click, so a push
    that matches what is shown leaves the very same link in place; a real change still swaps."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    link = '#work-other a[data-session-key="claude_code:test:manual"]'

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(
            """document.addEventListener('htmx:sseBeforeMessage', e => {
                 if (e.target.id === 'work-other') window.__otherPushes += 1; }, true);
               window.__otherPushes = 0;"""
        )
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        await page.evaluate(f"() => {{ window.__link = document.querySelector('{link}'); }}")
        # The stream's first push, then a restart's, each the list the page already shows.
        await page.wait_for_function("window.__otherPushes >= 1")
        await page.evaluate("() => htmx.reconnectSSE(document.body, true)")
        await page.wait_for_function("window.__otherPushes >= 2")
        assert await page.evaluate("window.__link.isConnected") is True
        # A fold the reader made is theirs, and does not make a push look new.
        await page.locator("#work-other-fold > summary").click()
        await page.evaluate("() => htmx.reconnectSSE(document.body, true)")
        await page.wait_for_function("window.__otherPushes >= 3")
        assert await page.evaluate("window.__link.isConnected") is True
        assert await page.evaluate(
            "document.getElementById('work-other-fold').open") is False
        await page.locator("#work-other-fold > summary").click()
        # A chat's new title is a change: the list is swapped and shows it.
        _add(app, "claude_code:test:manual", thinking=True, title="Renamed by hand")
        await app.state.work_overview.refresh()
        await page.locator(link, has_text="Renamed by hand").wait_for()
        assert await page.evaluate("window.__link.isConnected") is False
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_clicking_a_work_row_again_while_it_loads_still_opens_it(tmp_path):
    """#2422: pressing a Work's row again before the Work arrives used to start a new request
    and throw the first answer away, so a reader clicking faster than the Work loaded never
    got it open. A repeat press joins the load already under way, on a desktop's column and
    on a phone's page load alike, and the first press is answered at once: a desktop's Work
    column says it is opening, and a phone's row spins."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    # Still mid-turn, as `_browser_app` made it: a Work with nothing current is quiet, and the
    # front page lists no row for it to click (#3985).
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", cwd=tmp_path,
         thinking=True)
    await app.state.work_overview.refresh()
    work_path = work_href(WORK.work_id)
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for viewport in ({"width": 1440, "height": 900}, {"width": 390, "height": 844}):
            page = await browser.new_page(viewport=viewport, service_workers="block")
            await page.goto(base + "/")
            await page.wait_for_function("window.htmx")
            requests = []
            release = asyncio.Event()

            def held(requests, release):
                async def slow_work(route):
                    requests.append(route.request.url)
                    await release.wait()
                    await route.continue_()
                return slow_work

            # A computer gets the Work with its chat's page (#6187), a phone here the Work's own.
            chat_path = app.state.app_state.sessions["claude_code:test:worker"].detail_path
            asked = chat_path if viewport["width"] > 1000 else work_path
            await page.route(f"**{asked}", held(requests, release))
            # Let go of a held request whatever happens, or the page never closes.
            page.on("close", lambda _page, release=release: release.set())
            # Clicked from inside the page, and not awaited there: Playwright's own click and
            # evaluate both wait out the page load the first press starts on a phone, which
            # is the wait a reader does not do. The page reports what the row showed.
            seen = asyncio.Queue()
            await page.expose_function(f"reportRow{viewport['width']}", seen.put_nowait)
            await page.evaluate(
                """([id, report]) => { setTimeout(async () => {
                  const row = document.querySelector(`[data-work-id="${id}"] a.fr-body`);
                  // A phone opens a row's chat rather than its Work (#2512); a row with no
                  // chat yet still loads the Work page, which is the load this repeats.
                  if (innerWidth < 1000) delete row.dataset.chatHref;
                  for (let i = 0; i < 4; i++) {
                    row.click();
                    await new Promise(r => setTimeout(r, 50));
                  }
                  window[report](row.closest('.fr').classList.contains('fr-opening'));
                }, 0); }""",
                [WORK.work_id, f"reportRow{viewport['width']}"],
            )
            opening = await asyncio.wait_for(seen.get(), 10)
            if viewport["width"] > 1000:
                # The press is answered before the Work arrives.
                loading = page.locator(
                    ".front-columns > .work-column[data-work-loading] [role=status]"
                )
                title = await page.locator(
                    f'[data-work-id="{WORK.work_id}"] .fr-title').first.inner_text()
                assert await loading.inner_text() == f"Opening {title.strip()}…"
                assert await page.evaluate("location.pathname") == work_path
                await _assert_one_open_row(page, WORK.work_id)
                if screenshot_dir:
                    await page.screenshot(path=str(Path(screenshot_dir) / "issue-2422-loading.png"))
            else:
                assert opening is True
            assert len(requests) == 1, (viewport, requests)
            release.set()
            if viewport["width"] > 1000:
                await page.wait_for_function(f"location.pathname === {work_path!r}")
            await page.locator(f'.work-main[data-work-id="{WORK.work_id}"]').wait_for()
            assert len(requests) == 1, (viewport, requests)
            await page.close()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_pressed_work_loads_its_chat_at_the_same_time(tmp_path):
    """#5785: the row names the chat the Work opens, so both are asked for at the press. The
    chat's early answer is used once; one that failed is asked for again the usual way, and
    another row pressed first wins with its own chat."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    # Shared by both Works, so its address names the Work it opens from (#2567).
    worker = _add(app, "claude_code:test:worker", WORK, OTHER, title="Promote Work to the UI",
                  cwd=tmp_path, thinking=True)
    other = _add(app, "claude_code:test:other", OTHER, title="Cleanup chat", cwd=tmp_path,
                 thinking=True)
    await app.state.work_overview.refresh()
    sessions = app.state.app_state.sessions
    overview = app.state.work_overview.overview
    chats = {work: _card_of(overview, work).chat_href for work in (WORK, OTHER)}
    assert chats[WORK] == (
        f"{sessions[worker].detail_path}?work={quote(WORK.work_id, safe=':')}"
    )
    assert _card_of(overview, OTHER).chat_key in {worker, other, "claude_code:test:cleanup"}

    cut: list[str] = []

    async def cut_off(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        cut.append("asked")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                     b"Content-Length: 9999\r\n\r\n<main>")
        await writer.drain()
        writer.close()

    cut_server = await asyncio.start_server(cut_off, "127.0.0.1", 0)
    cut_url = f"http://127.0.0.1:{cut_server.sockets[0].getsockname()[1]}/"
    async with cut_server, _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for case in ("early", "failed", "cut off", "another"):
            page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                          service_workers="block")
            await page.goto(base + "/")
            await page.wait_for_function("window.htmx")
            asked: list[str] = []
            chat_asked, release = asyncio.Event(), asyncio.Event()

            async def chat(route, *, asked=asked, chat_asked=chat_asked, case=case):
                asked.append(route.request.url.removeprefix(base))
                chat_asked.set()
                if case == "failed" and len(asked) == 1:
                    await route.abort()
                elif case == "cut off" and len(asked) == 1:
                    # Its headers arrive and its body never does in full.
                    await route.continue_(url=cut_url)
                else:
                    await route.continue_()

            async def slow_work(route, *, release=release):
                await release.wait()
                await route.continue_()

            for path in {href.split("?")[0] for href in chats.values()}:
                await page.route(re.compile(re.escape(base + path) + r"(\?.*)?$"), chat)
            await page.route(f"**{work_href(WORK.work_id)}", slow_work)
            page.on("close", lambda _page, release=release: release.set())

            def row(work, page=page):
                return page.locator(f'.front-rows [data-work-id="{work.work_id}"] a.fr-body').first

            await row(WORK).click(no_wait_after=True)
            # Asked for while the Work itself is still on its way.
            await asyncio.wait_for(chat_asked.wait(), 10)
            assert asked == [chats[WORK]], case
            opened = WORK
            if case == "another":
                opened = OTHER
                await row(OTHER).click(no_wait_after=True)
            release.set()
            await page.locator(f'.work-main[data-work-id="{opened.work_id}"]').wait_for()
            key = _card_of(overview, opened).chat_key
            await page.locator(f'.session-detail[data-session-key="{key}"]').wait_for()
            count = {"early": 1, "failed": 2, "cut off": 2, "another": 2}[case]
            assert len(asked) == count, (case, asked)
            assert bool(cut) == (case in {"cut off", "another"}), case
            if case == "early":
                # Pressed again beside its open chat: that chat stays, and the answer asked
                # for at the press is not kept for a later open, when it would be old.
                await page.evaluate("document.querySelector('.work-column').dataset.workPath = ''")
                await row(WORK).click()
                await page.wait_for_function(
                    "path => document.querySelector('.work-column').dataset.workPath === path"
                    " && !document.querySelector('.work-column[data-work-loading]')",
                    arg=work_href(WORK.work_id),
                )
                asked.clear()
                # As if another chat stood there: the one shown is not loaded again (#6231).
                await page.evaluate("""path => {
                    document.querySelector('.session-detail').dataset.sessionKey = 'another';
                    AgentDeckSessionNavigation.open(path); }""", chats[WORK])
                await page.wait_for_function("path => location.pathname === path",
                                             arg=chats[WORK].split("?")[0])
                assert asked == [chats[WORK]]
            await page.close()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_work_opened_from_an_old_pass_moves_to_its_chat_of_now(tmp_path, monkeypatch):
    """#5785: the page drawn from the last pass names that pass's chat. The fresh build says
    which chat it is now, and the desktop opens that one, unless the reader has used the
    first or opened another."""
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web import routes_works

    app = _browser_app(tmp_path)
    worker = _add(app, "claude_code:test:worker", WORK, title="Worker", cwd=tmp_path)
    asking = _add(app, "claude_code:test:asking", WORK, title="Asking", cwd=tmp_path)
    cleanup = _add(app, "claude_code:test:cleanup", OTHER, title="Cleanup", cwd=tmp_path)
    paths = {key: app.state.app_state.sessions[key].detail_path
             for key in (worker, asking, cleanup)}
    held_chat: list = [None]
    fresh_chat: list = [None]
    fresh = asyncio.Event()

    def named(detail, key):
        # Only the choice of chat: what the rest of the page shows does not matter here.
        class _Detail(type(detail)):
            open_chat = (key, paths[key]) if key else None

        return _Detail(**{f.name: getattr(detail, f.name) for f in fields(detail)})

    whole = routes_works.load_work_detail

    async def held(app, ref, *, times=None):
        return named(await whole(app, ref, wait_for_issue=False), held_chat[0])

    async def built(app, ref, **kw):
        await fresh.wait()
        return named(await whole(app, ref, **kw), fresh_chat[0])

    monkeypatch.setattr(routes_works, "load_held_detail", held)
    monkeypatch.setattr(routes_works, "load_work_detail", built)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for case, first, ends in (
            ("untouched", worker, asking),
            ("no chat", None, asking),
            ("reloaded", worker, asking),
            ("typed in", worker, worker),
            ("another opened", worker, cleanup),
            ("pressed again", worker, asking),
            ("used, then pressed again", worker, worker),
            ("none now", worker, None),
            ("none now, still loading", worker, None),
            ("none now, typed in", worker, worker),
        ):
            held_chat[0] = first
            fresh_chat[0] = None if case.startswith("none now") else asking
            fresh.clear()
            routes_works.work_page_builds(app)._builds.clear()
            page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                          service_workers="block")
            url = work_href(WORK.work_id)
            late, asked = asyncio.Event(), asyncio.Event()
            if case == "none now, still loading":

                async def slow_chat(route, *, late=late, asked=asked):
                    asked.set()
                    await late.wait()
                    with contextlib.suppress(Exception):  # stopped by the page meanwhile
                        await route.continue_()

                await page.route(f"**{paths[worker]}*", slow_chat)
            await page.goto(base + (url if case == "reloaded" else "/"))
            await page.wait_for_function("window.htmx")
            if case == "none now, still loading":
                # The two chats are equally old, so the row may name either. The one held back
                # above would hold the Work back too, which is not this case.
                await page.locator(f'.front-rows [data-work-id="{WORK.work_id}"] a.fr-body'
                                   ).first.evaluate("a => a.removeAttribute('data-chat-href')")
            if case != "reloaded":
                await page.locator(
                    f'.front-rows [data-work-id="{WORK.work_id}"] a.fr-body'
                ).first.click(no_wait_after=True)
            await page.locator(".front-columns .work-column .work-main").wait_for()
            shown = page.locator(".session-layout > .session-detail")
            if case == "none now, still loading":
                await asyncio.wait_for(asked.wait(), 10)
            elif first:
                await page.locator(
                    f'.session-layout > .session-detail[data-session-key="{first}"]').wait_for()
            if case in {"typed in", "none now, typed in", "used, then pressed again"}:
                await shown.click(position={"x": 200, "y": 200})
            if case == "another opened":
                await page.evaluate("path => AgentDeckSessionNavigation.open(path)", paths[cleanup])
            if case.endswith("pressed again"):
                # The same row: its Work and its chat both stay where they are.
                await page.locator(
                    f'.front-rows [data-work-id="{WORK.work_id}"] a.fr-body'
                ).first.click()
            fresh.set()
            await page.locator(".work-main[data-chat-settled]").wait_for(state="attached")
            late.set()
            if ends:
                await page.locator(
                    f'.session-layout > .session-detail[data-session-key="{ends}"]').wait_for()
            await page.wait_for_timeout(300)
            assert await shown.evaluate_all("els => els.map(e => e.dataset.sessionKey)") == (
                [ends] if ends else []
            ), case
            if not ends:
                assert await page.evaluate(
                    "document.body.getAttribute('sse-connect')") == "/events?view=works", case
            # The Work keeps the address unless the reader opened a chat.
            path = await page.evaluate("decodeURIComponent(location.pathname)")
            assert path == (paths[cleanup] if case == "another opened" else unquote(url)), case
            await page.close()
        await browser.close()


_SET_VISIBILITY = """state => {
  Object.defineProperty(document, 'hidden', {get: () => state === 'hidden', configurable: true});
  Object.defineProperty(document, 'visibilityState', {get: () => state, configurable: true});
  document.dispatchEvent(new Event('visibilitychange'));
}"""


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_desktop_columns_stay_live_after_the_tab_was_hidden(tmp_path):
    """#2406: hiding the tab closes every stream, the front page's and the Work's columns
    included; showing it again has to reopen both, not only the body's (the chat's and Work's), or
    the front page's cards never move again until a reload."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    # A working chat, so opening the Work opens it beside the Work (#2345): three columns.
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", cwd=tmp_path,
         thinking=True)
    await app.state.work_overview.refresh()
    both_open = f"""() => {{ const open = ({_OPEN_STREAMS})();
      return open.length === 2 && open.filter(u => u === '/events?view=works').length === 1
        && ({_SHARED_STREAM})(open); }}"""
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(_SOURCE_LOG)
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        await page.locator(f'.front-rows [data-work-id="{WORK.work_id}"] a.fr-body').first.click(
            no_wait_after=True
        )
        await page.wait_for_function(both_open)

        await page.evaluate(_SET_VISIBILITY, "hidden")
        await page.wait_for_function(f"() => ({_OPEN_STREAMS})().length === 0")
        await page.evaluate(_SET_VISIBILITY, "visible")
        await page.wait_for_function(both_open)

        # And the front page column really follows its reopened stream: a Work change moves it.
        row = page.locator(f'.front-columns > .session-sidebar [data-work-id="{OTHER.work_id}"]')
        await row.first.evaluate("el => { el.__before = true; }")
        before = await row.first.get_attribute("data-work-rev")
        _add(app, "codex:test:other-review", OTHER, thinking=True, title="Review the cleanup")
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            "([id, rev]) => { const el = document.querySelector("
            "`.front-columns > .session-sidebar [data-work-id=\"${id}\"]`);"
            " return el && !el.__before && el.dataset.workRev !== rev; }",
            arg=[OTHER.work_id, before],
        )
        # One binding per live part on every stream, reopened or not.
        assert await page.evaluate("window.__doubled") == []
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_nothing_opens_a_stream_while_the_page_is_hidden(tmp_path):
    """#6344: hiding the page closed its streams once, and whatever ended just afterwards — the
    list's own reconnect timer, a Work still loading — opened one that nothing closed. Each
    order of events is forced here; shown again, every part has its one stream."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", cwd=tmp_path,
         thinking=True)
    await app.state.work_overview.refresh()
    both_open = f"""() => {{ const open = ({_OPEN_STREAMS})();
      return open.length === 2 && open.filter(u => u === '/events?view=works').length === 1
        && ({_SHARED_STREAM})(open); }}"""
    opened = f"() => ({_OPEN_STREAMS})()"
    voice = """mode => {
      document.documentElement.classList.toggle('voice-on', mode !== 'off');
      document.dispatchEvent(new CustomEvent('agentdeck:voice-state', {detail: {mode}}));
    }"""
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await page.add_init_script(_SOURCE_LOG)
        # Loaded in the background: no stream until it is shown.
        await page.add_init_script(f"({_SET_VISIBILITY})('hidden')")
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx && document.readyState === 'complete'")
        assert await page.evaluate("window.__sources.length") == 0
        await page.evaluate(_SET_VISIBILITY, "visible")
        await page.wait_for_function(f"() => ({_OPEN_STREAMS})().length === 1")

        # Hidden with the Work and its chat on their way: they arrive to a hidden page.
        held = asyncio.Event()

        async def hold(route):
            await held.wait()
            await route.continue_()

        await page.route(re.compile(r"/(works|chats|sessions)/"), hold)
        await page.locator(f'.front-rows [data-work-id="{WORK.work_id}"] a.fr-body').first.click(
            no_wait_after=True
        )
        await page.locator(".work-column[data-work-loading]").wait_for()
        await page.evaluate(_SET_VISIBILITY, "hidden")
        held.set()
        await page.locator(".front-columns > .session-detail").wait_for()
        assert await page.evaluate(opened) == []
        await page.evaluate(_SET_VISIBILITY, "visible")
        await page.wait_for_function(both_open)

        # The list lost a row, so it asks for its stream again a moment later: hidden by then.
        await page.evaluate("""visibility => {
          const list = document.getElementById('works-starred');
          const column = list.closest('[sse-connect]');
          column._agentdeckReconnectAt = 0;
          const row = '<article data-work-id="gone" data-work-rev="1" data-work-same></article>';
          htmx.swap(list, row,
                    {swapStyle: 'keyed-works', swapDelay: 0, settleDelay: 0},
                    {contextElement: list});
          window.__queued = column._agentdeckReconnectQueued;
          eval('(' + visibility + ')')('hidden');
        }""", _SET_VISIBILITY)
        assert await page.evaluate("window.__queued") is True
        await page.wait_for_function(
            "document.getElementById('works-starred').closest('[sse-connect]')"
            "._agentdeckReconnectQueued === false")
        assert await page.evaluate(opened) == []
        await page.evaluate(_SET_VISIBILITY, "visible")
        await page.wait_for_function(both_open)

        # A failed stream waits 0.5 s to try again; hidden and shown meanwhile, it is not doubled.
        await page.evaluate("""() => {
          const source = window.__sources.filter(s => s.readyState !== 2)[0];
          source.close();
          source.onerror(new Event('error'));
        }""")
        await page.evaluate(_SET_VISIBILITY, "hidden")
        await page.evaluate(_SET_VISIBILITY, "visible")
        await page.wait_for_timeout(800)
        assert await page.evaluate(both_open), await page.evaluate(opened)

        # Shown again with no visibility event, only focus: the streams come back all the same.
        await page.evaluate(_SET_VISIBILITY, "hidden")
        assert await page.evaluate(opened) == []
        await page.evaluate("""() => {
          Object.defineProperty(document, 'hidden', {get: () => false, configurable: true});
          Object.defineProperty(document, 'visibilityState',
                                {get: () => 'visible', configurable: true});
          window.dispatchEvent(new Event('focus'));
        }""")
        await page.wait_for_function(both_open)

        # Voice mode keeps them while hidden, off closes them, and on brings them back.
        await page.evaluate(voice, "listening")
        await page.evaluate(_SET_VISIBILITY, "hidden")
        await page.evaluate("() => htmx.reconnectSSE(document.body, true)")
        assert await page.evaluate(both_open), await page.evaluate(opened)
        await page.evaluate(voice, "off")
        assert await page.evaluate(opened) == []
        await page.evaluate(voice, "listening")
        assert await page.evaluate(both_open), await page.evaluate(opened)
        assert await page.evaluate("window.__doubled") == []
        await browser.close()


async def _open_worker_chat_over_the_work(page, base, work_path):
    await page.goto(base + work_path + "#page")  # the Work by itself (#6187)
    await page.wait_for_function("window.htmx")
    await page.locator("[data-wd-open-chat]").click(no_wait_after=True)
    await page.wait_for_function(
        "document.body.classList.contains('mobile-session-stack-ready')"
        " && !!document.querySelector('.session-layout > .session-detail')"
    )


@pytest.mark.browser
@pytest.mark.asyncio
async def test_back_after_a_reload_over_a_work_shows_the_work(tmp_path):
    """A chat opened over a Work, then reloaded — a deploy, the phone restoring the app — is
    a chat page of its own, whose built-in list is the chats view. Back used to reveal that
    list under another page's address (#2281); it loads the Work."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    work_path = work_href(WORK.work_id)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await _open_worker_chat_over_the_work(page, base, work_path)
        chat_path = await page.evaluate("location.pathname")
        await page.reload()
        await page.wait_for_function(
            "document.body.classList.contains('mobile-session-stack-ready')"
        )
        assert await page.evaluate("location.pathname") == chat_path
        await page.go_back()
        await page.wait_for_function(
            "path => location.pathname === path && document.readyState === 'complete'"
            " && !!document.querySelector('body.work-page main.work-main')"
            " && !document.querySelector('.session-detail')",
            arg=work_path,
        )
        assert await page.locator('.session-sidebar[data-list-path="/chats"]').count() == 0
        await browser.close()


def test_other_activity_counts_only_chats_a_person_can_act_on_here(tmp_path):
    """#2332: three 22-hour-old probe chats whose worktree was gone read "3 need you", and a
    finished handoff was marked as needing attention though the count left it out."""
    here = tmp_path / "here"
    here.mkdir()
    app = _app(tmp_path)
    live = _add(app, "claude_code:test:live", cwd=here)
    gone = _add(app, "claude_code:test:gone", cwd=tmp_path / "removed-worktree")
    done = _add(app, "claude_code:test:done", cwd=here)
    # #3101: a waiting reviewer's chat is no chat of a person's, so it is neither row nor count.
    review = _add(
        app,
        "claude_code:test:review",
        cwd=here,
        initial_prompt="You are AgentDeck's Claude reviewer. ChatGPT reviews are switched off",
    )
    _attention(
        app,
        _insight(live, "waiting"),
        _insight(gone, "waiting"),
        _insight(done, "finished"),
        _insight(review, "waiting"),
    )

    html = _client(app).get("/").text

    assert 'data-other-waiting="1"' in html, html[html.find('id="work-other"'):][:3000]
    classes = {
        key: cls
        for cls, key in re.findall(
            r'<li class="work-other-row([^"]*)"[^>]*>\s*<a href="[^"]*" data-session-key="([^"]+)"',
            html,
        )
    }
    assert "needs-attention" in classes[live]
    assert "needs-attention" not in classes[gone]
    assert "needs-attention" not in classes[done]
    assert review not in classes


def test_a_chat_in_no_work_holding_a_background_command_stays_working_in_other_activity(
    tmp_path,
):
    """#2783 review: only a Work leaves a background command out; the chat row keeps it."""
    app = _app(tmp_path)
    server = _add(app, "claude_code:test:server", thinking=True, title="Dev server",
                  activity=BACKGROUND_TASK_ACTIVITY, status=SessionStatus.LIVE,
                  last_activity=NOW - timedelta(days=2))

    html = _client(app).get("/").text

    classes = {
        key: cls
        for cls, key in re.findall(
            r'<li class="work-other-row([^"]*)"[^>]*>\s*<a href="[^"]*" data-session-key="([^"]+)"',
            html,
        )
    }
    assert "is-working" in classes[server], html[html.find('id="work-other"'):][:3000]


def test_the_work_page_names_the_chat_a_desktop_opens_beside_it(tmp_path):
    """#2345: the Work page names one chat for a desktop to open beside the Work — the one a
    message would go to, else the Work's first chat — and a Work with no chat names none."""
    app = _browser_app(tmp_path, UNSTARTED)
    client = _client(app)
    html = client.get(work_href(WORK.work_id)).text
    main = re.search(r'<main class="work-main"[^>]*>', html).group(0)
    key = re.search(r'data-open-chat-key="([^"]+)"', main).group(1)
    path = re.search(r'data-open-chat="([^"]+)"', main).group(1)
    assert key in {"claude_code:test:worker", "codex:test:review"}
    assert path.startswith(("/chats/", "/sessions/"))
    # The status box's big button leads to that chat (#5282), and its You line marks its
    # own link there as the repeat, which shows only where the button is hidden (app.css).
    button = re.search(r'<a class="wd-open-chat"[^>]*>', html).group(0)
    assert f'href="{path}" data-session-key="{key}"' in button
    you = re.search(r'data-wd-you>.*?</div>', html, flags=re.S).group(0)
    assert re.search(rf'<span class="wd-where-repeat"><a href="{re.escape(path)}"', you)

    html = client.get(work_href(UNSTARTED.work_id)).text
    assert "data-open-chat" not in html
    assert "wd-open-chat" not in html
    assert 'value="start"' in html and "Start agent" in html


async def test_a_front_page_row_names_the_chat_its_work_opens_into(tmp_path, monkeypatch):
    """#2512: a front-page row carries the chat its Work opens into — the same one the Work
    page names for a desktop (#2345) — and still links to the Work; a Work with no chat yet
    names none."""
    app = _browser_app(tmp_path, UNSTARTED)
    client = _client(app)
    front = client.get("/").text
    page = client.get(work_href(WORK.work_id)).text
    opens = re.search(r'data-open-chat="([^"]+)"', page).group(1)

    def body(work):
        row = re.search(rf'<article[^>]*data-work-id="{re.escape(work.work_id)}".*?</article>',
                        front, flags=re.S)
        assert row is not None, work
        return re.search(r'<a class="fr-body"[^>]*>', row.group(0)).group(0)

    link = body(WORK)
    assert f'href="{work_href(WORK.work_id)}"' in link
    assert f'data-chat-href="{opens}"' in link
    assert "data-chat-href" not in body(UNSTARTED)
    # A Work that needs you opens its page or chat from the front page again (#5349): opening
    # in place is the Inbox page's, where its card is shut on load and carries its Close issue.
    assert "aria-expanded" not in body(UNSTARTED) and "aria-expanded" not in link
    inbox = client.get("/inbox").text

    def article(work, html):
        found = re.search(rf'<article[^>]*data-work-id="{re.escape(work.work_id)}"[^>]*>', html)
        return found.group(0) if found else ""

    chats = _client(app).get("/?front=chats").text
    assert 'id="works-chats"' in chats
    for html in (front, inbox, chats):
        row = re.search(
            rf'<article[^>]*data-work-id="{re.escape(UNSTARTED.work_id)}".*?</article>', html, re.S
        ).group(0)
        assert 'data-front-action="start"' in row and "Start agent" in row
        assert f'hx-post="{work_href(UNSTARTED.work_id)}/action"' in row
    assert "data-inbox" not in article(UNSTARTED, front)
    assert "data-inbox" in article(UNSTARTED, inbox) and not article(WORK, inbox)
    card = re.search(
        rf'<article[^>]*data-work-id="{re.escape(UNSTARTED.work_id)}".*?</article>', inbox, re.S
    ).group(0)
    assert 'aria-expanded="false"' in card
    # Close issue is not the suggested step here: apart from the main buttons (#6067).
    main, quiet = card.split('<div class="ib-quiet">')
    assert 'data-front-action="start"' in main and 'data-front-action="close"' not in main
    assert 'data-front-action="close"' in quiet
    assert 'data-front-action="answer"' not in card
    # Idle two days, it still needs you and its card still opens in place.
    from agentdeck import work_story

    monkeypatch.setattr(work_story, "idle_days", lambda row, now: 3)
    await app.state.work_overview.refresh()
    assert "data-inbox" in article(UNSTARTED, client.get("/inbox").text)


def _front_row(app, ref):
    return re.search(
        rf'<article[^>]*data-work-id="{re.escape(ref.work_id)}".*?</article>',
        _client(app).get("/").text,
        flags=re.S,
    ).group(0)


async def test_a_front_page_row_shows_its_newest_chats_dot(tmp_path):
    """#4168: what the Work's next message costs. An older chat's size does not count, nor a
    reviewer's or a helper's, however recent; a newest chat with no reading leaves no dot."""
    app = _app(tmp_path, board=_board())
    state = app.state.app_state
    old = _add(app, "claude_code:test:old", WORK, last_activity=NOW - timedelta(hours=3))
    newest = _add(app, "claude_code:test:newest", WORK, last_activity=NOW - timedelta(hours=2),
                  thinking=True)  # mid-turn, so the front page lists the Work
    reviewer = _add(app, "claude_code:test:reviewer", WORK, last_activity=NOW - timedelta(hours=1),
                    initial_prompt="You are AgentDeck's Claude reviewer. Read the head.")
    helper = _add(app, "claude_code:test:helper", WORK, last_activity=NOW - timedelta(minutes=9),
                  parent_session_key=old)
    use = ChatUse("middling", 120_000, 0.3)
    big = ChatUse("expensive", 170_000)
    state.set_chat_use({old: big, newest: use, reviewer: big, helper: big})

    when = _front_row(app, WORK).split('class="fr-when"', 1)[1]
    assert 'class="use-dot use-middling"' in when and f'title="{use.title}"' in when

    state.set_chat_use({old: big, reviewer: big, helper: big})
    await app.state.work_overview.refresh()
    assert "use-dot" not in _front_row(app, WORK)


def _use_row(key, minutes_ago, use, **fields):
    return WorkChat(chat_id=key, session_key=key, title=key, href="/", working=False,
                    background=False, last_activity=NOW - timedelta(minutes=minutes_ago),
                    evidence=(), other_works=(), pull_requests=(), legs=(), use=use, **fields)


def test_the_newest_chat_is_newest_by_activity_not_by_being_busy():
    """#4168: ``work_chats`` lists a working chat first, however old, which is not the order
    that says where the Work's next message goes."""
    old = ChatUse("expensive", 170_000)
    new = ChatUse("cheap", 60_000)
    busy_old = replace(_use_row("old", 30, old), working=True)
    assert newest_chat_use((busy_old, _use_row("new", 5, new))) == new
    assert newest_chat_use((busy_old, _use_row("new", 5, None))) is None


async def test_a_delegated_helper_with_no_parent_is_not_the_works_chat(tmp_path):
    """#4168: a chat ``agentdeck delegate`` started is marked delegated and has no
    ``parent_session_key``, which only a nested subagent has."""
    app = _app(tmp_path, board=_board())
    own = _add(app, "claude_code:test:own", WORK, last_activity=NOW - timedelta(hours=2),
               thinking=True)
    helper = _add(app, "claude_code:test:helper", WORK, is_delegated=True,
                  last_activity=NOW - timedelta(minutes=9))
    app.state.app_state.set_chat_use(
        {own: ChatUse("cheap", 60_000), helper: ChatUse("expensive", 170_000)}
    )

    assert 'class="use-dot use-cheap"' in _front_row(app, WORK)


def test_a_work_with_only_a_started_chat_goes_by_that_chat(tmp_path):
    """#4168: a Work another chat started has no chat of its own, so its helper is its chat."""
    app = _app(tmp_path, board=_board())
    helper = _add(app, "claude_code:test:helper", WORK, parent_session_key="claude_code:test:p",
                  thinking=True)
    reviewer = _add(app, "claude_code:test:reviewer", OTHER, thinking=True,
                    initial_prompt="You are AgentDeck's Codex reviewer. Read the head.")
    big = ChatUse("expensive", 170_000)
    app.state.app_state.set_chat_use({helper: big, reviewer: big})

    assert 'class="use-dot use-expensive"' in _front_row(app, WORK)
    assert "use-dot" not in _front_row(app, OTHER)


def test_the_work_page_shows_the_dot(tmp_path):
    """#4168: the Work's in the line under its title."""
    app = _app(tmp_path, board=_board())
    old = _add(app, "claude_code:test:old", WORK, last_activity=NOW - timedelta(hours=3))
    newest = _add(app, "claude_code:test:newest", WORK, last_activity=NOW - timedelta(hours=2))
    app.state.app_state.set_chat_use(
        {old: ChatUse("expensive", 170_000), newest: ChatUse("cheap", 60_000)}
    )

    page = _client(app).get(work_href(WORK.work_id)).text
    source = page.split('class="wd-source"', 1)[1].split("</p>", 1)[0]
    assert 'class="use-dot use-cheap"' in source


async def test_the_chat_page_shows_the_dot_and_its_numbers_with_no_more_height(tmp_path):
    """#4168: in the header row, and the numbers open from it, because a phone has no tooltip."""
    app = _app(tmp_path)
    chat = _add(app, "claude_code:test:chat", WORK)
    use = ChatUse("expensive", 170_000, 0.8)
    app.state.app_state.set_chat_use({chat: use})

    page = _client(app).get(f"/sessions/{chat}").text

    head = page.split('id="session-status"', 1)[1].split("</div>", 1)[0]
    assert 'popovertarget="session-use-info"' in head and "use-dot use-expensive" in head
    panel = page.split('id="session-use-info"', 1)[1].split("</div>\n</div>", 1)[0]
    assert 'sse-swap="use-info"' in panel and "170k in context." in panel
    assert "Last 24 hours: 0.8 % of the week." in panel


def test_a_reading_moves_the_chat_pages_fragments_only_when_they_show_it(tmp_path):
    """#4168: a new number swaps only the panel, so the header is not redrawn each minute."""
    status, info = SESSION_FRAGMENTS_BY_NAME["status"], SESSION_FRAGMENTS_BY_NAME["use-info"]
    chat = _session("claude_code:test:chat")

    def view(use):
        shown = replace(chat, chat_use=use)
        return SessionView(current=shown, effective=shown)

    seen = {}
    status.changed(view(ChatUse("cheap", 60_000)), seen)
    info.changed(view(ChatUse("cheap", 60_000)), seen)
    assert not status.changed(view(ChatUse("cheap", 70_000)), seen)
    assert info.changed(view(ChatUse("cheap", 70_000)), seen)
    assert status.changed(view(ChatUse("middling", 120_000)), seen)


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_cost_dot_arrives_on_an_open_phone_page(tmp_path):
    """#4163: a reading reaches a page already open, with no reload, and fits a phone."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    state = app.state.app_state
    row = f'[data-work-id="{WORK.work_id}"]'
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        await page.wait_for_selector(row)
        assert await page.locator(f"{row} .use-dot").count() == 0

        state.set_chat_use({key: ChatUse("expensive", 170_000, 0.8) for key in state.sessions})
        await app.state.work_overview.refresh()

        await page.wait_for_selector(f"{row} .fr-when .use-dot.use-expensive")
        assert await page.evaluate("document.documentElement.scrollWidth") <= 390
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_new_reading_reaches_an_open_chat_page_and_leaves_its_panel_open(tmp_path):
    """#4168: on a phone, a compact turns the header's dot green while the numbers are open,
    the panel keeps its reader, and the header row is no taller."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    chat = "claude_code:test:worker"
    state = app.state.app_state
    state.set_chat_use({chat: ChatUse("expensive", 170_000, 0.8)})
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(f"{base}/sessions/{chat}")
        await page.wait_for_selector(".use-info-open .use-expensive")
        height = (await page.locator(".session-detail-head").bounding_box())["height"]
        await page.locator(".use-info-open").click()
        await page.wait_for_selector("#session-use-info:popover-open")

        state.set_chat_use({chat: ChatUse("cheap", None, 0.8)})

        await page.wait_for_selector(".use-info-open .use-cheap")
        await page.wait_for_function(
            "document.querySelector('#session-use-info').textContent.includes('Just compacted')"
        )
        assert await page.locator("#session-use-info:popover-open").count() == 1
        box = await page.locator("#session-use-info").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 390
        assert (await page.locator(".session-detail-head").bounding_box())["height"] == height
        assert await page.evaluate("document.documentElement.scrollWidth") <= 390
        await browser.close()


def test_opening_a_works_chat_counts_as_opening_the_work(tmp_path):
    """#2512: a phone's row opens the chat instead of the Work page, so opening a chat one
    Work owns is what clears that Work's new mark (#2283); a shared chat marks neither."""
    app = _app(tmp_path)
    worker = _add(app, "claude_code:test:worker", WORK)
    shared = _add(app, "claude_code:test:shared", WORK, OTHER)
    control = app.state.control_db
    client = _client(app)

    client.get(f"/sessions/{shared}")
    assert WORK.work_id not in control.works_opened()
    assert OTHER.work_id not in control.works_opened()
    client.get(f"/sessions/{worker}", headers={"x-agentdeck-session-navigation": "detail"})
    assert WORK.work_id in control.works_opened()
    assert OTHER.work_id not in control.works_opened()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phone_opens_a_shared_chat_with_the_work_it_tapped(tmp_path):
    """#2567: a chat two Works share, opened from one Work's front-page row on a phone, links
    up to that Work — and still does after a reload and after Back and Forward. Back steps
    through the tapped Work to the front page (#2854)."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    # The fixture's worker chat is working too (#3984), so the shared chat has to be the more
    # recent one: on a tie the Work opens whichever chat's random id sorts first (#4104).
    shared = _add(app, "claude_code:test:shared", WORK, OTHER, title="Spec weekly SEO audit",
                  cwd=tmp_path, thinking=True, last_activity=NOW)
    # The shared chat alone keeps the other Work current, so its row opens that chat.
    _add(app, "claude_code:test:cleanup", OTHER, title="Remove legacy paths")
    await app.state.work_overview.refresh()
    chat_path = app.state.app_state.sessions[shared].detail_path
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        link = page.locator(".session-detail-head a.session-work-link")
        for work in (OTHER, WORK):
            await page.locator(f'[data-work-id="{work.work_id}"] a.fr-body').first.click()
            await page.wait_for_function(
                "path => location.pathname === path && location.search.startsWith('?work=')"
                " && !!document.querySelector('.session-layout > .session-detail')",
                arg=chat_path,
            )
            assert await link.get_attribute("href") == work_href(work.work_id)
            assert await page.locator(".phone-work .work-main").get_attribute(
                "data-work-id") == work.work_id
            if screenshot_dir and work == OTHER:
                await page.screenshot(
                    path=str(Path(screenshot_dir) / "issue-2567-shared-chat-work-link.png")
                )
            # Back is the front page, in place, not the Work (#2878).
            await page.go_back()
            await page.wait_for_function(
                "location.pathname === '/'"
                " && document.body.classList.contains('mobile-list-open')"
            )
            await page.wait_for_function("document.readyState === 'complete'")
        await page.go_forward()
        await page.wait_for_function(
            "path => location.pathname === path && !!document.querySelector('.session-detail')"
            " && !document.body.classList.contains('mobile-list-open')",
            arg=chat_path,
        )
        assert await link.get_attribute("href") == work_href(WORK.work_id)
        await page.reload()
        await link.wait_for(state="attached")
        assert await link.get_attribute("href") == work_href(WORK.work_id)
        await _phone_shows(page, work_href(WORK.work_id))
        if screenshot_dir:
            await page.screenshot(
                path=str(Path(screenshot_dir) / "issue-2567-tapped-work-page.png")
            )
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phone_opens_a_works_chat_straight_from_the_front_page(tmp_path):
    """#2512: on a phone almost every visit to a Work is to its chat. A row opens its Work's
    chat over the front page, without a page load; the chat's header reaches the Work page,
    at no extra height; Back from the chat is the front page, and from the Work its header
    reaches the chat (#6040). A Work with no chat yet still opens its page."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path, UNSTARTED)
    # A working chat, so it is the one the Work opens into, whatever order the two idle
    # chats would tie in.
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", cwd=tmp_path,
         thinking=True)
    await app.state.work_overview.refresh()
    work_path = work_href(WORK.work_id)
    opens = re.search(
        r'data-open-chat="([^"]+)"', _client(app).get(work_path).text
    ).group(1)
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        await page.evaluate("window.__samePage = true")
        # A phone keeps the list (#5131): no board, no List/Columns switch.
        assert await page.locator(".front-cols").count() == 0
        assert not await page.locator(".front-layout").is_visible()
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-2512-front-page.png"))
        await page.locator(f'[data-work-id="{WORK.work_id}"] a.fr-body').first.click()
        await page.wait_for_function(
            "path => location.pathname === path"
            " && document.body.classList.contains('mobile-session-stack-ready')"
            " && !!document.querySelector('.session-layout > .session-detail')",
            arg=opens,
        )
        assert await page.evaluate("window.__samePage") is True
        # Docked over its Work (#6187), so the header needs no link to it.
        layout = page.locator(".session-layout")
        # The chat covers it all (#6337); a tap on its handle brings the Work in view.
        assert await layout.get_attribute("data-dock") == "full"
        await page.locator(".dock-handle").click()
        assert await layout.get_attribute("data-dock") == "half"
        work = page.locator(f'.phone-work .work-main[data-work-id="{WORK.work_id}"]')
        assert await work.locator(".wd-title").is_visible()
        assert not await page.locator("a.session-work-link").is_visible()
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-2512-chat-from-row.png"))

        # Back is the front page, in place: the Work is not in between.
        await page.go_back()
        await page.wait_for_function(
            "location.pathname === '/' && document.body.classList.contains('mobile-list-open')"
        )
        assert await page.evaluate("window.__samePage") is True
        assert not await page.locator("body.work-page").count()
        # Once the slide has ended, neither the chat's shadow nor the chat is on the list (#6399).
        shadow_gone = """() => {
          const chat = document.querySelector('.session-detail');
          const [x, , blur, spread] = getComputedStyle(chat).boxShadow
            .match(/-?[\\d.]+px/g).map(parseFloat);
          return chat.getBoundingClientRect().left + x - blur - spread >= innerWidth;
        }"""
        await page.wait_for_function(shadow_gone, timeout=5000)
        if screenshot_dir:
            await page.wait_for_function("document.getAnimations().length === 0")
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-2878-back-to-front.png"))
        # The arrow is the same step.
        await page.go_forward()
        await page.wait_for_function(
            "path => location.pathname === path"
            " && !document.body.classList.contains('mobile-list-open')",
            arg=opens,
        )
        # From the full chat this time: it has a wider shadow than the half docked one.
        await page.locator(".dock-handle").click()
        assert await layout.get_attribute("data-dock") == "full"
        await page.locator("a.back").click()
        await page.wait_for_function(
            "location.pathname === '/' && document.body.classList.contains('mobile-list-open')"
        )
        assert not await page.locator("body.work-page").count()
        await page.wait_for_function(shadow_gone, timeout=5000)

        # The Work's own address, loaded over it as a notification does, is this same page: it
        # shows the chat (#6337) and adds no step (#6187, #6231). `#work` has the Work in view.
        await page.go_forward()
        await _phone_shows(page, opens)
        for path, size in ((work_path + "#work", "half"), (opens + "?from=note", "full"),
                           (work_path + "#work", "half"), (work_path, "full")):
            await page.evaluate("path => { window.__left = true; location.assign(path); }", path)
            await page.wait_for_function(
                "([path, size]) => !window.__left && location.pathname === path"
                " && document.querySelector('.session-layout')?.dataset.dock === size",
                arg=[opens, size])
            await _phone_shows(page, opens)
        # Links on the page itself to the Work and to the chat only change the size.
        await page.evaluate("window.__samePage = true")
        for size, path in (("full", opens), ("half", work_path)):
            await page.evaluate("""path => { const a = document.createElement('a');
                a.href = path; if (!path.startsWith('/works/')) a.dataset.sessionKey =
                  document.querySelector('.session-detail').dataset.sessionKey;
                document.querySelector('.session-detail').append(a); a.click(); a.remove(); }""",
                path)
            assert await layout.get_attribute("data-dock") == size
        # Another chat pressed, then the one shown before that arrives: the last press wins.
        key = await page.locator(".session-detail").get_attribute("data-session-key")
        asked, late = asyncio.Event(), asyncio.Event()

        async def slow_chat(route):
            asked.set()
            await late.wait()
            await route.continue_()

        slow = re.compile("test(:|%3A)manual$")
        await page.route(slow, slow_chat)
        await page.evaluate(
            "() => { AgentDeckSessionNavigation.open('/sessions/claude_code:test:manual'); }")
        await asyncio.wait_for(asked.wait(), 10)
        await page.evaluate("path => { AgentDeckSessionNavigation.open(path); }", opens)
        async with page.expect_response(slow):
            late.set()
        await page.wait_for_timeout(300)
        assert await page.locator(".session-detail").get_attribute("data-session-key") == key
        assert await page.evaluate("[window.__samePage, location.pathname]") == [True, opens]
        await page.go_back()
        await page.wait_for_function(
            "location.pathname === '/' && !document.querySelector('.session-detail')"
            " && !!document.querySelector('[data-work-id] a.fr-body')"
            " && document.readyState === 'complete'"
        )
        await page.close()

        # A Work no chat has joined yet waits on you, so its Inbox card opens in place
        # (#5341, on its own page since #5349): a second tap shuts it, and the open card's
        # link reaches the Work's page.
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/inbox")
        await page.wait_for_function("window.htmx")
        body = page.locator(f'[data-work-id="{UNSTARTED.work_id}"] a.fr-body').first
        await body.click()
        work_link = page.locator("[data-fr-panel] .fr-panel-links a", has_text="Work page")
        await work_link.wait_for()
        assert await body.get_attribute("aria-expanded") == "true"
        # Close issue is not the suggested step: small, and only on the open card (#6067).
        small = page.locator('.ib-card.fr-open .ib-quiet [data-front-action="close"]')
        assert await small.evaluate("el => getComputedStyle(el).backgroundColor") == (
            "rgba(0, 0, 0, 0)"
        )
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-5341-open-row.png"))
        await body.click()
        await page.wait_for_function("!document.querySelector('[data-fr-panel]')")
        assert await body.get_attribute("aria-expanded") == "false"
        assert await page.evaluate("location.pathname") == "/inbox"
        # A card a pressed Finish holds back (`work_list.js` hideFinishing) is hidden, though
        # the card has a display of its own (#5350 review).
        card = page.locator(f'article.ib-card[data-work-id="{UNSTARTED.work_id}"]')
        await card.evaluate("el => { el.hidden = true; }")
        assert await card.is_hidden()
        await card.evaluate("el => { el.hidden = false; }")
        # A press the deck took shows on its card at once (#5383 keeper's check), before the
        # deck's newer card comes: shut, the card greys with what was done and its pressed
        # button is gone; a refused one leaves the card as it was.
        answers = [409, 200, 200]
        swapped = asyncio.Event()

        async def answer(route):
            status = answers.pop(0)
            if len(answers) == 1:
                await swapped.wait()
            await route.fulfill(
                status=status, body="ok", content_type="text/html",
                headers={"X-AgentDeck-Action-State": "refused" if status == 409 else "done"},
            )

        await page.route("**/action", answer)
        page.on("dialog", lambda dialog: asyncio.ensure_future(dialog.accept()))
        assert await card.locator('button[data-front-action="close"]').is_hidden()
        start = card.locator('button[data-front-action="start"]')
        await start.click()
        await page.wait_for_function("() => !document.querySelector('form.htmx-request')")
        assert await card.get_attribute("data-fr-taken") is None and await start.is_enabled()
        # A push that put in the card's newer copy before the answer came: the newer card
        # shows what the deck sent, not the mark meant for the card that was pressed.
        await start.focus()
        await page.keyboard.press("Enter")
        await page.locator("form.htmx-request").wait_for(state="attached")
        await page.evaluate("""id => {
          const list = document.querySelector('#works-inbox');
          const card = list.querySelector(`article[data-work-id="${id}"]`);
          const copy = card.cloneNode(true);
          copy.setAttribute('data-work-rev', copy.getAttribute('data-work-rev') + ':5');
          copy.querySelectorAll('[disabled]').forEach(el => el.removeAttribute('disabled'));
          copy.querySelectorAll('.htmx-request').forEach(el => el.classList.remove('htmx-request'));
          const html = [...list.children].map(el => el === card ? copy.outerHTML : el.outerHTML);
          htmx.swap(list, html.join(''), {swapStyle: 'keyed-works'}, {contextElement: list});
        }""", UNSTARTED.work_id)
        swapped.set()
        await page.wait_for_function("() => !document.querySelector('form.htmx-request')")
        assert await card.get_attribute("data-fr-taken") is None and await start.is_enabled()
        await start.focus()
        await page.keyboard.press("Enter")
        await card.locator(".fr-taken", has_text="✓ Start requested").wait_for(state="attached")
        assert await start.count() == 0 and await card.get_attribute("data-fr-taken") == ""
        # Pressed from the keyboard, the shut card's head keeps its place: its buttons are hidden.
        assert await body.evaluate("el => document.activeElement === el")
        assert await card.evaluate("el => getComputedStyle(el).opacity") == "0.45"
        assert await card.evaluate(
            "el => getComputedStyle(el.querySelector('.ib-age'), '::before').content"
        ) == '"✓ Start requested"'
        if screenshot_dir:
            await card.screenshot(path=str(Path(screenshot_dir) / "issue-5383-taken-shut.png"))
        # Open, it is the reader's: it is not greyed, but the words stand for the button.
        await body.click()
        await work_link.wait_for()
        assert await card.evaluate("el => getComputedStyle(el).opacity") == "1"
        assert await card.locator(".fr-taken").is_visible()
        if screenshot_dir:
            await card.screenshot(path=str(Path(screenshot_dir) / "issue-5383-taken-open.png"))
        await page.unroute("**/action")
        await work_link.click()
        await page.wait_for_function(
            f"location.pathname === {work_href(UNSTARTED.work_id)!r}"
        )
        await page.locator("body.work-page main.work-main").wait_for()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phone_answers_a_chats_question_in_its_open_row(tmp_path, monkeypatch):
    """#5341: a chat's question is answered from its open row. Send waits for an answer, a
    quick word only fills the field, a live push keeps what was typed and where, and the
    answer reaches the asking chat once."""
    import threading

    from conftest import async_playwright
    from fastapi.responses import HTMLResponse
    from test_web import _live_server

    from agentdeck.models import Capability
    from agentdeck.questions import OpenQuestion
    from agentdeck.web import routes_actions

    sent: list[tuple[str, str]] = []
    slow = threading.Event()
    slow.set()

    async def fake_inject(request, session_key):
        form = await request.form()
        await asyncio.to_thread(slow.wait, 10)
        sent.append((session_key, form["message"]))
        return HTMLResponse(
            "chat status", status_code=202, headers={"X-AgentDeck-Action-State": "accepted"}
        )

    monkeypatch.setattr(routes_actions, "inject_message", fake_inject)
    app = _browser_app(tmp_path)
    app.state.config.inject.enabled = True
    worker = _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI",
                  cwd=tmp_path, capabilities=frozenset({Capability.INJECT}))
    app.state.app_state.open_questions[worker] = OpenQuestion(
        worker, "Which branch?", NOW, "interaction", 3, 3
    )
    _attention(app, _insight(worker, "waiting"))
    await app.state.work_overview.refresh()
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/inbox")
        await page.wait_for_function("() => window.__sseOpen === true")
        row = page.locator(f'article[data-inbox][data-work-id="{WORK.work_id}"]').first
        await row.locator("a.fr-body").click()
        field = row.locator("[data-fr-panel] textarea[name=message]")
        await field.wait_for()
        send = row.locator(".fr-reply-send")
        assert await send.is_disabled()
        await row.locator('[data-fr-quick="Yes"]').click()
        assert await field.input_value() == "Yes" and sent == []
        # A temporary secret is never saved for a later opening.
        draft = f"() => sessionStorage.getItem('agentdeck:row-draft:{WORK.work_id}')"
        await field.fill("/secret TOKEN abc")
        assert await page.evaluate(draft) is None
        await field.fill("Use main")
        assert await send.is_enabled()
        await field.focus()
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-5341-reply.png"))

        # A push that changes the row is held while the row holds an answer.
        await row.evaluate("el => { el.__before = true; }")
        _add(app, worker, WORK, title="Promote Work to the UI, renamed", cwd=tmp_path,
             capabilities=frozenset({Capability.INJECT}))
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            "id => !!document.querySelector(`article[data-work-id=\"${id}\"]`)._agentdeckOwed",
            arg=WORK.work_id,
        )
        assert await row.evaluate("el => el.__before === true")
        assert await field.input_value() == "Use main"
        assert await field.evaluate("el => document.activeElement === el")

        # The chat asked again meanwhile: the answer is refused and kept, and the row may
        # shut, which lets the held push land, to show the new question.
        app.state.app_state.open_questions[worker] = OpenQuestion(
            worker, "Which branch?", NOW, "interaction", 4, 4
        )
        await send.click()
        await row.locator("#fr-reply-result", has_text="the question changed").wait_for()
        assert sent == [] and await field.input_value() == "Use main"
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-5341-refused.png"))

        # A push never touches an open row: one that drops the row keeps it, marked gone,
        # with its text; one that lists it again clears the mark.
        assert "Use main" in await page.evaluate(draft)
        asked = app.state.app_state.open_questions.pop(worker)
        # Its source line nearly full (a long size), so a status added after it would wrap.
        await row.evaluate("el => el.querySelector('.ib-line').insertAdjacentHTML('beforeend',"
                           " '<span> · 2,480 lines in 31 files changed</span>')")
        line = row.locator(".ib-line")
        tall = (await line.bounding_box())["height"]
        assert tall < 30
        typing = (await field.bounding_box())["y"]
        _attention(app)  # the Work leaves the list
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            'id => !!document.querySelector(`article[data-work-id="${id}"][data-fr-gone]`)',
            arg=WORK.work_id,
        )
        assert await field.input_value() == "Use main"
        # On the Inbox the card's source line says so, not a note above the field (#5349).
        assert (await field.bounding_box())["y"] == typing
        assert (await line.bounding_box())["height"] == tall
        assert "No longer needs you" in await row.evaluate(
            "el => getComputedStyle(el.querySelector('.ib-line'), '::after').content")
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-5349-open-gone.png"))
        await row.evaluate("el => el.querySelector('.ib-line > span:last-child').remove()")
        app.state.app_state.open_questions[worker] = asked
        _attention(app, _insight(worker, "waiting"))
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            'id => !document.querySelector(`article[data-work-id="${id}"][data-fr-gone]`)',
            arg=WORK.work_id,
        )
        assert await field.input_value() == "Use main"

        # Owed the renamed row, then dropped again: the owed row is older than the drop, so
        # shutting the row keeps it gone rather than bringing that row back.
        assert await row.evaluate("el => !!el._agentdeckOwed")
        app.state.app_state.open_questions.pop(worker)
        _attention(app)
        await app.state.work_overview.refresh()
        gone = 'id => !!document.querySelector(`article[data-work-id="${id}"][data-fr-gone]`)'
        back = gone.replace("!!", "!", 1)
        await page.wait_for_function(gone, arg=WORK.work_id)
        assert await row.evaluate("el => !el._agentdeckOwed")
        tidy = page.locator("a.ib-tidy")
        # Tidy up leaves an open row alone, so it offers nothing until the row is shut.
        assert not await tidy.is_visible()
        # A tap always shuts a row, typed text or not; the text is kept for the next opening.
        # Shut, the Inbox keeps it where it was, greyed and with no buttons, so the next card
        # does not move up under the reader (#5349); Tidy up, a reload, takes it out.
        top = (await row.bounding_box())["y"]
        await row.locator("a.fr-body").click()
        await page.wait_for_function(
            "() => !document.querySelector('[data-fr-panel]')"
        )
        assert await row.get_attribute("data-fr-gone") == ""
        assert (await row.bounding_box())["y"] == top and await tidy.is_visible()
        app.state.app_state.open_questions[worker] = asked
        _attention(app, _insight(worker, "waiting"))
        await app.state.work_overview.refresh()
        await page.wait_for_function(back, arg=WORK.work_id)
        assert await row.locator("[data-fr-panel]").count() == 0
        assert (await row.bounding_box())["y"] == top and not await tidy.is_visible()
        # A shut card the push drops stays in its place too.
        app.state.app_state.open_questions.pop(worker)
        _attention(app)
        await app.state.work_overview.refresh()
        await page.wait_for_function(gone, arg=WORK.work_id)
        assert (await row.bounding_box())["y"] == top and await tidy.is_visible()
        # Greyed, it says what was pressed on it here, when something was.
        # The answer sent above was refused, so it says nothing was done here.
        assert await row.get_attribute("data-fr-did") is None
        age = "el => getComputedStyle(el.querySelector('.ib-age'), '::before').content"
        assert "No longer needs you" in await row.evaluate(age)
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-5349-done-card.png"))
        app.state.app_state.open_questions[worker] = asked
        _attention(app, _insight(worker, "waiting"))
        await app.state.work_overview.refresh()
        await page.wait_for_function(back, arg=WORK.work_id)
        assert not await tidy.is_visible()
        # A new card waits, hidden, pushing nothing down, until the reader asks for it, even
        # when the same push redraws the card in sight (#5349 review r-2be505f43271).
        rev = await row.get_attribute("data-work-rev")
        _add(app, "claude_code:test:cleanup", OTHER, title="Remove legacy paths", cwd=tmp_path)
        app.state.app_state.open_questions["claude_code:test:cleanup"] = OpenQuestion(
            "claude_code:test:cleanup", "Delete it?", NOW, "interaction", 1, 1
        )
        _attention(app, replace(_insight(worker, "waiting"), headline="Asks which branch again"),
                   _insight("claude_code:test:cleanup", "waiting"))
        await app.state.work_overview.refresh()
        new = page.locator(f'article[data-work-id="{OTHER.work_id}"]')
        await page.wait_for_function(
            "id => !!document.querySelector(`article[data-fr-held][data-work-id=\"${id}\"]`)",
            arg=OTHER.work_id,
        )
        assert await row.get_attribute("data-work-rev") != rev
        assert not await new.is_visible() and (await row.bounding_box())["y"] == top
        assert await tidy.inner_text() == "Show 1 new"
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-5349-new-waits.png"))
        await tidy.click()
        assert await new.is_visible() and not await tidy.is_visible()
        # A redraw that would change a card's height in sight waits for Tidy up, so the card
        # below keeps its place; shutting the card does not apply it, and Tidy up then shows
        # at once (#5361 review r-52b288feb65f, design review 7660303994).
        # Opened once first, and a push after, so the row is seen before its redraw is held.
        await row.locator("a.fr-body").click()
        await row.locator("[data-fr-panel]").wait_for()
        await row.locator("a.fr-body").click()
        await row.locator("[data-fr-panel]").wait_for(state="detached")
        await app.state.work_overview.refresh()
        await page.wait_for_timeout(300)
        below = (await new.bounding_box())["y"]
        rev = await row.get_attribute("data-work-rev")
        # The push's own row with a line more; through the list's swap.
        taller = """([id, step]) => {
          const list = document.querySelector('#works-inbox');
          const html = [...list.children].map(el => {
            if (el.getAttribute('data-work-id') !== id) return el.outerHTML;
            const copy = el.cloneNode(true);
            // As the server sends it: shut, with no panel.
            copy.querySelector(':scope > [data-fr-panel]')?.remove();
            copy.classList.remove('fr-open');
            ['data-fr-gone', 'data-fr-did', 'data-fr-stale'].forEach(n => copy.removeAttribute(n));
            copy.querySelector('a.fr-body').setAttribute('aria-expanded', 'false');
            copy.setAttribute('data-work-rev', copy.getAttribute('data-work-rev') + step);
            // A line more each time, as a progress or tree row adds one.
            copy.querySelector('.ib-line').insertAdjacentHTML('afterend',
              '<span class="ib-line">Asks which branch to use, main or dev</span>');
            return copy.outerHTML;
          }).join('');
          htmx.swap(list, html, {swapStyle: 'keyed-works'}, {contextElement: list});
        }"""
        await page.evaluate(taller, [WORK.work_id, ":2"])
        await tidy.wait_for(state="visible")
        assert await row.get_attribute("data-work-rev") == rev
        assert (await new.bounding_box())["y"] == below and await tidy.inner_text() == "Tidy up"
        await row.locator("a.fr-body").click()
        await row.locator("[data-fr-panel]").wait_for()
        # A taller redraw pushed while it is open waits for Tidy up too, not for the shut.
        await page.evaluate(taller, [WORK.work_id, ":2b"])
        # The link is worked out again while it is open, as after any push.
        await page.evaluate("() => document.querySelector('#works-inbox').dispatchEvent("
                            "new CustomEvent('agentdeck:works-reconciled', {bubbles: true}))")
        assert not await tidy.is_visible()
        await row.locator("a.fr-body").click()
        await row.locator("[data-fr-panel]").wait_for(state="detached")
        assert await row.get_attribute("data-work-rev") == rev and await tidy.is_visible()
        await tidy.click()
        assert await row.get_attribute("data-work-rev") != rev and not await tidy.is_visible()
        assert (await new.bounding_box())["y"] > below
        # A card back from gone that owes a redraw of another height to Tidy up shows stale,
        # its out-of-date buttons hidden, whether it came back shut or while open, and an
        # opening and shutting keeps it so; Tidy up puts in its newer card (#5374 review).
        drop = """id => {
          const list = document.querySelector('#works-inbox');
          const html = [...list.children].filter(el => el.getAttribute('data-work-id') !== id)
            .map(el => el.outerHTML).join('');
          htmx.swap(list, html, {swapStyle: 'keyed-works'}, {contextElement: list});
        }"""
        stale = "el => el.hasAttribute('data-fr-stale') && !el.hasAttribute('data-fr-gone')"
        hidden = ("el => [...el.querySelectorAll('.ib-actions > *')]"
                  ".every(b => getComputedStyle(b).visibility === 'hidden')")
        for step, opened in ((":5", False), (":6", True)):
            rev = await row.get_attribute("data-work-rev")
            if opened:
                await row.locator("a.fr-body").click()
                await row.locator("[data-fr-panel]").wait_for()
            await page.evaluate(drop, WORK.work_id)
            assert await row.get_attribute("data-fr-gone") == ""
            await page.evaluate(taller, [WORK.work_id, step])
            if not opened:
                assert await row.evaluate(stale) and await row.evaluate(hidden)
                await row.locator("a.fr-body").click()
                await row.locator("[data-fr-panel]").wait_for()
            await row.locator("a.fr-body").click()
            await row.locator("[data-fr-panel]").wait_for(state="detached")
            assert await row.get_attribute("data-work-rev") == rev
            assert await row.evaluate(stale) and await row.evaluate(hidden)
            assert await tidy.is_visible()
            await tidy.click()
            assert await row.get_attribute("data-work-rev") != rev
            assert not await row.evaluate("el => el.hasAttribute('data-fr-stale')")
            assert not await tidy.is_visible()
        # A card in sight moving into a group new on the page stays where it is; the new
        # group's heading waits hidden, and Tidy up shows it and puts the card under it.
        moved = await page.evaluate("""id => {
          const list = document.querySelector('#works-inbox');
          const [head, ...cards] = [...list.children];
          const card = cards.find(el => el.getAttribute('data-work-id') === id);
          const rest = cards.filter(el => el !== card).map(el => el.outerHTML).join('');
          const top = card.getBoundingClientRect().top;
          const copy = card.cloneNode(true);
          copy.setAttribute('data-work-rev', copy.getAttribute('data-work-rev') + ':3');
          copy.setAttribute('data-op-category', 'needs_retry');
          const retry = '<h2 class="ib-group" data-key="group:needs_retry" data-rev="1">Retry'
            + '<span class="ib-group-n"> · 1</span></h2>';
          const kept = head.cloneNode(true);
          kept.setAttribute('data-rev', 'moved');
          htmx.swap(list, kept.outerHTML + rest + retry + copy.outerHTML,
                    {swapStyle: 'keyed-works'}, {contextElement: list});
          const now = [...list.children].find(el => el.getAttribute('data-work-id') === id);
          return [now.getBoundingClientRect().top === top,
                  list.querySelector('[data-key="group:needs_retry"]').hidden];
        }""", OTHER.work_id)
        assert moved == [True, True] and await tidy.inner_text() == "Tidy up"
        await tidy.click()
        order = await page.evaluate(
            "() => [...document.querySelectorAll('#works-inbox > *')].map(el =>"
            " el.hidden ? 'hidden'"
            " : el.getAttribute('data-key') || el.getAttribute('data-work-id'))"
        )
        assert order == ["group:needs_answer", WORK.work_id, "group:needs_retry", OTHER.work_id]
        assert not await tidy.is_visible()
        # The last card of its group moving to a group already shown: it stays under its old
        # heading, kept, until Tidy up (#5322 keeper's replay).
        await page.evaluate("""id => {
          const list = document.querySelector('#works-inbox');
          const [head, work, , card] = [...list.children];
          const copy = card.cloneNode(true);
          copy.setAttribute('data-work-rev', copy.getAttribute('data-work-rev') + ':4');
          copy.setAttribute('data-op-category', 'needs_answer');
          htmx.swap(list, head.outerHTML + work.outerHTML + copy.outerHTML,
                    {swapStyle: 'keyed-works'}, {contextElement: list});
        }""", OTHER.work_id)
        await tidy.wait_for(state="visible")
        await tidy.click()
        order = await page.evaluate(
            "() => [...document.querySelectorAll('#works-inbox > *')].map(el =>"
            " el.getAttribute('data-key') || el.getAttribute('data-work-id'))"
        )
        assert order == ["group:needs_answer", WORK.work_id, OTHER.work_id]
        assert not await tidy.is_visible()
        # A card out of sight that the push drops just goes: nothing in view moves.
        await page.set_viewport_size({"width": 390, "height": int(top)})
        assert await new.evaluate("el => el.getBoundingClientRect().top >= innerHeight")
        app.state.app_state.open_questions.pop("claude_code:test:cleanup")
        _add(app, "claude_code:test:cleanup", OTHER, title="Remove legacy paths", thinking=True)
        _attention(app, _insight(worker, "waiting"))
        await app.state.work_overview.refresh()
        await new.wait_for(state="detached")
        await page.set_viewport_size({"width": 390, "height": 844})
        # Reopened, it shows the new question; the words typed for the old one are not put
        # back here, and are dropped, since that question cannot come back.
        await row.locator("a.fr-body").click()
        await field.wait_for()
        assert await field.input_value() == "" and await send.is_disabled()
        assert await page.evaluate(draft) is None

        # Taken by the chat, its answer lost on the way back: the words may be with the chat,
        # so no write path saves them again, not the same quick word, nor an edit put back.
        async def taken_then_lost(route):
            await route.fetch()
            await route.abort()

        await page.route("**/message", taken_then_lost)
        await row.locator('[data-fr-quick="Yes"]').click()
        await send.click()
        retry = row.locator("#fr-reply-result .wd-message-retry")
        await retry.wait_for(timeout=10000)
        await page.unroute("**/message")
        assert sent == [(worker, "Yes")]
        # Retry is the only way out meanwhile: Send is off, and a submit not from the button
        # sends nothing (#5341, the owner's pick).
        assert await send.is_disabled()
        await row.locator("form[data-work-message]").evaluate("f => f.requestSubmit()")
        await page.wait_for_timeout(300)
        assert sent == [(worker, "Yes")]
        await row.locator('[data-fr-quick="Yes"]').click()
        assert await page.evaluate(draft) is None
        await field.fill("Yes!")
        assert "Yes!" in await page.evaluate(draft)  # new words, not sent: kept
        assert await send.is_disabled()
        await field.fill("Yes")
        assert await page.evaluate(draft) is None
        # Only end spaces or a new line added: the server trims them, so it is the same
        # message, and it is not saved either (#5341, review r-5916326f55a9).
        await field.fill("Yes \n")
        assert await page.evaluate(draft) is None
        await row.locator("a.fr-body").click()
        await row.locator("[data-fr-panel]").wait_for(state="detached")
        await row.locator("a.fr-body").click()
        await field.wait_for()
        assert await field.input_value() == ""  # the question is still the current one

        # A lost reply: its words are not saved for a later opening, where they could go
        # again under a new action id. Its field is changed before Retry: Retry sends the
        # first words, and the changed field stays, saved, and says it was not sent.
        lost: list[str | None] = []

        async def once_lost(route):
            lost.append(route.request.headers.get("x-agentdeck-action-id"))
            if len(lost) == 1:
                await route.abort()
            else:
                await route.continue_()

        await page.route("**/message", once_lost)
        await field.fill("Use dev")
        await send.click()
        retry = row.locator("#fr-reply-result .wd-message-retry")
        await retry.wait_for(timeout=10000)
        assert await page.evaluate(draft) is None
        await field.fill("Use dev, then rebase")
        await retry.click()
        await row.locator("#fr-reply-result [data-wd-kept]").wait_for(timeout=10000)
        await page.unroute("**/message")
        assert sent[1:] == [(worker, "Use dev")] and lost[0] == lost[1]
        assert await field.input_value() == "Use dev, then rebase"
        assert await field.evaluate("el => !el.readOnly")
        assert await row.locator('[data-fr-quick="No"]').is_enabled()
        assert await send.is_enabled()  # the Retry went through: the field is free again
        await row.locator("a.fr-body").click()
        await row.locator("[data-fr-panel]").wait_for(state="detached")
        await row.locator("a.fr-body").click()
        await field.wait_for()
        assert await field.input_value() == "Use dev, then rebase"
        assert await send.is_enabled()  # a restored answer can be sent at once

        # It then answers once more, and the sent field is gone.
        await field.fill("Use main")
        # While it goes, the field cannot change: what a success removes is what was sent.
        slow.clear()
        await send.click()
        await row.locator("form.htmx-request").wait_for()
        assert await field.evaluate("el => el.readOnly")
        assert await row.locator('[data-fr-quick="No"]').is_disabled()
        await field.press("End")
        await page.keyboard.type(" please")
        assert await field.input_value() == "Use main"
        # A tap while it goes does not shut the row: its receipt or Retry is still to come.
        await row.locator("a.fr-body").click()
        assert await row.locator("[data-fr-panel]").count() == 1
        slow.set()
        await row.locator("#fr-reply-result [data-wd-receipt]").wait_for()
        assert sent == [(worker, "Yes"), (worker, "Use dev"), (worker, "Use main")]
        assert await field.count() == 0 and await send.count() == 0
        assert await page.evaluate(draft) is None
        kept = await row.locator("form[data-work-message]").evaluate(
            "f => Object.keys(f).filter(k => String(f[k]).includes('Use main'))"
        )
        assert kept == []

        # A question box answered in a row says so: the receipt is not hidden as an empty box.
        template = app.state.templates.env.get_template("partials/pending_interaction.html")
        receipt = template.render(scoped=True, interaction=None, session_key=worker, advice=None)
        await row.locator("[data-fr-panel]").evaluate(
            "(el, html) => el.insertAdjacentHTML('beforeend', html)", receipt
        )
        assert await row.locator("[data-fr-answered]").is_visible()
        await row.locator("a.fr-body").click()
        await page.wait_for_function("!document.querySelector('[data-fr-panel]')")
        # Answered here and then dropped, the greyed card says so on the line a reader sees
        # (#5349 review r-2be505f43271): the label is read where the CSS draws it.
        assert await row.get_attribute("data-fr-did") == "Answered"
        app.state.app_state.open_questions.pop(worker)
        _attention(app)
        await app.state.work_overview.refresh()
        await page.wait_for_function(gone, arg=WORK.work_id)
        assert await row.evaluate(age) == '"✓ Answered"'
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phone_steps_back_from_a_linked_chat_to_the_front_page(tmp_path):
    """#2878: a chat a phone opens from outside the deck (a notification, a shared link)
    steps back to the front page (#6040: a Work it is opened from comes first)."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    worker = _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI",
                  cwd=tmp_path, thinking=True)
    second = _add(app, "claude_code:test:second", WORK, title="Second chat", cwd=tmp_path)
    await app.state.work_overview.refresh()
    chat_path = app.state.app_state.sessions[worker].detail_path
    work_path = work_href(WORK.work_id)
    second_path = app.state.app_state.sessions[second].detail_path
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + chat_path)
        await page.wait_for_function(
            "document.body.classList.contains('mobile-session-stack-ready')"
        )
        await page.locator("a.back").click()
        await page.wait_for_function(
            "location.pathname === '/' && !!document.querySelector('[data-work-id] a.fr-body')"
            " && !document.querySelector('.session-detail')"
        )
        assert not await page.locator("body.work-page").count()
        await page.close()

        # A Work opened from its own link, then its other chat: that one comes full, over the
        # same Work, Back from it is the Work with the first, and a Work linked straight in
        # steps back to the front page.
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + work_path)
        await _phone_shows(page, work_path)
        first = await page.evaluate("location.pathname")
        state = app.state.app_state
        chats = [state.chat_identity_key(key) for key in (worker, second)]
        async with page.expect_response(
            lambda r: r.url.endswith("/api/presence")
            and r.request.post_data_json["leg"] == second
        ):
            await page.evaluate("path => AgentDeckSessionNavigation.open(path)", second_path)
        assert [state.viewing("unrelated", chat) for chat in chats] == [False, True]
        await page.wait_for_function(
            "([key, first]) => location.pathname !== first && document.querySelector("
            "'.session-layout > .session-detail')?.dataset.sessionKey === key",
            arg=[second, first],
        )
        assert await page.locator(".session-layout").get_attribute("data-dock") == "full"
        assert await page.locator(".phone-work").count() == 1
        async with page.expect_response(
            lambda r: r.url.endswith("/api/presence")
            and r.request.post_data_json["leg"] == worker
        ):
            await page.go_back()
        assert [state.viewing("unrelated", chat) for chat in chats] == [True, False]
        assert state.viewing(WORK.work_id, "unrelated")  # the two are one page (#6187)
        await _phone_shows(page, work_path)
        assert await page.locator("a.back").is_visible()
        await page.go_back()
        await page.wait_for_function(
            "location.pathname === '/' && !!document.querySelector('[data-work-id] a.fr-body')"
            " && !document.querySelector('.session-detail')"
            " && !document.querySelector('body.work-page')"
            " && document.readyState === 'complete'"
        )
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_house_skips_the_work_beneath_a_phones_chat(tmp_path):
    """#2876: the house is the front page: it closes a phone's chat in place, whether the
    chat came from a row or from a link, and leaves no Work beneath."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    worker = _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI",
                  cwd=tmp_path, thinking=True)
    await app.state.work_overview.refresh()
    chat_path = app.state.app_state.sessions[worker].detail_path
    work_path = work_href(WORK.work_id)
    opens = re.search(
        r'data-open-chat="([^"]+)"', _client(app).get(work_path).text
    ).group(1)
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        await page.evaluate("window.__samePage = true")
        await page.locator(f'[data-work-id="{WORK.work_id}"] a.fr-body').first.click()
        await page.wait_for_function(
            "path => location.pathname === path"
            " && document.body.classList.contains('mobile-session-stack-ready')",
            arg=opens,
        )
        house = page.locator("header.topbar a.brand")
        assert await house.is_visible()
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-2876-chat.png"))
        await house.click()
        await page.wait_for_function(
            "location.pathname === '/'"
            " && document.body.classList.contains('mobile-list-open')"
        )
        assert await page.evaluate("window.__samePage") is True
        assert not await page.locator("body.work-page").count()
        if screenshot_dir:
            await page.screenshot(path=str(Path(screenshot_dir) / "issue-2876-house-to-front.png"))
        # Back does nothing there: neither the chat nor the Work beneath it comes back.
        await page.go_back()
        await page.wait_for_timeout(200)
        await page.wait_for_function(
            "location.pathname === '/' && document.body.classList.contains('mobile-list-open')"
        )
        assert await page.evaluate("window.__samePage") is True
        # The list takes taps, and the chat beneath it takes none (#6199): the row opens again.
        layers = "['.session-sidebar', '.session-detail'].map(s => document.querySelector(s).inert)"
        assert await page.evaluate(layers) == [False, True]
        await page.locator(f'[data-work-id="{WORK.work_id}"] a.fr-body').first.click(timeout=5000)
        await page.wait_for_function(
            "path => location.pathname === path"
            " && !document.body.classList.contains('mobile-list-open')",
            arg=opens,
        )
        assert await page.evaluate(layers) == [True, False]
        # A box left open closes with the chat, or it would cover the list (#6199): one in the
        # chat, and one on the page itself, where the screenshot viewer is.
        await page.evaluate("['.session-detail', 'body'].forEach(place => document"
                            ".querySelector(place).appendChild(document.createElement('dialog'))"
                            ".showModal())")
        assert await page.locator("dialog[open]").count() == 2
        await page.go_back()
        await page.wait_for_function(
            "location.pathname === '/' && document.body.classList.contains('mobile-list-open')"
        )
        assert not await page.locator("dialog[open]").count()
        assert await page.evaluate(layers) == [False, True]
        await page.close()

        # A chat opened from a link has the same entries beneath it.
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + chat_path)
        await page.wait_for_function(
            "document.body.classList.contains('mobile-session-stack-ready')"
        )
        await page.locator("header.topbar a.brand").click()
        await page.wait_for_function(
            "location.pathname === '/' && !!document.querySelector('[data-work-id] a.fr-body')"
            " && !document.querySelector('.session-detail')"
        )
        assert not await page.locator("body.work-page").count()
        await browser.close()


# --- the Work's diff (#2379) ------------------------------------------------------------------


def _work_with_a_checkout(tmp_path):
    from test_web import _checkout_with_a_change

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK, title="Worker chat",
         cwd=_checkout_with_a_change(tmp_path))
    return app


def _diff_url(work: WorkRef = WORK) -> str:
    return "/partials" + work_href(work.work_id) + "/diff"


@pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")
def test_the_work_page_opens_its_diff_without_a_chat(tmp_path):
    """#2379: the Work page reaches the Work's diff directly. The fold is shut, reads nothing
    until opened, and the fragment is the chat's diff over the Work's own checkouts."""
    client = _client(_work_with_a_checkout(tmp_path))
    html = client.get(work_href(WORK.work_id)).text

    fold = re.search(r'<details[^>]*id="work-diff"[^>]*>', html)
    assert fold is not None and " open" not in fold.group(0)
    assert f'hx-get="{_diff_url()}"' in fold.group(0)
    assert 'hx-trigger="toggle[this.open]"' in fold.group(0)
    # Last on the page, outside every swapped section.
    assert html.index('id="work-sec-resolution"') < html.index('id="work-diff"')
    assert "greeting.txt" not in html

    fragment = client.get(_diff_url())
    assert fragment.status_code == 200
    assert "greeting.txt" in fragment.text and "notes.md" in fragment.text
    assert "agent/issue-1114" in fragment.text and "vs master" in fragment.text
    assert '<div class="diff-line diff-add">+deck</div>' in fragment.text


def test_a_work_with_no_checkout_here_says_so_in_its_diff(tmp_path):
    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK, title="Worker chat")
    client = _client(app)

    # The fold is always there (#5785): asking git for a checkout is left until it opens.
    assert 'id="work-diff"' in client.get(work_href(WORK.work_id)).text
    # Opened, it says why rather than showing an empty pane.
    fragment = client.get(_diff_url())
    assert fragment.status_code == 200
    assert "No checkout of this Work is on this host" in fragment.text
    assert client.get("/partials/works/not-a-work/diff").status_code == 404
    assert client.get(_diff_url(WorkRef("eerovil/agentdeck", 1))).status_code == 404


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")
async def test_opening_the_works_diff_fold_shows_the_change(tmp_path):
    from conftest import async_playwright
    from test_web import _live_server

    app = _work_with_a_checkout(tmp_path)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        requests: list[str] = []
        page.on("request", lambda request: requests.append(request.url))
        await page.goto(base + work_href(WORK.work_id) + "#work")
        fold = page.locator("#work-diff")
        await fold.wait_for()
        assert not [url for url in requests if url.endswith("/diff")]

        await fold.locator(":scope > summary").click()
        await fold.locator(".diff-file .diff-path", has_text="greeting.txt").wait_for(
            timeout=15000
        )
        assert await fold.locator(".diff-line.diff-add", has_text="+deck").count() == 1
        # A live update of the Work (#3228) leaves the diff being read where it is: the
        # rename shows in the status heading, and the fold stays open on its file.
        app.state.control_db.set_work_title(WORK.work_id, "Renamed while reading")
        await app.state.work_overview.refresh()  # as the rename route does
        await page.locator("#work-sec-status .wd-title", has_text="Renamed while reading").wait_for(
            timeout=15000
        )
        assert await fold.evaluate("el => el.open")
        assert await fold.locator(".diff-path", has_text="greeting.txt").count() == 1
        await browser.close()


def test_each_checkout_is_diffed_against_its_own_pull_request():
    """#2379 review: a repository can hold several worktrees and pull requests, so a checkout
    takes the pull request whose head is its branch, and a guess only when it cannot be wrong."""
    from agentdeck.web.work_view import work_checkouts
    from agentdeck.work_workspace import PathObservation, WorktreeObservation

    def tree(path: str, branch: str = "") -> WorktreeObservation:
        seen = PathObservation(path, exists=True, toplevel=path, branch=branch)
        return WorktreeObservation(path, True, seen, ())

    def pull(number: int, head: str, base: str = "master") -> WorkPullRequest:
        return WorkPullRequest("eerovil/agentdeck", number, f"https://x/{number}",
                               head_branch=head, base_branch=base)

    def pairs(worktrees, pulls):
        workspace = WorkWorkspace(
            work_id=WORK.work_id,
            repositories=(WorkRepositoryContext(
                repository="eerovil/agentdeck", roles=(RepositoryRole.SOURCE,),
                worktrees=tuple(worktrees), pull_requests=tuple(pulls)),),
        )
        return {path: p.number if p else None for path, p in work_checkouts(workspace)}

    two = [pull(1, "agent/a", "master"), pull(2, "agent/b", "release")]
    assert pairs([tree("/a", "agent/a"), tree("/b", "agent/b"), tree("/c", "other")], two) == {
        "/a": 1, "/b": 2, "/c": None,
    }
    # Unknown branch beside two pull requests: ambiguous, so none.
    assert pairs([tree("/d")], two) == {"/d": None}
    # One pull request: a detached checkout takes it, a checkout on another branch does not.
    one = [pull(3, "agent/c")]
    assert pairs([tree("/d"), tree("/e", "agent/x"), tree("/f", "agent/c")], one) == {
        "/d": 3, "/e": None, "/f": 3,
    }
    # A pull request with no known base is not something to diff against.
    assert pairs([tree("/g", "agent/g")], [pull(4, "agent/g", "")]) == {"/g": None}


@pytest.mark.asyncio
async def test_the_work_cards_tell_the_live_window_which_chats_to_keep(tmp_path):
    """#2841: a Work still going keeps its chats live whatever their age; a finished
    Work's chats are let go. Registered chats count even when the deck holds none of
    them, so a Work going again finds its chats."""
    from agentdeck.live_window import LiveWindow

    app = _app(tmp_path, board=_board())
    state = app.state.app_state
    state.live_window = LiveWindow(7)
    going = _add(app, "claude_code:test:going", WORK, title="Still going")
    done = _add(app, "claude_code:test:done", OTHER, title="Shipped")
    # A chat registered to the open Work that the deck no longer holds.
    state.set_issues("claude_code:test:let-go", (IssueRef(WORK.repository, WORK.number),))
    _closed(app, {OTHER.number: NOW - timedelta(hours=1)})

    scans: list[str] = []

    async def scan_now(account_key):
        scans.append(account_key)
        return True

    app.state.collector.scan_now = scan_now
    await _overview(app)
    await asyncio.sleep(0)

    assert {going, "claude_code:test:let-go"} <= state.live_window.pinned
    assert done in state.live_window.finished
    assert done not in state.live_window.pinned
    # The registered chat the deck does not hold is asked for once, not on every rebuild.
    assert scans == ["claude_code:test"]
    await _overview(app)
    await asyncio.sleep(0)
    assert scans == ["claude_code:test"]

    # #3189: the next scan lets the finished Work's chat go, and the Work stays built and
    # its chat stays let go, scan after scan, instead of flipping with each one.
    for _ in range(2):
        account = [s for s in state.sessions.values() if s.account_key == "claude_code:test"]
        state.replace_account_sessions("claude_code:test", [*account, _session(done)])
        assert done not in state.sessions
        overview = await _overview(app)
        assert _card_of(overview, OTHER).work_id in {
            row.card.work_id for row in overview.front.finished
        }
        assert done in state.live_window.finished

    # #3229: the all-works list keeps it under Recent too, and opening its page loads the
    # chat the window let go, so the page has a chat to open and to message.
    from agentdeck import live_chats

    live_chats._failed.clear()
    loaded: list[tuple[str, set[str]]] = []

    async def load_sessions(account_key, session_ids):
        loaded.append((account_key, set(session_ids)))
        state.update_session(_session(done))
        return True

    app.state.collector.load_sessions = load_sessions
    # A chat that joined only through a Run of the Work, and whose transcript is gone.
    state.bind_session_run("claude_code:test:ran", OTHER.work_id, "gen-1")
    client = _client(app)
    assert f'data-work-id="{OTHER.work_id}"' in client.get("/works").text
    page = client.get(work_href(OTHER.work_id))
    assert loaded == [("claude_code:test", {"done", "ran"})]
    assert f'data-open-chat-key="{done}"' in page.text
    client.get(work_href(OTHER.work_id))
    assert len(loaded) == 1, "one held, the other just failed: no second load"

    # One that finished long ago but that its chat carried on in since is shown by that
    # chat's activity, so its chat is kept, like a Work still going.
    _closed(app, {OTHER.number: NOW - timedelta(days=10)})
    for _ in range(2):
        await _overview(app)
        assert done in state.live_window.pinned
        account = [s for s in state.sessions.values() if s.account_key == "claude_code:test"]
        state.replace_account_sessions("claude_code:test", [*account, _session(done)])
        assert done in state.sessions
        overview = await _overview(app)
        assert OTHER.work_id in {row.card.work_id for row in overview.front.finished}


def _tree_app(tmp_path):
    """A map issue #40 with one sub-issue #50, neither with an agent (#3622)."""
    api = "https://api.github.com/repos/eerovil/agentdeck/issues/{}"
    records = {
        40: {"title": "The map", "state": "open", "is_pr": False,
             "subIssues": {"total": 1, "completed": 0}},
        50: {"title": "A ticket", "state": "open", "is_pr": False, "parent": api.format(40)},
    }
    app = _app(tmp_path)
    app.state.issues.cached_issues = lambda refs: {
        (repository, number): records[number] for repository, number in refs if number in records
    }

    async def unchanged(_refs):
        return False

    async def listed(repository, number):
        return ({"repository": "eerovil/agentdeck", "number": 50, "title": "A ticket",
                 "state": "open"},) if number == 40 else ()

    app.state.issues.refresh_stale_issue_records = unchanged
    app.state.issues.sub_issues = listed
    return app


def test_a_sub_issue_and_its_parent_open_as_works_with_no_agent(tmp_path):
    """#3622: the parent's page lists its sub-issues and each opens, a never-started one
    included (it is reached only from its parent's page), and it says what it is part of.
    Its arrow links to the parent's Work, the parent's to `/` (#3691)."""
    parent, child = WorkRef("eerovil/agentdeck", 40), WorkRef("eerovil/agentdeck", 50)
    client = _client(_tree_app(tmp_path))

    page = client.get(work_href(parent.work_id))
    assert page.status_code == 200
    assert f'data-work-tree-child="{child.work_id}"' in page.text and "A ticket" in page.text
    assert '<a class="back" href="/"' in page.text and "data-parent-work" not in page.text
    ticket = client.get(work_href(child.work_id))
    assert ticket.status_code == 200 and "The map" in ticket.text
    # The line on top names the epic, and folds its parts once their list is held (#6187).
    assert 'class="wd-epic-only"' in ticket.text and "0/1 issue closed" in ticket.text
    assert "Part of" not in ticket.text
    parent_href = work_href(parent.work_id)
    assert f'<a class="back" href="{parent_href}" aria-label="back to #40">' in ticket.text
    assert f'data-parent-work="{parent_href}"' in ticket.text


@pytest.mark.browser
@pytest.mark.asyncio
async def test_back_from_a_sub_issues_work_is_its_parents_work(tmp_path):
    """#3691: on a desktop, a sub-issue's Work steps back to its parent's Work, then the front
    page. (A phone goes to the page before, whatever it was: #6040, the routes below.)"""
    from conftest import async_playwright
    from test_web import _live_server

    app = _tree_app(tmp_path)
    parent_path = work_href(WorkRef("eerovil/agentdeck", 40).work_id)
    child_path = work_href(WorkRef("eerovil/agentdeck", 50).work_id)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        # A desktop: the Work opens beside the front page, and Back walks the same way.
        page = await browser.new_page(viewport={"width": 1400, "height": 900},
                                      service_workers="block")
        await page.goto(base + child_path)
        await page.wait_for_function(
            "path => document.querySelector('.front-columns > .work-column')"
            "?.dataset.workPath === path",
            arg=child_path,
        )
        await page.go_back()
        await page.wait_for_function(
            "path => location.pathname === path && document.querySelector("
            "'.front-columns > .work-column')?.dataset.workPath === path",
            arg=parent_path,
        )
        await page.go_back()
        await page.wait_for_function("location.pathname === '/'")
        await browser.close()


# --- a phone's Back (#6040) --------------------------------------------------------------------


# A Work with a chat shows as that chat's page, docked over the Work, at any size (#6187, #6337).
_PHONE_SHOWS = """path => {
    const dock = document.querySelector('.session-layout[data-dock]'),
      docked = path.startsWith('/works/') && dock
        && !document.body.classList.contains('mobile-list-open')
        && !!dock.querySelector(`.phone-work .work-main[data-work-id="${
          decodeURIComponent(path.slice(7))}"]`);
    return (docked || location.pathname + location.search === path)
    && document.readyState === 'complete' && !!history.state
    && typeof history.state.agentdeckDepth === 'number'
    && (docked || /^\\/(chats|sessions)\\/./.test(path)
      ? document.body.classList.contains('mobile-session-stack-ready')
        && !document.body.classList.contains('mobile-list-open')
      : path !== '/' ? !!document.querySelector('main')
        && (!document.querySelector('.session-detail')
          || document.body.classList.contains('mobile-list-open'))
      : document.body.classList.contains('front-page')
        && history.state.agentdeckFront === 'hold'
        && (!document.querySelector('.session-detail')
          || document.body.classList.contains('mobile-list-open')))}"""


async def _phone_shows(page, path):
    from playwright.async_api import Error

    try:
        await page.wait_for_function(_PHONE_SHOWS, arg=path, timeout=10000)
    except Error as error:
        raise AssertionError(f"expected {path}, at {page.url}") from error


async def _phone_link(page, path):
    """A tap on a link to ``path`` in the page's text."""
    await page.evaluate("""path => { const a = document.createElement('a'); a.href = path;
        document.querySelector('.session-detail, main').append(a); a.click(); }""", path)
    await _phone_shows(page, path)


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["back", "arrow"])
async def test_a_phones_back_goes_to_the_page_before(tmp_path, how):
    """#6040: on a phone, Back and ← go to the page shown before, whatever it was; a page a
    notification opened has the front page beneath it; and no step returns to a page left."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    chat, manual = "/sessions/claude_code:test:worker", "/sessions/claude_code:test:manual"
    work, other = work_href(WORK.work_id), work_href(OTHER.work_id)
    listed = "/works?project=agentdeck"
    # Each route is opened by a link per page; the first page is loaded, and then every step
    # back must show the page before it, down to the front page.
    routes = {
        "inbox to a chat": ["/", "/inbox", chat],
        "inbox to a Work": ["/", "/inbox", work],
        "a filtered list": ["/", listed, work],
        "a chat to another chat and Work": ["/", chat, manual, other],
        # A chat with no Work in between: the first pair is a page of its own again (#6231).
        "a chat, one with no Work, the chat": ["/", chat, manual, chat],
        "a chat, one with no Work, its Work": ["/", chat, manual, work],
        "Work to Work to a chat": ["/", work, other, manual],
        "settings to accounts": ["/", chat, "/settings", "/accounts"],
        # Loaded with nothing beneath, as a notification does.
        "a chat opened cold": [chat],
        "a Work opened cold": [work, other],
        "the inbox opened cold": ["/inbox", chat],
        "settings opened cold": ["/settings"],
    }

    async def walk(browser, base, name, pages):
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        try:
            await page.goto(base + pages[0])
            await _phone_shows(page, pages[0])
            for path in pages[1:]:
                await _phone_link(page, path)
            beneath = pages[:-1] if pages[0] == "/" else ["/", *pages[:-1]]
            for path in reversed(beneath):
                if how == "back":
                    await page.go_back()
                else:
                    await page.locator("a.back").first.click()
                await _phone_shows(page, path)
            # On the front page Back goes nowhere, however it was reached.
            await page.go_back()
            await page.wait_for_timeout(200)
            await _phone_shows(page, "/")
        except AssertionError as error:
            raise AssertionError(f"{name}: {error}") from error
        finally:
            await page.close()

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for name, pages in routes.items():
            await walk(browser, base, name, pages)
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["back", "arrow"])
async def test_a_phones_back_from_a_sub_issues_work_is_the_page_before(tmp_path, how):
    """#6040: on a phone, a sub-issue's Work steps back to where it was opened from, not to
    its parent's Work (#3691), though its ← still links there."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _tree_app(tmp_path)
    parent = work_href(WorkRef("eerovil/agentdeck", 40).work_id)
    child = work_href(WorkRef("eerovil/agentdeck", 50).work_id)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for pages in (["/", child], ["/", parent, child], [child]):
            page = await browser.new_page(viewport={"width": 390, "height": 844},
                                          service_workers="block")
            await page.goto(base + pages[0])
            await _phone_shows(page, pages[0])
            for path in pages[1:]:
                await _phone_link(page, path)
            assert await page.locator("a.back").first.get_attribute("href") == parent
            for path in reversed(pages[:-1] or ["/"]):
                if how == "back":
                    await page.go_back()
                else:
                    await page.locator("a.back").first.click()
                await _phone_shows(page, path)
            await page.close()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phones_swipe_to_the_right_goes_up_a_level(tmp_path):
    """#6178: on a phone a swipe to the right leads from a chat or a Work to the front page,
    whatever page came before; Back stays the page before (#6040). A chat and its Work are one
    page, so the swipe makes no stop at the Work (#6231)."""
    from conftest import async_playwright
    from test_chats_front import _finger
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    chat, manual = "/sessions/claude_code:test:worker", "/sessions/claude_code:test:manual"
    work = work_href(WORK.work_id)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()

        agent_of = await browser.new_page()
        browser_agent = await agent_of.evaluate("navigator.userAgent")
        await agent_of.close()

        async def opened(pages, agent="", **size):
            context = await browser.new_context(
                viewport={"width": 390, "height": 844, **size}, has_touch=True,
                service_workers="block", user_agent=browser_agent + agent,
            )
            page = await context.new_page()
            await page.goto(base + pages[0])
            if not size:
                await _phone_shows(page, pages[0])
                for path in pages[1:]:
                    await _phone_link(page, path)
            _, swipe = await _finger(page)
            return page, swipe

        def shown(page):
            return page.locator(
                "main.work-main" if "/works/" in page.url else ".session-detail").first

        async def up(page, swipe, *xs, **how):
            await swipe(shown(page), *(xs or (100, 140, 200, 260)), **how)

        # Up to the front page, whatever lies beneath, without piling up entries when the
        # page up is already there.
        for pages in (["/", chat], ["/", "/inbox", chat], [chat], ["/", work, manual],
                      ["/", work, "/", chat], [work, "/", chat]):
            page, swipe = await opened(pages)
            entries = await page.evaluate("history.length")
            assert await page.locator(".session-layout").get_attribute("data-dock") == (
                "full" if pages[-1] == chat else None)
            await up(page, swipe)
            await _phone_shows(page, "/")
            assert await page.locator(".swipe-up").count() == 0
            assert await page.evaluate("history.length") <= entries + 1, pages
            await page.context.close()

        # From the very edge too, where the Android app has no Back swipe of its own, and
        # sampled as only a start and an end.
        page, swipe = await opened(["/", "/inbox", chat])
        await up(page, swipe, 5, 260)
        await _phone_shows(page, "/")
        await page.context.close()
        # As a hand moves: many small steps, enough for Chrome to take the finger for a pan. On
        # the full chat, on the Work above it, on the page's top bar; and in the app, where
        # nothing else has a Back at the edge, on a code block too.
        slow = range(5, 240, 15)
        for app_name in ("", " AgentDeckApp/1"):
            page, swipe = await opened(["/", chat], agent=app_name)
            work_part, bar = page.locator(".phone-work"), page.locator(".topbar-row")
            if app_name:
                await shown(page).evaluate("""d => { const box = document.createElement('pre');
                    box.id = 'edge'; box.style.cssText = 'overflow-x:auto;position:fixed;'
                      + 'top:300px;left:0;width:380px;height:80px;z-index:9';
                    box.textContent = 'x'; d.append(box); }""")
            for size, part in (("full", page.locator("#edge") if app_name else shown(page)),
                               ("half", work_part), ("full", bar), ("half", bar)):
                await page.evaluate("size => window.AgentDeckWorkDock.resize(size)", size)
                await page.wait_for_function("document.getAnimations().length === 0")
                await swipe(part, *slow)
                await _phone_shows(page, "/")
                await _phone_link(page, chat)
            await page.context.close()
        page, swipe = await opened(["/", chat])
        # And from the empty part below a short Work.
        await page.goto(base + work)
        await _phone_shows(page, work)
        assert await page.evaluate("!document.elementFromPoint(100, 834).closest('.work-main')")
        await swipe(shown(page), 100, 140, 200, 260, y=834)
        await _phone_shows(page, "/")
        # And on a code block with nothing to scroll, where Chrome starts a pan of its own.
        for path in (chat, work):
            await page.goto(base + path)
            await _phone_shows(page, path)
            await shown(page).evaluate("""d => { const box = document.createElement('pre');
                box.id = 'short'; box.style.cssText = 'overflow-x:auto;position:fixed;top:300px;'
                  + 'left:0;width:380px;height:80px;z-index:9';
                box.textContent = 'x'; d.append(box); }""")
            await swipe(page.locator("#short"), 100, 140, 200, 260)
            await _phone_shows(page, "/")
        # An open panel of the top bar keeps the finger.
        await page.goto(base + work)
        await _phone_shows(page, work)
        await page.evaluate("""() => { const box = document.createElement('details');
            box.id = 'panel'; box.open = true; box.innerHTML = '<summary>x</summary><p>y</p>';
            box.style.cssText = 'position:fixed;top:300px;left:0;width:380px;height:80px;'
              + 'z-index:99';
            document.querySelector('.topbar').append(box); }""")
        await swipe(page.locator("#panel"), 100, 140, 200, 260)
        await page.wait_for_timeout(300)
        await _phone_shows(page, work)
        assert await page.locator(".swipe-up").count() == 0
        await page.context.close()

        # A chat in no Work has the front page above it, and one opened in place closes to it.
        page, swipe = await opened(["/", manual])
        await up(page, swipe)
        await _phone_shows(page, "/")
        await page.locator(f'[data-work-id="{WORK.work_id}"] a.fr-body').first.click()
        await page.wait_for_url("**/chats/*")
        chat = urlsplit(page.url).path
        # A row opens the chat full over its Work (#6187, #6337); the swipe from there leads
        # to the front page beneath it, and Forward finds the chat again.
        await _phone_shows(page, work)
        layout = page.locator(".session-layout")
        assert await layout.get_attribute("data-dock") == "full"
        entries = await page.evaluate("history.length")
        await up(page, swipe)
        await _phone_shows(page, "/")
        assert await page.evaluate("history.length") == entries
        # Forward loads the chat anew, and its arrival lets go of a finger already down.
        await page.evaluate("""() => { document.addEventListener('agentdeck:session-navigation',
            () => { window.__arrived = true; }, {once: true}); }""")
        await page.go_forward()
        await page.wait_for_function("window.__arrived")
        await _phone_shows(page, chat)
        await page.wait_for_function("document.getAnimations().length === 0")

        # The label says where letting go leads, and lights up once it will.
        label = page.locator(".swipe-up")
        await up(page, swipe, 100, 130, 160, lift=False)
        assert await label.text_content() == "↑ Front page"
        assert "ready" not in await label.get_attribute("class")
        await up(page, swipe, 100, 140, 200, 260, lift=False)
        assert "ready" in await label.get_attribute("class")
        assert await label.evaluate("el => el.getBoundingClientRect().left") == 0
        # The phone or Chrome took the finger for its own Back: the label lets go. The finger
        # above is lifted first, pulled back, or this would go on from where that one began.
        await up(page, swipe, 100, 200, 260, 200)
        assert await label.count() == 0
        await up(page, swipe, 5, 100, 200, 260, lift=False)
        assert await label.count() == 1
        await page.evaluate("document.dispatchEvent(new PointerEvent('pointercancel'))")
        assert await label.count() == 0
        # Pulled back, short, vertical, or to the left (the diff's own).
        await up(page, swipe, 100, 200, 260, 200)
        await up(page, swipe, 100, 130, 160)
        await up(page, swipe, 100, 140, 200, 260, down=-60)
        # A thing that scrolls sideways keeps the finger, and so does an open panel.
        await shown(page).evaluate("""d => { const box = document.createElement('pre');
            box.id = 'wide'; box.style.cssText = 'overflow-x:auto;position:fixed;top:300px;'
              + 'left:0;width:380px;height:80px;z-index:9';
            box.innerHTML = '<div style="width:2000px">x</div>'; d.append(box); }""")
        await swipe(page.locator("#wide"), 100, 140, 200, 260)
        await page.evaluate("""() => { document.getElementById('wide').remove();
            document.getElementById('chat-more').showPopover(); }""")
        await up(page, swipe)
        await page.wait_for_timeout(300)
        await _phone_shows(page, chat)
        assert await label.count() == 0
        await page.evaluate("document.getElementById('chat-more').hidePopover()")
        await up(page, swipe, 300, 250, 180, 120)
        await page.wait_for_function("document.body.classList.contains('diff-open')")
        await page.context.close()

        # A second finger drops it, and lost browser data still leads up.
        page, swipe = await opened(["/", chat])
        await shown(page).evaluate("""el => {
            const at = (id, x) => new Touch({identifier: id, target: el, clientX: x, clientY: 300});
            const fire = (type, touches) => el.dispatchEvent(new TouchEvent(type,
              {bubbles: true, touches, changedTouches: [at(1, 260)]}));
            fire('touchstart', [at(1, 100)]); fire('touchmove', [at(1, 260)]);
            fire('touchmove', [at(1, 260), at(2, 300)]); fire('touchend', []); }""")
        await page.wait_for_timeout(200)
        await _phone_shows(page, chat)
        await page.evaluate("sessionStorage.clear(); history.replaceState(null, '')")
        await up(page, swipe)
        await _phone_shows(page, "/")
        await page.context.close()

        # The Inbox and the Works list share the Work page's frame, not its swipe.
        for path in ("/inbox", "/works"):
            page, swipe = await opened(["/", path])
            await swipe(page.locator("main.work-main").first, 100, 140, 200, 260)
            await page.wait_for_timeout(300)
            await _phone_shows(page, path)
            assert await page.locator(".swipe-up").count() == 0
            await page.context.close()

        # A desktop has no such swipe.
        page, swipe = await opened([work], width=1300)
        await swipe(page.locator("main.work-main").first, 700, 760, 820, 900)
        await page.wait_for_timeout(300)
        assert page.url == base + work
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phones_back_does_nothing_on_the_front_page(tmp_path):
    """#6040: Back on the front page with no filter on leaves it as it is, scroll and typed
    text included, and adds no steps; a row still opens its chat and Back returns once.
    The house reaches the front page past a chat opened from another. A reload, a
    notification over an open chat and an entry with no number keep Back on a real page."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _browser_app(tmp_path)
    await app.state.work_overview.refresh()
    chat, manual = "/sessions/claude_code:test:worker", "/sessions/claude_code:test:manual"
    work = work_href(WORK.work_id)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 500},
                                      service_workers="block")
        await page.goto(base + "/")
        await _phone_shows(page, "/")
        await page.evaluate("""() => { window.__same = true;
            const box = document.createElement('textarea'); box.id = 'typed';
            document.querySelector('main').append(box); box.value = 'half a thought';
            const tall = document.createElement('div'); tall.style.height = '2000px';
            document.querySelector('main').append(tall); scrollTo(0, 120); }""")
        as_left = "() => [window.__same, document.getElementById('typed')?.value, scrollY]"
        entries = await page.evaluate("history.length")
        for _ in range(3):
            await page.go_back()
            await page.wait_for_timeout(200)
            await _phone_shows(page, "/")
            assert await page.evaluate(as_left) == [True, "half a thought", 120]
        assert await page.evaluate("history.length") == entries
        # But it clears what narrows the list: the search and the project tabs (#6080).
        await page.evaluate("""() => { document.querySelector('[data-find-open]').click();
            const box = document.getElementById('front-find-input'); box.value = 'no such work';
            box.dispatchEvent(new Event('input', {bubbles: true}));
            localStorage.setItem('agentdeck-front-hidden-projects', '{"agentdeck": true}');
            AgentDeckFront.apply(); }""")
        row = page.locator(f'[data-work-id="{WORK.work_id}"] a.fr-body').first
        assert not await row.is_visible()
        await page.go_back()
        await _phone_shows(page, "/")
        await row.wait_for(state="visible")
        assert not await page.locator("#front-find").is_visible()
        assert await page.evaluate(
            "localStorage.getItem('agentdeck-front-hidden-projects')") == "{}"

        await row.click()
        await page.wait_for_function(
            "!!document.querySelector('.session-detail') && location.pathname !== '/'")
        await page.go_back()
        await _phone_shows(page, "/")
        await page.go_back()
        await page.wait_for_timeout(200)
        await _phone_shows(page, "/")
        assert (await page.evaluate(as_left))[:2] == [True, "half a thought"]

        # The house, from a chat opened from another chat, and from a Work.
        for pages in ((chat, manual), (chat, work), (work, manual)):
            for path in pages:
                await _phone_link(page, path)
            await page.locator("header.topbar a.brand").click()
            await _phone_shows(page, "/")
            await page.go_back()
            await page.wait_for_timeout(200)
            await _phone_shows(page, "/")

        # ...and past the entry pocket mode leaves beneath a chat opened under it, which
        # copies the number of the chat it lay over.
        await page.evaluate("path => AgentDeckSessionNavigation.open(path)", chat)
        await _phone_shows(page, chat)
        await page.evaluate("AgentDeckPocketMode.enter()")
        await page.wait_for_function("document.documentElement.classList.contains('pocket-on')")
        await page.evaluate("path => AgentDeckSessionNavigation.open(path)", manual)
        await _phone_shows(page, manual)
        await page.evaluate("AgentDeckPocketMode.leave()")
        await page.locator("header.topbar a.brand").click()
        await _phone_shows(page, "/")
        await page.go_back()
        await page.wait_for_timeout(200)
        await _phone_shows(page, "/")

        # A notification over an open chat, then a reload there: Back is that chat still.
        await _phone_link(page, chat)
        await page.goto(base + manual)
        await _phone_shows(page, manual)
        await page.reload()
        await _phone_shows(page, manual)
        await page.go_back()
        await _phone_shows(page, chat)
        await page.locator("a.back").first.click()
        await _phone_shows(page, "/")
        await page.reload()
        await _phone_shows(page, "/")
        await page.go_back()
        await page.wait_for_timeout(200)
        await _phone_shows(page, "/")

        # An entry from before the numbers: ← is the front page.
        await _phone_link(page, "/inbox")
        await page.evaluate("history.replaceState({agentdeckMobileLayer: 'list'}, '')")
        await page.reload()
        await _phone_shows(page, "/inbox")
        await page.locator("a.back").first.click()
        await _phone_shows(page, "/")
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("front", ["chats", "classic"])
async def test_a_search_asks_for_the_work_it_means_by_itself(tmp_path, monkeypatch, front):
    """#6179: a pause or Enter asks once; typing on, closing or a failure leaves nothing."""
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck import guess_cli

    app = _app(tmp_path)
    _add(app, "claude_code:test:now", WorkRef("eerovil/agentdeck", 900), thinking=True)
    _titled(app)
    gate = asyncio.Event()
    asked, stopped = [], []

    async def runner(account, prompt, **options):
        asked.append(prompt.partition("What they wrote: ")[2].partition("\n")[0])
        try:
            await gate.wait()
        except asyncio.CancelledError:
            stopped.append(asked[-1])
            raise
        return "task"

    async def until(check):
        for _ in range(100):
            if check():
                return
            await asyncio.sleep(0.05)
        raise AssertionError((asked, stopped))

    monkeypatch.setattr(guess_cli, "run_claude", runner)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(f"{base}/?front={front}")
        await page.locator("[data-find-open]").click()
        box, smart = page.locator("#front-find-input"), page.locator("#front-smart")
        rows = page.locator(".smart-find-row")
        for number in ("#900", "ab"):
            await box.fill(number)
            await box.press("Enter")
            assert not await smart.is_visible()
        # A pause asks by itself, and Enter then asks nothing more for the same words.
        await box.fill("lost thing")
        assert "Looking" in await smart.inner_text()
        await until(lambda: asked == ["lost thing"])
        await box.press("Enter")
        # Typing on stops that call, and Enter asks for the new words at once.
        await box.fill("lost thing task")
        await until(lambda: stopped == ["lost thing"])
        await box.press("Enter")
        await until(lambda: asked == ["lost thing", "lost thing task"])
        gate.set()
        # No title has all the words: the answer is open.
        await rows.first.wait_for(state="visible")
        href = work_href("github_issue:eerovil/agentdeck#900")
        assert await rows.first.get_attribute("href") == href
        assert await page.evaluate("() => document.documentElement.scrollWidth") == 390
        # A title matches: the answer is one folded line and its row stays where it was.
        await box.fill("agentdeck")
        row = page.locator('article[data-work-id$="#900"]').first
        await row.wait_for(state="visible")
        await page.locator("[data-older-none]").wait_for()
        before = await row.bounding_box()
        await smart.locator("summary").wait_for()
        assert not await rows.first.is_visible() and await row.bounding_box() == before
        # A failed request leaves no line behind, and closing stops a call on its way.
        await page.route("**/works/find", lambda route: route.fulfill(status=500, body="no"))
        await box.fill("agentdeck fails")
        await box.press("Enter")
        await smart.wait_for(state="hidden")
        await page.unroute("**/works/find")
        gate.clear()
        await box.fill("closed early")
        await box.press("Enter")
        await until(lambda: asked[-1] == "closed early")
        await page.keyboard.press("Escape")
        await until(lambda: stopped[-1] == "closed early")
        assert not await smart.is_visible()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_show_older_rows_survive_a_push_and_follow_the_project_tab(tmp_path):
    """#4289: the rows Show older brought stay through a live push, the next press goes on
    after them, and picking a project tab starts the list again on that project."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _app(tmp_path)
    # Something current, so the push below has a reason to redraw the front page.
    _add(app, "claude_code:test:now", WorkRef("eerovil/agentdeck", 900), thinking=True)
    _add(app, "claude_code:test:trail", WorkRef("eerovil/trailhead", 950), thinking=True)
    deck = [WorkRef("eerovil/agentdeck", n) for n in range(1, 13)]
    trail = [WorkRef("eerovil/trailhead", n) for n in range(51, 53)]
    for work in (*deck, *trail):
        _old(app, f"claude_code:test:o{work.number}", work)
    _closed(app, {work.number: NOW - timedelta(days=8, hours=work.number)
                  for work in (*deck, *trail)})
    await app.state.work_overview.refresh()
    older = "#front-older-rows [data-work-id]"
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block", has_touch=True)
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        await page.wait_for_function("() => window.__sseOpen === true")
        more = page.locator("#front-older-more")
        await more.click()
        await page.wait_for_function(f"() => document.querySelectorAll('{older}').length === 10")
        await page.evaluate(f"() => document.querySelector('{older}').__kept = 1")

        # A push redraws Recently finished; the older rows are not part of it.
        _add(app, "claude_code:test:new", WorkRef("eerovil/agentdeck", 901), thinking=True)
        await app.state.work_overview.refresh()
        await page.locator('#works [data-work-id$="#901"]').wait_for(state="attached")
        assert await page.evaluate(f"() => document.querySelector('{older}').__kept") == 1

        await more.click()
        await page.wait_for_function(f"() => document.querySelectorAll('{older}').length === 14")
        await more.wait_for(state="hidden")

        # One project: the list empties, and the next press asks for that project only.
        await page.locator('[data-project-tab="trailhead"]').click()
        await page.wait_for_function(f"() => document.querySelectorAll('{older}').length === 0")
        await more.click()
        await page.wait_for_function(f"() => document.querySelectorAll('{older}').length === 2")
        ids = await page.locator(older).evaluate_all("els => els.map(e => e.dataset.workId)")
        assert ids == [work.work_id for work in trail]

        # The search (#4624) filters the rows on the page and asks for older ones, in this tab.
        await page.evaluate("() => localStorage.setItem('agentdeck-front-collapsed', "
                            "JSON.stringify({working: true}))")
        await page.locator("[data-find-open]").click()
        box = page.locator("#front-find-input")
        # Typed letter by letter, a late answer to an earlier word never stays.
        await box.press_sequentially("trailhead#5", delay=20)
        await page.wait_for_function(f"() => document.querySelectorAll('{older}').length === 2")
        assert not await page.locator('#works [data-work-id$="#950"]').is_visible()
        await box.fill("trailhead#950")
        await page.locator('#works [data-work-id$="#950"]').wait_for(state="visible")
        await page.locator("[data-older-none]").wait_for()
        await box.fill("agentdeck#90")
        note = page.locator("#front-find-note")
        await page.locator("[data-find-all]").wait_for()
        assert await note.inner_text() == "0 current Works · 2 more in other projects"
        await page.locator("[data-find-all]").click()
        await page.locator('#works [data-work-id$="#901"]').wait_for(state="visible")

        # A pushed row that does not match stays hidden; one that does shows.
        _add(app, "claude_code:test:n2", WorkRef("eerovil/agentdeck", 902), thinking=True)
        _add(app, "claude_code:test:n3", WorkRef("eerovil/trailhead", 903), thinking=True)
        await app.state.work_overview.refresh()
        await page.locator('#works [data-work-id$="#902"]').wait_for(state="visible")
        assert not await page.locator('#works [data-work-id$="#903"]').is_visible()
        assert await page.locator(
            '[data-front-group="working"] .fr-group-count').inner_text() == "3"
        assert await box.input_value() == "agentdeck#90"
        assert await page.evaluate("() => document.documentElement.scrollWidth") == 390
        # A starred Work is a row in Starred and in its own group (#4745): counted once.
        said = await note.inner_text()
        app.state.control_db.star_work("github_issue:eerovil/agentdeck#902")
        await app.state.work_overview.refresh()
        await page.locator('#works-starred [data-work-id$="#902"]').wait_for(state="visible")
        await page.locator('#works [data-work-id$="#902"]').wait_for(state="visible")
        assert said[0] in "23" and await note.inner_text() == said
        app.state.control_db.star_work("github_issue:eerovil/agentdeck#902", starred=False)
        await app.state.work_overview.refresh()
        await page.locator('#works-starred [data-work-id$="#902"]').wait_for(state="detached")

        # A header does not fold, nor a swipe change the tab, behind the search.
        keep = ("() => ['agentdeck-front-collapsed', 'agentdeck-front-hidden-projects']"
                ".map(k => localStorage.getItem(k))")
        before = await page.evaluate(keep)
        await page.locator('[data-front-group="working"]').click()
        await page.locator('#works [data-work-id$="#901"]').evaluate("""row => {
          const at = x => new Touch({identifier: 1, target: row, clientX: x, clientY: 300});
          for (const [type, x] of [['touchstart', 300], ['touchend', 100]]) {
            row.dispatchEvent(new TouchEvent(type, {bubbles: true, changedTouches: [at(x)],
              touches: type === 'touchstart' ? [at(x)] : []}));
          }
        }""")
        assert await page.evaluate(keep) == before
        assert await box.input_value() == "agentdeck#90"

        # Closing brings everything back, the folded group folded again. Escape does it from
        # the list and the body too, where focus lands once the widening button is gone, but
        # not while it has something else to close, nor from outside the list.
        form = page.locator("#front-find")
        escape = """where => document.querySelector(where).dispatchEvent(new KeyboardEvent(
            'keydown', {key: 'Escape', bubbles: true}))"""
        await page.evaluate(escape, ".topbar")
        await page.evaluate("""() => document.body.insertAdjacentHTML(
            'beforeend', '<dialog open id="over"></dialog>')""")
        await page.evaluate(escape, "body")
        await page.evaluate("() => document.getElementById('over').remove()")
        await page.evaluate("() => { document.querySelector('main').inert = true; }")
        await page.evaluate(escape, "body")
        await page.evaluate("() => { document.querySelector('main').inert = false; }")
        assert await form.is_visible()
        await page.evaluate(escape, '[data-front-group="working"]')
        assert not await form.is_visible()
        await page.locator("[data-find-open]").click()
        await box.fill("agentdeck#90")
        await page.locator("[data-find-all]").click()
        await page.locator("[data-find-all]").wait_for(state="detached")
        await page.keyboard.press("Escape")
        assert not await form.is_visible()
        await page.locator("#front-tabs").wait_for(state="visible")
        assert not await page.locator('#works [data-work-id$="#901"]').is_visible()
        assert await page.locator(older).count() == 0
        await more.wait_for(state="visible")
        # The wider search ends with it: the tab is the one it started in.
        assert await page.locator('[data-project-tab="trailhead"]').get_attribute(
            "aria-pressed") == "true"
        # One project has no tabs: the closed search takes no line of its own (#4624).
        assert await page.evaluate("""() => {
            document.getElementById('front-tabs').hidden = true;
            return document.getElementById('front-bar').offsetHeight; }""") == 0
        box = await page.locator("[data-find-open]").bounding_box()
        assert box and box["x"] + box["width"] <= 390 and box["y"] > 0
        # It hangs beside the counts (#5324): on the page, over none, and short counts keep to
        # one line.
        overlap = """(long) => {
            const r = e => e.getBoundingClientRect();
            const list = document.getElementById('front-summary');
            const first = list.firstElementChild;
            if (long) for (let n = 0; n < 6; n++) list.append(first.cloneNode(true));
            const icons = [...document.querySelectorAll('#front-bar > .front-find-open')].map(r);
            const counts = [...document.querySelectorAll('#front-summary .fs-item')].map(r);
            const over = icons.some(i => counts.some(c => i.left < c.right && c.left < i.right
                && i.top < c.bottom && c.top < i.bottom));
            return {icons: icons.length, over, right: Math.max(...icons.map(i => i.right)),
                    lines: new Set(counts.map(c => Math.round(c.top))).size,
                    width: counts.reduce((sum, c) => sum + c.width + 14, 0)};
        }"""
        shut = await page.evaluate(overlap, False)
        assert shut["icons"] == 1 and not shut["over"] and shut["right"] <= 390
        if shut["width"] < 390 - 24 - 44:
            assert shut["lines"] == 1, shut
        # Counts long enough to wrap: they wrap clear of the icons, not under them.
        long = await page.evaluate(overlap, True)
        assert long["lines"] > 1 and not long["over"], long
        await browser.close()
