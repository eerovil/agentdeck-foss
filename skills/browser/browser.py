#!/usr/bin/env -S python3 -P
"""One shared, logged-in Chromium on this host for any AgentDeck chat (#5942).

Agents drive one headless Chromium profile: read the page as text, click, type, press
keys, take screenshots. No site is coded here: the chat reads `snapshot` and decides.
When a site needs the owner's own sign-in, `login` opens 30 minutes of sign-in time
and the owner signs in on the deck's `/browser` page, which shows the tab live and passes
their taps and typing to it (`agentdeck/web/routes_browser.py`).

    browser.py --owner <session key> login [url]     # the owner signs in on <deck>/browser
    browser.py --owner <key> goto https://dashboard.example.com/   # then prints a snapshot
    browser.py --owner <key> snapshot                # page text, screenshot, controls [s1a2.7]
    browser.py --owner <key> click s1a2.7
    browser.py --owner <key> type s1a2.3 "text" [--enter]
    browser.py --owner <key> press [s1a2.3] Enter
    browser.py --owner <key> select s1a2.5 "Option"
    browser.py --owner <key> scroll [down|up]
    browser.py --owner <key> back | reload | tabs | tab <n> | screenshot [--full]
    browser.py --owner <key> eval "<js expression>"  # result as JSON
    browser.py --owner <key> release | stop
    browser.py status

Rules it keeps (the design comment on #5942):
- One command at a time (a file lock for the whole command) and one chat at a time (a
  lease, 10 minutes, renewed by each command; another chat gets `busy` at once).
- Chromium is started as a plain process with a local DevTools port and no automation
  flags, so sign-in pages treat it as a normal browser; each command connects, acts and
  disconnects.
- The deck page drives the browser only during that sign-in time (`login.json`,
  until it runs out or the owner presses Done); that chat's lease lasts as long.
- Clicks, typing and key presses are never retried.
- Every request the page sends that can change data (anything but GET, HEAD, OPTIONS)
  during a command is printed and logged, method and address only, never bodies,
  query strings or cookies. Typed text and cookies are never printed.

Exit codes: 0 done, 1 error, 2 busy, 4 refused.
"""

# ruff: noqa: E501 -- the page scripts are JavaScript kept on one line each

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

STATE_DIR = Path(
    os.environ.get("AGENTDECK_BROWSER_DIR", Path.home() / ".local/share/agentdeck-browser")
)
SHOT_DIR = Path(os.environ.get("AGENTDECK_BROWSER_SHOTS", "/var/tmp/agentdeck-browser"))
LOGIN_URL = "https://accounts.google.com/"

LEASE_S = 600
LOCK_WAIT_S = 30
IDLE_S = 3600
START_S = 30
LOGIN_S = 1800
NAV_TIMEOUT_MS = 30000
ACTION_TIMEOUT_MS = 10000
SETTLE_MS = 5000
READ_METHODS = {"GET", "HEAD", "OPTIONS"}

EXIT_ERROR, EXIT_BUSY, EXIT_REFUSED = 1, 2, 4


class Stop(Exception):
    """End the command with a message and an exit code."""

    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- state files


def _path(name: str) -> Path:
    return STATE_DIR / name


def read_json(name: str, default=None):
    try:
        return json.loads(_path(name).read_text())
    except (FileNotFoundError, ValueError):
        return default


def write_json(name: str, data) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = _path(name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _path(name))


def remove(name: str) -> None:
    try:
        _path(name).unlink()
    except FileNotFoundError:
        pass


@contextmanager
def command_lock(wait_s: float = LOCK_WAIT_S, blocking: bool = True):
    """Hold the one lock for the whole command. Close-on-exec, so a started Chromium
    never keeps it."""
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(_path("lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not blocking or time.monotonic() >= deadline:
                    raise Stop("busy: another browser command is running", EXIT_BUSY) from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)


def touch_activity(now: float | None = None) -> None:
    write_json("activity", {"at": time.time() if now is None else now})


def idle_expired(now: float | None = None) -> bool:
    now = time.time() if now is None else now
    last = (read_json("activity") or {}).get("at", 0)
    lease = read_json("lease")
    login = read_json("login.json")
    return (
        now - last > IDLE_S
        and not (lease and lease["expires"] > now)
        and not (login and login["until"] > now)
    )


# --------------------------------------------------------------------------- lease


def take_lease(owner: str, now: float | None = None, ttl: float = LEASE_S) -> str:
    """Take or renew the lease (under the command lock) and return its token. A new
    lease gets a new token, which makes every older ref stale."""
    now = time.time() if now is None else now
    lease = read_json("lease")
    if lease and lease["expires"] > now:
        if lease["owner"] != owner:
            until = time.strftime("%H:%M:%S", time.localtime(lease["expires"]))
            raise Stop(f"busy: the browser is used by {lease['owner']} until {until}", EXIT_BUSY)
        token = lease["token"]
    else:
        token = secrets.token_hex(8)
        remove("refs.json")
    expires = max(now + ttl, lease["expires"] if lease and lease["owner"] == owner else 0)
    write_json("lease", {"owner": owner, "token": token, "expires": expires})
    return token


def release_lease(owner: str) -> bool:
    lease = read_json("lease")
    if lease and lease["owner"] == owner:
        remove("lease")
        remove("refs.json")
        remove("login.json")
        return True
    return False


# --------------------------------------------------------------------------- Chromium


def chrome_path() -> str:
    explicit = os.environ.get("AGENTDECK_BROWSER_CHROME")
    if explicit:
        return explicit
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        return p.chromium.executable_path


def chrome_version(chrome: str) -> str:
    out = subprocess.run([chrome, "--version"], capture_output=True, text=True, timeout=20).stdout
    m = re.search(r"(\d+)\.\d+\.\d+\.\d+", out)
    return m.group(1) if m else ""


def headless_user_agent(major: str) -> str:
    """The user agent of the same Chromium with a window. Headless Chromium says
    `HeadlessChrome`, and Google's sign-in refused it with "This browser or app may
    not be secure"; with this one it was accepted (both tried on 2026-12-20)."""
    return (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major or '140'}.0.0.0 Safari/537.36"
    )


def chrome_argv(chrome: str, port: int, url: str, major: str = "") -> list[str]:
    """Chromium as a plain browser: no --enable-automation and no Playwright launcher,
    so Google's sign-in does not take it for a robot. Cookies stay in a plain store in
    the profile (mode 700), not a desktop keyring a worker shell may not reach."""
    argv = [
        chrome,
        f"--user-data-dir={STATE_DIR / 'profile'}",
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--password-store=basic",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "--window-size=1400,1000",
    ]
    argv += ["--headless=new", f"--user-agent={headless_user_agent(major)}"]
    return argv + [url]


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie child of a finished command is not a browser
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except (OSError, IndexError):
        return True


def port_answers(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def live_browser() -> dict | None:
    st = read_json("browser.json")
    if st and pid_alive(st["pid"]) and port_answers(st["port"]):
        return st
    if st and pid_alive(st["pid"]):
        kill_group(st["pid"])
    remove("browser.json")
    return None


def kill_group(pid: int, wait_s: float = 10) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline and pid_alive(pid):
            time.sleep(0.2)
        if not pid_alive(pid):
            return


def start_browser(url: str = "about:blank") -> dict:
    (STATE_DIR / "profile").mkdir(parents=True, exist_ok=True, mode=0o700)
    port = free_port()
    chrome = chrome_path()
    log = os.open(_path("chrome.log"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        proc = subprocess.Popen(
            chrome_argv(chrome, port, url, chrome_version(chrome)),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        os.close(log)
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise Stop(
                f"Chromium exited at start (code {proc.returncode}); see {_path('chrome.log')}"
            )
        if port_answers(port):
            st = {"pid": proc.pid, "port": port, "started": time.time()}
            write_json("browser.json", st)
            remove("tab.json")
            drop_restored_tabs(port)
            spawn_watcher(proc.pid)
            return st
        time.sleep(0.3)
    kill_group(proc.pid)
    raise Stop(f"Chromium did not answer in {START_S} s; see {_path('chrome.log')}")


def drop_restored_tabs(port: int) -> None:
    """Chromium reopens the last run's tabs even after a clean exit (seen 2026-12-20);
    keep only the tab this start opened, the newest one."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=5000)
            pages = browser.contexts[0].pages if browser.contexts else []
            for page in pages[:-1]:
                page.close()
            browser.close()
    except Exception:
        pass


def close_gracefully(port: int) -> None:
    """Ask Chromium to quit like a person closing it, so it saves cookies and the next
    start restores no old tabs; a kill is only the fallback."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=5000)
            browser.new_browser_cdp_session().send("Browser.close")
    except Exception:
        pass


def stop_browser() -> bool:
    st = read_json("browser.json")
    remove("browser.json")
    if st and pid_alive(st["pid"]):
        close_gracefully(st["port"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and pid_alive(st["pid"]):
            time.sleep(0.2)
        kill_group(st["pid"])
        return True
    return False


def spawn_watcher(pid: int) -> None:
    subprocess.Popen(
        [sys.executable, "-P", os.path.abspath(__file__), "_watch", str(pid)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def watch(pid: int) -> int:
    """Stop Chromium after IDLE_S with no command, no lease and no open sign-in, never
    while a command holds the lock."""
    while True:
        time.sleep(60)
        st = read_json("browser.json")
        if not st or st["pid"] != pid or not pid_alive(pid):
            return 0
        if not idle_expired():
            continue
        try:
            with command_lock(blocking=False):
                if idle_expired():
                    stop_browser()
                    return 0
        except Stop:
            continue


def ensure_browser() -> dict:
    return live_browser() or start_browser()


# --------------------------------------------------------------------------- pages

IDENT_JS = """(e) => {
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
  const tag = e.tagName.toLowerCase();
  const role = e.getAttribute('role') || (tag === 'a' ? 'link' : tag === 'input' ? ('input:' + (e.type || 'text')) : tag);
  let name = e.getAttribute('aria-label');
  if (!name && e.getAttribute('aria-labelledby')) {
    name = e.getAttribute('aria-labelledby').split(/\\s+/).map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
  }
  const typed = tag === 'input' || tag === 'textarea' || tag === 'select' || e.isContentEditable;
  if (!name && e.labels && e.labels.length) name = Array.from(e.labels).map(l => l.innerText).join(' ');
  if (!name && !typed) name = e.innerText;
  if (!name) name = e.getAttribute('placeholder') || e.getAttribute('title') || e.getAttribute('name') || '';
  return {role, name: clean(name)};
}"""

# Controls, plus plain elements a page made clickable with a pointer cursor (the
# outermost one, holding no visible control of its own).
SNAPSHOT_JS = """([snap, ident]) => {
  const identify = eval(ident);
  const SEL = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=radio],[role=switch],[role=combobox],[role=textbox],[role=option],[contenteditable=""],[contenteditable=true]';
  document.querySelectorAll('[data-ab-ref]').forEach(e => e.removeAttribute('data-ab-ref'));
  const pointer = e => getComputedStyle(e).cursor === 'pointer';
  const visible = e => {
    const r = e.getBoundingClientRect(), st = getComputedStyle(e);
    return !!(r.width && r.height) && st.visibility !== 'hidden' && st.display !== 'none';
  };
  const body = document.body;
  const elements = body ? Array.from(body.querySelectorAll('*')) : [];
  const cardSet = new Set(), passed = new Set();
  for (const e of elements) {
    if (e.matches(SEL) || e.closest(SEL) || !pointer(e)) continue;
    let inCard = false;
    for (let a = e.parentElement; a && a !== body; a = a.parentElement) if (cardSet.has(a)) { inCard = true; break; }
    if (inCard) continue;
    const p = e.parentElement;
    if (p && pointer(p) && !passed.has(p)) continue;
    if (!visible(e) || Array.from(e.querySelectorAll(SEL)).some(visible)) { passed.add(e); continue; }
    cardSet.add(e);
  }
  const out = [];
  let n = 0;
  for (const e of elements.filter(e => e.matches(SEL) || cardSet.has(e))) {
    if (!visible(e)) continue;
    const ref = snap + '.' + (++n);
    e.setAttribute('data-ab-ref', ref);
    out.push(Object.assign({ref}, identify(e)));
  }
  return out;
}"""


def ref_map_check(ref: str, url: str, token: str) -> dict:
    """The stored identity of `ref`, or Stop when it is not from the newest snapshot of
    this page under this lease."""
    refs = read_json("refs.json")
    if not refs or not ref.startswith(refs["snap"] + "."):
        raise Stop(f"stale ref {ref}: take a new snapshot", EXIT_REFUSED)
    if refs["token"] != token:
        raise Stop(f"stale ref {ref}: taken under another lease; take a new snapshot", EXIT_REFUSED)
    if refs["url"] != url:
        raise Stop(f"stale ref {ref}: the page changed to {url}; take a new snapshot", EXIT_REFUSED)
    if ref not in refs["refs"]:
        raise Stop(f"unknown ref {ref}", EXIT_REFUSED)
    return refs["refs"][ref]


def resolve_ref(page, ref: str, token: str):
    """The element tagged `ref` at snapshot time, still with the same role and name; an
    element re-rendered or reused for other content is refused, never guessed."""
    want = ref_map_check(ref, page.url, token)
    loc = page.locator(f'[data-ab-ref="{ref}"]')
    if loc.count() != 1:
        raise Stop(
            f"stale ref {ref}: the element is gone or re-rendered; take a new snapshot",
            EXIT_REFUSED,
        )
    now = loc.evaluate(f"e => ({IDENT_JS})(e)")
    if now != {"role": want["role"], "name": want["name"]}:
        raise Stop(
            f'stale ref {ref}: it was {want["role"]} "{want["name"]}", now '
            f'{now["role"]} "{now["name"]}"; take a new snapshot',
            EXIT_REFUSED,
        )
    return loc


def settle(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except Exception:
        pass


def take_snapshot(page, token: str, max_chars: int) -> str:
    settle(page)
    snap = "s" + secrets.token_hex(2)
    items = page.evaluate(SNAPSHOT_JS, [snap, IDENT_JS])
    write_json(
        "refs.json",
        {
            "snap": snap,
            "url": page.url,
            "token": token,
            "refs": {i["ref"]: {"role": i["role"], "name": i["name"]} for i in items},
        },
    )
    try:
        tree = page.locator("body").aria_snapshot(timeout=10000)
    except Exception as e:
        tree = f"(no page text: {type(e).__name__})"
    if len(tree) > max_chars:
        tree = (
            tree[:max_chars] + f"\n… ({len(tree) - max_chars} more characters; --max to see more)"
        )
    lines = [
        f"url: {page.url}",
        f"title: {page.title()}",
        f"screenshot: {screenshot(page, snap)}",
        "",
        "page:",
        tree,
        "",
        f"controls (snapshot {snap}):",
    ]
    lines += [f'[{i["ref"]}] {i["role"]} "{i["name"]}"' for i in items]
    return "\n".join(lines)


def screenshot(page, name: str, full: bool = False) -> str:
    SHOT_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    shot = SHOT_DIR / f"{name}.png"
    try:
        page.screenshot(path=str(shot), full_page=full, timeout=ACTION_TIMEOUT_MS)
    except Exception as e:
        return f"(no screenshot: {type(e).__name__})"
    return str(shot)


def bare_url(url: str) -> str:
    """Scheme, host and path only: a query string or fragment can carry a token."""
    u = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, "", ""))


class WriteLog:
    """Collect the requests a command's pages send that can change data."""

    def __init__(self):
        self.sent: list[str] = []

    def on_request(self, req) -> None:
        if req.method.upper() not in READ_METHODS:
            self.sent.append(f"{req.method.upper()} {bare_url(req.url)}")

    def record(self, owner: str, command: str) -> list[str]:
        if not self.sent:
            return []
        STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(_path("writes.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with os.fdopen(fd, "a") as f:
            for line in self.sent:
                f.write(f"{stamp}\t{owner}\t{command}\t{line}\n")
        return [f"the page sent (may change data): {line}" for line in self.sent]


def target_id(ctx, page) -> str:
    cdp = ctx.new_cdp_session(page)
    try:
        return cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
    finally:
        cdp.detach()


def current_page(ctx):
    pages = ctx.pages
    if not pages:
        return ctx.new_page()
    want = (read_json("tab.json") or {}).get("target")
    if want:
        for page in pages:
            if target_id(ctx, page) == want:
                return page
    return pages[-1]


def remember_page(ctx, page) -> None:
    write_json("tab.json", {"target": target_id(ctx, page)})


# --------------------------------------------------------------------------- commands

ACTIONS = {"click", "type", "press", "select", "scroll", "back", "reload", "goto"}


def run_command(args, token: str, st: dict) -> list[str]:
    from playwright.sync_api import sync_playwright

    out: list[str] = []
    writes = WriteLog()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(
            f"http://127.0.0.1:{st['port']}", timeout=NAV_TIMEOUT_MS
        )
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        ctx.on("request", writes.on_request)
        page = current_page(ctx)
        page.set_default_timeout(ACTION_TIMEOUT_MS)
        before = set(ctx.pages)
        cmd = args.command
        if cmd in {"goto", "login"}:
            url = (
                args.url
                if "://" in args.url or args.url.startswith(("about:", "data:"))
                else "https://" + args.url
            )
            page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        elif cmd == "click":
            resolve_ref(page, args.ref, token).click()
        elif cmd == "type":
            loc = resolve_ref(page, args.ref, token)
            loc.fill(args.text)
            if args.enter:
                loc.press("Enter")
        elif cmd == "press":
            if args.ref:
                resolve_ref(page, args.ref, token).press(args.key)
            else:
                page.keyboard.press(args.key)
        elif cmd == "select":
            resolve_ref(page, args.ref, token).select_option(label=args.value)
        elif cmd == "scroll":
            page.mouse.wheel(0, -800 if args.direction == "up" else 800)
        elif cmd == "back":
            page.go_back(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        elif cmd == "reload":
            page.reload(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        elif cmd == "tabs":
            for i, pg in enumerate(ctx.pages):
                mark = "*" if pg == page else " "
                out.append(f"{mark}[{i}] {pg.title()[:80]} — {bare_url(pg.url)}")
        elif cmd == "tab":
            if not 0 <= args.index < len(ctx.pages):
                raise Stop(f"no tab {args.index}; see `tabs`", EXIT_REFUSED)
            page = ctx.pages[args.index]
            page.bring_to_front()
        elif cmd == "screenshot":
            out.append(f"screenshot: {screenshot(page, 'shot-' + secrets.token_hex(2), args.full)}")
        elif cmd == "eval":
            value = page.evaluate(args.js)
            text = json.dumps(value, ensure_ascii=False, default=str)
            if len(text) > args.max:
                text = text[: args.max] + f"… ({len(text) - args.max} more characters)"
            out.append(text)
        if cmd in ACTIONS or cmd == "login":
            settle(page)
        new = [pg for pg in ctx.pages if pg not in before]
        if new:  # a click opened a tab: follow it
            page = new[-1]
            out.append(f"opened a new tab: {bare_url(page.url)}")
        remember_page(ctx, page)
        if cmd in ACTIONS or cmd in {"snapshot", "tab"}:
            out.append(take_snapshot(page, token, args.max))
        out = writes.record(args.owner, cmd) + out
        browser.close()  # over CDP this disconnects; Chromium keeps running
    return out


def cmd_login(args, token: str) -> list[str]:
    """Open sign-in time: the deck's /browser page may show and drive the tab until
    LOGIN_S passes or the owner presses Done."""
    until = time.time() + LOGIN_S
    take_lease(args.owner, ttl=LOGIN_S)
    write_json("login.json", {"owner": args.owner, "until": until})
    args.url = args.url or LOGIN_URL
    out = run_command(args, token, ensure_browser())
    return [
        f"Sign-in is open until {time.strftime('%H:%M', time.localtime(until))}. Ask the owner "
        "to open the deck's /browser page (the deck's own address plus /browser), sign in "
        "there and press Done, then tell you. End your turn while you wait.",
        *out,
    ]


def status() -> str:
    st = live_browser()
    lease = read_json("lease")
    now = time.time()
    lines = [f"browser: running (pid {st['pid']})" if st else "browser: not running"]
    login = read_json("login.json")
    if login and login["until"] > now:
        lines.append(f"sign-in open for {login['owner']} for {int(login['until'] - now)} s")
    if lease and lease["expires"] > now:
        lines.append(f"lease: {lease['owner']} for {int(lease['expires'] - now)} s")
    else:
        lines.append("lease: free")
    return "\n".join(lines)


def parse_args(argv: list[str]):
    ap = argparse.ArgumentParser(prog="browser.py", description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--owner",
        default=os.environ.get("AGENTDECK_SESSION_KEY"),
        help="your chat's session key (the lease holder)",
    )
    ap.add_argument("--max", type=int, default=12000, help="page text characters to print")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("release")
    sub.add_parser("stop")
    sub.add_parser("snapshot")
    sub.add_parser("back")
    sub.add_parser("reload")
    sub.add_parser("tabs")
    sp = sub.add_parser("login")
    sp.add_argument("url", nargs="?")
    sp = sub.add_parser("goto")
    sp.add_argument("url")
    sp = sub.add_parser("click")
    sp.add_argument("ref")
    sp = sub.add_parser("type")
    sp.add_argument("ref")
    sp.add_argument("text")
    sp.add_argument("--enter", action="store_true", help="press Enter after typing")
    sp = sub.add_parser("press")
    sp.add_argument("first")
    sp.add_argument("key", nargs="?")
    sp = sub.add_parser("select")
    sp.add_argument("ref")
    sp.add_argument("value")
    sp = sub.add_parser("scroll")
    sp.add_argument("direction", nargs="?", choices=["down", "up"], default="down")
    sp = sub.add_parser("tab")
    sp.add_argument("index", type=int)
    sp = sub.add_parser("screenshot")
    sp.add_argument("--full", action="store_true", help="the whole page, not just the view")
    sp = sub.add_parser("eval")
    sp.add_argument("js")
    sp = sub.add_parser("_watch")
    sp.add_argument("pid", type=int)
    args = ap.parse_args(argv)
    if args.command == "press":  # `press Enter` or `press <ref> Enter`
        args.ref, args.key = (args.first, args.key) if args.key else (None, args.first)
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "_watch":
            return watch(args.pid)
        if args.command == "status":
            print(status())
            return 0
        if not args.owner:
            raise Stop("--owner <your session key> is required", EXIT_REFUSED)
        with command_lock():
            if args.command == "release":
                print("released" if release_lease(args.owner) else "you held no lease")
                return 0
            token = take_lease(args.owner)
            touch_activity()
            if args.command == "stop":
                print("stopped" if stop_browser() else "the browser was not running")
                release_lease(args.owner)
                return 0
            if args.command == "login":
                print("\n".join(cmd_login(args, token)))
                return 0
            st = ensure_browser()
            print("\n".join(run_command(args, token, st)))
            touch_activity()
            return 0
    except Stop as e:
        print(str(e), file=sys.stderr)
        return e.code
    except Exception as e:  # a Playwright timeout or a page error: never retried
        print(
            f"error: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}",
            file=sys.stderr,
        )
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
