"""Persistent Codex app-server client for agentdeck-owned chats."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
import tomllib
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ... import gh_shim, github_identity, heavy_shim, mac_runner
from ...approval_cache import LEDGER_PATH_ENV
from ...chat_cwd import continued_chat_cwd, cwd_exists
from ...command_artifacts import (
    ACCOUNT_KEY_ENV,
    CONTEXT_DIR_ENV,
    hook_groups,
)
from ...job_scratch import point_chat_temp_files
from ...models import (
    OPEN_QUESTIONS_PREFIX,
    Account,
    ForkFrom,
    InjectResult,
    InteractionOption,
    InteractionQuestion,
    PendingInteraction,
)
from ...public_origin import PUBLIC_URL_ENV, public_origin
from ...rule_shelf import EMERGENCY, Shelf
from ...rule_text import COPIED, entries, lacking, marked, start_block
from .. import account_health
from ..session_roles import (
    SessionRole,
    relocation_notice,
    resolve_session_role,
    stored_session_role,
    wrap_session_guide,
)
from . import (
    APPROVALS_REVIEWER_CONFIG_OVERRIDE,
    LOGIN_SHELL_CONFIG_OVERRIDE,
    NETWORK_ACCESS_CONFIG_OVERRIDE,
    WEB_SEARCH_CONFIG_OVERRIDE,
    WRITABLE_ROOTS_CONFIG_OVERRIDE,
)
from .diagnostics import redact_diagnostic
from .guide_context import is_side_chat, started_role
from .open_questions import OpenQuestions, answer_message, asked_questions
from .rules_in_log import read_rules, role_in_log
from .service_socket import connect as connect_service
from .web_only import (
    WEB_ONLY_CUT_OFF,
    WEB_ONLY_FORK_REFUSAL,
    WEB_ONLY_INSTRUCTIONS,
    WEB_ONLY_RELOAD_REFUSAL,
    WEB_ONLY_SWITCH_REFUSAL,
    WEB_ONLY_TURN_REFUSAL,
    mcp_server_names,
    research_cwd_refusal,
    web_only_config,
)

log = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 30.0

# The app-server emits one JSON-RPC message per stdout line. asyncio's default
# StreamReader limit is 64 KiB, so a single large event (e.g. a big tool result)
# raises LimitOverrunError ("Separator is found, but chunk is longer than
# limit") and kills the whole turn, dropping Codex's final message. Raise the
# per-line buffer so realistic tool output does not break the transport. The
# buffer grows only as far as a line needs, so a high ceiling costs nothing until
# a line is that long.
STDOUT_LINE_LIMIT = 256 * 1024 * 1024

# One ``thread/list`` reply is one stdout line, and every thread in it carries its
# whole first message as ``preview``. A hundred chats opened with 400 KB prompts
# made a 38 MB reply: past the old 16 MiB line limit, so recovery failed at startup
# and the runtime could not come up at all. Small pages keep the reply far below
# the limit; more of them cost only a few requests at startup.
THREAD_LIST_PAGE_SIZE = 20

# stderr is diagnostic rather than protocol data. Drain it in small chunks so
# an unterminated message cannot block the child. Reassemble complete lines so
# secrets split across reads are still redacted; omit overlong lines while the
# bounded system journal retains and rotates the resulting records.
STDERR_CHUNK_LIMIT = 8 * 1024
STDERR_LINE_LIMIT = 8 * 1024
APP_SERVER_SOCKET_WAIT_S = 10.0
# How long the core waits between tries to reach a Codex service it lost (#6670).
RECONNECT_FIRST_S = 0.2
RECONNECT_MAX_S = 30.0
# One app-server hosts every owned thread of an account, and a loaded thread
# holds its lock and rollout files plus its MCP server processes open. Nothing
# unloads a thread a client still subscribes to, so a run of ~170 delegated
# readers exhausted the default 1024 open files and every command failed
# (#2643). Unsubscribe a thread idle this long; Codex unloads it about a minute
# later (`thread_unload_delay_secs`), and `_ensure_loaded` resumes it on demand.
THREAD_IDLE_UNLOAD_S = 600.0
# Headroom above the user manager's default soft limit; the sweep above is the fix.
APP_SERVER_NOFILE = 65536
# What a desktop session hands the user manager; no deck process may keep one (#4340).
ASKPASS_VARIABLES = frozenset({"SSH_ASKPASS", "SUDO_ASKPASS", "GIT_ASKPASS"})
_PROC_ROOT = Path("/proc")
COMMAND_ARTIFACT_HOOK_VERSION_ENV = "AGENTDECK_CODEX_COMMAND_HOOK_VERSION"
COMMAND_ARTIFACT_HOOK_VERSION = "command-result-v1"


def _hook_handler_toml(handler: Mapping[str, Any]) -> str:
    return (
        f"{{ type = {json.dumps(handler['type'])}, "
        f"command = {json.dumps(handler['command'])}, "
        f"timeout = {int(handler['timeout'])} }}"
    )


def _hook_group_toml(group: Mapping[str, Any]) -> str:
    handlers = ", ".join(_hook_handler_toml(handler) for handler in group["hooks"])
    return f"{{ matcher = {json.dumps(group['matcher'])}, hooks = [{handlers}] }}"


def _hook_config_overrides(states: Mapping[str, str] | None = None) -> tuple[str, ...]:
    # Rendered from hook_groups() rather than from one hardcoded handler, because
    # PostToolUse now carries both the capture hook and the approval cache's
    # observer (#1738) and a second `-c` for the same key would replace the first.
    events = tuple(
        f"hooks.{event}=[" + ", ".join(_hook_group_toml(group) for group in groups) + "]"
        for event, groups in hook_groups().items()
    )
    if not states:
        return events
    state_entries = ", ".join(
        f"{json.dumps(key)} = {{ trusted_hash = {json.dumps(value)} }}"
        for key, value in sorted(states.items())
    )
    return (*events, f"hooks.state={{ {state_entries} }}")


#: An answer the deck queued for Codex is tried again after this, doubling up to the
#: most, and never sent once this old (#5400). Well inside the delivery fence's
#: receipt horizon, so a delivered answer's receipt outlives any resend of it.
ANSWER_RETRY_FIRST_S = 30.0
ANSWER_RETRY_MAX_S = 300.0
ANSWER_GIVE_UP_S = 12 * 3600.0

#: ``(thread id, message, delivery id, send)``: how a box answer is handed to Codex.
#: ``send`` takes the arm to call just before its write may begin (#5400).
AnswerDelivery = Callable[
    [str, str, str, Callable[[Callable[[], None]], Awaitable[InjectResult]]],
    Awaitable[InjectResult],
]


async def _unfenced_answer(
    _thread_id: str,
    _message: str,
    _delivery_id: str,
    send: Callable[[Callable[[], None]], Awaitable[InjectResult]],
) -> InjectResult:
    """Without the runtime's fence: a failure after the arm may have landed, so it
    counts as delivered, never sent twice."""
    try:
        return await send(lambda: None)
    except Exception as exc:  # noqa: BLE001 - after the arm, unknown is delivered
        return InjectResult(True, str(exc), write_uncertain=True)


MODEL_UNKNOWN = "the model this chat runs on is not known, so it was not switched"
MODEL_CHANGED = "this chat already runs on another model, so it was not switched"
MODEL_UNCONFIRMED = "Codex did not confirm the switch; sending it again is safe"


#: Sent with every message put into a running turn, so its own item can be told from
#: the message that started the turn (#6026).
STEERED_CLIENT_ID = "agentdeck-steer"
#: The running turn takes no message now; it has a compaction, or is being stopped.
BUSY = "Codex is already working on this thread"


class AppServerError(RuntimeError):
    """The Codex app-server could not complete a request."""

    #: The JSON-RPC ``error`` object, when the app-server answered with one.
    rpc_error: object = None


@dataclass
class _PendingRequest:
    rpc_id: int | str
    method: str
    params: dict[str, Any]
    interaction: PendingInteraction


def _status_type(value: object) -> str:
    if isinstance(value, dict) and isinstance(value.get("type"), str):
        return value["type"]
    return "notLoaded"


def _active_turn_id(thread: dict[str, Any]) -> str | None:
    """The running turn's id in a thread record, when the record lists its turns."""
    turns = thread.get("turns")
    if not isinstance(turns, list):
        return None
    for turn in reversed(turns):
        if (
            isinstance(turn, dict)
            and turn.get("status") == "inProgress"
            and isinstance(turn.get("id"), str)
        ):
            return turn["id"]
    return None


def usage_limit_refusal(turn: dict[str, Any]) -> str:
    """The account's own refusal of this turn, or ``""`` for anything else (#1519).

    A `turn/completed` whose status is `failed` carries a `TurnError`: a `message` and a
    `codexErrorInfo` naming the cause. One cause means *this account cannot run a turn at
    all right now* — `usageLimitExceeded` — and that is a different fact from every other
    failure, because no work was attempted. The poller acts on it: the card moves account
    instead of spending one of its two restarts on an account that would refuse again.

    Only that one cause is reported. `contextWindowExceeded` and `sessionBudgetExceeded`
    are about the turn or the session, not the account, and a worker that hit one really
    did run. Anything this cannot read — a status that is not `failed`, no error, a cause
    it does not recognise, a shape a later Codex invents — answers `""`, which the poller
    reads as "not proven" and handles exactly as it did before this existed.

    Two spellings are accepted because there are two wires: the app-server's JSON-RPC uses
    `codexErrorInfo`/`usageLimitExceeded`, while the rollout the same turn writes to disk
    uses `codex_error_info`/`usage_limit_exceeded`.
    """
    if str(turn.get("status") or "") != "failed":
        return ""
    error = turn.get("error")
    if not isinstance(error, dict):
        return ""
    info = error.get("codexErrorInfo", error.get("codex_error_info"))
    if isinstance(info, dict):
        # The variants carrying detail are single-key objects keyed by the cause name.
        info = next(iter(info), "")
    if not isinstance(info, str) or info not in ("usageLimitExceeded", "usage_limit_exceeded"):
        return ""
    message = error.get("message")
    detail = f": {message}" if isinstance(message, str) and message else ""
    return f"usage_limit_exceeded{detail}"


_MODEL_REFUSALS = frozenset({"modelNotFound", "model_not_found"})


def model_refusal(turn: dict[str, Any]) -> str:
    """Codex's own words when it refused this turn's model for the account, else ``""`` (#5358).

    A chat started on a model the account cannot use (``model_not_found``: "The '<model>'
    model is not supported when using Codex with a ChatGPT account.") fails every turn at
    once, the deck's request for a next step included, because a thread keeps its creation
    model. Only a person can fix that, by starting the work again on another model. Both
    wires' spellings are read, as :func:`usage_limit_refusal` reads them.
    """
    if str(turn.get("status") or "") != "failed":
        return ""
    error = turn.get("error")
    if not isinstance(error, dict):
        return ""
    info = error.get("codexErrorInfo", error.get("codex_error_info"))
    if isinstance(info, dict):
        info = next(iter(info), "")
    if not isinstance(info, str) or info not in _MODEL_REFUSALS:
        return ""
    message = error.get("message")
    return message.strip() if isinstance(message, str) and message.strip() else info


def _turn_failure(turn: object, status: object) -> str:
    """Why a waited-for turn did not complete, naming a usage limit when Codex gave one.

    A turn the account's usage limit refused never ran, which a caller such as the upgrade
    check must not mistake for a broken CLI (#3210).
    """
    reason = f"Codex turn ended with status {status or 'unknown'}"
    refusal = usage_limit_refusal(turn) if isinstance(turn, dict) else ""
    return f"{reason}: {refusal}" if refusal else reason


def _safe_http_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parsed = urlsplit(value)
    return value if parsed.scheme in ("http", "https") and parsed.netloc else None


def _current_mcp_config(account_root: Path) -> dict[str, Any]:
    """Load MCP servers for a new thread from the account's current config.

    The app-server is intentionally long-lived, so its process-level Codex
    configuration can predate a newly configured MCP server.  A thread-level
    override makes fresh threads see the account's current servers without
    restarting the shared process and interrupting other chats.
    """
    path = account_root / "config.toml"
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise AppServerError(f"could not read current Codex config: {exc}") from exc
    servers = config.get("mcp_servers")
    if servers is None:
        return {}
    if not isinstance(servers, dict):
        raise AppServerError("current Codex config has an invalid mcp_servers table")
    return {"mcp_servers": servers}


def _mcp_bearer_token_env_vars(account_root: Path) -> tuple[str, ...]:
    """Names of environment variables needed by configured HTTP MCP servers."""
    servers = _current_mcp_config(account_root).get("mcp_servers", {})
    names = {
        server.get("bearer_token_env_var")
        for server in servers.values()
        if isinstance(server, dict)
    }
    return tuple(sorted(name for name in names if isinstance(name, str)))


def _turn_input(message: str, images: list[Path] | None = None) -> list[dict[str, str]]:
    """Build app-server user input items."""
    items = [{"type": "text", "text": message}] if message else []
    items.extend({"type": "localImage", "path": str(path)} for path in images or [])
    return items


def _questions(params: dict[str, Any]) -> tuple[InteractionQuestion, ...]:
    result = []
    raw_questions = params.get("questions")
    if not isinstance(raw_questions, list):
        return ()
    for raw in raw_questions:
        if not isinstance(raw, dict):
            continue
        question_id = raw.get("id")
        prompt = raw.get("question")
        if not isinstance(question_id, str) or not isinstance(prompt, str):
            continue
        options = []
        for option in raw.get("options") or []:
            if not isinstance(option, dict) or not isinstance(option.get("label"), str):
                continue
            options.append(
                InteractionOption(
                    option["label"],
                    option.get("description") if isinstance(option.get("description"), str) else "",
                )
            )
        result.append(
            InteractionQuestion(
                id=question_id,
                header=raw.get("header") if isinstance(raw.get("header"), str) else "Question",
                prompt=prompt,
                options=tuple(options),
                allow_other=bool(raw.get("isOther")),
                secret=bool(raw.get("isSecret")),
            )
        )
    return tuple(result)


def _mcp_questions(params: dict[str, Any]) -> tuple[InteractionQuestion, ...]:
    schema = params.get("requestedSchema")
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        return ()
    required = set(schema.get("required") or [])
    result = []
    for name, raw in schema["properties"].items():
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        options: list[InteractionOption] = []
        labels = raw.get("enumNames")
        values = raw.get("enum")
        if isinstance(values, list):
            for index, value in enumerate(values):
                if not isinstance(value, str):
                    continue
                label = (
                    labels[index]
                    if isinstance(labels, list)
                    and index < len(labels)
                    and isinstance(labels[index], str)
                    else value
                )
                options.append(InteractionOption(label=label, value=value))
        for option in raw.get("oneOf") or []:
            if isinstance(option, dict) and isinstance(option.get("const"), str):
                options.append(
                    InteractionOption(
                        label=option.get("title")
                        if isinstance(option.get("title"), str)
                        else option["const"],
                        value=option["const"],
                    )
                )
        result.append(
            InteractionQuestion(
                id=name,
                header=raw.get("title") if isinstance(raw.get("title"), str) else name,
                prompt=raw.get("description")
                if isinstance(raw.get("description"), str)
                else name,
                options=tuple(options),
                allow_other=not options,
                secret=False,
            )
        )
        if name not in required and result[-1].prompt == name:
            result[-1] = InteractionQuestion(
                **{**result[-1].__dict__, "prompt": f"{name} (optional)"}
            )
    return tuple(result)


def own_session_meta(path: Path) -> dict[str, Any] | None:
    """The head of a rollout, when AgentDeck started its thread."""
    try:
        with path.open(encoding="utf-8") as handle:
            first = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    payload = first.get("payload") if isinstance(first, dict) else None
    source = payload.get("source") if isinstance(payload, dict) else None
    ours = (
        first.get("type") == "session_meta"
        and isinstance(payload, dict)
        and payload.get("originator") == "agentdeck"
        and payload.get("thread_source") != "subagent"
        and not (isinstance(source, dict) and "subagent" in source)
    )
    return payload if ours else None


def _role_in_log(rollout: Path | None) -> SessionRole | None:
    """The role a chat with no saved one was started in, by its first lines."""
    if rollout is None:
        return None
    return stored_session_role(role_in_log(rollout)) or started_role(rollout)


class CodexAppServer:
    """One long-lived, single-owner app-server process for a Codex account."""

    def __init__(
        self,
        account: Account,
        *,
        on_change: Callable[[str], None] | None = None,
        base_url: str | None = None,
        process_factory=None,
        persistent_backend: bool = True,
        backend_scope: str = "",
        permission_prompts_allowed: Callable[[str], bool] | None = None,
        bypass_permissions_on: Callable[[str], bool] | None = None,
        web_only: Callable[[str], bool] | None = None,
        identity: Callable[[str], tuple[str | None, SessionRole | None]] | None = None,
        artifact_root: Path | None = None,
        open_questions_path: Path | None = None,
        deliver_answer: AnswerDelivery | None = None,
        shelf: Shelf,
        on_reconnected: Callable[[], None] | None = None,
        usage_cache_dir: Path | None = None,
    ) -> None:
        self.account = account
        self._usage_cache_dir = usage_cache_dir  # where a refusal is made known (#6894)
        # Who has this also has a Codex child that died on its own started again.
        self._on_reconnected = on_reconnected
        # Loopback base for AgentDeck's HTTP API, injected as AGENTDECK_URL so
        # threads hosted by this app-server can reach their own transcript
        # without guessing a host. One process hosts many threads, so a
        # per-session key cannot be injected here. None only in unexercised tests.
        self._base_url = base_url
        self._on_change = on_change or (lambda _thread_id: None)
        self._process_factory = process_factory or asyncio.create_subprocess_exec
        self._persistent_backend = persistent_backend
        self._backend_scope = backend_scope
        self._permission_prompts_allowed = permission_prompts_allowed or (
            lambda _thread_id: False
        )
        self._bypass_permissions_on = bypass_permissions_on or (lambda _thread_id: False)
        # Whether a thread is locked to web search (#4381), from the runtime's DB.
        self._web_only_on = web_only or (lambda _thread_id: False)
        # A thread's saved session token and role, from the runtime's DB (#5703).
        self._identity = identity
        # Where start texts and today's rules come from (#6675).
        self._shelf = shelf
        # Threads made here whose first turn is not sent: Codex writes their start text to
        # their log only then, and their token may not be saved yet.
        self._new_threads: set[str] = set()
        # Web-only threads started by this process, until their row is surely written,
        # and those of them whose one turn has not been sent yet.
        self._web_only_started: set[str] = set()
        self._web_only_first_turn: set[str] = set()
        # Web-only threads recovery found running and left alone (#4381).
        self._cut_off_web_only: set[str] = set()
        self._artifact_root = artifact_root
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._start_lock = asyncio.Lock()
        self._backend_lifecycle_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._thread_operation_locks: dict[str, asyncio.Lock] = {}
        # The model Codex has saved for a thread, which its next turn runs on (#5721).
        self._saved_models: dict[str, str] = {}
        # How many effort switches a thread was sent: a message that waited past one
        # drops the effort it was sent with (#5721).
        self._effort_switches: dict[str, int] = defaultdict(int)
        self._next_id = 1
        self._responses: dict[int, asyncio.Future] = {}
        self._owned: set[str] = set()
        self._loaded: set[str] = set()
        # When each loaded thread last became idle with a rollout on disk, on the
        # monotonic clock. A thread not yet given a turn has no rollout and could
        # not be resumed, so it is never here and never unloaded.
        self._idle_since: dict[str, float] = {}
        self._threads: dict[str, dict[str, Any]] = {}
        self._approval_policies: dict[str, str | dict[str, Any]] = {}
        self._sandbox_policies: dict[str, dict[str, Any]] = {}
        self._active_turn: dict[str, str] = {}
        self._shutdown: dict[str, str] | None = None
        self._on_drained: Callable[[], None] | None = None
        self._shutdown_eof = False
        self._stop_requested: dict[str, str] = {}
        # The turn a steered message was written into, until the agent acts after it, and
        # the turn a person stopped (#6026).
        self._unread_steers: dict[str, str] = {}
        # The id of the message each thread's last turn was opened with.
        self._opened_with: dict[str, str | None] = {}
        self._person_stops: dict[str, str] = {}
        self._unread_tasks: set[asyncio.Task] = set()
        self._started_here: set[str] = set()
        self._turn_started_waiters: dict[str, asyncio.Future] = {}
        self._turn_waiters: dict[str, asyncio.Future] = {}
        self._starting: dict[str, dict[str, dict[str, Any]]] = {}
        self._completed_turns: dict[str, dict[str, Any]] = {}
        self._last_results: dict[str, tuple[float, str, str]] = {}
        self._interactions: dict[str, _PendingRequest] = {}
        # Questions asked with `request_user_input_async`, open until answered or
        # dismissed in the deck's box (#5400). No JSON-RPC request backs them.
        self._open_questions = OpenQuestions(open_questions_path)
        self._open_questions.load()
        # The runtime's delivery fence for those answers; unfenced when none is given.
        self._deliver_answer: AnswerDelivery = deliver_answer or _unfenced_answer
        self._answer_tasks: dict[str, asyncio.Task] = {}
        self._backend_env_stale = False
        self._reconnect_task: asyncio.Task | None = None
        self._artifact_hooks_trusted = False
        self._artifact_hooks_requested = False
        self._artifact_hook_states: dict[str, str] = {}

    async def start(self) -> None:
        async with self._start_lock:
            if self._process is not None and self._process.returncode is None:
                return
            if self._shutdown is not None:
                raise AppServerError("Codex runtime is shutting down")
            env = os.environ.copy()
            # An inherited AGENTDECK_SESSION_KEY would name whichever session
            # started this process, and one app-server hosts many threads, so
            # it is wrong for every one of them. Drop both and inject only the
            # base this server actually serves.
            env.pop("AGENTDECK_URL", None)
            # A test deck launched by this chat learns its own address (#6188).
            env.pop(PUBLIC_URL_ENV, None)
            env.pop("AGENTDECK_SESSION_KEY", None)
            env["CODEX_HOME"] = str(self.account.root)
            # One app-server hosts many threads, so account-level attribution is
            # the narrowest truthful consumer name available to the gh shim.
            env["AGENTDECK_GH_CONSUMER"] = self.account.key
            if self._artifact_root is not None:
                env[CONTEXT_DIR_ENV] = str(self._artifact_root)
                env[ACCOUNT_KEY_ENV] = self.account.key
                if self._artifact_hooks_requested:
                    env[COMMAND_ARTIFACT_HOOK_VERSION_ENV] = COMMAND_ARTIFACT_HOOK_VERSION
                    # One ledger per account: a grant is already keyed to a single
                    # thread, so sharing the file across an account's threads
                    # cannot let one worker reuse another's approval (#1738).
                    env[LEDGER_PATH_ENV] = str(
                        self._artifact_root / "approval-cache" / f"{self.account.key}.json"
                    )
            # Same caching, rate-limited `gh` the Claude workers get (#814):
            # every owned agent reads GitHub through one shared budget.
            env["PATH"] = gh_shim.worker_path(env)
            point_chat_temp_files(env)
            # Keep #1346's PATH/Python queue interception even though current
            # Codex also supports per-thread hooks: queue safety must not depend
            # on an optional artifact policy or one provider hook generation.
            # A test run cut by its `timeout` still prints its summary (#6370).
            env["PATH"] = heavy_shim.timeout_path(env)
            # And a test run whose test hangs is ended, naming the test (#6612).
            env["PYTHONPATH"] = heavy_shim.plugin_pythonpath(env)
            env["PATH"] = heavy_shim.worker_path(env)
            # PATH order is not enough on its own: Codex runs commands in a
            # login shell, whose profile can put the real `pytest` back in
            # front of the shim. Every Python the worker starts imports this.
            env["PYTHONPATH"] = heavy_shim.worker_pythonpath(env)
            # Every GitHub transport goes through the owner rule — AgentDeck's
            # credential helper, never the host's `gh` login (#2289).
            github_identity.configure_github_git(env)
            if self._base_url:
                env["AGENTDECK_URL"] = self._base_url
            if self._persistent_backend:
                socket_path = await self._ensure_persistent_backend(env)
                try:
                    self._process = await connect_service(
                        socket_path,
                        wait_s=APP_SERVER_SOCKET_WAIT_S,
                        message_limit=STDOUT_LINE_LIMIT,
                    )
                except TimeoutError as exc:
                    raise AppServerError("the Codex service did not answer") from exc
            else:
                await self._stop_leftover_service()
                hook_config_args = (
                    sum(
                        (
                            ("--config", value)
                            for value in _hook_config_overrides(self._artifact_hook_states)
                        ),
                        (),
                    )
                    if self._artifact_root is not None and self._artifact_hooks_requested
                    else ()
                )
                command = (
                    "codex",
                    "app-server",
                    "--config",
                    WEB_SEARCH_CONFIG_OVERRIDE,
                    "--config",
                    NETWORK_ACCESS_CONFIG_OVERRIDE,
                    "--config",
                    WRITABLE_ROOTS_CONFIG_OVERRIDE,
                    "--config",
                    APPROVALS_REVIEWER_CONFIG_OVERRIDE,
                    "--config",
                    LOGIN_SHELL_CONFIG_OVERRIDE,
                    *hook_config_args,
                    "--stdio",
                )
                try:
                    self._process = await self._process_factory(
                        *command,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env=env,
                        start_new_session=True,
                        limit=STDOUT_LINE_LIMIT,
                    )
                except (OSError, ValueError) as exc:
                    self._process = None
                    raise AppServerError(f"could not start Codex app-server: {exc}") from exc
            self._reader_task = asyncio.create_task(
                self._read_loop(), name=f"codex-app-server:{self.account.key}"
            )
            if self._process.stderr is not None:
                self._stderr_task = asyncio.create_task(
                    self._stderr_loop(), name=f"codex-app-server-stderr:{self.account.key}"
                )
            try:
                hello = await self._request(
                    "initialize",
                    {
                        "clientInfo": {
                            "name": "agentdeck",
                            "title": "agentdeck",
                            "version": "0.3.1",
                        },
                        "capabilities": {
                            "experimentalApi": True,
                            "mcpServerOpenaiFormElicitation": True,
                        },
                    },
                )
                await self._notify("initialized", {})
                if self._persistent_backend and not self._backend_env_stale:
                    self._backend_env_stale = await self._backend_version_stale(hello, env)
                await self._recover_owned()
            except BaseException:
                await self.stop(keep_waiters=self._persistent_backend)
                raise

    def _backend_identity(self) -> tuple[str, Path]:
        identity = f"{self._backend_scope}\0{self.account.root.resolve()}"
        digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
        unit = f"agentdeck-codex-app-server-{digest}.service"
        runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        return unit, runtime_dir / f"agentdeck-app-server-{digest}" / "control.sock"

    async def _ensure_persistent_backend(self, env: dict[str, str]) -> Path:
        """Start the account app-server outside AgentDeck's restartable cgroup."""
        unit, socket_path = self._backend_identity()
        # ``activating`` is systemd starting it again after a crash.
        if await self._backend_property(unit, "ActiveState") in ("active", "activating"):
            self._backend_env_stale = await self._persistent_backend_env_stale(
                env, unit, include_worker_paths=True
            ) or await self._persistent_backend_nofile_stale(unit) or (
                await self._persistent_backend_args_stale(unit)
            ) or await self._persistent_backend_askpass_stale(unit)
        else:
            self._backend_env_stale = False
            codex = shutil.which("codex", path=env.get("PATH")) or "codex"
            command = [
                "systemd-run",
                "--user",
                "--collect",
                f"--unit={unit}",
                "--property=Restart=on-failure",
                "--property=RestartSec=2",
                # The direct child path redacts Codex diagnostics before they
                # reach AgentDeck's journal. A detached service has no such
                # filter, so do not let its raw output leak credentials.
                "--property=StandardOutput=null",
                "--property=StandardError=null",
                f"--property=LimitNOFILE={APP_SERVER_NOFILE}",
                # No desktop password box from a git or ssh call it runs (#4340).
                "--property=UnsetEnvironment=SSH_ASKPASS SUDO_ASKPASS GIT_ASKPASS",
                "--setenv=GIT_TERMINAL_PROMPT=0",
                "--setenv=SSH_ASKPASS_REQUIRE=never",
                f"--property=RuntimeDirectory={socket_path.parent.name}",
                "--property=RuntimeDirectoryMode=0700",
                "--property=RuntimeDirectoryPreserve=restart",
            ]
            # A chat gets what one under the core itself gets. By name alone, so no value
            # is on the command line; nothing else of the core's environment goes along.
            command.extend(
                f"--setenv={name}" for name in sorted(self._service_values(env))
            )
            hook_config_args = (
                sum(
                    (
                        ("--config", value)
                        for value in _hook_config_overrides(self._artifact_hook_states)
                    ),
                    (),
                )
                if self._artifact_root is not None and self._artifact_hooks_requested
                else ()
            )
            command.extend(
                [
                    codex,
                    "app-server",
                    "--config",
                    WEB_SEARCH_CONFIG_OVERRIDE,
                    "--config",
                    NETWORK_ACCESS_CONFIG_OVERRIDE,
                    "--config",
                    WRITABLE_ROOTS_CONFIG_OVERRIDE,
                    "--config",
                    APPROVALS_REVIEWER_CONFIG_OVERRIDE,
                    "--config",
                    LOGIN_SHELL_CONFIG_OVERRIDE,
                    *hook_config_args,
                    "--listen",
                    f"unix://{socket_path}",
                ]
            )
            started = await asyncio.create_subprocess_exec(*command, env=env)
            if await started.wait() != 0:
                raise AppServerError(f"could not start persistent Codex app-server {unit}")
        return socket_path

    def _service_values(self, env: Mapping[str, str]) -> set[str]:
        """The names in ``env`` that a chat in the service needs from the core."""
        named = {
            "CODEX_HOME",
            "PATH",
            "PYTHONPATH",
            "TMPDIR",
            "XDG_DATA_HOME",
            *_mcp_bearer_token_env_vars(self.account.root),
        }
        return {
            name for name in env if name in named or name.startswith(("AGENTDECK_", "GIT_CONFIG_"))
        }

    async def _backend_property(self, unit: str, name: str) -> str:
        """One property of the service as systemd shows it; empty when it cannot say."""
        shown = await asyncio.create_subprocess_exec(
            "systemctl",
            "--user",
            "show",
            f"--property={name}",
            "--value",
            unit,
            stdout=asyncio.subprocess.PIPE,
        )
        stdout, _ = await shown.communicate()
        return stdout.decode(errors="replace").strip() if shown.returncode == 0 else ""

    async def _backend_environ(self, unit: str) -> dict[str, str]:
        """What the running service was started with; empty when it cannot be read."""
        try:
            pid = int(await self._backend_property(unit, "MainPID"))
            raw = (_PROC_ROOT / str(pid) / "environ").read_bytes() if pid > 0 else b""
        except (ValueError, OSError):
            return {}
        items = (item.partition("=") for item in os.fsdecode(raw).split("\0") if item)
        return {name: value for name, _, value in items}

    async def _persistent_backend_env_stale(
        self,
        env: Mapping[str, str],
        unit: str,
        *,
        include_worker_paths: bool = False,
    ) -> bool:
        """True when the service runs with other values than a new one would get.

        It outlives the core, so only this and the idle-only refresh bring it new ones.
        An unreadable answer keeps a working service.
        """
        required = set(_mcp_bearer_token_env_vars(self.account.root)) & env.keys()
        if include_worker_paths:
            # Only here: the idle refresh compares against this process's own
            # environment, whose values are not the ones a chat gets.
            required |= self._service_values(env)
        if not required:
            return False
        inherited = await self._backend_environ(unit)
        return bool(inherited) and any(inherited.get(name) != env[name] for name in required)

    async def _backend_version_stale(self, hello: dict[str, Any], env: dict[str, str]) -> bool:
        """True when the service runs another Codex version than the installed one."""
        running = re.search(r"/(\d+\.\S+)", str(hello.get("userAgent") or ""))
        codex = shutil.which("codex", path=env.get("PATH")) or "codex"
        try:
            asked = await asyncio.create_subprocess_exec(
                codex, "--version", env=env, stdout=asyncio.subprocess.PIPE
            )
            stdout, _ = await asked.communicate()
        except OSError:
            return False
        installed = stdout.decode(errors="replace").split()
        return bool(running and installed) and running[1] != installed[-1]

    async def _persistent_backend_nofile_stale(self, unit: str) -> bool:
        """True when a running backend predates ``APP_SERVER_NOFILE`` (#2643).

        Read once when the client attaches: the limit cannot change while the
        backend runs, so the idle-only refresh replaces it at the next turn start.
        An unreadable answer is not a reason to replace a working backend.
        """
        try:
            return int(await self._backend_property(unit, "LimitNOFILESoft")) < APP_SERVER_NOFILE
        except ValueError:
            return False

    async def _persistent_backend_askpass_stale(self, unit: str) -> bool:
        """True when a running backend can still open a desktop password box (#4340).

        A transient unit inherits the systemd user manager's environment from when it
        started, which the KDE session filled with ``SSH_ASKPASS``; a git call from a
        Codex turn could then open a box nobody sees. Only this owner knows when its
        threads are idle, so the idle-only refresh replaces it, never the host guard.
        An unreadable answer keeps a working backend.
        """
        environ = await self._backend_environ(unit)
        # With DISPLAY set, ssh runs its built-in askpass unless told never to.
        return bool(environ) and (
            environ.get("SSH_ASKPASS_REQUIRE") != "never"
            or any(name in environ for name in ASKPASS_VARIABLES)
        )

    async def _persistent_backend_args_stale(self, unit: str) -> bool:
        """True when a running backend was started without the login-shell override (#3350).

        Like the file limit, a backend's command line cannot change while it runs, so the
        idle-only refresh replaces it. An unreadable answer keeps a working backend.
        """
        started = await self._backend_property(unit, "ExecStart")
        return "app-server" in started and LOGIN_SHELL_CONFIG_OVERRIDE not in started

    async def _stop_leftover_service(self) -> None:
        """With the setting off, end the service an earlier core left running (#6670).

        Two servers must never write one chat. The service's folder is there only while
        it runs, so this costs nothing when there is none.
        """
        unit, socket_path = self._backend_identity()
        if not socket_path.parent.exists():
            return
        stopped = await asyncio.create_subprocess_exec("systemctl", "--user", "stop", unit)
        # 5: systemd knows no such service, so the folder alone was left.
        if await stopped.wait() not in (0, 5):
            raise AppServerError(f"could not stop the left-over Codex service {unit}")

    async def _refresh_persistent_backend_if_idle(self) -> bool:
        """Replace an outdated service only once no chat of it works or waits."""
        if not self._persistent_backend:
            return True
        if not self._backend_env_stale:
            unit, _ = self._backend_identity()
            self._backend_env_stale = await self._persistent_backend_env_stale(
                os.environ, unit
            )
        if not self._backend_env_stale:
            return True
        if any(self.thread_status(thread_id) == "active" for thread_id in self._owned):
            return False
        await self.stop()
        unit, _ = self._backend_identity()
        stopped = await asyncio.create_subprocess_exec(
            "systemctl", "--user", "stop", unit
        )
        if await stopped.wait() != 0:
            raise AppServerError(f"could not refresh persistent Codex app-server {unit}")
        self._backend_env_stale = False
        await self.start()
        return True

    async def stop(self, *, keep_waiters: bool = False) -> None:
        """End the connection, and with it a Codex child of this process.

        ``keep_waiters`` is for a connection to the service that is tried again: a turn
        somebody waits for may still be running there.
        """
        if self._reconnect_task is not None and not keep_waiters:
            if self._reconnect_task is not asyncio.current_task():
                self._reconnect_task.cancel()
            self._reconnect_task = None
        self._artifact_hooks_trusted = False
        process = self._process
        self._process = None
        if process is not None and process.stdin is not None:
            process.stdin.close()
        if process is not None and process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        readers = (self._reader_task, self._stderr_task)
        self._reader_task = None
        self._stderr_task = None
        readers = tuple(
            reader
            for reader in readers
            if reader is not None and reader is not asyncio.current_task()
        )
        for reader in readers:
            reader.cancel()
        if readers:
            await asyncio.gather(*readers, return_exceptions=True)
        self._loaded.clear()
        self._idle_since.clear()
        self._fail_pending(
            AppServerError("Codex app-server stopped"), keep_waiters=keep_waiters
        )

    def _fail_pending(self, exc: Exception, *, keep_waiters: bool = False) -> None:
        waiting = [self._responses, self._turn_started_waiters]
        if not keep_waiters:
            waiting.append(self._turn_waiters)
        for futures in waiting:
            for future in futures.values():
                if not future.done():
                    future.set_exception(exc)
            futures.clear()

    def _service_lost(self) -> None:
        """The connection to the service broke: nobody knows yet what still runs there.

        What was being written is unknown and never written again. Codex sends each
        waiting question again to the next connection, under the same id.
        """
        self._fail_pending(
            AppServerError("the connection to the Codex service broke"), keep_waiters=True
        )
        self._interactions.clear()
        # Codex may read a marked message meanwhile, and nobody is told that it did.
        self._unread_steers.clear()
        log.warning("lost the Codex service of %s; connecting again", self.account.key)
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(
                self._reconnect(), name=f"codex-reconnect:{self.account.key}"
            )

    async def _reconnect(self) -> None:
        delay = RECONNECT_FIRST_S
        while True:
            try:
                await self.start()
                if self._on_reconnected is not None:
                    self._on_reconnected()
                return
            except Exception as exc:  # noqa: BLE001 - tried until the service answers
                log.warning("the Codex service of %s is still away: %s", self.account.key, exc)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_S)

    async def _write(self, message: dict[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise AppServerError("Codex app-server is not running")
        async with self._write_lock:
            process.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
            await process.stdin.drain()

    async def _request(
        self, method: str, params: dict[str, Any], *, timeout_s: float = REQUEST_TIMEOUT_S
    ) -> dict[str, Any]:
        request_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._responses[request_id] = future
        try:
            await self._write({"id": request_id, "method": method, "params": params})
            result = await asyncio.wait_for(future, timeout=timeout_s)
        except TimeoutError as exc:
            raise AppServerError(f"Codex app-server {method} timed out") from exc
        finally:
            self._responses.pop(request_id, None)
        if not isinstance(result, dict):
            raise AppServerError(f"Codex app-server returned an invalid {method} result")
        return result

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"method": method, "params": params})

    async def _read_loop(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            while line := await process.stdout.readline():
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                request_id = message.get("id")
                if request_id in self._responses and "method" not in message:
                    future = self._responses[request_id]
                    if "error" in message:
                        error = AppServerError(str(message["error"]))
                        error.rpc_error = message["error"]
                        future.set_exception(error)
                    else:
                        future.set_result(message.get("result"))
                    continue
                method = message.get("method")
                params = message.get("params")
                if isinstance(method, str) and isinstance(params, dict):
                    if request_id is not None:
                        self._server_request(request_id, method, params)
                    else:
                        self._notification(method, params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- reader failure is reported to callers
            log.exception("Codex app-server reader failed for %s", self.account.key)
            self._fail_pending(AppServerError(str(exc)))
        else:
            # The service manager stops the child alongside the runtime. HTTP
            # requests may hold uvicorn open until it is killed before teardown.
            if self._process is process and self._shutdown is not None:
                self._shutdown_eof = True
                self._save_drained()
        finally:
            if self._process is process:
                self._process = None
                # Loaded is a property of this JSON-RPC connection. A replacement
                # app-server must resume an idle thread before accepting settings
                # updates or a new turn.
                self._loaded.clear()
                self._idle_since.clear()
                if self._persistent_backend or self._on_reconnected is not None:
                    self._service_lost()

    async def _stderr_loop(self) -> None:
        process = self._process
        assert process is not None and process.stderr is not None
        buffered = bytearray()
        dropped_bytes = 0
        try:
            while chunk := await process.stderr.read(STDERR_CHUNK_LIMIT):
                offset = 0
                while offset < len(chunk):
                    newline = chunk.find(b"\n", offset)
                    end = newline + 1 if newline >= 0 else len(chunk)
                    part = chunk[offset:end]
                    offset = end
                    if dropped_bytes:
                        dropped_bytes += len(part)
                        if newline >= 0:
                            log.warning(
                                "Codex app-server stderr for %s: omitted oversized "
                                "stderr line (%d bytes)",
                                self.account.key,
                                dropped_bytes,
                            )
                            dropped_bytes = 0
                        continue
                    if len(buffered) + len(part) > STDERR_LINE_LIMIT:
                        dropped_bytes = len(buffered) + len(part)
                        buffered.clear()
                        if newline >= 0:
                            log.warning(
                                "Codex app-server stderr for %s: omitted oversized "
                                "stderr line (%d bytes)",
                                self.account.key,
                                dropped_bytes,
                            )
                            dropped_bytes = 0
                        continue
                    buffered.extend(part)
                    if newline < 0:
                        continue
                    diagnostic = buffered.rstrip(b"\r\n").decode(
                        "utf-8", errors="replace"
                    )
                    buffered.clear()
                    if diagnostic:
                        log.warning(
                            "Codex app-server stderr for %s: %s",
                            self.account.key,
                            redact_diagnostic(diagnostic),
                        )
            if dropped_bytes:
                log.warning(
                    "Codex app-server stderr for %s: omitted oversized stderr line (%d bytes)",
                    self.account.key,
                    dropped_bytes,
                )
            elif buffered:
                diagnostic = buffered.decode("utf-8", errors="replace")
                if diagnostic:
                    log.warning(
                        "Codex app-server stderr for %s: %s",
                        self.account.key,
                        redact_diagnostic(diagnostic),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- diagnostics must not affect JSON-RPC
            log.exception(
                "Codex app-server stderr reader failed for %s", self.account.key
            )

    async def _list_persisted_threads(self) -> list[Any]:
        """Return every persisted thread, following ``nextCursor`` to the end.

        A single page used to be read, so a deck-owned chat older than the 200
        newest threads lost its send path after a restart (#2650).
        """
        threads: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            # Codex currently persists threads started through app-server with
            # source kind ``vscode``. Include both persisted kinds; the list
            # response loses ``threadSource`` after restart, so ownership must
            # be recovered from AgentDeck's durable transcript originator.
            #
            # ``useStateDbOnly`` answers from Codex's state database. Without it Codex
            # walks the rollout files for every page: 115 pages took 113 s on live and
            # still skipped 101 of 2,395 threads, while this takes about a second and
            # returns them all with identical records (#4100).
            params: dict[str, Any] = {
                "sourceKinds": ["appServer", "vscode"],
                "limit": THREAD_LIST_PAGE_SIZE,
                "useStateDbOnly": True,
            }
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._request("thread/list", params)
            threads.extend(result.get("data") or [])
            cursor = result.get("nextCursor")
            # A repeated cursor would loop forever; stop rather than spin.
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                return threads
            seen.add(cursor)

    async def _recover_owned(self) -> None:
        # Turns this process saw start, before the connection broke.
        before = dict(self._active_turn)
        owned = []
        for thread in await self._list_persisted_threads():
            if not isinstance(thread, dict) or not self._was_started_by_agentdeck(thread):
                continue
            thread_id = thread.get("id")
            if isinstance(thread_id, str):
                self._owned.add(thread_id)
                self._threads[thread_id] = thread
                if _status_type(thread.get("status")) == "active":
                    if self._refuse_web_only_reload(thread_id):
                        await self._cut_off_web_only_thread(thread_id, thread)
                        continue
                    owned.append(thread_id)
        # The persistent app-server replays unresolved approvals and questions
        # when a replacement AgentDeck client resumes the thread.
        known: set[str] = set()  # turns that still run, or whose end was just told
        for thread_id in owned:
            # The turn can end before its place in the history is read (as in turn/start).
            early = self._starting[thread_id] = {}
            try:
                resumed = await self._request("thread/resume", self._resume_params(thread_id))
                turn_id = _active_turn_id(resumed.get("thread") or {})
                if turn_id is None:
                    # Codex may leave the turns of a long chat out of this answer.
                    latest = await self.read_turn(thread_id)
                    if latest is not None and latest.get("status") == "inProgress":
                        turn_id = latest["id"]
            except AppServerError as exc:
                if exc.rpc_error is None:
                    raise
                log.warning("could not rejoin Codex thread %s: %s", thread_id, exc)
                continue
            finally:
                del self._starting[thread_id]
            thread = resumed.get("thread")
            if isinstance(thread, dict):
                self._threads[thread_id] = thread
            known.update(early)
            if turn_id is not None and turn_id not in early:
                known.add(turn_id)
                self._note_turn(thread_id, turn_id)
            elif thread_id not in self._active_turn:
                self._threads[thread_id]["status"] = {"type": "idle"}
            self._record_approval_policy(thread_id, resumed)
            self._loaded.add(thread_id)
            if thread_id not in self._active_turn:
                self._idle_since[thread_id] = time.monotonic()
        for thread_id, turn_id in before.items():
            if turn_id not in known:
                await self._settle_lost_turn(thread_id, turn_id)

    async def _settle_lost_turn(self, thread_id: str, turn_id: str) -> None:
        """Report how a turn ended while this process was not connected (#6670)."""
        turn = await self.read_turn(thread_id, turn_id)
        if turn is None or turn.get("status") == "inProgress":
            # The server that ran it is gone.
            turn = {"id": turn_id, "status": "interrupted"}
        self._notification("turn/completed", {"threadId": thread_id, "turn": turn})

    async def read_turn(self, thread_id: str, turn_id: str | None = None) -> dict[str, Any] | None:
        """A turn from the thread's history, the latest one when ``turn_id`` is None."""
        try:
            page = await self._request(
                "thread/turns/list",
                {"threadId": thread_id, "limit": 1 if turn_id is None else 10},
            )
        except AppServerError as exc:
            if exc.rpc_error is None:
                raise
            log.warning("could not read the turns of Codex thread %s: %s", thread_id, exc)
            return None
        for turn in page.get("data") or []:
            if isinstance(turn, dict) and turn_id in (None, turn.get("id")):
                return turn
        return None

    async def recall_result(self, thread_id: str, since: float) -> None:
        """Take in the result of a turn that ended while no core was connected (#6670).

        A turn that was cut off is left out: the restart's own scan wakes that chat.
        """
        rejoins = self._persistent_backend or self._on_reconnected is not None
        if not rejoins or self.active_turn(thread_id) is not None:
            return
        turn = await self.read_turn(thread_id)
        ended = turn.get("completedAt") if turn is not None else None
        # Codex gives whole seconds.
        if (
            turn is None
            or turn.get("status") not in ("completed", "failed")
            or not isinstance(ended, int)
            or ended < int(since)
        ):
            return
        self._last_results[thread_id] = (
            max(float(ended), since),
            turn["status"],
            self._keep_refusal(turn, float(ended)),
        )

    def _keep_refusal(self, turn: dict[str, Any], ended: float) -> str:
        """``usage_limit_refusal``, told to everyone who picks an account, as Claude's is (#6894).

        Codex names no reset time, so the next usage reading with room in it clears this."""
        refusal = usage_limit_refusal(turn)
        if refusal:
            account_health.trip_hard_quota(
                self._usage_cache_dir,
                self.account.key,
                reason="Codex account usage limit reached",
                evidence=refusal,
                now=datetime.fromtimestamp(ended, UTC),
            )
        return refusal

    def _is_web_only(self, thread_id: str) -> bool:
        """Whether this thread is locked to web search; a failed read says yes (#4381)."""
        if thread_id in self._web_only_started:
            return True
        try:
            return bool(self._web_only_on(thread_id))
        except Exception:
            log.warning(
                "could not read whether Codex thread %s is web-only; treating it as such",
                thread_id,
                exc_info=True,
            )
            return True

    def _refuse_web_only_reload(self, thread_id: str) -> bool:
        """Whether resuming this thread must be refused: it is web-only (#4381).

        A web-only thread keeps the lock it was started with only while that start's
        process holds it; ``thread/resume`` is never sent for one, from any path.
        """
        return self._is_web_only(thread_id)

    async def _cut_off_web_only_thread(self, thread_id: str, thread: dict[str, Any]) -> None:
        """Leave a running web-only thread unresumed and record it as cut off (#4381)."""
        turn_id = _active_turn_id(thread)
        if turn_id is not None:
            try:
                await self._interrupt_turn(thread_id, turn_id)
            except AppServerError as exc:
                log.info("could not interrupt cut-off web-only thread %s: %s", thread_id, exc)
        self._cut_off_web_only.add(thread_id)
        self._active_turn.pop(thread_id, None)
        # Nothing subscribes to it now, so its cached `active` would never change and
        # would keep the backend from refreshing.
        self._threads[thread_id] = {**thread, "status": {"type": "notLoaded"}}
        self._last_results[thread_id] = (time.time(), "failed", WEB_ONLY_CUT_OFF)

    def _was_started_by_agentdeck(self, thread: dict[str, Any]) -> bool:
        """Check the persisted session marker without trusting arbitrary paths."""
        raw_path = thread.get("path")
        if not isinstance(raw_path, str):
            return False
        try:
            path = Path(raw_path).resolve()
            sessions_root = (self.account.root / "sessions").resolve()
            path.relative_to(sessions_root)
        except (OSError, ValueError):
            return False
        return own_session_meta(path) is not None

    def _notification(self, method: str, params: dict[str, Any]) -> None:
        thread_id = params.get("threadId")
        if method == "thread/started":
            thread = params.get("thread")
            if isinstance(thread, dict) and isinstance(thread.get("id"), str):
                thread_id = thread["id"]
                self._threads[thread_id] = thread
                self._loaded.add(thread_id)
        elif method == "thread/status/changed" and isinstance(thread_id, str):
            self._threads.setdefault(thread_id, {})["status"] = params.get("status")
        elif method == "thread/settings/updated" and isinstance(thread_id, str):
            settings = params.get("threadSettings")
            if isinstance(settings, dict):
                self._record_approval_policy(thread_id, settings)
        elif method == "thread/closed" and isinstance(thread_id, str):
            self._loaded.discard(thread_id)
            self._idle_since.pop(thread_id, None)
        elif method == "turn/started" and isinstance(thread_id, str):
            turn = params.get("turn")
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                turn_id = turn["id"]
                self._note_turn(thread_id, turn_id)
                self._idle_since.pop(thread_id, None)
                waiter = self._turn_started_waiters.pop(thread_id, None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(turn_id)
        elif method == "turn/completed" and isinstance(thread_id, str):
            turn = params.get("turn")
            if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                turn_id = turn["id"]
                # The child can report the shutdown abort before our reader
                # drains. Only a matching interrupted finish preserves the claim.
                if thread_id in self._starting:
                    self._starting[thread_id][turn_id] = turn
                if self._active_turn.get(thread_id) == turn_id:
                    self._active_turn.pop(thread_id)
                    if self._persistent_backend and thread_id in self._threads:
                        # A record read while the turn ended still says active, and an
                        # outdated service is replaced only when no chat is (#6670).
                        self._threads[thread_id]["status"] = {"type": "idle"}
                if (
                    self._shutdown is not None
                    and self._shutdown.get(thread_id) == turn_id
                    and turn.get("status") != "interrupted"
                ):
                    self._shutdown.pop(thread_id)
                if thread_id in self._loaded:
                    self._idle_since[thread_id] = time.monotonic()
                self._last_results[thread_id] = (
                    time.time(),
                    str(turn.get("status") or "unknown"),
                    self._keep_refusal(turn, time.time()),
                )
                waiter = self._turn_waiters.pop(turn_id, None)
                if waiter is not None and not waiter.done():
                    waiter.set_result(turn)
                else:
                    self._completed_turns[turn_id] = turn
                self._follow_up_unread(thread_id, turn_id)
        elif method == "item/started" and isinstance(thread_id, str):
            self._note_steer_read(thread_id, params)
        elif method == "item/completed" and isinstance(thread_id, str):
            item = params.get("item")
            self._note_async_questions(thread_id, item)
        elif method == "serverRequest/resolved":
            resolved = params.get("requestId")
            for token, request in list(self._interactions.items()):
                if request.rpc_id == resolved:
                    del self._interactions[token]
        if isinstance(thread_id, str):
            self._on_change(thread_id)

    def _note_steer_read(self, thread_id: str, params: dict[str, Any]) -> None:
        """Whether the running turn holds a steered message the agent has not acted on."""
        item = params.get("item")
        turn_id = params.get("turnId")
        if not isinstance(item, dict) or not isinstance(turn_id, str):
            return
        if item.get("type") == "userMessage":
            given = item.get("clientId")
            if given and given != self._opened_with.get(thread_id):
                self._unread_steers[thread_id] = turn_id
        elif item.get("type") != "contextCompaction":
            self._unread_steers.pop(thread_id, None)

    def _follow_up_unread(self, thread_id: str, turn_id: str) -> None:
        """Start a turn for a steered message whose own turn ended before it was read.

        Codex keeps such a message in the thread but does nothing with it, so a message
        sent just before Stop would go unanswered (#6026). A stop of the runtime's own
        (a parked or released worker, a shutdown) wants the chat quiet.
        """
        unread = self._unread_steers.pop(thread_id, None) == turn_id
        by_person = self._person_stops.pop(thread_id, None) == turn_id
        stopped = self._stop_requested.get(thread_id) == turn_id
        if not unread or self._shutdown is not None or (stopped and not by_person):
            return
        task = asyncio.create_task(
            self._answer_unread(thread_id), name=f"codex-unread-{thread_id}"
        )
        self._unread_tasks.add(task)
        task.add_done_callback(self._unread_tasks.discard)

    async def _answer_unread(self, thread_id: str) -> None:
        """One turn with no text of its own: the message is already in the thread."""
        try:
            async with self._thread_operation_lock(thread_id):
                if self.active_turn(thread_id) is not None:
                    return  # a later message's turn reads this one too
                result = await self._start_turn_unlocked(thread_id, "", wait=False)
            reason = None if result.accepted else result.reason
        except Exception as exc:  # noqa: BLE001 - never tried twice: it may have started
            reason = str(exc) or type(exc).__name__
        if reason is not None:
            log.warning("codex thread %s: an unread message has no turn: %s", thread_id, reason)

    def _server_request(self, request_id: int | str, method: str, params: dict[str, Any]) -> None:
        thread_id = params.get("threadId")
        if not isinstance(thread_id, str) or thread_id not in self._owned:
            return
        token = secrets.token_urlsafe(18)
        if self._persistent_backend:
            # Codex sends a waiting request again, unchanged, to each new connection: the
            # same id keeps the box on a person's screen, and their answer, valid.
            asked = json.dumps([request_id, method, params], sort_keys=True)
            token = hashlib.sha256(asked.encode()).hexdigest()[:24]
        turn_id = params.get("turnId") if isinstance(params.get("turnId"), str) else None
        if method == "item/tool/requestUserInput":
            interaction = PendingInteraction(
                id=token,
                kind="question",
                thread_id=thread_id,
                turn_id=turn_id,
                title="Codex needs your answer",
                questions=_questions(params),
            )
        elif method == "item/commandExecution/requestApproval":
            network = params.get("networkApprovalContext")
            network_message = None
            if isinstance(network, dict):
                protocol = network.get("protocol", "network")
                network_message = f"{protocol}://{network.get('host', '')}"
            interaction = PendingInteraction(
                id=token,
                kind="command_approval",
                thread_id=thread_id,
                turn_id=turn_id,
                title="Approve command?",
                message=network_message
                or (params.get("reason") if isinstance(params.get("reason"), str) else None),
                command=params.get("command") if isinstance(params.get("command"), str) else None,
                cwd=str(params["cwd"]) if params.get("cwd") is not None else None,
                decisions=("accept", "acceptForSession", "decline", "cancel"),
            )
        elif method == "item/fileChange/requestApproval":
            interaction = PendingInteraction(
                id=token,
                kind="file_approval",
                thread_id=thread_id,
                turn_id=turn_id,
                title="Approve file changes?",
                message=params.get("reason") if isinstance(params.get("reason"), str) else None,
                cwd=params.get("grantRoot")
                if isinstance(params.get("grantRoot"), str)
                else None,
                decisions=("accept", "acceptForSession", "decline", "cancel"),
            )
        elif method == "item/permissions/requestApproval":
            interaction = PendingInteraction(
                id=token,
                kind="permission",
                thread_id=thread_id,
                turn_id=turn_id,
                title="Grant additional permissions?",
                message=params.get("reason") if isinstance(params.get("reason"), str) else None,
                cwd=params.get("cwd") if isinstance(params.get("cwd"), str) else None,
                decisions=("accept", "acceptForSession", "decline", "cancel"),
            )
        elif method == "mcpServer/elicitation/request":
            mode = params.get("mode")
            interaction = PendingInteraction(
                id=token,
                kind="mcp_url" if mode == "url" else "mcp_form",
                thread_id=thread_id,
                turn_id=turn_id,
                title=f"Input requested by {params.get('serverName', 'an app')}",
                message=params.get("message") if isinstance(params.get("message"), str) else None,
                questions=_mcp_questions(params),
                url=_safe_http_url(params.get("url")),
                decisions=("accept", "decline", "cancel"),
            )
        else:
            return
        if turn_id is not None:
            self._note_turn(thread_id, turn_id)
        self._interactions[token] = _PendingRequest(request_id, method, params, interaction)
        self._on_change(thread_id)

    def _note_async_questions(self, thread_id: str, item: object) -> None:
        """Open the questions an owned chat's async question call asks (#5400)."""
        if thread_id not in self._owned:
            return
        asked = asked_questions(item)
        if not asked or not self._open_questions.add(thread_id, asked, time.time()):
            return
        try:
            self._open_questions.save()
        except OSError as exc:
            # Still shown until a restart; the chat's text lists the questions too.
            log.warning("could not save Codex open questions: %s", exc)

    def owns(self, thread_id: str) -> bool:
        return thread_id in self._owned

    def owned_threads(self) -> frozenset[str]:
        """Return a stable snapshot for the external runtime API."""
        return frozenset(self._owned)

    def adopt_owned(self, thread_ids: set[str]) -> None:
        """Recover persisted keyed threads that ``thread/list`` did not return.

        A durable worker record is a lead, not authorization by itself. Re-check the rollout's
        AgentDeck origin marker before adding it to the owned set.
        """
        sessions = self.account.root / "sessions"
        for thread_id in thread_ids - self._owned:
            matches = list(sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl"))
            if not matches:
                continue
            path = max(matches, key=lambda candidate: candidate.stat().st_mtime)
            thread = {"id": thread_id, "path": str(path)}
            if self._was_started_by_agentdeck(thread):
                self._owned.add(thread_id)
                self._threads.setdefault(thread_id, thread)

    def turns_a_restart_would_cut(self) -> int:
        """Running turns that would not go on: all of them without the service, and a
        web-only one in any case, as its lock is never loaded again (#4381)."""
        return sum(
            self.blocking_interaction(thread_id) is None
            and (not self._persistent_backend or self._is_web_only(thread_id))
            for thread_id in self._active_turn
            if thread_id in self._owned
        )

    def _note_turn(self, thread_id: str, turn_id: str) -> None:
        self._started_here.add(thread_id)
        self._active_turn[thread_id] = turn_id
        if self._shutdown is not None:
            self._shutdown[thread_id] = turn_id

    def _save_drained(self) -> None:
        if self._shutdown_eof and self._on_drained is not None:
            self._on_drained()

    def capture_shutdown(self, on_drained: Callable[[], None] | None = None) -> None:
        # Called from the first stop signal, before uvicorn drains requests.
        if self._shutdown is None and not self._persistent_backend:
            self._on_drained = on_drained
            self._shutdown = self._active_turn.copy()
            for request in tuple(self._interactions.values()):
                self._shutdown.pop(request.interaction.thread_id, None)

    def shutdown_turns(self) -> dict[str, str]:
        return {
            thread: turn
            for thread, turn in (self._shutdown or {}).items()
            if thread in self._owned
            and thread not in self._starting
            and self._stop_requested.get(thread) != turn
            and not self.blocking_interaction(thread)
            and not self._is_web_only(thread)
        }

    def shutdown_abort(self, thread_id: str, turn_id: str, ttl_s: float) -> bool:
        """Only an exact, recent terminal abort counts. Never skip a torn tail."""
        if (
            self._persistent_backend
            or thread_id in self._started_here
            or thread_id in self._last_results
            or self.blocking_interaction(thread_id)
        ):
            return False
        thread = self._threads.get(thread_id, {})
        if not self._was_started_by_agentdeck(thread):
            return False
        try:
            with Path(thread["path"]).open("rb") as stream:
                stream.seek(max(0, stream.seek(0, 2) - 4096))
                tail = stream.read()
            if not tail.endswith(b"\n"):
                return False
            event = json.loads(tail.splitlines()[-1])
            payload = event["payload"]
            at = datetime.fromisoformat(event["timestamp"])
            return (
                event["type"] == "event_msg"
                and payload["type"] == "turn_aborted"
                and payload["reason"] == "interrupted"
                and payload["turn_id"] == turn_id
                and at.tzinfo is not None
                and 0 <= time.time() - at.timestamp() < ttl_s
            )
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError):
            return False

    @property
    def connected(self) -> bool:
        """Joined to Codex, with the threads' turns read."""
        process = self._process
        return process is not None and process.returncode is None and not self._start_lock.locked()

    def was_stopped(self, thread_id: str, turn_id: str) -> bool:
        """Whether this process asked for the end of that turn."""
        return self._stop_requested.get(thread_id) == turn_id

    def active_turn(self, thread_id: str) -> str | None:
        return self._active_turn.get(thread_id)

    def thread_status(self, thread_id: str) -> str:
        if thread_id in self._active_turn:
            return "active"
        return _status_type(self._threads.get(thread_id, {}).get("status"))

    def interaction(self, thread_id: str) -> PendingInteraction | None:
        """The box to show: a request Codex waits on first, else the open async questions."""
        blocking = self.blocking_interaction(thread_id)
        if blocking is not None:
            return blocking
        if thread_id not in self._owned:
            return None
        return self._open_questions.interaction(thread_id)

    def pending_ids(self, thread_id: str) -> list[str]:
        ids = [
            r.interaction.id
            for r in self._interactions.values()
            if r.interaction.thread_id == thread_id
        ]
        if box := self._open_questions.interaction(thread_id):
            ids.append(box.id)
        return ids

    def blocking_interaction(self, thread_id: str) -> PendingInteraction | None:
        """A server request the running turn waits on; async questions block nothing."""
        for request in reversed(tuple(self._interactions.values())):
            if request.interaction.thread_id == thread_id:
                return request.interaction
        return None

    def _resume_params(self, thread_id: str) -> dict[str, Any]:
        params = {
            "threadId": thread_id,
            "approvalsReviewer": (
                "user" if self._permission_prompts_allowed(thread_id) else "auto_review"
            ),
        }
        if self._permission_prompts_allowed(thread_id):
            params["approvalPolicy"] = "on-request"
        if self._bypass_permissions_on(thread_id):
            # A thread's settings live in the app-server, not its rollout, so a
            # reload would otherwise fall back to the process's sandbox (#4092).
            params["approvalPolicy"] = "never"
            params["sandbox"] = "danger-full-access"
        # Codex keeps a thread's instructions only while it is loaded: resumed without
        # them, its next compaction drops the whole guide, the token included (#5703).
        identity = self._saved_identity(thread_id)
        guide = self._session_guide(thread_id, *identity) if identity is not None else None
        if guide is not None:
            params["developerInstructions"] = guide
        return params

    def _rollout(self, thread_id: str) -> Path | None:
        path = self._threads.get(thread_id, {}).get("path")
        return Path(path) if isinstance(path, str) and path else None

    def _saved_identity(self, thread_id: str) -> tuple[str | None, SessionRole | None] | None:
        """This thread's saved token and role, or ``None`` when they cannot be read."""
        if self._identity is None:
            return None
        try:
            return self._identity(thread_id)
        except Exception:
            log.warning(
                "could not read the identity of Codex thread %s; its guide is not resent",
                thread_id,  # alone: the error's own text could hold the token
            )
            return None

    def _session_guide(
        self, thread_id: str, token: str | None, role: SessionRole | None
    ) -> str | None:
        """This thread's guide as it reads now, or ``None`` when its role is not known."""
        rollout = self._rollout(thread_id)
        role = role or _role_in_log(rollout)
        if role is None:
            log.warning(
                "could not read the role of Codex thread %s; its guide is not resent", thread_id
            )
            return None
        text = self._todays_rules(role, token, EMERGENCY)
        return start_block(role, text, copied=is_side_chat(rollout))

    def _todays_rules(self, role: SessionRole, token: str | None, otherwise: str = "") -> str:
        return self._shelf.start(
            role,
            "codex",
            token=token,
            address=public_origin(),
            mac=mac_runner.switched_on(token),
            otherwise=otherwise,
        ).text

    async def _tell_rules(self, thread_id: str) -> None:
        """Give a thread the rules it lacks, just before a turn (#6675).

        What it holds is read from its own log each time, so a rule told before a crash or a
        refused turn is not told again, and one lost to a compaction is. Any doubt adds
        nothing: the turn goes on, and the next one asks again."""
        if thread_id in self._new_threads:
            self._new_threads.discard(thread_id)
            return
        try:
            rollout = self._rollout(thread_id)
            identity = self._saved_identity(thread_id) if rollout is not None else None
            if rollout is None or identity is None or self._is_web_only(thread_id):
                return
            token, role = identity
            role = role or _role_in_log(rollout)
            shown = await asyncio.to_thread(read_rules, rollout)
            # Without its token today's text would be another chat's.
            if token is None or role is None or shown is None:
                log.warning("what Codex thread %s holds is not known: no rules told", thread_id)
                return
            text = self._todays_rules(role, token)
            if not text or not (missing := lacking(shown.held, entries(text))):
                return
            copied = f"{COPIED}\n" if shown.copied and not shown.held else ""
            if await self._add_guide(thread_id, marked("turn", copied + missing[0]).strip()):
                log.info("Codex thread %s was told the rules it lacked", thread_id)
        except Exception as exc:  # noqa: BLE001 - a rule never stops the turn it precedes
            # The kind alone: the error's own text could hold the token.
            log.warning("no rules told to Codex thread %s: %s", thread_id, type(exc).__name__)

    async def _add_guide(self, thread_id: str, guide: str) -> bool:
        """Put a thread's own guide after its history; ``False`` when Codex did not take it.

        As an instruction message of its own, never inside the person's message: a
        compaction keeps what the person sent, so the guide would stay there beside the
        one Codex adds again from ``developerInstructions`` (#5709).
        """
        content = [{"type": "input_text", "text": guide}]
        item = {"type": "message", "role": "developer", "content": content}
        try:
            await self._request("thread/inject_items", {"threadId": thread_id, "items": [item]})
        except AppServerError:
            # The chat alone: the error's own text could hold the token.
            log.warning("Codex did not take the guide of thread %s", thread_id)
            return False
        return True

    def _record_approval_policy(self, thread_id: str, payload: dict[str, Any]) -> None:
        policy = payload.get("approvalPolicy")
        if isinstance(policy, (str, dict)):
            self._approval_policies[thread_id] = policy
        sandbox = payload.get("sandbox")
        if isinstance(sandbox, dict):
            self._sandbox_policies[thread_id] = sandbox
        model = payload.get("model")
        if isinstance(model, str) and model:
            self._saved_models[thread_id] = model

    def approval_policy(self, thread_id: str) -> str | dict[str, Any] | None:
        return self._approval_policies.get(thread_id)

    async def current_approval_policy(
        self, thread_id: str
    ) -> str | dict[str, Any] | None:
        """Load an owned thread and return the policy that must be restored later."""
        await self.start()
        async with self._thread_operation_lock(thread_id):
            if thread_id not in self._owned:
                return None
            await self._ensure_loaded(thread_id)
            return self.approval_policy(thread_id)

    async def current_permission_settings(self, thread_id: str) -> dict[str, Any] | None:
        """Load an owned thread and return what switching bypass off must restore."""
        await self.start()
        async with self._thread_operation_lock(thread_id):
            if thread_id not in self._owned:
                return None
            await self._ensure_loaded(thread_id)
            policy = self.approval_policy(thread_id)
            sandbox = self._sandbox_policies.get(thread_id)
            if policy is None or sandbox is None:
                return None
            return {"approvalPolicy": policy, "sandboxPolicy": sandbox}

    def last_result(self, thread_id: str) -> tuple[float, str, str] | None:
        """When this thread's last turn finished, its status, and any refusal it named."""
        return self._last_results.get(thread_id)

    async def create_thread(
        self,
        cwd: Path,
        *,
        sandbox: str | None = None,
        model: str | None = None,
        approval_policy: str | None = None,
        delegated: bool = False,
        role: SessionRole | None = None,
        session_token: str | None = None,
        fork_from: ForkFrom | None = None,
        web_only: bool = False,
    ) -> InjectResult:
        resolved_role = resolve_session_role(delegated=delegated, role=role)
        if fork_from is not None and (web_only or self._is_web_only(fork_from.session_id)):
            # A side chat would hold the same conversation with none of the lock (#4381).
            return InjectResult(False, WEB_ONLY_FORK_REFUSAL)
        if web_only:
            refusal = research_cwd_refusal(cwd)
            if refusal is not None:
                return InjectResult(False, refusal)
        await self.start()
        async with self._backend_lifecycle_lock:
            # An old service that is busy still takes new work (#6670).
            await self._refresh_persistent_backend_if_idle()
            thread_config = _current_mcp_config(self.account.root)
            if web_only:
                # Every server either the account's file or this long-lived process
                # knows, off by name; a failed read starts nothing.
                effective = await self._request("config/read", {"cwd": str(cwd)})
                loaded = effective.get("config") if isinstance(effective, dict) else None
                if not isinstance(loaded, dict):
                    return InjectResult(False, "Codex did not report its configuration")
                thread_config = web_only_config(mcp_server_names(thread_config, loaded))
                sandbox, approval_policy = "read-only", "never"
            guide = (
                WEB_ONLY_INSTRUCTIONS
                if web_only
                else start_block(
                    resolved_role,
                    self._todays_rules(resolved_role, session_token, EMERGENCY),
                    copied=fork_from is not None,
                )
            )
            params = {
                "cwd": str(cwd),
                "developerInstructions": guide,
                "ephemeral": False,
                "threadSource": "agentdeck",
            }
            if thread_config:
                params["config"] = thread_config
            if sandbox is not None:
                params["sandbox"] = sandbox
            if model is not None:
                params["model"] = model
            if approval_policy is not None:
                params["approvalPolicy"] = approval_policy
            if fork_from is not None:
                # A side chat (#2485): a new thread holding the source's turns up to and
                # including the chosen one. Its rollout records only its own turns and
                # names the source in `forked_from_id`.
                params.update(
                    threadId=fork_from.session_id,
                    lastTurnId=fork_from.ref,
                    excludeTurns=True,
                )
            result = await self._request(
                "thread/fork" if fork_from is not None else "thread/start",
                params,
            )
            thread = result.get("thread")
            if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
                return InjectResult(False, "Codex did not return a new thread id")
            thread_id = thread["id"]
            # The copied history holds the source's guide, token and role, and Codex reads
            # the new instructions only at a compaction (#5709). Added here, not at the
            # first turn, because the token is not stored under this thread yet.
            if fork_from is not None and not await self._add_guide(thread_id, guide):
                return InjectResult(
                    False,
                    "Codex could not make the side chat: it did not take the chat's own guide",
                )
            if web_only:
                self._web_only_started.add(thread_id)
                self._web_only_first_turn.add(thread_id)
            self._owned.add(thread_id)
            self._loaded.add(thread_id)
            self._new_threads.add(thread_id)
            self._threads[thread_id] = thread
            self._record_approval_policy(thread_id, result)
            self._on_change(thread_id)
            return InjectResult(True, session_id=thread_id)

    async def start_thread(
        self,
        cwd: Path,
        message: str,
        *,
        images: list[Path] | None = None,
        sandbox: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        approval_policy: str | None = None,
        delegated: bool = False,
        role: SessionRole | None = None,
        session_token: str | None = None,
        fork_from: ForkFrom | None = None,
        before_first_turn: Callable[[str], Awaitable[InjectResult]] | None = None,
        web_only: bool = False,
    ) -> InjectResult:
        """Create a thread and send its first message.

        ``before_first_turn`` runs between the two, so whatever it sets governs the
        first turn too; a refusal there sends nothing and is returned as the answer.
        """
        try:
            created = await self.create_thread(
                cwd,
                sandbox=sandbox,
                model=model,
                approval_policy=approval_policy,
                delegated=delegated,
                role=role,
                session_token=session_token,
                fork_from=fork_from,
                web_only=web_only,
            )
        except AppServerError as exc:
            if fork_from is None:
                raise
            # Nothing was written: the fork itself was refused, so say why.
            rpc_error = getattr(exc, "rpc_error", None)
            detail = (
                rpc_error.get("message")
                if isinstance(rpc_error, dict) and isinstance(rpc_error.get("message"), str)
                else str(exc)
            )
            return InjectResult(False, f"Codex could not make the side chat: {detail}")
        if not created.accepted or not created.session_id:
            return created
        thread_id = created.session_id
        if before_first_turn is not None:
            prepared = await before_first_turn(thread_id)
            if not prepared.accepted:
                return prepared
        initial = await self.start_turn(
            thread_id, message, images=images, effort=effort, wait=False
        )
        if not initial.accepted:
            return initial
        return InjectResult(True, session_id=thread_id)

    def _relocation(self, thread_id: str) -> tuple[str, str] | None:
        """``(gone directory, repository)`` when this thread's directory is gone (#2524).

        The thread resumes in the repository that held its deleted worktree, as the
        same conversation; ``None`` keeps it where it is.
        """
        cwd = self._threads.get(thread_id, {}).get("cwd")
        if not isinstance(cwd, str) or not cwd or cwd_exists(Path(cwd)):
            return None
        target = continued_chat_cwd(Path(cwd))
        return (cwd, str(target)) if target is not None else None

    async def _ensure_loaded(self, thread_id: str, *, cwd: str | None = None) -> None:
        if thread_id in self._loaded:
            return
        if self._refuse_web_only_reload(thread_id):
            raise AppServerError(WEB_ONLY_RELOAD_REFUSAL)
        params = self._resume_params(thread_id)
        if cwd is not None:
            params["cwd"] = cwd
        resumed = await self._request("thread/resume", params)
        self._record_approval_policy(thread_id, resumed)
        self._loaded.add(thread_id)
        if thread_id not in self._active_turn:
            self._idle_since[thread_id] = time.monotonic()

    def _unloadable(self, thread_id: str) -> bool:
        return (
            thread_id in self._owned
            and thread_id in self._loaded
            and self.thread_status(thread_id) != "active"
            and self.blocking_interaction(thread_id) is None
        )

    async def unload_idle(
        self, *, idle_for: float = THREAD_IDLE_UNLOAD_S, now: float | None = None
    ) -> list[str]:
        """Unsubscribe owned threads idle for ``idle_for`` seconds (#2643).

        Codex unloads a thread nobody subscribes to, releasing its files and MCP
        servers. A thread waiting on a person, mid-turn, or mid-operation is
        skipped; the next turn's ``_ensure_loaded`` resumes an unloaded one.
        """
        process = self._process
        if process is None or process.returncode is not None:
            return []
        now = time.monotonic() if now is None else now
        unloaded = []
        for thread_id, since in list(self._idle_since.items()):
            if now - since < idle_for or not self._unloadable(thread_id):
                continue
            lock = self._thread_operation_lock(thread_id)
            if lock.locked():
                continue
            async with lock:
                since = self._idle_since.get(thread_id)
                if since is None or now - since < idle_for or not self._unloadable(thread_id):
                    continue
                try:
                    await self._request("thread/unsubscribe", {"threadId": thread_id})
                except AppServerError as exc:
                    log.warning("could not unload idle Codex thread %s: %s", thread_id, exc)
                    continue
                self._loaded.discard(thread_id)
                self._idle_since.pop(thread_id, None)
                unloaded.append(thread_id)
        if unloaded:
            log.info(
                "unloaded %d idle Codex thread(s) for %s: %s",
                len(unloaded),
                self.account.key,
                ", ".join(unloaded),
            )
        return unloaded

    async def set_permission_prompts(
        self,
        thread_id: str,
        enabled: bool,
        *,
        previous_policy: str | dict[str, Any] | None = None,
    ) -> InjectResult:
        """Route later approval requests to the boss or back to auto-review."""
        if self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_SWITCH_REFUSAL)
        await self.start()
        async with self._thread_operation_lock(thread_id):
            if thread_id not in self._owned:
                return InjectResult(False, "agentdeck does not own this Codex thread")
            await self._ensure_loaded(thread_id)
            params: dict[str, Any] = {
                "threadId": thread_id,
                "approvalsReviewer": "user" if enabled else "auto_review",
            }
            if enabled:
                params["approvalPolicy"] = "on-request"
            elif previous_policy is not None:
                params["approvalPolicy"] = previous_policy
            await self._request(
                "thread/settings/update",
                params,
            )
            if enabled:
                self._approval_policies[thread_id] = "on-request"
            elif previous_policy is not None:
                # Nothing to put back means no policy was sent, so leave the
                # recorded one alone rather than claim a value we never asserted.
                self._approval_policies[thread_id] = previous_policy
        self._on_change(thread_id)
        return InjectResult(True)

    async def set_bypass_permissions(
        self,
        thread_id: str,
        enabled: bool,
        *,
        previous_settings: dict[str, Any] | None = None,
    ) -> InjectResult:
        """Take this thread's sandbox and approvals off, or put them back (#4092).

        ``previous_settings`` is ``current_permission_settings`` from before the
        switch went on. A turn already running keeps the settings it started with.
        """
        settings: dict[str, Any] = (
            {"approvalPolicy": "never", "sandboxPolicy": {"type": "dangerFullAccess"}}
            if enabled
            else dict(previous_settings or {})
        )
        if not settings:
            return InjectResult(False, "the settings to put back are not known")
        if self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_SWITCH_REFUSAL)
        await self.start()
        async with self._thread_operation_lock(thread_id):
            if thread_id not in self._owned:
                return InjectResult(False, "agentdeck does not own this Codex thread")
            await self._ensure_loaded(thread_id)
            await self._request(
                "thread/settings/update", {"threadId": thread_id, **settings}
            )
            self._approval_policies[thread_id] = settings["approvalPolicy"]
            self._sandbox_policies[thread_id] = settings["sandboxPolicy"]
        self._on_change(thread_id)
        return InjectResult(True)

    async def set_model(
        self,
        thread_id: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        expected_model: str | None = None,
    ) -> InjectResult:
        """Switch the model and effort this thread's next turns run on (#5721).

        Codex saves both with the thread, so they hold through a restart and a
        compaction, and a turn already running keeps what it started with. With
        ``expected_model`` the switch happens only while that is the saved model.
        """
        wanted = {"model": model, "effort": effort}
        settings = {name: value for name, value in wanted.items() if value}
        if not settings:
            return InjectResult(False, "no model or effort to switch to")
        if self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_SWITCH_REFUSAL)
        try:
            await self.start()
        except (AppServerError, OSError) as exc:
            return InjectResult(False, f"Codex did not start, nothing was switched: {exc}")
        if thread_id not in self._owned:
            return InjectResult(False, "agentdeck does not own this Codex thread")
        if self.active_turn(thread_id) is not None and thread_id in self._loaded:
            # A waiting message holds the lock for the whole running turn. A thread with
            # a running turn is never unloaded, so this needs no lock.
            return await self._send_model(thread_id, settings, expected_model)
        async with self._thread_operation_lock(thread_id):
            try:
                await self._ensure_loaded(thread_id)
            except (AppServerError, OSError) as exc:
                return InjectResult(False, f"the chat did not open, nothing was switched: {exc}")
            return await self._send_model(thread_id, settings, expected_model)

    async def _send_model(
        self, thread_id: str, settings: dict[str, str], expected_model: str | None
    ) -> InjectResult:
        if expected_model is not None:
            saved = self._saved_models.get(thread_id)
            if saved is None:
                return InjectResult(False, MODEL_UNKNOWN)
            if saved != expected_model:
                return InjectResult(False, MODEL_CHANGED)
        if "effort" in settings:
            self._effort_switches[thread_id] += 1
        try:
            await self._request(
                "thread/settings/update", {"threadId": thread_id, **settings}
            )
        except AppServerError as exc:
            error = exc.rpc_error
            if error is None:
                log.warning("model switch of %s not confirmed: %s", thread_id, exc)
                return InjectResult(False, MODEL_UNCONFIRMED, write_uncertain=True)
            if "effort" in settings:
                self._effort_switches[thread_id] -= 1
            detail = error.get("message") if isinstance(error, dict) else None
            return InjectResult(False, f"Codex refused the switch: {detail or exc}")
        if "model" in settings:
            self._saved_models[thread_id] = settings["model"]
        self._on_change(thread_id)
        return InjectResult(True)

    async def set_command_artifacts(
        self,
        thread_id: str,
        *,
        worker_key: str,
        session_token: str,
        artifact_root: Path,
        artifact_policy: dict[str, Any],
    ) -> InjectResult:
        """Trust only AgentDeck's process-level generated hooks before the next turn."""
        if thread_id not in self._owned:
            return InjectResult(False, "agentdeck does not own this Codex thread")
        if str(artifact_policy.get("mode") or "off") == "off":
            return InjectResult(True, session_id=thread_id)
        if self._artifact_root is None:
            return InjectResult(False, "command artifact storage is unavailable")
        if artifact_root.resolve() != self._artifact_root.resolve():
            return InjectResult(False, "command artifact storage identity changed")
        prepared = await self._ensure_command_artifact_hooks()
        if not prepared.accepted:
            return prepared
        return InjectResult(True, session_id=thread_id)

    @staticmethod
    def _expected_generated_hooks() -> frozenset[tuple[str, str]]:
        """The (event, command) pairs AgentDeck asked Codex to generate.

        Derived from ``hook_groups()`` so the handshake can never drift from what
        was actually installed. Event names come back from Codex camel-cased.
        """
        return frozenset(
            (f"{event[0].lower()}{event[1:]}", str(handler["command"]))
            for event, groups in hook_groups().items()
            for group in groups
            for handler in group["hooks"]
        )

    @classmethod
    def _generated_artifact_hooks(cls, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Index the generated hooks Codex reports, keyed by event *and* command.

        Keyed by both because one event now carries two distinct handlers, and
        keying on the event alone would let one of them stand in for the other.
        """
        expected = cls._expected_generated_hooks()
        found: dict[str, dict[str, Any]] = {}
        for entry in payload.get("data", []):
            if not isinstance(entry, dict):
                continue
            for hook in entry.get("hooks", []):
                if not isinstance(hook, dict):
                    continue
                identity = (str(hook.get("eventName")), str(hook.get("command")))
                if (
                    identity in expected
                    and hook.get("source") == "sessionFlags"
                    and hook.get("handlerType") == "command"
                    and hook.get("matcher") == "Bash"
                    and hook.get("enabled") is True
                ):
                    found[f"{identity[0]}:{identity[1]}"] = hook
        return found

    async def _ensure_command_artifact_hooks(self) -> InjectResult:
        if self._artifact_root is None:
            return InjectResult(False, "command artifact storage is unavailable")
        async with self._backend_lifecycle_lock:
            if self._artifact_hooks_trusted:
                return InjectResult(True)
            if any(self.thread_status(thread_id) == "active" for thread_id in self._owned):
                return InjectResult(
                    False,
                    "generated Codex capture hooks require all account threads to be idle",
                )
            if not self._artifact_hooks_requested:
                self._artifact_hooks_requested = True
                if self._process is not None and self._process.returncode is None:
                    if self._persistent_backend:
                        self._backend_env_stale = True
                        if not await self._refresh_persistent_backend_if_idle():
                            self._artifact_hooks_requested = False
                            return InjectResult(
                                False,
                                "generated Codex capture hooks require all account "
                                "threads to be idle",
                            )
                    else:
                        await self.stop()
                        await self.start()
            await self.start()
            hooks = self._generated_artifact_hooks(
                await self._request("hooks/list", {"cwds": []})
            )
            if set(hooks) != {
                f"{event}:{command}" for event, command in self._expected_generated_hooks()
            }:
                return InjectResult(False, "generated Codex capture hooks are unavailable")
            states = {
                str(hook["key"]): str(hook["currentHash"])
                for hook in hooks.values()
                if hook.get("key") and hook.get("currentHash")
            }
            if len(states) != len(hooks):
                return InjectResult(False, "generated Codex capture hooks are invalid")
            self._artifact_hook_states = states
            if self._persistent_backend:
                self._backend_env_stale = True
                if not await self._refresh_persistent_backend_if_idle():
                    return InjectResult(
                        False,
                        "generated Codex capture hooks require all account threads to be idle",
                    )
            else:
                await self.stop()
                await self.start()
            trusted = self._generated_artifact_hooks(
                await self._request("hooks/list", {"cwds": []})
            )
            if set(trusted) != set(hooks) or any(
                hook.get("trustStatus") != "trusted"
                or states.get(str(hook.get("key"))) != hook.get("currentHash")
                for hook in trusted.values()
            ):
                return InjectResult(False, "generated Codex capture hooks are not trusted")
            self._artifact_hooks_trusted = True
            return InjectResult(True)

    def _thread_operation_lock(self, thread_id: str) -> asyncio.Lock:
        return self._thread_operation_locks.setdefault(thread_id, asyncio.Lock())

    async def _start_turn_unlocked(
        self,
        thread_id: str,
        message: str,
        *,
        images: list[Path] | None = None,
        effort: str | None = None,
        effort_switches: int | None = None,
        wait: bool = True,
        on_started: Callable[[str], None] | None = None,
        still_current: Callable[[], bool] | None = None,
        client_id: str | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> InjectResult:
        async with self._backend_lifecycle_lock:
            # An old service that is busy still takes new work (#6670).
            await self._refresh_persistent_backend_if_idle()
            if thread_id not in self._owned:
                return InjectResult(False, "agentdeck does not own this Codex thread")
            if self._is_web_only(thread_id):
                # Only the one turn its own start sends (#4381).
                if thread_id not in self._web_only_first_turn:
                    return InjectResult(False, WEB_ONLY_TURN_REFUSAL)
                self._web_only_first_turn.discard(thread_id)
            relocated = (
                self._relocation(thread_id) if self.active_turn(thread_id) is None else None
            )
            await self._ensure_loaded(
                thread_id, cwd=relocated[1] if relocated is not None else None
            )
            if self.active_turn(thread_id) is not None:
                return InjectResult(False, BUSY)
            if relocated is not None:
                # Told once, in the guide block the transcript reader strips, so the
                # turn still reads as the person's own message (#2524).
                message = wrap_session_guide(relocation_notice(*relocated), message)
            # A message of their own, whose outcome says nothing about the one below.
            await self._tell_rules(thread_id)
            params = {"threadId": thread_id, "input": _turn_input(message, images)}
            if relocated is not None:
                params["cwd"] = relocated[1]
            if effort is not None and (
                effort_switches is None
                or effort_switches >= self._effort_switches[thread_id]
            ):
                params["effort"] = effort
            if still_current is not None and not still_current():
                return InjectResult(False, "shutdown turn superseded")
            self._opened_with[thread_id] = client_id
            if client_id is not None:
                params["clientUserMessageId"] = client_id
            if before_write is not None:
                before_write()
            # The reader can finish this turn before the response resumes us.
            # Another waiter may already have taken that result.
            early = self._starting[thread_id] = {}
            try:
                result = await self._request("turn/start", params)
            finally:
                del self._starting[thread_id]
            if relocated is not None:
                log.info(
                    "codex thread %s: %s is gone; resumed in %s",
                    thread_id,
                    *relocated,
                )
                self._threads.setdefault(thread_id, {})["cwd"] = relocated[1]
            turn = result.get("turn")
            if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
                # The request already crossed the app-server boundary. A malformed response
                # does not prove the message was rejected; treating it as cleanly retryable
                # could run the same instruction twice.
                raise AppServerError("Codex turn start response was ambiguous")
            turn_id = turn["id"]
            if turn_id not in early:
                self._note_turn(thread_id, turn_id)
            if on_started is not None:
                on_started(turn_id)
            # EOF may have followed the reply before this coroutine resumed.
            self._save_drained()
            self._on_change(thread_id)
        if not wait:
            return InjectResult(True)
        if turn_id in early:
            completed = self._completed_turns.pop(turn_id, early[turn_id])
        else:
            completed = await self._wait_for_turn(turn_id)
        status = completed.get("status") if isinstance(completed, dict) else None
        if status in ("completed", "interrupted"):
            reason = None if status == "completed" else "turn interrupted"
            return InjectResult(status == "completed", reason)
        return InjectResult(False, _turn_failure(completed, status))

    async def start_turn(
        self,
        thread_id: str,
        message: str,
        *,
        images: list[Path] | None = None,
        effort: str | None = None,
        wait: bool = True,
        on_started: Callable[[str], None] | None = None,
    ) -> InjectResult:
        await self.start()
        async with self._thread_operation_lock(thread_id):
            return await self._start_turn_unlocked(
                thread_id,
                message,
                images=images,
                effort=effort,
                wait=wait,
                on_started=on_started,
            )

    async def _wait_for_turn(self, turn_id: str) -> dict[str, Any]:
        completed = self._completed_turns.pop(turn_id, None)
        if completed is None:
            future = self._turn_waiters.get(turn_id)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                self._turn_waiters[turn_id] = future
            completed = await future
        return completed

    async def queue_turn(
        self,
        thread_id: str,
        message: str,
        *,
        images: list[Path] | None = None,
        effort: str | None = None,
        maintain_context: bool = False,
        after_maintenance: Callable[[str, str | None], None] | None = None,
        before_start: Callable[[], None] | None = None,
        on_started: Callable[[str], None] | None = None,
        require_idle: bool = False,
        still_current: Callable[[], bool] | None = None,
    ) -> InjectResult:
        """Send a message: into the running turn, or as a turn of its own.

        The agent reads a steered message at its next step instead of after its whole
        answer, and a burst together (#6026). A message that sets the effort, compacts
        first or meets a turn being stopped waits for this one to end.
        """
        await self.start()
        if self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_TURN_REFUSAL)
        effort_switches = self._effort_switches[thread_id]
        async with self._thread_operation_lock(thread_id):
            active = self.active_turn(thread_id)
            if active is not None:
                if require_idle:
                    return InjectResult(False, "active_turn")
                refused = False
                stopping = self._stop_requested.get(thread_id) == active
                if effort is None and not maintain_context and not stopping:
                    if before_start is not None:
                        before_start()
                        before_start = None
                    if await self._steer_queued(thread_id, active, message, images):
                        if on_started is not None:
                            on_started(active)
                        return InjectResult(True)
                    refused = True
                # A refused steer may mean the turn has just ended, and its result can
                # already be taken: waiting for that one would never return.
                if self.active_turn(thread_id) == active:
                    try:
                        await self._wait_for_turn(active)
                    except AppServerError as exc:
                        if not refused:
                            raise
                        return InjectResult(False, str(exc))  # nothing was written
            if maintain_context:
                maintained = await self._compact_unlocked(thread_id)
                if after_maintenance is not None:
                    after_maintenance(
                        "succeeded" if maintained.accepted else "failed",
                        maintained.reason,
                    )
            if before_start is not None:
                before_start()
            # The message is sent once turn/start is accepted. Do not make the web
            # queue say "Sending" throughout the assistant's entire response.
            return await self._start_turn_unlocked(
                thread_id,
                message,
                images=images,
                effort=effort,
                effort_switches=effort_switches,
                wait=False,
                still_current=still_current,
                on_started=on_started,
            )

    async def hand_over(
        self, thread_id: str, message: str, *, client_id: str, before_write: Callable[[], None],
        images: list[Path] | None = None, effort: str | None = None,
    ) -> InjectResult:  # fmt: skip
        """Give a message to the running turn, or start one with it, and never wait for a turn
        to end (#6693). Codex writes ``client_id`` with the message into the thread's log.

        A failure before ``before_write`` was called wrote nothing, nor did one that Codex
        itself answered (``AppServerError.rpc_error``). ``BUSY``: the turn takes no message.
        """
        await self.start()
        if self._is_web_only(thread_id) and thread_id not in self._web_only_first_turn:
            return InjectResult(False, WEB_ONLY_TURN_REFUSAL)
        async with self._thread_operation_lock(thread_id):
            active = self.active_turn(thread_id)
            if active is None:
                return await self._start_turn_unlocked(
                    thread_id, message, images=images, effort=effort, wait=False,
                    client_id=client_id, before_write=before_write,
                )  # fmt: skip
            if self._stop_requested.get(thread_id) == active:
                return InjectResult(False, BUSY)
            before_write()
            if await self._steer_queued(thread_id, active, message, images, client_id=client_id):
                return InjectResult(True)
            return InjectResult(False, BUSY)

    async def _steer_queued(
        self,
        thread_id: str,
        turn_id: str,
        message: str,
        images: list[Path] | None,
        *,
        client_id: str = STEERED_CLIENT_ID,
    ) -> bool:
        """Whether the running turn took the message. False: Codex wrote nothing.

        It answers with an error for a compaction's turn, or one that just ended. No
        answer at all raises, as the message may be in the thread.
        """
        try:
            result = await self._steer_unlocked(thread_id, turn_id, message, images, client_id)
        except AppServerError as exc:
            if exc.rpc_error is None:
                raise
            log.info("codex thread %s: message waits for its own turn: %s", thread_id, exc)
            return False
        return result.accepted

    async def _compact_unlocked(self, thread_id: str) -> InjectResult:
        if thread_id not in self._owned:
            return InjectResult(False, "agentdeck does not own this Codex thread")
        if self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_TURN_REFUSAL)
        active = self.active_turn(thread_id)
        if active is not None:
            await self._wait_for_turn(active)
        async with self._backend_lifecycle_lock:
            await self._ensure_loaded(thread_id)
            started = asyncio.get_running_loop().create_future()
            self._turn_started_waiters[thread_id] = started
            try:
                await self._request("thread/compact/start", {"threadId": thread_id})
                try:
                    turn_id = await asyncio.wait_for(started, timeout=REQUEST_TIMEOUT_S)
                except TimeoutError as exc:
                    raise AppServerError("Codex compaction did not start") from exc
            finally:
                if self._turn_started_waiters.get(thread_id) is started:
                    self._turn_started_waiters.pop(thread_id, None)

        completed = await self._wait_for_turn(turn_id)
        status = completed.get("status") if isinstance(completed, dict) else None
        if status == "completed":
            return InjectResult(True)
        if status == "interrupted":
            return InjectResult(False, "compaction interrupted")
        return InjectResult(False, f"Codex compaction ended with status {status or 'unknown'}")

    async def compact(self, thread_id: str) -> InjectResult:
        """Wait for existing work, compact the thread, and wait for completion."""
        await self.start()
        async with self._thread_operation_lock(thread_id):
            return await self._compact_unlocked(thread_id)

    async def wait_for_thread(self, thread_id: str) -> InjectResult:
        if thread_id in self._cut_off_web_only or (
            thread_id not in self._loaded and self._is_web_only(thread_id)
        ):
            # Before the unknown-turn answer below, which would read as finished (#4381).
            return InjectResult(False, WEB_ONLY_CUT_OFF)
        turn_id = self.active_turn(thread_id)
        if turn_id is None:
            return InjectResult(True)
        completed = await self._wait_for_turn(turn_id)
        status = completed.get("status") if isinstance(completed, dict) else None
        if status == "completed":
            return InjectResult(True)
        if status == "interrupted":
            return InjectResult(False, "turn interrupted")
        return InjectResult(False, _turn_failure(completed, status))

    async def steer(
        self,
        thread_id: str,
        message: str,
        *,
        images: list[Path] | None = None,
    ) -> InjectResult:
        await self.start()
        if self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_TURN_REFUSAL)
        target_turn_id = self.active_turn(thread_id)
        async with self._thread_operation_lock(thread_id):
            return await self._steer_unlocked(thread_id, target_turn_id, message, images)

    async def _steer_unlocked(
        self,
        thread_id: str,
        target_turn_id: str | None,
        message: str,
        images: list[Path] | None = None,
        client_id: str = STEERED_CLIENT_ID,
    ) -> InjectResult:
        turn_id = self.active_turn(thread_id)
        if thread_id not in self._owned or target_turn_id is None or turn_id != target_turn_id:
            return InjectResult(False, "there is no agentdeck-owned active turn")
        await self._request(
            "turn/steer",
            {
                "threadId": thread_id,
                "expectedTurnId": turn_id,
                "input": _turn_input(message, images),
                "clientUserMessageId": client_id,
            },
        )
        return InjectResult(True)

    async def _interrupt_turn(self, thread_id: str, turn_id: str) -> None:
        # Even a timed-out explicit stop outranks a concurrent shutdown.
        self._stop_requested[thread_id] = turn_id
        await self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    async def interrupt(self, thread_id: str, *, by_person: bool = False) -> InjectResult:
        """Stop the running turn. After a person's stop, a message it had not read is
        answered in a new one (#6026)."""
        await self.start()
        turn_id = self.active_turn(thread_id)
        if thread_id not in self._owned or turn_id is None:
            return InjectResult(False, "there is no agentdeck-owned active turn")
        if by_person:
            self._person_stops[thread_id] = turn_id
        await self._interrupt_turn(thread_id, turn_id)
        return InjectResult(True)

    async def answer(
        self,
        thread_id: str,
        interaction_id: str,
        *,
        answers: Mapping[str, list[str]],
        decision: str | None = None,
    ) -> InjectResult:
        request = self._interactions.get(interaction_id)
        if decision and decision.startswith("standin:"):
            from ...standin import digest

            current = self.interaction(thread_id)
            if (
                not current
                or current.kind != "question"
                or current.id != interaction_id
                or decision != "standin:" + digest(current)
                or not set(answers) <= {q.id for q in current.questions}
                or (not current.dismissible and len(answers) != len(current.questions))
            ):
                return InjectResult(False, "question set changed")
            decision = None
        if request is None and interaction_id.startswith(OPEN_QUESTIONS_PREFIX):
            if decision == "answer-all":
                box = self.interaction(thread_id)
                if (
                    not box
                    or box.id != interaction_id
                    or {q.id for q in box.questions} != set(answers)
                ):
                    return InjectResult(False, "question set changed")
                decision = None
            return await self._answer_open_questions(thread_id, answers, decision)
        if request is None or request.interaction.thread_id != thread_id:
            return InjectResult(False, "this interaction is no longer pending")
        method = request.method
        if method == "item/tool/requestUserInput":
            result: dict[str, Any] = {
                "answers": {key: {"answers": values} for key, values in answers.items()}
            }
        elif method in (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
        ):
            allowed = request.interaction.decisions
            if decision not in allowed:
                return InjectResult(False, "invalid approval decision")
            result = {"decision": decision}
        elif method == "item/permissions/requestApproval":
            allowed = request.interaction.decisions
            if decision not in allowed:
                return InjectResult(False, "invalid permission decision")
            result = {
                "permissions": request.params.get("permissions", {})
                if decision in ("accept", "acceptForSession")
                else {},
                "scope": "session" if decision == "acceptForSession" else "turn",
            }
        elif method == "mcpServer/elicitation/request":
            if decision not in request.interaction.decisions:
                return InjectResult(False, "invalid elicitation decision")
            content = {
                key: values[0] if len(values) == 1 else values for key, values in answers.items()
            }
            result = {
                "action": decision,
                "content": content if decision == "accept" else None,
            }
        else:
            return InjectResult(False, "unsupported interaction")
        await self._write({"id": request.rpc_id, "result": result})
        del self._interactions[interaction_id]
        self._on_change(thread_id)
        if decision == "cancel" and method == "item/permissions/requestApproval":
            await self.interrupt(thread_id)
        return InjectResult(True)

    async def _answer_open_questions(
        self, thread_id: str, answers: Mapping[str, list[str]], decision: str | None
    ) -> InjectResult:
        """Answer or dismiss open async questions; the answer goes as one message (#5400).

        The questions close and the answer is kept for sending in one save, before
        anything is sent, so a second answer finds them gone and a restart cannot lose
        it. The answer then goes the way a typed message does: into the running
        turn, or as a turn of its own (``_send_pending_answer``). The request
        does not wait for that.
        """
        if thread_id not in self._owned:
            return InjectResult(False, "agentdeck does not own this Codex thread")
        if decision == "accept":
            # The box's Submit button sends ``decision=accept``: an answer, as no decision is.
            decision = None
        if decision is None and self._is_web_only(thread_id):
            return InjectResult(False, WEB_ONLY_TURN_REFUSAL)
        if decision is not None and decision.startswith("dismiss:"):
            ids = {decision.removeprefix("dismiss:")}
        elif decision is None:
            ids = {key for key, values in answers.items() if values}
        else:
            return InjectResult(False, "invalid answer to an open question")
        taken = self._open_questions.close(thread_id, ids)
        if not taken:
            return InjectResult(False, "this question is no longer open")
        pending = None
        if decision is None:
            message = answer_message(taken, dict(answers))
            pending = self._open_questions.hold_answer(
                thread_id, {entry["id"] for entry in taken}, message, time.time()
            )
        try:
            self._open_questions.save()
        except OSError as exc:
            self._open_questions.reopen(thread_id, taken)
            if pending is not None:
                self._open_questions.settle_answer(thread_id, pending["id"])
            return InjectResult(False, f"the answer could not be recorded: {exc}")
        self._on_change(thread_id)
        if pending is not None:
            self._send_pending_answer(thread_id, pending)
        return InjectResult(True)

    def resume_answers(self) -> None:
        """Send again every answer a stopped runtime left pending (#5400)."""
        for thread_id, entry in self._open_questions.pending():
            self._send_pending_answer(thread_id, entry)

    async def cancel_answers(self) -> None:
        """Stop the answer sends; each stays pending on disk for ``resume_answers``.
        Turns for unread messages stop too."""
        tasks = [*self._answer_tasks.values(), *self._unread_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._answer_tasks.clear()

    def _send_pending_answer(self, thread_id: str, entry: dict[str, Any]) -> None:
        task = self._answer_tasks.get(entry["id"])
        if task is not None and not task.done():
            return
        self._answer_tasks[entry["id"]] = asyncio.create_task(
            self._drain_answer(thread_id, entry), name=f"codex-answer-{thread_id}"
        )

    async def _drain_answer(self, thread_id: str, entry: dict[str, Any]) -> None:
        """Hand one answer to Codex, trying again while it is plainly refused.

        Delivered or perhaps delivered, it is settled; a refusal wrote nothing, so the
        same answer is tried again after a pause. It is never sent once older than
        ``ANSWER_GIVE_UP_S``: the fence keeps a delivered receipt for longer than that,
        so a pending entry left on disk by a failed settling save cannot send twice.
        """
        delay = ANSWER_RETRY_FIRST_S
        try:
            while True:
                if time.time() - float(entry["since"]) > ANSWER_GIVE_UP_S:
                    log.warning(
                        "codex thread %s: an answer from the question box was not "
                        "taken in time and is dropped",
                        thread_id,
                    )
                    break
                try:
                    result = await self._deliver_answer(
                        thread_id,
                        entry["message"],
                        entry["id"],
                        lambda arm: self._queued_answer_send(thread_id, entry["message"], arm),
                    )
                except Exception as exc:  # noqa: BLE001 - the fence keeps what was sent
                    result = InjectResult(False, str(exc))
                if result.accepted:
                    break
                log.info("codex thread %s: answer not taken yet: %s", thread_id, result.reason)
                await asyncio.sleep(delay)
                delay = min(delay * 2, ANSWER_RETRY_MAX_S)
            delay = ANSWER_RETRY_FIRST_S
            while self._open_questions.settle_answer(thread_id, entry["id"]):
                try:
                    self._open_questions.save()
                    break
                except OSError as exc:
                    # Kept until saved, so the file never says pending once it is not.
                    self._open_questions.restore_answer(thread_id, entry)
                    log.warning("could not save a settled Codex answer: %s", exc)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, ANSWER_RETRY_MAX_S)
        finally:
            if self._answer_tasks.get(entry["id"]) is asyncio.current_task():
                del self._answer_tasks[entry["id"]]

    async def _queued_answer_send(
        self, thread_id: str, message: str, arm: Callable[[], None]
    ) -> InjectResult:
        """The ordinary queued send, with ``arm`` called just before it may write.

        Anything that fails before that, or a JSON-RPC error reply, wrote nothing and
        comes back as a refusal; any other failure after it is raised as unknown.
        """
        armed = False

        def before_start() -> None:
            nonlocal armed
            arm()  # a failed arm raises before any write: still unsent
            armed = True

        try:
            return await self.queue_turn(thread_id, message, before_start=before_start)
        except AppServerError as exc:
            if armed and exc.rpc_error is None:
                raise
            return InjectResult(False, str(exc))
        except Exception as exc:
            if armed:
                raise
            return InjectResult(False, str(exc))
