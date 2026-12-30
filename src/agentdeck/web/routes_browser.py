"""The sign-in page of the shared agent browser (`skills/browser/`, #5942).

Agents drive one headless Chromium on this host through `browser.py`. When a site needs
the owner's own sign-in (Google asks for 2FA and refuses robots), a chat runs
`browser.py login <url>`, which opens a sign-in window of 30 minutes, and sends the owner
here: `/browser` shows the browser's tab live (CDP screencast as an MJPEG stream) and
passes the owner's taps, scrolls, typing and keys to it. Done closes the window and wakes
the chat that asked (#6745).

Everything here works only while that sign-in window is open (`login.json` in the
browser's state folder, until its time runs out or the owner presses Done): the deck has
no login of its own, and the browser holds the owner's accounts. A press counts only from
this page itself, and only for the sign-in the page was opened for.

The state folder's layout is `browser.py`'s: `browser.json` (pid, port), `login.json`
(id, owner, until, url), `lease` (owner, token, expires) and `tab.json` (the CDP target the
agent and this page show). `state.lock` guards changes to the sign-in and the lease.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import itertools
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from ..scheduled_messages import ScheduledMessage
from .deps import get_state, get_templates, require_access, resolve_chat_key
from .routes_actions import _require_same_origin

log = logging.getLogger(__name__)

router = APIRouter()

KEYS = {"Enter": 13, "Backspace": 8, "Tab": 9, "Escape": 27, "ArrowDown": 40, "ArrowUp": 38}
TEXT_MAX = 1000
BOUNDARY = "frame"
DONE_LEASE_S = 600


def state_dir() -> Path:
    return Path(
        os.environ.get("AGENTDECK_BROWSER_DIR", Path.home() / ".local/share/agentdeck-browser")
    )


def _read(name: str) -> dict | None:
    try:
        data = json.loads((state_dir() / name).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(name: str, data: dict) -> None:
    path = state_dir() / name
    tmp = path.with_suffix(".web.tmp")
    tmp.write_text(json.dumps(data))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@contextmanager
def _state_lock():
    """`browser.py`'s own lock around a change to the lease and sign-in files."""
    fd = os.open(state_dir() / "state.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _login(login_id: str) -> dict | None:
    """The sign-in the page was opened for, also when its time has run out."""
    login = _read("login.json")
    return login if login and login.get("id", "") == login_id else None


def login_open(login_id: str | None = None) -> dict | None:
    """The open sign-in window, or None; with an id, only that one."""
    login = _read("login.json") if login_id is None else _login(login_id)
    if login and float(login.get("until", 0)) > time.time():
        return login
    return None


def _port(login_id: str) -> int:
    if not login_open(login_id):
        raise HTTPException(409, "this sign-in is over: reload the page")
    st = _read("browser.json")
    if not st or not isinstance(st.get("port"), int):
        raise HTTPException(409, "the browser is not running")
    return st["port"]


async def page_targets(port: int) -> list[dict]:
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"http://127.0.0.1:{port}/json/list")
    except httpx.HTTPError:
        raise HTTPException(502, "the browser does not answer") from None
    return [t for t in resp.json() if t.get("type") == "page"]


def pick_target(targets: list[dict], known: set[str] | None = None) -> dict | None:
    """A tab that opened since the last look (a sign-in popup) wins; else the tab the
    agent and this page last showed (`tab.json`); else the first."""
    if not targets:
        return None
    if known is not None:
        new = [t for t in targets if t["id"] not in known]
        if new:
            return new[0]
    want = (_read("tab.json") or {}).get("target")
    for t in targets:
        if t["id"] == want:
            return t
    return targets[0]


class Cdp:
    """One DevTools connection to a tab: numbered calls; events that arrive while a call
    waits are kept for the reader (an unacknowledged screencast frame stops the stream)."""

    def __init__(self, ws):
        self.ws = ws
        self.ids = itertools.count(1)
        self.events: list[dict] = []

    async def call(self, method: str, params: dict | None = None) -> dict:
        mid = next(self.ids)
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise HTTPException(502, f"browser: {msg['error'].get('message')}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    async def next_event(self, wait_s: float) -> dict:
        if self.events:
            return self.events.pop(0)
        try:
            return json.loads(await asyncio.wait_for(self.ws.recv(), wait_s))
        except TimeoutError:
            return {}


def _connect(target: dict):
    from websockets.asyncio.client import connect

    return connect(target["webSocketDebuggerUrl"], max_size=None, open_timeout=5)


@router.get("/browser", response_class=HTMLResponse, dependencies=[Depends(require_access)])
async def browser_page(request: Request):
    login = login_open()
    chat = _asking_chat(request, login) if login else None
    resp = get_templates(request).TemplateResponse(
        request,
        "browser.html",
        {
            "login": login,
            "until": time.strftime("%H:%M", time.localtime(login["until"])) if login else "",
            "chat": chat,
        },
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def _frames(port: int, login_id: str):
    """MJPEG frames of the shown tab, following it to a new tab, until the sign-in
    time ends or the viewer goes away. Each frame is followed by the next boundary at
    once: a browser shows a part only when the boundary after it arrives, and a still
    page sends no second frame."""
    yield f"--{BOUNDARY}\r\n".encode()
    known = {t["id"] for t in await page_targets(port)}
    while login_open(login_id):
        target = pick_target(await page_targets(port), known)
        if target is None:
            await asyncio.sleep(1)
            continue
        _write("tab.json", {"target": target["id"]})
        known = {t["id"] for t in await page_targets(port)}
        async with _connect(target) as ws:
            cdp = Cdp(ws)
            await cdp.call("Page.bringToFront")
            await cdp.call(
                "Page.startScreencast", {"format": "jpeg", "quality": 70, "everyNthFrame": 1}
            )
            checked = time.monotonic()
            while login_open(login_id):
                msg = await cdp.next_event(2)
                if msg.get("method") == "Page.screencastFrame":
                    params = msg["params"]
                    await ws.send(
                        json.dumps(
                            {
                                "id": next(cdp.ids),
                                "method": "Page.screencastFrameAck",
                                "params": {"sessionId": params["sessionId"]},
                            }
                        )
                    )
                    jpeg = base64.b64decode(params["data"])
                    yield (
                        (
                            f"Content-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n"
                        ).encode()
                        + jpeg
                        + f"\r\n--{BOUNDARY}\r\n".encode()
                    )
                if time.monotonic() - checked > 2:  # a tab opened or closed: follow it
                    checked = time.monotonic()
                    ids = {t["id"] for t in await page_targets(port)}
                    if ids - known or target["id"] not in ids:
                        break


@router.get("/browser/stream", dependencies=[Depends(require_access)])
async def browser_stream(login: str = ""):
    port = _port(login)
    return StreamingResponse(
        _frames(port, login),
        media_type=f"multipart/x-mixed-replace; boundary={BOUNDARY}",
        # The deck's gzip layer holds a stream's bytes until its buffer fills, so a still
        # page's one frame never reached the phone; a set encoding makes it pass it by.
        headers={"Cache-Control": "no-store", "Content-Encoding": "identity"},
    )


def input_events(body: dict, width: float, height: float) -> list[tuple[str, dict]]:
    """The DevTools calls for one tap, scroll, text or key from the page. Taps and
    scrolls come as fractions of the picture, so any screen size maps to the tab."""
    kind = body.get("kind")
    if kind in {"click", "scroll"}:
        try:
            x = min(max(float(body["x"]), 0.0), 1.0) * width
            y = min(max(float(body["y"]), 0.0), 1.0) * height
        except (KeyError, TypeError, ValueError):
            raise HTTPException(422, "x and y must be numbers") from None
        if kind == "scroll":
            dy = 600 if body.get("dy", 1) >= 0 else -600
            return [
                (
                    "Input.dispatchMouseEvent",
                    {"type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": dy},
                )
            ]
        base = {"x": x, "y": y, "button": "left", "clickCount": 1}
        return [
            ("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}),
            ("Input.dispatchMouseEvent", {"type": "mousePressed", **base}),
            ("Input.dispatchMouseEvent", {"type": "mouseReleased", **base}),
        ]
    if kind == "text":
        text = str(body.get("text", ""))
        if not text or len(text) > TEXT_MAX:
            raise HTTPException(422, f"text must be 1 to {TEXT_MAX} characters")
        return [("Input.insertText", {"text": text})]
    if kind == "key":
        key = body.get("key")
        if key not in KEYS:
            raise HTTPException(422, f"key must be one of {', '.join(KEYS)}")
        code = KEYS[key]
        down = {"type": "keyDown", "key": key, "code": key, "windowsVirtualKeyCode": code}
        if key == "Enter":
            down["text"] = "\r"
        return [
            ("Input.dispatchKeyEvent", down),
            (
                "Input.dispatchKeyEvent",
                {"type": "keyUp", "key": key, "code": key, "windowsVirtualKeyCode": code},
            ),
        ]
    raise HTTPException(422, "kind must be click, scroll, text or key")


@router.post("/browser/input", dependencies=[Depends(require_access)])
async def browser_input(request: Request):
    """One input to the shown tab. Never retried: a lost tap is tapped again by hand.
    What is typed is never logged."""
    _require_same_origin(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "a JSON body is required") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "a JSON object is required")
    port = _port(str(body.get("login", "")))
    target = pick_target(await page_targets(port))
    if target is None:
        raise HTTPException(409, "the browser has no tab")
    try:
        async with _connect(target) as ws:
            cdp = Cdp(ws)
            view = (await cdp.call("Page.getLayoutMetrics"))["cssVisualViewport"]
            _port(str(body.get("login", "")))  # not ended while the browser answered
            for method, params in input_events(body, view["clientWidth"], view["clientHeight"]):
                await cdp.call(method, params)
    except TimeoutError:
        raise HTTPException(504, "the page did not answer; look before you press again") from None
    return JSONResponse({"ok": True})


def _asking_chat(request: Request, login: dict) -> dict | None:
    """The chat that opened the sign-in, or None when the deck does not know it: the key is
    what the agent typed."""
    try:
        key, session = resolve_chat_key(request, str(login.get("owner", "")))
    except HTTPException:
        return None
    state = get_state(request)
    return {
        "id": state.chat_identity_key(key),
        "title": session.display_title if session else key,
        "href": state.chat_path_for_session(key),
    }


def _wake_chat(request: Request, login: dict) -> bool:
    """Tell the asking chat once: the message's id is the sign-in's, so a second press finds
    the first one's message."""
    chat = _asking_chat(request, login)
    if chat is None or not login.get("id"):
        return False
    now = datetime.now(UTC)
    text = (
        "AgentDeck: the owner pressed Done on the browser sign-in you opened for "
        f"{login.get('url') or 'a site'}. The browser is yours for ten minutes from that "
        "press. Take a snapshot to see whether the sign-in worked, and carry on."
    )
    stored = request.app.state.scheduled_messages.schedule(
        ScheduledMessage(
            id=f"browser-done:{login['id']}",
            chat_id=chat["id"],
            text=text,
            due_at=now,
            created_at=now,
        )
    )
    return stored is not None


def _close_login(login_id: str) -> None:
    """End the sign-in, and give its chat ten minutes from now if the browser is still its."""
    with _state_lock():
        login = _login(login_id)
        if login is None:
            return
        (state_dir() / "login.json").unlink(missing_ok=True)
        lease = _read("lease")
        if lease and lease.get("owner") == login.get("owner"):
            _write("lease", {**lease, "expires": time.time() + DONE_LEASE_S})


@router.post("/browser/done", dependencies=[Depends(require_access)])
async def browser_done(request: Request, login: str = ""):
    """The owner has signed in: wake the chat that asked and close its sign-in window, so
    this page drives nothing until the next `login`. A press after the time ran out counts
    too. The message comes first: after a crash between the two, a new press finds it."""
    _require_same_origin(request)
    asked = _login(login)
    if asked is None:
        raise HTTPException(409, "this sign-in is over: reload the page")
    try:
        told = _wake_chat(request, asked)
    except Exception:  # noqa: BLE001 - the sign-in must close, and the page says it was not told
        log.warning("The chat of a browser sign-in was not told", exc_info=True)
        told = False
    await asyncio.to_thread(_close_login, login)
    return JSONResponse({"ok": True, "told": told})
