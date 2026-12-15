"""The prepared-package reviewer (#5553): what goes in, what is read back, how Codex runs."""

from __future__ import annotations

import http.client
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentdeck import review_package as rp

BODY = "def compute_total(x):\n    a = 1\n    b = 2\n    c = 3\n    d = 4\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    _commit(
        tmp_path,
        {
            "AGENTS.md": "Root guide: keep it short.\n",
            "a.py": BODY + "    return x\n",
            "b.py": "from a import compute_total\n\nprint(compute_total(2))\n",
            "other.py": "VALUE = 1\n",
        },
        "base",
    )
    return tmp_path


ISSUE = {
    "title": "Totals are wrong",
    "body": "Make totals double.",
    "comments": [
        {
            "url": "https://example.invalid/i/1#issuecomment-10",
            "author": {"login": "agent"},
            "createdAt": "2026-11-30T10:00:00Z",
            "updatedAt": "2026-11-30T10:00:00Z",
            "body": "Acceptance v1: A1 totals double.",
        },
        {
            "url": "https://example.invalid/i/1#issuecomment-11",
            "author": {"login": "agent"},
            "createdAt": "2026-12-01T09:00:00Z",
            "updatedAt": "2026-12-01T09:00:00Z",
            "body": "Use-case walkthrough: 1 step, no gaps, for #7 at `HEAD`, against"
            " [Acceptance v1](https://example.invalid/i/1#issuecomment-10).",
        },
        {
            "url": "https://example.invalid/c/1",
            "author": {"login": "owner"},
            "createdAt": "2026-12-01T10:00:00Z",
            "body": "**Design:** double it in compute_total.",
        },
        {
            "url": "https://example.invalid/c/2",
            "author": {"login": "someone"},
            "createdAt": "2026-12-03T10:00:00Z",
            "body": "A later chat comment.",
        },
    ],
}


PULL = "o/r#7"


def _for(head: str, issue: dict | None = None) -> dict:
    """``issue`` (ISSUE) with its walkthrough naming ``head``."""
    issue = issue or ISSUE
    return dict(
        issue,
        comments=[
            dict(c, body=c["body"].replace("`HEAD`", f"`{head}`")) for c in issue["comments"]
        ],
    )


def _branch(repo: Path) -> tuple[str, str]:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "work")
    head = _commit(
        repo,
        {
            "a.py": BODY + "    return x * 2\n",
            "docs/diagrams/flow.md": "flowchart-only-text\n",
        },
        "double",
    )
    return base, head


def test_full_package_holds_change_files_uses_and_issue(repo: Path) -> None:
    """A1, A2: the diff, the changed file whole, its users, the issue; no diagrams."""
    base, head = _branch(repo)
    package = rp.build(repo, base=base, head=head, issue=_for(head), pull=PULL)
    assert package.route == rp.PACKAGE and not package.missing and not package.incremental
    text = package.text
    assert text.startswith("You are AgentDeck's code reviewer.")
    assert "Root guide: keep it short." in text
    assert "+    return x * 2" in text
    assert f"=== File a.py at {head[:12]} ===" in text
    assert "--- uses of compute_total ---" in text and "b.py:3:print(compute_total(2))" in text
    assert "Make totals double." in text and "**Design:** double it" in text
    assert "flowchart-only-text" not in text and "flow.md" not in text
    # The stable part comes first, so repeated reviews of one repository share a cache prefix.
    assert text.index("Root guide") < text.index("The change: git diff")


@pytest.mark.parametrize("zone", [UTC, None])
def test_issue_comments_after_the_head_are_left_out(repo: Path, capsys, zone) -> None:
    """The benchmark reviews an old head against the issue as it was then; a time with no
    zone reads as UTC."""
    base, head = _branch(repo)
    before = datetime(2026, 12, 2, tzinfo=UTC)
    text = rp.build(repo, base=base, head=head, issue=ISSUE, before=before).text
    assert "**Design:**" in text and "A later chat comment." not in text
    when = datetime(2026, 12, 2, tzinfo=zone).isoformat()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rp.gh_cli, "run_blocking", _gh(ISSUE))
        args = ["--repo", str(repo), "--base", base, "--head", head, "--build-only"]
        assert rp.main([*args, "--issue", "o/r#1", "--issue-before", when]) == 0
    out = capsys.readouterr().out
    assert "**Design:**" in out and "A later chat comment." not in out


@pytest.mark.parametrize(
    ("failure", "reason", "tries"),
    [
        (OSError("no gh"), "gh api could not run: no gh (tried 2 times)", 2),
        ((1, b"", b"HTTP 502: Bad Gateway\n"), "gh api exited 1: HTTP 502: Bad Gateway", 2),
        # A hung read already waited its limit, and a refusal stays refused: one try each.
        (subprocess.TimeoutExpired("gh", 60), "timed out", 1),
        (rp.gh_cli.GitHubRefusal("no authority"), "no authority", 1),
    ],
)
def test_an_unread_issue_is_missing_evidence(repo: Path, capsys, failure, reason, tries) -> None:
    base, head = _branch(repo)
    calls = []

    def run(argv, **kw):
        calls.append(argv[2])
        if isinstance(failure, BaseException):
            raise failure
        return failure

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rp.gh_cli, "run_blocking", run)
        patch.setattr(rp, "READ_RETRY_PAUSE_S", 0)
        args = ["--repo", str(repo), "--base", base, "--head", head, "--issue", "o/r#1"]
        assert rp.main([*args, "--build-only"]) == 0
    said = capsys.readouterr()
    assert (
        "Unavailable, required ===\nthe Work's issue and its comments: the deck could not"
        in said.out
    )
    # #5563 A3, A6: the reason is in the missing line and on stderr.
    assert reason in said.out.split("Unavailable, required ===")[1].split("\n")[1]
    assert "could not read o/r#1: " in said.err and reason in said.err
    # #5553 watch: only the issue read was made, tried twice for a fast failure.
    assert calls == ["repos/o/r/issues/1"] * tries


def test_one_failed_read_is_tried_again(monkeypatch) -> None:
    """A single fast failure, a throw or a non-zero exit, does not cost the review its
    issue (#5553 watch)."""
    good = _gh(ISSUE)
    monkeypatch.setattr(rp, "READ_RETRY_PAUSE_S", 0)
    for first in (OSError("reset"), (1, b"", b"HTTP 502")):
        calls = []

        def run(argv, failure=first, calls=calls, **kw):
            calls.append(argv[2])
            if len(calls) == 1:
                if isinstance(failure, BaseException):
                    raise failure
                return failure
            return good(argv, **kw)

        monkeypatch.setattr(rp.gh_cli, "run_blocking", run)
        facts, why = rp.read_issue("o/r#1")
        assert why == "" and facts["title"] == ISSUE["title"]
        assert len(facts["comments"]) == len(ISSUE["comments"])
        assert calls[:2] == ["repos/o/r/issues/1"] * 2 and len(calls) == 3


class _Clock:
    """``time`` for ``read_issue``: each gh call and pause moves the clock by what it took."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.parametrize(
    ("first", "second", "reason"),
    [
        # #5582 review 1: a fast 502, then a retry that hangs: the retry gets only what is
        # left of the request's one limit, and the hang reports both tries.
        ((1, b"", b"HTTP 502"), "hang", "gh api timed out after 60 s (tried 2 times)"),
        # #5582 review 2: every ending of a retry names both tries.
        ((1, b"", b"HTTP 502"), "refusal", "no authority (tried 2 times)"),
        ((1, b"", b"HTTP 502"), "mint", "github: no token (RuntimeError: x) (tried 2 times)"),
        ((1, b"", b"HTTP 502"), (4, b"", b"login"), "gh api exited 4: login (tried 2 times)"),
        ((1, b"", b"HTTP 502"), (0, b"[]", b""), "not the issue (tried 2 times)"),
    ],
)
def test_a_retry_shares_the_requests_limit_and_counts_its_tries(
    monkeypatch, first, second, reason
) -> None:
    clock, timeouts = _Clock(), []

    def run(argv, *, timeout, **kw):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            clock.now += 1
            return first
        if second == "hang":
            clock.now += timeout
            raise subprocess.TimeoutExpired("gh", timeout)
        if second == "refusal":
            raise rp.gh_cli.GitHubRefusal("no authority")
        if second == "mint":
            raise RuntimeError("x")
        return second

    monkeypatch.setattr(rp, "time", clock)
    monkeypatch.setattr(rp.gh_cli, "run_blocking", run)
    facts, why = rp.read_issue("o/r#1")
    assert facts is None and why.endswith(reason)
    # The comments read, when reached, starts its own limit.
    assert timeouts[:2] == [rp.GIT_TIMEOUT_S, rp.GIT_TIMEOUT_S - 1 - rp.READ_RETRY_PAUSE_S]
    assert clock.now - 1000.0 <= rp.GIT_TIMEOUT_S * (len(timeouts) - 1)


def test_a_slow_failure_leaves_no_time_to_try_again(monkeypatch) -> None:
    """#5582 review 1, variant: an error exit near the end of the limit is not tried again,
    so the request still ends within its one limit."""
    clock, calls = _Clock(), []

    def run(argv, *, timeout, **kw):
        calls.append(timeout)
        clock.now += 58
        return 1, b"", b"HTTP 502"

    monkeypatch.setattr(rp, "time", clock)
    monkeypatch.setattr(rp.gh_cli, "run_blocking", run)
    facts, why = rp.read_issue("o/r#1")
    assert facts is None and why == "gh api exited 1: HTTP 502; no time left to try again"
    assert calls == [rp.GIT_TIMEOUT_S] and clock.now - 1000.0 == 58


def test_a_repository_named_like_comments_reads_its_issue(monkeypatch) -> None:
    """Only the comments read pages; the issue read of `o/issue-comments` stays one object."""
    monkeypatch.setattr(rp.gh_cli, "run_blocking", _gh(ISSUE, "o/issue-comments"))
    assert rp.read_issue("o/issue-comments#1")[0] is not None


def test_odd_file_names_are_read_whole(repo: Path) -> None:
    """Names with spaces or non-ASCII letters, and a short function name's uses."""
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "odd")
    head = _commit(
        repo,
        {"my file.py": "def run():\n    return 1\n", "é.py": "from x import run\nrun()\n"},
        "odd names",
    )
    text = rp.build(repo, base=base, head=head, issue=ISSUE).text
    assert f"=== File my file.py at {head[:12]} ===\ndef run():" in text
    assert f"=== File é.py at {head[:12]} ===\nfrom x import run" in text
    # A use inside a changed file is not repeated; a short name still counts.
    assert "--- uses of run ---" not in text
    assert rp._defined("+def run():\n@@ -1 +1 @@ def git(*args):") == ["run", "git"]


def test_budget_cuts_optional_parts_then_cuts_and_names_the_rest(repo: Path) -> None:
    """A3 (#5553 design 7708820886 item 2): optional parts go first and are named; required
    ones over budget are cut with a mark and named, never sent to a chat."""
    base, head = _branch(repo)
    full = rp.build(repo, base=base, head=head, issue=ISSUE)
    assert (full.cut, full.condense) == ([], [])
    required = full.text.index("\n\n=== File a.py")
    tight = rp.build(repo, base=base, head=head, issue=ISSUE, budget=required + 10)
    assert tight.route == rp.PACKAGE and tight.cut == []
    assert "=== File a.py" not in tight.text.split("Unavailable, left out")[0]
    assert any(item.startswith("File a.py") for item in tight.unavailable)
    assert "Unavailable, left out" in tight.text
    over = rp.build(repo, base=base, head=head, issue=ISSUE, budget=2_000)
    assert (over.route, over.cut) == (rp.PACKAGE, ["a.py"])
    assert "diff --git a/a.py b/a.py" in over.text and "[cut: " in over.text
    assert "=== Cut to fit, so not reviewed whole ===\na.py" in over.text
    # Required issue text over its cap is cut and named for the author to condense.
    small = rp.build(repo, base=base, head=head, issue=ISSUE, budget=200)
    assert small.route == rp.PACKAGE and small.condense
    # A plain, earlier `Acceptance v<n>` the chosen record does not link is still kept or
    # cut, never dropped: a later snapshot may keep its cases by reference (#5556 review).
    older = {
        "url": "https://example.invalid/i/1#issuecomment-9",
        "createdAt": "2026-11-29T10:00:00Z",
        "body": "Acceptance v0: A1 totals double, A2 negatives stay negative.",
    }
    facts = {**ISSUE, "comments": [older, *ISSUE["comments"]]}
    for body, kept in ((older["body"], False), ("A note on totals.", True)):
        facts["comments"][0] = {**older, "body": body}
        text, dropped, condense = rp._issue_block(facts, None, 40, set())
        assert (older["url"] in condense) is not kept and (older["url"] in dropped) is kept
        assert len(text) < 400

    # The deck's recovery path works: a short comment with a `Replaces` line retires the long
    # design comments, so the same Work fits. The acceptance chain stays link by link
    # (walkthrough -> v2 -> v1 -> v0), and the replacing comment, plain text, is kept itself
    # (#5553 reviews 7709489434, 7709644363).
    def note(n: int, body: str, hour: int = 10) -> dict:
        return {
            "url": f"https://example.invalid/i/1#issuecomment-{n}",
            "createdAt": f"2026-11-29T{hour}:00:00Z",
            "body": body,
        }

    long = [note(n, f"**Design:** part {n} " + "x" * 300) for n in (21, 22, 23)]
    chain = [
        note(7, "Acceptance v0: A1 totals double."),
        note(8, "Acceptance v1: A1 as in issuecomment-7, A2 negatives."),
        note(9, "Acceptance v2: A1-A2 as in issuecomment-8, A3 " + "y" * 300),
    ]
    walk = note(30, "Use-case walkthrough, Acceptance v2 issuecomment-9", 11)
    facts = {**ISSUE, "body": "short", "comments": [*long, *chain, walk]}
    required = {walk["url"]}
    assert rp._issue_block(facts, None, 1400, required)[2]
    replace = note(
        31,
        "In brief: parts 21-23 decide X.\n"
        "Replaces issuecomment-21, issuecomment-22, https://example.invalid/i/1#issuecomment-23"
        "\nReplaces issuecomment-9, issuecomment-7",
        12,
    )
    facts["comments"].append(replace)
    text, dropped, condense = rp._issue_block(facts, None, 1400, required)
    assert condense == [] and [d.rpartition("-")[2] for d in dropped] == ["21", "22", "23"]
    # v2 is linked by the walkthrough, v0 only through v1: a `Replaces` drops neither.
    assert all(c["body"] in text for c in (*chain, walk, replace))
    # The replacing comment is kept even when room is short: cut and named, never dropped.
    tight = rp._issue_block(facts, None, 300, required)
    assert replace["url"] not in tight[1] and replace["url"] in tight[2]
    assert not {c["url"] for c in chain} & set(tight[1])
    # A replacing comment that is itself replaced retires nothing: the designs are kept again.
    facts["comments"].append(note(32, "Replaces issuecomment-31", 13))
    assert len(rp._issue_block(facts, None, 1400, required)[2]) >= 3
    # Without the line nothing changes: each design comment is still kept and so cut.
    facts["comments"][-2:] = [{**replace, "body": "In brief: parts 21-23 decide X."}]
    assert len(rp._issue_block(facts, None, 1400, required)[2]) >= 3


def test_a_large_diff_shares_its_room_and_keeps_every_file_header(repo: Path) -> None:
    """Item 2: equal shares, a small file whole, a large one cut with its header kept; a
    deletion and a rename stay as headers; a whole file that does not fit goes in as hunks."""
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "big")
    _git(repo, "rm", "-q", "other.py")
    _git(repo, "mv", "b.py", "c.py")
    big = "".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(2000))
    head = _commit(repo, {"big.py": big, "a.py": BODY + "    return x * 3\n"}, "big")
    diff = _git(repo, "diff", "--no-color", f"{base}...{head}")
    fitted, cut = rp._fit_diff(diff + "\n", 3_000)
    assert cut == ["big.py"]
    assert "+    return x * 3" in fitted and "deleted file mode" in fitted
    assert "rename to c.py" in fitted or "diff --git a/b.py b/c.py" in fitted
    assert fitted.count("[cut: ") == 1 and len(fitted) < 3_500
    package = rp.build(repo, base=base, head=head, issue=None, owned=False, budget=20_000)
    assert package.cut == ["big.py"] and "[cut: " in package.text
    # The deck's own findings ask for a smaller change, and nothing passes on the cut.
    (finding,) = rp.deck_findings({"cut": package.cut, "evidence": rp.NOT_APPLICABLE})
    assert finding.startswith("Too large to review whole: big.py") and "Split" in finding


def test_an_empty_filtered_diff_still_builds_a_package(repo: Path) -> None:
    """Item 2: a change only to left-out files names them by `--stat`; no change at all
    still builds, so no review ends without a verdict for it."""
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "docs")
    head = _commit(repo, {"docs/diagrams/flow.md": "only a diagram\n"}, "diagram")
    package = rp.build(repo, base=base, head=head, issue=None, owned=False)
    assert package.route == rp.PACKAGE and "docs/diagrams/flow.md | " in package.text
    same = rp.build(repo, base=base, head=base, issue=None, owned=False)
    assert same.route == rp.PACKAGE and "Nothing changed" in same.text


def test_re_review_shows_only_the_agents_change_since_the_reviewed_head(repo: Path) -> None:
    """A4: the earlier findings and the fix; what the base merge brought is not in it."""
    base, first = _branch(repo)
    _git(repo, "checkout", "-q", "master")
    new_base = _commit(repo, {"other.py": "VALUE = 2  # from master\n"}, "master moves")
    _git(repo, "checkout", "-q", "work")
    _git(repo, "merge", "-q", "--no-edit", "master")
    head = _commit(repo, {"a.py": BODY + "    return int(x) * 2\n"}, "fix")
    previous = rp.Previous(first, "1. a.py:2 `return x * 2` breaks on strings. bug")
    package = rp.build(repo, base=new_base, head=head, issue=ISSUE, previous=previous)
    assert package.route == rp.PACKAGE and package.incremental
    assert "breaks on strings" in package.text
    assert "+    return int(x) * 2" in package.text
    assert "from master" not in package.text
    assert "The change: git diff" not in package.text


def test_re_review_falls_back_to_the_whole_change(repo: Path) -> None:
    """A5: a conflicting merge or an empty comparison builds the full package."""
    base, first = _branch(repo)
    # Nothing changed since the reviewed head: never an empty review.
    same = rp.build(repo, base=base, head=first, issue=ISSUE, previous=rp.Previous(first, "1. x"))
    assert same.route == rp.PACKAGE and not same.incremental
    assert "The change: git diff" in same.text
    _git(repo, "checkout", "-q", "master")
    clash = _commit(repo, {"a.py": BODY + "    return x + 1\n"}, "clash")
    _git(repo, "checkout", "-q", "work")
    head = _commit(repo, {"b.py": "print(1)\n"}, "more")
    conflict = rp.build(
        repo, base=clash, head=head, issue=ISSUE, previous=rp.Previous(first, "1. x")
    )
    assert conflict.route == rp.PACKAGE and not conflict.incremental


def test_missing_required_evidence_is_reported_separately(repo: Path) -> None:
    """A6: required material that could not be read is named, and kept apart from a pass."""
    base, head = _branch(repo)
    package = rp.build(repo, base=base, head=head, issue=None, unavailable=("acceptance snapshot",))
    assert package.route == rp.PACKAGE
    assert package.missing == ["acceptance snapshot", "the Work's issue and its comments"]
    assert "=== Unavailable, required ===\nacceptance snapshot" in package.text
    # No Work: no issue is expected, and none is missing.
    alone = rp.build(repo, base=base, head=head, issue=None, owned=False)
    assert alone.missing == [] and "`Not applicable.`" in alone.text


@pytest.mark.parametrize("failing", ["--no-color", "--name-only"])
def test_a_failed_comparison_read_builds_the_whole_change(repo: Path, monkeypatch, failing) -> None:
    """A5: a git read that fails after the in-memory merge still gives the full package."""
    base, first = _branch(repo)
    head = _commit(repo, {"a.py": BODY + "    return int(x) * 2\n"}, "fix")
    real = rp.git

    def git(where, *args, **kw):
        if args[0] == "diff" and failing in args and first not in " ".join(args):
            if not any("..." in a for a in args):
                raise rp.GitError("read failed")
        return real(where, *args, **kw)

    monkeypatch.setattr(rp, "git", git)
    package = rp.build(repo, base=base, head=head, issue=ISSUE, previous=rp.Previous(first, "1. x"))
    assert package.route == rp.PACKAGE and not package.incremental
    assert "The change: git diff" in package.text


def test_wide_context_follows_the_reviewed_comparison(repo: Path, monkeypatch) -> None:
    """A4: a changed file too large to include whole gets its wider diff from the same
    comparison as the change, so a re-review does not bring the earlier round back."""
    monkeypatch.setattr(rp, "WHOLE_FILE", 10)
    base, first = _branch(repo)
    head = _commit(repo, {"a.py": BODY + "    return int(x) * 2\n"}, "fix")
    wide = "=== File a.py, too large to include whole, with wider context ===\n"
    again = rp.build(repo, base=base, head=head, issue=ISSUE, previous=rp.Previous(first, "1. x"))
    assert again.incremental and wide in again.text
    context = again.text.split(wide)[1]
    assert "-    return x * 2" in context and "-    return x\n" not in context
    # A first review's wider context is the whole pull request's, as before.
    whole = rp.build(repo, base=base, head=head, issue=ISSUE).text.split(wide)[1]
    assert "-    return x\n" in whole


def _gh(issue: dict, repository: str = "o/r"):
    """``gh_cli.run_blocking`` answering the two ``gh api`` reads with ``issue``. Each read
    names the issue's repository, so it speaks as that owner's authority: a service has no
    ``gh`` login of its own, and a bare read failed every live review (#5553)."""

    def run(argv, *, timeout, repo=None, owner=None):
        assert repo == repository and timeout > 0
        comments = argv[2].endswith("/comments?per_page=100")
        assert argv[1] == "api" and ("--slurp" in argv) is comments
        out = [issue["comments"]] if comments else {k: issue[k] for k in ("title", "body")}
        return 0, json.dumps(out).encode(), b""

    return run


def _note(n: int, body: str, made: str = "2026-12-01T09:00:00Z", edited: str | None = "") -> dict:
    """A REST-shaped comment ``issuecomment-n``; ``edited`` None: the copy has no edit time."""
    item = {
        "html_url": f"https://example.invalid/i/1#issuecomment-{n}",
        "user": {"login": "agent"},
        "created_at": made,
        "body": body,
    }
    if edited is not None:
        item["updated_at"] = edited or made
    return item


SNAP = "**Acceptance v1** A1 totals double."
LINK = "[Acceptance v1](https://example.invalid/i/1#issuecomment-10)"


def _case(name: str, head: str, first: str, later: str) -> tuple[list[dict], dict]:
    """The comments and ``build`` arguments of one evidence case; ``first`` is an earlier
    head of the same pull request, ``later`` a commit after ``head``."""
    snap = _note(10, SNAP, "2026-11-30T10:00:00Z")
    walk = f"Use-case walkthrough: #7 at `{head}`, against {LINK}"
    cases = {
        "complete": [snap, _note(11, walk)],
        "short id": [snap, _note(11, walk.replace(head, head[:9]))],
        # A commit link stands for its id; a hex-only word before the id is not one.
        "commit link": [
            snap,
            _note(11, walk.replace(f"`{head}`", f"https://github.com/o/r/commit/{head}")),
        ],
        "words first": [snap, _note(11, walk.replace("#7 at", "#7, its defaced docs, at"))],
        # Earlier rounds: (c) none, (d) no link, (e) a link the copy lacks.
        "none": [snap],
        "no link": [snap, _note(11, f"Use-case walkthrough: #7 at `{head}`, not applicable")],
        "not in copy": [snap, _note(11, walk.replace("comment-10", "comment-99"))],
        # (f) only an earlier head's walkthrough; (g) another pull request's.
        "earlier head": [snap, _note(11, walk.replace(head, first))],
        "other pull": [snap, _note(11, walk.replace("#7", "#8"))],
        "both pulls": [snap, _note(11, walk + " (follows #8)")],
        # (h) a link to a comment that is not a numbered snapshot.
        "not a snapshot": [_note(10, "A review comment."), _note(11, walk)],
        # (m) a newer head's walkthrough naming this head in its history.
        "history": [
            snap,
            _note(11, f"Use-case walkthrough: #7 at `{later}`, fixing `{head}`, {LINK}"),
        ],
        "history, later unknown": [
            snap,
            _note(11, f"Use-case walkthrough: #7 at `{'e1' * 20}`, fixing `{head}`, {LINK}"),
        ],
        # (i, n) the walkthroughs for this pair disagree, even on two `Acceptance v1`s; and
        # the newest one links only a review comment while an older one links the snapshot.
        "disagree": [
            snap,
            _note(12, "**Acceptance v1** another copy.", "2026-11-30T11:00:00Z"),
            _note(11, walk),
            _note(13, walk.replace("comment-10", "comment-12"), "2026-12-01T10:00:00Z"),
        ],
        "newest links a review": [
            snap,
            _note(12, "Review of #7: one finding.", "2026-11-30T11:00:00Z"),
            _note(11, walk),
            _note(13, walk.replace("comment-10", "comment-12"), "2026-12-01T10:00:00Z"),
        ],
        # (j) the snapshot edited after the walkthrough; its edit time unknown.
        "snapshot edited": [
            _note(10, SNAP, "2026-11-30T10:00:00Z", "2026-12-01T12:00:00Z"),
            _note(11, walk),
        ],
        "edit unknown": [_note(10, SNAP, "2026-11-30T10:00:00Z", None), _note(11, walk)],
    }
    benchmark = {
        # (b) the snapshot is later than the cutoff; (o) the walkthrough was edited after it.
        "late snapshot": [_note(10, SNAP, "2026-12-05T00:00:00Z"), _note(11, walk)],
        "walkthrough edited late": [snap, _note(11, walk, edited="2026-12-04T00:00:00Z")],
        # (p) a walkthrough with no readable creation time.
        "no creation time": [snap, _note(11, walk, made="soon")],
    }
    if name in benchmark:
        return benchmark[name], {"before": datetime(2026, 12, 2, tzinfo=UTC)}
    return cases[name], {}


@pytest.mark.parametrize(
    ("name", "gap"),
    [
        ("complete", ""),
        ("short id", ""),
        ("commit link", ""),
        ("words first", ""),
        ("none", "no comment on the issue holds one"),
        ("no link", "links none"),
        ("not in copy", "issuecomment-99, linked"),
        ("earlier head", "none is for o/r#7"),
        ("other pull", "none is for o/r#7"),
        ("both pulls", "none is for o/r#7"),
        ("not a snapshot", "no numbered `Acceptance v<n>` comment"),
        ("history", "none is for o/r#7"),
        ("history, later unknown", "none is for o/r#7"),
        ("disagree", "link different snapshots"),
        ("newest links a review", "no numbered `Acceptance v<n>` comment"),
        ("snapshot edited", "edited after the walkthrough"),
        ("edit unknown", "when it was last edited is unknown"),
        ("late snapshot", "issuecomment-10, linked"),
        ("walkthrough edited late", "its only copy is a later edit"),
        ("no creation time", "creation time is unreadable"),
    ],
)
def test_one_rule_resolves_the_walkthrough_and_its_snapshot(
    repo: Path, name: str, gap: str
) -> None:
    """Design 7706714733 and its notes: only the newest walkthrough naming this pull
    request and its head (its first commit id), linking exactly one numbered snapshot that
    every walkthrough for the pair agrees on, unedited since, makes the evidence complete.
    The prompt and the report read the same answer."""
    base, first = _branch(repo)
    head = _commit(repo, {"a.py": BODY + "    return x * 3\n"}, "triple")
    later = _commit(repo, {"a.py": BODY + "    return x * 4\n"}, "quadruple")
    _git(repo, "reset", "-q", "--hard", head)
    comments, extra = _case(name, head, first, later)
    issue = {"title": "Totals", "body": "Double them.", "comments": comments}
    package = rp.build(
        repo, base=base, head=head, issue=issue, pull=PULL, others=("o/r#8",), **extra
    )
    assert package.route == rp.PACKAGE
    if not gap:
        assert (package.evidence, package.missing) == (rp.COMPLETE, [])
        assert SNAP in package.text and "Unavailable, required" not in package.text
        # The record the review is told to check is the walkthrough this rule picked.
        newest = 13 if name == "disagree" else 11
        assert package.record == {
            "walkthrough": f"https://example.invalid/i/1#issuecomment-{newest}",
            "snapshot": "https://example.invalid/i/1#issuecomment-10",
            "version": "Acceptance v1",
        }
        assert "=== The record this review checks ===\n" + rp.checked(package.record) in (
            package.text
        )
        return
    assert package.evidence == rp.MISSING and gap in package.missing[0], package.missing
    assert package.record == {} and "=== The record this review checks" not in package.text
    # One cause each, except a walkthrough with no time, which is then no walkthrough too.
    assert len(package.missing) == (2 if name == "no creation time" else 1)
    assert "=== Unavailable, required ===\n" + "\n".join(package.missing) in package.text


def test_an_ambiguous_commit_id_is_missing_evidence(repo: Path, monkeypatch) -> None:
    """(l): a short id with two expansions is no proof of the head, even if one is it."""
    base, head = _branch(repo)
    issue = {"title": "T", "body": "", "comments": _case("short id", head, head, head)[0]}
    monkeypatch.setattr(rp, "_expand", lambda repo, short: [head, "f" * 40])
    package = rp.build(repo, base=base, head=head, issue=issue, pull=PULL)
    assert package.missing == ["the use-case walkthrough: none is for o/r#7 at " + head[:12]]


def test_evidence_is_kept_on_every_route(repo: Path) -> None:
    """(k, q, a): no pull request is missing; the resolver's answer stays on a failed
    package; a snapshot the budget cannot hold is cut and named, its evidence complete."""
    base, head = _branch(repo)
    unknown = rp.build(repo, base=base, head=head, issue=_for(head))
    assert unknown.missing == ["the reviewed pull request is not known"]
    lost = rp.build(repo, base=base, issue=None, pull=PULL, head="0" * 40)
    assert (lost.route, lost.evidence) == (rp.FAILED, rp.MISSING)
    assert lost.missing == ["the Work's issue and its comments"] and lost.text == ""
    unread = rp.build(repo, base=base, issue=None, pull=PULL, head=head, issue_error="why")
    assert unread.evidence == rp.MISSING and unread.record == {}
    assert unread.missing == [
        "the Work's issue and its comments: the deck could not read them (why)"
    ]
    full = rp.build(repo, base=base, head=head, issue=_for(head), pull=PULL)
    assert full.evidence == rp.COMPLETE and "Acceptance v1: A1 totals double." in full.text
    # The issue's cap is a quarter of the budget: over it, the text is cut and named.
    cut = rp.build(repo, base=base, head=head, issue=_for(head), pull=PULL, budget=800)
    assert (cut.route, cut.evidence) == (rp.PACKAGE, rp.COMPLETE) and cut.condense
    assert cut.record == full.record
    alone = rp.build(repo, base=base, head=head, issue=None, owned=False)
    assert (alone.evidence, alone.missing) == (rp.NOT_APPLICABLE, [])


def _answer(text: str, usage: dict | None = None) -> rp.Run:
    return rp.Run(rp.PACKAGE, answer=text, usage=usage or {"input_tokens": 1000})


def test_the_command_reports_missing_evidence_and_unreadable_answers(
    repo: Path, capsys, monkeypatch
) -> None:
    """A6, A10: a pass with an unreadable snapshot is `evidence: missing`; an answer that
    is not a verdict is a failed run that still reports its usage and cost."""
    base, head = _branch(repo)
    monkeypatch.setattr(rp.gh_cli, "run_blocking", _gh(_for(head)))
    args = ["--repo", str(repo), "--base", base, "--head", head, "--issue", "o/r#1"]
    # Complete with the pull request named; missing without it.
    monkeypatch.setattr(
        rp, "run", lambda *a, **k: _answer(GOOD.format(findings="No findings.", verdict="pass"))
    )
    assert rp.main([*args, "--pull", PULL, "--work-pulls", "o/r#8, o/r#9"]) == 0
    assert json.loads(capsys.readouterr().out)["evidence"] == "complete"
    # A short --head is the same commit: the rule compares it in full.
    short = [*args[:5], head[:9], *args[6:]]
    assert rp.main([*short, "--pull", PULL]) == 0
    assert json.loads(capsys.readouterr().out)["evidence"] == "complete"
    monkeypatch.setattr(
        rp, "run", lambda *a, **k: _answer(GOOD.format(findings="No findings.", verdict="pass"))
    )
    assert rp.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["route"], report["evidence"], report["verdict"]) == (
        "package",
        "missing",
        "pass",
    )
    for unreadable in (
        "I looked and it is fine.",
        GOOD.format(findings="1. looks off", verdict="minor"),
    ):
        monkeypatch.setattr(rp, "run", lambda *a, text=unreadable, **k: _answer(text))
        assert rp.main(args) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["route"] == "failed" and "not a verdict" in report["reason"]
        assert report["usage"] == {"input_tokens": 1000} and report["cost_usd_estimate"] > 0
        assert report["verdict"] == ""
    # Over the budget the package still runs, and the report names what was cut.
    monkeypatch.setattr(
        rp, "run", lambda *a, **k: _answer(GOOD.format(findings="No findings.", verdict="pass"))
    )
    assert rp.main([*args, "--budget", "100"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["route"] == "package" and report["cut"] == ["a.py"] and report["condense"]


def test_a_failed_git_read_is_a_failure(repo: Path) -> None:
    base, _head = _branch(repo)
    assert rp.build(repo, base=base, head="0" * 40, issue=ISSUE).route == rp.FAILED


GOOD = "## Acceptance checked\nCase A1 holds.\n\n## Findings\n{findings}\n\nVERDICT: {verdict}"


@pytest.mark.parametrize(
    ("findings", "verdict"),
    [
        ("No findings.", "pass"),
        ("1. a.py:2 `x` is wrong. bug", "changes-needed"),
        ("1) a.py:2 `x` wording. cosmetic", "minor"),
        ("1. **bug** `src/x.py:12–14`, `:20` quoted. bug\n2. Makefile:3 `all:` edge case", "minor"),
    ],
)
def test_reader_accepts(findings: str, verdict: str) -> None:
    """A7."""
    answer = rp.read_answer(GOOD.format(findings=findings, verdict=verdict))
    assert (answer.error, answer.verdict, answer.acceptance) == ("", verdict, "Case A1 holds.")
    assert answer.findings == ("" if verdict == "pass" else findings)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (GOOD.format(findings="1. a.py:2 bad", verdict="pass"), "does not match"),
        (GOOD.format(findings="No findings.", verdict="minor"), "does not match"),
        (GOOD.format(findings="No findings.", verdict="changes-needed"), "does not match"),
        (GOOD.format(findings="No findings.", verdict="ok"), "unknown verdict"),
        (GOOD.format(findings="No findings.", verdict="pass") + "\nVERDICT: pass", "single"),
        (GOOD.format(findings="No findings.", verdict="pass") + "\nThanks!", "single"),
        ("## Findings\nNo findings.\n\nVERDICT: pass", "Acceptance"),
        (GOOD.format(findings="Looks fine to me.", verdict="pass"), "neither"),
        (GOOD.format(findings="1. The totals look off. bug", verdict="minor"), "no file:line"),
        (GOOD.format(findings="1. a.py:2 x. bug\n2. Also y. bug", verdict="minor"), "finding 2"),
        (GOOD.format(findings="1. a.py:2 x. bug\n3. b.py:1 y. bug", verdict="minor"), "in order"),
        (GOOD.format(findings="1. at 10:30 it broke. bug", verdict="minor"), "no file:line"),
        ("## Acceptance checked\nok\n\nVERDICT: pass", "no Findings"),
    ],
)
def test_reader_refuses(text: str, error: str) -> None:
    """A8: each of these is no verdict."""
    answer = rp.read_answer(text)
    assert answer.verdict == "" and error in answer.error


def test_reader_needs_no_acceptance_without_a_work() -> None:
    assert rp.read_answer("## Findings\nNo findings.\n\nVERDICT: pass", owned=False).verdict == (
        "pass"
    )


def test_codex_runs_with_every_tool_off(tmp_path: Path, monkeypatch) -> None:
    """A9: the private home's settings."""
    monkeypatch.setattr(rp.shutil, "which", lambda name: "/usr/bin/true")
    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    home = tmp_path / "home"
    home.mkdir()
    argv, env = rp.command(home, auth)
    config = (home / "config.toml").read_text()
    for line in (
        "shell_tool = false",
        "unified_exec = false",
        "multi_agent_v2 = false",
        'web_search = "disabled"',
        "project_doc_max_bytes = 0",
        'model_reasoning_effort = "low"',
        "enabled = false",
        'default_permissions = "review"',
        '":minimal" = "read"',
        f'"{home / "empty"}" = "read"',
    ):
        assert line in config
    # Only the named profile; a plain read-only sandbox reads the whole home.
    assert "sandbox_mode" not in config and 'default_permissions="review"' in argv
    assert "\nmulti_agent = false" not in config
    assert (home / "auth.json").resolve() == auth.resolve()
    assert env["CODEX_HOME"] == str(home) and "--ephemeral" in argv and argv[-1] == "-"
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"
    assert argv[argv.index("-C") + 1] == str(home / "empty")
    with pytest.raises(rp.GitError):
        rp.command(tmp_path / "other", tmp_path / "none.json")


def _events(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events) + "\n"


DONE = {
    "type": "turn.completed",
    "usage": {"input_tokens": 30_000, "cached_input_tokens": 10_000, "output_tokens": 2_000},
}
SAID = {
    "type": "item.completed",
    "item": {"type": "agent_message", "phase": "final_answer", "text": "VERDICT: pass"},
}
NOTE = {"type": "item.completed", "item": {"type": "agent_message", "text": "Reading."}}


def test_outcome_reads_the_answer_and_usage() -> None:
    """A9, A10: one answer, its tokens and an API-equivalent cost."""
    run = rp.outcome(_events({"type": "turn.started"}, NOTE, SAID, DONE), 0)
    assert (run.status, run.answer) == (rp.PACKAGE, "VERDICT: pass")
    # Sol's price table from #5407; an unknown model at the dearest.
    assert rp.cost(run.usage) == pytest.approx((20_000 * 2 + 10_000 * 0.1 + 2_000 * 10) / 1e6)
    assert rp.cost(run.usage, "new-model") == pytest.approx(
        (20_000 * 8 + 10_000 * 0.4 + 2_000 * 40) / 1e6
    )


@pytest.mark.parametrize(
    ("raw", "code", "reason"),
    [
        (_events(SAID, DONE), 124, "timed out"),
        (_events(SAID, DONE), 1, "did not finish"),
        (_events(SAID), 0, "did not finish"),
        (_events(SAID, {"type": "turn.failed"}, DONE), 0, "error"),
        ("not json\n", 0, "not JSON"),
        (_events(NOTE, DONE), 0, "0 final answers"),
        (_events(SAID, SAID, DONE), 0, "2 final answers"),
        (
            _events({"type": "item.completed", "item": {"type": "command_execution"}}, SAID, DONE),
            0,
            "used a tool: command_execution",
        ),
    ],
)
def test_outcome_failures(raw: str, code: int, reason: str) -> None:
    """A9: a timeout, a failed turn, a bad exit or any tool use is a failed run."""
    run = rp.outcome(raw, code)
    assert run.status == rp.FAILED and reason in run.reason


def test_build_only_prints_the_package(repo: Path, capsys) -> None:
    """A10: the command builds without running Codex or reading GitHub."""
    base, head = _branch(repo)
    code = rp.main(["--repo", str(repo), "--base", base, "--head", head, "--build-only"])
    assert code == 0 and "+    return x * 2" in capsys.readouterr().out


def test_the_pool_runs_a_built_package_and_keeps_its_report_whole(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Part 2: the unit runs the file the reviewer built and writes the report it prints."""
    package, report = tmp_path / "t.txt", tmp_path / "t.json"
    package.write_text("the package")
    seen = []
    monkeypatch.setattr(
        rp,
        "run",
        lambda text, *a, **k: (
            seen.append(text) or _answer(GOOD.format(findings="No findings.", verdict="pass"))
        ),
    )
    args = ["--package-file", str(package), "--result-file", str(report), "--issue", "o/r#1"]
    assert rp.main(args) == 0
    assert seen == ["the package"]
    printed = json.loads(capsys.readouterr().out)
    assert json.loads(report.read_text()) == printed
    assert (printed["route"], printed["verdict"]) == ("package", "pass")
    assert not report.with_suffix(".tmp").exists()
    with pytest.raises(SystemExit):
        rp.main(["--head", "abc"])


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        (rp.gh_cli.GitHubRefusal("github: no authority for o"), "github: no authority for o"),
        # Helpers 1 and 3: a token mint failing past its handlers is an unread issue too.
        (http.client.IncompleteRead(b""), "github: no token (IncompleteRead"),
        (
            [(4, b"", b"To get started with GitHub CLI,\n please run")],
            "gh api exited 4: To get started with GitHub CLI, please run",
        ),
        (
            [(0, b"not json", b""), (0, b"[]", b"")],
            "gh api answered something that is not the issue",
        ),
        # Helper 3 finding 1: bytes that are not text fail as an answer, never an exception.
        ([(0, b"\xff\xfe", b""), (0, b"[]", b"")], "not the issue"),
        ([(0, b"[]", b""), (0, b"[]", b"")], "not the issue"),
        # Review of 78ee935: a bad byte inside a quoted body is refused, never mended into
        # evidence that still parses; on the issue and on its comments alike.
        ([(0, b'{"body": "Acceptance v1 \xff"}', b""), (0, b"[]", b"")], "not the issue"),
        ([(0, b"{}", b""), (0, b'[[{"body": "\xff"}]]', b"")], "not the issue's comments"),
        # Review of a96191e: a lone surrogate's bytes, or an answer json would read as
        # UTF-16, are refused too: gh speaks UTF-8 only.
        ([(0, b'{"body": "\xed\xa0\x80"}', b""), (0, b"[]", b"")], "not the issue"),
        ([(0, b"{}", b""), (0, b'[[{"body": "\xed\xa0\x80"}]]', b"")], "not the issue's comments"),
        ([(0, b"\xff\xfe{\x00}\x00", b""), (0, b"[]", b"")], "not the issue"),
        # Helper 2 finding 2: a bad comments answer is named as the comments.
        ([(0, b"{}", b""), (0, b"\xff", b"")], "not the issue's comments"),
    ],
)
def test_a_failed_issue_read_says_why(monkeypatch, caplog, answers, reason) -> None:
    """#5563 A2, A3: a refusal, a failed mint, an exit or a wrong answer is unread, never
    facts, with its own reason, logged once."""

    def run(argv, **kw):
        if isinstance(answers, BaseException):
            raise answers
        return answers.pop(0)

    monkeypatch.setattr(rp.gh_cli, "run_blocking", run)
    facts, why = rp.read_issue("o/r#7")
    assert facts is None and reason in why
    (line,) = [r.getMessage() for r in caplog.records if "could not read o/r#7" in r.getMessage()]
    assert reason in line


def test_the_decks_failed_read_is_not_the_authors_evidence() -> None:
    """#5563 A4: a failed issue read asks for a review again; evidence the author can post
    keeps its own line, and both are shown together."""
    unread = rp.ISSUE_UNREAD + " (gh api exited 4: no login)"
    (alone,) = rp.deck_findings({"evidence": rp.MISSING, "missing": [unread]})
    assert alone.startswith("The deck could not read the Work's issue (gh api exited 4: no login).")
    assert "ask for a review again" in alone and "Post the missing" not in alone
    both = rp.deck_findings({"evidence": rp.MISSING, "missing": [unread, "the walkthrough"]})
    assert [line[:20] for line in both] == ["The deck could not r", "Post the missing evi"]
    assert both[1] == "Post the missing evidence (the walkthrough), then ask for a review again."
