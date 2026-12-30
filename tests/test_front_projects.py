"""Show only a project's Works on the front page (#2311), one tab per project (#3226).

A Work's project is the Poller instance whose manifest declares its repository, so one
instance's several repositories are one project, and otherwise the repository's own name.
Hiding is the reader's own choice on this browser: nothing is written to the deck.
"""

from __future__ import annotations

import re

import pytest
from deck_chat_guide import guide_holds
from test_work_ui import whole_front_page  # noqa: F401 -- autouse here too (#5773)

from agentdeck.poller_ops import BoardScope, BoardView
from agentdeck.work import WorkRef
from agentdeck.work_overview import work_href, work_project

DECK = WorkRef("eerovil/agentdeck", 2147)
BAZAAR = WorkRef("acmecorp/bazaar", 88)
STORE = WorkRef("Northwind/store", 5)


def _scopes() -> tuple[BoardScope, ...]:
    return (
        BoardScope("agentdeck", org="eerovil", issue_repositories=("eerovil/agentdeck",)),
        BoardScope("bazaar", org="acmecorp", issue_repositories=("acmecorp/bazaar",)),
        BoardScope(
            "trailhead",
            org="Northwind",
            issue_repositories=("Northwind/store", "Northwind/issues"),
        ),
    )


def test_a_works_project_is_the_instance_that_declares_its_repository():
    board = BoardView(scopes=_scopes())

    assert work_project("eerovil/agentdeck", board) == "agentdeck"
    # One instance's several repositories are one project, however the owner is spelled.
    assert work_project("northwind/STORE", board) == "trailhead"
    assert work_project("Northwind/issues", board) == "trailhead"
    # A repository no instance declares is its own project; the same name under another
    # owner is not the instance's.
    assert work_project("eerovil/homr", board) == "homr"
    assert work_project("someone/bazaar", board) == "bazaar"
    assert work_project("eerovil/homr", BoardView()) == "homr"
    assert work_project("eerovil/homr", None) == "homr"
    assert work_project("", board) == ""


def _deck(tmp_path):
    from datetime import timedelta

    from test_work_ui import NOW, _add, _app

    app = _app(tmp_path, board=BoardView(scopes=_scopes()))
    # Each project last active at its own time, so the tabs are not in name order (#3399).
    for index, work in enumerate((DECK, BAZAAR, STORE)):
        _add(app, f"claude_code:test:worker{index}", work, thinking=True,
             last_activity=NOW - timedelta(minutes=30 - 10 * index))
    return app


def _row(html: str, work: WorkRef) -> str:
    # A Work's id is spelled in lower case, whatever its owner's own spelling.
    return html.split(f'data-work-id="{work.work_id.lower()}"', 1)[1].split(">", 1)[0]


def test_the_deck_chat_switches_every_page_to_one_known_project(tmp_path):
    """#3814: the deck chat names a project; every page stream carries it once, as sent."""
    from test_work_ui import _client

    from agentdeck.view_commands import VIEW_TOPIC

    app = _deck(tmp_path)
    client = _client(app)
    with app.state.app_state.bus.subscribe(VIEW_TOPIC) as page:
        missing = client.post("/api/view/project-filter", json={"project": "nope"})
        assert missing.status_code == 404
        assert missing.json()["projects"] == ["agentdeck", "bazaar", "trailhead"]
        assert page.get_nowait() is None and app.state.view_commands.latest is None

        answer = client.post("/api/view/project-filter", json={"project": "AgentDeck"})
        assert answer.json() == {"project": "agentdeck", "pages": 1}
        guide_holds("POST /api/view/project-filter", answer.json())
        assert page.get_nowait() == (VIEW_TOPIC, None)
    command = app.state.view_commands.fresh()
    assert command.project == "agentdeck"
    assert command.projects == ("agentdeck", "bazaar", "trailhead")
    assert client.post("/api/view/project-filter", json={"project": "all"}).json() == {
        "project": "all", "pages": 0}
    # A page rendered afterwards has the slot the command swaps into, and no command in it.
    html = client.get("/").text
    assert '<span id="view-command-slot" sse-swap="view" hidden></span>' in html


def test_each_row_names_its_project_and_the_tabs_start_unbuilt(tmp_path):
    from test_work_ui import _client

    html = _client(_deck(tmp_path)).get("/").text

    assert 'data-work-project="agentdeck"' in _row(html, DECK)
    assert 'data-work-project="bazaar"' in _row(html, BAZAAR)
    assert 'data-work-project="trailhead"' in _row(html, STORE)
    # The tab line is empty until the script builds it, and outside every part a push replaces.
    tabs = html.split('id="front-tabs"', 1)[1].split("</nav>", 1)[0]
    assert tabs.rstrip().endswith("hidden>") and "sse-swap" not in tabs
    assert "data-projects-toggle" not in html
    # Each row carries the time its age shows, which orders the tabs (#3399).
    for work in (DECK, BAZAAR, STORE):
        article = html.split(f'data-work-id="{work.work_id.lower()}"', 1)[1]
        article = article.split("</article>", 1)[0]
        active = re.search(r'data-work-active="([^"]+)"', article)
        assert active and f'class="ch-time" datetime="{active.group(1)}"' in article


def test_all_works_opens_on_one_project_across_its_repositories(tmp_path):
    """#3873: the front page's All Works link opens ``/works`` on its project tab."""
    from test_work_ui import _active, _archived_ids, _client

    issues = WorkRef("Northwind/issues", 6)
    app = _deck(tmp_path)
    _active(app, "claude_code:test:issues", issues)
    client = _client(app)
    assert '<a href="/works" data-all-works>All Works</a>' in client.get("/").text

    # One instance's several repositories are one project, however it is spelled.
    trailhead = client.get("/works?project=Trailhead").text
    assert sorted(_archived_ids(trailhead)) == sorted(
        work.work_id.lower() for work in (STORE, issues)
    )
    assert "data-works-project-summary>Trailhead<" in trailhead
    assert "project=Trailhead" in trailhead.split("sse-connect=", 1)[1].split(">", 1)[0]
    assert 'href="/works" aria-current' not in trailhead
    assert set(_archived_ids(client.get("/works").text)) == {
        work.work_id.lower() for work in (DECK, BAZAAR, STORE, issues)
    }


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_hidden_project_stays_hidden_through_a_push_and_a_reload(tmp_path):
    from datetime import timedelta

    from conftest import async_playwright
    from test_web import _live_server
    from test_work_ui import NOW, _add

    app = _deck(tmp_path)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block", has_touch=True)
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        # Every frame from the very first: how many rows of a hidden project were painted.
        # The filter ran deferred, after the first paint, so each reload drew them and then
        # hid them (#3108).
        await page.add_init_script("""(() => {
          window.__paintedHidden = 0;
          function frame() {
            const stored = localStorage.getItem('agentdeck-front-hidden-projects');
            const hidden = JSON.parse(stored || '{}');
            document.querySelectorAll('[data-work-project]').forEach(row => {
              const painted = row.getClientRects().length;
              if (hidden[row.dataset.workProject] && painted) window.__paintedHidden++;
            });
            if (document.readyState !== 'complete') requestAnimationFrame(frame);
          }
          requestAnimationFrame(frame);
        })()""")
        await page.goto(base + "/")
        await page.wait_for_function("() => window.__sseOpen === true")
        bazaar_row = page.locator(f'#works-chats [data-work-id="{BAZAAR.work_id}"]')
        deck_row = page.locator(f'#works-chats [data-work-id="{DECK.work_id}"]')
        await bazaar_row.wait_for()
        tabs = page.locator("#front-tabs [data-project-tab]")
        hidden = "() => JSON.parse(localStorage.getItem('agentdeck-front-hidden-projects'))"
        rows = page.locator("#works-chats article[data-work-id]").filter(visible=True)
        # The project with the newest activity first; All last (#3399).
        order = "els => els.map(e => e.dataset.projectTab)"
        names = ["agentdeck", "bazaar", "trailhead"]  # all seen in one pass: by name
        assert await tabs.evaluate_all(order) == [*names, ""]
        assert await tabs.last.get_attribute("aria-pressed") == "true"
        assert await page.locator("#front-bar").evaluate(
            "el => getComputedStyle(el).position") == "sticky"
        # A tap shows only that project.
        await page.locator('[data-project-tab="agentdeck"]').click()
        await bazaar_row.wait_for(state="hidden")
        assert await deck_row.is_visible()
        assert await page.evaluate(hidden) == {"trailhead": True, "bazaar": True}
        assert await page.locator('[data-project-tab="agentdeck"]').get_attribute(
            "aria-pressed") == "true"
        assert await tabs.last.get_attribute("aria-pressed") == "false"
        assert await rows.count() == 1
        # All Works opens the list on that project (#3873).
        all_works = page.locator("a[data-all-works]")
        assert await all_works.get_attribute("href") == "/works?project=agentdeck"

        # A push that brings a new bazaar Work in hides it before anyone sees it, and leaves the
        # tabs where they were though bazaar is now the newest.
        more = WorkRef("acmecorp/bazaar", 90)
        _add(app, "claude_code:test:worker9", more, thinking=True,
             last_activity=NOW - timedelta(minutes=1))
        await app.state.work_overview.refresh()
        fresh_row = page.locator(f'#works-chats [data-work-id="{more.work_id}"]')
        await fresh_row.wait_for(state="attached")
        assert not await fresh_row.is_visible()
        assert await rows.count() == 1
        assert await tabs.evaluate_all(order) == [*names, ""]
        # A reload sorts them again.
        await page.reload()
        await deck_row.wait_for()
        assert not await bazaar_row.is_visible()
        await page.wait_for_load_state("load")
        assert await page.evaluate("window.__paintedHidden") == 0
        assert await rows.count() == 1
        names = ["bazaar", "agentdeck", "trailhead"]
        assert await tabs.evaluate_all(order) == [*names, ""]

        # A hold adds a project to what is shown, and the tap that ends it does nothing more.
        bazaar_tab = page.locator('[data-project-tab="bazaar"]')
        box = await bazaar_tab.bounding_box()
        await page.mouse.move(box["x"] + 5, box["y"] + 5)
        await page.mouse.down()
        await page.wait_for_timeout(600)
        await page.mouse.up()
        await bazaar_row.wait_for(state="visible")
        assert await page.evaluate(hidden) == {"trailhead": True}
        assert await rows.count() == 3

        # All shows every project again.
        await tabs.last.click()
        await page.wait_for_function("() => localStorage.getItem("
                                     "'agentdeck-front-hidden-projects') === '{}'")
        assert await rows.count() == 4

        assert await all_works.get_attribute("href") == "/works"

        # The deck chat switches the tabs by name, in any case, on every open page (#3814),
        # and asking twice is the same view, not a toggle back to All.
        import httpx

        async with httpx.AsyncClient(base_url=base) as api:
            for _ in range(2):
                answer = await api.post("/api/view/project-filter", json={"project": "Bazaar"})
                assert answer.json() == {"project": "bazaar", "pages": 1}
                await page.wait_for_function("() => localStorage.getItem("
                                             "'agentdeck-front-hidden-projects') !== '{}'")
                assert await page.evaluate(hidden) == {"trailhead": True, "agentdeck": True}
            await deck_row.wait_for(state="hidden")
            assert await bazaar_row.is_visible()
            assert await page.locator('[data-project-tab="bazaar"]').get_attribute(
                "aria-pressed") == "true"
            await api.post("/api/view/project-filter", json={"project": "all"})
            await page.wait_for_function("() => localStorage.getItem("
                                         "'agentdeck-front-hidden-projects') === '{}'")
        assert await rows.count() == 4

        # On a phone a swipe to the right on a row opens its Work, whose tap opens its chat
        # (#4625). A short one, a mostly vertical one and one the browser took over open
        # nothing, and none of them steps the tabs.
        swipe_row = """(row, [end, points]) => {
          const fire = (type, x, y) => {
            const at = new Touch({identifier: 1, target: row, clientX: x, clientY: y});
            row.dispatchEvent(new TouchEvent(type, {bubbles: true, changedTouches: [at],
              touches: type === 'touchstart' || type === 'touchmove' ? [at] : []}));
          };
          fire('touchstart', 100, 300);
          points.forEach(([x, y]) => fire('touchmove', x, y));
          const seen = [row.classList.contains('fr-swiping'),
                        row.classList.contains('fr-swipe-ready')];
          fire(end, ...(points[points.length - 1] || [190, 300]));
          return [...seen, row.classList.contains('fr-swiping')];
        }"""
        for end, points, seen in (
            ("touchend", [[120, 300], [160, 300]], [True, False, False]),
            ("touchend", [[105, 320], [190, 400]], [False, False, False]),
            ("touchend", [[105, 320], [190, 302]], [False, False, False]),
            ("touchend", [[80, 300], [190, 302]], [False, False, False]),
            ("touchend", [[120, 300], [190, 300], [100, 300]], [True, False, False]),
            ("touchend", [[120, 305], [190, 500]], [True, False, False]),
            ("touchcancel", [[120, 300], [190, 300]], [True, True, False]),
        ):
            assert await deck_row.evaluate(swipe_row, [end, points]) == seen, (end, points)
        # A second finger drops the swipe, whether it lands or only shows up in a move.
        for landed in ("touchstart", "touchmove"):
            assert await deck_row.evaluate("""(row, landed) => {
              const at = (id, x) => new Touch({identifier: id, target: row, clientX: x,
                                               clientY: 300});
              const fire = (type, touches, changed) => row.dispatchEvent(new TouchEvent(type, {
                bubbles: true, touches: touches, changedTouches: [changed]}));
              const [a, b] = [at(1, 190), at(2, 250)];
              fire('touchstart', [at(1, 100)], at(1, 100));
              fire('touchmove', [a], a);
              const before = row.classList.contains('fr-swipe-ready');
              fire(landed, [a, b], b);
              const after = row.classList.contains('fr-swiping');
              fire('touchend', [], a);
              return [before, after];
            }""", landed) == [True, False], landed
        # A row is held from a push while it moves, and takes the push when it is let go.
        held = await deck_row.evaluate("""row => {
          const list = row.parentNode, next = row.cloneNode(true);
          const fire = (type, x) => {
            const at = new Touch({identifier: 1, target: row, clientX: x, clientY: 300});
            row.dispatchEvent(new TouchEvent(type, {bubbles: true, changedTouches: [at],
              touches: type === 'touchend' ? [] : [at]}));
          };
          fire('touchstart', 100);
          fire('touchmove', 130);
          next.dataset.workRev = 'pushed';
          htmx.swap(list, [...list.children].map(
            el => (el === row ? next : el).outerHTML).join(''), {swapStyle: 'keyed-works'},
            {contextElement: list});
          const kept = row.isConnected;
          fire('touchend', 130);
          return [kept, row.isConnected,
                  list.querySelectorAll('[data-work-rev="pushed"]').length];
        }""")
        assert held == [True, False, 1]
        assert await page.evaluate(hidden) in (None, {})
        assert await page.evaluate("location.pathname") == "/"
        # A fast swipe can be sampled as only a start and an end.
        for points in ([[120, 300], [190, 305]], []):
            await deck_row.evaluate(swipe_row, ["touchend", points])
            await page.wait_for_url(re.compile(r"/(chats|sessions)/"))
            await page.go_back()
            # The row is there under the chat all along: wait for the chat to be put away.
            await page.wait_for_function("document.body.classList.contains('mobile-list-open')")
            await deck_row.wait_for()
        await tabs.first.wait_for()
        # On a wide screen a row does not swipe.
        await page.set_viewport_size({"width": 1440, "height": 900})
        assert await deck_row.evaluate(
            swipe_row, ["touchend", [[120, 300], [190, 300]]]) == [False, False, False]
        assert await page.evaluate("location.pathname") == "/"
        assert await page.evaluate(hidden) in (None, {})
        await page.set_viewport_size({"width": 390, "height": 844})

        # A desktop Work page mounts the front page beside itself after loading; its project
        # tabs and its folds work there too (#3114).
        await page.locator('[data-project-tab="agentdeck"]').click()
        # On a phone a chat slides over the front page, and the pinned tabs stay under it.
        await deck_row.locator("a.fr-body").click()
        await page.locator(".session-detail").wait_for()
        await page.wait_for_function("() => !document.body.classList.contains('mobile-list-open')")
        await page.wait_for_timeout(250)
        assert await page.evaluate("""() => {
          // The list is inert under a chat, which hit-testing skips; paint order is the question.
          document.querySelector('.session-sidebar').inert = false;
          const box = document.getElementById('front-tabs').getBoundingClientRect();
          const hit = document.elementFromPoint(box.left + 30, box.top + box.height / 2);
          return !hit || !hit.closest('#front-tabs');
        }""")
        assert await tabs.evaluate_all(order) == [*names, ""]
        # The list under the chat scrolls in its own padded box; scrolled, the tabs park at that
        # box's top edge with no strip of rows above them (#4629).
        gap = """() => {
          const box = document.querySelector('.session-sidebar');
          const room = document.createElement('div');
          room.style.height = '3000px';
          box.appendChild(room);
          box.scrollTop = 600;
          const tabs = document.getElementById('front-bar').getBoundingClientRect();
          const gap = tabs.top - box.getBoundingClientRect().top;
          box.scrollTop = 0;
          room.remove();
          return gap;
        }"""
        assert abs(await page.evaluate(gap)) < 1
        # Turning the phone takes the padding away, and the tabs follow.
        await page.set_viewport_size({"width": 1100, "height": 600})
        assert abs(await page.evaluate(gap)) < 1
        await page.set_viewport_size({"width": 1440, "height": 900})
        await page.goto(base + work_href(DECK.work_id))
        side = page.locator(".front-columns > .session-sidebar")
        bazaar_row = side.locator(f'#works-chats [data-work-id="{BAZAAR.work_id}"]')
        await side.locator(f'#works-chats [data-work-id="{DECK.work_id}"]').wait_for()
        assert not await bazaar_row.is_visible()
        await side.locator('[data-project-tab=""]').click()
        await bazaar_row.wait_for(state="visible")

        # A project new to the page sorts the tabs again; once its last row leaves while it is
        # hidden, its tab stays but goes behind the projects with rows.
        side_tabs = side.locator("[data-project-tab]")
        homr = WorkRef("eerovil/homr", 7)
        _add(app, "claude_code:test:worker10", homr, thinking=True, last_activity=NOW)
        await app.state.work_overview.refresh()
        homr_row = side.locator(f'[data-work-id="{homr.work_id}"]')
        await homr_row.wait_for(state="attached")
        assert (await side_tabs.evaluate_all(order))[0] == "homr"
        await side.locator('[data-project-tab="agentdeck"]').click()
        app.state.app_state.set_issues("claude_code:test:worker10", ())
        await app.state.work_overview.refresh()
        await homr_row.wait_for(state="detached")
        assert (await side_tabs.evaluate_all(order))[-2:] == ["homr", ""]
        await browser.close()
