"""Own the web process's delivery shutdown choreography (#1889, #1911).

The web process deliberately gives ordinary HTTP/SSE connections only a short graceful-stop
window, while keyed worker deliveries may already have crossed an at-most-once ledger fence.
Those deliveries need a different lifecycle: stop admitting new writes as soon as uvicorn sees
the signal, let already-started provider writes settle, and only then close the runtime HTTP
channel they are using.

That temporal protocol used to be spread across the uvicorn adapter, the delivery route, and the
FastAPI lifespan.  ``DeliveryShutdownCoordinator`` owns it now.  The outer layers only report a
stop, protect a delivery, or hand over the runtime-channel closer; they do not choose the order.
The persistent runtime remains a separate process, per ADR-0001 — this coordinator governs only
the restartable web process's client channel to it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

log = logging.getLogger(__name__)

# Long enough for a provider write and its confirmation to land, short enough to stay well
# inside systemd's stop timeout for the web unit. A delivery with no answer by now is not
# going to produce one, and waiting further only delays the deploy.
DELIVERY_DRAIN_TIMEOUT_S = 30.0

ShutdownPhase = Literal["running", "stopping", "draining", "closed"]

#: What a request cut off by the web process stopping is told (#4738).
CUT_OFF_TEXT = (
    "The deck restarted while this request was running, so its answer was lost: it may or may"
    " not have taken effect. Read the current state before sending it again. pre-review-done"
    " and ship-now may be sent again as they are: when the first call did take effect, the"
    " repeat says so (a review already asked for, a press already recorded)."
)


# [Help] How to end each request that only waits for news: a page's event stream, the phone
# app's poll. None ends by itself, so every web deploy waited out the whole graceful window for
# them, and the messages the new worker sends once the old one is gone waited too (#6625).
_held: set[Callable[[], object]] = set()
_held_ended = False


def hold(end: Callable[[], object]) -> None:
    """Call ``end`` when this process stops, or now when it already does."""
    _held.add(end)
    if _held_ended:
        end()


def let_go(end: Callable[[], object]) -> None:
    _held.discard(end)


def end_held() -> None:
    """The server stops: end every held request. Its page asks the new worker instead."""
    global _held_ended
    _held_ended = True
    for end in list(_held):
        end()


def held_ended() -> bool:
    return _held_ended


#: Answers that never finish: a page's events, and the shared browser's pictures.
ENDLESS = (b"text/event-stream", b"multipart/x-mixed-replace")


class CutOffAnswer:
    """Answer a request the stopping server cancelled, rather than a bare 500 (#4738).

    A deploy gives the old web worker's in-flight requests a few seconds and then cancels
    them. Uvicorn answers a cancelled request "500 Internal Server Error", which reads as a
    deck fault and says nothing of whether the call took effect: a ``pre-review-done`` cut
    off this way had already asked for its review. This outermost layer answers 504 with the
    reason instead, and lets the cancellation go on. A response already started (a stream)
    is left alone. An endless one has nothing to finish, so it ends as the stop begins.

    504, as ``ServicesUncertain``, and never 503: on this deck 503 means nothing was sent, and
    the services process sends a call the web answered 503 again (``WebCalls.post``). Uvicorn
    cancels a request's task nowhere but at the end of its graceful window.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        started = stream = False
        task = asyncio.current_task()
        assert task is not None
        end = task.cancel

        async def sending(message: dict) -> None:
            nonlocal started, stream
            if message.get("type") == "http.response.start":
                started = True
                kind = dict(message.get("headers") or ()).get(b"content-type", b"")
                if kind.startswith(ENDLESS):
                    stream = True
                    hold(end)
            await send(message)

        try:
            await self.app(scope, receive, sending)
        except asyncio.CancelledError:
            if stream and _held_ended:
                task.uncancel()
                await send({"type": "http.response.body", "body": b""})
                return
            if not started:
                body = json.dumps({"detail": CUT_OFF_TEXT}).encode()
                headers = [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ]
                await send({"type": "http.response.start", "status": 504, "headers": headers})
                await send({"type": "http.response.body", "body": body})
            raise
        finally:
            let_go(end)


class DeliveryShutdownCoordinator:
    """Single owner of the delivery side of web-process shutdown.

    ``signal_shutdown`` closes admission immediately. ``protect`` keeps already-started writes
    alive if their request task is cancelled. ``drain_then_close`` then waits for those writes
    before closing the runtime HTTP channel.  Keeping the phase and in-flight register together
    makes the ordering an invariant of this object instead of a convention shared by callers.
    """

    def __init__(self) -> None:
        self._phase: ShutdownPhase = "running"
        self._in_flight: dict[asyncio.Task, str] = {}
        self._os_shutdown_signalled = False

    @property
    def phase(self) -> ShutdownPhase:
        return self._phase

    def _begin_shutdown(self) -> None:
        if self._phase == "running":
            self._phase = "stopping"

    def signal_shutdown(self) -> None:
        """Record that uvicorn received a process stop signal.

        A real OS-triggered stop is terminal for this process. Explicit lifespan teardown in
        tests can reuse the process afterwards, so that case uses the same ordering without
        setting this terminal bit.
        """
        self._os_shutdown_signalled = True
        self._begin_shutdown()

    def is_shutting_down(self) -> bool:
        """True once a stop has begun, so a new write must be refused rather than started."""
        return self._phase != "running"

    def reset(self) -> None:
        """Forget process-local shutdown state. For tests and re-created apps in-process."""
        self._phase = "running"
        self._os_shutdown_signalled = False
        self._in_flight.clear()

    async def protect(self, delivery_id: str, work: Awaitable[Any]) -> Any:
        """Run one delivery where a cancelled caller cannot leave its ledger row unproven.

        Admission is intentionally decided by the route before it builds ledger state. Once work
        reaches this method it owns a provider write and therefore runs as its own task. The task
        is awaited through a shield, stays registered until it settles, and is what shutdown waits
        for before the runtime channel can close.
        """
        task = asyncio.ensure_future(work)
        self._in_flight[task] = delivery_id
        task.add_done_callback(lambda finished: self._in_flight.pop(finished, None))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                log.error(
                    "shutdown cancelled the caller of context delivery %s; the provider write "
                    "continues and its ledger row will be settled before this process exits",
                    delivery_id,
                )
            raise

    async def drain(self, timeout: float = DELIVERY_DRAIN_TIMEOUT_S) -> None:
        """Wait for protected deliveries and name any that never finish."""
        self._begin_shutdown()
        if self._phase != "closed":
            self._phase = "draining"

        pending = set(self._in_flight)
        if not pending:
            return
        log.info(
            "shutdown: waiting up to %.0fs for %d in-flight context deliver(y/ies)",
            timeout,
            len(pending),
        )
        _done, still_running = await asyncio.wait(pending, timeout=timeout)
        for task in still_running:
            log.error(
                "context delivery %s did not finish before shutdown; its ledger row may be left "
                "uncertain with the provider write unproven. Resolve it by hand with "
                "`agentdeck resolve-context-delivery`",
                self._in_flight.get(task, "unknown"),
            )
            task.cancel()

    async def drain_then_close(
        self,
        close_runtime: Callable[[], Awaitable[Any]],
        *,
        timeout: float = DELIVERY_DRAIN_TIMEOUT_S,
    ) -> None:
        """Finish the web side of delivery shutdown in the only safe order.

        Lifespan teardown can happen without uvicorn's OS-signal path (tests and explicit app
        shutdown do this), so this method also closes admission before draining. The runtime
        closer is invoked only after every protected write has either settled or hit the bounded
        drain timeout.

        A true uvicorn signal leaves the process terminally closed. An explicit lifespan teardown
        has no such process-level signal, so after its runtime client is closed the module-level
        coordinator returns to ``running`` and a later app instance in the same process can admit
        deliveries again.
        """
        self._begin_shutdown()
        await self.drain(timeout=timeout)
        await close_runtime()
        self._phase = "closed" if self._os_shutdown_signalled else "running"


_coordinator = DeliveryShutdownCoordinator()


def signal_shutdown() -> None:
    """Compatibility seam for uvicorn's signal adapter."""
    _coordinator.signal_shutdown()


def is_shutting_down() -> bool:
    """Compatibility seam for delivery admission."""
    return _coordinator.is_shutting_down()


def reset() -> None:
    """Reset process-local coordinator state."""
    global _held_ended
    _held_ended = False
    _held.clear()
    _coordinator.reset()


async def protect(delivery_id: str, work: Awaitable[Any]) -> Any:
    """Protect one already-admitted delivery from caller cancellation."""
    return await _coordinator.protect(delivery_id, work)


async def drain(timeout: float = DELIVERY_DRAIN_TIMEOUT_S) -> None:
    """Compatibility seam for tests and callers that only need the drain step."""
    await _coordinator.drain(timeout=timeout)


async def drain_then_close(
    close_runtime: Callable[[], Awaitable[Any]],
    *,
    timeout: float = DELIVERY_DRAIN_TIMEOUT_S,
) -> None:
    """Drain protected deliveries and then close the runtime client channel."""
    await _coordinator.drain_then_close(close_runtime, timeout=timeout)


def phase() -> ShutdownPhase:
    """Expose the coordinator phase for diagnostics and invariant tests."""
    return _coordinator.phase
