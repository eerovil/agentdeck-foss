"""A part of an epic waits for its epic's release before its live check (#5269)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_work_release import OTHER, PR, WORK, Fake, FakeReleaseGitHub, passed

from agentdeck import epic_branch, poller_ops
from agentdeck.db import Db
from agentdeck.epic_branch import Layout
from agentdeck.epic_waits import StoredPart
from agentdeck.scheduled_messages import ScheduledMessage
from agentdeck.web.work_view import _live_state, _release_facts
from agentdeck.work import WorkRef
from agentdeck.work_facts import work_facts
from agentdeck.work_release import Pull
from agentdeck.work_rounds import ENDING_RESULTS

NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
REPO = "eerovil/agentdeck"
MERGE_SHA = "c" * 40
RELEASE_PR = f"{REPO}#20"
EPIC = f"{REPO}#5"


@pytest.fixture
def fake(tmp_path):
    """``PR`` is a part of epic #5, merged into ``epic/5`` in a project that checks live."""
    fake = Fake(tmp_path)
    fake.merge_commit = MERGE_SHA
    fake.github = FakeReleaseGitHub(fake)
    fake.service.ports.release_github = fake.github
    fake.answer = None  # the recorded live check, (result, at)
    fake.finished = None
    fake.service.ports.live_answer = lambda work_id: fake.answer
    fake.service.ports.finished_at = lambda work_id: fake.finished
    fake.epic_answers = [""]
    return fake


def released(fake, repository=REPO):
    fake.github.released[repository] = OTHER


def asks(fake):
    return [text for _chat, _id, text in fake.told if "Check this Work's own change live" in text]


async def part_merged(fake):
    fake.set(PR, base="epic/5", head_branch="agent/issue-7", cross=False)
    await passed(fake)
    assert fake.pulls[PR].state == "MERGED"


async def look(fake):
    await fake.service.waits.sweep()


async def test_a_part_is_asked_for_its_live_check_once_its_epics_release_merged(fake):
    await part_merged(fake)
    row = {"commit": MERGE_SHA, "base": "epic/5", "branch": "epic/5"}
    assert fake.entry["epic_wait"]["pulls"] == {PR: row}
    assert "live_check_asked" not in fake.entry and "check_open" not in fake.entry
    await look(fake)
    assert asks(fake) == [], "the release has not merged"

    released(fake)
    await look(fake)
    assert len(asks(fake)) == 1 and PR in asks(fake)[0] and RELEASE_PR in asks(fake)[0]
    assert "epic_wait" not in fake.entry and fake.entry["epic_settled"] == [PR]
    assert fake.entry["live_check_asked"]["pulls"] == [RELEASE_PR]
    assert fake.entry["check_open"] == fake.entry["live_check_asked"]

    # Only an answer that ends it, recorded after the ask, closes the check.
    for answer in (("not_live", fake.now + 5), ("verified", fake.now - 5)):
        fake.answer = answer
        await look(fake)
        assert "check_open" in fake.entry, answer
    fake.answer = (sorted(ENDING_RESULTS)[0], fake.now + 9)
    await look(fake)
    assert "check_open" not in fake.entry and len(asks(fake)) == 1


@pytest.mark.parametrize("unread", ["release", "compare", "default", "raises"])
async def test_an_unread_answer_asks_nothing_and_the_next_look_does(fake, unread):
    await part_merged(fake)
    released(fake)
    good = fake.github
    fake.service.ports.release_github = bad = FakeReleaseGitHub(fake)
    bad.released = dict(good.released)

    async def broken(*_args):
        if unread == "raises":
            raise OSError("gone")
        return (None, "502") if unread == "compare" else ("", "", "502")[-2:]

    async def unread_release(*_args):
        return "", "", "502"

    if unread == "compare":
        bad.ahead_by = broken
    elif unread == "default":
        bad.default_branch = broken
    else:
        bad.merged_release_pull = unread_release if unread == "release" else broken
    await look(fake)
    assert asks(fake) == [] and fake.entry["epic_wait"]
    fake.service.ports.release_github = good
    await look(fake)
    assert len(asks(fake)) == 1


@pytest.mark.parametrize("state, asked", [("OPEN", 0), ("MERGED", 1), ("CLOSED", 0)])
async def test_a_wait_kept_without_its_merge_commit_reads_it_later(fake, state, asked):
    """The read at the merge still said open, or it was a draft left beside the merged ones."""
    await part_merged(fake)
    entry = fake.entry
    entry["epic_wait"]["pulls"][PR]["commit"] = ""
    fake.service.store.put(WORK, entry)
    fake.set(PR, state=state, merge_commit=MERGE_SHA if state == "MERGED" else "")
    released(fake)
    await look(fake)
    assert len(asks(fake)) == asked
    assert ("epic_wait" in fake.entry) is (state == "OPEN")


async def test_a_part_in_two_repositories_waits_for_both_releases(fake):
    await part_merged(fake)
    entry = fake.entry
    second = "eerovil/other#30"
    entry["epic_wait"]["pulls"][second] = {
        "commit": "e" * 40, "base": "epic/5", "branch": "epic/5",
    }  # fmt: skip
    fake.service.store.put(WORK, entry)
    released(fake)
    await look(fake)
    assert asks(fake) == []
    released(fake, "eerovil/other")
    await look(fake)
    assert len(asks(fake)) == 1 and second in asks(fake)[0]
    assert fake.entry["live_check_asked"]["pulls"] == [RELEASE_PR, "eerovil/other#21"]


async def test_a_merge_the_release_did_not_carry_is_told_once_and_not_checked(fake):
    await part_merged(fake)
    released(fake)
    fake.github.after = {REPO: 1}  # the merge is not in the release's head
    await look(fake)
    await look(fake)
    late = [text for _c, _i, text in fake.told if "no later release carries it" in text]
    assert len(late) == 1 and asks(fake) == []
    assert "epic_wait" not in fake.entry and fake.entry["epic_settled"] == [PR]


async def test_a_part_open_after_its_epics_release_is_not_merged_there(fake):
    released(fake)
    fake.set(PR, base="epic/5", head_branch="agent/issue-7", cross=False)
    await passed(fake)
    assert fake.merged == []
    assert sum("that epic's release has already merged" in text for *_x, text in fake.told) == 1
    assert "gh pr edit 9 --repo eerovil/agentdeck --base master" in fake.told[-1][2]


async def test_a_finish_meanwhile_ends_the_wait(fake):
    await part_merged(fake)
    fake.finished = fake.now + 1
    await look(fake)
    released(fake)
    await look(fake)
    assert asks(fake) == [] and "epic_wait" not in fake.entry
    assert fake.entry["epic_settled"] == [PR]


async def test_an_ask_repeated_after_a_crash_before_the_row_was_kept_has_one_id(fake):
    """The message store takes one id once, so the same id is no second message."""
    await part_merged(fake)
    before = fake.service.store.get(WORK)
    released(fake)
    await look(fake)
    fake.service.store.put(WORK, before)  # the deck stopped before this row's write
    await look(fake)
    ids = [mid for _chat, mid, text in fake.told if "own change live" in text]
    assert len(ids) == 2 and len(set(ids)) == 1
    await look(fake)
    assert len(asks(fake)) == 2, "and the row now keeps it"


@pytest.mark.parametrize("kind", ["release", "ordinary"])
async def test_an_answer_before_the_deck_recovered_from_a_crash_counts(fake, tmp_path, kind):
    """The agent got the message and answered before the row was kept: the repeat is absorbed
    by the message store, so the ask must be as old as the message, or nobody answers it."""
    db = Db(tmp_path / "control.db")

    def tell(chat, message_id, text):
        at = datetime.fromtimestamp(fake.now, UTC)
        db.record_scheduled_message(
            ScheduledMessage(id=message_id, chat_id=chat, text=text, due_at=at, created_at=at)
        )
        return db.has_scheduled_message(message_id)

    await part_merged(fake)
    fake.service.ports.tell = tell
    fake.service.ports.told_at = db.scheduled_message_created
    if kind == "release":
        released(fake)
        ask = look
    else:
        ordinary(fake)

        async def ask(fake):
            await fake.service.evaluate(WORK)

    before = fake.service.store.get(WORK)
    sent = fake.now
    await ask(fake)
    fake.service.store.put(WORK, before)  # the deck stopped before this row's write
    fake.now += 600
    fake.answer = ("verified", fake.now)
    fake.now += 600
    await ask(fake)
    assert fake.entry["live_check_asked"]["at"] == pytest.approx(sent)
    await look(fake)
    assert "check_open" not in fake.entry
    assert db.scheduled_message_created("none") is None


def ordinary(fake, number=40):
    """A second pull request of the same Work, into the default branch, merged now."""
    ref = f"{REPO}#{number}"
    fake.pulls[ref] = Pull(ref, "MERGED", base="master", merge_commit="f" * 40)
    entry = fake.entry
    entry["merged_now"] = True
    fake.service.store.put(WORK, entry)
    return ref


def ordinary_asks(fake, ref):
    return [text for *_x, text in fake.told if ref in text and "live" in text]


async def test_an_ordinary_check_waits_for_the_released_parts_answer(fake):
    """One answer never counts for two asks: the second is held back until the first ended."""
    await part_merged(fake)
    released(fake)
    await look(fake)
    ref = ordinary(fake)
    await fake.service.evaluate(WORK)
    assert fake.entry["live_deferred"]["pulls"] == [ref]
    assert ordinary_asks(fake, ref) == []
    fake.now += 10
    fake.answer = ("verified", fake.now)
    fake.now += 1
    await fake.service.live_recorded(WORK)
    assert len(ordinary_asks(fake, ref)) == 1
    assert "live_deferred" not in fake.entry
    assert fake.entry["check_open"]["pulls"] == fake.entry["live_check_asked"]["pulls"]
    assert ref in fake.entry["check_open"]["pulls"]


async def test_a_released_parts_check_waits_for_an_ordinary_ones_answer(fake):
    await part_merged(fake)
    ref = ordinary(fake)
    await fake.service.evaluate(WORK)
    assert len(ordinary_asks(fake, ref)) == 1 and ref in fake.entry["check_open"]["pulls"]
    released(fake)
    await look(fake)
    assert asks(fake) == [] and fake.entry["epic_wait"]
    fake.now += 10
    fake.answer = ("failed", fake.now)
    await fake.service.live_recorded(WORK)
    assert len(asks(fake)) == 1


@pytest.mark.parametrize("why", ["open check", "unread epic"])
@pytest.mark.parametrize("new_merge", [False, True])
async def test_a_held_back_check_outlives_a_reopened_issue(fake, why, new_merge):
    """The reopened issue's new round drops the old merges; the held-back check names its own."""
    await part_merged(fake)
    if why == "open check":
        released(fake)
        await look(fake)
    ref = ordinary(fake)
    if why == "unread epic":
        fake.pulls[ref] = Pull(ref, "MERGED", base="agent/issue-6", merge_commit="f" * 40)
        fake.service.ports.epic_of = unread_epic
    await fake.service.evaluate(WORK)
    parts = [PR] if why == "unread epic" else []  # named beside it, still waiting
    assert fake.entry["live_deferred"]["pulls"] == [ref, *parts]

    fake.now += 10
    earlier = frozenset({PR, ref})
    round_ = SimpleNamespace(earlier=earlier, started_at=datetime.fromtimestamp(fake.now, UTC))
    fake.service.ports.round_of = lambda work_id: round_
    pulls = [f"{REPO}#41"] if new_merge else []
    fake.service.ports.pulls = lambda work_id: pulls
    await fake.service.evaluate(WORK)
    assert "round_seen" in fake.entry and "merged_now" not in fake.entry
    if new_merge:
        ordinary(fake, 41)
        await fake.service.evaluate(WORK)
    if why == "open check":
        assert ordinary_asks(fake, ref) == []
        assert fake.entry["live_deferred"]["pulls"] == [ref, *pulls]
        fake.now += 10
        fake.answer = ("verified", fake.now)
        await fake.service.live_recorded(WORK)
    else:
        fake.service.ports.epic_of = no_epic
        await look(fake)
    (text,) = ordinary_asks(fake, ref)
    assert all(pull in text for pull in pulls)
    assert "live_deferred" not in fake.entry
    assert fake.entry["live_check_asked"]["pulls"] == [ref, *pulls, *parts]


async def unread_epic(*_args):
    return "", "502"


async def no_epic(*_args):
    return "", ""


async def test_a_held_back_check_waits_for_a_chat_and_ends_with_a_finish(fake):
    await part_merged(fake)
    released(fake)
    await look(fake)
    ref = ordinary(fake)
    await fake.service.evaluate(WORK)
    fake.now += 10
    fake.answer = ("verified", fake.now)
    chat, fake.service.ports.chat = fake.service.ports.chat, lambda work_id: ""
    await look(fake)
    assert fake.entry["live_deferred"]["pulls"] == [ref]
    kept = fake.service.store.get(WORK)
    fake.service.ports.chat = chat
    await look(fake)
    assert len(ordinary_asks(fake, ref)) == 1

    fake.told.clear()
    fake.service.store.put(WORK, kept)
    fake.finished = fake.now + 1
    await look(fake)
    assert "live_deferred" not in fake.entry and fake.told == []


@pytest.mark.parametrize("result", ["needs_person", "not_live"])
@pytest.mark.parametrize("merged_first", [True, False])
@pytest.mark.parametrize("docs", [True, False])
async def test_a_fix_after_an_answer_that_ends_nothing_is_asked_about_with_it(
    fake, result, merged_first, docs
):
    """The released part is not live yet, its fix merges into master: one new check of both."""
    await part_merged(fake)
    released(fake)
    await look(fake)

    async def files(ref):
        return {"docs/x.md"} if docs and ref != RELEASE_PR else {"src/a.py"}

    fake.service.ports.pull_files = files
    if merged_first:  # held back until the first check has an answer
        ref = ordinary(fake)
        await fake.service.evaluate(WORK)
        assert ordinary_asks(fake, ref) == []
    fake.now += 10
    fake.answer = (result, fake.now)
    fake.now += 1
    await fake.service.live_recorded(WORK)
    if not merged_first:
        ref = ordinary(fake)
        await fake.service.evaluate(WORK)
    (text,) = ordinary_asks(fake, ref)
    assert f"also covers {RELEASE_PR}" in text and '"verified"' in text
    assert fake.entry["check_open"] == fake.entry["live_check_asked"]
    assert fake.entry["check_open"]["pulls"] == [ref, RELEASE_PR]
    assert "live_deferred" not in fake.entry
    await look(fake)
    assert len(ordinary_asks(fake, ref)) == 1, "the old answer is not the new check's"
    fake.now += 10
    fake.answer = ("verified", fake.now)
    await fake.service.live_recorded(WORK)
    assert "check_open" not in fake.entry


@pytest.mark.parametrize("result", ["needs_person", "not_live"])
async def test_a_release_after_an_answer_that_ends_nothing_is_asked_about_with_it(fake, result):
    await part_merged(fake)
    ref = ordinary(fake)
    await fake.service.evaluate(WORK)
    fake.now += 10
    fake.answer = (result, fake.now)
    fake.now += 1
    await fake.service.live_recorded(WORK)
    released(fake)
    await look(fake)
    await look(fake)
    assert len(asks(fake)) == 1 and "epic_wait" not in fake.entry
    assert f"also covers {ref}, asked" in asks(fake)[0]
    assert fake.entry["check_open"]["pulls"] == [RELEASE_PR, ref]


async def test_a_stacked_part_waits_by_its_epic_and_an_unread_epic_holds_the_check(fake):
    """Merged into another part's branch: the Work's epic says which release carries it."""
    stacked = Pull(PR, "MERGED", base="agent/issue-6", merge_commit=MERGE_SHA)
    answers = [("", "502"), ("epic/5", "")]

    async def epic_of(issue, number, repository):
        assert (issue, number, repository) == (REPO, 7, REPO)
        return answers.pop(0)

    fake.service.ports.epic_of = epic_of
    fake.pulls[PR] = stacked
    fake.service.store.put(WORK, {"merged_now": True})
    await fake.service.evaluate(WORK)
    assert fake.entry["live_deferred"]["pulls"] == [PR] and fake.told == []
    await look(fake)
    assert fake.entry["epic_wait"]["pulls"][PR]["branch"] == "epic/5"
    assert "live_deferred" not in fake.entry


# --- are the parts all in? ---


async def parts(fake):
    return (await fake.service.waits.parts(EPIC, 5))[:3]


async def test_parts_are_in_by_their_merges_not_by_closed_issues(fake):
    issue = f"{REPO}#7"
    fake.github.issues = [(issue, True)]
    fake.set(PR, base="epic/5")
    missing, why, landed = await parts(fake)
    assert "has an open pull request" in missing[0] and not why and landed == {}
    # Named once, whatever the project's spelling of its repository.
    spelled = "Eerovil/AgentDeck"
    fake.github.into = {spelled: [f"{spelled}#9"]}
    problem, *_ = await fake.service._epic_unfinished(EPIC, 5, [spelled])
    assert problem.lower().count(PR) == 1
    fake.github.into = {}

    # Merged and in the branch: in, though the issue is open for its live check.
    fake.set(PR, state="MERGED", merge_commit=MERGE_SHA)
    missing, why, landed = await parts(fake)
    assert (missing, why) == ([], "") and list(landed) == [WORK]
    fake.service.ports.switched, kept = (lambda repository: False), fake.service.ports.switched
    assert await parts(fake) == ([], "", {}), "a Work the deck does not release gets no wait"
    fake.service.ports.switched = kept

    # A Work that merged before waits were kept gets its wait, once.
    await fake.service.waits.backfill(landed)
    assert list(fake.entry["epic_wait"]["pulls"]) == [PR]
    assert (await parts(fake))[2] == {}

    # Merged elsewhere and not in the branch yet: missing.
    fake.github.after = {REPO: 1}
    missing, _why, _landed = await parts(fake)
    assert "is not in epic/5 yet" in missing[0]

    # Only its pull request into the default branch: nothing of it waits for the release.
    fake.service.store.put(WORK, {})
    fake.set(PR, base="master")
    assert await parts(fake) == ([], "", {})


async def test_an_open_part_with_nothing_merged_holds_and_a_closed_one_does_not(fake):
    issue = f"{REPO}#7"
    fake.pulls.clear()
    fake.github.issues = [(issue, True)]  # not begun, or reopened for a new round
    assert (await parts(fake))[0] == [f"sub-issue {issue} has no merged pull request"]
    fake.github.issues = [(issue, False)]  # dropped
    assert (await parts(fake)) == ([], "", {})
    fake.github.issues = None
    assert "could not be read" in (await parts(fake))[1]


async def test_a_merged_part_counts_after_its_chat_left_the_decks_view(fake):
    """#5304: an epic's two parts merged to the default branch, their chats left the view after
    a week, and the release was never opened."""
    issue = f"{REPO}#7"
    held = [f"sub-issue {issue} has no merged pull request"]
    fake.github.issues = [(issue, True)]
    fake.set(PR, base="master", state="MERGED", merge_commit=MERGE_SHA, merged_at=100.0)
    fake.service.ports.pulls = lambda work_id: ()
    stored = StoredPart(frozenset({PR}), frozenset(), 0.0)
    fake.service.ports.stored_part = lambda work_id: stored
    assert await parts(fake) == ([], "", {})
    # The release's own record of the merge is enough.
    stored = StoredPart(frozenset(), frozenset(), 0.0)
    assert (await parts(fake))[0] == held
    fake.service.store.put(WORK, {"merged_pulls": [PR]})
    assert await parts(fake) == ([], "", {})

    # A later round of the part: only a merge after its start counts, whatever was filed.
    for later, said in (
        (StoredPart(frozenset({PR}), frozenset(), 99.0), []),
        (StoredPart(frozenset({PR}), frozenset({PR}), 99.0), held),
        (StoredPart(frozenset({PR}), frozenset(), 101.0), held),
    ):
        stored = later
        assert (await parts(fake))[0] == said
    stored = StoredPart(frozenset({PR}), frozenset(), 0.0)
    fake.github.issues = [(issue, True, True)]
    for reopened, said in ((99.0, []), (101.0, held)):
        fake.github.reopened = reopened
        assert (await parts(fake))[0] == said
    fake.github.reopened = None
    assert "reopened could not be read" in (await parts(fake))[1]

    # An open one holds in any round; unread is no answer.
    fake.github.issues = [(issue, True)]
    fake.set(PR, merged_at=None)
    assert (await parts(fake))[1] == f"when {PR} merged could not be read"
    stored = StoredPart(frozenset({PR}), frozenset(), 101.0)
    fake.set(PR, state="OPEN", base="epic/5")
    assert "has an open pull request" in (await parts(fake))[0][0]
    fake.pulls[PR] = None
    assert (await parts(fake))[1] == f"{PR} could not be read"

    def broken(work_id):
        raise OSError("locked")

    fake.service.ports.stored_part = broken
    assert "could not be read" in (await parts(fake))[1]


async def test_a_part_after_the_release_needs_no_pull_request_but_its_own_count(fake):
    issue = f"{REPO}#7"
    fake.github.issues = [(issue, True, False, True)]
    fake.set(PR, base="epic/5")
    assert "has an open pull request" in (await parts(fake))[0][0]
    assert (await fake.service.waits.parts(EPIC, 5)).after == []
    fake.pulls.clear()
    assert await parts(fake) == ([], "", {})
    assert (await fake.service.waits.parts(EPIC, 5)).after == [issue]


async def test_a_released_or_finished_closed_part_is_not_read_again(fake):
    fake.github.issues = [(f"{REPO}#7", False)]

    async def read_pull(ref):
        raise AssertionError("read")

    fake.service.ports.read_pull = read_pull
    fake.service.store.put(WORK, {"epic_settled": [PR]})
    assert await parts(fake) == ([], "", {})
    fake.service.store.put(WORK, {})
    fake.finished = 5.0
    assert await parts(fake) == ([], "", {})


async def test_an_unread_pull_request_is_no_answer(fake):
    fake.github.issues = [(f"{REPO}#7", True)]
    fake.pulls[PR] = None
    assert (await parts(fake))[1] == f"{PR} could not be read"


async def test_only_a_merge_an_epics_parts_wait_for_wakes_them(fake):
    await part_merged(fake)
    waits = fake.service.waits
    waits._wake.clear()
    waits.merged(WORK)
    assert not waits._wake.is_set()
    waits.merged(f"github_issue:{EPIC}")
    assert waits._wake.is_set()


async def test_a_stacked_parts_epic_is_read_from_its_issues_parent(monkeypatch):
    parent = {"number": 5, "labels": [{"name": "epic-branch"}]}
    answer = [(0, json.dumps(parent).encode(), b"")]

    async def call(argv, repository):
        return answer[0]

    monkeypatch.setattr(epic_branch, "_call", call)
    monkeypatch.setattr(poller_ops, "work_epic_layout", lambda root, strict: Layout())
    read = epic_branch.stack_reader("root")
    assert await read("o/code", 8, "O/Code") == ("epic/5", "")
    assert await read("o/code", 8, "o/unrelated") == ("", "")
    answer[0] = (1, b"", b"HTTP 502")
    assert await read("o/code", 8, "o/code") == ("", "HTTP 502")

    def broken(root, strict):
        raise ValueError("bad manifest")

    monkeypatch.setattr(poller_ops, "work_epic_layout", broken)
    answer[0] = (0, json.dumps(parent).encode(), b"")
    branch, why = await read("o/code", 8, "o/code")
    assert branch == "" and "bad manifest" in why
    # A stack of no epic never reads the projects, so a broken one holds nothing of it.
    answer[0] = (0, json.dumps({"number": 5, "labels": []}).encode(), b"")
    assert await read("o/code", 8, "o/code") == ("", "")


def test_a_waiting_part_holds_finish_until_its_check_is_answered():
    """Both across rounds: a new round does not drop a check that is still owed."""
    works, checks, switched = {}, {}, [True]
    store = SimpleNamespace(works=works, get=works.get)
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_release=SimpleNamespace(store=store, handles=lambda work_id: switched[0]),
            control_db=SimpleNamespace(work_live_check=checks.get),
        )
    )
    part = WorkRef("o/code", 8)
    record = {"labels": ["work"], "state": "closed"}
    facts = work_facts(part, record=record)

    def read():
        return _release_facts(app, facts, part.work_id, works.get(part.work_id))

    assert read() is facts
    works[part.work_id] = {"epic_wait": {"at": 1.0, "pulls": {"o/code#9": {"branch": "epic/7"}}}}
    assert read().release_wait == "epic/7" and "release of epic/7" in read().finish_held
    switched[0] = False  # the release turned off here: nothing would end the wait
    assert read() is facts
    switched[0] = True

    asked = NOW.timestamp()
    works[part.work_id] = {"check_open": {"at": asked, "pulls": ["o/code#20"]}}
    assert read().release_wait == "" and "no answer yet" in read().finish_held
    later = NOW + timedelta(days=1)  # a round that began after the ask
    assert _live_state(app, part.work_id, later).pending
    # Any recorded answer lets the owner finish it, an unproven one too (#4126).
    checks[part.work_id] = SimpleNamespace(
        result="not_live", line="", checked_at=NOW + timedelta(minutes=1)
    )
    assert read().finish_held == ""

    works[part.work_id] = {"live_deferred": True}
    assert "no answer yet" in read().finish_held, "one held back is still to be asked"
