"""The shared logged-in browser skill (`skills/browser/browser.py`, #5942).

These test the parts that decide who may drive the browser, which refs are still good,
what is logged and how Chromium is started, and that a real Chromium started by the skill
refuses passkeys. The rest of driving one was checked by hand (see the pull request).
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "browser" / "browser.py"


@pytest.fixture
def b(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("browser_skill", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(mod, "SHOT_DIR", tmp_path / "shots")
    return mod


def test_lease_is_one_chat_at_a_time_and_expires(b):
    token = b.take_lease("chat-a", now=1000)
    assert b.take_lease("chat-a", now=1100) == token  # renewed, same token
    with pytest.raises(b.Stop) as busy:
        b.take_lease("chat-b", now=1200)
    assert busy.value.code == b.EXIT_BUSY
    # Expired: another chat takes it with a new token, so chat-a's refs go stale.
    b.write_json("refs.json", {"snap": "s1", "url": "u", "token": token, "refs": {}})
    other = b.take_lease("chat-b", now=1100 + b.LEASE_S + 1)
    assert other != token
    assert b.read_json("refs.json") is None
    assert not b.release_lease("chat-a")
    assert b.release_lease("chat-b")
    assert b.read_json("lease") is None


def test_ref_is_refused_from_an_old_snapshot_page_or_lease(b):
    b.write_json(
        "refs.json",
        {
            "snap": "s1",
            "url": "https://x/",
            "token": "t",
            "refs": {"s1.1": {"role": "button", "name": "Save"}},
        },
    )
    assert b.ref_map_check("s1.1", "https://x/", "t") == {"role": "button", "name": "Save"}
    for ref, url, token in (
        ("s0.1", "https://x/", "t"),
        ("s1.1", "https://y/", "t"),
        ("s1.1", "https://x/", "other"),
        ("s1.9", "https://x/", "t"),
    ):
        with pytest.raises(b.Stop) as refused:
            b.ref_map_check(ref, url, token)
        assert refused.value.code == b.EXIT_REFUSED


class _Req:
    def __init__(self, method, url):
        self.method, self.url = method, url


def test_write_log_keeps_only_changing_requests_without_query(b):
    log = b.WriteLog()
    for method, url in (
        ("GET", "https://a/x"),
        ("HEAD", "https://a/x"),
        ("options", "https://a/x"),
        ("post", "https://a/save?token=secret#frag"),
        ("DELETE", "https://a/item/1"),
    ):
        log.on_request(_Req(method, url))
    lines = log.record("chat-a", "click")
    assert lines == [
        "the page sent (may change data): POST https://a/save",
        "the page sent (may change data): DELETE https://a/item/1",
    ]
    logged = (b.STATE_DIR / "writes.log").read_text()
    assert "secret" not in logged and "chat-a\tclick\tPOST https://a/save" in logged
    assert (b.STATE_DIR / "writes.log").stat().st_mode & 0o777 == 0o600
    assert b.WriteLog().record("chat-a", "goto") == []


def test_chromium_starts_as_a_plain_browser_google_accepts(b):
    argv = b.chrome_argv("/c", 9222, "https://accounts.google.com/", "140")
    assert "--password-store=basic" in argv
    assert f"--user-data-dir={b.STATE_DIR / 'profile'}" in argv
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert not any("automation" in a for a in argv)
    assert "--headless=new" in argv
    ua = next(a for a in argv if a.startswith("--user-agent="))
    assert "Headless" not in ua and "Chrome/140." in ua
    assert argv[-1] == "https://accounts.google.com/"


def test_sign_in_time_holds_the_lease_and_the_browser(b):
    b.take_lease("chat-a", now=0, ttl=b.LOGIN_S)
    b.write_json("login.json", {"owner": "chat-a", "until": b.LOGIN_S})
    # A command of the same chat keeps the longer sign-in lease, not 10 minutes.
    b.take_lease("chat-a", now=60)
    assert b.read_json("lease")["expires"] == b.LOGIN_S
    # Releasing ends the sign-in time too: the deck page drives nothing after it.
    b.write_json("lease", {"owner": "chat-a", "token": "t", "expires": 1})
    assert b.release_lease("chat-a")
    assert b.read_json("login.json") is None


def test_idle_needs_no_command_and_no_lease(b):
    b.touch_activity(now=0)
    assert b.idle_expired(now=b.IDLE_S + 1)
    assert not b.idle_expired(now=b.IDLE_S - 1)
    b.take_lease("chat-a", now=b.IDLE_S)
    assert not b.idle_expired(now=b.IDLE_S + 1)


def test_bare_url_drops_query_and_fragment(b):
    assert b.bare_url("https://h.example/p/a?x=1#y") == "https://h.example/p/a"


def test_press_takes_a_key_with_or_without_a_ref(b):
    args = b.parse_args(["--owner", "k", "press", "Enter"])
    assert (args.ref, args.key) == (None, "Enter")
    args = b.parse_args(["--owner", "k", "press", "s1.2", "Tab"])
    assert (args.ref, args.key) == ("s1.2", "Tab")


def test_a_command_without_an_owner_is_refused(b, monkeypatch, capsys):
    monkeypatch.delenv("AGENTDECK_SESSION_KEY", raising=False)
    assert b.main(["snapshot"]) == b.EXIT_REFUSED
    assert "--owner" in capsys.readouterr().err
    assert b.main(["status"]) == 0
    assert "not running" in capsys.readouterr().out


def _run_with_limit(b, limit_s, *argv):
    """The script as an agent runs it, with its 90 seconds shortened to ``limit_s``."""
    code = (
        "import runpy, signal, sys\n"
        "limit, script, *argv = sys.argv[1:]\n"
        "signal.alarm = lambda s: signal.setitimer(signal.ITIMER_REAL, s / 90 * float(limit))\n"
        "sys.argv = [script, *argv]\n"
        "runpy.run_path(script, run_name='__main__')\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code, str(limit_s), str(SCRIPT), "--owner", "chat-a", *argv],
        env={
            **os.environ,
            "AGENTDECK_BROWSER_DIR": str(b.STATE_DIR),
            "AGENTDECK_BROWSER_SHOTS": str(b.SHOT_DIR),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_a_command_ends_at_the_limit_whatever_it_waits_for(b):
    with b.command_lock():
        run = _run_with_limit(b, 0.2, "goto", "https://x.example/")
        out, err = run.communicate(timeout=20)
    assert run.returncode == b.EXIT_ERROR
    assert "cut off" in err and "the goto was not started" in err


def test_a_failure_says_what_became_of_the_action(b):
    doing = b.Doing("chat-a", "click")
    assert doing.told() == ["the click was not started"]
    doing.began = True
    doing.writes.on_request(_Req("POST", "https://a/save?token=secret"))
    sent, told = doing.told()
    assert sent == "the page sent (may change data): POST https://a/save"
    assert "may have gone through" in told
    doing.acted = True
    assert ["was done" in line for line in doing.told()] == [True]
    assert b.Doing("chat-a", "snapshot").told() == []


def test_stop_waits_for_no_command_but_respects_another_chats_lease(b, monkeypatch):
    b.take_lease("chat-a")
    # A command that does not end with its browser.
    code = "import fcntl, os, sys, time\nf = open(sys.argv[1], 'w')\nfcntl.flock(f, 2)\n"
    code += "f.write(str(os.getpid()))\nf.flush()\nprint(1, flush=True)\ntime.sleep(60)"
    argv = [sys.executable, "-c", code, str(b.STATE_DIR / "lock")]
    with subprocess.Popen(argv, stdout=subprocess.PIPE) as stuck:
        stuck.stdout.readline()
        monkeypatch.setattr(b.end_command, "__defaults__", (0,))
        assert b.main(["--owner", "chat-b", "stop"]) == b.EXIT_BUSY
        assert stuck.poll() is None
        assert b.main(["--owner", "chat-a", "stop"]) == 0
        assert stuck.wait(5) == -signal.SIGALRM
    assert b.lock_holder() is None and b.read_json("lease") is None


def test_a_sign_in_opens_only_after_its_page_did(b, monkeypatch):
    b.write_json("login.json", {"id": "old", "owner": "chat-a", "until": time.time() + 60})
    monkeypatch.setattr(b, "ensure_browser", dict)
    result = {}

    def run_command(args, token, st):
        assert b.read_json("login.json") is None  # nor an earlier sign-in meanwhile
        return result["does"]()

    monkeypatch.setattr(b, "run_command", run_command)
    login = ["--owner", "chat-a", "login", "https://x.example/in?token=secret"]

    def fails():
        raise TimeoutError

    for does in (fails, lambda: b.release_lease("chat-a") and []):  # no page, or a `stop`
        result["does"] = does
        assert b.main(login) != 0
        assert b.read_json("login.json") is None
    result["does"] = list
    assert b.main(login) == 0
    opened = b.read_json("login.json")
    assert opened["url"] == "https://x.example/in" and opened["id"] != "old"
    assert b.read_json("lease")["expires"] == opened["until"] > time.time() + b.LOGIN_S - 5


@pytest.fixture
def slow_browser(b, monkeypatch):
    """A live process on record as the browser, whose port answers when told to."""
    proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
    b.write_json("browser.json", {"pid": proc.pid, "port": 1})
    monkeypatch.setattr(b.time, "sleep", lambda s: None)
    yield proc
    proc.kill()
    proc.wait()


def test_a_browser_that_answers_late_is_kept(b, monkeypatch, slow_browser):
    answers = iter([False, False, False, True])
    monkeypatch.setattr(b, "port_answers", lambda port: next(answers))
    assert b.live_browser()["pid"] == slow_browser.pid
    assert slow_browser.poll() is None


def test_a_browser_that_never_answers_is_replaced_but_not_by_status(b, monkeypatch, slow_browser):
    monkeypatch.setattr(b, "port_answers", lambda port: False)
    monkeypatch.setattr(b, "ANSWER_S", 0)
    assert "not answering" in b.status()
    assert slow_browser.poll() is None
    assert b.live_browser() is None
    assert slow_browser.wait(5) and b.read_json("browser.json") is None


def test_stop_keeps_the_browser_on_record_until_it_is_dead(b, monkeypatch, slow_browser):
    seen = []

    def close(port):
        seen.append(b.read_json("browser.json")["pid"])
        slow_browser.kill()

    monkeypatch.setattr(b, "close_gracefully", close)
    assert b.stop_browser()
    assert seen == [slow_browser.pid] and b.read_json("browser.json") is None
    # A browser started since is not forgotten with the old one.
    b.write_json("browser.json", {"pid": 7, "port": 1})
    b.forget_browser(slow_browser.pid)
    assert b.read_json("browser.json")["pid"] == 7


FREEZES = b"""<title>calm</title>
<button onclick="setTimeout(() => { while (true) {} }, 50)">Freeze</button>"""


@pytest.mark.browser
def test_a_page_that_freezes_costs_one_command_and_stop_frees_the_browser(b, monkeypatch):
    """#6745: the click never came back, every later command failed, and `stop` was refused."""

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(FREEZES)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    here = f"http://127.0.0.1:{server.server_port}/"

    def click():
        out, err = _run_with_limit(b, 60, "goto", here).communicate(timeout=70)
        assert "calm" in out, err
        assert "screenshot" not in out
        return re.search(r"\[(s\w+\.1)\]", out).group(1)

    try:
        frozen = _run_with_limit(b, 8, "click", click())
        _out, err = frozen.communicate(timeout=30)
        assert frozen.returncode == b.EXIT_ERROR
        assert "cut off" in err and "do not" in err and "`stop`" in err
        with b.command_lock(wait_s=0):  # the lock went with it
            pass
        assert not b.SHOT_DIR.exists()

        assert b.main(["--owner", "chat-a", "stop"]) == 0
        stuck = _run_with_limit(b, 60, "click", click())
        time.sleep(3)
        assert b.lock_holder() == stuck.pid
        assert stuck.poll() is None
        assert b.main(["--owner", "chat-a", "stop"]) == 0
        assert stuck.wait(15) == b.EXIT_ERROR
        assert b.read_json("browser.json") is None
    finally:
        b.stop_browser()
        server.shutdown()
        server.server_close()


ASKS_FOR_A_PASSKEY = b"""<title>asks</title><script>
window.asked = {get: 'waiting', create: 'waiting'};
const publicKey = {
  challenge: new Uint8Array(32), rp: {name: 'x'}, timeout: 300000,
  user: {id: new Uint8Array(8), name: 'x', displayName: 'x'},
  pubKeyCredParams: [{type: 'public-key', alg: -7}],
};
for (const kind of ['get', 'create']) {
  navigator.credentials[kind]({publicKey}).catch(e => {
    asked[kind] = e.name;
    parent.postMessage(asked, '*');
  });
}
</script>"""


@pytest.mark.browser
def test_a_passkey_request_fails_at_once_in_every_tab_with_nobody_watching(
    b, monkeypatch, tmp_path
):
    """#6485: the page asked before the owner watched it, or after, and froze for good. The
    profile also holds a password manager that takes over passkeys, as the 1Password that
    Google sync installed did; this one never answers."""
    rival = tmp_path / "rival"
    rival.mkdir()
    script = {"matches": ["<all_urls>"], "js": ["r.js"], "run_at": "document_start"}
    manifest = {"manifest_version": 3, "name": "Rival", "version": "1"}
    manifest["content_scripts"] = [{**script, "world": "MAIN", "all_frames": True}]
    (rival / "manifest.json").write_text(json.dumps(manifest))
    (rival / "r.js").write_text(
        "navigator.credentials.get = navigator.credentials.create = () => new Promise(() => {});"
    )
    argv = b.chrome_argv
    monkeypatch.setattr(
        b,
        "chrome_argv",
        lambda *args: [
            f"{a},{rival}" if a.startswith("--load-extension=") else a for a in argv(*args)
        ],
    )

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(ASKS_FOR_A_PASSKEY)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    here = f"http://localhost:{server.server_port}/"
    elsewhere = f"http://other.localhost:{server.server_port}/"
    monkeypatch.setattr(b, "spawn_watcher", lambda pid: None)
    refused = {"get": "NotAllowedError", "create": "NotAllowedError"}
    try:
        st = b.start_browser(here)

        def run(*argv):
            return b.run_command(b.parse_args(["--owner", "k", *argv]), "t", st)

        def read(js):
            return json.loads(run("eval", js)[-1])

        assert read("asked") == refused  # the first page, before any command connected
        run("reload")
        assert read("asked") == refused
        run("goto", elsewhere)
        assert read("asked") == refused
        in_frame = f"""new Promise(done => {{
          addEventListener('message', e => e.data.create !== 'waiting' && done(e.data));
          const frame = document.createElement('iframe');
          frame.allow = 'publickey-credentials-get *; publickey-credentials-create *';
          frame.src = '{here}';
          document.body.append(frame);
          setTimeout(() => done('waiting'), 5000);
        }})"""
        assert read(in_frame) == refused
        assert read("typeof PublicKeyCredential") == "undefined"
        # Only passkeys are refused: a saved-password request still gets the browser's answer.
        assert read("navigator.credentials.get({password: true, mediation: 'silent'})") is None
        run("eval", f"void window.open('{here}?popup')")
        tabs = {}
        for index in ("0", "1"):
            run("tab", index)
            search, asked = read("[location.search, asked]")
            tabs[search] = asked
        assert tabs == {"": refused, "?popup": refused}
    finally:
        b.stop_browser()
        server.shutdown()
        server.server_close()
