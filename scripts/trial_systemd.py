"""Stands in for systemd inside a trial copy, which cannot see the user manager (#6692, #6693).

``trial_copy.py --core`` puts it on the copy's PATH as ``systemd-run`` and ``systemctl``. A scope
just runs its command. A service, such as Codex's, gets what the deck asks of a real one: it
outlives its starter, starts again 2 seconds after a crash, and tells about itself.
"""

from __future__ import annotations

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

FOLDER = Path(os.environ["XDG_RUNTIME_DIR"])
ALWAYS = ("HOME", "LANG", "TZ", "XDG_RUNTIME_DIR")


def run(args: list[str]) -> int:
    if "--" in args:
        command = args[args.index("--") + 1 :]
        os.execvp(command[0], command)
    first = next(place for place, arg in enumerate(args) if not arg.startswith("-"))
    options, command = args[:first], args[first:]
    told = [option.partition("=")[2] for option in options if option.startswith("--setenv=")]
    given = {name: os.environ[name] for name in ALWAYS if name in os.environ}
    for name in told:
        name, stated, value = name.partition("=")
        given[name] = value if stated else os.environ[name]
    (unit,) = (option.partition("=")[2] for option in options if option.startswith("--unit="))
    nothing = subprocess.DEVNULL
    subprocess.Popen(
        [sys.executable, __file__, "service", unit, json.dumps(options), *command],
        env=given,
        start_new_session=True,
        stdin=nothing,
        stdout=nothing,
        stderr=nothing,
    )
    until = time.monotonic() + 10
    while not state(unit) and time.monotonic() < until:
        time.sleep(0.05)
    return 0 if state(unit) else 1


def state(unit: str) -> dict:
    try:
        return json.loads((FOLDER / f"{unit}.json").read_text())
    except (OSError, ValueError):
        return {}


def service(unit: str, options: str, *command: str) -> None:
    """The service's whole life: its program again and again, until it is stopped or ends well."""
    asked = dict(
        option.partition("=")[2].split("=", 1)
        for option in json.loads(options)
        if option.startswith("--property=")
    )
    own = FOLDER / asked["RuntimeDirectory"]
    own.mkdir(mode=0o700, exist_ok=True)
    _, most = resource.getrlimit(resource.RLIMIT_NOFILE)
    files = min(int(asked["LimitNOFILE"]), most)
    resource.setrlimit(resource.RLIMIT_NOFILE, (files, most))
    saved = FOLDER / f"{unit}.json"
    program: subprocess.Popen | None = None

    def end(*_: object) -> None:
        if program is not None and program.poll() is None:
            program.terminate()
            try:
                program.wait(10)
            except subprocess.TimeoutExpired:
                program.kill()
        saved.unlink(missing_ok=True)
        shutil.rmtree(own, ignore_errors=True)
        os._exit(0)

    signal.signal(signal.SIGTERM, end)
    while True:
        program = subprocess.Popen(command)
        shown = {
            "ActiveState": "active",
            "MainPID": program.pid,
            "LimitNOFILESoft": files,
            "ExecStart": " ".join(command),
        }
        new = saved.with_suffix(".new")
        new.write_text(json.dumps({"service": os.getpid(), "shown": shown}))
        new.replace(saved)
        if program.wait() == 0:
            end()
        time.sleep(2)


def control(args: list[str]) -> int:
    known = state(args[-1])
    if "show" in args:
        (name,) = (arg.partition("=")[2] for arg in args if arg.startswith("--property="))
        print(known.get("shown", {}).get(name, "inactive" if name == "ActiveState" else ""))
        return 0
    if "stop" in args:
        if not known:
            return 5
        os.kill(known["service"], signal.SIGTERM)
        until = time.monotonic() + 15
        while state(args[-1]) and time.monotonic() < until:
            time.sleep(0.05)
        return 0
    return 1


if __name__ == "__main__":
    part, *rest = sys.argv[1:]
    if part == "service":
        service(*rest)
    sys.exit(run(rest) if part == "systemd-run" else control(rest))
