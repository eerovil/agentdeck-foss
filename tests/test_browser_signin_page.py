"""The deck's sign-in page for the shared agent browser (`web/routes_browser.py`, #5942)."""

from __future__ import annotations

import json
import time

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agentdeck.web import routes_browser as rb


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_BROWSER_DIR", str(tmp_path))
    return tmp_path


def _client(monkeypatch):
    app = FastAPI()
    app.include_router(rb.router)
    monkeypatch.setattr(rb, "get_templates", lambda request: _Templates())
    return TestClient(app)


class _Templates:
    def TemplateResponse(self, request, name, context):  # noqa: N802 - Starlette's name
        from fastapi.responses import HTMLResponse

        return HTMLResponse(
            json.dumps({"login": bool(context["login"]), "until": context["until"]})
        )


def test_nothing_is_driven_without_open_sign_in_time(state, monkeypatch):
    client = _client(monkeypatch)
    (state / "browser.json").write_text(json.dumps({"pid": 1, "port": 9}))
    assert client.post("/browser/input", json={"kind": "key", "key": "Enter"}).status_code == 409
    assert client.get("/browser/stream").status_code == 409
    (state / "login.json").write_text(json.dumps({"owner": "k", "until": time.time() - 1}))
    assert client.post("/browser/input", json={"kind": "key", "key": "Enter"}).status_code == 409
    assert client.get("/browser").json() == {"login": False, "until": ""}


def test_done_ends_the_sign_in_time(state, monkeypatch):
    client = _client(monkeypatch)
    (state / "login.json").write_text(json.dumps({"owner": "k", "until": time.time() + 60}))
    assert client.get("/browser").json()["login"] is True
    assert client.post("/browser/done").status_code == 200
    assert not (state / "login.json").exists()
    assert client.post("/browser/done").status_code == 200  # twice is harmless


def test_taps_are_fractions_of_the_tab_and_keys_a_fixed_list():
    events = rb.input_events({"kind": "click", "x": 0.5, "y": 2}, 1000, 800)
    assert [p["type"] for _, p in events] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert (events[1][1]["x"], events[1][1]["y"]) == (500, 800)  # clamped into the tab
    ((method, wheel),) = rb.input_events({"kind": "scroll", "dy": -3, "x": 0, "y": 0}, 1000, 800)
    assert wheel["deltaY"] < 0
    assert rb.input_events({"kind": "text", "text": "pw"}, 1, 1) == [
        ("Input.insertText", {"text": "pw"})
    ]
    enter = rb.input_events({"kind": "key", "key": "Enter"}, 1, 1)
    assert enter[0][1]["text"] == "\r" and enter[1][1]["type"] == "keyUp"
    for bad in (
        {"kind": "key", "key": "F12"},
        {"kind": "text", "text": ""},
        {"kind": "click", "x": "a", "y": 1},
        {"kind": "eval"},
    ):
        with pytest.raises(HTTPException) as refused:
            rb.input_events(bad, 1, 1)
        assert refused.value.status_code == 422


def test_a_new_tab_wins_then_the_remembered_one(state):
    tabs = [{"id": "a"}, {"id": "b"}, {"id": "popup"}]
    assert rb.pick_target(tabs, known={"a", "b"}) == {"id": "popup"}
    (state / "tab.json").write_text(json.dumps({"target": "b"}))
    assert rb.pick_target(tabs, known={"a", "b", "popup"}) == {"id": "b"}
    assert rb.pick_target(tabs) == {"id": "b"}
    (state / "tab.json").write_text(json.dumps({"target": "closed"}))
    assert rb.pick_target(tabs) == {"id": "a"}
    assert rb.pick_target([]) is None


def test_a_watched_tab_refuses_passkeys_at_once_instead_of_freezing():
    """Headless Chromium has no passkey dialog: without an empty test authenticator,
    Google's passkey prompt froze the owner's sign-in (#5942)."""
    import asyncio

    class _Cdp:
        def __init__(self, fail=False):
            self.calls, self.fail = [], fail

        async def call(self, method, params=None):
            self.calls.append(method)
            if self.fail:
                raise HTTPException(502, "browser: no such method")
            return {}

    cdp = _Cdp()
    asyncio.run(rb._refuse_passkeys(cdp))
    assert cdp.calls == ["WebAuthn.enable", "WebAuthn.addVirtualAuthenticator"]
    old = _Cdp(fail=True)
    asyncio.run(rb._refuse_passkeys(old))  # an older Chromium: the picture still works
    assert old.calls == ["WebAuthn.enable"]
