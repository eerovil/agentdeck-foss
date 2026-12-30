from __future__ import annotations

import asyncio
import itertools
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest
from jinja2 import TemplateError
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.templating import Jinja2Templates
from uvicorn.logging import AccessFormatter

from agentdeck import shutdown, web_idle, web_supervisor, web_worker
from agentdeck.app import hold_templates
from agentdeck.error_reporting import redact

# What the code allows an old worker: its graceful window, which the test's open SSE stream
# always uses up, then a delivery drain in app teardown, then some room. Ten seconds left five
# for teardown, less than the code permits, and failed one nightly (#4160). A worker that never
# exits still fails here, and requests are checked for the whole wait.
_OLD_WORKER_EXIT_S = (
    web_worker._GRACEFUL_SHUTDOWN_TIMEOUT_S + shutdown.DELIVERY_DRAIN_TIMEOUT_S + 10
)


def _unused_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]



def _wait_for(predicate, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true")


def test_systemd_listener_claims_exactly_one_descriptor(monkeypatch) -> None:
    claimed: list[int] = []

    class Listener:
        def getsockopt(self, _level: int, option: int) -> int:
            if option == socket.SO_TYPE:
                return socket.SOCK_STREAM
            if option == socket.SO_ACCEPTCONN:
                return 1
            raise AssertionError(option)

    sentinel = Listener()
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "1")
    monkeypatch.setenv("LISTEN_FDNAMES", "web")
    monkeypatch.setattr(
        web_supervisor.socket,
        "socket",
        lambda *, fileno: claimed.append(fileno) or sentinel,
    )

    assert web_supervisor._take_systemd_listener() is sentinel
    assert claimed == [3]
    assert "LISTEN_PID" not in os.environ
    assert "LISTEN_FDS" not in os.environ
    assert "LISTEN_FDNAMES" not in os.environ


def test_systemd_listener_rejects_an_ambiguous_descriptor_set(monkeypatch) -> None:
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "2")

    with pytest.raises(RuntimeError, match="expected one"):
        web_supervisor._take_systemd_listener()


def test_web_worker_installs_the_same_bearer_redaction_as_the_cli() -> None:
    previous_factory = web_worker.logging.getLogRecordFactory()
    stream = StringIO()
    handler = web_worker.logging.StreamHandler(stream)
    logger = web_worker.logging.getLogger("agentdeck.redaction-probe")
    before_handlers = tuple(logger.handlers)
    before_propagate = logger.propagate
    logger.handlers[:] = [handler]
    logger.propagate = False
    try:
        web_worker._install_redaction_filter()
        logger.warning("Bearer %s", "secret-token")
        assert stream.getvalue().strip() == "Bearer [redacted]"
    finally:
        web_worker.logging.setLogRecordFactory(previous_factory)
        logger.handlers[:] = before_handlers
        logger.propagate = before_propagate


def test_redaction_preserves_uvicorns_structured_access_record() -> None:
    previous_factory = web_worker.logging.getLogRecordFactory()
    stream = StringIO()
    handler = web_worker.logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s'))
    logger = web_worker.logging.getLogger("uvicorn.access")
    before_handlers = tuple(logger.handlers)
    before_level = logger.level
    before_propagate = logger.propagate
    logger.handlers[:] = [handler]
    logger.setLevel(web_worker.logging.INFO)
    logger.propagate = False
    try:
        web_worker._install_redaction_filter()
        logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:1",
            "GET",
            "/" + "sk-" + "ant-secret",
            "1.1",
            200,
        )
        assert "[redacted]" in stream.getvalue()
        assert "secret" not in stream.getvalue()
        # A new email's address, as the page's two reads send it (#6525).
        place = "gmail-me@shop.example/to:sari@tents.example"
        for read in (
            "/partials/works/matter:1/threads/read?" + urlencode({"place": place}),
            "/partials/works/matter:1/threads?" + urlencode({"open": place, "x": "kept"}),
            "/partials/works/matter:1/threads?open=" + place,
        ):
            logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", read, "1.1", 200)
        other = logging.getLogger("other").makeRecord("other", 30, "", 1, "%s", (place,), None)
        logged = stream.getvalue() + other.getMessage()
        assert "tents" not in logged and "shop.example" not in logged
        assert logged.count("/partials/works/matter:1/threads") == 3 and "x=kept" in logged
        # A chat's session token, in each shape a token has (#6728).
        for path in (
            "/api/sessions/by-token/tok3n?x=kept",
            "/api/sessions/by-token/wc-start%3Agithub_issue%3Ao/r%23tok3n",
            "/api/sessions/by-token/wc-review:github_issue:o/r:1:tok3n",
            "/sessions/starting/tok3n",
            "/partials/starting-chat/tok3n?x=kept",
        ):
            for line in (path, f"see http://deck{path} there"):
                assert "tok3n" not in redact(line) and "[redacted]" in redact(line)
            logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", path, "1.1", 404)
        logged = stream.getvalue()
        assert "tok3n" not in logged and "wc-" not in logged
        assert logged.count("/api/sessions/by-token/[redacted]") == 3
        assert logged.count('/sessions/starting/[redacted] HTTP/1.1" 404') == 1
        assert logged.count("[redacted]?x=kept") == 2
    finally:
        web_worker.logging.setLogRecordFactory(previous_factory)
        logger.handlers[:] = before_handlers
        logger.setLevel(before_level)
        logger.propagate = before_propagate


def test_worker_readiness_requires_every_initial_account_scan() -> None:
    readiness = {"finished": False}
    app = SimpleNamespace(
        state=SimpleNamespace(
            collector=SimpleNamespace(
                initial_scans_finished=lambda: readiness["finished"],
            ),
        )
    )

    assert not web_worker._initial_scans_finished(app)
    readiness["finished"] = True
    assert web_worker._initial_scans_finished(app)


@pytest.mark.parametrize(
    ("failing_commands", "old_stopped"),
    [
        ({b"A"}, False),
        ({b"Q", b"A"}, False),
        ({b"A", b"R"}, True),
        ({b"Q", b"A", b"R"}, True),
    ],
)
def test_failed_handoff_resumes_or_retires_the_old_worker(
    tmp_path: Path, monkeypatch, failing_commands: set[bytes], old_stopped: bool
) -> None:
    class Worker:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.terminated = False

        def poll(self):
            return None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self) -> None:
            raise AssertionError("worker should terminate cleanly")

    old = Worker(301)
    replacement = Worker(302)
    commands: list[tuple[int, bytes]] = []

    def send(worker, command: bytes) -> None:
        commands.append((worker.pid, command))
        if command in failing_commands:
            raise RuntimeError(f"failed {command!r}")

    with socket.socket() as listener:
        supervisor = web_supervisor.WebSupervisor(
            listener, pid_file=tmp_path / "worker.pid"
        )
        supervisor.worker = old  # type: ignore[assignment]
        monkeypatch.setattr(supervisor, "_spawn_ready_worker", lambda _background: replacement)
        monkeypatch.setattr(supervisor, "_send_worker_command", send)

        with pytest.raises(RuntimeError):
            supervisor._replace_worker()

    assert replacement.terminated
    assert old.terminated is old_stopped
    assert supervisor.worker is (None if old_stopped else old)
    assert commands == [(301, b"T"), (301, b"Q"), (302, b"A"), (301, b"R")]
    assert (tmp_path / "reload.failed").read_text() == "failed b'A'\n"


def test_an_old_worker_too_slow_to_stop_accepting_is_replaced_anyway(
    tmp_path: Path, monkeypatch
) -> None:
    class Worker:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.terminated = False

        def poll(self):
            return None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    old = Worker(401)
    replacement = Worker(402)
    commands: list[tuple[int, bytes]] = []

    def send(worker, command: bytes) -> None:
        commands.append((worker.pid, command))
        if command == b"Q":
            raise RuntimeError("web worker 401 did not acknowledge b'Q'")

    with socket.socket() as listener:
        supervisor = web_supervisor.WebSupervisor(listener, pid_file=tmp_path / "worker.pid")
        (tmp_path / "reload.failed").write_text("an earlier failure\n")
        supervisor.worker = old  # type: ignore[assignment]
        monkeypatch.setattr(supervisor, "_spawn_ready_worker", lambda _background: replacement)
        monkeypatch.setattr(supervisor, "_send_worker_command", send)

        supervisor._replace_worker()

    assert commands == [(401, b"T"), (401, b"Q"), (402, b"A")]
    assert supervisor.worker is replacement
    assert (tmp_path / "worker.pid").read_text() == "402\n"
    assert not (tmp_path / "reload.failed").exists()
    _wait_for(lambda: old.terminated)
    assert not replacement.terminated


def test_the_old_worker_gets_longer_to_stop_accepting_than_other_commands(
    tmp_path: Path,
) -> None:
    class Worker:
        pid = 304

    command_read, command_write = os.pipe()
    acknowledgement_read, acknowledgement_write = os.pipe()
    try:
        with socket.socket() as listener:
            supervisor = web_supervisor.WebSupervisor(
                listener,
                pid_file=tmp_path / "worker.pid",
                command_timeout_s=0.01,
                quiesce_timeout_s=0.5,
            )
            supervisor._worker_controls[Worker.pid] = web_supervisor._WorkerControl(
                command_write=command_write,
                acknowledgement_read=acknowledgement_read,
            )
            # The busy worker answers after the ordinary command budget.
            timer = threading.Timer(0.2, os.write, (acknowledgement_write, b"Q"))
            timer.start()
            supervisor._send_worker_command(Worker(), b"Q")  # type: ignore[arg-type]
            timer.join()

            with pytest.raises(RuntimeError, match="did not acknowledge"):
                supervisor._send_worker_command(Worker(), b"R")  # type: ignore[arg-type]
    finally:
        os.close(command_read)
        os.close(command_write)
        os.close(acknowledgement_read)
        os.close(acknowledgement_write)


def test_worker_command_timeout_is_independent_of_slow_startup_budget(
    tmp_path: Path,
) -> None:
    class Worker:
        pid = 303

    command_read, command_write = os.pipe()
    acknowledgement_read, acknowledgement_write = os.pipe()
    try:
        with socket.socket() as listener:
            supervisor = web_supervisor.WebSupervisor(
                listener,
                pid_file=tmp_path / "worker.pid",
                start_timeout_s=30,
                command_timeout_s=0.01,
                quiesce_timeout_s=0.01,
            )
            supervisor._worker_controls[Worker.pid] = web_supervisor._WorkerControl(
                command_write=command_write,
                acknowledgement_read=acknowledgement_read,
            )

            started = time.monotonic()
            with pytest.raises(RuntimeError, match="did not acknowledge"):
                supervisor._send_worker_command(Worker(), b"Q")  # type: ignore[arg-type]

            assert time.monotonic() - started < 0.5
    finally:
        os.close(command_read)
        os.close(command_write)
        os.close(acknowledgement_read)
        os.close(acknowledgement_write)


def test_replacement_does_not_wait_for_the_old_worker_to_finish_draining(
    tmp_path: Path, monkeypatch
) -> None:
    release = threading.Event()

    class Worker:
        def __init__(self, pid: int, *, slow: bool = False) -> None:
            self.pid = pid
            self.slow = slow
            self.terminated = threading.Event()
            self.killed = False

        def terminate(self) -> None:
            self.terminated.set()

        def wait(self, timeout=None):
            if self.slow:
                release.wait(5)
            return 0

        def kill(self) -> None:
            self.killed = True

        def poll(self):
            return None

    old = Worker(101, slow=True)
    replacement = Worker(202)
    with socket.socket() as listener:
        supervisor = web_supervisor.WebSupervisor(listener, pid_file=tmp_path / "worker.pid")
        supervisor.worker = old  # type: ignore[assignment]
        monkeypatch.setattr(supervisor, "_spawn_ready_worker", lambda _background: replacement)
        commands: list[tuple[int, bytes]] = []
        monkeypatch.setattr(
            supervisor,
            "_send_worker_command",
            lambda worker, command: commands.append((worker.pid, command)),
        )

        started = time.monotonic()
        supervisor._replace_worker()

        # Well under the old worker's 5 s drain, with room for a loaded host.
        assert time.monotonic() - started < 2.0
        assert supervisor.worker is replacement
        assert commands == [(101, b"T"), (101, b"Q"), (202, b"A")]
        # The drain thread terminates the old worker; on a busy host it may not
        # have run yet when the hand-over returns (#5171).
        assert old.terminated.wait(5)
        assert not old.killed
        release.set()


@pytest.mark.parametrize(
    ("answers", "limits", "said"),
    [
        ([b"t", b"t", b"T"], (5.0, 5.0), ""),  # they talk, then it rests
        # The talk outlasts the limit, and then the phrase comes to its end (#6536).
        ([b"t", b"p", b"p", b"P"], (0.0, 5.0), "between phrases"),
        ([b"t", b"p"], (0.0, 0.0), "handing over anyway"),  # and that limit too
        ([RuntimeError("no answer")], (5.0, 5.0), "did not say"),
        ([b"t", RuntimeError("no answer")], (0.0, 5.0), "did not say"),
    ],
)
def test_a_hand_over_waits_for_a_voice_conversation_to_pause(
    tmp_path: Path, monkeypatch, caplog, answers: list, limits: tuple, said: str
) -> None:
    """An update cut a conversation off two seconds after it began (#6103)."""
    commands: list[bytes] = []

    def send(_worker, command: bytes) -> bytes:
        commands.append(command)
        answer = answers[len(commands) - 1] if command in (b"T", b"P") else command
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(web_supervisor, "_LOOP_POLL_S", 0.001)
    with socket.socket() as listener:
        supervisor = web_supervisor.WebSupervisor(
            listener,
            pid_file=tmp_path / "worker.pid",
            talk_timeout_s=limits[0],
            phrase_timeout_s=limits[1],
        )
        old, new = SimpleNamespace(pid=501), SimpleNamespace(pid=502)
        supervisor.worker = old  # type: ignore[assignment]
        monkeypatch.setattr(supervisor, "_spawn_ready_worker", lambda _background: new)
        monkeypatch.setattr(supervisor, "_send_worker_command", send)
        monkeypatch.setattr(supervisor, "_drain_worker", lambda _worker, _background: None)
        with caplog.at_level("INFO"):
            supervisor._replace_worker()

    asked = [a.upper() if isinstance(a, bytes) else b"TP"[n : n + 1] for n, a in enumerate(answers)]
    assert commands == [*asked, b"Q", b"A"]
    assert said in caplog.text and ("voice" in caplog.text) == (said not in ("", "did not say"))
    assert supervisor.worker is new


class _ThreadWorker:
    """`subprocess.Popen` for `agentdeck.web_worker`, as a thread of this process.

    The real worker module, `main()` and all: its arguments, the uvicorn server on
    the inherited listener, the readiness and command pipes, the graceful drain and
    the idle exit code. Only the app is small — the deck's own takes seconds to
    import and start in a fresh interpreter, twice per reload. The descriptors the
    supervisor passes are duplicated, as a fork would, so a worker closes its own
    copies and never the supervisor's.
    """

    _pids = itertools.count(10_000_000)

    def __init__(self, command: list[str], *, pass_fds=(), **_options) -> None:
        assert command[1:3] == ["-m", "agentdeck.web_worker"], command
        own = {fd: os.dup(fd) for fd in pass_fds}
        argv = [
            str(own[int(arg)]) if arg.isdigit() and int(arg) in own else arg for arg in command[3:]
        ]
        self.args = command
        self.pid = next(self._pids)
        self.returncode: int | None = None
        self._thread = threading.Thread(target=self._run, args=(argv,), daemon=True)
        self._thread.start()

    def _run(self, argv: list[str]) -> None:
        try:
            web_worker.main(argv)
            code = 0
        except SystemExit as stopped:
            code = stopped.code if isinstance(stopped.code, int) else 1
        except BaseException:  # noqa: BLE001 - a crashed worker is an exit, as in a process
            code = 1
        self.returncode = code

    def _server(self):
        return getattr(self._thread, "server", None)

    def poll(self) -> int | None:
        return None if self._thread.is_alive() else self.returncode

    def terminate(self) -> None:
        if (server := self._server()) is not None:
            server.should_exit = True

    def kill(self) -> None:
        if (server := self._server()) is not None:
            server.force_exit = server.should_exit = True

    def wait(self, timeout: float | None = None) -> int | None:
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode


def _small_deck(runtime_socket: Path, template_dir: Path):
    """What the supervisor needs of an app: `/healthz`, an SSE stream that never ends
    by itself, a page with a partial, finished initial scans, and a runtime client for
    the idle probe."""
    (template_dir / "partials").mkdir(parents=True)
    (template_dir / "page.html").write_text("page 1, {% include 'partials/part.html' %}")
    (template_dir / "partials" / "part.html").write_text("part 1")
    templates = Jinja2Templates(directory=str(template_dir))

    async def page(request):
        return templates.TemplateResponse(request, "page.html")

    async def healthz(_request):
        return PlainTextResponse("ok")

    async def events(_request):
        async def stream():
            yield b": connected\n\n"
            while True:
                await asyncio.sleep(3600)

        return StreamingResponse(stream(), media_type="text/event-stream")

    app = Starlette(
        routes=[Route("/healthz", healthz), Route("/events", events), Route("/page", page)]
    )
    app.state.templates = templates
    app.state.collector = SimpleNamespace(initial_scans_finished=lambda: True)
    # What the worker tells the wake-on service about serving (#3584).
    accepting: list[bool] = []
    app.state.wake_on = SimpleNamespace(accepting=accepting, set_accepting=accepting.append)
    # Nothing listens there, so the probe finds no runtime holding work.
    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=str(runtime_socket)), base_url="http://runtime"
    )
    return app


@pytest.fixture
def in_process_workers(tmp_path: Path, monkeypatch):
    """Spawn the supervisor's workers as `_ThreadWorker`s serving `_small_deck`."""

    class _RecordedServer(web_worker._ReadyServer):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            threading.current_thread().server = self

    app = _small_deck(tmp_path / "runtime.sock", tmp_path / "templates")
    # The real watchdog starts a thread per worker; record its life instead.
    app.state.loop_watch = []

    async def watch(*, pages: bool) -> None:
        assert pages
        app.state.loop_watch.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            app.state.loop_watch.append("stopped")

    monkeypatch.setattr(web_worker.loop_watchdog, "watch", watch)
    monkeypatch.setattr(web_supervisor.subprocess, "Popen", _ThreadWorker)
    monkeypatch.setattr(web_supervisor, "_LOOP_POLL_S", 0.01)
    monkeypatch.setattr(web_worker, "_ReadyServer", _RecordedServer)
    monkeypatch.setattr(web_worker, "_GRACEFUL_SHUTDOWN_TIMEOUT_S", 0.05)
    monkeypatch.setattr(web_worker, "initialize_error_reporting", lambda _name: None)
    monkeypatch.setattr(web_worker, "check_at_start", lambda _name: None)
    monkeypatch.setattr(web_worker, "config_path", lambda: None)
    monkeypatch.setattr(web_worker, "load_config", lambda _path: None)
    monkeypatch.setattr(web_worker, "create_app", lambda _config, *_part: app)
    record_factory = logging.getLogRecordFactory()
    yield app
    logging.setLogRecordFactory(record_factory)
    # A worker that stops marks its whole process as stopping, and here that process is the
    # test run's: every event stream a later test opened ended at once, empty (#6680).
    shutdown.reset()


def _supervise(listener: socket.socket, pid_file: Path, drive, *, give_up_s: float = 30.0):
    """Run the supervisor here, as its process would, while `drive` runs beside it.

    `run()` takes the signal handlers, so it needs the main thread. `drive` gets the
    supervisor and does what the clients and systemd would; anything it raises is
    re-raised here once the supervisor has stopped.
    """
    supervisor = web_supervisor.WebSupervisor(listener, pid_file=pid_file)
    failure: list[BaseException] = []

    def driver() -> None:
        try:
            drive(supervisor)
        except BaseException as error:  # noqa: BLE001 - handed back to the test
            failure.append(error)
            supervisor.request_stop(signal.SIGTERM, None)

    handlers = {
        number: signal.getsignal(number)
        for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    }
    thread = threading.Thread(target=driver, daemon=True)
    deadline = threading.Timer(give_up_s, supervisor.request_stop, args=(signal.SIGTERM, None))
    deadline.start()
    thread.start()
    try:
        supervisor.run()
    finally:
        deadline.cancel()
        for number, handler in handlers.items():
            signal.signal(number, handler)
    thread.join(5)
    if failure:
        raise failure[0]
    return supervisor


def _listener() -> socket.socket:
    return socket.create_server(("127.0.0.1", 0), backlog=2048, reuse_port=False)


def test_a_worker_keeps_the_templates_it_started_with(
    tmp_path: Path, in_process_workers
) -> None:
    """A deploy rewrites the files while the old worker still serves (#5760)."""
    listener = _listener()
    port = listener.getsockname()[1]
    pid_file = tmp_path / "worker.pid"

    def drive(supervisor) -> None:
        _wait_for(pid_file.exists)
        # Nobody has opened the page yet: the first reader must not get the new files.
        (tmp_path / "templates" / "page.html").write_text(
            "{% set a, b = missing.parts %}{% include 'partials/part.html' %}"
        )
        (tmp_path / "templates" / "partials" / "part.html").write_text("part 2")
        for _ in range(2):
            response = httpx.get(f"http://127.0.0.1:{port}/page", timeout=5)
            assert (response.status_code, response.text) == (200, "page 1, part 1")
        supervisor.request_stop(signal.SIGTERM, None)

    with listener:
        _supervise(listener, pid_file, drive)


def test_a_real_worker_says_when_a_phrase_is_over(
    tmp_path: Path, in_process_workers, monkeypatch
) -> None:
    """Over its real pipes: what the supervisor asks when a talk does not rest (#6536)."""
    listener, pid_file, speaking = _listener(), tmp_path / "worker.pid", [True, False]
    monkeypatch.setattr(web_worker.routes_voice, "awake", lambda: True)
    monkeypatch.setattr(web_worker.routes_voice, "mid_phrase", lambda: speaking.pop(0))

    def drive(supervisor) -> None:
        _wait_for(pid_file.exists)
        ask = supervisor._send_worker_command
        answers = [ask(supervisor.worker, command) for command in (b"T", b"P", b"P")]
        assert answers == [b"t", b"p", b"P"]
        supervisor.request_stop(signal.SIGTERM, None)

    with listener:
        _supervise(listener, pid_file, drive)


def test_only_a_new_worker_takes_the_new_templates(tmp_path: Path, caplog) -> None:
    page = tmp_path / "page.html"

    def app():
        return SimpleNamespace(
            state=SimpleNamespace(templates=Jinja2Templates(directory=str(tmp_path)))
        )

    def shown(deck) -> str:
        return deck.state.templates.get_template("page.html").render()

    page.write_text("1")
    old, unsupervised = app(), app()
    hold_templates(old)
    assert shown(unsupervised) == "1"
    page.write_text("2")
    os.utime(page, (1, 1))  # a new time even where the clock is coarse
    new = app()
    hold_templates(new)
    # A development server, which holds nothing, still shows an edit at once.
    assert (shown(old), shown(new), shown(unsupervised)) == ("1", "2", "2")

    # A file that is not text is reported, an editor's leftover is not a template, and
    # neither stops the worker. One that does not compile fails on its own page.
    (tmp_path / "broken.html").write_text("{% if %}")
    (tmp_path / "binary.html").write_bytes(b"\xff\xfe")
    (tmp_path / ".page.html.swp").write_bytes(b"\xff\xfe")
    # Listed, then not found: Jinja's TemplateNotFound is an OSError.
    (tmp_path / "gone.html").symlink_to(tmp_path / "nowhere.html")
    started = app()
    hold_templates(started)
    reported = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert reported == [
        "template binary.html cannot be read",
        "template gone.html cannot be read",
    ]

    # The next deploy repairs both, changes the page and adds one: none of it reaches this
    # worker, not even for a template that failed before or fell out of Jinja's cache.
    def answers() -> list[str]:
        out = []
        for name in ("page.html", "broken.html", "binary.html", "added.html"):
            try:
                out.append(started.state.templates.get_template(name).render())
            except TemplateError as error:
                out.append(type(error).__name__)
        return out

    expected = ["2", "TemplateSyntaxError", "TemplateNotFound", "TemplateNotFound"]
    assert answers() == expected
    for name in ("page.html", "broken.html", "binary.html", "added.html"):
        (tmp_path / name).write_text("3")
        os.utime(tmp_path / name, (2, 2))
    assert answers() == expected
    started.state.templates.env.cache.clear()
    assert answers() == expected
    page.unlink()
    started.state.templates.env.cache.clear()
    assert answers() == expected


def test_reload_serves_requests_until_the_replacement_is_ready(tmp_path: Path) -> None:
    port = _unused_port()
    config = tmp_path / "config.toml"
    database = tmp_path / "agentdeck.db"
    pid_file = tmp_path / "worker.pid"
    config.write_text(
        f"""
[server]
bind = "127.0.0.1"
port = {port}

[history]
db_path = "{database}"
"""
    )
    env = {
        **os.environ,
        "AGENTDECK_CONFIG": str(config),
        "AGENTDECK_WEB_WORKER_PID": str(pid_file),
        # Isolate the worker from the host's live runtime: otherwise it polls real
        # jobs and Works while the test measures reload and shutdown (#2704).
        "AGENTDECK_CODEX_SOCKET": str(tmp_path / "runtime.sock"),
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
    }
    # A file, not a pipe: nobody reads a pipe until the end, and both workers write here.
    log_path = tmp_path / "supervisor.log"
    with log_path.open("wb") as log:
        supervisor = subprocess.Popen(
            [sys.executable, "-m", "agentdeck.web_supervisor"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=log,
            start_new_session=True,
        )
    failures: list[str] = []
    successes = 0
    stop_requests = threading.Event()

    def healthy() -> bool:
        try:
            return httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200
        except httpx.HTTPError:
            return False

    def request_loop() -> None:
        nonlocal successes
        while not stop_requests.is_set():
            try:
                response = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=3)
                if response.status_code != 200:
                    failures.append(f"HTTP {response.status_code}")
                else:
                    successes += 1
            except httpx.HTTPError as exc:
                failures.append(type(exc).__name__)

    try:
        _wait_for(lambda: pid_file.exists() and healthy())
        first_worker = pid_file.read_text().strip()
        sse = socket.create_connection(("127.0.0.1", port), timeout=3)
        sse.sendall(
            b"GET /events HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n"
        )
        sse.settimeout(3)
        assert b"200 OK" in sse.recv(4096)
        requester = threading.Thread(target=request_loop, daemon=True)
        requester.start()

        supervisor.send_signal(signal.SIGHUP)
        _wait_for(lambda: pid_file.read_text().strip() != first_worker)
        second_worker = pid_file.read_text().strip()
        successes_at_handoff = successes
        _wait_for(lambda: successes >= successes_at_handoff + 20)
        _wait_for(lambda: not Path(f"/proc/{first_worker}").exists(), timeout=_OLD_WORKER_EXIT_S)

        assert second_worker != first_worker
        assert failures == []
    finally:
        stop_requests.set()
        if "requester" in locals():
            requester.join(timeout=5)
            assert not requester.is_alive()
        if "sse" in locals():
            sse.close()
        supervisor.terminate()
        # The worker alone may take its five-second graceful window plus app
        # shutdown, and far longer on a loaded host; ten seconds here used to
        # SIGKILL a supervisor that was still stopping cleanly (#2704).
        try:
            supervisor.wait(timeout=60)
        except subprocess.TimeoutExpired:
            os.killpg(supervisor.pid, signal.SIGKILL)
            supervisor.wait()
        # Shown only when the test fails: without it a worker that outstayed says nothing.
        output = log_path.read_text(errors="replace")
        print(output)
        if supervisor.returncode != 0:
            raise AssertionError(f"supervisor exited {supervisor.returncode}:\n{output}")


class _FakeSchedule:
    """A clock that only moves when the watchdog sleeps, with a step budget."""

    def __init__(self, steps: int) -> None:
        self.now = 0.0
        self.remaining = steps

    async def sleep(self, seconds: float) -> None:
        if self.remaining <= 0:
            raise _ScheduleExhausted
        self.remaining -= 1
        self.now += seconds


class _ScheduleExhausted(Exception):
    pass


def _watchdog(schedule: _FakeSchedule, samples, *, busy=False, timeout_s: float = 60.0):
    stopped: list[bool] = []
    activity = iter(samples)
    watchdog = web_idle.IdleWatchdog(
        timeout_s=timeout_s,
        web_activity=lambda: next(activity),
        runtime_busy=_returning(busy),
        on_idle=lambda: stopped.append(True),
        clock=lambda: schedule.now,
        sleep=schedule.sleep,
    )
    return watchdog, stopped


def _returning(value: bool):
    async def probe() -> bool:
        return value

    return probe


async def test_a_quiet_worker_stops_once_the_idle_window_passes() -> None:
    schedule = _FakeSchedule(steps=8)
    quiet = [web_idle.WebActivity(total_requests=7, open_connections=0)] * 9
    watchdog, stopped = _watchdog(schedule, quiet)

    await watchdog.run()

    assert stopped == [True]
    # Four fifteen-second polls to cross a sixty-second window, not one.
    assert schedule.now == pytest.approx(60.0)


async def test_an_open_connection_keeps_the_worker_alive() -> None:
    schedule = _FakeSchedule(steps=8)
    watched = [web_idle.WebActivity(total_requests=7, open_connections=1)] * 9
    watchdog, stopped = _watchdog(schedule, watched)

    with pytest.raises(_ScheduleExhausted):
        await watchdog.run()

    assert stopped == []


async def test_a_served_request_restarts_the_idle_window() -> None:
    schedule = _FakeSchedule(steps=8)
    samples = [
        web_idle.WebActivity(total_requests=7, open_connections=0),
        web_idle.WebActivity(total_requests=7, open_connections=0),
        web_idle.WebActivity(total_requests=8, open_connections=0),
        *[web_idle.WebActivity(total_requests=8, open_connections=0)] * 6,
    ]
    watchdog, stopped = _watchdog(schedule, samples)

    await watchdog.run()

    assert stopped == [True]
    # The request at 30s reset the window, so the stop lands at 30 + 60.
    assert schedule.now == pytest.approx(90.0)


async def test_the_worker_stays_up_while_the_runtime_still_holds_work() -> None:
    schedule = _FakeSchedule(steps=8)
    quiet = [web_idle.WebActivity(total_requests=1, open_connections=0)] * 9
    watchdog, stopped = _watchdog(schedule, quiet, busy=True)

    with pytest.raises(_ScheduleExhausted):
        await watchdog.run()

    assert stopped == []


@pytest.mark.parametrize(
    ("payload", "busy"),
    [
        ({"active": True, "live_worker_processes": 0, "unfinished_jobs": 0}, True),
        ({"active": False, "live_worker_processes": 1, "unfinished_jobs": 0}, True),
        ({"active": False, "live_worker_processes": 0, "unfinished_jobs": 1}, True),
        ({"active": False, "live_worker_processes": 0, "unfinished_jobs": 0}, False),
        ({"active": False, "active_turns": {"codex": 0}}, False),
    ],
)
async def test_runtime_activity_decides_whether_stopping_would_lose_work(
    payload: dict, busy: bool
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
        base_url="http://runtime",
    ) as client:
        assert await web_idle.runtime_is_busy(client) is busy


async def test_an_unreachable_runtime_does_not_hold_the_worker_open() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no runtime", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(refuse), base_url="http://runtime"
    ) as client:
        assert await web_idle.runtime_is_busy(client) is False

    assert await web_idle.runtime_is_busy(None) is False


@pytest.mark.parametrize(
    ("value", "timeout"),
    [("900", 900.0), ("", 0.0), ("0", 0.0), ("-5", 0.0), ("nonsense", 0.0)],
)
def test_the_idle_watchdog_is_off_unless_the_unit_asks_for_it(
    value: str, timeout: float
) -> None:
    assert web_idle.idle_timeout_s({"AGENTDECK_WEB_IDLE_TIMEOUT_S": value}) == timeout
    assert web_idle.idle_timeout_s({}) == 0.0


def test_the_supervisor_stands_down_instead_of_replacing_an_idle_worker(
    tmp_path: Path, monkeypatch
) -> None:
    class Worker:
        pid = 4242
        returncode = web_idle.IDLE_EXIT_CODE

        def poll(self):
            return web_idle.IDLE_EXIT_CODE

        def terminate(self) -> None:
            raise AssertionError("an idle worker has already exited")

    with socket.socket() as listener:
        supervisor = web_supervisor.WebSupervisor(
            listener, pid_file=tmp_path / "worker.pid"
        )
        replacements: list[int] = []

        def spawn(_background):
            replacements.append(1)
            return Worker()

        monkeypatch.setattr(supervisor, "_spawn_ready_worker", spawn)
        monkeypatch.setattr(supervisor, "_send_worker_command", lambda *_: None)
        monkeypatch.setattr(supervisor, "_record_worker", lambda _worker: None)

        handlers = {
            number: signal.getsignal(number)
            for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
        }
        try:
            supervisor.run()
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)

    # One spawn at startup and no replacement after the idle exit.
    assert replacements == [1]
    assert supervisor.worker is None


def test_an_unobserved_worker_stops_itself_and_the_socket_can_start_it_again(
    tmp_path: Path, in_process_workers, monkeypatch
) -> None:
    idle_s = 0.05
    monkeypatch.setenv("AGENTDECK_WEB_IDLE_TIMEOUT_S", str(idle_s))
    listener = _listener()
    port = listener.getsockname()[1]
    pid_file = tmp_path / "worker.pid"
    workers: list[_ThreadWorker] = []

    # Attach before any worker exists: the connection waits in the listener's queue
    # and is the first thing the worker accepts. Attaching after a health check
    # raced the idle window, which a loaded host let lapse in between (#3256).
    held = socket.create_connection(("127.0.0.1", port), timeout=15)
    held.sendall(b"GET /events HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: keep-alive\r\n\r\n")

    def drive(supervisor) -> None:
        try:
            assert b"200 OK" in held.recv(4096)
            _wait_for(pid_file.exists)
            workers.append(supervisor.worker)

            # A watched deck is never idle, however long nothing else asks for it.
            time.sleep(3 * idle_s)
            assert workers[0].poll() is None
        finally:
            held.close()

    started = time.monotonic()
    supervisor = _supervise(listener, pid_file, drive, give_up_s=20.0)

    # The supervisor stood down by itself, on the worker's idle exit, with nobody
    # asking it to stop — well inside the deadline that would have.
    assert time.monotonic() - started < 20.0
    assert workers[0].returncode == web_idle.IDLE_EXIT_CODE
    assert supervisor.worker is None
    assert not pid_file.exists()
    # Its app counted as serving only once the supervisor activated it (#3584).
    assert in_process_workers.state.wake_on.accepting == [False, True]
    # The served worker watched its loop for blocks, and stopped watching on exit (#3970).
    assert in_process_workers.state.loop_watch == ["started", "stopped"]


async def test_a_request_arriving_during_the_runtime_probe_cancels_the_stop() -> None:
    """The runtime probe is a round trip; the deck can be woken inside it."""
    schedule = _FakeSchedule(steps=6)
    served = {"requests": 4, "connections": 0}
    probes: list[int] = []
    stopped: list[bool] = []

    async def probe() -> bool:
        probes.append(1)
        # A browser attaches while the watchdog is waiting on the runtime.
        served["requests"] += 1
        served["connections"] = 1
        return False

    watchdog = web_idle.IdleWatchdog(
        timeout_s=60.0,
        web_activity=lambda: web_idle.WebActivity(
            total_requests=served["requests"],
            open_connections=served["connections"],
        ),
        runtime_busy=probe,
        on_idle=lambda: stopped.append(True),
        clock=lambda: schedule.now,
        sleep=schedule.sleep,
    )

    with pytest.raises(_ScheduleExhausted):
        await watchdog.run()

    assert probes == [1]
    assert stopped == []


def test_the_serving_worker_is_told_once_its_predecessor_has_drained(
    tmp_path: Path, monkeypatch
) -> None:
    """#3070: only then are the old worker's last store writes on disk."""

    class Worker:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def terminate(self) -> None:
            pass

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return None

    old, replacement = Worker(101), Worker(202)
    command_read, command_write = os.pipe()
    acknowledgement_read, acknowledgement_write = os.pipe()
    try:
        with socket.socket() as listener:
            supervisor = web_supervisor.WebSupervisor(listener, pid_file=tmp_path / "worker.pid")
            supervisor.worker = old  # type: ignore[assignment]
            supervisor._worker_controls[replacement.pid] = web_supervisor._WorkerControl(
                command_write=command_write, acknowledgement_read=acknowledgement_read
            )
            monkeypatch.setattr(supervisor, "_spawn_ready_worker", lambda _background: replacement)
            monkeypatch.setattr(supervisor, "_send_worker_command", lambda worker, command: None)

            supervisor._replace_worker()

            os.set_blocking(command_read, True)
            assert os.read(command_read, 1) == b"D"
            supervisor._close_worker_control(replacement)  # type: ignore[arg-type]
    finally:
        os.close(command_read)
        os.close(acknowledgement_write)


class _Process:
    """A program of a pair that does nothing but live."""

    _pids = itertools.count(20_000_000)

    def __init__(self, command: list[str] = (), **_options) -> None:
        self.pid, self.command, self.returncode, self.ended = next(self._pids), command, None, []

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.ended.append("terminate")
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def pairs(tmp_path: Path, monkeypatch):
    """A supervisor whose programs only live, with the setting to change (#6909)."""
    monkeypatch.setattr(web_supervisor.subprocess, "Popen", _Process)
    setting = {"own": True}
    with socket.socket() as listener:
        supervisor = web_supervisor.WebSupervisor(
            listener, pid_file=tmp_path / "deck" / "worker.pid", own_program=lambda: setting["own"]
        )
        supervisor.setting = setting
        supervisor.asked = []

        def ready(background):
            supervisor.asked.append(background)
            return _Process()

        monkeypatch.setattr(supervisor, "_send_worker_command", lambda _worker, command: command)
        supervisor.really_spawn = supervisor._spawn_ready_worker
        monkeypatch.setattr(supervisor, "_spawn_ready_worker", ready)
        yield supervisor


def test_a_pair_is_replaced_as_one_and_the_setting_takes_it_back(pairs) -> None:
    """A12's hand-overs: on, off and on again, each with nothing of the last left."""
    pairs._replace_worker()
    first, worker = pairs.background, pairs.worker
    assert pairs.asked == [first]
    assert first.process.command[1:] == [
        "-m", "agentdeck.background", "--socket", str(first.folder / "pair"),
    ]
    assert first.folder.stat().st_mode & 0o777 == 0o700
    pairs.setting["own"] = False
    pairs._replace_worker()
    _wait_for(lambda: first.process.ended)
    _wait_for(lambda: not first.folder.exists())
    assert worker.ended and pairs.background is None and pairs.asked[-1] is None
    pairs.setting["own"] = True
    pairs._replace_worker()
    assert pairs.background is not None and not pairs.background.process.ended


def test_a10_a_pair_that_does_not_get_ready_leaves_the_old_one_serving(pairs, monkeypatch) -> None:
    pairs._replace_worker()
    old, worker = pairs.background, pairs.worker
    tried = []

    def never(background):
        tried.append(background)
        raise RuntimeError("not ready")

    monkeypatch.setattr(pairs, "_spawn_ready_worker", never)
    with pytest.raises(RuntimeError, match="not ready"):
        pairs._replace_worker()
    assert tried[0].process.ended and not tried[0].folder.exists()
    assert (pairs.worker, pairs.background) == (worker, old)
    assert not worker.ended and not old.process.ended and old.folder.exists()


def test_a_background_program_that_ends_at_its_start_fails_the_start_at_once(pairs) -> None:
    background = web_supervisor._Background(_Process(), pairs.pid_file.parent)
    background.process.returncode = 1
    with pytest.raises(RuntimeError, match="background program .* exited before"):
        pairs.really_spawn(background)


def test_a_dead_background_program_starts_again_and_more_slowly_when_it_keeps_dying(
    pairs, monkeypatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(web_supervisor.time, "monotonic", lambda: now[0])
    pairs._replace_worker()
    background, worker, seen = pairs.background, pairs.worker, []
    for _ in range(4 * 120):  # two minutes of a program that dies at once
        if background.process.poll() is None:
            seen.append(now[0] - 1000)
            background.process.returncode = 1
        pairs._tend_background()
        now[0] += 0.25
    assert seen[:3] == [0, 0.25, 0.5]
    assert all(later - at >= 30 for at, later in zip(seen[2:], seen[3:], strict=False))
    assert 5 <= len(seen) <= 8
    assert pairs.worker is worker and not worker.ended, "the pages stay"
    background.process.returncode = web_supervisor.OTHER_VERSION_EXIT
    now[0] += 200
    dead = background.process
    pairs._tend_background()
    assert pairs._reload.is_set() and background.process is dead, "both are replaced, as a pair"
