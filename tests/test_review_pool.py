"""Managed reviews share one durable dispatch decision across web and services."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from public_copy import private_feature, shipped

from agentdeck import review_cutover as cutover
from agentdeck import review_fallback
from agentdeck import review_pool as rp
from agentdeck import review_recovery as recovery
from agentdeck.config import AppConfig
from agentdeck.db import Db
from agentdeck.models import TokenTotals
from agentdeck.review_refs import ReviewBusy

ACCOUNT = "codex:test"
CODE = "owner/repo#7"
DESIGN = "design:owner/repo#3"


@pytest.fixture
def host(tmp_path):
    cfg = AppConfig()
    cfg.review.pool_account = ACCOUNT
    cfg.review.reviewer = "codex"
    cfg.chat_board.nudge_state_file = str(tmp_path / "nudges")
    cfg.history.db_path = str(tmp_path / "db")
    cfg.review.ledger_file = str(tmp_path / "ledger")
    db = Db(tmp_path / "db")
    pool = rp.Pool(db.path, ACCOUNT)
    cutover.begin(cfg.chat_board)
    yield SimpleNamespace(config=cfg, control_db=db, pool=pool)
    db.close()


def enable(host):
    host.pool.activate()
    with cutover.fence(host.config.chat_board, True) as path:
        cutover.mark(path, "active")


def prepare(host, target, head="abc", generation=""):
    pool = host.pool
    token = pool.request(target, head, generation, {})["token"]
    choice = dict(model=rp.model_for(target), managed=target, pool=ACCOUNT, preparation="one")
    pool.checkout(token, "/work", "/root")
    pool.bind(token, choice, "prompt")
    return token, choice


def reserve(host, args):
    return host.pool.reserve(*args, "/work", "prompt")


async def test_paused_queue_resumes_across_projects(host, monkeypatch, tmp_path):
    from agentdeck import work_router

    enable(host)
    targets = [CODE, "design:other/project#2"]
    heads = ["abc", "comment-55"]
    tokens = [
        host.pool.request(t, h, "", {"checkout": "/work"})["token"]
        for t, h in zip(targets, heads, strict=True)
    ]
    with host.pool.write() as c:
        c.execute("UPDATE review_pool SET seed=3000000000,paused=1,boundary=1")
        for scope in ("budget", "clock", "handoff"):
            rp.alert(c, scope, scope)
    pool = rp.Pool(host.pool.path, ACCOUNT)
    monkeypatch.setattr(recovery, "deck_chat_session_key", lambda *_: "owner")
    scheduled = []
    hooks = SimpleNamespace(exists=lambda _: False, schedule=lambda msg: scheduled.append(msg))
    state = SimpleNamespace(chat_identity_key=lambda key: key)
    router = SimpleNamespace(
        pending=work_router.PendingActions(tmp_path / "pending"),
        _design_lock=lambda _: asyncio.Lock(),
        _design=SimpleNamespace(target=AsyncMock(return_value=(None, "55", None))),
        _owner_of_issue=lambda *_: True,
    )
    service = recovery.Recovery(SimpleNamespace(pool=pool), router, state, None, hooks)
    service.deliver_retries()
    await service.deliver_designs()
    assert router.pending.entries[f"review:{CODE}@abc"]["intent"] == tokens[0]
    assert router.pending.entries[targets[1]]["astra_comment"] == "55"
    service.notify()
    assert [m.text for m in scheduled] == ["AgentDeck review notice. handoff"]
    monkeypatch.setattr(rp, "current", AsyncMock(return_value=True))
    monkeypatch.setattr("agentdeck.agent_review.astra_choice", lambda *_: dict(account=ACCOUNT))
    start = AsyncMock(return_value=(True, ""))
    for target, head, token in zip(targets, heads, tokens, strict=True):
        actual, choice = pool.plan(
            host.config, target, head, "", {}, intent=token if target == CODE else ""
        )
        assert actual == token
        pool.checkout(token, "/work", "/root")
        pool.bind(token, choice, "prompt")
        assert (
            await rp.launch(SimpleNamespace(state=host), "/work", "prompt", token, choice, start)
        )[0]
        with pool.write() as c:
            c.execute("UPDATE review_attempt SET cost=3000000000 WHERE token=?", (token,))
        pool.stopped(token)
    assert start.await_count == 2


@pytest.mark.parametrize("target", [DESIGN, CODE])
@pytest.mark.parametrize(
    "change", ["missing", "wrong", "settled", "draining", "policy", "account", "quota"]
)
async def test_replay_needs_live_pool_and_outstanding_start(host, monkeypatch, target, change):
    enable(host)
    token, choice = prepare(host, target)
    assert reserve(host, (token, choice)) == "prepared"
    with host.pool.write() as c:
        c.execute(
            {
                "quota": "SELECT 1",
                "missing": "DELETE FROM work_actions",
                "wrong": "UPDATE work_actions SET action='other'",
                "settled": "UPDATE work_actions SET outcome='done'",
                "draining": "UPDATE review_pool SET phase='draining'",
                "policy": "UPDATE review_pool SET policy='other'",
                "account": "UPDATE review_pool SET account='other'",
            }[change]
        )
    monkeypatch.setattr(rp, "current", AsyncMock(return_value=True))
    monkeypatch.setattr(rp, "matches", lambda *_: change != "quota")
    start = AsyncMock()
    assert not (
        await rp.launch(SimpleNamespace(state=host), "/work", "prompt", token, choice, start)
    )[0]
    start.assert_not_called()
    if change in ("missing", "wrong", "settled"):
        assert host.pool.get(token)["status"] == "prepared"
        assert not host.pool.settle(token, False, expected="prepared", choice=choice)
        manager = SimpleNamespace(pool=host.pool, _remove=AsyncMock())
        await recovery.restore(manager, [])
        assert host.pool.get(token)["status"] == "prepared"
        assert host.pool.rows("SELECT scope FROM review_alert")[0][0] == token
        manager._remove.assert_not_called()


@pytest.mark.parametrize("fields", [{}, {"isDraft": None}, {"isDraft": 0}, {"isDraft": True}])
async def test_prepared_replay_requires_explicit_ready_head(host, monkeypatch, fields):
    from agentdeck import agent_review, review_refs

    enable(host)
    token, choice = prepare(host, CODE)
    host.pool.bind(token, choice, "prompt", "a" * 64)
    assert reserve(host, (token, choice)) == "prepared"
    facts = dict(state="OPEN", headRefOid="abc", **fields)
    monkeypatch.setattr(agent_review, "read_pull", AsyncMock(return_value=facts))
    monkeypatch.setattr(review_refs, "target_digest", AsyncMock(return_value=("a" * 64, "")))
    monkeypatch.setattr(rp, "matches", lambda *_: True)
    start = AsyncMock()
    ok, _ = await rp.launch(SimpleNamespace(state=host), "/work", "prompt", token, choice, start)
    assert not ok and not host.control_db.review_events(CODE)
    start.assert_not_called()


async def test_crash_before_dispatch_releases_only_preparation(host):
    enable(host)
    token, choice = prepare(host, CODE)
    assert reserve(host, (token, choice)) == "prepared"
    manager = SimpleNamespace(pool=host.pool, _remove=AsyncMock())
    await recovery.restore(manager, [])
    choice2 = dict(choice, preparation="two")
    host.pool.checkout(token, "/work", "/root")
    host.pool.bind(token, choice2, "prompt")
    assert reserve(host, (token, choice2)) == "prepared"
    assert not host.pool.dispatch(token, choice)
    assert not host.pool.settle(token, False, expected="prepared", choice=choice)
    assert host.pool.dispatch(token, choice2)
    manager._write = lambda lines: None
    assert (await recovery.restore(manager, []))[0]["token"] == token
    manager._remove.assert_awaited_once()


@pytest.mark.parametrize("target", [CODE, DESIGN])
async def test_replay_and_unknown_launch(host, monkeypatch, target):
    enable(host)
    token, choice = prepare(host, target)
    app = SimpleNamespace(state=host)
    monkeypatch.setattr(rp, "current", AsyncMock(return_value=True))
    monkeypatch.setattr(rp, "matches", lambda *_: True)
    start = AsyncMock(side_effect=TimeoutError)

    async def launch():
        return await rp.launch(app, "/work", "prompt", token, choice, start)

    with pytest.raises(TimeoutError):
        await launch()
    assert await launch() == (True, "dispatching")
    start.assert_awaited_once()
    assert host.pool.settle(token, True)
    host.pool.stopped(token)
    assert host.pool.get(token)["status"] == "stopped"


async def test_competing_dispatch_and_stale_target(host, monkeypatch):
    enable(host)
    token, choice = prepare(host, CODE)
    start = AsyncMock(return_value=(True, ""))

    async def current(_, row):
        await asyncio.sleep(0)
        return row["target"] == CODE

    monkeypatch.setattr(rp, "current", current)
    monkeypatch.setattr(rp, "matches", lambda *_: True)

    async def launch(token, choice):
        return await rp.launch(SimpleNamespace(state=host), "/work", "prompt", token, choice, start)

    results = await asyncio.gather(launch(token, choice), launch(token, choice))
    assert all(ok for ok, _ in results)
    stale = prepare(host, DESIGN)
    assert not (await launch(*stale))[0]
    assert host.pool.get(stale[0])["cost"] == 0
    start.assert_awaited_once()


async def test_fence_and_interrupted_handoff(host, monkeypatch):
    from agentdeck import chat_review, review_refs

    board = host.config.chat_board
    with pytest.raises(ReviewBusy), cutover.allow(board):
        pass
    with cutover.fence(board), pytest.raises(ReviewBusy), cutover.fence(board, True):
        pass
    calls = AsyncMock(side_effect=[{"2": [[CODE, "abc"]]}, {}, {}])
    monkeypatch.setattr(cutover, "inventory", calls)
    monkeypatch.setattr(cutover, "unclaimed", AsyncMock(return_value=True))
    close = AsyncMock(return_value=False)
    monkeypatch.setattr(chat_review, "close_issue", close)
    monkeypatch.setattr(review_refs, "target_closed", AsyncMock(return_value=True))
    with pytest.raises(ReviewBusy):
        await cutover.drain(host.config, host.pool)
    await cutover.drain(host.config, host.pool)
    close.assert_awaited_once()
    assert host.pool.rows("SELECT status FROM review_transfer")[0][0] == "queued"
    enable(host)
    with cutover.allow(board, ordinary=True):
        pass
    with pytest.raises(ReviewBusy), cutover.allow(board):
        pass


def test_stopped_reviewer_usage_crosses_services_boundary():
    from agentdeck import session_copy
    from agentdeck.models import Session, SessionStatus

    tokens = TokenTotals(input_tokens=42, cache_read_tokens=200, output_tokens=17)
    session = Session(
        "codex:test:1",
        ACCOUNT,
        "1",
        SessionStatus.IDLE,
        cwd="/work/.worktrees/review-7-abc",
        tokens=tokens,
        last_text="findings",
    )
    raw = session_copy.entry(session, False)
    copy = session_copy.session_from(raw)
    assert copy.tokens == tokens and copy.last_text == "findings"
    assert "tokens" not in session_copy.entry(session, None)


@pytest.mark.parametrize(
    "count,verdict,expected", [(0, False, "retried"), (2, False, "exhausted"), (0, True, "done")]
)
async def test_standalone_stop_late_verdict_and_shared_limit(
    host, tmp_path, monkeypatch, count, verdict, expected
):
    from unittest.mock import Mock

    from agentdeck import review_refs, work_router

    enable(host)
    args = prepare(host, CODE)
    token = args[0]
    assert reserve(host, args) == "prepared"
    assert host.pool.dispatch(*args)
    assert host.pool.settle(token, True)
    host.pool.stopped(token)
    pending = work_router.PendingActions(tmp_path / "pending")
    router = SimpleNamespace(
        pending=pending,
        _review_owner=lambda *_: ("", CODE),
        _has_verdict=Mock(side_effect=[False, verdict, verdict]),
        _again_count=lambda *args, **kwargs: count,
        _recover_verdict=AsyncMock(),
        _escalate_missing=Mock(),
    )
    monkeypatch.setattr(
        review_refs, "pull_facts", AsyncMock(return_value=dict(state="OPEN", headRefOid="abc"))
    )
    service = recovery.Recovery(host, router, None, None, None)
    await service.finish(host.pool.get(token), "")
    assert host.pool.get(token)["status"] == expected
    assert bool(pending.entries) == (expected == "retried")
    assert bool(host.pool.rows("SELECT * FROM review_alert")) == (expected == "exhausted")
    assert router._escalate_missing.called == (expected == "exhausted")


async def test_delivery_keeps_original_design_checkout_and_one_code_request(
    host, tmp_path, monkeypatch
):
    monkeypatch.setattr(recovery.review_refs, "target_closed", AsyncMock(return_value=False))
    monkeypatch.setattr(
        recovery.design_review,
        "read_comments",
        AsyncMock(
            return_value=[
                dict(
                    body="**Design:**\nNew",
                    url="https://github.com/owner/repo/issues/3#issuecomment-55",
                )
            ]
        ),
    )
    import json

    from agentdeck import work_router

    enable(host)
    pending = work_router.PendingActions(tmp_path / "pending")
    pending.put(
        DESIGN,
        dict(kind="design", issue=DESIGN[7:], comment="55", checkout="/src", chat="org/board#2"),
        time.time(),
    )
    router = SimpleNamespace(
        pending=pending,
        _review_owner=lambda *_: ("", CODE),
        _has_verdict=lambda *_: False,
        _ready_head=AsyncMock(return_value="abc"),
        _spent=lambda *_: False,
        _design_chat=None,
        _owner_of_issue=lambda *_: True,
        _design_lock=lambda k: asyncio.Lock(),
        _design=SimpleNamespace(verdicts=SimpleNamespace(of=lambda *args, **kwargs: {})),
    )
    service = recovery.Recovery(host, router, None, None, None)
    with host.pool.write() as c:
        c.execute(
            "INSERT INTO review_transfer VALUES('2',?,'queued')",
            (json.dumps([[DESIGN, "comment-55"], [CODE, "abc"]]),),
        )
    await service.transfer()
    with host.pool.write() as c:
        c.execute("UPDATE review_transfer SET status='queued'")
    await service.transfer()
    assert pending.entries[DESIGN]["checkout"] == "/src"
    assert pending.entries[DESIGN]["astra_comment"] == "55"
    assert len(pending.entries) == 2


@private_feature(review_fallback)
async def test_fallback_claim_prevents_transfer(host, monkeypatch):
    from agentdeck import chat_review

    board = host.config.chat_board
    review_fallback.record_start(review_fallback.ledger_path(board), 2, "busy", now=time.time())
    monkeypatch.setattr(cutover, "inventory", AsyncMock(return_value={"2": [[CODE, "abc"]]}))
    close = AsyncMock()
    monkeypatch.setattr(chat_review, "close_issue", close)
    with pytest.raises(ReviewBusy, match="claimed"):
        await cutover.drain(host.config, host.pool)
    close.assert_not_awaited()


def test_astra_unavailable_holds_both_rounds_without_substitution(host, monkeypatch):
    from agentdeck import agent_review

    enable(host)
    monkeypatch.setattr(agent_review, "astra_choice", lambda *_: None)
    for head in ("comment-55", "comment-56", "comment-56"):
        with pytest.raises(ReviewBusy, match=rp.ASTRA):
            host.pool.plan(host.config, DESIGN, head, "", {})
    assert (
        len(host.pool.rows("SELECT * FROM review_attempt WHERE status='waiting' AND cost=0")) == 2
    )
    assert len(host.pool.rows("SELECT * FROM review_alert")) == 1


async def test_activation_proof_and_replay_after_database_commit(host, tmp_path, monkeypatch):
    cfg = host.config
    cfg.github_webhook.state_dir = str(tmp_path / "events")
    monkeypatch.setattr(cutover, "inventory", AsyncMock(return_value={}))
    proof = dict(workers_idle_since=time.time(), producers_fenced=True, coverage_account=ACCOUNT)
    with pytest.raises(ReviewBusy):
        await cutover.activate(cfg, **dict(proof, coverage_account="codex:other"))
    with pytest.raises(ReviewBusy):
        await cutover.activate(cfg, **dict(proof, producers_fenced=False))
    assert not cutover.active(cfg.chat_board)
    original = cutover.mark
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("crash")

        patch.setattr(cutover, "mark", fail)
        with pytest.raises(OSError):
            await cutover.activate(cfg, **proof)
    assert not cutover.active(cfg.chat_board)
    assert cutover.mark is original
    with monkeypatch.context() as patch:
        patch.setattr(rp, "POLICY", "changed")
        with pytest.raises(ValueError, match="identity"):
            await cutover.activate(cfg, **proof)
        assert not cutover.active(cfg.chat_board)
    with monkeypatch.context() as patch:
        patch.setattr(cfg.review, "pool_account", "codex:other")
        with pytest.raises(ValueError, match="identity"):
            await cutover.activate(cfg, **proof)
        assert not cutover.active(cfg.chat_board)
    await cutover.activate(cfg, **proof)
    assert cutover.active(cfg.chat_board)


async def test_design_dispatch_checks_live_comment_and_prior_verdict(host, monkeypatch):
    from agentdeck import design_review, review_refs

    monkeypatch.setattr(review_refs, "target_closed", AsyncMock(return_value=False))
    comment = dict(
        body="**Design:**\nNew", url="https://github.com/owner/repo/issues/3#issuecomment-55"
    )
    monkeypatch.setattr(design_review, "read_comments", AsyncMock(return_value=[comment]))
    row = dict(target=DESIGN, head="comment-55")
    assert await rp.current(host.config, row)
    assert not await rp.current(host.config, dict(row, head="comment-54"))
    verdicts = design_review.Verdicts.beside(host.config.review.ledger_path)
    verdicts.record(DESIGN[7:], "55", "pass")
    assert not await rp.current(host.config, row)


def test_descendant_usage_includes_nested_models_and_holds_partial_usage():
    from agentdeck import session_copy
    from agentdeck.models import Session, SessionStatus
    from agentdeck.providers.codex.provider import _review_usage
    from agentdeck.providers.transcript_reader import TranscriptMeta

    root = TranscriptMeta(session_id="root", model=rp.SOL, tokens=TokenTotals(input_tokens=2))
    children = {"root": [("a", "child")], "child": [("b", "grand")]}
    metas = {
        "a": TranscriptMeta(model=rp.ASTRA, tokens=TokenTotals(output_tokens=9)),
        "b": TranscriptMeta(
            model="gpt-6.1-terra", tokens=TokenTotals(input_tokens=5), task_active=True
        ),
    }

    def usage():
        session = Session(
            "codex:test:1",
            ACCOUNT,
            "1",
            SessionStatus.IDLE,
            cwd="/work/review-7",
            review_usage=_review_usage(root, children, metas.get),
        )
        return session_copy.session_from(session_copy.entry(session, False)).review_usage

    assert usage()[-1] == ("gpt-6.1-terra", None)
    metas["b"] = TranscriptMeta(model="gpt-6.1-terra", tokens=TokenTotals(input_tokens=5))
    assert [part.total for _, part in usage()] == [2, 9, 5]


@pytest.mark.parametrize("bound", [False, True])
def test_same_head_attempt_records_ask_before_services_replay(host, bound):
    from agentdeck import review_history as rh

    enable(host)
    head = "a" * 40
    db = host.control_db
    db.append_review_event(CODE, head, rh.FINDINGS, "old", time.time() - 30)
    host.pool.request(CODE, head, "rerun", dict(note="new evidence"))
    args = prepare(host, CODE, head)
    reserve(host, args)
    host.pool.dispatch(*args)
    if bound:
        host.pool.settle(args[0], True)
    host.pool.stopped(args[0])
    events = db.review_events(CODE)
    assert rh.standing_verdict(events) is None
    assert events[-1].kind == "refresh" and events[-2].data["again"] == "rerun"
    db.append_review_event(CODE, head, rh.PASS, "new", time.time())
    assert not db.append_review_event(
        CODE, head, rh.ASKED, f"asked:{CODE}@{head}+rerun", time.time()
    )
    assert rh.standing_verdict(db.review_events(CODE)).kind == rh.PASS


@pytest.mark.parametrize("receipt", ["done", "uncertain", "stale"])
async def test_stopped_design_authorization_and_exact_post_recovery(host, receipt):
    from agentdeck import issue_post
    from agentdeck.work import WorkRef

    enable(host)
    args = prepare(host, DESIGN, "comment-55")
    reserve(host, args)
    host.pool.dispatch(*args)
    token = args[0]
    host.pool.stopped(token)
    pool = host.pool
    ref = DESIGN[7:]
    assert pool.authorized(token, ref, "55")
    assert not pool.authorized(token, ref, "54")
    action = "post-review"
    text = f"/claude Design review of {ref}: pass 55"
    work = WorkRef("owner/repo", 3).work_id
    assert pool.reserve_reply(token, action, text, work)
    assert not pool.reserve_reply(token, action, text, work)
    with pytest.raises(ReviewBusy):
        pool.reserve_reply(token, action, text + " different", work)
    url = "https://github.com/owner/repo/issues/3#issuecomment-99"
    if receipt == "done":
        host.control_db.settle_work_action(action, "done", url)
    wrapped = issue_post.reviewer_body(text, action_id=action)
    item = dict(body=wrapped, user=dict(login="other"), html_url=url)
    router = SimpleNamespace(
        _design=SimpleNamespace(verdicts=SimpleNamespace(of=lambda *a, **kw: {})),
        design_accept=AsyncMock(return_value={"stale": receipt == "stale"}),
        design_record=AsyncMock(return_value={"recorded": True, "verdict": "pass"}),
        own_logins=lambda: {"deck"},
        _read_comments=AsyncMock(return_value=[item]),
    )
    release = SimpleNamespace(on_design_review=AsyncMock(return_value=True))
    service = recovery.Recovery(host, router, None, host.control_db, None, release)
    if receipt == "uncertain":
        with pytest.raises(ReviewBusy):
            await service.finish(pool.get(token), "")
        item["user"]["login"] = "deck"
    await service.finish(pool.get(token), "")
    assert not pool.authorized(token, ref, "55")
    if receipt == "stale":
        router.design_record.assert_not_called()
        release.on_design_review.assert_not_called()
    else:
        router.design_record.assert_awaited_once_with(ref, "55", "pass", token, text=text)
        release.on_design_review.assert_awaited_once_with(
            work, action, text, url, gap=False, notes=False, closed=False
        )


async def test_transfer_missing_owner_or_closed_design_does_not_block_siblings(
    host, tmp_path, monkeypatch
):
    import json

    from agentdeck import work_router

    enable(host)
    pending = work_router.PendingActions(tmp_path / "pending")
    router = SimpleNamespace(
        pending=pending,
        _review_owner=lambda repo, n: ("", CODE) if n == 7 else None,
        _ready_head=AsyncMock(return_value="abc"),
        _spent=lambda *_: False,
        _has_verdict=lambda *_: False,
        _design_chat=None,
        _owner_of_issue=lambda *_: True,
        _design_lock=lambda k: asyncio.Lock(),
        _design=SimpleNamespace(verdicts=SimpleNamespace(of=lambda *a, **kw: {})),
    )
    monkeypatch.setattr(recovery.review_refs, "target_closed", AsyncMock(return_value=True))
    payload = [[DESIGN, "comment-55"], ["owner/repo#8", "abc"], [CODE, "abc"]]
    with host.pool.write() as c:
        c.execute("INSERT INTO review_transfer VALUES('2',?,'queued')", (json.dumps(payload),))
    await recovery.Recovery(host, router, None, None, None).transfer()
    assert len(pending.entries) == 1
    assert (
        json.loads(
            host.pool.rows("SELECT payload FROM review_transfer WHERE status='queued'")[0][0]
        )
        == payload[1:2]
    )
    assert "owner/repo#8" in host.pool.rows("SELECT reason FROM review_alert")[0][0]


async def test_closed_design_missing_from_open_inventory(host, tmp_path, monkeypatch):
    from agentdeck import chat_review, review_refs, work_router

    cfg = host.config
    cfg.github_webhook.state_dir = str(tmp_path / "events")
    cfg.chat_board.repository = "org/board"
    pending = work_router.PendingActions(work_router.pending_path(cfg.github_webhook.path))
    pending.put(
        DESIGN,
        dict(
            kind=work_router.DESIGN,
            issue=DESIGN[7:],
            comment="55",
            checkout="/src",
            chat="org/board#2",
        ),
        time.time(),
    )
    original = dict(state="closed", number=2, title="Design review of owner/repo#3 (56)")
    monkeypatch.setattr(chat_review, "_gh_json", AsyncMock(return_value=original))
    monkeypatch.setattr(review_refs, "target_closed", AsyncMock(return_value=False))
    comments = [dict(id=55, body="**Design:**\nNew")]
    monkeypatch.setattr(cutover, "pages", AsyncMock(return_value=comments))
    monkeypatch.setattr(cutover, "unclaimed", AsyncMock(return_value=False))
    with pytest.raises(ReviewBusy, match="Verify closed"):
        await cutover.pending_inventory(cfg, host.pool, ())
    original["title"] = "Design review of owner/repo#3 (55)"
    with pytest.raises(ReviewBusy, match="Include 2"):
        await cutover.pending_inventory(cfg, host.pool, ())
    comments.append(dict(id=56, body="Design review of owner/repo#3: pass 55"))
    with pytest.raises(ReviewBusy, match="Reconcile verdict"):
        await cutover.pending_inventory(cfg, host.pool, ("2",))
    assert not host.pool.rows("SELECT * FROM review_transfer")
    comments.pop()
    for _ in range(2):
        await cutover.pending_inventory(cfg, host.pool, ("2",))
    [row] = host.pool.rows("SELECT * FROM review_transfer")
    assert row["source"] == "2" and row["status"] == "queued"


@pytest.mark.parametrize("again", ["", "explicit"])
def test_dispatch_order_survives_verdict_before_recovery(host, monkeypatch, again):
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    now = time.time()
    monkeypatch.setattr(rp.time, "time", lambda: now)
    db.append_review_event(CODE, "abc", rh.FINDINGS, "before", now)
    pool.request(CODE, "abc", again, {"digest": "d" * 64})
    args = prepare(host, CODE)
    reserve(host, args)
    assert pool.dispatch(*args)
    marker = db.review_events(CODE)[-1]
    assert rh.last_digest([marker]) == ("", "")
    db.append_review_event(CODE, "abc", rh.PASS, "after", now)
    pool.stopped(args[0])
    events = db.review_events(CODE)
    assert events[1].kind == rh.ASKED and events[1].seq == marker.seq
    assert events[1].at == now and rh.standing_verdict(events).key == "after"
    assert pool.claim_retry(CODE, "abc", "") is None


def test_first_ask_replay_and_shared_last_retry_after_crash(host, tmp_path):
    from agentdeck import review_history, work_router

    enable(host)
    pool = host.pool
    head = "a" * 40
    pending = work_router.PendingActions(tmp_path / "pending")
    original = f"review:{CODE}@{head}"
    pending.put(
        original, dict(kind="review", repository="owner/repo", number=7, head=head), time.time()
    )
    args = prepare(host, CODE, head)
    reserve(host, args)
    assert pool.dispatch(*args)
    pool.stopped(args[0])
    assert host.control_db.review_events(CODE)[0].kind == review_history.ASKED
    for _ in range(2):
        parent = args[0]
        again = pool.claim_retry(CODE, head, "automatic", parent=parent)
        assert again == work_router.NO_VERDICT + parent
        # The file hasn't been updated. A manual ask joins the same claim.
        pool = rp.Pool(host.control_db.path, ACCOUNT)
        assert pool.claim_retry(CODE, head, "manual") == again
        assert pool.plan(host.config, CODE, head, "", {})[1] is None
        service = recovery.Recovery(host, SimpleNamespace(pending=pending), None, None, None)
        service.deliver_retries()
        service.deliver_retries()
        key = original + "+" + again
        assert pending.entries[key]["again"] == again
        for refused in [True, False]:
            row = pool.request(CODE, head, again, {})
            choice = dict(model=rp.SOL, managed=CODE, pool=ACCOUNT, preparation="retry")
            args = row["token"], choice
            pool.checkout(args[0], "/work", "/root")
            pool.bind(*args, "prompt")
            reserve(host, args)
            assert pool.dispatch(*args)
            assert pool.plan(host.config, CODE, head, "", {})[1] is None
            assert pool.claim_retry(CODE, head, "manual") == again
            assert pool.settle(args[0], not refused)
        assert not pool.rows("SELECT * FROM review_retry")
        assert pool.claim_retry(CODE, head, "manual") is None
        pool.stopped(args[0])
        pending.discard(key)
    assert pool.claim_retry(CODE, head, "third") is None
    assert sum(e.kind == review_history.ASKED for e in host.control_db.review_events(CODE)) == 3


@pytest.mark.parametrize("late", ["pass", "last slot"])
def test_legacy_parent_and_dispatch_recheck(host, late):
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    db.append_review_event(CODE, "abc", rh.ASKED, "legacy", time.time(), {"no_verdict": True})
    again = pool.claim_retry(CODE, "abc", "manual")
    assert again and "legacy" in again
    pool.request(CODE, "abc", again, {})
    args = prepare(host, CODE)
    reserve(host, args)
    db.append_review_event(
        CODE,
        "abc",
        rh.PASS if late == "pass" else rh.ASKED,
        "late",
        time.time(),
        {"no_verdict": True},
    )
    assert not pool.dispatch(*args)
    assert pool.settle(args[0], False, expected="prepared")
    pool.cancel_retry(CODE, "abc", again)
    assert not pool.rows("SELECT * FROM review_retry")


@shipped("src/agentdeck/review_check.py")
@pytest.mark.parametrize("accepted", [True, False])
def test_suspended_dispatch_blocks_old_pass_and_refreshes_check(host, accepted):
    from agentdeck import review_check
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    db.append_review_event(CODE, "a" * 40, rh.SEEN, "seen", time.time())
    db.append_review_event(CODE, "a" * 40, rh.PASS, "old", time.time())
    pool.request(CODE, "a" * 40, "rerun", {})
    args = prepare(host, CODE, "a" * 40)
    reserve(host, args)
    assert pool.dispatch(*args)
    assert pool.suspend(CODE)
    events = db.review_events(CODE)
    assert not any(e.kind == rh.SEEN for e in events)
    assert rh.standing_verdict(events) is None
    assert review_check.desired(events, "a" * 40, owned=False, now=time.time()).status == "queued"
    cursor = db.newest_review_event_seq()
    pool = rp.Pool(db.path, ACCOUNT)
    assert pool.settle(args[0], accepted)
    assert db.review_event_pulls_after(cursor)[0] == [CODE]
    assert bool(rh.standing_verdict(db.review_events(CODE))) is not accepted
    if accepted:
        db.drop_review_events(CODE)
        with pytest.raises(ReviewBusy, match="Missing review history"):
            pool.plan(host.config, CODE, "a" * 40, "rerun", {})


async def test_retained_pass_requires_live_diff_and_one_replacement(host):
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    head = "a" * 40
    args = prepare(host, CODE, head)
    reserve(host, args)
    assert pool.dispatch(*args)
    pool.stopped(args[0])
    db.append_review_event(CODE, head, rh.PASS, "old", time.time(), {"digest": "a" * 64})
    assert pool.suspend(CODE)
    router = SimpleNamespace(
        _history=db.review_events,
        _live_ready_head=AsyncMock(return_value=head),
        _digest=AsyncMock(side_effect=["", "a" * 64, "b" * 64, "b" * 64]),
    )
    service = recovery.Recovery(host, router, None, None, None)
    assert not await service.validate_pass(CODE, head)
    assert await service.validate_pass(CODE, head)
    assert not pool.rows("SELECT * FROM review_retry")
    await asyncio.gather(service.validate_pass(CODE, head), service.validate_pass(CODE, head))
    assert not rh.standing_verdict(db.review_events(CODE))
    (claim,) = pool.rows("SELECT * FROM review_retry")
    assert claim["generation"].endswith("b" * 64)
    await service.finish(pool.get(args[0]), "")
    assert pool.get(args[0])["status"] == "done"
    next_attempt = pool.request(CODE, head, claim["generation"], {})
    assert next_attempt["status"] == "waiting"
    pool.cancel_retry(CODE, head, claim["generation"])
    assert rh.standing_verdict(db.review_events(CODE)).key == "old"


def test_pending_direct_answer_blocks_retry_even_after_preparation(host):
    enable(host)
    pool = host.pool
    args = prepare(host, CODE)
    reserve(host, args)
    assert pool.dispatch(*args)
    pool.stopped(args[0])
    again = pool.claim_retry(CODE, "abc", "retry")
    pool.request(CODE, "abc", again, {})
    retry = prepare(host, CODE, generation=again)
    reserve(host, retry)
    assert pool.save_answer(CODE, args[0], "id", "answer")
    assert not pool.dispatch(*retry)
    old = pool.get(args[0])
    pool.obsolete_answer(old, "b" * 64)
    assert pool.rows("SELECT * FROM review_answer WHERE NOT processed")
    assert pool.settle(retry[0], False, expected="prepared")
    pool.obsolete_answer(old, "b" * 64)
    assert not pool.rows("SELECT * FROM review_answer WHERE NOT processed")
    generation = pool.rows("SELECT generation FROM review_retry")[0][0]
    assert generation.startswith("diff-")
    replacement = prepare(host, CODE, generation=generation)
    reserve(host, replacement)
    assert pool.dispatch(*replacement)
    assert not pool.dispatch(*replacement)


@pytest.mark.parametrize("state", ["CLOSED", "DRAFT", "MERGED"])
async def test_stop_first_seen_during_suspension(host, tmp_path, monkeypatch, state):
    from agentdeck import work_router

    enable(host)
    args = prepare(host, CODE)
    reserve(host, args)
    assert host.pool.dispatch(*args)
    host.pool.stopped(args[0])
    assert host.pool.suspend(CODE)
    router = SimpleNamespace(
        pending=work_router.PendingActions(tmp_path / "pending"),
        _review_owner=lambda *_: None,
        _has_verdict=lambda *_: False,
        _again_count=lambda *args, **kwargs: 0,
        _recover_verdict=AsyncMock(),
    )
    facts = dict(state="OPEN" if state == "DRAFT" else state, isDraft=state == "DRAFT")
    monkeypatch.setattr(recovery.review_refs, "pull_facts", AsyncMock(return_value=facts))
    service = recovery.Recovery(host, router, None, None, None)
    await service.finish(host.pool.get(args[0]), "")
    assert bool(router.pending.entries) == (state != "MERGED")
    host.pool.merged(CODE)
    assert not host.pool.rows("SELECT * FROM review_retry")


@pytest.mark.parametrize("automatic", [False, True])
def test_held_retry_exchanges_both_base_changes_atomically(host, monkeypatch, automatic):
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    head = "abc"
    ctx = dict(
        work="github_issue:" + CODE, since=time.time(), seq=1, asked=not automatic, note="original"
    )
    if automatic:
        row = pool.request(CODE, head, "", ctx)
        assert pool.observe(row)
        assert pool.reconcile(row["token"], "a" * 64)
    else:
        first = prepare(host, CODE)
        pool.bind(*first, "prompt", "a" * 64)
        reserve(host, first)
        assert pool.dispatch(*first)
        pool.stopped(first[0])
        again = pool.claim_retry(CODE, head, "original")
        row = pool.request(CODE, head, again, ctx)
    assert not pool.reconcile(row["token"], "")
    for letter in ("b", "c"):
        digest = letter * 64
        token = row["token"]
        with monkeypatch.context() as patch:

            def crash(*args):
                raise RuntimeError("interrupted during exchange")

            patch.setattr(rp.Pool, "_waiting", staticmethod(crash))
            with pytest.raises(RuntimeError, match="interrupted"):
                pool.reconcile(token, digest)
        assert pool.get(token)["status"] == "waiting"
        assert not pool.reconcile(token, digest)
        pool = rp.Pool(db.path, ACCOUNT)
        assert not pool.reconcile(token, digest)
        (row,) = pool.rows("SELECT * FROM review_attempt WHERE status='waiting'")
        (claim,) = pool.rows("SELECT * FROM review_retry")
        (marker,) = [e for e in db.review_events(CODE) if e.kind == "diff_changed"]
        assert marker.key == row["generation"] == claim["generation"]
        assert marker.key.endswith(digest)
        assert pool.reconcile(row["token"], digest)
        assert pool.projection(row)["note"] == "original"
        attempt = prepare(host, CODE, generation=marker.key)
    assert reserve(host, attempt) == "prepared"
    assert pool.dispatch(*attempt)
    assert pool.settle(attempt[0], True)
    db.append_review_event(CODE, head, rh.PASS, "current", time.time(), {"digest": digest})
    events = db.review_events(CODE)
    assert not any(e.kind == "diff_changed" for e in events)
    assert not pool.rows("SELECT * FROM review_retry")
    assert sum(e.kind == rh.ASKED for e in events) == (1 if automatic else 2)
    assert rh.standing_verdict(events).key == "current"


def test_join_invalidates_preparation_and_preserves_order_through_refusal(host):
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    work = "github_issue:" + CODE
    pool.request(CODE, "abc", "", dict(work=work, since=1, seq=0, asked=False))
    args = prepare(host, CODE)
    reserve(host, args)
    before = pool.get(args[0])["context"]
    assert pool.join(CODE, "abc", work, "", {}, redelivery=True)
    assert pool.get(args[0])["context"] == before
    db.append_review_event(CODE, "abc", rh.PASS, "earlier", 2)
    boundary = dict(since=2, seq=db.review_events(CODE)[0].seq)
    assert pool.join(CODE, "abc", work, "first", boundary)
    assert not pool.dispatch(*args)
    assert pool.settle(args[0], False, expected="prepared")
    (row,) = pool.rows("SELECT * FROM review_attempt WHERE status='waiting'")
    assert row["token"] != args[0]
    assert pool.reconcile(row["token"], "")
    db.append_review_event(CODE, "abc", rh.PASS, "carried:previous", 2)
    assert pool.reconcile(row["token"], "")
    assert pool.join(CODE, "abc", work, "", dict(since=3, seq=2))
    projected = pool.projection(pool.get(row["token"]))
    assert projected["note"] == "" and projected["since"] == 2
    choice = dict(model=rp.SOL, revision=projected["revision"])
    token = row["token"]
    pool.checkout(token, "/work", "/root")
    pool.bind(token, choice, "prompt")
    reserve(host, (token, choice))
    db.append_review_event(CODE, "abc", rh.PASS, "real", 2)
    assert not pool.dispatch(token, choice)
    assert pool.settle(token, False, expected="prepared")
    (row,) = pool.rows("SELECT * FROM review_attempt WHERE status='waiting'")
    db.append_review_event(CODE, "abc", rh.PASS, "verified", 3, {"digest": "a" * 64})
    assert pool.reconcile(row["token"], "")
    assert not pool.reconcile(row["token"], "a" * 64)
    assert not pool.rows("SELECT * FROM review_attempt WHERE status='waiting' OR cost>0")


@pytest.mark.parametrize("generation", ["", "transfer-22", "explicit", "nv1"])
async def test_web_rechecks_bound_diff_before_dispatch(host, monkeypatch, generation):
    from agentdeck import agent_review, review_refs

    enable(host)
    pool = host.pool
    if generation.startswith("nv"):
        with pool.write() as c:
            pool._waiting(c, CODE, "abc", generation, dict(since=1, seq=0))
    else:
        pool.request(CODE, "abc", generation, dict(since=1, seq=0))
    token, choice = prepare(host, CODE, generation=generation)
    pool.bind(token, choice, "prompt", "a" * 64)
    monkeypatch.setattr(
        agent_review,
        "read_pull",
        AsyncMock(return_value=dict(state="OPEN", headRefOid="abc", isDraft=False)),
    )
    monkeypatch.setattr(
        review_refs,
        "target_digest",
        AsyncMock(side_effect=[("a" * 64, ""), ("", ""), ("b" * 64, "")]),
    )
    assert await rp.current(host.config, pool.get(token))
    assert not await rp.current(host.config, pool.get(token))
    start = AsyncMock()
    ok, _ = await rp.launch(SimpleNamespace(state=host), "/work", "prompt", token, choice, start)
    assert not ok and pool.get(token)["status"] == "refused" and not pool.get(token)["cost"]
    start.assert_not_called()
    assert len(pool.rows("SELECT * FROM review_attempt WHERE status='waiting'")) == 1


async def test_design_queue_rebuilt_after_hold_and_stopped_retry(host, tmp_path, monkeypatch):
    from agentdeck import work_router

    enable(host)
    pool = host.pool
    monkeypatch.setattr(recovery.review_refs, "target_closed", AsyncMock(return_value=False))
    router = SimpleNamespace(
        pending=work_router.PendingActions(tmp_path / "pending"),
        _design_lock=lambda _: asyncio.Lock(),
        _owner_of_issue=lambda *_: True,
        _design=SimpleNamespace(
            target=AsyncMock(return_value=("url", "55", "earlier")),
            verdicts=SimpleNamespace(of=lambda *a, **kw: {}),
        ),
    )
    service = recovery.Recovery(host, router, None, None, None)
    pool.request(DESIGN, "comment-55", "", dict(checkout="/src"))
    for _ in range(work_router.MAX_NO_VERDICT + 1):
        await service.deliver_designs()
        assert router.pending.entries[DESIGN]["checkout"] == "/src"
        router.pending.discard(DESIGN)
        args = prepare(host, DESIGN, "comment-55")
        reserve(host, args)
        assert pool.dispatch(*args)
        pool.stopped(args[0])
        row = pool.get(args[0])
        await service.finish(row, "")
        await service.finish(row, "")
    await service.deliver_designs()
    assert not router.pending.entries
    assert pool.get(args[0])["status"] == "exhausted"
    old = pool.request(DESIGN, "comment-54", "", dict(checkout="/src"))
    await service.deliver_designs()
    assert not router.pending.entries and pool.get(old["token"])["status"] == "cancelled"


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("source", [True, False])
def test_cross_head_review_dispatch_order(host, accepted, source):
    from agentdeck import review_authority as auth
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    a, b = "a" * 40, "b" * 40
    db.append_review_event(CODE, a, rh.ASKED, "first", 1)
    if source:
        db.append_review_event(CODE, a, rh.PASS, "pass", 2, {"digest": "d"})
        db.append_review_event(CODE, b, rh.PASS, "carried:b", 3, {"digest": "d", "carried_from": a})
    else:
        db.append_review_event(CODE, b, rh.WAITS, "wait", 3, {"on": a})
    args = prepare(host, CODE, a if source else b, "again")
    reserve(host, args)
    assert pool.dispatch(*args)

    def answer():
        return auth.link(pool, CODE, b, rh.PASS, "late", {"carried_from": a}, 4)

    assert not answer()
    with pool.write() as c:
        assert not rh.standing_verdict(pool.events(c, CODE, b))
    pool.settle(args[0], accepted)
    if not source:
        assert answer() is not accepted
    elif accepted:
        db.append_review_event(CODE, a, rh.PASS, "new", time.time() + 1, {"digest": "d"})
        assert auth.link(
            pool, CODE, b, rh.PASS, "carried:b", {"digest": "d", "carried_from": a}, time.time() + 2
        )
    with pool.write() as c:
        verdict = rh.standing_verdict(pool.events(c, CODE, b))
        assert bool(verdict) == (source or not accepted)
        if source and accepted:
            assert verdict.data["source_key"] == "new"


def test_derived_chain_tracks_exact_fix_and_source_rerun(host):
    from agentdeck import review_authority as auth
    from agentdeck import review_history as rh

    db, pool = host.control_db, host.pool
    a, b, d = "a" * 40, "b" * 40, "d" * 40
    db.append_review_event(CODE, a, rh.NO_CODE, "minor", 1)
    assert auth.link(pool, CODE, a, rh.PASS, "minor-fixed:x", {"digest": "x"}, 2)
    assert auth.link(pool, CODE, b, rh.PASS, "doc-only:y", {"digest": "y", "carried_from": a}, 3)
    assert auth.link(pool, CODE, d, rh.PASS, "carried:d", {"digest": "y", "carried_from": b}, 4)
    assert auth.resolve(db.review_events(CODE))[-1].kind == rh.PASS
    db.append_review_event(CODE, a, rh.ASKED, "rerun", 5)
    assert auth.resolve(db.review_events(CODE))[-2].kind == auth.INVALID


def test_light_merge_waits_for_dispatch_on_any_head_but_only_its_own_diff(host):
    enable(host)
    db, pool = host.control_db, host.pool
    a, b = "a" * 40, "b" * 40
    args = prepare(host, CODE, a, "again")
    reserve(host, args)
    assert pool.dispatch(*args)
    assert not pool.claim_merge(CODE, b, "main", None, True)
    pool.settle(args[0], False)
    db.append_review_event(CODE, a, "diff_changed", "new-diff", 2)
    assert not pool.claim_merge(CODE, a, "main", None, True)
    assert pool.claim_merge(CODE, b, "main", None, True)


@pytest.mark.parametrize("carried", [True, False])
@pytest.mark.parametrize("part", ["", "epic/4"])
async def test_merge_and_dispatch_ordered_after_preflight(host, monkeypatch, part, carried):
    import json

    from agentdeck import gh_cli
    from agentdeck import review_history as rh
    from agentdeck import work_release as wr

    enable(host)
    db, pool = host.control_db, host.pool
    a, b = "a" * 40, "b" * 40
    base = part or "main"
    db.append_review_event(CODE, a, rh.PASS, "pass", 1, {"digest": "d"})
    if carried:
        db.append_review_event(CODE, b, rh.PASS, "carried:b", 2, {"digest": "d", "carried_from": a})
    else:
        db.append_review_event(CODE, b, rh.PASS, "direct:b", 2, {"digest": "d"})
    guard = (pool, db.review_events(CODE)[-1], False, base, AsyncMock(return_value=True))
    args = prepare(host, CODE, a, "again")
    reserve(host, args)

    async def read(argv, **kw):
        if not part or "/compare/" in argv[2]:
            assert pool.dispatch(*args)
        if "/compare/" in argv[2]:
            return 0, "0"
        return 0, json.dumps(
            dict(
                sha=b,
                base=base,
                ref="feature",
                repo="owner/repo",
                base_repo="owner/repo",
                open="open",
                draft=False,
                state="clean",
            )
        )

    monkeypatch.setattr(gh_cli, "run", read)
    write = AsyncMock()
    monkeypatch.setattr(wr, "_write", write)
    assert (await wr.merge(CODE, "merge", b, part=part, guard=guard))[0] == wr.FAILED
    write.assert_not_called()
    pool.settle(args[0], False)
    action = pool.claim_merge(CODE, b, base, guard[1], False)
    assert action
    args = prepare(host, CODE, a, "again")
    reserve(host, args)
    restarted = rp.Pool(db.path, ACCOUNT)
    assert not restarted.dispatch(*args)
    assert not restarted.claim_merge(CODE, b, base, guard[1], False)
    restarted.merge_failed(CODE, action, "HTTP 409")
    assert restarted.dispatch(*args)


async def test_invalid_carry_repaired_once_after_restart(host, monkeypatch):
    from agentdeck import review_history as rh

    enable(host)
    db, pool = host.control_db, host.pool
    a, b = "a" * 40, "b" * 40
    db.append_review_event(CODE, a, rh.PASS, "pass", 1, {"digest": "d"})
    db.append_review_event(CODE, b, rh.PASS, "carried:b", 2, {"digest": "d", "carried_from": a})
    db.append_review_event(CODE, a, rh.ASKED, "rerun", 3)
    router = SimpleNamespace(
        _review_owner=lambda *_: ("", CODE), _unchanged=AsyncMock(return_value="f" * 64)
    )
    monkeypatch.setattr(
        recovery.review_refs, "pull_facts", AsyncMock(return_value=dict(state="OPEN", headRefOid=b))
    )
    for _ in range(2):
        manager = SimpleNamespace(pool=rp.Pool(db.path, ACCOUNT))
        await recovery.Recovery(manager, router, host, db, None).repair_links()
    claims = pool.rows("SELECT * FROM review_retry")
    assert (
        len(claims) == 1 and claims[0]["head"] == b and claims[0]["generation"].startswith("diff-")
    )


@pytest.mark.parametrize("duplicate_first", [False, True])
def test_direct_reference_keeps_accepted_round_until_new_ask(host, duplicate_first):
    from agentdeck import review_authority as auth
    from agentdeck import review_history as rh

    db, pool = host.control_db, host.pool
    a, b = "a" * 40, "b" * 40
    db.append_review_event(CODE, a, rh.ASKED, "first", 1, {"digest": "d"})
    db.append_review_event(CODE, a, rh.FINDINGS, "found", 2)
    db.append_review_event(CODE, a, rh.ACCEPTED, "accepted", 3)
    for before in (True, False):
        if duplicate_first == before:
            db.append_review_event(CODE, a, rh.CHANGES, "duplicate", 5)
        if before:
            assert auth.link(
                pool, CODE, b, rh.ACCEPTED, "carried:b", {"carried_from": a, "digest": "d"}, 4
            )
    assert auth.resolve(db.review_events(CODE))[3 + int(duplicate_first)].kind == rh.ACCEPTED
    db.append_review_event(CODE, a, rh.ASKED, "new", 6)
    assert auth.broken(auth.resolve(db.review_events(CODE)), b).kind == auth.INVALID


def test_source_receipt_survives_restart_without_consuming_explicit_request(host):
    from agentdeck import review_authority as auth
    from agentdeck import review_history as rh

    db, pool = host.control_db, host.pool
    a, b = "a" * 40, "b" * 40
    db.append_review_event(CODE, a, rh.ASKED, "first", 1, {"digest": "d"})
    row = pool.request(CODE, b, "", dict(asked=True, since=2, seq=1, note="review this"))
    assert auth.link(pool, CODE, b, rh.WAITS, "wait", dict(on=a, digest="d"), 2)
    for _ in range(2):
        assert auth.link(pool, CODE, b, rh.PASS, "request:act", dict(carried_from=a, digest="d"), 3)
        pool = rp.Pool(db.path, ACCOUNT)
    assert [(e.head, e.kind) for e in db.review_events(CODE)] == [
        (a, rh.ASKED),
        (b, rh.WAITS),
        (a, rh.PASS),
        (b, "reference"),
    ]
    with pool.write() as c:
        assert rh.standing_verdict(pool.events(c, CODE, a)).key == "request:act"
        assert rh.standing_verdict(pool.events(c, CODE, b)).data["source_key"] == "request:act"
    assert pool.reconcile(row["token"], "d")
    assert pool.projection(pool.get(row["token"]))["note"] == "review this"
    db.append_review_event(CODE, b, rh.PASS, "direct", 4, dict(digest="d"))
    assert not pool.reconcile(row["token"], "d")


def test_history_change_after_proof_holds_dispatch(host):
    enable(host)
    pool = host.pool
    args = prepare(host, CODE, "b" * 40)
    assert pool.observe(pool.get(args[0]))
    assert reserve(host, args) == "prepared"
    host.control_db.append_review_event(CODE, "a" * 40, "asked", "source", 1, dict(digest="d"))
    assert not pool.dispatch(*args)


@pytest.mark.parametrize("accepted", [True, False])
def test_intermediate_rerun_fences_direct_reference_and_merge(host, accepted):
    from agentdeck import review_authority as auth
    from agentdeck import review_history as rh
    from agentdeck.review_pool import Pool

    enable(host)
    db, pool = host.control_db, host.pool
    a, b, current, other = (char * 40 for char in "abcd")
    db.append_review_event(CODE, a, rh.ASKED, "first", 1)
    db.append_review_event(CODE, a, rh.PASS, "pass", 2, {"digest": "d"})

    def copy(head):
        return auth.link(
            pool,
            CODE,
            head,
            rh.PASS,
            "carried:" + head,
            {"carried_from": a, "digest": "d"},
            time.time(),
        )

    assert copy(b) and copy(current)
    with pool.write() as c:
        authorized = rh.standing_verdict(pool.events(c, CODE, current))
    assert authorized
    args = prepare(host, CODE, b, "again")
    reserve(host, args)
    assert pool.dispatch(*args)
    assert not copy(other)
    assert not pool.claim_merge(CODE, current, "base", authorized, False)
    pool.settle(args[0], accepted)
    pool = Pool(db.path, ACCOUNT)
    assert copy(other) is not accepted
    assert bool(pool.claim_merge(CODE, current, "base", authorized, False)) is not accepted
    if accepted:
        db.append_review_event(CODE, a, rh.PASS, "late", time.time(), {"digest": "d"})
        assert not copy(other)


# --- package runs (#5553 part 2) ---

HEAD = "ab" * 20
DIGEST = "d" * 64
ISSUE = "owner/repo#3"
WALK = "https://github.com/owner/repo/issues/3#issuecomment-11"
SNAPSHOT = "https://github.com/owner/repo/issues/3#issuecomment-10"
RECORD = dict(walkthrough=WALK, snapshot=SNAPSHOT, version="Acceptance v2")


def packaged(host, work=ISSUE, head=HEAD):
    """A first code review of ``head`` on the package route, launched by the web."""
    pool = host.pool
    token = pool.request(CODE, head, "", dict(work="github_issue:" + work, digest=DIGEST))["token"]
    choice = dict(
        model=rp.SOL, managed=CODE, pool=ACCOUNT, preparation="one", route="package", record=RECORD
    )
    pool.checkout(token, "/work", "/root")
    pool.bind(token, choice, "prompt")
    return token, choice


async def launched(host, monkeypatch, work=ISSUE, started=True):
    enable(host)
    token, choice = packaged(host, work)
    monkeypatch.setattr(rp, "current", AsyncMock(return_value=True))
    monkeypatch.setattr(rp, "matches", lambda *_: True)
    units = []
    monkeypatch.setattr(
        rp, "start_package", lambda config, row, choice: units.append(row) or started
    )
    chat = AsyncMock()
    app = SimpleNamespace(state=host)
    assert await rp.launch(app, "/work", "prompt", token, choice, chat) == (
        True,
        "package review started",
    )
    # A resent call finds the row running and starts nothing more.
    assert (await rp.launch(app, "/work", "prompt", token, choice, chat))[0]
    chat.assert_not_called()
    assert len(units) == 1
    return token


async def test_a_package_start_asks_runs_and_records_its_unit_in_one_write(host, monkeypatch):
    from agentdeck import review_history as rh

    token = await launched(host, monkeypatch)
    pool = host.pool
    assert pool.get(token)["status"] == "running"
    run = pool.run(token)
    assert (run["route"], run["state"], run["unit"]) == (
        "package",
        "launching",
        rp.package_unit(token),
    )
    assert [e.kind for e in host.control_db.review_events(CODE)] == [rh.ASKED, "refresh"]
    assert host.control_db.work_action("review-start:" + token).outcome == "done"


async def test_a_unit_that_never_started_hands_the_head_to_a_chat(host, monkeypatch):
    token = await launched(host, monkeypatch, started=False)
    assert host.pool.run(token)["state"] == "failed"
    assert host.pool.get(token)["status"] == "stopped"
    # The no-verdict path then gives its retry, which runs as a package again.
    from agentdeck import work_router

    again = host.pool.claim_retry(CODE, HEAD, "no verdict", parent=token)
    assert again == work_router.NO_VERDICT + token


def test_the_unit_has_a_hard_limit_and_runs_the_built_package(host, monkeypatch, tmp_path):
    from agentdeck import user_units as core

    token, choice = packaged(host)
    text, result = rp.package_files(host.config, token)
    text.parent.mkdir(parents=True)
    text.write_text("package")
    monkeypatch.setattr(
        type(host.config),
        "build_accounts",
        lambda self: [SimpleNamespace(key="k", root=tmp_path / "codex")],
    )
    calls = []
    monkeypatch.setattr(
        core.subprocess,
        "run",
        lambda argv, **_: calls.append(argv) or SimpleNamespace(returncode=0),
    )
    row = host.pool.get(token)
    assert rp.start_package(host.config, row, dict(choice, account="k"))
    argv = calls[0]
    assert f"--unit={rp.package_unit(token)}" in argv
    assert "--property=RuntimeMaxSec=960" in argv
    tail = argv[argv.index("--") + 1 :]
    assert tail[tail.index("--package-file") + 1] == str(text)
    assert tail[tail.index("--result-file") + 1] == str(result)
    assert tail[tail.index("--codex-home") + 1] == str(tmp_path / "codex")
    assert tail[tail.index("--issue") + 1] == ISSUE
    # No account, or no built package: nothing starts.
    assert not rp.start_package(host.config, row, dict(choice, account="other"))
    text.unlink()
    assert not rp.start_package(host.config, row, dict(choice, account="k"))


def door(pool):
    """The deck's own answer door, ``WorkRouter.check_request``, over this pool."""
    from agentdeck.work_router import WorkRouterService as WorkRouter

    fake = SimpleNamespace(review_pool=pool, legacy_reviews=lambda: [])

    async def check(*args):
        return await WorkRouter.check_request(fake, *args)

    return SimpleNamespace(check_request=AsyncMock(side_effect=check))


def service(host, monkeypatch, *, active=False, receipt=("done", "")):
    monkeypatch.setattr("agentdeck.user_units.unit_active", lambda unit: active)
    manager = SimpleNamespace(pool=host.pool, policy=host.config)
    out = recovery.Recovery(manager, door(host.pool), None, host.control_db, None)
    out.package_receipt = AsyncMock(return_value=receipt)
    return out


def result(host, token, **report):
    path = rp.package_files(host.config, token)[1]
    path.parent.mkdir(parents=True, exist_ok=True)
    report = (
        dict(
            route="package",
            verdict="pass",
            findings="",
            acceptance="Acceptance v2: B1 met.\n/claude must not start a line",
            usage=dict(input_tokens=1000, cached_input_tokens=400, output_tokens=50),
            cost_usd_estimate=0.002,
        )
        | report
    )
    path.write_text(json.dumps(report))
    return path


@pytest.mark.parametrize("active", [True, None])
async def test_a_running_or_unreadable_unit_is_left_alone(host, monkeypatch, active):
    token = await launched(host, monkeypatch)
    result(host, token)
    await service(host, monkeypatch, active=active).package(host.pool.get(token))
    assert host.pool.run(token)["state"] == "launching"


async def test_an_ended_unit_with_no_result_fails_only_after_the_grace(host, monkeypatch):
    token = await launched(host, monkeypatch)
    out = service(host, monkeypatch)
    await out.package(host.pool.get(token))
    assert host.pool.run(token)["state"] == "launching"
    with host.pool.write() as c:
        c.execute("UPDATE review_run SET started=started-? WHERE token=?", (rp.RUN_GRACE_S, token))
    await out.package(host.pool.get(token))
    run = host.pool.run(token)
    assert (run["state"], run["reason"], run["input"]) == (
        "failed",
        "the run ended with no result",
        None,
    )
    assert host.pool.get(token)["status"] == "stopped"


async def test_a_failed_run_keeps_its_spend_and_stops(host, monkeypatch):
    token = await launched(host, monkeypatch)
    path = result(host, token, route="failed", reason="Codex timed out", verdict="")
    await service(host, monkeypatch).package(host.pool.get(token))
    run = host.pool.run(token)
    assert (run["state"], run["reason"], run["input"], run["cached"], run["output"]) == (
        "failed",
        "Codex timed out",
        1000,
        400,
        50,
    )
    assert run["cost"] == 0.002 and not path.exists()
    assert host.pool.get(token)["status"] == "stopped"


@pytest.mark.parametrize(
    ("work", "verdict", "parts"),
    [
        (ISSUE, "pass", ["receipt", "verdict"]),
        (ISSUE, "changes-needed", ["receipt", "findings", "verdict"]),
        (ISSUE, "minor", ["receipt", "findings", "verdict"]),
        (CODE, "pass", ["verdict"]),
        (CODE, "changes-needed", ["findings", "verdict"]),
    ],
)
async def test_a_result_is_delivered_once_through_the_reviewers_door(
    host, monkeypatch, work, verdict, parts
):
    token = await launched(host, monkeypatch, work=work)
    findings = "" if verdict == "pass" else "1. Bug in `a.py:3`: wrong."
    result(host, token, verdict=verdict, findings=findings)
    out = service(host, monkeypatch)
    await out.package(host.pool.get(token))
    asked = out.router.check_request.await_args_list
    assert [call.args[3] for call in asked] == [f"pkg-{token}-{name}" for name in parts]
    answers = host.pool.rows("SELECT * FROM review_answer ORDER BY rowid")
    assert [a["action"] for a in answers] == [
        f"pkg-{token}-{name}" for name in parts if name != "receipt"
    ]
    assert answers[-1]["command"].startswith(f"/reviewed {verdict} {HEAD}")
    if "receipt" in parts:
        text = out.package_receipt.await_args.args[3]
        assert text.startswith(
            f"Acceptance checked for {CODE} at {HEAD} against the walkthrough {WALK}"
            f" and Acceptance v2 ({SNAPSHOT}).\n"
        )
        assert "> /claude must not start a line" in text
    assert host.pool.run(token)["state"] == "delivered"
    assert host.pool.get(token)["status"] == "stopped"
    # A crash before the stop replays the same parts under the same ids: nothing is twice.
    with host.pool.write() as c:
        c.execute("UPDATE review_run SET state='result' WHERE token=?", (token,))
        c.execute("UPDATE review_attempt SET status='running' WHERE token=?", (token,))
    await out.deliver_package(host.pool.get(token), json.loads(host.pool.run(token)["result"]))
    assert len(host.pool.rows("SELECT * FROM review_answer")) == len(answers)
    assert host.pool.run(token)["state"] == "delivered"


async def test_an_uncertain_receipt_stays_unknown_and_the_verdict_goes_on(host, monkeypatch):
    token = await launched(host, monkeypatch)
    result(host, token)
    await service(host, monkeypatch, receipt=("uncertain", "")).package(host.pool.get(token))
    assert host.pool.run(token)["state"] == "delivered"


async def test_a_refused_part_ends_the_attempt_and_tells_the_owner_the_verdict(host, monkeypatch):
    token = await launched(host, monkeypatch)
    result(host, token, verdict="changes-needed", findings="1. Bug in `a.py:3`.")
    out = service(host, monkeypatch, receipt=("failed", "HTTP 422"))
    await out.package(host.pool.get(token))
    assert host.pool.run(token)["state"] == "undelivered"
    assert host.pool.get(token)["status"] == "exhausted"
    (alert,) = host.pool.rows("SELECT reason FROM review_alert WHERE scope=?", (token,))
    assert "changes-needed" in alert["reason"] and "a.py:3" in alert["reason"]
    assert not host.pool.rows("SELECT 1 FROM review_answer")
    # A later tick finds nothing left to send.
    await out.package(host.pool.get(token))
    assert out.package_receipt.await_count == 1


async def test_recovery_raises_no_unconfirmed_alarm_for_a_package_row(host, monkeypatch):
    token = await launched(host, monkeypatch)
    with host.pool.write() as c:
        c.execute("UPDATE review_pool SET phase='draining'")
        c.execute("UPDATE review_attempt SET started=started-1000 WHERE token=?", (token,))
    state = SimpleNamespace(sessions={}, session_key_for_token=lambda token: "")
    out = recovery.Recovery(
        SimpleNamespace(pool=host.pool, policy=host.config), None, state, host.control_db, None
    )
    out.package = AsyncMock()
    await out.tick()
    out.package.assert_awaited_once()
    assert not host.pool.rows("SELECT 1 FROM review_alert WHERE scope=?", (token,))


def settled(host, head, verdict, findings=True, processed=1, body="\n1. Bug."):
    """An earlier head's done attempt with its own answers and standing verdict."""
    from agentdeck import review_history as rh

    pool = host.pool
    token = pool.request(CODE, head, "", {})["token"]
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET status='done' WHERE token=?", (token,))
        if findings:
            c.execute(
                "INSERT INTO review_answer VALUES(?,?,?,?,?)",
                ("f-" + token, token, f"/claude Review of {CODE} at {head}{body}", 1, processed),
            )
        c.execute(
            "INSERT INTO review_answer VALUES(?,?,?,?,?)",
            ("v-" + token, token, f"/reviewed {verdict} {head} {CODE}", 2, processed),
        )
    kind = rh.PASS if verdict == "pass" else rh.CHANGES
    host.control_db.append_review_event(
        CODE, head, kind, f"request:v-{token}:{CODE}", time.time(), {}
    )
    return token


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("whole", True),
        ("pass", False),
        ("no findings", False),
        ("heading only", False),
        ("blank body", False),
        ("unprocessed", False),
        ("newer attempt", False),
        ("other verdict stands", False),
        ("code was cut", False),
        ("issue was cut", False),
        ("evidence missing", False),
        ("same head asked again", False),
    ],
)
def test_a_re_review_builds_only_on_a_whole_earlier_round(host, case, expected):
    """#5553 design 7708820886 items 2 and 5: a round that could not see everything, and
    a review asked again on its own head, are followed by a whole review."""
    from agentdeck import review_history as rh

    old = "cd" * 20
    settled(
        host,
        old,
        "pass" if case == "pass" else "changes-needed",
        findings=case != "no findings",
        processed=0 if case == "unprocessed" else 1,
        body={"heading only": "", "blank body": "\n  \n"}.get(case, "\n1. Bug."),
    )
    if case == "newer attempt":
        host.pool.request(CODE, "ef" * 20, "", {})
        with host.pool.write() as c:
            c.execute("UPDATE review_attempt SET status='exhausted' WHERE head=?", ("ef" * 20,))
    if case == "other verdict stands":
        host.control_db.append_review_event(CODE, old, rh.CHANGES, "late", time.time() + 1, {})
    partial = {
        "code was cut": dict(cut=["a.py"]),
        "issue was cut": dict(condense=["the issue body"]),
        "evidence missing": dict(evidence="missing", missing=["the walkthrough"]),
    }.get(case)
    if partial:
        with host.pool.write() as c:
            c.execute(
                "UPDATE review_attempt SET choice=? WHERE head=?",
                (json.dumps(dict(route="package", **partial)), old),
            )
    if case == "same head asked again":
        settled(host, HEAD, "changes-needed")
    found = host.pool.previous_round(CODE, HEAD)
    assert (found == (old, "1. Bug.")) is expected, found


def router(host, pulls=lambda issue: ["owner/repo#7", "owner/repo#8"]):
    from agentdeck.agent_review import AgentReviewer

    fake = SimpleNamespace(pool=host.pool, policy=host.config, _work_pulls=pulls)
    fake._package = lambda *a: AgentReviewer._package(fake, *a)
    return lambda generation="": AgentReviewer._route(
        fake, dict(model=rp.SOL), "t1", CODE, ISSUE, HEAD, "master", "/work", generation, "light"
    )


@pytest.fixture
def built(monkeypatch):
    from agentdeck import review_package

    calls = []
    package = review_package.Package(review_package.PACKAGE, text="the package", record=RECORD)
    monkeypatch.setattr(review_package, "git", lambda *a: "f" * 40 + "\n")
    monkeypatch.setattr(review_package, "read_issue", lambda issue: ("facts", ""))

    def build(path, **kw):
        calls.append(kw)
        if isinstance(package.text, Exception):
            raise package.text
        return package

    monkeypatch.setattr(review_package, "build", build)
    return package, calls


PACKAGED = dict(
    model=rp.SOL,
    route="package",
    record=RECORD,
    evidence="complete",
    missing=[],
    cut=[],
    condense=[],
)


async def test_a_complete_first_review_goes_to_the_package(host, built):
    package, calls = built
    assert await router(host)() == PACKAGED
    assert rp.package_files(host.config, "t1")[0].read_text() == "the package"
    (kw,) = calls
    assert (kw["base"], kw["pull"], kw["others"], kw["owned"], kw["issue"]) == (
        "f" * 40,
        CODE,
        ("owner/repo#8",),
        True,
        "facts",
    )
    assert kw["issue_error"] == ""
    assert kw["previous"] is None and host.pool.run("t1") is None


def _boom(issue):
    raise RuntimeError("down")


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("retry", PACKAGED),
        ("missing", dict(PACKAGED, record={}, evidence="missing", missing=["the walkthrough"])),
        ("cut", dict(PACKAGED, cut=["a.py"], condense=["the issue body"])),
        ("pulls unread", dict(model=rp.SOL, route="package", failed="RuntimeError: down")),
        ("build error", dict(model=rp.SOL, route="package", failed="RuntimeError: git broke")),
        ("failed", dict(model=rp.SOL, route="package", failed="git exited 128")),
    ],
)
async def test_every_head_takes_the_package_route(host, built, case, expected):
    """#5553 design 7708820886: no head goes to a chat. Missing evidence and cuts ride on
    the choice for delivery's own findings; anything that stops the build is a package
    run failed at once, for the no-verdict path to retry."""
    from agentdeck import review_package
    from agentdeck.work_router import NO_VERDICT

    package, _ = built
    if case == "missing":
        package.missing = ["the walkthrough"]
    if case == "cut":
        package.cut, package.condense = ["a.py"], ["the issue body"]
    if case == "build error":
        package.text = RuntimeError("git broke")
    if case == "failed":
        package.route, package.reason = review_package.FAILED, "git exited 128"
    route = router(host, _boom if case == "pulls unread" else lambda issue: [CODE])
    generation = NO_VERDICT + "x" if case == "retry" else ""
    assert await route(generation) == expected
    assert host.pool.run("t1") is None
    assert rp.package_files(host.config, "t1")[0].exists() is ("failed" not in expected)


async def test_a_package_that_was_not_built_fails_at_once_with_no_unit(host, monkeypatch):
    """Item 3: a failed build dispatches as a failed run; the attempt stops for the
    no-verdict path, and no unit is started."""
    enable(host)
    token, choice = packaged(host)
    choice = dict(choice, failed="RuntimeError: down")
    with host.pool.write() as c:
        c.execute("UPDATE review_attempt SET choice=? WHERE token=?", (json.dumps(choice), token))
    monkeypatch.setattr(rp, "current", AsyncMock(return_value=True))
    monkeypatch.setattr(rp, "matches", lambda *_: True)
    start = Mock()
    monkeypatch.setattr(rp, "start_package", start)
    app = SimpleNamespace(state=host)
    assert (await rp.launch(app, "/work", "prompt", token, choice, AsyncMock()))[0]
    start.assert_not_called()
    run = host.pool.run(token)
    assert (run["state"], run["reason"]) == (
        "failed",
        "the package was not built: RuntimeError: down",
    )
    assert host.pool.get(token)["status"] == "stopped"


def test_the_package_keys_are_not_the_account_choice(host, monkeypatch):
    choice = dict(model=rp.SOL, managed=CODE, pool=ACCOUNT)
    monkeypatch.setattr(rp, "choose", lambda config, target: dict(choice))
    extra = dict(
        route="package",
        record={},
        evidence="missing",
        missing=["x"],
        cut=["a"],
        condense=["b"],
        failed="y",
        preparation="one",
        revision=1,
    )
    assert rp.matches(host.config, dict(choice, **extra))
    assert not rp.matches(host.config, dict(choice, account="other", **extra))


def test_a_package_line_runs_while_its_attempt_does(host):
    from agentdeck.agent_review import AgentReviewer

    token, _ = packaged(host)
    fake = SimpleNamespace(pool=host.pool)
    line = dict(token=token, astra=dict(route="package"), pull=CODE, started=0)
    for status, alive in (("running", True), ("dispatching", True), ("stopped", False)):
        with host.pool.write() as c:
            c.execute("UPDATE review_attempt SET status=? WHERE token=?", (status, token))
        assert AgentReviewer._running(fake, line, time.time()) is alive


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("names another snapshot", "does not name Acceptance v2"),
        ("names none", "does not name Acceptance v2"),
        ("no record", "walkthrough and snapshot are not recorded"),
        ("by comment number", ""),
    ],
)
async def test_a_work_answer_must_be_about_the_record_it_was_told_to_check(
    host, monkeypatch, case, reason
):
    """Review finding 1 at 62e5c70e5: the receipt names the record the deck chose, and an
    answer about another snapshot, or none, posts nothing and goes to the chat retry."""
    token = await launched(host, monkeypatch)
    acceptance = {
        "names another snapshot": "Acceptance v1: B1 met.",
        "names none": "Every case holds.",
        "no record": "Acceptance v2: B1 met.",
        "by comment number": "Snapshot issuecomment-10: B1 met.",
    }[case]
    if case == "no record":
        choice = json.loads(host.pool.get(token)["choice"])
        del choice["record"]
        with host.pool.write() as c:
            c.execute(
                "UPDATE review_attempt SET choice=? WHERE token=?", (json.dumps(choice), token)
            )
    result(host, token, acceptance=acceptance)
    out = service(host, monkeypatch)
    await out.package(host.pool.get(token))
    run = host.pool.run(token)
    if not reason:
        assert run["state"] == "delivered"
        return
    assert (run["state"], run["input"]) == ("failed", 1000) and reason in run["reason"]
    assert out.package_receipt.await_count == 0
    assert not host.pool.rows("SELECT 1 FROM review_answer")
    assert host.pool.get(token)["status"] == "stopped"


async def test_a_pull_request_with_no_work_needs_no_record(host, monkeypatch):
    token = await launched(host, monkeypatch, work=CODE)
    result(host, token, acceptance="Not applicable.")
    await service(host, monkeypatch).package(host.pool.get(token))
    assert host.pool.run(token)["state"] == "delivered"


def _choose(host, token, **extra):
    choice = dict(json.loads(host.pool.get(token)["choice"]), **extra)
    with host.pool.write() as c:
        c.execute("UPDATE review_attempt SET choice=? WHERE token=?", (json.dumps(choice), token))


@pytest.mark.parametrize(
    ("case", "work", "receipt", "deck"),
    [
        (
            "evidence missing",
            ISSUE,
            f"Acceptance not checked for {CODE} at {HEAD}: missing the walkthrough.",
            "- Deck: Post the missing evidence (the walkthrough), then ask for a review again.",
        ),
        (
            "issue unread",
            ISSUE,
            f"Acceptance not checked for {CODE} at {HEAD}: missing the Work's issue",
            "- Deck: The deck could not read the Work's issue (gh api exited 4: no login)."
            " This is the deck's failure, not missing evidence",
        ),
        ("code cut", ISSUE, "Acceptance checked for", "- Deck: Too large to review whole: a.py"),
        ("issue cut", ISSUE, "Acceptance checked for", "- Deck: The Work's issue is too long"),
        ("cut, no Work", CODE, None, "- Deck: Too large to review whole: a.py"),
        ("minor with a cut", ISSUE, "Acceptance checked for", "- Deck: Too large"),
    ],
)
async def test_what_the_review_could_not_read_is_never_a_pass(
    host, monkeypatch, case, work, receipt, deck
):
    """#5553 design 7708820886 items 2 and 4, notes (a) and (c): missing evidence gets an
    addressed "Acceptance not checked" receipt the deck's door takes; cut code or issue text
    gets the deck's finding; each turns a pass into changes-needed. A pull request no Work
    owns gets no receipt."""
    token = await launched(host, monkeypatch, work=work)
    extra = {
        "evidence missing": dict(evidence="missing", missing=["the walkthrough"], record={}),
        # #5563: the deck's own failed read is not evidence for the author to post.
        "issue unread": dict(
            evidence="missing",
            missing=[
                "the Work's issue and its comments: the deck could not read them"
                " (gh api exited 4: no login)"
            ],
            record={},
        ),
        "code cut": dict(evidence="complete", cut=["a.py"]),
        "issue cut": dict(evidence="complete", condense=["the issue body"]),
        "cut, no Work": dict(evidence="not applicable", cut=["a.py"], record={}),
        "minor with a cut": dict(evidence="complete", cut=["a.py"]),
    }[case]
    _choose(host, token, **extra)
    said = (
        "Unknown: no record."
        if case in ("evidence missing", "issue unread")
        else "Acceptance v2: B1 met."
    )
    if case == "minor with a cut":
        result(host, token, verdict="minor", findings="1. Nit in `a.py:3`.", acceptance=said)
    else:
        result(host, token, verdict="pass", acceptance=said)
    out = service(host, monkeypatch)
    await out.package(host.pool.get(token))
    assert host.pool.run(token)["state"] == "delivered"
    asked = [call.args[2] for call in out.router.check_request.await_args_list]
    if receipt is None:
        assert out.package_receipt.await_count == 0 and len(asked) == 2
    else:
        # The door read the receipt as this review's own and left it to the comment ledger.
        (call,) = out.package_receipt.await_args_list
        assert call.args[3].startswith(receipt) and asked[0] == call.args[3]
        if "cut" in case:
            # The receipt itself says what it read was cut (helper finding 4).
            assert "Read cut to fit, so not whole: " in call.args[3].split("\n")[0]
    findings, verdict = asked[-2:]
    assert findings.startswith(f"/claude Review of {CODE} at {HEAD}\n{deck}")
    assert verdict == f"/reviewed changes-needed {HEAD} {CODE}"
    # A replay after a crash sends the same receipt once more to the same ledger id only.
    with host.pool.write() as c:
        c.execute("UPDATE review_run SET state='result' WHERE token=?", (token,))
    await out.deliver_package(host.pool.get(token), json.loads(host.pool.run(token)["result"]))
    assert len(host.pool.rows("SELECT * FROM review_answer")) == 2
    ids = {call.args[2] for call in out.package_receipt.await_args_list}
    assert len(ids) <= 1


@pytest.mark.parametrize(
    "text",
    [
        f"Acceptance not checked for {CODE} at {'0' * 40}: missing the walkthrough.",
        f"Acceptance not checked for owner/repo#9 at {HEAD}: missing the walkthrough.",
    ],
)
async def test_the_door_refuses_a_not_checked_receipt_for_another_head_or_pull(
    host, monkeypatch, text
):
    token = await launched(host, monkeypatch)
    answer = await door(host.pool).check_request(
        "owner/repo", 3, text, f"pkg-{token}-receipt", token
    )
    assert answer == {"outcome": "failed", "detail": "Answer does not name this review"}
