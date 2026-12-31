"""What the web knows and asks of one account's Codex chats."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import httpx

from ...models import (
    Account,
    ForkFrom,
    InjectResult,
    PendingInteraction,
    open_questions_id,
)
from ..runtime_socket_client import RuntimeSocketClient, runtime_socket_path

__all__ = ["CodexRuntimeClient", "runtime_socket_path"]


def _without_questions(
    interaction: PendingInteraction | None, closed: set[str]
) -> dict[str, Any] | None:
    """A dismissible box without ``closed``, as the runtime publishes it; else None."""
    if interaction is None or not interaction.dismissible:
        return None
    kept = tuple(question for question in interaction.questions if question.id not in closed)
    if not kept or not closed:
        return None
    return asdict(
        replace(
            interaction,
            id=open_questions_id(question.id for question in kept),
            questions=kept,
        )
    )


def _interaction(raw: object) -> PendingInteraction | None:
    """The runtime publishes ``asdict(PendingInteraction)`` over the socket; the
    model owns the inverse (and honours ``multiselect``, which this used to drop)."""
    return PendingInteraction.from_dict(raw)


class CodexRuntimeClient(RuntimeSocketClient):
    """``CoreCodex`` (web/core_page.py) fills ``_state`` from what the runner saved."""

    _runtime_label = "the Codex runner"

    def __init__(
        self,
        account: Account,
        *,
        on_change: Callable[[str], None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(account, transport=transport)
        self._on_change = on_change or (lambda _thread_id: None)
        self._refresh_lock = asyncio.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._capabilities: frozenset[str] = frozenset()

    def owns(self, thread_id: str) -> bool:
        return thread_id in self._state

    def supports(self, capability: str) -> bool:
        return capability in self._capabilities

    def owned_thread_ids(self) -> frozenset[str]:
        """Stable identity union for scans whose ordinary rollout list is capped."""
        return frozenset(self._state)

    def active_turn(self, thread_id: str) -> str | None:
        value = self._state.get(thread_id, {}).get("active_turn")
        return value if isinstance(value, str) else None

    def thread_status(self, thread_id: str) -> str:
        value = self._state.get(thread_id, {}).get("status")
        return value if isinstance(value, str) else "notLoaded"

    def interaction(self, thread_id: str) -> PendingInteraction | None:
        return _interaction(self._state.get(thread_id, {}).get("interaction"))

    def pending_ids(self, thread_id: str) -> set[str] | None:
        ids = self._state.get(thread_id, {}).get("pending_ids")
        return set(ids) if isinstance(ids, list) else None

    def forget_interaction(self, thread_id: str, question_ids: Iterable[str] = ()) -> None:
        """Take an answer held for the runtime out of the copy kept here (#4106).

        A box of open async questions (#5400) loses only the questions the answer
        closed, under the id the runtime would give the rest; any other box goes whole.
        """
        thread = self._state.get(thread_id)
        if thread is None:
            return
        thread["interaction"] = _without_questions(
            _interaction(thread.get("interaction")), set(question_ids)
        )
        self._on_change(thread_id)

    def permission_prompts_allowed(self, thread_id: str) -> bool:
        return bool(self._state.get(thread_id, {}).get("permission_prompts"))

    def permission_prompts_available(self, thread_id: str) -> bool:
        return bool(self._state.get(thread_id, {}).get("permission_prompts_available"))

    def bypass_permissions_on(self, thread_id: str) -> bool:
        return bool(self._state.get(thread_id, {}).get("bypass_permissions"))

    def bypass_permissions_available(self, thread_id: str) -> bool:
        return bool(self._state.get(thread_id, {}).get("bypass_permissions_available"))

    def role(self, thread_id: str) -> str | None:
        value = self._state.get(thread_id, {}).get("role")
        return value if isinstance(value, str) else None

    async def start_thread(
        self,
        cwd: Path,
        message: str,
        *,
        images: list[Path] | None = None,
        sandbox: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        approval_policy: str | None = None,
        delegated: bool = False,
        role: str | None = None,
        session_token: str | None = None,
        fork_from: ForkFrom | None = None,
        web_only: bool = False,
    ) -> InjectResult:
        if web_only:
            # Its own route (#4381): a runtime that predates the lock answers 404 and
            # starts nothing, rather than ignoring a field and starting an open chat.
            if images or fork_from is not None:
                return InjectResult(False, "a web-only research chat takes no images or fork")
            return await self._post(
                "start-web-only",
                {
                    "cwd": str(cwd),
                    "message": message,
                    "model": model,
                    "effort": effort,
                    "delegated": delegated,
                    "role": role,
                    "session_token": session_token,
                },
            )
        payload: dict[str, object] = {
            "cwd": str(cwd),
            "message": message,
            "images": [str(path) for path in images or []],
            "sandbox": sandbox,
            "model": model,
            "effort": effort,
            "approval_policy": approval_policy,
            "delegated": delegated,
            "role": role,
            "session_token": session_token,
        }
        if fork_from is not None:
            payload["fork_thread_id"] = fork_from.session_id
            payload["fork_turn_id"] = fork_from.ref
        return await self._post("start", payload)

    async def queue_turn(
        self,
        thread_id: str,
        message: str,
        *,
        images: list[Path] | None = None,
        effort: str | None = None,
    ) -> InjectResult:
        payload = {
            "thread_id": thread_id,
            "message": message,
            "images": [str(path) for path in images or []],
            "effort": effort,
        }
        return await self._post("queue", payload)

    async def wait_for_thread(self, thread_id: str) -> InjectResult:
        return await self._post("wait", {"thread_id": thread_id})

    async def compact(self, thread_id: str) -> InjectResult:
        return await self._post("compact", {"thread_id": thread_id})

    async def set_permission_prompts(
        self, thread_id: str, enabled: bool
    ) -> InjectResult:
        return await self._post(
            "permission-prompts", {"thread_id": thread_id, "enabled": enabled}
        )

    async def set_bypass_permissions(self, thread_id: str, enabled: bool) -> InjectResult:
        return await self._post(
            "bypass-permissions", {"thread_id": thread_id, "enabled": enabled}
        )

    async def set_model(
        self,
        thread_id: str,
        *,
        model: str | None,
        effort: str | None,
        expected_model: str | None = None,
    ) -> InjectResult:
        return await self._post(
            "model",
            {
                "thread_id": thread_id,
                "model": model,
                "effort": effort,
                "expected_model": expected_model,
            },
        )

    async def steer(
        self, thread_id: str, message: str, *, images: list[Path] | None = None
    ) -> InjectResult:
        return await self._post(
            "steer",
            {
                "thread_id": thread_id,
                "message": message,
                "images": [str(path) for path in images or []],
            },
        )

    async def interrupt(self, thread_id: str) -> InjectResult:
        return await self._post("interrupt", {"thread_id": thread_id})

    async def answer(
        self,
        thread_id: str,
        interaction_id: str,
        *,
        answers: Mapping[str, list[str]],
        decision: str | None = None,
    ) -> InjectResult:
        return await self._post(
            "answer",
            {
                "thread_id": thread_id,
                "interaction_id": interaction_id,
                "answers": dict(answers),
                "decision": decision,
            },
        )
