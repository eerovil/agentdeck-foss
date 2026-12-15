"""An epic's release pull request: squash, and a review note of what no part covered (#5239)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from agentdeck import agent_review, epic_release
from agentdeck.epic_release import Note, Part, fitting, is_release, merge_method, reviewed_digest
from agentdeck.poller_engine.github import review_diff_digest
from agentdeck.review_history import ACCEPTED, ASKED, PASS, SHIP_NOTE, ReviewEvent

PART = "eerovil/agentdeck#11"


def test_only_a_same_repository_epic_branch_into_the_default_branch_squashes():
    assert is_release("epic/7", "master", "master", cross=False)
    assert merge_method("merge", "epic/7", "master", "master", cross=False) == "squash"
    # A part keeps the project's style; so does an epic branch into anything but the default
    # branch, a fork's branch of that name, a name that only starts like one, and an unread
    # default branch.
    for head, base, default, cross in [
        ("agent/issue-8", "master", "master", False),
        ("agent/issue-8", "epic/7", "master", False),
        ("epic/7", "epic/8", "master", False),
        ("epic/7", "master", "master", True),
        ("epic/7x", "master", "master", False),
        ("epic/7", "master", "", False),
    ]:
        assert merge_method("rebase", head, base, default, cross=cross) == "rebase"


def _event(kind, head="a" * 40, seq=1, **data):
    return ReviewEvent(PART, head, float(seq), kind, f"k{seq}", data, seq)


def test_only_a_reviewers_own_pass_counts_as_a_reviewed_part():
    head = "a" * 40
    assert reviewed_digest([_event(PASS, digest="D")], head) == "d"
    # Each of these is a pass the release merges on, but no reviewer read that head's code.
    for data in (
        {"minor": True},
        {"no-code": "b" * 40},
        {"doc-only": "b" * 40},
        {"note": SHIP_NOTE},
        {"by": "a Merge press"},
    ):
        assert reviewed_digest([_event(PASS, digest="D", **data)], head) == ""
    assert reviewed_digest([_event(ACCEPTED, digest="D")], head) == ""
    # A reviewer who posts the pass under their own login is still a reviewer.
    assert reviewed_digest([_event(PASS, digest="D", by="someone")], head) == "d"
    # A review asked for after the pass is awaited; another head's pass is not this one's.
    assert reviewed_digest([_event(PASS, digest="D"), _event(ASKED, seq=2)], head) == ""
    assert reviewed_digest([_event(PASS, head="c" * 40, digest="D")], head) == ""


def test_a_note_fits_only_the_pull_request_base_and_head_it_was_read_for():
    note = Note("eerovil/agentdeck#5", "master", "a" * 40, "text")
    assert fitting(note, "EeroVil/AgentDeck#5", "master", "A" * 40) == "text"
    assert fitting(note, "eerovil/agentdeck#6", "master", "a" * 40) == ""
    assert fitting(note, "eerovil/agentdeck#5", "epic/9", "a" * 40) == ""
    assert fitting(note, "eerovil/agentdeck#5", "master", "b" * 40) == ""
    assert fitting(None, "eerovil/agentdeck#5", "master", "a" * 40) == ""
    assert Note.from_dict(note.as_dict()) == note
    assert Note.from_dict({"pull": "x#1", "base": "", "head": "h", "text": "t"}) is None


def _run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, path: str, text: str, message: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)
    _run(repo, "add", "-A")
    _run(repo, "commit", "-qm", message)
    return _run(repo, "rev-parse", "HEAD")


def _merge(repo: Path, branch: str, message: str) -> str:
    _run(repo, "merge", "-q", "--no-ff", "-m", message, branch)
    return _run(repo, "rev-parse", "HEAD")


def _pr_digest(repo: Path, base: str, head: str) -> str:
    """What a reviewer's pass names: the digest of the part's three-dot diff."""
    return review_diff_digest(_run(repo, "diff", f"{base}...{head}") + "\n") or ""


def _note(repo: Path, head: str, parts, passes) -> str:
    def history(ref):
        return [
            ReviewEvent(ref, part_head, 1.0, PASS, "k", {"digest": digest}, 1)
            for name, part_head, digest in passes
            if name == ref
        ]

    steps = asyncio.run(
        epic_release.walk(
            agent_review.git,
            repo,
            base_ref="master",
            head=head,
            parts=parts,
            history=history,
            digest=review_diff_digest,
        )
    )
    return epic_release.render("o/r#1", "epic/1", "master", head, steps)


@pytest.fixture
def repo(tmp_path):
    _run(tmp_path, "init", "-q", "-b", "master")
    _commit(tmp_path, "lib/a.py", "one\ntwo\nthree\n", "start")
    _run(tmp_path, "checkout", "-qb", "epic/1")
    return tmp_path


def _part(repo: Path, name: str, path: str, text: str, passes: list | None) -> str:
    """A part branch off the epic branch with one commit, reviewed when ``passes`` is given."""
    _run(repo, "checkout", "-q", "-b", name, "epic/1")
    head = _commit(repo, path, text, name)
    if passes is not None:
        passes.append((f"o/r#{name}", head, _pr_digest(repo, "epic/1", head)))
    _run(repo, "checkout", "-q", "epic/1")
    return head


def test_a_part_whose_change_git_moved_to_a_renamed_path_is_reviewed_in_full(repo):
    passes: list = []
    good = _part(repo, "11", "lib/b.py", "bee\n", passes)
    m11 = _merge(repo, "11", "merge part 11")
    # Part 12 was reviewed against the old path; part 13 renames the module first, and Git
    # places part 12's change at the new path: what landed is not what was reviewed.
    moved = _part(repo, "12", "lib/a.py", "one\nTWO\nthree\n", passes)
    _run(repo, "checkout", "-q", "-b", "13")
    _run(repo, "mv", "lib/a.py", "lib/renamed.py")
    renamed = _commit(repo, "lib/renamed.py", "one\ntwo\nthree\n", "part 13")
    passes.append(("o/r#13", renamed, _pr_digest(repo, "epic/1", renamed)))
    _run(repo, "checkout", "-q", "epic/1")
    m13 = _merge(repo, "13", "merge part 13")
    m12 = _merge(repo, "12", "merge part 12")
    # Part 17 changes the first of two alike functions; a merge that puts the same lines into
    # the second one lands a diff with the same digest, at another place (#5242 review).
    twin = "def a():\n    x = 1\n    return x\n\n\ndef b():\n    x = 1\n    return x\n"
    _commit(repo, "lib/f.py", twin, "two alike functions")
    placed = _part(repo, "17", "lib/f.py", twin.replace("x = 1", "x = 2", 1), passes)
    _run(repo, "merge", "-q", "--no-ff", "--no-commit", "17")
    (repo / "lib/f.py").write_text(twin[::-1].replace("1 = x", "2 = x", 1)[::-1])
    _run(repo, "commit", "-qam", "merge part 17")
    m17 = _run(repo, "rev-parse", "HEAD")
    assert review_diff_digest(_run(repo, "diff", f"{m17}^", m17) + "\n") == passes[-1][2]
    parts = [
        Part("o/r#11", good, m11),
        Part("o/r#12", moved, m12),
        Part("o/r#13", renamed, m13),
        Part("o/r#17", placed, m17),
    ]

    text = _note(repo, m17, parts, passes)
    covered, full = text.split("Review in full:")
    assert f"`{m11[:12]}` merges o/r#11" in covered
    assert f"`{m13[:12]}` merges o/r#13" in covered
    assert f"`{m12[:12]}`" in full and "lib/renamed.py" in full and "+TWO" in full
    assert f"`{m17[:12]}`" in full and "o/r#17" not in covered
    assert "+bee" not in text
    assert "every other commit of this pull request is reviewed in full" in text


def test_unreviewed_parts_direct_pushes_and_conflict_fixes_are_reviewed_in_full(repo):
    passes: list = []
    unreviewed = _part(repo, "14", "lib/c.py", "unreviewed\n", None)
    m14 = _merge(repo, "14", "merge part 14")
    direct = _commit(repo, "lib/d.py", "direct\n", "pushed directly")
    # A conflict fixed in the merge commit changes what landed.
    p15 = _part(repo, "15", "lib/b.py", "fifteen\n", passes)
    _run(repo, "merge", "-q", "--no-ff", "--no-commit", "15")
    (repo / "lib/b.py").write_text("fifteen\nfixed while merging\n")
    _run(repo, "commit", "-qam", "merge part 15")
    m15 = _run(repo, "rev-parse", "HEAD")
    # Master moves on and is merged in cleanly: still reviewed in full, as the issue asks.
    _run(repo, "checkout", "-q", "master")
    _commit(repo, "lib/e.py", "from master\n", "master work")
    _run(repo, "checkout", "-q", "epic/1")
    base_merge = _merge(repo, "master", "merge master")
    parts = [Part("o/r#14", unreviewed, m14), Part("o/r#15", p15, m15)]

    text = _note(repo, base_merge, parts, passes)
    covered, full = text.split("Review in full:")
    assert "Covered: none." in covered
    assert f"`{base_merge[:12]}`" in full and "+from master" in full
    assert f"`{m14[:12]}`" in full and "+unreviewed" in full
    assert f"`{direct[:12]}`" in full and "+direct" in full
    assert f"`{m15[:12]}`" in full and "+fixed while merging" in full


def test_parts_fast_forwarded_onto_the_epic_branch_are_one_step_each(repo):
    """#5260 lands a part by fast-forwarding the epic branch to its head: no merge commit, and
    the epic's first-parent line runs through the part's own commits (#5239 live check)."""
    passes: list = []

    def land(name: str) -> str:
        _run(repo, "merge", "-q", "--ff-only", name)
        return _run(repo, "rev-parse", "HEAD")

    # Part 19 changes a line and is fast-forwarded; a direct push reverts it; part 20 adds an
    # unrelated file, reviewed from the revert. Its diff from the epic's start matches that
    # review, yet the step from part 19 holds the revert and is not covered (#5273 review).
    p19 = _part(repo, "19", "lib/a.py", "one\nTWO\nthree\n", passes)
    land("19")
    _commit(repo, "lib/a.py", "one\ntwo\nthree\n", "revert part 19 directly")
    p20 = _part(repo, "20", "lib/y.py", "why\n", passes)
    land("20")
    # Part 21: two commits and its own merge of master, reviewed, fast-forwarded.
    _run(repo, "checkout", "-q", "-b", "21", "epic/1")
    _commit(repo, "lib/b.py", "bee\n", "part 21 first")
    _run(repo, "checkout", "-q", "master")
    _commit(repo, "lib/m.py", "from master\n", "master work")
    _run(repo, "checkout", "-q", "21")
    _merge(repo, "master", "part 21 merges master")
    p21 = _commit(repo, "lib/b.py", "bee\nbuzz\n", "part 21 second")
    passes.append(("o/r#21", p21, _pr_digest(repo, "epic/1", p21)))
    _run(repo, "checkout", "-q", "epic/1")
    assert land("21") == p21
    # Part 22, unreviewed, fast-forwarded.
    p22 = _part(repo, "22", "lib/c.py", "unreviewed\n", None)
    land("22")
    # Part 23 is reviewed, then a direct push lands on the epic branch, then part 23 merges
    # the epic in and is fast-forwarded: its step carries the push and is not covered.
    p23_reviewed = _part(repo, "23", "lib/d.py", "twenty-three\n", passes)
    direct = _commit(repo, "lib/e.py", "pushed directly\n", "pushed directly")
    _run(repo, "checkout", "-q", "23")
    p23 = _merge(repo, "epic/1", "part 23 merges the epic")
    passes.append(("o/r#23", p23, _pr_digest(repo, p23_reviewed, p23)))
    _run(repo, "checkout", "-q", "epic/1")
    land("23")
    # Part 24, reviewed and fast-forwarded; then the epic's chat pushes a fix.
    p24 = _part(repo, "24", "lib/f.py", "twenty-four\n", passes)
    land("24")
    fix = _commit(repo, "lib/f.py", "twenty-four\nfixed\n", "fix on the epic")
    parts = [
        Part(f"o/r#{n}", h, h)
        for n, h in (
            ("19", p19),
            ("20", p20),
            ("21", p21),
            ("22", p22),
            ("23", p23),
            ("24", p24),
        )
    ]

    text = _note(repo, fix, parts, passes)
    covered, full = text.split("Review in full:")
    assert f"`{p21[:12]}` merges o/r#21" in covered and "+buzz" not in text
    assert f"`{p24[:12]}` merges o/r#24" in covered and "+twenty-four\n" not in full.replace(
        "+fixed", ""
    )
    assert "+from master" not in text, "part 21's own merge of master landed with its review"
    assert f"`{p22[:12]}` (fast-forward to o/r#22)" in full and "+unreviewed" in full
    assert f"`{p23[:12]}`" in full and "+pushed directly" in full and direct[:12] not in text
    assert f"`{fix[:12]}`" in full and "+fixed" in full
    assert f"`{p19[:12]}` merges o/r#19" in covered
    assert f"`{p20[:12]}` (fast-forward to o/r#20)" in full and "-TWO" in full and "+why" in full
    assert text.count("`git diff ") == 4


def test_a_forwarded_part_reviewed_from_where_the_epic_began_on_master_is_covered(repo):
    """Epic 1948's shape: the part branched off an older master and took in the newer master
    the epic began at; its reviewer read it from there, while its first-parent line runs back
    to the older commit."""
    old = _run(repo, "rev-parse", "master")
    _run(repo, "checkout", "-q", "master")
    _commit(repo, "lib/m.py", "newer master\n", "master work")
    _run(repo, "branch", "-f", "epic/1", "master")
    _run(repo, "checkout", "-q", "-b", "31", old)
    _commit(repo, "lib/b.py", "bee\n", "part 31 first")
    _merge(repo, "master", "part 31 merges master")
    p31 = _commit(repo, "lib/b.py", "bee\nbuzz\n", "part 31 second")
    passes = [("o/r#31", p31, _pr_digest(repo, "epic/1", p31))]
    _run(repo, "checkout", "-q", "epic/1")
    _run(repo, "merge", "-q", "--ff-only", "31")

    text = _note(repo, p31, [Part("o/r#31", p31, p31)], passes)
    assert f"`{p31[:12]}` merges o/r#31" in text and "Review in full: none." in text


def test_parts_merged_the_usual_way_under_a_forwarded_part_keep_their_own_steps(repo):
    """A part merged by a merge commit below a fast-forwarded one is its own step, and so is a
    commit pushed before it; a part missing from the checkout is no step (#5273 helpers)."""
    passes: list = []
    pushed = _commit(repo, "lib/p.py", "pushed first\n", "pushed first")
    p20 = _part(repo, "20", "lib/b.py", "bee\n", passes)
    m20 = _merge(repo, "20", "merge part 20")
    p21 = _part(repo, "21", "lib/c.py", "cee\n", passes)
    _run(repo, "merge", "-q", "--ff-only", "21")
    p22 = _part(repo, "22", "lib/d.py", "dee\n", passes)
    _run(repo, "merge", "-q", "--ff-only", "22")
    parts = [
        Part("o/r#20", p20, m20),
        Part("o/r#21", p21, p21),
        Part("o/r#22", p22, p22),
        Part("o/r#99", "f" * 40, "e" * 40),
    ]

    text = _note(repo, p22, parts, passes)
    covered, full = text.split("Review in full:")
    for ref, sha in (("20", m20), ("21", p21), ("22", p22)):
        assert f"`{sha[:12]}` merges o/r#{ref}" in covered
    assert f"`{pushed[:12]}` (pushed onto the epic branch)" in full and "+pushed first" in full
    assert "+bee" not in text and "+cee" not in text and "+dee" not in text


def test_no_note_when_anything_is_unreadable(repo, monkeypatch):
    head = _commit(repo, "lib/x.py", "x\n", "x")

    async def build(facts, git=agent_review.git):
        return await epic_release.build_note(
            pull="o/r#1", root=repo, git=git, facts=facts, parts=[], history=lambda _r: [],
            digest=review_diff_digest,
        )  # fmt: skip

    release = {"head": head, "head_branch": "epic/1", "base": "master", "default": "master"}
    # Not a release: a fork (``cross`` unread counts as one), or another base.
    assert asyncio.run(build(release)) is None
    assert asyncio.run(build({**release, "cross": False, "base": "dev"})) is None

    async def failing(*args, cwd):
        return (1, "no network") if args[0] == "fetch" else await agent_review.git(*args, cwd=cwd)

    assert asyncio.run(build({**release, "cross": False}, failing)) is None
