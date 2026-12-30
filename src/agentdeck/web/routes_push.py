"""Web Push subscription endpoints (issue #7).

The client fetches the VAPID application-server key, subscribes via
``PushManager``, and POSTs the resulting subscription here. The send path and
Deckhand trigger live elsewhere; these routes only manage the subscription set.
"""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .. import shutdown
from .deps import require_access
from .routes_actions import _require_same_origin

router = APIRouter(dependencies=[Depends(require_access)])


def _push(request: Request):
    return request.app.state.push


def _phone_changed(request: Request) -> None:
    """The Work list's clock follows whether a phone listens (#3348): tell it at once."""
    service = getattr(request.app.state, "work_overview", None)
    if service is not None:
        service.phone_changed()


def _platform(request: Request) -> str:
    """Where the subscribing browser runs (#4900): the Android app stands in for an
    Android browser. Read from the request, so the page and the service worker, which
    both post the subscription, agree."""
    agent = request.headers.get("user-agent") or ""
    return "android" if "Android" in agent else "other"


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid JSON body") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="invalid JSON body")
    return body


@router.get("/push/public-key")
async def public_key(request: Request) -> JSONResponse:
    """The VAPID application-server key the client subscribes with (null when
    push is disabled or no keypair is available)."""
    push = _push(request)
    return JSONResponse({"enabled": push.enabled, "key": push.public_key})


@router.post("/push/subscribe")
async def subscribe(request: Request) -> Response:
    _require_same_origin(request)
    push = _push(request)
    if not push.enabled:
        raise HTTPException(status_code=503, detail="push notifications are disabled")
    if not push.subscribe(await _json_body(request), _platform(request)):
        raise HTTPException(status_code=422, detail="invalid subscription")
    _phone_changed(request)
    return Response(status_code=201)


@router.post("/push/unsubscribe")
async def unsubscribe(request: Request) -> Response:
    _require_same_origin(request)
    endpoint = (await _json_body(request)).get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        raise HTTPException(status_code=422, detail="endpoint required")
    _push(request).unsubscribe(endpoint)
    _phone_changed(request)
    return Response(status_code=204)


APP_POLL_SECONDS = 50.0  # how long one poll is held when there is nothing new


@router.get("/push/app/poll")
async def app_poll(request: Request, boot: str = "", after: int | None = None) -> JSONResponse:
    """The Android app's notifications (#4900): the notes and clears after ``after``,
    held up to ``APP_POLL_SECONDS`` until there is one. Asking for what comes after a note
    acknowledges it. The app polls only while it can show a notification."""
    push = _push(request)
    if not push.enabled:
        raise HTTPException(status_code=503, detail="push notifications are disabled")
    relay = push.app
    loop = asyncio.get_running_loop()
    deadline = time.monotonic() + APP_POLL_SECONDS
    first = True
    while True:
        event = asyncio.Event()
        waiter = (loop, event)
        answer = relay.take(boot or None, after, waiter)
        if first and answer.started_listening:
            _phone_changed(request)
        first = False
        reset = answer.boot != boot or after is None or answer.cursor < after
        if answer.entries or reset:
            relay.drop_waiter(waiter)
            return JSONResponse(answer.as_json())
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0:
                return JSONResponse(answer.as_json())
            shutdown.hold(event.set)
            await asyncio.wait_for(event.wait(), remaining)
            if shutdown.held_ended():
                return JSONResponse(answer.as_json())
        except TimeoutError:
            return JSONResponse(answer.as_json())
        finally:
            shutdown.let_go(event.set)
            relay.drop_waiter(waiter)
