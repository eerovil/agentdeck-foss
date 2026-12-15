"""The epic preview branch the deck rebuilds for staging (#5259)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agentdeck import epic_preview
from agentdeck.db import open_db
from agentdeck.epic_branch import Layout
from agentdeck.epic_preview import Clone, EpicPreviewService, Placed, Pull, build, place
from agentdeck.epic_preview_store import IN, OUT, PENDING, SENT, SKIPPED, TRYING, Wanted
from agentdeck.webhook_tailer import Delivery

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(work: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        (work / name).write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", message)
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def made_remote(tmp_path_factory):
    """A remote with ``epic/5`` and three pull request heads: #1 and #2 touch different
    files, #3 clashes with #1 in ``a.txt``, #4 is stacked on #3."""
    tmp_path = tmp_path_factory.mktemp("remote")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "-b", "master", str(work))
    base = _commit(work, {"a.txt": "a\n", "b.txt": "b\n"}, "base")
    one = _commit(work, {"a.txt": "one\n"}, "one")
    _git(work, "checkout", "-q", base)
    two = _commit(work, {"b.txt": "two\n"}, "two")
    _git(work, "checkout", "-q", base)
    three = _commit(work, {"a.txt": "three\n"}, "three")
    four = _commit(work, {"c.txt": "four\n"}, "four")
    for ref, sha in {
        "refs/heads/epic/5": base,
        "refs/pull/1/head": one,
        "refs/pull/2/head": two,
        "refs/pull/3/head": three,
        "refs/pull/4/head": four,
    }.items():
        _git(work, "push", "-q", str(remote), f"{sha}:{ref}")
    return remote


@pytest.fixture
def repo(made_remote, tmp_path):
    """A fresh copy of the remote for each test: a build pushes to it."""
    copy = tmp_path / "remote.git"
    shutil.copytree(made_remote, copy)
    return copy


def _clone(tmp_path: Path, remote: Path) -> Clone:
    return Clone(tmp_path / "clones" / "o" / "code.git", str(remote), ENV)


PULLS = [
    Pull(1, "agent/issue-11", "epic/5"),
    Pull(2, "agent/issue-12", "epic/5"),
    Pull(3, "agent/issue-13", "epic/5"),
    Pull(4, "agent/issue-14", "agent/issue-13"),
    Pull(9, "other", "master"),
]


def test_place_orders_by_part_and_stacks_after_their_base():
    placed = place(PULLS, "epic/5", [13, 12, 11, 14])

    assert [(p.pull.number, p.parent, p.part) for p in placed] == [
        (3, None, 13),
        (4, 3, 14),
        (2, None, 12),
        (1, None, 11),
    ]
    # Unmatched branches go last, by number; a pull request into another branch is not in.
    loose = [Pull(7, "x", "epic/5"), Pull(6, "y", "epic/5"), Pull(8, "agent/issue-11", "epic/5")]
    assert [p.pull.number for p in place(loose, "epic/5", [11])] == [8, 6, 7]
    # A long-lived head into the epic carries no stack; a part whose parent merged and left
    # it pointing at the parent's branch is still placed, last and on its own.
    odd = [
        Pull(20, "main", "epic/5"),
        Pull(30, "feature/x", "main"),
        Pull(40, "agent/issue-14", "agent/issue-13"),
        Pull(41, "agent/issue-99", "agent/issue-13"),
    ]
    assert [(p.pull.number, p.parent) for p in place(odd, "epic/5", [13, 14])] == [
        (20, None),
        (40, None),
    ]
    # Two stranded parts stacked on each other go parent first, whatever the part order;
    # one moved to `master` is not the epic's any more (review of 7d325b86c).
    chain = [
        Pull(50, "agent/issue-15", "agent/issue-13"),
        Pull(51, "agent/issue-16", "agent/issue-15"),
        Pull(52, "agent/issue-17", "master"),
    ]
    assert [(p.pull.number, p.parent) for p in place(chain, "epic/5", [16, 15, 17, 13])] == [
        (50, None),
        (51, 50),
    ]


def test_build_merges_parts_leaves_out_a_clash_and_its_stack_and_is_stable(tmp_path, repo):
    placed = place(PULLS, "epic/5", [11, 12, 13, 14])
    clone = _clone(tmp_path, repo)

    built = asyncio.run(build(clone, 5, placed))

    assert built.pushed
    assert built.states[1] == Wanted(IN) and built.states[2] == Wanted(IN)
    assert built.states[3].state == OUT
    assert "clashes with #1" in built.states[3].detail and "`a.txt`" in built.states[3].detail
    assert built.states[4] == Wanted(OUT, "it is stacked on #3, which is left out")
    assert _git(repo, "rev-parse", "refs/heads/epic/5-preview") == built.commit
    assert _git(repo, "show", f"{built.commit}:b.txt") == "two"
    assert {"epic/5", "agent/issue-13", "agent/issue-14"} <= built.branches

    # The same inputs make the same commit, from a fresh clone too: nothing to push.
    again = asyncio.run(build(Clone(tmp_path / "other.git", str(repo), ENV), 5, placed))
    assert again.commit == built.commit and not again.pushed


def test_build_publishes_nothing_when_git_fails_on_one_pull_request(tmp_path, repo):
    class Failing(Clone):
        async def merge(self, ours, theirs):
            if theirs == _git(repo, "rev-parse", "refs/pull/2/head"):
                raise epic_preview.GitFailed("git merge-tree exited 128: bad object")
            return await super().merge(ours, theirs)

    # #2 was in the last preview; a passing git failure must not drop it from staging.
    placed = place(PULLS[:2], "epic/5", [11, 12])
    first = asyncio.run(build(_clone(tmp_path, repo), 5, placed))
    assert first.states == {1: Wanted(IN), 2: Wanted(IN)}

    failing = Failing(tmp_path / "f.git", str(repo), ENV)
    with pytest.raises(epic_preview.GitFailed):
        asyncio.run(build(failing, 5, placed))
    assert _git(repo, "rev-parse", "refs/heads/epic/5-preview") == first.commit


def test_build_with_no_parts_points_the_preview_at_the_epic(tmp_path, repo):
    built = asyncio.run(build(_clone(tmp_path, repo), 5, []))

    assert built.pushed and built.commit == _git(repo, "rev-parse", "refs/heads/epic/5")


def test_build_says_lease_lost_when_the_preview_moved_under_it(tmp_path, repo):
    class Racing(Clone):
        async def git(self, *args, **kwargs):
            if args[0] == "push":
                epic = _git(repo, "rev-parse", "refs/heads/epic/5")
                _git(repo, "update-ref", "refs/heads/epic/5-preview", epic)
            return await super().git(*args, **kwargs)

    racing = Racing(tmp_path / "r.git", str(repo), ENV)
    with pytest.raises(epic_preview.LeaseLost):
        asyncio.run(build(racing, 5, place(PULLS[:1], "epic/5", [11])))


def test_store_announces_each_change_once_with_its_own_id(tmp_path):
    db = open_db(str(tmp_path / "d.db"), 30)
    said: list[tuple[int, str, str]] = []

    def notices(pull, want, ident):
        said.append((pull, want.state, ident))
        return [(f"issue:o/r#{pull}", want.state), (f"work:o/r#{pull}", want.state)]

    out = Wanted(OUT, "conflicts in `a.txt`")
    # First seen in: quiet. Then out, in, out again with the same detail: three notices.
    assert db.epic_preview_reconcile("p", {2: Wanted(IN)}, notices) == []
    first = db.epic_preview_reconcile("p", {2: out}, notices)
    assert db.epic_preview_reconcile("p", {2: out}, notices) == []
    back = db.epic_preview_reconcile("p", {2: Wanted(IN)}, notices)
    second = db.epic_preview_reconcile("p", {2: out}, notices)

    assert len({*first, *back, *second}) == 3
    assert [state for _pull, state, _ident in said] == [OUT, IN, OUT]
    rows = db.epic_preview_outbox_due()
    assert len(rows) == 6 and {row.state for row in rows} == {PENDING}
    # A pull request no longer open is set aside quietly; seen again out, it is announced
    # under a new id, never one an earlier notice already used (helper find on #5265).
    assert db.epic_preview_reconcile("p", {}, notices) == []
    third = db.epic_preview_reconcile("p", {2: out}, notices)
    assert len(third) == 1 and third[0] not in {*first, *back, *second}
    assert len(db.epic_preview_outbox_due()) == 8
    # A gone row pruned after its keep: a reopened pull request starts again at generation 1,
    # and still gets an id no earlier notice used (review of 7d325b86c).
    from datetime import UTC, datetime, timedelta

    later = datetime.now(UTC) + timedelta(days=200)
    assert db.epic_preview_reconcile("p", {}, notices) == []
    assert db.epic_preview_reconcile("other", {}, notices, later) == []  # prunes p's row
    reopened = db.epic_preview_reconcile("p", {2: out}, notices, later)
    assert len(reopened) == 1 and reopened[0] not in {*first, *back, *second, *third}
    # Out, gone, then back in: announced, so the "left out" notice does not stand.
    assert db.epic_preview_reconcile("p", {}, notices) == []
    assert len(db.epic_preview_reconcile("p", {2: Wanted(IN)}, notices)) == 1
    # In, gone and back in is quiet, like a pull request first seen in.
    assert db.epic_preview_reconcile("p", {}, notices) == []
    assert db.epic_preview_reconcile("p", {2: Wanted(IN)}, notices) == []


def _service(tmp_path, db=None, **kwargs) -> EpicPreviewService:
    return EpicPreviewService(
        None,
        store=db or open_db(str(tmp_path / "d.db"), 30),
        clone_dir=tmp_path / "clones",
        enabled=True,
        settle_s=0,
        **kwargs,
    )


def test_deliver_reads_back_an_unknown_try_and_never_posts_twice(tmp_path, monkeypatch):
    db = open_db(str(tmp_path / "d.db"), 30)
    sent: list[tuple[str, int, str, str]] = []
    service = _service(
        tmp_path,
        db,
        send_to_work=lambda repo, n, ident, text: sent.append((repo, n, ident, text)) or SENT,
    )
    db.epic_preview_reconcile(
        "p",
        {1: Wanted(OUT, "x"), 2: Wanted(OUT, "y")},
        lambda pull, want, ident: [(f"issue:o/r#{pull}", want.detail), (f"work:o/r#{pull}", "w")],
    )
    rows = {row.recipient: row for row in db.epic_preview_outbox_due()}
    # #1's comment was tried before a crash and landed; #2's was tried and did not.
    db.epic_preview_outbox_mark(rows["issue:o/r#1"].notice_id, "issue:o/r#1", TRYING)
    db.epic_preview_outbox_mark(rows["issue:o/r#2"].notice_id, "issue:o/r#2", TRYING)
    posted: list[tuple[int, str]] = []

    async def has(repo, number, tag):
        return number == 1

    async def post(repo, number, body):
        posted.append((number, body))
        return True

    monkeypatch.setattr(epic_preview, "comment_has", has)
    monkeypatch.setattr(epic_preview, "post_comment", post)

    asyncio.run(service.deliver())
    asyncio.run(service.deliver())

    assert [number for number, _body in posted] == [2]
    assert epic_preview.marker(rows["issue:o/r#2"].notice_id) in posted[0][1]
    assert sorted(n for _repo, n, _ident, _text in sent) == [1, 2]
    assert db.epic_preview_outbox_due() == []


def test_deliver_keeps_a_row_whose_chat_message_could_not_be_stored(tmp_path):
    db = open_db(str(tmp_path / "d.db"), 30)
    answers = iter([None, SKIPPED])
    service = _service(tmp_path, db, send_to_work=lambda *args: next(answers))
    db.epic_preview_reconcile(
        "p", {1: Wanted(OUT, "x")}, lambda pull, want, ident: [("work:o/r#1", "w")]
    )

    asyncio.run(service.deliver())
    assert [row.state for row in db.epic_preview_outbox_due()] == [PENDING]
    asyncio.run(service.deliver())
    assert db.epic_preview_outbox_due() == []


def _delivery(event: str, payload: dict) -> Delivery:
    import json

    return Delivery("Org/Code", "d", event, "", {}, json.dumps(payload).encode(), 0)


def test_apply_marks_the_epic_a_stack_or_a_retarget_touches(tmp_path):
    service = _service(tmp_path)
    service._branches[("org/code", 5)] = frozenset({"epic/5", "agent/issue-13"})

    def marked(event, payload):
        service._marks.clear()
        service.apply(_delivery(event, payload))
        return sorted(service._marks)

    pull = {"base": {"ref": "agent/issue-13"}, "head": {"ref": "agent/issue-14"}}
    assert marked("pull_request", {"pull_request": pull}) == [("org/code", 5)]
    moved = {"pull_request": {"base": {"ref": "master"}, "head": {"ref": "x"}}}
    moved["changes"] = {"base": {"ref": {"from": "epic/7"}}}
    assert marked("pull_request", moved) == [("org/code", 7)]
    assert marked("push", {"ref": "refs/heads/epic/8"}) == [("org/code", 8)]
    assert marked("push", {"ref": "refs/heads/epic/8-preview"}) == []
    assert marked("issues", {"issue": {}}) == []


def test_run_one_runs_again_when_marked_during_a_rebuild(tmp_path):
    service = _service(tmp_path)
    runs = []

    async def rebuild(repository, number):
        runs.append((repository, number))
        if len(runs) == 1:
            service.mark(repository, number)

    service.rebuild = rebuild
    service.mark("o/code", 5)
    asyncio.run(service.run_one(("o/code", 5)))
    assert ("o/code", 5) in service._due
    asyncio.run(service.run_one(("o/code", 5)))
    assert ("o/code", 5) not in service._due and ("o/code", 5) not in service._marks
    assert len(runs) == 2


def test_why_blames_a_stacked_head_only_for_its_own_changes(tmp_path, repo):
    """#4 is stacked on #1 here and adds only `c.txt`; #3 clashes with #1 in `a.txt`."""
    stacked = [Pull(1, "agent/issue-11", "epic/5"), Pull(4, "agent/issue-14", "agent/issue-11"),
               Pull(3, "agent/issue-13", "epic/5")]  # fmt: skip
    _child_of_one(tmp_path, repo)
    built = asyncio.run(build(_clone(tmp_path, repo), 5, place(stacked, "epic/5", [11, 14, 13])))

    assert built.states[1] == Wanted(IN) and built.states[4] == Wanted(IN)
    assert "clashes with #1 in" in built.states[3].detail


def _child_of_one(tmp_path, repo) -> str:
    work = tmp_path / "child"
    _git(tmp_path, "clone", "-q", str(repo), str(work))
    _git(work, "fetch", "-q", "origin", "refs/pull/1/head")
    _git(work, "checkout", "-q", "FETCH_HEAD")
    child = _commit(work, {"c.txt": "child\n"}, "child")
    _git(work, "push", "-q", "-f", "origin", f"{child}:refs/pull/4/head")
    return child


def test_deliver_keeps_each_recipients_notices_in_order(tmp_path, monkeypatch):
    """OUT fails to post, IN is queued after it: IN waits until OUT is posted, so the issue
    never ends on a stale "left out" (review of 7d325b86c)."""
    from datetime import UTC, datetime, timedelta

    db = open_db(str(tmp_path / "d.db"), 30)
    start = datetime.now(UTC)
    db.epic_preview_reconcile("p", {1: Wanted(IN)}, lambda *a: [])
    to = lambda pull, want, ident: [("issue:o/r#1", want.state)]  # noqa: E731
    db.epic_preview_reconcile("p", {1: Wanted(OUT, "x")}, to, start + timedelta(seconds=1))
    db.epic_preview_reconcile("p", {1: Wanted(IN)}, to, start + timedelta(seconds=2))
    posts, up = [], [False]

    async def post_comment(repository, number, body):
        if not up[0]:
            return False
        posts.append(body.split("\n")[0])
        return True

    async def comment_has(repository, number, tag):
        return False

    monkeypatch.setattr(epic_preview, "post_comment", post_comment)
    monkeypatch.setattr(epic_preview, "comment_has", comment_has)
    service = _service(tmp_path, db)
    asyncio.run(service.deliver())
    assert posts == [] and len(db.epic_preview_outbox_due()) == 2
    up[0] = True
    asyncio.run(service.deliver())
    assert posts == [OUT, IN] and db.epic_preview_outbox_due() == []


def test_rebuild_fails_when_the_layout_is_unread(tmp_path, repo, monkeypatch):
    """An unread layout is not an empty one: the owner check could not see a tracker's claim,
    so nothing is built and the rebuild is tried again (review of 7d325b86c)."""

    def unread():
        raise OSError("manifest unreadable")

    service = _service(tmp_path, layout=unread, url=lambda r: str(repo), environment=lambda: ENV)
    with pytest.raises(OSError):
        asyncio.run(service.rebuild("o/code", 5))
    asyncio.run(service.run_one(("o/code", 5)))
    assert ("o/code", 5) in service._due  # retried
    assert "refs/heads/epic/5-preview" not in _git(repo, "show-ref")


def test_deliver_gives_up_a_notice_it_could_not_send_for_days(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    db = open_db(str(tmp_path / "d.db"), 30)
    old = datetime.now(UTC) - timedelta(days=3)
    db.epic_preview_reconcile("p", {1: Wanted(OUT, "x")}, lambda *a: [("issue:o/r#1", "t")], old)
    posts = []

    async def post_comment(*args):
        posts.append(args)
        return True

    monkeypatch.setattr(epic_preview, "post_comment", post_comment)
    asyncio.run(_service(tmp_path, db).deliver())
    assert posts == [] and db.epic_preview_outbox_due() == []


def test_read_parts_keeps_only_the_epics_own_repository(monkeypatch):
    async def call_gh(argv, repository):
        out = (
            "https://api.github.com/repos/O/Issues 13\n"
            "https://api.github.com/repos/o/other 14\n"
            "https://api.github.com/repos/o/issues 12\n"
        )
        return 0, out.encode(), b""

    monkeypatch.setattr(epic_preview.epic_branch, "call_gh", call_gh)
    assert asyncio.run(epic_preview.read_parts("o/issues", 5)) == [13, 12]


def test_run_one_tries_a_failed_rebuild_again_after_a_growing_wait(tmp_path):
    clock = [1000.0]
    service = _service(tmp_path, clock=lambda: clock[0], sweep_s=900)
    fails = [epic_preview.Busy("x"), RuntimeError("gh down"), RuntimeError("gh down")]

    async def rebuild(repository, number):
        if fails:
            raise fails.pop(0)

    service.rebuild = rebuild
    key = ("o/code", 5)
    service.mark(*key)
    waits = []
    for _ in range(4):
        asyncio.run(service.run_one(key))
        waits.append(service._due.pop(key, None))
    assert waits == [1120.0, 1240.0, 1480.0, None]
    assert key not in service._failures


def test_deliver_leaves_the_rows_to_a_process_already_delivering(tmp_path):
    import fcntl

    db = open_db(str(tmp_path / "d.db"), 30)
    service = _service(tmp_path, db, send_to_work=lambda *args: SENT)
    db.epic_preview_reconcile("p", {1: Wanted(OUT, "x")}, lambda *a: [("work:o/r#1", "w")])
    (tmp_path / "clones").mkdir()
    with open(tmp_path / "clones" / "deliver.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        asyncio.run(service.deliver())
        assert [row.state for row in db.epic_preview_outbox_due()] == [PENDING]
    asyncio.run(service.deliver())
    assert db.epic_preview_outbox_due() == []


def test_owner_needs_an_open_labelled_epic_that_alone_owns_the_branch(monkeypatch, tmp_path):
    service = _service(tmp_path)
    issues = {
        ("o/code", 5): None,
        ("o/issues", 5): {"state": "open", "labels": ["epic-branch"]},
        ("o/code", 6): {"state": "closed", "labels": ["epic-branch"]},
    }

    async def read_issue(repository, number):
        return issues.get((repository, number))

    async def owner_problem(code, number, epic, layout):
        return "claimed by two" if number == 7 else ""

    monkeypatch.setattr(epic_preview, "read_issue", read_issue)
    monkeypatch.setattr(epic_preview.epic_branch, "owner_problem", owner_problem)
    layout = Layout(trackers={"o/code": ("o/issues",)})
    issues[("o/code", 7)] = {"state": "open", "labels": ["epic-branch"]}

    assert asyncio.run(service.owner("o/code", 5, layout)) == "o/issues#5"
    assert asyncio.run(service.owner("o/code", 6, layout)) == ""
    assert asyncio.run(service.owner("o/code", 7, layout)) == ""
    assert asyncio.run(service.owner("o/code", 8, layout)) == ""


def test_notice_text_names_the_pull_request_and_how_to_fix_it():
    item = Placed(Pull(3, "agent/issue-13", "epic/5", "https://x/pull/3"), None, 13)
    out = epic_preview.notice_text("o/code", 5, item, Wanted(OUT, "conflicts in `a.txt`"))
    assert "`epic/5-preview`" in out and "https://x/pull/3" in out
    assert "Merge `origin/epic/5` into `agent/issue-13`" in out
    assert "holds https://x/pull/3 again" in epic_preview.notice_text("o/code", 5, item, Wanted(IN))


def test_sweep_and_rebuild_push_the_preview_and_queue_each_notice_once(tmp_path, repo, monkeypatch):
    """The walkthrough end to end: a sweep marks the epic in its code repository; a rebuild
    reads the owner, parts and pull requests, pushes, and queues the clash's notices for the
    part's issue, the epic and the part's Work chat, once across two rebuilds."""
    db = open_db(str(tmp_path / "d.db"), 30)
    layout = Layout(trackers={"o/code": ("o/issues",)}, code={"o/issues": ("o/code",)})
    service = _service(
        tmp_path, db, layout=lambda: layout, url=lambda repository: str(repo),
        environment=lambda: ENV,
    )  # fmt: skip

    async def read_open_epics(repository):
        return [5] if repository == "o/issues" else []

    async def read_issue(repository, number):
        return {"state": "open", "labels": ["epic-branch"]} if repository == "o/issues" else None

    async def owner_problem(code, number, epic, layout):
        return ""

    async def read_parts(repository, number):
        return [11, 12, 13, 14]

    async def read_pulls(repository):
        return PULLS

    for name, fake in {
        "read_open_epics": read_open_epics, "read_issue": read_issue,
        "read_parts": read_parts, "read_pulls": read_pulls,
    }.items():  # fmt: skip
        monkeypatch.setattr(epic_preview, name, fake)
    monkeypatch.setattr(epic_preview.epic_branch, "owner_problem", owner_problem)

    asyncio.run(service.sweep())
    assert ("o/code", 5) in service._due

    built = asyncio.run(service.rebuild("o/code", 5))
    assert built is not None and built.pushed
    assert _git(repo, "rev-parse", "refs/heads/epic/5-preview") == built.commit
    recipients = sorted(row.recipient for row in db.epic_preview_outbox_due())
    assert recipients == sorted(
        [
            *(f"issue:o/issues#{n}" for n in (5, 5, 13, 14)),
            "work:o/issues#13",
            "work:o/issues#14",
        ]
    )
    # Unchanged inputs: no push, nothing new to say.
    again = asyncio.run(service.rebuild("o/code", 5))
    assert again is not None and not again.pushed
    assert len(db.epic_preview_outbox_due()) == 6
