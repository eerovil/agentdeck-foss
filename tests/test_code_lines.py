"""Changed lines without whole-line comments, counted in a local checkout (#4812)."""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from agentdeck import code_lines
from agentdeck.code_lines import Counted, LocalCounter, count_patch, is_comment
from agentdeck.web.work_view import _code_lines_row


def _git(repo, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _commit(repo, files: dict[str, str | None], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "checkout"
    path.mkdir()
    _git(path, "init", "-q", "-b", "master")
    return path


@pytest.mark.parametrize(
    ("path", "line", "comment"),
    [
        ("a.py", "    # why it is so", True),
        ("a.py", "x = 1  # trailing", False),
        ("a.py", "", False),
        ("a.sh", "#!/bin/sh", False),
        ("a.py", "# -*- coding: latin-1 -*-", False),
        ("a.rb", "# frozen_string_literal: true", False),
        ("a.rb", "# encoding: utf-8", False),
        ("a.go", "//export Foo", False),
        ("a.hs", "-- note", True),
        ("a.hs", "--> x", False),
        ("a.hs", "--→ x", False),
        ("a.hs", "--é not an operator", True),
        ("a.ts", "// note", True),
        ("a.ts", "/// <reference types='x' />", False),
        ("a.cs", "/// <summary>", True),
        ("a.go", "//go:build linux", False),
        ("a.c", "/* one line */", True),
        ("a.c", "/* one */ x = 1;", False),
        ("a.c", " * middle of a block", False),
        ("a.c", "*ptr = value;", False),
        ("a.css", "* { margin: 0 }", False),
        ("a.css", "// not a css comment", False),
        ("a.scss", "// a sass comment", True),
        ("w.yml", "    # install deps", False),
        ("a.sql", "-- note", True),
        ("a.html", "<!-- note -->", True),
        ("a.html", "<!-- open", False),
        ("Makefile", "# a make comment", False),
        ("a.md", "# A heading", False),
    ],
)
def test_a_comment_is_only_a_whole_line_plainly_one(path, line, comment):
    assert is_comment(path, line) is comment


def test_a_patch_counts_code_lines_per_file_and_both_names_of_a_rename(repo):
    body = "\n".join(f"value_{n} = {n}" for n in range(20)) + "\n"
    base = _commit(repo, {"a.py": "x = 1\n", "old.py": body, "gone.c": "int x;\n"}, "base")
    head = _commit(
        repo,
        {
            "a.py": "# say why\nx = 2\n# and more\n\n",
            "old.py": None,
            "new name.py": body + "# moved\n",
            "gone.c": None,
            "b.bin": "\0\1\2",
        },
        "head",
    )
    patch = _git(repo, "diff", "-U0", "-M", "--no-color", f"{base}...{head}")
    counted = count_patch(patch)
    assert counted is not None
    assert counted.files == {
        "a.py": (2, 1),  # ``x = 2`` and the blank line added, ``x = 1`` removed
        "new name.py": (0, 0),
        "gone.c": (0, 1),
        "b.bin": (0, 0),
    }
    assert counted.renamed == {"old.py", "new name.py"}
    assert counted.total == 4
    assert counted.whole == {"gone.c": "deleted", "b.bin": "created"}


async def test_a_minor_fix_may_touch_an_existing_file_the_pull_request_had_not(repo, monkeypatch):
    """#5296: a fix of three comment lines in a script no earlier commit of the pull request had
    touched was refused as a file it adds. Read from real ``git diff`` output: a line edit
    passes; a file created, deleted or changed with no lines to count is refused, and why."""
    from agentdeck import work_router

    script = "#!/bin/sh\n# Takes the lock of the old suite,\n# which sets HELD=1.\nset -u\n"
    files = {"src/a.py": "x = 1\n", "bin/test.sh": script, "pic.webp": "\0\1", "run.sh": "ls\n"}
    base = _commit(repo, files, "base")

    async def pull_files(repository, number):
        return {*files, "new.py", "sub"}

    counter = LocalCounter()
    counter.remember("o/r", str(repo))
    monkeypatch.setattr(code_lines, "COUNTER", counter)
    monkeypatch.setattr(work_router, "pull_files", pull_files)

    async def refusal(head: str, old: str = base) -> str:
        why: list[str] = []
        before = frozenset({"src/a.py"})
        passed = await work_router.no_code_between("o/r", 9, old, head, before, minor=True, why=why)
        assert passed is not bool(why)
        return "".join(why)

    reworded = script.replace("# which sets HELD=1.\n", "").replace("the old suite,", "all runs.")
    comment = _commit(repo, {"bin/test.sh": reworded}, "comment only")
    assert (await counter.count("o/r", base, comment, ancestor=True)).whole == {}
    assert await refusal(comment) == ""
    code = _commit(repo, {"run.sh": "ls -l\n"}, "one line of code")
    assert await refusal(code) == ""

    for changed, said in (
        ({"new.py": "# only a comment\n"}, "it creates the code file `new.py`"),
        ({"run.sh": None}, "it deletes the code file `run.sh`"),
        ({"pic.webp": "\0\2"}, "it changes `pic.webp`, which the pull request did not"),
    ):
        _git(repo, "checkout", "-q", "--detach", base)
        assert (await refusal(_commit(repo, changed, "whole"))).startswith(said), changed

    _git(repo, "checkout", "-q", "--detach", base)
    (repo / "run.sh").chmod(0o755)
    assert "has no lines to count" in await refusal(_commit(repo, {}, "mode only"))

    def submodule(sha: str) -> str:
        _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "s")
        return _git(repo, "rev-parse", "HEAD")

    was = submodule("a" * 40)
    assert "a submodule" in await refusal(submodule("b" * 40), was)


def test_a_removed_line_is_read_by_the_old_name_of_a_rename():
    patch = (
        "diff --git a/notes.txt b/notes.py\nrename from notes.txt\nrename to notes.py\n"
        "--- a/notes.txt\n+++ b/notes.py\n@@ -1 +1 @@\n-# text\n+# comment\n"
    )
    assert count_patch(patch).files == {"notes.py": (0, 1)}


def test_a_quoted_name_leaves_the_whole_patch_uncounted():
    patch = 'diff --git "a/t\\tab.py" "b/t\\tab.py"\n--- "a/t\\tab.py"\n+++ "b/t\\tab.py"\n'
    assert count_patch(patch + "@@ -1 +1 @@\n-a\n+b\n") is None


async def test_counts_only_where_a_checkout_holds_both_commits_and_keeps_only_counts(repo):
    base = _commit(repo, {"a.py": "x = 1\n"}, "base")
    head = _commit(repo, {"a.py": "# why\nx = 2\n"}, "head")
    counter = LocalCounter()
    assert await counter.count("o/r", base, head) is None, "no checkout remembered"
    counter.remember("O/R", str(repo.parent / "missing"))
    assert await counter.count("o/r", base, "f" * 40) is None
    assert counter._counted == {}, "an unknown is not kept as a count"
    counter.remember("o/r", str(repo.parent / "missing"))
    calls = []
    real = counter._count_in

    async def counting(*args):
        calls.append(args)
        return await real(*args)

    counter._count_in = counting
    assert await counter.count("o/r", base, "f" * 40) is None
    assert calls == [], "an unknown stands a while for the same checkouts"
    counter.remember("o/r", str(repo))
    counted = await counter.count("o/r", base, head)
    assert counted == Counted({"a.py": (1, 1)})
    assert counter.held("o/r", base, head.upper()) is counted
    assert counter.held("o/r", "e" * 40, head) is None, "another base is another diff"


async def test_a_candidate_checkout_is_remembered_only_once_it_counted(repo):
    """A Work's chat cwds are tried first, but a deleted or wrong one never takes a place from
    the checkout that holds the commits (#4812 design review)."""
    base = _commit(repo, {"a.py": "x = 1\n"}, "base")
    head = _commit(repo, {"a.py": "# why\nx = 2\n"}, "head")
    counter = LocalCounter()
    gone = [str(repo.parent / f"gone-{n}") for n in range(code_lines._CHECKOUTS + 1)]
    assert await counter.count("o/r", base, head, candidates=gone) is None
    assert not counter.has_checkout("o/r"), "a path that counted nothing is not remembered"
    counted = await counter.count("o/r", base, head, candidates=(gone[0], str(repo)))
    assert counted == Counted({"a.py": (1, 1)})
    assert counter._checkouts["o/r"] == [str(repo)]
    # A checkout of the repository still waiting for the commits is remembered, so the row is
    # tried again; one of another repository is not (#4822 review).
    _git(repo, "remote", "add", "origin", "https://github.com/O/R.git")
    waiting, other = LocalCounter(), LocalCounter()
    assert await waiting.count("o/r", "e" * 40, head, candidates=(str(repo),)) is None
    assert waiting._checkouts["o/r"] == [str(repo)]
    assert await other.count("o/x", "e" * 40, head, candidates=(str(repo),)) is None
    assert not other.has_checkout("o/x")
    assert await counter.count("o/r", "--output=/tmp/x", head, candidates=(str(repo),)) is None
    assert await counter.count("o/r", base, "-" + head[1:]) is None, "commit ids only"


async def test_an_unknown_stands_for_the_same_checkouts_in_any_order(repo, tmp_path):
    head = _commit(repo, {"a.py": "x = 1\n"}, "head")
    counter = LocalCounter()
    counter.remember("o/r", str(repo))
    counter.remember("o/r", str(tmp_path / "other"))
    assert await counter.count("o/r", "e" * 40, head) is None
    counter.remember("o/r", str(repo))
    calls = []

    async def counting(*args):
        calls.append(args)

    counter._count_in = counting
    assert await counter.count("o/r", "e" * 40, head) is None
    assert calls == [], "remembering one again only reordered them"


async def test_a_minor_fix_count_needs_the_old_head_to_be_an_ancestor(repo):
    base = _commit(repo, {"a.py": "x = 1\n"}, "base")
    old = _commit(repo, {"a.py": "x = 2\n"}, "old")
    new = _commit(repo, {"a.py": "x = 3\n# why\n"}, "new")
    _git(repo, "checkout", "-q", "-b", "rewrite", base)
    rewritten = _commit(repo, {"a.py": "y = 9\n"}, "rewritten")
    counter = LocalCounter()
    counter.remember("o/r", str(repo))
    assert await counter.count("o/r", old, new, ancestor=True) == Counted({"a.py": (1, 1)})
    assert await counter.count("o/r", old, rewritten, ancestor=True) is None
    assert counter.held("o/r", old, new) is None, "a fix's own diff is not a pull request's size"


def test_the_work_row_takes_the_local_count_of_its_head_and_leaves_the_rest(monkeypatch):
    counter = LocalCounter()
    counter._keep(("o/r", "b", "h", False), Counted({"a.py": (3, 1)}))
    counter._keep(("o/r", "b2", "h", False), Counted({"a.py": (5, 0)}))
    monkeypatch.setattr(code_lines, "COUNTER", counter)
    row = {
        "headRefOid": "H",
        "baseRefOid": "B",
        "files": [
            {"path": "a.py", "additions": 9, "deletions": 4},
            {"path": "x.png", "additions": 0, "deletions": 0},
        ],
    }
    recounted = _code_lines_row("O/R", row)
    assert recounted["files"] == [
        {"path": "a.py", "additions": 3, "deletions": 1},
        {"path": "x.png", "additions": 0, "deletions": 0},
    ]
    assert row["files"][0]["additions"] == 9, "the cached row keeps GitHub's numbers"
    retargeted = _code_lines_row("o/r", {**row, "baseRefOid": "b2"})
    assert retargeted["files"][0]["additions"] == 5, "one head against two bases: two counts"
    no_base = {k: v for k, v in row.items() if k != "baseRefOid"}
    assert _code_lines_row("o/r", no_base) == no_base
    assert _code_lines_row("o/r", {**row, "headRefOid": "other"}) == {**row, "headRefOid": "other"}


async def test_the_review_counters_take_the_local_count_and_fall_back_to_github(monkeypatch):
    from agentdeck import review_paperwork, review_refs, work_router

    class Fake:
        def __init__(self) -> None:
            self.asked: list[tuple] = []

        async def count(self, repository, base, head, *, ancestor=False):
            self.asked.append((repository, base, head, ancestor))
            if head == "local":
                return Counted({"src/a.py": (2, 1)}, frozenset())
            return None

    fake = Fake()
    monkeypatch.setattr(code_lines, "COUNTER", fake)

    async def run(argv, timeout=None, **kw):
        if argv[1:3] == ["pr", "view"] and "baseRefName,baseRefOid" in argv:
            return 0, b'{"baseRefName": "master", "baseRefOid": "basesha"}'
        if argv[1:3] == ["pr", "view"]:
            head = "local" if argv[3] == "1" else "remote"
            row = {"body": "", "files": [], "baseRefOid": "basesha", "headRefOid": head}
            return 0, json.dumps({**row, "additions": 700, "deletions": 400}).encode()
        if argv[1:3] == ["issue", "view"]:
            return 0, b'{"comments": []}'
        if argv[2] == "repos/o/r":
            return 0, b'{"default": "master"}'
        return 0, b'{"files": [["src/a.py", 50]]}'

    monkeypatch.setattr(review_refs.gh_cli, "run", run)
    monkeypatch.setattr(review_paperwork.gh_cli, "run", run)
    assert await review_refs.diff_sizes("o/r", 9, ("local", "local")) == {"local": 3}
    assert await review_refs.diff_sizes("o/r", 9, ("local", "remote")) == {
        "local": 50,
        "remote": 50,
    }, "one head GitHub's: both are, so growth compares like with like"
    assert (await review_paperwork.read("o/r", 1, "o/r", 5)).changed == 3
    assert (await review_paperwork.read("o/r", 2, "o/r", 5)).changed == 1100
    assert ("o/r", "basesha", "local", False) in fake.asked

    compared: list[tuple] = []

    async def github_compare(repository, old, new):
        compared.append((old, new))
        return None

    monkeypatch.setattr(work_router, "compared_changes", github_compare)

    async def files(repository, number):
        return {"src/a.py"}

    monkeypatch.setattr(work_router, "pull_files", files)
    before = frozenset({"src/a.py"})
    why: list[str] = []
    assert not await work_router.no_code_between(
        "o/r", 9, "old", "remote", before, minor=True, why=why
    )
    assert compared == [("old", "remote")], "unknown locally: GitHub's compare decides"
    assert ("o/r", "old", "remote", True) in fake.asked
    assert await work_router.no_code_between("o/r", 9, "old", "local", before, minor=True)
    assert compared == [("old", "remote")], "counted locally: no compare call"


class _Overview:
    def __init__(self):
        self.refreshes = 0

    def refresh_soon(self):
        self.refreshes += 1


class _Resolver:
    reads_github = True

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def refresh_base(self, repository, number):
        self.calls.append((repository, number))
        return self.answers.pop(0)


def _app(resolver, overview):
    from types import SimpleNamespace

    assistant = SimpleNamespace(context_resolver=resolver)
    return SimpleNamespace(state=SimpleNamespace(assistant=assistant, work_overview=overview))


async def test_a_row_count_reads_a_missing_base_once_and_rebuilds_the_overview(repo):
    """The base read once is kept for the step's retries, and the overview is rebuilt even when
    no checkout counted it, so neither a retry nor the next build reads it again (#4812)."""
    from agentdeck.row_counts import RowCounts, Wanted

    base = _commit(repo, {"a.py": "x = 1\n"}, "base")
    head = _commit(repo, {"a.py": "# why\nx = 2\n"}, "head")
    resolver, overview = _Resolver([base]), _Overview()
    step = RowCounts(LocalCounter())
    step._app = _app(resolver, overview)
    step._wanted = {("o/r", 7): Wanted("o/r", 7, None, head, (str(repo),))}
    assert await step._run() is False, "counted: nothing left to try"
    assert overview.refreshes == 1
    assert step._wanted[("o/r", 7)].base == base
    assert step._counter.held("o/r", base, head) == Counted({"a.py": (1, 1)})
    assert await step._run() is False
    assert resolver.calls == [("o/r", 7)], "the base is not read again"
    assert overview.refreshes == 1, "nothing new landed"


async def test_a_row_count_rebuilds_once_per_count_and_keeps_every_works_checkouts(repo):
    """A count the counter dropped from memory and made again is not news (#4822 helpers), and
    a pull request a pass reaches twice keeps the checkouts of both reaches."""
    from agentdeck.row_counts import RowCounts, Wanted

    base = _commit(repo, {"a.py": "x = 1\n"}, "base")
    head = _commit(repo, {"a.py": "# why\nx = 2\n"}, "head")
    overview = _Overview()
    step = RowCounts(LocalCounter())
    step.offer(
        _app(None, overview),
        [Wanted("o/r", 7, base, head, (str(repo),)), Wanted("O/R", 7, base, head, ())],
    )
    await step._task
    assert step._wanted[("o/r", 7)].checkouts == (str(repo),)
    assert overview.refreshes == 1
    step._counter._counted.clear()
    assert await step._run() is False
    assert overview.refreshes == 1, "made again, but reported already"


async def test_a_row_count_that_failed_is_tried_again_by_its_own_timer(repo, monkeypatch):
    """No Deckhand or overview pass comes on a quiet deck, so the step arms its own retry
    (#4812 design review); a pull request no checkout here may hold keeps no timer."""
    from agentdeck.row_counts import RowCounts, Wanted

    head = _commit(repo, {"a.py": "x = 1\n"}, "head")
    resolver, overview = _Resolver([None, "e" * 40]), _Overview()
    step = RowCounts(LocalCounter())
    monkeypatch.setattr(step, "RETRY_S", 0.01)
    step.offer(_app(resolver, overview), [Wanted("o/r", 7, None, head)])
    await step._task
    assert step._timer is not None, "a failed base read is tried again"
    assert overview.refreshes == 0
    for _ in range(100):
        if overview.refreshes:
            break
        await asyncio.sleep(0.01)
    await step._task
    assert resolver.calls == [("o/r", 7), ("o/r", 7)], "the timer read the base again"
    assert overview.refreshes == 1
    assert step._timer is None, "no checkout of o/r here: nothing left to try"
    resolver.reads_github = False
    step._wanted = {("o/r", 8): Wanted("o/r", 8, "e" * 40, head)}
    await step._run_all()
    assert step._timer is None, "no checkout of o/r here: nothing to try again"


async def test_a_row_that_raises_keeps_the_other_rows_count_and_rebuild(repo):
    """One row's failed read does not drop another row's count, whose rebuild would otherwise
    never come: the count is held by the next try (#4822 review)."""
    from agentdeck.row_counts import RowCounts, Wanted

    base = _commit(repo, {"a.py": "x = 1\n"}, "base")
    head = _commit(repo, {"a.py": "# why\nx = 2\n"}, "head")

    class Raising(_Resolver):
        async def refresh_base(self, repository, number):
            raise OSError("cache read failed")

    overview, counter = _Overview(), LocalCounter()
    counter.remember("o/r", str(repo))
    step = RowCounts(counter)
    wanted = [Wanted("o/r", 1, None, head), Wanted("o/r", 2, base, head)]
    step.offer(_app(Raising([]), overview), wanted)
    await step._task
    assert counter.held("o/r", base, head) == Counted({"a.py": (1, 1)})
    assert overview.refreshes == 1
    assert step._timer is not None, "the raising row is tried again"
    step._timer.cancel()


def test_the_overview_pass_wants_each_open_pull_request_with_its_works_chat_cwds():
    """Every open pull request a Work shows, registered or found, with its Work's chats' cwds;
    a merged one and one with no row are not wanted (#4812 design review)."""
    from types import SimpleNamespace

    from agentdeck.row_counts import Wanted
    from agentdeck.web.work_view import _wanted_counts
    from agentdeck.work_facts import Registration

    url = "https://github.com/O/R/pull/{}".format
    sessions = {"a": SimpleNamespace(cwd="/w/a"), "a2": SimpleNamespace(cwd="/w/a")}
    sessions["b"] = SimpleNamespace(cwd=None)
    snapshot = SimpleNamespace(legs={"a": ("a", "a2")}, state=SimpleNamespace(sessions=sessions))
    memberships = (SimpleNamespace(chat_id="a"), SimpleNamespace(chat_id="b"))
    candidates = [SimpleNamespace(work=SimpleNamespace(memberships=memberships))]
    inputs = [(None, ({"url": url(1)},), (Registration(url(2), True), Registration(url(3), True)))]
    rows = {
        url(1).lower(): {"state": "OPEN", "headRefOid": "h1", "baseRefOid": "b1"},
        url(2).lower(): {"state": "OPEN", "headRefOid": "h2"},
        url(3).lower(): {"state": "MERGED", "headRefOid": "h3", "baseRefOid": "b3"},
    }
    assert _wanted_counts(snapshot, inputs, candidates, rows) == [
        Wanted("O/R", 1, "b1", "h1", ("/w/a",)),
        Wanted("O/R", 2, None, "h2", ("/w/a",)),
    ]
