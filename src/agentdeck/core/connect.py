"""Builds the connections to Claude and Codex from the settings."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .. import chat_scopes, containers
from ..config import AppConfig, owned_session_base_url
from ..providers.claude_code.held import HeldProcess
from ..providers.claude_code.worker import ClaudeWorkerHost
from ..providers.codex.appserver import CodexAppServer
from ..providers.session_roles import SessionRole, stored_session_role
from ..providers.usage import shared_cache_dir
from ..rule_shelf import Shelf
from ..runtime_socket import runtime_socket_path
from ..saving import Saver
from .codex_chats import CodexChats
from .reading import log_of


def scope_ledger(config: AppConfig) -> Path | None:
    """Where the programs that chats start are written down. None: their stops are off."""
    settings = config.claude_workers
    watched = settings.enabled and config.containers.enabled
    return settings.state_path / chat_scopes.LEDGER_DIR if watched else None


class ClaudeChats(ClaudeWorkerHost):
    """The connection to Claude, with what the runner asks of Codex too."""

    connected = True

    async def reattach(self) -> list[str]:
        taken = await super().reattach()
        for key in taken:
            info, rec = self._holders.get(key), self._records[key]
            # Started for a message that the last runner did not live to write: the open turn
            # is the one before, which was cut, and this program works on nothing.
            if info and info.written() == set() and rec.last_delivery_at < info.started_at:
                self._live[key].turn_active = False
        return taken

    async def settle_turns(self, working: Mapping[str, float]) -> None:
        """Its own records say how each turn ended."""

    def log_of(self, session: str) -> Path | None:
        return log_of(self.account.root, session)

    def forget(self, given: str) -> None:
        """Its receipts clean themselves."""

    def cut_of(self, key: str) -> tuple[str, float] | None:
        """The turn that nothing runs any more, and when it began. None too while something is
        being done to the chat, which may be a stop: ask again later."""
        rec, lock = self._records.get(key), self._key_locks.get(key)
        if rec is None or not rec.turn_open_at or key in self.set_aside:
            return None
        if self.has_live_worker(key) or (lock is not None and lock.locked()):
            return None
        # A turn that was cut stays open until one ends, so what woke the chat tells them apart.
        return f"{rec.turn_open_at}:{rec.last_delivery_at}", rec.turn_open_at

    def is_ending(self, key: str) -> bool:
        """Its program ended by itself, and it is not known yet why."""
        # The reader of a held program always ends soon after it, and then settles why. That of
        # another may be kept open by a child it left behind.
        live = self._live.get(key)
        unread = live is not None and isinstance(live.process, HeldProcess)
        return key in self.settling or (unread and not self.has_live_worker(key))

    def cut_by_a_restart(self) -> list[str]:
        """The working chats whose programs end with this process."""
        rows = self.snapshot_of(list(self._live))
        return [
            key
            for key, row in rows.items()
            if row["effective_activity"] and not isinstance(self._live[key].process, HeldProcess)
        ]

    def has_place(self, key: str, *, spare: bool) -> bool:
        """Whether starting this chat's program can work now. ``deliver`` has the last word."""
        if self.has_live_worker(key) or self._places_taken(key, None) < self.max_workers:
            return True
        now = time.time()
        idle = self._idle_victims(key, now)
        if spare:
            return any(self._is_quiet_idle(other, live, now) for other, live in idle)
        return bool(idle or self._stalled_victims(key, now))

    def _program_died(self, key: str, live: Any) -> None:
        rec = self._records.get(key)
        if rec is not None and not rec.turn_open_at:
            self._note_lost_background(key, live, died=True)

    async def stop(self) -> None:
        for key, live in self._live.items():
            if not isinstance(live.process, HeldProcess):
                self._program_died(key, live)
        await super().stop()


def codex_hosts(config: AppConfig, saver: Saver) -> dict[str, Callable[[], CodexChats]]:
    """How to make each Codex account's connection. Without a service of its own
    (``persistent_backend``; the Mac cannot have one) Codex is the runner's child: a new runner
    cuts its turns, and the chats are woken."""
    own_service = config.keyed_workers.persistent_backend
    folder = config.keyed_workers.state_path
    bypassed = {
        one.label for one in config.accounts if one.provider == "codex" and one.start_bypassed
    }

    def known(table: str, session: str) -> bool:
        return bool(saver.read(f"SELECT 1 FROM {table} WHERE session_key = ?", (session,)))

    def identity(account: str, thread: str) -> tuple[str | None, SessionRole | None]:
        where = "SELECT token, role FROM core_chats WHERE account = ? AND worker_key = ?"
        rows = saver.read(where, (account, thread))
        token, role = rows[0] if rows else (None, None)
        return token, stored_session_role(role)

    def connect(account: Any) -> CodexChats:
        def name(thread: str) -> str:
            return f"{account.key}:{thread}"

        def client(**callbacks: Any) -> CodexAppServer:
            return CodexAppServer(
                account,
                base_url=owned_session_base_url(config),
                # The service is named after this socket, though it is the runner's now: another
                # name would leave the one that runs without anybody.
                backend_scope=str(runtime_socket_path().resolve()),
                persistent_backend=own_service,
                permission_prompts_allowed=lambda thread: known(
                    "session_permission_prompts", name(thread)
                ),
                bypass_permissions_on=lambda thread: known(
                    "session_bypass_permissions", name(thread)
                ),
                web_only=lambda thread: known("session_web_only", name(thread)),
                identity=lambda thread: identity(account.key, thread),
                artifact_root=folder / "command-artifacts",
                open_questions_path=folder / "codex-open-questions" / f"{account.label}.json",
                shelf=Shelf(config.history.rules_path),
                usage_cache_dir=shared_cache_dir(config.usage.shared_cache_dir),
                **callbacks,
            )

        return CodexChats(
            account, client, start_bypassed=account.label in bypassed, own_service=own_service
        )

    return {
        account.key: lambda account=account: connect(account)
        for account in config.build_accounts()
        if account.provider_id == "codex"
    }


def claude_hosts(config: AppConfig) -> dict[str, Callable[[], ClaudeChats]]:
    """How to make each Claude account's connection, by account key. Making one already ends
    programs that a crashed core left behind, so only the owner of the agents may do it."""
    settings = config.claude_workers
    if not settings.enabled:
        return {}
    watched = config.containers.enabled

    def connect(account, effective) -> ClaudeChats:
        return ClaudeChats(
            account,
            state_dir=effective.state_path,
            max_workers=effective.max_workers,
            permission_mode=effective.permission_mode or None,
            start_bypassed=effective.start_bypassed,
            model=effective.model or None,
            usage_cache_dir=shared_cache_dir(config.usage.shared_cache_dir),
            stall_after_s=effective.stall_after_s,
            idle_after_s=effective.idle_after_s,
            interactive_prompts=effective.interactive_prompts,
            classifier_skip_rules=list(settings.classifier_skip_rules),
            worker_cuts=settings.worker_cuts(),
            memory_max=effective.memory_max,
            auto_compact_window=effective.auto_compact_window,
            hold_processes=effective.hold_across_restarts,
            base_url=owned_session_base_url(config),
            artifact_root=config.keyed_workers.state_path / "command-artifacts",
            container_tags=(
                (settings.state_path / "container-tags", containers.deck_id(settings.state_path))
                if watched
                else None
            ),
            scope_ledger=scope_ledger(config),
            shelf=Shelf(config.history.rules_path),
            set_strays_aside=True,
        )

    return {
        account.key: lambda account=account: connect(account, settings.for_account(account.label))
        for account in config.build_accounts()
        if account.provider_id == "claude_code"
    }
