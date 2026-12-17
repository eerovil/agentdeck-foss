"""How the web reaches the Work router and the merge release in the services process (#4016).

The web keeps ``app.state.work_router`` and ``app.state.work_release``, so every route reads
them as before, but each is now a stand-in (:class:`RouterLink`, :class:`ReleaseLink`):

- what the poller config alone answers (is a repository's Work run by the deck, which label
  starts one, the merge policy) is worked out in the web, never a call;
- what the release's store and the review history hold is read in the web too: the store is a
  ``SharedFile`` that re-reads when the services process wrote it (#3070), and the history is
  in ``agentdeck.db``;
- every act (a Merge press, a verdict, a review request) is a call to the services process's
  socket (:class:`SocketTransport`). A call that cannot connect waits up to
  :data:`CONNECT_WAIT_S` and then raises :class:`ServicesUnavailable`: nothing was sent, so a
  press may be made again. A call sent with no answer raises :class:`ServicesUncertain`, and is
  never sent again by itself: an uncertain write must not become a second write (#4003).

Changes come back the way the runtime's do (ADR 0007): the services process keeps one change
number and the web holds a ``GET /changes`` open (:class:`ServicesFollower`). Its kinds are
republished on the web's bus, so the cards, the review chips and the message delivery move as
they did when the services ran in the web.

Under the tests' stand-in (:data:`IN_PROCESS`) the services are built inside the web and
:class:`InProcessTransport` calls them directly. The production switch back,
``[services] in_web``, was deleted once the move's 7-day check passed (#4017); going back
now means reverting #4021.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import httpx

from . import review_history, runtime_feed, work_release
from .work_router import (
    HANDED_OVER,
    KeyFile,
    Owner,
    PendingActions,
    SwitchedRepositories,
    handed_over_path,
    owner_of_issue,
    owner_of_pull,
    pending_path,
    review_hold,
    runs_pull,
    work_id_of,
)
from .work_services import ERRORS, make_deck_claims, services_enabled, work_reviewer

log = logging.getLogger(__name__)

#: The kinds the services process's change feed names.
WORK_INPUTS = "work_inputs"  # the release store, a re-read issue: the Work cards rebuild
REVIEWS = "reviews"  # a review history event: the review chips
SCHEDULED = "scheduled"  # a message stored for a chat: the delivery loop wakes
WAKE_ON = "wake_on"  # a wake-on wait added or answered: the web's deadlines re-plan
KINDS = frozenset({WORK_INPUTS, REVIEWS, SCHEDULED, WAKE_ON})

#: How long a call waits for the socket to come back before it says the service is restarting.
CONNECT_WAIT_S = 10.0
#: How long a call waits for its answer. A verdict's GitHub reads and merge took 7 to 30 s
#: (#2963), and the services process records it even when the web stops waiting.
CALL_TIMEOUT_S = 60.0
#: How long the web holds a New work filing's starts at most, should it never let go (#3590).
FILING_HOLD_S = 300.0

RESTARTING_TEXT = "The merge service is restarting; try again in a moment."
UNCERTAIN_TEXT = (
    "Not confirmed: the merge service took the request but did not answer. Check the Work"
    " page before trying again."
)

#: The tests' in-process stand-in (``tests/conftest.py`` sets the variable): the services
#: are built inside the app, as with the switch on, so no test needs a second process.
IN_PROCESS = os.environ.get("AGENTDECK_SERVICES_IN_PROCESS") == "1"


class ServicesUnavailable(RuntimeError):
    """The services process could not be reached: nothing was sent."""

    def __init__(self, text: str = RESTARTING_TEXT) -> None:
        super().__init__(text)


class ServicesUncertain(RuntimeError):
    """The call was sent and no answer came: it may have run."""

    def __init__(self, text: str = UNCERTAIN_TEXT) -> None:
        super().__init__(text)


def services_socket_path(config=None) -> Path:
    """The services process's socket: ``$AGENTDECK_SERVICES_SOCKET``, else its own folder.

    The unit's own ``RuntimeDirectory=agentdeck-services``, never the runtime's ``agentdeck``
    folder, which systemd empties on every runtime restart (#4002).
    """
    configured = os.environ.get("AGENTDECK_SERVICES_SOCKET") or (
        config.services.socket if config is not None else ""
    )
    if configured:
        return Path(configured).expanduser()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime_dir) if runtime_dir else Path("~/.cache").expanduser()
    return base / "agentdeck-services" / "services.sock"


def runs_in_web() -> bool:
    """Whether the moved services run inside the web: only under the tests' stand-in."""
    return IN_PROCESS


# --- transports ---


class SocketTransport:
    """Calls over the services process's Unix socket."""

    def __init__(
        self, path: Callable[[], Path], transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._path = path
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport or httpx.AsyncHTTPTransport(uds=str(self._path())),
                base_url="http://agentdeck-services",
                timeout=httpx.Timeout(CALL_TIMEOUT_S, connect=2.0),
            )
        return self._client

    async def call(self, target: str, method: str, args: Iterable, kwargs: dict) -> Any:
        body = {"args": list(args), "kwargs": dict(kwargs)}
        deadline = time.monotonic() + CONNECT_WAIT_S
        while True:
            try:
                response = await self._http().post(f"/call/{target}/{method}", json=body)
            except (httpx.ConnectError, httpx.ConnectTimeout, FileNotFoundError):
                # Not connected: nothing was sent, so waiting and sending once later is safe.
                if time.monotonic() >= deadline:
                    raise ServicesUnavailable() from None
                await asyncio.sleep(0.5)
                continue
            except httpx.HTTPError as exc:
                log.warning("services call %s.%s got no answer: %s", target, method, exc)
                raise ServicesUncertain() from exc
            break
        if response.status_code == 503:
            raise ServicesUnavailable()
        try:
            answer = response.json()
        except ValueError as exc:
            raise ServicesUncertain() from exc
        error = answer.get("error") if isinstance(answer, dict) else None
        if isinstance(error, dict):
            kind = ERRORS.get(str(error.get("type")), RuntimeError)
            message = str(error.get("message") or "")
            hold = error.get("hold")
            if kind is ERRORS["AgainBusy"] and isinstance(hold, dict):
                raise kind(message, hold=hold)  # why a held review start waits (#5532)
            raise kind(message)
        if response.status_code != 200 or not isinstance(answer, dict):
            raise ServicesUncertain()
        return answer.get("result")

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()


class InProcessTransport:
    """Calls the services built inside this process, through the same ``call`` the socket runs."""

    def __init__(self, services) -> None:
        self.services = services

    async def call(self, target: str, method: str, args: Iterable, kwargs: dict) -> Any:
        return await self.services.call(target, method, list(args), dict(kwargs))

    async def aclose(self) -> None:
        return None


class Later:
    """The calls a synchronous caller cannot wait on, sent in order in the background.

    A star, a registration, a filing hold: each is best effort, and something else catches up
    when one is lost (the next join honours a star, the backstop finds a ready head).
    """

    def __init__(self, transport) -> None:
        self._transport = transport
        self._queue: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None

    def send(self, target: str, method: str, *args: Any, **kwargs: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("services call %s.%s dropped: no event loop", target, method)
            return
        if self._queue is None:
            self._queue = asyncio.Queue()
        self._queue.put_nowait((target, method, args, kwargs))
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._drain(), name="services-later")

    async def _drain(self) -> None:
        assert self._queue is not None
        while not self._queue.empty():
            target, method, args, kwargs = self._queue.get_nowait()
            try:
                await self._transport.call(target, method, args, kwargs)
            except Exception as exc:  # noqa: BLE001 -- best effort; logged
                log.warning("services call %s.%s not made: %s", target, method, exc)

    async def flush(self) -> None:
        task = self._task
        if task is not None:
            with contextlib.suppress(Exception):
                await task


# --- the stand-ins the routes read ---


class RouterLink:
    """``app.state.work_router`` in the web: config reads here, acts over the socket."""

    def __init__(self, config, transport, state, later: Later | None = None) -> None:
        self._config = config
        self._transport = transport
        self._state = state
        self._later = later or Later(transport)
        self._enabled = services_enabled(config)
        self.switched = SwitchedRepositories(config.poller.root)
        # The router's own file of Works handed to another deck, which the Works' status reads
        # (#4450): the router in the services process writes it.
        self.handed_over = KeyFile(handed_over_path(config.github_webhook.path))
        # Whether an issue assigned to a login ("" for nobody) is this deck's (#3731), as the
        # router's own ``mine``: settable, as a test sets it.
        self.claims: Callable[[str, str], bool] = make_deck_claims(config)
        # Settable, as a test sets the router's own: the review routes read it (#3849).
        self.reviewer_off = work_reviewer(config) == "off"
        self.pre_review_on = True
        # The router's pending starts, read for why a review has not started (#5532).
        self._pending = PendingActions(pending_path(config.github_webhook.path))

    @property
    def enabled(self) -> bool:
        return self._enabled

    def starts_on(self, repository: str, labels: Iterable[str]) -> str:
        """``WorkRouterService.starts_on``, from the poller config alone."""
        from .poller_ops import work_start_labels

        repository = repository.lower()
        names = [str(name).strip() for name in labels if str(name).strip()]
        starts = {
            item.lower() for item in work_start_labels(self._config.poller.root).get(repository, ())
        }
        label = next((name for name in names if name.lower() in starts), "")
        if not self._enabled or not self.switched(repository):
            return ""
        return label

    def runs_pull(self, repository: str, number: int) -> bool:
        """``WorkRouterService.runs_pull``, from the web's own registrations (#5315)."""
        repository = repository.lower()

        def owner() -> Owner | None:
            return self._working(owner_of_pull(self._state, repository, number))

        return runs_pull(self.switched, owner, repository)

    def owner_of_issue(self, repository: str, number: int) -> Owner | None:
        """``WorkRouterService._owner_of_issue``, from the web's own chats (#5694)."""
        return self._working(owner_of_issue(self._state, repository, number))

    def _working(self, owner: Owner | None) -> Owner | None:
        """``owner``, unless its Work's issue went to another deck, as the router's own."""
        if owner is None or f"{HANDED_OVER}{work_id_of(owner)}" in self.handed_over:
            return None
        return owner

    def review_hold(self, pull: str, head: str = "") -> dict | None:
        """``WorkRouterService.review_hold``, read from the router's pending file (#5532)."""
        return review_hold(self._pending.entries, pull.lower(), head.lower(), now=time.time())

    def pre_review_held(self, pull: str) -> bool:
        """Whether ``owner/repo#n``'s review waits on its agent's checklist (#3880)."""
        events = self._state.review_events(pull.lower())
        if self._state.db:
            events = review_history.current_checklists(events, pull, self._state.db.checklist_scope)
        return self.pre_review_on and review_history.checklist_waits(events)

    @contextlib.contextmanager
    def filing(self, repository: str) -> Iterator[None]:
        """Hold the router's starts in ``repository`` while the deck files a New work (#3590).

        A hold with an end time (``FILING_HOLD_S``), so a web that dies mid-filing cannot
        hold starts for ever."""
        key = uuid.uuid4().hex
        self._later.send("services", "hold_filing", repository, key, FILING_HOLD_S)
        try:
            yield
        finally:
            self._later.send("services", "release_filing", key)

    def note_filed(
        self, repository: str, number: int, labels: Iterable[str], assignee: str = ""
    ) -> bool:
        """``WorkRouterService.note_filed``: ``True`` only when the router starts it, so an
        issue assigned to nobody on a deck that leaves those to another is not (#4455)."""
        labels = [str(name) for name in labels]
        assignee = str(assignee or "").strip().lower()
        if not self.starts_on(repository, labels) or not self.claims(repository, assignee):
            return False
        self._later.send("router", "note_filed", repository, number, labels, assignee=assignee)
        return True

    def note_registered(self, repository: str, number: int) -> None:
        self._later.send("router", "note_registered", repository, number)

    def note_published(self) -> None:
        self._later.send("router", "note_published")

    def wake_sweep(self) -> None:
        self._later.send("services", "wake_sweep")

    async def note_deployed(self, repository: str, number: int) -> dict:
        """Start what ``repository#number`` blocks, now it is deployed (#4384): awaited, so the
        web notes the record only once the router saw it in the saved set."""
        return await self._transport.call("router", "note_deployed", (repository, number), {})

    async def managed_request(self, repository, number):
        return await self._transport.call("router", "managed_request", (repository, number), {})

    async def ask_again(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "ask_again", args, kwargs)

    async def recover_review(self, *args: Any, **kwargs: Any) -> str:
        """The router's ``recover_review`` (#4478): a missed verdict taken in, or ``""``."""
        return await self._transport.call("router", "recover_review", args, kwargs)

    async def accept(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "accept", args, kwargs)

    async def ship_now(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "ship_now", args, kwargs)

    async def pre_review_done(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "pre_review_done", args, kwargs)

    async def design_review(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "design_review", args, kwargs)

    async def design_accept(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "design_accept", args, kwargs)

    async def design_record(self, *args: Any, **kwargs: Any) -> dict:
        return await self._transport.call("router", "design_record", args, kwargs)

    async def check_request(self, *args: Any, **kwargs: Any) -> dict | None:
        return await self._transport.call("router", "check_request", args, kwargs)

    async def ready_press(self, *args: Any, **kwargs: Any) -> str:
        return await self._transport.call("router", "ready_press", args, kwargs)

    async def ready_received(self, *args: Any, **kwargs: Any) -> int:
        return await self._transport.call("router", "ready_received", args, kwargs)


def _not_in_the_web(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("the release acts only in the services process (#4016)")


class ReleaseLink:
    """``app.state.work_release`` in the web: store and history reads here, acts over the socket.

    The reads go through a ``WorkReleaseService`` whose ports read and never act: its store
    and the review history are the same ones the services process writes.
    """

    def __init__(self, config, transport, state, later: Later | None = None) -> None:
        self._transport = transport
        self._later = later or Later(transport)
        ports = work_release.Ports(
            press_is_review=work_reviewer(config) == "off",
            switched=SwitchedRepositories(config.poller.root),
            policy=work_release.Policies(config.poller.root),
            pulls=_not_in_the_web,
            chat=_not_in_the_web,
            read_pull=_not_in_the_web,
            digest=_not_in_the_web,
            green_heads=_not_in_the_web,
            merge=_not_in_the_web,
            update_branch=_not_in_the_web,
            tell=_not_in_the_web,
            reviews=state.review_events,
        )
        self._reader = work_release.WorkReleaseService(
            work_release.ReleaseStore(
                config.github_webhook.store_path / work_release.STORE_FILENAME
            ),
            ports,
            enabled=services_enabled(config),
        )
        self.store = self._reader.store
        self.ports = ports

    # --- reads ---

    def handles(self, work_id: str) -> bool:
        return self._reader.handles(work_id)

    async def review_strictness(self, work_id: str) -> str:
        # The reader's ports read no labels; the web reads them itself, one gh read (#5344).
        return await work_release.review_strictness(
            work_id, self.ports.policy, work_release.issue_labels
        )

    def queue(self, repository: str) -> list[dict]:
        return self._reader.queue(repository)

    def approval(self, work_id: str, pulls=None) -> str:
        return self._reader.approval(work_id, pulls)

    def approval_waits(self, work_id: str) -> str:
        return self._reader.approval_waits(work_id)

    def approval_reason(self, work_id: str, pulls=()) -> str:
        return self._reader.approval_reason(work_id, pulls)

    def approval_cleared(self, work_id: str) -> str:
        return self._reader.approval_cleared(work_id)

    def passed_since(self, work_id: str, pull: str, head: str, since: float) -> bool:
        return self._reader.passed_since(work_id, pull, head, since)

    def review_chat(self, pull: str, head: str) -> str | None:
        return self._reader.review_chat(pull, head)

    # --- acts ---

    async def _call(self, method: str, args: tuple, kwargs: dict) -> Any:
        return await self._transport.call("release", method, args, kwargs)

    async def evaluate(self, *args: Any, **kwargs: Any) -> str:
        return await self._call("evaluate", args, kwargs)

    async def final_action(self, *args, **kwargs):
        return await self._call("final_action", args, kwargs)

    async def request_merge(self, *args: Any, **kwargs: Any) -> str:
        return await self._call("request_merge", args, kwargs)

    async def withdraw_merge(self, *args: Any, **kwargs: Any) -> str:
        return await self._call("withdraw_merge", args, kwargs)

    async def on_verdict(self, *args: Any, **kwargs: Any) -> str:
        return await self._call("on_verdict", args, kwargs)

    async def on_findings(self, *args: Any, **kwargs: Any) -> bool:
        return await self._call("on_findings", args, kwargs)

    async def on_design_review(self, *args: Any, **kwargs: Any) -> bool:
        return await self._call("on_design_review", args, kwargs)

    async def stale_findings(self, *args: Any, **kwargs: Any) -> str:
        return await self._call("stale_findings", args, kwargs)

    async def reorder_and_wake(self, repository: str, pulls: list[str]) -> list[dict]:
        return await self._call("reorder_and_wake", (repository, list(pulls)), {})

    async def release_press(
        self, work_id: str, repositories: list[str], trackers: dict | None = None
    ) -> dict:
        return await self._call(
            "release_press", (work_id, list(repositories), dict(trackers or {})), {}
        )

    async def prepare_release(
        self, work_id: str, repositories: list[str], trackers: dict | None = None
    ) -> dict:
        return await self._call(
            "prepare_release", (work_id, list(repositories), dict(trackers or {})), {}
        )

    def live_recorded(self, work_id: str) -> None:
        self._later.send("release", "live_recorded", work_id)

    def star(self, work_id: str) -> None:
        self._later.send("release", "star", work_id)


# --- the changes the services process announces ---


#: How long the services socket may be unreachable before the top bar says so (#4454): longer
#: than a deploy's stop-then-start of the services process, so a restart shows nothing.
UNREACHABLE_AFTER_S = 60.0


class ServicesFollower:
    """The web's held ``GET /changes`` on the services process, republished on its bus.

    It also knows how long the services process has been out of reach (#4454): a deck with no
    services process (a Mac set up before its launchd job existed) routes no Work and merges
    nothing, and said so only as ``services call … not made`` in ``web.log``.
    """

    def __init__(
        self,
        socket_path: Callable[[], Path],
        *,
        state,
        scheduled_messages,
        wake_on,
        enabled: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._state = state
        self._scheduled = scheduled_messages
        self._wake_on = wake_on
        self._socket_path = socket_path
        # ``[services] enabled = false``: nothing is expected on the socket, so nothing is said.
        self.enabled = enabled
        self._clock = clock
        self.feed = runtime_feed.RuntimeFeedClient(
            socket_path=socket_path, kinds=KINDS, name="services-change-feed"
        )
        self._remove: Callable[[], None] | None = None
        self._remove_mode: Callable[[], None] | None = None
        self._sub: runtime_feed.FeedSubscription | None = None
        # Out of reach from the start until the first answer.
        self._down_since: float | None = clock()
        self._shown = False
        self._timer: asyncio.TimerHandle | None = None

    def start(self) -> None:
        self._remove = self.feed.add_listener(self.moved)
        self._remove_mode = self.feed.add_mode_listener(self.mode_moved)
        # Held only so the feed runs; the listener does the work.
        self._sub = self.feed.subscribe(lambda item: True)
        self._down_since = self._clock()
        self._arm()

    def unreachable(self) -> dict[str, Any] | None:
        """``{"minutes", "socket"}`` once the socket has not answered for a while, else None."""
        if not self.enabled or self._down_since is None:
            return None
        down_s = self._clock() - self._down_since
        if down_s < UNREACHABLE_AFTER_S:
            return None
        return {"minutes": max(1, int(down_s // 60)), "socket": str(self._socket_path())}

    def mode_moved(self, mode: str) -> None:
        if mode != runtime_feed.DOWN:  # a 404 on /changes (LEGACY) still answered
            self._down_since = None
            self._disarm()
        elif self._down_since is None:
            self._down_since = self._clock()
            self._arm()
        self._publish_if_moved()

    def _arm(self) -> None:
        self._disarm()
        with contextlib.suppress(RuntimeError):  # no running loop: a page read still sees it
            self._timer = asyncio.get_running_loop().call_later(
                UNREACHABLE_AFTER_S + 1, self._publish_if_moved
            )

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _publish_if_moved(self) -> None:
        shown = self.unreachable() is not None
        if shown != self._shown:
            self._shown = shown
            if shown:
                log.warning(
                    "the Work services process is unreachable at %s: no Work routing, merge"
                    " or backstop until it runs",
                    self._socket_path(),
                )
            self._state.deployment_changed()

    def stop(self) -> None:
        self._disarm()
        if self._remove_mode is not None:
            self._remove_mode()
            self._remove_mode = None
        if self._sub is not None:
            self._sub.close()
            self._sub = None
        if self._remove is not None:
            self._remove()
            self._remove = None

    def moved(self, kinds: frozenset[str]) -> None:
        """Republish what moved; a reconnect names every kind, which is the catch-up."""
        from .state import REVIEWS_TOPIC
        from .web.work_view import WORK_INPUTS_TOPIC

        if WAKE_ON in kinds and self._wake_on is not None:
            # A stale registry re-reads, which re-plans the web's deadlines.
            self._wake_on.registry.all()
        if SCHEDULED in kinds and self._scheduled is not None:
            self._scheduled.note_stored()
        if REVIEWS in kinds:
            self._state.bus.publish(REVIEWS_TOPIC)
        if kinds & {WORK_INPUTS, WAKE_ON, REVIEWS}:
            self._state.bus.publish(WORK_INPUTS_TOPIC)
