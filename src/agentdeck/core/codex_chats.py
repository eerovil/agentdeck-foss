"""The runner's connection to one Codex account's chats (#6693).

``CodexAppServer`` speaks with the Codex service; this gives it the calls that the runner uses
for Claude too. A chat's worker key is its thread id. Nothing is kept here about old messages:
what an earlier runner was handing over, only the chat's own log can tell.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ..models import Account, ForkFrom, InjectResult
from ..providers.codex.appserver import BUSY, AppServerError, CodexAppServer
from ..providers.delivery import DeliverResult

log = logging.getLogger(__name__)

NOT_KNOWN = {"delivery_stage": "not known"}
ENDED = ("completed", "failed")


class CodexChats:
    """``client`` gets this object's callbacks, so it is made by a factory."""

    def __init__(
        self, account: Account, client: Callable[..., CodexAppServer], start_bypassed: bool = False,
        *, own_service: bool = True,
    ) -> None:  # fmt: skip
        self.account = account
        self.own_service = own_service  # else Codex is the runner's child and ends with it
        self.start_bypassed = start_bypassed  # a new chat of a person starts without the sandbox
        self.on_state_change: Callable[[str | None], None] = lambda _key: None
        self.set_aside: set[str] = set()  # Codex has no program of its own for each chat
        self._client = client(
            on_change=self._changed, on_reconnected=lambda: self.on_state_change(None)
        )
        # What became of this runner's own hand-overs, by the message's id.
        self._receipts: dict[str, dict[str, Any]] = {}
        # Each chat's running turn, and the one that was cut: its id and when it began.
        self._open: dict[str, tuple[str, float]] = {}
        self._cut: dict[str, tuple[str, float]] = {}

    # --- its life ----------------------------------------------------------

    async def reattach(self) -> None:
        await self._client.start()
        for thread in self._client.owned_threads():
            if self._client.active_turn(thread):
                self._changed(thread)

    async def settle_turns(self, working: Mapping[str, float]) -> None:
        """How the turns ended that ran when the last runner did, by chat and time."""
        self._client.adopt_owned(set(working))
        for thread, since in working.items():
            if turn := self._client.active_turn(thread):
                self._open[thread] = (turn, since)  # it began before this runner joined it
                continue
            if not self._client.owns(thread):
                continue
            turn = await self._client.read_turn(thread)
            if turn is None:
                continue  # nothing ever ran
            ended = turn.get("completedAt")  # whole seconds, and not every version gives it
            if turn.get("status") in ENDED:
                await self._client.recall_result(thread, since)
            elif not isinstance(ended, int) or ended >= int(since):
                self._cut[thread] = (str(turn["id"]), since)

    async def stop(self) -> None:
        """Let go. A service of its own and its turns go on."""
        await self._client.cancel_answers()
        await self._client.stop()

    async def collect_idle(self) -> None:
        await self._client.unload_idle()

    @property
    def connected(self) -> bool:
        return self._client.connected

    def cut_by_a_restart(self) -> list[str]:
        # Web-only research is not started from here, so a service of its own cuts nothing.
        return [] if self.own_service else list(self._open)

    def owed_lost_background(self) -> list[tuple[str, str, dict[str, Any]]]:
        return []

    def settle_lost_background(self, key: str, note: dict[str, Any]) -> None:
        """There is none."""

    def is_ending(self, _key: str) -> bool:
        return False

    def has_place(self, _key: str, *, spare: bool) -> bool:
        return True

    def _changed(self, thread: str) -> None:
        turn = self._client.active_turn(thread)
        if turn is not None:
            self._cut.pop(thread, None)
            if self._open.get(thread, ("",))[0] != turn:
                self._open[thread] = (turn, time.time())
        elif thread in self._open:
            ended, since = self._open.pop(thread)
            result = self._client.last_result(thread)
            if (
                result is not None
                and result[1] == "interrupted"
                and not self._client.was_stopped(thread, ended)
            ):
                self._cut[thread] = (ended, since)
        self.on_state_change(thread)

    # --- messages ----------------------------------------------------------

    async def create(
        self, given: str, asked: Mapping[str, Any], fork: ForkFrom | None
    ) -> InjectResult:
        """A new thread with nothing said in it. ``given`` counts as never written until it is
        handed over."""
        self._receipts[given] = {"action": "rejected"}
        limits = {name: asked.get(name) for name in ("sandbox", "model", "approval_policy")}
        try:
            return await self._client.create_thread(
                Path(asked["cwd"]), delegated=bool(asked.get("delegated")), role=asked.get("role"),
                session_token=asked.get("session_token"), fork_from=fork,
                web_only=bool(asked.get("web_only")), **limits,
            )  # fmt: skip
        except AppServerError as exc:
            return InjectResult(False, f"Codex did not make the chat: {exc}")

    def has_worker(self, key: str) -> bool:
        return self._client.owns(key)

    def has_live_worker(self, key: str) -> bool:
        return self._client.active_turn(key) is not None

    def delivery_receipt(self, _key: str, given: str) -> dict[str, Any]:
        return self._receipts.get(given, NOT_KNOWN)

    async def deliver(
        self, key: str, message: str, *, delivery_id: str, message_uuid: str,
        images: Sequence[Path] = (), effort: str | None = None, **_also: Any,
    ) -> DeliverResult:  # fmt: skip
        """The rest of what Claude is told says how to start a program, or who may."""
        writing = False

        def before_write() -> None:
            nonlocal writing
            writing = True

        self._receipts.pop(delivery_id, None)
        try:
            result = await self._client.hand_over(
                key, message, client_id=message_uuid, before_write=before_write,
                images=list(images), effort=effort,
            )  # fmt: skip
        except AppServerError as exc:
            if writing and exc.rpc_error is None:
                raise
            # Codex said no, or it could not be asked and may answer later.
            reason = str(exc) if exc.rpc_error is not None else BUSY
        except Exception as exc:
            if writing:
                raise
            reason = str(exc)
        except asyncio.CancelledError:
            if not writing:
                self._receipts[delivery_id] = {"action": "rejected"}
            raise
        else:
            if result.accepted:
                self._receipts[delivery_id] = {"action": "queued"}
                return DeliverResult(True, "queued", session_id=key)
            reason = result.reason or ""
        self._receipts[delivery_id] = {"action": "rejected"}
        return DeliverResult(False, "rejected", reason=reason, session_id=key)

    def forget(self, given: str) -> None:
        """The message's row says it now."""
        self._receipts.pop(given, None)

    def log_of(self, session: str) -> Path | None:
        found = list((self.account.root / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"))
        return max(found, key=lambda path: path.stat().st_mtime_ns, default=None)

    # --- the rest of what a person does ---------------------------------------

    async def answer(
        self, key: str, interaction_id: str, *, answers: dict[str, list[str]], decision: str | None
    ) -> DeliverResult:
        done = await self._client.answer(key, interaction_id, answers=answers, decision=decision)
        action = "answered" if done.accepted else "rejected"
        return DeliverResult(done.accepted, action, done.reason)

    async def interrupt(self, key: str) -> DeliverResult:
        done = await self._client.interrupt(key, by_person=True)
        return DeliverResult(done.accepted, "stopped" if done.accepted else "rejected", done.reason)

    async def stop_worker(self, key: str) -> DeliverResult:
        """The service holds many chats, so only this one's turn ends, and nothing follows it."""
        done = await self._client.interrupt(key)
        return DeliverResult(done.accepted, "stopped" if done.accepted else "rejected", done.reason)

    async def settings_now(self, key: str, switch: str) -> Any:
        """What switching ``switch`` off must put back, or None when Codex does not say."""
        if switch == "permission_prompts":
            return await self._client.current_approval_policy(key)
        return await self._client.current_permission_settings(key)

    async def switch(self, key: str, switch: str, enabled: bool, before: Any) -> DeliverResult:
        if switch == "permission_prompts":
            done = await self._client.set_permission_prompts(key, enabled, previous_policy=before)
        else:
            done = await self._client.set_bypass_permissions(key, enabled, previous_settings=before)
        return DeliverResult(done.accepted, "set" if done.accepted else "rejected", done.reason)

    async def set_model(self, key: str, **wanted: str | None) -> DeliverResult:
        done = await self._client.set_model(key, **wanted)
        return DeliverResult(done.accepted, "set" if done.accepted else "rejected", done.reason)

    # --- how the chats are ---------------------------------------------------

    def snapshot_of(self, keys) -> dict[str, dict[str, Any]]:
        """Like Claude's: ``turn_open_at`` with nothing live is a turn that was cut."""
        rows = {}
        for key in keys:
            if not self._client.owns(key):
                continue
            turn = self._client.active_turn(key)
            blocking = self._client.blocking_interaction(key)
            box = self._client.interaction(key)
            ended = self._client.last_result(key) or (0.0, "", "")
            _, since = self._open.get(key) or self._cut.get(key) or ("", 0.0)
            rows[key] = {
                "session_id": key,
                "live": turn is not None,
                "turn_active": turn is not None,
                "effective_activity": turn is not None,
                "background_agent_count": 0,
                "turn_open_at": since,
                "last_result_at": ended[0],
                "last_result_subtype": ended[1],
                "last_result_refusal": ended[2],
                "last_activity_at": time.time() if turn is not None else 0.0,
                "pending_interaction": asdict(blocking) if blocking is not None else None,
                "open_questions": asdict(box) if box is not None and blocking is None else None,
                "model": None,
                "effort": None,
                "permission_mode": None,
            }
        return rows

    def cut_of(self, key: str) -> tuple[str, float] | None:
        """The turn that nothing runs any more, and when it began."""
        return self._cut.get(key)
