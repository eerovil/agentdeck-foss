"""Keep the web listener alive while replaceable Uvicorn workers overlap."""

from __future__ import annotations

import logging
import os
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import config_path, load_config
from .error_reporting import initialize_error_reporting
from .local_bin import ensure_local_bin_on_path, raise_open_file_limit
from .pair_link import OTHER_VERSION_EXIT
from .web_idle import IDLE_EXIT_CODE

_LOG = logging.getLogger(__name__)
_SYSTEMD_FD_START = 3
_DEFAULT_START_TIMEOUT_S = 300.0
_DEFAULT_COMMAND_TIMEOUT_S = 5.0
# A busy old worker can take several seconds to stop accepting (#2979: ~10 s on a
# loaded host). Give it longer than an ordinary command, then hand over anyway.
_DEFAULT_QUIESCE_TIMEOUT_S = 30.0
_DEFAULT_STOP_TIMEOUT_S = 5.0
# How long a ready replacement waits for a voice conversation to rest, which it does after
# eight seconds of quiet (#6103), and then for a moment when nothing that was said would be
# lost (#6536): the longest phrase is 27 s. The deploy's WEB_TIMEOUT has room for both.
_DEFAULT_TALK_TIMEOUT_S = 120.0
_DEFAULT_PHRASE_TIMEOUT_S = 60.0
# How often the supervisor looks for a reload, a stop or an exited worker.
_LOOP_POLL_S = 0.25


@dataclass
class _WorkerControl:
    command_write: int
    acknowledgement_read: int


#: A background program that dies this often within the time is started more slowly.
_QUICK_DEATHS = 3
_QUICK_DEATHS_WITHIN_S = 100.0  # over three slow starts, so that it stays slow
_SLOW_START_S = 30.0


@dataclass
class _Background:
    """The other half of a pair (#6909): the program that follows the chats for one worker."""

    process: subprocess.Popen[bytes]
    folder: Path
    started: list[float] = field(default_factory=list)

    @property
    def socket(self) -> Path:
        return self.folder / "pair"

    def may_start(self, now: float) -> bool:
        self.started = [at for at in self.started if now - at < _QUICK_DEATHS_WITHIN_S]
        return len(self.started) < _QUICK_DEATHS or now - self.started[-1] >= _SLOW_START_S


def _own_background_program() -> bool:
    return load_config(config_path()).background.own_program


def _take_systemd_listener() -> socket.socket | None:
    """Claim the one socket passed by systemd, following ``sd_listen_fds``."""

    try:
        listen_pid = int(os.environ.get("LISTEN_PID", "0"))
        listen_fds = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError as exc:
        raise RuntimeError("invalid systemd socket activation environment") from exc
    if listen_pid != os.getpid():
        return None
    if listen_fds != 1:
        raise RuntimeError(f"expected one systemd web listener, received {listen_fds}")
    for name in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(name, None)
    listener = socket.socket(fileno=_SYSTEMD_FD_START)
    if listener.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
        raise RuntimeError("systemd web descriptor is not a stream socket")
    if not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
        raise RuntimeError("systemd web descriptor is not a listening socket")
    return listener


def _open_listener() -> socket.socket:
    inherited = _take_systemd_listener()
    if inherited is not None:
        return inherited
    config = load_config(config_path())
    return socket.create_server(
        (config.server.bind, config.server.port),
        backlog=2048,
        reuse_port=False,
    )


def _pid_file() -> Path:
    configured = os.environ.get("AGENTDECK_WEB_WORKER_PID", "").strip()
    if configured:
        return Path(configured).expanduser()
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if not runtime.is_dir():
        # macOS has no per-user runtime folder; the runtime's socket falls back the same way.
        runtime = Path("~/.cache").expanduser()
    return runtime / "agentdeck-web" / "worker.pid"


def reload_failure_file(pid_file: Path) -> Path:
    """Where the supervisor says its last replacement failed, beside the pid file.

    The deploy removes it before a reload and fails at once when it appears,
    instead of waiting out its whole timeout for a pid that will not change.
    """

    return pid_file.with_name("reload.failed")


class WebSupervisor:
    def __init__(
        self,
        listener: socket.socket,
        *,
        pid_file: Path,
        start_timeout_s: float = _DEFAULT_START_TIMEOUT_S,
        command_timeout_s: float = _DEFAULT_COMMAND_TIMEOUT_S,
        quiesce_timeout_s: float = _DEFAULT_QUIESCE_TIMEOUT_S,
        stop_timeout_s: float = _DEFAULT_STOP_TIMEOUT_S,
        talk_timeout_s: float = _DEFAULT_TALK_TIMEOUT_S,
        phrase_timeout_s: float = _DEFAULT_PHRASE_TIMEOUT_S,
        own_program: Callable[[], bool] = lambda: False,
    ) -> None:
        self.listener = listener
        self.pid_file = pid_file
        self.start_timeout_s = start_timeout_s
        self.command_timeout_s = command_timeout_s
        self.quiesce_timeout_s = quiesce_timeout_s
        self.stop_timeout_s = stop_timeout_s
        self.talk_timeout_s = talk_timeout_s
        self.phrase_timeout_s = phrase_timeout_s
        self.own_program = own_program
        self.worker: subprocess.Popen[bytes] | None = None
        self.background: _Background | None = None
        self._worker_controls: dict[int, _WorkerControl] = {}
        # Guards the control pipes: a drain thread writes to the current worker's while
        # the main thread may be closing it.
        self._controls_lock = threading.Lock()
        self._reload = threading.Event()
        self._stop = threading.Event()

    def request_reload(self, _signum: int, _frame: object) -> None:
        self._reload.set()

    def request_stop(self, _signum: int, _frame: object) -> None:
        self._stop.set()

    def _start_background(self, socket: Path) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            [sys.executable, "-m", "agentdeck.background", "--socket", str(socket)]
        )

    def _new_background(self) -> _Background | None:
        if not self.own_program():
            return None
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="pair-", dir=self.pid_file.parent))
        try:
            process = self._start_background(folder / "pair")
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return _Background(process, folder, [time.monotonic()])

    def _stop_background(self, background: _Background | None) -> None:
        if background is None:
            return
        background.process.terminate()
        try:
            background.process.wait(timeout=self.stop_timeout_s)
        except subprocess.TimeoutExpired:
            _LOG.warning("background program %d did not end; killing it", background.process.pid)
            background.process.kill()
            background.process.wait()
        shutil.rmtree(background.folder, ignore_errors=True)

    def _tend_background(self) -> None:
        """A dead one starts again beside the same worker, which marks its pages meanwhile. One
        that ended as its partner is of another version is replaced with it, as a pair."""
        background = self.background
        if background is None or background.process.poll() is None:
            return
        now = time.monotonic()
        if not background.may_start(now):
            return
        code = background.process.returncode
        _LOG.error("background program %d exited with %s", background.process.pid, code)
        background.started.append(now)
        if code == OTHER_VERSION_EXIT:
            self._reload.set()
            return
        try:
            background.process = self._start_background(background.socket)
        except OSError:
            _LOG.exception("the background program did not start; trying again")

    def _spawn_ready_worker(
        self, background: _Background | None = None
    ) -> subprocess.Popen[bytes]:
        ready_read, ready_write = os.pipe()
        command_read, command_write = os.pipe()
        acknowledgement_read, acknowledgement_write = os.pipe()
        command = [
            sys.executable,
            "-m",
            "agentdeck.web_worker",
            "--listener-fd",
            str(self.listener.fileno()),
            "--ready-fd",
            str(ready_write),
            "--command-fd",
            str(command_read),
            "--acknowledgement-fd",
            str(acknowledgement_write),
        ]
        if background is not None:
            command += ["--background-socket", str(background.socket)]
        worker = subprocess.Popen(
            command,
            pass_fds=(
                self.listener.fileno(),
                ready_write,
                command_read,
                acknowledgement_write,
            ),
        )
        os.close(ready_write)
        os.close(command_read)
        os.close(acknowledgement_write)
        self._worker_controls[worker.pid] = _WorkerControl(
            command_write=command_write,
            acknowledgement_read=acknowledgement_read,
        )
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(ready_read, selectors.EVENT_READ)
                deadline = time.monotonic() + self.start_timeout_s
                while time.monotonic() < deadline:
                    if worker.poll() is not None:
                        raise RuntimeError(
                            f"web worker {worker.pid} exited before becoming ready"
                        )
                    if background is not None and background.process.poll() is not None:
                        raise RuntimeError(
                            f"background program {background.process.pid} exited before "
                            f"web worker {worker.pid} was ready"
                        )
                    if selector.select(timeout=0.1):
                        if os.read(ready_read, 1) == b"1":
                            return worker
                        raise RuntimeError(
                            f"web worker {worker.pid} closed its readiness pipe"
                        )
                    if self._stop.is_set():
                        raise RuntimeError("web supervisor stopped during worker startup")
            raise RuntimeError(
                f"web worker {worker.pid} was not ready after {self.start_timeout_s:g}s"
            )
        except Exception:
            self._stop_failed_worker(worker)
            raise
        finally:
            os.close(ready_read)

    def _record_worker(self, worker: subprocess.Popen[bytes]) -> None:
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.pid_file.with_suffix(".tmp")
        temporary.write_text(f"{worker.pid}\n")
        temporary.replace(self.pid_file)
        reload_failure_file(self.pid_file).unlink(missing_ok=True)

    def _record_failure(self, error: BaseException) -> None:
        try:
            self.pid_file.parent.mkdir(parents=True, exist_ok=True)
            reload_failure_file(self.pid_file).write_text(f"{error}\n")
        except OSError:
            _LOG.exception("could not record the failed web worker replacement")

    def _stop_failed_worker(self, worker: subprocess.Popen[bytes]) -> None:
        if worker.poll() is not None:
            self._close_worker_control(worker)
            return
        worker.terminate()
        try:
            worker.wait(timeout=self.stop_timeout_s)
        except subprocess.TimeoutExpired:
            _LOG.warning("web worker %d did not drain; killing it", worker.pid)
            worker.kill()
            worker.wait()
        self._close_worker_control(worker)

    def _close_worker_control(self, worker: subprocess.Popen[bytes]) -> None:
        with self._controls_lock:
            control = self._worker_controls.pop(worker.pid, None)
            if control is None:
                return
            os.close(control.command_write)
            os.close(control.acknowledgement_read)

    def _tell_drained(self) -> None:
        """Tell the serving worker its predecessor has exited (#3070).

        Until then the old worker could still write the stores both share; the new one
        re-reads them on this. Not acknowledged: a worker too busy to read it now reads
        it later, and one that is gone needs nothing.
        """
        with self._controls_lock:
            worker = self.worker
            control = None if worker is None else self._worker_controls.get(worker.pid)
            if control is None:
                return
            try:
                os.write(control.command_write, b"D")
            except OSError:
                _LOG.warning("could not tell web worker %d its predecessor drained", worker.pid)

    def _send_worker_command(
        self, worker: subprocess.Popen[bytes], command: bytes
    ) -> bytes:
        """Returns the worker's answer: ``command``, or its small letter for a no."""
        control = self._worker_controls[worker.pid]
        os.write(control.command_write, command)
        with selectors.DefaultSelector() as selector:
            selector.register(control.acknowledgement_read, selectors.EVENT_READ)
            timeout = self.quiesce_timeout_s if command == b"Q" else self.command_timeout_s
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not selector.select(timeout=min(0.1, deadline - time.monotonic())):
                    continue
                acknowledgement = os.read(control.acknowledgement_read, 1)
                if acknowledgement and acknowledgement.upper() == command:
                    return acknowledgement
                if not acknowledgement:
                    break
                _LOG.warning(
                    "web worker %d returned stale acknowledgement %r while waiting for %r",
                    worker.pid,
                    acknowledgement,
                    command,
                )
        raise RuntimeError(
            f"web worker {worker.pid} did not acknowledge {command!r}"
        )

    def _drain_worker(
        self, worker: subprocess.Popen[bytes], background: _Background | None = None
    ) -> None:
        worker.terminate()
        worker.wait()
        self._close_worker_control(worker)
        self._stop_background(background)
        _LOG.info("web worker %d drained", worker.pid)
        self._tell_drained()

    def _wait_for_a_pause(self, old: subprocess.Popen[bytes]) -> None:
        """Let a voice conversation on ``old`` come to its rest: stopping ``old`` cuts it off
        (#6103). One that does not rest is cut off where no words are lost (#6536). ``old``
        serves everything meanwhile. One that cannot answer is not waited for, and no
        conversation holds an update up for ever."""
        try:
            for command, limit in ((b"T", self.talk_timeout_s), (b"P", self.phrase_timeout_s)):
                deadline = time.monotonic() + limit
                while self._send_worker_command(old, command) == command.lower():
                    if time.monotonic() >= deadline:
                        break
                    if self._stop.wait(_LOOP_POLL_S):
                        return
                else:
                    if command == b"P":
                        _LOG.info("a voice conversation goes on; handing over between phrases")
                    return
            _LOG.warning("a voice conversation goes on; handing over anyway")
        except Exception:
            _LOG.warning("web worker %d did not say whether anybody talks", old.pid)

    def _replace_worker(self) -> None:
        try:
            self._hand_over()
        except Exception as error:
            self._record_failure(error)
            raise

    def _hand_over(self) -> None:
        old, old_background = self.worker, self.background
        background = self._new_background()
        try:
            replacement = self._activated(old, background)
        except Exception:
            self._stop_background(background)
            if self.worker is None and old is not None:
                self._stop_background(old_background)
                self.background = None
            raise
        self.worker, self.background = replacement, background
        self._record_worker(replacement)
        _LOG.info("web worker %d is ready", replacement.pid)
        if old is not None:
            threading.Thread(
                target=self._drain_worker,
                args=(old, old_background),
                name=f"web-worker-drain-{old.pid}",
                daemon=True,
            ).start()

    def _activated(
        self, old: subprocess.Popen[bytes] | None, background: _Background | None
    ) -> subprocess.Popen[bytes]:
        """A new worker that serves, and ``old`` no longer; else ``old`` serves on."""
        replacement = self._spawn_ready_worker(background)
        old_may_be_quiesced = False
        try:
            if old is not None:
                self._wait_for_a_pause(old)
                old_may_be_quiesced = True
                try:
                    self._send_worker_command(old, b"Q")
                except Exception:
                    # A slow old worker is the one most worth replacing (#2979).
                    # Both accepting on the shared listener for a moment is
                    # harmless; the old one drains once the replacement serves.
                    _LOG.warning(
                        "web worker %d did not stop accepting; handing over anyway",
                        old.pid,
                    )
            self._send_worker_command(replacement, b"A")
        except Exception:
            resume_failed = False
            try:
                if old is not None and old_may_be_quiesced:
                    self._send_worker_command(old, b"R")
            except Exception:
                resume_failed = True
                _LOG.exception("could not resume old web worker %d", old.pid)
            finally:
                self._stop_failed_worker(replacement)
            if old is not None and resume_failed:
                self._stop_failed_worker(old)
                self.worker = None
            raise
        return replacement

    def run(self) -> None:
        signal.signal(signal.SIGHUP, self.request_reload)
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        self._replace_worker()
        try:
            while not self._stop.wait(_LOOP_POLL_S):
                self._tend_background()
                if self._reload.is_set():
                    self._reload.clear()
                    try:
                        self._replace_worker()
                    except Exception:
                        _LOG.exception("replacement web worker did not become ready")
                elif self.worker is not None and self.worker.poll() is not None:
                    if self.worker.returncode == IDLE_EXIT_CODE:
                        # The worker served nothing for its whole idle window and
                        # the runtime held nothing. Exit cleanly so systemd leaves
                        # us stopped; the socket starts us on the next request.
                        _LOG.info(
                            "web worker %d stopped for idleness; standing down",
                            self.worker.pid,
                        )
                        self._close_worker_control(self.worker)
                        self.worker = None
                        self._stop.set()
                        continue
                    _LOG.error("web worker %d exited; replacing it", self.worker.pid)
                    self._replace_worker()
                elif self.worker is None:
                    try:
                        self._replace_worker()
                    except Exception:
                        _LOG.exception("web worker recovery failed")
        finally:
            if self.worker is not None:
                self.worker.terminate()
                self.worker.wait()
                self._close_worker_control(self.worker)
            self._stop_background(self.background)
            self.pid_file.unlink(missing_ok=True)
            self.listener.close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    initialize_error_reporting("web-supervisor")
    # The web worker inherits this PATH, and every `gh` call it makes needs it.
    ensure_local_bin_on_path()
    raise_open_file_limit()
    listener = _open_listener()
    WebSupervisor(
        listener, pid_file=_pid_file(), own_program=_own_background_program
    ).run()


if __name__ == "__main__":
    main()
