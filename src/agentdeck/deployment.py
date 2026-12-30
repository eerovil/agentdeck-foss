"""Read the deploy script's durable release record and its refusal marker."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")

# The deploy script writes one line; the pill shows it in a 238px panel. Cap it so
# a runaway reason cannot stretch the topbar or the panel.
_REASON_MAX = 200
_READ_MAX = 4096

#: The programs a release restarts after the pages, by the record of the commit each was
#: last released at, with the name the deploy mark gives them (#6844).
_PROGRAMS = (
    ("services_sha", "Work services"),
    ("runner_sha", "Message runner"),
    ("speech_sha", "Speech"),
    ("runtime_sha", "Runtime"),
)


@dataclass(frozen=True)
class DeploymentStatus:
    frontend_sha: str | None
    runtime_sha: str | None
    frontend_subject: str | None
    runtime_subject: str | None
    blocked_reason: str | None = None
    behind: tuple[str, ...] = ()  # programs not at the pages' commit yet

    @property
    def available(self) -> bool:
        # A blocked deploy is exactly the state nobody can see anywhere else, so it
        # shows even on a host that has never recorded a release (#747).
        return (
            self.frontend_sha is not None
            or self.runtime_sha is not None
            or self.blocked_reason is not None
        )

    @property
    def blocked(self) -> bool:
        return self.blocked_reason is not None

    @property
    def in_sync(self) -> bool:
        return (
            self.frontend_sha is not None
            and self.runtime_sha is not None
            and self.frontend_sha == self.runtime_sha
            and not self.behind
        )


def deploy_state_dir() -> Path:
    """Match ``scripts/deploy-live.sh`` without coupling the web app to the script."""
    configured = os.environ.get("AGENTDECK_DEPLOY_STATE")
    if configured:
        return Path(configured).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME")
    if data_home:
        return Path(data_home).expanduser() / "agentdeck" / "deploy"
    return Path.home() / ".local" / "share" / "agentdeck" / "deploy"


def request_deploy() -> None:
    """Ask for a release now, after the deck merged into its own ``master`` (#6409).

    ``agentdeck-deploy.path`` starts the deploy while this file exists, and the deploy
    removes it before it fetches, so a request made during a release starts another. Never
    raises: without it the deploy timer finds the merge within two minutes."""
    try:
        (deploy_state_dir() / "requested").touch()
    except OSError as exc:
        log.warning("deploy not requested, the timer will find the merge: %s", exc)


def skills_sha(state_dir: Path | None = None) -> str | None:
    """The commit the deploy last installed bundled skills at, or None where no deploy
    recorded one (#3584). ``scripts/deploy-live.sh`` writes it after the web reload."""
    return _read_sha((state_dir or deploy_state_dir()) / "skills_sha")


def deploy_repo_dir() -> Path:
    """Return the checkout whose commits the deploy markers reference."""
    configured = os.environ.get("AGENTDECK_REPO")
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2]


def is_deploy_checkout(path: str | Path | None) -> bool:
    """True when ``path`` resolves to the live deploy checkout itself.

    That directory is ``agentdeck.service``'s working tree: an agent editing it
    leaves the unattended deploy refusing every tick, and parallel workers have
    silently reverted uncommitted files there (#786). Resolved on both sides so
    a symlinked spelling (``/home/me`` vs ``/var/home/me``) still matches;
    subdirectories are deliberately not matched — ``.worktrees/*`` under the
    repo is exactly where work is supposed to happen.
    """
    if not path:
        return False
    try:
        return Path(path).expanduser().resolve() == deploy_repo_dir().resolve()
    except OSError:
        return False


def _read_sha(path: Path) -> str | None:
    try:
        value = path.read_text().strip()
    except (OSError, ValueError):  # ValueError: bytes that are not UTF-8
        return None
    return value if _SHA_RE.fullmatch(value) else None


def _read_blocked_reason(path: Path) -> str | None:
    """Read the deploy script's refusal marker, if the last run left one.

    The reason is script output, not user input, but it reaches the topbar of every
    page — so only the first line survives, control characters are dropped, and the
    length is capped. Jinja escapes the rest.

    Read bounded rather than whole: unlike the sha markers this file is free-form
    text, and the collector rereads it on every change in the deploy state folder
    and once a minute (#4849).
    """
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            raw = handle.read(_READ_MAX)
    except OSError:
        return None
    first = next((line for line in raw.splitlines() if line.strip()), "")
    reason = "".join(ch for ch in first if ch.isprintable()).strip()
    if not reason:
        return None
    return reason[: _REASON_MAX - 1] + "…" if len(reason) > _REASON_MAX else reason


#: Commit subjects resolved so far. Only a found subject is kept: a ``git show`` that
#: timed out or failed is tried again on the next read rather than staying unknown.
_SUBJECTS: dict[tuple[str, str], str] = {}
_SUBJECTS_MAX = 32


def _commit_subject(repo: str, sha: str) -> str | None:
    """Resolve one durable deploy marker to its single-line commit subject."""
    cached = _SUBJECTS.get((repo, sha))
    if cached is not None:
        return cached
    subject = _git_subject(repo, sha)
    if subject is not None:
        if len(_SUBJECTS) >= _SUBJECTS_MAX:
            _SUBJECTS.clear()
        _SUBJECTS[(repo, sha)] = subject
    return subject


def _git_subject(repo: str, sha: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "show", "-s", "--format=%s", sha],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    subject = result.stdout.strip() if result.returncode == 0 else ""
    return subject or None


def _behind(state_dir: Path, frontend_sha: str | None) -> tuple[str, ...]:
    """The programs whose record is not the pages' commit. One with no record is not in use
    here, except the runtime, whose record is gone while a restart is unproven, and a part
    whose restart was given up on."""
    if frontend_sha is None:
        return ()
    names = []
    for record, name in _PROGRAMS:
        sha = _read_sha(state_dir / record)
        failed = _read_sha(state_dir / record.replace("_sha", "_failed_sha"))
        if sha != frontend_sha and (sha or failed or record == "runtime_sha"):
            names.append(name)
    return tuple(names)


def deployment_status() -> DeploymentStatus:
    """Read the deploy markers now: a few small files, and ``git show`` for a new commit.

    That is disk and a subprocess, so never call this on the event loop: a page reads
    :func:`current_deployment_status` instead (#4849)."""
    state_dir = deploy_state_dir()
    frontend_sha = _read_sha(state_dir / "web_sha")
    runtime_sha = _read_sha(state_dir / "runtime_sha")
    repo = str(deploy_repo_dir())
    return DeploymentStatus(
        frontend_sha=frontend_sha,
        runtime_sha=runtime_sha,
        frontend_subject=_commit_subject(repo, frontend_sha) if frontend_sha else None,
        runtime_subject=_commit_subject(repo, runtime_sha) if runtime_sha else None,
        blocked_reason=_read_blocked_reason(state_dir / "blocked"),
        behind=_behind(state_dir, frontend_sha),
    )


_UNKNOWN = DeploymentStatus(None, None, None, None)

#: The last read per deploy state directory (#4849). Keyed by the directory so a test,
#: or a canary, that points ``AGENTDECK_DEPLOY_STATE`` elsewhere never sees another's.
#: Written by :func:`refresh_deployment_status` on a worker thread, read on the loop;
#: one dict item assignment, so no lock.
_CURRENT: dict[str, DeploymentStatus] = {}


def refresh_deployment_status() -> DeploymentStatus:
    """Read the markers and keep the result for renders. Run it in a thread: the
    collector does, at its start and whenever a file in the state directory changes."""
    key = str(deploy_state_dir())
    status = deployment_status()
    _CURRENT[key] = status
    return status


def current_deployment_status() -> DeploymentStatus:
    """The template global behind the deploy pill: the last read, with no disk (#4849).

    Every page renders the pill on the event loop, the one loop that serves every
    request, so it only reads what the collector's thread last read. The collector's
    start makes that first read before the app serves a page; until then the pill is
    hidden. Off a loop there is
    nothing to block, so a miss there reads at once."""
    status = _CURRENT.get(str(deploy_state_dir()))
    if status is not None:
        return status
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return refresh_deployment_status()
    return _UNKNOWN
