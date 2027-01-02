"""What the screens show of a Work the Work Controller runs (#5826).

The Controller decides; the screens only read its last decision. The web asks the services
process once per overview pass (``views``) for every listed Work in a managed repository,
keeps the answers here, and ``gather_facts`` puts each on its Work's facts, so the front
page, Needs you, the Work page and the agent's Work read all show the same one.

A Work the services process has no decision for yet (none made and none kept from before its
restart, #6076, and the Work is not stored as completed, #6047) or cannot be asked about reads
as unknown: never stopped, finished or waiting for the owner, and it offers no control that
needs a decision.

When a read fails, each Work keeps its last answer for up to :data:`KEPT_FOR`, marked with when
it was read (``ControllerView.old_since``, #6699): shown as old, and permitting no action.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from .policy import LIVE_ACTION, NEEDS_PRESS, START_FAILED

log = logging.getLogger(__name__)

#: The parties a blocker names (``policy.Blocker.party``).
OWNER = "owner"
#: What the owner is not asked while the Work's own agent runs a turn: its Ready may change
#: (#6126), or it works on the answer and has not recorded a new live check yet (#6257).
HELD_WHILE_WORKING = frozenset({NEEDS_PRESS, LIVE_ACTION})


@dataclass(frozen=True)
class Blocker:
    cause: str
    subject: str
    party: str
    next_step: str


@dataclass(frozen=True)
class Pull:
    """One pull request linked to the Work; ``state`` and the rest are "" while unread."""

    ref: str
    state: str = ""
    draft: bool = False
    head: str = ""
    base: str = ""

    @property
    def url(self) -> str:
        repo, _, number = self.ref.partition("#")
        return f"https://github.com/{repo}/pull/{number}" if number else ""


@dataclass(frozen=True)
class ControllerView:
    """The Controller's last decision for a Work, as the screens show it.

    ``known`` is False when no decision could be read: ``why`` says so and nothing else is
    set. The time it was decided at is left out, so a pass that decided the same again
    changes no screen.
    """

    known: bool
    status: str = ""
    blockers: tuple[Blocker, ...] = ()
    pulls: tuple[Pull, ...] = ()
    #: The pull requests merged before the Work was reopened, lowercased (#7063).
    earlier: frozenset[str] = frozenset()
    ready_seq: int | None = None
    why: str = ""
    early_merge: bool = False
    #: The Work's own agent runs a turn now (#6126). Set by the screens
    #: (``work_overview.build_work_card``), never by the Controller: its Ready may be about to
    #: change, so Merge is not offered until the agent stops. It refuses no press. Its own request
    #: before a live check waits too (``HELD_WHILE_WORKING``).
    agent_working: bool = False
    #: The Mac command the owner approved after the agent's request before a live check still
    #: runs (#6513): that request waits for its outcome, which wakes the agent. Set by the
    #: screens too (``web.work_view``).
    action_answered: bool = False
    #: When this answer was read, once a later read failed (#6699); None while it is current.
    #: An old answer is shown with its age and permits no press.
    old_since: datetime | None = None

    @property
    def silent(self) -> bool:
        """The last read of the Controller failed (#6699): what is shown is old or unknown, and
        nothing that needs the present state is offered or accepted."""
        return self.old_since is not None or self.why == UNREACHABLE

    @property
    def owner_blockers(self) -> tuple[Blocker, ...]:
        # A refused close is shown on the Work page and blocks nothing (spec 5, #5827).
        return tuple(
            b
            for b in self.blockers
            if b.party == OWNER and b.cause != "close refused" and b not in self.held
        )

    @property
    def held(self) -> tuple[Blocker, ...]:
        """The owner's blockers that are not asked while the agent works, or while the Mac
        command they approved runs."""
        causes = HELD_WHILE_WORKING if self.agent_working else frozenset()
        if self.action_answered:
            causes = causes | {LIVE_ACTION}
        return tuple(b for b in self.blockers if b.party == OWNER and b.cause in causes)

    @property
    def press_held(self) -> bool:
        """The Merge press is all that is left, and waits while the agent works (#6126)."""
        return self.known and self.agent_working and self.has(NEEDS_PRESS)

    @property
    def action_held(self) -> bool:
        """The agent's request before its live check waits while it works, as on the answer to
        it (#6257), and while the Mac command they approved runs (#6513). It is back when the
        agent stops without a new result."""
        working = self.agent_working or self.action_answered
        return self.known and working and self.has(LIVE_ACTION)

    @property
    def lead(self) -> Blocker | None:
        """The blocker the Work's status line states (``work_story.controller_story``): the
        owner's first, else the first anyone else acts on. The page lists it nowhere else
        (#5948). None while the Controller's decision is unknown."""
        if not self.known:
            return None
        others = (b for b in self.blockers if b.party != OWNER)
        return next(iter(self.owner_blockers), None) or next(others, None)

    @property
    def start_offered(self) -> bool:
        """The start was refused, so the owner may have it tried again (#6887)."""
        return self.known and not self.silent and self.has(START_FAILED)

    def has(self, cause: str, party: str = OWNER) -> bool:
        return any(b.cause == cause and b.party == party for b in self.blockers)

    @property
    def close_left(self) -> bool:
        """Nothing is left but closing the issue: no blocker, or only the deck's own failed
        close. A live check still to do is work left (#6119), and an unread decision may
        hide one."""
        failed = ("close unknown", "close refused")
        read = (self.known and self.old_since is None) or self.not_run
        return read and all(b.cause in failed for b in self.blockers)

    @property
    def not_run(self) -> bool:
        """The Controller never acted for this Work (#5883), so no scan of a closed one decides
        it: such a Work reads as it did before the Controller."""
        return not self.known and self.why == NOT_RUN

    @property
    def press_offered(self) -> bool:
        """Merge is offered: the Controller waits for the owner's press of this Ready."""
        return (
            self.known
            and self.old_since is None
            and not self.agent_working
            and self.ready_seq is not None
            and (self.early_merge or self.has(NEEDS_PRESS))
        )

    @property
    def pull_refs(self) -> frozenset[str]:
        return frozenset(pull.ref for pull in self.pulls)


def unknown(why: str) -> ControllerView:
    return ControllerView(known=False, why=why)


#: The read is memory-only on the Controller's side: a page waits at most this long for it.
READ_WAIT_S = 5.0
#: How long a Work keeps its last answer while reads fail; then it reads as unknown (#6699).
#: Silences last seconds, the longest in a week about four minutes.
KEPT_FOR = timedelta(minutes=10)
#: Works asked about per call; the Controller answers at most ``VIEWS_LIMIT`` at once.
CHUNK = 500

COLD = "the Work Controller has not decided this Work since it started"
UNREACHABLE = "the Work Controller could not be asked"
#: The Controller never acted for this Work (#5883): its scan decides it once its issue is
#: open and labelled, and never while it is closed.
NOT_RUN = "the Work Controller has not run this Work"


def parse(raw: Any) -> ControllerView:
    """One answer of ``Controller.view``; anything unreadable is unknown."""
    if not isinstance(raw, Mapping):
        return unknown(COLD)
    if raw.get("not_run"):
        return unknown(NOT_RUN)
    try:
        blockers = tuple(
            Blocker(
                str(b.get("cause") or ""),
                str(b.get("subject") or ""),
                str(b.get("party") or ""),
                str(b.get("next_step") or ""),
            )
            for b in raw.get("blockers") or ()
        )
        facts = raw.get("pulls") or {}
        pulls = []
        for ref in raw.get("links") or ():
            fact = facts.get(ref) if isinstance(facts, Mapping) else None
            fact = fact if isinstance(fact, Mapping) else {}
            pulls.append(
                Pull(
                    str(ref),
                    str(fact.get("state") or ""),
                    bool(fact.get("draft")),
                    str(fact.get("head") or ""),
                    str(fact.get("base") or ""),
                )
            )
        seq = raw.get("ready_seq")
        return ControllerView(
            known=True,
            status=str(raw.get("status") or ""),
            blockers=blockers,
            pulls=tuple(pulls),
            earlier=frozenset(str(ref).lower() for ref in raw.get("earlier") or ()),
            early_merge=raw.get("early_merge") is True,
            ready_seq=int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else None,
        )
    except (AttributeError, TypeError, ValueError):
        log.warning("unreadable Work Controller view: %r", raw, exc_info=True)
        return unknown(COLD)


def managed(config: Any, repository: str) -> bool:
    """Whether the Work Controller runs the Works of this repository."""
    settings = getattr(config, "work_controller", None)
    if settings is None or not settings.enabled:
        return False
    wanted = repository.casefold()
    return any(item.repository.casefold() == wanted for item in settings.repositories)


async def read_views(app: Any, work_ids: Iterable[str]) -> None:
    """Ask the services process for these Works' decisions and keep them on ``app.state``.

    Only Works of managed repositories are asked about. A failed read keeps each Work's last
    answer, marked as old (``_kept``, #6699), never as if it were current.
    """
    from .policy import issue_of

    config = app.state.config
    wanted = sorted({w for w in work_ids if managed(config, issue_of(w).partition("#")[0])})
    if not wanted:
        return
    began = datetime.now(UTC)
    answer: dict[str, Any] = {}
    answered = 0
    try:
        for start in range(0, len(wanted), CHUNK):
            part = await asyncio.wait_for(_call(app, wanted[start : start + CHUNK]), READ_WAIT_S)
            if not isinstance(part, Mapping):
                raise TypeError(f"not a mapping: {type(part).__name__}")
            answer.update(part)
            answered = start + CHUNK
    except Exception as exc:  # noqa: BLE001 - shown as old or unknown, never as stopped
        # A timeout has no words of its own.
        log.warning("Work Controller views could not be read: %s", str(exc) or type(exc).__name__)
    store = getattr(app.state, "controller_views", None)
    if store is None:
        store = app.state.controller_views = {}
    read_at = getattr(app.state, "controller_views_read", None)
    if read_at is None:
        read_at = app.state.controller_views_read = {}
    now = datetime.now(UTC)
    for work_id in wanted[:answered]:
        store[work_id] = parse(answer.get(work_id))
        read_at[work_id] = now
    for work_id in wanted[answered:]:
        store[work_id] = _kept(store.get(work_id), read_at.get(work_id), began, now)


def _kept(
    last: ControllerView | None, read: datetime | None, began: datetime, now: datetime
) -> ControllerView:
    """What a Work shows after a read of it failed (#6699): its last answer, marked with when
    it was read, or unknown when there is none or it is too old. An answer that came while the
    failed read ran is newer than it, and stays current.

    "Never ran" is kept unmarked: such a Work shows no state of the Controller's.
    """
    if last is None or read is None or now - read >= KEPT_FOR:
        return unknown(UNREACHABLE)
    if last.not_run or (read >= began and last.old_since is None):
        return last
    return replace(last, old_since=read) if last.known else unknown(UNREACHABLE)


async def _call(app: Any, work_ids: list[str]) -> Any:
    from ..services_link import SocketTransport, services_socket_path

    link = getattr(app.state, "controller_link", None)
    if link is None:
        config = app.state.config
        link = app.state.controller_link = SocketTransport(lambda: services_socket_path(config))
    return await link.call("controller", "views", (), {"work_ids": work_ids})


def view_of(app: Any, work_id: str) -> ControllerView | None:
    """The kept view of a Work in a managed repository; None for any other Work, and for one
    this web process never asked about (an older row read from the inventory)."""
    from .policy import issue_of

    if not managed(app.state.config, issue_of(work_id).partition("#")[0]):
        return None
    store = getattr(app.state, "controller_views", None) or {}
    return store.get(work_id)
