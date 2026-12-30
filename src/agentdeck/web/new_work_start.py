"""New work starts its agent while GitHub creates the issue (#5868, spec section 3).

Only in a repository the Work Controller manages with dispatch on; elsewhere New work only
files the issue. The press's record (``WorkStore.note_new_work``) keeps what a retry of the
create needs and what the start gave.

- The start runs beside the create: a checkout of its own (``.worktrees/new-work-<id>`` on
  ``agent/new-work-<id>``, as the issue has no number yet) and the agent, under the session
  token ``wc-new:<press>``. Its account is chosen as every other start's is (``choose``,
  #6838), once, and written on the press's record before anything is sent.
- The moment the issue exists, it becomes the Work's start (``WorkStore.link_new_work``), so
  the Controller never sends a second one; a start that then turns out refused is handed
  back to the Controller (``WorkStore.finish_new_work``), which starts its own.
- A create that failed or got no answer leaves the agent running; a retry looks the issue up
  once by the body's marker, and creates it only when none carries it. A claim on the press
  keeps a retry and a create from running at once. Nothing retries by itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from typing import Any

from .. import new_work
from ..checkout_refresh import refresh_for_start
from ..db import StartChoice
from ..pending_events import refused_before_write
from ..work_controller.controller import prepare_worktree
from ..work_controller.first_message import first_message

log = logging.getLogger(__name__)

#: How long a create of one press holds its claim: GitHub's timeout and some margin.
FILING_CLAIM_S = new_work.CREATE_TIMEOUT_S + 30.0

#: Starts still running after their receipt was sent, held so none is collected.
_STARTS: set[asyncio.Task] = set()


def controller_repo(config: Any, repository: str) -> tuple[Any, Any] | None:
    """``(repository, the one its pull requests go into or None)`` where New work starts its
    agent early: managed by an enabled Controller that dispatches, with a checkout.
    Else None, and New work only files the issue."""
    wc = getattr(config, "work_controller", None)
    if wc is None or not wc.enabled or not wc.dispatch:
        return None
    repos = {r.repository.lower(): r for r in wc.repositories}
    repo = repos.get(repository.lower())
    if repo is None or not repo.checkout:
        return None
    return repo, repos.get(repo.workspace.lower()) if repo.workspace else None


def token_of(press: str) -> str:
    return f"wc-new:{press}"


def folder_of(press: str) -> str:
    # The press id is the client's; a hash keeps the folder name short and plain.
    return "new-work-" + hashlib.sha256(press.encode()).hexdigest()[:12]


def pick_refusal(request: Any, repo: Any, repository: str, choice: StartChoice) -> str:
    """Why a Work of ``repository`` cannot run on what the form picked, or empty. Asked before
    anything is filed: a pick is refused, never quietly changed (#6838). ``repo`` is
    ``controller_repo``'s answer."""
    from ..chat_start import work_accounts
    from ..providers import PROVIDERS

    if repo is None:
        return (
            "no agent is started from this deck for that repository, so the picked account,"
            " model or effort would be dropped; file it without one"
        )
    accounts = work_accounts(request.app, repository, choice)
    if not accounts:
        what = choice.account_key or "any account with that model or effort"
        return f"{what} cannot start a job of {repository} now; pick another or Auto"
    provider = PROVIDERS[accounts[0].provider_id]
    if choice.model and not provider.is_valid_model(choice.model):
        return f"{accounts[0].key} does not offer the model {choice.model}"
    if choice.effort and not provider.is_valid_effort(choice.effort):
        return f"{accounts[0].key} does not offer the effort {choice.effort}"
    return ""


def choose(request: Any, repository: str, choice: StartChoice | None = None) -> tuple[str, str]:
    """``(account, "")``: the one with the most room of those ``repository``'s Works may run on
    (#6838), or the one that clears first when every one is full. ``("", why)`` when none can
    start now, or the one a person picked is full: that start waits for it (#4181). Never
    raises: a press without an account starts nothing, and the Controller starts its Work."""
    from ..chat_start import work_accounts
    from ..providers.usage import shared_cache_dir
    from ..work_controller.accounts import AccountChooser

    state = request.app.state
    try:
        order = [account.key for account in work_accounts(request.app, repository, choice)]
        cache = shared_cache_dir(state.config.usage.shared_cache_dir)
        chooser = AccountChooser(lambda: order, lambda: cache, state.db.planned_resets)
        picked = bool(choice and choice.account_key)
        account, why = chooser.pick(order, wait_when_full=picked)
    except Exception:  # noqa: BLE001 - see above
        log.exception("new work: no account could be chosen for %s", repository)
        return "", "the accounts' usage could not be read"
    if not account:
        log.warning("new work: no account for %s: %s", repository, why)
    return account, why


def start_detail(repo: Any, press: str, account: str = "") -> dict:
    """What the Work's start records for this agent: the Controller reads its branch, checkout
    and token from it."""
    from pathlib import Path

    name = folder_of(press)
    return {
        "account": account,
        "checkout": repo.checkout,
        "cwd": str(Path(repo.checkout).expanduser() / ".worktrees" / name),
        "branch": f"agent/{name}",
        "token": token_of(press),
    }


async def start_agent(
    request: Any,
    repo: Any,
    into: Any,
    press: str,
    body: str,
    *,
    brief: str = "",
    chosen: str | None = None,
    choice: StartChoice | None = None,
) -> dict:
    """Prepare the checkout and start the agent. ``early``: ``started``, ``uncertain`` (it may
    have started) or ``none`` (nothing started, with ``reason``). ``brief`` is said instead of a
    Work's own (#6480). ``chosen`` is the account a press recorded; None chooses one here.
    ``choice`` is what its form picked."""
    from ..providers import PROVIDERS
    from .deps import get_accounts, get_injector
    from .routes_controller import start_options

    if chosen is None:
        chosen, _why = choose(request, repo.repository)
    detail = start_detail(repo, press, chosen)
    account = next((a for a in get_accounts(request) if a.key == chosen), None)
    provider = PROVIDERS.get(account.provider_id) if account is not None else None
    if account is None or provider is None:
        return {"early": "none", "reason": f"no {chosen or 'account'} to start it on"}
    try:
        cwd = await prepare_worktree(repo, 0, name=folder_of(press), branch=str(detail["branch"]))
    except Exception as exc:  # noqa: BLE001 - nothing started: the Controller starts it
        return {"early": "none", "reason": f"checkout: {exc}"[:300]}
    options = start_options(request, account, repo.repository, choice)
    text = brief or first_message("", repo, into, branch=str(detail["branch"]), asked=body)
    injector = get_injector(request)
    try:
        result = await injector.start_new(
            account,
            provider,
            cwd,
            text,
            model=options["model"],
            effort=options["effort"],
            client_action_id=detail["token"],
            session_token=str(detail["token"]),
            role="work",
            # A person pressed it, so a full account does not refuse it (#559, #6022).
            past_cap=True,
        )
        if result.accepted:
            # Only queued so far: the runtime can still refuse it (#6022).
            result = await injector.new_start_answer(account.key)
    except Exception as exc:  # noqa: BLE001 - it may have started: the token tells
        log.exception("new work: the early start of %s gave no answer", press)
        return {"early": "uncertain", "reason": type(exc).__name__}
    if result is None:
        return {"early": "uncertain", "reason": "the runtime gave no answer"}
    if result.accepted:
        refresh_for_start(request.app.state.config, repo.repository)
        return {"early": "started"}
    if not refused_before_write(result):
        return {"early": "uncertain", "reason": str(result.reason or "")}
    return {"early": "none", "reason": str(result.reason or "the runtime refused it")}


def begin(
    request: Any,
    store: Any,
    repo: Any,
    into: Any,
    press: str,
    fields: dict,
    body: str,
    *,
    spec_only: bool,
    choice: StartChoice,
) -> str:
    """Record the press and start its agent beside the create, holding the press's filing
    claim. Returns the claim's holder, for ``end_filing``. With no account to start it on now,
    nothing starts here: the record says why (``waits``) and the Controller starts it."""
    account, waits = choose(request, repo.repository, choice)
    record = {**fields, "body": body, **start_detail(repo, press, account)}
    record |= {"early": "pending" if account else "none", "waits": waits}
    if any(choice):
        record["choice"] = choice._asdict()
    store.note_new_work(press, repo.repository, record)
    holder = uuid.uuid4().hex
    store.claim(f"nw-file:{press}", holder, FILING_CLAIM_S, _now())
    if not account:
        return holder
    # The agent starts before it can read the label. Keep the saved filing body intact.
    if spec_only:
        body = f"Spec-only Work. Write a proposal first and wait for approval.\n\n{body}"
    task = asyncio.get_running_loop().create_task(
        _run_start(request, store, repo, into, press, body, account, choice)
    )
    _STARTS.add(task)
    task.add_done_callback(_STARTS.discard)
    return holder


async def _run_start(
    request: Any,
    store: Any,
    repo: Any,
    into: Any,
    press: str,
    body: str,
    account: str,
    choice: StartChoice,
) -> None:
    try:
        outcome = await start_agent(request, repo, into, press, body, chosen=account, choice=choice)
    except Exception as exc:  # noqa: BLE001 - unknown: kept as may-have-started
        log.exception("new work: the early start of %s failed", press)
        outcome = {"early": "uncertain", "reason": type(exc).__name__}
    if outcome["early"] != "started":
        log.warning("new work: early start of %s: %s", press, outcome)
    store.finish_new_work(press, outcome)


def link(store: Any, press: str, issue_url: str) -> str:
    """The issue exists: make the early agent its Work's start. Empty, or why not."""
    number = issue_url.rstrip("/").rsplit("/", 1)[-1]
    repository = issue_url.split("github.com/", 1)[-1].rsplit("/issues/", 1)[0]
    why = store.link_new_work(press, f"{repository}#{number}")
    if why:
        log.warning("new work: %s not linked to %s: %s", press, issue_url, why)
    return why


async def retry(store: Any, press: str) -> tuple[new_work.Outcome, str]:
    """File a press's issue again: one lookup by its marker first, then a create only if no
    issue carries it. Linked once it exists. Returns the outcome and, when the issue exists
    but its Work could not be linked to the early agent, why not (two agents may run)."""
    found = store.new_work(press)
    if found is None:
        return new_work.Outcome("failed", "this press has nothing to file again"), ""
    data = found.result
    if found.outcome == "done":
        issue = str(data.get("issue") or "")
        repository, _, number = issue.partition("#")
        return new_work.Outcome(
            "done", f"Already filed {issue}", f"https://github.com/{repository}/issues/{number}"
        ), ""
    repository = str(data.get("repository") or "")
    holder = uuid.uuid4().hex
    if not store.claim(f"nw-file:{press}", holder, FILING_CLAIM_S, _now()):
        return (
            new_work.Outcome("uncertain", "a filing of it is under way; look again shortly"),
            "",
        )
    try:
        url = await new_work.find_by_marker(repository, press)
        if url is None:
            return new_work.Outcome("failed", "GitHub could not be read, so nothing was filed"), ""
        if url:
            outcome = new_work.Outcome("done", f"Found it filed: {_ref(url)}", url)
        else:
            outcome = await new_work.create(
                repository,
                title=str(data.get("title") or ""),
                body=str(data.get("body") or ""),
                labels=[str(x) for x in data.get("labels") or ()],
                assignee=str(data.get("assignee") or ""),
            )
        why = link(store, press, outcome.url) if outcome.state == "done" else ""
        return outcome, why
    finally:
        store.drop(f"nw-file:{press}", holder)


def end_filing(store: Any, press: str, holder: str) -> None:
    store.drop(f"nw-file:{press}", holder)


def _ref(url: str) -> str:
    repository, _, number = url.split("github.com/", 1)[-1].partition("/issues/")
    return f"{repository}#{number}"


def _now() -> float:
    import time

    return time.time()
