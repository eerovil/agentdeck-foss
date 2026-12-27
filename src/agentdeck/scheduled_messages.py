"""Durable deferred delivery through the ordinary session injection path.

Three things ride it: wake-on messages (``wake_on.py``), a person's message sent
while the chat's runtime was restarting, held until it is back (#2847), and an answer
to a question box given meanwhile (#4106). The person-facing "send later" button that
first used it was removed in #2847.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import uuid
from collections.abc import Awaitable, Callable, Hashable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from pathlib import Path

from . import step_questions
from .attachments import cleanup_uploaded_files
from .inject import InjectionService, _sibling_pids
from .models import OPEN_QUESTIONS_PREFIX, Account, Capability, PendingInteraction, Session
from .pid_watch import _pidfd_open, pidfd_send_signal
from .providers.base import SessionProvider

log = logging.getLogger(__name__)

#: ``hold_reason`` of a message sent while the chat's runtime was unreachable.
RUNTIME_HOLD = "runtime"
QUOTA_RETRY_PREFIX = "quota:"
QUOTA_RETRY_SUPERSEDED = "the quota retry was superseded by newer chat activity"
#: ``hold_reason`` of a memory wake (#5204): the leg it was planned for.
MEMORY_WAKE_SOURCE_PREFIX = "memory:"
MEMORY_WAKE_MOVED = (
    "not sent again: the chat moved to another session while the wake was being sent, "
    "and the earlier one may have got it"
)
#: The deck chat's deck messages that fall due close together go as one message
#: (#5228): a row ``batch:<uuid>`` whose ``hold_reason`` is ``batch:<leg>`` and, after a
#: newline, the voice line it was sent with, and whose members carry ``with:<its id>``.
SCHEDULED_BATCH_PREFIX = "batch:"
SCHEDULED_RIDER_PREFIX = "with:"
#: How long the deck waits for more once the newest deck message fell due, and how long
#: past the oldest it waits at most, quiet or busy chat alike (#5228).
GATHER_QUIET = timedelta(seconds=8)
GATHER_LIMIT = timedelta(minutes=5)
BATCH_MOVED = (
    "not sent again: the chat moved to another session while these messages were being "
    "sent, and the earlier one may have got them"
)
#: How long a held message waits for the runtime before it is reported unsent: a
#: message landing hours late would be read out of context (#2847).
HOLD_LIMIT = timedelta(minutes=30)
HOLD_EXPIRED_REASON = "the runtime did not come back in 30 minutes"
ATTACHMENTS_LOST_REASON = "its attachments were lost"
#: The same, for a row a web restart left mid-handoff: the first attempt may have
#: reached the agent, so the deck cannot say it was not sent.
ATTACHMENTS_LOST_MID_SEND_REASON = (
    "its attachments were lost; it may have been sent before the restart"
)
HOLD_EXPIRED_MID_SEND_REASON = (
    "the runtime did not come back in 30 minutes; it may have been sent before the restart"
)
#: How long a held answer waits, once the runtime is back, for its question to show:
#: a restarted app-server replays an unanswered prompt a moment after it starts (#4106).
QUESTION_RETURN_WAIT = timedelta(seconds=60)
QUESTION_UNCERTAIN_REASON = "the deck cannot tell whether this answer reached the agent"
QUESTION_GONE_REASON = "the question had closed by the time the runtime came back"
#: The same, for a row a web restart left mid-handoff: a closed question may be the very
#: answer that went out, so the deck cannot say it was not sent.
#: A held answer whose question took another answer first (#4980): only one is sent.
QUESTION_TAKEN_REASON = "the question already had another answer, so this one was not sent"
QUESTION_GONE_MID_SEND_REASON = (
    "the question has closed; the deck cannot tell whether this answer reached the agent"
)
#: A spec approval's rows (#5383, ``spec_approval``): a recovered one mid-send is checked too,
#: and one whose Work moved on is settled unsent with words that say it may have gone out.
SPEC_APPROVAL_PREFIX = "approve-spec:"
SPEC_APPROVAL_STALE_MID_SEND_REASON = (
    "the spec approval was mid-send when its Work moved on, so it may have reached the agent"
)

#: A message whose send began and whose agent cannot say whether it got it (#5625).
MAYBE_SENT_REASON = "the deck cannot tell whether this message reached the agent"
#: A message still waiting for its chat's newest agent, which could not be loaded (#5625,
#: #6322): most often its transcript is gone.
AGENT_NOT_LOADED_REASON = "the deck could not load this chat's agent in 10 minutes"
#: How rows that failed before #6322 say it: they still show.
OLD_AGENT_NOT_LOADED_REASON = "the agent this chat moved to did not show up in 10 minutes"
#: How often a begun send nobody can settle yet is looked at, and for how long (#5625).
OUTCOME_LOOK = timedelta(seconds=60)
OUTCOME_LIMIT = timedelta(minutes=10)
#: How long after its first send began a message may be sent again. Agents keep receipts
#: for 24 hours, and the repeat may still wait for the agent's running turn (#5625).
REPEAT_LIMIT = timedelta(hours=12)

_OBSOLETE_REVIEW_NOTICES = {
    "AgentDeck review notice. Weekly review allowance reached. Code and design starts are paused.",
    "AgentDeck review notice. Cannot verify the pinned weekly review allowance. "
    "Starts are on hold.",
}

#: How often a new web worker looks whether the worker it replaced has exited (#5107).
PREDECESSOR_POLL_S = 1.0
#: How long it waits before it stops the worker itself. The supervisor already asked
#: that worker to stop; one still there after this hangs on its way out. A hot reload's
#: new worker served within 28 s at the median and 497 s at worst over 1,749 reloads in
#: the deploy log (4 Dec 2026). It never sends beside a live one it recorded, even then
#: (#5107; the known limit is at ``replaced_web_workers``).
PREDECESSOR_WAIT_LIMIT_S = 600.0
_WEB_WORKER = b"agentdeck.web_worker"

#: One process as this host knows it: its pid and its start time in clock ticks since
#: boot, so a pid the kernel has handed to another process is never the same one.
ProcessIdentity = tuple[int, int]


def _command(pid: int) -> bytes:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return handle.read()
    except OSError:
        return b""


def _read_start_time(pid: int) -> int | None:
    """When ``pid`` started, or None for a zombie, which has exited too. Raises when its
    record cannot be read."""
    with open(f"/proc/{pid}/stat", "rb") as handle:
        raw = handle.read()
    # The name in brackets may hold spaces and brackets; the fields follow the last one.
    fields = raw[raw.rfind(b")") + 2 :].split()
    if fields and fields[0] in (b"Z", b"X"):
        return None
    if len(fields) < 20:
        raise ValueError("unreadable process record")
    return int(fields[19])  # field 22, starttime


def _start_time(pid: int) -> int | None:
    """When ``pid`` started, or None once it has exited or cannot be read."""
    try:
        return _read_start_time(pid)
    except (OSError, ValueError):
        return None


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def process_owner() -> str | None:
    """This process, as a begun send names it on disk (#5625). None without ``/proc``."""
    boot, started = _boot_id(), _start_time(os.getpid())
    return f"{boot}:{os.getpid()}:{started}" if boot and started is not None else None


def owner_exited(owner: str) -> bool:
    """Whether that very process is known to have exited; not knowing is no proof (#5625)."""
    boot, _, rest = owner.partition(":")
    pid, _, started = rest.partition(":")
    now = _boot_id()
    if now is None or not pid.isdigit():
        return False
    if boot != now:
        return True
    try:
        return str(_read_start_time(int(pid))) != started
    except (FileNotFoundError, ProcessLookupError):
        return True
    except (OSError, ValueError):
        return False


def replaced_web_workers() -> frozenset[ProcessIdentity]:
    """The other web workers running beside this one under the same supervisor (#5107).

    During a hot reload the worker being replaced (and, on quick consecutive deploys,
    an older one still draining) keeps sending scheduled messages. Only a web worker
    has any: a process that is not one itself (a test, a bare ``agentdeck`` web) has
    none, so a sibling that only shares the venv's path never holds it up.

    Known limit, accepted by the owner (#5107): the kernel's children list can leave
    out a live worker when another exits during the read, and an unreadable
    ``/proc/<pid>/stat`` counts as an exit. Either can let one message go twice.
    """
    if _WEB_WORKER not in _command(os.getpid()):
        return frozenset()
    found = set()
    for pid in _sibling_pids():
        started = _start_time(pid)
        if started is not None and _WEB_WORKER in _command(pid):
            found.add((pid, started))
    return frozenset(found)


def still_running(process: ProcessIdentity) -> bool:
    """Whether that very process still runs: same pid and the same start time."""
    pid, started = process
    return _start_time(pid) == started


def stop_process(process: ProcessIdentity) -> None:
    """Kill that very process, never another that took its pid since.

    A pidfd is opened first and the start time read after it, so the handle names that
    very process; the signal goes through the handle, which reaches that process or
    none, even when it exits and its pid is reused in between. Without a pidfd nothing
    is killed: the wait goes on. SIGKILL cannot be caught; the supervisor reaps it.
    """
    pid, _started = process
    try:
        handle = _pidfd_open(pid)
    except ProcessLookupError:
        return  # gone already
    except (OSError, AttributeError):
        log.warning("scheduled messages: cannot pin web worker %d to stop it", pid, exc_info=True)
        return
    try:
        if still_running(process):
            pidfd_send_signal(handle, signal.SIGKILL)
    except ProcessLookupError:
        pass  # exited after the check; the signal reached nobody else
    except (OSError, AttributeError):
        log.warning("scheduled messages: could not stop web worker %d", pid, exc_info=True)
    finally:
        os.close(handle)


@dataclass(frozen=True)
class HeldAttachment:
    """One uploaded file a held message keeps until it is delivered."""

    path: Path
    kind: str  # "image" or "file", the two ways ``InjectionService.start`` takes one


@dataclass(frozen=True)
class HeldAnswer:
    """A question box's answer given while its runtime was restarting (#4106).

    It goes back to the box, never into the chat as an ordinary message, and only while
    the same question is still open: it would be read out of context anywhere else.
    """

    # The leg that asked: the chat may move to another leg meanwhile, and a decision given
    # to one must never go to another, however alike their prompts read.
    session_key: str
    interaction_id: str
    kind: str
    fingerprint: str
    answers: dict[str, list[str]]
    decision: str | None = None
    # The first try lost its connection, perhaps after the runtime took the answer, so a
    # question that then closes may be this very answer.
    attempted: bool = False
    keys: dict[str, str] | None = None
    epic: tuple[str, ...] = ()

    def to_json(self) -> str:
        return json.dumps(
            {
                "session_key": self.session_key,
                "interaction_id": self.interaction_id,
                "kind": self.kind,
                "fingerprint": self.fingerprint,
                "answers": self.answers,
                "decision": self.decision,
                "attempted": self.attempted,
                "keys": self.keys,
                "epic": self.epic,
            }
        )

    @classmethod
    def from_json(cls, raw: object) -> HeldAnswer | None:
        if not isinstance(raw, str):
            return None
        try:
            data = json.loads(raw)
            return cls(
                str(data["session_key"]),
                str(data["interaction_id"]),
                str(data["kind"]),
                str(data["fingerprint"]),
                {str(key): list(values) for key, values in data["answers"].items()},
                data["decision"] if isinstance(data.get("decision"), str) else None,
                data.get("attempted") is True,
                data.get("keys"),
                tuple(data.get("epic", ())),
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            return None

    @property
    def closes(self) -> frozenset[str]:
        """The questions this answer settles, a dismissed one included."""
        decision = self.decision or ""
        if decision.startswith("dismiss:"):
            return frozenset(self.answers) | {decision.removeprefix("dismiss:")}
        return frozenset(self.answers)

    def still_open_in(self, live: PendingInteraction | None) -> bool:
        """Whether what is asked now is what this answers, whatever id it goes by now."""
        if live is None:
            return False
        if self.interaction_id.startswith(OPEN_QUESTIONS_PREFIX) and live.dismissible:
            # Open questions come and go one by one: any left of these is still open.
            if self.keys is None:
                return live.fingerprint() == self.fingerprint
            current = step_questions.question_keys(live)
            targets = self.closes.intersection(current)
            return bool(targets) and all(current[k] == self.keys.get(k) for k in targets)
        return live.kind == self.kind and live.fingerprint() == self.fingerprint

    def answers_for(self, live: PendingInteraction) -> dict[str, list[str]]:
        """The answers to questions still open in ``live``."""
        open_ids = {question.id for question in live.questions}
        return {key: values for key, values in self.answers.items() if key in open_ids}


@dataclass(frozen=True)
class ScheduledMessage:
    id: str
    chat_id: str
    text: str
    due_at: datetime
    created_at: datetime
    effort: str | None = None
    state: str = "scheduled"
    reason: str | None = None
    hold_reason: str | None = None
    attachments: tuple[HeldAttachment, ...] = ()
    interaction_answer: HeldAnswer | None = None
    # Once its send has begun: the one agent it goes to, the process that began it, and
    # when the first send to that agent began (#5625).
    sent_leg: str | None = None
    sent_by: str | None = None
    sent_at: datetime | None = None

    @property
    def held_for_runtime(self) -> bool:
        return self.hold_reason == RUNTIME_HOLD

    @property
    def quota_retry(self) -> tuple[str, float] | None:
        """The source session and reset epoch for an automatic quota retry."""
        reason = self.hold_reason or ""
        if not reason.startswith(QUOTA_RETRY_PREFIX):
            return None
        source, mark, raw_epoch = reason[len(QUOTA_RETRY_PREFIX):].rpartition(":")
        if not mark or not source:
            return None
        try:
            epoch = float(raw_epoch)
        except ValueError:
            return None
        return (source, epoch) if epoch > 0 else None

    @property
    def memory_wake_source(self) -> str | None:
        """The session a memory wake was planned for (#5204), or None for any other row."""
        reason = self.hold_reason or ""
        if not reason.startswith(MEMORY_WAKE_SOURCE_PREFIX):
            return None
        return reason[len(MEMORY_WAKE_SOURCE_PREFIX):] or None

    @property
    def batch_leg(self) -> str | None:
        """The session a batch of deck messages was sent to (#5228), or None."""
        reason = self.hold_reason or ""
        if not reason.startswith(SCHEDULED_BATCH_PREFIX):
            return None
        return reason[len(SCHEDULED_BATCH_PREFIX):].partition("\n")[0] or None

    @property
    def batch_line(self) -> str:
        """The voice line a batch went with, kept so a retry sends the same bytes."""
        reason = self.hold_reason or ""
        if not reason.startswith(SCHEDULED_BATCH_PREFIX):
            return ""
        return reason.partition("\n")[2]

    @property
    def rides_in(self) -> str | None:
        """The batch whose message carried this row (#5228), or None."""
        reason = self.reason or ""
        if self.state != "dispatching" or not reason.startswith(SCHEDULED_RIDER_PREFIX):
            return None
        return reason[len(SCHEDULED_RIDER_PREFIX):] or None

    @property
    def gatherable(self) -> bool:
        """A deck message not yet sent that may go together with others (#5228): no hold,
        no held answer and no files, whose delivery is its text alone."""
        return (
            self.state == "scheduled"
            # A registration can move independently of every other batch member.
            and not self.id.startswith("work-event:pre-review:")
            and self.hold_reason is None
            and self.interaction_answer is None
            and not self.attachments
        )

    @property
    def images(self) -> list[Path]:
        return [item.path for item in self.attachments if item.kind == "image"]

    @property
    def files(self) -> list[Path]:
        return [item.path for item in self.attachments if item.kind == "file"]

    def hold_expired(self, now: datetime) -> bool:
        return self.held_for_runtime and now - self.created_at >= HOLD_LIMIT

    @property
    def may_have_reached_the_agent(self) -> bool:
        """A row given up on that the agent may have got anyway (#4106, #5625): the person
        must look at the chat before sending it again."""
        # A batch a restart left mid-send to a leg the chat has left (#5228) may have
        # reached that leg: sending it again could say it all twice.
        if self.batch_leg is not None and self.reason == BATCH_MOVED:
            return True
        if self.interaction_answer is None:
            return self.reason in (
                MAYBE_SENT_REASON,
                HOLD_EXPIRED_MID_SEND_REASON,
                ATTACHMENTS_LOST_MID_SEND_REASON,
            )
        return self.reason in (
            QUESTION_GONE_MID_SEND_REASON,
            QUESTION_UNCERTAIN_REASON,
            HOLD_EXPIRED_MID_SEND_REASON,
        )

    @property
    def send_was_tried(self) -> bool:
        """Whether this row may already have gone out, so giving up cannot say it did not."""
        return self.state != "scheduled" or (
            self.interaction_answer is not None and self.interaction_answer.attempted
        )


@dataclass(frozen=True)
class ScheduledTarget:
    account: Account
    session: Session
    provider: SessionProvider


@dataclass(frozen=True)
class _Choice:
    """The agent a chat's message goes to now (#5625)."""

    target: ScheduledTarget | None  # None while that agent cannot be handed anything
    leg: str | None  # the agent the chat is with, loaded or not
    newest: tuple[str | None] | None = None  # the chat's last stored agent when chosen
    behind: bool = False  # this process has not loaded that agent
    loaded: bool = True  # that agent itself is loaded here


class _Next(Enum):
    """What to do with a row whose send has begun (#5625)."""

    SEND = auto()  # to the same agent, under the same id
    DONE = auto()  # settled
    AGAIN = auto()  # changed on disk: read the chat's rows afresh
    WAIT = auto()  # not now; the chat's other rows wait behind it
    UNKNOWN = auto()  # nobody can tell yet; the chat's other rows go on
    HELD = auto()  # another process is sending it


def _must_wait(
    message: ScheduledMessage, target: ScheduledTarget, injector: InjectionService
) -> bool:
    """Whether a due row should wait instead of being handed to a chat that cannot take it.

    Any row waits while the chat is the deck's own and its runtime cannot be reached
    (#2847). A held row also waits through the moment after the runtime returns and
    before the chat's controls are projected again; its 30-minute limit bounds that.

    A held answer goes to the question box, not into a new turn, so INJECT says nothing
    about it: it waits exactly while the box cannot be read (#4106). That includes a web
    process that has not reached the runtime since it started.
    """
    if message.interaction_answer is not None:
        return target.provider.runtime_unreachable(
            target.account, target.session
        ) or target.provider.interactions_unknown(target.account)
    if Capability.INJECT in target.session.capabilities or injector.can_queue(
        target.session.key
    ):
        return False
    return message.held_for_runtime or target.provider.runtime_unreachable(
        target.account, target.session
    )


def _keeps_its_leg(message: ScheduledMessage) -> bool:
    """A deck message that goes in the batch form even alone, keeping its leg (#5333)."""
    return message.id.startswith("work-notice-wake:")


def batch_text(members: Iterable[ScheduledMessage]) -> str:
    """The one message several deck messages go as, oldest first (#5228)."""
    rows = list(members)
    head = (
        f"AgentDeck: {len(rows)} deck messages arrived together. Name each one in your "
        "reply. Ask at most one question, the one that matters most; say the others are "
        "waiting, and ask them in later turns."
    )
    parts = [f"Message {index} of {len(rows)}:\n{row.text}" for index, row in enumerate(rows, 1)]
    return "\n\n".join([head, *parts])


def _retry_still_applies(message: ScheduledMessage, session: Session) -> bool:
    """Whether a quota retry would still be sent: its chat is as the limit stopped it.

    True for a row that is no quota retry.
    """
    retry = message.quota_retry
    if retry is None:
        return True
    source, reset_epoch = retry
    reset = session.automatic_retry_at
    return bool(
        session.key == source
        and session.turn_failed
        and reset is not None
        and abs(reset.timestamp() - reset_epoch) < 1.0
    )


class ScheduledMessageService:
    """Claim due rows and hand them to ``InjectionService`` with a stable ID.

    A row is marked ``dispatching`` before provider I/O. If the web process dies
    in that gap, the next process retries the same client action ID; the
    persistent provider runtime's delivery fence then returns the original
    receipt instead of writing a second user message.

    The row names the one agent and the one process of its send (#5625). Another process
    touches it only once that one has exited, and no other agent ever gets it: when the
    chat has moved, the first agent's receipt only decides what the person is told.
    """

    def __init__(
        self,
        store,
        injector: InjectionService,
        resolve_target: Callable[[str], ScheduledTarget | None],
        *,
        resolve_answer_target: Callable[[str], ScheduledTarget | None] | None = None,
        has_receipt: Callable[[str, str], Awaitable[bool]] | None = None,
        current_session: Callable[[str], Session | None] = lambda _chat_id: None,
        session_known: Callable[[str], bool] = lambda _session_key: True,
        on_change: Callable[[str], None] | None = None,
        on_delivering: Callable[[str], None] | None = None,
        on_delivered: Callable[[str, str], None] | None = None,
        voice_line: Callable[[ScheduledMessage, ScheduledTarget], str] | None = None,
        still_wanted: Callable[[ScheduledMessage, Session], bool] | None = None,
        gathers: Callable[[str], bool] = lambda _chat_id: False,
        too_long: Callable[[str], bool] = lambda _text: False,
        bus=None,
        predecessors: Callable[[], Iterable[Hashable]] = frozenset,
        alive: Callable[[Hashable], bool] = still_running,
        stop_predecessor: Callable[[Hashable], None] = stop_process,
        chat_leg: Callable[[str], tuple[str | None, str | None]] | None = None,
        load_leg: Callable[[str], Awaitable[None]] | None = None,
        owner: str | None = None,
        exited: Callable[[str], bool] = owner_exited,
    ) -> None:
        self._store = store
        self._injector = injector
        self._resolve_target = resolve_target
        # A held answer's chat need not be able to take a new turn (#4106).
        self._resolve_answer_target = resolve_answer_target or resolve_target
        self._has_receipt = has_receipt
        # The chat's current leg whether or not it can take a message now, for what the
        # page shows; None while it is not known.
        self._current_session = current_session
        # Whether a scan has found this leg yet: until then an older one stands in for it.
        self._session_known = session_known
        self._on_change = on_change or (lambda _chat_id: None)
        self._on_delivering = on_delivering or (lambda _session_key: None)
        # A held send is a person's message, so a parked card's answer is relayed from
        # here, once it reached the agent, never when it was held (#2847 review). Run in a
        # thread: it reads the board and writes the instance's state file.
        self._on_delivered = on_delivered or (
            lambda _session_key, _message: None
        )
        # The line a deck message gains while its chat is in voice mode (#3875), asked
        # as it goes, so it follows voice mode then rather than at scheduling. The row
        # keeps its own text.
        self._voice_line = voice_line or (lambda _message, _target: "")
        # Whether an unsent row is still to go, asked just before its claim: an epic's
        # hourly wake whose Work moved, was stopped or spoke since is cancelled (#5092).
        self._still_wanted = still_wanted or (lambda _message, _session: True)
        # Whether a chat's deck messages wait a moment and go together (#5228): the deck
        # chat's, whose voice replies were muddled by several arriving at once. A batch
        # holds no more than the deck's length limit lets one message say.
        self._gathers = gathers
        self._too_long = too_long
        # When each gathering chat's deck messages go at the latest, unless a chat change
        # or a new row comes first. In memory: a web restart starts the wait again.
        self._gather_deadlines: dict[str, datetime] = {}
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._chat_tasks: dict[str, asyncio.Task] = {}
        # The deck's event bus. A chat whose due row could not go yet — no target while
        # discovery warms up, a runtime that is restarting, an outcome nobody reported —
        # is waiting on its chat to change, and a chat change is a ``sessions`` publish.
        self._bus = bus
        # Chats whose due rows are waiting on a chat change, and are not tried again until
        # one arrives (or their hold runs out): retrying them on every other wake would
        # spin, since a finished attempt is itself a wake.
        self._blocked: set[str] = set()
        # When the earliest held row still due runs out its 30 minutes.
        self._hold_deadline: datetime | None = None
        # When each held answer stops waiting for its question to show, once the runtime
        # is back. In memory: a web restart only gives the question another minute.
        self._question_deadlines: dict[str, datetime] = {}
        # The web workers that were running beside this one when it started (#5107).
        # Until every one has exited this process sends nothing and settles nothing:
        # one of them may still be sending the same rows, and a second send of a row
        # whose text came out different (its voice line) was refused as a conflict and
        # shown as "Not sent" though the agent had it. Only their exit lets this one
        # go; the supervisor's drained command names no worker, so it is no proof.
        self._predecessors_of = predecessors
        self._alive = alive
        self._stop_predecessor = stop_predecessor
        self._waiting_for: set[Hashable] = set()
        # The chat's last stored agent and the agent it is with, loaded here or not (#5625).
        self._chat_leg = chat_leg
        # Brings back an agent this process let go, as opening its chat does (#6322).
        self._load_leg = load_leg
        self._owner = owner or process_owner()
        self._exited = exited
        # When a row nobody can settle yet is looked at again, and when the deck gives up
        # on it. In memory: a web restart starts the ten minutes again.
        self._looks: dict[str, datetime] = {}
        self._give_ups: dict[str, datetime] = {}

    def start(self) -> None:
        if self._task is not None:
            return
        # Taken now, not when the loop first runs: a worker that starts later is this
        # one's replacement, never something to wait for.
        self._waiting_for = set(self._predecessors_of())
        self._task = asyncio.create_task(self._run(), name="scheduled-messages")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
        for delivery in self._chat_tasks.values():
            delivery.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            if task is not None:
                await task
        await asyncio.gather(*self._chat_tasks.values(), return_exceptions=True)
        self._chat_tasks.clear()

    def schedule(self, message: ScheduledMessage) -> ScheduledMessage | None:
        recorded = self._store.record_scheduled_message(message)
        if recorded is not None:
            self._on_change(message.chat_id)
            # A new row is worth one try even for a chat that was waiting: it may be the
            # first row its chat can take.
            self._blocked.discard(message.chat_id)
            self._wake.set()
        return recorded

    def note_stored(self) -> None:
        """Another process stored rows (the services process, #4016): look at every chat."""
        self._blocked.clear()
        self._wake.set()

    def load_scheduled_message(self, message_id: str) -> ScheduledMessage | None:
        """The original receipt, including the recipient even after a Work changes hands."""
        return self._store.load_scheduled_message(message_id)

    def exists(self, message_id: str) -> bool:
        """Whether any row, in any state, is stored under this id."""
        return self._store.has_scheduled_message(message_id)

    def state_of(self, message_id: str) -> str | None:
        """The stored row's state under this id, or None when there is none (#5028)."""
        return self._store.scheduled_message_state(message_id)

    def ids_since(self, chat_id: str, prefix: str, since: datetime) -> list[str]:
        """Ids starting with ``prefix`` stored for ``chat_id`` since ``since`` (#4253)."""
        return self._store.scheduled_message_ids_since(chat_id, prefix, since)

    def ids_with_prefix_since(self, prefix: str, since: datetime) -> list[str]:
        """Ids starting with ``prefix`` stored for any chat since ``since`` (#5204)."""
        return self._store.scheduled_message_ids_with_prefix_since(prefix, since)

    def ids_with_prefix_sent_since(self, prefix: str, since: datetime) -> list[str]:
        """Ids starting with ``prefix`` handed to a runtime, or tried, since ``since``
        (#5204)."""
        return self._store.scheduled_message_ids_with_prefix_sent_since(prefix, since)

    def visible(self, chat_id: str) -> tuple[ScheduledMessage, ...]:
        """The chat's waiting bubbles, without a quota retry that would not be sent (#4671).

        A chat that moved to another account leaves its retry stored until the reset. It is
        hidden rather than cancelled: the move may come to nothing, or the same chat may
        stop on the same reset again, and a cancelled retry is never made again.
        """
        messages = self._store.load_visible_scheduled_messages(chat_id)
        if not any(m.quota_retry and m.state == "scheduled" for m in messages):
            return messages
        session = self._current_session(chat_id)
        return tuple(
            m for m in messages if m.state != "scheduled" or not self._known_stale(m, session)
        )

    def _known_stale(self, message: ScheduledMessage, session: Session | None) -> bool:
        """Whether a waiting quota retry is known not to be sent; not knowing is no proof."""
        if message.quota_retry is None or session is None:
            return False
        source, _reset = message.quota_retry
        if not self._session_known(source):
            return False
        if session.key == source and Capability.INJECT not in session.capabilities:
            # A leg its runtime has not reported yet, as after a restart, reads as not
            # failed and without a reset.
            return False
        return not _retry_still_applies(message, session)

    def pending_ids(self) -> frozenset[str]:
        """Deferred turns that still own a future delivery."""
        return self._store.pending_scheduled_message_ids()

    def unsent(self, prefix: str) -> dict[str, str]:
        """The chat of each row not sent yet whose id starts with ``prefix`` (#5535)."""
        return self._store.unsent_scheduled_message_chats(prefix)

    def cancelled_retry_ids(self) -> frozenset[str]:
        """Quota retries a person cancelled before any send (#4074)."""
        return self._store.cancelled_scheduled_message_ids(QUOTA_RETRY_PREFIX)

    def handoffs(self, now: datetime, since: datetime) -> dict[str, datetime]:
        """Chats a message was handed to at or after ``since`` (#3084)."""
        return self._store.scheduled_message_handoffs(now, since)

    def cancel(self, message_id: str, chat_id: str) -> bool:
        message = self._store.load_scheduled_message(message_id)
        cancelled = self._store.cancel_scheduled_message(message_id, chat_id)
        if cancelled:
            if message is not None:
                cleanup_uploaded_files([item.path for item in message.attachments])
            self._on_change(chat_id)
            self._wake.set()
        return cancelled

    def take_back(self, message_id: str, chat_id: str) -> bool:
        """Cancel the deck's own message if its send has not begun (#6355)."""
        taken = self._store.take_back_scheduled_message(message_id, chat_id)
        if taken:
            self._on_change(chat_id)
            self._wake.set()
        return taken

    def _fail_waiting(self, message: ScheduledMessage, reason: str) -> None:
        """Report a message that never left the store unsent, and drop its files."""
        if self._store.fail_waiting_scheduled_message(message.id, reason):
            cleanup_uploaded_files([item.path for item in message.attachments])
            self._on_change(message.chat_id)

    def _fail_mid_send(
        self, message: ScheduledMessage, reason: str, *, keep_files: bool = False
    ) -> bool:
        """Settle only the row we read. An uncertain send still owns its uploads."""
        if not self._store.settle_scheduled_message(
            message.id, "failed", reason, seen=message
        ):
            return False
        self._forget(message.id)
        if not keep_files and not replace(message, reason=reason).may_have_reached_the_agent:
            cleanup_uploaded_files([item.path for item in message.attachments])
        self._on_change(message.chat_id)
        return True

    def _delivered(self, message: ScheduledMessage, members: Iterable[ScheduledMessage]) -> None:
        if not self._store.settle_scheduled_message(message.id, "delivered", seen=message):
            return
        self._forget(message.id)
        for member in members:
            self._on_delivered(message.sent_leg, member.text)
        self._on_change(message.chat_id)

    def _forget(self, message_id: str) -> None:
        self._looks.pop(message_id, None)
        self._give_ups.pop(message_id, None)

    def _look_again(self, message_id: str) -> None:
        self._looks[message_id] = datetime.now(UTC) + OUTCOME_LOOK

    def _out_of_time(self, message_id: str) -> bool:
        """Whether this row has been unsettled for the whole limit, counted from here."""
        now = datetime.now(UTC)
        return now >= self._give_ups.setdefault(message_id, now + OUTCOME_LIMIT)

    def _unknown(self, message: ScheduledMessage) -> _Next:
        """Nobody can tell yet whether a begun send arrived: look again, or say so."""
        if self._out_of_time(message.id) and self._fail_mid_send(message, MAYBE_SENT_REASON):
            return _Next.DONE
        self._look_again(message.id)
        return _Next.UNKNOWN

    def _gave_up_on_agent(self, message: ScheduledMessage) -> bool:
        """Whether a waiting row's newest agent never showed up (#5625). Until then it is
        asked for again each minute: a read that failed once may work (#6322)."""
        if not self._out_of_time(message.id):
            self._look_again(message.id)
            self._looks[message.id] = min(self._looks[message.id], self._give_ups[message.id])
            return False
        self._forget(message.id)
        self._fail_waiting(message, AGENT_NOT_LOADED_REASON)
        return True

    def _choose(self, chat_id: str) -> _Choice:
        """The agent this chat's message goes to now. An older one never stands in for the
        newest because only it is loaded here (#5625)."""
        # Read before the target, so a move in between fails the claim.
        seen = self._chat_leg(chat_id) if self._chat_leg is not None else None
        target = self._resolve_target(chat_id)
        session = target.session if target is not None else self._current_session(chat_id)
        if seen is None:
            leg = session.key if session is not None else None
            return _Choice(target, leg, loaded=session is not None)
        newest, leg = seen
        loaded = session is not None and session.key == leg
        behind = leg is not None and not loaded
        return _Choice(None if behind else target, leg, (newest,), behind, loaded)

    async def _choose_loaded(self, chat_id: str) -> _Choice:
        """``_choose``, after asking for an agent that is not loaded: a finished Work's chat
        is let go from memory, and no scan brings it back by itself (#6322)."""
        choice = self._choose(chat_id)
        if not choice.behind or self._load_leg is None:
            return choice
        await self._load_leg(choice.leg)
        return self._choose(chat_id)

    async def _got_it(self, message: ScheduledMessage) -> bool:
        """Whether the agent this message went to has a receipt that proves it (#5625)."""
        leg = message.sent_leg
        if leg is None:
            return False
        if self._has_receipt is not None:
            return await self._has_receipt(leg, message.id)
        # Without a dedicated reader, the resolver may follow the chat to a new agent.
        target = self._resolve_answer_target(leg)
        if target is None or target.session.key != leg:
            return False
        read = getattr(target.provider, "delivery_client", None)
        client = read(target.account) if read is not None else None
        return client is not None and await client.delivered(target.session.session_id, message.id)

    def _claim(
        self, message: ScheduledMessage, leg: str, newest: tuple[str | None] | None = None
    ) -> ScheduledMessage | None:
        """Begin, repeat or adopt a send, unless the row or the chat moved since read."""
        if not self._store.claim_scheduled_message(
            message.id, leg, self._owner, seen=message, newest=newest
        ):
            return None
        return replace(message, state="dispatching", sent_leg=leg, sent_by=self._owner)

    async def _recover(
        self, message: ScheduledMessage, choice: _Choice
    ) -> tuple[ScheduledMessage, _Next]:
        """Decide about a row whose send has already begun (#5625)."""
        if message.sent_by not in (None, self._owner) and not self._exited(message.sent_by):
            self._look_again(message.id)
            return message, _Next.HELD
        if message.interaction_answer is not None:
            return message, _Next.SEND  # its question tells, and it never moves
        bound = message.memory_wake_source or message.batch_leg
        if message.sent_leg is None:
            # Begun before sends were written down: one process takes it up as its own.
            leg = bound or choice.leg
            if leg is None:
                return message, self._unknown(message)
            if self._claim(message, leg) is None:
                return message, _Next.AGAIN
            message = self._store.load_scheduled_message(message.id) or message
        leg = message.sent_leg
        if message.sent_at and datetime.now(UTC) - message.sent_at > REPEAT_LIMIT:
            self._fail_mid_send(message, MAYBE_SENT_REASON)
            return message, _Next.DONE
        if bound and choice.leg not in (None, leg):
            # A memory wake (#5204) or a batch (#5228) a restart left mid-send replays
            # only to its own leg, whose fence knows whether it already got it; another
            # leg's cannot.
            self._fail_mid_send(message, BATCH_MOVED if message.batch_leg else MEMORY_WAKE_MOVED)
            return message, _Next.DONE
        if choice.leg == leg and choice.loaded:
            self._forget(message.id)
            if choice.target is None or self._injector.can_queue(leg):
                # It cannot take a message now, or the repeat would wait behind others and
                # could outlast its receipt. A look, so the limit above is reached (#5625).
                self._look_again(message.id)
                return message, _Next.WAIT
            return message, _Next.SEND
        if message.id in self._looks:
            return message, _Next.UNKNOWN
        if await self._got_it(message):
            self._delivered(message, self._members(message))
            return message, _Next.DONE
        return message, self._unknown(message)

    def _members(self, message: ScheduledMessage) -> Iterable[ScheduledMessage]:
        if message.batch_leg is None:
            return (message,)
        return self._store.scheduled_batch_members(message.id)

    def _give_up(self, message: ScheduledMessage, reason: str, tried_reason: str) -> None:
        """Report a row out of time, saying it may have gone out if a send was tried."""
        wording = tried_reason if message.send_was_tried else reason
        if message.state == "scheduled":
            self._fail_waiting(message, wording)
        else:
            self._fail_mid_send(message, wording)

    async def dispatch_due(
        self, now: datetime | None = None, *, skip_waiting: bool = False
    ) -> None:
        """Hand every due row to its chat's delivery task.

        ``skip_waiting`` is the loop's: a chat whose rows are waiting on a chat change is
        left alone until one arrives. A direct call tries every chat.
        """
        now = now or datetime.now(UTC)
        grouped: dict[str, list[ScheduledMessage]] = {}
        hold_deadline: datetime | None = None
        for message in self._store.load_due_scheduled_messages(now):
            grouped.setdefault(message.chat_id, []).append(message)
            if message.held_for_runtime:
                expires = message.created_at + HOLD_LIMIT
                hold_deadline = expires if hold_deadline is None else min(hold_deadline, expires)
        self._hold_deadline = hold_deadline
        due = {message.id for messages in grouped.values() for message in messages}
        self._question_deadlines = {
            key: moment for key, moment in self._question_deadlines.items() if key in due
        }
        self._gather_deadlines = {
            key: moment for key, moment in self._gather_deadlines.items() if key in grouped
        }
        self._looks = {key: moment for key, moment in self._looks.items() if key in due}
        self._give_ups = {key: moment for key, moment in self._give_ups.items() if key in due}
        for chat_id, messages in grouped.items():
            if (
                skip_waiting
                and chat_id in self._blocked
                and not any(self._looks.get(m.id, now) < now for m in messages)
            ):
                continue
            running = self._chat_tasks.get(chat_id)
            if running is not None and not running.done():
                continue
            task = asyncio.create_task(
                self._deliver_chat(chat_id, tuple(messages)),
                name=f"scheduled-message:{chat_id}",
            )
            self._chat_tasks[chat_id] = task
            task.add_done_callback(
                lambda done, key=chat_id: self._delivery_done(key, done)
            )

    def _delivery_done(self, chat_id: str, task: asyncio.Task) -> None:
        if self._chat_tasks.get(chat_id) is task:
            self._chat_tasks.pop(chat_id, None)
        if task.cancelled():
            return
        if task.exception() is not None:
            exc = task.exception()
            log.error(
                "scheduled message delivery failed for %s",
                chat_id,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            self._blocked.add(chat_id)
        elif task.result() is False:
            # Completion is not evidence of progress: an unresolved target leaves the
            # same row due. That chat waits for a chat change instead of being retried
            # at once, which would spin (#2865).
            self._blocked.add(chat_id)
        else:
            self._blocked.discard(chat_id)
        # Anything else that became due for another chat meanwhile goes now.
        self._wake.set()

    async def _deliver_chat(
        self, chat_id: str, messages: tuple[ScheduledMessage, ...]
    ) -> bool:
        # Settle every expired held row before anything below can stop the pass: a
        # wake-on row ahead of it waits with no limit, and a held row queued behind
        # one must still be given up after its 30 minutes (#2847 review). A row left
        # mid-handoff is bounded too, or it would read "Sending now…" forever.
        now = datetime.now(UTC)
        live = []
        for message in messages:
            if self._looks.get(message.id, now) <= now:
                self._looks.pop(message.id, None)
            if not message.hold_expired(now):
                live.append(message)
                continue
            if message.state == "dispatching":
                # Another process may be sending it, or its old agent may know (#5625).
                message, step = await self._recover(message, await self._choose_loaded(chat_id))
                if step in (_Next.HELD, _Next.UNKNOWN):
                    live.append(message)  # each has a limit of its own
                    continue
                if step is _Next.AGAIN:
                    return True
                if step is _Next.DONE:
                    continue
            self._give_up(message, HOLD_EXPIRED_REASON, HOLD_EXPIRED_MID_SEND_REASON)
        gathers = self._gathers(chat_id)
        gathered: list[ScheduledMessage] = []
        handed = unknown = False
        for message in live:
            if message.rides_in is not None:
                # Its batch row sends it and settles it, in one transaction (#5228).
                continue
            # Legacy notices outlive their review_alert rows. Drop only unsent deck
            # messages, before batching. Mid-send retries keep their original payload.
            if (
                message.gatherable
                and message.id.startswith("review-")
                and message.text in _OBSOLETE_REVIEW_NOTICES
            ):
                self.cancel(message.id, message.chat_id)
                continue
            if message.state == "scheduled" and message.id.startswith("work-event:pre-review:"):
                if not self._store.checklist_wanted(message):
                    self.cancel(message.id, message.chat_id)
                    continue
            if gathers and message.gatherable:
                # Waits for the rest of the chat's rows to go first, never blocks them.
                gathered.append(message)
                continue
            waiting = message.state == "scheduled"
            # A ``dispatching`` row is one a web restart left mid-handoff. It is
            # retried under the same id, so the runtime's fence replays a write
            # that already happened; it still waits for the runtime and still
            # checks its files, exactly like a fresh row (#2847 review).
            answer = message.interaction_answer
            choice = (
                await self._choose_loaded(chat_id)
                if answer is None
                else _Choice(self._resolve_answer_target(answer.session_key), answer.session_key)
            )
            if not waiting:
                message, step = await self._recover(message, choice)
                if step is _Next.DONE:
                    continue
                if step is _Next.UNKNOWN:
                    unknown = True
                    continue
                if step is not _Next.SEND:
                    return step is _Next.AGAIN
            elif choice.behind:
                # The rows after it still count their own time, and a held answer, whose
                # agent may be loaded, still goes.
                unknown = not self._gave_up_on_agent(message) or unknown
                continue
            elif answer is None:
                self._forget(message.id)
            target = choice.target
            if target is None:
                # Discovery may still be warming after a web restart. Leave the
                # row scheduled and retry on the next chat change (#2865).
                return False
            if not _retry_still_applies(message, target.session):
                if waiting:
                    self.cancel(message.id, message.chat_id)
                else:
                    self._fail_mid_send(message, QUOTA_RETRY_SUPERSEDED)
                continue
            if waiting and not self._still_wanted(message, target.session):
                # Only a row still unsent: one in delivery is retried under its own id.
                self.cancel(message.id, message.chat_id)
                continue
            if (
                not waiting
                and message.id.startswith(SPEC_APPROVAL_PREFIX)
                and not self._still_wanted(message, target.session)
            ):
                # A recovered approval whose Work moved on (#5383): never sent again, and
                # never said to be unsent, since the first try may have reached the agent.
                self._fail_mid_send(message, SPEC_APPROVAL_STALE_MID_SEND_REASON)
                continue
            if _must_wait(message, target, self._injector):
                # The chat is the deck's own and its runtime is restarting: wait for
                # its chat to change instead of failing the send (#2847, #2865).
                self._question_deadlines.pop(message.id, None)
                if not waiting:
                    self._look_again(message.id)  # so its age limit is reached (#5625)
                return False
            if message.interaction_answer is not None:
                handed = True
                if await self._deliver_answer(message, target, message.interaction_answer):
                    continue
                return False
            if any(not item.path.is_file() for item in message.attachments):
                # A reboot can empty the temporary folder; a message read without the
                # files it refers to would be read wrongly, so it is not sent.
                if waiting:
                    self._fail_waiting(message, ATTACHMENTS_LOST_REASON)
                else:
                    self._fail_mid_send(message, ATTACHMENTS_LOST_MID_SEND_REASON)
                continue
            message = self._claim(message, target.session.key, choice.newest)
            if message is None:
                return True  # it or its chat changed: read both again
            if message.batch_leg is not None:
                # A batch a restart left mid-send goes again exactly as it went (#5228).
                line = message.batch_line
            else:
                line = self._voice_line(message, target)
            members = self._members(message)
            handed = True
            if not await self._hand_over(chat_id, message, target, line, members):
                return False
        # Rows may have arrived while a send was awaited: a fresh pass gathers from what
        # is due then, and still sends any other row first (#5228 review).
        if gathered and not handed:
            return await self._deliver_gathered(chat_id, gathered) and not unknown
        return not unknown

    async def _deliver_gathered(
        self, chat_id: str, rows: list[ScheduledMessage]
    ) -> bool:
        """Send the deck chat's due deck messages together, once no more arrive (#5228).

        They wait until the newest has been due ``GATHER_QUIET`` and while the chat runs a
        turn or owes an answer, ``GATHER_LIMIT`` past the oldest at most. Then as many as
        fit one message go as one; one alone goes as itself. False while they wait.
        """
        choice = await self._choose_loaded(chat_id)
        if choice.behind:
            return all([self._gave_up_on_agent(message) for message in rows])
        for message in rows:
            self._forget(message.id)
        target = choice.target
        if target is None:
            return False
        wanted = []
        for message in rows:
            if self._still_wanted(message, target.session):
                wanted.append(message)
            else:
                self.cancel(message.id, message.chat_id)
        if not wanted:
            self._gather_deadlines.pop(chat_id, None)
            return True
        if _must_wait(wanted[0], target, self._injector):
            return False
        now = datetime.now(UTC)
        limit = min(message.due_at for message in wanted) + GATHER_LIMIT
        quiet = max(message.due_at for message in wanted) + GATHER_QUIET
        key = target.session.key
        # Best effort: a turn that starts between this read and the send is not waited for.
        busy = self._injector.session_busy(key) or self._injector.awaits_answer(key)
        if now < limit and (now < quiet or busy):
            self._gather_deadlines[chat_id] = limit if busy else min(quiet, limit)
            return False
        self._gather_deadlines.pop(chat_id, None)
        batch = ScheduledMessage(
            id=f"{SCHEDULED_BATCH_PREFIX}{uuid.uuid4().hex}",
            chat_id=chat_id,
            text="",
            due_at=now,
            created_at=now,
        )
        line = self._voice_line(batch, target)
        members: list[ScheduledMessage] = []
        for message in wanted:
            text = batch_text([*members, message])
            if members and self._too_long(f"{text}\n\n{line}" if line else text):
                break  # the rest go in the next pass
            members.append(message)
        # A Work notice's wake goes in the batch form even alone (#5333): the notes it carries
        # are kept under its id, so a send a restart cut short must replay to its own leg.
        if len(members) < 2 and not _keeps_its_leg(members[0]):
            single = members[0]
            single = self._claim(single, key, choice.newest)
            if single is None:
                return True
            return await self._hand_over(
                chat_id, single, target, self._voice_line(single, target), (single,)
            )
        batch = replace(
            batch,
            text=batch_text(members) if len(members) > 1 else members[0].text,
            state="dispatching",
            hold_reason=f"{SCHEDULED_BATCH_PREFIX}{key}\n{line}",
            sent_leg=key,
            sent_by=self._owner,
        )
        if not self._store.form_scheduled_batch(
            batch, [message.id for message in members], choice.newest
        ):
            # One of them was cancelled or sent, or the chat moved: look again next pass.
            return True
        return await self._hand_over(chat_id, batch, target, line, members)

    async def _hand_over(
        self,
        chat_id: str,
        message: ScheduledMessage,
        target: ScheduledTarget,
        line: str,
        members: Iterable[ScheduledMessage],
    ) -> bool:
        """Send a claimed row with ``line`` added and settle it; False when its outcome is
        not known, leaving it ``dispatching`` for a retry under the same id.

        Each of ``members`` is reported delivered with its own text: for a batch, every row
        it carried, so another Work's agent's message stays one (#3909, #5228).
        """
        # Includes recovered dispatches and batches made before checklists went solo.
        # Never replay a possibly sent batch with stale instructions or a different body.
        if any(
            m.id.startswith("work-event:pre-review:") and not self._store.checklist_wanted(m)
            for m in members
        ):
            self._fail_mid_send(message, MAYBE_SENT_REASON)
            return True
        self._on_change(chat_id)
        self._on_delivering(target.session.key)
        uploads = (
            {"images": message.images, "files": message.files}
            if message.attachments
            else {}
        )
        result = await self._injector.start(
            target.account,
            target.session,
            target.provider,
            f"{message.text}\n\n{line}" if line else message.text,
            **uploads,
            effort=message.effort,
            client_action_id=message.id,
            allow_over_budget=True,
            repeat=message.sent_at is not None,
        )
        if not result.accepted:
            # A repeat is refused here, but the first send may have arrived (#5625).
            refused = result.reason or "delivery refused"
            self._fail_mid_send(message, MAYBE_SENT_REASON if message.sent_at else refused)
            return True
        # start() publishes the new mutable queue item before returning.
        # Keep it across the wait: status() only shows the last twelve items,
        # so a busy chat can evict this message before its delivery settles.
        # A replay may also leave an older item with the same action ID.
        status = self._injector.status(target.session.key)
        item = next(
            (
                item
                for item in reversed(status.items if status is not None else ())
                if item.client_action_id == message.id
            ),
            None,
        )
        await self._injector.wait_for_delivery(target.session.key)
        if item is None or item.state not in {"accepted", "observed", "complete", "failed"}:
            # Missing evidence is not success or proof that nothing was sent.
            # Leave the row dispatching for recovery under the same stable ID.
            log.warning("scheduled message outcome unavailable for %s", message.id)
            self._look_again(message.id)
            return False
        if item.state == "failed":
            # A first send: the queue's own "Not sent" row offers it again. A repeat: this
            # row says it may have been sent, and the queue shows nothing (#5625). The files
            # stay, because the agent may already be reading them.
            reason = MAYBE_SENT_REASON if message.sent_at else item.reason or "delivery failed"
            failed = self._fail_mid_send(message, reason, keep_files=True)
            if failed and message.batch_leg is not None and message.sent_at is None:
                # The queue's own "Not sent" row shows it and sends it again (#5228
                # review): the batch row steps aside, so it never shows twice or stale.
                self._store.cancel_scheduled_message(message.id, chat_id)
        else:
            self._delivered(message, members)
        return True

    def clear_answer_notices(self, chat_id, session_key, box, closed):
        keys = {key for q, key in step_questions.question_keys(box).items() if q in closed}
        return bool(keys) and self._store.clear_answer_notices(chat_id, session_key, keys)

    async def _deliver_answer(
        self, message: ScheduledMessage, target: ScheduledTarget, answer: HeldAnswer
    ) -> bool:
        """Give a held answer to its question box; False while it must wait (#4106).

        The fence is the question itself: an answer the agent received closes it, so a
        row left mid-handoff is sent again only while the question is still open.
        """
        live = target.provider.live_interaction(target.account, target.session)
        if not answer.still_open_in(live):
            now = datetime.now(UTC)
            deadline = self._question_deadlines.setdefault(
                message.id, now + QUESTION_RETURN_WAIT
            )
            if now < deadline:
                return False
            del self._question_deadlines[message.id]
            self._give_up(message, QUESTION_GONE_REASON, QUESTION_GONE_MID_SEND_REASON)
            return True
        self._question_deadlines.pop(message.id, None)
        answers = answer.answers_for(live)
        # The same per-question admission as an answer sent from the box (#4980): of a
        # held answer and one sent as the runtime returns, only one reaches the agent.
        decision = answer.decision or ""
        dismissed = (
            decision.removeprefix("dismiss:") if decision.startswith("dismiss:") else None
        )
        claims = (
            step_questions.answer_claims(live, answers, answer.session_key, dismissed)
            if hasattr(self._store, "claim_answers")
            else {}
        )
        gate = await step_questions.admit(self._store, message.chat_id, claims)
        try:
            if gate.failed:
                return False  # unrecorded is not admitted: try again on the next change
            if gate.first is not None:
                self._give_up(message, QUESTION_TAKEN_REASON, QUESTION_TAKEN_REASON)
                return True
            # The box could have changed while waiting for another submission.
            current = target.provider.live_interaction(target.account, target.session)
            if (
                not answer.still_open_in(current)
                or answer.answers_for(current) != answers
                or (
                    claims
                    and step_questions.answer_claims(
                        current, answers, answer.session_key, dismissed
                    )
                    != claims
                )
            ):
                gate.release()
                return False
            live = current
            claimed = self._claim(message, answer.session_key)
            if claimed is None:
                gate.release()
                return True
            self._on_change(message.chat_id)
            result = await target.provider.answer_live_interaction(
                target.account,
                target.session,
                live,
                answers=answers,
                decision=answer.decision,
            )
            if result.runtime_unreachable:
                # It went away again, perhaps after taking the answer: the row stays
                # mid-handoff, and the question being open or not settles it on its return.
                return False
            if result.accepted:
                self._store.settle_scheduled_message(message.id, "delivered", seen=claimed)
                if not result.write_uncertain:
                    self.clear_answer_notices(
                        message.chat_id, answer.session_key, live, answer.closes
                    )
            else:
                if not result.write_uncertain:
                    gate.release()
                self._store.settle_scheduled_message(
                    message.id,
                    "failed",
                    QUESTION_UNCERTAIN_REASON
                    if result.write_uncertain
                    else result.reason or "delivery refused",
                    seen=claimed,
                )
            self._on_change(message.chat_id)
            return True
        finally:
            gate.done()

    def next_due(self, now: datetime) -> datetime | None:
        """When the next row falls due, or a held row runs out of time (#2865).

        A row scheduled for later is due at its own ``due_at``; a held row waiting on its
        runtime is given up at ``created_at + HOLD_LIMIT``, and a held answer whose runtime
        is back but whose question has not shown at its own deadline. None when none is
        pending. A store without the lookup (a test fake) has no future rows to offer.
        """
        moments = [] if self._hold_deadline is None else [self._hold_deadline]
        moments.extend(self._question_deadlines.values())
        moments.extend(self._gather_deadlines.values())
        moments.extend(self._looks.values())
        later = getattr(self._store, "next_scheduled_message_due", None)
        if later is not None:
            upcoming = later(now)
            if upcoming is not None:
                moments.append(upcoming)
        future = [moment for moment in moments if moment > now]
        return min(future) if future else None

    async def _run(self) -> None:
        """Deliver due rows, then sleep until something changes or the next deadline (#2865).

        No tick: `schedule` and `cancel` wake the loop, a finished delivery wakes it, a
        chat change on the bus wakes it while some chat's rows are waiting on one, and
        otherwise it sleeps exactly until `next_due`.
        """
        await self._wait_for_predecessors()
        sessions = self._bus.subscribe("sessions") if self._bus is not None else None
        try:
            while True:
                self._wake.clear()
                if sessions is not None:
                    sessions.changed_topics()  # what the pass below sees is now current
                try:
                    await self.dispatch_due(skip_waiting=True)
                except Exception:  # noqa: BLE001 -- one bad row must not kill the clock
                    log.exception("scheduled message sweep failed")
                await self._wait_for_change(sessions)
        finally:
            if sessions is not None:
                sessions.close()

    async def _wait_for_predecessors(self) -> None:
        """Hold every pass until each web worker this one replaced has exited (#5107).

        Only its exit ends the wait. One still there after ``PREDECESSOR_WAIT_LIMIT_S``
        is stopped, and this one still waits until it is gone: it never sends beside one it
        recorded. One missed at start or misread as gone is an accepted limit (owner,
        #5107)."""
        told = False
        stopped = False
        loop = asyncio.get_running_loop()
        stop_at = loop.time() + PREDECESSOR_WAIT_LIMIT_S
        while True:
            self._waiting_for = {item for item in self._waiting_for if self._alive(item)}
            if not self._waiting_for:
                if told:
                    log.info("scheduled messages: the replaced web worker exited; sending")
                return
            names = ", ".join(str(item) for item in sorted(self._waiting_for, key=str))
            if not told:
                log.info(
                    "scheduled messages: waiting for web worker(s) %s to exit before sending",
                    names,
                )
                told = True
            if not stopped and loop.time() >= stop_at:
                log.warning(
                    "scheduled messages: web worker(s) %s still there after %.0f s; stopping",
                    names,
                    PREDECESSOR_WAIT_LIMIT_S,
                )
                for item in list(self._waiting_for):
                    self._stop_predecessor(item)
                stopped = True
            await asyncio.sleep(PREDECESSOR_POLL_S)

    async def _wait_for_change(self, sessions) -> None:
        due = self.next_due(datetime.now(UTC))
        timeout = None if due is None else max(0.0, (due - datetime.now(UTC)).total_seconds())
        waits = [asyncio.ensure_future(self._wake.wait())]
        if sessions is not None and self._blocked:
            if sessions.changed_topics():
                # A chat changed while the pass ran: the waiting chats are worth a look.
                self._blocked.clear()
                return
            waits.append(asyncio.ensure_future(sessions.get()))
        try:
            done, _pending = await asyncio.wait(
                waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for waiting in waits:
                waiting.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
        # Keep why the wake fired (ADR 0007 rule 4): a chat change that lands together with
        # a `_wake` still releases the waiting chats, or the next pass would skip them and
        # their due rows would wait for another, unrelated chat change (#2865).
        chat_changed = any(waiting.done() and not waiting.cancelled() for waiting in waits[1:])
        if sessions is not None:
            while sessions.get_nowait() is not None:
                chat_changed = True
            if sessions.changed_topics():
                chat_changed = True
        if chat_changed or not self._wake.is_set():
            # A chat change or a deadline: every waiting chat gets another try.
            self._blocked.clear()
