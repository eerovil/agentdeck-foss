"""FastAPI application factory + lifespan wiring."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import subprocess
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from jinja2 import BytecodeCache, FunctionLoader

from . import (
    deck_bug,
    github_silence,
    github_suspension,
    keep_warm,
    live_chats,
    mac_runner,
    runtime_feed,
    saving,
    services_link,
    shutdown,
    wayfinder_map,
    work_status_log,
)
from .action_context import client_action_context
from .agent_guide import first_message as work_first_message
from .agent_guide.composer import Composer
from .agent_guide.pages import fingerprints as page_fingerprints
from .agent_guide.publish import publish
from .assistant import AssistantService
from .auth_watch import AuthWatch
from .auto_dream import AutoDream, settled
from .background import LastWorks
from .board_watch import BoardWatch
from .chat_door import ChatDoor
from .chat_facts import Follower
from .chat_jump import ChatJumps
from .chat_notes import TOPIC as CHAT_NOTES_TOPIC
from .chat_notes import ChatNotesService
from .chat_owners import configured_own_logins
from .chat_owners import owner_of_issue as work_owner_of_issue
from .chat_owners import owner_of_pull as work_owner_of_pull
from .chat_start import session_start_choice, work_accounts
from .chats import Refused
from .collector import Collector
from .config import AppConfig, owned_session_base_url
from .db import open_db
from .deployment import current_deployment_status, skills_sha
from .epic_preview import EpicPreviewService
from .epic_preview import layout as epic_preview_layout
from .github_webhook_log import WebhookLog
from .helper_use import HelperUseMeter
from .helpers import service_for as helper_service
from .inject import InjectionService
from .issue_context import IssueResolver
from .issue_latest_comment import LatestCommentService
from .issue_marks import IssueMarksService
from .issue_refresh import IssueRefreshService
from .live_window import LiveWindow
from .memory_retry import MemoryRetryService
from .memory_retry import death_at as memory_death_at
from .memory_retry import wake_wanted as memory_wake_wanted
from .meta_chat import deck_chat_session_key
from .old_version import OldVersion
from .page_copy import CopiedAssistant, CopiedCollector, CopiedWorks, PageCopy
from .pair_link import NotLive
from .pending_events import PendingEvents
from .providers import PROVIDERS, chat_target_for, delivery_target_for
from .providers.codex.runtime_client import runtime_socket_path
from .providers.usage import read_shared_cache, shared_cache_dir, warm_usage_state
from .public_origin import record_public_origin
from .push import PushService
from .quota_retry import QuotaRetryService
from .restart_nudge import session_key_parts
from .rule_shelf import Shelf
from .rule_teller import RuleTeller
from .run_execution import MAX_CONTINUATIONS
from .scheduled_messages import ScheduledMessage, ScheduledMessageService
from .staging_deploys import StagingDeployService
from .state import AppState
from .usage_move import TOPIC as USAGE_MOVES_TOPIC
from .usage_move import Move, MovePlanner, UsageMoveService, start_moved_leg
from .view_commands import ViewCommands
from .voice_lines import deck_line
from .wake_on import WakeOnService, check_account_env, read_live
from .wayfinder_map import TOPIC as MAP_TOPIC
from .web import render as render_mod
from .web import standin, standin_helper
from .web.account_settings import saved_chat_defaults
from .web.action_ids import action_id
from .web.action_timing import ActionTiming, identify_action
from .web.chat.page import ChatPages
from .web.chat.page import router as chat_page_router
from .web.compression import RangeSafeGZipMiddleware
from .web.container_sweep import ContainerSweep
from .web.core_page import BothPrograms, CoreClient, CoreCodex, CoreMessages, open_door, watch_waits
from .web.routes_actions import router as actions_router
from .web.routes_api import router as api_router
from .web.routes_auth import router as auth_router
from .web.routes_browser import router as browser_router
from .web.routes_chat_notes import router as chat_notes_router
from .web.routes_controller import router as controller_router
from .web.routes_files import router as files_router
from .web.routes_guide import router as guide_router
from .web.routes_helpers import router as helpers_router
from .web.routes_live_prototype import router as live_prototype_router
from .web.routes_mac_runner import router as mac_runner_router
from .web.routes_messages import router as messages_router
from .web.routes_meta_chat import router as meta_chat_router
from .web.routes_new_message import router as new_message_router
from .web.routes_pages import check_new_chat_cwds
from .web.routes_pages import router as pages_router
from .web.routes_partials import router as partials_router
from .web.routes_push import router as push_router
from .web.routes_pwa import cache_stamp
from .web.routes_pwa import router as pwa_router
from .web.routes_speech import router as speech_router
from .web.routes_sse import router as sse_router
from .web.routes_trial_chats import router as trial_chats_router
from .web.routes_voice import router as voice_router
from .web.routes_webhook import router as webhook_router
from .web.routes_work_threads import router as work_threads_router
from .web.routes_works import new_work_form
from .web.routes_works import router as works_router
from .web.shared_fragments import SharedFragments
from .web.start_spares import StartSpares
from .web.static_files import VersionedStaticFiles, file_marks, stylesheet
from .web.uploads import sweep_abandoned_uploads, sweep_abandoned_uploads_periodically
from .web.work_view import (
    WORK_INPUTS_TOPIC,
    WORKS_TOPIC,
    WorkOverviewService,
    needs_you_menu,
    owner_in_chat,
    start_signoff_cutoff,
    stopped_ask_wanted,
    voice_mode_on,
)
from .webhook_status_cache import WebhookStatusCacheService
from .webhook_tailer import WebhookWatcher
from .work_claims import make_deck_claims
from .work_controller import first_message
from .work_message import notice_wake_wanted
from .work_message import on_delivered as work_message_delivered
from .worktree_diff import WorktreeDiffReader

log = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).parent / "web"
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"

VERSION = "0.3.1"


class _ProcessBytecodeCache(BytecodeCache):
    """Compiled templates kept for the process, so a second app compiles none again.

    The deck runs one app per process; a test run builds hundreds, and compiling every
    template afresh for each was most of a page test's time (#3052). A bucket is
    checked against its template's source, so an edited template still recompiles.
    """

    def __init__(self) -> None:
        self._code: dict[str, bytes] = {}

    def load_bytecode(self, bucket) -> None:
        code = self._code.get(bucket.key)
        if code is not None:
            bucket.bytecode_from_string(code)

    def dump_bytecode(self, bucket) -> None:
        self._code[bucket.key] = bucket.bytecode_to_string()


_TEMPLATE_BYTECODE = _ProcessBytecodeCache()


def hold_templates(app: FastAPI) -> None:
    """Read every template now and take the disk away from this worker's pages (#5760).

    A deploy puts the new files in the checkout while the old worker still serves, for
    minutes when the replacement starts slowly. New templates rendered by the old code
    answered 500. Jinja asks its loader again for a template that fell out of its cache or
    failed before, so the loader itself must know only what was read here. A file that
    cannot be read is logged and fails only on its own page.
    """
    env = app.state.templates.env
    held: dict[str, tuple[str, str | None, None]] = {}
    for name in env.list_templates(extensions=["html"]):
        try:
            source, filename, _changed = env.loader.get_source(env, name)
        except (OSError, UnicodeDecodeError):
            log.exception("template %s cannot be read", name)
        else:
            # No "has it changed" check: what was read here never does.
            held[name] = (source, filename, None)
    env.loader = FunctionLoader(held.get)


# How often the web looks for saves about chats that nobody rang for: by the runtime (#2144) when
# it cannot say so either, and by a web process of an older version. A look that finds nothing is
# one short query. A worker resolves its own key by token within seconds of starting.
UNRUNG_SAVES_LOOK_S = 5.0
# How long the release's start sweep waits for the first chat scans, which tell each Work's
# pull requests (#2982); past it the sweep runs anyway and a Work it cannot place waits.
START_SCAN_WAIT_SECONDS = 300.0


def _build_id() -> str:
    """Short git SHA of the running tree, shown in the footer so you can tell at
    a glance (on the phone) whether an install picked up the latest code. Falls
    back to 'dev' outside a checkout."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(Path(__file__).resolve().parent.parent.parent),
            capture_output=True,
            text=True,
            timeout=2,
        )
        return out.stdout.strip() or "dev"
    except Exception:
        return "dev"


def _revision() -> str | None:
    """Full SHA of the tree this process started from, served by ``/healthz`` so
    ``scripts/staging.sh`` can tell a fresh web worker from the one it replaces (#2628)."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(Path(__file__).resolve().parent.parent.parent),
            capture_output=True,
            text=True,
            timeout=2,
        )
        return out.stdout.strip() or None
    except Exception:
        return None


#: Which program of a pair an app is for (#6909). ``ALONE``: one program does both parts.
ALONE, PAGES, BACKGROUND = "alone", "pages", "background"


def create_app(
    config: AppConfig, part: str = ALONE, background_socket: Path | None = None
) -> FastAPI:
    db = open_db(
        config.history.db_path,
        config.history.usage_retention_days,
        config.context_management.retention_days,
    )
    state = AppState(db=db, budget_db=db)
    chat_door = ChatDoor(state, config)
    chat_facts = Follower(state, db.saves, chat_door.heard)
    # Keep only recent chats, and those still in use, live in memory (#2841).
    state.live_window = LiveWindow(config.polling.live_window_days)
    start_signoff_cutoff(db)  # before any Work is classified (#2510)
    # Show "stale" usage only when the data is genuinely old — at least a few
    # poll cycles behind — rather than after a single rate-limited poll (issue #6).
    state.usage_stale_after_s = max(3 * config.polling.usage_interval_s, 300.0)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    templates.env.bytecode_cache = _TEMPLATE_BYTECODE
    render_mod.register_filters(templates)
    templates.env.globals["app_version"] = VERSION
    templates.env.globals["build_id"] = _build_id()
    # 🎤 and 🎧 use the host's speech service when one is configured (#3409).
    templates.env.globals["host_speech"] = bool(config.speech.socket)
    templates.env.globals["speech_language"] = config.speech.language
    # The deploy timer may advance the persistent runtime after the web process
    # has already started, so this is no startup snapshot: the collector rereads the
    # markers in a thread on every change, and a render only reads that (#4849).
    templates.env.globals["deployment_status"] = current_deployment_status
    # Beside it in the same topbar slot: an identity GitHub has suspended (#2682).
    templates.env.globals["github_suspensions"] = github_suspension.suspensions
    templates.env.globals["github_suspension_sentence"] = github_suspension.sentence
    templates.env.globals["github_silences"] = github_silence.silences
    # And a services process the web cannot reach (#4454); set once its follower exists.
    templates.env.globals["services_unreachable"] = lambda: None
    # Same shape for the job-queue pill (#1301): the collector keeps the last
    # read of the runtime's queue on AppState and the template asks for it, so
    # one partial serves both the page load and the SSE push.
    templates.env.globals["job_queue"] = state.job_queue
    # Whether the top bar shows its Mac-approvals icon at all. A callable, not a
    # value: the address lives in the environment, so freezing it here would
    # hide the icon on a deck configured after this process started.
    templates.env.globals["mac_runner_configured"] = mac_runner.configured
    templates.env.globals["mac_runner_url"] = mac_runner.approval_url
    # The count the collector keeps (#2864), read at render so a push and a page load agree.
    templates.env.globals["mac_runner_waiting"] = lambda: state.mac_waiting
    # Content hash appended to static asset URLs so a changed file is fetched
    # fresh — a request for app.css?v=<new> misses any stale SW/HTTP cache keyed
    # to the old URL and falls through to the network.
    # The marks are read first: a file written after them is never kept (VersionedStaticFiles).
    asset_marks = file_marks(str(_STATIC_DIR))
    css = stylesheet(_STATIC_DIR)
    worker = (_STATIC_DIR / "sw.js").read_bytes()
    asset_version = cache_stamp({"app.css": css, "sw.js": worker})
    templates.env.globals["asset_ver"] = asset_version
    templates.env.globals["not_live_since"] = lambda: None
    collector = (CopiedCollector if part == PAGES else Collector)(config, state)
    collector.samples = part != BACKGROUND

    def chats_of(session_key: str) -> list[str]:
        # A session's pending notes are kept under its chat's id, or its own key while no
        # chat row names it, as the deck's scheduled messages address it (#4303).
        chat = state.chat_for_session(session_key)
        return [chat.chat_id, session_key] if chat is not None else [session_key]

    pending_events = PendingEvents(db, chats_of)
    first_message.use(work_first_message.write)
    if part != BACKGROUND:
        # Delivered notes are kept a week for the record; waiting ones stay until they go.
        pending_events.prune()
        # A separate guide this deploy changed is told to each older chat with its next message.
        db.record_guide_texts(page_fingerprints())
        # The start texts for whoever starts a chat, and what running chats lack of them (#6674).
        publish(config.history.rules_path)
    rule_teller = RuleTeller(
        Shelf(config.history.rules_path),
        db,
        token_of=db.chats.token_of,
        mac_on=mac_runner.switched_on,
    )
    if part != BACKGROUND:
        rule_teller.prune()
    core_door = open_door(config)
    make_injector: Callable[..., InjectionService] = InjectionService
    if core_door is not None:
        make_injector = partial(CoreMessages, core_door, state.chat_identity_key)
        PROVIDERS["claude_code"].make_client = partial(CoreClient, core_door)
        PROVIDERS["codex"].make_client = partial(CoreCodex, core_door)
    injector = make_injector(
        config.inject,
        on_change=lambda session_key: state.sessions_changed((session_key,)),
        on_sent=state.note_session_sent,
        on_send_failed=state.clear_session_sent,
        on_handover=lambda session_key, action_id: mac_runner.note_handover(
            db, session_key, action_id
        ),
        on_delegation_started=state.mark_delegated_session,
        delegation_ready=state.delegation_cutover_ready,
        on_session_token=state.bind_session_token,
        on_new_session_dispatch=state.hand_over_start,
        on_new_session_refused=lambda token: state.let_go_start(token, handed_over=True),
        session_busy=state.session_has_a_turn_running,
        on_dismissed=db.record_dismissed_delivery,
        was_dismissed=db.delivery_was_dismissed,
        delegation_store=db,
        session_key_for_token=state.session_key_for_token,
        pending_events=pending_events,
        rule_teller=rule_teller,
    )
    # Web Push keys, subscriptions and mode are operational configuration, not history.
    push = PushService(config.push, db)

    assistant = (CopiedAssistant if part == PAGES else AssistantService)(config, state)

    def current_chat_session(chat_id: str):
        chat = state.chat_by_id(chat_id)
        return (
            state.current_session_for_chat(chat)
            if chat is not None
            else state.sessions.get(chat_id)
        )

    def resolve_scheduled_target(chat_id: str):
        session = current_chat_session(chat_id)
        return delivery_target_for(session, collector.accounts) if session is not None else None

    def scheduled_chat_leg(chat_id: str) -> tuple[str | None, str | None]:
        # The last agent is read from disk first: another process may have moved the chat
        # a moment ago (#5625). The second may be one this process has not loaded yet.
        newest = db.newest_chat_leg(chat_id)
        chat = state.chat_by_id(chat_id)
        return newest, state.chat_current_session_key(chat.legs[-1] if chat else chat_id)

    def resolve_answer_target(session_key: str):
        # The leg that asked, never the chat's current one: an answer belongs to it alone.
        session = state.sessions.get(session_key)
        return chat_target_for(session, collector.accounts) if session is not None else None

    async def has_receipt(session_key: str, message_id: str) -> bool:
        # The runtime can have a receipt even before discovery loads this session.
        parts = session_key_parts(session_key)
        if parts is None:
            return False
        provider_id, label, session_id = parts
        key = f"{provider_id}:{label}"
        account = next((a for a in collector.accounts if a.key == key), None)
        read = getattr(PROVIDERS.get(provider_id), "delivery_client", None)
        client = read(account) if account is not None and read is not None else None
        return client is not None and await client.delivered(session_id, message_id)

    def is_deck_chat_id(chat_id: str) -> bool:
        deck_key = deck_chat_session_key(state, db)
        return deck_key is not None and state.chat_identity_key(deck_key) == chat_id

    def chat_rows_changed(chat_id: str) -> None:
        state.sessions_changed((chat_id,))
        if part == BACKGROUND:  # a planned retry: the page program sends it
            state.bus.publish("scheduled")

    made: dict[str, object] = {}
    scheduled_messages = ScheduledMessageService(
        db,
        injector,
        resolve_scheduled_target,
        resolve_answer_target=resolve_answer_target,
        has_receipt=has_receipt,
        current_session=current_chat_session,
        session_known=lambda key: key in state.sessions,
        doing=chat_door.of,
        on_change=chat_rows_changed,
        # Another Work's agent's message (#3908) leaves the owner's open question standing.
        on_delivered=work_message_delivered(state, assistant),
        # While voice mode is on in the chat, the deck's own messages ask for a spoken
        # answer like the person's own (#3875).
        voice_line=lambda message, target: deck_line(
            message.id,
            message.text,
            voice_on=voice_mode_on(state, (message.chat_id, target.session.key)),
            deck_chat=is_deck_chat_id(message.chat_id),
            language=config.speech.language,
            too_long=config.inject.too_long,
        ),
        # A memory wake goes only while its chat is still stopped by the same death (#5204).
        # A Work notice's wake goes only while its note still waits (#5333).
        still_wanted=lambda message, session: (
            notice_wake_wanted(db, message)
            and stopped_ask_wanted(message, state.told(session))
            and memory_wake_wanted(
                message,
                session,
                current_key=state.chat_current_session_key,
                work_of=memory_retry_work,
                sent_since=scheduled_messages.ids_with_prefix_sent_since,
            )
        ),
        # The deck chat's deck messages that arrive together go as one message, after its
        # running turn, so a spoken reply is one coherent answer (#5228).
        gathers=is_deck_chat_id,
        too_long=config.inject.too_long,
        # A due row waiting on its chat (no target yet, runtime restarting) is retried on
        # the next chat change rather than on a one-second tick (#2865).
        bus=state.bus,
        # A message never goes to an older agent because only it is loaded (#5625).
        chat_leg=scheduled_chat_leg,
        # A finished Work's chat is let go from memory: a message brings it back (#6322).
        load_leg=lambda leg: live_chats.load_leg(state, collector, leg),
    )
    quota_retries = QuotaRetryService(
        lambda: tuple(state.sessions.values()),
        state.chat_current_session_key,
        scheduled_messages.schedule,
        scheduled_messages.exists,
        look=chat_door.look,
        bus=state.bus,
    )

    def memory_retry_work(session) -> str | None:
        """The Work this chat owns, or None (#5204): an older leg of the Work, or a chat a
        poller Run holds (left to the poller), is not woken."""
        try:
            if db.chat_run_binding(session.key, max_legs=MAX_CONTINUATIONS) is not None:
                return None
            chat_id = state.chat_identity_key(session.key)
            projection = state.work_projection()
            refs = projection.works_chat_joined(chat_id)
            if len(refs) != 1:
                return None
            owner = work_owner_of_issue(state, refs[0].repository, refs[0].number, projection)
        except Exception:  # noqa: BLE001 - an unreadable Work wakes nothing
            log.exception("memory retry: could not read the Work of %s", session.key)
            return None
        if owner is None or owner[0] != chat_id:
            return None
        # A Work a person finished since the death is not woken (#5204).
        wanted, died = refs[0].work_id.casefold(), memory_death_at(session)
        for key, (_closed, finished) in db.work_signoffs().items():
            if key.casefold() == wanted and finished is not None:
                if died is None or finished >= died:
                    return None
        return refs[0].work_id

    memory_retries = MemoryRetryService(
        lambda: tuple(state.sessions.values()),
        state.chat_current_session_key,
        memory_retry_work,
        scheduled_messages.schedule,
        scheduled_messages.exists,
        scheduled_messages.ids_with_prefix_since,
        look=chat_door.look,
        bus=state.bus,
    )

    def usage_move_repository(session) -> str | None:
        """The repository of the one Work this chat is the agent of, or None (#3362).

        A chat a poller Run holds is left to the poller's own account fallover.
        """
        try:
            if db.chat_run_binding(session.key, max_legs=MAX_CONTINUATIONS) is not None:
                return None
            chat_id = state.chat_identity_key(session.key)
            refs = state.work_projection().works_chat_joined(chat_id)
        except Exception:  # noqa: BLE001 - an unreadable Work never moves a chat
            log.exception("usage move: could not read the Work of %s", session.key)
            return None
        return refs[0].repository if len(refs) == 1 else None

    move_planner = MovePlanner(
        lambda: tuple(state.sessions.values()),
        state.chat_current_session_key,
        usage_move_repository,
        lambda repository: work_accounts(app, repository),
        lambda: shared_cache_dir(config.usage.shared_cache_dir),
        db,
        look=chat_door.look,
        start_choice=lambda session: session_start_choice(app, session.key),
    )

    async def planned_moves(now: datetime, but: frozenset[str]) -> list[Move]:
        if part == PAGES:  # which chats: the background program goes through them (#6911)
            return await app.state.page_copy.ask("usage_moves", but)
        return move_planner.plan(now, but)

    usage_moves = UsageMoveService(
        planned_moves,
        move_planner.still,
        db,
        lambda move: start_moved_leg(app, move),
        bus=state.bus,
        topic=USAGE_MOVES_TOPIC if part == PAGES else "sessions",
    )
    # The deck's own issue reader (#821): one shared, rate-limited GitHub read
    # layer that every in-process consumer goes through over the local API,
    # instead of each one running `gh` itself.
    issues = IssueResolver(poller_root=config.poller.root)
    # Publishes ``board`` when a poller instance republishes its files (#2865).
    board_watch = BoardWatch(config.poller.root, state.bus)
    def quiet_pulls_read() -> None:
        assistant.freshen_pull_requests()
        state.bus.publish(WORK_INPUTS_TOPIC)

    # The board strip reads the shared GitHub cache and never refreshes it, so
    # somebody has to keep it warm. That is the deck's own job, because the
    # front page must stay fresh with no background agent behind it (#1115).
    issue_refresh = IssueRefreshService(
        issues,
        interval_s=config.poller.issue_refresh_interval_s,
        notices=config.github_webhook.path if config.github_webhook.enabled else None,
        on_pulls=quiet_pulls_read,
        on_silence=state.deployment_changed,
    )
    # First webhook consumer (#1642): pull_request deliveries write through into the
    # shared status cache and issues deliveries invalidate the repo's list, so the
    # pills stay fresh without spending GitHub quota. Rides the same streams the
    # webhook route stores; without them it has nothing to tail and stays off.
    # A write that moves what a pill shows also wakes Deckhand's own cheap sweep, so
    # the pill follows the delivery instead of the next 60-second pass (#2042).
    # One watch on the webhook streams for every consumer below (#2865): an append wakes
    # each of them to read from its own committed offset, and nothing re-reads on a timer.
    webhook_watcher = WebhookWatcher(config.github_webhook.path)
    webhook_status_cache = WebhookStatusCacheService(
        config.github_webhook.path,
        enabled=config.github_webhook.enabled,
        on_pull_change=assistant.freshen_pull_requests,
        on_tree_change=lambda: state.bus.publish(WORK_INPUTS_TOPIC),
        # A wayfinder map's drawn reads changed (#3627): its open Work pages build again.
        on_map_change=(
            (lambda: state.bus.publish(MAP_TOPIC))
            if part == BACKGROUND
            else (lambda: (wayfinder_map.bump_generation(), state.bus.publish(WORKS_TOPIC)))
        ),
        watcher=webhook_watcher,
    )
    # Each issue's newest comment id, so a deck link to an issue opens at it (#2424). Its
    # own consumer name, so its first start replays the streams already on disk.
    latest_comments = LatestCommentService(
        config.github_webhook.path,
        enabled=config.github_webhook.enabled,
        on_change=lambda: state.bus.publish(WORK_INPUTS_TOPIC),
        watcher=webhook_watcher,
    )
    # Each issue's newest spec, review findings and review pass (#3855), so another deck's
    # Work shows its status from GitHub alone. Its own consumer name, like the one above.
    issue_marks = IssueMarksService(
        config.github_webhook.path,
        enabled=config.github_webhook.enabled,
        watcher=webhook_watcher,
        # A new verdict or spec reaches an open front page and Work page at once.
        on_change=lambda: state.bus.publish(WORK_INPUTS_TOPIC),
    )
    # A chat that registered a wait on a merge, a CI result or a deploy gets one message
    # when its delivery lands, or when the wait times out (#2775). The message rides the
    # scheduled-message path, so its delivery id is stable across a crash and a replay.
    started_revision = _revision()

    async def wake_fetch(path: str) -> object:
        # One GitHub read of a timed-out merge or CI wait (#4253), off the event loop.
        from . import gh_cli

        code, stdout = await gh_cli.run(["gh", "api", path], timeout=30)
        if code != 0:
            raise RuntimeError(f"gh api {path} exited {code}")
        return json.loads(stdout or b"null")

    async def wake_compare(repository: str, base: str, head: str) -> bool:
        # Whether a deployed commit contains a deploy wait's commit (#4445): GitHub's
        # compare says ``ahead`` or ``identical``. Anything else unread raises.
        found = await wake_fetch(f"repos/{repository}/compare/{base}...{head}?per_page=1")
        status = found.get("status") if isinstance(found, dict) else None
        if status in ("ahead", "identical"):
            return True
        if status in ("behind", "diverged"):
            return False
        raise RuntimeError(f"compare {base[:12]}...{head[:12]} said {status!r}")

    wake_on = WakeOnService(
        config.github_webhook.path,
        schedule=scheduled_messages.schedule,
        message_exists=scheduled_messages.exists,
        # The revision this process started from — the value /healthz serves — never a
        # later read of the checkout, which a deploy moves before it reloads the web.
        revision=lambda: started_revision,
        enabled=config.github_webhook.enabled,
        watcher=webhook_watcher,
        # A chat's registered pull requests: their replaced heads end its commit waits (#3271).
        pull_requests=state.pull_requests_for,
        # A needs-you wait wakes its chat only while a page of it is open (#3464).
        present=lambda request: owner_in_chat(state, request),
        # A deck-deploy wait also waits for the deploy's bundled skills (#3584).
        skills_sha=skills_sha,
        # The routine wakes the deck settles itself (#4253).
        live_read=lambda request: read_live(request, wake_fetch),
        compare=wake_compare,
        # A time wait's check runs as its chat's own Claude account (#4256).
        check_env=lambda session_key: check_account_env(config, session_key),
        # The routine ends that wake nobody leave a pending note for the chat (#4306).
        note=lambda chat_id, note_id, text: pending_events.add(chat_id, note_id, text),
        # A needs-you message still unsent when its Work leaves is taken back (#6355).
        message_state=scheduled_messages.state_of,
        take_back=scheduled_messages.take_back,
    )
    # The services process keeps the shared feeds (#4016); the Work router, the merge release
    # and their services calls were removed for the Work rewrite (#5829).
    services_in_web = services_link.runs_in_web()
    # What the services process changed, republished on this bus (#4003).
    services_follower = (
        None
        if services_in_web
        else services_link.ServicesFollower(
            lambda: services_link.services_socket_path(config),
            state=state,
            scheduled_messages=scheduled_messages,
            enabled=(
                config.github_webhook.enabled
                if config.services.enabled is None
                else bool(config.services.enabled)
            ),
        )
    )
    if services_follower is not None:
        templates.env.globals["services_unreachable"] = services_follower.unreachable

    def work_starred(work_id: str) -> bool:
        # A person's star (#3116). Unreadable is unstarred; case-blind, as a webhook may spell
        # the repository otherwise than the Work page did.
        return work_id.casefold() in {starred.casefold() for starred in db.starred_works()}

    # A Work's derived status reads its wake-ons (#2895 step 3): each write announces itself,
    # so the Work cards rebuild from a change rather than a clock.
    wake_changed = wake_on.registry.on_change

    def wake_registry_changed() -> None:
        if wake_changed is not None:
            wake_changed()
        state.bus.publish(WORK_INPUTS_TOPIC)

    wake_on.registry.on_change = wake_registry_changed
    # Each commit's deployments, so a Work whose heads all run on a branch staging copy says
    # it is ready to test there (#3180). Its own consumer name: the first start replays the
    # streams on disk, and a stored change rebuilds the Work cards.
    staging_deploys = StagingDeployService(
        config.github_webhook.path,
        enabled=config.github_webhook.enabled,
        watcher=webhook_watcher,
        on_change=lambda: state.bus.publish(WORK_INPUTS_TOPIC),
    )

    # Each epic's preview branch for staging (#5259): only the deck whose config turns it on.
    def epic_preview_send(repository: str, number: int, message_id: str, text: str):
        from .epic_preview_store import SENT, SKIPPED

        owner = work_owner_of_issue(state, repository, number)
        if owner is None:
            return SKIPPED
        chat_id, target = owner
        if scheduled_messages.exists(message_id):
            return SENT
        now = datetime.now(UTC)
        body = f"AgentDeck: the epic's staging branch, about {target}.\n\n{text}"
        stored = scheduled_messages.schedule(
            ScheduledMessage(id=message_id, chat_id=chat_id, text=body, due_at=now, created_at=now)
        )
        return SENT if stored is not None or scheduled_messages.exists(message_id) else None

    epic_preview = EpicPreviewService(
        config.github_webhook.path if config.github_webhook.enabled else None,
        store=db,
        clone_dir=config.epic_preview.clone_dir,
        layout=lambda: epic_preview_layout(config.poller.root),
        send_to_work=epic_preview_send,
        enabled=config.epic_preview.enabled,
        watcher=webhook_watcher,
        settle_s=config.epic_preview.settle_s,
        sweep_s=config.epic_preview.sweep_s,
    )

    # A comment the deck's own account posts on a chat's issue or pull request shows in that
    # chat as a note its agent never sees (#3227). Its own consumer name; a first start
    # skips the history.
    chat_notes = ChatNotesService(
        config.github_webhook.path,
        store=db,
        owner_of_issue=lambda repository, number: work_owner_of_issue(state, repository, number),
        owner_of_pull=lambda repository, number: work_owner_of_pull(state, repository, number),
        own_logins=configured_own_logins,
        on_change=lambda: state.bus.publish(CHAT_NOTES_TOPIC),
        scanned=lambda: collector.wait_initial_scans(START_SCAN_WAIT_SECONDS),
        enabled=config.github_webhook.enabled,
        watcher=webhook_watcher,
    )
    # The Work list leaves out an unlabelled issue another deck would work (#3731).
    deck_claims = make_deck_claims(config)

    # Leftover weekly usage goes to /dream before the week resets (#3336).
    def auto_dream_readings():
        cache_dir = shared_cache_dir(config.usage.shared_cache_dir)
        readings = []
        for account in collector.accounts:
            snapshot = read_shared_cache(account, cache_dir)
            if snapshot is not None:
                readings.append((account.key, account.label, snapshot))
        return readings

    async def auto_dream_start(run) -> tuple[bool, str]:
        account = next((item for item in collector.accounts if item.key == run.account_key), None)
        provider = PROVIDERS.get(account.provider_id) if account is not None else None
        if account is None or provider is None:
            return False, f"no account {run.account_key} on this deck"
        # The account's saved New chat model and effort, as the New chat box uses them.
        saved = saved_chat_defaults(db, account)
        result = await injector.start_new(
            account,
            provider,
            Path(__file__).resolve().parents[2],
            run.message,
            model=saved.model,
            effort=saved.effort,
            session_token=uuid.uuid4().hex,
            allow_over_budget=True,
        )
        if not result.accepted:
            return False, str(result.reason or "")
        # Accepted only queues the spawn: record the run once the provider answered it.
        return await settled(injector.new_start_answer(account.key))

    auto_dream = AutoDream(
        readings=auto_dream_readings,
        start=auto_dream_start,
        usage_cache=shared_cache_dir(config.usage.shared_cache_dir),
    )

    async def follow_older_programs() -> None:
        # Programs of an older version save without ringing: the runtime, which tells of it by
        # its own change feed (#2144, #2865), and a web process that this one replaces.
        with runtime_feed.shared().subscribe(runtime_feed.RELATIONS) as changes:
            while True:
                await changes.wait(UNRUNG_SAVES_LOOK_S)
                chat_facts.wake()

    async def follow_saves() -> list[asyncio.Task]:
        # Not ready before the copies are what is saved: an update leaves the old version
        # serving until then.
        await chat_facts.catch_up()
        with suppress(saving.NotRead):  # then the first to ask reads it
            # The first read is of every chat there ever was. The main loop would stand still for
            # it, for seconds beside the first scan of the files (#6722).
            await asyncio.to_thread(db.chats.members)
        return [
            asyncio.create_task(chat_facts.follow(), name="chat-facts"),
            asyncio.create_task(follow_older_programs(), name="older-programs"),
        ]

    def runtime_client() -> httpx.AsyncClient:
        # Proxy channel to the long-lived runtime service (deck-owned Claude
        # workers). Lazy per-request use; unreachable → the route returns 503.
        return httpx.AsyncClient(
            transport=(
                BothPrograms()
                if core_door is not None
                else httpx.AsyncHTTPTransport(uds=str(runtime_socket_path()))
            ),
            base_url="http://agentdeck-runtime",
            timeout=httpx.Timeout(30.0, read=None),
        )

    # The jobs that only look, note and plan (#6911): the background program's in a pair.
    noting = (
        quota_retries,
        memory_retries,
        issue_refresh,
        webhook_status_cache,
        latest_comments,
        issue_marks,
        staging_deploys,
        chat_notes,
    )

    async def start_noting() -> list[asyncio.Task]:
        for job in noting:
            job.start()
        # Stops the containers agent chats leave running, and lists unowned ones (#4884).
        app.state.container_sweep.start()
        await assistant.start()
        return [
            asyncio.create_task(work_status_log.prune_forever(db), name="work-status-log-pruner")
        ]

    async def stop_noting(tasks: list[asyncio.Task]) -> None:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await assistant.stop()
        await app.state.container_sweep.stop()
        for job in reversed(noting):
            await job.stop()

    @asynccontextmanager
    async def background_lifespan(app: FastAPI):
        """What follows the chats and what looks, notes and plans, and nothing that sends or
        starts something: that has one home, the page program (#6909, #6911)."""
        followers = await follow_saves()
        app.state.runtime_http = runtime_client()
        await collector.start()
        noted = await start_noting()
        noted.append(asyncio.create_task(move_planner.watch(state.bus), name="usage-move-plans"))
        try:
            yield
        finally:
            await stop_noting(noted)
            await webhook_watcher.stop()
            for follower in followers:
                follower.cancel()
            await asyncio.gather(*followers, return_exceptions=True)
            await chat_door.close()
            await collector.stop()
            await app.state.runtime_http.aclose()
            await asyncio.to_thread(db.close)  # after what is still to be saved about chats

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sweep_abandoned_uploads()
        if app.state.page_copy is not None:
            # Before the saves are followed: the chats' table is the copy, and none starts here.
            chat_door.table = app.state.page_copy.table
        followers = await follow_saves()
        if core_door is not None:
            wait_follower = asyncio.create_task(
                watch_waits(core_door, lambda: state.bus.publish(WORK_INPUTS_TOPIC))
            )
        upload_sweeper = asyncio.create_task(
            sweep_abandoned_uploads_periodically(), name="upload-ttl-sweeper"
        )
        app.state.runtime_http = runtime_client()
        # Warm the usage bars from the last persisted snapshot before the live
        # poller starts, so a web restart shows aged bars instead of blank "no
        # usage data yet" until the first poll lands (minutes, under 429 backoff).
        warm_usage_state(
            state,
            app.state.accounts,
            shared_cache_dir(config.usage.shared_cache_dir),
        )
        push.start()
        await collector.start()
        if app.state.page_copy is not None:
            app.state.page_copy.start()
        # After the collector, so the provider clients a taken-over wait uses exist (#2582).
        injector.start_delegation_takeover(lambda: collector.accounts, PROVIDERS)
        if part == ALONE:
            noted = await start_noting()
        else:
            noted = []
            await assistant.start()  # ends the mutes; its cards come from the other program
        if services_follower is not None:
            services_follower.start()
        board_watch.start()
        app.state.work_overview.start()
        # When the deck started, for drafts that wait until the owner has been away.
        app.state.draft_start = asyncio.get_running_loop().time()
        app.state.draft_wake = None
        adviser: asyncio.Task | None = None

        def start_adviser() -> None:
            nonlocal adviser
            adviser = asyncio.create_task(standin.run(app), name="standin")

        # Every job that sends or starts something goes here, never above: an update runs
        # the old version beside this one, still doing the same jobs (#6659).
        acting = [
            app.state.start_spares.start,
            scheduled_messages.start,
            usage_moves.start,
            epic_preview.start,
            wake_on.start,
            push.seed,
            app.state.work_overview.old_version_gone,
            start_adviser,
        ]
        if config.auto_dream.enabled:
            acting.append(auto_dream.start)
        if app.state.helpers is not None:
            acting.append(app.state.helpers.start)
        waiting = [app.state.old_version.start_jobs(acting, chat_facts.catch_up)]
        if waiting[0] is not None and app.state.helpers is not None:
            waiting.append(asyncio.create_task(app.state.helpers.show_saved()))

        async def check_cwds() -> None:
            await collector.wait_initial_scans(START_SCAN_WAIT_SECONDS)
            await check_new_chat_cwds(app.state.accounts, state)

        waiting.append(asyncio.create_task(check_cwds(), name="new-chat-cwds"))
        if core_door is not None:
            waiting.append(asyncio.create_task(app.state.chat_pages.follow(), name="chat-pages"))
        try:
            yield
        finally:
            # First: no job may start while the others stop.
            for task in filter(None, waiting):
                task.cancel()
            await asyncio.gather(*filter(None, waiting), return_exceptions=True)
            await app.state.start_spares.stop()
            await app.state.work_overview.stop()
            await board_watch.stop()
            upload_sweeper.cancel()
            with suppress(asyncio.CancelledError):
                await upload_sweeper
            if adviser is not None:
                adviser.cancel()
                with suppress(asyncio.CancelledError):
                    await adviser
            for follower in followers:
                follower.cancel()
            await asyncio.gather(*followers, return_exceptions=True)
            await chat_door.close()
            if core_door is not None:
                wait_follower.cancel()
                with suppress(asyncio.CancelledError):
                    await wait_follower
            await stop_noting(noted)
            await auto_dream.stop()
            if app.state.helpers is not None:
                await app.state.helpers.stop()
            if services_follower is not None:
                services_follower.stop()
            await wake_on.stop()
            await epic_preview.stop()
            await webhook_watcher.stop()
            await usage_moves.stop()
            await scheduled_messages.stop()
            await injector.stop()
            if app.state.page_copy is not None:
                await app.state.page_copy.stop()
            await collector.stop()
            if state.observe_questions is not None:
                changes, state.observe_questions = state.observe_questions, None
                await changes.stop()
            # The coordinator owns the delivery-specific stop protocol: refuse anything new,
            # drain already-started writes, then close the runtime channel they were using.
            # Ordinary SSE/HTTP connections still get uvicorn's short grace independently.
            await shutdown.drain_then_close(app.state.runtime_http.aclose)
            await asyncio.to_thread(db.close)  # after what is still to be saved about chats

    app = FastAPI(
        title="agentdeck",
        version=VERSION,
        lifespan=background_lifespan if part == BACKGROUND else lifespan,
    )
    app.state.service_worker = worker
    made["app"] = app
    # Session pages are dominated by server-rendered transcript/sidebar text.
    # Compress that HTML and the static shell at the application boundary so
    # the same policy applies through loopback and the Tailscale HTTP/2 proxy.
    # Starlette deliberately skips text/event-stream responses.
    app.add_middleware(RangeSafeGZipMiddleware, minimum_size=500, compresslevel=5)
    app.state.config = config
    app.state.old_version = OldVersion()
    app.state.revision = started_revision
    # One per process, before any request: its lock caps agents' deck-bug reports (#4579).
    app.state.deck_bug_limiter = deck_bug.Limiter()
    app.state.app_state = state
    app.state.accounts = config.build_accounts()
    questions = config.work_controller.enabled and config.github_webhook.enabled
    if questions and part != BACKGROUND:
        from .web.question_mirror import QuestionChanges

        state.observe_questions = QuestionChanges(app)
    app.state.templates = templates
    app.state.chat_pages = ChatPages(app, core_door)
    app.state.collector = collector
    app.state.page_copy = None
    if part == PAGES:
        app.state.page_copy = PageCopy(app, background_socket)
        collector.bind(app.state.page_copy)
        assistant.bind(app.state.page_copy)
        templates.env.globals["not_live_since"] = app.state.page_copy.not_live_since
    app.state.injector = injector
    app.state.pending_events = pending_events
    app.state.scheduled_messages = scheduled_messages
    app.state.quota_retries = quota_retries
    app.state.usage_moves = usage_moves
    app.state.move_planner = move_planner
    app.state.container_sweep = ContainerSweep(
        app, config.containers, config.claude_workers.state_path
    )
    app.state.assistant = assistant
    app.state.issues = issues
    app.state.issue_refresh = issue_refresh
    app.state.webhook_status_cache = webhook_status_cache
    app.state.staging_deploys = staging_deploys
    app.state.epic_preview = epic_preview
    app.state.chat_notes = chat_notes
    app.state.chat_door = chat_door
    app.state.chat_facts = chat_facts
    app.state.github_image_cache = config.github_webhook.store_path / "github-images"
    app.state.wake_on = wake_on
    app.state.services_follower = services_follower
    # The Work list leaves out an unlabelled issue another deck would work (#3731).
    app.state.deck_claims = deck_claims
    # A chat waiting on the deck is pinged before its prompt cache runs out (#4737). Off
    # wherever the deck asks its chats nothing, for the same reason.
    app.state.keep_warm = (
        keep_warm.KeepWarmService(
            db,
            resolve_scheduled_target,
            queued=lambda key: keep_warm.has_pending(injector.status(key)),
            at_limit=lambda key: keep_warm.at_limit(
                state.usage.get(key), shared_cache_dir(config.usage.shared_cache_dir)
            ),
            doing=chat_door.of,
            on_change=lambda chat_id: state.sessions_changed((chat_id,)),
        )
        if config.github_webhook.enabled
        and config.inject.enabled  # the write kill-switch covers the ping too
        and config.inject.keep_warm_pings
        else None
    )
    app.state.push = push
    # One store since #2601; the three names are the ones callers already read.
    app.state.db = db

    def token_pressure() -> float | None:
        gap = render_mod.usage_gap(collector.accounts, state)
        return gap.hours if gap is not None else None

    # The chats that keep investigating by themselves (#6270).
    app.state.helpers = (
        helper_service(
            app,
            rules=Composer().entries["helper-rules"].text,
            pressure=token_pressure,
            usage_cache=lambda: shared_cache_dir(config.usage.shared_cache_dir),
            ready=lambda: collector.wait_initial_scans(START_SCAN_WAIT_SECONDS),
            deck_url=owned_session_base_url(config),
        )
        if config.helpers.enabled
        else None
    )
    # What they and the stand-in used, read when its page is opened (#6496).
    app.state.helper_use = HelperUseMeter()
    app.state.control_db = db
    app.state.budget_db = db
    # One render of a shared fragment per event, however many boards are
    # attached. Without it the marginal browser paid to rebuild HTML another
    # browser had just built byte for byte (#1357).
    app.state.shared_fragments = SharedFragments(state.bus)
    # The dashboard's Work cards (#2147): rebuilt off the request path, published on change.
    service = {PAGES: CopiedWorks, BACKGROUND: LastWorks}.get(part, WorkOverviewService)
    app.state.work_overview = service(app)
    # The deck chat's page moved to another chat by asking (#3816).
    app.state.chat_jumps = ChatJumps(state.bus)
    # View changes the deck chat asks every open page to make (#3814).
    app.state.view_commands = ViewCommands(state.bus)
    # Claude CLIs booted ahead of the next New chat and deck chat (#3420).
    app.state.start_spares = StartSpares(app)
    # The top bar's new Needs you list (#3239), from the last overview built: a page render
    # never builds one, and a push renders the same snapshot it was published for.
    templates.env.globals["needs_you_menu"] = lambda seen=(): needs_you_menu(
        app.state.work_overview.overview, seen
    )
    # The New work form behind the top bar's ＋, on every page (#6069).
    templates.env.globals["deck_new_work_form"] = new_work_form
    # How fast all accounts together use their weeks (#5710), for the top bar and /accounts.
    templates.env.globals["usage_gap"] = lambda: render_mod.usage_gap(app.state.accounts, state)
    templates.env.globals["usage_chart"] = lambda: render_mod.usage_chart(app.state.accounts, state)
    # Claude login health, and the recovery flow when it is broken (#298). Web-process
    # owned: a login is a minute of a human's attention, not a durable agent turn.
    app.state.auth_watch = AuthWatch(cache_dir=shared_cache_dir(config.usage.shared_cache_dir))
    # Ephemeral signing key for directory-scoped preview bundle capabilities. File
    # links point at a stable wrapper URL; each web-process lifetime has new tokens.
    app.state.preview_secret = secrets.token_bytes(32)
    # Reads a session checkout's pending change on request only — nothing here
    # runs on a timer, so a chat whose diff nobody opens costs nothing.
    app.state.worktree_diff = WorktreeDiffReader()
    # The raw per-repository webhook streams (#1601). Storing a delivery is all this
    # does; nothing reads these files yet and no poller cycle is triggered by one. The
    # streams rotate themselves as they fill (#1622), so a chatty repository costs a
    # bounded amount of disk without anything else having to run.
    app.state.github_webhook_log = (
        WebhookLog(
            config.github_webhook.path,
            secret_env=config.github_webhook.secret_env,
            rotate_bytes=config.github_webhook.rotate_bytes,
            keep_rotations=config.github_webhook.keep_rotations,
        )
        if config.github_webhook.enabled
        else None
    )

    @app.exception_handler(NotLive)
    @app.exception_handler(services_link.ServicesUnavailable)
    async def services_unavailable(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.exception_handler(services_link.ServicesUncertain)
    async def services_uncertain(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=504)

    @app.exception_handler(saving.SaveError)
    @app.exception_handler(saving.NotRead)
    @app.exception_handler(Refused)
    async def chats_answer(_request, exc):
        # What `Chats` says when a save or a read did not simply succeed (#6721).
        if isinstance(exc, (saving.NotMatched, Refused, saving.AlreadySaved)):
            return JSONResponse({"detail": f"not saved: {exc}"}, status_code=409)
        if isinstance(exc, saving.NotSaved):
            why = "not saved: the deck's store refused the write; send the same call again"
        elif isinstance(exc, saving.NotRead):
            why = "the deck's store could not be read"
        else:
            why = "it may have been saved: read it back before you send it again"
        return JSONResponse({"detail": why}, status_code=503)

    # A real request is the only place this deck learns the address people
    # actually reach it on, and sessions started by the runtime never see one
    # (#1838). Recording it here is a no-op after the first request of each
    # address, and loopback calls are ignored.
    @app.middleware("http")
    async def remember_public_origin(request, call_next):
        record_public_origin(request.base_url)
        return await call_next(request)

    @app.middleware("http")
    async def load_chats_on_demand(request, call_next):
        """Bring an older chat back into memory before a route asks for it (#2841).

        The live window keeps only recent chats, and every chat and session route
        answers "unknown" for one that is not in memory. A path naming a chat the
        deck knows but has let go marks it opened and reads just its transcripts first,
        so the route finds it. Any chat opened stays live for an hour after its last open.
        """
        app_state = request.app.state.app_state
        legs, missing = live_chats.chat_legs(app_state, request.scope.get("path", ""))
        if missing:
            try:
                await live_chats.load(app_state, request.app.state.collector, legs)
            except NotLive as error:  # a handler of errors does not see a middleware's
                return JSONResponse({"detail": str(error)}, status_code=503)
        elif legs:
            # Opening a chat keeps it live for an hour, even once its Work finishes.
            app_state.live_window.request(legs)
        return await call_next(request)

    @app.middleware("http")
    async def measure_direct_actions(request, call_next):
        action, session_key = identify_action(request)
        if action is None:
            return await call_next(request)
        press = action_id(request)
        try:
            request.state.action_timing = ActionTiming.from_request(request, action, session_key)
        except Exception:
            log.exception("could not start action timing")
        with client_action_context(press):
            response = await call_next(request)
        response.headers["X-AgentDeck-Action-ID"] = press
        if timing := getattr(request.state, "action_timing", None):
            try:
                server_timing, _ = timing.finish(response.status_code)
                response.headers["Server-Timing"] = server_timing
            except Exception:
                log.exception("could not finish action timing")
        return response

    # Registered last, so it runs first: when the request reached the app. A Work page
    # reports the gap to its handler's start as loop lag (#2654).
    @app.middleware("http")
    async def stamp_received(request, call_next):
        request.state.received_at = time.perf_counter()
        return await call_next(request)

    # Outermost of all: a request this stopping process cancels is told so, not "500" (#4738).
    app.add_middleware(shutdown.CutOffAnswer)

    app.mount(
        "/static",
        VersionedStaticFiles(
            directory=str(_STATIC_DIR), version=asset_version, marks=asset_marks, css=css
        ),
        name="static",
    )
    app.include_router(pages_router)
    app.include_router(api_router)
    app.include_router(actions_router)
    app.include_router(partials_router)
    app.include_router(sse_router)
    app.include_router(chat_page_router)
    app.include_router(pwa_router)
    app.include_router(push_router)
    app.include_router(auth_router)
    app.include_router(webhook_router)
    app.include_router(mac_runner_router)
    app.include_router(controller_router)
    app.include_router(messages_router)  # before the Work page's own open-ended path
    app.include_router(new_message_router)
    app.include_router(work_threads_router)  # before the Work page's own open-ended path
    app.include_router(works_router)
    app.include_router(chat_notes_router)
    app.include_router(speech_router)
    app.include_router(voice_router)
    app.include_router(meta_chat_router)
    app.include_router(live_prototype_router)
    app.include_router(guide_router)
    app.include_router(helpers_router)
    app.include_router(browser_router)
    # Deliberately last: the local-file route is a catch-all for absolute paths
    # such as /tmp/report.md:12 and must never shadow AgentDeck's own routes.
    if config.server.trial_chats:
        app.include_router(trial_chats_router)
    app.include_router(standin.router)
    app.include_router(standin_helper.router)
    app.include_router(files_router)
    return app
