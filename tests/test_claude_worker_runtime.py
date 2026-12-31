"""HTTP surface for deck-owned Claude workers: runtime routes + web proxy."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from agentdeck.config import AppConfig
from agentdeck.runtime import create_runtime_app


@pytest.fixture
def artifact_runtime_app(tmp_path):
    """A runtime app with its worker state and command artifacts under tmp_path.

    Built in a fixture because building it opens four fresh SQLite files, which took
    over a second on a busy pod and failed the per-test cap, which times only the
    test body (#4920). The routes the tests call take milliseconds. The artifact store
    lives under `keyed_workers`, not `claude_workers`: left at its default it was this
    host's live store, whose lock the running deck's cleanup holds across a full scan.
    """
    cfg = AppConfig.model_validate(
        {
            "claude_workers": {"enabled": True, "state_dir": str(tmp_path / "workers")},
            "keyed_workers": {"state_dir": str(tmp_path / "keyed-workers")},
            "accounts": [{"provider": "claude_code", "label": "main", "config_dir": "~/.claude"}],
        }
    )
    app = create_runtime_app(cfg)
    assert app.state.command_artifacts.root.is_relative_to(tmp_path)
    return app


def test_per_account_overrides_merge_over_base():
    cfg = AppConfig.model_validate(
        {
            "claude_workers": {
                "enabled": True,
                "max_workers": 4,
                "permission_mode": "",
                "accounts": {
                    "alt": {"permission_mode": "bypassPermissions", "max_workers": 3},
                },
            },
            "accounts": [
                {"provider": "claude_code", "label": "main", "config_dir": "~/.claude"},
                {"provider": "claude_code", "label": "alt", "config_dir": "~/.claude2"},
            ],
        }
    )
    base = cfg.claude_workers.for_account("main")
    assert base.permission_mode == "" and base.max_workers == 4
    alt = cfg.claude_workers.for_account("alt")
    assert alt.permission_mode == "bypassPermissions" and alt.max_workers == 3
    # untouched fields inherit the base
    assert alt.state_dir == base.state_dir and alt.enabled is True


@pytest.mark.parametrize(
    "field,value",
    [("stall_after_s", -1), ("idle_after_s", -1), ("max_workers", 0)],
)
def test_per_account_overrides_validate_policy_ranges(field, value):
    with pytest.raises(ValidationError):
        AppConfig.model_validate(
            {"claude_workers": {"accounts": {"alt": {field: value}}}}
        )


async def test_command_artifact_runtime_route_checks_session_and_card(artifact_runtime_app):
    app = artifact_runtime_app
    store = app.state.command_artifacts
    now = datetime.now(UTC)
    captured = store.capture(
        context={
            "session_key": "claude_code:main:session-1",
            "worker_key": "repo#1484",
            "access_sha256": hashlib.sha256(b"opaque-session-token").hexdigest(),
            "policy": {
                "mode": "enforce",
                "artifact_slice_max_bytes": 8,
                "artifact_slice_call_limit": 2,
            },
        },
        command="printf private",
        stdout=b"private",
        stderr=b"",
        exit_code=0,
        term_signal=None,
        timed_out=False,
        started_at=now,
        finished_at=now,
    )
    artifact_id = captured.metadata["artifact_id"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as client:
        denied = await client.post(
            f"/command-artifacts/{artifact_id}/slice",
            json={
                "session_key": "claude_code:main:other",
                "card": "repo#1484",
                "session_token": "opaque-session-token",
                "stream": "stdout",
                "max_bytes": 7,
            },
        )
        allowed = await client.post(
            f"/command-artifacts/{artifact_id}/slice",
            json={
                "session_key": "claude_code:main:session-1",
                "card": "repo#1484",
                "session_token": "opaque-session-token",
                "stream": "stdout",
                "max_bytes": 7,
            },
        )
        denied_full = await client.post(
            f"/command-artifacts/{artifact_id}/full",
            json={
                "session_key": "claude_code:main:session-1",
                "card": "other#1",
                "session_token": "opaque-session-token",
            },
        )
        allowed_full = await client.post(
            f"/command-artifacts/{artifact_id}/full",
            json={
                "session_key": "claude_code:main:session-1",
                "card": "repo#1484",
                "session_token": "opaque-session-token",
            },
        )

    assert denied.status_code == 403
    assert allowed.json()["text"] == "private"
    assert denied_full.status_code == 403
    assert allowed_full.json()["stdout_base64"] == "cHJpdmF0ZQ=="
