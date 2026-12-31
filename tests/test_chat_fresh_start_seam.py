"""The deck chat's fresh start is told from a move to another account (#1667, #3403)."""

from __future__ import annotations

from agentdeck.chat_transcript import LegSwitch
from agentdeck.meta_chat import IDLE_RESET
from agentdeck.state import AppState


def test_a_deck_with_no_database_knows_of_no_fresh_start():
    assert AppState().chat_fresh_starts("claude_code:main:sid1") == {}


def test_only_the_idle_reset_is_a_fresh_start():
    def switch(reason):
        return LegSwitch(1, "main", "claude_code", "main", "claude_code", reason=reason)

    assert switch(IDLE_RESET).is_fresh_start
    assert not switch(None).is_fresh_start
