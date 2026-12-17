"""The deck starts a project's Work itself (#2895 step 5b, ADR 0008 D2).

The router turns the ownership label landing on an issue no chat owns into one start, and
``start_work_agent`` starts one Claude chat with the ``work`` role at most once per Work.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_work_router import comment, deliver

from agentdeck import work_claims, work_signals, work_start
from agentdeck.epic_branch import EpicBase
from agentdeck.inject import InjectResult
from agentdeck.poller_ops import work_accounts, work_start_labels
from agentdeck.webhook_tailer import WebhookTailer
from agentdeck.work import WorkRef
from agentdeck.work_router import HANDED_OVER, WorkRouterService
from agentdeck.work_signals import start_unless_blocked
from agentdeck.work_start import start_action_id, start_work_agent

ISSUE = "eerovil/agentdeck"
#: The real one: every test here but its own sees the ``announced`` fake (#3109).
ANNOUNCE_START = work_signals.announce_start


def labelled(
    root,
    delivery: str,
    *,
    label="agent",
    number=7,
    state="open",
    on_pull=False,
    labels=(),
    action="labeled",
    assignee="",
):
    issue = {
        "number": number,
        "state": state,
        "labels": [{"name": name} for name in labels],
        "assignee": {"login": assignee} if assignee else None,
    }
    if on_pull:
        issue["pull_request"] = {"url": "x"}
    deliver(
        root,
        event="issues",
        delivery=delivery,
        action=action,
        issue=issue,
        label={"name": label},
        sender={"login": "eerovil", "type": "User"},
    )


def coworkers_deck(repository: str, assignee: str) -> bool:
    """The rule on a deck whose person is ``eerovil`` and that leaves unassigned issues."""
    return work_claims.mine(assignee, person="eerovil", takes_unassigned=False)


async def route(root, *, owners=None, switched=True, labels=None, **kwargs):
    service, started = router(root, owners=owners, switched=switched, labels=labels, **kwargs)
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    tailer.commit()
    return started


def router(root, *, owners=None, switched=True, labels=None, **kwargs):
    started: list[tuple[str, int]] = []

    async def start_work(repository: str, number: int, **kwargs) -> str:
        started.append((repository, number))
        if labels is not None:
            labels.append(kwargs["labels"])
        return "started"

    async def start_review(pull, work):  # pragma: no cover - no review in these cases
        return None

    service = WorkRouterService(
        root,
        switched=lambda repository: switched,
        owner_of_issue=lambda repository, number: (owners or {}).get((repository, number)),
        owner_of_pull=lambda repository, number: None,
        schedule=kwargs.pop("schedule", lambda message: message),
        start_review=start_review,
        own_logins=frozenset(),
        start_work=start_work,
        start_labels=lambda repository: ("Agent",) if repository == ISSUE else (),
        **kwargs,
    )
    return service, started


@pytest.fixture
def root(tmp_path):
    return tmp_path / "github-webhooks"


async def test_the_ownership_label_on_an_unowned_issue_starts_its_work(root):
    """#3134: with the issue's labels, so a spec-only issue's agent writes the spec."""
    labelled(root, "d1", labels=("agent", "spec-only"))
    seen: list = []
    assert await route(root, labels=seen) == [(ISSUE, 7)]
    assert seen == [["agent", "spec-only"]]


@pytest.mark.parametrize(
    ("blockers", "outcome"),
    [
        (["acme/x#5"], "waits on a blocker"),
        ([], "started"),
        # Unread: held too, and tried again (#4216 review).
        (None, "blockers unread"),
        (RuntimeError("gh is down"), "blockers unread"),
    ],
)
async def test_a_work_with_an_open_or_unread_blocker_is_not_started(blockers, outcome):
    """#4216: the owner expected a labelled issue to wait for its blockers; every start the
    deck makes by itself asks ``start_unless_blocked`` first."""
    asked = []

    async def read(repository, number):
        if isinstance(blockers, Exception):
            raise blockers
        return blockers

    async def runtime(repository, number, **kwargs):
        asked.append((repository, number, kwargs))
        return "started"

    answer = await start_unless_blocked(runtime, ISSUE, 7, blockers=read, labels=["agent"])
    assert answer == outcome
    assert asked == ([(ISSUE, 7, {"labels": ["agent"]})] if outcome == "started" else [])


async def test_a_deployed_blocker_is_done_and_an_unread_set_blocks(monkeypatch):
    """#4384: a blocker whose Work is deployed and waits for a try counts as done for every
    start the deck makes and the Start button; an unread set keeps every blocker blocking."""
    rows = [
        {"repository": "Acme/X", "number": 5, "state": "open"},
        {"repository": "acme/x", "number": 6, "state": "closed"},
    ]

    async def read(repository, number, kind):
        assert kind == "blocked_by"
        return rows

    monkeypatch.setattr(work_signals, "read_dependencies", read)
    deployed = lambda: {"github_issue:acme/x#5"}  # noqa: E731

    def unread():
        raise OSError("database is locked")

    # The id ``blocker_done`` builds is a Work's own (it spells it out, #4384).
    assert work_signals.blocker_done(rows[0], {WorkRef("Acme/X", 5).work_id})
    assert await work_signals.open_blockers("acme/x", 7) == ["Acme/X#5"]
    assert await work_signals.open_blockers("acme/x", 7, deployed=deployed) == []
    assert await work_signals.open_blockers("acme/x", 7, deployed=unread) == ["Acme/X#5"]
    assert await work_signals.open_blockers("acme/x", 7, deployed=lambda: ()) == ["Acme/X#5"]
    asked = []

    async def runtime(repository, number, **kwargs):
        asked.append(number)
        return "started"

    blockers = lambda repository, number: work_signals.open_blockers(  # noqa: E731
        repository, number, deployed=deployed
    )
    assert await start_unless_blocked(runtime, "acme/x", 7, blockers=blockers) == "started"
    blockers = lambda repository, number: work_signals.open_blockers(  # noqa: E731
        repository, number, deployed=unread
    )
    assert await start_unless_blocked(runtime, "acme/x", 7, blockers=blockers) == (
        "waits on a blocker"
    )
    assert asked == [7]


async def test_the_start_names_each_open_blockers_merged_pull_request(monkeypatch, tmp_path):
    """#4398: a Work started while a blocker is open, because the blocker's pull request
    merged, is told which merge and to build on that pull request's own repository and
    branch, which need not be its own; nothing is said with none, or when unread."""
    from agentdeck.db import Db

    db = Db(tmp_path / "control.db")
    app = SimpleNamespace(state=SimpleNamespace(control_db=db))
    rows = [
        {"repository": "Acme/Issues", "number": 2, "state": "open"},
        {"repository": "acme/issues", "number": 3, "state": "closed"},
        {"repository": "acme/issues", "number": 4, "state": "open"},
    ]

    async def read(repository, number, kind):
        assert (repository, number, kind) == ("acme/issues", 8, "blocked_by")
        if rows is None:
            raise RuntimeError("gh is down")
        return rows

    monkeypatch.setattr(work_signals, "read_dependencies", read)
    assert await work_start._merged_blockers_text(app, "acme/issues", 8) == ""
    assert db.note_merged_pull("github_issue:acme/issues#2", "acme/robot#68", "main")
    # A closed blocker's merge is not news: it counts as done by its close.
    assert db.note_merged_pull("github_issue:acme/issues#3", "acme/robot#60", "main")
    assert await work_start._merged_blockers_text(app, "acme/issues", 8) == (
        "Its blocker Acme/Issues#2 is still open, but its pull request acme/robot#68 merged "
        "into `main`: fetch acme/robot (`git fetch origin`) and build on its `origin/main`."
    )
    rows = None
    assert await work_start._merged_blockers_text(app, "acme/issues", 8) == ""


async def test_a_retry_after_a_refusal_waits_on_a_blocker_added_since(root):
    """#4216 review: the first start was refused, a blocker was added before the retry, and
    the retry must not start the agent; it is dropped, as the last blocker closing starts it.
    An unread list keeps the retry instead."""
    blockers: list = [[]]
    answers = iter(["refused: busy", "started"])
    asked = []

    async def read(repository, number):
        return blockers[0]

    async def runtime(repository, number, **kwargs):
        asked.append(number)
        return next(answers)

    service, _ = router(root)
    service._start_work = lambda repository, number, **kwargs: start_unless_blocked(
        runtime, repository, number, blockers=read, **kwargs
    )
    labelled(root, "d1", labels=("agent",))
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    key = f"start:github_issue:{ISSUE}#7"
    assert asked == [7] and key in service.pending.entries

    blockers[0] = None
    await service._retry_start(key, service.pending.entries[key])
    assert asked == [7] and key in service.pending.entries

    blockers[0] = ["eerovil/agentdeck#5"]
    await service._retry_start(key, service.pending.entries[key])
    assert asked == [7] and key not in service.pending.entries


@pytest.mark.parametrize(
    "kwargs",
    [{"label": "bug"}, {"state": "closed"}, {"on_pull": True}],
    ids=["another label", "closed issue", "pull request"],
)
async def test_only_the_ownership_label_on_an_open_issue_starts_anything(root, kwargs):
    labelled(root, "d1", **kwargs)
    assert await route(root) == []


@pytest.mark.parametrize(
    ("assignee", "person", "takes_unassigned", "mine"),
    [
        ("coworker", "", False, True),  # no person named: as before #3731
        ("", "eerovil", True, True),
        ("", "eerovil", False, False),
        ("EeroVil", "eerovil", False, True),
        ("coworker", "eerovil", True, False),
    ],
)
def test_whose_issue_it_is(assignee, person, takes_unassigned, mine):
    assert work_claims.mine(assignee, person=person, takes_unassigned=takes_unassigned) is mine


@pytest.mark.parametrize(
    ("assignee", "action", "started"),
    [
        ("Eerovil", "labeled", True),
        ("", "labeled", False),
        ("coworker", "labeled", False),
        ("eerovil", "assigned", True),
        ("coworker", "assigned", False),
        ("", "unassigned", False),
    ],
)
async def test_only_an_issue_assigned_to_this_decks_person_starts_here(
    root, assignee, action, started
):
    """#3731: two decks on one repository; the issue's first assignee says which one works it.
    An assignment to this deck's person starts an issue that already carries the label."""
    labelled(root, "d1", labels=("agent",), action=action, assignee=assignee)
    assert await route(root, mine=coworkers_deck) == ([(ISSUE, 7)] if started else [])


async def test_an_assignment_waits_while_the_deck_files_in_its_repository(root):
    """#3731 review: a New work filed with its assignee sends an assignment delivery, which
    must wait for the filing like the label's (#3590), not start a second agent."""
    service, started = router(root, mine=coworkers_deck)
    labelled(root, "d1", labels=("agent",), action="assigned", assignee="eerovil")
    tailer = WebhookTailer(root, consumer="work-router")

    with service.filing(ISSUE):
        await service.apply(list(tailer.deliveries()))

    assert started == []
    assert service.pending.entries[f"start:github_issue:{ISSUE}#7"]["assignee"] == "eerovil"


async def test_a_retried_start_rechecks_whose_issue_it_is(root):
    """#3731: a start kept for its retry is not made once the issue went to another deck."""
    service, started = router(root, mine=coworkers_deck)
    key = f"start:github_issue:{ISSUE}#7"
    fields = {"kind": "start", "repository": ISSUE, "number": 7, "labels": ["agent"]}
    service.pending.put(key, {**fields, "assignee": "coworker"}, 0.0)
    await service._retry_start(key, service.pending.entries[key])
    assert started == []
    assert key not in service.pending.entries
    service.pending.put(key, {**fields, "assignee": "eerovil"}, 0.0)
    await service._retry_start(key, service.pending.entries[key])
    assert started == [(ISSUE, 7)]


async def test_a_reassigned_work_stops_its_chat_once_and_hears_when_it_comes_back(root):
    """#3731: the deck that loses an issue interrupts its agent and says who has it; a
    replayed or second assignment to someone else does neither again, and a person's
    ``/claude`` meant for the deck that took it over reaches no chat here."""
    sent: list = []
    interrupted: list = []

    async def interrupt(chat_id):
        interrupted.append(chat_id)
        return True

    async def authorized(repository, login, association):
        return True

    ports = {
        "owners": {(ISSUE, 7): ("chat-1", "eerovil/agentdeck#7")},
        "mine": coworkers_deck,
        "interrupt": interrupt,
        "schedule": sent.append,
        "authorized": authorized,
    }
    labelled(root, "d1", labels=("agent",), action="assigned", assignee="coworker")
    labelled(root, "d2", labels=("agent",), action="assigned", assignee="someone")
    comment(root, "d3", comment_id=101)
    assert await route(root, **ports) == []
    assert interrupted == ["chat-1"]
    assert [message.chat_id for message in sent] == ["chat-1"]
    assert "reassigned to @coworker" in sent[0].text

    labelled(root, "d4", labels=("agent",), action="assigned", assignee="eerovil")
    comment(root, "d5", comment_id=102)
    await route(root, **ports)
    assert interrupted == ["chat-1"]
    assert len(sent) == 3 and "yours again" in sent[1].text
    assert "please also fix X" in sent[2].text


@pytest.mark.parametrize(
    ("login", "handed_over", "warned"),
    [
        ("their-deck[bot]", False, True),
        ("our-deck[bot]", False, False),
        ("their-deck[bot]", True, False),  # this deck handed the issue over on purpose
    ],
)
async def test_another_decks_start_comment_warns_the_works_chat(root, login, handed_over, warned):
    """#3731: another deck says it started an agent on an issue this deck works."""
    sent: list = []
    deliver(
        root,
        event="issue_comment",
        delivery="d1",
        action="created",
        sender={"login": login, "type": "Bot"},
        issue={"number": 7},
        comment={
            "id": 5,
            "user": {"login": login, "type": "Bot"},
            "body": work_signals.start_comment(action_id="work-start-x"),
        },
    )
    service, _ = router(
        root,
        owners={(ISSUE, 7): ("chat-1", "eerovil/agentdeck#7")},
        schedule=sent.append,
    )
    service._own_logins = frozenset({"our-deck[bot]"})
    if handed_over:
        service.handed_over.add(f"{HANDED_OVER}github_issue:eerovil/agentdeck#7")
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    assert [f"@{login}" in message.text for message in sent] == ([True] if warned else [])


async def test_an_issue_a_chat_already_owns_is_not_started_again(root):
    labelled(root, "d1")
    assert await route(root, owners={(ISSUE, 7): ("chat-1", "")}) == []


async def test_a_repository_no_project_declares_starts_nothing(root):
    labelled(root, "d1")
    assert await route(root, switched=False) == []


async def test_an_issue_the_deck_filed_starts_its_work_without_the_webhook(root):
    """GitHub held the new issue's delivery back for minutes (#3371)."""
    owners: dict = {}
    seen: list = []
    service, started = router(root, owners=owners, labels=seen)
    assert service.note_filed("Eerovil/AgentDeck", 7, ["agent", "spec-only"]) is True
    await asyncio.gather(*service._checks)
    assert started == [(ISSUE, 7)]
    assert seen == [["agent", "spec-only"]]

    # GitHub's own delivery, once it comes, finds the chat the start made.
    owners[(ISSUE, 7)] = ("chat-1", "")
    labelled(root, "d1")
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    assert started == [(ISSUE, 7)]

    assert service.note_filed(ISSUE, 8, ["bug"]) is False
    assert service.note_filed("eerovil/other", 8, ["agent"]) is False
    unswitched, _ = router(root, switched=False)
    assert unswitched.note_filed(ISSUE, 8, ["agent"]) is False
    assert unswitched.starts_on(ISSUE, ["agent"]) == ""


async def test_an_issue_the_deck_filed_starts_here_only_when_its_assignee_is_this_decks(root):
    """#4455: the filed delivery carries the assignee; one filed to nobody, on a deck that
    leaves those to another, starts nothing and says so."""
    service, started = router(root, mine=coworkers_deck)
    assert service.note_filed(ISSUE, 7, ["agent"]) is False
    assert service.note_filed(ISSUE, 8, ["agent"], assignee="someone") is False
    assert service.note_filed(ISSUE, 9, ["agent"], assignee="EeroVil") is True
    await asyncio.gather(*service._checks)
    assert started == [(ISSUE, 9)]


async def test_a_label_delivery_waits_while_the_deck_files_in_its_repository(root):
    """#3590: the deck's early agent may be this very issue's; the router retries later."""
    service, started = router(root)
    assert service.starts_on(ISSUE, ["spec-only", "AGENT"]) == "AGENT"
    labelled(root, "d1")
    tailer = WebhookTailer(root, consumer="work-router")

    with service.filing("Eerovil/AgentDeck"):
        await service.apply(list(tailer.deliveries()))

    assert started == []
    assert f"start:github_issue:{ISSUE}#7" in service.pending.entries
    assert service._filing == {}


# --- the start itself ---


class FakeDb:
    def __init__(self) -> None:
        self.actions: dict[str, tuple[str, str]] = {}
        self.settled: dict[str, tuple[str, str]] = {}
        self.side_chats: dict[str, str] = {}

    def planned_resets(self):
        return {}

    def reserve_work_action(self, action_id, work_id, action):
        if action_id in self.actions:
            return False
        self.actions[action_id] = (work_id, action)
        return True

    def settle_work_action(self, action_id, outcome, result=""):
        self.settled[action_id] = (outcome, result)

    def work_action(self, action_id):
        if action_id in self.actions:
            return SimpleNamespace(result=self.settled.get(action_id, ("", ""))[1])
        return None

    def release_failed_work_action(self, action_id):
        if self.settled.get(action_id, ("",))[0] == "failed":
            self.actions.pop(action_id, None)
            self.settled.pop(action_id, None)

    def work_start_choice(self, work_id):
        return getattr(self, "choices", {}).get(work_id)

    def record_work_start_choice(self, work_id, choice):
        self.choices = {**getattr(self, "choices", {}), work_id: choice}
        return True

    def work_agent_chat(self, work_id):
        return getattr(self, "agent_chats", {}).get(work_id)

    def record_work_side_chat(self, action_id, work_id, pulls):
        self.side_chats[action_id] = work_id
        return True

    def delete_work_side_chat(self, action_id):
        self.side_chats.pop(action_id, None)

    def claim_start_spare(self, action_id, token, worker_key):
        self.spare_claims = {**getattr(self, "spare_claims", {}), action_id: (token, worker_key)}
        return token, worker_key

    def forget_start_spare_claim(self, action_id):
        getattr(self, "spare_claims", {}).pop(action_id, None)

    def load_manual_new_chat_cwd(self):
        return ""

    def load_account_new_chat_defaults(self, account_key):
        return getattr(self, "defaults", {}).get(account_key, {})


class FakeInjector:
    def __init__(self, result: InjectResult, answer: InjectResult | None = None) -> None:
        self.result = result
        # What the background spawn answered; ``None`` is unknown (still running, raised).
        self.answer = answer if answer is not None or not result.accepted else result
        self.calls: list[dict] = []
        self.waited: list[str] = []

    async def wait_for_new_start(self, account_key, timeout):
        self.waited.append(account_key)

    async def start_new(self, account, provider, cwd, message, **kwargs):
        self.calls.append({"account": account.key, "cwd": cwd, "message": message, **kwargs})
        return self.result

    def new_start_answer(self, account_key):
        async def answer():
            return self.answer

        return answer()


ACCEPTED = InjectResult(True)


def claimed(request: httpx.Request) -> httpx.Response:
    """The runtime's claim service, making the worktree it was asked for (#3274)."""
    body = json.loads(request.content)
    if request.url.path == work_start.RELEASE_PATH:
        return httpx.Response(200, json={"released": [], "unclaimed": []})
    claim = {"path": body["path"], "branch": body["branch"], "base_ref": body["base_ref"]}
    return httpx.Response(200, json={"outcome": "created", "claim": claim, "detail": ""})


def fake_runtime(handler=claimed) -> tuple[httpx.AsyncClient, list[dict]]:
    asked: list[dict] = []

    def record(request: httpx.Request) -> httpx.Response:
        asked.append({"route": request.url.path, **json.loads(request.content or "{}")})
        return handler(request)

    transport = httpx.MockTransport(record)
    return httpx.AsyncClient(transport=transport, base_url="http://agentdeck-runtime"), asked


def fake_app(tmp_path, *, result=ACCEPTED, answer=None, provider_id="claude_code", runtime=claimed):
    account = SimpleNamespace(key=f"{provider_id}:main", provider_id=provider_id)
    db = FakeDb()
    db.path = tmp_path / "test.db"
    injector = FakeInjector(result, answer)
    config = SimpleNamespace(
        inject=SimpleNamespace(enabled=True, new_chat_default_cwd=""),
        poller=SimpleNamespace(root=str(tmp_path / "poller")),
        usage=SimpleNamespace(shared_cache_dir=str(tmp_path / "usage")),
    )
    state = SimpleNamespace(
        config=config,
        accounts=[account],
        control_db=db,
        db=db,
        injector=injector,
        app_state=SimpleNamespace(all_sessions=lambda: []),
    )
    if runtime is not None:
        state.runtime_http, state.runtime_asked = fake_runtime(runtime)
    return SimpleNamespace(state=state), db, injector


EPIC_COUNTS = {"completed": 0, "percent_completed": 0, "total": 2}


@pytest.fixture(autouse=True)
def announced(monkeypatch):
    """What each start told its issue (#3109); never a real ``gh`` call here."""
    calls: list[tuple] = []

    async def announce_start(repository, number, *, action_id, work_url=""):
        calls.append((repository, number, action_id, work_url))

    monkeypatch.setattr(work_signals, "announce_start", announce_start)
    monkeypatch.setattr("agentdeck.public_origin.public_origin", lambda: "https://deck.example")
    return calls


@pytest.fixture
def startable(monkeypatch, tmp_path):
    checkout = tmp_path / "agentdeck"
    monkeypatch.setattr(work_start, "local_repository_checkout", lambda ref, found: str(checkout))
    monkeypatch.setattr(work_start, "default_branch", lambda main: "master")
    _claude_may_start(monkeypatch)
    return checkout


def _claude_may_start(monkeypatch) -> None:
    # Patched on the provider `_account` actually reads, not on its class: in the full suite
    # the registry's instance need not be the class this module imports, and patching the
    # class then left every start here reading "no account" (#2895 review).
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: True)


async def test_a_work_starts_one_claude_chat_with_the_work_role(
    tmp_path, startable, announced, monkeypatch
):
    app, db, injector = fake_app(tmp_path)

    assert await start_work_agent(app, ISSUE, 7) == "started"

    (call,) = injector.calls
    action_id = start_action_id("github_issue:eerovil/agentdeck#7")
    assert call["role"] == "work"
    assert call["origin"] == "work"
    assert call["client_action_id"] == call["session_token"] == action_id
    # #3274: in the Work's own worktree, which the runtime claimed, never the main checkout.
    worktree = startable / ".worktrees" / "issue-7"
    assert call["cwd"] == worktree
    assert app.state.runtime_asked == [
        {
            "route": work_start.ENSURE_PATH,
            "work_id": "github_issue:eerovil/agentdeck#7",
            "repository": ISSUE,
            "purpose": "implementation",
            "checkout": str(startable),
            "path": str(worktree),
            "branch": "agent/issue-7",
            "base_ref": "master",
            "legacy_paths": [],
        }
    ]
    assert call["message"].startswith("Context: Work for eerovil/agentdeck#7.")
    # No manifest says how this project merges, so the role's guide covers both cases.
    assert call["message"].endswith(
        work_start.FIRST_TEXT
        + " "
        + work_start.WORKTREE_TEXT.format(path=worktree, branch="agent/issue-7", main=startable)
    )
    # A Work side chat underneath: it joins the Work once it exists.
    assert db.side_chats == {action_id: "github_issue:eerovil/agentdeck#7"}
    await _settled()
    assert db.settled[action_id][0] == "done"
    # #3109: the issue shows the agent is on it, with a link to the Work page.
    assert announced == [
        (ISSUE, 7, action_id, "https://deck.example/works/github_issue:eerovil%2Fagentdeck%237")
    ]
    # #5594: the epics in use are named in the brief, before the issue; not here, having none.
    assert "under no epic" not in call["message"]
    epics = {(ISSUE, 5): {"title": "Epic", "state": "open", "subIssues": EPIC_COUNTS}}
    app.state.issues = SimpleNamespace(cached_parents=lambda repositories, label: epics)
    assert await start_work_agent(app, ISSUE, 6) == "started"
    assert f"The epics in use here: {ISSUE}#5." in injector.calls.pop()["message"]
    app.state.issues = None
    await _settled()
    # #4254: the issue as read at the start follows the brief, so the agent need not read it.
    async def read(repository, number):
        return f"<issue>{repository}#{number}</issue>" + (" Stuck?" if number == 9 else "")

    monkeypatch.setattr(work_start, "_issue_text", read)
    assert await start_work_agent(app, ISSUE, 8) == "started"
    assert injector.calls[1]["message"].endswith(
        work_start.WORKTREE_TEXT.format(
            path=startable / ".worktrees" / "issue-8", branch="agent/issue-8", main=startable
        )
        + f"\n\n<issue>{ISSUE}#8</issue>"
    )
    await _settled()
    # An issue Claude Code would drop the whole first message for is left out, not sent.
    assert await start_work_agent(app, ISSUE, 9) == "started"
    assert injector.calls[2]["message"].endswith(
        work_start.WORKTREE_TEXT.format(
            path=startable / ".worktrees" / "issue-9", branch="agent/issue-9", main=startable
        )
    )
    await _settled()


def _answer(status: int, body: dict):
    return lambda request: httpx.Response(status, json=body)


@pytest.mark.parametrize(
    ("runtime", "branch", "why"),
    [
        (_answer(422, {"detail": "already claimed"}), "master", "already claimed"),
        (_answer(200, {"outcome": "failed", "detail": "fetch failed"}), "master", "fetch failed"),
        (None, "master", "the runtime is not reachable"),
        (claimed, "", "default branch could not be read"),
    ],
    ids=["refused", "failed", "no runtime", "no default branch"],
)
async def test_a_work_with_no_worktree_starts_in_the_main_checkout_saying_why(
    tmp_path, startable, monkeypatch, runtime, branch, why
):
    """#3274: a claim that cannot be made never stalls the Work; its agent is told."""
    monkeypatch.setattr(work_start, "default_branch", lambda main: branch)
    app, _db, injector = fake_app(tmp_path, runtime=runtime)

    assert await start_work_agent(app, ISSUE, 7) == "started"

    (call,) = injector.calls
    assert call["cwd"] == startable
    assert why in call["message"]
    assert call["message"].endswith(
        f"make `{startable / '.worktrees' / 'issue-7'}` on `agent/issue-7` yourself before"
        " editing anything."
    )
    await _settled()


async def test_an_earlier_worktree_the_claim_will_not_take_is_still_where_it_starts(
    tmp_path, startable, monkeypatch
):
    """#3274: one holding unpushed work is the Work's, unclaimed, so Finish never removes it."""
    monkeypatch.setattr(work_start, "_existing_worktree", lambda path, repository: True)
    legacy = _answer(200, {"outcome": "legacy", "detail": "it has uncommitted changes"})
    app, _db, injector = fake_app(tmp_path, runtime=legacy)

    assert await start_work_agent(app, ISSUE, 7) == "started"

    assert injector.calls[0]["cwd"] == startable / ".worktrees" / "issue-7"
    assert "never edit the main checkout" in injector.calls[0]["message"]
    await _settled()


def test_the_main_checkout_ignores_its_worktrees_locally_once(tmp_path):
    """#3274: ``~/choir-tracks-cf`` showed ``?? .worktrees/`` once Works made them there."""
    info = tmp_path / ".git" / "info"
    info.mkdir(parents=True)
    (info / "exclude").write_text("# git ls-files --others --exclude-from=.git/info/exclude")

    work_start.exclude_worktrees(str(tmp_path))
    work_start.exclude_worktrees(str(tmp_path))

    assert (info / "exclude").read_text().splitlines()[1:] == [".worktrees/"]
    work_start.exclude_worktrees(str(tmp_path / "not-a-checkout"))  # nothing to write, no error


async def test_a_finished_work_asks_the_runtime_to_release_its_worktrees(tmp_path):
    app, _db, _injector = fake_app(tmp_path)
    await work_start.release_work_worktrees(app, "github_issue:eerovil/agentdeck#7")
    assert app.state.runtime_asked == [
        {"route": work_start.RELEASE_PATH, "work_id": "github_issue:eerovil/agentdeck#7"}
    ]

    def down(request):
        raise httpx.ConnectError("no socket")

    app, _db, _injector = fake_app(tmp_path, runtime=down)
    await work_start.release_work_worktrees(app, "github_issue:eerovil/agentdeck#7")  # no raise


async def test_only_a_work_closed_three_days_ago_is_asked_to_give_its_worktrees_back(tmp_path):
    now = datetime(2026, 11, 6, 12, tzinfo=UTC)

    def closed(days):
        return {"state": "closed", "closedAt": (now - timedelta(days=days)).isoformat()}

    records = {
        ("a/b", 1): closed(3),
        ("a/b", 2): closed(2.9),
        ("a/b", 3): {"state": "open"},
        ("a/b", 5): closed(30),
        ("a/b", 6): closed(30),
        ("a/b", 7): {"state": "closed"},  # cached before it carried closedAt
    }
    claims = [{"work_id": f"github_issue:a/b#{n}"} for n in (1, 1, 2, 3, 4, 5, 7)]
    claims += [
        {"work_id": "github_issue:a/b#6", "release_requested_at": "2026-11-01"},
        {"work_id": "not a work"},
    ]

    def runtime(request):
        if request.url.path == work_start.CLAIMS_PATH:
            return httpx.Response(200, json={"claims": claims})
        if json.loads(request.content)["work_id"].endswith("#5"):
            return httpx.Response(200, json={"released": [], "kept": "/x: it is busy"})
        done = {"path": "/w", "released": True, "pending": ""}
        return httpx.Response(200, json={"released": [done, done], "kept": ""})

    app, _db, _injector = fake_app(tmp_path, runtime=runtime)
    app.state.issues = SimpleNamespace(cached_issues=lambda refs: records)

    result = await work_start.release_closed_work_worktrees(app, now=now)

    assert result == {"released": 2, "kept": {"github_issue:a/b#5": "/x: it is busy"}}
    assert app.state.runtime_asked[1:] == [
        {"route": work_start.RELEASE_IDLE_PATH, "work_id": f"github_issue:a/b#{n}"}
        for n in (1, 5)
    ]


async def test_a_second_start_of_the_same_work_starts_nothing(tmp_path, startable):
    app, _, injector = fake_app(tmp_path)

    await start_work_agent(app, ISSUE, 7)
    assert await start_work_agent(app, ISSUE, 7) == "already started"
    assert len(injector.calls) == 1


class FakeSpares:
    """The Work spare a New work form kept booted (#3590)."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.events: list[str] = []

    def claim_work(self, repository, *, account_key, model=None, effort=None):
        picked = "".join(f" {value}" for value in (model, effort) if value)
        self.events.append(f"claim {repository} {account_key}{picked}")
        return "spare-token", "chat-spare", self.folder

    def replenish_after(self, name, answer):
        self.events.append(f"replenish {name}")

    def release(self, name):
        self.events.append(f"release {name}")


@pytest.fixture
def worker(monkeypatch):
    """What the deck told, and interrupted, the early start's worker (#3590)."""
    from agentdeck.providers import PROVIDERS

    told: list[tuple] = []

    async def message_worker(account, key, message, *, delivery_id):
        told.append(("message", key, message, delivery_id))
        return InjectResult(True)

    async def interrupt_worker(account, key):
        told.append(("interrupt", key))
        return InjectResult(True)

    monkeypatch.setattr(PROVIDERS["claude_code"], "message_worker", message_worker)
    monkeypatch.setattr(PROVIDERS["claude_code"], "interrupt_worker", interrupt_worker)
    return told


async def test_an_early_start_takes_the_work_spare_and_becomes_the_work_once_filed(
    tmp_path, startable, worker, announced, caplog
):
    """#3590: the agent starts before the issue exists and is told its issue a second later."""
    app, db, injector = fake_app(tmp_path)
    spare = str(startable / ".worktrees" / "work-spare-1a2b3c4d")
    app.state.start_spares = FakeSpares(spare)

    early = await work_start.start_before_issue(
        app, ISSUE, request="Chart labels overlap\n\nOn the phone.\n", press="press-1"
    )

    (call,) = injector.calls
    assert call["cwd"] == Path(spare) and call["role"] == "work" and call["origin"] == "work"
    assert (call["session_token"], call["worker_key"]) == ("spare-token", "chat-spare")
    assert call["client_action_id"] == work_start.early_action_id("press-1")
    assert call["message"].startswith("Context: new Work in eerovil/agentdeck.")
    assert call["message"].endswith("Chart labels overlap\n\nOn the phone.")
    assert "Until that message arrives only read" in call["message"]
    assert app.state.start_spares.events == [
        "claim eerovil/agentdeck claude_code:main",
        "replenish work",
    ]
    assert early.warm and db.actions == {}  # no Work yet: nothing is spent

    work_id = "github_issue:eerovil/agentdeck#7"
    url = "https://github.com/eerovil/agentdeck/issues/7"
    epics = {(ISSUE, 5): {"title": "Epic", "state": "open", "subIssues": EPIC_COUNTS}}
    app.state.issues = SimpleNamespace(cached_parents=lambda repositories, label: epics)
    # The press names the repository as typed; the router's start is lower-cased (#3629).
    bound = await work_start.bind_before_issue(
        app, early, WorkRef("EeroVil/AgentDeck", 7), url=url, labels=["agent"]
    )

    assert bound == "started"
    action_id = start_action_id(work_id)
    assert db.actions == {action_id: (work_id, "new_chat")}
    # The chat is the Work's under its own token, which the chat link reads back.
    assert db.side_chats == {"spare-token": work_id}
    assert db.spare_claims == {action_id: ("spare-token", "chat-spare")}
    (ensure,) = app.state.runtime_asked
    assert (ensure["path"], ensure["branch"], ensure["spare"]) == (spare, "agent/issue-7", True)
    assert ensure["link"] == str(startable / ".worktrees" / "issue-7")
    ((kind, key, message, delivery_id),) = worker
    assert (kind, key) == ("message", "chat-spare")
    assert delivery_id == work_start.early_action_id("press-1") + ":issue"
    opening = f"Context: Work for eerovil/agentdeck#7.\n\nYour issue is filed: {url}."
    assert message.startswith(opening)
    assert f"own worktree `{spare}`" in message
    assert f"The epics in use here: {ISSUE}#5." in message  # #5594
    caplog.set_level("INFO", logger="agentdeck.work_start")
    await _settled()
    assert db.settled[action_id][0] == "done"
    assert [entry[2] for entry in announced] == ["spare-token"]
    # D16: one timing line per start, every phase since the press, the session last.
    (timing,) = [r.getMessage() for r in caplog.records if "work start timing" in r.getMessage()]
    assert timing.startswith(f"work start timing: {work_id} press=press-1 warm worktree=")
    assert [part.split("=")[0] for part in timing.split()[-5:]] == [
        "worktree",
        "queued",
        "filed",
        "bound",
        "session",
    ]

    # Bound twice (a replay, or a router start that won), the early agent is stopped.
    assert await work_start.bind_before_issue(app, early, WorkRef(ISSUE, 7), url=url) == (
        "already started"
    )
    assert ("interrupt", "chat-spare") in worker


async def test_a_label_or_backstop_start_takes_a_matching_work_spare(
    tmp_path, startable, announced
):
    """#3590 D21: a Work labelled on GitHub starts warm too when a form kept a spare."""
    app, db, injector = fake_app(tmp_path)
    spare = str(startable / ".worktrees" / "work-spare-1a2b3c4d")
    app.state.start_spares = FakeSpares(spare)

    assert await start_work_agent(app, ISSUE, 7) == "started"

    (call,) = injector.calls
    action_id = start_action_id("github_issue:eerovil/agentdeck#7")
    # Still the Work's one start under its own id, in the spare, under the spare's token.
    assert call["client_action_id"] == action_id and call["cwd"] == Path(spare)
    assert (call["session_token"], call["worker_key"]) == ("spare-token", "chat-spare")
    (ensure,) = app.state.runtime_asked
    assert (ensure["path"], ensure["spare"], ensure["branch"]) == (spare, True, "agent/issue-7")
    assert db.side_chats == {"spare-token": "github_issue:eerovil/agentdeck#7"}
    assert db.spare_claims == {action_id: ("spare-token", "chat-spare")}
    assert app.state.start_spares.events == [
        "claim eerovil/agentdeck claude_code:main",
        "replenish work",
    ]
    await _settled()
    assert db.settled[action_id][0] == "done"


@pytest.mark.parametrize(
    ("epic", "base", "said"),
    [
        (EpicBase(branch="epic/5", epic=f"{ISSUE}#5"), "epic/5", "--base epic/5"),
        (
            EpicBase(branch="epic/5", epic=f"{ISSUE}#5", problem="`epic/5` could not be made"),
            "master",
            "(`epic/5` could not be made). Say so on the issue and stop before editing",
        ),
        (
            EpicBase(problem="its parent issue could not be read (HTTP 502)"),
            "master",
            "(its parent issue could not be read (HTTP 502)). Say so on the issue and stop",
        ),
        (
            EpicBase(epic="eerovil/other#5"),
            "master",
            "This issue's epic eerovil/other#5 is in another repository",
        ),
        # #5250: issues here, code in the project's code repositories; this worktree holds no
        # code, so it starts from the default branch (and may take a spare).
        (
            EpicBase(branch="epic/5", epic=f"{ISSUE}#5", repositories=("o/web", "o/api")),
            "master",
            "on the branch `epic/5` in each of its code repositories: o/web, o/api. In each"
            " of them, start your worktree from `origin/epic/5`",
        ),
    ],
    ids=["epic branch", "branch not made", "parent unread", "epic elsewhere", "code elsewhere"],
)
async def test_a_part_of_an_epic_with_its_own_branch_starts_there_and_targets_it(
    tmp_path, startable, monkeypatch, epic, base, said
):
    """#5237: the worktree starts from ``epic/<n>``, and the brief names it as the base; when
    the deck could not settle the branch, the agent stops rather than recover by itself."""

    reserved_then: list[object] = []

    async def parent(repository, number, layout):
        # Read before the start is reserved (#5250): a deck dying here has spent nothing.
        reserved_then.append(_db.work_action(start_action_id(f"github_issue:{ISSUE}#7")))
        return epic

    monkeypatch.setattr(work_start, "epic_base", parent)
    # The project's other code, as for a tracker: read at the epic's branch there (#5250).
    from agentdeck import poller_ops

    monkeypatch.setattr(poller_ops, "work_code_checkouts", lambda root: {ISSUE.lower(): ("~/web",)})
    monkeypatch.setattr(poller_ops, "work_code_repositories", lambda root: set())
    app, _db, injector = fake_app(tmp_path)
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1a2b3c4d"))

    assert await start_work_agent(app, ISSUE, 7) == "started"

    (ensure,) = app.state.runtime_asked
    assert ensure["base_ref"] == base
    # A spare sits at the default branch: only a part starting there may take it.
    folder = "issue-7" if epic.start else "work-spare-1a2b3c4d"
    assert ensure["path"] == str(startable / ".worktrees" / folder)
    message = injector.calls[0]["message"]
    assert said in message
    assert reserved_then == [None]
    read = "origin/epic/5" if epic.repositories else "origin/HEAD"
    assert "Your project's other code is in `~/web`" in message
    assert f"show {read}:<file>" in message and f"grep <text> {read}`" in message
    if epic.repositories:
        assert "origin/HEAD:<file>" not in message
    # A part's merge into its branch goes without a press (#5260); a part with no branch of
    # its own is not told so.
    merges = "the deck merges it there by itself"
    assert (merges in message) == bool(epic.branch and not epic.problem)
    if epic.problem:
        # A stopped part is resumed by asking the deck again, never by a second start.
        assert f"POST $AGENTDECK_URL/api/works/{ISSUE}/7/epic-base" in message
    # The agent never writes or resets a branch to get onto the epic's.
    for word in ("git push", "gh api -X POST", "reset --hard", "switch -C"):
        assert word not in message
    await _settled()


async def test_an_early_start_with_no_spare_makes_its_own_worktree(
    tmp_path, startable, monkeypatch
):
    made: list[str] = []
    removed: list[str] = []
    monkeypatch.setattr(
        work_start, "make_spare_worktree", lambda main: made.append(main) or f"{main}/spare"
    )
    monkeypatch.setattr(work_start, "remove_spare_worktree", removed.append)
    app, _db, injector = fake_app(tmp_path)

    early = await work_start.start_before_issue(app, ISSUE, request="Body", press="press-1")

    assert made == [str(startable)] and not early.warm
    assert injector.calls[0]["cwd"] == Path(f"{startable}/spare")
    assert injector.calls[0]["worker_key"].startswith("chat-")
    # A start the injector refuses gives its worktree back and starts nothing.
    refused, _db, _injector = fake_app(tmp_path, result=InjectResult(False, "busy"))
    assert await work_start.start_before_issue(refused, ISSUE, request="B", press="p2") is None
    assert removed == [f"{startable}/spare"]


async def test_an_early_start_the_runtime_refused_is_not_told_and_starts_again(
    tmp_path, startable, worker
):
    """Its spawn refused (``at_capacity``): no message, and the Work starts the usual way."""
    app, db, _injector = fake_app(tmp_path, answer=InjectResult(False, "at_capacity"))
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1"))
    early = await work_start.start_before_issue(app, ISSUE, request="Body", press="press-1")
    again: list[str] = []

    await work_start.bind_before_issue(
        app, early, WorkRef(ISSUE, 7), url="u", on_refused=lambda: again.append("start")
    )
    await _settled()

    assert worker == [] and again == ["start"]
    assert db.settled[start_action_id("github_issue:eerovil/agentdeck#7")][0] == "failed"
    # Nothing names the refused chat any more: the usual start's chat is the Work's.
    assert db.spare_claims == {} and db.side_chats == {}


async def test_an_early_start_its_issue_could_not_be_told_to_is_stopped_and_started_again(
    tmp_path, startable, worker, monkeypatch, announced
):
    """Told to wait for that message, it would idle while the Work reads as started."""
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(work_start, "TELL_RETRY_S", (0.0, 0.0))
    tries: list[str] = []

    async def refuse(account, key, message, *, delivery_id):
        tries.append(delivery_id)
        return InjectResult(False, "runtime unreachable")

    monkeypatch.setattr(PROVIDERS["claude_code"], "message_worker", refuse)
    app, db, _injector = fake_app(tmp_path)
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1"))
    early = await work_start.start_before_issue(app, ISSUE, request="Body", press="press-1")
    again: list[str] = []

    bound = await work_start.bind_before_issue(
        app, early, WorkRef(ISSUE, 7), url="u", on_refused=lambda: again.append("start")
    )

    assert bound == "not told" and again == ["start"]
    # Three tries of one message, never three messages.
    assert tries == [work_start.early_action_id("press-1") + ":issue"] * 3
    assert ("interrupt", "chat-spare") in worker
    assert db.settled[start_action_id("github_issue:eerovil/agentdeck#7")][0] == "failed"
    assert db.spare_claims == {} and db.side_chats == {} and announced == []


@pytest.mark.parametrize("maybe", [False, True], ids=["refused", "uncertain"])
async def test_an_early_start_whose_issue_was_not_filed_is_stopped_or_told_to_wait(
    tmp_path, startable, worker, maybe
):
    app, _db, _injector = fake_app(tmp_path)
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1"))
    early = await work_start.start_before_issue(app, ISSUE, request="Body", press="press-1")

    await work_start.stop_before_issue(app, early, "HTTP 422.", maybe=maybe)

    kinds = [entry[0] for entry in worker]
    assert kinds == (["message"] if maybe else ["interrupt", "message"])

    text = worker[-1][2]
    assert ("does not know whether" in text) is maybe and "(HTTP 422)" in text


async def test_an_early_agent_neither_told_nor_stopped_never_gets_a_second_beside_it(
    tmp_path, startable, worker, monkeypatch
):
    """#3598 review: a refused interrupt must not free the start for another agent."""
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(work_start, "TELL_RETRY_S", (0.0, 0.0))

    async def refuse_message(account, key, message, *, delivery_id):
        return InjectResult(False, "runtime unreachable")

    async def refuse_interrupt(account, key):
        return InjectResult(False, "runtime unreachable")

    monkeypatch.setattr(PROVIDERS["claude_code"], "message_worker", refuse_message)
    monkeypatch.setattr(PROVIDERS["claude_code"], "interrupt_worker", refuse_interrupt)
    app, db, _injector = fake_app(tmp_path)
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1"))
    early = await work_start.start_before_issue(app, ISSUE, request="Body", press="press-1")
    again: list[str] = []

    bound = await work_start.bind_before_issue(
        app, early, WorkRef(ISSUE, 7), url="u", on_refused=lambda: again.append("start")
    )

    assert bound == "not told, not stopped" and again == []
    action_id = start_action_id("github_issue:eerovil/agentdeck#7")
    assert db.settled[action_id][0] == "done"  # still spent: no usual start after it
    # Its chat stays the Work's, for a person to find on the Work page.
    assert db.side_chats == {"spare-token": "github_issue:eerovil/agentdeck#7"}


async def test_an_early_start_that_will_not_stop_is_tried_again_and_said_so(
    tmp_path, startable, worker, monkeypatch
):
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(work_start, "TELL_RETRY_S", (0.0, 0.0))
    tries: list[str] = []

    async def refuse(account, key):
        tries.append(key)
        return InjectResult(False, "runtime unreachable")

    monkeypatch.setattr(PROVIDERS["claude_code"], "interrupt_worker", refuse)
    app, _db, _injector = fake_app(tmp_path)
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1"))
    early = await work_start.start_before_issue(app, ISSUE, request="Body", press="press-1")

    assert await work_start.stop_before_issue(app, early, "HTTP 422") is False
    assert tries == ["chat-spare"] * 3


async def test_a_refused_start_is_unlinked_and_the_next_try_starts_it(tmp_path, startable):
    """#2971: a refusal launched nothing, so it does not spend the Work's one start."""
    busy = InjectResult(False, "a new session is already starting for this account")
    app, db, injector = fake_app(tmp_path, result=busy)
    action_id = start_action_id("github_issue:eerovil/agentdeck#7")

    assert await start_work_agent(app, ISSUE, 7) == f"refused: {busy.reason}"
    assert db.side_chats == {}
    assert db.settled[action_id][0] == "failed"

    injector.result = ACCEPTED
    assert await start_work_agent(app, ISSUE, 7) == "started"
    assert await start_work_agent(app, ISSUE, 7) == "already started"
    assert len(injector.calls) == 2
    # The router's start never waits for the account's start in progress (#2971 review).
    assert injector.waited == []


async def test_only_an_unspent_waiting_start_waits_for_the_one_in_progress(tmp_path, startable):
    """The backstop's start waits; a spent Work answers at once, with no wait."""
    app, db, injector = fake_app(tmp_path)

    assert await start_work_agent(app, ISSUE, 7, wait=True) == "started"
    assert await start_work_agent(app, ISSUE, 7, wait=True) == "already started"
    assert injector.waited == ["claude_code:main"]


async def test_a_start_that_may_have_launched_stays_spent(tmp_path, startable):
    app, db, injector = fake_app(tmp_path)

    async def boom(*args, **kwargs):
        injector.calls.append(kwargs)
        raise RuntimeError("runtime went away mid-start")

    injector.start_new = boom
    assert await start_work_agent(app, ISSUE, 7) == "uncertain"
    injector.start_new = FakeInjector(ACCEPTED).start_new
    assert await start_work_agent(app, ISSUE, 7) == "already started"
    assert len(injector.calls) == 1


async def _settled() -> None:
    await asyncio.gather(*list(work_start._SETTLING))


async def test_a_start_the_runtime_refuses_after_queueing_is_settled_failed(
    tmp_path, startable, announced
):
    """``start_new`` only queues the spawn; ``at_capacity`` arrives after it (#2984)."""
    app, db, injector = fake_app(tmp_path, answer=InjectResult(False, "at_capacity"))
    action_id = start_action_id("github_issue:eerovil/agentdeck#7")

    # The caller does not wait for the answer; the start is spent (unsettled) until it lands.
    assert await start_work_agent(app, ISSUE, 7) == "started"
    assert action_id not in db.settled
    await _settled()
    assert db.settled[action_id] == ("failed", "at_capacity")
    assert db.side_chats == {}
    assert announced == [], "a start that launched nothing says nothing on the issue"

    # Failed is not spent: the next try (the backstop's) starts it.
    injector.answer = ACCEPTED
    assert await start_work_agent(app, ISSUE, 7) == "started"
    await _settled()
    assert db.settled[action_id][0] == "done"
    assert len(injector.calls) == 2


async def test_a_refusal_after_queueing_is_handed_back_to_the_caller(tmp_path, startable):
    """#3006: both accounts were full; the Work waited 20 minutes for the backstop."""
    refused: list[str] = []
    app, db, injector = fake_app(tmp_path, answer=InjectResult(False, "at_capacity"))
    assert await start_work_agent(app, ISSUE, 7, on_refused=lambda: refused.append("x")) == (
        "started"
    )
    await _settled()
    assert refused == ["x"]

    injector.answer = ACCEPTED
    assert await start_work_agent(app, ISSUE, 7, on_refused=lambda: refused.append("y")) == (
        "started"
    )
    await _settled()
    assert refused == ["x"], "a start that ran is not handed back"


@pytest.mark.parametrize(
    "answer",
    [
        None,
        InjectResult(True, session_id="sid"),
        InjectResult(False, "first turn rejected", session_id="sid"),
    ],
    ids=["unknown", "accepted", "refused with a session"],
)
async def test_a_start_that_may_have_launched_stays_done(tmp_path, startable, answer):
    app, db, _ = fake_app(tmp_path)
    app.state.injector.answer = answer

    assert await start_work_agent(app, ISSUE, 7) == "started"
    await _settled()
    action_id = start_action_id("github_issue:eerovil/agentdeck#7")
    assert db.settled[action_id][0] == "done"
    assert action_id in db.side_chats


def test_only_a_failed_work_action_is_released(tmp_path):
    from agentdeck.db import Db

    db = Db(tmp_path / "control.sqlite3")
    for action_id, outcome in (("a", "failed"), ("b", "done"), ("c", None)):
        db.reserve_work_action(action_id, "github_issue:o/r#1", "new_chat")
        if outcome:
            db.settle_work_action(action_id, outcome)
        db.release_failed_work_action(action_id)
    assert db.work_action("a") is None
    assert db.work_action("b").outcome == "done"
    assert db.work_action("c").outcome is None
    assert db.reserve_work_action("a", "github_issue:o/r#1", "new_chat") is True


async def test_waiting_for_a_new_start_returns_when_it_ends_or_times_out():
    import asyncio

    from agentdeck.inject import InjectionService

    injector = InjectionService.__new__(InjectionService)
    injector._new_tasks = {}
    await injector.wait_for_new_start("claude_code:main", 5)  # nothing running

    gate = asyncio.Event()
    injector._new_tasks["claude_code:main"] = asyncio.create_task(gate.wait())
    await injector.wait_for_new_start("claude_code:main", 0.01)  # gives up, never cancels
    assert not injector._new_tasks["claude_code:main"].done()
    asyncio.get_running_loop().call_later(0.01, gate.set)
    await asyncio.wait_for(injector.wait_for_new_start("claude_code:main", 5), 1)
    assert injector._new_tasks["claude_code:main"].done()


async def route_refused(root, outcomes, *, clock):
    """A router whose starts answer ``outcomes`` in turn."""
    started: list[tuple[str, int]] = []
    refusals: list = []
    seen_labels: list = []
    answers = iter(outcomes)

    async def start_work(repository: str, number: int, on_refused=None, labels=()) -> str:
        started.append((repository, number))
        seen_labels.append(labels)
        refusals.append(on_refused)
        return next(answers)

    async def start_review(pull, work):  # pragma: no cover - no review in these cases
        return None

    service = WorkRouterService(
        root,
        switched=lambda repository: True,
        owner_of_issue=lambda repository, number: None,
        owner_of_pull=lambda repository, number: None,
        schedule=lambda message: message,
        start_review=start_review,
        own_logins=frozenset(),
        start_work=start_work,
        start_labels=lambda repository: ("Agent",),
        clock=clock,
    )
    service.refusals = refusals
    service.seen_labels = seen_labels
    return service, started


async def test_a_refused_label_start_is_retried_on_the_back_off(root):
    """#2971: two labels a second apart; the second start was refused and never retried.
    #3134: the retry keeps the issue's labels, so a spec-only issue stays a spec."""
    now = [1000.0]
    labelled(root, "d1", labels=("agent", "spec-only"))
    service, started = await route_refused(
        root,
        ["refused: a new session is already starting for this account", "started"],
        clock=lambda: now[0],
    )
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))

    key = "start:github_issue:eerovil/agentdeck#7"
    assert key in service.pending
    await service.retry_pending()
    assert len(started) == 1, "not before its back-off"
    now[0] += 61
    await service.retry_pending()
    assert started == [(ISSUE, 7), (ISSUE, 7)]
    assert service.seen_labels[-1] == ["agent", "spec-only"]
    assert key not in service.pending


@pytest.mark.parametrize(
    "action, label", [("closed", None), ("unlabeled", "agent")], ids=["closed", "unlabelled"]
)
async def test_a_retry_is_dropped_when_the_issue_closes_or_loses_its_label(root, action, label):
    now = [1000.0]
    labelled(root, "d1")
    service, started = await route_refused(root, ["refused: at capacity"], clock=lambda: now[0])
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    tailer.commit()
    assert "start:github_issue:eerovil/agentdeck#7" in service.pending

    deliver(
        root,
        event="issues",
        delivery="d2",
        action=action,
        issue={"number": 7, "state": "closed" if action == "closed" else "open"},
        **({"label": {"name": label}} if label else {}),
        sender={"login": "eerovil", "type": "User"},
    )
    await service.apply(list(tailer.deliveries()))
    assert "start:github_issue:eerovil/agentdeck#7" not in service.pending
    now[0] += 3600
    await service.retry_pending()
    assert len(started) == 1


async def test_a_start_the_runtime_refuses_later_is_retried_on_a_growing_back_off(root):
    """#3006: ``started`` then ``at_capacity`` waited for the 15-minute backstop."""
    now = [1000.0]
    labelled(root, "d1")
    service, started = await route_refused(root, ["started"] * 3, clock=lambda: now[0])
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    key = "start:github_issue:eerovil/agentdeck#7"
    assert key not in service.pending

    service.refusals[-1]()  # the runtime answers at_capacity
    assert service.pending.entries[key]["next_at"] == 1060.0
    now[0] += 61
    await service.retry_pending()
    assert len(started) == 2
    assert key not in service.pending

    service.refusals[-1]()  # still full: the wait doubles rather than starting over
    assert service.pending.entries[key]["next_at"] == now[0] + 120.0


async def test_a_starred_works_start_is_retried_first(root):
    """#3116: when several refused starts fall due, the starred Work's is tried first, so it
    takes the worker that freed up."""
    service, _started = await route_refused(root, [], clock=lambda: 1000.0)
    for number in (7, 8, 9):
        service.pending.put(
            f"start:github_issue:eerovil/agentdeck#{number}",
            {"kind": "start", "repository": "eerovil/agentdeck", "number": number},
            900.0,
        )
    service._starred = lambda work_id: work_id == "github_issue:eerovil/agentdeck#9"
    tried = []

    async def record(key, entry):
        tried.append(entry["number"])

    service._retry_start = record
    await service.retry_pending()
    assert tried == [9, 7, 8]


async def test_a_late_refusal_does_not_revive_a_start_that_lost_its_label(root):
    labelled(root, "d1")
    service, started = await route_refused(root, ["started"], clock=lambda: 1000.0)
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    tailer.commit()
    deliver(
        root,
        event="issues",
        delivery="d2",
        action="unlabeled",
        issue={"number": 7, "state": "open"},
        label={"name": "agent"},
        sender={"login": "eerovil", "type": "User"},
    )
    await service.apply(list(tailer.deliveries()))
    service.refusals[-1]()
    assert service.pending.entries == {}


async def test_an_uncertain_label_start_is_never_retried(root):
    labelled(root, "d1")
    service, started = await route_refused(root, ["uncertain"], clock=lambda: 1000.0)
    tailer = WebhookTailer(root, consumer="work-router")
    await service.apply(list(tailer.deliveries()))
    assert service.pending.entries == {}


async def test_no_claude_account_or_no_checkout_starts_nothing(tmp_path, monkeypatch):
    app, db, injector = fake_app(tmp_path, provider_id="codex")
    assert await start_work_agent(app, ISSUE, 7) == "no account"

    app, db, injector = fake_app(tmp_path)
    _claude_may_start(monkeypatch)
    monkeypatch.setattr(work_start, "local_repository_checkout", lambda ref, found: "")
    assert await start_work_agent(app, ISSUE, 7) == "no checkout"
    assert injector.calls == [] and db.actions == {}


def test_the_poller_overlays_checkouts_are_candidates(tmp_path):
    overlay = tmp_path / "poller" / "instances" / "notes" / "overlay.toml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text('[checkouts]\nnotes = "~/notes"\n')
    assert work_start._overlay_checkouts(tmp_path / "poller") == ["~/notes"]


def _manifest(root: Path, instance: str, body: str) -> None:
    path = root / "instances" / instance / "poller.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


def test_start_labels_are_each_projects_ownership_labels(tmp_path):
    body = (
        'contract = 1\n[board]\norg = "eerovil"\nproject_number = 1\n'
        'ownership_label = ["agent", "Claude"]\n'
        '[[repos]]\nid = "notes"\nholds_issues = true\n'
    )
    _manifest(tmp_path, "notes", body)
    _manifest(tmp_path, "other", body.replace("notes", "other"))

    assert work_start_labels(tmp_path) == {
        "eerovil/notes": frozenset({"agent", "claude"}),
        "eerovil/other": frozenset({"agent", "claude"}),
    }


def _switched(root: Path, instance: str, worker: str) -> None:
    _manifest(
        root,
        instance,
        'contract = 1\n[board]\norg = "eerovil"\nproject_number = 1\n'
        f'ownership_label = ["agent"]\n[[repos]]\nid = "{instance}"\nholds_issues = true\n',
    )
    (root / "instances" / instance / "overlay.toml").write_text(worker)


def test_a_switched_projects_worker_accounts_come_from_its_overlay(tmp_path):
    _switched(
        tmp_path,
        "agentdeck",
        '[worker]\naccount = "claude_code:alt"\n'
        'fallback_accounts = ["claude_code:main", "codex:codex"]\n',
    )
    _switched(tmp_path, "notes", "[checkouts]\nnotes = '~/notes'\n")  # names no worker

    assert work_accounts(tmp_path) == {
        "eerovil/agentdeck": ("claude_code:alt", "claude_code:main", "codex:codex"),
        "eerovil/notes": (),
    }


def test_an_unreadable_worker_overlay_has_no_configured_answer(tmp_path):
    _switched(tmp_path, "agentdeck", "this is not toml = [")

    assert work_accounts(tmp_path) == {"eerovil/agentdeck": None}


def test_a_malformed_worker_choice_has_no_configured_answer(tmp_path):
    _switched(tmp_path, "agentdeck", 'worker = "not a table"\n')

    assert work_accounts(tmp_path) == {"eerovil/agentdeck": None}


def test_a_projects_own_model_holds_between_its_two_dates(tmp_path, caplog):
    """#4723: ``[worker] model`` is the project's default; the dates end a trial by itself."""
    from datetime import date

    from agentdeck.poller_ops import work_models

    _switched(
        tmp_path,
        "games",
        '[worker]\naccount = "claude_code:main"\nmodel = " sonnet "\n'
        "model_from = 2026-12-02\nmodel_until = 2026-12-09\n",
    )
    _switched(tmp_path, "always", '[worker]\nmodel = "haiku"\n')
    _switched(tmp_path, "notes", '[worker]\naccount = "claude_code:main"\n')
    _switched(tmp_path, "typo", '[worker]\nmodel = "sonnet"\nmodel_until = "2026-12-09"\n')
    _switched(tmp_path, "blank", '[worker]\nmodel = ""\n')
    _switched(
        tmp_path,
        "backwards",
        '[worker]\nmodel = "opus"\nmodel_from = 2026-12-09\nmodel_until = 2026-12-02\n',
    )
    _switched(tmp_path, "broken", "this is not toml = [")
    # Not UTF-8: sorted first, and still only its own project's loss.
    _switched(tmp_path, "a-latin", "")
    (tmp_path / "instances" / "a-latin" / "overlay.toml").write_bytes(b'[worker]\nmodel = "\xff"\n')
    # Two issue repositories in one project, the model for one of them only.
    _switched(tmp_path, "site", '[worker]\nmodel = "sonnet"\nmodel_repos = ["Site", "gone"]\n')
    manifest = tmp_path / "instances" / "site" / "poller.toml"
    manifest.write_text(manifest.read_text() + '[[repos]]\nid = "other"\nholds_issues = true\n')

    def on(day):
        return work_models(tmp_path, date(2026, 12, day))

    rest = {"eerovil/always": "haiku", "eerovil/site": "sonnet"}
    assert on(1) == rest
    assert on(2) == on(8) == {**rest, "eerovil/games": "sonnet"}
    assert on(9) == rest
    for name in ("typo", "blank", "backwards"):
        assert f"{name}'s [worker] model" in caplog.text
    assert "broken's overlay is unreadable" in caplog.text
    assert "a-latin's overlay is unreadable" in caplog.text
    assert "site's model_repos names no issue repository: {'gone'}" in caplog.text


async def test_a_work_starts_on_its_projects_model_unless_the_press_picked_one(
    tmp_path, startable, monkeypatch, caplog
):
    """#4723: the project's model fills a start that picked none, and is saved under the Work; a
    picked model, and a Codex account, are left alone."""
    from agentdeck import poller_ops
    from agentdeck.db import StartChoice
    models = {"eerovil/agentdeck": "sonnet"}
    monkeypatch.setattr(poller_ops, "work_models", lambda root: models)
    app, db, injector = fake_app(tmp_path)
    work = "github_issue:eerovil/agentdeck#7"
    # #5735: the account's saved model loses to the project's; its effort fills the blank one,
    # and neither is saved as the Work's pick.
    db.defaults = {"claude_code:main": {"model": "opus", "effort": "low"}}

    assert await start_work_agent(app, "eerovil/AgentDeck", 7) == "started"
    assert (injector.calls[-1]["model"], injector.calls[-1]["effort"]) == ("sonnet", "low")
    assert db.choices[work] == StartChoice(model="sonnet")
    # A replayed start is spent: it saves nothing over the Work's own record.
    db.choices = {}
    assert await start_work_agent(app, ISSUE, 7) == "already started"
    assert db.choices == {}

    picked = StartChoice("claude_code:main", "opus", "high")
    assert work_start.with_project_model(app, ISSUE, picked) is picked
    kept = work_start.with_project_model(app, ISSUE, StartChoice("claude_code:main", "", "high"))
    assert kept == StartChoice("claude_code:main", "sonnet", "high")
    # A Codex pick is left alone, and a mistyped model is neither filled nor saved.
    codex = StartChoice("codex:codex")
    assert work_start.with_project_model(app, ISSUE, codex) is codex
    models[ISSUE] = "sonet"
    assert work_start.with_project_model(app, ISSUE, None) is None
    assert "project model “sonet” is not offered" in caplog.text
    # No model set for the project, or none readable: the deck's own choice, as before.
    models.clear()
    assert work_start.with_project_model(app, ISSUE, None) is None
    monkeypatch.setattr(poller_ops, "work_models", lambda root: 1 / 0)
    assert work_start.with_project_model(app, ISSUE, None) is None


def _accounts(app, *keys):
    app.state.accounts = [SimpleNamespace(key=key, provider_id=key.split(":")[0]) for key in keys]


async def test_the_work_starts_on_the_account_its_project_chose(tmp_path, monkeypatch):
    """#2895 batch 2: trailhead's Work runs on its work account, as its Poller's worker would."""
    _switched(
        tmp_path / "poller",
        "agentdeck",
        '[worker]\naccount = "claude_code:alt"\n'
        'fallback_accounts = ["codex:codex", "claude_code:main"]\n',
    )
    app, db, injector = fake_app(tmp_path)
    _accounts(app, "claude_code:main", "claude_code:alt", "claude_code:other")
    full = {"claude_code:alt"}
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(
        PROVIDERS["claude_code"], "can_start_session", lambda account: account.key not in full
    )
    assert work_start.start_account(app, ISSUE).key == "claude_code:main"  # alt full: next listed
    full.add("claude_code:main")
    assert work_start.start_account(app, ISSUE) is None  # never an account the project did not name
    assert work_start.start_account(app, "eerovil/unswitched").key == "claude_code:other"
    full.clear()
    assert work_start.start_account(app, ISSUE).key == "claude_code:alt"

    # #3304: alt's five-hour window at 100% would refuse the turn, so main takes it ...
    _usage(tmp_path, "claude_code:alt", five_hour=100, seven_day=82)
    _usage(tmp_path, "claude_code:main", five_hour=12, seven_day=62)
    assert work_start.start_account(app, ISSUE).key == "claude_code:main"
    # ... and usage balances: with room on both, the one with more weekly budget left leads.
    _usage(tmp_path, "claude_code:alt", five_hour=10, seven_day=30)
    assert work_start.start_account(app, ISSUE).key == "claude_code:alt"
    _usage(tmp_path, "claude_code:alt", five_hour=10, seven_day=90)
    assert work_start.start_account(app, ISSUE).key == "claude_code:main"


async def test_a_work_starts_on_the_account_and_model_picked_in_new_work(tmp_path, startable):
    """#4181: the press's pick, saved under the Work, is what every start of it runs on."""
    from agentdeck.db import StartChoice

    app, db, injector = fake_app(tmp_path)
    _accounts(app, "claude_code:main", "claude_code:alt")
    # The picked model and effort win over the account's saved ones (#5735).
    db.defaults = {"claude_code:alt": {"model": "sonnet", "effort": "low"}}
    spare = str(startable / ".worktrees" / "work-spare-1a2b3c4d")
    app.state.start_spares = FakeSpares(spare)
    db.choices = {
        "github_issue:eerovil/agentdeck#7": StartChoice("claude_code:alt", "opus", "high"),
        "github_issue:eerovil/agentdeck#8": StartChoice("claude_code:gone"),
    }

    assert await start_work_agent(app, ISSUE, 7) == "started"
    (call,) = injector.calls
    assert (call["account"], call["model"], call["effort"]) == ("claude_code:alt", "opus", "high")
    # The spare is asked for the pick, so one booted with the defaults is not taken.
    assert app.state.start_spares.events[0] == "claim eerovil/agentdeck claude_code:alt opus high"
    # A picked account that may not start now starts nothing, rather than another account.
    assert await start_work_agent(app, ISSUE, 8) == "no account"
    assert len(injector.calls) == 1

    # The early start takes the press's own pick; a model alone leaves the account to usage.
    early = await work_start.start_before_issue(
        app, ISSUE, request="Chart labels", press="press-2", choice=StartChoice(model="sonnet")
    )
    assert early is not None
    last = injector.calls[-1]
    assert last["account"] in {"claude_code:main", "claude_code:alt"}
    saved_effort = "low" if last["account"] == "claude_code:alt" else None
    assert (last["model"], last["effort"]) == ("sonnet", saved_effort)
    # An unknown model (an old pick, a renamed one) is the account's default, never sent.
    main, alt = app.state.accounts
    old = StartChoice(model="gpt-9")
    assert work_start.chosen_options(app, main, old) == {"model": None, "effort": None}
    assert work_start.chosen_options(app, alt, old) == {"model": "sonnet", "effort": "low"}
    # So is a saved default its provider no longer offers.
    db.defaults = {"claude_code:alt": {"model": "gpt-9", "effort": "gone"}}
    assert work_start.chosen_options(app, alt) == {"model": None, "effort": None}


@pytest.mark.parametrize(
    ("provider_id", "model", "effort"),
    [("claude_code", "sonnet", "high"), ("codex", "gpt-6.2-sol", "medium")],
)
async def test_a_work_with_no_pick_starts_on_its_accounts_saved_model_and_effort(
    tmp_path, startable, monkeypatch, provider_id, model, effort
):
    """#5735: the saved default is sent, so the CLI's own setting never decides."""
    from agentdeck.models import Account
    from agentdeck.providers import PROVIDERS

    provider = PROVIDERS[provider_id]
    monkeypatch.setattr(provider, "can_start_session", lambda account: True)
    app, db, injector = fake_app(tmp_path)
    account = Account(f"{provider_id}:main", provider_id, "main", tmp_path / "cli")
    app.state.accounts = [account]
    if provider_id == "codex":
        _switched(
            tmp_path / "poller",
            "agentdeck",
            '[worker]\naccount = "codex:main"\ncodex_work = true\n',
        )
        account.root.mkdir()
        (account.root / "config.toml").write_text(
            'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "high"\n'
        )
        assert provider.new_session_defaults(account) == ("gpt-6.3-astra", "high")
    db.defaults = {account.key: {"model": model, "effort": effort}}

    # A label, the start API and the backstop all start here.
    assert await start_work_agent(app, ISSUE, 7) == "started"
    (call,) = injector.calls
    assert (call["account"], call["model"], call["effort"]) == (account.key, model, effort)
    # No one picked it, so a later move uses the new account's own default.
    assert getattr(db, "choices", {}) == {}
    await _settled()

    # A start that was refused and is tried again reads the default as it is then.
    injector.result = InjectResult(False, "no room")
    assert await start_work_agent(app, ISSUE, 8) == "refused: no room"
    injector.result = ACCEPTED
    db.defaults = {account.key: {"model": model, "effort": "low"}}
    assert await start_work_agent(app, ISSUE, 8) == "started"
    assert (injector.calls[-1]["model"], injector.calls[-1]["effort"]) == (model, "low")

    # The form's early start, which only Claude has, asks for a spare with the same two.
    if provider_id == "claude_code":
        app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1a2b3c4d"))
        assert await work_start.start_before_issue(app, ISSUE, request="Labels", press="p")
        assert (injector.calls[-1]["model"], injector.calls[-1]["effort"]) == (model, "low")
        assert app.state.start_spares.events[0] == f"claim {ISSUE} {account.key} {model} low"


async def test_a_codex_pick_starts_the_work_on_codex_after_its_issue_exists(
    tmp_path, startable, monkeypatch
):
    """#4181: a Codex account may be picked, though the deck's own choice stays Claude.

    Its start waits for the issue: the early start's bind reaches a Claude worker by key."""
    from agentdeck.db import StartChoice
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["codex"], "can_start_session", lambda account: True)
    app, db, injector = fake_app(tmp_path)
    _accounts(app, "codex:codex", "claude_code:main")
    codex = app.state.accounts[0]
    app.state.start_spares = FakeSpares(str(startable / ".worktrees" / "work-spare-1a2b3c4d"))
    pick = StartChoice("codex:codex", "gpt-6-sol", "ultra")
    db.choices = {"github_issue:eerovil/agentdeck#9": pick}

    # Auto never lands on Codex, and a Claude model is not sent to it.
    assert [a.key for a in work_start.work_accounts(app, ISSUE)] == ["claude_code:main"]
    assert work_start.start_account(app, ISSUE).key == "claude_code:main"
    assert work_start.chosen_options(app, codex, StartChoice(model="opus"))["model"] is None
    early = await work_start.start_before_issue(
        app, ISSUE, request="Chart labels", press="press-9", choice=pick
    )
    assert early is None and injector.calls == []
    assert await start_work_agent(app, ISSUE, 9) == "started"
    (call,) = injector.calls
    assert (call["account"], call["model"], call["effort"]) == ("codex:codex", "gpt-6-sol", "ultra")
    assert call["role"] == "work" and "worker_key" not in call


def test_a_chats_pick_is_its_one_works_pick(tmp_path):
    """#4181: a usage move reads the pick through the chat's one Work."""
    from agentdeck.db import StartChoice

    app, db, _injector = fake_app(tmp_path)
    joined = {"chat-1": (WorkRef(ISSUE, 7),), "chat-2": (WorkRef(ISSUE, 7), WorkRef(ISSUE, 8))}
    projection = SimpleNamespace(works_chat_joined=lambda chat: joined.get(chat, ()))
    app.state.app_state = SimpleNamespace(
        work_projection=lambda: projection, chat_identity_key=lambda key: key
    )
    db.choices = {"github_issue:eerovil/agentdeck#7": StartChoice(model="opus")}
    db.agent_chats = {"github_issue:eerovil/agentdeck#7": "chat-1"}

    assert work_start.session_start_choice(app, "chat-1") == StartChoice(model="opus")
    # A reviewer or helper chat joined to the same one Work is not its agent: no pick.
    joined["reviewer"] = (WorkRef(ISSUE, 7),)
    assert work_start.session_start_choice(app, "reviewer") is None
    # The agent chat later asked for another Work still follows its own Work's pick.
    joined["chat-1"] = (WorkRef(ISSUE, 7), WorkRef(ISSUE, 9))
    assert work_start.session_start_choice(app, "chat-1") == StartChoice(model="opus")
    # A chat that is the own agent of two Works has no one pick.
    db.agent_chats["github_issue:eerovil/agentdeck#9"] = "chat-1"
    assert work_start.session_start_choice(app, "chat-1") is None
    # In Works it is not the agent of, or in none: no pick to follow.
    assert work_start.session_start_choice(app, "chat-2") is None
    assert work_start.session_start_choice(app, "chat-3") is None


def _usage(tmp_path, account, *, five_hour, seven_day):
    now = datetime.now(UTC)
    folder = tmp_path / "usage"
    folder.mkdir(exist_ok=True)
    (folder / f"usage-{account.replace(':', '-')}.json").write_text(
        json.dumps(
            {
                "account": account,
                "fetched_at": now.isoformat(),
                "five_hour_pct": five_hour,
                "five_hour_resets_at": (now + timedelta(hours=1)).isoformat(),
                "seven_day_pct": seven_day,
                "seven_day_resets_at": (now + timedelta(days=3)).isoformat(),
            }
        )
    )


def test_an_unreadable_overlay_never_falls_back_to_an_unnamed_account(tmp_path, monkeypatch):
    poller_root = tmp_path / "poller"
    _switched(poller_root, "agentdeck", "this is not toml = [")
    app, db, injector = fake_app(tmp_path)
    _accounts(app, "claude_code:main")
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: True)

    assert work_start.start_account(app, ISSUE) is None

    (poller_root / "instances" / "agentdeck" / "overlay.toml").write_text(
        '[worker]\naccount = "claude_code:main"\n'
    )
    assert work_start.start_account(app, ISSUE).key == "claude_code:main"


@pytest.mark.parametrize("auto_release", [True, False])
async def test_the_first_message_says_whether_the_project_merges_on_its_own(
    tmp_path, startable, auto_release, monkeypatch
):
    """#3092: trailhead's agent told its owner the deck would merge what waits for a press.
    #4233: it is told to read its project's other checkouts at GitHub's branch, not on disk.
    #3098: it is also told where its screenshots go, when its project has an evidence
    repository (here only the auto-releasing one does).
    #3134: an issue carrying the spec-only label is told to write the spec, not build it.
    #3147: it is told which repositories its CI or its review proves, so it runs no job there.
    #3919: and which need its CI green beside the job.
    #4172: and which repository of a project that waits merges on its own.
    #4724: and that its repository's guide is over the size limit, imports counted."""
    from agentdeck.guide_size import GUIDE_LIMIT

    # Exactly at the limit says nothing; one character over it does, biggest file first.
    # Measured in the agent's worktree: the main checkout's own guide, far over, says nothing.
    worktree = startable / ".worktrees" / "issue-7"
    worktree.mkdir(parents=True)
    (startable / "AGENTS.md").write_text("x" * GUIDE_LIMIT * 2)
    (worktree / "CLAUDE.md").write_text("@AGENTS.md\n" if not auto_release else "")
    rules = GUIDE_LIMIT - (len("@AGENTS.md\n") - 1 if not auto_release else 0)
    (worktree / "AGENTS.md").write_text("é" * rules)
    evidence = '[[repos]]\nid = "agent-evidence"\nholds_artifacts = true\n'
    proven = (
        '[[repos]]\nid = "store"\nholds_code = true\nverification = "github_checks"\n'
        '[[repos]]\nid = "docs"\nholds_code = true\nverification = "review_only"\n'
        '[[repos]]\nid = "games"\nholds_code = true\ngithub_checks_required = true\n'
        '[[repos]]\nid = "robot"\nholds_code = true\nauto_release = true\n'
    )
    _manifest(
        tmp_path / "poller",
        "agentdeck",
        'contract = 1\n[board]\norg = "eerovil"\nproject_number = 1\n'
        'spec_only_label = "Spec-Only"\n'
        '[[repos]]\nid = "agentdeck"\nholds_issues = true\nholds_code = true\n'
        + (evidence if auto_release else proven)
        + f"[capabilities]\nauto_release = {str(auto_release).lower()}\n",
    )
    # #4233: its project's other code checkouts, never its own, which may sit behind GitHub.
    # A clone the manifest does not say holds code (an evidence clone) is not named.
    overlay = (
        f'[checkouts]\nagentdeck = "{startable}"\nstore = "~/store"\nrobot = "~/robot"\n'
        'agent-evidence = "~/evidence"\n'
    )
    (tmp_path / "poller" / "instances" / "agentdeck" / "overlay.toml").write_text(
        "" if auto_release else overlay
    )
    # Another Poller project's code checkout: refreshed too, never named in this brief.
    _manifest(
        tmp_path / "poller",
        "games",
        'contract = 1\n[board]\norg = "eerovil"\nproject_number = 2\n'
        '[[repos]]\nid = "games"\nholds_issues = true\nholds_code = true\n',
    )
    (tmp_path / "poller" / "instances" / "games" / "overlay.toml").write_text(
        '[checkouts]\ngames = "~/games"\n'
    )
    app, _, injector = fake_app(tmp_path)
    refreshed: list[list[str]] = []
    from agentdeck import checkout_refresh

    monkeypatch.setattr(
        checkout_refresh, "refresh_checkouts", lambda paths: refreshed.append(paths)
    )
    pull = "https://github.com/eerovil/agentdeck/pull/70"
    if not auto_release:
        # #3834: a pull request already open for it, as on a Work taken over from another deck.
        from types import SimpleNamespace

        from agentdeck.issue_context import IssueBacklog, RepositoryPulls

        rows = ({"number": 70, "url": pull, "head_branch": "agent/issue-7"},)
        backlog = IssueBacklog(pulls=(RepositoryPulls("eerovil/agentdeck", rows),))
        app.state.issues = SimpleNamespace(cached=lambda: backlog)

    labels = ("agent", "spec-only") if auto_release else ("agent",)
    assert await start_work_agent(app, "EeroVil/AgentDeck", 7, labels=labels) == "started"

    wanted = work_start.MERGES_ITSELF if auto_release else work_start.WAITS_FOR_MERGE
    if not auto_release:
        wanted += (
            " "
            # #4172: the one repository that merges on its own all the same.
            + work_start.REPO_MERGES_ITSELF.format(repos="`eerovil/robot`")
            + " "
            + work_start.CI_TESTS_TEXT.format(repos="`eerovil/store`")
            + " "
            + work_start.REVIEW_ONLY_TEXT.format(repos="`eerovil/docs`")
            + " "
            + work_start.CHECKS_REQUIRED_TEXT.format(repos="`eerovil/games`")
        )
    if auto_release:
        wanted += (
            " Commit this Work's screenshots to `eerovil/agent-evidence`"
            " under `agentdeck/issue-7/`."
        )
    else:
        wanted += " " + work_start.OPEN_PULL_TEXT.format(pulls=pull)
        wanted += " " + work_start.OTHER_CHECKOUTS_TEXT.format(
            paths="`~/store`, `~/robot`",
            # #5098: a Work from a code repository pairs with its own branch name.
            branch_rule=work_start.PAIRED_BRANCH_TEXT.format(branch="agent/issue-7"),
            read="origin/HEAD",
        )
        wanted += " " + work_start.BIG_GUIDE_TEXT.format(
            files="`AGENTS.md`, `CLAUDE.md`", size=GUIDE_LIMIT + 1, limit=GUIDE_LIMIT
        )
    # #3274: last, where it works; claimed under the id Finish releases, whatever the case.
    assert app.state.runtime_asked[0]["work_id"] == "github_issue:eerovil/agentdeck#7"
    wanted += " " + work_start.WORKTREE_TEXT.format(
        path=startable / ".worktrees" / "issue-7", branch="agent/issue-7", main=startable
    )
    message = injector.calls[0]["message"]
    spec = "This issue carries the `Spec-Only` label, so it is a spec only"
    if auto_release:
        head, _, tail = message.partition(f"{work_start.FIRST_TEXT} {spec}")
        assert tail.endswith(wanted) and "--remove-label Spec-Only" in tail
        # A spec may draw its plan's diagram, uncommitted (#3827).
        assert "other than docs and plans under `docs/` in your own worktree" in tail
        assert "`does not use X, because <fact>`" in tail
    else:
        assert spec not in message
        assert message.endswith(f"{work_start.FIRST_TEXT} {wanted}")
    await _settled()
    # #4233: the deck also moves every project's, its own main checkout first, to master.
    await asyncio.gather(*work_start._REFRESHING)
    others = [] if auto_release else ["~/store", "~/robot"]
    assert refreshed == [[str(startable), *others, "~/games"]]


def test_a_work_from_an_issues_only_repository_names_its_own_sibling_branch(
    tmp_path, monkeypatch
):
    """#5098: an issues-repo Work copied ``agent/issue-<n>`` into a sibling, matched another
    repository's unrelated branch of that name, and the sibling's CI, which pairs same-named
    branches, waited for an image that never existed. A Work from a code repository keeps its
    own name, so CI pairs its changes, even when it started in a clone the overlay does not
    name: the manifest's ``holds_code`` decides."""
    from agentdeck import poller_ops

    shop, engine, issues = tmp_path / "shop", tmp_path / "engine", tmp_path / "issues"
    elsewhere = tmp_path / "elsewhere"
    for folder in (shop, engine, issues, elsewhere):
        folder.mkdir()
    _manifest(
        tmp_path / "poller",
        "acme",
        'contract = 1\n[board]\norg = "acme"\nproject_number = 1\n'
        '[[repos]]\nid = "issues"\nholds_issues = true\n'
        '[[repos]]\nid = "engine"\nholds_issues = true\nholds_code = true\n'
        '[[repos]]\nid = "shop"\nholds_code = true\n',
    )
    (tmp_path / "poller" / "instances" / "acme" / "overlay.toml").write_text(
        f'[checkouts]\nshop = "{shop}"\nengine = "{engine}"\n'
    )
    assert poller_ops.work_code_repositories(tmp_path / "poller") == {"acme/engine", "acme/shop"}
    config = SimpleNamespace(poller=SimpleNamespace(root=str(tmp_path / "poller")))
    app = SimpleNamespace(state=SimpleNamespace(config=config))

    told = work_start._other_checkouts_text(app, "Acme/Issues", 1826, str(issues))
    assert f"`{shop}`, `{engine}`" in told
    assert "on branch `agent/issues-1826`, the same name in each" in told
    assert "never `agent/issue-1826`" in told
    # An open pull request's branch (taken over, or renamed) is the name every later sibling
    # branch of this Work takes, so CI still pairs them; the usual name only when none exists.
    assert (
        "one branch name for this Work in every one of them: the name of a branch an open pull "
        "request of this Work already has in one of them, if any, so CI pairs a new one with it; "
        "otherwise on branch `agent/issues-1826`"
    ) in told

    paired = work_start.PAIRED_BRANCH_TEXT.format(branch="agent/issue-1826")
    told = work_start._other_checkouts_text(app, "acme/engine", 1826, str(engine))
    assert told.endswith(paired) and f"`{shop}`" in told and f"`{engine}`" not in told
    # Started in a clone the overlay does not name: still a code repository, still paired.
    told = work_start._other_checkouts_text(app, "acme/engine", 1826, str(elsewhere))
    assert told.endswith(paired) and "agent/engine-" not in told

    # #5250: an epic of the issues-only repository gathers on ``epic/<n>`` in the same code
    # repositories the brief names; a code repository's own epic may be claimed from there.
    layout = work_start.epic_layout(app)
    assert layout.code == {"acme/issues": ("acme/engine", "acme/shop")}
    assert layout.trackers == {"acme/engine": ("acme/issues",), "acme/shop": ("acme/issues",)}
    from agentdeck.epic_branch import NO_LAYOUT

    assert work_start.epic_layout(SimpleNamespace(state=SimpleNamespace())) == NO_LAYOUT


def test_a_deck_with_no_reviewer_tells_the_agent_to_wait_for_merge(monkeypatch):
    # #3849: the role's review steps would have the agent wait on a verdict that never comes.
    from agentdeck import poller_ops

    policy = SimpleNamespace(auto_release=True, github_checks=(), review_only=("o/docs",))
    monkeypatch.setattr(poller_ops, "release_policies", lambda root: {"o/r": policy})
    router = SimpleNamespace(reviewer_off=True)
    config = SimpleNamespace(poller=SimpleNamespace(root="/nowhere"))
    app = SimpleNamespace(state=SimpleNamespace(config=config, work_router=router))
    told = work_start._merge_text(app, "O/R")
    assert told.startswith(work_start.NO_REVIEWER) and work_start.MERGES_ITSELF not in told
    config.poller = None
    assert work_start._merge_text(app, "o/r") == work_start.NO_REVIEWER
    router.reviewer_off = False
    assert work_start._merge_text(app, "o/r") == ""


def test_a_readable_overlay_with_no_preference_uses_an_available_account(tmp_path, monkeypatch):
    _switched(tmp_path / "poller", "agentdeck", "[checkouts]\nagentdeck = '~/agentdeck'\n")
    app, db, injector = fake_app(tmp_path)
    _accounts(app, "claude_code:main")
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: True)

    assert work_start.start_account(app, ISSUE).key == "claude_code:main"


async def test_the_start_sign_is_a_rocket_and_one_marked_comment(monkeypatch):
    """#3109: what ``announce_start`` asks GitHub for; a failure of either is only logged."""
    calls: list[tuple[list[str], bytes | None]] = []

    async def run_once(argv, *, timeout, stdin=None, repo=None, owner=None):
        calls.append((list(argv[1:]), stdin))
        return (1 if argv[1] == "api" else 0), b"", b"boom"

    monkeypatch.setattr(work_signals.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(work_signals.gh_cli, "run_once", run_once)
    await ANNOUNCE_START(ISSUE, 7, action_id="work-start-x", work_url="https://d/w")
    await work_signals.acknowledge_comment(ISSUE, 55)

    react, post, seen = calls
    assert react[0][-3:] == [f"repos/{ISSUE}/issues/7/reactions", "-f", "content=rocket"]
    assert post[0][:2] == ["issue", "comment"] and b"[Work page](https://d/w)" in post[1]
    assert b"<!-- agentdeck-work-start id=work-start-x -->" in post[1]
    assert seen[0][-3:] == [f"repos/{ISSUE}/issues/comments/55/reactions", "-f", "content=eyes"]

    # #3188: a close's quote is the closer's own newest comment, whoever else spoke since.
    comments = [
        {"user": {"login": "Eerovil"}, "created_at": "2026-10-16T09:51:40Z", "body": "mine"},
        {"user": {"login": "other"}, "created_at": "2026-10-16T09:51:47Z", "body": "theirs"},
    ]

    async def read(argv, *, timeout, stdin=None, repo=None, owner=None):
        calls.append((list(argv[1:]), stdin))
        return 0, json.dumps(comments).encode(), b""

    monkeypatch.setattr(work_signals.gh_cli, "run_once", read)
    found = await work_signals.latest_comment(ISSUE, 7, "2026-10-16T09:50:48Z", "eerovil")
    assert found["body"] == "mine"
    assert calls[-1][0][-1].endswith("issues/7/comments?since=2026-10-16T09:50:48Z&per_page=100")

    # #4422: a stopped review chat's reason is the comment its count names, whoever wrote it.
    async def page(argv, *, timeout, stdin=None, repo=None, owner=None):
        calls.append((list(argv[1:]), stdin))
        return 0, json.dumps(comments[1:2]).encode(), b""  # GitHub's one-comment page 2

    monkeypatch.setattr(work_signals.gh_cli, "run_once", page)
    found = await work_signals.newest_comment(ISSUE, 7, 2)
    assert found["body"] == "theirs"
    assert calls[-1][0][-1].endswith("issues/7/comments?per_page=1&page=2")
    assert await work_signals.newest_comment(ISSUE, 7, 0) is None

    # #4466: a watch's reopen posts its marked comment once, then reopens the issue; a found
    # marker (a try after a crash) skips the post, and a failed read changes nothing.
    marker = "<!-- agentdeck-watch:abc -->"
    found_ids: list[bytes] = [b"", b"991\n"]

    async def watch(argv, *, timeout, stdin=None, repo=None, owner=None):
        calls.append((list(argv[1:]), stdin))
        return 0, (found_ids.pop(0) if "--paginate" in argv else b""), b""

    monkeypatch.setattr(work_signals.gh_cli, "run_once", watch)
    del calls[:]
    assert await work_signals.reopen_with_comment(ISSUE, 7, marker, f"back\n{marker}")
    read, post, reopen = calls
    assert marker in read[0][-1] and read[0][-3].endswith("issues/7/comments?per_page=100")
    assert post[0][2:4] == ["POST", f"repos/{ISSUE}/issues/7/comments"]
    assert json.loads(post[1]) == {"body": f"back\n{marker}"}
    assert reopen[0][2:4] == ["PATCH", f"repos/{ISSUE}/issues/7"]
    assert json.loads(reopen[1]) == {"state": "open"}
    del calls[:]
    assert await work_signals.reopen_with_comment(ISSUE, 7, marker, "again")
    assert [call[0][1:3] for call in calls][1] == ["-X", "PATCH"] and len(calls) == 2
    monkeypatch.setattr(work_signals.gh_cli, "run_once", run_once)  # every call exits 1
    del calls[:]
    assert not await work_signals.reopen_with_comment(ISSUE, 7, marker, "again")
    assert len(calls) == 1


def test_an_epics_code_repositories_add_up_across_projects(tmp_path):
    """Two projects naming one code repository: each tracker keeps its own targets, and the
    code repository lists both trackers (#5250), not just the first project read."""
    from agentdeck.poller_ops import work_epic_layout

    for instance, tracker in (("one", "issues"), ("two", "tasks")):
        _manifest(
            tmp_path,
            instance,
            'contract = 1\n[board]\norg = "acme"\nproject_number = 1\n'
            'ownership_label = ["agent"]\n'
            f'[[repos]]\nid = "{tracker}"\nholds_issues = true\n'
            '[[repos]]\nid = "web"\nholds_code = true\n',
        )
        (tmp_path / "instances" / instance / "overlay.toml").write_text(
            '[checkouts]\nweb = "~/web"\n'
        )

    layout = work_epic_layout(tmp_path)

    assert layout.code == {"acme/issues": ("acme/web",), "acme/tasks": ("acme/web",)}
    assert layout.trackers == {"acme/web": ("acme/issues", "acme/tasks")}
    assert work_epic_layout(tmp_path, strict=True) == layout
    # A project whose manifest does not read is left out, but the strict read a merge with no
    # press takes raises instead of losing its trackers (#5266 review); so does a lost root.
    (tmp_path / "instances" / "three").mkdir()
    (tmp_path / "instances" / "three" / "poller.toml").write_text("contract = [")
    assert work_epic_layout(tmp_path) == layout
    with pytest.raises(OSError):
        work_epic_layout(tmp_path, strict=True)
    # So does an installed project with no manifest, or one that names no organisation or no
    # repositories (it parses, but cannot say who may claim a branch).
    no_org = 'contract = 1\n[[repos]]\nid = "web"\n'
    for text in (None, no_org, 'contract = 1\n[board]\norg = "acme"\n'):
        manifest = tmp_path / "instances" / "three" / "poller.toml"
        manifest.unlink(missing_ok=True)
        if text is not None:
            manifest.write_text(text)
        assert work_epic_layout(tmp_path) == layout
        with pytest.raises(OSError):
            work_epic_layout(tmp_path, strict=True)
    with pytest.raises(OSError):
        work_epic_layout(tmp_path / "gone", strict=True)


def test_a_tracker_in_two_projects_branches_where_its_brief_says_the_code_is(tmp_path):
    """One tracker named by two projects with different code: the epic branch goes in the
    same project's code repositories whose checkouts the brief lists (#5250)."""
    from agentdeck.poller_ops import work_code_checkouts, work_epic_layout

    for instance, repo in (("one", "web"), ("two", "api")):
        _manifest(
            tmp_path,
            instance,
            'contract = 1\n[board]\norg = "acme"\nproject_number = 1\n'
            'ownership_label = ["agent"]\n'
            '[[repos]]\nid = "issues"\nholds_issues = true\n'
            f'[[repos]]\nid = "{repo}"\nholds_code = true\n',
        )
        (tmp_path / "instances" / instance / "overlay.toml").write_text(
            f'[checkouts]\n{repo} = "~/{repo}"\n'
        )

    assert work_code_checkouts(tmp_path)["acme/issues"] == ("~/web",)
    assert work_epic_layout(tmp_path).code["acme/issues"] == ("acme/web",)
    # A first project that names no checkout leaves the choice to the next one, as the
    # brief's list does.
    (tmp_path / "instances" / "one" / "overlay.toml").write_text("")
    assert work_code_checkouts(tmp_path)["acme/issues"] == ("~/api",)
    assert work_epic_layout(tmp_path).code["acme/issues"] == ("acme/api",)


@pytest.mark.parametrize("branch", ["", "epic/5"])
async def test_opted_in_auto_uses_only_listed_accounts_and_waits_for_the_issue(
    tmp_path, startable, monkeypatch, branch
):
    from agentdeck.db import StartChoice
    from agentdeck.providers import PROVIDERS

    app, db, injector = fake_app(tmp_path)
    _accounts(app, "claude_code:main", "codex:allowed", "codex:other")
    monkeypatch.setattr(PROVIDERS["codex"], "can_start_session", lambda account: True)
    worker = '[worker]\naccount="codex:allowed"\ncodex_work=true\nmodel="gpt-6.3-astra"'
    if branch:

        async def parent(repository, number, layout):
            return EpicBase(branch=branch, epic=f"{ISSUE}#5")

        monkeypatch.setattr(work_start, "epic_base", parent)
    _switched(tmp_path / "poller", "agentdeck", worker)
    assert work_start.start_account(app, ISSUE).key == "codex:allowed"
    for pick in (StartChoice(model="opus"), StartChoice(effort="high")):
        assert work_start.chosen_account(app, ISSUE, pick) is None
    assert await work_start.start_before_issue(app, ISSUE, request="labels", press="p") is None
    assert not injector.calls
    old_work = f"github_issue:{ISSUE}#8"
    old = start_action_id(old_work)
    db.reserve_work_action(old, old_work, "new_chat")
    db.settle_work_action(old, "failed", "no early start")
    assert await start_work_agent(app, ISSUE, 8) == "already started"
    assert not injector.calls
    declined = f"github_issue:{ISSUE}#9"
    action = start_action_id(declined)
    db.reserve_work_action(action, declined, "new_chat")
    db.settle_work_action(action, "failed", "early start declined")
    assert await start_work_agent(app, ISSUE, 9) == "started"
    assert injector.calls[0]["account"] == "codex:allowed"
    assert injector.calls[0]["model"] == "gpt-6.3-astra"
    assert app.state.runtime_asked[0]["base_ref"] == (branch or "master")
    if branch:
        assert f"--base {branch}" in injector.calls[0]["message"]
    assert await start_work_agent(app, ISSUE, 9) == "already started"
    assert len(injector.calls) == 1
    _switched(tmp_path / "poller", "agentdeck", worker.replace("true", '"yes"'))
    assert work_start.start_account(app, ISSUE) is None
    _switched(tmp_path / "poller", "agentdeck", "[worker]\ncodex_work=true")
    assert work_start.start_account(app, ISSUE).key == "claude_code:main"


@pytest.mark.parametrize("broken", ["inventory", "manifest"])
async def test_unknown_policy_cannot_release_an_uncertain_press(
    tmp_path, startable, monkeypatch, broken
):
    app, db, injector = fake_app(tmp_path)
    root = tmp_path / "poller"
    _switched(root, "agentdeck", '[worker]\naccount="codex:only"\ncodex_work=true')
    if broken == "manifest":
        (root / "instances/agentdeck/poller.toml").write_text("[broken")
    else:
        original = Path.iterdir

        def unreadable(path):
            if path == root / "instances":
                raise PermissionError
            return original(path)

        monkeypatch.setattr(Path, "iterdir", unreadable)
    work = f"github_issue:{ISSUE}#8"
    action = start_action_id(work)
    db.reserve_work_action(action, work, "new_chat")
    db.settle_work_action(action, "failed", "no early start")
    assert work_start.work_accounts(app, ISSUE) is None
    assert work_start.work_accounts(app, ISSUE, providers=work_start.PICK_PROVIDERS) is None
    assert await start_work_agent(app, ISSUE, 8) == "no account"
    assert db.work_action(action).result == "no early start"
    assert not injector.calls
