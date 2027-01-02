"""GitHub reads and writes for the Work Controller (#5822).

Reads return ``None`` for "could not read", never a guessed default: the rules block on
unknown. Writes run once through ``gh_cli.run_once`` and answer with a ``WriteOutcome``:
``done`` (GitHub confirmed it), ``refused`` (GitHub said no, so nothing happened) or
``unknown`` (it may have happened; never sent again).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass

from .. import gh_cli
from ..work_claims import assignee_of
from ..work_questions import filed_on_board
from .policy import PullFact

log = logging.getLogger(__name__)

TIMEOUT_S = 30.0
#: A write waits longer: merges took 7 to 30 s (#2963), and a write killed at its timeout
#: turns into an unknown outcome that only a person can settle.
WRITE_TIMEOUT_S = 120.0
#: GitHub's answers to a merge that did nothing: not mergeable, head moved, conflict.
MERGE_REFUSALS = (405, 409, 422)


@dataclass(frozen=True)
class WriteOutcome:
    state: str  # done | refused | unknown
    detail: dict

    @property
    def reason(self) -> str:
        return str(self.detail.get("reason") or "")


@dataclass(frozen=True)
class IssueFact:
    state: str  # open | closed
    labels: frozenset[str]
    #: Helps the agent and stops a danger: the start waits while someone else holds the
    #: issue. The first assignee's login, lowercased, ``""`` when unassigned, ``None`` unknown.
    assignee: str | None = ""
    is_issue: bool = True
    closed_at: str = ""
    on_board: bool = False


def split(ref: str) -> tuple[str, int]:
    repository, _, number = ref.partition("#")
    return repository, int(number)


class GhGitHub:
    """The real one, through the deck's ``gh`` authority for each repository."""

    def __init__(self) -> None:
        self._gh = shutil.which("gh") or "gh"
        # A merge is final. Rereading it on every scan loses confirmed results during
        # outages (#5976). Never reuse an open head or a close that can be reopened.
        self._merged: dict[str, PullFact] = {}

    async def _read(self, repository: str, *args: str) -> object | None:
        try:
            code, out, err = await gh_cli.run_once(
                [self._gh, *args], timeout=TIMEOUT_S, repo=repository
            )
        except (OSError, TimeoutError) as exc:
            failure = type(exc).__name__
        else:
            if not code:
                try:
                    return json.loads(out)
                except ValueError:
                    failure = "invalid JSON"
            else:
                # Keep only a category. Raw errors can contain private response data.
                status = re.search(rb"HTTP [0-9]{3}", err)
                failure = status[0].decode() if status else f"gh exit {code}"
                if b"rate limit" in err.lower():
                    failure += " (rate limit)"
        if "/pulls/" in args[-1]:
            log.warning("Work pull read failed for %s (%s)", args[-1], failure)
        return None

    async def _write(
        self, method: str, path: str, payload: dict, read: Callable[..., WriteOutcome]
    ) -> WriteOutcome:
        """One write, run once: ``read`` turns GitHub's answer into the outcome. Refused
        before ``gh`` ran is ``refused``; no answer is ``unknown``, never sent again."""
        try:
            code, out, err = await gh_cli.run_once(
                [self._gh, "api", "-X", method, path, "--input", "-"],
                timeout=WRITE_TIMEOUT_S,
                stdin=json.dumps(payload).encode(),
                repo="/".join(path.split("/")[1:3]),  # ``repos/<owner>/<repo>/...``
            )
        except gh_cli.GitHubRefusal as exc:
            return WriteOutcome("refused", {"reason": str(exc)[:300]})
        except (OSError, TimeoutError):
            return WriteOutcome("unknown", {"reason": "no answer from GitHub"})
        return read(code, out, err)

    async def issue(self, issue: str) -> IssueFact | None:
        repository, number = split(issue)
        data = await self._read(repository, "api", f"repos/{repository}/issues/{number}")
        if not isinstance(data, dict) or "state" not in data:
            return None
        labels = frozenset(
            str(label.get("name") or "")
            for label in data.get("labels") or []
            if isinstance(label, dict)
        )
        # GitHub always sends ``assignee`` (null when unassigned); an answer without it
        # says nothing about who has the issue, so it is unknown, never "unassigned".
        assignee = assignee_of(data) if "assignee" in data else None
        state, closed_at = str(data["state"]).lower(), str(data.get("closed_at") or "")
        on_board = filed_on_board(str(data.get("body") or ""))
        return IssueFact(state, labels, assignee, "pull_request" not in data, closed_at, on_board)

    async def blocked_by(self, issue: str) -> tuple[tuple[str, str], ...] | None:
        repository, number = split(issue)
        data = await self._read(
            repository,
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/issues/{number}/dependencies/blocked_by",
        )
        if not isinstance(data, list):
            return None
        out = []
        for page in data:
            if not isinstance(page, list):
                return None  # a page that is not a list of issues: unreadable, so it blocks
            for item in page:
                url = str(item.get("repository_url") or "") if isinstance(item, dict) else ""
                owner_repo = "/".join(url.rstrip("/").split("/")[-2:]).lower()
                number = item.get("number") if isinstance(item, dict) else None
                if "/" not in owner_repo or not isinstance(number, int):
                    return None  # an entry naming no issue: never dropped as if met
                out.append((f"{owner_repo}#{number}", str(item.get("state") or "")))
        return tuple(out)

    async def parent(self, issue: str) -> str:
        """The issue's GitHub parent (its epic, #5910) as ``owner/repo#n``; ``""`` when it
        has none or the answer could not be read: an unread parent only skips one message."""
        repository, number = split(issue)
        data = await self._read(repository, "api", f"repos/{repository}/issues/{number}/parent")
        if not isinstance(data, dict):
            return ""
        url = str(data.get("repository_url") or "")
        owner_repo = "/".join(url.rstrip("/").split("/")[-2:]).lower()
        found = data.get("number")
        if "/" not in owner_repo or not isinstance(found, int):
            return ""
        return f"{owner_repo}#{found}"

    async def labelled_open_issues(self, repository: str, label: str) -> list[str] | None:
        data = await self._read(
            repository,
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/issues?state=open&labels={label}&per_page=100",
        )
        if not isinstance(data, list):
            return None
        return [
            f"{repository.lower()}#{item['number']}"
            for page in data
            for item in (page if isinstance(page, list) else [])
            if isinstance(item, dict) and "pull_request" not in item
        ]

    async def pull(self, pull: str) -> PullFact | None:
        if pull in self._merged:
            return self._merged[pull]
        repository, number = split(pull)
        data = await self._read(repository, "api", f"repos/{repository}/pulls/{number}")
        if not isinstance(data, dict) or "state" not in data:
            return None
        merged = bool(data.get("merged_at"))
        state = "MERGED" if merged else str(data["state"]).upper()
        fact = PullFact(
            pull=pull,
            state=state,
            draft=bool(data.get("draft")),
            head=str((data.get("head") or {}).get("sha") or ""),
            base=str((data.get("base") or {}).get("ref") or ""),
            base_sha=str((data.get("base") or {}).get("sha") or ""),
            merge_sha=str(data.get("merge_commit_sha") or "") if merged else "",
        )

        if merged and fact.base and fact.head and fact.merge_sha:
            self._merged[pull] = fact
        return fact

    async def checks(self, repository: str, sha: str) -> dict[str, str] | None:
        """``name -> conclusion`` for the exact commit: check runs (newest per name) and
        status contexts. A run not finished yet reads ``pending``."""
        runs = await self._read(
            repository,
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/commits/{sha}/check-runs?per_page=100&filter=latest",
        )
        statuses = await self._read(
            repository,
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/commits/{sha}/status?per_page=100",
        )
        if not isinstance(runs, list) or not isinstance(statuses, list):
            return None
        return conclusions(runs, statuses)

    async def open_pulls_from_branch(
        self, repository: str, branch: str, base: str
    ) -> list[str] | None:
        """The open pull requests from ``branch`` into ``base``; GitHub allows one. None
        when unreadable: a half-read list never looks empty."""
        owner = repository.split("/")[0]
        data = await self._read(
            repository,
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repository}/pulls?state=open&per_page=100&head={owner}:{branch}&base={base}",
        )
        if not isinstance(data, list) or not all(isinstance(page, list) for page in data):
            return None
        items = [i for page in data for i in page]
        if not all(isinstance(i, dict) and i.get("number") for i in items):
            return None
        return [f"{repository.lower()}#{i['number']}" for i in items]

    async def create_pull(
        self, repository: str, head: str, base: str, title: str, body: str, draft: bool = False
    ) -> WriteOutcome:
        def read(code: int, out: bytes, err: bytes) -> WriteOutcome:
            data = _json(out)
            if code == 0 and data.get("number"):
                return WriteOutcome("done", {"pull": f"{repository.lower()}#{data['number']}"})
            state = "refused" if b"HTTP 422" in err else "unknown"
            return WriteOutcome(state, {"reason": _message(data, err)})

        payload = {"title": title, "head": head, "base": base, "body": body, "draft": draft}
        return await self._write("POST", f"repos/{repository}/pulls", payload, read)

    async def merge(self, pull: str, head: str, method: str) -> WriteOutcome:
        repository, number = split(pull)
        payload = {"sha": head, "merge_method": method}
        path = f"repos/{repository}/pulls/{number}/merge"
        return await self._write("PUT", path, payload, merge_outcome)

    async def compare(self, repository: str, target: str, head: str) -> tuple[str, str] | None:
        """``(status, target commit)`` of ``target...head``: ``behind`` or ``diverged`` means
        the head lacks target commits (#5825). None when unreadable."""
        data = await self._read(
            repository, "api", f"repos/{repository}/compare/{target}...{head}?per_page=1"
        )
        if not isinstance(data, dict):
            return None
        status = str(data.get("status") or "")
        sha = str((data.get("base_commit") or {}).get("sha") or "")
        return (status, sha) if status and sha else None

    async def parents(self, repository: str, sha: str) -> tuple[str, ...] | None:
        data = await self._read(repository, "api", f"repos/{repository}/git/commits/{sha}")
        if not isinstance(data, dict) or not isinstance(data.get("parents"), list):
            return None
        shas = tuple(
            item.get("sha") if isinstance(item, dict) else None for item in data["parents"]
        )
        # Stops wrong code: a malformed answer is unknown as a whole, never a partial proof.
        if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in shas):
            return None
        return shas

    async def update_branch(self, pull: str, head: str) -> WriteOutcome:
        """Merge the target into the pull request's branch, only while its head is ``head``.
        GitHub answers 202 and updates later, so ``done`` means accepted (#5825)."""
        repository, number = split(pull)
        path = f"repos/{repository}/pulls/{number}/update-branch"
        return await self._write("PUT", path, {"expected_head_sha": head}, update_outcome)

    async def close_issue(self, issue: str) -> WriteOutcome:
        def read(code: int, out: bytes, err: bytes) -> WriteOutcome:
            data = _json(out)
            if code == 0 and data.get("state") == "closed":
                return WriteOutcome("done", {})
            gone = any(f"HTTP {n}".encode() in err for n in (403, 404, 410))
            return WriteOutcome("refused" if gone else "unknown", {"reason": _message(data, err)})

        repository, number = split(issue)
        payload = {"state": "closed", "state_reason": "completed"}
        return await self._write("PATCH", f"repos/{repository}/issues/{number}", payload, read)


def _json(out: bytes) -> dict:
    try:
        data = json.loads(out or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


#: How bad a conclusion is when two sources report the same name.
_RANK = {"success": 0, "neutral": 0, "skipped": 0, "pending": 1, "failure": 2}


def _message(data: object, err: bytes) -> str:
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])[:300]
    return err.decode(errors="replace").strip()[:300]


def merge_outcome(code: int, out: bytes, err: bytes) -> WriteOutcome:
    """Only ``merged: true`` with a SHA is done; a known refusal status is refused; the
    rest may have merged and stays unknown."""
    data = _json(out)
    if code == 0 and data.get("merged") is True and data.get("sha"):
        return WriteOutcome("done", {"sha": str(data["sha"])})
    for status in MERGE_REFUSALS:
        if f"HTTP {status}".encode() in err:
            return WriteOutcome("refused", {"reason": _message(data, err), "status": status})
    return WriteOutcome("unknown", {"reason": _message(data, err)})


def update_outcome(code: int, out: bytes, err: bytes) -> WriteOutcome:
    """Accepted is done; 422 (conflict or moved head), 403 and 404 are refused with their
    status, judged by the policy after a fresh read; the rest stays unknown (#5825)."""
    data = _json(out)
    if code == 0:
        return WriteOutcome("done", {})
    for status in (403, 404, 422):
        if f"HTTP {status}".encode() in err:
            return WriteOutcome("refused", {"reason": _message(data, err), "status": status})
    return WriteOutcome("unknown", {"reason": _message(data, err)})


class Conclusion(str):
    """A check's conclusion that knows its run: a check that fails again on the same commit
    is a new failure to tell the agent of (#6346)."""

    run: int = 0

    @classmethod
    def of(cls, text: str, run: object) -> Conclusion:
        found = cls(text)
        found.run = int(run or 0)
        return found


def conclusions(runs_pages: list, status_pages: list | dict) -> dict[str, str]:
    """Merge check-run pages and the combined-status pages into ``name -> conclusion``. The
    newest run of a name from one producer (app) is the one GitHub made last (highest id): a
    queued rerun has no ``started_at`` yet and still replaces the finished run before it."""
    newest: dict[tuple[str, object], tuple[int, str]] = {}
    for page in runs_pages:
        for run in (page.get("check_runs") if isinstance(page, dict) else None) or []:
            name = str(run.get("name") or "")
            app = run.get("app")
            key = (name, app.get("id") if isinstance(app, dict) else None)
            started = int(run.get("id") or 0)
            if key in newest and newest[key][0] >= started:
                continue
            if run.get("status") != "completed":
                conclusion = "pending"
            else:
                conclusion = str(run.get("conclusion") or "pending").lower()
            newest[key] = (started, conclusion)
    out: dict[str, str] = {}
    for (name, _app), (run, conclusion) in newest.items():
        # The same name from two producers: the worse one counts.
        if name not in out or _RANK.get(conclusion, 1) > _RANK.get(out[name], 1):
            out[name] = Conclusion.of(conclusion, run)
    pages = [status_pages] if isinstance(status_pages, dict) else status_pages
    statuses = [st for page in pages if isinstance(page, dict) for st in page.get("statuses") or []]
    for status in statuses:
        name = str(status.get("context") or "")
        state = str(status.get("state") or "pending").lower()
        state = "failure" if state == "error" else state
        if name and _RANK.get(state, 1) > _RANK.get(out.get(name, "success"), 1):
            # A check run and a status of the same name: the worse one counts.
            out[name] = Conclusion.of(state, status.get("id"))
        elif name and name not in out:
            out[name] = Conclusion.of(state, status.get("id"))
    return out
