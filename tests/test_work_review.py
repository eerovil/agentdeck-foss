"""One decision for all current pull requests, including across web handover."""

import json
import sqlite3

import pytest

from agentdeck import review_pool, work_review_inputs
from agentdeck import work_review as wr
from agentdeck.db import Db, PullRequestRef
from agentdeck.review_refs import ReviewBusy

AA, BB, CC = ("a" * 40, "b" * 40, "c" * 40)
WORK = "github_issue:o/issue#1"
A, B, C = "o/api#1", "o/client#2", "o/api#3"


def heads(head=AA):
    return {A: ["OPEN", AA], B: ["OPEN", head]}


def allow(c, work, live):
    """The permission for one more review, as the button stored it before #5670."""
    import json

    from agentdeck import final_review

    if row := final_review.frozen(c, work):
        final_review.freeze(c, row)
    c.execute(
        "UPDATE work_review SET request='allowed',granted='allowed',token='',phase='waiting',"
        "verdict='',inputs=? WHERE work=?",
        (json.dumps(dict(inputs={}, granted_for=live)), work),
    )


def link(p):
    repo, _, n = p.partition("#")
    return PullRequestRef(repo, int(n), WORK)


def confirm(db, pull, head):
    data = dict(scope=db.checklist_scope(pull), work=WORK, chat="chat")
    assert db.append_review_event(
        pull, head, "checklist_done", "check:" + pull + head + data["scope"], 1, data
    )


@pytest.fixture
def pair(tmp_path):
    db = Db(tmp_path / "db")
    pool = review_pool.Pool(db.path, "codex:test")
    assert db.register_chat_pull_requests("chat", ["chat"], [link(A), link(B)])
    for p in (A, B):
        confirm(db, p, AA)
    yield db, pool
    db.close()


def prepare(c, refs=(A, B), head=AA, repeat=False):
    inputs = {
        p: dict(state="OPEN", head=head if p == B else AA, base="main", digest=p) for p in refs
    }
    return work_review_inputs.prepare(
        c, WORK, work_review_inputs.snapshot(c, WORK, refs), inputs, "strict", repeat=repeat
    )[0]


def test_atomic_membership_and_handover(pair):
    db, pool = pair
    with pool.write() as c:
        group = prepare(c)
    assert db.register_chat_pull_requests(
        "chat", ["chat"], [PullRequestRef("o/other", 9, "github_issue:o/issue#2")]
    )
    other = Db(db.path)
    other._conn.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON session_pull_requests
        WHEN NEW.number=3 BEGIN SELECT RAISE(ABORT,'failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        other.edit_chat_pulls("chat", ["chat"], [link(A), link(C)], "replace")
    other.close()
    with pool.write() as c:
        assert wr.matches(c, group)
    db.edit_chat_pulls("chat", ["chat"], [link(C)], "add")
    confirm(db, C, AA)
    with pool.write() as c:
        assert not wr.dispatch(c, group, "old", A, 2)
        with pytest.raises(ReviewBusy):
            prepare(c)
        new = prepare(c, (A, B, C))
        assert wr.dispatch(c, new, "new", B, 3)
    db.edit_chat_pulls("chat", ["chat"], [link(C)], "remove")
    assert db.register_chat_pull_requests("chat", ["chat"], [link(C)])
    with pool.write() as c:
        wr.complete(c, new, "new", dict(verdict="pass"), True, 4)
        assert wr.state(c, WORK)["rounds"] == 1
        assert not wr.allows_merge(c, WORK, A, AA, None, False)


@pytest.mark.parametrize("last", ["pass", "changes"])
def test_superseded_results_count_once_without_approval(pair, last):
    """A change during a review voids its answer; a pass still leaves one review (#5671)."""
    _, pool = pair
    with pool.write() as c:
        for i, verdict in enumerate(("changes", last), 1):
            group = prepare(c)
            assert wr.dispatch(c, group, str(i), A, 2 * i)
            for _ in range(2):
                wr.complete(c, group, str(i), dict(verdict=verdict), False, 2 * i + 1)
            row = wr.state(c, WORK)
            assert row["rounds"] == (1 if verdict == "pass" else i)
            assert row["phase"] == "obsolete" and not row["verdict"]
            assert not wr.allows_merge(c, WORK, A, AA, None, False)
        assert wr.dispatch(c, prepare(c), "third", B, 7) == (last == "pass")


@pytest.mark.parametrize("findings", [False, True])
def test_timeout_checks_the_work_before_promising_a_retry(pair, findings):
    db, pool = pair
    facts = dict(number=1, headRefOid=AA, state="OPEN", isDraft=False)

    def message():
        return review_pool.timeout_progress(db.path, A, facts)[0]

    stopped(db, B)
    with pool.write() as c:
        prepare(c)
    assert db.append_review_event(A, AA, "asked", "old", 4)
    claim = pool.claim_retry(A, AA, "manual", legacy=True)
    assert claim
    if findings:
        assert db.append_review_event(A, AA, "findings", "receipt", 5, dict(text="Fix this"))
    blocked = "Review is blocked. Open the Work for the final review decision."
    assert message().endswith(blocked)  # Retry alone.
    attempt = pool.request(A, AA, claim, dict(work=WORK))
    assert message().endswith(blocked)  # Retry and idle attempt.
    with pool.write() as c:
        retry = c.execute("SELECT * FROM review_retry").fetchone()
        assert retry["generation"] == claim
        assert c.execute("SELECT status FROM review_attempt").fetchone()[0] == "waiting"
        c.execute(
            "INSERT INTO review_answer VALUES('pending', ?, 'note', 6, 3)", (attempt["token"],)
        )
    assert "findings awaiting Work delivery" in message() and "Renew" not in message()
    with pool.write() as c:
        c.execute(
            "UPDATE review_answer SET processed=1,command=?", (f"/reviewed pass {AA} {'d' * 64}",)
        )
    assert "verdict saved" in message() and "Renew" not in message()
    with pool.write() as c:
        c.execute("DELETE FROM review_answer")
    assert message().endswith(blocked)
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET generation='other'")
    assert "progress unknown" in message()
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET generation=?,status='running'", (claim,))
    assert "last recorded running" in message()
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET status='waiting'")
        c.execute("UPDATE review_attempt SET context='bad'")
    assert "progress unknown" in message()
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET context=json_object('work',?)", (WORK,))
        allow(c, WORK, heads())
    assert "retry is queued" in message() and "Renew" in message()
    with pool.write() as c:
        c.execute("UPDATE work_review SET granted=''")
        c.execute("DELETE FROM review_retry")
    assert "progress unknown" in message()  # A retry cannot outlive its claim.
    with pool.write() as c:
        c.execute("DELETE FROM review_attempt")
        allow(c, WORK, heads())
        c.execute("INSERT INTO review_retry VALUES(?,?,?,?,?)", retry)
    assert "retry is queued" in message() and "Renew" in message()


@pytest.mark.parametrize("stopped_now", [True, False])
@pytest.mark.parametrize(
    "status,choice,generation",
    [
        ("prepared", "", ""),
        ("prepared", "{}", ""),
        ("prepared", '{"revision":null}', ""),
        ("waiting", "", "other"),
    ],
)
def test_timeout_does_not_infer_a_request_from_the_limit(
    pair, stopped_now, status, choice, generation
):
    db, pool = pair
    facts = dict(number=1, headRefOid=AA, state="OPEN", isDraft=False)
    stopped(db, B)
    with pool.write() as c:
        prepare(c)
        if not stopped_now:
            allow(c, WORK, heads())
    attempt = pool.request(A, AA, generation, dict(work=WORK))
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET status=?,choice=?", (status, choice))
    message = review_pool.timeout_progress(db.path, A, facts)[0]
    assert "progress unknown" in message
    assert "Renew" not in message and "blocked" not in message
    assert pool.get(attempt["token"])["status"] == status


@pytest.mark.parametrize("findings", [False, True])
def test_idle_timeout_requires_the_same_request_and_head(pair, findings):
    db, pool = pair
    facts = dict(number=1, headRefOid=AA, state="OPEN", isDraft=False)

    def check(expected):
        message = review_pool.timeout_progress(db.path, A, facts)[0]
        assert expected in message and "Renew" not in message

    stopped(db, B)
    with pool.write() as c:
        group = prepare(c)
    pool.request(A, AA, "", dict(work=WORK))
    if findings:
        assert db.append_review_event(A, AA, "findings", "receipt", 5, dict(text="Fix this"))
    check("Review is blocked")
    for generation in ("other", "grant-old", "diff-1-old"):
        with pool.write() as c:
            c.execute("UPDATE review_attempt SET generation=?", (generation,))
        check("progress unknown")
    for request in ("old", group["request"]):
        with pool.write() as c:
            choice = json.dumps(dict(group=dict(group, request=request)))
            c.execute(
                "UPDATE review_attempt SET generation='', status='prepared',choice=?", (choice,)
            )
        check("progress unknown" if request == "old" else "Review is blocked")
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET status='waiting',choice=''")
    for context in ({}, dict(work=WORK, observed=-1, candidate=AA), dict(work=WORK + "0")):
        with pool.write() as c:
            c.execute("UPDATE review_attempt SET context=?", (json.dumps(context),))
        check("progress unknown")
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET context=json_object('work',?)", (WORK,))
    for inputs in ({}, {"inputs": {}}, {"granted_for": {A: ["OPEN", BB]}}):
        with pool.write() as c:
            c.execute("UPDATE work_review SET inputs=?", (json.dumps(inputs),))
        check("progress unknown")
    with pool.write() as c:
        c.execute("UPDATE work_review SET inputs=?", (json.dumps(group),))
    assert db.append_review_event(A, AA, "asked", "earlier", 5, dict(request="earlier"))
    check("progress unknown")


def test_one_press_for_two_legacy_holds(pair):
    db, pool = pair
    for p in (A, B):
        for i in (1, 2):
            for kind in ("asked", "changes"):
                assert db.append_review_event(p, AA, kind, f"{p}:{kind}:{i}", i)
    # Population and individual admission must agree without re-reading every
    # registration once for each Work on the front page.
    with pool.write() as c:
        expected = wr.legacy_hold(c, WORK)
        statements = []
        c.set_trace_callback(statements.append)
        assert dict(wr.legacy_holds(c)) == {WORK: expected}
        assert sum("FROM session_pull_requests" in sql for sql in statements) == 1
    limit = wr.owner_limit(db.work_reviews()[WORK], heads())
    assert limit.count == 2 and limit.stopped
    with pool.write() as c:
        allow(c, WORK, heads())
        group = prepare(c)
        assert wr.dispatch(c, group, "shared", A, 3)
        assert not wr.dispatch(c, group, "second", B, 3)
        wr.complete(c, group, "shared", dict(verdict="pass"), True, 4)
        assert wr.state(c, WORK)["rounds"] == 3


def test_one_grant_survives_retry_but_not_push(pair):
    db, pool = pair
    for i in (1, 2):
        with pool.write() as c:
            group = prepare(c, repeat=True)
            assert wr.dispatch(c, group, str(i), A, 2 * i)
            assert not wr.dispatch(c, group, "duplicate", B, 2 * i)
            wr.complete(
                c, group, str(i), dict(verdict="changes", findings="mismatch"), True, 2 * i + 1
            )
            limit = wr.owner_limit(wr.state(c, WORK), heads())
            assert limit.count == i
    assert limit.stopped
    with pool.write() as c:
        allow(c, WORK, heads())
        group = prepare(c)
        assert wr.dispatch(c, group, "third", A, 7, lambda _: ("chat", ["original"]))
        c.execute("UPDATE work_review SET phase='waiting'")
        retry = prepare(c)
        assert retry == group
        assert wr.dispatch(c, retry, "retry", B, 8, lambda _: pytest.fail("retargeted"))
        assert tuple(c.execute("SELECT chat, waits FROM work_review_recipient").fetchone()) == (
            "chat",
            '["original"]',
        )
        wr.complete(c, group, "third", dict(verdict="pass"), True, 9)
        assert wr.state(c, WORK)["phase"] == "running"
        c.execute("UPDATE work_review SET phase='waiting'")
    confirm(db, B, BB)
    with pool.write() as c:
        replacement = prepare(c, head=BB)
        assert not wr.dispatch(c, replacement, "replacement", B, 11)
        assert wr.owner_limit(wr.state(c, WORK), heads(BB)).stopped
        allow(c, WORK, heads(BB))
        replacement = prepare(c, head=BB)
        assert wr.dispatch(c, replacement, "replacement", B, 12)
        wr.complete(c, replacement, "replacement", dict(verdict="pass"), True, 13)
        assert wr.state(c, WORK)["rounds"] == 3


@pytest.mark.parametrize("receipt", ["done", "failed", "uncertain"])
async def test_lead_cleanup_cannot_consume_work_delivery(pair, monkeypatch, receipt):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from agentdeck import review_history, review_recovery

    db, pool = pair
    pool.activate()
    pool.work_pulls = lambda work: (A, B)
    token = pool.request(A, AA, "", dict(work=WORK, digest=A))["token"]
    with pool.write() as c:
        group = prepare(c)
    record = dict(walkthrough="walk", version="v1", snapshot="issuecomment-1")
    group["records"] = {A: record, B: record}
    choice = dict(route="package", group=group, record=record)
    pool.checkout(token, "/work", "/root")
    pool.bind(token, choice, "prompt")
    assert pool.reserve(token, choice, "/work", "prompt") == "prepared"
    hooks = Mock()
    hooks.exists.return_value = False
    hooks.wake_registry.read_requests.return_value = [
        SimpleNamespace(
            kind="review", repository="o/client", number=2, id="original", chat_id="chat"
        ),
        SimpleNamespace(
            kind="review", repository="o/client", number=2, id="other", chat_id="unrelated"
        ),
    ]
    router = Mock()
    router._owner_of_issue.return_value = ("chat", WORK)

    def restart():
        return review_recovery.Recovery(SimpleNamespace(pool=pool), router, Mock(), db, hooks)

    recovery = restart()
    pool.recipient = lambda group: review_pool.group_recipient(
        router._owner_of_issue, hooks.wake_registry, group
    )
    router._owner_of_issue.return_value = None
    assert not pool.dispatch(token, choice, "unit")
    assert pool.get(token)["status"] == "prepared"
    router._owner_of_issue.return_value = ("chat", WORK)
    assert pool.dispatch(token, choice, "unit")
    assert not pool.dispatch(token, choice, "unit")
    report = dict(verdict="pass", acceptance="v1")
    assert pool.run_ended(token, "result", report=report)
    router._owner_of_issue.return_value = None
    hooks.wake_registry.read_requests.return_value.append(
        SimpleNamespace(kind="review", repository="o/client", number=2, id="later", chat_id="chat")
    )
    hooks.schedule.side_effect = db.record_scheduled_message
    monkeypatch.setattr(work_review_inputs, "live", AsyncMock(return_value=True))
    recovery.package_receipt = AsyncMock(return_value=(receipt, "receipt error"))
    recovery.work_notices = AsyncMock()
    await recovery.deliver_package(pool.get(token), report)
    assert pool.get(token)["status"] == "done"
    assert db.work_reviews()[WORK]["rounds"] == 1
    with pool.write() as c:
        for p in (A, B):
            verdict = review_history.standing_verdict(review_pool.review_authority.history(c, p))
            assert wr.allows_merge(c, WORK, p, AA, verdict, False)
    pool.merged(A)
    db.edit_chat_pulls("chat", ["chat"], [link(A)], "remove")
    with pool.write() as c:
        assert not wr.allows_merge(c, WORK, B, AA, verdict, False)
    router._owner_of_issue.return_value = ("different", WORK)
    await restart().work_notices()
    key = "work-review:" + token
    assert db.load_scheduled_message(key).chat_id == "chat"
    assert db.claim_scheduled_message(key)
    await restart().work_notices()
    hooks.wake_registry.answer_reviews.assert_not_called()
    assert db.settle_scheduled_message(key, "delivered")
    hooks.wake_registry.answer_reviews.side_effect = RuntimeError("crash")
    with pytest.raises(RuntimeError):
        await restart().work_notices()
    hooks.wake_registry.answer_reviews.side_effect = None
    await restart().work_notices()
    await restart().work_notices()
    hooks.schedule.assert_called_once()
    assert "obsolete" in hooks.schedule.call_args.args[0].text
    assert hooks.wake_registry.answer_reviews.call_args.kwargs["request_ids"] == {"original"}
    assert hooks.wake_registry.answer_reviews.call_count == 2


@pytest.fixture
def web(pair, tmp_path, monkeypatch):
    """The web process's own parts, whose chat "chat" owns WORK, and one start per call."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentdeck import review_cutover, services_link
    from agentdeck.config import AppConfig
    from agentdeck.models import IssueRef, Session, SessionStatus
    from agentdeck.state import AppState
    from agentdeck.wake_on import WakeOnRegistry, WakeRequest
    from agentdeck.web import services_hooks

    db, pool = pair
    cfg = AppConfig()
    cfg.review.pool_account, cfg.review.reviewer = "codex:test", "codex"
    cfg.review.ledger_file = str(tmp_path / "ledger")
    cfg.chat_board.nudge_state_file = str(tmp_path / "nudges")
    cfg.github_webhook.state_dir = str(tmp_path / "events")
    cfg.poller.root = str(tmp_path / "poller")
    review_cutover.begin(cfg.chat_board)
    pool.activate()
    with review_cutover.fence(cfg.chat_board, True) as path:
        review_cutover.mark(path, "active")
    state = AppState(db=db)
    state.sessions["chat"] = Session("chat", "codex:test", "chat", SessionStatus.LIVE)
    for p in (A, B):
        state.add_pull_request("chat", link(p))
    registry = WakeOnRegistry(tmp_path / "waits.json")
    for name, chat in (("original", "chat"), ("other", "unrelated")):
        registry.add(WakeRequest(name, chat, chat, "review", "o/client", 2))
    app = SimpleNamespace(
        state=SimpleNamespace(
            config=cfg,
            control_db=db,
            app_state=state,
            work_router=services_link.RouterLink(cfg, None, state),
            wake_on=SimpleNamespace(registry=registry),
        )
    )
    units, chats = [], AsyncMock()
    monkeypatch.setattr(review_pool, "current", AsyncMock(return_value=True))
    monkeypatch.setattr(review_pool, "matches", lambda *_: True)
    monkeypatch.setattr(review_pool, "start_package", lambda _, row, __: units.append(row) or True)
    monkeypatch.setattr(services_hooks, "reviewer_hooks", lambda _: dict(start=chats))

    def ready(merged=(), group=True):
        token = pool.request(B, AA, "", dict(work=WORK, digest=B, since=1))["token"]
        choice = dict(managed=B, pool="codex:test", route="package", preparation=token)
        if group:
            inputs = {
                p: dict(state="MERGED" if p in merged else "OPEN", head=AA, base="main", digest=p)
                for p in (A, B)
            }
            with pool.write() as c:
                stamp = work_review_inputs.snapshot(c, WORK, (A, B))
                choice["group"] = work_review_inputs.prepare(c, WORK, stamp, inputs, "strict")[0]
        else:
            assert pool.bind_checklist(token, WORK, db.checklist_scope(B))
        pool.checkout(token, "/work", "/root")
        pool.bind(token, choice, "prompt")
        return token, choice

    async def start(token, choice):
        return await services_hooks.start_reviewer(
            app, "managed", "/work", "prompt", token, astra=choice
        )

    def recipients():
        return [tuple(r) for r in pool.rows("SELECT chat, waits FROM work_review_recipient")]

    yield SimpleNamespace(
        app=app,
        pool=pool,
        units=units,
        ready=ready,
        start=start,
        recipients=recipients,
        own=lambda: state.add_issue("chat", IssueRef("o/issue", 1)),
    )
    chats.assert_not_called()


@pytest.mark.parametrize("merged", [(), (A,)])
async def test_the_web_starts_a_shared_review_for_the_works_chat(web, merged):
    """#5694: only the web starts reviews, and its pool had no way to find the Work's chat."""
    web.own()
    token, choice = web.ready(merged)
    assert await web.start(token, choice) == (True, "package review started")
    assert (await web.start(token, choice))[0]
    assert [row["token"] for row in web.units] == [token]
    assert web.recipients() == [("chat", '["original"]')]


@pytest.mark.parametrize("gap", ["owner", "handed", "router", "waits"])
async def test_a_shared_review_with_no_known_reader_waits_at_no_cost(web, gap, caplog):
    from agentdeck.work_router import HANDED_OVER

    parts = web.app.state
    router, waits = parts.work_router, parts.wake_on.registry.path
    saved = waits.read_text()
    if gap != "owner":
        web.own()
    if gap == "handed":
        router.handed_over.add(HANDED_OVER + WORK)
    elif gap == "router":
        parts.work_router = None
    elif gap == "waits":
        waits.write_text("{broken")
    token, choice = web.ready()
    assert not (await web.start(token, choice))[0]
    row = web.pool.get(token)
    assert (row["status"], row["cost"]) == ("refused", 0)
    assert not web.units and not web.recipients()
    assert ("cannot be read" in caplog.text) is (gap == "waits")
    # Once the reader is known, the waiting review starts once.
    if gap == "owner":
        web.own()
    router.handed_over.discard(HANDED_OVER + WORK)
    parts.work_router = router
    waits.write_text(saved)
    again, choice = web.ready()
    assert again != token
    assert (await web.start(again, choice))[0]
    assert len(web.units) == 1 and web.recipients() == [("chat", '["original"]')]


async def test_a_single_pull_requests_review_never_asks_for_its_reader(web):
    parts = web.app.state
    web.own()
    parts.app_state.remove_pull_request("chat", link(A))
    parts.work_router = None
    parts.wake_on.registry.path.write_text("{broken")
    token, choice = web.ready(group=False)
    assert await web.start(token, choice) == (True, "package review started")
    assert len(web.units) == 1 and not web.recipients()


@pytest.mark.parametrize("lead", [A, B])
async def test_ready_order_and_sibling_push(pair, lead):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    db, pool = pair
    pool.work_pulls = lambda work: (A, B)
    sibling = B if lead == A else A
    facts = {
        p: dict(state="OPEN", headRefOid=AA, baseRefName="main", isDraft=p == sibling)
        for p in (A, B)
    }

    async def read(repo, n):
        return facts[f"{repo}#{n}"]

    manager = SimpleNamespace(
        pool=pool, _read_pull=read, _digest=AsyncMock(return_value=("digest", ""))
    )

    async def collect():
        return await work_review_inputs.collect(manager, WORK, lead, AA, "digest", "strict", False)

    with pytest.raises(ReviewBusy, match="ready"):
        await collect()
    facts[sibling]["isDraft"] = False
    facts[sibling]["headRefOid"] = BB
    with pytest.raises(ReviewBusy, match="checklist"):
        await collect()
    confirm(db, sibling, BB)
    group = await collect()
    assert set(group["inputs"]) == {A, B}
    with pool.write() as c:
        assert wr.dispatch(c, group, "original", lead, 3)
    with pytest.raises(ReviewBusy, match="already"):
        await collect()
    facts[sibling]["headRefOid"] = CC
    with pool.write() as c:
        wr.complete(c, group, "original", dict(verdict="pass"), False, 4)
        assert not wr.state(c, WORK)["verdict"]
    confirm(db, sibling, CC)
    new = await collect()
    assert new["request"] != group["request"]
    assert new["inputs"][lead] == group["inputs"][lead]


def stopped(db, pull, text=""):
    for i in (1, 2):
        for kind in ("asked", "changes"):
            data = dict(text=text) if text else None
            assert db.append_review_event(pull, AA, kind, f"{pull}:{kind}:{i}", i, data)


async def test_a_launch_never_stores_an_older_stop_without_its_findings(pair):
    """#5670: the owner decides on the joined stop's own findings, so nothing prepares over it."""
    from types import SimpleNamespace

    db, pool = pair
    pool.work_pulls = lambda work: (A, B)
    stopped(db, A, "Fix the server")

    async def read(repo, n):
        return dict(state="OPEN")

    manager = SimpleNamespace(pool=pool, _read_pull=read)
    with pytest.raises(ReviewBusy, match="owner's decision"):
        await work_review_inputs.collect(manager, WORK, A, AA, "digest", "strict", False)
    with pool.write() as c:
        assert not wr.state(c, WORK)
        assert "Fix the server" in wr.legacy_hold(c, WORK)["findings"]


@pytest.mark.parametrize("removed", [False, True])
@pytest.mark.parametrize("open_stop", [False, True])
async def test_a_direct_request_reads_a_merge_the_deck_missed(pair, open_stop, removed):
    """#5671: the stop came from a pull request that merged unseen, so it no longer holds."""
    from types import SimpleNamespace

    from agentdeck import review_limit

    db, pool = pair
    pool.work_pulls = lambda work: refs
    stopped(db, B, "Fix the client")
    if open_stop:
        stopped(db, A, "Fix the server")
    assert db.append_review_event(A, AA, "checklist_done", "ready", 9)
    refs = (A, B)
    if removed:
        edit(db, B, "remove")
        refs = (A,)

    async def read(repo, n):
        state = "MERGED" if f"{repo}#{n}" == B else "OPEN"
        return dict(state=state, headRefOid=AA, baseRefName="main", isDraft=False)

    async def digest(*args, **kwargs):
        return "digest", ""

    manager = SimpleNamespace(pool=pool, _read_pull=read, _digest=digest)
    launch = work_review_inputs.collect(manager, WORK, A, AA, "digest", "strict", False)
    if removed:  # Alone in the Work now: its own reviews decide, not a shared one.
        assert await launch is None
        assert not shown(db)
    elif open_stop:
        with pytest.raises(ReviewBusy, match="owner's decision"):
            await launch
    else:
        assert set((await launch)["inputs"]) == set(refs)
    with pool.write() as c:
        assert review_limit.landed(c, (A, B)) == {B}
    if not removed:
        assert shown(db)["rounds"] == (2 if open_stop else 0)


async def test_a_stop_during_the_reads_keeps_the_request_the_owner_decides_on(pair):
    """#5670: the second review ends while a launch reads the pull requests."""
    from types import SimpleNamespace

    db, pool = pair
    pool.work_pulls = lambda work: (A, B)
    with pool.write() as c:
        group = prepare(c)
        assert wr.dispatch(c, group, "one", A, 2)
        wr.complete(c, group, "one", dict(verdict="changes", findings="first"), True, 3)
        group = prepare(c, repeat=True)
        assert wr.dispatch(c, group, "two", A, 4)
    before = []

    async def read(repo, n):
        with pool.write() as c:
            if not before:
                report = dict(verdict="changes", findings="second")
                wr.complete(c, group, "two", report, True, 5)
                before.append(wr.state(c, WORK))
        return dict(state="OPEN", headRefOid=AA, baseRefName="main", isDraft=False)

    async def digest(*args, **kwargs):
        return "digest", ""

    manager = SimpleNamespace(pool=pool, _read_pull=read, _digest=digest)
    with pytest.raises(ReviewBusy, match="owner's decision"):
        await work_review_inputs.collect(manager, WORK, A, AA, "digest", "strict", True)
    with pool.write() as c:
        assert [wr.state(c, WORK)] == before and before[0]["findings"] == "second"


@pytest.mark.parametrize("text", ["first", "Fix the client", "cut", ""])
async def test_the_last_joint_review_promises_a_final_task_only_when_one_comes(
    pair, monkeypatch, text
):
    """#5670: a stopped Work whose findings were cut gets no final task, and is told so."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from agentdeck import final_review, review_history, review_recovery

    db, pool = pair
    findings = review_history.clip_findings("abc" * 25000) if text == "cut" else text
    for i in range(1 if text == "first" else 2):
        with pool.write() as c:
            group = prepare(c, repeat=True)
            assert wr.dispatch(c, group, f"t{i}", A, 2 * i + 2, lambda _: ("chat", []))
            report = dict(verdict="changes", findings=findings)
            wr.complete(c, group, f"t{i}", report, True, 2 * i + 3)
    hooks = Mock()
    hooks.exists.return_value = False
    hooks.schedule.side_effect = db.record_scheduled_message
    monkeypatch.setattr(work_review_inputs, "live", AsyncMock(return_value=True))
    recovery = review_recovery.Recovery(SimpleNamespace(pool=pool), Mock(), Mock(), db, hooks)
    await recovery.work_notices()
    told = hooks.schedule.call_args.args[0].text
    assert ("Follow the final review task" in told) == (text == "Fix the client")
    assert ("merge on GitHub" in told) == (text in ("cut", ""))
    assert ("one new Work review" in told) == (text == "first")
    if text != "first":
        with pool.write() as c:
            c.execute("UPDATE review_attempt SET status='done'")
        pool.work_pulls = lambda work: (A, B)
        pull = SimpleNamespace(ref=A, head=AA)
        task = final_review.prepare(pool, WORK, pull, (A, B))
        assert task["incomplete"] == (text in ("cut", ""))


@pytest.mark.parametrize("lost", [False, True], ids=["findings", "unknown"])
@pytest.mark.parametrize("status", ["MERGED", "CLOSED"])
def test_only_unmerged_history_limits_the_work(pair, status, lost):
    """#5671: a merge ends a pull request's say; closing it does not, nor does a state the
    deck has not read. A row from before review limits says nothing but "unknown"."""
    from agentdeck import review_limit

    db, pool = pair
    stopped(db, B)
    db.drop_review_events(B)
    if lost:
        db._conn.execute("DELETE FROM review_limit_archive")
        db._conn.commit()
    merged = status == "MERGED"
    assert wr.decision(db.work_reviews()[WORK]).stopped  # Not read yet.
    with pool.write() as c:
        inputs = {A: dict(state="OPEN", head=AA), B: dict(state=status, head=AA)}
        c.execute("SAVEPOINT unmarked")  # The live state alone decides at the review's start.
        group, _ = work_review_inputs.prepare(c, WORK, wr.membership(c, WORK)[1], inputs, "strict")
        assert wr.state(c, WORK)["rounds"] == (0 if merged else 2)
        assert wr.dispatch(c, group, "next", A, 3) == merged
        c.execute("ROLLBACK TO unmarked")
        if merged:
            review_limit.note_landed(c, B)
        # Every reader shares this answer: the page, the release and the final review.
        assert bool(wr.legacy_hold(c, WORK)) == bool(dict(wr.legacy_holds(c))) == (not merged)
    assert (WORK in db.work_reviews()) == (not merged)


def test_a_merged_mark_outlives_the_archive_and_spares_the_open_sibling(pair):
    """#5671: the merge can be read before its history is put away, and excuses only itself."""
    from agentdeck import review_limit

    db, pool = pair
    stopped(db, B)
    with pool.write() as c:
        review_limit.note_landed(c, B)
        assert review_limit.landed(c, (A, B)) == {B}
        assert not wr.legacy_hold(c, WORK)
    db.drop_review_events(B)
    assert WORK not in db.work_reviews()
    stopped(db, A)
    assert wr.decision(db.work_reviews()[WORK]).stopped


@pytest.mark.parametrize("reopened", [False, True])
def test_renew_ignores_an_old_work_round(pair, reopened):
    from agentdeck import follow_up_review, work_rounds

    db, pool = pair
    passed_second(pool, db)
    for ref in (A, B):
        db.note_merged_pull(WORK, ref, "main")
    db.register_chat_pull_requests("chat", ["chat"], [link(C)])
    inputs = {
        ref: dict(state="OPEN" if ref == C else "MERGED", head=AA, base="main") for ref in (A, B, C)
    }
    with pool.write() as c:
        prior = wr.state(c, WORK)
        assert prior["membership"] == wr.membership(c, WORK)[1]
        if not reopened:
            c.execute("UPDATE work_review SET began=-1")
            prior["began"] = -1
    if reopened:
        db.start_work_round(WORK, [A, B], work_rounds.REOPENED)
    with pool.write() as c:
        assert wr.state(c, WORK) is None
        before = c.total_changes
        follow_up_review.renew(c, WORK, prior, inputs)
        assert c.total_changes == before
        assert tuple(c.execute("SELECT request,rounds FROM work_review").fetchone()) == (
            prior["request"],
            prior["rounds"],
        )


def passed_second(pool, db):
    """One Work review asks for changes, the next one passes."""
    for i, verdict in enumerate(("changes", "pass"), 1):
        with pool.write() as c:
            group = prepare(c, repeat=True)
            assert wr.dispatch(c, group, str(i), A, 2 * i)
            wr.complete(c, group, str(i), dict(verdict=verdict), True, 2 * i + 1)


@pytest.mark.parametrize("change", ["push", "follow-up", "removed"])
def test_a_pass_leaves_one_review_for_what_changes_after_it(pair, change):
    """#5671: a push (a base merge too), a follow-up or a removal after a pass on the second
    review gets one more; when that one fails, the Work stops."""
    db, pool = pair
    passed_second(pool, db)
    refs, head = (A, B), AA
    if change == "push":
        head = BB
        confirm(db, B, BB)
    else:
        mode = "add" if change == "follow-up" else "remove"
        db.edit_chat_pulls("chat", ["chat"], [link(C if mode == "add" else B)], mode)
        refs = (A, B, C) if mode == "add" else (A,)
        if mode == "add":
            confirm(db, C, AA)
    # A retry of the same request, as after a restart, counts the same.
    for _ in range(2):
        with review_pool.Pool(db.path, "codex:test").write() as c:
            group = prepare(c, refs, head)
            assert wr.state(c, WORK)["rounds"] == 1
    with pool.write() as c:
        assert not wr.allows_merge(c, WORK, A, AA, None, False)
        assert wr.dispatch(c, group, "third", A, 11)
        wr.complete(c, group, "third", dict(verdict="changes"), True, 12)
        assert wr.decision(wr.state(c, WORK)).stopped
        assert not wr.dispatch(c, prepare(c, refs, head, repeat=True), "fourth", A, 13)


@pytest.mark.parametrize("last", ["pass", "changes"])
@pytest.mark.parametrize("route", ["start", "removed"])
def test_an_older_separate_pass_leaves_one_review(pair, last, route):
    """#5671: the first shared review counts a separate pass as one used review at most."""
    db, pool = pair
    for i, kind in enumerate(("changes", last), 1):
        assert db.append_review_event(A, AA, "asked", f"asked:{i}", 2 * i, {"request": str(i)})
        assert db.append_review_event(A, AA, kind, f"answer:{i}", 2 * i + 1, {"request": str(i)})
    refs = (A, B)
    if route == "removed":
        db.edit_chat_pulls("chat", ["chat"], [link(C)], "add")
        db.edit_chat_pulls("chat", ["chat"], [link(A)], "remove")
        refs = (B, C)
        confirm(db, C, AA)
    with pool.write() as c:
        group = prepare(c, refs)
        assert wr.state(c, WORK)["rounds"] == (1 if last == "pass" else 2)
        assert wr.dispatch(c, group, "shared", refs[0], 9) == (last == "pass")


def told(db, p, count=2, text=None):
    """``count`` separate reviews of ``p`` that asked for changes."""
    for i in range(1, count + 1):
        assert db.append_review_event(p, AA, "asked", f"{p}:asked:{i}", i)
        data = dict(text=text or "Fix " + p)
        assert db.append_review_event(p, AA, "changes", f"{p}:changes:{i}", i, data)


def edit(db, p, mode):
    db.edit_chat_pulls("chat", ["chat"], [link(p)], mode)


def shown(db):
    """The Work's row as the Work page reads it, the same as every other reader's."""
    from agentdeck import final_review

    row = db.work_reviews().get(WORK)
    with review_pool.Pool(db.path, "codex:test").write() as c:
        other = final_review.stop_of(c, WORK)
        assert (other or {}).get("request") == (row or {}).get("request")
        assert (other or {}).get("rounds") == (row or {}).get("rounds")
    return row


def merge(pool, p):
    from agentdeck import review_limit

    with pool.write() as c:
        review_limit.note_landed(c, p)


@pytest.mark.parametrize("asked", [False, True], ids=["not-asked", "asked"])
@pytest.mark.parametrize("sibling", [0, 2])
def test_a_list_change_keeps_what_a_removed_pull_request_used(pair, sibling, asked):
    """#5671: a removed pull request's reviews count until it merges; then only the others'
    count, with their own findings. A stop the owner was asked about stays as it was."""
    from types import SimpleNamespace

    from agentdeck import final_review

    db, pool = pair
    pool.work_pulls = lambda work: (A, B)
    edit(db, C, "add")
    told(db, C)
    if sibling:
        told(db, B)
    edit(db, C, "remove")
    row = shown(db)
    assert wr.decision(row).stopped and "Fix " + C in row["findings"]
    if asked:
        pull = SimpleNamespace(ref=B, head=AA)
        with pool.write() as c:
            stamp = wr.membership(c, WORK)[1]
        # A look whose list has changed since stores nothing.
        assert not final_review.prepare(pool, WORK, pull, (A, B), "older")
        assert "removed" in shown(db)
        task = final_review.prepare(pool, WORK, pull, (A, B), stamp)
        assert task["request"] == row["request"]
    db.drop_review_events(C)
    merge(pool, C)
    merge(pool, C)  # A repeated look says the same.
    left = shown(db)
    if asked:
        assert left["request"] == row["request"] and "Fix " + C in left["findings"]
        assert final_review.prepare(pool, WORK, pull, (A, B), stamp) == task
        edit(db, C, "add")
        edit(db, C, "remove")
        assert wr.decision(shown(db)).stopped
    elif sibling:
        assert wr.decision(left).stopped and left["findings"] == "Fix " + B
    else:
        assert not left


def test_each_list_change_adds_to_what_the_removed_ones_used(pair):
    """#5671: one with a single review leaves, then one that used up its two; each merge, in
    either order, takes away only its own, and one that comes back counts as itself."""
    db, pool = pair
    told(db, A, 1)
    edit(db, C, "add")
    edit(db, A, "remove")
    assert shown(db)["rounds"] == 1
    told(db, C)
    edit(db, C, "remove")  # One member left.
    assert wr.decision(shown(db)).stopped
    # What it uses elsewhere after leaving is not this Work's.
    assert db.append_review_event(A, AA, "asked", "elsewhere", 5)
    assert db.append_review_event(A, AA, "changes", "elsewhere-answer", 6, dict(text="x"))
    edit(db, A, "add")
    assert shown(db)["rounds"] == 2
    merge(pool, C)
    assert shown(db)["findings"] == "x"  # A, back in the list, by its own history.
    edit(db, A, "remove")
    assert wr.decision(shown(db)).stopped
    merge(pool, A)
    assert not shown(db)


def test_a_removed_review_nobody_can_read_holds_until_it_merges(pair):
    """#5671: what it asked for is unknown, so no readable sibling may speak for it."""
    from types import SimpleNamespace

    from agentdeck import final_review

    db, pool = pair
    edit(db, C, "add")
    told(db, B)
    told(db, C)
    db.drop_review_events(C)
    db._conn.execute("DELETE FROM review_limit_archive")
    db._conn.commit()
    edit(db, C, "remove")
    pull = SimpleNamespace(ref=B, head=AA)
    assert wr.decision(shown(db)).stopped
    assert not final_review.prepare(pool, WORK, pull, (A, B))
    merge(pool, C)
    assert not final_review.prepare(pool, WORK, pull, (A, B))["incomplete"]
    assert shown(db)["findings"] == "Fix " + B


def test_a_removed_review_kept_only_in_part_holds_until_it_merges(pair):
    """#5671: a cut text makes a task nobody can answer, so its merge must still clear it."""
    from types import SimpleNamespace

    from agentdeck import final_review

    db, pool = pair
    edit(db, C, "add")
    told(db, B)
    told(db, C, text="Fix this" + final_review.CUT)
    edit(db, C, "remove")
    pull = SimpleNamespace(ref=B, head=AA)
    first = final_review.prepare(pool, WORK, pull, (A, B))
    assert first["incomplete"]
    assert final_review.prepare(pool, WORK, pull, (A, B)) == first  # Looked at again: one task.
    assert wr.decision(shown(db)).stopped
    merge(pool, C)
    assert not final_review.prepare(pool, WORK, pull, (A, B))["incomplete"]
    assert shown(db)["findings"] == "Fix " + B


def test_a_stop_stays_shown_and_stored_once_the_last_pull_request_left(pair):
    """#5671: the Work page reads it as the release does; when all that is left merged, the
    removed one that is still open keeps its count."""
    db, pool = pair
    told(db, A)
    edit(db, A, "remove")
    with pool.write() as c:
        wr.release_old(c, WORK, [B])
    edit(db, B, "remove")
    assert wr.decision(shown(db)).stopped
    with pool.write() as c:
        wr.release_old(c, WORK, [])
    edit(db, B, "add")
    assert wr.decision(shown(db)).stopped
    merge(pool, A)
    assert not shown(db)


@pytest.mark.parametrize("case", ["old", "some", "shared", "asked", "adopted", "tasked"])
def test_an_old_count_goes_once_every_pull_request_merged(pair, case):
    """#5671: a count stored before names were kept. The owner chose to let it go when all of
    the Work's pull requests merged; never a shared review's, nor one they were asked on."""
    db, pool = pair
    from agentdeck import final_review

    inputs = {"inputs": {A: {}} if case == "shared" else {}}
    if case == "asked":
        inputs["asked"] = True
    with pool.write() as c:
        stamp = wr.membership(c, WORK)[1]
        c.execute(
            """INSERT INTO work_review
            (work,membership,inputs,request,token,phase,rounds,granted,verdict,findings,began)
            VALUES(?,?,?,?,'','obsolete',2,'','','',0)""",
            (WORK, stamp, json.dumps(inputs), ("a" * (64 if case == "adopted" else 32))),
        )
        if case == "tasked":
            final_review.save(c, A, AA, dict(work=WORK, request="earlier"))
        wr.release_old(c, WORK, [A] if case == "some" else [A, B])
        assert bool(wr.state(c, WORK)) == (case != "old")


def test_original_merge_observation_must_precede_follow_up(pair):
    from agentdeck.follow_up_review import boundary

    db, pool = pair
    inputs = {
        A: dict(state="MERGED", head=AA, base="main"),
        B: dict(state="OPEN", head=BB, base="main"),
        C: dict(state="OPEN", head=CC, base="main"),
    }
    db.note_merged_pull(WORK, A, "main")
    assert db.register_chat_pull_requests("chat", ["chat"], [link(C)])
    with pool.write() as c:
        assert not boundary(c, WORK, inputs)  # B overlapped A.
        c.execute("UPDATE session_pull_requests SET added_at='2025-01-02T00:00:00Z' WHERE number=1")
        c.execute("UPDATE session_pull_requests SET added_at='2025-01-04T00:00:00Z' WHERE number=2")
        c.execute("UPDATE work_merged_pulls SET merged_at='2025-01-04T00:00:00Z'")
        assert not boundary(c, WORK, inputs)  # A tie proves nothing.
        c.execute("UPDATE work_merged_pulls SET merged_at='2025-01-03T00:00:00Z'")
        assert not boundary(c, WORK, {**inputs, A: dict(inputs[A], state="OPEN")})
        assert not boundary(c, WORK, {**inputs, A: dict(inputs[A], base="other")})
        assert set(boundary(c, WORK, inputs)) == {A}


@pytest.mark.parametrize("change", ["readd", "replace", "move", "implicit", "lost"])
def test_registration_evidence_survives_handover(pair, change):
    from agentdeck.db import IssueRef
    from agentdeck.follow_up_review import registrations

    db, pool = pair
    db.record_session_issue("chat", IssueRef("o/issue", 1))
    db.append_chat_leg("chat", "next")

    def evidence():
        with review_pool.Pool(db.path, "codex:test").write() as c:
            return registrations(c, WORK, wr.membership(c, WORK)[0])

    original = evidence()
    assert set(original) == {A, B}
    assert db.register_chat_pull_requests("chat", ["chat", "next"], [link(A)])
    assert evidence() == original
    if change == "implicit":
        db.record_session_pull_request("next", PullRequestRef("o/api", 3))
        assert set(evidence()) == {A, B, C}
        db.delete_session_pull_request("next", link(C))
    elif change == "move":
        assert db.register_chat_pull_requests("next", ["chat", "next"], [link(B)])
    elif change == "lost":
        with pool.write() as c:
            c.execute("DELETE FROM work_review_revision WHERE object=?", ("pr:" + A,))
    else:
        db.edit_chat_pulls("chat", ["chat", "next"], [link(B)], "remove")
        db.note_merged_pull(WORK, A, "main")
        assert db.register_chat_pull_requests(
            "chat", ["chat", "next"], [link(B if change == "readd" else C)]
        )
    assert not evidence()


@pytest.mark.parametrize("mode", ["remove", "replace"])
def test_inferred_member_retirement(pair, mode):
    from agentdeck.db import IssueRef

    db, pool = pair
    db.record_session_issue("chat", IssueRef("o/issue", 1))
    db.record_session_pull_request("chat", PullRequestRef("o/api", 3))
    stopped(db, C)
    db.edit_chat_pulls("chat", ["chat"], [link(C)] if mode == "remove" else [link(A)], mode)
    assert wr.decision(db.work_reviews()[WORK]).stopped


@pytest.mark.parametrize("keys", [["old", "new"], ["new", "old"]])
def test_service_move_keeps_named_assignment(pair, keys):
    db, _ = pair
    unnamed = PullRequestRef("o/api", 3)
    db.record_session_pull_request("old", link(C))
    db.record_session_pull_request("new", unnamed)
    assert db.register_chat_pull_requests("new", keys, [unnamed])
    rows = db.load_session_pull_requests()
    assert rows["new"] == (link(C),) and "old" not in rows


@pytest.mark.parametrize("managed", [True, False])
def test_light_claim_excludes_only_confirmed_settled(pair, managed):
    db, pool = pair
    pool.activate()
    pool.work_pulls = lambda work: (A, B)
    admission = pool if managed else review_pool.Admission(db.path, pool.work_pulls)
    assert db.put_light_review(A, "o/api", {"heads": {AA: {"decision": "light"}}})
    with pool.write() as c:
        refs, stamp = wr.membership(c, WORK)

    def claim(head, settled):
        return admission.claim_merge(
            A, head, "main", None, True, WORK, wr.Members(refs, stamp, settled)
        )

    assert not claim(AA, ())
    assert not claim(BB, (B,))
    assert claim(AA, (B,))


def test_trigger_only_membership_change_invalidates_display(pair):
    db, pool = pair
    with pool.write() as c:
        group = prepare(c)
        assert wr.dispatch(c, group, "token", A, 2)
        wr.complete(c, group, "token", dict(verdict="pass"), True, 3)
    assert not db.work_reviews()[WORK]["stale"]
    db.delete_session_pull_request("chat", link(B))
    db.record_session_pull_request("chat", link(B))
    assert db.work_reviews()[WORK]["stale"]


async def test_merged_context_requires_the_verified_patch(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentdeck import review_refs
    from agentdeck.poller_engine.github import review_diff_digest

    patch = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-before\n+after\n"
    command = AsyncMock(return_value=(0, patch.encode(), b""))
    monkeypatch.setattr(review_refs.gh_cli, "run_once", command)
    monkeypatch.setattr(review_refs, "target_head", AsyncMock(return_value=BB))
    manager = SimpleNamespace(
        _root_of=AsyncMock(return_value="client"), _git=AsyncMock(return_value=(0, ""))
    )
    member = dict(state="MERGED", base="main", head=BB, digest=review_diff_digest(patch))
    group = dict(inputs={A: dict(state="OPEN"), B: member})

    async def paths():
        return await work_review_inputs.repositories(manager, group, A, "api")

    assert (await paths())[B] == ("client", patch)
    for content in (patch.replace("+after", "+changed"), ""):
        command.return_value = (0, content.encode(), b"")
        if not content:
            member["digest"] = review_diff_digest(content)
        with pytest.raises(ReviewBusy, match="Missing merged diff"):
            await paths()
    assert manager._git.await_count == 1


@pytest.mark.parametrize("managed", [True, False])
@pytest.mark.parametrize("outcome", ["merged", "refused"])
def test_claim_protects_inferred_and_explicit_registration_until_resolved(pair, managed, outcome):
    from agentdeck.db import IssueRef

    db, pool = pair
    db.record_session_issue("chat", IssueRef("o/issue", 1))
    pool.work_pulls = lambda work: (A, B)
    admission = pool if managed else review_pool.Admission(db.path, pool.work_pulls)
    for pull in (A, B):
        assert db.put_light_review(
            pull, pull.partition("#")[0], {"heads": {AA: {"decision": "light"}}}
        )
    with pool.write() as c:
        members = wr.Members(*wr.membership(c, WORK))

    def claim():
        return admission.claim_merge(A, AA, "main", None, True, WORK, members)

    action = claim()
    assert action
    admission.merge_failed(A, action, "response lost")
    assert not claim()
    other = Db(db.path)
    try:
        implicit = PullRequestRef("o/api", 3)
        for ref in (link(C), implicit):
            with pytest.raises(sqlite3.IntegrityError, match="merge in progress"):
                other.edit_chat_pulls("chat", ["chat"], [ref], "add")
        other.record_session_pull_request("chat", implicit)
        assert other.load_session_pull_requests()["chat"] == (link(A), link(B))
        with pool.write() as c:
            assert wr.Members(*wr.membership(c, WORK)) == members
        if outcome == "merged":
            admission.merged(A)
        else:
            admission.merge_failed(A, action, "HTTP 409")
        other.edit_chat_pulls("chat", ["chat"], [implicit], "add")
        assert implicit in db.load_session_pull_requests()["chat"]
        assert not claim()
    finally:
        other.close()


def test_a_single_pull_permission_does_not_authorize_an_added_member(pair):
    from agentdeck import review_limit

    db, pool = pair
    db.edit_chat_pulls("chat", ["chat"], [link(B)], "remove")
    stopped(db, A)
    old = review_limit.decision(db.review_events(A))
    data = {"revision": old.revision, "work": WORK}
    db.append_review_event(A, old.head, review_limit.GRANT, "allow:" + old.revision, 5, data)
    assert review_limit.decision(db.review_events(A)).granted
    assert db.register_chat_pull_requests("chat", ["chat"], [link(B)])
    assert wr.decision(db.work_reviews()[WORK]).stopped
    with pool.write() as c:
        with pytest.raises(ReviewBusy, match="checklist"):
            prepare(c)
    confirm(db, B, AA)
    with pool.write() as c:
        group = prepare(c)
        assert not wr.dispatch(c, group, "third", A, 7)
        assert wr.state(c, WORK)["rounds"] == 2


def test_inferred_confirmation_tracks_issue_links_and_topology_only(tmp_path):
    from agentdeck.db import IssueRef

    db = Db(tmp_path / "inferred")
    issue = IssueRef("o/issue", 1)
    db.record_session_issue("one", issue)
    db.register_chat_pull_requests("one", ["one"], [PullRequestRef("o/api", 1)])
    fallback = db.checklist_scope(A, WORK)
    assert fallback
    db.delete_session_issue("one", issue)
    assert not db.checklist_scope(A)
    db.record_session_issue("one", issue)
    again = db.checklist_scope(A, WORK)
    assert again and again != fallback
    db.append_chat_leg("one", "two")
    joined = db.checklist_scope(A, WORK)
    assert joined and joined != again
    db.record_session_issue("two", issue)
    db.delete_session_issue("one", issue)
    other_leg = db.checklist_scope(A, WORK)
    db.register_chat_pull_requests("one", ["one", "two"], [PullRequestRef("o/api", 3)])
    assert other_leg and db.checklist_scope(A, WORK) == other_leg
    for number in (2, 1):
        db._write("UPDATE session_issues SET number=? WHERE session_key='two'", (number,))
    returned = db.checklist_scope(A, WORK)
    assert returned and returned != other_leg
    db.record_session_issue("one", IssueRef("o/issue", 2))
    assert not db.checklist_scope(A)
    db.delete_session_issues("one")
    assert db.checklist_scope(A, WORK) != returned
    db.close()


@pytest.mark.parametrize("verdict", ["pass", "changes"])
@pytest.mark.parametrize("newer", [False, True])
def test_upgrade_honours_running_group_and_explicit_repeat_only(pair, verdict, newer):
    import json

    db, pool = pair
    with pool.write() as c:
        group = prepare(c)
        assert wr.dispatch(c, group, "old", A, 2)
        # Reproduce the database at upgrade with the original selected sequences.
        c.execute("UPDATE review_events SET data='{}' WHERE kind='checklist_done'")
        if newer:
            c.execute(
                "INSERT INTO review_events(pull,head,at,kind,key,data) "
                "VALUES(?,?,3,'checklist_done','fresh',?)",
                (A, AA, json.dumps(dict(scope=wr.checklist_scope(c, A)))),
            )
        wr.complete(c, group, "old", dict(verdict=verdict), True, 3)
        row = wr.state(c, WORK)
        assert row["phase"] == "done" and row["verdict"] == verdict and row["rounds"] == 1
        assert (
            c.execute("SELECT COUNT(*) FROM review_events WHERE kind=?", (verdict,)).fetchone()[0]
            == 2
        )
        with pytest.raises(ReviewBusy, match="checklist"):
            prepare(c)
        with pytest.raises(ReviewBusy, match="checklist"):
            prepare(c, head=BB, repeat=True)
        again = prepare(c, repeat=True)
        assert again == prepare(c, repeat=True)
        assert wr.dispatch(c, again, "again", B, 4)
        wr.complete(c, again, "again", dict(verdict="pass"), True, 5)
        assert wr.state(c, WORK)["rounds"] == 2
    db.edit_chat_pulls("chat", ["chat"], [link(B)], "remove")
    db.edit_chat_pulls("chat", ["chat"], [link(B)], "add")
    with pool.write() as c, pytest.raises(ReviewBusy, match="checklist"):
        prepare(c, repeat=True)


def test_explicit_chat_move_invalidates_confirmation_even_on_return(pair):
    db, pool = pair
    original = db.checklist_scope(A)
    with pool.write() as c:
        group = prepare(c)
        c.execute("INSERT INTO chat_legs VALUES ('other',0,'chat','now')")
        c.execute("DELETE FROM chat_legs WHERE session_key='chat'")
        assert not wr.dispatch(c, group, "stale", A, 1)
        c.execute("INSERT INTO chat_legs VALUES ('chat',0,'chat','now')")
        placed = wr.checklist_scope(c, A)
        for chat in ("other", "chat"):
            c.execute("UPDATE chat_legs SET chat_id=?", (chat,))
        assert wr.checklist_scope(c, A) not in (placed, original)
        assert not wr.checklist_seq(c, WORK, A, AA)


def test_upgrade_does_not_grandfather_a_waiting_group(pair):
    _, pool = pair
    with pool.write() as c:
        group = prepare(c)
        c.execute("UPDATE review_events SET data='{}' WHERE kind='checklist_done'")
        assert not wr.dispatch(c, group, "old", A, 2)
        with pytest.raises(ReviewBusy, match="checklist"):
            prepare(c, repeat=True)
        assert not c.execute("SELECT 1 FROM review_events WHERE kind='asked'").fetchone()


def test_old_grant_without_selected_checklists_needs_fresh_confirmation(pair):
    db, pool = pair
    with pool.write() as c:
        for i in (1, 2):
            group = prepare(c, repeat=True)
            assert wr.dispatch(c, group, str(i), A, 2 * i)
            wr.complete(c, group, str(i), dict(verdict="changes"), True, 2 * i + 1)
        c.execute("UPDATE review_events SET data='{}' WHERE kind='checklist_done'")
        allow(c, WORK, heads())
        with pytest.raises(ReviewBusy, match="checklist"):
            prepare(c, repeat=True)
        assert wr.state(c, WORK)["granted"] == "allowed"
        assert wr.state(c, WORK)["rounds"] == 2
    for pull in (A, B):
        assert db.append_review_event(
            pull,
            AA,
            "checklist_done",
            "new:" + pull,
            6,
            dict(scope=db.checklist_scope(pull), work=WORK, chat="chat"),
        )
    with pool.write() as c:
        assert wr.dispatch(c, prepare(c, repeat=True), "third", A, 7)


@pytest.mark.parametrize(
    "change", ["none", "spent", "removed", "replaced", "late", "open", "closed", "head", "base"]
)
async def test_joint_follow_up_across_restart(pair, change):
    import time
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    db, pool = pair
    passed_second(pool, db)
    d = "o/client#4"
    if change in ("removed", "replaced"):
        temp = link(C if change == "removed" else "o/client#5")
        for mode in ("add", "remove"):
            db.edit_chat_pulls("chat", ["chat"], [temp], mode)
    db.note_merged_pull(WORK, A, "main")
    if change != "late":
        db.note_merged_pull(WORK, B, "main")
    for _ in range(2):
        db.register_chat_pull_requests("chat", ["chat"], [link(C), link(d)])
    if change == "late":
        db.note_merged_pull(WORK, B, "main")
    confirm(db, C, AA)
    confirm(db, d, AA)
    facts = {
        p: dict(
            state="MERGED" if p in (A, B) else "OPEN",
            headRefOid=AA,
            baseRefName="main",
            isDraft=False,
        )
        for p in (A, B, C, d)
    }
    if change in ("open", "closed"):
        facts[B]["state"] = change.upper()
    if change == "head":
        facts[B]["headRefOid"] = BB
    if change == "base":
        facts[B]["baseRefName"] = "other"

    async def read(repo, n):
        return facts[f"{repo}#{n}"]

    async def collect(lead):
        restarted = review_pool.Pool(db.path, "codex:test")
        restarted.work_pulls = lambda work: tuple(facts)
        manager = SimpleNamespace(
            pool=restarted, _read_pull=read, _digest=AsyncMock(return_value=("digest", ""))
        )
        return await work_review_inputs.collect(manager, WORK, lead, AA, "digest", "strict", True)

    eligible = change in ("none", "spent")
    group = await collect(C)
    assert group["inputs"][A]["state"] == "MERGED"
    with pool.write() as c:
        assert wr.state(c, WORK)["rounds"] == int(not eligible)
        assert wr.dispatch(c, group, "new", C, time.time())
        assert not wr.dispatch(c, group, "duplicate", d, time.time())
        wr.complete(c, group, "new", dict(verdict="changes", findings="fix"), True, time.time())
        if change == "spent":
            # Simulate one round carried before the merge evidence was available.
            c.execute("UPDATE work_review SET rounds=2")
    if not eligible:
        with pytest.raises(ReviewBusy, match="owner"):
            await collect(d)
        return
    second = await collect(d)
    with pool.write() as c:
        assert wr.state(c, WORK)["rounds"] == 1
        assert wr.state(c, WORK)["findings"] == "fix"
        assert wr.dispatch(c, second, "again", d, time.time())
        if change == "spent":
            wr.complete(c, second, "again", dict(verdict="changes"), True, time.time())
            assert wr.decision(wr.state(c, WORK)).stopped
            return
        wr.complete(c, second, "again", dict(verdict="pass"), True, time.time())
    for p in (C, d):
        facts[p]["state"] = "MERGED"
        db.note_merged_pull(WORK, p, "main")
    e = "o/api#6"
    db.register_chat_pull_requests("chat", ["chat"], [link(e)])
    confirm(db, e, AA)
    facts[e] = dict(facts[C], state="OPEN")
    await collect(e)
    with pool.write() as c:
        assert wr.state(c, WORK)["rounds"] == 0


@pytest.mark.parametrize(
    ("change", "proof"),
    [
        ({}, True),
        ({"key": "request:pkg-1-verdict:o/client#2"}, True),
        ({"kind": "changes"}, False),
        ({"head": AA}, False),
        ({"data": {"digest": "other patch"}}, False),
        ({"data": {}}, False),
        ({"key": "carried:old"}, False),
        ({"key": "minor-fixed:old"}, False),
        ({"data": {"digest": B, "note": "SHIP"}}, False),
        ({"data": "unreadable"}, False),
        ({"data": "null"}, False),
        ({"data": '["digest"]'}, False),
    ],
)
def test_only_a_reviewers_pass_of_the_merged_patch_is_proof(pair, change, proof):
    """#5727 M2: a pass of another commit or patch, one copied or written by the deck, and a
    record that cannot be read leave the merged code whole."""
    from agentdeck import review_history

    db, pool = pair
    row = dict(head=BB, kind="pass", key="comment:1", data={"digest": B}) | change
    if row["data"] == {"digest": B, "note": "SHIP"}:
        row["data"]["note"] = review_history.SHIP_NOTE
    assert db.append_review_event(B, row["head"], row["kind"], row["key"], 5, {})
    data = row["data"] if isinstance(row["data"], str) else json.dumps(row["data"])
    with pool.write() as c:
        c.execute("UPDATE review_events SET data=? WHERE key=?", (data, row["key"]))
    merged = dict(state="MERGED", head=BB, digest=B)
    group = dict(inputs={A: dict(state="OPEN", head=AA, digest=A), B: merged})
    assert work_review_inputs.proven(pool, group) == ({B} if proof else set())
    group["inputs"][B] = dict(merged, state="OPEN")
    assert not work_review_inputs.proven(pool, group)
    if not proof:
        return
    # An older row of another shape makes the whole history unreadable.
    assert db.append_review_event(B, BB, "findings", "comment:0", 4, {})
    for broken, left in (("null", set()), ("{}", {B})):
        with pool.write() as c:
            c.execute("UPDATE review_events SET data=? WHERE key='comment:0'", (broken,))
        assert work_review_inputs.proven(pool, group | {"inputs": {B: merged}}) == left
    # The merge moves the rows; an answer that came after the pass in the same second ends it.
    group["inputs"][B] = merged
    db.drop_review_events(B)
    assert work_review_inputs.proven(pool, group) == {B}
    assert db.append_review_event(B, BB, "changes", "comment:2", 5, {})
    assert not work_review_inputs.proven(pool, group)


@pytest.mark.parametrize("retry", [False, True])
def test_timeout_says_why_the_waiting_review_is_held(pair, retry):
    """#5727 W1, W2, W3: only this very start's reason is said; no reason, an older start's or
    an unreadable one leaves the text as it was."""
    import time

    db, pool = pair
    facts = dict(number=1, headRefOid=AA, state="OPEN", isDraft=False)
    with pool.write() as c:
        prepare(c)
    generation = ""
    if retry:
        assert db.append_review_event(A, AA, "asked", "old", 4)
        generation = pool.claim_retry(A, AA, "manual", legacy=True)
    token = pool.request(A, AA, generation, dict(work=WORK))["token"]
    key = f"review:{A}@{AA}" + (f"+{generation}" if generation else "")
    entry = dict(intent=token, held="the review text is too long.", held_at=1.0)
    entry["next_at"] = time.time() + 600

    def message(**change):
        starts = {key: entry | change} if change != {"gone": True} else {}
        return review_pool.timeout_progress(db.path, A, facts, starts)[0]

    plain = review_pool.timeout_progress(db.path, A, facts)[0]
    assert ("a retry is queued." if retry else ": queued.") in plain
    held = message()
    assert "queued. " in held and "Renew" in held
    assert "It has not started yet: the review text is too long." in held
    assert "The deck tries again by itself at " in held
    unreadable = [{"next_at": "bad"}, {"next_at": 1e300}]
    for change in ({"gone": True}, {"intent": "older"}, {"held": ""}, *unreadable):
        assert message(**change) == plain
