"""The Work Controller inside the services process (#5822): its parts, its loop, its calls.

``build`` makes the Controller over the deck database, ``gh`` and the web's internal routes;
``run`` scans at start, then on every webhook delivery for a managed repository, every
``scan_interval_s`` and after each command. ``call`` answers the web's
``POST /call/controller/<method>``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any

import httpx

from .. import agent_review
from ..providers.codex.runtime_client import runtime_socket_path
from .controller import WEB_UNREACHABLE, Controller, Unreachable
from .github import GhGitHub
from .policy import SUPPORTED_PROVIDER, attempt_of_token
from .store import Refused, WorkStore

log = logging.getLogger(__name__)

WEB_PREFIX = "/internal/controller"
KEY_HEADER = "X-AgentDeck-Services-Key"
#: The start takes the runtime's accept; a review's checkout is made before it.
START_TIMEOUT_S = 90.0
#: The web's calls the Controller answers, and nothing else.
COMMANDS = frozenset(
    {
        "create_pull",
        "attach_pull",
        "remove_pull",
        "ready",
        "press_merge",
        "live_checked",
        "review_request",
        "review_message",
        "view",
        "views",
    }
)


def caller_key_path(config) -> Path:
    """The key the web checks on each internal call, written fresh at every start."""
    return config.github_webhook.store_path / "services" / "caller.key"


def write_caller_key(path: Path) -> str:
    import os
    import secrets

    key = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(key)
    temporary.replace(path)
    return key


def web_base_url(config) -> str:
    """This deck's own web on its configured port, never ``AGENTDECK_URL`` (#4016)."""
    host = config.server.bind if config.server.bind not in ("", "0.0.0.0", "::") else "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{config.server.port}"


class WebRefused(Exception):
    """The web answered 4xx: the request was refused before anything was started."""


class HttpWeb:
    """The web's internal Controller routes (``web.routes_controller``)."""

    def __init__(self, base_url: str, key: str, transport: Any = None) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={KEY_HEADER: key},
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=5.0),
            trust_env=False,  # a loopback call never goes through HTTP(S)_PROXY
        )

    async def _post(self, act: str, body: dict, timeout: float) -> Any:
        try:
            response = await self._client.post(
                f"{WEB_PREFIX}/{act}", json=body, timeout=httpx.Timeout(timeout, connect=5.0)
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise Unreachable(str(exc)) from exc
        if response.status_code == 503:
            raise Unreachable("the web answered 503")
        if 400 <= response.status_code < 500:
            # The route refused the request itself (key, shape, unknown route): nothing ran.
            raise WebRefused(f"the web answered {response.status_code}: {response.text[:200]}")
        response.raise_for_status()
        return response.json()

    async def start_chat(
        self, attempt: str, account: str, cwd: str, text: str, role: str, token: str = ""
    ) -> dict:
        body = {"attempt": attempt, "account": account, "cwd": cwd, "text": text, "role": role}
        if token:
            body["token"] = token  # a review's one-time token, bound as its session token
        try:
            return await self._post("start_chat", body, START_TIMEOUT_S)
        except Unreachable:
            raise
        except WebRefused as exc:
            return {"sent": False, "refused": True, "started": False, "why": str(exc)}
        except httpx.HTTPError as exc:
            # Sent with no answer: the start may run; its token's binding tells.
            return {"sent": True, "started": None, "why": f"no answer: {exc}"}

    async def status(self, tokens: list[str]) -> dict[str, dict]:
        answer = await self._post("status", {"tokens": tokens}, 30.0)
        return answer if isinstance(answer, dict) else {}

    async def aclose(self) -> None:
        await self._client.aclose()


class QueueJobs:
    """The runtime's job queue, as the Controller's test runs use it (#5824)."""

    def __init__(self, socket_path: Path) -> None:
        self._socket = socket_path

    async def submit(self, command: list[str], cwd: str, lane: str, work_id: str) -> dict:
        from ..job_client import submit_job

        return await asyncio.to_thread(
            submit_job,
            self._socket,
            command=command,
            cwd=cwd,
            lane=lane,
            purpose="verification",
            work_id=work_id,
            if_needed=True,
        )

    async def rows(self, work_id: str) -> list[dict]:
        from ..job_client import _call

        answer = await asyncio.to_thread(
            _call, self._socket, "GET", "/jobs", params={"work_id": work_id}
        )
        return list(answer.get("jobs") or [])


def build(
    config, *, notify, shown=lambda: None, web: HttpWeb | None = None
) -> tuple[Controller, HttpWeb]:
    settings = config.work_controller
    store = WorkStore(config.history.db_path)
    web = web or HttpWeb(web_base_url(config), write_caller_key(caller_key_path(config)))
    repos = {item.repository.lower(): item for item in settings.repositories}
    reviewer = _reviewer(config, store, web, repos)
    from ..work_claims import make_deck_claims

    controller = Controller(
        store,
        GhGitHub(),
        web,
        repos,
        reviewer=reviewer,
        notify=notify,
        shown=shown,
        claims=make_deck_claims(config),
        jobs=QueueJobs(runtime_socket_path()),
        dispatch=settings.dispatch,
    )
    return controller, web


def review_account(config, repos) -> str:
    """The reviewer's account: the configured one, else the first Claude account a managed
    repository uses, else the deck's first Claude account (``ReviewConfig``'s own rule).
    Reviews run on Claude (#5823): a Codex project's account never reviews."""
    claude = f"{SUPPORTED_PROVIDER}:"
    accounts = {repo.account for repo in repos.values() if repo.account.startswith(claude)}
    deck = [
        f"{a.provider}:{a.label}"
        for a in getattr(config, "accounts", ())
        if a.provider == SUPPORTED_PROVIDER
    ]
    return config.review.account.strip() or next(iter([*sorted(accounts), *deck]), "")


def _reviewer(config, store: WorkStore, web: HttpWeb, repos) -> agent_review.AgentReviewer:
    """The deck's Claude reviewer, starting its chats through the web under the review's
    one-time token (#5838)."""
    from .. import review_refs

    account = review_account(config, repos)

    async def start(kind: str, cwd: Path, text: str, token: str, *, astra=None) -> tuple[bool, str]:
        if astra:
            return False, "managed reviewers are not part of A"
        attempt = attempt_of_token(token)
        try:
            answer = await web.start_chat(attempt, account, str(cwd), text, "reviewer", token)
        except Unreachable as exc:
            return False, f"{WEB_UNREACHABLE} ({exc})"
        except Exception as exc:  # noqa: BLE001 - it may have started: keep its checkout
            log.warning("work controller: start of %s gave no answer: %s", attempt, exc)
            return True, f"no answer: {type(exc).__name__}"
        why = str(answer.get("why") or "")
        if answer.get("sent") and answer.get("started") is False:
            # The runtime refused it after the send: settled here, the row is ``sent``.
            store.settle(attempt, "failed", {"reason": why})
        if answer.get("refused") or answer.get("started") is False:
            return False, why
        # Started, or sent with no answer: counted as started, never sent again.
        return True, why

    def checkout_of(pull: str) -> list[Path]:
        repository = pull.rpartition("#")[0].lower()
        repo = repos.get(repository)
        return [Path(repo.checkout).expanduser()] if repo and repo.checkout else []

    return agent_review.AgentReviewer(
        kind=agent_review.CLAUDE,
        max_reviewers=config.review.max_reviewers,
        ledger=config.review.ledger_path.with_name("work-controller-reviews.json"),
        start=start,
        # Only a result or a refusal in the Work's own record frees a checkout (#5838).
        record_open=store.review_open,
        checkout_of=checkout_of,
        digest=review_refs.target_digest,
        read_issue=agent_review.read_issue,
        chats=True,
    )


async def run(
    controller: Controller, config, stop: asyncio.Event, relations=None, jobs=None
) -> None:
    """Scan at start, then on webhook deliveries and the scan interval. ``relations``, the
    runtime feed's subscription to token binds, shows a start a bind recorded at once;
    ``jobs``, its subscription to the job queue, settles a test run as its job ends."""
    from ..webhook_tailer import WebhookTailer, WebhookWatcher

    interval = max(15.0, float(config.work_controller.scan_interval_s))
    followers = []
    if relations is not None:
        followers.append(
            asyncio.create_task(_follow(controller.note_bound_starts, relations, stop, interval))
        )
    if jobs is not None:
        followers.append(
            asyncio.create_task(_follow(controller.note_finished_tests, jobs, stop, interval))
        )
    watcher = tailer = wake = None
    if getattr(config.github_webhook, "enabled", False):
        watcher = WebhookWatcher(config.github_webhook.path)
        wake = watcher.subscribe()
        tailer = WebhookTailer(config.github_webhook.path, consumer="work-controller")
    try:
        await _guarded(controller.scan())
        while not stop.is_set():
            waits = [asyncio.ensure_future(stop.wait())]
            if wake is not None:
                waits.append(asyncio.ensure_future(wake.wait()))
            done, pending = await asyncio.wait(
                waits, timeout=interval, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            if stop.is_set():
                return
            if wake is not None and wake.is_set():
                wake.clear()
                await _guarded(_deliveries(controller, tailer))
            else:
                await _guarded(controller.scan())
            if controller.reviewer is not None:
                await _guarded(controller.reviewer.sweep_now())
    finally:
        for follower in followers:
            follower.cancel()
        for follower in followers:
            with contextlib.suppress(asyncio.CancelledError):
                await follower
        if watcher is not None:
            await watcher.stop()


async def _follow(note, subscription, stop: asyncio.Event, interval: float):
    """Helps the agent's Work page: ``note`` runs as soon as the runtime's change feed says
    its items moved: a token bound records a start (#5880), a job ended settles a test run
    (#5893). Without the feed, at the scan's own cadence."""
    try:
        while not stop.is_set():
            await subscription.wait(interval)
            await _guarded(note())
    finally:
        subscription.close()


async def _guarded(work) -> None:
    try:
        await work
    except Exception:  # noqa: BLE001 - the loop goes on; the next pass reads again
        log.exception("work controller: a pass failed")


async def _deliveries(controller: Controller, tailer) -> None:
    """Reconcile what each new delivery names. A hint only: the scan stays the truth."""
    issues: set[str] = set()
    pulls: set[str] = set()
    for delivery in tailer.read():
        stream = delivery.stream.lower()
        if stream not in controller.repos:
            continue
        payload = delivery.payload
        if isinstance(payload.get("issue"), dict) and "pull_request" not in payload["issue"]:
            issues.add(f"{stream}#{payload['issue'].get('number')}")
        if isinstance(payload.get("pull_request"), dict):
            pulls.add(f"{stream}#{payload['pull_request'].get('number')}")
        for suite in ("check_suite", "check_run"):
            for pull in (payload.get(suite) or {}).get("pull_requests") or ():
                pulls.add(f"{stream}#{pull.get('number')}")
    await tailer.commit_off_loop()
    for issue in sorted(issues):
        await controller.note_issue(issue)
    for pull in sorted(pulls):
        await controller.note_pull(pull)


async def call(controller: Controller | None, method: str, kwargs: dict) -> Any:
    """One web call. Refusals come back as ``ValueError`` with their reason."""
    if controller is None or method not in COMMANDS:
        raise LookupError(f"unknown services call controller.{method}")
    if method == "view":
        return controller.view(str(kwargs.get("work_id") or ""))
    try:
        return await getattr(controller, method)(**kwargs)
    except Refused as exc:
        raise ValueError(str(exc)) from None
    except TypeError as exc:
        raise ValueError(f"bad arguments: {exc}") from None


async def close(controller: Controller | None, web: HttpWeb | None) -> None:
    if web is not None:
        with contextlib.suppress(Exception):
            await web.aclose()
    if controller is not None:
        controller.store.close()
