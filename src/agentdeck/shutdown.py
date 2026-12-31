"""What the web process says and ends as it stops (#4738, #6625).

Uvicorn gives requests a few seconds and then cancels them. A request cut off so is told that its
answer was lost, and one that never ends by itself is ended at once.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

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


def reset() -> None:
    """Forget that the process was stopping. For tests, which stop many servers in one."""
    global _held_ended
    _held_ended = False
    _held.clear()
