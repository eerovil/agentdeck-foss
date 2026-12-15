"""Each epic's preview branch: ``epic/<n>`` with every open part on top, for staging (#5259).

An epic labelled ``epic-branch`` gathers reviewed parts on ``epic/<n>`` (#5237). Staging
should show every part's latest push before its review, so the deck keeps a second branch,
``epic/<n>-preview``, in each code repository the epic's branch is in: ``epic/<n>`` plus each
open pull request into it merged on top, in the epic's part order, a pull request stacked on
another right after it. The branch belongs to the deck alone and is force-pushed on each
rebuild; nothing starts from it, targets it or releases it (``epic_branch.epic_number``
reads it as no epic branch).

* **What wakes a rebuild.** Its own webhook consumer: a pull request whose base or head is
  ``epic/<n>`` or a branch the last rebuild of that epic used (a stacked part), a base moved
  away from one of those, or a push to one. A sweep every ``sweep_s`` marks every open epic
  anyway, so a dropped delivery or a restart costs at most that. A marked epic waits
  ``settle_s`` so several parts pushing at once make one rebuild and one push.
* **One rebuild, one push.** In a bare clone of the deck's own, ``git merge-tree`` merges
  each head with no worktree and names the conflicted files; ``git commit-tree`` makes the
  merge commits with a fixed author and the newer parent's date, so the same inputs always
  give the same commit id and an unchanged preview is no push at all. The push is the last
  step, with a lease on the id read first: a crash before it pushed nothing, and a lease
  lost to another writer re-reads and builds once more.
* **Who owns it.** Before each rebuild, the epic is read live: it must be open, labelled,
  and alone own ``epic/<n>`` in that code repository (``epic_branch.owner_problem``, the
  rule part starts and reviews use). Anything else rebuilds nothing and says nothing.
* **Left out.** A pull request that does not merge cleanly is left out, and so is every
  pull request stacked on it, so a stacked head cannot bring the left-out changes back.
  Each change between in and out is said once on the part's issue (the pull request when
  no part matches), on the epic and in the part's Work chat, through the store's outbox
  (``epic_preview_store``).

Only one deck may do this (``[epic_preview] enabled``, off by default): the live deck.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import re
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import epic_branch
from .epic_branch import NO_LAYOUT, Layout
from .epic_preview_store import IN, OUT, SENT, SKIPPED, TRYING, Outgoing, Wanted
from .webhook_tailer import Delivery, WebhookTailer, WebhookWatcher

log = logging.getLogger(__name__)

CONSUMER = "epic-preview"
GIT_TIMEOUT_S = 300.0
#: A part's branch names its issue: ``agent/issue-<n>`` (the Work branch convention).
_PART_BRANCH = re.compile(r"agent/issues?-([1-9][0-9]*)")
_AUTHOR = {
    "GIT_AUTHOR_NAME": "AgentDeck preview",
    "GIT_AUTHOR_EMAIL": "agentdeck-preview@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "AgentDeck preview",
    "GIT_COMMITTER_EMAIL": "agentdeck-preview@users.noreply.github.com",
}

#: ``(code repository, epic number)``; the repository lowercased.
Key = tuple[str, int]


@dataclass(frozen=True)
class Pull:
    """An open pull request in a code repository, as the rebuild needs it."""

    number: int
    head: str
    base: str
    url: str = ""


@dataclass(frozen=True)
class Placed:
    """An open pull request in the preview's order: ``parent`` is the pull request it is
    stacked on, ``part`` the epic's part its branch names (None when it names none)."""

    pull: Pull
    parent: int | None = None
    part: int | None = None


def part_of(branch: str, parts: Sequence[int]) -> int | None:
    match = _PART_BRANCH.fullmatch(branch)
    if match is None:
        return None
    number = int(match[1])
    return number if number in parts else None


def place(pulls: Sequence[Pull], epic: str, parts: Sequence[int]) -> list[Placed]:
    """The open pull requests that reach ``epic`` (directly, or stacked on one that does), in
    merge order: those into ``epic`` in the epic's part order (unmatched ones last, by
    number), each followed by the ones stacked on it, depth first.

    Only a part branch (``agent/issue-<n>``) has pull requests stacked on it: a long-lived
    head such as ``main`` opened into the epic would otherwise pull in everything into it.
    A pull request still pointing at a part branch no open pull request comes from (its
    parent merged or closed) is placed last as a root, with its own stack after it, parent
    first; one moved to any other base (``master``, say) is not the epic's any more."""
    by_base: dict[str, list[Pull]] = {}
    for pull in pulls:
        by_base.setdefault(pull.base, []).append(pull)

    def key(pull: Pull) -> tuple[int, int]:
        part = part_of(pull.head, parts)
        return (parts.index(part) if part is not None else len(parts), pull.number)

    placed: list[Placed] = []
    seen: set[int] = set()

    def walk(pull: Pull, parent: int | None) -> None:
        if pull.number in seen:
            return
        seen.add(pull.number)
        placed.append(Placed(pull, parent, part_of(pull.head, parts)))
        if pull.head == epic or _PART_BRANCH.fullmatch(pull.head) is None:
            return  # only a part branch carries a stack
        for child in sorted(by_base.get(pull.head, ()), key=key):
            walk(child, pull.number)

    for pull in sorted(by_base.get(epic, ()), key=key):
        walk(pull, None)
    heads = {pull.head for pull in pulls}
    stranded = [
        pull
        for pull in pulls
        if pull.number not in seen
        and part_of(pull.head, parts) is not None
        and part_of(pull.base, parts) is not None
        and pull.base not in heads
    ]
    for pull in sorted(stranded, key=key):
        walk(pull, None)
    return placed


@dataclass
class Built:
    """What one rebuild found: the preview's commit, whether it was pushed, each placed pull
    request's in or out, and every branch the rebuild read (for the trigger)."""

    commit: str = ""
    pushed: bool = False
    states: dict[int, Wanted] = field(default_factory=dict)
    branches: frozenset[str] = frozenset()


#: A notice not delivered in this long is given up (a locked or moved issue): logged, not
#: tried for ever.
GIVE_UP = timedelta(days=2)
#: The first wait before a failed rebuild is tried again, in seconds.
RETRY_S = 120.0


class LeaseLost(Exception):
    """Someone else moved the preview branch between the read and the push."""


class Busy(Exception):
    """Another process on this host holds the clone."""


class GitFailed(Exception):
    pass


def remote_url(repository: str) -> str:
    return f"https://github.com/{repository}.git"


class Clone:
    """The deck's own bare clone of one code repository."""

    def __init__(self, path: Path, url: str, environment: Mapping[str, str] | None = None):
        self.path = path
        self.url = url
        self._environment = dict(environment) if environment is not None else None

    async def git(
        self, *args: str, extra: Mapping[str, str] | None = None, check: bool = True
    ) -> tuple[int, str, str]:
        """Run git in the clone: ``(exit code, stdout, stderr)``. A timeout kills its whole
        process group, so no remote helper is left behind."""
        environment = dict(self._environment if self._environment is not None else os.environ)
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment.update(extra or {})
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=str(self.path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), GIT_TIMEOUT_S)
        except (TimeoutError, asyncio.CancelledError):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise
        code = proc.returncode or 0
        result = (code, out.decode(errors="replace"), err.decode(errors="replace"))
        if check and code != 0:
            raise GitFailed(f"git {args[0]} exited {code}: {result[2].strip()[:300]}")
        return result

    async def ready(self) -> None:
        if not (self.path / "HEAD").exists():
            self.path.mkdir(parents=True, exist_ok=True)
            await self.git("init", "-q", "--bare")
        await self.git("config", "remote.origin.url", self.url)

    @contextlib.contextmanager
    def locked(self):
        """Hold the clone against another process on this host; ``Busy`` when one has it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(f"{self.path}.lock", "w")  # noqa: SIM115 - held for the block
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy(str(self.path)) from None
            yield
        finally:
            handle.close()

    async def merge(self, ours: str, theirs: str) -> tuple[str, list[str]]:
        """``(tree, [])`` for a clean merge, ``("", conflicted files)`` otherwise."""
        code, out, err = await self.git(
            "merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs,
            check=False,
        )  # fmt: skip
        lines = [line for line in out.splitlines() if line]
        if code == 0 and lines:
            return lines[0], []
        if code == 1:
            return "", sorted(dict.fromkeys(lines[1:]))
        raise GitFailed(f"git merge-tree exited {code}: {err.strip()[:300]}")

    async def commit(self, tree: str, parents: Sequence[str], message: str) -> str:
        """A merge commit whose id depends on its inputs alone."""
        _code, out, _err = await self.git("show", "-s", "--format=%ct", *parents)
        stamp = max(int(line) for line in out.split() if line.isdigit())
        date = f"@{stamp} +0000"
        extra = {**_AUTHOR, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        # Never signed: a signature would make the same inputs a different commit.
        argv = ["commit-tree", "--no-gpg-sign", tree]
        for parent in parents:
            argv += ["-p", parent]
        _code, out, _err = await self.git(*argv, "-m", message, extra=extra)
        return out.strip()

    async def changed(self, base: str, head: str) -> set[str]:
        _code, out, _err = await self.git("diff", "--name-only", "--no-renames", f"{base}...{head}")
        return {line for line in out.splitlines() if line}


def _files(files: Sequence[str], limit: int = 20) -> str:
    shown = ", ".join(f"`{name}`" for name in files[:limit])
    return shown + (f" and {len(files) - limit} more" if len(files) > limit else "")


async def build(clone: Clone, number: int, placed: Sequence[Placed]) -> Built:
    """Rebuild ``epic/<number>-preview`` in ``clone``'s repository and push it if it moved.

    Raises ``LeaseLost`` when the preview moved under it, ``Busy`` when another process has
    the clone, ``GitFailed`` on any other git failure; nothing is pushed in any of those."""
    branch = epic_branch.branch_name(number)
    preview = epic_branch.preview_name(number)
    branches = frozenset({branch} | {p.pull.head for p in placed} | {p.pull.base for p in placed})
    built = Built(branches=branches)
    with clone.locked():
        await clone.ready()
        _code, out, _err = await clone.git(
            "ls-remote", "origin", f"refs/heads/{branch}", f"refs/heads/{preview}"
        )
        remote = {ref: sha for sha, _, ref in (line.partition("\t") for line in out.splitlines())}
        if f"refs/heads/{branch}" not in remote:
            log.info("epic preview: %s is not in %s yet", branch, clone.url)
            return built
        old = remote.get(f"refs/heads/{preview}", "")
        local = f"refs/epic-preview/{number}"
        specs = [f"+refs/heads/{branch}:{local}/base"] + [
            f"+refs/pull/{p.pull.number}/head:{local}/pull/{p.pull.number}" for p in placed
        ]
        await clone.git("fetch", "-q", "--no-tags", "origin", *specs)
        _code, out, _err = await clone.git(
            "rev-parse", f"{local}/base", *(f"{local}/pull/{p.pull.number}" for p in placed)
        )
        shas = out.split()
        base, heads = shas[0], dict(zip((p.pull.number for p in placed), shas[1:], strict=True))
        current = base
        merged: list[tuple[int, str, str]] = []
        for item in placed:
            pull = item.pull
            if item.parent is not None and built.states.get(item.parent, Wanted(IN)).state == OUT:
                built.states[pull.number] = Wanted(
                    OUT, f"it is stacked on #{item.parent}, which is left out"
                )
                continue
            # Only a conflict leaves a pull request out. Any other git failure raises
            # ``GitFailed``: nothing is pushed or recorded, and the rebuild is tried again.
            tree, conflicted = await clone.merge(current, heads[pull.number])
            if tree:
                current = await clone.commit(
                    tree,
                    (current, heads[pull.number]),
                    f"Preview of {branch}: merge #{pull.number} ({pull.head})",
                )
                start = heads.get(item.parent, base) if item.parent is not None else base
                merged.append((pull.number, start, heads[pull.number]))
                built.states[pull.number] = Wanted(IN)
                continue
            built.states[pull.number] = Wanted(
                OUT, await _why(clone, branch, base, heads[pull.number], conflicted, merged)
            )
        built.commit = current
        if current == old:
            return built
        lease = f"--force-with-lease=refs/heads/{preview}:{old}"
        code, _out, err = await clone.git(
            "push", "-q", lease, "origin", f"{current}:refs/heads/{preview}", check=False
        )
        if code != 0:
            if "stale info" in err or "fetch first" in err or "rejected" in err:
                raise LeaseLost(err.strip()[:300])
            raise GitFailed(f"git push exited {code}: {err.strip()[:300]}")
        built.pushed = True
        log.info("epic preview: pushed %s at %s in %s", preview, current[:12], clone.url)
        return built


async def _why(
    clone: Clone,
    branch: str,
    base: str,
    head: str,
    conflicted: Sequence[str],
    merged: Sequence[tuple[int, str, str]],
) -> str:
    """Why a head is left out: whom it clashes with, and in which files."""
    files = _files(conflicted)
    if merged:
        alone, _ = await clone.merge(base, head)
        if alone:
            wanted = set(conflicted)
            others = [
                f"#{number}"
                for number, start, sha in merged
                if await clone.changed(start, sha) & wanted
            ]  # a stacked head counts only its own changes, not its parent's
            who = ", ".join(others) if others else "the parts merged before it"
            return f"it merges onto `{branch}` alone, but clashes with {who} in {files}"
    return f"it does not merge onto `{branch}`: conflicts in {files}"


# --- GitHub reads ------------------------------------------------------------------------

_PULLS_JQ = (
    ".[] | select(.head.repo.full_name != null and .head.repo.full_name == .base.repo.full_name)"
    " | {number, head: .head.ref, base: .base.ref, url: .html_url}"
)


async def read_pulls(repository: str) -> list[Pull]:
    """Every open same-repository pull request of ``repository``; raises when unread."""
    code, out, err = await epic_branch.call_gh(
        ["api", "--paginate", f"repos/{repository}/pulls?state=open&per_page=100"]
        + ["--jq", _PULLS_JQ],
        repository,
    )
    if code != 0:
        raise RuntimeError(err.decode(errors="replace").strip()[:200] or f"gh exited {code}")
    pulls = []
    for line in out.decode().splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        pulls.append(Pull(int(item["number"]), str(item["head"]), str(item["base"]), item["url"]))
    return pulls


async def read_issue(repository: str, number: int) -> dict | None:
    """``{"state", "labels"}`` of an issue (None for a pull request or a missing one);
    raises when unread."""
    code, out, err = await epic_branch.call_gh(
        ["api", f"repos/{repository}/issues/{number}"]
        + ["--jq", "{state, labels: [.labels[].name], pull: (.pull_request != null)}"],
        repository,
    )
    if code != 0:
        if b"HTTP 404" in err or b"Not Found" in err:
            return None
        raise RuntimeError(err.decode(errors="replace").strip()[:200] or f"gh exited {code}")
    found = json.loads(out or b"null")
    return None if not isinstance(found, dict) or found.get("pull") else found


async def read_parts(repository: str, number: int) -> list[int]:
    """The epic's sub-issue numbers in its order, those in its own repository only (a
    number alone names an issue there); raises when unread."""
    code, out, err = await epic_branch.call_gh(
        ["api", "--paginate", f"repos/{repository}/issues/{number}/sub_issues?per_page=100"]
        + ["--jq", '.[] | "\\(.repository_url) \\(.number)"'],
        repository,
    )
    if code != 0:
        raise RuntimeError(err.decode(errors="replace").strip()[:200] or f"gh exited {code}")
    own = f"/repos/{repository}".lower()
    found = (line.rpartition(" ") for line in out.decode().splitlines())
    return [int(n) for url, _, n in found if n.isdigit() and url.lower().endswith(own)]


async def read_open_epics(repository: str) -> list[int]:
    """The open issues labelled ``epic-branch`` in ``repository``; raises when unread."""
    code, out, err = await epic_branch.call_gh(
        [
            "api",
            "--paginate",
            f"repos/{repository}/issues?state=open&labels={epic_branch.LABEL}&per_page=100",
            "--jq",
            ".[] | select(.pull_request == null) | .number",
        ],
        repository,
    )
    if code != 0:
        raise RuntimeError(err.decode(errors="replace").strip()[:200] or f"gh exited {code}")
    return [int(line) for line in out.decode().split() if line.isdigit()]


async def comment_has(repository: str, number: int, marker: str) -> bool | None:
    """Whether a comment on the issue holds ``marker``; None when unread."""
    code, out, _err = await epic_branch.call_gh(
        ["api", "--paginate", f"repos/{repository}/issues/{number}/comments?per_page=100"]
        + ["--jq", f".[] | select(.body | contains({json.dumps(marker)})) | .id"],
        repository,
    )
    return bool(out.strip()) if code == 0 else None


async def post_comment(repository: str, number: int, body: str) -> bool:
    code, _out, err = await epic_branch.call_gh(
        ["api", "-X", "POST", f"repos/{repository}/issues/{number}/comments", "-f", f"body={body}"],
        repository,
    )
    if code != 0:
        log.warning(
            "epic preview: comment on %s#%s not known to be posted: %s",
            repository,
            number,
            err.decode(errors="replace").strip()[:200],
        )
    return code == 0


# --- the service -------------------------------------------------------------------------


def marker(notice: str) -> str:
    return f"<!-- agentdeck-epic-preview notice={notice} -->"


#: ``(repository, issue number, message id, text) -> SENT | SKIPPED | None``: hands a notice
#: to the chat running that issue's Work; None when it could not be stored (try again).
SendToWork = Callable[[str, int, str, str], str | None]


class EpicPreviewService:
    """Mark, settle and rebuild each epic's preview; deliver its notices. Web-process owned."""

    def __init__(
        self,
        streams_root: Path | str | None,
        *,
        store,
        clone_dir: Path | str,
        layout: Callable[[], Layout] = lambda: NO_LAYOUT,
        send_to_work: SendToWork | None = None,
        enabled: bool = False,
        watcher: WebhookWatcher | None = None,
        settle_s: float = 60.0,
        sweep_s: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
        url: Callable[[str], str] = remote_url,
        environment: Callable[[], Mapping[str, str]] | None = None,
    ) -> None:
        self._enabled = bool(enabled)
        self._store = store
        self._clone_dir = Path(clone_dir).expanduser()
        self._layout = layout
        self._send_to_work = send_to_work
        self._tailer = (
            WebhookTailer(streams_root, consumer=CONSUMER) if streams_root is not None else None
        )
        self._watcher = watcher
        self._settle_s = settle_s
        self._sweep_s = sweep_s
        self._clock = clock
        self._url = url
        self._environment = environment
        # A key's count grows at each mark; a rebuild that ends with it higher than at its
        # start runs again, so a push during a rebuild is never folded into the old one.
        self._marks: dict[Key, int] = {}
        self._due: dict[Key, float] = {}
        # The branches each epic's last rebuild read, so a stacked part's push finds it.
        self._branches: dict[Key, frozenset[str]] = {}
        #: Rebuilds of each epic that failed in a row; a failed one is tried again after
        #: ``RETRY_S`` doubled per failure, never later than the next sweep.
        self._failures: dict[Key, int] = {}
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    # -- lifecycle

    def start(self) -> None:
        if not self._enabled or self._tasks:
            return
        self._stop.clear()
        self._tasks = [asyncio.create_task(self._rebuilds(), name="epic-preview")]
        self._tasks.append(asyncio.create_task(self._sweeps(), name="epic-preview-sweep"))
        if self._tailer is not None:
            self._tasks.append(asyncio.create_task(self._tail(), name="epic-preview-tail"))

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        self._stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # -- marking

    def mark(self, repository: str, number: int) -> None:
        key = (repository.lower(), number)
        self._marks[key] = self._marks.get(key, 0) + 1
        self._due.setdefault(key, self._clock() + self._settle_s)
        self._wake.set()

    def apply(self, delivery: Delivery) -> None:
        """Mark every epic a delivery may change. A hint only: the rebuild reads live."""
        repository = delivery.stream.lower()
        payload = delivery.payload
        names: set[str] = set()
        if delivery.event == "pull_request":
            pull = payload.get("pull_request")
            if not isinstance(pull, dict):
                return
            for side in ("base", "head"):
                ref = (
                    (pull.get(side) or {}).get("ref") if isinstance(pull.get(side), dict) else None
                )
                if isinstance(ref, str):
                    names.add(ref)
            changes = payload.get("changes")
            former = (
                ((changes.get("base") or {}).get("ref") or {}).get("from")
                if isinstance(changes, dict)
                else None
            )
            if isinstance(former, str):
                names.add(former)
        elif delivery.event == "push":
            ref = payload.get("ref")
            if isinstance(ref, str) and ref.startswith("refs/heads/"):
                names.add(ref[len("refs/heads/") :])
        else:
            return
        for name in names:
            number = epic_branch.epic_number(name)
            if number is not None:
                self.mark(repository, number)
        for (where, number), branches in list(self._branches.items()):
            if where == repository and names & branches:
                self.mark(where, number)

    async def _tail(self) -> None:
        assert self._tailer is not None
        while not self._stop.is_set():
            try:
                async for batch in self._tailer.watch(stop_event=self._stop, watcher=self._watcher):
                    for delivery in batch:
                        self.apply(delivery)
                    await self._tailer.commit_off_loop()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic preview: reading the webhook streams failed; retrying")
                await asyncio.sleep(5)

    async def sweep(self) -> None:
        """Mark every open opted-in epic in every code repository its branch is in."""
        layout = self._layout()
        repositories = sorted({*layout.code, *layout.trackers})
        for repository in repositories:
            try:
                epics = await read_open_epics(repository)
            except Exception as exc:  # noqa: BLE001 - the next sweep reads it again
                log.warning("epic preview: open epics of %s unread: %s", repository, exc)
                continue
            targets, _elsewhere = epic_branch.code_repositories(repository, layout)
            for number in epics:
                for target in targets:
                    self.mark(target, number)

    async def _sweeps(self) -> None:
        while not self._stop.is_set():
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic preview: sweep failed")
            try:
                await self.deliver()  # notices left over when no epic is rebuilt any more
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic preview: delivering notices failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._sweep_s)

    # -- rebuilding

    async def _rebuilds(self) -> None:
        while not self._stop.is_set():
            now = self._clock()
            ready = sorted((due, key) for key, due in self._due.items() if due <= now)
            if not ready:
                self._wake.clear()
                wait = min(self._due.values(), default=now + 3600) - now
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), max(wait, 0.05))
                continue
            await self.run_one(ready[0][1])

    async def run_one(self, key: Key) -> None:
        """Rebuild one marked epic; mark it again when more came in while it ran."""
        started = self._marks.get(key, 0)
        self._due.pop(key, None)
        failed = True
        try:
            await self.rebuild(*key)
            failed = False
        except asyncio.CancelledError:
            raise
        except Busy:
            log.info("epic preview: %s#%s is busy in another process", *key)
        except Exception:
            log.exception("epic preview: rebuilding %s epic/%s failed", *key)
        try:
            await self.deliver()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("epic preview: delivering notices failed")
        if failed:
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            wait = min(RETRY_S * 2 ** (count - 1), max(self._sweep_s, RETRY_S))
            self._due[key] = min(self._due.get(key, float("inf")), self._clock() + wait)
            self._wake.set()
            return
        self._failures.pop(key, None)
        if self._marks.get(key, 0) > started:
            self._due.setdefault(key, self._clock() + self._settle_s)
        else:
            self._marks.pop(key, None)

    async def owner(self, repository: str, number: int, layout: Layout) -> str:
        """The open epic that alone owns ``epic/<number>`` in ``repository``, or ""."""
        candidates = dict.fromkeys([repository, *layout.trackers.get(repository.lower(), ())])
        for candidate in candidates:
            issue = await read_issue(candidate, number)
            if issue is None or epic_branch.LABEL not in (issue.get("labels") or ()):
                continue
            epic = f"{candidate}#{number}"
            problem = await epic_branch.owner_problem(repository, number, epic, layout)
            if problem:
                log.warning(
                    "epic preview: no preview of epic/%s in %s: %s", number, repository, problem
                )
                return ""
            return epic if issue.get("state") == "open" else ""
        return ""

    async def rebuild(self, repository: str, number: int) -> Built | None:
        """Rebuild ``epic/<number>-preview`` in ``repository`` and queue its notices."""
        layout = self._layout()
        epic = await self.owner(repository, number, layout)
        if not epic:
            self._branches.pop((repository.lower(), number), None)
            return None
        epic_repository = epic.rpartition("#")[0]
        parts = await read_parts(epic_repository, number)
        clone = Clone(
            self._clone_dir / f"{repository.lower()}.git",
            self._url(repository),
            self._environment() if self._environment is not None else _git_environment(),
        )
        built = None
        for attempt in (1, 2):
            placed = place(await read_pulls(repository), epic_branch.branch_name(number), parts)
            try:
                built = await build(clone, number, placed)
                break
            except LeaseLost as exc:
                if attempt == 2:
                    raise
                log.info(
                    "epic preview: %s epic/%s moved under the push (%s)", repository, number, exc
                )
        assert built is not None
        if not built.commit:
            return built  # no epic branch: nothing was built, so nothing is said or forgotten
        self._branches[(repository.lower(), number)] = built.branches
        by_number = {p.pull.number: p for p in placed}
        preview = f"{repository.lower()}|{epic.lower()}"

        def notices(pull: int, want: Wanted, ident: str) -> list[tuple[str, str]]:
            item = by_number[pull]
            text = notice_text(repository, number, item, want)
            part_repository = epic_repository
            recipients = [(f"issue:{epic}", text)]
            if item.part is not None:
                recipients.insert(0, (f"issue:{part_repository}#{item.part}", text))
                recipients.append((f"work:{part_repository}#{item.part}", text))
            else:
                recipients.insert(0, (f"issue:{repository}#{pull}", text))
            return recipients

        self._store.epic_preview_reconcile(preview, built.states, notices)
        return built

    async def deliver(self) -> None:
        """Send every unsettled notice row, each at most once (``epic_preview_store``).

        Held under a host lock, so two web processes overlapping in a deploy never send the
        same row at once; the one that finds it taken leaves the rows to the next pass."""
        self._clone_dir.mkdir(parents=True, exist_ok=True)
        with open(self._clone_dir / "deliver.lock", "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.info("epic preview: another process is delivering notices")
                return
            await self._deliver_rows()

    async def _deliver_rows(self) -> None:
        now = datetime.now(UTC)
        held: set[str] = set()  # recipients whose earlier notice is still unsettled
        for row in self._store.epic_preview_outbox_due():
            if row.recipient in held:
                continue  # never send a later notice before an earlier one to the same place
            held.add(row.recipient)
            if now - row.created_at > GIVE_UP:
                log.warning(
                    "epic preview: gave up on notice %s to %s", row.notice_id, row.recipient
                )
                self._store.epic_preview_outbox_mark(row.notice_id, row.recipient, SKIPPED)
                held.discard(row.recipient)
                continue
            if await self._deliver_row(row):
                held.discard(row.recipient)

    async def _deliver_row(self, row: Outgoing) -> bool:
        """Try one row; whether it is settled now."""
        mark = self._store.epic_preview_outbox_mark
        kind, _, target = row.recipient.partition(":")
        where, _, raw = target.rpartition("#")
        if (
            not raw.isdigit()
            or kind not in ("issue", "work")
            or (kind == "work" and self._send_to_work is None)
        ):
            mark(row.notice_id, row.recipient, SKIPPED)
            return True
        number = int(raw)
        if kind == "work":
            assert self._send_to_work is not None
            state = self._send_to_work(where, number, f"epic-preview:{row.notice_id}", row.text)
            if state in (SENT, SKIPPED):
                mark(row.notice_id, row.recipient, state)
                return True
            return False
        tag = marker(row.notice_id)
        if row.state == TRYING:
            found = await comment_has(where, number, tag)
            if found is None:
                return False  # unread: the next pass reads it again
            if found:
                mark(row.notice_id, row.recipient, SENT)
                return True
        mark(row.notice_id, row.recipient, TRYING)
        if await post_comment(where, number, f"{row.text}\n\n{tag}"):
            mark(row.notice_id, row.recipient, SENT)
            return True
        return False


def notice_text(repository: str, number: int, item: Placed, want: Wanted) -> str:
    preview = epic_branch.preview_name(number)
    branch = epic_branch.branch_name(number)
    pull = item.pull.url or f"{repository}#{item.pull.number}"
    if want.state == OUT:
        fix = (
            f" Merge `origin/{branch}` into `{item.pull.head}` (or settle it with the part it"
            " clashes with) and push; the next rebuild takes it back in."
            if "stacked on" not in want.detail
            else ""
        )
        return (
            f"The epic's staging branch `{preview}` in {repository} leaves out {pull}:"
            f" {want.detail}.{fix}"
        )
    return f"The epic's staging branch `{preview}` in {repository} holds {pull} again."


def layout(poller_root: object) -> Layout:
    """The projects' code repositories (#5250). Raises when unread: an empty layout would
    hide a tracker's claim on ``epic/<n>`` from the owner check, so a rebuild or a sweep
    that cannot read it fails and is tried again instead."""
    from .poller_ops import work_epic_layout

    return work_epic_layout(poller_root)


def _git_environment() -> dict[str, str]:
    from .github_identity import github_git_environment

    return github_git_environment()
