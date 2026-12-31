"""What both providers share about a delivery, and its at-most-once receipts.

The runner guarantees each delivery to a worker is applied at most once, keyed by a
stable ``delivery_id`` (AGENTS.md). This module owns that guarantee as one value object
over a worker's durable receipt dict: it hides the fingerprint recipe, the
prepared-vs-finalized record shapes, retry-horizon pruning, and the uncertain-replay rule
behind a narrow interface.

It WRAPS the durable dict rather than owning it, so the on-disk state format
(``WorkerRecord.deliveries``, serialized by the host) stays byte-identical across
runtime restarts and rollbacks. The caller persists the dict after
``prepare``/``finalize``/``forget`` — the persist-before-write ordering is the
caller's to control, since only it knows when the child write happens.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# Claude Code (reproduced on 2.1.220) silently drops a prompt containing the
# bare word "Stuck?" from the request it sends. The CLI still writes the
# message to its own transcript, so the deck, the person, and the transcript
# all agree a question was asked while the model was handed nothing and
# answers "what would you like to work on?". It bites the message that opens
# a CLI process — a new chat, and every delivery that has to respawn an idle
# owned worker with --resume — which is most of what this deck sends.
# Narrow on purpose: "Broken?", "Stuck" without the question mark, lowercase
# "stuck?", "Stuck ?" and "aStuck?" all arrive intact.
DROPPED_BY_CLAUDE = re.compile(r"(?<!\w)Stuck\?")


def claude_refusal(text: str) -> str | None:
    """Why Claude Code would throw this text away unread, or None."""
    if DROPPED_BY_CLAUDE.search(text):
        return (
            "Claude Code drops a message containing “Stuck?” before the "
            "model sees it, so this would be answered blind. Reword it "
            "(“stuck?” in lower case gets through) and send again."
        )
    return None


# A caller may retry the same delivery ID for this long after a confirmed
# outcome. Every settled receipt must remain replayable for the whole horizon:
# delivery volume is not evidence that an older request can no longer retry.
#
# Keep the historical TTL name as an alias because configuration and external
# embedders already import it. The old count cap is also retained as a
# compatibility constant, but it no longer shortens the retry horizon.
DELIVERY_RETRY_HORIZON_S = 24 * 3600.0
DELIVERY_RECEIPT_TTL_S = DELIVERY_RETRY_HORIZON_S
DELIVERY_RECEIPT_CAP = 4096
# How often a worker host walks every record for expired receipts (#4143).
RECEIPT_SWEEP_INTERVAL_S = 3600.0


@dataclass
class DeliverResult:
    accepted: bool
    action: str  # spawned/revived/steered/queued/parked/released/stopped/rejected
    reason: str | None = None
    session_id: str | None = None
    provider_write_state: str = "not_started"
    delivery_stage: str | None = None
    provider_turn_id: str | None = None
    # The Work and Run the delivery belongs to, as durably recorded on its receipt (#2142).
    work_id: str | None = None
    run_id: str | None = None
    # Whether that receipt proves the session took part in the Run (`delivery_participated`).
    # Set only for a correlated delivery; None means nobody asked.
    run_participation: bool | None = None


_WRITE_MAY_HAVE_BEGUN = frozenset({"started", "unknown"})


def delivery_participated(outcome: Mapping[str, Any] | None) -> bool:
    """Did this delivery reach its session, as far as anything can prove? (#2142)

    The one rule for "a session took part in a Run". Every place that records or restores a
    ``session_run_bindings`` row asks it — the worker snapshot boot reconciliation reads, the
    runtime's answer, and the deck's fallback for an older runtime — so they cannot disagree.
    It reads a delivery receipt or a delivery result alike, because both carry the same fields:

    * still in flight (no ``action``): yes, unless it is ``prepared_before_write``, which
      provably never began its provider write;
    * a provider write that started or may have started: yes, whatever the answer says;
    * otherwise an accepted, non-rejected outcome: yes; a rejection: no.

    An uncertain write counts: the fence treats it as delivered, and so does this.
    """
    if not isinstance(outcome, Mapping):
        return False
    action = outcome.get("action")
    if not action:
        return outcome.get("delivery_stage") != "prepared_before_write"
    if outcome.get("provider_write_state") in _WRITE_MAY_HAVE_BEGUN:
        return True
    return outcome.get("accepted", True) is not False and action != "rejected"


@dataclass(frozen=True)
class DeliveryCorrelation:
    """Which Work and which Run one delivery belongs to (#2142).

    Machine metadata only: it is frozen onto the delivery receipt before any provider write,
    replayed with it, and never rendered into what the model reads. ``run_id`` is the poller
    generation that dispatched it; ``work_id`` is the source-derived id of #2140. It is not
    part of the request fingerprint, so a receipt written before it existed still matches.
    """

    work_id: str
    run_id: str

    @classmethod
    def of(cls, work_id: str | None, run_id: str | None) -> DeliveryCorrelation | None:
        """Both ids, or None: half a correlation is no correlation."""
        if work_id and run_id:
            return cls(str(work_id), str(run_id))
        return None

    @classmethod
    def from_receipt(cls, receipt: dict[str, Any] | None) -> DeliveryCorrelation | None:
        if not isinstance(receipt, dict):
            return None
        return cls.of(receipt.get("work_id"), receipt.get("run_id"))

    def stamp(self, receipt: dict[str, Any]) -> None:
        receipt["work_id"] = self.work_id
        receipt["run_id"] = self.run_id

    @staticmethod
    def snapshot_fields(receipts: DeliveryReceipts) -> dict[str, str | None]:
        """The worker snapshot's view of a key's current Work and Run (#2142).

        ``run_session_id`` is the session that delivery landed on, from its own receipt, which
        is not always the worker's current session: a later uncorrelated delivery may have
        moved the key since, and binding that session to this Run would be a false fact.
        """
        current = receipts.current_correlation()
        if current is None:
            return {
                "work_id": None,
                "run_id": None,
                "run_session_id": None,
                "run_delivery_id": None,
            }
        delivery_id, correlation, session_id = current
        return {
            "work_id": correlation.work_id,
            "run_id": correlation.run_id,
            "run_session_id": session_id,
            "run_delivery_id": delivery_id,
        }


class DeliveryReceipts:
    """The at-most-once fence for one worker key, over its durable receipt dict."""

    def __init__(self, store: dict[str, dict[str, Any]]) -> None:
        self._store = store

    @staticmethod
    def fingerprint(
        message: str,
        *,
        cwd: str | None,
        fresh: bool,
        images: list[str],
        model: str | None,
        effort: str | None,
        permission_mode: str | None,
        allow_over_budget: bool = False,
        target: str | None = None,
        operation: str | None = None,
        require_idle: bool = False,
        require_active: bool = False,
        command_artifacts: dict[str, Any] | None = None,
        fork: str | None = None,
        keep_warm: bool = False,
    ) -> str:
        payload_data = {
            "message": message,
            "cwd": cwd,
            "fresh": fresh,
            # Uploaded images land at a fresh random path on every request
            # (uploads.py: mkdtemp + token_hex), so the *paths* differ across a
            # legitimate retry of the same logical delivery and would falsely
            # trip delivery_id_conflict. Fingerprint the stable count instead.
            "images": len(images),
            "model": model,
            "permission_mode": permission_mode,
        }
        # Keep the legacy fingerprint byte-identical when effort is absent so
        # receipts written before this field existed still deduplicate safely.
        if effort is not None:
            payload_data["effort"] = effort
        if allow_over_budget:
            payload_data["allow_over_budget"] = True
        # No role is part of the fingerprint: every role keeps the pre-role one, so
        # receipts written before roles existed still deduplicate. The one role that
        # was fenced here, the poller's ``kanban``, went in #3741.
        if require_idle:
            payload_data["require_idle"] = True
        if keep_warm:
            payload_data["keep_warm"] = True
        if require_active:
            payload_data["require_active"] = True
        if target is not None:
            payload_data["target"] = target
        if operation is not None:
            payload_data["operation"] = operation
        if command_artifacts:
            payload_data["command_artifacts"] = command_artifacts
        if fork is not None:
            # A side chat cut at another line is a different start (#2485).
            payload_data["fork"] = fork
        payload = json.dumps(
            payload_data,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def lookup(
        self,
        delivery_id: str | None,
        fingerprint: str,
        *,
        live_session_id: str | None,
        correlation: DeliveryCorrelation | None = None,
    ) -> DeliverResult | None:
        """The cached outcome for ``delivery_id``, or None to deliver normally.

        None → no id or no receipt. A fingerprint mismatch is a
        ``delivery_id_conflict`` rejection. A finalized receipt (carries an
        ``action``) replays its original result. A prepared-only receipt means a
        prior attempt persisted the fence and then wrote — or was killed around
        the write — without confirming; at-most-once forbids writing again, so it
        surfaces as ``uncertain``, preferring the live session id (frozen None for
        a fresh spawn) so the replay still points at a resumable session.

        Correlation (#2142) is checked after the fingerprint and never enters it. A
        receipt already naming another Work or Run refuses as
        ``delivery_correlation_conflict`` before anything can reach the provider. A
        receipt written before correlation existed is given one by
        ``adopt_correlation``, which the host calls — and persists — first. Every
        replay carries the correlation the receipt holds, not the caller's.
        """
        if not delivery_id:
            return None
        receipt = self._store.get(delivery_id)
        if receipt is None:
            return None
        if receipt.get("fingerprint") != fingerprint:
            return DeliverResult(False, "rejected", reason="delivery_id_conflict")
        stored = DeliveryCorrelation.from_receipt(receipt)
        if correlation is not None and stored is not None and stored != correlation:
            return DeliverResult(False, "rejected", reason="delivery_correlation_conflict")
        action = receipt.get("action")
        if action:
            return DeliverResult(
                bool(receipt.get("accepted", True)),
                str(action),
                reason=receipt.get("reason"),
                session_id=receipt.get("session_id"),
                **self._metadata(receipt),
            )
        # A new staged receipt proves the provider write call never began. Returning
        # ``None`` permits only this same id/fingerprint to retry its frozen payload.
        # Legacy prepared receipts have no stage and remain uncertain/fenced.
        if receipt.get("delivery_stage") == "prepared_before_write":
            return None
        return DeliverResult(
            True,
            "uncertain",
            session_id=live_session_id or receipt.get("session_id"),
            provider_write_state="unknown",
            **self._metadata(receipt, include_write_state=False),
        )

    def adopt_correlation(
        self,
        delivery_id: str | None,
        fingerprint: str,
        correlation: DeliveryCorrelation | None,
    ) -> bool:
        """Give a receipt written before #2142 the incoming correlation, without resending.

        Only the same request (same fingerprint) adopts, and only a receipt holding no
        correlation of its own. True means the store changed and the caller MUST persist it
        before answering, or a restart forgets which Work and Run the delivery belonged to.
        """
        if not delivery_id or correlation is None:
            return False
        receipt = self._store.get(delivery_id)
        if (
            receipt is None
            or receipt.get("fingerprint") != fingerprint
            or DeliveryCorrelation.from_receipt(receipt) is not None
        ):
            return False
        correlation.stamp(receipt)
        return True

    @staticmethod
    def _metadata(
        receipt: dict[str, Any], *, include_write_state: bool = True
    ) -> dict[str, Any]:
        fields = (
            "delivery_stage",
            "provider_turn_id",
            "work_id",
            "run_id",
        )
        result = {name: receipt[name] for name in fields if name in receipt}
        if include_write_state and "provider_write_state" in receipt:
            result["provider_write_state"] = receipt["provider_write_state"]
        return result

    def prepare(
        self,
        delivery_id: str | None,
        fingerprint: str,
        *,
        session_id: str | None,
        correlation: DeliveryCorrelation | None = None,
        staged: bool = False,
    ) -> None:
        """Arm the fence with a durable prepared receipt. The caller MUST persist
        the store before writing to the child, so a crash in the write→confirm
        window replays as uncertain instead of re-delivering. The correlation is
        frozen here, with the fence, so it is durable before provider I/O (#2142).
        ``staged``: the caller also persists after ``begin_write``, so that a crash
        before it reads as never written (#6692)."""
        if not delivery_id:
            return
        receipt = {
            "fingerprint": fingerprint,
            "session_id": session_id,
            "at": time.time(),
        }
        # A same-id retry of a receipt that provably wrote nothing keeps what it was
        # already frozen under unless the caller names its own.
        frozen = correlation or DeliveryCorrelation.from_receipt(self._store.get(delivery_id))
        if frozen is not None:
            frozen.stamp(receipt)
        if staged:
            receipt["delivery_stage"] = "prepared_before_write"
        self._store[delivery_id] = receipt
        self._prune()

    def begin_write(
        self,
        delivery_id: str | None,
        fingerprint: str,
        *,
        session_id: str | None = None,
    ) -> bool:
        """Persist the last fence before provider I/O may begin."""
        if not delivery_id:
            return False
        receipt = self._store.get(delivery_id)
        if (
            receipt is None
            or receipt.get("fingerprint") != fingerprint
            or receipt.get("delivery_stage") != "prepared_before_write"
        ):
            return False
        receipt["delivery_stage"] = "write_may_have_started"
        if session_id is not None:
            receipt["session_id"] = session_id
        receipt["at"] = time.time()
        return True

    def finalize(
        self, delivery_id: str | None, fingerprint: str, result: DeliverResult
    ) -> None:
        """Clear the fence into a replayable finalized receipt. Caller persists."""
        if not delivery_id:
            return
        previous = self._store.get(delivery_id, {})
        receipt: dict[str, Any] = {
            "fingerprint": fingerprint,
            "action": result.action,
            "session_id": result.session_id,
            "at": time.time(),
        }
        for name in (
            "delivery_stage",
            "provider_turn_id",
            "work_id",
            "run_id",
        ):
            if name in previous:
                receipt[name] = previous[name]
        if result.delivery_stage is not None:
            receipt["delivery_stage"] = result.delivery_stage
        optional = {
            "accepted": result.accepted if not result.accepted else None,
            "reason": result.reason,
            "provider_write_state": (
                result.provider_write_state
                if result.provider_write_state != "not_started"
                else None
            ),
            "provider_turn_id": result.provider_turn_id,
        }
        receipt.update(
            {key: value for key, value in optional.items() if value is not None}
        )
        self._store[delivery_id] = receipt
        self._prune()

    def forget(self, delivery_id: str | None, *, write_started: bool) -> bool:
        """Drop a prepared receipt whose write CLEANLY failed (nothing sent), so
        the same id may be retried. Refuses — keeps the fence, returns False —
        when ``write_started`` is True: an uncertain write must never be re-armed
        as a fresh send. Returns True when a receipt was dropped (caller persists).
        """
        if write_started or not delivery_id:
            return False
        return self._store.pop(delivery_id, None) is not None

    def current_correlation(
        self,
    ) -> tuple[str, DeliveryCorrelation, str | None] | None:
        """This key's most recent correlated delivery still on record, as
        ``(delivery_id, correlation, session_id)``."""
        latest: tuple[float, str, DeliveryCorrelation, str | None] | None = None
        for delivery_id, receipt in self._store.items():
            correlation = DeliveryCorrelation.from_receipt(receipt)
            if correlation is None or not delivery_participated(receipt):
                continue
            at = float(receipt.get("at") or 0.0)
            if latest is None or at >= latest[0]:
                session_id = receipt.get("session_id")
                latest = (at, delivery_id, correlation, session_id or None)
        return latest[1:] if latest is not None else None

    def expire_settled(self) -> None:
        """Drop settled history past the retry horizon, with no delivery in hand."""
        self._prune()

    def _prune(self) -> None:
        """Expire settled history only after the retry horizon has passed.

        A response can be finalized yet still report uncertainty or a required
        same-delivery retry. Keep those records indefinitely until reconciliation.
        Confirmed results are disposable only after the full retry horizon: a
        burst of newer deliveries must never turn an otherwise valid retry into a
        fresh provider write.
        """
        now = time.time()
        for did, receipt in tuple(self._store.items()):
            if (
                receipt.get("action")
                and receipt["action"] != "uncertain"
                and receipt.get("provider_write_state") != "unknown"
                and now - float(receipt.get("at", 0.0)) > DELIVERY_RETRY_HORIZON_S
            ):
                self._store.pop(did, None)


class ReceiptSweep:
    """Expires old receipts on every record of a worker host, at most once an hour.

    A delivery only cleans its own record, so a chat that went quiet kept its receipts
    for good, and the host rewrites all of them on each state change: 96% of the bytes
    in the receipts of the live state files were past the horizon, in files rewritten
    several times a minute (#4143). The rule is ``DeliveryReceipts._prune``'s, unchanged.
    """

    def __init__(self) -> None:
        self._next_at = 0.0

    def run(self, stores: Iterable[DeliveryReceipts]) -> None:
        now = time.time()
        if now < self._next_at:
            return
        self._next_at = now + RECEIPT_SWEEP_INTERVAL_S
        for receipts in stores:
            receipts.expire_settled()
