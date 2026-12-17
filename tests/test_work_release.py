"""A Work merges its own pull requests: the release, step 2 (#2895, ADR 0008).

GitHub, the jobs and the Work's chat are fakes; what is under test is which verdicts are
taken, when a Work merges (directly, at its exact head), in which order, and what its agent is
told when it cannot.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentdeck.design_review import OWNER_WAIT
from agentdeck.epic_release_press import SubIssue
from agentdeck.poller_ops import release_policies
from agentdeck.review_history import (
    CHECK_NAME,
    ReviewEvent,
    at_head,
    newest_verdict,
    standing_verdict,
)
from agentdeck.review_refs import head_digest
from agentdeck.work_release import (
    ACCEPT_OPTION_ASK,
    ACCEPT_RECOMMEND,
    ALREADY_MERGED,
    AWAITING_MERGE,
    CHECKS_NEVER_REPORTED,
    CHECKS_STUCK_S,
    DESIGN_FINDING_MARK,
    EDGE_CASE_TEST,
    EPIC_PARTS,
    FAILED,
    HELD_PASSES,
    LANDED,
    MERGED,
    MINOR_TEXT,
    NO_CODE_TEXT,
    OWNER_CALL_ASK,
    PASS_HELD,
    PRE_REVIEW_GRACE_S,
    PRE_REVIEW_IDLE,
    RETRY_FIRST_S,
    RETRY_MAX_AGE_S,
    RETRY_MAX_S,
    REVIEW_FIX_PRICE_ASK,
    REVIEW_ROUND_COST,
    SHIP_ASK,
    SIBLING_SWEEP_ASK,
    Policy,
    Ports,
    PressRefused,
    Pull,
    ReleaseStore,
    WorkReleaseService,
    checks_state,
    deploy_sentence,
    findings_target,
    first_parent_walk,
    heading_targets,
    hold_line,
    hold_words,
    merge_outcome,
    pending_since,
    pre_review_notice_wanted,
    rollup_items,
    same_commit,
    verdict_settled,
    verifies,
)

WORK = "github_issue:eerovil/agentdeck#7"
PR = "eerovil/agentdeck#9"
CHAT_PR = "eerovil/review-chats#3"
HEAD = "a" * 40
OTHER = "b" * 40
DIGEST = "d" * 64


class Fake:
    def __init__(self, tmp_path) -> None:
        self.now = 1000.0
        self.pulls = {PR: Pull(PR, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green")}
        self.digests = {(PR, HEAD): DIGEST}
        self.green: set[str] = {HEAD}
        self.policy = Policy(auto_release=True)
        self.switched = True
        self.merged: list[tuple[str, str]] = []
        self.merge_heads: list[str] = []
        self.merge_epic: list[str] = []
        self.merge_part: list[str] = []
        # What the live epic read answers for each call, the last one kept (#5260); and its asks.
        self.epic_answers: list[str] = ["not read"]
        self.epic_asked: list[tuple[str, int, str, str]] = []
        self.updated: list[str] = []
        self.reread: list[str] = []  # merged rows read again (#5032)
        self.told: list[tuple[str, str, str]] = []
        self.noted: list[tuple[str, str, str]] = []  # pending notes, waking nothing (#4303)
        self.note_ok = True
        self.merge_answer = MERGED
        self.busy = False
        self.design_waits = False
        self.asking = False
        self.green_heads_fail = False
        self.labels: set[str] | None = set()
        self.update_ok = True
        self.verifying = False
        self.red: set[str] = set()
        self.moved: set[str] = set()
        self.unclean: set[str] = set()
        self.history: list[tuple] = []  # (pull, head, kind, key, data) each event (#3957)
        self.events: list[ReviewEvent] = []  # what ``reviews`` reads back (#3956)
        self.forgotten: list[str] = []
        self.merge_commit = ""  # what GitHub reads back as a merge's commit (#4253)
        # The checks of the commits a push replaced, by sha; ``None`` unread (#4574).
        self.replaced: dict[str, str] | None = None
        self.same: bool | None = False  # a base merge left every file alone; ``None`` unread
        self.same_asked: list[tuple[str, str, str]] = []
        # The deck's base update left only doc files changed (#5066); ``None`` unread.
        self.doc_update: bool | None = False
        self.doc_asked: list[tuple[str, str, str]] = []
        self.replaced_asked: list[tuple[str, str, str]] = []
        self.service = WorkReleaseService(
            ReleaseStore(tmp_path / "work-release.json"),
            Ports(
                switched=lambda repository: self.switched and repository == "eerovil/agentdeck",
                policy=lambda repository: self.policy,
                pulls=lambda work_id: tuple(self.pulls),
                chat=lambda work_id: "chat-a",
                read_pull=self.read_pull,
                digest=self.digest,
                green_heads=self.green_heads,
                merge=self.merge,
                epic_part=self.epic_part,
                update_branch=self.update_branch,
                reread_pull=self.reread_pull,
                tell=lambda chat, message_id, text: self.told.append((chat, message_id, text)),
                note=lambda chat, note_id, text: (
                    self.note_ok and (self.noted.append((chat, note_id, text)) or True)
                ),
                clock=lambda: self.now,
                busy=lambda work_id: self.busy,
                asking=lambda work_id: self.asking,
                design_waits=lambda work_id: self.design_waits,
                issue_labels=self.issue_labels,
                verifying=self.is_verifying,
                failed_heads=self.failed_heads,
                replaced_checks=self.replaced_checks,
                same_files=self.same_files,
                doc_base_merge=self.doc_base_merge,
                moved_heads=self.moved_heads,
                unclean_heads=self.unclean_heads,
                review_event=self.note,
                reviews=lambda pull: [event for event in self.events if event.pull == pull],
                forget_reviews=self.forgotten.append,
            ),
        )

    def note(self, pull, head, kind, key, at=None, data=None):
        """The deck's ``review_events`` table: a stored key adds nothing (#3957)."""
        if at is None:
            at = self.now
        self.history.append((pull, head, kind, key, data, at))
        if all(event.key != key for event in self.events):
            seq = len(self.events) + 1
            self.events.append(ReviewEvent(pull, head.lower(), at, kind, key, data or {}, seq))
        return True

    def passed(self, ref=PR):
        """The newest verdict on ``ref`` at any head when it is a pass, else ``None`` (#3956)."""
        verdict = newest_verdict(event for event in self.events if event.pull == ref)
        return verdict if verdict is not None and verdict.kind in ("pass", "accepted") else None

    async def read_pull(self, ref):
        return self.pulls.get(ref)

    async def digest(self, ref, head):
        return self.digests.get((ref, head), "")

    async def failed_heads(self, work_id):
        return set(self.red)

    async def same_files(self, ref, old, new):
        self.same_asked.append((ref, old, new))
        if self.same is None:
            raise OSError("no answer")
        return self.same

    async def doc_base_merge(self, ref, old, new):
        self.doc_asked.append((ref, old, new))
        return self.doc_update

    async def replaced_checks(self, ref, old, new):
        self.replaced_asked.append((ref, old, new))
        return self.replaced

    async def moved_heads(self, work_id):
        return set(self.moved)

    async def unclean_heads(self, work_id):
        return set(self.unclean)

    async def is_verifying(self, work_id):
        return self.verifying

    async def green_heads(self, work_id):
        if self.green_heads_fail:
            raise OSError("no answer")
        return set(self.green)

    async def epic_part(self, repository, number, base, pull_repository):
        self.epic_asked.append((repository, number, base, pull_repository))
        return self.epic_answers.pop(0) if len(self.epic_answers) > 1 else self.epic_answers[0]

    async def merge(self, ref, method, head, *, epic="", part=""):
        self.merged.append((ref, method))
        self.merge_epic.append(epic)
        self.merge_part.append(part)
        self.merge_heads.append(head)
        if self.merge_answer == MERGED:
            self.set(ref, state="MERGED", merge_commit=self.merge_commit)
        return self.merge_answer, "Required status check is expected"

    async def update_branch(self, ref):
        self.updated.append(ref)
        return self.update_ok

    async def reread_pull(self, ref):
        self.reread.append(ref)

    async def issue_labels(self, work_id):
        return self.labels

    def set(self, ref, **changes):
        if self.pulls[ref].state == "MERGED" and changes.get("state") == "OPEN":
            # GitHub never reopens a merged pull request; a test that does stands for a later
            # one at the same ref, which the deck has not seen merge (#5215).
            seen = self.entry.get("reread")
            if isinstance(seen, list) and ref in seen:
                seen.remove(ref)
        self.pulls[ref] = Pull(**{**self.pulls[ref].__dict__, **changes})

    @property
    def entry(self):
        return self.service.store.works.get(WORK, {})


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path)


async def passed(fake, head=HEAD, digest=DIGEST, targets=()):
    return await fake.service.on_verdict(WORK, "pass", head[:12], digest, targets)


def problems(fake):
    """What the Work's chat was told, leaving out the verdicts themselves (#2992) and the call
    to check a merge live (#3141)."""
    return [
        told for told in fake.told if ":verdict:" not in told[1] and ":live-check:" not in told[1]
    ]


def live_checks(fake):
    return [text for _chat, message_id, text in fake.told if ":live-check:" in message_id]


RX, RY = "r-" + "1" * 12, "r-" + "2" * 12
CHATS = "eerovil/review-chats"


def stamped(text, round_id):
    return f"{text}\n\n<!-- chatgpt-review -->\n<!-- review-round: {round_id} -->"


def opened(fake, head, number, round_id, pulls=(PR,), *, asked_for="", ask=True):
    """The rows a review chat's opening writes (``record_chat_review_head``), and its ask.
    ``asked_for`` is what opened it, as its body says (#4665); ``ask=False`` writes no
    ``asked`` row, as for a chat opened by an ask about another pull request."""
    fake.now += 5
    for pull in pulls:
        if ask:
            fake.note(pull, head, "asked", f"asked:{number}:{pull}", fake.now, {})
        data = {"chat": f"{CHATS}#{number}", "round": round_id}
        if asked_for:
            data["asked"] = asked_for
        fake.note(pull, head, "chat", f"chat:{CHATS}#{number}:{pull}@{head}", fake.now, data)


# --- the verdict ---


def review_waits(tmp_path, monkeypatch, mode="single"):
    from types import SimpleNamespace

    from agentdeck import work_services
    from agentdeck.wake_on import WakeOnRegistry, WakeRequest

    registry = WakeOnRegistry(tmp_path / "reviews.json")
    for number in (7, 9, 11):
        registry.add(
            WakeRequest(str(number), "session", "chat-a", "review", "eerovil/agentdeck", number)
        )

    def rounds(ids):
        assert ids == [WORK]
        if mode == "unreadable":
            raise OSError("no rounds")
        return {}

    db = SimpleNamespace(load_work_rounds=rounds)
    pulls = (PR, "other/repo#9") if mode == "multiple" else (PR,)
    monkeypatch.setattr(work_services, "work_pulls", lambda state, work: pulls)
    other = WakeOnRegistry(registry.path)

    def answer(chat, refs, work_id):
        return work_services._answer_reviews(other, None, db, chat, refs, work_id)

    return registry, answer


@pytest.mark.parametrize("mode", ["single", "multiple", "unreadable"])
async def test_release_answers_review_targets(fake, tmp_path, monkeypatch, mode):
    registry, fake.service.on_review_answer = review_waits(tmp_path, monkeypatch, mode)
    issue, pull, _ = registry.all()
    await passed(fake)
    assert {w.number for w in registry.all()} == ({11} if mode == "single" else {7, 11})
    for wait in (pull, issue) if mode == "single" else (pull,):
        assert registry.revise(wait.id, 1, expected=wait, pending_text="stale") is None


async def test_a_pass_at_the_current_head_and_diff_merges_a_tested_work_at_that_head(fake):
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    answer = await passed(fake)
    assert "review pass recorded" in answer
    # #4303: the pass at a tested head wakes nobody, but the chat hears it with its next
    # message, as one pending note; its review wait still ends, and a repeat adds no note.
    assert answered == [[PR]]
    [(chat, note_id, text)] = fake.noted
    assert chat == "chat-a" and note_id == _pass()
    assert HEAD[:12] in text and "records the pass" in text
    assert not [m for _c, m, _t in fake.told if ":verdict:" in m]
    await passed(fake)
    assert len(fake.noted) == 1
    assert fake.merged == [(PR, "merge")] and fake.merge_heads == [HEAD]
    # #5032: the deck's own merge reads the row again; no webhook may say it merged.
    assert set(fake.reread) == {PR}
    # #3141: its agent is asked once to check the merge live, on this deck's own deploy, and
    # GitHub's event for the same merge asks nothing more.
    assert len(live_checks(fake)) == 1 and '"deck_deploy"' in live_checks(fake)[0]
    asked_at = fake.entry["live_check_asked"]["at"]
    fake.now += 60
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    assert len(live_checks(fake)) == 1
    assert fake.entry["live_check_asked"]["at"] == asked_at


async def test_a_merge_read_live_with_no_webhook_reads_its_row_again_once(fake):
    """#5032 review: a merge by hand, auto-merge or the agent that sent no webhook is first
    seen by a look's own live read; that read has the cached row read again, once."""
    fake.policy = Policy(auto_release=False)
    await fake.service.evaluate(WORK)
    assert fake.reread == [], "an open pull request is not read again"
    fake.set(PR, state="MERGED")
    await fake.service.evaluate(WORK)
    assert fake.reread == [PR] and fake.merged == []
    await fake.service.evaluate(WORK)
    assert fake.reread == [PR], "once per pull request"


@pytest.mark.parametrize("port", [True, False])
async def test_a_pull_the_deck_merged_is_not_read_back_as_open_and_behind(fake, port):
    """#5215: GitHub can answer open for seconds after the deck's own merge, and a merged head
    always reads behind; a look then must neither update it nor ask its agent to merge the
    base in. The record holds with no row-refresh port too."""
    if not port:
        fake.service.ports.reread_pull = None
    await passed(fake)
    assert fake.merged == [(PR, "merge")]
    told = list(problems(fake))
    # GitHub's lagging answer, not a test reusing the ref: written past ``Fake.set``.
    fake.pulls[PR] = replace(fake.pulls[PR], state="OPEN", behind_by=2)
    fake.update_ok = False
    await fake.service.evaluate(WORK)
    assert fake.updated == [] and fake.merged == [(PR, "merge")]
    assert problems(fake) == told, "no behind-base, conflict or red message"
    # A merge GitHub's webhook announces counts the same, by hand or by the deck.
    other = "eerovil/agentdeck#10"
    fake.pulls[other] = Pull(other, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green", behind_by=2)
    await fake.service.on_pull_event(WORK, other, "closed", True)
    assert fake.updated == [] and problems(fake) == told
    assert other in fake.entry["reread"]


async def test_a_pass_whose_note_cannot_be_kept_is_sent_as_a_message_instead(fake):
    """#4303: a note the deck failed to store is not a pass the agent never hears."""
    fake.note_ok = False
    await passed(fake)
    assert fake.noted == []
    assert [m for _c, m, _t in fake.told if m == _pass()] == [_pass()]
    await passed(fake)
    assert [m for _c, m, _t in fake.told if m == _pass()] == [_pass()], "told once"


async def test_a_merge_seen_live_asks_for_a_live_check_once_nothing_is_open(fake):
    """#3141: a merge by hand, seen as GitHub's event, asks once the last pull request landed;
    a Work that merged before is never asked by a later look, and the deploy sentence follows
    where it merged."""
    other = "eerovil/site#4"
    fake.policy = Policy(auto_release=False, deploys=frozenset({"eerovil/site"}))
    fake.pulls = {other: Pull(other, "MERGED", False, HEAD, "", "", "green")}
    await fake.service.evaluate(WORK)
    assert live_checks(fake) == [], "an old merge is not a fresh one"
    fake.pulls[PR] = Pull(PR, "OPEN", True, OTHER, "MERGEABLE", "CLEAN", "green")
    await fake.service.on_pull_event(WORK, other, "closed", True)
    assert live_checks(fake) == [], "a draft next step is still open"
    fake.set(PR, state="CLOSED")
    await fake.service.on_pull_event(WORK, PR, "closed", False)
    # #4753: the release ends the chat's own waits on that merge as it tells the chat of it.
    # Only once its message is stored, and only for what merged.
    ended: list[tuple] = []
    fake.service.ports.merge_told = lambda chat, refs: ended.append((chat, refs))
    stored = fake.service.ports.tell
    fake.service.ports.tell = lambda chat, message_id, text: False
    await fake.service._ask_live_check(WORK, fake.entry, fake.policy, [other])
    assert ended == [] and live_checks(fake) == [], "refused: the chat's own wait wakes it"
    fake.service.ports.tell = stored
    await fake.service.evaluate(WORK)
    [text] = live_checks(fake)
    assert ended == [("chat-a", [other])]
    # #5032: a merge the deck did not make, seen live, has its cached row read again too.
    assert other in fake.reread and fake.merged == []
    # A draft named beside the merge keeps its chat's wait: only what landed ends one. A port
    # that fails changes nothing else.
    for landed, wanted in (([other], [other]), ((), None)):
        del ended[:]
        fake.entry["told"] = [k for k in fake.entry["told"] if not k.startswith("live-check:")]
        await fake.service._ask_live_check(
            WORK, fake.entry, fake.policy, [other, PR], landed=landed
        )
        assert ended == ([("chat-a", wanted)] if wanted else []), landed

    def failing(chat, refs):
        raise OSError("locked")

    fake.service.ports.merge_told = failing
    fake.entry["told"] = []
    await fake.service._ask_live_check(WORK, fake.entry, fake.policy, [other])
    assert fake.entry["live_check_asked"]["pulls"] == [other]
    assert other in text and "`deployment` wake-on for eerovil/site" in text
    assert "Do not read the GitHub deployments API" in text  # #3584
    assert "/live-check" in text and "`not_live`" in text
    assert "close the issue yourself" in text and "do not ask anyone" in text  # #3437
    assert "keep the issue open and carry on" in text  # #3905
    assert "left for a person" in text and "your reply's last paragraph" in text  # #4151
    # #4210: no close on unit tests alone, a 3-day cap, a read-only Mac command last, and a
    # check only a person can make rests as Waiting for a try.
    assert "Unit tests and a deploy alone" in text and "3 days" in text
    # #4466: a fix a command can judge is left to the deck's watch, and the Work closes.
    assert "register a `watch` wake-on of about 3 days" in text
    assert "record `verified` and close the issue" in text
    assert "run it now and check that run" in text  # #4309: start the path, not wait for use
    # #4320: a changed scheduled job is offered to run now, never left to its schedule, and
    # the tap or an allow-once is the ask; it must not overlap a run already going.
    assert "scheduled or nightly job, do not register a time wait for its schedule" in text
    assert "offer to run that job once now in production" in text
    assert "kubectl create job --from=cronjob/<name>" in text
    assert "post its approval link" in text
    assert "allow that run once with your question tool" in text
    assert "a Mac script marked safe included" in text  # asked even with no tap (#4320 review)
    assert "not already running" in text
    assert "read-only Mac command" in text and "last resort" in text
    assert "`needs_person`" in text and "trying it is not such a step" in text
    # #5325: a page the agent cannot open is `verified` with a note of what it did not see;
    # a person is asked only for their senses or phone, real data or another person.
    assert "only a look at a page you cannot open is left" in text
    assert "record `verified` and name in the note what you could not see" in text
    # #5329: a page the repository's guide says how to open is opened and looked at first.
    assert "open it that way and look before you record: only look, change no data" in text
    assert "voice, sound, touch or flicker on their own phone" in text
    assert "a try that changes real data or needs another person" in text
    # #3220: each pull request is told how it goes live, not the deck's way for all of them.
    said = deploy_sentence(Policy(), ["eerovil/agentdeck#3196", "eerovil/other-tool#7"])
    assert said.startswith("eerovil/agentdeck#3196: This deck deploys it")
    assert "eerovil/other-tool#7: Nothing on this host watches" in said
    # #4662: a deploy reported as a check run is waited on by its name.
    named = Policy(
        deploys=frozenset({"eerovil/site", "eerovil/blog"}),
        deploy_names=(("eerovil/site", "deploy-cloudflare"),),
    )
    said_named = deploy_sentence(named, ["eerovil/site#1", "eerovil/blog#2"])
    assert 'wake-on for eerovil/blog, eerovil/site (with `"name": "deploy-cloudflare"`) and' in (
        said_named
    )
    assert "deploy by hand is `not_live`" in said, "not a nothing_to_check and a Finish"
    # #4320: a change only a later deploy applies (a chart in another repository) is
    # redeployed now by the guide's route, not mentioned as optional; a route the agent's tools
    # refuse is asked once; a redeploy waits for a running job rather than cut it.
    assert "another repository's deploy applies it" in said
    assert "do not just mention it as a step someone could take" in said
    assert "redeploy it now through the route the repository guide gives" in said
    assert "allow that one deploy once" in said and "every production deploy is asked" in said
    # A tool that refuses production stays refused after a yes: the person makes the promote.
    assert "a yes does not make the tool do it" in said
    assert "ask the person to make that promote themselves" in said
    assert "will not cut a running job" in said
    # #4285: a deploy done by hand is asked for on the Mac, not waited for.
    assert "switch the Mac tool on" in said and "deploy script by name" in said
    # A safe script needs no tap, and a run is not proof: the live check still decides.
    assert "marked safe starts at once" in said and "`pending`" in said
    assert "Wait for the outcome, then check the change live" in said
    assert "Mac" not in said.split("eerovil/other-tool#7:")[0], "the deck's own deploy is not"


MERGE_SHA = "e" * 40


def waiting_deploys(fake, ok=True):
    """The release's ``wait_deploy`` port (#4253): each call it makes, answered ``ok``."""
    waits = []

    def wait_deploy(chat, refs, bodies, then):
        waits.append((chat, bodies, then))
        return ok

    fake.service.ports.wait_deploy = wait_deploy
    return waits


async def test_a_merge_the_deck_deploys_registers_the_deploy_wait_instead_of_asking(fake):
    """#4253: the deck registers the wait the live-check message asked for, carrying that
    request, so the chat wakes once, when it is live; GitHub's event asks nothing more."""
    waits = waiting_deploys(fake)
    fake.merge_commit = MERGE_SHA
    await passed(fake)
    assert fake.merged == [(PR, "merge")] and live_checks(fake) == []
    [(chat, bodies, then)] = waits
    assert chat == "chat-a" and bodies == [{"deck_deploy": MERGE_SHA}]
    assert then.startswith(f"AgentDeck: {PR} merged.") and "/live-check" in then
    assert "The deck registered the wait for its deploy" in then and '"deck_deploy"' not in then
    assert fake.entry["live_check_asked"]["pulls"] == [PR]
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    await fake.service.evaluate(WORK)
    assert len(waits) == 1 and live_checks(fake) == []


async def test_a_reopened_works_next_round_asks_about_its_own_merge_alone(fake):
    """#4585: once a reopen puts #9 and an unreadable #5 in an earlier round, the next
    pull request merges on its own pass, its deploy wait names it alone, and the old round's
    ask is gone from the entry."""
    from datetime import UTC, datetime

    from agentdeck import work_rounds
    from agentdeck.db import WorkRound

    waits = waiting_deploys(fake)
    fake.merge_commit = MERGE_SHA
    await passed(fake)
    assert fake.merged == [(PR, "merge")] and fake.entry["live_check_asked"]["pulls"] == [PR]
    old = "eerovil/agentdeck#5"
    new = "eerovil/agentdeck#12"
    round_ = WorkRound(datetime(2026, 11, 20, tzinfo=UTC), frozenset({PR, old}))
    fake.pulls[old] = None  # never resolved: it would hold the merge, were it counted
    fake.pulls[new] = Pull(new, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    fake.digests[(new, OTHER)] = DIGEST
    fake.green.add(OTHER)
    fake.service.ports.pulls = lambda work_id: work_rounds.current(fake.pulls, round_)
    fake.service.ports.round_of = lambda work_id: round_
    await passed(fake, head=OTHER)
    assert fake.merged == [(PR, "merge"), (new, "merge")]
    assert [then.split(" merged.")[0] for _chat, _bodies, then in waits] == [
        f"AgentDeck: {PR}",
        f"AgentDeck: {new}",
    ]
    assert PR not in waits[-1][2]
    assert fake.entry["live_check_asked"]["pulls"] == [new]
    assert fake.entry["round_seen"] == work_rounds.started_epoch(round_)


async def test_a_pull_request_open_again_merges_and_is_checked_live(fake, tmp_path):
    """#5300: #9 was closed, filed by a new round and opened again. The check takes it out
    of the earlier round, so its review pass merges it and the live check asks about it alone:
    the merged #5 stays in the earlier round."""
    from agentdeck import work_rounds
    from agentdeck.db import Db
    from agentdeck.round_checks import RoundChecks
    from agentdeck.work_router import PendingActions

    db, old = Db(tmp_path / "control.db"), "eerovil/agentdeck#5"
    db.start_work_round(WORK, [PR, old], work_rounds.REOPENED)
    waits = waiting_deploys(fake)
    fake.merge_commit = MERGE_SHA
    fake.pulls[old] = Pull(old, "MERGED", False, OTHER, "", "", "green")
    ports = fake.service.ports
    ports.round_of = lambda work_id: db.load_work_rounds()[work_id]
    ports.pulls = lambda work_id: work_rounds.current(fake.pulls, ports.round_of(work_id))
    assert not ports.pulls(WORK)

    async def live(pull):
        return fake.pulls[pull].state

    checks = RoundChecks(db, live, fake.service.evaluate, lambda: 1000.0)
    pending = PendingActions(tmp_path / "pending.json")
    for pull in (PR, old):  # a late event about the merged one brings nothing back
        checks.note(pending, pull, "reopened", "open")
        key = f"reopened-pull:{pull}"
        await checks.run(pending, key, dict(pending.entries[key]))
    assert ports.round_of(WORK).earlier == {old}
    assert fake.merged == []  # in the round again, and held for its review
    await passed(fake)
    assert fake.merged == [(PR, "merge")]
    assert fake.entry["live_check_asked"]["pulls"] == [PR]
    [(_chat, _bodies, then)] = waits
    assert PR in then and old not in then


async def test_a_hand_merge_right_after_a_reopen_is_the_new_rounds_fresh_merge(fake):
    """#4585 helper checks: the first read after a reopen clears the old round's keys before
    the merge writes its own, so the open pull request merged by hand is still checked live;
    a late delivery of the earlier round's merge asks nothing."""
    from datetime import UTC, datetime

    from agentdeck import work_rounds
    from agentdeck.db import WorkRound

    other = "eerovil/site#4"
    fake.policy = Policy(auto_release=False, deploys=frozenset({"eerovil/site"}))
    fake.pulls = {other: Pull(other, "MERGED", False, HEAD, "", "", "green")}
    fake.service.store.put(
        WORK, {"live_check_asked": {"at": 1.0, "pulls": [other]}, "merged_now": True}
    )  # the old round's, never evaluated since the reopen
    round_ = WorkRound(datetime(2026, 11, 20, tzinfo=UTC), frozenset({other}))
    fake.pulls[PR] = Pull(PR, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    fake.service.ports.pulls = lambda work_id: work_rounds.current(fake.pulls, round_)
    fake.service.ports.round_of = lambda work_id: round_
    # No look between the reopen and the merge: the merge's own read clears the old keys.
    fake.set(PR, state="MERGED")
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    [text] = live_checks(fake)
    assert PR in text and other not in text
    assert fake.entry["live_check_asked"]["pulls"] == [PR]
    await fake.service.on_pull_event(WORK, other, "closed", True)
    assert len(live_checks(fake)) == 1 and "merged_now" not in fake.entry


@pytest.mark.parametrize(
    "why", ["unwatched", "no merge commit", "refused", "two in one repo", "two watched repos"]
)
async def test_a_merge_the_deck_cannot_wait_on_is_told_as_before(fake, why):
    """#4253: a repository nothing on this host watches, a merge commit not read, a store that
    refused the wait, or two merges at once, in one repository or two watched ones (each wait
    would wake the chat to check both before the other is live): the chat waits itself."""
    site = "eerovil/site#4"
    waits = waiting_deploys(fake, ok=why != "refused")
    fake.policy = Policy(
        auto_release=False, deploys=frozenset({"eerovil/site", "eerovil/shop"})
    )
    refs = {
        "two in one repo": [site, "eerovil/site#5"],
        "two watched repos": [site, "eerovil/shop#6"],
    }.get(why, [site])
    if why == "unwatched":
        fake.policy = Policy(auto_release=False)
    fake.pulls = {
        ref: Pull(ref, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green") for ref in refs
    }
    await fake.service.evaluate(WORK)
    for ref in refs:
        sha = "" if why == "no merge commit" else MERGE_SHA
        fake.set(ref, state="MERGED", merge_commit=sha)
        await fake.service.on_pull_event(WORK, ref, "closed", True)
    await fake.service.evaluate(WORK)
    [text] = live_checks(fake)
    assert "registered the wait" not in text and fake.entry["live_check_asked"]
    assert len(waits) == (1 if why == "refused" else 0)


async def test_a_merge_in_an_auto_deploying_repository_waits_on_that_deploy(fake):
    site = "eerovil/site#4"
    waits = waiting_deploys(fake)
    fake.policy = Policy(auto_release=False, deploys=frozenset({"eerovil/site"}))
    fake.pulls = {site: Pull(site, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green")}
    await fake.service.evaluate(WORK)
    fake.set(site, state="MERGED", merge_commit=MERGE_SHA)
    await fake.service.on_pull_event(WORK, site, "closed", True)
    await fake.service.evaluate(WORK)
    assert live_checks(fake) == []
    [(_chat, bodies, _then)] = waits
    assert bodies == [{"deployment": f"eerovil/site@{MERGE_SHA}"}]


async def test_a_named_production_deploy_names_the_deploy_wait(fake):
    """#4445: ``deploy_name`` names the wait, which then counts a later deploy containing it."""
    site = "eerovil/site#4"
    waits = waiting_deploys(fake)
    fake.policy = Policy(
        auto_release=False,
        deploys=frozenset({"eerovil/site"}),
        deploy_names=(("eerovil/site", "promote/production"),),
    )
    fake.pulls = {site: Pull(site, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green")}
    await fake.service.evaluate(WORK)
    fake.set(site, state="MERGED", merge_commit=MERGE_SHA)
    await fake.service.on_pull_event(WORK, site, "closed", True)
    await fake.service.evaluate(WORK)
    [(_chat, bodies, _then)] = waits
    assert bodies == [{"deployment": f"eerovil/site@{MERGE_SHA}", "name": "promote/production"}]


def merged_files(fake, files, processes=frozenset({"web"})):
    """The release's ``pull_files`` and ``loading_processes`` ports (#4500): each pull
    request's files (``None`` unread, an exception raised), and the walk's calls."""
    walks = []

    async def pull_files(pull):
        read = files.get(pull) if isinstance(files, dict) else files
        if isinstance(read, Exception):
            raise read
        return None if read is None else set(read)

    async def loading_processes(merges):
        walks.append(merges)
        if isinstance(processes, Exception):
            raise processes
        return processes

    fake.service.ports.pull_files = pull_files
    fake.service.ports.loading_processes = loading_processes
    return walks


async def test_a_docs_only_merge_asks_for_nothing_to_check_with_no_deploy_wait(fake):
    """#4500: tests or docs alone change nothing live: no deploy wait, no probe, a close."""
    waits = waiting_deploys(fake)
    walks = merged_files(fake, {PR: {"docs/x.md", "tests/test_x.py"}})
    fake.merge_commit = MERGE_SHA
    await passed(fake)
    assert waits == [] and walks == []
    [text] = live_checks(fake)
    assert text.startswith(f"AgentDeck: {PR} merged. It changes only tests or docs")
    assert '"nothing_to_check"' in text and "/live-check" in text
    assert "close the issue yourself" in text and "keep it open and carry on" in text
    assert "left for a person to do" in text and "(#4151)" in text, "a step left keeps it open"
    assert fake.entry["live_check_asked"]["pulls"] == [PR]


@pytest.mark.parametrize(
    ("base", "epic"),
    [("epic/5236", True), ("master", False), ("epic/x", False), ("epic/5236/y", False)],
)
async def test_a_part_merged_into_an_epic_branch_finishes_with_no_deploy_wait(fake, base, epic):
    """#5238: a merge into ``epic/<n>`` is never deployed, so no deploy wait. The part is
    neither checked nor closed: it waits for the epic's release (#5269). Any other base is
    as today."""
    waits = waiting_deploys(fake)
    merged_files(fake, {PR: {"src/agentdeck/jobs.py"}})
    fake.set(PR, base=base)
    fake.merge_commit = MERGE_SHA
    await passed(fake)
    told = live_checks(fake)
    if not epic:
        assert len(waits) == 1 and "epic" not in waits[0][2]
        return
    assert waits == []
    [text] = told
    assert text.startswith(f"AgentDeck: {PR} merged into the epic branch `epic/5236`")
    assert "No deploy follows this merge" in text and "short check" not in text
    assert "nothing_to_check" not in text and "close the issue yourself" not in text
    assert "Leave the issue open and record no live check" in text
    assert "live_check_asked" not in fake.entry
    row = {"commit": MERGE_SHA, "base": "epic/5236", "branch": "epic/5236"}
    assert fake.entry["epic_wait"]["pulls"] == {PR: row}


async def test_an_epic_part_beside_a_master_merge_leaves_the_check_and_close_to_it(fake):
    """#5240 review: one message for the batch. The master merge keeps its deploy wait, the
    short check and its ``verified`` rule; the epic part is named as left out, with no
    ``nothing_to_check`` or close of its own; a draft beside it is the same."""
    epic, other, draft = "eerovil/agentdeck#7", "eerovil/agentdeck#8", "eerovil/agentdeck#9"
    waits = waiting_deploys(fake)
    merged_files(fake, {other: {"src/agentdeck/jobs.py"}, draft: {"src/a.py"}})
    fake.pulls = {
        epic: Pull(epic, "MERGED", base="epic/5236", merge_commit=MERGE_SHA),
        other: Pull(other, "MERGED", base="master", merge_commit="f" * 40),
        draft: Pull(draft, "OPEN", draft=True, base="master"),
    }
    service, entry = fake.service, fake.entry
    await service._ask_live_check(WORK, entry, fake.policy, [epic, other])
    [(_chat, bodies, then)] = waits
    assert bodies == [{"deck_deploy": "f" * 40}]
    assert then.startswith(f"AgentDeck: {other} merged.") and "short check" in then
    assert f"{epic} merged into the epic branch `epic/5236` instead" in then
    assert "leave it out of this live check" in then and "nothing_to_check" not in then
    assert entry["live_check_asked"]["pulls"] == [epic, other]
    assert list(entry["epic_wait"]["pulls"]) == [epic] and entry["check_open"]
    # #5269: the first check is not answered, so a second ask is held back, not mixed with it.
    await service._ask_live_check(WORK, entry, fake.policy, [epic, draft], landed=[epic])
    assert live_checks(fake) == [] and entry["live_deferred"]["pulls"] == [epic, draft]
    service.ports.live_answer = lambda work_id: ("verified", fake.now + 1)
    await service._ask_live_check(WORK, entry, fake.policy, [epic, draft], landed=[epic])
    [text] = live_checks(fake)
    assert f"{epic} merged into the epic branch" in text and "nothing_to_check" not in text


async def test_an_unread_base_is_read_once_and_named_in_the_message(fake):
    """#5240 review: the first read failed and a later one would find an epic base. The
    deck reads each pull request once, so the wait and the message agree: no deploy wait,
    and the message tells the agent to check the base before waiting on a deploy."""
    waits = waiting_deploys(fake)
    merged_files(fake, {PR: {"src/agentdeck/jobs.py"}})
    reads = []
    epic = Pull(PR, "MERGED", base="epic/5236", merge_commit=MERGE_SHA)

    async def read_pull(ref):
        reads.append(ref)
        return None if len(reads) == 1 else epic

    fake.service.ports.read_pull = read_pull
    await fake.service._ask_live_check(WORK, fake.entry, fake.policy, [PR])
    assert waits == []
    [text] = live_checks(fake)
    assert f"could not read {PR}: first check its base" in text
    assert "wait for none, leave it out of the live check and keep the issue open" in text


def test_a_shipped_epic_part_keeps_the_issue_open():
    from agentdeck.work_release import _epic_part_text

    text = _epic_part_text([PR], ["epic/7"], [PR])
    assert "Leave the issue open" in text and "close the issue yourself" not in text


@pytest.mark.parametrize("pulled", ["unread", "raised"])
async def test_a_merge_whose_files_are_unread_gets_the_full_live_check(fake, pulled):
    walks = merged_files(fake, None if pulled == "unread" else OSError("no answer"))
    await passed(fake)
    [text] = live_checks(fake)
    assert "Unit tests and a deploy alone" in text and walks == []


@pytest.mark.parametrize("waited", [True, False])
async def test_a_deck_code_merge_gets_the_short_check_naming_its_processes(fake, waited):
    """#4500: the deck's own code merge is checked in about 10 calls, naming the processes
    the walk at its merge commit finds, on the deck's wait or the chat's own."""
    waits = waiting_deploys(fake, ok=waited)
    files = {"src/agentdeck/jobs.py", "docs/x.md"}
    walks = merged_files(fake, {PR: files}, frozenset({"web", "runtime"}))
    fake.merge_commit = MERGE_SHA
    await passed(fake)
    assert walks == [[(MERGE_SHA, files)]]
    told = live_checks(fake)
    [text] = [waits[0][2]] if waited else told
    assert told == ([] if waited else [text])
    assert "short check of about 10 tool calls" in text
    # #5325: the short check carries the same tighter try rule.
    assert "Only a look at a page you cannot open is left: `verified`" in text
    assert "naming in the note what you could not see" in text
    assert "a staging copy with production data and a test login): open" in text
    assert "only look, change no data, and use no login the guide does not name" in text
    assert "(voice, sound, touch, flicker)" in text
    assert "the try changes real data or needs another person: `needs_person`" in text
    assert "code the runtime process loads" in text and "Unit tests and a deploy" not in text
    assert ("registered the wait" in text) is waited
    assert "Do not stage a path only real use starts" in text
    assert "record nothing yet, register a time wait with a `check` command" in text
    assert "close the issue yourself" in text and "bundled skills" not in text


async def test_a_lessons_merge_is_checked_with_the_skills_install(fake):
    merged_files(fake, {PR: {"docs/agents/lessons.md"}}, OSError("walk"))
    await passed(fake)
    [text] = live_checks(fake)
    assert "short check" in text and "deployed bundled skills at" in text
    # One deploy can carry several merges: a later commit containing this one counts.
    assert "a later master commit that contains it" in text and "--is-ancestor" in text
    assert "$AGENTDECK_DEPLOY_STATE" in text and "the poller, the deploy" not in text
    assert "could not read which process loads it" in text


async def test_another_repositorys_code_merge_keeps_the_full_live_check(fake):
    site = "eerovil/site#4"
    fake.policy = Policy(auto_release=False, deploys=frozenset({"eerovil/site"}))
    fake.pulls = {site: Pull(site, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green")}
    walks = merged_files(fake, {site: {"src/a.py"}})
    await fake.service.evaluate(WORK)
    fake.set(site, state="MERGED")
    await fake.service.on_pull_event(WORK, site, "closed", True)
    await fake.service.evaluate(WORK)
    [text] = live_checks(fake)
    assert "Unit tests and a deploy alone" in text and walks == []


@pytest.mark.parametrize(
    ("processes", "said"),
    [
        (frozenset({"web"}), None),
        (frozenset({"web", "services"}), "code the services process loads: confirm it"),
        (frozenset({"web", "runtime"}), "code the runtime process loads: confirm it"),
        (
            frozenset({"web", "services", "runtime"}),
            "code the services and runtime processes load: confirm each",
        ),
        (None, "could not read which process loads it"),
    ],
)
def test_the_short_check_names_each_process_that_loads_the_merge(processes, said):
    from agentdeck.work_release import _deck_short_text

    deploy = _deck_short_text(Policy(), [PR], [], {"scripts/deploy-live.sh"}, processes)
    assert "the poller, the deploy or a service unit" in deploy
    text = _deck_short_text(Policy(), [PR], [], {"src/a.py"}, processes)
    assert "the poller, the deploy" not in text
    if said is None:
        assert "restarted" not in text
    else:
        assert said in text


@pytest.mark.parametrize("shipped", [[PR], None])
def test_a_shipped_docs_only_merge_keeps_the_issue_open(shipped):
    """#4212's Ship now addition keeps the issue open on a docs-only merge too (#4500)."""
    from agentdeck.work_release import _docs_only_text

    text = _docs_only_text([PR], shipped)
    assert "nothing_to_check" in text and "close the issue yourself" not in text
    assert ("shipped with Ship now" if shipped else "could not read whether") in text


async def test_a_merge_github_refuses_is_told_once_and_tried_again(fake):
    fake.merge_answer = FAILED
    await passed(fake)
    await fake.service.evaluate(WORK)
    assert len(fake.merged) == 2, "tried again on the next wake"
    assert fake.reread == [], "a refused merge moved nothing"
    assert [m for _c, m, _t in problems(fake)] == [f"work-release:{WORK}:merge:{PR}@{HEAD[:12]}"]
    assert "Required status check" in problems(fake)[0][2]


async def test_an_already_merged_pull_request_is_not_told(fake):
    fake.merge_answer = ALREADY_MERGED
    assert "review pass recorded" in await passed(fake)
    assert fake.merged == [(PR, "merge")]
    # #5215: GitHub still reading it open is not believed over its own "already merged".
    assert "no open pull request" in await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]
    assert problems(fake) == []
    assert set(fake.reread) == {PR}  # #5032: merged elsewhere, still read again


async def test_merged_rereads_run_as_one_task_per_pull_request_and_swallow_failures():
    """#5032: the port returns at once; a second ask while one runs reads nothing more, a
    failed read is only logged, and a later ask reads again."""
    from agentdeck.work_services import MergedRereads

    gate = asyncio.Event()
    asked: list[tuple[str, int]] = []

    class Issues:
        async def reread_merged_pull(self, repository, number):
            asked.append((repository, number))
            await gate.wait()
            raise RuntimeError("GitHub down")

    port = MergedRereads(Issues())
    await port("Owner/Site#4")
    await port("owner/site#4")  # the same pull request, spelled otherwise
    await port("owner/site#x")  # no number: nothing to read
    await asyncio.sleep(0)
    assert asked == [("Owner/Site", 4)] and list(port.running) == ["owner/site#4"]
    gate.set()
    await asyncio.gather(*port.running.values())
    assert port.running == {}
    await port("owner/site#4")
    await asyncio.gather(*port.running.values())
    assert asked == [("Owner/Site", 4), ("owner/site", 4)]
    await MergedRereads(object())("owner/site#4")  # an issues object without the read


async def test_a_failed_reread_of_a_merged_row_leaves_the_merge_standing(fake, monkeypatch):
    """#5032: reading the row again is a courtesy; its failure is only logged."""

    async def boom(ref):
        fake.reread.append(ref)
        raise RuntimeError(ref)

    monkeypatch.setattr(fake.service.ports, "reread_pull", boom)
    await passed(fake)
    assert fake.merged == [(PR, "merge")] and set(fake.reread) == {PR}


# --- watching ---


async def test_the_release_survives_a_restart(fake, tmp_path):
    fake.green = set()
    await passed(fake)
    again = Fake(tmp_path)
    again.events = fake.events  # the review history is the deck's database, not this store
    assert again.service.passed_since(WORK, PR, HEAD, 0.0)


@pytest.mark.parametrize("checks_gate", [True, False])
async def test_a_green_commit_status_at_the_passed_head_merges_a_checks_work(fake, checks_gate):
    """#3019: Drone reports by commit status, not check suite; the status re-checks the Work.
    #3132: a Work proven by its verification job waits for its own running CI just the same."""
    fake.policy = Policy(
        auto_release=True, github_checks=frozenset({"eerovil/agentdeck"} if checks_gate else ())
    )
    fake.set(PR, checks="pending")
    await passed(fake)
    assert fake.merged == []
    assert await fake.service.evaluate(WORK) == f"{PR}'s checks are pending at {HEAD[:12]}"
    fake.set(PR, checks="green")
    # #3993: one walk of the deck per status, however many Works the release keeps.
    for number in (1, 2, 3):
        fake.service.store.works.setdefault(f"github_issue:eerovil/agentdeck#{number}", {})
    walks = []
    fake.service.ports.pulls = None  # would fail if asked once per Work
    fake.service.ports.pulls_lookup = lambda: walks.append(1) or (
        lambda work_id: (PR,) if work_id == WORK else ()
    )
    await fake.service.on_status("eerovil/agentdeck", OTHER)
    await fake.service.on_status("eerovil/other", HEAD)
    assert fake.merged == [], "another commit or repository is not this Work's"
    assert len(walks) == 2
    fake.service.ports.pulls = lambda work_id: (PR,) if work_id == WORK else ()
    await fake.service.on_status("EeroVil/AgentDeck", HEAD)
    assert fake.merged == [(PR, "merge")] and fake.merge_heads == [HEAD]


@pytest.mark.parametrize("checks_gate", [True, False])
@pytest.mark.parametrize("auto_release", [True, False])
async def test_red_checks_refuse_a_tested_work_and_tell_its_agent(fake, checks_gate, auto_release):
    """#3132: a green verification job does not stand in for the pull request's failed CI.
    #3163: nor does a Work proven by its checks, or one waiting for a person's Merge, sit on
    red checks with its agent never told."""
    fake.policy = Policy(
        auto_release=auto_release,
        github_checks=frozenset({"eerovil/agentdeck"} if checks_gate else ()),
    )
    fake.set(PR, checks="red")
    await passed(fake)
    assert fake.merged == []
    assert await fake.service.evaluate(WORK) == f"{PR}'s checks are red at {HEAD[:12]}"
    assert [m for _c, m, _t in problems(fake)] == [f"work-release:{WORK}:red:{PR}@{HEAD[:12]}"]
    assert "awaiting_merge" not in fake.entry


@pytest.mark.parametrize("required", [True, False])
async def test_a_tested_work_with_no_checks_waits_only_where_they_are_required(fake, required):
    """#3919: a job that proves only part of the suite: CI that has not reported is no pass.
    #4976 review: a Drone promote alone, green or pending, is no CI either."""
    fake.policy = Policy(
        auto_release=True, checks_required=frozenset({"eerovil/agentdeck"} if required else ())
    )
    promote = {"context": "continuous-integration/drone/promote/staging", "state": "SUCCESS"}
    fake.set(PR, checks=checks_state([promote]))
    await passed(fake)
    if not required:
        assert fake.merged == [(PR, "merge")]
        return
    assert fake.merged == []
    assert await fake.service.evaluate(WORK) == f"{PR}'s checks are none at {HEAD[:12]}"
    assert fake.entry.get("waiting_checks")
    fake.set(PR, checks="green")
    await fake.service.on_checks_done(WORK)
    assert fake.merged == [(PR, "merge")]


async def test_a_commit_status_does_not_read_a_work_its_checks_do_not_gate(fake):
    fake.policy = Policy(auto_release=True, review_only=frozenset({"eerovil/agentdeck"}))
    fake.busy = True
    await passed(fake)
    reads = []
    fake.service.ports.read_pull = reads.append  # would fail if awaited
    await fake.service.on_status("eerovil/agentdeck", HEAD)
    assert reads == []


# --- small parts ---


def test_checks_state_reads_the_rollup():
    assert checks_state([]) == "none"
    # The deck's own review check is no CI, whatever it says (#4152).
    review = {"name": CHECK_NAME, "conclusion": "FAILURE"}
    assert checks_state([review]) == "none"
    assert checks_state([review, {"name": "build", "conclusion": "SUCCESS"}]) == "green"
    assert checks_state([{"name": CHECK_NAME, "status": "IN_PROGRESS"}]) == "none"
    assert checks_state([{"conclusion": "SUCCESS"}, {"state": "SUCCESS"}]) == "green"
    assert checks_state([{"conclusion": "SUCCESS"}, {"status": "IN_PROGRESS"}]) == "pending"
    assert checks_state([{"conclusion": "FAILURE"}, {"state": "PENDING"}]) == "red"
    # #4975: a deploy is no test, whatever it says; a stuck pull request's rollup as GitHub gave it.
    promote = {
        "__typename": "StatusContext",
        "context": "continuous-integration/drone/promote/staging",
        "startedAt": "2026-12-01T13:33:00Z",
        "state": "PENDING",
    }
    tests = [
        {"__typename": "StatusContext", "context": "continuous-integration/drone/pr"},
        {"__typename": "StatusContext", "context": "continuous-integration/drone/push"},
    ]
    tests = [dict(item, state="SUCCESS") for item in tests]
    assert checks_state([*tests, promote]) == "green"
    assert pending_since([*tests, promote]) is None
    assert checks_state([*tests, dict(promote, state="FAILURE")]) == "green"
    # Deploys alone are no CI (#4976 review): pending or green, they read ``none``.
    assert checks_state([promote]) == "none"
    assert checks_state([dict(promote, state="SUCCESS")]) == "none"
    rollback = dict(promote, context="continuous-integration/drone/rollback/staging")
    assert checks_state([*tests, rollback]) == "green"
    # Only Drone's own status paths (#4976 review): a test with the word in its path counts.
    for name in ("ci/rollback/unit", "promote/e2e", "other/drone/promote/x"):
        assert checks_state([*tests, {"context": name, "state": "FAILURE"}]) == "red"
    # A check merely named for a deploy may be a test, and still counts.
    assert checks_state([{"name": "deploy", "status": "IN_PROGRESS"}, *tests]) == "pending"
    assert checks_state([{"name": "e2e/deployment", "conclusion": "FAILURE"}]) == "red"
    # GraphQL's rollup nodes carry the context as the name.
    nodes = [{"context": promote["context"], "state": "PENDING"}]
    assert checks_state(rollup_items(nodes) + tests) == "green"
    # A name merely containing the word is still a test.
    assert checks_state([{"name": "test-deployer", "status": "IN_PROGRESS"}]) == "pending"


def test_pending_since_reads_the_oldest_pending_check():
    """#4328: a stuck pull request's rollup as GitHub gave it; Drone built it in minutes and
    its push status stayed pending, so only that status's start is when the wait began."""
    rollup = [
        {
            "__typename": "StatusContext",
            "context": "continuous-integration/drone/push",
            "startedAt": "2026-11-13T14:19:55Z",
            "state": "PENDING",
        },
        {
            "__typename": "CheckRun",
            "name": CHECK_NAME,
            "startedAt": "2026-11-13T14:00:00Z",
            "status": "IN_PROGRESS",
        },
        {
            "__typename": "StatusContext",
            "context": "continuous-integration/drone/pr",
            "startedAt": "2026-11-13T14:25:02Z",
            "state": "SUCCESS",
        },
        {"name": "build", "status": "QUEUED", "startedAt": "0001-01-01T00:00:00Z"},
        {"name": "lint", "status": "IN_PROGRESS", "startedAt": "not a time"},
    ]
    assert checks_state(rollup) == "pending"
    assert pending_since(rollup) == 1794579595.0  # 2026-11-13T14:19:55Z
    assert pending_since(rollup[2:]) is None, "no pending check says when it started"
    assert pending_since([{"state": "SUCCESS", "startedAt": "2026-11-13T14:19:55Z"}]) is None
    assert pending_since(None) is None


def test_merge_outcome_and_same_commit():
    assert merge_outcome(0, "") == MERGED
    assert merge_outcome(1, "Pull request is already merged") == ALREADY_MERGED
    assert merge_outcome(1, "Head branch was modified") == FAILED
    assert same_commit(HEAD, HEAD[:7]) and not same_commit(HEAD, HEAD[:6])
    assert not same_commit("", HEAD[:7])


def test_merge_asks_github_through_the_api_so_a_ruleset_bypass_counts(monkeypatch):
    """``gh pr merge`` refuses a BLOCKED pull request before asking GitHub (#3728)."""
    from agentdeck import gh_cli, work_release

    calls: list[list[str]] = []
    pull = {
        "merged": False,
        "ref": "agent/x",
        "repo": "EeroVil/AgentDeck",
        "base": "master",
        "default": "master",
        "base_repo": "eerovil/agentdeck",
    }

    async def read(argv, **_kw):
        calls.append(list(argv))
        return 0, json.dumps(pull).encode()

    async def write(argv, **_kw):
        calls.append(list(argv))
        return 0, b"{}", b""

    monkeypatch.setattr(gh_cli, "run", read)
    monkeypatch.setattr(gh_cli, "run_once", write)
    assert asyncio.run(work_release.merge(PR, "squash", HEAD))[0] == MERGED
    assert not any("pr" in argv for argv in calls)
    assert calls[1] == [
        "gh", "api", "-X", "PUT", "repos/eerovil/agentdeck/pulls/9/merge",
        "-f", "merge_method=squash", "-f", f"sha={HEAD}",
    ]  # fmt: skip
    assert calls[2][-1] == "repos/eerovil/agentdeck/git/refs/heads/agent/x"

    # A fork's branch is not ours to delete; an already merged pull request is not merged again.
    calls.clear()
    pull["repo"] = "someone/agentdeck"
    assert asyncio.run(work_release.merge(PR, "merge", HEAD))[0] == MERGED
    assert len(calls) == 2
    calls.clear()
    pull["merged"] = True
    assert asyncio.run(work_release.merge(PR, "merge", HEAD))[0] == ALREADY_MERGED
    assert len(calls) == 1

    # An epic's release squashes whatever the project's style (#5239); a fork's branch of
    # that name, or an epic branch into another branch, keeps the project's style.
    pull.update(merged=False, ref="epic/7", repo="eerovil/agentdeck")
    for base, repo, method in [
        ("master", "eerovil/agentdeck", "squash"),
        ("epic/8", "eerovil/agentdeck", "merge"),
        ("master", "someone/agentdeck", "merge"),
    ]:
        pull.update(base=base, repo=repo)
        calls.clear()
        assert asyncio.run(work_release.merge(PR, "merge", HEAD))[0] == MERGED
        assert f"merge_method={method}" in calls[1]
    # Unread, an epic head's style is unknown, and a release merged in the wrong one cannot be
    # undone: nothing is merged, and the next event tries again. Any other pull request merges
    # in the project's style, as before.
    for blank in ({}, {"merged": False}):
        pull.clear()
        pull.update(blank)
        calls.clear()
        assert asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))[0] == FAILED
        assert len(calls) == 1
        calls.clear()
        assert asyncio.run(work_release.merge(PR, "merge", HEAD))[0] == MERGED
        assert "merge_method=merge" in calls[1]
    # A read that lacks the default branch cannot tell a release either: it waits too.
    pull.update(merged=False, ref="epic/7", repo="eerovil/agentdeck", base="master")
    pull.update(base_repo="eerovil/agentdeck")
    calls.clear()
    assert asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))[0] == FAILED
    assert len(calls) == 1
    # Read whole: it merges into the base its diff was checked against, and only that one. A
    # release retargeted after that check, even before this read, is not merged (#5242 review).
    pull.update(default="master")
    calls.clear()
    assert asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))[0] == MERGED
    assert "merge_method=squash" in calls[1]
    pull.update(base="epic/8")
    calls.clear()
    outcome, words = asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))
    assert outcome == FAILED and "now targets epic/8" in words and len(calls) == 1
    # #5261: a release keeps ``epic/<n>``; "already merged" counts only into the checked base;
    # and an ``epic/<n>`` head merges only into the current default branch, so one retargeted
    # at the same tip, or a default switched, is refused before any write.
    pull.update(base="master")
    calls.clear()
    assert asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))[0] == MERGED
    assert len(calls) == 2, "no branch delete for an epic's release"
    pull.update(merged=True, base="epic/8")
    assert asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))[0] == FAILED
    pull.update(base="master")
    assert asyncio.run(work_release.merge(PR, "merge", HEAD, epic="master"))[0] == ALREADY_MERGED
    for base, default in (("epic/9", "master"), ("trunk", "master"), ("master", "trunk")):
        pull.update(merged=False, base=base, default=default)
        calls.clear()
        outcome, words = asyncio.run(work_release.merge(PR, "merge", HEAD, epic=base))
        assert outcome == FAILED and "not the default branch" in words and len(calls) == 1


def _two_projects(tmp_path):
    """A review-only tracker project holding ``eerovil/agentdeck``'s issues and a code project
    proving its repositories by CI (#5258), as real manifests."""
    for instance, body in (
        (
            "tasks",
            '[[repos]]\nid = "agentdeck"\nholds_issues = true\nverification = "review_only"\n'
            '[[repos]]\nid = "shared"\nverification = "agentdeck_job"\n'
            '[[repos]]\nid = "mixed"\nverification = "review_only"\n'
            '[[repos]]\nid = "same"\nverification = "github_checks"\n',
        ),
        (
            "code",
            '[[repos]]\nid = "code"\nholds_issues = true\nverification = "github_checks"\n'
            '[[repos]]\nid = "lite"\nlight_review = "guarded.json"\n'
            'test_command = ["bin/check"]\ngithub_checks_required = true\n'
            '[[repos]]\nid = "shared"\nverification = "github_checks"\n'
            '[[repos]]\nid = "mixed"\nverification = "github_checks"\n'
            '[[repos]]\nid = "same"\nverification = "github_checks"\n',
        ),
        # A third project declaring neither contested repository (#5258 review round 4).
        ("other", '[[repos]]\nid = "other"\nholds_issues = true\n'),
    ):
        path = tmp_path / "instances" / instance / "poller.toml"
        path.parent.mkdir(parents=True)
        path.write_text(
            f'contract = 1\n[board]\norg = "eerovil"\nproject_number = 1\n'
            f"[capabilities]\nauto_release = {'true' if instance == 'tasks' else 'false'}\n" + body
        )


def test_a_pull_request_in_another_projects_repository_is_proven_by_that_project(tmp_path):
    """#5258: a Work's issue in a review-only tracker project, its pull request in a repository
    another project proves by its GitHub CI. The release read the tracker's policy, found no
    rule for that repository and asked for a verification job, which the job queue refused
    (#5256) as it reads the repository's own project. Every repository's test rule is now its
    own project's, the one the job queue, a rerun's allowlist and the lighter review read."""
    from agentdeck.work_release import Policies

    _two_projects(tmp_path)
    raw = release_policies(tmp_path)
    work = Policies(tmp_path)("eerovil/agentdeck")
    code = Policies(tmp_path)("eerovil/code")
    # A repository two projects declare alike keeps that rule; declared differently (a
    # verification job against CI, the review alone against CI), no reader may take the
    # weaker one, so it needs a verification job in every project (#5258 review).
    for policy in (work, code, raw["eerovil/agentdeck"], raw["eerovil/code"]):
        assert not {"eerovil/shared", "eerovil/mixed"} & (policy.github_checks | policy.review_only)
        assert "eerovil/same" in policy.github_checks
    for policy in (work, code):
        assert policy.github_checks == {"eerovil/code", "eerovil/same"}
        assert policy.review_only == {"eerovil/agentdeck"}
        # A contested repository that any project proves by CI keeps its checks too.
        assert policy.checks_required == {"eerovil/lite", "eerovil/shared", "eerovil/mixed"}
        assert policy.light("eerovil/lite") == ("guarded.json", 15, "")
        assert policy.test_command("eerovil/lite") == ("bin/check",)
        # Each repository's rule is the one every other reader takes from ``release_policies``.
        for repo in (
            "eerovil/code",
            "eerovil/shared",
            "eerovil/mixed",
            "eerovil/same",
            "eerovil/lite",
            "eerovil/agentdeck",
        ):
            own = raw[repo]
            assert (repo in policy.github_checks) == (repo in own.github_checks)
            assert (repo in policy.review_only) == (repo in own.review_only)
            assert policy.light(repo) == own.light(repo)
            assert policy.test_command(repo) == own.test_command(repo)
        # An undeclared repository still needs a verification job.
        assert "eerovil/elsewhere" not in policy.github_checks | policy.review_only
    # Only the projects declaring a contested repository list it as theirs: a start brief
    # (``work_start._merge_text``) never names another project's repositories.
    contested = {"eerovil/shared", "eerovil/mixed"}
    assert contested <= raw["eerovil/agentdeck"].checks_required
    assert contested <= raw["eerovil/code"].checks_required
    assert not contested & raw["eerovil/other"].checks_required
    assert contested <= Policies(tmp_path)("eerovil/other").checks_required
    # Who releases stays each Work's own project's.
    assert work.auto_release and not code.auto_release
    # #5344: a repository two projects review at different levels takes the stricter, both
    # one whose other rules differ and one whose rules agree; the rest keep their own level.
    # The first project read ("code") is the lighter, so the order alone would pick it.
    for instance, level in (("code", "light"), ("tasks", "normal")):
        path = tmp_path / "instances" / instance / "poller.toml"
        policy = f'[policy]\nreview_strictness = "{level}"\n[capabilities]'
        path.write_text(path.read_text().replace("[capabilities]", policy))
    levels = release_policies(tmp_path)
    assert levels["eerovil/agentdeck"].review_strictness == "normal"
    assert levels["eerovil/code"].review_strictness == "light"
    assert levels["eerovil/lite"].review_strictness == "light"
    for shared in ("eerovil/shared", "eerovil/same"):
        assert levels[shared].review_strictness == "normal"


async def test_a_work_merges_its_pull_request_in_another_project_on_that_ones_ci(fake, tmp_path):
    """#5258: a tracker Work's pull request in a CI-proven repository
    of another project waits on its checks, not on a verification job, hears when they are
    red and merges on green under the tracker's own auto release. One in a repository
    nobody declares still waits on a verification job."""
    from agentdeck.work_release import Policies

    _two_projects(tmp_path / "poller")
    fake.policy = Policies(tmp_path / "poller")("eerovil/agentdeck")
    fake.green = set()  # no verification job ran: CI alone proves it
    foreign = "eerovil/code#3"
    fake.pulls = {foreign: Pull(foreign, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "pending")}
    fake.digests = {(foreign, HEAD): DIGEST}
    await passed(fake)
    assert fake.merged == []
    assert not fake.entry.get("waiting_tests")
    assert not [text for _c, _m, text in problems(fake) if "verification" in text]
    assert "checks are pending" in await fake.service.evaluate(WORK)
    fake.set(foreign, checks="red")
    assert await fake.service.evaluate(WORK) == f"{foreign}'s checks are red at {HEAD[:12]}"
    assert [m for _c, m, _t in problems(fake)] == [f"work-release:{WORK}:red:{foreign}@{HEAD[:12]}"]
    fake.set(foreign, checks="green")
    await fake.service.on_status("eerovil/code", HEAD)
    assert fake.merged == [(foreign, "merge")]

    # Nobody declares it, or two projects declare it differently: a verification job only.
    for number, (job_only, head) in enumerate(
        (("eerovil/elsewhere", OTHER), ("eerovil/mixed", "c" * 40)), start=4
    ):
        ref = f"{job_only}#{number}"
        fake.pulls = {ref: Pull(ref, "OPEN", False, head, "MERGEABLE", "CLEAN", "green")}
        fake.digests = {(ref, head): DIGEST}
        fake.merged.clear()
        fake.entry.pop("waiting_tests", None)
        await passed(fake, head=head)
        assert fake.merged == [] and fake.entry.get("waiting_tests"), job_only

    # Declared differently with CI on one side: a green verification job still waits on
    # green checks, whether they are absent, pending or red (#5258 review, round 3).
    ref = "eerovil/mixed#5"
    head = "c" * 40
    fake.green = {head}
    for checks in ("none", "pending", "red"):
        fake.set(ref, checks=checks)
        fake.merged.clear()
        await passed(fake, head=head)
        assert fake.merged == [], checks
        assert f"checks are {checks}" in await fake.service.evaluate(WORK), checks
    fake.set(ref, checks="green")
    await fake.service.on_status("eerovil/mixed", head)
    assert fake.merged == [(ref, "merge")]


def test_release_policies_come_from_switched_manifests(tmp_path):
    path = tmp_path / "instances" / "agentdeck" / "poller.toml"
    path.parent.mkdir(parents=True)
    path.write_text(
        'contract = 1\n[board]\norg = "Eerovil"\nproject_number = 1\n'
        'spec_only_label = "spec-only"\n'
        '[policy]\nmerge_method = "squash"\n'
        "[capabilities]\nauto_release = true\n"
        '[authorization.release]\nallow = ["Review-Bot[bot]"]\n'
        '[[repos]]\nid = "agentdeck"\nholds_issues = true\n'
        '[[repos]]\nid = "review-chats"\nverification = "review_only"\n'
        '[[repos]]\nid = "site"\nauto_deploys = true\ngithub_checks_required = true\n'
        'deploy_name = "promote/production"\n'
        '[staging]\nenvironment_prefix = "staging-"\nrepos = ["site"]\n'
        'links = [{label = "Site", url = "https://{slug}.example/"},'
        ' {label = "Bad", url = "http://{slug}.example/"}]\n'
        '[testing]\nmarker = "board:test-for"\n'
    )
    policies = release_policies(tmp_path)
    policy = policies["eerovil/agentdeck"]
    assert policy.auto_release and policy.merge_method == "squash"
    assert policy.review_only == {"eerovil/review-chats"}
    from agentdeck.poller_engine.authorization import Tier

    assert policy.authorization.allows(Tier.RELEASE, "review-bot[bot]")
    assert policy.spec_only_label == "spec-only"
    assert policy.deploys == {"eerovil/site"}
    assert policy.deploy_names == (("eerovil/site", "promote/production"),)
    assert policy.checks_required == {"eerovil/site"} and policy.github_checks == set()
    # [staging] (#3180): plain-http links are dropped.
    assert policy.staging_repos == {"eerovil/site"}
    assert policy.staging.prefix == "staging-"
    assert policy.staging.links == (("Site", "https://{slug}.example/"),)
    # [testing] (#5109): the hand-over marker a Work's issue carries while a person tests it.
    assert policy.testing_marker == "board:test-for"
    assert policies["eerovil/review-chats"] is policy
    assert policy.auto_release_repos == set()
    # [policy] review_strictness (#5344): strict when unnamed or unknown; a Work's issue
    # label wins over it, and labels that do not read are reviewed strictly.
    assert policy.review_strictness == "strict"
    squash = 'merge_method = "squash"\n'
    path.write_text(path.read_text().replace(squash, squash + 'review_strictness = "Light"\n'))
    lighter = release_policies(tmp_path)
    assert lighter["eerovil/agentdeck"].review_strictness == "light"
    from agentdeck.work_release import review_strictness

    async def labels(work_id):
        return {"review:normal"} if work_id.endswith("#1") else None

    work = "github_issue:eerovil/agentdeck#{}"
    assert asyncio.run(review_strictness(work.format(1), lighter.__getitem__, labels)) == "normal"
    assert asyncio.run(review_strictness(work.format(2), lighter.__getitem__, labels)) == "strict"

    async def unlabelled(work_id):
        return set()

    assert asyncio.run(review_strictness(work.format(2), lighter.__getitem__, unlabelled)) == (
        "light"
    )
    # A policy that cannot be read never makes a review lighter.
    assert asyncio.run(review_strictness(work.format(2), {}.__getitem__, labels)) == "strict"
    # Nor does a manifest that does not parse: ``Policies`` would read it as the default.
    from agentdeck.work_release import Policies

    async def light(work_id):
        return {"review:light"}

    assert asyncio.run(review_strictness(work.format(2), Policies(tmp_path), light)) == "light"
    broken = tmp_path / "instances" / "broken" / "poller.toml"
    broken.parent.mkdir()
    broken.write_text("[policy\n")
    assert asyncio.run(review_strictness(work.format(2), Policies(tmp_path), light)) == "strict"
    broken.unlink()
    broken.parent.rmdir()
    path.write_text(path.read_text().replace('"Light"\n', '"lax"\n'))
    assert release_policies(tmp_path)["eerovil/agentdeck"].review_strictness == "strict"
    path.write_text(path.read_text().replace('review_strictness = "lax"\n', ""))
    # One repository's own switch (#4172), as the deck reads it from [[repos]].
    path.write_text(
        path.read_text()
        .replace("auto_release = true\n", "")
        .replace('id = "review-chats"\n', 'id = "review-chats"\nauto_release = true\n')
    )
    policy = release_policies(tmp_path)["eerovil/agentdeck"]
    assert not policy.auto_release and policy.auto_release_repos == {"eerovil/review-chats"}
    # Its pre-review-done checks the tests (#4326), as the router reads it from [[repos]].
    assert policy.tests_checked == set()
    path.write_text(path.read_text().replace('id = "site"\n', 'id = "site"\ncheck_tests = true\n'))
    assert release_policies(tmp_path)["eerovil/agentdeck"].tests_checked == {"eerovil/site"}
    # Lighter review (#4399): the path, the limit (15 by default) and the overlay's checkout.
    assert policy.light_review == () and policy.light("eerovil/site") is None
    path.write_text(
        path.read_text().replace(
            'id = "site"\n', 'id = "site"\nlight_review = "guarded.json"\n'
        )
    )
    (path.parent / "overlay.toml").write_text('[checkouts]\nSite = "~/robot"\n')
    policy = release_policies(tmp_path)["eerovil/agentdeck"]
    assert policy.light("Eerovil/Site") == ("guarded.json", 15, "~/robot")
    path.write_text(
        path.read_text().replace(
            'light_review = "guarded.json"\n',
            'light_review = "guarded.json"\nlight_review_limit = 4\n',
        )
    )
    (path.parent / "overlay.toml").unlink()
    policy = release_policies(tmp_path)["eerovil/agentdeck"]
    assert policy.light("eerovil/site") == ("guarded.json", 4, "")
    # A repository's own test command (#5068): a list, or a string split as a shell would;
    # a malformed one reads as none. A light head counts it and plain bin/test.sh.
    assert policy.test_command("eerovil/site") == ()
    assert policy.light_commands("eerovil/site") == (("bin/test.sh",),)
    for value, want in (
        ('["bin/test.sh", "--fast"]', ("bin/test.sh", "--fast")),
        ('"bin/test.sh --fast"', ("bin/test.sh", "--fast")),
        ("[]", ()),
        ('["bin/test.sh", ""]', ()),
        ("true", ()),
        ('"bin/test.sh \'unclosed"', ()),
    ):
        base = path.read_text()
        path.write_text(base.replace('id = "site"\n', f'id = "site"\ntest_command = {value}\n'))
        assert release_policies(tmp_path)["eerovil/agentdeck"].test_command("Eerovil/Site") == want
        path.write_text(base)
    path.write_text(
        path.read_text().replace(
            'id = "site"\n', 'id = "site"\ntest_command = "bin/test.sh --fast"\n'
        )
    )
    policy = release_policies(tmp_path)["eerovil/agentdeck"]
    assert policy.light_command("eerovil/site") == ("bin/test.sh", "--fast")
    assert policy.light_commands("eerovil/site") == (("bin/test.sh", "--fast"), ("bin/test.sh",))


def test_a_work_job_with_no_run_proves_its_work_head():
    from agentdeck.poller_engine.verification import (
        credited_head_for_work,
        credited_head_for_work_alone,
    )

    empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    snapshot = {
        "root": "/w",
        "head": HEAD,
        "staged_sha256": empty,
        "tracked_diff_sha256": empty,
        "untracked_sha256": empty,
        "untracked_count": 0,
    }
    job = {
        "purpose": "verification",
        "work_id": WORK,
        "run_id": "",
        "state": "done",
        "result_class": "success",
        "tested_workspace": snapshot,
        "verified_workspace": snapshot,
        "tested_workspaces": {"r": snapshot},
        "verified_workspaces": {"r": snapshot},
    }
    credited = credited_head_for_work_alone(job, work_id=WORK.upper())
    other = credited_head_for_work_alone(job, work_id="github_issue:eerovil/agentdeck#8")
    ordinary = credited_head_for_work_alone({**job, "purpose": ""}, work_id=WORK)
    assert credited_head_for_work(job, work_id=WORK) == "", "a card never takes a Run-less job"
    assert (credited, other, ordinary) == (HEAD, "", "")
    # Exactly bin/test.sh, passing on its own (#4401 review): the script reader takes no
    # follow-up as forgiving a failure, whatever rows sit beside it.
    from agentdeck.poller_engine import flaky
    from agentdeck.poller_engine.verification import (
        script_failed_head_for_work_alone,
        script_green_head_for_work_alone,
    )

    test = "tests/test_a.py::test_flake"
    script = {**job, "id": "s", "command": ["bin/test.sh"]}
    failed = {
        **script,
        "state": "failed",
        "result_class": "failure",
        "failures": [test],
        "failures_complete": True,
        "base_present": [test],
    }
    rerun = {
        **job,
        "id": "r",
        "follows": "s",
        "follow_kind": flaky.RERUN,
        "follow_tests": [test],
        "passed": [test],
        "failures": [],
        "failures_complete": True,
        "command": ["pytest", "-q", test],
    }
    rows = [failed, rerun]
    assert script_green_head_for_work_alone(script, work_id=WORK) == HEAD
    assert script_green_head_for_work_alone(job, work_id=WORK) == "", "another command"
    assert script_green_head_for_work_alone(failed, work_id=WORK) == ""
    # A repository's own command counts beside plain bin/test.sh where it names one (#5068).
    fast = {**script, "command": ["bin/test.sh", "--fast"]}
    both = (("bin/test.sh", "--fast"), ("bin/test.sh",))
    assert script_green_head_for_work_alone(fast, work_id=WORK) == "", "not named: not counted"
    assert script_green_head_for_work_alone(fast, work_id=WORK, commands=both) == HEAD
    assert script_green_head_for_work_alone(script, work_id=WORK, commands=both) == HEAD
    fast_red = {**failed, "command": ["bin/test.sh", "--fast"]}
    assert script_failed_head_for_work_alone(fast_red, work_id=WORK, commands=both) == HEAD
    # A bare pytest test_command: the deck's fresh-checkout rerun runs `uv run pytest -q`,
    # and that row proves or fails the light head too (#5069 review).
    bare = Policy(test_commands=(("eerovil/site", ("pytest", "-q")),))
    named = bare.light_commands("eerovil/site")
    assert named == (("pytest", "-q"), ("uv", "run", "pytest", "-q"), ("bin/test.sh",))
    uv_green = {**script, "command": ["uv", "run", "pytest", "-q"]}
    uv_red = {**failed, "command": ["uv", "run", "pytest", "-q"]}
    assert script_green_head_for_work_alone(uv_green, work_id=WORK, commands=named) == HEAD
    assert script_failed_head_for_work_alone(uv_red, work_id=WORK, commands=named) == HEAD
    assert script_failed_head_for_work_alone(failed, work_id=WORK, jobs=rows) == HEAD
    preparing = dict(failed, preparing=True)
    assert script_failed_head_for_work_alone(preparing, work_id=WORK, jobs=[preparing]) == ""
    unsettled = [*rows, {**rerun, "id": "q", "state": "running"}]
    assert script_failed_head_for_work_alone(failed, work_id=WORK, jobs=unsettled) == ""


def test_the_queue_takes_verification_for_a_work_alone(tmp_path):
    import sys

    from agentdeck.jobs import VERIFICATION, JobQueue

    pool = tmp_path / "slots"
    pool.mkdir()
    queue = JobQueue(state_dir=tmp_path / "jobs", slot_paths=[pool / "slot-0"])
    job = queue.submit(
        command=[sys.executable, "-c", "print(1)"],
        cwd=str(tmp_path),
        purpose=VERIFICATION,
        work_id=WORK,
    )
    assert job.work_id == WORK and job.run_id == ""


# --- the router hands the release what it acts on ---


async def test_the_router_hands_a_reviewer_verdict_and_pull_events_to_the_release(tmp_path):
    from agentdeck.github_webhook_log import Repository, WebhookLog
    from agentdeck.webhook_tailer import WebhookTailer
    from agentdeck.work_router import WorkRouterService

    calls = []
    dated = []  # each verdict's history key and time (#3957)

    class Release:
        async def on_verdict(self, *args, by=None, source="", at=None, stamp="", command=""):
            calls.append(("verdict", *args, by))
            dated.append((source, at))
            return "ok"

        async def on_pull_event(self, *args):
            calls.append(("pull", *args))

        async def evaluate(self, work_id):
            calls.append(("evaluate", work_id))

        async def on_checks_done(self, work_id):
            calls.append(("checks", work_id))

        async def on_label(self, work_id, label, added):
            calls.append(("label", work_id, label, added))

        async def on_status(self, repository, sha):
            calls.append(("status", repository, sha))

        async def on_unreadable_verdict(self, work_id, where, *, by, why=""):
            calls.append(("unreadable", work_id, where, by, why))
            return "told"

    root = tmp_path / "github-webhooks"
    repo = Repository(owner="eerovil", name="agentdeck")

    def deliver(delivery, event, **fields):
        payload = {"repository": {"full_name": repo.slug}, **fields}
        WebhookLog(root).append(
            body=json.dumps(payload).encode(),
            headers={"X-GitHub-Delivery": delivery, "X-GitHub-Event": event},
        )

    reviewer = {"login": "review-bot[bot]", "type": "Bot"}
    # Two verdicts in one comment are each taken (#3161), on the issue as on a pull request.
    body = (
        f"/reviewed pass {HEAD[:12]} {DIGEST} eerovil/agentdeck#9\n"
        f"/reviewed changes-needed {OTHER[:12]} eerovil/other-repo#21\n<!-- chatgpt-review -->"
    )
    deliver(
        "d0",
        "issue_comment",
        action="created",
        sender=reviewer,
        issue={"number": 7},
        comment={"body": body},
    )
    deliver(
        "d00",
        "issue_comment",
        action="created",
        sender=reviewer,
        issue={"number": 7},
        comment={"body": body + "\nLooks good.", "html_url": "https://x/7#c"},
    )
    body = f"/reviewed pass {HEAD[:12]} {DIGEST}\n<!-- chatgpt-review -->"
    deliver(
        "d1",
        "issue_comment",
        action="created",
        sender=reviewer,
        issue={"number": 9, "pull_request": {}},
        comment={"body": body, "id": 31, "created_at": "2026-11-01T10:00:00Z"},
    )
    deliver(
        "d2",
        "pull_request",
        action="closed",
        sender={"login": "x", "type": "User"},
        pull_request={"number": 9, "merged": True, "state": "closed", "head": {"sha": HEAD}},
    )
    deliver("d3", "check_suite", action="completed", check_suite={"pull_requests": [{"number": 9}]})
    # A finished run too (#3911), but not one just created.
    deliver("d3b", "check_run", action="completed", check_run={"pull_requests": [{"number": 9}]})
    deliver("d3c", "check_run", action="created", check_run={"pull_requests": [{"number": 9}]})
    deliver("d4", "issues", action="labeled", issue={"number": 7}, label={"name": "spec-only"})
    deliver("d5", "status", sha=OTHER, state="pending")
    deliver("d6", "status", sha=HEAD.upper(), state="success")
    service = WorkRouterService(
        root,
        switched=lambda repository: True,
        owner_of_issue=lambda repository, number: (
            ("chat-a", "eerovil/agentdeck#7") if number == 7 else None
        ),
        owner_of_pull=lambda repository, number: ("chat-a", "eerovil/agentdeck#7"),
        schedule=lambda message: message,
        start_review=lambda pull, work: None,
        own_logins=frozenset({"eerovil-agent"}),
        release=Release(),
    )
    await service.apply(list(WebhookTailer(root, consumer="t").deliveries()))
    assert calls[:4] == [
        ("verdict", WORK, "pass", HEAD[:12], DIGEST, ("agentdeck#9",), reviewer["login"]),
        ("verdict", WORK, "changes-needed", OTHER[:12], "", ("other-repo#21",), reviewer["login"]),
        (
            "unreadable",
            WORK,
            "https://x/7#c",
            reviewer["login"],
            "line 3: it does not start with `/reviewed`",
        ),
        ("verdict", WORK, "pass", HEAD[:12], DIGEST, (PR,), reviewer["login"]),
    ]
    assert ("pull", WORK, PR, "closed", True) in calls
    # Keyed and dated by the comment itself, so a late delivery is not the newest (#3957).
    assert dated[-1] == ("comment:31", 1793527200.0)
    assert [call for call in calls if call[0] == "checks"] == [("checks", WORK)] * 2
    assert ("label", WORK, "spec-only", True) in calls
    assert [call for call in calls if call[0] == "status"] == [
        ("status", "eerovil/agentdeck", HEAD)
    ], "a finished status is looked at; a pending one is not"


def test_merge_on_a_work_the_deck_releases_is_a_deck_merge(tmp_path):

    from test_work_actions import _ready

    from agentdeck.work_actions import plan
    from agentdeck.work_attention import operator_attention
    from agentdeck.work_story import work_status

    work = _ready()
    step = plan("merge", work, operator_attention(work, work_status(work)), deck_release=True)
    assert step.kind == "deck_merge"


def test_a_chat_bound_to_a_work_alone_may_submit_verification():
    from agentdeck.__main__ import _job_run
    from agentdeck.job_client import JobClientError

    args = SimpleNamespace(verification=True)
    assert _job_run(args, {"work_id": WORK, "run_id": ""}) == (WORK, "")
    with pytest.raises(JobClientError, match="not part of any poller Run"):
        _job_run(args, {"work_id": "", "run_id": ""})


async def test_the_deck_reviewers_verdict_reaches_the_release(fake):
    from agentdeck.web.routes_works import _deck_released_verdict

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(work_release=fake.service)))
    command = f"/reviewed pass {HEAD[:12]} {DIGEST} agentdeck#9"
    # A second line is a second verdict, answered beside the first (#3161).
    both = f"{command}\n/reviewed changes-needed {OTHER[:12]} eerovil/other#3"
    receipt = await _deck_released_verdict(request, "Eerovil/AgentDeck", 7, both)
    assert "review pass recorded" in receipt and fake.merged == [(PR, "merge")]
    assert "; the verdict names no single pull request" in receipt
    assert await _deck_released_verdict(request, "eerovil/agentdeck", 7, "/claude fix") is None
    fake.switched = False
    assert await _deck_released_verdict(request, "eerovil/agentdeck", 7, command) is None


async def test_a_verdict_on_a_pull_reviewed_before_its_work_registered_it_is_the_works(
    fake, monkeypatch
):
    """#5038: a pull request opened ready before its chat registered it is reviewed under its
    own name. Its verdict, naming no pull request, goes to the Work that registered it since,
    about that pull request, not to a "Work" of its own number that holds none."""
    from agentdeck import work_router
    from agentdeck.web.routes_works import _deck_released_verdict

    second = "eerovil/agentdeck#10"
    fake.pulls[second] = Pull(second, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    placed = {("eerovil/agentdeck", 9): ("chat-a", "eerovil/agentdeck#7")}
    monkeypatch.setattr(
        work_router, "owner_of_pull", lambda _s, repo, n: placed.get((repo.lower(), n))
    )
    state = SimpleNamespace(work_release=fake.service, app_state=object())
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    command = f"/reviewed pass {HEAD[:12]} {DIGEST}"
    receipt = await _deck_released_verdict(request, "Eerovil/AgentDeck", 9, command)
    assert "review pass recorded" in receipt and fake.passed() is not None
    assert set(fake.service.store.works) == {WORK}
    # A Work the deck does not release keeps the verdict on the pull request's own name.
    placed[("eerovil/agentdeck", 9)] = ("chat-a", "eerovil/elsewhere#7")
    receipt = await _deck_released_verdict(request, "eerovil/agentdeck", 9, command)
    assert "the verdict names no single pull request" in receipt
    # A target no Work holds is still its own Work, as before.
    placed.clear()
    receipt = await _deck_released_verdict(request, "eerovil/agentdeck", 9, command)
    assert "the verdict names no single pull request" in receipt


async def test_a_replaced_review_chats_stamped_request_verdict_answers_nothing(fake):
    """#4386 review: the deck-request path reads the stamp from the request body, so chat X's
    late ``changes-needed`` after Y opened writes nothing, and Y's own verdict is taken."""
    from agentdeck.web.routes_works import _deck_released_verdict

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(work_release=fake.service)))
    opened(fake, HEAD, 3, RX)
    opened(fake, HEAD, 4, RY)
    rows = len(fake.events)
    late = stamped(f"/reviewed changes-needed {HEAD[:12]} agentdeck#9", RX)
    receipt = await _deck_released_verdict(request, "eerovil/agentdeck", 7, late)
    assert f"{CHATS}#3" in receipt and len(fake.events) == rows and fake.told == []
    fake.now += 5
    own = stamped(f"/reviewed changes-needed {HEAD[:12]} agentdeck#9", RY)
    assert "changes needed" in await _deck_released_verdict(request, "eerovil/agentdeck", 7, own)
    assert fake.events[-1].kind == "changes"


async def test_the_deck_reviewers_findings_reach_the_works_chat_once(fake):
    """Findings on a Work the deck runs go to its agent, at most once per request (#3004)."""
    url = "https://github.com/eerovil/agentdeck/issues/7#issuecomment-1"
    for _ in range(2):
        assert await fake.service.on_findings(WORK, "abcdefgh12", "Review of #9: fix x", url)
    assert [m for _c, m, _t in fake.told] == [f"work-release:{WORK}:findings:abcdefgh12"]
    chat, _id, text = fake.told[0]
    assert chat == "chat-a" and "Review of #9: fix x" in text and url in text
    assert "check the patched code against the reported case" in text
    assert "one plausible variant per shared cause" in text
    assert "zero writes even with an earlier update pending" in text
    assert "give the assertion and result or explain the gap" in text
    assert "If no distinct variant applies, skip it" in text
    assert not fake.merged


async def test_findings_the_chats_cli_would_drop_are_sent_as_a_link(fake):
    fake.service.ports.refusal = lambda chat, text: "drops it" if "Stuck?" in text else None
    url = "https://github.com/eerovil/agentdeck/issues/7#issuecomment-2"
    assert await fake.service.on_findings(WORK, "abcdefgh13", "Stuck? fix x", url)
    text = fake.told[0][2]
    assert "Stuck?" not in text and url in text
    assert OWNER_CALL_ASK in text  # #3314: the link form still says to ask the owner
    # And still asks for the sweep and the shared cause, then the push (#4497 review).
    assert f"Fix the findings. {SIBLING_SWEEP_ASK} Then push" in text
    assert "fix the cause they share" in text
    # #5506: a fix that misses a variant costs another paid review, and a design finding still
    # waits for the owner's pick. Only a fix after a minor or no-code verdict can skip the
    # review, never one after changes-needed, whatever its size (review of a1738cb7).
    assert "A push that needs a new review costs a full paid review whatever its size." in text
    assert "An eligible fix after a minor or no-code verdict can skip that review." in text
    assert "Cover each finding's variants in this one push to avoid paying" in text
    assert "any fix beyond a minor" not in text
    # Self-contained: some messages carry the sweep without the design or rare-case asks.
    assert "not for a design finding, however it is marked" in SIBLING_SWEEP_ASK
    # Review of 674e42ff: the sweep reaches messages without EDGE_CASE_ASK, so it carries the
    # whole rare-case test: a costly, security or personal-data case is asked about first (#5732).
    assert f"nor for a rare case, one where {EDGE_CASE_TEST} (list it" in SIBLING_SWEEP_ASK
    assert "says to ask the user about is not fixed before they answer" in SIBLING_SWEEP_ASK
    assert "below" not in SIBLING_SWEEP_ASK.split("Before you push")[0]
    assert SIBLING_SWEEP_ASK in text  # #4499: and still asks for the sweep and the defaults


async def test_findings_never_carry_the_mechanism_check(fake):
    """#4596 (owner: Simplify): findings come before their verdict, and an earlier review of the
    same commit may have left a ``changes-needed`` verdict there, so a findings message never
    asks, whatever verdicts the heads hold; only a ``changes-needed`` verdict's message does."""
    third = "c" * 40
    for n, sha in enumerate((OTHER, "f" * 40)):
        data = {"text": f"Review of {PR} at {sha[:9]}: src/agentdeck/gate.py:{n} races"}
        fake.events.append(ReviewEvent(PR, sha, 1.0 + n, "findings", f"f{n}", data, n + 1))
    fake.events.append(ReviewEvent(PR, third, 3.5, "changes", "v", {}, 3))
    fake.set(PR, head=third)
    text = f"Review of {PR} at {third[:9]}: gate.py still races"
    assert await fake.service.stale_findings(WORK, text, "eerovil/agentdeck", "r3") == ""
    assert await fake.service.on_findings(WORK, "r3", text, "https://x/3")
    assert "Mechanism check" not in fake.told[-1][2]
    assert not [event for event in fake.events if event.kind == "mechanism"]


@pytest.mark.parametrize(
    "verdict, digest, asked, before",
    [
        ("changes-needed", "", True, ""),
        ("minor", DIGEST, False, ""),
        ("minor", "e" * 64, False, ""),  # the diff turned it into changes: still minor
        ("no-code", "e" * 64, False, ""),
        ("minor", "e" * 64, False, "accepted"),  # the settled round's row is marked too
        ("changes-needed", "", True, "no_code"),  # asked again at a minor head: newest decides
        # 7069239450: an earlier review of the same commit said changes-needed; this one's
        # findings ask nothing, and its own verdict decides.
        ("minor", "e" * 64, False, "old_changes"),
        ("changes-needed", "", True, "old_changes"),
    ],
)
async def test_the_mechanism_check_goes_with_a_changes_needed_verdict_only(
    fake, verdict, digest, asked, before
):
    """#4596: the reviewer sends its findings before its verdict, so a third round citing one
    file carries the mechanism check in the ``changes-needed`` verdict's message, read back from the
    findings row, and never after a ``minor`` or ``no-code`` verdict, even one the diff turned
    into changes, whose row says the reviewer's word."""

    async def pull_files(pull):
        return {"src/agentdeck/gate.py"}

    fake.service.ports.pull_files = pull_files
    for n, sha in enumerate((OTHER, "f" * 40)):
        data = {"text": f"Review of {PR} at {sha[:9]}: src/agentdeck/gate.py:{n} races"}
        fake.events.append(ReviewEvent(PR, sha, 1.0 + n, "findings", f"f{n}", data, n + 1))
    if before == "old_changes":
        fake.events.append(ReviewEvent(PR, HEAD, 2.5, "changes", "old", {}, 3))
    text = f"Review of {PR} at {HEAD[:9]}: gate.py:3 still races"
    assert await fake.service.stale_findings(WORK, text, "eerovil/agentdeck", "r3") == ""
    assert await fake.service.on_findings(WORK, "r3", text, "https://x/3")
    assert "Mechanism check" not in fake.told[-1][2]
    assert not [event for event in fake.events if event.kind == "mechanism"]
    if before and before != "old_changes":
        seq = len(fake.events) + 1
        fake.events.append(ReviewEvent(PR, HEAD, 9.0, before, f"{before}:x", {}, seq))
    told_before = len(fake.told)
    await fake.service.on_verdict(WORK, verdict, HEAD[:12], digest)
    key, told = fake.told[-1][1:]
    assert ("Mechanism check: these review findings cite `src/agentdeck/gate.py`" in told) is asked
    rows = [event for event in fake.events if event.kind == "mechanism"]
    assert len(rows) == int(asked)
    if asked:
        assert key == f"work-release:{WORK}:{rows[0].data['delivery']}" and rows[0].head == HEAD
        assert f"{PR} round 3" in told
        # Another copy of the findings asks nothing: the verdict's message claimed it.
        assert await fake.service.stale_findings(WORK, text, "eerovil/agentdeck", "r3b") == ""
        assert await fake.service.on_findings(WORK, "r3b", text, "https://x/3")
        assert fake.told[-1][1].endswith(":findings:r3b")
        assert "Mechanism check" not in fake.told[-1][2]
    else:
        changes = [e for e in fake.events if e.kind == "changes" and e.key != "old"]
        assert all(event.data.get("asked") == verdict for event in changes)
        assert bool(changes) is (digest != DIGEST)
        assert before != "accepted" or len(fake.told) == told_before  # settled: nothing told


async def test_a_design_verdict_reaches_the_works_chat_once(fake):
    """#4332: a gap asks for a fixed design, a pass to build to it."""
    url = "https://github.com/eerovil/agentdeck/issues/7#issuecomment-3"
    gap = "/claude Design review of eerovil/agentdeck#7: gap 2\n- two robots race for row 4"
    for _ in range(2):
        assert await fake.service.on_design_review(WORK, "abcdefgh15", gap, url, gap=True)
    ((chat, message_id, text),) = fake.told
    assert chat == "chat-a" and message_id == f"work-release:{WORK}:design:abcdefgh15"
    assert "found a gap" in text and "race for row 4" in text and "POST" not in text
    # #4802: an existing guard is named, not duplicated.
    assert "already covered: <file:line>, <test>" in text
    assert "**Design (withdrawn, the owner dropped it):**" in text  # #5145
    passed = "/claude Design review of eerovil/agentdeck#7: pass 4\nok"
    assert await fake.service.on_design_review(WORK, "abcdefgh16", passed, url, gap=False)
    assert "passed" in fake.told[1][2] and "build to it" in fake.told[1][2]
    assert await fake.service.on_design_review(WORK, "abcdefgh18", gap, url, gap=False, notes=True)
    assert "record the correction" in fake.told[2][2] and "Do not resubmit" in fake.told[2][2]
    assert "wait for their answer" in fake.told[2][2]
    assert "look for one the code already has" in fake.told[2][2]  # #4802 helpers
    # #4476, #4807: on a redesign the owner's answers decide, answered or not; the build
    # instruction is only for any other design, never an "otherwise" a redesign falls into.
    told = fake.told
    for said in (told[1][2], told[2][2]):
        assert OWNER_WAIT in said and "Otherwise" not in said
        assert "owner" in said
    assert "unanswered, write no code" in OWNER_WAIT and "once all are answered" in OWNER_WAIT
    assert "accepting it as is, rethinking it together or shipping now" in OWNER_WAIT
    # On a closed issue each verdict asks for nothing more here (#4675).
    for n, asks in enumerate(({"gap": True}, {"gap": False, "notes": True}, {"gap": False})):
        key = f"abcdefgh3{n}"
        assert await fake.service.on_design_review(WORK, key, gap, url, closed=True, **asks)
        said = fake.told[-1][2]
        assert "issue is closed" in said and "race for row 4" in said and "reopen" in said
        assert "POST" not in said and "start coding" not in said
        assert "Build to this" not in said
    fake.service.ports.chat = lambda work_id: None
    assert not await fake.service.on_design_review(WORK, "abcdefgh17", passed, url, gap=False)


async def test_a_design_reviewer_that_stopped_with_no_verdict_is_told_once_per_start(
    fake, tmp_path
):
    """#4458: the Work hears its design reviewer stopped, unless a verdict counted or another
    reviewer took the design; each reviewer start once, so a failed retry is told again."""
    from agentdeck.design_review import Verdicts
    from agentdeck.work_services import tell_design_dropped

    verdicts = Verdicts(tmp_path / "design-verdicts.json")
    line = {"pull": "design:eerovil/agentdeck#7", "head": "comment-5", "token": "t1"}
    for _ in range(2):  # a sweep again after a crash before the ledger write
        await tell_design_dropped(fake.service, verdicts, line, [])
    ((chat, message_id, text),) = fake.told
    assert chat == "chat-a" and message_id == f"work-release:{WORK}:design-dropped:5:t1"
    assert "stopped without a verdict" in text and "/design-review" in text
    assert "comment 5" in text

    async def closed(issue):
        return issue == "eerovil/agentdeck#7"

    # Its issue closed meanwhile: nothing to ask for (#4675).
    late = {**line, "token": "t9"}
    assert await tell_design_dropped(fake.service, verdicts, late, [], "", closed) is None
    assert len(fake.told) == 1
    # Asked again, the second reviewer stops too: told again.
    assert await tell_design_dropped(fake.service, verdicts, {**line, "token": "t2"}, [])
    # Another reviewer runs on this or a newer design, or a verdict counted: nothing.
    for head in ("comment-6", "comment-5"):
        running = [{"pull": "design:eerovil/agentdeck#7", "head": head, "token": "t4"}]
        told = await tell_design_dropped(fake.service, verdicts, {**line, "token": "t3"}, running)
        assert told is None
    # One on an older design hides nothing: its verdict would be stale (helper checks).
    running = [{"pull": "design:eerovil/agentdeck#7", "head": "comment-4", "token": "t4"}]
    assert await tell_design_dropped(fake.service, verdicts, {**line, "token": "t5"}, running)
    # A verdict on this or a newer design, pass or gap, makes the stopped one obsolete (review).
    verdicts.record("eerovil/agentdeck#7", "4", "gap")
    assert await tell_design_dropped(fake.service, verdicts, {**line, "token": "t6"}, []) is None
    for comment, verdict in (("6", "gap"), ("6", "pass"), ("5", "pass")):
        other = Verdicts(tmp_path / f"v-{comment}-{verdict}.json")
        other.record("eerovil/agentdeck#7", comment, verdict)
        assert await tell_design_dropped(fake.service, other, {**line, "token": "t3"}, []) is None
    assert await tell_design_dropped(fake.service, verdicts, {"pull": "owner/repo#7"}, []) is None
    assert len(fake.told) == 3
    for _ in range(2):
        await fake.service.on_design_dropped(WORK, "5", "t7", unconfirmed=True)
    assert len(fake.told) == 4 and "Do not retry" in fake.told[-1][2]
    assert await fake.service.on_design_dropped(WORK, "5", "t7")


async def test_a_stopped_design_reviewer_is_told_again_once_the_works_chat_is_back(fake, tmp_path):
    """#4458 helper checks: mid-move the Work's chat cannot be reached; the sweep has dropped
    the line, so the tick tries the notice again, for an hour, and once told, never again.
    Review round 5: what it holds is in a file, so a services restart loses none of it."""
    from agentdeck.design_review import Verdicts
    from agentdeck.work_services import RETELL_S, DesignDropped

    now = [1000.0]

    def made(name: str):  # a services (re)start: built afresh over the file it left
        return DesignDropped(
            fake.service, Verdicts(tmp_path / f"{name}-v.json"), tmp_path / f"{name}-d.json",
            clock=lambda: now[0],
        )

    dropped = made("v")
    chat = fake.service.ports.chat
    fake.service.ports.chat = lambda work_id: None
    line = {"pull": "design:eerovil/agentdeck#7", "head": "comment-5", "token": "t1"}
    await dropped(line, [], [line])
    dropped = made("v")  # restarted with the notice still waiting
    await dropped.retell([])
    assert not fake.told and list(dropped.unheard) == ["t1"]
    # The chat lookup or the store raising is kept for a later tick too (review).
    def broken(work_id):
        raise OSError("the store is down")

    fake.service.ports.chat = broken
    await dropped.retell([])
    assert list(dropped.unheard) == ["t1"]
    fake.service.ports.chat = chat
    await dropped.retell([])
    await dropped.retell([])
    assert len(fake.told) == 1 and not dropped.unheard
    # A queued notice made obsolete by a newer design's verdict is dropped, not told (review).
    fake.service.ports.chat = lambda work_id: None
    await dropped({**line, "token": "t9"}, [], [])
    assert "t9" in dropped.unheard
    fake.service.ports.chat = chat
    verdicts = Verdicts(tmp_path / "v-v.json")
    verdicts.record("eerovil/agentdeck#7", "6", "pass")
    await dropped.retell([{**line, "token": "late", "unconfirmed": True}])
    assert not dropped.unheard and len(fake.told) == 1
    # Two reviewers, on designs 7 and 8, stop in one sweep: only the newest is told, in either
    # order, and a retry of 7 later still knows 8 stopped (review round 4).
    for run, order in enumerate(("older first", "newer first")):
        newer = {**line, "head": "comment-8", "token": f"n{run}"}
        older = {**line, "head": "comment-7", "token": f"o{run}"}
        both = [older, newer] if order == "older first" else [newer, older]
        fake.told.clear()
        dropped = made(f"w{run}")
        for one in both:
            await dropped(one, [], both)
        assert [m for _, m, _ in fake.told] == [f"work-release:{WORK}:design-dropped:8:n{run}"]
    # Design 7's notice waits for the chat; design 8's reviewer stops meanwhile, the services
    # restarting in between each step: 7 is dropped, 8 told.
    fake.told.clear()
    fake.service.ports.chat = lambda work_id: None
    await made("r")({**older, "token": "o9"}, [], [])
    assert "o9" in made("r").unheard
    await made("r")({**newer, "token": "n9"}, [], [])
    fake.service.ports.chat = chat
    await made("r").retell([])
    assert [m for _, m, _ in fake.told] == [f"work-release:{WORK}:design-dropped:8:n9"]
    assert not made("r").unheard
    # Design 8's reviewer stopped and was told; after a restart design 7's stops: obsolete.
    await made("r")({**older, "token": "o10"}, [], [])
    assert len(fake.told) == 1 and not made("r").unheard
    # Never reached within the hour: given up, not tried forever.
    fake.told.clear()
    dropped = made("x")
    fake.service.ports.chat = lambda work_id: None
    await dropped({**line, "token": "t2"}, [], [])
    now[0] += RETELL_S
    await dropped.retell([])
    assert not dropped.unheard and not fake.told


async def test_findings_with_no_chat_to_hear_them_say_so(fake):
    fake.service.ports.chat = lambda work_id: None
    assert not await fake.service.on_findings(WORK, "abcdefgh14", "fix x", "https://x")
    assert fake.told == []


async def test_a_deck_reviewers_verdict_lands_when_its_caller_hangs_up(fake):
    """A reviewer's client that gives up cancels the request; the pass is recorded anyway (#2963).

    On 2026-10-12/13 the verdict's GitHub reads outlasted the client's 30 s, the hang-up
    cancelled them, and four clean reviews ended labelled blocked with nothing recorded.
    """
    import asyncio

    from agentdeck.web.routes_works import _deck_released_verdict

    reading = asyncio.Event()
    slow = asyncio.Event()
    plain_read = fake.read_pull

    async def read_pull(ref):
        reading.set()
        await slow.wait()
        return await plain_read(ref)

    fake.service.ports.read_pull = read_pull
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(work_release=fake.service)))
    command = f"/reviewed pass {HEAD[:12]} {DIGEST} agentdeck#9"
    caller = asyncio.create_task(_deck_released_verdict(request, "eerovil/agentdeck", 7, command))
    await reading.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    slow.set()
    for _ in range(50):
        if fake.merged:
            break
        await asyncio.sleep(0)
    assert fake.merged == [(PR, "merge")]


# --- the round-3 review fixes ---


def release_policy(**slot):
    from agentdeck.poller_engine.authorization import parse_policy

    return Policy(auto_release=True, authorization=parse_policy(slot))


async def test_a_merging_verdict_needs_a_release_tier_login(fake):
    fake.policy = release_policy(release={"allow": ["review-bot[bot]"]})
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, by="someone")
    assert "no Release tier" in answer and fake.merged == []
    answer = await fake.service.on_verdict(
        WORK, "pass", HEAD[:12], DIGEST, by="Review-Bot[bot]"
    )
    assert "review pass recorded" in answer and fake.merged == [(PR, "merge")]


async def test_the_reviewers_refused_verdict_is_told_once_per_head(fake, monkeypatch):
    """#3901: holdfast never named its reviewer at Release, and the chat, told nothing, asked
    for three reviews. A stranger's refused ``/reviewed`` still reaches nobody."""
    from agentdeck.poller_engine import authorization

    monkeypatch.setattr(authorization, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    fake.policy = release_policy(release={"allow": ["owner"]})
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, by="someone")
    for _ in range(2):
        answer = await fake.service.on_verdict(
            WORK, "pass", HEAD[:12], DIGEST, by="Review-Bot[bot]"
        )
    assert "no Release tier" in answer and fake.merged == []
    assert [m for _c, m, _t in fake.told] == [
        f"work-release:{WORK}:verdict:untrusted:review-bot[bot]:{HEAD[:12]}"
    ]
    told = fake.told[0][2]
    assert "[authorization.release]" in told and "Merge press does not" in told


@pytest.mark.parametrize(
    ("login", "verdict", "counts"),
    [
        ("review-bot[bot]", "pass", "review pass recorded"),
        ("review-bot[bot]", "changes-needed", "changes needed"),
        ("someone", "pass", "no Work tier"),
    ],
)
async def test_a_verdict_needs_only_work_where_a_person_still_merges(fake, login, verdict, counts):
    """#3157: Trailhead's reviewer holds Work only, and with ``auto_release`` off its pass cannot
    merge, so the Poller takes it at Work (#2375) and the deck must too."""
    from agentdeck.poller_engine.authorization import parse_policy

    fake.policy = Policy(
        authorization=parse_policy(
            {
                "work": {"role": "triage", "allow": ["review-bot[bot]"]},
                "release": {"role": "maintain"},
            }
        )
    )
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST, by=login)
    assert counts in answer and fake.merged == []


@pytest.mark.parametrize(
    ("verdict", "asked_at", "counts"),
    [
        ("pass", HEAD, "review pass recorded"),
        ("changes-needed", HEAD, "changes needed"),
        ("pass", OTHER, "no Release tier"),  # asked about another head
    ],
)
async def test_the_reviewer_counts_on_a_self_merging_repository_only_where_asked(
    fake, monkeypatch, verdict, asked_at, counts
):
    """#4187: the bot's verdict counts there at Work tier only for the head the deck sent it.
    No allowlist names it: being the ``[reviewers]`` account gives it Work (#2441)."""
    from agentdeck.poller_engine import authorization
    from agentdeck.poller_engine.authorization import parse_policy

    monkeypatch.setattr(authorization, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    fake.policy = Policy(
        auto_release_repos=frozenset({"eerovil/agentdeck"}),
        authorization=parse_policy({"work": {"role": "admin"}, "release": {"role": "admin"}}),
    )
    fake.note(PR, asked_at, "asked", "asked:1", 1.0, {})
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST, by="review-bot[bot]")
    assert counts in answer
    assert fake.merged == ([(PR, "merge")] if counts == "review pass recorded" else [])


async def test_one_repository_merges_on_its_own_in_a_project_that_does_not(fake, monkeypatch):
    """#4172: A robot repository merges on a pass and green tests while store waits for a press,
    and the Work-tier reviewer's pass can merge neither: robot needs Release from a login."""
    from agentdeck.poller_engine import authorization
    from agentdeck.poller_engine.authorization import parse_policy
    from agentdeck.work_release import AWAITING_MERGE

    monkeypatch.setattr(authorization, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    fake.policy = Policy(
        auto_release_repos=frozenset({"eerovil/agentdeck"}),
        authorization=parse_policy(
            {
                "work": {"role": "triage", "allow": ["review-bot[bot]"]},
                "release": {"role": "maintain"},
            }
        ),
    )
    shown = [(PR, "open", False)]  # as the Work page shows them (``_shown_pulls``)
    assert fake.service.approval(WORK, shown) == "", "no Merge offered where none is needed"
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, by="Review-Bot[bot]")
    assert "no Release tier" in answer and fake.merged == []
    told = [text for _c, key, text in fake.told if ":verdict:untrusted:" in key]
    assert len(told) == 1 and "[[repos]]" in told[0] and "[authorization.release]" not in told[0]
    # #4187: the ChatGPT review chats post as that bot, so its pass counts once it answers a
    # review the deck asked for at that very head, and only from the reviewer's account.
    fake.note(PR, HEAD, "asked", "asked:1", 1.0, {})
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, by="someone")
    assert "no Release tier" in answer and fake.merged == []
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, by="Review-Bot[bot]")
    assert "review pass recorded" in answer
    assert fake.merged == [(PR, "merge")]

    # One pull request in a repository that waits holds the Work's others for a press, and the
    # reviewer's pass there needs only Work, as before.
    store = "eerovil/store#4"
    fake.merged.clear()
    fake.set(PR, state="OPEN", head=OTHER)  # a later pull request at the same ref (#5215)
    fake.pulls[store] = Pull(store, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    fake.digests.update({(PR, OTHER): DIGEST, (store, OTHER): DIGEST})
    fake.green = {OTHER}
    shown = [(PR, "open", False), (store, "open", False)]
    assert fake.service.approval(WORK, shown) == "offered"
    answer = await fake.service.on_verdict(
        WORK, "pass", OTHER[:12], DIGEST, (store,), by="review-bot[bot]"
    )
    assert "review pass recorded" in answer
    answer = await fake.service.on_verdict(
        WORK, "pass", OTHER[:12], DIGEST, (PR,), by="review-bot[bot]"
    )
    assert "no Release tier" in answer
    await passed(fake, head=OTHER, targets=(PR,))
    assert fake.merged == [] and await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.entry["awaiting_merge"] == {PR: OTHER, store: OTHER}
    assert fake.service.approval_reason(WORK, shown) == (
        "agentdeck merges on its own, but this Work also has a pull request in"
        " store, so all of them wait for your Merge."
    )

    # A draft next step there is not yet offered, so it holds nothing (D8), and the Work page
    # offers no Merge for it while its tests still run (#4172 review).
    fake.set(store, draft=True)
    fake.green = set()
    await fake.service.evaluate(WORK)
    assert fake.merged == []
    shown = [(PR, "open", False), (store, "open", True)]
    assert fake.service.approval(WORK, shown) == ""
    assert fake.service.approval_reason(WORK, shown) == ""
    fake.green = {OTHER}
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]


def test_a_policy_merges_itself_only_when_every_pull_request_does():
    own = Policy(auto_release_repos=frozenset({"o/robot"}))
    assert own.merges_itself(["O/Robot#1", "o/robot#2"])
    assert not own.merges_itself(["o/robot#1", "o/store#2"])
    assert not own.merges_itself([]), "nothing open is no reason to skip a press"
    assert Policy(auto_release=True).merges_itself([])
    assert own.for_pulls(["o/robot#1"]).auto_release and own.for_pulls(["o/x#1"]) is own


@pytest.mark.parametrize(
    ("level", "counts"), [("admin", True), ("maintain", True), ("write", False), (None, False)]
)
async def test_release_tier_by_live_permission_at_the_role_bar(fake, level, counts):
    """A project naming no allow list: Release is ``role = "maintain"`` alone."""
    fake.policy = release_policy(release={"role": "maintain"})
    asked = []

    async def permission(repository, login):
        asked.append((repository, login))
        return level

    fake.service.ports.permission = permission
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, by="eerovil")
    assert asked == [("eerovil/agentdeck", "eerovil")]
    assert ("review pass recorded" in answer) is counts


@pytest.mark.parametrize(
    ("login", "association", "level", "counts", "looked_up"),
    [
        ("eerovil", "OWNER", "admin", True, True),
        ("helper", "COLLABORATOR", "triage", True, True),
        ("stranger", "NONE", "read", False, False),  # no relationship: no lookup
        ("reader", "CONTRIBUTOR", "read", False, True),
        ("reader", "MEMBER", "read", False, True),
        ("eerovil", "OWNER", None, False, True),  # unreadable is not a grant
        ("review-bot[bot]", "NONE", None, True, False),
    ],
)
async def test_a_comment_author_holds_work_by_role_or_allowlist(
    fake, login, association, level, counts, looked_up
):
    """#2895 review: the router forwards a comment only from a Work-tier login."""
    fake.policy = release_policy(work={"role": "triage", "allow": ["review-bot[bot]"]})
    asked = []

    async def permission(repository, who):
        asked.append((repository, who))
        return level

    fake.service.ports.permission = permission
    assert await fake.service.holds_work("Eerovil/AgentDeck", login, association) is counts
    assert bool(asked) is looked_up
    # A repository in no project (#5315): the Work's project's rules, its own permission.
    policies = {"eerovil/agentdeck": fake.policy}
    fake.service.ports.policy = lambda repository: policies.get(repository, Policy())
    asked.clear()
    holds = fake.service.holds_work
    assert await holds("x/lib", login, association, rules_of="eerovil/AgentDeck") is counts
    assert asked == ([("x/lib", login)] if looked_up else [])
    assert await holds("x/lib", login, association) is False


async def test_an_unswitched_repository_admits_no_comment_author(fake):
    fake.policy = Policy(auto_release=True)
    assert await fake.service.holds_work("eerovil/agentdeck", "eerovil", "OWNER") is False


async def test_no_authorization_slot_admits_only_the_deck_reviewer(fake):
    fake.policy = Policy(auto_release=True)
    assert "no Release tier" in await fake.service.on_verdict(
        WORK, "pass", HEAD[:12], DIGEST, by="eerovil"
    )
    assert "review pass recorded" in await fake.service.on_verdict(
        WORK, "pass", HEAD[:12], DIGEST, by=None
    )


async def test_a_merge_press_does_not_outlive_its_pull_requests(fake):
    fake.policy = Policy(auto_release=False)
    await passed(fake)
    fake.merge_answer = FAILED
    await fake.service.request_merge(WORK)
    assert fake.entry["asked"]["pulls"] == {PR: {"digest": DIGEST, "head": HEAD}}, (
        "a press stands while its merge has not landed"
    )
    fake.merge_answer = MERGED
    await fake.service.on_pull_event(WORK, PR, "synchronize", False)
    assert "asked" not in fake.entry, "cleared once what it was for landed"
    nxt = "eerovil/agentdeck#10"
    fake.pulls = {nxt: Pull(nxt, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")}
    fake.digests[(nxt, OTHER)] = DIGEST
    fake.green = {OTHER}
    await passed(fake, head=OTHER)
    assert (nxt, "merge") not in fake.merged, "the next pull request waits for its own press"


async def test_a_merge_press_covers_a_draft_open_when_it_was_pressed(fake):
    """#2901 with draft #2904, and #3320 D6: a press covers the draft open beside it, so the
    draft merges once it goes ready unchanged, with no second press."""
    fake.policy = Policy(auto_release=False)
    nxt = "eerovil/agentdeck#10"
    fake.pulls[nxt] = Pull(nxt, "OPEN", True, OTHER, "MERGEABLE", "CLEAN", "green")
    fake.digests[(nxt, OTHER)] = "e" * 64  # a press reads every open diff, drafts too (#3320)
    assert f"the deck counts {nxt}, {PR}, and it names none of them" in await passed(
        fake, targets=("other#1",)
    ), "#3127: a refusal names what the deck counts for the Work"
    await passed(fake, targets=(PR,))
    await fake.service.request_merge(WORK)
    assert fake.merged == [(PR, "merge")]
    assert set(fake.entry["asked"]["pulls"]) == {PR, nxt}, "kept for the draft it covered"
    fake.set(nxt, draft=False)
    fake.green = {OTHER}
    await passed(fake, head=OTHER, digest="e" * 64, targets=(nxt,))
    assert fake.merged == [(PR, "merge"), (nxt, "merge")], "no second press"
    assert "asked" not in fake.entry


async def test_with_no_reviewer_a_merge_press_is_the_review_pass(fake):
    """The public copy has no reviewer (#3623): a person's Merge press passes the diffs it was
    for, so the Work merges once its tests are green there, and a red head still waits."""
    fake.policy = Policy(auto_release=False)
    fake.service.ports = replace(fake.service.ports, press_is_review=True)
    fake.green = set()
    answer = await fake.service.request_merge(WORK)
    pressed = fake.passed()
    assert (pressed.head, pressed.data) == (HEAD, {"digest": DIGEST, "by": "a Merge press"})
    assert fake.merged == [] and "no review pass" not in answer
    fake.green = {HEAD}
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]


async def test_merge_when_ready_merges_once_the_same_diff_passes_and_is_green(fake):
    """#3320: pressed before the review, it needs no second press for the diff it was for."""
    fake.policy = Policy(auto_release=False)
    assert fake.service.approval(WORK) == "offered"
    answer = await fake.service.request_merge(WORK)
    assert "no review pass" in answer and fake.merged == []
    assert fake.service.approval(WORK) == "approved"
    assert fake.entry["hold"]["words"].startswith("Merge pressed; ")
    # A merge of the base: a new head with the same diff keeps the press and moves its head.
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = DIGEST
    await fake.service.evaluate(WORK)
    assert fake.entry["asked"]["pulls"][PR]["head"] == OTHER
    fake.green = {OTHER}
    await passed(fake, head=OTHER)
    assert fake.merged == [(PR, "merge")]
    assert "asked" not in fake.entry


async def test_a_press_on_a_behind_head_merges_after_its_ci_with_no_second_press(fake):
    """#3869, store#3756: pressed at Ready, the base had moved; the deck updates it, Drone
    re-tests the new head (a status, not a job), and master moving again during that run
    updates it once more. Each round the Work page says the press is armed and what it waits
    for, and the press merges the last green head."""
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    await passed(fake)
    assert fake.service.approval_waits(WORK) == "", "nothing pressed"
    fake.set(PR, merge_state="BEHIND", behind_by=1)
    answer = await fake.service.request_merge(WORK)
    assert answer.endswith("is behind its base; the deck merged the base in for a re-test")
    assert fake.updated == [PR] and fake.merged == []
    third = "c" * 40
    for head, then_behind in ((OTHER, True), (third, False)):
        # GitHub shows the update: the same diff at a new head, its CI still running.
        fake.set(PR, head=head, merge_state="BLOCKED", behind_by=0, checks="pending")
        fake.digests[(PR, head)] = DIGEST
        fake.now += 60
        await fake.service.evaluate(WORK)  # the look the update set: the pass moves to it
        assert fake.passed().head == head and fake.merged == []
        assert fake.service.approval_waits(WORK) == (
            "Merge armed: it merges with no second press once nothing holds it."
            " Now: agentdeck#9: its checks are pending."
        )
        if then_behind:
            # Master moved during the run: green, but behind again, so updated again.
            fake.set(PR, checks="green", merge_state="BEHIND", behind_by=1)
            await fake.service.on_status("eerovil/agentdeck", head)
            assert fake.updated == [PR, PR] and fake.merged == []
            assert fake.service.approval(WORK) == "approved"
    fake.set(PR, checks="green", merge_state="CLEAN")
    await fake.service.on_status("eerovil/agentdeck", third)
    assert fake.merged == [(PR, "merge")] and fake.merge_heads == [third]
    assert fake.service.approval_waits(WORK) == ""


async def test_a_press_holds_through_the_agents_fix_of_a_red_merge_queue_head(fake):
    """#4574, store#4167: pressed, the deck merged the base in, CI failed on that head and the
    agent pushed a fix. The press held, so the fix's pass and green checks merged it with no
    second press."""
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    await passed(fake)
    fake.set(PR, merge_state="BEHIND", behind_by=1)
    await fake.service.request_merge(WORK)
    assert fake.updated == [PR]
    # The base-merged head: the same diff, and its CI fails.
    fake.set(PR, head=OTHER, merge_state="BLOCKED", behind_by=0, checks="red")
    fake.digests[(PR, OTHER)] = DIGEST
    await fake.service.evaluate(WORK)
    red = [text for _chat, key, text in fake.told if ":red:" in key]
    assert len(red) == 1 and "Merge press stands through your fix" in red[0]
    # The agent's fix: a new diff. The red head it replaced is the press's own head now.
    fix, fixed = "c" * 40, "e" * 64
    fake.set(PR, head=fix, checks="pending")
    fake.digests[(PR, fix)] = fixed
    fake.replaced = {OTHER: "red"}
    await fake.service.evaluate(WORK)
    assert fake.replaced_asked == [(PR, OTHER, fix)]
    assert fake.entry["asked"]["pulls"][PR]["held"]["from"] == OTHER
    assert fake.service.approval(WORK) == "approved"
    assert fake.service.approval_cleared(WORK) == ""
    assert not [key for _chat, key, _text in fake.told if ":press-cleared:" in key]
    assert fake.service.approval_waits(WORK).startswith(
        "Merge held: CI failed after your press and the agent fixed it (agentdeck#9)."
    )
    # A pass at the old diff's digest never stands for the fix; the fix's own pass does.
    fake.set(PR, checks="green", merge_state="CLEAN")
    assert fake.merged == []
    await passed(fake, head=fix, digest=fixed)
    assert fake.merged == [(PR, "merge")] and fake.merge_heads == [fix]
    assert "asked" not in fake.entry


@pytest.mark.parametrize("same", [True, False, None])
async def test_a_press_stands_across_a_base_merge_that_left_every_file_alone(fake, same):
    """#4635: a pull request it was built on merged, so its diff shrank, and the
    agent's base merge left every file as it was. The press stands at the new diff; a merge
    not proven so, or unread, needs a new press."""
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    await passed(fake)
    fake.set(PR, checks="pending")
    await fake.service.request_merge(WORK)
    fake.same = same
    shrunk = "e" * 64
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = shrunk
    await fake.service.evaluate(WORK)
    assert fake.same_asked == [(PR, HEAD, OTHER)]
    told = [key for _chat, key, _text in fake.told if ":press-cleared:" in key]
    assert bool(told) is not bool(same)
    await passed(fake, head=OTHER, digest=shrunk)
    assert fake.merged == []
    fake.set(PR, checks="green")
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == ([OTHER] if same else [])


async def test_a_press_that_is_the_review_never_moves_to_a_new_diff(fake):
    """#4635: there the person's look was the review, so a changed diff needs a new one."""
    fake.service.ports = replace(fake.service.ports, press_is_review=True)
    fake.same = True
    assert not await fake.service._same_files(PR, HEAD, OTHER)
    assert fake.same_asked == []


async def test_a_held_press_reads_the_ci_failure_at_the_push_and_drops_on_changes(fake):
    """#4574 design review: no look saw the red base-merged head before the fix landed, so the
    failure is read when the changed diff is seen. A changes-needed review of the fix drops the
    press, even after a later push that passes."""
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    await passed(fake)
    await fake.service.request_merge(WORK)
    assert fake.merged == [(PR, "merge")]
    fake.set(PR, state="OPEN")
    fake.merged.clear()
    # A press left standing at HEAD (as if CI was still running), then the fix lands.
    entry = fake.service.store.get(WORK)
    entry["asked"] = {"at": fake.now, "pulls": {PR: {"digest": DIGEST, "head": HEAD}}}
    fake.service.store.put(WORK, entry)
    fix, fixed = "c" * 40, "e" * 64
    fake.set(PR, head=fix, checks="pending")
    fake.digests[(PR, fix)] = fixed
    fake.replaced = {OTHER: "red", HEAD: "green"}
    fake.now += 60
    await fake.service.evaluate(WORK)
    assert fake.entry["asked"]["pulls"][PR]["held"] == {
        "from": HEAD,
        "at": fake.now,
        "replaced": [HEAD, OTHER],
    }
    # The fix's review asks for changes; the agent pushes again before any look, and that
    # head passes. The press is still dropped: the changes-needed came after the hold began.
    fake.now += 60
    await fake.service.on_verdict(WORK, "changes-needed", fix[:12], "", ())
    again, digest_again = "f" * 40, "9" * 64
    fake.set(PR, head=again, checks="green")
    fake.digests[(PR, again)] = digest_again
    await passed(fake, head=again, digest=digest_again)
    assert fake.merged == [] and "asked" not in fake.entry
    assert fake.service.approval_cleared(WORK) == (
        f"Merge approval cleared: {PR}'s CI fix at {fix[:12]} did not pass review."
        " Press Merge again to merge it."
    )
    cleared = [text for _chat, key, text in fake.told if ":press-cleared:" in key]
    assert len(cleared) == 1 and "CI fix whose review asked for changes" in cleared[0]


async def test_a_held_press_drops_on_a_refusal_no_look_answered(fake):
    """#4574 design review: the fix's review escalated (``note_escalation`` writes the row and
    touches no press) and the agent's next push passes. The press is still dropped, read from
    every head's verdicts since the press."""
    fake.policy = Policy(auto_release=False)
    fake.green = set()
    await fake.service.request_merge(WORK)
    fix, again = "c" * 40, "f" * 40
    fake.set(PR, head=fix)
    fake.digests[(PR, fix)] = "e" * 64
    fake.replaced = {HEAD: "red"}
    await fake.service.evaluate(WORK)
    assert fake.service.approval(WORK) == "approved"
    fake.now += 60
    fake.note(PR, fix, "escalated", "escalated:late", fake.now, {})
    fake.set(PR, head=again)
    fake.digests[(PR, again)] = "9" * 64
    fake.green = {again}
    await passed(fake, head=again, digest="9" * 64)
    assert fake.merged == [] and "asked" not in fake.entry
    assert f"{PR}'s CI fix at {fix[:12]} did not pass review" in (
        fake.service.approval_cleared(WORK)
    )


async def held_at_fix(fake, fix="c" * 40):
    """A press held for the agent's CI fix at ``fix`` (#4574)."""
    fake.policy = Policy(auto_release=False)
    fake.green = set()
    await fake.service.request_merge(WORK)
    fake.set(PR, head=fix)
    fake.digests[(PR, fix)] = "e" * 64
    fake.replaced = {HEAD: "red"}
    fake.now += 60
    await fake.service.evaluate(WORK)
    assert fake.service.approval(WORK) == "approved"


async def test_a_held_press_and_the_fixs_verdicts(fake):
    """#4574 helper checks: an escalation the owner accepted is no refusal; a minor verdict
    keeps the press (its small fix carries the pass, the owner's choice); a changes-needed on
    the fix that arrives after the agent pushed past it still drops the press."""
    fix = "c" * 40
    await held_at_fix(fake, fix)
    fake.now += 1
    fake.note(PR, fix, "escalated", "escalated:x", fake.now, {})
    fake.now += 1
    fake.note(PR, fix, "accepted", "accepted:x", fake.now, {})
    await fake.service.evaluate(WORK)
    assert fake.service.approval(WORK) == "approved"
    await fake.service.on_verdict(WORK, "minor", fix[:12], "e" * 64, ())
    assert fake.service.approval(WORK) == "approved", "a minor fix keeps a held press"
    again = "f" * 40
    fake.set(PR, head=again)
    fake.digests[(PR, again)] = "9" * 64
    await fake.service.evaluate(WORK)
    answer = await fake.service.on_verdict(WORK, "changes-needed", fix[:12], "", ())
    assert "findings dropped" in answer
    assert "asked" not in fake.entry
    assert f"{PR}'s CI fix at {fix[:12]} did not pass review" in (
        fake.service.approval_cleared(WORK)
    )


async def test_a_refusal_before_the_hold_was_seen_still_counts(fake):
    """#4574 helper checks: the fix was refused before any look saw it. Through the live
    verdict the press goes with a line saying why; written while that path was missed, the
    look that begins the hold drops it at once."""
    fake.policy = Policy(auto_release=False)
    fake.green = set()
    await fake.service.request_merge(WORK)
    fix = "c" * 40
    fake.set(PR, head=fix)
    fake.digests[(PR, fix)] = "e" * 64
    fake.replaced = {HEAD: "red"}
    fake.now += 60
    await fake.service.on_verdict(WORK, "changes-needed", fix[:12], "", ())
    assert "asked" not in fake.entry
    assert fake.service.approval_cleared(WORK) == (
        f"Merge approval cleared: {PR}'s review at {fix[:12]} asked for changes."
        " Press Merge again to merge it."
    )
    # Pressed again, then a refusal row nobody acted on, then the look that sees the fix.
    fake.set(PR, head=HEAD)
    await fake.service.request_merge(WORK)
    fake.set(PR, head=fix)
    fake.now += 60
    fake.note(PR, fix, "escalated", "escalated:missed", fake.now, {})
    await fake.service.evaluate(WORK)
    assert "asked" not in fake.entry
    assert "CI fix at" in fake.service.approval_cleared(WORK)


async def test_the_red_message_promises_a_held_press_only_where_one_can_hold(fake):
    """#4574 helper checks: not where the press is the review (#3623), nor for a pull request
    the press does not cover."""
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    fake.service.ports.press_is_review = True
    fake.set(PR, checks="red")
    await fake.service.request_merge(WORK)
    await passed(fake)
    await fake.service.evaluate(WORK)
    red = [text for _chat, key, text in fake.told if ":red:" in key]
    assert len(red) == 1 and "Merge press stands" not in red[0]


@pytest.mark.parametrize(
    ("replaced", "failed", "press_is_review", "held"),
    [
        ({OTHER: "green", HEAD: "green"}, set(), False, False),  # not a CI fix
        (None, set(), False, False),  # unread: cleared as before
        ({OTHER: "red"}, set(), True, False),  # no reviewer would pass the fix (#3623)
        ({OTHER: "green"}, {OTHER}, False, True),  # a failed verification run there
    ],
)
async def test_which_changed_diffs_hold_a_press(fake, replaced, failed, press_is_review, held):
    """#4574: only a diff changed after CI failed on a replaced head holds the press."""
    fake.policy = Policy(auto_release=False)
    fake.service.ports.press_is_review = press_is_review
    fake.green = set()
    await fake.service.request_merge(WORK)
    fake.set(PR, head="c" * 40)
    fake.digests[(PR, "c" * 40)] = "e" * 64
    fake.replaced, fake.red = replaced, failed
    await fake.service.evaluate(WORK)
    if held:
        assert fake.service.approval(WORK) == "approved"
        assert fake.service.approval_cleared(WORK) == ""
    else:
        assert "asked" not in fake.entry
        assert fake.service.approval_cleared(WORK).endswith(
            "changed at cccccccccccc. Press Merge again to merge it."
        )


def test_the_fix_walk_reads_only_the_pull_requests_own_commits():
    """#4574 design review: a base merge brings in many base-branch commits, one of them red;
    the walk follows first parents through the pull request's own commit list, the press's
    head included, so neither the count nor the base's red commit matters."""
    pressed, merge, fix = "1" * 40, "2" * 40, "3" * 40
    base = [f"{n:040x}" for n in range(100, 115)]  # never in a pull request's commit list
    parents = {pressed: ["0" * 40], merge: [pressed, base[-1]], fix: [merge]}
    assert first_parent_walk(parents, pressed, fix) == [merge, pressed]
    assert first_parent_walk(parents, merge, fix) == [merge]
    assert first_parent_walk(parents, "4" * 40, fix) is None, "not reached: unread"
    chain = {f"{n:040x}": [f"{n - 1:040x}"] for n in range(1, 13)}
    assert first_parent_walk(chain, f"{0:040x}", f"{12:040x}") is None, "past the walk's cap"
    assert len(first_parent_walk(chain, f"{2:040x}", f"{12:040x}")) == 10


def test_rollup_items_read_check_runs_and_statuses_but_not_the_decks_review():
    """#4574 design review: GitHub Actions report check runs, Drone a status; the deck's own
    review check is no CI (#4152)."""
    nodes = [
        {"name": CHECK_NAME, "conclusion": "FAILURE", "status": "COMPLETED"},
        {"name": "build", "conclusion": None, "status": "IN_PROGRESS"},
    ]
    assert checks_state(rollup_items(nodes)) == "pending"
    assert checks_state(rollup_items([nodes[0], {"context": "drone/pr", "state": "FAILURE"}])) == (
        "red"
    )
    assert checks_state(rollup_items([nodes[0]])) == "none"
    assert checks_state(rollup_items([{"name": "test", "conclusion": "FAILURE"}])) == "red"


async def test_merge_when_ready_is_cleared_by_a_changed_diff_or_a_new_pull_request(fake):
    fake.policy = Policy(auto_release=False)
    await fake.service.request_merge(WORK)
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.green = {OTHER}
    await fake.service.evaluate(WORK)
    assert "asked" not in fake.entry and fake.service.approval(WORK) == "offered"
    line = fake.service.approval_cleared(WORK)
    assert line == (
        f"Merge approval cleared: {PR} changed at {OTHER[:12]}. Press Merge again to merge it."
    )
    # #4089: its agent went on saying the merge was armed. It hears once, however many looks.
    cleared = [text for _chat, key, text in fake.told if ":press-cleared:" in key]
    assert len(cleared) == 1 and "press Merge again" in cleared[0]
    assert f"{PR} changed at {OTHER[:12]}" in cleared[0]
    await passed(fake, head=OTHER, digest="e" * 64)
    assert fake.merged == [] and "awaiting_merge" in fake.entry, "it waits at Ready for merge"
    # A new press is for the new diff, and drops the cleared line; a pull request that joins
    # the Work after it clears it again.
    await fake.service.request_merge(WORK)
    assert fake.merged == [(PR, "merge")] and fake.service.approval_cleared(WORK) == ""
    nxt = "eerovil/agentdeck#10"
    fake.pulls = {PR: fake.pulls[PR], nxt: Pull(nxt, "OPEN", True, HEAD, "MERGEABLE", "CLEAN")}
    fake.set(PR, state="OPEN", head=HEAD)
    fake.digests[(nxt, HEAD)] = DIGEST
    fake.green = set()
    entry = fake.service.store.get(WORK)
    entry["asked"] = {PR: DIGEST}  # a press from before #3320 still counts
    fake.service.store.put(WORK, entry)
    assert fake.service.approval(WORK) == "approved"
    await fake.service.evaluate(WORK)
    assert fake.service.approval_cleared(WORK) == (
        f"Merge approval cleared: {nxt} joined the Work. Press Merge again to merge it."
    )


async def test_a_joint_round_fixed_on_two_pull_requests_says_what_holds_and_then_merges(
    fake, tmp_path
):
    """#4589: one review round found a minor fix on one pull request and a bug on the other.
    The first's fix passed with no new review and went green; the second's fixed head got its
    checklist and its agent never called ``pre-review-done``, so both sat unmerged with nothing
    telling the chat why. The idle chat now hears it once, the hold says it, and once that
    review passes both merge."""
    second, fixed = "eerovil/quarry#77", "f" * 40
    fake.pulls[second] = Pull(second, "OPEN", False, "e" * 40, "MERGEABLE", "CLEAN", "green")
    fake.digests[(second, fixed)] = DIGEST
    # The round: one chat, findings on both heads.
    old = "1" * 40
    opened(fake, old, 11, RX, pulls=(PR, second))
    for ref in (PR, second):
        fake.note(ref, old, "findings", f"answered:{ref}", fake.now, {"text": "1. bug"})
    # The minor fix on the first passed with no new review; its tests are not green yet.
    fake.now += 5
    fake.note(PR, HEAD, "checklist", f"work-event:pre-review:{PR}@{HEAD}", fake.now, {})
    fake.note(PR, HEAD, "pass", f"minor-fixed:{PR}@{HEAD}", fake.now + 1, {"digest": DIGEST})
    fake.green = set()
    # The second's fix was pushed and marked ready: its checklist waits on the agent.
    fake.set(second, head=fixed)
    fake.now += 5
    pre = f"work-event:pre-review:{second}@{fixed}"
    fake.note(second, fixed, "checklist", pre, fake.now, {"printed": True})
    # While the Work's design review runs, the review waits on that, not on pre-review-done,
    # which the design gate would refuse: nothing tells the chat to call it (#4781).
    fake.design_waits = True
    await fake.service.evaluate(WORK)
    assert [t for t in fake.told if ":pre-review:" in t[1]] == []
    assert "quarry#77: its review waits on the Work's design review" in hold_line(
        fake.entry["hold"]
    )
    fake.design_waits = None
    await fake.service.evaluate(WORK)
    assert "the design review needs attention" in hold_line(fake.entry["hold"])
    assert PRE_REVIEW_IDLE not in fake.entry
    from agentdeck import work_router
    from agentdeck.db import Db
    from agentdeck.review_pool import Pool

    database = tmp_path / "pool.db"
    Db(database).close()

    Pool(database, "codex:test")
    root = tmp_path / "streams"
    pending = work_router.pending_path(root)
    pending.write_text("{")
    fake.service.ports.design_waits = lambda work_id: work_router.design_asked(
        root, tmp_path / "ledger.json", work_id.split(":", 1)[1], fake.now, database
    )
    for _ in range(2):
        fake.now += PRE_REVIEW_GRACE_S + 1
        await fake.service.evaluate(WORK)
        assert "the design review needs attention" in hold_line(fake.entry["hold"])
        assert PRE_REVIEW_IDLE not in fake.entry
        assert not any(":pre-review:" in t[1] for t in fake.told)
    # Even with no ledger line, an uncertain post still holds the reminder.
    from agentdeck.design_review import Verdicts

    pending.unlink()
    store = Verdicts.beside(tmp_path / "ledger.json")
    issue = WORK.split(":", 1)[1]
    store.bind(issue, "70", "token", "action", "pass")
    for path in (database, None):
        database = path
        fake.now += PRE_REVIEW_GRACE_S + 1
        await fake.service.evaluate(WORK)
        assert "its review waits on the Work's design review" in hold_line(fake.entry["hold"])
        assert PRE_REVIEW_IDLE not in fake.entry
        assert not any(":pre-review:" in t[1] for t in fake.told)
    store.record(issue, "70", "pass")
    # A box opened and answered between two looks, inside a running grace (#5203 review): the
    # chat move that shows it open drops that grace, so the grace's own timer tells nothing.
    await fake.service.evaluate(WORK)
    assert fake.entry[PRE_REVIEW_IDLE]
    fake.asking = True
    await fake.service.on_tests(jobs=False)
    assert PRE_REVIEW_IDLE not in fake.entry and fake.entry["waiting_answer"] is True
    fake.asking = False
    fake.now += PRE_REVIEW_GRACE_S
    await fake.service.evaluate(WORK)
    assert [t for t in fake.told if ":pre-review:" in t[1]] == []
    # Nor while its agent waits on a person's answer in its question box (#5201): the grace
    # starts again once the box closes.
    fake.asking = True
    await fake.service.evaluate(WORK)
    fake.now += PRE_REVIEW_GRACE_S
    await fake.service.evaluate(WORK)
    assert [t for t in fake.told if ":pre-review:" in t[1]] == []
    assert "quarry#77: its review waits on its agent's pre-review-done" in hold_line(
        fake.entry["hold"]
    )
    assert fake.entry["waiting_answer"] is True
    # The answer's turn may never be read busy: the chat move that shows the box closed and
    # the chat idle looks again by itself, and a move while it is still open does not.
    looks, evaluate = [], fake.service.evaluate

    async def counted(work_id):
        looks.append(work_id)
        return await evaluate(work_id)

    fake.service.evaluate = counted
    await fake.service.on_tests(jobs=False)
    assert looks == [], "no look while the box is open"
    fake.asking = False
    await fake.service.on_tests(jobs=False)
    assert looks == [WORK] and "waiting_answer" not in fake.entry
    fake.service.evaluate = evaluate
    assert [t for t in fake.told if ":pre-review:" in t[1]] == []
    fake.now += PRE_REVIEW_GRACE_S
    await fake.service.evaluate(WORK)
    [(_c, _m, verify)] = [t for t in fake.told if ":verify:" in t[1]]
    assert "merges once it is green" in verify
    assert f"it also waits for the review of {second}" in verify
    # The hold stopped at the first's tests, yet the second's owed call is said already: the
    # message reads every pull request, not only the one the hold stopped at (#4589 review).
    [early] = [t for t in fake.told if ":pre-review:" in t[1]]
    assert f"so {PR} waits for it too" in early[2]
    # Its tests go green: the first is reviewed and green, the second's review never started.
    fake.green = {HEAD}
    await fake.service.evaluate(WORK)
    await fake.service.evaluate(WORK)
    told = [t for t in fake.told if ":pre-review:" in t[1]]
    assert len(told) == 1, "once per head"
    text = told[0][2]
    assert f"the review of {second} at {fixed[:12]} has not started" in text
    assert (
        f'`{{"pull_request": "{second}", "prepare": true}}`' in text and "/pre-review-done" in text
    )
    assert "not `review-request`" in text
    assert "checklist in this chat" in text and "Reuse that action" in text
    assert f"so {PR} waits for it too, though it is reviewed" in text
    hold = fake.entry["hold"]
    assert hold["words"] == "its review waits on its agent's pre-review-done"
    assert hold_line(hold) == "quarry#77: its review waits on its agent's pre-review-done"
    assert fake.merged == []
    # A turn mid-way owes nothing yet: the agent may be working through the checklist.
    fake.busy = True
    fake.told.clear()
    await fake.service.evaluate(WORK)
    assert fake.entry["hold"]["words"] == "its agent is still working"
    assert hold_line(fake.entry["hold"]) == (
        "its agent is still working; quarry#77: its review waits on its agent's pre-review-done"
    )
    # The agent calls it; the review runs and passes, and its tests are green: both merge.
    fake.busy = False
    fake.now += 5
    fake.note(second, fixed, "checklist_done", f"checklist-done:{second}@{fixed}", fake.now, {})
    opened(fake, fixed, 12, RY, pulls=(second,))
    await fake.service.evaluate(WORK)
    assert hold_line(fake.entry["hold"]) == "quarry#77: not reviewed at its head"
    assert not [t for t in fake.told if ":pre-review:" in t[1]]
    fake.green.add(fixed)
    fake.note(second, fixed, "pass", f"pass:{second}@{fixed}", fake.now + 1, {"digest": DIGEST})
    await fake.service.evaluate(WORK)
    assert sorted(ref for ref, _method in fake.merged) == [PR, second]


async def test_a_checklist_left_at_an_older_head_owes_no_pre_review_done(fake):
    """#4589 review: the agent is told to name the head it would review, so a checklist
    sent only for an earlier head says nothing about the current one."""
    fake.green = {HEAD}
    fake.note(PR, OTHER, "checklist", f"work-event:pre-review:{PR}@{OTHER}", fake.now, {})
    await fake.service.evaluate(WORK)
    assert not [t for t in fake.told if ":pre-review:" in t[1]]
    assert fake.entry["hold"]["words"] != "its review waits on its agent's pre-review-done"
    # Sent for this head, it is owed and said.
    fake.note(PR, HEAD, "checklist", f"work-event:pre-review:{PR}@{HEAD}", fake.now + 1, {})
    await fake.service.evaluate(WORK)
    fake.now += PRE_REVIEW_GRACE_S
    await fake.service.evaluate(WORK)
    assert len([t for t in fake.told if ":pre-review:" in t[1]]) == 1
    assert fake.entry["hold"]["words"] == "its review waits on its agent's pre-review-done"


async def test_staggered_checklists_each_hear_the_nudge_at_their_own_grace(fake):
    """#4848 review: every owed head shares one timer slot, so a second checklist first read
    idle later must not move the first one's look past its grace."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=True)
    second, fixed = "eerovil/quarry#77", "f" * 40
    fake.pulls[second] = Pull(second, "OPEN", False, fixed, "MERGEABLE", "CLEAN", "green")
    fake.digests[(second, fixed)] = DIGEST
    fake.green = {HEAD, fixed}
    fake.note(PR, HEAD, "checklist", f"{PR}@{HEAD}", fake.now, {})
    await fake.service.evaluate(WORK)
    await tick(PRE_REVIEW_GRACE_S / 2)
    fake.note(second, fixed, "checklist", f"work-event:pre-review:{second}@{fixed}", fake.now, {})
    await fake.service.evaluate(WORK)
    assert not [t for t in fake.told if ":pre-review:" in t[1]]
    await tick(PRE_REVIEW_GRACE_S / 2)
    assert [t[1].rpartition(":pre-review:")[2] for t in fake.told if ":pre-review:" in t[1]] == [
        f"{PR}@{HEAD[:12]}"
    ]
    await tick(PRE_REVIEW_GRACE_S / 2)
    assert [t[1].rpartition(":pre-review:")[2] for t in fake.told if ":pre-review:" in t[1]] == [
        f"{PR}@{HEAD[:12]}",
        f"{second}@{fixed[:12]}",
    ]


async def test_a_pre_review_done_landing_during_a_look_is_not_answered_by_the_nudge(fake):
    """#4847 helper check: the owed pull requests are read before the look's later awaits,
    so a ``pre-review-done`` recorded meanwhile is read again before the nudge goes."""
    fake.green = {HEAD}
    fake.note(PR, HEAD, "checklist", f"work-event:pre-review:{PR}@{HEAD}", fake.now, {})
    await fake.service.evaluate(WORK)
    fake.now += PRE_REVIEW_GRACE_S
    reads = fake.service._pull_waits

    async def done_meanwhile(*args, **kwargs):
        said = await reads(*args, **kwargs)
        fake.note(PR, HEAD, "checklist_done", f"checklist-done:{PR}@{HEAD}", fake.now, {})
        return said

    fake.service._pull_waits = done_meanwhile
    await fake.service.evaluate(WORK)
    assert not [t for t in fake.told if ":pre-review:" in t[1]]


async def test_a_queued_nudge_is_dropped_once_pre_review_done_lands(fake):
    """#5519: the nudge waits in the chat's queue while its turn runs; a ``pre-review-done``
    in that turn leaves nothing owed, so it is dropped before it is sent."""
    fake.green = {HEAD}
    fake.note(PR, HEAD, "checklist", f"work-event:pre-review:{PR}@{HEAD}", fake.now, {})
    await fake.service.evaluate(WORK)
    fake.now += PRE_REVIEW_GRACE_S
    await fake.service.evaluate(WORK)
    [row] = [SimpleNamespace(id=t[1]) for t in fake.told if ":pre-review:" in t[1]]
    reviews = fake.service.ports.reviews
    assert pre_review_notice_wanted(reviews, row, pooled=False)
    other = SimpleNamespace(id="work-release:x:merged:y")
    assert pre_review_notice_wanted(reviews, other, pooled=False)

    def unread(_pull):
        raise OSError("db locked")

    assert pre_review_notice_wanted(unread, row, pooled=False)  # unread: sent, never lost
    fake.note(PR, HEAD, "checklist_done", f"checklist-done:{PR}@{HEAD}", fake.now + 1, {})
    fake.note(PR, HEAD, "asked", f"asked:{PR}@{HEAD}", fake.now + 2, {})
    assert not pre_review_notice_wanted(reviews, row, pooled=False)
    # A checklist at another head owes nothing at this one either.
    older = SimpleNamespace(id=row.id.replace(f"@{HEAD[:12]}", f"@{OTHER[:12]}"))
    fake.note(PR, HEAD, "checklist", f"work-event:pre-review:{PR}@{HEAD}:2", fake.now + 3, {})
    assert pre_review_notice_wanted(reviews, row, pooled=False)
    assert not pre_review_notice_wanted(reviews, older, pooled=False)
    # Asked at HEAD, then a later head's checklist waits: HEAD's reminder owes nothing.
    fake.note(PR, HEAD, "asked", f"asked:{PR}@{HEAD}:2", fake.now + 4, {})
    fake.note(PR, OTHER, "checklist", f"work-event:pre-review:{PR}@{OTHER}", fake.now + 5, {})
    assert not pre_review_notice_wanted(reviews, row, pooled=False)
    assert pre_review_notice_wanted(reviews, older, pooled=False)


def test_a_queued_nudge_for_a_head_passed_without_an_ask_is_dropped():
    """#5519 review: a head settled by a pass (a minor fix, an owner's acceptance) with no
    checklist-done or ask owes nothing, though a later head's checklist now waits."""
    events = [
        ReviewEvent(PR, HEAD, 1.0, "checklist", "c1", {}, 1),
        ReviewEvent(PR, HEAD, 2.0, "pass", "p1", {}, 2),
        ReviewEvent(PR, OTHER, 3.0, "checklist", "c2", {"covered": True}, 3),
    ]
    reviews = lambda _pull: list(events)  # noqa: E731
    row = SimpleNamespace(id=f"work-release:{WORK}:pre-review:{PR}@{HEAD[:12]}")
    assert not pre_review_notice_wanted(reviews, row, pooled=False)
    later = SimpleNamespace(id=row.id.replace(f"@{HEAD[:12]}", f"@{OTHER[:12]}"))
    assert pre_review_notice_wanted(reviews, later, pooled=False)
    # The pass alone, with no later checklist, settles it the same way.
    assert not pre_review_notice_wanted(lambda _pull: events[:2], row, pooled=False)


def test_the_nudge_reads_history_as_the_look_does(monkeypatch):
    """#5519 review: the look resolves history only with a review pool; the delivery check
    follows the same switch, so a derived pass the look counts settles the reminder too."""
    import agentdeck.work_release as release

    seen = []
    monkeypatch.setattr(
        release.review_authority, "resolve", lambda events: seen.append(1) or list(events)
    )
    events = [ReviewEvent(PR, HEAD, 1.0, "checklist", "c1", {}, 1)]
    row = SimpleNamespace(id=f"work-release:{WORK}:pre-review:{PR}@{HEAD[:12]}")
    assert pre_review_notice_wanted(lambda _pull: events, row, pooled=False)
    assert seen == []
    assert pre_review_notice_wanted(lambda _pull: events, row, pooled=True)
    assert seen == [1]


def test_the_nudge_is_sent_when_the_real_review_table_is_unread(tmp_path, monkeypatch):
    """#5519 review: the production reader must raise on a failed read; the plain read answers
    no events, which would cancel a reminder still owed."""
    import sqlite3

    from agentdeck.db import Db

    db = Db(tmp_path / "control.db")
    db.append_review_event(PR, HEAD, "checklist", "c1", 1.0)
    row = SimpleNamespace(id=f"work-release:{WORK}:pre-review:{PR}@{HEAD[:12]}")
    assert pre_review_notice_wanted(db.review_events_or_raise, row, pooled=False)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "_query", lambda *_a, **_k: [])
    monkeypatch.setattr(db, "_query_or_raise", broken)
    assert db.review_events(PR) == []  # the plain read hides the failure
    assert pre_review_notice_wanted(db.review_events_or_raise, row, pooled=False)
    monkeypatch.undo()
    db.append_review_event(PR, HEAD, "asked", "a1", 2.0)
    assert not pre_review_notice_wanted(db.review_events_or_raise, row, pooled=False)


async def test_a_labelled_work_is_not_told_it_owes_pre_review_done(fake):
    """#4589 review: a holding label keeps the Work quiet, as the hold itself stops there; so
    does its agent's turn. Once neither holds, the owed call is said; not within
    ``PRE_REVIEW_GRACE_S`` of the first look that read the chat idle, which a look can do
    before the turn reading the checklist shows (#4847), but by a look of its own once the
    grace is over. The grace runs from that look, not the checklist's note: a checklist
    queued behind a long turn reaches the chat only as it ends."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=True, spec_only_label="spec-only")
    fake.green = {HEAD}
    fake.note(PR, HEAD, "checklist", f"work-event:pre-review:{PR}@{HEAD}", fake.now, {})
    fake.now += 10 * PRE_REVIEW_GRACE_S
    fake.labels = {"agent", "spec-only"}
    await fake.service.evaluate(WORK)
    fake.busy = True
    await fake.service.evaluate(WORK)
    fake.labels = {"agent"}
    await fake.service.evaluate(WORK)
    assert not [t for t in fake.told if ":pre-review:" in t[1]]
    fake.busy = False
    await fake.service.evaluate(WORK)
    assert not [t for t in fake.told if ":pre-review:" in t[1]]
    # A look that reads the chat busy within the grace starts it again.
    await tick(PRE_REVIEW_GRACE_S / 2)
    fake.busy = True
    await fake.service.evaluate(WORK)
    fake.busy = False
    await fake.service.evaluate(WORK)
    # A longer timed look held for the Work neither delays nor replaces the grace's own.
    fake.service._look_later(WORK, 30 * PRE_REVIEW_GRACE_S)
    due = sorted(t[0] for t in timers if not t[2])
    assert fake.now + PRE_REVIEW_GRACE_S in due and fake.now + 30 * PRE_REVIEW_GRACE_S in due
    await tick(PRE_REVIEW_GRACE_S - 1)
    assert not [t for t in fake.told if ":pre-review:" in t[1]]
    await tick(1)
    assert len([t for t in fake.told if ":pre-review:" in t[1]]) == 1


async def test_a_sibling_whose_push_changed_its_passed_diff_is_named_as_awaiting_review(fake):
    """#4589 review: an older pass carries only to the same diff. A push that changed it
    needs a new review, so the call to verify the other pull request names it; the same diff
    (a base update) or an unread one is not named."""
    fake.policy = Policy(auto_release=True)
    fake.service.ports.rerun_verification = None
    other, old, new = "eerovil/quarry#77", "d" * 40, "e" * 40
    fake.pulls[other] = Pull(other, "OPEN", False, new, "MERGEABLE", "CLEAN", "none")
    fake.note(other, old, "pass", f"pass:{other}@{old}", fake.now, {"digest": DIGEST})
    fake.note(PR, HEAD, "pass", f"pass:{PR}@{HEAD}", fake.now, {"digest": DIGEST})
    fake.green = set()

    async def verify_text():
        fake.told.clear()
        fake.entry.get("told", []).clear()
        await fake.service.evaluate(WORK)
        [text] = [t for _c, m, t in fake.told if ":verify:" in m]
        return text

    fake.digests[(other, new)] = "changed"
    assert f"it also waits for the review of {other}" in await verify_text()
    fake.digests[(other, new)] = DIGEST
    assert "also waits for the review" not in await verify_text()
    fake.digests[(other, new)] = ""
    assert "also waits for the review" not in await verify_text()


async def test_a_hold_names_what_each_pull_request_lacks(fake):
    """#4089: a Work of several pull requests said "not reviewed at its head", or only that its
    agent was working, and never which one. Reviewed, green ones say nothing."""
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/store"}))
    second, third, fourth = "eerovil/quarry#77", "eerovil/store#3849", "eerovil/quarry#76"
    fake.pulls = {
        PR: fake.pulls[PR],
        second: Pull(second, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "none"),
        third: Pull(third, "OPEN", False, "c" * 40, "MERGEABLE", "CLEAN", "pending"),
        fourth: Pull(fourth, "OPEN", False, "e" * 40, "MERGEABLE", "CLEAN", "none"),
    }
    for ref, pull in fake.pulls.items():
        fake.digests[(ref, pull.head)] = DIGEST
    for ref in (PR, third, fourth):
        head = fake.pulls[ref].head
        fake.note(ref, head, "pass", f"pass:{ref}", fake.now, {"digest": DIGEST})
    fake.busy = True
    await fake.service.evaluate(WORK)
    hold = fake.entry["hold"]
    assert hold["words"] == "its agent is still working"
    assert hold_line(hold) == (
        "its agent is still working; quarry#76: tests are not green; quarry#77: not reviewed;"
        " store#3849: checks are pending"
    )
    # The reason names one of them: its own words stand for it, with no second line on it.
    fake.busy = False
    await fake.service.evaluate(WORK)
    assert hold_line(fake.entry["hold"]) == (
        "quarry#76: no test run started; quarry#77: not reviewed; store#3849: checks are pending"
    )
    # A failed read of the tests leaves only them out, and a draft says so.
    fake.green_heads_fail = True
    fake.set(second, draft=True)
    waits = await fake.service._pull_waits(WORK, fake.policy, fake.pulls, sorted(fake.pulls))
    assert waits == [
        {"pull": second, "lacks": "still a draft"},
        {"pull": third, "lacks": "checks are pending"},
    ]
    # #4328: checks pending past ``CHECKS_STUCK_S`` say their CI never reported.
    fake.set(third, pending_since=fake.now - CHECKS_STUCK_S)
    waits = await fake.service._pull_waits(WORK, fake.policy, fake.pulls, sorted(fake.pulls))
    assert waits[1] == {"pull": third, "lacks": hold_words(f"x {CHECKS_NEVER_REPORTED}")[0]}
    # #4090 review: a name that ends another is another pull request, and two of one short
    # name read in full. The first reason's own wait still shows once.
    hold = {"why": "org/api#7 has no review pass at x", "words": "not reviewed at its head"}
    hold["pulls"] = [
        {"pull": "org/api#7", "lacks": "not reviewed"},
        {"pull": "org/myapi#7", "lacks": "checks are pending"},
    ]
    assert hold_line(hold) == "api#7: not reviewed at its head; myapi#7: checks are pending"
    hold["pulls"][1]["pull"] = "other/api#7"
    assert hold_line(hold) == (
        "org/api#7: not reviewed at its head; other/api#7: checks are pending"
    )
    # A reason with no words of its own names the pull request itself, once.
    assert hold_line({"why": "Org/Api#7 failed", "words": "Org/Api#7 failed"}) == (
        "Org/Api#7 failed"
    )
    # A hold kept before these lines has only its own words.
    assert hold_line({"why": "x", "words": "Merge pressed; no test run started"}) == (
        "no test run started"
    )


async def test_a_withdrawn_merge_approval_waits_for_a_new_press(fake):
    fake.policy = Policy(auto_release=False)
    fake.green = set()
    # Two Merge when ready presses at once (#3320 review): the Work's lock records one.
    first, second = await asyncio.gather(
        fake.service.request_merge(WORK, fresh=True),
        fake.service.request_merge(WORK, fresh=True),
        return_exceptions=True,
    )
    assert isinstance(second, PressRefused) and not isinstance(first, Exception)
    assert (await fake.service.withdraw_merge(WORK)).startswith("Merge approval withdrawn")
    fake.green = {HEAD}
    await passed(fake)
    assert fake.merged == [] and fake.service.approval(WORK) == "offered"
    await fake.service.request_merge(WORK)
    assert fake.merged == [(PR, "merge")]
    assert await fake.service.withdraw_merge(WORK) == "already merged; nothing changed"


async def test_a_failed_branch_update_is_told_and_tried_again(fake):
    fake.set(PR, merge_state="BEHIND")
    fake.update_ok = False
    await passed(fake)
    await fake.service.evaluate(WORK)
    assert fake.updated == [PR, PR], "tried again on the next look"
    assert [m for _c, m, _t in problems(fake)] == [
        f"work-release:{WORK}:update-failed:{PR}@{HEAD[:12]}"
    ]


async def test_a_hold_on_a_missing_review_keeps_whether_its_head_is_green(fake):
    """#4579: a head with no review pass is the deck's bug only when its tests are green, as
    red tests refuse the agent's pre-review-done; tests that turn green start its wait again."""
    fake.green = set()
    assert await fake.service.evaluate(WORK) == f"{PR} has no review pass at {HEAD[:12]}"
    assert fake.entry["hold"]["green"] is False
    fake.now += 60
    fake.green = {HEAD}
    await fake.service.evaluate(WORK)
    assert (fake.entry["hold"]["green"], fake.entry["hold"]["since"]) == (True, fake.now)
    fake.now += 60
    fake.green_heads_fail = True
    await fake.service.evaluate(WORK)
    assert fake.entry["hold"]["green"] is False, "an unread verification is not green"
    fake.green_heads_fail = False
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    fake.set(PR, checks="red")
    await fake.service.evaluate(WORK)
    assert fake.entry["hold"]["green"] is False
    fake.set(PR, checks="green")
    await fake.service.evaluate(WORK)
    assert fake.entry["hold"]["green"] is True
    await passed(fake)
    assert "green" not in (fake.entry.get("hold") or {})


async def test_a_spec_only_work_is_never_merged(fake):
    fake.policy = Policy(auto_release=True, spec_only_label="spec-only")
    fake.labels = {"agent", "spec-only"}
    assert "carries spec-only" in (await passed(fake) and await fake.service.evaluate(WORK))
    # What holds it, in the words the Work's line uses, and since when it has (#3097).
    hold = fake.entry["hold"]
    assert (hold["words"], hold["person"]) == ("held: spec-only label", True)
    await fake.service.evaluate(WORK)
    assert fake.entry["hold"]["since"] == hold["since"]
    fake.labels = None
    assert "could not be read" in await fake.service.evaluate(WORK)
    fake.labels = {"agent"}
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]


async def test_a_work_whose_agent_is_mid_turn_waits_for_the_turn_to_end(fake):
    fake.busy = True
    await passed(fake)
    assert fake.merged == [] and fake.entry["waiting_turn"] is True
    await fake.service.on_tests()
    assert fake.merged == [], "still busy: not even looked at"
    fake.busy = False
    await fake.service.on_tests()
    assert fake.merged == [(PR, "merge")] and "waiting_turn" not in fake.entry


def test_busy_reads_the_live_sessions_of_the_works_chats():
    from agentdeck.work_router import work_asking, work_busy

    session = SimpleNamespace(thinking=False, stalled=False, asks_the_person=False)
    state = SimpleNamespace(
        chat_by_id=lambda chat_id: None,
        current_session_for_chat=lambda chat: None,
        sessions={"chat-a": session},
        work_projection=lambda: SimpleNamespace(
            get=lambda ref: SimpleNamespace(memberships=(SimpleNamespace(chat_id="chat-a"),))
        ),
    )
    assert work_busy(state, WORK) is False
    assert work_asking(state, WORK) is False
    session.asks_the_person = True  # a question box open is no turn, but asks (#5201)
    assert work_busy(state, WORK) is False
    assert work_asking(state, WORK) is True
    session.thinking = True
    assert work_busy(state, WORK) is True
    session.thinking, session.stalled = False, True
    assert work_busy(state, WORK) is True


# --- the conditions are plain, read on every wake (review round 7) ---


@pytest.mark.parametrize(
    ("merge_state", "behind_by", "updates"),
    [("CLEAN", 3, True), ("BEHIND", 0, True), ("CLEAN", 0, False)],
)
async def test_behind_is_read_as_the_poller_reads_it(fake, merge_state, behind_by, updates):
    fake.set(PR, merge_state=merge_state, behind_by=behind_by)
    await passed(fake)
    assert (fake.updated == [PR]) is updates
    assert (fake.merged == []) is updates
    # The base merged in is no message (#4253): the new head's tests are what it waits on.
    assert problems(fake) == []


async def test_an_unreadable_comparison_never_merges(fake):
    fake.set(PR, behind_by=None)
    assert "could not be compared" in (await passed(fake) and await fake.service.evaluate(WORK))
    assert fake.merged == [] and fake.updated == []


# --- a review pass with nothing testing it (#2999) ---


def _verify(head=HEAD):
    return f"work-release:{WORK}:verify:{PR}@{head[:12]}"


def _moved(head=HEAD):
    return f"work-release:{WORK}:moved:{PR}@{head[:12]}"


def _unclean(head=HEAD):
    return f"work-release:{WORK}:unclean:{PR}@{head[:12]}"


def _pass(head=HEAD):
    return f"work-release:{WORK}:verdict:pass:{PR}@{head[:12]}"


async def test_a_pass_at_an_untested_head_tells_the_agent_to_verify_in_that_one_message(fake):
    fake.green = set()
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    await passed(fake)
    assert answered == [[PR]]  # an accepted pass ends the review wait (#3183)
    await fake.service.evaluate(WORK)
    assert [m for _c, m, _t in fake.told] == [_pass()], "one message, not two"
    assert "Run this Work's verification job" in fake.told[0][2]


async def test_a_pass_whose_verification_already_runs_is_not_told_to_verify(fake):
    fake.green = set()
    fake.verifying = True
    await passed(fake)
    # Its running job tells the agent the result, so the pass itself sends nothing (#4253).
    assert fake.told == []
    # The job failed: its agent heard that from the job, and is not told to run it again.
    fake.verifying = False
    fake.red = {HEAD}
    await fake.service.on_tests(jobs=True, chats=False)
    assert fake.told == []
    assert fake.entry["waiting_tests"] and "needs_verify" not in fake.entry
    # A job cut off with no result: nothing tests that head now, so the agent hears once.
    fake.red = set()
    await fake.service.on_tests(jobs=True, chats=False)
    await fake.service.on_tests(jobs=True, chats=False)
    assert [m for _c, m, _t in fake.told] == [_verify()]
    assert "passed at " + HEAD[:12] in fake.told[0][2]
    assert fake.entry["needs_verify"] is True
    assert fake.entry["hold"]["words"] == "no test run started"
    # #3097: choir-tracks-cf#46 passed twice at its head while a test rewrote a tracked file.
    # Neither run counts, and the line and the agent hear why, not "no test run started".
    fake.moved = {HEAD}
    answer = await fake.service.evaluate(WORK)
    assert answer.endswith("so they do not count") and fake.merged == []
    assert fake.entry["hold"]["words"] == (
        "tests passed but the tree changed during the run, so they don't count"
    )
    # In this order the call to verify was already spent: the agent hears why on its own, once.
    await fake.service.evaluate(WORK)
    assert [m for _c, m, _t in fake.told] == [_verify(), _moved()]
    assert "the checkout changed while it ran" in fake.told[1][2]
    # #3397: score-plugins#444 passed twice at its head on a tree a disk-full pytest
    # had littered with untracked files. The line and the agent hear that, once.
    fake.unclean = {HEAD}
    answer = await fake.service.evaluate(WORK)
    await fake.service.evaluate(WORK)
    assert "uncommitted or untracked files" in answer and fake.merged == []
    assert fake.entry["hold"]["words"] == (
        "tests passed but the checkout had uncommitted or untracked files"
    )
    assert [m for _c, m, _t in fake.told] == [_verify(), _moved(), _unclean()]
    assert "git status --porcelain -uall" in fake.told[2][2]
    # A red run at the same head is the answer then, not the green one that proved nothing.
    fake.red = {HEAD}
    answer = await fake.service.evaluate(WORK)
    assert "no green verification" in answer and "needs_verify" not in fake.entry


async def test_a_reviewed_head_gone_back_to_draft_or_closed_asks_for_no_verification(fake):
    """#3001 review: the next-step request reads ``needs_verify``; it must not outlive the
    pull request it was for."""
    fake.green = set()
    await passed(fake)
    assert fake.entry["needs_verify"] is True
    fake.set(PR, draft=True)
    await fake.service.on_pull_event(WORK, PR, "converted_to_draft", False)
    assert "needs_verify" not in fake.entry
    fake.set(PR, draft=False)
    await fake.service.evaluate(WORK)
    assert fake.entry["needs_verify"] is True
    fake.set(PR, state="CLOSED")
    await fake.service.on_pull_event(WORK, PR, "closed", False)
    assert "needs_verify" not in fake.entry


@pytest.mark.parametrize("route", ["ordinary", "named", "light"])
@pytest.mark.parametrize("cross", [False, True])
async def test_release_reruns_identify_only_the_target_repository_branch(fake, route, cross):
    fake.set(PR, head_branch="target", cross=cross)
    fake.green = set()
    if route == "named":
        fake.policy = replace(
            fake.policy, test_commands=(("eerovil/agentdeck", ("bin/test.sh", "--fast")),)
        )
    if route == "light":
        _, script, _ = _light(fake)
        script.clear()
    calls = []

    async def rerun(work_id, repository, head, command=None, branch=""):
        calls.append((work_id, repository, head, branch))
        return True

    fake.service.ports.rerun_verification = rerun
    if route == "light":
        await fake.service.evaluate(WORK)
    else:
        await passed(fake)
    assert calls == [(WORK, "eerovil/agentdeck", HEAD, "" if cross else "target")]


async def test_a_head_nothing_tests_runs_the_repositorys_own_test_command(fake):
    """#5068: where the repository names ``test_command``, the deck's own run at an untested
    reviewed head (a base update) is that command, and the chat hears nothing."""
    reruns = []

    async def rerun(work_id, repository, head, command=None):
        reruns.append((head, command))
        return True

    fake.service.ports.rerun_verification = rerun
    fake.policy = replace(
        fake.policy, test_commands=(("eerovil/agentdeck", ("bin/test.sh", "--fast")),)
    )
    fake.green = set()
    await passed(fake)
    assert reruns == [(HEAD, ["bin/test.sh", "--fast"])] and fake.told == []


async def test_a_pass_nothing_tests_is_run_again_by_the_deck_not_the_agent(fake):
    """#4253: a reviewed head nothing tests (a pass, or the base merged in) has the Work's last
    verification run again there by the deck; the agent hears nothing unless the deck cannot,
    or that run ends with no result."""
    reruns = []

    async def rerun(work_id, repository, head):
        reruns.append((work_id, repository, head))
        return queued

    fake.service.ports.rerun_verification = rerun
    queued = True
    fake.green = set()
    await passed(fake)
    assert reruns == [(WORK, "eerovil/agentdeck", HEAD)] and fake.told == []
    # Its run is going: nothing more is asked, and the run's result tells the chat.
    fake.verifying = True
    await fake.service.on_tests(jobs=True, chats=False)
    assert len(reruns) == 1 and fake.told == []
    # Cut off with no result: not asked twice; the agent is told to run it, once.
    fake.verifying = False
    await fake.service.on_tests(jobs=True, chats=False)
    await fake.service.on_tests(jobs=True, chats=False)
    assert len(reruns) == 1 and [m for _c, m, _t in fake.told] == [_verify()]
    # A new head the runtime has nothing to run again for: the pass carries the call.
    queued = False
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    await passed(fake, head=OTHER, digest="e" * 64)
    assert reruns[1:] == [(WORK, "eerovil/agentdeck", OTHER)]
    assert [m for _c, m, _t in fake.told][1:] == [_pass(OTHER)]
    assert "verification job" in fake.told[1][2]


async def test_a_busy_agent_is_told_to_verify_once_its_turn_ends(fake):
    fake.green = set()
    fake.busy = True
    await passed(fake)
    assert fake.told == []  # held by the turn: nothing to tell yet (#4253)
    fake.busy = False
    await fake.service.on_tests(jobs=False, chats=True)
    assert [m for _c, m, _t in fake.told] == [_verify()]
    # A new reviewed head is a new message.
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    await passed(fake, head=OTHER, digest="e" * 64)
    assert [m for _c, m, _t in fake.told][1:] == [_pass(OTHER)]
    assert "verification job" in fake.told[1][2]


async def test_a_repeat_pass_at_a_head_told_while_held_still_tells_the_agent_to_verify(fake):
    """#3001 review: the first pass was told while held, so it carried no call to verify."""
    fake.green = set()
    fake.policy = replace(fake.policy, spec_only_label="spec-only")
    fake.labels = {"spec-only"}
    await passed(fake)
    assert fake.told == []  # held by its label: nothing to tell yet (#4253)
    fake.labels = set()
    await passed(fake)
    assert [m for _c, m, _t in fake.told] == [_verify()]
    await passed(fake)
    assert len(fake.told) == 1, "once per head"


def test_only_this_works_unfinished_verification_counts_as_verifying():
    def job(**fields):
        return {"work_id": WORK, "purpose": "verification", "state": "running", **fields}

    assert verifies([job()], WORK)
    assert verifies([job(state="queued", work_id=WORK.upper())], WORK)
    assert verifies([job(state="failed", preparing=True)], WORK)
    for commands in (None, [["true"]]):
        assert not verifies([job(state="unresolved", command=["true"])], WORK, commands)
    assert not verifies([job(work_id="github_issue:eerovil/agentdeck#8")], WORK)
    assert not verifies([job(state="done")], WORK)
    assert not verifies([job(purpose="")], WORK)
    assert not verifies([job(work_id="")], "")


# --- a wake looks only where it could release (review round 8) ---


async def test_a_chat_change_does_not_reread_a_work_waiting_on_its_tests(fake):
    fake.green = set()
    await passed(fake)
    reads = []
    real = fake.read_pull

    async def counted(ref):
        reads.append(ref)
        return await real(ref)

    fake.service.ports.read_pull = counted
    await fake.service.on_tests(jobs=False, chats=True)
    assert reads == [], "a chat moving cannot turn a suite green"
    fake.green = {HEAD}
    await fake.service.on_tests(jobs=True, chats=False)
    assert fake.merged == [(PR, "merge")]


async def test_a_job_does_not_reread_a_work_waiting_on_its_turn(fake):
    fake.busy = True
    await passed(fake)
    fake.busy = False
    await fake.service.on_tests(jobs=True, chats=False)
    assert fake.merged == []
    await fake.service.on_tests(jobs=False, chats=True)
    assert fake.merged == [(PR, "merge")]


async def test_only_the_hold_that_stops_it_now_leaves_its_mark(fake):
    fake.green = set()
    await passed(fake)
    assert fake.entry["waiting_tests"] is True
    fake.policy = replace(fake.policy, spec_only_label="spec-only")
    fake.labels = {"spec-only"}
    await fake.service.evaluate(WORK)
    assert "waiting_tests" not in fake.entry, "its label stops it now, not its tests"


@pytest.mark.parametrize("light", [False, True])
async def test_author_finishes_during_robot_fetch_before_the_test_wait_is_saved(fake, light):
    from agentdeck.events import EventBus

    green = _light(fake)[1] if light else fake.green
    green.clear()
    tick, _ = timed(fake)
    bus = EventBus()
    drained = asyncio.Event()
    on_tests = fake.service.on_tests

    async def consume(**topics):
        await on_tests(**topics)
        drained.set()

    async def rerun(work_id, repository, head, command=None):
        assert not fake.entry.get("waiting_tests")
        green.add(head)
        bus.publish("jobs")
        await asyncio.wait_for(drained.wait(), timeout=1)
        return True  # the runtime reused the author's green job, no further event

    fake.service.on_tests = consume
    fake.service.ports.rerun_verification = rerun
    watcher = asyncio.create_task(fake.service.watch_jobs(bus))
    await asyncio.sleep(0)
    try:
        if light:
            await fake.service.evaluate(WORK)
        else:
            await passed(fake)
        assert drained.is_set() and fake.entry["waiting_tests"]
        await tick(1)
        assert fake.merged == [(PR, "merge")]
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.parametrize("failure", ["ledger", "queue", "start", "cancel"])
async def test_a_waiting_release_hears_when_the_executor_lost_its_result(
    fake, tmp_path, monkeypatch, failure
):
    from test_jobs import _queue

    from agentdeck.events import EventBus

    queue = _queue(tmp_path)
    command = ["./missing"] if failure == "start" else ["true"]
    job = queue.submit(command=command, cwd=str(tmp_path), purpose="verification", work_id=WORK)
    bus = EventBus()
    seen = asyncio.Event()

    async def verifying(work):
        active = verifies([queue.live_row(queue.get(job.id))], work)
        if not active:
            seen.set()
        return active

    fake.service.ports.verifying = verifying
    fake.green = set()
    await passed(fake)
    assert fake.entry["waiting_tests"] and not fake.told
    watcher = asyncio.create_task(fake.service.watch_jobs(bus))
    await asyncio.sleep(0)
    try:
        # Subscribe at completion so the initial running event cannot wake the release.
        finish = queue._finish

        def lose_result(*args, **kwargs):
            queue.on_change = lambda: bus.publish("jobs")
            if failure == "queue":
                monkeypatch.setattr(queue, "_save", lambda: False)
            else:
                monkeypatch.setattr(queue._evidence, "record", lambda row: False)
            return finish(*args, **kwargs)

        monkeypatch.setattr(queue, "_finish", lose_result)
        queue._start_what_fits()
        worker = queue._running[job.id].task
        if failure == "cancel":
            await queue.cancel(job.id)
        await worker
        await asyncio.wait_for(seen.wait(), timeout=1)
        assert not fake.merged
        assert any("check storage and retry" in text for _, _, text in fake.told)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def test_the_watch_tells_jobs_from_chats_even_when_the_queue_overflowed(fake):
    import asyncio

    from agentdeck.events import EventBus

    seen = []
    gate = asyncio.Event()

    async def on_tests(*, jobs, chats):
        seen.append((jobs, chats))
        await gate.wait()  # a slow look while events pile up

    fake.service.on_tests = on_tests
    bus = EventBus(maxsize=4)
    task = asyncio.create_task(fake.service.watch_jobs(bus))
    await asyncio.sleep(0)
    bus.publish("sessions")
    await asyncio.sleep(0.01)
    bus.publish("jobs")  # dropped from the full queue by the burst after it
    for _ in range(10):
        bus.publish("sessions")
    gate.set()
    await asyncio.sleep(0.01)
    task.cancel()
    assert seen[0] == (False, True)
    assert seen[1] == (True, True), "the jobs move is read from the revisions"


# --- drafts and a partly read board (review round 9) ---


async def test_a_lone_draft_waits(fake):
    fake.set(PR, draft=True)
    await passed(fake)
    assert await fake.service.evaluate(WORK) == "only drafts are open"
    assert fake.merged == []


async def test_a_draft_next_step_does_not_hold_the_ready_pull_request(fake):
    nxt = "eerovil/agentdeck#10"
    fake.pulls[nxt] = Pull(nxt, "OPEN", True, OTHER)
    await passed(fake, targets=(PR,))
    assert fake.merged == [(PR, "merge")], "the draft is not yet offered, so it holds nothing"


async def test_a_draft_in_the_reviewers_repository_still_holds(fake):
    fake.pulls[CHAT_PR] = Pull(CHAT_PR, "OPEN", True, OTHER)
    fake.policy = Policy(auto_release=True, review_only=frozenset({"eerovil/review-chats"}))
    await passed(fake, targets=(PR,))
    assert fake.merged == [], "cross-repo order stands"


async def test_the_release_records_when_only_a_persons_merge_is_missing(fake):
    """#2960: the Work page reads this as Ready for merge, at exactly these heads."""
    from agentdeck.work_release import AWAITING_MERGE

    fake.policy = Policy(auto_release=False)
    await passed(fake)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.entry["awaiting_merge"] == {PR: HEAD}
    # Its agent is asked once to bring the summary's evidence up to date (#3199).
    ready = [text for _chat, key, text in fake.told if ":ready:" in key]
    assert len(ready) == 1 and f"{PR}@{HEAD[:12]}" in ready[0] and "correctness" in ready[0]
    # ... still in Finnish, like the rest of the summary (#4056).
    assert "in Finnish" in ready[0]
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert len([key for _chat, key, _text in fake.told if ":ready:" in key]) == 1
    # #4253: where the deck can write the evidence into the summary itself, it does, and
    # wakes nobody; a write that fails asks the agent as before.
    notes = []
    fake.service.ports.note_evidence = lambda work_id, text: notes.append((work_id, text)) or True
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = DIGEST
    fake.green = {OTHER}
    await passed(fake, head=OTHER)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert len([key for _chat, key, _text in fake.told if ":ready:" in key]) == 1
    [(work_id, text)] = notes
    assert work_id == WORK and f"{PR}@{OTHER[:12]}" in text and "katselmointi" in text
    # #4306: and its agent hears what was added, as a pending note, so its next write keeps it.
    [added] = [note for note in fake.noted if ":evidence:" in note[1]]
    assert f"{PR}@{OTHER[:12]}" in added[2] and text in added[2] and "correctness" in added[2]
    await fake.service.evaluate(WORK)
    assert len([note for note in fake.noted if ":evidence:" in note[1]]) == 1
    fake.service.ports.note_evidence = lambda work_id, text: False
    third = "c" * 40
    fake.set(PR, head=third)
    fake.digests[(PR, third)] = DIGEST
    fake.green = {third}
    await passed(fake, head=third)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert len([key for _chat, key, _text in fake.told if ":ready:" in key]) == 2
    fake.set(PR, head=HEAD)
    fake.green = {HEAD}
    # Anything else holding it clears the record: here, a push past the reviewed head.
    fake.set(PR, head=OTHER)
    assert await fake.service.evaluate(WORK) != AWAITING_MERGE
    assert "awaiting_merge" not in fake.entry


@pytest.mark.parametrize(
    ("mergeable", "merge_state"), [("CONFLICTING", "DIRTY"), ("CONFLICTING", ""), ("", "DIRTY")]
)
async def test_a_ready_work_whose_pull_request_starts_conflicting_is_told_and_not_ready(
    fake, mergeable, merge_state
):
    """#4217: a Work read Ready for merge; a merge elsewhere left its pull request conflicting
    with its base. It stayed Ready and its agent heard nothing until a person pressed Merge."""
    from agentdeck.work_release import AWAITING_MERGE, hold_words

    fake.policy = Policy(auto_release=False)
    await passed(fake)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    fake.set(PR, mergeable=mergeable, merge_state=merge_state)
    answer = await fake.service.evaluate(WORK)
    assert answer == f"{PR} conflicts with its base at {HEAD[:12]}"
    assert "awaiting_merge" not in fake.entry, "the Work page no longer reads it Ready"
    assert hold_words(answer)[0].startswith("conflicts with its base")
    told = [text for _chat, key, text in problems(fake) if ":conflict:" in key]
    assert len(told) == 1 and PR in told[0] and "Merge the base in" in told[0]
    await fake.service.evaluate(WORK)
    assert len([k for _c, k, _t in problems(fake) if ":conflict:" in k]) == 1, "once per head"
    # The agent merges the base in: a new head, clean, reviewed again, reads Ready again.
    fake.set(PR, head=OTHER, mergeable="MERGEABLE", merge_state="CLEAN")
    fake.digests[(PR, OTHER)] = DIGEST
    fake.green.add(OTHER)
    await passed(fake, head=OTHER)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.merged == []


async def test_a_conflict_is_told_before_review_and_tests_and_leaves_the_queue(fake):
    """#4217: a conflicting pull request may run no CI, so the conflict is named first."""
    fake.set(PR, mergeable="CONFLICTING", merge_state="DIRTY", checks="pending")
    fake.green.clear()
    answer = await fake.service.evaluate(WORK)
    assert answer.startswith(f"{PR} conflicts with its base")
    assert len([k for _c, k, _t in problems(fake) if ":conflict:" in k]) == 1
    assert fake.service.store.place(WORK) == [] and fake.merged == []
    told = [text for _c, k, text in problems(fake) if ":conflict:" in k]
    assert "Ship now" not in told[0]
    # A head the owner shipped with Ship now is told how to keep that pass (#4576): a merge of
    # the base only, nothing else pushed.
    from agentdeck.review_history import SHIP_NOTE

    fake.set(PR, head=OTHER, mergeable="CONFLICTING", merge_state="DIRTY", checks="pending")
    fake.note(PR, OTHER, "accepted", "accepted:ship", fake.now, {"note": SHIP_NOTE})
    await fake.service.evaluate(WORK)
    told = [text for _c, k, text in problems(fake) if ":conflict:" in k]
    assert len(told) == 2 and "merge commit of the base only" in told[1]


async def test_a_sibling_merge_and_an_unknown_merge_answer_each_look_again_once(fake):
    """#4217: GitHub works ``mergeable`` out a while after the base moves, so the look made at
    once still reads the old answer; one timed look reads it again."""
    from agentdeck.work_release import AWAITING_MERGE, MERGEABLE_SETTLE_S

    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=False)
    sibling = "eerovil/agentdeck#10"
    fake.pulls[sibling] = Pull(sibling, "MERGED", False, OTHER, "", "", "green")
    await passed(fake, targets=(PR,))
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert timers == []
    await fake.service.on_pull_event(WORK, sibling, "closed", True)
    assert [t[0] - fake.now for t in timers] == [MERGEABLE_SETTLE_S]
    fake.set(PR, mergeable="CONFLICTING", merge_state="DIRTY")
    await tick(MERGEABLE_SETTLE_S)
    assert "awaiting_merge" not in fake.entry
    assert len([k for _c, k, _t in problems(fake) if ":conflict:" in k]) == 1
    # Still being worked out: looked at once more, and a held timer is not replaced.
    timers.clear()
    fake.set(PR, mergeable="UNKNOWN", merge_state="UNKNOWN")
    await fake.service.evaluate(WORK)
    await fake.service.evaluate(WORK)
    assert len([t for t in timers if not t[2]]) == 1


async def test_a_push_to_the_base_looks_again_at_a_ready_work_with_nobody_watching(fake):
    """#4217 review: another Work's merge (or any push) onto the base of a pull request waiting
    on a Merge, with no dashboard open, still reaches it: one timed look, then the conflict is
    told and Ready for merge goes."""
    from agentdeck.work_release import AWAITING_MERGE, MERGEABLE_SETTLE_S

    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=False)
    fake.set(PR, base="master")
    await passed(fake)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.entry["awaiting_bases"] == {PR: "master"}
    # Another branch, another repository: nothing to look at.
    assert fake.service.on_base_moved("eerovil/agentdeck", "agent/issue-9") == []
    assert fake.service.on_base_moved("eerovil/other", "master") == []
    assert timers == []
    # The base, in any spelling of the repository, twice: one timer.
    assert fake.service.on_base_moved("EeroVil/AgentDeck", "master") == [WORK]
    assert fake.service.on_base_moved("eerovil/agentdeck", "master") == [WORK]
    assert [t[0] - fake.now for t in timers if not t[2]] == [MERGEABLE_SETTLE_S]
    fake.set(PR, mergeable="CONFLICTING", merge_state="DIRTY")
    await tick(MERGEABLE_SETTLE_S)
    assert "awaiting_merge" not in fake.entry and "awaiting_bases" not in fake.entry
    assert len([k for _c, k, _t in problems(fake) if ":conflict:" in k]) == 1
    # No longer waiting on a Merge: a later push looks at nothing.
    assert fake.service.on_base_moved("eerovil/agentdeck", "master") == []
    # A Ready entry from before bases were kept is looked at on any push to its repository.
    entry = fake.entry
    entry["awaiting_merge"] = {PR: HEAD}
    fake.service.store.put(WORK, entry)
    assert fake.service.on_base_moved("eerovil/agentdeck", "develop") == [WORK]


async def test_a_reviewed_work_is_looked_at_once_at_start(fake):
    """#2960: a Work reviewed and tested before a restart reads Ready for merge without
    waiting for its next event."""
    from agentdeck.work_release import AWAITING_MERGE

    fake.policy = Policy(auto_release=False)
    await passed(fake)
    entry = fake.entry
    entry.pop("awaiting_merge", None)
    fake.service.store.put(WORK, entry)
    await fake.service.look_at_reviewed()
    assert fake.entry["awaiting_merge"] == {PR: HEAD}
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE


async def test_the_start_sweep_and_a_status_log_what_holds_a_reviewed_work(fake, caplog):
    """#3080: a reviewed Work that stayed off Ready for merge left nothing in the journal; here
    the spec-only label holds it, as it held trailhead's issues#676."""
    fake.policy = Policy(
        auto_release=False,
        github_checks=frozenset({"eerovil/agentdeck"}),
        spec_only_label="spec-only",
    )
    fake.labels = {"spec-only"}
    await passed(fake)
    caplog.set_level("INFO", logger="agentdeck.work_release")
    await fake.service.look_at_reviewed()
    await fake.service.on_status("eerovil/agentdeck", HEAD)
    lines = [r.getMessage() for r in caplog.records]
    held = "the issue carries spec-only, so nothing merges"
    assert f"work-release: {WORK} at start: {held}" in lines
    assert f"work-release: {WORK} on a status of eerovil/agentdeck@{HEAD[:12]}: {held}" in lines
    assert "awaiting_merge" not in fake.entry


def test_an_older_decks_passes_and_findings_are_dropped_not_read(tmp_path):
    """#3956: each head's review history holds them now, and nothing is copied over."""
    path = tmp_path / "work-release.json"
    old = {"passes": {PR: {"head": HEAD}}, "findings": {"at": 1.0}, "no_code": {}, "told": ["x"]}
    path.write_text(json.dumps({"works": {WORK: old}}))
    assert ReleaseStore(path).get(WORK) == {"told": ["x"]}


async def test_an_unknown_pull_request_list_keeps_the_passes(fake):
    """#2982: a fresh web process that has not scanned the Work's chats reads no pull
    requests; that is no answer, so the pass survives the restart and still merges."""
    from agentdeck.work_release import AWAITING_MERGE

    fake.policy = Policy(auto_release=False)
    await passed(fake)
    before = dict(fake.entry)
    known, fake.pulls = fake.pulls, {}
    # #3975: a skipped Work still lets the event loop run, or a run of them blocks it.
    sweep = asyncio.create_task(fake.service.look_at_reviewed())
    seen = []

    async def other():
        seen.append(sweep.done())

    await asyncio.gather(sweep, other())
    assert seen == [False]
    assert fake.entry == before
    # #3127: a verdict then says the deck counts none, so it reads as the deck's problem.
    assert "counts no pull request for this Work, which is a deck problem" in await passed(fake)
    fake.pulls = known
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.passed().head == HEAD


async def test_the_start_sweep_waits_for_the_chats_to_be_scanned(fake):
    """#2982: before the first scan a Work reads no pull requests, so the sweep waits."""
    fake.policy = Policy(auto_release=True)
    fake.green = set()
    await passed(fake)
    fake.green = {HEAD}
    known, fake.pulls = fake.pulls, {}

    async def scanned():
        fake.pulls = known

    await fake.service.look_at_reviewed(scanned)
    assert [ref for ref, _method in fake.merged] == [PR]


async def test_a_failed_read_keeps_ready_for_merge(fake):
    """#2960 review: a transient read failure is no answer, so Ready for merge stands rather
    than turning the Work into an ending its agent is asked about."""
    from agentdeck.work_release import AWAITING_MERGE

    fake.policy = Policy(auto_release=False)
    await passed(fake)
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    real = fake.service.ports.read_pull

    async def unreadable(ref):
        return None

    fake.service.ports = replace(fake.service.ports, read_pull=unreadable)
    assert "could not be read" in await fake.service.evaluate(WORK)
    assert fake.entry["awaiting_merge"] == {PR: HEAD}
    fake.service.ports = replace(fake.service.ports, read_pull=real)


# --- the verdict reaches the Work's chat (#2992) ---


async def test_a_recorded_pass_is_told_once_naming_the_pull_head_and_review_chat(fake):
    fake.policy = Policy(auto_release=False)
    # Untested: a pass at a tested head sends nothing (#4253), so this one carries the call.
    fake.green = set()
    # The chats opened about each head are its ``chat`` rows (#3956).
    fake.note(PR, OTHER, "chat", "c0", 1.0, {"chat": "eerovil/review-chats#5165"})
    fake.note(PR, HEAD, "chat", "c1", 1.0, {"chat": "eerovil/review-chats#5166"})
    await passed(fake)
    await passed(fake)  # a resent verdict is the same pass: not told again
    verdicts = [told for told in fake.told if ":verdict:" in told[1]]
    assert [m for _c, m, _t in verdicts] == [f"work-release:{WORK}:verdict:pass:{PR}@{HEAD[:12]}"]
    text = verdicts[0][2]
    assert PR in text and HEAD[:12] in text and "eerovil/review-chats#5166" in text
    assert "passed clean" in text and "verification job" in text
    assert fake.passed().data["chat"] == "eerovil/review-chats#5166"
    assert fake.passed().at == fake.now
    # What a review asked for before this pass reads to drop its retry (#3324).
    assert fake.service.passed_since(WORK, PR.upper(), HEAD[:12], fake.now)
    assert not fake.service.passed_since(WORK, PR, HEAD, fake.now + 1)
    assert not fake.service.passed_since(WORK, PR, "b" * 40, fake.now)
    # The head reviewed again on request (#3183) passes again in a new chat: told, once, and
    # only that message ends the agent's review wait.
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    fake.note(PR, HEAD, "chat", "c2", 1.0, {"chat": "eerovil/review-chats#5170"})
    await passed(fake)
    await passed(fake)
    verdicts = [told for told in fake.told if ":verdict:" in told[1]]
    assert [m for _c, m, _t in verdicts][1:] == [
        f"work-release:{WORK}:verdict:pass:{PR}@{HEAD[:12]}@eerovil/review-chats#5170"
    ]
    assert "eerovil/review-chats#5170" in verdicts[1][2]
    assert answered == [[PR], [PR]]


async def test_a_clean_pass_on_a_diff_too_large_for_github_merges_at_its_head(fake):
    """#3804: GitHub serves no diff over 20,000 lines, so its digest is pinned to the head, and
    a clean review stating it merges a tested Work on its own instead of dead-ending."""
    pinned = head_digest("eerovil/agentdeck", 9, HEAD)
    fake.digests[(PR, HEAD)] = pinned
    elsewhere = head_digest("eerovil/agentdeck", 9, OTHER)
    assert "digest does not match" in await passed(fake, digest=elsewhere)
    assert fake.merged == []
    assert "review pass recorded" in await passed(fake, digest=pinned)
    assert fake.merged == [(PR, "merge")] and fake.merge_heads == [HEAD]


def verdict_messages(fake, kind):
    return [text for _chat, key, text in fake.told if f":verdict:{kind}:" in key]


@pytest.mark.parametrize("failed", ["diff", "pull"])
async def test_a_pass_whose_read_failed_is_held_and_merges_once_it_reads(fake, failed):
    """#4124: store#3860's clean pass was thrown away as a wrong digest, because ``gh pr diff``
    failed at that moment. A failed read says nothing about the pass, so it waits and is read
    again; a restart loses only the timer."""
    _tick, timers = timed(fake)
    ports = fake.service.ports
    del fake.digests[(PR, HEAD)]
    if failed == "pull":

        async def unread(ref):
            return None

        fake.service.ports = replace(ports, read_pull=unread)
    answer = await passed(fake)
    fake.service.ports = ports
    assert answer.endswith(PASS_HELD) and verdict_settled(answer)
    assert "does not match" not in answer and fake.passed() is None
    assert len(verdict_messages(fake, "held")) == 1 and "nothing is needed" in fake.told[0][2]
    # The answer the Work shows while it waits, and no second message for the next failed read.
    look = await fake.service.evaluate(WORK)
    assert PASS_HELD in look and hold_words(look)[0] == "review passed; waiting to read its diff"
    assert len(verdict_messages(fake, "held")) == 1 and fake.merged == []
    assert fake.entry[HELD_PASSES][PR]["delay"] > RETRY_FIRST_S
    # The restart: a new service over the same file has no timer and no pass to find it by.
    timers.clear()
    fake.digests[(PR, HEAD)] = DIGEST
    fake.service = WorkReleaseService(ReleaseStore(fake.service.store.path), ports)
    await fake.service.look_at_reviewed()
    assert fake.passed() is not None and fake.merged == [(PR, "merge")]
    assert HELD_PASSES not in fake.entry
    # A tested pass is recorded as told but sends nothing: the merge follows (#4253).
    assert [key for key in fake.entry["told"] if key.startswith("verdict:pass:")]
    assert not [t for t in fake.told if ":verdict:pass:" in t[1]]


async def test_a_held_pass_is_looked_at_again_when_the_look_at_start_raises(fake):
    """#4124: the restart lost the timer, so a start look that raises sets a new one."""
    del fake.digests[(PR, HEAD)]
    timed(fake)
    await passed(fake)
    ports = fake.service.ports

    async def broken(_ref):
        raise RuntimeError("GitHub is down")

    fake.service = WorkReleaseService(ReleaseStore(fake.service.store.path), ports)
    tick, _timers = timed(fake)
    fake.service.ports = replace(fake.service.ports, read_pull=broken)
    await fake.service.look_at_reviewed()
    assert HELD_PASSES in fake.entry and "retry" in fake.entry
    fake.service.ports = replace(fake.service.ports, read_pull=ports.read_pull)
    fake.digests[(PR, HEAD)] = DIGEST
    await tick(RETRY_MAX_S)
    assert fake.merged == [(PR, "merge")]


async def test_two_held_passes_and_two_looks_at_once_record_each_once(fake):
    """A Work of two pull requests: the first pass recorded looks at the Work, which takes the
    second, so the outer loop finds it gone. Looks at the same moment tell nothing twice."""
    timed(fake)
    nxt = "eerovil/agentdeck#10"
    fake.pulls[nxt] = Pull(nxt, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    fake.green.add(OTHER)
    fake.digests.clear()
    await passed(fake, targets=(PR,))
    await passed(fake, head=OTHER, digest="c" * 64, targets=(nxt,))
    assert sorted(fake.entry[HELD_PASSES]) == [nxt, PR]
    fake.digests.update({(PR, HEAD): DIGEST, (nxt, OTHER): "c" * 64})
    await asyncio.gather(fake.service.evaluate(WORK), fake.service.evaluate(WORK))
    assert HELD_PASSES not in fake.entry
    assert fake.passed(PR) is not None and fake.passed(nxt) is not None
    assert len([key for key in fake.entry["told"] if key.startswith("verdict:pass:")]) == 2
    assert not [t for t in fake.told if ":verdict:pass:" in t[1]]  # tested: quiet (#4253)


async def test_the_same_pass_sent_again_while_held_keeps_its_clock(fake):
    """A resent or replayed verdict is one hold: one message, and the day runs from the first."""
    timed(fake)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    first = fake.now
    fake.now += 300
    assert verdict_settled(await passed(fake))
    assert fake.entry[HELD_PASSES][PR]["since"] == first
    assert len(verdict_messages(fake, "held")) == 1
    # A later review's pass with another digest starts its own hold.
    await passed(fake, digest="c" * 64)
    assert fake.entry[HELD_PASSES][PR]["since"] == fake.now


async def test_a_held_pass_keeps_the_time_of_the_comment(fake):
    """#3957: a verdict recorded late is dated by its comment, so newer findings stay newer."""
    timed(fake)
    del fake.digests[(PR, HEAD)]
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1", at=500.0)
    fake.digests[(PR, HEAD)] = DIGEST
    fake.now += 600
    await fake.service.evaluate(WORK)
    assert fake.passed().at == 500.0


async def test_a_held_pass_reads_again_by_itself(fake):
    tick, _timers = timed(fake)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    await tick(RETRY_FIRST_S + 1)
    assert fake.passed() is None and HELD_PASSES in fake.entry  # still failing: looks again
    ports = fake.service.ports

    async def broken(_ref):
        raise RuntimeError("GitHub is down")

    fake.service.ports = replace(ports, read_pull=broken)
    await tick(RETRY_MAX_S)  # a look that raises, with no pass recorded, still looks again
    assert HELD_PASSES in fake.entry and "retry" in fake.entry
    fake.service.ports = ports
    fake.digests[(PR, HEAD)] = DIGEST
    await tick(RETRY_MAX_S)
    assert fake.merged == [(PR, "merge")]


async def test_a_held_pass_that_reads_wrong_or_moved_is_refused_and_told(fake):
    """#4124: once it reads, a held pass meets the same checks as any other, and a refusal
    reaches the chat, which only had the comment to go on."""
    timed(fake)
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    fake.digests[(PR, HEAD)] = "e" * 64
    await fake.service.evaluate(WORK)
    assert fake.passed() is None and HELD_PASSES not in fake.entry
    (told,) = verdict_messages(fake, "refused")
    assert "does not match the diff" in told and "review-request" in told
    assert answered == [[PR]]
    # A pass refused straight away says so too, in place of the comment.
    answer = await passed(fake, digest="f" * 64)
    assert "digest does not match" in answer and verdict_settled(answer)


async def test_a_held_pass_at_a_head_the_branch_left_keeps_the_wait(fake):
    """Told, but the chat's wait is on the new head's review now."""
    timed(fake)
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    await fake.service.evaluate(WORK)
    assert HELD_PASSES not in fake.entry and answered == []
    (told,) = verdict_messages(fake, "refused")
    assert f"moved on to {OTHER[:12]}" in told


async def test_a_held_pass_is_given_up_after_a_day_and_told(fake):
    timed(fake)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    fake.now += RETRY_MAX_AGE_S + 1
    await fake.service.evaluate(WORK)
    assert HELD_PASSES not in fake.entry and fake.passed() is None
    (told,) = verdict_messages(fake, "refused")
    assert "for a day" in told and "review-request" in told


@pytest.mark.parametrize("verdict", ["changes-needed", "no-code"])
async def test_a_verdict_older_than_a_held_pass_only_leaves_its_row(fake, verdict):
    """#4124: delivered late, it must not send the chat off to change a branch that passed, end
    its wait on the review or take it out of line; the pass merges once it reads."""
    timed(fake)
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    del fake.digests[(PR, HEAD)]
    at = fake.now + 50
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, (), at=at)
    told = list(fake.told)
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], "", (), at=at - 10)
    assert verdict_settled(answer) and "older than its newest" in answer
    assert fake.told == told and answered == [] and HELD_PASSES in fake.entry
    assert [row[2] for row in fake.history] == ["changes"]
    fake.digests[(PR, HEAD)] = DIGEST
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]


@pytest.mark.parametrize("readable", [False, True])
async def test_a_pass_older_than_a_held_pass_leaves_it_as_it_is(fake, readable):
    """#4124: passes at 30 then 10, then findings at 20: the newest word is still the pass at
    30, whether or not the diff reads by the time the late ones arrive."""
    timed(fake)
    del fake.digests[(PR, HEAD)]
    newest = fake.now + 30
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, (), source="p2", at=newest)
    held = dict(fake.entry[HELD_PASSES][PR])
    if readable:
        fake.digests[(PR, HEAD)] = DIGEST
    answer = await fake.service.on_verdict(
        WORK, "pass", HEAD[:12], DIGEST, (), source="p1", at=newest - 20
    )
    assert verdict_settled(answer) and fake.entry[HELD_PASSES][PR] == held
    told = list(fake.told)
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", (), at=newest - 10)
    assert fake.told == told and fake.entry[HELD_PASSES][PR] == held
    fake.digests[(PR, HEAD)] = DIGEST
    await fake.service.evaluate(WORK)
    assert fake.passed().at == newest and fake.merged == [(PR, "merge")]


@pytest.mark.parametrize("readable", [False, True])
async def test_a_pass_older_than_recorded_findings_is_neither_held_nor_announced(fake, readable):
    """#4124: findings at 20 stand, so a pass from 10 arriving later says nothing to the chat,
    which would otherwise tell the owner to press Merge."""
    timed(fake)
    at = fake.now + 20
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", (), at=at)
    if not readable:
        del fake.digests[(PR, HEAD)]
    told = list(fake.told)
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, (), at=at - 10)
    assert verdict_settled(answer) and fake.told == told
    assert HELD_PASSES not in fake.entry and fake.passed() is None and fake.merged == []


@pytest.mark.parametrize("word", ["findings", "asked", "escalated"])
async def test_a_newer_word_outside_on_verdict_ends_a_held_pass_at_its_next_read(fake, word):
    """#4124: the deck's reviewer's findings, a review asked for again or an escalation come by
    other routes. The held pass ends there, unannounced, even with the diff still unreadable."""
    timed(fake)
    del fake.digests[(PR, HEAD)]
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, (), at=fake.now - 10)
    if word == "findings":  # through the route itself, with the row it writes
        text = f"Review of {PR} at {HEAD[:9]}: fix x"
        assert await fake.service.stale_findings(WORK, text, "", "r1") == ""
        assert await fake.service.on_findings(WORK, "r1", text, "https://x/1")
    else:
        fake.note(PR, HEAD, word, f"{word}:1", fake.now, {})
    look = await fake.service.evaluate(WORK)
    assert HELD_PASSES not in fake.entry and PASS_HELD not in look
    fake.digests[(PR, HEAD)] = DIGEST
    await fake.service.evaluate(WORK)
    assert fake.passed() is None and fake.merged == []
    assert verdict_messages(fake, "pass") == [] and verdict_messages(fake, "refused") == []


async def test_findings_older_than_a_recorded_pass_tell_nothing(fake):
    """#4124: the same rule the other way round; the pass stands and the Work merges on."""
    fake.busy = True
    at = fake.now + 20
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, (), at=at)
    told = list(fake.told)
    answer = await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", (), at=at - 10)
    assert verdict_settled(answer) and fake.told == told and fake.passed() is not None


async def test_a_newer_verdict_or_a_closed_pull_ends_a_held_pass(fake):
    """Findings after the pass are the newer word; a merged pull request needs no pass."""
    timed(fake)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", ())
    assert HELD_PASSES not in fake.entry
    # Reversed arrival: findings older than the held pass, delivered late, are not newer.
    pass_at = fake.now + 50
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, (), at=pass_at)
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", (), at=pass_at - 10)
    assert HELD_PASSES in fake.entry
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", (), at=pass_at + 10)
    assert HELD_PASSES not in fake.entry
    await passed(fake)
    fake.set(PR, state="MERGED")
    fake.digests[(PR, HEAD)] = DIGEST
    await fake.service.evaluate(WORK)
    assert HELD_PASSES not in fake.entry and fake.passed() is None
    assert verdict_messages(fake, "refused") == []


async def test_a_verdict_after_a_merge_by_hand_still_reaches_the_work(fake):
    """#4189: the owner merged a pull request while its review ran, and the reviewer's clean pass
    was dropped without a word, so the Work waited on a verdict that never came."""
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    fake.set(PR, state="MERGED")
    # A digest that is not the merged diff's passed nothing that landed (#4189 review).
    assert "told" not in await passed(fake, digest="0" * len(DIGEST))
    assert verdict_messages(fake, "late-pass") == []
    assert "told as merged" in await passed(fake)
    (told,) = verdict_messages(fake, "late-pass")
    assert "already merged" in told and "nothing needs a follow-up" in told
    assert answered == [[PR]] and fake.passed() is None and fake.merged == []
    await passed(fake)  # the same pass again, as a comment: not a second message
    assert len(verdict_messages(fake, "late-pass")) == 1
    # A pass at another head than the one that merged is about nothing that landed.
    assert "told" not in await passed(fake, head=OTHER)
    # Findings at the merged head are told as a follow-up, not as a push before merging.
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", ())
    (findings,) = verdict_messages(fake, "changes-needed")
    assert "follow-up pull request" in findings and "mark it ready" not in findings
    assert SIBLING_SWEEP_ASK in findings  # #4430: the sweep before a follow-up's push too
    assert ACCEPT_OPTION_ASK in findings  # #5121 review: every verdict path offers it
    # So are the deck's own reviewer's findings, which come by ``on_findings`` (#4189 review).
    text = f"Review of {PR} at {HEAD[:12]}: fix x"
    assert await fake.service.stale_findings(WORK, text, "", "r1") == ""
    assert await fake.service.on_findings(WORK, "r1", text, "https://x/1")
    deck = [t for _c, m, t in fake.told if m.endswith(":findings:r1")]
    assert len(deck) == 1 and "follow-up pull request" in deck[0]
    assert "mark the pull request ready again" not in deck[0]
    assert f"follow-up pull request. {SIBLING_SWEEP_ASK}" in deck[0]


async def test_open_pull_findings_still_ask_for_a_push(fake):
    text = f"Review of {PR} at {HEAD[:12]}: fix x"
    assert await fake.service.stale_findings(WORK, text, "", "r1") == ""
    assert await fake.service.on_findings(WORK, "r1", text, "https://x/1")
    (told,) = [t for _c, m, t in fake.told if m.endswith(":findings:r1")]
    assert "mark the pull request ready again" in told and "follow-up" not in told
    # The sibling sweep comes before the push (#4406, #4430).
    assert f"Fix the findings. {SIBLING_SWEEP_ASK} Then push and mark the pull request" in told
    # A finding that repeats an earlier round's is fixed at the shared cause, named (#4497).
    assert "When a finding repeats an earlier round's finding" in told
    assert "fix the cause they share, not only the place named" in told
    assert "say in your reply which cause that was" in told
    # A repeat marked as a design finding keeps its redesign rule (#4497 helper checks).
    picks = f'"{DESIGN_FINDING_MARK}" is not fixed this way: the owner picks how it is answered'
    assert "first, unless it is a rare case left as it is." in told
    assert picks in told
    # Within it, the outside call's defaults are looked up before a fix relies on them (#4499).
    assert "look up that call's defaults first (timeouts, retries, caching" in told
    assert "which defaults you checked and why each fits" in told
    # And an existing guard is named before a second one is added (#4802).
    assert "look for one the code already has" in told and "add no second one" in told
    # So does the reviewer's own changes-needed verdict on an open pull request.
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", ())
    (verdict,) = verdict_messages(fake, "changes-needed")
    assert (
        f"Fix the findings. {SIBLING_SWEEP_ASK} {ACCEPT_OPTION_ASK} Then push and mark it ready"
        in verdict
    )


async def test_a_second_copy_of_the_pass_the_deck_merged_on_tells_nothing(fake):
    await passed(fake)
    assert fake.pulls[PR].state == "MERGED"
    # GitHub's merge event forgets the pull request's history (``forget_reviews``), so the
    # replay is told apart by what the Work's chat was told, not by the history (#4189 review).
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    assert fake.forgotten
    fake.events.clear()
    before = list(fake.told)
    await passed(fake)
    assert fake.told == before
    # Findings told after the merge, then a newer pass at the same head: that pass is news.
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", ())
    assert len(verdict_messages(fake, "changes-needed")) == 1
    assert "told as merged" in await passed(fake)
    assert len(verdict_messages(fake, "late-pass")) == 1


async def test_a_held_pass_on_a_pull_closed_unmerged_is_refused_and_told(fake):
    """#4124: nothing will merge it, so the chat must not go on waiting for the pass."""
    timed(fake)
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append(pulls)
    del fake.digests[(PR, HEAD)]
    await passed(fake)
    fake.set(PR, state="CLOSED")
    await fake.service.evaluate(WORK)
    assert HELD_PASSES not in fake.entry and fake.passed() is None
    (told,) = verdict_messages(fake, "refused")
    assert "closed without merging" in told and answered == [[PR]]
    assert verdict_settled(await passed(fake))  # the comment itself has nothing left to tell


async def test_an_unreadable_verdict_is_told_once_from_a_reviewer_only(fake):
    """#3161: a malformed ``/reviewed`` comment used to leave the Work waiting in silence."""
    fake.policy = release_policy(release={"allow": ["review-bot[bot]"]})
    url = "https://github.com/eerovil/agentdeck/issues/7#issuecomment-3"
    assert "may not" in await fake.service.on_unreadable_verdict(WORK, url, by="someone")
    assert fake.told == []
    why = "the diff digest is 55 characters long, not 64"
    for _ in range(2):
        await fake.service.on_unreadable_verdict(WORK, url, by="review-bot[bot]", why=why)
    assert [m for _c, m, _t in fake.told] == [f"work-release:{WORK}:verdict:unreadable:{url}"]
    assert "could not be read" in fake.told[0][2] and url in fake.told[0][2]
    assert f"({why})" in fake.told[0][2]  # #4856: the reason, not a guess at it


async def test_changes_needed_on_an_unreadable_pull_still_replaces_its_pass(fake):
    """#3956: the history holds the only pass, so findings about its short head must land at
    the full head even when the pull request cannot be read just then."""
    fake.policy = Policy(auto_release=False)
    await passed(fake)
    real = fake.service.ports.read_pull

    async def unreadable(ref):
        return None

    fake.service.ports = replace(fake.service.ports, read_pull=unreadable)
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    fake.service.ports = replace(fake.service.ports, read_pull=real)
    assert fake.passed() is None and fake.events[-1].head == HEAD
    assert "no review pass" in await fake.service.evaluate(WORK)


@pytest.mark.parametrize("failure", ["raises", "false"])
async def test_a_verdict_the_history_will_not_store_merges_nothing(fake, failure):
    """#3956 review: the history is the only record of a verdict, so a write that failed is
    never acknowledged as a pass, and findings that failed hold the head they were about."""
    note = fake.note

    def broken(*args, **kwargs):
        if failure == "raises":
            raise RuntimeError("database is locked")
        return False

    fake.service.ports.review_event = broken
    assert "could not be recorded" in await passed(fake)
    assert fake.merged == [] and fake.passed() is None
    assert not [told for told in fake.told if ":verdict:pass:" in told[1]]
    fake.service.ports.review_event = note
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1")
    assert fake.merged == [(PR, "merge")]
    # An older pass and findings that were not written: held until a newer verdict lands.
    fake.set(PR, state="OPEN")
    fake.merged.clear()
    fake.service.ports.review_event = broken
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    fake.service.ports.review_event = note
    assert fake.passed() is not None, "the pass is still the newest row"
    assert "could not be recorded" in await fake.service.evaluate(WORK)
    assert fake.merged == []
    # The base merged in (same diff, green): the hold follows the pull request, so the older
    # pass is neither carried to the new head nor merged there.
    fake.digests[(PR, OTHER)] = DIGEST
    fake.green = {HEAD, OTHER}
    fake.set(PR, head=OTHER)
    assert "could not be recorded" in await fake.service.evaluate(WORK)
    assert fake.merged == [] and not [e for e in fake.events if e.key.startswith("carried:")]
    fake.set(PR, head=HEAD)
    fake.now += 1
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:2")
    assert fake.merged == [(PR, "merge")] and "unrecorded" not in fake.entry


async def test_a_failed_finding_delivered_late_is_lifted_by_a_newer_pass(fake):
    """#3956 review: the hold is dated by the failed comment's own time, so a pass made after
    it lifts it even when both arrive long after they were posted."""
    note = fake.note
    fake.green = set()
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1", at=50.0)
    fake.service.ports.review_event = lambda *args, **kwargs: False
    late = {"source": "comment:2", "at": 100.0}  # posted at 100, taken at the clock's 1000
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", **late)
    fake.service.ports.review_event = note
    fake.green = {HEAD}
    assert "could not be recorded" in await fake.service.evaluate(WORK)
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:3", at=200.0)
    assert fake.merged == [(PR, "merge")] and "unrecorded" not in fake.entry


async def test_a_merge_press_whose_pass_is_not_stored_records_nothing(fake):
    """#3956 review: with no reviewer (#3623) the press is the pass; one the history did not
    store must not leave the press approved and waiting for a pass nobody will give."""
    fake.policy = Policy(auto_release=False)
    fake.service.ports = replace(fake.service.ports, press_is_review=True)
    note = fake.service.ports.review_event
    fake.service.ports = replace(fake.service.ports, review_event=lambda *a, **k: False)
    with pytest.raises(PressRefused, match="could not be recorded"):
        await fake.service.request_merge(WORK, fresh=True)
    assert "asked" not in fake.entry and fake.service.approval(WORK) == "offered"
    fake.service.ports = replace(fake.service.ports, review_event=note)
    await fake.service.request_merge(WORK, fresh=True)
    assert fake.merged == [(PR, "merge")]


async def test_deck_findings_not_stored_hold_until_a_pass_made_after_them(fake):
    """#3956 review: the deck reviewer's findings come in as they are made, so their hold is
    dated as their row would have been, and a pass made after it lifts it."""
    note = fake.note
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1", at=50.0)
    fake.merged.clear()
    fake.set(PR, state="OPEN")
    text = f"Review of {PR} at {HEAD[:9]}: fix x"
    assert await fake.service.stale_findings(WORK, text, "", "r1") == ""
    fake.service.ports.review_event = lambda *args, **kwargs: False
    await fake.service.on_findings(WORK, "r1", text, "https://x/1")
    fake.service.ports.review_event = note
    assert fake.entry["unrecorded"][PR]["at"] == fake.now
    assert "could not be recorded" in await fake.service.evaluate(WORK)
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="c2", at=fake.now + 1)
    assert fake.merged == [(PR, "merge")] and "unrecorded" not in fake.entry


async def test_an_older_failed_verdict_arriving_later_keeps_the_newer_hold(fake):
    """#3956 review: failed changes-needed at t=200, then an older one at t=150 delivered later
    and failing too; a stored pass at t=175 sits between and must not lift the hold."""
    note = fake.note
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1", at=175.0)
    fake.merged.clear()
    fake.set(PR, state="OPEN")
    fake.service.ports.review_event = lambda *args, **kwargs: False
    for source, at in (("comment:3", 200.0), ("comment:2", 150.0)):
        await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", source=source, at=at)
    fake.service.ports.review_event = note
    assert fake.entry["unrecorded"][PR]["at"] == 200.0
    assert "could not be recorded" in await fake.service.evaluate(WORK)
    assert fake.merged == []


async def test_a_pass_waits_for_a_review_asked_again_at_its_head(fake):
    """#3956 review: an ask after the pass on the same head is answered before it merges; a
    review chat opened since is not an ask (one listing a passed pull request posts nothing
    about it, #3341)."""
    fake.green = set()
    await passed(fake)
    fake.note(PR, HEAD, "chat", "c1", fake.now + 1, {"chat": "eerovil/review-chats#9"})
    assert fake.service.passed_since(WORK, PR, HEAD, 0.0)
    fake.note(PR, HEAD, "asked", "a1", fake.now + 2, {})
    fake.green = {HEAD}
    assert "no review pass" in await fake.service.evaluate(WORK)
    assert fake.merged == [] and not fake.service.passed_since(WORK, PR, HEAD, 0.0)
    fake.now += 3
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:3")
    assert fake.merged == [(PR, "merge")]


async def test_a_base_update_carries_no_pass_a_review_was_asked_again_after(fake):
    """#3956 review escalation: pass, ask again, then the base merged in: the old pass must
    not reach the new head before the asked review answers, whichever head was asked."""
    fake.green = {HEAD, OTHER}
    fake.digests[(PR, OTHER)] = DIGEST
    third = "c" * 40
    fake.green.add(third)
    fake.digests[(PR, third)] = DIGEST
    # Asked at the passed head, at the new one, or at a head in between that a second base
    # update has since left (H1 passes, asked at H2, the base merged in again to H3).
    for asked_at, current in ((HEAD, OTHER), (OTHER, OTHER), (OTHER, third)):
        fake.events.clear()
        fake.set(PR, head=HEAD, state="OPEN")
        await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1")
        fake.merged.clear()
        fake.note(PR, asked_at, "asked", f"a-{asked_at[0]}", fake.now + 1, {})
        fake.set(PR, head=current, state="OPEN")
        assert "no review pass" in await fake.service.evaluate(WORK)
        assert fake.merged == [] and not [e for e in fake.events if e.key.startswith("carried:")]
    # #4658: the same when the ask, or a verdict at the new head, lands while the digest is read.
    ports = fake.service.ports
    for kind in ("asked", "changes"):
        fake.events.clear()
        fake.set(PR, head=HEAD, state="OPEN")
        await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1")
        fake.merged.clear()

        async def digest(ref, head, kind=kind):
            fake.note(PR, OTHER, kind, "meanwhile", fake.now + 1, {})
            return DIGEST

        fake.service.ports = replace(ports, digest=digest)
        fake.set(PR, head=OTHER, state="OPEN")
        assert "no review pass" in await fake.service.evaluate(WORK)
        assert fake.merged == [] and not [e for e in fake.events if e.key.startswith("carried:")]
    fake.service.ports = ports
    # With no ask since, the same base update carries it (#3314).
    fake.events.clear()
    fake.set(PR, head=HEAD, state="OPEN")
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:2")
    fake.merged.clear()
    fake.set(PR, head=OTHER, state="OPEN")
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]


async def test_a_second_no_code_fix_at_one_head_writes_its_own_pass(fake):
    """#3956 review escalation: each no-code fix answers its own verdict, so the second one at
    an unchanged head is a new pass row, not the first one's key read as already stored."""
    fake.policy = Policy(auto_release=False)
    for n in (1, 2):
        fake.now += 10
        source = f"comment:{n}"
        await fake.service.on_verdict(WORK, "no-code", HEAD[:12], DIGEST, source=source)
        assert fake.service.no_code_head(WORK, PR) is not None
        assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, HEAD))
        # Its pass now stands, and a later doc-only push keeps it (#4257).
        assert fake.passed() is not None and fake.service.no_code_head(WORK, PR) == (HEAD, None)
    assert len([e for e in fake.events if e.key.startswith("no-code-fixed:")]) == 2


async def test_changes_needed_and_a_refused_pass_are_told(fake):
    answered = []
    fake.service.on_review_answer = lambda chat, pulls, work_id: answered.append((chat, pulls))
    assert "digest does not match" in await passed(fake, digest="e" * 64)
    # The refusal is told, which ends the chat's wait as a verdict would (#4124).
    assert answered == [(fake.told[0][0], [PR])]
    assert ":verdict:refused:" in fake.told[0][1]
    answered.clear()
    fake.told.clear()
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], DIGEST)
    # A verdict taken ends the chat's review waits without a message of their own (#3183).
    assert answered == [(fake.told[0][0], [PR])]
    assert [m for _c, m, _t in fake.told] == [
        f"work-release:{WORK}:verdict:changes-needed:{PR}@{HEAD[:12]}"
    ]
    assert "asks for changes" in fake.told[0][2] and "by the deck's reviewer" in fake.told[0][2]
    # #5120: the one message that always reaches the agent says to offer and recommend
    # "Accept as is", as the findings comment's own ask does.
    assert f"{ACCEPT_OPTION_ASK} Then push" in fake.told[0][2]
    assert ACCEPT_RECOMMEND in SHIP_ASK and ACCEPT_RECOMMEND in REVIEW_FIX_PRICE_ASK
    assert ACCEPT_OPTION_ASK in NO_CODE_TEXT
    assert ACCEPT_RECOMMEND.startswith('Recommend "Accept as is"')  # not Ship now
    # #5539: the questions these messages ask price each option with its review rounds.
    assert REVIEW_ROUND_COST in ACCEPT_OPTION_ASK and REVIEW_ROUND_COST in NO_CODE_TEXT
    assert REVIEW_ROUND_COST in MINOR_TEXT and REVIEW_ROUND_COST in OWNER_CALL_ASK
    # Findings the store would not keep leave the wait, and are told again next time.
    ports = fake.service.ports
    fake.service.ports = replace(ports, tell=lambda chat, message_id, text: False)
    assert not await fake.service.on_findings(WORK, "req-1", "1. off by one", "https://x/1")
    assert len(answered) == 1
    fake.service.ports = ports
    assert await fake.service.on_findings(WORK, "req-1", "1. off by one", "https://x/1")
    assert answered[1:] == [(fake.told[0][0], None)]
    assert fake.told[-1][1] == f"work-release:{WORK}:findings:req-1"
    # Findings about a commit the branch has left are dropped, and nothing is told (#3192).
    told = len(fake.told)
    stale = await fake.service.on_verdict(WORK, "changes-needed", OTHER[:12], DIGEST)
    assert verdict_settled(stale) and "moved past" in stale
    assert len(fake.told) == told
    assert verdict_settled(await passed(fake)) and not verdict_settled("not released by the deck")
    # Findings comments are checked the same way, by the head their heading names (#3192).
    assert findings_target("Review findings for PR #9 at `ABCDEF1`: x", "Eerovil/AgentDeck") == (
        "eerovil/agentdeck#9", "abcdef1"
    )
    assert findings_target("/claude Review of agentdeck#9 at abcdef1", "eerovil/x") == (
        "eerovil/agentdeck#9", "abcdef1"
    )
    assert findings_target("Review of o/r#9: no head named", "eerovil/x") is None
    # An escalation's heading names its head (#4069), but it is not findings to drop as stale.
    escalation = "Review loop escalated to the operator for PR #9 at `ABCDEF1`\n\nAt 1234567: X"
    assert heading_targets(escalation, "Eerovil/x") == {"eerovil/x#9": "abcdef1"}
    assert findings_target(escalation, "eerovil/x") is None
    # One review covers a Work's pull requests, so a heading may name each; the body never does.
    both = "/claude\nReview findings for o/r#9 at abcdef1 and `q/s#3` at `1234567`:\n\n"
    both += "#4 at 7654321"
    assert heading_targets(both, "x/y") == {"o/r#9": "abcdef1", "q/s#3": "1234567"}
    old_form = "Review loop escalated to the operator\n\nFor PR #9 at abcdef1: X"
    assert heading_targets(old_form, "eerovil/x") == {} and heading_targets("", "o/r") == {}
    stale = fake.service.stale_findings
    assert "moved past" in await stale(WORK, f"Review of {PR} at {OTHER[:9]}", "")
    assert await stale(WORK, f"Review of {PR} at {HEAD[:9]}", "") == ""
    assert await stale(WORK, f"Review of {PR} at abc", "") == ""
    # A pull request that is not this Work's is never read as its own.
    assert await stale(WORK, f"Review of #9 at {OTHER[:9]}", "eerovil/issues") == ""


async def test_a_verdict_about_a_head_left_only_by_a_base_merge_still_counts(fake):
    """#3314: the router reviews no new head it proved a base merge away, so the old head's
    verdict is the one that stands, findings and pass alike."""
    # The router proved HEAD a base merge away from OTHER: it wrote OTHER's findings at HEAD,
    # carried from it, in HEAD's history (#3955).
    fake.note(PR, HEAD, "changes", f"carried:{PR}@{HEAD}", 0.0, {"carried_from": OTHER})
    assert await fake.service.stale_findings(WORK, f"Review of {PR} at {OTHER[:12]}", "") == ""
    # Not proven (a push, or the same lines moved elsewhere): moved past, and no pass.
    stale = await fake.service.stale_findings(WORK, f"Review of {PR} at {'c' * 12}", "")
    assert "moved past" in stale
    assert "not open at" in await passed(fake, head="c" * 40)
    assert "digest does not match" in await passed(fake, head=OTHER, digest="e" * 64)
    await passed(fake, head=OTHER)
    assert fake.passed().head == HEAD
    # It stands at the current head in its history, naming the head the reviewer read (#3957).
    assert [(row[1], row[2], row[4]["carried_from"]) for row in fake.history[1:]] == [
        (HEAD, "pass", OTHER[:12]),
    ]


async def test_a_no_code_verdict_holds_the_merge_and_its_fix_passes_with_no_review(fake):
    """#3322: findings that need no code change hold the merge, and once they are fixed the
    review that asked for them counts as a pass at the fixed head."""
    files = {"src/a.py", "docs/a.md"}

    async def pull_files(pull):
        return set(files)

    fake.service.ports.pull_files = pull_files
    # A digest the diff does not have holds as changes-needed: its fix is reviewed again.
    answer = await fake.service.on_verdict(WORK, "no-code", HEAD[:12], "e" * 64)
    assert "reviewed again" in answer and fake.service.no_code_head(WORK, PR) is None
    assert "asks for changes" in fake.told[-1][2]
    answer = await fake.service.on_verdict(WORK, "no-code", HEAD[:12], DIGEST)
    assert answer == f"no-code fixes needed on {PR}" and fake.merged == []
    assert fake.told[-1][1] == f"work-release:{WORK}:verdict:no-code:{PR}@{HEAD[:12]}"
    assert "No new review runs" in fake.told[-1][2] and "`*.md`" in fake.told[-1][2]
    assert fake.service.no_code_head(WORK, PR) == (HEAD, frozenset(files))
    # The agent pushed doc files: the pass is at the new head, which merges once tested.
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.green = {OTHER}
    assert "not open at" in await fake.service.no_code_fixed(WORK, PR, "c" * 40)
    # #5509 review: a proof made for another verdict answers nothing and writes nothing.
    stale = await fake.service.no_code_fixed(WORK, PR, OTHER, source="pass:replaced")
    assert "changed while its push was compared" in stale and fake.merge_heads == []
    held = fake.service._doc_fix_verdict(PR)
    answer = await fake.service.no_code_fixed(WORK, PR, OTHER, source=held.key)
    assert verdict_settled(answer) and fake.merge_heads == [OTHER]
    assert fake.passed().head == OTHER and fake.passed().data["no-code"] == HEAD
    # Tested, so the pass sends nothing (#4253); it is recorded as told all the same.
    assert f"verdict:pass:{PR}@{OTHER[:12]}" in fake.entry["told"]
    assert not any(":verdict:pass:" in key for _chat, key, _text in fake.told)
    # The pass it wrote is a standing pass: a doc-only push keeps it, its own head needs none.
    assert fake.service.no_code_head(WORK, PR) == (OTHER, None)
    assert "already passed at" in await fake.service.no_code_fixed(WORK, PR, OTHER)
    # Any other verdict on the pull request replaces a no-code one.
    fake.set(PR, state="OPEN")
    await fake.service.on_verdict(WORK, "no-code", OTHER[:12], "e" * 64)
    await fake.service.on_verdict(WORK, "changes-needed", OTHER[:12], "")
    assert fake.service.no_code_head(WORK, PR) is None


async def test_a_minor_verdict_lets_a_small_fix_pass_with_no_review(fake):
    """#4474: a ``minor`` verdict holds the merge as ``no-code`` does, says so to the agent,
    marks its row so the router allows a small code fix, and its fix passes as a minor one."""
    from agentdeck.work_release import MINOR_LINES

    files = {"src/a.py"}

    async def pull_files(pull):
        return set(files)

    fake.service.ports.pull_files = pull_files
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], "e" * 64)
    assert "minor verdict does not match" in answer and fake.service.no_code_head(WORK, PR) is None
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST)
    assert answer == f"minor fixes needed on {PR}" and fake.merged == []
    key, text = fake.told[-1][1:]
    assert key == f"work-release:{WORK}:verdict:minor:{PR}@{HEAD[:12]}"
    assert "minor fixes" in text and f"at most {MINOR_LINES} lines" in text
    assert "look up that call's defaults first" in text  # #4499: a minor fix can add a call
    assert "look for one the code already has" in text  # #4802 helpers: a minor guard too
    assert ACCEPT_OPTION_ASK in text  # #5121 review: every verdict path offers it
    assert fake.service.no_code_head(WORK, PR) == (HEAD, frozenset(files), True)
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.green = {OTHER}
    assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, OTHER))
    passed = fake.passed()
    assert passed.head == OTHER and passed.data["minor"] and passed.key.startswith("minor-fixed:")
    assert fake.merge_heads == [OTHER]
    # Its pass is a standing pass: after it only doc files keep it, no code at all.
    assert fake.service.no_code_head(WORK, PR) == (OTHER, None)


@pytest.mark.parametrize("verdict", ["minor", "no-code"])
async def test_a_no_code_verdict_holds_at_a_head_that_waited_on_its_review(fake, verdict):
    """#5190 design review: a push with the same diff waits on the running review instead of
    replacing it. That review's ``minor`` or ``no-code`` verdict names the head it read, which
    the branch has left: it holds at the waiting live head, as it would at its own; the same
    verdict about a head nothing waits on is dropped as moved past."""
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = DIGEST
    fake.note(PR, HEAD, "asked", f"asked:{PR}@{HEAD}", fake.now, {"digest": DIGEST})
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST)
    assert "moved past" in answer and fake.service.no_code_head(WORK, PR) is None
    fake.now += 5
    data = {"on": HEAD, "chat": "review-1", "digest": DIGEST, "via": HEAD}
    fake.note(PR, OTHER, "waits", f"waits:{PR}@{OTHER}", fake.now, data)
    fake.now += 5
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST)
    assert answer == f"{verdict} fixes needed on {PR}" and fake.merged == []
    assert fake.service.no_code_head(WORK, PR)[0] == OTHER
    # Recorded at the live head, where the router's held start finds it.
    row = [event for event in fake.events if event.kind == "no_code"][-1]
    assert row.head == OTHER.lower()


@pytest.mark.parametrize("verdict", ["pass", "no-code", "changes-needed"])
@pytest.mark.parametrize("link", ["carried", "waits"])
async def test_an_older_heads_late_verdict_answers_no_round_asked_at_the_live_head(
    fake, verdict, link
):
    """#5193 review: HEAD's answer reached OTHER (carried by a base merge, or OTHER waited on
    HEAD's running review), then a review was asked at OTHER itself. A verdict about HEAD
    posted after that ask answers OTHER's new round of nothing: no row, nothing merges."""
    fake.green = set()
    fake.note(PR, HEAD, "asked", "ask:1", fake.now, {"digest": DIGEST})
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = DIGEST
    fake.now += 5
    if link == "carried":
        await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now)
        fake.note(PR, OTHER, "changes", "carried:1", fake.now, {"carried_from": HEAD})
    else:
        data = {"on": HEAD, "chat": "", "digest": DIGEST, "via": HEAD}
        fake.note(PR, OTHER, "waits", "waits:1", fake.now, data)
        await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now + 1)
        assert standing_verdict(at_head(fake.events, OTHER)) is not None
    fake.now += 5
    fake.note(PR, OTHER, "asked", "ask:2", fake.now, {"digest": DIGEST})
    rows = len(fake.events)
    fake.now += 5
    await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST, source="comment:9", at=fake.now)
    assert len(fake.events) == rows
    assert standing_verdict(at_head(fake.events, OTHER)) is None
    fake.green = {OTHER}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == []


@pytest.mark.parametrize("verdict", ["minor", "no-code"])
async def test_a_minor_verdict_on_a_design_finding_holds_as_changes_needed(fake, verdict):
    """#4858: a reviewer sent a design finding, then ``minor``; the deck told the agent a
    small push would pass, skipping the redesign the owner approves first. Findings a base
    merge carried to a newer head are read under the head the reviewer read."""
    text = (
        f"Review findings for PR {PR} at {HEAD}\n\n"
        "1. **Design finding (safety), `notes/a.html:119`** - the same flaw again.\n"
        "2. cosmetic, `notes/a.html:72` - a typo."
    )
    data = {"text": text, "carried_from": "f" * 12}
    fake.note(PR, HEAD, "findings", f"findings:0:{PR}", fake.now, data)
    assert fake.service._design_round(PR, "f" * 40)
    assert not fake.service._design_round(PR, "e" * 40)
    fake.note(PR, HEAD, "findings", f"findings:1:{PR}", fake.now, {"text": text})
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST)
    assert answer.startswith(f"changes needed on {PR}") and "design finding" in answer
    assert fake.service.no_code_head(WORK, PR) is None and fake.merged == []
    assert "asks for changes" in fake.told[-1][2]
    row = [event for event in fake.events if event.kind == "changes"][-1]
    assert not row.data.get("minor") and "asked" not in row.data
    # Ordinary findings keep the reviewer's word.
    fake.now += 5
    fake.note(PR, HEAD, "findings", f"findings:2:{PR}", fake.now, {"text": "1. a typo"})
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST)
    assert answer == f"{verdict} fixes needed on {PR}"
    # #5193 review: OTHER waited on HEAD's review, so the router wrote HEAD's design findings
    # at OTHER, naming HEAD; the minor verdict about HEAD that follows holds as well.
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = DIGEST
    fake.now += 5
    fake.note(PR, HEAD, "asked", f"asked:3:{PR}", fake.now, {"digest": DIGEST})
    fake.now += 5
    data = {"on": HEAD, "chat": "", "digest": DIGEST, "via": HEAD}
    fake.note(PR, OTHER, "waits", f"waits:{PR}@{OTHER}", fake.now, data)
    fake.now += 5
    data = {"told": True, "text": text, "carried_from": HEAD}
    fake.note(PR, OTHER, "findings", f"findings:3:{PR}", fake.now, data)
    answer = await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST)
    assert answer.startswith(f"changes needed on {PR}") and "design finding" in answer
    assert fake.service.no_code_head(WORK, PR) is None and fake.merged == []


def test_a_design_finding_is_read_in_every_shape_a_reviewer_writes():
    """#4858: numbered, bulleted, bold, with or without a colon; never a quote or prose."""
    from agentdeck.work_release import has_design_finding

    for line in (
        "Design finding: bug, `a.py:1`",
        "1. Design finding: bug (safety), `a.md:135`",
        "2. **Design finding (safety), `a.html:119`** - x",
        "- *Design finding*: x",
        "  3) design finding - x",
        "Design findings: two of them",
        "### Design finding: x",
        "**1. Design finding**: x",
        "1. [Design finding] x",
        "- [ ] Design finding: x",
        "1. `Design finding`: x",
    ):
        assert has_design_finding(f"Review of x\n\n{line}"), line
    for line in (
        "> 1. Design finding: quoted",
        "No design finding here.",
        "",
        "1. bug: x",
        "Design finding: none.",
        "Design finding: n/a",
        "Design finding procedure does not apply.",
    ):
        assert not has_design_finding(line), line


def late_scene(fake, files=frozenset({"src/a.py"}), ahead=True):
    """#4474: the review of HEAD asked with DIGEST and came back with findings; the agent then
    pushed its fix to OTHER, which the reviewer's own ``minor`` line has not seen yet."""
    fake.now += 5
    fake.note(PR, HEAD, "asked", f"asked:1:{PR}", fake.now, {"digest": DIGEST})
    data = {"chat": f"{CHATS}#1", "round": RX}
    fake.note(PR, HEAD, "chat", f"chat:{CHATS}#1:{PR}@{HEAD}", fake.now, data)
    fake.now += 5
    fake.note(PR, HEAD, "findings", f"findings:1:{PR}", fake.now, {"text": "nit"})
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.green = {OTHER}
    reads, checked = [], []

    async def late_read(pull, old, live):
        reads.append((pull, old, live))
        return ahead, (set(files) if files is not None else None)

    async def on_late(work_id, pull):
        checked.append((work_id, pull))

    fake.service.ports.late_read = late_read
    fake.service.on_late = on_late
    fake.now += 5
    return reads, checked


async def test_a_minor_verdict_after_its_fix_was_pushed_checks_that_fix(fake):
    """#4474: a ``minor`` verdict about the head the agent just left (its fix pushed a second
    before the verdict came) is kept at that head, the agent is told its push is checked, the
    router checks it, and a small fix passes with no second review."""
    reads, checked = late_scene(fake)
    said = {"source": "comment:5", "at": fake.now, "stamp": RX}
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST, **said)
    assert answer.startswith("late verdict taken") and verdict_settled(answer)
    assert reads == [(PR, HEAD, OTHER)] and checked == [(WORK, PR)]
    row = [event for event in fake.events if event.kind == "no_code"][-1]
    assert row.head == HEAD and row.data["late"] == OTHER and row.data["minor"]
    assert row.data["files"] == ["src/a.py"] and row.data["told"]
    key, text = fake.told[-1][1:]
    assert key == f"work-release:{WORK}:verdict:minor:{PR}@{HEAD[:12]}"
    assert f"came after you pushed {OTHER[:12]}" in text and "minor fixes" in text
    assert fake.service.no_code_head(WORK, PR) == (HEAD, frozenset({"src/a.py"}), True)
    # Keyed by its comment, so the #4478 read-back never hands that comment on again.
    assert row.key == f"comment:5:{PR}"
    # The deck went down before the fix check: the same comment delivered again runs the
    # check once more, with no second row and no second message (#4504 review).
    told = len(fake.told)
    again = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST, **said)
    assert again.startswith("late verdict taken") and checked == [(WORK, PR)] * 2
    assert len([event for event in fake.events if event.kind == "no_code"]) == 1
    assert len(fake.told) == told
    # The fix check the router runs passes the live head as a minor fix, and merges it.
    assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, OTHER))
    passed = fake.passed()
    assert passed.head == OTHER and passed.key.startswith("minor-fixed:")
    # Once the fix passed, the same comment again checks nothing more.
    after = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST, **said)
    assert not after.startswith("late verdict taken") and checked == [(WORK, PR)] * 2


async def test_a_late_no_code_verdict_with_unread_files_keeps_doc_files_only(fake):
    """#4474: the files at the old head unread (a diff too big to list): the row has none, so
    only a doc-file fix passes, as for a ``no-code`` verdict whose files were unread."""
    late_scene(fake, files=None)
    answer = await fake.service.on_verdict(WORK, "no-code", HEAD[:12], DIGEST)
    assert answer.startswith("late verdict taken")
    assert fake.service.no_code_head(WORK, PR) == (HEAD, None)


@pytest.mark.parametrize(
    "case",
    ["no-port", "digest", "behind", "no-findings", "answered-since", "other-round", "merged"],
)
async def test_a_late_minor_verdict_is_dropped_unless_it_still_answers_its_round(fake, case):
    """#4474: a late verdict is kept only for the round it answers: findings at its head, the
    digest the deck gave there, the live head built on it, the pull request open and nothing
    answered since; anything else is dropped as before, and its fix is reviewed as usual."""
    reads, checked = late_scene(fake)
    digest, stamp = DIGEST, RX
    if case == "no-port":
        fake.service.ports.late_read = None
    elif case == "digest":
        digest = "e" * 64
    elif case == "behind":
        late_scene(fake, ahead=False)
    elif case == "no-findings":
        fake.events = [event for event in fake.events if event.kind != "findings"]
    elif case == "answered-since":
        fake.note(PR, OTHER, "findings", f"findings:2:{PR}", fake.now, {"text": "more"})
        fake.now += 5
    elif case == "other-round":
        stamp = RY
        data = {"chat": f"{CHATS}#2", "round": RY}
        fake.note(PR, OTHER, "chat", f"chat:{CHATS}#2:{PR}@{OTHER}", fake.now, data)
    elif case == "merged":
        fake.set(PR, state="MERGED")
    told = len(fake.told)
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], digest, stamp=stamp)
    assert not answer.startswith("late verdict taken"), answer
    assert not any(event.kind == "no_code" for event in fake.events)
    assert checked == [] and len(fake.told) == told


async def test_a_late_minor_verdict_survives_the_review_its_fix_push_started(fake):
    """#4474: the fix push opened a review chat at the live head before the verdict came: that
    newer chat, unanswered, does not replace the old round; one at another answered head, or
    a newer chat at the old head, does."""
    late_scene(fake)
    data = {"chat": f"{CHATS}#2", "round": RY}
    fake.note(PR, OTHER, "asked", f"asked:2:{PR}", fake.now, {"digest": "e" * 64})
    fake.note(PR, OTHER, "chat", f"chat:{CHATS}#2:{PR}@{OTHER}", fake.now, data)
    fake.now += 5
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST, stamp=RX)
    assert answer.startswith("late verdict taken"), answer


async def test_a_late_minor_verdict_is_dropped_after_a_newer_chat_at_its_own_head(fake):
    """#4474: a review asked again at the old head (a newer round there) replaces the round
    the verdict answers."""
    late_scene(fake)
    data = {"chat": f"{CHATS}#2", "round": RY}
    fake.note(PR, HEAD, "chat", f"chat:{CHATS}#2:{PR}@{HEAD}", fake.now, data)
    fake.now += 5
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST, stamp=RX)
    assert "replaced" in answer and not any(event.kind == "no_code" for event in fake.events)


async def test_a_late_minor_verdict_on_an_accepted_round_keeps_only_its_row(fake):
    """#4474: the owner accepted the findings at the old head already: the verdict's row is
    kept there, nobody is told, and no fix check runs."""
    _reads, checked = late_scene(fake)
    fake.note(PR, HEAD, "accepted", f"accepted:{PR}", fake.now, {"note": "ok"})
    fake.now += 5
    told = len(fake.told)
    answer = await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST, stamp=RX)
    assert "review round is settled" in answer and checked == [] and len(fake.told) == told
    assert [event.head for event in fake.events if event.kind == "no_code"] == [HEAD]


async def test_a_doc_only_push_keeps_a_standing_pass_with_no_review(fake):
    """#4257: a push of doc files alone after a pass (a diagram or guide fix) keeps that pass
    at the new head, with no new review; a pass asked about again, or findings after it, keep
    nothing, and the passed head itself needs no second pass."""
    fake.policy = Policy(auto_release=False)
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:1")
    assert fake.service.no_code_head(WORK, PR) == (HEAD, None)
    assert "already passed at" in await fake.service.no_code_fixed(WORK, PR, HEAD)
    # A review asked for again at the passed head: its own verdict decides.
    fake.note(PR, HEAD, "asked", f"asked:{PR}@{HEAD}", fake.now + 1, {})
    assert fake.service.no_code_head(WORK, PR) is None
    assert "no no-code verdict or standing pass" in await fake.service.no_code_fixed(
        WORK, PR, OTHER
    )
    fake.now += 5
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:2")
    assert fake.service.no_code_head(WORK, PR) == (HEAD, None)
    # The agent pushed a diagram fix: the pass carries to the new head, from the passed one.
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.now += 5
    assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, OTHER))
    kept = fake.passed()
    assert kept.head == OTHER and kept.data["doc-only"] == HEAD and kept.key.startswith("doc-only:")
    assert kept.data["carried_from"] == HEAD and kept.data["digest"] == "e" * 64
    assert any(
        ":verdict:pass:" in key and "which passed review" in text for _c, key, text in fake.told
    )
    # A second doc push chains on: each row names only the head before it.
    third = "9" * 40
    assert fake.service.no_code_head(WORK, PR) == (OTHER, None)
    fake.set(PR, head=third)
    fake.digests[(PR, third)] = "f" * 64
    fake.now += 5
    assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, third))
    assert fake.passed().head == third and fake.passed().data["carried_from"] == OTHER
    # Findings after it hold the pull request again: a doc push no longer keeps anything.
    await fake.service.on_verdict(WORK, "changes-needed", third[:12], "")
    assert fake.service.no_code_head(WORK, PR) is None


async def test_a_doc_only_push_after_ship_now_stays_held_by_the_press(fake):
    """#4257: a Ship now pass a doc push keeps still carries its note, so the merge stays held
    by the head the press passed (#4212), not the pushed one."""
    from agentdeck.review_history import SHIP_NOTE, ship_pass_head

    fake.policy = Policy(auto_release=False)
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    await fake.service.owner_accepted(WORK, PR, HEAD, SHIP_NOTE)
    assert fake.service.no_code_head(WORK, PR) == (HEAD, None)
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, OTHER))
    assert fake.passed().data["note"] == SHIP_NOTE
    assert ship_pass_head(fake.service._history(PR), OTHER) == HEAD


async def test_an_owner_accepting_findings_passes_the_head_with_no_review(fake):
    """#3828: findings the owner accepted with no code change pass the reviewed head, which
    merges once green; never a head the branch left."""
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    assert fake.merged == []
    assert "not open at" in await fake.service.owner_accepted(WORK, PR, OTHER, "keep it")
    answer = await fake.service.owner_accepted(WORK, PR, HEAD, " Owner: accept as is ")
    assert verdict_settled(answer) and fake.merge_heads == [HEAD]
    assert fake.passed().kind == "accepted" and fake.passed().data["note"] == "Owner: accept as is"
    assert f"verdict:pass:{PR}@{HEAD[:12]}" in fake.entry["told"]
    assert not any(":verdict:pass:" in key for _chat, key, _text in fake.told)  # #4253


@pytest.mark.parametrize("verdict", ["changes-needed", "no-code"])
async def test_the_reviewers_verdict_line_after_an_acceptance_keeps_the_pass(fake, verdict):
    """#4386: the agent accepts the findings comment, and the reviewer's own verdict line on
    that round lands seconds later. It keeps its row but holds nothing, tells the agent
    nothing, and the pull request merges once green. A review asked for again opens a round
    whose verdict counts."""
    fake.green = set()
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now)
    fake.now += 10
    assert verdict_settled(await fake.service.owner_accepted(WORK, PR, HEAD, "accept as is"))
    told = list(fake.told)
    fake.now += 8
    answer = await fake.service.on_verdict(
        WORK, verdict, HEAD[:12], DIGEST, source="comment:6", at=fake.now
    )
    assert "review round is settled" in answer
    assert fake.told == told and fake.events[-1].kind in ("changes", "no_code")
    assert fake.passed().kind == "accepted"
    fake.green = {HEAD}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [HEAD]


async def test_a_late_verdict_line_after_an_accepted_round_was_carried_keeps_the_pass(fake):
    """#4386 review: the acceptance carried to a doc-only push's head; the reviewer's verdict
    line naming the accepted head lands after it. The carried pass stands and merges."""
    fake.green = set()
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now)
    fake.now += 10
    assert verdict_settled(await fake.service.owner_accepted(WORK, PR, HEAD, "accept as is"))
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.now += 5
    assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, OTHER))
    told = list(fake.told)
    fake.now += 5
    answer = await fake.service.on_verdict(
        WORK, "no-code", HEAD[:12], DIGEST, source="comment:6", at=fake.now
    )
    assert "review round is settled" in answer and fake.told == told
    assert fake.events[-1].head == HEAD and fake.passed().head == OTHER
    fake.green = {OTHER}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [OTHER]


async def test_a_verdict_line_posted_before_a_review_asked_again_at_its_head_moves_nothing(fake):
    """#4386 review: findings at HEAD, the owner accepts, a review is asked again at HEAD
    itself, and only then does the first reviewer's no-code line arrive, posted before that
    ask. Dated by its comment, it answers the old round: the Work stays in line, the agent is
    told nothing, and the new round stays unanswered until its own reviewer replies."""
    fake.green = set()
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now)
    await fake.service.owner_accepted(WORK, PR, HEAD, "accept as is")
    posted = fake.now + 2
    fake.now += 5
    fake.note(PR, HEAD, "asked", "ask:again", fake.now, {})
    told = list(fake.told)
    fake.now += 5
    answer = await fake.service.on_verdict(
        WORK, "no-code", HEAD[:12], DIGEST, source="comment:6", at=posted
    )
    assert "older than its newest" in answer and fake.told == told
    assert standing_verdict(at_head(fake.events, HEAD)) is None
    fake.now += 5
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, at=fake.now)
    assert fake.passed().kind == "pass"


@pytest.mark.parametrize("case", ["accepted, asked at carried", "asked at reviewed", "unaccepted"])
async def test_a_late_verdict_answers_only_the_round_at_the_head_it_names(fake, case):
    """#4386 review: HEAD's round carried to OTHER, then a review asked again. Asked at
    OTHER, HEAD's late no-code line moves nothing (kept at HEAD when HEAD was accepted, where
    it counts for nothing; else not written), and OTHER's own verdict decides; asked at HEAD
    itself, the line answers that new round."""
    fake.green = set()
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now)
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = "e" * 64
    fake.now += 10
    if case == "unaccepted":
        fake.note(PR, OTHER, "changes", "carried:1", fake.now, {"carried_from": HEAD})
    else:
        fake.set(PR, head=HEAD)
        await fake.service.owner_accepted(WORK, PR, HEAD, "accept as is")
        fake.set(PR, head=OTHER)
        fake.now += 5
        assert verdict_settled(await fake.service.no_code_fixed(WORK, PR, OTHER))
    fake.now += 5
    fake.note(PR, HEAD if case == "asked at reviewed" else OTHER, "asked", "ask:2", fake.now, {})
    told, rows = list(fake.told), len(fake.events)
    fake.now += 5
    answer = await fake.service.on_verdict(
        WORK, "no-code", HEAD[:12], DIGEST, source="comment:6", at=fake.now
    )
    if case == "asked at reviewed":
        # Dated after the new ask, it is the new review's own verdict: a review is asked again
        # at the same commit only once no reviewer holds the old chat (``ReviewBusy``), so the
        # old round's line was posted before the ask.
        assert "review round is settled" not in answer
        assert fake.events[-1].kind in ("changes", "no_code")
        return
    # The ask at OTHER ends HEAD's link to it (#5193 review): HEAD's line is refused as about
    # a head the branch left, and writes no row, accepted or not.
    assert verdict_settled(answer) and "moved past" in answer and fake.told == told
    assert len(fake.events) == rows and fake.service.no_code_head(WORK, PR) is None
    fake.now += 5
    answer = await fake.service.on_verdict(WORK, "changes-needed", OTHER[:12], "", at=fake.now)
    assert answer == f"changes needed on {PR}" and fake.events[-1].head == OTHER


@pytest.mark.parametrize("verdict", ["changes-needed", "no-code", "pass"])
@pytest.mark.parametrize("asked_at", ["same head", "carried twice"])
async def test_a_replaced_review_chats_stamped_line_answers_nothing(fake, verdict, asked_at):
    """#4386 review: chat X reviewed HEAD, a review was asked again and chat Y opened (at
    HEAD, or after the branch moved on twice), and only then did X's stamped verdict line
    land, posted after Y's ask, so its time and head cannot tell it is old. Its stamp names
    the replaced chat, whatever the verdict, a pass too: no row, nothing told or merged,
    and Y's verdict decides."""
    fake.green = set()
    opened(fake, HEAD, 3, RX)
    fake.now += 5
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now, stamp=RX)
    y_head = HEAD
    if asked_at == "carried twice":
        for step, y_head in enumerate(("c" * 40, OTHER)):
            fake.set(PR, head=y_head)
            fake.digests[(PR, y_head)] = DIGEST
            fake.now += 5
            fake.note(PR, y_head, "changes", f"carried:{step}", fake.now, {"carried_from": HEAD})
    opened(fake, y_head, 4, RY)
    told, rows = list(fake.told), len(fake.events)
    fake.now += 5
    answer = await fake.service.on_verdict(
        WORK, verdict, HEAD[:12], DIGEST, source="comment:6", at=fake.now, stamp=RX
    )
    # Carried twice, the ask at Y's head ends the link to HEAD (#5193 review): a verdict
    # other than a pass is then refused as about a head the branch left, before its stamp.
    named = f"{CHATS}#3" if asked_at == "same head" or verdict == "pass" else "moved past"
    assert verdict_settled(answer) and named in answer
    assert fake.told == told and len(fake.events) == rows
    assert standing_verdict(at_head(fake.events, y_head)) is None
    fake.green = {HEAD, y_head}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == []
    fake.green = set()
    fake.now += 5
    await fake.service.on_verdict(WORK, "pass", y_head[:12], DIGEST, at=fake.now, stamp=RY)
    assert fake.passed().kind == "pass" and fake.passed().head == y_head
    fake.green = {y_head}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [y_head]


async def test_a_held_pass_whose_chat_is_replaced_before_its_read_is_dropped(fake):
    """#4386 review: X's pass is held for a failed read; Y opens before the read works.
    Read again, the pass answers X's replaced round: dropped, never recorded or merged. Its
    time, before Y's ask, already says so; the stamp kept with the held pass agrees."""
    opened(fake, HEAD, 3, RX)
    plain_read = fake.service.ports.read_pull

    async def unread(ref):
        return None

    fake.service.ports.read_pull = unread
    fake.now += 5
    answer = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, at=fake.now, stamp=RX)
    assert fake.service._holds_pass(WORK), answer
    opened(fake, HEAD, 4, RY)
    fake.service.ports.read_pull = plain_read
    await fake.service._read_held(WORK)
    assert not fake.service._holds_pass(WORK)
    assert fake.passed() is None and fake.merge_heads == []


async def test_a_replaced_chats_late_pass_keeps_the_newer_chats_held_pass(fake):
    """#4421 review: Y's own pass is held for a failed read; X's late pass, from the chat Y
    replaced, answers nothing and leaves Y's held pass alone, so once the read works Y's
    pass is recorded and merges."""
    opened(fake, HEAD, 3, RX)
    opened(fake, HEAD, 4, RY)
    plain_read = fake.service.ports.read_pull

    async def unread(ref):
        return None

    fake.service.ports.read_pull = unread
    fake.now += 5
    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, at=fake.now, stamp=RY)
    assert fake.service._holds_pass(WORK)
    fake.now += 5
    late = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, at=fake.now, stamp=RX)
    assert verdict_settled(late) and fake.service._holds_pass(WORK)
    fake.service.ports.read_pull = plain_read
    await fake.service._read_held(WORK)
    assert not fake.service._holds_pass(WORK)
    assert fake.passed().kind == "pass" and fake.merge_heads == [HEAD]


@pytest.mark.parametrize(
    "replacement",
    ["a sibling's new commit", "a re-ask", "a press", "unmarked", "a press that lost"],
)
async def test_a_chat_replaced_for_a_sibling_keeps_its_pass(fake, replacement):
    """#4665: one review chat lists every pull request of a Work, and a sibling's new commit
    replaced X while it still reviewed this one at HEAD. X's pass is a whole review of HEAD,
    so it is recorded, keyed and told as X's. A chat opened by an ask about this pull request
    (a re-ask, a press, one from before the mark, a press whose own chat lost to Y, which writes
    its ``asked`` row naming Y) is a new review of it, and X's pass answers nothing."""
    opened(fake, HEAD, 3, RX)
    marks = {
        "a sibling's new commit": "eerovil/agentdeck#10",
        "a re-ask": PR,
        "a press": "*",
        "unmarked": "",
        "a press that lost": "eerovil/agentdeck#10",
    }
    opened(fake, HEAD, 4, RY, asked_for=marks[replacement], ask=False)
    if replacement == "a press that lost":
        fake.note(PR, HEAD, "asked", "asked:press", fake.now, {"chat": f"{CHATS}#4"})
    fake.now += 5
    answer = await fake.service.on_verdict(
        WORK, "pass", HEAD[:12], DIGEST, source="", at=fake.now, stamp=RX
    )
    if replacement != "a sibling's new commit":
        assert verdict_settled(answer) and f"{CHATS}#3" in answer
        assert fake.passed() is None and fake.merge_heads == []
        return
    assert "review pass recorded" in answer, answer
    row = fake.passed()
    assert row.kind == "pass" and row.data["chat"] == f"{CHATS}#3"
    assert row.key == f"verdict:pass:{PR}@{HEAD}@{CHATS}#3"
    [(_chat, _note, text)] = fake.noted
    assert f"review chat {CHATS}#3" in text and f"{CHATS}#4" not in text
    assert fake.merge_heads == [HEAD]
    # Y's own answer at HEAD after it opened is the newer word: X's pass again is dropped.
    fake.now += 5
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now, stamp=RY)
    fake.now += 5
    late = await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, at=fake.now, stamp=RX)
    assert verdict_settled(late) and f"{CHATS}#3" in late


@pytest.mark.parametrize("path", ["held", "refused", "merged"])
async def test_a_kept_pass_is_its_own_chats_on_every_path(fake, path):
    """#4665 review: a kept pass held for a failed read, refused for a wrong digest or told
    after a merge by hand is X's, not the sibling-opened Y's, in its row and its message."""
    opened(fake, HEAD, 3, RX)
    opened(fake, HEAD, 4, RY, asked_for="eerovil/agentdeck#10", ask=False)
    plain_read = fake.service.ports.read_pull
    digest = DIGEST
    if path == "held":

        async def unread(ref):
            return None

        fake.service.ports.read_pull = unread
    elif path == "refused":
        digest = "0" * len(DIGEST)
    else:
        fake.set(PR, state="MERGED")
    fake.now += 5
    answer = await fake.service.on_verdict(
        WORK, "pass", HEAD[:12], digest, source="", at=fake.now, stamp=RX
    )
    if path == "held":
        assert fake.service._holds_pass(WORK), answer
        fake.service.ports.read_pull = plain_read
        await fake.service._read_held(WORK)
        assert fake.passed().data["chat"] == f"{CHATS}#3"
        assert fake.merge_heads == [HEAD]
        return
    kind = "refused" if path == "refused" else "late-pass"
    [(_chat, key, text)] = [t for t in fake.told if f":verdict:{kind}:" in t[1]]
    plain = key.removeprefix(f"work-release:{WORK}:")
    assert fake.entry["told_chats"][plain] == f"{CHATS}#3", key
    if path == "merged":
        assert f"review chat {CHATS}#3" in text and f"{CHATS}#4" not in text, text
    assert fake.passed() is None


async def test_the_same_chats_stamped_line_after_an_acceptance_keeps_the_pass(fake):
    """#4383: X's own stamped line after the owner accepted its findings: X is still the
    newest chat, so the stamp moves nothing and the settled round keeps the pass."""
    fake.green = set()
    opened(fake, HEAD, 3, RX)
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", at=fake.now, stamp=RX)
    fake.now += 10
    assert verdict_settled(await fake.service.owner_accepted(WORK, PR, HEAD, "accept as is"))
    fake.now += 8
    answer = await fake.service.on_verdict(
        WORK, "no-code", HEAD[:12], DIGEST, source="comment:6", at=fake.now, stamp=RX
    )
    assert "review round is settled" in answer and fake.passed().kind == "accepted"
    fake.green = {HEAD}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [HEAD]


@pytest.mark.parametrize(
    "heading",
    [
        f"Review findings for PR #9 at {HEAD[:12]}:",
        f"/claude Review loop escalated to the operator for PR eerovil/agentdeck#9 at {HEAD[:7]}",
        f"Review findings for PR other/repo#2 at {OTHER[:7]} and #9 at {HEAD[:7]}",
    ],
    ids=["findings", "escalation", "two pull requests"],
)
async def test_a_replaced_review_chats_stamped_findings_are_dropped(fake, heading):
    """#4386 review: findings or an escalation from chat X, after Y replaced it, are dropped
    before they are sent, on any pull request of the Work their heading names; unstamped or
    stamped by the newest chat, they are handed on as before."""
    fake.pulls["other/repo#2"] = Pull("other/repo#2", "OPEN", False, OTHER, "MERGEABLE", "CLEAN")
    opened(fake, HEAD, 3, RX)
    opened(fake, HEAD, 4, RY)
    text = f"{heading}\n1. x"
    why = await fake.service.stale_findings(WORK, stamped(text, RX), "eerovil/agentdeck")
    assert "eerovil/agentdeck#9" in why and f"{CHATS}#3" in why
    for kept in (text, stamped(text, RY), stamped(text, "r-" + "9" * 12)):
        assert await fake.service.stale_findings(WORK, kept, "eerovil/agentdeck") == ""


@pytest.mark.parametrize("recover", [False, True])
async def test_the_router_sends_nothing_from_a_replaced_review_chat(
    fake, tmp_path, monkeypatch, recover
):
    """#4386 review, through ``WorkRouter.apply`` with webhook deliveries: after Y replaced X,
    X's stamped verdict line, findings and escalation reach no chat, end no wait for Y and
    write no row; Y's own stamped findings are sent. A recovered copy of X's findings, which
    Y's closing line cites, is neither sent nor recorded either."""
    from agentdeck.github_webhook_log import Repository, WebhookLog
    from agentdeck.webhook_tailer import WebhookTailer
    from agentdeck.work_router import WorkRouterService

    root = tmp_path / "github-webhooks"
    repo = Repository(owner="eerovil", name="agentdeck")
    reviewer = {"login": "review-bot[bot]", "type": "Bot"}
    sent, waits = [], []
    registry, answer = review_waits(tmp_path, monkeypatch)
    fake.policy = release_policy(release={"allow": ["review-bot[bot]"]})
    opened(fake, HEAD, 3, RX)
    opened(fake, HEAD, 4, RY)
    findings = f"Review findings for PR #9 at {HEAD[:12]}:\n1. x"
    escalation = f"Review loop escalated to the operator for PR #9 at {HEAD[:12]}\n/claude\nok"
    bodies = {
        "x-verdict": stamped(f"/reviewed changes-needed {HEAD[:12]}", RX),
        "x-findings": stamped(f"/claude {findings}", RX),
        "x-escalation": stamped(escalation, RX),
        "y-findings": stamped(f"/claude {findings}", RY),
    }
    for number, (delivery, body) in enumerate(bodies.items(), start=40):
        if recover and delivery == "y-findings":
            continue
        payload = {
            "repository": {"full_name": repo.slug},
            "action": "created",
            "sender": reviewer,
            "issue": {"number": 9, "pull_request": {}},
            "comment": {"body": body, "id": number, "created_at": "2026-11-16T10:00:00Z"},
        }
        WebhookLog(root).append(
            body=json.dumps(payload).encode(),
            headers={"X-GitHub-Delivery": delivery, "X-GitHub-Event": "issue_comment"},
        )

    async def open_head(repository, number):
        return HEAD

    service = WorkRouterService(
        root,
        switched=lambda repository: True,
        owner_of_issue=lambda repository, number: ("chat-a", "eerovil/agentdeck#7"),
        owner_of_pull=lambda repository, number: ("chat-a", "eerovil/agentdeck#7"),
        schedule=lambda message: sent.append(message) or message,
        start_review=lambda pull, work: None,
        own_logins=frozenset({"eerovil-agent"}),
        release=fake.service,
        ready_head=open_head,
        open_head=open_head,
        on_verdict=lambda chat, pulls, work_id: waits.append(answer(chat, pulls, work_id)),
        review_event=fake.note,
        reviews=lambda pull: [event for event in fake.events if event.pull == pull],
    )
    rows = len(fake.events)
    await service.apply(list(WebhookTailer(root, consumer="t").deliveries()))
    if recover:
        assert not sent and not waits

        async def latest(repository, ident):
            return {
                "id": 43,
                "body": bodies["y-findings"],
                "user": reviewer,
                "created_at": "2026-11-16T10:00:00Z",
            }

        service._read_comment = latest
        link = "https://github.com/eerovil/agentdeck/pull/9#issuecomment-43"
        owner = ("chat-a", "eerovil/agentdeck#7")
        assert await service._recover_findings(owner, PR, HEAD, link) == link
        assert len(sent) == 1
    else:
        assert [message.id for message in sent] == ["work-event:y-findings"]
    assert waits == [2] and fake.told == []
    assert [w.number for w in registry.all()] == [11]
    assert [event.kind for event in fake.events[rows:]] == ["findings"]

    async def read_comment(repository, ident):
        return {"id": 41, "body": bodies["x-findings"], "user": reviewer, "created_at": ""}

    service._read_comment = read_comment
    note = "Reviewed: see https://github.com/eerovil/agentdeck/pull/9#issuecomment-41"
    owner = ("chat-a", "eerovil/agentdeck#7")
    assert await service._recover_findings(owner, PR, HEAD, note) == ""
    assert len(sent) == 1 and len(fake.events) == rows + 1


def _recovering_router(fake, tmp_path, threads, started, sent=None):
    """A router on the real release whose comment reads answer from ``threads`` (#4478)."""
    from agentdeck.work_router import WorkRouterService

    reads = []

    async def open_head(repository, number):
        return HEAD

    async def read_comments(repository, number, since):
        reads.append((repository, number, since))
        answer = threads.get(number, [])
        if isinstance(answer, Exception):
            raise answer
        return answer

    service = WorkRouterService(
        tmp_path / "github-webhooks",
        switched=lambda repository: True,
        owner_of_issue=lambda repository, number: (
            ("chat-a", "eerovil/agentdeck#7") if number == 7 else None
        ),
        owner_of_pull=lambda repository, number: ("chat-a", "eerovil/agentdeck#7"),
        schedule=lambda message: (sent.append(message) if sent is not None else None) or message,
        start_review=lambda pull, work: started.append(pull),
        own_logins=frozenset({"eerovil-agent"}),
        release=fake.service,
        ready_head=open_head,
        open_head=open_head,
        read_comments=read_comments,
        review_event=fake.note,
        reviews=lambda pull: [event for event in fake.events if event.pull == pull],
    )
    return service, reads


def _verdict_comment(ident, body, login="review-bot[bot]"):
    return {
        "id": ident,
        "body": body,
        "user": {"login": login, "type": "Bot"},
        "created_at": "2026-11-18T12:40:00Z",
        "html_url": f"https://github.com/eerovil/agentdeck/issues/7#issuecomment-{ident}",
    }


async def test_a_pass_whose_webhook_never_came_is_read_back_and_no_review_starts(
    fake, tmp_path, monkeypatch
):
    """#4478: the agent asks again for a head whose reviewer's pass was posted but never
    delivered. The Work's issue is read once from just before the head's first ask; only the
    reviewer's line about this head is taken in, through the release's own checks, so the
    Work merges and no fresh review starts."""
    from agentdeck import work_router
    from agentdeck.work_router import AgainRefused

    monkeypatch.setattr(work_router, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    fake.policy = release_policy(release={"allow": ["review-bot[bot]"]})
    opened(fake, HEAD, 3, RX)
    asked_at = fake.now
    stranger = _verdict_comment(48, f"/reviewed pass {HEAD[:12]} {DIGEST}", login="someone")
    other = _verdict_comment(49, stamped(f"/reviewed pass {OTHER[:12]} {DIGEST}", RX))
    missed = _verdict_comment(50, stamped(f"/reviewed pass {HEAD[:12]} {DIGEST}", RX))
    chatter = _verdict_comment(47, "Reviewed the head: clean")  # no verdict line (#4479 helper)
    started = []
    threads = {7: [chatter, stranger, other, missed]}
    service, reads = _recovering_router(fake, tmp_path, threads, started)
    with pytest.raises(AgainRefused) as refused:
        await service.ask_again("eerovil/agentdeck", 9, "settled")
    assert missed["html_url"] in str(refused.value)
    since = datetime.fromtimestamp(asked_at - 300, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert sorted(reads) == [("eerovil/agentdeck", 7, since), ("eerovil/agentdeck", 9, since)]
    assert started == []
    assert fake.merged == [(PR, "merge")]
    passes = [event for event in fake.events if event.kind == "pass"]
    assert [event.head for event in passes] == [HEAD]


async def test_a_timed_out_wait_on_the_work_issue_reads_back_its_pull_requests_verdict(
    fake, tmp_path, monkeypatch
):
    """#4478: a review wait names the Work's issue; its pull request's newest ask gives the
    head. Nothing posted, a read that fails, or a refused verdict recovers nothing."""
    from agentdeck import work_router

    monkeypatch.setattr(work_router, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    fake.policy = release_policy(release={"allow": ["review-bot[bot]"]})
    started = []
    service, reads = _recovering_router(fake, tmp_path, {}, started)
    assert await service.recover_review("eerovil/agentdeck", 7) == ""
    assert reads == [], "no ask yet: nothing to read"
    opened(fake, HEAD, 3, RX)
    assert await service.recover_review("eerovil/agentdeck", 7) == ""
    assert {number for _repo, number, _since in reads} == {7, 9}
    service, reads = _recovering_router(fake, tmp_path, {7: OSError("down")}, started)
    assert await service.recover_review("eerovil/agentdeck", 7) == ""
    assert await service.recover_review("eerovil/agentdeck", 8) == "", "not a Work's issue"
    missed = _verdict_comment(50, stamped(f"/reviewed pass {HEAD[:12]} {DIGEST}", RX))
    # #4479 review: a refused pass (another diff) earlier on the thread is not the one named.
    wrong = _verdict_comment(46, stamped(f"/reviewed pass {HEAD[:12]} {'e' * 64}", RX))
    service, reads = _recovering_router(fake, tmp_path, {9: [wrong, missed]}, started)
    assert await service.recover_review("eerovil/agentdeck", 7) == missed["html_url"]
    assert fake.merged == [(PR, "merge")] and started == []
    # A verdict already taken in is never handed on again, even once a new ask leaves none
    # standing at the head: the chat heard it.
    told, rows = (len(fake.told), len(fake.noted)), len(fake.events)
    fake.now += 5
    fake.note(PR, HEAD, "asked", "asked:again", fake.now, {"again": "a1"})
    rows += 1
    assert await service.recover_review("eerovil/agentdeck", 7) == ""
    assert (len(fake.told), len(fake.noted)) == told and len(fake.events) == rows


async def test_a_missed_verdict_about_the_head_a_new_one_waits_on_is_recovered(
    fake, tmp_path, monkeypatch
):
    """#5193 review: OTHER waits on HEAD's running review (the same diff). Its verdict names
    HEAD and lands at OTHER, so a timed-out wait reads it back there; a second pull request at
    the same commit that waits on nothing neither borrows nor hides it."""
    from agentdeck import work_router

    monkeypatch.setattr(work_router, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    fake.policy = release_policy(release={"allow": ["review-bot[bot]"]})
    second = "eerovil/agentdeck#11"
    opened(fake, HEAD, 3, RX, pulls=(PR, second))
    fake.set(PR, head=OTHER)
    fake.digests[(PR, OTHER)] = DIGEST
    fake.green = {OTHER}
    fake.now += 5
    data = {"on": HEAD, "chat": f"{CHATS}#3", "digest": DIGEST, "via": HEAD}
    fake.note(PR, OTHER, "waits", f"waits:{PR}@{OTHER}", fake.now, data)
    missed = _verdict_comment(50, stamped(f"/reviewed pass {HEAD[:12]} {DIGEST}", RX))
    service, reads = _recovering_router(fake, tmp_path, {9: [missed]}, [])
    service._work_pulls = lambda owner: sorted([PR, second])
    assert await service.recover_review("eerovil/agentdeck", 7) == missed["html_url"]
    passes = [event for event in fake.events if event.kind == "pass"]
    assert [(event.pull, event.head) for event in passes] == [(PR, OTHER.lower())]
    assert fake.merge_heads == [OTHER]


async def test_a_ship_now_pass_merges_only_once_its_press_finished(fake):
    """#4212 review: a Ship now press passes the head before it marks it shipped, so the pass
    holds the merge, at the head a base update carries it to too, until the press finished;
    an unreadable answer holds it as well."""
    from agentdeck.review_history import SHIP_NOTE

    unfinished = {HEAD: True}

    def ship_unfinished(pull, head):
        if unfinished.get(head) is None:
            raise RuntimeError("db locked")
        return unfinished[head]

    fake.service.ports.ship_unfinished = ship_unfinished
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    # A press under way before it records its pass says so, not "no review pass" (#4559).
    fake.service.ports.ship_running_head = lambda pull: HEAD if pull == PR else ""
    assert f"Ship now at {HEAD[:12]} is under way" in await fake.service.evaluate(WORK)
    # ... before a draft or a busy agent, as a split keeps its source a draft (#4559 review),
    # which holds again once the press ends.
    fake.set(PR, draft=True)
    assert f"Ship now at {HEAD[:12]} is under way" in await fake.service.evaluate(WORK)
    fake.set(PR, draft=False)
    fake.busy = True
    assert f"Ship now at {HEAD[:12]} is under way" in await fake.service.evaluate(WORK)
    fake.service.ports.ship_running_head = lambda pull: ""
    assert "still working" in await fake.service.evaluate(WORK)
    fake.busy = False
    fake.set(PR, draft=True)
    assert "only drafts are open" == await fake.service.evaluate(WORK)
    fake.set(PR, draft=False)
    await fake.service.owner_accepted(WORK, PR, HEAD, SHIP_NOTE)
    assert fake.merge_heads == []
    assert "Ship now at" in await fake.service.evaluate(WORK)
    # The merge queue's base update carries the pass; it still holds by the shipped head.
    fake.set(PR, head=OTHER, state="OPEN")
    fake.digests[(PR, OTHER)] = DIGEST
    fake.green = {OTHER}
    assert "is not finished; press Ship now again" in await fake.service.evaluate(WORK)
    unfinished.pop(HEAD)
    assert "is not finished" in await fake.service.evaluate(WORK)
    assert fake.merge_heads == []
    # A second base update carries it on: still held by the head the press passed.
    third = "9" * 40
    fake.set(PR, head=third, state="OPEN")
    fake.digests[(PR, third)] = DIGEST
    fake.green = {third}
    unfinished[HEAD] = True
    assert "is not finished" in await fake.service.evaluate(WORK)
    assert fake.history[-1][4]["carried_from"] == OTHER  # each row names only the head before
    # While the press itself runs, the line says so rather than "press again" (#4558).
    running = {HEAD}
    fake.service.ports.ship_running_head = lambda pull: next(iter(running), "")
    assert f"Ship now at {HEAD[:12]} is under way" in await fake.service.evaluate(WORK)
    # A press called with the carried head, before it resolves to the passed one (#4559).
    running.clear()
    running.add(third)
    assert f"Ship now at {third[:12]} is under way" in await fake.service.evaluate(WORK)
    running.clear()
    assert "is not finished; press Ship now again" in await fake.service.evaluate(WORK)
    unfinished[HEAD] = False
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [third]


async def test_a_ship_now_whose_closing_look_raises_is_looked_at_again_and_merges(fake):
    """#4558 redesign: every look during a press says "under way" and spends the events that
    came meanwhile; the press's one look after it left the running list stores the true line.
    When that look raises, a timed look follows with no new event, and the pass merges."""
    from agentdeck.review_history import SHIP_NOTE

    tick, _timers = timed(fake)
    unfinished = {HEAD: True}
    running = {PR: HEAD}
    fake.service.ports.ship_unfinished = lambda pull, head: unfinished[head]
    fake.service.ports.ship_running_head = lambda pull: running.get(pull, "")
    fake.green = {HEAD}
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    await fake.service.owner_accepted(WORK, PR, HEAD, SHIP_NOTE)
    assert "is under way" in await fake.service.evaluate(WORK)
    assert fake.merge_heads == []
    # The press marks the head shipped and leaves the list; its one look raises once.
    unfinished[HEAD] = False
    running.clear()
    real = fake.service._evaluate
    raised = []

    async def once(*args, **kwargs):
        if not raised:
            raised.append(True)
            raise RuntimeError("db locked")
        return await real(*args, **kwargs)

    fake.service._evaluate = once
    assert await fake.service.look_after_ship(WORK) == ""
    assert fake.merge_heads == [] and "retry" in fake.entry
    await tick(60)
    assert fake.merge_heads == [HEAD] and "retry" not in fake.entry


async def test_a_real_ship_now_press_clears_its_under_way_hold_and_merges(fake, tmp_path):
    """#4559 review: a whole press on the real router and release, ``ship_running_head`` wired
    to the router's running list. Looks during the press hold as under way; its one closing
    look, after it left the list, merges the pass with no further event."""
    from agentdeck import review_history
    from agentdeck.work_router import ShipPorts

    fake.green = {HEAD}
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    service, _reads = _recovering_router(fake, tmp_path, {}, [])
    fake.service.ports.ship_running_head = service.ship_runs.head_of
    records: dict[tuple[str, str], review_history.ShippedHead] = {}
    fake.service.ports.ship_unfinished = lambda pull, head: (
        (pull, head) in records and not records[(pull, head)].shipped
    )
    lines_in_press = []

    async def open_head(repository, number):
        return HEAD, False

    def claim(ref, head, work, source=""):
        records.setdefault((ref, head), review_history.ShippedHead(ref, head, work=work))
        return True

    def note_shipped(ref, head):
        # The press's last step: its looks so far held, and nothing merged yet.
        lines_in_press.append(fake.merge_heads[:])
        records[(ref, head)] = replace(records[(ref, head)], shipped=1.0)
        return True

    service._ship = ShipPorts(
        open_head=open_head,
        mark_ready=lambda repository, number: None,
        claim=claim,
        note_shipped=note_shipped,
        shipped=lambda ref, head: records.get((ref, head)),
    )
    answer = await service.ship_now("eerovil/agentdeck", 9, head=HEAD)
    assert answer["state"] == "recorded", answer
    assert lines_in_press == [[]]
    assert service.ship_runs.tasks == {} and service.ship_runs.head_of(PR) == ""
    assert fake.merge_heads == [HEAD]
    assert "under way" not in str(fake.entry)


async def test_a_shipped_merge_keeps_the_issue_open_until_its_fix_merges(fake):
    """#4212 review: Ship now merges a head with its findings left to this Work, so every live
    check of the Work says to keep the issue open until the pull request named as their fix
    merges; an unrelated pull request merging, with it or after it, fixes nothing. The fix's
    own merge then asks the usual live check, which closes it."""
    from agentdeck.review_history import SHIP_NOTE

    fixes = {PR: ""}
    fake.service.ports.shipped_findings = lambda work_id: (
        list(fixes.items()) if work_id == WORK else []
    )
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "")
    await fake.service.owner_accepted(WORK, PR, HEAD, SHIP_NOTE)
    assert fake.merge_heads == [HEAD]
    [shipped] = live_checks(fake)
    assert f"But {PR} shipped with Ship now" in shipped
    assert "keep the issue open, whatever the result" in shipped
    assert '"fixes": "<the shipped pull request>"' in shipped
    assert SIBLING_SWEEP_ASK in shipped
    # Merged in one batch with an unrelated pull request, it is still left.
    entry: dict = {}
    assert fake.service._findings_left(WORK, entry, [PR, "eerovil/agentdeck#10"]) == [PR]

    async def merge(pull):
        fake.pulls[pull] = Pull(pull, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
        fake.digests[(pull, OTHER)] = DIGEST
        fake.green = {OTHER}
        await fake.service.evaluate(WORK)
        fake.set(pull, state="MERGED")
        await fake.service.on_pull_event(WORK, pull, "closed", True)
        await fake.service.evaluate(WORK)
        return live_checks(fake)[-1]

    # An unrelated pull request merges before the fix: the issue still stays open.
    unrelated = await merge("eerovil/agentdeck#11")
    assert len(live_checks(fake)) == 2
    assert f"But {PR} shipped with Ship now" in unrelated
    # The agent names its fix when it registers it; that one's merge closes the issue.
    fixes[PR] = "eerovil/agentdeck#12"
    fixed = await merge("eerovil/agentdeck#12")
    assert len(live_checks(fake)) == 3
    assert "shipped with Ship now" not in fixed
    assert "close the issue yourself" in fixed
    # A split head's fix merged in an earlier live check stays merged.
    later = {"merged_pulls": ["eerovil/agentdeck#12"]}
    assert fake.service._findings_left(WORK, later, ["eerovil/agentdeck#13"]) == []
    # The shipped pull request named as its own fix fixes nothing (#4212 review).
    fixes[PR] = PR
    assert fake.service._findings_left(WORK, later, [PR]) == [PR]
    # The owner left the findings as shipped (#4797): no fix holds the issue open.
    fixes[PR] = "declined"
    assert fake.service._findings_left(WORK, later, ["eerovil/agentdeck#14"]) == []
    fixes[PR] = PR
    # Shipped in an earlier round of a reopened Work (#4585): that round's history, it holds
    # the new round's live check open no longer.
    from datetime import UTC, datetime

    from agentdeck.db import WorkRound

    fake.service.ports.round_of = lambda work_id: WorkRound(
        datetime(2026, 11, 20, tzinfo=UTC), frozenset({PR})
    )
    assert fake.service._findings_left(WORK, later, ["eerovil/agentdeck#14"]) == []
    fake.service.ports.round_of = None

    # An unreadable record is unknown, not "none left": no close is authorized.
    def unreadable(work_id):
        raise OSError("db locked")

    fake.service.ports.shipped_findings = unreadable
    unread = await merge("eerovil/agentdeck#13")
    assert "could not read whether this Work shipped" in unread
    assert "keep it open while any shipped" in unread


@pytest.mark.parametrize("by_deck", [True, False])
async def test_a_split_ship_tells_the_agent_once_when_its_head_merges_beside_the_draft_fix(
    fake, by_deck
):
    """#4212 review: Ship now split reviewed A from fix B, which waits as a draft until A
    merges. A merging, by the deck's own merge or by hand, tells the agent once, with its
    GitHub event after, though B is still open; B stays the draft the agent turns ready."""
    fix = "eerovil/agentdeck#12"
    fake.service.ports.shipped_findings = lambda work_id: [(PR, fix)] if work_id == WORK else []
    fake.pulls[fix] = Pull(fix, "OPEN", True, OTHER, "MERGEABLE", "CLEAN", "green")
    if by_deck:
        await passed(fake, targets=(PR,))
        assert fake.merge_heads == [HEAD]
    fake.set(PR, state="MERGED")
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    await fake.service.evaluate(WORK)
    [told] = live_checks(fake)
    assert PR in told and fix not in told.split("shipped with Ship now")[0]
    assert "merge its base into it now and mark it ready" in told
    assert "keep the issue open" in told
    assert fake.pulls[fix].draft and fake.pulls[fix].state == "OPEN"
    # B goes ready and merges: the Work's usual live check, which closes it.
    fake.set(fix, draft=False)
    fake.digests[(fix, OTHER)] = DIGEST
    fake.green = {OTHER}
    await passed(fake, head=OTHER, targets=(fix,))
    fake.set(fix, state="MERGED")
    await fake.service.on_pull_event(WORK, fix, "closed", True)
    await fake.service.evaluate(WORK)
    assert len(live_checks(fake)) == 2
    assert "shipped with Ship now" not in live_checks(fake)[-1]


async def test_each_verdict_is_written_into_its_full_heads_history(fake):
    """#3957: every verdict writer appends one event at the full head it stands at, keyed by
    the comment or request it came in; a base merge's carried pass is its own row."""
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", source="comment:5")
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", source="comment:5")
    findings = f"Review of {PR} at {HEAD[:9]}"
    assert await fake.service.stale_findings(WORK, findings, "", "r1") == ""
    assert await fake.service.on_findings(WORK, "r1", findings, "https://x/1")
    await fake.service.owner_accepted(WORK, PR, HEAD, "keep it")
    fake.set(PR, head=OTHER, state="OPEN")
    fake.digests[(PR, OTHER)] = DIGEST
    fake.green = {OTHER}
    await fake.service.evaluate(WORK)
    assert fake.merge_heads[-1] == OTHER
    rows = [(head, kind, key) for _pull, head, kind, key, _data, _at in fake.history]
    assert rows[:3] == [
        (HEAD, "changes", f"comment:5:{PR}"),
        (HEAD, "changes", f"comment:5:{PR}"),  # the store's unique key absorbs the replay
        (HEAD, "findings", "findings:r1:told"),
    ]
    assert rows[3][:2] == (HEAD, "accepted") and rows[4] == (OTHER, "pass", f"carried:{PR}@{OTHER}")
    assert fake.history[3][4]["note"] == "keep it"
    assert fake.history[4][4]["carried_from"] == HEAD and fake.history[4][4]["digest"] == DIGEST
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    assert fake.forgotten == [PR]


async def test_a_verdict_delivered_late_is_dated_by_its_comment_and_findings_say_if_told(fake):
    """#3957 review: the newer comment decides whatever order the webhooks came in, and the
    history keeps whether the deck reviewer's findings reached the agent."""
    from agentdeck.review_history import ReviewEvent, head_review

    def answer():
        return head_review(
            ReviewEvent(pull, head, at, kind, key, data, seq)
            for seq, (pull, head, kind, key, data, at) in enumerate(fake.history)
        )

    await fake.service.on_verdict(WORK, "pass", HEAD[:12], DIGEST, source="comment:2", at=200.0)
    late = {"source": "comment:1", "at": 100.0}  # the older comment, delivered second
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", **late)
    assert answer().verdict == "pass"
    fake.history.clear()
    finding = f"Review of {PR} at {HEAD[:9]}: fix x"
    ports = fake.service.ports
    fake.service.ports = replace(ports, tell=lambda chat, message_id, text: False)
    assert await fake.service.stale_findings(WORK, finding, "", "req-9") == ""
    assert not await fake.service.on_findings(WORK, "req-9", finding, "https://x/9")
    assert answer().verdict == "changes" and not answer().findings_told
    fake.service.ports = ports
    fake.now += 1
    assert await fake.service.on_findings(WORK, "req-9", finding, "https://x/9")
    assert answer().findings_told and [row[1] for row in fake.history] == [HEAD, HEAD]


def test_the_review_chat_is_the_newest_one_opened_at_that_head(fake):
    """#2992, #3956: read from the head's ``chat`` rows, the newest one winning."""
    fake.note(PR, HEAD, "chat", "c10", 5.0, {"chat": "eerovil/review-chats#10"})
    fake.note(PR, HEAD, "chat", "c12", 6.0, {"chat": "eerovil/review-chats#12"})
    fake.note(PR, HEAD, "chat", "c11", 4.0, {"chat": "eerovil/review-chats#11"})  # older
    fake.note(PR, OTHER, "chat", "c14", 9.0, {"chat": "eerovil/review-chats#14"})
    assert fake.service.review_chat(PR, HEAD[:12]) == "eerovil/review-chats#12"
    assert fake.service.review_chat(PR, "c" * 40) is None
    assert fake.service.review_chat(PR, HEAD[:6]) is None


# --- a look stopped by a failed read is looked at again (#3023) ---


def timed(fake):
    """Run the release's timed looks on the fake clock; ``tick`` lets time pass."""
    timers: list[list] = []

    def later(delay, look):
        timer = [fake.now + delay, look, False]
        timers.append(timer)
        return SimpleNamespace(cancel=lambda: timer.__setitem__(2, True))

    async def tick(seconds):
        fake.now += seconds
        while due := [t for t in timers if not t[2] and t[0] <= fake.now]:
            for timer in due:
                timer[2] = True
                await timer[1]()

    fake.service.ports = replace(fake.service.ports, later=later)
    return tick, timers


@pytest.mark.parametrize("checks_gate", [True, False])
async def test_checks_still_pending_when_their_suite_completes_are_read_again(fake, checks_gate):
    """#3911: the review passed first; GitHub then sent the suite's ``completed`` while its
    rollup still read a run going, and no later delivery came, so the Work never merged."""
    tick, timers = timed(fake)
    fake.policy = Policy(
        auto_release=True, github_checks=frozenset({"eerovil/agentdeck"} if checks_gate else ())
    )
    fake.set(PR, checks="pending")
    await passed(fake)
    assert await fake.service.on_checks_done(WORK) == f"{PR}'s checks are pending at {HEAD[:12]}"
    await fake.service.on_checks_done(WORK)  # a second run of the same suite finishes
    # #4328: the hour-limit look is replaced by the settle look; one stays.
    assert fake.merged == [] and [t[0] - fake.now for t in timers if not t[2]] == [60], (
        "one look, not two"
    )
    fake.set(PR, checks="green")  # the rollup catches up
    await tick(59)
    assert fake.merged == [], "not due yet"
    await tick(1)
    assert fake.merged == [(PR, "merge")] and fake.merge_heads == [HEAD]
    assert "waiting_checks" not in fake.entry
    count = len(timers)
    await fake.service.on_checks_done(WORK)
    assert len(timers) == count, "a Work no longer waiting on its checks sets no look"


@pytest.mark.parametrize("checks_gate", [True, False])
async def test_checks_pending_past_an_hour_say_their_ci_never_reported(fake, checks_gate):
    """#4328: Drone finished a pull request's build but its push status read pending for good;
    the Work read "its checks are pending, until" its agent's day-long wake-on ran out. Past
    ``CHECKS_STUCK_S`` the hold says the CI never reported, and only a person moves it; a
    timed look brings that on time, since a lost status sends no delivery. #4975: first in
    line it held every merge behind it, so then it leaves the queue and its agent is told."""
    tick, timers = timed(fake)
    fake.policy = Policy(
        auto_release=True, github_checks=frozenset({"eerovil/agentdeck"} if checks_gate else ())
    )
    fake.set(PR, checks="pending", pending_since=fake.now - 600)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake)
    held = f"{PR}'s checks are pending at {HEAD[:12]} (merge queue 1 of 1)"
    assert await fake.service.evaluate(WORK) == held
    assert fake.entry["hold"]["person"] is False
    assert [t[0] for t in timers if not t[2]] == [fake.now + CHECKS_STUCK_S - 600 + 1]
    await tick(CHECKS_STUCK_S - 600)
    assert "never reported" not in fake.entry["hold"]["words"], "not due yet"
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR]
    assert not [key for _chat, key, _text in fake.told if "queue-stuck" in key]
    await tick(1)
    assert fake.service.store.place(WORK) == [], "out of line: the next one goes"
    told = [text for _chat, key, text in fake.told if key.endswith(f"queue-stuck:{PR}@{HEAD[:12]}")]
    assert len(told) == 1 and "left the merge queue" in told[0]
    await fake.service.evaluate(WORK)
    assert len([key for _chat, key, _text in fake.told if "queue-stuck" in key]) == 1, "once"
    stuck = f"{PR}'s checks are pending at {HEAD[:12]} {CHECKS_NEVER_REPORTED}"
    assert fake.entry["hold"]["why"] == stuck
    assert fake.entry["hold"]["person"] is True
    assert "never reported" in fake.entry["hold"]["words"]
    assert hold_words(stuck) == (fake.entry["hold"]["words"], True)
    assert fake.entry.get("waiting_checks"), "a late status still releases it"
    assert [t for t in timers if not t[2]] == [], "nothing more to look for by time"
    assert fake.merged == []
    fake.set(PR, checks="green", pending_since=None)  # its CI reported after all
    await fake.service.on_status("eerovil/agentdeck", HEAD)
    assert fake.merged == [(PR, "merge")]


async def test_stuck_checks_leave_the_queue_only_when_they_are_the_hold(fake):
    """#4976 helper checks: a Work held by its busy agent keeps its place, even with checks
    pending past the hour; once the hold is its stuck CI, that pull request leaves. #4976
    review: so does its sibling first in another repository's line, which the Work's hold on
    the stuck one would otherwise keep holding that line."""
    timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    fake.set(PR, checks="pending", pending_since=fake.now - CHECKS_STUCK_S - 1)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    sibling = "eerovil/other#10"
    fake.pulls[sibling] = Pull(sibling, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green")
    fake.digests[(sibling, HEAD)] = DIGEST
    fake.service._join(WORK, "eerovil/other", sibling)
    fake.busy = True
    await passed(fake, targets=[sibling])
    await passed(fake, targets=[PR])
    assert fake.entry["hold"]["why"].startswith("the Work's agent is still working")
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR, sibling]
    assert not [key for _chat, key, _text in fake.told if "queue-stuck" in key]
    fake.busy = False
    await fake.service.evaluate(WORK)
    assert fake.service.store.place(WORK) == []
    assert [key for _chat, key, _text in fake.told if "queue-stuck" in key]


REQUIRED = "continuous-integration/drone/pr"


def required(fake, reported=("continuous-integration/drone/push",)):
    """Answer the release's live required-check read (#5536) as the deck's merge login got it:
    a ruleset requires ``REQUIRED``; ``state["reported"]`` is what reported on the head, and a
    ``state["fail"]`` read raises. ``state["asked"]`` counts the reads."""
    state = {"reported": tuple(reported), "fail": False, "asked": 0}

    async def read(ref):
        state["asked"] += 1
        if state["fail"]:
            raise OSError("no answer")
        pull = fake.pulls[ref]
        nodes = [{"__typename": "StatusContext", "context": name} for name in state["reported"]]
        commit = {
            "oid": pull.head,
            "statusCheckRollup": {"contexts": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}},
        }
        base = {
            "name": state.get("base", "master"),
            "refUpdateRule": {"requiredStatusCheckContexts": [REQUIRED]},
            "branchProtectionRule": None,
        }
        pr = {"headRefOid": pull.head, "baseRef": base, "commits": {"nodes": [{"commit": commit}]}}
        return {
            "data": {"repository": {"pullRequest": pr}},
            "errors": [{"path": ["repository", "pullRequest", "baseRef", "branchProtectionRule"]}],
        }

    fake.service.ports = replace(fake.service.ports, required_checks=read)
    fake.set(PR, base="master")
    return state


def seen_key(ref=None, head=HEAD, base="master"):
    return f"{ref or PR}@{head}@{base}:{REQUIRED}"


def missing_told(fake):
    return [text for _chat, key, text in fake.told if ":missing-check:" in key]


@pytest.mark.parametrize("checks_gate", [True, False])
async def test_a_required_check_that_never_reported_holds_the_merge(fake, checks_gate):
    """#5536: a ruleset requires drone/pr; Drone missed the event and only drone/push
    reported, so the deck said "ready for merge" and GitHub refused it (405). It now holds,
    keeps the first sighting through other holds, tells the agent once at the grace by its own
    timer, leaves the merge queue then, and merges once the check reports."""
    tick, timers = timed(fake)
    fake.policy = Policy(
        auto_release=True, github_checks=frozenset({"eerovil/agentdeck"} if checks_gate else ())
    )
    state = required(fake)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake)
    assert fake.merged == []
    waiting = f"{PR}'s required check {REQUIRED} has not started at {HEAD[:12]}"
    assert fake.entry["hold"]["why"] == f"{waiting} (merge queue 1 of 1)"
    assert fake.entry["hold"]["words"] == f"waiting for its required check {REQUIRED} to start"
    assert not [key for _chat, key, _text in fake.told if "ready" in key]
    assert fake.entry["hold"].get("pulls") == [
        {"pull": PR, "lacks": f"waiting for its required check {REQUIRED} to start"}
    ]
    start = fake.now
    assert fake.entry["required_seen"] == {seen_key(): start}
    assert [t[0] for t in timers if not t[2]] == [start + 601]
    # A busy look at minute nine keeps the first sighting; nothing is told yet.
    await tick(540)
    fake.busy = True
    await fake.service.evaluate(WORK)
    assert fake.entry["required_seen"] == {seen_key(): start}
    assert missing_told(fake) == []
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR]
    await tick(61)  # the required timer, with no webhook; still busy
    told = missing_told(fake)
    assert len(told) == 1 and REQUIRED in told[0] and "--allow-empty" in told[0]
    assert fake.service.store.place(WORK) == [], "out of line: the next Work goes"
    fake.busy = False
    await fake.service.evaluate(WORK)
    assert len(missing_told(fake)) == 1, "once per head"
    never = f"{PR}'s required check {REQUIRED} never started at {HEAD[:12]}"
    assert fake.entry["hold"]["why"] == never
    assert "never started" in fake.entry["hold"]["words"]
    assert fake.entry["hold"]["pulls"][0]["lacks"].startswith(f"required check {REQUIRED} never")
    assert [t for t in timers if not t[2]] == [], "nothing more due by time"
    # The check starts: a running check gets the normal pending treatment, its sighting goes.
    state["reported"] = ("continuous-integration/drone/push", REQUIRED)
    fake.set(PR, checks="pending")
    await fake.service.on_status("eerovil/agentdeck", HEAD)
    assert "required_seen" not in fake.entry
    assert fake.entry["hold"]["why"].startswith(f"{PR}'s checks are pending at {HEAD[:12]}")
    fake.set(PR, checks="green")
    await fake.service.on_status("eerovil/agentdeck", HEAD)
    assert fake.merged == [(PR, "merge")]


async def test_a_required_check_read_that_fails_is_never_green(fake):
    """#5536 design review: a failed or partial read holds as unknown, withdraws a Ready for
    merge already offered, and is read again on its own timer, backing off to ten minutes;
    past the grace it frees the merge queue too. A new head starts afresh."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake, reported=("continuous-integration/drone/push", REQUIRED))
    await passed(fake)
    assert fake.entry.get("awaiting_merge") == {PR: HEAD}, "Ready for merge"
    assert "required_seen" not in fake.entry
    asked = state["asked"]
    state["fail"] = True
    await fake.service.evaluate(WORK)
    assert state["asked"] == asked + 1
    assert "awaiting_merge" not in fake.entry, "the Merge offer is withdrawn"
    assert fake.entry["hold"]["why"] == f"{PR}'s required checks are unknown at {HEAD[:12]}"
    words = "its required checks could not be confirmed; looking again"
    assert fake.entry["hold"]["words"] == words
    assert [t[0] - fake.now for t in timers if not t[2]] == [61]
    await tick(61)
    assert [t[0] - fake.now for t in timers if not t[2]] == [121]
    await tick(121)
    assert [t[0] - fake.now for t in timers if not t[2]] == [241]
    assert missing_told(fake) == [], "nothing to push for an unknown answer"
    state["fail"] = False
    await tick(241)
    assert fake.entry.get("awaiting_merge") == {PR: HEAD}
    assert "required_retry" not in fake.entry and "required_seen" not in fake.entry
    # A retarget to a base the answer is not about is unknown too.
    state["base"] = "release"
    await fake.service.evaluate(WORK)
    assert fake.entry["hold"]["why"] == f"{PR}'s required checks are unknown at {HEAD[:12]}"


async def test_an_unknown_required_check_frees_the_merge_queue_at_the_grace(fake):
    """#5536 design review: first in line and unknown from its first read, it leaves the queue
    at ten minutes by its timer, with no webhook, and keeps reading."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    state["fail"] = True
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake)
    for _ in range(10):
        await tick(60)
        if not fake.service.store.place(WORK):
            break
    assert fake.service.store.place(WORK) == []
    assert 600 <= fake.now - 1000 <= 660
    assert [t for t in timers if not t[2]], "still read again"
    assert fake.merged == []


async def test_a_required_check_message_not_stored_is_sent_again_once(fake):
    """#5536 design review: a store that failed at the grace is tried again in a minute with
    the same id, and a sent one is never sent twice, over a restart too."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    required(fake)
    stored = {"ok": False}
    sent = []

    def tell(chat, message_id, text):
        if not stored["ok"]:
            return False
        sent.append(message_id)
        return None

    fake.service.ports = replace(fake.service.ports, tell=tell)
    await passed(fake)
    await tick(601)
    assert sent == [] and [t[0] - fake.now for t in timers if not t[2]] == [61]
    stored["ok"] = True
    await tick(61)
    assert sent == [f"work-release:{WORK}:missing-check:{PR}@{HEAD[:12]}"]
    await fake.service.evaluate(WORK)
    restarted = WorkReleaseService(ReleaseStore(fake.service.store.path), fake.service.ports)
    await restarted.evaluate(WORK)
    assert len(sent) == 1


async def test_two_pull_requests_missing_required_checks_are_each_timed_and_told(fake):
    """#5536 design review: the second reviewed pull request missing a check is timed and
    told too, though the hold names only the first."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    required(fake)
    sibling = "eerovil/agentdeck#10"
    fake.pulls[sibling] = Pull(
        sibling, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green", base="master"
    )
    fake.digests[(sibling, OTHER)] = DIGEST
    await passed(fake, targets=[PR])
    await passed(fake, head=OTHER, targets=[sibling])
    assert set(fake.entry["required_seen"]) == {seen_key(), seen_key(sibling, OTHER)}
    await tick(601)
    keys = sorted(key for _chat, key, _text in fake.told if ":missing-check:" in key)
    assert keys == sorted(
        [
            f"work-release:{WORK}:missing-check:{PR}@{HEAD[:12]}",
            f"work-release:{WORK}:missing-check:{sibling}@{OTHER[:12]}",
        ]
    )
    assert fake.merged == []


async def test_a_new_head_still_missing_its_required_check_starts_its_own_wait(fake):
    """#5536 A3: after the message for one head, a new push with the check still missing gets
    a fresh ten minutes and then its own message; the old head's sighting is gone."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    required(fake)
    await passed(fake)
    await tick(601)
    assert len(missing_told(fake)) == 1
    fake.set(PR, head=OTHER)
    await fake.service.evaluate(WORK)
    assert fake.entry["required_seen"] == {seen_key(head=OTHER): fake.now}
    assert len(missing_told(fake)) == 1, "the new head waits its own grace"
    await tick(601)
    told = missing_told(fake)
    assert len(told) == 2 and OTHER[:12] in told[1]
    assert fake.merged == []


async def test_unknown_and_missing_required_checks_keep_their_own_grace(fake):
    """#5552 review: unknown time never counts as a missing check's grace, nor the reverse,
    and a retarget on the same head starts the missing check's grace afresh."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    state["fail"] = True
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake)
    while fake.now - 1000 < 660:
        await tick(60)
    assert fake.entry["required_unknown"] == {f"{PR}@{HEAD}@master": 1000.0}
    # Eleven minutes unknown, then first seen missing: no message yet, ten more minutes.
    state["fail"] = False
    await fake.service.evaluate(WORK)
    first = fake.now
    assert "required_unknown" not in fake.entry
    assert fake.entry["required_seen"] == {seen_key(): first}
    assert missing_told(fake) == []
    await tick(first + 601 - fake.now)
    assert len(missing_told(fake)) == 1


async def test_a_short_unknown_run_keeps_a_missing_check_in_line_and_its_sighting(fake):
    """#5552 review: nine minutes missing, then unknown: still in the merge queue at minute
    ten (the unknown run is short), and the missing sighting is kept for when it reads again."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake)
    await tick(540)
    state["fail"] = True
    await fake.service.evaluate(WORK)
    await tick(61)
    assert fake.now - 1000 >= 600
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR], "still in line"
    assert missing_told(fake) == []
    assert fake.entry["required_seen"] == {seen_key(): 1000.0}
    state["fail"] = False
    await fake.service.evaluate(WORK)
    assert len(missing_told(fake)) == 1, "its own grace already ran out"
    assert fake.service.store.place(WORK) == []


async def test_a_retarget_on_the_same_head_starts_the_missing_grace_afresh(fake):
    """#5552 review: a missing check seen on one base lends no grace to another base."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    await passed(fake)
    await tick(540)
    state["base"] = "release"
    fake.set(PR, base="release")
    await fake.service.evaluate(WORK)
    retarget = fake.now
    assert fake.entry["required_seen"] == {seen_key(base="release"): retarget}
    await tick(61)
    assert missing_told(fake) == [], "the old base's minutes do not count"
    await tick(retarget + 601 - fake.now)
    told = missing_told(fake)
    assert len(told) == 1 and "merge queue" not in told[0], "it was never in the queue"


@pytest.mark.parametrize("fail", [False, True])
async def test_a_running_ci_keeps_the_ordinary_pending_hold(fake, fail):
    """#5552 review: a first CI stage running past ten minutes, its required later stage not
    posted yet (or the read unknown), is ordinary pending: no empty-commit request, no leaving
    the merge queue, and no required sighting to inherit once it settles."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    state["fail"] = fail
    fake.set(PR, checks="pending")
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake)
    while fake.now - 1000 < 900:
        await tick(60)
    assert state["asked"] > 0
    assert missing_told(fake) == []
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR], "still in line"
    assert fake.entry["hold"]["why"].startswith(f"{PR}'s checks are pending at {HEAD[:12]}")
    assert "required_seen" not in fake.entry and "required_unknown" not in fake.entry
    # It settles green with the required stage still absent: its own grace starts now.
    state["fail"] = False
    fake.set(PR, checks="green")
    await fake.service.evaluate(WORK)
    assert fake.entry["required_seen"] == {seen_key(): fake.now}
    assert missing_told(fake) == []


async def test_a_sibling_not_in_line_past_its_grace_frees_the_merge_queue(fake):
    """#5552 review: one pull request in line with its CI running, a sibling never in line
    missing its required check: at the sibling's grace the Work leaves the queue, as it cannot
    release, so other Works are not held behind it."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    required(fake)
    sibling = "eerovil/agentdeck#10"
    fake.pulls[sibling] = Pull(
        sibling, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green", base="master"
    )
    fake.digests[(sibling, OTHER)] = DIGEST
    fake.set(PR, checks="pending")
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    await passed(fake, targets=[PR])
    await passed(fake, head=OTHER, targets=[sibling])
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR]
    await tick(601)
    assert fake.service.store.place(WORK) == [], "the Work cannot release: out of line"
    assert len(missing_told(fake)) == 1 and sibling in missing_told(fake)[0]
    assert fake.merged == []


async def test_a_conflicting_pull_request_gets_no_missing_check_message(fake):
    """#5552 review: a conflict comes first; an empty commit cannot fix it and a PR CI may skip
    a conflicting head. The missing check's grace starts once the conflict is gone."""
    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    fake.set(PR, mergeable="CONFLICTING", merge_state="DIRTY")
    await passed(fake)
    while fake.now - 1000 < 900:
        await tick(60)
    assert len([k for _c, k, _t in problems(fake) if ":conflict:" in k]) == 1
    assert missing_told(fake) == [] and "required_seen" not in fake.entry
    assert state["asked"] == 0
    fake.set(PR, mergeable="MERGEABLE", merge_state="CLEAN")
    await fake.service.evaluate(WORK)
    cleared = fake.now
    assert fake.entry["required_seen"] == {seen_key(): cleared}
    assert missing_told(fake) == []
    await tick(cleared + 601 - fake.now)
    assert len(missing_told(fake)) == 1


@pytest.mark.parametrize("fail", [False, True])
async def test_a_restart_during_the_required_wait_arms_its_deadline_again(fake, fail):
    """#5552 review: a deploy during the grace lost its timer, and a Work with no ordinary
    review pass (a light bench) was skipped at start, so with no webhook nothing ever came.
    The start sweep now looks at a Work keeping a required-check sighting or unknown run."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=False, github_checks=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    state["fail"] = fail
    await passed(fake)
    assert fake.entry.get("required_unknown" if fail else "required_seen")
    await tick(300)
    for timer in timers:
        timer[2] = True  # the old process and its timers are gone
    restarted = WorkReleaseService(ReleaseStore(fake.service.store.path), fake.service.ports)
    restarted._has_pass = lambda *_args, **_kwargs: False  # no ordinary review verdict
    asked = state["asked"]
    await restarted.look_at_reviewed()
    assert state["asked"] == asked + 1, "looked at once at start"
    assert [t for t in timers if not t[2]], "its deadline is armed again"
    if not fail:
        await tick(301)
        told = missing_told(fake)
        assert len(told) == 1 and "merges once" not in told[0]


async def test_no_required_check_read_where_it_cannot_change_the_answer(fake):
    """#5536: a review-only repository, red checks and a draft are not read; with no port the
    release is as before."""
    fake.policy = Policy(auto_release=True, review_only=frozenset({"eerovil/agentdeck"}))
    state = required(fake)
    await passed(fake)
    assert state["asked"] == 0 and fake.merged == [(PR, "merge")]


@pytest.mark.parametrize("checks_gate", [True, False])
async def test_checks_pending_with_no_start_time_count_from_when_first_seen(fake, checks_gate):
    """#4328 review: a rollup giving no start time (or GitHub's zero time) would have waited
    silently for good. The hour runs from the first look that read that head pending, and a
    head that stopped reading pending starts afresh when it reads pending again."""
    tick, timers = timed(fake)
    fake.policy = Policy(
        auto_release=True, github_checks=frozenset({"eerovil/agentdeck"} if checks_gate else ())
    )
    fake.set(PR, checks="pending")
    await passed(fake)
    start = fake.now
    assert fake.entry["pending_seen"] == {f"{PR}@{HEAD}": start}
    await tick(CHECKS_STUCK_S / 2)
    await fake.service.evaluate(WORK)  # another look keeps the first time
    assert fake.entry["pending_seen"] == {f"{PR}@{HEAD}": start}
    assert fake.entry["hold"]["person"] is False
    await tick(CHECKS_STUCK_S / 2 + 1)
    assert fake.entry["hold"]["why"].endswith(CHECKS_NEVER_REPORTED)
    assert fake.entry["hold"]["person"] is True
    waits = await fake.service._pull_waits(
        WORK, fake.policy, fake.pulls, [PR], fake.entry["pending_seen"]
    )
    assert waits == [{"pull": PR, "lacks": hold_words(f"x {CHECKS_NEVER_REPORTED}")[0]}]
    # A re-run: red once, then pending again later, counts from then.
    fake.set(PR, checks="none")
    fake.policy = Policy(auto_release=False, github_checks=fake.policy.github_checks)
    await fake.service.evaluate(WORK)
    assert "pending_seen" not in fake.entry
    fake.set(PR, checks="pending")
    await fake.service.evaluate(WORK)
    assert fake.entry["pending_seen"] == {f"{PR}@{HEAD}": fake.now}
    assert fake.entry["hold"]["person"] is False


async def test_unreadable_labels_are_looked_at_again_after_a_back_off(fake):
    """trailhead issues#670: a pass recorded while the labels could not be read never read
    Ready for merge, since nothing looked at the Work again."""
    from agentdeck.work_release import AWAITING_MERGE

    tick, _timers = timed(fake)
    fake.policy = Policy(auto_release=False, spec_only_label="spec-only")
    fake.labels = None
    await passed(fake)
    assert fake.entry["retry"] == {"since": 1000.0, "delay": 60.0}
    await tick(59)
    assert fake.entry["retry"]["delay"] == 60.0, "not due yet"
    await tick(1)
    assert fake.entry["retry"]["delay"] == 120.0, "the back-off grows"
    fake.labels = {"claude"}
    await tick(120)
    assert fake.entry["awaiting_merge"] == {PR: HEAD}
    assert "retry" not in fake.entry
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    # A day of failed reads gives up.
    fake.labels = None
    await fake.service.evaluate(WORK)
    fake.now += 24 * 3600
    await tick(1800)
    assert "retry" not in fake.entry


async def test_an_unreadable_pull_request_is_looked_at_again_only_once_reviewed(fake):
    tick, _timers = timed(fake)
    real = fake.service.ports.read_pull

    async def unreadable(ref):
        return None

    fake.service.ports = replace(fake.service.ports, read_pull=unreadable)
    assert "could not be read" in await fake.service.evaluate(WORK)
    assert "retry" not in fake.entry, "with no pass, a verdict is what looks again"
    fake.service.ports = replace(fake.service.ports, read_pull=real)
    fake.green = set()
    await passed(fake)
    fake.service.ports = replace(fake.service.ports, read_pull=unreadable)
    assert "could not be read" in await fake.service.evaluate(WORK)
    assert "retry" in fake.entry
    fake.service.ports = replace(fake.service.ports, read_pull=real)
    fake.green = {HEAD}
    await tick(60)
    assert fake.merged == [(PR, "merge")]
    assert "retry" not in fake.entry
    # An unreadable comparison with the base is a failed read too.
    fake.set(PR, state="OPEN", behind_by=None)
    await passed(fake)
    assert "retry" in fake.entry


async def test_a_changes_needed_verdict_during_a_failed_read_drops_the_retry(fake):
    """#3024 review: a mark left on a Work with no pass kept it being looked at."""
    tick, timers = timed(fake)
    fake.policy = Policy(auto_release=False, spec_only_label="spec-only")
    fake.labels = None
    await passed(fake)
    assert "retry" in fake.entry
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], DIGEST)
    await tick(60)
    assert "retry" not in fake.entry
    assert not [t for t in timers if not t[2]], "no look left waiting"


def test_a_failed_read_is_told_apart_with_a_merge_queue_place():
    from agentdeck.work_release import LABELS_UNREADABLE, _failed_read

    assert _failed_read(f"{LABELS_UNREADABLE} (merge queue 2 of 3)")
    assert _failed_read(f"{PR}'s diff at {HEAD[:12]} could not be read to carry its review pass")
    assert _failed_read(f"{PR} merged; {CHAT_PR} could not be compared with its base")
    assert not _failed_read(f"{PR} has no review pass at {HEAD[:12]} (merge queue 1 of 2)")
    assert not _failed_read("a Poller card holds this Work")


# --- lighter review (#4399) ---


class FakeLight:
    """``light_review.LightReview`` as the release reads it."""

    def __init__(self) -> None:
        self.verdict = "pass"
        self.light = True
        self.go = (True, "")
        self.noted = True
        self.calls: list[tuple] = []

    async def look(self, ref, head, updated=""):
        self.calls.append(("look", ref, head, updated))
        return {"verdict": self.verdict, "cases": ["case_a"]} if self.light else None

    def is_light(self, ref, head):
        return self.light

    def answer_at(self, ref, head):
        return {"verdict": self.verdict, "digest": "light-digest", "cases": ["case_a"]}

    async def before_merge(self, work_id, ref, head):
        self.calls.append(("before_merge", ref, head))
        return self.go

    async def merged(self, ref, head=""):
        self.calls.append(("merged", ref, head) if head else ("merged", ref))

    async def updating(self, ref, head):
        self.calls.append(("updating", ref, head))
        return self.noted


async def _waits(fake):
    return await fake.service._pull_waits(WORK, fake.policy, fake.pulls, sorted(fake.pulls))


def _light(fake):
    light = FakeLight()
    fake.policy = Policy(
        auto_release=True, light_review=(("eerovil/agentdeck", "guarded.json", 15, "~/x"),)
    )
    fake.service.ports.light = light
    script = {HEAD}
    reruns = []

    async def script_green(work_id, commands):
        return set(script)

    async def rerun(work_id, repository, head, command=None):
        reruns.append((head, command))
        return True

    fake.service.ports.script_green_heads = script_green
    fake.service.ports.rerun_verification = rerun
    return light, script, reruns


async def test_a_light_pull_request_merges_on_its_bench_and_bin_test_with_no_review(fake):
    light, script, reruns = _light(fake)
    fake.green = set()  # the Work's ordinary verification proves nothing here
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]
    assert ("before_merge", PR, HEAD) in light.calls and ("merged", PR, HEAD) in light.calls
    assert reruns == [] and problems(fake) == []


async def test_a_light_sibling_is_not_named_as_waiting_for_a_review(fake):
    """#4589 review: a light pull request merges on its bench with no reviewer, so the call
    to verify its reviewed sibling does not say the Work waits for its review."""
    _light(fake)
    fake.service.ports.rerun_verification = None  # so the chat is told to run it itself
    other, head = "eerovil/quarry#77", "e" * 40
    fake.pulls[other] = Pull(other, "OPEN", False, head, "MERGEABLE", "CLEAN", "none")
    fake.note(other, head, "pass", f"pass:{other}@{head}", fake.now, {"digest": DIGEST})
    fake.green = set()
    await fake.service.evaluate(WORK)
    [verify] = [text for _c, m, text in fake.told if ":verify:" in m]
    assert other in verify and "also waits for the review" not in verify


@pytest.mark.parametrize("state", ["SUCCESS", "PENDING"])
async def test_a_drone_promote_alone_never_merges_a_gated_pull_request(fake, state):
    """#4976 review: a repository whose GitHub checks gate the merge, with only a Drone
    promote status (green or stuck pending) and no test, holds as on no CI at all."""
    fake.policy = Policy(auto_release=True, github_checks=frozenset({"eerovil/agentdeck"}))
    promote = {"context": "continuous-integration/drone/promote/staging", "state": state}
    fake.set(PR, checks=checks_state([promote]), pending_since=pending_since([promote]))
    await passed(fake)
    assert fake.merged == []
    assert await fake.service.evaluate(WORK) == f"{PR}'s checks are none at {HEAD[:12]}"


async def test_a_light_pull_request_waits_for_checks_its_repository_requires(fake):
    """#4401 review: a passing bench and a green script do not skip required checks."""
    light, _script, _reruns = _light(fake)
    fake.policy = Policy(
        auto_release=True,
        checks_required=frozenset({"eerovil/agentdeck"}),
        light_review=(("eerovil/agentdeck", "guarded.json", 15, "~/x"),),
    )
    fake.set(PR, checks="none")
    assert await fake.service.evaluate(WORK) == f"{PR}'s checks are none at {HEAD[:12]}"
    assert fake.merged == [] and fake.entry.get("waiting_checks")
    assert await _waits(fake) == [{"pull": PR, "lacks": "checks are none"}]
    fake.set(PR, checks="green")
    await fake.service.on_checks_done(WORK)
    assert fake.merged == [(PR, "merge")]


@pytest.mark.parametrize(
    ("verdict", "words"),
    [
        ("pending", "waits for its bench verdict (pending: case_a)"),
        ("unrun", "has a bench verdict that could not run"),
        ("worse", "has a bench verdict of worse"),
        ("running", "waits for its bench verdict (running)"),
        ("limit", "no longer merges light (the review point is reached)"),
        ("", "waits for its bench verdict"),
    ],
)
async def test_a_light_pull_request_waits_on_its_bench_verdict(fake, verdict, words):
    light, _script, _reruns = _light(fake)
    light.verdict = verdict
    answer = await fake.service.evaluate(WORK)
    assert words in answer and fake.merged == []
    lacks = await _waits(fake)
    assert lacks[0]["lacks"].startswith(words) if verdict != "running" else lacks


@pytest.mark.parametrize("verdict", ["pending", "unrun", "worse", "limit", "agent", "running"])
async def test_a_light_answer_other_than_pass_leaves_the_merge_queue_at_once(fake, verdict):
    """Rule 5: pending, could not run, worse, the review point and a head waiting for its
    agent leave the queue at once, even with checks pending; a running bench keeps the place
    of the first in line."""
    light, _script, _reruns = _light(fake)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    fake.set(PR, checks="pending")  # which alone would keep a held place
    light.verdict = verdict
    await fake.service.evaluate(WORK)
    placed = [ref for ref, *_rest in fake.service.store.place(WORK)]
    if verdict == "running":
        assert placed == [PR] and fake.entry.get("waiting_tests")
        assert PR not in fake.entry.get("light_out", {})
    else:
        assert placed == [] and fake.entry["light_out"] == {PR: HEAD}
    light.verdict = "pass"
    fake.set(PR, checks="green")
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")] and fake.entry["light_out"] == {}


async def test_a_queued_light_pass_sent_to_full_review_leaves_the_queue_with_checks_pending(
    fake,
):
    """One queue rule (#4401 review): a head that needs a new review pass leaves the queue
    whatever its checks say. Here the agent's pre-review-done recorded the review point
    (``past_limit``) between two looks, so the light service now answers the reviewed path."""
    light, _script, _reruns = _light(fake)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    fake.set(PR, checks="pending")
    light.light = False  # full for good now: no light hold, no review pass at the head
    answer = await fake.service.evaluate(WORK)
    assert f"{PR} has no review pass at {HEAD[:12]}" in answer
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == []


async def test_a_new_head_the_deck_did_not_make_waits_for_its_agent(fake):
    light, _script, _reruns = _light(fake)
    light.verdict = "agent"
    answer = await fake.service.evaluate(WORK)
    assert f"{PR}@{HEAD[:12]} is a new head; its agent calls pre-review-done" in answer
    assert fake.merged == []


async def test_an_unread_light_review_keeps_its_place_and_looks_again(fake):
    light, _script, _reruns = _light(fake)
    fake.service._join(WORK, "eerovil/agentdeck", PR)
    light.verdict = "unread"
    answer = await fake.service.evaluate(WORK)
    assert "light review could not be read" in answer and fake.merged == []
    assert [ref for ref, *_rest in fake.service.store.place(WORK)] == [PR]


async def test_a_light_head_with_no_green_bin_test_has_the_deck_run_it_once(fake):
    light, script, reruns = _light(fake)
    script.clear()
    answer = await fake.service.evaluate(WORK)
    assert "no green bin/test.sh run" in answer and fake.merged == []
    assert reruns == [(HEAD, ["bin/test.sh"])] and problems(fake) == []
    await fake.service.evaluate(WORK)
    assert len(reruns) == 1
    # Asked again with no result (cut off): the agent is told, once.
    told = f"work-release:{WORK}:light-tests:{PR}@{HEAD[:12]}"
    assert [m for _c, m, _t in problems(fake)] == [told]
    # #4401 review: the command it gives runs as written (the CLI needs the token).
    [text] = [t for _c, _m, t in problems(fake)]
    assert '--verification --session-token "<token>"' in text
    assert "a literal token or a shell variable" in text
    assert "report the missing token and do not submit" in text
    assert "$AGENTDECK_SESSION_TOKEN" not in text
    assert "--work eerovil/agentdeck#7" in text
    assert text.endswith("-- bin/test.sh`, with no other arguments and no shell around it.")
    assert await _waits(fake) == [{"pull": PR, "lacks": "bin/test.sh is not green"}]


async def test_a_light_head_merges_on_the_repositorys_own_test_command(fake):
    """#5068: a repository naming ``test_command`` has the deck run that, its text names it,
    and a green run of it or of plain bin/test.sh (the stronger run) merges."""
    light, script, reruns = _light(fake)
    fast = ("bin/test.sh", "--fast")
    fake.policy = replace(fake.policy, test_commands=(("eerovil/agentdeck", fast),))
    asked = []

    async def script_green(work_id, commands):
        asked.append(commands)
        return set(script)

    fake.service.ports.script_green_heads = script_green
    script.clear()
    answer = await fake.service.evaluate(WORK)
    assert "no green bin/test.sh --fast run" in answer and fake.merged == []
    assert reruns == [(HEAD, ["bin/test.sh", "--fast"])]
    assert asked[0] == (fast, ("bin/test.sh",))
    await fake.service.evaluate(WORK)  # cut off: the chat is told the named command
    [text] = [t for _c, _m, t in problems(fake)]
    assert "a run of exactly `bin/test.sh --fast` is green" in text
    assert text.endswith("-- bin/test.sh --fast`, with no other arguments and no shell around it.")
    assert await _waits(fake) == [{"pull": PR, "lacks": "bin/test.sh --fast is not green"}]
    script.add(HEAD)
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]


async def test_another_commands_run_does_not_stop_the_bin_test_rerun(fake):
    """#4401 review: a failed or running verification of another command at the head says
    nothing about bin/test.sh, so the deck still runs it once; a failed or running
    bin/test.sh does hold it off."""
    light, script, reruns = _light(fake)
    script.clear()
    fake.red, fake.verifying = {HEAD}, True  # an earlier pytest run failed, another runs
    script_red: set[str] = set()
    script_running = [False]

    async def script_failed(work_id, commands):
        return set(script_red)

    async def script_verifying(work_id, commands):
        return script_running[0]

    fake.service.ports.script_failed_heads = script_failed
    fake.service.ports.script_verifying = script_verifying
    await fake.service.evaluate(WORK)
    assert reruns == [(HEAD, ["bin/test.sh"])] and problems(fake) == []

    other, script2, reruns2 = _light(fake)
    script2.clear()
    fake.service.ports.script_failed_heads = script_failed
    fake.service.ports.script_verifying = script_verifying
    fake.service.store.put(WORK, {})
    script_red.add(HEAD)
    await fake.service.evaluate(WORK)
    script_red.clear()
    script_running[0] = True
    await fake.service.evaluate(WORK)
    assert reruns2 == [] and problems(fake) == []


async def test_a_review_asked_between_the_light_hold_and_the_merge_never_merges(fake):
    """#4401 review round 3: the hold read the head light, then a review was asked, so it
    reads full at the merge. With no review pass it still merges only through the light
    check, which refuses."""
    light, _script, _reruns = _light(fake)
    looked = light.look

    async def look_then_press(ref, head, updated=""):
        answer = await looked(ref, head, updated)
        light.light = False  # a Review press lands right after the hold passed
        light.go = (False, f"{PR} takes a full review now")
        return answer

    light.look = look_then_press
    answer = await fake.service.evaluate(WORK)
    assert fake.merged == [] and ("before_merge", PR, HEAD) in light.calls
    assert "full review" in answer or "review pass" in answer


async def test_a_light_merge_holds_when_the_last_check_says_so(fake):
    light, _script, _reruns = _light(fake)
    light.go = (False, f"{PR} runs the bench verdict before the merge")
    answer = await fake.service.evaluate(WORK)
    assert "runs the bench verdict before the merge" in answer and fake.merged == []


async def test_a_head_that_is_not_light_waits_for_its_review_as_before(fake):
    light, _script, _reruns = _light(fake)
    light.light = False
    answer = await fake.service.evaluate(WORK)
    assert "has no review pass" in answer and fake.merged == []


async def test_a_light_pull_request_is_noted_before_the_deck_updates_it(fake):
    """Rule 6: the head it updates from is saved first; unsaved, it is not updated."""
    light, _script, _reruns = _light(fake)
    fake.set(PR, merge_state="BEHIND", behind_by=2)
    light.noted = False
    answer = await fake.service.evaluate(WORK)
    assert fake.updated == [] and "could not be read before its update" in answer
    light.noted = True
    await fake.service.evaluate(WORK)
    assert fake.updated == [PR] and ("updating", PR, HEAD) in light.calls
    assert fake.entry["updated"] == {PR: HEAD}


async def test_a_light_pull_request_merged_by_hand_counts_only_through_the_service(fake):
    light, _script, _reruns = _light(fake)
    fake.set(PR, state="MERGED")
    await fake.service.on_pull_event(WORK, PR, "closed", True)
    assert ("merged", PR) in light.calls


async def test_a_bench_answer_queues_one_look_and_one_more_behind_a_running_one(fake):
    """#4399 rev 10, 11: calls before a queued look starts join it; a call while one runs
    queues one more, which later calls join; a look cancelled before its first step, or an
    older one ending late, never leaves the Work wrongly queued or unqueued."""
    import asyncio

    service = fake.service
    runs: list[int] = []
    gate = asyncio.Event()

    async def evaluate(work_id):
        runs.append(len(runs))
        if len(runs) == 1:
            await gate.wait()
        return ""

    service.evaluate = evaluate
    service.queue_bench_look(WORK)
    service.queue_bench_look(WORK)  # before the first starts: joined
    first = service._bench_look_queued[WORK]
    await asyncio.sleep(0)
    assert runs == [0] and WORK not in service._bench_look_queued
    service.queue_bench_look(WORK)  # while one runs: one more
    second = service._bench_look_queued[WORK]
    service.queue_bench_look(WORK)  # joined to the second
    assert second is not first and service._bench_look_queued[WORK] is second
    gate.set()
    await asyncio.gather(first, second)
    assert runs == [0, 1] and WORK not in service._bench_look_queued

    # Cancelled before its first step: nothing is left queued, and the next call starts one.
    service.queue_bench_look(WORK)
    cancelled = service._bench_look_queued[WORK]
    cancelled.cancel()
    await asyncio.gather(cancelled, return_exceptions=True)
    assert WORK not in service._bench_look_queued
    service.queue_bench_look(WORK)
    await service._bench_look_queued[WORK]
    assert len(runs) == 3

    # A newer look queued while an older one runs is not taken off by the older one's end.
    # (asyncio always runs the newer task's first step before the older one's done-callbacks,
    # so that step, not the callback, takes it off; the callback's identity check is what
    # keeps a cancelled task from taking off a newer entry.)
    gate.clear()
    runs.clear()
    service.queue_bench_look(WORK)
    older = service._bench_look_queued[WORK]
    await asyncio.sleep(0)  # the older one runs, waiting on the gate
    service.queue_bench_look(WORK)
    newer = service._bench_look_queued[WORK]
    gate.set()
    await asyncio.gather(older, newer)
    assert len(runs) == 2 and WORK not in service._bench_look_queued


async def test_a_look_queued_by_a_bench_answer_sees_the_answer_written_mid_look(fake):
    """#4399 rev 10: an answer written while a look is past its bench read gets a look of its
    own, which merges the light pull request instead of holding it on "bench pending"."""
    import asyncio

    light, _script, _reruns = _light(fake)
    light.verdict = "pending"
    looked = asyncio.Event()
    go_on = asyncio.Event()
    look = light.look

    async def slow_look(ref, head, updated=""):
        answer = await look(ref, head, updated)
        if not looked.is_set():
            looked.set()
            await go_on.wait()
        return answer

    light.look = slow_look
    fake.service.queue_bench_look(WORK)
    first = fake.service._bench_look_queued[WORK]
    await looked.wait()
    light.verdict = "pass"  # the run ends now
    fake.service.queue_bench_look(WORK)
    second = fake.service._bench_look_queued[WORK]
    go_on.set()
    await asyncio.gather(first, second)
    assert fake.merged == [(PR, "merge")]


@pytest.mark.parametrize("doc", [True, False, None])
async def test_a_doc_only_pull_request_merges_after_its_base_update_with_no_re_test(fake, doc):
    """#5066, robot 3 Dec: the deck brought a reviewed `AGENTS.md`-only pull request up to its
    base and it then waited a whole re-test turn first in line. A base update that changed
    only doc files from the base merges once it lands, its CI still counting; any other (or an
    unread answer, asked again on the next look) waits for its test run as before."""
    reruns = []

    async def rerun(work_id, repository, head):
        reruns.append(head)
        return True

    fake.service.ports.rerun_verification = rerun
    fake.set(PR, merge_state="BEHIND", behind_by=1)
    await passed(fake)
    assert fake.updated == [PR] and fake.merged == []
    # GitHub shows the update: the same diff at a new head no job has tested.
    fake.set(PR, head=OTHER, merge_state="CLEAN", behind_by=0, checks="pending")
    fake.digests[(PR, OTHER)] = DIGEST
    fake.doc_update = doc
    await fake.service.evaluate(WORK)
    assert fake.merged == [] and fake.doc_asked == [(PR, HEAD, OTHER)]
    assert reruns == ([] if doc else [OTHER])
    waits = await fake.service._pull_waits(WORK, fake.policy, fake.pulls, [PR], None, fake.entry)
    assert ({"pull": PR, "lacks": "tests are not green"} in waits) is (not doc)
    fake.set(PR, checks="green")  # its CI is what a doc-only head waits on
    await fake.service.evaluate(WORK)
    if doc:
        assert fake.merge_heads == [OTHER] and len(fake.doc_asked) == 1
        assert reruns == []
    else:
        assert fake.merged == []
        # Proven not doc-only is kept; an unread answer is asked again.
        assert len(fake.doc_asked) == (2 if doc is None else 1)


async def test_a_doc_only_base_update_skips_no_failed_run_and_no_untested_head(fake):
    """#5067 helpers: the head the deck updated from must have been tested, as a test may
    read a doc file, and a failed run at the new head still holds it."""
    fake.green = set()  # the old head was never tested
    fake.service.store.put(WORK, {"updated": {PR: HEAD}})  # the deck updated it from HEAD
    fake.set(PR, head=OTHER, merge_state="CLEAN", behind_by=0)
    fake.digests[(PR, OTHER)] = DIGEST
    fake.doc_update = True
    await passed(fake, head=OTHER)
    assert fake.merged == [] and fake.doc_asked == []
    # Tested at the old head, but a run failed at the new one.
    fake.green = {HEAD}
    fake.red = {OTHER}
    await fake.service.evaluate(WORK)
    assert fake.merged == [] and fake.doc_asked == []
    fake.red = set()
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [OTHER] and fake.doc_asked == [(PR, HEAD, OTHER)]


async def test_a_second_base_update_on_a_proven_doc_only_head_needs_no_run_either(fake):
    """#5067 review: master moved while a proven doc-only head waited on its CI; the deck
    updates it again, and that head counts as tested, so the next is asked once and merges."""
    reruns = []

    async def rerun(work_id, repository, head):
        reruns.append(head)
        return True

    fake.service.ports.rerun_verification = rerun
    third = "c" * 40
    fake.set(PR, merge_state="BEHIND", behind_by=1)
    await passed(fake)
    fake.doc_update = True
    fake.set(PR, head=OTHER, merge_state="CLEAN", behind_by=0, checks="pending")
    fake.digests[(PR, OTHER)] = DIGEST
    await fake.service.evaluate(WORK)
    fake.set(PR, checks="green", merge_state="BEHIND", behind_by=1)
    await fake.service.evaluate(WORK)
    assert fake.updated == [PR, PR] and fake.merged == [] and fake.green == {HEAD}
    fake.set(PR, head=third, merge_state="CLEAN", behind_by=0)
    fake.digests[(PR, third)] = DIGEST
    await fake.service.evaluate(WORK)
    assert fake.doc_asked == [(PR, HEAD, OTHER), (PR, OTHER, third)]
    assert fake.merge_heads == [third] and reruns == []


async def test_a_light_doc_only_base_update_needs_no_new_bin_test_run(fake):
    """#5067 review: a light pull request's doc-only base update counts as green for the
    bin/test.sh step, unless that script failed at the new head; the Work page agrees."""
    light, script, reruns = _light(fake)
    red: set[str] = set()

    async def script_failed(work_id, commands):
        return set(red)

    fake.service.ports.script_failed_heads = script_failed
    fake.green = set()
    fake.set(PR, merge_state="BEHIND", behind_by=1)
    await fake.service.evaluate(WORK)
    assert fake.updated == [PR] and fake.merged == []
    fake.set(PR, head=OTHER, merge_state="CLEAN", behind_by=0)
    fake.doc_update = True
    red.add(OTHER)  # bin/test.sh failed at the new head: held
    await fake.service.evaluate(WORK)
    assert fake.merged == [] and fake.doc_asked == []
    red.clear()
    await fake.service.evaluate(WORK)
    assert fake.merge_heads == [OTHER] and fake.doc_asked == [(PR, HEAD, OTHER)]
    assert reruns == []


async def test_a_failed_run_at_a_proven_doc_only_head_shows_on_the_work_page(fake):
    """#5067 review: proven first, then a run fails there: held, and its stored answer is
    dropped, so "what it lacks" names the tests again."""
    fake.service.store.put(WORK, {"updated": {PR: HEAD}})
    fake.set(PR, head=OTHER, checks="pending")
    fake.digests[(PR, OTHER)] = DIGEST
    fake.doc_update = True
    await passed(fake, head=OTHER)
    assert fake.entry["doc_updates"] == {PR: [OTHER, True]}
    fake.red = {OTHER}
    fake.set(PR, checks="green")
    await fake.service.evaluate(WORK)
    assert fake.merged == [] and PR not in fake.entry.get("doc_updates", {})
    waits = await fake.service._pull_waits(WORK, fake.policy, fake.pulls, [PR], None, fake.entry)
    assert {"pull": PR, "lacks": "tests are not green"} in waits


async def test_an_epic_release_merges_only_while_its_diff_is_the_one_its_pass_named(fake):
    """A pass is kept by head; a release retargeted to another base keeps its head and changes
    its diff, so the release reads the diff again right before merging it (#5239)."""
    from dataclasses import replace

    fake.pulls[PR] = replace(
        fake.pulls[PR], checks="pending", head_branch="epic/7", base="master"
    )
    await passed(fake)
    assert fake.merged == []
    fake.pulls[PR] = replace(fake.pulls[PR], checks="green")
    # It waits for a person's Merge, even here where the project merges on its own (#5260), and
    # the page offers one.
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.merged == [] and fake.service.approval(WORK, [(PR, "OPEN", False)]) == "offered"
    fake.busy = True  # pressed while its chat works, so the press alone merges nothing yet
    await fake.service.request_merge(WORK)
    fake.busy = False
    fake.digests[(PR, HEAD)] = "e" * 64
    await fake.service.evaluate(WORK)
    assert fake.merged == []
    assert any("no longer the diff its review passed" in text for _c, _m, text in fake.told)
    # The diff back as it was reviewed: it merges.
    fake.digests[(PR, HEAD)] = DIGEST
    await fake.service.evaluate(WORK)
    assert fake.merged == [(PR, "merge")]
    assert fake.merge_epic == ["master"], "the port is told the base the diff was checked on"


# --- an epic's Release (#5261) ---

RA, RB = "eerovil/agentdeck#20", "eerovil/other#21"
REPOS = ["eerovil/agentdeck", "eerovil/other"]


class FakeReleaseGitHub:
    """GitHub as an epic's Release reads it: ``epic/7`` ahead in both code repositories."""

    def __init__(self, fake) -> None:
        self.fake = fake
        self.issues: list[tuple] | None = []  # ``SubIssue``'s fields
        self.reopened: float | None = None  # when a reopened one was; ``None`` unread
        self.into: dict[str, list[str]] = {}
        self.ahead: dict[str, int] = {repo: 2 for repo in REPOS}
        self.released: dict[str, str] = {}  # repository -> head its merged release had
        self.after: dict[str, int] = {}  # commits on epic/7 after that head
        self.opened: list[str] = []
        self.owners: dict[str, str] = {}  # repository -> why another epic owns epic/7
        self.numbers = {"eerovil/agentdeck": 20, "eerovil/other": 21}
        self.heads = {"eerovil/agentdeck": HEAD, "eerovil/other": OTHER}
        self.defaults: dict[str, str] = {}  # repository -> its default branch, else master
        self.left = ""  # why the epic is not open and labelled now

    async def not_open_epic(self, repository, number):
        assert (repository, number) == ("eerovil/agentdeck", 7)
        return self.left

    async def sub_issues(self, repository, number):
        if self.issues is None:
            return None, "HTTP 502"
        return [SubIssue(*row) for row in self.issues], ""

    async def reopened_at(self, issue):
        return self.reopened, "" if self.reopened is not None else "HTTP 502"

    async def open_into(self, repository, branch):
        return list(self.into.get(repository, [])), ""

    async def default_branch(self, repository):
        return self.defaults.get(repository, "master"), ""

    async def merged_release(self, repository, number, default):
        return self.released.get(repository, ""), ""

    async def merged_release_pull(self, repository, number, default):
        head = self.released.get(repository, "")
        return f"{repository}#{self.numbers[repository]}" if head else "", head, ""

    async def merged_from(self, repository, branch):
        return [], ""

    async def ahead_by(self, repository, base, head):
        if base == self.defaults.get(repository, "master"):
            return self.ahead.get(repository, 0), ""
        return self.after.get(repository, 0), ""

    async def open_release(self, repository, number, default, epic):
        ref = f"{repository}#{self.numbers[repository]}"
        self.opened.append(ref)
        self.fake.pulls[ref] = Pull(
            ref,
            "OPEN",
            False,
            self.heads[repository],
            "MERGEABLE",
            "CLEAN",
            "green",
            head_branch="epic/7",
            base="master",
        )
        return ref, ""

    async def owner_problem(self, repository, number, epic, trackers):
        return self.owners.get(repository, "")


@pytest.fixture
def release(fake):
    """An epic Work with no open pull request of its own, ready to be released: the pull
    requests the press opens are the Work's, as the web registers them."""
    fake.pulls.clear()
    fake.green = {HEAD, OTHER}
    github = FakeReleaseGitHub(fake)
    fake.service.ports.release_github = github
    return github


def release_pass(fake, ref, head):
    """A light release pass, as #5239 records it: by head, with the diff's digest."""
    fake.digests[(ref, head)] = DIGEST
    fake.note(ref, head, "pass", f"pass:{ref}@{head}", fake.now, {"digest": DIGEST})


async def pressed(fake):
    return await fake.service.release_press(WORK, list(REPOS))


async def test_a_release_opens_every_pull_request_and_merges_them_once_all_are_ready(fake, release):
    """The press opens one per repository ahead; the ordinary Work gate then merges none
    until every one is reviewed and green, and keeps ``epic/7`` (the merge port's part).
    A release waits for a person's Merge even where the project merges on its own (#5260),
    so the press is that Merge: without it, nothing merges."""
    answer = await pressed(fake)
    assert answer["refs"] == [RA, RB] and release.opened == [RA, RB]
    assert answer["approve"] is True, "every release waits for a person's Merge"
    release_pass(fake, RA, HEAD)
    await fake.service.evaluate(WORK)
    assert fake.merged == [], "one reviewed is not all reviewed"
    release_pass(fake, RB, OTHER)
    await fake.service.evaluate(WORK)
    assert fake.merged == [], "a project that merges on its own still waits for the press"
    await fake.service.request_merge(WORK, only=answer["refs"])
    await fake.service.evaluate(WORK)
    assert fake.merged == [(RA, "merge"), (RB, "merge")]
    assert fake.merge_epic == ["master", "master"]
    # Pressed again: nothing is left to release.
    release.released = {repo: "c" * 40 for repo in REPOS}
    with pytest.raises(PressRefused, match="already released. A later .* merges by Merge"):
        await pressed(fake)
    # The page offers Merge at once, not at the next sweep (#5317).
    kept = fake.entry["release_prepare"]
    assert (kept["text"], kept["over"]) == ("already released", True)


async def test_a_release_on_a_project_that_waits_for_a_person_is_their_merge(fake, release):
    """The design review's note: on a project that does not merge on its own the press
    answers ``approve``, and the web records it as Merge for these diffs."""
    fake.policy = Policy(auto_release=False)
    answer = await pressed(fake)
    assert answer["approve"] is True
    release_pass(fake, RA, HEAD)
    release_pass(fake, RB, OTHER)
    # A pull request registered to the Work between the press and its Merge (review
    # r-742aa65daeb0): the Merge is for exactly the release's, so none is recorded.
    late = "eerovil/agentdeck#31"
    fake.pulls[late] = Pull(late, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green")
    with pytest.raises(PressRefused, match="not one of the release's"):
        await fake.service.request_merge(WORK, only=answer["refs"])
    assert "asked" not in fake.entry and fake.merged == []
    fake.pulls.pop(late)
    # One not yet registered here (the registration still on its way): no Merge either.
    held = fake.pulls.pop(RB)
    with pytest.raises(PressRefused, match="not open and registered"):
        await fake.service.request_merge(WORK, only=answer["refs"])
    fake.pulls[RB] = held
    await fake.service.request_merge(WORK, only=answer["refs"])
    assert fake.merged == [(RA, "merge"), (RB, "merge")]


async def test_a_release_press_refuses_before_any_write(fake, release):
    """Unfinished parts, a part open into the branch, commits after a merged release,
    another epic owning the branch, and another open pull request on the Work each refuse,
    with nothing opened."""
    release.issues = [("eerovil/agentdeck#8", True)]
    with pytest.raises(PressRefused, match="not finished: sub-issue eerovil/agentdeck#8 has no"):
        await pressed(fake)
    release.issues = []
    release.into = {"eerovil/other": ["eerovil/other#30"]}
    with pytest.raises(PressRefused, match="other#30"):
        await pressed(fake)
    release.into = {}
    release.released, release.after = {"eerovil/other": "c" * 40}, {"eerovil/other": 1}
    # Beside one that is ahead it is only left out.
    release.ahead = {"eerovil/agentdeck": 0, "eerovil/other": 1}
    with pytest.raises(PressRefused, match="commits after its release merged"):
        await pressed(fake)
    release.released, release.after, release.ahead = {}, {}, {repo: 2 for repo in REPOS}
    release.owners = {"eerovil/other": "claimed by eerovil/tracker#7"}
    with pytest.raises(PressRefused, match="claimed"):
        await pressed(fake)
    release.owners = {}
    fake.pulls[PR] = Pull(PR, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green", base="master")
    with pytest.raises(PressRefused, match="other open pull requests"):
        await pressed(fake)
    # Epic-shaped but not this release's (review r-742aa65daeb0): another epic's branch, and
    # this epic's branch in a repository the press does not release.
    for ref, branch in (("eerovil/agentdeck#40", "epic/8"), ("eerovil/elsewhere#41", "epic/7")):
        fake.pulls[PR] = Pull(
            ref, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green", head_branch=branch
        )
        fake.pulls[ref] = fake.pulls.pop(PR)
        with pytest.raises(PressRefused, match=f"other open pull requests: {ref}"):
            await pressed(fake)
        fake.pulls.pop(ref)
    assert release.opened == [] and fake.merged == []


async def test_a_press_cut_off_partway_is_finished_by_pressing_again(fake, release):
    """One repository's release merged before the rest was registered: pressing again reads
    it as released and opens or finds only the other's; a failed open names those open."""
    original = release.open_release

    async def open_release(repository, number, default, epic):
        if repository == "eerovil/other":
            return "", "HTTP 502"
        return await original(repository, number, default, epic)

    release.open_release = open_release
    # GitHub was written: answered, not refused, so the web registers it and says the press
    # is unfinished (review r-6c2e51170ca2).
    answer = await pressed(fake)
    assert answer["refs"] == [RA] and answer["approve"] is False
    assert "HTTP 502" in answer["unfinished"] and f"already open: {RA}" in answer["unfinished"]
    release.open_release = original
    release.released = {"eerovil/agentdeck": HEAD}  # merged; epic/7 not ahead of it
    fake.pulls.pop(RA)
    answer = await pressed(fake)
    assert answer["refs"] == [RB] and release.opened == [RA, RB]


async def test_a_press_after_one_repository_merged_releases_the_others(fake, release):
    """The others follow whatever part came since, without the merged one's newer commits,
    which no release of this epic carries (#5269)."""
    release.released = {"eerovil/agentdeck": HEAD}
    release.after = {"eerovil/agentdeck": 1}
    release.issues = [("eerovil/agentdeck#8", True)]
    answer = await pressed(fake)
    assert answer["refs"] == [RB] and "Left out: epic/7 has commits" in answer["text"]


async def prepared(fake):
    return await fake.service.prepare_release(WORK, list(REPOS))


@pytest.mark.parametrize("after", [0, 1])
async def test_an_epic_with_no_release_left_merges_its_later_pull_request_by_merge(
    fake, release, after
):
    """#5317: Release was its only merge button and could only refuse. Commits that no release
    carries do not bring Release back either, as an epic has one per repository."""
    release.released = {repo: "c" * 40 for repo in REPOS}
    release.after = {REPOS[0]: after}
    release.ahead = {REPOS[0]: after}
    answer = await prepared(fake)
    assert answer["refs"] == [] and fake.entry["release_prepare"]["over"] is True
    fake.policy = Policy(auto_release=False)
    fake.pulls[PR] = Pull(PR, "OPEN", False, HEAD, "MERGEABLE", "CLEAN", "green", base="master")
    release_pass(fake, PR, HEAD)
    await fake.service.request_merge(WORK)
    assert fake.merged == [(PR, "merge")]
    # Another repository is ahead now, with a later pull request still open: no release opens
    # beside it, its Merge merges it alone, and the release then waits for a press of its own.
    release.released, release.after = {REPOS[0]: "c" * 40}, {}
    release.ahead = {REPOS[1]: 1}
    later = f"{REPOS[0]}#77"
    fake.pulls.clear()
    fake.pulls[later] = Pull(
        later, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green", base="master"
    )
    answer = await prepared(fake)
    assert answer["refs"] == [] and later in answer["unfinished"]
    assert "over" not in fake.entry["release_prepare"]
    release_pass(fake, later, OTHER)
    await fake.service.request_merge(WORK)
    assert fake.merged == [(PR, "merge"), (later, "merge")]
    assert (await prepared(fake))["refs"] == [RB]
    release_pass(fake, RB, OTHER)
    await fake.service.evaluate(WORK)
    assert len(fake.merged) == 2, "the Merge of the later one is not a Release press"


async def test_parts_nothing_will_bring_in_are_told_to_the_epics_chat_once(fake, release):
    """#5304: a go-live step waits for the release that waited for it, and nobody was told."""
    release.issues = [("eerovil/agentdeck#8", True), ("eerovil/agentdeck#9", True)]
    chats = {"github_issue:eerovil/agentdeck#9": "chat-9", WORK: "chat-a"}
    fake.service.ports.chat = chats.get

    def told():
        return [text for _chat, key, text in fake.told if ":parts-idle:" in key]

    async def later():
        fake.now += 900
        return await prepared(fake)

    await later()
    await later()
    assert told() == [], "a part with a chat may still bring its code"
    del chats["github_issue:eerovil/agentdeck#9"]
    await prepared(fake)
    assert told() == [], "the same reason is old, but nothing was idle until now"
    release.into = {REPOS[0]: [f"{REPOS[0]}#30"]}
    await later()
    assert told() == [], "an open pull request into the branch is on its way"
    release.into = {}
    release.ahead = {}
    await later()
    await later()
    assert told() == [], "the branch holds nothing to release"
    release.ahead = {repo: 2 for repo in REPOS}
    await prepared(fake)
    await later()
    assert len(told()) == 1 and "#8, eerovil/agentdeck#9" in told()[0]
    assert "`after-release`" in told()[0]
    await later()
    assert len(told()) == 1
    # One is labelled: the other is a new set, told once it has held a while.
    release.issues[0] = (*release.issues[0], False, True)
    await later()
    assert len(told()) == 1
    await later()
    assert len(told()) == 2 and "#8" not in told()[1]
    release.issues[1] = (*release.issues[1], False, True)
    assert "gets the label after-release" in fake.entry["release_prepare"]["text"]
    answer = await later()
    assert answer["refs"] == [RA, RB]
    # The page names them by the Release button (#5305), also while the release merges.
    left = ["eerovil/agentdeck#8", "eerovil/agentdeck#9"]
    assert fake.entry["release_set"]["after"] == left
    assert answer["text"].endswith(f"Left for after the release: {', '.join(left)}.")
    release.released = {REPOS[0]: HEAD}
    await later()
    assert fake.entry["release_set"]["after"] == left
    release.released = {}
    await later()
    # Reviewed, it is the owner's: the Work reads Ready for merge with a Release to press.
    release_pass(fake, RA, HEAD)
    release_pass(fake, RB, OTHER)
    await fake.service.evaluate(WORK)
    open_pulls = [(RA, "OPEN", False), (RB, "OPEN", False)]
    assert fake.service.approval(WORK, open_pulls) == "offered" and fake.merged == []


async def test_idle_parts_are_timed_by_the_whole_set_not_by_the_reason_shown(fake, release):
    """#5304 review: the reason names five parts, so a changed sixth reads the same."""
    release.issues = [(f"eerovil/agentdeck#{n}", True) for n in (1, 2, 3, 4, 5, 6)]
    fake.service.ports.chat = {WORK: "chat-a"}.get

    def told():
        return [text for _chat, key, text in fake.told if ":parts-idle:" in key]

    reason = (await prepared(fake))["unfinished"]
    assert "and 1 more" in reason
    fake.now += 900
    release.issues[5] = ("eerovil/agentdeck#8", True)
    assert (await prepared(fake))["unfinished"] == reason and told() == []
    # A look that cannot tell starts the time again.
    parts, release.issues = release.issues, None
    fake.now += 900
    await prepared(fake)
    release.issues = parts
    await prepared(fake)
    assert told() == []
    fake.now += 900
    await prepared(fake)
    assert len(told()) == 1 and "#8" in told()[0] and "#6" not in told()[0]


async def test_the_release_is_opened_and_reviewed_before_the_press(fake, release):
    """#5269: opened with no press; nothing merges, reviewed or not, until one press."""
    release.issues = [("eerovil/agentdeck#8", True)]
    answer = await prepared(fake)
    assert answer["refs"] == [] and "sub-issue eerovil/agentdeck#8" in answer["unfinished"]
    assert fake.entry["release_prepare"]["text"] == answer["unfinished"]
    assert release.opened == []
    release.issues = []
    answer = await prepared(fake)
    assert (answer["refs"], answer["approve"]) == ([RA, RB], False)
    assert "Release opened" in answer["text"] and "until Release is pressed" in answer["text"]
    assert fake.entry["release_prepare"]["text"] == ""
    assert fake.entry["release_set"]["pulls"] == [RA, RB]
    release_pass(fake, RA, HEAD)
    release_pass(fake, RB, OTHER)
    await fake.service.evaluate(WORK)
    assert fake.merged == [] and fake.service.approval(
        WORK, [(RA, "OPEN", False), (RB, "OPEN", False)]
    ) == "offered"
    # The one press approves what was reviewed and merges both.
    answer = await pressed(fake)
    assert answer["approve"] is True and "Release pressed" in answer["text"]
    await fake.service.request_merge(WORK, only=answer["refs"])
    assert fake.merged == [(RA, "merge"), (RB, "merge")]


async def test_an_epic_closed_or_unlabelled_since_the_sweep_is_not_prepared(fake, release):
    """Nothing is opened or kept (#5269 review); a press already made still merges."""
    before = dict(fake.entry)
    release.left = "the epic is not open"
    answer = await prepared(fake)
    assert answer == {"refs": [], "unfinished": release.left, "approve": False}
    assert release.opened == [] and fake.entry == before
    answer = await pressed(fake)  # a person's own press is not the deck's doing
    release_pass(fake, RA, HEAD)
    fake.digests[(RB, OTHER)] = DIGEST
    await fake.service.request_merge(WORK, only=answer["refs"])
    assert (await prepared(fake))["unfinished"] == release.left
    release_pass(fake, RB, OTHER)
    await fake.service.evaluate(WORK)
    assert fake.merged == [(RA, "merge"), (RB, "merge")]


@pytest.mark.parametrize(
    "case, said",
    [
        ("no-set", "is being prepared"),
        ("unregistered", "is not registered yet"),
        ("closed", "was closed"),
        ("draft", "is a draft"),
        ("late-part", "pull request eerovil/other#30 into epic/7"),
        ("new-repository", "ahead in eerovil/third too"),
        ("unread", "could not be read"),
    ],
)
async def test_one_missing_member_holds_the_whole_release(fake, release, case, said):
    """A standing press never carries one repository alone: each member is there and out of
    draft, and the set still matches GitHub right before the first merge (#5269)."""
    answer = await pressed(fake)
    release_pass(fake, RA, HEAD)
    fake.digests[(RB, OTHER)] = DIGEST
    await fake.service.request_merge(WORK, only=answer["refs"])
    entry = fake.entry
    held = fake.pulls[RB]
    if case == "no-set":
        kept = entry.pop("release_set")
    elif case == "unregistered":
        fake.pulls.pop(RB)
    elif case == "closed":
        fake.pulls[RB] = replace(held, state="CLOSED")
    elif case == "draft":
        fake.pulls[RB] = replace(held, draft=True)
    elif case == "late-part":
        release.into = {"eerovil/other": ["eerovil/other#30"]}
    elif case == "new-repository":
        entry["release_set"]["repositories"].append("eerovil/third")
        release.ahead["eerovil/third"] = 1
    elif case == "unread":
        release.issues = None
    fake.service.store.put(WORK, entry)
    release_pass(fake, RB, OTHER)
    answer = await fake.service.evaluate(WORK)
    assert fake.merged == [] and said in answer
    # Put right, the press that stands merges both.
    entry = fake.entry
    if case == "no-set":
        entry["release_set"] = kept
    release.into, release.issues = {}, []
    release.ahead.pop("eerovil/third", None)
    fake.pulls[RB] = held
    fake.service.store.put(WORK, entry)
    fake.now += 3600
    await fake.service.evaluate(WORK)
    assert fake.merged == [(RA, "merge"), (RB, "merge")]


async def test_an_unregistered_member_beside_a_draft_one_is_no_error(fake, release):
    await pressed(fake)
    entry, facts = fake.entry, {RA: replace(fake.pulls[RA], draft=True)}
    assert await fake.service._release_moved(WORK, entry, facts) == ""


async def test_a_part_coming_after_the_first_repository_merged_holds_nothing(fake, release):
    """Once one release merged the others follow at what was approved (#5269)."""
    answer = await pressed(fake)
    fake.digests.update({(RA, HEAD): DIGEST, (RB, OTHER): DIGEST})
    await fake.service.request_merge(WORK, only=answer["refs"])
    fake.pulls[RA] = replace(fake.pulls[RA], state="MERGED")
    release.released = {"eerovil/agentdeck": HEAD}
    release.issues = [("eerovil/agentdeck#8", True)]
    release_pass(fake, RB, OTHER)
    await fake.service.evaluate(WORK)
    assert fake.merged == [(RB, "merge")]
    # And a later prepare keeps the merged one in the set, leaving out its newer commits.
    release.after = {"eerovil/agentdeck": 1}
    answer = await prepared(fake)
    assert answer["refs"] == [RB] and "Left out: epic/7 has commits" in answer["text"]
    assert fake.entry["release_set"]["pulls"] == [RA, RB]


async def test_a_press_on_a_draft_release_is_refused(fake, release):
    await prepared(fake)
    fake.pulls[RB] = replace(fake.pulls[RB], draft=True)
    original = release.open_release

    async def found(repository, number, default, epic):
        ref = f"{repository}#{release.numbers[repository]}"
        return (ref, "") if ref in fake.pulls else await original(repository, number, default, epic)

    release.open_release = found
    with pytest.raises(PressRefused, match="is a draft; mark it ready"):
        await pressed(fake)


PART_POLICY = Policy(auto_release=False, merge_method="merge")


def _part(fake, **changes):
    """``PR`` as a part of the Work's epic #5, into ``epic/5``, in a project that waits for a
    person's Merge (#5260)."""
    fake.policy = PART_POLICY
    fake.epic_answers = [""]
    fake.set(PR, base="epic/5", head_branch="agent/issue-7", cross=False, **changes)


def _verdict(fake, data, kind="pass", head=HEAD):
    fake.note(PR, head, kind, f"{kind}:{len(fake.events)}", fake.now, data)


async def test_an_epic_part_merges_into_its_branch_with_no_press(fake):
    """A part's pull request into ``epic/<n>`` merges once its review passed and its tests are
    green, though the project waits for a Merge everywhere else (#5260): into the branch by
    name, after a live read of the epic at the look and again right before the write."""
    _part(fake)
    await passed(fake)
    assert fake.merged == [(PR, "merge")] and fake.merge_part == ["epic/5"]
    assert fake.epic_asked[-1] == ("eerovil/agentdeck", 7, "epic/5", "eerovil/agentdeck")
    assert len(fake.epic_asked) == 2, "read at the look and again before the merge"
    assert fake.entry.get(EPIC_PARTS) == [PR]
    assert fake.service.approval(WORK, [(PR, "OPEN", False)]) == ""


@pytest.mark.parametrize(
    "case",
    [
        "not-a-part",
        "unread-at-merge",
        "squash",
        "master",
        "blocked",
        "work-tier",
        "press",
        "no-digest",
        "light",
        "fork",
    ],
)
async def test_an_epic_part_waits_for_a_press_when_its_merge_is_not_proven(fake, case):
    """Anything the part's merge rests on that does not hold, or cannot be read, leaves the
    press as it was (#5260 design review): it waits for a person's Merge, merging nothing."""
    _part(fake)
    if case == "not-a-part":
        fake.epic_answers = ["has no parent epic labelled `epic-branch`"]
    elif case == "unread-at-merge":
        fake.epic_answers = ["", "the parent could not be read"]
    elif case == "squash":
        fake.policy = replace(PART_POLICY, merge_method="squash")
    elif case == "master":
        fake.set(PR, base="master")
    elif case == "blocked":
        fake.set(PR, merge_state="BLOCKED")
    elif case == "fork":
        # Merged through its pull request on a press, never by a write to the branch.
        fake.set(PR, cross=True)
    if case == "work-tier":
        # A login with no Release tier, its pass carried from the head it read.
        _verdict(fake, {"digest": DIGEST, "by": "some-bot"}, head=OTHER)
        _verdict(fake, {"digest": DIGEST, "by": "some-bot", "carried_from": OTHER})
    elif case == "press":
        _verdict(fake, {"digest": DIGEST, "by": "a Merge press"})
    elif case == "no-digest":
        _verdict(fake, {"by": ""}, kind="accepted")
    elif case == "light":
        # A light head merges on its bench with no reviewer's pass, which a part needs.
        _light(fake)
        fake.policy = replace(
            PART_POLICY, light_review=(("eerovil/agentdeck", "guarded.json", 15, "~/x"),)
        )
    else:
        await passed(fake)
    answer = await fake.service.evaluate(WORK)
    assert fake.merged == []
    if case == "unread-at-merge":
        # The look found a part; the read right before the write did not, so nothing merged.
        assert len(fake.epic_asked) >= 2
    else:
        assert answer == AWAITING_MERGE
        assert fake.service.approval(WORK, [(PR, "OPEN", False)]) == "offered"


@pytest.mark.parametrize("trusted", [True, False])
async def test_a_part_merges_on_the_reviewers_asked_carried_pass_only_while_it_holds_work(
    fake, monkeypatch, trusted
):
    """The ``[reviewers]`` account's pass, on a review the deck asked for at the head it was
    carried from, merges a part as #4187 counts it: while that login holds Work (#5266
    review). With no Work tier (here no readable authorization at all), it waits for a press."""
    from agentdeck.poller_engine import authorization
    from agentdeck.poller_engine.authorization import parse_policy

    monkeypatch.setattr(authorization, "reviewer_logins", lambda: frozenset({"review-bot[bot]"}))
    _part(fake)
    if trusted:
        fake.policy = replace(
            PART_POLICY,
            authorization=parse_policy({"work": {"role": "admin"}, "release": {"role": "admin"}}),
        )
    fake.note(PR, OTHER, "asked", "asked:1", 1.0, {})
    _verdict(fake, {"digest": DIGEST, "by": "review-bot[bot]"}, head=OTHER)
    _verdict(fake, {"digest": DIGEST, "by": "review-bot[bot]", "carried_from": OTHER})
    answer = await fake.service.evaluate(WORK)
    if trusted:
        assert fake.merged == [(PR, "merge")] and fake.merge_part == ["epic/5"]
    else:
        assert fake.merged == [] and answer == AWAITING_MERGE


async def test_a_part_beside_a_pull_request_that_waits_waits_with_it(fake):
    """A press is per Work: a part beside a pull request into the default branch merges only
    with it, on a person's Merge (#5260)."""
    other = "eerovil/agentdeck#10"
    fake.pulls[other] = Pull(other, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    fake.digests[(other, OTHER)] = DIGEST
    fake.green.add(OTHER)
    _part(fake)
    await passed(fake, targets=(PR,))
    await passed(fake, head=OTHER, targets=(other,))
    assert await fake.service.evaluate(WORK) == AWAITING_MERGE
    assert fake.merged == []


async def test_a_part_landed_but_not_read_merged_is_not_counted_merged(fake):
    """GitHub marks a pull request merged once it reads the push into its base; until then the
    part is not merged, and the next look reads it so (#5260 design review)."""
    _part(fake)
    fake.merge_answer = LANDED
    await passed(fake)
    assert fake.merged == [(PR, "merge")] and fake.reread == []
    assert fake.pulls[PR].state == "OPEN"


def test_a_part_merges_into_its_branch_by_name_only_when_github_reads_it_mergeable(monkeypatch):
    """The part's merge names the branch (#5260): a retarget in the last moment cannot land it
    on the default branch. It skips the pull request's own rules, so GitHub must read it
    mergeable first; and it counts as merged only once GitHub reads it merged."""
    from agentdeck import gh_cli, work_release

    calls: list[list[str]] = []
    pull = {
        "merged": False,
        "ref": "agent/x",
        "repo": "eerovil/agentdeck",
        "base": "epic/5",
        "default": "master",
        "base_repo": "eerovil/agentdeck",
        "state": "clean",
        "sha": HEAD,
        "open": "open",
        "draft": False,
    }
    merged = {"now": "true"}
    behind = {"by": "0"}

    async def read(argv, **_kw):
        calls.append(list(argv))
        if argv[-1] == ".merged":
            return 0, merged["now"].encode()
        if argv[-1] == ".behind_by":
            return 0, behind["by"].encode()
        return 0, json.dumps(pull).encode()

    refused = {"now": False}

    async def write(argv, **_kw):
        calls.append(list(argv))
        if refused["now"]:
            return 1, b"", b"Update is not a fast forward"
        return 0, b"{}", b""

    monkeypatch.setattr(gh_cli, "run", read)
    monkeypatch.setattr(gh_cli, "run_once", write)

    def go():
        calls.clear()
        return asyncio.run(work_release.merge(PR, "merge", HEAD, part="epic/5"))[0]

    assert go() == MERGED
    compare = f"repos/eerovil/agentdeck/compare/epic/5...{HEAD}"
    assert calls[1][-3:] == [compare, "--jq", ".behind_by"]
    # A fast-forward by name, never forced: GitHub refuses it if the branch moved since.
    assert calls[2] == [
        "gh", "api", "-X", "PATCH", "repos/eerovil/agentdeck/git/refs/heads/epic/5",
        "-f", f"sha={HEAD}", "-F", "force=false",
    ]  # fmt: skip
    assert not any("PUT" in argv for argv in calls)
    assert calls[-1][-1] == "repos/eerovil/agentdeck/git/refs/heads/agent/x"
    # The branch moved between the read and the write: GitHub refuses, nothing is deleted.
    refused["now"] = True
    assert go() == FAILED and not any("DELETE" in argv for argv in calls)
    refused["now"] = False
    # Landed, not yet read merged: its branch is kept.
    merged["now"] = "false"
    assert go() == LANDED and not any("DELETE" in argv for argv in calls)
    # Each of these writes nothing.
    for change in (
        {"base": "master"},
        {"state": "blocked"},
        {"state": "unknown"},
        {"state": ""},
        {"repo": "someone/agentdeck"},
        {"sha": OTHER},  # pushed to since the look
        {"sha": ""},
        {"open": "closed"},
        {"draft": True},
        {"draft": None},
    ):
        saved = dict(pull)
        pull.update(change)
        assert go() == FAILED and len(calls) == 1, change
        pull.clear()
        pull.update(saved)
    # Behind its branch's tip (a sibling part landed this look), or unread: not merged.
    for by in ("1", ""):
        behind["by"] = by
        assert go() == FAILED and not any("PATCH" in argv for argv in calls), by
    behind["by"] = "0"


async def test_managed_release_waits_for_live_diff(fake):
    from unittest.mock import AsyncMock

    fake.policy = Policy(auto_release=True)
    fake.set(PR, checks="green")
    fake.service.validate_review = AsyncMock(return_value=False)
    await passed(fake)
    fake.service.validate_review.assert_awaited_with(PR, HEAD)
    assert not fake.merged

    async def rerun(*_):
        opened(fake, HEAD, 222, "another")
        return True

    fake.service.validate_review.side_effect = rerun
    await fake.service.evaluate(WORK)
    assert not fake.merged
    fake.service.validate_review.side_effect = None
    fake.service.validate_review.return_value = True
    fake.now += 1
    fake.note(PR, HEAD, "accepted", "owner-accepted", fake.now, {})
    await fake.service.evaluate(WORK)
    assert fake.merged


@pytest.mark.parametrize("before", [True, False])
async def test_second_findings_after_manual_merge_ask_for_one_follow_up(fake, before):
    opened(fake, OTHER, 1, "r1")
    fake.note(PR, OTHER, "changes", "a")
    opened(fake, HEAD, 2, "r2")
    text = f"Review of {PR} at {HEAD[:12]}: fix x"
    if before:
        fake.set(PR, state="MERGED")
    assert await fake.service.stale_findings(WORK, text, "", "r2") == ""
    fake.set(PR, state="MERGED")
    for _ in range(2):
        assert await fake.service.on_findings(WORK, "r2", text, "https://x/1")
    (message,) = fake.told
    assert "follow-up pull request" in message[2]
    assert "mark the pull request ready again" not in message[2]


async def test_second_findings_wait_for_the_owner_before_a_fix(fake):
    opened(fake, OTHER, 1, "r1")
    fake.note(PR, OTHER, "changes", "a")
    opened(fake, HEAD, 2, "r2")
    text = f"Review of {PR} at {HEAD[:12]}: fix x"
    assert await fake.service.stale_findings(WORK, text, "", "r2") == ""
    assert await fake.service.on_findings(WORK, "r2", text, "https://x/1")
    assert not fake.told
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], "", (), source="unique")
    limit = fake.service.review_decision(WORK, PR)
    assert limit.stopped and not fake.told
    fake.note(PR, HEAD, "review_allow", "grant", data={"revision": limit.revision})
    for _ in range(2):
        await fake.service.evaluate(WORK)
    assert len(fake.told) == 1 and "fix x" in fake.told[0][2]


@pytest.mark.parametrize("first", [True, False])
async def test_second_minor_sends_one_fix_in_either_order(fake, first):
    async def files(_pull):
        return {"src/a.py"}

    fake.service.ports.pull_files = files
    opened(fake, OTHER, 1, "r1")
    fake.note(PR, OTHER, "changes", "a")
    opened(fake, HEAD, 2, "r2")
    text = f"Review of {PR} at {HEAD[:12]}: fix x"
    assert await fake.service.stale_findings(WORK, text, "", "r2") == ""
    if first:
        await fake.service.on_findings(WORK, "r2", text, "https://x/1")
        assert not fake.told
    for _ in range(2):
        await fake.service.on_verdict(WORK, "minor", HEAD[:12], DIGEST)
        await fake.service.on_findings(WORK, "r2", text, "https://x/1")
    assert len(fake.told) == 1 and "minor fixes" in fake.told[0][2]
    assert not fake.service.review_decision(WORK, PR).stopped


@pytest.mark.parametrize("stamp", ["", "earlier"])
async def test_late_answer_cannot_settle_a_repeat_on_the_same_commit(fake, stamp):
    opened(fake, HEAD, 1, "earlier")
    fake.note(PR, HEAD, "changes", "failed")
    fake.note(PR, HEAD, "asked", "second", data={"request": "new", "again": "repeat"})
    opened(fake, HEAD, 2, "current", ask=False)
    for verdict in ("pass", "changes-needed"):
        await fake.service.on_verdict(WORK, verdict, HEAD[:12], DIGEST, stamp=stamp)
    assert not fake.passed() and not fake.told and not fake.merged
    assert fake.service.review_decision(WORK, PR).holds_merge
    await fake.service.on_verdict(WORK, "changes-needed", HEAD[:12], DIGEST, stamp="current")
    state = fake.service.review_decision(WORK, PR)
    assert state.stopped and state.request == "new" and not fake.told


@pytest.fixture
def capped(tmp_path, fake):
    from unittest.mock import AsyncMock

    from agentdeck import final_review
    from agentdeck.db import Db
    from agentdeck.review_pool import Admission

    db = Db(tmp_path / "reviews.db")
    s = fake.service
    pool = Admission(db.path, s.ports.pulls)
    from agentdeck.models import PullRequestRef

    def register(ref):
        repo, _, number = ref.partition("#")
        db.register_chat_pull_requests(
            "worker", ["worker"], [PullRequestRef(repo, int(number), WORK)]
        )

    fake.register = register
    register(PR)
    s.admission = s.final_pool = pool
    s.final_router = SimpleNamespace(
        _owner_of_pull=lambda *_: ("worker", WORK.split(":")[1]),
        _paperwork=AsyncMock(return_value=[]),
        _evidence_gaps=AsyncMock(return_value=[]),
        _design_gap=AsyncMock(return_value=""),
    )
    s.final_jobs = AsyncMock(return_value=[])

    async def merge(ref, method, head, *, guard):
        from agentdeck.work_release import _claim

        assert await _claim(guard, ref, head, dict(sha=head, base="", draft=False, open="open"))
        return await fake.merge(ref, method, head)

    s.ports = replace(
        s.ports,
        reviews=db.review_events,
        strict_reviews=db.review_events_or_raise,
        review_event=lambda *a, **kw: db.append_review_event(*a, **kw) or db.has_review_event(a[3]),
        merge=merge,
    )

    def stop(ref=PR, round=2, text="Fix focus"):
        request = ref + str(round)
        for kind in ("asked", "changes"):
            db.append_review_event(
                ref,
                "c" * 40 if round == 1 else HEAD,
                kind,
                kind + request,
                round * 100 + (kind == "changes"),
                dict(request=request, text=text),
            )

    fake.stop = stop
    stop(round=1)
    stop()

    def state(ref=PR):
        with pool.write() as c:
            return final_review.read(c, WORK, ref)[1]

    fake.state = state
    fake.db = db
    yield fake
    db.close()


@pytest.mark.parametrize("changed", [True, False])
async def test_final_candidate(capped, changed):
    f = capped
    s = f.service
    await s.evaluate(WORK)
    await s.evaluate(WORK)
    assert len(f.told) == 1
    generation = f.state()["generation"]
    head = OTHER if changed else HEAD
    f.set(PR, head=head)
    f.digests[PR, head] = DIGEST
    args = dict(generation=generation, head=head)
    report = await s.final_action(
        WORK,
        PR,
        dict(
            args,
            action="report",
            fixed=[dict(id="3", description="Fixed focus")] if changed else [],
            open=[]
            if changed
            else [
                dict(id="1", description="Focus moves", reason="Needs redesign", risk="Lost input")
            ],
        ),
    )
    assert report["report"]
    checked = dict(args, action="checked", report=report["report"])
    await s.final_action(WORK, PR, checked)
    assert not f.state()["offer"]
    job = final_job(head, 1, id="new")
    s.final_jobs.return_value = [job]
    await s.evaluate(WORK)
    assert not f.state()["offer"]
    job["submitted_at"] = report["after"] + 1
    await s.evaluate(WORK)
    assert f.state()["offer"], f.state()["status"]
    assert not f.merged
    decision = dict(args, offer=f.state()["offer"], action="approve")
    job["id"] = "replacement"
    assert "error" in await s.final_action(WORK, PR, decision, owner=True)
    assert not f.merged
    decision["offer"] = f.state()["offer"]
    assert await s.final_action(WORK, PR, decision, owner=True) == {"ok": True}
    assert f.merge_heads == [head]
    await s.final_action(WORK, PR, decision, owner=True)
    assert f.merge_heads == [head]


def final_job(head, at, *, id="job", state="done", ref=PR):
    """A verification job's row for this Work at ``head``, as the queue lists it."""
    import hashlib

    empty = hashlib.sha256(b"").hexdigest()
    snapshot = dict(
        root="/w",
        repository=ref.split("#")[0],
        head=head,
        staged_sha256=empty,
        tracked_diff_sha256=empty,
        untracked_sha256=empty,
        untracked_count=0,
    )
    return dict(
        id=id,
        purpose="verification",
        work_id=WORK,
        run_id="",
        state=state,
        result_class={"done": "success", "failed": "failure"}.get(state, ""),
        tested_workspace=snapshot,
        verified_workspace=snapshot,
        tested_workspaces={"r": snapshot},
        verified_workspaces={"r": snapshot},
        submitted_at=at,
    )


def first_task(f):
    return min(e.at for e in f.db.review_events(PR) if e.kind == "final_review")


@pytest.mark.parametrize("order", ["tests first", "report first", "before the task", "other head"])
async def test_final_tests_count_from_the_task_not_the_report(capped, order):
    f, s = capped, capped.service
    await s.evaluate(WORK)
    started = {"before the task": -1, "report first": 1000}.get(order, 0.0001)
    job = final_job(OTHER if order == "other head" else HEAD, first_task(f) + started)
    s.final_jobs.return_value = [dict(job, state="running", result_class="")]
    row = await final_report(f)
    if order == "tests first":
        assert job["submitted_at"] < row["after"]
    await s.evaluate(WORK)
    assert not f.state()["offer"]
    f.told.clear()
    s.final_jobs.return_value = [job]
    await s.evaluate(WORK)
    await s.evaluate(WORK)
    counts = order in ("tests first", "report first")
    assert bool(f.state()["offer"]) == counts, f.state()["status"]
    assert not f.merged


async def test_final_tests_survive_a_new_task_for_the_same_findings(capped):
    """The tests of a base merge start before the deck has seen its commit and renewed the task."""
    f, s = capped, capped.service
    old = await final_report(f)
    s.final_jobs.return_value = [final_job(OTHER, time.time())]
    f.set(PR, head=OTHER)
    f.digests[PR, OTHER] = DIGEST
    row = await final_report(f, head=OTHER)
    assert row["generation"] != old["generation"] and row["offer"]
    # Other findings need a run of their own.
    f.stop(round=3, text="Another problem")
    await s.evaluate(WORK)
    row = await final_report(f, head=OTHER)
    assert row["source"] != old["source"] and not row["offer"]


@pytest.mark.parametrize("between", ["other findings", "one more review"])
async def test_final_tests_from_an_earlier_round_of_the_same_findings_do_not_count(capped, between):
    from agentdeck import final_review as fr

    f, s = capped, capped.service
    first = await final_report(f)
    job = final_job(HEAD, time.time())
    s.final_jobs.return_value = [job]
    await s.evaluate(WORK)
    assert f.state()["offer"]
    if between == "other findings":
        f.stop(round=3, text="Another problem")
    else:
        with s.final_pool.write() as c:
            revision = fr.read(c, WORK, PR)[0].revision
            fr.save(c, PR, HEAD, dict(revision=revision, work=WORK), "review_allow")
    await s.evaluate(WORK)
    f.stop(round=4)
    f.told.clear()
    row = await final_report(f)
    assert row["source"] == first["source"] and row["generation"] != first["generation"]
    assert not row["offer"] and any("still lacks" in text for _, _, text in f.told)
    # The queue agrees, so ``--if-needed`` starts a new run instead of naming the old one.
    assert fr.needs_fresh(f.db, WORK, PR.split("#")[0], job)
    s.final_jobs.return_value = [job, final_job(HEAD, time.time(), id="again")]
    await s.evaluate(WORK)
    assert f.state()["offer"]


@pytest.mark.parametrize("unclean", [False, True])
async def test_final_report_without_a_counting_run_tells_its_agent_once(capped, unclean):
    f, s = capped, capped.service
    await s.evaluate(WORK)
    if unclean:
        # A red run of edited files proves nothing about the commit, so it is not "failed".
        job = final_job(HEAD, time.time(), state="failed")
        dirty = dict(job["tested_workspace"], untracked_count=1, untracked_sha256="1" * 64)
        s.final_jobs.return_value = [dict(job, tested_workspace=dirty)]
    f.told.clear()
    row = await final_report(f, check=False)
    assert not f.told  # Its checklist is still to come.
    f.busy = True
    checked = dict(generation=row["generation"], head=HEAD, action="checked", report=row["report"])
    await s.final_action(WORK, PR, checked)
    assert not f.told  # Mid-turn it may be about to start them.
    f.busy = False
    # An evaluation for a pass announcement tells it too: that message has no call to test.
    for flag in (False, True):
        await s.evaluate(WORK, tell_untested=flag)
    [(_, _, text)] = f.told
    assert "still lacks a verification job on a clean checkout" in text
    assert "--if-needed" in text and HEAD[:12] in text
    # The owner decides after a final report: no merge by itself is promised.
    assert "merges" not in text and "GitHub checks" not in text
    assert "asked once every open pull request" in text


@pytest.mark.parametrize(
    ("ci", "job", "asks"),
    [
        ("old", None, ["GitHub", "job"]),
        ("old", "done", ["GitHub"]),
        ("old", "running", ["GitHub"]),
        ("old", "failed", []),
        ("new", None, ["job"]),
        ("pending", None, ["job"]),
        ("red", None, []),
    ],
)
async def test_final_message_names_only_the_missing_tests(capped, ci, job, asks):
    f, s = capped, capped.service
    f.policy = Policy(auto_release=False, checks_required=frozenset([PR.split("#")[0]]))
    await s.evaluate(WORK)
    since = first_task(f) + (-1 if ci == "old" else 0.0001)
    checks = ci if ci in ("pending", "red") else "green"
    f.set(PR, ci_since=since, ci_id="one", checks=checks)
    s.final_jobs.return_value = [final_job(HEAD, time.time(), state=job)] if job else []
    f.told.clear()
    await final_report(f)
    for _ in range(2):
        await s.evaluate(WORK)
    texts = [text for _, _, text in f.told if "still lacks" in text]
    assert len(texts) == bool(asks)
    for text in texts:
        assert ("Rerun its GitHub checks" in text) == ("GitHub" in asks)
        assert ("job submit" in text) == ("job" in asks)
    if ci == "old" and not job:
        # One kind arriving does not repeat the call for the other.
        f.set(PR, ci_since=since + 2)
        await s.evaluate(WORK)
        assert len([t for _, _, t in f.told if "still lacks" in t]) == 1


@pytest.mark.parametrize("first", ["missing", "failed", "red", "behind", "conflict", "unchecked"])
@pytest.mark.parametrize("swap", [False, True])
async def test_final_message_reaches_each_pull_request_of_a_work(capped, first, swap):
    """Whatever holds one pull request, the other one's missing tests are named at once."""
    f, s = capped, capped.service
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    f.digests[CHAT_PR, HEAD] = DIGEST
    f.stop(CHAT_PR, 1)
    f.stop(CHAT_PR, text="Fix the client")
    held, other = (CHAT_PR, PR) if swap else (PR, CHAT_PR)
    await s.evaluate(WORK)
    if first == "failed":
        s.final_jobs.return_value = [final_job(HEAD, time.time(), state="failed", ref=held)]
    f.busy = True
    await final_report(f, held, check=first != "unchecked")
    await final_report(f, other)
    change = dict(red=dict(checks="red"), behind=dict(behind_by=1))
    change["conflict"] = dict(mergeable="CONFLICTING")
    f.set(held, **change.get(first, {}))
    f.told.clear()
    f.busy = False
    for _ in range(2):
        await s.evaluate(WORK)
    texts = [text for _, _, text in f.told if "still lacks" in text]
    named = sorted(ref for ref in (PR, CHAT_PR) for text in texts if ref in text)
    assert named == sorted([PR, CHAT_PR] if first == "missing" else [other])
    # The same for a green one whose checklist is open (#5731).
    if first in ("red", "behind", "conflict"):
        s.final_jobs.return_value = [final_job(HEAD, time.time(), ref=other)]
        f.busy = True
        row = f.state(other)
        args = dict(generation=row["generation"], head=HEAD, report=row["report"])
        await s.final_action(WORK, other, dict(args, action="report", fixed=row["fixed"], open=[]))
        f.busy = False
        await s.evaluate(WORK)
        [text] = reminders(f)
        assert other in text


@pytest.mark.parametrize("state", ["running", "failed"])
async def test_final_run_under_way_or_red_is_not_called_missing(capped, state):
    f, s = capped, capped.service
    await s.evaluate(WORK)
    s.final_jobs.return_value = [final_job(HEAD, time.time(), state=state)]
    f.told.clear()
    row = await final_report(f)
    assert "Final tests" in row["status"] and not row["offer"]
    assert not any("still lacks" in text for _, _, text in f.told)


def reminders(f):
    return [text for _, _, text in f.told if "checklist is not confirmed" in text]


@pytest.mark.parametrize("tests", ["checks", "job", "review only"])
async def test_green_final_tests_with_an_open_checklist_tell_the_agent_once(capped, tests):
    f, s = capped, capped.service
    repo = frozenset([PR.split("#")[0]])
    if tests != "job":
        kind = "github_checks" if tests == "checks" else "review_only"
        f.policy = Policy(auto_release=False, **{kind: repo})
    await s.evaluate(WORK)
    f.set(PR, ci_since=first_task(f) + 0.0001, ci_id="one", checks="pending")
    if tests == "job":
        s.final_jobs.return_value = [final_job(HEAD, time.time(), state="running")]
    f.busy = True
    row = await final_report(f, check=False)
    f.busy = tests == "review only"  # It needs no tests, so only the turn holds its message.
    await s.evaluate(WORK)
    assert not reminders(f)
    f.set(PR, checks="green")
    if tests == "job":
        s.final_jobs.return_value = [final_job(HEAD, time.time())]
    f.busy = True
    await s.evaluate(WORK)
    assert not reminders(f)  # Mid-turn it may be about to confirm.
    f.busy = False
    ports = s.ports
    s.ports = replace(ports, tell=lambda *_: False)  # Not stored: the next look sends it.
    await s.evaluate(WORK)
    s.ports = ports
    for _ in range(2):
        await s.evaluate(WORK)
    [text] = reminders(f)
    assert PR in text and HEAD[:12] in text and "action=checked" in text
    assert "green" not in text  # A review-only repository ran no tests.
    assert not f.state()["offer"]
    # A revised report has a checklist of its own.
    args = dict(generation=row["generation"], head=HEAD)
    revised = dict(args, action="report", report=row["report"], fixed=row["fixed"], open=[])
    revised = await s.final_action(WORK, PR, revised)
    assert revised["report"] != row["report"] and len(reminders(f)) == 2
    await s.final_action(WORK, PR, dict(args, action="checked", report=revised["report"]))
    assert f.state()["offer"] and len(reminders(f)) == 2


@pytest.mark.parametrize(
    "hold", ["running", "failed", "missing", "red", "behind", "conflict", "draft", "diff", "unread"]
)
async def test_open_final_checklist_is_not_called_while_something_else_is_missing(capped, hold):
    f, s = capped, capped.service
    await s.evaluate(WORK)
    f.busy = True
    await final_report(f, check=False)
    state = hold if hold in ("running", "failed") else "done"
    s.final_jobs.return_value = [final_job(HEAD, time.time(), state=state)]
    if hold == "missing":
        s.final_jobs.return_value = []
    change = dict(red=dict(checks="red"), behind=dict(behind_by=1), draft=dict(draft=True))
    change["conflict"] = dict(mergeable="CONFLICTING")
    before = f.pulls[PR]
    f.set(PR, **change.get(hold, {}))
    digest = f.digests[PR, HEAD]
    if hold in ("diff", "unread"):
        f.digests[PR, HEAD] = "other" if hold == "diff" else ""
    f.busy = False
    for _ in range(2):
        await s.evaluate(WORK)
    assert not reminders(f)
    f.pulls[PR], f.digests[PR, HEAD] = before, digest
    s.final_jobs.return_value = [final_job(HEAD, time.time())]
    await s.evaluate(WORK)
    assert len(reminders(f)) == 1


@pytest.mark.parametrize("tests", ["checks", "job"])
@pytest.mark.parametrize(
    "sibling", ["draft", "no report", "draft with a report", "no final task", "draft, no stop"]
)
@pytest.mark.parametrize("swap", [False, True])
async def test_open_final_checklist_is_called_beside_an_unready_sibling(
    capped, monkeypatch, tests, sibling, swap
):
    """#5731 review: a sibling that ends the look early holds neither the message nor its wake."""
    f, s = capped, capped.service
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    f.digests[CHAT_PR, HEAD] = DIGEST
    held, other = (CHAT_PR, PR) if swap else (PR, CHAT_PR)
    f.stop(CHAT_PR, 1)
    f.stop(CHAT_PR, text="Fix the client")
    if tests == "checks":
        repos = frozenset(ref.split("#")[0] for ref in (PR, CHAT_PR))
        f.policy = Policy(auto_release=False, github_checks=repos)
    await s.evaluate(WORK)
    f.busy = True
    if sibling == "draft with a report":
        await final_report(f, held)
    await final_report(f, other, check=False)
    f.set(other, ci_id="one", ci_since=time.time(), checks="pending")
    running = [final_job(HEAD, time.time(), state="running", ref=other)]
    s.final_jobs.return_value = running if tests == "job" else []
    if sibling.startswith("draft"):
        f.set(held, draft=True)
    if sibling in ("no final task", "draft, no stop"):
        # One shared stop gives every open pull request a task today; a later rule may not.
        from agentdeck import final_review as fr

        prepare, decide = fr.prepare, s.review_decision
        monkeypatch.setattr(
            fr, "prepare", lambda p, w, at, *a: {} if at.ref == held else prepare(p, w, at, *a)
        )
        if sibling == "draft, no stop":
            free = replace(decide(WORK, held), count=0, pending=0)
            monkeypatch.setattr(
                s, "review_decision", lambda w, ref: free if ref == held else decide(w, ref)
            )
        stop = "ready" if sibling == "draft, no stop" else "Waiting for the owner"
        assert stop in await s.evaluate(WORK)
    reads = []
    ports, digest = s.ports, s.ports.digest

    async def counted(ref, head):
        reads.append(ref)
        return await digest(ref, head)

    s.ports = replace(ports, digest=counted)
    f.busy = False
    await s.on_tests(jobs=False)  # The turn that sent the report ends.
    assert not reminders(f) and other not in reads  # No read of the diff while tests run.
    if tests == "checks":
        assert s.store.works[WORK]["waiting_checks"]  # GitHub's rollup may lag its event.
        f.set(other, checks="green")
        await s.on_checks_done(WORK)
    else:
        s.final_jobs.return_value = [final_job(HEAD, time.time(), ref=other)]
        await s.on_tests(chats=False)
    [text] = reminders(f)
    assert other in text and reads.count(other) == 1
    entry = s.store.works[WORK]
    assert not any(entry.get(k) for k in ("waiting_turn", "waiting_tests", "waiting_checks"))
    await s.evaluate(WORK)
    assert len(reminders(f)) == 1 and reads.count(other) == 1


@pytest.mark.parametrize("report", ["open checklist", "no tests"])
@pytest.mark.parametrize("hold", ["spec-only", "labels unread", "ship"])
async def test_message_beside_an_unready_sibling_keeps_the_same_holds(capped, report, hold):
    f, s = capped, capped.service
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR, draft=True)
    f.policy = replace(f.policy, spec_only_label="spec-only")
    await s.evaluate(WORK)
    f.busy = True
    await final_report(f, check=report == "no tests")
    if report == "open checklist":
        s.final_jobs.return_value = [final_job(HEAD, time.time())]
    f.told.clear()
    if hold == "ship":
        s.ports.ship_running_head = lambda pull: HEAD
    else:
        f.labels = {"spec-only"} if hold == "spec-only" else None
    f.busy = False
    await s.evaluate(WORK)
    assert not f.told
    s.ports.ship_running_head, f.labels = lambda pull: "", set()
    for _ in range(2):
        await s.evaluate(WORK)
    [(_, _, text)] = f.told
    assert PR in text and ("still lacks" in text) == (report == "no tests")


async def test_final_task_says_the_checklist_does_not_wait_for_the_tests(capped):
    f, s = capped, capped.service
    await s.evaluate(WORK)
    task = dict(action="read", generation=f.state()["generation"])
    text = json.dumps(await s.final_action(WORK, PR, task))
    assert "tests may still be running" in text and "The deck waits for them itself" in text
    assert "once the tests are green and the checklist is confirmed" in text


async def final_report(f, ref=PR, head=HEAD, *, check=True, left=(1, 2, 4, 7), **more):
    s = f.service
    await s.evaluate(WORK)
    task = f.state(ref)
    args = dict(generation=task["generation"], head=head)
    # An agent that confirms its checklist does so in the turn that sent the report.
    before, f.busy = f.busy, f.busy or check
    report = await s.final_action(
        WORK,
        ref,
        dict(
            args,
            action="report",
            fixed=[dict(id=str(n), description="Small fix") for n in (3, 5, 6)],
            open=[
                dict(
                    id=str(n), description="Focus moves", reason="Needs redesign", risk="Lost input"
                )
                for n in left
            ],
            **more,
        ),
    )
    f.busy = before
    if check:
        await s.final_action(WORK, ref, dict(args, action="checked", report=report["report"]))
    return f.state(ref)


@pytest.mark.parametrize("managed", [True, False])
async def test_final_grant_replaces_only_its_task(capped, managed):
    from agentdeck import final_review as fr
    from agentdeck.review_pool import Pool

    f = capped
    s = f.service
    if managed:
        s.final_pool = Pool(f.db.path, "codex:test")
        s.final_pool.work_pulls = s.ports.pulls
    pool = s.final_pool
    await s.evaluate(WORK)
    before = f.state()
    assert len(f.told) == 1
    grant = dict(action="grant", generation=before["generation"])
    # No longer offered (#5670); one allowed before is still carried through.
    assert "error" in await s.final_action(WORK, PR, grant, owner=True)
    with pool.write() as c:
        revision = fr.read(c, WORK, PR)[0].revision
        fr.save(c, PR, HEAD, dict(revision=revision, work=WORK), "review_allow")
    late = f"Review of {PR} at {HEAD}: spent"
    assert not await s.stale_findings(WORK, late, "", "spent")
    assert await s.on_findings(WORK, "spent", late, "")
    assert not any(e.data.get("full_text") == late for e in s._history(PR))
    await s.evaluate(WORK)
    assert len(f.told) == 2
    assert "error" in await s.final_action(WORK, PR, dict(grant, action="read"))
    assert "error" in await s.final_action(
        WORK, PR, dict(grant, action="report", head=HEAD, fixed=[], open=[])
    )
    with pool.write() as c:
        assert pool.blocked(c, PR, WORK, starting=True, head=HEAD)
    task = f.state()
    ack = dict(action="acknowledge", generation=task["generation"], head=HEAD)
    assert "error" not in await s.final_action(WORK, PR, ack)
    with pool.write() as c:
        generation = "grant-" + task["generation"]
        assert pool.blocked(c, PR, WORK, starting=True, head=HEAD)
        assert not pool.blocked(c, PR, WORK, starting=True, head=HEAD, generation=generation)
        assert pool.blocked(c, PR, WORK, starting=True, head=OTHER)
        assert pool.blocked(c, PR, WORK)
    if managed:
        pool.activate()
        choice = {"route": "package"}

        def prepare(again):
            token = pool.request(PR, HEAD, again, dict(work=WORK, since=301, seq=0))["token"]
            pool.checkout(token, "/work", "/root")
            pool.bind(token, choice, "prompt")
            pool.reserve(token, choice, "/work", "prompt")
            return token

        old = prepare("older")
        assert not pool.dispatch(old, choice)
        assert pool.settle(old, False, "obsolete", expected="prepared")
        token = prepare(generation)
        assert pool.dispatch(token, choice)
        assert not pool.dispatch(token, choice)
        assert pool.settle(token, False, "test")
    else:
        assert not pool.reserve_direct(WORK, PR, HEAD, "older", 300)
        token = pool.reserve_direct(WORK, PR, HEAD, generation, 300)
        assert token and not pool.reserve_direct(WORK, PR, HEAD, generation, 301)
        pool.settle_direct(PR, token)
    f.stop(round=3)
    await s.evaluate(WORK)
    await s.evaluate(WORK)
    assert len(f.told) == 3 and not f.merged
    assert f.state()["request"] == PR + "3"
    f.db.drop_review_events(PR)
    assert not pool.reserve_direct(WORK, PR, HEAD, generation, 400)


@pytest.mark.parametrize("auto", [False, True])
async def test_final_late_evidence_revokes_consent(capped, auto):
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    f.policy = Policy(auto_release=auto, review_only=frozenset([PR.split("#")[0]]))
    f.set(PR, head=OTHER)
    f.digests[PR, OTHER] = "e" * 64
    report = await final_report(f, head=OTHER)
    assert report["offer"]
    assert fr.decide(s.final_pool, WORK, PR, report["generation"], report["offer"], "approve")
    approval = fr.Approval(report["offer"], report["members"], None)
    for count, risk in enumerate(("lost edit", "lost draft"), 2):
        text = f"Review of {PR} at {HEAD[:12]}: " + ("x line\n" * 10001) + risk
        for _ in range(2):
            assert not await s.stale_findings(WORK, text, "", "direct")
            assert await s.on_findings(WORK, "direct", text, "")
            assert not s.final_pool.claim_merge(PR, OTHER, "", approval, False, WORK, [PR])
            await s.evaluate(WORK)
        assert len(f.told) == count and not f.merged
        state = f.state()
        assert not state.get("report")
        task = await s.final_action(WORK, PR, dict(action="read", generation=state["generation"]))
        assert task["findings"][-1].endswith(risk)


async def test_final_sibling_proof_replacement(capped):
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    q = CHAT_PR
    f.pulls[q] = replace(f.pulls[PR], ref=q, ci_id="first")
    f.digests[q, HEAD] = DIGEST
    f.db.append_review_event(q, HEAD, "pass", "pass-q", 202, dict(digest=DIGEST))
    f.policy = Policy(
        auto_release=False,
        review_only={f.pulls[PR].repository},
        github_checks={f.pulls[q].repository},
    )
    # Recheck the proof on an earlier multi-pull offer even though new
    # multi-pull Works now use the shared review path.
    pull = f.pulls[q]
    proof, reason = await fr.proof(s, WORK, f.policy, pull)
    assert proof and not reason
    member = dict(head=HEAD, base=pull.base, state="OPEN", proof=proof)
    original = fr.Approval("prior", {q: member}, None)
    assert await fr.proofs_current(s, WORK, f.policy, original)
    f.set(q, ci_id="second")
    assert not await fr.proofs_current(s, WORK, f.policy, original)
    assert not f.merged


@pytest.fixture
async def proposal(capped, tmp_path):
    import hashlib
    from unittest.mock import AsyncMock, Mock

    from agentdeck import design_review as dr
    from agentdeck.work_router import PendingActions, WorkRouterService

    f = capped
    s = f.service
    row = await final_report(f, check=False)
    router = WorkRouterService.__new__(WorkRouterService)
    router._owner_of_pull = s.final_router._owner_of_pull
    router._paperwork = s.final_router._paperwork
    router._evidence = AsyncMock(return_value=[])
    router._design_locks = {}
    router.pending = PendingActions(tmp_path / "pending.json")
    router.managed_reviews = False
    router.review_pool = s.final_pool
    s.final_router = router
    url = "https://github.com/eerovil/agentdeck/issues/7#issuecomment-42"
    body = "**Design:** possible fix for 1.\nÖ\n"
    comments = [dict(url=url, body=body)]
    design = dr.DesignRound(
        AsyncMock(), dr.Verdicts(tmp_path / "verdicts"), read=AsyncMock(return_value=comments)
    )
    router._design = design
    issue = WORK.split(":")[1]
    lock = router.final_design_lock(issue)
    design.reviewing = Mock(side_effect=lambda *_: False)
    item = dict(id="1", sha256=hashlib.sha256(body.encode()).hexdigest())
    post = dict(
        generation=row["generation"],
        head=HEAD,
        action="checked",
        report=row["report"],
        unimplemented={url: item},
    )
    yield SimpleNamespace(
        f=f,
        s=s,
        router=router,
        row=row,
        design=design,
        issue=issue,
        comments=comments,
        url=url,
        item=item,
        post=post,
        lock=lock,
    )
    design._start.assert_not_called()


async def test_final_proposal_decision(proposal):
    p = proposal
    f, s = p.f, p.s
    f.policy = Policy(auto_release=True, github_checks=frozenset([PR.split("#")[0]]))
    task = await s.final_action(WORK, PR, dict(p.post, action="read"))
    assert "sha256sum" in task["instructions"]
    assert (await s.final_action(WORK, PR, p.post))["checked"]
    assert not f.state()["offer"]
    f.set(PR, ci_since=p.row["after"] + 1, ci_id="green")
    await s.evaluate(WORK)
    offer = f.state()["offer"]
    assert offer and not f.merged
    assert (await s.final_action(WORK, PR, p.post))["checked"]
    await s.evaluate(WORK)
    assert f.state()["offer"] == offer and not f.merged
    assert f.state()["open"][0] == dict(
        id="1", description="Focus moves", reason="Needs redesign", risk="Lost input"
    )
    decision = dict(action="decline", offer=offer, generation=p.row["generation"])
    assert await s.final_action(WORK, PR, decision, owner=True) == {"ok": True}
    assert f.state()["status"] == "Held by owner" and not f.merged


@pytest.mark.parametrize("mapped", [True, False])
@pytest.mark.parametrize("missing", [None, "_evidence", "_paperwork", "_design"])
async def test_final_evidence_failure_blocks_even_with_fresh_checks(proposal, mapped, missing):
    p = proposal
    f, s = p.f, p.s
    if not mapped:
        p.post.pop("unimplemented")
        p.comments.clear()
    f.policy = Policy(auto_release=True, github_checks=frozenset([PR.split("#")[0]]))
    f.set(PR, ci_since=p.row["after"] + 1, ci_id="green")
    if missing:
        checker = getattr(p.router, missing)
        setattr(p.router, missing, None)
    else:
        p.router._evidence.side_effect = OSError("git is down")
    result = await s.final_action(WORK, PR, p.post)
    assert (missing or "_evidence")[1:] in result["error"].lower()
    await s.evaluate(WORK)
    assert not f.state()["checked"] and not f.state()["offer"] and not f.merged
    if missing:
        owner = ("chat", p.issue)
        if missing == "_evidence":
            assert not await p.router._evidence_gaps(owner, PR, HEAD)
        elif missing == "_paperwork":
            assert not await p.router._paperwork_gaps("eerovil/agentdeck", 9, p.issue)
        else:
            assert not await p.router._design_gap(owner, PR)
        setattr(p.router, missing, checker)
    else:
        p.router._evidence.assert_awaited_once_with(PR, HEAD, p.issue, final=True)
        p.router._paperwork.assert_awaited_once_with(
            "eerovil/agentdeck", 9, p.issue, first=True, final=True
        )
        p.router._evidence.side_effect = None
    assert (await s.final_action(WORK, PR, p.post))["checked"]
    assert f.state()["offer"] and not f.merged


async def test_final_proposal_scope(proposal):
    p = proposal
    ordinary = {k: v for k, v in p.post.items() if k != "unimplemented"}
    error = await p.s.final_action(WORK, PR, ordinary)
    assert "sha256sum" in error["error"] and "/design-review" not in error["error"]
    earlier = dict(url=p.url[:-2] + "41", body="**Design:** implemented")
    p.comments.insert(0, earlier)
    assert "error" in await p.s.final_action(WORK, PR, p.post)
    assert not p.f.state()["checked"]
    earlier["body"] += "\nNot for: " + PR
    assert (await p.s.final_action(WORK, PR, p.post))["checked"]
    assert await p.design.missing(p.issue, pull=PR)
    assert await p.design.missing(p.issue, pull="o/r#2")
    earlier["body"] = "**Design (withdrawn)**"
    assert (await p.s.final_action(WORK, PR, p.post))["checked"]
    p.design.verdicts.record(p.issue, "42", "pass")
    assert (await p.s.final_action(WORK, PR, ordinary))["checked"]


@pytest.mark.parametrize(
    "case",
    [
        "fixed",
        "unknown",
        "bad_hash",
        "edited",
        "missing",
        "malformed",
        "unread",
        "disabled",
        "walkthrough",
        "stale",
        "push",
        "large",
        "queue",
        "ledger",
        "broken",
        "reply",
        "managed",
    ],
)
async def test_final_proposal_holds(proposal, case):
    from agentdeck import review_pool

    p = proposal
    f, s = p.f, p.s
    if case == "fixed":
        p.item["id"] = "3"
    elif case == "unknown":
        p.item["id"] = "99"
    elif case == "bad_hash":
        del p.item["sha256"]
    elif case == "edited":
        p.comments[0]["body"] += "Implemented too"
    elif case == "missing":
        p.comments.clear()
    elif case == "malformed":
        p.comments.insert(0, dict(url=p.url[:-2] + "41"))
    elif case == "unread":
        p.design._read.return_value = None
    elif case == "disabled":
        p.router._design = None
    elif case == "walkthrough":
        p.router._paperwork.return_value = ["Missing walkthrough"]
    elif case == "stale":
        assert (await s.final_action(WORK, PR, p.post))["checked"]
        revised = dict(p.post, action="report", fixed=[], open=p.row["open"])
        assert (await s.final_action(WORK, PR, revised))["report"] != p.row["report"]
    elif case in ("push", "large", "queue"):

        async def changed(issue):
            async with p.lock:
                if case == "queue":
                    p.router.pending.put("design:" + issue, {}, 1)
                else:
                    f.set(PR, head=OTHER)
            return p.comments

        p.design._read.side_effect = changed
        if case == "large":
            # Use the same head-only fallback before and after the push.
            digest = head_digest(PR.split("#")[0], 9, HEAD)
            f.digests[PR, HEAD] = digest
            revised = dict(p.post, action="report", fixed=p.row["fixed"], open=p.row["open"])
            p.post["report"] = (await s.final_action(WORK, PR, revised))["report"]
    elif case == "ledger":
        p.design.reviewing.side_effect = lambda issue, number: p.lock.locked() and not number
    elif case == "broken":
        p.router.pending.path.write_text("invalid")
    elif case == "reply":
        p.design.verdicts.bind(p.issue, "42", "sender", "action", "reply")
    elif case == "managed":
        p.router.managed_reviews = True
        with s.final_pool.write() as c:
            c.executescript(review_pool.SCHEMA)
            c.execute(
                "INSERT INTO review_attempt(token,target,head,status,started) "
                "VALUES ('t',?,'comment-42','running',1)",
                ("design:" + p.issue,),
            )
    assert "error" in await s.final_action(WORK, PR, p.post)
    assert not f.state()["checked"] and not f.state()["offer"] and not f.merged
    if case == "reply":
        p.design.verdicts.record(p.issue, "42", "pass")
        assert (await s.final_action(WORK, PR, p.post))["checked"]


async def test_final_ci_decline(capped):
    f = capped
    s = f.service
    f.policy = Policy(auto_release=False, github_checks=frozenset([PR.split("#")[0]]))
    await s.evaluate(WORK)
    f.set(PR, ci_since=first_task(f) - 1, ci_id="old")
    f.told.clear()
    row = await final_report(f)
    assert not row["offer"]
    await s.evaluate(WORK)
    assert [t for _, _, t in f.told if "Rerun its GitHub checks" in t and "job submit" not in t]
    # The push starts them, before the report (#5724).
    f.set(PR, ci_since=first_task(f) + 0.0001, ci_id="one")
    assert f.pulls[PR].ci_since < row["after"]
    f.set(PR, checks="pending")
    await s.evaluate(WORK)
    assert "pending" in f.state()["status"] and len(f.told) == 1
    f.set(PR, checks="green")
    await s.evaluate(WORK)
    stale = f.state()["offer"]
    assert stale
    f.set(PR, checks="red")
    await s.evaluate(WORK)
    assert "red" in f.state()["status"]
    f.set(PR, checks="green", ci_id="two")
    await s.evaluate(WORK)
    offer = f.state()["offer"]
    assert offer and offer != stale
    args = dict(action="approve", generation=row["generation"], offer=stale)
    assert "error" in await s.final_action(WORK, PR, args, owner=True)
    args.update(action="decline", offer=offer)
    assert await s.final_action(WORK, PR, args, owner=True) == {"ok": True}
    await s.evaluate(WORK)
    held = f.state()
    assert held["decision"] == "decline" and not f.merged
    assert held["status"] == "Held by owner" and held["offer"] not in ("", offer)
    await s.evaluate(WORK)
    assert f.state() == held  # One fresh offer, not one a look.
    assert "error" in await s.final_action(WORK, PR, dict(args, action="approve"), owner=True)
    args["offer"] = held["offer"]
    assert "error" in await s.final_action(WORK, PR, args, owner=True)
    # New proof keeps the hold; a red test hides its offer.
    f.set(PR, checks="red")
    await s.evaluate(WORK)
    assert f.state()["decision"] == "decline" and not f.state()["offer"]
    f.set(PR, checks="green", ci_id="three")
    await s.evaluate(WORK)
    args.update(action="approve", offer=f.state()["offer"])
    assert await s.final_action(WORK, PR, args, owner=True) == {"ok": True}
    assert f.merge_heads == [HEAD]


def shipping(f):
    """The ship record the release reads, as production wires it."""
    f.policy = Policy(auto_release=False, review_only=frozenset(r.split("#")[0] for r in f.pulls))
    f.service.ports.shipped_findings = lambda work: [
        (r.pull, r.fix) for r in f.db.shipped_by_work(work.removeprefix("github_issue:"))
    ]
    return lambda: [(r.pull, r.head) for r in f.db.shipped_by_work(WORK.split(":")[1])]


@pytest.mark.parametrize("action", ["approve", "ship"])
async def test_final_choice_settles_what_the_work_still_owes(capped, action):
    """#5670: both merge the tested commit; only Ship now, fix later keeps the issue open."""
    f = capped
    s = f.service
    # What GitHub says of every pull request where a rule limits who updates the base.
    f.set(PR, merge_state="BLOCKED", behind_by=0)
    shipped = shipping(f)
    f.service.ports.asking = lambda work_id: True  # a question box open holds no press (#5683)
    row = await final_report(f)
    args = dict(action=action, generation=row["generation"], offer=row["offer"])
    assert "error" in await s.final_action(WORK, PR, dict(args, offer="old"), owner=True)
    assert await s.final_action(WORK, PR, args, owner=True) == {"ok": True}
    assert f.merge_heads == [HEAD]
    assert "error" in await s.final_action(WORK, PR, args, owner=True)
    await s.evaluate(WORK)
    assert f.merge_heads == [HEAD]
    [check] = live_checks(f)
    assert (f"But {PR} shipped with Ship now" in check) == (action == "ship")
    assert shipped() == ([(PR, HEAD)] if action == "ship" else [])


@pytest.mark.parametrize("then", ["ship", "approve", "decline"])
async def test_ship_intent_counts_only_for_the_newest_decision_and_its_head(capped, then):
    """#5670: an intent counts for nothing before its head merged, and a newer decision
    replaces it."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    shipped = shipping(f)
    row = await final_report(f)
    pool = s.final_pool
    # A Ship now press cut off earlier at this very commit does not swallow the new one.
    assert f.db.claim_shipped(PR, HEAD, 1, WORK.split(":")[1])
    assert fr.decide(pool, WORK, PR, row["generation"], row["offer"], "ship")
    assert not shipped() and f.db.shipped(PR, HEAD) is None
    # New proof withdraws the consent, so the owner is asked again.
    states, members = {PR: f.state()}, dict(row["members"])
    members[PR] = dict(members[PR], proof="newer")
    assert not fr.publish(pool, WORK, states, members, "")
    again = f.state()
    assert again["decision"] == "" and again["offer"] != row["offer"]
    assert fr.decide(pool, WORK, PR, again["generation"], again["offer"], then)
    assert fr.confirm_shipped(pool, WORK, PR, "") == (then != "ship")
    assert not shipped()
    assert fr.confirm_shipped(pool, WORK, PR, OTHER) and not shipped()
    assert fr.confirm_shipped(pool, WORK, PR, HEAD.upper())
    assert shipped() == ([(PR, HEAD)] if then == "ship" else [])


async def test_ship_needs_an_open_finding(capped):
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    shipping(f)
    await s.evaluate(WORK)
    args = dict(generation=f.state()["generation"], head=HEAD)
    report = dict(args, action="report", fixed=[dict(id="1", description="Small fix")], open=[])
    digest = (await s.final_action(WORK, PR, report))["report"]
    await s.final_action(WORK, PR, dict(args, action="checked", report=digest))
    row = f.state()
    assert row["offer"], row["status"]
    for wrong in ("ship", "grant", "other"):
        assert not fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], wrong)
    assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")


async def test_a_hand_merge_of_the_shipped_commit_keeps_the_fixes(capped):
    """#5670: whoever merges it, the live check names what the owner left for later; an
    unread ship record says so instead of letting the issue close."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    shipped = shipping(f)
    row = await final_report(f)
    assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "ship")
    assert not s._confirm_shipped(WORK, PR, "")
    f.set(PR, state="MERGED")
    await s.evaluate(WORK)
    assert shipped() == [(PR, HEAD)] and not f.merge_heads
    with s.final_pool.write() as c:
        c.execute("ALTER TABLE shipped_heads RENAME TO gone")
    assert not s._confirm_shipped(WORK, PR, HEAD)


@pytest.mark.parametrize("stop", ["escalated", "incomplete", "final", "unknown"])
async def test_an_older_stop_is_accepted_only_at_its_head(capped, stop):
    """#5670: a stop that can get no final decision keeps Ship now; any other is refused."""
    f = capped
    s = f.service
    if stop == "escalated":
        f.db.append_review_event(PR, HEAD, "escalated", "esc", 206, dict(request=PR + "2"))
    elif stop == "incomplete":
        from agentdeck import review_history as rh

        data = dict(request=PR + "2", text=rh.clip_findings("abc" * 25000))
        f.db.append_review_event(PR, HEAD, "findings", "cut", 205, data)
        await s.evaluate(WORK)
        assert f.state()["incomplete"]
    elif stop == "unknown":
        f.db.drop_review_events(PR)
        with f.db._lock, f.db._conn:
            f.db._conn.execute("DELETE FROM review_limit_archive")
        f.db.restore_review_limit(PR)
    else:
        await s.evaluate(WORK)
    older = stop == "escalated"
    assert s.older_stop(WORK, PR) == s.older_stop(WORK, PR, HEAD) == older
    assert not s.older_stop(WORK, PR, OTHER)
    f.set(PR, head=OTHER)
    assert "final review decision" in await s.owner_accepted(WORK, PR, OTHER, "take it")
    f.set(PR, head=HEAD)
    answer = await s.owner_accepted(WORK, PR, HEAD, "take it")
    assert verdict_settled(answer) == older, answer
    assert s.review_decision(WORK, PR).stopped != older


@pytest.mark.parametrize("change", ["stop", "final", "allowed"])
async def test_an_acceptance_is_checked_again_in_its_own_write(capped, change):
    """#5670: what arrives while the pull request is read decides, not the acceptance."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    f.db.append_review_event(PR, HEAD, "escalated", "esc", 206, dict(request=PR + "2"))
    limit = s.review_decision(WORK, PR)
    assert s.older_stop(WORK, PR, HEAD)
    read = s.ports.digest

    async def digest(ref, head):
        if change == "stop":
            f.stop(round=3)
        else:
            with s.final_pool.write() as c:
                data = dict(revision=limit.revision, work=WORK, request=limit.request)
                fr.save(c, PR, HEAD, data, "review_allow" if change == "allowed" else fr.STATE)
        return await read(ref, head)

    s.ports = replace(s.ports, digest=digest)
    assert "final review decision" in await s.owner_accepted(WORK, PR, HEAD, "take it")
    assert not [e for e in f.db.review_events(PR) if e.kind == "accepted"]


@pytest.mark.parametrize("head", [HEAD, OTHER])
async def test_a_stop_from_before_final_reviews_gets_its_final_task(capped, head):
    """#5678: its answers carry no request id, and its pull request may have moved since."""
    from agentdeck import final_review as fr
    from agentdeck import review_history as rh

    f = capped
    s = f.service
    full = "Fix the draft. " + "abc" * 25000
    for at, text in ((210, "Fix the menu"), (211, rh.clip_findings(full))):
        data = dict(text=text, full_text=full) if at == 211 else dict(text=text)
        f.db.append_review_event(PR, HEAD, "findings", f"late{at}", at, data)
    with s.final_pool.write() as c:
        c.execute("UPDATE review_events SET data=json_remove(data,'$.request')")
        limit, _, events = fr.read(c, WORK, PR)
        # Every answer of the round, each whole: not only the last one (#5678).
        assert limit.stopped
        assert fr.source(events, limit) == ["Fix focus", "Fix the menu", full]
    f.set(PR, head=head)
    f.digests[PR, head] = DIGEST
    shipping(f)
    await s.look_at_reviewed()
    assert len(f.told) == 1 and PR.replace("#", "%23") in f.told[0][2]
    row = await final_report(f, head=head)
    assert len(f.told) == 1
    args = dict(action="approve", generation=row["generation"], offer=row["offer"])
    assert await s.final_action(WORK, PR, args, owner=True) == {"ok": True}
    assert f.merge_heads == [head]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        (dict(mergeable="CONFLICTING"), "conflicts with its base"),
        (dict(merge_state="DIRTY"), "conflicts with its base"),
        (dict(mergeable="UNKNOWN"), "needs a current, mergeable branch"),
        (dict(behind_by=1), "needs a current, mergeable branch"),
        (dict(behind_by=None), "needs a current, mergeable branch"),
        (dict(checks="red"), "checks are red"),
        (dict(draft=True), ""),
        ("cut", "Full review text unavailable"),
    ],
)
async def test_blocked_hides_no_real_reason_to_hold_the_choice(capped, change, status):
    """#5678: ``BLOCKED`` alone holds no choice back; what else is wrong still does."""
    from agentdeck import review_history as rh

    f = capped
    s = f.service
    f.set(PR, merge_state="BLOCKED", behind_by=0)
    shipping(f)
    if change == "cut":
        text = rh.clip_findings("abc" * 25000)
        f.db.append_review_event(PR, HEAD, "findings", "cut", 210, dict(text=text))
        with s.final_pool.write() as c:
            c.execute("UPDATE review_events SET data=json_remove(data,'$.request')")
        await s.evaluate(WORK)
        assert f.state()["incomplete"] and not f.told
    else:
        assert (await final_report(f))["offer"]
        f.set(PR, **change)
        await s.evaluate(WORK)
    row = f.state()
    if change != dict(draft=True):  # The page itself shows no choice on a draft.
        assert not row.get("offer") and status in row["status"], row["status"]
    assert not f.merged


@pytest.mark.parametrize("archived", [True, False, "only"])
async def test_a_restart_recovers_a_new_stop_once(capped, archived):
    f = capped
    s = f.service
    if archived:
        f.db.drop_review_events(PR)
        f.db.restore_review_limit(PR)
    if archived != "only":
        f.stop(round=3)
    await s.look_at_reviewed()
    await s.look_at_reviewed()
    assert len(f.told) == 1 and PR.replace("#", "%23") in f.told[0][2]
    assert f.state()["request"] == PR + ("2" if archived == "only" else "3")


def test_existing_final_claim_survives_upgrade():
    import sqlite3

    from agentdeck.db_migrations import apply_ordered_migrations

    c = sqlite3.connect(":memory:")
    c.execute("""CREATE TABLE final_claim (
        work TEXT, pull TEXT, offer TEXT, members TEXT, started REAL,
        PRIMARY KEY(work,pull,offer))""")
    c.execute("INSERT INTO final_claim VALUES('w','p','o','{}',1)")
    apply_ordered_migrations(c)
    apply_ordered_migrations(c)
    c.execute("INSERT OR IGNORE INTO final_claim VALUES('w','p','o','{}',2,'retry')")
    c.execute("INSERT INTO final_claim VALUES('w','q','o','{}',3,'new')")
    assert c.execute("SELECT pull, action FROM final_claim ORDER BY pull").fetchall() == [
        ("p", None),
        ("q", "new"),
    ]
    c.close()


async def test_final_single_approval_cannot_cross_into_shared_review(capped):
    from agentdeck import final_review as fr
    from agentdeck import work_review

    f = capped
    s = f.service
    f.policy = Policy(auto_release=False, review_only=frozenset([PR.split("#")[0]]))
    row = await final_report(f)
    assert row["offer"]
    with s.final_pool.write() as c:
        expected = work_review.Members(*work_review.membership(c, WORK))
    approval = fr.Approval(row["offer"], row["members"], None)
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    f.stop(CHAT_PR, 1)
    f.stop(CHAT_PR)
    assert not fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "grant")
    assert not fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    assert not s.final_pool.claim_merge(PR, HEAD, "", approval, False, WORK, expected)
    await s.evaluate(WORK)
    # The two stops are one now: new reports for both, and nothing of the old approval.
    assert f.state()["generation"] != row["generation"] and f.state(CHAT_PR)
    assert not f.state().get("report") and not f.merged
    assert not fr.partial(s.final_pool, WORK, f.pulls)


async def joint(f, **report):
    """Two pull requests stopped by one review, each with its final report checked."""
    s = f.service
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    f.digests[CHAT_PR, HEAD] = DIGEST
    f.stop(CHAT_PR, 1)
    f.stop(CHAT_PR, text="Fix the client")
    shipped = shipping(f)
    await final_report(f, **report)
    assert not f.state()["offer"]
    args = dict(generation=f.state(CHAT_PR)["generation"], head=HEAD)
    empty = dict(args, action="report", fixed=[], open=[], complete=bool(report))
    f.busy = True  # One turn sends the report and confirms its checklist.
    report = await s.final_action(WORK, CHAT_PR, empty)
    f.busy = False
    await s.final_action(WORK, CHAT_PR, dict(args, action="checked", report=report["report"]))
    row = f.state()
    assert row["offer"] and row["offer"] == f.state(CHAT_PR)["offer"], row["status"]
    return row, shipped


ALL_FIXED = dict(left=(), complete=True)


def alone(auto, **changes):
    """The project's own rule, with the review alone as proof."""
    return Policy(auto_release=auto, review_only=frozenset([PR.split("#")[0]]), **changes)


@pytest.mark.parametrize("auto", [True, False])
@pytest.mark.parametrize("case", ["fixed", "open", "unconfirmed", "red"])
async def test_a_final_report_with_all_fixed_follows_the_projects_release_rule(capped, auto, case):
    """#5738: like a passed review. Anything open, or a report that does not say it covers every
    finding (also each one from before this rule), is still the owner's to decide."""
    from agentdeck import final_review as fr

    f, s = capped, capped.service
    f.policy = alone(auto)
    if case == "red":
        f.set(PR, checks="red")
    report = {"open": {"complete": True}, "unconfirmed": {"left": ()}}.get(case, ALL_FIXED)
    row = await final_report(f, **report)
    if case == "red":
        assert "red" in row["status"] and not row["offer"] and not f.merged
        return
    assert fr.clear([row]) == (case == "fixed" and not auto)
    if case == "fixed" and auto:
        assert f.merge_heads == [HEAD] and row["by"] == fr.DECK
        assert row["status"] == "All findings fixed, merging"
    else:
        assert not f.merged and await s.evaluate(WORK) == fr.WAITING
        approve = dict(generation=row["generation"], offer=row["offer"], action="approve")
        assert await s.final_action(WORK, PR, approve, owner=True) == {"ok": True}
        assert "error" in await s.final_action(WORK, PR, approve, owner=True)
    await s.evaluate(WORK)
    assert f.merge_heads == [HEAD]


async def test_a_press_from_before_the_final_report_does_not_merge_it(capped):
    """#5738: that press was for what stood then, not for the fixes nobody reviewed."""
    from agentdeck import final_review as fr

    f, s = capped, capped.service
    f.policy = alone(False)
    await s.request_merge(WORK)
    row = await final_report(f, **ALL_FIXED)
    assert await s.evaluate(WORK) == fr.WAITING
    assert fr.clear([row]) and not f.merged


@pytest.mark.parametrize("auto", [True, False])
async def test_one_decision_covers_every_pull_request_all_fixed(capped, auto):
    from agentdeck import final_review as fr

    f, s = capped, capped.service
    f.policy = alone(False, auto_release_repos=frozenset())
    row, _ = await joint(f, **ALL_FIXED)
    assert fr.clear([row, f.state(CHAT_PR)]) and not f.merged
    if auto:
        f.policy = replace(f.policy, auto_release=True)
        await s.evaluate(WORK)
        await s.evaluate(WORK)
        assert sorted(ref for ref, _ in f.merged) == sorted([PR, CHAT_PR])
    # An open finding on one of them keeps the choice for both.
    assert not fr.clear([row, dict(f.state(CHAT_PR), open=[1], decision="", offer=row["offer"])])


@pytest.mark.parametrize("then", ["new commit", "corrected report"])
async def test_the_owners_hold_outlives_the_agents_next_report(capped, then):
    """#5738: only the owner ends it, though the project merges on its own and all is fixed."""
    from agentdeck import final_review as fr

    f, s = capped, capped.service
    f.policy = alone(True)
    row = await final_report(f)
    decline = dict(generation=row["generation"], offer=row["offer"], action="decline")
    assert await s.final_action(WORK, PR, decline, owner=True) == {"ok": True}
    head, more = HEAD, dict(report=row["report"])
    if then == "new commit":
        head, more = OTHER, {}
        f.set(PR, head=OTHER)
        f.digests[PR, OTHER] = "e" * 64
    row = await final_report(f, head=head, **ALL_FIXED, **more)
    await s.evaluate(WORK)
    row = f.state()
    assert row["report"] and not row["open"] and row["offer"] and row["status"] == fr.HELD
    assert not fr.clear([row]) and not f.merged
    approve = dict(generation=row["generation"], offer=row["offer"], action="approve")
    assert await s.final_action(WORK, PR, approve, owner=True) == {"ok": True}
    assert f.merge_heads == [head]


@pytest.mark.parametrize("by", ["deck", ""])
async def test_the_decks_own_approval_ends_with_the_rule_that_gave_it(capped, by):
    """#5738: approved, then stopped before the merge; on the next look a press is needed."""
    from agentdeck import final_review as fr

    f, s = capped, capped.service
    f.policy = alone(False)
    row = await final_report(f, **ALL_FIXED)
    if by:
        assert fr.release(s.final_pool, WORK, {PR: row})
    else:
        assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    assert f.state()["decision"] == "approve"
    answer = await s.evaluate(WORK)
    if not by:
        assert f.merge_heads == [HEAD]  # the owner's press stands
        return
    assert answer == fr.WAITING and not f.merged
    new = f.state()
    assert fr.clear([new]) and new["offer"] != row["offer"]
    with s.final_pool.write() as c:
        assert not c.execute("SELECT 1 FROM final_claim").fetchone()
    # The rule back, it merges again by itself; a press on the old offer does nothing.
    old = dict(generation=row["generation"], offer=row["offer"], action="approve")
    assert "error" in await s.final_action(WORK, PR, old, owner=True)
    f.policy = alone(True)
    await s.evaluate(WORK)
    assert f.merge_heads == [HEAD]


async def test_a_merge_sent_with_no_clear_answer_is_not_sent_again(capped):
    """The claim each write takes is refused the second time, so the write is never made."""
    from agentdeck.work_release import _claim

    f, s = capped, capped.service
    claims = []

    async def merge(ref, method, head, *, guard):
        facts = dict(sha=head, base="", draft=False, open="open")
        claims.append(bool(await _claim(guard, ref, head, facts)))
        return FAILED, "HTTP 502" if claims[-1] else "awaiting merge confirmation"

    s.ports = replace(s.ports, merge=merge)
    f.policy = alone(True)
    await final_report(f, **ALL_FIXED)
    await s.evaluate(WORK)
    await s.evaluate(WORK)
    # Nor under a new offer: the project stops merging by itself, then the owner presses.
    first, f.policy = f.state()["offer"], alone(False)
    await s.evaluate(WORK)
    row = f.state()
    assert row["offer"] and row["offer"] != first
    press = dict(generation=row["generation"], offer=row["offer"], action="approve")
    tried = len(claims)
    assert await s.final_action(WORK, PR, press, owner=True) == {"ok": True}
    assert len(claims) > tried
    f.policy = alone(True)
    await s.evaluate(WORK)
    assert claims[0] and not any(claims[1:])


@pytest.mark.parametrize("epic", ["", "unreadable"])
async def test_an_epic_part_with_all_findings_fixed_needs_no_press(capped, epic):
    """#5738: the final approval stands in for the pass a part needs (#5260), while its epic
    can be read."""
    from agentdeck import final_review as fr

    f, s = capped, capped.service

    async def merge(ref, method, head, *, guard, part=""):
        from agentdeck.work_release import _claim

        facts = dict(sha=head, base=part, draft=False, open="open")
        assert await _claim(guard, ref, head, facts)
        return await f.merge(ref, method, head, part=part)

    s.ports = replace(s.ports, merge=merge)
    _part(f)
    f.policy = replace(PART_POLICY, review_only=frozenset([PR.split("#")[0]]))
    f.epic_answers = [epic]
    row = await final_report(f, **ALL_FIXED)
    if epic:
        assert not f.merged and fr.clear([row])
    else:
        assert f.merged == [(PR, "merge")] and f.merge_part == ["epic/5"]


async def test_the_final_task_says_what_nothing_open_means(capped):
    f, s = capped, capped.service
    await s.evaluate(WORK)
    read = dict(action="read", generation=f.state()["generation"])
    text = (await s.final_action(WORK, PR, read))["instructions"]
    assert "complete=true" in text and "normal release rules" in text
    assert "list as open whatever you are unsure of" in text


@pytest.mark.parametrize("state", ["MERGED", "CLOSED", "unread", "unsaved"])
@pytest.mark.parametrize("history", ["live", "archived", "unknown", "removed"])
async def test_a_merged_siblings_old_stop_holds_nothing(capped, monkeypatch, state, history):
    """#5671: merged into any branch, it no longer stops the open one; closed, unread or a
    merge the deck failed to write down does. One taken off the Work is read for this alone."""
    f = capped
    s = f.service
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR, base="epic/9")
    f.digests[CHAT_PR, HEAD] = DIGEST
    for at, kind in enumerate(("asked", "pass"), 300):
        f.db.append_review_event(CHAT_PR, HEAD, kind, kind, at, dict(request="passed"))
    if history != "live":
        f.db.drop_review_events(PR)
    if history == "unknown":
        with f.db._lock, f.db._conn:
            f.db._conn.execute("DELETE FROM review_limit_archive")
    if history == "removed":
        take_off(f, PR)
        s.final_pool.work_pulls = lambda work: (CHAT_PR,)
        s.ports = replace(s.ports, pulls=s.final_pool.work_pulls)
        f.policy = Policy(auto_release=False)
    assert s.review_decision(WORK, CHAT_PR).stopped
    if state == "unread":
        f.pulls[PR] = None
    else:
        f.set(PR, state="MERGED" if state == "unsaved" else state, base="epic/9")
    if state == "unsaved":
        # A missing argument stands in for any failed write.
        monkeypatch.setattr("agentdeck.review_limit.note_landed", lambda c: None)
    for _ in range(2):
        answer = await s.evaluate(WORK)
    free = state == "MERGED"
    assert s.review_decision(WORK, CHAT_PR).stopped == (not free)
    assert (WORK.lower() in f.db.work_reviews()) == (not free)
    assert PR not in f.merged
    if history == "removed":
        return  # Alone in the Work now, the open one goes by its own pass.
    assert not f.merged and not f.told
    if free:
        assert answer == "Waiting for one review of the current Work"
        with s.final_pool.write() as c:
            assert not s.final_pool.blocked(c, CHAT_PR, WORK)


@pytest.mark.parametrize("stopped", [True, False])
async def test_red_checks_on_any_open_pull_request_withdraw_the_choice(capped, stopped):
    """#5678: also on one with no stop of its own, as the deck merges nothing red."""
    f = capped
    await joint(f)
    if not stopped:
        f.set(PR, state="MERGED")
    f.set(CHAT_PR, checks="red")
    await f.service.evaluate(WORK)
    assert not f.state(CHAT_PR)["offer"] and "checks are red" in f.state(CHAT_PR)["status"]
    assert "Follow the final review task" in f.told[-1][2] and not f.merged


@pytest.mark.parametrize("action", ["approve", "ship", "decline"])
async def test_one_choice_decides_every_pull_request_reviewed_together(capped, action):
    """#5670: one offer, one press, and each merges at its tested commit."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    row, shipped = await joint(f)
    assert len(f.told) == 1 and f.told[0][2].count("generation=") == 2
    with s.final_pool.write() as c:
        [findings] = fr.task(c, WORK, PR, row["generation"])["findings"]
    assert "Fix focus" in findings and "Fix the client" in findings
    args = dict(action=action, generation=row["generation"], offer=row["offer"])
    assert "error" in await s.final_action(WORK, PR, dict(args, offer="old"), owner=True)
    assert await s.final_action(WORK, PR, args, owner=True) == {"ok": True}
    for _ in range(2):
        await s.evaluate(WORK)
    both = action != "decline"
    assert f.merge_heads == [HEAD] * 2 * both
    assert shipped() == [(PR, HEAD)] * (action == "ship")


@pytest.mark.parametrize("findings", [True, False])
async def test_an_older_stop_by_a_closed_pull_request_asks_only_about_open_findings(
    capped, findings
):
    """#5670: an older stop the open pull request has no part in asks its agent nothing."""
    f = capped
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    f.digests[CHAT_PR, HEAD] = DIGEST
    f.set(PR, state="CLOSED")  # A merged one stops nothing (#5671).
    if findings:
        f.stop(CHAT_PR, 1)
    await f.service.evaluate(WORK)
    assert bool(f.state(CHAT_PR)) == findings and not f.merged
    assert bool([t for t in f.told if "current review task" in t[2]]) == findings


async def test_an_empty_joint_review_offers_no_choice(capped):
    """#5670: a stop stored without findings is one nobody could read, not one without any."""
    f = capped
    await joint(f)
    with f.service.final_pool.write() as c:
        c.execute("UPDATE work_review SET findings='',request='empty'")
    f.told.clear()
    await f.service.evaluate(WORK)
    for ref in (PR, CHAT_PR):
        assert f.state(ref)["incomplete"] and not f.state(ref).get("offer")
    assert not f.told


async def test_a_cut_review_text_offers_no_joint_choice(capped):
    from agentdeck import review_history as rh

    f = capped
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    f.stop(CHAT_PR, 1)
    f.stop(CHAT_PR, text=rh.clip_findings("abc" * 25000))
    await f.service.evaluate(WORK)
    assert f.state()["incomplete"] and f.state(CHAT_PR)["incomplete"] and not f.told


@pytest.mark.parametrize("last", ["MERGED", "OPEN", "CLOSED"])
async def test_an_old_count_is_let_go_when_the_whole_work_merged(capped, last):
    """#5671: a count stored before the deck kept whose it is, as production has."""
    f = capped
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR, state=last)
    f.set(PR, state="MERGED")
    with f.db._lock, f.db._conn:
        f.db._conn.execute(
            """INSERT INTO work_review
            (work,membership,inputs,request,token,phase,rounds,granted,verdict,findings,began)
            VALUES(?,'','{"inputs": {}}',?,'','obsolete',2,'','','',0)""",
            (WORK.lower(), "a" * 32),
        )
    await f.service.evaluate(WORK)
    assert (WORK.lower() in f.db.work_reviews()) == (last != "MERGED")


def take_off(f, ref):
    from agentdeck.models import PullRequestRef

    repo, _, number = ref.partition("#")
    f.db.edit_chat_pulls("worker", ["worker"], [PullRequestRef(repo, int(number), WORK)], "remove")


def registered_again(f, ref):
    """``ref`` leaves the Work and comes back: the same set, under another revision."""
    take_off(f, ref)
    f.register(ref)


@pytest.mark.parametrize("pressed", [False, True])
@pytest.mark.parametrize("several", [False, True])
@pytest.mark.parametrize("stored", ["anew", "before"])
async def test_a_registration_made_anew_ends_the_offer_and_its_approval(
    capped, several, pressed, stored
):
    """#5670: the same pull requests registered again are another Work to decide on, and an
    offer kept before offers named their registration cannot tell, so it is made again."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    if several:
        row, _ = await joint(f)
    else:
        shipping(f)
        row = await final_report(f)
    args = dict(action="approve", generation=row["generation"], offer=row["offer"])
    if pressed:
        assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    if stored == "anew":
        registered_again(f, CHAT_PR if several else PR)
    else:
        with s.final_pool.write() as c:
            for ref in row["members"]:
                kept = fr.read(c, WORK, ref)[1]
                kept = {k: v for k, v in kept.items() if k != "stamp"}
                fr.save(c, ref, HEAD, kept)
    if not pressed:
        assert not fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    with s.final_pool.write() as c:
        approval = fr.Approval(row["offer"], row["members"], None)
        assert not fr.authorized(c, WORK, approval, row["members"])
    await s.evaluate(WORK)
    assert not f.merged
    assert "error" in await s.final_action(WORK, PR, args, owner=True)
    fresh = f.state()
    assert fresh.get("offer") != row["offer"] and not fresh.get("decision")


@pytest.mark.parametrize("change", ["wait", "red", "unread", "new_run"])
async def test_the_rest_of_a_half_merged_choice_stands_only_on_its_proof(capped, change):
    """#5670: one landed; a passing wait keeps the choice, a failed or unread check ends it."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    row, _ = await joint(f)
    f.policy = Policy(
        auto_release=False, github_checks=frozenset(r.split("#")[0] for r in f.pulls)
    )
    for ref in (PR, CHAT_PR):
        f.set(ref, ci_since=time.time() + 9, ci_id="one")
    await s.evaluate(WORK)
    row = f.state()
    assert row["offer"], row["status"]
    assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    f.set(PR, state="MERGED")
    f.set(CHAT_PR, mergeable="UNKNOWN")
    if change == "red":
        f.set(CHAT_PR, checks="red")
    elif change == "unread":
        del f.digests[CHAT_PR, HEAD]
    elif change == "new_run":
        f.set(CHAT_PR, ci_id="two")
    await s.evaluate(WORK)
    assert not f.merged
    kept = change == "wait"
    assert (f.state(CHAT_PR)["decision"] == "approve") == kept
    # Back as it was: only the choice that never lost its proof merges without a new press.
    f.digests[CHAT_PR, HEAD] = DIGEST
    f.set(CHAT_PR, mergeable="MERGEABLE", checks="green", ci_id="one")
    await s.evaluate(WORK)
    assert (f.pulls[CHAT_PR].state == "MERGED") == kept
    if not kept:
        again = f.state(CHAT_PR)
        assert again["offer"], again["status"]
        assert again["offer"] != row["offer"]


@pytest.mark.parametrize("pressed", [True, False])
@pytest.mark.parametrize("mergeable", ["MERGEABLE", "UNKNOWN"])
async def test_red_checks_after_a_half_merge_end_the_choice_without_a_check_policy(
    capped, mergeable, pressed
):
    """#5678: the repository asks for no checks, and still nothing red is merged or offered."""
    from agentdeck import final_review as fr

    f = capped
    s = f.service
    row, _ = await joint(f)
    if pressed:
        assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    f.set(PR, state="MERGED")
    f.set(CHAT_PR, checks="red", mergeable=mergeable)
    for _ in range(2):
        await s.evaluate(WORK)
    held = f.state(CHAT_PR)
    assert not f.merged and not held.get("offer") and not held.get("decision")
    if pressed:
        assert "checks are red" in held["status"]
        f.set(CHAT_PR, checks="green", mergeable="MERGEABLE")
        await s.evaluate(WORK)
        again = f.state(CHAT_PR)
        assert not f.merged and again["offer"] and again["offer"] != row["offer"]
        assert fr.decide(
            s.final_pool, WORK, CHAT_PR, again["generation"], again["offer"], "approve"
        )
        await s.evaluate(WORK)
        assert f.pulls[CHAT_PR].state == "MERGED"


@pytest.mark.parametrize(
    "after",
    ["both", "left", "other_head", "one_other_head", "closed", "pushed", "granted", "withdrawn"],
)
async def test_hand_merges_after_a_choice_settle_it_once_all_have_landed(capped, after):
    """#5670: the follow-up starts over only when no pull request of the choice is open."""
    from agentdeck import final_review as fr
    from agentdeck import work_review

    f = capped
    s = f.service
    row, _ = await joint(f)
    if after != "withdrawn":
        assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")

    def landed(ref, head=HEAD):
        f.set(ref, state="MERGED", head=head)
        f.db.drop_review_events(ref)  # As the merge event does, before the deck looks.

    if after == "pushed":
        landed(PR)
        f.set(CHAT_PR, head=OTHER)
    elif after == "left":
        landed(PR)
        f.set(CHAT_PR, mergeable="UNKNOWN")
    else:
        landed(PR, OTHER if after == "other_head" else HEAD)
        landed(CHAT_PR, OTHER if "other_head" in after else HEAD)
        if after == "closed":
            f.set(CHAT_PR, state="CLOSED")
    if after == "granted":
        with s.final_pool.write() as c:
            live = {r: ["MERGED", HEAD] for r in (PR, CHAT_PR)}
            c.execute(
                "UPDATE work_review SET granted=request,inputs=?",
                (json.dumps(dict(inputs={}, granted_for=live)),),
            )
    await s.evaluate(WORK)
    with s.final_pool.write() as c:
        stored = work_review.state(c, WORK)
        assert (stored["rounds"] == 0) == (after == "both")
        assert bool(stored["granted"]) == (after == "granted")
        assert set(work_review.settled(c, WORK)) == {
            "both": {PR, CHAT_PR},
            "granted": {PR, CHAT_PR},
            "left": {PR},
            "pushed": {PR},
            "one_other_head": {PR},
            "closed": {PR},
        }.get(after, set())


@pytest.mark.parametrize("change", ["", "head", "merged"])
async def test_an_older_permission_ends_with_the_commits_it_covered(capped, change):
    """#5670: a push after it brings back the stop with its choices, from the next look."""
    f = capped
    s = f.service
    await joint(f)
    live = {r: ["OPEN", HEAD] for r in (PR, CHAT_PR)}
    with s.final_pool.write() as c:
        c.execute(
            "UPDATE work_review SET request='allowed',granted='allowed',phase='waiting',"
            "verdict='',inputs=?",
            (json.dumps(dict(inputs={}, granted_for=live)),),
        )
    if change == "head":
        f.digests[CHAT_PR, OTHER] = DIGEST
        f.set(CHAT_PR, head=OTHER)
    elif change == "merged":
        f.set(PR, state="MERGED")
    await s.evaluate(WORK)
    assert s.review_decision(WORK, CHAT_PR).granted == (not change)
    task = f.state(CHAT_PR)
    assert bool(task) == bool(change) == ("current review task" in f.told[-1][2])
    assert not f.merged
    if change:
        with s.final_pool.write() as c:
            from agentdeck import final_review as fr

            [findings] = fr.task(c, WORK, CHAT_PR, task["generation"])["findings"]
        assert "Fix the client" in findings


@pytest.mark.parametrize("gap", ["lost", "no_text", "merged"])
async def test_a_lost_review_offers_no_joint_choice(capped, gap):
    """#5670: a readable sibling says nothing about what a lost review asked for."""
    f = capped
    s = f.service
    f.register(CHAT_PR)
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR)
    if gap == "no_text":
        for n in (1, 2):
            f.stop(CHAT_PR, n, text="")
    else:
        f.stop(CHAT_PR, 1)
        f.db.drop_review_events(CHAT_PR)
        with f.db._lock, f.db._conn:
            f.db._conn.execute("DELETE FROM review_limit_archive")
        f.db.restore_review_limit(CHAT_PR)
    if gap == "merged":
        f.set(CHAT_PR, state="MERGED")  # Nothing of it is left to decide on.
    answer = await s.evaluate(WORK)
    assert bool(f.state()) == bool(f.told) == (gap == "merged")
    assert not f.state(CHAT_PR) and not f.merged
    if gap != "merged":
        assert "Waiting for the owner" in answer
        # Replacing a third pull request does not store the stop as one with no findings.
        third = PR.split("#")[0] + "#77"
        f.register(third)
        f.pulls[third] = replace(f.pulls[PR], ref=third)
        registered_again(f, third)
        await s.evaluate(WORK)
        assert not f.state() and not f.told


@pytest.mark.parametrize("change", ["head", "member", "second_head"])
async def test_a_changed_work_refuses_the_joint_choice(capped, change):
    f = capped
    s = f.service
    row, _ = await joint(f)
    if change == "member":
        third = PR.split("#")[0] + "#77"
        f.register(third)
        f.pulls[third] = replace(f.pulls[PR], ref=third)
    else:
        f.set(PR if change == "head" else CHAT_PR, head=OTHER)
    args = dict(action="approve", generation=row["generation"], offer=row["offer"])
    assert "error" in await s.final_action(WORK, PR, args, owner=True)
    await s.evaluate(WORK)
    assert not f.merged


@pytest.mark.parametrize("action", ["approve", "ship"])
async def test_a_refused_second_merge_keeps_the_choice_and_the_fix_gets_two_reviews(
    capped, action
):
    """#5670: one lands, the other stays approved; only after both does a new one start over."""
    from agentdeck import work_review

    f = capped
    s = f.service
    row, _ = await joint(f)
    args = dict(action=action, generation=row["generation"], offer=row["offer"])
    merge, refused = s.ports.merge, []

    async def once(ref, method, head, *, guard):
        if ref != CHAT_PR or refused:
            return await merge(ref, method, head, guard=guard)
        from agentdeck.work_release import _claim

        assert await _claim(guard, ref, head, dict(sha=head, base="", draft=False, open="open"))
        with s.final_pool.write() as c:
            [key] = c.execute("SELECT action FROM final_claim WHERE pull=?", (ref,)).fetchone()
        s.final_pool.merge_failed(ref, key, "HTTP 405")
        refused.append(ref)
        return "refused", "HTTP 405"

    s.ports = replace(s.ports, merge=once)

    def joined():
        with s.final_pool.write() as c:
            return work_review.state(c, WORK)

    await s.final_action(WORK, PR, args, owner=True)
    assert refused and f.pulls[PR].state == "MERGED" and f.pulls[CHAT_PR].state == "OPEN"
    assert joined()["rounds"] == 2  # One is still to land, so nothing starts over.
    f.set(CHAT_PR, mergeable="UNKNOWN")  # As GitHub answers for a while after a merge.
    await s.evaluate(WORK)
    f.set(CHAT_PR, mergeable="MERGEABLE")
    for _ in range(2):
        await s.evaluate(WORK)
    assert f.pulls[CHAT_PR].state == "MERGED" and f.merge_heads == [HEAD] * 2

    fix = PR.split("#")[0] + "#77"
    f.register(fix)
    f.pulls[fix] = Pull(fix, "OPEN", False, OTHER, "MERGEABLE", "CLEAN", "green")
    f.digests[fix, OTHER] = DIGEST
    told = len(f.told)
    await s.evaluate(WORK)
    assert not f.state(fix) and fix not in f.merged
    assert not [t for t in f.told[told:] if "final review" in t[2]]
    with s.final_pool.write() as c:
        row = work_review.state(c, WORK)
        assert not row["rounds"] and not work_review.decision(row).stopped
    from agentdeck import work_review_inputs
    from agentdeck.review_pool import Pool

    Pool(f.db.path, "codex:test")  # Creates the runner tables the review launch reads.
    confirmation = dict(scope=f.db.checklist_scope(fix), work=WORK, chat="worker")
    f.db.append_review_event(fix, OTHER, "checklist_done", "check", f.now, confirmation)
    inputs = {
        r: dict(state=p.state, head=p.head, base=p.base, digest=DIGEST) for r, p in f.pulls.items()
    }
    for n in (1, 2):
        assert not f.state(fix)
        with s.final_pool.write() as c:
            stamp = work_review_inputs.snapshot(c, WORK, inputs)
            group, _ = work_review_inputs.prepare(c, WORK, stamp, inputs, "strict", repeat=True)
            assert work_review.dispatch(c, group, f"fix{n}", fix, time.time())
            report = dict(verdict="changes", findings=f"Still wrong {n}")
            work_review.complete(c, group, f"fix{n}", report, True, time.time())
        await s.evaluate(WORK)
    # Its own two reviews are spent, so it stops and asks again, for itself alone.
    assert f.state(fix)["generation"] and fix not in f.merged


@pytest.mark.parametrize("managed", [False, True])
async def test_final_retry_after_definitive_rejection(capped, managed):
    from agentdeck import final_review as fr
    from agentdeck import work_review

    f = capped
    s = f.service
    f.policy = Policy(auto_release=False, review_only=frozenset([PR.split("#")[0]]))
    row = await final_report(f)
    assert row["offer"]
    with s.final_pool.write() as c:
        expected = work_review.Members(*work_review.membership(c, WORK))
    approval = fr.Approval(row["offer"], row["members"], None)
    assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    pool = s.final_pool
    if managed:
        from agentdeck.review_pool import Pool

        pool = Pool(f.db.path, "codex:test")
        pool.work_pulls = s.ports.pulls

    def claim():
        return pool.claim_merge(PR, HEAD, "", approval, False, WORK, expected)

    first = claim()
    assert first and not claim()
    pool.merge_failed(PR, first, "HTTP 405")
    retry = claim()
    assert retry and retry != first
    pool.merge_failed(PR, first, "HTTP 403")
    pool.merge_failed(PR, retry, "HTTP 502")
    pool.merge_failed(PR, retry, "timeout")
    assert not claim()
    pool.merged(PR)
    pool.merge_failed(PR, retry, "HTTP 405")  # Late: the merge is already confirmed.
    with s.final_pool.write() as c:
        assert PR in work_review.settled(c, WORK)


async def test_clipped_review_blocks_a_report(capped):
    from agentdeck import review_history as rh

    f = capped
    s = f.service
    f.db.append_review_event(
        PR,
        HEAD,
        "findings",
        "cut",
        205,
        dict(request=PR + "2", text=rh.clip_findings("abc" * 25000)),
    )
    await s.evaluate(WORK)
    assert f.state()["incomplete"] and not f.told
    assert "error" in await s.final_action(
        WORK,
        PR,
        dict(
            action="report",
            generation=f.state()["generation"],
            head=HEAD,
            fixed=[dict(id="1", description="Fixed")],
            open=[],
        ),
    )


@pytest.mark.parametrize("newer", ["asked", "dispatch", "dispatching", "running", "stopped"])
async def test_final_receipt_requires_the_latest_request_only_for_capped_evidence(capped, newer):
    from agentdeck.review_pool import Pool

    f = capped
    pool = Pool(f.db.path, "codex:test")
    data = dict(request=PR + "2", text="risk", full_text="risk", final_evidence=WORK)
    with pool.write() as c:
        c.execute(
            "INSERT INTO review_attempt(token,target,head,status) VALUES(?,?,?,?)",
            (PR + "2", PR, HEAD, "stopped"),
        )
    assert f.db.append_review_event(PR, HEAD, "findings", "same", 210, data)
    if newer in ("asked", "dispatch"):
        f.db.append_review_event(PR, OTHER, newer, "later", 215)
    else:
        with pool.write() as c:
            c.execute(
                "INSERT INTO review_attempt(token,target,head,status) VALUES(?,?,?,?)",
                ("later", PR, OTHER, newer),
            )
    assert not f.db.append_review_event(PR, HEAD, "findings", "stale", 220, data)
    assert not f.db.has_review_event("stale")
    del data["final_evidence"]
    assert f.db.append_review_event(PR, HEAD, "findings", "ordinary", 221, data)


@pytest.mark.parametrize("verdict", [False, True])
@pytest.mark.parametrize("first", ["direct", "recovery"])
async def test_final_recovered_before_ready_head(capped, verdict, first):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentdeck import final_review as fr
    from agentdeck import review_pool, review_recovery

    f = capped
    s = f.service
    f.policy = Policy(auto_release=False, review_only=frozenset([PR.split("#")[0]]))
    f.set(PR, head=OTHER)
    f.digests[PR, OTHER] = "e" * 64
    report = await final_report(f, head=OTHER)
    assert fr.decide(s.final_pool, WORK, PR, report["generation"], report["offer"], "approve")
    approval = fr.Approval(report["offer"], report["members"], None)
    pool = review_pool.Pool(f.db.path, "codex:test")
    token = PR + "2"
    with pool.write() as c:
        c.execute(
            "INSERT INTO review_attempt(token,target,head,status,context) VALUES(?,?,?,?,?)",
            (token, PR, HEAD, "done", json.dumps(dict(work=WORK, digest=DIGEST))),
        )
    router = SimpleNamespace(
        _history=s._history,
        _managed_owner=AsyncMock(return_value=("worker", WORK.split(":")[1])),
        _review_owner=lambda *_: ("worker", WORK.split(":")[1]),
        _live_ready_head=AsyncMock(return_value=""),
    )
    recovery = review_recovery.Recovery(SimpleNamespace(pool=pool), router, None, f.db, None, s)
    for count, risk in enumerate(("edit", "draft"), 2):
        text = f"Review of {PR} at {HEAD}\n" + "x line " * 9000 + risk
        command = (
            f"/reviewed changes-needed {HEAD} {PR}\n<!-- {text} -->"
            if verdict
            else "/claude " + text
        )
        assert pool.save_answer(PR, token, risk, command)
        if verdict and count == 2:
            f.db.append_review_event(
                PR, HEAD, "changes", f"request:{risk}:{PR}", 210, dict(request=token)
            )

        async def direct(command=command, risk=risk, text=text):
            if verdict:
                from agentdeck.web.routes_works import _deck_released_verdict

                req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(work_release=s)))
                result = await _deck_released_verdict(req, PR.split("#")[0], 7, command)
                assert "Evidence recorded" in result
            else:
                assert not await s.stale_findings(WORK, text, "", risk)
                assert await s.on_findings(WORK, risk, text, "")

        before, after = (
            (direct, recovery.answers) if first == "direct" else (recovery.answers, direct)
        )
        await before()
        assert not s.final_pool.claim_merge(PR, OTHER, "", approval, False, WORK, [PR])
        await after()
        with pool.write() as c:
            row = c.execute("SELECT processed FROM review_answer WHERE action=?", (risk,))
            assert row.fetchone()[0] == 1
            c.execute("UPDATE review_answer SET processed=0 WHERE action=?", (risk,))
        await recovery.answers()
        router._live_ready_head.assert_not_awaited()
        await s.look_at_reviewed()
        await s.evaluate(WORK)
        assert not f.merged and len(f.told) == count
        state = f.state()
        task = await s.final_action(WORK, PR, dict(action="read", generation=state["generation"]))
        assert len(task["findings"]) == count and risk in task["findings"][-1]
        assert len([e for e in s._history(PR) if e.key.startswith("final-evidence:")]) == count - 1


@pytest.mark.parametrize("managed", [False, True])
async def test_final_diff_changes_at_admission(capped, managed):
    from agentdeck import final_review as fr
    from agentdeck.review_pool import Pool
    from agentdeck.work_release import _claim

    f = capped
    s = f.service
    f.policy = Policy(auto_release=False, review_only={f.pulls[PR].repository})
    row = await final_report(f)
    assert fr.decide(s.final_pool, WORK, PR, row["generation"], row["offer"], "approve")
    if managed:
        s.review_pool = Pool(f.db.path, "codex:test")
        s.review_pool.work_pulls = s.ports.pulls
    attempted = []

    async def merge(ref, method, head, *, guard):
        attempted.append(ref)
        f.digests[ref, head] = "f" * 64
        if await _claim(guard, ref, head, dict(sha=head, base="", draft=False, open="open")):
            return await f.merge(ref, method, head)
        return False, "Held"

    s.ports = replace(s.ports, merge=merge)
    await s.evaluate(WORK)
    assert attempted == [PR] and not f.merged
    with s.final_pool.write() as c:
        assert not c.execute("SELECT 1 FROM final_claim WHERE action!='approved'").fetchall()


def pooled_final_answers(capped):
    from unittest.mock import AsyncMock

    from agentdeck import review_pool, review_recovery

    f = capped
    s = f.service
    pool = review_pool.Pool(f.db.path, "codex:test")
    token = PR + "2"
    with pool.write() as c:
        c.execute(
            "INSERT INTO review_attempt(token,target,head,status,context) VALUES(?,?,?,?,?)",
            (token, PR, HEAD, "done", json.dumps(dict(work=WORK, digest=DIGEST))),
        )
    router = SimpleNamespace(
        _history=s._history,
        _managed_owner=AsyncMock(return_value=("worker", WORK.split(":")[1])),
        _review_owner=lambda *_: ("worker", WORK.split(":")[1]),
        _live_ready_head=AsyncMock(return_value=HEAD),
        _digest=AsyncMock(return_value=DIGEST),
    )
    recovery = review_recovery.Recovery(SimpleNamespace(pool=pool), router, None, f.db, None, s)
    return pool, token, recovery


async def test_final_recovery_waits_out_a_failed_write(capped):
    f = capped
    s = f.service
    pool, token, recovery = pooled_final_answers(f)
    for action in ("first", "later"):
        assert pool.save_answer(PR, token, action, f"/reviewed changes-needed {HEAD} {PR}")
        f.db.append_review_event(
            PR, HEAD, "changes", f"request:{action}:{PR}", 210, dict(request=token)
        )
    s.ports = replace(s.ports, review_event=lambda *a, **kw: False)
    await recovery.answers()
    await recovery.answers()
    rows = pool.rows("SELECT processed FROM review_answer ORDER BY rowid")
    assert [r[0] for r in rows] == [0, 0]
    assert not any(e.data.get("final_evidence") for e in s._history(PR))
    assert not f.told


@pytest.mark.parametrize(
    "word,kind",
    [("pass", "pass"), ("minor", "no_code"), ("no-code", "no_code"), ("changes-needed", "changes")],
)
@pytest.mark.parametrize("pooled", [False, True])
async def test_first_verdict_after_preparation(capped, word, kind, pooled):
    f = capped
    s = f.service
    with s.final_pool.write() as c:
        c.execute("UPDATE review_events SET kind='findings' WHERE key=?", ("changes" + PR + "2",))
    await s.evaluate(WORK)
    assert f.state()["generation"]
    command = f"/reviewed {word} {HEAD} {DIGEST} {PR}"
    if pooled:
        pool, token, recovery = pooled_final_answers(f)
        assert pool.save_answer(PR, token, "final", command)
        await recovery.answers()
        await recovery.answers()
        assert pool.rows("SELECT processed FROM review_answer")[0][0] == 1
    else:
        await s.on_verdict(WORK, word, HEAD, DIGEST, [PR], source="request:final", command=command)
    assert s.review_decision(WORK, PR).kind == kind
    assert len([e for e in s._history(PR) if e.head == HEAD and e.kind == kind]) == 1


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize(
    "word,kind",
    [("pass", "pass"), ("minor", "no_code"), ("no-code", "no_code"), ("changes-needed", "changes")],
)
async def test_original_verdict_during_draft(capped, prepared, word, kind):
    f = capped
    s = f.service
    token = PR + "2"
    with s.final_pool.write() as c:
        c.execute("UPDATE review_events SET kind='findings' WHERE key=?", ("changes" + token,))
        c.execute(
            "UPDATE review_events SET data=json_set(data,'$.digest',?) WHERE key=?",
            (DIGEST, "asked" + token),
        )
    if prepared:
        await s.evaluate(WORK)
        assert f.state()["generation"]
    f.set(PR, head=OTHER, draft=True)
    f.digests[PR, OTHER] = "e" * 64
    pool, _, recovery = pooled_final_answers(f)
    recovery.router._live_ready_head.return_value = ""
    digest = "" if word == "changes-needed" else DIGEST
    command = f"/reviewed {word} {HEAD} {digest} {PR}"
    assert pool.save_answer(PR, token, "final", command)
    if prepared:
        await s.on_verdict(WORK, word, HEAD, digest, [PR], source="comment:42", command=command)
        assert s.review_decision(WORK, PR).kind == kind
    else:
        # A crash after evidence storage must not count as verdict delivery.
        assert s.capture_final(WORK, PR, HEAD, token, command)
    await recovery.answers()
    await recovery.answers()
    assert pool.rows("SELECT processed FROM review_answer")[0][0] == 1
    recovery.router._live_ready_head.assert_not_awaited()
    assert s.review_decision(WORK, PR).kind == kind
    assert len([e for e in s._history(PR) if e.head == HEAD and e.kind == kind]) == 1
    assert not s._verdict_at(PR, OTHER)
    assert not f.merged


@pytest.mark.parametrize("case", ["missing", "changed", "design", "ready_design", "offline"])
async def test_original_verdict_requires_proof(capped, case):
    f = capped
    s = f.service
    pool, token, recovery = pooled_final_answers(f)
    with pool.write() as c:
        c.execute("UPDATE review_events SET kind='findings' WHERE key=?", ("changes" + token,))
        if case == "missing":
            c.execute("UPDATE review_attempt SET context=json_remove(context,'$.digest')")
        if case in ("design", "ready_design"):
            c.execute(
                "UPDATE review_events SET data=json_set(data,'$.text',?) WHERE key=?",
                ("1. **Design finding: Fix the race**", "changes" + token),
            )
    if case == "offline":
        f.pulls.pop(PR)
    elif case != "ready_design":
        f.set(PR, draft=True)
    if case == "changed":
        f.digests[PR, HEAD] = "e" * 64
    recovery.router._live_ready_head.return_value = ""
    assert pool.save_answer(PR, token, "final", f"/reviewed minor {HEAD} {DIGEST} {PR}")
    await recovery.answers()
    assert pool.rows("SELECT processed FROM review_answer")[0][0] == int(
        case in ("offline", "design", "ready_design")
    )
    assert s.review_decision(WORK, PR).kind == dict(
        design="changes", ready_design="changes", offline="no_code"
    ).get(case, "findings")
    assert not f.merged


@pytest.mark.parametrize("word", ["pass", "no-code", "minor", "wrong"])
async def test_final_recovery_tracks_each_body(capped, word):
    from agentdeck import final_review

    f = capped
    s = f.service
    pool, token, recovery = pooled_final_answers(f)
    with pool.write() as c:
        c.execute("UPDATE review_events SET kind='findings' WHERE key=?", ("changes" + token,))
    f.set(PR, draft=True)
    recovery.router._live_ready_head.return_value = ""
    head = OTHER if word == "wrong" else HEAD
    verdict = "pass" if word == "wrong" else word
    for risk in ("first", "later"):
        command = f"/reviewed {verdict} {head} {DIGEST} {PR}\n<!-- {risk} -->"
        assert pool.save_answer(PR, token, risk, command)
        await recovery.answers()
        await recovery.answers()
        history = s._history(PR)
        limit = s.review_decision(WORK, PR)
        assert final_review.source(history, limit).count(command) == 1
        assert limit.kind == {"wrong": "findings", "pass": "pass"}.get(word, "no_code")
        assert not s._verdict_at(PR, OTHER)
        assert not f.merged
    assert len([e for e in history if e.key.startswith("final-verdict:")]) == int(word != "wrong")
    assert [r[0] for r in pool.rows("SELECT processed FROM review_answer")] == [1, 1]


@pytest.mark.parametrize("route", ["release", "launch"])
@pytest.mark.parametrize(
    "conflict",
    [
        "none",
        "open",
        "base",
        "head",
        "missing",
        "late",
        "report",
        "merge",
        "grant",
        "push",
        "readd",
        "replace",
        "legacy",
        "empty",
        "unread",
    ],
)
async def test_recover_inherited_stop_on_archived_minor_fix(capped, route, conflict):
    from unittest.mock import AsyncMock

    from agentdeck import final_review
    from agentdeck import work_review as wr
    from agentdeck import work_review_inputs as wi
    from agentdeck.review_refs import ReviewBusy

    f = capped
    s = f.service
    pool = s.final_pool
    db = f.db
    db.append_review_event(PR, HEAD, "no_code", "minor", 202, dict(minor=True))
    db.append_review_event(
        PR, OTHER, "pass", "minor-fixed:" + HEAD, 203, dict(carried_from=HEAD, minor=True)
    )
    db.drop_review_events(PR)
    if conflict in ("readd", "replace"):
        old = CHAT_PR if conflict == "readd" else "o/new#5"
        f.register(old)
        take_off(f, old)
    if conflict != "late":
        db.note_merged_pull(WORK, PR, "main")
    f.register(CHAT_PR)
    if conflict == "late":
        db.note_merged_pull(WORK, PR, "main")
    f.pulls[CHAT_PR] = replace(f.pulls[PR], ref=CHAT_PR, base="main")
    f.digests[CHAT_PR, HEAD] = DIGEST
    confirmation = dict(scope=db.checklist_scope(CHAT_PR), work=WORK, chat="worker")
    db.append_review_event(CHAT_PR, HEAD, "checklist_done", "done", 300, confirmation)
    f.set(PR, state="MERGED", head=OTHER, base="main")
    with pool.write() as c:
        inputs = {
            ref: dict(state=p.state, head=p.head, base=p.base, digest=DIGEST)
            for ref, p in f.pulls.items()
        }
        group, _ = wi.prepare(c, WORK, wi.snapshot(c, WORK, inputs), inputs, "strict")
        c.execute("UPDATE work_review SET rounds=2")
        if conflict in ("legacy", "empty"):
            payload = "{}" if conflict == "legacy" else '{"inputs":{}}'
            c.execute("UPDATE work_review SET inputs=?", (payload,))
            assert not wr.matches(c, group)
            assert not wr.granted_for(wr.state(c, WORK))
            assert not wr.allows_merge(c, WORK, CHAT_PR, HEAD, None, False)
        assert wr.legacy_limit(c, PR, 0).passed_head == OTHER
        if conflict == "missing":
            c.execute("DELETE FROM review_limit_archive")
        if conflict == "merge":
            c.execute("INSERT INTO review_merge(pull) VALUES(?)", (PR,))
        if conflict == "grant":
            c.execute("UPDATE work_review SET granted=request")
    if conflict != "grant":
        task = final_review.prepare(pool, WORK, f.pulls[CHAT_PR])
        assert task["incomplete"]
        if conflict == "report":
            with pool.write() as c:
                final_review.save(c, CHAT_PR, HEAD, dict(task, report="reported"))
    if conflict == "open":
        f.set(PR, state="OPEN")
        s.store.works.setdefault(WORK, {})["reread"] = [PR]
    if conflict == "head":
        f.set(PR, head=HEAD)
    if conflict == "base":
        f.set(PR, base="other")
    if conflict == "push":
        f.set(CHAT_PR, head=OTHER)
    if conflict == "unread":
        f.pulls[PR] = None

    async def read(repo, n):
        p = f.pulls[f"{repo}#{n}"]
        return p and dict(state=p.state, headRefOid=p.head, baseRefName=p.base, isDraft=False)

    manager = SimpleNamespace(
        pool=pool, _read_pull=read, _digest=AsyncMock(return_value=(DIGEST, ""))
    )

    async def run():
        if route == "release":
            await s.evaluate(WORK)
        else:
            return await wi.collect(manager, WORK, CHAT_PR, HEAD, DIGEST, "strict", False)

    if conflict == "push" and route == "release":
        original = s.ports.read_pull

        async def change_while_reading(ref):
            if ref == CHAT_PR:
                f.register("o/new#5")
            return await original(ref)

        s.ports = replace(s.ports, read_pull=change_while_reading)
    if conflict != "none" and route == "launch" and conflict != "grant":
        with pytest.raises(ReviewBusy):
            await run()
    else:
        await run()
    if conflict != "none":
        with pool.write() as c:
            assert wr.state(c, WORK)["rounds"] == 2
            if conflict in ("legacy", "empty"):
                assert wr.state(c, WORK)["request"] == group["request"]
                assert final_review.read(c, WORK, CHAT_PR)[1]["incomplete"]
                assert not f.merged
        if conflict != "open":
            return
        f.set(PR, state="MERGED")
    await run()
    with pool.write() as c:
        row = wr.state(c, WORK)
        assert row["rounds"] == 0 and row["request"] != group["request"]
        assert not final_review.read(c, WORK, CHAT_PR)[1]
        assert not wr.matches(c, group)
        wr.complete(c, group, "old", dict(verdict="pass"), True, 400)
        assert wr.state(c, WORK) == row
    assert not f.merged
