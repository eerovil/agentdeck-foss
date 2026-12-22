"""The front page as chats (#5763): one list of Works, newest first, with the older status
page one choice away. Its server half here, then the page in a real browser."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from test_front_projects import BAZAAR, DECK, STORE, _deck
from test_work_ui import (
    NOW,
    WORK,
    _add,
    _app,
    _attention,
    _client,
    _closed,
    _insight,
    _older_ids,
    whole_front_page,  # noqa: F401 -- autouse here too (#5773)
)

from agentdeck import work_chats, work_date, work_story
from agentdeck.web.front_choice import COOKIE
from agentdeck.web.work_view import _shown_as_new
from agentdeck.work_attention import (
    ISSUE_CLOSED,
    NEEDS_ANSWER,
    NEEDS_REVIEW,
    UNSTARTED,
    OperatorAttention,
)
from agentdeck.work_derived import first_sentence
from agentdeck.work_facts import OutputFact
from agentdeck.work_overview import WorkChat, build_work_card
from agentdeck.work_story import (
    FINISHED,
    IN_PROGRESS,
    IN_TESTING,
    LIVE_CHECKING,
    NEEDS_YOU,
    PARKED_WAIT,
    QUIET,
    WAITING_JOB,
    front_row,
    front_sections,
)
from agentdeck.work_tree import fold

pytestmark = pytest.mark.chats_front


def _ids(html: str, part: str = "works-chats") -> list[str]:
    inside = html.split(f'id="{part}"', 1)[1].split("</article>\n  </div>", 1)[0]
    return re.findall(r'data-work-id="([^"]+)" data-work-rev', inside.split("<p class", 1)[0])


# --- which page ------------------------------------------------------------------------------


def test_the_chats_page_is_the_front_page_and_the_older_one_is_a_choice(tmp_path):
    client = _client(_deck(tmp_path))
    chats = client.get("/").text
    assert 'sse-connect="/events?view=works-chats"' in chats
    assert 'id="works-chats"' in chats and 'id="front-needs"' not in chats
    assert sorted(_ids(chats)) == sorted(work.work_id.lower() for work in (STORE, BAZAAR, DECK))

    moved = client.get("/?front=classic", follow_redirects=False)
    assert moved.status_code == 303 and moved.headers["location"] == "/"
    old = client.get("/").text
    assert 'sse-connect="/events?view=works"' in old
    assert 'id="front-needs"' in old and 'id="works-chats"' not in old
    assert old.count('href="/?front=chats"') == 1
    # Neither front page shows the owner's name at its foot any more (#5895).
    assert "Eero Vilpponen" not in chats and "Eero Vilpponen" not in old
    # Both say how Works are tested, outside the board the live update replaces (#5922).
    full = "Tests: each Work's agent runs its own; the whole suite runs every night at 03:00."
    short = "Tests: agents run their own; full suite nightly at 03:00."
    for page in (chats, old):
        after_board = page.split('id="front-board"', 1)[1].split("</footer>", 1)[1]
        assert f'<p class="front-tests" title="{full}">{short}</p>' in after_board

    client.get("/?front=chats")
    assert 'id="works-chats"' in client.get("/").text
    # A choice this version does not know is the default, and is never kept.
    client.cookies.set(COOKIE, "timeline")
    assert 'id="works-chats"' in client.get("/").text
    assert client.get("/?front=timeline", follow_redirects=False).status_code == 200


# --- one row ---------------------------------------------------------------------------------


def _card(number: int = 1, **fields):
    card = build_work_card(
        replace(DECK, number=number), issue=None, title=f"Work {number}", project="agentdeck"
    )
    return replace(card, **{"last_activity": NOW - timedelta(minutes=number)} | fields)


def _row(number: int = 1, section: str = IN_PROGRESS, category: str = "", **fields):
    card = _card(number, **fields.pop("card", {}))
    attention = OperatorAttention(category, "", ()) if category else None
    row = front_row(card, current=True)
    return replace(row, section=section, attention=attention, **fields)


@pytest.mark.parametrize(
    ("section", "category", "state"),
    [
        (NEEDS_YOU, NEEDS_ANSWER, work_chats.ASK),
        (NEEDS_YOU, NEEDS_REVIEW, work_chats.STUCK),
        (NEEDS_YOU, ISSUE_CLOSED, work_chats.TIDY),
        (NEEDS_YOU, UNSTARTED, work_chats.TIDY),
        (IN_PROGRESS, "", work_chats.RUN),
        (FINISHED, "", work_chats.DONE),
    ],
)
def test_a_row_says_which_state_its_work_is_in(section, category, state):
    row = work_chats.chat_row(_row(section=section, category=category))
    assert row.state == state
    # Only Needs you carries what the stop sound reads.
    assert row.category == category
    assert row.finish == ""  # the issue is not known to be closed, so nothing to finish


@pytest.mark.parametrize(
    ("kind", "state", "label"),
    [
        (WAITING_JOB, work_chats.WAIT, "Waiting"),
        (PARKED_WAIT, work_chats.PARK, "Parked"),
        (IN_TESTING, work_chats.TEST, "In testing"),
        (LIVE_CHECKING, work_chats.LIVE, "Live checking"),
    ],
)
def test_a_row_that_waits_says_for_what_beside_what_its_agent_said(kind, state, label):
    row = _row(card={"said": "The tests run now."})
    row = replace(row, status=replace(row.status, kind=kind, headline=label), reason=label)
    shown = work_chats.chat_row(row)
    assert (shown.state, shown.label, shown.line) == (state, label, "The tests run now.")
    # With nothing said, the state is there once and the reason beside it.
    quiet = replace(row, card=replace(row.card, said=""))
    assert (work_chats.chat_row(quiet).label, work_chats.chat_row(quiet).line) == (label, "")
    told = work_chats.chat_row(replace(quiet, reason="2 checks to go"))
    assert (told.label, told.line) == (label, "2 checks to go")
    # One with a date says which day, whatever its agent said last (#5766).
    until = work_date.waiting_text(NOW + timedelta(days=3), NOW)
    dated = work_chats.chat_row(replace(row, reason=until))
    assert (dated.label, dated.line) == (until, "The tests run now.")


def test_a_reply_does_not_redraw_the_starred_strip_but_a_new_state_does():
    row = _row(2, NEEDS_YOU, NEEDS_ANSWER, card={"starred": True})
    first = work_chats.chat_row(row)
    later = replace(row, card=replace(row.card, last_activity=NOW, said="More", said_at=NOW))
    later = work_chats.chat_row(replace(later, unseen=True))
    assert later.revision != first.revision and later.star_revision == first.star_revision
    stuck = work_chats.chat_row(_row(2, NEEDS_YOU, NEEDS_REVIEW, card={"starred": True}))
    assert stuck.star_revision != first.star_revision


def test_every_work_is_listed_once():
    starred = _row(2, NEEDS_YOU, NEEDS_ANSWER, card={"starred": True})
    done = _row(3, FINISHED, card={"finished_at": NOW - timedelta(minutes=3)})
    front = front_sections([_row(1), starred, done])
    rows = work_chats.chat_rows(front, since={_card(1).work_id: NOW})
    assert [row.title for row in rows] == ["Work 1", "Work 2", "Work 3"]
    assert [row.title for row in work_chats.star_rows(front)] == ["Work 2"]


def test_an_epic_leaves_the_starred_strip_with_its_own_star():
    """#6055: a starred sub-issue has its own face, so an epic never stands there for it."""
    epic, part = _row(1), _row(2, FINISHED, card={"finished_at": NOW - timedelta(days=30)})
    parents = {part.card.work_id: epic.card.work_id}

    def strip(*starred):
        rows = [
            replace(row, card=replace(row.card, starred=row in starred)) for row in (epic, part)
        ]
        front = front_sections(fold(rows, parents=parents), now=NOW)
        assert [row.title for row in work_chats.chat_rows(front)] == ["Work 1"]
        return {row.title for row in work_chats.star_rows(front)}

    assert strip(epic, part) == {"Work 1", "Work 2"}
    assert strip(part) == {"Work 2"}
    assert strip(epic) == {"Work 1"}
    assert strip() == set()


def test_a_working_row_stays_where_it_began_and_is_not_sent_again():
    began = NOW - timedelta(hours=1)
    row = _row(1)
    since = {row.card.work_id: began}
    first = work_chats.chat_row(row, since=since)
    moved = replace(row, card=replace(row.card, last_activity=NOW, said="More", said_at=NOW))
    again = work_chats.chat_row(moved, since=since)
    assert first.at == began
    assert again.revision == first.revision


def test_a_working_step_with_no_logged_start_moves_its_epic_in_ten_minute_steps():
    def shown(at):
        step = _row(2, card={"last_activity": at})
        # The epic's own status is logged, and is not when its step began.
        since = {_card(1).work_id: NOW - timedelta(days=3)}
        row = replace(_row(1, card={"last_activity": at}), lead=step)
        return work_chats.chat_row(row, since=since)

    at = NOW.replace(minute=43, second=7, microsecond=123456)
    assert shown(at).state == work_chats.RUN
    assert shown(at).at == at.replace(minute=40, second=0, microsecond=0)
    assert shown(at + timedelta(seconds=30, microseconds=5)).revision == shown(at).revision


def test_a_finished_work_whose_chat_carries_on_stands_with_the_moving_ones():
    began = NOW - timedelta(days=2)
    card = {"finished_at": began, "working_count": 1}

    def shown(at):
        row = _row(1, FINISHED, card=card | {"last_activity": at})
        return work_chats.chat_row(row, since={row.card.work_id: began})

    at = NOW.replace(minute=43)
    assert shown(at).state == work_chats.RUN
    assert shown(at).at == at.replace(minute=40, second=0, microsecond=0)
    assert shown(at + timedelta(minutes=2, microseconds=5)).revision == shown(at).revision


def test_a_parent_row_says_its_childs_state_without_the_childs_name():
    child = _row(2)
    child = replace(child, card=replace(child.card, source_label="o/elsewhere#2"))
    child = replace(child, reason="Working")
    row = work_chats.chat_row(replace(_row(1), lead=child))
    assert row.state == work_chats.RUN and row.line == ""


@pytest.mark.parametrize(
    ("before", "said", "shown"),
    [
        ("", 'The "fast" run passed. More.', 'The "fast" run passed.'),
        ("no live check recorded · ", "It is merged.", "It is merged."),
        ("not live yet: waits for 20 Dec · ", "It is merged.", "It is merged."),
        ("not live yet: waits for 20 Dec · ", "", "not live yet: waits for 20 Dec"),
        ("", "", "Stopped without a next step"),
    ],
)
def test_a_stopped_row_says_the_agents_own_words_and_not_how_it_ended(before, said, shown):
    # As the retired Work status line wrote an ending (#5826).
    quote = first_sentence(said)
    line = before + " · ".join(
        [
            "the agent ended without a next step",
            *([f'last said "{quote}"'] if quote else []),
            "12:24",
        ]
    )
    row = _row(section=NEEDS_YOU, category=NEEDS_REVIEW)
    row = replace(row, attention=replace(row.attention, reason=line))
    assert work_chats.chat_row(row).line == shown


def test_a_finished_row_says_what_merged_once_its_chat_is_let_go():
    pulls = tuple(
        OutputFact(f"https://github.com/o/r/pull/{n}", "o/r", n, "registered", state=state)
        for n, state in ((7, "merged"), (8, "closed"), (9, "merged"))
    )
    row = _row(section=FINISHED, card={"outputs": pulls})
    assert work_chats.chat_row(row).line == "Merged #7, #9"
    told = replace(row, card=replace(row.card, said="It is live."))
    assert work_chats.chat_row(told).line == "It is live."


def test_what_the_list_leaves_out_is_one_link_away(tmp_path):
    from agentdeck.web.work_view import render_chats_more

    templates = _app(tmp_path).state.templates
    front = replace(front_sections([_row(1)]), active_more=3)
    html = render_chats_more(templates, SimpleNamespace(front=front))
    assert "3 more active" in html and "Hidden" not in html
    assert not render_chats_more(templates, SimpleNamespace(front=front_sections([]))).strip()


def test_an_epics_row_opens_and_reads_the_sub_issue_that_needs_the_person():
    """#5793: the tap lands in the sub-issue's chat, so its words alone make the row unread."""
    at = {"last_activity": NOW}
    asks = _row(2, NEEDS_YOU, NEEDS_ANSWER, card=at | {"chat_href": "/chats/two", "said_at": NOW})
    merge = _row(3, NEEDS_YOU, NEEDS_REVIEW, card=at | {"chat_href": "/chats/three"})
    own = _row(1, NEEDS_YOU, NEEDS_ANSWER, card=at | {"chat_href": "/chats/epic"})
    epic = replace(own, lead=asks, children=(asks, merge))
    first, then = (work_chats.chat_row(replace(epic, lead=lead)) for lead in (asks, merge))
    assert (first.chat_href, then.chat_href) == ("/chats/two", "/chats/three")
    assert first.href == then.href == own.card.href
    assert first.revision != then.revision and first.star_revision != then.star_revision
    waits = work_chats.chat_row(replace(epic, section=QUIET, attention=None))
    assert waits.chat_href == "/chats/epic"

    ids = (own.card.work_id, asks.card.work_id)
    before, after = NOW - timedelta(minutes=1), NOW + timedelta(minutes=1)

    def unread(row, *opened):
        return work_chats.chat_row(
            row, opened={k: at for k, at in zip(ids, opened, strict=True) if at}
        ).unread

    stopped = replace(epic, unseen=True, stopped_at=NOW)
    for row in (epic, stopped):
        assert unread(row, before, None) and unread(row, before, before)
        # Opening either Work reads it.
        assert not unread(row, before, after) and not unread(row, after, before)
    # Opening the sub-issue rebuilds the page at once for its stop alone, as for a plain Work.
    front = SimpleNamespace(front=front_sections([stopped]))
    assert all(_shown_as_new(front, work_id) for work_id in ids)
    assert not _shown_as_new(front, merge.card.work_id)
    # The epic's own later reply waits until the row opens the epic's chat again.
    said = replace(epic, card=replace(epic.card, said_at=after + timedelta(minutes=1)))
    assert not unread(said, before, after)
    assert unread(replace(said, section=QUIET, attention=None), before, after)


def test_a_reply_after_the_last_look_is_unread_until_the_work_is_opened():
    told = {"said": "Done, have a look.", "said_at": NOW}
    row = _row(1, FINISHED, card=told)
    key = row.card.work_id

    def unread(opened):
        return work_chats.chat_row(row, opened=opened).unread

    assert unread({key: NOW - timedelta(minutes=1)})
    assert not unread({key: NOW + timedelta(minutes=1)})
    # Never opened: a finished Work is not news, or a new deck would be all unread.
    assert not unread({})
    # A working one is not unread: it says more every minute.
    running = work_chats.chat_row(_row(1, card=told), opened={key: NOW - timedelta(minutes=1)})
    assert running.state == work_chats.RUN and not running.unread
    # A stop the person has not seen is unread on its own (#2283).
    assert work_chats.chat_row(_row(1, NEEDS_YOU, NEEDS_REVIEW, unseen=True)).unread
    # Marked read since the last pass built the row: read at once, but not for an earlier mark.
    stop = _row(1, NEEDS_YOU, NEEDS_REVIEW, unseen=True, stopped_at=NOW)
    for minutes, unread_still in ((0, False), (-1, True)):
        chat = work_chats.chat_row(stop, opened={key: NOW + timedelta(minutes=minutes)})
        assert (chat.unread, chat.unseen) == (unread_still, unread_still)
    # "Mark all read" reads up to the later of the two, and the row is drawn again for it.
    before = {key: NOW - timedelta(minutes=1)}
    for minutes, newest in ((-5, NOW), (5, NOW + timedelta(minutes=5))):
        at = NOW + timedelta(minutes=minutes)
        stopped = _row(1, NEEDS_YOU, NEEDS_REVIEW, card=told, unseen=True, stopped_at=at)
        assert work_chats.chat_row(stopped, opened=before).newest == newest
    later = _row(1, FINISHED, card=told | {"said_at": NOW + timedelta(seconds=1)})
    drawn = [work_chats.chat_row(r, opened=before) for r in (row, later)]
    assert drawn[0].revision != drawn[1].revision
    assert work_chats.chat_row(row, opened={key: NOW}).newest is None


def test_what_the_work_last_said_is_its_own_agents_first_sentence():
    def chat(key, text, minutes, **fields):
        at = NOW - timedelta(minutes=minutes)
        return WorkChat(key, key, key, f"/chats/{key}", False, at, (), last_text=text, **fields)

    own = chat(
        "own",
        "**Merged** and live. More detail follows here.",
        5,
        said_at=NOW - timedelta(minutes=5),
    )
    card = build_work_card(
        WORK, issue=None, title="Work", chats=(own, chat("rev", "PASS.", 1, reviewer=True))
    )
    assert card.said == "Merged and live."
    assert card.said_at == own.said_at
    # A person writes in its other chat: what this one answered still stands.
    asked = chat("other", "An older answer.", 1)
    card = build_work_card(WORK, issue=None, title="Work", chats=(asked, own))
    assert (card.said, card.said_at) == ("Merged and live.", own.said_at)
    newer = chat("newer", "Newer.", 2, said_at=NOW - timedelta(minutes=2))
    card = build_work_card(WORK, issue=None, title="Work", chats=(asked, own, newer))
    assert card.said == "Newer."
    card = build_work_card(WORK, issue=None, title="Work", chats=(asked,))
    assert (card.said, card.said_at) == ("An older answer.", None)
    # The older page's rows do not move for it.
    assert replace(card, said="Other", said_at=None).revision == card.revision
    assert build_work_card(WORK, issue=None, title="Work").said == ""


# --- the page and its stream -----------------------------------------------------------------


def test_opening_a_work_reads_its_reply_and_redraws_the_open_pages(tmp_path):
    from agentdeck.web.work_view import chats_front, note_work_opened

    app = _app(tmp_path)
    _add(
        app,
        "claude_code:test:worker",
        WORK,
        last_role="agent",
        last_text="It is live.",
        last_message_at=datetime.now(UTC),
    )
    _closed(app, {WORK.number: NOW - timedelta(hours=2)})
    client = _client(app)
    app.state.control_db.note_work_opened([WORK.work_id], NOW - timedelta(hours=1))
    html = client.get("/").text
    overview = app.state.work_overview.overview
    (row,) = chats_front(app, overview)
    assert row.unread and "data-ch-unread" in html and "It is live." in html

    published = []
    app.state.app_state.bus.publish = lambda topic, *a, **k: published.append(topic)
    note_work_opened(app, WORK.work_id)
    assert published == ["works"]
    (row,) = chats_front(app, overview)
    assert not row.unread
    # Read already: nothing to redraw.
    note_work_opened(app, WORK.work_id)
    assert published == ["works"]


def test_mark_all_read_stops_at_what_each_row_showed(tmp_path):
    from agentdeck.web.work_view import chats_front

    now = datetime.now(UTC)
    app = _app(tmp_path)
    works = (STORE, BAZAAR, DECK)
    for number, work in enumerate(works):
        said = now - timedelta(minutes=10)
        _add(app, f"claude_code:test:worker{number}", work, last_role="agent",
             last_text="Done.", last_message_at=said, last_activity=said)  # fmt: skip
    _closed(app, {work.number: now - timedelta(hours=2) for work in works})
    client = _client(app)
    app.state.control_db.note_work_opened([w.work_id for w in works], now - timedelta(hours=1))
    html = client.get("/").text
    shown = dict(re.findall(r'data-work-id="([^"]+)"[^>]*data-ch-unread="([^"]+)"', html))
    assert len(shown) == 3
    # One is drawn before its agent's newest reply, and one is not on the list that was marked.
    old, left_out, read = (next(k for k in shown if k == w.work_id.lower()) for w in works)
    shown[old] = (now - timedelta(minutes=11)).isoformat()
    marks = {key: shown[key] for key in (old, read)}

    published = []
    app.state.app_state.bus.publish = lambda topic, *a, **k: published.append(topic)
    form = {"work_id": [*marks, "nonsense"], "up_to": [*marks.values(), "never"]}
    assert client.post("/works/seen", data=form).status_code == 200
    assert published == ["works"]  # one redraw for them all
    rows = {row.work_id.lower(): row for row in chats_front(app, app.state.work_overview.overview)}
    assert {key for key, row in rows.items() if row.unread} == {old, left_out}
    # A clock ahead of the deck's does not read what is still to come.
    ahead = {"work_id": [read], "up_to": [(now + timedelta(days=1)).isoformat()]}
    assert client.post("/works/seen", data=ahead).status_code == 200
    assert max(app.state.control_db.works_opened().values()) <= datetime.now(UTC)
    # One of them cannot be written: the page hears it, none is marked and nothing is redrawn.
    control, before = app.state.control_db, app.state.control_db.works_opened()
    with control._conn:
        control._conn.execute(
            "CREATE TRIGGER refuse BEFORE INSERT ON work_opened WHEN NEW.work_id = "
            f"'{DECK.work_id}' BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    published.clear()
    both = {"work_id": [left_out, read], "up_to": [datetime.now(UTC).isoformat()] * 2}
    assert client.post("/works/seen", data=both).status_code == 503
    assert control.works_opened() == before and published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
async def test_mark_all_read_knows_a_reply_that_came_before_the_press(
    tmp_path, monkeypatch, stopped
):
    from test_work_stops import _deck as stopped_deck
    from test_work_stops import _pretend_it_left

    from agentdeck.web import work_view

    now = datetime.now(UTC)
    app = stopped_deck(tmp_path, monkeypatch) if stopped else _app(tmp_path)
    control, service = app.state.control_db, app.state.work_overview

    def reply(at):
        _add(app, "claude_code:test:worker", WORK, last_role="agent", last_text="Done.",
             last_message_at=at, last_activity=at)  # fmt: skip

    def row():
        return work_view.chats_front(app, service.overview)[0]

    reply(now - timedelta(minutes=10))
    if stopped:
        await service.refresh()
        _pretend_it_left(app, WORK.work_id)
    else:
        _closed(app, {WORK.number: now - timedelta(hours=2)})
        control.note_work_opened([WORK.work_id], now - timedelta(hours=1))
    await service.refresh()
    assert row().unread and row().unseen is stopped
    marks = {WORK.work_id: row().newest}

    drawn = []  # what each redraw of the pages shows

    def publish(topic, *_args, **_kwargs):
        if topic == "works":
            drawn.append(row().unread)

    app.state.app_state.bus.publish = publish
    # The overview cannot be rebuilt: nothing is marked.
    before = control.works_opened()
    with monkeypatch.context() as broken:

        async def fail(*_args, **_kwargs):
            raise RuntimeError("no overview")

        broken.setattr(work_view, "load_work_overview", fail)
        assert not await work_view.note_works_read(app, marks)

        async def scanning(_app):
            return False

        broken.setattr(work_view, "sessions_scanned", scanning)
        assert not await work_view.note_works_read(app, marks)
    assert control.works_opened() == before and drawn == []
    # The agent answers after the page was drawn, and no pass has seen it when the press comes.
    reply(datetime.now(UTC))
    assert await work_view.note_works_read(app, marks)
    assert drawn and all(drawn) and row().unread
    # The page has that reply now, so pressing again reads the Work.
    assert await work_view.note_works_read(app, {WORK.work_id: row().newest})
    assert not row().unread


@pytest.mark.parametrize(
    ("chat", "shown", "other", "unread"),
    [
        ("worker", 0, None, False),  # its newest reply was on screen
        ("worker", -20, None, True),  # it came after the last one seen
        ("worker", 0, -5, True),  # its other chat answered meanwhile, unseen
        ("worker", 0, -90, False),  # that answer was there when the Work was opened
        ("elsewhere", 0, None, True),  # another Work's chat was on screen
        ("worker", None, None, True),  # no time at all
    ],
)
def test_leaving_a_chat_reads_only_the_replies_that_were_on_screen(
    tmp_path, chat, shown, other, unread
):
    from agentdeck.web.work_view import chats_front

    now = datetime.now(UTC)
    replied = now - timedelta(minutes=10)
    app = _app(tmp_path)

    def reply(key, at):
        _add(
            app,
            f"claude_code:test:{key}",
            WORK,
            last_role="agent",
            last_text="It is live.",
            last_message_at=at,
            last_activity=at,
        )

    reply("worker", replied)
    if other is not None:
        reply("other", now + timedelta(minutes=other))
    _closed(app, {WORK.number: now - timedelta(hours=2)})
    client = _client(app)
    app.state.control_db.note_work_opened([WORK.work_id], now - timedelta(minutes=60))
    client.get("/")
    stamp = "nonsense" if shown is None else (replied + timedelta(minutes=shown)).isoformat()
    form = {"work_id": WORK.work_id, "session_key": f"claude_code:test:{chat}", "shown": stamp}
    assert client.post("/works/seen", data=form | {"ago": "900"}).status_code == 200
    (row,) = chats_front(app, app.state.work_overview.overview)
    assert row.unread is unread


@pytest.mark.parametrize(
    ("category", "after", "unseen"),
    [
        (NEEDS_ANSWER, 5, False),  # the message on screen is what asks
        (NEEDS_ANSWER, 300, True),  # something else asked, later
        (NEEDS_REVIEW, 5, True),  # the chat does not say it
        (NEEDS_REVIEW, 300, True),
        (NEEDS_REVIEW, -3600, False),  # it was there when the Work was opened
    ],
)
def test_leaving_a_chat_keeps_a_stop_it_did_not_show(tmp_path, category, after, unseen):
    from agentdeck.work_stops import WorkStop, is_unseen

    now = datetime.now(UTC)
    replied = now - timedelta(minutes=10)
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK, last_role="agent", last_text="Which one?",
         last_message_at=replied, last_activity=replied)  # fmt: skip
    client = _client(app)
    client.get("/")
    control = app.state.control_db
    (card,) = app.state.work_overview.overview.cards
    stop = WorkStop(card.work_id, category, replied + timedelta(seconds=after))
    control.save_work_stops([stop], forget_before=now - timedelta(days=9))
    control.note_work_opened([WORK.work_id], now - timedelta(minutes=30))
    form = {"work_id": WORK.work_id, "session_key": "claude_code:test:worker"}
    form |= {"shown": replied.isoformat(), "ago": "900"}
    assert client.post("/works/seen", data=form).status_code == 200
    assert is_unseen(stop, control.works_opened()[card.work_id]) is unseen


def test_opening_and_leaving_a_sub_issues_chat_reads_its_epics_row(tmp_path):
    """#5793, through the real pages: the epic's row opens the sub-issue's chat, opening it
    reads the row, and so does a reply seen there, but not one that came after."""
    from agentdeck.web.work_view import chats_front

    now = datetime.now(UTC)
    app = _app(tmp_path)
    epic, part = WORK, replace(WORK, number=WORK.number + 1)
    api = f"https://api.github.com/repos/{WORK.repository}/issues/{WORK.number}"
    records = {
        epic.number: {"title": "The epic", "state": "open", "is_pr": False,
                      "subIssues": {"total": 1, "completed": 0}},
        part.number: {"title": "A part", "state": "open", "is_pr": False, "parent": api},
    }  # fmt: skip
    app.state.issues.cached_issues = lambda refs: {
        ref: records[ref[1]] for ref in refs if ref[1] in records
    }

    async def unchanged(_refs):
        return False

    app.state.issues.refresh_stale_issue_records = unchanged

    def reply(key, work, at):
        _add(app, f"claude_code:test:{key}", work, last_role="agent", last_text="Which one?",
             last_message_at=at, last_activity=at)  # fmt: skip

    reply("epic", epic, now - timedelta(hours=3))
    reply("part", part, now - timedelta(minutes=10))
    _attention(app, _insight("claude_code:test:part"))
    client = _client(app)
    client.get("/")  # the first pass counts what already waits as seen

    def row():
        asyncio.run(app.state.work_overview.refresh())
        (found,) = chats_front(app, app.state.work_overview.overview)
        return found

    reply("part", part, datetime.now(UTC))
    shown = row()
    assert shown.work_id == epic.work_id and shown.state in {work_chats.ASK, work_chats.STUCK}
    path = app.state.app_state.chat_path_for_session
    assert shown.unread and shown.chat_href == path("claude_code:test:part")
    assert shown.chat_href != path("claude_code:test:epic")
    assert client.get(shown.chat_href).status_code == 200
    assert not row().unread

    at = datetime.now(UTC)
    reply("part", part, at)
    assert row().unread
    form = {"work_id": epic.work_id, "session_key": "claude_code:test:part", "ago": "0"}
    early = form | {"shown": (at - timedelta(minutes=5)).isoformat()}
    assert client.post("/works/seen", data=early).status_code == 200
    assert row().unread
    assert client.post("/works/seen", data=form | {"shown": at.isoformat()}).status_code == 200
    assert not row().unread


def test_a_link_to_a_group_lists_what_the_old_page_has_in_it():
    waits = _row(1)
    waits = replace(waits, status=replace(waits.status, kind=WAITING_JOB, headline="Waiting"))
    star = {"starred": True}
    quiet = _row(2, QUIET, card=star)
    done = _row(3, FINISHED, card={"finished_at": NOW - timedelta(hours=1)})
    ended = NOW - timedelta(days=60)
    long_ago = _row(4, FINISHED, card=star | {"finished_at": ended, "last_activity": ended})
    front = front_sections([waits, quiet, done, long_ago], now=NOW)
    rows = {row.title: row for row in work_chats.chat_rows(front)}
    assert {title: row.group for title, row in rows.items()} == {
        "Work 1": "wait",
        "Work 2": "",  # it says it waits too, but only its star lists it
        "Work 3": "done",
        "Work 4": "",
    }
    assert rows["Work 2"].state == work_chats.WAIT and rows["Work 4"].state == work_chats.DONE


def test_a_row_nothing_moved_on_for_two_days_is_quiet_unless_it_is_the_persons_or_works():
    """#6047: only what waits, is parked or is finished folds, and never with news in it."""

    def quiet(hours, section=IN_PROGRESS, category="", kind="", reply=False, **left):
        moved = NOW - timedelta(hours=hours)
        card = {"last_activity": moved} | ({"said_at": moved} if reply else {}) | left
        if section == FINISHED:
            card["finished_at"] = moved
        row = _row(1, section, category, card=card)
        if kind:
            row = replace(row, status=replace(row.status, kind=kind))
        front = front_sections([row], now=NOW)
        opened = {row.card.work_id: moved - timedelta(hours=1)}
        (shown,) = work_chats.chat_rows(front, opened=opened)
        return shown.quiet

    for kind in (WAITING_JOB, PARKED_WAIT, LIVE_CHECKING):
        assert quiet(49, kind=kind) and not quiet(47, kind=kind), kind
        assert not quiet(49, kind=kind, reply=True), kind
        # Its agent left the person a step, which the row's foot says.
        assert not quiet(49, kind=kind, for_person="1 step", for_person_count=1), kind
    assert quiet(49, FINISHED) and not quiet(47, FINISHED)
    assert not quiet(49) and not quiet(49, kind=IN_TESTING)
    for category in (NEEDS_ANSWER, NEEDS_REVIEW, ISSUE_CLOSED):
        assert not quiet(49, NEEDS_YOU, category), category


def test_an_older_row_says_its_issue_is_still_open(tmp_path):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK, last_activity=NOW - timedelta(days=30))
    record = {"title": "Issue", "state": "OPEN"}
    app.state.issues.cached_issues = lambda refs: {ref: dict(record) for ref in refs}
    client = _client(app)
    client.get("/")
    assert "data-older-open" in client.get("/works/finished?look=chats").text
    record["state"] = "CLOSED"
    older = client.get("/works/finished?look=chats").text
    assert _older_ids(older) == [WORK.work_id] and "data-older-open" not in older


def test_show_older_answers_in_the_look_of_the_page_that_asks(tmp_path):
    app = _app(tmp_path)
    _add(app, "claude_code:test:worker", WORK, last_activity=NOW - timedelta(days=30))
    client = _client(app)
    page = client.get("/").text
    assert page.count("""hx-vals='{"look": "chats"}'""") == 2
    older = client.get("/works/finished?look=chats").text
    assert _older_ids(older) == [WORK.work_id] and "ch-row" in older
    # It is not a live row, so it does not order the project tabs, and it opens its Work page.
    assert "data-work-active" not in older and "data-chat-href" not in older
    # The old page, open in another tab, still gets its own rows.
    older = client.get("/works/finished").text
    assert _older_ids(older) == [WORK.work_id] and "ch-row" not in older


@pytest.mark.asyncio
async def test_the_stream_sends_the_rows_and_a_held_one_as_a_stub(tmp_path):
    import agentdeck.web.routes_sse as sse

    app = _deck(tmp_path)
    await app.state.work_overview.refresh()

    class _Request:
        def __init__(self):
            self.app = app
            self.query_params = {"view": "works-chats"}
            self.headers = {}
            self.cookies = {}
            self.url = httpx.URL("http://deck/events?view=works-chats")

        async def is_disconnected(self):
            return False

    async def pushed(stream) -> str:
        while True:
            chunk = await asyncio.wait_for(anext(stream), 5)
            if "event: works-chats\n" in chunk:
                return chunk.split("event: works-chats\n", 1)[1].split("event: ", 1)[0]

    stream = sse._stream(_Request())
    try:
        first = await pushed(stream)
        assert first.count('class="fr ch-row') == 3
        # Every row shows its issue number under its face (#5913).
        for work in (DECK, BAZAAR, STORE):
            assert f'<span class="ch-num">#{work.number}</span>' in first
        # One Work changes: it alone is sent whole, the others by name.
        _closed(app, {DECK.number: NOW})
        _add(
            app,
            "claude_code:test:worker0",
            DECK,
            thinking=False,
            last_activity=NOW,
            last_role="agent",
            last_text="All done.",
            last_message_at=NOW,
        )
        await app.state.work_overview.refresh()
        second = await pushed(stream)
        assert second.count('class="fr ch-row') == 1
        assert all(work.work_id.lower() in second for work in (DECK, BAZAAR, STORE))
    finally:
        await stream.aclose()


# --- in a browser ----------------------------------------------------------------------------


async def _shot(page, name: str) -> None:
    if folder := os.environ.get("AGENTDECK_SCREENSHOT_DIR"):
        await page.screenshot(path=os.path.join(folder, f"issue-5763-{name}.png"))


@pytest.mark.browser
@pytest.mark.asyncio
async def test_mark_all_read_empties_the_unread_list_of_what_it_shows(tmp_path):
    from conftest import async_playwright
    from test_web import _live_server

    app = _deck(tmp_path)
    said = NOW - timedelta(minutes=10)
    for number, work in ((2, STORE), (1, BAZAAR)):
        _add(app, f"claude_code:test:worker{number}", work, last_activity=said, last_role="agent",
             last_text="All shipped.", last_message_at=said)  # fmt: skip
    _closed(app, {work.number: NOW - timedelta(hours=2) for work in (STORE, BAZAAR)})
    before = NOW - timedelta(hours=1)
    app.state.control_db.note_work_opened([STORE.work_id, BAZAAR.work_id], before)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + "/")
        button = page.locator("[data-ch-read]")
        count = page.locator('[data-ch-pick="unread"] [data-ch-count]')
        assert await count.text_content() == "2" and not await button.is_visible()
        await page.locator('[data-ch-pick="unread"]').click()
        assert await button.is_visible()
        await _shot(page, "mark-all-read")
        # A failed press says so and marks nothing.
        await page.route("**/works/seen", lambda route: route.fulfill(status=503))
        await button.click()
        await page.get_by_text("Not marked, try again").wait_for()
        assert await count.text_content() == "2"
        await page.unroute("**/works/seen")
        # Only what is listed: the other project's stays unread.
        await page.locator('[data-project-tab="bazaar"]').click()
        # The server holds a newer reply than this row has drawn: the Work stays unread here too.
        row = page.locator(f'#works-chats [data-work-id="{BAZAAR.work_id.lower()}"]')
        drawn = await row.get_attribute("data-ch-unread")
        older = (said - timedelta(minutes=5)).isoformat()
        await row.evaluate("(r, at) => { r.dataset.chUnread = at; }", older)
        async with page.expect_response("**/works/seen") as answer:
            await button.click()
        assert (await answer.value).status == 200
        await page.get_by_text("Mark all read", exact=True).wait_for()
        assert await row.locator(".ch-dot").is_visible() and await count.text_content() == "1"
        await row.evaluate("(r, at) => { r.dataset.chUnread = at; }", drawn)
        await button.click()
        await page.locator("#chats-none").wait_for(state="visible")
        assert not await button.is_visible()
        await page.locator('[data-ch-pick="all"]').click()
        await page.wait_for_function(
            "() => document.querySelector('[data-ch-pick=unread] [data-ch-count]')"
            ".textContent === '1'"
        )
        opened = {k.lower(): at for k, at in app.state.control_db.works_opened().items()}
        assert opened[BAZAAR.work_id.lower()] == said
        assert opened[STORE.work_id.lower()] == before
        await browser.close()


async def _finger(page):
    touch = await page.context.new_cdp_session(page)

    async def swipe(target, *xs, down=0, lift=True):
        """A finger's own path, as the browser sees it: taps and scrolls come of it too."""
        box = await target.bounding_box()
        y = box["y"] + box["height"] / 2
        for step, x in enumerate(xs):
            point = {"x": x, "y": y + down * step}
            kind = "touchMove" if step else "touchStart"
            await touch.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [point]})
        if lift:
            await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

    return touch, swipe


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_swipe_to_the_left_reads_a_row_and_to_the_right_opens_its_work(
    tmp_path, monkeypatch
):
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web import work_view

    app = _deck(tmp_path)
    said, before = NOW - timedelta(minutes=10), NOW - timedelta(hours=1)
    for number, work in ((2, STORE), (1, BAZAAR)):
        _add(app, f"claude_code:test:worker{number}", work, last_activity=said, last_role="agent",
             last_text="All shipped.", last_message_at=said)  # fmt: skip
    _closed(app, {work.number: NOW - timedelta(hours=2) for work in (STORE, BAZAAR)})
    control = app.state.control_db
    control.note_work_opened([STORE.work_id, BAZAAR.work_id], before)
    control.star_work(DECK.work_id)
    await app.state.work_overview.refresh()

    def read(work):
        return {k.lower(): at for k, at in control.works_opened().items()}[work.work_id.lower()]

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844},
            service_workers="block",
            has_touch=True,
            is_mobile=True,
        )
        await page.goto(base + "/")
        touch, swipe = await _finger(page)

        def row(work):
            return page.locator(f'#works-chats [data-work-id="{work.work_id.lower()}"]')

        store, bazaar = row(STORE), row(BAZAAR)
        count = page.locator('[data-ch-pick="unread"] [data-ch-count]')
        assert await count.text_content() == "2"
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)

        # Too short, mostly down, turned back, or on a row with nothing unread: nothing happens.
        quiet = page.locator("#works-chats .ch-row:not(.ch-unread)").first
        for target, xs, down in (
            (store, (300, 280, 250), 0),
            (store, (300, 260, 210), 80),
            (store, (300, 260, 200, 295), 0),
            (store, (200, 160, 120, 290), 0),
            (store, (300, 260, 150, 210), 0),  # gone back, though still far enough out
            (store, (80, 120, 230, 170), 0),
            (quiet, (300, 260, 200), 0),
        ):
            await swipe(target, *xs, down=down)
        assert await count.text_content() == "2" and page.url == base + "/"
        assert not any("/works/seen" in url for url in posts)

        # It cannot be saved: the row says so and stays unread.
        await page.route("**/works/seen", lambda route: route.fulfill(status=503))
        await swipe(store, 300, 260, 200, lift=False)
        # A push came under the finger: the row is drawn again as it lifts, and that one says it.
        await store.evaluate(
            "r => { r._agentdeckOwed = r.cloneNode(true);"
            " r._agentdeckOwed.classList.remove('fr-swiping', 'fr-swipe-ready');"
            " r._agentdeckOwed.removeAttribute('style'); r._old = true; }"
        )
        await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        await page.locator('.ch-row[data-ch-mark="failed"]').wait_for()
        assert await store.evaluate("r => !r._old")
        assert await store.locator(".ch-dot").is_visible() and read(STORE) == before
        await page.unroute("**/works/seen")

        # Leaving with one save on its way: the row that waits behind it goes too.
        held = []
        await page.route("**/works/seen", lambda route: held.append(route))
        for target in (store, bazaar):
            await swipe(target, 300, 260, 200)
            await target.and_(page.locator('[data-ch-mark="saving"]')).wait_for()
        await page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        async with asyncio.timeout(10):
            while len(held) < 2:
                await page.wait_for_timeout(20)
        for route in held:
            await route.fulfill(status=503)
        # Neither was saved, and nobody saw it. Back on the list both are tried again and say so,
        # once: the next load has nothing more to say.
        await page.unroute("**/works/seen")
        await page.route("**/works/seen", lambda route: route.fulfill(status=503))
        await page.goto(base + "/works")
        await page.goto(base + "/")
        for target in (store, bazaar):
            await target.and_(page.locator('[data-ch-mark="failed"]')).wait_for()
        assert read(STORE) == before and read(BAZAAR) == before
        # The same when the page opens before the first list: its stream brings the rows.
        held.clear()
        await page.unroute("**/works/seen")
        await page.route("**/works/seen", lambda route: held.append(route))
        # The bazaar's first save comes through, while a second swipe of it, up to another reply,
        # waits. That one is lost as the page is left, and its row shows a different reply after.
        await swipe(bazaar, 300, 260, 200)
        await bazaar.and_(page.locator('[data-ch-mark="saving"]')).wait_for()
        await bazaar.evaluate(
            "r => { r.removeAttribute('data-ch-mark');"
            " r.setAttribute('data-ch-unread', '2026-01-01T00:00:00+00:00'); }"
        )
        for target in (bazaar, store):
            await swipe(target, 300, 260, 200)
        for status, sent in ((204, 1), (503, 2)):
            async with asyncio.timeout(10):
                while len(held) < sent:
                    await page.wait_for_timeout(20)
            if sent == 2:
                await page.evaluate("window.dispatchEvent(new Event('pagehide'))")
            await held[-1].fulfill(status=status)
        await store.and_(page.locator('[data-ch-mark="failed"]')).wait_for()
        await page.unroute("**/works/seen")
        await page.route("**/works/seen", lambda route: route.fulfill(status=503))
        await page.goto(base + "/works")
        release, load = asyncio.Event(), work_view.load_work_overview

        async def blocked(*args, **kwargs):
            await release.wait()
            return await load(*args, **kwargs)

        monkeypatch.setattr(work_view, "load_work_overview", blocked)
        app.state.work_overview.overview = None
        posts.clear()
        try:
            await page.goto(base + "/")
            assert await page.get_by_text("Loading Works…").is_visible()
            assert not await store.count()
        finally:
            release.set()
        for target in (store, bazaar):
            await target.and_(page.locator('[data-ch-mark="failed"]')).wait_for()
        # Only the store's still shows what was swiped, so only that one was tried again.
        assert len([url for url in posts if "/works/seen" in url]) == 1
        assert read(STORE) == before and read(BAZAAR) == before
        await page.unroute("**/works/seen")
        posts.clear()
        await page.reload()
        assert await count.text_content() == "2"
        assert not any("/works/seen" in url for url in posts)

        # The label is uncovered under the finger, then both rows swiped in turn are read.
        await swipe(store, 300, 260, 200, lift=False)
        await page.locator(".ch-row.fr-swipe-ready").wait_for()
        label = "r => getComputedStyle(r, '::before').content"
        assert await store.evaluate(label) == '"Mark read"'
        await _shot(page, "swipe-read")
        await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        await swipe(bazaar, 300, 200)  # a fast one, sampled at its ends
        await page.wait_for_function(
            "() => !document.querySelector('#works-chats .ch-unread')", timeout=15000
        )
        assert read(STORE) == said and read(BAZAAR) == said
        # No swipe opened a row or stepped the project tabs.
        assert page.url == base + "/"
        hidden = "() => localStorage.getItem('agentdeck-front-hidden-projects')"
        assert await page.evaluate(hidden) in (None, "{}")

        # The faces above the list scroll under a finger instead.
        strip = page.locator("#works-chats-starred")
        await strip.evaluate(
            "s => { for (let i = 0; i < 9; i += 1) s.append(s.children[0].cloneNode(true)); }"
        )
        await swipe(strip.locator(".ch-star").nth(1), 300, 260, 200, 120)
        await page.wait_for_function(
            "() => document.getElementById('works-chats-starred').scrollLeft > 0"
        )
        # To the right the Work's page opens, read or not.
        await swipe(store, 100, 150, 200)
        await page.wait_for_url(re.compile(r"/works/"))
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_swipe_to_the_left_finishes_a_work_that_waits_for_nothing_else(
    tmp_path, monkeypatch
):
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_signoff import _closed_works, _releases

    _releases(monkeypatch)
    app, _records, (seen, starred, opened) = _closed_works(tmp_path, monkeypatch, 3)
    control = app.state.control_db
    control.star_work(starred.work_id)
    # A new deck takes every stop as seen; these two are new.
    await app.state.work_overview.refresh()
    with control._conn:
        control._conn.executemany(
            "DELETE FROM work_opened WHERE work_id = ?", [(starred.work_id,), (opened.work_id,)]
        )
    real = work_story.FrontRow.finish.fget
    asks = "o/store#9 is still open. Finish anyway?"
    monkeypatch.setattr(work_story.FrontRow, "finish", property(
        lambda row: replace(real(row), confirm=asks)
        if row.actor.work_id == opened.work_id else real(row)
    ))  # fmt: skip
    await app.state.work_overview.refresh()

    def finished():
        return {wid for wid, (_, at) in control.work_signoffs().items() if at}

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844},
            service_workers="block",
            has_touch=True,
            is_mobile=True,
        )
        await page.goto(base + "/")
        touch, swipe = await _finger(page)

        def row(work):
            return page.locator(f'#works-chats [data-work-id="{work.work_id}"]')

        async def label(work):
            await swipe(row(work), 300, 260, 200, lift=False)
            await page.locator(".ch-row.fr-swipe-ready").wait_for()
            return await row(work).evaluate("r => getComputedStyle(r, '::before').content")

        async def lift():
            await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

        assert await page.locator("#works-chats .ch-unread").count() == 2
        # One with an open pull request has a question left: its swipe only reads it.
        assert await label(opened) == '"Mark read"'
        await lift()
        await page.wait_for_function(
            'id => !document.querySelector(`#works-chats [data-work-id="${id}"].ch-unread`)',
            arg=opened.work_id,
        )
        assert finished() == set()

        # A refusal is said on the row, which stays as it was.
        await page.route("**/works/finish-all", lambda route: route.fulfill(status=409))
        await swipe(row(seen), 300, 260, 200)
        await page.locator('.ch-row[data-ch-mark="failed"]').wait_for()
        says = "r => getComputedStyle(r.querySelector('.ch-says'), '::before').content"
        assert "Not finished" in await row(seen).evaluate(says)
        assert finished() == set()
        # The page is left before the answer: coming back says it did not go through, and nothing
        # is finished unseen.
        await page.unroute("**/works/finish-all")
        held, posts = [], []
        await page.route("**/works/finish-all", lambda route: held.append(route))
        await page.reload()
        await swipe(row(seen), 300, 260, 200)
        async with asyncio.timeout(10):
            while not held:
                await page.wait_for_timeout(20)
        await page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        await held[0].fulfill(status=503)
        await page.locator('.ch-row[data-ch-mark="failed"]').wait_for()
        await page.goto(base + "/works")
        await page.unroute("**/works/finish-all")
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        await page.goto(base + "/")
        await page.locator('.ch-row[data-ch-mark="failed"]').wait_for()
        assert "Not finished" in await row(seen).evaluate(says)
        assert finished() == set() and not any("/works/finish-all" in url for url in posts)

        # Read already, or unread and starred: both are finished, and none is left unread.
        assert await label(seen) == '"Finish"'
        await _shot(page, "swipe-finish")
        await lift()
        await swipe(row(starred), 300, 260, 200)
        for work in (seen, starred):
            await page.locator(
                f'#works-chats [data-work-id="{work.work_id}"][data-ch-state="done"]'
            ).wait_for(timeout=15000)
        assert finished() == {seen.work_id, starred.work_id}
        assert await page.locator("#works-chats .ch-unread").count() == 0
        assert page.url == base + "/"
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_quiet_rows_fold_and_a_chip_and_the_search_still_find_them(tmp_path):
    """#6047: two days without a move, and the row is one tap away rather than in the list."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _deck(tmp_path)
    long_ago = NOW - timedelta(days=4)
    _add(app, "claude_code:test:worker2", STORE, last_activity=long_ago)
    _closed(app, {STORE.number: long_ago})
    await app.state.work_overview.refresh()
    store, bazaar, deck = (work.work_id.lower() for work in (STORE, BAZAAR, DECK))
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        await page.wait_for_function("() => window.__sseOpen === true")

        async def shown() -> set[str]:
            return set(
                await page.locator("#works-chats .ch-row").evaluate_all(
                    "rows => rows.filter(r => r.getClientRects().length).map(r => r.dataset.workId)"
                )
            )

        fold = page.locator("#chats-quiet")
        assert await shown() == {bazaar, deck}
        assert await fold.inner_text() == "Show 1 quiet chat"
        await _shot(page, "quiet-folded")

        # The search looks among the folded rows too.
        await page.locator("[data-find-open]").click()
        await page.locator("#front-find-input").fill(f"#{STORE.number}")
        await page.wait_for_function(
            "() => document.querySelector('#front-bar').classList.contains('finding')"
        )
        assert await shown() == {store} and not await fold.is_visible()
        await page.locator("[data-find-close]").click()
        assert await shown() == {bazaar, deck}

        # The count is the chosen project's.
        await page.locator('[data-project-tab="bazaar"]').click()
        assert await shown() == {bazaar} and not await fold.is_visible()
        await page.locator('[data-ch-pick="all"]').click()

        # Opened, it holds through a push.
        await fold.click()
        assert await shown() == {store, bazaar, deck}
        assert await fold.inner_text() == "Hide 1 quiet chat"
        assert await fold.get_attribute("aria-expanded") == "true"
        await _shot(page, "quiet-open")
        _closed(app, {work.number: long_ago for work in (STORE, BAZAAR)})
        _add(app, "claude_code:test:worker1", BAZAAR, last_activity=long_ago)
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            "() => document.querySelector('#chats-quiet').textContent === 'Hide 2 quiet chats'"
        )
        assert await shown() == {store, bazaar, deck}
        await fold.click()
        assert await shown() == {deck}
        assert await fold.inner_text() == "Show 2 quiet chats"
        # So does a group's own link.
        await page.evaluate("location.hash = 'front-group-finished'")
        await page.wait_for_function(
            "() => document.querySelector('#front-chats').dataset.chShow === 'done'"
        )
        assert await shown() == {store, bazaar} and not await fold.is_visible()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_chips_narrow_the_list_and_hold_through_a_push(tmp_path):
    from conftest import async_playwright
    from test_web import _live_server

    app = _deck(tmp_path)
    _add(
        app,
        "claude_code:test:worker2",
        STORE,
        last_activity=NOW - timedelta(minutes=10),
        last_role="agent",
        last_text="All shipped.",
        last_message_at=NOW - timedelta(minutes=10),
    )
    _closed(app, {STORE.number: NOW - timedelta(hours=2)})
    app.state.control_db.note_work_opened([STORE.work_id], NOW - timedelta(hours=1))
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844},
            service_workers="block",
            has_touch=True,
            is_mobile=True,
        )
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        await page.wait_for_function("() => window.__sseOpen === true")

        async def shown() -> list[str]:
            return await page.locator("#works-chats .ch-row").evaluate_all(
                "rows => rows.filter(r => r.getClientRects().length).map(r => r.dataset.workId)"
            )

        def chip(key):
            return page.locator(f'[data-ch-pick="{key}"]')

        async def says(key) -> str:
            return " ".join((await chip(key).inner_text()).split())

        ids = {
            name: work.work_id.lower()
            for name, work in (("deck", DECK), ("bazaar", BAZAAR), ("store", STORE))
        }
        assert set(await shown()) == set(ids.values())
        assert await says("run") == "Working 2"
        assert await says("unread") == "Unread 1"
        await _shot(page, "test-phone")

        await chip("run").click()
        assert set(await shown()) == {ids["deck"], ids["bazaar"]}
        # A project beside it: both hold, and the counts are that project's.
        await page.locator('[data-project-tab="bazaar"]').click()
        assert await shown() == [ids["bazaar"]]
        assert await says("run") == "Working 1"
        # A push neither clears them nor shows what they leave out.
        _closed(app, {work.number: NOW - timedelta(hours=2) for work in (STORE, BAZAAR)})
        _add(
            app,
            "claude_code:test:worker1",
            BAZAAR,
            last_activity=NOW,
            last_role="agent",
            last_text="Done here.",
            last_message_at=NOW,
        )
        await app.state.work_overview.refresh()
        await page.locator("#chats-none").wait_for(state="visible")
        assert await shown() == []
        assert await says("run") == "Working"
        # All shows every project and every state again.
        await chip("all").click()
        assert set(await shown()) == set(ids.values())
        assert await chip("all").get_attribute("aria-pressed") == "true"
        assert not await page.locator("#chats-none").is_visible()

        # The search looks in the same rows.
        await page.locator("[data-find-open]").click()
        # Sent both times: the same words again after a close are a new search (#6038).
        async with page.expect_request(lambda sent: "q=%2388" in sent.url):
            await page.locator("#front-find-input").fill("#88")
        await page.wait_for_function(
            "() => [...document.querySelectorAll('#works-chats .ch-row')]"
            ".filter(r => r.getClientRects().length).length === 1"
        )
        assert await shown() == [ids["bazaar"]]
        await page.locator("[data-find-close]").click()
        # A chip stays chosen under the search: it counts what both leave, and says when
        # that is nothing.
        await chip("run").click()
        assert await shown() == [ids["deck"]] and await says("run") == "Working 1"
        await page.locator("[data-find-open]").click()
        async with page.expect_request(lambda sent: "q=%2388" in sent.url):
            await page.locator("#front-find-input").fill("#88")
        await page.locator("#chats-none").wait_for(state="visible")
        assert await shown() == []
        assert await page.locator("#front-find-note").inner_text() == "0 current Works"
        assert await chip("run").locator("[data-ch-count]").text_content() == ""
        await page.locator("[data-find-close]").click()
        assert await says("run") == "Working 1"
        assert await shown() == [ids["deck"]]

        # A link to one of the old page's groups lands on the chip that lists it.
        await page.evaluate("() => { location.hash = '#front-group-working'; }")
        await page.wait_for_function(
            "() => document.querySelector('[data-ch-pick=run]').ariaPressed === 'true'"
        )
        for group, key in (
            ("waiting", "wait"),
            ("testing", "test"),
            ("live", "live"),
            ("try", "try"),
            ("parked", "park"),
            ("finished", "done"),
        ):
            await page.evaluate(
                """([id, state]) => {
                    const row = document.querySelector(`#works-chats [data-work-id="${id}"]`);
                    if (state === 'try') row.dataset.chState = state;
                    document.querySelectorAll('#works-chats .ch-row').forEach(r => {
                        if (r === row) r.dataset.chGroup = state; else delete r.dataset.chGroup;
                    });
                }""",
                [ids["deck"], key],
            )
            await page.evaluate("group => { location.hash = '#front-group-' + group; }", group)
            await page.wait_for_function(
                "key => document.querySelector(`[data-ch-pick=${key}]`).ariaPressed === 'true'",
                arg=key,
            )
            assert await chip(key).is_visible() and (await says(key)).endswith(" 1"), group
            assert await shown() == [ids["deck"]], group
        await _shot(page, "test-linked")
        # A chip for as long as its link holds: not under another, nor back at the bare page.
        pressed = "() => document.querySelector('[data-ch-pick=all]').ariaPressed === 'true'"
        for address in ("/#front-group-nothing", "/"):
            await page.evaluate("() => { location.hash = '#front-group-finished'; }")
            await chip("done").wait_for(state="visible")
            await page.evaluate(
                """address => {
                    history.pushState(history.state, '', address);
                    dispatchEvent(new HashChangeEvent('hashchange'));
                }""",
                address,
            )
            await page.wait_for_function(pressed)
            assert not await chip("done").is_visible()
            assert set(await shown()) == set(ids.values())

        # Emptied by hand and closed before that was sent, Show older is back all the same.
        await page.locator("[data-find-open]").click()
        async with page.expect_response(lambda got: "q=%238&" in got.url):
            await page.locator("#front-find-input").fill("#8")
        await page.locator("#front-find-input").fill("")
        await page.locator("[data-find-close]").click()
        await page.locator("#front-older-more").wait_for(state="visible")
        # A search closed before it was sent stays unsent: its answer would replace the older
        # rows put in below (#6038).
        await page.locator("[data-find-open]").click()
        await page.locator("#front-find-input").fill("#8")
        await page.locator("[data-find-close]").click()
        # An older row of a project left out does not make the list look full, and the search
        # tells only of rows the chip would list.
        await page.evaluate(
            """([deck, store]) => {
                const list = document.getElementById('works-chats');
                list.querySelector(`[data-work-id="${deck}"]`).dataset.chState = 'run';
                const older = document.getElementById('front-older-rows');
                const row = list.querySelector(`[data-work-id="${store}"]`).cloneNode(true);
                row.dataset.frontIn = 'older';
                row.dataset.chState = 'try';
                older.replaceChildren(row);
            }""",
            [ids["deck"], ids["store"]],
        )
        # Nor is it sent when the search is open again by then with nothing typed, and closing
        # that one leaves the rows too.
        await page.locator("[data-find-open]").click()
        await page.wait_for_timeout(600)  # past the box's 400 ms delay
        await page.locator("[data-find-close]").click()
        assert await page.locator("#front-older-rows .ch-row").count() == 1
        await chip("try").click()
        assert not await page.locator("#chats-none").is_visible()
        await page.locator('[data-project-tab="bazaar"]').click()
        await page.locator("#chats-none").wait_for(state="visible")
        await page.locator("[data-find-open]").click()
        await page.locator("#front-find-input").fill("#")
        note = page.locator("#front-find-note")
        await note.wait_for(state="visible")
        said = await note.inner_text()
        assert "0 current Works" in said and "more in other" not in said
        # The old page's list has no chips, so one picked here leaves its search alone.
        here = await page.evaluate(
            """() => {
                document.getElementById('front-chats').id = 'front-other';
                AgentDeckFront.apply();
                return document.getElementById('front-find-note').textContent;
            }"""
        )
        assert here.startswith("1 current Work ·") and "2 more in other projects" in here
        assert errors == []
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_the_page_opens_before_the_first_list_and_its_stream_fills_it(
    tmp_path, monkeypatch, empty
):
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web import work_view

    app = _deck(tmp_path)
    release = asyncio.Event()
    load = work_view.load_work_overview

    async def blocked(*args, **kwargs):
        await release.wait()
        return work_view.WorkOverview() if empty else await load(*args, **kwargs)

    monkeypatch.setattr(work_view, "load_work_overview", blocked)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(service_workers="block")
        try:
            assert (await page.goto(base + "/")).status == 200
            loading = page.get_by_text("Loading Works…")
            nothing = page.locator("#chats-none")
            assert await loading.is_visible() and not await nothing.is_visible()
            release.set()
            await loading.wait_for(state="detached", timeout=5000)
            await nothing.wait_for(state="visible" if empty else "hidden", timeout=5000)
            assert await page.locator("#works-chats > .ch-row").count() == (0 if empty else 3)
        finally:
            release.set()
            await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("seen", [True, False])
async def test_a_row_opens_its_chat_on_a_phone_and_is_read_up_to_what_it_showed(tmp_path, seen):
    from conftest import async_playwright
    from test_web import _live_server

    app = _app(tmp_path)

    log = tmp_path / "projects" / "-tmp" / "worker.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)

    def reply(text: str, minutes: int) -> None:
        at = datetime.now(UTC) - timedelta(minutes=minutes)
        line = {
            "type": "assistant",
            "uuid": f"reply-{minutes}",
            "timestamp": at.isoformat().replace("+00:00", "Z"),
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        }
        with log.open("a") as out:
            out.write(json.dumps(line) + "\n")
        _add(
            app,
            "claude_code:test:worker",
            WORK,
            last_role="agent",
            last_text=text,
            last_message_at=at,
            last_activity=at,
        )

    _closed(app, {WORK.number: NOW - timedelta(hours=2)})
    reply("First answer.", 5)
    app.state.control_db.note_work_opened([WORK.work_id], NOW - timedelta(hours=1))
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844},
            service_workers="block",
            has_touch=True,
            is_mobile=True,
        )
        await page.goto(base + "/")
        row = page.locator(f'#works-chats [data-work-id="{WORK.work_id}"]')
        await page.locator("#works-chats .ch-unread").wait_for()
        await row.locator("a").tap()
        await page.wait_for_url(re.compile(r"/(chats|sessions)/"))
        shown = "text => (sessionStorage.getItem('agentdeck-chats-opened') || '').includes(text)"
        await page.locator(".transcript", has_text="First answer.").wait_for()
        await page.wait_for_function(shown, arg='"shown"')
        # The agent answers while the chat is open, on the screen or with the phone put away.
        if not seen:
            await page.evaluate(
                "() => Object.defineProperty(document, 'visibilityState', {get: () => 'hidden'})"
            )
        reply("Second answer.", 0)
        at = app.state.app_state.sessions["claude_code:test:worker"].last_message_at
        await app.state.work_overview.refresh()
        await page.locator(".transcript", has_text="Second answer.").wait_for()
        if seen:
            await page.wait_for_function(shown, arg=at.isoformat()[:19])
        else:
            await page.wait_for_timeout(1500)  # longer than one look
        async with page.expect_response("**/works/seen"):
            await page.go_back()
        await page.wait_for_function(
            "seen => { const r = document.querySelector('#works-chats .ch-row');"
            " return r && r.textContent.includes('Second answer')"
            " && r.hasAttribute('data-ch-unread') === !seen; }",
            arg=seen,
        )
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_an_answer_is_seen_once_its_end_is_on_screen(tmp_path):
    from conftest import async_playwright
    from test_web import _live_server

    app = _app(tmp_path)
    log = tmp_path / "projects" / "-tmp" / "worker.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    long = "\n\n".join(f"Line {n}" for n in range(80))
    times = {}
    with log.open("a") as out:
        for minutes, text in ((9, "First answer."), (8, long), (7, long)):
            times[minutes] = (datetime.now(UTC) - timedelta(minutes=minutes)).replace(microsecond=0)
            content = {"role": "assistant", "content": [{"type": "text", "text": text}]}
            stamp = times[minutes].isoformat().replace("+00:00", "Z")
            line = {"type": "assistant", "uuid": f"r{minutes}", "timestamp": stamp}
            out.write(json.dumps(line | {"message": content}) + "\n")
    _add(app, "claude_code:test:worker", WORK, last_role="agent", last_text="Line 79",
         last_message_at=times[7], last_activity=times[7])  # fmt: skip
    _closed(app, {WORK.number: NOW - timedelta(hours=2)})
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + "/")
        await page.locator(f'#works-chats [data-work-id="{WORK.work_id}"] a').click()
        await page.wait_for_url(re.compile(r"/(chats|sessions)/"))
        await page.locator(".transcript .ev.assistant").nth(2).wait_for()
        # This chat is another terminal's, with no message box: one lies over its end here.
        await page.evaluate(
            """() => {
                const bar = document.createElement('div');
                bar.id = 'test-bar';
                bar.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:120px;z-index:5';
                document.body.append(bar);
            }"""
        )

        async def seen(place: str, keep: bool = False) -> datetime | None:
            """What is noted with the second answer's end (or the first one's) at ``place``."""
            await page.evaluate(
                """([place, keep]) => {
                    const key = 'agentdeck-chats-opened';
                    const held = JSON.parse(sessionStorage.getItem(key));
                    const said = document.querySelectorAll('.transcript .ev.assistant');
                    const box = document.getElementById('test-bar').getBoundingClientRect();
                    said[place === 'top' ? 0 : 1].scrollIntoView(
                        {block: place === 'top' ? 'center' : 'end', behavior: 'instant'});
                    let pane = said[1];
                    while (pane.scrollHeight <= pane.clientHeight + 1
                           || !/auto|scroll/.test(getComputedStyle(pane).overflowY)) {
                        pane = pane.parentElement;
                        if (!pane) { pane = document.scrollingElement; break; }
                    }
                    const end = () => said[1].getBoundingClientRect().bottom;
                    if (place === 'under') pane.scrollTop += end() - box.top - 30;
                    if (place === 'above') pane.scrollTop += end() - box.top + 60;
                    window.testPane = pane;
                    window.testTop = pane.scrollTop;
                    if (!keep) sessionStorage.setItem(key, JSON.stringify({id: held.id}));
                }""",
                [place, keep],
            )
            await page.wait_for_timeout(1300)  # longer than one look
            # The page may still have followed its end as it opened: then this is not the place.
            stayed = await page.evaluate(
                "() => Math.abs(window.testPane.scrollTop - window.testTop) < 3"
            )
            if not stayed:
                return await seen(place, keep)
            noted = await page.evaluate(
                "() => JSON.parse(sessionStorage.getItem('agentdeck-chats-opened')).shown"
            )
            return datetime.fromisoformat(noted) if noted else None

        assert await seen("top") == times[9]  # an earlier one, and only the start of the next
        assert await seen("under") is None  # its last lines are under the message box
        assert await seen("above") == times[8]  # and the start of the last one
        assert await seen("top", keep=True) == times[8]  # scrolled back up
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_wide_screen_keeps_the_list_beside_the_open_work(tmp_path):
    from conftest import async_playwright
    from test_web import _live_server

    app = _deck(tmp_path)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 1400, "height": 900}, service_workers="block"
        )
        await page.goto(base + "/")
        row = page.locator(f'#works-chats [data-work-id="{DECK.work_id}"]')
        await row.wait_for()
        assert await page.locator(".ch-side").is_visible()
        await _shot(page, "test-desktop")
        before = await row.bounding_box()
        await row.locator("a").click()
        await page.locator(".front-columns > .session-sidebar .ch-row.is-open").wait_for()
        assert not await page.locator(".ch-side").is_visible()
        after = await row.bounding_box()
        assert abs(after["width"] - before["width"]) < 20
        # The chips still work in the column, whose script was loaded with the page.
        await page.locator('[data-ch-pick="try"]').click()
        assert not await row.is_visible()
        await _shot(page, "test-columns")
        await browser.close()
