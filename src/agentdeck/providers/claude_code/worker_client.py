"""What the web knows and asks of one account's deck-owned Claude chats.

Their processes live in the runner. ``CoreClient`` (web/core_page.py) keeps the map of
sessions here current from what the runner saved, so the provider can light up
inject/steer/interrupt for the sessions the deck owns.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

import httpx

from ...models import (
    SNAPSHOT_KEEP_WARM_V1,
    SNAPSHOT_VOICE_DENY_V1,
    Account,
    ForkFrom,
    InjectResult,
    open_questions_id,
)
from ..runtime_socket_client import RuntimeSocketClient
from ..session_roles import SessionRole

log = logging.getLogger(__name__)

# A voice-mode wake waits at most this long for the runtime (#4360): the launch it
# asks for goes on there either way, and nothing waits on the answer.
WAKE_TIMEOUT_S = 10.0


class ClaudeWorkerClient(RuntimeSocketClient):
    _runtime_label = "the Claude runner"

    def __init__(
        self,
        account: Account,
        *,
        on_change: Callable[..., None] | None = None,
        on_session_token: Callable[[str, str], None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(account, transport=transport)
        self._on_change = on_change or (lambda *_: None)
        self._on_session_token = on_session_token or (lambda _token, _session_id: None)
        # session_id -> worker snapshot fields used by provider capabilities.
        self._owned: dict[str, dict] = {}
        # Live workers in the last snapshot, one still waiting for its session id included.
        self._live_workers = 0
        self._capabilities: frozenset[str] = frozenset()
        self.available = False
        # Whether the chats were read at all since this process started (#3487).
        self.answered = False

    @property
    def _base(self) -> str:
        return f"/claude/accounts/{self.account.label}"

    def owns(self, session_id: str) -> bool:
        return session_id in self._owned

    def worker_key(self, session_id: str) -> str | None:
        return self._key_for(session_id)

    def supports(self, capability: str) -> bool:
        return capability in self._capabilities

    def owned_session_ids(self) -> list[str]:
        return list(self._owned)

    def _key_for(self, session_id: str) -> str | None:
        entry = self._owned.get(session_id)
        return entry["key"] if entry else None

    def settings_for(self, session_id: str) -> tuple[str | None, str | None]:
        """The ``(model, effort)`` this owned worker was spawned with."""
        entry = self._owned.get(session_id) or {}
        model, effort = entry.get("model"), entry.get("effort")
        return (
            model if isinstance(model, str) and model else None,
            effort if isinstance(effort, str) and effort else None,
        )

    def cwd_for(self, session_id: str) -> str | None:
        entry = self._owned.get(session_id)
        cwd = entry.get("cwd") if entry else None
        return cwd if isinstance(cwd, str) else None

    def turn_active(self, session_id: str) -> bool:
        entry = self._owned.get(session_id)
        return bool(entry and entry["turn_active"])

    def turn_started_at(self, session_id: str) -> datetime | None:
        """When the runtime opened this chat's running turn, or None with no turn running.

        The stall clock of a turn starts here at the latest (#3110): a chat woken after a
        long idle has written nothing yet, and its newest transcript progress is the end of
        the turn before.
        """
        entry = self._owned.get(session_id)
        if not entry or not entry["turn_active"] or entry["turn_open_at"] <= 0.0:
            return None
        return datetime.fromtimestamp(entry["turn_open_at"], UTC)

    def effective_activity(self, session_id: str) -> bool:
        """Whether the outer turn or one of its native agents is still working."""
        entry = self._owned.get(session_id)
        return bool(entry and entry["effective_activity"])

    def live(self, session_id: str) -> bool:
        entry = self._owned.get(session_id)
        return bool(entry and entry["live"])

    def running_chats(self) -> int | None:
        """How many chats have a process now; None while the runtime does not answer (#5598)."""
        if not self.available:
            return None
        return self._live_workers

    def turn_cut_off(self, session_id: str) -> bool:
        """The chat's process is gone with a turn still owed: something cut it off.

        A turn opened and never answered, not ended on purpose since (#3008). The chat has
        not ended its turn; nothing it did can be judged as an ending.
        """
        entry = self._owned.get(session_id)
        if not entry or entry["live"] or entry["turn_open_at"] <= 0.0:
            return False
        closed = entry["turn_closed_at"]
        return not (
            closed > 0.0 and closed >= max(entry["last_delivery_at"], entry["turn_open_at"])
        )

    def turn_cut_off_at(self, session_id: str) -> float:
        """When the cut-off turn was last fed; ``0.0`` when the chat is not cut off (#3008)."""
        if not self.turn_cut_off(session_id):
            return 0.0
        entry = self._owned[session_id]
        return max(entry["turn_open_at"], entry["last_delivery_at"])

    def role(self, session_id: str) -> str | None:
        """The role this chat's worker was started with, or None."""
        entry = self._owned.get(session_id)
        role = entry.get("role") if entry else None
        return role if isinstance(role, str) and role else None

    def exit_reason(self, session_id: str) -> str:
        """Why this chat's worker process last died, or "" when unremarkable."""
        entry = self._owned.get(session_id)
        return entry.get("exit_reason", "") if entry else ""

    def exit_at(self, session_id: str) -> datetime | None:
        """When that death happened, or None: an older runtime does not say (#5204)."""
        entry = self._owned.get(session_id)
        stamp = entry.get("exit_at", 0.0) if entry else 0.0
        return datetime.fromtimestamp(stamp, UTC) if stamp else None

    def automatic_retry_at(self, session_id: str) -> datetime | None:
        entry = self._owned.get(session_id)
        value = entry.get("last_result_limit_reset_at", 0.0) if entry else 0.0
        if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError):
            return None

    async def deliver(
        self,
        key: str,
        message: str,
        *,
        cwd: str | None = None,
        fresh: bool = False,
        images: list[str] | None = None,
        model: str | None = None,
        effort: str | None = None,
        permission_mode: str | None = None,
        delivery_id: str | None = None,
        allow_over_budget: bool = False,
        require_idle: bool = False,
        expected_last_result_at: float | None = None,
        expected_session_id: str | None = None,
        delegated: bool = False,
        role: SessionRole | None = None,
        session_token: str | None = None,
        fork_from: ForkFrom | None = None,
        past_cap: bool = False,
    ) -> InjectResult:
        """Spawn primitive — addressed by the internal worker ``key`` because the
        session id does not exist until the runtime assigns one. Only
        ``start_session`` mints a key and calls this; follow-ups use ``send``."""
        payload = {
                "key": key,
                "message": message,
                "cwd": cwd,
                "fresh": fresh,
                "images": images or [],
                "model": model,
                "effort": effort,
                "permission_mode": permission_mode,
                "delivery_id": delivery_id,
                "allow_over_budget": allow_over_budget,
                "require_idle": require_idle,
                "delegated": delegated,
                "role": role,
                "session_token": session_token,
            }
        if expected_session_id is not None:
            payload["expected_session_id"] = expected_session_id
        if expected_last_result_at is not None:
            payload["expected_last_result_at"] = expected_last_result_at
        if fork_from is not None:
            payload["fork_session_id"] = fork_from.session_id
            payload["fork_at"] = fork_from.ref
        if past_cap:
            # A runtime from before #5598 ignores it and keeps the role's own rule.
            payload["past_cap"] = True
        return await self._post("deliver", payload)

    async def send(
        self,
        session_id: str,
        message: str,
        *,
        images: list[str] | None = None,
        delivery_id: str | None = None,
        allow_over_budget: bool = False,
    ) -> InjectResult:
        """Deliver a follow-up to an already-owned worker, addressed by session id."""
        key = self._key_for(session_id)
        if key is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        return await self.deliver(
            key,
            message,
            images=images,
            delivery_id=delivery_id,
            allow_over_budget=allow_over_budget,
            expected_session_id=session_id
            if (delivery_id or "").startswith("mac-runner:")
            else None,
        )

    async def keep_warm(
        self, session_id: str, message: str, *, delivery_id: str
    ) -> InjectResult:
        """Send the keep-warm ping to this chat's worker, running or stopped; the runtime
        decides whether it is written (#4737, #4752). It carries the session and the end
        of the last turn this client last saw, and is refused when either moved since.
        Sent only to a runtime that has the ping's own route."""
        entry = self._owned.get(session_id)
        if entry is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        if not self.supports(SNAPSHOT_KEEP_WARM_V1):
            return InjectResult(False, "the runtime has no keep-warm route yet")
        last_result_at = entry.get("last_result_at")
        if not isinstance(last_result_at, (int, float)) or last_result_at <= 0:
            return InjectResult(False, "this chat has finished no turn to keep warm")
        # No fence: a lost connection is not posted again. A ping is worth nothing late.
        return await self._post(
            "keep-warm",
            {
                "key": entry["key"],
                "message": message,
                "delivery_id": delivery_id,
                "expected_session_id": session_id,
                "expected_last_result_at": last_result_at,
            },
        )

    def turn_held(self, session_id: str) -> bool:
        """Whether the CLI is stuck on a prompt in this chat right now."""
        entry = self._owned.get(session_id)
        return bool(entry and isinstance(entry.get("pending_interaction"), dict))

    def pending_interaction(self, session_id: str) -> dict | None:
        """What the person is asked in this chat, normalized by the runtime.

        A permission prompt or a classifier block the CLI is stuck on comes first. Then
        the chat's open questions, which outlive the turn that asked them (#3451) and
        include the one a turn may be inside. An older runtime has no such list, so its
        live question is the answer.
        """
        entry = self._owned.get(session_id)
        if not entry:
            return None
        pending = entry.get("pending_interaction")
        pending = pending if isinstance(pending, dict) else None
        if pending is not None and pending.get("kind") != "question":
            return pending
        return entry.get("open_questions") or pending

    def pending_ids(self, session_id: str) -> set[str] | None:
        row = self._owned.get(session_id)
        if not row or "open_questions" not in row:
            return None
        return {
            box["id"]
            for box in (row["open_questions"], self.pending_interaction(session_id))
            if box and box.get("id")
        }

    def live_questions(self) -> dict[str, str]:
        """The question each chat's turn is inside now, as its request id by session id
        (#4927); empty from a runtime that cannot turn one down for voice mode."""
        if not self.supports(SNAPSHOT_VOICE_DENY_V1):
            return {}
        asked: dict[str, str] = {}
        for session_id, entry in self._owned.items():
            pending = entry.get("pending_interaction")
            if (
                isinstance(pending, dict)
                and pending.get("kind") == "question"
                and isinstance(pending.get("id"), str)
            ):
                asked[session_id] = pending["id"]
        return asked

    def forget_interaction(self, session_id: str, question_ids: Iterable[str]) -> None:
        """Take an answer held for the runner out of the copy kept here (#4106).

        The other open questions stay, under the id the runner would give them.
        """
        entry = self._owned.get(session_id)
        if not entry:
            return
        pending = entry.get("pending_interaction")
        blocked = isinstance(pending, dict) and pending.get("kind") != "question"
        entry["pending_interaction"] = None
        if not blocked:
            entry["open_questions"] = _without_questions(
                entry.get("open_questions"), set(question_ids)
            )
        self._on_change()

    async def prepare_spare(
        self,
        shape: str,
        key: str,
        *,
        session_token: str,
        cwd: str,
        model: str | None,
        effort: str | None,
        role: str | None = None,
    ) -> str:
        """Ask the runtime to keep a CLI booted for this kind of new chat (#3420).

        Answers the runtime's word for what it did, or ``""`` when it could not be
        asked. Nothing depends on the answer: a start that finds no spare is cold.
        """
        try:
            response = await self._client().post(
                f"{self._base}/spare",
                json={
                    "shape": shape,
                    "key": key,
                    "session_token": session_token,
                    "cwd": cwd,
                    "model": model,
                    "effort": effort,
                    # Only a Work spare names one, so the other shapes ask exactly as before.
                    **({"role": role} if role else {}),
                },
            )
            response.raise_for_status()
            state = response.json().get("state")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.debug("could not ask for a spare %s on %s: %s", shape, self.account.key, exc)
            return ""
        return state if isinstance(state, str) else ""

    async def wake_worker(self, session_id: str) -> str:
        """Ask the runtime to start this owned chat's process ahead of a voice-mode
        phrase (#4360). Answers the runtime's word for what it did, or ``""`` when this
        is no owned chat or the runtime could not be asked: the send then spawns cold."""
        key = self._key_for(session_id)
        if key is None:
            return ""
        try:
            response = await self._client().post(
                f"{self._base}/wake", json={"key": key}, timeout=WAKE_TIMEOUT_S
            )
            response.raise_for_status()
            state = response.json().get("state")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.debug("could not wake %s on %s: %s", key, self.account.key, exc)
            return ""
        return state if isinstance(state, str) else ""

    async def drop_spare(self, shape: str) -> str:
        """Ask the runtime to stop the CLI waiting for ``shape``; ``""`` if it could not."""
        try:
            response = await self._client().delete(
                f"{self._base}/spare", params={"shape": shape}
            )
            response.raise_for_status()
            state = response.json().get("state")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.debug("could not drop the spare %s on %s: %s", shape, self.account.key, exc)
            return ""
        return state if isinstance(state, str) else ""

    async def interrupt_key(self, key: str) -> InjectResult:
        """Interrupt the worker started under ``key``, before its session id is known."""
        return await self._post("interrupt", {"key": key})

    def bypass_permissions_on(self, session_id: str) -> bool:
        entry = self._owned.get(session_id)
        return bool(entry and entry.get("bypass_permissions"))

    def bypass_permissions_available(self, session_id: str) -> bool:
        entry = self._owned.get(session_id)
        return bool(entry and entry.get("bypass_permissions_available"))

    async def set_bypass_permissions(
        self, session_id: str, enabled: bool
    ) -> InjectResult:
        key = self._key_for(session_id)
        if key is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        return await self._post("bypass-permissions", {"key": key, "enabled": enabled})

    async def answer(
        self,
        session_id: str,
        interaction_id: str,
        *,
        answers: dict[str, list[str]],
        decision: str | None,
    ) -> InjectResult:
        key = self._key_for(session_id)
        if key is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        return await self._post(
            "answer",
            {
                "key": key,
                "interaction_id": interaction_id,
                "answers": answers,
                "decision": decision,
            },
        )

def _without_questions(box: object, closed: set[str]) -> dict | None:
    """A chat's open-questions box without ``closed``, or None when none are left."""
    if not isinstance(box, dict):
        return None
    left = [
        question
        for question in box.get("questions") or []
        if isinstance(question, dict) and question.get("id") not in closed
    ]
    if not left:
        return None
    return {
        **box,
        "id": open_questions_id(str(question.get("id")) for question in left),
        "questions": left,
    }


def _entry(key: str, worker: dict) -> dict:
    """What the web keeps of one worker in the runtime's picture."""
    pending = worker.get("pending_interaction")
    return {
        "key": key,
        "cwd": worker.get("cwd"),
        "live": bool(worker.get("live")),
        "turn_active": bool(worker.get("turn_active")),
        # Newer runtimes include Claude-native background agents
        # in effective activity. Fall back to the outer turn for
        # compatibility while the web and runtime restart apart.
        "effective_activity": bool(
            worker.get(
                "effective_activity", worker.get("turn_active")
            )
        ),
        "stalled": bool(worker.get("stalled")),
        # Why this chat's worker died, when the runtime could
        # name it (#1546). Older runtimes omit it; absent means
        # "nothing to say", never a wrong reason.
        "exit_reason": str(worker.get("exit_reason") or ""),
        "exit_at": _stamp(worker.get("exit_at")),
        "last_result_at": worker.get("last_result_at", 0.0),
        # The durable "owes an answer" marker revival reads, and the
        # stamps that can cancel it (#3008). Older runtimes omit them,
        # which reads as no cut-off turn.
        "turn_open_at": _stamp(worker.get("turn_open_at")),
        "turn_closed_at": _stamp(worker.get("turn_closed_at")),
        "last_delivery_at": _stamp(worker.get("last_delivery_at")),
        "last_result_limit_reset_at": worker.get(
            "last_result_limit_reset_at", 0.0
        ),
        "pending_interaction": pending if isinstance(pending, dict) else None,
        # Older runtimes omit it; then a question shows only while the
        # turn is inside it, as before #3451.
        "open_questions": (
            questions
            if isinstance(questions := worker.get("open_questions"), dict)
            else None
        ),
        "bypass_permissions": bool(worker.get("bypass_permissions")),
        # Older runtimes omit the field; absence means the switch
        # is simply not offered yet, never that it is on.
        "bypass_permissions_available": bool(
            worker.get("bypass_permissions_available")
        ),
        # What a side chat of this one starts on (#2485).
        "model": worker.get("model"),
        "effort": worker.get("effort"),
        # The role the deck started it with; ``work`` may move (#3362).
        "role": worker.get("role"),
    }


def _stamp(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0
