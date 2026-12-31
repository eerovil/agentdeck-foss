"""Cleanup may discard settled history, never an unfinished delivery fence."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agentdeck.providers import delivery
from agentdeck.providers.delivery import DeliverResult, DeliveryReceipts


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    # Replace only this module's clock, not Python's shared time module.
    monkeypatch.setattr(delivery, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def test_historical_ttl_name_matches_the_retry_horizon():
    assert delivery.DELIVERY_RECEIPT_TTL_S == delivery.DELIVERY_RETRY_HORIZON_S


def _settle(receipts, identity):
    receipts.finalize(identity, identity, DeliverResult(True, "queued", session_id="sid"))


def _pressure(receipts, clock, monkeypatch, kind):
    if kind == "age":
        clock[0] += delivery.DELIVERY_RETRY_HORIZON_S + 1
    else:
        monkeypatch.setattr(delivery, "DELIVERY_RECEIPT_CAP", 2)
    for index in range(3):
        clock[0] += 1
        _settle(receipts, f"later-{index}")


def _stage_historically(store, delivery_id, **fields):
    """A staged receipt as a pre-#2194 phase delivery left it on disk.

    Nothing prepares a staged receipt any more, but the ones already written still have to
    survive cleanup and reload exactly as before.
    """
    store[delivery_id].update(delivery_stage="prepared_before_write", **fields)


def test_sweep_expires_a_quiet_store_keeps_its_fences_and_waits_an_hour(clock):
    """A chat that went quiet gets no delivery to clean it, so the sweep must (#4143)."""
    quiet, busy = {}, {}
    _settle(DeliveryReceipts(quiet), "old")
    DeliveryReceipts(quiet).prepare("unfinished", "fingerprint", session_id=None)
    clock[0] += delivery.DELIVERY_RETRY_HORIZON_S + 1
    _settle(DeliveryReceipts(quiet), "recent")
    sweep = delivery.ReceiptSweep()
    quiet["old-too"] = {**quiet["recent"], "at": 0.0}

    sweep.run([DeliveryReceipts(quiet), DeliveryReceipts(busy)])
    assert set(quiet) == {"unfinished", "recent"}

    quiet["old-too"] = {**quiet["recent"], "at": 0.0}
    clock[0] += delivery.RECEIPT_SWEEP_INTERVAL_S - 1
    sweep.run([DeliveryReceipts(quiet)])
    assert "old-too" in quiet  # Not yet: every save must not walk every record.
    clock[0] += 1
    sweep.run([DeliveryReceipts(quiet)])
    assert "old-too" not in quiet


@pytest.mark.parametrize("kind", ["age", "count"])
@pytest.mark.parametrize("stage", ["legacy", "prepared", "writing"])
def test_unfinished_receipt_survives_cleanup_and_json_reload(clock, monkeypatch, kind, stage):
    store = {}
    receipts = DeliveryReceipts(store)
    receipts.prepare("pending", "fingerprint", session_id=None)
    if stage != "legacy":
        _stage_historically(store, "pending")
    if stage == "writing":
        assert receipts.begin_write("pending", "fingerprint", session_id="sid")
    original = deepcopy(store["pending"])

    _pressure(receipts, clock, monkeypatch, kind)
    assert store["pending"] == original
    reloaded = DeliveryReceipts(json.loads(json.dumps(store)))
    conflict = reloaded.lookup("pending", "different", live_session_id="sid")
    assert conflict.reason == "delivery_id_conflict"
    replay = reloaded.lookup("pending", "fingerprint", live_session_id="sid")
    if stage == "prepared":
        assert replay is None  # The same frozen request is safe to retry before I/O.
    else:
        assert replay.action == "uncertain"
        assert replay.session_id == "sid"


@pytest.mark.parametrize("kind", ["age", "count"])
@pytest.mark.parametrize("result", [
    DeliverResult(True, "uncertain", session_id="sid"),
    DeliverResult(False, "rejected", provider_write_state="unknown"),
])
def test_finalized_uncertainty_is_not_settled_history(
    clock, monkeypatch, kind, result
):
    store = {}
    receipts = DeliveryReceipts(store)
    receipts.finalize("pending", "fingerprint", result)
    original = deepcopy(store["pending"])
    _pressure(receipts, clock, monkeypatch, kind)
    assert store["pending"] == original
    assert receipts.lookup("pending", "fingerprint", live_session_id="sid") == result


@pytest.mark.parametrize("cap", [2, 4096])
def test_all_unfinished_store_keeps_new_fence_and_recent_completed_history(clock, monkeypatch, cap):
    monkeypatch.setattr(delivery, "DELIVERY_RECEIPT_CAP", cap)
    store = {
        f"pending-{i}": {"fingerprint": str(i), "session_id": "sid", "at": clock[0]}
        for i in range(cap + 1)
    }
    receipts = DeliveryReceipts(store)
    receipts.prepare("new", "new", session_id="sid")
    assert len(store) == cap + 2
    assert all(f"pending-{i}" in store for i in range(cap + 1))
    _settle(receipts, "new")
    assert receipts.lookup("new", "new", live_session_id="sid").action == "queued"
    assert len(store) == cap + 2


@pytest.mark.parametrize("timestamp", [None, "not-a-timestamp"])
def test_unfinished_receipt_does_not_need_an_age_to_remain_fenced(clock, timestamp):
    receipt = {"fingerprint": "frozen", "session_id": "sid"}
    if timestamp is not None:
        receipt["at"] = timestamp
    store = {"pending": receipt}
    receipts = DeliveryReceipts(store)
    _settle(receipts, "new")
    assert store["pending"] == receipt
    assert receipts.lookup("pending", "frozen", live_session_id="sid").action == "uncertain"


@pytest.mark.parametrize("accepted", [True, False])
def test_settled_receipts_keep_existing_ttl_boundary(clock, accepted):
    store = {}
    receipts = DeliveryReceipts(store)
    result = DeliverResult(accepted, "queued" if accepted else "rejected", session_id="sid")
    receipts.finalize("old", "old", result)
    clock[0] += delivery.DELIVERY_RETRY_HORIZON_S
    receipts.prepare("tick-1", "tick-1", session_id="sid")
    assert receipts.lookup("old", "old", live_session_id="sid") == result
    clock[0] += 0.1
    receipts.prepare("tick-2", "tick-2", session_id="sid")
    assert "old" not in store


def test_delivery_volume_cannot_shorten_the_retry_horizon(clock, monkeypatch):
    # The legacy cap is intentionally not a correctness boundary any more. A
    # burst larger than it must keep every still-retryable confirmed result.
    monkeypatch.setattr(delivery, "DELIVERY_RECEIPT_CAP", 2)
    store = {}
    receipts = DeliveryReceipts(store)
    for identity in ("first", "second", "third"):
        clock[0] += 1
        _settle(receipts, identity)
    assert set(store) == {"first", "second", "third"}
    assert receipts.lookup("first", "first", live_session_id="sid").action == "queued"


def test_volume_cleanup_happens_once_the_retry_horizon_expires(clock, monkeypatch):
    monkeypatch.setattr(delivery, "DELIVERY_RECEIPT_CAP", 1)
    store = {}
    receipts = DeliveryReceipts(store)
    _settle(receipts, "old")
    clock[0] += delivery.DELIVERY_RETRY_HORIZON_S + 1
    _settle(receipts, "new")
    assert set(store) == {"new"}


def test_confirmed_staged_success_can_expire(clock):
    store = {}
    receipts = DeliveryReceipts(store)
    receipts.prepare("done", "done", session_id="sid")
    _stage_historically(store, "done")
    assert receipts.begin_write("done", "done")
    receipts.finalize(
        "done", "done", DeliverResult(True, "queued", provider_write_state="started")
    )
    clock[0] += delivery.DELIVERY_RETRY_HORIZON_S + 1
    receipts.prepare("new", "new", session_id="sid")
    assert "done" not in store  # The copied write-stage alone does not mean uncertainty.


def test_only_explicit_clean_failure_can_forget_unfinished_receipt(clock):
    store = {}
    receipts = DeliveryReceipts(store)
    receipts.prepare("pending", "frozen", session_id="sid")
    clock[0] += delivery.DELIVERY_RETRY_HORIZON_S + 1
    receipts.prepare("new", "new", session_id="sid")
    assert not receipts.forget("pending", write_started=True)
    assert receipts.lookup("pending", "frozen", live_session_id="sid").action == "uncertain"
    assert receipts.forget("pending", write_started=False)
    assert receipts.lookup("pending", "frozen", live_session_id="sid") is None
