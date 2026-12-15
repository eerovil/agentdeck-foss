"""One Release press releases a whole epic (#5261): what it reads and writes on GitHub.

The deck opens the release pull requests itself once the epic's parts are all in (#5269), so
they are reviewed before the press; the press opens only what is still missing.

An epic labelled ``epic-branch`` gathers its parts on ``epic/<n>`` in each of its code
repositories (#5237, #5250). Its owner says "release" once, by the Work page's Release button
or to the deck chat, and every code repository where ``epic/<n>`` is ahead of the default
branch gets its release pull request (``epic/<n>`` → default branch, squashed and reviewed
lightly by #5239). They are registered as the epic Work's pull requests and merge as any
Work's do, one after another once every one is ready; this module only reads GitHub and opens
pull requests for the press:

* ``unfinished``: an open pull request into ``epic/<n>`` in any of its code repositories
  refuses the press: the release would leave it out. Once one repository's release merged it
  holds nothing, as the others must follow, and its agent is told it came late. Whether
  each sub-issue's own pull requests are in is read by the release service with ``lands``
  (#5269).
* ``plan``: per code repository, released (a release of it merged, and ``epic/<n>`` has
  nothing after it that the default branch lacks), ahead (it joins), even (nothing to
  release), or new changes after its release merged (left out: a squash release cannot hold
  them cleanly).
* ``open_release``: the open release pull request found first, else opened; GitHub's "a pull
  request already exists" answer is read as found, so two presses open one.

Every read that fails says so: a press is refused with the reason, never guessed past.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import NamedTuple
from urllib.parse import quote

from . import epic_branch

log = logging.getLogger(__name__)

#: How many merged branches ``lands`` follows from a part's base up to its epic's branch.
STACK_STEPS = 5

Gh = Callable[[Sequence[str], str], Awaitable[tuple[int, bytes, bytes]]]


def _why(code: int, err: bytes) -> str:
    return err.decode(errors="replace").strip()[:200] or f"gh exited {code}"


def _owner(repository: str) -> str:
    return repository.partition("/")[0]


class SubIssue(NamedTuple):
    """One part of an epic, as GitHub lists it now."""

    ref: str  # owner/repo#n
    is_open: bool
    reopened: bool = False
    #: It has no work before the release (``epic_branch.AFTER_LABEL``, #5304).
    after_release: bool = False


@dataclass(frozen=True)
class RepoPlan:
    """One code repository's part in a release."""

    repository: str
    default: str = ""
    #: ``ahead`` (joins the release), ``released`` (its release merged, nothing after it),
    #: ``even`` (nothing to release), ``new`` (commits after its merged release).
    state: str = ""


@dataclass(frozen=True)
class Plan:
    repositories: tuple[RepoPlan, ...] = ()
    problem: str = ""

    @property
    def ahead(self) -> tuple[RepoPlan, ...]:
        return tuple(repo for repo in self.repositories if repo.state == "ahead")

    @property
    def released(self) -> tuple[RepoPlan, ...]:
        return tuple(repo for repo in self.repositories if repo.state == "released")

    @property
    def new(self) -> tuple[str, ...]:
        return tuple(repo.repository for repo in self.repositories if repo.state == "new")

    @property
    def under_way(self) -> bool:
        """One repository's release has merged, so the others must follow (#5269)."""
        return bool(self.released or self.new)


@dataclass
class ReleaseGitHub:
    """The GitHub reads and writes of a release; ``gh`` is ``epic_branch._call``'s shape."""

    gh: Gh = field(default=epic_branch._call)

    async def _json(self, argv: Sequence[str], repository: str) -> tuple[object, str]:
        code, out, err = await self.gh(argv, repository)
        if code != 0:
            return None, _why(code, err)
        try:
            return json.loads(out or b"null"), ""
        except ValueError:
            return None, "GitHub's answer was not JSON"

    async def default_branch(self, repository: str) -> tuple[str, str]:
        found, why = await self._json(
            ["api", f"repos/{repository}", "--jq", "{default: .default_branch}"], repository
        )
        default = found.get("default") if isinstance(found, dict) else None
        if why or not isinstance(default, str) or not default:
            return "", why or f"the default branch of {repository} could not be read"
        return default, ""

    async def ahead_by(self, repository: str, base: str, head: str) -> tuple[int | None, str]:
        """Commits ``head`` has that ``base`` lacks; ``(None, "")`` when ``head`` is no
        branch or commit there (a 404), ``(None, why)`` unread."""
        code, out, err = await self.gh(
            [
                "api",
                f"repos/{repository}/compare/{quote(base, safe='')}...{quote(head, safe='')}",
                "--jq",
                ".ahead_by",
            ],
            repository,
        )
        if code != 0:
            return None, "" if epic_branch._not_found(err) else _why(code, err)
        text = out.decode().strip()
        return (int(text), "") if text.isdigit() else (None, "GitHub's compare was not a number")

    async def _pulls(self, repository: str, query: str, jq: str) -> tuple[list[object] | None, str]:
        code, out, err = await self.gh(
            ["api", "--paginate", f"repos/{repository}/pulls?{query}&per_page=100", "--jq", jq],
            repository,
        )
        if code != 0:
            return None, _why(code, err)
        rows: list[object] = []
        for line in out.decode().splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    return None, "GitHub's answer was not JSON"
        return rows, ""

    async def open_into(self, repository: str, branch: str) -> tuple[list[str] | None, str]:
        """The open pull requests whose base is ``branch``, as ``owner/repo#n``."""
        rows, why = await self._pulls(
            repository, f"state=open&base={quote(branch, safe='')}", ".[] | .number"
        )
        if rows is None:
            return None, why
        return [f"{repository}#{row}" for row in rows if isinstance(row, int)], ""

    async def _release_pulls(
        self, repository: str, number: int, default: str, state: str
    ) -> tuple[list[dict] | None, str]:
        head = f"{_owner(repository)}:{epic_branch.branch_name(number)}"
        rows, why = await self._pulls(
            repository,
            f"state={state}&head={quote(head, safe='')}&base={quote(default, safe='')}",
            ".[] | {number, draft, merged_at, sha: .head.sha, head: .head.ref,"
            " head_repo: .head.repo.full_name}",
        )
        if rows is None:
            return None, why
        branch = epic_branch.branch_name(number)
        return [
            row
            for row in rows
            if isinstance(row, dict)
            and row.get("head") == branch
            and str(row.get("head_repo") or "").lower() == repository.lower()
        ], ""

    async def merged_release(self, repository: str, number: int, default: str) -> tuple[str, str]:
        """The head of the newest merged release of ``epic/<number>`` here, "" for none."""
        _ref, head, why = await self.merged_release_pull(repository, number, default)
        return head, why

    async def merged_release_pull(
        self, repository: str, number: int, default: str
    ) -> tuple[str, str, str]:
        """``merged_release`` with its pull request: ``(owner/repo#n, head, why)``."""
        rows, why = await self._release_pulls(repository, number, default, "closed")
        if rows is None:
            return "", "", why
        merged = [row for row in rows if row.get("merged_at")]
        if not merged:
            return "", "", ""
        newest = max(merged, key=lambda row: str(row.get("merged_at")))
        ref = f"{repository}#{newest['number']}".lower()
        return ref, str(newest.get("sha") or "").lower(), ""

    async def merged_from(self, repository: str, branch: str) -> tuple[list[dict] | None, str]:
        """The merged pull requests whose head was ``branch`` here: ``head`` and ``commit``
        (its merge's) as shas, and ``base``, the branch each merged into."""
        head = f"{_owner(repository)}:{branch}"
        rows, why = await self._pulls(
            repository,
            f"state=closed&head={quote(head, safe='')}",
            ".[] | select(.merged_at) | {head: .head.sha, commit: .merge_commit_sha,"
            " base: .base.ref}",
        )
        if rows is None:
            return None, why
        return [row for row in rows if isinstance(row, dict)], ""

    async def open_release(
        self, repository: str, number: int, default: str, epic: str
    ) -> tuple[str, str]:
        """The open release pull request of ``epic/<number>`` here, opened when none is."""
        rows, why = await self._release_pulls(repository, number, default, "open")
        if rows is None:
            return "", why
        if rows:
            return f"{repository}#{rows[0]['number']}".lower(), ""
        branch = epic_branch.branch_name(number)
        found, why = await self._json(
            [
                "api",
                "-X",
                "POST",
                f"repos/{repository}/pulls",
                "-f",
                f"title=Release {epic}: {branch} into {default}",
                "-f",
                f"head={branch}",
                "-f",
                f"base={default}",
                "-f",
                f"body=Refs {epic}\n\nThe epic's release, opened by AgentDeck."
                " It squash-merges into the default branch once Release is pressed and every"
                " release pull request of the epic is reviewed and green.",
                "--jq",
                "{number}",
            ],
            repository,
        )
        made = found.get("number") if isinstance(found, dict) else None
        if isinstance(made, int):
            log.info("epic release: opened %s#%s for %s", repository, made, epic)
            return f"{repository}#{made}".lower(), ""
        if "already exists" in why:
            # Another press opened it a moment earlier: the same pull request.
            rows, again = await self._release_pulls(repository, number, default, "open")
            if rows:
                return f"{repository}#{rows[0]['number']}".lower(), ""
            why = again or why
        return "", why or "GitHub's answer named no pull request"

    async def not_open_epic(self, repository: str, number: int) -> str:
        """Why the deck may not open the epic's release by itself, or "": read live, since the
        epic can be closed or lose its label after the sweep listed it (#5269 review)."""
        found, why = await self._json(
            [
                "api",
                f"repos/{repository}/issues/{number}",
                "--jq",
                "{state, labels: [.labels[].name]}",
            ],
            repository,
        )
        labels = found.get("labels") if isinstance(found, dict) else None
        if why or not isinstance(labels, list):
            return f"the epic could not be read ({why or 'no labels in the answer'})"
        if found.get("state") != "open":
            return "the epic is not open"
        if epic_branch.LABEL not in labels:
            return f"the epic has no `{epic_branch.LABEL}` label"
        return ""

    async def sub_issues(
        self, repository: str, number: int
    ) -> tuple[list[SubIssue] | None, str]:
        """Every sub-issue of the epic."""
        code, out, err = await self.gh(
            [
                "api",
                "--paginate",
                f"repos/{repository}/issues/{number}/sub_issues?per_page=100",
                "--jq",
                ".[] | {state, state_reason, url: .html_url, labels: [.labels[].name]} | tojson",
            ],
            repository,
        )
        if code != 0:
            return None, _why(code, err)
        found = []
        for line in filter(None, map(str.strip, out.decode().splitlines())):
            try:
                row = json.loads(line)
                parts = str(row["url"]).rstrip("/").split("/")
                labels = {str(name).casefold() for name in row["labels"]}
            except (ValueError, TypeError, KeyError):
                return None, "GitHub's answer was no list of issues"
            if len(parts) < 4 or not parts[-1].isdigit():
                return None, "GitHub's answer named no issue"
            found.append(
                SubIssue(
                    f"{parts[-4]}/{parts[-3]}#{parts[-1]}",
                    row.get("state") == "open",
                    row.get("state_reason") == "reopened",
                    epic_branch.AFTER_LABEL in labels,
                )
            )
        return found, ""

    async def reopened_at(self, issue: str) -> tuple[float | None, str]:
        """When ``issue`` (``owner/repo#n``) was last reopened, as epoch seconds, and why that
        could not be read (#5304)."""
        repository, _, number = issue.rpartition("#")
        owner, _, name = repository.partition("/")
        found, why = await self._json(
            [
                "api",
                "graphql",
                "-f",
                "query=query($owner: String!, $name: String!, $number: Int!) {"
                " repository(owner: $owner, name: $name) { issue(number: $number) {"
                " timelineItems(last: 1, itemTypes: [REOPENED_EVENT]) {"
                " nodes { ... on ReopenedEvent { createdAt } } } } } }",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={number}",
                "--jq",
                "{at: .data.repository.issue.timelineItems.nodes[0].createdAt}",
            ],
            repository,
        )
        if why:
            return None, why
        try:
            return datetime.fromisoformat(str(found["at"])).timestamp(), ""
        except (ValueError, TypeError, KeyError):
            return None, "GitHub named no time"

    async def owner_problem(
        self, repository: str, number: int, epic: str, trackers: tuple[str, ...]
    ) -> str:
        layout = epic_branch.Layout(trackers={repository.lower(): trackers})
        return await epic_branch._owner_problem(repository, number, epic, layout)


async def owner_problem(
    github: ReleaseGitHub,
    epic: str,
    number: int,
    repositories: Iterable[str],
    trackers: Mapping[str, Iterable[str]] | None,
) -> str:
    """ "" when ``epic`` alone owns ``epic/<number>`` in every one of ``repositories``, else
    why not; an unread owner is a "why" too. The same check an epic start makes (#5250)."""
    for repository in repositories:
        why = await github.owner_problem(
            repository, number, epic, tuple((trackers or {}).get(repository.lower(), ()))
        )
        if why:
            return why
    return ""


async def lands(
    github: ReleaseGitHub, repository: str, commit: str, base: str, target: str
) -> tuple[bool, str]:
    """Whether a merge is in ``target``, the tip of ``epic/<n>`` or a merged release's head;
    ``(in, why)`` with ``why`` set when it could not be read (#5269).

    It is in when its ``commit`` can be reached from ``target``. A stacked part's ``base`` is
    another part's branch, and that one may have been squashed on its way: then it is in when
    ``base`` was the head of a merged pull request that holds the commit and is itself in."""
    for _step in range(STACK_STEPS + 1):
        if not commit:
            return False, f"a merge commit into {base} in {repository} could not be read"
        missing, why = await github.ahead_by(repository, target, commit)
        if missing is None and not why and epic_branch.epic_number(target) is None:
            why = "no such commit"  # a 404 on a release's head proves nothing
        if why:
            return False, f"how {target} in {repository} compares could not be read ({why})"
        if missing == 0:
            return True, ""
        if epic_branch.epic_number(base) is not None:
            return False, ""
        rows, why = await github.merged_from(repository, base)
        if rows is None:
            return False, f"the merges of {base} in {repository} could not be read ({why})"
        for row in rows:
            missing, why = await github.ahead_by(repository, str(row.get("head") or ""), commit)
            if missing is None:
                why = why or "no such commit"
                return False, f"how {base} in {repository} compares could not be read ({why})"
            if missing == 0:
                commit, base = str(row.get("commit") or ""), str(row.get("base") or "")
                break
        else:
            return False, ""
    return False, f"{base} in {repository} is stacked more than {STACK_STEPS} branches deep"


async def unfinished(
    github: ReleaseGitHub, number: int, repositories: Iterable[str]
) -> tuple[list[str], str]:
    """The open pull requests into ``epic/<number>``; ``(found, why)`` with ``why`` set when
    one repository could not be read."""
    found: list[str] = []
    branch = epic_branch.branch_name(number)
    for code in repositories:
        pulls, why = await github.open_into(code, branch)
        if pulls is None:
            return [], f"the pull requests into {branch} in {code} could not be read ({why})"
        found.extend(f"pull request {pull} into {branch}" for pull in pulls)
    return found, ""


async def plan(
    github: ReleaseGitHub,
    number: int,
    repositories: Iterable[str],
) -> Plan:
    """Each code repository's part in the release of ``epic/<number>``.

    A repository's merged release is found on GitHub, by its merged pull request from
    ``epic/<number>`` into the default branch. A squash merge leaves the epic's own commits
    ahead of the default branch, so "ahead" alone would open a second release of an already
    released repository: one with commits after its merged head is ``new`` and never joins
    again. A branch deleted after its release reads as released, and so does one made again
    from the default branch by a later part's start (#5317): the commits it has after the
    release are all the default branch's own."""
    branch = epic_branch.branch_name(number)
    found: list[RepoPlan] = []
    for repository in dict.fromkeys(repositories):
        default, why = await github.default_branch(repository)
        if why:
            return Plan(problem=why)
        head, why = await github.merged_release(repository, number, default)
        if why:
            return Plan(
                problem=f"the releases of {branch} in {repository} could not be read ({why})"
            )
        if head:
            after, why = await github.ahead_by(repository, head, branch)
            if after and not why:
                after, why = await github.ahead_by(repository, default, branch)
            if why:
                return Plan(problem=f"{branch} in {repository} could not be compared ({why})")
            state = "new" if after else "released"
        else:
            ahead, why = await github.ahead_by(repository, default, branch)
            if why:
                return Plan(problem=f"{branch} in {repository} could not be compared ({why})")
            state = "ahead" if ahead else "even"
        found.append(RepoPlan(repository, default, state))
    return Plan(tuple(found))
