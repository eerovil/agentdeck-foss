"""An epic's release pull request: squash-merged, and reviewed only where no part was (#5239).

An epic that opts into a branch merges its parts into ``epic/<n>`` (#5236). Once the whole
epic is tested, one pull request from ``epic/<n>`` to the default branch releases it. That
pull request is the *release*, and only it:

* merges with ``squash`` (owner's choice: master gets one commit), whatever the project's
  ``[policy] merge_method`` says (``merge_method``);
* gets a review note (``build_note``) that tells its reviewer which steps of the epic branch
  are already reviewed and hands over, as text, the diffs of the steps that are not.

A release is a fixed identity (``is_release``): head branch ``epic/<digits>``, head in the same
repository (a fork's branch of that name is not the epic), base the default branch. GitHub
never changes a pull request's head branch, so a part can never turn into a release.

A step of the epic branch is one commit on its first-parent line. It is *covered* only when
the diff that landed there (``git diff <first parent> <commit>``) has the same review digest
(``review_diff_digest``, which keeps file paths) as something already reviewed:

* a part merged into the epic branch (merge commit, its second parent the part's head, or the
  part's squash commit) whose standing verdict at that head is a reviewer's own pass
  (``reviewed_digest``), compared with that pass's digest. An owner's acceptance, a Ship now
  pass, and the passes the deck carries over minor, no-code or doc-only fixes do not count:
  each leaves code a reviewer never read at that head. Comparing the landed diff, not the
  part's pull request diff, catches a part that landed under other file paths (a rename on
  the epic branch) or with conflict fixes added (#5239 design notes). The digest drops line
  numbers and context, so the landed diff must also equal, hunk for hunk (lines, context and
  line numbers), the part's own diff from where it forked off the epic branch
  (``_placed_as_reviewed``, #5242 review): the same lines landing at another spot of the
  file, or a part whose head is not in the checkout, are reviewed in full.

A part the deck fast-forwarded onto the epic branch (#5260: GitHub then names the part's head
as its merge commit) leaves no merge commit: the epic branch's first-parent line runs through
the part's own commits, its own merges of the default branch included. From the newest such
part head on that line back, the epic is read as the chain of those parts' heads instead
(``_forwarded``, #5239 live check): each part is one step, from the head before it (or from
where its first-parent line left the default branch) to its own head. The step is covered
when the diff a reviewer passed at that head is the diff from the head before it, or from an
earlier point already on the default branch or under that head (the epic's start, an earlier part's
head): at the same head the tree is the one the reviewer read, and the rest of what that
point holds is master's or an earlier step's, each judged on its own. A direct push between
two parts lands inside the later part's step. A chain that does not line up is unreadable.

A merge of the default branch is reviewed in full, as the issue asks: nothing here knows that
each commit it brings was reviewed.

Every other step is reviewed in full, and the note says so of any commit it does not list.
Anything unreadable gives no note at all, and the review is a full one as before.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import review_history

log = logging.getLogger(__name__)

EPIC_BRANCH = re.compile(r"epic/([1-9][0-9]*)")
SQUASH = "squash"
#: The most first-parent steps a note walks; a longer epic is reviewed in full (assumed: each
#: step costs a few git calls, and an epic of hundreds of merges is not the case this serves).
MAX_STEPS = 300
#: The most characters of full-review diffs a note carries; past it the review is a full one.
#: Under the review chat issue's room (``chat_review.BODY_CHARS``) with the rest of its body.
MAX_DIFF_CHARS = 40_000

# The marks a carried pass keeps in its data (``work_release``: ``NO_CODE``, ``DOC_ONLY``,
# ``minor``), and the Ship now note: a pass with any of them is no review of that head's code.
#: ``by`` of the pass a person's Merge press records when nothing else reviews (#3623).
PRESS_BY = "a Merge press"
_CARRIED_MARKS = ("no-code", "doc-only", "minor")


def is_release(head_branch: str, base: str, default_branch: str, *, cross: bool) -> bool:
    """Whether a pull request is an epic's release: ``epic/<n>`` of the same repository into
    the default branch."""
    return (
        not cross
        and bool(EPIC_BRANCH.fullmatch(head_branch or ""))
        and bool(default_branch)
        and base == default_branch
    )


def merge_method(
    method: str, head_branch: str, base: str, default_branch: str, *, cross: bool
) -> str:
    """The style a pull request merges with: ``squash`` for a release, else ``method``."""
    return SQUASH if is_release(head_branch, base, default_branch, cross=cross) else method


def reviewed_digest(events: Iterable[review_history.ReviewEvent], head: str) -> str:
    """The digest a reviewer passed at ``head``, or "" when ``head``'s standing verdict is no
    reviewer's own pass of its code."""
    verdict = review_history.standing_verdict(review_history.at_head(events, head))
    if verdict is None or verdict.kind != review_history.PASS:
        return ""
    data = verdict.data or {}
    if any(data.get(mark) for mark in _CARRIED_MARKS):
        return ""
    if str(data.get("note") or "") == review_history.SHIP_NOTE:
        return ""
    if data.get("by") == PRESS_BY:  # a Merge press stands in for the reviewer; no reviewer read it
        return ""
    return str(data.get("digest") or "").lower()


@dataclass(frozen=True)
class Part:
    """A pull request merged into the epic branch."""

    ref: str  # owner/repo#n, lower case
    head: str
    merge_commit: str


@dataclass(frozen=True)
class Note:
    """A release's review note, bound to the pull request, base and head it was read at."""

    pull: str  # owner/repo#n, lower case
    base: str
    head: str
    text: str

    def fits(self, pull: str, base: str, head: str) -> bool:
        """Whether this note was read for exactly ``pull`` at ``base`` and ``head``."""
        return (
            self.pull == pull.lower()
            and self.base == base
            and bool(head)
            and self.head == head.lower()
        )

    def as_dict(self) -> dict:
        return {"pull": self.pull, "base": self.base, "head": self.head, "text": self.text}

    @classmethod
    def from_dict(cls, raw: object) -> Note | None:
        if not isinstance(raw, dict):
            return None
        fields = [raw.get(name) for name in ("pull", "base", "head", "text")]
        if not all(isinstance(value, str) and value for value in fields):
            return None
        pull, base, head, text = fields
        return cls(pull.lower(), base, head.lower(), text)


def fitting(note: Note | None, pull: str, base: str, head: str) -> str:
    """``note``'s text when it was read for ``pull`` at ``base`` and ``head``, else ""."""
    return note.text if note is not None and note.fits(pull, base, head) else ""


@dataclass(frozen=True)
class Step:
    sha: str
    parents: tuple[str, ...]
    subject: str
    covered: str = ""  # why it needs no review; "" when it is reviewed in full
    diff: str = ""  # the landed diff, for a step reviewed in full


Git = Callable[..., Awaitable[tuple[int, str]]]
# ``digest(diff_text) -> str | None``: ``poller_engine.github.review_diff_digest``.
Digest = Callable[[str], "str | None"]
# ``history(pull) -> events``: the live and kept review rows of a part.
History = Callable[[str], Sequence[review_history.ReviewEvent]]


class Unreadable(Exception):
    """Something the note needs could not be read: no note, a full review."""


async def _git(git: Git, root: Path, *args: str) -> str:
    code, out = await git(*args, cwd=root)
    if code:
        raise Unreadable(f"git {' '.join(args[:2])}: {out[:200]}")
    return out


async def _diff(git: Git, root: Path, old: str, new: str) -> str:
    # Shaped as ``gh pr diff`` prints it, whatever the checkout's config says; line endings
    # as the pass digest's own read normalised them (``review_refs``). A diff that still
    # differs only costs a full review of that step, never a wrong cover.
    text = await _git(
        git, root, "-c", "core.quotePath=false", "-c", "diff.noprefix=false",
        "-c", "diff.renameLimit=0", "diff", "--no-color", "--no-ext-diff",
        "--src-prefix=a/", "--dst-prefix=b/", "-M", old, new,
    )  # fmt: skip
    return text.replace("\r\n", "\n").replace("\r", "\n")


async def walk(
    git: Git,
    root: Path,
    *,
    base_ref: str,
    head: str,
    parts: Sequence[Part],
    history: History,
    digest: Digest,
) -> list[Step]:
    """Each first-parent step of ``base_ref..head``, newest first, classified."""
    out = await _git(
        git, root, "log", "--first-parent", f"--max-count={MAX_STEPS + 1}",
        "--format=%H %P%x09%s", f"{base_ref}..{head}",
    )  # fmt: skip
    lines = [line for line in out.splitlines() if line.strip()]
    if not lines:
        raise Unreadable("no commits between the base and the head")
    if len(lines) > MAX_STEPS:
        raise Unreadable(f"over {MAX_STEPS} steps on the epic branch")
    by_head = {part.head: part for part in parts if part.head}
    by_merge = {part.merge_commit: part for part in parts if part.merge_commit}
    forwarded = {part.head: part for part in parts if part.head and part.merge_commit == part.head}
    steps: list[Step] = []
    for line in lines:
        shas, _, subject = line.partition("\t")
        sha, *parents = shas.lower().split()
        if sha in forwarded:
            below = await _forwarded(
                git, root, base_ref, forwarded[sha], parts, history=history, digest=digest
            )
            return steps + below
        steps.append(
            await _step(git, root, sha, parents, subject, by_head, by_merge, history, digest)
        )
    return steps


async def _step(
    git: Git,
    root: Path,
    sha: str,
    parents: Sequence[str],
    subject: str,
    by_head: dict[str, Part],
    by_merge: dict[str, Part],
    history: History,
    digest: Digest,
) -> Step:
    """One commit of the epic branch, judged against its first parent."""
    if not parents:
        raise Unreadable(f"{sha[:12]} has no parent")
    landed = await _diff(git, root, parents[0], sha)
    part = _part_of(sha, list(parents), by_head, by_merge)
    covered = ""
    if part is not None and await _placed_as_reviewed(git, root, parents[0], part, landed):
        covered = _covered(part, landed, history, digest)
    return Step(sha, tuple(parents), subject.strip(), covered, "" if covered else landed)


async def _is_ancestor(git: Git, root: Path, old: str, new: str) -> bool:
    code, out = await git("merge-base", "--is-ancestor", old, new, cwd=root)
    if code not in (0, 1):
        raise Unreadable(f"git merge-base --is-ancestor: {out[:200]}")
    return code == 0


async def _under(git: Git, root: Path, old: str, new: str) -> bool:
    """``_is_ancestor``, with a commit missing from the checkout read as not under ``new``:
    a part that cannot be placed is no step of its own, and what it brought lands inside
    another step, reviewed in full."""
    try:
        return await _is_ancestor(git, root, old, new)
    except Unreadable:
        return False


async def _forwarded(
    git: Git,
    root: Path,
    base_ref: str,
    last: Part,
    parts: Sequence[Part],
    *,
    history: History,
    digest: Digest,
) -> list[Step]:
    """The steps up to ``last``, a part fast-forwarded onto the epic branch, newest first.

    Every part that landed under it is a step: a fast-forwarded one from the commit before it
    to its own head, one merged by a merge or squash commit as that commit (``_step``), with
    any commits pushed between the one before and its first parent as one step before it."""
    # Where the epic left the default branch: the first parent of the oldest commit on its
    # first-parent line. Not the merge base with today's default branch, which a part's own
    # merge of it moves past what the part's reviewer read against.
    line = await _git(git, root, "log", "--first-parent", "--format=%P", f"{base_ref}..{last.head}")
    oldest = [row.split() for row in line.splitlines() if row.strip()]
    if not oldest or not oldest[-1]:
        raise Unreadable(f"where {last.ref}'s line left {base_ref} was not read")
    start = oldest[-1][0].lower()
    landings = {last.head: last}
    for part in parts:
        landing = part.merge_commit
        if (
            landing
            and landing not in landings
            and await _under(git, root, landing, last.head)
            and not await _under(git, root, landing, start)
        ):
            landings[landing] = part
    depth = {}
    for landing in landings:
        count = await _git(git, root, "rev-list", "--count", f"{start}..{landing}")
        depth[landing] = int(count.strip() or 0)
    by_head = {part.head: part for part in parts if part.head}
    by_merge = {part.merge_commit: part for part in parts if part.merge_commit}
    # Where a part's reviewer may have read its diff from: the epic's start, any earlier step,
    # or the default branch where the part last took it in. Each is already on the default
    # branch or under ``before``, so what it holds is master's or an earlier step's.
    master = (await _git(git, root, "merge-base", base_ref, last.head)).strip().lower()
    steps: list[Step] = []
    before = start
    for landing in sorted(landings, key=lambda sha: depth[sha]):
        part = landings[landing]
        if landing != part.head:
            row = (await _git(git, root, "log", "-1", "--format=%P%x09%s", landing)).strip()
            shas, _, subject = row.partition("\t")
            parents = shas.lower().split()
            if not parents or not await _is_ancestor(git, root, before, parents[0]):
                raise Unreadable(f"{part.ref} did not land on {before[:12]}")
            if parents[0] != before:
                pushed = await _diff(git, root, before, parents[0])
                steps.append(Step(parents[0], (before,), "pushed onto the epic branch", "", pushed))
            steps.append(
                await _step(
                    git, root, landing, parents, subject, by_head, by_merge, history, digest
                )
            )
            before = landing
            continue
        # Two parts side by side, neither under the other, did not land one after the other.
        if not await _is_ancestor(git, root, before, part.head):
            raise Unreadable(f"{part.ref} did not land on {before[:12]}")
        landed = await _diff(git, root, before, part.head)
        covered = _covered(part, landed, history, digest)
        if not covered and reviewed_digest(history(part.ref), part.head):
            for read_from in dict.fromkeys([start, master, *(step.sha for step in steps)]):
                if read_from == before or not await _read_from_holds(
                    git, root, base_ref, read_from, before, part.head
                ):
                    continue
                covered = _covered(
                    part, await _diff(git, root, read_from, part.head), history, digest
                )
                if covered:
                    break
        subject = f"fast-forward to {part.ref}"
        steps.append(Step(part.head, (before,), subject, covered, "" if covered else landed))
        before = part.head
    return steps[::-1]


async def _paths(git: Git, root: Path, old: str, new: str) -> set[str]:
    out = await _git(
        git, root, "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", old, new
    )
    return {line for line in out.splitlines() if line}


async def _read_from_holds(
    git: Git, root: Path, base_ref: str, read_from: str, before: str, head: str
) -> bool:
    """Whether a reviewer's diff from ``read_from`` to ``head`` vouches for what landed from
    ``before`` to ``head``. Either only the default branch's commits lie between ``before`` and
    ``read_from``; or ``read_from`` is under ``before`` and what landed touches no file the
    epic changed between the two: a digest match from further back cannot then hide a push
    that reverts or rewrites earlier epic work (#5273 review)."""
    if not await _is_ancestor(git, root, read_from, head):
        return False
    if await _is_ancestor(git, root, before, read_from):
        return await _is_ancestor(git, root, read_from, base_ref) and await _is_ancestor(
            git, root, before, base_ref
        )
    if not await _is_ancestor(git, root, read_from, before):
        return False
    earlier = await _paths(git, root, read_from, before)
    return not earlier & await _paths(git, root, before, head)


def _part_of(
    sha: str, parents: list[str], by_head: dict[str, Part], by_merge: dict[str, Part]
) -> Part | None:
    """The part ``sha`` merged: its merge commit, or its squash commit."""
    if len(parents) == 2 and parents[1] in by_head and by_head[parents[1]].merge_commit == sha:
        return by_head[parents[1]]
    if len(parents) == 1 and sha in by_merge:
        return by_merge[sha]
    return None


async def _placed_as_reviewed(git: Git, root: Path, before: str, part: Part, landed: str) -> bool:
    """The landed diff is, hunk for hunk, the part's own diff from where it forked off the epic
    branch: same lines, same context, same line numbers (#5242 review). The digest alone keeps
    no position, so a conflict fix that put the same lines into the wrong one of two similar
    functions would match it. Anything that moved, or a part head not in the checkout, is
    reviewed in full."""
    code, fork = await git("merge-base", before, part.head, cwd=root)
    if code or not fork.strip():
        return False
    try:
        return await _diff(git, root, fork.strip(), part.head) == landed
    except Unreadable:
        return False


def _covered(part: Part, landed: str, history: History, digest: Digest) -> str:
    """Why the part's landed diff needs no review, or "" when it is reviewed in full."""
    passed = reviewed_digest(history(part.ref), part.head)
    if passed and digest(landed) == passed:
        return f"merges {part.ref}, whose diff passed review at `{part.head[:12]}`"
    return ""


def _fence(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def render(pull: str, head_branch: str, base: str, head: str, steps: Sequence[Step]) -> str:
    """The note's text: what is covered in one line each, then each other step's diff."""
    covered = [step for step in steps if step.covered]
    full = [step for step in steps if not step.covered]
    lines = [
        f"This pull request releases the epic branch `{head_branch}` into `{base}`. The deck"
        f" read the epic branch at `{head}` and checked each step on its first-parent line:"
        " a step is covered when the diff that landed there has the same review digest as a"
        ' diff a reviewer already passed. Review in full only the steps listed under "Review'
        ' in full" below, from the diffs given here, and how they fit with the rest. Read the'
        " covered steps only as background. The commits inside a covered part's merge are"
        " covered with it; every other commit of this pull request is reviewed in full. Your"
        " verdict still names this pull request's head and digest, as usual.",
        "",
        "Covered:" if covered else "Covered: none.",
    ]
    lines += [f"- `{step.sha[:12]}` {step.covered}" for step in covered]
    lines += ["", "Review in full:" if full else "Review in full: none."]
    for step in full:
        fence = _fence(step.diff)
        lines += [
            "",
            f"- `{step.sha[:12]}` ({step.subject or 'no subject'}): `git diff"
            f" {step.parents[0][:12]} {step.sha[:12]}`",
            f"{fence}diff",
            step.diff,
            fence,
        ]
    return "\n".join(lines).rstrip() + "\n"


async def build_note(
    *,
    pull: str,
    root: Path,
    git: Git,
    facts: dict,
    parts: Sequence[Part],
    history: History,
    digest: Digest,
) -> Note | None:
    """The note for the release ``pull`` from ``facts`` (``release_facts``), or None when it
    is no release or anything could not be read: its review is then a full one."""
    head_branch = str(facts.get("head_branch") or "")
    base = str(facts.get("base") or "")
    head = str(facts.get("head") or "").lower()
    if not head or not is_release(
        head_branch, base, str(facts.get("default") or ""), cross=bool(facts.get("cross", True))
    ):
        return None
    number = pull.rpartition("#")[2]
    try:
        await _git(
            git, root, "fetch", "-q", "origin",
            f"+refs/heads/{base}:refs/remotes/origin/{base}", f"pull/{number}/head",
        )  # fmt: skip
        # A squashed part's head is on no branch the checkout has; one best-effort fetch, and
        # a part still missing is reviewed in full (``_placed_as_reviewed``).
        heads = [f"pull/{p.ref.rpartition('#')[2]}/head" for p in parts if p.merge_commit]
        if heads:
            await git("fetch", "-q", "origin", *heads, cwd=root)
        found = (await _git(git, root, "rev-parse", "--verify", f"{head}^{{commit}}")).strip()
        if found.lower() != head:
            raise Unreadable(f"{head[:12]} is not in the checkout")
        steps = await walk(
            git,
            root,
            base_ref=f"refs/remotes/origin/{base}",
            head=head,
            parts=parts,
            history=history,
            digest=digest,
        )
    except Unreadable as exc:
        log.info("epic release: no review note for %s: %s", pull, exc)
        return None
    if sum(len(step.diff) for step in steps) > MAX_DIFF_CHARS:
        log.info("epic release: %s's steps to review are too large for a note", pull)
        return None
    return Note(pull.lower(), base, head, render(pull, head_branch, base, head, steps))


# --- GitHub reads ---

_GH_TIMEOUT_S = 30.0


async def _gh_json(argv: list[str], repository: str) -> object:
    import json

    from . import gh_cli

    try:
        code, out = await gh_cli.run(argv, timeout=_GH_TIMEOUT_S, repo=repository)
        return json.loads(out) if code == 0 else None
    except (OSError, TimeoutError, ValueError):
        return None


async def release_facts(repository: str, number: int) -> dict | None:
    """What ``is_release`` reads of a pull request, and its head, or None when unreadable."""
    raw = await _gh_json(
        [
            "gh", "api", f"repos/{repository}/pulls/{number}", "--jq",
            "{head: .head.sha, head_branch: .head.ref, base: .base.ref,"
            " default: .base.repo.default_branch,"
            " cross: (.head.repo.full_name != .base.repo.full_name)}",
        ],
        repository,
    )  # fmt: skip
    return raw if isinstance(raw, dict) else None


async def merged_parts(repository: str, branch: str) -> list[Part] | None:
    """The pull requests merged into ``branch``, or None when unreadable."""
    raw = await _gh_json(
        [
            "gh", "pr", "list", "--repo", repository, "--base", branch, "--state", "merged",
            "--limit", "500", "--json", "number,headRefOid,mergeCommit",
        ],
        repository,
    )  # fmt: skip
    if not isinstance(raw, list):
        return None
    parts = []
    for row in raw:
        if not isinstance(row, dict) or not isinstance(row.get("number"), int):
            continue
        commit = row.get("mergeCommit")
        parts.append(
            Part(
                f"{repository.lower()}#{row['number']}",
                str(row.get("headRefOid") or "").lower(),
                str((commit or {}).get("oid") or "").lower() if isinstance(commit, dict) else "",
            )
        )
    return parts


async def note_for(
    pull: str, *, root_of: Callable[[str, str], Awaitable[Path]], git: Git, history: History
) -> Note | None:
    """The review note of ``pull`` when it is an epic's release, else None. Never raises: a
    note that cannot be made is a full review."""
    from .poller_engine.github import review_diff_digest

    repository, _, number = pull.rpartition("#")
    if not number.isdigit():
        return None
    try:
        facts = await release_facts(repository, int(number))
        if facts is None or not is_release(
            str(facts.get("head_branch") or ""),
            str(facts.get("base") or ""),
            str(facts.get("default") or ""),
            cross=bool(facts.get("cross", True)),
        ):
            return None
        parts = await merged_parts(repository, str(facts["head_branch"]))
        if parts is None:
            log.info("epic release: %s's parts unreadable; full review", pull)
            return None
        root = await root_of(repository, pull)
        return await build_note(
            pull=pull,
            root=root,
            git=git,
            facts=facts,
            parts=parts,
            history=history,
            digest=review_diff_digest,
        )
    except Exception:  # noqa: BLE001 - no note is a full review, never a failed start
        log.warning("epic release: review note of %s failed; full review", pull, exc_info=True)
        return None
