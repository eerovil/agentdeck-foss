"""Managed reviews share one durable dispatch decision across web and services."""

import time

import pytest

from agentdeck import review_pool as rp
from agentdeck.models import PullRequestRef

ACCOUNT = "codex:test"
CODE = "owner/repo#7"
DESIGN = "design:owner/repo#3"


CLAUDE = "claude_code:test"


def on_claude(cfg):
    cfg.review.reviewer, cfg.review.pool_account = "claude", CLAUDE
    return cfg


def row_of(pool):
    return tuple(pool.rows("SELECT phase,account,policy FROM review_pool")[0])


# --- package runs (#5553 part 2) ---

HEAD = "ab" * 20
DIGEST = "d" * 64
ISSUE = "owner/repo#3"
WALK = "https://github.com/owner/repo/issues/3#issuecomment-11"
SNAPSHOT = "https://github.com/owner/repo/issues/3#issuecomment-10"
RECORD = dict(walkthrough=WALK, snapshot=SNAPSHOT, version="Acceptance v2")


@pytest.fixture
def built(monkeypatch):
    from agentdeck import review_package

    calls = []
    package = review_package.Package(review_package.PACKAGE, text="the package", record=RECORD)
    monkeypatch.setattr(review_package, "git", lambda *a: "f" * 40 + "\n")
    monkeypatch.setattr(review_package, "read_issue", lambda issue: ("facts", ""))

    def build(path, **kw):
        calls.append(kw)
        if isinstance(package.text, Exception):
            raise package.text
        return package

    monkeypatch.setattr(review_package, "build", build)
    return package, calls


PACKAGED = dict(
    model=rp.SOL,
    route="package",
    record=RECORD,
    evidence="complete",
    missing=[],
    cut=[],
    condense=[],
)


def _boom(issue):
    raise RuntimeError("down")


def grant(db, work):
    """One more review, as the owner allowed it before #5670 removed the button."""
    from agentdeck import review_limit

    limit = review_limit.decision(db.review_events(CODE))
    assert limit.stopped
    data = {"revision": limit.revision, "work": work}
    db.append_review_event(
        CODE, limit.head, review_limit.GRANT, "allow:" + limit.revision, time.time(), data
    )


def register_members(db, work, *members):
    refs = [PullRequestRef(repo, int(n), work) for repo, n in (p.split("#") for p in members)]
    assert db.register_chat_pull_requests("chat", ["chat"], refs)


