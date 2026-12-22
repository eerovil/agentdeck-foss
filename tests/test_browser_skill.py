"""The shared logged-in browser skill (`skills/browser/browser.py`, #5942).

These test the parts that decide who may drive the browser, which refs are still good,
what is logged and how Chromium is started. Driving a real Chromium was checked by hand
(see the pull request); it needs a desktop and the network.
"""

from __future__ import annotations

import importlib.util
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
