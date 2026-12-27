"""The host-wide heavy-command queue (#1287)."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import conftest as harness
import pytest
from httpx import ASGITransport, AsyncClient
from review_rows import add_review_event

from agentdeck import deck_notices, job_scratch
from agentdeck import jobs as jobs_module
from agentdeck.config import AppConfig, HistoryConfig, JobsConfig
from agentdeck.host_slots import (
    DEFAULT_KUBE_SLOTS,
    DEFAULT_MAC_SLOTS,
    HEAVY_SLOT_ENV,
    HEAVY_SLOT_HELD_ENV,
    KUBE_SLOT_ENV,
    MAC_SLOT_ENV,
    SLOT_DIR_ENV,
    MemoryGate,
    default_heavy_slots,
    desktop_slot_paths,
    heavy_slot_count,
    heavy_slot_is_held,
    hold_slot,
    kube_slot_count,
    kube_slot_paths,
    local_suite_workers,
    mac_slot_count,
    mac_slot_paths,
    slot_paths,
    try_take_slot,
)
from agentdeck.job_scratch import JOB_SCRATCH_ENV
from agentdeck.jobs import (
    CANCELLED,
    DESKTOP,
    DONE,
    FAILED,
    FINISHED_RETENTION_S,
    INTERRUPTED,
    KUBE,
    KUBE_NO_ROOM_EXIT,
    KUBE_PROFILE_ENV,
    LOCAL,
    MAC,
    NOTIFY_GIVE_UP_S,
    NOTIFY_HOST_BUSY_GIVE_UP_S,
    QUEUED,
    QUEUED_TTL_S,
    REMOTE_LANES,
    RUNNING,
    SPILL_PAUSE_S,
    UNREACHABLE_SKIP_S,
    VERIFICATION,
    Job,
    JobError,
    JobQueue,
    NotifyOutcome,
    _can_start_here,
    _Running,
    default_lane,
    job_message,
    lanes_down,
    moved_note,
    spill_back_note,
    spilled_note,
)
from agentdeck.models import InjectResult
from agentdeck.poller_engine import baseline, flaky
from agentdeck.providers.delivery import DeliverResult, SessionDeliveryFence
from agentdeck.runtime import create_runtime_app
from agentdeck.slot_leases import SlotLeases
from agentdeck.verification_baselines import DEFAULT_FILENAME as BASELINE_FILENAME
from agentdeck.verification_baselines import BaselineLedger

SLOW = "import time; time.sleep(30)"


def _queue(
    tmp_path: Path,
    *,
    slots: int = 2,
    kube_slots: int = 2,
    mac_slots: int = 2,
    desktop_slots: int = 1,
    notify=None,
    give_up_s: float = NOTIFY_GIVE_UP_S,
    host_busy_give_up_s: float = NOTIFY_HOST_BUSY_GIVE_UP_S,
    clock=time.time,
    survive_restart: bool = False,
    memory_gate=None,
) -> JobQueue:
    """A queue on its own slot files, so it never contends with the run itself."""
    pool = tmp_path / "slots"
    pool.mkdir(exist_ok=True)
    kube_pool = tmp_path / "kube-slots"
    kube_pool.mkdir(exist_ok=True)
    mac_pool = tmp_path / "mac-slots"
    mac_pool.mkdir(exist_ok=True)
    desktop_pool = tmp_path / "desktop-slots"
    desktop_pool.mkdir(exist_ok=True)
    return JobQueue(
        state_dir=tmp_path / "jobs",
        notify=notify,
        slot_paths=[pool / f"slot-{index}" for index in range(slots)],
        kube_slot_paths=[kube_pool / f"slot-{index}" for index in range(kube_slots)],
        mac_slot_paths=[mac_pool / f"slot-{index}" for index in range(mac_slots)],
        desktop_slot_paths=[desktop_pool / f"slot-{index}" for index in range(desktop_slots)],
        poll_s=0.02,
        notify_retry_s=0.02,
        notify_give_up_s=give_up_s,
        notify_host_busy_give_up_s=host_busy_give_up_s,
        clock=clock,
        survive_restart=survive_restart,
        memory_gate=memory_gate,
    )


class _Clock:
    """A clock the test moves by hand, so hours pass in milliseconds."""

    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


async def _wait_for(predicate, timeout: float = 20.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


async def _settle(queue: JobQueue, job_id: str) -> Job:
    def finished() -> Job | None:
        job = queue.get(job_id)
        return job if job is not None and job.is_final else None

    return await _wait_for(finished, what=f"job {job_id} to finish")


async def test_a_finished_job_tells_the_chat_that_submitted_it(tmp_path):
    told: list[tuple[Job, str]] = []

    async def notify(job: Job, message: str) -> bool:
        told.append((job, message))
        return True

    queue = _queue(tmp_path, notify=notify)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "print('hello from the job')"],
        cwd=str(tmp_path),
        session_key="claude_code:main:sid",
    )
    await _wait_for(lambda: told, what="the completion message")
    await queue.stop()

    final = queue.get(job.id)
    assert final.state == DONE
    assert final.exit_code == 0
    assert "hello from the job" in Path(final.log_path).read_text()
    assert final.result_class == "success"
    assert final.result_id and final.output_sha256
    assert final.output_bytes == len(b"hello from the job\n")
    assert final.diagnostic_excerpt == "hello from the job"
    # The message carries the outcome and enough output to act on without
    # opening the log file.
    _, message = told[0]
    assert job.id in message
    assert "hello from the job" in message
    assert final.log_path in message


async def test_a_rejected_completion_stays_pending_until_a_later_retry(tmp_path):
    attempts = 0

    async def notify(job: Job, message: str) -> bool:
        nonlocal attempts
        attempts += 1
        return attempts > 1

    queue = _queue(tmp_path, notify=notify)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "print('done')"],
        cwd=str(tmp_path),
        session_key="claude_code:main:sid",
    )
    await _wait_for(
        lambda: queue.get(job.id).notified,
        what="the completion retry to succeed",
    )
    delivered_attempts = attempts
    await asyncio.sleep(0.1)
    await queue.stop()

    assert delivered_attempts == 2
    assert attempts == delivered_attempts


async def test_a_completion_that_can_never_be_delivered_stops_retrying(tmp_path):
    """A refusal does not say whether it is permanent (#1299).

    `no worker record for this session` never becomes deliverable, but it looks
    exactly like `that worker is briefly unavailable` — both are `accepted=False`.
    Retrying forever would be free were it not for `_prune` deliberately keeping
    un-notified rows, which together mean one released worker leaves a row and a
    log line per minute for as long as the runtime runs.
    """
    attempts = 0

    async def never(job: Job, message: str) -> bool:
        nonlocal attempts
        attempts += 1
        return False

    # Give up immediately: the job is already older than a zero-second deadline.
    queue = _queue(tmp_path, notify=never, give_up_s=0.0)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "print('done')"],
        cwd=str(tmp_path),
        session_key="claude_code:main:released-worker",
    )
    await _wait_for(lambda: queue.get(job.id).notified, what="the queue to give up")
    settled = attempts
    await asyncio.sleep(0.2)
    await queue.stop()

    # Done trying, and it says why on the row rather than only in a log line.
    assert attempts == settled == 1
    assert "not delivered" in queue.get(job.id).note


def test_a_completion_the_queue_gave_up_on_is_pruned_like_any_other(tmp_path):
    """Giving up has to restore ordinary retention, or the leak is only slower."""
    old = time.time() - 2 * FINISHED_RETENTION_S
    _write_jobs(
        tmp_path,
        [
            _row(id="gave-up", state=DONE, finished_at=old, notified=True,
                 note="its chat was never reachable, so this completion was not delivered"),
            _row(id="still-trying", state=DONE, finished_at=old, notified=False),
        ],
    )
    queue = _queue(tmp_path)

    queue.load()

    assert queue.get("gave-up") is None
    assert queue.get("still-trying") is not None


async def test_a_transient_refusal_is_still_retried_to_success(tmp_path):
    """The deadline must not break the case the retry exists for.

    A worker evicted between the job finishing and the message being written is
    back on the next tick, and that completion should still arrive.
    """
    attempts = 0

    async def unavailable_once(job: Job, message: str) -> bool:
        nonlocal attempts
        attempts += 1
        return attempts > 2

    queue = _queue(tmp_path, notify=unavailable_once, give_up_s=3600.0)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "print('done')"],
        cwd=str(tmp_path),
        session_key="claude_code:main:evicted",
    )
    await _wait_for(lambda: queue.get(job.id).notified, what="the retry to succeed")
    await queue.stop()

    assert attempts == 3
    assert "not delivered" not in queue.get(job.id).note


async def test_a_full_worker_pool_does_not_spend_the_give_up_deadline(tmp_path):
    """A busy host is not an unreachable chat (#1610).

    Waking an idle chat means starting a worker for it, and starting one needs a
    free slot, so a full pool refuses `at_capacity` however reachable the chat
    is. Counting that against the deadline throws away a finished suite's result
    and leaves the chat waiting for a message that will never come — which is
    exactly what a `pytest -q` run did while every slot was taken.
    """
    attempts = 0

    async def at_capacity_then_room(job: Job, message: str) -> NotifyOutcome:
        nonlocal attempts
        attempts += 1
        if attempts > 2:
            return NotifyOutcome(True)
        return NotifyOutcome(False, "at_capacity")

    # A deadline of zero: any refusal about the chat itself gives up at once.
    queue = _queue(tmp_path, notify=at_capacity_then_room, give_up_s=0.0)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "print('done')"],
        cwd=str(tmp_path),
        session_key="claude_code:alt:waiting-behind-a-full-pool",
    )
    await _wait_for(
        lambda: queue.get(job.id).notified, what="the pool to free a slot"
    )
    await queue.stop()

    assert attempts == 3
    assert "not delivered" not in queue.get(job.id).note


def test_a_long_busy_spell_does_not_spend_the_chat_deadline(tmp_path):
    """The two deadlines must not share one clock.

    Both were once compared against the job's own age, so five hours of
    `at_capacity` left the *first* genuinely chat-scoped refusal already past
    `NOTIFY_GIVE_UP_S`: the queue gave up on the spot, having never once waited
    for the chat. That hands the busy host the very budget the split exists to
    protect.

    Driven a refusal at a time rather than through the dispatch loop, because
    the point is five hours of wall clock and what the queue makes of them.
    """
    clock = _Clock()
    _write_jobs(
        tmp_path,
        [_row(id="waited-out", state=DONE, finished_at=clock.now, notified=False)],
    )
    queue = _queue(tmp_path, give_up_s=3600.0, clock=clock)
    queue.load()

    for _ in range(5):  # five hours of a full worker pool
        queue._defer_or_give_up("waited-out", "at_capacity", host_busy=True)
        clock.now += 3600.0
    assert not queue.get("waited-out").notified

    # The first refusal that is actually about the chat must still defer: the
    # chat has not had its hour yet, however old the job is by now.
    queue._defer_or_give_up("waited-out", "no worker record", host_busy=False)
    assert not queue.get("waited-out").notified

    # ...and it gives up once that hour — its own, not the job's — has passed.
    clock.now += 3601.0
    queue._defer_or_give_up("waited-out", "no worker record", host_busy=False)
    assert queue.get("waited-out").notified
    assert "its chat was never reachable" in queue.get("waited-out").note


def test_pausing_the_chat_stopwatch_banks_the_time_it_was_running(tmp_path):
    """A pause keeps the time already on the clock; it does not reset it.

    Clearing the running timestamp without first adding the interval it had been
    running threw away real chat-refusal time — half an hour of being told the
    chat was gone, wiped by the next `at_capacity`. A host that got busy every so
    often would hand such a chat an unspendable budget, which is the same leak
    from the other side.
    """
    clock = _Clock()
    _write_jobs(
        tmp_path,
        [_row(id="half-spent", state=DONE, finished_at=clock.now, notified=False)],
    )
    queue = _queue(tmp_path, give_up_s=3600.0, clock=clock)
    queue.load()

    queue._defer_or_give_up("half-spent", "no worker record", host_busy=False)
    clock.now += 1800.0  # half an hour of being refused about the chat...
    queue._defer_or_give_up("half-spent", "at_capacity", host_busy=True)  # ...paused
    assert queue.get("half-spent").chat_refused_for == pytest.approx(1800.0, abs=1.0)

    # That half hour is still on the clock, so only the other half is owed.
    clock.now += 7200.0  # a long busy spell, which counts for nothing
    queue._defer_or_give_up("half-spent", "no worker record", host_busy=False)
    assert not queue.get("half-spent").notified
    clock.now += 1800.0
    queue._defer_or_give_up("half-spent", "no worker record", host_busy=False)
    assert queue.get("half-spent").notified
    assert "its chat was never reachable" in queue.get("half-spent").note


def test_a_busy_spell_in_the_middle_does_not_spend_the_chat_deadline(tmp_path):
    """Pausing matters as much as starting late.

    A fixed start still let the host run the chat's clock: one chat-scoped
    refusal opened the budget, the pool then said `at_capacity` for an hour, and
    the next chat-scoped refusal was already past the deadline — on the strength
    of an hour that carried not one word about whether the chat was reachable.
    """
    clock = _Clock()
    _write_jobs(
        tmp_path,
        [_row(id="one-strike", state=DONE, finished_at=clock.now, notified=False)],
    )
    queue = _queue(tmp_path, give_up_s=3600.0, clock=clock)
    queue.load()

    # Attempts a minute apart, as the retry loop actually makes them.
    queue._defer_or_give_up("one-strike", "no worker record", host_busy=False)
    for _ in range(120):  # two hours in which the host said nothing about the chat
        clock.now += 60.0
        queue._defer_or_give_up("one-strike", "at_capacity", host_busy=True)
    clock.now += 60.0
    queue._defer_or_give_up("one-strike", "no worker record", host_busy=False)
    assert not queue.get("one-strike").notified
    # Only the one minute the clock was actually running is on it.
    assert queue.get("one-strike").chat_refused_for == pytest.approx(60.0, abs=1.0)

    # The rest of the hour still has to be spent being refused about the chat.
    clock.now += 3600.0
    queue._defer_or_give_up("one-strike", "no worker record", host_busy=False)
    assert queue.get("one-strike").notified
    assert "its chat was never reachable" in queue.get("one-strike").note


def test_the_chat_deadline_is_not_reset_by_a_restart(tmp_path):
    """A restart must not hand an unreachable chat a fresh hour.

    Held in memory, the deadline died with the process while the row itself did
    not, so every restart started the budget again — and this host redeploys
    through the day. A chat that was gone for good would keep its row and its
    log line per minute for as long as the deck kept restarting, which is #1299's
    leak coming back through the door #1610 opened.

    The row below is written without the field at all, which is also what an
    older `jobs.json` looks like.
    """
    clock = _Clock()
    _write_jobs(
        tmp_path,
        [_row(id="gone-for-good", state=DONE, finished_at=clock.now, notified=False)],
    )
    queue = _queue(tmp_path, give_up_s=3600.0, clock=clock)
    queue.load()
    queue._defer_or_give_up("gone-for-good", "no worker record", host_busy=False)
    assert not queue.get("gone-for-good").notified

    # Half an hour in, the runtime restarts and a fresh queue reads the file.
    clock.now += 1800.0
    revived = _queue(tmp_path, give_up_s=3600.0, clock=clock)
    revived.load()
    revived._defer_or_give_up("gone-for-good", "no worker record", host_busy=False)
    assert not revived.get("gone-for-good").notified

    # The deadline is the original one, so it falls due half an hour later —
    # not a whole hour after the restart.
    clock.now += 1801.0
    revived._defer_or_give_up("gone-for-good", "no worker record", host_busy=False)
    assert revived.get("gone-for-good").notified
    assert "its chat was never reachable" in revived.get("gone-for-good").note


async def test_a_pool_that_never_frees_a_slot_still_stops_eventually(tmp_path):
    """The longer ceiling is a backstop, not a licence to retry forever.

    Without one, a refusal that happens to be spelled `at_capacity` would leave
    a row that `_prune` keeps and the dispatch loop retries for the life of the
    runtime — the leak #1299 closed.
    """
    attempts = 0

    async def always_at_capacity(job: Job, message: str) -> NotifyOutcome:
        nonlocal attempts
        attempts += 1
        return NotifyOutcome(False, "at_capacity")

    queue = _queue(
        tmp_path,
        notify=always_at_capacity,
        give_up_s=3600.0,
        host_busy_give_up_s=0.0,
    )
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "print('done')"],
        cwd=str(tmp_path),
        session_key="claude_code:alt:never-any-room",
    )
    await _wait_for(lambda: queue.get(job.id).notified, what="the queue to give up")
    settled = attempts
    await asyncio.sleep(0.2)
    await queue.stop()

    assert attempts == settled == 1
    # And it says which of the two happened, so nobody reads a busy deck as a
    # chat that no longer exists.
    assert "the host never had room to wake its chat" in queue.get(job.id).note


async def test_a_failing_command_is_failed_and_keeps_its_exit_code(tmp_path):
    queue = _queue(tmp_path)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
        cwd=str(tmp_path),
    )
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.state == FAILED
    assert final.exit_code == 3
    # stderr is merged into the one log, so a failure is readable from it alone.
    assert "boom" in Path(final.log_path).read_text()


async def test_a_job_never_acts_as_the_chat_that_submitted_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_SESSION_KEY", "claude_code:main:sid")
    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:8756")
    queue = _queue(tmp_path)
    await queue.start()
    job = queue.submit(
        command=[
            sys.executable,
            "-c",
            "import os; print(os.environ.get('AGENTDECK_SESSION_KEY'), "
            "os.environ.get('AGENTDECK_URL'), os.environ.get('AGENTDECK_HEAVY_SLOT_HELD'), "
            "os.environ.get('AGENTDECK_QUEUED_JOB'))",
        ],
        cwd=str(tmp_path),
        session_key="claude_code:main:sid",
    )
    final = await _settle(queue, job.id)
    await queue.stop()

    # No inherited identity, and the marker that stops the suite inside this job
    # from queueing behind the slot the job already holds. The queued-job marker
    # keeps xdist's workers for a suite the queue started (#2666).
    assert Path(final.log_path).read_text().strip() == "None None 1 1"


# ---- the cap ---------------------------------------------------------------


async def test_only_as_many_jobs_run_at_once_as_there_are_slots(tmp_path):
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    first = queue.submit(command=[sys.executable, "-c", SLOW], cwd=str(tmp_path))
    second = queue.submit(command=[sys.executable, "-c", "print('second')"], cwd=str(tmp_path))
    await _wait_for(lambda: queue.get(first.id).state == RUNNING, what="the first job to start")
    await asyncio.sleep(0.2)

    assert queue.get(second.id).state == QUEUED

    await queue.cancel(first.id)
    final = await _settle(queue, second.id)
    await queue.stop()
    assert final.state == DONE


async def test_a_removed_command_is_refused_and_an_old_queued_one_fails_without_running(tmp_path):
    """#6096: the program may be an older checkout's that still has the command, so neither a
    new job nor one an older runtime left waiting may run it. Its record stays readable."""
    ran = tmp_path / "ran"
    program = tmp_path / "agentdeck"
    program.write_text(f"#!/bin/sh\ntouch {ran}\n", encoding="utf-8")
    program.chmod(0o755)
    queue = _queue(tmp_path)
    for name in ("pre-review-helpers", "review-package"):
        with pytest.raises(JobError, match=f"agentdeck {name} was removed"):
            queue.submit(command=[str(program), name, "--pull", "o/r#1"], cwd=str(tmp_path))
    assert not jobs_module.is_retired_command(["agentdeck", "job", "pre-review-helpers"])
    assert not jobs_module.is_retired_command(["pytest", "pre-review-helpers"])
    kept = queue.submit(command=[str(program), "read"], cwd=str(tmp_path))
    row = kept.to_dict() | {
        "command": [str(program), "pre-review-helpers"],
        "helper_binding": {"session": "s", "issue": "o/r#1", "pull": "o/r#2"},
    }
    queue._jobs[kept.id] = jobs_module.Job.from_dict(row)
    queue._save()
    await queue.start()
    final = await _settle(queue, kept.id)
    await queue.stop()
    assert final.state == FAILED and "pre-review-helpers was removed" in final.note
    assert not ran.exists()


@pytest.mark.parametrize(
    "name", ["pre-review-helpers", "review-package", "chat-review", "review-fallback"]
)
def test_a_removed_command_names_itself_and_never_starts_the_web_server(name, monkeypatch, capsys):
    from agentdeck import __main__ as cli

    monkeypatch.setattr(sys, "argv", ["agentdeck", name, "--pull", "o/r#1"])
    monkeypatch.setattr(cli, "raise_open_file_limit", lambda: None)
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
    assert f"unknown command {name}" in capsys.readouterr().err


def test_a_runtime_from_before_the_removal_still_takes_ordinary_jobs():
    """#6096: it first imports this file at a submission, which may come after the deploy."""
    from agentdeck.helper_binding import admission

    assert admission(None, None, SimpleNamespace(command=["true"])) is None
    with pytest.raises(ValueError, match="was removed"):
        admission(None, None, SimpleNamespace(command=["/x/agentdeck", "pre-review-helpers"]))


async def test_a_slot_held_outside_the_queue_still_holds_the_queue_back(tmp_path):
    """The cap counts suites the queue never started.

    This is the whole reason the slot is an flock and not a counter: a direct
    `pytest` in another worktree takes one through the conftest backstop, and the
    queue has to see it.
    """
    queue = _queue(tmp_path, slots=1)
    outsider = try_take_slot(queue._slots())
    assert outsider is not None
    await queue.start()
    job = queue.submit(command=[sys.executable, "-c", "print('mine')"], cwd=str(tmp_path))
    await asyncio.sleep(0.3)

    assert queue.get(job.id).state == QUEUED

    os.close(outsider)
    final = await _settle(queue, job.id)
    await queue.stop()
    assert final.state == DONE


# ---- a job that needs a lock (#6287) ----------------------------------------


def _locked_command(lock: Path, log: Path, name: str, release: Path, code: int = 0) -> list[str]:
    """A command that takes ``lock`` itself, as the real wrappers do, and logs its turn."""
    return [
        sys.executable,
        "-c",
        "import fcntl, os, time\n"
        f"held = open({str(lock)!r}, 'a'); fcntl.flock(held, fcntl.LOCK_EX)\n"
        f"log = open({str(log)!r}, 'a', buffering=1); log.write('start {name}\\n')\n"
        f"while not os.path.exists({str(release)!r}): time.sleep(0.01)\n"
        f"log.write('end {name}\\n'); raise SystemExit({code})",
    ]


@pytest.mark.parametrize("ending", ["done", "failed", "cancelled"])
async def test_a_job_whose_lock_is_taken_leaves_the_slot_to_independent_work(tmp_path, ending):
    lock, log, release = tmp_path / "live.lock", tmp_path / "log", tmp_path / "release"
    queue = _queue(tmp_path, slots=2)
    first = queue.submit(
        command=_locked_command(lock, log, "first", release, code=ending == "failed"),
        cwd=str(tmp_path),
        lock=str(lock),
    )
    second = queue.submit(
        command=_locked_command(lock, log, "second", release), cwd=str(tmp_path), lock=str(lock)
    )
    free = queue.submit(command=[sys.executable, "-c", "print('free')"], cwd=str(tmp_path))
    await queue.start()

    assert (await _settle(queue, free.id)).state == DONE, "independent work goes ahead"
    await _wait_for(log.exists, what="the first job to take the lock")
    assert queue.get(first.id).state == RUNNING
    assert queue.get(second.id).state == QUEUED and second.id not in queue._running
    spare = try_take_slot(queue._slots())
    assert spare is not None, "the waiting job holds no slot"
    os.close(spare)

    if ending == "cancelled":
        await queue.cancel(first.id)
        await _settle(queue, first.id)
    release.touch()
    ended, last = await _settle(queue, first.id), await _settle(queue, second.id)
    await queue.stop()

    assert (ended.state, last.state) == (ending, DONE)
    turns = ["start first", "end first", "start second", "end second"]
    if ending == "cancelled":
        turns.remove("end first")
    assert log.read_text().splitlines() == turns


async def test_a_lock_held_outside_the_queue_holds_back_only_the_job_that_needs_it(
    tmp_path, monkeypatch
):
    # Looking must not touch the lock: a caller that will not wait would fail (#6287).
    monkeypatch.setattr("agentdeck.host_slots._is_locked", MagicMock(side_effect=AssertionError))
    lock = tmp_path / "live.lock"
    alias = tmp_path / "alias.lock"
    alias.symlink_to(lock)
    queue = _queue(tmp_path, slots=1)
    with lock.open("a") as outsider:
        fcntl.flock(outsider, fcntl.LOCK_EX)
        needs = queue.submit(
            command=[sys.executable, "-c", ""], cwd=str(tmp_path), lock=str(alias)
        )
        free = queue.submit(command=[sys.executable, "-c", ""], cwd=str(tmp_path))
        await queue.start()
        assert (await _settle(queue, free.id)).state == DONE
        assert queue.get(needs.id).state == QUEUED
    assert (await _settle(queue, needs.id)).state == DONE
    await queue.stop()


def test_a_lock_survives_a_restart_and_keeps_the_job_on_this_host(tmp_path):
    queue = _queue(tmp_path)
    lock = str(tmp_path / "live.lock")
    job = queue.submit(
        command=["true"], cwd=str(tmp_path), lane=KUBE, lane_defaulted=True, lock=lock
    )
    assert (job.lane, job.lane_defaulted) == (LOCAL, False), "it can never spill to a pod"

    restarted = _queue(tmp_path)
    restarted.load()
    # A job taken back from the last runtime counts before anything probes the file.
    restarted._running["old"] = _Running(task=MagicMock())
    restarted._jobs["old"] = replace(job, id="old", state=RUNNING)
    assert restarted._lock_taken(restarted.get(job.id))
    del restarted._running["old"]
    assert not restarted._lock_taken(restarted.get(job.id))

    with pytest.raises(JobError, match="full path"):
        queue.submit(command=["true"], cwd=str(tmp_path), lock="live.lock")
    with pytest.raises(JobError, match="cannot use --lock"):
        queue.submit(command=["true"], cwd=str(tmp_path), lane=MAC, lock=lock)


# ---- the workspace's own interpreter (#1635) --------------------------------


def _checkout(tmp_path: Path, name: str, *, venv: bool = True) -> Path:
    """A checkout, with or without the virtualenv a local pytest job needs."""
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    (root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    if venv:
        interpreter = root / ".venv" / "bin" / "python"
        interpreter.parent.mkdir(parents=True, exist_ok=True)
        interpreter.write_text("#!/bin/sh\nexec /usr/bin/env python3 \"$@\"\n", encoding="utf-8")
        interpreter.chmod(0o755)
    return root


def test_a_local_pytest_job_runs_the_workspace_interpreter(tmp_path):
    """The bug: a bare `pytest` came off the runtime's PATH, not the workspace's.

    Against a worktree the runtime does not hold, that is a one-second import
    error on the conftest — an exit code the poller reads as an infrastructure
    fault and parks the card on, having learned nothing about the branch.
    """
    root = _checkout(tmp_path, "checkout")
    queue = _queue(tmp_path)

    job = queue.submit(command=["pytest", "-q"], cwd=str(root), lane=LOCAL)

    # The stored command still reads as the suite somebody asked for.
    assert job.command == ["pytest", "-q"]
    assert jobs_module._argv(job) == [
        str(root / ".venv" / "bin" / "python"), "-m", "pytest", "-q",
    ]


def test_a_local_pytest_job_takes_the_venv_of_its_own_checkout_only(tmp_path):
    """A worktree without one does not borrow the checkout it sits inside.

    `.worktrees/issue-1635` lives inside `~/agentdeck`, which has a virtualenv of
    its own. Running through that one imports the *other* checkout's `agentdeck`
    package, so the suite passes on code nobody wrote — worse than the import
    error it papers over.
    """
    outer = _checkout(tmp_path, "outer")
    inner = _checkout(tmp_path / "outer" / ".worktrees", "issue-1", venv=False)
    queue = _queue(tmp_path)

    with pytest.raises(JobError, match="no virtualenv"):
        queue.submit(command=["pytest", "-q"], cwd=str(inner), lane=LOCAL)

    assert jobs_module.workspace_python(str(outer)) == outer / ".venv" / "bin" / "python"
    assert jobs_module.workspace_python(str(inner)) is None


def test_only_a_bare_local_pytest_is_rewritten(tmp_path):
    """Everything else is left exactly as submitted.

    `uv run` resolves the project's environment itself, an explicit path is a
    submitter who already chose one, and a command that is not pytest at all is
    none of this rule's business — including in a workspace with no virtualenv.
    """
    root = _checkout(tmp_path, "bare", venv=False)
    queue = _queue(tmp_path)

    for command in (
        ["uv", "run", "pytest", "-q"],
        [".venv/bin/pytest", "-q"],
        ["make", "build"],
    ):
        job = queue.submit(command=command, cwd=str(root), lane=LOCAL)
        assert jobs_module._argv(job) == command


# ---- the remote lane (#1368) -----------------------------------------------


def _fake_worktree(tmp_path: Path) -> Path:
    """A directory that looks enough like a worktree to submit a kube job from.

    The runner stands in for ``scripts/kube_pytest.sh``: the queue's side of the
    remote lane is which pool it counts against and what it execs, and neither
    needs a cluster to test.
    """
    worktree = tmp_path / "worktree"
    (worktree / "scripts").mkdir(parents=True, exist_ok=True)
    runner = worktree / "scripts" / "kube_pytest.sh"
    runner.write_text('#!/bin/bash\necho "ran remotely: $*"\n', encoding="utf-8")
    runner.chmod(0o755)
    return worktree


def _fake_trailhead(tmp_path: Path) -> Path:
    """A directory that looks enough like the trailhead superproject.

    Recognised by the runner it ships, exactly as the real one is, with the two
    nested checkouts a job can be submitted from.
    """
    trailhead = tmp_path / "trailhead"
    (trailhead / "helm" / "app" / "jobs" / "test").mkdir(parents=True, exist_ok=True)
    runner = trailhead / "helm" / "app" / "jobs" / "test" / "run.sh"
    runner.write_text('#!/bin/bash\necho "trailhead: $*"\n', encoding="utf-8")
    runner.chmod(0o755)
    (trailhead / "web").mkdir(exist_ok=True)
    (trailhead / "abacus" / "local_apps").mkdir(parents=True, exist_ok=True)
    return trailhead


async def test_a_remote_job_runs_while_the_local_slot_is_busy(tmp_path):
    """The point of the lane: the cluster does not wait for this host.

    One heavy slot, already taken by a long local job. A `pytest` submitted to
    the kube lane behind it still runs, because it costs this host a kubectl
    rather than four pytest workers.
    """
    worktree = _fake_worktree(tmp_path)
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    local = queue.submit(command=[sys.executable, "-c", SLOW], cwd=str(tmp_path))
    await _wait_for(lambda: queue.get(local.id).state == RUNNING, what="the local job to start")
    remote = queue.submit(
        command=["pytest", "-q", "tests/test_web.py"], cwd=str(worktree), lane=KUBE
    )

    final = await _settle(queue, remote.id)
    assert queue.get(local.id).state == RUNNING

    await queue.cancel(local.id)
    await queue.stop()

    assert final.state == DONE
    # The runner is handed the pytest arguments, not the word `pytest`.
    assert Path(final.log_path).read_text().strip() == "ran remotely: -q tests/test_web.py"


async def test_remote_jobs_queue_against_their_own_pool(tmp_path):
    worktree = _fake_worktree(tmp_path)
    slow_runner = worktree / "scripts" / "kube_pytest.sh"
    slow_runner.write_text("#!/bin/bash\nsleep 30\n", encoding="utf-8")
    queue = _queue(tmp_path, kube_slots=1)
    await queue.start()
    first = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE)
    second = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE)
    await _wait_for(lambda: queue.get(first.id).state == RUNNING, what="the first pod to start")
    await asyncio.sleep(0.2)

    assert queue.get(second.id).state == QUEUED

    await queue.cancel(first.id)
    await queue.cancel(second.id)
    await queue.stop()


def test_the_remote_lane_refuses_what_it_cannot_honour(tmp_path):
    """A refusal the submitter can read, rather than a surprise ten minutes on.

    The pod is a pytest runner. A build or a shell pipeline sent to it has to be
    turned down at submission, and so does a directory with no runner in it.
    """
    worktree = _fake_worktree(tmp_path)
    queue = _queue(tmp_path)

    with pytest.raises(JobError, match="pytest only"):
        queue.submit(command=["make", "build"], cwd=str(worktree), lane=KUBE)
    with pytest.raises(JobError, match="agentdeck checkout and the projects"):
        queue.submit(command=["pytest", "-q"], cwd=str(tmp_path), lane=KUBE)
    with pytest.raises(JobError, match="unknown lane"):
        queue.submit(command=["pytest"], cwd=str(worktree), lane="mars")

    # The forms an agent actually types for a suite are all accepted.
    for command in (["pytest", "-q"], ["uv", "run", "pytest", "-q"], [".venv/bin/pytest", "-q"]):
        assert queue.submit(command=command, cwd=str(worktree), lane=KUBE).lane == KUBE


def test_a_submission_that_names_no_lane_goes_to_a_pod_when_one_can_run_it(tmp_path, monkeypatch):
    """The host is the fallback, not the default.

    A suite the remote lane can honour belongs off this host: the pod costs one
    `kubectl` where a local run costs four pytest workers and the single heavy
    slot. Everything the pod cannot run comes back here quietly, because naming
    no lane is a preference rather than an instruction — unlike an explicit
    `--where kube`, which still refuses out loud (the test above).
    """
    worktree = _fake_worktree(tmp_path)
    trailhead = _fake_trailhead(tmp_path)

    # The agentdeck checkout goes to desktop first (#2297); trailhead's suites
    # cannot run there, so they keep the dev cluster.
    assert default_lane(str(worktree), ["pytest", "-q"]) == DESKTOP
    assert default_lane(str(worktree / "src"), ["uv", "run", "pytest"]) == DESKTOP
    assert default_lane(str(trailhead / "web"), ["pytest"]) == KUBE

    # A build, a checkout the lane does not serve, and an trailhead root too
    # ambiguous to name a suite: all of them run here rather than being refused.
    assert default_lane(str(worktree), ["make", "build"]) == LOCAL
    assert default_lane(str(tmp_path), ["pytest", "-q"]) == LOCAL
    assert default_lane(str(trailhead), ["pytest", "-q"]) == LOCAL

    # A host with ten threads or more runs the agentdeck checkout's suites itself first
    # (#3614); trailhead's still take the dev cluster.
    monkeypatch.setenv(jobs_module.LOCAL_FIRST_MIN_CORES_ENV, "10")
    monkeypatch.setattr(jobs_module, "usable_cores", lambda: 12)
    assert default_lane(str(worktree), ["uv", "run", "pytest"]) == LOCAL
    assert default_lane(str(trailhead / "web"), ["pytest"]) == KUBE
    # ... unless the owner marked this host down, which sends them to the pods again.
    assert default_lane(str(worktree), ["uv", "run", "pytest"], down=frozenset({LOCAL})) == (
        DESKTOP
    )
    monkeypatch.setattr(jobs_module, "usable_cores", lambda: 8)
    assert default_lane(str(worktree), ["uv", "run", "pytest"]) == DESKTOP


def test_a_lane_marked_down_is_skipped_for_the_next_one(tmp_path, monkeypatch):
    """#2826 skipped a lane marked down; #2835 sends an agentdeck suite whose
    desktop is away to the dev cluster next, because this host is slow at a whole
    suite. It runs here only when the dev cluster is marked down too."""
    worktree = _fake_worktree(tmp_path)
    trailhead = _fake_trailhead(tmp_path)

    assert default_lane(str(worktree), ["pytest", "-q"], down=frozenset({DESKTOP})) == KUBE
    assert default_lane(str(worktree), ["pytest", "-q"], down=frozenset({KUBE})) == DESKTOP
    both = frozenset({DESKTOP, KUBE})
    assert default_lane(str(worktree), ["pytest", "-q"], down=both) == LOCAL
    assert default_lane(str(trailhead / "web"), ["pytest"], down=frozenset({DESKTOP})) == KUBE
    assert default_lane(str(trailhead / "web"), ["pytest"], down=frozenset({KUBE})) == LOCAL
    # Read from the file when the caller does not say.
    marked = tmp_path / "job-lanes-down"
    marked.write_text("desktop\n", encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    assert default_lane(str(worktree), ["pytest", "-q"]) == KUBE
    marked.write_text("desktop\nkube\n", encoding="utf-8")
    assert default_lane(str(worktree), ["pytest", "-q"]) == LOCAL


def test_the_lanes_down_file_lapses_on_its_last_day(tmp_path):
    marked = tmp_path / "job-lanes-down"
    marked.write_text(
        "# away for a few days\n"
        "desktop 2026-10-15  # back at the weekend\n"
        "MAC\n"
        "local\n"
        "mars 2099-01-01\n"
        "kube someday\n",
        encoding="utf-8",
    )

    # This host may be marked down too since #3614; an unknown lane is still ignored.
    assert lanes_down(marked, today="2026-10-15") == {DESKTOP, MAC, LOCAL, KUBE}
    assert lanes_down(marked, today="2026-10-16") == {MAC, LOCAL, KUBE}
    assert lanes_down(tmp_path / "absent", today="2026-10-15") == frozenset()
    # The conftest points the default at a file that is not there.
    assert lanes_down() == frozenset()
    # A lane's older name marks it down too (#3623).
    marked.write_text("old-desktop\n", encoding="utf-8")
    assert lanes_down(marked) == {DESKTOP}


def test_a_host_without_lane_settings_runs_everything_here(tmp_path, monkeypatch):
    """No remote lane is set up, so each counts as down and naming one is refused (#3623)."""
    worktree = _fake_worktree(tmp_path)
    monkeypatch.setenv(jobs_module.LANES_FILE_ENV, str(tmp_path / "absent.toml"))

    assert lanes_down(tmp_path / "absent") == {KUBE, MAC, DESKTOP}
    assert default_lane(str(worktree), ["pytest", "-q"]) == LOCAL
    with pytest.raises(JobError, match="the kube lane is not set up on this host"):
        _queue(tmp_path).submit(command=["pytest"], cwd=str(worktree), lane=KUBE)


def test_the_desktop_pool_keeps_its_older_name_while_the_lane_has_one(tmp_path, monkeypatch):
    """A job started before the rename holds a lock in the pool under its old name, so the
    pool keeps that name and a second job cannot start beside it (#3623)."""
    monkeypatch.setenv(SLOT_DIR_ENV, str(tmp_path / "run"))
    (tmp_path / "run").mkdir()
    queue = JobQueue(state_dir=tmp_path / "jobs")
    assert queue._slots(DESKTOP) == desktop_slot_paths(name="old-desktop")
    assert queue._slots(DESKTOP)[0].parent.name.startswith("agentdeck-old-desktop-slots")

    plain = tmp_path / "job-lanes.toml"
    plain.write_text("[lanes.desktop]\n", encoding="utf-8")
    monkeypatch.setenv(jobs_module.LANES_FILE_ENV, str(plain))
    assert queue._slots(DESKTOP) == desktop_slot_paths(name="desktop")


def test_a_job_from_deeper_in_the_checkout_still_finds_its_runner(tmp_path):
    """Suites are submitted from wherever the agent happens to be standing."""
    worktree = _fake_worktree(tmp_path)
    inside = worktree / "src" / "agentdeck"
    inside.mkdir(parents=True)

    assert _queue(tmp_path).submit(
        command=["pytest", "-q"], cwd=str(inside), lane=KUBE
    ).lane == KUBE


async def test_an_trailhead_job_runs_trailhead_s_own_runner(tmp_path):
    """Trailhead already knows how to run its suites on that cluster (#1383).

    Its runner carries the image, the sidecar services and the settings module
    each suite needs, so the lane calls it rather than growing a second one — and
    which suite this is comes from the nested checkout the job was submitted in,
    the same answer `web test --kube` gets from the shell you typed it in.
    """
    trailhead = _fake_trailhead(tmp_path)
    queue = _queue(tmp_path)
    await queue.start()

    store = queue.submit(command=["pytest", "-q", "app"], cwd=str(trailhead / "web"), lane=KUBE)
    settled = await _settle(queue, store.id)
    abacus = queue.submit(
        command=["pytest"], cwd=str(trailhead / "abacus" / "local_apps"), lane=KUBE
    )
    abacus_settled = await _settle(queue, abacus.id)
    await queue.stop()

    assert settled.state == DONE
    assert Path(settled.log_path).read_text().strip() == "trailhead: store -q app"
    assert Path(abacus_settled.log_path).read_text().strip() == "trailhead: abacus"


def test_an_trailhead_job_from_the_root_says_which_suite_it_needs(tmp_path):
    """The root holds several suites, and guessing one would run the wrong tests."""
    trailhead = _fake_trailhead(tmp_path)

    with pytest.raises(JobError, match="submit this from the one you mean"):
        _queue(tmp_path).submit(command=["pytest"], cwd=str(trailhead), lane=KUBE)


# ---- the Mac's own cluster (#1597) -----------------------------------------


async def test_a_mac_job_asks_the_runner_for_the_mac_cluster(tmp_path):
    """One runner, two clusters, and the lane is what says which.

    The script defaults to trailhead's cluster, so a mac job that failed to name
    its profile would run on the dev cluster while counting against the mac
    pool — right answer, wrong machine, and nothing in the log to show it.
    """
    worktree = _fake_worktree(tmp_path)
    runner = worktree / "scripts" / "kube_pytest.sh"
    runner.write_text(
        f'#!/bin/bash\necho "profile=${{{KUBE_PROFILE_ENV}:-unset}} args=$*"\n', encoding="utf-8"
    )
    runner.chmod(0o755)
    queue = _queue(tmp_path)
    await queue.start()

    on_mac = await _settle(
        queue, queue.submit(command=["pytest", "-q"], cwd=str(worktree), lane=MAC).id
    )
    on_trailhead = await _settle(
        queue, queue.submit(command=["pytest", "-q"], cwd=str(worktree), lane=KUBE).id
    )
    await queue.stop()

    assert Path(on_mac.log_path).read_text().strip() == "profile=mac args=-q"
    assert Path(on_trailhead.log_path).read_text().strip() == "profile=kube args=-q"
    assert "Mac's Kubernetes" in job_message(on_mac)


def test_the_mac_lane_runs_the_agentdeck_checkout_only(tmp_path):
    """Trailhead's runner is wired to trailhead's own cluster.

    Sent to the mac lane it would not run on the Mac at all: it would run on the
    dev cluster while holding a mac slot, so the refusal has to be explicit.
    """
    trailhead = _fake_trailhead(tmp_path)
    queue = _queue(tmp_path)

    with pytest.raises(JobError, match="mac lane does not run the trailhead checkout"):
        queue.submit(command=["pytest"], cwd=str(trailhead / "web"), lane=MAC)

    # ...and the agentdeck checkout is accepted on both remote lanes.
    worktree = _fake_worktree(tmp_path)
    assert queue.submit(command=["pytest"], cwd=str(worktree), lane=MAC).lane == MAC


async def test_the_two_clusters_do_not_share_a_queue(tmp_path):
    """A full dev cluster must not leave the Mac idle, which is why the pools
    are separate rather than one remote pool of six."""
    worktree = _fake_worktree(tmp_path)
    (worktree / "scripts" / "kube_pytest.sh").write_text(
        "#!/bin/bash\nsleep 30\n", encoding="utf-8"
    )
    queue = _queue(tmp_path, kube_slots=1)
    await queue.start()
    busy = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE)
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="the kube pod to start")
    behind = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE)
    elsewhere = queue.submit(command=["pytest"], cwd=str(worktree), lane=MAC)

    await _wait_for(
        lambda: queue.get(elsewhere.id).state == RUNNING, what="the mac pod to start"
    )
    assert queue.get(behind.id).state == QUEUED

    for job in (busy, behind, elsewhere):
        await queue.cancel(job.id)
    await queue.stop()


# ---- a full dev cluster (#2170) --------------------------------------------


async def test_a_full_dev_cluster_never_sends_a_job_to_the_mac(tmp_path):
    """#2170 moved a chosen kube job to the Mac when the dev cluster was full.
    The Mac is now used only when named (#2297), so the job fails with the
    "nothing ran" exit instead of running there."""
    worktree = _fake_worktree(tmp_path)
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = kube ]; then\n'
        f'  echo "no room"; exit {KUBE_NO_ROOM_EXIT}\n'
        "fi\n",
    )
    queue = _queue(tmp_path)
    await queue.start()

    final = await _settle(
        queue,
        queue.submit(
            command=["pytest", "-q"], cwd=str(worktree), lane=KUBE, lane_defaulted=True
        ).id,
    )
    await queue.stop()

    assert (final.state, final.lane, final.exit_code) == (FAILED, KUBE, KUBE_NO_ROOM_EXIT)
    assert Path(final.log_path).read_text().splitlines() == ["no room"]


async def test_a_full_cluster_fails_what_the_mac_cannot_take(tmp_path):
    """Trailhead's suites and a job already on the Mac have nowhere else to go, so
    they fail as before rather than bouncing between lanes — and an explicit
    `--where kube` is obeyed, refusal and all, rather than rerouted."""
    worktree = _fake_worktree(tmp_path)
    runner = worktree / "scripts" / "kube_pytest.sh"
    runner.write_text(f"#!/bin/bash\nexit {KUBE_NO_ROOM_EXIT}\n", encoding="utf-8")
    runner.chmod(0o755)
    trailhead = _fake_trailhead(tmp_path)
    trailhead_runner = trailhead / "helm" / "app" / "jobs" / "test" / "run.sh"
    trailhead_runner.write_text(f"#!/bin/bash\nexit {KUBE_NO_ROOM_EXIT}\n", encoding="utf-8")
    queue = _queue(tmp_path)
    await queue.start()

    on_mac = await _settle(
        queue, queue.submit(command=["pytest"], cwd=str(worktree), lane=MAC).id
    )
    store = await _settle(
        queue,
        queue.submit(
            command=["pytest"], cwd=str(trailhead / "web"), lane=KUBE, lane_defaulted=True
        ).id,
    )
    explicit = await _settle(
        queue, queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE).id
    )
    await queue.stop()

    assert (on_mac.state, on_mac.lane, on_mac.note) == (FAILED, MAC, "")
    assert (store.state, store.lane, store.note) == (FAILED, KUBE, "")
    assert (explicit.state, explicit.lane, explicit.note) == (FAILED, KUBE, "")
    assert explicit.exit_code == KUBE_NO_ROOM_EXIT


async def test_a_full_dev_cluster_sends_a_suite_desktop_left_back_to_this_host(
    tmp_path, monkeypatch
):
    """#2835: with desktop marked down an agentdeck suite takes the dev cluster
    first, and a dev cluster without room sends it here rather than failing it.
    Trailhead's suites, and a job already moved off desktop, still fail."""
    worktree = _fake_worktree(tmp_path)
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = kube ]; then\n'
        f'  echo "no room"; exit {KUBE_NO_ROOM_EXIT}\n'
        "fi\n",
    )
    fake_pytest = tmp_path / "bin" / "pytest"
    fake_pytest.parent.mkdir()
    fake_pytest.write_text('#!/bin/bash\necho "ran here: $*"\n', encoding="utf-8")
    fake_pytest.chmod(0o755)
    marked = tmp_path / "job-lanes-down"
    marked.write_text("desktop\n", encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    # One suite's share is every core, so the local run adds no `-n` on any host (#3641).
    monkeypatch.setattr(jobs_module, "local_suite_workers", jobs_module.usable_cores)
    queue = _queue(tmp_path)
    await queue.start()

    chosen = await _settle(
        queue,
        queue.submit(
            command=[str(fake_pytest), "-q"], cwd=str(worktree), lane=KUBE, lane_defaulted=True
        ).id,
    )
    named = await _settle(
        queue, queue.submit(command=[str(fake_pytest), "-q"], cwd=str(worktree), lane=KUBE).id
    )
    await queue.stop()

    assert (chosen.state, chosen.lane, chosen.moved_from_lane) == (DONE, LOCAL, KUBE)
    assert chosen.note == moved_note(KUBE, LOCAL)
    assert Path(chosen.log_path).read_text().splitlines() == ["no room", "ran here: -q"]
    # An explicit `--where kube` is obeyed, refusal and all.
    assert (named.state, named.lane, named.exit_code) == (FAILED, KUBE, KUBE_NO_ROOM_EXIT)


async def test_an_unreachable_cluster_is_skipped_for_a_while_and_the_retry_goes_elsewhere(
    tmp_path,
):
    """#3584: a "nothing ran" (69) whose log says the cluster could not be reached marks the
    lane: the queue's one retry and a later suite that names no lane go elsewhere until the
    mark lapses, a named lane is kept with a warning, and any other 69 marks nothing."""
    worktree = _fake_worktree(tmp_path)
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = desktop ]; then\n'
        '  echo "dial tcp 10.0.0.5:6443: i/o timeout"; exit 69\n'
        "fi\n",
    )
    now = [time.time()]
    queue = _queue(tmp_path, clock=lambda: now[0])
    await queue.start()
    first = await _settle(
        queue,
        queue.submit(
            command=["pytest", "-q"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True,
            purpose=VERIFICATION, run_id="gen-1", work_id="github_issue:eerovil/agentdeck#1",
        ).id,
    )
    retry = await _wait_for(
        lambda: next((job for job in queue.list() if job.follows == first.id), None),
        what="the retry to be submitted",
    )
    retry = await _settle(queue, retry.id)
    # The CLI chose desktop before the queue heard; a lane named with --where is kept.
    chosen = queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True)
    named = queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP)
    await _settle(queue, chosen.id)
    await _settle(queue, named.id)
    await queue.stop()

    assert (first.state, first.exit_code) == (FAILED, 69)
    assert first.note.startswith("the desktop cluster was unreachable; nothing ran.")
    assert (retry.state, retry.lane, retry.follow_kind) == (DONE, KUBE, flaky.RESUBMIT)
    said = queue.get(first.id).note
    assert f"moved the retry to kube as job {retry.id}. Do not resubmit." in said
    assert (chosen.lane, named.lane) == (KUBE, DESKTOP)
    assert "unreachable" in chosen.note and "this job named desktop" in named.note
    # Kept beside jobs.json, so a restarted runtime still skips it, until it lapses.
    assert _queue(tmp_path, clock=lambda: now[0])._skipped_lanes() == {DESKTOP}
    now[0] += UNREACHABLE_SKIP_S
    assert queue._skipped_lanes() == frozenset()
    # A dropped stream that names no unreachable cluster is retried where it was.
    lost = tmp_path / "lost.log"
    lost.write_text("error: lost connection to pod\n", encoding="utf-8")
    other = Job(id="o", command=["pytest"], cwd=str(worktree), log_path=str(lost),
                submitted_at=0.0, lane=KUBE)
    assert queue._mark_if_unreachable(other, 69) is None
    # This host has no cluster to be unreachable.
    here = replace(other, lane=LOCAL, log_path=first.log_path)
    assert queue._mark_if_unreachable(here, 69) is None
    # The API server answered and could not reach one node's kubelet: the cluster is up
    # (#5503, the line job b4f9ff4e6ae2 logged).
    lost.write_text(
        'E1214 13:13:57.124684  640020 websocket.go:521] "Websocket Ping failed" '
        'err="websocket: close sent"\n'
        'error: Internal error occurred: error sending request: Post "https://10.0.0.23:10250'
        '/exec/ci/agentdeck-test-03602d74/runner?command=bash&error=1": dial timeout, '
        "backstop\n",
        encoding="utf-8",
    )
    assert queue._mark_if_unreachable(other, 69) is None
    for line in (
        "error: dial tcp 10.0.0.23:10250: i/o timeout",
        "Error from server: error dialing backend: dial tcp 10.0.0.7:10250: connect: "
        "connection refused",
    ):
        lost.write_text(line + "\n", encoding="utf-8")
        assert queue._mark_if_unreachable(other, 69) is None, line
    assert queue._skipped_lanes() == frozenset()


TMP_FULL_LINE = (
    "kube_pytest: pytest exited 1, but the pod's temp space (/tmp, 2Gi) filled up, "
    "so this is not a test failure"
)


async def test_a_pod_whose_temp_space_filled_up_is_retried_here_and_names_no_failure(tmp_path):
    """#5676: exit 74 says the pod's /tmp filled up. The failures it printed are not the
    commit's, and another pod would fill up too, so the one retry runs on this host; a lane
    the submitter named is kept."""
    worktree = _fake_worktree(tmp_path)
    summary = "=== short test summary info ===\nFAILED tests/test_a.py::test_b - disk is full"
    _profile_runner(
        worktree,
        f"echo '{summary}'\necho '=== 1 failed, 2 passed in 1.00s ==='\necho \"{TMP_FULL_LINE}\"\n"
        "exit 74\n",
    )
    local = worktree / ".venv" / "bin" / "python"
    local.parent.mkdir(parents=True)
    local.write_text("#!/bin/bash\necho '=== 3 passed in 1.00s ==='\n", encoding="utf-8")
    local.chmod(0o755)
    queue = _queue(tmp_path)
    await queue.start()

    async def verify(**placed) -> tuple[Job, Job]:
        job = queue.submit(
            command=["pytest", "-q"], cwd=str(worktree), lane=KUBE, purpose=VERIFICATION,
            run_id="gen-1", work_id="github_issue:eerovil/agentdeck#1", **placed,
        )
        first = await _settle(queue, job.id)
        retry = await _wait_for(
            lambda: next((row for row in queue.list() if row.follows == first.id), None),
            what="the retry to be submitted",
        )
        return queue.get(first.id), await _settle(queue, retry.id)

    first, retry = await verify(lane_defaulted=True)
    named, again = await verify()
    # A checkout this host cannot run it from keeps its one retry, in a pod: a bare pytest
    # needs the checkout's virtualenv.
    local.unlink()
    bare = await verify(lane_defaulted=True)
    await queue.stop()

    assert (bare[1].lane in REMOTE_LANES, bare[1].exit_code) == (True, 74)
    assert not _can_start_here(str(worktree), [".venv/bin/pytest", "-q"])
    assert (first.exit_code, first.failures, first.failures_complete) == (74, (), False)
    assert first.result_class == "infrastructure"
    said = job_message(first)
    assert "gave no test result: the test pod's temp space filled up" in said
    assert "do not fix or recheck them" in said and "Failing tests" not in said
    assert (retry.lane, retry.state) == (LOCAL, DONE)
    assert (named.exit_code, again.lane, again.exit_code) == (74, KUBE, 74)
    assert not [row for row in queue.list() if row.follows == again.id]


@pytest.mark.parametrize("ran", ["an older runner", "another project's runner", "a script here"])
async def test_a_command_that_exits_74_by_itself_keeps_its_failures(tmp_path, ran):
    """#5676: only this project's pod runner, with its own line, says a temp space filled up.
    Another project's runner, or a command here, failed as any other does even when its output
    holds that same line."""
    worktree = _fake_worktree(tmp_path)
    body = (
        "echo '=== short test summary info ==='\necho 'FAILED tests/test_a.py::test_b - boom'\n"
        "echo '=== 1 failed, 2 passed in 1.00s ==='\n"
    )
    _profile_runner(worktree, body + "exit 74\n")
    cwd, command, lane = worktree, ["pytest", "-q"], KUBE
    if ran != "an older runner":
        script = worktree / "own.sh"
        command, lane = [str(script)], LOCAL
        if ran == "another project's runner":
            trailhead = _fake_trailhead(tmp_path)
            script = trailhead / "helm" / "app" / "jobs" / "test" / "run.sh"
            cwd, command, lane = trailhead / "web", ["pytest", "-q"], KUBE
        script.write_text(f'#!/bin/bash\n{body}echo "{TMP_FULL_LINE}"\nexit 74\n', encoding="utf-8")
        script.chmod(0o755)
    queue = _queue(tmp_path)
    await queue.start()
    job = queue.submit(
        command=command, cwd=str(cwd), lane=lane, purpose=VERIFICATION,
        run_id="gen-1", work_id="github_issue:eerovil/agentdeck#1",
    )
    ended = await _settle(queue, job.id)
    await queue.stop()

    assert (ended.exit_code, ended.result_class) == (74, "failure")
    assert ended.failures == ("tests/test_a.py::test_b",)
    said = job_message(ended)
    assert "temp space" not in said.split("Last output:")[0] and "Failing tests:" in said
    assert not [row for row in queue.list() if row.follow_kind == "resubmit"]


async def test_a_kubelet_drop_retries_on_its_lane_and_a_refused_retry_is_said(
    tmp_path, monkeypatch
):
    """#5503: a verification the queue placed on kube whose kubelet stream dropped (69, no
    mark) retries on kube, not the desktop it would prefer; when the owner marks every remote
    lane down meanwhile and this host cannot run it, the refusal is on the job's note."""
    worktree = _fake_worktree(tmp_path)
    marked = tmp_path / "job-lanes-down"
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    once = tmp_path / "dropped-once"
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = kube ] && [ ! -e {once} ]; then\n'
        f"  touch {once}\n"
        "  echo 'error sending request: Post \"https://10.0.0.9:10250/exec/x\": dial timeout'\n"
        "  exit 69\n"
        "fi\n"
        f'if [ -e {tmp_path}/mark-down ]; then printf "desktop\\nkube\\n" > {marked}; '
        "echo 'dial tcp 10.0.0.9:10250: i/o timeout'; exit 69; fi\n",
    )
    queue = _queue(tmp_path)
    await queue.start()
    verify = dict(purpose=VERIFICATION, work_id="github_issue:eerovil/agentdeck#1")
    first = await _settle(
        queue,
        queue.submit(
            command=["pytest", "-q"],
            cwd=str(worktree),
            lane=KUBE,
            lane_defaulted=True,
            run_id="gen-1",
            **verify,
        ).id,
    )
    retry = await _wait_for(
        lambda: next((job for job in queue.list() if job.follows == first.id), None),
        what="the retry to be submitted",
    )
    retry = await _settle(queue, retry.id)
    assert (first.exit_code, retry.lane, retry.state) == (69, KUBE, DONE)
    assert queue._skipped_lanes() == frozenset()

    (tmp_path / "mark-down").touch()
    second = await _settle(
        queue,
        queue.submit(
            command=["pytest", "-q"],
            cwd=str(worktree),
            lane=KUBE,
            lane_defaulted=True,
            run_id="gen-2",
            **verify,
        ).id,
    )
    await queue.stop()
    assert second.exit_code == 69
    assert not [job for job in queue.list() if job.follows == second.id]
    said = queue.get(second.id).note
    assert "could not start a follow-up: the desktop lane is marked down in" in said
    assert "--where desktop" in said


async def test_a_refused_follow_up_is_in_the_announcement_even_if_dispatch_announces_first(
    tmp_path,
):
    """#5503: dispatch announces pending finished jobs on its own; one whose follow-up is
    still being decided waits, so its chat reads why no follow-up came."""
    told: list[str] = []

    async def notify(job: Job, message: str) -> bool:
        told.append(message)
        return True

    queue = _queue(tmp_path, notify=notify)
    await queue.start()
    job = queue.submit(
        command=[sys.executable, "-c", "pass"], cwd=str(tmp_path), session_key="claude_code:m:s"
    )
    await _wait_for(lambda: told, what="the first completion message")
    deciding = asyncio.Event()

    async def follow_up_now(finished: Job) -> None:
        deciding.set()
        await asyncio.sleep(0.1)  # a checkout being made, while dispatch runs
        queue._add_note(finished.id, "The queue could not start a follow-up: the queue is full")

    queue._follow_up_now = follow_up_now
    following = asyncio.create_task(queue._follow_up(job.id))
    await deciding.wait()
    # Unannounced again only once the follow-up is deciding (#5566): set before the task
    # starts, the queue's own dispatch loop could announce it in that gap, note-less.
    queue._jobs[job.id] = replace(queue.get(job.id), notified=False)
    await queue._announce_pending()
    assert len(told) == 1
    await following
    await queue._announce_by_id(job.id)
    await queue.stop()
    assert len(told) == 2 and "could not start a follow-up: the queue is full" in told[1]


async def test_a_suite_no_other_lane_can_run_stays_on_its_unreachable_lane(tmp_path, monkeypatch):
    """#5503: a remote suite this host cannot run (no virtualenv) is not moved here while
    its lane is skipped as unreachable, on any path that placed it; a lane the owner marked
    down still refuses it, and says so."""
    worktree = _fake_worktree(tmp_path)
    now = [time.time()]
    queue = _queue(tmp_path, clock=lambda: now[0])
    queue._unreachable_until = {DESKTOP: now[0] + 60, KUBE: now[0] + 60}

    # The CLI chose desktop, and the queue would move it here; the `--if-needed` and
    # follow-up paths arrive here already.
    chosen = queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True)
    placed = queue.submit(command=["pytest"], cwd=str(worktree), lane=LOCAL, lane_defaulted=True)
    assert (chosen.lane, placed.lane) == (DESKTOP, DESKTOP)
    assert "no other lane can run this, so it runs on desktop anyway" in placed.note
    assert "runs on desktop anyway" in chosen.note
    # A healthy lane that could run it means this host was chosen first: its own refusal.
    queue._unreachable_until = {DESKTOP: now[0] + 60}
    with pytest.raises(JobError, match="has no virtualenv"):
        queue.submit(command=["pytest"], cwd=str(worktree), lane=LOCAL, lane_defaulted=True)
    queue._unreachable_until = {DESKTOP: now[0] + 60, KUBE: now[0] + 60}
    # A lane named here is still this host, and still refused for what it lacks.
    with pytest.raises(JobError, match="has no virtualenv"):
        queue.submit(command=["pytest"], cwd=str(worktree), lane=LOCAL)

    marked = tmp_path / "job-lanes-down"
    marked.write_text("desktop\nkube\n", encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    with pytest.raises(JobError, match="the desktop lane is marked down in .*--where desktop"):
        queue.submit(command=["pytest"], cwd=str(worktree), lane=LOCAL, lane_defaulted=True)
    # The owner marks a lane down after the CLI chose it: the queue does not keep it.
    queue._unreachable_until = {}
    with pytest.raises(JobError, match="the desktop lane is marked down in"):
        queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE, lane_defaulted=True)
    marked.write_text("kube\n", encoding="utf-8")
    moved = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE, lane_defaulted=True)
    assert (moved.lane, moved.note) == (
        DESKTOP,
        "the kube lane is marked down, so this went to desktop",
    )
    named = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE)
    assert named.lane == KUBE


# ---- desktop first (#2297) -------------------------------------------------


def _profile_runner(worktree: Path, body: str = "") -> None:
    runner = worktree / "scripts" / "kube_pytest.sh"
    runner.write_text(
        f"#!/bin/bash\n{body}echo \"ran on ${KUBE_PROFILE_ENV}: $*\"\n", encoding="utf-8"
    )
    runner.chmod(0o755)


async def test_an_desktop_job_asks_the_runner_for_desktop(tmp_path):
    worktree = _fake_worktree(tmp_path)
    _profile_runner(worktree)
    queue = _queue(tmp_path)
    await queue.start()

    final = await _settle(
        queue, queue.submit(command=["pytest", "-q"], cwd=str(worktree), lane=DESKTOP).id
    )
    await queue.stop()

    assert (final.state, final.lane) == (DONE, DESKTOP)
    assert Path(final.log_path).read_text().strip() == "ran on desktop: -q"
    assert "Ran in a pod on the desktop, not on this host." in job_message(final)


def test_the_desktop_lane_runs_the_agentdeck_checkout_only(tmp_path):
    trailhead = _fake_trailhead(tmp_path)
    queue = _queue(tmp_path)

    with pytest.raises(JobError, match="desktop lane does not run the trailhead checkout"):
        queue.submit(command=["pytest"], cwd=str(trailhead / "web"), lane=DESKTOP)


async def test_desktop_without_room_or_switched_off_moves_the_job_to_the_dev_cluster(tmp_path):
    """The runner exits 75 for a full node and for one that does not answer."""
    worktree = _fake_worktree(tmp_path)
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = desktop ]; then echo "off"; exit {KUBE_NO_ROOM_EXIT}; fi\n',
    )
    queue = _queue(tmp_path)
    await queue.start()

    chosen = await _settle(
        queue,
        queue.submit(
            command=["pytest", "-q"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True
        ).id,
    )
    named = await _settle(
        queue, queue.submit(command=["pytest", "-q"], cwd=str(worktree), lane=DESKTOP).id
    )
    await queue.stop()

    assert (chosen.state, chosen.lane, chosen.moved_from_lane) == (DONE, KUBE, DESKTOP)
    assert chosen.note == moved_note(DESKTOP, KUBE)
    assert Path(chosen.log_path).read_text().splitlines() == ["off", "ran on kube: -q"]
    assert moved_note(DESKTOP, KUBE) in job_message(chosen)
    # An explicit `--where desktop` is obeyed, refusal and all.
    assert (named.state, named.lane, named.exit_code) == (FAILED, DESKTOP, KUBE_NO_ROOM_EXIT)


async def test_a_busy_desktop_sends_the_next_chosen_job_to_the_dev_cluster(tmp_path):
    """desktop has one slot; the second suite runs on the dev cluster now rather
    than waiting a whole suite for it. A job that named desktop waits its turn,
    and nothing lands on the Mac even with its slots free."""
    worktree = _fake_worktree(tmp_path)
    _profile_runner(worktree, f'[ "${KUBE_PROFILE_ENV}" = desktop ] && sleep 30\n')
    queue = _queue(tmp_path, desktop_slots=1)
    await queue.start()
    busy = queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True)
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="desktop to start")
    named = queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP)
    chosen = queue.submit(
        command=["pytest"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True
    )

    spilled = await _settle(queue, chosen.id)
    assert queue.get(named.id).state == QUEUED
    assert queue.get(busy.id).lane == DESKTOP

    for job in (busy, named):
        await queue.cancel(job.id)
    await queue.stop()

    assert (spilled.state, spilled.lane, spilled.moved_from_lane) == (DONE, KUBE, DESKTOP)
    assert spilled.note == spilled_note(DESKTOP, KUBE)
    assert Path(spilled.log_path).read_text().strip() == "ran on kube:"


async def test_a_spilled_job_the_dev_cluster_has_no_room_for_waits_for_desktop(tmp_path):
    """#2303: a job spilled off a busy desktop that the dev cluster cannot place
    goes back to wait for desktop instead of failing, and the queue stops
    spilling there for a while, so the next job waits for desktop as well."""
    worktree = _fake_worktree(tmp_path)
    hold = tmp_path / "hold"
    hold.touch()
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = kube ]; then echo "no room"; '
        f'exit {KUBE_NO_ROOM_EXIT}; fi\n'
        f'if [ "$1" = busy ]; then while [ -e {hold} ]; do sleep 0.05; done; fi\n',
    )
    now = [1000.0]
    queue = _queue(tmp_path, desktop_slots=1, clock=lambda: now[0])
    await queue.start()
    busy = queue.submit(
        command=["pytest", "busy"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True
    )
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="desktop to start")
    spilled = queue.submit(
        command=["pytest", "one"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True
    )
    await _wait_for(
        lambda: queue.get(spilled.id).note == spill_back_note(DESKTOP),
        what="the spilled job to come back",
    )
    behind = queue.submit(
        command=["pytest", "two"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True
    )
    await asyncio.sleep(0.3)
    assert (queue.get(spilled.id).state, queue.get(spilled.id).lane) == (QUEUED, DESKTOP)
    assert (queue.get(behind.id).state, queue.get(behind.id).lane) == (QUEUED, DESKTOP)

    hold.unlink()
    first = await _settle(queue, spilled.id)
    second = await _settle(queue, behind.id)
    await queue.stop()

    assert (first.state, first.lane, first.moved_from_lane) == (DONE, DESKTOP, KUBE)
    assert Path(first.log_path).read_text().splitlines() == ["no room", "ran on desktop: one"]
    assert spill_back_note(DESKTOP) in job_message(first)
    assert (second.state, second.lane, second.note) == (DONE, DESKTOP, "")


async def test_spilling_resumes_once_the_pause_after_no_room_is_over(tmp_path):
    worktree = _fake_worktree(tmp_path)
    full = tmp_path / "full"
    full.touch()
    hold = tmp_path / "hold"
    hold.touch()
    _profile_runner(
        worktree,
        f'if [ "${KUBE_PROFILE_ENV}" = kube ] && [ -e {full} ]; '
        f'then exit {KUBE_NO_ROOM_EXIT}; fi\n'
        f'if [ "$1" = busy ]; then while [ -e {hold} ]; do sleep 0.05; done; fi\n',
    )
    now = [1000.0]
    queue = _queue(tmp_path, desktop_slots=1, clock=lambda: now[0])
    await queue.start()
    busy = queue.submit(
        command=["pytest", "busy"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True
    )
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="desktop to start")
    first = queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP, lane_defaulted=True)
    await _wait_for(
        lambda: queue.get(first.id).note == spill_back_note(DESKTOP),
        what="the spilled job to come back",
    )
    full.unlink()
    now[0] += SPILL_PAUSE_S + 1
    queue._wake.set()

    spilled_again = await _settle(queue, first.id)
    hold.unlink()
    await _settle(queue, busy.id)
    await queue.stop()

    assert (spilled_again.state, spilled_again.lane) == (DONE, KUBE)
    assert spilled_again.note == spilled_note(DESKTOP, KUBE)


async def test_a_suite_this_host_took_spills_to_the_dev_cluster_while_its_slot_is_taken(
    tmp_path, monkeypatch
):
    """#2826: with desktop marked down this host has its one slot; the second
    suite takes the dev cluster rather than waiting. One that also tests another
    checkout, or that named this host, waits; and nothing spills to a lane that
    is itself marked down."""
    worktree = _fake_worktree(tmp_path)
    other = _fake_worktree(tmp_path / "other")
    _profile_runner(worktree)
    hold = tmp_path / "hold"
    hold.touch()
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    busy = queue.submit(
        command=["bash", "-c", f"while [ -e {hold} ]; do sleep 0.05; done"],
        cwd=str(worktree),
    )
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="the local slot to fill")
    named = queue.submit(command=["uv", "run", "pytest"], cwd=str(worktree))
    both = queue.submit(
        command=["uv", "run", "pytest"],
        cwd=str(worktree),
        lane_defaulted=True,
        purpose="verification",
        run_id="run-1",
        workspaces=[str(other)],
    )
    chosen = queue.submit(command=["uv", "run", "pytest"], cwd=str(worktree), lane_defaulted=True)

    spilled = await _settle(queue, chosen.id)
    assert (queue.get(named.id).state, queue.get(both.id).state) == (QUEUED, QUEUED)

    marked = tmp_path / "job-lanes-down"
    marked.write_text("kube\n", encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    held = queue.submit(command=["uv", "run", "pytest"], cwd=str(worktree), lane_defaulted=True)
    await asyncio.sleep(0.3)
    assert (queue.get(held.id).state, queue.get(held.id).lane) == (QUEUED, LOCAL)

    for job in (named, both, held, busy):
        await queue.cancel(job.id)
    hold.unlink()
    await queue.stop()

    assert (spilled.state, spilled.lane, spilled.moved_from_lane) == (DONE, KUBE, LOCAL)
    assert spilled.note == spilled_note(LOCAL, KUBE)
    assert Path(spilled.log_path).read_text().strip() == "ran on kube:"


async def test_a_big_host_spills_to_desktop_then_the_dev_cluster_and_waits_for_memory(
    tmp_path, monkeypatch
):
    """#3614: a host that runs suites first sends the next one to desktop while its own
    slot is taken, then to the dev cluster, and one desktop has no room for comes back to
    wait here. Short of memory, this host counts as full though a slot is free."""
    monkeypatch.setenv(jobs_module.LOCAL_FIRST_MIN_CORES_ENV, "10")
    monkeypatch.setattr(jobs_module, "usable_cores", lambda: 12)
    worktree = _fake_worktree(tmp_path)
    hold = tmp_path / "hold"
    hold.touch()
    _profile_runner(
        worktree,
        f'if [ "$1" = full ]; then echo "no room"; exit {KUBE_NO_ROOM_EXIT}; fi\n'
        f'while [ -e {hold} ]; do sleep 0.05; done\n',
    )
    memory = [True]
    gate = MemoryGate(available=lambda: (100 if memory[0] else 0) * 1024**3, floor=lambda: 1)
    queue = _queue(tmp_path, slots=2, memory_gate=gate)
    await queue.start()
    busy = queue.submit(
        command=["bash", "-c", f"while [ -e {hold} ]; do sleep 0.05; done"], cwd=str(worktree)
    )
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="one local slot to fill")
    memory[0] = False

    def suite(*args: str) -> Job:
        return queue.submit(
            command=["uv", "run", "pytest", *args], cwd=str(worktree), lane_defaulted=True
        )

    to_desktop = suite("one")
    await _wait_for(lambda: queue.get(to_desktop.id).state == RUNNING, what="the first spill")
    to_kube = suite("two")
    await _wait_for(lambda: queue.get(to_kube.id).state == RUNNING, what="the second spill")
    held = queue.submit(command=["uv", "run", "pytest"], cwd=str(worktree))
    await _wait_for(lambda: queue.memory_waiting == 1, what="the memory check")
    assert queue.get(held.id).state == QUEUED, "a free slot but no memory"

    assert (queue.get(to_desktop.id).lane, queue.get(to_desktop.id).note) == (
        DESKTOP, spilled_note(LOCAL, DESKTOP)
    )
    assert (queue.get(to_kube.id).lane, queue.get(to_kube.id).note) == (
        KUBE, spilled_note(LOCAL, KUBE)
    )
    hold.unlink()
    await _settle(queue, to_desktop.id)
    await _settle(queue, to_kube.id)
    await queue.cancel(held.id)
    await _settle(queue, busy.id)
    hold.touch()

    # desktop answering "no room" sends the spilled suite back here to wait.
    marked = tmp_path / "job-lanes-down"
    marked.write_text("kube\n", encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    bounced = suite("full")
    await _wait_for(
        lambda: queue.get(bounced.id).note == spill_back_note(LOCAL),
        what="the spilled job to come back",
    )
    await asyncio.sleep(0.1)
    assert (queue.get(bounced.id).lane, queue.get(bounced.id).state) == (LOCAL, QUEUED)
    await queue.cancel(bounced.id)
    await _wait_for(lambda: queue.memory_waiting == 0, what="nothing left waiting here")

    # This host marked down: a suite placed here goes to a pod though a local slot is free,
    # and a job no pod can run still runs here.
    memory[0] = True
    marked.write_text("local\n", encoding="utf-8")
    hold.unlink()
    away = await _settle(queue, suite("three").id)
    build = await _settle(queue, queue.submit(command=["true"], cwd=str(worktree)).id)
    await queue.stop()
    # The dev cluster, as desktop's "no room" above paused spilling there.
    assert (away.lane, away.state, away.moved_from_lane) == (KUBE, DONE, LOCAL)
    assert (build.lane, build.state) == (LOCAL, DONE)


def test_a_local_agentdeck_suite_splits_the_cores_unless_it_says_otherwise(
    tmp_path, monkeypatch
):
    """#3614: two suites at once each get their share of the cores, not one worker per core."""
    worktree = _fake_worktree(tmp_path)
    monkeypatch.setattr(jobs_module, "local_suite_workers", lambda: 6)
    monkeypatch.setattr(jobs_module, "usable_cores", lambda: 12)
    queue = _queue(tmp_path)

    def argv(*command: str) -> list[str]:
        return jobs_module._argv(queue.submit(command=list(command), cwd=str(worktree)))

    assert argv("uv", "run", "pytest", "-q") == ["uv", "run", "pytest", "-q", "-n", "6"]
    for given in (["-n", "2"], ["-n2"], ["--numprocesses=3"], ["-p", "no:xdist"]):
        assert argv("uv", "run", "pytest", *given)[-len(given):] == given
        assert "6" not in argv("uv", "run", "pytest", *given)
    assert argv("make", "build") == ["make", "build"]
    # One slot's share is every core, which the project's own `-n auto` already is.
    monkeypatch.setattr(jobs_module, "usable_cores", lambda: 6)
    assert argv("uv", "run", "pytest", "-q") == ["uv", "run", "pytest", "-q"]


def test_a_spill_is_known_by_its_state_not_its_note_and_memory_is_reserved_per_start(tmp_path):
    """#3614 review: a run appends to the note (a quarantine line), so the spill is kept as
    state, and survives a reload; and two starts a moment apart cannot both spend the same
    free memory, nor can a lease spend what a suite just took."""
    worktree = _fake_worktree(tmp_path)
    queue = _queue(tmp_path)
    job = queue.submit(command=["uv", "run", "pytest"], cwd=str(worktree), lane_defaulted=True)
    moved = queue._move_lane(job.id, DESKTOP, spilled_note(LOCAL, DESKTOP), spilled=True)
    quarantined = replace(moved, note=f"{moved.note}; Left out 1 quarantined test")
    assert jobs_module._spilled_from(quarantined) == LOCAL
    assert Job.from_dict(quarantined.to_dict()).spilled is True
    assert jobs_module._spilled_from(replace(quarantined, spilled=False)) is None

    gib = 1024**3
    now = [0.0]
    gate = MemoryGate(available=lambda: 7 * gib, floor=lambda: 6 * gib, clock=lambda: now[0])
    assert gate.ok()
    gate.admit(lambda: True)
    assert not gate.ok(), "the first start's share is still counted as free"
    leases = SlotLeases(slot_paths=slot_paths("lease", 1, tmp_path), memory_gate=gate)
    assert asyncio.run(leases.acquire(label="scan")) is None
    assert leases.short_of_memory is True
    now[0] += 121
    assert gate.ok(), "its own use shows in MemAvailable by now"


async def test_a_local_job_that_ends_gives_its_memory_share_back_at_once(tmp_path):
    """#6296: with room for one share, the next job starts when the last one ends, however it
    ends, not two minutes after it started; a job still running keeps its share."""
    worktree = _fake_worktree(tmp_path)
    gib = 1024**3
    # The gate's clock stands still, so only the end of a job can free its share.
    gate = MemoryGate(available=lambda: 7 * gib, floor=lambda: 6 * gib, clock=lambda: 0.0)
    queue = _queue(tmp_path, slots=3, memory_gate=gate)
    await queue.start()

    def submit(*command: str) -> Job:
        return queue.submit(command=list(command), cwd=str(worktree))

    try:
        for command, state in ((["true"], DONE), (["false"], FAILED), (["/no/such"], FAILED)):
            assert (await _settle(queue, submit(*command).id)).state == state
        running = submit("sleep", "60")
        await _wait_for(lambda: queue.get(running.id).state == RUNNING, what="the long job")
        held = submit("true")
        await _wait_for(lambda: queue.memory_waiting == 1, what="the memory check")
        assert queue.get(held.id).state == QUEUED, "the running job's share is still reserved"
        await queue.cancel(running.id)
        assert (await _settle(queue, held.id)).state == DONE
        assert gate.reserved_bytes() == 0
    finally:
        await queue.stop()


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("python", ["python3.14", "python3", "/opt/venv/bin/python"])
async def test_follow_ups_keep_the_python_the_local_verification_used(
    tmp_path, monkeypatch, automatic, python
):
    queue = _queue(tmp_path)
    pinned = {ref: _fake_worktree(tmp_path / ref) for ref in ("head", "base")}
    monkeypatch.setattr(jobs_module, "_pinned_checkout", lambda cwd, ref, prefix: str(pinned[ref]))
    prefix = [python, "-m", "pytest"]
    verification = Job.from_dict(
        _row(
            command=[*prefix, "-v", "-rf", "-n", "4", "--dist", "loadfile", "tests"],
            cwd=str(tmp_path),
            lane=LOCAL,
            lane_defaulted=automatic,
            purpose=VERIFICATION,
            state=FAILED,
            tested_workspace={"root": str(tmp_path), "head": "head", "base_head": "base"},
        )
    )
    queue._jobs[verification.id] = verification
    finished = verification
    test = "tests/test_a.py::t"
    for kind, ref in [(flaky.RERUN, "head"), (flaky.RERUN, "head"), (flaky.BASE, "base")]:
        before = set(queue._jobs)
        await queue._submit_follow_up(finished, flaky.FollowUp(kind, verification.id, (test,)))
        [added] = set(queue._jobs) - before
        finished = queue.get(added)
        assert finished.command == [*prefix, "-rA", "-q", test]
        assert finished.cwd == str(pinned[ref])
        assert finished.lane == LOCAL


def test_follow_ups_never_keep_a_python_from_inside_the_repository(tmp_path):
    """#3043: such a virtualenv can import another worktree's code (#6294)."""
    main = tmp_path / "repo"
    tested = tmp_path / "elsewhere" / "issue-1"  # a worktree need not lie under the main checkout
    checkout = str(main / ".worktrees" / "verify-rerun-abc")
    outside = tmp_path / "venv" / "bin"
    for folder in (main / ".venv/bin", tested / ".venv/bin", outside):
        folder.mkdir(parents=True)
    (outside / "python").touch()
    (tested / ".venv/bin/python").symlink_to(outside / "python")
    (tmp_path / "alias").symlink_to(main)  # /home and /var/home are one place on the host

    def launcher(python: str, **changes) -> list[str]:
        row = _row(
            command=[python, "-m", "pytest"], lane=LOCAL, tested_workspace={"root": str(tested)}
        )
        return jobs_module._follow_up_pytest(Job.from_dict({**row, **changes}), checkout)

    kept = str(outside / "python")
    assert launcher(kept) == [kept, "-m", "pytest"]
    uv = ["uv", "run", "pytest"]
    for inside in (
        ".venv/bin/python",
        str(tested / ".venv/bin/python"),
        str(main / ".venv/bin/python"),
        str(tmp_path / "alias/.venv/bin/python"),
    ):
        assert launcher(inside) == uv, inside
    assert launcher(kept, tested_workspace=None) == uv
    for python in (kept, "python3.14"):
        assert launcher(python, lane=KUBE) == uv
    for command in (["pytest", "-q"], ["uv", "run", "pytest"], [str(outside / "pytest")]):
        assert launcher("", command=command) == uv


async def test_a_follow_up_of_a_queue_placed_verification_can_leave_this_host(
    tmp_path, monkeypatch
):
    """#3043: a verification the queue placed here by fallback has its failing tests rerun
    on a pod while this host's one slot is held, not queued behind it. One whose submitter
    named this host, or that also tested another checkout, keeps its follow-ups here."""
    worktree = _fake_worktree(tmp_path)
    other = _fake_worktree(tmp_path / "other")
    # The pod skips the test as it skips one that needs git (#4864).
    _profile_runner(
        worktree,
        'echo "=== short test summary info ==="\n'
        'echo "SKIPPED [1] tests/test_a.py:1: no git checkout here"\n',
    )
    monkeypatch.setattr(jobs_module, "_pinned_checkout", lambda cwd, sha, prefix: str(worktree))
    marked = tmp_path / "job-lanes-down"
    marked.write_text("desktop\n", encoding="utf-8")
    monkeypatch.setenv("AGENTDECK_JOB_LANES_DOWN", str(marked))
    hold = tmp_path / "hold"
    hold.touch()
    queue = _queue(tmp_path, slots=1)

    def verification(**placed) -> Job:
        return queue.submit(
            command=["uv", "run", "pytest"],
            cwd=str(worktree),
            lane=LOCAL,
            purpose="verification",
            work_id="github_issue:eerovil/agentdeck#3043",
            **placed,
        )

    chosen = verification(lane_defaulted=True)
    named = verification()
    both = verification(lane_defaulted=True, workspaces=[str(other)])
    for job in (chosen, named, both):
        await queue.cancel(job.id)  # finished before the queue starts, as if they had run
    await queue.start()
    busy = queue.submit(
        command=["bash", "-c", f"while [ -e {hold} ]; do sleep 0.05; done"],
        cwd=str(worktree),
    )
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="the local slot to fill")

    def follow_of(job: Job) -> Job:
        [follow] = [row for row in queue.list() if row.follows == job.id]
        return follow

    for job in (chosen, named, both):
        await queue._submit_follow_up(
            queue.get(job.id), flaky.FollowUp(flaky.RERUN, job.id, ("tests/test_a.py::t",))
        )
    rerun = await _settle(queue, follow_of(chosen).id)
    await asyncio.sleep(0.3)
    kept = [queue.get(follow_of(job).id) for job in (named, both)]
    assert [(job.state, job.lane) for job in kept] == [(QUEUED, LOCAL), (QUEUED, LOCAL)]

    # #4864: the pod's run listed no pass (the pod skips a test that needs git), so it says it
    # checked nothing, and the next follow-up waits for this host instead of the pod again.
    assert flaky.not_run(rerun.to_dict()) == ("tests/test_a.py::t",)
    assert "did not run on" in rerun.note and "counts neither way" in rerun.note
    await queue._submit_follow_up(
        queue.get(chosen.id), flaky.FollowUp(flaky.BASE, chosen.id, ("tests/test_a.py::t",))
    )
    [again] = [row for row in queue.list() if row.follows == chosen.id and row.id != rerun.id]
    await asyncio.sleep(0.3)
    again = queue.get(again.id)
    assert (again.state, again.lane, again.lane_defaulted) == (QUEUED, LOCAL, False)
    assert "earlier run elsewhere skipped them" in queue.get(chosen.id).note
    # A log cut before its summary lists no pass at all: that is not read as a skip.
    cut = tmp_path / "cut.log"
    cut.write_text("PASSED tests/test_a.py::t\n", encoding="utf-8")
    assert jobs_module._not_run(replace(rerun, log_path=str(cut))) == ()
    # An unexpected pass or an expected failure ran the test, though neither forgives it.
    for word in ("XPASS", "XFAIL"):
        ran = tmp_path / f"{word}.log"
        ran.write_text(
            f"=== short test summary info ===\n{word} tests/test_a.py::t - reason\n",
            encoding="utf-8",
        )
        assert jobs_module._not_run(replace(rerun, log_path=str(ran))) == ()
    # The verification's own lane marked down: not pinned there, as a pinned job would wait.
    marked.write_text("desktop\nlocal\n", encoding="utf-8")
    await queue._submit_follow_up(
        queue.get(chosen.id), flaky.FollowUp(flaky.BASE, chosen.id, ("tests/test_a.py::t",))
    )
    [unpinned] = [
        row
        for row in queue.list()
        if row.follows == chosen.id and row.id not in {rerun.id, again.id}
    ]
    assert unpinned.lane_defaulted is True and unpinned.lane != LOCAL
    await _settle(queue, unpinned.id)

    for job in (*kept, again, busy):
        await queue.cancel(job.id)
    hold.unlink()
    await queue.stop()

    assert (rerun.state, rerun.lane, rerun.lane_defaulted) == (DONE, KUBE, True)
    assert Path(rerun.log_path).read_text().strip().endswith(
        "ran on kube: -rA -q tests/test_a.py::t"
    )


async def test_a_rerun_or_base_check_starts_ahead_of_a_suite_queued_before_it(tmp_path):
    """#3040: a merge-queue head's two-minute base check waited half an hour behind a whole
    suite for this host's one slot. A same-commit rerun or merge-base check goes first; a
    resubmitted verification is a whole suite again and keeps its place. A starred Work's
    ordinary job comes right after them (#3116), found by its chat's Work, and then a
    verification ahead of a plain job queued before it (#3611): a merge waits on the one.
    A merged Work's live check is level with it (#6300)."""
    hold = tmp_path / "hold"
    hold.touch()
    order = tmp_path / "order"
    queue = _queue(tmp_path, slots=1)
    queue._starred = lambda: {"GitHub_Issue:eerovil/AgentDeck#7"}  # case as spelled anywhere
    queue._checking_live = lambda: {"github_issue:eerovil/AgentDeck#9"}
    await queue.start()
    busy = queue.submit(
        command=["bash", "-c", f"while [ -e {hold} ]; do sleep 0.05; done"], cwd=str(tmp_path)
    )
    await _wait_for(lambda: queue.get(busy.id).state == RUNNING, what="the slot to fill")

    def noting(name: str) -> list[str]:
        return ["bash", "-c", f"echo {name} >> {order}"]

    jobs = [
        queue.submit(command=noting("suite"), cwd=str(tmp_path)),
        queue.submit(
            command=noting("resubmit"), cwd=str(tmp_path), follows="v", follow_kind=flaky.RESUBMIT
        ),
        queue.submit(
            command=noting("base"), cwd=str(tmp_path), follows="v", follow_kind=flaky.BASE
        ),
        queue.submit(
            command=noting("rerun"), cwd=str(tmp_path), follows="w", follow_kind=flaky.RERUN
        ),
        queue.submit(
            command=noting("starred"),
            cwd=str(tmp_path),
            work_id="github_issue:eerovil/agentdeck#7",
        ),
        queue.submit(
            command=noting("verify"),
            cwd=str(tmp_path),
            purpose=VERIFICATION,
            work_id="github_issue:eerovil/agentdeck#8",
        ),
        queue.submit(
            command=noting("live"), cwd=str(tmp_path), work_id="github_issue:eerovil/agentdeck#9"
        ),
    ]
    assert queue.get(jobs[4].id).work_id == "", "an ordinary job is still no Work's evidence"
    assert [job.id for job in queue.waiting()] == [jobs[i].id for i in (2, 3, 4, 5, 6, 0, 1)]

    def unreadable():
        raise OSError("no history")

    readable, queue._checking_live = queue._checking_live, unreadable
    assert [job.id for job in queue.waiting()] == [jobs[i].id for i in (2, 3, 4, 5, 0, 1, 6)]
    queue._checking_live = readable
    hold.unlink()
    for job in jobs:
        await _settle(queue, job.id)
    await queue.stop()

    ran = ["base", "rerun", "starred", "verify", "live", "suite", "resubmit"]
    assert order.read_text().split() == ran


def test_whether_the_lane_was_chosen_survives_a_restart(tmp_path):
    """A queued job outlives the runtime; so must its permission to move."""
    worktree = _fake_worktree(tmp_path)
    queue = _queue(tmp_path)
    chosen = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE, lane_defaulted=True)
    named = queue.submit(command=["pytest"], cwd=str(worktree), lane=KUBE)

    assert Job.from_dict(chosen.to_dict()).lane_defaulted is True
    assert Job.from_dict(named.to_dict()).lane_defaulted is False
    # A row written before #2170 reads as a lane the submitter named.
    old = {k: v for k, v in chosen.to_dict().items() if k != "lane_defaulted"}
    assert Job.from_dict(old).lane_defaulted is False


def test_a_row_written_before_the_lane_existed_still_loads(tmp_path):
    row = Job(
        id="old",
        command=["pytest"],
        cwd=str(tmp_path),
        log_path=str(tmp_path / "old.log"),
        submitted_at=time.time(),
    ).to_dict()
    row.pop("lane")

    assert Job.from_dict(row).lane == LOCAL


# ---- the base-branch baseline (#1737) ---------------------------------------


def _baseline_repo(path: Path) -> str:
    """A repository with an origin and the two files the environment identity is read from."""
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "master")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "Test")
    git("remote", "add", "origin", "git@github.com:owner/repo.git")
    (path / "uv.lock").write_text("lock\n")
    (path / "pyproject.toml").write_text("[project]\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    head = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/master", head)
    return head


def _summary_command(*failures: str, status: int | None = None) -> list[str]:
    """A command whose output is shaped the way pytest's really is.

    An all-pass run prints **no** summary section — pytest emits one only when it has
    something to put in it — so this must not print a header when there is nothing to report,
    or it would hide the very case a green baseline depends on.
    """
    if failures:
        lines = "\\n".join(f"FAILED {name} - AssertionError" for name in failures)
        printed = f"=== short test summary info ===\\n{lines}\\n{len(failures)} failed in 1.20s"
        status = 1 if status is None else status
    else:
        printed = "........ [100%]\\n12 passed in 1.20s"
        status = 0 if status is None else status
    return [sys.executable, "-c", f"import sys;print('{printed}');sys.exit({status})"]


async def test_a_zero_exit_whose_log_reports_failures_is_a_failed_run(tmp_path, monkeypatch):
    """A piped pytest (`pytest … | tail`) exits zero on failures and setup errors (#4565):
    the run is recorded, compared and announced as failed, and the notice says the exit code
    hid them. An all-pass zero exit stays a success."""
    repo = tmp_path / "repo"
    _baseline_repo(repo)
    monkeypatch.setattr(jobs_module, "_failures_present_on_base", lambda job: ())
    queue = _queue(tmp_path, slots=1)
    await queue.start()

    piped = queue.submit(
        command=_summary_command("tests/test_a.py::test_one", status=0),
        cwd=str(repo),
        purpose="verification",
        run_id="run-1",
    )
    # A plain pytest run (named so) whose pipe kept only the closing count of its setup errors.
    errors_only = queue.submit(
        command=[sys.executable, "-c", "print('....E\\n75 passed, 2 errors in 3.10s')", "pytest"],
        cwd=str(repo),
    )
    clean = queue.submit(command=_summary_command(), cwd=str(repo))
    # Not a test run: reading an old failing log back is not a failure of its own.
    shown = queue.submit(
        command=[sys.executable, "-c", "print('=== 1 failed, 3 passed in 0.50s ===')"],
        cwd=str(repo),
    )
    failed = await _settle(queue, piped.id)
    erred = await _settle(queue, errors_only.id)
    passed = await _settle(queue, clean.id)
    read_back = await _settle(queue, shown.id)
    await queue.stop()

    # The verification is compared with its base, as a non-zero failed one is.
    assert failed.base_present == ()
    assert read_back.state == DONE

    assert (failed.state, failed.exit_code, failed.result_class) == (FAILED, 0, "failure")
    assert failed.failures == ("tests/test_a.py::test_one",)
    assert failed.failures_complete is True
    assert "exit code 0 hid" in job_message(failed)
    assert jobs_module.HIDDEN_FAILURES_NOTE in job_message(failed)
    assert (erred.state, erred.result_class) == (FAILED, "failure")
    assert erred.failures_complete is False
    assert (passed.state, passed.result_class, passed.note) == (DONE, "success", "")


async def test_a_finished_run_records_what_it_failed(tmp_path):
    repo = tmp_path / "repo"
    _baseline_repo(repo)
    queue = _queue(tmp_path, slots=1)
    await queue.start()

    job = queue.submit(command=_summary_command("tests/test_a.py::test_one"), cwd=str(repo))
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.failures == ("tests/test_a.py::test_one",)
    assert final.failures_complete is True
    assert final.environment.startswith(f"{LOCAL}:")


def test_a_failure_list_reads_a_parametrized_id_whole_from_the_per_test_record(tmp_path):
    """An id holding `] - ` cannot be told from pytest's reason on the summary line alone; the
    record the suite's conftest kept names it whole (#3865)."""
    from agentdeck.test_timings import TimingRecorder, timings_path_for_log

    log = tmp_path / "job.log"
    test = "tests/test_a.py::test_one[foo] - bar]"
    log.write_text(f"=== short test summary info ===\nFAILED {test} - AssertionError\n")
    recorder = TimingRecorder(timings_path_for_log(log), worker="gw0")
    recorder.start(test)
    recorder.report(test, "call", "failed")
    recorder.stop(test)
    job = MagicMock(log_path=str(log))

    assert jobs_module._read_failures(job) == ((test,), True)
    assert jobs_module._read_failures(job, succeeded=True) == ((), True)
    # A summary of only skips beside a count of failures names none of them: not whole.
    log.write_text(
        "=== short test summary info ===\nSKIPPED [1] tests/a.py:4: no\n"
        "=== 1 failed, 2 passed, 1 skipped in 0.30s ===\n"
    )
    assert jobs_module._read_failures(job) == ((), False)


async def test_a_clean_run_becomes_the_baseline_a_later_branch_run_finds(tmp_path):
    repo = tmp_path / "repo"
    base = _baseline_repo(repo)
    queue = _queue(tmp_path, slots=1)
    await queue.start()

    job = queue.submit(command=_summary_command("tests/test_a.py::test_one"), cwd=str(repo))
    final = await _settle(queue, job.id)
    await queue.stop()

    # On master the merge base is HEAD itself, so this job's own lookup key is the key its
    # result was stored under -- which is exactly how a branch off it will find it.
    ledger = BaselineLedger(tmp_path / "jobs" / BASELINE_FILENAME)
    stored = ledger.lookup(baseline.lookup_key(final.to_dict()))
    assert stored is not None
    assert stored["head"] == base
    assert stored["failures"] == ["tests/test_a.py::test_one"]


async def test_an_all_pass_run_becomes_a_green_baseline(tmp_path):
    """The case a real pytest run exercises and a printed header would have hidden: an
    all-pass suite emits no summary section at all, and must still be recorded as a base
    result with nothing failing -- otherwise the feature has no green baseline to compare
    against, which is the ordinary case."""
    repo = tmp_path / "repo"
    _baseline_repo(repo)
    queue = _queue(tmp_path, slots=1)
    await queue.start()

    job = queue.submit(command=_summary_command(), cwd=str(repo))
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.state == DONE
    assert "short test summary info" not in Path(final.log_path).read_text()
    assert final.failures_complete is True
    stored = BaselineLedger(tmp_path / "jobs" / BASELINE_FILENAME).lookup(
        baseline.lookup_key(final.to_dict())
    )
    assert stored is not None
    assert stored["failures"] == []


async def test_a_run_over_an_edited_tree_is_not_kept_as_a_baseline(tmp_path):
    repo = tmp_path / "repo"
    _baseline_repo(repo)
    (repo / "uv.lock").write_text("edited\n")
    queue = _queue(tmp_path, slots=1)
    await queue.start()

    job = queue.submit(command=_summary_command(), cwd=str(repo))
    await _settle(queue, job.id)
    await queue.stop()

    assert not (tmp_path / "jobs" / BASELINE_FILENAME).exists()


async def test_a_baseline_that_cannot_be_written_never_costs_the_job_its_result(tmp_path):
    repo = tmp_path / "repo"
    _baseline_repo(repo)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    ledger = BaselineLedger(blocker / "baselines.json")
    queue = _queue(tmp_path, slots=1)
    queue._baselines = ledger
    await queue.start()

    job = queue.submit(command=_summary_command(), cwd=str(repo))
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.state == DONE
    assert final.result_class == "success"


# ---- cancelling ------------------------------------------------------------


async def test_cancelling_a_running_job_stops_it_and_frees_the_slot(tmp_path):
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    job = queue.submit(command=[sys.executable, "-c", SLOW], cwd=str(tmp_path))
    await _wait_for(lambda: queue.get(job.id).state == RUNNING, what="the job to start")

    await queue.cancel(job.id)
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.state == CANCELLED
    assert try_take_slot(queue._slots()) is not None


async def test_cancelling_while_the_process_spawns_still_stops_it(tmp_path, monkeypatch):
    """A job reads as running before its process exists (#2616): a cancel in
    that window found nothing to stop, and the job ran to its end."""
    entered = asyncio.Event()
    release = asyncio.Event()
    original = jobs_module.asyncio.create_subprocess_exec

    async def slow_spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(jobs_module.asyncio, "create_subprocess_exec", slow_spawn)
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    job = queue.submit(command=[sys.executable, "-c", SLOW], cwd=str(tmp_path))
    await asyncio.wait_for(entered.wait(), 5)
    assert queue.get(job.id).state == RUNNING

    await queue.cancel(job.id)
    release.set()
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.state == CANCELLED
    assert final.note == "cancelled while running"
    assert try_take_slot(queue._slots()) is not None


async def test_cancelling_a_queued_job_never_runs_it(tmp_path):
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    blocker = queue.submit(command=[sys.executable, "-c", SLOW], cwd=str(tmp_path))
    waiting = queue.submit(command=[sys.executable, "-c", "print('never')"], cwd=str(tmp_path))
    await _wait_for(lambda: queue.get(blocker.id).state == RUNNING, what="the blocker to start")

    cancelled = await queue.cancel(waiting.id)
    await queue.cancel(blocker.id)
    await queue.stop()

    assert cancelled.state == CANCELLED
    assert not Path(waiting.log_path).exists()


async def test_a_rolled_back_chat_hears_nothing_of_the_jobs_it_forgot(tmp_path):
    """A rollback (#3474) cancels the chat's jobs from the removed part, unannounced."""
    clock = _Clock()
    queue = _queue(tmp_path, slots=1, clock=lambda: clock.now)
    kept = queue.submit(command=["true"], cwd=str(tmp_path), session_key="acct:s")
    clock.now += 100
    since = clock.now
    forgotten = queue.submit(command=["true"], cwd=str(tmp_path), session_key="acct:s")
    other = queue.submit(command=["true"], cwd=str(tmp_path), session_key="acct:other")

    silenced = await queue.silence(["acct:s"], since)

    assert [job.id for job in silenced] == [forgotten.id]
    assert queue.get(forgotten.id).state == CANCELLED
    assert queue.get(forgotten.id).notified
    assert queue.get(kept.id).state == QUEUED
    assert queue.get(other.id).state == QUEUED


async def test_cancelling_during_workspace_capture_never_starts_the_command(
    tmp_path, monkeypatch
):
    entered = threading.Event()
    release = threading.Event()
    original = jobs_module.collect_workspace_snapshot

    def slow_snapshot(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(jobs_module, "collect_workspace_snapshot", slow_snapshot)
    marker = tmp_path / "command-ran"
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    job = queue.submit(
        command=[
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
        ],
        cwd=str(tmp_path),
    )
    assert await asyncio.to_thread(entered.wait, 5)

    await queue.cancel(job.id)
    release.set()
    final = await _settle(queue, job.id)
    await queue.stop()

    assert final.state == CANCELLED
    assert final.note == "cancelled before command start"
    assert not marker.exists()


# ---- submission refusals ---------------------------------------------------


def test_a_submission_needs_a_command_and_a_real_directory(tmp_path):
    queue = _queue(tmp_path)

    with pytest.raises(JobError):
        queue.submit(command=[], cwd=str(tmp_path))
    with pytest.raises(JobError):
        queue.submit(command=["true"], cwd=str(tmp_path / "does-not-exist"))


@pytest.mark.parametrize("version_missing", [True, False])
async def test_a_command_that_cannot_start_fails_rather_than_wedging_the_queue(
    tmp_path, version_missing
):
    queue = _queue(tmp_path, slots=1)
    await queue.start()
    command = [str(tmp_path / "not-a-program")]
    if version_missing:
        job = Job.from_dict(_row(command=["python999.99", "-m", "pytest"], lane=LOCAL))
        launcher = jobs_module._follow_up_pytest(job, str(tmp_path))
        command = [*launcher, "-rA", "-q", "tests/test_a.py::t"]
        assert command[0] == "python999.99"
    broken = queue.submit(command=command, cwd=str(tmp_path))
    final = await _settle(queue, broken.id)

    assert final.state == FAILED
    assert "could not start" in final.note

    # The slot went back, so the next job still runs.
    good = queue.submit(command=[sys.executable, "-c", "print('fine')"], cwd=str(tmp_path))
    assert (await _settle(queue, good.id)).state == DONE
    await queue.stop()


# ---- surviving a runtime restart -------------------------------------------


def _write_jobs(tmp_path: Path, rows: list[dict]) -> None:
    directory = tmp_path / "jobs"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "jobs.json").write_text(json.dumps(rows))


def _row(**overrides) -> dict:
    row = {
        "id": "job-1",
        "command": ["pytest", "-q"],
        "cwd": "/tmp",
        "log_path": "/tmp/job-1.log",
        "submitted_at": time.time(),
        "state": RUNNING,
        "session_key": "claude_code:main:sid",
        "label": "",
        "started_at": time.time(),
        "finished_at": None,
        "exit_code": None,
        "note": "",
        "notified": False,
    }
    row.update(overrides)
    return row


async def test_a_job_the_restart_killed_comes_back_interrupted_and_is_announced(tmp_path):
    """A restart replaces the runtime, so a row that says `running` is a lie.

    Left alone it is worse than a lie: the chat that submitted it waits forever
    for a message about a process that no longer exists.
    """
    _write_jobs(tmp_path, [_row()])
    told: list[str] = []

    async def notify(job: Job, message: str) -> bool:
        told.append(message)
        return True

    queue = _queue(tmp_path, notify=notify)
    await queue.start()
    await queue.stop()

    job = queue.get("job-1")
    assert job.state == INTERRUPTED
    assert "restarted" in job.note
    assert told and "Resubmit" in told[0]
    assert "was cut off by a runtime restart after 0 min" in told[0]


async def test_a_cut_off_job_says_how_long_it_ran_up_to_its_last_output(tmp_path):
    """#2625: "did not run" sent workers to rerun a suite that had died at 86%. The time the
    runtime spent coming back ran nothing, so the log's last write is where it stopped."""
    log = tmp_path / "job-1.log"
    log.write_text("....F....\n")
    started = time.time() - 3600
    os.utime(log, (started + 20 * 60, started + 20 * 60))
    _write_jobs(tmp_path, [_row(log_path=str(log), started_at=started)])
    told: list[str] = []

    async def notify(job: Job, message: str) -> bool:
        told.append(message)
        return True

    queue = _queue(tmp_path, notify=notify)
    await queue.start()
    await queue.stop()

    [message] = told
    assert message.startswith(
        "Your queued job job-1 was cut off by a runtime restart after 20 min."
    )
    assert "did not run" not in message
    assert "Ran for" not in message, "its finish time is the new runtime's start"


async def test_a_restart_takes_a_running_job_back_instead_of_cutting_it_off(
    tmp_path, monkeypatch
):
    """#3248: the job runs outside the runtime, so the next runtime watches it to its end.

    No systemd here: the scope prefix is dropped, which leaves the wrapper that records the
    exit code and holds the slot -- the part a restart actually depends on.
    """

    async def scopes(_memory_max: str) -> bool:
        return True

    monkeypatch.setattr(jobs_module.worker_limits, "available", scopes)
    monkeypatch.setattr(jobs_module, "_scope_prefix", lambda _job_id: [])
    release = tmp_path / "release"
    told: list[str] = []

    async def notify(job: Job, message: str) -> bool:
        told.append(message)
        return True

    first = _queue(tmp_path, slots=1, notify=notify, survive_restart=True)
    await first.start()
    job = first.submit(
        command=[
            sys.executable,
            "-c",
            f"import os, time\nwhile not os.path.exists({str(release)!r}): time.sleep(0.01)\n"
            # The slot's descriptor is the wrapper's alone (a runtime's is usually above 9).
            "fds = []\n"
            "for fd in os.listdir('/proc/self/fd'):\n"
            "    try: fds.append(os.readlink(f'/proc/self/fd/{fd}'))\n"
            "    except OSError: pass\n"
            "print('slot fds:', [path for path in fds if 'slot-' in path], flush=True)\n"
            "raise SystemExit(3)",
        ],
        cwd=str(tmp_path),
        session_key="claude_code:main:sid",
    )
    running = await _wait_for(lambda: (row := first.get(job.id)) and row.pid and row)
    assert first.running_jobs_a_restart_would_cut() == 0, "it outlives the runtime"
    await first.stop()
    assert first.get(job.id).state == RUNNING
    os.kill(running.pid, 0)  # still running with no runtime watching it
    assert jobs_module.try_take_slot(first.heavy_slots()) is None, "the job keeps its slot"

    second = _queue(tmp_path, slots=1, notify=notify, survive_restart=True)
    await second.start()
    assert second.get(job.id).state == RUNNING
    release.touch()
    final = await _settle(second, job.id)
    await second.stop()

    assert (final.state, final.exit_code) == (FAILED, 3)
    assert "slot fds: []" in Path(final.log_path).read_text()
    assert told and "cut off" not in told[0]
    assert not os.path.exists(running.exit_path)


async def test_a_job_that_finished_while_no_runtime_ran_keeps_its_exit_code(tmp_path):
    exit_path = tmp_path / "job-1.log.exit"
    exit_path.write_text("0\n")
    _write_jobs(tmp_path, [_row(pid=2**22 + 1, pid_start=1, exit_path=str(exit_path))])

    # A runtime that cannot save the outcome keeps the exit file, the one record of it.
    unsaved = _queue(tmp_path, survive_restart=True)
    unsaved._save = lambda: False
    await unsaved.start()
    await _wait_for(lambda: "job-1" not in unsaved._running, what="the unsaved finish")
    await unsaved.stop()
    assert exit_path.exists()

    queue = _queue(tmp_path, survive_restart=True)
    await queue.start()
    final = await _settle(queue, "job-1")
    await queue.stop()

    assert (final.state, final.exit_code) == (DONE, 0)
    assert not exit_path.exists()


def test_a_job_that_never_started_still_did_not_run():
    job = Job.from_dict(_row(state=INTERRUPTED, started_at=None, finished_at=time.time()))

    assert job_message(job).startswith("Your queued job job-1 did not run.")


async def test_an_unavailable_completion_retries_after_restart_exactly_once(tmp_path):
    _write_jobs(tmp_path, [_row(state=DONE, finished_at=time.time(), exit_code=0)])

    unavailable = _runtime_app(tmp_path)
    await unavailable.state.jobs.start()
    await unavailable.state.jobs.stop()

    assert unavailable.state.jobs.get("job-1").notified is False
    unavailable.state.budget_db.close()

    retry = _runtime_app(tmp_path)
    retry.state.restart_nudges.deliver_to_session = AsyncMock(
        return_value=DeliverResult(True, "queued", session_id="sid")
    )
    await retry.state.jobs.start()
    await retry.state.jobs.stop()

    assert retry.state.jobs.get("job-1").notified is True
    retry.state.restart_nudges.deliver_to_session.assert_awaited_once()
    assert retry.state.restart_nudges.deliver_to_session.await_args.kwargs[
        "delivery_id"
    ] == "job-finished:job-1"
    retry.state.budget_db.close()

    already_delivered = _runtime_app(tmp_path)
    already_delivered.state.restart_nudges.deliver_to_session = AsyncMock()
    await already_delivered.state.jobs.start()
    await already_delivered.state.jobs.stop()

    already_delivered.state.restart_nudges.deliver_to_session.assert_not_awaited()
    already_delivered.state.budget_db.close()


@pytest.mark.parametrize("review", [None, "arrives", "accepted"])
async def test_a_crash_after_fenced_delivery_replays_without_a_second_write(tmp_path, review):
    from agentdeck.github_cache import GitHubMetadata, GitHubMetadataCache
    from agentdeck.models import PullRequestRef

    row = _row(state=DONE, finished_at=time.time(), exit_code=0)
    if review:
        row = _failed_verification_row(tmp_path)
    _write_jobs(tmp_path, [row])
    writes: list[str] = []
    fence_path = tmp_path / "session-deliveries.json"

    def notifier(fence: SessionDeliveryFence):
        async def notify(job: Job, message: str) -> bool:
            async def send() -> InjectResult:
                writes.append(message)
                return InjectResult(True, session_id="sid")

            result = await fence.deliver(
                "main",
                "sid",
                message,
                images=[],
                operation="queue",
                delivery_id=f"job-finished:{job.id}",
                send=send,
            )
            return result.accepted

        return notify

    first_fence = SessionDeliveryFence(
        fence_path, budget_exhausted=lambda _label, _session_id: False
    )
    first = _queue(tmp_path, notify=notifier(first_fence))
    if review:
        from agentdeck.db import Db
        from agentdeck.runtime import job_review_pointer

        db = Db(tmp_path / "reviews.db")
        cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
        head = row["tested_workspace"]["head"]
        db.ensure_session_chats([row["session_key"]])
        db.record_session_pull_request(row["session_key"], PullRequestRef("o/r", 2, row["work_id"]))
        add_review_event(db, "o/r#2", head, "asked", "ask", 1)
        cache.offer(
            "pr-ref:v1:o/r:2",
            GitHubMetadata(dict(state="OPEN", headRefName="topic", headRefOid=head)),
        )

        def finding():
            add_review_event(db, "o/r#2", head, "findings", "found", 2, {"text": "detail"})

        if review == "accepted":
            finding()
        first._prepare_failure = lambda job, msg: job_review_pointer(db, cache, job, msg)

    pending = first.load()
    save = first._save
    if review:
        first._save = MagicMock(return_value=False)
        await first._announce(pending[0])
        assert not writes  # never write before the text is durable
    first._save = lambda: False if writes else save()  # crash before notified=true reaches disk
    await first._announce(pending[0])
    if review:
        assert ("pending review findings" in writes[0]) == (review == "accepted")
        if review == "accepted":
            add_review_event(db, "o/r#2", head, "accepted", "accept", 3)
        else:
            finding()
        assert first._prepare_failure(pending[0], job_message(pending[0])) != writes[0]

    retry_fence = SessionDeliveryFence(
        fence_path, budget_exhausted=lambda _label, _session_id: False
    )
    retry = _queue(tmp_path, notify=notifier(retry_fence))
    retry._prepare_failure = first._prepare_failure
    await retry.start()
    await retry.stop()

    assert retry.get("job-1").notified is True
    assert len(writes) == 1
    assert "pending_message" not in retry._read()[0]
    if review:
        db.close()


@pytest.mark.parametrize(
    ("moved_on", "kind"),
    [
        ("running", flaky.RERUN),
        # A verification queued at the new head has no tested head yet; the head its checkout
        # was at when it was submitted says where it is (#5187 helper checks).
        ("queued", flaky.BASE),
        ("queued topic\u2028suffix", flaky.RERUN),
        ("queued topic\u2029", flaky.BASE),
        ("queued topic\u0085suffix", flaky.RESUBMIT),
        ("running", flaky.RESUBMIT),
        *(("sibling", kind) for kind in (flaky.RERUN, flaky.BASE, flaky.RESUBMIT)),
        ("mixed", flaky.RERUN),
        ("", flaky.RERUN),
        ("queued at the old head", flaky.RERUN),
        # A poller Run's card waits on the message even from a rerun with no run_id of its
        # own (#5187 review).
        ("running, a Run's", flaky.RERUN),
    ],
)
async def test_a_follow_up_of_a_head_the_work_moved_past_does_not_wake_its_chat(
    tmp_path, moved_on, kind
):
    """#5186: two reruns and a merge-base run of an old head woke the chat that had already
    queued a verification of its new head. A follow-up finishing then is noted, not sent."""
    now = time.time()
    work = "github_issue:eerovil/agentdeck#5184"
    run = "gen-1" if moved_on.endswith("Run's") else ""

    def tested(head: str) -> dict:
        return {"head": head, "repository": "eerovil/agentdeck", "branch": "topic"}

    follow = {"follows": "v", "follow_kind": kind, "state": "failed", "exit_code": 1}
    if kind == flaky.RESUBMIT:
        follow |= {
            "purpose": VERIFICATION,
            "work_id": work,
            "tested_workspace": tested("old"),
            "tested_branch": "topic",
        }
    rows = [
        _row(
            id="v",
            purpose=VERIFICATION,
            work_id=work,
            run_id=run,
            state="failed",
            exit_code=1,
            finished_at=now,
            notified=True,
            submitted_at=now - 60,
            tested_workspace=tested("old"),
            tested_branch="topic",
        ),
        _row(id="r", finished_at=now, submitted_at=now - 50, **follow),
    ]
    if moved_on:
        queued = moved_on.startswith("queued")
        at = "old" if moved_on.endswith("old head") else "new"
        submitted = tested(at)
        if moved_on.startswith("queued topic"):
            from test_flaky_verification import _git_repo

            repo = _git_repo(tmp_path / "git")
            branch = moved_on.removeprefix("queued ")
            subprocess.run(["git", "-C", str(repo), "switch", "-qc", branch], check=True)
            submitted = jobs_module.checkout_at(str(repo))
        rows.append(
            _row(
                id="n",
                purpose=VERIFICATION,
                work_id=work,
                run_id=run,
                submitted_at=now - 40,
                state=QUEUED if queued else RUNNING,
                tested_branch={"sibling": "other", "mixed": ""}.get(moved_on, "topic"),
                tested_workspace=None
                if queued
                else dict(tested(at), branch="other" if moved_on == "sibling" else "topic"),
                submitted_workspace=submitted,
            )
        )
    _write_jobs(tmp_path, rows)
    sent: list[str] = []

    async def notify(job: Job, message: str) -> bool:
        sent.append(job.id)
        return True

    queue = _queue(tmp_path, notify=notify)
    queue.load()
    await queue._announce(queue.get("r"))

    silenced = moved_on in {"running", "queued"}
    assert queue.get("r").notified is True
    assert sent == ([] if silenced else ["r"])
    if moved_on.startswith("queued topic"):
        from test_flaky_verification import FLAKE, _verif

        later = queue.get("n").to_dict()
        failed = _verif(work_id=work, run_id="", submitted_at=now - 60)
        assert flaky.follow_up(failed, [failed, later]) == flaky.FollowUp(
            flaky.RERUN, "v", (FLAKE,)
        )
        assert later["submitted_workspace"]["branch"] == branch
    # The queued one is named by the head it was submitted at (#5187 review).
    said = "Not announced: verification v was superseded by job n at new."
    assert (said in queue.get("r").note) is silenced


@pytest.mark.parametrize("kind", [flaky.RERUN, flaky.BASE])
@pytest.mark.parametrize("branch", ["topic", "sibling"])
async def test_recheck_the_branch_after_preparing_a_checkout(tmp_path, monkeypatch, kind, branch):
    """#5187 review: making the pinned checkout yields, and a verification of the new head
    queued meanwhile must stop the rerun, and its unused checkout is removed."""
    now = time.time()
    work = "github_issue:eerovil/agentdeck#5184"
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    removed: list[str] = []
    _write_jobs(
        tmp_path,
        [
            _row(
                id="v",
                purpose=VERIFICATION,
                work_id=work,
                state="failed",
                exit_code=1,
                finished_at=now,
                notified=True,
                submitted_at=now - 60,
                tested_branch="topic",
                tested_workspace={"head": "old", "repository": "eerovil/agentdeck"},
            ),
        ],
    )
    queue = _queue(tmp_path)
    queue.load()

    def pin(cwd, head, prefix):
        queue._jobs["n"] = Job.from_dict(
            _row(
                id="n",
                purpose=VERIFICATION,
                work_id=work,
                state=QUEUED,
                submitted_at=now,
                submitted_workspace={
                    "head": "new",
                    "repository": "eerovil/agentdeck",
                    "branch": branch,
                },
            )
        )
        return str(pinned)

    monkeypatch.setattr(jobs_module, "_pinned_checkout", pin)
    monkeypatch.setattr(jobs_module, "_remove_pinned_checkout", removed.append)
    before = set(queue._jobs)
    await queue._submit_follow_up(queue.get("v"), flaky.FollowUp(kind, "v", ("t",)))
    if branch == "topic":
        assert set(queue._jobs) - before == {"n"}
        assert removed == [str(pinned)]
    else:
        assert [j.follow_kind for j in queue.list() if j.follows] == [kind]
        assert removed == []


def test_only_confirmed_detachment_inherits_the_release_branch(tmp_path, monkeypatch):
    from test_flaky_verification import _git_repo

    from agentdeck.poller_engine import workspace

    repo = str(_git_repo(tmp_path / "git"))
    claim = jobs_module.checkout_at(repo)
    job = Job.from_dict(
        _row(cwd=repo, submitted_workspace=dict(claim, branch="topic", pinned=True))
    )
    attached = workspace.collect_workspace_snapshot(repo, command=job.command)
    assert jobs_module._tested_branch(job, attached) == "master"
    assert jobs_module._tested_branch(job, replace(attached, branch="other")) == ""
    subprocess.run(["git", "-C", repo, "switch", "-q", "--detach"], check=True)
    detached = workspace.collect_workspace_snapshot(repo, command=job.command)
    assert jobs_module._tested_branch(job, detached) == "topic"
    for change in ({"head": "other"}, {"repository": "o/r"}, {"pinned": False}, {"branch": ""}):
        other = replace(job, submitted_workspace={**job.submitted_workspace, **change})
        assert jobs_module._tested_branch(other, detached) == ""
    run = workspace._run

    def fail_branch(cwd, args, *rest):
        return (1, (b"", False)) if args[0] == "branch" else run(cwd, args, *rest)

    monkeypatch.setattr(workspace, "_run", fail_branch)
    failed = workspace.collect_workspace_snapshot(repo, command=job.command)
    assert failed.as_record() == detached.as_record()
    for snapshot, expected in ((failed, ""), (detached, "topic")):
        tested = replace(
            job,
            tested_branch=jobs_module._tested_branch(job, snapshot),
            tested_workspace=snapshot.as_record(),
        )
        retry = jobs_module._claimed_workspace(Job.from_dict(tested.to_dict()))
        assert retry["branch"] == expected
        assert (
            jobs_module._tested_branch(replace(job, submitted_workspace=retry), detached)
            == expected
        )


def test_a_verification_reads_its_checkouts_head_when_submitted(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-q", "-b", "topic"],
        ["remote", "add", "origin", "git@github.com:Eerovil/AgentDeck.git"],
        ["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    submitted = jobs_module.checkout_at(str(repo))
    assert Job.from_dict(_row(submitted_workspace=submitted)).submitted_workspace == submitted
    assert submitted == {
        "branch": "topic",
        "head": head,
        "repository": "eerovil/agentdeck",
        "root": str(repo),
    }
    assert jobs_module.checkout_at(str(tmp_path / "missing")) == {}
    row = Job.from_dict(
        {**_row(), "submitted_workspace": {"head": head, "repository": "eerovil/agentdeck"}}
    )
    assert Job.from_dict(row.to_dict()).submitted_workspace == {
        "head": head,
        "repository": "eerovil/agentdeck",
    }


async def test_a_job_that_waited_all_morning_is_dropped_rather_than_run(tmp_path):
    stale = _row(id="stale", state=QUEUED, submitted_at=time.time() - QUEUED_TTL_S - 60)
    fresh = _row(id="fresh", state=QUEUED, submitted_at=time.time(), command=["true"])
    _write_jobs(tmp_path, [stale, fresh])

    queue = _queue(tmp_path)
    interrupted = queue.load()

    assert [job.id for job in interrupted] == ["stale"]
    assert queue.get("fresh").state == QUEUED


def test_a_malformed_row_blocks_the_whole_queue_until_a_clean_reload(tmp_path):
    _write_jobs(tmp_path, [{"id": "bad"}, _row(id="good", state=DONE)])
    queue = _queue(tmp_path)
    queue.load()

    assert queue.unread
    assert queue.get("bad") is None
    assert queue.get("good") is None
    _write_jobs(tmp_path, [_row(id="good", state=DONE)])
    queue.load()
    assert not queue.unread
    assert queue.get("good") is not None


def test_an_unnotified_completion_is_not_pruned_before_delivery(tmp_path):
    old = time.time() - 2 * FINISHED_RETENTION_S
    _write_jobs(
        tmp_path,
        [
            _row(id="pending", state=DONE, finished_at=old, notified=False),
            _row(id="delivered", state=DONE, finished_at=old, notified=True),
        ],
    )
    queue = _queue(tmp_path)

    pending = queue.load()

    assert [job.id for job in pending] == ["pending"]
    assert queue.get("pending") is not None
    assert queue.get("delivered") is None


def test_a_finished_job_with_no_chat_ages_out(tmp_path):
    """Nothing ever marks a chat-less row notified, so notified cannot be what prunes it (#2162)."""
    old = time.time() - 2 * FINISHED_RETENTION_S
    _write_jobs(
        tmp_path,
        [
            _row(id="old-chatless", state=DONE, finished_at=old, session_key=None),
            _row(id="new-chatless", state=DONE, finished_at=time.time(), session_key=None),
        ],
    )
    queue = _queue(tmp_path)

    queue.load()

    assert queue.get("old-chatless") is None
    assert queue.get("new-chatless") is not None


def test_the_cap_trims_chatless_rows_before_a_fresh_poller_result(tmp_path, monkeypatch):
    """#2138's passed suite was the row the cap trimmed, three minutes after it finished.

    Chat-less rows had piled up past the cap unprunable, so the just-announced rows were the
    only ones it could take. The engine reads a poller-bound result on a later wake, so the cap
    must leave it for ordinary retention.
    """
    monkeypatch.setattr(jobs_module, "MAX_JOBS", 3)
    now = time.time()
    _write_jobs(
        tmp_path,
        [
            _row(id=f"chatless-{index}", state=DONE, submitted_at=now - 3600 + index,
                 finished_at=now - 3600 + index, session_key=None)
            for index in range(4)
        ]
        + [
            _row(id="poller", state=DONE, submitted_at=now - 7200, finished_at=now - 60,
                 notified=True, purpose="verification", run_id="gen-2138"),
        ],
    )
    queue = _queue(tmp_path)

    queue.load()

    assert queue.get("poller") is not None
    assert [job.id for job in queue.list()] == ["poller", "chatless-2", "chatless-3"]


def test_the_cap_trims_a_runs_ordinary_job_like_any_other(tmp_path, monkeypatch):
    """#2622: every job a Run's chat queues names the Run, but only a verification row is a
    result the engine still has to read. An ordinary one, once announced, is trimmed as before."""
    monkeypatch.setattr(jobs_module, "MAX_JOBS", 2)
    now = time.time()
    _write_jobs(
        tmp_path,
        [
            _row(id="ordinary", state=DONE, submitted_at=now - 7200, finished_at=now - 60,
                 notified=True, run_id="gen-1"),
            _row(id="verification", state=DONE, submitted_at=now - 7100, finished_at=now - 60,
                 notified=True, purpose="verification", run_id="gen-1"),
            _row(id="newest", state=DONE, submitted_at=now - 60, finished_at=now - 30,
                 notified=True),
        ],
    )
    queue = _queue(tmp_path)

    queue.load()

    assert queue.get("ordinary") is None
    assert {job.id for job in queue.list()} == {"verification", "newest"}


def test_an_unreadable_state_file_starts_empty(tmp_path):
    directory = tmp_path / "jobs"
    directory.mkdir(parents=True)
    (directory / "jobs.json").write_text("{not json")
    queue = _queue(tmp_path)

    assert queue.load() == []
    assert queue.list() == []
    with pytest.raises(jobs_module.JobError, match="unreadable"):
        queue.submit(command=["true"], cwd=str(tmp_path))
    assert (directory / "jobs.json").read_text() == "{not json"
    (directory / "jobs.json").write_text("[]")
    queue.load()
    assert queue.submit(command=["true"], cwd=str(tmp_path)).state == "queued"


# ---- the message -----------------------------------------------------------


def test_the_message_says_what_happened_without_needing_the_log(tmp_path):
    log = tmp_path / "out.log"
    log.write_text("collected 12 items\n1 failed, 11 passed\n")
    job = Job(
        id="abc123",
        command=["pytest", "-q"],
        cwd=str(tmp_path),
        log_path=str(log),
        submitted_at=100.0,
        state=FAILED,
        started_at=100.0,
        finished_at=142.0,
        exit_code=1,
    )
    message = job_message(job)

    assert "abc123" in message
    assert "failed" in message
    assert "Exit code: 1" in message
    assert "42s" in message
    assert "1 failed, 11 passed" in message
    # Its log has no summary of failures, so the notice says it could not name them (#4566).
    assert "Failing tests: could not be read." in message
    assert "full set once, on your final commit" in message

    # A verification whose every selected test was quarantined ran nothing (#4776): pytest
    # exits 5, and the notice says so instead of a failure list it cannot have.
    log.write_text("no tests ran in 6.05s\nkube_pytest: pytest exited 5\n")
    quarantined = replace(
        job,
        command=["pytest", "-q", "tests/t.py::test_flaky"],
        exit_code=5,
        purpose=VERIFICATION,
        quarantined=("tests/t.py::test_flaky",),
    )
    message = job_message(quarantined)
    assert "Your queued job abc123 ran no tests: every test it selected is quarantined." in (
        message
    )
    assert "nothing was left to run" in message
    assert "without `--verification`" in message
    assert "Failing tests" not in message
    # Still read as the deck's own job notice, not a person's words.
    assert deck_notices.is_job_message(message)
    # A command whose own paths collected nothing ran no test for its own reason, even when
    # the repository has other quarantined tests (#4776 review).
    for command in (
        ["pytest", "-q", "tests/empty_dir"],
        ["pytest", "-q", "tests/other.py::test_new"],
        ["bin/test.sh"],
    ):
        other = job_message(replace(quarantined, command=command))
        assert "ran no tests" not in other, command
        assert "Failing tests: could not be read." in other or command == ["bin/test.sh"]
    # Options and their values do not count as tests chosen.
    marked = replace(
        quarantined, command=["pytest", "-q", "-m", "not browser", *quarantined.quarantined]
    )
    assert "ran no tests" in job_message(marked)
    # Nor does a path-shaped option value (#4778 review): the node id alone decides.
    configured = replace(
        quarantined, command=["pytest", "-c", "tests/pytest.ini", *quarantined.quarantined]
    )
    assert "ran no tests" in job_message(configured)
    # Exit 5 with nothing left out is an ordinary failure, and still asks for the failures.
    assert "Failing tests: could not be read." in job_message(replace(quarantined, quarantined=()))


def test_a_failed_test_job_names_its_failing_tests_and_asks_for_a_focused_rerun(tmp_path):
    log = tmp_path / "out.log"
    log.write_text(
        "============ test session starts ============\n"
        "collected 32 items\n"
        "========= short test summary info ==========\n"
        "FAILED tests/test_ui.py::test_menu[mobile] - AssertionError: hidden\n"
        "FAILED tests/test_ui.py::test_cart - TimeoutError\n"
        "======= 2 failed, 30 passed in 210.00s =======\n"
    )
    job = Job(
        id="abc123",
        command=["uv", "run", "pytest", "-c", "ci.ini", "tests/test_ui.py"],
        cwd=str(tmp_path),
        log_path=str(log),
        submitted_at=100.0,
        state=FAILED,
        started_at=100.0,
        finished_at=310.0,
        exit_code=1,
    )
    failures, complete = jobs_module._read_failures(job)
    job = replace(job, failures=failures, failures_complete=complete)
    message = job_message(job)

    listed = "Failing tests:\n- tests/test_ui.py::test_cart\n- tests/test_ui.py::test_menu[mobile]"
    assert listed in message
    # The rerun is the job's own command with its options kept: a bare ``pytest``, or one
    # stripped of ``-c``/``-p``, may not collect the test the same way.
    assert (
        "run the job's own command, `uv run pytest -c ci.ini tests/test_ui.py`, keeping its "
        "options and replacing its test paths with the node ids"
    ) in message
    assert "not the whole file or suite" in message
    assert "full set once, on your final commit, as the verification" in message
    assert "could not be read" not in message

    # Cut off before the summary header: the ids that remain are not called the whole list.
    cut = replace(job, failures=("tests/test_ui.py::test_cart",), failures_complete=False)
    assert "the list may be incomplete" in job_message(cut)

    # A long list is cut to what a notice can hold, and says how many more there are.
    many = replace(job, failures=tuple(f"tests/t.py::test_{n:02}" for n in range(25)))
    assert "- tests/t.py::test_19\n- and 5 more in the full output" in job_message(many)
    assert "test_20" not in job_message(many)
    # Past the read's own cap the true count is unknown, so it is not given as exact.
    capped = replace(
        job, failures=tuple(f"t.py::test_{n:03}" for n in range(200)), failures_complete=False
    )
    assert "- and at least 180 more in the full output" in job_message(capped)

    # A script that runs pytest is rechecked through itself, never through a bare pytest.
    script = replace(job, command=["bin/test.sh", "tests/test_ui.py"])
    assert "`bin/test.sh tests/test_ui.py`, keeping its options" in job_message(script)
    assert "`pytest" not in job_message(script)
    # A list that could not be read is rechecked the same way once found.
    unread = replace(job, failures=(), failures_complete=False)
    assert "`uv run pytest -c ci.ini tests/test_ui.py`, keeping its options" in (
        job_message(unread)
    )

    for case in (job, cut, many, capped, script, unread):
        notice = job_message(case)
        assert "Unless project rules explicitly allow keeping unaffected passes, run" in notice
        assert "Always run required final checks" in notice
        assert "Reuse a documented pass only if no later change could affect that file" in notice
        assert "Rerun all affected files and any you are unsure about. Report coverage" in notice
        assert "cannot safely narrow the command, run it unchanged" in notice
    for case in (cut, many, capped):
        assert "Check the full output for any other failures" in job_message(case)

    # When the queue already reruns or resubmits its failures, or the job is that rerun, its
    # note speaks for them and the notice adds no advice of its own.
    assert "Failing tests" not in job_message(job, followed_up=True)
    assert "Failing tests" not in job_message(replace(job, follows="v1", follow_kind="rerun"))

    # A read summary naming no test says so, and names none.
    unnamed = replace(job, failures=(), failures_complete=True)
    assert "The pytest summary names no failing test" in job_message(unnamed)

    # A command that ran no tests gets no word about tests, even when a path in it holds the
    # word (a pytest temporary directory), and a passed one none either.
    lint = replace(job, command=["ruff", "check"], failures=(), failures_complete=False)
    log.write_text("src/x.py:1:1: F401 unused import\n")
    assert "Failing tests" not in job_message(lint)
    tmp = replace(lint, command=["python", "-c", "open('/tmp/pytest-of-me/x/pytest.ini')"])
    assert "Failing tests" not in job_message(tmp)
    assert "Failing tests" not in job_message(replace(job, state=DONE, exit_code=0))


# ---- the runtime's own routes ----------------------------------------------


def _runtime_app(tmp_path):
    from agentdeck.config import PollerConfig

    manifest = tmp_path / "poller" / "instances" / "o" / "poller.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        'contract = 1\n[board]\norg = "o"\nproject_number = 1\n'
        '[[repos]]\nid = "r"\nholds_code = true\ntest_command = ["bin/test.sh", "--fast"]\n'
    )
    return create_runtime_app(
        AppConfig(
            poller=PollerConfig(root=str(tmp_path / "poller")),
            history=HistoryConfig(db_path=str(tmp_path / "runtime-jobs.db")),
            jobs=JobsConfig(state_dir=str(tmp_path / "jobs")),
            accounts=[],
        )
    )


async def test_runtime_forwards_the_release_branch_to_the_queue(tmp_path, monkeypatch):
    app = _runtime_app(tmp_path)
    called = []

    async def record(work, repo, head, **kwargs):
        called.append((kwargs["branch"], kwargs["command"]))

    monkeypatch.setattr(app.state.jobs, "rerun_verification", record)
    body = {"work_id": "github_issue:o/r#1", "repository": "o/r", "head": "a" * 40}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        for command in (None, ["bin/test.sh"], ["bin/test.sh", "--fast"]):
            result = await client.post(
                "/jobs/rerun-verification", json=dict(body, command=command, branch="target")
            )
            assert result.status_code == 200 and called[-1] == ("target", command)
        await client.post("/jobs/rerun-verification", json=body)
        assert called[-1] == ("", None)


async def test_the_runtime_accepts_lists_and_refuses_unknown_jobs(tmp_path):
    app = _runtime_app(tmp_path)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        submitted = await client.post(
            "/jobs",
            json={"command": ["true"], "cwd": str(tmp_path), "session_key": None, "label": "smoke"},
        )
        listed = await client.get("/jobs")
        missing = await client.get("/jobs/nope")
        refused = await client.post(
            "/jobs", json={"command": [], "cwd": str(tmp_path), "session_key": None, "label": ""}
        )
        # #4399: a rerun takes no command but a light pull request's ``bin/test.sh``.
        rerun = {"work_id": "github_issue:o/r#1", "repository": "o/r", "head": "a" * 40}
        other = await client.post(
            "/jobs/rerun-verification", json={**rerun, "command": ["sh", "-c", "x"]}
        )
        script = await client.post(
            "/jobs/rerun-verification", json={**rerun, "command": ["bin/test.sh"]}
        )
        # #5068: and the command the manifest names as that repository's test_command.
        fast = ["bin/test.sh", "--fast"]
        named = await client.post("/jobs/rerun-verification", json={**rerun, "command": fast})
        elsewhere = await client.post(
            "/jobs/rerun-verification", json={**rerun, "repository": "o/s", "command": fast}
        )

        queue = app.state.jobs
        damaged = json.dumps([submitted.json(), {}])
        queue._path.write_text(damaged)
        assert queue.load() == [] and queue.list() == []
        url = f"/jobs/{submitted.json()['id']}"
        assert (await client.get(url)).status_code == 503
        assert (await client.post(url + "/cancel")).status_code == 503
        assert queue._path.read_text() == damaged

    assert other.status_code == 400
    assert script.status_code == 200 and script.json() == {"job": None}
    assert named.status_code == 200 and named.json() == {"job": None}
    assert elsewhere.status_code == 400
    assert submitted.status_code == 200
    assert submitted.json()["state"] == QUEUED
    assert [job["id"] for job in listed.json()["jobs"]] == [submitted.json()["id"]]
    assert missing.status_code == 404
    assert refused.status_code == 422
    app.state.budget_db.close()


async def test_the_topbar_s_read_gets_only_running_and_queued_rows(tmp_path, monkeypatch):
    """#2864: the pill read the whole retained queue every two seconds; `active=1` skips
    finished rows, and the plain read every other caller makes is unchanged."""
    from dataclasses import replace as replace_job

    app = _runtime_app(tmp_path)
    queue = app.state.jobs
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        live = await client.post(
            "/jobs",
            json={"command": ["true"], "cwd": str(tmp_path), "session_key": None, "label": "a"},
        )
        jobs = queue.list()
        finished = replace_job(jobs[0], id="finished-job", state="done")
        monkeypatch.setattr(queue, "list", lambda: [*jobs, finished])
        active = await client.get("/jobs", params={"active": "1"})
        everything = await client.get("/jobs")

    assert [job["id"] for job in active.json()["jobs"]] == [live.json()["id"]]
    assert "heavy_slots" in active.json()
    assert active.json()["memory_waiting"] == 0
    assert [job["id"] for job in everything.json()["jobs"]] == [live.json()["id"], "finished-job"]
    app.state.budget_db.close()


async def test_a_verification_submitted_to_the_runtime_records_the_head_it_was_queued_at(
    tmp_path, monkeypatch
):
    """#5186: a queued verification of a new head supersedes the old one's follow-ups before
    it starts, so the route records where its checkout was; an ordinary job reads nothing."""
    import agentdeck.runtime as runtime_module

    read: list[str] = []
    monkeypatch.setattr(
        runtime_module,
        "checkout_at",
        lambda cwd: read.append(cwd) or {"head": "h", "repository": "o/r"},
    )
    app = _runtime_app(tmp_path)
    lock = str(tmp_path / "live.lock")
    body = {
        "command": ["true"], "cwd": str(tmp_path), "session_key": None, "label": "a", "lock": lock
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        plain = await client.post("/jobs", json=body)
        proof = await client.post(
            "/jobs", json={**body, "purpose": VERIFICATION, "work_id": "github_issue:o/r#1"}
        )

    assert plain.json()["submitted_workspace"] is None
    assert plain.json()["lock"] == lock
    assert proof.json()["submitted_workspace"] == {"head": "h", "repository": "o/r"}
    assert read == [str(tmp_path)]
    app.state.budget_db.close()


HEAD = "a" * 40
W = "github_issue:o/robot#7"
_EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_CLEAN = {
    "root": "/w",
    "head": HEAD,
    "staged_sha256": _EMPTY,
    "tracked_diff_sha256": _EMPTY,
    "untracked_sha256": _EMPTY,
    "untracked_count": 0,
}


async def test_follow_up_preparation_is_pending_until_it_fails(tmp_path, monkeypatch):
    queue = _queue(tmp_path)
    cwd = str(tmp_path)
    snapshot = dict(_CLEAN, root=cwd, repository="o/r")
    job = queue.submit(command=["true"], cwd=cwd, work_id=W, purpose=VERIFICATION)
    queue._jobs[job.id] = replace(
        job,
        state=FAILED,
        result_class="failure",
        tested_workspace=snapshot,
        verified_workspace=snapshot,
        tested_workspaces={"o/r": snapshot},
        verified_workspaces={"o/r": snapshot},
    )
    monkeypatch.setattr(flaky, "follow_up", lambda *args: flaky.FollowUp(flaky.RERUN, job.id))
    seen = []

    async def prepare(*args):
        seen.append(queue.existing_verification(W, snapshot, cwd, job.command)["reused"])
        raise OSError("no checkout")

    monkeypatch.setattr(queue, "_submit_follow_up", prepare)
    events = []
    queue.on_change = lambda: events.append(queue.live_row(queue.get(job.id)))
    await queue._follow_up(job.id)
    assert events and not events[-1].get("preparing")
    assert seen == ["pending follow-up"]
    assert queue.existing_verification(W, snapshot, cwd, job.command) is None


@pytest.mark.parametrize("winner", ["author", "robot"])
async def test_final_admission_uses_the_original_subdirectory(tmp_path, monkeypatch, winner):
    queue = _queue(tmp_path)
    work, repo, head = "github_issue:o/r#1", "o/r", "a" * 40
    original = tmp_path / "source" / "backend"
    original.mkdir(parents=True)
    workspace = dict(root=str(original.parent), head=head, repository=repo)
    command = ["uv", "run", "pytest"]
    args = dict(command=command, cwd=str(original), purpose=VERIFICATION, work_id=work)
    last = queue.submit(**args)
    queue._jobs[last.id] = replace(
        last, state=DONE, tested_workspace=dict(workspace, head="b" * 40)
    )
    monkeypatch.setattr(jobs_module, "_git", lambda *args, **kwargs: "")
    roots = []
    barrier = threading.Barrier(2)
    loop = asyncio.get_running_loop()

    def checkout(source, sha, prefix, *, unique):
        assert unique
        root = tmp_path / ".worktrees" / (prefix + str(threading.get_ident()))
        (root / "backend").mkdir(parents=True)
        roots.append(str(root))
        if barrier.wait(timeout=3) == 0 and winner == "author":
            loop.call_soon_threadsafe(author)
        barrier.wait(timeout=3)
        return str(root)

    def author():
        queue.submit(**args, submitted_workspace=workspace)

    removed = []
    monkeypatch.setattr(jobs_module, "_pinned_checkout", checkout)
    monkeypatch.setattr(jobs_module, "_remove_pinned_checkout", removed.append)
    await asyncio.gather(*(queue.rerun_verification(work, repo, head) for _ in range(2)))
    [active] = queue.waiting()
    assert queue.existing_verification(work, workspace, str(original), command)["id"] == active.id
    assert Path(active.cwd).name == "backend"
    assert (active.cwd == str(original)) == (winner == "author")
    assert set(removed) == set(roots) - {str(Path(active.cwd).parent)}


async def test_conditional_verification_at_submission(tmp_path, monkeypatch):
    from agentdeck import runtime

    app = _runtime_app(tmp_path)
    queue = app.state.jobs
    work = "github_issue:o/r#1"
    workspace = {"head": "a" * 40, "repository": "o/r", "root": str(tmp_path)}
    monkeypatch.setattr(runtime, "checkout_at", lambda cwd: dict(workspace))
    body = dict(command=["true"], cwd=str(tmp_path), work_id=work, purpose=VERIFICATION)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:

        async def submit(**change):
            response = await client.post("/jobs/if-needed", json={**body, **change})
            assert response.status_code == 200, response.text
            return response.json()

        plain = await client.post("/jobs", json={**body, "purpose": ""})
        first, second = await asyncio.gather(submit(), submit())
        assert first["id"] == second["id"] != plain.json()["id"]
        assert {first.get("reused"), second.get("reused")} == {None, "queued"}
        assert (await submit(work_id="github_issue:o/r#2"))["id"] != first["id"]
        # A final review's report no longer asks for a fresh job: final review was removed
        # for the Work rewrite (#5829), so the queued one is named again.
        add_review_event(
            app.state.budget_db,
            "o/r#8",
            workspace["head"],
            "final_review",
            "report",
            time.time(),
            dict(work=work, after=time.time()),
        )
        assert (await submit())["id"] == first["id"]
        assert (await submit(command=["true", "other"]))["id"] != first["id"]
        (tmp_path / "sub").mkdir()
        assert (await submit(cwd=str(tmp_path / "sub")))["id"] != first["id"]
        workspace["head"] = "b" * 40
        changed = await submit()
        assert changed["id"] != first["id"]
        await queue.cancel(changed["id"])
        retry = await submit()
        assert retry["id"] != changed["id"]
        explicit = await client.post("/jobs", json=body)
        assert explicit.json()["id"] != retry["id"]
        assert (
            await client.post("/jobs/if-needed", json={**body, "purpose": ""})
        ).status_code == 422
        path = queue._evidence.path(work)
        path.parent.mkdir(exist_ok=True)
        path.write_text("{")
        assert (await client.post("/jobs/if-needed", json=body)).status_code == 422
    app.state.budget_db.close()


async def test_conditional_submission_respects_the_newest_valid_result_across_suites(
    tmp_path, monkeypatch
):
    from agentdeck import runtime

    app = _runtime_app(tmp_path)
    queue = app.state.jobs
    work = "github_issue:o/r#1"
    workspace = {"head": HEAD, "repository": "o/r", "root": str(tmp_path)}
    monkeypatch.setattr(runtime, "checkout_at", lambda cwd: dict(workspace))
    clean = {**_CLEAN, **workspace}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:

        async def submit(suite):
            response = await client.post(
                "/jobs/if-needed",
                json=dict(
                    command=["true", suite], cwd=str(tmp_path), work_id=work, purpose=VERIFICATION
                ),
            )
            assert response.status_code == 200, response.text
            return response.json()["id"]

        first = await submit("a")
        queue._jobs[first] = replace(
            queue.get(first),
            state=RUNNING,
            tested_workspace=dict(clean, head="", unprovable=["head"]),
        )
        queue._finalizing[first] = asyncio.current_task()
        green = await submit("a")
        assert green != first
        for suite, state, result in [
            (green, DONE, "success"),
            (await submit("b"), FAILED, "failure"),
        ]:
            queue._jobs[suite] = replace(
                queue.get(suite),
                state=state,
                result_class=result,
                tested_workspace=clean,
                verified_workspace=clean,
                tested_workspaces={"o/r": clean},
                verified_workspaces={"o/r": clean},
            )
        retry = await submit("a")
        assert retry not in {first, green}
        assert await submit("a") == retry
    app.state.budget_db.close()


async def test_a_works_verification_is_refused_where_the_repositorys_own_ci_proves_it(
    tmp_path, monkeypatch
):
    """#5256: the deck merges a ``github_checks`` repository on its checks alone, so a Work's
    verification job there is a suite nobody reads. Refused with what to do instead; a plain
    job, a poller Run's job, a repository that needs a job and its checks, a job-proven one,
    a lighter-review one and an unread manifest are all still queued. Read from a real
    manifest, as the runtime reads it."""
    import agentdeck.poller_ops as poller_ops
    import agentdeck.runtime as runtime_module
    from agentdeck.jobs import CI_PROVES_REFUSAL

    where = {"repository": "o/ci"}
    monkeypatch.setattr(
        runtime_module, "checkout_at", lambda cwd: {"head": "h", "repository": where["repository"]}
    )
    app = _runtime_app(tmp_path)
    repo = '[[repos]]\nid = "{}"\nholds_code = true\nverification = "{}"\n{}'
    (tmp_path / "poller" / "instances" / "o" / "poller.toml").write_text(
        'contract = 1\n[board]\norg = "o"\nproject_number = 1\n'
        + repo.format("ci", "github_checks", "")
        + repo.format("both", "agentdeck_job", "github_checks_required = true\n")
        + repo.format("job", "agentdeck_job", "")
        + repo.format("light", "github_checks", 'light_review = "guarded.json"\n')
    )
    # #5258: a Work in another project. Each repository is proven by its own project's
    # rule, as the release now reads it too; one two projects declare differently ("both")
    # needs a verification job (#5258 review).
    (tmp_path / "poller" / "instances" / "t").mkdir()
    (tmp_path / "poller" / "instances" / "t" / "poller.toml").write_text(
        'contract = 1\n[board]\norg = "o"\nproject_number = 2\n'
        + repo.format("tasks", "review_only", "")
        + repo.format("both", "github_checks", "")
    )
    body = {"command": ["true"], "cwd": str(tmp_path), "session_key": None, "label": "a"}
    proof = {**body, "purpose": VERIFICATION, "work_id": "github_issue:o/ci#1"}
    queued = []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        refused = await client.post("/jobs", json=proof)
        tasks = {**proof, "work_id": "github_issue:o/tasks#2"}
        foreign = await client.post("/jobs", json=tasks)
        where["repository"] = "o/tasks"
        review = await client.post("/jobs/if-needed", json=tasks)
        assert review.status_code == 422 and "Review alone" in review.text
        where["repository"] = "o/both"
        own = await client.post("/jobs", json=tasks)
        where["repository"] = "o/ci"
        queued.append(await client.post("/jobs", json=body))
        queued.append(await client.post("/jobs", json={**proof, "run_id": "run-1"}))
        for name in ("o/both", "o/job", "o/light", "o/unlisted"):
            where["repository"] = name
            queued.append(await client.post("/jobs", json=proof))
        where["repository"] = "o/ci"

        def unread(root):
            raise OSError("no manifest")

        monkeypatch.setattr(poller_ops, "release_policies", unread)
        queued.append(await client.post("/jobs", json=proof))

    assert refused.status_code == 422
    assert refused.json()["detail"] == CI_PROVES_REFUSAL.format(repository="o/ci")
    assert foreign.status_code == 422 and own.status_code == 200
    assert [reply.status_code for reply in queued] == [200] * 7
    assert len(app.state.jobs.list()) == 8
    app.state.budget_db.close()


async def test_the_runtime_publishes_who_holds_each_heavy_slot(tmp_path, monkeypatch):
    """The queue read the panel already makes also carries the slot holders,
    so naming them costs no second socket round trip (#1391).

    The pool is redirected under ``tmp_path``: taking the host's real heavy slot
    here would both fight the live queue and fail outright under the conftest
    backstop, which already holds it for this very process.
    """
    monkeypatch.setenv(SLOT_DIR_ENV, str(tmp_path))
    app = _runtime_app(tmp_path)
    slots = app.state.jobs.heavy_slots()
    held = try_take_slot(slots)
    assert held is not None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://runtime"
        ) as client:
            listed = await client.get("/jobs")
    finally:
        os.close(held)

    described = listed.json()["heavy_slots"]
    # This test process took the slot, and nothing in the runtime holds it, so
    # it is exactly the "somebody else" case the panel could not explain.
    assert described[0]["kind"] == "process"
    assert described[0]["pid"] == os.getpid()
    app.state.budget_db.close()


async def test_a_slot_the_queue_holds_is_reported_as_its_job_not_as_the_runtime(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(SLOT_DIR_ENV, str(tmp_path))
    app = _runtime_app(tmp_path)
    queue = app.state.jobs
    fd = try_take_slot(queue.heavy_slots())
    assert fd is not None
    try:
        # Stand in for a running job: the queue holds this lock in the runtime's
        # own process, which is what makes /proc alone insufficient.
        queue._running["job1"] = _Running(
            task=asyncio.get_running_loop().create_future(),
            slot_inode=os.fstat(fd).st_ino,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://runtime"
        ) as client:
            listed = await client.get("/jobs")
    finally:
        queue._running.pop("job1", None)
        os.close(fd)

    described = listed.json()["heavy_slots"]
    assert described[0]["kind"] == "job"
    assert described[0]["job"] == "job1"
    app.state.budget_db.close()


async def test_the_runtime_lists_one_works_rows_when_asked(tmp_path):
    """``/jobs?work_id=`` is what one Work's page reads (#2837): its own jobs, case-folded,
    and every unfinished one, never another Work's finished history or the slot holders."""
    app = _runtime_app(tmp_path)
    work = "github_issue:eerovil/agentdeck#7"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        ids = {}
        for name, work_id in (("mine", work.upper()), ("other", "github_issue:eerovil/agentdeck#8"),
                              ("waiting", "")):
            submitted = await client.post("/jobs", json={
                "command": ["true"], "cwd": str(tmp_path), "session_key": None,
                "purpose": "verification" if work_id else "", "work_id": work_id,
                "run_id": "gen-1" if work_id else "",
            })
            assert submitted.status_code == 200, submitted.text
            ids[name] = submitted.json()["id"]
        for name in ("mine", "other"):
            assert (await client.post(f"/jobs/{ids[name]}/cancel")).status_code == 200
        everything = (await client.get("/jobs")).json()
        scoped = (await client.get("/jobs", params={"work_id": work})).json()
        for path in ("/jobs", "/job-evidence"):
            params = {"work_id": work}
            plain = (await client.get(path, params=params)).json()
            strict = (await client.get(path, params={**params, "strict": "true"})).json()
            assert "strict_proof" not in plain
            assert strict.pop("strict_proof") is True
            assert strict == plain
        # Many Works in one read (#6283): the cancelled job's row and its mark, then nothing.
        many = (await client.post("/job-evidence", json={"marks": {work: ""}})).json()["changed"]
        assert many[work]["rows"] == (
            await client.get("/job-evidence", params={"work_id": work})
        ).json()["evidence"]
        again = await client.post("/job-evidence", json={"marks": {work: many[work]["mark"]}})
        assert again.json() == {"changed": {}}
        for params in ({"active": "true", "work_id": work}, {}):
            partial = await client.get("/jobs", params={**params, "strict": "true"})
            assert "strict_proof" not in partial.json()

    assert {job["id"] for job in everything["jobs"]} == set(ids.values())
    assert "heavy_slots" in everything
    assert {job["id"] for job in scoped["jobs"]} == {ids["mine"], ids["waiting"]}
    assert "heavy_slots" not in scoped
    app.state.budget_db.close()


def test_rows_for_work_keeps_what_one_works_page_reads():
    from agentdeck.jobs import rows_for_work

    work = "github_issue:eerovil/agentdeck#7"
    rows = [
        {"id": "mine", "state": "done", "work_id": " GITHUB_ISSUE:eerovil/agentdeck#7 "},
        {"id": "follow-up", "state": "failed", "work_id": work, "follows": "mine"},
        {"id": "other", "state": "done", "work_id": "github_issue:eerovil/agentdeck#70"},
        {"id": "other-repo", "state": "done", "work_id": "github_issue:someone/agentdeck#7"},
        {"id": "plain", "state": "cancelled"},
        {"id": "run-only", "state": "interrupted", "run_id": "gen-1"},
        {"id": "queued", "state": "queued", "work_id": "github_issue:eerovil/agentdeck#8"},
        {"id": "running", "state": "running"},
    ]
    kept = [row["id"] for row in rows_for_work(rows, work)]
    assert kept == ["mine", "follow-up", "run-only", "queued", "running"]
    assert rows_for_work(rows, "") == [rows[5], rows[6], rows[7]]


def test_work_rows_give_each_work_what_rows_for_work_gives_it():
    """#2841: the front page slices the queue per Work from one walk of it."""
    from agentdeck.jobs import WorkRows, rows_for_work

    rows = [
        {"id": "mine", "state": "done", "work_id": " GITHUB_ISSUE:eerovil/agentdeck#7 "},
        {"id": "queued", "state": "queued", "work_id": "github_issue:eerovil/agentdeck#8"},
        {"id": "follow-up", "state": "failed", "work_id": "github_issue:eerovil/agentdeck#7"},
        {"id": "other", "state": "done", "work_id": "github_issue:eerovil/agentdeck#70"},
        {"id": "blank", "state": "done", "work_id": "  "},
        {"id": "plain", "state": "cancelled"},
        {"id": "run-only", "state": "interrupted", "run_id": "gen-1"},
        {"id": "running", "state": "running", "work_id": "github_issue:eerovil/agentdeck#7"},
    ]
    sliced = WorkRows(rows)
    for work_id in (
        "github_issue:eerovil/agentdeck#7",
        "GitHub_Issue:eerovil/agentdeck#7 ",
        "github_issue:eerovil/agentdeck#70",
        "github_issue:eerovil/agentdeck#8",
        "github_issue:nobody/else#1",
        "",
        "  ",
    ):
        assert sliced.for_work(work_id) == rows_for_work(rows, work_id), work_id


async def test_a_disabled_queue_answers_404_rather_than_silently_accepting(tmp_path):
    app = create_runtime_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "runtime-off.db")),
            jobs=JobsConfig(enabled=False, state_dir=str(tmp_path / "jobs")),
            accounts=[],
        )
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        response = await client.post(
            "/jobs", json={"command": ["true"], "cwd": str(tmp_path), "session_key": None}
        )

    assert response.status_code == 404
    app.state.budget_db.close()


# ---- the slot pool itself --------------------------------------------------


def test_the_heavy_slots_follow_the_cores_and_split_them():
    # Two oversubscribed the four-core host badly enough to be worth pinning
    # the narrowed value rather than only comparing against itself (#1304); the
    # low-priority slice lets a host of ten threads or more run one per three (#3614, #4862).
    assert [default_heavy_slots(cores) for cores in (4, 8, 10, 12, 16)] == [1, 1, 3, 4, 5]
    assert local_suite_workers(cores=12, slots=2) == 6
    assert local_suite_workers(cores=8, slots=1) == 8
    # Every slot's suite together fits the cores, on a wide pool and an overridden small one.
    assert local_suite_workers(cores=16, slots=5) == 3
    assert local_suite_workers(cores=8, slots=2) == 4
    gib = 1024**3
    assert jobs_module.jobs_slice_properties(39 * gib) == [
        "IOWeight=20", f"MemoryHigh={27 * gib}", f"MemoryMax={31 * gib}"
    ]
    # A small host keeps half and three quarters rather than nothing.
    assert jobs_module.jobs_slice_properties(8 * gib)[1:] == [
        f"MemoryHigh={4 * gib}", f"MemoryMax={6 * gib}"
    ]
    assert f"--slice={jobs_module.JOBS_SLICE}" in jobs_module._scope_prefix("abc")


def test_the_heavy_slot_count_defaults_and_takes_an_override(monkeypatch):
    DEFAULT_HEAVY_SLOTS = default_heavy_slots()
    monkeypatch.delenv(HEAVY_SLOT_ENV, raising=False)
    assert heavy_slot_count() == DEFAULT_HEAVY_SLOTS

    monkeypatch.setenv(HEAVY_SLOT_ENV, "5")
    assert heavy_slot_count() == 5

    # A misspelled override falls back rather than refusing to start: this is
    # read from a systemd service and from a pytest hook alike.
    monkeypatch.setenv(HEAVY_SLOT_ENV, "not-a-number")
    assert heavy_slot_count() == DEFAULT_HEAVY_SLOTS
    monkeypatch.setenv(HEAVY_SLOT_ENV, "0")
    assert heavy_slot_count() == DEFAULT_HEAVY_SLOTS


def test_the_kube_pool_is_wider_than_the_local_one_and_separate_from_it(monkeypatch):
    """Remote work is capped by what the cluster can take, not by this host."""
    monkeypatch.delenv(KUBE_SLOT_ENV, raising=False)
    assert kube_slot_count() == DEFAULT_KUBE_SLOTS
    assert DEFAULT_KUBE_SLOTS > default_heavy_slots(8)

    monkeypatch.setenv(KUBE_SLOT_ENV, "2")
    monkeypatch.setenv(HEAVY_SLOT_ENV, "7")
    assert kube_slot_count() == 2
    assert heavy_slot_count() == 7

    monkeypatch.setenv(KUBE_SLOT_ENV, "nonsense")
    assert kube_slot_count() == DEFAULT_KUBE_SLOTS


def test_the_mac_pool_is_sized_for_one_node_and_counted_apart(monkeypatch):
    """Its own pool, because it is its own cluster (#1597).

    Narrower than the dev cluster's: eight cores and 24 GB on one node against
    a pod asking for three cores and 6 GB each.
    """
    monkeypatch.delenv(MAC_SLOT_ENV, raising=False)
    monkeypatch.delenv(KUBE_SLOT_ENV, raising=False)
    assert mac_slot_count() == DEFAULT_MAC_SLOTS
    assert DEFAULT_MAC_SLOTS < DEFAULT_KUBE_SLOTS

    monkeypatch.setenv(MAC_SLOT_ENV, "1")
    assert mac_slot_count() == 1
    assert kube_slot_count() == DEFAULT_KUBE_SLOTS

    monkeypatch.setenv(MAC_SLOT_ENV, "nonsense")
    assert mac_slot_count() == DEFAULT_MAC_SLOTS


def test_the_two_remote_pools_are_different_files(tmp_path, monkeypatch):
    """Sharing a slot file would make one cluster's queue block the other."""
    monkeypatch.setenv(SLOT_DIR_ENV, str(tmp_path))
    assert set(mac_slot_paths()).isdisjoint(kube_slot_paths())


def test_a_pool_hands_out_exactly_its_slots(tmp_path):
    paths = slot_paths("test", 2, tmp_path)
    with hold_slot(paths, timeout=0.1) as first, hold_slot(paths, timeout=0.1) as second:
        assert first and second
        with hold_slot(paths, timeout=0.1) as third:
            # Timing out yields False and runs uncapped rather than hanging.
            assert third is False
    assert try_take_slot(paths) is not None


def test_the_held_marker_is_what_stops_a_nested_run_from_queueing(monkeypatch):
    monkeypatch.delenv(HEAVY_SLOT_HELD_ENV, raising=False)
    assert heavy_slot_is_held() is False

    monkeypatch.setenv(HEAVY_SLOT_HELD_ENV, "1")
    assert heavy_slot_is_held() is True


# ---- the pytest backstop ---------------------------------------------------


class _FakeConfig:
    """Stands in for a pytest Config; `workerinput` marks an xdist worker."""

    def __init__(self, *, worker: bool = False) -> None:
        if worker:
            self.workerinput = {}


def test_the_backstop_skips_xdist_workers_and_anything_already_holding_a_slot(monkeypatch):
    """Only the branches that take no slot are exercised on purpose.

    This test runs *inside* a run that already holds the real slot, and calling
    the acquiring path would overwrite the module global that releases it.
    """
    before = harness._heavy_slot_fd

    monkeypatch.delenv(HEAVY_SLOT_HELD_ENV, raising=False)
    harness._hold_heavy_slot(_FakeConfig(worker=True))
    assert harness._heavy_slot_fd is before

    monkeypatch.setenv(HEAVY_SLOT_HELD_ENV, "1")
    harness._hold_heavy_slot(_FakeConfig())
    assert harness._heavy_slot_fd is before


# ---- per-test timings beside the log (#2297) --------------------------------


async def test_a_job_tells_its_suite_where_to_record_test_timings(tmp_path):
    worktree = _fake_worktree(tmp_path)
    (worktree / "scripts" / "kube_pytest.sh").write_text(
        '#!/bin/bash\necho "$AGENTDECK_TEST_TIMINGS"\n', encoding="utf-8"
    )
    queue = _queue(tmp_path)
    await queue.start()

    final = await _settle(
        queue, queue.submit(command=["pytest"], cwd=str(worktree), lane=DESKTOP).id
    )
    await queue.stop()

    assert Path(final.log_path).read_text().strip() == str(
        Path(final.log_path).with_name(f"{final.id}.tests.jsonl")
    )


async def test_a_local_job_waits_for_the_scratch_folder_or_moves_to_a_pod(tmp_path, monkeypatch):
    """Short of the other disk, a run never falls back to the deck's own one (#4143)."""
    root = tmp_path / "ssd"
    monkeypatch.setenv("TMPDIR", "/var/tmp")
    monkeypatch.setenv(JOB_SCRATCH_ENV, str(root))
    monkeypatch.setattr(job_scratch, "_disk_of", lambda path: path)
    # A test pod's /tmp is 2 GB, under the real limit, so the folder would stay short.
    monkeypatch.setattr(job_scratch, "JOB_SCRATCH_MIN_FREE_BYTES", 0)
    monkeypatch.setenv(jobs_module.LOCAL_FIRST_MIN_CORES_ENV, "10")
    monkeypatch.setattr(jobs_module, "usable_cores", lambda: 12)
    worktree = _fake_worktree(tmp_path)
    _profile_runner(worktree, "true\n")
    queue = _queue(tmp_path)
    await queue.start()

    held = queue.submit(command=["bash", "-c", "echo $TMPDIR"], cwd=str(worktree))
    await _wait_for(lambda: queue.scratch_waiting == 1, what="the folder check")
    assert queue.get(held.id).state == QUEUED and not root.exists(), "never made here"

    moved = queue.submit(
        command=["uv", "run", "pytest"], cwd=str(worktree), lane_defaulted=True
    )
    assert (await _settle(queue, moved.id)).lane != LOCAL

    root.mkdir()
    final = await _settle(queue, held.id)
    assert Path(final.log_path).read_text().strip() == str(root)
    await _wait_for(lambda: queue.scratch_waiting == 0, what="nothing left waiting")

    # #5148: the settings file moves the next job, read at its start, with no restart.
    deck_disk = tmp_path / "var-tmp" / "adjs"
    monkeypatch.setattr(job_scratch, "DECK_DISK_SCRATCH", str(deck_disk))
    # Everything but the scratch disk sits on the deck's one.
    monkeypatch.setattr(
        job_scratch, "_disk_of", lambda path: path if path.startswith(str(root)) else "/dev/deck"
    )
    settings = tmp_path / "job-scratch.toml"
    monkeypatch.setenv(job_scratch.SETTINGS_ENV, str(settings))
    settings.write_text('place = "deck-disk"\n')
    moved_here = await _settle(
        queue, queue.submit(command=["bash", "-c", "echo $TMPDIR"], cwd=str(worktree)).id
    )
    assert Path(moved_here.log_path).read_text().strip() == str(deck_disk)
    # A setting it cannot read holds local jobs rather than guess a folder.
    settings.write_text('place = "ram"\n')
    stuck = queue.submit(command=["bash", "-c", "echo $TMPDIR"], cwd=str(worktree))
    await _wait_for(lambda: queue.scratch_waiting == 1, what="the bad setting")
    assert queue.get(stuck.id).state == QUEUED
    settings.write_text('place = "default"\n')
    back = await _settle(queue, stuck.id)
    assert Path(back.log_path).read_text().strip() == str(root)

    # A job keeps the folder it was admitted with, though the file changes before it runs.
    entered, release = threading.Event(), threading.Event()
    snapshots = jobs_module._snapshots

    def held_once(job):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return snapshots(job)

    monkeypatch.setattr(jobs_module, "_snapshots", held_once)
    settings.write_text('place = "deck-disk"\n')
    admitted = queue.submit(command=["bash", "-c", "echo $TMPDIR"], cwd=str(worktree))
    await _wait_for(entered.is_set, what="the job admitted, not yet started")
    settings.write_text('place = "default" \n')
    after = queue.submit(command=["bash", "-c", "echo $TMPDIR"], cwd=str(worktree))
    release.set()
    assert Path((await _settle(queue, admitted.id)).log_path).read_text().strip() == str(
        deck_disk
    )
    assert Path((await _settle(queue, after.id)).log_path).read_text().strip() == str(root)
    await queue.stop()


def test_a_job_on_a_remote_lane_keeps_its_temp_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", "/var/tmp")
    monkeypatch.setenv(JOB_SCRATCH_ENV, "/ssd")
    job = SimpleNamespace(id="j", lane="kube", log_path=tmp_path / "j.log", quarantined=())

    assert jobs_module._child_env(job, "/ssd")["TMPDIR"] == "/var/tmp"
    assert JOB_SCRATCH_ENV not in jobs_module._child_env(job, "/ssd")
    monkeypatch.setenv("AGENTDECK_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("AGENTDECK_PUBLIC_URL", "https://live.example")
    assert "AGENTDECK_PUBLIC_URL" not in jobs_module._child_env(job)
    assert "AGENTDECK_URL" not in jobs_module._child_env(job), "a suite never reaches the deck"


@pytest.mark.parametrize("lane", [LOCAL, "kube"])
def test_a_job_reaches_github_as_its_chat_would_and_never_prompts(tmp_path, monkeypatch, lane):
    """#4274: a queued `git ls-remote` opened the desktop's askpass box and died at its
    own `timeout 30` with a bare exit 124, because the job kept the runtime's environment."""
    shim = tmp_path / "gh-shim"
    monkeypatch.setenv("AGENTDECK_GH_SHIM_DIR", str(shim))
    monkeypatch.setenv("SSH_ASKPASS", "/usr/bin/ksshaskpass")
    monkeypatch.setenv("GIT_ASKPASS", "/usr/bin/ksshaskpass")
    monkeypatch.setenv("GH_TOKEN", "leaked")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "kept")
    job = SimpleNamespace(id="j", lane=lane, log_path=tmp_path / "j.log", quarantined=())

    env = jobs_module._child_env(job)

    assert not {"SSH_ASKPASS", "GIT_ASKPASS", "GH_TOKEN"} & set(env)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["PATH"].split(os.pathsep)[0] == str(shim)
    entries = [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    ]
    assert entries[0] == ("user.name", "kept"), "the runtime's own entries are appended to"
    assert ("credential.interactive", "false") in entries
    helpers = [value for key, value in entries if key == "credential.https://github.com.helper"]
    assert helpers[0] == "" and "agentdeck.git_credential" in helpers[-1]


def _failed_verification_row(tmp_path):
    empty = hashlib.sha256(b"").hexdigest()
    workspace = dict(
        repository="o/r",
        branch="topic",
        head="b" * 40,
        root=str(tmp_path),
        staged_sha256=empty,
        tracked_diff_sha256=empty,
        untracked_sha256=empty,
    )
    return _row(
        state=FAILED,
        purpose=VERIFICATION,
        work_id="github_issue:o/r#1",
        finished_at=time.time(),
        exit_code=1,
        tested_workspace=workspace,
        verified_workspace=workspace,
        failures=["test_example.py::test_red"],
        log_path=str(tmp_path / "failure.log"),
    )


async def test_runtime_keeps_one_failed_delivery_with_a_review_pointer(tmp_path, monkeypatch):
    from agentdeck.github_cache import GitHubMetadata, GitHubMetadataCache
    from agentdeck.models import PullRequestRef

    cache = GitHubMetadataCache(tmp_path / "github.sqlite3")
    monkeypatch.setattr("agentdeck.runtime.GitHubMetadataCache", lambda: cache)
    row = _failed_verification_row(tmp_path)
    head = row["tested_workspace"]["head"]
    work = row["work_id"]
    _write_jobs(tmp_path, [row])
    app = _runtime_app(tmp_path)
    db = app.state.budget_db
    db.ensure_session_chats([row["session_key"]])
    db.record_session_pull_request(row["session_key"], PullRequestRef("o/r", 2, work))
    add_review_event(db, "o/r#2", head, "asked", "ask", 1)
    add_review_event(db, "o/r#2", head, "findings", "found", 2, {"text": "detail"})
    cache.offer(
        "pr-ref:v1:o/r:2",
        GitHubMetadata(dict(state="OPEN", headRefName="topic", headRefOid=head)),
    )
    capture = AsyncMock(return_value=DeliverResult(True, "queued", session_id="sid"))
    app.state.restart_nudges.deliver_to_session = capture
    await app.state.jobs.start()
    await app.state.jobs.stop()
    capture.assert_awaited_once()
    assert capture.await_args.kwargs["delivery_id"] == "job-finished:job-1"
    sent = capture.await_args.kwargs["message"]
    assert sent.startswith(job_message(Job.from_dict(row)))
    assert sent.count("pending review findings for o/r#2") == 1
    db.close()
