from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from types import SimpleNamespace

import pytest

from agentdeck import sqlite_open
from agentdeck.gh_shim import install, limits, main
from agentdeck.gh_shim.classify import classify, credential_identity
from agentdeck.github_cache import GitHubLookup, GitHubMetadataCache
from agentdeck.poller_engine import rate_limits

PLENTY = json.dumps({"resources": {"core": {"remaining": 4000}, "graphql": {"remaining": 4000}}})
NEARLY_GONE = json.dumps(
    {"resources": {"core": {"remaining": 600}, "graphql": {"remaining": 4000}}}
)


class FakeGh:
    """Stands in for the real binary, recording what was actually asked of it."""

    def __init__(self, answer="ISSUE BODY", code=0, rate_limit=PLENTY):
        self.answer = answer
        self.code = code
        self.rate_limit = rate_limit
        self.calls: list[list[str]] = []
        # A label the repository lacks, as `gh issue create` refuses it before writing.
        self.refuse_labels = False

    def __call__(self, argv, environment, *, stderr_seen=None, kind="", quiet=False):
        self.calls.append(list(argv))
        if self.refuse_labels and "--label" in argv:
            if stderr_seen is not None:
                stderr_seen.append("could not add label: 'agent' not found\n")
            return (1, "")
        if argv[:2] == ["api", "user"]:
            return (0, '{"id":20142828}')
        if argv[:2] == ["api", "installation/repositories?per_page=1"]:
            return (0, '{"total_count":1}')
        if argv[:2] == ["api", "rate_limit"]:
            return (0, self.rate_limit)
        if argv and argv[0] == "api" and "--include" in argv:
            resource = "graphql" if "graphql" in argv else "core"
            payload = json.loads(self.rate_limit)
            remaining = payload["resources"][resource]["remaining"]
            return (
                0,
                f"x-ratelimit-resource: {resource}\n"
                f"x-ratelimit-remaining: {remaining}\n\n{{}}",
            )
        return (self.code, self.answer)

    @property
    def reads(self) -> list[list[str]]:
        probes = (
            ["api", "rate_limit"],
            ["api", "user"],
            ["api", "installation/repositories?per_page=1"],
        )
        return [
            call
            for call in self.calls
            if call[:2] not in probes and "--include" not in call
        ]


# Every variable the shim reads, so no test in this file inherits one from the host it runs on.
# The leak that made this necessary: a deck-owned worker carries `AGENTDECK_GH_CONSUMER`, and
# `session_identity` prefers it over the session key — so the two-sessions test set a session key
# that was silently ignored, both halves spent from one bucket, and the second read was refused.
# It passed in CI, whose environment is bare, and failed for exactly the agents validating changes
# on this host (#1112). The floors and the budget have the same reach; they are just not set here.
_SHIM_ENVIRONMENT = (
    "AGENTDECK_DONE",
    "CODEX_HOME",
    "CODEX_THREAD_ID",
    "CLAUDE_CODE_SESSION_ID",
    "GH_REPO",
    "GH_HOST",
    "AGENTDECK_GH_CONSUMER",
    "AGENTDECK_GH_CORE_FLOOR",
    "AGENTDECK_GH_FETCH_BUDGET",
    "AGENTDECK_GH_FETCH_BURST",
    "AGENTDECK_GH_FRESH",
    "AGENTDECK_GH_GRAPHQL_FLOOR",
    "AGENTDECK_GH_SHIM_ACTIVE",
    # Not AGENTDECK_GH_SHIM_DIR: conftest points it at scratch, and unset it is the live shim.
    "AGENTDECK_GITHUB_CACHE",
    "AGENTDECK_NO_OWNER_LABEL",
    "AGENTDECK_POLLER_ROOT",
    "AGENTDECK_SESSION_KEY",
    # Read by `gh issue create` to tell the deck it filed one: never this host's live deck.
    "AGENTDECK_URL",
)


@pytest.fixture(autouse=True)
def _no_inherited_shim_environment(monkeypatch):
    for name in _SHIM_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    # Nor a rate-limit reading an earlier test's call left in this process (#5198).
    monkeypatch.setattr(main, "_LIVE_READINGS", {})


@pytest.fixture
def shim(tmp_path, monkeypatch):
    # The fixtures' owner `o` speaks as the agent account (#2289): an owner the map does not
    # name is refused before the real `gh` is ever reached.
    accounts = tmp_path / "github-authority.toml"
    accounts.write_text('[owners]\no = "agent"\n', encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_GITHUB_AUTHORITY_FILE", str(accounts))
    monkeypatch.setenv("AGENTDECK_GITHUB_CACHE", str(tmp_path / "github.sqlite3"))
    monkeypatch.setenv("AGENTDECK_GH_SHIM_DIR", str(tmp_path / "shim"))
    monkeypatch.setenv("AGENTDECK_SESSION_KEY", "acct:session")
    # An empty poller root, so `gh issue create` never reads this host's real manifests.
    monkeypatch.setenv("AGENTDECK_POLLER_ROOT", str(tmp_path / "poller"))
    monkeypatch.setattr(
        "agentdeck.gh_shim.classify.repo_identity", lambda **_: "git@github.com:o/r.git"
    )
    gh = FakeGh()
    monkeypatch.setattr(main, "_run_real", gh)
    return gh


def test_the_same_read_twice_costs_one_api_call(shim, capsys):
    first = main.main(["issue", "view", "814"])
    second = main.main(["issue", "view", "814"])

    assert (first, second) == (0, 0)
    assert len(shim.reads) == 1
    assert capsys.readouterr().out == "ISSUE BODY" * 2


def test_a_worker_can_demand_its_own_write_back(shim, monkeypatch):
    main.main(["issue", "view", "814"])
    shim.answer = "EDITED BODY"
    monkeypatch.setenv("AGENTDECK_GH_FRESH", "1")

    assert main.main(["issue", "view", "814"]) == 0
    assert len(shim.reads) == 2


def test_the_fresh_flag_is_stripped_before_gh_sees_it(shim):
    main.main(["issue", "view", "814", main.FRESH_FLAG])

    assert shim.reads == [["issue", "view", "814"]]


def test_a_write_passes_through_and_makes_its_reads_stale(shim, capsys):
    main.main(["issue", "view", "814"])
    shim.answer = "COMMENTED"
    assert main.main(["issue", "comment", "814", "--body", "hi"]) == 0
    shim.answer = "NEW BODY"
    main.main(["issue", "view", "814"])

    assert capsys.readouterr().out.endswith("NEW BODY")
    assert len(shim.reads) == 3  # first read, the write itself, the re-read


def test_github_not_the_poller_lease_decides_whether_a_worker_write_succeeds(shim):
    """#2152: an ordinary comment or follow-up issue from a poller worker is not gated on its
    lease. The shim passes it through, and GitHub's own answer — a refusal included — is the
    worker's answer."""
    assert main.main(["issue", "comment", "814", "--body", "documentary"]) == 0
    assert main.main(["issue", "create", "--title", "Follow-up", "--body", "From #814"]) == 0

    shim.code, shim.answer = 1, "HTTP 403: Resource not accessible by integration"
    assert main.main(["issue", "comment", "814", "--body", "denied"]) == 1
    assert ["issue", "comment", "814", "--body", "denied"] in shim.calls


def test_linking_a_sub_issue_under_a_sub_issue_is_refused_and_names_the_top(
    shim, monkeypatch, capsys
):
    """#5124: an epic's parts are its direct sub-issues only. Linking under an issue that has
    a parent of its own is refused, naming the top issue; under a top issue, or when the
    parent's record cannot be read, the link goes through."""
    parents = {
        "repos/o/r/issues/1828": "https://api.github.com/repos/o/r/issues/1777",
        "repos/o/r/issues/1777": None,
    }
    calls: list = []

    def gh(argv, environment, *, stderr_seen=None, kind="", quiet=False):
        calls.append(list(argv))
        if argv[:2] == ["api", "rate_limit"] or "--include" in argv:
            return shim(argv, environment, kind=kind, quiet=quiet)
        if kind == "read" and argv[1] in parents:
            return (0, json.dumps({"number": 1, "parent_issue_url": parents[argv[1]]}))
        if kind == "read":
            return (1, "")
        return (0, "{}")

    monkeypatch.setattr(main, "_run_real", gh)
    monkeypatch.setattr(main, "repo_identity", lambda **_: "git@github.com:o/r.git")
    link = ["api", "-X", "POST", "repos/o/r/issues/1828/sub_issues", "-F", "sub_issue_id=9"]
    assert main.main(link) == main.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "o/r#1828 is itself a sub-issue of o/r#1777" in err
    assert "under o/r#1777 instead" in err and "Nothing was linked" in err
    assert link not in calls
    # `gh` fills {owner}/{repo} from the checkout, so the same link spelled that way is refused.
    templated = ["api", "-X", "POST", "repos/{owner}/{repo}/issues/1828/sub_issues", "-F", "x=9"]
    assert main.main(templated) == main.EXIT_REFUSED
    assert templated not in calls
    # `GH_REPO` names the repository the placeholders stand for, over the checkout's.
    monkeypatch.setattr(main, "repo_identity", lambda **_: "git@github.com:x/y.git")
    assert main.main(templated) == 0
    monkeypatch.setenv("GH_REPO", "O/R")
    assert main.main(templated) == main.EXIT_REFUSED
    monkeypatch.delenv("GH_REPO")
    monkeypatch.setattr(main, "repo_identity", lambda **_: "git@github.com:o/r.git")
    # An unread grandparent names no top it cannot vouch for.
    parents["repos/o/r/issues/1777"] = "https://api.github.com/repos/o/r/issues/1700"
    assert main.main(link) == main.EXIT_REFUSED
    assert "under the top issue above o/r#1700 instead" in capsys.readouterr().err
    parents["repos/o/r/issues/1777"] = None
    # A refresh refused at the quota floor serves the cached parent as maybe stale: unread,
    # so the link goes through rather than trusting a parent that may since be gone.
    with monkeypatch.context() as floor:
        floor.setattr(main, "_quota", lambda *_: SimpleNamespace(below_floor=lambda: "low"))
        assert main.main(link) == 0 and link in calls

    for through in (
        ["api", "-X", "POST", "repos/o/r/issues/1777/sub_issues", "-F", "sub_issue_id=9"],
        ["api", "repos/o/r/issues/5/sub_issues", "-F", "sub_issue_id=9"],  # unread parent
    ):
        assert main.main(through) == 0
        assert through in calls


def test_below_the_floor_a_cached_answer_is_served_as_stale(shim, capsys, monkeypatch):
    main.main(["issue", "view", "814"])
    monkeypatch.setattr(limits, "LIMITS_TTL_S", 0.0)
    shim.rate_limit = NEARLY_GONE
    shim.answer = "NEVER FETCHED"

    code = main.main(["issue", "view", "814", main.FRESH_FLAG])
    captured = capsys.readouterr()

    assert code == 0
    assert captured.out.endswith("ISSUE BODY")
    assert "may be stale" in captured.err
    assert "600" in captured.err
    assert "untrusted /rate_limit cold-start estimate" in captured.err


def test_below_the_floor_with_nothing_cached_fails_loudly(shim, capsys):
    shim.rate_limit = NEARLY_GONE

    code = main.main(["issue", "view", "999"])
    captured = capsys.readouterr()

    assert code == main.EXIT_REFUSED
    assert captured.out == ""
    assert "unknown, not empty" in captured.err
    assert shim.reads == []


def test_real_response_headers_override_the_rate_limit_payload(shim, capsys):
    # The shim keys its quota on the authority it chose for `o/r`, the agent account.
    environment = {"GH_TOKEN": "test-agent-token", "AGENTDECK_GITHUB_AUTHORITY": "agent"}
    credential = credential_identity(environment)
    store = rate_limits.RateLimitStore()
    store.bind(credential, "20142828")
    store.record_headers(
        credential,
        (
            rate_limits.Reading(
                resource="core", remaining=0, used=5000, limit=5000
            ),
        ),
    )

    code = main.main(["issue", "view", "999"])
    captured = capsys.readouterr()

    assert code == main.EXIT_REFUSED
    assert shim.reads == []
    assert "response headers from a real GitHub call" in captured.err


def test_api_debug_trace_is_removed_while_rate_headers_are_kept():
    debug = """ordinary warning before
[git remote -v]
[git config --get-regexp ^remote\\..*\\.gh-resolved$]
* Request at now
> Authorization: token secret
< HTTP/2.0 403 Forbidden
< X-RateLimit-Limit: 5000
< X-RateLimit-Remaining: 0
< X-RateLimit-Used: 5000
< X-RateLimit-Resource: core
* Request took 10ms
gh: API rate limit exceeded (HTTP 403)
"""

    clean, readings = rate_limits.strip_api_trace(debug, now=123.0)

    assert clean == "ordinary warning before\ngh: API rate limit exceeded (HTTP 403)\n"
    assert readings == (
        rate_limits.Reading(
            resource="core",
            remaining=0,
            used=5000,
            limit=5000,
            observed_at=123.0,
        ),
    )
    assert "secret" not in clean


def test_two_credentials_bound_to_one_user_share_the_real_reading(tmp_path):
    store = rate_limits.RateLimitStore(tmp_path / "quota.sqlite3")
    store.bind("token-a", "20142828", now=100.0)
    store.record_headers(
        "token-a",
        (rate_limits.Reading(resource="core", remaining=17, observed_at=100.0),),
    )
    store.bind("token-b", "20142828", now=101.0)

    shared = store.read("token-b", now=101.0)
    assert shared["core"].remaining == 17
    assert shared["core"].source == rate_limits.HEADER_SOURCE


def test_cold_start_estimate_replaces_only_a_stale_real_reading(tmp_path):
    store = rate_limits.RateLimitStore(tmp_path / "quota.sqlite3")
    store.record_headers(
        "token",
        (rate_limits.Reading(resource="graphql", remaining=10, observed_at=100.0),),
    )
    payload = {"resources": {"graphql": {"remaining": 4000}}}

    store.record_estimate("token", payload, now=110.0)
    assert store.read("token", now=110.0)["graphql"].remaining == 10

    store.record_estimate("token", payload, now=131.0)
    reading = store.read("token", now=131.0)["graphql"]
    assert reading.remaining == 4000
    assert reading.source == rate_limits.ESTIMATE_SOURCE


def test_the_hosts_own_shim_environment_never_reaches_a_test():
    """#1112: a deck-owned worker's `AGENTDECK_GH_CONSUMER` silently decided a test's outcome.

    Guards the isolation itself, so removing the autouse fixture fails here rather than in
    whichever test happens to read the variable the host has set.
    """
    assert [name for name in _SHIM_ENVIRONMENT if name in os.environ] == []


def test_an_exhausted_session_bucket_stops_that_worker_only(shim, monkeypatch, capsys):
    """The small cap holds until real headers show headroom, then lifts to the burst (#4052)."""
    monkeypatch.setenv("AGENTDECK_GH_FETCH_BUDGET", "2")
    monkeypatch.setenv("AGENTDECK_GH_FETCH_BURST", "3")

    # Cold start: PLENTY comes only from the untrusted /rate_limit estimate.
    assert main.main(["issue", "view", "1"]) == 0
    assert main.main(["issue", "view", "2"]) == 0
    refused = main.main(["issue", "view", "3"])
    assert refused == main.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "already made 2 live GitHub reads" in err
    assert "counts calls, not items" in err and "--limit 200" in err

    header = rate_limits.HEADER_SOURCE
    plenty = limits.RateLimits(core=4000, graphql=4000, core_source=header, graphql_source=header)
    monkeypatch.setattr(main, "_quota", lambda *_: plenty)
    assert main.main(["issue", "view", "3"]) == 0
    assert main.main(["issue", "view", "4"]) == main.EXIT_REFUSED
    assert "already made 3 live GitHub reads" in capsys.readouterr().err

    path = limits.Path(os.environ["AGENTDECK_GITHUB_CACHE"])
    budget = limits.FetchBudget(path)
    tight = limits.RateLimits(core=2999, graphql=4000, core_source=header, graphql_source=header)
    assert (budget.cap(plenty), budget.cap(tight)) == (3, 2)
    # Unknown quota is not headroom, and a burst set below the base never shrinks it.
    assert budget.cap(limits.RateLimits(core=4000, core_source=header)) == 2
    assert limits.FetchBudget(path, burst=1).cap(plenty) == 2
    # An operator's own budget with no burst of its own stays the ceiling; with none, 120/600.
    monkeypatch.delenv("AGENTDECK_GH_FETCH_BURST")
    assert limits.FetchBudget(path).cap(plenty) == 2
    monkeypatch.delenv("AGENTDECK_GH_FETCH_BUDGET")
    assert limits.FetchBudget(path).cap(plenty) == 600

    monkeypatch.setenv("AGENTDECK_SESSION_KEY", "acct:other-session")
    assert main.main(["issue", "view", "3"]) == 0


@pytest.fixture
def codex_state(tmp_path, monkeypatch):
    monkeypatch.setenv(limits.CONSUMER_ENV, "codex:main")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", "a")
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite", isolation_level=None)) as db:
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, source TEXT NOT NULL)")
        db.execute(
            "CREATE TABLE thread_spawn_edges (child_thread_id TEXT PRIMARY KEY, "
            "parent_thread_id TEXT NOT NULL, status TEXT NOT NULL)"
        )
        db.execute("INSERT INTO threads VALUES ('a','vscode'), ('b','appServer')")
        for child, parent in [("helper", "a"), ("nested", "helper"), ("cycle", "cycle")]:
            source = {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}}
            db.execute("INSERT INTO threads VALUES (?,?)", (child, json.dumps(source)))
            db.execute("INSERT INTO thread_spawn_edges VALUES (?,?,'running')", (child, parent))
        db.execute("ALTER TABLE threads ADD COLUMN rollout_path TEXT")
        yield db


def _last_slot(tmp_path, key):
    path = tmp_path / "github.sqlite3"
    GitHubMetadataCache(path)
    limits.FetchBudget(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("INSERT INTO gh_shim_budget_v1 VALUES (?, ?, 119)", (key, time.time()))


@pytest.mark.parametrize("fresh", [True, False])
@pytest.mark.parametrize("other_first", [True, False])
def test_codex_only_helpers_share_a_chats_limit(
    shim, codex_state, tmp_path, monkeypatch, fresh, other_first
):
    _last_slot(tmp_path, "codex:main:a")
    assert main.main(["issue", "view", "1"]) == 0
    assert main.main(["issue", "view", "1"]) == 0  # cache hit
    reads = [("a", main.EXIT_REFUSED), ("b", 0)]
    if other_first:
        reads.reverse()
    for thread, expected in reads:
        monkeypatch.setenv("CODEX_THREAD_ID", thread)
        args = ["issue", "view", "2" if thread == "a" else "3"]
        assert main.main(args + (["--agentdeck-fresh"] if fresh else [])) == expected
    for thread in ("helper", "nested"):
        monkeypatch.setenv("CODEX_THREAD_ID", thread)
        assert main.main(["issue", "view", "4", "-R", "o/other"]) == main.EXIT_REFUSED
    assert len(shim.reads) == 2
    assert main.main(["issue", "comment", "1", "--body", "ok"]) == 0
    totals = limits.CallAccounting(tmp_path / "github.sqlite3").totals(since=0)
    assert ("codex:main", "read", 2) in totals
    assert ("codex:main", "write", 1) in totals
    monkeypatch.setattr(main, "_quota", lambda *_: limits.RateLimits(core=1))
    for thread in ("a", "b"):
        monkeypatch.setenv("CODEX_THREAD_ID", thread)
        assert main.main(["issue", "view", "5"]) == main.EXIT_REFUSED
    assert [r["cause"] for r in _logged(tmp_path, "refused")][-2:] == ["quota", "quota"]


def test_codex_last_slot_is_shared_across_read_routes(shim, codex_state, tmp_path, monkeypatch):
    _last_slot(tmp_path, "codex:main:a")
    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    monkeypatch.setattr(main, "_quota", lambda *_: limits.RateLimits())
    start = Barrier(2, timeout=30)  # 1 s broke on a loaded host (#5527)

    def read(thread):
        env = dict(os.environ, CODEX_THREAD_ID=thread)
        args = ["issue", "view", "1" if thread == "a" else "2"]
        decision = classify(args, environment=env, remote="git@github.com:o/r.git")
        start.wait()
        return main._read(decision, args, env, cache, fresh=thread == "a")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(read, ["a", "helper"])) == [0, main.EXIT_REFUSED]
    assert len(shim.reads) == 1


@pytest.mark.parametrize("fresh", [True, False])
def test_budget_timeout_leaves_the_last_slot(shim, codex_state, tmp_path, monkeypatch, fresh):
    _last_slot(tmp_path, "codex:main:a")
    monkeypatch.setattr(main, "CACHE_LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(main, "_quota", lambda *_: limits.RateLimits())
    with closing(sqlite3.connect(tmp_path / "github.sqlite3")) as holder:
        holder.execute("BEGIN IMMEDIATE")
        args = ["issue", "view", "1"]
        assert main.main(args + (["--agentdeck-fresh"] if fresh else [])) == 0
    monkeypatch.setenv("CODEX_THREAD_ID", "helper")
    assert main.main(["issue", "view", "2"]) == 0
    assert main.main(["issue", "view", "3"]) == main.EXIT_REFUSED
    assert len(shim.reads) == 2


def test_codex_state_lock_still_charges_the_account(shim, codex_state, tmp_path, monkeypatch):
    _last_slot(tmp_path, "codex:main")
    codex_state.execute("BEGIN EXCLUSIVE")
    assert main.main(["issue", "view", "1"]) == 0
    monkeypatch.setattr(GitHubMetadataCache, "is_fresh", lambda *_, **__: True)
    assert main.main(["issue", "view", "2"]) == main.EXIT_REFUSED
    codex_state.rollback()
    assert main.main(["issue", "view", "2"]) == 0


def test_guardian_uses_only_its_own_rollout_header(codex_state, tmp_path):
    source = {"subagent": {"other": "guardian"}}
    path = tmp_path / "guardian.jsonl"
    codex_state.execute(
        "INSERT INTO threads VALUES ('guardian', ?, ?)", (json.dumps(source), str(path))
    )
    env = dict(os.environ, CODEX_THREAD_ID="guardian")
    assert limits.budget_identity(env) == "codex:main"
    for thread in ("guardian", "wrong"):
        meta = {"id": thread, "source": source, "parent_thread_id": "helper"}
        path.write_text(json.dumps({"type": "session_meta", "payload": meta}) + "\n")
        expected = "codex:main:a" if thread == "guardian" else "codex:main"
        assert limits.budget_identity(env) == expected


def test_unknown_codex_ancestry_keeps_account_budget(codex_state, tmp_path):
    env = dict(os.environ)
    env.pop("CODEX_THREAD_ID")
    assert limits.budget_identity(env) == "codex:main"
    for thread in ("missing", "cycle"):
        assert limits.budget_identity(dict(env, CODEX_THREAD_ID=thread)) == "codex:main"
    env["CODEX_THREAD_ID"] = "nested"
    assert limits.budget_identity(env) == "codex:main:a"
    for statement in (
        "UPDATE thread_spawn_edges SET parent_thread_id='b' WHERE child_thread_id='helper'",
        "UPDATE threads SET source='{' WHERE id='helper'",
        "DELETE FROM thread_spawn_edges WHERE child_thread_id='helper'",
        "DROP TABLE threads",
    ):
        codex_state.execute(statement)
        assert limits.budget_identity(env) == "codex:main"
    other = tmp_path / "empty"
    other.mkdir()
    assert limits.budget_identity(dict(env, CODEX_HOME=str(other))) == "codex:main"
    assert not list(other.iterdir())


def test_a_watch_loop_is_refused_rather_than_made_cheap(shim, capsys):
    code = main.main(["pr", "checks", "--watch"])

    assert code == main.EXIT_REFUSED
    assert shim.calls == []
    assert "Watching is polling" in capsys.readouterr().err


def test_a_failed_read_is_not_cached_and_its_retry_makes_its_own_call(shim, capsys):
    """A failure is never pinned as an answer, and a retry inside its back-off still asks.

    The back-off used to refuse the retry outright as "GitHub did not answer", which this
    caller had never asked (#3344). The quota floor and the session's hourly budget are what
    protect quota, and both have already passed the retry, so it makes its own one call.
    """
    shim.code, shim.answer = 1, ""
    assert main.main(["issue", "view", "814"]) == 1
    shim.code, shim.answer = 0, "ISSUE BODY"

    assert main.main(["issue", "view", "814"]) == 0
    assert capsys.readouterr().out == "ISSUE BODY"
    assert len(shim.reads) == 2


def _leased_cache(monkeypatch, after_wait):
    """Every resolve finds the key leased; waiting on it gives ``after_wait``."""

    async def leased(self, key, fetch, **_):
        return GitHubLookup(None, False, reason="leased")

    monkeypatch.setattr(GitHubMetadataCache, "resolve", leased)
    monkeypatch.setattr(GitHubMetadataCache, "wait_for", lambda self, key, timeout_s: after_wait)


def test_a_read_another_process_is_fetching_waits_for_its_answer(shim, monkeypatch, capsys):
    """Leased with nothing cached: the other fetch's answer is served, no call made (#3344)."""
    _leased_cache(monkeypatch, GitHubLookup({"code": 0, "stdout": "THEIRS"}, True))

    assert main.main(["issue", "view", "814"]) == 0
    assert capsys.readouterr().out == "THEIRS"
    assert shim.reads == []


def test_a_read_still_leased_after_waiting_is_refused_as_github_not_quota(
    shim, tmp_path, monkeypatch, capsys
):
    _leased_cache(monkeypatch, GitHubLookup(None, False, reason="leased"))

    assert main.main(["issue", "view", "814"]) == main.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "still running after 15 s" in err
    assert "quota is fine" in err and "wait for quota" not in err
    logged = [
        json.loads(line)
        for line in (tmp_path / main.FAILURE_LOG_NAME).read_text().splitlines()
    ]
    assert [(entry["kind"], entry["cause"]) for entry in logged] == [("refused", "github")]


@pytest.fixture
def held_cache(shim, monkeypatch):
    """The shim's cache file with another process holding its write lock (#5198)."""
    monkeypatch.setattr(main, "CACHE_LOCK_WAIT_S", 0.1)
    monkeypatch.setattr(GitHubMetadataCache, "LOOP_WAIT_S", 0.05)
    path = os.environ["AGENTDECK_GITHUB_CACHE"]
    GitHubMetadataCache(limits.Path(path))  # the file and its tables, in WAL
    holder = sqlite3.connect(path, isolation_level=None)

    def hold():
        holder.execute("BEGIN IMMEDIATE")

    yield hold
    if holder.in_transaction:
        holder.execute("ROLLBACK")
    holder.close()


def _logged(tmp_path, kind):
    log = tmp_path / main.FAILURE_LOG_NAME
    lines = log.read_text().splitlines() if log.exists() else []
    return [entry for entry in map(json.loads, lines) if entry["kind"] == kind]


def test_a_locked_cache_file_costs_a_read_its_allowance_not_minutes(
    shim, held_cache, tmp_path, capsys, monkeypatch
):
    """#5198: a lock held for minutes stalled every worker's `gh` until its caller gave up.
    One call now waits a fixed allowance in all, says the file was busy, and asks GitHub.

    The waits are checked as handed out, not by the clock: on a loaded host the call's own
    work alone took 1.8 s and failed a one-second limit (#5528). Every wait SQLite is told
    to make is recorded too, so a wait that skips the allowance shows however fast it ran;
    the clock only guards against minutes."""
    granted = []
    told = []
    real_wait = sqlite_open.WaitAllowance.wait
    real_connect = sqlite3.connect

    def wait(allowance, wanted):
        given = real_wait(allowance, wanted)
        granted.append((allowance.busy, given))
        return given

    class Recording(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.replace(" ", "").lower().startswith("pragmabusy_timeout="):
                told.append(int(sql.split("=")[1]) / 1000)
            return super().execute(sql, *args)

    def connect(*args, timeout=5.0, **kwargs):
        told.append(timeout)
        return real_connect(*args, timeout=timeout, factory=Recording, **kwargs)

    def waits_kept_to_the_allowance():
        assert granted and all(given <= main.CACHE_LOCK_WAIT_S for _, given in granted)
        # Once one write met the lock, the rest of the call does not wait at all, and
        # the allowance stays spent: no later write is handed a fresh one.
        first_busy = next((i for i, (busy, _) in enumerate(granted) if busy), None)
        assert first_busy is not None
        assert all(busy and given == 0.0 for busy, given in granted[first_busy:])
        # SQLite itself is never told to wait past the allowance. The invalidation after
        # a `gh` write keeps its own `LOOP_WAIT_S` on purpose (#5198), patched under it.
        assert told and max(told) <= main.CACHE_LOCK_WAIT_S

    monkeypatch.setattr(sqlite_open.WaitAllowance, "wait", wait)
    monkeypatch.setattr(sqlite3, "connect", connect)
    held_cache()
    started = time.monotonic()
    assert main.main(["issue", "view", "814"]) == 0
    assert time.monotonic() - started < 15.0
    waits_kept_to_the_allowance()
    captured = capsys.readouterr()
    assert captured.out == "ISSUE BODY"
    assert "cache file is busy" in captured.err
    assert [entry["command"] for entry in _logged(tmp_path, "cache-busy")] == ["issue view"]

    granted.clear()
    told.clear()
    started = time.monotonic()
    assert main.main(["issue", "comment", "814", "--body", "secret words"]) == 0
    assert time.monotonic() - started < 15.0
    waits_kept_to_the_allowance()
    err = capsys.readouterr().err
    assert "may be stale until they expire" in err
    # One line per call, however many of its writes met the lock (#5202 review).
    write = _logged(tmp_path, "cache-busy")[1:]
    assert [entry["command"] for entry in write] == ["issue comment"]
    assert write[0]["stale"] and "secret" not in json.dumps(write)


def test_a_busy_calls_log_line_names_the_command_never_its_arguments(
    shim, held_cache, tmp_path
):
    """#5202 review: a read's endpoint and query, or a leading option's value, can carry a
    search or a body, so the log keeps the command's name alone."""
    held_cache()
    shim.answer = "{}"
    assert main.main(["api", "-H", "X-Secret: v", "search/issues?q=secret+plan"]) == 0
    assert main.main(["api", "search/issues?q=secret+plan"]) == 0
    assert main.main(["api", "graphql", "-f", "query=query { secret }"]) == 0
    assert main.main(["--repo", "o/secret", "issue", "view", "9"]) == 0
    logged = _logged(tmp_path, "cache-busy")
    commands = [entry["command"] for entry in logged]
    assert commands == ["api", "api", "api graphql", "issue view"]
    assert "secret" not in json.dumps(logged).lower()


def test_an_unlocked_cache_file_adds_no_note(shim, held_cache, tmp_path, capsys):
    assert main.main(["issue", "view", "814"]) == 0
    assert main.main(["issue", "comment", "814", "--body", "hi"]) == 0
    assert "busy" not in capsys.readouterr().err
    assert _logged(tmp_path, "cache-busy") == []


def test_a_locked_cache_file_still_serves_a_fresh_answer_without_asking(shim, held_cache, capsys):
    assert main.main(["issue", "view", "814"]) == 0
    held_cache()
    shim.answer = "NEVER FETCHED"
    assert main.main(["issue", "view", "814"]) == 0
    assert capsys.readouterr().out == "ISSUE BODY" * 2
    assert len(shim.reads) == 1


def test_a_read_that_looked_fresh_is_still_gated_before_it_asks(
    shim, tmp_path, monkeypatch, capsys
):
    """#5198: a hit skips the gates, so a fetch it ends in after all checks them itself,
    and a refusal there is the floor speaking, not GitHub failing the shared key."""
    monkeypatch.setattr(GitHubMetadataCache, "is_fresh", lambda *_, **__: True)
    shim.rate_limit = NEARLY_GONE

    assert main.main(["issue", "view", "814"]) == main.EXIT_REFUSED
    assert shim.reads == []
    assert "below the worker floor" in capsys.readouterr().err
    assert [entry["cause"] for entry in _logged(tmp_path, "refused")] == ["quota"]

    shim.rate_limit = PLENTY
    monkeypatch.setattr(limits, "LIMITS_TTL_S", 0.0)
    assert main.main(["issue", "view", "814"]) == 0  # no back-off left on the key
    assert len(shim.reads) == 1


def test_the_floor_reads_this_calls_own_headers_when_the_store_cannot_keep_them(
    tmp_path, monkeypatch
):
    """#5198: with the file locked the shared store keeps no reading, so the floor reads
    the headers this process saw itself rather than going unknown."""
    store = rate_limits.RateLimitStore(tmp_path / "github.sqlite3")
    now = time.time()
    main._LIVE_READINGS["cred"] = {
        "core": rate_limits.Reading("core", 600, observed_at=now),
        "graphql": rate_limits.Reading("graphql", 9, observed_at=now - 3600),
    }

    readings = main._fresh_readings(store, "cred")

    assert {name: reading.remaining for name, reading in readings.items()} == {"core": 600}


def test_a_pending_pr_checks_keeps_exit_8_and_is_cached(shim, capsys):
    """Exit 8 with output is an answer, and it is the read workers loop on.

    `_CHECKS_PENDING` in poller_engine/github.py is load-bearing, so the code
    travels with stdout; caching it is what makes the loop cost nothing.
    """
    shim.code, shim.answer = 8, "still running"

    assert main.main(["pr", "checks"]) == 8
    assert main.main(["pr", "checks"]) == 8
    assert capsys.readouterr().out == "still running" * 2
    assert len(shim.reads) == 1


def test_a_shim_launched_gh_never_wraps_itself_again(shim, monkeypatch, capsys):
    monkeypatch.setenv(install.RECURSION_GUARD, "1")

    assert main.main(["issue", "view", "814"]) == 0
    # Straight through, with no quota probe of its own (#4505).
    assert shim.calls == [["issue", "view", "814"]]

    # A second nested shim means the `gh` on PATH calls back into the shim: it
    # refuses, and runs nothing at all.
    monkeypatch.setenv(install.RECURSION_GUARD, "2")
    capsys.readouterr()

    assert main.main(["issue", "view", "814"]) == main.EXIT_NO_GH
    assert shim.calls == [["issue", "view", "814"]]
    assert "2 shims already run above this one" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("call_back", "wrapper_runs"),
    # Clearing the variable costs one more pass: the shims are then counted by process.
    [("", 1), ("env -u AGENTDECK_GH_SHIM_ACTIVE", 2)],
)
def test_a_wrapper_that_calls_back_into_the_shim_fails_once(tmp_path, call_back, wrapper_runs):
    """#4505: a `gh` wrapper ahead of the real binary that `exec`s the shim looped
    shim -> wrapper -> shim without end. Now the second nested shim refuses, even
    when the wrapper clears the shim's variable before calling it back."""
    src = os.path.dirname(os.path.dirname(os.path.dirname(main.__file__)))
    shim_dir, wrap_dir, real_dir = (tmp_path / name for name in ("shim", "wrap", "real"))
    for directory in (shim_dir, wrap_dir, real_dir):
        directory.mkdir()
    runs = tmp_path / "wrapper-runs"
    scripts = {
        shim_dir / "gh": (
            f"#!/bin/sh\n{install._MARKER}\n"
            f'exec {sys.executable} -m agentdeck.gh_shim "$@"\n'
        ),
        wrap_dir / "gh": (
            f'#!/bin/sh\necho run >> {runs}\nexec {call_back} {shim_dir / "gh"} "$@"\n'
        ),
        real_dir / "gh": "#!/bin/sh\necho REAL\n",
    }
    for path, text in scripts.items():
        path.write_text(text)
        path.chmod(0o755)
    environment = {
        "PATH": os.pathsep.join([str(shim_dir), str(wrap_dir), str(real_dir), "/usr/bin", "/bin"]),
        "PYTHONPATH": src,
        "HOME": str(tmp_path),
        "AGENTDECK_GH_SHIM_DIR": str(shim_dir),
        "AGENTDECK_GITHUB_CACHE": str(tmp_path / "github.sqlite3"),
        # A nested shim, as a worker's `gh` call reaches it through the outer one.
        install.RECURSION_GUARD: "1",
    }

    done = subprocess.run(
        [shim_dir / "gh", "issue", "view", "1"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert done.returncode == main.EXIT_NO_GH
    assert "REAL" not in done.stdout
    assert done.stderr.count("2 shims already run above this one") == 1
    assert runs.read_text().splitlines() == ["run"] * wrapper_runs
    logged = [
        json.loads(line)
        for line in (tmp_path / main.FAILURE_LOG_NAME).read_text().splitlines()
    ]
    assert [entry["kind"] for entry in logged] == ["loop"] + ["recursive"] * wrapper_runs


def test_the_shim_installs_itself_first_on_a_workers_path(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_GH_SHIM_DIR", str(tmp_path / "shim"))
    environment = {"PATH": "/usr/bin:/bin"}

    path = install.worker_path(environment)

    assert path.split(os.pathsep)[0] == str(tmp_path / "shim")
    assert path.split(os.pathsep)[1:] == ["/usr/bin", "/bin"]
    generated = tmp_path / "shim" / "gh"
    assert os.access(generated, os.X_OK)
    assert "agentdeck.gh_shim" in generated.read_text()


def test_installing_twice_does_not_stack_the_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_GH_SHIM_DIR", str(tmp_path / "shim"))
    once = install.worker_path({"PATH": "/usr/bin"})

    assert install.worker_path({"PATH": once}) == once


def test_installing_from_a_worktree_uses_the_stable_checkout_interpreter(
    tmp_path, monkeypatch
):
    checkout = tmp_path / "agentdeck"
    worktree = checkout / ".worktrees" / "issue-926"
    module = worktree / "src" / "agentdeck" / "gh_shim" / "install.py"
    (worktree / "pyproject.toml").parent.mkdir(parents=True)
    (worktree / "pyproject.toml").touch()
    stable_python = checkout / ".venv" / "bin" / "python"
    stable_python.parent.mkdir(parents=True)
    stable_python.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\"\n")
    stable_python.chmod(0o755)
    worktree_python = worktree / ".venv" / "bin" / "python"
    monkeypatch.setattr(install, "__file__", str(module))
    monkeypatch.setattr(install.sys, "executable", str(worktree_python))

    directory = install.ensure_shim(tmp_path / "shim")

    assert directory == tmp_path / "shim"
    launcher = (directory / "gh").read_text()
    assert str(stable_python) in launcher
    assert str(worktree_python) not in launcher
    shutil.rmtree(worktree)
    result = subprocess.run(
        [directory / "gh", "api", "user"], check=True, capture_output=True, text=True
    )
    assert result.stdout == "-m agentdeck.gh_shim api user\n"


def test_a_worktree_interpreter_is_never_written_without_a_stable_venv(
    tmp_path, monkeypatch
):
    checkout = tmp_path / "agentdeck"
    worktree = checkout / ".worktrees" / "issue-926"
    module = worktree / "src" / "agentdeck" / "gh_shim" / "install.py"
    (worktree / "pyproject.toml").parent.mkdir(parents=True)
    (worktree / "pyproject.toml").touch()
    worktree_python = worktree / ".venv" / "bin" / "python"
    monkeypatch.setattr(install, "__file__", str(module))
    monkeypatch.setattr(install.sys, "executable", str(worktree_python))

    directory = install.ensure_shim(tmp_path / "shim")

    assert directory is None
    assert not (tmp_path / "shim" / "gh").exists()


def test_the_real_gh_is_found_past_the_shims_own_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_GH_SHIM_DIR", str(tmp_path / "shim"))
    install.ensure_shim()
    elsewhere = tmp_path / "bin"
    elsewhere.mkdir()
    genuine = elsewhere / "gh"
    genuine.write_text("#!/bin/sh\n")
    genuine.chmod(0o755)

    found = install.real_gh(
        {"PATH": os.pathsep.join([str(tmp_path / "shim"), str(elsewhere)])}
    )

    assert found == str(genuine)

    # #4066: a shim in a directory `shim_dir` does not name (the host's, while the
    # tests point the variable at scratch) is skipped too, not run as the real `gh`.
    host = install.ensure_shim(tmp_path / "host-shim")
    found = install.real_gh({"PATH": os.pathsep.join([str(host), str(elsewhere)])})

    assert found == str(genuine)


def test_an_unreadable_quota_is_unknown_and_does_not_fence_the_worker():
    assert limits.RateLimits().below_floor() == ""
    assert limits.parse_rate_limit_headers("nonsense") == limits.RateLimits()


def test_real_response_headers_report_the_budget_github_enforced():
    parsed = limits.parse_rate_limit_headers(
        "HTTP/2 200\nX-RateLimit-Resource: core\nX-RateLimit-Remaining: 0\n\n{}",
        "x-ratelimit-resource: graphql\nx-ratelimit-remaining: 321\n",
    )

    assert parsed == limits.RateLimits(
        core=0,
        graphql=321,
        core_source=rate_limits.HEADER_SOURCE,
        graphql_source=rate_limits.HEADER_SOURCE,
    )


def test_real_calls_are_counted_by_consumer_and_kind(shim, tmp_path, monkeypatch):
    monkeypatch.setenv(limits.CONSUMER_ENV, "claude_code:main:issue-914")
    main.main(["issue", "view", "914"])
    main.main(["issue", "comment", "914", "--body", "done"])

    accounting = limits.CallAccounting(tmp_path / "github.sqlite3")
    assert accounting.totals(since=0) == [
        ("claude_code:main:issue-914", "quota-probe", 2),
        ("claude_code:main:issue-914", "read", 1),
        ("claude_code:main:issue-914", "write", 1),
    ]
    # #4894: the shim and the poller's rate-limit store share the cache file; on it in WAL
    # their commits do not each wait on the disk, and on one still in the old mode they do.
    from agentdeck.poller_engine import rate_limits

    stores = (
        accounting,
        limits.FetchBudget(tmp_path / "github.sqlite3"),
        rate_limits.RateLimitStore(tmp_path / "github.sqlite3"),
    )
    for store in stores:
        assert store._connect().execute("PRAGMA synchronous").fetchone() == (1,)
    old_mode = tmp_path / "old.sqlite3"
    for store in (limits.CallAccounting(old_mode), limits.FetchBudget(old_mode)):
        assert store._connect().execute("PRAGMA synchronous").fetchone() == (2,)


def test_named_consumer_is_preferred_to_session_and_process_group(monkeypatch):
    monkeypatch.setenv(limits.CONSUMER_ENV, "codex:main")
    monkeypatch.setenv("AGENTDECK_SESSION_KEY", "wrong-session")

    assert limits.session_identity() == "codex:main"


def test_gh_run_watch_is_refused_even_though_it_carries_no_watch_flag(shim, capsys):
    """`run watch` *is* the wait, with no flag to spot it by.

    It is not a cacheable read, so without naming it outright it would fall to
    the passthrough branch and run as an unbounded, ungated poll.
    """
    assert main.main(["run", "watch", "123"]) == main.EXIT_REFUSED
    assert shim.calls == []
    assert "poll, not a read" in capsys.readouterr().err


def test_a_graphql_query_is_bounded_but_a_graphql_mutation_passes_through(shim):
    query = "query=query{repository(name:\"r\"){id}}"
    assert main.main(["api", "graphql", "-f", query]) == 0
    assert main.main(["api", "graphql", "-f", query]) == 0
    assert len(shim.reads) == 1  # gated and cached, not waved through as a write

    mutation = "query=mutation{addComment(input:{}){id}}"
    assert main.main(["api", "graphql", "-f", mutation]) == 0
    assert main.main(["api", "graphql", "-f", mutation]) == 0
    assert len(shim.reads) == 3  # every mutation reaches GitHub

    # A mutation behind a comment or a second operation, or behind `--paginate`
    # (which no longer hides `graphql`, #5262), is still a write.
    for argv in (
        ["api", "graphql", "-f", "query=# note\nmutation{addComment(input:{}){id}}"],
        ["api", "graphql", "-f", "query=query A{viewer{login}} mutation B{x}",
         "-f", "operationName=B"],
        ["api", "--paginate", "graphql", "-f", mutation],
        # Attached field flags behind a boolean flag (#5263 review).
        ["api", "--include", "graphql", "-fquery=mutation{addComment(input:{}){id}}"],
        ["api", "--include", "graphql", "-Fquery=@mutation.graphql"],
        ["api", "--include", "graphql", "-XPOST", "-f", "query=query{x}"],
    ):
        assert classify(argv, remote="").kind == "write", argv
    # A variable that only mentions the word is not a mutation (#5263 review).
    search = ["api", "graphql", "-f", "query=query($q:String!){search(query:$q){x}}",
              "-f", "q=fix mutation handling"]
    assert classify(search, remote="").kind == "read"
    attached = ["api", "--include", "graphql", "-fquery=query{viewer{login}}"]
    assert classify(attached, remote="").kind == "read"


def test_search_comments_takes_a_value_so_two_searches_never_share_a_key():
    """`--comments` is a count filter in `search issues`/`prs`, a switch in `view` (#5263)."""
    for verb in ("issues", "prs"):
        first = classify(["search", verb, "3", "--comments", "5"], remote="")
        second = classify(["search", verb, "--comments", "3", "5"], remote="")
        assert first.kind == second.kind == "read"
        assert first.key != second.key, verb


def test_a_flag_value_is_never_mistaken_for_the_subcommand(shim):
    decision = classify(
        ["--repo", "o/x", "pr", "view", "5"],
        remote="git@github.com:o/r.git",
        environment={"GH_TOKEN": "t"},
    )

    assert (decision.group, decision.verb) == ("pr", "view")


# --- one explicit authority per call, and nothing to fall back to (#2289) ---------------------


class RecordingGh(FakeGh):
    """A fake `gh` that also records the credential each call carried."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.environments: list[dict[str, str]] = []

    def __call__(self, argv, environment, **kwargs):
        self.environments.append(dict(environment))
        return super().__call__(argv, environment, **kwargs)


def test_a_call_about_an_unmapped_owner_is_refused_and_nothing_runs(shim, monkeypatch, capsys):
    monkeypatch.setattr(
        "agentdeck.gh_shim.classify.repo_identity", lambda **_: "git@github.com:stranger/r.git"
    )
    monkeypatch.setenv("GH_TOKEN", "inherited-human-token")

    assert main.main(["issue", "view", "814"]) == main.EXIT_NO_AUTHORITY
    err = capsys.readouterr().err
    assert "no GitHub authority configured for owner stranger" in err
    assert "no other identity is tried" in err
    assert shim.calls == []


def test_a_call_with_no_target_owner_is_refused(shim, monkeypatch, capsys):
    monkeypatch.setattr("agentdeck.gh_shim.classify.repo_identity", lambda **_: "")

    assert main.main(["api", "graphql", "-f", "query={viewer{login}}"]) == 77
    assert "no target owner for gh api graphql" in capsys.readouterr().err
    assert shim.calls == []


def test_the_owners_authority_is_the_only_credential_the_real_gh_sees(tmp_path, shim, monkeypatch):
    recording = RecordingGh()
    monkeypatch.setattr(main, "_run_real", recording)
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        monkeypatch.setenv(name, "inherited-human-token")

    assert main.main(["issue", "comment", "814", "--body", "hi"]) == 0
    environment = recording.environments[-1]
    assert environment["GH_TOKEN"] == environment["GITHUB_TOKEN"] == "test-agent-token"
    assert "GH_ENTERPRISE_TOKEN" not in environment
    assert environment["AGENTDECK_GITHUB_AUTHORITY"] == "agent"


def test_a_failed_read_is_never_retried_under_another_identity(shim, capsys):
    shim.code, shim.answer = 1, ""

    assert main.main(["issue", "view", "814"]) == 1
    assert len(shim.reads) == 1
    assert "operator" not in capsys.readouterr().err


def test_cache_and_quota_identity_follow_the_authority_not_the_token():
    """An App installation token rotates hourly; its cache and quota must not reset with it."""
    first = {"GH_TOKEN": "ghs_one", "AGENTDECK_GITHUB_AUTHORITY": "app:acmecorp"}
    rotated = {"GH_TOKEN": "ghs_two", "AGENTDECK_GITHUB_AUTHORITY": "app:acmecorp"}
    other = {"GH_TOKEN": "ghs_one", "AGENTDECK_GITHUB_AUTHORITY": "app:northwind"}

    assert credential_identity(first) == credential_identity(rotated)
    assert credential_identity(first) != credential_identity(other)
    assert credential_identity(first) != credential_identity({"GH_TOKEN": "ghs_one"})


def test_an_app_authority_probes_its_installation_never_user(tmp_path, monkeypatch):
    """An installation token gets a 403 from `GET /user`; the probe asks what it can read."""
    monkeypatch.setenv("AGENTDECK_GITHUB_CACHE", str(tmp_path / "github.sqlite3"))
    gh = FakeGh()
    monkeypatch.setattr(main, "_run_real", gh)
    environment = {"GH_TOKEN": "ghs_one", "AGENTDECK_GITHUB_AUTHORITY": "app:acmecorp"}

    main._quota(GitHubMetadataCache(), environment)

    assert ["api", "user"] not in gh.calls
    assert ["api", "installation/repositories?per_page=1"] in gh.calls


def test_a_failed_quota_probe_is_logged_and_never_shown(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTDECK_GITHUB_CACHE", str(tmp_path / "github.sqlite3"))
    fake = tmp_path / "gh"
    fake.write_text("#!/bin/sh\necho 'gh: Resource not accessible (HTTP 403)' >&2\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setattr(main, "real_gh", lambda environment: str(fake))

    code, _ = main._run_real(["api", "user"], {}, kind="quota-probe", quiet=True)

    assert code == 1
    assert capsys.readouterr().err == ""
    logged = json.loads((tmp_path / main.FAILURE_LOG_NAME).read_text().splitlines()[-1])
    assert (logged["kind"], logged["command"]) == ("quota-probe", "api user")


@pytest.mark.parametrize(
    "failure", [subprocess.TimeoutExpired("gh", 120), OSError("exec format error")]
)
def test_a_probe_that_never_ran_is_logged_and_never_shown(tmp_path, monkeypatch, capsys, failure):
    monkeypatch.setenv("AGENTDECK_GITHUB_CACHE", str(tmp_path / "github.sqlite3"))
    monkeypatch.setattr(main, "real_gh", lambda environment: "/bin/gh")

    def fails(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(main.subprocess, "run", fails)

    code, _ = main._run_real(["api", "user"], {}, kind="quota-probe", quiet=True)

    assert code in (124, main.EXIT_NO_GH)
    assert capsys.readouterr().err == ""
    logged = json.loads((tmp_path / main.FAILURE_LOG_NAME).read_text().splitlines()[-1])
    assert logged["kind"] == "quota-probe" and "gh" in logged["reason"]


def test_an_app_credential_is_bound_to_its_installation_without_asking_github(tmp_path):
    store = rate_limits.RateLimitStore(tmp_path / "limits.sqlite3")
    environment = {"GH_TOKEN": "ghs_one", "AGENTDECK_GITHUB_AUTHORITY": "app:acmecorp"}
    credential = credential_identity(environment)

    rate_limits.bind_authority(store, environment, credential)

    assert store.is_bound(credential)


def _managed(tmp_path, manifest='ownership_label = ["agent", "claude"]'):
    """Install one poller instance managing `o/r` under the fixture's poller root."""
    instance = tmp_path / "poller" / "instances" / "proj"
    instance.mkdir(parents=True)
    (instance / "poller.toml").write_text(
        f'[board]\norg = "o"\n{manifest}\n\n[[repos]]\nid = "r"\nholds_issues = true\n',
        encoding="utf-8",
    )


def test_an_issue_filed_in_a_managed_repository_gains_its_ownership_label(
    shim, tmp_path, capsys
):
    """Agent-filed issues were left unlabelled and forgotten (#2505)."""
    _managed(tmp_path)
    shim.answer = "https://github.com/o/r/issues/9\n"

    assert main.main(["issue", "create", "--title", "t", "--body", "b"]) == 0

    assert shim.reads == [["issue", "create", "--title", "t", "--body", "b", "--label", "agent"]]
    captured = capsys.readouterr()
    assert captured.out == "https://github.com/o/r/issues/9\n"
    assert "added label 'agent'" in captured.err
    assert "AGENTDECK_NO_OWNER_LABEL=1" in captured.err


def test_an_issue_filed_where_another_deck_takes_unassigned_ones_is_filed_to_this_deck(
    shim, tmp_path, capsys
):
    """#4455: filed to nobody, the other deck would start it; filed to this deck's person."""
    _managed(tmp_path)
    accounts = tmp_path / "github-authority.toml"
    accounts.write_text('[owners]\no = "agent"\n\n[deck]\nperson = "me"\n', encoding="utf-8")
    overlay = tmp_path / "poller" / "instances" / "proj" / "overlay.toml"
    overlay.write_text("[claims]\nunassigned = false\n", encoding="utf-8")
    shim.answer = "https://github.com/o/r/issues/9\n"

    assert main.main(["issue", "create", "--title", "t"]) == 0
    assert shim.reads[-1] == [
        "issue", "create", "--title", "t", "--label", "agent", "--assignee", "me",
    ]
    assert "assigned it to me" in capsys.readouterr().err

    # The filer's own assignee stands, in any spelling.
    for given in (["--assignee", "you"], ["-a", "you"], ["--assignee=you"], ["-ayou"]):
        assert main.main(["issue", "create", "--title", "t", *given]) == 0
        assert shim.reads[-1] == ["issue", "create", "--title", "t", *given, "--label", "agent"]
    # A title that only starts with `-a` names no assignee.
    assert main.main(["issue", "create", "--title", "-a b"]) == 0
    assert shim.reads[-1][-2:] == ["--assignee", "me"]
    # Filed with no start label it is still this deck's: whoever labels it later, the other
    # deck would start it.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("AGENTDECK_NO_OWNER_LABEL", "1")
        assert main.main(["issue", "create", "--title", "t"]) == 0
        assert shim.reads[-1] == ["issue", "create", "--title", "t", "--assignee", "me"]

    # GitHub refuses the assignee before creating anything: filed again without it.
    calls = len(shim.calls)
    original = shim.__class__.__call__

    def refuse_assignee(self, argv, environment, *, stderr_seen=None, kind="", quiet=False):
        if "--assignee" in argv and not (self.refuse_labels and "--label" in argv):
            if stderr_seen is not None:
                stderr_seen.append("could not assign user: 'me' not found\n")
            self.calls.append(list(argv))
            return (1, "")
        return original(self, argv, environment, stderr_seen=stderr_seen, kind=kind)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shim.__class__, "__call__", refuse_assignee)
        assert main.main(["issue", "create", "--title", "t"]) == 0
    assert [call[-2:] for call in shim.calls[calls:]] == [
        ["--assignee", "me"],
        ["--label", "agent"],
    ]
    assert "filing again without assignee me" in capsys.readouterr().err
    # Both refused, the label reported first: each is dropped once and the issue filed.
    calls = len(shim.calls)
    shim.refuse_labels = True
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shim.__class__, "__call__", refuse_assignee)
        assert main.main(["issue", "create", "--title", "t"]) == 0
    shim.refuse_labels = False
    assert [call[4:] for call in shim.calls[calls:]] == [
        ["--label", "agent", "--assignee", "me"],
        ["--assignee", "me"],
        [],
    ]

    # A deck that takes unassigned issues here assigns nobody.
    overlay.write_text("[claims]\nunassigned = true\n", encoding="utf-8")
    assert main.main(["issue", "create", "--title", "t"]) == 0
    assert shim.reads[-1] == ["issue", "create", "--title", "t", "--label", "agent"]


def test_a_filed_issue_is_told_to_the_deck_so_its_work_starts_now(
    shim, tmp_path, monkeypatch, capsys
):
    """GitHub held the new issue's webhook back and the Work waited (#3371)."""
    _managed(tmp_path)
    shim.answer = "https://github.com/o/r/issues/9\n"
    told: list[tuple[str, dict]] = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"starting": true}'

    def urlopen(request, timeout):
        told.append((request.full_url, json.loads(request.data)))
        return Answer()

    monkeypatch.setattr(main.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:9/")

    assert main.main(["issue", "create", "--title", "t", "-l", "Bug"]) == 0

    assert told == [
        (
            "http://127.0.0.1:9/api/works/filed",
            {"issue": "https://github.com/o/r/issues/9"},
        )
    ]
    assert "the deck is starting the Work" in capsys.readouterr().err

    # A failed filing tells the deck nothing, and a deck that does not answer fails nothing.
    shim.code, shim.answer = 1, ""
    assert main.main(["issue", "create", "--title", "t"]) == 1
    assert len(told) == 1
    shim.code, shim.answer = 0, "https://github.com/o/r/issues/10\n"

    def down(request, timeout):
        raise OSError("down")

    monkeypatch.setattr(main.urllib.request, "urlopen", down)
    assert main.main(["issue", "create", "--title", "t"]) == 0
    assert "could not tell the deck" in capsys.readouterr().err



def test_a_ready_press_is_told_to_the_deck_so_its_row_is_read_again(
    shim, tmp_path, monkeypatch, capsys
):
    """#3903: a dropped ready event left the cached row a draft; the deck re-reads it now."""
    told: list[tuple[str, dict]] = []
    checklist: dict = {"text": "", "number": None, "heads": ["abc"]}

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            answer = {"refreshed": 1, **checklist, "checklist": checklist.get("text")}
            return json.dumps(answer).encode()

    def urlopen(request, timeout):
        told.append((request.full_url, json.loads(request.data)))
        return Answer()

    monkeypatch.setattr(main.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(main, "_current_branch", lambda: "agent/issue-5")
    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:9/")
    monkeypatch.delenv("AGENTDECK_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # the checklist's copy lands here (#5360)

    assert main.main(["pr", "ready", "https://github.com/o/r/pull/13"]) == 0
    assert main.main(["pr", "ready", "12", "--repo", "o/r", "--undo"]) == 0
    environment = {"AGENTDECK_URL": "http://127.0.0.1:9/", "AGENTDECK_SESSION_TOKEN": "tok"}
    main._tell_deck_ready(["pr", "ready", "--repo", "o/r", "#12"], environment, None)
    # The current branch's, in a checkout whose remote is a git URL.
    main._tell_deck_ready(["pr", "ready"], environment, "git@github.com:o/r.git")
    main._tell_deck_ready(["pr", "ready", "fix/x", "-R", "o/r"], environment, None)
    url = "http://127.0.0.1:9/api/works/pr-ready"
    # The chat's own session token rides along, so only its own pull request is pressed for.
    token = {"session_token": "tok"}
    assert told == [
        (url, {"repository": "o/r", "number": 13, "branch": "", "session_token": ""}),
        (url, {"repository": "o/r", "number": 12, "branch": "", "session_token": "tok"}),
        (url, {"repository": "o/r", "number": None, "branch": "agent/issue-5", **token}),
        (url, {"repository": "o/r", "number": None, "branch": "fix/x", **token}),
    ], "turning it back to a draft tells nothing"
    assert "AgentDeck: before" not in capsys.readouterr().out

    # The checklist the press started is printed in the command's reply, with no routine
    # line and no turn of its own (#4253), and the deck is told it was printed, so it takes
    # back the message it kept pending for it (#4253 review).
    told.clear()
    checklist.update(text="AgentDeck: before o/r#12 at abc goes to review, check these.", number=12)
    main._tell_deck_ready(["pr", "ready", "--repo", "o/r"], environment, "git@github.com:o/r.git")
    # Its last line names where it went and a saved copy, so `| tail -1` still finds it
    # (#5360).
    copy = tmp_path / ".local/share/agentdeck/pre-review/o/r/12@abc.md"
    assert capsys.readouterr().out == (
        f"\n{checklist['text']}\nAgentDeck: that was the pre-review checklist for o/r#12 at"
        " abc. A copy is at ~/.local/share/agentdeck/pre-review/o/r/12@abc.md.\n"
    )
    assert copy.read_text() == checklist["text"] + "\n"
    assert told[-1] == (
        f"{url}/received",
        {"repository": "o/r", "number": 12, "heads": ["abc"], "session_token": "tok"},
    )
    # A copy that cannot be saved is noted, and the deck is not told it was printed, so it
    # still sends the checklist to the chat; the last line says so.
    # A non-empty folder where the copy goes blocks it for root too, which ignores a
    # read-only folder: test pods run as root (#5463).
    copy.unlink()
    (copy / "blocker").mkdir(parents=True)
    told.clear()
    try:
        main._tell_deck_ready(["pr", "ready", "--repo", "o/r", "12"], environment, None)
    finally:
        (copy / "blocker").rmdir()
        copy.rmdir()
    assert [p.name for p in copy.parent.iterdir()] == [], "no stray temporary copy is left"
    out = capsys.readouterr()
    assert out.out.endswith("for o/r#12; it also comes to this chat in a minute.\n")
    assert "could not save a copy" in out.err and [u for u, _ in told] == [url]
    # No home to expand `~` to: the same, never a crash.
    real_path = main.pre_review_copy.path

    def no_home(*_):
        raise RuntimeError("no home")

    monkeypatch.setattr(main.pre_review_copy, "path", no_home)
    main._tell_deck_ready(["pr", "ready", "--repo", "o/r", "12"], environment, None)
    assert "it also comes to this chat" in capsys.readouterr().out
    monkeypatch.setattr(main.pre_review_copy, "path", real_path)
    told.clear()
    # An answer with a checklist but no pull request named is not printed, nor confirmed.
    told.clear()
    checklist["number"] = None
    main._tell_deck_ready(["pr", "ready", "12", "--repo", "o/r"], environment, None)
    assert capsys.readouterr().out == "" and [u for u, _ in told] == [url]

    # Printed but the word back fails: noted, and the deck sends the checklist itself.
    checklist["number"] = 12

    def answer_then_down(request, timeout):
        if request.full_url.endswith("/received"):
            raise OSError("down")
        return Answer()

    monkeypatch.setattr(main.urllib.request, "urlopen", answer_then_down)
    # Both streams into one, as `2>&1 | tail -1` reads them (#5363 review): the note comes
    # first, and the last line names the copy and claims nothing about the chat, which a
    # lost answer leaves unknown.
    both = io.StringIO()
    with monkeypatch.context() as streams:
        streams.setattr(main.sys, "stdout", both)
        streams.setattr(main.sys, "stderr", both)
        main._tell_deck_ready(["pr", "ready", "12", "--repo", "o/r"], environment, None)
    combined = both.getvalue()
    assert checklist["text"] in combined and "could not confirm to the deck" in combined
    assert "it will send it" not in combined
    assert combined.endswith("A copy is at ~/.local/share/agentdeck/pre-review/o/r/12@abc.md.\n")

    def down(request, timeout):
        raise OSError("down")

    monkeypatch.setattr(main.urllib.request, "urlopen", down)
    main._tell_deck_ready(["pr", "ready", "12", "--repo", "o/r"], environment, None)
    assert "could not tell the deck" in capsys.readouterr().err

def test_the_opt_out_files_the_issue_as_written(shim, tmp_path, monkeypatch, capsys):
    _managed(tmp_path)
    monkeypatch.setenv("AGENTDECK_NO_OWNER_LABEL", "1")

    assert main.main(["issue", "create", "--title", "t"]) == 0

    assert shim.reads == [["issue", "create", "--title", "t"]]
    assert "added label" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["issue", "edit", "9", "--add-label", "agent"],
        ["issue", "create", "--title", "t", "--label", "agent"],
    ],
)
def test_a_start_label_that_starts_nothing_here_is_warned_about(
    shim, tmp_path, monkeypatch, capsys, argv
):
    """Tickets labelled `agent` on a `claude` board waited in silence (#4141)."""
    _managed(tmp_path, 'ownership_label = "claude"')
    other = tmp_path / "poller" / "instances" / "aaa"
    other.mkdir()
    (other / "poller.toml").write_text(
        '[board]\norg = "o"\nownership_label = "agent"\n\n'
        '[[repos]]\nid = "x"\nholds_issues = true\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTDECK_NO_OWNER_LABEL", "1")
    shim.answer = "https://github.com/o/r/issues/9\n"

    assert main.main(argv) == 0

    assert shim.reads == [argv]  # the write goes out as written
    err = capsys.readouterr().err
    assert "'agent' does not start a Work" in err and "start label is 'claude'" in err
    assert "/start" in err

    shim.code = 1
    assert main.main(argv) == 1  # a write that failed left no label to warn about
    assert "does not start a Work" not in capsys.readouterr().err


def test_the_right_start_label_and_a_broken_manifest_say_nothing(
    shim, tmp_path, monkeypatch, capsys
):
    _managed(tmp_path, 'ownership_label = "claude"')

    assert main.main(["issue", "edit", "9", "--add-label", "claude"]) == 0
    assert capsys.readouterr().err == ""

    def broken(root):
        raise OSError("gone")

    monkeypatch.setattr("agentdeck.poller_ops.issue_label_targets", broken)
    assert main.main(["issue", "edit", "9", "--add-label", "agent"]) == 0
    assert capsys.readouterr().err == ""


def test_an_issue_already_handed_over_by_an_alias_is_left_alone(shim, tmp_path):
    _managed(tmp_path)

    assert main.main(["issue", "create", "--title", "t", "-lClaude"]) == 0

    assert shim.reads == [["issue", "create", "--title", "t", "-lClaude"]]


def test_an_unmanaged_repository_is_left_alone(shim):
    assert main.main(["issue", "create", "--title", "t", "-R", "o/other"]) == 0

    assert shim.reads == [["issue", "create", "--title", "t", "-R", "o/other"]]


def test_an_unreadable_manifest_still_files_the_issue(shim, tmp_path, monkeypatch, capsys):
    """The label is a default, never a gate: a write is never blocked."""
    _managed(tmp_path)

    def broken(_root):
        raise RuntimeError("boom")

    monkeypatch.setattr("agentdeck.poller_ops.issue_label_targets", broken)

    assert main.main(["issue", "create", "--title", "t"]) == 0

    assert shim.reads == [["issue", "create", "--title", "t"]]
    assert "could not read the poller manifests (boom)" in capsys.readouterr().err


def test_a_label_the_repository_lacks_is_dropped_once(shim, tmp_path, capsys):
    """GitHub refuses an unknown label before creating anything, so filing again without it
    cannot duplicate the issue. Any other failure is never retried."""
    _managed(tmp_path)
    shim.refuse_labels = True

    assert main.main(["issue", "create", "--title", "t"]) == 0

    assert shim.reads == [
        ["issue", "create", "--title", "t", "--label", "agent"],
        ["issue", "create", "--title", "t"],
    ]
    assert "filing again without 'agent'" in capsys.readouterr().err


def test_any_other_failure_of_a_labelled_filing_is_not_retried(shim, tmp_path):
    _managed(tmp_path)
    shim.code = 1
    shim.answer = ""

    assert main.main(["issue", "create", "--title", "t"]) == 1

    assert shim.reads == [["issue", "create", "--title", "t", "--label", "agent"]]


def test_a_read_never_opens_the_manifests(shim, tmp_path, monkeypatch):
    _managed(tmp_path)

    def unexpected(_root):
        raise AssertionError("a read must not read the poller manifests")

    monkeypatch.setattr("agentdeck.poller_ops.issue_label_targets", unexpected)

    assert main.main(["issue", "view", "814"]) == 0


# --- what a failed call reports (#2714) ------------------------------------------------------

_FAILED_COMMENT_TRACE = """\
* Request at 2026-10-07 12:00:00
* Request to https://api.github.com/repos/o/r/issues/314/comments
> POST /repos/o/r/issues/314/comments HTTP/1.1
> Content-Type: application/json; charset=utf-8

< HTTP/2.0 502 Bad Gateway
< X-Accepted-Github-Permissions: issues=write; pull_requests=write
< X-Github-Request-Id: AAAA:BBBB

* Request took 812ms
unexpected end of JSON input
"""


@pytest.fixture
def failing_gh(tmp_path, monkeypatch):
    """A real `gh` stand-in on PATH that prints a 502 trace and exits 1."""
    binary = tmp_path / "bin" / "gh"
    binary.parent.mkdir()
    trace = tmp_path / "trace.txt"
    trace.write_text(_FAILED_COMMENT_TRACE, encoding="utf-8")
    binary.write_text(f"#!/bin/sh\ncat {trace} >&2\nexit 1\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("AGENTDECK_GITHUB_CACHE", str(tmp_path / "cache" / "github.sqlite3"))
    monkeypatch.setattr(main, "repo_identity", lambda **_: "git@github.com:o/r.git")
    return {
        "PATH": f"{binary.parent}{os.pathsep}{os.environ.get('PATH', '')}",
        "GH_TOKEN": "ghs_secret_token",
        "AGENTDECK_GITHUB_AUTHORITY": "app:o",
    }


def test_a_failed_write_says_what_github_answered_and_never_blames_a_permission(
    failing_gh, tmp_path, capsys
):
    argv = ["issue", "comment", "314", "--body", "private words"]
    code, _stdout = main._run_real(argv, failing_gh, kind="write")

    err = capsys.readouterr().err
    assert code == 1
    assert "lacks a permission" not in err
    assert "POST /repos/o/r/issues/314/comments -> HTTP 502, empty body" in err
    assert "request AAAA:BBBB" in err
    assert "spoke as app:o" in err
    log = tmp_path / "cache" / main.FAILURE_LOG_NAME
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert record["command"] == "issue comment"
    assert record["kind"] == "write"
    assert "o/r" in record["target"]
    assert record["authority"] == "app:o"
    assert record["responses"][0]["status"] == 502
    assert record["token_digest"] and len(record["token_digest"]) == 12
    raw = log.read_text(encoding="utf-8")
    assert "private words" not in raw
    assert "ghs_secret_token" not in raw


def test_comments_off_a_terminal_come_after_the_issue_body(shim, monkeypatch, capsys):
    # Off a terminal the real `gh … --comments` prints no body (#3584).
    real = main._run_real

    def answer(argv, environment, **kwargs):
        code, out = real(argv, environment, **kwargs)
        return (code, "COMMENTS" if {"--comments", "-c"} & set(argv) else out)

    monkeypatch.setattr(main, "_run_real", answer)

    assert main.main(["issue", "view", "814", "--comments"]) == 0
    assert capsys.readouterr().out == "ISSUE BODY\n--- comments ---\nCOMMENTS"
    assert shim.reads == [["issue", "view", "814"], ["issue", "view", "814", "--comments"]]

    assert main.main(["issue", "view", "815", "--comments", "--json", "comments"]) == 0
    assert shim.reads[2:] == [["issue", "view", "815", "--comments", "--json", "comments"]]
    capsys.readouterr()

    # A global flag in front still names the same subcommand.
    assert main.main(["-R", "o/r", "issue", "view", "816", "-c"]) == 0
    assert capsys.readouterr().out == "ISSUE BODY\n--- comments ---\nCOMMENTS"
    assert shim.reads[3:] == [
        ["-R", "o/r", "issue", "view", "816"],
        ["-R", "o/r", "issue", "view", "816", "-c"],
    ]


def test_a_failed_comments_read_prints_no_body_as_if_whole(shim, monkeypatch, capsys):
    real = main._run_real

    def answer(argv, environment, **kwargs):
        if "--comments" in argv:
            return (1, "")
        return real(argv, environment, **kwargs)

    monkeypatch.setattr(main, "_run_real", answer)

    assert main.main(["issue", "view", "814", "--comments"]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("args", "repo", "expected"),
    [
        (["7"], "", "o/a#7"),
        *[
            (["7", f"--help={flag}", "-cdone"], "", "o/a#7")
            for flag in ("0", "f", "F", "false", "False", "FALSE")
        ],
        (["7", "--help=true", "--help=false", "-cdone"], "", "o/a#7"),
        (["7", "-cdone"], "www.github.com/o/right", "o/right#7"),
        (["7", "--repo=WWW.GITHUB.COM/o/right", "-cdone"], "o/a", "o/right#7"),
        (["7", "-Rapi.github.com/o/right", "-cdone"], "", "o/right#7"),
        (["https://api.github.com/o/right/issues/7", "-cdone"], "", "o/right#7"),
        (["7", "-cdone"], "git@www.github.com:o/b.git", "o/b#7"),
        (["7", "-cdone"], "git@api.github.com:o/b.git", "o/b#7"),
        (["https://github.com:65536/o/b/issues/%37?%ZZ", "-cdone"], "", "o/b#7"),
        (["+7", "--duplicate-of=", "-cdone"], "", "o/a#7"),
        (["7", "--repo=", "--comment", "done"], "o/b", "o/b#7"),
        (["7", "-Ro/c", "--repo=", "--duplicate-of", ""], "o/b", "o/b#7"),
        (["7", "--duplicate-of=8", "--duplicate-of="], "o/b", "o/b#7"),
        (["https://github.com:443/o/b/issues/7", "--comment", "done"], "", "o/b#7"),
        (["https://user@github.com/o/%62/issues/%37?x#ref", "-Rx/y", "-cdone"], "o/a", "o/b#7"),
        (["https://www.github.com/o/b/issues/7/extra", "-cdone"], "o/a", "o/b#7"),
        (["http://github.com/o/b/pull/7", "-cdone"], "o/a", "o/b#7"),
        (["https://github.com/o/b/issues/7extra", "-cdone"], "o/a", "o/b#7"),
        (["7", "-R", "https://github.com/o/%62.git", "-cdone"], "o/a", "o/b#7"),
        (["7", "-R", "https://github.com/o/b.git/", "-cdone"], "o/a", "o/b#7"),
        (["7", "--comment", "done"], "git@github.com:o/b.git", "o/b#7"),
        (["7", "--repo=ssh://git@github.com/o/b.git"], "", "o/b#7"),
        (["7", "-cdone"], "github.com/o/b.git", "o/b.git#7"),
        (["7", "-cdone"], "https://github.com/o/b.GIT", "o/b.git#7"),
        (["7", "-cdone"], "https://github.com:443/o/b.git#ref", "o/b#7"),
        (["7", "-cdone"], "git://github.com/o/b.git", "o/b#7"),
        (["7", "-cdone"], "https://user@github.com/o/b.git?foo", "o/b#7"),
        (["7", "--reason=Completed", "--comment", "done"], "", "o/a#7"),
        (["7", "-r", "COMPLETED", "-cdone"], "o/b", "o/b#7"),
        (["7", "--comment", "done"], "o/b", "o/b#7"),
        (["--repo", "o/c", "--", "7"], "o/b", "o/c#7"),
        (["#7", "--comment", "done"], "github.com/O/B", "o/b#7"),
        (["--comment", "https://github.com/o/x/issues/8", "7", "-R", "o/c"], "o/b", "o/c#7"),
        (["7", "--repo=github.com/O/C", "-rcompleted"], "o/b", "o/c#7"),
        (["7", "-Ro/c", "-cdone"], "o/b", "o/c#7"),
        (["https://github.com/o/D/issues/7", "--repo", "o/c"], "o/b", "o/d#7"),
    ],
)
def test_close_preflight_binds_both_writes_to_the_effective_issue(
    shim, monkeypatch, capsys, tmp_path, args, repo, expected
):
    from agentdeck.work_endings import COMPLETION_CHECK

    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    monkeypatch.setenv("GH_REPO", repo)
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:o/a.git"], check=True)
    seen = []

    def lookup(request, timeout):
        assert request.full_url == "http://deck/api/works/close-check" and timeout == 3
        seen.append(json.loads(request.data))
        return io.BytesIO(b'{"current":true}')

    monkeypatch.setattr(main.urllib.request, "urlopen", lookup)
    command = ["issue", "close", *args]
    pinned = command.copy()
    repo_name, number = expected.split("#")
    index = command.index("7") if args[0].startswith("-") else 2
    pinned[index] = f"https://github.com/{repo_name}/issues/{number}"
    for statement in (
        "",
        "o/a#8 saved | 3 files",
        "o/a#7" if expected == "o/a#7" else "o/a#7 saved | 3 files",
        expected + " saved | ",
        expected + " result | evidence",
    ):
        monkeypatch.setenv("AGENTDECK_DONE", statement)
        assert main.main(command) == main.EXIT_COMPLETION_CHECK
        assert seen[-1] == {"issue": expected, "session_key": "acct:session", "session_id": ""}
        note = capsys.readouterr().err
        assert COMPLETION_CHECK in note and f"AGENTDECK_DONE='{expected} " in note
    assert shim.calls == []
    monkeypatch.setenv("AGENTDECK_DONE", expected + " saved | checked three files")
    shim.code = 1
    assert main.main(command) == 1
    monkeypatch.delenv("AGENTDECK_DONE")
    assert main.main(command) == main.EXIT_COMPLETION_CHECK
    assert shim.calls == [pinned]
    monkeypatch.setenv("AGENTDECK_DONE", expected + " saved | checked three files")
    shim.code = 0
    assert main.main(command) == 0
    assert shim.calls == [pinned, pinned]


@pytest.mark.parametrize(
    ("name", "default"),
    [("origin", ""), ("upstream", ""), ("origin", "o/b"), ("upstream", "base")],
)
def test_close_uses_rewritten_fetch_url_for_credentials_and_evidence(
    shim, tmp_path, monkeypatch, name, default
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    subprocess.run(["git", "init", "-q"], check=True)
    with (tmp_path / ".git/config").open("a") as config:
        config.write(
            f'[remote "{name}"]\n'
            "    url = https://github.com/unmapped/a.git\n"
            "    pushurl = https://github.com/unmapped/push.git\n"
            '[url "https://github.com/o/b"]\n'
            "    insteadOf = https://github.com/unmapped/a\n"
        )
    if default:
        if default == "base":
            subprocess.run(
                ["git", "remote", "add", "origin", "git@github.com:unmapped/a"], check=True
            )
        else:
            subprocess.run(
                ["git", "remote", "set-url", name, "git@github.com:unmapped/a"], check=True
            )
        subprocess.run(["git", "config", f"remote.{name}.gh-resolved", default], check=True)
    seen = []

    def lookup(request, timeout):
        seen.append(json.loads(request.data)["issue"])
        return io.BytesIO(b'{"current":true}')

    monkeypatch.setattr(main.urllib.request, "urlopen", lookup)
    command = ["issue", "close", "7", "--comment", "done"]
    monkeypatch.setenv("AGENTDECK_DONE", "unmapped/a#7 saved | checked three files")
    assert main.main(command) == main.EXIT_COMPLETION_CHECK
    assert seen == ["o/b#7"]
    assert shim.calls == []
    monkeypatch.setenv("AGENTDECK_DONE", "o/b#7 saved | checked three files")
    assert main.main(command) == 0
    assert shim.calls == [[*command[:2], "https://github.com/o/b/issues/7", *command[3:]]]


@pytest.mark.parametrize("reply", [b'{"current":false}', b'{"current":null}', b"{}", b"bad", None])
def test_close_other_or_unknown_worker_passes_through_once(shim, monkeypatch, capsys, reply):
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    monkeypatch.delenv("AGENTDECK_SESSION_KEY")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread")
    seen = []

    def lookup(request, timeout):
        seen.append(json.loads(request.data))
        if reply is None:
            raise TimeoutError
        return io.BytesIO(reply)

    monkeypatch.setattr(main.urllib.request, "urlopen", lookup)
    command = ["issue", "close", "7", "--repo", "o/r", "--comment", "done"]
    assert main.main(command) == 0
    assert seen == [{"issue": "o/r#7", "session_key": "", "session_id": "thread"}]
    assert shim.calls == [[*command[:2], "https://github.com/o/r/issues/7", *command[3:]]]
    assert ("could not confirm" in capsys.readouterr().err) == (reply != b'{"current":false}')


@pytest.mark.parametrize(
    "target",
    [
        "https://github.com:bogus/o/right/issues/7",
        "https://github.com:4:43/o/right/issues/7",
        "https://github.com:+7/o/right/issues/7",
        "https://github.com/o/right/issues/7%ZZ",
        "https://github.com/o/right/issues/7%2",
        "https://github.com/o/right/issues/7#%ZZ",
        "https://bad%ZZ@github.com/o/right/issues/7",
        "https://bad user@github.com/o/right/issues/7",
        " https://github.com/o/right/issues/7",
        "https://github.com/o/right/issues/7\t",
    ],
)
def test_invalid_close_url_reaches_gh_unchanged(shim, monkeypatch, target):
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    monkeypatch.setattr(main.urllib.request, "urlopen", lambda *a, **k: pytest.fail("lookup"))
    command = ["issue", "close", target, "-R", "o/right", "--comment", "done"]
    shim.code = 1  # gh rejects the original before its issue lookup.
    for evidence in ("", "o/right#7 saved | checked three files"):
        monkeypatch.setenv("AGENTDECK_DONE", evidence)
        assert main.main(command) == 1
        assert shim.calls == [command]
        shim.calls.clear()


def test_close_does_not_guess_or_check_non_completion_writes(shim, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    monkeypatch.setattr(main.urllib.request, "urlopen", lambda *a, **k: pytest.fail("lookup"))
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:o/a.git"], check=True)
    subprocess.run(["git", "remote", "add", "upstream", "git@github.com:o/b.git"], check=True)
    close = ["issue", "close", "7"]
    commands = [
        [*close, "-R="],
        [*close, "-Ro/a", "--help=false", "--help"],
        [*close, "-Ro/a", "-h=0"],
        [*close, "-Ro/a", "--help=fALse", "--help=false"],
        [*close, "-Rexample.com/o/a", "--help=false"],
        [*close, "--reason", "not planned"],
        [*close, "-R", "o/a", "--reason", "not planned"],
        [*close, "-R", "o/a", "--duplicate-of", "42"],
        ["issue", "comment", "7"],
    ]
    for command in commands:
        assert main.main(command) == 0
    monkeypatch.setenv("GH_REPO", "invalid")
    assert main.main(close) == 0
    monkeypatch.delenv("AGENTDECK_SESSION_KEY")
    human = [*close, "--repo", "o/a"]
    assert main.main(human) == 0
    assert shim.calls == [*commands, close, human]


@pytest.mark.parametrize(
    ("name", "host", "defaults", "expected"),
    [
        ("upstream", "github.com", [("origin", "o/c"), ("upstream", "o/b")], "b"),
        ("other", "github.com", [("origin", "o/c"), ("other", "o/b")], "c"),
        ("github", "github.com", [("github", "o/b"), ("origin", "o/c")], "b"),
        ("upstream", "github.com", [], "b"),
        ("team.upstream", "github.com", [("team.upstream", "o/c")], "b"),
        ("origin", "github.com", [("origin", "o/c"), ("origin", "o/b")], "b"),
        ("origin", "github.com", [("origin", "o/c"), ("origin", "")], "a"),
        ("upstream", "api.github.com", [], "a"),
        ("upstream", "api.github.com", [("upstream", "o/c")], "a"),
        ("upstream", "www.github.com", [], "b"),
        ("origin", "api.github.com", [], None),
    ],
)
def test_close_pins_gh_default_before_either_write(
    shim, tmp_path, monkeypatch, name, host, defaults, expected
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    subprocess.run(["git", "init", "-q"], check=True)
    with (tmp_path / ".git/config").open("a") as config:
        if name not in ("team.upstream", "origin"):
            config.write('[remote "origin"]\n url = https://github.com/o/a.git\n')
        repo = "a" if name == "origin" else "b"
        config.write(f'[remote "{name}"]\n url = https://{host}/o/{repo}.git\n')
        for remote, value in defaults:
            config.write(f'[remote "{remote}"]\n gh-resolved = {value}\n')

    def lookup(request, timeout):
        assert json.loads(request.data)["issue"] == f"o/{expected}#7"
        return io.BytesIO(b'{"current":true}')

    monkeypatch.setattr(main.urllib.request, "urlopen", lookup)
    command = ["issue", "close", "7", "--comment", "done"]
    if expected is None:
        # No remote gh accepts: no pin, and real gh refuses the bare number itself.
        monkeypatch.setattr(main.urllib.request, "urlopen", lambda *a, **k: pytest.fail("lookup"))
        assert main.main(command) == 0
        assert shim.calls == [command]
        return
    wrong = "b" if expected != "b" else "c"
    monkeypatch.setenv("AGENTDECK_DONE", f"o/{wrong}#7 saved | three files")
    assert main.main(command) == main.EXIT_COMPLETION_CHECK
    assert shim.calls == []
    monkeypatch.setenv("AGENTDECK_DONE", f"o/{expected}#7 saved | three files")
    assert main.main(command) == 0
    assert shim.calls == [
        ["issue", "close", f"https://github.com/o/{expected}/issues/7", "--comment", "done"]
    ]


@pytest.mark.parametrize(
    "comment", [["--comment", "--agentdeck-fresh"], ["--comment=--agentdeck-fresh"], ["-c", "7"]]
)
def test_close_preserves_option_values(shim, monkeypatch, comment):
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    monkeypatch.setenv("AGENTDECK_DONE", "o/b#7 saved | three files")
    monkeypatch.setattr(
        main.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b'{"current":true}')
    )
    prefix = ["-Ro/b", "issue", "close", *comment, "--reason=completed", "--"]
    assert main.main(["--agentdeck-fresh", *prefix, "7"]) == 0
    assert shim.calls == [[*prefix, "https://github.com/o/b/issues/7"]]


@pytest.mark.parametrize("timeout_error", [True, False])
def test_close_keeps_original_destination_during_handover(
    shim, monkeypatch, tmp_path, capsys, timeout_error
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "remote", "add", "origin", "git@github.com:o/a.git"], check=True)

    def lookup(request, timeout):
        assert json.loads(request.data)["issue"] == "o/a#7"
        subprocess.run(
            ["git", "remote", "set-url", "origin", "git@github.com:unmapped/b.git"], check=True
        )
        if timeout_error:
            raise TimeoutError
        return io.BytesIO(b'{"current":null}')

    monkeypatch.setattr(main.urllib.request, "urlopen", lookup)
    shim.code = 1
    assert main.main(["issue", "close", "7", "-cdone"]) == 1
    assert "could not confirm" in capsys.readouterr().err
    assert shim.calls == [["issue", "close", "https://github.com/o/a/issues/7", "-cdone"]]


def test_parallel_close_checks_do_not_share_confirmation(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    barrier = Barrier(2)

    def lookup(request, timeout):
        # Both lookups must be in flight at once, which proves no shared lock. The timeout
        # only bounds a regression; 1 s broke on a loaded host before the second thread ran
        # (#5527), so it is generous.
        barrier.wait(timeout=30)
        return io.BytesIO(b'{"current":true}')

    monkeypatch.setattr(main.urllib.request, "urlopen", lookup)
    worker = {"AGENTDECK_URL": "http://deck", "CLAUDE_CODE_SESSION_ID": "one"}
    done = dict(worker, AGENTDECK_DONE="o/r#7 recorded | three files")
    with ThreadPoolExecutor(3) as executor:
        calls = [
            executor.submit(main._check_completion, issue, env)
            for issue, env in (("o/r#7", worker), ("o/r#7", done), ("o/r#8", done))
        ]
        assert [f.result() for f in calls] == [True, False, True]


def test_completion_check_cannot_use_another_owners_authority(shim, monkeypatch):
    monkeypatch.setenv("AGENTDECK_URL", "http://deck")
    monkeypatch.setattr(main, "repo_identity", lambda: "git@github.com:o/r.git")
    monkeypatch.setenv("GH_REPO", "unmapped/r")
    assert main.main(["issue", "close", "7"]) == main.EXIT_NO_AUTHORITY
    url = "https://github.com/unmapped/r/issues/7"
    assert main.main(["issue", "close", url, "-R", "o/a"]) == main.EXIT_NO_AUTHORITY
    assert not shim.calls
