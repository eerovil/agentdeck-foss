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
import re
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

from .. import agent_review
from ..deployment import request_deploy
from ..epic_branch import epic_reader, part_checker
from ..inject import AT_CAPACITY
from ..live_check_scope import DECK_REPOSITORY
from ..providers.codex.runtime_client import runtime_socket_path
from .accounts import AccountChooser, review_provider
from .controller import WEB_UNREACHABLE, Controller, Unreachable
from .github import GhGitHub
from .policy import attempt_of_token, is_design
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
        "start_again",
        "live_checked",
        "questions_changed",
        "review_request",
        "review_message",
        "design_review",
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
        self,
        attempt: str,
        account: str,
        cwd: str,
        text: str,
        role: str,
        token: str = "",
        model: str = "",
        effort: str = "",
    ) -> dict:
        body = {"attempt": attempt, "account": account, "cwd": cwd, "text": text, "role": role}
        if token:
            body["token"] = token  # a review's one-time token, bound as its session token
        if model:
            body.update(model=model, effort=effort)  # a design reviewer's Astra (#5943)
        try:
            return await self._post("start_chat", body, START_TIMEOUT_S)
        except Unreachable:
            raise
        except WebRefused as exc:
            return {"sent": False, "refused": True, "started": False, "why": str(exc)}
        except httpx.HTTPError as exc:
            # Sent with no answer: the start may run; its token's binding tells.
            return {"sent": True, "started": None, "why": f"no answer: {exc}"}

    async def sync_questions(self, snapshot) -> None:
        await self._post(
            "questions",
            {
                "work_id": snapshot.work_id,
                "session": snapshot.main_session,
                "labelled": "kysymys" in snapshot.issue_labels,
                "copy": snapshot.repo.copy_questions,
            },
            30.0,
        )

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


def repos_of(config) -> dict:
    return {item.repository.lower(): item for item in config.work_controller.repositories}


class Settings:
    """config.toml as the Controller last applied it (#5918).

    Helps the owner: a saved change to the Controller's settings applies within seconds,
    with no restart. ``changed`` reads the file again only when its stat moved. A file that
    does not load or validate, or one that turns the Controller off, is not applied: the
    Controller keeps every setting it had (never half a file, never "no tests"), and
    ``error`` says why until a later save loads.
    """

    def __init__(self, config, path: Path | None) -> None:
        self.config = config
        self.path = path
        self.error = ""
        self._seen = _stat(path) if path is not None else None

    def pending(self) -> bool:
        return self.path is not None and _stat(self.path) != self._seen

    def changed(self):
        """The newly saved config when it should be applied, else None."""
        if self.path is None:
            return None
        seen = _stat(self.path)
        if seen == self._seen:
            return None
        self._seen = seen
        from ..config import load_config

        try:
            config = load_config(self.path)
        except Exception as exc:  # noqa: BLE001 - any failure keeps the old settings
            first = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            self.error = f"{self.path} did not load: {first[:300]}"
        else:
            if config.work_controller.enabled:
                self.config, self.error = config, ""
                return config
            self.error = f"{self.path} turns the Work Controller off: that needs a restart"
        log.error("work controller: %s; the settings it had still run", self.error)
        return None


def _stat(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def reload(controller: Controller, settings: Settings) -> bool:
    """Applies a newly saved config.toml to the Controller; True when it did."""
    config = settings.changed()
    if config is None:
        controller.settings_error = settings.error
        return False
    controller.apply_settings(repos_of(config), dispatch=config.work_controller.dispatch)
    if controller.reviewer is not None:
        controller.reviewer.kind = review_kind(config)
    log.info("work controller: applied the saved %s (#5918)", settings.path)
    return True


def release_own_merge(repository: str, target: str) -> None:
    """A merge into this deck's own ``master`` starts its release now (#6409)."""
    if (repository.lower(), target) == (DECK_REPOSITORY, "master"):
        request_deploy()


def build(
    config,
    *,
    notify,
    shown=lambda: None,
    web: HttpWeb | None = None,
    settings: Settings | None = None,
) -> tuple[Controller, HttpWeb]:
    settings = settings or Settings(config, None)
    store = WorkStore(config.history.db_path)
    # Before any call or scan is served; the services lock keeps a second process out.
    if dead := store.drop_dead_passes():
        log.info("work controller: freed %d Works whose pass a restart cut off", dead)
    web = web or HttpWeb(web_base_url(config), write_caller_key(caller_key_path(config)))
    from ..work_claims import make_deck_claims

    controller = Controller(
        store,
        GhGitHub(),
        web,
        repos_of(config),
        notify=notify,
        shown=shown,
        claims=make_deck_claims(config),
        jobs=QueueJobs(runtime_socket_path()),
        dispatch=config.work_controller.dispatch,
        chooser=_chooser(settings, store),
        epic_part=part_checker(config.poller.root),
        merged=release_own_merge,
    )
    # The reviewer reads the Controller's current repositories and the last applied config,
    # so a saved change reaches its account and checkouts too (#5918).
    controller.questions_enabled = config.github_webhook.enabled
    controller.reviewer = _reviewer(settings, store, web, lambda: controller.repos)
    controller.astra = lambda repository: _astra(settings.config, repository)
    return controller, web


def _astra(config, repository: str) -> dict | None:
    """The design reviewer's Astra on Codex while ``[review] astra_design`` is on (#5943, the
    owner's setting); None, and it runs on the code reviewer's account, otherwise."""
    if not config.review.astra_design:
        return None
    return agent_review.astra_choice(config, repository)


def deck_accounts(config) -> list[str]:
    """The deck's ``[[accounts]]``, ``provider:label``, in the operator's order."""
    return [f"{a.provider}:{a.label}" for a in getattr(config, "accounts", ())]


def _chooser(settings: Settings, store: WorkStore) -> AccountChooser:
    """Each start's account choice over the last applied config (#5928, #5918)."""
    from ..providers.usage import shared_cache_dir

    def cache():
        usage = getattr(settings.config, "usage", None)
        return shared_cache_dir(usage.shared_cache_dir) if usage is not None else None

    return AccountChooser(lambda: deck_accounts(settings.config), cache, store.planned_resets)


def review_kind(config) -> str:
    """The reviewer's kind, which its brief is written for."""
    codex = review_provider(deck_accounts(config)) == "codex"
    return agent_review.CODEX if codex else agent_review.CLAUDE


def review_account(config, repos, chooser: AccountChooser | None = None) -> str:
    """The reviewer's account, of ``review_provider``: a Codex project's account never reviews
    on a deck with Claude. The configured one leads, then those managed repositories prefer,
    then the deck's (``ReviewConfig``'s own rule); since #5928 the ``chooser`` takes the one
    with the most room, and with every one full the one that clears first."""
    prefix = f"{review_provider(deck_accounts(config))}:"
    accounts = {repo.account for repo in repos.values() if repo.account.startswith(prefix)}
    deck = [a for a in deck_accounts(config) if a.startswith(prefix)]
    order = list(
        dict.fromkeys(a for a in [config.review.account.strip(), *sorted(accounts), *deck] if a)
    )
    if chooser is not None and order:
        return chooser.pick(order, wait_when_full=False)[0] or order[0]
    return next(iter(order), "")


def _reviewer(
    settings: Settings, store: WorkStore, web: HttpWeb, current_repos
) -> agent_review.AgentReviewer:
    """The deck's reviewer, starting its chats through the web under the review's
    one-time token (#5838). Its count and ledger are read once, at start."""
    config = settings.config
    chooser = _chooser(settings, store)

    def refused(attempt: str, token: str, why: str) -> tuple[bool, str]:
        """False frees the checkout, so not while a chat an earlier process asked for runs in
        it (#6764): the folder is taken back first, then the record is read."""
        store.note_unsent(attempt, {"cwd": ""})
        runs = store.review_open(token) and not store.unsent(token)
        return runs, why

    async def start(kind: str, cwd: Path, text: str, token: str, *, astra=None) -> tuple[bool, str]:
        attempt = attempt_of_token(token)
        # Stops starting a reviewer twice (#5928): its account is recorded before the send.
        # A design reviewer's Astra choice is on its row already (#5943).
        found = store.attempt(attempt)
        account = str(found[1].result.get("account") or "") if found else ""
        if astra:
            account = str(astra.get("account") or "")
        elif not account:
            account = review_account(settings.config, current_repos(), chooser)
            store.note_unsent(attempt, {"account": account})
        # The web starts a chat only in the folder named here (#6764).
        store.note_unsent(attempt, {"cwd": str(cwd)})
        role = "design" if is_design(attempt) else "reviewer"
        model = {"model": astra["model"], "effort": astra.get("effort") or ""} if astra else {}
        try:
            answer = await web.start_chat(attempt, account, str(cwd), text, role, token, **model)
        except Unreachable as exc:
            return refused(attempt, token, f"{WEB_UNREACHABLE} ({exc})")
        except Exception as exc:  # noqa: BLE001 - it may have started: keep its checkout
            log.warning("work controller: start of %s gave no answer: %s", attempt, exc)
            return True, f"no answer: {type(exc).__name__}"
        why = str(answer.get("why") or "")
        if answer.get("sent") and answer.get("started") is False:
            # The runtime refused it after the send: settled here, the row is ``sent``.
            store.settle(attempt, "failed", {"reason": why})
        if answer.get("refused") and AT_CAPACITY in why and not astra:
            store.note_unsent(attempt, {"account": ""})  # full, and nothing sent: choose again
        if answer.get("refused") or answer.get("started") is False:
            return refused(attempt, token, why)
        # Started, or sent with no answer: counted as started. Only
        # ``WorkStore.take_back_lost`` may have it sent again (#6917).
        return True, why

    def checkout_of(pull: str) -> list[Path]:
        # A code review names its pull request; a design review only its repository (#5943).
        repository = (pull.rpartition("#")[0] or pull).lower()
        repo = current_repos().get(repository)
        return [Path(repo.checkout).expanduser()] if repo and repo.checkout else []

    return agent_review.AgentReviewer(
        kind=review_kind(config),
        max_reviewers=config.review.max_reviewers,
        ledger=config.review.ledger_path.with_name("work-controller-reviews.json"),
        start=start,
        # Only a result or a refusal in the Work's own record frees a checkout (#5838).
        record_open=store.review_open,
        record_unsent=store.unsent,
        checkout_of=checkout_of,
        read_issue=agent_review.read_issue,
        read_epic=epic_reader(config.poller.root),
    )


async def run(
    controller: Controller,
    config,
    stop: asyncio.Event,
    relations=None,
    jobs=None,
    settings: Settings | None = None,
) -> None:
    """Scan at start, then on webhook deliveries and the scan interval. ``relations``, the
    runtime feed's subscription to token binds, shows a start a bind recorded at once;
    ``jobs``, its subscription to the job queue, settles a test run as its job ends.
    ``settings`` applies a saved config.toml (#5918): its watch scans as soon as a save is
    applied, and every pass checks the file's stat first in case a watch event was lost.
    The webhook watch and the interval stay as they were at start."""
    from ..webhook_tailer import WebhookTailer, WebhookWatcher

    interval = max(15.0, float(config.work_controller.scan_interval_s))
    followers = []
    changed = asyncio.Event()
    if settings is not None and settings.path is not None:
        followers.append(asyncio.create_task(_watch_settings(settings.path, changed, stop)))
    if relations is not None:
        followers.append(
            asyncio.create_task(_follow(controller.note_bound_starts, relations, stop, interval))
        )
    if jobs is not None:
        followers.append(
            asyncio.create_task(_follow(controller.note_finished_tests, jobs, stop, interval))
        )
    watcher = tailer = wake = inbox = None
    if getattr(config.github_webhook, "enabled", False):
        watcher = WebhookWatcher(config.github_webhook.path)
        wake = watcher.subscribe()
        tailer = WebhookTailer(config.github_webhook.path, consumer="work-controller")

        inbox = WebhookTailer(config.github_webhook.path, consumer="board-answers")

    async def intake_comments():
        if inbox is not None:
            await asyncio.to_thread(_comments, controller, inbox)

    async def pending_deliveries() -> None:
        controller.wake_due()  # [Help] a wait that ran out (#6368, #6887)
        # One batch per turn so a busy stream still lets the scan advance.
        if wake is not None and wake.is_set() and not stop.is_set():
            # A saved policy takes precedence. Leave the wake set for the reload above
            # the next scan, as when a save and delivery arrive together while idle.
            if settings is not None and settings.pending():
                return
            wake.clear()
            await _guarded(intake_comments())
            await _guarded(_deliveries(controller, tailer))

    # The screens may have asked while no process answered: they read the kept statuses now.
    controller.show()
    try:
        await _guarded(intake_comments())
        await _guarded(controller.scan(pending_deliveries))
        # A steady stream of hints must not postpone recovery of missed ones.
        due = monotonic() + interval
        while not stop.is_set():
            controller.look_sooner.clear()
            look = controller.next_look_in()
            until = due - monotonic()
            events = (stop, changed, controller.look_sooner)
            waits = [asyncio.ensure_future(event.wait()) for event in events]
            if wake is not None:
                waits.append(asyncio.ensure_future(wake.wait()))
            _, pending = await asyncio.wait(
                waits,
                timeout=max(0, until if look is None else min(until, look)),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if stop.is_set():
                return
            changed.clear()
            applied = settings is not None and reload(controller, settings)
            if applied or monotonic() >= due:
                await _guarded(intake_comments())
                await _guarded(controller.scan(pending_deliveries))
                due = monotonic() + interval
            else:
                await pending_deliveries()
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


async def _watch_settings(path: Path, changed: asyncio.Event, stop: asyncio.Event) -> None:
    """Wakes the loop when config.toml is saved. Its folder is watched, as an editor's save
    replaces the file. A watch that fails leaves the stat check of each pass."""
    from watchfiles import awatch

    name = path.name
    try:
        async for _changes in awatch(
            path.parent,
            watch_filter=lambda _change, changed_path: Path(changed_path).name == name,
            stop_event=stop,
            recursive=False,
        ):
            changed.set()
    except Exception:  # noqa: BLE001 - the stat check of each pass still applies a save
        log.warning("work controller: config.toml watch stopped", exc_info=True)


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


def is_design_comment(body: object) -> bool:
    return isinstance(body, str) and body.lstrip().startswith("**Design:**")


def _comments(controller, inbox):
    """Record what people wrote on a Work before the reader's place in the log moves, apart
    from the hint cursor: only original events carry authority. An answer to a choice box goes
    to the web; any other ``/claude`` comment becomes a message for ``decide`` to send
    (issues#2304). Both are keyed by the comment, so one read twice is recorded once."""
    from ..work import WorkRef
    from ..work_questions import answer

    for event in inbox.deliveries():
        repo = event.stream.lower()
        payload = event.payload
        issue, comment = payload.get("issue"), payload.get("comment")
        if (
            event.event != "issue_comment"
            or payload.get("action") != "created"
            or str((payload.get("repository") or {}).get("full_name")).lower() != repo
            or not isinstance(issue, dict)
            or type(issue.get("number")) is not int
            or not isinstance(comment, dict)
            or type(comment.get("id")) is not int
        ):
            continue
        cid = comment["id"]
        is_pull = "pull_request" in issue
        if not is_pull and repo in controller.repos and (data := answer(comment)):
            controller.store.reserve(
                f"board-answer:{repo}:{cid}",
                WorkRef(repo, issue["number"]).work_id,
                "board-answer",
                {
                    "data": data,
                    "cid": cid,
                    "event": event.delivery_id,
                    "body": comment["body"],
                    "author": comment["user"]["login"],
                },
            )
        elif (
            not is_pull
            and repo in controller.repos
            and issue.get("state") == "open"
            and is_bot_observation(repo, comment)
        ):
            controller.bot_commented(f"{repo}#{issue['number']}", comment)
        elif is_person_command(comment):
            ref = f"{repo}#{issue['number']}"
            where = f"{'pull request' if is_pull else 'issue'} {ref}"
            controller.person_commented(ref, is_pull, where, comment)
    if inbox.reset_in_last_read:
        log.warning("Check board answer log for gaps after reset: %s", inbox.reset_in_last_read)
    inbox.commit()


def is_bot_observation(repo: str, comment: dict) -> bool:
    """Only the repository's configured GitHub App may forward context."""
    from ..github_identity import Refusal, authority_for

    user = comment.get("user")
    if not (
        isinstance(user, dict)
        and user.get("type") == "Bot"
        and re.match(r"\s*/claude\s+\S", str(comment.get("body") or ""), re.IGNORECASE)
    ):
        return False
    try:
        login = authority_for(repo).login
    except Refusal:
        return False
    return bool(login) and str(user.get("login") or "").lower() == login.lower()


def is_person_command(comment: dict) -> bool:
    """A ``/claude`` comment by a person with a role on the repository. A person's other
    comments are not for the agent, and the deck's own accounts are bots."""
    user = comment.get("user")
    return (
        isinstance(user, dict)
        and user.get("type") == "User"
        and comment.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
        and re.match(r"\s*/claude\b", str(comment.get("body") or ""), re.IGNORECASE) is not None
    )


async def _deliveries(controller: Controller, tailer) -> None:
    """Reconcile what each new delivery names. A hint only: the scan stays the truth."""
    issues: set[str] = set()
    closed: set[str] = set()
    pulls: set[str] = set()
    heads: set[tuple[str, str]] = set()
    designs: list[tuple[str, str, int]] = []
    for delivery in tailer.read():
        stream = delivery.stream.lower()
        if stream not in controller.repos:
            continue
        payload = delivery.payload
        if delivery.event == "status":
            sha = payload.get("sha")
            if (
                isinstance(sha, str)
                and sha
                and payload.get("state") in ("success", "failure", "error")
            ):
                heads.add((stream, sha))
            continue
        if delivery.event == "issue_dependencies":
            # A "blocked by" link came or went: the blocked issue may start now (#6578).
            blocked = payload.get("blocked_issue") or {}
            where = "/".join(str(blocked.get("repository_url") or "").split("/")[-2:]).lower()
            if "/" in where and isinstance(blocked.get("number"), int):
                issues.add(f"{where}#{blocked['number']}")
            continue
        if isinstance(payload.get("issue"), dict) and "pull_request" not in payload["issue"]:
            issue = f"{stream}#{payload['issue'].get('number')}"
            issues.add(issue)
            if delivery.event == "issues" and payload.get("action") == "closed":
                closed.add(issue)
            comment = payload.get("comment") if payload.get("action") == "created" else None
            # The deck asks for a design's review itself (owner, #5943).
            if isinstance(comment, dict) and is_design_comment(comment.get("body")):
                designs.append((issue, str(comment.get("html_url") or ""), comment.get("id")))
        elif isinstance(payload.get("issue"), dict):
            # A comment on a pull request: its Work sends it to the agent (issues#2304).
            pulls.add(f"{stream}#{payload['issue'].get('number')}")
        if isinstance(payload.get("pull_request"), dict):
            pulls.add(f"{stream}#{payload['pull_request'].get('number')}")
        for suite in ("check_suite", "check_run"):
            for pull in (payload.get(suite) or {}).get("pull_requests") or ():
                pulls.add(f"{stream}#{pull.get('number')}")
    if heads:
        pulls.update(controller.pulls_at_heads(heads))
    await tailer.commit_off_loop()
    for issue, url, comment_id in designs:
        if url and isinstance(comment_id, int):
            await controller.design_posted(issue, url, comment_id)
    for issue in sorted(closed):
        await controller.issue_closed(issue)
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
