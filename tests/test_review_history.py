"""One pull request head's review history and the answer read from it (#3957)."""

from __future__ import annotations

import itertools

import pytest

from agentdeck.db import Db
from agentdeck.review_history import (
    ACCEPTED,
    ASKED,
    CHANGES,
    CHAT,
    CHECKLIST,
    CHECKLIST_DONE,
    ESCALATED,
    FINDINGS,
    NO_CODE,
    PASS,
    UNSTARTED,
    VERDICTS,
    WAITS,
    HeadReview,
    ReviewEvent,
    answered,
    at_head,
    checklist_waits,
    clip_findings,
    head_review,
    kept_pass,
    last_digest,
    merged,
    newest_verdict,
    passed,
    replaced_round,
    round_stamp,
    same_change,
    settled_round,
    strip_round_stamps,
)

PR = "eerovil/agentdeck#9"
HEAD = "a" * 40
CHATS = "eerovil/review-chats"

SIX = (CHECKLIST, ASKED, CHAT, ESCALATED, ACCEPTED, PASS)
DATA = {CHAT: {"chat": f"{CHATS}#3"}, ESCALATED: {"url": "https://x/1"}, ACCEPTED: {"note": "ok"}}


def _event(kind: str, at: float, seq: int) -> ReviewEvent:
    return ReviewEvent(PR, HEAD, at, kind, f"{kind}-key", DATA.get(kind, {}), seq)


@pytest.mark.parametrize("arrival", ["in time order", "reversed", "rotated"])
def test_every_order_of_six_events_gives_one_answer_and_the_newest_verdict_decides(arrival):
    """All 720 time orders of six events at one head, each arriving out of its time order."""
    for order in itertools.permutations(SIX):
        dated = [(kind, float(at)) for at, kind in enumerate(order)]
        arrived = {
            "in time order": dated,
            "reversed": dated[::-1],
            "rotated": dated[3:] + dated[:3],
        }[arrival]
        events = [_event(kind, at, seq) for seq, (kind, at) in enumerate(arrived)]
        answer = head_review(events)
        assert answer == head_review(sorted(events, key=lambda event: event.at))
        # An escalation after the owner's acceptance with no ask between is that round's
        # late copy, and counts for nothing, unless the acceptance came with an ask still
        # unanswered: then it is that review's result (#4069).
        between = order[order.index(ACCEPTED) + 1 : order.index(ESCALATED)]
        before = order[: order.index(ACCEPTED)]
        out = ASKED in before and PASS not in before[before.index(ASKED) :]
        if order.index(ESCALATED) > order.index(ACCEPTED) and ASKED not in between and not out:
            order = tuple(kind for kind in order if kind != ESCALATED)
        newest = [kind for kind in order if kind in VERDICTS][-1]
        assert answer.verdict == (PASS if newest == ACCEPTED else newest)
        assert answer.accepted == (newest == ACCEPTED)
        # A chat after a pass is a sibling's review listing this head as passed (#3341, #3956
        # review): it starts a review only after an escalation, or when an ask follows it.
        after = order[order.index(newest) + 1 :]
        reviewing = ASKED in after or (CHAT in after and newest == ESCALATED)
        assert (answer.review_since is not None) == reviewing
        # The checklist waits until anything answering it: an ask, a verdict, or a review chat.
        since = order[order.index(CHECKLIST) + 1 :]
        counted_chat = CHAT in since and (CHAT in after and (newest == ESCALATED or ASKED in after))
        answered = ASKED in since or any(k in VERDICTS for k in since) or counted_chat
        assert (answer.checklist_since is not None) == (not answered)


def test_a_head_answers_its_checklist_review_findings_and_unstarted():
    def review(*kinds: str, data: dict | None = None) -> HeadReview:
        return head_review(
            ReviewEvent(PR, HEAD, 10.0 + n, kind, str(n), data or {}, n)
            for n, kind in enumerate(kinds)
        )

    assert review() == HeadReview()
    assert review(CHECKLIST).checklist_since == 10.0
    assert review(CHECKLIST, CHECKLIST_DONE).checklist_since is None
    waiting = review(CHECKLIST, ASKED, CHAT, data={"chat": f"{CHATS}#4"})
    assert waiting.checklist_since is None and waiting.review_since == 12.0
    assert waiting.review_chat == f"{CHATS}#4" and waiting.verdict == ""
    found = review(ASKED, FINDINGS)
    assert found.verdict == "changes" and found.findings_at == 11.0 and found.review_since is None
    assert review(ASKED, FINDINGS, PASS).findings_at is None
    assert review(UNSTARTED).unstarted and not review(UNSTARTED, CHECKLIST).unstarted
    # Two events at one moment: arrival decides.
    tied = [
        ReviewEvent(PR, HEAD, 5.0, kind, kind, {}, seq) for seq, kind in ((2, PASS), (1, "changes"))
    ]
    assert head_review(tied).verdict == PASS
    # A sibling's chat listing this passed head (#3341) is not a review of it; an ask is, and
    # takes that chat (#3956 review).
    chat = {"chat": f"{CHATS}#7"}
    background = [
        ReviewEvent(PR, HEAD, 1.0, PASS, "p", {}, 1),
        ReviewEvent(PR, HEAD, 2.0, CHAT, "c", chat, 2),
    ]
    assert head_review(background).verdict == PASS and head_review(background).review_since is None
    asked = head_review([*background, ReviewEvent(PR, HEAD, 3.0, ASKED, "a", {}, 3)])
    assert asked.review_since == 3.0 and asked.review_chat == f"{CHATS}#7"
    # One answer for whether the pass stands, which the release and the Work card both read.
    assert head_review(background).passed and not asked.passed


def test_the_router_reads_its_checklist_digest_carry_and_answer_from_the_history():
    """#3955: the Work router's records, across a pull request's heads."""
    old, new, other = "1" * 40, "2" * 40, "3" * 40

    def at(head: str, kind: str, n: int, **data) -> ReviewEvent:
        return ReviewEvent(PR, head, float(n), kind, f"{kind}{n}", data, n)

    # The hold is per pull request: a checklist at any head waits until a done or an ask.
    assert checklist_waits([at(old, CHECKLIST, 1), at(new, CHECKLIST, 2, covered=True)])
    assert not checklist_waits([at(old, CHECKLIST, 1), at(new, ASKED, 2)])
    assert not checklist_waits([at(old, CHECKLIST, 1), at(old, CHECKLIST_DONE, 2)])
    # A pass written at the checklist's own head after it settles that head (#4589); one at
    # another head, or older than the checklist, does not.
    assert not checklist_waits([at(old, ASKED, 1), at(new, CHECKLIST, 2), at(new, PASS, 3)])
    assert not checklist_waits([at(new, CHECKLIST, 2), at(new, ACCEPTED, 3)])
    assert checklist_waits([at(old, ASKED, 1), at(new, CHECKLIST, 2), at(old, PASS, 3)])
    assert checklist_waits([at(new, PASS, 1), at(new, CHECKLIST, 2)])
    # By each event's own time, not arrival: an ask that arrives last but is older holds none.
    late = ReviewEvent(PR, old, 0.5, ASKED, "late", {}, 9)
    assert checklist_waits([at(old, CHECKLIST, 1), late])
    # The newest digest named, at any head; the carry followed back, short shas too.
    events = [
        at(old, ASKED, 1, digest="D" * 64),
        at(old, FINDINGS, 2),
        at(new, FINDINGS, 3, digest="e" * 64, carried_from=old[:12]),
        at(other, PASS, 4, carried_from=new),
    ]
    assert last_digest(events) == (new, "e" * 64) and last_digest([]) == ("", "")
    assert last_digest(events[::-1]) == (new, "e" * 64)
    assert same_change(events, other, old[:12]) and same_change(events, new, new)
    assert not same_change(events, old, new) and not same_change(events, other, "1" * 6)
    # A review asked at a head after its carry, or after it began to wait, is a round of its
    # own: no older head's answer reaches it, nor any head past it (#5193 review).
    asked_new = [*events, at(new, ASKED, 5)]
    assert same_change(asked_new, new, new) and not same_change(asked_new, new, old)
    assert not same_change(asked_new, other, old) and same_change(asked_new, other, new)
    waited = [at(old, ASKED, 1), at(new, WAITS, 2, on=old), at(other, PASS, 3, carried_from=new)]
    assert same_change(waited, other, old)
    assert not same_change([*waited, at(new, ASKED, 4)], other, old)
    assert not same_change([*waited, at(other, ASKED, 4)], other, old)
    assert answered(events, new[:7]) and not answered([at(old, ASKED, 1)], old)
    # The chat board's copy of an escalation the owner already accepted on its comment, dated
    # later, keeps the pass; a new ask opens a round whose escalation counts (#4069).
    round_ = [at(new, ASKED, 1), at(new, ESCALATED, 2), at(new, ACCEPTED, 3), at(old, ASKED, 4)]
    copied = [*round_, at(new, ESCALATED, 5), at(old, FINDINGS, 6)]
    assert head_review(at_head(copied, new)).passed and passed(newest_verdict(at_head(copied, new)))
    assert newest_verdict(copied).kind == FINDINGS, "another head's findings still count"
    # So does the reviewer's own changes or no-code line on that round (#4386).
    for kind in (CHANGES, NO_CODE):
        late = at_head([*round_, at(new, kind, 5)], new)
        assert head_review(late).passed and settled_round(late, new) == ACCEPTED
        assert settled_round([*late, at(new, ASKED, 6)], new) == ""
    # A verdict answers the newest round at the head it names, wherever the branch is now
    # (#4386 review): accepted there it is settled, even once carried on; a review asked at
    # the carried head after the named head's own newest ask settles it too; a new ask at
    # the named head opens a round it answers.
    third = "4" * 40
    carried = [*round_, at(third, PASS, 5, carried_from=new)]
    assert settled_round(carried, new, third) == ACCEPTED
    assert settled_round([*carried, at(third, ASKED, 6)], new, third) == ACCEPTED
    assert settled_round([*carried, at(new, ASKED, 6)], new, third) == ""
    findings = [at(new, ASKED, 1), at(new, FINDINGS, 2), at(third, CHANGES, 3, carried_from=new)]
    assert settled_round(findings, new, third) == "" and settled_round(findings, new, new) == ""
    asked = [*findings, at(third, ASKED, 4)]
    assert settled_round(asked, new, third) == ASKED and settled_round(asked, new) == ""
    assert settled_round([*asked, at(new, ASKED, 5)], new, third[:7]) == ""
    again = [*copied, at(new, ASKED, 7), at(new, ESCALATED, 8)]
    assert head_review(at_head(again, new)).verdict == ESCALATED
    # Accepted while a newer review was out: what that review finds still stands.
    newer = [at(new, ASKED, 1), at(new, ESCALATED, 2), at(new, ASKED, 3), at(new, ACCEPTED, 4)]
    assert head_review(newer).passed
    assert head_review([*newer, at(new, FINDINGS, 5)]).verdict == CHANGES
    assert head_review([*newer, at(new, ESCALATED, 5)]).verdict == ESCALATED


def test_a_round_stamp_names_the_review_chat_a_newer_review_replaced():
    """#4386: a review answer names a commit, not the review that wrote it, so the deck's own
    round id in each chat's body is the reviewer's stamp. A ``chat`` row of another chat,
    newer than the stamped chat's, at any head of the pull request, means it was replaced."""
    rx, ry = "r-" + "1" * 12, "r-" + "2" * 12
    stamp = f"/reviewed no-code {HEAD[:12]}\n<!-- review-round: {rx.upper()} -->"
    assert round_stamp(stamp) == rx and round_stamp("no stamp") == "" and round_stamp(None) == ""
    # The last one counts, as typed or escaped as a quote shows it.
    assert round_stamp(f"&lt;!-- review-round: {rx} -->\n<!--review-round:{ry}-->") == ry
    assert "review-round" not in strip_round_stamps(stamp) + clip_findings(stamp)
    assert "review-round" not in strip_round_stamps(f"&lt;!-- review-round: {rx} -->")
    other = "b" * 40

    def chat(head, name, round_id, seq, at=None):
        data = {"chat": f"{CHATS}#{name}", **({"round": round_id} if round_id else {})}
        key = f"chat:{CHATS}#{name}:{PR}@{head}"
        return ReviewEvent(PR, head, float(at if at is not None else seq), CHAT, key, data, seq)

    asked = ReviewEvent(PR, HEAD, 1.0, ASKED, f"asked:{PR}@{HEAD}", {}, 0)
    x = chat(HEAD, 3, rx, 1)
    # The newest chat, or one that covered a second pull request in the same breath, is not.
    assert replaced_round([asked, x], rx) == ""
    assert replaced_round([asked, x, chat(other, 3, rx, 2)], rx) == ""
    # A newer chat at the same head, or at a head the branch moved to, replaced it.
    assert replaced_round([asked, x, chat(HEAD, 4, ry, 2)], rx.upper()) == f"{CHATS}#3"
    assert replaced_round([asked, x, chat(other, 4, "", 2)], rx) == f"{CHATS}#3"
    # The same time breaks by the row's order; the newer chat's own stamp is not replaced.
    assert replaced_round([x, chat(other, 4, ry, 2, at=1)], rx) == f"{CHATS}#3"
    assert replaced_round([x, chat(other, 4, ry, 2)], ry) == ""
    # A stamp no row holds, or none, says nothing: today's rules decide.
    assert replaced_round([x, chat(HEAD, 4, ry, 2)], "r-" + "9" * 12) == ""
    assert replaced_round([x, chat(HEAD, 4, ry, 2)], "") == ""
    # #4474: a late verdict about HEAD keeps its round past the chat its fix push opened at
    # another head with no answer yet; not past one answered there, nor a newer one at HEAD.
    pushed = [asked, x, chat(other, 4, ry, 2)]
    assert replaced_round(pushed, rx, late_from=HEAD) == ""
    found = ReviewEvent(PR, other, 3.0, FINDINGS, f"findings:{PR}@{other}", {}, 3)
    assert replaced_round([*pushed, found], rx, late_from=HEAD) == f"{CHATS}#3"
    again = [asked, x, chat(HEAD, 4, ry, 2)]
    assert replaced_round(again, rx, late_from=HEAD[:12]) == f"{CHATS}#3"
    # Every opening path writes its ``chat`` rows through one call, which keeps the round.
    from types import SimpleNamespace

    from agentdeck.state import AppState

    written = []
    owner = SimpleNamespace(db=object(), record_review_event=lambda *a, **k: written.append(k))
    AppState.record_chat_review_head(owner, CHATS, 3, "eerovil/agentdeck", 9, HEAD, rx.upper())
    AppState.record_chat_review_head(owner, CHATS, 4, "eerovil/agentdeck", 9, HEAD)
    AppState.record_chat_review_head(owner, CHATS, 5, "eerovil/agentdeck", 9, HEAD, "", "E/X#2")
    assert [k["data"] for k in written] == [
        {"chat": f"{CHATS}#3", "round": rx},
        {"chat": f"{CHATS}#4"},
        {"chat": f"{CHATS}#5", "asked": "e/x#2"},  # what opened it (#4665)
    ]


def test_a_replaced_chat_s_pass_counts_only_when_its_replacement_asked_about_another():
    """#4665: one review chat lists every open pull request of a Work, so a sibling's new commit
    replaces it while it still reviews this pull request at an unchanged commit. Its pass then
    counts, unless anything since asked about this one or answered it at the head."""
    rx, ry = "r-" + "1" * 12, "r-" + "2" * 12
    sibling, other = "eerovil/agentdeck#10", "b" * 40

    def row(kind, head, at, data):
        return ReviewEvent(PR, head, float(at), kind, f"{kind}:{at}", data, int(at * 10))

    own = row(CHAT, HEAD, 1, {"chat": f"{CHATS}#3", "round": rx})
    asked = row(ASKED, HEAD, 0.5, {})  # the ask that opened #3: older, so it says nothing

    def newer(mark=sibling, head=HEAD, at=2):
        return row(CHAT, head, at, {"chat": f"{CHATS}#4", "round": ry, "asked": mark})

    base = [asked, own, newer()]
    assert kept_pass(base, rx.upper(), PR.upper(), HEAD[:12]) == f"{CHATS}#3"
    # Not replaced, no stamp, an unknown stamp, a head too short or not the chat's: no answer.
    assert kept_pass([asked, own], rx, PR, HEAD) == ""
    assert kept_pass(base, "", PR, HEAD) == kept_pass(base, ry[:-1] + "9", PR, HEAD) == ""
    assert kept_pass(base, rx, PR, HEAD[:6]) == kept_pass(base, rx, PR, other) == ""
    # The newer chat was a re-ask or ask about this pull request, a press (or a target with no
    # pull request), from before the mark, or at another commit: it asked about this one.
    for mark in (PR.upper(), "*", ""):
        assert kept_pass([asked, own, newer(mark)], rx, PR, HEAD) == "", mark
    assert kept_pass([asked, own, newer(head=other)], rx, PR, HEAD) == ""
    assert kept_pass([*base, newer(PR, at=3)], rx, PR, HEAD) == ""  # a third, about this one
    # An ask since #3 opened that names another chat, or none (an uncertain start), blocks;
    # one naming #3 itself (the ask that opened it, written after its row) does not.
    assert kept_pass([*base, row(ASKED, HEAD, 1.5, {"chat": f"{CHATS}#4"})], rx, PR, HEAD) == ""
    assert kept_pass([*base, row(ASKED, other, 3, {"uncertain": True})], rx, PR, HEAD) == ""
    named = row(ASKED, HEAD, 1.2, {"chat": f"{CHATS.upper()}#3"})
    assert kept_pass([*base, named], rx, PR, HEAD) == f"{CHATS}#3"
    # Any verdict but a pass at the head, from any chat and however old, blocks it; so does
    # every verdict there after the newer chat opened: that is its own answer.
    for kind in VERDICTS - {PASS, ACCEPTED}:
        assert kept_pass([row(kind, HEAD, 0.2, {}), *base], rx, PR, HEAD) == "", kind
    for kind in VERDICTS:
        late = row(kind, HEAD, 2.5, {"chat": f"{CHATS}#4"})
        assert kept_pass([*base, late], rx, PR, HEAD) == "", kind
    # An older pass at the head is no hold, nor is #3's own pass delivered again.
    assert kept_pass([row(PASS, HEAD, 0.2, {}), *base], rx, PR, HEAD) == f"{CHATS}#3"
    again = row(PASS, HEAD, 2.5, {"chat": f"{CHATS}#3"})
    assert kept_pass([*base, again], rx, PR, HEAD) == f"{CHATS}#3"
    # A verdict at another head says nothing about this one.
    assert kept_pass([*base, row(FINDINGS, other, 3, {})], rx, PR, HEAD) == f"{CHATS}#3"


def test_the_table_keeps_each_event_once_and_forgets_a_closed_pull_request(tmp_path):
    db = Db(tmp_path / "deck.db")
    assert db.append_review_event("Eerovil/AgentDeck#9", HEAD.upper(), CHAT, "k1", 2.0, {"c": 1})
    assert not db.append_review_event(PR, HEAD, CHAT, "k1", 3.0)  # a replay adds nothing
    # ... but is stored, which is what the release asks before taking a verdict (#3956 review).
    assert db.has_review_event("k1") and not db.has_review_event("k9")
    assert db.append_review_event(PR, HEAD, PASS, "k2", 1.0)
    db.append_review_event("eerovil/agentdeck#10", HEAD, PASS, "k3", 1.0)
    rows = db.review_events(PR)
    assert [(row.kind, row.head, row.at, row.data) for row in rows] == [
        (CHAT, HEAD, 2.0, {"c": 1}),
        (PASS, HEAD, 1.0, {}),
    ]
    # The pass is older by its own time; the chat after it, with no ask, reviews nothing here.
    assert head_review(rows).verdict == PASS and head_review(rows).review_since is None
    # A head shipped with its findings left (#4212) is recorded once, outlives the history
    # its merge drops, and is found from the Work that fixes them, its own.
    assert db.claim_shipped(PR, HEAD, 4.0, "EerOvil/AgentDeck#7")
    assert not db.claim_shipped(PR.upper(), HEAD, 5.0, "eerovil/agentdeck#8")
    # Unfinished (its pass not recorded): it did not ship, so the page does not read it
    # (#4212 review); the press's own resume still does.
    assert db.shipped_by_work("eerovil/agentdeck#7") == []
    assert db.shipped(PR, HEAD).work == "eerovil/agentdeck#7"
    # One rule the release holds a Ship now pass by and the page offers Ship now again by.
    from types import SimpleNamespace

    from agentdeck.state import AppState

    unfinished = AppState.ship_unfinished
    owner = SimpleNamespace(shipped=lambda pull, head: db.shipped(pull, head))
    assert unfinished(owner, PR.upper(), HEAD) and unfinished(owner, PR, "d" * 40)
    assert db.note_shipped(PR.upper(), HEAD, 4.5)
    assert not unfinished(owner, PR, HEAD.upper())
    db.note_shipped(PR, HEAD, 9.0)  # marked once: a later press keeps its time
    assert db.shipped(PR, HEAD).shipped == 4.5
    db.drop_review_events(PR)
    assert db.review_events(PR) == [] and len(db.review_events("eerovil/agentdeck#10")) == 1
    [shipped] = db.shipped_by_work("eerovil/agentdeck#7")
    assert (shipped.pull, shipped.head, shipped.at) == (PR, HEAD, 4.0)
    assert db.shipped(PR, HEAD.upper()) == shipped and db.shipped(PR, "d" * 40) is None
    # The confirm quotes the first line that says something (D10).
    from agentdeck.review_history import first_finding

    comment = "/claude\nReview findings for PR a/b#9 at abc\n\n1. `x.py:3` is off" + "x" * 200
    first = first_finding(comment)
    assert first.startswith("1. `x.py:3` is off") and len(first) == 160
    assert first_finding("") == "" == first_finding("<!-- marker -->\n")
    # The original Work's page reads it by its own issue (D12).
    assert db.shipped_by_work("eerovil/agentdeck#7") == [shipped] and db.shipped_by_work("") == []


def test_split_head_is_the_newest_answered_head_while_the_live_one_waits():
    """#4212 review: Ship now may ship the commit a fix was pushed on, only while the fix has
    no verdict and only when the newest answered head before it has findings."""
    from agentdeck.review_history import (
        ASKED,
        FINDINGS,
        PASS,
        ReviewEvent,
        split_head,
    )

    a, b, c = "1" * 40, "2" * 40, "3" * 40
    events = [ReviewEvent("a/b#9", a, 1.0, FINDINGS, "f", {}, 0)]
    assert split_head(events, c) == a  # pushed on top, not asked about yet
    events.append(ReviewEvent("a/b#9", c, 2.0, ASKED, "x", {}, 1))
    assert split_head(events, c) == a
    events.append(ReviewEvent("a/b#9", b, 1.5, PASS, "p", {}, 2))
    assert split_head(events, c) == ""  # the newest answered head passed
    events.append(ReviewEvent("a/b#9", c, 3.0, FINDINGS, "g", {}, 3))
    assert split_head(events, c) == ""  # the live head has its own findings: ship it


def test_rows_kept_at_merge_join_live_rows_once(tmp_path):
    db = Db(tmp_path / "deck.db")
    pull, first, second = "eerovil/agentdeck#9", "a" * 40, "b" * 40
    db.append_review_event(pull, first, CHAT, "chat", 1.0, {"chat": "c#1"})
    db.append_review_event(pull, first, ASKED, "ask-plain", 1.5, {})
    db.append_review_event(pull, first, FINDINGS, "f1", 2.0, {"text": "1. Bug"})
    db.append_review_event(pull, first, ASKED, "ask-note", 3.0, {"note": "x.py:3 is right"})
    db.drop_review_events(pull.upper())
    # Only the answers and the ask with a note are kept; the live table is empty.
    assert db.review_events(pull) == []
    assert [e.key for e in db.kept_review_events(pull)] == ["f1", "ask-note"]
    # A replay after the merge lands in the live table again: read together, it shows once.
    db.append_review_event(pull, first, FINDINGS, "f1", 2.0, {"text": "1. Bug"})
    db.append_review_event(pull, second, PASS, "p2", 4.0, {})
    events = merged(db.kept_review_events(pull), db.review_events(pull))
    assert [e.key for e in events] == ["f1", "ask-note", "p2"]
    # A second close copies only what is new.
    db.drop_review_events(pull)
    assert [e.key for e in db.kept_review_events(pull)] == ["f1", "ask-note", "p2"]
