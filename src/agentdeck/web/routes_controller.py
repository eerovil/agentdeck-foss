"""The web's side of the Work Controller (#5822).

Two kinds of route:

- ``/internal/controller/*``: what the services process asks the web to do, since only the
  web holds the runtime's injector and the live chats. Each call carries the key the
  services process wrote at its start (``work_controller.runner.caller_key_path``).
- The Work agent's commands (create or attach its pull request, report Ready, ask for a
  review) and a reviewer's ``deck-request``, passed on to the services process, which holds
  the Controller. A refusal comes back as 409 with its reason.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hmac
import logging
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from ..checkout_refresh import refresh_for_start
from ..db import StartChoice
from ..inject import AT_CAPACITY
from ..models import PullRequestRef
from ..pending_events import refused_before_write
from ..services_link import (
    ServicesUnavailable,
    ServicesUncertain,
    SocketTransport,
    services_socket_path,
)
from ..work_controller.accounts import review_provider
from ..work_controller.runner import KEY_HEADER, WEB_PREFIX, caller_key_path
from ..work_controller.store import WorkStore
from .deps import (
    get_accounts,
    get_config,
    get_injector,
    get_state,
    require_access,
    resolve_chat_key,
)

log = logging.getLogger(__name__)

router = APIRouter()


# --- the services process's calls --------------------------------------------------------


def _caller(request: Request) -> None:
    given = request.headers.get(KEY_HEADER, "")
    try:
        key = caller_key_path(get_config(request)).read_text(encoding="utf-8").strip()
    except OSError:
        key = ""
    if not key or not hmac.compare_digest(given.encode(), key.encode()):
        raise HTTPException(status_code=403, detail="not the services process")


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="the body must be a JSON object")
    return body


def controller_store(request: Request) -> WorkStore:
    """The Work Controller's records, as the web reads them (one store per app)."""
    return store_of(request.app)


def store_of(app) -> WorkStore:
    store = getattr(app.state, "controller_store", None)
    if store is None:
        store = app.state.controller_store = WorkStore(app.state.config.history.db_path)
    return store


def start_options(
    request: Request, account, repository: str, choice: StartChoice | None = None
) -> dict[str, str | None]:
    """Helps the agent: a Work agent starts on the model and effort picked for it in New
    work (``choice``, #4181), else its project's Work model, else the account's saved New chat
    ones (#4723, #5735). ``repository`` is the Work's, empty for a reviewer."""
    from .. import chat_start

    app = request.app
    if getattr(app.state, "db", None) is None:
        return {"model": None, "effort": None}
    if repository:
        choice = (choice or StartChoice())._replace(account_key=account.key)
        choice = chat_start.with_project_model(app, repository, choice)
    return chat_start.chosen_options(app, account, choice)


@router.post(f"{WEB_PREFIX}/start_chat")
async def start_chat(request: Request) -> dict:
    """Start the Work agent's or a reviewer's chat under its attempt id.

    The attempt goes from ``new`` to ``sent`` here, just before the runtime gets it: an
    attempt another call already sent is not sent again. ``refused`` means the deck refused
    it before anything was written, so the services process may record it as refused. A start
    the runtime refused because the account is full goes back to ``new`` (#6022, #6887)."""
    _caller(request)
    body = await _body(request)
    attempt = str(body.get("attempt") or "")
    account_key = str(body.get("account") or "")
    cwd = Path(str(body.get("cwd") or ""))
    role = str(body.get("role") or "")
    if not attempt.startswith(("wc-start:", "wc-review:")):
        raise HTTPException(status_code=400, detail="not a Controller attempt")
    # A review runs under its attempt's one-time token (#5838); a Work chat under its id.
    token = str(body.get("token") or "") if attempt.startswith("wc-review:") else attempt
    found = controller_store(request).attempt(attempt)
    stored = str(found[1].result.get("token") or attempt) if found is not None else ""
    if not token or not hmac.compare_digest(stored.encode(), token.encode()):
        raise HTTPException(status_code=400, detail="the token is not this attempt's own")
    account = next((a for a in get_accounts(request) if a.key == account_key), None)
    if account is None:
        return {
            "sent": False,
            "refused": True,
            "started": False,
            "why": f"no {account_key or 'account'} on this deck",
        }
    # Helps the agent: reviews run on one provider (Claude, or Codex on a deck without it,
    # #6064), so a review never starts on an account it cannot run on. A Work agent
    # runs on its project's account (#5823); a design reviewer on Astra runs on Codex (#5943,
    # the owner's ``astra_design``).
    astra = role == "design" and bool(body.get("model"))
    reviews_on = review_provider(a.key for a in get_accounts(request))
    if role != "work" and not astra and account.provider_id != reviews_on:
        why = f"{account.key} is a {account.provider_id} account; reviews run on {reviews_on}"
        return {"sent": False, "refused": True, "started": False, "why": why}
    from ..providers import PROVIDERS

    provider = PROVIDERS.get(account.provider_id)
    if provider is None or not cwd.is_absolute() or not cwd.is_dir():
        why = f"no provider for {account.key}" if provider is None else f"no folder {cwd}"
        return {"sent": False, "refused": True, "started": False, "why": why}
    from ..work_controller.policy import issue_of

    work = found[0] if found and role == "work" else ""
    options = start_options(
        request,
        account,
        issue_of(work).partition("#")[0] if work else "",
        controller_store(request).start_choice(work) if work else None,
    )
    if astra:
        options = {"model": str(body["model"]), "effort": str(body.get("effort") or "") or None}
    # Helps the agent (#6003): a runtime that is restarting refuses before the attempt is
    # spent, so the Controller tries it again. Nothing is awaited from here to the start.
    injector = get_injector(request)
    if why := injector.start_refusal(provider, account):
        return {"sent": False, "refused": True, "started": False, "why": why}
    store = controller_store(request)

    def still_so() -> bool:
        """Stops a review's late start in a folder the Controller took back (#6764), and a
        Work's start on an account a person's pick has just replaced (#6838)."""
        row = store.attempt(attempt)
        if row is None or row[1].result.get("cwd", str(cwd)) != str(cwd):
            return False
        return not work or row[1].result.get("account", account_key) == account_key

    if not store.mark_sent(attempt, {"sent_at": time.time()}, check=still_so, durable=True):
        return {"sent": False, "started": None, "why": "already sent"}
    try:
        result = await injector.start_new(
            account,
            provider,
            cwd,
            str(body.get("text") or ""),
            model=options["model"],
            effort=options["effort"],
            client_action_id=attempt,
            session_token=token,
            # Every other start is a code or design reviewer's (#6669).
            role="work" if role == "work" else "reviewer",
        )
        if result.accepted:
            # Only queued so far: the runtime can still refuse it (#6022).
            result = await injector.new_start_answer(account.key)
    except Exception as exc:  # noqa: BLE001 - it may have started: the binding tells
        log.exception("work controller: start of %s gave no answer", attempt)
        return {"sent": True, "started": None, "why": f"{type(exc).__name__}"}
    if result is None:
        return {"sent": True, "started": None, "why": "the runtime gave no answer"}
    if result.accepted:
        started = True
        if work:
            # Helps the agent (#6396): its project's shared checkouts, in the background.
            refresh_for_start(get_config(request), issue_of(work).partition("#")[0])
    elif not refused_before_write(result):
        started = None  # the runtime may have begun it: the token's binding tells
    else:
        started = False  # a refusal that wrote nothing
        why = str(result.reason or "")
        if why == AT_CAPACITY and controller_store(request).unsend(attempt):
            why = f"{account.key} has every chat place taken ({why})"
            return {"sent": False, "refused": True, "started": False, "why": why}
    return {"sent": True, "started": started, "why": str(result.reason or "")}


@router.post(f"{WEB_PREFIX}/questions")
async def sync_questions(request: Request) -> dict:
    from .question_mirror import reconcile

    _caller(request)
    await reconcile(request, controller_store(request), **await _body(request))
    return {}


@router.post(f"{WEB_PREFIX}/status")
async def status(request: Request) -> dict:
    """Each token's chat: its session key and chat id."""
    _caller(request)
    body = await _body(request)
    state = get_state(request)
    out: dict[str, dict] = {}
    for token in list(body.get("tokens") or [])[:200]:
        key = state.session_key_for_token(str(token))
        # No chat known yet: say so, never stand a session key in for a chat id.
        chat = state.chat_for_session(key) if key else None
        out[str(token)] = {
            "session_key": key or "",
            "chat_id": chat.chat_id if chat is not None else "",
        }
    return out


# --- the agents' commands ----------------------------------------------------------------


def _link(request: Request):
    link = getattr(request.app.state, "controller_link", None)
    if link is None:
        config = get_config(request)
        link = SocketTransport(lambda: services_socket_path(config))
        request.app.state.controller_link = link
    return link


async def controller_call(request: Request, method: str, **kwargs):
    """One Controller command; its refusal is a 409 with the reason."""
    try:
        return await _link(request).call("controller", method, (), kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ServicesUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except ServicesUncertain as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503, detail=f"the Work Controller gave no answer ({exc})"
        ) from None


def chat_of(request: Request, session_key: str, body: dict | None = None) -> dict[str, str]:
    """The calling chat, and the Work its hand-over names, as each command takes them.

    The Controller settles the Work, by the rule of every report (``chat_jobs``). A name goes
    along only when given: a Controller older than #6734 does not take one."""
    key, _session = resolve_chat_key(request, session_key)
    chat = get_state(request).chat_for_session(key)
    named = str((body or {}).get("work_id") or request.query_params.get("work_id") or "")
    caller = {"session_key": key, "chat_id": chat.chat_id if chat is not None else ""}
    return {**caller, "work_id": named} if named else caller


@router.post(
    "/api/sessions/{session_key}/work/pull-requests", dependencies=[Depends(require_access)]
)
async def work_pull_request(request: Request, session_key: str) -> dict:
    """Create a pull request of the Work and join it to the Work (``head``, ``title``,
    ``body``, ``draft`` to open it as one, ``repository`` when it is not the issue's, and
    ``base`` when it goes into the branch of the issue's epic, #6372), or
    join one that exists (``attach``). A Work may hold several, in any repository the deck
    manages (§5).

    It goes on the chat's own list too (#6016): agents are told this route joins it already.
    Sending the same call again adds it when an earlier answer was lost."""
    body = await _body(request)
    caller = chat_of(request, session_key, body)
    key = caller["session_key"]
    if body.get("attach"):
        joined = await controller_call(request, "attach_pull", **caller, pull=str(body["attach"]))
        return _registered(request, key, joined)
    # A misspelled destination would silently send the create to the default repo (#5972).
    if "repo" in body:
        raise HTTPException(
            status_code=400,
            detail='Use "repository": "owner/repo" instead of "repo".',
        )
    draft = body.get("draft", False)
    if not isinstance(draft, bool):
        # Read as false, it would open for review what was meant to wait (#6035).
        raise HTTPException(status_code=400, detail='"draft" must be true or false')
    joined = await controller_call(
        request,
        "create_pull",
        **caller,
        repository=str(body.get("repository") or ""),
        head=str(body.get("head") or ""),
        title=str(body.get("title") or ""),
        body=str(body.get("body") or ""),
        draft=draft,
        base=str(body.get("base") or "").strip(),
    )
    return _registered(request, key, joined)


def _registered(request: Request, key: str, joined: dict) -> dict:
    """Put a pull request the Work took on the calling chat's list, for that Work (#6016)."""
    ref = PullRequestRef.parse(str(joined["pull"]))
    if ref is not None:
        ref = dataclasses.replace(ref, work_id=str(joined.get("work_id") or ""))
        get_state(request).add_pull_request(key, ref)
    return joined


@router.delete(
    "/api/sessions/{session_key}/work/pull-requests", dependencies=[Depends(require_access)]
)
async def work_pull_request_remove(request: Request, session_key: str, pull: str) -> dict:
    caller = chat_of(request, session_key)
    removed = await controller_call(request, "remove_pull", **caller, pull=pull)
    ref = PullRequestRef.parse(pull)
    if ref is not None:
        get_state(request).remove_pull_request(caller["session_key"], ref)
    return removed


async def ready(request: Request, session_key: str) -> dict:
    """The agent's Ready (``pre-review-done``). An older brief's ``command_id`` and
    ``considered`` are read past: the latest Ready counts (#5838)."""
    body = await _body(request)
    caller = chat_of(request, session_key, body)
    pulls = body.get("pulls")
    if not isinstance(pulls, dict):
        raise HTTPException(
            status_code=400, detail='pulls must be {"owner/repo#n": {"head": "<sha>"}}'
        )
    return await controller_call(
        request,
        "ready",
        **caller,
        pulls=pulls,
        attestation=str(body.get("attestation") or ""),
    )


async def review_request(request: Request, session_key: str) -> dict:
    body = await _body(request)
    caller = chat_of(request, session_key, body)
    return await controller_call(
        request,
        "review_request",
        **caller,
        command_id=str(body.get("command_id") or ""),
        pulls=[str(x) for x in body.get("pulls") or []],
        note=str(body.get("note") or ""),
    )


async def design_review(request: Request, session_key: str) -> dict:
    """The agent's ask for the review of its ``**Design:**`` comment (#5943)."""
    body = await _body(request)
    caller = chat_of(request, session_key, body)
    return await controller_call(
        request,
        "design_review",
        **caller,
        command_id=str(body.get("command_id") or ""),
        comment=str(body.get("comment") or ""),
    )


@router.get("/api/work-controller/works/{work_id:path}", dependencies=[Depends(require_access)])
async def work_view(request: Request, work_id: str) -> dict:
    """What the Controller last decided for a Work: its status and blockers."""
    found = await controller_call(request, "view", work_id=work_id)
    if found is None:
        raise HTTPException(status_code=404, detail="the Controller has not decided this Work")
    return found


async def wake_controller(request: Request, work_id: str) -> None:
    """Tell the Work Controller a live check was recorded (#5825), so it judges it soon. Best
    effort: the result is stored. A reconcile already running for the Work makes this one
    give way, so the next scan (``scan_interval_s``) judges it then."""
    if not get_config(request).work_controller.enabled:
        return

    async def wake() -> None:
        try:
            await controller_call(request, "live_checked", work_id=work_id)
        except Exception:  # noqa: BLE001 - the stored result stands; the next scan judges it
            log.warning("waking the Work Controller for %s failed", work_id, exc_info=True)

    # In the background: a services process that is down would hold the agent's or the
    # owner's answer for each try's timeout (#5825).
    task = asyncio.get_running_loop().create_task(wake())
    _WAKES.add(task)
    task.add_done_callback(_WAKES.discard)


#: Wakes under way: the loop keeps only a weak reference to a task.
_WAKES: set[asyncio.Task] = set()
