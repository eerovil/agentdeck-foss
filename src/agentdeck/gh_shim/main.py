"""The shim itself: one ``gh`` invocation, cached, bounded, or passed through.

Two rules govern every path out of here, and they are the ones #814 says must
not break:

* **An unanswered read is unknown, never empty.**  A read refused at the floor,
  or one whose refresh was throttled, serves the last trusted answer and says
  on stderr that it did.  With nothing cached it fails loudly.  Returning an
  empty list would be worse than failing, because the caller would believe it.
* **Quota never blocks a write.**  A worker that cannot
  comment, push or report its result is a worse failure than one reading stale
  data, and writes are not what exhausts a rate limit.  One blocked write is linking
  a sub-issue under an issue that is itself a sub-issue (#5124): an epic's parts
  are its direct sub-issues only, so the deck can tell each part's questions to
  the chat that owns it.  Only when the parent's own record says so; an unread
  one lets the link through. A Work owner also gets a completion check before closing.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .. import github_identity, pre_review_copy, sqlite_open
from ..github_cache import NOT_FETCHED, GitHubMetadata, GitHubMetadataCache
from ..poller_engine import github_authority
from ..poller_engine import rate_limits as shared_limits
from . import limits
from .classify import (
    FRESH_FLAG,
    Invocation,
    classify,
    credential_identity,
    is_terminal,
    label_values,
    misplaced_start_label,
    names_assignee,
    ownership_label_to_add,
    prepare_close,
    repo_identity,
    sub_issue_parent,
    target_owner,
    target_repo,
)
from .classify import repo_flag as classify_repo_flag
from .install import (
    EXIT_NO_GH,
    FAILURE_LOG_NAME,  # noqa: F401 — re-exported: tests and callers read it here
    MAX_NESTING,
    RECURSION_GUARD,
    nesting,
    real_gh,
    refuse_loop,
)
from .install import log_failure as _log_failure

# Exit code for a read this shim declined to make.  Distinct from `gh`'s own
# codes so a caller can tell "GitHub said no" from "the deck said wait", and
# deliberately not 0: a refusal that looks like success is a silent wrong
# answer.
EXIT_REFUSED = 75
# No non-human authority may make this call (#2289): nothing ran, and no other
# identity will be tried. EX_NOPERM, so it reads as "not allowed", not "wait".
EXIT_NO_AUTHORITY = 77

# Asking for a fresh answer.  A worker that has just pushed must be able to see
# its own write; getting this wrong in the direction of too-fresh costs one API
# call, while getting it wrong the other way teaches workers to route around
# the shim entirely.
FRESH_ENV = "AGENTDECK_GH_FRESH"

_TIMEOUT_S = 120.0
#: All the time one shim call may wait on the GitHub cache file's write lock (#5198). Far
#: under the shortest wait a caller gives `gh` (20 s seen), so a long lock held by another
#: process costs a call this much and then the read goes to GitHub uncached.
CACHE_LOCK_WAIT_S = 3.0

#: Rate-limit readings from the response headers of this process's own calls, by
#: credential (#5198). The shared store keeps them too, but it cannot be written while
#: another process holds the file's lock, and the floor must not go unknown for that.
_LIVE_READINGS: dict[str, dict[str, shared_limits.Reading]] = {}
# Telling the deck about a filed issue must not hold the caller up (#3371).
_DECK_TIMEOUT_S = 3.0
#: ``gh pr ready``'s wait for the deck, which answers with the checklist it starts (#4253):
#: the router's own wait for it, a services restart and the re-read all fit inside.
_READY_TIMEOUT_S = 20.0
# Filing an issue without the poller's ownership label, which `gh issue create` otherwise
# gains in a repository a poller manages (#2505). An environment variable rather than a
# flag: it is harmless where this shim is not on PATH, and the real `gh` never sees it.
NO_OWNER_LABEL_ENV = "AGENTDECK_NO_OWNER_LABEL"

# `gh issue create` refuses a label the repository lacks before it creates anything, so
# this one refusal is safe to answer by filing again without the label (#2505).
_LABEL_REFUSED = re.compile(r"could not add label", re.IGNORECASE)
#: ``gh``'s answer when an assignee cannot be resolved, before anything is created.
_ASSIGNEE_REFUSED = re.compile(r"could not assign user", re.IGNORECASE)


def _await(coro):
    """Drive one coroutine from this synchronous entry point.

    The shim is its own short-lived process, so ``asyncio.run`` is normally
    right.  It is also called in-process by the deck's own tests, which already
    own a loop on this thread, and ``asyncio.run`` refuses that outright — so a
    thread of its own carries the coroutine there rather than making every
    caller of the shim asynchronous.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    carried: dict[str, object] = {}

    def run() -> None:
        carried["value"] = asyncio.run(coro)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    return carried.get("value")


def _note(message: str) -> None:
    sys.stderr.write(f"agentdeck gh shim: {message}\n")


def _speaker(environment: dict[str, str]) -> tuple[str, dict[str, object]]:
    """Who spoke, in words and as log fields; never the token itself (#2714)."""
    authority = environment.get(github_authority.AUTHORITY_ENV, "") or "unknown"
    try:
        facts = github_authority.cached_token_facts(environment)
    except Exception:  # noqa: BLE001 — a diagnostic must never fail the call it describes
        facts = {}
    token = environment.get("GH_TOKEN", "")
    fields: dict[str, object] = {
        "authority": authority,
        "credential": credential_identity(environment),
        "token_digest": hashlib.sha256(token.encode()).hexdigest()[:12] if token else "",
        # Which copy of this code wrote the record: on 2026-10-27 entries only an older copy
        # could write appeared, and nothing could say where it ran from (#3711).
        "python": sys.executable,
        "shim": str(Path(__file__).resolve()),
        **facts,
    }
    words = authority
    if facts.get("installation_id"):
        words += f" (installation {facts['installation_id']}"
        if facts.get("token_is_cached") and "token_expires_at" in facts:
            expires = datetime.fromtimestamp(float(facts["token_expires_at"]), UTC)
            words += f", cached token expiring {expires:%H:%M}Z"
        elif "token_is_cached" in facts and not facts["token_is_cached"]:
            words += ", a token other than the cached one"
        words += ")"
    return words, fields


def _report_failure(
    argv: list[str], environment: dict[str, str], raw_stderr: str, code: int, kind: str
) -> None:
    """Say what GitHub actually answered a failed call, and log who asked (#2714).

    A missing permission is named only when GitHub's answer shows one; anything else is
    reported as the status and body it was, so nobody is sent to the App settings for a 5xx.
    """
    target = target_repo(argv, remote=repo_identity())
    hint = github_authority.failure_hint(raw_stderr, environment, target)
    if hint:
        # Name the missing grant or App permission, never a second identity (#2289).
        _note(hint)
    summary = github_authority.failure_summary(raw_stderr)
    words, fields = _speaker(environment)
    path = _log_failure(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "kind": kind,
            # The verb, never the rest of argv: a comment body is not log material.
            "command": " ".join(part for part in argv[:2] if not part.startswith("-")),
            "target": target,
            "exit": code,
            "hint": hint,
            "responses": [
                {
                    "method": response.method,
                    "path": response.path,
                    "status": response.status,
                    "request_id": response.headers.get("x-github-request-id", ""),
                    "failed": response.failed,
                }
                for response in github_authority.api_responses(raw_stderr)
            ],
            **fields,
        }
    )
    if summary or kind == "write":
        logged = f"; logged in {path}" if path else ""
        _note(f"{summary or 'gh failed'}; spoke as {words}{logged}")


def _run_real(
    argv: list[str],
    environment: dict[str, str],
    *,
    stderr_seen: list[str] | None = None,
    kind: str = "",
    quiet: bool = False,
) -> tuple[int, str]:
    """Run the actual ``gh``, capturing stdout and leaving stderr to the user.
    ``stderr_seen`` collects a copy of what was written to stderr, for the one caller
    that has to tell a refusal apart from any other failure. ``kind`` names the call in
    the failure log. ``quiet`` is for the shim's own quota probes (#3344): the caller
    never ran them, so their stderr is not shown and a failure is only logged.
    """

    def gave_up(code: int, why: str) -> tuple[int, str]:
        if quiet:
            _log_quiet_failure(argv, environment, "", code, kind, why=why)
        else:
            _note(why)
        return (code, "")

    binary = real_gh(environment)
    if binary is None:
        return gave_up(EXIT_NO_GH, "no real `gh` found on PATH")
    child = {**environment, RECURSION_GUARD: str(nesting(environment) + 1), "GH_DEBUG": "api"}
    try:
        # The real call's own time is not a wait on the cache file (#5198).
        with sqlite_open.paused():
            done = subprocess.run(  # noqa: S603 — argv comes from our own caller
                [binary, *argv],
                capture_output=True,
                text=True,
                timeout=_TIMEOUT_S,
                check=False,
                env=child,
            )
    except subprocess.TimeoutExpired:
        return gave_up(124, "`gh` timed out")
    except OSError as exc:
        return gave_up(EXIT_NO_GH, f"`gh` could not run: {exc}")
    clean_stderr, readings = shared_limits.strip_api_trace(done.stderr or "")
    store = shared_limits.RateLimitStore()
    credential = credential_identity(environment)
    live = _LIVE_READINGS.setdefault(credential, {})
    for reading in readings:
        held = live.get(reading.resource)
        if held is None or reading.observed_at >= held.observed_at:
            live[reading.resource] = reading
    if argv[:2] == ["api", "user"] and done.returncode == 0:
        store.bind(credential, shared_limits.user_id(done.stdout or ""))
    store.record_headers(credential, readings)
    if quiet:
        if done.returncode != 0:
            _log_quiet_failure(argv, environment, done.stderr or "", done.returncode, kind)
        return (done.returncode, done.stdout or "")
    sys.stderr.write(clean_stderr)
    if stderr_seen is not None:
        stderr_seen.append(clean_stderr)
    if done.returncode != 0:
        _report_failure(argv, environment, done.stderr or "", done.returncode, kind)
    return (done.returncode, done.stdout or "")


def _log_quiet_failure(
    argv: list[str],
    environment: dict[str, str],
    raw_stderr: str,
    code: int,
    kind: str,
    *,
    why: str = "",
) -> None:
    """Log a failed probe the caller never sees, with what GitHub (or the shim) answered."""
    _words, fields = _speaker(environment)
    _log_failure(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "kind": kind,
            "command": " ".join(argv[:2]),
            "exit": code,
            "reason": why,
            "responses": [
                {"method": response.method, "path": response.path, "status": response.status}
                for response in github_authority.api_responses(raw_stderr)
            ],
            **fields,
        }
    )


def _record(cache: GitHubMetadataCache, environment: dict[str, str], kind: str) -> None:
    limits.CallAccounting(cache.path).record(limits.session_identity(environment), kind)


def _passthrough(
    argv: list[str],
    environment: dict[str, str],
    cache: GitHubMetadataCache,
    *,
    kind: str,
) -> int:
    """Hand the invocation to the real ``gh`` and forward its answer verbatim."""
    _record(cache, environment, kind)
    code, stdout = _run_real(argv, environment, kind=kind)
    sys.stdout.write(stdout)
    return code


def _ownership_label(
    argv: list[str], environment: dict[str, str], remote: str | None
) -> str | None:
    """The label this ``gh issue create`` should gain, or ``None`` (#2505).

    Imported and read here, not at module load, so no other ``gh`` call pays for the
    manifests — and anything that goes wrong files the issue as written, because a
    write is never blocked.
    """
    if environment.get(NO_OWNER_LABEL_ENV, "").strip() not in ("", "0", "false", "no"):
        return None
    try:
        from .. import github_accounts, poller_ops

        targets = _start_label_targets(poller_ops, github_accounts)
        return ownership_label_to_add(argv, target_repo(argv, remote=remote), targets)
    except Exception as exc:  # noqa: BLE001 — the label is a default, never a gate
        _note(f"could not read the poller manifests ({exc}); filing without an ownership label")
        return None


def _start_label_targets(poller_ops, github_accounts) -> tuple:
    """Each managed repository's start labels: the Work Controller's own for a repository it
    runs, the poller's for the rest (#5827). The Controller's are read first, so a poller
    manifest that cannot be read never hides them; a repository it runs with no labels gets
    no start label at all. A host config that cannot be read leaves the poller's."""
    try:
        from ..config import load_config

        controller = load_config().work_controller
        run = controller.repositories if controller.enabled else []
    except Exception:  # noqa: BLE001 — the labels are a default and a warning, never a gate
        run = []
    own = tuple(poller_ops.LabelTarget(r.repository, tuple(r.labels)) for r in run if r.labels)
    try:
        targets = poller_ops.issue_label_targets(github_accounts.poller_root())
    except Exception:
        if own:
            return own
        raise
    names = {r.repository.lower() for r in run}
    return tuple(t for t in targets if t.repository.lower() not in names) + own


def _warn_misplaced_label(argv: list[str], remote: str | None) -> None:
    """Say so when a label just written starts no Work in this repository (#4141).

    Every project has its own start label, and the wrong one looks like it worked: the
    issue carries a label and nothing ever happens. Read only for a call that names a
    label, and like the ownership label above, a failure here costs nothing but the note.
    """
    if not label_values(argv):
        return
    try:
        from .. import github_accounts, poller_ops

        repository = target_repo(argv, remote=remote)
        found = misplaced_start_label(
            argv, repository, _start_label_targets(poller_ops, github_accounts)
        )
    except Exception:  # noqa: BLE001 — a warning, never a reason to fail the write
        return
    if found is not None:
        wrong, right = found
        _note(
            f"warning: '{wrong}' does not start a Work in {repository}, so no agent will "
            f"pick this issue up. Its start label is '{right}'. Add it with `gh issue edit "
            f"<n> --repo <owner>/<repo> --add-label {right}`; its Work page then says what "
            "still holds the start."
        )


def _own_assignee(argv: list[str], remote: str | None) -> str:
    """Who this ``gh issue create`` should be assigned to, or ``""`` for nobody (#4455).

    Where another deck takes this project's unassigned issues, one filed here to nobody is
    that deck's (once labelled, by anyone), so it is filed to this deck's person, as the
    deck's own New work does (``work_claims.own_assignee``, #3731), unless the filer named
    an assignee. Like the label, a failure here files the issue as written.
    """
    if names_assignee(argv):
        return ""
    try:
        from .. import github_accounts, poller_ops, work_claims

        root = github_accounts.poller_root()
        repository = target_repo(argv, remote=remote)
        person = github_authority.deck_person()
        wanted = (github_authority.repository_of(repository) or "").lower()
        if not person or not wanted:
            return ""
        elsewhere = poller_ops.work_unassigned_elsewhere(root)
        if work_claims.mine("", person=person, takes_unassigned=wanted not in elsewhere):
            return ""
        return person
    except Exception as exc:  # noqa: BLE001 — the assignee is a default, never a gate
        _note(f"could not read whose deck takes unassigned issues ({exc}); filing as written")
        return ""


def _issue_create(
    argv: list[str],
    environment: dict[str, str],
    cache: GitHubMetadataCache,
    remote: str | None,
) -> int:
    """File an issue, with the project's ownership label unless it opted out (#2505), and
    to this deck's person where another deck takes unassigned issues (#4455).

    Either addition GitHub refuses before creating anything is dropped and the issue filed
    again without it, so a default never stops a filing."""
    label = _ownership_label(argv, environment, remote)
    assignee = _own_assignee(argv, remote)

    def file() -> tuple[int, str, str]:
        extra = ["--label", label] if label is not None else []
        extra += ["--assignee", assignee] if assignee else []
        seen: list[str] = []
        _record(cache, environment, "write")
        code, stdout = _run_real([*argv, *extra], environment, stderr_seen=seen, kind="write")
        return code, stdout, "".join(seen)

    code, stdout, seen = file()
    # Each refusal drops its own addition once, in whichever order GitHub reports them.
    while code != 0 and not stdout.strip():
        if assignee and _ASSIGNEE_REFUSED.search(seen):
            _note(f"filing again without assignee {assignee}, which GitHub refused")
            assignee = ""
        elif label is not None and _LABEL_REFUSED.search(seen):
            _note(f"filing again without '{label}', which GitHub refused before creating anything")
            label = None
        else:
            break
        code, stdout, seen = file()
    if label is not None and code == 0:
        _note(
            f"added label '{label}' to request a Work; check its chat before reporting a start; "
            f"set {NO_OWNER_LABEL_ENV}=1 to file it without one"
        )
    if assignee and code == 0:
        _note(
            f"assigned it to {assignee}: another deck takes this project's unassigned issues, "
            "so this deck keeps it"
        )
    sys.stdout.write(stdout)
    if code == 0:
        _tell_deck_filed(stdout, environment)
        if label is None:
            _warn_misplaced_label(argv, remote)
    return code


def _tell_deck_filed(stdout: str, environment: dict[str, str]) -> None:
    """Tell the deck the issue GitHub just confirmed, so its Work starts now (#3371).

    GitHub's own webhook for the new issue can be held back for many minutes. Only the
    address is sent: the deck reads the issue's labels back from GitHub. Best effort and
    quiet: the webhook and the deck's backstop still start the Work if this is lost, and
    the issue is filed either way.
    """
    base = environment.get("AGENTDECK_URL", "").strip().rstrip("/")
    found = re.findall(r"https://github\.com/[^/\s]+/[^/\s]+/issues/\d+", stdout)
    if not base or not found:
        return
    body = json.dumps({"issue": found[-1]}).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/api/works/filed",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_DECK_TIMEOUT_S) as response:  # noqa: S310
            answer = json.loads(response.read() or b"{}")
    except Exception as exc:  # noqa: BLE001 — the webhook is still on its way
        _note(f"could not tell the deck about {found[-1]} ({exc}); its webhook will start it")
        return
    if isinstance(answer, dict) and answer.get("starting") is True:
        _note(f"the deck is starting the Work for {found[-1]}")


EXIT_COMPLETION_CHECK = 3

COMPLETION_CHECK = (
    "Look back past the latest subtask. What was the person trying to make work in real use?"
    " Does the evidence you just collected still show that problem? If so, use the data you"
    " have now to run a safe, reversible offline experiment on a possible improvement before"
    " closing, within your authority. Compare against the current result. Completing a"
    " diagnostic tool or posting measurements can leave the original problem open."
    " Respect later decisions, explicit limits, research-only requests and stops."
    " Do not ship or change scope without permission. If blocked, finish independent work"
    " and recommend a choice and ask for the specific missing decision."
)


def _check_completion(issue: str, env: dict[str, str]) -> bool:
    """Return True only for a preflight. The real gh has not been called yet."""
    base = env.get("AGENTDECK_URL", "").strip().rstrip("/")
    key = env.get("AGENTDECK_SESSION_KEY", "").strip()
    sid = env.get("CODEX_THREAD_ID") or env.get("CLAUDE_CODE_SESSION_ID")
    if not base or not (key or sid):
        return False
    target, _, statement = env.get("AGENTDECK_DONE", "").strip().partition(" ")
    result, _, evidence = statement.partition("|")
    if (
        target.lower() == issue
        and result.strip().lower() not in ("", "result")
        and evidence.strip().lower() not in ("", "evidence")
    ):
        return False
    body = {"issue": issue, "session_key": key, "session_id": sid or ""}
    try:
        request = urllib.request.Request(
            f"{base}/api/works/close-check",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=_DECK_TIMEOUT_S) as response:  # noqa: S310
            current = json.load(response)["current"]
    except Exception:  # noqa: BLE001 — a failed advisory lookup never blocks a write
        current = None
    if current is not True:
        if current is not False:
            _note(f"could not confirm the current worker for {issue}, continuing with gh")
        return False
    _note(
        f"No comment or close sent by this command. {COMPLETION_CHECK}"
        f" If complete, prefix this close command with AGENTDECK_DONE='{issue} result | evidence'"
        " replacing both fields with specifics."
    )
    return True


def _tell_deck_ready(argv: list[str], environment: dict[str, str], remote: str | None) -> None:
    """Tell the deck a pull request was just marked ready, so its cached row is read again
    and the Work router's backstop sees it even if GitHub's ready event is dropped (#3903).

    Best effort and quiet, as ``_tell_deck_filed``: GitHub's own event still comes. Turning
    it back to a draft (``--undo``) tells nothing. With no number or URL the branch is sent
    (the one named, or the checkout's own), and the deck reads the registered pull request
    whose cached row has that head branch.
    """
    base = environment.get("AGENTDECK_URL", "").strip().rstrip("/")
    if not base or "--undo" in argv:
        return
    repository = target_repo(argv, remote=remote)
    found = re.search(r"github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)", " ".join(argv))
    number: int | None = None
    branch = ""
    if found:
        repository, number = found.group(1), int(found.group(2))
    else:
        positionals = [part for part in argv[2:] if not part.startswith("-")]
        pairs = zip(argv, argv[1:], strict=False)
        flagged = {value for name, value in pairs if name in ("-R", "--repo")}
        bare = [part for part in positionals if part not in flagged]
        if bare and bare[0].lstrip("#").isdigit():
            number = int(bare[0].lstrip("#"))
        elif bare:
            branch = bare[0]  # ``gh pr ready <branch>``
        else:
            branch = _current_branch()
    # ``--repo`` is ``owner/name``; the checkout's remote is a git URL.
    named = re.search(r"github\.com[:/]([^/\s:]+)/([^/\s]+?)(?:\.git)?/?$", repository)
    if named:
        repository = f"{named.group(1)}/{named.group(2)}"
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        return
    token = environment.get("AGENTDECK_SESSION_TOKEN", "").strip()
    body = json.dumps(
        {"repository": repository, "number": number, "branch": branch, "session_token": token}
    )
    request = urllib.request.Request(
        f"{base}/api/works/pr-ready",
        data=body.encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_READY_TIMEOUT_S) as response:  # noqa: S310
            answer = json.loads(response.read() or b"{}")
    except Exception as exc:  # noqa: BLE001 — GitHub's own event is still on its way
        _note(f"could not tell the deck {repository} is ready for review ({exc})")
        return
    # The pre-review checklist this press started, in this command's reply rather than a
    # message of its own (#4253). With none the deck sends it to the chat, as before.
    checklist = answer.get("checklist") if isinstance(answer, dict) else ""
    printed = answer.get("number") if isinstance(answer, dict) else None
    if not (isinstance(checklist, str) and checklist.strip()) or not isinstance(printed, int):
        return
    heads = [str(head) for head in answer.get("heads") or () if head]
    pull = f"{repository}#{printed}"
    try:
        sys.stdout.write("\n" + checklist.strip() + "\n")
        sys.stdout.flush()
    except OSError:
        return  # not printed: the deck sends it to the chat in a minute
    # A copy, and a last line naming it, so an output cut to its end (``| tail -1``) still
    # says where the checklist went (#5360). With no copy the deck is not told it was
    # printed, so it still sends it to the chat: a cut output never loses it.
    saved = [(head, where) for head in heads if (where := _save_checklist(pull, head, checklist))]
    if not saved:
        _last_line(
            f"AgentDeck: that was the pre-review checklist for {pull}; it also comes to"
            " this chat in a minute."
        )
        return
    head, where = saved[0]
    # Printed and saved: the deck's pending message for it is taken back (#4253 review).
    # Unsaid, it is sent anyway, so a lost answer or a failed word here never loses it.
    received = urllib.request.Request(
        f"{base}/api/works/pr-ready/received",
        data=json.dumps(
            {
                "repository": repository,
                "number": printed,
                "heads": [saved_head for saved_head, _ in saved],
                "session_token": token,
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(received, timeout=_READY_TIMEOUT_S) as response:  # noqa: S310
            response.read()
    except Exception as exc:  # noqa: BLE001 — the deck sends the checklist again instead
        # Neutral about the chat: a lost answer may follow a take-back (#5363 review).
        _note(f"could not confirm to the deck the checklist was printed ({exc})")
    # Last, after every note, so ``2>&1 | tail -1`` keeps it; it names only the copy,
    # which is certain, never whether the chat gets the checklist too (#5363 review).
    _last_line(
        f"AgentDeck: that was the pre-review checklist for {pull} at {head[:12]}."
        f" A copy is at {where}."
    )


def _last_line(text: str) -> None:
    """The line after a printed checklist, last so ``| tail -1`` keeps it (#5360)."""
    with contextlib.suppress(OSError):
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def _save_checklist(pull: str, head: str, checklist: str) -> str:
    """Save the printed checklist where the deck's reminders say it is (#5360); the path as
    shown, or ``""`` when it could not be written."""
    temporary = None
    try:
        target = pre_review_copy.path(pull, head)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{os.getpid()}")
        temporary.write_text(checklist.strip() + "\n", encoding="utf-8")
        temporary.replace(target)
    except (OSError, RuntimeError) as exc:  # RuntimeError: no home to expand ``~`` to
        if temporary is not None:  # a failed move leaves no stray copy behind (#5463)
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
        _note(f"could not save a copy of the checklist ({exc})")
        return ""
    return pre_review_copy.shown(pull, head)


def _current_branch() -> str:
    """The checkout's current branch, which ``gh pr ready`` with no argument marks; ``""``
    when git cannot say (a detached head reads ``HEAD``)."""
    try:
        done = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_DECK_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    branch = (done.stdout or "").strip()
    return "" if branch == "HEAD" else branch


def _fresh_readings(
    store: shared_limits.RateLimitStore, credential: str
) -> dict[str, shared_limits.Reading]:
    """The store's fresh readings, each replaced by a newer one this process saw itself."""
    readings = store.read(credential, max_age=limits.LIMITS_TTL_S)
    oldest = time.time() - limits.LIMITS_TTL_S
    for resource, reading in _LIVE_READINGS.get(credential, {}).items():
        held = readings.get(resource)
        if reading.observed_at >= oldest and (
            held is None or reading.observed_at >= held.observed_at
        ):
            readings[resource] = reading
    return readings


def _quota(cache: GitHubMetadataCache, environment: dict[str, str]) -> limits.RateLimits:
    """Read real-call headers, using ``/rate_limit`` only to fill cold-start gaps."""
    store = shared_limits.RateLimitStore(cache.path)
    credential = credential_identity(environment)
    shared_limits.bind_authority(store, environment, credential)
    readings = _fresh_readings(store, credential)

    # Binding token fingerprints to the authenticated user makes two tokens
    # share one budget. The probe is skipped while any real core reading is
    # fresh, so ordinary proxied calls continuously refresh it for free.
    core = readings.get("core")
    if not store.is_bound(credential) or core is None:
        _record(cache, environment, "quota-probe")
        # An App installation token cannot read `GET /user` (#3344): every probe was a 403
        # in the caller's output. Its own repository list answers with the same core headers.
        app = environment.get(github_authority.AUTHORITY_ENV, "").startswith("app:")
        probe = ["api", "installation/repositories?per_page=1"] if app else ["api", "user"]
        _run_real(probe, environment, kind="quota-probe", quiet=True)
        readings = _fresh_readings(store, credential)

    # GraphQL may not have been used since startup. Its /rate_limit payload is
    # retained only as an explicitly untrusted estimate until a real GraphQL
    # response header replaces it.
    estimate = limits.RateLimits()
    if "graphql" not in readings:
        _record(cache, environment, "quota-probe")
        code, stdout = _run_real(["api", "rate_limit"], environment, kind="quota-probe", quiet=True)
        if code == 0:
            try:
                payload = json.loads(stdout or "null")
                estimate = limits.parse_rate_limit(payload)
                store.record_estimate(credential, payload)
            except ValueError:
                pass
        readings = _fresh_readings(store, credential)
    shared = limits.from_shared(readings)
    return limits.RateLimits(
        core=shared.core if shared.core is not None else estimate.core,
        graphql=shared.graphql if shared.graphql is not None else estimate.graphql,
        core_source=shared.core_source or estimate.core_source,
        graphql_source=shared.graphql_source or estimate.graphql_source,
    )


def _emit(payload: object) -> int:
    """Write a cached answer out as the real ``gh`` would have."""
    if isinstance(payload, dict):
        sys.stdout.write(str(payload.get("stdout") or ""))
        code = payload.get("code")
        return code if isinstance(code, int) and not isinstance(code, bool) else 0
    return 0


# What a refused read with nothing cached tells its caller to do, by why it was refused
# (#3344). Only a quota refusal is a reason to wait for quota.
QUOTA = "quota"
BUDGET = "budget"
GITHUB = "github"
_REFUSAL_ADVICE = {
    QUOTA: "This is unknown, not empty: wait for quota rather than retrying.",
    # The limit counts calls, not items (#4052): the way past it is fewer, bigger reads.
    BUDGET: (
        "This is unknown, not empty, and this chat has no live reads left until the hour "
        "rolls over: wait for that rather than retrying. The limit counts calls, not items, "
        "so read the rest many at once, for example `gh issue list -R <owner>/<repo> "
        "--state all --search 'closed:>=YYYY-MM-DD' --json number,title,body,comments "
        "--limit 200`, instead of one `view` per item. Helper subagents share this chat's limit."
    ),
    GITHUB: (
        "GitHub was slow or failing for this read just now, and quota is fine. "
        "This is unknown, not empty: run it once more in a minute."
    ),
}


def _refuse(
    cache: GitHubMetadataCache,
    decision: Invocation,
    why: str,
    *,
    environment: dict[str, str] | None = None,
    cause: str = QUOTA,
) -> int:
    """A read we will not make: last trusted answer, or a loud failure."""
    cached = cache.peek(decision.key)
    if cached.value is not None:
        _note(f"{why} — serving the last cached answer, which may be stale")
        return _emit(cached.value)
    _note(f"{why} — refusing this read and nothing is cached. {_REFUSAL_ADVICE[cause]}")
    _words, fields = _speaker(environment or {})
    # Counted, so a later look can tell how often reads go unanswered and why (#3344).
    _log_failure(
        {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "kind": "refused",
            "cause": cause,
            "reason": why,
            "command": f"{decision.group} {decision.verb}".strip(),
            "exit": EXIT_REFUSED,
            **fields,
        }
    )
    return EXIT_REFUSED


def _read(
    decision: Invocation,
    argv: list[str],
    environment: dict[str, str],
    cache: GitHubMetadataCache,
    *,
    fresh: bool,
) -> int:
    # Both gates run only when a live call is actually coming, so a cache hit
    # stays free, uncounted and ungated.  A gate refused inside the fetch says
    # so with NOT_FETCHED, never as GitHub failing: that would back the shared
    # key off for every other worker, and one session's exhausted bucket would
    # fence the host.
    gated: list[bool] = []

    def admit() -> tuple[str, str] | None:
        """Both gates, once: why and the cause when a live call may not be made."""
        gated.append(True)
        quota = _quota(cache, environment)
        blocked = quota.below_floor()
        if blocked:
            return (f"{blocked}, below the worker floor", QUOTA)
        budget = limits.FetchBudget(cache.path)
        allowed, spent = budget.spend(limits.budget_identity(environment), cap=budget.cap(quota))
        if not allowed:
            return (f"this session has already made {spent} live GitHub reads this hour", BUDGET)
        return None

    if fresh or not cache.is_fresh(decision.key):
        refused = admit()
        if refused:
            return _refuse(cache, decision, refused[0], environment=environment, cause=refused[1])

    served: dict[str, object] = {}

    async def fetch() -> GitHubMetadata | None:
        # Every path that asks GitHub passes the gates first (#5198). A read that looked
        # fresh skipped them, and its row can go stale, or the file be locked, before
        # the fetch: gate it here, and say a refusal is not GitHub failing.
        if not gated:
            refused = admit()
            if refused:
                served["refused"] = refused
                return NOT_FETCHED
        _record(cache, environment, "read")
        code, stdout = _run_real(argv, environment, kind="read")
        if code != 0 and not stdout.strip():
            # A failure with nothing but stderr behind it is not an answer, so
            # it is never pinned as one.  `gh` failing is very often the rate
            # limit itself, which is why this takes the cache's failure backoff
            # rather than being re-issued on the next call.
            served["failed"] = {"code": code, "stdout": stdout}
            return None
        payload: object = None
        try:
            payload = json.loads(stdout or "null")
        except ValueError:
            payload = None
        # A non-zero code carrying output *is* an answer: `gh pr checks` exits
        # 8 with the pending checks listed, and that is precisely the read a
        # worker is tempted to sit in a loop on. Caching it with its exit code
        # keeps `_CHECKS_PENDING` intact while making the loop cost nothing.
        return GitHubMetadata(
            {"code": code, "stdout": stdout},
            terminal=code == 0 and is_terminal(decision.group, decision.verb, payload),
        )

    def resolve(*, ignore_backoff: bool = False):
        return _await(
            cache.resolve(
                decision.key,
                fetch,
                force=fresh,
                fresh_after=time.time() if fresh else None,
                ignore_backoff=ignore_backoff,
            )
        )

    lookup = resolve()
    refused = served.get("refused")
    if isinstance(refused, tuple):
        return _refuse(cache, decision, refused[0], environment=environment, cause=refused[1])
    # Nothing came back without this process asking GitHub (#3344): another process is
    # fetching the same read, or its fetch failed within the back-off. Wait for the first
    # rather than refusing, and make our own one call for the second — the quota and
    # session gates above have already passed it.
    waited = lookup.value is None and "failed" not in served and lookup.reason == "leased"
    if waited:
        lookup = cache.wait_for(decision.key, cache.LEASE_S)
    if (
        lookup.value is None
        and "failed" not in served
        and (lookup.reason == "backoff" or (waited and not lookup.reason))
    ):
        lookup = resolve(ignore_backoff=True)
        refused = served.get("refused")
        if isinstance(refused, tuple):
            return _refuse(cache, decision, refused[0], environment=environment, cause=refused[1])
    failed = served.get("failed")
    if isinstance(failed, dict):
        return _emit(failed)
    if lookup.value is None:
        if lookup.reason == "leased":
            why = f"another call for this read was still running after {cache.LEASE_S:.0f} s"
        elif lookup.reason == "backoff" and lookup.failed_s is not None:
            why = f"another call for this read failed {lookup.failed_s:.0f} s ago"
        else:
            why = "GitHub did not answer"
        return _refuse(cache, decision, why, environment=environment, cause=GITHUB)
    if not lookup.complete:
        _note("could not refresh — serving the last cached answer, which may be stale")
    return _emit(lookup.value)


_WORD = re.compile(r"[a-z][a-z-]{0,39}")


def _command_label(decision: Invocation) -> str:
    """The command's name alone, for a log: ``issue view``, ``api``, ``api graphql``.

    Never an endpoint, query or flag value: those can carry a search or a body (#5202
    review), so `gh api` keeps only ``graphql`` and anything not a plain word is dropped.
    """
    group = decision.group if _WORD.fullmatch(decision.group or "") else "?"
    if group == "api":
        return "api graphql" if decision.verb == "graphql" else "api"
    verb = decision.verb if _WORD.fullmatch(decision.verb or "") else ""
    return f"{group} {verb}".strip()


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    call: dict[str, str] = {}
    with sqlite_open.wait_allowance(CACHE_LOCK_WAIT_S) as allowance:
        code = _main(arguments, call)
    if allowance.busy or "stale" in call:
        # One note and one log line per call, however many writes met the lock (#5198).
        if allowance.busy:
            _note(
                "the GitHub cache file is busy (another process holds its lock), so this "
                "call did not wait for it: what it fetched may not be cached, and the call "
                "may not be counted"
            )
        entry = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "kind": "cache-busy",
            "command": call.get("command", "?"),
        }
        if "stale" in call:
            entry["stale"] = call["stale"]
        _log_failure(entry)
    return code


def _main(arguments: list[str], call: dict[str, str]) -> int:
    environment = dict(os.environ)

    # A shim inside a shim inside a shim: the `gh` this shim runs calls back into it
    # (#4505). Refuse before anything else runs, so the loop ends here, once.
    depth = nesting(environment)
    if depth >= MAX_NESTING:
        return refuse_loop(arguments, environment, depth)

    cache = GitHubMetadataCache()

    # Already inside a shim-launched `gh`: never wrap ourselves twice, and never
    # spend a quota probe — only the outermost shim checks the budget.
    if depth:
        return _passthrough(arguments, environment, cache, kind="recursive")

    fresh = environment.get(FRESH_ENV, "").strip() not in ("", "0", "false", "no")
    issue = ""
    close = prepare_close(arguments, environment)
    if close is not None:
        cleaned, issue = close
        fresh = fresh or len(cleaned) != len(arguments)
        arguments = cleaned
    elif FRESH_FLAG in arguments:
        arguments = [part for part in arguments if part != FRESH_FLAG]
        fresh = True

    # Which authority speaks, decided before anything else (#2105, #2289). It has
    # to come first because `credential_identity` keys both the cache and the
    # quota store. A call that names no owner, or an owner with no authority, is
    # refused here: the real `gh` is never reached with whatever this process
    # inherited, and no second identity is tried.
    #
    # The remote is resolved at most once and handed to `classify`, which would
    # otherwise spawn the same `git config` read a second time. A `--repo` flag
    # makes even that unnecessary.
    remote = None if classify_repo_flag(arguments) else repo_identity()
    owner = issue.split("/", 1)[0] if issue else target_owner(arguments, remote=remote)
    try:
        environment = github_identity.environment_for(None, environment, owner=owner)
    except github_identity.Refusal as refusal:
        reason = str(refusal)
        if reason.startswith("no target owner"):
            reason = (
                f"no target owner for gh {' '.join(arguments[:2])}: run it inside a "
                "GitHub checkout or pass --repo owner/name"
            )
        _note(f"refused — github: {reason}. Nothing ran; no other identity is tried.")
        return EXIT_NO_AUTHORITY

    decision = classify(arguments, environment=environment, remote=remote)
    call["command"] = _command_label(decision)
    if decision.kind == "refuse":
        _note(
            f"{decision.reason}. Watching is polling: ask once, act, and let the "
            "next dispatch bring you back."
        )
        return EXIT_REFUSED

    if decision.kind == "write":
        # Never retried: a write's non-zero exit is not proof that nothing landed. The
        # one exception, inside `_issue_create`, is a refusal GitHub gives before writing.
        nested = _nested_link(arguments, environment, cache, remote)
        if nested:
            _note(nested)
            return EXIT_REFUSED
        if issue and _check_completion(issue, environment):
            return EXIT_COMPLETION_CHECK
        if (decision.group, decision.verb) == ("issue", "create"):
            code = _issue_create(arguments, environment, cache, remote)
        else:
            code = _passthrough(arguments, environment, cache, kind="write")
            if (decision.group, decision.verb) == ("issue", "edit") and code == 0:
                _warn_misplaced_label(arguments, remote)
        if decision.invalidates and code == 0 and not cache.try_invalidate(decision.invalidates):
            # Tried with its own wait, never skipped for an earlier lock (#5198).
            _note(
                "the write went through, but the GitHub cache file was locked, so cached "
                "reads of what it changed may be stale until they expire"
            )
            call["stale"] = decision.invalidates
        if (decision.group, decision.verb) == ("pr", "ready") and code == 0:
            _tell_deck_ready(arguments, environment, remote)
        return code

    plain = _view_without_comments(decision, arguments)
    if plain is not None and not sys.stdout.isatty():
        # Off a terminal, `gh issue view --comments` prints the comments and no issue
        # body, so nearly every Work chat read its issue twice (#3584). Print the plain
        # view first, then the comments, both through the cache as any other read. Both
        # are held back until both succeeded: a failed half prints only its own answer,
        # never a body that reads like the whole result.
        plain_decision = classify(plain, environment=environment, remote=remote)
        code, body = _captured(
            lambda: _read(plain_decision, plain, environment, cache, fresh=fresh)
        )
        if code != 0:
            sys.stdout.write(body)
            return code
        code, comments = _captured(
            lambda: _read(decision, arguments, environment, cache, fresh=fresh)
        )
        if code != 0:
            sys.stdout.write(comments)
            return code
        sys.stdout.write(f"{body}\n--- comments ---\n{comments}")
        return 0

    return _read(decision, arguments, environment, cache, fresh=fresh)


#: How far up a parent's own parents are walked to name the top issue (``work_tree.MAX_DEPTH``).
_MAX_PARENT_DEPTH = 8
_API_ISSUE_URL = re.compile(r"^https://api\.github\.com/repos/([^/\s]+)/([^/\s]+)/issues/(\d+)$")


def _parent_of(
    repository: str, number: int, environment: dict[str, str], cache: GitHubMetadataCache
) -> tuple[str, int] | None | bool:
    """The issue's own parent as ``(owner/name, number)``, ``None`` when it has none, or
    ``False`` when its record could not be read. One cached read, as any other."""
    argv = ["api", f"repos/{repository}/issues/{number}"]
    decision = classify(argv, environment=environment, remote=None)
    # Fresh: a parent linked a minute ago must not read as a top issue from the cache.
    notes = io.StringIO()
    with contextlib.redirect_stderr(notes):
        code, stdout = _captured(lambda: _read(decision, argv, environment, cache, fresh=True))
    if "may be stale" in notes.getvalue():
        return False  # a cached answer served for a refused or failed refresh is unread
    try:
        record = json.loads(stdout) if code == 0 else None
    except ValueError:
        record = None
    if not isinstance(record, dict):
        return False
    url = record.get("parent_issue_url")
    match = _API_ISSUE_URL.match(url) if isinstance(url, str) else None
    if match is None:
        return None
    return f"{match.group(1)}/{match.group(2)}".lower(), int(match.group(3))


def _nested_link(
    arguments: list[str],
    environment: dict[str, str],
    cache: GitHubMetadataCache,
    remote: str | None = None,
) -> str:
    """Why linking this sub-issue is refused, or ``""`` to let it through (#5124).

    Refused only when the issue it links under has a parent of its own, as that parent's
    record says; an unread record lets it through, since unknown is never "nested". The
    refusal names the top issue, walked up at most ``_MAX_PARENT_DEPTH`` levels."""
    target = sub_issue_parent(arguments)
    if target is None:
        return ""
    if "{" in target[0]:
        # `gh` fills the placeholders from `--repo`, else `GH_REPO`, else the checkout's remote.
        flag = classify_repo_flag(arguments).lower()
        named = flag if flag.count("/") == 1 else ""
        chosen = str(environment.get("GH_REPO") or "").strip().lower().removeprefix("github.com/")
        named = named or (chosen if chosen.count("/") == 1 else "")
        named = named or _checkout_repository(remote if remote is not None else repo_identity())
        if not named:
            return ""
        owner, _, name = target[0].partition("/")
        target = (
            f"{named.split('/')[0] if owner == '{owner}' else owner}/"
            f"{named.split('/')[1] if name == '{repo}' else name}",
            target[1],
        )
    found = _parent_of(*target, environment, cache)
    if not found:
        return ""
    top, seen, whole = found, {target}, False
    for _ in range(_MAX_PARENT_DEPTH):
        if top in seen:
            break
        seen.add(top)
        above = _parent_of(*top, environment, cache)
        if above is None:
            whole = True
            break
        if above is False:
            break
        top = above
    where = f"{top[0]}#{top[1]}" if whole else f"the top issue above {top[0]}#{top[1]}"
    return (
        f"refused: {target[0]}#{target[1]} is itself a sub-issue of {found[0]}#{found[1]}."
        f" Link this issue under {where} instead: nested sub-issues are not allowed, so the"
        " deck can tell each part's questions to its epic's chat (#5124). Nothing was linked."
    )


def _checkout_repository(remote: str | None) -> str:
    """``owner/name`` of the checkout's GitHub remote, lowercased, or ``""``."""
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", remote or "")
    return f"{match.group(1)}/{match.group(2)}".lower() if match else ""


def _captured(read) -> tuple[int, str]:
    """Run one ``_read`` with its standard output held back: ``(exit code, output)``."""
    held = io.StringIO()
    with contextlib.redirect_stdout(held):
        code = read()
    return code, held.getvalue()


#: Flags that make `gh … view --comments` print something other than plain text.
_FORMATTED_VIEW = frozenset({"--json", "-q", "--jq", "-t", "--template", "-w", "--web"})
_COMMENTS = frozenset({"--comments", "-c"})


def _view_without_comments(decision: Invocation, argv: list[str]) -> list[str] | None:
    """The same `issue view`/`pr view` without ``--comments``, when it asks for comments
    as plain text; ``None`` for anything else. The subcommand is the one ``classify``
    found, so a global flag in front (`gh -R o/r issue view 1 -c`) is still recognised."""
    if (decision.group, decision.verb) not in (("issue", "view"), ("pr", "view")):
        return None
    names = [part.split("=", 1)[0] for part in argv if part.startswith("-")]
    if not _COMMENTS.intersection(names) or _FORMATTED_VIEW.intersection(names):
        return None
    return [part for part in argv if part.split("=", 1)[0] not in _COMMENTS]
