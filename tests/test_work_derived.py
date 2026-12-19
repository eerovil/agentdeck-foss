"""The text helpers left from the deck's own Work status (#2944, #5826)."""

from __future__ import annotations

from agentdeck.work_derived import first_sentence, question_sentence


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
