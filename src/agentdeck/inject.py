"""Application-level injection coordination and result tracking."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from . import pid_watch
from .action_context import client_action_context
from .attachments import cleanup_uploaded_files, display_message
from .config import InjectConfig
from .deployment import is_deploy_checkout
from .models import Account, ForkFrom, InjectResult
from .pending_events import PendingEvents, carries_notes, refused_before_write, with_notes
from .providers.base import SessionProvider

log = logging.getLogger(__name__)

DelegationSessionRole = Literal["primary", "delegated"]

#: How often a web process looks for delegations whose watcher has exited (#2582), used
#: only while one of those processes cannot be watched for its exit (#2865).
DELEGATION_TAKEOVER_INTERVAL_S = 5.0
#: The least a taken-over wait gets, however much of its budget the restart used:
#: enough to read a child that finished while nobody was watching it.
DELEGATION_RESUME_FLOOR_S = 30.0
#: How long a finished delegation's result stays readable.
DELEGATION_RETENTION_S = 7 * 24 * 3600.0


class DelegationStore(Protocol):
    """Where delegation status lives so a web deploy does not lose it (#2582)."""

    def save_delegation(self, record: Mapping[str, Any]) -> None: ...

    def load_delegation(self, delegation_id: str) -> dict[str, Any] | None: ...

    def unfinished_delegations(self) -> list[dict[str, Any]]: ...

    def claim_delegation(
        self, delegation_id: str, expected_owner: int | None, owner: int
    ) -> bool: ...

    def prune_delegations(self, finished_before: float) -> None: ...


class _NoDelegationStore:
    """A service built without a database keeps delegations for its own lifetime only."""

    def save_delegation(self, record: Mapping[str, Any]) -> None: ...

    def load_delegation(self, delegation_id: str) -> dict[str, Any] | None:
        return None

    def unfinished_delegations(self) -> list[dict[str, Any]]:
        return []

    def claim_delegation(
        self, delegation_id: str, expected_owner: int | None, owner: int
    ) -> bool:
        return False

    def prune_delegations(self, finished_before: float) -> None: ...


def _process_alive(pid: int | None) -> bool:
    """Whether the AgentDeck process with this id still runs on this host.

    A process id the kernel has since handed to an unrelated program counts as
    gone, or its delegations would never be taken over.
    """
    if pid is None or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        command = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True
    return b"agentdeck" in command


def _sibling_pids() -> set[int]:
    """The other AgentDeck processes started by this process's parent (#2865).

    Under ``web_supervisor`` that is the web worker being replaced during a deploy,
    the one process that can still leave a delegation behind for this one. Nothing
    when ``/proc`` cannot say (no ``children`` file): the owners are still watched.
    """
    me = os.getpid()
    parent = os.getppid()
    try:
        raw = Path(f"/proc/{parent}/task/{parent}/children").read_text()
    except OSError:
        return set()
    siblings = set()
    for value in raw.split():
        if value.isdigit() and int(value) != me and _process_alive(int(value)):
            siblings.add(int(value))
    return siblings


def _submitted_message(message: str, files: list[Path] | None) -> str:
    """The person's text, excluding AgentDeck's generated attachment note."""
    return display_message(message) if files else message


#: The runtime's refusal when every running-chat place of the account is taken.
AT_CAPACITY = "at_capacity"

# A refusal for now only: the deck's own retries match it to ask again later (#3285).
RUNTIME_UNREACHABLE = (
    "this account's runtime is not reachable right now (it may be restarting); "
    "try again in a minute"
)


def _cannot_start(provider, account) -> str:
    """Why ``account`` cannot start a chat now, in words the form can show (#2975)."""
    if provider.offers_new_session(account):
        return RUNTIME_UNREACHABLE
    return "this provider cannot start sessions"


ALREADY_STARTING = "a new session is already starting for this account"


def temporary_refusal(why: str) -> bool:
    """Was a start refused only for now (#2964, #3285)? The account's runtime is not
    answering, as while it restarts, another new chat of the account is still starting, or
    all its running-chat places are taken (#6022):
    the same start can go through shortly, unlike a refusal about the chat itself."""
    return any(x in why for x in (RUNTIME_UNREACHABLE, ALREADY_STARTING, AT_CAPACITY))


HANDED_OVER_ELSEWHERE = "this start could not be recorded, or it was already made"


@dataclass(frozen=True)
class InjectionStatus:
    state: str
    reason: str | None = None
    items: tuple[Any, ...] = ()
    session_key: str | None = None
    # A failed start that is known to have given the agent nothing (#6838).
    unsent: bool = False


@dataclass(frozen=True)
class DelegationStatus:
    id: str
    state: str
    account_key: str
    session_key: str | None = None
    reason: str | None = None
    final_message: str | None = None
    # The deck-minted token the child was started with, saved before the start so a
    # web process that dies mid-start leaves a way to find the chat (#2582).
    session_token: str | None = None
    # When the delegation began; a taken-over wait spends what is left of its budget.
    created_at: float | None = None

    @classmethod
    def from_record(cls, record: Mapping[str, Any]) -> DelegationStatus:
        return cls(
            id=str(record["id"]),
            state=str(record["state"]),
            account_key=str(record["account_key"]),
            session_key=record.get("session_key"),
            reason=record.get("reason"),
            final_message=record.get("final_message"),
            session_token=record.get("session_token"),
            created_at=record.get("created_at"),
        )


@dataclass
class StartedChat:
    """A start the deck can show a page for before the provider names a session.

    Spawning an agent takes seconds, and until it answers there is no session key
    to navigate to. The token is minted *before* the provider is called, so this
    record is the chat's identity in the meantime: it carries what the person
    already knows (their first message, where it runs) and, once the start
    settles, its outcome (#765).
    """

    token: str
    account_key: str
    cwd: str
    message: str
    image_count: int = 0
    model: str | None = None
    effort: str | None = None
    origin: str = "new"
    source_session_key: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: InjectionStatus = InjectionStatus("running")


async def _may_start(_token: str) -> bool:
    return True


class InjectionService:
    """New chats, delegations and the notes a message carries. ``web.core_page.CoreMessages``
    adds the messages to chats that already run."""

    _MAX_STATUSES = 200
    _MAX_STARTS = 50

    def __init__(
        self,
        config: InjectConfig,
        *,
        on_change: Callable[[str], None] | None = None,
        on_delegation_started: Callable[[str, str | None], None] | None = None,
        # Whether a delegated child may start now (#2207): the durable delegated-work
        # cutover must exist first, so a child can never be recorded before it.
        delegation_ready: Callable[[], bool] | None = None,
        # (token, session_key) once a started session has a provider id.
        on_session_token: Callable[[str, str], None] | None = None,
        # Marks a pre-reserved Continue-handoff token immediately before the
        # provider call. Tokens for ordinary starts have no reservation, so the
        # callback is intentionally a harmless no-op for them.
        on_new_session_dispatch: Callable[[str], Awaitable[bool]] | None = None,
        # A provider answered definitively without allocating a session. Providers
        # must return the allocated session id even when its first turn is rejected;
        # only an id-less rejection is safe to release for another Continue attempt.
        on_new_session_refused: Callable[[str], Awaitable[None]] | None = None,
        # Whether a turn is running in this session right now.
        session_busy: Callable[[str], bool] | None = None,
        # Delegation status that outlives this process, and the token lookup a
        # takeover uses for a child whose start was cut off (#2582).
        delegation_store: DelegationStore | None = None,
        session_key_for_token: Callable[[str], str | None] | None = None,
        # Notes the deck keeps for a chat without waking it (#4303): every send below
        # carries the waiting ones in front of its message.
        pending_events: PendingEvents | None = None,
    ):
        self.config = config
        self.pending_events = pending_events
        self._on_change = on_change or (lambda _session_key: None)
        self._on_session_token = on_session_token or (
            lambda _token, _session_key: None
        )
        self._on_new_session_dispatch = on_new_session_dispatch or _may_start
        self._on_new_session_refused = on_new_session_refused or _may_start
        self._delegation_ready = delegation_ready or (lambda: True)
        self._on_delegation_started = on_delegation_started or (
            lambda _session_key, _parent_session_id: None
        )
        self._session_busy = session_busy or (lambda _session_key: False)
        self._delegation_store: DelegationStore = delegation_store or _NoDelegationStore()
        self._session_key_for_token = session_key_for_token or (lambda _token: None)
        self._delegation_takeover: asyncio.Task | None = None
        self._new_tasks: dict[str, asyncio.Task] = {}
        self._new_status: dict[str, InjectionStatus] = {}
        self._starts: dict[str, StartedChat] = {}
        self._delegation_tasks: dict[str, asyncio.Task] = {}
        self._delegations: dict[str, DelegationStatus] = {}
        self._cleanup_tasks: set[asyncio.Task] = set()

    def session_busy(self, session_key: str) -> bool:
        """Whether a turn is running in this chat right now."""
        return bool(self._session_busy(session_key))

    def claim_notes(
        self,
        session_key: str,
        key: str,
        message: str,
        files: Iterable[Path],
    ) -> list[str]:
        """The pending notes this send to ``session_key`` carries, kept under ``key`` (#4303).

        Taken before the provider is written to, and only as many as keep the message under
        the deck's length limit. None for a slash command, or on any doubt: the message then
        goes out bare and the notes wait for the next one."""
        if self.pending_events is None or not carries_notes(message):
            return []
        files = list(files)
        try:
            return self.pending_events.claim(
                session_key,
                key,
                lambda notes: not self.config.too_long(
                    _submitted_message(with_notes(notes, message), files)
                ),
            )
        except Exception:  # noqa: BLE001 - a note never stops the message it rides on
            log.warning("pending notes not read for %s", session_key, exc_info=True)
            return []

    def release_notes(self, key: str | None) -> None:
        """The send kept under ``key`` was cleanly refused: its notes wait again (#4303)."""
        if self.pending_events is None or not key:
            return
        try:
            self.pending_events.release(key)
        except Exception:  # noqa: BLE001 - kept claimed: at most once, never twice
            log.warning("pending notes of %s not released", key, exc_info=True)

    def start_refusal(self, provider: SessionProvider, account: Account) -> str:
        """Why ``account`` can start no chat this second, or empty. Nothing is written, so a
        caller that spends a one-time attempt on a start asks this first (#6003)."""
        if not provider.can_start_session(account):
            return _cannot_start(provider, account)
        running = self._new_tasks.get(account.key)
        if running is not None and not running.done():
            return ALREADY_STARTING
        return ""

    async def start_new(
        self,
        account: Account,
        provider: SessionProvider,
        cwd: Path,
        message: str,
        images: list[Path] | None = None,
        *,
        files: list[Path] | None = None,
        model: str | None = None,
        effort: str | None = None,
        client_action_id: str | None = None,
        session_token: str | None = None,
        allow_over_budget: bool = False,
        origin: str = "new",
        source_session_key: str | None = None,
        display_message_override: str | None = None,
        fork_from: ForkFrom | None = None,
        sandbox: str | None = None,
        role: str | None = None,
        worker_key: str | None = None,
        past_cap: bool = False,
    ) -> InjectResult:
        """Start a session, optionally under a token the caller minted.

        A caller that must find this session again once it exists cannot use the returned key,
        because there is none until the provider answers. Supplying the token instead gives it an
        exact handle: the same binding the injector already makes turns it into the session key as
        soon as one exists.

        A supplied token also gets a ``StartedChat`` record, which is what the browser can be sent
        to while the spawn runs (#765). ``origin``/``source_session_key`` say which composer asked,
        so the status strip can name the composer the message came from.
        """
        if not self.config.enabled:
            return InjectResult(False, "message injection is disabled")
        if not provider.can_start_session(account):
            return InjectResult(False, _cannot_start(provider, account))
        message = message.strip()
        if not message:
            return InjectResult(False, "message is empty")
        if self.config.too_long(_submitted_message(message, files)):
            return InjectResult(False, "message is too long")
        if not cwd.is_dir():
            return InjectResult(False, "working directory does not exist")
        running = self._new_tasks.get(account.key)
        if running is not None and not running.done():
            return InjectResult(False, ALREADY_STARTING)
        self._new_status[account.key] = InjectionStatus("running")
        if session_token:
            self._record_start(
                StartedChat(
                    token=session_token,
                    account_key=account.key,
                    cwd=str(cwd),
                    message=display_message_override or display_message(message),
                    image_count=len(images or []),
                    model=model,
                    effort=effort,
                    origin=origin,
                    source_session_key=source_session_key,
                )
            )
        # A continued leg is the same chat, so it carries the chat's pending notes (#4303),
        # kept under the start's own identity: a retry of this start takes the same ones.
        # The deck chat's next leg after an idle hour is the same chat too (#5227); its very
        # first start names no source and takes none.
        notes_key = None
        if origin in ("continue", "deck_chat") and source_session_key:
            notes_key = client_action_id or session_token or f"start:{uuid.uuid4().hex}"
            notes = self.claim_notes(source_session_key, notes_key, message, files or [])
            message = with_notes(notes, message)
            if not notes:
                notes_key = None
        action_context = (
            client_action_context(client_action_id) if client_action_id else nullcontext()
        )
        with action_context:
            self._new_tasks[account.key] = asyncio.create_task(
                self._run_new(
                    account,
                    provider,
                    cwd,
                    message,
                    images or [],
                    files or [],
                    model,
                    effort,
                    allow_over_budget=allow_over_budget,
                    session_token=session_token,
                    fork_from=fork_from,
                    sandbox=sandbox,
                    role=role,
                    worker_key=worker_key,
                    notes_key=notes_key,
                    past_cap=past_cap,
                ),
                name=f"new-session:{account.key}",
            )
        return InjectResult(True)

    async def wait_for_new_start(self, account_key: str, timeout: float) -> None:
        """Wait up to ``timeout`` seconds for this account's start in progress to finish.

        ``start_new`` refuses a second start while one runs; a caller with several to make
        in a row (the deck's Work starts, #2971) waits here rather than being refused.
        """
        running = self._new_tasks.get(account_key)
        if running is not None and not running.done():
            await asyncio.wait({running}, timeout=timeout)

    def new_start_answer(self, account_key: str) -> Awaitable[InjectResult | None]:
        """What the provider will answer the account's start in progress (#2984).

        Call it straight after an accepted ``start_new``: the start is picked now, so the answer
        is that start's even if it ends before anyone awaits it. The awaitable gives ``None``
        when the answer is unknown (it raised or was cancelled, so it may have launched); it
        waits until the spawn ends, which the provider's own timeout bounds.
        """
        running = self._new_tasks.get(account_key)

        async def answer() -> InjectResult | None:
            if running is None:
                return None
            await asyncio.wait({running})
            if running.cancelled() or running.exception() is not None:
                return None
            return running.result()

        return answer()

    async def _run_new(
        self,
        account: Account,
        provider: SessionProvider,
        cwd: Path,
        message: str,
        images: list[Path],
        files: list[Path],
        model: str | None = None,
        effort: str | None = None,
        *,
        allow_over_budget: bool = False,
        session_token: str | None = None,
        fork_from: ForkFrom | None = None,
        sandbox: str | None = None,
        role: str | None = None,
        worker_key: str | None = None,
        notes_key: str | None = None,
        past_cap: bool = False,
    ) -> InjectResult | None:
        """Spawn the session; return the provider's answer, ``None`` if it raised.

        ``notes_key`` holds the pending notes ``message`` carries (#4303): a clean refusal,
        or a failure before the provider was asked, puts them back for the next message."""
        result: InjectResult | None = None
        handed_over = False
        cleanup_images_now = True
        cleanup_files_now = True
        try:
            kwargs = {"images": images} if images else {}
            if model:
                kwargs["model"] = model
            if effort:
                kwargs["effort"] = effort
            if allow_over_budget:
                kwargs["allow_over_budget"] = True
            # Only the Continue button (#5598) and a New work press (#6022) ask for this.
            if past_cap:
                kwargs["past_cap"] = True
            # Only a side chat sends these (#2485), so every other start keeps
            # calling providers exactly as before.
            if fork_from is not None:
                kwargs["fork_from"] = fork_from
            if sandbox is not None:
                kwargs["sandbox"] = sandbox
            # Only a Work agent's start, the deck chat's and a reviewer's name a role (#2895
            # step 5b, #4831, #6669).
            if role:
                kwargs["role"] = role
            # Only a start that took a spare CLI names its key (#3420).
            if worker_key:
                kwargs["worker_key"] = worker_key
            # Mint the session's identity before it exists: the token travels
            # into the instructions the provider injects, and is bound to the
            # real key as soon as the provider returns one. A caller may supply
            # its own so it can resolve the session later (#268).
            session_token = session_token or uuid.uuid4().hex
            # The durable reservation distinguishes a web restart before this
            # point (safe to resume) from one after it (provider outcome
            # uncertain, so replay must stay spent rather than duplicate). Of two
            # programs only the one that marks it may ask the provider (#6721).
            if not await self._on_new_session_dispatch(session_token):
                result = InjectResult(False, HANDED_OVER_ELSEWHERE)
                self._settle_new(
                    account.key, session_token, InjectionStatus("failed", result.reason)
                )
                return result
            cleanup_files_now = not bool(files)
            handed_over = True
            result = await provider.start_session(
                account,
                cwd,
                message,
                timeout_s=self.config.timeout_s,
                session_token=session_token,
                **kwargs,
            )
            cleanup_files_now = refused_before_write(result)
            if result.accepted and result.session_id:
                self._on_session_token(
                    session_token, f"{account.key}:{result.session_id}"
                )
            elif not result.accepted and not result.session_id:
                await self._on_new_session_refused(session_token)
            if refused_before_write(result):
                self.release_notes(notes_key)
            if images and result.accepted and result.session_id:
                self._defer_cleanup(
                    account,
                    provider,
                    result.session_id,
                    images,
                )
                cleanup_images_now = False
            self._settle_new(
                account.key,
                session_token,
                InjectionStatus(
                    "complete" if result.accepted else "failed",
                    result.reason,
                    session_key=(
                        f"{account.key}:{result.session_id}"
                        if result.session_id
                        else None
                    ),
                    unsent=refused_before_write(result),
                ),
            )
        except asyncio.CancelledError:
            self._settle_new(
                account.key,
                session_token,
                InjectionStatus("failed", "session cancelled", unsent=not handed_over),
            )
            raise
        except Exception as exc:  # noqa: BLE001 -- background actions must report failure
            log.exception("new session failed for %s", account.key)
            self._settle_new(
                account.key,
                session_token,
                InjectionStatus("failed", str(exc), unsent=not handed_over),
            )
        finally:
            if not handed_over:
                self.release_notes(notes_key)
            cleanup_uploaded_files(
                [
                    *(images if cleanup_images_now else ()),
                    *(files if cleanup_files_now else ()),
                ]
            )
            self._new_tasks.pop(account.key, None)
        return result

    def _defer_cleanup(
        self,
        account: Account,
        provider: SessionProvider,
        session_id: str,
        uploads: list[Path],
    ) -> None:
        """Remove inline pictures after the active turn finishes.

        Never for path-named files. The agent opens those itself, and a message
        sent mid-turn is often read only by the *next* turn, so the end of the
        active one deleted the file just before it was needed (#5308). A file the
        provider took, or may have taken, stays until ``sweep_abandoned_uploads``
        removes it a day later.
        """
        task = asyncio.create_task(
            self._wait_and_cleanup(
                account,
                provider,
                session_id,
                uploads,
            ),
            name=f"upload-cleanup:{session_id}",
        )
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _wait_and_cleanup(
        self,
        account: Account,
        provider: SessionProvider,
        session_id: str,
        uploads: list[Path],
    ) -> None:
        try:
            await provider.wait_for_session(
                account,
                session_id,
                timeout_s=self.config.timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 -- cleanup must outlive turn failures
            log.debug("upload cleanup wait failed for %s: %s", session_id, exc)
        finally:
            cleanup_uploaded_files(uploads)

    async def start_delegation(
        self,
        account: Account,
        provider: SessionProvider,
        cwd: Path,
        message: str,
        *,
        sandbox: str = "workspace-write",
        model: str | None = None,
        effort: str | None = None,
        approval_policy: str = "on-request",
        parent_session_id: str | None = None,
        session_role: DelegationSessionRole = "delegated",
        web_only: bool = False,
    ) -> tuple[InjectResult, str | None]:
        """Start tracked work and retain a pollable result.

        Machine callers keep the delegated role. A human-started coordinator may
        receive the primary role needed to run its own bounded review lanes; only
        delegated sessions are recorded in the delegated-session tree.
        """
        if not self.config.enabled:
            return InjectResult(False, "message injection is disabled"), None
        if not provider.can_start_session(account):
            return InjectResult(False, _cannot_start(provider, account)), None
        message = message.strip()
        if not message:
            return InjectResult(False, "message is empty"), None
        if self.config.too_long(message):
            return InjectResult(False, "message is too long"), None
        if not cwd.is_dir():
            return InjectResult(False, "working directory does not exist"), None
        if is_deploy_checkout(cwd):
            # A machine-dispatched agent editing the live checkout blocks every
            # unattended deploy tick and has silently reverted uncommitted files
            # there (#786). Workers belong in .worktrees/* under the repo.
            return (
                InjectResult(
                    False,
                    "refusing to delegate into the live deploy checkout — pass --cwd a"
                    " worktree under .worktrees/, or for a read-only review the review"
                    " mirror ~/.cache/agentdeck/review-mirrors/<owner>/<repo>.git",
                ),
                None,
            )
        if session_role == "delegated" and not self._delegation_ready():
            # Before the provider is asked for anything: a child started now could not
            # be recorded under the new rule. Nothing ran, so the caller may retry.
            return (
                InjectResult(
                    False, "delegation storage is not ready (cutover not recorded); retry shortly"
                ),
                None,
            )

        delegation_id = uuid.uuid4().hex
        session_token = uuid.uuid4().hex
        self._remember_delegation(
            DelegationStatus(
                delegation_id, "starting", account.key, session_token=session_token
            )
        )
        self._delegation_tasks[delegation_id] = asyncio.create_task(
            self._guard_delegation(
                delegation_id,
                self._run_delegation(
                    delegation_id,
                    account,
                    provider,
                    cwd,
                    message,
                    sandbox,
                    model,
                    effort,
                    approval_policy,
                    parent_session_id,
                    session_role,
                    session_token,
                    web_only,
                ),
            ),
            name=f"delegation:{delegation_id}",
        )
        return InjectResult(True), delegation_id

    async def _run_delegation(
        self,
        delegation_id: str,
        account: Account,
        provider: SessionProvider,
        cwd: Path,
        message: str,
        sandbox: str,
        model: str | None,
        effort: str | None,
        approval_policy: str = "on-request",
        parent_session_id: str | None = None,
        session_role: DelegationSessionRole = "delegated",
        session_token: str | None = None,
        web_only: bool = False,
    ) -> None:
        session_token = session_token or uuid.uuid4().hex
        started = await provider.start_session(
            account,
            cwd,
            message,
            timeout_s=self.config.timeout_s,
            sandbox=sandbox,
            model=model,
            effort=effort,
            approval_policy=approval_policy,
            delegated=session_role == "delegated",
            session_token=session_token,
            **({"web_only": True} if web_only else {}),
        )
        if not started.accepted or not started.session_id:
            self._remember_delegation(
                DelegationStatus(
                    delegation_id,
                    "failed",
                    account.key,
                    reason=started.reason or "Codex did not return a session id",
                )
            )
            return
        session_key = f"{account.key}:{started.session_id}"
        self._on_session_token(session_token, session_key)
        if session_role == "delegated":
            self._on_delegation_started(session_key, parent_session_id)
        self._remember_delegation(
            DelegationStatus(
                delegation_id,
                "running",
                account.key,
                session_key=session_key,
            )
        )
        # Only the *startup* handshake above is a message-injection-shaped
        # wait. This one spans the delegated subagent's entire task, so it
        # runs on the delegation clock instead of the injection one.
        await self._watch_delegation(
            delegation_id,
            account,
            provider,
            started.session_id,
            timeout_s=self.config.delegation_timeout_s,
        )

    async def _watch_delegation(
        self,
        delegation_id: str,
        account: Account,
        provider: SessionProvider,
        session_id: str,
        *,
        timeout_s: float,
    ) -> None:
        """Wait for a started child to finish and record its final message.

        Only ever waits and reads, so a web process taking over another's
        delegation can run it without sending or starting anything (#2582).
        """
        session_key = f"{account.key}:{session_id}"
        completed = await provider.wait_for_session(
            account,
            session_id,
            timeout_s=timeout_s,
        )
        if not completed.accepted:
            self._remember_delegation(
                DelegationStatus(
                    delegation_id,
                    "failed",
                    account.key,
                    session_key=session_key,
                    reason=completed.reason or "Codex delegation failed",
                )
            )
            return
        final_message = None
        # The provider may say the turn ended before its last line is in the transcript file,
        # and nothing says when that lands.
        for _ in range(50):
            final_message = await provider.session_result(account, session_id)
            if final_message:
                break
            await asyncio.sleep(0.2)
        if not final_message:
            self._remember_delegation(
                DelegationStatus(
                    delegation_id,
                    "failed",
                    account.key,
                    session_key=session_key,
                    reason="Codex completed but its final message was unavailable",
                )
            )
            return
        self._remember_delegation(
            DelegationStatus(
                delegation_id,
                "complete",
                account.key,
                session_key=session_key,
                final_message=final_message,
            )
        )

    async def _guard_delegation(
        self, delegation_id: str, work: Coroutine[Any, Any, None]
    ) -> None:
        """Run one delegation's start or watch, keeping any failure for its caller."""
        try:
            await work
        except asyncio.CancelledError:
            # Only stop() cancels these, and that is the web process going away while
            # the child goes on in the runtime. The saved record stays unfinished so the
            # next web process takes the wait over; only this process's own copy says
            # it stopped (#2582).
            current = self._delegations.get(delegation_id)
            if current is not None:
                self._delegations[delegation_id] = replace(
                    current, state="failed", reason="delegation cancelled"
                )
            raise
        except Exception as exc:  # noqa: BLE001 -- retain failure for the caller
            log.exception("delegation failed for %s", delegation_id)
            current = self._delegations.get(delegation_id)
            if current is not None:
                self._remember_delegation(
                    replace(current, state="failed", reason=str(exc), final_message=None)
                )
        finally:
            self._delegation_tasks.pop(delegation_id, None)

    def start_delegation_takeover(
        self,
        accounts: Callable[[], Iterable[Account]],
        providers: Mapping[str, SessionProvider],
    ) -> None:
        """Keep picking up delegations whose web process exited before they finished."""
        if self._delegation_takeover is None or self._delegation_takeover.done():
            self._delegation_takeover = asyncio.create_task(
                self._take_over_delegations_forever(accounts, providers),
                name="delegation-takeover",
            )

    async def _take_over_delegations_forever(
        self,
        accounts: Callable[[], Iterable[Account]],
        providers: Mapping[str, SessionProvider],
    ) -> None:
        """Take over when a process that could own a delegation exits (#2865).

        A delegation is orphaned only by its owner's exit, so this waits on that exit
        (a pidfd per process) rather than looking every few seconds. Watched: the owner
        of every unfinished delegation, and every sibling web worker under the same
        supervisor — during a deploy the old worker can still start a delegation after
        this one's first pass, and its exit is what orphans it. A process that cannot be
        watched falls back to the old cadence.
        """
        self._delegation_store.prune_delegations(time.time() - DELEGATION_RETENTION_S)
        wake = asyncio.Event()
        exits = pid_watch.ExitWatches(lambda _pid: wake.set())
        try:
            while True:
                wake.clear()
                # A pass that raised, a refused claim, or an owner that died between the
                # pass and the watch leaves a delegation no exit will ever announce: keep
                # the old cadence until none is left (#2865).
                retry = True
                try:
                    self.take_over_delegations(accounts(), providers)
                    exits.watch(self._delegation_owner_pids() | _sibling_pids())
                    retry = self._orphaned_delegations()
                except Exception:  # noqa: BLE001 -- one bad row must not end the loop
                    log.exception("delegation takeover pass failed")
                if retry or exits.unwatched:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), DELEGATION_TAKEOVER_INTERVAL_S)
                else:
                    await wake.wait()
        finally:
            exits.close()

    def _orphaned_delegations(self) -> bool:
        """Whether an unfinished delegation's owner is gone and this process has not
        taken it."""
        me = os.getpid()
        return any(
            record.get("owner_pid") != me
            and str(record["id"]) not in self._delegation_tasks
            and not _process_alive(record.get("owner_pid"))
            for record in self._delegation_store.unfinished_delegations()
        )

    def _delegation_owner_pids(self) -> set[int]:
        """Other processes that own an unfinished delegation this one has not taken."""
        me = os.getpid()
        owners = set()
        for record in self._delegation_store.unfinished_delegations():
            owner = record.get("owner_pid")
            # A recycled pid is no owner: the pass already took its delegations over.
            if isinstance(owner, int) and owner != me and _process_alive(owner):
                owners.add(owner)
        return owners

    def take_over_delegations(
        self, accounts: Iterable[Account], providers: Mapping[str, SessionProvider]
    ) -> None:
        """Watch every unfinished delegation whose watcher process has exited (#2582).

        A deploy runs the old and new web processes side by side for a while, so a
        delegation is taken over only once its owner is gone, never at startup.
        """
        me = os.getpid()
        by_key = {account.key: account for account in accounts}
        for record in self._delegation_store.unfinished_delegations():
            delegation_id = str(record["id"])
            owner = record.get("owner_pid")
            if owner == me or delegation_id in self._delegation_tasks or _process_alive(owner):
                continue
            if not self._delegation_store.claim_delegation(delegation_id, owner, me):
                continue
            status = DelegationStatus.from_record(record)
            self._delegations.pop(delegation_id, None)
            account = by_key.get(status.account_key)
            if account is None or account.provider_id not in providers:
                self._remember_delegation(
                    replace(status, state="failed", reason="account no longer configured")
                )
                continue
            session_key = status.session_key
            if session_key is None and status.session_token:
                session_key = self._session_key_for_token(status.session_token)
            prefix = f"{account.key}:"
            if session_key is None or not session_key.startswith(prefix):
                # Never start it again: the first start may have reached the provider,
                # and a second child is the duplicate delivery the deck must not make.
                self._remember_delegation(
                    replace(
                        status,
                        state="failed",
                        reason=(
                            "the web process restarted while this chat was starting;"
                            " look for it on the deck before relaunching"
                        ),
                    )
                )
                continue
            status = replace(status, state="running", session_key=session_key)
            self._remember_delegation(status)
            spent = time.time() - (status.created_at or time.time())
            remaining = max(
                self.config.delegation_timeout_s - spent, DELEGATION_RESUME_FLOOR_S
            )
            log.info("taking over delegation %s from process %s", delegation_id, owner)
            self._delegation_tasks[delegation_id] = asyncio.create_task(
                self._guard_delegation(
                    delegation_id,
                    self._watch_delegation(
                        delegation_id,
                        account,
                        providers[account.provider_id],
                        session_key.removeprefix(prefix),
                        timeout_s=remaining,
                    ),
                ),
                name=f"delegation:{delegation_id}",
            )

    async def stop(self) -> None:
        if self._delegation_takeover is not None:
            self._delegation_takeover.cancel()
            await asyncio.gather(self._delegation_takeover, return_exceptions=True)
            self._delegation_takeover = None
        tasks = [
            *self._new_tasks.values(),
            *self._delegation_tasks.values(),
            *self._cleanup_tasks,
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._new_tasks.clear()
        self._delegation_tasks.clear()
        self._cleanup_tasks.clear()

    def new_status(self, account_key: str) -> InjectionStatus | None:
        return self._new_status.get(account_key)

    def started_chat(self, token: str) -> StartedChat | None:
        """The start a deck-minted token names, while it is still worth showing."""
        return self._starts.get(token)

    def _record_start(self, start: StartedChat) -> None:
        self._starts[start.token] = start
        while len(self._starts) > self._MAX_STARTS:
            self._starts.pop(next(iter(self._starts)))

    def _settle_new(
        self, account_key: str, session_token: str | None, status: InjectionStatus
    ) -> None:
        """Publish one start's outcome to both readers of it.

        The per-account status is what the composer polls; the per-token record is what a
        status strip polls. They must not drift, so nothing writes only one of them.
        """
        self._new_status[account_key] = status
        start = self._starts.get(session_token) if session_token else None
        if start is not None:
            start.status = status

    def delegation_status(self, delegation_id: str) -> DelegationStatus | None:
        # The saved record first: during a deploy another web process may be the one
        # watching this delegation, and only the store sees what it wrote (#2582).
        record = self._delegation_store.load_delegation(delegation_id)
        if record is not None:
            return DelegationStatus.from_record(record)
        return self._delegations.get(delegation_id)

    def _remember_delegation(self, status: DelegationStatus) -> None:
        previous = self._delegations.pop(status.id, None)
        status = replace(
            status,
            session_token=status.session_token
            or (previous.session_token if previous is not None else None),
            created_at=status.created_at
            or (previous.created_at if previous is not None else None)
            or time.time(),
        )
        self._delegations[status.id] = status
        while len(self._delegations) > self._MAX_STATUSES:
            self._delegations.pop(next(iter(self._delegations)))
        try:
            self._delegation_store.save_delegation({**asdict(status), "owner_pid": os.getpid()})
        except Exception:  # noqa: BLE001 -- losing durability must not fail the delegation
            log.exception("could not save delegation %s", status.id)
