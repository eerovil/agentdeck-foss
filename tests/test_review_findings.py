"""The Work page's review section (#5049): every finding and what became of it."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.templating import Jinja2Templates

from agentdeck import design_review as dr
from agentdeck import review_findings as rf
from agentdeck.db import Db
from agentdeck.review_history import (
    ACCEPTED,
    ASKED,
    CHAT,
    ESCALATED,
    FINDINGS,
    PASS,
    ReviewEvent,
)
from agentdeck.web import render

PR = "eerovil/agentdeck#9"
H1, H2, H3 = "a" * 40, "b" * 40, "c" * 40
TWO = (
    "Review findings for PR eerovil/agentdeck#9\n\n1. Bug: `x.py:3` is off\n   more words\n\n"
    "2. Edge case: y\n\n<!-- chatgpt-review -->\n<!-- review-round: r-0123456789ab -->"
)


def row(kind, head, at, data=None, key=None):
    return ReviewEvent(PR, head, at, kind, key or f"{kind}:{head[:1]}:{at}", data or {})


def test_rows_kept_at_merge_join_live_rows_once_and_move_the_mark(tmp_path):
    db = Db(tmp_path / "deck.db")
    assert db.review_event_marks([PR]) == (0, 0)
    db.append_review_event(PR, H1, CHAT, "chat", 1.0, {"chat": "c#1"})
    db.append_review_event(PR, H1, ASKED, "ask-plain", 1.5, {})
    db.append_review_event(PR, H1, FINDINGS, "f1", 2.0, {"text": TWO})
    db.append_review_event(PR, H1, ASKED, "ask-note", 3.0, {"note": "x.py:3 is right: see y"})
    live = db.review_event_marks([PR])
    db.drop_review_events(PR.upper())
    # Only the answers and the ask with a note are kept; the live table is empty.
    assert db.review_events(PR) == []
    assert [e.key for e in db.kept_review_events(PR)] == ["f1", "ask-note"]
    kept = db.review_event_marks([PR])
    assert kept != live and kept[1] > 0
    # A replay after the merge lands in the live table again: read together, it shows once,
    # and the mark moves although no cleanup follows.
    db.append_review_event(PR, H1, FINDINGS, "f1", 2.0, {"text": TWO})
    db.append_review_event(PR, H2, PASS, "p2", 4.0, {})
    assert db.review_event_marks([PR]) != kept
    events = rf.merged(db.kept_review_events(PR), db.review_events(PR))
    assert [e.key for e in events] == ["f1", "ask-note", "p2"]
    # A second close copies only what is new.
    db.drop_review_events(PR)
    assert [e.key for e in db.kept_review_events(PR)] == ["f1", "ask-note", "p2"]


def test_each_item_takes_its_rounds_outcome():
    assert rf.items(TWO) == ["1. Bug: `x.py:3` is off\n   more words", "2. Edge case: y"]
    assert rf.items("Review findings\n\nOne thing only.") == ["Review findings\n\nOne thing only."]

    def outcome(*after, kind=FINDINGS, shipped=()):
        found = rf.code_findings(PR, [row(kind, H1, 1.0, {"text": TWO}), *after], shipped)
        assert len(found) == 2 and {f.outcome for f in found} == {found[0].outcome}
        return found[0].outcome, found[0].commit, found[0].note

    assert outcome() == (rf.OPEN, "", "")
    assert outcome(kind=ESCALATED) == (rf.WAITING, "", "")
    assert outcome(row(ACCEPTED, H1, 2, {"note": "owner: fine"})) == (
        rf.ACCEPTED,
        "",
        "owner: fine",
    )
    assert outcome(row(ASKED, H1, 2, {"note": "wrong: see"})) == (rf.DECLINED, "", "wrong: see")
    assert outcome(row(ASKED, H1, 2, {})) == (rf.OPEN, "", "")  # an ask with no reply
    # The deck's own asks carry no evidence: a no-verdict retry and a Re-run press.
    assert outcome(row(ASKED, H1, 2, {"note": "x", "no_verdict": True}))[0] == rf.OPEN
    rerun = "Ann pressed Re-run on the check on GitHub. Post your findings"
    assert outcome(row(ASKED, H1, 2, {"note": rerun}))[0] == rf.OPEN
    assert outcome(row(PASS, H2, 2)) == (rf.FIXED, H2, "")
    # A newer commit wins over a decline; one with findings of its own is a rework, and
    # the owner's acceptance at a newer commit keeps its note.
    declined = row(ASKED, H1, 2, {"note": "wrong: see"})
    assert outcome(declined, row(PASS, H2, 3)) == (rf.FIXED, H2, "")
    assert outcome(row(ESCALATED, H2, 2))[:2] == (rf.REWORKED, H2)
    assert outcome(row(ACCEPTED, H2, 2, {"note": "ok"})) == (rf.ACCEPTED, H2, "ok")
    assert outcome(shipped=(H1.upper(),)) == (rf.SHIPPED, "", "")
    found = rf.code_findings(PR, [row(FINDINGS, H1, 1.0, {"text": TWO})], (), (H1,))
    assert found[0].outcome == rf.LEFT
    # Words before the first item stay with it, its first line still the item's.
    lead = rf.code_findings(PR, [row(FINDINGS, H1, 1, {"text": "Context first.\n1. a\n2. b"})])
    assert (lead[0].text, lead[0].first) == ("Context first.\n\n1. a", "1. a")
    # A resend of the same findings is one round; a new head's findings are round 2.
    rounds = rf.code_findings(
        PR,
        [
            row(FINDINGS, H1, 1, {"text": TWO}, "a"),
            row(FINDINGS, H1, 1.1, {"text": TWO}, "b"),
            row(FINDINGS, H2, 2, {"text": "1. still off"}),
            row(PASS, H3, 3),
        ],
    )
    assert [(f.round, f.outcome, f.commit) for f in rounds] == [
        (1, rf.REWORKED, H2),
        (1, rf.REWORKED, H2),
        (2, rf.FIXED, H3),
    ]
    assert rounds[0].first == "1. Bug: `x.py:3` is off"
    # A second, different findings message at the same head, then an escalation repeating
    # one item: every distinct item is listed once, the round waits on the escalation.
    same = rf.code_findings(
        PR,
        [
            row(FINDINGS, H1, 1, {"text": TWO}, "a"),
            row(FINDINGS, H1, 2, {"text": "1. Edge case: y\n2. Docs: z"}, "b"),
            row(ESCALATED, H1, 3, {"text": "1. Owner call: w"}, "c"),
        ],
    )
    assert [f.first for f in same] == [
        "1. Bug: `x.py:3` is off",
        "2. Edge case: y",
        "2. Docs: z",
        "1. Owner call: w",
    ]
    assert {(f.round, f.outcome) for f in same} == {(1, rf.WAITING)}


def test_design_gaps_are_answered_by_the_next_design(tmp_path):
    verdicts = dr.Verdicts(tmp_path / "design-verdicts.json")
    # The verdict and its message in one write; a second message for it is not kept.
    verdicts.record(
        "O/R#7", "10", dr.GAP, "Design review of o/r#7: gap 10\n- races on x\n- no retry"
    )
    verdicts.record("o/r#7", "10", dr.GAP, "a second text is not kept")
    verdicts.record("o/r#7", "11", dr.PASS)
    verdicts.record("o/r#7", "20", dr.GAP)  # a new series, no text kept, not answered
    assert verdicts.of("o/r#7") == {"10": dr.GAP, "11": dr.PASS, "20": dr.GAP}
    found = rf.design_findings("o/r#7", verdicts.of("o/r#7"), verdicts.texts("o/r#7"))
    assert [(f.round, f.text, f.outcome, f.commit) for f in found] == [
        (1, "- races on x", rf.FIXED, "11"),
        (1, "- no retry", rf.FIXED, "11"),
        (1, "The design review found a gap.", rf.OPEN, ""),
    ]
    assert found[0].first == "races on x"
    # The reviewer's rules write one gap a line with no bullet; a design withdrawn after
    # its gaps lists them as withdrawn.
    plain = "Design review of o/r#7: gap 30\nraces on x\n\nno retry"
    got = rf.design_findings("o/r#7", {"30": dr.WITHDRAWN}, {"30": plain})
    assert [(f.text, f.outcome) for f in got] == [
        ("races on x", rf.WITHDRAWN),
        ("no retry", rf.WITHDRAWN),
    ]
    later = {"1": dr.GAP, "2": dr.GAP, "3": dr.NOTES, "4": dr.GAP, "5": dr.WITHDRAWN}
    got = [(f.head, f.round, f.outcome) for f in rf.design_findings("o/r#7", later, {})]
    assert got == [
        ("1", 1, rf.ANSWERED),
        ("2", 2, rf.ANSWERED),
        ("3", 3, rf.NOTES),
        ("4", 1, rf.WITHDRAWN),
    ]


def test_the_section_is_shut_with_a_count_and_opens_each_finding():
    from agentdeck.web.work_view import SECTION_INPUTS, WORK_SECTIONS, WorkDetail

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    card = SimpleNamespace(derived=False, work_id="github_issue:eerovil/agentdeck#3")
    section = templates.get_template("partials/work_detail.html")
    findings = rf.code_findings(PR, [row(FINDINGS, H1, 1, {"text": TWO}), row(PASS, H2, 2)])
    design = rf.design_findings("eerovil/agentdeck#3", {"5": dr.GAP}, {})
    review = rf.ReviewFindings(tuple(findings), tuple(design))
    html = section.render(section="review", detail=WorkDetail(card, None, (), (), review=review))
    assert '<details class="wd-section wd-fold wd-review"' in html and " open" not in html
    assert '<span class="rt-count">3</span>' in html
    assert "#9 · round 1 · fixed</span> 1. Bug: `x.py:3` is off" in html
    # Its whole text, lines and all, goes to the page's markdown renderer (``.wd-issue-text``
    # in base.html), which ends each line with a break.
    assert 'class="wd-issue-text wd-review-text">1. Bug: `x.py:3` is off\n   more words<' in html
    assert f"/eerovil/agentdeck/pull/9/commits/{H2}" in html and "Design review" in html
    empty = section.render(section="review", detail=WorkDetail(card, None, (), ()))
    assert 'id="work-review" hidden' in empty and "<details" not in empty
    assert "review" in WORK_SECTIONS
    before = SECTION_INPUTS["review"](WorkDetail(card, None, (), ()), None)
    assert before != SECTION_INPUTS["review"](WorkDetail(card, None, (), (), review=review), None)
