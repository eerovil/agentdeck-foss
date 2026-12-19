"""An open issue no agent works on is a Work in Needs you, with Start agent (#3558).

One without its repository's ownership label, opened in the last 14 days, read from the
backlog's cached issue lists. Start agent adds the label, so the Poller or the deck starts on it
as on any labelled issue.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from test_work_actions import _Gh

from agentdeck import gh_cli
from agentdeck.issue_context import IssueBacklog, IssueContext, RepositoryIssues, RepositoryPulls
from agentdeck.poller_ops import BoardScope, BoardView
from agentdeck.work_overview import other_deck_works, unstarted_issues

NOW = datetime.now(UTC)


def _issue(number, *, labels=(), age=timedelta(days=1), state="open", assignees=()):
    return IssueContext(
        "eerovil/agentdeck", number, f"Issue {number}",
        f"https://github.com/eerovil/agentdeck/issues/{number}", state, labels=tuple(labels),
        assignees=tuple(assignees),
        created_at=(NOW - age).isoformat() if age is not None else None,
    )


def _backlog(*issues, age_s=60.0, labels=("agent",), pulls=()):
    scope = BoardScope("agentdeck", org="eerovil", ownership_labels=labels,
                       issue_repositories=("eerovil/agentdeck",))
    entry = RepositoryIssues("eerovil/agentdeck", issues, present=True, age_s=age_s)
    return IssueBacklog(
        repositories=(entry,), board=BoardView(scopes=(scope,)),
        pulls=(RepositoryPulls("eerovil/agentdeck", tuple(pulls)),),
    )


def _pull(number, branch):
    return {"repository": "eerovil/agentdeck", "number": number, "title": f"PR {number}",
            "url": f"https://github.com/eerovil/agentdeck/pull/{number}", "status": "open",
            "draft": True, "head_branch": branch, "base_branch": "master"}


def test_only_recent_open_issues_without_the_label_are_unstarted():
    backlog = _backlog(
        _issue(1),
        _issue(2, labels=["Agent"]),  # the label, in any case
        _issue(3, labels=["bug"]),
        _issue(4, age=timedelta(days=15)),  # older than the window
        _issue(5, age=None),  # a list cached before it carried createdAt
        _issue(6, labels=["scheduled"]),  # a schedule definition, open on purpose
    )
    assert sorted(ref.number for ref in unstarted_issues(backlog, now=NOW)) == [1, 3]
    # A list read too long ago to say what is still open names none.
    assert unstarted_issues(_backlog(_issue(1), age_s=7200.0), now=NOW) == {}
    # A repository with no ownership label has nothing to start one with.
    assert unstarted_issues(_backlog(_issue(1), labels=()), now=NOW) == {}
    assert unstarted_issues(None, now=NOW) == {}
    # #3731: an issue another deck works is that deck's to start: one assigned to its person,
    # and an unassigned one where that deck takes those.
    shared = _backlog(_issue(1, assignees=["Coworker"]), _issue(2), _issue(3, assignees=["me"]))
    takes = lambda repository, assignee: assignee in {"", "me"}  # noqa: E731
    assert sorted(ref.number for ref in unstarted_issues(shared, now=NOW, mine=takes)) == [2, 3]
    leaves = lambda repository, assignee: assignee == "me"  # noqa: E731
    assert sorted(ref.number for ref in unstarted_issues(shared, now=NOW, mine=leaves)) == [3]


async def test_start_here_takes_an_unstarted_issue_and_says_why_a_comment_failed(monkeypatch):
    """#3834: the one edit for each kind, and a failed comment is said, not undone."""
    from agentdeck.work_claims import take_over

    gh = _Gh((0, b"", b""))
    monkeypatch.setattr(gh_cli, "run_once", gh)
    outcome, text = await take_over("gh", "o/r", 5, assignees=(), person="me",
                                    start_label="agent", started=False)
    assert outcome == "done" and "Started o/r#5 here" in text
    assert gh.calls[0][0] == ["gh", "issue", "edit", "5", "--repo", "o/r",
                              "--add-assignee", "me", "--add-label", "agent"]
    gh = _Gh((0, b"", b""), (1, b"", b"boom"))
    monkeypatch.setattr(gh_cli, "run_once", gh)
    outcome, text = await take_over("gh", "o/r", 5, assignees=("Them", "ME", "other"),
                                    person="me", start_label="agent", started=True)
    assert outcome == "done" and "@Them's deck stops its agent" in text and "boom" in text
    # Every other assignee goes, or one left first would keep it on another deck.
    assert gh.calls[0][0][-4:] == ["--remove-assignee", "Them,other", "--add-assignee", "me"]
    gh = _Gh((1, b"", b"denied"))
    monkeypatch.setattr(gh_cli, "run_once", gh)
    outcome, _ = await take_over("gh", "o/r", 5, assignees=("them",), person="me",
                                 start_label="agent", started=True)
    assert outcome == "uncertain" and len(gh.calls) == 1


def test_other_decks_works_are_the_issues_another_deck_has():
    """#3834: what unstarted_issues leaves to another deck, listed read only."""
    leaves = lambda repository, assignee: assignee == "me"  # noqa: E731
    backlog = _backlog(
        _issue(1, labels=["agent"], assignees=["Coworker"], age=timedelta(days=40)),
        _issue(2, assignees=["coworker"]),  # not started, within the window
        _issue(3, assignees=["coworker"], age=timedelta(days=15)),  # not started, too old
        _issue(4, labels=["agent"], assignees=["me"]),  # this deck's
        _issue(5, labels=["agent"]),  # unassigned, left to the other deck
        _issue(6, labels=["agent"], assignees=["coworker"], state="closed"),
        _issue(7, labels=["scheduled"], assignees=["coworker"]),
        pulls=[_pull(90, "agent/issue-1"), _pull(91, "agent/issue-4")],
    )
    found = {item.ref.number: item for item in other_deck_works(backlog, now=NOW, mine=leaves)}
    assert sorted(found) == [1, 2, 5]
    assert found[1].started and found[1].assignee == "coworker" and found[1].pull["number"] == 90
    # Take over sends every assignee as GitHub spells it: gh removes only an exact match (#3852).
    assert found[1].assignees == ("Coworker",)
    assert not found[2].started and found[2].pull is None and found[2].start_label == "agent"
    assert found[5].assignee == ""
    # Where this deck takes unassigned issues, the unassigned one is its own.
    takes = lambda repository, assignee: assignee in {"", "me"}  # noqa: E731
    assert sorted(i.ref.number for i in other_deck_works(backlog, now=NOW, mine=takes)) == [1, 2]
    # No deck person: every issue is this deck's. A stale list names none.
    assert other_deck_works(backlog, now=NOW, mine=lambda r, a: True) == ()
    assert other_deck_works(backlog, now=NOW, mine=None) == ()
    assert other_deck_works(_backlog(_issue(1, labels=["agent"], assignees=["x"]), age_s=7200.0),
                            now=NOW, mine=leaves) == ()


def test_another_decks_status_comes_from_github_alone():
    """#3855: the first rule that holds, and a verdict counts only at the current head."""
    from dataclasses import replace

    from agentdeck.issue_marks import IssueMarks, Mark
    from agentdeck.work_facts import OutputFact, WorkFacts
    from agentdeck.work_overview import other_deck_status

    (item,) = other_deck_works(
        _backlog(_issue(1, labels=["agent", "Spec-Only"], assignees=["them"])),
        now=NOW, mine=lambda r, a: a == "me",
    )
    head = "abc1234" + "0" * 33

    def pr(*, draft=False, at=head):
        output = OutputFact("https://github.com/o/r/pull/9", "o/r", 9, "branch", "open", at,
                            draft=draft)
        return replace(item, facts=WorkFacts(outputs=(output,)))

    def key(work, **kwargs):
        return other_deck_status(work, spec_label="spec-only", **kwargs).key

    passed = Mark(5, head="abc1234", kind="passed")
    found = Mark(6, head="abc1234", url="https://x/6", kind="findings")
    assert key(replace(item, started=False)) == "unstarted"
    assert key(pr(), marks=IssueMarks(verdicts=(passed,))) == "reviewed"
    assert key(pr(), marks=IssueMarks(verdicts=(found, passed))) == "findings"
    assert key(pr(), marks=IssueMarks(verdicts=(passed, replace(found, id=4)))) == "reviewed"
    # A verdict for an older head is no verdict; neither is no mark at all.
    assert key(pr(at="f" * 40), marks=IssueMarks(verdicts=(passed,))) == "in_review"
    assert key(pr()) == "in_review"
    assert key(pr(draft=True), marks=IssueMarks(verdicts=(passed,))) == "building"
    # Two ready pull requests are judged each on its own head: a newer pass on one never
    # covers findings on the other, and Reviewed needs a pass on both.
    other = OutputFact("https://github.com/o/r/pull/8", "o/r", 8, "branch", "open", "d" * 40)
    both = replace(pr(), facts=WorkFacts(outputs=(*pr().outputs, other)))
    on_other = Mark(9, head="ddddddd", kind="findings")
    assert key(both, marks=IssueMarks(verdicts=(on_other, replace(passed, id=10)))) == "findings"
    assert key(both, marks=IssueMarks(verdicts=(passed,))) == "in_review"
    assert key(both, marks=IssueMarks(verdicts=(passed, replace(on_other, kind="passed")))) == (
        "reviewed")
    # The spec waits only while it is the issue's newest comment and the label is on.
    spec = IssueMarks(spec=Mark(8, url="https://x/8"))
    status = other_deck_status(item, marks=spec, newest_comment=8, spec_label="spec-only")
    assert status.key == "spec" and status.link == "https://x/8"
    assert key(item, marks=spec, newest_comment=9) == "working"
    assert other_deck_status(item, marks=spec, newest_comment=8, spec_label="").key == "working"
    # The open list's pull request, its row not read yet.
    listed = replace(item, pull={"url": "u", "draft": False})
    assert key(listed) == "in_review"
