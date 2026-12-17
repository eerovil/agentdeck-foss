"""A Work's one status line, derived from what the deck already holds (#2895 step 3, D7).

The rule order is tested by feeding the pure function each input (D18); the card tests check
that the Work page, its category and buttons and the front page all read that one status
(#2944).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from public_copy import private_feature

from agentdeck import chat_board as _chat_board
from agentdeck import mac_runner as _mac_runner
from agentdeck import spec_approval
from agentdeck.web import work_view
from agentdeck.web.work_view import WORK_INPUTS_TOPIC
from agentdeck.work import WorkRef
from agentdeck.work_derived import (
    ASKED_IN_CHAT,
    CLOSED,
    CUT_OFF,
    DIED,
    ENDED,
    FINISHED,
    HANDOFF_GRACE,
    LOGIN_EXPIRED,
    MEMORY_STOPPED,
    MODEL_REFUSED,
    NUDGE_GRACE,
    NUDGED,
    PARKED,
    PR_HELD,
    PR_STALE,
    PR_STUCK,
    QUESTION,
    READY,
    RETRY_CANCELLED,
    REVIEW,
    REVIEW_ESCALATED,
    REVIEW_QUEUED,
    REVIEW_STUCK,
    REVIVING,
    SCHEDULED,
    SPEC_WAIT,
    STALLED,
    TESTING,
    UNFINISHED,
    WAITING,
    WORKING,
    DerivedInputs,
    asked_in_last_paragraph,
    derived_status,
    first_sentence,
    progress_sentence,
    question_sentence,
)
from agentdeck.work_derived import (
    clock as deck_clock,
)
from agentdeck.work_facts import OutputFact, work_facts
from agentdeck.work_overview import build_work_card
from agentdeck.work_story import derived_story, front_row, front_sections, work_status

NOW = datetime(2026, 10, 12, 10, 0, tzinfo=UTC)
AT = NOW - timedelta(minutes=20)
JUST = NOW - timedelta(minutes=2)  # an ending still inside ``CLOSE_GRACE`` (#5033)
UNTIL = NOW + timedelta(hours=1)
WORK = WorkRef("eerovil/agentdeck", 2895)


def clock(value):
    return value.strftime("%H:%M") if value else ""


def status(**fields):
    return derived_status(DerivedInputs(**fields), now=NOW, clock=clock)


# --- the rule order (D7) ---


EVERYTHING = dict(
    question="Which branch should I use?",
    running=True,
    stalled=True,
    progress="Running tests",
    last_progress=AT,
    died=True,
    died_at=AT,
    closed=True,
    review_pr=12,
    waits=(("pull request eerovil/agentdeck#12", UNTIL),),
    last_text="Done. Pushed it.",
    ended_at=AT,
    pr=37,
)


@pytest.mark.parametrize(
    ("drop", "kind", "line"),
    [
        ((), QUESTION, "Needs you — Which branch should I use?"),
        (("question",), STALLED, "Needs you — no progress since 09:40"),
        (("question", "stalled"), WORKING, "Working — Running tests"),
        (("question", "running"), DIED, "Needs you — the agent stopped unexpectedly · 09:40"),
        (("question", "running", "died"), CLOSED, "Issue closed — finish it?"),
        (("question", "running", "died", "closed"), REVIEW, "In review"),
        (
            ("question", "running", "died", "closed", "review_pr"),
            WAITING,
            "Waiting on pull request eerovil/agentdeck#12, until 11:00",
        ),
        (
            ("question", "running", "died", "closed", "review_pr", "waits"),
            UNFINISHED,
            'Needs you — the agent ended without a next step · last said "Done." · 09:40',
        ),
        (
            ("question", "running", "died", "closed", "review_pr", "waits", "pr"),
            UNFINISHED,
            'Needs you — the agent ended without a next step · last said "Done." · 09:40',
        ),
    ],
)
def test_the_first_rule_that_matches_wins(drop, kind, line):
    defaults = DerivedInputs()
    fields = {
        key: (getattr(defaults, key) if key in drop else value) for key, value in EVERYTHING.items()
    }
    found = status(**fields)
    assert (found.kind, found.line) == (kind, line)


def test_a_part_waits_for_its_epics_release_before_anything_is_checked_or_finished():
    """#5269: nothing deploys ``epic/<n>``, so a closed issue or an older live result does not
    ask the owner for anything; an open pull request or a check already asked reads first."""
    wait = {"release_wait": "epic/7", "ended_at": AT, "last_text": "Merged. Done."}
    line = "Waiting on the release of epic/7"
    for extra in ({}, {"closed": True}, {"live_result": "failed"}):
        found = status(**wait, **extra)
        assert (found.kind, found.line) == (WAITING, line), extra
    assert status(**wait, question="Which branch?").kind == QUESTION
    assert status(**wait, live_pending=True).line != line
    assert status(**wait, pr=9, pr_open=True).line != line


def test_a_turn_that_ended_with_no_text_just_says_so():
    assert status(ended_at=AT).line == "Needs you — the agent ended without a next step · 09:40"
    assert status().line == "Needs you — the agent ended without a next step"


def test_a_wait_on_its_own_pull_request_alone_says_what_that_waits_for():
    """#3097: "Waiting on pull request X" hid five Works stuck on something the line left out."""
    own = (("pull request o/r#9", UNTIL),)
    found = status(pr_waits=own, pr_hold="no test run started", pr_quiet_since=AT)
    assert found.line == "Waiting on pull request o/r#9 — no test run started, until 11:00"
    assert found.deadline == UNTIL  # before the stale moment, AT + 3 h
    soon = status(pr_waits=((own[0][0], None),), pr_quiet_since=AT)
    assert soon.deadline == AT + PR_STALE and soon.line == "Waiting on pull request o/r#9"
    stuck = status(pr_waits=own, pr_hold="x", pr_quiet_since=NOW - PR_STALE)
    assert stuck.kind == PR_STUCK and stuck.line == (
        "Needs you — pull request o/r#9 — x · nothing since 07:00"
    )
    findings = status(pr_waits=own, pr_findings_at=AT, pr_findings_told=True)
    assert "— review asked for changes at 09:40, sent to the agent," in findings.line
    held = status(pr_waits=own, pr_hold="held: spec-only label", pr_hold_person=True)
    assert (held.kind, held.summary) == (PR_HELD, "pull request o/r#9 held: spec-only label")
    # Any other wait still comes first, and so does a place in the merge queue.
    assert status(pr_waits=own, waits=(("its tests", None),)).line == "Waiting on its tests"
    queued = status(pr_waits=own, queue_pr=9, queue_place=1, queue_size=2)
    assert queued.kind == "queued"
    # #5495 review: a restart nudge fills only a Work nothing else holds. A person's hold, a
    # spec to approve and any other wait keep their line, and only its own line is restart-only.
    restart = {"restart_until": UNTIL}
    held = status(pr_waits=own, pr_hold="no checks for an hour", pr_hold_person=True, **restart)
    assert held.kind == PR_HELD and not held.restart_only
    spec = status(spec_posted_at=AT, **restart)
    assert spec.kind == SPEC_WAIT and not spec.restart_only
    tests = status(waits=(("its tests", None),), **restart)
    assert tests.line == "Waiting on its tests" and not tests.restart_only and tests.self_waking
    pr = status(pr_waits=own, pr_hold="no test run started", pr_quiet_since=AT, **restart)
    assert pr.line.startswith("Waiting on pull request o/r#9") and not pr.restart_only
    alone = status(ended_at=AT, **restart)
    assert alone.line == "Waiting on the runtime restart, until 11:00"
    assert (alone.kind, alone.deadline, alone.restart_only) == (WAITING, UNTIL, True)
    # A person's "leave it until I write" stands over it, as over the ending it fills (round 3);
    # another wait keeps its own line, as before.
    assert status(ended_at=AT, parked=True, **restart).kind == PARKED
    closed = dict(merged=True, live_result="not_live", parked=True, **restart)
    assert status(**closed).kind == PARKED
    assert status(waits=(("its tests", None),), parked=True, **restart).kind == WAITING


def test_a_wait_names_its_nearest_deadline_and_carries_it():
    later = UNTIL + timedelta(hours=1)
    found = status(waits=(("its tests", None), ("a deploy", later), ("CI", UNTIL)))
    assert found.line == "Waiting on CI, until 11:00" and found.deadline == UNTIL
    assert status(waits=(("its tests", None),)).line == "Waiting on its tests"


def test_first_sentence_is_one_short_line():
    assert first_sentence("Done.  Pushed it.") == "Done."
    assert first_sentence("line one\nline two") == "line one"
    assert first_sentence("Is it? Yes.") == "Is it?"
    long = "x" * 300
    assert len(first_sentence(long)) == 140 and first_sentence(long).endswith("…")
    assert first_sentence("  ") == ""
    assert first_sentence("[abacus#2080](https://x/pull/2080) is ready.") == "abacus#2080 is ready."


def test_a_question_shows_the_question_not_its_preamble():
    """#2944: a question form often opens with what the agent found."""
    asked = "The alert is real evening load, not a broken rule. Raise the threshold? Or not."
    assert question_sentence(asked) == "Raise the threshold?"
    assert question_sentence("Pick one of these.") == "Pick one of these."
    assert status(question=asked).line == "Needs you — Raise the threshold?"


def test_working_shows_the_latest_progress_sentence_never_a_generic_label():
    """#2944: "Working — Using tools" says nothing."""
    assert progress_sentence("Read the code. Now running the tests.") == "Now running the tests."
    assert progress_sentence("Using tools") == "" and progress_sentence("Working…") == ""
    assert status(running=True, progress="Using tools").line == "Working"
    assert status(running=True, progress="Fixed it. Pushing.").line == "Working — Pushing."


def test_a_time_on_another_day_carries_its_date():
    """#2944: "no progress since 20:49" read as today when it was yesterday."""
    now = datetime.now(UTC)
    assert deck_clock(now) == now.astimezone().strftime("%H:%M")
    earlier = now - timedelta(days=2)
    local = earlier.astimezone()
    assert deck_clock(earlier) == f"{local.strftime('%b')} {local.day} {local.strftime('%H:%M')}"


def test_a_finished_work_stays_finished_until_a_message_wakes_it():
    assert status(finished=True, closed=True, died=True, died_at=AT).kind == FINISHED
    assert status(finished=True, closed=True, running=True).kind == WORKING


# --- on the card ---


def card(**fields):
    built = build_work_card(WORK, issue=None, title="A Work", facts=work_facts(WORK))
    return replace(built, **fields)


@pytest.mark.parametrize(
    ("fields", "headline", "summary"),
    [
        ({"question": "Which branch?"}, "Needs you", "Which branch?"),
        ({"running": True, "progress": "Editing"}, "Working", "Editing"),
        ({"died": True, "died_at": AT}, "Needs you", "the agent stopped unexpectedly · 09:40"),
        ({"closed": True}, "Issue closed", "finish it?"),
        # #3141: the agent's live check of the merge, pending, then on the Finish line; a
        # status of its own (#3578).
        ({"closed": True, "live_pending": True, "waits": (("AgentDeck deploy abc1234", None),)},
         "Live checking", "waiting on AgentDeck deploy abc1234"),
        # With no wait: the agent's turn, then the deck's ask for a next step, say it too.
        ({"closed": True, "live_pending": True, "running": True, "progress": "Opening the page"},
         "Live checking", "Opening the page"),
        # #3578: merged with the issue still open is checked live too, asked or not, until a
        # result is recorded or another pull request opens.
        ({"merged": True, "waits": (("ski list in new admin; recheck Sentry", AT),)},
         "Live checking", "waiting on ski list in new admin; recheck Sentry, until 09:40"),
        ({"merged": True, "running": True}, "Live checking", ""),
        ({"merged": True, "live_result": "verified", "waits": (("its tests", None),)},
         "Waiting", "Waiting on its tests"),
        ({"merged": True, "pr_open": True, "running": True}, "Working", ""),
        # #4305: deployed, the proof not in yet (``not_live``), on an open issue is checked
        # live too, not a plain wait; a fix's open pull request still leads.
        ({"merged": True, "live_result": "not_live", "waits": (("Sentry quiet", AT),)},
         "Live checking", "waiting on Sentry quiet, until 09:40"),
        # #5495: a nudge registered after ``not_live`` is the same wait for the deploy.
        ({"merged": True, "live_result": "not_live", "restart_until": AT},
         "Live checking", "waiting on the runtime restart, until 09:40"),
        # #4305 review: one rule for what outranks a recorded ``not_live``: a new turn is a fix
        # and reads Working, an ending the deck asks about reads Live checking, and an ending
        # nothing wakes is Needs you (the cases below); an asked check's turn is the check.
        ({"live_result": "not_live", "running": True, "progress": "Reading Sentry"},
         "Working", "Reading Sentry"),
        ({"live_result": "not_live", "live_pending": True, "running": True,
          "progress": "Reading Sentry"}, "Live checking", "Reading Sentry"),
        ({"merged": True, "running": True, "progress": "Reading Sentry"},
         "Live checking", "Reading Sentry"),
        ({"live_result": "not_live", "pr_open": True, "waits": (("its tests", None),)},
         "Waiting", "Waiting on its tests"),
        # #4305: a failed live check on an open issue is the person's, unless the agent works
        # on it, its fix's pull request is open, or a new merge's live check is asked.
        ({"live_result": "failed", "live_line": "live check failed: 500",
          "last_text": "It broke.", "ended_at": AT, "asks": True},
         "Needs you", "live check failed: 500"),
        # #5745: nor while the agent waits on its own next run, open or closed.
        ({"live_result": "failed", "live_line": "live check failed: disk full",
          "waits": (("its tests", None), ("the cleanup's rerun", AT))},
         "Live checking", "waiting on the cleanup's rerun, until 09:40"),
        ({"closed": True, "live_result": "failed", "live_line": "live check failed: 500",
          "waits": (("the rerun", None),)}, "Live checking", "waiting on the rerun"),
        ({"live_result": "failed", "live_line": "live check failed: 500", "parked": True,
          "waits": (("the rerun", None),)}, "Live checking", "waiting on the rerun"),
        ({"live_result": "failed", "live_line": "live check failed: 500",
          "restart_until": AT}, "Live checking", "waiting on the runtime restart, until 09:40"),
        ({"live_result": "failed", "live_line": "live check failed: 500", "parked": True,
          "restart_until": AT}, "Needs you", "live check failed: 500"),
        ({"live_result": "failed", "question": "Run it again?",
          "waits": (("the rerun", None),)}, "Needs you", "Run it again?"),
        ({"live_result": "failed", "running": True}, "Working", ""),
        ({"live_result": "failed", "pr_open": True, "review_pr": 9}, "In review", ""),
        ({"live_result": "failed", "live_pending": True, "waits": (("deploy", None),)},
         "Live checking", "waiting on deploy"),
        # #4305 review: no wait, and the deck does not ask (or asked already): nothing wakes
        # the agent for its live check, so a person picks it up, told why.
        ({"live_result": "not_live", "live_line": "not live yet: needs a migration",
          "last_text": "Deployed.", "ended_at": AT},
         "Needs you", "not live yet: needs a migration · the agent ended without a next step"
         ' · last said "Deployed." · 09:40'),
        ({"live_result": "failed", "live_line": "live check failed: 500", "live_pending": True,
          "last_text": "Merged.", "ended_at": AT},
         "Needs you", "no live check recorded · the agent ended without a next step"
         ' · last said "Merged." · 09:40'),
        ({"live_result": "not_live", "live_line": "not live yet", "last_text": "Deployed.",
          "ended_at": AT, "asks": True}, "Live checking", "asking the agent for its next step"),
        ({"closed": True, "live_pending": True, "last_text": "Merged.", "ended_at": AT},
         "Needs you", 'no live check recorded · the agent ended without a next step · last said'
         ' "Merged." · 09:40'),
        ({"closed": True, "live_result": "verified", "live_line": "checked live: it shows"},
         "Issue closed", "finish it? · checked live: it shows"),
        # #5033: checked live and the agent's close not seen yet: a short wait for it, not an
        # ending without a next step. After ``CLOSE_GRACE``, or once asked, the ending rules
        # apply again; the ask for a check and an open pull request lead as before.
        ({"merged": True, "live_result": "verified", "last_text": "Closed it.",
          "ended_at": JUST, "asks": True}, "Waiting", "the issue to close, until 10:08"),
        ({"merged": True, "live_result": "nothing_to_check", "ended_at": JUST},
         "Waiting", "the issue to close, until 10:08"),
        ({"merged": True, "live_result": "verified", "ended_at": AT, "asks": True},
         "Working", "asking the agent for its next step"),
        ({"merged": True, "live_result": "verified", "ended_at": JUST, "nudged_at": JUST},
         "Working", "asked the agent for its next step · 09:58"),
        # #5033 helper checks: an ask an earlier turn answered does not stand over this one.
        ({"merged": True, "live_result": "verified", "ended_at": JUST, "nudged_at": AT},
         "Waiting", "the issue to close, until 10:08"),
        ({"merged": True, "live_result": "verified", "live_pending": True, "ended_at": JUST},
         "Needs you", "no live check recorded · the agent ended without a next step · 09:58"),
        ({"merged": True, "pr_open": True, "live_result": "verified", "ended_at": JUST},
         "Needs you", "the agent ended without a next step · 09:58"),
        ({"merged": True, "live_result": "verified", "ended_at": JUST, "parked": True},
         "Parked", "waits for your message"),
        ({"closed": True, "live_result": "failed", "live_line": "live check failed: 500"},
         "Needs you", "live check failed: 500"),
        # #3220: part of the merge runs nowhere yet, so it does not read as done.
        ({"closed": True, "live_result": "not_live", "live_line": "not live yet: VPS connector"},
         "Needs you", "not live yet: VPS connector"),
        # #3297: with a wake-on of its own on the deploy, nobody is asked anything.
        ({"closed": True, "live_result": "not_live", "live_line": "not live yet: build 7",
          "waits": (("o/docker@548fcac1", None),)},
         "Live checking", "waiting on o/docker@548fcac1"),
        ({"review_pr": 9}, "In review", ""),
        ({"review_pr": 9, "review_since": AT}, "In review", "since 09:40"),
        ({"last_text": "All done.", "ended_at": AT}, "Needs you",
         'the agent ended without a next step · last said "All done." · 09:40'),
        ({"ended_at": AT}, "Needs you", "the agent ended without a next step · 09:40"),
        # #2956: the pull request is not the time, so it is not "ended at PR #37 · 09:40".
        ({"ended_at": AT, "pr": 37}, "Needs you",
         "the agent ended without a next step · 09:40"),
        ({"pr": 37}, "Needs you", "the agent ended without a next step"),
        ({"ready_pr": 40}, "Ready for merge", ""),
        ({"waits": (("its tests", None),)}, "Waiting", "Waiting on its tests"),
        ({"running": True, "stalled": True}, "Needs you", "no progress"),
        ({"cut_off": True, "cut_off_at": AT, "reviving": True}, "Waiting",
         "the runtime to revive the agent · cut off 09:40"),
        ({"cut_off": True, "cut_off_at": AT}, "Needs you",
         "the agent's process stopped mid-turn · 09:40"),
    ],
)
def test_the_work_page_reads_the_derived_line(fields, headline, summary):
    story = derived_story(card(derived=status(**fields)))
    assert (story.headline, story.summary) == (headline, summary)
    assert story.milestones == (), "a derived Work has no step strip (D1)"


@pytest.mark.parametrize(
    ("fields", "section", "category", "labels"),
    [
        ({"question": "Which branch?", "chat_href": "/chats/a"}, "needs_you", "needs_answer",
         ["Open", "Hide"]),
        ({"last_text": "All done.", "ended_at": AT}, "needs_you", "needs_retry",
         ["Message", "Open", "Hide"]),
        ({"ready_pr": 40}, "needs_you", "ready_for_merge", ["Merge", "Open", "Hide"]),
        ({"ended_at": AT, "asks": True}, "active", None, []),
        ({"died": True, "died_at": AT}, "needs_you", "needs_retry", ["Message", "Open", "Hide"]),
        ({"closed": True}, "needs_you", "issue_closed", ["Finish", "Message", "Hide"]),
        # #5033: checked live, the issue's close not seen yet: a wait, not a stopped chat.
        ({"merged": True, "live_result": "verified", "ended_at": JUST}, "active", None, []),
        # #3187: another chat closed the issue; its own pull request still waits for Merge.
        ({"closed": True, "pr_open": True, "ready_pr": 40}, "needs_you", "ready_for_merge",
         ["Merge", "Open", "Hide"]),
        ({"closed": True, "live_result": "failed", "live_line": "live check failed: 500"},
         "needs_you", "needs_answer", ["Open", "Finish", "Hide"]),
        ({"live_result": "failed", "live_line": "live check failed: 500"},
         "needs_you", "needs_answer", ["Open", "Finish", "Hide"]),
        # #5745: its agent waits on its own next run.
        ({"live_result": "failed", "live_line": "live check failed: 500",
          "waits": (("the rerun", None),)}, "active", None, []),
        # #4126: nothing else moves it on, so a person may finish it unproven.
        ({"closed": True, "live_result": "not_live", "live_line": "not live yet: VPS connector"},
         "needs_you", "needs_answer", ["Open", "Finish", "Hide"]),
        ({"closed": True, "live_result": "not_live", "live_line": "not live yet: build 7",
          "waits": (("o/docker@548fcac1", None),)}, "active", None, []),
        # A real question still needs an answer, wait or not (#3297).
        ({"closed": True, "live_result": "not_live", "question": "Deploy it by hand?",
          "waits": (("o/docker@548fcac1", None),)}, "needs_you", "needs_answer",
         ["Open", "Hide"]),
        ({"closed": True, "live_pending": True, "waits": (("AgentDeck deploy", None),)},
         "active", None, []),
        ({"running": True}, "active", None, []),
        # #3887: a reply ending on an open question is answered by a message.
        ({"ended_at": AT, "asks": True, "last_text": "Two angles.\n\nWhat bugs you most?"},
         "needs_you", "needs_answer", ["Answer", "Open", "Hide"]),
        ({"waits": (("its tests", None),)}, "active", None, []),
        ({"finished": True}, "finished", None, []),
        ({"cut_off": True, "cut_off_at": AT, "reviving": True}, "active", None, []),
        ({"cut_off": True, "cut_off_at": AT}, "needs_you", "needs_retry",
         ["Message", "Open", "Hide"]),
    ],
)
def test_the_front_page_follows_the_derived_status(fields, section, category, labels):
    """#2944: one status everywhere. A Work whose page needs a person is never quiet."""
    derived = card(derived=status(**fields))
    row = front_row(derived, current=False)
    assert row.section == section
    assert work_status(derived) == derived_story(derived)
    if category is None:
        assert row.attention is None and row.buttons == ()
    else:
        assert row.attention.category == category
        assert [button.label for button in row.buttons] == labels


def test_a_closed_issues_row_names_no_pull_request_and_no_live_note():
    """#3720: ten merged pull requests and a long live note made a dozen phone lines."""
    merged = tuple(
        OutputFact(
            url=f"https://github.com/eerovil/agentdeck/pull/{n}", repository="eerovil/agentdeck",
            number=n, found_by="registered", state="merged",
        )
        for n in (3626, 3631, 3636)
    )
    live = "checked live: Deck at 953e2edc: Linux unchanged; macOS start proven"
    closed = card(outputs=merged, derived=status(closed=True, live_line=live))
    assert front_row(closed, current=False).line == "Merged · checked live"
    # The Work page keeps the note.
    assert derived_story(closed).summary == f"finish it? · {live}"
    nothing = card(outputs=merged, derived=status(closed=True, live_line="nothing to check live"))
    assert front_row(nothing, current=False).line == "Merged · nothing to check live"


def test_a_died_turn_is_reported_as_agentdecks_bug():
    row = front_row(card(derived=status(died=True, died_at=AT)), current=True)
    assert row.attention.bug == "chat_stopped"


def test_a_turn_an_expired_sign_in_failed_asks_for_a_sign_in_and_is_not_a_bug():
    """#3354: the alt account's sign-in expired, every Work chat on it failed at once with the
    CLI's "Failed to authenticate" line, and the deck filed each one as its own bug."""
    from agentdeck.web.work_view import derived_for

    expired = status(died=True, died_at=AT, login_expired="alt")
    assert expired.kind == LOGIN_EXPIRED
    assert expired.line == "Needs you — the alt account's sign-in expired · 09:40"
    row = front_row(card(derived=expired), current=True)
    assert (row.section, row.attention.category, row.attention.bug) == (
        "needs_you", "needs_retry", "",
    )
    assert "Sign the account in again" in work_status(card(derived=expired)).you
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    failed = "Failed to authenticate: OAuth session expired and could not be refreshed"
    session = _session(
        turn_failed=True, last_text=failed, account_key="claude_code:alt", key="chat-a"
    )
    snapshot = SimpleNamespace(state=_state(session))
    read = derived_for(app, snapshot, WORK, card())
    # The status names the chat it was read from (#5535): it speaks for no other chat's question.
    assert (read.kind, read.owner) == (LOGIN_EXPIRED, "chat-a")
    # Any other failure is still a death.
    session.last_text = "API Error: 500 Internal server error"
    assert derived_for(app, snapshot, WORK, card()).kind == DIED


def test_a_chat_whose_model_the_account_refused_needs_a_restart_and_is_not_a_bug():
    """#5358: a Work's Codex chat started on a model its ChatGPT account cannot use. Every
    turn, the deck's request for a next step included, failed at once with no reply, so the
    Work read as ended without a next step and was filed as the deck's bug."""
    from agentdeck.web.work_view import derived_for

    refused = status(died=True, died_at=AT, model_refused="not supported")
    assert refused.kind == MODEL_REFUSED
    assert refused.line == "Needs you — the account cannot use this chat's model · 09:40"
    row = front_row(card(derived=refused), current=True)
    assert (row.section, row.attention.category, row.attention.bug) == (
        "needs_you", "needs_retry", "",
    )
    assert "on a model the account supports" in work_status(card(derived=refused)).you
    # A message to the same chat fails the same way, so none is offered.
    assert "answer" not in row.attention.actions
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    message = "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."
    session = _session(
        turn_failed=True,
        turn_refusal=message,
        last_role="user",
        account_key="codex:codex",
        key="chat-a",
    )
    snapshot = SimpleNamespace(state=_state(session))
    assert derived_for(app, snapshot, WORK, card()).kind == MODEL_REFUSED
    # A failure Codex gave no such cause for is still a death.
    session.turn_refusal = ""
    assert derived_for(app, snapshot, WORK, card()).kind == DIED


def test_a_chat_its_memory_cap_stopped_waits_on_the_decks_wake_then_needs_you():
    """#5204: a Work ran four heavy runs at once, its 8G cap killed the chat, and the Work
    sat in Needs retry until the owner noticed. The deck's wake makes it a wait; with no wake
    left it needs a person, with the reason, and is not filed as a deck bug."""
    from agentdeck.memory_retry import message_id_for
    from agentdeck.web.work_view import derived_for

    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    session = _session(
        worker_exit_reason="memory_cap", turn_cut_off=True, turn_cut_off_at=AT,
        key="chat-a", chat_id="chat-a",
    )
    wake = message_id_for(session, WORK.work_id)
    pending = SimpleNamespace(state=_state(session), pending_message_ids=frozenset({wake}))
    waiting = derived_for(app, pending, WORK, card())
    assert waiting.kind == WAITING
    assert waiting.line == "Waiting on a restart after running out of memory"
    gone = SimpleNamespace(state=_state(session), pending_message_ids=frozenset())
    stopped = derived_for(app, gone, WORK, card())
    assert stopped.kind == MEMORY_STOPPED
    assert stopped.line.startswith("Needs you — stopped for using too much memory")
    row = front_row(card(derived=stopped), current=True)
    assert (row.section, row.attention.category, row.attention.bug) == (
        "needs_you", "needs_retry", "",
    )
    assert "one at a time" in work_status(card(derived=stopped)).you
    # A wake of an earlier death of the same chat is not this one's.
    session.turn_cut_off_at = AT + timedelta(minutes=5)
    assert derived_for(app, pending, WORK, card()).kind == MEMORY_STOPPED
    # A chat that runs again is not stopped, whatever reason is left on it.
    session.thinking = True
    assert derived_for(app, gone, WORK, card()).kind != MEMORY_STOPPED


def test_a_turn_the_usage_limit_stopped_waits_on_the_decks_own_retry(tmp_path):
    """#3305: a chat hit its account's session limit and the deck had already scheduled its
    retry for the reset, yet the Work read "the agent stopped unexpectedly" and filed a bug."""
    from agentdeck.db import Db
    from agentdeck.quota_retry import message_for, message_id_for
    from agentdeck.scheduled_messages import ScheduledMessageService
    from agentdeck.web.work_view import derived_for

    reset = NOW + timedelta(hours=1)
    waiting = status(died=True, died_at=AT, retry_at=reset)
    assert (waiting.kind, waiting.deadline) == (WAITING, reset)
    assert "usage limit" in waiting.line
    assert not getattr(front_row(card(derived=waiting), current=True).attention, "bug", "")
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    session = _session(turn_failed=True, automatic_retry_at=reset, key="chat-a", chat_id="chat-a")
    retry = message_id_for(session)
    pending = SimpleNamespace(state=_state(session), pending_message_ids=frozenset({retry}))
    assert derived_for(app, pending, WORK, card()).kind == WAITING
    # A cancelled or failed retry leaves the schedule: then it is a death again (#2928).
    gone = SimpleNamespace(state=_state(session), pending_message_ids=frozenset())
    assert derived_for(app, gone, WORK, card()).kind == DIED
    # #4074: a person cancelled it, as the owner did on a chat stopped by the alt account's
    # limit: the deck knows why, so it stays theirs and is not filed as a bug.
    cancelled = SimpleNamespace(
        state=_state(session),
        pending_message_ids=frozenset(),
        cancelled_retry_ids=frozenset({retry}),
    )
    chosen = derived_for(app, cancelled, WORK, card())
    assert chosen.kind == RETRY_CANCELLED
    assert chosen.line.startswith("Needs you — its automatic retry was cancelled")
    row = front_row(card(derived=chosen), current=True)
    assert (row.section, row.attention.category, row.attention.bug) == (
        "needs_you", "needs_retry", "",
    )
    assert "start it again" in work_status(card(derived=chosen)).you
    # An older limit's cancelled retry says nothing about this stop.
    older = SimpleNamespace(
        state=_state(session),
        pending_message_ids=frozenset(),
        cancelled_retry_ids=frozenset({"quota-retry:older"}),
    )
    assert derived_for(app, older, WORK, card()).kind == DIED
    # A retry that failed to send, then removed from the chat with the same button, stays a
    # death: the send failed, nobody chose to stop it.
    store = Db(tmp_path / "deck.db")
    scheduled = ScheduledMessageService(store, None, lambda _chat: None)
    message = message_for(session)
    assert scheduled.schedule(message) is not None and store.claim_scheduled_message(retry)
    store.settle_scheduled_message(retry, "failed", "refused")
    assert scheduled.cancel(retry, message.chat_id)
    removed = SimpleNamespace(
        state=_state(session),
        pending_message_ids=scheduled.pending_ids(),
        cancelled_retry_ids=scheduled.cancelled_retry_ids(),
    )
    assert derived_for(app, removed, WORK, card()).kind == DIED


def test_a_turn_a_restart_cut_off_waits_on_its_revival_and_is_never_a_bug():
    """#3008 review: a cut-off turn read ``died``, so every restart filed ``chat_stopped``
    bugs for chats the revival was about to bring back, and for ones it could not."""
    from agentdeck import work_bugs

    reviving = status(cut_off=True, cut_off_at=AT, reviving=True)
    assert reviving.kind == REVIVING
    # No revival coming: a worker that died alone while the runtime stayed up.
    past = status(cut_off=True, cut_off_at=AT)
    assert past.kind == CUT_OFF and not past.bug
    # A turn that failed on its own is still a death, cut off or not.
    assert status(cut_off=True, cut_off_at=AT, reviving=True, died=True).kind == DIED
    rows = []
    for derived in (reviving, past):
        row = front_row(card(derived=derived), current=True)
        assert not getattr(row.attention, "bug", "")
        rows.append(SimpleNamespace(attention=row.attention, stopped_at=AT))
    assert work_bugs.due(rows, now=NOW + timedelta(hours=1)) == []
    # The comparison still files a real death.
    died = front_row(card(derived=status(died=True, died_at=AT)), current=True)
    assert work_bugs.due(
        [SimpleNamespace(attention=died.attention, stopped_at=AT)], now=NOW
    )


def test_an_ended_rows_line_quotes_the_agent():
    """my-tasks#36: the quote, and no pull request beside it (#3720)."""
    fields = dict(last_text="The final test run passed. Done.", ended_at=AT, pr=37)
    row = front_row(card(derived=status(**fields)), current=False)
    assert row.section == "needs_you"
    assert row.line == (
        'the agent ended without a next step · last said "The final test run passed."'
        " · 09:40"
    )


def test_a_reply_ending_on_a_question_waits_for_the_answer_and_is_never_asked():
    """#3887: an open question goes in the reply, not the box; the deck must not prod it."""
    ideas = "So the itch is the spec flow. Angles: a or b?\n\n" "What annoyed you today? Or both?"
    found = status(last_text=ideas, ended_at=AT, asks=True)
    assert (found.kind, found.line, found.bug) == (
        ASKED_IN_CHAT, 'Needs you — answer in the chat: "What annoyed you today?"', False
    )
    # A `?` before the last paragraph, or only in a trailing code block, is not the ask.
    assert asked_in_last_paragraph("Why did it fail? Found it.\n\nFixed and pushed.") == ""
    assert asked_in_last_paragraph("Done.\n\n```\nwhy?\n```") == ""
    assert asked_in_last_paragraph("Which one?\n\n```\nx\n```\n") == "Which one?"
    # Formatted questions still ask (#3887 review); the quote drops the emphasis marks.
    for formatted in (
        "**Mitä haluaisit kokeilla?**",
        "Mitä haluaisit kokeilla? 🙂",
        "Mitä haluaisit kokeilla?🙂",
        "_Mitä haluaisit kokeilla?_ Kerro vapaasti.",
        "Mitä haluaisit kokeilla?🙂 Kerro vapaasti.",
        "Mitä haluaisit kokeilla?_🙂 Kerro vapaasti.",
        "Mitä haluaisit kokeilla?\" Kerro vapaasti.",
        "Pick one: [this](https://x.example/a?b) or that — Mitä haluaisit kokeilla?)",
    ):
        assert "Mitä haluaisit kokeilla?" in asked_in_last_paragraph(f"Idea.\n\n{formatted}")
    assert asked_in_last_paragraph("**Mitä haluaisit kokeilla?**") == "Mitä haluaisit kokeilla?"
    # No question in the last paragraph, formatted or not: today's path.
    for plain in ("**Done.** 🙂", "See [the link](https://x.example/?q=1).", "Pushed ✅"):
        assert asked_in_last_paragraph(f"Why? Found it.\n\n{plain}") == "", plain
    assert status(last_text="Done. Pushed.", ended_at=AT, asks=True).kind == ENDED
    # A quoted question is a quote, not the reply asking the person (#5060).
    step = (
        'Saved.\n\nA test chat with "Suosittelisitko minulle hyviä vaelluskenkiä naisille?" is'
        " running and finishes by itself. I'll report its answer when it's done."
    )
    assert asked_in_last_paragraph(step) == ""
    assert status(last_text=step, ended_at=AT, asks=True).kind == ENDED
    for quoted in (
        'Next: a test chat with "Is it raining?"',
        "Running `curl -s 'x?y'` now.",
        "Sent “Mikä on paras?” to the bot.",
        "Testi ”Onko sade?” on käynnissä. Odotan.",
        "Lähetin „Mikä on paras?” botille.",
        "Testi »Onko sade?» on käynnissä.",
        "Sent ‘Is it raining?’ to the bot.",
    ):
        assert asked_in_last_paragraph(f"Idea.\n\n{quoted}") == "", quoted
    # A question that only names a quote still asks, and is shown whole.
    assert (
        asked_in_last_paragraph('Done.\n\nShould the bot answer "Is it raining?" too? Say.')
        == 'Should the bot answer "Is it raining?" too?'
    )
    # Its answer to the deck's own request for a next step counts too: not the bug.
    nudged = status(last_text=ideas, ended_at=AT, asks=True, nudged_at=AT - timedelta(minutes=1))
    assert nudged.kind == ASKED_IN_CHAT
    # A parked Work stays Parked; a running turn and an open box read as themselves.
    assert status(last_text=ideas, ended_at=AT, parked=True).kind == PARKED
    assert status(last_text=ideas, running=True).kind == WORKING
    assert status(last_text=ideas, question="Which day?").kind == QUESTION
    # The person's answer handed to the chat reads Working before its turn shows as running.
    handed = status(last_text=ideas, ended_at=AT, handed=True, handed_until=NOW + HANDOFF_GRACE)
    assert handed.kind == WORKING
    # #3905: merged, a deploy wake-on registered, the owner asked for more and the reply asks
    # them back: Needs you, not Live checking. The same holds over a review or a closed issue.
    deploy = (("a deployment in o/r@5206c2b", NOW + timedelta(hours=2)),)
    merged = status(last_text=ideas, ended_at=AT, asks=True, merged=True, waits=deploy)
    assert (merged.kind, merged.live_checking, merged.line.startswith("Needs you")) == (
        ASKED_IN_CHAT, False, True
    )
    # The wait it stands over still shows, so Close issue is held (#4631).
    assert merged.self_waking
    assert not status(last_text=ideas, ended_at=AT, asks=True, merged=True).self_waking
    pending = status(last_text=ideas, ended_at=AT, closed=True, live_pending=True, waits=deploy)
    assert pending.kind == ASKED_IN_CHAT
    assert status(last_text=ideas, ended_at=AT, review_pr=9).kind == ASKED_IN_CHAT
    # A turn a restart cut off, or one that died, still reads as that, question or not.
    cut = status(last_text=ideas, merged=True, waits=deploy, cut_off=True, cut_off_at=AT)
    assert cut.kind != ASKED_IN_CHAT
    assert status(last_text=ideas, merged=True, died=True, died_at=AT).kind == DIED
    # Without the question the wait reads Live checking, and a recorded check goes on as today.
    assert status(last_text="Deploying.", ended_at=AT, merged=True, waits=deploy).live_checking
    verified = status(last_text="Checked live.", closed=True, live_result="verified")
    assert verified.kind == CLOSED
    # #4151: verified with a step left for a person: the issue stays open and the reply asks
    # about it, so the Work reads Needs you, not Finish. With nothing left it closes as above.
    left = status(
        last_text="Checked live.\n\nHave you run the balance?", ended_at=AT, asks=True,
        merged=True, live_result="verified",
    )
    assert (left.kind, left.summary) == (
        ASKED_IN_CHAT, 'answer in the chat: "Have you run the balance?"'
    )


def merge_labels(derived):
    return [button.label for button in front_row(card(derived=derived), current=False).buttons]


def test_a_work_handed_to_a_tester_is_in_testing_not_ready_for_merge(tmp_path, monkeypatch):
    """#5109: four Works the owner sent to a colleague for testing read Ready for merge, in the
    envelope, Needs you and the merge wake-on, and each move sent another notice."""
    from agentdeck.db import ChatNote, Db

    db = Db(tmp_path / "deck.db", 30)
    policy = SimpleNamespace(testing_marker="board:test-for")
    awaiting = {"eerovil/agentdeck#9": "a" * 40}
    posted = AT + timedelta(minutes=5)

    def comment(comment_id, body, *, number=2895, is_pull=False):
        db.save_chat_note(
            ChatNote(
                "eerovil/agentdeck", comment_id, "chat-a", number, is_pull, "deck-bot", "u",
                body, None, posted.isoformat(), posted.isoformat(),
            )
        )

    records: dict = {}

    def ready(**fields):
        return _derived_with_reviews(
            {}, awaiting=awaiting, control_db=db, policy=policy, records=records, **fields
        )

    assert ready().kind == READY
    comment(10, "Testausohjeet:\n1. Avaa sivu\n<!-- board:test-for=kuutti.k@example.fi -->")
    found = ready()
    assert (found.kind, found.pr) == (TESTING, 9)
    assert found.line == (
        f"In testing — Kuutti since {deck_clock(posted)} · reviewed clean {deck_clock(AT)}"
    )
    row = front_row(card(derived=found), current=True)
    assert row.attention is None and row.section != "needs_you"
    # #5225: its own group, out of Needs you and Waiting, whose row still offers Merge.
    front = front_sections([row])
    assert front.testing == (row,) and not front.waiting and not front.needs_you
    assert [button.label for button in row.tried] == ["Merge"]
    assert work_status(card(derived=found)).headline == "In testing"
    from starlette.templating import Jinja2Templates

    from agentdeck import app as app_mod
    from agentdeck.web import render as render_mod
    from agentdeck.web.work_view import FRONT_PARTS, WorkOverview, render_work_front

    templates = Jinja2Templates(directory=str(app_mod._TEMPLATES_DIR))
    render_mod.register_filters(templates)
    html = render_work_front(templates, WorkOverview(front=front), "testing")
    assert 'data-front-group="testing"' in html and 'data-front-in="testing"' in html
    assert 'data-front-action="merge"' in html
    assert "testing" in FRONT_PARTS
    from agentdeck.web.work_view import population_rows

    (listed,) = population_rows(SimpleNamespace(front=front, cards=(row.card,)))
    assert (listed["section"], listed["bucket"]) == ("testing", "In testing")
    assert listed["actions"] == ["merge"]
    # A wait it stands over is still named, as on a Ready line.
    from agentdeck.wake_on import KIND_TIME, WakeRequest

    render = WakeRequest(
        id="w-time", session_key="s", chat_id="chat-a", kind=KIND_TIME, repository="",
        number=None, deadline=(NOW + timedelta(days=1)).timestamp(), note="the render",
    )
    assert " · also waiting on the render" in ready(waits=(render,)).line
    # Not ready, the hand-over changes nothing: the agent works on what the tester found.
    # It still carries the tester, so Merge when ready waits (review finding 1).
    fixing = _derived_with_reviews({}, control_db=db, policy=policy)
    assert (fixing.kind, fixing.tester) == (ENDED, "Kuutti")
    # A question asked meanwhile keeps its headline, and its Merge beside it (#5225).
    asked = status(question="Which day?", ready_pr=40, tester="Kuutti")
    assert (asked.ready_pr, asked.tester) == (40, "Kuutti")
    parked = status(parked=True, ready_pr=40, tester="Kuutti")
    assert (parked.kind, parked.tester) == (PARKED, "Kuutti")
    # A marker quoted in a code block, a quote or a sentence, on a pull request, or another
    # project's word hands nothing over; the newest real one still decides.
    comment(11, "Design:\n```\n<!-- board:test-for= -->\n```")
    comment(12, "> <!-- board:test-for= -->\nSee `<!-- board:test-for= -->`")
    comment(13, "<!-- board:test-for= -->", is_pull=True)
    comment(14, "<!-- board:test-for= -->", number=7)
    # However many quoted ones came after it (review finding 2).
    for quoted in range(100, 125):
        comment(quoted, f"> <!-- board:test-for= --> ({quoted})")
    assert ready().kind == TESTING
    assert _derived_with_reviews(
        {}, awaiting=awaiting, control_db=db, policy=SimpleNamespace(testing_marker="")
    ).kind == READY
    # Taken back (the tester approved, or the test was cancelled): Ready for merge again.
    comment(200, "Kuutti hyväksyi.\n<!-- board:test-for= -->")
    assert ready().kind == READY
    # Anything but a plain email takes it back too, as the project's board reads it.
    comment(201, "<!-- board:test-for=Kuutti -->")
    assert ready().kind == READY
    comment(202, "<!-- board:test-for=aino@example.fi -->")
    assert ready().line.startswith("In testing — Aino since ")
    # A failed read keeps the last hand-over read, or holds the merge when none was (finding
    # 3), and the next good read decides again.
    from agentdeck.web import work_view

    class Broken:
        def issue_notes_with(self, *args):
            raise OSError("database is locked")

    def broken():
        return _derived_with_reviews({}, awaiting=awaiting, control_db=Broken(), policy=policy)

    assert broken().line.startswith("In testing — Aino since ")
    work_view._LAST_TESTER.clear()
    assert broken().line.startswith("In testing — someone")
    assert ready().line.startswith("In testing — Aino since ")
    comment(203, "<!-- board:test-for= -->")
    assert ready().kind == READY and broken().kind == READY
    # The cached card's key moves with the comment and the manifest alone (review r-11cd14a0c776
    # finding 1), so a hand-over or take-back rebuilds the card.
    from agentdeck.web.work_view import _derived_key

    keyed = SimpleNamespace(state=SimpleNamespace(
        work_router=SimpleNamespace(switched=lambda repository: True), wake_on=None,
        control_db=db, work_release=SimpleNamespace(
            store=SimpleNamespace(get=lambda work_id: {}),
            ports=SimpleNamespace(policy=lambda repo: policy),
        ),
        issues=SimpleNamespace(
            cached_issues=lambda refs: {ref: records[ref] for ref in refs if ref in records}
        ),
    ))
    snapshot = SimpleNamespace(
        state=SimpleNamespace(sessions={}), projection=SimpleNamespace(get=lambda ref: None),
        review_chats={}, review_events={},
    )

    def tester_key():
        return _derived_key(keyed, snapshot, WORK)[-2]

    assert tester_key() is None
    comment(204, "<!-- board:test-for=kuutti.k@example.fi -->")
    assert tester_key() == ("Kuutti", posted)
    policy.testing_marker = ""
    assert tester_key() is None
    policy.testing_marker = "board:test-for"
    comment(205, "<!-- board:test-for= -->")
    assert tester_key() is None
    # The cached card itself, through its cheap gate (review r-3c5877c5f665): a comment moves
    # it by the chat-notes topic, a manifest-only edit by the full-check bucket.
    from agentdeck.state import AppState
    from agentdeck.web.work_view import CHAT_NOTES_TOPIC, _cached_card

    # Its own last-tester memory: the take-back below leaves a hand-over remembered.
    monkeypatch.setattr(work_view, "_LAST_TESTER", {})
    keyed.state.app_state = state = AppState()
    snapshot.state, snapshot.board, snapshot.chat_reviews = state, None, {}
    for name in ("legs", "owned", "insight_states", "titles", "agent_titles", "chat_titles"):
        setattr(snapshot, name, {})
    snapshot.pending_message_ids = snapshot.cancelled_retry_ids = frozenset()
    snapshot.presentation = snapshot.backlog = None
    clock = [0.0]
    monkeypatch.setattr(work_view.time, "monotonic", lambda: clock[0])
    built: list[str] = []

    def build(*args, **kwargs):
        derived = ready()
        built.append(derived.kind)
        return card(derived=derived), ()

    monkeypatch.setattr(work_view, "_card", build)

    def shown():
        # Each look is one overview pass, with its own per-pass memo.
        token = work_view._PASS_REPOS.set({})
        try:
            made = _cached_card(
                keyed, snapshot, WORK, None, hydrated=False, now=NOW, jobs=[], claims=None,
                facts=work_facts(WORK),
            )
        finally:
            work_view._PASS_REPOS.reset(token)
        return made[0].derived.kind, len(built)

    assert shown() == (READY, 1) and shown() == (READY, 1)
    comment(206, "<!-- board:test-for=kuutti.k@example.fi -->")
    assert shown() == (READY, 1), "no topic moved: the gate skips the read"
    state.bus.publish(CHAT_NOTES_TOPIC)
    assert shown() == (TESTING, 2) and shown() == (TESTING, 2)
    assert "Merge" not in merge_labels(card(derived=ready()).derived)
    comment(207, "<!-- board:test-for= -->")
    state.bus.publish(CHAT_NOTES_TOPIC)
    assert shown() == (READY, 3)
    comment(208, "<!-- board:test-for=kuutti.k@example.fi -->")
    state.bus.publish(CHAT_NOTES_TOPIC)
    assert shown() == (TESTING, 4)
    policy.testing_marker = ""
    assert shown() == (TESTING, 4), "a manifest edit announces nothing"
    clock[0] += work_view.FULL_CHECK_S
    assert shown() == (READY, 5)
    # An epic's hand-over reaches its sub-issue's cached card the same way (review
    # r-12bbd3382bf4 finding 1): the lines sit only on the parent, issue 7000.
    db.close()
    db = keyed.state.control_db = Db(tmp_path / "epic.db", 30)
    policy.testing_marker = "board:test-for"
    records[("eerovil/agentdeck", 2895)] = {
        "parent": "https://api.github.com/repos/eerovil/agentdeck/issues/7000"
    }
    clock[0] += work_view.FULL_CHECK_S
    assert shown()[0] == READY
    done = len(built)
    comment(300, "<!-- board:test-for=kuutti.k@example.fi -->", number=7000)
    assert shown() == (READY, done), "no topic moved: the gate skips the read"
    state.bus.publish(CHAT_NOTES_TOPIC)
    assert shown() == (TESTING, done + 1) and shown() == (TESTING, done + 1)
    comment(301, "<!-- board:test-for= -->", number=7000)
    state.bus.publish(CHAT_NOTES_TOPIC)
    assert shown() == (READY, done + 2)
    db.close()


def test_a_hand_over_on_an_epic_covers_its_sub_issues(tmp_path, monkeypatch):
    """#5109 live check: issues#1787 was handed to Kuutti, but the Ready for merge came from
    its sub-issue issues#1793, which read only its own comments."""
    from agentdeck.db import ChatNote, Db

    monkeypatch.setattr(work_view, "_LAST_TESTER", {})
    db = Db(tmp_path / "deck.db", 30)
    policy = SimpleNamespace(testing_marker="board:test-for")
    api = "https://api.github.com/repos/eerovil/agentdeck/issues/"
    records = {("eerovil/agentdeck", 2895): {"parent": api + "7000"}}

    def comment(comment_id, number, value):
        db.save_chat_note(
            ChatNote(
                "eerovil/agentdeck", comment_id, "chat-a", number, False, "deck-bot", "u",
                f"Steps.\n<!-- board:test-for={value} -->", None, AT.isoformat(), AT.isoformat(),
            )
        )

    def ready(control_db=db):
        return _derived_with_reviews(
            {}, awaiting={"eerovil/agentdeck#9": "a" * 40}, control_db=control_db,
            policy=policy, records=records,
        )

    assert ready().kind == READY
    # A loop in the chain with no line anywhere ends, nobody testing.
    records[("eerovil/agentdeck", 7000)] = {"parent": api + "7001"}
    records[("eerovil/agentdeck", 7001)] = {"parent": api + "2895"}
    assert ready().kind == READY
    # A line anywhere up the chain hands it over, the nearest deciding.
    comment(1, 7001, "kuutti.k@example.fi")
    assert ready().line.startswith("In testing — Kuutti since ")
    comment(3, 7000, "")
    assert ready().kind == READY
    comment(4, 7000, "aino@example.fi")
    assert ready().line.startswith("In testing — Aino since ")
    # An unreadable record keeps the last hand-over read.
    records_read = work_view._parent_issue
    monkeypatch.setattr(work_view, "_parent_issue", lambda app, ref: 1 / 0)
    assert ready().line.startswith("In testing — Aino since ")
    # With none read before, it holds the merge, as an unreadable comment read does.
    work_view._LAST_TESTER.clear()
    assert ready().line.startswith("In testing — someone")
    monkeypatch.setattr(work_view, "_parent_issue", records_read)
    # The sub-issue's own line decides over its parent's.
    comment(2, 2895, "")
    assert ready().kind == READY
    db.close()


def test_a_question_over_a_ready_pull_request_still_offers_its_merge():
    """#4294: a reply ending on a question, the question box or a Mac approval keeps the
    headline over Ready for merge, but its Merge is offered beside the answer, not hidden."""
    ideas = "Merged the base in.\n\nShould I also tidy the docs?"
    asked = status(last_text=ideas, ended_at=AT, asks=True, ready_pr=40)
    assert (asked.kind, asked.ready_pr) == (ASKED_IN_CHAT, 40)
    assert merge_labels(asked) == ["Answer", "Open", "Merge", "Hide"]
    boxed = status(question="Which day?", ready_pr=40)
    assert (boxed.kind, boxed.ready_pr) == (QUESTION, 40)
    assert merge_labels(boxed) == ["Open", "Merge", "Hide"]
    waits = status(waiting_on_you="Allow the deploy?", ended_at=AT, ready_pr=40)
    assert (waits.kind, waits.ready_pr) == (QUESTION, 40)
    assert merge_labels(waits) == ["Open", "Merge", "Hide"]
    # The Mac approval keeps its own headline and link, with the Merge beside it.
    mac = "https://mac.example/approve/1"
    tap = status(approval_href=mac, ended_at=AT, ready_pr=40)
    assert (tap.kind, tap.line, tap.approval_href, tap.ready_pr) == (
        QUESTION, "Needs you — approve the Mac command", mac, 40
    )
    assert merge_labels(tap) == ["Open", "Merge", "Hide"]
    held = dict(review_rev="rev", review_reason="two rounds", ready_pr=40)
    for prompt in (
        dict(question="Which day?"), dict(waiting_on_you="Allow?"), dict(approval_href=mac)
    ):
        waiting = status(**held, **prompt, ended_at=AT)
        assert waiting.kind == QUESTION and merge_labels(waiting) == ["Open", "Hide"]
    waiting = status(**held, last_text=ideas, ended_at=AT, asks=True)
    assert merge_labels(waiting) == ["Answer", "Open", "Hide"]
    assert status(**held).review_rev == "rev"
    # Not ready: the question offers no Merge, as before.
    assert merge_labels(status(question="Which day?")) == ["Open", "Hide"]
    assert merge_labels(status(last_text=ideas, ended_at=AT, asks=True)) == [
        "Answer", "Open", "Hide"
    ]
    # A running or stalled turn carries no Merge: the release holds a merge until it ends.
    assert status(running=True, ready_pr=40).ready_pr is None
    assert status(running=True, stalled=True, last_progress=AT, ready_pr=40).ready_pr is None
    # Nor does a question asked while its turn runs or stalls: the headline stays the question.
    for turn in ({"running": True}, {"running": True, "stalled": True, "last_progress": AT}):
        asking = status(question="Which day?", ready_pr=40, **turn)
        assert (asking.kind, asking.ready_pr) == (QUESTION, None), turn
        assert merge_labels(asking) == ["Open", "Hide"], turn


def test_a_final_review_shows_beside_an_open_question():
    """#5683: the question keeps the headline and its buttons; the final review stands beside
    it, in its own words, and is the only way to merge."""
    ready = dict(offer="o", decision="", open=[1, 2], status="Ready", incomplete=False)
    chat = dict(last_text="Done.\n\nShould I also tidy the docs?", ended_at=AT, asks=True)
    for prompt in (dict(question="Which day?"), dict(waiting_on_you="Allow it?"), chat):
        plain = status(**prompt)
        for row, line in (
            (ready, "Merge tested changes? · 2 open"),
            (dict(ready, offer="", status="Final tests failed"), "Final tests failed"),
            (dict(ready, decision="approve", status="Merge approved"), "Merge approved"),
        ):
            both = status(**prompt, final_reviews=(row,), ready_pr=40)
            assert both == replace(plain, final_reviews=(row,), final_line=line)
            assert merge_labels(both) == merge_labels(plain)
        # An older stop's own card still decides, and a finished Work shows no choice.
        assert not status(**prompt, final_reviews=(ready,), review_rev="r").final_reviews
        # Handed to another deck, the choice is that deck's.
        assert not status(**prompt, final_reviews=(ready,), handed_over=True).final_reviews
    # A parked Work shows its final review with a question in the chat as it does without one.
    for said in (chat, {}):
        assert status(**said, parked=True, final_reviews=(ready,)).final_reviews
    assert status(**chat, parked=True).kind == PARKED
    assert not status(finished=True, final_reviews=(ready,)).final_reviews


def test_all_final_findings_fixed_reads_as_after_a_passed_review():
    """#5738: Ready for merge, In testing or the question, with Merge beside it. Never a choice
    of its own, and it says that nobody reviewed the fixes."""
    row = dict(ref="a/b#9", generation="g", offer="o", decision="", open=[], status="Ready")
    clear = dict(final_reviews=(row,), final_clear=True, ready_pr=40)
    found = status(**clear)
    assert (found.kind, found.pr, found.final_clear) == (READY, 40, True)
    assert "the fixes not reviewed" in found.line and "reviewed clean" not in found.line
    assert "Merge" in merge_labels(found)
    testing = status(**clear, tester="Maija")
    assert testing.kind == TESTING and testing.final_clear
    asked = status(**clear, question="Which day?")
    assert (asked.kind, asked.ready_pr) == (QUESTION, 40) and "Merge" in merge_labels(asked)
    # With no Merge on the headline, the final review keeps its own choices beside it.
    for other, kind in (
        (dict(running=True), WORKING),
        (dict(died=True), DIED),
        (dict(died=True, login_expired="main"), LOGIN_EXPIRED),
    ):
        found = status(**clear, **other)
        assert found.kind == kind and "Merge" not in merge_labels(found)
        assert found.final_reviews and not found.final_clear
    assert status(**clear, handed_over=True).kind == PARKED


def test_a_question_opens_the_chat_that_asked_it():
    row = front_row(card(derived=status(question="Which?", chat_href="/chats/a")), current=True)
    assert [(b.label, b.href) for b in row.buttons][0] == ("Open", "/chats/a")


def test_the_work_page_reads_the_same_status_as_its_row():
    from agentdeck.web.work_view import WorkDetail

    derived = card(derived=status(last_text="All done.", ended_at=AT))
    detail = WorkDetail(card=derived, workspace=None, chats=(), verifications=())
    assert detail.line == detail.status == derived_story(derived)
    assert detail.attention == front_row(derived, current=True).attention
    assert [b.label for b in detail.buttons] == ["Message", "Open", "Hide"]


def test_the_rendered_status_box_shows_the_derived_line():
    from fastapi.templating import Jinja2Templates

    from agentdeck import app as app_mod
    from agentdeck.web import render as render_mod
    from agentdeck.web.work_view import WorkDetail, render_work_sections

    templates = Jinja2Templates(directory=str(app_mod._TEMPLATES_DIR))
    render_mod.register_filters(templates)
    derived = card(derived=status(last_text="All done.", ended_at=AT))
    detail = WorkDetail(card=derived, workspace=None, chats=(), verifications=())
    box = dict(render_work_sections(templates, detail))["status"]
    assert 'data-wd-derived="unfinished"' in box and "last said" in box and "All done." in box
    # The category line above the box does not repeat that line (#2944).
    assert box.count("All done.") == 1 and "Needs retry" in box


def test_a_work_without_a_derived_status_keeps_todays():
    work = card()
    assert work.derived is None
    assert work_status(work).milestones, "today's status still has its step strip"


# --- the inputs, gathered from the deck ---


def _session(**fields):
    base = dict(
        thinking=False,
        stalled=False,
        activity=None,
        last_progress=None,
        turn_failed=False,
        last_text="",
        last_role="agent",
        last_message_at=AT,
    )
    return SimpleNamespace(**{**base, **fields})


def _state(session):
    return SimpleNamespace(
        chat_by_id=lambda chat_id: None,
        current_session_for_chat=lambda chat: None,
        sessions={"chat-a": session},
        work_projection=lambda: SimpleNamespace(
            works=(),
            get=lambda ref: SimpleNamespace(
                ref=WORK, memberships=(SimpleNamespace(chat_id="chat-a", direct=True),)
            )
        ),
    )


def test_derived_for_reads_only_a_switched_work():
    from agentdeck.web.work_view import derived_for

    switched = {"eerovil/agentdeck"}
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: repository in switched),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    snapshot = SimpleNamespace(state=_state(_session(turn_failed=True)))
    found = derived_for(app, snapshot, WORK, card())
    assert found is not None and found.kind == DIED
    switched.clear()
    assert derived_for(app, snapshot, WORK, card()) is None


def test_a_turn_a_runtime_death_cut_off_is_a_death_not_an_ending():
    """#3008: a restart killed the turn while its question was open. The question went with
    the process, so the chat read as ended and the deck asked it for a next step ten seconds
    later, racing the revival; it then read the next restart's kill as the person refusing."""
    from agentdeck.web.work_view import derived_for

    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    cut = SimpleNamespace(
        state=_state(_session(turn_cut_off=True, turn_cut_off_at=AT, revival_due=True))
    )
    assert derived_for(app, cut, WORK, card()).kind == REVIVING
    # The runtime owes it nothing (it died alone, or its revival was given up): a person's.
    alone = SimpleNamespace(
        state=_state(_session(turn_cut_off=True, turn_cut_off_at=AT, revival_due=False))
    )
    assert derived_for(app, alone, WORK, card()).kind == CUT_OFF
    # Without the flag the same chat is an ordinary ending.
    ended = SimpleNamespace(state=_state(_session()))
    assert derived_for(app, ended, WORK, card()).kind not in {DIED, REVIVING, CUT_OFF}


def test_a_permission_prompt_holds_the_turn_like_a_question(monkeypatch):
    """#3138: Claude asked "Allow Bash?" for an ``rm -rf *`` even under bypass. Only a
    question-style prompt counted, so the held turn read as an ending, the deck asked it for a
    next step it could not read, and then filed the Work as an AgentDeck bug."""
    import agentdeck.providers as providers
    from agentdeck.web.work_view import derived_for

    pending = {"value": None}
    monkeypatch.setattr(providers, "pending_interaction_for", lambda *_: pending["value"])
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=SimpleNamespace(accounts=[]),
            wake_on=None,
            control_db=None,
        )
    )
    snapshot = SimpleNamespace(state=_state(_session(last_text="It failed again.")))
    assert derived_for(app, snapshot, WORK, card()).kind == UNFINISHED
    pending["value"] = SimpleNamespace(
        kind="permission", title="Allow Bash?", message="cd /x && rm -rf *", questions=()
    )
    held = derived_for(app, snapshot, WORK, card())
    assert (held.kind, held.line) == (QUESTION, "Needs you — Allow Bash?")
    pending["value"] = SimpleNamespace(kind="permission", title="", message="", questions=())
    assert derived_for(app, snapshot, WORK, card()).kind == QUESTION


def test_a_box_left_open_at_the_finish_keeps_the_work_finished(monkeypatch):
    """#5040: the runtime keeps an unanswered question box for good. A Work a person finished
    with its box still open flipped to Needs answer whenever its chat was read again, and
    told its epic's chat the old question each time. The box's own ask time decides, so a
    later follow-up reply does not bring it back; a question asked since still shows."""
    import agentdeck.providers as providers
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_derived import FINISHED

    pressed = AT + timedelta(minutes=15)
    box = {"asked_at": AT.timestamp()}

    def pending(*_):
        return SimpleNamespace(
            kind="question", title="Claude is asking", message="",
            questions=(SimpleNamespace(prompt="Which cuts?", header="Cuts"),),
            asked_at=box["asked_at"],
        )

    monkeypatch.setattr(providers, "pending_interaction_for", pending)
    control = SimpleNamespace(work_signoffs=lambda: {WORK.work_id: (pressed, pressed)})
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=SimpleNamespace(accounts=[]),
            wake_on=None,
            control_db=control,
        )
    )
    done = card(finished_at=pressed - timedelta(minutes=1))

    def kind(last_message_at, work=done):
        snapshot = SimpleNamespace(state=_state(_session(last_message_at=last_message_at)))
        return derived_for(app, snapshot, WORK, work).kind

    later = pressed + timedelta(minutes=5)
    # Asked before the finish: finished, whether or not the chat said anything since.
    assert kind(AT) == FINISHED
    assert kind(later) == FINISHED, "a follow-up reply is no new question"
    assert kind(None) == FINISHED
    assert kind(AT, card()) == QUESTION, "never finished"
    # Asked since the finish: a new question.
    box["asked_at"] = later.timestamp()
    assert kind(later) == QUESTION
    # A runtime that does not say when: the chat's last message judges.
    box["asked_at"] = 0.0
    assert kind(AT) == FINISHED
    assert kind(later) == QUESTION
    assert kind(None) == QUESTION, "unknown either way: a question, as before"


@private_feature(_mac_runner)
def test_a_chat_waiting_on_the_macs_approval_needs_you_not_a_next_step(monkeypatch, tmp_path):
    """#3106: a chat that sent a Mac command and ended its turn waiting for the boss's tap read
    Needs retry, and the deck asked it for a next step it did not have."""
    from agentdeck.web.work_view import derived_for

    monkeypatch.setenv("AGENTDECK_MAC_RUNNER_URL", "https://mac.example:8443/")
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    marks = {"chat-a": SimpleNamespace(state="waiting", detail="")}
    mac = {"waiting": 1}

    def found(text):
        state = _state(_session(key="chat-a", last_text=text))
        state.attention_report_for = lambda key: marks.get(key)
        state.mac_waiting = mac["waiting"]
        return derived_for(app, SimpleNamespace(state=state), WORK, card())

    asked = found("**Approve this check** (HTTPS://Mac.Example:8443/#run-7).")
    assert (asked.kind, asked.line) == (QUESTION, "Needs you — approve the Mac command")
    row = front_row(card(derived=asked), current=True)
    assert row.section == "needs_you"
    assert ("Open", "HTTPS://Mac.Example:8443/#run-7") in [(b.label, b.href) for b in row.buttons]
    # #4132: an expired command's card is the same Open with its own words.
    paused = found("It expired. https://mac.example:8443/#paused-run-7 There you can run it.")
    assert (paused.kind, paused.line) == (
        QUESTION,
        "Needs you — decide on the expired Mac command",
    )
    assert paused.approval_href == "https://mac.example:8443/#paused-run-7"
    # A link anywhere else is never the Work's Open; the mark alone is still a question.
    for text in ("See https://mac.example:84430/#x. Shall I go on?", "https://evil.example/#x"):
        other = found(text)
        assert other.kind == QUESTION and not other.approval_href
    assert found("Shall I go on?").line == "Needs you — Shall I go on?"
    # The runtime's own mark (the loop guard), or another mark: not this rule.
    marks["chat-a"] = SimpleNamespace(state="waiting", detail="loop guard")
    assert found("https://mac.example:8443/#x").kind == UNFINISHED
    marks["chat-a"] = SimpleNamespace(state="finished", detail="")
    assert found("https://mac.example:8443/#x").kind == UNFINISHED
    # #5155: a deck notice turn expired the mark, and the reply still links a run with no
    # outcome in the callback ledger: still the boss's tap, not an ending without a step.
    del marks["chat-a"]
    from agentdeck.db import Db

    ledger = Db(tmp_path / "control.db")
    for run, outcome, settled in (
        ("run-done", "denied", "delivered"),
        ("run-told", "done", ""),
        ("run-on.running", "running", "delivered"),
    ):
        assert ledger.reserve_mac_runner_callback(run, "chat-a", outcome)
        if settled:
            ledger.settle_mac_runner_callback(run, settled)
    app.state.control_db = ledger
    link = "Still waiting: [Approve](https://mac.example:8443/#run-8)."
    waiting = found(link)
    assert (waiting.kind, waiting.approval_href) == (QUESTION, "https://mac.example:8443/#run-8")
    settled_first = found(
        "https://mac.example:8443/#run-done was denied; [Approve](https://mac.example:8443/#run-9)."
    )
    assert settled_first.approval_href == "https://mac.example:8443/#run-9"
    for run in ("run-done", "run-told", "run-on", "paused-run-8"):
        assert found(f"https://mac.example:8443/#{run}").kind == UNFINISHED, run
    assert found("No link here.").kind == UNFINISHED
    # Nothing waits on the Mac: the linked run was withdrawn, or approved with its running
    # notice lost, so the reply's link is no proof of a tap still owed.
    mac["waiting"] = 0
    assert found(link).kind == UNFINISHED, "the Mac has nothing waiting"
    mac["waiting"] = 1
    # A ledger read that fails is no evidence of an unseen run.
    assert ledger._write("DROP TABLE mac_runner_callbacks")
    assert found(link).kind == UNFINISHED, "a failed read is not an unseen run"
    app.state.control_db = None
    assert found(link).kind == UNFINISHED, "no ledger: nothing to tell it by"


def test_a_chats_reply_ending_on_a_question_renders_as_needs_you_with_answer():
    """#3887: from the chat's real last text to the rendered Work page: Needs answer, the
    question quoted, and Answer opening the message box rather than a prod for a next step."""
    from fastapi.templating import Jinja2Templates

    from agentdeck import app as app_mod
    from agentdeck.web import render as render_mod
    from agentdeck.web.work_view import WorkDetail, derived_for, render_work_sections

    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    text = "Two angles: a lighter spec, or none.\n\nWhat annoyed you most last time?"
    state = _state(_session(key="chat-a", last_text=text))
    asked = derived_for(app, SimpleNamespace(state=state), WORK, card())
    assert (asked.kind, asked.line) == (
        ASKED_IN_CHAT, 'Needs you — answer in the chat: "What annoyed you most last time?"'
    )
    row = front_row(card(derived=asked), current=True)
    assert row.section == "needs_you" and row.attention.category == "needs_answer"
    templates = Jinja2Templates(directory=str(app_mod._TEMPLATES_DIR))
    render_mod.register_filters(templates)
    detail = WorkDetail(card=card(derived=asked), workspace=None, chats=(), verifications=())
    box = dict(render_work_sections(templates, detail))["status"]
    assert 'data-wd-derived="asked_in_chat"' in box and "Needs answer" in box
    assert "What annoyed you most last time?" in box and "without a next step" not in box
    assert 'href="#work-message"' in box and ">Answer<" in box


def test_the_real_router_answers_which_repositories_are_switched(tmp_path):
    """``derived_for`` asks the router itself; a fake with a public ``switched`` hid that the
    real one kept it private, so no deck ever showed the line."""
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_router import WorkRouterService

    router = WorkRouterService(
        tmp_path,
        switched=lambda repository: repository == "eerovil/agentdeck",
        owner_of_issue=lambda repository, number: None,
        owner_of_pull=lambda repository, number: None,
        schedule=lambda message: message,
        start_review=lambda pull, work: None,
        own_logins=(),
    )
    assert router.switched("eerovil/agentdeck") and not router.switched("eerovil/other")
    app = SimpleNamespace(
        state=SimpleNamespace(work_router=router, assistant=None, wake_on=None, control_db=None)
    )
    snapshot = SimpleNamespace(state=_state(_session(turn_failed=True)))
    assert derived_for(app, snapshot, WORK, card()).kind == DIED


def test_a_finished_work_with_everything_settled_stays_finished():
    """#2944: a restart notice, the hand-over notice or "Noted." ends a turn too."""
    from agentdeck.web.work_view import _still_finished
    from agentdeck.work_facts import OutputFact

    pressed = NOW - timedelta(hours=1)
    control = SimpleNamespace(work_signoffs=lambda: {WORK.work_id: (pressed, pressed)})
    app = SimpleNamespace(state=SimpleNamespace(control_db=control))
    merged = OutputFact(
        url="https://github.com/eerovil/agentdeck/pull/9",
        repository="eerovil/agentdeck",
        number=9,
        found_by="registered",
        state="merged",
    )
    after = SimpleNamespace(last_message_at=pressed + timedelta(minutes=10))
    for outputs in ((), (merged,)):
        done = card(finished_at=pressed - timedelta(minutes=5), outputs=outputs)
        assert _still_finished(app, WORK.work_id, done, after) is True
    assert status(finished=True, last_text="Noted.", ended_at=NOW).kind == FINISHED


def test_a_turn_after_the_finish_press_reads_through_d7_again():
    """D15: with a pull request still open, finished until a message wakes it; once that
    turn ends, D7 applies again."""
    from agentdeck.web.work_view import _still_finished
    from agentdeck.work_facts import OutputFact

    pressed = NOW - timedelta(hours=1)
    control = SimpleNamespace(work_signoffs=lambda: {WORK.work_id: (pressed, pressed)})
    app = SimpleNamespace(state=SimpleNamespace(control_db=control))
    still_open = OutputFact(
        url="https://github.com/eerovil/agentdeck/pull/9",
        repository="eerovil/agentdeck",
        number=9,
        found_by="registered",
        state="open",
    )
    done = card(finished_at=pressed - timedelta(minutes=5), outputs=(still_open,))
    before = SimpleNamespace(last_message_at=pressed - timedelta(minutes=1))
    after = SimpleNamespace(last_message_at=pressed + timedelta(minutes=10))
    assert _still_finished(app, WORK.work_id, done, before) is True
    assert _still_finished(app, WORK.work_id, done, after) is False, "a woken turn ended since"
    assert _still_finished(app, WORK.work_id, done, None) is True
    assert _still_finished(app, WORK.work_id, replace(done, awaiting_finish=True), before) is False
    assert _still_finished(app, WORK.work_id, card(), before) is False, "never finished"
    no_record = SimpleNamespace(state=SimpleNamespace(control_db=None))
    assert _still_finished(no_record, WORK.work_id, done, after) is False, "closing time used"


def test_a_pending_live_check_with_no_wait_still_says_so():
    """#3141 review: with no wake-on, the turn and the ask for a next step name the check.

    #3578: the line is Live checking, and ``kind`` stays the rule's, which the nudge reads.
    """
    pending = {"closed": True, "live_pending": True}
    assert status(**pending, running=True, progress="Opening the page").line == (
        "Live checking — Opening the page"
    )
    asking = status(**pending, ended_at=NOW - timedelta(minutes=1), asks=True)
    assert (asking.kind, asking.line, asking.live_checking) == (
        ENDED, "Live checking — asking the agent for its next step", True
    )


def test_a_check_only_a_person_can_make_waits_for_a_try_outside_needs_you():
    """#4210: ``needs_person`` rests as Waiting for a try; a question still wins, and a closed
    issue, an open pull request or a newer ask is not waiting for a try."""
    tried = dict(live_result="needs_person", live_line="open the cart on a phone")
    waiting = status(**tried, ended_at=AT, last_text="Recorded needs_person.")
    assert (waiting.kind, waiting.line) == (
        "try_wait", "Waiting for a try — open the cart on a phone"
    )
    story = derived_story(card(derived=waiting))
    assert (story.kind, story.tone, story.headline) == (
        "awaiting_try", "active", "Waiting for a try"
    )
    assert "Works, close" in story.you
    assert status(**tried, question="Which cart?").kind != "try_wait"
    assert status(**tried, closed=True).kind != "try_wait"
    assert status(**tried, pr_open=True).kind != "try_wait"
    assert status(**tried, live_pending=True).kind != "try_wait"
    # #4562: a person sent the chat back to work after the check, and it waits on that work.
    assert status(**tried, live_superseded=True).kind != "try_wait"


def test_a_person_message_and_a_newer_wait_replace_waiting_for_a_try():
    """#4562: "Works, close" asked a person to try #796, the person then sent its chat new
    work, and between turns the row still read Waiting for a try with the old note."""
    from agentdeck.web.work_view import _LiveState, _try_superseded
    from agentdeck.work import WorkEvidence, WorkMembership, WorkProvenance

    checked = AT
    said = AT + timedelta(minutes=10)
    messages: dict[str, datetime] = {}
    side = WorkMembership(WORK, "side-chat", (WorkProvenance(WorkEvidence.SIDE_CHAT, "s1"),))
    other = WorkMembership(WORK, "a-reader", (WorkProvenance(WorkEvidence.REGISTERED_ISSUE, "s2"),))
    work = SimpleNamespace(memberships=(side, other))
    state = SimpleNamespace(
        person_message_at=lambda chats: max(
            (messages[c] for c in chats if c in messages), default=None
        ),
        work_projection=lambda: SimpleNamespace(get=lambda ref: work if ref == WORK else None),
    )
    owner = ("owner-chat", "agentdeck#2895")
    tried = _LiveState(result="needs_person", line="try it", at=checked)
    newer = [said + timedelta(minutes=1)]
    older = [said - timedelta(minutes=1)]

    def superseded(live=tried, starts=newer):
        return _try_superseded(state, None, WORK, owner, live, starts)

    assert superseded() is False, "no person message"
    messages["owner-chat"] = said
    assert superseded() is True, "a wait begun after the person's message"
    assert superseded(starts=older) is False, "only a wait from before the message"
    assert superseded(starts=[]) is False, "a reply that waits on nothing stays a try (#4210)"
    assert superseded(live=_LiveState(result="verified", at=checked)) is False
    messages["owner-chat"] = checked - timedelta(minutes=1)
    assert superseded() is False, "a message from before the check"
    # A linked side chat counts; a chat that only registered the issue does not.
    messages["a-reader"] = said
    assert superseded() is False
    messages["side-chat"] = said
    assert superseded() is True
    assert _try_superseded(state, None, WORK, None, tried, newer) is False, "no owner"


def test_a_live_check_is_pending_from_the_ask_until_a_result_recorded_after_it():
    """#3141: a result recorded before the deck asked was about an earlier merge."""
    from agentdeck.web.work_view import _live_state
    from agentdeck.work_resolution import LiveCheck

    asked = {}
    checks = {}
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_release=SimpleNamespace(store=SimpleNamespace(get=lambda work_id: dict(asked))),
            control_db=SimpleNamespace(work_live_check=lambda work_id: checks.get(work_id)),
        )
    )
    assert _live_state(app, WORK.work_id).pending is False, "never asked"
    asked["live_check_asked"] = {"at": AT.timestamp(), "pulls": ["eerovil/agentdeck#9"]}
    checks[WORK.work_id] = LiveCheck(WORK.work_id, "verified", "ok", AT - timedelta(days=1))
    assert _live_state(app, WORK.work_id).pending is True, "an older result"
    checks[WORK.work_id] = LiveCheck(WORK.work_id, "failed", "500", AT + timedelta(minutes=5))
    assert _live_state(app, WORK.work_id) == type(_live_state(app, WORK.work_id))(
        pending=False, result="failed", line="live check failed: 500",
        at=AT + timedelta(minutes=5),
    )


def test_finish_then_a_message_then_a_turn_that_ends_reads_through_d7():
    """D15: after a sign-off, an ended follow-up turn reads through D7, never a refused Finish."""
    from agentdeck.web.work_view import _reads_closed

    pressed = NOW - timedelta(hours=1)
    awaiting = card(finished_at=pressed, awaiting_finish=True)
    signed = card(finished_at=pressed, awaiting_finish=False)
    assert _reads_closed(awaiting) is True
    assert _reads_closed(signed) is False
    later = status(closed=_reads_closed(signed), finished=False, last_text="Done.", ended_at=NOW)
    assert later.kind == UNFINISHED


def test_a_deck_run_works_verification_job_is_a_wait(tmp_path):
    """#2965: agentdeck#2974's verification job had no Run, so it never became the card's
    verification and the Work read as ended while its tests ran. #4756: the same for the
    design review its agent asked for, whose verdict comes to the chat as a message."""
    import json
    import time

    from agentdeck.web.work_view import _derived_key, derived_for

    session = _session(last_progress=AT, last_text="Queued the verification run.")
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    snapshot = SimpleNamespace(state=_state(session), presentation=None)
    job = {"purpose": "verification", "work_id": WORK.work_id, "run_id": "", "state": "running"}
    assert derived_for(app, snapshot, WORK, card(), [job]).kind == WAITING
    for other in (
        {**job, "state": "done"},
        {**job, "work_id": "github_issue:eerovil/agentdeck#1"},
        {**job, "purpose": ""},
    ):
        assert derived_for(app, snapshot, WORK, card(), [other]).kind == UNFINISHED

    ledger, root = tmp_path / "ledger.json", tmp_path / "hooks" / "log"
    app.state.config = SimpleNamespace(
        review=SimpleNamespace(ledger_path=ledger), github_webhook=SimpleNamespace(path=root)
    )
    issue = f"{WORK.repository}#{WORK.number}".lower()
    line = {"token": "t", "pull": f"design:{issue}", "head": "comment-7", "started": time.time()}
    for lines, kind in (
        ([line], WAITING),  # just started: running however its chat reads
        ([{**line, "started": time.time() - 4 * 3600}], UNFINISHED),  # past its age
        ([{**line, "pull": "design:eerovil/agentdeck#1"}], UNFINISHED),  # another issue
        ([{**line, "pull": "eerovil/agentdeck#9"}], UNFINISHED),  # a code reviewer
    ):
        ledger.write_text(json.dumps(lines))
        found = derived_for(app, snapshot, WORK, card())
        assert found.kind == kind, lines
    assert found.line != "Waiting on its design review"
    ledger.write_text(json.dumps([line]))
    assert derived_for(app, snapshot, WORK, card()).line == "Waiting on its design review"
    # The cached card rebuilds when the review starts and when it ends.
    assert _derived_key(app, snapshot, WORK)[-1] == datetime.fromtimestamp(line["started"], UTC)
    # A reviewer past its first minutes runs while its chat thinks, read from the pass's own
    # presentation, never one built again per reviewer.
    reviewer = SimpleNamespace(thinking=True)
    snapshot.state.session_key_for_token = lambda token: "reviewer" if token == "t" else None
    snapshot.state.sessions["reviewer"] = reviewer
    snapshot.state.session_presentation = None  # not callable: a rebuild would fail
    snapshot.presentation = SimpleNamespace(display=lambda session: session)
    ledger.write_text(json.dumps([{**line, "started": time.time() - 3600}]))
    assert derived_for(app, snapshot, WORK, card()).kind == WAITING
    reviewer.thinking = False
    # The sweep has yet to account for the stop, even though its chat is idle.
    assert derived_for(app, snapshot, WORK, card()).kind == WAITING
    (tmp_path / "design-verdicts.json").write_text(json.dumps({issue: {"7": "pass"}}))
    assert derived_for(app, snapshot, WORK, card()).kind == UNFINISHED
    assert _derived_key(app, snapshot, WORK)[-1] is None
    ledger.unlink()
    # Waiting for a reviewer place (#4342), or asked of ChatGPT (#4722): the router's entry.
    pending = {"pending": {f"design:{issue}": {"since": time.time(), "next_at": 0}}}
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "work-router-pending.json").write_text(json.dumps(pending))
    assert derived_for(app, snapshot, WORK, card()).kind == WAITING
    (tmp_path / "hooks" / "work-router-pending.json").unlink()
    assert derived_for(app, snapshot, WORK, card()).kind == UNFINISHED
    # #5495: a chat that registered a restart nudge waits for the runtime restart itself, for
    # at most an hour; another chat's nudge, or an unreadable registry, holds nothing.
    from agentdeck.web.work_view import _chat_restart_nudges, _read_restart_nudges

    nudges = tmp_path / "restart-nudge.json"
    app.state.config.restart_nudge = SimpleNamespace(path=nudges, ttl_s=86_400.0)

    def read(sessions):
        # The pass reads the file off the loop, and maps each leg to its chat on it.
        nudges.write_text(json.dumps({"sessions": sessions}))
        app.state.work_restart_nudges = None  # each write is a new mtime; force one read
        snapshot.restart_nudges = _chat_restart_nudges(
            snapshot.state, _read_restart_nudges(app), None
        )
        return derived_for(app, snapshot, WORK, card())

    for sessions, kind in (
        ({"chat-a": {"registered_at": time.time() - 300}}, WAITING),
        ({"chat-a": {"registered_at": time.time() - 61 * 60}}, UNFINISHED),
        ({"chat-b": {"registered_at": time.time() - 300}}, UNFINISHED),
        ({"chat-a": {"registered_at": 1e300}}, UNFINISHED),  # a bad stamp holds nothing
    ):
        assert read(sessions).kind == kind, sessions
    nudges.write_text("{not json")
    app.state.work_restart_nudges = None
    assert _read_restart_nudges(app) == ()
    registered = time.time() - 300
    found = read({"chat-a": {"registered_at": registered}})
    assert found.line.startswith("Waiting on the runtime restart"), found.line
    # Its only wait: no keep-warm ping is spent on it (#5495 review).
    assert found.restart_only is True
    from agentdeck import keep_warm

    held = SimpleNamespace(work_id=WORK.work_id, derived=found)
    assert keep_warm.waiting_chats([held], lambda work_id: "chat-a") == ()
    # The file is read again only once it changed (D5).
    assert _read_restart_nudges(app) == (("chat-a", registered),)
    nudges.unlink()
    assert _read_restart_nudges(app) == ()
    # The cached card rebuilds when the nudge is registered and when the runtime consumes it.
    snapshot.restart_nudges = _chat_restart_nudges(
        snapshot.state, (("chat-a", registered),), None
    )
    assert _derived_key(app, snapshot, WORK)[-4] == datetime.fromtimestamp(registered, UTC)
    # A real chat's identity is not its leg's session key, which the registry holds.
    snapshot.state.chat_identity_key = (
        lambda key, chats=None: "chat-a" if key == "codex:codex:leg-1" else key
    )
    snapshot.restart_nudges = _chat_restart_nudges(
        snapshot.state, (("codex:codex:leg-1", registered),), chats=object()
    )
    assert derived_for(app, snapshot, WORK, card()).kind == WAITING
    # It is no wait start (round 3): a person's reply to "Waiting for a try" stays unsuperseded.
    from agentdeck.web import work_view

    seen = []
    real = work_view._try_superseded
    work_view._try_superseded = lambda *args: seen.append(list(args[-1])) or real(*args)
    try:
        derived_for(app, snapshot, WORK, card())
    finally:
        work_view._try_superseded = real
    assert seen and datetime.fromtimestamp(registered, UTC) not in seen[-1]
    snapshot.restart_nudges = {}
    assert _derived_key(app, snapshot, WORK)[-4] is None


def test_a_message_just_handed_to_the_chat_is_its_next_step():
    """#3084: a fired wake-on is gone from the registry seconds before the turn it starts shows
    as running, and the Work was asked for a next step in between."""
    from agentdeck.web.work_view import derived_for

    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    now = datetime.now(UTC)
    session = _session(last_message_at=now - timedelta(minutes=10))

    def derived(handoffs):
        snapshot = SimpleNamespace(state=_state(session), message_handoffs=handoffs)
        return derived_for(app, snapshot, WORK, card())

    assert derived({}).kind == UNFINISHED
    handed = derived({"chat-a": now - timedelta(seconds=3)})
    assert handed.kind == WORKING and "the message it was just sent" in handed.line
    assert handed.deadline == now - timedelta(seconds=3) + HANDOFF_GRACE
    # Handed over longer ago than the grace (a row whose target never resolves): ended.
    assert derived({"chat-a": now - HANDOFF_GRACE - timedelta(seconds=1)}).kind == UNFINISHED
    # Delivered before the turn ended: that turn was its answer, and it ended.
    session.last_message_at = now
    assert derived({"chat-a": now - timedelta(seconds=3)}).kind == UNFINISHED
    assert derived({"other-chat": now}).kind == UNFINISHED


def test_the_pass_as_the_decks_next_step_request_lands_reads_asked():
    """#5000: the turn ended at 06:32:50, the deck asked at 06:40:06.7 and its request landed in
    the chat at 06:40:08.85 as a user message, stamped after both the ask and the handoff,
    before the answering turn showed as running. That pass read Needs retry ("asked once, and
    it ended the same way"); it is still the deck's own request on its way."""
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_endings import NUDGE_TEXT

    asked = datetime.now(UTC) - timedelta(seconds=2)  # 06:40:06.7
    ended = asked - timedelta(minutes=7, seconds=16)  # the turn end it asked about, 06:32:50
    endings = SimpleNamespace(get=lambda work_id: (asked, ended), review_started=lambda c: False)
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
            work_endings=endings,
        )
    )
    session = _session(last_message_at=ended, last_progress=ended, last_text="Tests queued.")
    asking = "Working — asked the agent for its next step"

    def derived(handoffs):
        snapshot = SimpleNamespace(state=_state(session), message_handoffs=handoffs)
        return derived_for(app, snapshot, WORK, card())

    # Asked, the request not landed yet, with the handoff read or not.
    for handoffs in ({}, {"chat-a": asked}):
        assert derived(handoffs).line.startswith(asking), handoffs
    # It lands as the chat's last message, newer than the ask and the handoff.
    landed = asked + timedelta(seconds=2.15)
    session.last_message_at, session.last_role = landed, "user"
    session.last_prompt = NUDGE_TEXT.format(ref="acme/issues#1731")
    for handoffs in ({}, {"chat-a": asked}):
        found = derived(handoffs)
        assert found.kind == NUDGED and found.line.startswith(asking), handoffs
    # The answering turn moved, then ended with no text: it ended the same way, a bug.
    session.last_progress = landed + timedelta(seconds=20)
    for handoffs in ({}, {"chat-a": asked}):
        again = derived(handoffs)
        assert again.kind == UNFINISHED and again.bug, handoffs
    # A person's message, not the deck's request, is no ask: as before.
    session.last_progress, session.last_prompt = ended, "What about the robots?"
    assert derived({}).kind == UNFINISHED
    # Or it ended with text.
    session.last_message_at, session.last_role = landed + timedelta(seconds=30), "agent"
    session.last_text = "Done."
    again = derived({"chat-a": asked})
    assert again.kind == UNFINISHED and again.bug


def test_a_cut_off_turn_after_a_handoff_is_not_handed():
    """#5000 review: a handed message that started a turn cut off before any text leaves the
    user's message last; that is a cut-off turn, never the message still on its way."""
    from agentdeck.web.work_view import derived_for

    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    now = datetime.now(UTC)
    handed = now - timedelta(seconds=40)
    session = _session(
        last_message_at=handed + timedelta(seconds=2), last_role="user",
        last_progress=handed + timedelta(seconds=2),
    )
    snapshot = SimpleNamespace(state=_state(session), message_handoffs={"chat-a": handed})
    assert derived_for(app, snapshot, WORK, card()).kind == WORKING  # landed, not started
    session.turn_cut_off, session.turn_cut_off_at = True, handed + timedelta(seconds=30)
    assert derived_for(app, snapshot, WORK, card()).kind != WORKING
    session.turn_cut_off, session.last_progress = False, handed + timedelta(seconds=30)
    assert derived_for(app, snapshot, WORK, card()).kind != WORKING  # moved, then ended


def test_a_turn_ended_with_a_background_command_running_is_not_working():
    """#683/#2783: a dev server left running keeps the chat `thinking`, but it is not work.
    #3405: within two hours of the turn's end it is the Work's wait, since Claude wakes the
    chat when the command exits; an older one is an ending again."""
    from agentdeck.models import BACKGROUND_TASK_ACTIVITY
    from agentdeck.web.work_view import derived_for

    session = _session(
        thinking=True,
        activity=BACKGROUND_TASK_ACTIVITY,
        last_progress=AT,
        last_text="Started the dev server.",
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )
    snapshot = SimpleNamespace(state=_state(session), presentation=None)
    found = derived_for(app, snapshot, WORK, card())
    assert found.kind == UNFINISHED and "Started the dev server." in found.line
    ended = datetime.now(UTC) - timedelta(minutes=10)
    session.last_message_at = ended
    waiting = derived_for(app, snapshot, WORK, card())
    assert waiting.kind == WAITING and "its background command" in waiting.line
    assert waiting.deadline == ended + timedelta(hours=2)
    session.last_message_at = AT
    # Providers spell the agent's role "agent"; a person's last message is never quoted.
    session.last_role = "user"
    assert "last said" not in derived_for(app, snapshot, WORK, card()).line
    session.last_role = "agent"
    session.activity = "Running tests"
    assert derived_for(app, snapshot, WORK, card()).kind == WORKING


def _event(kind, head, at, pull="eerovil/agentdeck#9", **data):
    """One row of a pull request's review history (#3956), dated by a datetime."""
    from agentdeck.review_history import ReviewEvent

    return ReviewEvent(pull, head, at.timestamp(), kind, f"{kind}:{head}:{at}", data)


def _derived_with_reviews(
    open_reviews,
    *,
    head="a" * 40,
    repository="eerovil/agentdeck",
    awaiting=None,
    draft=False,
    retried=False,
    passes=None,
    waits=(),
    entry=None,
    ended=AT,
    history=(),
    closed=(),
    pre_review=(),
    control_db=None,
    policy=None,
    records=None,
    holds=None,
    shared=None,
    sibling=False,
    text="Fixed it.",
    epic=False,
):
    """``open_reviews`` (``(repository, number) -> (_open(...), ...)``) are review chats opened
    at their heads and still open; ``passes`` (``pull -> {"head", "at", "chat"}``) pass verdicts;
    ``history`` any further rows; ``closed`` the chats the board saw close."""
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_facts import OutputFact

    release = SimpleNamespace(
        store=SimpleNamespace(
            get=lambda work_id: {"awaiting_merge": awaiting or {}, **(entry or {})}
        ),
        **({"ports": SimpleNamespace(policy=lambda repo: policy)} if policy is not None else {}),
    )
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(
                switched=lambda repository: True,
                pre_review_held=lambda pull: pull in pre_review,
                review_hold=lambda pull, head="": (holds or {}).get(pull),
            ),
            assistant=None,
            wake_on=SimpleNamespace(registry=SimpleNamespace(for_chat=lambda chat: waits)),
            control_db=control_db,
            work_release=release,
            issues=SimpleNamespace(
                cached_issues=lambda refs: {ref: (records or {})[ref] for ref in refs
                                            if ref in (records or {})}
            ),
            work_endings=SimpleNamespace(
                get=lambda work_id: (None, None), review_started=lambda chat: retried
            ),
        )
    )
    output = OutputFact(
        url=f"https://github.com/{repository}/pull/9",
        repository=repository,
        number=9,
        found_by="registered",
        state="open",
        head=head,
        draft=draft,
    )
    rows = list(history)
    chats: dict = {number: None for number in closed}
    for (repo, number), reviews in (open_reviews or {}).items():
        for at_head, review in reviews:
            opened = review.opened_at or AT
            chat = f"eerovil/review-chats#{review.chat}"
            rows.append(_event("chat", at_head, opened, f"{repo}#{number}", chat=chat))
            chats[review.chat] = review
    if passes is None:
        # The release writes a Ready only on a pass that stands (#3956): one for each such head.
        at = AT.timestamp()
        passes = {pull: {"head": head, "at": at} for pull, head in (awaiting or {}).items()}
    for pull, row in passes.items():
        at = datetime.fromtimestamp(row["at"], UTC)
        data = {"chat": row["chat"]} if row.get("chat") else {}
        rows.append(_event("pass", row["head"], at, pull, **data))
    history_by_pull: dict = {}
    for seq, event in enumerate(rows, 1):
        history_by_pull.setdefault(event.pull, []).append(replace(event, seq=seq))
    session = _session(last_text=text, last_message_at=ended)
    snapshot = SimpleNamespace(
        state=_state(session),
        review_events={pull: tuple(events) for pull, events in history_by_pull.items()},
        review_chats=chats,
    )
    snapshot.work_reviews = {WORK.work_id: shared} if shared else {}
    outputs = (output, replace(output, number=10)) if sibling else (output,)
    return derived_for(app, snapshot, WORK, replace(card(outputs=outputs), epic_release=epic))


def _open(head, *, chat=5, **fields):
    from agentdeck.web.work_view import OpenReview

    return head, OpenReview(chat=chat, **fields)


def test_in_review_only_while_a_review_chat_about_that_head_is_open():
    """D7 rule 6 reads the deck's record of review chats, not a reviewer's comments."""
    reviewing = {("eerovil/agentdeck", 9): (_open("a" * 40),)}
    assert _derived_with_reviews(reviewing).kind == REVIEW
    # The chat ended (any verdict, any reviewer): the head is no longer in review, and the
    # agent is asked for its next step.
    assert _derived_with_reviews({}).kind == ENDED
    # A chat about an older head says nothing about a newer one the history answered.
    newer = [_event("changes", "b" * 40, AT + timedelta(minutes=10))]
    assert _derived_with_reviews(reviewing, head="b" * 40, history=newer).kind == ENDED
    # #3956: a chat the board saw close with no verdict ended that review; an ask with no
    # chat yet (the deck's own reviewer) is in review from the ask.
    opened = [_event("chat", "a" * 40, AT, chat="eerovil/review-chats#5")]
    assert _derived_with_reviews({}, history=opened, closed=(5,)).kind == ENDED
    recent = datetime.now(UTC) - timedelta(minutes=5)  # derived_for reads the real clock
    asked = [_event("asked", "a" * 40, recent)]
    assert _derived_with_reviews({}, history=asked).kind == REVIEW
    # #3956 review: with no live facts (an ask with no chat, or a chat the board never saw,
    # maybe past its backfill) it reads stuck after an hour, never "In review" for good.
    unseen = [_event("chat", "a" * 40, AT, chat="eerovil/review-chats#77")]
    for aged in ([_event("asked", "a" * 40, AT)], unseen):
        found = _derived_with_reviews({}, history=aged)
        assert found.kind == REVIEW_STUCK and found.line.startswith("Needs you — no reviewer")
    fresh = [_event("chat", "a" * 40, recent, chat="eerovil/review-chats#77")]
    found = _derived_with_reviews({}, history=fresh)
    assert found.kind == REVIEW
    assert abs(found.deadline - (recent + timedelta(hours=1))) < timedelta(seconds=1)
    # #3956 review: a sibling's chat that lists this passed head (#3341) is not its review.
    awaiting = {"eerovil/agentdeck#9": "a" * 40}
    passed = {"eerovil/agentdeck#9": {"head": "a" * 40, "at": AT.timestamp()}}
    later = AT + timedelta(minutes=1)
    sibling = {("eerovil/agentdeck", 9): (_open("a" * 40, chat=8, opened_at=later),)}
    assert _derived_with_reviews(sibling, awaiting=awaiting, passes=passed).kind == READY
    # A pull request in another repository than the card's is keyed by its own repository.
    other = {("eerovil/review-chats", 9): (_open("A" * 40),)}
    assert _derived_with_reviews(other, repository="eerovil/Review-Chats").kind == REVIEW
    assert _derived_with_reviews(other).kind == ENDED


def test_a_reviewers_escalation_needs_the_owner_not_a_review_wait():
    """#3216: agentdeck#3200's review escalated to the owner; its Work read waiting for review."""
    at = AT + timedelta(minutes=5)
    url = "https://github.com/eerovil/agentdeck/issues/3200#issuecomment-6223939073"
    escalated = [_event("escalated", "a" * 40, at, chat="eerovil/review-chats#5914", url=url)]
    waits = (SimpleNamespace(
        kind="review", repository="eerovil/agentdeck", number=9, deadline=UNTIL.timestamp(),
        target="the review of pull request eerovil/agentdeck#9", work_id="", session_key="",
    ),)
    found = _derived_with_reviews({}, history=escalated, waits=waits)
    assert found.kind == REVIEW_ESCALATED and found.at == at
    assert found.line.startswith(
        "Needs you — the reviewer escalated it to you (review-chats#5914) · "
    )
    # The line opens the escalation comment, which holds the question (#3216 review).
    assert derived_story(card(derived=found)).summary_href == "https://github.com/eerovil/agentdeck/issues/3200#issuecomment-6223939073"
    row = front_row(card(derived=found), current=False)
    assert (row.section, row.attention.category) == ("needs_you", "needs_answer")
    # A push moves past the escalated head, and a review asked again replaces it.
    assert _derived_with_reviews({}, history=escalated, head="b" * 40).kind == ENDED
    again = [*escalated, _event("asked", "a" * 40, datetime.now(UTC))]
    assert _derived_with_reviews({}, history=again, waits=waits).kind == REVIEW


def test_ready_for_merge_once_the_release_waits_only_for_a_person():
    """#2960: issues#387, store#3548 and issues#668 were reviewed and tested and waited for
    a person's Merge, and read Stopped under Needs answer."""
    awaiting = {"eerovil/agentdeck#9": "a" * 40}
    found = _derived_with_reviews({}, awaiting=awaiting)
    assert (found.kind, found.pr) == (READY, 9) and found.line.startswith("Ready for merge")
    row = front_row(card(derived=found), current=False)
    assert (row.section, row.attention.category) == ("needs_you", "ready_for_merge")
    assert [button.label for button in row.buttons] == ["Merge", "Open", "Hide"]
    # A push since the release's answer is a head nobody reviewed: not ready.
    assert _derived_with_reviews({}, awaiting=awaiting, head="b" * 40).kind == ENDED
    # #4753: Merge pressed, the release no longer waits for a person, and nothing held the
    # Work until the merge landed: it read ended, and its agent was asked for a next step
    # seconds before the deck's own merged message. The press is the deck's wait now, also
    # while GitHub's checks run; whatever the release says the agent owes still reads ended.
    at = datetime.now(UTC).timestamp() - 60
    pressed = {"asked": {"at": at, "pulls": {"eerovil/agentdeck#9": {"digest": "d"}}}}
    for more in ({}, {"waiting_checks": True, "hold": {"why": "checks pending", "since": 5.0}}):
        found = _derived_with_reviews({}, entry={**pressed, **more})
        assert found.kind == WAITING and "its pull request" in found.line, more
    # Quiet is counted from the press: the Work sat ready for hours before it.
    assert found.deadline == datetime.fromtimestamp(at, UTC) + PR_STALE
    long_ago = {"asked": {**pressed["asked"], "at": at - PR_STALE.total_seconds()}}
    assert _derived_with_reviews({}, entry=long_ago).kind == PR_STUCK
    fix = {"asked": {"at": at, "pulls": {"eerovil/agentdeck#9": {"held": {"at": 2.0}}}}}
    failed = {"hold": {"why": "the tests failed", "since": at}}
    for owed in ({"needs_verify": True}, failed, fix):
        assert _derived_with_reviews({}, entry={**pressed, **owed}).kind == ENDED, owed
    untimed = ({"asked": None}, {"asked": True}, {"asked": {"pulls": {}}}, {"asked": {"at": True}})
    for none in untimed:
        assert _derived_with_reviews({}, entry=none).kind == ENDED, none
    # A project that merges on its own has no press: reviewed and tested, held only for
    # GitHub's checks, is the deck's wait too, from when that hold began.
    checks = {"waiting_checks": True, "hold": {"why": "checks pending", "since": at}}
    found = _derived_with_reviews({}, entry=checks)
    assert found.kind == WAITING and found.deadline == datetime.fromtimestamp(at, UTC) + PR_STALE
    assert _derived_with_reviews({}, entry={**checks, "needs_verify": True}).kind == ENDED
    assert _derived_with_reviews({}, entry={"waiting_checks": True}).kind == ENDED, "undated"
    assert _derived_with_reviews({}, entry={"hold": checks["hold"]}).kind == ENDED
    assert _derived_with_reviews({}, entry=pressed, draft=True).kind == ENDED
    # Another repository's pull request reads the same: no line names one (#3720).
    other = _derived_with_reviews(
        {}, repository="northwind/abacus",
        awaiting={"northwind/abacus#9": "a" * 40},
    )
    assert other.line.startswith("Ready for merge") and other.pr == 9
    # A review still open wins: the release only answers for a reviewed head.
    reviewing = {("eerovil/agentdeck", 9): (_open("a" * 40),)}
    assert _derived_with_reviews(reviewing, awaiting=awaiting, passes={}).kind == REVIEW
    # #3324: the pass is recorded from the verdict comment and its chat closes seconds
    # later. The chat that passed it is answered, while a chat opened after it reviews again.
    at = (AT + timedelta(minutes=4)).timestamp()
    passes = {"eerovil/agentdeck#9": {"head": "a" * 40, "at": at}}
    answered = {("eerovil/agentdeck", 9): (_open("a" * 40, opened_at=AT),)}
    found = _derived_with_reviews(answered, awaiting=awaiting, passes=passes)
    assert found.kind == READY
    assert front_row(card(derived=found), current=False).attention.category == "ready_for_merge"
    again = {("eerovil/agentdeck", 9): (_open("a" * 40, opened_at=AT + timedelta(minutes=5)),)}
    # A review asked again writes its ask beside its chat (#3956 review: a chat alone is not one).
    ask = [_event("asked", "a" * 40, AT + timedelta(minutes=5))]
    found = _derived_with_reviews(again, awaiting=awaiting, passes=passes, history=ask)
    assert found.kind == REVIEW
    # The rest of issues#791's sequence on that same head: a later review escalates to the
    # owner, who answers; a re-review the agent asks for then passes clean, Merge and all.
    chat = "eerovil/review-chats#6384"
    escalated = [_event("escalated", "a" * 40, AT + timedelta(minutes=7), chat=chat)]
    found = _derived_with_reviews({}, awaiting=awaiting, passes=passes, history=escalated)
    assert found.kind == REVIEW_ESCALATED, "the escalation still waits for the owner"
    assert front_row(card(derived=found), current=False).attention.category == "needs_answer"
    # #3859: the owner accepts it instead (``review-accepted``): its row at that head after the
    # escalation answers it, though no newer review chat replaces the escalated one.
    accepted = [*escalated, _event("accepted", "a" * 40, AT + timedelta(minutes=8))]
    found = _derived_with_reviews({}, awaiting=awaiting, history=accepted)
    assert found.kind == READY
    assert front_row(card(derived=found), current=False).attention.category == "ready_for_merge"
    elsewhere = [*escalated, _event("accepted", "b" * 40, AT + timedelta(minutes=8))]
    found = _derived_with_reviews({}, awaiting=awaiting, history=elsewhere)
    assert found.kind == REVIEW_ESCALATED, "a pass at another head answers nothing at this one"
    # The re-review's chat replaces the escalated one upstream (only the newest counts).
    opened = AT + timedelta(minutes=9)
    rereview = {("eerovil/agentdeck", 9): (_open("a" * 40, chat=6386, opened_at=opened),)}
    reask = [_event("asked", "a" * 40, opened)]
    found = _derived_with_reviews(rereview, awaiting=awaiting, passes=passes, history=reask)
    assert found.kind == REVIEW
    passes["eerovil/agentdeck#9"]["at"] = (AT + timedelta(minutes=12)).timestamp()
    found = _derived_with_reviews(rereview, awaiting=awaiting, passes=passes, history=reask)
    assert found.kind == READY, "its chat still open for a few seconds after the pass"
    row = front_row(card(derived=found), current=False)
    assert row.attention.category == "ready_for_merge"
    assert [button.label for button in row.buttons] == ["Merge", "Open", "Hide"]


def test_a_closed_issue_with_an_open_pull_request_follows_the_pull_request():
    """#3187: trailhead issues#753 was closed by another chat while store#3593 was ready, read
    "Issue closed — finish it?", and was finished with store#3593 never merged."""
    found = status(closed=True, pr_open=True, ready_pr=3593)
    assert (found.kind, found.line, found.pr) == (
        READY, "Ready for merge · issue closed", 3593
    )
    review = status(closed=True, pr_open=True, review_pr=9, review_since=AT)
    assert review.line == "In review — since 09:40 · issue closed"
    assert review.summary == "since 09:40 · issue closed"
    failed = dict(live_result="failed", live_line="live check failed: 500")
    assert status(closed=True, pr_open=True, ready_pr=9, **failed).kind == READY
    # No registered pull request open: unchanged.
    assert status(closed=True, ready_pr=3593).line == "Issue closed — finish it?"
    assert status(closed=True, pr_open=True, finished=True).line == "Finished"


def test_a_wait_on_its_own_pull_request_does_not_hide_ready_for_merge():
    """#3003: trailhead issues#667, #679 and #680 were reviewed and tested, and read "Waiting on
    pull request …" because their agents waited for their own pull request to merge."""
    from agentdeck.wake_on import (
        KIND_COMMIT,
        KIND_NEEDS_YOU,
        KIND_PULL_REQUEST,
        KIND_REVIEW,
        KIND_TIME,
        WakeRequest,
    )

    def wait(kind, repository="eerovil/agentdeck", number=9, note="", sha=""):
        return WakeRequest(
            id=f"w-{kind}-{number}", session_key="s", chat_id="chat-a", kind=kind,
            repository=repository, number=number, deadline=(NOW + timedelta(days=1)).timestamp(),
            note=note, sha=sha,
        )

    awaiting = {"eerovil/agentdeck#9": "a" * 40}
    own = (wait(KIND_PULL_REQUEST, repository="eerovil/AgentDeck"),)
    assert _derived_with_reviews({}, awaiting=awaiting, waits=own).kind == READY
    # #3863: docker#241 also kept a CI wait on its reviewed, tested head.
    ci = wait(KIND_COMMIT, number=None, sha="a" * 12)
    assert _derived_with_reviews({}, awaiting=awaiting, waits=(*own, ci)).kind == READY
    assert _derived_with_reviews({}, waits=(ci,)).kind == WAITING
    # Not ready yet: the same wait is what the Work waits on, and says what the pull request
    # itself waits for (#3097).
    fresh = datetime.now(UTC) - timedelta(minutes=5)
    found = _derived_with_reviews({}, waits=own, ended=fresh)
    assert found.kind == WAITING
    assert found.line.startswith(
        "Waiting on its pull request — not reviewed at its head, until "
    )
    # #4124: a pass the deck keeps until it can read the diff says so, not "not reviewed".
    held = {"why": "x", "words": "review passed; waiting to read its diff", "since": fresh}
    found = _derived_with_reviews({}, waits=own, ended=fresh, entry={"hold": held})
    assert found.line.startswith(
        "Waiting on its pull request — review passed; waiting to read its diff, until "
    )
    # #4575: store#4161's review waited on its agent's own pre-review-done, and the wait on its
    # merge read Waiting, then Needs retry three hours on. Nothing moves it but the agent, so
    # the Work reads as ended and its agent is asked (``ask_for_next_steps``).
    held = _derived_with_reviews({}, waits=own, ended=fresh, pre_review={"eerovil/agentdeck#9"})
    assert held.kind == ENDED
    other = _derived_with_reviews({}, waits=own, ended=fresh, pre_review={"eerovil/agentdeck#8"})
    assert other.kind == WAITING
    # #5184: turned back to draft on the owner's word, its old checklist holds nothing: the
    # wait on it is a real wait, not an ending that asks for pre-review-done.
    draft = _derived_with_reviews(
        {}, waits=own, ended=fresh, pre_review={"eerovil/agentdeck#9"}, draft=True
    )
    assert draft.kind == WAITING
    # A wait on that pull request's review is no next step either (#4575 review).
    review = (wait(KIND_REVIEW),)
    held = _derived_with_reviews({}, waits=review, ended=fresh, pre_review={"eerovil/agentdeck#9"})
    assert held.kind == ENDED
    # #5532: a review start the router keeps back says why, and when it tries again.
    retry = datetime.now(UTC) + timedelta(minutes=5)
    why = "3 agent reviews already run (the cap)"
    holds = {"eerovil/agentdeck#9": {"held": why, "retry_at": retry.timestamp()}}
    found = _derived_with_reviews({}, waits=review, ended=fresh, holds=holds)
    assert found.kind == WAITING
    assert found.line.startswith(
        f"Waiting on the review of its pull request (not started: {why};"
        f" next try {deck_clock(retry)}), until "
    ), found.line
    plain = _derived_with_reviews({}, waits=review, ended=fresh)
    assert plain.line.startswith("Waiting on the review of its pull request, until ")
    # #3097: abacus#2084's pass was lost, and its Work read Waiting for a day.
    stuck = _derived_with_reviews({}, waits=own)
    assert stuck.kind == "pr_stuck" and stuck.line.endswith(f"nothing since {deck_clock(AT)}")
    row = front_row(card(derived=stuck), current=False)
    assert (row.section, row.attention.category, row.attention.bug) == (
        "needs_you", "needs_retry", ""
    )
    # #4579: held hours on a ready head no review ever started on is the deck's bug (store#4161
    # waited 6 h on a review nobody started); findings at that head, or another hold, are not.
    unreviewed = {"hold": {"why": f"eerovil/agentdeck#9 has no review pass at {'a' * 12}",
                           "words": "not reviewed at its head", "since": AT.timestamp(),
                           "green": True}}
    never = _derived_with_reviews({}, waits=own, entry=unreviewed)
    assert never.kind == "pr_stuck" and never.bug
    # Red or unread tests stop pre-review-done themselves, an older head or another pull
    # request is not this one, and an asked review has started: none is the bug.
    for hold in (
        {"green": False},
        {"green": None},
        {"why": f"eerovil/agentdeck#9 has no review pass at {'b' * 12}"},
        {"why": f"eerovil/agentdeck#8 has no review pass at {'a' * 12}"},
    ):
        other = {"hold": {**unreviewed["hold"], **hold}}
        assert not _derived_with_reviews({}, waits=own, entry=other).bug, hold
    asked = [_event("asked", "a" * 40, AT - timedelta(minutes=5))]
    assert not _derived_with_reviews({}, waits=own, entry=unreviewed, history=asked).bug
    row = front_row(card(derived=never), current=False)
    assert (row.attention.category, row.attention.bug) == ("needs_retry", "review_never_started")
    reviewed = [_event("changes", "a" * 40, AT - timedelta(minutes=5), told=True)]
    found = _derived_with_reviews({}, waits=own, entry=unreviewed, history=reviewed)
    assert found.kind == "pr_stuck" and not found.bug
    untested = {"hold": {"why": "eerovil/agentdeck#9 has no green verification at x",
                         "words": "no test run started", "since": AT.timestamp()}}
    assert not _derived_with_reviews({}, waits=own, entry=untested).bug
    # The release's own hold, and findings after it, read in its words.
    since = (datetime.now(UTC) - timedelta(minutes=30)).timestamp()
    tests = {"hold": {"why": "x", "words": "no test run started", "since": since}}
    assert "— no test run started," in _derived_with_reviews({}, waits=own, entry=tests).line
    after = datetime.fromtimestamp(since + 60, UTC)
    told = [_event("changes", "a" * 40, after, told=True)]
    found = _derived_with_reviews({}, waits=own, entry=tests, history=told)
    assert ", sent to the agent, until" in found.line
    lost = [_event("findings", "a" * 40, after, told=False)]
    found = _derived_with_reviews({}, waits=own, entry=tests, history=lost)
    assert "not sent: no chat owns it" in found.line
    # Findings from before the hold moved are answered; findings at another head say nothing.
    old = [_event("changes", "a" * 40, datetime.fromtimestamp(since - 60, UTC))]
    assert "findings" not in _derived_with_reviews({}, waits=own, entry=tests, history=old).line
    moved = [_event("changes", "b" * 40, after, told=True)]
    found = _derived_with_reviews({}, waits=own, entry=tests, history=moved)
    assert "asked for changes" not in found.line
    # #4089: of several pull requests the line names each one and what it lacks.
    from agentdeck.review_history import HeadReview
    from agentdeck.web.work_view import _pr_hold

    several = {"words": "Merge pressed; not reviewed at its head", "since": since}
    several |= {
        "why": "o/quarry#77 has no review pass",
        "pulls": [{"pull": "o/store#3", "lacks": "checks are pending"}],
    }
    state = SimpleNamespace(
        work_release=SimpleNamespace(store=SimpleNamespace(get=lambda _w: {"hold": several}))
    )
    found = HeadReview()
    held = _pr_hold(SimpleNamespace(state=state), WORK, ((None, found), (None, found)))
    assert held.words == (
        "Merge pressed; quarry#77: not reviewed at its head; store#3: checks are pending"
    )
    # #3097: store#3553 was reviewed and green, and held by the spec-only label.
    held = {"hold": {"why": "y", "words": "held: spec-only label", "person": True, "since": since}}
    found = _derived_with_reviews({}, waits=own, entry=held)
    assert found.line == "Needs you — its pull request held: spec-only label"
    row = front_row(card(derived=found), current=False)
    assert (row.section, row.attention.category) == ("needs_you", "release_blocked")
    # #4294: a wait on anything else (another pull request, a render) no longer hides the
    # Merge: Ready comes first and names that wait after its own words.
    for other in (
        wait(KIND_PULL_REQUEST, number=10),
        wait(KIND_PULL_REQUEST, repository="eerovil/other"),
        wait(KIND_TIME, repository="", number=None, note="the render"),
        wait(KIND_COMMIT, number=None, sha="b" * 12),
        wait(KIND_COMMIT, repository="eerovil/other", number=None, sha="a" * 12),
    ):
        found = _derived_with_reviews({}, awaiting=awaiting, waits=(other,))
        assert found.kind == READY, other
        assert " · also waiting on " in found.line and ", until " in found.line
        assert found.deadline is not None
        assert merge_labels(found) == ["Merge", "Open", "Hide"]
        # Not ready, the same wait is what the Work reads.
        assert _derived_with_reviews({}, waits=(other,)).kind == WAITING
    # #4820: a needs-you wait is about every Work and never ends, so it is no step of this one.
    everyone = replace(wait(KIND_NEEDS_YOU, repository="", number=None), deadline=0.0)
    assert _derived_with_reviews({}, waits=(everyone,)).kind != WAITING
    ready = _derived_with_reviews({}, awaiting=awaiting, waits=(everyone,))
    assert ready.kind == READY and " · also waiting on " not in ready.line


def test_the_light_review_line_shows_beside_a_hold_and_reads_review_events(tmp_path):
    """#4401 review: a held light pull request still says which review it takes, and a review
    asked or answered shows it as full review."""
    from agentdeck import review_history
    from agentdeck.db import Db
    from agentdeck.review_history import HeadReview
    from agentdeck.web.work_view import _pr_hold

    db = Db(tmp_path / "control.db")
    pull, head = "acme/robot#5", "c" * 40
    db.put_light_review(pull, "acme/robot", {"heads": {head: {"decision": "light"}}})
    events: list = []
    hold: dict = {}
    state = SimpleNamespace(
        db=db,
        app_state=SimpleNamespace(review_events=lambda _pull: list(events)),
        work_release=SimpleNamespace(store=SimpleNamespace(get=lambda _w: dict(hold))),
    )
    output = SimpleNamespace(draft=False, head=head, repository="acme/robot", number=5)
    app = SimpleNamespace(state=state)

    def words():
        return _pr_hold(app, WORK, ((output, HeadReview()),)).words

    assert words().startswith("Light review: no reviewer")
    hold["hold"] = {"words": "checks are pending", "since": 1.0}
    assert words().startswith("checks are pending. Light review: no reviewer")
    events.append(review_history.ReviewEvent(pull, head, 1.0, review_history.ASKED, "k"))
    assert words() == "checks are pending. Full review: a full review was asked for or ran"


def test_a_quiet_review_is_reported_as_agentdecks_bug_not_a_review_to_start():
    """#2960: every ready head is reviewed by itself, so there is no Needs review. A quiet
    chat is the deck's to retry first (also while it waits for room); only one that went
    quiet again after that retry is a bug."""
    quiet = dict(review_pr=9, review_since=AT, review_stuck_at=NOW - timedelta(minutes=1))
    queued = front_row(card(derived=status(**quiet)), current=False)
    assert (queued.section, queued.attention) == ("active", None)
    found = status(**quiet, review_retried=True)
    row = front_row(card(derived=found), current=False)
    assert (row.attention.category, row.attention.bug) == ("needs_retry", "review_stuck")


def test_a_turn_that_ends_without_a_next_step_is_asked_about_once():
    """#2960: a chat that only reported ("Prod stays as it is, as you chose.") rested in
    Needs answer. Now the deck asks its agent once; a second such ending is a bug."""
    first = status(last_text="Prod stays as it is.", ended_at=AT, asks=True)
    assert (first.kind, first.line) == (ENDED, "Working — asking the agent for its next step")
    asked = NOW - timedelta(minutes=2)
    waiting = status(ended_at=AT, asks=True, nudged_at=asked, nudged_for=AT)
    assert waiting.kind == NUDGED and waiting.deadline == asked + NUDGE_GRACE
    assert front_row(card(derived=waiting), current=False).section == "active"
    # The answering turn ended without a next step again: AgentDeck reports it.
    again = status(
        last_text="Done.", ended_at=NOW, asks=True, nudged_at=asked, nudged_for=AT
    )
    assert again.kind == UNFINISHED and again.bug
    row = front_row(card(derived=again), current=False)
    assert (row.attention.category, row.attention.bug) == (
        "needs_retry", "ended_without_next_step"
    )
    assert [button.label for button in row.buttons] == ["Message", "Open", "Hide"]
    # Nothing ran within the grace.
    late = status(
        ended_at=AT, asks=True, nudged_at=NOW - NUDGE_GRACE, nudged_for=AT
    )
    assert late.kind == UNFINISHED and late.bug
    # A deck that does not ask (staging) shows the same line, never a bug.
    quiet = status(ended_at=AT)
    assert quiet.kind == UNFINISHED and not quiet.bug
    assert front_row(card(derived=quiet), current=False).attention.bug == ""


def _asking_app(tmp_path, cards_state):
    from agentdeck.work_endings import EndingLedger

    scheduled = []
    messages = SimpleNamespace(
        exists=lambda key: any(m.id == key for m in scheduled), schedule=scheduled.append
    )
    published = []
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_endings=EndingLedger(tmp_path / "work-endings.json", clock=lambda: NOW),
            scheduled_messages=messages,
            app_state=SimpleNamespace(
                **vars(cards_state), bus=SimpleNamespace(publish=published.append)
            ),
        )
    )
    return app, scheduled, published


def test_the_overview_pass_sends_one_request_and_forgets_a_work_that_rests_again(tmp_path):
    from agentdeck.web.work_view import ask_for_next_steps
    from agentdeck.work_endings import message_id

    app, scheduled, published = _asking_app(tmp_path, _state(_session()))
    ended = card(derived=status(ended_at=AT, asks=True))
    assert ask_for_next_steps(app, [ended]) == 1
    assert ask_for_next_steps(app, [ended]) == 1, "a repeat pass re-records, never re-sends"
    assert [m.id for m in scheduled] == [message_id(ended.work_id, AT)]
    assert scheduled[0].chat_id == "chat-a" and "question box" in scheduled[0].text
    from agentdeck.work_endings import COMPLETION_CHECK, EndingLedger

    assert scheduled[0].text.count(COMPLETION_CHECK) == 1
    assert "safe, reversible offline experiment" in COMPLETION_CHECK
    assert "research-only requests and stops" in COMPLETION_CHECK
    assert "finish independent work" in COMPLETION_CHECK
    assert "ask for the specific missing decision" in COMPLETION_CHECK
    app.state.work_endings = EndingLedger(tmp_path / "work-endings.json", clock=lambda: NOW)
    ask_for_next_steps(app, [ended])
    assert len(scheduled) == 1
    # #5395: completing an experiment can leave the original request unfinished.
    text = scheduled[0].text
    assert text.index("original issue and the person's follow-ups") < text.index("close the issue")
    assert "narrow or stop the work" in text
    assert "leaves the scope and permissions unchanged" in text
    assert "If the main task still stands" in text
    assert "apply its findings to the main task and continue within your authority" in text
    assert "give your recommendation and ask" in text
    assert published
    ledger = app.state.work_endings
    assert ledger.get(ended.work_id) == (NOW, AT)
    # Working on the answer keeps the request; a proper resting state forgets it.
    ask_for_next_steps(app, [card(derived=status(running=True))])
    assert ledger.get(ended.work_id) == (NOW, AT)
    ask_for_next_steps(app, [card(derived=status(question="Which?"))])
    assert ledger.get(ended.work_id) == (None, None)
    # So does a Work handed to a tester (#5109).
    ask_for_next_steps(app, [ended])
    testing = status(ready_pr=40, tester="Kuutti")
    assert testing.kind == TESTING
    ask_for_next_steps(app, [card(derived=testing)])
    assert ledger.get(ended.work_id) == (None, None)


def test_a_review_stuck_after_the_decks_own_reviewer_tells_the_work_chat_once(tmp_path):
    """#3356: store#3633's review stopped with no verdict and nothing told its Work chat."""
    from agentdeck.web.work_view import ask_for_next_steps
    from agentdeck.work_endings import review_stuck_id

    app, scheduled, _published = _asking_app(tmp_path, _state(_session()))
    past_quiet = dict(
        review_pr=9, review_since=AT, review_active=AT, review_chat=6508,
        review_stuck_at=NOW - timedelta(minutes=1), review_retried=True, review_held=True,
    )
    # Held for a person past the quiet deadline (needs-more-info, or a bare `blocked` with no
    # reviewer's `Blocked:`): stuck, but not failed, so the Work chat is not told.
    held = card(derived=status(**past_quiet))
    assert held.derived.kind == REVIEW_STUCK and not held.derived.review_failed
    assert ask_for_next_steps(app, [held]) == 0 and scheduled == []
    stuck = card(derived=status(**past_quiet, review_stopped_by_ours=True))
    assert stuck.derived.kind == REVIEW_STUCK and stuck.derived.review_failed
    assert ask_for_next_steps(app, [stuck]) == 1
    assert ask_for_next_steps(app, [stuck]) == 0, "told once per review chat"
    assert [m.id for m in scheduled] == [review_stuck_id(stuck.work_id, 6508)]
    assert scheduled[0].chat_id == "chat-a"
    assert "PR #9" in scheduled[0].text and "No reviewer said why." in scheduled[0].text
    assert "review-request" in scheduled[0].text
    # Nobody came even after the deck's retry: failed too, told once for its own chat.
    quiet = dict(past_quiet, review_held=False, review_chat=6509)
    nobody = card(derived=status(**quiet))
    assert nobody.derived.review_failed and ask_for_next_steps(app, [nobody]) == 1


def test_a_pass_that_failed_a_read_asks_no_work_for_a_next_step(tmp_path, monkeypatch):
    """#3031: the job queue read timed out, so agentdeck#3008's queued verification job was
    missing from the pass and its Work read as ended; the deck asked it for a next step."""
    from agentdeck.web.work_view import ask_for_next_steps

    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    ended = card(derived=status(ended_at=AT, asks=True))
    assert ask_for_next_steps(app, [ended], degraded=("runtime/jobs",)) == 0
    # #5470: a broken SQLite read must not look like a successful empty handoff query.
    import sqlite3

    from agentdeck.db import Db

    db = Db(tmp_path / "handoffs.db")
    app.state.scheduled_messages.handoffs = db.scheduled_message_handoffs
    degraded = []
    token = work_view._DEGRADED.set(degraded)
    try:
        with monkeypatch.context() as patch:
            def failed():
                raise sqlite3.OperationalError("locked")

            patch.setattr(db, "_reading", failed)
            assert work_view._pass_reads(app).message_handoffs == {}
            assert degraded == ["message_handoffs"]
            assert ask_for_next_steps(app, [ended], degraded=degraded) == 0
        degraded.clear()
        assert work_view._pass_reads(app).message_handoffs == {} and not degraded
    finally:
        work_view._DEGRADED.reset(token)
        db.close()
    assert scheduled == []
    assert app.state.work_endings.get(ended.work_id) == (None, None)
    assert ask_for_next_steps(app, [ended]) == 1, "the next whole pass asks"


async def test_a_pass_while_the_runtime_restarts_is_degraded(monkeypatch):
    """#3487: a deploy restarted the runtime, so no open question could be read and each
    Work waiting on one read as ended; the deck asked it for a next step, cutting the
    question off. A web that has not reached the runtime yet knows no more than one that
    lost it; a runtime that answered, even with a refusal, is known."""
    from pathlib import Path

    import httpx

    from agentdeck.models import Account
    from agentdeck.providers import PROVIDERS
    from agentdeck.providers.claude_code.worker_client import ClaudeWorkerClient
    from agentdeck.web import work_view

    account = Account("claude_code:main", "claude_code", "main", Path("/tmp/cfg"))
    replies: list[int | None] = []

    def runtime(request):
        if replies[-1] is None:
            raise httpx.ConnectError("no socket", request=request)
        return httpx.Response(replies[-1], json={"workers": []})

    client = ClaudeWorkerClient(account, transport=httpx.MockTransport(runtime))
    monkeypatch.setitem(PROVIDERS["claude_code"]._workers, account.key, client)
    app = SimpleNamespace(state=SimpleNamespace(assistant=SimpleNamespace(accounts=[account])))

    def degraded() -> list[str]:
        found: list[str] = []
        token = work_view._DEGRADED.set(found)
        try:
            work_view._note_interactions_unknown(app)
        finally:
            work_view._DEGRADED.reset(token)
        return found

    assert degraded() == ["runtime_interactions"], "not reached yet"
    replies.append(None)
    await client.probe()
    assert degraded() == ["runtime_interactions"], "down"
    replies.append(200)
    await client.refresh()
    assert degraded() == []
    replies.append(None)
    await client.refresh()
    assert degraded() == ["runtime_interactions"], "lost again"
    replies.append(503)
    await client.refresh()
    assert degraded() == ["runtime_interactions"], "failing is not an answer"
    await client.probe()
    assert degraded() == ["runtime_interactions"], "nor through probe"
    replies.append(404)
    await client.refresh()
    assert degraded() == [], "workers switched off: nothing will be asked, so nothing is hidden"


async def test_an_ended_works_issue_is_reread_once_before_it_is_asked(tmp_path):
    """#3143: an errand agent closed its issue as its last act, the ``closed`` delivery was
    dropped, and the deck asked it for a next step, then reported it as a bug."""
    from agentdeck.web.work_view import (
        ENDING_REREAD_TRIES,
        ask_for_next_steps,
        reread_ended_issues,
    )

    app, scheduled, published = _asking_app(tmp_path, _state(_session()))
    reads, failing, unread = [], {2}, {6}

    async def refresh(refs, *, limit):
        reads.append(list(refs))
        if refs[0][1] in failing:
            raise RuntimeError("gh is down")
        return 0 if refs[0][1] in unread else 1

    app.state.issues = SimpleNamespace(refresh_issue_records=refresh)
    ended = card(derived=status(ended_at=AT, asks=True))
    held = await reread_ended_issues(app, [ended])
    assert held == {ended.work_id} and published == [WORK_INPUTS_TOPIC]
    assert ask_for_next_steps(app, [ended], held=held) == 0 and scheduled == []
    # Still open on the next pass: read once per turn end, so it is asked now.
    assert await reread_ended_issues(app, [ended]) == frozenset()
    assert ask_for_next_steps(app, [ended]) == 1
    # #5033: a merge checked live is read as its wait for the close starts, and again once
    # the wait is over and the same ending is about to be asked about.
    closing = replace(
        card(derived=status(ended_at=JUST, merged=True, live_result="verified")),
        work_id=WorkRef(WORK.repository, 7).work_id,
    )
    assert closing.derived.kind == "live_done"
    assert await reread_ended_issues(app, [closing]) == {closing.work_id}
    assert await reread_ended_issues(app, [closing]) == frozenset()
    asked = replace(closing, derived=replace(closing.derived, kind="ended"))
    assert await reread_ended_issues(app, [asked]) == {closing.work_id}
    assert await reread_ended_issues(app, [asked]) == frozenset()

    def other(number, derived):
        return replace(card(derived=derived), work_id=WorkRef(WORK.repository, number).work_id)

    # A Work reported as a bug is read too; a person's ending, a degraded pass and a
    # working Work are neither read nor held.
    bug = other(1, status(ended_at=AT, asks=True, nudged_at=AT))
    quiet = other(3, status(ended_at=AT))
    working = other(4, status(running=True))
    reads.clear()
    assert await reread_ended_issues(app, [bug], degraded=("runtime/jobs",)) == frozenset()
    assert await reread_ended_issues(app, [bug, quiet, working]) == {bug.work_id}
    assert reads == [[(WORK.repository, 1)]]
    # #3144 review: a failed read holds the Work and is tried again on the next pass...
    failed = other(2, status(ended_at=AT, asks=True))
    assert await reread_ended_issues(app, [failed]) == {failed.work_id}
    failing.clear()
    assert await reread_ended_issues(app, [failed]) == {failed.work_id}
    assert await reread_ended_issues(app, [failed]) == frozenset(), "read now"
    # #3144 review: so does a read that refreshed nothing, such as another process's lease.
    leased = other(6, status(ended_at=AT, asks=True))
    assert await reread_ended_issues(app, [leased]) == {leased.work_id}
    unread.clear()
    assert await reread_ended_issues(app, [leased]) == {leased.work_id}
    assert await reread_ended_issues(app, [leased]) == frozenset(), "read now"
    # ...but only so often, so a GitHub outage cannot hold it from being asked for good.
    failing.add(5)
    stuck = other(5, status(ended_at=AT, asks=True))
    for _ in range(ENDING_REREAD_TRIES):
        assert await reread_ended_issues(app, [stuck]) == {stuck.work_id}
    assert await reread_ended_issues(app, [stuck]) == frozenset()


async def test_a_work_is_asked_only_once_the_refresher_shows_its_ending(
    tmp_path, monkeypatch
):
    """#3103: the pass asked northwind/issues#530 before it replaced the snapshot, so delivery
    read the previous one and refused the request. The ledger counted it as asked, so the next
    ending was reported as a bug."""
    from agentdeck.web import work_view
    from agentdeck.web.work_view import WorkOverview, WorkOverviewService

    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    ended = card(derived=status(ended_at=AT, asks=True))
    service = WorkOverviewService(app)
    service.overview = WorkOverview(())
    stale: list[bool] = []
    real_schedule = app.state.scheduled_messages.schedule

    def schedule(message):
        stale.append(service.overview.cards != (ended,))
        return real_schedule(message)

    async def load(_app, *, now, changed_since=None):
        return WorkOverview((ended,), degraded=degraded)

    async def scanned(_app):
        return True

    app.state.scheduled_messages.schedule = schedule
    monkeypatch.setattr(work_view, "load_work_overview", load)
    monkeypatch.setattr(work_view, "sessions_scanned", scanned)
    degraded: tuple[str, ...] = ("runtime/jobs",)
    await service.refresh()
    assert scheduled == [], "a pass that failed a read still asks nothing"
    degraded = ()
    await service.refresh()
    assert stale == [False] and len(scheduled) == 1
    # #5136 review: a pass whose cards are equal but whose parents moved still replaces the
    # snapshot, so the owner-answer refusal never reads a stale closed-parent map.
    closed = {"github_issue:o/r#2": "github_issue:o/r#1"}

    async def load(_app, *, now, changed_since=None):
        return WorkOverview((ended,), closed_parents=closed)

    monkeypatch.setattr(work_view, "load_work_overview", load)
    assert not await service.refresh()
    assert (await service.current()).closed_parents == closed


def test_a_work_held_only_for_its_tests_is_asked_to_run_them(tmp_path):
    """#2999: agentdeck#2928's review passed, nobody told its agent, and the request listed
    every ending instead of the one that applied."""
    from agentdeck.web.work_view import ask_for_next_steps
    from agentdeck.work_release import ReleaseStore

    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    store = ReleaseStore(tmp_path / "work-release.json")
    app.state.work_release = SimpleNamespace(store=store)
    ended = card(derived=status(ended_at=AT, asks=True))
    store.put(ended.work_id, {"passes": {}, "waiting_tests": True, "needs_verify": True})
    assert ask_for_next_steps(app, [ended]) == 1
    assert "its review passed" in scheduled[0].text
    assert "question box" not in scheduled[0].text
    assert "offline experiment" not in scheduled[0].text


def test_a_work_whose_review_waits_on_its_checklist_is_asked_for_pre_review_done(
    tmp_path, monkeypatch
):
    """#4575: store#4161's agent took a minor verdict's pass as carried and waited on the
    merge for nine hours; the request names the one step that moves it."""
    from agentdeck.web.work_view import ask_for_next_steps
    from agentdeck.work_facts import OutputFact

    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    app.state.work_router = SimpleNamespace(
        pre_review_held=lambda pull: pull == "eerovil/agentdeck#9"
    )
    output = OutputFact(
        url="https://github.com/eerovil/agentdeck/pull/9", repository="eerovil/agentdeck",
        number=9, found_by="registered", state="open", head="a" * 40,
    )
    ended = card(derived=status(ended_at=AT, asks=True), outputs=(output,))
    assert ask_for_next_steps(app, [ended]) == 1
    text = scheduled[0].text
    assert "pre-review-done" in text and '{"pull_request": "eerovil/agentdeck#9"}' in text
    assert "question box" not in text
    # #5184: a pull request went back to draft on the owner's word, and the request
    # still said to call pre-review-done now; a draft is asked for an ordinary next step.
    scheduled.clear()
    drafted = card(
        derived=status(ended_at=AT - timedelta(seconds=1), asks=True),
        outputs=(replace(output, draft=True),),
    )
    assert ask_for_next_steps(app, [drafted]) == 1
    assert "pre-review-done" not in scheduled[0].text
    # Two held pull requests: the request gives a body for each (#4575 review).
    app.state.work_router = SimpleNamespace(pre_review_held=lambda pull: True)
    second = replace(output, url=output.url.replace("/9", "/10"), number=10)
    ended = card(derived=status(ended_at=AT, asks=True), outputs=(output, second))
    scheduled.clear()
    assert ask_for_next_steps(app, [ended]) == 1
    text = scheduled[0].text
    assert '{"pull_request": "eerovil/agentdeck#9"}' in text
    assert '{"pull_request": "eerovil/agentdeck#10"}' in text
    assert "checklist in this chat" in text
    assert "prepare" in text and "Reuse that action" in text
    # While the Work's design review is asked and unanswered, pre-review-done would be
    # refused: the request says to wait for its verdict first (#4781).
    from agentdeck.web import work_view

    monkeypatch.setattr(work_view, "_design_waits", lambda app, work_id: True)
    scheduled.clear()
    later = status(ended_at=AT + timedelta(seconds=1), asks=True)
    assert ask_for_next_steps(app, [replace(ended, derived=later)]) == 1
    text = scheduled[0].text
    assert "waits on the Work's design review" in text and "it waits on you" not in text
    assert "pass or correction" in text and '{"pull_request": "eerovil/agentdeck#10"}' in text


def test_a_work_whose_verification_failed_is_not_asked_to_run_it_again(tmp_path):
    """#3001 review: the release waits on the tests of a red head too; that agent must fix it."""
    from agentdeck.web.work_view import ask_for_next_steps
    from agentdeck.work_release import ReleaseStore

    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    store = ReleaseStore(tmp_path / "work-release.json")
    app.state.work_release = SimpleNamespace(store=store)
    ended = card(derived=status(ended_at=AT, asks=True))
    store.put(ended.work_id, {"passes": {}, "waiting_tests": True})
    assert ask_for_next_steps(app, [ended]) == 1
    assert "but its review passed" not in scheduled[0].text
    assert "question box" in scheduled[0].text


def test_a_schedule_definition_is_never_asked_for_a_next_step(tmp_path):
    """#2998: northwind/issues#602 ("Weekly SEO audit") stays open on purpose with
    the ``scheduled`` label. The deck asked its chat for a next step, then read Needs retry."""
    from agentdeck.web.work_view import ask_for_next_steps, derived_for

    facts = replace(work_facts(WORK), record={"labels": ["Scheduled "]})
    task = build_work_card(WORK, issue=None, title="Weekly SEO audit", facts=facts)
    assert task.scheduled
    assert not card().scheduled
    app, scheduled, _ = _asking_app(tmp_path, _state(_session(last_text="Filed the run.")))
    app.state.work_router = SimpleNamespace(switched=lambda repository: True)
    app.state.assistant = app.state.wake_on = app.state.control_db = None
    snapshot = SimpleNamespace(state=_state(_session(last_text="Filed the run.")))
    found = derived_for(app, snapshot, WORK, task)
    assert (found.kind, found.line) == (SCHEDULED, "Scheduled — files a new card on its schedule")
    assert not found.bug
    # Already asked before this fix: the request is forgotten, never followed by a bug.
    app.state.work_endings.record(task.work_id, AT)
    assert ask_for_next_steps(app, [replace(task, derived=found)]) == 0
    assert scheduled == [] and app.state.work_endings.get(task.work_id) == (None, None)
    row = front_row(replace(task, derived=found), current=False)
    assert (row.section, row.attention) == ("active", None)
    assert derived_story(replace(task, derived=found)).headline == "Scheduled"
    # A running turn or a question still reads as itself.
    assert status(scheduled=True, running=True).kind == WORKING
    assert status(scheduled=True, question="Which day?").kind == QUESTION


def test_a_parked_work_waits_for_a_person_and_is_never_asked_for_a_next_step(tmp_path):
    """#3560: the owner told northwind/issues#653's agent to check only when asked.
    With nothing to wait on, the deck asked it for a next step after every answer, then read
    Needs retry. The ``parked`` label is how the agent says so."""
    from agentdeck.web.work_view import ask_for_next_steps, derived_for

    facts = replace(work_facts(WORK), record={"labels": ["Parked"]})
    task = build_work_card(WORK, issue=None, title="Box suggestions", facts=facts)
    assert task.parked_label and not card().parked_label
    app, scheduled, _ = _asking_app(tmp_path, _state(_session(last_text="OK, no new cards.")))
    app.state.work_router = SimpleNamespace(switched=lambda repository: True)
    app.state.assistant = app.state.wake_on = app.state.control_db = None
    snapshot = SimpleNamespace(state=_state(_session(last_text="OK, no new cards.")))
    found = derived_for(app, snapshot, WORK, task)
    assert (found.kind, found.line, found.bug) == (PARKED, "Parked — waits for your message", False)
    assert ask_for_next_steps(app, [replace(task, derived=found)]) == 0 and scheduled == []
    assert front_row(replace(task, derived=found), current=False).section == "active"
    assert derived_story(replace(task, derived=found)).headline == "Parked"
    # #4305: listed under Parked, out of Waiting, which lists only automatic waits; a Work
    # waiting on a job is still in Waiting, and the population read names Parked.
    from agentdeck.web.work_view import POPULATION_SECTIONS
    from agentdeck.work_story import front_sections

    parked = front_row(replace(task, derived=found), current=True)
    other = replace(card(derived=status(waits=(("its tests", None),))),
                    work_id="github_issue:o/r#2")
    waiting = front_row(other, current=True)
    assert parked.parked and parked.waits and not waiting.parked and waiting.waits
    front = front_sections([parked, waiting])
    assert [row.card.work_id for row in front.parked] == [WORK.work_id]
    assert [row.card.work_id for row in front.waiting] == [other.work_id]
    assert parked in front.rows and POPULATION_SECTIONS["parked"] == "Parked"
    # A parent row folded over a parked child stands after Live checking (#3622).
    from agentdeck.work_tree import _place

    assert (_place(parked), _place(waiting)) == ("parked", "waiting")
    # Folded, a parent row shows its leading child's status on its own card (#4305 review):
    # Parked goes by that status, so an unparked parent led by a parked child is Parked and a
    # parked parent led by a waiting child is Waiting. A finished parent ranks after Parked.
    from agentdeck.work_story import FINISHED
    from agentdeck.work_tree import fold

    done = replace(waiting, section=FINISHED)
    for parent, child, group in ((done, parked, "parked"), (parked, waiting, "waiting")):
        child_id = f"{parent.card.work_id}-child"
        folded = fold(
            [parent, replace(child, card=replace(child.card, work_id=child_id))],
            parents={child_id: parent.card.work_id},
        )
        assert [row.card.work_id for row in folded] == [parent.card.work_id]
        lead = folded[0]
        assert lead.card.derived.kind == parent.card.derived.kind
        assert (lead.parked, lead.waits) == (group == "parked", True), group
        sections = front_sections(folded)
        assert [row.card.work_id for row in getattr(sections, group)] == [parent.card.work_id]
    # A wayfinder map still counts a parked ticket as waiting, not working: its progress line
    # and its box's colour both read ``waits`` (#4305 review).
    from agentdeck import wayfinder_map
    from agentdeck.work_tree import map_progress

    the_map = replace(waiting, card=replace(waiting.card, labels=(wayfinder_map.MAP_LABEL,)))
    assert map_progress(the_map, [parked], counts=(1, 1)).working == 0
    assert wayfinder_map.ticket_state(
        closed=False, section=parked.section, waits=bool(parked.waits)
    ) == wayfinder_map.WAITING
    # Only a ticket working now is working (#5247): one in its live check, waiting for a try
    # or in testing is not, in the count and on its box alike; a working sibling is both.
    from agentdeck.work_story import AWAITING_TRY, IN_TESTING, LIVE_CHECKING
    from agentdeck.work_tree import working_now

    working = replace(waiting, status=replace(waiting.status, kind="working"))
    others = [replace(waiting, status=replace(waiting.status, kind=kind))
              for kind in (LIVE_CHECKING, AWAITING_TRY, IN_TESTING)]
    assert map_progress(the_map, [working, *others], counts=(0, 4)).working == 1
    boxes = [wayfinder_map.ticket_state(closed=False, section=row.section,
                                        waits=not working_now(row))
             for row in (working, *others)]
    assert boxes == [wayfinder_map.RUNNING] + [wayfinder_map.WAITING] * 3
    assert front_sections([replace(parked, card=replace(parked.card, starred=True))]).starred
    from starlette.templating import Jinja2Templates

    from agentdeck import app as app_mod
    from agentdeck.web import render as render_mod
    from agentdeck.web.work_view import FRONT_PARTS, WorkOverview, render_work_front

    templates = Jinja2Templates(directory=str(app_mod._TEMPLATES_DIR))
    render_mod.register_filters(templates)
    overview = WorkOverview(front=front)
    html = render_work_front(templates, overview, "parked")
    assert 'data-front-group="parked"' in html and "waits for your message" in html
    assert f'data-work-id="{WORK.work_id}"' in html and 'data-front-in="parked"' in html
    assert f'data-work-id="{WORK.work_id}"' not in render_work_front(templates, overview, "waiting")
    assert "parked" in FRONT_PARTS
    assert render_work_front(templates, WorkOverview(front=front_sections([waiting])),
                             "parked").strip() == ""
    # #3733, #3757: whatever pull request is open, a rule that only waits on the person who
    # parked it reads Parked too. issues#855 was parked with its ready store#3687 escalated by
    # the reviewer to the owner, and read Needs answer.
    for waits_on_you in (
        dict(pr_open=True, last_text="Parked.", ended_at=AT, asks=True),
        dict(pr_open=True, escalated_pr=3687, escalated_at=AT),
        dict(pr_open=True, ready_pr=3687, ready_reviewed_at=AT),
        dict(pr_open=True, pr_waits=(("its merge", None),), pr_hold="held", pr_hold_person=True),
        dict(spec_posted_at=AT),
        dict(nudged_at=AT - NUDGE_GRACE, ended_at=AT),
    ):
        assert status(parked=True, **waits_on_you).kind == PARKED, waits_on_you
    # A running turn, a question or a review in progress still reads as itself.
    assert status(parked=True, running=True).kind == WORKING
    assert status(parked=True, question="Which day?").kind == QUESTION
    assert status(parked=True, pr_open=True, review_pr=9, review_since=AT).kind == REVIEW


def test_a_posted_spec_waits_for_approval_and_is_never_asked_for_a_next_step(tmp_path, monkeypatch):
    """#3247: #3239 and #3185 posted their spec, ended the turn, and the deck asked each for
    a next step it could not give: building waits on a person's approval."""
    from agentdeck.db import ChatNote
    from agentdeck.github_cache import GitHubMetadata
    from agentdeck.issue_latest_comment import _default_cache, cache_key
    from agentdeck.web.work_view import ask_for_next_steps, derived_for

    url = "https://github.com/eerovil/agentdeck/issues/2895#issuecomment-30"

    def note(comment_id, body="## Spec\n\n<!-- agentdeck-spec -->", **fields):
        return ChatNote(
            **{
                "repository": "eerovil/agentdeck", "comment_id": comment_id,
                "chat_id": "chat-a", "number": 2895, "is_pull": False,
                "author": "eerovil-agent", "url": url, "body": body, "body_html": None,
                "created_at": AT.isoformat(), "updated_at": AT.isoformat(), **fields,
            }
        )

    start = note(10, body="AgentDeck started an agent.\n<!-- agentdeck-work-start id=x -->")
    notes = [start, note(30)]
    facts = replace(work_facts(WORK), record={"labels": ["agent", "Spec-Only"]})
    spec = build_work_card(WORK, issue=None, title="A spec", facts=facts)
    session = _session(last_text="The spec is on the issue.")
    app, scheduled, _ = _asking_app(tmp_path, _state(session))
    app.state.work_router = SimpleNamespace(switched=lambda repository: True)
    app.state.assistant = app.state.wake_on = None
    app.state.control_db = SimpleNamespace(chat_notes=lambda chat_id: list(notes))
    policy = SimpleNamespace(spec_only_label="spec-only")
    app.state.work_release = SimpleNamespace(ports=SimpleNamespace(policy=lambda repo: policy))
    snapshot = SimpleNamespace(state=_state(session))
    cache = _default_cache()
    key = cache_key("eerovil/agentdeck#2895")
    # No newest comment known yet: nothing proves nobody commented after the spec.
    assert derived_for(app, snapshot, WORK, spec).kind == ENDED
    cache.offer(key, GitHubMetadata({"id": 30, "seen": 30}))

    found = derived_for(app, snapshot, WORK, spec)
    assert (found.kind, found.line, found.summary_url) == (
        SPEC_WAIT, f"Needs you — approve the spec · posted {deck_clock(AT)}", url
    )
    assert ask_for_next_steps(app, [replace(spec, derived=found)]) == 0 and scheduled == []
    row = front_row(replace(spec, derived=found), current=False)
    assert (row.section, row.attention.category) == ("needs_you", "needs_answer")
    # Approve spec (#5383) carries the spec it was drawn with: its comment and body digest.
    rev = spec_approval.revision(30, note(30).body)
    assert found.spec_rev == rev and row.attention.actions[0] == "approve_spec"
    assert [(b.action, b.confirmed) for b in row.buttons][:1] == [("approve_spec", rev)]
    assert status(last_text="Approve this?", spec_posted_at=AT).kind == ASKED_IN_CHAT
    # #5612: the original event, not the corrected display timestamp, determines edits.
    from test_issue_latest_comment import repeat_row

    repeat = note(32, body=repeat_row()["body"], created_at="2026-10-29T07:59:59Z",
                  updated_at=repeat_row()["updated_at"])
    delivery = spec_approval.new_row("chat-a", spec_approval.attempt_id(WORK.work_id, rev, 1), "")
    monkeypatch.setattr(spec_approval, "owner_holds", lambda *_: True)
    for notes_first in (True, False):
        if notes_first:
            notes.append(repeat)
            assert not spec_approval.cached_revision(app, WORK, "chat-a")
        cache.offer(key, GitHubMetadata({"id": 32, "seen": 32, "relevant": 30, "high": 30}))
        if not notes_first:
            assert spec_approval.cached_revision(app, WORK, "chat-a") == rev
            notes.append(repeat)
        assert spec_approval.cached_revision(app, WORK, "chat-a") == rev
        assert spec_approval.still_wanted(app, delivery)
        assert derived_for(app, snapshot, WORK, spec) == found
        assert ask_for_next_steps(app, [replace(spec, derived=found)]) == 0 and not scheduled
        cache.offer(key, GitHubMetadata({"id": 32, "seen": 32, "relevant": 31, "high": 31}))
        assert not spec_approval.cached_revision(app, WORK, "chat-a")
        assert not spec_approval.still_wanted(app, delivery)
        assert derived_for(app, snapshot, WORK, spec).kind == ENDED
        notes.pop()
        cache.offer(key, GitHubMetadata({"id": 30, "seen": 30}))
    # Inside one pass the project's policy is read once: each read stats every manifest (#4639).
    reads: list[str] = []
    app.state.work_release.ports.policy = lambda repo: (reads.append(repo), policy)[1]
    token = work_view._PASS_REPOS.set({})
    for _ in range(2):
        assert work_view._posted_spec(app, WORK, spec, "chat-a") == (AT, url, rev, "")
    work_view._PASS_REPOS.reset(token)
    assert len(reads) == 1
    # A read that fails is not the pass's answer: the next card reads again.
    answers = iter([OSError("gone"), policy])

    def flaky(repo):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    app.state.work_release.ports.policy = flaky
    token = work_view._PASS_REPOS.set({})
    assert work_view._posted_spec(app, WORK, spec, "chat-a") is None
    assert work_view._posted_spec(app, WORK, spec, "chat-a") == (AT, url, rev, "")
    work_view._PASS_REPOS.reset(token)
    app.state.work_release.ports.policy = lambda repo: policy
    # Approved (#5383): the approval's message row decides. Waiting, being sent, sent, or
    # failed in a way that may have reached the agent: the spec no longer waits. A row proven
    # unsent (failed or cancelled while it waited) asks again; a newer spec has rows of its
    # own. A failure after the hand-over began may have reached the agent, even once a person
    # removed the row; an unreadable row is not "never approved" (helper checks of #5386).
    from agentdeck.scheduled_messages import (
        HOLD_EXPIRED_MID_SEND_REASON,
        HOLD_EXPIRED_REASON,
        SPEC_APPROVAL_STALE_MID_SEND_REASON,
    )

    rows: dict = {}
    unreadable = []

    def load(message_id, *, strict=False):
        assert strict
        if unreadable:
            raise OSError("database is locked")
        return rows.get(message_id)

    app.state.scheduled_messages._store = SimpleNamespace(load_scheduled_message=load)
    first = spec_approval.attempt_id(WORK.work_id, rev, 1)
    for state, reason, waits in (
        ("scheduled", None, False), ("dispatching", None, False), ("delivered", None, False),
        ("failed", HOLD_EXPIRED_REASON, True), ("cancelled", None, True),
        ("cancelled", HOLD_EXPIRED_REASON, True),
        ("failed", "injection cancelled", False), ("failed", "delivery refused", False),
        ("cancelled", "boom", False), ("cancelled", HOLD_EXPIRED_MID_SEND_REASON, False),
        ("failed", SPEC_APPROVAL_STALE_MID_SEND_REASON, False),
    ):
        rows[first] = SimpleNamespace(state=state, reason=reason)
        posted = work_view._posted_spec(app, WORK, spec, "chat-a")
        # Approved or maybe approved, the spec still waits (no next-step ask, review of
        # #5386) but offers no press, and says why.
        assert posted[:2] == (AT, url) and (posted[2] == rev) == waits, (state, reason)
        assert (posted[3] == "") == waits, (state, reason)
    assert "look at the chat" in posted[3]
    rows[spec_approval.attempt_id(WORK.work_id, rev, 2)] = SimpleNamespace(
        state="delivered", reason=None
    )
    assert work_view._posted_spec(app, WORK, spec, "chat-a")[2:] == (
        "", "approved; its agent was told to build it"
    )
    found = derived_for(app, snapshot, WORK, spec)
    assert (found.kind, found.spec_rev) == (SPEC_WAIT, "")
    assert found.summary.startswith("approved; its agent was told to build it")
    assert ask_for_next_steps(app, [replace(spec, derived=found)]) == 0 and scheduled == []
    row = front_row(replace(spec, derived=found), current=False)
    assert "approve_spec" not in row.attention.actions
    assert work_status(replace(spec, derived=found)).you.startswith("Look at the chat")
    rows.clear()
    unreadable.append(True)
    assert work_view._posted_spec(app, WORK, spec, "chat-a")[2] == ""
    unreadable.clear()
    assert status(spec_posted_at=AT, running=True).kind == WORKING
    # No spec posted (only the start comment, or a progress comment without the spec's
    # marker), the agent's own comment after it, a person's comment after it, a pull request
    # open, or no spec-only label: the ending is asked about once, as before.
    for posted in ([start], [start, note(30, body="Reading the code first.")]):
        notes[:] = posted
        assert derived_for(app, snapshot, WORK, spec).kind == ENDED
    notes[:] = [start, note(30), note(32, body="Still working on it.")]
    assert derived_for(app, snapshot, WORK, spec).kind == ENDED
    notes[:] = [start, note(30)]
    cache.offer(key, GitHubMetadata({"id": 31, "seen": 31}))
    assert derived_for(app, snapshot, WORK, spec).kind == ENDED
    cache.offer(key, GitHubMetadata({"id": None, "seen": 31}))  # the newest was deleted
    assert derived_for(app, snapshot, WORK, spec).kind == ENDED
    cache.offer(key, GitHubMetadata({"id": 30, "seen": 31}))
    assert derived_for(app, snapshot, WORK, spec).kind == SPEC_WAIT
    opened = replace(spec, outputs=(SimpleNamespace(is_open=True, settled=False, draft=True,
                                                    repository="eerovil/agentdeck", number=9,
                                                    head="", state="open"),))
    assert derived_for(app, snapshot, WORK, opened).kind != SPEC_WAIT
    assert derived_for(app, snapshot, WORK, replace(spec, labels=("agent",))).kind == ENDED


def test_a_fresh_ending_is_asked_about_only_once_it_has_settled(tmp_path):
    """#2965: a person stopped a turn to type, the deck asked at once, and their own turn's
    ending was then judged as the answer to that request and filed as a bug."""
    from agentdeck.web.work_view import ask_for_next_steps
    from agentdeck.work_derived import ENDING_SETTLE

    just = status(ended_at=NOW - timedelta(seconds=5), asks=True)
    assert just.kind == ENDED and just.deadline == NOW - timedelta(seconds=5) + ENDING_SETTLE
    assert status(ended_at=AT, asks=True).deadline is None
    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    fresh = datetime.now(UTC) - timedelta(seconds=5)
    assert ask_for_next_steps(app, [card(derived=status(ended_at=fresh, asks=True))]) == 0
    assert scheduled == [] and app.state.work_endings.get(card().work_id) == (None, None)
    # #4753: the time runs from when the Work was first seen ended, not from its turn's end.
    # One that rested until now (Ready for merge until its Merge was pressed) ended long
    # ago, and was asked at once, seconds before the deck's own next message.
    from agentdeck.web.work_view import _settle_ending

    long_ago = status(ended_at=AT, asks=True)
    seen = datetime.now(UTC)
    first = _settle_ending(app, "w", long_ago, seen)
    assert first.ask_at == first.deadline == seen + ENDING_SETTLE
    assert ask_for_next_steps(app, [card(derived=first)]) == 0 and scheduled == []
    later = _settle_ending(app, "w", long_ago, seen + timedelta(minutes=1))
    assert later.ask_at == later.deadline == first.ask_at, "counted once, not from each pass"
    due = _settle_ending(app, "w", long_ago, seen + ENDING_SETTLE)
    assert (due.ask_at, due.deadline) == (first.ask_at, None)
    assert ask_for_next_steps(app, [card(derived=replace(due, ask_at=seen))]) == 1
    # Resting in between, or a newer turn's end, starts the time again; nothing else is touched.
    resting = status(question="Which?")
    assert _settle_ending(app, "w", resting, seen) is resting
    assert _settle_ending(app, "w", None, seen) is None
    again = _settle_ending(app, "w", long_ago, seen + timedelta(minutes=9))
    assert again.ask_at == seen + timedelta(minutes=9) + ENDING_SETTLE
    newer = status(ended_at=AT + timedelta(minutes=1), asks=True)
    assert _settle_ending(app, "w", newer, seen + timedelta(minutes=10)).ask_at > again.ask_at
    assert _derived_with_reviews({}).ask_at > datetime.now(UTC), "the page's own read"


def test_no_ledger_no_request(tmp_path):
    """Staging runs without the router, so it never messages a real chat."""
    from agentdeck.web.work_view import ask_for_next_steps

    app, scheduled, _ = _asking_app(tmp_path, _state(_session()))
    app.state.work_endings = None
    assert ask_for_next_steps(app, [card(derived=status(ended_at=AT, asks=True))]) == 0
    assert scheduled == []


def test_in_review_at_the_newest_recorded_head_when_the_cards_head_lags():
    """#2943: my-tasks#36 read Stopped while review chat #5151 was open at PR #37's
    current head, because the card's cached head had not caught up with the push yet."""
    reviewing = {("eerovil/agentdeck", 9): (_open("9b421fca4333" + "0" * 28, chat=5151),)}
    assert _derived_with_reviews(reviewing, head="de10ceba8af9" + "0" * 28).kind == REVIEW
    # And with no cached head at all.
    assert _derived_with_reviews(reviewing, head="").kind == REVIEW
    # #3956: never a verdict, though: the newer head's pass is not the card's head's.
    passes = {"eerovil/agentdeck#9": {"head": "9b421fca4333" + "0" * 28, "at": AT.timestamp()}}
    awaiting = {"eerovil/agentdeck#9": "de10ceba8af9" + "0" * 28}
    found = _derived_with_reviews({}, head=awaiting["eerovil/agentdeck#9"], passes=passes)
    assert found.kind == ENDED
    # Nor does an ask at an older head than the card's newest row stand in for it.
    newer = [_event("changes", "de10ceba8af9" + "0" * 28, AT + timedelta(minutes=5))]
    found = _derived_with_reviews(reviewing, head="de10ceba8af9" + "0" * 28, history=newer)
    assert found.kind == ENDED


def test_in_review_says_since_when_and_turns_to_needs_you_once_nobody_reviews():
    """#2943: agentdeck#2928's review chat sat open for two hours with no reviewer."""
    now = datetime.now(UTC)  # derived_for reads the real clock
    opened = now - timedelta(hours=2)
    last = now - timedelta(minutes=90)
    quiet = _open(
        "a" * 40, opened_at=opened, active_at=last, stuck_at=last + timedelta(minutes=30)
    )
    found = _derived_with_reviews({("eerovil/agentdeck", 9): (quiet,)})
    assert found.kind == REVIEW_QUEUED and found.review_chat == 5
    assert found.line.startswith("In review — waiting for a reviewer since ")
    found = _derived_with_reviews({("eerovil/agentdeck", 9): (quiet,)}, retried=True)
    assert found.kind == REVIEW_STUCK and found.pr == 9
    assert found.line.startswith("Needs you — no reviewer since ")
    story = derived_story(card(derived=found))
    assert story.headline == "Needs you" and story.summary.startswith("no reviewer since")
    # Still inside the window: in review, since the chat opened, and it flips by itself.
    soon = now + timedelta(minutes=5)
    fresh = (quiet[0], replace(quiet[1], stuck_at=soon))
    found = _derived_with_reviews({("eerovil/agentdeck", 9): (fresh,)})
    assert found.kind == REVIEW and found.line.startswith("In review — since ")
    assert found.deadline == soon
    # #4311: in review, queued or not, is listed under Working now, never Waiting.
    from agentdeck.work_story import front_sections

    for derived in (found, status(review_pr=9, review_since=AT, review_active=AT,
                                  review_stuck_at=now - timedelta(minutes=1))):
        row = front_row(card(derived=derived), current=True)
        assert row.status.headline == "In review" and not row.waits
        assert front_sections([row]).active == (row,)


def test_the_stuck_rule_on_its_own():
    stuck_at = NOW - timedelta(minutes=1)
    found = status(review_pr=9, review_since=AT, review_active=AT, review_stuck_at=stuck_at)
    assert found.kind == REVIEW_QUEUED
    assert found.line == "In review — waiting for a reviewer since 09:40"
    found = status(
        review_pr=9, review_since=AT, review_active=AT, review_stuck_at=stuck_at,
        review_retried=True,
    )
    assert found.kind == REVIEW_STUCK
    assert found.line == "Needs you — no reviewer since 09:40"
    # #3903: a ready head nothing started a review of, not even the router's backstop.
    found = status(review_unstarted=(9, "abcdef1234567890"))
    assert found.kind == REVIEW_STUCK and found.pr == 9 and found.review_chat is None
    assert found.line == "Needs you — ready at abcdef1, no review started"
    assert derived_story(card(derived=found)).you == "Start its review from the Work page"
    # Another pull request of the Work under review does not hide it (#3903 review).
    found = status(review_pr=8, review_since=AT, review_unstarted=(9, "abcdef1234567890"))
    assert found.kind == REVIEW_STUCK and found.pr == 9
    # The card reads it from its open ready head's history (#3956): until anything after it.
    unstarted = [_event("unstarted", "a" * 40, AT)]
    found = _derived_with_reviews({}, history=unstarted)
    assert found.kind == REVIEW_STUCK and found.pr == 9
    assert _derived_with_reviews({}, history=unstarted, draft=True).kind != REVIEW_STUCK
    started = [*unstarted, _event("asked", "a" * 40, datetime.now(UTC))]
    assert _derived_with_reviews({}, history=started).kind == REVIEW
    # #2974: a reviewer that ran and stopped (its chat labelled blocked) is not "no reviewer".
    found = status(
        review_pr=9, review_since=AT, review_active=AT, review_stuck_at=stuck_at,
        review_retried=True, review_held=True,
    )
    assert found.kind == REVIEW_STUCK and found.review_held
    assert found.line == "Needs you — the reviewer stopped since 09:40"
    assert derived_story(card(derived=found)).you == (
        "Open the review chat and read why the reviewer stopped"
    )
    # #3356: with the reason its `Blocked:` comment gave, and while it is still in review.
    why = status(
        review_pr=9, review_since=AT, review_active=AT, review_stuck_at=stuck_at,
        review_retried=True, review_held=True, review_held_why="Unable to publish findings.",
    )
    assert why.line == (
        "Needs you — the reviewer stopped since 09:40: Unable to publish findings."
    )
    why = status(
        review_pr=9, review_since=AT, review_active=AT, review_held=True,
        review_held_why="Unable to publish findings.", review_stuck_at=NOW + timedelta(minutes=1),
    )
    assert why.kind == REVIEW
    assert why.line.endswith(" · the last reviewer stopped: Unable to publish findings.")
    later = NOW + timedelta(minutes=1)
    found = status(review_pr=9, review_since=AT, review_active=AT, review_stuck_at=later)
    assert found.kind == REVIEW and found.deadline == later
    assert found.line == "In review — since 09:40"
    # #3326: ChatGPT could not be started on it, said in words while it is in review.
    found = status(review_pr=9, review_since=AT, review_start_failed="ChatGPT is not signed in")
    assert found.line == (
        "In review — since 09:40 · ChatGPT was not started: ChatGPT is not signed in"
    )
    # A reviewer running (no stuck time) never reads stuck.
    assert status(review_pr=9, review_since=AT).kind == REVIEW
    # #3192: a reviewer gave up and the deck opens the next chat. In review until the deck
    # stops trying, then the agent's ending as before.
    until = NOW + timedelta(minutes=50)
    found = status(review_pr=9, review_active=AT, review_reopen_until=until)
    assert found.kind == REVIEW and found.deadline == until
    assert found.line == (
        "In review — the reviewer gave up at 09:40, opening the next review"
    )
    gone = status(review_pr=9, review_active=AT, review_reopen_until=NOW - timedelta(minutes=1))
    assert gone.kind not in {REVIEW, REVIEW_QUEUED, REVIEW_STUCK}


@private_feature(_chat_board)
def test_review_chats_are_read_by_number_open_or_closed():
    """#3956: which pull request and head a chat is about is the review history's; the board
    says only whether it is still open."""
    from agentdeck.chat_board import ChatRow
    from agentdeck.web import work_view

    rows = {
        5: ChatRow(number=5, title="Review eerovil/agentdeck#9", state="open"),
        6: ChatRow(number=6, title="Review eerovil/agentdeck#9", state="closed"),
        7: ChatRow(number=7, title="Fix eerovil/agentdeck#9", state="open"),
    }
    service = SimpleNamespace(board=SimpleNamespace(rows=rows))
    app = SimpleNamespace(state=SimpleNamespace())
    original = work_view.chat_board_service
    work_view.chat_board_service = lambda state: service
    try:
        found = work_view._review_chats(app)
    finally:
        work_view.chat_board_service = original
    assert set(found) == {5, 6} and found[5].chat == 5 and found[6] is None


@private_feature(_chat_board)
def test_open_review_chats_carry_their_opening_activity_and_quiet_moment():
    """#2943: what the In review line reads — when the chat opened and its last sign of a
    reviewer (the chat's own activity or a fallback start), by the chat's number."""
    from agentdeck.chat_board import ChatBoard, ChatRow
    from agentdeck.chat_review import StartState
    from agentdeck.web import work_view

    rows = {
        5: ChatRow(
            number=5,
            title="Review eerovil/agentdeck#9",
            state="open",
            created_at="2026-10-12T17:17:44Z",
            updated_at="2026-10-12T17:20:00Z",
        ),
        7: ChatRow(
            number=7, title="Review eerovil/agentdeck#9", state="open", labels=("blocked",)
        ),
        # #3356: a reviewer of ours asked a person something: waiting on them, not failed.
        4: ChatRow(
            number=4, title="Review eerovil/agentdeck#13", state="open",
            labels=("needs-more-info",), updated_at="2026-10-12T17:40:00Z",
        ),
        # #3356: a reviewer of ours ran on it, ended and left it blocked.
        6: ChatRow(
            number=6, title="Review eerovil/agentdeck#12", state="open", labels=("blocked",),
            updated_at="2026-10-12T17:40:00Z",
        ),
        # Another Work's chat, closed by a reviewer that gave up a minute ago (#3192).
        8: ChatRow(number=8, title="Review eerovil/agentdeck#11", state="closed"),
    }
    gave_up = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
    endings = {8: ("gave_up", gave_up.timestamp())}
    last_start = datetime(2026, 10, 12, 17, 37, tzinfo=UTC)
    fallback = SimpleNamespace(
        enabled=True,
        reviewer_ledger=lambda: (NOW.timestamp(), {}),
        reviewers_from=lambda read: {
            4: (last_start.timestamp(), False),
            5: (last_start.timestamp(), False),
            6: (last_start.timestamp(), False),
            7: (NOW.timestamp(), True),
        },
        quiet_after_s=lambda: 1800.0,
        switch=lambda: None,
        # #3326: ChatGPT's last start, pressed after chat 5 opened, was not sent.
        last_start=lambda: StartState(
            at=0.0, failures=((last_start.timestamp(), "ChatGPT is not signed in"),)
        ),
    )
    app = SimpleNamespace(state=SimpleNamespace(review_fallback=fallback))
    original = work_view.chat_board_service
    board = ChatBoard("eerovil/review-chats")
    board.rows, board.endings = rows, endings
    stopped_at = last_start.timestamp() + 60
    board.blocks = {
        6: [[1, "Unable to publish findings.", stopped_at]], 7: [[2, "Lifted.", 10.0]]
    }
    board.unblocked = {7: 20.0}
    work_view.chat_board_service = lambda state: SimpleNamespace(board=board)
    try:
        found = work_view._review_chats(app)
    finally:
        work_view.chat_board_service = original
    # #3356: our own reviewer stopped it, so it is stuck at once, with the reason it gave.
    ours = found[6]
    assert ours.stopped_by_ours and ours.held_why == "Unable to publish findings."
    assert ours.stuck_at == ours.active_at == datetime(2026, 10, 12, 17, 40, tzinfo=UTC)
    # A person's own `blocked` after our reviewer ended, with no `Blocked:` since: not failed.
    rows[6] = replace(rows[6], updated_at="2026-10-12T17:40:01Z")
    board.blocks[6] = [[1, "Unable to publish findings.", last_start.timestamp() - 60]]
    work_view.chat_board_service = lambda state: SimpleNamespace(board=board)
    try:
        manual = work_view._review_chats(app)[6]
    finally:
        work_view.chat_board_service = original
    assert manual.held and not manual.stopped_by_ours
    assert manual.stuck_at == manual.active_at + timedelta(minutes=30)
    del board.blocks[6]  # and with no `Blocked:` comment at all
    work_view.chat_board_service = lambda state: SimpleNamespace(board=board)
    try:
        bare = work_view._review_chats(app)[6]
    finally:
        work_view.chat_board_service = original
    assert bare.held and not bare.stopped_by_ours and bare.held_why == ""
    waiting_on_you = found[4]
    assert waiting_on_you.held and not waiting_on_you.stopped_by_ours
    assert waiting_on_you.stuck_at == waiting_on_you.active_at + timedelta(minutes=30)
    # The give-up's next chat is the deck's to open: still in review until it tries no more.
    reopening = found[8]
    assert reopening.chat == 8 and reopening.stuck_at is None
    assert reopening.active_at == gave_up and reopening.reopen_until == gave_up + timedelta(hours=1)
    quiet, running = found[5], found[7]
    assert (quiet.chat, running.chat) == (5, 7)
    assert quiet.opened_at == datetime(2026, 10, 12, 17, 17, 44, tzinfo=UTC)
    assert quiet.active_at == last_start and not quiet.reviewing
    assert quiet.stuck_at == last_start + timedelta(minutes=30)
    # A reviewer of ours running on it: never stuck while it runs.
    assert running.reviewing and running.stuck_at is None
    # #2974: a chat a reviewer labelled blocked is held; an unlabelled one is not.
    assert running.held and not quiet.held
    assert running.held_why == "" and not running.stopped_by_ours, "a lifted block is past"
    # Chat 7 is labelled blocked, not waiting: a failed press is never its.
    assert quiet.start_failed == "ChatGPT is not signed in" and running.start_failed == ""
    # Without the fallback service nothing is called stuck, and no give-up is reopened.
    app.state.review_fallback = None
    work_view.chat_board_service = lambda state: SimpleNamespace(board=board)
    try:
        found = work_view._review_chats(app)
    finally:
        work_view.chat_board_service = original
    assert found[5].stuck_at is None and found[7].stuck_at is None and found[8] is None


def test_a_review_going_quiet_is_a_moment_the_card_cache_and_refresher_wake_for():
    """#2943: the stuck call flips with no event, so its moment is a card deadline."""
    from agentdeck.web.work_view import time_deadline

    soon = NOW + timedelta(minutes=7)
    found = status(review_pr=9, review_since=AT, review_stuck_at=soon)
    without = time_deadline(NOW, card())
    assert without is None or without > soon, "the test needs the review to be the soonest"
    built = card(derived=found)
    assert time_deadline(NOW, built) == soon
    assert time_deadline(NOW, (built,)) == soon


def _app():
    return SimpleNamespace(
        state=SimpleNamespace(
            work_router=SimpleNamespace(switched=lambda repository: True),
            assistant=None,
            wake_on=None,
            control_db=None,
        )
    )


def test_the_stall_flag_is_read_as_the_provider_set_it():
    """#2956: liveness is the provider's to decide (the Claude provider only marks a live
    worker stalled), so the derived status takes the flag as it is."""
    from agentdeck.web.work_view import derived_for

    session = _session(stalled=True, last_text="Merged it.")
    snapshot = SimpleNamespace(state=_state(session), presentation=None)
    assert derived_for(_app(), snapshot, WORK, card()).kind == STALLED
    session.stalled = False
    assert derived_for(_app(), snapshot, WORK, card()).kind == UNFINISHED


def test_a_work_sent_back_to_work_after_a_try_reads_its_new_wait():
    """#4562 end to end: the wait registered after the person's message, not before it, ends
    Waiting for a try; the person-message time is read from the owning chat."""
    from agentdeck.wake_on import KIND_TIME
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_resolution import LiveCheck

    merged = OutputFact(
        url="https://github.com/eerovil/agentdeck/pull/9",
        repository="eerovil/agentdeck",
        number=9,
        found_by="registered",
        state="merged",
    )
    tried_at = NOW - timedelta(hours=2)
    said = NOW - timedelta(hours=1)
    state = _state(_session(last_text="Queued the report.", ended_at=NOW))
    heard = {}
    state.person_message_at = lambda chats: heard.get("chat-a") if "chat-a" in chats else None
    snapshot = SimpleNamespace(state=state, presentation=None)
    waits = [
        SimpleNamespace(
            kind=KIND_TIME,
            repository="",
            number=None,
            sha="",
            deadline=None,
            target="the report",
            work_id="",
            session_key="chat-a",
            registered_at=(said + timedelta(minutes=5)).timestamp(),
        )
    ]
    app = _app()
    app.state.wake_on = SimpleNamespace(registry=SimpleNamespace(for_chat=lambda c: waits))
    check = LiveCheck(WORK.work_id, "needs_person", "open the cart on a phone", tried_at)
    app.state.control_db = SimpleNamespace(work_live_check=lambda work_id: check)
    tried = card(outputs=(merged,))
    assert derived_for(app, snapshot, WORK, tried).kind == "try_wait", "no person message"
    heard["chat-a"] = said
    found = derived_for(app, snapshot, WORK, tried)
    assert (found.kind, found.line) != ("try_wait", "Waiting for a try — open the cart on a phone")
    assert "the report" in found.line
    waits[0].registered_at = (said - timedelta(minutes=5)).timestamp()
    assert derived_for(app, snapshot, WORK, tried).kind == "try_wait", "a wait from before"
    # A verification run queued after the message is new work too; one from before is not.
    waits.clear()
    run = {
        "id": "job-1",
        "purpose": "verification",
        "work_id": WORK.work_id,
        "state": "running",
        "submitted_at": (said + timedelta(minutes=5)).timestamp(),
    }
    found = derived_for(app, snapshot, WORK, tried, [run])
    assert found.kind != "try_wait" and "its tests" in found.line
    run["submitted_at"] = (said - timedelta(minutes=5)).timestamp()
    assert derived_for(app, snapshot, WORK, tried, [run]).kind == "try_wait"


def test_a_chat_that_moved_on_to_another_work_leaves_a_closed_one_closed():
    """#3964: one chat asked for v2 and v3 after v1 merged showed "Working" on all three."""
    from agentdeck.web.work_view import derived_for

    def output(number, state):
        return OutputFact(
            url=f"https://github.com/eerovil/agentdeck/pull/{number}",
            repository="eerovil/agentdeck",
            number=number,
            found_by="registered",
            state=state,
        )

    other = WorkRef("eerovil/agentdeck", 2896)
    joined = [WORK, other]
    state = _state(_session(stalled=True))
    projection = state.work_projection()
    projection.works_for_chat = lambda chat_id: tuple(joined)
    snapshot = SimpleNamespace(state=state, presentation=None, projection=projection)
    merged = (output(9, "merged"),)
    closed = card(outputs=merged, awaiting_finish=True, finished_at=AT)
    assert derived_for(_app(), snapshot, WORK, closed).kind == CLOSED
    # Its own pull request still open, or the chat in this Work alone: the turn is this Work's.
    pending = card(outputs=(output(9, "open"),), awaiting_finish=True, finished_at=AT)
    assert derived_for(_app(), snapshot, WORK, pending).kind == STALLED
    assert derived_for(_app(), snapshot, WORK, card(outputs=merged)).kind == STALLED
    # A message just handed to the idle chat starts its turn on the other Work, not this one.
    state.sessions["chat-a"].stalled = False
    snapshot.message_handoffs = {"chat-a": datetime.now(UTC)}
    assert derived_for(_app(), snapshot, WORK, closed).kind == CLOSED
    assert derived_for(_app(), snapshot, WORK, card(outputs=merged)).kind == WORKING
    # Its live check is still asked: the chat's wait on the other Work's pull request is not
    # this Work's, and a deploy wait on its own merged head is (review of #3965).
    snapshot.message_handoffs = {}
    from agentdeck.wake_on import KIND_COMMIT, KIND_PULL_REQUEST

    def wait(kind, **fields):
        base = dict(kind=kind, repository="eerovil/agentdeck", number=0, sha="",
                    deadline=None, target="", work_id="", session_key="chat-a")
        return SimpleNamespace(**{**base, **fields})

    waits = [wait(KIND_PULL_REQUEST, number=10, target="#10")]
    live = _app()
    live.state.wake_on = SimpleNamespace(registry=SimpleNamespace(for_chat=lambda c: waits))
    asked = {"live_check_asked": {"at": AT.timestamp()}}
    live.state.work_release = SimpleNamespace(store=SimpleNamespace(get=lambda w: asked))
    headed = card(outputs=(replace(output(9, "merged"), head="abc1234def"),),
                  awaiting_finish=True, finished_at=AT)
    found = derived_for(live, snapshot, WORK, headed)
    assert "pull request" not in found.line and found.kind != WORKING
    waits.append(wait(KIND_COMMIT, sha="abc1234", target="deploy of abc1234"))
    found = derived_for(live, snapshot, WORK, headed)
    assert found.line == "Live checking — waiting on deploy of abc1234"
    state.sessions["chat-a"].stalled = True
    joined.pop()
    assert derived_for(_app(), snapshot, WORK, closed).kind == STALLED
    # #4272 review: of two open Works sharing the chat, a wait tied to the other one is not
    # this one's, and one tied to this one is.
    from agentdeck.wake_on import KIND_TIME

    state.sessions["chat-a"].stalled = False
    member = (SimpleNamespace(chat_id="chat-a", direct=True),)
    projection.works = tuple(
        SimpleNamespace(work_id=ref.work_id, memberships=member) for ref in (WORK, other)
    )
    elsewhere = wait(KIND_TIME, repository="", number=None, target="the report",
                     work_id=other.work_id)
    waits[:] = [elsewhere]
    open_card = card(outputs=(output(9, "open"),))
    assert "the report" not in derived_for(live, snapshot, WORK, open_card).line
    waits[:] = [SimpleNamespace(**{**vars(elsewhere), "work_id": WORK.work_id})]
    assert derived_for(live, snapshot, WORK, open_card).line == "Waiting on the report"
    # A wait naming a third Work is neither one's; one naming none reads on each.
    waits[:] = [SimpleNamespace(**{**vars(elsewhere), "work_id": "github_issue:x/y#3"})]
    assert "the report" not in derived_for(live, snapshot, WORK, open_card).line
    waits[:] = [SimpleNamespace(**{**vars(elsewhere), "work_id": ""})]
    assert derived_for(live, snapshot, WORK, open_card).line == "Waiting on the report"


@pytest.mark.parametrize(
    ("fields", "label"),
    [
        ({"question": "Which branch?"}, "Answer"),
        ({"last_text": "All done.", "ended_at": AT}, "Message"),
        ({"died": True, "died_at": AT}, "Message"),
        ({"closed": True}, "Message"),
        ({"running": True, "stalled": True}, "Message"),
    ],
)
def test_only_a_question_is_answered(fields, label):
    """#2956: an ended turn said "Answer" with nothing asked."""
    from agentdeck.work_actions import buttons

    derived = card(derived=status(**fields))
    # Every one of these kinds is filed under Needs answer; the label follows the kind alone.
    asked = SimpleNamespace(actions=("answer",), category="needs_answer", review_url="")
    assert [b.label for b in buttons(derived, asked)] == [label]
    assert "Answer" not in [b.label for b in front_row(derived, current=False).buttons] or (
        "question" in fields
    )


def test_ready_for_merge_names_the_clean_review_behind_it():
    """#2992: a Ready for merge said nothing of the review that made it ready, so a reviewed
    Ready could not be told from an unreviewed one."""
    from agentdeck.work_derived import clock

    at = datetime(2026, 10, 13, 10, 26, tzinfo=UTC)
    awaiting = {"eerovil/agentdeck#9": "a" * 40}
    passes = {
        "eerovil/agentdeck#9": {
            "head": "a" * 40, "at": at.timestamp(), "chat": "eerovil/review-chats#5166"
        }
    }
    found = _derived_with_reviews({}, awaiting=awaiting, passes=passes)
    summary = f"reviewed clean {clock(at)} (review-chats#5166)"
    assert (found.kind, found.line, found.summary) == (
        READY, f"Ready for merge — {summary}", summary,
    )
    story = derived_story(card(derived=found))
    assert story.summary == summary
    assert story.summary_href == "https://github.com/eerovil/review-chats/issues/5166"
    # A pass with no known review chat still says when; with no pass at all, as before.
    del passes["eerovil/agentdeck#9"]["chat"]
    bare = _derived_with_reviews({}, awaiting=awaiting, passes=passes)
    assert bare.summary == f"reviewed clean {clock(at)}" and not bare.review_ref
    assert derived_story(card(derived=bare)).summary_href == ""
    # #3956 review: a Ready with no pass standing at its head is not Ready, whatever the
    # release's record still says: pass, a review asked again, its chat closed with no verdict.
    assert _derived_with_reviews({}, awaiting=awaiting, passes={}).kind != READY
    reasked = [
        _event("pass", "a" * 40, at),
        _event("asked", "a" * 40, at + timedelta(minutes=1)),
        _event("chat", "a" * 40, at + timedelta(minutes=1), chat="eerovil/review-chats#9"),
    ]
    found = _derived_with_reviews({}, awaiting=awaiting, passes={}, history=reasked, closed=(9,))
    assert found.kind != READY


def test_no_derived_line_names_a_pull_request():
    """#3720: the front page names no pull request; the Work page lists them."""
    lines = [
        status(pr=37).line,
        status(ready_pr=37, ready_reviewed_at=AT).line,
        status(queue_pr=37, queue_place=3, queue_size=5).line,
        status(escalated_pr=37, escalated_at=AT).line,
        status(review_pr=37, review_since=AT).line,
        status(review_pr=37, review_since=AT, review_reopen_until=AT + timedelta(hours=1)).line,
        status(review_pr=37, review_active=AT, review_stuck_at=AT, review_retried=True).line,
    ]
    assert all("37" not in line for line in lines), lines
    assert status(pr=37).pr == 37, "the number stays for the deck's own use"


def test_merged_pull_requests_on_an_open_issue_are_the_agents_to_close():
    """#2960 part 2: every PR merged with the issue open is the agent's call, asked once
    like any ending without a next step; "Issue closed" is said of a closed issue only."""
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_facts import OutputFact

    def output(number, state):
        return OutputFact(
            url=f"https://github.com/eerovil/agentdeck/pull/{number}",
            repository="eerovil/agentdeck",
            number=number,
            found_by="registered",
            state=state,
        )

    snapshot = SimpleNamespace(state=_state(_session(last_text="Done.")), presentation=None)
    merged = derived_for(_app(), snapshot, WORK, card(outputs=(output(9, "merged"),)))
    assert merged.kind == UNFINISHED  # ``_app`` keeps no ledger: the deck does not ask
    asking = _app()
    asking.state.work_endings = SimpleNamespace(get=lambda work_id: (None, None))
    found = derived_for(asking, snapshot, WORK, card(outputs=(output(9, "merged"),)))
    assert found.kind == ENDED
    closed = card(outputs=(output(9, "merged"),), awaiting_finish=True, finished_at=AT)
    assert derived_for(_app(), snapshot, WORK, closed).kind == CLOSED
    draft = replace(output(37, "open"), draft=True)
    ended = derived_for(_app(), snapshot, WORK, card(outputs=(draft,)))
    assert ended.kind == UNFINISHED and ended.pr == 37 and "#37" not in ended.line


def test_a_pass_reads_the_deck_wide_review_inputs_once_not_once_per_card():
    """#4014: every card's key read all 8,324 review chats' ``review_started``, about half
    the web loop's CPU. Once per pass now; a card's key holds the same values."""
    from agentdeck.web import work_view

    calls = []

    def review_started(chat):
        calls.append(chat)
        return chat % 2 == 0

    app = _app()
    app.state.work_endings = SimpleNamespace(
        get=lambda work_id: (None, None), review_started=review_started
    )
    snapshot = SimpleNamespace(
        state=SimpleNamespace(sessions={}),
        projection=SimpleNamespace(get=lambda ref: None),
        review_chats={number: None for number in (7, 3, 4, 1)},
        review_events={"a#1": (SimpleNamespace(seq=5),), "a#2": (SimpleNamespace(seq=9),)},
    )
    refs = [WorkRef("eerovil/agentdeck", number) for number in range(1, 21)]
    outside = work_view._derived_key(app, snapshot, refs[0])
    assert len(calls) == 4
    calls.clear()
    token = work_view._PASS_REPOS.set({})
    try:
        keys = [work_view._derived_key(app, snapshot, ref) for ref in refs]
        # Another snapshot in the same pass reads its own review chats, not the memo.
        other = SimpleNamespace(**{**vars(snapshot), "review_chats": {2: None}})
        assert work_view._derived_key(app, other, refs[0])[2] == ((2, None),)
    finally:
        work_view._PASS_REPOS.reset(token)
    assert sorted(calls) == [1, 2, 3, 4, 7], "one call per review chat, not per card"
    assert keys[0] == outside
    assert outside[2] == ((1, None), (3, None), (4, None), (7, None))
    assert outside[3] == (2, 9) and outside[6] == (4,)


def test_a_stopped_work_whose_issue_still_reads_open_is_read_again():
    """#2960: my-tasks#38 was closed by its agent at 16:32:08, a second after the
    deck cached the issue; the closed delivery never came, so it sat as Stopped for a day.
    A stopped deck-run Work with an open record goes to the overview's bounded re-read."""
    from agentdeck.web.work_view import stopped_open_issues

    def facts(state):
        return SimpleNamespace(record={"state": state, "is_pr": False})

    stopped = card(derived=status(last_text="Work closed.", ended_at=AT))
    assert stopped.derived.kind == UNFINISHED
    working = replace(
        card(derived=status(running=True)), work_id="github_issue:eerovil/agentdeck#1"
    )
    carded = replace(card(), work_id="github_issue:eerovil/agentdeck#2")
    found = stopped_open_issues(
        [stopped, working, carded],
        {
            stopped.work_id: facts("open"),
            working.work_id: facts("open"),
            carded.work_id: facts("open"),
        },
    )
    assert found == (("eerovil/agentdeck", 2895),)
    # A record already closed, or none at all, is not read again by this rule.
    assert stopped_open_issues([stopped], {stopped.work_id: facts("closed")}) == ()
    assert stopped_open_issues([stopped], {}) == ()


@private_feature(_chat_board)
async def test_a_quiet_review_gets_one_reviewer_started_by_the_deck(tmp_path, monkeypatch):
    """#2960 part 2: "no reviewer on PR #N" started the fallback by hand; the deck does it,
    once per review chat, and only a second quiet review needs the owner."""
    from agentdeck.chat_board import ChatRow
    from agentdeck.inject import RUNTIME_UNREACHABLE
    from agentdeck.web.work_view import start_quiet_reviews
    from agentdeck.work_endings import EndingLedger

    started = []

    room = {"left": True, "refusal": "every reviewer is busy"}

    async def start_on(row, *, by_person=True):
        assert by_person is False, "the deck's retry keeps the reviewer cap"
        if not room["left"]:
            return False, room["refusal"]
        started.append(row.number)
        return True, "Claude"

    row = ChatRow(number=5151, title="Review eerovil/agentdeck#2895")
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_endings=EndingLedger(tmp_path / "work-endings.json", clock=lambda: NOW),
            review_fallback=SimpleNamespace(start_on=start_on),
            chat_board=SimpleNamespace(
                board=SimpleNamespace(rows={5151: row}), config=SimpleNamespace(enabled=True)
            ),
        )
    )
    quiet = status(
        review_pr=9, review_since=AT, review_stuck_at=NOW - timedelta(minutes=1),
        review_chat=5151,
    )
    assert quiet.kind == REVIEW_QUEUED
    stuck = card(derived=quiet)
    monkeypatch.setattr(
        "agentdeck.web.work_view.chat_board_service", lambda state: state.chat_board
    )
    room["left"] = False
    assert await start_quiet_reviews(app, [stuck]) == 0, "no room: left to the queue"
    assert not app.state.work_endings.review_started(5151), "the retry is not spent"
    # #2964: three quiet reviews started in one pass after a deploy were each refused while
    # another session of the account was starting, and each spent its one retry.
    room["refusal"] = "Claude: a new session is already starting for this account"
    assert await start_quiet_reviews(app, [stuck]) == 0, "another start under way: ask again"
    assert not app.state.work_endings.review_started(5151), "the retry is not spent"
    # #3285: the first pass after a host restart, before the account's runtime answered.
    room["refusal"] = "Claude: " + RUNTIME_UNREACHABLE
    assert await start_quiet_reviews(app, [stuck]) == 0, "runtime coming up: ask again"
    assert not app.state.work_endings.review_started(5151), "the retry is not spent"
    room["left"] = True
    assert await start_quiet_reviews(app, [stuck]) == 1
    assert await start_quiet_reviews(app, [stuck]) == 0, "once per chat"
    assert started == [5151]


@private_feature(_chat_board)
async def test_the_deck_starts_one_quiet_review_per_pass(
    tmp_path, monkeypatch
):
    """#2967: three quiet reviews started in one pass collided on "a new session is already
    starting for this account", and each spent its one retry although nothing launched."""
    from agentdeck.chat_board import ChatRow
    from agentdeck.web.work_view import start_quiet_reviews
    from agentdeck.work_endings import EndingLedger

    started = []
    refuse = {"on": True}

    async def start_on(row, *, by_person=True):
        if refuse["on"]:
            return False, "a new session is already starting for this account"
        started.append(row.number)
        return True, "Claude"

    rows = {n: ChatRow(number=n, title=f"Review eerovil/agentdeck#{n}") for n in (5160, 5163)}
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_endings=EndingLedger(tmp_path / "work-endings.json", clock=lambda: NOW),
            review_fallback=SimpleNamespace(start_on=start_on),
            chat_board=SimpleNamespace(
                board=SimpleNamespace(rows=rows), config=SimpleNamespace(enabled=True)
            ),
        )
    )
    monkeypatch.setattr(
        "agentdeck.web.work_view.chat_board_service", lambda state: state.chat_board
    )
    cards = [
        card(
            work_id=f"w{n}",
            derived=status(
                review_pr=9, review_since=AT, review_stuck_at=NOW - timedelta(minutes=1),
                review_chat=n,
            ),
        )
        for n in rows
    ]
    assert await start_quiet_reviews(app, cards) == 0
    ledger = app.state.work_endings
    assert not ledger.review_started(5160) and not ledger.review_started(5163)
    refuse["on"] = False
    assert await start_quiet_reviews(app, cards) == 1, "one start per pass"
    assert started == [5160] and not ledger.review_started(5163)
    assert await start_quiet_reviews(app, cards) == 1
    assert started == [5160, 5163]
    assert await start_quiet_reviews(app, cards) == 0, "once per chat"


def test_a_work_chat_whose_turn_ended_wakes_the_unwatched_overview():
    """#2960 review: the request must not wait for the owner to open the deck. Read from what
    each chat holds: an idle chat whose last message is newer than the last pass saw."""
    from agentdeck.web.work_view import WorkOverview, WorkOverviewService

    sessions = {"leg-a": _session(thinking=True, activity="Editing", last_message_at=AT)}
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_endings=object(), app_state=SimpleNamespace(sessions=sessions)
        )
    )
    service = WorkOverviewService(app)
    assert service._turn_ended() is True, "nothing built yet: the first pass looks at all"
    service.overview = WorkOverview()
    service._seen_end = service._newest_end()  # as the pass records it
    assert service._turn_ended() is False, "still working"
    sessions["leg-a"].thinking = False
    sessions["leg-a"].last_message_at = AT + timedelta(minutes=1)
    assert service._turn_ended() is True
    service._seen_end = service._newest_end()
    assert service._turn_ended() is False, "one ending owes one pass"
    # A chat started, and ended, between two looks still counts: no turn start is tracked.
    sessions["leg-new"] = _session(last_message_at=AT + timedelta(minutes=2))
    assert service._turn_ended() is True
    app.state.work_endings = None
    assert service._turn_ended() is False, "a deck that does not ask never wakes for it"




def test_a_work_in_the_merge_queue_reads_its_place():
    """#3022: behind another pull request it rests in the queue, not as an ending the deck
    asks about; first in line and re-testing it reads its round."""
    from agentdeck.work_derived import QUEUED

    behind = status(queue_pr=9, queue_place=3, queue_size=5, ended_at=NOW, asks=True)
    assert behind.kind == QUEUED and behind.line == "In merge queue — 3rd of 5"
    first = status(
        queue_pr=9, queue_place=1, queue_size=5, queue_round=2, waits=(("its tests", None),)
    )
    assert first.line == (
        "In merge queue — first of 5 · re-testing after master moved, round 2"
    )
    # First in line with nothing running owes its re-test: asked like any other ending.
    owed = status(queue_pr=9, queue_place=1, queue_size=5, queue_round=1, ended_at=NOW, asks=True)
    assert owed.kind == ENDED
    # A running turn or a question still comes first.
    assert status(queue_pr=9, queue_place=2, queue_size=2, running=True).kind == WORKING
    assert status(queue_pr=9, queue_place=12, queue_size=21).line.endswith("12th of 21")
    assert status(queue_pr=9, queue_place=21, queue_size=21).line.endswith("21st of 21")


def test_a_work_handed_to_another_deck_rests_instead_of_ending_as_a_bug():
    """#4450: issues#1446 went to another person; the router stopped its agent and told it to
    do nothing more, then the deck asked it for a next step and filed its ending as a bug."""
    from agentdeck.web.work_view import derived_for
    from agentdeck.work_router import HANDED_OVER

    said = "I'm leaving this Work stopped: the issue was handed over to @someone."
    snapshot = SimpleNamespace(
        state=_state(_session(last_text=said)), presentation=None
    )
    asking = _app()
    asking.state.work_endings = SimpleNamespace(get=lambda work_id: (None, None))
    assert derived_for(asking, snapshot, WORK, card()).kind == ENDED
    asking.state.work_router.handed_over = {f"{HANDED_OVER}{WORK.work_id}"}
    found = derived_for(asking, snapshot, WORK, card())
    assert found.kind == PARKED and not found.bug
    assert found.line == "Parked — its issue went to another deck"
    # Resting so, it leaves this deck's own sections even when Other decks does not list it
    # (its issue closed there), where nothing could hide it; a running turn stays shown.
    from agentdeck.web.work_view import own_rows

    rested = front_row(card(derived=found), current=False)
    running = front_row(card(derived=status(handed_over=True, running=True)), current=True)
    assert own_rows(asking, [rested, running], set()) == [running]
    assert own_rows(asking, [running], {WORK.work_id}) == []
    # Closed or finished on the other deck, Other decks drops it, and so do these sections.
    closed = front_row(card(derived=status(handed_over=True, closed=True)), current=False)
    finished = front_row(card(derived=status(handed_over=True, finished=True)), current=False)
    assert own_rows(asking, [closed, finished, running], set()) == [running]
    asking.state.work_router.handed_over = set()
    assert own_rows(asking, [rested], set()) == [rested]
    asking.state.work_router.handed_over = {f"{HANDED_OVER}{WORK.work_id}"}
    # Asked once already, it still rests rather than reading as a bug.
    nudged = status(handed_over=True, ended_at=AT, nudged_at=AT - NUDGE_GRACE, asks=True)
    assert nudged.kind == PARKED and not nudged.bug
    # Its review, its death and its merge are the other deck's too: none is started, told or
    # reported here.
    for others in (
        dict(pr_open=True, review_pr=9, review_since=AT, review_stuck_at=AT, review_active=AT),
        dict(pr_open=True, review_pr=9, review_active=AT, review_stuck_at=AT,
             review_retried=True),
        dict(died=True, died_at=AT),
        dict(pr_open=True, ready_pr=9, ready_reviewed_at=AT),
    ):
        assert status(**others).kind != PARKED, others
        rested = status(handed_over=True, **others)
        assert rested.kind == PARKED and not rested.bug, others
    # A turn, a question and a closed issue still read as themselves.
    assert status(handed_over=True, running=True).kind == WORKING
    assert status(handed_over=True, question="Which day?").kind == QUESTION
    assert status(handed_over=True, closed=True).kind == CLOSED


def test_the_review_chats_every_card_compares_stay_one_object_while_equal():
    """#4639: each pass read them afresh, and every card compared all of them."""
    app = SimpleNamespace(state=SimpleNamespace())

    def read(*numbers):
        return work_view._deck_reviews_key(
            app, SimpleNamespace(review_chats={n: ("open", n) for n in numbers}, review_events={})
        )

    first = read(1, 2)
    assert read(2, 1) is first
    moved = read(1, 2, 3)
    assert moved is not first and [n for n, _ in moved[0]] == [1, 2, 3]


def test_the_reviewer_ledger_read_off_the_loop_leaves_the_token_map_to_the_loop():
    """#4845: the pass's thread resolves reviewer tokens from the control DB without writing
    the deck state's token map, which the loop iterates; the loop takes them in, and asks
    whether a reviewer runs with no database read, an unbound token included."""
    from agentdeck.state import AppState
    from agentdeck.web import work_view

    keys = {"t1": "claude_code:main:reviewer"}
    asked: list[str] = []

    def lookup(token):
        asked.append(token)
        return keys.get(token)

    state = AppState()
    state.budget_db = SimpleNamespace(session_key_for_token=lookup)
    ledger = {
        3: [{"token": "t1", "at": 5.0}],
        4: [{"token": "", "at": 6.0}],
        5: [{"token": "t9", "at": 7.0}],  # a start that never bound a session
    }
    fallback = SimpleNamespace(
        enabled=True,
        reviewer_ledger=lambda: (10.0, ledger),
        reviewers_from=lambda read: {
            chat: (starts[-1]["at"], bool(t and state.session_key_for_token(t)))
            for chat, starts in read[1].items()
            for t in (starts[-1]["token"],)
        },
        quiet_after_s=lambda: 60.0,
        switch=lambda: None,
        last_start=lambda: None,
    )
    app = SimpleNamespace(state=SimpleNamespace(app_state=state, review_fallback=fallback))

    reads = work_view._fallback_reads(app)

    assert state.session_tokens == {} and reads.tokens == keys
    assert reads.unbound == frozenset({"t9"})
    asked.clear()
    started = work_view._fallback_started(app, reads)
    assert started == {3: (5.0, True), 4: (6.0, False), 5: (7.0, False)}
    assert asked == [] and state.session_tokens == keys

    # The control DB failing in the thread: every token unbound for the pass, so the loop
    # answers from the map it holds and does not try the database again (#4851).
    def broken(token):
        asked.append(token)
        raise OSError("disk I/O error")

    state.budget_db = SimpleNamespace(session_key_for_token=broken)
    reads = work_view._fallback_reads(app)
    assert reads.tokens == {} and reads.unbound == frozenset({"t1", "t9"})
    asked.clear()
    assert work_view._fallback_started(app, reads) == started
    assert asked == []


def test_work_credit_follows_source_dispatch_and_refusal():
    from agentdeck.review_history import ReviewEvent

    pull = "owner/repo#7"
    a, b = "a" * 40, "b" * 40
    output = SimpleNamespace(repository="owner/repo", number=7, head=b)
    events = [
        ReviewEvent(pull, a, 1, "pass", "original", {"digest": "d"}, 1),
        ReviewEvent(pull, b, 2, "pass", "carried:b", {"digest": "d", "carried_from": a}, 2),
        ReviewEvent(pull, a, 3, "dispatch", "rerun", {}, 3),
    ]
    state = SimpleNamespace(all_review_events=lambda: {pull: events})
    policy = SimpleNamespace(pool_account="")
    app = SimpleNamespace(
        state=SimpleNamespace(app_state=state, config=SimpleNamespace(review=policy))
    )

    def credited():
        snapshot = SimpleNamespace(review_events=work_view._review_events(app))
        return work_view._head_review(snapshot, output)[0].passed

    assert credited()
    policy.pool_account = "codex:test"
    assert not credited()
    dispatch = events.pop()
    assert credited()
    events.append(replace(dispatch, kind="asked"))
    assert not credited()
    assert work_view._work_history(app, events)[1].kind == "invalid_link"


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("before_receipt", [False, True])
def test_design_stop_during_pass(tmp_path, monkeypatch, deferred, before_receipt):
    """#5470 A1/A2. Deliver between the ledger, receipt and handoff reads."""
    import json
    from pathlib import Path

    from agentdeck.work_release import ReleaseStore

    now = datetime.now(UTC)
    app, scheduled, _ = _asking_app(
        tmp_path, _state(_session(last_message_at=now - timedelta(minutes=6)))
    )
    app.state.work_router = SimpleNamespace(switched=lambda repo: True)
    ledger = tmp_path / "ledger.json"
    app.state.config = SimpleNamespace(review=SimpleNamespace(ledger_path=ledger))
    release = ReleaseStore(tmp_path / "release.json")
    app.state.work_release = SimpleNamespace(store=release)
    issue = WORK.work_id.split(":", 1)[1]
    line = dict(token="t", pull=f"design:{issue}", head="comment-7", started=now.timestamp() - 365)
    dropped = tmp_path / "design-dropped.json"
    ledger.write_text(json.dumps([] if deferred else [line]))
    if deferred:
        dropped.write_text(json.dumps({"unheard": {"t": {"line": line, "since": now.timestamp()}}}))
    state = app.state.app_state
    state.session_key_for_token = lambda token: "reviewer"
    state.sessions["reviewer"] = SimpleNamespace(thinking=False)
    handed = {}
    app.state.scheduled_messages.handoffs = lambda at, since: {
        chat: stamp for chat, stamp in handed.items() if since <= stamp <= at
    }
    read = Path.read_text

    def deliver(path, *args, **kwargs):
        if path != release.path or handed:
            return read(path, *args, **kwargs)
        old = read(path)
        handed["chat-a"] = datetime.now(UTC)
        release.put(WORK.work_id, {"told": ["design-dropped:7:t"]})
        ledger.write_text("[]")
        dropped.write_text("{}")
        return read(path) if before_receipt else old

    release.put(WORK.work_id, {"told": []})
    monkeypatch.setattr(Path, "read_text", deliver)
    for _ in range(2):
        reads = work_view._pass_reads(app)
        snapshot = SimpleNamespace(
            state=state,
            presentation=SimpleNamespace(display=lambda s: s),
            designs=reads.designs,
            message_handoffs=reads.message_handoffs,
        )
        derived = work_view.derived_for(app, snapshot, WORK, card())
        assert derived.kind in (WORKING, WAITING) and not derived.bug
        assert work_view.ask_for_next_steps(app, [card(derived=derived)]) == 0
    assert handed and not scheduled and derived.kind == WORKING


def test_design_files_alone_move_the_cached_card(tmp_path, monkeypatch):
    """#5470 A3–A5. No bus movement, chat change or full-check bucket change."""
    import json

    from agentdeck.agent_review import MAX_AGE_S
    from agentdeck.work_services import RETELL_S

    state = _state(_session())
    state.session_key_for_token = lambda token: "reviewer"
    state.sessions["reviewer"] = SimpleNamespace(thinking=False)
    ledger = tmp_path / "ledger.json"
    config = SimpleNamespace(review=SimpleNamespace(ledger_path=ledger))
    app = SimpleNamespace(
        state=SimpleNamespace(
            app_state=state,
            config=config,
            work_router=SimpleNamespace(switched=lambda repo: True),
        )
    )
    work = state.work_projection().get(WORK)
    snapshot = SimpleNamespace(
        state=state,
        board=None,
        backlog=None,
        chat_reviews={},
        review_chats={},
        review_events={},
        projection=SimpleNamespace(get=lambda ref: work, works_for_chat=lambda chat: [work]),
        presentation=SimpleNamespace(display=lambda session: session),
        legs={},
        owned={},
        insight_states={},
        titles={},
        agent_titles={},
        chat_titles={},
        pending_message_ids=frozenset(),
        cancelled_retry_ids=frozenset(),
        message_handoffs={},
    )
    now = NOW.timestamp()
    monkeypatch.setattr(work_view, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: 1))
    built = []

    def build(*args, **kwargs):
        built.append(work_view._design_reviews(app, snapshot).get(issue))
        return card(), ()

    monkeypatch.setattr(work_view, "_card", build)
    issue = WORK.work_id.split(":", 1)[1]
    start = now - MAX_AGE_S + 1
    line = dict(token="t", pull=f"design:{issue}", head="comment-7", started=start)
    dropped = tmp_path / "design-dropped.json"

    def check(expected, count, unknown=False):
        snapshot.designs = work_view.design_waits.read(app)
        token = work_view._PASS_REPOS.set({})
        try:
            work_view._cached_card(
                app,
                snapshot,
                WORK,
                work,
                hydrated=False,
                now=NOW,
                jobs=[],
                claims=None,
                facts=work_facts(WORK),
            )
        finally:
            work_view._PASS_REPOS.reset(token)
        assert len(built) == count
        assert built[-1] == (datetime.fromtimestamp(expected, UTC) if expected else None)
        assert bool(snapshot.designs.unknown) == unknown

    check(None, 1)
    ledger.write_text("bad")
    check(None, 2, True)
    check(None, 2, True)
    ledger.write_text("[]")
    check(None, 3)
    ledger.write_text(json.dumps([line]))
    check(start, 4)
    now += 1
    check(None, 5)
    ledger.write_text(json.dumps([{**line, "started": "bad"}]))
    check(None, 6, True)
    assert snapshot.designs.unknown == {issue}
    ledger.write_text(json.dumps([{**line, "started": start + 10}]))
    check(start + 10, 7)
    newer = {**line, "started": start + 20, "token": "new"}
    ledger.write_text(json.dumps([newer]))
    check(start + 20, 8)
    state.person_message_at = lambda chats: datetime.fromtimestamp(start + 15, UTC)
    tried = work_view._LiveState(result="needs_person", at=datetime.fromtimestamp(start, UTC))
    assert [
        work_view._try_superseded(state, snapshot.projection, WORK, ("chat-a", issue), tried, [at])
        for at in built[-2:]
    ] == [False, True]
    notice = {"t": {"line": line, "since": now - RETELL_S + 1}}
    dropped.write_text(json.dumps({"unheard": notice}))
    check(start + 20, 8)
    ledger.write_text("[]")
    check(start, 9)
    now += 1
    check(None, 10)
    snapshot.message_handoffs["chat-a"] = NOW
    check(None, 11)
    snapshot.message_handoffs["other"] = NOW
    check(None, 11)

    from agentdeck import work_router
    from agentdeck.db import Db
    from agentdeck.review_pool import Pool

    config.review.pool_account = "codex:test"
    config.github_webhook = SimpleNamespace(path=tmp_path / "streams")

    Db(tmp_path / "pool.db").close()
    app.state.control_db = pool = Pool(tmp_path / "pool.db", config.review.pool_account)
    verdict_path = ledger.with_name("design-verdicts.json")
    pending_path = work_router.pending_path(config.github_webhook.path)

    def verify(expected, *, unknown=False):
        data = work_view.design_waits.read(app)
        actual = work_view.design_waits.waits(data, now, lambda _: True)
        assert actual == ({issue: datetime.fromtimestamp(expected, UTC)} if expected else {})
        assert data.unknown == ({issue} if unknown else set())
        assert work_view._design_waits(app, WORK.work_id) is (None if unknown else bool(expected))
        if unknown:
            asking, scheduled, _ = _asking_app(tmp_path, state)
            ended = card(derived=status(ended_at=AT, asks=True))
            held = {f"github_issue:{key}" for key in data.unknown}
            assert work_view.ask_for_next_steps(asking, [ended], held=held) == 0
            assert not scheduled

    for bad_entry in ([], {}, {"since": "bad"}):
        pending_path.write_text(json.dumps({"pending": {line["pull"]: bad_entry}}))
        verify(None, unknown=True)
    pending_path.unlink()
    verdict_path.write_text(json.dumps({issue: {"7": "invalid"}}))
    verify(None, unknown=True)
    verdict_path.unlink()
    verify(None)
    pool.request(line["pull"], line["head"], "", {})
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET status='stopped', started=?, stopped=?", (start, now))
    for broken in (None, "invalid"):
        verdict_path.write_text(json.dumps({issue: {"7": broken}}))
        verify(None, unknown=True)
    verdict_path.unlink()
    dropped.write_text(json.dumps({"newest": {issue: "8"}}))
    verify(None)
    ledger.write_text(json.dumps([{**line, "started": now}]))
    verify(None)
    stale = {"astra_comment": "7", "since": now + 5}
    pending_path.write_text(json.dumps({"pending": {line["pull"]: stale}}))
    verify(None)
    handoff = {"comment": "8", "chat": "c", "since": now - 1}
    pending_path.write_text(json.dumps({"pending": {line["pull"]: handoff}}))
    verify(now - 1)
    handoff["unknown"] = True
    pending_path.write_text(json.dumps({"pending": {line["pull"]: handoff}}))
    verify(None, unknown=True)
    assert work_view._design_waits(app, WORK.work_id) is None
    pending_path.unlink()
    ledger.write_text(json.dumps([{**line, "started": now, "head": "comment-8"}]))
    verify(now)
    ledger.write_text("[]")
    next_line = {**line, "head": "comment-8", "started": now - 2}
    notice = {"t": {"line": next_line, "since": now}}
    dropped.write_text(json.dumps({"newest": {issue: "8"}, "unheard": notice}))
    data = work_view.design_waits.read(app)
    assert work_view.design_waits.waits(data, now, lambda _: False) == {
        issue: datetime.fromtimestamp(now - 2, UTC)
    }
    dropped.write_text("{}")
    assert work_view._design_waits(app, WORK.work_id)
    for age in (115, 300, 610):
        now = NOW.timestamp() + age
        check(start, 12)
    with pool.write() as c:
        c.execute("UPDATE review_attempt SET status='retried'")
        pool._waiting(c, line["pull"], line["head"], "", {})
        c.execute("UPDATE review_attempt SET started=? WHERE status='waiting'", (start,))
    check(start, 13)  # same start, different attempt
    for count, attempt_status in enumerate(("exhausted", "done"), 14):
        with pool.write() as c:
            c.execute(
                "UPDATE review_attempt SET status=? WHERE status!='retried'", (attempt_status,)
            )
        check(None, count, True)
        assert snapshot.designs.unknown == {issue}
        assert work_view._design_waits(app, WORK.work_id) is None
    ledger.with_name("design-verdicts.json").write_text(json.dumps({issue: {"7": "pass"}}))
    check(None, 16)
    assert work_view._design_waits(app, WORK.work_id) is False
    app.state.control_db = SimpleNamespace(path=tmp_path / "missing.db")
    check(None, 17, True)
    assert work_view._design_waits(app, WORK.work_id) is None
    from agentdeck.design_review import Verdicts

    verdict_path.unlink()
    Verdicts.beside(ledger).bind(issue, "7", "token", "action", "pass")
    assert work_view._design_waits(app, WORK.work_id) is None


@pytest.mark.parametrize("chat", ["", "timed-out"])
def test_design_promotion_during_pass(tmp_path, monkeypatch, chat):
    """#5470 A6. Move the queue entry into the ledger during the read."""
    import json
    from pathlib import Path

    from agentdeck.web import design_waits

    queue = tmp_path / "work-router-pending.json"
    ledger = tmp_path / "ledger.json"
    now = NOW.timestamp()
    issue = WORK.work_id.split(":", 1)[1]
    key = f"design:{issue}"
    queue.write_text(json.dumps({"pending": {key: {"since": now - 600, "chat": chat}}}))
    config = SimpleNamespace(
        review=SimpleNamespace(ledger_path=ledger),
        github_webhook=SimpleNamespace(path=tmp_path / "log"),
    )
    app = SimpleNamespace(state=SimpleNamespace(config=config))
    read = Path.read_text

    def promote(path):
        old = read(path)
        if path == queue:
            ledger.write_text(
                json.dumps([dict(token="t", pull=key, head="comment-7", started=now)])
            )
            queue.write_text('{"pending": {}}')
        return old

    monkeypatch.setattr(Path, "read_text", promote)
    assert design_waits.waits(design_waits.read(app), now, lambda _: False) == {issue: NOW}


def test_design_wait_only_extends_an_actionable_local_stop():
    from agentdeck.web.design_waits import Evidence, waits

    issue = WORK.work_id.split(":", 1)[1]
    line = dict(token="t", head="comment-7", pull=f"design:{issue}", started=AT.timestamp())
    notice = {"t": {"line": line, "since": AT.timestamp()}}

    def waiting(**fields):
        return waits(Evidence(**fields), NOW.timestamp(), lambda _: False)

    assert waiting(starts=[{**line, "astra": {"model": "sample"}}]) == {issue: AT}
    for other in ({"starting": True}, {"unconfirmed": True}, {"astra": {"managed": True}}):
        assert waiting(starts=[{**line, **other}]) == {}
    damaged = Evidence(notices={"t": {"line": line, "since": "bad"}}, starts=[line])
    assert waits(damaged, NOW.timestamp(), lambda _: False) == {issue: AT}
    assert damaged.unknown == {issue}
    assert waiting(notices=notice, newest={issue: "8"}) == {}
    assert waiting(notices=notice, verdicts={issue: {"7": "gap"}}) == {}
    receipt = {WORK.work_id: {"told": ["design-dropped:7:t"]}}
    assert waiting(notices=notice, starts=[line], receipts=receipt) == {}
    retry = {**line, "token": "new", "started": JUST.timestamp()}
    assert waiting(notices=notice, starts=[retry], receipts=receipt) == {issue: JUST}


def test_reviews_not_passed_survives_a_new_commit():
    history = [
        _event(kind, head, AT + timedelta(seconds=i), text="Fix the row")
        for i, head in enumerate(("a" * 40, "b" * 40))
        for kind in ("asked", "changes")
    ]
    found = _derived_with_reviews({}, head="c" * 40, history=history)
    assert found.kind == "reviews_not_passed"
    assert found.review_rev.startswith("eerovil/agentdeck#9|")


def test_a_pass_the_limit_does_not_count_is_no_review_of_the_final_fixes():
    """#5738: it stands at the head, yet answers no review the deck asked for."""
    from agentdeck import final_review, review_limit

    head, pull = "a" * 40, "eerovil/agentdeck#9"
    history = [
        _event(kind, old * 40, AT + timedelta(seconds=i), request=str(i), text="Fix")
        for i, old in enumerate("bc")
        for kind in ("asked", "changes")
    ]
    limit = review_limit.decision(history, 0)
    final = _event(
        "final_review", head, AT + timedelta(seconds=9), request=limit.request,
        work=WORK.work_id, grant=False, source=final_review.identity(history, limit),
        offer="one", open=[], complete=True, members={pull: dict(head=head, state="OPEN")},
    )
    history += [final, _event("pass", head, AT + timedelta(seconds=20), request="z", chat="/c/5")]
    found = _derived_with_reviews({}, history=history)
    assert found.kind == READY and found.final_clear and not found.review_ref
    assert "the fixes not reviewed" in found.line and "reviewed clean" not in found.line


def test_shared_status_requires_current_membership_and_keeps_active_reviews():
    import json

    heads = {f"eerovil/agentdeck#{n}": "a" * 40 for n in (9, 10)}
    inputs = {p: dict(state="OPEN", head=h) for p, h in heads.items()}
    row = dict(
        began=0,
        inputs=json.dumps(dict(inputs=inputs)),
        work=WORK.work_id, membership="stamp",
        verdict="pass",
        phase="done",
        rounds=1,
        request="id",
        granted="",
        findings="",
        token="t",
    )
    history = [_event("pass", h, AT, p, request="t") for p, h in heads.items()]

    def ready():
        return (
            _derived_with_reviews(
                {}, awaiting=heads, passes={}, history=history, sibling=True, shared=row
            ).kind
            == READY
        )

    assert _derived_with_reviews({}, awaiting=heads, sibling=True).kind != READY
    assert ready()
    saved = row["inputs"]
    row["inputs"] = "{}"
    assert not ready()
    row["inputs"] = saved
    history[1].data.clear()
    assert not ready()
    history[1].data["request"] = "t"
    row["stale"] = True
    assert not ready()
    reviewing = {("eerovil/agentdeck", 9): (_open("b" * 40),)}
    assert _derived_with_reviews(reviewing, head="", sibling=True, shared=row).kind == REVIEW
    row.update(rounds=2, verdict="changes", findings="Fix focus")
    assert _derived_with_reviews({}, sibling=True, shared=row).review_rev
    # #5670: the final reviews of both pull requests stand on the one shared stop.
    from agentdeck import final_review, work_review

    source = final_review.identity((), work_review.decision(row))
    final = dict(request="id", work=WORK.work_id, grant=False, source=source, offer="one", open=[])
    history += [_event("final_review", h, AT, p, **final) for p, h in heads.items()]
    found = _derived_with_reviews({}, history=history, sibling=True, shared=row)
    assert [r["offer"] for r in found.final_reviews] == ["one", "one"] and not found.review_rev
    # #5738: with every finding fixed it is ready, but only at the very pull requests and heads
    # the offer was made for, and not while the owner holds it.
    fixed = dict(
        final, complete=True, members={p: dict(head=h, state="OPEN") for p, h in heads.items()}
    )

    def settled(*, epic=False, **changes):
        events = history[:-2] + [
            _event("final_review", h, AT, p, **fixed | changes) for p, h in heads.items()
        ]
        return _derived_with_reviews({}, history=events, sibling=True, shared=row, epic=epic)

    assert settled().kind == READY and settled().final_clear
    # Each pull request's own pass at its head (``history``) lends the line no review.
    assert history[0].kind == history[1].kind == "pass"
    assert "reviewed clean" not in settled().line and not settled().review_ref
    alone = {p: m for p, m in list(fixed["members"].items())[:1]}
    moved = {p: dict(m, head="b" * 40) for p, m in fixed["members"].items()}
    for changes in (dict(members=alone), dict(members=moved), dict(hold=True), dict(open=[1])):
        assert settled(**changes).kind != READY, changes
    release = settled(epic=True)  # an epic's release keeps the final review's own question
    assert release.final_reviews and not release.final_clear and release.kind != READY
    # #5683: a question asked in the chat, before the choice or after it, hides neither.
    for minutes in (-10, 10):
        asked = _derived_with_reviews(
            {}, history=history, sibling=True, shared=row,
            ended=AT + timedelta(minutes=minutes), text="Done.\n\nShould I also tidy the docs?",
        )
        assert asked.kind == ASKED_IN_CHAT and asked.final_reviews == found.final_reviews
    # A stop joined from older ones says so where an open pull request's history is lost.
    for lost, said in (([], False), (["eerovil/agentdeck#9"], True), (["a/b#1"], False)):
        older = _derived_with_reviews({}, sibling=True, shared=dict(row, lost=lost))
        assert ("its review history is lost" in repr(older)) == said
