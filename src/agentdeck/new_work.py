"""Start a new Work from the deck: file its issue at once (#2415).

A person types a rough idea — on the front page, or from a chat they are watching — and the
deck files it as an issue in a Poller-managed repository, labelled so the Poller picks it up.
There is no drafting agent and no approval step: when the card is spec-only, the worker the
Poller starts writes the spec and asks its questions on the card.

Attachments never reach GitHub (#4135). They are saved on this deck's disk before the issue
exists, under ``FILES_ROOT``, and the issue carries only each file's name, deck link and path.
The issue is what every start of a Work reads, so an early start, a usual start and a Poller
worker all find the files with no code of their own. Files older than ``FILES_TTL_S`` are
swept away, so an old issue's path can be gone.

The issue is created with one REST request (#3590), not ``gh issue create``, which first looks
the repository and its labels up. ``file`` hands the body to ``on_body`` just before that
request, so a caller can start the Work's agent while GitHub creates the issue.

Every GitHub call is a write through ``gh_cli.run_once``, as the repository owner's
non-human authority (#2289). Nothing here is retried: the route reserves the press's client
action id first, and a create that ended without proof either way is left for the person to
check rather than made again.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from starlette.datastructures import FormData, UploadFile

from . import gh_cli
from .public_origin import public_url
from .web.uploads import _safe_file_name

CREATE_TIMEOUT_S = 30.0

# Where attachments are kept, one folder per press: a Work outlives the turn-long upload spool.
FILES_ROOT = Path.home() / ".local/share/agentdeck/new-work-files"
FILES_TTL_S = 90 * 24 * 60 * 60

# GitHub answers these before anything is created: a label or repository it does not know, a
# permission it refuses, or a request it rejects outright. Anything else from a non-zero exit
# may have created the issue.
_DEFINITE_REFUSAL = re.compile(
    r"could not add label|Could not resolve to a Repository|"
    r"does not have the correct permissions|HTTP 40[134]\b|HTTP 422\b",
    re.IGNORECASE,
)


# How many repositories a picker shows before "Show all", and how far back use counts (#6015).
SHORT_LIST_MAX = 8
SHORT_LIST_DAYS = 30


class Refused(ValueError):
    """The request cannot be filed as sent; nothing was written."""


@dataclass(frozen=True)
class Target:
    """One repository a Work can be filed in, with what filing there needs."""

    repository: str
    project: str
    ownership_label: str
    spec_only_label: str = ""
    # The repository the form lands on when only the project is known (#3882).
    project_default: bool = False


@dataclass(frozen=True)
class Attachment:
    name: str
    data: bytes


@dataclass(frozen=True)
class Kept:
    """An attachment saved on this deck, by its absolute path."""

    name: str
    path: str


@dataclass(frozen=True)
class Outcome:
    """``done``, ``failed`` (nothing was created) or ``uncertain`` (it may have been)."""

    state: str
    text: str
    url: str = ""


def targets(board) -> tuple[Target, ...]:
    """Every issue repository a Poller manifest on this host declares, sorted, deduplicated."""
    found: dict[str, Target] = {}
    for scope in getattr(board, "scopes", ()) or ():
        labels = scope.ownership_labels or (
            (scope.ownership_label,) if scope.ownership_label else ()
        )
        if not labels:
            continue
        home = _project_home(scope)
        for repository in scope.issue_repositories:
            found.setdefault(
                repository.lower(),
                Target(
                    repository=repository,
                    project=scope.instance,
                    # The first label is the canonical one for creating an issue.
                    ownership_label=labels[0],
                    spec_only_label=scope.spec_only_label,
                    project_default=repository.lower() == home,
                ),
            )
    return tuple(found[key] for key in sorted(found))


def short_list(options: Iterable[Target], counts: dict[str, int]) -> frozenset[str]:
    """The repositories a picker shows before "Show all" (#6015): the most used ones.

    ``counts`` is each lowercased repository's recent Works. A list already short, or one
    with nothing recent to go by, is shown whole.
    """
    names = [item.repository for item in options]
    used = sorted(
        (name for name in names if counts.get(name.lower())),
        key=lambda name: (-counts[name.lower()], name.lower()),
    )
    if len(names) <= SHORT_LIST_MAX or not used:
        return frozenset(names)
    return frozenset(used[:SHORT_LIST_MAX])


def _project_home(scope) -> str:
    """The issue repository a project's new Work goes to by default, lowercased (#3882).

    A project's own issue tracker — an issue repository that holds no code and borrows
    another's checkout, such as an ``issues`` tracker — else the first in sorted order. The
    sorted first alone put such a project's Works in a code repository like ``docker``.
    """
    repositories = sorted(item.lower() for item in scope.issue_repositories)
    borrowing = {
        str(repository).lower()
        for repository, _code in getattr(scope, "borrowed_workspaces", ()) or ()
    }
    trackers = [item for item in repositories if item in borrowing]
    return (trackers or repositories or [""])[0]


def target_for(options: Iterable[Target], repository: object) -> Target | None:
    wanted = str(repository or "").strip().lower()
    return next((item for item in options if item.repository.lower() == wanted), None)


def default_repository(options: Iterable[Target], issues: Iterable[object] = ()) -> str:
    """The first of a chat's registered issues whose repository can take a new Work."""
    options = tuple(options)
    for issue in issues:
        target = target_for(options, getattr(issue, "repository", ""))
        if target is not None:
            return target.repository
    return ""


def unique_names(names: Iterable[str]) -> list[str]:
    """Each name once: a second ``image.png`` becomes ``image-2.png``."""
    taken: set[str] = set()
    result: list[str] = []
    for name in names:
        stem, dot, suffix = name.rpartition(".")
        if not dot or not stem:
            stem, suffix = name, ""
        candidate, count = name, 1
        while candidate.lower() in taken:
            count += 1
            candidate = f"{stem}-{count}.{suffix}" if suffix else f"{stem}-{count}"
        taken.add(candidate.lower())
        result.append(candidate)
    return result


async def read_attachments(
    form: FormData, *, max_files: int, max_bytes: int, max_total: int
) -> list[Attachment]:
    """The posted files, in order, under the composer's own limits. Kept in memory."""
    parts = [(name, item) for name, item in form.multi_items() if isinstance(item, UploadFile)]
    try:
        if any(name != "images" for name, _item in parts):
            raise Refused("unexpected file field")
        chosen = [item for _name, item in parts if item.filename]
        if len(chosen) > max_files:
            raise Refused(f"attach at most {max_files} files")
        names: list[str] = []
        blobs: list[bytes] = []
        total = 0
        for item in chosen:
            data = await item.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise Refused(f"{item.filename} is larger than {max_bytes // (1024 * 1024)} MB")
            total += len(data)
            if total > max_total:
                raise Refused(f"files are larger than {max_total // (1024 * 1024)} MB in total")
            # Markdown link text and an inline code span are where the name is written, so
            # the characters that would end either are replaced.
            names.append(re.sub(r"[\[\]`]", "_", _safe_file_name(item.filename or "attachment")))
            blobs.append(data)
    finally:
        for _name, item in parts:
            await item.close()
    return [Attachment(name, data) for name, data in zip(unique_names(names), blobs, strict=True)]


def _gh() -> str:
    return shutil.which("gh") or "gh"


class _NotKept(Exception):
    pass


def _folder(target: Target, press: str) -> Path:
    return FILES_ROOT / target.repository / press


def _keep(target: Target, press: str, attachments: tuple[Attachment, ...]) -> tuple[Kept, ...]:
    """Save a press's files, or none of them: a Work missing a file it was given is worse."""
    folder = _folder(target, press)
    kept: list[Kept] = []
    attachment = attachments[0]
    try:
        FILES_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(FILES_ROOT, 0o700)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for attachment in attachments:
            path = folder / attachment.name
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
            with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
                handle.write(attachment.data)
            kept.append(Kept(attachment.name, str(path)))
    except OSError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise _NotKept(f"{attachment.name} could not be kept: {exc.strerror or exc}") from exc
    return tuple(kept)


def sweep_old_files(now: float | None = None) -> None:
    """Remove the press folders older than ``FILES_TTL_S``."""
    cutoff = (time.time() if now is None else now) - FILES_TTL_S
    try:
        presses = tuple(FILES_ROOT.glob("*/*/*"))
    except OSError:
        return
    for press in presses:
        try:
            if press.is_symlink() or not press.is_dir() or press.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(press)
        except OSError:
            continue


# GitHub refuses an issue body over 65,536 characters; the rest is left for what
# compose_body adds (the chat link and the attachment lines).
GITHUB_TEXT_MAX_CHARS = 60_000


def max_text_chars(configured: int | None) -> int:
    """The longest Work text the form takes: the deck's own limit, if any, under GitHub's."""
    if configured is None:
        return GITHUB_TEXT_MAX_CHARS
    return min(configured, GITHUB_TEXT_MAX_CHARS)


def marker(press: str) -> str:
    """The hidden line every New work issue carries, so a retry finds an issue an earlier
    create made without saying so (#5868)."""
    return f"<!-- agentdeck-new-work {press} -->"


#: The line in an issue's text that makes its Work draft-only (#6035). The agent follows it
#: (``agent_guide/rules/first-message.txt``); the deck only shows it as the Work page's tick.
DRAFT_ONLY = (
    "Draft-only Work: open its pull requests as drafts, do not report Ready, and ask the owner"
    " before letting it go ahead."
)


#: What the Work page's tick sends the Work's agent, ticked and unticked (#6035).
DRAFT_ONLY_ON = (
    "Draft only: keep this Work as a draft until I let it go ahead. Turn its open pull requests"
    " back into drafts (`gh pr ready --undo`), open new ones as drafts, and do not report Ready."
    " When the draft is finished, ask me whether it may go ahead. Add this as a line of its own"
    f" at the end of the issue's text, changing nothing else in it: {DRAFT_ONLY}"
)
DRAFT_ONLY_OFF = (
    "Draft only is off: this Work may go ahead without asking me again. Remove the line that"
    ' starts "Draft-only Work:" from the issue\'s text, changing nothing else in it. Once the'
    " work is finished, take its pull requests out of draft (`gh pr ready`) and report Ready."
)


def is_draft_only(text: str) -> bool:
    return any(line.startswith("Draft-only Work:") for line in text.splitlines())


#: The same for a Work whose owner wants its Show changes page filled before the merge (#6124).
#: The steps are the agent's guide, so a tick on a running Work needs no newer brief.
_SHOW_FIRST_GUIDE = "`GET $AGENTDECK_URL/api/guide/show-before-merge`"
SHOW_FIRST = (
    "Show changes before merge: save this Work's Show changes presentation before reporting"
    f" Ready, as {_SHOW_FIRST_GUIDE} says."
)
SHOW_FIRST_ON = (
    "Show changes before merge: I want to see this Work's presentation before it is merged."
    f" Read {_SHOW_FIRST_GUIDE} and follow it, also if you have reported Ready already. Add this"
    f" as a line of its own at the end of the issue's text, changing nothing else in it:"
    f" {SHOW_FIRST}"
)
SHOW_FIRST_OFF = (
    "Show changes before merge is off: this Work needs no presentation and no yes from me about"
    ' one. Remove the line that starts "Show changes before merge:" from the issue\'s text,'
    " changing nothing else in it. If only that held the work back, carry on: take out of draft"
    " what you put there for it and report Ready. A Draft-only line still holds."
)


def is_show_first(text: str) -> bool:
    return any(line.startswith("Show changes before merge:") for line in text.splitlines())


def compose_body(
    text: str,
    *,
    kept: Iterable[Kept] = (),
    chat_url: str = "",
    press: str = "",
    draft_only: bool = False,
    show_first: bool = False,
) -> str:
    parts = [text.strip()]
    if draft_only:
        parts.append(DRAFT_ONLY)
    if show_first:
        parts.append(SHOW_FIRST)
    if chat_url:
        parts.append(f"Started from [this chat]({chat_url})")
    kept = tuple(kept)
    if kept:
        lines = []
        for item in kept:
            # No picture: GitHub cannot fetch from the deck's private address.
            link = public_url(quote(item.path, safe="/"))
            lines.append(f"- [{item.name}]({link}) `{item.path}`" if link else f"- `{item.path}`")
        parts.append(
            "### Attachments\n\n"
            "Kept on the deck, not on GitHub. Read them from these paths on the deck's host:\n\n"
            + "\n".join(lines)
        )
    if press:
        parts.append(marker(press))
    return "\n\n".join(parts) + "\n"


def labels_for(target: Target, spec_only: bool) -> list[str]:
    """The labels a New work is filed with: the ownership label, and spec-only if asked."""
    labels = [target.ownership_label]
    if spec_only and target.spec_only_label:
        labels.append(target.spec_only_label)
    return labels


async def _create(
    target: Target,
    title: str,
    body: str,
    spec_only: bool,
    assignee: str = "",
    labels: list[str] | None = None,
) -> Outcome:
    argv = [_gh(), "api", "-X", "POST", f"repos/{target.repository}/issues", "--input", "-"]
    labels = labels if labels is not None else labels_for(target, spec_only)
    payload: dict = {"title": title, "body": body, "labels": labels}
    if assignee:
        # Filed already this deck's, where another deck takes unassigned issues (#3731).
        payload["assignees"] = [assignee]
    try:
        code, stdout, stderr = await gh_cli.run_once(
            argv,
            timeout=CREATE_TIMEOUT_S,
            stdin=json.dumps(payload).encode("utf-8"),
            repo=target.repository,
        )
    except gh_cli.GitHubRefusal as exc:
        # Refused before anything ran, so filing again after fixing it is safe.
        return Outcome("failed", str(exc))
    except (OSError, TimeoutError) as exc:
        return Outcome("uncertain", f"GitHub did not answer ({exc or 'timed out'})")
    message = stderr.decode("utf-8", "replace").strip()
    if code != 0:
        if _DEFINITE_REFUSAL.search(message):
            return Outcome("failed", message.splitlines()[-1])
        return Outcome("uncertain", message.splitlines()[-1] if message else f"gh exited {code}")
    try:
        answer = json.loads(stdout or b"{}")
    except ValueError:
        answer = {}
    found = str(answer.get("html_url") or "") if isinstance(answer, dict) else ""
    if not re.fullmatch(r"https://github\.com/[^/]+/[^/]+/issues/\d+", found):
        return Outcome("uncertain", "GitHub answered without the new issue's address")
    number = found.rsplit("/", 1)[-1]
    return Outcome("done", f"Filed {target.repository}#{number}", found)


async def file(
    target: Target,
    *,
    title: str,
    text: str,
    spec_only: bool,
    folder: str,
    attachments: Iterable[Attachment] = (),
    chat_url: str = "",
    on_body: Callable[[str], object] | None = None,
    assignee: str = "",
    draft_only: bool = False,
    show_first: bool = False,
) -> Outcome:
    """Keep the attachments, then create the issue. Called once per reserved press; its body
    carries the press's ``marker`` (``folder`` is the press id).

    ``on_body`` gets the issue's body just before the create is sent, nothing on a failed
    save: the caller starts the Work's agent then rather than after GitHub answers.
    ``assignee`` is filed as the issue's assignee (``work_claims.own_assignee``).
    """
    attachments = tuple(attachments)
    kept: tuple[Kept, ...] = ()
    if attachments:
        try:
            kept = await asyncio.to_thread(_keep, target, folder, attachments)
        except _NotKept as exc:
            return Outcome("failed", str(exc))
    body = compose_body(
        text,
        kept=kept,
        chat_url=chat_url,
        press=folder,
        draft_only=draft_only,
        show_first=show_first,
    )
    if on_body is not None:
        on_body(body)
    outcome = await _create(target, title, body, spec_only, assignee)
    if kept and outcome.state == "failed" and on_body is None:
        # Nothing was filed. An uncertain create keeps its files: the issue may exist. So
        # does a press whose agent started on this body (#5868): it reads them, and a retry
        # files the same body.
        await asyncio.to_thread(shutil.rmtree, _folder(target, folder), True)
    return outcome


async def create(
    repository: str, *, title: str, body: str, labels: list[str], assignee: str = ""
) -> Outcome:
    """Create the issue as an earlier press composed it: a retry of New work's create
    (#5868). Called only after ``find_by_marker`` found no issue of that press."""
    target = Target(repository=repository, project="", ownership_label="")
    return await _create(target, title, body, False, assignee, labels)


# How many of the repository's newest issues a retry reads for the marker: a retry comes
# minutes after its press, not after a hundred other issues.
LOOKUP_ISSUES = 50


async def find_by_marker(repository: str, press: str) -> str | None:
    """The issue an earlier create of this press made, read once before a retry (#5868):
    its URL, ``""`` when none of the newest issues carries the marker, None when GitHub could
    not be read (so nothing is created). The listing, not search: search lags behind a create."""
    argv = [
        _gh(),
        "api",
        f"repos/{repository}/issues?state=all&sort=created&direction=desc&per_page={LOOKUP_ISSUES}",
    ]
    try:
        code, stdout = await gh_cli.run(argv, timeout=CREATE_TIMEOUT_S, repo=repository)
    except (OSError, TimeoutError):
        return None
    if code != 0:
        return None
    try:
        found = json.loads(stdout or b"[]")
    except ValueError:
        return None
    if not isinstance(found, list):
        return None
    line = marker(press)
    for item in found:
        if isinstance(item, dict) and "pull_request" not in item and line in str(item.get("body")):
            url = str(item.get("html_url") or "")
            if re.fullmatch(r"https://github\.com/[^/]+/[^/]+/issues/\d+", url):
                return url
    return ""
