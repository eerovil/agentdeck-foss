"""How the web reaches the services process (#4016), now with no Work services (#5829).

The services process kept the Work router, the merge release and the backstop. The rewrite
removed them, so the web holds no stand-ins for them any more; the transports, the change feed
and its follower stay for the services the Work controller will bring back.

A call that cannot connect waits up to :data:`CONNECT_WAIT_S` and then raises
:class:`ServicesUnavailable`: nothing was sent. A call sent with no answer raises
:class:`ServicesUncertain`, and is never sent again by itself: an uncertain write must not
become a second write (#4003).

Changes come back the way the runtime's do (ADR 0007): the services process keeps one change
number and the web holds a ``GET /changes`` open (:class:`ServicesFollower`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

from . import runtime_feed

log = logging.getLogger(__name__)

#: The error types a services call may answer with, by name.
ERRORS: dict[str, type[Exception]] = {"ValueError": ValueError}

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
