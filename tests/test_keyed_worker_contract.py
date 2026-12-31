"""The at-most-once replay of a Claude worker's deliveries, by their receipts."""

from __future__ import annotations

import inspect

from worker_harness import claude_harness, settle

KEY = "owner/repo#12"


def test_deliver_never_defaults_the_trust_level(tmp_path):
    # `delegated` resolves to the role deciding whether a session may spawn
    # sub-agents, so every caller states it: keyword-only and required.
    harness = claude_harness(tmp_path)
    parameter = inspect.signature(type(harness.host).deliver).parameters["delegated"]

    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


# --- the at-most-once replay spine -----------------------------------------


async def test_delivery_id_rejects_conflicting_payload(tmp_path):
    # Reusing one delivery id for a different message is a caller bug, not a
    # retry: accepting it would let the second payload hide behind the first
    # id's fence and never be delivered at all.
    harness = claude_harness(tmp_path)
    await harness.host.deliver(
        KEY, "start", cwd=harness.cwd, delivery_id="attempt-1", delegated=False
    )
    await settle()

    conflict = await harness.host.deliver(
        KEY, "different", cwd=harness.cwd, delivery_id="attempt-1", delegated=False
    )

    assert not conflict.accepted
    assert conflict.reason == "delivery_id_conflict"
    assert harness.writes == ["start"]
    await harness.stop()


async def test_idle_delivery_rejects_a_changed_worker_version(tmp_path):
    harness = claude_harness(tmp_path)
    await harness.host.deliver(
        KEY, "start", cwd=harness.cwd, delivery_id="d1", delegated=False
    )
    await settle()

    changed = await harness.host.deliver(
        KEY,
        "continue",
        delivery_id="d2",
        require_idle=True,
        expected_last_result_at=99.0,
        delegated=True,
    )

    assert not changed.accepted
    assert changed.reason == "worker_changed"
    assert harness.writes == ["start"]
    await harness.stop()


async def test_receipt_is_persisted_before_the_child_write(tmp_path):
    # The fence must be durable *before* the message reaches the child, so a
    # crash in the write→confirm window replays as already-handled instead of
    # re-delivering. Snapshot the on-disk receipt at the moment of the write.
    harness = claude_harness(tmp_path)
    seen_at_write: list[dict | None] = []
    harness.write_hooks.append(
        lambda: seen_at_write.append(harness.persisted_receipts(KEY).get("d1"))
    )

    result = await harness.host.deliver(
        KEY, "go", cwd=harness.cwd, delivery_id="d1", delegated=False
    )
    await settle()

    assert result.accepted
    # A receipt was already durable at write time, in the *prepared* state.
    assert seen_at_write and seen_at_write[0] is not None
    assert seen_at_write[0].get("fingerprint")
    assert "action" not in seen_at_write[0]
    # After success it is finalized with the real action, ready to replay.
    assert harness.receipts(KEY)["d1"]["action"] == result.action
    await harness.stop()


async def test_delivery_receipts_are_time_bounded_not_fifo_64(tmp_path):
    # Receipts are pruned by age with a high count backstop. Under the old
    # 64-entry FIFO, a delivery id retried after enough intervening work found
    # no record and silently re-executed.
    harness = claude_harness(tmp_path)
    first = await harness.host.deliver(
        KEY, "m0", cwd=harness.cwd, delivery_id="d0", delegated=False
    )
    assert first.accepted
    await settle()
    for i in range(1, 70):
        followup = await harness.host.deliver(
            KEY, f"m{i}", cwd=harness.cwd, delivery_id=f"d{i}", delegated=False
        )
        assert followup.accepted
    writes = len(harness.writes)
    assert writes == 70  # every one of them really reached the child

    assert "d0" in harness.receipts(KEY)  # still remembered, 69 deliveries later
    replay = await harness.host.deliver(
        KEY, "m0", cwd=harness.cwd, delivery_id="d0", delegated=False
    )

    assert replay == first  # the cached original result, not a fresh delivery
    assert len(harness.writes) == writes
    await harness.stop()


async def test_uncertain_replay_reports_live_session_id(tmp_path):
    # A fresh spawn's receipt is frozen at prepare time, before the session
    # exists. Left prepared-but-unconfirmed (a crash before finalize), its
    # uncertain replay must point at the now-live session so the caller can
    # still reach the work it may have started — not at the stale None.
    harness = claude_harness(tmp_path)
    await harness.host.deliver(
        KEY, "go", cwd=harness.cwd, fresh=True, delivery_id="act-3", delegated=False
    )
    await settle()
    record = harness.record(KEY)
    assert record.session_id
    receipt = harness.receipts(KEY)["act-3"]
    receipt.pop("action", None)  # simulate prepared-but-unconfirmed
    receipt["session_id"] = None  # frozen before the session existed
    writes = len(harness.writes)
    assert writes == 1

    replay = await harness.host.deliver(
        KEY, "go", cwd=harness.cwd, fresh=True, delivery_id="act-3", delegated=False
    )

    assert replay.action == "uncertain"
    assert replay.session_id == record.session_id  # live session, not None
    assert len(harness.writes) == writes  # and nothing was written a second time
    await harness.stop()


async def test_finalized_receipt_replays_across_a_runtime_restart(tmp_path):
    # The fence lives in the host's persisted state, so a restarted runtime that
    # retries an in-flight delivery id replays the original result rather than
    # starting the work again.
    harness = claude_harness(tmp_path)
    first = await harness.host.deliver(
        KEY, "start", cwd=harness.cwd, delivery_id="attempt-1", delegated=False
    )
    assert first.accepted
    await settle()
    await harness.stop()

    harness.reload()
    replay = await harness.host.deliver(
        KEY, "start", cwd=harness.cwd, delivery_id="attempt-1", delegated=False
    )

    assert replay == first
    assert harness.writes == ["start"]
    await harness.stop()
