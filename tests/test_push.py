import asyncio
import json

from httpx import ASGITransport, AsyncClient
from pywebpush import WebPushException

from agentdeck import push as push_mod
from agentdeck import shutdown
from agentdeck.app import create_app
from agentdeck.config import AppConfig, HistoryConfig, PushConfig
from agentdeck.db import Db
from agentdeck.push import PushService


def _svc(tmp_path, *, enabled=True, subject="mailto:you@example.com"):
    db = Db(tmp_path / "push.db")
    return PushService(PushConfig(enabled=enabled, subject=subject), db), db


def test_push_generates_and_persists_vapid_keys(tmp_path):
    svc, db = _svc(tmp_path)
    assert not svc.enabled  # no keypair until started
    svc.start()
    assert svc.enabled
    key = svc.public_key
    assert key and len(key) > 80  # base64url uncompressed P-256 point
    assert db.load_vapid_keys() is not None
    # a second service on the same DB reuses the stored keypair
    svc2 = PushService(PushConfig(enabled=True), db)
    svc2.start()
    assert svc2.public_key == key


def test_vapid_key_is_signable(tmp_path):
    # Regression (issue #7): the loaded VAPID key must be usable by pywebpush's
    # signer. Passing a raw PEM *string* to webpush routes through
    # Vapid.from_string and fails ("could not deserialize key data"); we hold a
    # Vapid instance, so it must be able to sign the auth header.
    svc, _ = _svc(tmp_path)
    svc.start()
    assert svc._vapid is not None
    headers = svc._vapid.sign(
        {"sub": "mailto:you@example.com", "aud": "https://push.example", "exp": 9999999999}
    )
    assert headers.get("Authorization")


def test_push_disabled_is_noop(tmp_path):
    svc, db = _svc(tmp_path, enabled=False)
    svc.start()
    assert not svc.enabled
    assert svc.public_key is None
    assert svc.send_to_all("hi") == 0
    assert db.load_vapid_keys() is None  # no keys generated while disabled


def test_push_control_state_survives_restart(tmp_path):
    db_path = tmp_path / "app.db"
    config = AppConfig(
        history=HistoryConfig(db_path=str(db_path)),
        push=PushConfig(enabled=True, subject="mailto:you@example.com"),
    )
    subscription = {
        "endpoint": "https://push.example/persistent",
        "keys": {"p256dh": "k", "auth": "a"},
    }

    first = create_app(config)
    first.state.push.start()
    assert first.state.push.enabled
    public_key = first.state.push.public_key
    assert public_key
    assert first.state.push.subscribe(subscription) is True
    first.state.control_db.close()

    restarted = create_app(config)
    restarted.state.push.start()
    assert restarted.state.push.enabled
    assert restarted.state.push.public_key == public_key
    assert restarted.state.control_db.load_push_subscriptions() == [subscription]
    restarted.state.control_db.close()


def test_subscribe_and_unsubscribe(tmp_path):
    svc, db = _svc(tmp_path)
    svc.start()
    sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "k", "auth": "a"}}
    assert svc.subscribe(sub) is True
    assert db.load_push_subscriptions() == [sub]
    assert svc.subscribe({"endpoint": "x"}) is False  # missing keys
    assert svc.subscribe("nope") is False
    svc.unsubscribe(sub["endpoint"])
    assert db.load_push_subscriptions() == []


def test_send_to_all_prunes_gone_subscriptions(tmp_path, monkeypatch):
    svc, db = _svc(tmp_path)
    svc.start()
    good = {"endpoint": "https://push.example/good", "keys": {"p256dh": "k", "auth": "a"}}
    gone = {"endpoint": "https://push.example/gone", "keys": {"p256dh": "k", "auth": "a"}}
    svc.subscribe(good)
    svc.subscribe(gone)

    calls = []

    class _Resp:
        def __init__(self, code):
            self.status_code = code

    def fake_webpush(*, subscription_info, data, vapid_private_key, vapid_claims, timeout):
        calls.append(subscription_info["endpoint"])
        assert timeout == push_mod.PUSH_TIMEOUT_SECONDS  # a stalled push service cannot hang
        assert json.loads(data) == {
            "title": "New attention", "body": "body", "url": "/chats/x", "tag": "work:w"
        }
        assert vapid_claims["sub"] == "mailto:you@example.com"
        assert vapid_private_key  # the loaded PEM is passed through
        if subscription_info["endpoint"].endswith("gone"):
            raise WebPushException("gone", response=_Resp(410))

    monkeypatch.setattr(push_mod, "webpush", fake_webpush)
    assert svc.has_subscriptions()
    sent = svc.send_to_all("New attention", "body", "/chats/x", "work:w")
    assert sent == 1  # one delivered, one gone
    assert set(calls) == {good["endpoint"], gone["endpoint"]}
    # the 410 endpoint is pruned; the good one remains
    assert [s["endpoint"] for s in db.load_push_subscriptions()] == [good["endpoint"]]

    # A clear push (#3365) names only the tags to close, and none is no push at all.
    payloads = []
    monkeypatch.setattr(push_mod, "webpush", lambda **kw: payloads.append(json.loads(kw["data"])))
    assert svc.clear_all([]) == 0 and payloads == []
    assert svc.clear_all(["work:w", "needs-you"]) == 1
    assert payloads == [{"clear": ["work:w", "needs-you"]}]


def _app(tmp_path, *, enabled, subject=""):
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "app.db")),
        push=PushConfig(enabled=enabled, subject=subject),
    )
    app = create_app(config)
    app.state.push.start()  # lifespan doesn't run under ASGITransport
    app.state.push.seed()
    return app


async def test_push_routes_subscribe_and_unsubscribe(tmp_path, monkeypatch):
    app = _app(tmp_path, enabled=True, subject="mailto:you@example.com")
    monkeypatch.setattr(push_mod, "webpush", lambda **kw: None)
    push = app.state.push
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        pk = await c.get("/push/public-key")
        assert pk.status_code == 200
        assert pk.json()["enabled"] is True and pk.json()["key"]
        sub = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "k", "auth": "a"}}
        r = await c.post("/push/subscribe", json=sub, headers={"origin": "http://test"})
        assert r.status_code == 201
        assert app.state.db.load_push_subscriptions() == [sub]
        # The Work list's clock is told a phone now listens (#3348).
        assert app.state.work_overview._rearm.is_set()
        assert app.state.work_overview._phone_listening()
        u = await c.post(
            "/push/unsubscribe",
            json={"endpoint": sub["endpoint"]},
            headers={"origin": "http://test"},
        )
        assert u.status_code == 204
        assert app.state.db.load_push_subscriptions() == []
        assert not app.state.work_overview._phone_listening()

        # The Android app's poll (#4900); the platform comes from the browser's agent.
        r = await c.post(
            "/push/subscribe",
            json={"endpoint": "https://push.example/p", "keys": {"p256dh": "k", "auth": "a"}},
            headers={"origin": "http://test", **ANDROID_UA},
        )
        assert r.status_code == 201
        await c.post(
            "/push/subscribe",
            json={"endpoint": "https://push.example/d", "keys": {"p256dh": "k", "auth": "a"}},
            headers={"origin": "http://test", **DESKTOP_UA},
        )
        assert app.state.db.load_push_platforms() == {
            "https://push.example/p": "android", "https://push.example/d": "other",
        }
        app.state.work_overview._rearm.clear()
        first = (await c.get("/push/app/poll")).json()
        assert first["entries"] == [] and first["boot"] == push.app.boot
        # The Work list's clock is told a phone now listens.
        assert app.state.work_overview._rearm.is_set()
        held = asyncio.create_task(
            c.get("/push/app/poll", params={"boot": first["boot"], "after": first["cursor"]})
        )
        await asyncio.sleep(0.05)
        assert not held.done()
        sent = asyncio.create_task(asyncio.to_thread(push.send_to_all, "N", "b", "/c", "t"))
        answer = (await held).json()
        assert [e["title"] for e in answer["entries"]] == ["N"]
        assert answer["open"] == ["t"]
        push.app.take(first["boot"], answer["cursor"])  # the app's next poll acknowledges
        assert await sent == 2  # the desktop browser and the app
        # A stopping deck ends a held poll with an empty answer, not a cut-off one (#6625).
        held = asyncio.create_task(
            c.get("/push/app/poll", params={"boot": first["boot"], "after": answer["cursor"]})
        )
        await asyncio.sleep(0.05)
        assert not held.done()
        try:
            shutdown.end_held()
            async with asyncio.timeout(2):
                ended = await held
        finally:
            shutdown.reset()
        assert ended.status_code == 200 and ended.json()["entries"] == []


async def test_push_subscribe_rejected_when_disabled(tmp_path):
    app = _app(tmp_path, enabled=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/push/public-key")).json() == {"enabled": False, "key": None}
        r = await c.post(
            "/push/subscribe",
            json={"endpoint": "x", "keys": {"p256dh": "k", "auth": "a"}},
            headers={"origin": "http://test"},
        )
        assert r.status_code == 503
        # The Android app's poll too (#4900).
        assert (await c.get("/push/app/poll")).status_code == 503


# The Android app's notifications (#4900).

ANDROID_UA = {"user-agent": "Mozilla/5.0 (Linux; Android 15) Chrome/140 Mobile"}
DESKTOP_UA = {"user-agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/140"}


def _subs(svc):
    """An Android browser, a desktop one, and a row from before platforms were stored."""
    for name, platform in (("phone", "android"), ("desk", "other"), ("old", None)):
        svc.subscribe(
            {"endpoint": f"https://push.example/{name}", "keys": {"p256dh": "k", "auth": "a"}},
            platform,
        )


def _record(monkeypatch):
    pushed = []
    monkeypatch.setattr(
        push_mod,
        "webpush",
        lambda **kw: pushed.append((kw["subscription_info"]["endpoint"].rsplit("/", 1)[1],
                                    json.loads(kw["data"]))),
    )
    return pushed


def test_the_app_closes_nothing_until_the_old_version_has_sent_its_last(tmp_path):
    """#6659: during an update the old version may show a note after the new one started. The
    app cancels every note a poll's list leaves out, so there is no list before it is known."""
    svc, db = _svc(tmp_path)
    svc.start()
    db.save_needs_you_showing({"work:late": {"w"}})  # the old version's last one
    assert svc.app.take(None, None).as_json()["open"] is None
    svc.seed()
    assert svc.app.take(None, None).as_json()["open"] == ["work:late"]


def test_no_app_polling_pushes_every_browser_at_once(tmp_path, monkeypatch):
    svc, db = _svc(tmp_path)
    svc.start()
    svc.seed()
    _subs(svc)
    pushed = _record(monkeypatch)
    assert db.load_push_platforms() == {
        "https://push.example/phone": "android",
        "https://push.example/desk": "other",
        "https://push.example/old": None,
    }
    assert svc.send_to_all("Needs you", "b", "/chats/x", "work:w") == 3
    assert sorted(name for name, _ in pushed) == ["desk", "old", "phone"]
    # An app that starts afterwards is not handed what the browsers took.
    first = svc.app.take(None, None)
    assert first.started_listening and first.entries == [] and first.open_tags == ["work:w"]
    assert svc.app.take(first.boot, 0).entries == []
    # A note no device took is not open: it is not listed to the app forever.
    for sub in db.load_push_subscriptions():
        svc.unsubscribe(sub["endpoint"])
    svc.app._last_poll = None
    assert svc.send_to_all("Nobody", "b", "/chats/y", "work:y") == 0
    assert svc.app.take(None, None).open_tags == ["work:w"]


def test_app_takes_the_note_and_android_browsers_get_none(tmp_path, monkeypatch):
    import threading

    svc, _db = _svc(tmp_path)
    svc.start()
    svc.seed()
    _subs(svc)
    pushed = _record(monkeypatch)
    first = svc.app.take(None, None)
    assert svc.has_subscriptions()
    result = []
    sender = threading.Thread(
        target=lambda: result.append(svc.send_to_all("Needs you", "b", "/chats/x", "work:w"))
    )
    sender.start()
    import time

    deadline = time.monotonic() + 5
    while not svc.app.take(first.boot, first.cursor).entries and time.monotonic() < deadline:
        time.sleep(0.001)
    answer = svc.app.take(first.boot, first.cursor)
    assert answer.entries == [
        {"id": answer.cursor, "title": "Needs you", "body": "b", "url": "/chats/x",
         "tag": "work:w"}
    ]
    # Asking for what comes after it acknowledges it.
    assert svc.app.take(first.boot, answer.cursor).entries == []
    sender.join(5)
    assert result == [3]  # desk, old, and the app
    assert sorted(name for name, _ in pushed) == ["desk", "old"]
    # The clear goes to the app and the other browsers; the Android browser, which
    # never showed it, hears nothing (a push that closes nothing can make it notify).
    pushed.clear()
    assert svc.clear_all(["work:w"]) == 2
    assert sorted(name for name, _ in pushed) == ["desk", "old"]
    cleared = svc.app.take(first.boot, answer.cursor)
    assert cleared.entries == [{"id": cleared.cursor, "clear": ["work:w"]}]
    assert cleared.open_tags == []


def test_a_row_that_turns_out_android_still_hears_its_clear(tmp_path, monkeypatch):
    """A row from before platforms were stored showed a note; it tells the deck it runs
    on Android before the note's clear, which must still reach it, and it alone."""
    svc, _db = _svc(tmp_path)
    svc.start()
    _subs(svc)
    pushed = _record(monkeypatch)
    svc.app.take(None, None)  # an app is listening: Android browsers are held back
    entry_ids = []
    real_wait = svc.app.wait_for_app
    svc.app.wait_for_app = lambda entry, timeout=None: entry_ids.append(entry.id) or True
    assert svc.send_to_all("Needs you", "b", "/chats/x", "work:w") == 3
    svc.app.wait_for_app = real_wait
    assert sorted(name for name, _ in pushed) == ["desk", "old"]
    svc.subscribe(
        {"endpoint": "https://push.example/old", "keys": {"p256dh": "k", "auth": "a"}},
        "android",
    )
    pushed.clear()
    assert svc.clear_all(["work:w", "work:other"]) == 2
    assert sorted(pushed) == [
        ("desk", {"clear": ["work:w", "work:other"]}),
        ("old", {"clear": ["work:w"]}),
    ]
    # Told once: a later clear of the same tag does not go to it again.
    pushed.clear()
    svc.clear_all(["work:w"])
    assert [name for name, _ in pushed] == ["desk"]


def test_unacknowledged_note_falls_back_to_android_browsers(tmp_path, monkeypatch):
    from agentdeck import push_app

    monkeypatch.setattr(push_app, "ACK_SECONDS", 0.01)
    svc, _db = _svc(tmp_path)
    svc.start()
    _subs(svc)
    pushed = _record(monkeypatch)
    first = svc.app.take(None, None)  # the app polled, then went silent
    assert svc.send_to_all("Needs you", "b", "/chats/x", "work:w") == 3
    assert sorted(name for name, _ in pushed) == ["desk", "old", "phone"]
    # An app that did not answer counts as gone: the next note does not wait for it.
    assert not svc.app.listening()
    # Back late, the app is not handed what the Android browser showed...
    assert svc.app.take(first.boot, first.cursor).entries == []
    # ...and the browser that showed it hears of its clear.
    pushed.clear()
    svc.clear_all(["work:w"])
    assert sorted(name for name, _ in pushed) == ["desk", "old", "phone"]


def test_a_new_app_still_gets_a_note_waiting_for_one(tmp_path):
    from agentdeck.push_app import AppRelay

    relay = AppRelay()
    old = relay.take(None, None)
    entry = relay.add_note({"title": "t", "url": "/c"})
    assert entry.state == "waiting"
    # The app restarted before it took the note: its first poll's cursor stops short.
    fresh = relay.take(None, None)
    assert fresh.cursor == old.cursor
    assert [e["id"] for e in relay.take(fresh.boot, fresh.cursor).entries] == [entry.id]


def test_app_stops_listening_after_silence(tmp_path):
    from agentdeck.push_app import AppRelay

    now = [0.0]
    relay = AppRelay(clock=lambda: now[0])
    assert not relay.listening()
    assert relay.take(None, None).started_listening
    now[0] = 69.0
    assert relay.listening()
    assert not relay.take(relay.boot, 0).started_listening
    now[0] = 69.0 + 71.0
    assert not relay.listening()
    assert relay.add_note({"title": "t"}).state == "web"
