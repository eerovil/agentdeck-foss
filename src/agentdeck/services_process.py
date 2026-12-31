"""The services process, kept with no Work services (#4016, #5829).

``agentdeck services`` runs this as ``agentdeck-services.service``. It serves one Unix
socket (``services_link.services_socket_path``) with ``POST /call/<target>/<name>`` and
``GET /changes``, the held change feed the web follows (``runtime_feed.ChangeFeed``, kinds in
``services_link.KINDS``).

It used to build the Work router, the merge release and the backstop, and kept a copy of the
web's live chats for them. The rewrite removed them: every call now answers 404, and the
process keeps only its change feed, the jobs feed and the loop watchdog, for the Work
controller to build on.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import runtime_feed
from .agent_guide import first_message as work_first_message
from .config import AppConfig
from .db import open_db
from .loop_watchdog import EVENT_LOOP
from .services_link import KINDS, REVIEWS, WORK_INPUTS
from .state import REVIEWS_TOPIC, AppState
from .work_controller import first_message

log = logging.getLogger(__name__)


def create_services_app(
    config: AppConfig,
    *,
    watchdog: bool = True,
    config_file: Path | None = None,
) -> FastAPI:
    """The services process's app. ``config_file``, the file ``config`` was read from, is
    read again when saved so the Work Controller's settings apply without a restart
    (#5918)."""
    first_message.use(work_first_message.write)
    feed = runtime_feed.ChangeFeed()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = open_db(
            config.history.db_path,
            config.history.usage_retention_days,
        )
        state = AppState(db=db, budget_db=db)
        app.state.services = None
        app.state.state = state
        tasks = [asyncio.create_task(forward(state, feed), name="services-forward")]
        if watchdog:
            from . import loop_watchdog

            tasks.append(asyncio.create_task(loop_watchdog.watch(), name="loop-watchdog"))
        jobs = runtime_feed.RuntimeFeedClient()
        remove_jobs = jobs.add_listener(
            lambda kinds: state.bus.publish("jobs") if runtime_feed.JOBS in kinds else None
        )
        jobs_sub = jobs.subscribe(runtime_feed.JOBS)
        app.state.controller = controller_web = None
        stop = asyncio.Event()
        if config.work_controller.enabled:
            from .services_link import SCHEDULED
            from .work_controller import runner

            settings = runner.Settings(config, config_file)
            app.state.controller, controller_web = runner.build(
                config,
                settings=settings,
                notify=lambda: feed.bump(SCHEDULED),
                # What a Work's screens show moved: the web rebuilds its cards (#5826).
                shown=lambda: feed.bump(WORK_INPUTS),
            )
            tasks.append(
                asyncio.create_task(
                    runner.run(
                        app.state.controller,
                        config,
                        stop,
                        # A Work start's token bound: its page shows the start (#5880).
                        relations=jobs.subscribe(runtime_feed.RELATIONS),
                        # A Work's test job ended: its run settles at once (#5893).
                        jobs=jobs.subscribe(runtime_feed.JOBS),
                        settings=settings,
                    ),
                    name="work-controller",
                )
            )
            log.info("services: the Work Controller runs (#5822)")
        else:
            log.info("services: the Work Controller is off")
        if config.messages.socket:
            from . import work_drafts, work_threads
            from .services_link import MESSAGES, SCHEDULED

            socket, clients_of = config.messages.socket, config.messages.clients_of

            tasks.append(
                asyncio.create_task(
                    work_threads.follow(
                        socket,
                        db,
                        lambda: feed.bump(WORK_INPUTS, SCHEDULED),
                        lambda: work_drafts.tend(socket, db, clients_of),
                        lambda: feed.bump(MESSAGES),
                    ),
                    name="messages",
                )
            )
        filer = None
        if config.poller.file_issues:
            from .issue_filer import IssueFiler

            filer = IssueFiler(Path(config.poller.root).expanduser(), config.poller.interval_s)
            filer.start()
        try:
            yield
        finally:
            stop.set()
            if filer is not None:
                await asyncio.to_thread(filer.stop)
            jobs_sub.close()
            remove_jobs()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            feed.close()
            if config.work_controller.enabled:
                from .work_controller import runner

                await runner.close(app.state.controller, controller_web)
            db.close()

    async def forward(state: AppState, feed: runtime_feed.ChangeFeed) -> None:
        """This process's bus, told to the web as change-feed kinds."""
        from .web.work_view import WORK_INPUTS_TOPIC

        topics = {WORK_INPUTS_TOPIC: WORK_INPUTS, REVIEWS_TOPIC: REVIEWS}
        with state.bus.subscribe(*topics) as subscription:
            while True:
                topic, _data = await subscription.get()
                moved = {topics[topic]}
                while (more := subscription.get_nowait()) is not None:
                    moved.add(topics[more[0]])
                feed.bump(*sorted(moved))

    app = FastAPI(title="agentdeck-services", lifespan=lifespan, openapi_url=None)
    app.state.change_feed = feed

    @app.post("/call/{target}/{method}")
    async def call(target: str, method: str, request: Request) -> JSONResponse:
        # Only the Work Controller answers (#5822); the old router, release and backstop
        # were removed (#5829).
        controller = getattr(app.state, "controller", None)
        if target != "controller" or controller is None:
            message = f"unknown services call {target}.{method}"
            return JSONResponse({"error": {"type": "LookupError", "message": message}}, 404)
        from .work_controller import runner

        try:
            body = await request.json()
        except ValueError:
            body = {}
        kwargs = body.get("kwargs") if isinstance(body, dict) else None
        try:
            result = await runner.call(controller, method, dict(kwargs or {}))
        except LookupError as exc:
            return JSONResponse({"error": {"type": "LookupError", "message": str(exc)}}, 404)
        except ValueError as exc:
            return JSONResponse({"error": {"type": "ValueError", "message": str(exc)}}, 200)
        return JSONResponse({"result": result})

    @app.get("/changes")
    async def changes(
        since: int | None = None, epoch: str | None = None, wait: float = 0.0
    ) -> JSONResponse:
        return JSONResponse(
            await feed.wait(since, epoch, max(0.0, min(wait, runtime_feed.KEEPALIVE_S)))
        )

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "kinds": sorted(KINDS), "at": time.time()}

    return app


def _hold_lock(socket: Path) -> int | None:
    """Take ``<socket>.lock`` for this process's life; None when another process holds it.

    The kernel lets go of it when the process ends, however it ends, so a crash leaves no
    stale lock. The descriptor is returned so nothing closes it before then.
    """
    import fcntl

    fd = os.open(f"{socket}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _answering(path: Path) -> bool:
    """Whether a process accepts connections on this Unix socket; a stale file does not."""
    import socket as sockets

    probe = sockets.socket(sockets.AF_UNIX, sockets.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(str(path))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def main(argv: list[str]) -> None:
    """``agentdeck services``: serve the moved services on their socket until stopped."""
    import argparse

    import uvicorn

    from .config import config_path, load_config
    from .core.ownership import ready
    from .error_reporting import initialize_error_reporting
    from .services_link import services_socket_path

    parser = argparse.ArgumentParser(
        prog="agentdeck services",
        description="Run the Work router and merge release.",
    )
    parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    initialize_error_reporting("services")
    path = config_path()
    config = load_config(path)
    ready(Path(config.history.db_path).expanduser())
    socket = services_socket_path(config)
    socket.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A second process would unlink the first one's socket and both would route, merge and run
    # the backstop (#4454: a hand-run one beside a launchd job). The lock, held until this
    # process ends, decides between two starting together; the probe catches one from before
    # the lock existed. Either way this one exits, and a supervisor starting it tries again and
    # takes over once the first has stopped.
    lock = _hold_lock(socket)
    if lock is None or _answering(socket):
        logging.getLogger(__name__).error(
            "another agentdeck services is already serving %s; not starting a second", socket
        )
        raise SystemExit(4)
    socket.unlink(missing_ok=True)
    os.umask(0o077)
    app = create_services_app(config, config_file=path)
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket), log_level="info", loop=EVENT_LOOP))
    handle_exit = server.handle_exit

    def stop(sig, frame) -> None:
        # A held change-feed request would otherwise keep the server waiting (#2865).
        app.state.change_feed.shutdown_soon()
        handle_exit(sig, frame)

    server.handle_exit = stop  # type: ignore[method-assign]
    server.run()
    if not server.started:
        raise SystemExit(3)
