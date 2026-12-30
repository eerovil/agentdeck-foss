"""Which accounts, model and checkout a Work's or a project's new chat starts on.

Platform helpers for a start in a project's repository: the accounts its Works may run on
(``work_accounts``), its model and effort, and what New work picked for it. Moved out of the
old Work start (#5829).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import tomllib
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .work_facts import work_finished_at
from .work_workspace import local_repository_checkout, parse_work_id

log = logging.getLogger(__name__)


#: Whose models New work's form offers for Auto: a model or effort picked without an account
#: keeps the Work on Claude (``accounts.candidates``).
AUTO_PROVIDERS = ("claude_code",)


def listed_accounts(app: Any, repository: str = "", choice: Any = None) -> list[Any]:
    """The accounts this repository's Work may run on, preferred first: the Work
    Controller's own list (``work_controller.accounts.candidates``), kept to what ``choice``
    picked."""
    from .work_controller.accounts import candidates

    managed = getattr(getattr(app.state.config, "work_controller", None), "repositories", ())
    repo = next((r for r in managed if r.repository.lower() == repository.lower()), None)
    by_key = {account.key: account for account in app.state.accounts}
    return [by_key[key] for key in candidates(repo, list(by_key), choice) if key in by_key]


def work_accounts(app: Any, repository: str = "", choice: Any = None) -> list[Any]:
    """``listed_accounts`` that may start a chat now. New work's start and the usage move
    (#3362) choose from it."""
    from .providers import PROVIDERS

    if not getattr(getattr(app.state.config, "inject", None), "enabled", False):
        return []
    listed = listed_accounts(app, repository, choice)
    return [a for a in listed if PROVIDERS[a.provider_id].can_start_session(a)]


def with_project_model(app: Any, repository: str, choice: Any) -> Any:
    """``choice`` with the project's own default model where the press picked none (#4723).

    The same ``choice`` back when it names a model already, the project sets none
    (``poller_ops.work_models``), or the account it starts on does not offer it: a mistyped
    model says so in the log and is never saved, and a Codex account is left alone. Only the
    Work's own agent starts through a choice, so a reviewer or helper never gets it.
    """
    from .poller_ops import work_models
    from .providers import PROVIDERS

    poller = getattr(app.state.config, "poller", None)
    if choice.model or poller is None:
        return choice
    try:
        model = work_models(poller.root).get(repository.lower(), "")
    except Exception:  # noqa: BLE001 - an unreadable setting is the account's default
        log.warning("work start: could not read the project model", exc_info=True)
        return choice
    provider_id = choice.account_key.partition(":")[0]
    provider = PROVIDERS.get(provider_id)
    if not model or provider is None:
        return choice
    if not provider.is_valid_model(model):
        if provider_id == AUTO_PROVIDERS[0]:
            log.warning("work start: %s's project model “%s” is not offered", repository, model)
        return choice
    return choice._replace(model=model)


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
    A failed read raises, so the move waits rather than leave an account someone picked."""
    from .web.routes_controller import store_of

    chat = app.state.app_state.chat_for_session(session_key)
    store = store_of(app)
    owned = store.works_of_session(session_key, chat.chat_id if chat is not None else "")
    # The agent of two Works (two started in one chat) has no one pick to follow.
    return store.start_choice(owned[0]) if len(owned) == 1 else None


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
