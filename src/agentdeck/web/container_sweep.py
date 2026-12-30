"""The web's half of stopping containers agent chats leave running (#4884).

Every ``containers.sweep_minutes`` it reads the running containers, gives each an owner
(``containers.attribute``) and decides from fresh facts whether it is still needed
(``containers.decide``): each owning chat's live state and last activity, and for the finish
rule every Work each owning chat belongs to (all of its memberships, delegated and side-chat
links included), its issue closed and Finish pressed for that close, with no verification
queued or running. A container also stops without the press once those issues are closed and
its chats were quiet ``closed_quiet_hours`` with no open wake-on (#6385). Anything unknown
leaves the container running.

In a pair (#6911) the background program sweeps, and a person's Stop asks it.

The stop itself is the runtime's (``POST /containers/stop``), which checks the chats again
under the delivery lock. The result is kept as ``state.container_report`` for the top bar's
host meter, the front page and the processes page, which list for a person's Stop button
(``stop_unowned``, which checks everything again at the press) the containers with no owner,
and those whose owning chats no scan holds any more: their Works are read from saved
evidence, but their last activity is not, so the idle rule cannot stop them (#4884).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx

from .. import chat_scopes, containers, live_prototype
from ..chat_door import is_known
from ..chat_state import Word
from ..config import ContainersConfig
from ..work import WorkRef
from ..work_facts import awaiting_finish, work_finished_at

log = logging.getLogger(__name__)

NOT_LOADED = "the deck has not finished loading its chats"


@dataclass(frozen=True)
class Report:
    """The last sweep: every running container, its owner, and what was decided."""

    at: datetime
    verdicts: tuple[containers.Verdict, ...] = ()
    unowned: tuple[containers.Container, ...] = ()  # listed for a person, oldest first
    stopped: tuple[str, ...] = ()  # names the sweep stopped
    error: str = ""

    @property
    def unowned_bytes(self) -> int:
        return sum(c.memory_bytes or 0 for c in self.unowned)


@dataclass
class _Inputs:
    deck: str
    sessions_by_owner: dict[str, str]
    sessions_by_worktree: dict[str, list[str]]
    sessions: dict[str, Any]
    chats: Any = None  # the chat map read for this pass, off the event loop
    links: Any = None  # ``work_link_rows`` read for this pass, off the event loop
    projection: Any = None  # set by ``_project`` once the owners are known
    legs: dict[str, tuple[str, ...]] = field(default_factory=dict)  # chat id -> loaded legs
    verifying: frozenset[str] | None = None  # None: the runtime's queue was not read
    issues: dict[str, dict] | None = None
    signoffs: tuple[Any, dict] | None = None


@dataclass(frozen=True)
class ScopeReport:
    """The last pass over the programs chats left in their process groups (#4926)."""

    at: datetime
    stopped: tuple[str, ...] = ()  # scope units whose programs were stopped
    left: tuple[tuple[str, str], ...] = ()  # (unit, why it was left running)
    error: str = ""


def _owners(
    tokens: Mapping[str, str], cwds: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Each chat by its name on a container, and the chats of each worktree."""
    by_owner = {containers.owner_id(token): key for token, key in tokens.items()}
    # Many chats share a folder, and each lookup reads the file system.
    roots = {cwd: containers.worktree_root(cwd) for cwd in set(cwds.values())}
    by_worktree: dict[str, list[str]] = {}
    for key, cwd in sorted(cwds.items()):
        root = roots[cwd]
        if root is not None:
            by_worktree.setdefault(root, []).append(key)
    return by_owner, by_worktree


class ContainerSweep:
    def __init__(self, app: Any, settings: ContainersConfig, state_path: Any) -> None:
        self._app = app
        self.settings = settings
        self.deck = containers.deck_id(state_path)
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.scope_report: ScopeReport | None = None

    @property
    def _state(self) -> Any:
        return self._app.state.app_state

    def start(self) -> None:
        if not self.settings.enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="container-sweep")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        while True:
            pause = self.settings.sweep_minutes * 60
            try:
                if (await self.sweep()).error == NOT_LOADED:
                    pause = min(pause, 60.0)  # look again soon once the scans are done
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 -- one bad pass must not end the loop
                log.exception("container sweep failed")
            await asyncio.sleep(pause)

    # --- the facts ------------------------------------------------------------------------

    def _scans_ready(self) -> bool:
        collector = getattr(self._app.state, "collector", None)
        ready = getattr(collector, "initial_scans_finished", None)
        return bool(ready()) if ready is not None else False

    async def _inputs(self) -> _Inputs:
        """Who is who, read fresh. The database reads run in a thread: the sweep exists
        because a stalled host made SQLite on the event loop stall the deck (#4876)."""
        state = self._state
        sessions = {s.key: s for s in state.all_sessions()}
        tokens = dict(state.session_tokens)
        saved = getattr(state, "chats", None)
        if saved is not None:
            # A chat bound after this web process started is only in the database.
            tokens.update(await asyncio.to_thread(saved.tokens))
        # Every chat's last seen folder, kept in the database: a chat no scan holds any
        # more (let go once its Work finished, past the newest chats a scan reads, or not
        # read yet after a restart) still owns what it started in its worktree.
        cwds = await asyncio.to_thread(saved.folders) if saved is not None else {}
        cwds.update({key: str(s.cwd) for key, s in sessions.items() if s.cwd})
        chats = (
            await asyncio.to_thread(state.chat_snapshot)
            if hasattr(state, "chat_snapshot")
            else None
        )
        links = (
            await asyncio.to_thread(state.work_link_rows)
            if hasattr(state, "work_link_rows")
            else None
        )
        # Every chat ever seen, and a file system read per folder: held the loop 850 ms (#6340).
        by_owner, by_worktree = await asyncio.to_thread(_owners, tokens, cwds)
        inputs = _Inputs(self.deck, by_owner, by_worktree, sessions, chats, links)
        for key in sessions:
            chat_id = self._chat_id(inputs, key)
            inputs.legs[chat_id] = (*inputs.legs.get(chat_id, ()), key)
        return inputs

    def _project(self, inputs: _Inputs, owners: Sequence[containers.Owner]) -> None:
        """Read the Works with every owning chat in them, held by a scan or not."""
        state = self._state
        extra = {key for owner in owners for key in owner.session_keys} - set(inputs.sessions)
        inputs.projection = (
            state.work_projection(chats=inputs.chats, links=inputs.links, extra_legs=extra)
            if inputs.links is not None
            else state.work_projection(extra_legs=extra)
        )

    def _held(self, inputs: _Inputs, key: str) -> bool:
        """A scan holds at least one leg of this key's chat."""
        return bool(inputs.legs.get(self._chat_id(inputs, key)))

    def _unlisted(
        self,
        inputs: _Inputs,
        owner: containers.Owner,
        container: containers.Container,
        now: datetime,
    ) -> str:
        """Why a person may not stop it from the list; empty when they may. One check for
        the list and the press (#4884): no owner, or at least one owning chat no scan holds,
        no owning chat working or verifying (an unread job queue counts as verifying), and
        every held owning chat idle past ``idle_hours``. It never guesses an unheld chat
        idle, so only a person stops what such a chat started while its Work is open."""
        if not self._old_enough(container, now):
            return "it has not run long enough to be listed"
        if owner.kind == containers.UNOWNED:
            return ""
        if not owner.session_keys:
            return f"it is not listed ({owner.kind})"
        if inputs.verifying is None:
            return "the runtime's job queue could not be read"
        facts = {key: self._chat(inputs, key) for key in owner.session_keys}
        if any(item.working for item in facts.values()):
            return "a chat that owns it is working or verifying"
        held = [key for key in owner.session_keys if self._held(inputs, key)]
        if len(held) == len(owner.session_keys):
            return f"a chat the deck shows owns it ({owner.kind})"
        idle_after_s = self.settings.idle_hours * 3600
        for key in held:
            last = facts[key].last_activity
            if last is None or (now - last).total_seconds() < idle_after_s:
                return "a chat that owns it was active lately"
        return ""

    def _chat_id(self, inputs: _Inputs, key: str) -> str:
        if inputs.chats is None:
            return self._state.chat_identity_key(key)
        return self._state.chat_identity_key(key, inputs.chats)

    def _legs(self, inputs: _Inputs, owner: containers.Owner) -> containers.Owner:
        """Every loaded leg of each owning chat: a chat that moved on to a new leg (a
        rollover, an account move) is still using what its old leg started."""
        keys = [
            leg
            for key in owner.session_keys
            for leg in (key, *inputs.legs.get(self._chat_id(inputs, key), ()))
        ]
        unique = tuple(dict.fromkeys(keys))
        return containers.Owner(owner.kind, unique, owner.detail) if owner.session_keys else owner

    def _chat(self, inputs: _Inputs, key: str) -> containers.ChatFacts:
        state = self._state
        chat_id = self._chat_id(inputs, key)
        ambiguous = {item.chat_id for item in getattr(inputs.projection, "ambiguous", ())}
        works = tuple(ref.work_id for ref in inputs.projection.works_for_chat(chat_id))
        known = chat_id not in ambiguous
        # A Work with a verification queued or running is in use; an unread queue is unknown.
        verifying = works and (
            inputs.verifying is None or any(w in inputs.verifying for w in works)
        )
        # Facts are the chat's, not the leg's: every loaded leg of it counts, and a leg
        # no scan holds adds nothing unknown while another leg of its chat is held.
        held = [inputs.sessions[leg] for leg in inputs.legs.get(chat_id, ())]
        if not held:
            # No scan holds the chat (let go, past the newest chats, or not read since a
            # restart): its Works come from saved evidence and its last activity is
            # unknown, so only the finish rule stops what it started; otherwise it may be
            # listed for a person. The runtime checks its worker again before a stop.
            return containers.ChatFacts(bool(verifying), None, works, known)
        working = bool(verifying) or any(
            s.background_turn
            or s.lifecycle_active
            or s.revival_due
            or (doing := self._app.state.chat_door.of(s)).word is Word.WORKING
            or not is_known(doing)
            for s in held
        )
        lasts = []
        for session in held:
            if session.last_activity is None:
                return containers.ChatFacts(working, None, works, known)
            sent = state.session_sent_at.get(session.key)
            lasts.append(max(session.last_activity, sent) if sent else session.last_activity)
        return containers.ChatFacts(working, max(lasts), works, known)

    def _work_closed(self, inputs: _Inputs, work_id: str) -> bool | None:
        """Its issue is closed now and no verification runs; None when that was not read."""
        if inputs.issues is None or inputs.verifying is None:
            return None
        if work_id in inputs.verifying:
            return False
        return work_finished_at(inputs.issues.get(work_id)) is not None

    def _work_done(self, inputs: _Inputs, work_id: str) -> bool | None:
        """Closed, and Finish pressed for that close."""
        if inputs.issues is None or inputs.signoffs is None:
            return None
        if not (is_closed := self._work_closed(inputs, work_id)):
            return is_closed
        closed = work_finished_at(inputs.issues.get(work_id))
        cutoff, signoffs = inputs.signoffs
        signed = {k.casefold(): v for k, v in signoffs.items()}.get(work_id.casefold())
        return not awaiting_finish(closed, signed[1] if signed else None, cutoff)

    async def _finish_facts(self, inputs: _Inputs, work_ids: Sequence[str]) -> None:
        from .work_view import _cached_issues, _runtime_rows, current_work_ids, signoff_inputs

        refs = [ref for ref in (WorkRef.from_work_id(w) for w in work_ids) if ref is not None]
        if not refs:
            inputs.verifying = frozenset()
            return
        try:
            inputs.issues = await asyncio.to_thread(
                _cached_issues, self._app, [SimpleNamespace(ref=ref) for ref in refs], strict=True
            )
            inputs.signoffs = await asyncio.to_thread(signoff_inputs, self._app)
        except Exception:  # noqa: BLE001 -- unread: nothing finishes this pass
            log.warning("container sweep could not read Work state", exc_info=True)
            inputs.issues = inputs.signoffs = None
        client = getattr(self._app.state, "runtime_http", None)
        if client is None:
            return
        try:
            queue = await _runtime_rows(client, "/jobs", "jobs", strict=True)
        except Exception:  # noqa: BLE001 -- unread: a verification may be running
            log.warning("container sweep could not read the runtime's jobs", exc_info=True)
            return
        inputs.verifying = await current_work_ids(self._app, queue)

    # --- the pass -------------------------------------------------------------------------

    def _now(self) -> datetime:
        return datetime.now(UTC)

    async def sweep(self) -> Report:
        """One pass: read, decide, ask the runtime to stop what is unneeded, keep the report.

        Containers first, then the programs chats left in their process groups (#4926), one
        read of the chats and Works for both. A failed podman read skips the containers only."""
        async with self._lock:
            if not self._scans_ready():
                self.scope_report = ScopeReport(self._now(), error=NOT_LOADED)
                return self._keep(Report(self._now(), error=NOT_LOADED))
            podman_error = ""
            try:
                running = await containers.list_running()
            except Exception as exc:  # noqa: BLE001 -- podman unreadable: skip the containers
                running, podman_error = [], f"podman: {exc}"
            try:
                inputs = await self._inputs()
            except Exception as exc:  # noqa: BLE001 -- owners unread: skip, never guess
                log.warning("container sweep could not read the chats", exc_info=True)
                self.scope_report = ScopeReport(self._now(), error=f"chats: {exc}")
                return self._keep(Report(self._now(), error=podman_error or f"chats: {exc}"))
            scopes, scope_error = await self._list_scopes()
            owners = [(c, self._legs(inputs, self._attribute(inputs, c))) for c in running]
            scope_owners = [(scope, self._scope_owner(inputs, scope)) for scope in scopes]
            self._project(
                inputs,
                [owner for _, owner in owners] + [owner for _, owner in scope_owners if owner],
            )
            wanted = {
                work_id
                for owner in [o for _, o in owners] + [o for _, o in scope_owners if o]
                for key in owner.session_keys
                for work_id in self._chat(inputs, key).work_ids
            }
            await self._finish_facts(inputs, sorted(wanted))
            waiting = await self._waiting_chats(inputs) if owners or scope_owners else frozenset()
            now = self._now()
            self.scope_report = await self._sweep_scopes(
                inputs, scope_owners, now, scope_error, waiting
            )
            if podman_error:
                return self._keep(Report(now, error=podman_error))
            decided = [
                containers.decide(
                    c,
                    owner,
                    now=now,
                    chat=lambda key: self._chat(inputs, key),
                    work_done=lambda work_id: self._work_done(inputs, work_id),
                    work_closed=lambda work_id: self._work_closed(inputs, work_id),
                    idle_after_s=self.settings.idle_hours * 3600,
                    closed_quiet_s=self.settings.closed_quiet_hours * 3600,
                    min_age_s=self.settings.min_age_hours * 3600,
                    waiting=waiting is None
                    or any(self._chat_id(inputs, key) in waiting for key in owner.session_keys),
                )
                for c, owner in owners
            ]
            verdicts = containers.whole_pods(decided)
            stopped = [v.container for v in verdicts if v.stop and await self._ask_stop(v)]
            gone = {c.id for c in stopped}
            left = [v for v in verdicts if v.container.id not in gone]
            listed = self._listable(inputs, left, now)
            return self._keep(Report(now, tuple(left), listed, tuple(c.name for c in stopped)))

    # --- the programs chats leave in their process groups (#4926) ------------------------

    async def _list_scopes(self) -> tuple[list[dict], str]:
        """The runtime's leftover chat scopes; ``([], why)`` when they could not be read."""
        client: httpx.AsyncClient | None = getattr(self._app.state, "runtime_http", None)
        if client is None:
            return [], "the runtime is not reachable"
        try:
            response = await client.get("/chat-scopes", timeout=60.0)
            answer = response.json() if response.status_code < 400 else None
        except Exception as exc:  # noqa: BLE001 -- unread: nothing is stopped this pass
            return [], f"the runtime is not reachable: {exc}"
        if not isinstance(answer, dict):
            return [], "the runtime's answer was unreadable"
        if answer.get("error"):
            return [], str(answer["error"])
        found = answer.get("scopes")
        return [item for item in found or () if isinstance(item, dict)], ""

    def _scope_owner(self, inputs: _Inputs, scope: Mapping[str, Any]) -> containers.Owner | None:
        """The chat a scope's token hash names, with its loaded legs; None when unknown."""
        key = inputs.sessions_by_owner.get(str(scope.get("owner") or ""))
        if not key:
            return None
        return self._legs(inputs, containers.Owner(containers.TAGGED, (key,)))

    async def _waiting_chats(self, inputs: _Inputs) -> frozenset[str] | None:
        """Chat ids with an open wake-on; None when the waits could not be read."""
        service = getattr(self._app.state, "wake_on", None)
        registry = getattr(service, "registry", None)
        if registry is None:
            return frozenset()
        try:
            return await asyncio.to_thread(registry.open_chat_ids)
        except Exception:  # noqa: BLE001 -- unread: every chat may be waiting
            log.warning("container sweep could not read the wake-ons", exc_info=True)
            return None

    async def _sweep_scopes(
        self,
        inputs: _Inputs,
        scope_owners: Sequence[tuple[dict, containers.Owner | None]],
        now: datetime,
        error: str,
        waiting: frozenset[str] | None,
    ) -> ScopeReport:
        if error:
            return ScopeReport(now, error=error)
        idle_after_s = self.settings.idle_hours * 3600
        stopped: list[str] = []
        left: list[tuple[str, str]] = []
        for scope, owner in scope_owners:
            unit = str(scope.get("unit") or "")
            if owner is None:
                left.append((unit, "its chat is not known to this deck"))
                continue
            chat_ids = {self._chat_id(inputs, key) for key in owner.session_keys}
            viewed = [
                stamp for chat_id in chat_ids if (stamp := await self._viewed_at(chat_id, now))
            ]
            stop, why = chat_scopes.decide(
                scope,
                owner.session_keys,
                now=now,
                chat=lambda key: self._chat(inputs, key),
                work_done=lambda work_id: self._work_done(inputs, work_id),
                idle_after_s=idle_after_s,
                min_age_s=self.settings.min_age_hours * 3600,
                waiting=waiting is None or bool(chat_ids & waiting),
                viewed_at=max(viewed) if viewed else None,
            )
            if stop and await self._ask_scope_stop(
                scope, owner, stop, idle_after_s, chat_ids=sorted(chat_ids), now=now
            ):
                stopped.append(unit)
            else:
                left.append((unit, why))
        return ScopeReport(now, tuple(stopped), tuple(left))

    @staticmethod
    async def _viewed_at(chat_id: str, now: datetime) -> float | None:
        """The live page's last view; now when its marker cannot be read, so it is kept."""
        try:
            return await asyncio.to_thread(live_prototype.viewed_at, chat_id)
        except OSError:
            return now.timestamp()

    async def _ask_scope_stop(
        self,
        scope: Mapping[str, Any],
        owner: containers.Owner,
        stop: str,
        idle_after_s: float,
        *,
        chat_ids: Sequence[str],
        now: datetime,
    ) -> bool:
        client: httpx.AsyncClient | None = getattr(self._app.state, "runtime_http", None)
        unit = str(scope.get("unit") or "")
        if client is None:
            return False
        body = {
            "unit": unit,
            "owner": scope.get("owner"),
            "pids": chat_scopes.stop_pids(scope),
            "session_keys": list(owner.session_keys)[:50],
            "idle_after_s": idle_after_s if stop == containers.STOP_IDLE else None,
            "reason": stop,
            # The runtime reads the live page marker again: a person may open it meanwhile.
            "chat_ids": list(chat_ids)[:50],
            "keep_if_viewed_after": now.timestamp() - idle_after_s,
            # Any activity after the sweep looked refuses, on the finished-Work path too.
            "looked_at": now.timestamp(),
        }
        try:
            response = await client.post("/chat-scopes/stop", json=body, timeout=90.0)
            answer = response.json() if response.status_code < 400 else None
        except Exception as exc:  # noqa: BLE001 -- unread: it is left running
            log.info("left chat scope %s running: the runtime is not reachable: %s", unit, exc)
            return False
        if not isinstance(answer, dict) or not answer.get("stopped"):
            reason = answer.get("reason") if isinstance(answer, dict) else "unreadable answer"
            log.info("left chat scope %s running: %s", unit, reason)
            return False
        log.info("stopped the programs chat scope %s held (%s)", unit, stop)
        return True

    def _attribute(self, inputs: _Inputs, container: containers.Container) -> containers.Owner:
        return containers.attribute(
            container,
            deck=inputs.deck,
            sessions_by_owner=inputs.sessions_by_owner,
            sessions_by_worktree=inputs.sessions_by_worktree,
            keep=self.settings.keep,
        )

    def _old_enough(self, container: containers.Container, now: datetime) -> bool:
        started = container.started_at
        return (
            started is not None
            and (now - started).total_seconds() >= self.settings.unowned_hours * 3600
        )

    def _listable(
        self, inputs: _Inputs, verdicts: Sequence[containers.Verdict], now: datetime
    ) -> tuple[containers.Container, ...]:
        found = [
            v.container for v in verdicts if not self._unlisted(inputs, v.owner, v.container, now)
        ]
        return tuple(sorted(found, key=lambda c: c.started_at or now))

    def _keep(self, report: Report) -> Report:
        previous = getattr(self._state, "container_report", None)
        if report.error and previous is not None:
            # A failed read keeps the last good list, and says why it is not fresh.
            report = Report(report.at, previous.verdicts, previous.unowned, (), report.error)
        self._state.container_report = report
        return report

    async def _runtime(self, body: Mapping[str, Any]) -> dict[str, Any]:
        client: httpx.AsyncClient | None = getattr(self._app.state, "runtime_http", None)
        if client is None:
            return {"stopped": False, "reason": "the runtime is not reachable"}
        try:
            response = await client.post("/containers/stop", json=dict(body), timeout=90.0)
        except httpx.HTTPError as exc:
            return {"stopped": False, "reason": f"the runtime is not reachable: {exc}"}
        if response.status_code >= 400:
            return {"stopped": False, "reason": f"the runtime answered {response.status_code}"}
        try:
            answer = response.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            return {"stopped": False, "reason": "the runtime's answer was unreadable"}
        return answer

    async def _ask_stop(self, verdict: containers.Verdict) -> bool:
        container = verdict.container
        # How long the runtime's own check wants each chat quiet; a pressed Finish asks none.
        quiet_hours = {
            containers.STOP_IDLE: self.settings.idle_hours,
            containers.STOP_CLOSED: self.settings.closed_quiet_hours,
        }.get(verdict.stop)
        answer = await self._runtime(
            {
                "container_id": container.id,
                "session_keys": list(verdict.owner.session_keys),
                "expect_owner": container.annotations.get(containers.OWNER_ANNOTATION, ""),
                "idle_after_s": None if quiet_hours is None else quiet_hours * 3600,
                "reason": verdict.stop,
                "actor": "sweep",
            }
        )
        if not answer.get("stopped"):
            log.info("left container %s running: %s", container.name, answer.get("reason"))
        return bool(answer.get("stopped"))

    async def stop_unowned(self, container_id: str) -> dict[str, Any]:
        """A person's Stop press: read it again by its podman ID, check with the list's own
        rule (``_unlisted``, every fact read fresh) that it is still listed, then ask the
        runtime. Nothing is stopped on a stale page."""
        if not self.settings.enabled:
            return {"stopped": False, "reason": "container stops are off on this deck"}
        async with self._lock:
            try:
                found = await containers.inspect([container_id])
            except Exception as exc:  # noqa: BLE001 -- unread: refuse, never guess
                return {"stopped": False, "reason": f"could not read the container: {exc}"}
            if not found or not found[0].running:
                return {"stopped": False, "reason": "it is not running"}
            container = found[0]
            try:
                inputs = await self._inputs()
            except Exception as exc:  # noqa: BLE001 -- owners unread: refuse, never guess
                return {"stopped": False, "reason": f"could not read the chats: {exc}"}
            owner = self._legs(inputs, self._attribute(inputs, container))
            self._project(inputs, [owner])
            # The job queue and Works read fresh, as the sweep reads them.
            await self._finish_facts(
                inputs,
                sorted({w for key in owner.session_keys for w in self._chat(inputs, key).work_ids}),
            )
            reason = self._unlisted(inputs, owner, container, self._now())
            if reason:
                return {"stopped": False, "reason": reason}
            # The owning chats' workers, if any, are still checked by the runtime.
            named = list(owner.session_keys)
            answer = await self._runtime(
                {
                    "container_id": container.id,
                    "session_keys": named,
                    "expect_owner": container.annotations.get(containers.OWNER_ANNOTATION, ""),
                    "idle_after_s": None,
                    "reason": "stopped by a person from the unowned list",
                    "actor": "person",
                }
            )
            report = getattr(self._state, "container_report", None)
            if answer.get("stopped") and report is not None:
                self._state.container_report = Report(
                    report.at,
                    tuple(v for v in report.verdicts if v.container.id != container.id),
                    tuple(c for c in report.unowned if c.id != container.id),
                    report.stopped,
                    report.error,
                )
            return answer
