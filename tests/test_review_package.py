"""The prepared-package reviewer (#5553): what goes in, what is read back, how Codex runs."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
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


def _mined(repo: Path, opening: str) -> str:
    """HEAD, its message numbered until its id opens with a match of ``opening``."""
    raw = _git(repo, "cat-file", "commit", "HEAD")
    for n in range(1_000_000):
        body = f"{raw} {n}\n".encode()
        sha = hashlib.sha1(b"commit %d\0" % len(body) + body).hexdigest()
        if re.match(opening, sha):
            break
    made = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=repo,
        input=body,
        capture_output=True,
        check=True,
    )
    assert made.stdout.decode().strip() == sha
    _git(repo, "reset", "-q", "--hard", sha)
    return sha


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
    _git(repo, "checkout", "-q", base)
    padded = _commit(repo, {"pad.py": "# same\n" * 200}, "pad")
    edited = _commit(repo, {"pad.py": "# same\n" * 199 + "# new\n"}, "edit")
    whole = rp.build(repo, base=padded, head=edited, issue=ISSUE).text.index("\n\n=== File pad")
    budget = whole + 2 * rp.LIST_MIN
    tight = rp.build(repo, base=padded, head=edited, issue=ISSUE, budget=budget)
    assert tight.route == rp.PACKAGE and tight.cut == [] and len(tight.text) <= budget
    assert "=== File pad.py" not in tight.text.split("Unavailable, left out")[0]
    assert any(item.startswith("File pad.py") for item in tight.unavailable)
    assert "Unavailable, left out" in tight.text
    over = rp.build(repo, base=base, head=head, issue=ISSUE, budget=required + rp.LIST_MIN)
    assert len(over.text) <= required + rp.LIST_MIN
    assert (over.route, over.cut) == (rp.PACKAGE, ["a.py"])
    assert "diff --git a/a.py b/a.py" in over.text and "[cut: " in over.text
    assert "=== Cut to fit, so not reviewed whole ===\na.py" in over.text
    # Required issue text over its cap is cut and named for the author to condense.
    wordy = {**ISSUE, "body": "x" * 9_000}
    small = rp.build(repo, base=base, head=head, issue=wordy, budget=required + 3_000)
    assert small.route == rp.PACKAGE and small.condense
    (advice,) = rp.deck_findings({"condense": small.condense})
    assert "new snapshot or walkthrough" in advice and "repeat any IDs" in advice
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

    # #5605: lists in the required records themselves can retire optional evidence.
    facts["comments"] = [*long, *chain, walk]
    long[2]["body"] = "Use-case walkthrough " + "x" * 300
    chain[-1]["body"] += "\nReplaces issuecomment-21 issuecomment-22"
    walk["body"] += "\nReplaces issuecomment-7 and issuecomment-23"
    _, dropped, condense = rp._issue_block(facts, None, 1400, required)
    assert not condense and set(dropped) == {c["url"] for c in long}
    chain[-1]["body"] += "\nSee issuecomment-21"
    chain[1]["body"] += (
        "\nReplaces [v1](https://example.invalid/i/1#issuecomment-22). No removals. Adds A8"
    )
    walk["body"] += "\nSee issuecomment-23"
    assert not rp._issue_block(facts, None, 300, required)[1]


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


def test_what_this_review_was_asked_is_never_cut(repo: Path) -> None:
    """#5601: the sections a caller asks for stand before the change, in a first review, a
    re-review and one whose diff is cut to fit, and take their room from the diff."""
    base, head = _branch(repo)
    asked = (
        ("The note", "check the lock"),
        ("The scope", "only step two " * 200),
        ("Reviewed design and correction", "Original A\nUse timeout T"),
    )
    edited = dict(ISSUE["comments"][0], body="**Design:**\nEdited B")
    amended = dict(ISSUE, comments=[edited, *ISSUE["comments"][1:]])
    plain = rp.build(repo, base=base, head=head, issue=ISSUE)
    fix = _commit(repo, {"app.py": "def run():\n    return 3\n"}, "fix")
    big = _commit(repo, {"big.py": "x = 1\n" * 5_000}, "big")
    for package in (
        rp.build(repo, base=base, head=head, issue=amended, asked=asked),
        rp.build(
            repo, base=base, head=fix, issue=amended, asked=asked,
            previous=rp.Previous(head, "1. a finding"),
        ),
        rp.build(repo, base=base, head=big, issue=amended, asked=asked, budget=20_000),
    ):  # fmt: skip
        assert "Original A\nUse timeout T" in package.text and "Edited B" in package.text
        assert package.route == rp.PACKAGE
        at = package.text.index("=== The note ===\ncheck the lock")
        assert "only step two " * 199 in package.text
        assert at < package.text.index("=== The ", at + 60)
    assert package.cut == ["big.py"] and len(package.text) < 21_000
    assert "The note" not in plain.text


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
    # A file that fits whole asks git for no wider diff (#5601: a review may hold 90 files).
    monkeypatch.setattr(rp, "WHOLE_FILE", 60_000)
    real, asked = rp.git, []
    monkeypatch.setattr(rp, "git", lambda *a, **kw: asked.append(a) or real(*a, **kw))
    assert "=== File a.py at " in rp.build(repo, base=base, head=head, issue=ISSUE).text
    assert asked and not [a for a in asked if "-U40" in a]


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
LOCAL = "https://github.com/Team/Tracker/issues/3#issuecomment-"
OTHER = "https://github.com/team/tracker/issues/4#issuecomment-"


def _github_note(n: int, body: str) -> dict:
    return {**_note(n, body), "html_url": LOCAL + str(n)}


@pytest.mark.parametrize("cli", [False, True])
def test_walkthrough_background(repo: Path, cli: bool) -> None:
    base, head = _branch(repo)
    walk = f"Use-case walkthrough: #7 at {head}, [snapshot]({LOCAL}10), {LOCAL}12"
    notes = [_github_note(10, SNAP), _github_note(12, "Support"), _github_note(11, walk)]
    if cli:
        for note in notes:
            note["url"] = note.pop("html_url")
            note["createdAt"] = note.pop("created_at")
            note["updatedAt"] = note.pop("updated_at")
            note["author"] = note.pop("user")
    issue = {"comments": notes}
    inline = rp.resolve(repo, issue, head=head, pull=PULL)
    assert inline.state == rp.COMPLETE
    assert inline.required == {LOCAL + n for n in ("10", "11", "12")}
    notes[-1]["body"] += f" [background]({OTHER}99)"
    assert rp.resolve(repo, issue, head=head, pull=PULL) == inline
    package = rp.build(repo, base=base, head=head, issue=issue, pull=PULL)
    assert package.evidence == rp.COMPLETE and OTHER + "99" in package.text

    table = f"\n|Context|Support|\n|---|---|\n|{OTHER}99|{LOCAL}12|"
    notes[-1]["body"] = walk + table
    assert rp.resolve(repo, issue, head=head, pull=PULL) == inline
    package = rp.build(repo, base=base, head=head, issue=issue, pull=PULL)
    assert package.evidence == rp.COMPLETE and table in package.text
    for target in (LOCAL + "99", OTHER + "99bad", "https://example.org/?url=" + OTHER + "99"):
        notes[-1]["body"] = walk + table.replace(LOCAL + "12", target)
        assert "issuecomment-99" in rp.resolve(repo, issue, head=head, pull=PULL).missing[0]

    query = OTHER.split("#")[0] + "?q=1"
    notes[-1]["body"] = walk + f"\n|{query}|{LOCAL}99|"
    assert "issuecomment-99" in rp.resolve(repo, issue, head=head, pull=PULL).missing[0]

    notes[-1]["body"] = f"Use-case walkthrough: #7 at {head}, {OTHER}10"
    assert "links none" in rp.resolve(repo, issue, head=head, pull=PULL).missing[0]
    for pair in (f"{OTHER}99 issuecomment-99", f"issuecomment-99 {OTHER}99"):
        notes[-1]["body"] = walk + " " + pair
        assert "issuecomment-99" in rp.resolve(repo, issue, head=head, pull=PULL).missing[0]


def test_local_comment_occurrences() -> None:
    local = LOCAL.lower().replace("3#", "3/?q=1#")
    other_repo = LOCAL.replace("Tracker", "Else")
    pr = LOCAL.replace("issues", "pull")
    body = f"<{other_repo}10> {pr}11. [local]({local}12) issuecomment-13 {OTHER}12"
    assert rp._local_ids(body, LOCAL + "1") == ["12", "13"]
    for source in ("", "unknown", LOCAL + "1"):
        assert rp._local_ids(f"https://example.org/?url={OTHER}9 {OTHER}8bad", source) == ["9", "8"]
    assert rp._local_ids(OTHER + "9", "") == ["9"]
    query = OTHER.split("#")[0] + "?q=1"
    assert rp._local_ids(f"|{query}|{LOCAL}9|{pr}11.|{OTHER}12|", LOCAL + "1") == ["9"]
    assert rp._local_ids(f"|{OTHER}9|", "") == ["9"]


def test_cross_issue_replacements(repo: Path) -> None:
    _, head = _branch(repo)
    walk = f"Use-case walkthrough: #7 at {head}, issuecomment-"
    snap = _github_note(10, SNAP + " See " + OTHER + "14")
    old = _github_note(12, "**Acceptance v0** " + "x" * 1500)
    previous = _github_note(14, walk + "12")
    latest = _github_note(11, walk + "10" + f"\nReplaces issuecomment-12, {OTHER}14")
    latest["created_at"] = latest["updated_at"] = "2026-12-01T10:00:00Z"
    issue = {"comments": [snap, old, previous, latest]}
    assert "different snapshots" in rp.resolve(repo, issue, head=head, pull=PULL).missing[0]
    latest["body"] = walk + "10" + f"\nReplaces {LOCAL}14, {OTHER}12"
    found = rp.resolve(repo, issue, head=head, pull=PULL)
    assert found.state == rp.COMPLETE
    assert LOCAL + "12" in rp._issue_block(issue, None, 900, found.required)[2]
    latest["body"] += ", issuecomment-12"
    snap["body"] += " " + OTHER + "12"
    assert LOCAL + "12" in rp._issue_block(issue, None, 900, found.required)[1]
    snap["body"] += f"\n|Background|\n|---|\n|{OTHER}12|"
    assert LOCAL + "12" in rp._issue_block(issue, None, 900, found.required)[1]


def _case(name: str, head: str, first: str, later: str) -> tuple[list[dict], dict]:
    """The comments and ``build`` arguments of one evidence case; ``first`` is an earlier
    head of the same pull request, ``later`` a commit after ``head``."""
    snap = _note(10, SNAP, "2026-11-30T10:00:00Z")
    walk = f"Use-case walkthrough: #7 at `{head}`, against {LINK}"
    pending = "Use-case walkthrough: 3 steps, gaps: results pending in c4a10b5b7031.\n\n"
    replacement = (
        walk + "\r\n> Replaces: [old](https://example.invalid/i/1#issuecomment-12),"
        " https://example.invalid/i/1#issuecomment-14 and issuecomment-99."
    )
    old = [_note(12, "**Acceptance v0**"), _note(14, walk.replace("comment-10", "comment-12"))]
    cases = {
        "replaced": [snap, *old, _note(11, replacement, "2026-12-01T10:00:00Z")],
        "linked again": [
            snap,
            *old,
            _note(11, replacement + "\nSee issuecomment-14", "2026-12-01T10:00:00Z"),
        ],
        "linked by snapshot": [
            {**snap, "body": SNAP + " See issuecomment-14"},
            *old,
            _note(11, replacement, "2026-12-01T10:00:00Z"),
        ],
        "linked through cycle": [
            snap,
            *old,
            _note(15, "See issuecomment-16"),
            _note(16, "See issuecomment-15 and issuecomment-14"),
            _note(11, replacement + "\nSee issuecomment-15", "2026-12-01T10:00:00Z"),
        ],
        "only retired": [snap, _note(11, walk.replace(LINK, "\nReplaces issuecomment-10"))],
        "next line": [snap, _note(11, walk.replace(LINK, "\nReplaces issuecomment-99\n" + LINK))],
        "complete": [snap, _note(11, walk)],
        "short id": [snap, _note(11, walk.replace(head, head[:9]))],
        # A short id may be all digits or all letters by chance (#5638).
        "digits id": [snap, _note(11, walk.replace(head, head[:9]))],
        "letters id": [snap, _note(11, walk.replace(head, head[:7]))],
        "earlier digits": [snap, _note(11, walk.replace(head, f"{first[:9]}, then {head}"))],
        # A commit link stands for its id.
        "commit link": [
            snap,
            _note(11, walk.replace(f"`{head}`", f"https://github.com/o/r/commit/{head}")),
        ],
        # A link's id counts even when this clone lacks the commit.
        "digits link": [
            snap,
            _note(11, walk.replace("at `", "at https://github.com/o/r/commit/1234567890, `")),
        ],
        "letters link": [
            snap,
            _note(11, walk.replace("at `", "at https://github.com/o/r/commit/abcdefabc, `")),
        ],
        # A number or a word of hex letters is no id, nor is a blob's id (9275147).
        "words first": [
            snap,
            _note(11, walk.replace("#7 at", "#7, its defaced docs, 7706714733, 9275147, at")),
        ],
        # Earlier rounds: (c) none, (d) no link, (e) a link the copy lacks.
        "none": [snap],
        "no link": [snap, _note(11, f"Use-case walkthrough: #7 at `{head}`, not applicable")],
        "not in copy": [snap, _note(11, walk.replace("comment-10", "comment-99"))],
        # (f) only an earlier head's walkthrough; (g) another pull request's.
        "earlier head": [snap, _note(11, walk.replace(head, first))],
        "other pull": [snap, _note(11, walk.replace("#7", "#8"))],
        "both pulls": [snap, _note(11, walk + " (follows #8)")],
        "other pull's link": [snap, _note(11, walk + " see https://github.com/o/r/pull/8")],
        "other first": [snap, _note(11, walk.replace("#7", f"r#8 at `{later}`, then o/r#7"))],
        "other url first": [
            snap,
            _note(11, walk.replace("#7", "https://github.com/O/r/pull/8, then #7")),
        ],
        # A bare number that fits a pull request of each repository is this one's.
        "same number": [snap, _note(11, walk + " (with x/y#7)")],
        "after a dash": [snap, _note(11, walk.replace("#7", "fix-#7"))],
        "no pull": [snap, _note(11, walk.replace("#7", "PR 7"))],
        "no commit": [snap, _note(11, walk.replace(f"`{head}`", "the head"))],
        # None counts: the newest naming the reviewed commit is named, not the newest.
        "several, none": [
            snap,
            _note(11, f"Use-case walkthrough: #7 at `{first}`, then `{head}`, {LINK}"),
            _note(12, walk.replace(head, first), "2026-12-01T10:00:00Z"),
        ],
        # (h) a link to a comment that is not a numbered snapshot.
        "not a snapshot": [_note(10, "A review comment."), _note(11, walk)],
        # (m) a newer head's walkthrough naming this head in its history.
        "history": [
            snap,
            _note(11, f"Use-case walkthrough: #7 at `{later}`, fixing `{head}`, {LINK}"),
        ],
        # A stacked pull request's commit is a later one too, wherever it is named.
        "stacked": [snap, _note(11, walk + f"\n| #8 at `{later}` | #7 at `{head}` |")],
        "moved after another": [snap, _note(11, walk + f"\nAfter #8 this moved to `{later}`")],
        "later commit url": [
            snap,
            _note(11, walk + f" https://github.com/o/r/pull/7/commits/{later}"),
        ],
        "later commit": [snap, _note(11, walk + f" then `{later}`")],
        "history, later unknown": [
            snap,
            _note(11, f"Use-case walkthrough: #7 at `{'e1' * 20}`, fixing `{head}`, {LINK}"),
        ],
        # #5690: "#7 at <commit>" says the commit, whatever ids come before it.
        "job first": [snap, _note(11, pending + f"o/r#7 at {head} against {LINK}")],
        "earlier review first": [
            snap,
            _note(11, f"Use-case walkthrough: fixes the review of {first}; PR {walk[22:]}"),
        ],
        "job, then links": [
            snap,
            _note(
                11,
                pending + "**[the pull request](https://github.com/o/r/pull/7)** at"
                f" [`{head[:9]}`](https://github.com/o/r/commit/{head}), {LINK}",
            ),
        ],
        "job, then labelled link": [
            snap,
            _note(
                11,
                pending + "<https://github.com/o/r/pull/7> at **[reviewed commit]"
                f"(https://github.com/o/r/commit/{head})**, {LINK}",
            ),
        ],
        "job, then bare links": [
            snap,
            _note(
                11,
                pending + "<https://github.com/o/r/pull/7> at"
                f" <https://github.com/o/r/pull/7/commits/{head}>, {LINK}",
            ),
        ],
        "job, label and link differ": [
            snap,
            _note(
                11,
                pending + f"#7 at [`{head[:9]}`](https://github.com/o/r/commit/{first}), {LINK}",
            ),
        ],
        "job, then commit link": [
            snap,
            _note(11, pending + f"[#7] at https://github.com/o/r/commit/{head} {LINK}"),
        ],
        "job, then earlier": [
            snap,
            _note(11, pending + f"#7 at `{first}`, later #7 at `{head}`, {LINK}"),
        ],
        "head, then earlier": [snap, _note(11, walk + f" (#7 at `{first}` was reviewed before)")],
        "job, then later": [snap, _note(11, pending + f"#7 at `{head}`, then {later}, {LINK}")],
        "later first": [snap, _note(11, f"Use-case walkthrough: {later}. #7 at `{head}`, {LINK}")],
        "job, other pull's": [snap, _note(11, pending + f"#7 follows #8 at `{head}`, {LINK}")],
        "job, no at": [snap, _note(11, pending + f"#7, `{head}`, {LINK}")],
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
        ("replaced", ""),
        ("linked again", "link different snapshots"),
        ("linked by snapshot", "link different snapshots"),
        ("linked through cycle", "link different snapshots"),
        ("only retired", "links none"),
        ("next line", ""),
        ("complete", ""),
        ("short id", ""),
        ("digits id", ""),
        ("letters id", ""),
        ("earlier digits", "as its first commit: put the reviewed commit first"),
        ("digits link", "none is for o/r#7"),
        ("letters link", "none is for o/r#7"),
        ("commit link", ""),
        ("words first", ""),
        ("none", "no comment on the issue holds one"),
        ("no link", "links none"),
        ("not in copy", "issuecomment-99, linked"),
        ("earlier head", "{first} as its first commit: put the reviewed commit first"),
        ("other pull", "is first about o/r#8"),
        ("both pulls", ""),
        ("other pull's link", ""),
        ("other first", "is first about o/r#8"),
        ("other url first", "is first about o/r#8"),
        ("same number", ""),
        ("after a dash", ""),
        ("no pull", "does not name this pull request"),
        ("no commit", "names no commit"),
        ("several, none", "{first} as its first commit: put the reviewed commit first"),
        ("not a snapshot", "no numbered `Acceptance v<n>` comment"),
        ("history", "as its first commit: put the reviewed commit first"),
        ("history, later unknown", "as its first commit, which is not in the repository"),
        ("job first", ""),
        ("earlier review first", ""),
        ("job, then links", ""),
        ("job, then commit link", ""),
        ("job, then labelled link", ""),
        ("job, then bare links", ""),
        ("job, label and link differ", "says o/r#7 at {first}, which is not the reviewed commit"),
        ("job, then earlier", "says o/r#7 at {first}, which is not the reviewed commit"),
        ("head, then earlier", ""),
        ("job, then later", "names the later commit {later}"),
        ("later first", "names the later commit {later}"),
        ("job, other pull's", "names c4a10b5b7031 as its first commit"),
        ("job, no at", "if that is a test job's id, write `o/r#7 at <commit>`"),
        ("stacked", "names the later commit {later}: name none after the reviewed one"),
        ("moved after another", "names the later commit {later}"),
        ("later commit url", "names the later commit {later}"),
        ("later commit", "names the later commit {later}"),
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
    request and its head ("#7 at <commit>", else its first commit id), linking
    exactly one numbered snapshot that every walkthrough for the pair agrees on, unedited
    since, makes the evidence complete.
    The prompt and the report read the same answer."""
    base, first = _branch(repo)
    if name == "earlier digits":
        first = _mined(repo, r"\d{9}")
    head = _commit(repo, {"a.py": BODY + "    return x * 3\n"}, "triple")
    if name == "words first":
        (repo / ".git/blob").write_text("x7\n")
        assert _git(repo, "hash-object", "-w", ".git/blob").startswith("9275147")
    if name in ("digits id", "letters id"):
        head = _mined(repo, r"\d{9}" if name == "digits id" else "[a-f]{7}")
    later = _commit(repo, {"a.py": BODY + "    return x * 4\n"}, "quadruple")
    _git(repo, "reset", "-q", "--hard", head)
    comments, extra = _case(name, head, first, later)
    issue = {"title": "Totals", "body": "Double them.", "comments": comments}
    package = rp.build(
        repo, base=base, head=head, issue=issue, pull=PULL, others=("o/r#8", "x/y#7"), **extra
    )
    assert package.route == rp.PACKAGE
    if not gap:
        assert (package.evidence, package.missing) == (rp.COMPLETE, [])
        assert SNAP in package.text and "Unavailable, required" not in package.text
        if name == "replaced":
            assert rp.resolve(repo, issue, head=head, pull=PULL).required == {
                snap["html_url"] for snap in (comments[0], comments[-1])
            }
        # The record the review is told to check is the walkthrough this rule picked.
        assert package.record == {
            "walkthrough": "https://example.invalid/i/1#issuecomment-11",
            "snapshot": "https://example.invalid/i/1#issuecomment-10",
            "version": "Acceptance v1",
        }
        assert "=== The record this review checks ===\n" + rp.checked(package.record) in (
            package.text
        )
        return
    if name == "linked through cycle":
        tight = rp.build(repo, base=base, head=head, issue=issue, pull=PULL, budget=800)
        indirect = next(c["html_url"] for c in comments if c["html_url"].endswith("-16"))
        assert indirect in tight.condense
        assert f"issue comment {indirect}" not in tight.unavailable
    gap = gap.format(first=first, later=later)
    assert package.evidence == rp.MISSING and gap in package.missing[0], package.missing
    if "none is for" in package.missing[0]:
        # #5626: the gap names the closest walkthrough, under the words it always had.
        assert package.missing[0].startswith(
            f"the use-case walkthrough: none is for {PULL} at {head[:12]}: the closest,"
            " https://example.invalid/i/1#issuecomment-11, "
        )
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
    assert package.missing == [
        f"the use-case walkthrough: none is for o/r#7 at {head[:12]}: the closest,"
        f" https://example.invalid/i/1#issuecomment-11, names {head[:9]}, which fits several"
        " commits here"
    ]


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
    wordy = {**ISSUE, "body": "x" * 9_000}
    cut = rp.build(repo, base=base, head=head, issue=_for(head, wordy), pull=PULL, budget=9_000)
    assert (cut.route, cut.evidence) == (rp.PACKAGE, rp.COMPLETE) and cut.condense
    assert cut.record == full.record
    # An ordinary decision reached through the snapshot and another note is evidence
    # even when the walkthrough is complete and no replacement names the decision.
    facts = _for(head)
    facts["comments"][0]["body"] += " Details in issuecomment-15."
    decision = _note(16, "Owner decision: " + "x" * 2000)
    facts["comments"].extend([_note(15, "Apply issuecomment-16"), decision])
    tight = rp.build(repo, base=base, head=head, issue=facts, pull=PULL, budget=8_000)
    assert tight.evidence == rp.COMPLETE and tight.condense == [decision["html_url"]]
    assert f"issue comment {decision['html_url']}" not in tight.unavailable
    assert decision["html_url"] in rp.deck_findings({"condense": tight.condense})[0]
    roomy = rp.build(repo, base=base, head=head, issue=facts, pull=PULL)
    assert decision["body"] in roomy.text and not roomy.condense
    # A shared prefix saves enough room for both decisions without changing their text.
    prefix = "https://example.invalid/i/1#issuecomment-"
    facts["comments"].append(_note(17, "Another decision linking " + decision["html_url"]))
    facts["comments"][1]["body"] += " See issuecomment-17."
    required = {facts["comments"][1]["url"]}
    del facts["comments"][3]  # Leave only required records for the exact size comparison.
    whole = rp._issue_block(facts, None, 5000, required)[0]
    assert "--- comment " + decision["html_url"] in whole
    room = len(whole) - 80
    text, dropped, cuts = rp._issue_block(facts, None, room, required)
    assert not cuts and not dropped and len(text) <= room
    assert prefix + "<id>" in text and "--- comment 16 by " in text
    assert all(c["body"] in text for c in facts["comments"])
    facts["comments"][-1]["html_url"] = "https://elsewhere.invalid/#issuecomment-17"
    text, _, cuts = rp._issue_block(facts, None, room, required)
    assert facts["comments"][-1]["html_url"] in text
    assert not cuts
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
    wordy = {**ISSUE, "body": "x" * 9_000}
    monkeypatch.setattr(rp.gh_cli, "run_blocking", _gh(_for(head, wordy)))
    size = len(rp.instructions(rp.DEFAULT_REVIEW_STRICTNESS, owned=True)) + 2_000
    monkeypatch.setattr(rp, "ISSUE_CAP", 1_000)
    assert rp.main([*args, "--budget", str(size)]) == 0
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
    # #5601: so is an epic the deck could not read.
    (epic,) = rp.deck_findings(
        {"evidence": rp.MISSING, "missing": [rp.EPIC_UNREAD + " (HTTP 502)"]}
    )
    assert "a step of (HTTP 502)." in epic and "Post the missing" not in epic


def _consumer(repo, tmp_path_factory):
    other = tmp_path_factory.mktemp("consumer")
    _git(other, "clone", "-q", str(repo), ".")
    _git(other, "config", "user.email", "t@example.invalid")
    _git(other, "config", "user.name", "t")
    return other


def test_work_package_reviews_both_sides_of_a_contract(repo, tmp_path_factory):
    from agentdeck import work_review_inputs
    from agentdeck.review_refs import ReviewBusy

    other = _consumer(repo, tmp_path_factory)
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", base)
    producer = _commit(repo, {"api.py": "return_field = 'total'\n"}, "producer")
    consumer = _commit(other, {"client.py": "print(reply['amount'])\n"}, "consumer")
    issue = _for(producer)
    walk = issue["comments"][1]
    sibling = "o/client#9"
    issue["comments"].append(
        dict(
            walk,
            url=walk["url"] + "2",
            body=walk["body"].replace("#7", sibling).replace(producer, consumer),
        )
    )
    single = rp.build(repo, base=base, head=producer, issue=issue, pull=PULL, others=(sibling,))
    assert "return_field" in single.text and "reply['amount']" not in single.text
    group = dict(
        strictness=rp.DEFAULT_REVIEW_STRICTNESS,
        inputs={
            p: dict(state="OPEN", base="master", head=h)
            for p, h in [(PULL, producer), (sibling, consumer)]
        },
    )
    paths = {PULL: repo, sibling: other}
    result = work_review_inputs.combined(paths, group, PULL, issue, "", (), ())
    assert "return_field" in result.text and "reply['amount']" in result.text
    assert set(group["records"]) == set(paths)
    patch = _git(other, "diff", base, consumer)
    _git(other, "update-ref", "refs/remotes/origin/master", consumer)
    group["inputs"][sibling]["state"] = "MERGED"
    merged = work_review_inputs.combined(
        {PULL: repo, sibling: (other, patch)}, group, PULL, issue, "", (), ()
    )
    assert "reply['amount']" in merged.text and "(MERGED)" in merged.text
    group["inputs"][sibling]["state"] = "OPEN"
    issue["comments"].pop()
    with pytest.raises(ReviewBusy, match="walkthrough: none is for o/client#9"):
        work_review_inputs.combined(paths,group,PULL,issue,"",(),())


SIBLING = "o/client#9"


def _sized(size: int, word: str) -> str:
    """About ``size`` characters of code lines that name ``word``."""
    line = f"{word} = '{'x' * 80}'\n"
    return line * (size // (len(line) + 1))


@pytest.fixture
def work(repo, tmp_path_factory):
    """Two pull requests of one Work, with their code and issue text of any size (#5727)."""
    from agentdeck import work_review_inputs

    class Work:
        def __init__(self):
            self.fills = 0
            self.other = _consumer(repo, tmp_path_factory)
            self.base = _git(repo, "rev-parse", "HEAD")
            _git(repo, "update-ref", "refs/remotes/origin/master", self.base)

        def fill(self, *, api=100, client=100, body=0, merged=False, notes=()):
            self.fills += 1
            code = {"api.py": _sized(api, "api") + f"# {self.fills}\n"}
            other = {"client.py": _sized(client, "client") + f"# {self.fills}\n"}
            self.heads = {
                PULL: _commit(repo, code, "api"),
                SIBLING: _commit(self.other, other, "client"),
            }
            self.issue = _for(self.heads[PULL])
            self.issue["body"] = "b" * body
            walk = self.issue["comments"][1]
            text = walk["body"].replace("#7", SIBLING)
            text = text.replace(self.heads[PULL], self.heads[SIBLING])
            self.issue["comments"] += [dict(walk, url=walk["url"] + "2", body=text), *notes]
            inputs = {p: dict(state="OPEN", base="master", head=h) for p, h in self.heads.items()}
            self.group = dict(
                work="github_issue:o/r#1", strictness=rp.DEFAULT_REVIEW_STRICTNESS, inputs=inputs
            )
            self.paths = {PULL: repo, SIBLING: self.other}
            if merged:
                inputs[SIBLING]["state"] = "MERGED"
                patch = _git(self.other, "diff", self.base, self.heads[SIBLING])
                self.paths[SIBLING] = (self.other, patch)
            return self

        def shared(self, *, lead=PULL, reviewed=(), asked=()):
            return work_review_inputs.combined(
                self.paths, self.group, lead, self.issue, "", asked, (), frozenset(reviewed)
            )

        def single(self, **more):
            return rp.build(
                repo, base=self.base, head=self.heads[PULL], issue=self.issue, pull=PULL, **more
            )

    return Work()


def _whole(package, *words):
    """Nothing required was cut, and the text stays inside the budget."""
    assert package.route == rp.PACKAGE and len(package.text) <= rp.BUDGET
    assert not package.cut and not package.condense
    for word, size in words:
        assert package.text.count(word) >= size


def test_long_issue_text_goes_in_whole_when_the_code_leaves_room(work):
    """#5727 L1: the issue's 100,000 is no limit while the whole text has room."""
    work.fill(body=110_000)
    for package in (work.shared(), work.single()):
        _whole(package, ("b", 110_000))


@pytest.mark.parametrize(
    ("body", "api", "client"),
    [(102_825, 100_000, 75_000), (108_557, 40_000, 30_000), (30_000, 149_400, 172_984)],
    ids=["long-issue", "longer-issue", "merged-code"],
)
def test_the_stuck_reviews_start(work, body, api, client):
    """#5727 L6, at the sizes of the reviews that were held."""
    merged = client > 100_000
    work.fill(body=body, api=api, client=client, merged=merged)
    _whole(work.shared(reviewed={SIBLING} if merged else ()), ("b", body))


def test_a_text_too_big_names_everything_to_shorten(work):
    """#5727 L2: the issue and the code both, with sizes; a single pull request still gets its
    review, inside the budget, with the deck's own request to shorten."""
    from agentdeck.review_refs import ReviewTooBig

    work.fill(body=150_000, api=200_000, client=150_000)
    with pytest.raises(ReviewTooBig) as refused:
        work.shared()
    why = str(refused.value)
    assert "Edit the issue body shorter" in why and "Make an open pull request smaller" in why
    assert f"{PULL} 2" in why and f"{SIBLING} 1" in why and "No review round was used." in why
    work.fill(body=150_000, api=380_000)
    package = work.single()
    assert package.route == rp.PACKAGE and len(package.text) <= rp.BUDGET
    assert package.cut == ["api.py"] and package.condense == ["the issue body"]


def test_code_goes_before_optional_comments(work):
    """#5727 L3: the code is whole, and what comments did not fit are named."""
    notes = [_note(n, f"chat {n} " + "c" * 60_000) for n in (51, 52, 53)]
    work.fill(api=130_000, client=125_000, notes=notes)
    package = work.shared()
    _whole(package, ("api = ", 1_400), ("client = ", 1_300))
    assert "chat 53" in package.text and "chat 51" not in package.text
    assert "issuecomment-51" in package.text.partition("=== Unavailable, left out ===")[2]


def test_the_list_of_left_out_parts_has_its_own_limit(work):
    """#5727 L4: hundreds of names never push a full text over the budget."""
    notes = [_note(n, "c" * 3_000) for n in range(1_000, 1_600)]
    work.fill(api=180_000, client=170_000, notes=notes)
    package = work.shared()
    _whole(package)
    listed = package.text.partition("=== Unavailable, left out ===")[2]
    assert len(package.unavailable) > 500 and len(listed) <= rp.LIST_ROOM
    assert "issuecomment-1599" not in listed and " more" in listed


def test_one_guide_text_goes_in_once(work):
    """#5727 L5: the same guide in both repositories is read once, another one beside it."""
    assert work.fill().shared().text.count("\nRoot guide: keep it short.") == 1
    _commit(work.other, {"AGENTS.md": "The client's own guide.\n"}, "guide")
    _git(work.other, "update-ref", "refs/remotes/origin/master", "HEAD")  # not a change of its own
    text = work.fill().shared().text
    for guide in ("Root guide: keep it short.", "The client's own guide."):
        assert text.count("\n" + guide) == 1


def test_fixed_parts_that_do_not_fit_are_named(work, repo):
    """#5727 L7: no text at all, rather than one over the budget."""
    from agentdeck.review_refs import ReviewTooBig

    asked = (("The owner's answer", "o" * 450_000),)
    with pytest.raises(ReviewTooBig, match=r"The owner's answer \(450,000\)"):
        work.fill().shared(asked=asked)
    package = work.single(asked=asked)
    assert package.route == rp.FAILED and not package.text and package.sizes["over"] > 50_000
    why = str(rp.too_big(package, "o/r#1", {PULL: ("OPEN", "a")}))
    assert "The owner's answer (450,000)" in why and "Shorten the largest one you can edit" in why
    # Each of them is named, not the largest few: the long one may be out of the agent's hands.
    asked = tuple((f"Note {n}", "o" * 100_000) for n in range(5))
    with pytest.raises(ReviewTooBig) as refused:
        work.shared(asked=asked)
    for name in (*(name for name, _body in asked), "the record this review checks"):
        assert f"{name} (" in str(refused.value)
    # The text around them counts too: every character that always goes in has a name.
    previous = rp.Previous(work.base, "1. **bug** old")
    for budget, name in ((2_000, "instructions"), (rp.BUDGET, "the list of changed files")):
        if budget == rp.BUDGET:
            names = [f"{n:04}-{'f' * 190}/{'g' * 190}.py" for n in range(1_050)]
            work.heads[PULL] = _commit(repo, dict.fromkeys(names, "x = 1\n"), "many files")
            work.issue = _for(work.heads[PULL])
        package = work.single(previous=previous, budget=budget)
        assert package.incremental and package.sizes["fixed_over"]
        largest = max(package.sizes["fixed"], key=lambda part: part[1])
        assert name in largest[0]
        why = str(rp.too_big(package, "o/r#1", {PULL: ("OPEN", "a")}))
        assert f"{largest[0]} ({largest[1]:,})" in why
        assert ("Change fewer files" in why) == (budget == rp.BUDGET)


def test_merged_and_reviewed_code_gives_way_first(work):
    """#5727 M1: only it is cut, by what is missing and no more, and it asks for no change."""
    work.fill(body=130_000, api=225_000, client=100_000, merged=True)
    package = work.shared(reviewed={SIBLING})
    _whole(package, ("b", 130_000), ("api = ", 2_400))
    assert package.shortened == ["client.py"] and not rp.deck_findings(dict(cut=package.cut))
    assert f"{SIBLING}: merged after a reviewer passed this" in package.text
    assert len(package.text) > rp.BUDGET - 2_000 and package.text.count("client = ") > 100


@pytest.mark.parametrize(
    ("api", "merged", "reviewed"),
    [(225_000, True, ()), (225_000, False, (SIBLING,)), (420_000, True, (SIBLING,))],
    ids=["unproven", "open", "open-code-alone-too-big"],
)
def test_code_nobody_passed_is_never_cut_in_a_shared_review(work, api, merged, reviewed):
    """#5727 M2, M3."""
    from agentdeck import work_review_inputs
    from agentdeck.review_refs import ReviewTooBig

    work.fill(body=130_000, api=api, client=100_000, merged=merged)
    with pytest.raises(ReviewTooBig, match="Make an open pull request smaller") as refused:
        work.shared(reviewed=reviewed)
    if merged and reviewed:
        built, plain = (
            work_review_inputs._build(work.paths, work.group, PULL, work.issue, "", (), (), gives)[
                0
            ]
            for gives in (reviewed, ())
        )
        assert not built.shortened and built.sizes["code"][SIBLING] > 99_000
        # Measured as if nothing could be shortened.
        assert built.sizes["over"] > 240_000
        for size in ("over", "issue", "code_room"):
            assert built.sizes[size] == plain.sizes[size]
        # What it could give up is not asked of the open change.
        assert "The code that goes in whole is 420," in str(refused.value)
        assert f"{SIBLING} (merged and reviewed, shortened when needed) 100," in str(refused.value)


def test_merged_code_too_large_by_itself_is_not_blamed_on_the_open_change(work):
    """#5727 T6: nobody can make merged code smaller, so the owner is the way on."""
    from agentdeck.review_refs import ReviewTooBig

    work.fill(client=420_000, merged=True)
    with pytest.raises(ReviewTooBig, match="ask the owner how to go on") as refused:
        work.shared()
    assert "Make an open pull request smaller" not in str(refused.value)


def test_a_mark_never_used_does_not_send_the_agent_to_the_owner(work):
    """#5727 T6: a few characters of reviewed code count as they are, not as the longer note
    about shortening them."""
    tiny = rp.Member("o/a#1", "o/a#1 (MERGED)", "t" * 200, reviewed=True, merged=True)

    def sizes(stuck):
        large = rp.Member(SIBLING, SIBLING + " (MERGED)", "s" * stuck, merged=True)
        return work.single(members=(tiny, large)).sizes

    work.fill(body=2_000)
    small = sizes(1)
    available = small["issue"][0] + small["code_room"]
    # All the code fits beside each other, and only the issue is too long.
    fits = available - small["code"][PULL] - 10
    for stuck, owner in ((fits, False), (500_000, True)):
        assert sizes(stuck)["over"] > 0 and sizes(stuck)["stuck"] is owner


@pytest.mark.parametrize(
    ("body", "api", "advice"),
    [(95_000, 100, "Edit the issue body shorter"), (100, 100_000, "Make an open pull request")],
)
def test_the_advice_leaves_room_for_large_merged_code(work, body, api, advice):
    """#5727 T6: merged code nobody passed fits once the rest is shorter, so the owner is not
    asked, and doing what the text says starts the review."""
    from agentdeck.review_refs import ReviewTooBig

    work.fill(body=body, api=api, client=310_000, merged=True)
    with pytest.raises(ReviewTooBig, match=advice) as refused:
        work.shared()
    why = str(refused.value)
    assert "ask the owner" not in why
    fits = int(re.search(r"and ([\d,]+) fit", why)[1].replace(",", ""))
    if api == 100:
        assert "open pull request" not in why
        work.fill(body=fits - 2_000, api=api, client=310_000, merged=True)
    else:
        assert "issue" not in why
        work.fill(body=body, api=fits - 312_000, client=310_000, merged=True)
    _whole(work.shared())


def test_either_pull_request_asks_for_the_same_text(work):
    """#5727 T3: they can never disagree on whether it fits; each gets its own record."""
    work.fill(body=110_000)
    ours, theirs = work.shared(), work.shared(lead=SIBLING)
    assert ours.text == theirs.text
    records = work.group["records"]
    assert (ours.record, theirs.record) == (records[PULL], records[SIBLING])
    assert ours.record != theirs.record


def test_one_cause_has_one_key(work):
    """#5727 T2, T3: whichever pull request leads, and beside a closed one, which has no
    commit; a new commit, size or cut comment is another cause."""
    from agentdeck.review_refs import ReviewTooBig

    def key(**more):
        with pytest.raises(ReviewTooBig) as refused:
            work.shared(**more)
        return refused.value.key

    design = _note(60, "**Design:** " + "d" * 50_000)
    work.fill(body=120_000, api=200_000, client=100_000, notes=[design])
    work.group["inputs"]["o/r#8"] = dict(state="CLOSED")
    first = key()
    assert key() == first == key(lead=SIBLING)
    # The note and what may be shortened change the sizes and the advice.
    note = (("The agent's note", "n" * 500),)
    assert key(asked=note) == key(asked=note, lead=SIBLING) != first
    work.paths[SIBLING] = (work.other, _git(work.other, "diff", work.base, work.heads[SIBLING]))
    work.group["inputs"][SIBLING]["state"] = "MERGED"
    work.issue["body"] += "b" * 150_000
    assert key() != key(reviewed={SIBLING})
    work.issue["body"] = work.issue["body"][:-150_000]
    work.group["inputs"][SIBLING]["state"] = "OPEN"
    work.paths[SIBLING] = work.other
    work.issue["body"] += "b"
    longer = key()
    design["html_url"] = design["html_url"].replace("-60", "-61")
    moved = key()
    _git(work.other, "commit", "-q", "--allow-empty", "-m", "empty")
    head = _git(work.other, "rev-parse", "HEAD")
    walk = work.issue["comments"][-2]
    walk["body"] = walk["body"].replace(work.heads[SIBLING], head)
    work.group["inputs"][SIBLING]["head"] = head
    assert len({first, longer, moved, key()}) == 4


def test_the_advice_fits_what_is_too_long(work):
    """#5727 T6: the body is edited, a design comment replaced, and the acceptance snapshot
    this review checks is never offered for replacing."""
    from agentdeck.review_refs import ReviewTooBig

    work.fill(api=250_000, notes=[_note(60, "**Design:** " + "d" * 150_000)])
    with pytest.raises(ReviewTooBig) as refused:
        work.shared()
    assert "a line `Replaces issuecomment-60`" in str(refused.value)
    assert "Edit the issue body" not in str(refused.value)
    work.fill(api=250_000)
    # A link to a comment that is gone changes nothing.
    work.issue["comments"][0]["body"] += " issuecomment-999" + " s" * 80_000
    with pytest.raises(ReviewTooBig) as refused:
        work.shared()
    why = str(refused.value)
    assert "issuecomment-10 is evidence this review checks" in why and "Replaces" not in why
