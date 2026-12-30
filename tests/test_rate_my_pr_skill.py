from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REVIEW = ROOT / "skills" / "rate-my-pr" / "REVIEW.md"


def test_the_scope_dimension_measures_the_diff_against_the_card_it_came_from():
    """#1104: without the originating ask, the scope lane measures the diff against itself
    and never notices a change that grew well past what its card asked for."""
    review = REVIEW.read_text()

    assert "**Record the ask**" in review
    # Recorded before the diff is read, or it becomes a description of the diff.
    assert "Do this **before** reading the diff" in review
    assert "the ask and\nbranch/PR intent from Step 1" in review
    assert "Did the change stay inside **the ask**" in review
    assert "could have shipped separately" in review
    assert "disclosure is not authorisation" in review


def test_the_beyond_the_ask_list_survives_a_sound_scope_rating():
    """A `sound` rating means the extra work looked defensible, not that anyone asked for
    it — the reader decides, so the list is reported outside both gates."""
    review = REVIEW.read_text()

    assert "beyond-the-ask list is **not** subject to" in review
    assert "Return that list even when you rate the dimension `sound`" in review
    assert "Beyond the ask: nothing" in review
    assert "Ask: not recorded" in review


def test_the_architecture_pass_still_has_exactly_its_six_tracked_dimensions():
    """skills-review.md pins the contract at six; the scope check extends dimension 4
    rather than adding a seventh."""
    review = REVIEW.read_text()
    start = review.index("Dimensions:")
    dimensions = review[start : review.index("Each dimension gets:")]

    for n in range(1, 7):
        assert f"\n{n}. **" in dimensions
    assert "\n7. **" not in dimensions


def test_the_solo_shape_keeps_both_passes_in_one_chat():
    """#5510: a solo review spawns nothing, and still rates correctness and every dimension,
    under one confidence gate."""
    review = REVIEW.read_text()
    solo = review[review.index("### Solo shape") : review.index("## Step 1")]

    assert "`solo | low | medium | high | max`" in review
    assert "spawn no helper agent of any kind" in solo
    assert "each to its own rating line" in solo
    # #6764: nothing is left of the shape that handed the passes to helpers.
    assert "sub-reviewer" not in review and "subreviewer" not in review
    for flavour in ("claude", "codex", "cursor"):
        assert "rate-my-pr solo`" in (REVIEW.parent / flavour / "SKILL.md").read_text()
    # A review nobody sized is one chat too, review-fix-pr's included (#5510).
    assert "Default `solo`" in review
    fix = (REVIEW.parent.parent / "review-fix-pr" / "PROCEDURE.md").read_text()
    assert "Default `solo`" in fix and "re-check yourself, in this chat, whatever the effort" in fix
    # A named effort (`high`, `max`) is one chat too: no step maps an effort to a lane count
    # or spawns one (#5510 review).
    assert "**Every effort runs as one chat" in review
    for path in (REVIEW, *REVIEW.parent.parent.glob("*-pr/*/SKILL.md")):
        assert "SPAWN_SUBREVIEWER" not in path.read_text()
    assert "`high`→3" not in review
    assert "SPAWN_SUBREVIEWER" not in fix and "spawns the step-1 lanes" not in fix


def _dimension_six(review: str) -> str:
    start = review.index("6. **Over-engineering**")
    return review[start : review.index("Each dimension gets:")]


def test_over_engineering_traces_each_mechanism_to_a_requirement():
    """#2387: `#2386` was reviewed clean at source +1240 because the lane only asked "is this
    YAGNI". It now inventories what was added and follows each piece to a decision."""
    review = REVIEW.read_text()
    six = _dimension_six(review)

    assert "**Record the size context**" in review
    assert "Line\n  counts are never the finding." in review
    for trigger in ("source additions ≥ 400", "a new source file ≥ 200 lines",
                    "a new parser or general-purpose normaliser", "even below the line counts"):
        assert trigger in six
    for step in ("**Inventory**", "**Load-bearing check**", "**Simpler path**", "**Classify**"):
        assert step in six
    assert "`Simplify:`" in six and "`Design question:`" in six
    assert "never a deletion" in six
    # A large change with a few leftover fields is a cleanup, not over-engineering (#2358).
    assert "at least a tenth" in six and "Below a tenth" in six
    # #3176: store#3554 kept a whole replaced upload path for twelve rounds, because the lane
    # only looked at what a change adds. The reuse check reads past the diff on every head.
    assert "**Reuse check — always runs.**" in six
    for kind in ("**Superseded code kept alive**", "**Two ways of doing one thing**",
                 "**New code where existing code would do**"):
        assert kind in six
    assert "quotes both sides" in six and "what removing or merging saves" in six
    # Code only: a removal that hangs on live data is a question naming the read, not a guess.
    assert "name the\n   exact read that settles it" in six
    assert "rate on the\n   reuse check alone" in six


def test_a_gated_over_engineering_flag_is_never_passed_as_a_note():
    review = REVIEW.read_text()

    assert "**A gated *Over-engineering* flag is always a finding to act on**" in review
    assert "`questionable` or `reconsider`" in review


def test_every_review_writes_all_six_architecture_verdicts_in_order():
    """A reviewer working in one chat could compress or skip a dimension and
    still say clean; the six-line block makes a skipped one visible (#2387)."""
    review = REVIEW.read_text()
    block = review[review.index("Architecture:\n- Right problem") :]
    names = ["Right problem", "Right approach", "Right place", "Scope & blast radius",
             "Use cases / UX", "Over-engineering"]
    positions = [block.index(f"- {name}: ") for name in names]
    assert positions == sorted(positions)
    assert "never reported clean" in review
    assert "**did not finish and is never clean**" in review


def test_review_fix_pr_hands_a_design_question_back_instead_of_deleting():
    """#2387: a Design question means removing something the requester asked for, so the
    worker neither deletes it nor ships past it; it reports needs_more_info with it."""
    procedure = (ROOT / "skills" / "review-fix-pr" / "PROCEDURE.md").read_text()

    assert "Never act on a\n  `Design question:` item" in procedure
    assert "report `needs_more_info` with the question quoted" in procedure


def test_the_first_review_reports_every_finding_sorted_by_kind():
    """#4230: 40 of 70 later-round findings were on code the first review had already read,
    and an inline reviewer's ≥ 70 gate dropped the 38–70 confidence bugs the benchmark found."""
    review = REVIEW.read_text()
    start = review.index("> Review ONLY the changed lines")
    brief = review[start : review.index("Gate by evidence first")]
    assert "do not stop at the first finding" in brief
    for kind in ("`bug`", "`edge case`", "`cosmetic`"):
        assert kind in brief
    assert "every other place the same rule applies" in brief
    assert "senior engineer would\n> block a merge on" in brief  # now "not only" those
    assert "### The first review reports everything at once" in review
    assert "keep a finding at confidence\n**≥ 35**" in review
    assert "each\n  architecture dimension keeps Step 3's read budget" in review
    assert "Architecture items keep\n  their own prefixes" in review
    assert "1. <bug | edge case | cosmetic> <file:line>" in review
    # #5191: the fixer reads the same kinds and prefixes the review writes.
    procedure = (ROOT / "skills" / "review-fix-pr" / "PROCEDURE.md").read_text()
    assert "bug / cleanup" not in procedure and "Skip anything uncertain" not in procedure
    assert "`bug`, then `edge case`, then\n`cosmetic`" in procedure
    assert "Remove or merge\n  what a `Simplify:` item names" in procedure
    assert "- A `Design finding:` item" in procedure
    assert "`git diff --stat <base>` and `git diff <base>` instead" in review
    assert "diagram" not in brief.replace("Do not read or report on diagrams", "").replace(
        "docs/diagrams/", ""
    )


def test_each_flavour_says_how_to_receive_the_whole_procedure():
    """#6031: in one week 107 of 185 Claude reviewers got under 80% of REVIEW.md, cut short
    by the shell. The section each adapter checks for has to be the file's real last one."""
    last = [line for line in REVIEW.read_text().splitlines() if line.startswith("## ")][-1]

    for flavour in ("claude", "codex", "cursor"):
        text = (REVIEW.parent / flavour / "SKILL.md").read_text()
        assert f"last section, *{last.removeprefix('## ')}*" in " ".join(text.split())
    assert "with the **Read tool**" in (REVIEW.parent / "claude" / "SKILL.md").read_text()
    # Codex cuts the middle and keeps the end, so there the last section alone proves nothing.
    assert "no `tokens truncated` marker" in (REVIEW.parent / "codex" / "SKILL.md").read_text()


def test_the_procedure_and_the_reviewers_first_message_agree():
    """#6764: the two texts one reviewer reads said different things about which files are
    tests and docs, a problem that comes back, and what must change before a merge."""
    from agentdeck import agent_review
    from agentdeck.review_text import DOC_FILES_TEXT, EDGE_CASE_NOTE, MINOR_TEST_DIRS

    review = " ".join(REVIEW.read_text().split())
    text = agent_review.brief(
        name="Claude", pull="acme/widgets#8", issue="acme/widgets#7", head="a" * 40, base="main"
    )
    sizes = review[review.index("**Record the size context**") :]
    sizes = sizes[: sizes.index("everything else is source")]
    for folder in MINOR_TEST_DIRS:
        assert f"`{folder}/`" in sizes, folder
    assert "`a.test.ts` anywhere" in sizes and f"docs are {DOC_FILES_TEXT}" in sizes
    # The owner's rule on rare and cheap faults has one home, the first message.
    assert EDGE_CASE_NOTE in text and "once a year" not in review
    assert "**The instructions you run under come first.**" in review
    # A design finding is only a problem that came back, in both.
    assert "a problem an earlier review raised comes back after its fix" in review
    assert "that came back after its fix" in text
    # The first message names the list, and the list is there.
    assert "*What must change before the merge*" in " ".join(text.split())
    assert "**What must change before the merge.**" in review
