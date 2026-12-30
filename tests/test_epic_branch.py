"""An epic part's branch, read live at its Work's start (#5237)."""

from __future__ import annotations

import json

import pytest

from agentdeck import agent_review, epic_branch
from agentdeck.epic_branch import EpicBase, epic_base

REPO = "eerovil/agentdeck"
PARENT = f"repos/{REPO}/issues/7/parent"
REF = f"repos/{REPO}/git/ref/heads/epic/5"
NOT_FOUND = (1, b"", b"gh: Not Found (HTTP 404)")


def _epic(*labels: str) -> tuple[int, bytes, bytes]:
    body = {
        "number": 5,
        "repository_url": "https://api.github.com/repos/eerovil/agentdeck",
        "labels": [{"name": name} for name in labels],
    }
    return 0, json.dumps(body).encode(), b""


def _github(monkeypatch, answers: dict[str, tuple[int, bytes, bytes]]) -> list[list[str]]:
    """Answer each ``gh api`` path from ``answers``; the made ref's POST is keyed ``POST``."""
    asked: list[list[str]] = []

    async def gh(argv, repository):
        asked.append(list(argv))
        key = "POST" if "POST" in argv else next(a for a in argv[1:] if not a.startswith("-"))
        return answers.get(key, (1, b"", b"unexpected call"))

    monkeypatch.setattr(epic_branch, "_gh", gh)
    return asked


async def test_an_issue_with_no_parent_or_an_epic_without_the_label_has_no_epic_branch(
    monkeypatch,
):
    asked = _github(monkeypatch, {PARENT: NOT_FOUND})
    assert await epic_base(REPO, 7) == EpicBase()
    _github(monkeypatch, {PARENT: _epic("agent")})
    assert await epic_base(REPO, 7) == EpicBase(parent=f"{REPO}#5")
    assert asked == [["api", PARENT]]


async def test_a_part_of_an_opted_in_epic_starts_from_its_existing_branch(monkeypatch):
    found_ref = (0, b"refs/heads/epic/5\n", b"")
    asked = _github(monkeypatch, {PARENT: _epic("epic-branch"), REF: found_ref})

    found = await epic_base(REPO, 7)

    assert found == EpicBase(branch="epic/5", epic=f"{REPO}#5", parent=f"{REPO}#5")
    assert found.start == "epic/5"
    assert [argv[1] for argv in asked] == [PARENT, REF]


@pytest.mark.parametrize(
    ("made", "problem"),
    [
        ((0, b"{}", b""), ""),
        # Another part's start made it a moment earlier: the same branch.
        ((1, b"", b"gh: Reference already exists (HTTP 422)"), ""),
        ((1, b"", b"gh: Resource not accessible (HTTP 403)"), "HTTP 403"),
    ],
    ids=["made", "made by another start", "refused"],
)
@pytest.mark.parametrize(
    "ref", [NOT_FOUND, (0, b"refs/heads/epic/50\n", b"")], ids=["404", "another ref"]
)
async def test_a_missing_epic_branch_is_made_from_the_default_branchs_tip(
    monkeypatch, made, problem, ref
):
    asked = _github(
        monkeypatch,
        {
            PARENT: _epic("epic-branch"),
            REF: ref,
            f"repos/{REPO}": (0, b"master\n", b""),
            f"repos/{REPO}/git/ref/heads/master": (0, b"abc123\n", b""),
            "POST": made,
        },
    )

    found = await epic_base(REPO, 7)

    assert asked[-1] == [
        "api",
        "-X",
        "POST",
        f"repos/{REPO}/git/refs",
        "-f",
        "ref=refs/heads/epic/5",
        "-f",
        "sha=abc123",
    ]
    assert (found.branch, found.epic) == ("epic/5", f"{REPO}#5")
    assert problem in found.problem if problem else not found.problem
    assert "`epic/5` could not be made" in found.problem if problem else True
    # A branch the deck could not make leaves the worktree on the default branch.
    assert found.start == ("" if problem else "epic/5")


async def test_an_unread_parent_is_a_problem_never_no_epic(monkeypatch):
    async def down(argv, repository):
        raise OSError("no authority")

    monkeypatch.setattr(epic_branch, "_gh", down)
    found = await epic_base(REPO, 7)
    assert (found.branch, found.start) == ("", "")
    assert "no authority" in found.problem


async def test_an_epic_in_another_repository_gives_no_epic_branch(monkeypatch):
    """Two epics numbered 5, here and in another repository, never share one branch: a part
    of the other one starts from the default branch, and nothing is made."""
    other = {
        "number": 5,
        "repository_url": "https://api.github.com/repos/eerovil/Other",
        "labels": [{"name": "epic-branch"}],
    }
    asked = _github(monkeypatch, {PARENT: (0, json.dumps(other).encode(), b"")})

    found = await epic_base(REPO, 7)

    assert found == EpicBase(epic="eerovil/Other#5", parent="eerovil/Other#5")
    assert found.start == ""
    assert asked == [["api", PARENT]]


async def test_a_part_review_reads_its_epic_and_parts_through_the_same_parent_read(monkeypatch):
    """#5243: the reviewer of a pull request into ``epic/5`` is handed epic #5 and its parts."""
    subs = f"repos/{REPO}/issues/5/sub_issues?per_page=100"
    # ``--paginate`` with a per-item filter: one JSON object a line, every page.
    rows = [{"title": "Backend", "state": "open", "url": "u7"}, {"title": "UI", "url": "u8"}]
    _, parent, _ = _epic("epic-branch")
    parent = json.dumps({**json.loads(parent), "title": "Epic", "body": "Goal"}).encode()
    asked = _github(
        monkeypatch,
        {PARENT: (0, parent, b""), subs: (0, "\n".join(map(json.dumps, rows)).encode(), b"")},
    )

    found = await epic_branch.epic_part(REPO, 7, "epic/5")

    assert found == epic_branch.EpicPart(
        epic=f"{REPO}#5",
        title="Epic",
        body="Goal",
        parts=(("u7", "Backend", "open"), ("u8", "UI", "")),
    )
    assert asked[1][:3] == ["api", "--paginate", subs]
    # Unread parts are said, the epic still handed over.
    _github(monkeypatch, {PARENT: (0, parent, b"")})
    assert (await epic_branch.epic_part(REPO, 7, "epic/5")).parts_problem == "unexpected call"
    # Not this epic's branch, no opted-in parent, or an unread parent: a problem, nothing else.
    # Each tells the reviewer to read the Work's parent and judge the base (#5250).
    for answers, base in (
        ({PARENT: _epic("epic-branch")}, "epic/6"),
        ({PARENT: _epic("agent")}, "epic/5"),
        ({PARENT: (1, b"", b"HTTP 502")}, "epic/5"),
    ):
        _github(monkeypatch, answers)
        found = await epic_branch.epic_part(REPO, 7, base)
        assert found.problem and not found.epic and not found.parts
        note, copy = agent_review.epic_copy(found, issue=f"{REPO}#7", base=base)
        assert found.problem in note and "judge it yourself" in note, note
        assert "one step of that epic" not in note and not copy
    # The rule that lets a part merge with no press (#5260) is the same, and reads no parts.
    asked = _github(monkeypatch, {PARENT: _epic("epic-branch")})
    assert await epic_branch.part_problem(REPO, 7, "epic/5", REPO, epic_branch.NO_LAYOUT) == ""
    assert not any("sub_issues" in arg for argv in asked for arg in argv)
    for answers, base in (
        ({PARENT: _epic("epic-branch")}, "epic/6"),
        ({PARENT: _epic("agent")}, "epic/5"),
        ({PARENT: (1, b"", b"HTTP 502")}, "epic/5"),
    ):
        _github(monkeypatch, answers)
        assert await epic_branch.part_problem(REPO, 7, base, REPO, epic_branch.NO_LAYOUT)
    # An unreadable project layout is no part there, unlike the reviewer's read.
    import agentdeck.poller_ops as poller_ops

    _github(monkeypatch, {PARENT: _epic("epic-branch")})
    # A real root that is not there (#5266 review): the strict read raises, no part.
    missing = "/nonexistent/agentdeck-5266"
    assert "could not be read" in await epic_branch.part_checker(missing)(REPO, 7, "epic/5", REPO)

    def broken(_root, **_kw):
        raise OSError("no manifest")

    monkeypatch.setattr(poller_ops, "work_epic_layout", broken)
    assert "could not be read" in await epic_branch.part_checker("/x")(REPO, 7, "epic/5", REPO)
    assert epic_branch.epic_number("epic/12") == 12
    assert epic_branch.epic_number("main") is None
    assert epic_branch.epic_number("epic/x") is None


# #5250: an epic whose issues are in a tracker and whose code is in the project's code
# repositories. Names are made up; the shapes are GitHub's.
TRACKER, WEB, API = "acme/issues", "acme/web", "acme/api"
LAYOUT = epic_branch.Layout(code={TRACKER: (WEB, API)}, trackers={WEB: (TRACKER,), API: (TRACKER,)})
TRACKER_PARENT = f"repos/{TRACKER}/issues/7/parent"


def _tracker_epic() -> tuple[int, bytes, bytes]:
    body = {
        "number": 5,
        "repository_url": f"https://api.github.com/repos/{TRACKER}",
        "labels": [{"name": "epic-branch"}],
        "title": "Epic",
        "body": "Goal",
    }
    return 0, json.dumps(body).encode(), b""


def _repos(monkeypatch, answers: dict[str, tuple[int, bytes, bytes]]) -> list[list[str]]:
    """Answer each ``gh api`` path; a made ref's POST is keyed ``POST <path>``."""
    asked: list[list[str]] = []

    async def gh(argv, repository):
        asked.append(list(argv))
        path = next(a for a in argv[1:] if not a.startswith("-") and a != "POST")
        key = f"POST {path}" if "POST" in argv else path
        return answers.get(key, (1, b"", b"unexpected call"))

    monkeypatch.setattr(epic_branch, "_gh", gh)
    return asked


def _code_repo(repository: str, *, labelled: bool = False, ref: bool = True) -> dict:
    """A code repository whose own issue #5 is (``labelled``) an epic or absent, and whose
    ``epic/5`` exists (``ref``) or is made from ``main``."""
    issue = (0, b'["epic-branch"]', b"") if labelled else NOT_FOUND
    answers = {f"repos/{repository}/issues/5": issue}
    head = f"repos/{repository}/git/ref/heads/epic/5"
    if ref:
        answers[head] = (0, b"refs/heads/epic/5\n", b"")
    else:
        answers[head] = NOT_FOUND
        answers[f"repos/{repository}"] = (0, b"main\n", b"")
        answers[f"repos/{repository}/git/ref/heads/main"] = (0, b"abc123\n", b"")
        answers[f"POST repos/{repository}/git/refs"] = (0, b"{}", b"")
    return answers


async def test_a_tracker_part_gets_the_epic_branch_in_each_code_repository(monkeypatch):
    """The same ``epic/5`` in every code repository, made where missing; the part's own
    worktree (in the tracker, no code) starts from the default branch."""
    asked = _repos(
        monkeypatch,
        {
            TRACKER_PARENT: _tracker_epic(),
            **_code_repo(WEB, ref=False),
            **_code_repo(API),
        },
    )

    found = await epic_base(TRACKER, 7, LAYOUT)

    epic = f"{TRACKER}#5"
    assert found == EpicBase(branch="epic/5", epic=epic, repositories=(WEB, API), parent=epic)
    assert found.start == ""
    made = [argv for argv in asked if "POST" in argv]
    assert len(made) == 1 and f"repos/{WEB}/git/refs" in made[0]
    # Nothing is made in the tracker.
    assert not any(f"repos/{TRACKER}/git" in arg for argv in asked for arg in argv)


@pytest.mark.parametrize(
    ("repo_read", "labels", "part"),
    [
        ((0, b"array\n", b""), None, True),  # the issue is missing: no rival epic
        (NOT_FOUND, None, False),  # the issues do not read either: unknown
        ((1, b"", b"HTTP 502"), None, False),
        ((0, b"object\n", b""), None, False),  # a malformed success proves nothing
        ((0, b"", b""), None, False),  # nor does an empty one
        (None, (0, b'{"name": "epic-branch"}', b""), False),  # labels not a list
        (None, (0, b"", b""), False),  # an empty label answer is no list either
    ],
    ids=["missing", "unreadable", "error", "malformed", "empty", "not-a-list", "empty-labels"],
)
async def test_a_press_free_part_reads_a_404_rival_as_missing_only_in_a_readable_repository(
    monkeypatch, repo_read, labels, part
):
    """GitHub answers 404 for a repository the credential cannot read too (#5266 review): the
    rule a part merges on with no press reads the repository's issue list before it takes a
    candidate epic as missing (its metadata reading is not enough), and refuses a label answer
    that is not a list, empty included. The start's read is as was."""
    answers = {TRACKER_PARENT: _tracker_epic(), **_code_repo(WEB), **_code_repo(API)}
    if labels is not None:
        answers[f"repos/{WEB}/issues/5"] = labels
    # The repository's metadata reads in every case: that alone proves nothing about issues.
    answers[f"repos/{WEB}"] = (0, b"acme/web\n", b"")
    answers[f"repos/{API}/issues?per_page=1&state=all"] = (0, b"array", b"")
    if repo_read is not None:
        answers[f"repos/{WEB}/issues?per_page=1&state=all"] = repo_read
    _repos(monkeypatch, answers)
    problem = await epic_branch.part_problem(TRACKER, 7, "epic/5", WEB, LAYOUT)
    assert (problem == "") is part, problem
    if labels is None:
        # The start's read counts any 404 as missing, as before.
        assert (await epic_base(TRACKER, 7, LAYOUT)).branch == "epic/5"


async def test_a_code_repositorys_own_epic_of_the_same_number_is_a_conflict(monkeypatch):
    """``acme/web#5`` labelled too: neither epic takes ``acme/web:epic/5``, from either side and
    in either order, and nothing is made there, even when the ref already exists (a start
    never takes another epic's branch)."""
    asked = _repos(
        monkeypatch,
        {
            TRACKER_PARENT: _tracker_epic(),
            **_code_repo(WEB, labelled=True),
            **_code_repo(API),
        },
    )

    found = await epic_base(TRACKER, 7, LAYOUT)

    assert "claimed by acme/web#5 as well as acme/issues#5" in found.problem
    assert found.start == ""
    assert not any(f"repos/{WEB}/git" in arg for argv in asked for arg in argv)
    # The other order: the tracker's epic made ``acme/web:epic/5`` and merged parts into it,
    # then ``acme/web#5`` is labelled and its own part starts. It reads the tracker too, so it
    # never takes over the populated branch: no ref read, nothing made.
    own = {
        "number": 5,
        "repository_url": f"https://api.github.com/repos/{WEB}",
        "labels": [{"name": "epic-branch"}],
    }
    code_side = {
        f"repos/{WEB}/issues/7/parent": (0, json.dumps(own).encode(), b""),
        f"repos/{TRACKER}/issues/5": (0, b'["epic-branch"]', b""),
        f"repos/{WEB}/git/ref/heads/epic/5": (0, b"refs/heads/epic/5\n", b""),
        f"repos/{API}/issues/5": NOT_FOUND,
    }
    asked = _repos(monkeypatch, code_side)
    found = await epic_base(WEB, 7, LAYOUT)
    assert "claimed by acme/issues#5 as well as acme/web#5" in found.problem
    assert found.start == ""
    assert not any(f"repos/{WEB}/git" in arg for argv in asked for arg in argv)
    # And its part's review is told the clash, not handed the epic.
    found = await epic_branch.epic_part(WEB, 7, "epic/5", WEB, LAYOUT)
    assert "claimed by acme/issues#5" in found.problem and not found.epic
    # An unreadable tracker says so.
    _repos(monkeypatch, {**code_side, f"repos/{TRACKER}/issues/5": (1, b"", b"HTTP 502")})
    found = await epic_branch.epic_part(WEB, 7, "epic/5", WEB, LAYOUT)
    assert "could not be read" in found.problem and not found.epic
    # A repository with no tracker configured reads nothing new (#5237's same-repository case).
    asked = _repos(monkeypatch, {k: v for k, v in code_side.items() if TRACKER not in k})
    found = await epic_base(WEB, 7)
    assert found == EpicBase(branch="epic/5", epic=f"{WEB}#5", parent=f"{WEB}#5")
    assert not any(TRACKER in arg for argv in asked for arg in argv)


async def test_a_branch_made_in_one_code_repository_but_not_the_other_is_made_on_a_recheck(
    monkeypatch,
):
    """A refused make is a problem naming its repository; running the read again (the recheck
    route, or a start the deck replays) makes only what is missing."""
    refused = {
        TRACKER_PARENT: _tracker_epic(),
        **_code_repo(WEB),
        **_code_repo(API, ref=False),
        f"POST repos/{API}/git/refs": (1, b"", b"gh: Resource not accessible (HTTP 403)"),
    }
    _repos(monkeypatch, refused)
    found = await epic_base(TRACKER, 7, LAYOUT)
    assert found.problem == (
        "`epic/5` could not be made in acme/api (gh: Resource not accessible (HTTP 403))"
    )
    assert found.repositories == (WEB, API)

    asked = _repos(
        monkeypatch, {TRACKER_PARENT: _tracker_epic(), **_code_repo(WEB), **_code_repo(API)}
    )
    assert not (await epic_base(TRACKER, 7, LAYOUT)).problem
    assert not any("POST" in argv for argv in asked)


async def test_a_tracker_with_no_code_checkout_named_cannot_place_its_epic(monkeypatch):
    _repos(monkeypatch, {TRACKER_PARENT: _tracker_epic()})
    layout = epic_branch.Layout(code={TRACKER: ()})
    found = await epic_base(TRACKER, 7, layout)
    assert "holds no code and its project names no code checkout" in found.problem


async def test_6372_the_epics_own_work_may_use_its_own_branch(monkeypatch):
    """Epic ``acme/issues#5`` builds some of its code itself, into its own ``epic/5``."""
    issue = f"repos/{TRACKER}/issues/5"
    subs = f"{issue}/sub_issues?per_page=100"
    answers = {
        issue: _tracker_epic(),
        **_code_repo(WEB),
        **_code_repo(API),
        f"repos/{WEB}/issues?per_page=1&state=all": (0, b"array", b""),
        f"repos/{API}/issues?per_page=1&state=all": (0, b"array", b""),
        subs: (0, b"", b""),
    }
    asked = _repos(monkeypatch, answers)

    async def problem(base="epic/5", where=WEB):
        return await epic_branch.part_problem(TRACKER, 5, base, where, LAYOUT)

    assert await problem() == ""
    assert not any("/parent" in arg for argv in asked for arg in argv)
    found = await epic_branch.epic_part(TRACKER, 5, "epic/5", WEB, LAYOUT)
    assert (found.epic, found.problem) == (f"{TRACKER}#5", "")
    # Another epic's branch, a repository it does not gather in, a rival, no label, unread.
    assert await problem("epic/6")
    assert "gathers no parts in acme/other" in await problem(where="acme/other")
    _repos(monkeypatch, {**answers, **_code_repo(WEB, labelled=True)})
    assert "claimed by acme/web#5" in await problem()
    plain = json.dumps({**json.loads(_tracker_epic()[1]), "labels": []}).encode()
    _repos(monkeypatch, {**answers, issue: (0, plain, b"")})
    assert await problem() == f"{TRACKER}#5 is not labelled `epic-branch`"
    _repos(monkeypatch, {**answers, issue: (1, b"", b"HTTP 502")})
    assert await problem() == f"{TRACKER}#5 could not be read (HTTP 502)"


async def test_a_tracker_parts_review_finds_its_epic_from_the_works_issue(monkeypatch):
    """A pull request in ``acme/web`` into ``epic/5`` for Work ``acme/issues#7`` is a step of
    ``acme/issues#5``; in a repository the epic does not gather in, or claimed twice, it is not."""
    subs = f"repos/{TRACKER}/issues/5/sub_issues?per_page=100"
    answers = {
        TRACKER_PARENT: _tracker_epic(),
        **_code_repo(WEB),
        **_code_repo(API),
        subs: (0, json.dumps({"title": "Part", "state": "open", "url": "u7"}).encode(), b""),
    }
    _repos(monkeypatch, answers)

    found = await epic_branch.epic_part(TRACKER, 7, "epic/5", WEB, LAYOUT)

    assert (found.epic, found.title, found.problem) == (f"{TRACKER}#5", "Epic", "")
    assert found.parts == (("u7", "Part", "open"),)
    found = await epic_branch.epic_part(TRACKER, 7, "epic/5", "acme/other", LAYOUT)
    assert found.problem.startswith(f"its epic {TRACKER}#5 gathers no parts in acme/other")
    _repos(monkeypatch, {**answers, **_code_repo(WEB, labelled=True)})
    found = await epic_branch.epic_part(TRACKER, 7, "epic/5", WEB, LAYOUT)
    assert "claimed by acme/web#5" in found.problem and not found.epic
    # Without a layout (no project read), a pull request outside the issue's repository is not
    # placed, as before #5250.
    _repos(monkeypatch, answers)
    found = await epic_branch.epic_part(TRACKER, 7, "epic/5", WEB)
    assert found.problem.startswith(f"its epic {TRACKER}#5 gathers no parts in {WEB}")


# #6434: an epic of one project whose code is in another project's repository. Every managed
# repository is in ``trackers`` or ``code``; keys are lowercased, GitHub's spelling is not.
PLAN, APP, OTHER = "acme/plan", "acme/App", "acme/other"
APART = epic_branch.Layout(trackers={PLAN: (), APP.lower(): (), OTHER: (), "beta/app": ()})


def _apart(monkeypatch, epics: dict[str, str], unread: str = "") -> list[str]:
    """``epics`` maps a repository to the text of its opted-in #5; #7 is a part of each.
    Any other issue is missing from a readable repository; ``unread`` fails."""
    asked: list[str] = []

    async def gh(argv, _repository):
        path = next(a for a in argv[1:] if not a.startswith("-"))
        asked.append(path)
        where, _, rest = path.removeprefix("repos/").partition("/issues")
        found = next((r for r in epics if r.lower() == where.lower()), None)
        if where.lower() == unread.lower():
            return 1, b"", b"HTTP 502"
        if rest.startswith("?"):
            return 0, b"array", b""
        if "sub_issues" in rest:
            return 0, b'{"title": "Part", "state": "open", "url": "u7"}', b""
        if found is None:
            return NOT_FOUND
        if "[.labels[].name]" in argv:
            return 0, b'["epic-branch"]', b""
        body = {
            "number": 5,
            "repository_url": f"https://api.github.com/repos/{found}",
            "labels": [{"name": "epic-branch"}],
            "title": "Epic",
            "body": epics[found],
        }
        return 0, json.dumps(body).encode(), b""

    monkeypatch.setattr(epic_branch, "_gh", gh)
    return asked


NAMES_APP = f"Goal\r\n\r\nEpic code: {APP}\r\nMore"


@pytest.mark.parametrize(
    "text",
    [
        NAMES_APP,
        f"- **Epic code:** `{OTHER}`, https://github.com/{APP}",
        f"Epic code: {OTHER}\nepic code: {APP.lower()}",
    ],
)
async def test_6434_a_part_goes_into_the_other_projects_repository_its_epic_names(
    monkeypatch, text
):
    _apart(monkeypatch, {PLAN: text})
    assert await epic_branch.part_problem(PLAN, 7, "epic/5", APP, APART) == ""
    # The epic's own Work too, and the epic's own repository stays a place.
    assert await epic_branch.part_problem(PLAN, 5, "epic/5", APP, APART) == ""
    assert await epic_branch.part_problem(PLAN, 7, "epic/5", PLAN, APART) == ""
    # The reviewer gets the epic and its parts.
    found = await epic_branch.epic_part(PLAN, 7, "epic/5", APP, APART)
    assert (found.epic, found.body, found.problem) == (f"{PLAN}#5", text, "")
    assert found.parts == (("u7", "Part", "open"),)


@pytest.mark.parametrize(
    ("epics", "base", "where", "unread", "why"),
    [
        ({PLAN: "Goal"}, "epic/5", APP, "", f"has no line `Epic code: {APP}`"),
        ({PLAN: f"The Epic code: {APP}"}, "epic/5", APP, "", "has no line"),
        ({PLAN: f"Epic code: {APP}-two"}, "epic/5", APP, "", "has no line"),
        ({PLAN: NAMES_APP}, "epic/6", APP, "", "on another branch"),
        ({}, "epic/5", APP, "", "has no parent epic"),
        ({PLAN: NAMES_APP, APP: ""}, "epic/5", APP, "", "claimed by acme/App#5"),
        ({PLAN: NAMES_APP, OTHER: NAMES_APP}, "epic/5", APP, "", "claimed by acme/other#5"),
        ({PLAN: NAMES_APP}, "epic/5", APP, OTHER, "acme/other#5 could not be read"),
        ({PLAN: NAMES_APP}, "epic/5", APP, APP, "acme/App#5 could not be read"),
        ({PLAN: NAMES_APP}, "epic/5", APP, PLAN, "could not be read"),
        ({PLAN: "Epic code: beta/app"}, "epic/5", "beta/app", "", "same GitHub owner"),
    ],
    ids=[
        "not named",
        "in a sentence",
        "a longer name",
        "another number",
        "no epic",
        "its own epic",
        "two outside epics",
        "unread outsider",
        "unread repository",
        "unread parent",
        "another owner",
    ],
)
async def test_6434_any_other_pull_request_into_the_other_repository_is_refused(
    monkeypatch, epics, base, where, unread, why
):
    _apart(monkeypatch, epics, unread)
    assert why in await epic_branch.part_problem(PLAN, 7, base, where, APART)


async def test_6434_an_outside_claim_stops_the_repositorys_own_epic_too(monkeypatch):
    _apart(monkeypatch, {APP: "", PLAN: NAMES_APP})
    assert "claimed by acme/plan#5" in await epic_branch.part_problem(APP, 7, "epic/5", APP, APART)
    # An epic of that number that does not name the repository is no rival.
    asked = _apart(monkeypatch, {APP: "", PLAN: f"Epic code: {OTHER}"})
    assert await epic_branch.part_problem(APP, 7, "epic/5", APP, APART) == ""
    assert not any("beta/" in path for path in asked)
    # A repository the deck does not manage can claim nothing.
    _apart(monkeypatch, {PLAN: NAMES_APP})
    unmanaged = epic_branch.Layout(trackers={APP.lower(): ()})
    found = await epic_branch.part_problem(PLAN, 7, "epic/5", APP, unmanaged)
    assert "is not a code repository" in found
