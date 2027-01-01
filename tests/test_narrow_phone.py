"""Every page at 320 px wide, with long words in what it shows (#6739).

Text and buttons running off a phone's right edge were the largest group of faults in the look.
A browser test, so it runs nightly. A page is found by its template: one that is not in `PAGES`
fails `test_every_page_is_opened`, which runs for each change."""

import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import async_playwright
from test_helpers import Deck, _circle, write
from test_matters import _asked, asked  # noqa: F401
from test_messages_tab import LUNCH
from test_poller_ops_web import _seed
from test_web import _live_server
from test_work_drafts import deck, program  # noqa: F401
from test_work_threads import OWNER
from test_work_ui import UNSTARTED, WORK, _add, _browser_app, _client

from agentdeck import voice_log
from agentdeck.assistant import AssistantInsight, AssistantView
from agentdeck.containers import UNOWNED, Container, Owner, Verdict
from agentdeck.host_stats import HostStats
from agentdeck.models import UsageSnapshot
from agentdeck.usage_split import Split
from agentdeck.web import routes_works
from agentdeck.web.container_sweep import Report
from agentdeck.work import WorkRef
from agentdeck.work_facts import OutputFact, WorkFacts
from agentdeck.work_overview import OtherDeckWork, work_href

TEMPLATES = Path(__file__).parents[1] / "src/agentdeck/web/templates"
WIDTH = 320
WORD = "Lentokonesuihkuturbiinimoottoriapumekaanikkoaliupseerioppilas"
LINK = f"https://example.com/{WORD}/{WORD}?page={WORD}"
ELSEWHERE = WorkRef("eerovil/agentdeck", 3834)
CHAT = "claude_code:test:sid1"
TITLE = f"Fix {WORD} in {WORD}"
SAID = f"""## {WORD}

Look at {WORD}, `{WORD}/{WORD}.py` and {LINK}.

- **{WORD}**
- [{WORD}]({LINK})

| {WORD} | b |
|---|---|
| {WORD} | {WORD} |

```
{WORD} {WORD} {WORD}
```
"""

#: The template of each page with the shared look, and where the test opens it.
PAGES = {
    "account.html": "/accounts/claude_code:test",
    "accounts.html": "/accounts",
    "browser.html": "/browser",
    "chat_page.html": f"/sessions/{CHAT}",
    "chats.html": "/chats",
    "chats_front.html": "/",
    "helper.html": "/helpers/load",
    "helpers.html": "/helpers",
    "inbox.html": "/inbox",
    "local_file.html": "file",
    "messages.html": "messages",
    "meta_chat.html": "/meta",
    "pollers.html": "/pollers",
    "processes.html": "/processes",
    "settings.html": "/settings",
    "usage.html": "/usage",
    "voice.html": "/voice",
    "voice_log.html": f"/sessions/{CHAT}/voice-log",
    "work.html": work_href(WORK.work_id) + "#page",  # not its chat, which chat_page.html is
    "work_other_deck.html": work_href(ELSEWHERE.work_id),
    "works.html": "/works",
}
#: Never opened on a phone: the kitchen screen's page, and one only a trial copy has.
NOT_ON_A_PHONE = {"kiosk.html", "trial_chats.html"}
#: These show only the deck's own words and account names, which are short.
OWN_WORDS = {
    "account.html",
    "accounts.html",
    "browser.html",
    "meta_chat.html",
    "settings.html",
    "voice.html",
}

#: What passes the right edge where nothing cuts it off: elements, and the lines of a text.
RUNS_OVER = """() => {
  const over = [];
  const clips = node => getComputedStyle(node).overflowX !== 'visible';
  const edge = (node, right) => {
    for (let at = node; at && at !== document.body; at = at.parentElement) {
      if (clips(at)) right = Math.min(right, at.getBoundingClientRect().right);
      if (getComputedStyle(at).position === 'fixed') break;
    }
    return right;
  };
  const name = node => {
    const parts = [];
    for (let at = node; at && at !== document.body && parts.length < 3; at = at.parentElement)
      parts.unshift(at.tagName.toLowerCase() + (at.id ? '#' + at.id : '')
        + [...at.classList].map(one => '.' + one).join(''));
    return parts.join(' > ');
  };
  const seen = node => node.checkVisibility({visibilityProperty: true, opacityProperty: true});
  for (const node of document.body.querySelectorAll('*')) {
    if (!seen(node) || node.closest('svg svg, svg *')) continue;
    const boxes = [[node.parentElement, node.getBoundingClientRect()]];
    for (const text of node.childNodes) {
      if (text.nodeType !== Node.TEXT_NODE || !text.data.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(text);
      for (const line of range.getClientRects()) boxes.push([node, line]);
    }
    const right = Math.max(...boxes.filter(([, box]) => box.width && box.height)
      .map(([within, box]) => edge(within, box.right)));
    if (right > window.innerWidth + 1) over.push(`${name(node)} (${Math.round(right)} px)`);
  }
  return [...new Set(over)];
}"""


def _own_pages() -> set[str]:
    return {
        path.name
        for path in TEMPLATES.glob("*.html")
        if '{% extends "base.html" %}' in path.read_text()
    }


def test_every_page_is_opened():
    # The public copy leaves the kitchen page out.
    assert _own_pages() - NOT_ON_A_PHONE == PAGES.keys()


def _transcript(tmp_path) -> None:
    folder = tmp_path / "projects" / "-tmp"
    folder.mkdir(parents=True)
    at = "2026-07-15T07:41:00Z"
    tool = {
        "type": "tool_use",
        "id": "t1",
        "name": "Bash",
        "input": {"command": f"{WORD}/{WORD}", "description": WORD},
    }
    lines = [
        {"type": "user", "timestamp": at, "message": {"role": "user", "content": SAID}},
        {
            "type": "assistant",
            "timestamp": at,
            "message": {"role": "assistant", "model": "claude-opus-4-8", "content": [tool]},
        },
        {
            "type": "user",
            "timestamp": at,
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": WORD}],
            },
        },
        {
            "type": "assistant",
            "timestamp": at,
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-8",
                "content": [{"type": "text", "text": SAID}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        },
    ]
    (folder / "sid1.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))


async def _full_app(tmp_path, monkeypatch):
    """The deck with a long word wherever a title, a path, a message or a name is shown."""
    _transcript(tmp_path)
    app = _browser_app(tmp_path, UNSTARTED)
    state = app.state.app_state
    state.update_session(
        replace(
            state.sessions[CHAT],
            title=TITLE,
            cwd=Path("/srv") / WORD,
            last_text=SAID,
            last_prompt=SAID,
        )
    )
    _add(app, "claude_code:test:worker", WORK, title=TITLE, thinking=True, last_text=SAID)
    record = {"title": TITLE, "state": "open", "is_pr": False, "body": SAID}
    app.state.issues.cached_issues = lambda refs: {ref: dict(record) for ref in refs}
    app.state.assistant.config.enabled = True
    app.state.assistant.view = AssistantView(
        state="ready",
        insights=(AssistantInsight(session_key=CHAT, kind="needs_input", headline=TITLE),),
    )
    state.set_host_stats(
        HostStats(
            cpu_pct=97.0,
            memory_pct=52.0,
            memory_used_bytes=10,
            memory_total_bytes=20,
            sampled_at=datetime.now(UTC),
        )
    )
    loose = Container("a" * 64, WORD, True, datetime.now(UTC), mounts=(f"/srv/{WORD}",))
    state.container_report = Report(datetime.now(UTC), (Verdict(loose, Owner(UNOWNED)),), (loose,))
    long = f"{WORD}/{WORD}#1".lower()
    split = Split(
        "claude_code:test", int(time.time() // 3600), WORD, "Building", long, (1.0, 1.0, 1.0)
    )
    app.state.usage_split._kept = (time.time(), [split])
    now = datetime.now(UTC)
    for ago, pct in ((60, 1.0), (30, 9.0)):
        app.state.control_db.record_usage(
            UsageSnapshot("claude_code:test", 1.0, None, pct, None, now - timedelta(minutes=ago))
        )
    app.state.config.voice.state_dir = str(tmp_path / "voice")
    voice_log.save(app.state.config.voice.state_path, CHAT, {"heard": SAID, "reply": SAID})
    own = Path(app.state.control_db.path).parent / "helpers"
    write(own, WORD.lower())
    helpers = app.state.helpers = Deck(own).service
    helpers._show((replace(_circle("load"), name=TITLE, why=TITLE),))
    _seed(tmp_path / "poller", WORD, at=datetime.now(UTC))
    output = OutputFact(
        "https://github.com/eerovil/agentdeck/pull/42",
        "eerovil/agentdeck",
        42,
        "registered",
        state="open",
        title="Change",
        body="- First item\n- Last item",
    )
    other = OtherDeckWork(
        ELSEWHERE,
        TITLE,
        LINK,
        WORD.lower(),
        True,
        (WORD,),
        WORD,
        facts=WorkFacts(outputs=(output,)),
    )
    monkeypatch.setattr(
        routes_works, "other_deck_work", lambda _app, ref: other if ref == ELSEWHERE else None
    )
    return app


@pytest.fixture
def talk(request, template):
    """The one page the messages' own set-up makes, before the browser's loop runs."""
    if template != "messages.html":
        return None
    app = request.getfixturevalue("asked")
    request.getfixturevalue("program").say(LUNCH, WORD, SAID, ago=30)
    return app, _asked(app, _client(app)).removesuffix("/threads") + "#page"


@pytest.mark.browser
@pytest.mark.parametrize("template", PAGES)
async def test_nothing_runs_off_a_narrow_phone(tmp_path, monkeypatch, talk, template):
    path = PAGES[template]
    if path == "messages":
        app, path = talk
    else:
        app = await _full_app(tmp_path, monkeypatch)
    if path == "file":
        note = tmp_path / f"{WORD}.md"
        note.write_text(SAID)
        path = str(note)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": WIDTH, "height": 800}, extra_http_headers=OWNER
        )
        answer = await page.goto(base + path)
        assert answer.ok, (path, answer.status)
        if template not in OWN_WORDS:  # a part of the page may come after it
            await page.wait_for_function(
                "word => document.body.innerText.toLowerCase().includes(word)", arg=WORD.lower()
            )
        if shots := os.environ.get("AGENTDECK_SCREENSHOT_DIR"):
            await page.screenshot(path=f"{shots}/narrow-{template}.png", full_page=True)
        if template == "work_other_deck.html":
            last = page.locator(".wd-output-about .wd-issue-text > ul:last-child")
            await last.wait_for(state="attached", timeout=3000)
            assert await last.evaluate("list => getComputedStyle(list).marginBottom") == "0px"
        over = await page.evaluate(RUNS_OVER)
        await page.evaluate("document.querySelectorAll('main details').forEach(d => d.open = true)")
        over += [f"{one}, folds open" for one in await page.evaluate(RUNS_OVER) if one not in over]
        await browser.close()
    assert over == [], f"{path} runs over {WIDTH} px"
