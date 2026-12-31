"""The deck's long-lived helper beside the restartable web part: the job queue, the heavy-command
slots, the Work workspace claims, temporary secrets and command artifacts.

It joins no agent. What it has to say to a chat goes through the core's door.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import runtime_feed
from . import work_workspace_claims as work_claims
from .command_artifacts import ArtifactError, ArtifactStore
from .config import AppConfig
from .core.door import Door, Refused
from .core.records import NOT_SENT, busy_in
from .db import Db, open_db
from .flaky_quarantine import FILENAME as QUARANTINE_FILENAME
from .flaky_quarantine import Quarantine
from .host_slots import MemoryGate, describe_heavy_slots, heavy_slot_paths
from .jobs import CI_PROVES_REFUSAL as JOB_CI_PROVES_REFUSAL
from .jobs import LOCAL as JOB_LANE_LOCAL
from .jobs import QUEUED as JOB_QUEUED
from .jobs import RUNNING as JOB_RUNNING
from .jobs import VERIFICATION as JOB_VERIFICATION
from .jobs import (
    Job,
    JobError,
    JobQueue,
    NotifyOutcome,
    checkout_at,
    configure_jobs_slice,
    rows_for_work,
)
from .poller_engine.verification import proven_commit
from .saving import SaveError
from .session_secrets import SessionSecretStore
from .slot_leases import LeaseError, SlotLeases
from .stray_db import merge_stray_db
from .work_controller.store import WorkStore

log = logging.getLogger(__name__)

ARTIFACT_CLEANUP_INTERVAL_S = 3600.0
# How often a Work workspace whose release is still pending (a live worker, a dirty
# tree) is tried again (#2149). Nothing is lost by waiting; a person can see it pending.
WORK_WORKSPACE_RELEASE_RETRY_S = 900.0


class ActionRequest(BaseModel):
    client_action_id: str | None = None


class SessionSecretRequest(ActionRequest):
    one_shot: bool = False
    session_key: str
    name: str
    value: str = Field(repr=False)


class SessionSecretClaimRequest(BaseModel):
    ticket: str


class VerificationRerunRequest(BaseModel):
    """Which Work's verification to run again, and at which head (#4253)."""

    work_id: str
    repository: str
    head: str
    branch: str = ""
    #: Run this instead of the last verification's command: only ``["bin/test.sh"]``, the
    #: green run a light pull request merges on (#4399), or the command the manifest names as
    #: the repository's ``test_command`` (#5068).
    command: list[str] | None = None


class ChangedEvidenceRequest(BaseModel):
    # Work id -> the mark of the evidence the caller holds, empty for none.
    marks: dict[str, str]


class JobSubmitRequest(BaseModel):
    command: list[str]
    cwd: str
    # Where to run it: this host, or a dev-cluster pod (#1368). Defaulted rather
    # than required, because a CLI older than the lane still submits without it.
    lane: str = JOB_LANE_LOCAL
    # True when the CLI picked the lane because the submitter named none, which
    # is what lets the queue move the job to another lane (#2170).
    lane_defaulted: bool = False
    # The chat to tell when the job ends. Optional: a person at a terminal has
    # no chat, and `agentdeck job submit --wait` watches the job itself.
    session_key: str | None = None
    label: str = ""
    # An explicit verification job and the Work/Run it is evidence for (#2154).
    purpose: str = ""
    work_id: str = ""
    run_id: str = ""
    # Other checkouts a verification job also tests (#2148).
    workspaces: list[str] = Field(default_factory=list, max_length=16)
    # How long it may run (#3038): None lets the queue learn it from the project, 0 is no limit.
    max_minutes: int | None = Field(default=None, ge=0)
    # Whether the chat wants a progress message every few minutes (#4080).
    progress: bool = False
    # The lock file the command takes itself; the job gets no slot while it is held (#6287).
    lock: str = ""


class WorkWorkspaceReleaseRequest(BaseModel):
    work_id: str
    # The paths the caller would otherwise remove itself; omitted means every claim.
    paths: list[str] | None = None


class SlotLeaseRequest(BaseModel):
    """An ask for one of the host's heavy slots.

    Everything is optional: a caller that just wants a slot on the default terms
    posts an empty body. ``label`` is for the operator reading the deck, not for
    the pool — nothing branches on it.
    """

    label: str = ""
    # None means the pool's default; anything above its ceiling is clamped, not
    # refused, so a caller asking for too long still gets a working lease.
    ttl_s: float | None = None
    # How long to hold this request open waiting for a slot. Zero — the default
    # — answers immediately, which is what a caller with its own retry wants.
    wait_s: float = 0.0


class ArtifactSliceRequest(BaseModel):
    session_key: str = Field(default="", max_length=512)
    card: str = Field(default="", max_length=512)
    session_token: str = Field(default="", max_length=512, repr=False)
    slice_capability: str = Field(default="", max_length=512, repr=False)
    stream: str
    offset: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=64 * 1024, gt=0, le=1024 * 1024)


class ArtifactFullRequest(BaseModel):
    session_key: str = Field(min_length=1, max_length=512)
    card: str = Field(min_length=1, max_length=512)
    session_token: str = Field(min_length=16, max_length=512, repr=False)


def _tell_chat(door: Door, session_key: str, message: str, delivery_id: str) -> NotifyOutcome:
    """Leave a notice with the core, which hands it over once. Asked again with the same id it
    answers how the first one stands."""
    try:
        chat = door.chat_of_session(session_key)
        if chat is None:
            return NotifyOutcome(False, "no chat works in this session")
        fate = door.send(delivery_id, chat=chat, sender="deck", text=message)
    except (Refused, SaveError) as exc:
        return NotifyOutcome(False, str(exc))
    if fate.state == NOT_SENT:
        return NotifyOutcome(False, fate.reason)
    return NotifyOutcome(True, "")


def _wire_change_feed(
    *, jobs: JobQueue, slot_leases: SlotLeases, budget_db: Db
) -> runtime_feed.ChangeFeed:
    """Tell the change feed wherever the state the web reads can move (#2865).

    The job queue bumps directly, because it is told only on a real change; the rest is
    compared. Every control request also marks everything once it is answered (the
    middleware in ``create_runtime_app``), which covers what a request changes without
    passing any of these points.
    """
    feed = runtime_feed.ChangeFeed()

    # The queue bumps on its own saves; the slot holders shown beside it are compared,
    # since a lease is taken by a request and dropped by the reaper.
    jobs.on_change = lambda: feed.bump(runtime_feed.JOBS)
    slot_leases.on_change = lambda: feed.mark(runtime_feed.JOBS)
    feed.add_check(
        runtime_feed.ChangeCheck(
            runtime_feed.JOBS,
            lambda: ("heavy_slots",),
            lambda _key: describe_heavy_slots(
                jobs.heavy_slots(),
                jobs=jobs.held_slot_inodes(),
                leases=slot_leases.held_slot_inodes(),
            ),
        )
    )
    # Tokens tied by a program of an older version, which rings no bell (#2144).
    feed.add_check(
        runtime_feed.ChangeCheck(
            runtime_feed.RELATIONS,
            lambda: ("stamp",),
            lambda _key: budget_db.chats.ties(),
        )
    )
    return feed


def job_chat_leg(budget_db: Db, job: Job) -> str:
    """The leg of ``job``'s chat its notices go to (#4556).

    The job's own session, which was the chat's working leg when it was queued, unless the
    chat has grown a newer leg since: a chat continued on another session must hear of the
    job there, not in the leg it left behind. A leg added before the job is not taken, since
    a chat can be handed back to an earlier leg without a new one (#1501).
    """
    own = job.session_key or ""
    chat = budget_db.chats.chat_of(own) if own else None
    newest = chat.sessions[-1] if chat is not None else None
    if newest is None or newest.key == own or newest.added_at.timestamp() <= job.submitted_at:
        return own
    return newest.key


def chat_waits_on_proof(store: WorkStore, job: Job) -> bool:
    """Whether ``job``'s chat may still be waiting on this run to report Ready (#4556, #5953).

    The Work's latest Ready is the one record of its agent handing the work over (#5838): a
    pull request's draft flag is not, as the deck opens every Work pull request ready. A run
    whose commit no Ready names yet wakes its chat; one at the commit already reported Ready
    is news it need not act on.
    """
    head = proven_commit(job.to_dict())
    return not (head and store.handed_over(job.work_id, head))


def create_runtime_app(config: AppConfig) -> FastAPI:
    budget_db = open_db(
        config.history.db_path,
        config.history.usage_retention_days,
    )
    door = Door(Path(config.history.db_path).expanduser())
    session_secrets = SessionSecretStore()
    artifact_store = ArtifactStore(config.keyed_workers.state_path / "command-artifacts")
    # Claims and outcomes once landed under a literal ``~`` inside cwd (#2199). While that
    # file still holds state the real one lacks, neither store opens: running on the real
    # file alone would drop active claims and let conflicting ones be written.
    stray_state = merge_stray_db(config.history.db_path)
    # The Work workspace service (#2149): this process is the only writer of claims.
    try:
        if stray_state == "failed":
            raise RuntimeError("the stray control database has not been merged")
        work_workspaces: work_claims.WorkWorkspaceService | None = (
            work_claims.WorkWorkspaceService(work_claims.ClaimStore(config.history.db_path))
        )
    except Exception:  # noqa: BLE001 -- without it the routes answer 503, never guess
        log.exception("work workspace claims are unavailable")
        work_workspaces = None

    async def _clean_artifacts_forever() -> None:
        while True:
            await asyncio.sleep(ARTIFACT_CLEANUP_INTERVAL_S)
            try:
                artifact_store.cleanup()
            except Exception:  # noqa: BLE001 -- retention failure must not stop the runtime
                log.exception("command artifact cleanup failed")

    def _execution_active():
        """Whether an agent may still write in a Work's workspace, by path (#2149). Unreadable
        answers None, which defers the release rather than deleting under a worker."""

        def active(path: str) -> bool | None:
            if work_workspaces is None or work_workspaces.store.holding(path) is None:
                # No active claim names the path, so nothing proves it idle.
                return None
            try:
                return busy_in(door.saver, path)
            except SaveError:
                log.exception("who works in %s could not be read", path)
                return None

        return active

    async def _retry_work_workspace_releases_forever() -> None:
        while True:
            await asyncio.sleep(WORK_WORKSPACE_RELEASE_RETRY_S)
            if work_workspaces is None:
                continue
            try:
                outcomes = await asyncio.to_thread(
                    work_workspaces.release_pending, execution_active=_execution_active()
                )
                for item in outcomes:
                    if not item.released:
                        log.info("work workspace %s still held: %s", item.path, item.pending)
            except Exception:  # noqa: BLE001 -- a failed retry must not stop the runtime
                log.exception("work workspace release retry failed")

    async def _tell(job: Job, message: str, delivery_id: str) -> NotifyOutcome:
        """The id is the job's own, so a retry replays rather than telling the chat twice. The
        reason travels with the verdict: the queue decides by it how long to keep trying
        (#1610)."""
        target = job_chat_leg(budget_db, job)
        outcome = await asyncio.to_thread(_tell_chat, door, target, message, delivery_id)
        fate = "saved" if outcome.delivered else f"rejected:{outcome.reason}"
        log.info("jobs: told %s %s -> %s", target, delivery_id, fate)
        return outcome

    async def _tell_submitter(job: Job, message: str) -> NotifyOutcome:
        return await _tell(job, message, f"job-finished:{job.id}")

    async def _tell_progress(job: Job, message: str, number: int) -> NotifyOutcome:
        # One id per progress message (#3038).
        return await _tell(job, message, f"job-progress:{job.id}:{number}")

    def _keep_job_note(job: Job, note_id: str, text: str) -> bool:
        # A pending note for the job's chat (#4306), in the control database the web's send
        # paths read: under its chat's id, or its session key while no chat row names it.
        chat = budget_db.chat_for_session(job.session_key or "")
        chat_id = chat.chat_id if chat is not None else (job.session_key or "")
        return bool(chat_id) and budget_db.add_pending_event(note_id, chat_id, text)

    # The Work Controller's store, read for a Work's latest Ready (#5953).
    work_store = WorkStore(config.history.db_path)

    def _chat_waits_on_proof(job: Job) -> bool:
        return chat_waits_on_proof(work_store, job)

    def _ownership_label(repository: str) -> str:
        """The label that hands an issue in ``repository`` to a worker, from the manifests."""
        from .poller_ops import issue_label_targets

        for target in issue_label_targets(config.poller.root):
            if target.repository.lower() == repository.lower() and target.ownership_labels:
                return target.ownership_labels[0]
        return ""

    quarantine = Quarantine(
        Path(config.jobs.path) / QUARANTINE_FILENAME, labels=_ownership_label
    )
    # One for the queue and the leases alike: both start heavy work on this host (#3614).
    memory_gate = MemoryGate()
    jobs = JobQueue(
        state_dir=config.jobs.path,
        quarantine=quarantine,
        # The deck's starred Works (#3116), from the history DB the web writes them to.
        starred=budget_db.starred_works,
        checking_live=budget_db.works_checking_live,
        notify=_tell_submitter,
        notify_progress=_tell_progress,
        slot_paths=(
            heavy_slot_paths(config.jobs.slots) if config.jobs.slots else None
        ),
        # A restart takes running jobs back rather than cutting them off (#3248).
        survive_restart=True,
        # Local jobs run at low priority with a memory cap (#3614).
        configure_slice=configure_jobs_slice,
        memory_gate=memory_gate,
        # A green verification that proves its commit is a pending note (#4306).
        keep_note=_keep_job_note,
        # Not while its chat has no pull request marked ready yet: it waits on this (#4556).
        chat_waits=_chat_waits_on_proof,
    )

    # Not gated on config.jobs.enabled: the slot pool is the host's, and a
    # deck with the job queue turned off still shares its cores with whatever
    # else is running. Leases are opt-in by the caller either way.
    slot_leases = SlotLeases(
        slot_paths=(heavy_slot_paths(config.jobs.slots) if config.jobs.slots else None),
        # The queue's gate, so a lease and a suite cannot both spend the same free memory.
        memory_gate=memory_gate,
    )
    change_feed = _wire_change_feed(jobs=jobs, slot_leases=slot_leases, budget_db=budget_db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        artifact_store.cleanup()
        tasks = [
            asyncio.create_task(_clean_artifacts_forever(), name="command-artifact-cleanup"),
            asyncio.create_task(
                _retry_work_workspace_releases_forever(), name="work-workspace-release-retry"
            ),
        ]
        if config.jobs.enabled:
            await jobs.start()
            tasks.append(
                asyncio.create_task(quarantine.run_forever(), name="test-quarantine-sweep")
            )
        await slot_leases.start()
        # Before the first reader connects (#2865).
        change_feed.mark_all()
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            change_feed.close()
            await slot_leases.stop()
            await jobs.stop()
            budget_db.close()
            if work_workspaces is not None:
                work_workspaces.store.close()

    app = FastAPI(title="agentdeck-codex-runtime", lifespan=lifespan)
    app.state.change_feed = change_feed

    @app.middleware("http")
    async def mark_after_control(request, call_next):
        response = await call_next(request)
        # A control request can change what the web reads without passing any of the
        # points ``_wire_change_feed`` hooks (a lease); the checks compare, so marking
        # everything costs a comparison and no false bump.
        if request.method != "GET":
            change_feed.mark_all()
        return response

    @app.get(runtime_feed.CHANGES_PATH)
    async def changes(
        since: int | None = None, epoch: str | None = None, wait: float = 0.0
    ) -> dict[str, Any]:
        """Held until the change number moves past ``since`` (#2865); see ``runtime_feed``."""
        return await change_feed.wait(
            since, epoch, timeout=max(0.0, min(wait, runtime_feed.KEEPALIVE_S))
        )

    app.state.door = door
    app.state.command_artifacts = artifact_store
    app.state.budget_db = budget_db
    app.state.session_secrets = session_secrets
    app.state.jobs = jobs
    app.state.slot_leases = slot_leases
    app.state.work_workspaces = work_workspaces

    def _require_jobs() -> JobQueue:
        if not config.jobs.enabled:
            raise HTTPException(status_code=404, detail="the job queue is disabled")
        if jobs.unread:
            raise HTTPException(503, "Job queue unreadable. Restore jobs.json and reload.")
        return jobs

    def _verification_policy(repository: str):
        from .poller_ops import release_policies

        poller = getattr(config, "poller", None)
        if not repository or poller is None:
            return None
        try:
            return release_policies(poller.root).get(repository.lower())
        except Exception:
            log.warning("runtime: manifests unread for a job submission", exc_info=True)
            return None

    def _job_or_404(job_id: str) -> Job:
        found = _require_jobs().get(job_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"unknown job {job_id}")
        return found

    @app.post("/jobs")
    async def submit_job(body: JobSubmitRequest) -> dict[str, Any]:
        return await enqueue(body, conditional=False)

    @app.post("/jobs/if-needed")
    async def submit_if_needed(body: JobSubmitRequest) -> dict:
        if (
            body.purpose != JOB_VERIFICATION
            or not body.work_id.strip()
            or body.run_id
            or body.workspaces
            or not body.command
        ):
            raise HTTPException(422, "conditional submission needs one Work verification checkout")
        return await enqueue(body, conditional=True)

    async def enqueue(body: JobSubmitRequest, *, conditional: bool) -> dict:
        queue = _require_jobs()
        policy = None
        repository = ""
        script = False
        # Where a verification's checkout is now says which head it will test, before it
        # starts (#5186): a queued run of a new head already supersedes the old one's.
        submitted_workspace = (
            await asyncio.to_thread(checkout_at, body.cwd)
            if body.purpose == JOB_VERIFICATION
            else None
        )
        if submitted_workspace and body.work_id and not body.run_id:
            # A Work's job in a repository its own CI proves is evidence nothing reads
            # (#5256). A poller Run's job is its card's business, and an unread manifest
            # refuses nothing.
            repository = str(submitted_workspace.get("repository") or "")
            policy = await asyncio.to_thread(_verification_policy, repository)
            if policy and repository in policy.review_only:
                raise HTTPException(
                    422, "Review alone proves this repository. No verification job was queued."
                )
            if policy and repository in policy.github_checks and policy.light(repository) is None:
                raise HTTPException(
                    status_code=422, detail=JOB_CI_PROVES_REFUSAL.format(repository=repository)
                )
        try:
            if conditional:
                if policy and policy.light(repository) is not None:
                    script = tuple(body.command) in policy.light_commands(repository)
                existing = queue.existing_verification(
                    body.work_id, submitted_workspace or {}, body.cwd, body.command, script=script
                )
                if existing:
                    return existing
            job = queue.submit(
                command=body.command,
                cwd=body.cwd,
                lane=body.lane,
                lane_defaulted=body.lane_defaulted,
                session_key=body.session_key,
                label=body.label,
                purpose=body.purpose,
                work_id=body.work_id,
                run_id=body.run_id,
                workspaces=body.workspaces,
                max_minutes=body.max_minutes,
                progress=body.progress,
                lock=body.lock,
                submitted_workspace=submitted_workspace,
            )
        except JobError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return job.to_dict()

    @app.post("/jobs/rerun-verification")
    async def rerun_verification(body: VerificationRerunRequest) -> dict[str, Any]:
        """The deck runs a Work's last verification again at a new head (#4253).

        ``{"job": null}`` when there is nothing it can run again, so the caller tells the
        Work's chat to run it instead.
        """
        allowed: list[list[str]] = [["bin/test.sh"]]
        if body.command is not None and body.command not in allowed:
            # Read at request time (#5068): an HTTP body never names a command the manifest
            # does not, and a manifest that cannot be read allows only bin/test.sh.
            from .poller_ops import release_policies

            try:
                policy = release_policies(config.poller.root).get(body.repository.lower())
            except Exception:  # noqa: BLE001 - unread: only bin/test.sh is allowed
                log.warning("runtime: manifests unread for a rerun", exc_info=True)
                policy = None
            named = policy.test_command(body.repository) if policy is not None else ()
            if named:
                allowed.append(list(named))
            if body.command not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail="only bin/test.sh or the repository's test_command is run again",
                )
        try:
            job = await _require_jobs().rerun_verification(
                body.work_id,
                body.repository,
                body.head,
                command=body.command,
                allowed=allowed,
                branch=body.branch,
            )
        except JobError as exc:
            raise HTTPException(422, detail=str(exc)) from exc
        return {"job": job if isinstance(job, dict) else job.to_dict() if job is not None else None}

    @app.get("/jobs")
    async def list_jobs(
        work_id: str = "", active: bool = False, strict: bool = False
    ) -> dict[str, Any]:
        queue = _require_jobs()
        jobs = queue.list()
        if active:
            # The topbar pill asks only for what is running or waiting (#2864): the retained
            # finished rows were most of a 930 KB answer it read every two seconds.
            jobs = [job for job in jobs if job.state in (JOB_QUEUED, JOB_RUNNING)]
        rows = [queue.live_row(job) for job in jobs]
        # Each waiting job's place in line (#3116): reruns and a starred Work's jobs go ahead
        # of earlier submissions, so the submission time alone no longer gives the order.
        places = {job.id: index for index, job in enumerate(queue.waiting())}
        for row in rows:
            if row["id"] in places:
                row["place"] = places[row["id"]]
        if work_id:
            # One Work's page reads only its own rows: the whole queue is over a megabyte of
            # retained finished jobs, read on every open and every refresh (#2837).
            result = {"jobs": rows_for_work(rows, work_id)}
            if strict and not active:
                return {**result, "strict_proof": True}
            return result
        return {
            "jobs": rows,
            # Rides along with the queue read the panel already makes, so
            # naming the slot holder costs no extra socket round trip (#1391).
            "heavy_slots": describe_heavy_slots(
                queue.heavy_slots(),
                jobs=queue.held_slot_inodes(),
                leases=slot_leases.held_slot_inodes(),
            ),
            # How many local jobs wait for memory while slots are free (#3614).
            "memory_waiting": queue.memory_waiting,
            # And how many wait for their temp folder's disk (#4143).
            "scratch_waiting": queue.scratch_waiting,
        }

    @app.get("/job-evidence")
    async def job_evidence(work_id: str = "", strict: bool = False) -> dict[str, Any]:
        """Finished verification jobs' evidence, kept past the queue's retention (#2148)."""
        queue = _require_jobs()
        try:
            evidence = queue.evidence(work_id=work_id, strict=strict)
            if strict:
                return {"evidence": evidence, "strict_proof": True}
            return {"evidence": evidence}
        except (ValueError, OSError) as exc:
            raise HTTPException(503, "Verification evidence unreadable") from exc

    @app.post("/job-evidence")
    def changed_job_evidence(req: ChangedEvidenceRequest) -> JSONResponse:
        """Many Works' evidence in one read, only what changed since the caller's marks (#6283).

        In a worker thread, answer included: the first read after a web start is megabytes.
        """
        return JSONResponse({"changed": _require_jobs().changed_evidence(req.marks)})

    def _require_work_workspaces() -> work_claims.WorkWorkspaceService:
        if work_workspaces is None:
            raise HTTPException(status_code=503, detail="work workspace claims are unavailable")
        return work_workspaces

    @app.post(work_claims.ENSURE_PATH)
    async def ensure_work_workspace(body: dict[str, Any]) -> dict[str, Any]:
        """Resolve, reserve or adopt, and prepare one Work repository workspace (#2149)."""
        service = _require_work_workspaces()
        try:
            request = work_claims.EnsureRequest.from_json(body)
            result = await asyncio.to_thread(service.ensure, request)
        except work_claims.ClaimError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return result.as_json()

    @app.post(work_claims.RELEASE_PATH)
    async def release_work_workspace(body: WorkWorkspaceReleaseRequest) -> dict[str, Any]:
        """The Work is finished: release its claims, or the named ones (#2149)."""
        service = _require_work_workspaces()
        outcomes, unclaimed = await asyncio.to_thread(
            service.release, body.work_id, body.paths, execution_active=_execution_active()
        )
        return {
            "released": [item.as_json() for item in outcomes],
            "unclaimed": unclaimed,
        }

    @app.post(work_claims.RELEASE_IDLE_PATH)
    async def release_idle_work_workspace(body: WorkWorkspaceReleaseRequest) -> dict[str, Any]:
        """The Work's issue closed long ago: release its claims if none is in use (#4148)."""
        service = _require_work_workspaces()
        outcomes, kept = await asyncio.to_thread(
            service.release_idle, body.work_id, execution_active=_execution_active()
        )
        return {"released": [item.as_json() for item in outcomes], "kept": kept}

    @app.get(work_claims.CLAIMS_PATH)
    async def work_workspace_claims(work_id: str = "") -> dict[str, Any]:
        store = _require_work_workspaces().store
        claims = store.active(work_id) if work_id else store.active()
        return {"claims": [claim.as_json() for claim in claims]}

    @app.get("/jobs/{job_id}")
    async def read_job(job_id: str) -> dict[str, Any]:
        return _require_jobs().live_row(_job_or_404(job_id))

    @app.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, Any]:
        _job_or_404(job_id)
        cancelled = await _require_jobs().cancel(job_id)
        return cancelled.to_dict() if cancelled is not None else {}

    @app.post("/heavy-slots")
    async def acquire_heavy_slot(body: SlotLeaseRequest) -> dict[str, Any]:
        try:
            lease = await slot_leases.acquire(
                label=body.label, ttl_s=body.ttl_s, wait_s=body.wait_s
            )
        except LeaseError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if lease is None:
            # Not an error on the caller's part: every slot is busy. 503 so a
            # client's ordinary retry-on-unavailable does the right thing.
            detail = (
                "this host is short of memory; retry"
                if slot_leases.short_of_memory
                else "no heavy slot is free; retry"
            )
            raise HTTPException(status_code=503, detail=detail)
        return slot_leases.payload(lease)

    @app.get("/heavy-slots")
    async def list_heavy_slots() -> dict[str, Any]:
        return {"leases": slot_leases.payloads(), "slots": slot_leases.slot_count()}

    @app.post("/heavy-slots/{lease_id}/heartbeat")
    async def renew_heavy_slot(lease_id: str) -> dict[str, Any]:
        lease = slot_leases.heartbeat(lease_id)
        if lease is None:
            raise HTTPException(
                status_code=404,
                detail=f"lease {lease_id} is not held: it expired, was released, "
                "or the runtime restarted",
            )
        return slot_leases.payload(lease)

    @app.delete("/heavy-slots/{lease_id}")
    async def release_heavy_slot(lease_id: str) -> dict[str, Any]:
        return {"lease": lease_id, "released": slot_leases.release(lease_id)}

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/session-secrets")
    async def issue_session_secret(body: SessionSecretRequest) -> dict[str, str]:
        if not body.client_action_id:
            raise HTTPException(status_code=422, detail="client action id required")
        try:
            issued = session_secrets.register(
                one_shot=body.one_shot,
                session_key=body.session_key,
                action_id=body.client_action_id,
                name=body.name,
                value=body.value,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        return {"ticket": issued.ticket, "name": issued.name}

    @app.post("/session-secrets/claim")
    async def claim_session_secret(
        body: SessionSecretClaimRequest,
    ) -> dict[str, str]:
        claimed = session_secrets.claim(body.ticket)
        if claimed is None:
            raise HTTPException(status_code=404, detail="secret unavailable")
        return {"name": claimed.name, "value": claimed.value}

    @app.post("/session-secrets/revoke")
    async def revoke_session_secret(body: SessionSecretClaimRequest) -> dict[str, bool]:
        return {"revoked": session_secrets.discard(body.ticket)}

    @app.get("/activity")
    async def activity() -> dict[str, Any]:
        """What stopping this service would destroy, for the deploy and the idle web part. The
        agents are the runner's; jobs in their own scopes outlive a restart (#3248)."""
        on = config.jobs.enabled
        return {
            "cut_by_restart": jobs.running_jobs_a_restart_would_cut() if on else 0,
            "unfinished_jobs": sum(not job.is_final for job in jobs.list()) if on else 0,
        }

    @app.post("/command-artifacts/{artifact_id}/slice")
    async def command_artifact_slice(
        artifact_id: str, body: ArtifactSliceRequest
    ) -> dict[str, Any]:
        try:
            return artifact_store.read_slice(
                artifact_id,
                session_key=body.session_key,
                card=body.card,
                session_token=body.session_token,
                slice_capability=body.slice_capability,
                stream=body.stream,
                offset=body.offset,
                max_bytes=body.max_bytes,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ArtifactError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/command-artifacts/{artifact_id}/full")
    async def command_artifact_full(
        artifact_id: str, body: ArtifactFullRequest
    ) -> dict[str, Any]:
        try:
            return artifact_store.read_full(
                artifact_id,
                session_key=body.session_key,
                card=body.card,
                session_token=body.session_token,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ArtifactError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return app
