"""The Work Controller (#5822): acceptance cases A1–A27 against a real store and fake edges.

GitHub, the web and the reviewer are fakes that record each call; the store is the real
``WorkStore`` on a temporary database that also holds the deck's own tables, so a delivery
writes the real outbox row.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from chat_rows import tie

from agentdeck.agent_guide.first_message import write
from agentdeck.agent_review import token_tag
from agentdeck.config import WorkControllerConfig, WorkControllerRepository, WorkControllerTest
from agentdeck.core.door import Door, OtherContent
from agentdeck.db import Db
from agentdeck.work_controller import policy as p
from agentdeck.work_controller.controller import Controller, Unreachable
from agentdeck.work_controller.github import IssueFact, WriteOutcome, merge_outcome, update_outcome
from agentdeck.work_controller.store import Refused, WorkStore
from agentdeck.work_threads import ThreadLink

REPO = "acme/widgets"
ISSUE = f"{REPO}#7"
WORK = f"github_issue:{ISSUE}"
PULL = f"{REPO}#40"
HEAD = "a" * 40
HEAD2 = "b" * 40
TARGET = "t" * 40
START = p.start_intent(WORK)
FIRST = p.first_review_intent(WORK, PULL)
MAIN = "claude_code:alt:main-1"


def _flat(text: str) -> str:
    """Its paragraphs, each on one line."""
    return "\n\n".join(" ".join(part.split()) for part in text.split("\n\n"))



class FakeGitHub:
    def __init__(self) -> None:
        self.issues = {ISSUE: IssueFact("open", frozenset({"agent"}))}
        self.deps: dict[str, tuple | None] = {}
        self.pulls: dict[str, p.PullFact | None] = {}
        self.checks_by_sha: dict[str, dict | None] = {}
        self.branch_pulls: list | None = []
        self.create_answer: WriteOutcome | None = None
        self.merge_answers: list[WriteOutcome] = []
        self.close_answers: list[WriteOutcome] = []
        self.calls: list[tuple] = []
        self.create_gate: asyncio.Event | None = None
        self.bodies: list[str] = []
        self.merge_gate = None
        self.compared = 0
        #: ``pull -> (status, target sha)`` of its compare with the target; up to date by
        #: default (#5825).
        self.compares: dict[str, tuple | None] = {}
        self.parents_of: dict[str, tuple | None] = {}
        #: ``issue -> its GitHub parent`` (an epic, #5910); none by default.
        self.epics: dict[str, str] = {}
        self.update_answers: list[WriteOutcome] = []
        #: Whether an accepted update shows its new head at once, as GitHub's later push does.
        self.apply_updates = True

    async def compare(self, repository, target, head):
        self.compared += 1
        return self.compares.get(f"{repository}#{_number_of(self, head)}", ("ahead", TARGET))

    async def parents(self, repository, sha):
        self.calls.append(("parents", sha))
        return self.parents_of.get(sha)

    async def update_branch(self, pull, head):
        self.calls.append(("update", pull, head))
        answer = self.update_answers.pop(0) if self.update_answers else WriteOutcome("done", {})
        if answer.state == "done" and self.apply_updates:
            self.land_update(pull)
        return answer

    def land_update(self, pull, new_head=None):
        """GitHub's own merge of the target into the branch: a new head whose parents are
        the old head and the target commit it compared."""
        fact = self.pulls[pull]
        target = (self.compares.get(pull) or ("", TARGET))[1]
        new_head = new_head or (fact.head[:39] + "u")
        self.parents_of[new_head] = (fact.head, target)
        self.pulls[pull] = replace(fact, head=new_head)
        self.compares[pull] = ("ahead", target)
        self.checks_by_sha[new_head] = {"ci": "success"}
        return new_head

    async def issue(self, issue):
        return self.issues.get(issue)

    async def parent(self, issue):
        self.calls.append(("parent", issue))
        return self.epics.get(issue, "")

    async def blocked_by(self, issue):
        return self.deps.get(issue, ())

    async def labelled_open_issues(self, repository, label):
        return [
            i
            for i, f in self.issues.items()
            if i.startswith(repository + "#") and f.state == "open" and label in f.labels
        ]

    async def pull(self, pull):
        return self.pulls.get(pull)

    async def checks(self, repository, sha):
        return self.checks_by_sha.get(sha)

    async def open_pulls_from_branch(self, repository, branch, base):
        self.calls.append(("branch", repository, branch, base))
        return None if self.branch_pulls is None else list(self.branch_pulls)

    async def create_pull(self, repository, head, base, title, body, draft=False):
        self.calls.append(("create", repository, head, base))
        self.bodies.append(body)
        if self.create_gate is not None:
            await self.create_gate.wait()
        answer = self.create_answer or WriteOutcome("done", {"pull": PULL})
        if answer.state == "done":
            self.pulls[answer.detail["pull"]] = p.PullFact(
                answer.detail["pull"], "OPEN", draft, HEAD, base
            )
        return answer

    async def merge(self, pull, head, method):
        self.calls.append(("merge", pull, head, method))
        if self.merge_gate is not None:
            await self.merge_gate(pull)
        answer = (
            self.merge_answers.pop(0)
            if self.merge_answers
            else WriteOutcome("done", {"sha": "m" * 40})
        )
        if answer.state == "done":
            self.pulls[pull] = replace(self.pulls[pull], state="MERGED", merge_sha="m" * 40)
        return answer

    async def close_issue(self, issue):
        self.calls.append(("close", issue))
        answer = self.close_answers.pop(0) if self.close_answers else WriteOutcome("done", {})
        if answer.state == "done":
            self.issues[issue] = replace(self.issues[issue], state="closed")
        return answer

    def count(self, kind):
        return sum(1 for c in self.calls if c[0] == kind)


class FakeWeb:
    """The web's internal routes: flips the attempt to ``sent`` as the web does, then binds
    its token to a session key the way the runtime does once the chat exists."""

    def __init__(self, store: WorkStore) -> None:
        self.store = store
        self.starts: list[tuple] = []
        self.texts: list[str] = []
        self.answer: dict | None = None
        self.bind = True
        self.unreachable = False
        self.chats: dict[str, str] = {}
        #: The time the web writes as it marks a start sent (#6917); None: as before that.
        self.sent_at: float | None = 1000.0

    async def start_chat(self, attempt, account, cwd, text, role, token="", model="", effort=""):
        if self.unreachable:
            raise Unreachable("down")
        if self.answer and self.answer.get("refused"):
            return dict(self.answer)
        if not self.store.mark_sent(attempt, self.sent_at and {"sent_at": self.sent_at}):
            return {"sent": False, "started": None, "why": "already sent"}
        self.starts.append((attempt, account, role))
        self.texts.append(text)
        if self.answer is not None:
            return dict(self.answer)
        if self.bind:
            key = MAIN if attempt == START else f"claude_code:alt:main-{attempt.rsplit('#')[-1]}"
            bind(self.store, token or attempt, key if role == "work" else f"rev:{attempt}")
        return {"sent": True, "started": True}

    async def status(self, tokens):
        found = self.store.bound(list(tokens))
        return {
            t: {
                "session_key": found.get(t, ""),
                "chat_id": self.chats.get(t, found.get(t, "")),
            }
            for t in tokens
        }


class FakeReviewer:
    def __init__(self, web: FakeWeb) -> None:
        self.web = web
        self.started: list[tuple] = []
        self.tokens: dict[str, str] = {}
        self.designs: list[tuple] = []
        self.design_checkouts: list[str] = []
        self.design_error: Exception | None = None

    async def start(self, pull, work, *, note, expected_head, token):
        attempt = p.attempt_of_token(token)
        assert attempt != token  # a review starts under its one-time token, not its id
        self.started.append((pull, expected_head, attempt))
        self.tokens[attempt] = token
        await self.web.start_chat(attempt, "claude_code:alt", "/tmp", "review", "reviewer", token)

    async def start_design(self, issue, design_url, *, token, checkout="", astra=None):
        attempt = p.attempt_of_token(token)
        assert attempt != token
        if self.design_error is not None:
            raise self.design_error
        self.designs.append((issue, design_url, attempt, astra))
        self.design_checkouts.append(checkout)
        account = astra["account"] if astra else "claude_code:alt"
        await self.web.start_chat(attempt, account, "/tmp", "design", "design", token)


def _number_of(github: FakeGitHub, head: str) -> str:
    """The pull request whose head is ``head``, for the fake's compare."""
    for pull, fact in github.pulls.items():
        if fact is not None and fact.head == head:
            return pull.partition("#")[2]
    return ""


def bind(store: WorkStore, token: str, key: str) -> None:
    with store._tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO session_tokens(token, session_key, created_at) VALUES (?,?,?)",
            (token, key, datetime.now(UTC).isoformat()),
        )


def test_a_repository_lists_its_tests_by_distinct_name_each_with_a_command():
    repo = WorkControllerRepository(
        repository="o/r", tests=[{"name": " unit ", "command": ["pytest", "-q"]}]
    )
    assert (repo.tests[0].name, repo.tests[0].directory, repo.tests[0].lane) == (
        "unit",
        ".",
        "local",
    )
    for tests in (
        [{"name": "unit", "command": ["a"]}, {"name": "unit", "command": ["b"]}],
        [{"name": "", "command": ["a"]}],
        [{"name": "unit", "command": []}],
        [{"name": "unit", "command": [" "]}],
    ):
        with pytest.raises(ValueError):
            WorkControllerRepository(repository="o/r", tests=tests)


def test_the_store_opens_the_decks_file_under_home_not_a_folder_named_tilde(tmp_path, monkeypatch):
    # #5825: the default path starts with ``~``; the web and the deck read the expanded file.
    monkeypatch.setenv("HOME", str(tmp_path))
    store = WorkStore("~/deck.db")
    assert store.path == tmp_path / "deck.db" and store.path.is_file()


def test_the_controller_opens_the_decks_one_schema_not_a_copy_of_its_own(tmp_path):
    # Owner pick on #5822: the Controller's tables belong to the deck's schema and its
    # ordered migrations; opening the store first must still give the deck's whole shape.
    store = WorkStore(tmp_path / "deck.db")
    with store._tx() as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        migrated = c.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    assert {
        "works",
        "work_actions",
        "session_tokens",
        "work_pull_links",
        "account_new_chat_defaults",
    } <= tables
    assert migrated > 0


def _commit_levels(store):
    """The disk-sync level of each commit from now on: 1 is NORMAL, 2 (FULL) waits for the disk."""
    levels, level = [], store._conn.execute("PRAGMA synchronous").fetchone()[0]

    def seen(statement):
        nonlocal level
        if statement.startswith("PRAGMA synchronous = "):
            level = {"NORMAL": 1, "FULL": 2}[statement.rsplit(" ", 1)[-1]]
        elif statement == "COMMIT":
            levels.append(level)

    store._conn.set_trace_callback(seen)
    return levels


def test_6614_only_the_writes_that_stop_a_second_agent_wait_for_the_disk(tmp_path):
    store = WorkStore(tmp_path / "deck.db")
    assert store._conn.execute("PRAGMA synchronous").fetchone() == (1,)
    levels = _commit_levels(store)

    store.claim("pass", "me", 60, 0)
    store.drop("pass", "me")
    store.reserve("wc-merge:x", WORK, "wc_merge")
    store.mark_sent("wc-merge:x")
    store.settle("wc-merge:x", "done")
    assert levels == [1] * 5

    levels.clear()
    store.reserve(START, WORK, "wc_start")
    assert store.mark_sent(START, durable=True)
    assert not store.mark_sent(START, durable=True)  # refused: the level still goes back
    store.note_new_work("press", REPO, {"early": "pending", "token": "t"})
    store.link_new_work("press", f"{REPO}#99")
    store.drop("pass", "me")
    assert levels == [1, 2, 2, 2, 2, 1]

    def fails():
        raise RuntimeError

    with pytest.raises(RuntimeError):
        store.mark_sent(START, check=fails, durable=True)
    assert store._conn.execute("PRAGMA synchronous").fetchone() == (1,)


@pytest.fixture
def deck(tmp_path, monkeypatch):
    monkeypatch.setattr("agentdeck.work_controller.first_message._writer", write)
    path = tmp_path / "deck.db"
    Db(path, 30)  # the deck's own tables: the outbox a delivery writes into
    store = WorkStore(path)
    github = FakeGitHub()
    web = FakeWeb(store)
    reviewer = FakeReviewer(web)

    async def prepare(repo, number):
        return tmp_path

    repos = {
        REPO: WorkControllerRepository(
            repository=REPO,
            checkout=str(tmp_path),
            account="claude_code:alt",
            required_checks=["ci"],
            merge_press=False,
            live_check=False,
        )
    }
    notified = []
    shown = []
    merges_told = []
    now = [1000.0]
    controller = Controller(
        store,
        github,
        web,
        repos,
        reviewer=reviewer,
        prepare_checkout=prepare,
        notify=lambda: notified.append(1),
        shown=lambda: shown.append(1),
        clock=lambda: now[0],
        merged=lambda *merge: merges_told.append(merge),
    )
    controller.now = now
    controller.shown_count = shown
    controller.merges_told = merges_told
    yield controller, github, web, reviewer
    store.close()


#: The tasks already on the loop when the running test began. One loop serves every test on
#: an xdist worker (#1834), so a task another test left running would otherwise cost each
#: `settle_tasks` its whole 2 s wait (#5901).
_TASKS_BEFORE_THE_TEST: set[asyncio.Task] = set()


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _note_tasks_before_the_test():
    _TASKS_BEFORE_THE_TEST.clear()
    _TASKS_BEFORE_THE_TEST.update(asyncio.all_tasks())
    yield
    _TASKS_BEFORE_THE_TEST.clear()


async def settle_tasks():
    """Wait for the tasks this test started, never another test's leftovers."""
    for _ in range(3):
        await asyncio.sleep(0)
    pending = [
        t
        for t in asyncio.all_tasks()
        if t is not asyncio.current_task() and t not in _TASKS_BEFORE_THE_TEST
    ]
    if pending:
        await asyncio.wait(pending, timeout=2)


async def started(deck):
    controller, github, web, _ = deck
    await controller.scan()
    return controller.store.lifecycle(WORK)


async def with_pull(deck, *, draft=False):
    controller, github, *_ = deck
    await started(deck)
    await controller.create_pull(MAIN, "agent/issue-7", "Widgets")
    await settle_tasks()
    github.pulls[PULL] = replace(github.pulls[PULL], draft=draft)
    github.checks_by_sha[HEAD] = {"ci": "success"}


async def ready(deck, head=HEAD):
    """The agent's Ready for the one pull request at ``head``."""
    controller = deck[0]
    answer = await controller.ready(MAIN, {PULL: {"head": head}}, "checked")
    await settle_tasks()
    return answer


async def verdict(deck, verdict_word, token=None, head=HEAD, body=""):
    """The reviewer's message for review attempt ``token`` (the first review by default),
    sent under the one-time token that attempt was started with."""
    controller = deck[0]
    token = token_of(controller, token or FIRST)
    if body:
        await controller.review_message(token, ISSUE, f"/claude Review of {PULL} at {head}\n{body}")
    answer = await controller.review_message(token, ISSUE, f"/reviewed {verdict_word} {head}")
    await settle_tasks()
    return answer


def token_of(controller, attempt: str) -> str:
    """The one-time token a review attempt was started under (#5838); a token stays itself."""
    found = controller.store.attempt(attempt)
    return str(found[1].result.get("token") or attempt) if found else attempt


def outbox(controller) -> list[tuple]:
    with sqlite3.connect(controller.store.path) as c:
        return c.execute(
            "SELECT id, chat_id, message FROM scheduled_messages ORDER BY id"
        ).fetchall()


async def test_a_restart_shows_the_last_decision_until_the_first_pass(deck):
    """#6076: the first scan after a restart takes minutes, and the screens keep what the
    process before showed until it comes by. A row that cannot be read costs only its Work."""
    controller, github, web, reviewer = deck

    def restart():
        again = Controller(controller.store, github, web, controller.repos, reviewer=reviewer)
        again.shown = []
        again._shown = lambda: again.shown.append(1)
        return again

    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await passed(deck)
    await controller.scan()
    was = controller.view(WORK)
    assert [b["cause"] for b in was["blockers"]] == ["needs Merge press"]
    never_ran = "github_issue:o/r#404"
    controller.store.keep_shown(never_ran, controller.store.kept_shown()[WORK])

    again = restart()
    assert again.view(WORK) == was
    assert again.view(never_ran) is None  # no scan would come by to correct it
    # The press on it still asks the store, and the merge its gates.
    with pytest.raises(Refused):
        await again.press_merge(WORK, was["ready_seq"] + 1)
    # The first pass replaces it, and the process after that one starts from the new one.
    github.pulls[PULL] = replace(github.pulls[PULL], state="MERGED", merge_sha="m" * 40)
    await again.reconcile(WORK)
    now = again.view(WORK)
    assert again.shown and now["status"] == "completed"
    assert restart().view(WORK)["status"] == "completed"

    for broken in ({}, {"status": "x", "blockers": [{"odd": 1}], "early_merge": False}):
        controller.store.keep_shown(WORK, broken)
        # Left out; the stored completion still says it is over (#6047).
        assert restart().view(WORK) is None
        assert (await restart().views([WORK]))[WORK]["status"] == "completed"


@pytest.mark.parametrize("recorded_first", [False, True])
async def test_a_verdict_after_a_restart_cut_a_pass_off_needs_no_second_review(
    deck, recorded_first
):
    """#6284: the restart left the pass's claim, so the recorded pass was read by nobody for
    30 minutes and the agent bought a second review."""
    from agentdeck.config import AppConfig
    from agentdeck.work_controller import runner
    from agentdeck.work_controller.controller import CLAIM_TTL_S

    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    store = controller.store
    # The process died mid-pass, after it started the reviewer: nothing dropped its claims.
    now = time.time()
    assert store.claim(f"reconcile:{WORK}", "dead", CLAIM_TTL_S, now)
    assert store.claim("nw-file:press", "web", 600, now)
    assert store.claim("release:o/x>main", "github_issue:o/x#1", 600, now)

    config = AppConfig()
    config.history.db_path = str(store.path)
    config.work_controller.dispatch = True
    again, _ = runner.build(config, notify=lambda: None, web=web)
    again.github, again.reviewer, again.repos = github, reviewer, controller.repos
    again._prepare, again.chooser, again.jobs = controller._prepare, None, None
    again._claims = controller._claims
    try:
        # Filing claims and release slots belong to others, and stay.
        assert not store.claim("nw-file:press", "x", 600, now)
        assert store.slots(WORK, ["release:o/x>main"], now)
        if recorded_first:  # the process died between keeping the verdict and its wake
            token = token_of(controller, FIRST)
            assert store.record_verdict(FIRST, token, "pass") == "recorded"
            await again.scan()
        else:
            # No verdict yet: still waiting for the one review, never passed or started again.
            await again.reconcile(WORK)
            assert len(reviewer.started) == 1 and github.count("merge") == 0
            await verdict((again, github, web, reviewer), "pass")
        assert github.calls.count(("merge", PULL, HEAD, "merge")) == 1
        assert len(reviewer.started) == 1
    finally:
        again.store.close()


async def test_a_wake_during_a_failing_pass_still_gets_its_pass(deck):
    controller = deck[0]
    passes = []

    async def failing_once(work_id):
        passes.append(work_id)
        if len(passes) == 1:
            controller._wake(work_id)  # a verdict arrives while the pass fails
            raise RuntimeError("GitHub went away")
        return p.Decision("open")

    controller._claimed_pass = failing_once
    controller._wake(WORK)
    await settle_tasks()
    assert passes == [WORK, WORK] and not controller._waking


async def test_a_verdict_during_a_running_pass_is_read_when_it_ends(deck, monkeypatch):
    from agentdeck.work_controller import controller as module

    monkeypatch.setattr(module, "WAKE_BUSY_RETRY_S", 0.01)
    controller, github, _, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    controller.store.claim(f"reconcile:{WORK}", "other", 600, controller.now[0])
    token = token_of(controller, FIRST)
    await controller.review_message(token, ISSUE, f"/reviewed pass {HEAD}")
    await asyncio.sleep(0.03)
    assert github.count("merge") == 0
    controller.store.drop(f"reconcile:{WORK}", "other")
    await settle_tasks()  # no scan
    assert github.count("merge") == 1 and len(reviewer.started) == 1


async def test_a_wake_that_meets_a_running_pass_goes_on_as_that_pass_ends(deck, monkeypatch):
    """#6625: it used to look again every five seconds."""
    controller = deck[0]
    entered, go_on = asyncio.Event(), asyncio.Event()
    passes = []

    async def snapshot(work_id):
        passes.append(work_id)
        if len(passes) == 1:
            entered.set()
            await go_on.wait()
        return p.Snapshot(work_id, None)

    monkeypatch.setattr(controller, "snapshot", snapshot)
    scanning = asyncio.create_task(controller.reconcile(WORK))
    await entered.wait()
    controller._wake(WORK)
    await asyncio.sleep(0.01)
    assert passes == [WORK]
    go_on.set()
    async with asyncio.timeout(2):
        await scanning
        await settle_tasks()
    assert passes == [WORK, WORK] and not controller._waking and not controller._let_go


# --- start ----------------------------------------------------------------------------------


async def test_a1_a2_a_labelled_issue_starts_one_agent_across_repeats_and_restart(
    deck, tmp_path, monkeypatch
):
    controller, github, web, reviewer = deck
    events = await started(deck)
    assert web.texts == [write(ISSUE, controller.repos[REPO])]
    assert [e.event for e in events] == ["started"]
    assert events[0].detail["session_key"] == MAIN
    assert web.starts == [(START, "claude_code:alt", "work")]
    await controller.note_issue(ISSUE)
    await controller.scan()
    # A restart: a new Controller on the same database.
    again = Controller(
        controller.store,
        github,
        web,
        controller.repos,
        reviewer=reviewer,
        prepare_checkout=controller._prepare,
    )
    await again.scan()
    assert len(web.starts) == 1
    assert controller.store.active_works() == [WORK]


@pytest.mark.parametrize("during", [True, False])
async def test_issue_wakes_between_works_during_a_scan(deck, monkeypatch, tmp_path, during):
    from types import SimpleNamespace

    from agentdeck import webhook_tailer
    from agentdeck.work_controller import runner

    controller, github, web, _ = deck
    fact = github.issues.pop(ISSUE)
    for n in range(1, 5):
        github.issues[f"{REPO}#{n}"] = fact
        github.deps[f"{REPO}#{n}"] = ((f"{REPO}#9", "open"),)
    wake, stop = asyncio.Event(), asyncio.Event()
    order = []
    reconcile = controller.reconcile

    async def record(work_id):
        order.append(work_id.rsplit("#", 1)[1])
        result = await reconcile(work_id)
        if during and work_id.endswith("#1"):
            github.issues[ISSUE] = fact
            wake.set()
            raise OSError("failed Work")
        if work_id.endswith("#4"):
            stop.set()
        return result

    class Stream:
        reads = 0

        def subscribe(self):
            return wake

        def read(self):
            self.reads += 1
            if self.reads <= 2:
                wake.set()  # another append during this batch
            if self.reads == 1:
                raise OSError("read failed")
            return [
                SimpleNamespace(
                    stream=REPO, event="issues", payload={"action": action, "issue": {"number": 7}}
                )
                for action in ("opened", "labeled")
            ]

        async def commit_off_loop(self):
            pass

        async def stop(self):
            pass

    if not during:
        github.issues[ISSUE] = fact  # same issue also in the scan
        wake.set()
    stream = Stream()
    monkeypatch.setattr(controller, "reconcile", record)
    monkeypatch.setattr(webhook_tailer, "WebhookWatcher", lambda path: stream)
    monkeypatch.setattr(webhook_tailer, "WebhookTailer", lambda path, consumer: stream)
    config = SimpleNamespace(
        work_controller=WorkControllerConfig(),
        github_webhook=SimpleNamespace(enabled=True, path=tmp_path),
    )
    await runner.run(controller, config, stop)
    if during:
        assert order == ["1", "2", "7", "3", "7", "4"]
    else:
        assert order == ["1", "7", "2", "7", "3", "4", "7"]
    assert len(web.starts) == 1


@pytest.mark.parametrize("enabled", [True, False])
async def test_recovery_scan_keeps_its_deadline_under_continuous_wakes(deck, monkeypatch, enabled):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentdeck import webhook_tailer
    from agentdeck.work_controller import runner

    controller, github, web, _ = deck
    controller.reviewer = None
    fact = github.issues.pop(ISSUE)
    wake, stop = asyncio.Event(), asyncio.Event()
    wake.set()
    clock = 0
    waits = []
    batches = []

    async def batch(controller, tailer):
        batches.append(clock)
        wake.set()  # unrelated traffic, no delivery for ISSUE

    async def wait(tasks, *, timeout, return_when):
        nonlocal clock
        waits.append(timeout)
        github.issues[ISSUE] = fact  # missed notification after empty startup scan
        clock += 5 if enabled else timeout
        if len(waits) > 3 or web.starts:
            stop.set()
        return set(), tasks

    watcher = SimpleNamespace(subscribe=lambda: wake, stop=AsyncMock())
    monkeypatch.setattr(webhook_tailer, "WebhookWatcher", lambda path: watcher)
    monkeypatch.setattr(webhook_tailer, "WebhookTailer", lambda path, consumer: None)
    monkeypatch.setattr(runner, "_deliveries", batch)
    monkeypatch.setattr(runner, "monotonic", lambda: clock)
    monkeypatch.setattr(asyncio, "wait", wait)
    config = SimpleNamespace(
        work_controller=WorkControllerConfig(scan_interval_s=15),
        github_webhook=SimpleNamespace(enabled=enabled, path=None),
    )
    await runner.run(controller, config, stop)
    assert waits == ([15, 10, 5, 15] if enabled else [15, 15])
    assert batches == ([0, 5, 10, 15, 15] if enabled else [])
    assert len(web.starts) == 1


async def test_a3_a_start_sent_without_a_binding_is_never_sent_again(deck):
    controller, github, web, _ = deck
    web.bind = False
    await controller.scan()
    await controller.scan()
    assert len(web.starts) == 1
    view = controller.view(WORK)
    assert [b["cause"] for b in view["blockers"]] == ["start outcome unknown"]


def runtime_bind(controller, token: str, key: str) -> None:
    """Bind ``token`` the way the runtime does: the deck's own ``tie_session``."""
    db = Db(controller.store.path, 30)
    try:
        tie(db, token, key)
    finally:
        db.close()


def started_rows(controller) -> list[dict]:
    return [e.detail for e in controller.store.lifecycle(WORK) if e.event == "started"]


async def test_a_bound_start_is_the_works_start_before_any_pass(deck):
    # #5880: the bind is the start. The agent opens its pull request and reports Ready
    # before the Controller passes over the Work again.
    controller, github, web, _ = deck
    web.bind = False
    await controller.scan()
    assert started_rows(controller) == []
    runtime_bind(controller, START, MAIN)
    rows = started_rows(controller)
    assert len(rows) == 1 and rows[0]["session_key"] == MAIN and rows[0]["attempt"] == START
    assert rows[0]["chat_id"]  # the bind's own chat
    attempt = controller.store.attempt(START)[1]
    assert attempt.outcome == "done" and attempt.result["bound"] is True
    # The summary route's own lookup, and the Controller's commands, find the Work.
    assert controller.store.work_of_session(MAIN) == WORK
    assert controller.store.work_of_session("claude_code:alt:other", rows[0]["chat_id"]) == WORK
    await controller.create_pull(MAIN, "agent/issue-7", "Widgets")
    await settle_tasks()
    github.checks_by_sha[HEAD] = {"ci": "success"}
    assert (await ready(deck))["stored"] is True
    # The pass that comes later is only the repair: it writes no second start.
    await controller.scan()
    assert len(started_rows(controller)) == 1
    assert [s for s in web.starts if s[2] == "work"] == [(START, "claude_code:alt", "work")]


async def test_a_bind_repeated_or_moved_writes_no_second_start(deck):
    controller, github, web, _ = deck
    web.bind = False
    await controller.scan()
    runtime_bind(controller, START, MAIN)
    runtime_bind(controller, START, MAIN)  # Continue or a restart binds it again
    runtime_bind(controller, START, "claude_code:alt:main-2")  # a restart under a new key
    await controller.scan()
    rows = started_rows(controller)
    assert len(rows) == 1 and rows[0]["session_key"] == MAIN


async def test_only_a_sent_unsettled_start_token_gives_a_work_on_its_bind(deck):
    controller, github, web, reviewer = deck
    # Never sent: the attempt is reserved but still ``new``.
    controller.store.reserve(START, WORK, "wc_start", {})
    runtime_bind(controller, START, MAIN)
    assert started_rows(controller) == [] and controller.store.work_of_session(MAIN) is None
    # A reviewer's token, and a token nothing started, give no Work either.
    with controller.store._tx() as c:
        c.execute("DELETE FROM session_tokens")
        c.execute("DELETE FROM work_actions")
    controller.store.reserve(FIRST, WORK, "wc_review", {"token": f"{FIRST}.{'0' * 32}"})
    controller.store.mark_sent(FIRST)
    runtime_bind(controller, f"{FIRST}.{'0' * 32}", "rev:first")
    runtime_bind(controller, "wc-start:github_issue:acme/widgets#8", "claude_code:alt:x")
    runtime_bind(controller, "some-ordinary-token", "claude_code:alt:y")
    assert started_rows(controller) == []
    for key in ("rev:first", "claude_code:alt:x", "claude_code:alt:y"):
        assert controller.store.work_of_session(key) is None
    # Failed: the runtime refused it after the send.
    web.bind = False
    web.answer = {"sent": True, "started": False, "why": "refused"}
    await controller.scan()
    assert controller.store.attempt(START)[1].outcome == "failed"
    runtime_bind(controller, START, MAIN)
    assert started_rows(controller) == [] and controller.store.work_of_session(MAIN) is None


async def test_a_start_whose_bind_could_not_record_it_is_recorded_by_the_next_pass(deck):
    # The bind's start is undone alone when it fails: the token stays bound, and the
    # Controller's pass is the repair.
    controller, github, web, _ = deck
    web.bind = False
    await controller.scan()
    with controller.store._tx() as c:
        c.execute(
            "CREATE TRIGGER no_start BEFORE INSERT ON work_lifecycle"
            " BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    runtime_bind(controller, START, MAIN)
    assert controller.store.bound([START]) == {START: MAIN}
    assert started_rows(controller) == []
    with controller.store._tx() as c:
        c.execute("DROP TRIGGER no_start")
    await controller.scan()
    assert len(started_rows(controller)) == 1


async def test_a_bound_start_is_passed_over_once_at_once(deck):
    controller, github, web, _ = deck
    web.bind = False
    await controller.scan()
    shown = len(controller.shown_count)
    runtime_bind(controller, START, MAIN)
    assert await controller.note_bound_starts() == [WORK]
    await settle_tasks()
    assert controller.view(WORK)["status"] != "starting"
    assert len(controller.shown_count) > shown
    assert await controller.note_bound_starts() == []  # each start once
    # A bind long ago waited for a scan already.
    with controller.store._tx() as c:
        c.execute("UPDATE work_actions SET settled_at = '2000-01-01T00:00:00+00:00'")
    controller._bound_starts.clear()
    controller.now[0] = datetime.now(UTC).timestamp()
    assert await controller.note_bound_starts() == []


async def test_a3_an_unreachable_web_leaves_the_start_new_and_sends_it_later(deck):
    controller, github, web, _ = deck
    web.unreachable = True
    await controller.scan()
    assert controller.store.attempt(START)[1].phase == "new"
    web.unreachable = False
    controller.now[0] += 60
    await controller.scan()
    assert [s[0] for s in web.starts] == [START]


async def test_a4_a_start_refused_before_the_send_is_tried_again_each_pass(deck):
    controller, github, web, _ = deck
    web.answer = {"sent": False, "refused": True, "started": False, "why": "no account"}
    await controller.scan()
    attempt = controller.store.attempt(START)[1]
    assert (attempt.outcome, attempt.phase, attempt.reason) == (None, "new", "no account")
    await controller.scan()  # the view shows the decision before the pass's own refusal
    assert "no account" in controller.view(WORK)["blockers"][-1]["next_step"]
    web.answer = None
    await controller.scan()
    assert [s[0] for s in web.starts] == [START]


async def test_a_start_refused_while_the_runtime_restarts_waits_on_the_deck(deck):
    from agentdeck.inject import ALREADY_STARTING, AT_CAPACITY, RUNTIME_UNREACHABLE

    controller, github, web, _ = deck
    for why in (RUNTIME_UNREACHABLE, ALREADY_STARTING, AT_CAPACITY):
        web.answer = {"sent": False, "refused": True, "started": False, "why": why}
        controller.now[0] += 60
        await controller.scan()
        blocker = controller.view(WORK)["blockers"][-1]
        assert blocker["party"] == "deck" and why in blocker["next_step"]
    web.answer = None
    controller.now[0] += 60
    await controller.scan()
    assert [s[0] for s in web.starts] == [START]


async def test_a4_a_runtime_refusal_after_the_send_settles_failed(deck):
    controller, github, web, _ = deck
    web.answer = {"sent": True, "started": False, "why": "over budget"}
    await controller.scan()
    assert controller.store.attempt(START)[1].outcome == "failed"
    assert "Try the start again" in controller.view(WORK)["blockers"][0]["next_step"]


# --- the account of a start (#5928) ---------------------------------------------------------

C_MAIN, C_ALT, CODEX = "claude_code:main", "claude_code:alt", "codex:codex"


def _usage(cache: Path, account: str, pct: float, hours: float = 48.0) -> None:
    """A weekly reading for ``account``: at 100 % it refuses a turn until it resets."""
    from datetime import timedelta

    provider, _, label = account.partition(":")
    now = datetime.now(UTC)
    reading = {
        "account": account,
        "fetched_at": now.isoformat(),
        "seven_day_pct": pct,
        "seven_day_resets_at": (now + timedelta(hours=hours)).isoformat(),
    }
    (cache / f"usage-{provider}-{label}.json").write_text(json.dumps(reading))


@pytest.fixture
def choosing(deck, tmp_path):
    """The deck with the real account choice over main, alt and Codex; main preferred."""
    from agentdeck.work_controller.accounts import AccountChooser

    controller = deck[0]
    cache = tmp_path / "usage"
    cache.mkdir()
    controller.chooser = AccountChooser(
        lambda: [C_MAIN, C_ALT, CODEX], lambda: cache, controller.store.planned_resets
    )
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"account": C_MAIN})
    return (*deck, cache)


async def test_a_start_goes_to_the_preferred_account_while_it_has_room(choosing):
    controller, _github, web, _reviewer, cache = choosing
    for account in (C_MAIN, C_ALT, CODEX):
        _usage(cache, account, 40.0)
    await controller.scan()
    assert web.starts == [(START, C_MAIN, "work")]
    assert controller.store.attempt(START)[1].result["account"] == C_MAIN


async def test_a_start_skips_an_account_over_its_limit(choosing):
    controller, _github, web, _reviewer, cache = choosing
    _usage(cache, C_MAIN, 100.0)
    _usage(cache, C_ALT, 40.0)
    _usage(cache, CODEX, 60.0)
    await controller.scan()
    assert web.starts == [(START, C_ALT, "work")]


async def test_with_every_account_signed_out_the_start_waits_and_says_so(choosing):
    """#6894: it said "out of quota", which nobody can act on."""
    from agentdeck.providers import account_health

    controller, _github, web, _reviewer, cache = choosing
    for account in (C_MAIN, C_ALT, CODEX):
        account_health.trip_signed_out(cache, account, "Failed to authenticate")
    await controller.scan()
    assert web.starts == []
    order = [C_MAIN, C_ALT, CODEX]
    assert "must be signed in again" in controller.chooser.pick(order)[1]


async def test_with_every_account_full_the_start_waits_and_says_why(choosing):
    controller, _github, web, _reviewer, cache = choosing
    for account in (C_MAIN, C_ALT, CODEX):
        _usage(cache, account, 100.0)
    await controller.scan()
    assert web.starts == []
    attempt = controller.store.attempt(START)[1]
    assert (attempt.phase, attempt.result.get("account")) == ("new", None)
    blocker = controller.view(WORK)["blockers"][-1]
    assert blocker["cause"] == "no account has room" and "is full" in blocker["next_step"]
    _usage(cache, CODEX, 30.0)
    assert controller.next_look_in() == 60
    controller.now[0] += 60
    await controller.scan()
    assert web.starts == [(START, CODEX, "work")]
    assert "no account has room" not in str(controller.view(WORK)["blockers"])


async def test_a_pinned_repository_starts_only_on_its_pin(choosing):
    controller, _github, web, _reviewer, cache = choosing
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"accounts": [C_MAIN]})
    _usage(cache, C_MAIN, 100.0)
    _usage(cache, C_ALT, 10.0)
    await controller.scan()
    assert web.starts == []  # full, and alt is not its to use: it waits
    _usage(cache, C_MAIN, 50.0)
    controller.now[0] += 60
    await controller.scan()
    assert web.starts == [(START, C_MAIN, "work")]


async def test_a_retried_start_reuses_the_recorded_account(choosing):
    controller, _github, web, _reviewer, cache = choosing
    _usage(cache, C_MAIN, 100.0)
    _usage(cache, C_ALT, 40.0)
    web.unreachable = True
    await controller.scan()
    assert controller.store.attempt(START)[1].result["account"] == C_ALT
    # Alt filled and main cleared meanwhile: the retry still goes where it was recorded.
    _usage(cache, C_MAIN, 10.0)
    _usage(cache, C_ALT, 95.0)
    web.unreachable = False
    controller.now[0] += 60
    await controller.scan()
    assert web.starts == [(START, C_ALT, "work")]


async def test_a_start_refused_before_the_send_chooses_again(choosing):
    controller, _github, web, _reviewer, cache = choosing
    _usage(cache, C_MAIN, 40.0)
    web.answer = {"sent": False, "refused": True, "started": False, "why": "no claude_code:main"}
    await controller.scan()
    attempt = controller.store.attempt(START)[1]
    assert (attempt.phase, attempt.result["account"]) == ("new", "")
    _usage(cache, C_MAIN, 100.0)
    web.answer = None
    await controller.scan()
    assert web.starts[0][1] != C_MAIN


def picked(controller, press="p1", **choice):
    """A New work press that picked ``choice`` and started nothing itself (#6838)."""
    blank = {"account_key": "", "model": "", "effort": ""}
    detail = {"early": "none", "choice": blank | choice}
    assert controller.store.note_new_work(press, REPO, detail)
    return controller.store.link_new_work(press, ISSUE)


async def test_a_picked_account_is_waited_for_and_no_other_is_used(choosing):
    controller, _github, web, _reviewer, cache = choosing
    _usage(cache, C_MAIN, 10.0)
    _usage(cache, C_ALT, 100.0)
    assert picked(controller, account_key=C_ALT) == ""
    await controller.scan()
    await controller.scan()
    assert web.starts == []
    assert "claude_code:alt is full" in str(controller.view(WORK)["blockers"])
    _usage(cache, C_ALT, 30.0)
    controller.now[0] += 60
    await controller.scan()
    assert web.starts == [(START, C_ALT, "work")]
    # Sent: a later pick changes nothing, and is not shown as what the Work runs on.
    assert "already started" in picked(controller, "p2", account_key=C_MAIN)
    assert controller.store.start_choice(WORK).account_key == C_ALT


async def test_a_picked_model_keeps_the_start_on_claude(choosing):
    controller, _github, web, _reviewer, cache = choosing
    for account, pct in ((C_MAIN, 60.0), (C_ALT, 50.0), (CODEX, 10.0)):
        _usage(cache, account, pct)
    picked(controller, model="opus")
    await controller.scan()
    assert web.starts == [(START, C_ALT, "work")]


async def test_a_pick_that_comes_during_the_checkout_is_followed(choosing):
    controller, _github, web, _reviewer, cache = choosing
    for account, pct in ((C_MAIN, 10.0), (C_ALT, 60.0), (CODEX, 60.0)):
        _usage(cache, account, pct)
    prepare = controller._prepare

    async def pressed_meanwhile(repo, number):
        controller._prepare = prepare
        assert controller.store.attempt(START)[1].result["account"] == C_MAIN
        assert picked(controller, account_key=C_ALT) == ""
        return await prepare(repo, number)

    controller._prepare = pressed_meanwhile
    await controller.scan()
    await controller.scan()
    assert web.starts == [(START, C_ALT, "work")]


async def test_an_unread_pick_starts_nothing(choosing, monkeypatch):
    controller, _github, web, _reviewer, _cache = choosing
    picked(controller, account_key=C_ALT)

    def broken(work_id):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(controller.store, "start_choice", broken)
        await controller.scan()
    assert web.starts == []
    await controller.scan()
    assert web.starts == [(START, C_ALT, "work")]


async def test_a_pick_its_repository_no_longer_allows_waits_and_says_so(choosing):
    controller, _github, web, _reviewer, _cache = choosing
    picked(controller, account_key=C_ALT)
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"accounts": [C_MAIN]})
    await controller.scan()
    await controller.scan()
    assert web.starts == []
    assert "claude_code:alt may not run its jobs" in str(controller.view(WORK)["blockers"])


def test_the_reviewer_takes_the_claude_account_with_room(tmp_path):
    from types import SimpleNamespace

    from agentdeck.work_controller.accounts import AccountChooser
    from agentdeck.work_controller.runner import review_account

    cache = tmp_path / "usage"
    cache.mkdir()
    _usage(cache, C_MAIN, 100.0, hours=48)
    _usage(cache, C_ALT, 100.0, hours=10)
    _usage(cache, CODEX, 10.0)
    repos = {REPO: WorkControllerRepository(repository=REPO, account=C_MAIN)}
    config = SimpleNamespace(
        review=SimpleNamespace(account=""),
        accounts=[
            SimpleNamespace(provider=a.partition(":")[0], label=a.partition(":")[2])
            for a in (C_MAIN, C_ALT, CODEX)
        ],
    )
    chooser = AccountChooser(lambda: [C_MAIN, C_ALT, CODEX], lambda: cache)
    # Both Claude accounts full: never Codex, and alt clears first.
    assert review_account(config, repos, chooser) == C_ALT
    _usage(cache, C_MAIN, 20.0)
    assert review_account(config, repos, chooser) == C_MAIN


async def test_a_reviewer_records_its_account_and_a_resend_reuses_it(deck, tmp_path):
    from types import SimpleNamespace

    from agentdeck.inject import AT_CAPACITY
    from agentdeck.work_controller.runner import Settings, _reviewer
    from agentdeck.work_controller.store import new_token

    store = deck[0].store
    cache = tmp_path / "usage"
    cache.mkdir()
    _usage(cache, C_MAIN, 100.0)
    _usage(cache, C_ALT, 30.0)
    config = SimpleNamespace(
        review=SimpleNamespace(account="", max_reviewers=1, ledger_path=tmp_path / "l.json"),
        accounts=[SimpleNamespace(provider="claude_code", label=x) for x in ("main", "alt")],
        usage=SimpleNamespace(shared_cache_dir=str(cache)),
        poller=SimpleNamespace(root=tmp_path / "poller"),
    )
    sent = []

    class Web:
        async def start_chat(self, attempt, account, cwd, text, role, token="", **model):
            sent.append(account)
            designs.append((role, model))
            placed.append(store.attempt(attempt)[1].result["cwd"])
            if chat_runs:
                store.mark_sent(attempt)
            return {"sent": False, "refused": True, "why": why}

    designs, placed, chat_runs, why = [], [], False, "busy"

    repos = {REPO: WorkControllerRepository(repository=REPO, account=C_MAIN, checkout="~/c")}
    reviewer = _reviewer(Settings(config, None), store, Web(), lambda: repos)
    # A code review looks its checkout up by pull request, a design review by repository.
    home = Path("~/c").expanduser()
    assert reviewer._checkout_of(PULL) == reviewer._checkout_of(REPO) == [home]
    token = new_token(FIRST)
    store.reserve(FIRST, WORK, "wc_review", {"token": token})
    await reviewer._start("claude", tmp_path, "review", token)
    assert store.attempt(FIRST)[1].result["account"] == C_ALT
    _usage(cache, C_MAIN, 10.0)
    _usage(cache, C_ALT, 95.0)
    await reviewer._start("claude", tmp_path, "review", token)
    assert sent == [C_ALT, C_ALT]
    # #6887: refused for a full account, its account is chosen again for the next start.
    why = f"{C_ALT} has every chat place taken ({AT_CAPACITY})"
    await reviewer._start("claude", tmp_path, "review", token)
    assert store.attempt(FIRST)[1].result["account"] == ""
    why = "busy"
    await reviewer._start("claude", tmp_path, "review", token)
    assert sent == [C_ALT, C_ALT, C_ALT, C_MAIN]
    assert designs[-1] == ("reviewer", {})
    # A design reviewer (#5943) starts on its row's Astra choice, with its model and effort.
    design = p.design_intent(WORK, "d1")
    astra = {"account": CODEX, "model": "gpt-6.3-astra", "effort": "low"}
    store.reserve(design, WORK, "wc_design", {"token": new_token(design), "astra": astra})
    await reviewer._start("codex", tmp_path, "design", token_of(deck[0], design), astra=astra)
    assert sent[-1] == CODEX
    assert designs[-1] == ("design", {"model": "gpt-6.3-astra", "effort": "low"})
    # #6764: the row names the folder while the web is asked, and not after a refusal.
    assert set(placed) == {str(tmp_path)}
    assert store.attempt(FIRST)[1].result["cwd"] == store.attempt(design)[1].result["cwd"] == ""
    # A refusal frees no checkout an earlier process's start runs its chat in.
    assert await reviewer._start("claude", tmp_path, "review", token) == (False, "busy")
    chat_runs = True
    assert await reviewer._start("claude", tmp_path, "review", token) == (True, "busy")


async def test_6434_the_reviewer_places_an_epic_by_the_projects_on_this_host(
    deck, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from agentdeck import epic_branch, poller_ops
    from agentdeck.work_controller.runner import Settings, _reviewer

    config = SimpleNamespace(
        review=SimpleNamespace(account="", max_reviewers=1, ledger_path=tmp_path / "l.json"),
        accounts=[SimpleNamespace(provider="claude_code", label="main")],
        usage=SimpleNamespace(shared_cache_dir=str(tmp_path)),
        poller=SimpleNamespace(root=tmp_path / "poller"),
    )
    layout = epic_branch.Layout(trackers={"acme/plan": (), "acme/app": ()})
    roots, asked = [], []
    monkeypatch.setattr(poller_ops, "work_epic_layout", lambda root: roots.append(root) or layout)

    async def epic_part(*args):
        asked.append(args)
        return epic_branch.EpicPart(epic="acme/plan#5")

    monkeypatch.setattr(epic_branch, "epic_part", epic_part)
    reviewer = _reviewer(Settings(config, None), deck[0].store, None, dict)
    found = await reviewer._epic_part("acme/app", "acme/plan#7", "epic/5")
    assert found.epic == "acme/plan#5"
    assert asked == [("acme/plan", 7, "epic/5", "acme/app", layout)]
    assert roots == [tmp_path / "poller"]


async def test_a5_open_dependencies_hold_the_start_only(deck):
    controller, github, web, _ = deck
    github.deps[ISSUE] = ((f"{REPO}#3", "open"),)
    await controller.scan()
    assert web.starts == []
    assert controller.view(WORK)["blockers"][0]["subject"] == f"{REPO}#3"
    github.deps[ISSUE] = None  # unreadable blocks too
    await controller.scan()
    assert web.starts == []
    github.deps[ISSUE] = ((f"{REPO}#3", "closed"),)
    await controller.scan()
    assert len(web.starts) == 1
    github.deps[ISSUE] = ((f"{REPO}#4", "open"),)  # after the start: no effect
    await controller.scan()
    assert controller.view(WORK)["status"] != "waiting to start"


def issue_event(issue: str, action: str = "closed", event: str = "issues"):
    repo, _, number = issue.partition("#")
    return (repo, event, {"action": action, "issue": {"number": int(number)}})


@pytest.mark.parametrize("reason", ["closed", "in another repository", "after a restart"])
async def test_6578_a_closed_blocker_starts_the_work_it_held_without_a_scan(deck, reason):
    controller, github, web, _ = deck
    blocker = "acme/plans#3" if reason == "in another repository" else f"{REPO}#3"
    other = f"{REPO}#4"
    controller.repos["acme/plans"] = controller.repos[REPO].model_copy(
        update={"repository": "acme/plans"}
    )
    github.deps[ISSUE] = ((blocker, "open"), (other, "open"))
    await controller.scan()
    if reason == "after a restart":
        controller = Controller(
            controller.store,
            github,
            web,
            controller.repos,
            prepare_checkout=controller._prepare,
            clock=lambda: 1000.0,
        )
        assert WORK not in controller._memo
    github.deps[ISSUE] = ((blocker, "closed"), (other, "open"))
    # GitHub sends the repository's name as it is written, not in lower case.
    await deliver_batch(controller, issue_event(blocker.replace("acme", "Acme")))
    assert web.starts == []  # the other blocker still holds it
    github.deps[ISSUE] = ((blocker, "closed"), (other, "closed"))
    await deliver_batch(controller, issue_event(other, "edited"))
    await deliver_batch(controller, issue_event(other, "closed", "issue_comment"))
    assert web.starts == []  # only a close wakes it
    await deliver_batch(controller, issue_event(other), issue_event(other))
    assert len(web.starts) == 1
    await deliver_batch(controller, issue_event(other))
    await controller.scan()
    assert len(web.starts) == 1


async def test_6578_a_close_met_by_a_running_pass_or_a_fault_still_starts_the_others(
    deck, monkeypatch
):
    from agentdeck.work_controller import controller as module

    monkeypatch.setattr(module, "WAKE_BUSY_RETRY_S", 0.01)
    controller, github, web, _ = deck
    blocker, broken = f"{REPO}#3", f"{REPO}#5"
    for issue in (ISSUE, broken):
        github.issues[issue] = IssueFact("open", frozenset({"agent"}))
        github.deps[issue] = ((blocker, "open"),)
    await controller.scan()
    assert controller.store.held_by(blocker) == sorted([WORK, p.work_id_of(broken)])
    github.deps = {}
    read = github.blocked_by

    async def blocked_by(issue):
        if issue == broken:
            raise RuntimeError("no answer")
        return await read(issue)

    monkeypatch.setattr(github, "blocked_by", blocked_by)
    claim = f"reconcile:{WORK}"
    assert controller.store.claim(claim, "another pass", 60, controller.now[0])
    await deliver_batch(controller, issue_event(blocker))
    assert web.starts == []
    controller.store.drop(claim, "another pass")
    await settle_tasks()
    assert len(web.starts) == 1
    monkeypatch.setattr(github, "blocked_by", read)
    await controller.scan()  # the scan finds the one whose pass failed
    assert len(web.starts) == 2


async def test_6578_a_removed_blocked_by_link_starts_the_work_without_a_scan(deck):
    controller, github, web, _ = deck
    github.deps[ISSUE] = ((f"{REPO}#3", "open"),)
    await controller.scan()

    def link(action):
        url = "https://api.github.com/repos/Acme/widgets"
        body = {
            "action": action,
            "blocked_issue": {"number": 7, "repository_url": url},
            "blocking_issue": {"number": 3, "repository_url": url},
        }
        return (REPO, "issue_dependencies", body)

    await deliver_batch(controller, link("blocked_by_added"))
    assert web.starts == []
    github.deps[ISSUE] = ()
    await deliver_batch(controller, link("blocking_removed"), link("blocked_by_removed"))
    assert len(web.starts) == 1


async def test_an_unknown_merge_method_blocks_the_repository(deck):
    controller, github, web, _ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={"merge_method": "fast-forward"}
    )
    await controller.scan()
    assert web.starts == []
    assert controller.view(WORK)["blockers"][0]["cause"] == "unsupported policy"


# --- pull requests --------------------------------------------------------------------------

CREATE = f"wc-pr:{WORK}:1"


async def test_a7_a8_create_pull_once_and_a_second_create_finds_the_open_one(deck):
    controller, github, web, _ = deck
    await started(deck)
    answer = await controller.create_pull(MAIN, "agent/issue-7", "Widgets", "Refs #7")
    assert answer == {"pull": PULL, "target": "main", "work_id": WORK}
    assert github.bodies == ["Refs #7"]
    # GitHub refuses a second open pull request from one branch: the open one is the answer.
    github.create_answer = WriteOutcome("refused", {"reason": "exists", "status": 422})
    github.branch_pulls = [PULL]
    assert (await controller.create_pull(MAIN, "agent/issue-7", "Widgets"))["pull"] == PULL
    assert [link.pull for link in controller.store.links(WORK)[0]] == [PULL]
    await settle_tasks()


async def test_a_pull_request_opened_as_a_draft_waits_until_it_leaves_draft(deck):
    """#6035: a draft-only Work's pull request."""
    controller, github, _web, reviewer = deck
    await started(deck)
    await controller.create_pull(MAIN, "", "Widgets", draft=True)
    await ready(deck)
    await controller.scan()
    assert github.pulls[PULL].draft and not reviewer.started
    github.pulls[PULL] = replace(github.pulls[PULL], draft=False)
    await controller.scan()
    assert reviewer.started and github.count("merge") == 0


async def lost_create(deck):
    """A create whose GitHub answer was lost; the attempt stays ``sent``."""
    controller, github, *_ = deck
    github.create_answer = WriteOutcome("unknown", {"reason": "timeout"})
    with pytest.raises(Refused, match="send the create again"):
        await controller.create_pull(MAIN, "", "Widgets")
    github.create_answer = None
    assert controller.store.attempt(CREATE)[1].phase == "sent"


async def test_a8_a_lost_create_adopts_the_open_pull_of_its_branch(deck):
    controller, github, *_ = deck
    await started(deck)
    await lost_create(deck)
    github.branch_pulls = [PULL]
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "main")
    assert (await controller.create_pull(MAIN, "", "Widgets"))["pull"] == PULL
    assert github.count("create") == 1
    assert ("branch", REPO, "agent/issue-7", "main") in github.calls
    assert controller.store.attempt(CREATE)[1].outcome == "done"
    await settle_tasks()


async def test_a8_an_unreadable_or_ambiguous_lookup_sends_nothing(deck):
    controller, github, *_ = deck
    await started(deck)
    await lost_create(deck)
    github.branch_pulls = None
    with pytest.raises(Refused, match="could not be read"):
        await controller.create_pull(MAIN, "", "Widgets")
    github.branch_pulls = [PULL, f"{REPO}#41"]
    with pytest.raises(Refused, match="several open"):
        await controller.create_pull(MAIN, "", "Widgets")
    assert github.count("create") == 1
    assert controller.store.attempt(CREATE)[1].phase == "sent"
    assert controller.store.links(WORK)[0] == ()


async def test_a8_a_lost_create_with_nothing_open_is_not_sent_again(deck):
    # A send with no answer is never repeated (#5827): a person looks; a pull request opened
    # by hand from the branch is then linked by the next create.
    controller, github, *_ = deck
    await started(deck)
    await lost_create(deck)
    with pytest.raises(Refused, match="a person checks GitHub"):
        await controller.create_pull(MAIN, "", "Widgets")
    assert github.count("create") == 1
    github.branch_pulls = [PULL]
    assert await controller.create_pull(MAIN, "", "Widgets") == {
        "pull": PULL,
        "target": "main",
        "work_id": WORK,
    }
    assert github.count("create") == 1
    await settle_tasks()


async def test_a8_a_refused_create_with_an_unreadable_lookup_stays_sent(deck):
    controller, github, *_ = deck
    await started(deck)
    github.create_answer = WriteOutcome("refused", {"reason": "422 exists", "status": 422})
    github.branch_pulls = None
    with pytest.raises(Refused, match="could not be read"):
        await controller.create_pull(MAIN, "", "Widgets")
    attempt = controller.store.attempt(CREATE)[1]
    assert attempt.phase == "sent" and attempt.outcome is None


async def test_a8_a_refused_create_links_the_open_pull_or_settles_failed(deck):
    # #5838 review: a 422 may mean the branch's pull request is already open.
    controller, github, *_ = deck
    await started(deck)
    github.create_answer = WriteOutcome("refused", {"reason": "no commits", "status": 422})
    with pytest.raises(Refused, match="GitHub refused it: no commits"):
        await controller.create_pull(MAIN, "", "Widgets")
    assert controller.store.attempt(CREATE)[1].outcome == "failed"
    github.branch_pulls = [PULL]
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "main")
    answer = await controller.create_pull(MAIN, "", "Widgets")
    assert answer["pull"] == PULL and github.count("create") == 2
    assert controller.store.attempt(f"wc-pr:{WORK}:2")[1].outcome == "done"
    await settle_tasks()


async def test_a8_a_create_is_made_from_the_works_branch_only(deck):
    controller, github, *_ = deck
    await started(deck)
    with pytest.raises(Refused, match="branch agent/issue-7 only"):
        await controller.create_pull(MAIN, "feature/other", "Widgets")
    # #6547: the refusal names both ways out.
    with pytest.raises(Refused, match=f"push to that name in {REPO}, or .*gh pr create.*attach"):
        await controller.create_pull(MAIN, "feature/other", "Widgets")
    assert github.count("create") == 0


async def test_a9_several_pulls_join_and_an_unmanaged_repository_is_refused(deck):
    # #5823 scope: several pull requests in a Work are normal (§5); only an unmanaged
    # repository or a pull request of another Work is refused, before GitHub is written.
    controller, github, web, _ = deck
    await with_pull(deck)
    with pytest.raises(Refused, match="not managed by this deck"):
        await controller.attach_pull(MAIN, "elsewhere/thing#1")
    with pytest.raises(Refused, match="not managed by this deck"):
        await controller.create_pull(MAIN, "", "More", repository="elsewhere/thing")
    github.pulls[f"{REPO}#41"] = p.PullFact(f"{REPO}#41", "OPEN", False, HEAD2, "main")
    assert (await controller.attach_pull(MAIN, f"{REPO}#41"))["pull"] == f"{REPO}#41"
    assert {link.pull for link in controller.store.links(WORK)[0]} == {PULL, f"{REPO}#41"}
    with pytest.raises(Refused, match="name exactly"):
        await ready(deck)  # one Ready names every open pull request of the Work
    assert github.count("create") == 1
    await settle_tasks()


def epic_part(controller, *, why="its epic gathers its parts on another branch"):
    """The epic check's answers: "" for this Work's own ``epic/5``, else a reason (#6372)."""
    asked = []

    async def check(repository, number, base, pull_repository):
        asked.append((repository, number, base, pull_repository))
        return "" if base == "epic/5" else why

    controller._epic_part = check
    return asked


async def test_6372_an_epic_part_is_created_into_its_epics_branch_only(deck):
    controller, github, *_ = deck
    await started(deck)
    with pytest.raises(Refused, match="not epic/5, only main .*could not be read"):
        await controller.create_pull(MAIN, "", "Widgets", base="epic/5")  # no check: closed
    asked = epic_part(controller)
    for wrong in ("epic/6", "release"):
        with pytest.raises(Refused, match=f"not {wrong}, only main .*another branch"):
            await controller.create_pull(MAIN, "", "Widgets", base=wrong)
    assert github.count("create") == 0 and controller.store.links(WORK)[0] == ()
    asked.clear()
    answer = await controller.create_pull(MAIN, "", "Widgets", base="epic/5")
    assert answer == {"pull": PULL, "target": "epic/5", "work_id": WORK}
    assert asked == [(REPO, 7, "epic/5", REPO)]
    assert ("create", REPO, "agent/issue-7", "epic/5") in github.calls
    assert [link.target for link in controller.store.links(WORK)[0]] == ["epic/5"]
    await settle_tasks()


async def test_6372_the_repositorys_own_base_asks_nothing_about_an_epic(deck):
    controller, github, *_ = deck
    await started(deck)
    asked = epic_part(controller)
    assert (await controller.create_pull(MAIN, "", "Widgets", base="main"))["target"] == "main"
    assert asked == []
    await settle_tasks()


async def test_6372_a_lost_epic_create_is_looked_for_in_the_branch_it_was_sent_to(deck):
    controller, github, *_ = deck
    await started(deck)
    asked = epic_part(controller)
    github.create_answer = WriteOutcome("unknown", {"reason": "timeout"})
    with pytest.raises(Refused, match="no clear answer"):
        await controller.create_pull(MAIN, "", "Widgets", base="epic/5")
    with pytest.raises(Refused, match="a create into epic/5 has no answer yet"):
        await controller.create_pull(MAIN, "", "Widgets", base="main")
    github.branch_pulls = [PULL]
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "epic/5")
    assert (await controller.create_pull(MAIN, "", "Widgets"))["target"] == "epic/5"
    assert github.count("create") == 1 and len(asked) == 1
    assert ("branch", REPO, "agent/issue-7", "epic/5") in github.calls
    await settle_tasks()


async def test_6372_attach_takes_an_epic_part_and_refuses_another_branch(deck):
    controller, github, *_ = deck
    await started(deck)
    epic_part(controller)
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "release")
    with pytest.raises(Refused, match="targets release: not release, only main"):
        await controller.attach_pull(MAIN, PULL)
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "epic/5")
    assert (await controller.attach_pull(MAIN, PULL))["target"] == "epic/5"
    assert [link.target for link in controller.store.links(WORK)[0]] == ["epic/5"]
    await settle_tasks()


async def test_6372_an_epic_part_merges_with_no_press_and_no_live_check(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={"merge_press": True, "live_check": True}
    )
    await started(deck)
    epic_part(controller)
    await controller.create_pull(MAIN, "", "Widgets", base="epic/5")
    github.checks_by_sha[HEAD] = {"ci": "success"}
    await ready(deck)
    await controller.scan()
    assert github.count("merge") == 0  # still waits for its review
    await verdict(deck, "pass")
    await controller.scan()
    await controller.scan()
    assert github.count("merge") == 1
    assert [e.event for e in controller.store.lifecycle(WORK)][-1] == "completed"
    assert not [m for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]


@pytest.mark.parametrize("ending", ["final pull", "issue closed"])
async def test_6372_the_epics_own_work_stays_open_after_merging_into_its_branch(deck, ending):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={"merge_press": True, "live_check": True}
    )
    await started(deck)
    controller._epic_part = lambda *_: asyncio.sleep(0, "")
    await controller.create_pull(MAIN, "", "Widgets", base="epic/7")
    github.checks_by_sha[HEAD] = {"ci": "success"}
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    for _ in range(4):
        await controller.scan()
    assert github.count("merge") == 1 and github.count("close") == 0
    assert controller.store.lifecycle(WORK)[-1].event == "started"
    assert list(blockers(controller)) == [p.EPIC_GOES_ON]
    (told,) = [m for m in outbox(controller) if p.EPIC_GOES_ON in m[2]]
    assert told[2].startswith("The Work stays open")
    assert not [m for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]
    if ending == "issue closed":
        github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
        await controller.scan()
        assert controller.store.lifecycle(WORK)[-1].event == "completed"
        return
    final = f"{REPO}#41"
    github.pulls[final] = p.PullFact(final, "OPEN", False, HEAD2, "main")
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await controller.attach_pull(MAIN, final)
    await controller.ready(MAIN, {final: {"head": HEAD2}}, "checked")
    await settle_tasks()
    await verdict(deck, "pass", p.first_review_intent(WORK, final), HEAD2)
    await controller.scan()
    assert list(blockers(controller)) == ["needs Merge press"]
    await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await settle_tasks()
    await controller.scan()
    await controller.scan()
    (ask,) = [m for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]
    assert final in ask[2] and PULL not in ask[2]
    record_live(controller, "verified", "seen")
    await controller.scan()
    assert controller.store.lifecycle(WORK)[-1].event == "completed"


async def test_6372_a_part_beside_a_base_pull_waits_for_its_press_and_is_not_checked_live(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={"merge_press": True, "live_check": True}
    )
    await with_pull(deck)
    epic_part(controller)
    other = f"{REPO}#41"
    github.pulls[other] = p.PullFact(other, "OPEN", False, HEAD2, "epic/5")
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await controller.attach_pull(MAIN, other)
    await controller.ready(MAIN, {PULL: {"head": HEAD}, other: {"head": HEAD2}}, "checked")
    await settle_tasks()
    for pull, head in ((PULL, HEAD), (other, HEAD2)):
        await verdict(deck, "pass", p.first_review_intent(WORK, pull), head)
    await controller.scan()
    assert list(blockers(controller)) == ["needs Merge press"] and github.count("merge") == 0
    await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await settle_tasks()
    await controller.scan()
    await controller.scan()
    assert {c[1] for c in github.calls if c[0] == "merge"} == {PULL, other}
    (ask,) = [m for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]
    assert PULL in ask[2] and other not in ask[2]


async def test_6372_a_retargeted_part_joins_again_for_its_epic_and_merges(deck):
    """The report: joined for the base, retargeted to the epic's branch on GitHub."""
    controller, github, *_ = deck
    await with_pull(deck)
    epic_part(controller)
    github.pulls[PULL] = replace(github.pulls[PULL], base="epic/5")
    await ready(deck)
    await controller.scan()
    (blocker,) = [b for b in controller.view(WORK)["blockers"] if b["cause"] == "target changed"]
    assert "attach it again and report Ready" in blocker["next_step"]
    assert f"?pull={PULL.replace('#', '%23')}" in blocker["next_step"]
    await controller.remove_pull(MAIN, PULL)
    assert (await controller.attach_pull(MAIN, PULL))["target"] == "epic/5"
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 1
    assert controller.store.lifecycle(WORK)[-1].event == "completed"


def test_6372_only_an_epics_branch_drops_the_press():
    repo = WorkControllerRepository(repository=REPO, base="main")
    needs = p.needs_press
    assert [needs(repo, t) for t in ("main", "epic/5", "release", "")] == [True, False, True, True]
    assert needs(repo.model_copy(update={"review_only": True}), "epic/5")
    assert needs(repo.model_copy(update={"base": "epic/5"}), "epic/5")


async def test_commands_from_another_chat_are_refused(deck):
    controller, *_ = deck
    await started(deck)
    with pytest.raises(Refused, match="main chat"):
        await controller.create_pull("claude_code:alt:someone-else", "b", "t")


async def test_a_continued_main_chat_keeps_its_commands_by_chat_id(deck):
    controller, *_ = deck
    await started(deck)
    work_id, _repo = controller._work_of_chat("claude_code:alt:next-leg", MAIN)
    assert work_id == WORK


# --- Ready and review -----------------------------------------------------------------------


async def test_a10_a12_ready_starts_the_first_review_once(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    assert (await ready(deck))["stored"] is True
    assert (await ready(deck))["stored"] is True  # a repeated Ready is harmless (#5838)
    await controller.scan()
    assert reviewer.started == [(PULL, HEAD, FIRST)]


async def test_a11_a_stale_head_unknown_pull_or_other_chat_stores_no_ready(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    with pytest.raises(Refused, match="is at"):
        await ready(deck, head=HEAD2)
    with pytest.raises(Refused, match="exactly"):
        await controller.ready(MAIN, {f"{REPO}#99": {"head": HEAD}})
    with pytest.raises(Refused, match="main chat"):
        await controller.ready("claude_code:alt:x", {PULL: {"head": HEAD}})
    assert controller.store.ready(WORK) is None


async def test_last_pull_removed_keeps_the_original_message_id(deck):
    import hashlib

    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    github.pulls[PULL] = replace(github.pulls[PULL], state="CLOSED")
    await controller.scan()
    await controller.scan()
    snap = await controller.snapshot(WORK)
    old = f"reopen it or remove it from the Work|{HEAD}|{snap.ready.seq}"
    digest = hashlib.sha256(old.encode()).hexdigest()[:12]
    [(identity, message)] = [(i, m) for i, _, m in told(controller, WORK) if "closed unmerged" in m]
    assert identity == p.delivery_intent(WORK, "blocker", f"closed unmerged:{PULL}:{digest}")
    step = controller.view(WORK)["blockers"][0]["next_step"]
    assert step in message and "reopen it or remove it" in step
    assert f"/work/pull-requests?pull={REPO}%2340" in step
    await controller.remove_pull(MAIN, PULL)
    await settle_tasks()
    await controller.scan()
    await controller.scan()
    snap = await controller.snapshot(WORK)
    old = f"open one with the create command|membership {snap.membership_seq}|{snap.ready.seq}"
    digest = hashlib.sha256(old.encode()).hexdigest()[:12]
    expected = p.delivery_intent(WORK, "blocker", f"no pull request:{WORK}:{digest}")
    messages = [(i, m) for i, _, m in told(controller, WORK) if "no pull request" in m]
    [(identity, message)] = messages
    assert identity == expected
    assert "Open a PR if changes need merging" in message
    assert "ask once in the question box to close the issue" in message
    assert "Otherwise leave it open" in message
    assert github.count("close") == 0


async def test_a13_a_membership_change_voids_the_ready(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.remove_pull(MAIN, PULL)
    await controller.attach_pull(MAIN, PULL)
    await settle_tasks()
    snap = await controller.snapshot(WORK)
    assert p.ready_covers(snap) == (False, "the Work's pull requests changed after the last Ready")
    assert github.count("merge") == 0


async def test_a14_a20_pass_and_green_checks_merge_once_complete_and_close(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD, "merge")) == 1
    assert controller.merges_told == [(REPO, github.pulls[PULL].base)]
    events = controller.store.lifecycle(WORK)
    assert [e.event for e in events] == ["started", "completed"]
    assert events[-1].detail["merges"] == {PULL: "m" * 40}
    assert github.count("close") == 1
    await controller.scan()
    assert github.count("merge") == 1 and github.count("close") == 1


@pytest.mark.parametrize("busy", [False, True])
async def test_first_bound_code_reviewer_offers_one_press_for_both_pulls(deck, busy, monkeypatch):
    from agentdeck.work_controller import controller as module

    monkeypatch.setattr(module, "WAKE_BUSY_RETRY_S", 0.01)
    controller, github, web, _ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    second = f"{REPO}#99"
    github.pulls[second] = replace(github.pulls[PULL], pull=second, head=HEAD2)
    await controller.attach_pull(MAIN, second)
    await settle_tasks()
    web.bind = False
    await controller.ready(MAIN, {PULL: {"head": HEAD}, second: {"head": HEAD2}})
    await settle_tasks()
    await controller.scan()
    seq = controller.store.ready(WORK).seq
    assert controller.store.attempt(FIRST)[1].phase == "sent"
    assert not controller.view(WORK)["early_merge"]
    with pytest.raises(Refused, match="not offered"):
        await controller.press_merge(WORK, seq)
    if busy:
        controller.store.claim(f"reconcile:{WORK}", "other", 600, controller.now[0])
    runtime_bind(controller, token_of(controller, FIRST), "reviewer")
    assert WORK in await controller.note_bound_starts()
    if busy:
        await asyncio.sleep(0)  # Let the bind wake encounter the outstanding claim.
        controller.store.drop(f"reconcile:{WORK}", "other")
    await settle_tasks()
    assert controller.view(WORK)["early_merge"]
    assert not (await controller.press_merge(WORK, seq))["already"]
    await settle_tasks()
    assert (await controller.press_merge(WORK, seq))["already"]
    await settle_tasks()
    assert github.count("merge") == 0


async def test_early_press_cannot_skip_a_review_or_cross_an_intervening_ready(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    store = controller.store
    first = store.ready(WORK)
    await controller.press_merge(WORK, first.seq)
    await settle_tasks()
    await controller.scan()
    assert github.count("merge") == 0  # checks green, review running
    # Another Ready wins while the old and new diffs are being compared.
    args = (first.membership_seq, frozenset(), "checked")
    store.store_ready(WORK, MAIN, {PULL: (HEAD2, first.pulls[PULL][1])}, *args, previous=first.seq)
    with pytest.raises(Refused, match="another Ready"):
        store.store_ready(WORK, MAIN, first.pulls, *args, previous=first.seq, carry_press=True)
    await ready(deck)
    await controller.scan()
    assert controller.view(WORK)["early_merge"]
    await controller.press_merge(WORK, store.ready(WORK).seq)
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 1


async def test_early_merge_waits_for_review_and_checks_and_follows_identical_diff(deck, tmp_path):
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")

    def commit(message):
        git("add", "file")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            message,
            "--allow-empty",
        )
        return git("rev-parse", "HEAD")

    file = tmp_path / "file"
    file.write_bytes(b"base")
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    base = commit("base")
    file.write_bytes(b"binary\0change")
    head = commit("first")
    github.pulls[PULL] = replace(github.pulls[PULL], head=head, base_sha=base)
    github.checks_by_sha[head] = {"ci": "pending"}
    await ready(deck, head)
    await controller.scan()
    from agentdeck.work_controller.view import parse

    assert parse(controller.view(WORK)).press_offered
    prior = controller.store.ready(WORK)
    target = github.pulls[PULL].base
    assert prior.bases == {PULL: base}
    assert not await controller._same_diff(prior, {PULL: (head, target)}, {PULL: head})
    assert not await controller._same_diff(prior, {PULL: (head, "other")}, prior.bases)
    assert not await controller._same_diff(prior, {PULL: (HEAD2, target)}, prior.bases)
    assert not await controller._same_diff(prior, {}, {})
    seq = controller.store.ready(WORK).seq
    await controller.press_merge(WORK, seq)
    await ready(deck, head)
    await controller.scan()
    assert not controller.view(WORK)["early_merge"]
    assert github.count("merge") == 0
    await verdict(deck, "pass", head=head)
    await controller.scan()
    assert github.count("merge") == 0
    for changed in (False, True):
        if changed:
            file.write_bytes(b"binary\0different")
        new = commit("next")
        github.pulls[PULL] = replace(github.pulls[PULL], head=new)
        github.checks_by_sha[new] = {"ci": "pending"}
        await ready(deck, new)
        await controller.scan()
        assert controller.view(WORK)["early_merge"] is changed
    with pytest.raises(Refused, match="newer Ready"):
        await controller.press_merge(WORK, seq)
    await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    github.checks_by_sha[new] = {"ci": "success"}
    await settle_tasks()
    await controller.scan()
    assert github.count("merge") == 1


async def test_d3_a_merge_press_project_waits_for_the_owners_press_of_this_ready(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    with pytest.raises(Refused, match="not reported Ready"):
        await with_pull(deck) or await controller.press_merge(WORK, 1)
    await passed(deck)
    await controller.scan()
    assert github.count("merge") == 0
    assert [b["cause"] for b in controller.view(WORK)["blockers"]] == ["needs Merge press"]
    assert controller.view(WORK)["blockers"][0]["party"] == "owner"
    # The screens read the links and the Ready the press must name (#5826); a pass that
    # decides the same again tells them nothing new.
    seen = await controller.views([WORK, "github_issue:o/r#404"])
    # One the Controller never ran says so (#5883); one it ran but did not decide since this
    # process started is None.
    assert seen["github_issue:o/r#404"] == {"work_id": "github_issue:o/r#404", "not_run": True}
    controller._memo.pop(WORK)
    assert (await controller.views([WORK]))[WORK] is None
    await controller.scan()
    seen = await controller.views([WORK])
    assert seen[WORK]["links"] == [PULL]
    assert seen[WORK]["ready_seq"] == controller.store.ready(WORK).seq
    told_screens = len(controller.shown_count)
    await controller.scan()
    assert len(controller.shown_count) == told_screens > 0
    # A press for a Ready that is no longer the latest is refused (#5825).
    with pytest.raises(Refused, match="newer Ready"):
        controller.store.press_merge(WORK, 0)
    # A press that names no Ready records nothing (#5826).
    for missing in (None, 0, True, "1"):
        with pytest.raises(Refused, match="names no Ready"):
            await controller.press_merge(WORK, missing)
    seq = controller.store.ready(WORK).seq
    assert (await controller.press_merge(WORK, seq))["already"] is False
    assert (await controller.press_merge(WORK, seq))["already"] is True
    await settle_tasks()
    await controller.scan()
    assert github.count("merge") == 1
    assert [e.event for e in controller.store.lifecycle(WORK)][-1] == "completed"


async def test_a_review_only_project_merges_on_the_review_and_the_press_alone(deck):
    # Owner, 2026-12-19 (#5827): no checks or tests; the review and the Merge press prove it,
    # and the press is asked even where merge_press is off.
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={"required_checks": [], "review_only": True, "merge_press": False}
    )
    await passed(deck)
    await controller.scan()
    assert github.count("merge") == 0
    assert [b["cause"] for b in controller.view(WORK)["blockers"]] == ["needs Merge press"]
    await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await settle_tasks()
    await controller.scan()
    assert github.count("merge") == 1


async def test_an_issue_only_repository_works_in_its_workspace(deck):
    """Issue-only repositories hold cards worked in another managed checkout (#5827)."""
    controller, github, *_ = deck
    widgets = controller.repos[REPO].model_copy(update={"base": "develop"})
    notes = WorkControllerRepository(
        repository="acme/notes", workspace=REPO, account="x:y", review_only=True
    )
    config = WorkControllerConfig(repositories=[widgets, notes])
    # Worked in the workspace's checkout from its base; its own pull requests keep its own
    # base and rules (#5818's audit): review only there, while widgets still needs `ci`.
    assert (notes.checkout, notes.start_base, notes.base) == (widgets.checkout, "develop", "main")
    assert (notes.review_only, notes.required_checks, widgets.review_only) == (True, [], False)
    controller.repos = {r.repository.lower(): r for r in config.repositories}
    prepared = []

    async def prepare(repo, number):
        prepared.append((repo.repository, number))
        return Path(repo.checkout)

    controller._prepare = prepare
    card = "acme/notes#7"
    github.issues[card] = IssueFact("open", frozenset({"agent"}))
    await controller.scan()  # acme/widgets#7 starts too: the names keep the two apart
    assert sorted(prepared) == [("acme/notes", 7), (REPO, 7)]
    brief = _flat(write(card, notes, widgets))
    assert "branch agent/issue-7-notes" in brief and f"into `{REPO}`'s `develop`" in brief
    assert "required checks (ci)" in brief
    # The issue repository decides who reads questions, even before filing (#6000).
    for issue in (card, ""):
        for copy in (False, True):
            source = notes.model_copy(update={"copy_questions": copy})
            target = widgets.model_copy(update={"copy_questions": not copy})
            text = _flat(write(issue, source, target, branch="agent/example", asked="Help"))
            assert text.count("compare the wait with your own time on the change") == 1
            assert ("Shop staff" in text) is copy
            if copy:
                assert "the person who filed the issue answers them" in text
                assert "plain words" in text
                assert "Leave out customer details and never quote private chat" in text
    # Its pull request goes into the workspace from the suffixed branch, by that repository's
    # rules.
    start = p.start_intent(p.work_id_of(card))
    agent = f"claude_code:alt:main-{start.rsplit('#')[-1]}"
    github.create_answer = WriteOutcome("done", {"pull": f"{REPO}#41"})
    with pytest.raises(Refused, match="agent/issue-7-notes"):
        await controller.create_pull(agent, "agent/issue-7", "Notes")
    assert (await controller.create_pull(agent, "", "Notes"))["pull"] == f"{REPO}#41"
    assert ("create", REPO, "agent/issue-7-notes", "develop") in github.calls
    snap = await controller.snapshot(p.work_id_of(card))
    assert snap.repo_of(f"{REPO}#41") is widgets and snap.repo_of("acme/notes#3") is notes
    # A workspace that is not managed here, or has no checkout of its own, is refused.
    for other in ([notes], [widgets.model_copy(update={"checkout": ""}), notes]):
        with pytest.raises(ValueError, match="must be another managed repository"):
            WorkControllerConfig(repositories=[r.model_copy() for r in other])
    # A second `notes` of the same workspace would share its folder.
    clash = WorkControllerRepository(repository="other/Notes", workspace=REPO)
    with pytest.raises(ValueError, match="share one folder"):
        WorkControllerConfig(
            repositories=[
                widgets,
                WorkControllerRepository(repository="acme/notes", workspace=REPO),
                clash,
            ]
        )


def record_live(controller, result, note=""):
    Db(controller.store.path, 30).set_work_live_check(WORK, result, note, MAIN)


def checking_live(controller):
    """The Works whose jobs go ahead as a live check (#6300)."""
    return Db(controller.store.path, 30).works_checking_live()


@pytest.mark.parametrize("connected", [True, False])
async def test_the_live_check_ask_names_the_works_conversations(deck, connected):
    # #6515: its agent leaves a draft for the person waiting there.
    controller, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"live_check": True})
    db = Db(controller.store.path, 30)
    if connected:
        for place in ("spaces/A/threads/1", "C2/17.5", "C3/1"):
            db.connect_thread(ThreadLink(WORK, place, "Google Chat", None, "address"))
    db.connect_thread(ThreadLink("github_issue:o/other#1", "C4/1", "Slack", None, "address"))
    db.disconnect_place(WORK, "C3/1")
    await passed(deck)
    await controller.scan()
    (ask,) = [m[2] for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]
    assert "C3/1" not in ask and "C4/1" not in ask
    if connected:
        assert "`spaces/A/threads/1`, `C2/17.5`. Your first step once the change is deployed" in ask
        assert "leave one draft there" in ask and "waits for no answer and no Send" in ask
    else:
        assert "Conversations of this Work" not in ask and "draft" not in ask


async def test_d4_the_work_completes_only_on_a_live_check_recorded_after_its_ask(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"live_check": True})
    record_live(controller, "verified", "an older version's check")
    assert checking_live(controller) == frozenset()
    await passed(deck)
    await controller.scan()
    assert github.count("merge") == 1 and checking_live(controller) == {WORK}
    asks = [m for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]
    assert len(asks) == 1 and "m" * 40 in asks[0][2] and asks[0][1] == MAIN
    assert "at most 500 characters" in asks[0][2]
    from agentdeck.work_resolution import ResolutionError, normalize_live_check

    assert normalize_live_check("verified", "x" * 500)[1] == "x" * 500
    with pytest.raises(ResolutionError, match="500"):
        normalize_live_check("verified", "x" * 501)
    assert [e.event for e in controller.store.lifecycle(WORK)] == ["started"]
    assert [b["cause"] for b in controller.view(WORK)["blockers"]] == ["live check pending"]
    record_live(controller, "not_live", "deploy still on the old version")
    assert checking_live(controller) == frozenset()
    await controller.scan()
    await controller.scan()
    failed = [m for m in outbox(controller) if ":live-failed:" in m[0]]
    assert len(failed) == 1 and "old version" in failed[0][2]
    assert "Wait for the deploy again" in failed[0][2] and "new pull request" not in failed[0][2]
    assert [e.event for e in controller.store.lifecycle(WORK)] == ["started"]
    assert len([m for m in outbox(controller) if m[0].startswith(p.live_check_prefix(WORK))]) == 1
    assert "wake-on" in asks[0][2] and "needs_action" in asks[0][2]
    # Documents or tests alone wait for no deploy; the way out comes before the wait (#6717).
    assert asks[0][2].index("record `nothing_to_check` now") < asks[0][2].index("Wait until the")
    for result, party, note in (
        ("waiting", "agent", "workspace approval"),
        ("waiting", "agent", "still awaiting approval"),
        ("needs_action", "owner", "Sign in and reply in chat"),
        ("failed", "agent", "image missing"),
    ):
        record_live(controller, result, note)
        await controller.scan()
        (blocker,) = controller.view(WORK)["blockers"]
        assert blocker["party"] == party and note in blocker["next_step"]
        assert github.count("close") == 0
        if result != "failed":
            assert [m for m in outbox(controller) if ":live-failed:" in m[0]] == failed
    record_live(controller, "verified", "ran it on the merge")
    # The record wakes the Controller at once; an unmanaged Work wakes nothing.
    assert (await controller.live_checked("o/elsewhere#9"))["woken"] is False
    assert (await controller.live_checked(WORK))["woken"] is True
    await settle_tasks()
    assert [e.event for e in controller.store.lifecycle(WORK)] == ["started", "completed"]
    assert github.count("close") == 1


async def test_d4_an_action_the_owner_must_take_holds_the_work(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"live_check": True})
    await passed(deck)
    await controller.scan()
    record_live(controller, "needs_action", "sign in")
    await controller.scan()
    blockers = controller.view(WORK)["blockers"]
    assert [(b["cause"], b["party"]) for b in blockers] == [
        ("action needed before live check", "owner")
    ]
    assert github.count("close") == 0

    # The step holds completion, but the same chat can still correct a miss (#6246).
    follow = f"{REPO}#41"
    github.pulls[follow] = p.PullFact(follow, "OPEN", False, HEAD2, "main")
    await controller.attach_pull(MAIN, follow)
    assert (await controller.ready(MAIN, {follow: {"head": HEAD2}}, "fixed"))["stored"]
    await settle_tasks()
    assert token_of(controller, p.first_review_intent(WORK, follow))
    assert github.count("merge") == 1 and github.count("close") == 0


async def test_a_stored_ask_to_try_it_live_no_longer_holds_the_work(deck):
    # #6257: recorded before the status was removed, it counts as checked.
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"live_check": True})
    await passed(deck)
    await controller.scan()
    record_live(controller, "needs_person", "open the page on a phone")
    await controller.scan()
    await settle_tasks()
    assert controller.view(WORK)["status"] == "completed" and github.count("close") == 1
    # Nor is an agent told of a result it can no longer record.
    assert "needs_person" not in p.LIVE_CHECK_TEXT
    assert "only a person can judge" in p.LIVE_CHECK_TEXT
    # A path run only by chance is set off, not awaited; a copy proves no timing (#6579).
    assert "set that off yourself now" in p.LIVE_CHECK_TEXT
    assert "wait for the real event" in p.LIVE_CHECK_TEXT
    # The last message most agents read before their Work closes: where a question stays (#6393).
    sent = p.LIVE_CHECK_TEXT.format(merged="o/r#1", shas="abc")
    assert "/person-steps` and `{\"questions\": [\"<one question>\"]}`" in sent


@pytest.mark.parametrize("result", ["", "not_live", "needs_action"])
async def test_an_issue_closed_after_the_live_check_ask_completes_the_work(deck, result):
    # #6109: the owner closed the issue and the page still asked them to close it.
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"live_check": True})
    await passed(deck)
    # Closed before the ask, as by a "Closes #7" in the merge: the live check stays.
    shut = replace(github.issues[ISSUE], state="closed", closed_at="2020-01-01T00:00:00Z")
    github.issues[ISSUE] = shut
    await controller.scan()
    await controller.scan()
    if result:
        record_live(controller, result, "note")
        await controller.scan()
    assert [e.event for e in controller.store.lifecycle(WORK)] == ["started"]
    assert controller.view(WORK)["blockers"]
    assert checking_live(controller) == (frozenset() if result else {WORK})
    github.issues[ISSUE] = replace(shut, closed_at="2100-01-01T00:00:00Z")
    await controller.scan()
    await controller.scan()
    assert controller.view(WORK)["status"] == "completed"
    assert checking_live(controller) == frozenset()
    assert [e.event for e in controller.store.lifecycle(WORK)] == ["started", "completed"]
    # Reopened, the Work goes on: the deck does not close the issue again.
    github.issues[ISSUE] = replace(shut, state="open", closed_at="")
    await controller.scan()
    await controller.scan()
    events = [e.event for e in controller.store.lifecycle(WORK)]
    assert events == ["started", "completed", "reopened"] and github.count("close") == 0
    assert checking_live(controller) == frozenset(), "the ask from before the reopen is over"


def _finished_works(controller, github, count: int) -> list[str]:
    """``count`` more Works, each completed with its issue closed."""
    works = []
    for n in range(100, 100 + count):
        issue = f"{REPO}#{n}"
        github.issues[issue] = IssueFact("closed", frozenset({"agent"}))
        work = controller.store.ensure_work(issue)
        controller.store.record_started(work, f"wc-start:{work}", f"key-{n}")
        assert controller.store.complete(work, 0, {}, issue_closed=True)
        works.append(work)
    return works


def _visits(controller, monkeypatch) -> list[str]:
    seen, reconcile = [], controller.reconcile

    async def record(work_id):
        seen.append(work_id)
        return await reconcile(work_id)

    monkeypatch.setattr(controller, "reconcile", record)
    return seen


async def test_a_scan_visits_every_unfinished_work_and_only_some_finished_ones(deck, monkeypatch):
    """#6368: 784 finished Works made a scan take 9 minutes."""
    from agentdeck.work_controller import controller as module

    monkeypatch.setattr(module, "FINISHED_PER_SCAN", 2)
    controller, github, _web, _ = deck
    finished = _finished_works(controller, github, 5)
    seen = _visits(controller, monkeypatch)
    rounds = []
    for _ in range(3):
        seen.clear()
        await controller.scan()
        assert seen[0] == WORK  # the unfinished one first, on every scan
        rounds.append(seen[1:])
    assert [len(r) for r in rounds] == [2, 2, 1]
    assert sorted(w for r in rounds for w in r) == sorted(finished)


@pytest.mark.parametrize("label_kept", [True, False])
async def test_a_reopened_issue_no_webhook_told_of_is_still_noticed(deck, monkeypatch, label_kept):
    from agentdeck.work_controller import controller as module

    monkeypatch.setattr(module, "FINISHED_PER_SCAN", 1)
    controller, github, _web, _ = deck
    finished = _finished_works(controller, github, 4)
    await controller.scan()
    # The one the slow round comes to last.
    work = controller._finished[-1]
    labels = frozenset({"agent"} if label_kept else ())
    github.issues[p.issue_of(work)] = IssueFact("open", labels)
    for _ in range(1 if label_kept else len(finished) - 1):
        assert controller.store.lifecycle(work)[-1].event == "completed"
        await controller.scan()
    assert controller.store.lifecycle(work)[-1].event == "reopened"


async def test_a_finished_work_with_something_left_to_do_is_visited_every_scan(deck, monkeypatch):
    from agentdeck.work_controller import controller as module

    controller, github, _web, _ = deck
    owing, copies, idle = _finished_works(controller, github, 3)
    await controller.scan()
    monkeypatch.setattr(module, "FINISHED_PER_SCAN", 0)
    memo = controller._memo
    unread = p.Decision("completed", blockers=(p.Blocker("issue unreadable", "", "deck", ""),))
    memo[owing] = replace(memo[owing], decision=unread)
    synced = p.Decision("completed", actions=(p.SyncQuestions(),))
    memo[copies] = replace(memo[copies], decision=synced)
    seen = _visits(controller, monkeypatch)
    await controller.scan()
    assert owing in seen and copies not in seen and idle not in seen
    memo[owing] = replace(memo[owing], decision=p.Decision("completed", (p.CloseIssue("x", "y"),)))
    seen.clear()
    await controller.scan()
    assert owing in seen


async def test_a15_another_token_or_a_second_verdict_is_refused(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    with pytest.raises(Refused, match="names no review"):
        await verdict(deck, "pass", token=START)
    with pytest.raises(Refused, match="names no review"):
        await verdict(deck, "pass", token="wc-review:forged#a1")
    # The attempt id alone, or a token made up for it, does not speak for the review (#5838).
    first = FIRST
    for forged in (first, f"{first}.{'0' * 32}"):
        with pytest.raises(Refused, match="not this review's own"):
            await controller.review_message(forged, ISSUE, f"/reviewed pass {HEAD}")
        with pytest.raises(Refused, match="not this review's own"):
            await controller.review_message(forged, ISSUE, f"/claude Review of {PULL} at {HEAD}\nx")
    assert (await verdict(deck, "changes-needed", body="fix x"))["received"] == "verdict"
    assert (await verdict(deck, "changes-needed"))["again"] is True
    with pytest.raises(Refused, match="another result"):
        await verdict(deck, "pass")


async def test_a17_a18_findings_reach_the_main_chat_once_and_hold_the_merge(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "changes-needed", body="fix x")
    await controller.scan()
    await controller.scan()
    findings = [row for row in outbox(controller) if ":findings:" in row[0]]
    assert len(findings) == 1 and findings[0][1] == MAIN and "fix x" in findings[0][2]
    assert github.count("merge") == 0
    # The agent fixes, pushes, asks for a second review and reports Ready naming the result.
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await controller.review_request(MAIN, "ask1", [PULL], "fixed x")
    await settle_tasks()
    await ready(deck, head=HEAD2)
    await controller.scan()
    ask = p.ask_review_intent(WORK, "ask1", PULL)
    assert reviewer.started[-1] == (PULL, HEAD2, ask)
    assert github.count("merge") == 0  # the asked review is required once asked
    await verdict(deck, "pass", token=ask, head=HEAD2)
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD2, "merge")) == 1
    assert len(reviewer.started) == 2  # no automatic third review


async def test_a_check_that_fails_again_on_the_same_commit_is_told_again(deck):
    """#6346: its agent re-ran the check and it failed anew; one failure read twice is one."""
    from agentdeck.work_controller.github import conclusions

    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)

    def failed(run):
        found = {"id": run, "name": "ci", "status": "completed", "conclusion": "failure"}
        github.checks_by_sha[HEAD] = conclusions([{"check_runs": [found]}], [])

    counts = []
    for run in (5, 5, 6, 6):
        failed(run)
        await controller.scan()
        await controller.scan()
        counts.append(len([m for i, _, m in told(controller, WORK) if "check failure" in m]))
    assert counts == [1, 1, 2, 2]


async def test_a_fix_and_a_renewed_ready_release_without_a_second_review(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "minor", body="nit")
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await ready(deck, head=HEAD2)
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD2, "merge")) == 1
    assert len(reviewer.started) == 1


@pytest.mark.parametrize(
    ("checks", "cause"),
    [
        ({"ci": "pending"}, "check pending"),
        ({"ci": "failure"}, "check failure"),
        ({"ci": "action_required"}, "check action_required"),
        ({}, "check missing"),
        (None, "checks unreadable"),
    ],
)
async def test_a19_a_check_not_green_holds_the_merge(deck, checks, cause):
    controller, github, web, _ = deck
    await with_pull(deck)
    github.checks_by_sha[HEAD] = checks
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 0
    assert cause in [b["cause"] for b in controller.view(WORK)["blockers"]]


def told_never_started(controller) -> list[str]:
    return [m for i, _c, m in outbox(controller) if ":blocker:check never started:" in i]


async def test_a_required_check_that_never_starts_is_told_once_per_ready(deck):
    """#6332: Drone lost a commit, and its Work waited 67 hours with nobody told."""
    controller, github, *_ = deck
    await passed(deck, {})
    at = controller.store.ready(WORK).at
    controller.now[0] = at + p.CHECK_START_S - 1
    await controller.scan()
    assert told_never_started(controller) == []
    assert "check missing" in blockers(controller)
    controller.now[0] = at + p.CHECK_START_S
    await controller.scan()
    controller.now[0] += 3600
    await controller.scan()
    assert len(told_never_started(controller)) == 1
    assert f"{PULL}:ci" in told_never_started(controller)[0]
    assert [b["party"] for b in controller.view(WORK)["blockers"]] == ["agent"]
    # A head pushed after the Ready has no clock until its own Ready, which starts a new one.
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {}
    await controller.scan()
    assert "check missing" in blockers(controller)
    controller.now[0] = at  # the Ready is stored on the real clock
    await ready(deck, head=HEAD2)
    controller.now[0] = controller.store.ready(WORK).at + 1
    await controller.scan()
    assert len(told_never_started(controller)) == 1
    controller.now[0] += p.CHECK_START_S
    await controller.scan()
    assert len(told_never_started(controller)) == 2
    assert github.count("merge") == 0
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await controller.scan()
    assert github.count("merge") == 1


@pytest.mark.parametrize("checks", [{"ci": "pending"}, None])
async def test_a_check_that_runs_or_cannot_be_read_is_never_told_as_lost(deck, checks):
    controller, github, *_ = deck
    await passed(deck, {"ci": "pending"})
    github.checks_by_sha[HEAD] = checks
    controller.now[0] = controller.store.ready(WORK).at + 100 * p.CHECK_START_S
    await controller.scan()
    assert told_never_started(controller) == []
    assert [b["party"] for b in controller.view(WORK)["blockers"]] == ["deck"]
    assert github.count("merge") == 0


async def deliver_batch(controller, *events):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentdeck.webhook_tailer import Delivery
    from agentdeck.work_controller.runner import _deliveries

    rows = [
        Delivery(repo, str(i), event, "", {}, json.dumps(body).encode(), i)
        for i, (repo, event, body) in enumerate(events)
    ]
    await _deliveries(controller, SimpleNamespace(read=lambda: rows, commit_off_loop=AsyncMock()))


@pytest.mark.parametrize("state", ["success", "failure", "error", "missed"])
async def test_commit_status_rechecks_live_ci_or_scan_recovers(deck, state):
    controller, github, *_ = deck
    await passed(deck, {"ci": "pending"})
    await controller.scan()
    assert github.count("merge") == 0
    github.checks_by_sha[HEAD] = {"ci": "success" if state == "missed" else state}
    if state == "missed":
        await controller.scan()
    else:
        status = (REPO.upper(), "status", {"sha": HEAD, "state": state, "context": "ci"})
        await deliver_batch(controller, status)
        if state == "success":
            assert github.count("merge") == 1
        else:
            assert f"check {state}" in [b["cause"] for b in controller.view(WORK)["blockers"]]
            assert github.count("merge") == 0
            github.checks_by_sha[HEAD] = {"ci": "success"}  # late failure after a rerun
        await deliver_batch(controller, status)
    assert github.count("merge") == 1


async def test_status_matches_only_known_open_heads_and_batches_with_pull_hints(deck):
    from unittest.mock import AsyncMock

    controller, github, *_ = deck
    await with_pull(deck)
    await controller.scan()
    controller.repos[GADGETS] = controller.repos[REPO].model_copy(update={"repository": GADGETS})
    for n, state in [(41, "OPEN"), (42, "CLOSED"), (43, None)]:
        ref = f"{REPO}#{n}"
        controller.store.add_pull(WORK, ref, "master", MAIN, lambda: "")
        if state:
            github.pulls[ref] = replace(github.pulls[PULL], pull=ref, state=state, head=HEAD2)
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    await controller.scan()
    controller.note_pull = note = AsyncMock()
    body = {"sha": HEAD2, "state": "success"}
    await deliver_batch(
        controller,
        (REPO, "status", dict(body, sha=HEAD)),
        (REPO, "status", dict(body, sha=HEAD3)),
        (REPO, "status", dict(body, state="pending")),
        (REPO, "status", {"state": "success"}),
        (GADGETS, "status", body),
        (REPO, "deployment_status", body),
    )
    note.assert_not_awaited()
    status = (REPO, "status", body)
    check = (REPO, "check_run", {"check_run": {"pull_requests": [{"number": 40}]}})
    for events in [(status, status), (check, status), (status, check)]:
        await deliver_batch(controller, *events)
        assert [c.args[0] for c in note.await_args_list] == [PULL, f"{REPO}#41"]
        note.reset_mock()
    await deliver_batch(
        controller,
        (REPO, "status", dict(body, sha=HEAD3)),
        (REPO, "pull_request", {"action": "synchronize", "pull_request": {"number": 40}}),
    )
    note.assert_awaited_once_with(PULL)


async def test_a19_no_required_checks_configured_never_merges(deck):
    controller, github, web, _ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"required_checks": []})
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 0
    assert "no required checks" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    # Where the owner set the agent to run its own tests (#5908), its Ready and the review
    # are the proof: the same head merges, with no press where merge_press is off.
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"agent_tests": True})
    await controller.scan()
    assert github.count("merge") == 1


def _controller_toml(path: Path, checkout: Path, *, enabled=True, extra="") -> None:
    path.write_text(
        f"""[work_controller]
enabled = {"true" if enabled else "false"}
dispatch = true

[[work_controller.repositories]]
repository = "{REPO}"
checkout = "{checkout}"
account = "claude_code:alt"
merge_press = false
live_check = false
{extra}
""",
        encoding="utf-8",
    )


async def test_a_saved_config_applies_at_once_and_a_bad_one_keeps_the_old_rules(deck, tmp_path):
    # #5918: a change to config.toml applies on the next pass, with no restart; a file that
    # does not load, validate or keep the Controller on changes nothing and says so.
    from agentdeck.config import load_config
    from agentdeck.work_controller import runner

    controller, github, *_ = deck
    path = tmp_path / "config.toml"
    _controller_toml(path, tmp_path)
    settings = runner.Settings(load_config(path), path)
    assert not settings.pending()
    assert runner.reload(controller, settings) is False  # nothing saved since the start
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"required_checks": []})
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 0
    for bad in (
        "agent_tests = [",  # not TOML
        'workspace = "acme/elsewhere"',  # fails validation
    ):
        _controller_toml(path, tmp_path, extra=f"agent_tests = true\n{bad}")
        assert runner.reload(controller, settings) is False
        await controller.scan()
        assert github.count("merge") == 0 and not controller.repos[REPO].agent_tests
        assert "did not load" in controller.settings_error
        (shown,) = [
            b for b in controller.view(WORK)["blockers"] if b["cause"] == "config.toml not applied"
        ]
        assert shown["party"] == "deck" and "still run" in shown["next_step"]
    _controller_toml(path, tmp_path, enabled=False, extra="agent_tests = true")
    assert runner.reload(controller, settings) is False
    assert "needs a restart" in controller.settings_error
    assert not controller.repos[REPO].agent_tests and controller.dispatch is True
    # The owner's save that loads: the next pass merges under the new rule, the note goes.
    _controller_toml(path, tmp_path, extra="agent_tests = true")
    assert settings.pending()
    assert runner.reload(controller, settings) is True
    assert not settings.pending()
    assert controller.settings_error == "" and settings.config.work_controller.enabled
    await controller.scan()
    assert github.count("merge") == 1
    assert "config.toml not applied" not in [b["cause"] for b in controller.view(WORK)["blockers"]]


async def test_a_draft_is_neither_reviewed_nor_merged(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck, draft=True)
    await controller.scan()
    assert not reviewer.started and not outbox(controller)
    github.pulls[PULL] = replace(github.pulls[PULL], draft=False)
    await controller.scan()
    assert "needs Ready" in blockers(controller) and github.count("merge") == 0
    github.pulls[PULL] = replace(github.pulls[PULL], draft=True)
    await ready(deck)
    await controller.scan()
    assert reviewer.started == [] and github.count("merge") == 0
    draft = next(b for b in controller.view(WORK)["blockers"] if b["cause"] == "draft")
    assert not draft["next_step"] and not outbox(controller)
    github.checks_by_sha[HEAD] = {"ci": "failure"}
    await controller.scan()
    assert len(outbox(controller)) == 1 and "check failure" in outbox(controller)[0][2]


@pytest.mark.parametrize("paused", [True, False])
async def test_return_to_draft_after_review_is_silent(deck, paused):
    controller, github, *_ = deck
    await passed(deck, {"ci": "pending"})
    if paused:
        issue = github.issues[ISSUE]
        github.issues[ISSUE] = replace(issue, labels=issue.labels | {"paused"})
    github.pulls[PULL] = replace(github.pulls[PULL], draft=True)
    github.checks_by_sha[HEAD] = {"ci": "success"}
    await controller.scan()
    await controller.scan()
    assert "draft" in blockers(controller) and github.count("merge") == 0
    assert not any(":draft:" in row[0] for row in outbox(controller))
    pull = github.pulls.pop(PULL)
    await controller.scan()
    assert "pull request unreadable" in blockers(controller) and github.count("merge") == 0
    github.pulls[PULL] = replace(pull, draft=False)
    await controller.scan()
    assert github.count("merge") == 1


# --- merge and completion -------------------------------------------------------------------


async def passed(deck, checks=None):
    controller, github, *_ = deck
    await with_pull(deck)
    if checks is not None:
        github.checks_by_sha[HEAD] = checks
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass", body="")


async def test_a21_a_refused_merge_is_told_once_and_a_new_ready_retries_it(deck):
    # #5842: the agent is told "report Ready again", and that Ready now retries the merge.
    controller, github, web, _ = deck
    github.merge_answers = [WriteOutcome("refused", {"reason": "not mergeable", "status": 405})]
    await passed(deck)
    await controller.scan()
    assert github.count("merge") == 1
    assert controller.merges_told == []
    told = [r for r in outbox(controller) if ":merge refused:" in r[0]]
    assert len(told) == 1 and "report Ready again" in told[0][2]
    await controller.scan()
    assert github.count("merge") == 1
    await ready(deck)
    await controller.scan()
    assert github.count("merge") == 2
    assert controller.view(WORK)["status"] in ("completed", "completing")


async def test_a22_an_unknown_merge_is_never_sent_again_even_after_a_push(deck):
    controller, github, web, _ = deck
    github.merge_answers = [WriteOutcome("unknown", {"reason": "timeout"})]
    await passed(deck)
    await controller.scan()
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await ready(deck, head=HEAD2)
    await controller.scan()
    assert github.count("merge") == 1
    assert "merge outcome unknown" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    assert controller.merges_told == []
    github.pulls[PULL] = replace(github.pulls[PULL], state="CLOSED")
    await controller.scan()
    causes = [b["cause"] for b in controller.view(WORK)["blockers"]]
    assert "merge outcome unknown" in causes and "closed unmerged" not in causes
    with pytest.raises(Refused, match="may have happened"):
        await controller.remove_pull(MAIN, PULL)
    # GitHub then shows it merged: observed merged counts as merged, with no owner blocker.
    github.pulls[PULL] = replace(github.pulls[PULL], state="MERGED", merge_sha="m" * 40)
    await controller.scan()
    assert "merge outcome unknown" not in [b["cause"] for b in controller.view(WORK)["blockers"]]
    assert controller.view(WORK)["status"] in ("completed", "completing", "checking live")
    assert github.count("merge") == 1


async def test_a23_a_head_moved_before_the_put_sends_nothing(deck):
    controller, github, web, _ = deck
    await passed(deck, checks={"ci": "pending"})
    github.checks_by_sha[HEAD] = {"ci": "success"}
    hold(controller, SLOT, WORK)  # taking the slot is a pass of its own
    snap = await controller.snapshot(WORK)
    decision = p.decide(snap)
    merge = next(a for a in decision.actions if isinstance(a, p.MergePR))
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    assert await controller._merge(snap, merge) is True
    assert github.count("merge") == 0
    assert controller.store.attempt(merge.attempt_id) is None


async def test_a24_two_connections_reserve_one_attempt_once(deck, tmp_path):
    controller = deck[0]
    other = WorkStore(controller.store.path)
    try:
        assert controller.store.reserve("wc-close:w:1#a1", "w", "close") is True
        assert other.reserve("wc-close:w:1#a1", "w", "close") is False
        assert controller.store.mark_sent("wc-close:w:1#a1") is True
        assert other.mark_sent("wc-close:w:1#a1") is False
    finally:
        other.close()


async def test_a25_a_failed_reservation_dispatches_nothing(deck, monkeypatch):
    controller, github, web, _ = deck

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(controller.store, "reserve", broken)
    await controller.scan()  # logged per Work, not raised
    assert web.starts == []


async def test_a26_a_lost_close_answer_is_left_for_a_person(deck):
    # A send with no answer is never repeated (#5827): while the issue reads open the owner is
    # asked; a close by hand settles it.
    controller, github, web, _ = deck
    github.close_answers = [WriteOutcome("unknown", {"reason": "timeout"})]
    await passed(deck)
    assert github.count("close") == 1
    await controller.scan()
    assert github.count("close") == 1
    assert "close unknown" in blockers(controller)
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.scan()
    assert github.count("close") == 1
    completed = controller.store.lifecycle(WORK)[-1]
    close = p.close_intent(WORK, completed.seq)
    assert controller.store.attempt(close)[1].outcome == "done"


def test_merge_outcome_needs_merged_true_and_a_sha():
    assert merge_outcome(0, b'{"merged": true, "sha": "abc"}', b"").state == "done"
    assert merge_outcome(0, b'{"merged": false}', b"").state == "unknown"
    assert merge_outcome(1, b'{"message": "no"}', b"gh: HTTP 405").state == "refused"
    assert merge_outcome(1, b"", b"connection reset").state == "unknown"


def test_update_outcome_accepted_is_done_and_only_known_refusals_are_refused():
    assert update_outcome(0, b'{"message": "Updating pull request branch."}', b"").state == "done"
    for status in (403, 404, 422):
        refused = update_outcome(1, b'{"message": "no"}', f"gh: HTTP {status}".encode())
        assert (refused.state, refused.detail["status"]) == ("refused", status)
    assert update_outcome(1, b"", b"connection reset").state == "unknown"


async def test_the_retest_checkout_is_detached_at_exactly_the_pull_head(tmp_path):
    import subprocess

    from agentdeck.work_controller.controller import (
        prepare_retest_checkout,
        remove_retest_checkout,
        retest_path,
    )

    def git(*args, cwd):
        return subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=cwd, check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip

    origin, root = tmp_path / "origin", tmp_path / "root"
    git("init", "-q", "-b", "main", str(origin), cwd=tmp_path)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=origin)
    git("clone", "-q", str(origin), str(root), cwd=tmp_path)
    heads = []
    for message in ("first", "second"):
        git("commit", "-q", "--allow-empty", "-m", message, cwd=origin)
        heads.append(git("rev-parse", "HEAD", cwd=origin))
        git("update-ref", "refs/pull/40/head", heads[-1], cwd=origin)
        repo = WorkControllerRepository(repository=REPO, checkout=str(root), base="main")
        path = await prepare_retest_checkout(repo, ISSUE, PULL, heads[-1])
        assert path == retest_path(repo, ISSUE) and path.parent == root / ".worktrees"
        assert git("rev-parse", "HEAD", cwd=path) == heads[-1]
        # A clean copy: what the test of the previous head left (untracked or ignored) is gone.
        assert not (path / "left-over").exists()
        (path / "left-over").write_text("generated by the last test")
    # A second test of the same head never cleans what the first one is using.
    assert await prepare_retest_checkout(repo, ISSUE, PULL, heads[-1]) == path
    assert (path / "left-over").exists()
    # The same issue number in another repository gets a checkout of its own, whatever
    # dashes and slashes the names hold.
    assert retest_path(repo, "other/place#7") != path
    assert retest_path(repo, "a-b/c#7") != retest_path(repo, "a/b-c#7")
    with pytest.raises(RuntimeError):
        await prepare_retest_checkout(repo, ISSUE, PULL, "0" * 40)
    await remove_retest_checkout(repo, ISSUE)
    assert not path.exists()
    # A folder removed by hand while git still lists it: the next retest still prepares.
    await prepare_retest_checkout(repo, ISSUE, PULL, heads[-1])
    import shutil

    shutil.rmtree(path)
    assert await prepare_retest_checkout(repo, ISSUE, PULL, heads[-1]) == path


# --- the web's side -------------------------------------------------------------------------


def _web_app(tmp_path, *, result=None, chats=None, refusal="", answers=None):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentdeck.models import InjectResult
    from agentdeck.web.routes_controller import router
    from agentdeck.work_controller.runner import caller_key_path, write_caller_key

    config = SimpleNamespace(
        history=SimpleNamespace(db_path=tmp_path / "deck.db"),
        github_webhook=SimpleNamespace(store_path=tmp_path / "hooks"),
    )
    Db(config.history.db_path, 30)
    key = write_caller_key(caller_key_path(config))
    calls = []

    class Injector:
        async def start_new(self, account, provider, cwd, message, **kwargs):
            calls.append((account.key, cwd, kwargs))
            return result or InjectResult(True)

        async def new_start_answer(self, account_key):
            return answers.pop(0) if answers else InjectResult(True, session_id="s")

        def start_refusal(self, provider, account):
            return refusal

        def started_chat(self, token):
            return None

    chats = chats or {}

    class State:
        sessions = {}

        def session_key_for_token(self, token):
            return chats.get(token)

        def chat_for_session(self, key):
            return SimpleNamespace(chat_id=f"chat-of-{key}")

    app = FastAPI()
    app.include_router(router)
    app.state.config = config
    app.state.accounts = [SimpleNamespace(key="claude_code:alt", provider_id="claude_code")]
    app.state.injector = Injector()
    app.state.app_state = State()
    return TestClient(app), key, calls, config


def test_pull_route_rejects_repo_before_creating_in_the_default_repository(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from agentdeck.web import routes_controller

    client, *_ = _web_app(tmp_path)
    monkeypatch.setattr(
        routes_controller,
        "chat_of",
        lambda request, key, body: {"session_key": key, "chat_id": "chat"},
    )
    monkeypatch.setattr(routes_controller, "_registered", lambda request, key, joined: joined)
    call = AsyncMock(return_value={"pull": PULL})
    monkeypatch.setattr(routes_controller, "controller_call", call)
    url = f"/api/sessions/{MAIN}/work/pull-requests"
    body = {"head": "agent/issue-7", "title": "Widgets", "body": "Refs #7", "base": "other"}
    for fields in (
        {"repo": REPO},
        {"repo": ""},
        {"repo": None},
        {"repo": REPO, "repository": REPO},
        {"repo": REPO, "repository": GADGETS},
    ):
        response = client.post(url, json=body | fields)
        assert response.status_code == 400
        assert '"repository": "owner/repo"' in response.json()["detail"]
    call.assert_not_called()

    for fields in ({}, {"repository": REPO}):
        assert client.post(url, json=body | fields).status_code == 200
        assert call.await_args.args[1] == "create_pull"
        assert call.await_args.kwargs["repository"] == fields.get("repository", "")
        assert call.await_args.kwargs["base"] == "other"
        assert call.await_args.kwargs["draft"] is False
    assert client.post(url, json=body | {"draft": "true"}).status_code == 400
    assert client.post(url, json=body | {"draft": True}).status_code == 200
    assert call.await_args.kwargs["draft"] is True
    assert client.post(url, json={"attach": PULL, "repo": REPO}).status_code == 200
    assert call.await_args.args[1] == "attach_pull"
    assert call.await_args.kwargs["pull"] == PULL
    assert call.await_count == 4


async def test_a_joined_pull_request_is_on_the_chats_list_too(deck, tmp_path, monkeypatch):
    # #6016: create and attach put it on both lists, a refusal on neither, a remove takes it
    # off both. The answers are the real Controller's.
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI, HTTPException

    from agentdeck import deck_bug
    from agentdeck.state import AppState
    from agentdeck.web import routes_api, routes_controller

    controller, github, *_ = deck
    await started(deck)
    state = AppState()

    async def call(request, method, **kwargs):
        try:
            return await getattr(controller, method)(**kwargs)
        except Refused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    monkeypatch.setattr(routes_controller, "controller_call", call)
    monkeypatch.setattr(
        routes_controller,
        "chat_of",
        lambda request, key, body=None: {"session_key": key, "chat_id": ""},
    )
    monkeypatch.setattr(routes_api, "resolve_chat_key", lambda request, key: (key, None))
    reports = []
    monkeypatch.setattr(
        deck_bug, "report", lambda *_a, **kw: reports.append(kw["pull_request"]) or {}
    )
    app = FastAPI()
    app.state.deck_bug_limiter = object()
    app.include_router(routes_controller.router)
    app.include_router(routes_api.router)
    app.state.config = SimpleNamespace()
    app.state.app_state = state
    app.state.control_db = Db(tmp_path / "deck.db", 30)
    app.state.controller_store = controller.store
    url = f"/api/sessions/{MAIN}/work/pull-requests"

    def listed():
        return [(f"{r.repository}#{r.number}", r.work_id) for r in state.pull_requests_for(MAIN)]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        refused = await client.post(url, json={"head": "someone-elses", "title": "Widgets"})
        assert refused.status_code == 409 and listed() == []
        # A lost answer adds nothing; the same create again finds the pull request and adds it.
        github.create_answer = WriteOutcome("unknown", {"reason": "timeout"})
        lost = await client.post(url, json={"title": "Widgets"})
        assert lost.status_code == 409 and listed() == []
        github.create_answer, github.branch_pulls = None, [PULL]
        github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "main")
        made = await client.post(url, json={"title": "Widgets"})
        assert made.status_code == 200 and github.count("create") == 1, made.text
        pull = made.json()["pull"]
        assert listed() == [(pull, WORK)]
        bug = {"topic": "a_topic", "expected": "one", "observed": "two", "pull_request": pull}
        reported = await client.post(f"/api/sessions/{MAIN}/deck-bug", json=bug)
        assert reported.status_code == 200, reported.text
        assert reports == [pull]
        other = f"{REPO}#41"
        github.pulls[other] = p.PullFact(other, "OPEN", False, HEAD2, "main")
        for _ in range(2):
            assert (await client.post(url, json={"attach": other})).status_code == 200
        assert listed() == [(pull, WORK), (other, WORK)]
        joined = {link.pull for link in controller.store.links(WORK)[0]}
        assert joined == {pull, other}
        shown = (await client.get(f"/api/sessions/{MAIN}/pull-requests")).json()
        assert [row["number"] for row in shown["pull_requests"]] == [
            int(x.partition("#")[2]) for x in (pull, other)
        ]
        github.pulls[other] = replace(github.pulls[other], state="CLOSED")
        session_url = f"/api/sessions/{MAIN}/pull-requests"
        assert (await client.delete(session_url, params={"pull_request": other})).status_code == 200
        assert listed() == [(pull, WORK)]
        await controller.scan()
        assert any(
            b["cause"] == "closed unmerged" and b["subject"] == other
            for b in controller.view(WORK)["blockers"]
        )
        assert (await client.delete(f"{url}?pull={REPO}%2341")).status_code == 200
        assert listed() == [(pull, WORK)]
        assert {link.pull for link in controller.store.links(WORK)[0]} == {pull}
        second = f"{GADGETS}#5"
        controller.repos[GADGETS] = controller.repos[REPO].model_copy(
            update={"repository": GADGETS}
        )
        github.create_answer = WriteOutcome("done", {"pull": second})
        made = await client.post(url, json={"title": "Gadgets", "repository": GADGETS})
        assert made.status_code == 200, made.text
        assert listed() == [(pull, WORK), (second, WORK)]
        assert (await client.delete(url, params={"pull": second})).status_code == 200
        assert listed() == [(pull, WORK)]
    await settle_tasks()


def test_the_start_route_takes_only_the_services_key_and_sends_an_attempt_once(tmp_path):
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path)
    store = WorkStore(config.history.db_path)
    store.reserve(START, WORK, "start")
    body = {
        "attempt": START,
        "account": "claude_code:alt",
        "cwd": str(tmp_path),
        "text": "brief",
        "role": "work",
    }
    assert client.post("/internal/controller/start_chat", json=body).status_code == 403
    wrong = {KEY_HEADER: "nope"}
    assert (
        client.post("/internal/controller/start_chat", json=body, headers=wrong).status_code == 403
    )
    headers = {KEY_HEADER: key}
    client.app.state.controller_store = store
    levels = _commit_levels(store)
    first = client.post("/internal/controller/start_chat", json=body, headers=headers).json()
    assert levels == [2]  # #6614: on the disk before the runtime gets the start
    again = client.post("/internal/controller/start_chat", json=body, headers=headers).json()
    assert first == {"sent": True, "started": True, "why": ""}
    assert again["sent"] is False and again["started"] is None
    assert len(calls) == 1
    assert calls[0][2]["session_token"] == START and calls[0][2]["role"] == "work"
    assert store.attempt(START)[1].phase == "sent"
    store.close()


@pytest.mark.parametrize("kind", ["reviewer", "design"])
def test_the_start_route_gives_both_kinds_of_reviewer_the_reviewer_role(tmp_path, kind):
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path)
    store = WorkStore(config.history.db_path)
    store.reserve(START, WORK, "start")
    body = {
        "attempt": START,
        "account": "claude_code:alt",
        "cwd": str(tmp_path),
        "text": "brief",
        "role": kind,
        "token": "one-time",
    }
    client.app.state.controller_store = store
    client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert [call[2]["role"] for call in calls] == ["reviewer"]
    store.close()


def test_a_late_start_of_a_replaced_checkout_starts_nothing(tmp_path):
    """#6764: the services stopped while the web held a start; the next try reviews a newer
    commit in another folder. The old start must not begin, or its verdict would count for it."""
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path)
    store = client.app.state.controller_store = WorkStore(config.history.db_path)
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    store.reserve(FIRST, WORK, "wc_review", {"token": "one-time", "head": HEAD})

    def start(cwd):
        body = {"attempt": FIRST, "account": "claude_code:alt", "cwd": str(cwd), "text": "b"}
        body |= {"role": "reviewer", "token": "one-time"}
        headers = {KEY_HEADER: key}
        return client.post("/internal/controller/start_chat", json=body, headers=headers).json()

    for named in ("", str(new)):
        store.note_unsent(FIRST, {"head": HEAD2, "cwd": named})
        assert start(old)["sent"] is False and calls == []
        assert store.attempt(FIRST)[1].phase == "new"
    before = time.time()
    assert start(new)["sent"] is True and len(calls) == 1
    # The time a lost start is counted from (#6917).
    assert before <= store.attempt(FIRST)[1].result["sent_at"] <= time.time()
    store.close()


def test_the_start_route_follows_the_pick_and_no_start_it_replaced(tmp_path):
    """#6838: the web held a start on one account while a person's pick named another."""
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path)
    store = client.app.state.controller_store = WorkStore(config.history.db_path)
    client.app.state.db = Db(config.history.db_path, 30)
    store.reserve(START, WORK, "wc_start", {"account": C_ALT})
    choice = {"account_key": C_ALT, "model": "opus", "effort": "high"}
    store.note_new_work("p1", REPO, {"early": "none", "choice": choice})
    assert store.link_new_work("p1", ISSUE) == ""
    body = {"attempt": START, "account": C_ALT, "cwd": str(tmp_path), "text": "b", "role": "work"}

    def start():
        headers = {KEY_HEADER: key}
        return client.post("/internal/controller/start_chat", json=body, headers=headers).json()

    assert start()["sent"] is False and calls == []
    store.note_unsent(START, {"account": C_ALT})
    assert start()["sent"] is True
    assert (calls[0][2]["model"], calls[0][2]["effort"]) == ("opus", "high")
    store.close()


def test_the_start_route_refuses_a_missing_account_before_sending(tmp_path):
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path)
    store = WorkStore(config.history.db_path)
    store.reserve(START, WORK, "start")
    body = {"attempt": START, "account": "claude_code:gone", "cwd": str(tmp_path), "role": "work"}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["refused"] is True and calls == []
    assert store.attempt(START)[1].phase == "new"
    store.close()


def test_the_start_route_keeps_the_attempt_while_the_runtime_restarts(tmp_path):
    from agentdeck.inject import RUNTIME_UNREACHABLE
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path, refusal=RUNTIME_UNREACHABLE)
    store = WorkStore(config.history.db_path)
    store.reserve(START, WORK, "start")
    body = {"attempt": START, "account": "claude_code:alt", "cwd": str(tmp_path), "role": "work"}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["refused"] is True and calls == []
    assert answer.json()["why"] == RUNTIME_UNREACHABLE
    assert store.attempt(START)[1].phase == "new"
    store.close()


def test_6887_a_review_the_full_account_refused_is_sent_again(tmp_path):
    from agentdeck.models import InjectResult
    from agentdeck.work_controller.runner import KEY_HEADER

    answers = [InjectResult(False, "at_capacity"), InjectResult(True, session_id="s")]
    client, key, calls, config = _web_app(tmp_path, answers=answers)
    store = WorkStore(config.history.db_path)
    store.reserve(FIRST, WORK, "wc_review", {"token": "one-time"})
    body = {"attempt": FIRST, "account": "claude_code:alt", "cwd": str(tmp_path), "text": "b"}
    body |= {"role": "reviewer", "token": "one-time"}

    def start():
        url = "/internal/controller/start_chat"
        return client.post(url, json=body, headers={KEY_HEADER: key}).json()

    refused = start()
    assert refused["refused"] is True and "at_capacity" in refused["why"]
    assert store.attempt(FIRST)[1].phase == "new"
    assert start()["started"] is True and len(calls) == 2
    store.close()


def test_a_start_the_full_account_refused_is_sent_again_and_others_are_not(tmp_path, monkeypatch):
    """#6022: the runtime refuses after the start is queued. Only "account full" on a start no
    chat holds goes back to ``new``; an unclear answer is never sent again. Only the one that
    started refreshes its project's shared checkouts (#6396)."""
    from agentdeck.models import InjectResult
    from agentdeck.web import routes_controller
    from agentdeck.work_controller.runner import KEY_HEADER

    refreshed = []
    monkeypatch.setattr(
        routes_controller, "refresh_for_start", lambda config, repo: refreshed.append(repo)
    )

    full = InjectResult(False, "at_capacity")
    answers = [
        full,
        InjectResult(True, session_id="s"),
        InjectResult(False, "cwd_required"),
        None,
        InjectResult(False, "no answer", write_uncertain=True),
        full,
    ]
    client, key, calls, config = _web_app(tmp_path, answers=answers)
    store = WorkStore(config.history.db_path)

    def start(attempt):
        body = {"attempt": attempt, "account": "claude_code:alt", "cwd": str(tmp_path)}
        body["role"] = "work"
        url = "/internal/controller/start_chat"
        answer = client.post(url, json=body, headers={KEY_HEADER: key}).json()
        return answer["sent"], answer["started"], store.attempt(attempt)[1].phase

    ids = [f"{START}{n}" for n in range(5)]
    for attempt in ids:
        store.reserve(attempt, WORK, "wc_start")
    assert start(ids[0]) == (False, False, "new")
    assert refreshed == []
    assert start(ids[0]) == (True, True, "sent")  # the next pass, under the same id
    assert [c[2]["client_action_id"] for c in calls] == [ids[0]] * 2
    assert start(ids[1]) == (True, False, "sent")  # settled failed by the Controller
    assert start(ids[2]) == (True, None, "sent")
    assert start(ids[3]) == (True, None, "sent")
    bind(store, ids[4], MAIN)
    assert start(ids[4]) == (True, False, "sent")
    assert refreshed == [REPO]
    store.close()


def test_an_uncertain_runtime_answer_is_not_a_refusal(tmp_path):
    from agentdeck.models import InjectResult
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(
        tmp_path, result=InjectResult(False, "no answer", write_uncertain=True)
    )
    store = WorkStore(config.history.db_path)
    store.reserve(START, WORK, "start")
    body = {"attempt": START, "account": "claude_code:alt", "cwd": str(tmp_path), "role": "work"}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["started"] is None and not answer.json().get("refused")
    store.close()


def test_the_status_route_names_each_tokens_chat(tmp_path):
    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, _calls, _config = _web_app(tmp_path, chats={START: MAIN})
    answer = client.post(
        "/internal/controller/status",
        json={"tokens": [START, "wc-x#a1"]},
        headers={KEY_HEADER: key},
    ).json()
    assert answer[START] == {"session_key": MAIN, "chat_id": f"chat-of-{MAIN}"}
    assert answer["wc-x#a1"] == {"session_key": "", "chat_id": ""}


# --- pre-review helper findings (#5836) -----------------------------------------------------


class _BusyThenStart(FakeReviewer):
    """A reviewer that refuses with ``errors`` first, then starts as the fake does."""

    def __init__(self, web, errors) -> None:
        super().__init__(web)
        self.errors = list(errors)

    async def start(self, pull, work, *, note, expected_head, token):
        if self.errors:
            self.started.append(("refused", expected_head, token))
            raise self.errors.pop(0)
        await super().start(pull, work, note=note, expected_head=expected_head, token=token)


async def test_an_unstarted_review_whose_head_moved_reviews_the_new_head(deck):
    from agentdeck.review_refs import ReviewBusy

    controller, github, web, _ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    controller.reviewer = _BusyThenStart(web, [ReviewBusy("cap")] * 9)
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    assert not controller.view(WORK)["early_merge"]
    first = FIRST
    assert controller.store.attempt(first)[1].phase == "new"
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    controller.reviewer.errors = []
    await controller.scan()
    # The unsent row takes the new head and is sent under its own token (#5842).
    assert controller.store.attempt(first)[1].result["head"] == HEAD2
    assert controller.reviewer.started[-1] == (PULL, HEAD2, first)


async def test_reviews_refused_while_the_runtime_restarts_are_sent_later(deck):
    from agentdeck.inject import RUNTIME_UNREACHABLE
    from agentdeck.review_refs import ReviewError

    controller, _github, web, _ = deck
    controller.reviewer = _BusyThenStart(web, [ReviewError(RUNTIME_UNREACHABLE)] * 9)
    controller.reviewer.design_error = ReviewError(RUNTIME_UNREACHABLE)
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    first = controller.store.attempt(FIRST)[1]
    assert (first.outcome, first.phase) == (None, "new")
    controller.reviewer.errors = []
    controller.now[0] += 60
    await controller.scan()
    assert controller.reviewer.started[-1] == (PULL, HEAD, FIRST)
    # A design review waits the same way.
    await ask_design(deck)
    await controller.scan()
    assert not [row for row in outbox(controller) if ":design-refused:" in row[0]]


@pytest.mark.parametrize("kind", ["agent", "agent, web down", "review", "design"])
async def test_a_start_refused_for_now_is_tried_again_soon_and_once(deck, kind):
    """#6368: a refused review start waited 7 minutes for the next scan."""
    from agentdeck.inject import RUNTIME_UNREACHABLE
    from agentdeck.review_refs import ReviewError
    from agentdeck.work_controller import controller as module

    controller, _github, web, _ = deck
    refused = ReviewError(RUNTIME_UNREACHABLE)
    reviewer = controller.reviewer = _BusyThenStart(web, [])

    def refuse(on: bool) -> None:
        web.unreachable = on and kind == "agent, web down"
        no = {"sent": False, "refused": True, "started": False, "why": RUNTIME_UNREACHABLE}
        web.answer = no if on and kind == "agent" else None
        reviewer.errors = [refused] * 9 if on and kind == "review" else []
        reviewer.design_error = refused if on and kind == "design" else None

    if kind in ("review", "design"):
        await with_pull(deck)
    began = len(web.starts)
    refuse(True)
    if kind == "review":
        await ready(deck)
    elif kind == "design":
        await ask_design(deck)
    await controller.reconcile(WORK)
    await controller.reconcile(WORK)
    # However many passes met the refusal, one more is coming, and within the minute.
    assert controller.next_look_in() == module.REFUSED_RETRY_S <= 30
    assert controller.look_sooner.is_set()
    controller.wake_due()  # not due yet
    assert not controller._tasks

    async def due() -> None:
        controller.now[0] += module.REFUSED_RETRY_S
        controller.wake_due()  # what the runner's loop calls
        await settle_tasks()

    await due()  # still refused: asked for once more
    assert list(controller._again) == [WORK] and len(web.starts) == began
    refuse(False)
    await due()
    assert len(web.starts) == began + 1
    # The code review's own wait for the revised design is what is left to look at (#6887).
    left = controller.next_look_in()
    assert left == (p.DESIGN_WAIT_S - 60 if kind == "design" else None)
    await controller.reconcile(WORK)
    assert len(web.starts) == began + 1


async def refused_start(deck, why="over budget"):
    """The Work's start, refused by the runtime after the send."""
    controller, _github, web, _ = deck
    web.answer = {"sent": True, "started": False, "why": why}
    await controller.scan()
    await settle_tasks()
    web.answer = None
    assert blockers(controller)[p.START_FAILED]["party"] == "owner"


async def test_6887_a_refused_start_is_tried_again_once_by_the_owner(deck):
    controller, _github, web, _ = deck
    await refused_start(deck)
    assert len(web.starts) == 1
    # Two presses at once: one takes the row.
    answers = await asyncio.gather(
        *(controller.start_again(WORK) for _ in range(2)), return_exceptions=True
    )
    assert sorted(type(x).__name__ for x in answers) == ["Refused", "dict"]
    await settle_tasks()
    await controller.scan()
    assert [s[0] for s in web.starts] == [START] * 2  # the same ticket
    assert controller.store.lifecycle(WORK)[0].event == "started"
    with pytest.raises(Refused, match="not a refused one"):
        await controller.start_again(WORK)


async def test_6887_a_start_nobody_knows_about_is_neither_tried_again_nor_joined(deck):
    controller, _github, web, _ = deck
    bind(controller.store, "hand", "codex:codex:hand")
    web.bind = False
    await controller.scan()  # sent, and no chat appeared
    with pytest.raises(Refused, match="not a refused one"):
        await controller.start_again(WORK)
    with pytest.raises(Refused, match="cannot join it: its start was not refused"):
        await controller.create_pull("codex:codex:hand", "agent/issue-7", "W", work_id=WORK)
    # Refused, and yet its chat turned up: that chat is the agent.
    controller.store.settle(START, "failed", {"reason": "over budget"})
    bind(controller.store, START, MAIN)
    with pytest.raises(Refused, match="not a refused one"):
        await controller.start_again(WORK)
    await controller.scan()
    assert controller.store.work_of_session(MAIN) == WORK and len(web.starts) == 1


async def test_6887_after_a_ticket_conflict_the_start_stays_on_its_account(choosing):
    controller, _github, web, _reviewer, cache = choosing
    _usage(cache, C_MAIN, 100.0)
    _usage(cache, C_ALT, 10.0)
    await refused_start(choosing[:4], "client_action_conflict")
    _usage(cache, C_MAIN, 0.0)
    _usage(cache, C_ALT, 95.0)
    # Refused before the send too: still the one runtime that knows the ticket.
    web.answer = {"sent": False, "refused": True, "started": False, "why": "no folder"}
    await controller.start_again(WORK)
    await settle_tasks()
    web.answer = None
    await controller.scan()
    assert [s[1] for s in web.starts] == [C_ALT, C_ALT]


@pytest.mark.parametrize("sent", [True, False])
async def test_6887_a_chat_started_by_hand_joins_the_work_whose_start_was_refused(deck, sent):
    controller, github, web, _ = deck
    hand = "codex:codex:hand"
    web.answer = {"sent": sent, "refused": not sent, "started": False, "why": "no folder"}
    await controller.scan()
    bind(controller.store, "hand-token", hand)
    bind(controller.store, "wc-review:x#abc", "claude_code:alt:rev")
    web.chats["hand-token"] = "chat-hand"
    with pytest.raises(Refused, match="name that issue as `work_id`"):
        await controller.create_pull(hand, "agent/issue-7", "Widgets")
    reviewer = "claude_code:alt:rev"
    for key, named in ((hand, f"{REPO}#99"), (hand, "elsewhere/x#7"), (reviewer, ISSUE)):
        with pytest.raises(Refused, match="not part of"):
            await controller.create_pull(key, "agent/issue-7", "Widgets", work_id=named)
    with pytest.raises(Refused, match="not part of"):  # only a hand-over joins
        await controller.review_request(hand, "again", [PULL], work_id=ISSUE)
    assert controller.store.lifecycle(WORK) == () and github.count("create") == 0

    await controller.create_pull(hand, "agent/issue-7", "Widgets", "", "chat-hand", work_id=ISSUE)
    await settle_tasks()
    web.answer = None
    await controller.scan()
    await controller.scan()
    ((intent, chat, text),) = outbox(controller)
    assert intent == p.delivery_intent(WORK, "joined", "brief") and chat == "chat-hand"
    assert ISSUE in text and "pre-review-done" in text
    assert len(web.starts) == sent  # none after the join
    with pytest.raises(Refused, match="not a refused one"):
        await controller.start_again(WORK)
    # The Work has its agent now: a second chat naming it is refused and changes nothing.
    bind(controller.store, "second-token", "codex:codex:second")
    with pytest.raises(Refused, match="cannot join it: its start was not refused"):
        await controller.attach_pull("codex:codex:second", PULL, "chat-second", work_id=ISSUE)
    assert controller.store.work_of_session(hand) == WORK
    assert [e.event for e in controller.store.lifecycle(WORK)] == ["started"]
    # An ordinary main chat from now on: it needs no name, and findings come to it.
    github.checks_by_sha[HEAD] = {"ci": "success"}
    await controller.ready(hand, {PULL: {"head": HEAD}}, "checked", "chat-hand")
    await settle_tasks()
    await verdict(deck, "changes-needed", body="1. x")
    await controller.scan()
    assert {c for _i, c, _t in outbox(controller)} == {"chat-hand"} and len(outbox(controller)) == 2


async def test_6887_each_wait_names_when_it_is_over(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    snap = await controller.snapshot(WORK)
    at = 5000.0
    named = replace(snap.ready, at=at)
    assert p.decide(replace(snap, now=at)).again_at is None  # nothing waits on a time

    def look(now, **facts):
        decision = p.decide(replace(snap, ready=named, now=now, **facts))
        assert decision.again_at is None or decision.again_at > now
        return decision.again_at

    lost = {"checks": {PULL: {}}}
    assert look(at + 1, **lost) == at + p.CHECK_START_S
    assert look(at + p.CHECK_START_S, **lost) is None
    assert look(at + 1, checks={PULL: {"ci": "pending"}}) is None

    def attempt(intent, **result):
        return {intent: p.Attempt(intent, None, result.pop("phase", "sent"), result)}

    update = attempt(p.update_intent(WORK, PULL, HEAD, snap.ready.seq), sent_at=at)
    update_waits = {"attempts": {**snap.attempts, **update}}
    assert look(at + 1, **update_waits) == at + p.UPDATE_GRACE_S
    assert look(at + p.UPDATE_GRACE_S, **update_waits) is None
    design = attempt(p.design_intent(WORK, "d"), asked_at=at, comment="c")
    both = {"attempts": {**snap.attempts, **design, **update}, **lost}
    assert look(at + 1, **both) == at + p.CHECK_START_S  # the earliest
    assert look(at + p.UPDATE_GRACE_S, **both) == at + p.DESIGN_WAIT_S
    held = attempt(FIRST, phase="new", retry_at=at + 30)
    decision = p.decide(replace(snap, ready=named, now=at, attempts=held))
    assert decision.again_at == at + 30
    assert not any(isinstance(a, p.RequestReview) for a in decision.actions)


async def test_6887_an_earlier_look_wakes_the_loop_and_a_newer_decision_replaces_it(deck):
    controller, *_ = deck
    controller._look_again("a", 1100.0)
    assert controller.look_sooner.is_set() and controller.next_look_in() == 100
    controller.look_sooner.clear()
    controller._look_again("b", 1200.0)
    assert not controller.look_sooner.is_set() and controller.next_look_in() == 100
    controller._look_again("b", 1050.0)
    assert controller.look_sooner.is_set() and controller.next_look_in() == 50
    controller._look_again("b", None)
    controller._look_again("a", None)
    assert controller.next_look_in() is None


@pytest.mark.parametrize("heals", [True, False])
@pytest.mark.parametrize("kind", ["review", "design"])
async def test_6887_a_git_fault_is_tried_again_for_ten_minutes_then_told_once(deck, kind, heals):
    from agentdeck.review_refs import ReviewFault
    from agentdeck.work_controller import controller as module

    controller, _github, web, _ = deck
    fault = ReviewFault("could not fetch o/r#1: cannot lock ref")
    reviewer = controller.reviewer = _BusyThenStart(web, [fault] * 99 if kind == "review" else [])
    reviewer.design_error = fault if kind == "design" else None
    await with_pull(deck)
    if kind == "review":
        await ready(deck)
    else:
        await ask_design(deck)
    intent = FIRST if kind == "review" else p.design_intent(WORK, "d1")
    for _ in range(int(module.CHECKOUT_RETRY_S / module.REFUSED_RETRY_S)):
        assert controller.store.attempt(intent)[1].phase == "new"
        assert controller.store.attempt(intent)[1].outcome is None
        controller.now[0] += module.REFUSED_RETRY_S
        if heals:
            reviewer.errors, reviewer.design_error = [], None
        controller.wake_due()
        await settle_tasks()
        if heals:
            break
    row = controller.store.attempt(intent)[1]
    assert (row.outcome, row.phase) == ((None, "sent") if heals else ("failed", "new"))
    await controller.scan()
    await controller.scan()
    assert len(outbox(controller)) == (0 if heals else 1)


async def test_the_loop_tries_a_refused_start_again_without_a_scan(deck, monkeypatch):
    from types import SimpleNamespace

    from agentdeck.inject import ALREADY_STARTING
    from agentdeck.work_controller import controller as module
    from agentdeck.work_controller import runner

    controller, _github, web, _ = deck
    controller.reviewer = None
    monkeypatch.setattr(module, "REFUSED_RETRY_S", 0.02)
    controller._clock = time.time
    web.answer = {"sent": False, "refused": True, "started": False, "why": ALREADY_STARTING}
    scans, scan, start = [], controller.scan, web.start_chat
    stop = asyncio.Event()

    async def scanned(between_works=None):
        scans.append(1)
        await scan(between_works)
        web.answer = None  # the runtime answers again only once the loop is idle

    async def start_chat(*args, **kwargs):
        answer = await start(*args, **kwargs)
        if answer.get("sent"):
            stop.set()
        return answer

    monkeypatch.setattr(controller, "scan", scanned)
    monkeypatch.setattr(web, "start_chat", start_chat)
    config = SimpleNamespace(
        work_controller=WorkControllerConfig(),
        github_webhook=SimpleNamespace(enabled=False, path=None),
    )
    await asyncio.wait_for(runner.run(controller, config, stop), 5)
    await settle_tasks()
    assert len(scans) == 1 and [s[0] for s in web.starts] == [START]


async def test_a_scan_visits_a_work_with_an_unsent_start_first(deck, monkeypatch):
    """A restarted loop has no retry times until its scan reads the rows again (#6368, #6887)."""
    controller, github, web, _ = deck
    web.unreachable = True
    await controller.scan()
    again = Controller(
        controller.store, github, web, controller.repos, clock=lambda: controller._clock() + 10
    )
    assert again.next_look_in() is None
    await again.scan()  # still inside the wait: not tried, and looked at when it ends
    assert again.next_look_in() == 20
    # A start that only waits is no refused one: no other chat takes the Work.
    bind(controller.store, "hand", "codex:codex:hand")
    with pytest.raises(Refused, match="cannot join it: its start was not refused"):
        await again.create_pull("codex:codex:hand", "agent/issue-7", "W", work_id=WORK)
    for n in (1, 2):
        github.issues[f"{REPO}#{n}"] = github.issues[ISSUE]
        github.deps[f"{REPO}#{n}"] = ((f"{REPO}#9", "open"),)
    seen = _visits(controller, monkeypatch)
    await controller.scan()
    assert [w.rsplit("#", 1)[1] for w in seen] == ["7", "1", "2"]


@pytest.mark.parametrize("answer", ["refused for good", "no answer"])
async def test_a_start_refused_for_good_or_unanswered_is_not_tried_again_soon(deck, answer):
    controller, _github, web, _ = deck
    if answer == "no answer":
        web.answer = {"sent": True, "started": None, "why": "no answer"}
    else:
        web.answer = {"sent": False, "refused": True, "started": False, "why": "no account"}
    await controller.scan()
    assert not controller._again


async def test_a_review_that_cannot_start_is_failed_and_told_once(deck):
    from agentdeck.review_refs import ReviewError

    controller, github, web, _ = deck
    controller.reviewer = _BusyThenStart(web, [ReviewError("no review chats")] * 9)
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await controller.scan()
    # #5842: settled failed at once; the agent is told once and asks again itself.
    assert controller.store.attempt(FIRST)[1].outcome == "failed"
    assert len(controller.reviewer.started) == 1
    told = [m for i, _c, m in outbox(controller) if ":blocker:review did not start:" in i]
    assert len(told) == 1 and "no review chats" in told[0]


def test_an_ask_naming_two_pulls_gets_one_review_each():
    assert p.ask_review_intent(WORK, "a", PULL) != p.ask_review_intent(WORK, "a", f"{REPO}#41")


async def test_a_pull_retargeted_after_it_joined_never_merges(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    github.pulls[PULL] = replace(github.pulls[PULL], base="release")
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 0
    assert any(b["cause"] == "target changed" for b in controller.view(WORK)["blockers"])


async def test_a_local_change_during_the_merge_reads_is_decided_again(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    reads = github.checks

    calls = []

    async def checks_and_ask(repository, sha):
        # The agent asks for another review while the merge preflight (the second read of
        # the pass; the first is the snapshot's) reads GitHub.
        calls.append(sha)
        if len(calls) == 2:
            controller.store.store_ask(WORK, "ask1", MAIN, "d", (PULL,), "late")
        return await reads(repository, sha)

    await verdict(deck, "pass")  # its reconcile is the one that would merge
    assert github.count("merge") == 1  # control: an undisturbed pass merges
    # Same again on a fresh Work state: a late ask stops the PUT.
    github.calls.clear()
    github.pulls[PULL] = replace(github.pulls[PULL], state="OPEN", merge_sha="")
    with controller.store._tx() as c:
        c.execute("DELETE FROM work_actions WHERE action_id LIKE 'wc-merge:%'")
        c.execute("DELETE FROM work_lifecycle WHERE event = 'completed'")
    github.checks = checks_and_ask
    await controller.scan()
    assert github.count("merge") == 0


async def test_long_findings_keep_the_attempt_readable(deck):
    controller, github, web, _ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    first = FIRST
    await verdict(deck, "changes-needed", body="x" * 6000)
    attempt = controller.store.attempt(first)[1]
    assert attempt.result["head"] == HEAD and len(attempt.result["findings"]) == 6000


async def test_a_webhook_for_an_unlabelled_issue_makes_no_work(deck):
    controller, github, web, _ = deck
    other = f"{REPO}#8"
    github.issues[other] = IssueFact("open", frozenset())

    def works():
        return [r[0] for r in controller.store._conn.execute("SELECT work_id FROM works")]

    await controller.note_issue(other)
    assert f"github_issue:{other}" not in works()
    github.issues[other] = IssueFact("open", frozenset({"agent"}))
    await controller.note_issue(other)
    assert f"github_issue:{other}" in works()


async def test_a_write_the_gh_authority_refuses_is_refused_not_unknown(monkeypatch):
    from agentdeck import gh_cli
    from agentdeck.work_controller.github import GhGitHub

    async def refuse(*args, **kwargs):
        raise gh_cli.GitHubRefusal("no authority for this repository")

    monkeypatch.setattr(gh_cli, "run_once", refuse)
    outcome = await GhGitHub().merge(PULL, HEAD, "merge")
    assert outcome.state == "refused" and "no authority" in outcome.reason


def test_a_failing_status_is_not_hidden_by_a_check_run_of_the_same_name():
    from agentdeck.work_controller.github import conclusions

    runs = [{"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]}]
    statuses = {"statuses": [{"context": "ci", "state": "failure"}]}
    assert conclusions(runs, statuses) == {"ci": "failure"}
    assert conclusions(runs, {"statuses": [{"context": "ci", "state": "success"}]}) == {
        "ci": "success"
    }
    # A queued rerun has no started_at yet; it is newer (higher id) and so is pending.
    # The same name from two producers: the worse one counts, whichever ran last.
    two = [
        {
            "check_runs": [
                {
                    "id": 5,
                    "name": "ci",
                    "status": "completed",
                    "conclusion": "failure",
                    "app": {"id": 1},
                },
                {
                    "id": 8,
                    "name": "ci",
                    "status": "completed",
                    "conclusion": "success",
                    "app": {"id": 2},
                },
            ]
        }
    ]
    assert conclusions(two, []) == {"ci": "failure"}
    rerun = [
        {"check_runs": [{"id": 9, "name": "ci", "status": "queued", "started_at": None}]},
        {
            "check_runs": [
                {
                    "id": 3,
                    "name": "ci",
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": "2026-12-18T10:00:00Z",
                }
            ]
        },
    ]
    assert conclusions(rerun, []) == {"ci": "pending"}
    # Status contexts past the first page still count.
    pages = [
        {"statuses": [{"context": "a", "state": "success"}]},
        {"statuses": [{"context": "b", "state": "error"}]},
    ]
    assert conclusions([], pages) == {"a": "success", "b": "failure"}


async def test_a_web_refusal_is_a_clean_refusal_and_skips_proxies():
    import httpx

    from agentdeck.work_controller.runner import HttpWeb

    web = HttpWeb(
        "http://127.0.0.1:1",
        "k",
        transport=httpx.MockTransport(lambda request: httpx.Response(403, text="bad key")),
    )
    answer = await web.start_chat("wc-start:x#a1", "a", "/tmp", "t", "work")
    await web.aclose()
    assert answer["refused"] is True and answer["sent"] is False


async def test_an_existing_branch_is_reused_not_reset(tmp_path):
    import subprocess

    from agentdeck.work_controller.controller import prepare_worktree

    def git(*args, cwd):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    origin, root = tmp_path / "origin", tmp_path / "root"
    git("init", "-q", "-b", "main", str(origin), cwd=tmp_path)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
        "-m", "base", cwd=origin)  # fmt: skip
    git("clone", "-q", str(origin), str(root), cwd=tmp_path)
    git("branch", "agent/issue-7", cwd=root)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
        "-m", "unpushed", cwd=root)  # fmt: skip
    git("branch", "-f", "agent/issue-7", "HEAD", cwd=root)
    repo = WorkControllerRepository(repository=REPO, checkout=str(root), base="main")
    path = await prepare_worktree(repo, 7)
    log = subprocess.run(
        ["git", "log", "--format=%s", "-1"], cwd=path, capture_output=True, text=True
    ).stdout
    assert log.strip() == "unpushed"
    # An issue-only repository's Work gets the poller's suffixed folder and branch (#5827),
    # from the workspace's base, not its own (which the workspace's clone does not have).
    notes = WorkControllerRepository(repository="acme/Notes", workspace=REPO, base="trunk")
    WorkControllerConfig(repositories=[repo, notes])
    path = await prepare_worktree(notes, 7)
    branch = subprocess.run(
        ["git", "branch", "--show-current"], cwd=path, capture_output=True, text=True
    ).stdout
    assert (path.name, branch.strip()) == ("issue-7-notes", "agent/issue-7-notes")


# --- pre-review helper findings, second run (#5836) ----------------------------------------


@pytest.mark.parametrize("conclusion", ["neutral", "skipped"])
async def test_a_required_check_that_passes_as_neutral_or_skipped_merges(deck, conclusion):
    controller, github, *_ = deck
    await passed(deck, {"ci": conclusion})
    await controller.scan()
    assert github.count("merge") == 1


async def test_a_check_that_will_not_change_by_itself_points_at_the_agent(deck):
    controller, github, *_ = deck
    await passed(deck, {"ci": "startup_failure"})
    await controller.scan()
    blocker = next(b for b in controller.view(WORK)["blockers"] if b["cause"].startswith("check"))
    assert (blocker["cause"], blocker["party"]) == ("check startup_failure", "agent")


async def test_a_refused_review_is_told_once_and_moved_by_an_ask(deck):
    # #5818 section 4: the agent hears a failed run once and decides; the deck schedules no
    # recovery of its own.
    controller, github, web, reviewer = deck
    start = reviewer.start

    async def refuse(pull, work, **kw):
        # The runner settles a start the web refused as failed, with no result row.
        controller.store.settle(p.attempt_of_token(kw["token"]), "failed", {"reason": "no"})
        raise RuntimeError("refused")

    reviewer.start = refuse
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await controller.scan()
    first = FIRST
    assert controller.store.attempt(first)[1].outcome == "failed"
    view = controller.view(WORK)
    blocker = next(b for b in view["blockers"] if b["subject"] == PULL)
    assert (blocker["cause"], blocker["party"]) == ("review did not start", "agent")
    assert "review-request" in blocker["next_step"]
    assert view["status"] != "in review"
    told = [m for i, _c, m in outbox(controller) if ":blocker:" in i and "did not start" in m]
    assert len(told) == 1
    reviewer.start = start
    await controller.review_request(MAIN, "ask1", [PULL], "the first one could not start")
    await settle_tasks()
    await controller.scan()
    ask = p.ask_review_intent(WORK, "ask1", PULL)
    assert [t for *_x, t in reviewer.started] == [ask]


@pytest.mark.parametrize("big,hold", [(False, True), (True, True), (True, False)])
async def test_a_reopened_issue_continues_the_work_with_a_follow_up_pull(deck, big, hold):
    # #5823 scope: no block on a completed Work; reopening its issue continues it, and only
    # a pull request joined after the completion lets it complete and close again.
    controller, github, web, _ = deck
    if big:
        controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await passed(deck)
    if big:
        await controller.press_merge(WORK, controller.store.ready(WORK).seq)
        controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": False})
    await controller.scan()
    assert controller.view(WORK)["status"] == "completed" and github.count("close") == 1
    # A new process that has not come to it yet says so from the stored completion, pull
    # request included (#6047); a pass of its own is what counts once there is one.
    memo = controller._memo.pop(WORK)
    stored = {"work_id": WORK, "status": "completed", "links": [PULL]}
    assert await controller.views([WORK]) == {WORK: stored}
    controller._memo[WORK] = memo
    assert (await controller.views([WORK]))[WORK] == controller.view(WORK) != stored
    if big:
        store = controller.store
        assert store.reserve("wc-standin:reply", WORK, "wc_standin", {"big": True})
        store.settle("wc-standin:reply", "done", {"ready_floor": store.ready(WORK).seq})
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
    await controller.scan()
    await controller.scan()
    events = [e.event for e in controller.store.lifecycle(WORK)]
    assert events == ["started", "completed", "reopened"]
    memo = controller._memo.pop(WORK)
    assert await controller.views([WORK]) == {WORK: None}
    controller._memo[WORK] = memo
    assert controller.view(WORK)["status"] != "completed" and github.count("close") == 1
    messages = [m for i, _c, m in outbox(controller) if ":reopened:" in i]
    assert len(messages) == 1 and "ask once in the question box to close the issue" in messages[0]
    # #6016: the earlier round's Ready sends no "no pull request" beside it; the page shows it.
    assert not [m for _i, _c, m in told(controller, WORK) if "no pull request" in m]
    assert "no pull request" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    follow = f"{REPO}#41"
    github.pulls[follow] = p.PullFact(follow, "OPEN", False, HEAD2, "main")
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    controller.repos[REPO].standin_hold = hold
    await controller.attach_pull(MAIN, follow)
    await controller.scan()
    # The screens count only the new one (#7063).
    shown = controller.view(WORK)
    assert (shown["links"], shown["earlier"]) == ([PULL, follow], [PULL])
    assert (await controller.ready(MAIN, {follow: {"head": HEAD2}}, "fixed"))["stored"]
    await settle_tasks()
    second = token_of(controller, p.first_review_intent(WORK, follow))
    await controller.review_message(second, ISSUE, f"/reviewed pass {HEAD2}")
    await settle_tasks()
    await controller.scan()
    await controller.scan()
    if big and hold:
        assert github.count("merge") == 1
        assert controller.view(WORK)["blockers"][0]["cause"] == "needs Merge press"
        await controller.press_merge(WORK, store.ready(WORK).seq)
        await controller.scan()
    assert ("merge", follow, HEAD2, "merge") in github.calls
    events = [e.event for e in controller.store.lifecycle(WORK)]
    assert events == ["started", "completed", "reopened", "completed"]
    assert github.count("close") == 2 and github.issues[ISSUE].state == "closed"
    assert len([m for i, _c, m in outbox(controller) if ":reopened:" in i]) == 1


@pytest.mark.parametrize("then", ["merge", "close"])
async def test_removing_a_cancelled_follow_up_keeps_a_reopened_work_open(deck, then):
    # #6493: the removal counted as something new, so the old merges completed the Work again
    # and the deck closed the issue before its agent had asked.
    controller, github, *_ = deck
    store = controller.store

    def events():
        return [e.event for e in store.lifecycle(WORK)]

    def causes():
        return [b["cause"] for b in controller.view(WORK)["blockers"]]

    def still_open():
        assert events() == ["started", "completed", "reopened"]
        assert github.count("close") == 1 and github.issues[ISSUE].state == "open"

    await passed(deck)
    await controller.scan()
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
    await controller.scan()
    await controller.scan()
    follow, last = f"{REPO}#41", f"{REPO}#42"
    github.pulls[follow] = p.PullFact(follow, "OPEN", False, HEAD2, "main")
    await controller.attach_pull(MAIN, follow)
    github.pulls[follow] = replace(github.pulls[follow], state="CLOSED")
    await controller.scan()
    assert "closed unmerged" in causes()
    await controller.remove_pull(MAIN, follow)
    await controller.scan()
    await controller.scan()
    still_open()
    assert "no pull request" in causes()
    # An earlier merge not read this time proves nothing either way: the Work waits.
    snap = await controller.snapshot(WORK)
    unread = p.decide(replace(snap, pulls={}))
    assert not any(isinstance(a, (p.Complete, p.CloseIssue)) for a in unread.actions)
    if then == "close":
        github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    else:
        merged = p.PullFact(last, "OPEN", False, HEAD2, "main")
        github.pulls[last] = merged
        await controller.attach_pull(MAIN, last)
        github.pulls[last] = replace(merged, state="MERGED", merge_sha="m" * 40)
    await controller.scan()
    await controller.scan()
    assert events() == ["started", "completed", "reopened", "completed"]
    assert set(store.lifecycle(WORK)[-1].detail["merges"]) == (
        {PULL, last} if then == "merge" else set()
    )
    assert github.count("close") == (2 if then == "merge" else 1)
    assert github.issues[ISSUE].state == "closed"
    if then == "merge":
        # Reopened again, and one of its two old merges removed: nothing new either.
        github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
        await controller.scan()
        await controller.scan()
        await controller.remove_pull(MAIN, PULL)
        await controller.scan()
        await controller.scan()
        assert events()[-2:] == ["completed", "reopened"] and github.count("close") == 2
        assert "no pull request" in causes()


async def test_a_work_with_no_pull_completes_when_its_issue_closes(deck):
    # Owner, 2026-12-19: no live check and no close of its own; reopening continues it.
    controller, github, *_ = deck
    await started(deck)
    snap = await controller.snapshot(WORK)
    for state in ("open", None):
        decision = p.decide(replace(snap, issue_state=state))
        assert any(b.next_step == p.NO_PULL_STEP for b in decision.blockers)
        assert not any(isinstance(a, (p.Complete, p.Deliver)) for a in decision.actions)
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.scan()
    await controller.scan()
    assert controller.view(WORK)["status"] == "completed" and github.count("close") == 0
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
    await controller.scan()
    events = [e.event for e in controller.store.lifecycle(WORK)]
    assert events == ["started", "completed", "reopened"] and github.count("close") == 0
    # Closed again with no new pull request: it completes again, and still closes nothing.
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.scan()
    await controller.scan()
    events = [e.event for e in controller.store.lifecycle(WORK)]
    assert events == ["started", "completed", "reopened", "completed"]
    assert github.count("close") == 0


async def test_a_closed_issue_completes_a_work_whose_pull_closed_unmerged(deck):
    # #6109: the page said "close the issue" on an issue that was closed already.
    controller, github, *_ = deck
    await with_pull(deck)
    github.pulls[PULL] = replace(github.pulls[PULL], state="CLOSED")
    await controller.scan()
    assert "closed unmerged" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    snap = await controller.snapshot(WORK)
    shut = replace(snap, issue_state="closed")
    other = p.Link(f"{REPO}#41", "main")

    def with_other(fact):
        pulls = {**snap.pulls, **({other.pull: fact} if fact else {})}
        return p.decide(replace(shut, links=(*snap.links, other), pulls=pulls))

    # Another one still open, or not read: the Work goes on. One that merged still counts.
    opened = p.PullFact(other.pull, "OPEN", False, HEAD2, "main")
    merged = replace(opened, state="MERGED", merge_sha="m" * 40)
    for fact in (opened, None):
        assert not any(isinstance(a, p.Complete) for a in with_other(fact).actions)
    [done] = [a for a in with_other(merged).actions if isinstance(a, p.Complete)]
    assert done.merges == {other.pull: merged.merge_sha}
    checked = snap.repo.model_copy(update={"live_check": True})
    shut = replace(shut, repo=checked)
    assert with_other(merged).status == "checking live"

    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.scan()
    await controller.scan()
    assert controller.view(WORK)["status"] == "completed" and github.count("close") == 0
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
    await controller.scan()
    await controller.scan()
    assert "no pull request" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    # The same pull request opened again is the Work's pull request again.
    github.pulls[PULL] = replace(github.pulls[PULL], state="OPEN")
    await controller.scan()
    assert "needs Ready" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    # Merged after that, it completes the Work, which closes its issue.
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    for _ in range(4):
        await controller.scan()
    assert github.pulls[PULL].state == "MERGED" and github.count("merge") == 1
    events = [e.event for e in controller.store.lifecycle(WORK)]
    assert events == ["started", "completed", "reopened", "completed"]
    assert PULL in controller.store.lifecycle(WORK)[-1].detail["merges"]
    assert github.count("close") == 1 and github.issues[ISSUE].state == "closed"


async def test_a_lost_create_answer_looks_only_at_pulls_into_the_base(deck):
    controller, github, *_ = deck
    await started(deck)
    github.create_answer = WriteOutcome("unknown", {"reason": "timeout"})
    with pytest.raises(Refused):
        await controller.create_pull(MAIN, "agent/issue-7", "Widgets")
    github.branch_pulls = [PULL]
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "main")
    await controller.create_pull(MAIN, "agent/issue-7", "Widgets")
    assert ("branch", REPO, "agent/issue-7", "main") in github.calls


def test_the_send_flip_checks_the_facts_inside_its_transaction(deck):
    controller = deck[0]
    controller.store.reserve("wc-x#a1", WORK, "wc_merge", {})
    assert controller.store.mark_sent("wc-x#a1", check=lambda: False) is False
    assert controller.store.attempt("wc-x#a1")[1].phase == "new"
    assert controller.store.mark_sent("wc-x#a1", check=lambda: True) is True


async def test_controller_attempts_are_not_work_presses(deck, tmp_path):
    controller = deck[0]
    await started(deck)
    assert controller.store.attempt(START) is not None
    assert Db(tmp_path / "deck.db", 30).load_work_actions(WORK) == ()


def test_review_paths_tell_controller_attempts_apart():
    first = FIRST
    ask = p.ask_review_intent(WORK, "a", PULL)
    assert token_tag(first, 6) != token_tag(ask, 6)
    assert len(token_tag(first, 12)) == 12
    assert token_tag("abcdef0123456789", 6) == "abcdef"


# --- review findings, #5836 at 05797b2 --------------------------------------------------------


async def test_an_attach_waits_for_a_create_on_its_way(deck):
    controller, github, *_ = deck
    await started(deck)
    github.create_gate = asyncio.Event()
    first = asyncio.ensure_future(controller.create_pull(MAIN, "agent/issue-7", "Widgets"))
    await asyncio.sleep(0)
    github.pulls[f"{REPO}#41"] = p.PullFact(f"{REPO}#41", "OPEN", False, HEAD2, "main")
    with pytest.raises(Refused, match="has no answer yet"):
        await controller.attach_pull(MAIN, f"{REPO}#41")
    github.create_gate.set()
    assert (await first)["pull"] == PULL
    assert github.count("create") == 1
    await settle_tasks()


async def test_a_newer_ask_replaces_the_open_review(deck):
    # #5838: a review with no verdict is not watched; the agent asks again and the newer
    # ask is the review the merge waits on.
    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await controller.review_request(MAIN, "ask1", [PULL], "no verdict after 30 min")
    await settle_tasks()
    await controller.scan()
    ask = p.ask_review_intent(WORK, "ask1", PULL)
    assert [t for _pull, _head, t in reviewer.started] == [
        FIRST,
        ask,
    ]
    await verdict(deck, "pass", token=ask)
    await controller.scan()
    assert github.count("merge") == 1


@pytest.mark.parametrize("reported", [False, True])
async def test_a_merge_outside_the_deck_completes_the_work_with_a_warning(deck, reported):
    controller, github, *_ = deck
    await with_pull(deck)
    github.checks_by_sha[HEAD] = {"ci": "pending"}  # the deck itself does not merge
    if reported:
        await ready(deck)
        await controller.scan()
        await verdict(deck, "pass")
    github.pulls[PULL] = replace(github.pulls[PULL], state="MERGED", merge_sha="m" * 40)
    await controller.scan()
    await controller.scan()
    # The owner's call (#5838 item 5): it completes, and the agent's chat hears why.
    assert "completed" in [e.event for e in controller.store.lifecycle(WORK)]
    texts = [m for i, _c, m in outbox(controller) if ":merged-outside:" in i]
    assert len(texts) == 1 and "outside the deck" in texts[0]
    assert github.count("merge") == 0


async def test_an_outside_merge_warning_survives_completion(deck):
    # #5838 review: the Work completes while its chat cannot be named; the warning still
    # reaches the chat on a later pass.
    controller, github, web, _ = deck
    await with_pull(deck)
    github.checks_by_sha[HEAD] = {"ci": "pending"}
    status = web.status

    async def unnamed(tokens):
        return {}

    web.status = unnamed
    github.pulls[PULL] = replace(github.pulls[PULL], state="MERGED", merge_sha="m" * 40)
    await controller.scan()
    assert "completed" in [e.event for e in controller.store.lifecycle(WORK)]
    assert not [i for i, _c, _m in outbox(controller) if ":merged-outside:" in i]
    web.status = status
    await controller.scan()
    await controller.scan()
    assert len([i for i, _c, _m in outbox(controller) if ":merged-outside:" in i]) == 1


EPIC = f"{REPO}#5"
EPIC_WORK = p.work_id_of(EPIC)
EPIC_CHAT = "claude_code:alt:main-5"


def epic_texts(controller) -> list[tuple[str, str]]:
    return [(c, m) for i, c, m in outbox(controller) if ":epic-done:" in i]


async def epic_running(deck):
    """The epic #5 has its own running Work, and #7 is its sub-issue."""
    controller, github, *_ = deck
    github.issues[EPIC] = IssueFact("open", frozenset({"agent"}))
    github.epics[ISSUE] = EPIC
    await controller.scan()
    assert [e.event for e in controller.store.lifecycle(EPIC_WORK)] == ["started"]


async def test_e1_a_finished_part_tells_its_epics_chat_once(deck):
    # #5910 E1: the part's merge completes it; the epic's chat hears once, never again.
    controller, github, *_ = deck
    await epic_running(deck)
    await with_pull(deck)
    github.pulls[PULL] = replace(github.pulls[PULL], state="MERGED", merge_sha="m" * 40)
    await controller.note_issue(ISSUE)
    assert controller.store.lifecycle(WORK)[-1].event == "completed"
    assert github.count("parent") == 1
    [(chat, text)] = epic_texts(controller)
    assert chat == EPIC_CHAT
    assert ISSUE in text and EPIC in text and f"merged {PULL}" in text
    assert "the open parts as page `epics` says" in text  # #7058
    again = Controller(controller.store, github, deck[2], controller.repos, clock=lambda: 2000.0)
    await again.note_issue(ISSUE)  # a restart, then a replayed webhook
    await controller.note_issue(ISSUE)
    assert len(epic_texts(controller)) == 1 and github.count("parent") == 1


async def test_e2_e5_e6_a_loose_or_unread_part_tells_no_one_and_an_issue_close_does(deck):
    # #5910 E2/E6: no parent (or an unread one, which reads as none) sends nothing; E5: a
    # part with no pull request that completes on its issue's close tells its epic so.
    controller, github, *_ = deck
    await epic_running(deck)
    github.epics.pop(ISSUE)
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.note_issue(ISSUE)
    assert controller.store.lifecycle(WORK)[-1].event == "completed"
    assert epic_texts(controller) == []
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
    await controller.note_issue(ISSUE)
    github.epics[ISSUE] = EPIC
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.note_issue(ISSUE)
    [(chat, text)] = epic_texts(controller)
    assert chat == EPIC_CHAT and "closed with no pull request" in text


async def test_e3_e4_a_part_waits_for_its_epics_chat_and_skips_a_finished_epic(deck):
    # #5910 E3: the epic's chat cannot be named yet, so it is told once it can be. E4: a
    # completed epic, or one reopened after the part finished, is never told.
    controller, github, web, _ = deck
    await epic_running(deck)
    status = web.status

    async def unnamed(tokens):
        return {}

    web.status = unnamed
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.note_issue(ISSUE)
    assert controller.store.lifecycle(WORK)[-1].event == "completed"
    assert epic_texts(controller) == []
    web.status = status
    await controller.note_issue(ISSUE)
    assert len(epic_texts(controller)) == 1
    # Reopened and completed again while the epic is finished: nothing more.
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="open")
    github.issues[EPIC] = replace(github.issues[EPIC], state="closed")
    await controller.scan()
    assert controller.store.lifecycle(EPIC_WORK)[-1].event == "completed"
    github.issues[ISSUE] = replace(github.issues[ISSUE], state="closed")
    await controller.note_issue(ISSUE)
    assert controller.store.lifecycle(WORK)[-1].event == "completed"
    # The epic reopened after that completion: still nothing for the older one.
    github.issues[EPIC] = replace(github.issues[EPIC], state="open")
    await controller.note_issue(EPIC)
    assert controller.store.lifecycle(EPIC_WORK)[-1].event == "reopened"
    await controller.note_issue(ISSUE)
    assert len(epic_texts(controller)) == 1


def test_b9_a_codex_work_starts_and_codex_reviews_only_without_claude(tmp_path):
    # #5823 B9: a Work agent may run on Codex; reviews run on Claude where the deck has it.
    from types import SimpleNamespace

    from agentdeck.work_controller.runner import KEY_HEADER

    client, key, calls, config = _web_app(tmp_path)
    codex = SimpleNamespace(key="codex:main", provider_id="codex")
    claude = SimpleNamespace(key="claude_code:main", provider_id="claude_code")
    client.app.state.accounts = [codex, claude]
    client.app.state.db = SimpleNamespace(
        load_account_new_chat_defaults=lambda account: {"model": "gpt-5.6-sol", "effort": "high"}
    )
    store = WorkStore(config.history.db_path)
    store.reserve(START, WORK, "start")
    body = {"attempt": START, "account": "codex:main", "cwd": str(tmp_path), "role": "work"}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["started"] is True
    # It starts on the account's saved New chat model and effort, as a Work start does.
    assert [(c[0], c[2]["model"], c[2]["effort"]) for c in calls] == [
        ("codex:main", "gpt-5.6-sol", "high")
    ]
    review, token = FIRST, f"{FIRST}.{'0' * 32}"
    store.reserve(review, WORK, "review", {"token": token})
    body = {**body, "attempt": review, "role": "reviewer", "token": token}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["refused"] is True and len(calls) == 1
    assert "claude_code" in answer.json()["why"]
    assert store.attempt(review)[1].phase == "new"
    # A design reviewer on Astra (#5943) starts on Codex with the model and effort it names;
    # one naming no model is a Claude reviewer and is refused there.
    design, token = p.design_intent(WORK, "d1"), f"{p.design_intent(WORK, 'd1')}.{'1' * 32}"
    store.reserve(design, WORK, "wc_design", {"token": token})
    body = {**body, "attempt": design, "role": "design", "token": token}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["refused"] is True and len(calls) == 1
    astra = {**body, "model": "gpt-6.3-astra", "effort": "low"}
    answer = client.post("/internal/controller/start_chat", json=astra, headers={KEY_HEADER: key})
    assert answer.json()["started"] is True
    assert (calls[-1][0], calls[-1][2]["model"], calls[-1][2]["effort"]) == (
        "codex:main",
        "gpt-6.3-astra",
        "low",
    )
    assert calls[-1][2]["session_token"] == token and calls[-1][2]["role"] == "reviewer"
    # A deck with no Claude account (#6064): the refused code review starts on Codex.
    client.app.state.accounts = [codex]
    token = f"{review}.{'0' * 32}"
    body = {**body, "attempt": review, "role": "reviewer", "token": token}
    answer = client.post("/internal/controller/start_chat", json=body, headers={KEY_HEADER: key})
    assert answer.json()["started"] is True
    assert calls[-1][0] == "codex:main" and calls[-1][2]["session_token"] == token
    store.close()


def test_b9_the_reviewer_never_runs_on_a_codex_projects_account():
    from types import SimpleNamespace

    from agentdeck.work_controller.runner import review_account, review_kind

    repos = {
        "a/codex": WorkControllerRepository(repository="a/codex", account="codex:main"),
        "b/claude": WorkControllerRepository(repository="b/claude", account="claude_code:b"),
    }
    config = SimpleNamespace(review=SimpleNamespace(account=""), accounts=[])
    assert review_account(config, repos) == "claude_code:b"
    # Only Codex projects: the deck's own first Claude account reviews.
    del repos["b/claude"]
    config.accounts = [
        SimpleNamespace(provider="codex", label="main"),
        SimpleNamespace(provider="claude_code", label="alt"),
    ]
    assert (review_account(config, repos), review_kind(config)) == ("claude_code:alt", "claude")
    # A deck with no Claude account (#6064): Codex reviews, and its brief is Codex's.
    del config.accounts[1]
    assert (review_account(config, repos), review_kind(config)) == ("codex:main", "codex")


async def test_a_message_goes_to_the_main_chat_the_web_knows_now(deck):
    controller, github, web, _ = deck
    github.merge_answers = [WriteOutcome("refused", {"reason": "not mergeable", "status": 405})]
    await started(deck)
    web.chats[START] = "chat-continued"  # the main chat was continued after the start
    await passed(deck)
    await controller.scan()
    rows = [r for r in outbox(controller) if ":merge refused:" in r[0]]
    assert [r[1] for r in rows] == ["chat-continued"]


async def test_an_ask_before_ready_is_refused_with_the_way_on(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    with pytest.raises(Refused, match="send Ready first"):
        await controller.review_request(MAIN, "ask1", [PULL], "early")
    assert reviewer.started == []
    await ready(deck)
    await controller.scan()
    first = FIRST
    assert [t for _pull, _head, t in reviewer.started] == [first]


async def test_no_message_is_queued_while_the_web_cannot_name_the_main_chat(deck):
    controller, github, web, _ = deck
    github.merge_answers = [WriteOutcome("refused", {"reason": "not mergeable", "status": 405})]
    await started(deck)
    web.chats[START] = ""  # the web cannot say which chat is the main chat now
    await passed(deck)
    await controller.scan()
    assert [r for r in outbox(controller) if ":merge refused:" in r[0]] == []
    web.chats[START] = "chat-now"
    await controller.scan()
    rows = [r for r in outbox(controller) if ":merge refused:" in r[0]]
    assert [r[1] for r in rows] == ["chat-now"]


async def test_an_attach_never_settles_a_create_its_replay_does(deck):
    controller, github, *_ = deck
    await started(deck)
    await lost_create(deck)
    attempt = CREATE
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "main")
    with pytest.raises(Refused, match="has no answer yet"):
        await controller.attach_pull(MAIN, PULL)
    assert controller.store.attempt(attempt)[1].outcome is None
    github.branch_pulls = [PULL]
    again = await controller.create_pull(MAIN, "", "Widgets")
    assert again["pull"] == PULL and github.count("create") == 1
    await settle_tasks()


async def test_a_created_pull_is_linked_and_settled_in_one_step(deck):
    # link_created: a link the Work refuses still settles the create with its number, so it
    # never posts again; a create settled meanwhile links nothing.
    controller, github, *_ = deck
    await started(deck)
    store = controller.store
    assert store.reserve("wc-pr:w:x#a1", WORK, "wc_create_pull", {})
    store.add_pull(WORK, f"{REPO}#41", "main", MAIN, check=lambda: "")
    store.add_pull(f"github_issue:{REPO}#8", PULL, "main", "other-chat", check=lambda: "")
    why = store.link_created(WORK, PULL, "main", MAIN, "wc-pr:w:x#a1")
    assert "another Work" in why and store.attempt("wc-pr:w:x#a1")[1].result["pull"] == PULL
    assert store.attempt("wc-pr:w:x#a1")[1].outcome == "done"
    assert store.link_created(WORK, PULL, "main", MAIN, "wc-pr:w:x#a1") == ""
    assert store.link_created(WORK, f"{REPO}#42", "main", MAIN, "wc-pr:w:x#a1")
    # A second pull request of the same repository joins (#5823 scope: several are normal).
    assert store.reserve("wc-pr:w:x#a2", WORK, "wc_create_pull", {})
    assert store.link_created(WORK, f"{REPO}#43", "main", MAIN, "wc-pr:w:x#a2") == ""


async def test_a_review_message_must_come_from_the_bound_chat(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    first = FIRST
    token = token_of(controller, first)
    with controller.store._tx() as c:
        c.execute("DELETE FROM session_tokens WHERE token = ?", (token,))
    with pytest.raises(Refused, match="no reviewer chat"):
        await controller.review_message(token, ISSUE, f"/reviewed pass {HEAD}")
    assert controller.store.attempt(first)[1].outcome is None


async def test_a_verdict_with_the_old_digest_still_counts(deck):
    """#6764: a review that began before the deploy ends its verdict line with a digest."""
    controller, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    token = token_of(controller, FIRST)
    line = f"/reviewed pass {HEAD} {'d' * 64} {PULL}"
    await controller.review_message(token, ISSUE, line)
    assert controller.store.attempt(FIRST)[1].result["verdict"] == "pass"


async def test_only_a_start_that_was_not_sent_is_unsent(deck):
    from agentdeck.work_controller.store import new_token

    store = deck[0].store
    token = new_token(FIRST)
    assert store.unsent(token) is False  # no record is no permission
    store.reserve(FIRST, WORK, "wc_review", {"token": token})
    assert store.unsent(token) is True
    store.mark_sent(FIRST)
    assert store.unsent(token) is False
    store.settle(FIRST, "failed")
    assert store.unsent(token) is False


# --- a review whose start was lost on the way to the agents (#6917) ---


async def core_of(controller) -> Door:
    """The agent core's own tables beside the Controller's, as on the live deck."""
    door = Door(controller.store.path)
    return door


async def core_start(door, attempt, state="waiting", text="review"):
    names = {"account": "claude_code:alt", "worker_key": "w", "sender": "deck", "why": "start"}
    fate = await asyncio.to_thread(door.start, attempt, text=text, **names)
    with sqlite3.connect(door.database) as c:
        c.execute("UPDATE core_sends SET state = ? WHERE id = ?", (state, attempt))
    return fate


async def lost_review(deck, sent_at=1000.0):
    """The web answered "started" and closed: the row is ``sent`` and no chat ever came."""
    controller, _github, web, _ = deck
    await with_pull(deck)
    web.bind, web.sent_at = False, sent_at
    await ready(deck)
    assert controller.store.attempt(FIRST)[1].phase == "sent"


def review_starts(deck, attempt=FIRST):
    return [s for s in deck[2].starts if s[0] == attempt]


@pytest.mark.parametrize("sent_at", [1000.0, None], ids=["timed", "a row from before the deploy"])
async def test_6917_a_lost_review_start_is_sent_again_once_after_five_minutes(deck, sent_at):
    controller, _github, web, _ = deck
    await lost_review(deck, sent_at)
    await core_of(controller)
    if sent_at is None:
        # Its age is then its reservation's: a start sent during the deploy itself is not taken.
        await controller.reconcile(WORK)
        assert len(review_starts(deck)) == 1
        with controller.store._tx() as c:
            c.execute("UPDATE work_actions SET reserved_at = '2026-12-30T07:45:32+00:00'")
    else:
        controller.now[0] = sent_at + p.LOST_START_S - 1
        decision = await controller.reconcile(WORK)
        assert len(review_starts(deck)) == 1
        assert decision.again_at == sent_at + p.LOST_START_S  # it wakes by itself
        controller.now[0] += 1
    web.bind = True
    await controller.reconcile(WORK)
    assert len(review_starts(deck)) == 2
    controller.now[0] += 10 * p.LOST_START_S  # a reviewer that works long is left alone
    await controller.reconcile(WORK)
    assert len(review_starts(deck)) == 2
    await verdict(deck, "pass")
    assert controller.store.attempt(FIRST)[1].result["verdict"] == "pass"


async def test_6917_a_review_start_lost_twice_is_told_to_the_agent_once(deck):
    controller, _github, web, _ = deck
    await lost_review(deck)
    await core_of(controller)
    for _ in range(4):
        controller.now[0] += p.LOST_START_S
        web.sent_at = controller.now[0]
        await controller.reconcile(WORK)
    assert len(review_starts(deck)) == 2
    assert controller.store.attempt(FIRST)[1].outcome == "failed"
    told = [m for i, _c, m in outbox(controller) if ":blocker:review did not start:" in i]
    assert len(told) == 1 and "lost twice" in told[0]


@pytest.mark.parametrize(
    ("state", "again"),
    [
        ("waiting", False),
        ("handing over", False),
        ("taken", False),
        ("read", False),
        ("not known", False),
        ("not sent", True),
    ],
)
async def test_6917_the_cores_record_decides_whether_a_start_was_lost(deck, state, again):
    controller, *_ = deck
    await lost_review(deck)
    await core_start(await core_of(controller), FIRST, state)
    controller.now[0] += p.LOST_START_S
    await controller.reconcile(WORK)
    assert len(review_starts(deck)) == 1 + again


async def test_6917_a_chat_bound_just_before_the_take_back_keeps_its_review(deck):
    controller, *_ = deck
    await lost_review(deck)
    await core_of(controller)
    bind(controller.store, token_of(controller, FIRST), "rev:late")
    assert controller.store.take_back_lost(FIRST) is False


@pytest.mark.parametrize("late_text", ["review", "review of another head"])
async def test_6917_a_lost_start_that_turns_up_late_makes_no_second_one(deck, late_text):
    controller, *_ = deck
    door = await core_of(controller)
    await core_start(door, FIRST)
    if late_text == "review":
        assert (await core_start(door, FIRST)).state == "waiting"
    else:
        with pytest.raises(OtherContent):
            await core_start(door, FIRST, text=late_text)
    with sqlite3.connect(door.database) as c:
        assert c.execute("SELECT COUNT(*) FROM core_sends").fetchone() == (1,)


async def test_6917_a_lost_design_start_is_sent_again_too(deck):
    controller, _github, web, _ = deck
    await started(deck)
    await core_of(controller)
    web.bind = False
    await ask_design(deck)
    design = p.design_intent(WORK, "d1")
    controller.now[0] = 1000.0 + p.LOST_START_S - 1
    await controller.reconcile(WORK)
    assert len(review_starts(deck, design)) == 1
    controller.now[0] += 1
    await controller.reconcile(WORK)
    assert len(review_starts(deck, design)) == 2


async def test_a_review_checkout_stays_while_its_record_is_open(tmp_path):
    from agentdeck import agent_review

    record = {"tok": True}

    def record_open(token):
        if token == "broken":
            raise sqlite3.OperationalError("locked")
        return record[token]

    reviewer = agent_review.AgentReviewer(
        kind=agent_review.CLAUDE,
        max_reviewers=1,
        ledger=tmp_path / "ledger.json",
        start=None,
        checkout_of=lambda _p: [],
        record_open=record_open,
        record_unsent=lambda _token: True,
    )
    line = {"token": "tok", "pull": PULL, "started": 0.0}
    assert reviewer._running(line) is True
    record["tok"] = False
    assert reviewer._running(line) is False
    assert reviewer._running({**line, "token": "broken"}) is True


async def test_a_claim_lets_one_holder_run_until_it_drops_or_expires(deck):
    controller, *_ = deck
    store = controller.store
    assert store.claim("c", "a", 60, 0)
    assert not store.claim("c", "b", 20, 20)
    store.drop("c", "b")  # another holder's drop leaves it
    assert not store.claim("c", "b", 60, 30)
    store.drop("c", "a")
    assert store.claim("c", "b", 60, 40)
    assert store.claim("c", "a", 60, 101)  # b's claim expired
    # A pass while another process holds the Work's claim sends nothing.
    await started(deck)
    store.claim(f"reconcile:{WORK}", "other", 600, controller.now[0])
    assert (await controller.reconcile(WORK)).status in ("busy", controller.view(WORK)["status"])


async def test_reading_branch_pulls_takes_every_open_page(monkeypatch):
    from agentdeck import gh_cli
    from agentdeck.work_controller.github import GhGitHub

    seen = []
    pages = [[{"number": 1}], [{"number": 2}]]

    async def run(args, **kwargs):
        seen.append(args)
        return 0, json.dumps(pages).encode(), b""

    monkeypatch.setattr(gh_cli, "run_once", run)
    found = await GhGitHub().open_pulls_from_branch(REPO, "b", "main")
    assert found == [f"{REPO}#1", f"{REPO}#2"]
    assert "--paginate" in seen[0] and "state=open" in seen[0][-1]
    # A half-read list never looks empty or partial.
    for broken in ([[{"state": "open"}]], [{"message": "rate limited"}]):
        pages = broken
        assert await GhGitHub().open_pulls_from_branch(REPO, "b", "main") is None


# --- help for the agent (#5838 item 5) -------------------------------------------------------


async def test_each_blocker_of_the_agent_reaches_its_chat_once(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    github.checks_by_sha[HEAD] = {"ci": "failure"}
    await controller.scan()
    assert [r for r in outbox(controller) if ":blocker:" in r[0]] == []  # no Ready yet
    await ready(deck)
    await controller.scan()
    await verdict(deck, "pass")
    await controller.scan()
    await controller.scan()
    rows = [m for i, _c, m in outbox(controller) if ":blocker:" in i]
    assert len(rows) == 1 and "ci" in rows[0]


async def test_ready_needs_no_command_id_and_stores_an_unread_pull_as_named(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    fact = github.pulls.pop(PULL)  # GitHub cannot be read right now
    first = await controller.ready(MAIN, {PULL: {"head": HEAD}}, "ok")
    again = await controller.ready(MAIN, {PULL: {"head": HEAD}}, "ok")
    await settle_tasks()
    assert first["stored"] and again["stored"]  # the latest Ready counts
    assert controller.store.ready(WORK).pulls == {PULL: (HEAD, "main")}
    github.pulls[PULL] = fact


async def test_findings_already_delivered_count_as_handled_by_the_next_ready(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "changes-needed", body="fix x")
    await controller.scan()
    github.pulls[PULL] = replace(github.pulls[PULL], head="b" * 40)
    github.checks_by_sha["b" * 40] = {"ci": "success"}
    await ready(deck, head="b" * 40)  # names no result: the delivered one still counts
    first = FIRST
    assert first in controller.store.ready(WORK).considered


OLDER = "pass is for an older commit"


@pytest.mark.parametrize("press", [False, True])
async def test_6887_a_late_pass_for_an_older_commit_merges_only_after_another_ready(deck, press):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": press})
    await with_pull(deck)
    await ready(deck)
    await controller.scan()  # the review of HEAD runs
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await ready(deck, head=HEAD2)
    if press:
        await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await verdict(deck, "pass")
    await controller.scan()
    await controller.scan()
    assert github.count("merge") == 0 and blockers(controller)[OLDER]["party"] == "agent"
    (text,) = [m for i, _c, m in outbox(controller) if f":{OLDER}:" in i]
    assert HEAD[:12] in text and HEAD2[:12] in text and "review-request" in text
    await ready(deck, head=HEAD2)  # the agent's word on what came after the pass
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD2, "merge")) == 1


async def test_6887_a_new_review_of_the_named_commit_needs_no_other_ready(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await ready(deck, head=HEAD2)
    await verdict(deck, "pass")
    await controller.review_request(MAIN, "again", [PULL])
    await controller.scan()
    assert github.count("merge") == 0
    await verdict(deck, "pass", token=p.ask_review_intent(WORK, "again", PULL), head=HEAD2)
    await controller.scan()
    assert github.count("merge") == 1


async def test_6887_a_small_fix_after_the_pass_counts_on_the_agents_word(deck):
    controller, github, *_ = deck
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await passed(deck)
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    await ready(deck, head=HEAD2)
    await controller.scan()
    assert set(blockers(controller)) == {p.NEEDS_PRESS}


async def test_6887_the_decks_own_updates_of_the_passed_commit_are_the_same_code(deck):
    controller, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await passed(deck)
    snap = await controller.snapshot(WORK)
    head3, seq = "c" * 40, snap.ready.seq

    def after(*updates):
        made = {
            (i := p.update_intent(WORK, PULL, old, seq + n)): p.Attempt(
                i, "done", "sent", {"carried_to": new} if new else {}
            )
            for n, (old, new) in enumerate(updates)
        }
        moved = replace(snap.pulls[PULL], head=head3)
        return p.decide(
            replace(
                snap,
                pulls={PULL: moved},
                checks={PULL: {"ci": "success"}},
                ready=replace(snap.ready, seq=seq + 9, pulls={PULL: (head3, "main")}),
                attempts={**snap.attempts, **made},
            )
        )

    assert FIRST not in snap.ready.considered
    assert [b.cause for b in after((HEAD, HEAD2), (HEAD2, head3)).blockers] == [p.NEEDS_PRESS]
    # An update the agent pushed over, or one of another commit, proves nothing.
    assert OLDER in [b.cause for b in after((HEAD, HEAD2)).blockers]
    assert OLDER in [b.cause for b in after((HEAD, ""), (HEAD2, head3)).blockers]


async def test_6887_a_pass_that_lands_while_ready_reads_github_is_no_word_on_a_fix(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    read = github.pull

    async def pull(name):
        github.pull = read
        await verdict(deck, "pass")
        return await read(name)

    github.pull = pull
    await ready(deck, head=HEAD2)
    assert github.pull is read
    await controller.scan()
    await controller.scan()
    assert github.count("merge") == 0 and OLDER in blockers(controller)
    assert len([i for i, _c, _m in outbox(controller) if f":{OLDER}:" in i]) == 1
    await ready(deck, head=HEAD2)
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD2, "merge")) == 1


async def test_6887_findings_of_a_replaced_ask_stop_a_merge_already_decided(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    await ready(deck)
    for command in ("one", "two"):
        await controller.review_request(MAIN, command, [PULL])
        await controller.scan()
    await verdict(deck, "pass", token=p.ask_review_intent(WORK, "two", PULL))
    snap = await controller.snapshot(WORK)
    controller.store.record_verdict(
        p.ask_review_intent(WORK, "one", PULL),
        token_of(controller, p.ask_review_intent(WORK, "one", PULL)),
        "findings",
    )
    merge = p.MergePR(p.merge_intent(PULL, HEAD, "main", snap.ready.seq), PULL, HEAD, "main")
    assert await controller._merge(snap, merge) is True
    assert github.count("merge") == 0


async def test_a_verdict_is_read_leniently_and_strange_text_gets_the_form(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    token = token_of(controller, FIRST)
    note = await controller.review_message(token, ISSUE, "looks fine to me")
    assert "/reviewed" in note["hint"]
    with pytest.raises(Refused, match="/reviewed <pass"):
        await controller.review_message(token, ISSUE, f"/reviewed ok {HEAD}")
    answer = await controller.review_message(token, ISSUE, f"/Reviewed PASS {HEAD[:9]}.")
    assert answer == {"received": "verdict"}


async def test_needs_ready_is_shown_but_never_sent_to_the_chat(deck):
    # The agent's own push or findings cause it, and its next Ready answers it (#5952).
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await verdict(deck, "changes-needed", body="fix x")
    await controller.scan()
    for head in ("b" * 40, "c" * 40):
        github.pulls[PULL] = replace(github.pulls[PULL], head=head)
        await controller.scan()
        await controller.scan()
        assert "needs Ready" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    assert [m for i, _c, m in outbox(controller) if "needs Ready" in m] == []


async def test_an_unread_pull_needs_its_head_and_an_ask_its_id(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    fact = github.pulls.pop(PULL)
    with pytest.raises(Refused, match="could not be read"):
        await controller.ready(MAIN, {PULL: {"head": ""}}, "ok")
    github.pulls[PULL] = fact
    with pytest.raises(Refused, match="command_id"):
        await controller.review_request(MAIN, "", [PULL], "again")


# --- B: the Work agent's side (#5823) ----------------------------------------------------------


@pytest.mark.parametrize(
    ("assignee", "takes_unassigned", "starts", "cause"),
    [
        ("someone-else", True, False, "assigned elsewhere"),
        ("the-person", True, True, ""),
        ("", True, True, ""),
        ("", False, False, "assigned elsewhere"),
        (None, True, False, "assignee unreadable"),  # unknown is never "unassigned"
    ],
)
async def test_b3_todays_assignee_rule_decides_the_start(
    deck, assignee, takes_unassigned, starts, cause
):
    from agentdeck.work_claims import mine

    controller, github, web, _ = deck
    seen = []

    def claims(repository, login):
        seen.append((repository, login))
        return mine(login, person="The-Person", takes_unassigned=takes_unassigned)

    controller._claims = claims
    github.issues[ISSUE] = replace(github.issues[ISSUE], assignee=assignee)
    await controller.scan()
    assert bool(web.starts) is starts
    assert ((REPO, assignee) in seen) is (assignee is not None)
    if cause:
        assert cause in [b["cause"] for b in controller.view(WORK)["blockers"]]
    assert github.count("assign") == 0  # read only: the deck never assigns or claims


async def test_b3_the_issue_read_takes_its_first_assignee(monkeypatch):
    from agentdeck.question_board import BOARD
    from agentdeck.work_controller.github import GhGitHub

    gh = GhGitHub()
    answers = [
        ({"assignee": {"login": "Other"}}, "other"),
        ({"assignee": None, "body": None}, ""),
        ({}, None),  # no field: unknown, never "unassigned"
    ]
    for extra, expected in answers:

        async def read(repository, *args, extra=extra):
            return {"state": "open", "labels": [], "title": "t", **extra}

        monkeypatch.setattr(gh, "_read", read)
        assert (await gh.issue(ISSUE)).assignee == expected

    async def closed(repository, *args):
        body = f"Help\n\n_Filed by a@example.org via {BOARD} MCP._"
        return {"state": "closed", "labels": [], "closed_at": "2026-12-22T12:39:35Z", "body": body}

    monkeypatch.setattr(gh, "_read", closed)
    fact = await gh.issue(ISSUE)
    assert fact.closed_at == "2026-12-22T12:39:35Z" and fact.on_board


GADGETS = "acme/gadgets"
PULL2 = f"{GADGETS}#5"
HEAD3 = "c" * 40


@pytest.mark.parametrize("paused", [True, False])
async def test_b7_two_repositories_release_each_by_its_own_rules(deck, tmp_path, paused):
    controller, github, web, _ = deck
    controller.repos[GADGETS] = WorkControllerRepository(
        repository=GADGETS,
        checkout=str(tmp_path),
        base="develop",
        account="codex:main",
        required_checks=["build"],
        merge_method="squash",
        merge_press=False,
        live_check=False,
    )
    await with_pull(deck)
    github.create_answer = WriteOutcome("done", {"pull": PULL2})
    made = await controller.create_pull(MAIN, "", "Gadgets", repository=GADGETS)
    await settle_tasks()
    assert made == {"pull": PULL2, "target": "develop", "work_id": WORK}
    assert github.calls[-1] == ("create", GADGETS, "agent/issue-7", "develop")
    github.pulls[PULL2] = replace(github.pulls[PULL2], head=HEAD2, draft=False)
    github.checks_by_sha[HEAD2] = {"build": "success", "ci": "failure"}  # its own checks only
    with pytest.raises(Refused, match="name exactly"):
        await ready(deck)  # naming one of the two
    both = {PULL: {"head": HEAD}, PULL2: {"head": HEAD2}}
    assert (await controller.ready(MAIN, both, "checked"))["stored"]
    await settle_tasks()
    merge = github.merge

    async def merge_then_push(pull, head, method):
        # The other pull request gets a push right after the first merge.
        answer = await merge(pull, head, method)
        if pull == PULL:
            github.pulls[PULL2] = replace(github.pulls[PULL2], head=HEAD3)
            github.checks_by_sha[HEAD3] = {"build": "success"}
        return answer

    github.merge = merge_then_push
    if paused:
        issue = github.issues[ISSUE]
        github.issues[ISSUE] = replace(issue, labels=issue.labels | {"paused"})
    github.pulls[PULL2] = replace(github.pulls[PULL2], draft=True)
    for pull, head in ((PULL, HEAD), (PULL2, HEAD2)):
        token = token_of(controller, p.first_review_intent(WORK, pull))
        await controller.review_message(token, ISSUE, f"/reviewed pass {head}")
    await settle_tasks()
    await controller.scan()
    assert "draft" in blockers(controller) and github.count("merge") == 0
    assert not any(":draft:" in row[0] for row in outbox(controller))
    github.pulls[PULL2] = replace(github.pulls[PULL2], draft=False)
    await controller.scan()
    # Each merges by its own repository's checks and method; the pushed one waits.
    assert [c for c in github.calls if c[0] == "merge"] == [("merge", PULL, HEAD, "merge")]
    assert "needs Ready" in [b["cause"] for b in controller.view(WORK)["blockers"]]
    # A follow-up after a merge: the merged one is no longer named, the open one is.
    assert (await controller.ready(MAIN, {PULL2: {"head": HEAD3}}, "pushed"))["stored"]
    await settle_tasks()
    await controller.scan()
    merges = [c for c in github.calls if c[0] == "merge"]
    assert merges == [("merge", PULL, HEAD, "merge"), ("merge", PULL2, HEAD3, "squash")]
    assert controller.store.lifecycle(WORK)[-1].event == "completed"


async def test_b5_a_start_whose_chat_id_comes_later_keeps_its_commands(deck):
    # #5823 scope item 5: a runtime that reports no chat id at first must not leave the
    # Work's chat answering "not part of any Work".
    controller, github, web, _ = deck
    web.chats[START] = ""  # bound to its session key, but no chat id yet
    events = await started(deck)
    assert [e.event for e in events] == ["started"] and events[0].detail["chat_id"] == ""
    with pytest.raises(Refused, match="a title"):
        await controller.create_pull(MAIN, "", "")  # found by its session key: on to the title
    web.chats[START] = "chat-1"
    await controller.scan()
    assert controller.store.lifecycle(WORK)[0].detail["chat_id"] == "chat-1"
    work_id, _repo = controller._work_of_chat("claude_code:alt:next-leg", "chat-1")
    assert work_id == WORK
    web.chats[START] = "chat-2"  # set once, never changed
    await controller.scan()
    assert controller.store.lifecycle(WORK)[0].detail["chat_id"] == "chat-1"
    assert len(web.starts) == 1


async def test_b9_a_codex_repository_starts_its_agent(deck):
    controller, github, web, _ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"account": "codex:main"})
    await controller.scan()
    assert web.starts == [(START, "codex:main", "work")]


def test_b11_the_brief_asks_for_no_wake_on_or_polling_and_names_every_pull():
    brief = _flat(write(ISSUE, WorkControllerRepository(repository=REPO, required_checks=["ci"])))
    assert "needs no wake-on. End the turn." in brief
    assert "naming every open pull request and its full head SHA" in brief
    assert "reopened" in brief
    assert "Shop staff" not in brief
    assert "/api/guide/show-before-merge" in brief  # #6124
    # #6547: about 55 chats in a week had a pull request refused over its branch name.
    assert f"`head` is always `{p.work_branch(ISSUE, None)}`, in another repository" in brief
    # Cutover keeps the brief after the opening paragraph.
    copied = WorkControllerRepository(repository=REPO, agent_tests=True, copy_questions=True)
    assert "Shop staff" in write(ISSUE, copied).partition("\n\n")[2]
    assert "The deck runs the tests itself" in brief
    deck_run = brief
    own = WorkControllerRepository(repository=REPO, agent_tests=True)
    brief = _flat(write(ISSUE, own))
    assert "The deck runs no tests here" in brief
    assert "When unsure what your change can reach, run the whole suite" in brief
    assert "set to review only" in brief and "or to agent tests (your Ready" in brief
    assert "The deck runs the tests itself" not in brief
    # #5924: only a repository with a nightly run is told one catches misses.
    assert "nightly" not in brief and "the only ones before merge" in brief
    nightly = _flat(write(ISSUE, own.model_copy(update={"nightly_tests": True})))
    assert "A nightly run of every test on the base" in nightly
    assert "the only ones before merge" not in nightly
    # #6066: with a nightly run behind it, doubt adds test files, never the whole suite.
    assert "not the whole suite; when unsure, add files" in nightly
    assert "When unsure what your change can reach, run the whole suite" not in nightly
    # #6406: calls of one message do not overlap, so the files belong in one command.
    one_command = "put the files in one command with its normal worker count"
    assert one_command in brief and one_command in nightly and one_command not in deck_run
    for text in (deck_run, brief, nightly):
        body = text.partition("\n\n")[2]
        assert "Before repeating a run, ask what new evidence it adds" in body
        assert "Keep every required check" in body
        assert "Verify how success or failure will reach this chat" in body
        assert "reply here with the result or blocker" in body
        assert "Don't add a backup timer to a working notification" in body
        assert "only for independent work already needed" in body


def test_b13_a_message_to_a_controller_work_reaches_its_chat_on_its_current_leg(tmp_path):
    """#5823 B13: inter-Work messages find the Controller Work's main chat. A Continue keeps
    the chat id, so a known chat id wins over the first leg's session key."""
    from functools import partial
    from types import SimpleNamespace

    from agentdeck.chat_owners import owner_of_issue

    path = tmp_path / "deck.db"
    db = Db(path, 30)
    store = WorkStore(path)
    known = {"chat-1": "chat-1"}
    state = SimpleNamespace(
        db=db,
        chat_by_id=lambda chat: SimpleNamespace(chat_id=known[chat]) if chat in known else None,
        chat_identity_key=lambda key: f"identity:{key}",
        work_projection=lambda: {},
    )
    owner = partial(owner_of_issue, controller=True)  # what work_message.send asks
    assert owner(state, REPO, 7) is None  # no start, no Work in the projection
    store.record_started(WORK, START, "claude_code:alt:leg1", "chat-1")
    assert owner(state, "ACME/widgets", 7) == ("chat-1", ISSUE)
    # Chat notes, keep-warm and the rest keep the direct member.
    assert owner_of_issue(state, REPO, 7) is None
    known["chat-1"] = "chat-9"  # chat-1 was absorbed into chat-9: the owner is chat-9
    assert owner(state, REPO, 7) == ("chat-9", ISSUE)
    known.clear()  # a chat id the deck does not know yet: the first leg's chat
    assert owner(state, REPO, 7) == ("identity:claude_code:alt:leg1", ISSUE)
    store.close()


# --- required tests (#5824 part 2) ----------------------------------------------------------

_EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def _clean(head: str) -> dict:
    return {
        "root": "/w", "head": head, "staged_sha256": _EMPTY, "tracked_diff_sha256": _EMPTY,
        "untracked_sha256": _EMPTY, "untracked_count": 0,
    }  # fmt: skip


class FakeJobs:
    """The runtime's job queue as the Controller reads it: rows shaped as ``/jobs`` gives."""

    def __init__(self) -> None:
        self.submitted: list[tuple] = []
        self.rows_by_id: dict[str, dict] = {}
        self.unreadable = False
        self.reads = 0

    async def submit(self, command, cwd, lane, work_id):
        job = f"job-{len(self.submitted) + 1}"
        self.submitted.append((job, tuple(command), cwd, lane, work_id))
        self.rows_by_id[job] = {
            "id": job, "work_id": work_id, "purpose": "verification", "state": "running",
        }  # fmt: skip
        return {"id": job}

    async def rows(self, work_id):
        self.reads += 1
        if self.unreadable:
            raise OSError("queue down")
        return [r for r in self.rows_by_id.values() if r["work_id"] == work_id]

    def finish(self, job, head, *, passed=True, note=""):
        self.rows_by_id[job].update(
            state="done" if passed else "failed",
            result_class="success" if passed else "failure",
            note=note,
            tested_workspace=_clean(head),
            verified_workspace=_clean(head),
            tested_workspaces={"r": _clean(head)},
            verified_workspaces={"r": _clean(head)},
        )


def with_tests(deck, tmp_path, *, checks=("ci",), worktree=True):
    controller = deck[0]
    jobs = FakeJobs()
    controller.jobs = jobs
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={
            "required_checks": list(checks),
            "tests": [WorkControllerTest(name="unit", command=["pytest", "-q"])],
        }
    )
    if worktree:
        (tmp_path / ".worktrees" / "issue-7").mkdir(parents=True, exist_ok=True)
    return jobs


def blockers(controller):
    return {b["cause"]: b for b in controller.view(WORK)["blockers"]}


async def test_tests_start_beside_the_first_review_and_green_on_the_head_merges(deck, tmp_path):
    controller, github, web, reviewer = deck
    jobs = with_tests(deck, tmp_path)
    await with_pull(deck)
    await controller.scan()
    assert jobs.submitted == []  # nothing runs before a Ready
    await ready(deck)
    await controller.scan()
    assert len(reviewer.started) == 1
    [(job, command, cwd, lane, work)] = jobs.submitted
    assert (command, cwd, lane, work) == (
        ("pytest", "-q"),
        str(tmp_path / ".worktrees" / "issue-7"),
        "local",
        WORK,
    )
    await verdict(deck, "pass")
    await controller.scan()
    assert github.count("merge") == 0 and "tests running" in blockers(controller)
    jobs.finish(job, HEAD)
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD, "merge")) == 1
    assert len(jobs.submitted) == 1


async def test_a_running_or_unreadable_test_waits_and_is_submitted_once(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    jobs.unreadable = True
    await controller.scan()
    await controller.scan()
    assert len(jobs.submitted) == 1 and github.count("merge") == 0
    assert blockers(controller)["tests running"]["party"] == "deck"
    jobs.unreadable = False
    jobs.finish("job-1", HEAD)
    await controller.scan()
    assert github.count("merge") == 1


async def test_a_job_ending_passes_over_its_work_at_once_and_once(deck, tmp_path):
    # #5893: the queue's change, not the next scan, settles the run and releases.
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    await controller.scan()
    reads = jobs.reads
    assert await controller.note_finished_tests() == []  # still running: no pass
    assert github.count("merge") == 0 and jobs.reads == reads + 1
    # A finished job of no Work, or of another, wakes nothing.
    jobs.rows_by_id["stray"] = {"id": "stray", "work_id": "", "state": "done"}
    assert await controller.note_finished_tests() == []
    jobs.finish("job-1", HEAD)
    assert await controller.note_finished_tests() == [WORK]
    await settle_tasks()
    assert github.calls.count(("merge", PULL, HEAD, "merge")) == 1
    reads = jobs.reads
    assert await controller.note_finished_tests() == []  # settled: nothing left to read
    assert jobs.reads == reads


async def test_a_burst_of_job_ends_gives_one_pass_at_a_time(deck, tmp_path, monkeypatch):
    from agentdeck.work_controller import controller as module

    monkeypatch.setattr(module, "WAKE_BUSY_RETRY_S", 0.01)
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    await controller.scan()
    jobs.finish("job-1", HEAD)
    # Another holder has the Work: the wake waits for it rather than dropping the end.
    controller.store.claim(f"reconcile:{WORK}", "other", 600, controller.now[0])
    assert await controller.note_finished_tests() == [WORK]
    await asyncio.sleep(0.05)
    assert github.count("merge") == 0 and WORK in controller._waking
    running, most, passes = [0], [0], []
    inner = controller._claimed_pass

    async def counted(work_id):
        running[0] += 1
        most[0] = max(most[0], running[0])
        passes.append(work_id)
        try:
            await asyncio.sleep(0.01)
            return await inner(work_id)
        finally:
            running[0] -= 1

    controller._claimed_pass = counted
    controller.store.drop(f"reconcile:{WORK}", "other")
    for _ in range(3):
        controller._wake(WORK)
    await settle_tasks()
    assert most[0] == 1 and 1 <= len(passes) <= 2
    assert github.calls.count(("merge", PULL, HEAD, "merge")) == 1 and not controller._waking


async def test_a_red_test_is_told_once_and_a_new_ready_reruns_only_it(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    jobs.finish("job-1", HEAD, passed=False, note="2 failed")
    await controller.scan()
    await controller.scan()
    failed = blockers(controller)["test failed"]
    assert failed["party"] == "agent" and "job logs job-1" in failed["next_step"]
    told = [r for r in outbox(controller) if ":test failed:" in r[0]]
    assert len(told) == 1 and "2 failed" in told[0][2]
    assert github.count("merge") == 0 and len(jobs.submitted) == 1
    await ready(deck)  # the agent judges it flaky and asks again
    await controller.scan()
    assert len(jobs.submitted) == 2
    jobs.finish("job-2", HEAD)
    await controller.scan()
    assert github.count("merge") == 1 and len(jobs.submitted) == 2


async def test_pass_during_a_commit_change_explains_both_heads_once(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    jobs.finish("job-1", HEAD)
    row = jobs.rows_by_id["job-1"]
    row.update(verified_workspace=_clean(HEAD2), verified_workspaces={"r": _clean(HEAD2)})
    row["planning_pending"] = True
    await controller.scan()
    assert "tests running" in blockers(controller)
    assert not any("job-1" in r[2] for r in outbox(controller))
    row["planning_pending"] = False
    await controller.scan()
    await controller.scan()
    reason = blockers(controller)["test result unverified"]["next_step"]
    assert f"passed, but the checkout changed from {HEAD[:12]} to {HEAD2[:12]}" in reason
    assert "Send Ready again" in reason and "unchanged" in reason
    [notice] = [r[2] for r in outbox(controller) if "job-1" in r[2]]
    assert reason in notice and "test failed" not in notice
    assert github.count("merge") == 0 and len(jobs.submitted) == 1

    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await ready(deck, head=HEAD2)
    await controller.scan()
    jobs.finish("job-2", HEAD2)
    await controller.scan()
    assert github.calls.count(("merge", PULL, HEAD2, "merge")) == 1


@pytest.mark.parametrize("after", [None, {}, {**_clean(HEAD), "untracked_count": 1}])
async def test_unproven_pass_does_not_invent_a_commit_change(deck, tmp_path, after):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    jobs.finish("job-1", HEAD)
    jobs.rows_by_id["job-1"]["verified_workspace"] = after
    await controller.scan()
    reason = blockers(controller)["test result unverified"]["next_step"]
    assert "passed, but the deck could not verify" in reason and "changed from" not in reason
    assert any(reason in r[2] for r in outbox(controller))
    assert github.count("merge") == 0


def test_uncredited_pass_for_another_work_or_changed_companion():
    from agentdeck.work_controller.controller import _job_fact

    jobs = FakeJobs()
    row = jobs.rows_by_id["job"] = {"id": "job", "purpose": "verification", "work_id": WORK}
    jobs.finish("job", HEAD)
    assert _job_fact("job", [row], WORK)["proven"] == HEAD
    other = _job_fact("job", [row], "other")
    for side in ("tested", "verified"):
        primary = row[f"{side}_workspace"]
        primary["repository"] = "org/main"
        row[f"{side}_workspaces"] = {
            "org/main": primary,
            "org/lib": {**_clean(HEAD), "repository": "org/lib"},
        }
    assert _job_fact("job", [row], WORK)["proven"] == HEAD
    row["verified_workspaces"]["org/lib"]["head"] = HEAD2
    assert "could not verify" in other["uncredited"] == _job_fact("job", [row], WORK)["uncredited"]


async def test_green_on_another_head_does_not_count(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    jobs.finish("job-1", HEAD2)
    await controller.scan()
    assert github.count("merge") == 0
    assert "not on the head" in blockers(controller)["test failed"]["next_step"]


async def test_a_push_without_a_ready_starts_no_test(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await controller.scan()
    assert len(jobs.submitted) == 1
    assert {"needs Ready", "tests not started"} <= set(blockers(controller))


async def test_a_missing_checkout_fails_the_run_and_is_told(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path, worktree=False)
    await passed(deck)
    await controller.scan()
    assert jobs.submitted == [] and github.count("merge") == 0
    assert "no checkout at" in blockers(controller)["test failed"]["next_step"]


async def test_a_job_gone_from_the_queue_is_told_not_taken_as_passed(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await passed(deck)
    jobs.rows_by_id.clear()
    await controller.scan()
    assert github.count("merge") == 0
    assert "no longer in the queue" in blockers(controller)["test failed"]["next_step"]


@pytest.mark.parametrize("checks", [(), ("ci",)])
async def test_a_tests_only_or_ci_and_tests_repository_merges(deck, tmp_path, checks):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path, checks=checks)
    if not checks:
        controller.repos[REPO].standin_hold = False
        assert controller.store.reserve("wc-standin:reply", WORK, "wc_standin", {"big": True})
        controller.store.settle("wc-standin:reply", "done", {"ready_floor": 0})
    await passed(deck)
    assert github.count("merge") == 0 and "tests running" in blockers(controller)
    jobs.finish("job-1", HEAD)
    await controller.scan()
    assert github.count("merge") == 1


async def test_a_new_ready_does_not_rerun_a_test_that_passed_on_the_head(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    jobs.finish("job-1", HEAD)
    await controller.scan()
    await ready(deck)
    await controller.scan()
    assert len(jobs.submitted) == 1 and "tests running" not in blockers(controller)


# --- release slot and base update (#5825, Acceptance v2) ------------------------------------

ISSUE_B = f"{REPO}#8"
WORK_B = f"github_issue:{ISSUE_B}"
PULL_B = f"{REPO}#41"
MAIN_B = "claude_code:alt:main-8"
HEAD_B = "c" * 40
SLOT = p.slot_name(PULL, "main")


async def work_b(deck, number=8, pull=PULL_B, head=HEAD_B):
    """A second Work on the same target, Ready and reviewed at ``head``, its CI running."""
    controller, github, *_ = deck
    issue, work = f"{REPO}#{number}", f"github_issue:{REPO}#{number}"
    main = f"claude_code:alt:main-{number}"
    github.issues[issue] = IssueFact("open", frozenset({"agent"}))
    controller.store.ensure_work(issue)
    await controller.reconcile(work)
    github.create_answer = WriteOutcome("done", {"pull": pull})
    await controller.create_pull(main, f"agent/issue-{number}", "Widgets B")
    github.create_answer = None
    await settle_tasks()
    github.pulls[pull] = replace(github.pulls[pull], head=head)
    github.checks_by_sha[head] = {"ci": "pending"}
    await controller.ready(main, {pull: {"head": head}}, "checked")
    await settle_tasks()
    await controller.reconcile(work)
    first = p.first_review_intent(work, pull)
    await controller.review_message(token_of(controller, first), issue, f"/reviewed pass {head}")
    await settle_tasks()


def hold(controller, name, work_id):
    """``work_id`` holds the release slot ``name`` already, as an earlier pass took it."""
    with controller.store._tx() as c:
        c.execute(
            "INSERT OR REPLACE INTO work_claims(name, holder, until) VALUES (?, ?, ?)",
            (name, work_id, controller.now[0] + 3600),
        )


def told(controller, work_id):
    return [r for r in outbox(controller) if r[0].startswith(f"wc-msg:{work_id}:blocker")]


def slots(controller):
    """Every release slot held now."""
    rows = controller.store._rows(
        "SELECT name, holder FROM work_claims WHERE name LIKE 'release:%' AND until > ?",
        (controller.now[0],),
    )
    return dict(rows)


async def test_d1_two_works_release_one_after_the_other_with_update_and_no_agent_turn(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    await work_b(deck)
    assert github.count("merge") == 0  # B's CI is still running
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def hold(pull):
        entered.set()
        await gate.wait()

    github.merge_gate = hold
    # A's pass verdict: its reconcile takes the slot and sends the merge, which hangs.
    await controller.review_message(token_of(controller, FIRST), ISSUE, f"/reviewed pass {HEAD}")
    await asyncio.wait_for(entered.wait(), 2)
    github.checks_by_sha[HEAD_B] = {"ci": "success"}
    # A holds the slot while its merge is out: B waits on the deck, told nothing.
    decision = await controller.reconcile(WORK_B)
    assert [(b.cause, b.party) for b in decision.blockers] == [("release slot taken", "deck")]
    assert slots(controller) == {SLOT: WORK}
    # A's merge moves the target: B takes the slot and is updated at once, with no scan (#6376).
    github.compares[PULL_B] = ("behind", "d" * 40)
    gate.set()
    github.merge_gate = None
    await settle_tasks()
    assert controller.store.lifecycle(WORK)[-1].event == "completed"
    assert slots(controller) == {SLOT: WORK_B} and github.count("update") == 1
    # Its Ready is carried and it merges at the new head.
    await controller.note_pull(PULL_B)
    new_head = github.pulls[PULL_B].head
    assert github.parents_of[new_head] == (HEAD_B, "d" * 40)
    assert [c for c in github.calls if c[0] in ("update", "merge")] == [
        ("merge", PULL, HEAD, "merge"),
        ("update", PULL_B, HEAD_B),
        ("merge", PULL_B, new_head, "merge"),
    ]
    assert controller.store.ready(WORK_B).pulls[PULL_B][0] == new_head
    assert told(controller, WORK_B) == [] and slots(controller) == {}
    assert controller.store.lifecycle(WORK_B)[-1].event == "completed"


WORK_C = f"github_issue:{REPO}#9"
PULL_C = f"{REPO}#42"
HEAD_C = "f" * 40


async def queued(deck):
    """A holds the slot; C, whose Ready is older, and B wait for it, both behind the target."""
    controller, github, *_ = deck
    await with_pull(deck)
    await ready(deck)
    await work_b(deck, 9, PULL_C, HEAD_C)
    await work_b(deck)
    hold(controller, SLOT, WORK)
    github.apply_updates = False  # the Work that takes the slot keeps it
    for work_id, pull, head in ((WORK_B, PULL_B, HEAD_B), (WORK_C, PULL_C, HEAD_C)):
        github.checks_by_sha[head] = {"ci": "success"}
        github.compares[pull] = ("behind", "d" * 40)
        decision = await controller.reconcile(work_id)
        assert [b.cause for b in decision.blockers] == [p.SLOT_TAKEN]


async def let_go(deck):
    """A must wait for its agent: its pass frees the slot. No scan runs."""
    controller, github, *_ = deck
    github.checks_by_sha[HEAD] = {"ci": "failure"}
    await controller.reconcile(WORK)
    await settle_tasks()


def updated(github):
    return [c[1] for c in github.calls if c[0] == "update"]


async def test_6376_a_freed_slot_goes_to_the_oldest_ready_and_only_to_it(deck):
    controller, github, *_ = deck
    await queued(deck)
    await let_go(deck)
    assert slots(controller) == {SLOT: WORK_C} and updated(github) == [PULL_C]
    assert [b["cause"] for b in controller.view(WORK_B)["blockers"]] == [p.SLOT_TAKEN]


@pytest.mark.parametrize("first", ["fails its check", "its pass raises"])
async def test_6376_the_next_work_takes_a_slot_the_first_one_cannot_use(deck, monkeypatch, first):
    controller, github, *_ = deck
    await queued(deck)
    if first == "fails its check":
        github.checks_by_sha[HEAD_C] = {"ci": "failure"}
    else:
        snapshot = controller.snapshot

        async def failing(work_id):
            if work_id == WORK_C:
                raise RuntimeError("GitHub went away")
            return await snapshot(work_id)

        monkeypatch.setattr(controller, "snapshot", failing)
    await let_go(deck)
    assert slots(controller) == {SLOT: WORK_B} and updated(github) == [PULL_B]


async def test_6376_a_slot_freed_during_a_waiting_works_pass_is_taken_by_that_pass(
    deck, monkeypatch
):
    controller, github, *_ = deck
    await queued(deck)
    compare = github.compare

    async def freed_meanwhile(*args):
        # After the pass read "taken", before it stored that it waits: no wake can see it.
        monkeypatch.setattr(github, "compare", compare)
        with controller.store._tx() as c:
            c.execute("DELETE FROM work_claims WHERE name = ?", (SLOT,))
        return await compare(*args)

    monkeypatch.setattr(github, "compare", freed_meanwhile)
    await controller.reconcile(WORK_B)
    assert slots(controller) == {SLOT: WORK_B} and updated(github) == [PULL_B]


async def test_6376_a_work_that_merges_in_its_turn_hands_the_slot_on(deck):
    controller, github, *_ = deck
    await queued(deck)
    github.compares[PULL_C] = ("ahead", TARGET)
    await let_go(deck)
    assert github.count("merge") == 1 and controller.store.completed_works() == {WORK_C}
    assert slots(controller) == {SLOT: WORK_B} and updated(github) == [PULL_B]


async def test_6376_a_work_that_loses_a_free_slot_waits_for_its_next_release(deck, monkeypatch):
    controller, github, *_ = deck
    await queued(deck)
    with controller.store._tx() as c:
        c.execute("DELETE FROM work_claims WHERE name = ?", (SLOT,))
    compare = github.compare

    async def taken_meanwhile(*args):
        monkeypatch.setattr(github, "compare", compare)
        hold(controller, SLOT, WORK)  # B's pass read the slot as free
        return await compare(*args)

    monkeypatch.setattr(github, "compare", taken_meanwhile)
    decision = await controller.reconcile(WORK_B)
    assert [b.cause for b in decision.blockers] == [p.SLOT_TAKEN] and updated(github) == []


async def test_6376_a_slot_taken_in_the_last_pass_is_used_without_a_scan(deck, monkeypatch):
    from agentdeck.work_controller import controller as module

    controller, github, *_ = deck
    await queued(deck)
    monkeypatch.setattr(module, "MAX_PASSES", 1)
    await let_go(deck)
    assert slots(controller) == {SLOT: WORK_C} and updated(github) == [PULL_C]


async def test_6376_freeing_another_branchs_slot_passes_over_no_one(deck, monkeypatch):
    controller, *_ = deck
    await queued(deck)
    hold(controller, "release:acme/widgets:old", WORK)
    passes, claimed = [], controller._claimed_pass

    async def counted(work_id):
        passes.append(work_id)
        return await claimed(work_id)

    monkeypatch.setattr(controller, "_claimed_pass", counted)
    await controller.reconcile(WORK)
    await settle_tasks()
    assert "release:acme/widgets:old" not in slots(controller) and passes == [WORK]


async def test_d1b_a_slot_of_another_target_holds_nothing_up(deck):
    controller, github, *_ = deck
    with controller.store._tx() as c:
        c.execute(
            "INSERT INTO work_claims(name, holder, until) VALUES (?, ?, ?)",
            ("release:acme/widgets:other", "github_issue:acme/widgets#99", 1e12),
        )
    await passed(deck)
    await controller.scan()
    assert github.count("merge") == 1


async def test_d1_the_carried_ready_retests_the_new_head_in_its_own_checkout(deck, tmp_path):
    controller, github, *_ = deck
    jobs = with_tests(deck, tmp_path)
    retest = tmp_path / ".worktrees" / "issue-7-retest"
    prepared = []

    async def prepare_retest(repo, issue, pull, head):
        prepared.append((issue, pull, head))
        retest.mkdir(parents=True, exist_ok=True)
        return retest

    controller._prepare_retest = prepare_retest
    await passed(deck)
    github.compares[PULL] = ("behind", TARGET)
    jobs.finish("job-1", HEAD)
    await controller.scan()
    await controller.scan()  # the take is a pass of its own; the update lands by scan
    new_head = github.pulls[PULL].head
    assert prepared == [(ISSUE, PULL, new_head)]
    assert [(j[2], j[4]) for j in jobs.submitted][1] == (str(retest), WORK)
    assert github.count("merge") == 0 and "tests running" in blockers(controller)
    jobs.finish("job-2", new_head)
    await controller.scan()
    assert github.calls.count(("merge", PULL, new_head, "merge")) == 1
    assert told(controller, WORK) == []


async def test_d1c_an_unrelated_push_is_not_carried_and_needs_a_new_ready(deck):
    controller, github, *_ = deck
    github.apply_updates = False
    github.compares[PULL] = ("behind", TARGET)
    await passed(deck)
    await controller.scan()
    assert github.count("update") == 1
    pushed = "e" * 40
    github.parents_of[pushed] = (HEAD,)
    github.pulls[PULL] = replace(github.pulls[PULL], head=pushed)
    github.checks_by_sha[pushed] = {"ci": "success"}
    await controller.scan()
    await controller.scan()
    assert controller.store.ready(WORK).pulls[PULL][0] == HEAD  # nothing carried
    # The Work page shows "needs Ready"; the chat is not told: the agent pushed (#5952).
    assert "needs Ready" in blockers(controller)
    assert told(controller, WORK) == [] and slots(controller) == {}
    assert github.count("merge") == 0


async def test_d2a_a_conflict_on_the_unchanged_head_tells_the_agent_once(deck):
    controller, github, *_ = deck
    github.compares[PULL] = ("diverged", TARGET)
    github.update_answers = [WriteOutcome("refused", {"reason": "merge conflict", "status": 422})]
    await passed(deck)
    await controller.scan()
    await controller.scan()
    assert github.count("update") == 1 and github.count("merge") == 0
    [(_id, _chat, text)] = told(controller, WORK)
    assert "base update conflict" in text and "merge conflict" in text
    assert blockers(controller)["base update conflict"]["party"] == "agent"
    assert slots(controller) == {}
    # The agent merges the same target itself: same two parents, but its own conflict
    # resolution, so nothing is carried; it sends a new Ready.
    merged = "e" * 40
    github.parents_of[merged] = (HEAD, TARGET)
    github.pulls[PULL] = replace(github.pulls[PULL], head=merged)
    github.checks_by_sha[merged] = {"ci": "success"}
    await controller.scan()
    assert controller.store.ready(WORK).pulls[PULL][0] == HEAD
    assert "needs Ready" in blockers(controller) and github.count("merge") == 0


async def test_d2c_a_membership_change_during_the_update_needs_a_new_ready(deck):
    controller, github, *_ = deck
    github.compares[PULL] = ("behind", TARGET)
    github.apply_updates = False
    await passed(deck)
    await controller.remove_pull(MAIN, PULL)
    await controller.attach_pull(MAIN, PULL)
    await settle_tasks()
    # A confirmed mismatch shows at once, even while the update is still unproven (#8); the
    # agent changed the membership itself, so its chat is not told (#5952).
    view = controller.view(WORK)
    assert any("pull requests changed" in b["next_step"] for b in view["blockers"])
    github.land_update(PULL)
    await controller.scan()
    await controller.scan()
    assert told(controller, WORK) == []
    assert controller.store.ready(WORK).pulls[PULL][0] == HEAD  # not carried
    assert "needs Ready" in blockers(controller) and "carrying Ready" not in blockers(controller)
    assert github.count("merge") == 0


async def test_d2b_a_failed_check_on_the_updated_head_tells_once_and_frees_the_slot(deck):
    controller, github, *_ = deck
    github.compares[PULL] = ("behind", TARGET)
    github.apply_updates = False
    await passed(deck)
    new_head = github.land_update(PULL)
    github.checks_by_sha[new_head] = {"ci": "failure"}
    await controller.scan()
    await controller.scan()
    assert controller.store.ready(WORK).pulls[PULL][0] == new_head
    assert [r[2] for r in told(controller, WORK) if "check failure" in r[2]]
    assert len(told(controller, WORK)) == 1 and slots(controller) == {}
    assert github.count("merge") == 0


async def test_d3_the_press_carries_over_to_the_decks_own_update(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    github.compares[PULL] = ("behind", TARGET)
    await passed(deck)
    await controller.scan()
    assert github.count("update") == 0  # nothing moves before the owner's press
    await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await settle_tasks()
    await controller.scan()
    new_head = github.pulls[PULL].head
    assert github.calls.count(("merge", PULL, new_head, "merge")) == 1
    assert controller.store.ready(WORK).bases[PULL] == TARGET


async def test_d5_an_accepted_or_lost_update_is_never_sent_again(deck):
    controller, github, *_ = deck
    github.apply_updates = False
    github.compares[PULL] = ("behind", TARGET)
    github.update_answers = [WriteOutcome("unknown", {"reason": "no answer from GitHub"})]
    await passed(deck)
    await controller.scan()
    await controller.scan()
    assert github.count("update") == 1
    assert blockers(controller)["updating branch"]["party"] == "deck"
    assert slots(controller) == {SLOT: WORK}
    controller.now[0] += p.UPDATE_GRACE_S + 1
    await controller.scan()
    assert blockers(controller)["base update did not land"]["party"] == "agent"
    assert slots(controller) == {} and len(told(controller, WORK)) == 1
    # A late head of the deck's own update still counts, once, even for a new controller.
    new_head = github.land_update(PULL)
    intent = p.update_intent(WORK, PULL, HEAD, controller.store.ready(WORK).seq)
    await controller.scan()
    assert not controller.store.carry_ready(WORK, 1, PULL, HEAD, new_head, intent)
    assert github.calls.count(("merge", PULL, new_head, "merge")) == 1
    assert github.count("update") == 1


async def test_d6_an_unread_or_unproven_update_asks_for_no_ready(deck):
    controller, github, *_ = deck
    github.apply_updates = False
    github.compares[PULL] = ("behind", TARGET)
    await passed(deck)
    await controller.scan()
    moved = "f" * 40
    github.pulls[PULL] = replace(github.pulls[PULL], head=moved)
    github.parents_of[moved] = None  # unreadable
    await controller.scan()
    assert "update not proven" in blockers(controller)
    assert "needs Ready" not in blockers(controller) and slots(controller) == {SLOT: WORK}
    github.pulls[PULL] = None
    for _ in range(3):  # past the slot's hour: each pass while unread renews it (#4)
        controller.now[0] += 2000
        await controller.scan()
        assert "needs Ready" not in blockers(controller) and slots(controller) == {SLOT: WORK}
    assert told(controller, WORK) == []


async def test_d7_a_new_ready_during_the_update_is_left_alone(deck):
    controller, github, *_ = deck
    github.apply_updates = False
    github.compares[PULL] = ("behind", TARGET)
    await passed(deck)
    await controller.scan()
    await ready(deck)  # the agent's own new Ready at the old head
    seq = controller.store.ready(WORK).seq
    github.land_update(PULL)
    await controller.scan()
    assert controller.store.ready(WORK).seq == seq  # nothing carried over the agent's Ready
    assert "needs Ready" in blockers(controller)


async def test_d8_a_slot_no_longer_selected_is_freed_and_a_stale_pass_changes_nothing(deck):
    controller, github, *_ = deck
    store = controller.store
    old = "release:acme/widgets:old"
    with store._tx() as c:
        c.execute(
            "INSERT INTO work_claims(name, holder, until) VALUES (?, ?, ?)", (old, WORK, 1e12)
        )
    assert not store.hold_slot(SLOT, WORK, "stale", 60, 1000.0)
    assert not store.free_slot(old, WORK, "stale", 1000.0)
    assert slots(controller) == {old: WORK}
    await passed(deck)
    await controller.scan()
    assert old not in slots(controller) and github.count("merge") == 1


async def test_d9_taking_the_slot_is_a_pass_of_its_own_and_each_merge_frees_it(deck):
    controller, github, *_ = deck
    await passed(deck, checks={"ci": "pending"})
    github.checks_by_sha[HEAD] = {"ci": "success"}
    first = p.decide(await controller.snapshot(WORK))
    # Only the take: the update-or-merge choice waits for a compare read with the slot held.
    assert p.HoldSlot(SLOT) in first.actions
    assert not [a for a in first.actions if isinstance(a, (p.MergePR, p.UpdateBranch))]
    assert first.status == "taking the release slot"
    hold(controller, SLOT, WORK)
    snap = await controller.snapshot(WORK)
    merge = next(a for a in p.decide(snap).actions if isinstance(a, p.MergePR))
    assert controller.store.claim(f"reconcile:{WORK}", "pass", 60, controller.now[0])
    await controller._merge(snap, merge, "pass")
    # Freed on the merge itself: a next pull request into this target competes again.
    assert github.count("merge") == 1 and slots(controller) == {}


async def test_d10_a_confirmed_mismatch_is_told_beside_an_unread_pull_request(deck):
    controller, github, *_ = deck
    await passed(deck, checks={"ci": "pending"})
    snap = await controller.snapshot(WORK)
    moved = replace(snap, pulls={PULL: replace(snap.pulls[PULL], head=HEAD2)})
    other = f"{REPO}#99"
    assert p.ready_covers(moved, frozenset({other}))[0] is False  # PULL was read: told
    assert p.ready_covers(moved, frozenset({PULL})) == (True, "")  # PULL unknown: waits
    # A refused carry (a newer Ready, a membership change) decides again (D7).
    refused = p.CarryReady("wc-update:none", PULL, HEAD, HEAD2, 99)
    assert await controller._run(snap, refused, "pass") is True


async def test_d11_a_malformed_parents_answer_is_unknown_as_a_whole():
    from types import SimpleNamespace

    from agentdeck.work_controller.github import GhGitHub

    def client(data):
        async def read(*_args):
            return data

        return SimpleNamespace(_read=read)

    good = {"parents": [{"sha": "a" * 40}, {"sha": "b" * 40}]}
    assert await GhGitHub.parents(client(good), REPO, "c" * 40) == ("a" * 40, "b" * 40)
    for bad in (
        {"parents": [{"sha": "a" * 40}, "b" * 40]},
        {"parents": [{"sha": "a" * 40}, {}]},
        {"parents": [{"sha": "a" * 40}, {"sha": None}]},
        {"parents": [{"sha": "a" * 40}, {"sha": "z" * 40}]},
        {"parents": [{"sha": "a" * 40}, {"sha": "A" * 40}]},
        {"parents": "a"},
        None,
    ):
        assert await GhGitHub.parents(client(bad), REPO, "c" * 40) is None


# --- a Work imported at the cutover (#5827) --------------------------------------------------

OLD_START = "work-start-0123456789abcdef0123"
CHAT = "chat-7"
LEG1 = "codex:codex:leg-1"
LEG2 = "claude_code:alt:leg-2"
MERGED_PULL = f"{REPO}#41"


def imported(deck) -> None:
    """An open Work as the import left it: its start, its chat's two legs and its pulls."""
    controller, github, *_ = deck
    store, at = controller.store, "2026-12-01T00:00:00+00:00"
    github.pulls[PULL] = p.PullFact(PULL, "OPEN", False, HEAD, "main")
    github.pulls[MERGED_PULL] = p.PullFact(MERGED_PULL, "MERGED", False, HEAD2, "main", "m" * 40)
    detail = {"session_key": LEG2, "attempt": OLD_START, "chat_id": CHAT, "migrated": True}
    detail["merged_before"] = [MERGED_PULL]
    bind(store, OLD_START, LEG1)
    with store._tx() as c:
        for position, key in enumerate([LEG1, LEG2]):
            c.execute(
                "INSERT INTO chat_legs(chat_id, position, session_key, added_at) VALUES (?,?,?,?)",
                (CHAT, position, key, at),
            )
        c.execute(
            "INSERT INTO work_lifecycle(work_id, event, at, detail) VALUES (?, 'started', ?, ?)",
            (WORK, at, json.dumps(detail)),
        )
    for pull in (PULL, MERGED_PULL):
        store.add_pull(WORK, pull, "main", LEG2, check=lambda: "")


async def test_f3_dispatch_off_reads_and_decides_then_on_asks_for_ready_once(deck, monkeypatch):
    controller, github, web, reviewer = deck
    imported(deck)
    web.chats[OLD_START] = CHAT
    github.checks_by_sha[HEAD] = {"ci": "success"}
    controller.dispatch = False
    await controller.scan()
    view = controller.view(WORK)  # decided from what it read, shown, and nothing run
    assert view["status"] == "working"
    assert ("needs Ready", WORK) in {(b["cause"], b["subject"]) for b in view["blockers"]}
    assert outbox(controller) == [] and web.starts == [] and github.calls == []
    # With every pull merged there is no Ready to ask for: the live check alone follows.
    snap = await controller.snapshot(WORK)
    done = replace(snap, pulls={k: github.pulls[MERGED_PULL] for k in snap.pulls})
    cutover = p.delivery_intent(WORK, p.CUTOVER_KIND, "ready")
    assert cutover not in [getattr(a, "attempt_id", "") for a in p.decide(done).actions]

    controller.dispatch = True
    await controller.scan()
    await controller.scan()
    sent = outbox(controller)
    assert [(i, chat) for i, chat, _ in sent] == [
        (p.delivery_intent(WORK, p.CUTOVER_KIND, "ready"), CHAT),
    ]  # a pull merged before the cutover gets no note: live check only (owner, 2026-12-19)
    assert "report Ready again" in sent[0][2] and "pre-review-done" in sent[0][2]
    message = write(ISSUE, controller.repos[REPO])
    assert sent[0][2].endswith(message.partition("\n\n")[2])  # in the rule folder's words
    assert "agentdeck bookkeep` prints" in sent[0][2]  # where its session key comes from
    assert web.starts == [] and reviewer.started == []  # the agent stays; no review yet
    assert github.count("merge") == 0
    # The continued leg gives Ready; the review follows from there, once.
    answer = await controller.ready(LEG2, {PULL: {"head": HEAD}}, "checked", chat_id=CHAT)
    assert answer["stored"] is True
    await settle_tasks()
    await controller.scan()
    assert reviewer.started == [(PULL, HEAD, FIRST)]
    assert len(outbox(controller)) == 1


# --- the helper findings on #5865 (#5827) ----------------------------------------------------


async def test_a_moved_chat_keeps_its_work(deck):
    # A usage move continues the chat as a new leg on another account (#5827).
    controller, *_ = deck
    await started(deck)
    moved, aliased = "claude_code:main:moved-1", "claude_code:main:moved-2"
    at = "2026-12-19T00:00:00+00:00"
    with sqlite3.connect(controller.store.path) as c:
        c.executemany(
            "INSERT INTO chat_legs(chat_id, position, session_key, added_at) VALUES (?,?,?,?)",
            [("c1", 0, MAIN, at), ("c1", 1, moved, at), ("c1", 2, aliased, at)],
        )
        c.execute("INSERT INTO chat_aliases(alias_chat_id, chat_id) VALUES ('c2', 'c1')")
    assert controller.store.work_of_session(moved) == WORK
    assert controller.store.work_of_session(aliased) == WORK
    assert controller.store.work_of_session("claude_code:main:stranger") is None


async def test_git_reaches_github_without_a_prompt_and_kills_its_group(monkeypatch, tmp_path):
    from agentdeck.work_controller import controller as module

    seen = {}
    killed = []

    class Hung:
        pid = 4242

        async def communicate(self):
            await asyncio.sleep(10)

        async def wait(self):
            return -9

    async def spawn(*args, **kwargs):
        seen.update(kwargs)
        return Hung()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(module, "GIT_TIMEOUT_S", 0.01)
    monkeypatch.setattr(module.os, "killpg", lambda pid, sig: killed.append(pid))
    with pytest.raises(RuntimeError, match="ran past"):
        await module._git(tmp_path, "fetch", "origin")
    assert seen["start_new_session"] and seen["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert killed == [4242]


def test_the_store_waits_for_a_lock_as_the_deck_does(deck):
    from agentdeck.sqlite_open import OPEN_LOCK_WAIT_S

    waited = deck[0].store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
    assert waited == int(OPEN_LOCK_WAIT_S * 1000)


async def test_the_services_loop_passes_over_bound_starts_on_each_token_bind():
    # #5880: the runtime's change feed says a token was bound; the follower asks the
    # Controller for the starts it recorded, and closes its subscription when stopped.
    # #5893: the job queue's changes follow the same way, to ``note_finished_tests``.
    from agentdeck.work_controller import runner

    stop = asyncio.Event()
    calls = []

    class Feed:
        closed = False

        async def wait(self, fallback_s):
            if len(calls) == 2:
                stop.set()

        def close(self):
            self.closed = True

    class Fake:
        async def note_bound_starts(self):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("one failed pass never stops the follower")
            return []

    feed = Feed()
    await runner._follow(Fake().note_bound_starts, feed, stop, 15.0)
    assert len(calls) == 3 and feed.closed


# --- New work's early start (#5868) ---------------------------------------------------------


def early(controller, tmp_path, press="p1", **extra):
    """A New work press whose agent started before its issue existed."""
    detail = {
        "early": "pending",
        "account": "claude_code:alt",
        "checkout": str(tmp_path),
        "cwd": str(tmp_path / ".worktrees" / f"new-work-{press}"),
        "branch": f"agent/new-work-{press}",
        "token": f"wc-new:{press}",
        **extra,
    }
    assert controller.store.note_new_work(press, REPO, detail)
    return detail


async def test_new_works_early_agent_is_the_works_start_and_is_told_its_issue_once(deck, tmp_path):
    controller, github, web, reviewer = deck
    jobs = with_tests(deck, tmp_path, worktree=False)
    detail = early(controller, tmp_path)
    bind(controller.store, detail["token"], MAIN)
    assert controller.store.link_new_work("p1", ISSUE) == ""
    await controller.scan()
    await controller.scan()
    # No second agent: the early one is the Work's, found by its own token.
    assert web.starts == []
    (event,) = controller.store.lifecycle(WORK)
    assert (event.event, event.detail["session_key"]) == ("started", MAIN)
    (told,) = [m for m in outbox(controller) if "Your Work's issue" in m[2]]
    assert told[1] == MAIN and f"Refs {ISSUE}" in told[2] and detail["branch"] in told[2]
    # Its pull request is made from its own branch, and its tests run in its own checkout.
    with pytest.raises(Refused, match=detail["branch"]):
        await controller.create_pull(MAIN, "agent/issue-7", "Widgets")
    await controller.create_pull(MAIN, "", "Widgets")
    await settle_tasks()
    assert ("create", REPO, detail["branch"], "main") in github.calls
    github.checks_by_sha[HEAD] = {"ci": "success"}
    Path(detail["cwd"]).mkdir(parents=True)
    await ready(deck)
    await controller.scan()
    [(_job, _command, cwd, _lane, _work)] = jobs.submitted
    assert cwd == detail["cwd"]
    assert controller.store.link_new_work("p1", ISSUE) == "this press has no open record"


async def test_new_works_early_agent_starts_its_work_at_link_or_bind_whichever_is_last(
    deck, tmp_path
):
    # #5880: bound before the link, the link is the start; linked before the bind, the bind
    # is. Either way one ``started`` row, before any Controller pass, and none twice.
    controller, github, web, _ = deck
    store = controller.store
    detail = early(controller, tmp_path)
    runtime_bind(controller, detail["token"], MAIN)
    assert started_rows(controller) == []  # no issue yet: no Work to start
    assert store.link_new_work("p1", ISSUE) == ""
    rows = started_rows(controller)
    assert len(rows) == 1 and rows[0]["session_key"] == MAIN and rows[0]["chat_id"]
    assert store.work_of_session(MAIN) == WORK
    runtime_bind(controller, detail["token"], MAIN)  # bound again
    card = f"{REPO}#8"
    other = early(controller, tmp_path, "p2")
    assert store.link_new_work("p2", card) == ""
    eight = p.work_id_of(card)
    assert store.work_of_session("claude_code:alt:p2") is None
    runtime_bind(controller, other["token"], "claude_code:alt:p2")
    assert store.work_of_session("claude_code:alt:p2") == eight
    github.issues[card] = IssueFact("open", frozenset({"agent"}))
    await controller.scan()
    assert web.starts == [] and len(started_rows(controller)) == 1
    assert [e.event for e in store.lifecycle(eight)] == ["started"]


async def test_a_link_takes_over_an_unsent_start_and_never_a_sent_one(deck, tmp_path):
    controller, github, web, _ = deck
    store = controller.store
    prepare = controller._prepare

    async def linked_meanwhile(repo, number):
        # The press's create answers while the Controller makes its own checkout.
        early(controller, tmp_path)
        assert store.link_new_work("p1", ISSUE) == ""
        return await prepare(repo, number)

    controller._prepare = linked_meanwhile
    await controller.scan()
    assert web.starts == []
    assert store.attempt(START)[1].result["token"] == "wc-new:p1"
    # The Controller's start of another issue was sent: a later link changes nothing.
    controller._prepare = prepare
    github.issues[f"{REPO}#8"] = IssueFact("open", frozenset({"agent"}))
    await controller.scan()
    eight = p.start_intent(p.work_id_of(f"{REPO}#8"))
    assert [s[0] for s in web.starts] == [eight]
    early(controller, tmp_path, "p2")
    assert "already started" in store.link_new_work("p2", f"{REPO}#8")
    assert "token" not in store.attempt(eight)[1].result


async def test_an_early_start_that_did_not_start_is_the_controllers_again(deck, tmp_path):
    controller, github, web, _ = deck
    store = controller.store
    # Refused after its link: the start goes back to new, and the Controller sends its own.
    early(controller, tmp_path)
    assert store.link_new_work("p1", ISSUE) == ""
    store.finish_new_work("p1", {"early": "none", "reason": "no account"})
    assert store.attempt(START)[1].result == {"phase": "new"}
    assert store.new_work("p1").result["reason"] == "no account"
    await controller.scan()
    assert [s[0] for s in web.starts] == [START]
    # Known not started before its link: nothing is written for it.
    card = f"{REPO}#8"
    early(controller, tmp_path, "p2")
    store.finish_new_work("p2", {"early": "none"})
    assert store.link_new_work("p2", card) == ""
    assert store.attempt(p.start_intent(p.work_id_of(card))) is None
    # One whose token a chat holds did start: it is kept.
    early(controller, tmp_path, "p3")
    assert store.link_new_work("p3", f"{REPO}#9") == ""
    bind(store, "wc-new:p3", "claude_code:alt:p3")
    store.finish_new_work("p3", {"early": "none"})
    nine = p.start_intent(p.work_id_of(f"{REPO}#9"))
    assert store.attempt(nine)[1].result["token"] == "wc-new:p3"


# --- the design review (#5943) -----------------------------------------------------------

DESIGN_URL = f"https://github.com/{REPO}/issues/7#issuecomment-901"
ASTRA = {"repository": REPO, "account": "codex:codex", "model": "gpt-6.3-astra", "effort": "low"}


async def ask_design(deck, command_id="d1", comment=DESIGN_URL):
    answer = await deck[0].design_review(MAIN, command_id, comment)
    await settle_tasks()
    return answer


async def revised(deck, command_id="d1", text="**Revised design:**\nparts and rows"):
    controller = deck[0]
    token = token_of(controller, p.design_intent(WORK, command_id))
    command = f"/claude Revised design of {ISSUE}\n{DESIGN_URL}-revised\n{text}"
    answer = await controller.review_message(token, ISSUE, command)
    await settle_tasks()
    return answer


async def test_a_design_ask_starts_one_astra_reviewer_across_repeats_and_a_crash(deck):
    from agentdeck.work_controller.store import new_token

    controller, github, web, reviewer = deck
    controller.astra = lambda repository: ASTRA
    await started(deck)
    # The ask's record is written, then the process dies before any pass: nobody started.
    intent = p.design_intent(WORK, "d1")
    detail = {"comment": DESIGN_URL, "token": new_token(intent)}
    assert controller.store.reserve(intent, WORK, "wc_design", detail)
    assert reviewer.designs == []
    # The restarted process's passes start it once; a replayed ask stores nothing more.
    await controller.scan()
    assert (await ask_design(deck))["stored"] is False
    await controller.scan()
    assert reviewer.designs == [(ISSUE, DESIGN_URL, intent, ASTRA)]
    assert reviewer.design_checkouts == [controller.repos[REPO].checkout]
    assert [s for s in web.starts if s[0] == intent] == [(intent, "codex:codex", "design")]
    row = controller.store.attempt(intent)[1]
    assert row.phase == "sent" and row.result["astra"] == ASTRA


async def test_a_design_start_sent_with_no_answer_is_never_sent_again(deck):
    controller, github, web, reviewer = deck
    # The config writes the checkout as `~/...`: the reviewer gets it as a path.
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"checkout": "~/c"})
    await started(deck)
    await ask_design(deck)
    web.bind = False
    web.answer = {"sent": True, "started": None, "why": "no answer"}
    await controller.scan()
    web.answer = None
    await controller.scan()
    await controller.scan()
    assert len(reviewer.designs) == 1
    assert reviewer.design_checkouts == [str(Path("~/c").expanduser())]
    blockers = controller.view(WORK)["blockers"]
    assert any(b["cause"] == "design review pending" and b["party"] == "reviewer" for b in blockers)


async def test_a_design_reviewer_that_never_answers_holds_the_code_review_45_minutes(deck):
    controller, github, web, reviewer = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    await ask_design(deck)
    await ready(deck)
    await controller.scan()
    assert not controller.view(WORK)["early_merge"]
    controller.now[0] += p.DESIGN_WAIT_S - 1
    await controller.scan()
    assert reviewer.started == []
    # The agent keeps no time: the deck stops waiting by itself and says so once.
    controller.now[0] += 1
    await controller.scan()
    await controller.scan()
    told = [row for row in outbox(controller) if ":design-late:" in row[0]]
    assert len(told) == 1 and "Go on with your own design" in told[0][2]
    assert reviewer.started == [(PULL, HEAD, FIRST)]
    assert len(reviewer.designs) == 1
    # A revised design that comes later still reaches the agent once.
    await revised(deck)
    await controller.scan()
    assert len([row for row in outbox(controller) if ":revised-design:" in row[0]]) == 1


async def test_the_revised_design_reaches_the_agent_once_and_lets_the_code_review_start(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ask_design(deck)
    await controller.scan()
    await ready(deck)
    await controller.scan()
    assert reviewer.started == []  # the code review waits for the revised design
    # The design reviewer's token speaks only for its revised design, not a code verdict.
    token = token_of(controller, p.design_intent(WORK, "d1"))
    hint = await controller.review_message(token, ISSUE, f"/reviewed pass {HEAD}")
    assert hint["received"] == "note" and "Revised design of" in hint["hint"]
    with pytest.raises(Refused, match="not this review's own"):
        await controller.review_message(
            p.design_intent(WORK, "d1"), ISSUE, f"/claude Revised design of {ISSUE}\nx"
        )
    assert (await revised(deck))["received"] == "revised design"
    assert (await revised(deck))["again"] is True
    with pytest.raises(Refused, match="already has its revised design"):
        await revised(deck, text="another")
    await controller.scan()
    await controller.scan()
    told = [row for row in outbox(controller) if ":revised-design:" in row[0]]
    assert len(told) == 1 and told[0][1] == MAIN and "parts and rows" in told[0][2]
    assert reviewer.started == [(PULL, HEAD, FIRST)]
    with pytest.raises(Refused, match="had its design review"):
        await ask_design(deck, "d2")


async def test_a_posted_design_starts_its_review_once_without_an_ask(deck):
    from types import SimpleNamespace

    from agentdeck.work_controller.runner import _deliveries

    controller, github, web, reviewer = deck
    controller.astra = lambda repository: ASTRA
    number = int(ISSUE.rpartition("#")[2])

    class Tailer:
        def __init__(self, *bodies, action="created"):
            self.rows = [
                SimpleNamespace(
                    stream=REPO,
                    event="issue_comment",
                    payload={
                        "action": action,
                        "issue": {"number": number},
                        "comment": {"id": 900 + i, "html_url": f"{DESIGN_URL}{i}", "body": b},
                    },
                )
                for i, b in enumerate(bodies)
            ]

        def read(self):
            return self.rows

        async def commit_off_loop(self):
            pass

    # Before the Work started, an edit, and other comments ask for nothing.
    await _deliveries(controller, Tailer("**Design:**\nrows"))
    await started(deck)
    await _deliveries(controller, Tailer("**Design:**\nrows", action="edited"))
    await _deliveries(controller, Tailer("plain", "**Revised design:**\nx"))
    await controller.scan()
    assert reviewer.designs == []
    # The first design starts one reviewer; a replay and a later design start none.
    await _deliveries(controller, Tailer("  **Design:**\nrows"))
    await settle_tasks()
    await _deliveries(controller, Tailer("**Design:**\nrows", "**Design:**\nmore"))
    await settle_tasks()
    await controller.scan()
    intent = p.design_intent(WORK, "c900")
    assert reviewer.designs == [(ISSUE, f"{DESIGN_URL}0", intent, ASTRA)]


async def test_no_design_ask_means_no_design_review_and_no_wait(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    await ready(deck)
    await controller.scan()
    assert reviewer.designs == [] and reviewer.started == [(PULL, HEAD, FIRST)]
    blockers = controller.view(WORK)["blockers"]
    assert not any(b["cause"] == "design review pending" for b in blockers)


async def test_a_design_review_that_cannot_start_is_told_once_and_holds_nothing(deck):
    controller, github, web, reviewer = deck
    await with_pull(deck)
    with pytest.raises(Refused, match="by its URL"):
        await ask_design(deck, comment="https://github.com/other/repo/issues/7#issuecomment-1")
    reviewer.design_error = RuntimeError("no Codex account can start")
    await ask_design(deck)
    await ready(deck)
    await controller.scan()
    await controller.scan()
    told = [row for row in outbox(controller) if ":design-refused:" in row[0]]
    assert len(told) == 1 and "no Codex account can start" in told[0][2]
    assert reviewer.started == [(PULL, HEAD, FIRST)]


async def test_a_newer_design_ask_replaces_one_with_no_revised_design(deck):
    controller, github, web, reviewer = deck
    await started(deck)
    await ask_design(deck, "d1")
    await controller.scan()
    await ask_design(deck, "d2")
    await controller.scan()
    assert [d[2] for d in reviewer.designs] == [
        p.design_intent(WORK, "d1"),
        p.design_intent(WORK, "d2"),
    ]
    assert (await revised(deck, "d2"))["received"] == "revised design"


async def test_only_confirmed_merges_survive_a_failed_scan(monkeypatch, caplog):
    from agentdeck import gh_cli
    from agentdeck.work_controller.github import GhGitHub

    data = {"state": "open", "base": {"ref": "main"}, "head": {"sha": HEAD}}
    error = (1, b"", b"gh: rate limit exceeded (HTTP 403) private")
    answers = iter(
        [
            (0, json.dumps(data).encode(), b""),
            error,
            (0, json.dumps(dict(data, state="closed")).encode(), b""),
            (
                0,
                json.dumps(
                    dict(
                        data,
                        state="closed",
                        merged_at="2026-12-20T04:41:36Z",
                        merge_commit_sha="c" * 40,
                    )
                ).encode(),
                b"",
            ),
            error,
        ]
    )

    async def run(args, **kwargs):
        return next(answers)

    monkeypatch.setattr(gh_cli, "run_once", run)
    gh = GhGitHub()
    assert (await gh.pull(PULL)).state == "OPEN"
    assert await gh.pull(PULL) is None
    assert "HTTP 403 (rate limit)" in caplog.text and "private" not in caplog.text
    assert (await gh.pull(PULL)).state == "CLOSED"
    merged = await gh.pull(PULL)
    assert merged.state == "MERGED" and merged.merge_sha == "c" * 40
    assert await gh.pull(PULL) == merged
    assert await gh.pull(PULL2) is None


async def test_question_sync_on_scan_and_issue_hint_only_for_our_started_work(deck):
    controller, github, web, _ = deck
    await started(deck)
    seen = []

    async def sync(snapshot):
        seen.append(snapshot.main_session)

    from agentdeck.work_controller import runner

    web.sync_questions = sync
    controller.questions_enabled = True
    await runner.call(controller, "questions_changed", {"session_key": MAIN})
    assert not controller._waking
    # #5989: off unless the repository says so, but a copy already posted is still tidied.
    await controller.scan()
    await controller.note_issue(ISSUE)
    assert seen == []
    controller.store.reserve("mirror:old", WORK, "question-mirror", {"id": "old"})
    await controller.scan()
    assert seen == [MAIN]
    controller.store._conn.execute("DELETE FROM work_actions WHERE action_id = 'mirror:old'")
    seen.clear()
    filed = replace(github.issues[ISSUE], on_board=True)
    github.issues[ISSUE] = filed
    await controller.scan()
    assert seen == []
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"copy_questions": True})
    # #7050: nor for an issue not filed on the board.
    github.issues[ISSUE] = replace(filed, on_board=False)
    await controller.note_issue(ISSUE)
    assert seen == []
    github.issues[ISSUE] = filed
    await runner.call(controller, "questions_changed", {"session_key": "unrelated"})
    assert not controller._waking
    await runner.call(
        controller,
        "questions_changed",
        {"session_key": "claude_code:alt:next-leg", "chat_id": MAIN},
    )
    await settle_tasks()
    assert seen == [MAIN]
    seen.clear()
    # With no hint, the scan still repairs the copy.
    await controller.scan()
    await controller.note_issue(ISSUE)
    assert seen == [MAIN] * 2
    controller.dispatch = False
    await controller.scan()
    controller.dispatch = True
    github.issues[ISSUE] = replace(github.issues[ISSUE], assignee=None)
    await controller.note_issue(ISSUE)
    del github.issues[ISSUE]
    await controller.scan()
    assert len(seen) == 2


@pytest.mark.parametrize("manual,big", [(True, False), (False, False), (False, True)])
async def test_standin_requires_fresh_ready_and_a_press_only_where_due(deck, manual, big):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": manual})
    await with_pull(deck)
    store = controller.store
    assert store.reserve("wc-standin:reply", WORK, "wc_standin", {"big": big})
    # A big choice that never reached the agent asks for nothing.
    assert store.reserve("wc-standin:lost", WORK, "wc_standin", {"big": True})
    store.settle("wc-standin:lost", "failed", {})
    await passed(deck)
    await controller.scan()
    seq = store.ready(WORK).seq
    assert not github.count("merge")
    with pytest.raises(Refused):
        store.press_merge(WORK, seq, offered=True)
    store.settle("wc-standin:reply", "done", {"ready_floor": seq})
    await controller.scan()
    assert not github.count("merge")
    await ready(deck)
    await controller.scan()
    fresh = store.ready(WORK).seq
    assert fresh > seq
    if not manual and not big:  # The project merges by itself, and so does a small answer.
        assert github.count("merge") == 1
        return
    assert not github.count("merge")
    assert controller.view(WORK)["blockers"][0]["cause"] == "needs Merge press"
    store.press_merge(WORK, fresh, offered=True)
    assert store.reserve("wc-standin:fix", WORK, "wc_standin", {})
    store.settle("wc-standin:fix", "done", {"ready_floor": fresh})
    await controller.scan()
    assert not github.count("merge")
    await ready(deck)
    await controller.scan()
    assert not github.count("merge")
    github.compares[PULL] = ("behind", TARGET)
    await controller.press_merge(WORK, store.ready(WORK).seq)
    await controller.scan()
    assert github.count("update") == 1
    await controller.scan()
    assert github.count("merge") == 1


def standin_answer(controller, name, floor, *, big=False):
    """A stand-in answer delivered while Ready ``floor`` was the latest; None is uncertain."""
    intent = f"wc-standin:auto:helper:{name}"
    assert controller.store.reserve(intent, WORK, "wc_standin", {"big": big})
    if floor is not None:
        controller.store.settle(intent, "done", {"ready_floor": floor})


@pytest.mark.parametrize(
    "case,offered",
    [
        ("older", True),
        ("failed", True),
        ("newer", False),
        ("one newer", False),
        ("uncertain", False),
        ("no reviewer", False),
    ],
)
async def test_early_merge_is_offered_when_every_standin_answer_is_older(deck, case, offered):
    # #6833: one old answer hid "Merge when ready" for good.
    controller, github, web, _ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    github.checks_by_sha[HEAD] = {"ci": "pending"}
    for name in () if case == "newer" else ("a", "b"):
        standin_answer(controller, name, 0)
    web.bind = case != "no reviewer"
    await ready(deck)
    seq = controller.store.ready(WORK).seq
    if case == "failed":
        controller.store.reserve("wc-standin:lost", WORK, "wc_standin", {"big": True})
        controller.store.settle("wc-standin:lost", "failed", {})
    elif case in ("newer", "one newer"):
        standin_answer(controller, "c", seq)
    elif case == "uncertain":
        standin_answer(controller, "c", None)
    await controller.scan()
    assert controller.view(WORK)["early_merge"] is offered
    if not offered:
        with pytest.raises(Refused):
            await controller.press_merge(WORK, seq)
        if case in ("newer", "one newer"):
            await ready(deck)
            await controller.scan()
            assert controller.view(WORK)["early_merge"]
        return
    assert not (await controller.press_merge(WORK, seq))["already"]
    await controller.scan()
    assert not github.count("merge")
    github.checks_by_sha[HEAD] = {"ci": "success"}
    await controller.scan()
    assert not github.count("merge")
    await verdict(deck, "pass", body="")
    await controller.scan()
    assert github.count("merge") == 1


@pytest.mark.parametrize("pressed", [True, False])
async def test_an_older_big_answer_is_pressed_early_where_merging_is_automatic(deck, pressed):
    controller, github, *_ = deck
    await with_pull(deck)
    standin_answer(controller, "a", 0, big=True)
    await ready(deck)
    await controller.scan()
    assert controller.view(WORK)["early_merge"]
    if pressed:
        await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await controller.scan()
    assert not github.count("merge")
    await verdict(deck, "pass", body="")
    await controller.scan()
    assert github.count("merge") == (1 if pressed else 0)


async def test_a_standin_answer_after_an_early_press_needs_a_new_ready_and_press(deck):
    controller, github, *_ = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": True})
    await with_pull(deck)
    standin_answer(controller, "a", 0)
    await ready(deck)
    await controller.scan()
    seq = controller.store.ready(WORK).seq
    await controller.press_merge(WORK, seq)
    standin_answer(controller, "b", seq)
    await verdict(deck, "pass", body="")
    await controller.scan()
    assert not github.count("merge") and "stand-in reply" in blockers(controller)
    await ready(deck)
    await controller.scan()
    assert not github.count("merge") and list(blockers(controller)) == ["needs Merge press"]
    await controller.press_merge(WORK, controller.store.ready(WORK).seq)
    await controller.scan()
    assert github.count("merge") == 1


@pytest.mark.parametrize("mode", ["uncertain", "late", "merge_press", "review_only"])
async def test_standin_opt_out_keeps_destination_rules(deck, mode):
    controller, github, *_ = deck
    store = controller.store
    manual = mode in ("merge_press", "review_only")
    controller.repos[REPO] = controller.repos[REPO].model_copy(
        update={
            "standin_hold": False,
            "merge_press": mode == "merge_press",
            "review_only": mode == "review_only",
        }
    )
    await with_pull(deck)
    assert store.reserve("wc-standin:reply", WORK, "wc_standin", {"big": True})
    await ready(deck)
    await controller.scan()
    assert not github.count("merge")
    if mode != "uncertain":
        store.settle("wc-standin:reply", "done", {"ready_floor": store.ready(WORK).seq})
    github.checks_by_sha[HEAD] = {"ci": "failure"}
    await verdict(deck, "pass", body="")
    await controller.scan()
    assert not github.count("merge")
    github.checks_by_sha[HEAD] = {"ci": "success"}
    await controller.scan()
    if manual:
        assert [b["cause"] for b in controller.view(WORK)["blockers"]] == ["needs Merge press"]
        github.compares[PULL] = ("behind", TARGET)
        await controller.press_merge(WORK, store.ready(WORK).seq)
        await controller.scan()
        assert github.count("update") == 1
        await controller.scan()
    assert github.count("merge") == 1


async def test_standin_hold_follows_issue_on_mixed_targets(deck):
    controller, github, *_ = deck
    await with_pull(deck)
    other = "acme/tools"
    second = f"{other}#99"
    controller.repos[other] = WorkControllerRepository(
        repository=other, merge_press=True, standin_hold=True, required_checks=["ci"]
    )
    github.pulls[second] = replace(github.pulls[PULL], pull=second, head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "success"}
    await controller.attach_pull(MAIN, second)
    await settle_tasks()
    assert controller.store.reserve("wc-standin:reply", WORK, "wc_standin", {"big": True})
    await controller.ready(MAIN, {PULL: {"head": HEAD}, second: {"head": HEAD2}})
    await settle_tasks()
    controller.repos[REPO].standin_hold = False
    await controller.scan()
    assert controller.view(WORK)["early_merge"]
    controller.repos[REPO].standin_hold = True
    controller.repos[other].standin_hold = False
    await controller.scan()
    assert not controller.view(WORK)["early_merge"]
    assert "stand-in delivery uncertain" in blockers(controller)


# --- what the answer to a Ready says comes next (#6438) ----------------------------------------


@pytest.mark.parametrize("press", [True, False])
async def test_a_ready_says_what_the_work_waits_for_now(deck, press):
    controller, github, _, reviewer = deck
    controller.repos[REPO] = controller.repos[REPO].model_copy(update={"merge_press": press})
    await with_pull(deck)
    github.checks_by_sha[HEAD] = {"ci": "success"}
    first = (await ready(deck))["next"]
    after = " After that it waits for the owner's Merge press." if press else ""
    assert first == f"The Work now waits for the review of {PULL}.{after}"
    assert (await ready(deck))["next"] == first  # its review still runs
    await verdict(deck, "changes-needed", body="fix it")
    await controller.scan()

    # The fix is pushed and its check still runs: no second review, then the press.
    github.pulls[PULL] = replace(github.pulls[PULL], head=HEAD2)
    github.checks_by_sha[HEAD2] = {"ci": "pending"}
    said = (await ready(deck, HEAD2))["next"]
    assert said == (
        "No new review starts by itself. The Work now waits for check pending"
        f" ({PULL}:ci), wait for CI.{after}"
    )
    github.checks_by_sha[HEAD2] = {"ci": "failure"}
    assert "waits for you: check failure" in (await ready(deck, HEAD2))["next"]

    github.checks_by_sha[HEAD2] = {"ci": "success"}
    said = (await ready(deck, HEAD2))["next"]
    assert said.startswith("No new review starts by itself. ")
    assert ("owner's Merge press: tell the owner it is their turn" in said) is press
    assert ("the deck merges it by itself" in said) is not press
    assert len(reviewer.started) == 1


@pytest.mark.parametrize("why", ["error", "slow", "unread", "checks unread"])
async def test_a_ready_counts_when_what_comes_next_is_unread(deck, monkeypatch, why):
    from agentdeck.work_controller import controller as module

    controller, github, *_ = deck
    await with_pull(deck)
    monkeypatch.setattr(module, "AFTER_READY_S", 0.01)
    snapshot = controller.snapshot

    async def broken(work_id):
        if why == "error":
            raise OSError("down")
        if why == "slow":
            await asyncio.sleep(5)
        if why == "checks unread":
            return replace(await snapshot(work_id), checks={PULL: None})
        return replace(await snapshot(work_id), pulls={PULL: None})

    monkeypatch.setattr(controller, "_wake", lambda work_id: None)
    monkeypatch.setattr(controller, "snapshot", broken)
    assert await controller.ready(MAIN, {PULL: {"head": HEAD}}) == {
        "stored": True,
        "work_id": WORK,
    }
    assert controller.store.ready(WORK).pulls[PULL][0] == HEAD
