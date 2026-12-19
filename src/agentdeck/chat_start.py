"""Which account, model and checkout a new chat starts on, and its spare worktrees.

Platform helpers for starting an ordinary chat in a project's repository: the accounts a
project lists (``work_accounts``), the one picked for a start and its saved model and
effort, and the spare worktrees kept ready for the next start. Moved out of the old Work
start (#5829) when the deck stopped starting Works itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
import time
import tomllib
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .work_facts import work_finished_at
from .work_side_chat import local_repository_checkout
from .work_workspace import parse_work_id
from .work_workspace_claims import SPARE_PREFIX, GitHost

log = logging.getLogger(__name__)


#: A spare worktree no start took and nothing changed in this long is swept away.
SPARE_SWEEP_AGE_S = 3600.0


#: Whose accounts a person may pick for a Work's agent in New work (#4181). The deck's own
#: choice defaults to Claude (``AUTO_PROVIDERS``): a Codex pool is far smaller.
PICK_PROVIDERS = ("claude_code", "codex")


AUTO_PROVIDERS = ("claude_code",)


def codex_policy(app: Any, repository: str) -> bool | None:
    from .poller_ops import codex_work

    poller = getattr(getattr(app.state, "config", None), "poller", None)
    if not poller or not repository:
        return False
    return codex_work(poller.root, repository)


def work_accounts(
    app: Any, repository: str = "", *, providers: tuple[str, ...] | None = None
) -> list[Any] | None:
    """The accounts this repository's Work may run on, in the project's order.

    The project's own choice: its overlay's ``[worker] account`` and fallbacks, in order,
    keeping only accounts of ``providers`` that may start a chat now. A project that names
    accounts runs only on them, as its Poller would. A readable overlay that names none takes
    every such account the new-chat form would offer. An unreadable overlay fails closed
    (``None``). Automatic selection includes listed Codex accounts only on opt-in.
    New Work picks, Work starts and the usage move (#3362) all choose from
    this list.
    """
    from .poller_ops import project_accounts
    from .providers import PROVIDERS

    inject = getattr(app.state.config, "inject", None)
    if inject is None or not inject.enabled:
        return None
    mixed = False
    preferred: tuple[str, ...] = ()
    poller = getattr(app.state.config, "poller", None)
    if repository and poller is not None:
        try:
            configured, mixed = project_accounts(poller.root, repository)
        except Exception:  # noqa: BLE001 - no configured answer must fail closed
            log.warning("work start: could not read the account choice", exc_info=True)
            return None
        if configured is None:
            log.warning("work start: the account choice for %s is unreadable", repository)
            return None
        preferred = configured
    if providers is None:
        providers = PICK_PROVIDERS if preferred and mixed else AUTO_PROVIDERS
    eligible = [account for account in app.state.accounts if account.provider_id in providers]
    if preferred:
        by_key = {account.key: account for account in eligible}
        eligible = [by_key[key] for key in preferred if key in by_key]
    return [
        account for account in eligible if PROVIDERS[account.provider_id].can_start_session(account)
    ]


def start_account(app: Any, repository: str = "", *, choice: Any = None) -> Any:
    """The account to start this repository's Work on, or ``None``.

    Of the project's own accounts (``work_accounts``), usage balances the choice as it does
    a Poller's new card (#3304).
    """
    from .delivery_scheduling import choose_account
    from .providers.usage import shared_cache_dir

    # Auto's explicit model and effort are chosen from the Claude menu, even
    # when the spelling of an effort is also valid on Codex.
    restricted = choice and (choice.model or choice.effort)
    accounts = work_accounts(app, repository, providers=AUTO_PROVIDERS if restricted else None)
    if not accounts:
        return None
    startable = {account.key: account for account in accounts}
    usage = getattr(app.state.config, "usage", None)
    notes: list[str] = []
    cache = shared_cache_dir(usage.shared_cache_dir) if usage is not None else None
    chosen = choose_account(
        list(startable),
        cache,
        notes,
        cold=True,
        planned_resets=app.state.db.planned_resets(),
    )
    for note in notes:
        log.info("work start: %s", note)
    if chosen and codex_policy(app, repository):
        from .poller_engine.github import account_refusal_detail

        if account_refusal_detail(cache, chosen)[0]:
            return None
    return startable.get(chosen)


def chosen_account(app: Any, repository: str, choice: Any = None) -> Any:
    """The account this Work's start runs on: the one picked in New work (#4181), else
    ``start_account``'s. A picked account that may not start this repository's chat now is
    ``None``: the start waits for it rather than running elsewhere."""
    if choice is None or not choice.account_key:
        return start_account(app, repository, choice=choice)
    for account in work_accounts(app, repository, providers=PICK_PROVIDERS) or ():
        if account.key == choice.account_key:
            return account
    log.warning("work start: the picked account %s may not start a chat now", choice.account_key)
    return None


def with_project_model(app: Any, repository: str, choice: Any = None) -> Any:
    """``choice`` with the project's own default model where the press picked none (#4723).

    The same ``choice`` back when it names a model already, the project sets none
    (``poller_ops.work_models``), or the provider the Work starts on (the picked account's,
    else the deck's own) does not offer it: a mistyped model says so in the log and is
    never saved, and a Codex pick is left alone. Only the Work's own agent starts through a
    choice, so a reviewer or helper never gets the project's model.
    """
    from .db import StartChoice
    from .poller_ops import work_models
    from .providers import PROVIDERS

    if choice is not None and choice.model:
        return choice
    poller = getattr(app.state.config, "poller", None)
    if poller is None:
        return choice
    try:
        model = work_models(poller.root).get(repository.lower(), "")
    except Exception:  # noqa: BLE001 - an unreadable setting is the account's default
        log.warning("work start: could not read the project model", exc_info=True)
        return choice
    if not model:
        return choice
    picked = choice.account_key if choice is not None else ""
    provider_id = picked.split(":", 1)[0] if picked else AUTO_PROVIDERS[0]
    provider = PROVIDERS.get(provider_id)
    if provider is None or not provider.is_valid_model(model):
        if provider_id == AUTO_PROVIDERS[0]:
            log.warning("work start: %s's project model “%s” is not offered", repository, model)
        return choice
    return (choice or StartChoice())._replace(model=model)


def chosen_options(app: Any, account: Any, choice: Any = None) -> dict[str, str | None]:
    """``start_new``'s model and effort for a Work starting on ``account`` with ``choice``.

    Each one ``choice`` leaves blank, or names but the account's provider does not offer, is
    the account's saved new-chat default (#5735); with none saved it is ``None``, the CLI's
    own setting. The saved default is never written into ``choice``: it is no one's pick for
    the Work, so a later move uses the new account's.
    """
    from .providers import PROVIDERS
    from .web.account_settings import saved_chat_defaults

    provider = PROVIDERS[account.provider_id]
    saved = saved_chat_defaults(app.state.db, account)
    model = getattr(choice, "model", "") or ""
    effort = getattr(choice, "effort", "") or ""
    return {
        "model": model if model and provider.is_valid_model(model) else saved.model,
        "effort": effort if effort and provider.is_valid_effort(effort) else saved.effort,
    }


def session_start_choice(app: Any, session_key: str) -> Any:
    """What New work picked for the Work this chat is the own agent of, or None (#4181).

    A usage move reads it: a picked account is never left. Only the Work's own agent chat, on
    any leg, is bound by it: a reviewer or helper chat joined to the Work chooses for itself.
    The agent chat may later join other Works too (a v2 asked of the same chat); the pick is
    still its own Work's."""
    state = app.state.app_state
    db = app.state.control_db
    try:
        chat = state.chat_identity_key(session_key)
        owned = [
            ref.work_id
            for ref in state.work_projection().works_chat_joined(chat)
            if (own := db.work_agent_chat(ref.work_id)) and state.chat_identity_key(own) == chat
        ]
    except Exception:  # noqa: BLE001 - an unreadable Work is the deck's own choice
        log.exception("work start: could not read the Work of %s", session_key)
        return None
    # The agent of two Works (two started in one chat) has no one pick to follow.
    return db.work_start_choice(owned[0]) if len(owned) == 1 else None


def _resolved(path: str) -> str:
    try:
        return str(Path(path).expanduser().resolve()) if path else ""
    except (OSError, RuntimeError):
        return path


def _overlay_checkouts(poller_root: str | Path) -> list[str]:
    """Every checkout a Poller overlay names (``[checkouts]``): where a project's code lives."""
    found: list[str] = []
    for path in sorted(Path(poller_root).expanduser().glob("instances/*/overlay.toml")):
        try:
            checkouts = tomllib.loads(path.read_text()).get("checkouts")
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if isinstance(checkouts, dict):
            found.extend(value for value in checkouts.values() if isinstance(value, str))
    return found


def default_branch(main: str) -> str:
    """The main checkout's ``origin/HEAD`` branch (``master``), or "" when it cannot be read."""
    try:
        done = subprocess.run(
            ["git", "-C", main, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    ref = done.stdout.strip() if done.returncode == 0 else ""
    return ref.removeprefix("origin/") if ref.startswith("origin/") else ""


def exclude_worktrees(main: str) -> None:
    """Keep ``.worktrees/`` out of the main checkout's status, locally (``info/exclude``)."""
    info = Path(main) / ".git" / "info"
    exclude = info / "exclude"
    try:
        if not (Path(main) / ".git").is_dir():
            return
        lines = exclude.read_text().splitlines() if exclude.exists() else []
        if any(
            line.strip() in {".worktrees", ".worktrees/", "/.worktrees", "/.worktrees/"}
            for line in lines
        ):
            return
        info.mkdir(exist_ok=True)
        with exclude.open("a") as handle:
            if lines and lines[-1].strip():
                handle.write("\n")
            handle.write(".worktrees/\n")
    except OSError:
        log.warning("work start: could not exclude .worktrees in %s", main, exc_info=True)


def checkout_candidates(app: Any) -> list[str]:
    """Folders on this host that may be a checkout: the Poller overlays' checkouts first, then
    the folders the side chat's start reads."""
    found = _overlay_checkouts(app.state.config.poller.root)
    found += [
        app.state.config.inject.new_chat_default_cwd or "",
        app.state.db.load_manual_new_chat_cwd() or "",
    ]
    found.extend(sorted({str(item.cwd) for item in app.state.app_state.all_sessions() if item.cwd}))
    return found


async def pull_request_clones(app: Any, pulls: Iterable[Any], covered: Iterable[str]) -> list[str]:
    """A local clone of each pull request's repository that ``covered`` does not name.

    When the issue is on one repository and the code in another, nothing being read is a
    checkout of the pull request's repository, so its branch's worktree is looked for from
    a clone of it (#3129). The Work page and a chat's diff pane both need this (#3295).
    """
    have = {repository.lower() for repository in covered if repository}
    missing = {
        pull.repository.lower()
        for pull in pulls
        if pull.repository and pull.head_branch and pull.repository.lower() not in have
    }
    if not missing:
        return []
    candidates = checkout_candidates(app)
    clones = []
    for repository in sorted(missing):
        clone = await asyncio.to_thread(local_repository_checkout, repository, candidates)
        if clone:
            clones.append(clone)
    return clones


def make_spare_worktree(main: str) -> str:
    """A new ``.worktrees/work-spare-<hex>`` of ``main``, detached at a fresh base; or "".

    Runs Git, so callers keep it off the event loop. Sweeps the checkout's old untaken spares
    first, so one a restart or a refused filing left behind does not stay forever.
    """
    base = default_branch(main)
    if not base:
        log.warning("work spare: the default branch of %s could not be read", main)
        return ""
    exclude_worktrees(main)
    sweep_spare_worktrees(main)
    path = str(Path(main) / ".worktrees" / f"{SPARE_PREFIX}{uuid.uuid4().hex[:8]}")
    error = GitHost().create_spare(main, path, base)
    if error:
        log.warning("work spare: could not make %s: %s", path, error)
        return ""
    return path


def remove_spare_worktree(path: str) -> None:
    """Remove a spare worktree no start took: only clean and still detached (#3590)."""
    host = GitHost()
    if not Path(path).exists():
        return
    if host.current_branch(path) or host.changed(path):
        log.info("work spare: %s is in use now; kept", path)
        return
    removed, why = host.remove(path)
    if not removed:
        log.warning("work spare: could not remove %s: %s", path, why)


def sweep_spare_worktrees(main: str, *, now: float | None = None) -> None:
    """Remove ``main``'s spare worktrees untouched for ``SPARE_SWEEP_AGE_S``, never one in use.

    An adopted spare is on its Work's branch, and one an agent changed is dirty: both stay.
    """
    now = time.time() if now is None else now
    try:
        spares = sorted((Path(main) / ".worktrees").glob(f"{SPARE_PREFIX}*"))
    except OSError:
        return
    for path in spares:
        try:
            old = now - path.stat().st_mtime > SPARE_SWEEP_AGE_S
        except OSError:
            continue
        if old and not path.is_symlink():
            remove_spare_worktree(str(path))


#: A closed issue's Work keeps its worktrees this long, for a follow-up in its chat (#4148).
RELEASE_CLOSED_AFTER = timedelta(days=3)
#: Removing a worktree can take a while on a busy disk.
RELEASE_IDLE_TIMEOUT_S = 120.0
#: The runtime's claim routes (``work_workspace_claims``).
RELEASE_PATH = "/work-workspaces/release"
RELEASE_IDLE_PATH = "/work-workspaces/release-idle"
CLAIMS_PATH = "/work-workspaces/claims"


def start_action_id(work_id: str) -> str:
    """The one action id, and session token, a Work's deck start may ever use."""
    return "work-start-" + hashlib.sha256(work_id.encode()).hexdigest()[:20]


#: Whose accounts a person may pick for a Work's agent in New work (#4181). The deck's own
#: choice defaults to Claude (``AUTO_PROVIDERS``): a Codex pool is far smaller.


async def release_work_worktrees(app: Any, work_id: str) -> None:
    """The Work finished: ask the runtime to give back the worktrees it claimed (#3274).

    Best effort. The runtime keeps a dirty, unpushed or busy one with its reason and retries
    it; this never fails the Finish that called it.
    """
    client = getattr(app.state, "runtime_http", None)
    if client is None:
        return
    try:
        response = await client.post(RELEASE_PATH, json={"work_id": work_id})
        answer = response.json() if response.content else None
    except Exception:  # noqa: BLE001 - the Finish stands; the claim stays to release later
        log.warning("work finish: could not release %s's worktrees", work_id, exc_info=True)
        return
    for item in answer.get("released", ()) if isinstance(answer, dict) else ():
        if isinstance(item, dict) and not item.get("released"):
            log.info("work finish: %s kept: %s", item.get("path"), item.get("pending"))


async def release_closed_work_worktrees(app: Any, now: datetime | None = None) -> dict[str, Any]:
    """Give back idle worktrees of Works whose issue closed ``RELEASE_CLOSED_AFTER`` ago (#4148).

    Only a person's Finish released a claim, and agents close their own issues, so finished
    Works held about 5 GB more each day with no cleanup allowed near them. The close time is
    the cached issue record's: a Work with no record, or a reopened one, keeps its worktrees.
    """
    client = app.state.runtime_http
    response = await client.get(CLAIMS_PATH)
    response.raise_for_status()
    refs = {
        claim["work_id"]: parse_work_id(claim["work_id"])
        for claim in response.json()["claims"]
        if not claim.get("release_requested_at")
    }
    known = {work_id: ref for work_id, ref in refs.items() if ref is not None}
    records = await asyncio.to_thread(
        app.state.issues.cached_issues, [(ref.repository, ref.number) for ref in known.values()]
    )
    cutoff = (now or datetime.now(UTC)) - RELEASE_CLOSED_AFTER
    released = 0
    kept: dict[str, str] = {}
    for work_id, ref in sorted(known.items()):
        closed_at = work_finished_at(records.get((ref.repository, ref.number)))
        if closed_at is None or closed_at > cutoff:
            continue
        answer = await client.post(
            RELEASE_IDLE_PATH, json={"work_id": work_id}, timeout=RELEASE_IDLE_TIMEOUT_S
        )
        answer.raise_for_status()
        body = answer.json()
        released += sum(1 for item in body["released"] if item.get("released"))
        if body["kept"]:
            kept[work_id] = body["kept"]
    return {"released": released, "kept": kept}
