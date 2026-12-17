"""A review problem reaches the owner only while it is still true after the wait (#5624)."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentdeck import design_review, work_router
from agentdeck import review_pool as rp
from agentdeck import review_recovery as recovery
from agentdeck import review_trouble as rt
from agentdeck.config import AppConfig
from agentdeck.db import Db

ACCOUNT = "codex:test"
CODE = "owner/repo#7"
DESIGN = "design:owner/repo#3"
OPEN = {"state": "OPEN", "isDraft": False}
WORK = {"work": "github_issue:owner/repo#1"}


class Desk:
    """The services sweep with a fake chat, GitHub and account choice."""

    def __init__(self, tmp_path, monkeypatch, db):
        self.config = AppConfig()
        self.config.review.pool_account = ACCOUNT
        self.db = db
        self.pool = rp.Pool(db.path, ACCOUNT)
        self.pool.activate()
        self.sent = []
        self.hooks = SimpleNamespace(
            exists=lambda id: any(m.id == id for m in self.sent), schedule=self._schedule
        )
        self.crash = ""  # where the next schedule dies: before or after it is stored
        self.router = SimpleNamespace(
            pending=work_router.PendingActions(tmp_path / "pending"),
            _design_lock=lambda _: asyncio.Lock(),
            _design=SimpleNamespace(target=AsyncMock(return_value=("url", "55", ""))),
            _owner_of_issue=lambda *_: True,
            _managed_owner=AsyncMock(return_value=None),
            _history=lambda pull: [],
        )
        self.facts = AsyncMock(return_value=OPEN)
        self.closed = AsyncMock(return_value=False)
        self.account = {"account": ACCOUNT}
        monkeypatch.setattr(rt.review_refs, "pull_facts", self.facts)
        monkeypatch.setattr(rt.review_refs, "target_closed", self.closed)
        monkeypatch.setattr("agentdeck.agent_review.astra_choice", lambda *_: self.account)
        for module in (recovery, rt):
            monkeypatch.setattr(module, "deck_chat_session_key", lambda *_: "owner")
        self.restart()

    def restart(self):
        state = SimpleNamespace(
            sessions={}, session_key_for_token=lambda t: t, chat_identity_key=lambda k: k
        )
        manager = SimpleNamespace(pool=self.pool, policy=self.config)
        self.service = recovery.Recovery(manager, self.router, state, self.db, self.hooks)

    def _schedule(self, message):
        crash, self.crash = self.crash, ""
        if crash != "before":
            self.sent.append(message)
        if crash:
            raise RuntimeError("process died")
        return True

    async def sweep(self, *, after=0.0):
        """One sweep, ``after`` seconds later."""
        self.sql("UPDATE review_trouble SET since=since-?", after)
        await self.service.tick()
        await self.service.notices()
        return self.texts

    def sql(self, sql, *args):
        with self.pool.write() as c:
            c.execute(sql, args)

    @property
    def texts(self):
        return [m.text.removeprefix("AgentDeck review notice. ") for m in self.sent]

    @property
    def keys(self):
        return {row["key"] for row in self.pool.rows("SELECT key FROM review_trouble")}

    def answer(self, action="a1", pull=CODE, context=None, command="/claude Review\nBug."):
        token = self.attempt("done", pull, context=context or {})
        self.sql(
            "INSERT INTO review_answer(action,token,command,at) VALUES(?,?,?,1)",
            action,
            token,
            command,
        )
        return token

    def attempt(self, status, target=CODE, head="abc", context=None, age=600.0):
        token = f"t{len(self.pool.rows('SELECT 1 FROM review_attempt'))}-{status}"
        self.sql(
            """INSERT INTO review_attempt(token,target,head,generation,context,status,started,
            stopped) VALUES(?,?,?,'',?,?,?,?)""",
            token,
            target,
            head,
            json.dumps(context or {}),
            status,
            time.time() - age,
            time.time() - age,
        )
        return token

    def event(self, key, pull=CODE, data="{}"):
        self.sql(
            "INSERT INTO review_events(pull,head,at,kind,key,data) VALUES(?,'abc',1,'told',?,?)",
            pull,
            key,
            data,
        )


@pytest.fixture
def desk(tmp_path, monkeypatch):
    db = Db(tmp_path / "db")
    yield Desk(tmp_path, monkeypatch, db)
    db.close()


async def test_an_answer_is_told_once_only_when_still_undelivered(desk):
    """B1, B2, B10: the case that sent most of the false alerts."""
    desk.answer()
    assert await desk.sweep() == []
    assert await desk.sweep(after=rt.WAIT_S - 60) == []
    desk.sql("UPDATE review_answer SET processed=1")
    assert await desk.sweep(after=rt.WAIT_S) == []
    assert desk.keys == set()
    # Undelivered again: a new wait, one notice, and no verdict claimed.
    desk.sql("UPDATE review_answer SET processed=0")
    assert await desk.sweep() == []
    text = f"A review answer for {CODE} is saved but not passed on. Answer a1."
    assert await desk.sweep(after=rt.WAIT_S) == [text]
    assert await desk.sweep(after=rt.WAIT_S) == [text]
    desk.sql("UPDATE review_answer SET processed=1")
    await desk.sweep()
    desk.sql("UPDATE review_answer SET processed=0")
    assert await desk.sweep() == [text]
    assert await desk.sweep(after=rt.WAIT_S) == [text, text]


@pytest.mark.parametrize(
    ("facts", "sent"),
    [
        (OPEN, 1),
        (None, 1),
        (RuntimeError("gh"), 1),
        ({"state": "OPEN", "isDraft": True}, 0),
        ({"state": "MERGED", "isDraft": False}, 0),
        ({"state": "CLOSED", "isDraft": False}, 0),
    ],
)
async def test_only_a_pull_request_someone_waits_for_is_told(desk, facts, sent):
    """B13, B16: an unread pull request counts as waited for; GitHub is read once a wait."""
    desk.facts.side_effect = [facts] * 2
    desk.answer()
    await desk.sweep()
    assert len(await desk.sweep(after=rt.WAIT_S)) == sent
    await desk.sweep()
    assert desk.facts.await_count == 1
    if not sent:
        desk.facts.side_effect = [OPEN]
        assert len(await desk.sweep(after=rt.WAIT_S)) == 1


@pytest.mark.parametrize("receipt", ["findings:a1:told", f"request:a1:{CODE}"])
async def test_an_unread_history_keeps_the_clock_and_sends_nothing(desk, receipt):
    """B14, B17 (design note 1): the live reader answers [] for an unread history, so the
    decision reads it itself. A Work's finding is delivered only by its "told" receipt."""
    desk.answer(context=WORK)
    desk.answer("a2", "owner/repo#8")
    desk.event("broken", data="{not json")
    await desk.sweep()
    assert desk.keys == {"answer:a1", "answer:a2"}
    others = ["A review answer for owner/repo#8 is saved but not passed on. Answer a2."]
    assert await desk.sweep(after=rt.WAIT_S) == others
    desk.sql("DELETE FROM review_events")
    desk.event(receipt)
    told = receipt.endswith("told")
    assert len(await desk.sweep()) == (1 if told else 2)
    assert ("answer:a1" in desk.keys) == (not told)


async def test_a_direct_verdict_receipt_also_ends_the_wait(desk):
    """B17: the other receipt, for an answer that is not a Work's finding. The history is
    stored in lower case, whatever the target says."""
    desk.answer(pull="Owner/Repo#7")
    await desk.sweep()
    desk.event("request:a1:Owner/Repo#7:late")
    assert await desk.sweep(after=rt.WAIT_S) == []
    assert desk.keys == set()


async def test_refused_starts_in_a_row_are_one_problem(desk):
    """B3, B4, B9: timed from the first refusal, whatever is reserved between, and ended by
    a start or a cancel."""
    first = desk.attempt("refused")
    desk.attempt("waiting")
    assert await desk.sweep() == []
    assert desk.keys == {f"start:{first}"}
    desk.sql("UPDATE review_attempt SET status='refused' WHERE status='waiting'")
    again = desk.attempt("prepared")
    desk.sql(
        """INSERT INTO work_actions(action_id,work_id,action,reserved_at,result)
        VALUES('review-start:t1-waiting','','new_chat','','Account changed')"""
    )
    said = [f"The review of {CODE} has not started: its start was refused. Account changed"]
    assert await desk.sweep(after=rt.WAIT_S) == said
    desk.sql("UPDATE work_actions SET result='Another reason'")
    assert await desk.sweep(after=rt.WAIT_S) == said  # a new reason is no new problem
    desk.sql("UPDATE work_actions SET result='Account changed'")
    # Cancelled: the next round that is refused waits from its own start.
    desk.sql("UPDATE review_attempt SET status='cancelled' WHERE token=?", again)
    await desk.sweep()
    assert desk.keys == set()
    later = desk.attempt("refused")
    started = desk.attempt("waiting")
    assert await desk.sweep() == said
    assert desk.keys == {f"start:{later}"}
    desk.sql("UPDATE review_attempt SET status='done' WHERE token=?", started)
    assert await desk.sweep(after=rt.WAIT_S) == said


async def test_a_review_no_account_can_run_is_told(desk):
    """B4; a normal wait in the queue is no problem, and unread accounts send nothing."""
    desk.attempt("waiting")
    await desk.sweep()
    assert desk.keys == set()
    desk.account = None
    await desk.sweep()
    assert len(desk.keys) == 1
    desk.config = desk.service.troubles.config = None  # unreadable
    assert await desk.sweep(after=rt.WAIT_S) == []
    assert len(desk.keys) == 1
    desk.config = desk.service.troubles.config = AppConfig()
    assert await desk.sweep() == [
        f"The review of {CODE} has not started: no {rp.SOL} account can run it."
    ]


async def test_a_replaced_head_or_closed_design_is_not_told(desk):
    """B16 for a start: only the newest attempt of a target counts."""
    desk.attempt("refused", head="old")
    desk.attempt("done", head="new")
    desk.attempt("refused", DESIGN, "comment-55")
    desk.attempt("waiting", DESIGN, "comment-55", {"checkout": "/src"})
    desk.closed.return_value = True
    await desk.sweep()
    assert len(desk.keys) == 1
    assert await desk.sweep(after=rt.WAIT_S) == []


@pytest.mark.parametrize("head", ["abc", "old"])
@pytest.mark.parametrize("facts", [OPEN, {"state": "OPEN", "isDraft": True}, {"state": "MERGED"}])
async def test_a_start_that_stalls_after_a_refusal_is_one_problem(desk, facts, head):
    """B3, B4, B16: one notice, timed from the refusal, and none for a draft or merged one
    until the review is running. A stalled start is told during a handoff too, and when a
    newer head has its own attempt."""
    first = desk.attempt("refused", head=head)
    stuck = desk.attempt("dispatching", head=head)
    if head == "old":
        desk.attempt("waiting")
    desk.facts.return_value = facts
    await desk.sweep()
    assert desk.keys == {f"start:{first}"}
    desk.sql("UPDATE review_pool SET phase='draining'")
    said = [f"Unconfirmed review of {CODE}. Check {stuck}."]
    for _ in range(2):
        assert await desk.sweep(after=rt.WAIT_S) == (said if facts == OPEN else [])
    # Accepted with its chat still missing, it is the same problem, and no longer filtered.
    desk.sql("UPDATE review_attempt SET status='running' WHERE token=?", stuck)
    desk.sql("UPDATE review_pool SET phase='active'")
    for _ in range(2):
        assert await desk.sweep(after=rt.WAIT_S) == said


@pytest.mark.parametrize("refusal", [True, False])
async def test_a_start_is_told_once_in_all_its_states(desk, refusal):
    """B3, B4: first told as refused or stalled, then not again until its chat is there."""
    first = desk.attempt("refused" if refusal else "dispatching")
    await desk.sweep()
    assert len(await desk.sweep(after=rt.WAIT_S)) == 1
    token = desk.attempt("dispatching", age=0) if refusal else first
    for status, age in (("dispatching", 0), ("running", 0), ("running", 600)):
        desk.sql(
            "UPDATE review_attempt SET status=?,started=? WHERE token=?",
            status,
            time.time() - age,
            token,
        )
        for _ in range(2):
            assert len(await desk.sweep(after=rt.WAIT_S)) == 1, (status, age)
        assert desk.keys == {f"start:{first}"}
    desk.service.state.sessions[token] = SimpleNamespace(last_text="")
    await desk.sweep()
    assert desk.keys == set()


@pytest.mark.parametrize("status", ["dispatching", "running"])
@pytest.mark.parametrize("age", [0, 600])
async def test_a_found_chat_ends_the_refusal_before_it_is_told(desk, status, age):
    """B3: also when recovery did not get to record the start. The next refusal is new."""
    desk.service.tick = AsyncMock()
    desk.attempt("refused")
    await desk.sweep()
    started = desk.attempt(status, age=age)
    desk.service.state.sessions[started] = SimpleNamespace(last_text="")
    assert await desk.sweep(after=rt.WAIT_S) == []
    assert desk.keys == set()
    later = desk.attempt("refused")
    assert await desk.sweep() == []
    assert desk.keys == {f"start:{later}"}
    assert len(await desk.sweep(after=rt.WAIT_S)) == 1


async def test_a_package_review_that_never_started_is_told(desk):
    """Its unit decides about a running one; one still being started has no unit."""
    desk.service.package = AsyncMock()
    desk.attempt("running", "owner/repo#8")
    stuck = desk.attempt("dispatching")
    desk.sql("UPDATE review_attempt SET choice=?", json.dumps({"route": "package"}))
    await desk.sweep()
    said = [f"Unconfirmed review of {CODE}. Check {stuck}."]
    assert await desk.sweep(after=rt.WAIT_S) == said


@pytest.mark.parametrize("verified", [True, False])
async def test_a_stopped_review_is_told_unless_its_verdict_is_found(desk, verified):
    """B5: the stuck review the owner must still hear about."""
    token = desk.attempt("stopped")
    desk.service.finish = AsyncMock(side_effect=RuntimeError("Missing review history"))
    assert await desk.sweep() == []
    if verified:
        desk.sql("UPDATE review_attempt SET status='done' WHERE token=?", token)
    stuck = f"Could not verify the verdict for {CODE}. Review held. Missing review history"
    for _ in range(2):
        assert await desk.sweep(after=rt.WAIT_S) == ([] if verified else [stuck])


async def test_unconfirmed_merge_and_transfer_problems(desk):
    """B15: a stuck target keeps its clock while a sibling goes through."""
    running = desk.attempt("running")
    desk.sql("INSERT INTO review_merge VALUES(?,'abc','main','m1')", CODE)
    payload = json.dumps([["owner/repo#8", "x"], ["owner/repo#9", "x"]])
    desk.sql("INSERT INTO review_transfer VALUES('s',?,'queued')", payload)
    desk.service.transfer_code = AsyncMock(side_effect=RuntimeError("no owner"))
    await desk.sweep()
    assert desk.keys == {
        f"start:{running}",
        "merge:m1",
        "transfer:s:owner/repo#8",
        "transfer:s:owner/repo#9",
    }

    async def only_nine(target, head, source):
        if target.endswith("#8"):
            raise RuntimeError("no owner")

    desk.service.transfer_code = only_nine
    assert sorted(await desk.sweep(after=rt.WAIT_S)) == [
        "Transfer held for owner/repo#8 at x. no owner",
        f"Unconfirmed review of {CODE}. Check {running}.",
        f"Verify merge of {CODE} into main before releasing m1.",
    ]
    desk.service.state.sessions[running] = SimpleNamespace(last_text="")
    desk.sql("DELETE FROM review_merge")
    desk.service.transfer_code = AsyncMock()
    assert len(await desk.sweep(after=rt.WAIT_S)) == 3
    assert desk.keys == set()


@pytest.mark.parametrize("end", ["stuck", "queued", "cancelled"])
async def test_a_design_whose_comments_stay_unread_is_told(desk, end):
    """B18 (design note 2): there is no queue entry yet, and the step itself succeeds."""
    desk.attempt("waiting", DESIGN, "comment-55", {"checkout": "/src"})
    sibling = "design:owner/repo#4"
    unread = design_review.Refused("comments could not be read", 503, design_review.UNREAD)

    async def target(ref):
        if ref.endswith("#3"):
            raise unread
        return "url", "66", ""

    desk.router._design.target = target
    await desk.sweep()
    key = "design:owner/repo#3:55"
    assert desk.keys == {key}
    desk.attempt("waiting", sibling, "comment-66", {"checkout": "/src"})
    await desk.sweep()
    assert sibling in desk.router.pending.entries
    assert desk.keys == {key}
    design, desk.router._design = desk.router._design, None
    await desk.sweep()  # nothing was looked at: the clock is kept
    desk.router._design = design
    assert desk.keys == {key}
    if end != "stuck":
        newest = "55" if end == "queued" else "99"
        desk.router._design.target = AsyncMock(return_value=("url", newest, ""))
    said = ["Design review of owner/repo#3:55 is not queued. comments could not be read"]
    for _ in range(2):
        assert await desk.sweep(after=rt.WAIT_S) == (said if end == "stuck" else [])
    assert desk.keys == ({key} if end == "stuck" else set())


async def test_a_design_chat_without_a_verdict_is_told(desk):
    """B15, B16: the design whose chat ran and left no verdict, unless its issue closed."""
    entry = dict(kind="design", issue="owner/repo#3", comment="55", chat="codex#1")
    desk.router.pending.put(DESIGN, entry, time.time())
    await desk.sweep()
    desk.closed.return_value = True
    assert await desk.sweep(after=rt.WAIT_S) == []
    desk.closed.return_value = False
    said = ["Verify original review verdict for codex#1"]
    assert await desk.sweep(after=rt.WAIT_S) == said
    desk.router.pending.put(DESIGN, entry | {"verdict_comment": "9"}, time.time(), replace=True)
    assert await desk.sweep(after=rt.WAIT_S) == said
    assert desk.keys == set()


@pytest.mark.parametrize("broken", ["transfer", "ledger"])
async def test_a_design_step_that_fails_silences_only_its_own_designs(desk, broken):
    """B8, B15, B18: each design depends on one step, or on none."""
    entry = dict(kind="design", issue="owner/repo#3", comment="55", chat="codex#1")
    desk.router.pending.put(DESIGN, entry, time.time())
    moving = dict(kind="design", issue="owner/repo#5", comment="5")
    desk.router.pending.put("design:owner/repo#5", moving, time.time())
    desk.attempt("waiting", "design:owner/repo#4", "comment-55", {"checkout": "/src"})
    unread = design_review.Refused("unread", 503, design_review.UNREAD)
    desk.router._design.target = AsyncMock(side_effect=unread)
    desk.service.transfer_design = AsyncMock(side_effect=RuntimeError("no owner"))
    await desk.sweep()
    keys = {f"design:owner/repo#{n}" for n in ("3:55", "4:55", "5:5")}
    assert desk.keys == keys
    if broken == "transfer":
        desk.sql("INSERT INTO review_transfer VALUES('s','not json','queued')")
    else:
        desk.service.tick = AsyncMock()  # the sweep died before recovery
    chat = "Verify original review verdict for codex#1"
    waiting = "Design review of owner/repo#4:55 is not queued. unread"
    said = [chat, waiting] if broken == "transfer" else [chat]
    assert sorted(await desk.sweep(after=rt.WAIT_S)) == sorted(said)
    assert keys <= desk.keys


async def test_one_failure_hides_no_other_notice(desk, monkeypatch):
    """B6, B7, B8: a final alert goes at once; a failed step, an unread queue and an unread
    kind of problem each leave the rest alone."""
    desk.sql("INSERT INTO review_alert(id,scope,reason) VALUES('review-old','x','final')")
    desk.answer()
    desk.service.reconcile_merges = broken = AsyncMock(side_effect=RuntimeError("boom"))
    broken.__name__ = "reconcile_merges"
    desk.router.pending.path.write_text("not json")
    monkeypatch.setattr(desk.service.troubles, "_merges", lambda *_: 1 / 0)
    assert await desk.sweep() == ["final"]
    assert desk.keys == {"answer:a1", "pass:reconcile_merges", "pass:pending reviews"}
    texts = await desk.sweep(after=rt.WAIT_S)
    assert len(texts) == 4
    assert "Review recovery incomplete: reconcile merges. boom" in texts
    # A sweep that died before recovery knows nothing new, so nothing is dropped.
    await desk.service.notices()
    assert len(desk.keys) == 3
    broken.side_effect = None
    desk.router.pending.path.write_text('{"pending": {}}')
    await desk.sweep()
    assert desk.keys == {"answer:a1"}


@pytest.mark.parametrize("crash", ["before", "after"])
async def test_a_crash_while_sending_sends_exactly_once(desk, crash):
    """B11: the problem may even end between the decision and the restart."""
    desk.answer()
    await desk.sweep()
    desk.crash = crash
    await desk.sweep(after=rt.WAIT_S)
    desk.sql("UPDATE review_answer SET processed=1")
    desk.restart()
    for _ in range(3):
        assert len(await desk.sweep()) == 1
    assert desk.keys == set()


async def test_an_answer_delivered_just_before_the_decision_is_not_told(desk):
    """B12: GitHub is read between the two looks at the stored state."""
    desk.answer()
    await desk.sweep()

    async def delivered_meanwhile(*_):
        desk.sql("UPDATE review_answer SET processed=1")
        return OPEN

    desk.facts.side_effect = delivered_meanwhile
    assert await desk.sweep(after=rt.WAIT_S) == []
    # Undelivered again before the next sweep: a new wait, not what was left of the old one.
    desk.sql("UPDATE review_answer SET processed=0")
    desk.facts.side_effect = None
    assert await desk.sweep() == []
    assert len(await desk.sweep(after=rt.WAIT_S)) == 1


async def test_nothing_is_decided_without_a_chat_or_during_a_handoff(desk, monkeypatch):
    desk.answer()
    await desk.sweep()
    desk.sql("UPDATE review_pool SET phase='draining'")
    assert await desk.sweep(after=rt.WAIT_S) == []
    assert desk.keys == {"answer:a1"}
    desk.sql("UPDATE review_pool SET phase='active'")
    monkeypatch.setattr(rt, "deck_chat_session_key", lambda *_: "")
    assert await desk.sweep() == []
    assert desk.pool.rows("SELECT state FROM review_trouble")[0][0] == "open"
    monkeypatch.setattr(rt, "deck_chat_session_key", lambda *_: "owner")
    assert len(await desk.sweep()) == 1
