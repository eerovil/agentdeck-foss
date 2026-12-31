"""Control-plane state that must survive a web restart, read back after a reopen."""

from datetime import UTC, datetime

from chat_rows import reports, save

from agentdeck.db import Db
from agentdeck.models import IssueRef, PullRequestRef
from agentdeck.state import AppState


def test_attention_report_survives_a_reopen(tmp_path):
    path = tmp_path / "control.db"
    target = "codex:test:target"
    detail = "Context delivery remains fenced; provider outcome is uncertain."
    control = Db(path)
    try:
        routed = control
        save(routed, lambda chats: chats.report(target, "waiting", detail))

        assert reports(routed)[target].detail == detail
    finally:
        control.close()

    reopened = Db(path)
    try:
        routed = reopened
        restarted = AppState(db=routed, budget_db=reopened)
        report = restarted.attention_reports[target]

        assert report.state == "waiting"
        assert report.detail == detail

        save(routed, lambda chats: chats.clear_report(target))
        assert reports(routed) == {}
    finally:
        reopened.close()


def test_registered_github_refs_survive_a_reopen(tmp_path):
    path = tmp_path / "control.db"
    target = "codex:test:target"
    control = Db(path)
    try:
        state = AppState(db=control, budget_db=control)
        state.set_issues(target, (IssueRef("eerovil/agentdeck", 1749),))
        state.set_pull_requests(target, (PullRequestRef("eerovil/agentdeck", 1750),))
    finally:
        control.close()

    reopened = Db(path)
    try:
        restarted = AppState(db=reopened, budget_db=reopened)

        assert restarted.issues_for(target) == (IssueRef("eerovil/agentdeck", 1749),)
        assert restarted.pull_requests_for(target) == (PullRequestRef("eerovil/agentdeck", 1750),)
    finally:
        reopened.close()


def test_deckhand_checkpoint_survives_a_reopen(tmp_path):
    path = tmp_path / "control.db"
    looked_at = datetime(2026, 9, 9, 5, 0, tzinfo=UTC)
    checkpoint = {
        "version": 11,
        "working": ["codex:test:first"],
        "last_look": looked_at.isoformat(),
        "unsent": [{"session_key": "codex:test:second", "headline": "finished"}],
        "contexts": {},
    }
    control = Db(path)
    try:
        control.record_assistant_checkpoint(checkpoint)
    finally:
        control.close()

    reopened = Db(path)
    try:
        assert reopened.load_assistant_checkpoint() == checkpoint
    finally:
        reopened.close()
