"""What a chat's page and the deck do when a send, a draft, the stream or a question meets a
change of account, a lost answer or an answer given elsewhere (#6688)."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import async_playwright
from playwright.async_api import expect
from test_chat_working_leg import QUIET_KEY, WORKING_KEY, _chat_app, _client

from agentdeck.models import Capability, InjectResult, TranscriptEvent
from agentdeck.web import routes_sse

STATIC = Path(__file__).parents[1] / "src/agentdeck/web/static"


def _moved_chat(tmp_path):
    """A chat of two parts and a switch that makes the other part the one at work."""
    app, _chat = _chat_app(tmp_path)
    state = app.state.app_state
    delivered = []

    async def start(account, session, provider, message, images=None, **kwargs):
        delivered.append((session.key, message, kwargs.get("action_id")))
        return InjectResult(True)

    app.state.injector.start = start

    def move():
        one, two = state.sessions[WORKING_KEY], state.sessions[QUIET_KEY]
        for part, other in ((one, two), (two, one)):
            state.update_session(
                replace(part, status=other.status, last_activity=other.last_activity)
            )
        assert state.chat_current_session_key(WORKING_KEY) == QUIET_KEY

    return app, delivered, move


async def test_a_send_tried_again_after_a_move_is_not_delivered_twice(tmp_path):
    """S1: each account has its own record of what arrived, so the part first handed the
    message is the only one that may take it again. A new press is a new message."""
    app, delivered, move = _moved_chat(tmp_path)
    async with _client(app) as client:

        async def send(action):
            return await client.post(
                f"/sessions/{WORKING_KEY}/inject",
                data={"message": "once"},
                headers={"origin": "http://test", "x-agentdeck-action-id": action},
            )

        assert (await send("press-one-0001")).status_code == 202
        # On the same account a resend goes on, and that account's record tells it apart.
        assert (await send("press-one-0001")).status_code == 202
        move()
        late = await send("press-one-0001")
        assert late.status_code == 504 and "It was not sent again" in late.text
        assert (await send("press-two-0002")).status_code == 202
    assert [key for key, *_ in delivered] == [WORKING_KEY, WORKING_KEY, QUIET_KEY]


async def test_a_send_the_deck_cannot_record_is_refused(tmp_path, monkeypatch):
    app, delivered, _move = _moved_chat(tmp_path)
    monkeypatch.setattr(app.state.budget_db, "claim_page_send", lambda *_: None)
    async with _client(app) as client:
        answer = await client.post(
            f"/sessions/{WORKING_KEY}/inject",
            data={"message": "once"},
            headers={"origin": "http://test", "x-agentdeck-action-id": "press-one-0001"},
        )
    assert answer.status_code == 409 and delivered == []


@pytest.mark.parametrize("uncertain, status", [(True, 504), (False, 409)])
async def test_a_mid_turn_message_that_may_have_arrived_is_no_refusal(tmp_path, uncertain, status):
    """S3: only a certain "no" lets the page give the text back under a new id."""
    app, _delivered, _move = _moved_chat(tmp_path)
    state = app.state.app_state
    session = state.sessions[WORKING_KEY]
    state.update_session(replace(session, capabilities=session.capabilities | {Capability.STEER}))

    async def deliver_now(*_args, **_kwargs):
        return SimpleNamespace(result=InjectResult(False, "no word", write_uncertain=uncertain))

    app.state.injector.deliver_now = deliver_now
    async with _client(app) as client:
        answer = await client.post(
            f"/sessions/{WORKING_KEY}/steer",
            data={"message": "now"},
            headers={"origin": "http://test"},
        )
    assert (answer.status_code, answer.json()["detail"]) == (status, "no word")


async def test_unsent_text_is_kept_under_the_chats_first_part(tmp_path):
    """S2: the same name before and after the chat moves to another account."""
    app, _delivered, move = _moved_chat(tmp_path)
    path = f'data-draft-path="/sessions/{WORKING_KEY}/inject"'
    async with _client(app) as client:
        assert path in (await client.get(f"/sessions/{WORKING_KEY}")).text
        move()
        after = (await client.get(f"/sessions/{QUIET_KEY}")).text
        target = (await client.get(f"/sessions/{QUIET_KEY}/composer-target")).json()
    assert path in after and f'hx-post="/sessions/{QUIET_KEY}/inject"' in after
    assert target["draft_key"] == f"agentdeck:message-draft:/sessions/{WORKING_KEY}/inject"


async def test_a_reader_away_while_the_chat_went_back_gets_the_rest_of_both_parts(
    tmp_path, monkeypatch
):
    """S4: what they missed of the part they were on, then the part the chat went back to."""
    app, _delivered, _move = _moved_chat(tmp_path)
    held = {
        WORKING_KEY: ["one", "two", "after the return"],
        QUIET_KEY: ["seen", "missed on the second"],
    }

    async def cursor(_account, session):
        return 0, len(held[session.key])

    async def read(_account, session, after_seq=0, **_):
        return [
            TranscriptEvent(seq=n, role="assistant", text=text)
            for n, text in enumerate(held[session.key], 1)
            if n > after_seq
        ]

    monkeypatch.setitem(
        routes_sse.PROVIDERS,
        "claude_code",
        SimpleNamespace(transcript_cursor=cursor, read_transcript=read),
    )
    caught = await routes_sse._catch_up_to_leg(
        SimpleNamespace(app=app, url_for=lambda *a, **k: ""),
        chat_keys=(WORKING_KEY, QUIET_KEY),
        from_leg=1,
        from_seq=1,
        to_leg=0,
    )
    places = [
        caught.html.index(text)
        for text in ("missed on the second", "leg-switch", "after the return")
    ]
    assert places == sorted(places)
    assert ">seen<" not in caught.html
    assert caught.seq == 3


async def _page(playwright, html, scripts, answers=()):
    """A bare page with the deck's own scripts; ``answers`` are the send's, in turn."""
    browser = await playwright.chromium.launch()
    page = await browser.new_page()
    left, sent = list(answers), []

    async def serve(route):
        if route.request.url.endswith("/screen"):
            await route.fulfill(status=200, content_type="text/html", body=html)
        elif route.request.url.endswith(("/inject", "/interaction")):
            sent.append(route.request.headers.get("x-agentdeck-action-id"))
            status, body = left.pop(0)
            kind = "application/json" if body.startswith("{") else "text/html"
            await route.fulfill(status=status, content_type=kind, body=body)
        else:
            await route.fulfill(status=404)

    await page.route("http://agentdeck.test/**", serve)
    await page.goto("http://agentdeck.test/screen")
    for name in scripts:
        await page.add_script_tag(content=(STATIC / name).read_text())
    return browser, page, sent


def _why(text):
    return json.dumps({"detail": text})


@pytest.mark.browser
@pytest.mark.parametrize(
    "answers, state",
    [
        ([(500, "Internal Server Error")], "Delivery unknown"),
        ([(504, _why("It may have arrived before the move."))], "before the move"),
        ([(502, "Bad Gateway"), (409, _why("no such turn"))], "The retry was not accepted"),
        ([(409, _why("the chat is busy"))], None),
    ],
)
async def test_only_a_refusal_gives_the_text_back(answers, state):
    """S3: after a server error, or a refusal that follows a lost answer, the message may have
    arrived: it is kept as unknown with its first id, and is not sent again by itself."""
    form = """<div class="transcript"></div>
      <form data-clear-on-send data-agentdeck-action="send" hx-post="/sessions/test/inject">
        <textarea name="message">only once</textarea><button type="submit">Send</button>
      </form>"""
    scripts = ("htmx.min.js", "action_timing.js", "interaction_feedback.js")
    async with async_playwright() as playwright:
        browser, page, sent = await _page(playwright, form, scripts, [*answers, (200, "ok")])
        await page.locator("button", has_text="Send").click()
        if state is None:
            await expect(page.locator("textarea")).to_have_value("only once")
            await expect(page.locator(".send-retry")).to_have_count(0)
        else:
            row = page.locator(".optimistic-message")
            await expect(row).to_contain_text(state)
            await expect(page.locator(".message-state")).to_have_text("Delivery unknown")
            await expect(page.locator(".send-retry")).to_be_visible()
            await page.wait_for_timeout(1200)
            assert len(sent) == len(answers)
            await page.locator(".send-retry").click()
            await expect(page.locator(".message-state")).to_have_text("Accepted")
            assert len(set(sent)) == 1
        await browser.close()


@pytest.mark.browser
async def test_a_part_sent_again_adds_only_lines_the_page_has_not():
    """S4: under a line that says the chat went back, what the page shows already is left out;
    an ordinary push, even of a line with an old number, is added as it is."""
    async with async_playwright() as playwright:
        browser, page, _ = await _page(
            playwright,
            '<div class="transcript" hx-ext="shown-lines">'
            '<div class="ev" data-event-id="1">a</div><div class="ev" data-event-id="2">b</div>'
            '<div class="ev" data-event-id="1.1">c</div></div>',
            ("htmx.min.js", "shown_lines.js"),
        )
        left = await page.evaluate(
            """() => { const box = document.querySelector('.transcript');
              const ask = html => { const api = {}; let out = html;
                htmx.defineExtension('probe', {init: a => Object.assign(api, a)});
                api.withExtensions(box, e => { out = e.transformResponse(out, null, box); });
                const t = document.createElement('div'); t.innerHTML = out;
                return [...t.children].map(e => e.dataset.eventId || 'switch'); };
              const ev = id => `<div class="ev" data-event-id="${id}">x</div>`;
              const seam = '<div class="ev leg-switch"></div>';
              return [ask(ev('1.2') + seam + ev('1') + ev('2') + ev('3')), ask(ev('1'))]; }"""
        )
        assert left == [["1.2", "switch", "3"], ["1"]]
        await browser.close()


def _question(name, asked, *, secret=False):
    kind = "password" if secret else "text"
    return f"""<fieldset{" data-secret" if secret else ""}><legend><span>Q</span>
        <button class="interaction-dismiss" name="decision" value="dismiss:{name}">Dismiss</button>
        </legend><div class="interaction-prompt">{asked}</div>
        <label><input type="radio" name="answer__{name}" value="Yes">Yes</label>
        <input class="interaction-other" type="{kind}" name="other__{name}"></fieldset>"""


def _box(*questions):
    inner = "".join(questions)
    return (
        f"""<section id="pending-interaction"><form hx-post="/sessions/test/interaction"
        hx-target="#pending-interaction" hx-swap="outerHTML" data-agentdeck-action="interaction"
        data-question-drafts="test"><input type="hidden" name="interaction_id" value="open">
        {inner}<button type="submit" name="decision" value="accept">Submit answer</button>
        </form></section>"""
        if inner
        else '<section id="pending-interaction"></section>'
    )


@pytest.mark.browser
async def test_a_half_given_answer_is_shown_when_its_question_goes_away():
    """S5: answered elsewhere, the page says so once with the answer in it. Not for a secret,
    not for a question still open, and not for what this page itself sent or dismissed."""
    first, second = _question("a", "Which colour?"), _question("b", "Which size?")
    hidden = _question("s", "Which password?", secret=True)
    scripts = ("htmx.min.js", "action_timing.js", "interaction_feedback.js", "question_drafts.js")
    async with async_playwright() as playwright:
        browser, page, sent = await _page(
            playwright,
            f'<div id="pending-interaction-slot">{_box(first, second, hidden)}</div>',
            scripts,
            [(200, _box(second)), (504, _why("no answer yet")), (200, _box())],
        )
        notes = page.locator(".question-gone")

        async def redraw(*questions):
            await page.evaluate(
                """html => { const slot = document.getElementById('pending-interaction-slot');
                  slot.innerHTML = html; htmx.process(slot);
                  slot.dispatchEvent(new CustomEvent('htmx:sseMessage', {bubbles: true})); }""",
                _box(*questions),
            )

        await page.locator('[name="other__a"]').fill("dark green")
        await page.locator('[name="answer__b"]').check()
        await page.locator('[name="other__s"]').fill("hunter2")
        await redraw(second)
        await expect(notes).to_have_count(1)
        assert "“Which colour?” Your answer was not sent: “dark green”" in await notes.inner_text()
        await expect(page.locator('[name="answer__b"]')).to_be_checked()
        await redraw(second)
        await expect(notes).to_have_count(1)
        await notes.locator("button").click()
        # Asked anew, it starts empty; dismissed from here, it goes without a word.
        await redraw(first, second)
        await expect(page.locator('[name="other__a"]')).to_have_value("")
        await page.locator('[name="other__a"]').fill("blue")
        await page.locator(".interaction-dismiss").first.click()
        await expect(page.locator('[name="other__a"]')).to_have_count(0)
        await expect(notes).to_have_count(0)
        # Sent from here with no certain answer, and then gone: that is said as it is.
        await page.locator("button", has_text="Submit answer").click()
        await page.wait_for_timeout(300)
        await redraw()
        await expect(notes).to_have_count(1)
        assert "not known whether your answer arrived: “Yes”" in await notes.inner_text()
        assert "hunter2" not in await page.content() and len(sent) == 2
        await browser.close()
