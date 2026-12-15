"""The front page's plain words for a Work's wait, and a parked Work's question (#2254)."""

from __future__ import annotations

import pytest

from agentdeck.work_wording import (
    QUESTION_LIMIT,
    blocked_reason,
    plain_reason,
    plain_words,
    question,
)


@pytest.mark.parametrize(
    ("reason", "plain"),
    [
        ("Review stalled: brought forward 3 times and still not merged — nothing here will move "
         "it again", "Not merged after 3 update rounds"),
        ("Review stalled: reviewed, up to date with its base, and still not merged",
         "Reviewed, up to date, not merged"),
        ("Review stalled: 13 commits behind its base, and GitHub would not merge the base in — "
         "most likely a conflict somebody has to resolve", "Conflicts with its base branch"),
        ("The reviewer doesn't watch Northwind/abacus",
         "No reviewer watches Northwind/abacus"),
        ("Reviewed at abc1234; ready for a person to decide", "Reviewed at abc1234 · your call"),
        ("the delivery never landed; an attempt's outcome is unknown", "The worker never started"),
        ("The card is in Needs More Info", "Waiting for your answer on the issue"),
        # issues#434: one line for several outputs, counted rather than named (#3720).
        ("Not merged: reviewed, up to date with its base, and still not merged on 2 of 2 pull "
         "requests", "Reviewed, up to date, not merged on 2 of 2 pull requests"),
        ("Not merged: reviewed, up to date with its base, and still not merged on 1 of 3 pull "
         "requests (+1 more)",
         "Reviewed, up to date, not merged on 1 of 3 pull requests (+1 more)"),
        # #2327's prefix: the stall is about the merge.
        ("Not merged: brought forward 3 times and still not merged — nothing here will move "
         "it again", "Not merged after 3 update rounds"),
        ("Not merged: 13 commits behind its base, and GitHub would not merge the base in — "
         "most likely a conflict somebody has to resolve", "Conflicts with its base branch"),
        # Anything the table does not know is shown as it is.
        ("Auto-merge is disabled", "Auto-merge is disabled"),
        ("", ""),
    ],
    ids=["brought-forward", "up-to-date", "conflict", "unwatched", "reviewed", "never-started",
         "needs-more-info", "grouped", "more", "new-brought-forward", "new-conflict", "unknown",
         "empty"],
)
def test_known_engine_sentences_become_plain(reason, plain):
    assert plain_reason(reason) == plain


@pytest.mark.parametrize(
    ("text", "asked"),
    [
        ("I checked the transfers.\n\nShould the **159 transfers** older than 30 days be "
         "cancelled, or flagged for a manual check?", "Should the 159 transfers older than 30 "
         "days be cancelled, or flagged for a manual check?"),
        ("Is this ok? Tell me which of `A` or `B` to take next?",
         "Tell me which of A or B to take next?"),
        ("The first batch is live on staging. Details follow.", ""),
        ("## Which one?\n- done", "Which one?"),
        ("", ""),
    ],
    ids=["last-question", "last-of-two", "no-question", "markdown", "empty"],
)
def test_the_question_is_what_the_worker_last_asked(text, asked):
    assert question(text) == asked


def test_a_long_question_is_cut_to_one_line():
    found = question("Why " + "x" * 400 + "?")
    assert len(found) == QUESTION_LIMIT and found.endswith("…")


# --- a Blocked card says what blocks it, and release parks read plainly (#2332) -------------

BAZAAR_230 = """Revalidated the database-host failure against current code and Sentry.

- Sentry currently has five related groups across unrelated request paths.

No code change or pull request was made.

Blocked on external DNS/database connectivity; the durable fix belongs in the production \
resolver/network or managed database service. If the error frequency rises, reopen.

Live session: https://example.test/sessions/x"""


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (BAZAAR_230, "external DNS/database connectivity"),
        (
            "**Blocked:** waiting for the Klarna API key. Then more.",
            "waiting for the Klarna API key",
        ),
        ("- Blocked by #12, which has to ship first.", "#12, which has to ship first"),
        ("Nothing blocks this; it is done.", ""),
        ("", ""),
    ],
    ids=["bazaar-230", "bold-colon", "bullet-by", "no-blocked-line", "empty"],
)
def test_the_block_reason_is_the_workers_own_blocked_line(text, reason):
    assert blocked_reason(text) == reason


def test_a_blocked_card_is_no_longer_called_a_question():
    assert plain_reason("The card is in Blocked") == "The card is in Blocked"
    assert plain_reason("The card is in Needs More Info") == "Waiting for your answer on the issue"


@pytest.mark.parametrize(
    ("reason", "plain"),
    [
        ("Auto-merge on `store#3369` is no longer armed on GitHub and its checks are not failing, "
         "so nothing will merge it. `/merge` again to re-arm.",
         "Auto-merge was switched off; merge again"),
        ("Auto-merge on `Northwind/store#3369` did not fire within the time limit — check GitHub "
         "before closing.", "Auto-merge did not fire in time; check GitHub"),
        ("**Production deploy failed.** The merge is on the base branch but the deploy did not "
         "go green; a broken production deploy needs a human.",
         "Merged; the production deploy failed"),
        ("**Production deploy failed.** The merge is on the base branch but the deploy did not "
         "go green; a broken production deploy needs a human.; AgentDeck is re-checking the "
         "deploy", "Merged; the production deploy failed; AgentDeck is re-checking the deploy"),
        (
            "Northwind/abacus#1953 conflicts with master",
            "Conflicts with master",
        ),
        # Every release park the engine writes, none naming a pull request (#3720).
        ("`o/store#9` was closed without merging — stopping.",
         "Its pull request was closed without merging"),
        ("`o/store#9` now conflicts with its base branch, and this release has already spent its "
         "repair attempt — this needs a human. Fix it and `/merge` again.",
         "Conflicts with its base branch; repair already spent"),
        ("CI on `o/store#9` went red after auto-merge was armed (`lint`), and this release has "
         "already spent its repair attempt — this needs a human. Fix it and `/merge` again.",
         "CI went red after auto-merge; repair already spent"),
        ("The repair worker finished without pushing a change, and `lint` on `o/store#9` is "
         "still failing. A check no code change can fix — a deploy service that wants outside "
         "authorization, say — needs a person. Fix it and `/merge` again.",
         "The repair changed nothing and checks still fail"),
    ],
    ids=["auto-merge-off", "auto-merge-timed-out", "deploy-failed", "deploy-failed-rechecking",
         "conflict", "closed", "conflict-spent", "ci-spent", "repair-unchanged"],
)
def test_release_parks_read_plainly(reason, plain):
    assert plain_reason(reason) == plain


def test_a_bazaar_277_report_gives_its_question():
    report = (
        "Investigated cancellation. Customers can cancel orders already sent to the warehouse.\n\n"
        "Should self-service cancellation be limited to `new` orders, with anything later "
        "going through support?\n\n<!-- ignored -->"
    )
    assert question(report).startswith("Should self-service cancellation be limited to new orders")


def test_a_chats_message_reads_as_plain_words_in_an_open_row():
    """The open Needs-you row's last message (#5341): no markdown marks, a heading or list
    item kept apart from the next line, a table's rule dropped, and cut to the limit."""
    said = (
        "I haven't opened the page itself.\n\n**What the page already does**\n"
        "- It's in the cloud, has a login\n- See [the docs](https://x.test) and `run.sh`\n"
        "| a | b |\n|---|---|\n| 1 | 2 |"
    )
    assert plain_words(said, 400) == (
        "I haven't opened the page itself. What the page already does · It's in the cloud,"
        " has a login · See the docs and run.sh · a | b · 1 | 2"
    )
    assert plain_words(said, 40) == "I haven't opened the page itself. What…"
    assert plain_words("", 40) == ""
    # Code keeps its own marks (review on #5348): inline code and a fenced block's lines.
    code = "Pass `**kwargs` to `src/**/*.py`.\n```\n# a comment\n- not a list\n```\nDone."
    assert plain_words(code, 200) == (
        "Pass **kwargs to src/**/*.py. # a comment · - not a list · Done."
    )
    # What is not a mark stays (helper checks on #5348): an issue number, C#, a dunder name.
    code = "#5341 is merged.\nUse C# and __init__.py, not my__var."
    assert plain_words(code, 200) == "#5341 is merged. Use C# and __init__.py, not my__var."
    # A code fence, an image, a horizontal rule; a wrapped sentence goes on; a list item in
    # lower case still stands apart.
    said = "See ![the plan](x.png)\n```python\nrun()\n```\n***\nI could not check the page\n"
    said += "it runs in the cloud.\n- one thing\n- another"
    assert plain_words(said, 200) == (
        "See the plan run() · I could not check the page it runs in the cloud. one thing · another"
    )
