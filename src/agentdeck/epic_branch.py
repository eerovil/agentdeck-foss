"""The branch an epic's parts start from and merge into, when the epic opts in (#5237).

An epic labelled ``epic-branch`` gathers its parts on ``epic/<epic number>`` instead of the
default branch, so the whole epic can run on staging from one branch and reach the default
branch in one release (#5236). A Work whose issue is a sub-issue of such an epic in the same
repository starts its worktree from ``origin/epic/<n>``, and its brief names that branch as the
base of its pull request. Every other Work starts from the default branch as before.

The deck makes the branch from the default branch's tip the first time a part starts, so the
label alone is the opt-in. Two parts starting at once both try; GitHub keeps the first and
answers the second "already exists", which counts as made.

A pull request into an epic branch is reviewed as one step of the epic (#5243): its reviewer
is handed the epic and its parts, read here through the same parent read (``epic_part``).

An epic whose issues live in a repository that holds no code (a tracker) gathers its parts on
``epic/<n>`` in each code repository its project names (#5250, ``Layout``): the part's own
worktree stays on the tracker's default branch, and its brief names the branch as the base in
each code repository. One name, ``epic/<n>``, in every one of them, so CI pairs them. Who owns
``epic/<n>`` in a code repository is one rule (``_owner_problem``): of that repository's own
#n and #n in each of its project's trackers, exactly one may be an opted-in epic; two are a
conflict, and neither uses the branch. A Work start and a part's review both decide by it.

An epic may also gather parts in another project's code repository of the same GitHub owner,
which its text names on a line ``Epic code: owner/repo`` (#6434, ``_named_code``). The owner rule
then counts #n in every managed repository of that owner whose epic names the repository, so the
repository's own epic sees the claim as well. Limit: ``epic_preview`` builds no preview there.

Read live at the start, never from the cache: a part is linked and started within seconds,
before any cached parent would show it. A read that fails is said in the brief, never
guessed as "no epic": the brief tells the agent to say so and stop, so a part cannot quietly
target the default branch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from . import gh_cli

log = logging.getLogger(__name__)

#: The label on an epic issue that gives its parts their own branch.
LABEL = "epic-branch"
#: The label of a sub-issue with no work before the epic's release (#5304), a go-live step say:
#: the release does not wait for a pull request of it.
AFTER_LABEL = "after-release"
GH_TIMEOUT_S = 15.0
_CODE_LINE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?\**Epic code:(.+)$", re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class Layout:
    """Which repositories hold a project's code (#5250, ``poller_ops.work_epic_layout``).

    ``code`` maps each lowercased tracker (an issue repository with no code) to the code
    repositories its parts' epic branch goes in; ``trackers`` maps each lowercased code
    repository to its project's trackers. A repository in neither is its own code, as before."""

    code: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    trackers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


NO_LAYOUT = Layout()


@dataclass(frozen=True)
class EpicBase:
    """What a Work start knows about its issue's epic branch.

    ``branch`` is the epic branch the Work targets, "" when it has none or that could not be
    read; ``epic`` the epic as ``owner/repo#n`` when one opted in (with no ``branch``: it is in
    another repository); ``repositories`` the code repositories the branch is in when they are
    not the issue's own (#5250); ``problem`` why the deck could not read the parent or make the
    branch, for the brief; ``parent`` the issue's parent as ``owner/repo#n``, whether or not it
    opted in (#5594)."""

    branch: str = ""
    epic: str = ""
    problem: str = ""
    repositories: tuple[str, ...] = ()
    parent: str = ""

    @property
    def start(self) -> str:
        """The branch the worktree starts from instead of the default one, or "": none for a
        part whose code is in other repositories, where its own worktree holds no code."""
        return "" if self.problem or self.repositories else self.branch

    def as_dict(self) -> dict:
        return {
            "branch": self.branch,
            "epic": self.epic,
            "problem": self.problem,
            "repositories": list(self.repositories),
        }


NONE = EpicBase()


def branch_name(number: int) -> str:
    return f"epic/{number}"


async def _gh(argv: Sequence[str], repository: str) -> tuple[int, bytes, bytes]:
    gh = shutil.which("gh")
    if gh is None:
        return 1, b"", b"gh is not available"
    return await gh_cli.run_once([gh, *argv], timeout=GH_TIMEOUT_S, repo=repository)


def _not_found(err: bytes) -> bool:
    return b"HTTP 404" in err or b"Not Found" in err


async def _call(argv: Sequence[str], repository: str) -> tuple[int, bytes, bytes]:
    try:
        return await _gh(argv, repository)
    except Exception as exc:  # noqa: BLE001 - said in the brief, never a lost start
        return 1, b"", f"{type(exc).__name__}: {exc}".encode()


async def _parent(repository: str, number: int, *, itself: bool = False) -> tuple[dict | None, str]:
    """``(parent, "")``, ``(None, "")`` when the issue has no parent, ``(None, why)`` unread;
    ``itself`` reads the issue instead, the same shape."""
    path = f"repos/{repository}/issues/{number}" + ("" if itself else "/parent")
    code, out, err = await _call(["api", path], repository)
    if code != 0:
        if _not_found(err):
            return None, ""
        return None, err.decode(errors="replace").strip()[:200] or f"gh exited {code}"
    try:
        found = json.loads(out or b"null")
    except ValueError:
        return None, "GitHub's answer was not JSON"
    return (found, "") if isinstance(found, dict) else (None, "GitHub's answer was not an issue")


def _opted_in(parent: dict) -> bool:
    labels = parent.get("labels") or ()
    names = {str(label.get("name") if isinstance(label, dict) else label) for label in labels}
    return LABEL in names


def _named_code(epic: dict) -> frozenset[str]:
    """The lowercased repositories the epic's ``Epic code:`` lines name (#6434)."""
    words = " ".join(_CODE_LINE.findall(str(epic.get("body") or ""))).lower()
    return frozenset(
        word.strip("`*.;").removeprefix("https://github.com/")
        for word in re.split(r"[\s,]+", words)
    )


def _parent_ref(parent: dict, fallback: str) -> str:
    url = str(parent.get("repository_url") or "")
    owner_repo = "/".join(url.rstrip("/").split("/")[-2:]) if url else fallback
    return f"{owner_repo}#{parent.get('number')}"


async def _ensure_branch(repository: str, branch: str) -> str:
    """Make ``branch`` from the default branch's tip unless it exists; "" or why not."""
    code, out, err = await _call(
        ["api", f"repos/{repository}/git/ref/heads/{branch}", "--jq", ".ref"], repository
    )
    if code == 0 and out.decode().strip() == f"refs/heads/{branch}":
        return ""
    # Only the exact ref counts: an answer naming another one is not this branch.
    if code != 0 and not _not_found(err):
        return err.decode(errors="replace").strip()[:200] or f"gh exited {code}"
    code, out, err = await _call(
        ["api", f"repos/{repository}", "--jq", ".default_branch"], repository
    )
    default = out.decode().strip() if code == 0 else ""
    if not default:
        return "the default branch could not be read"
    code, out, err = await _call(
        ["api", f"repos/{repository}/git/ref/heads/{default}", "--jq", ".object.sha"],
        repository,
    )
    sha = out.decode().strip() if code == 0 else ""
    if not sha:
        return f"the tip of {default} could not be read"
    code, _out, err = await _call(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repository}/git/refs",
            "-f",
            f"ref=refs/heads/{branch}",
            "-f",
            f"sha={sha}",
        ],
        repository,
    )
    if code == 0 or b"already exists" in err:
        # Another part's start made it first: the same branch, from the same place.
        if code == 0:
            log.info("epic branch: made %s in %s at %s", branch, repository, sha)
        return ""
    return err.decode(errors="replace").strip()[:200] or f"gh exited {code}"


async def _opted_in_issue(
    repository: str, number: int, *, strict: bool = False
) -> tuple[bool, str]:
    """Whether ``repository#number`` is an epic labelled ``LABEL``: ``(found, "")``, or
    ``(False, why)`` when it could not be read. A missing issue is no epic. GitHub answers 404
    for issues this credential cannot read too, so ``strict`` (a merge with no press, #5266
    review) counts a 404 as missing only once the repository's issue list reads as a list (its
    metadata reading proves nothing about issues), and any label answer that is not a list,
    empty included, as unread."""
    code, out, err = await _call(
        ["api", f"repos/{repository}/issues/{number}", "--jq", "[.labels[].name]"], repository
    )
    if code != 0:
        if not _not_found(err):
            return False, err.decode(errors="replace").strip()[:200] or f"gh exited {code}"
        if not strict:
            return False, ""
        code, out, err = await _call(
            ["api", f"repos/{repository}/issues?per_page=1&state=all", "--jq", "type"],
            repository,
        )
        if code != 0 or out.strip() != b"array":
            return False, f"{repository}'s issues do not read ({_short(err) or code})"
        return False, ""
    if strict and not out.strip():
        return False, "its labels were not a list"
    try:
        names = json.loads(out or b"[]")
    except ValueError:
        return False, "GitHub's answer was not JSON"
    if strict and not isinstance(names, list):
        return False, "its labels were not a list"
    return isinstance(names, list) and LABEL in names, ""


async def _outside_claim(
    repository: str, number: int, code_repository: str, *, strict: bool
) -> tuple[bool, str]:
    """Whether ``repository#number``, in another project, is an opted-in epic whose text names
    ``code_repository`` (#6434): ``(claims, "")``, or ``(False, why)`` when unread."""
    found, unread = await _opted_in_issue(repository, number, strict=strict)
    if unread or not found:
        return False, unread
    issue, unread = await _parent(repository, number, itself=True)
    if issue is None:
        return False, unread or "its text could not be read"
    return code_repository.lower() in _named_code(issue), ""


def _short(err: bytes) -> str:
    return err.decode(errors="replace").strip()[:200]


async def _owner_problem(
    code_repository: str, number: int, epic: str, layout: Layout, *, strict: bool = False
) -> str:
    """ "" when ``epic`` alone owns ``epic/<number>`` in ``code_repository``, else why not.

    The candidates are ``code_repository#number`` and ``#number`` in each tracker of its
    project; a candidate counts when it is labelled ``LABEL`` (``epic`` itself is, as its
    parent read showed). Exactly one, and it ``epic``: two epics never share a branch, and a
    branch a start finds already made is taken only after this check (#5250 design). The rule
    is the same from either side: a repository's own epic reads its project's trackers too,
    so a tracker's epic that made the branch first is never taken over by a later opt-in.
    #number in every other managed repository of the same GitHub owner is a candidate too, when
    its text names ``code_repository`` (#6434)."""
    trackers = layout.trackers.get(code_repository.lower(), ())
    candidates: dict[str, str] = {}
    for repository in (code_repository, *trackers):
        # One repository that two projects spell differently is one candidate (#5261).
        candidates.setdefault(repository.lower(), repository)
    owners: list[str] = []
    for repository in candidates.values():
        candidate = f"{repository}#{number}"
        if candidate.lower() == epic.lower():
            owners.append(epic)
            continue
        found, unread = await _opted_in_issue(repository, number, strict=strict)
        if unread:
            return f"{candidate} could not be read ({unread})"
        if found:
            owners.append(candidate)
    account = code_repository.partition("/")[0].lower()
    outside = sorted(
        repository
        for repository in {*layout.code, *layout.trackers} - candidates.keys()
        if repository.partition("/")[0] == account
    )
    if epic.rpartition("#")[0].lower() in outside:
        outside.remove(epic.rpartition("#")[0].lower())
        owners.append(epic)
    claims = await asyncio.gather(
        *(_outside_claim(other, number, code_repository, strict=strict) for other in outside)
    )
    for repository, (claimed, unread) in zip(outside, claims, strict=True):
        if unread:
            return f"{repository}#{number} could not be read ({unread})"
        if claimed:
            owners.append(f"{repository}#{number}")
    if [owner.lower() for owner in owners] == [epic.lower()]:
        return ""
    others = [owner for owner in owners if owner.lower() != epic.lower()]
    if others:
        return (
            f"`{branch_name(number)}` in {code_repository} is claimed by {', '.join(others)}"
            f" as well as {epic}; two epics never share a branch"
        )
    return (
        f"{code_repository} is not a code repository of {epic}'s project, nor of another"
        " managed project of the same GitHub owner"
    )


async def owner_problem(code_repository: str, number: int, epic: str, layout: Layout) -> str:
    """``_owner_problem`` for another module: the preview rebuilder decides by it too (#5259)."""
    return await _owner_problem(code_repository, number, epic, layout)


async def call_gh(argv: Sequence[str], repository: str) -> tuple[int, bytes, bytes]:
    """One ``gh`` call as the repository's owner's authority; never raises (#5259)."""
    return await _call(argv, repository)


def preview_name(number: int) -> str:
    """The branch the deck rebuilds from ``epic/<n>`` and its open parts (#5259). Not an epic
    branch to the rest of the deck: ``epic_number`` reads it as none."""
    return f"{branch_name(number)}-preview"


def _epic_of(parent: dict | None, repository: str) -> tuple[str, int | None]:
    """The opted-in epic ``parent`` is, as ``(owner/repo#n, n)``; ``n`` is None for an epic in
    another repository, and ``("", None)`` means no epic. Both a Work start and a part's review
    decide by this one rule (#5243)."""
    if parent is None or not _opted_in(parent) or not isinstance(parent.get("number"), int):
        return "", None
    epic = _parent_ref(parent, repository)
    if epic.rpartition("#")[0].lower() != repository.lower():
        return epic, None
    return epic, parent["number"]


def code_repositories(repository: str, layout: Layout) -> tuple[tuple[str, ...], bool]:
    """Where a part of ``repository`` gathers its code: ``(repositories, elsewhere)``.
    ``elsewhere`` is True for a tracker, whose epic branch goes in its project's code
    repositories (maybe none named); otherwise the issue's own repository, as before."""
    targets = layout.code.get(repository.lower())
    if targets is None:
        return (repository,), False
    return tuple(targets), True


async def _place(code_repository: str, number: int, epic: str, layout: Layout) -> str:
    """Check the owner of ``epic/<number>`` in ``code_repository``, then make it; "" or why."""
    branch = branch_name(number)
    problem = await _owner_problem(code_repository, number, epic, layout)
    if problem:
        return problem
    if problem := await _ensure_branch(code_repository, branch):
        log.warning("epic branch: %s in %s not made: %s", branch, code_repository, problem)
        return f"`{branch}` could not be made in {code_repository} ({problem})"
    return ""


async def epic_base(repository: str, number: int, layout: Layout = NO_LAYOUT) -> EpicBase:
    """The epic branch ``repository#number`` starts from and targets; never raises.

    The branch is ``epic/<n>`` in the part's own repository, and only for an epic in that same
    repository: a part of an epic elsewhere gets ``epic`` alone and starts from the default
    branch, so two same-numbered epics never share a branch (the owner's pick, #5241). A part
    in a tracker (``layout.code``) gets ``epic/<n>`` in each of its project's code
    repositories instead (#5250). Making a branch is idempotent, so a start may run this again
    after a crash, and the recheck route runs it for a Work that stopped on its problem."""
    parent, unread = await _parent(repository, number)
    if unread:
        log.warning("epic branch: the parent of %s#%s is unread: %s", repository, number, unread)
        return EpicBase(problem=f"its parent issue could not be read ({unread})")
    if parent is None:
        return NONE
    above = _parent_ref(parent, repository)
    epic, epic_number_ = _epic_of(parent, repository)
    if epic_number_ is None:
        return EpicBase(epic=epic, parent=above)
    branch = branch_name(epic_number_)
    targets, elsewhere = code_repositories(repository, layout)
    if not targets:
        return EpicBase(
            branch=branch,
            epic=epic,
            problem=f"{repository} holds no code and its project names no code checkout",
            parent=above,
        )
    found = await asyncio.gather(
        *(_place(target, epic_number_, epic, layout) for target in targets)
    )
    problems = [problem for problem in found if problem]
    if problems:
        return EpicBase(
            branch=branch,
            epic=epic,
            problem="; ".join(problems),
            repositories=targets if elsewhere else (),
            parent=above,
        )
    return EpicBase(
        branch=branch, epic=epic, repositories=targets if elsewhere else (), parent=above
    )


#: How much of the epic's own text a part's reviewer is handed (#5243); past it, a note.
EPIC_BODY_CHARS = 20_000
# One object a line: ``--paginate`` runs the filter on each page, so an epic past 100 parts is
# read whole rather than cut at the first page.
_SUB_ISSUES_JQ = ".[] | {title, state, url: .html_url}"


@dataclass(frozen=True)
class EpicPart:
    """The epic a pull request into an epic branch is one step of, for its review (#5243).

    ``epic`` is ``owner/repo#n``; ``parts`` its sub-issues as ``(url, title, state)``, empty
    when they could not be read (``parts_problem`` says why); ``problem`` why the epic itself
    could not be tied to the branch, with everything else empty."""

    epic: str = ""
    title: str = ""
    body: str = ""
    parts: tuple[tuple[str, str, str], ...] = ()
    parts_problem: str = ""
    problem: str = ""


def epic_number(branch: str) -> int | None:
    """``n`` of a branch named ``epic/<n>`` (``branch_name``), else None."""
    head, _, number = branch.partition("/")
    return int(number) if head == "epic" and number.isdigit() else None


async def _sub_issues(repository: str, number: int) -> tuple[tuple[tuple[str, str, str], ...], str]:
    code, out, err = await _call(
        ["api", "--paginate", f"repos/{repository}/issues/{number}/sub_issues?per_page=100"]
        + ["--jq", _SUB_ISSUES_JQ],
        repository,
    )
    if code != 0:
        return (), err.decode(errors="replace").strip()[:200] or f"gh exited {code}"
    try:
        found = [json.loads(line) for line in out.decode().splitlines() if line.strip()]
    except ValueError:
        return (), "GitHub's answer was not JSON"
    return tuple(
        (str(item.get("url") or ""), str(item.get("title") or ""), str(item.get("state") or ""))
        for item in found
        if isinstance(item, dict)
    ), ""


def epic_reader(poller_root: object):
    """``epic_part`` placed by the projects' code repositories under ``poller_root`` (#5250),
    as ``read_epic(repository, number, base, pull_repository)``: what the reviewer reads. A
    layout that cannot be read places it as before, in the issue's own repository."""

    async def read(repository: str, number: int, base: str, pull_repository: str) -> EpicPart:
        from .poller_ops import work_epic_layout

        try:
            layout = work_epic_layout(poller_root)
        except Exception:  # noqa: BLE001 - placed as before: the issue's own repository
            log.warning("epic branch: could not read the projects' code repositories")
            layout = NO_LAYOUT
        return await epic_part(repository, number, base, pull_repository, layout)

    return read


async def _placed(
    repository: str,
    number: int,
    base: str,
    code_repository: str,
    layout: Layout,
    *,
    strict: bool = False,
) -> tuple[str, dict | None, int | None]:
    """``(problem, parent, n)``: "" with the epic's parent issue and number when ``base`` is
    the ``epic/<n>`` of ``repository#number``'s opted-in epic and that epic alone owns it in
    ``code_repository`` (#5250); else why not, with nothing else. Read live, never raises.
    A branch numbered as the issue itself is its own: the epic's own Work builds there too, and
    the issue stands as the parent (owner, #6372)."""
    own = branch_name(number) == base
    parent, unread = await _parent(repository, number, itself=own)
    if unread:
        what = f"{repository}#{number}"
        what = what if own else f"the parent of {what}"
        return f"{what} could not be read ({unread})", None, None
    epic, epic_number_ = _epic_of(parent, repository)
    if not epic and own:
        return f"{repository}#{number} is not labelled `{LABEL}`", None, None
    if not epic:
        return f"{repository}#{number} has no parent epic labelled `{LABEL}`", None, None
    if epic_number_ is None:
        return f"its epic {epic} is in another repository", None, None
    if branch_name(epic_number_) != base:
        return f"its epic {epic} gathers its parts on another branch", None, None
    targets, _elsewhere = code_repositories(repository, layout)
    places = {target.lower() for target in targets} | _named_code(parent or {})
    if code_repository.lower() not in places:
        why = f"its epic {epic} gathers no parts in {code_repository}"
        return f"{why}: its text has no line `Epic code: {code_repository}`", None, None
    problem = await _owner_problem(code_repository, epic_number_, epic, layout, strict=strict)
    if problem:
        return problem, None, None
    return "", parent, epic_number_


async def part_problem(
    repository: str, number: int, base: str, code_repository: str, layout: Layout
) -> str:
    """Empty when a pull request of ``code_repository`` into ``base`` is a part of
    ``repository#number``'s opted-in epic, or of that epic's own Work, as ``epic_part``
    decides it, else why not (#5260).
    The rule that lets such a part merge with no person's Merge press; no sub-issue read."""
    try:
        problem, _parent_issue, _n = await _placed(
            repository, number, base, code_repository or repository, layout, strict=True
        )
    except Exception as exc:  # noqa: BLE001 - unread is no part: it waits for a press
        return f"{type(exc).__name__}: {exc}"
    return problem


def part_checker(poller_root: object):
    """``part_problem`` placed by the projects' code repositories under ``poller_root``, as
    ``check(repository, number, base, pull_repository)``. Unlike ``epic_reader`` an unreadable
    layout is no part (#5260 design review): this answer lets a merge go without a press."""

    async def check(repository: str, number: int, base: str, pull_repository: str) -> str:
        from .poller_ops import work_epic_layout

        try:
            layout = work_epic_layout(poller_root, strict=True)
        except Exception as exc:  # noqa: BLE001 - fails closed
            return f"the projects' code repositories could not be read ({exc})"
        return await part_problem(repository, number, base, pull_repository, layout)

    return check


def stack_reader(poller_root: object):
    """``read(repository, number, pull_repository)``: ``epic/<n>`` of the opted-in epic the
    issue is a part of, where ``pull_repository`` holds its code, as ``(branch, why unread)``
    (#5269): a part's pull request into another part's branch goes live with that epic."""

    async def read(repository: str, number: int, pull_repository: str) -> tuple[str, str]:
        from .poller_ops import work_epic_layout

        parent, unread = await _parent(repository, number)
        if unread:
            return "", unread
        epic, epic_number_ = _epic_of(parent, repository)
        if not epic or epic_number_ is None:
            return "", ""  # an ordinary stack: an unread project must not hold its check
        try:
            layout = work_epic_layout(poller_root, strict=True)
        except Exception as exc:  # noqa: BLE001 - unread, asked again later
            return "", f"the projects' code repositories could not be read ({exc})"
        places = {place.lower() for place in code_repositories(repository, layout)[0]}
        if pull_repository.lower() not in places:
            return "", ""
        return branch_name(epic_number_), ""

    return read


async def epic_part(
    repository: str,
    number: int,
    base: str,
    code_repository: str = "",
    layout: Layout = NO_LAYOUT,
) -> EpicPart:
    """The epic whose branch ``base`` is, read through ``repository#number``'s parent as a Work
    start reads it (``epic_base``); never raises. ``repository#number`` is the Work's issue and
    ``code_repository`` the pull request's own repository (the issue's when ""): ``base`` must
    be that epic's ``epic/<n>``, and the epic that branch's owner there (``_owner_problem``),
    or ``problem`` says it is not (#5250)."""
    code_repository = code_repository or repository
    problem, parent, epic_number_ = await _placed(repository, number, base, code_repository, layout)
    if problem or parent is None or epic_number_ is None:
        return EpicPart(problem=problem or "its epic could not be placed")
    parts, parts_problem = await _sub_issues(repository, epic_number_)
    return EpicPart(
        epic=_parent_ref(parent, repository),
        title=str(parent.get("title") or ""),
        body=str(parent.get("body") or ""),
        parts=parts,
        parts_problem=parts_problem,
    )
