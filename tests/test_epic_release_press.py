"""An epic's Release press on GitHub (#5261): what it reads and opens."""

from __future__ import annotations

import json

from agentdeck import epic_release_press as press

REPO = "eerovil/agentdeck"


class Gh:
    """``gh api`` answers by a key found in the call; each call is recorded."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[list[str]] = []

    async def __call__(self, argv, repository):
        self.calls.append(list(argv))
        text = " ".join(argv)
        for key, answer in self.answers.items():
            if key in text:
                return answer() if callable(answer) else answer
        return 1, b"", b"HTTP 404: Not Found"


def rows(*items):
    return 0, "\n".join(json.dumps(item) for item in items).encode(), b""


async def test_open_release_finds_the_open_one_before_opening_another():
    gh = Gh({"state=open": rows({"number": 20, "head": "epic/7", "head_repo": REPO})})
    found = await press.ReleaseGitHub(gh).open_release(REPO, 7, "master", f"{REPO}#7")
    assert found == (f"{REPO}#20", "")
    assert not any("POST" in call for call in gh.calls)


async def test_open_release_reads_already_exists_as_found():
    """Two presses at once open one pull request: GitHub's refusal of the second is read as
    the first one found."""
    lists = iter([rows(), rows({"number": 21, "head": "epic/7", "head_repo": REPO})])
    gh = Gh(
        {
            "POST": (1, b"", b"A pull request already exists for eerovil:epic/7."),
            "state=open": lambda: next(lists),
        }
    )
    found = await press.ReleaseGitHub(gh).open_release(REPO, 7, "master", f"{REPO}#7")
    assert found == (f"{REPO}#21", "")


async def test_only_an_open_labelled_epic_is_prepared():
    """Anything not read as one refuses, a missing issue and an odd answer included."""
    for answer, said in (
        (rows({"state": "open", "labels": ["x", "epic-branch"]}), ""),
        (rows({"state": "closed", "labels": ["epic-branch"]}), "not open"),
        (rows({"state": "open", "labels": []}), "no `epic-branch` label"),
        (rows({"state": "open"}), "could not be read"),
        ((0, b"", b""), "could not be read"),
        ((0, b"<html>", b""), "could not be read"),
        ((1, b"", b"HTTP 502"), "could not be read"),
        ((1, b"", b"HTTP 404: Not Found"), "could not be read"),
    ):
        gh = Gh({f"repos/{REPO}/issues/7": answer})
        why = await press.ReleaseGitHub(gh).not_open_epic(REPO, 7)
        assert said in why and bool(why) == bool(said), answer


def merged_release(repository, sha):
    return rows(
        {
            "number": 5,
            "merged_at": "2026-12-01T00:00:00Z",
            "sha": sha,
            "head": "epic/7",
            "head_repo": repository,
        }
    )


async def test_open_release_finds_a_draft_without_opening_another():
    """A draft release is found like any other; the press refuses it by name (#5269)."""
    gh = Gh(
        {"state=open": rows({"number": 22, "draft": True, "head": "epic/7", "head_repo": REPO})}
    )
    found = await press.ReleaseGitHub(gh).open_release(REPO, 7, "master", f"{REPO}#7")
    assert found == (f"{REPO}#22", "")
    assert not any("POST" in call for call in gh.calls)


async def test_plan_reads_released_new_ahead_and_even():
    """Each merged release is found on GitHub, as the press reads it (review r-131f299bccc4):
    commits after it are ``new``, and a branch deleted after it (a 404 comparing) is
    released. One made again from the default branch after it has nothing new (#5317)."""
    # In order: the first key found in a call answers it.
    gh = Gh(
        {
            "--jq {default: .default_branch}": (0, b'{"default": "master"}', b""),
            "repos/o/released/pulls": merged_release("o/released", "C" * 40),
            "repos/o/released/compare": (0, b"0\n", b""),
            "repos/o/new/pulls": merged_release("o/new", "c" * 40),
            "repos/o/new/compare/": (0, b"3\n", b""),
            "repos/o/again/pulls": merged_release("o/again", "e" * 40),
            "repos/o/again/compare/" + "e" * 40: (0, b"71\n", b""),
            "repos/o/again/compare/": (0, b"0\n", b""),
            "repos/o/gone/pulls": merged_release("o/gone", "d" * 40),
            "repos/o/gone/compare": (1, b"", b"HTTP 404: Not Found"),
            "/pulls": rows(),
            "repos/o/ahead/compare": (0, b"2\n", b""),
            "compare/": (0, b"0\n", b""),
        }
    )
    plan = await press.plan(
        press.ReleaseGitHub(gh),
        7,
        ["o/released", "o/new", "o/again", "o/gone", "o/ahead", "o/even"],
    )
    assert not plan.problem
    assert [(repo.repository, repo.state) for repo in plan.repositories] == [
        ("o/released", "released"),
        ("o/new", "new"),
        ("o/again", "released"),
        ("o/gone", "released"),
        ("o/ahead", "ahead"),
        ("o/even", "even"),
    ]
    assert plan.new == ("o/new",) and plan.under_way


async def test_unfinished_names_the_parts_open_into_the_epic_branch():
    gh = Gh({"base=epic%2F7": rows(30)})
    found = await press.unfinished(press.ReleaseGitHub(gh), 7, ["o/code"])
    assert found == (["pull request o/code#30 into epic/7"], "")
    found, why = await press.unfinished(press.ReleaseGitHub(Gh({})), 7, ["o/code"])
    assert found == [] and "could not be read" in why


async def test_sub_issues_name_each_with_its_state():
    out = (
        b'{"state":"open","state_reason":"reopened",'
        b'"url":"https://github.com/eerovil/agentdeck/issues/8","labels":[]}\n'
        b'{"state":"closed","state_reason":"completed",'
        b'"url":"https://github.com/o/code/issues/9","labels":["agent","after-release"]}\n'
    )
    read = press.ReleaseGitHub(Gh({"sub_issues": (0, out, b"")}))
    assert await read.sub_issues(REPO, 7) == (
        [(f"{REPO}#8", True, True, False), ("o/code#9", False, False, True)],
        "",
    )
    assert (await press.ReleaseGitHub(Gh({"sub_issues": (0, b"{}", b"")})).sub_issues(REPO, 7))[1]
    read = press.ReleaseGitHub(Gh({"sub_issues": (1, b"", b"HTTP 502: Bad Gateway")}))
    issues, why = await read.sub_issues(REPO, 7)
    assert issues is None and "502" in why


async def test_the_last_reopen_is_read_or_said_unread():
    for out, at in ((b'{"at":"1970-01-01T00:01:00Z"}', 60.0), (b'{"at":null}', None)):
        read, why = await press.ReleaseGitHub(Gh({"graphql": (0, out, b"")})).reopened_at("o/c#8")
        assert read == at and bool(why) is (at is None)


def merged_from(head, commit, base):
    return rows({"head": head, "commit": commit, "base": base})


async def test_lands_follows_a_stacked_part_through_a_squash():
    """A part's merge is in the epic's branch when its commit can be reached from there, or
    when the branch it went into was itself merged there, squashed or not (#5269)."""
    stacked = {
        "compare/epic%2F7...c1": (0, b"1\n", b""),
        "head=o%3Aone": merged_from("h1", "s1", "epic/7"),
        "compare/h1...c1": (0, b"0\n", b""),
        "compare/epic%2F7...s1": (0, b"0\n", b""),
    }

    async def lands(answers, commit="c1", base="one"):
        github = press.ReleaseGitHub(Gh(answers))
        return await press.lands(github, "o/code", commit, base, "epic/7")

    assert await lands(stacked) == (True, "")
    assert await lands({"compare/epic%2F7...c1": (0, b"0\n", b"")}, base="epic/7") == (True, "")
    assert await lands({"compare/epic%2F7...c1": (0, b"1\n", b"")}, base="epic/7") == (False, "")
    # The branch it went into has not merged, or merged before this part's commit came.
    assert await lands({**stacked, "head=o%3Aone": rows()}) == (False, "")
    assert await lands({**stacked, "compare/h1...c1": (0, b"1\n", b"")}) == (False, "")
    # Nothing unread is taken for an answer, nor a commit GitHub no longer has.
    for failing in stacked:
        answers = {**stacked, failing: (1, b"", b"HTTP 502: Bad Gateway")}
        carried, why = await lands(answers)
        assert not carried and "could not be read" in why, failing
    assert "could not be read" in (await lands({}, commit=""))[1]
    assert await lands({}, base="epic/7") == (False, ""), "no epic branch there yet"
    # A stack deeper than is followed is not told it came too late.
    endless = {**stacked, "head=o%3Aone": merged_from("h1", "c1", "one")}
    assert "branches deep" in (await lands(endless))[1]
    github = press.ReleaseGitHub(Gh({}))
    assert "no such commit" in (await press.lands(github, "o/code", "c1", "epic/7", "h9"))[1]
