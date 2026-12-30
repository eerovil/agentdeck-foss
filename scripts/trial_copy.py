"""Start a throwaway copy of the deck from any checkout, to try a change on a phone (#6604).

    ~/agentdeck/.venv/bin/python scripts/trial_copy.py start <name> [--checkout DIR] [--empty]
    .venv/bin/python scripts/trial_copy.py start <name> --core    # from the checkout to try
    .venv/bin/python scripts/trial_copy.py runner-stop|runner-start <name>
    .venv/bin/python scripts/trial_copy.py use-old|use-new <name>    # change the core
    ~/agentdeck/.venv/bin/python scripts/trial_copy.py stop <name>    # and delete its folder
    ~/agentdeck/.venv/bin/python scripts/trial_copy.py list           # what there is, and till when
    ~/agentdeck/.venv/bin/python scripts/trial_copy.py keep <name>    # do not end it by itself

It shows the real chats and a copy of the live database (``--empty``: none), and can change
nothing outside its own folder. All of that is set before its first start: its address,
database, port and folders are its own, its environment starts empty (the user manager's names
the live deck), the rest of the disk is read-only, ``/run/user`` with the live deck's and
podman's sockets is hidden, and the only programs it finds are git and a ``gh`` that refuses.
A Send is refused.

With ``--core`` (#6692) it runs the new core instead, with a few chats of its own that can be
written to: the real Claude and Codex programs with their homes in the copy's folder, no login,
and a stand-in for the model on this computer (``trial_model.py``), so nothing is spent and
nothing is sent out.
A copy older than two days ends by itself, unless it is in use or kept (#6843).
To check every Work on production's state, use ``scripts/staging.sh``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from agentdeck import staging  # noqa: E402
from agentdeck.config import AppConfig, load_config  # noqa: E402
from agentdeck.db import Db  # noqa: E402
from agentdeck.providers.claude_code.held import HolderStore, kill_holder  # noqa: E402

TRIALS = Path.home() / ".local/share/agentdeck-trials"
#: A copy this old ends by itself, unless it is kept, open, at work or was asked for something.
MOST_DAYS, QUIET_H = 2, 6
KEPT, LOOK = "kept", "agentdeck-trials-look"
#: Runs the checkout's deck without ``agentdeck``'s own start, which adds ~/.local/bin to PATH.
#: It first makes sure the fence is there: a setting systemd ignores gives no error.
FENCED = (
    f"import os, sys; os.access({str(staging.DATA)!r}, os.W_OK) and"
    " sys.exit('the live folder is writable: not starting');"
)
SERVE = FENCED + (
    " import uvicorn; from agentdeck.app import create_app;"
    " from agentdeck.config import load_config; c = load_config();"
    " uvicorn.run(create_app(c), host=c.server.bind, port=c.server.port,"
    # Never uvloop, which can hang for good when it starts a program: ``EVENT_LOOP`` says why.
    " loop='asyncio', timeout_graceful_shutdown=2)"
)

RUNNER = FENCED + " from agentdeck.core.runner import main; sys.exit(main())"
#: Today's core. With the new one chosen it still runs, for all that is not agents.
TODAY = FENCED + (
    " from agentdeck.__main__ import main; sys.argv = ['agentdeck', 'codex-runtime']; main()"
)
CORE_ACCOUNT = "trial"
#: A second Claude account without chats, for moving a chat to (#6738).
SPARE_ACCOUNT = "spare"
CORE_CHATS = {"first": "The first chat", "second": "The second chat", "third": "The third chat"}
#: Codex chats, whose thread ids are Codex's own to give.
CODEX_CHATS = {"codex": "The first Codex chat", "codex-two": "The second Codex chat"}
CODEX_FIRST = (
    FENCED
    + """
import asyncio
from pathlib import Path
from agentdeck.models import Account
from agentdeck.providers.codex.appserver import CodexAppServer
from agentdeck.rule_shelf import Shelf
async def main(root, *chats):
    account = Account("codex:trial", "codex", "trial", Path(root))
    client = CodexAppServer(account, shelf=Shelf(Path(root) / "rules"))
    for folder, words in zip(chats[::2], chats[1::2]):
        made = await client.start_thread(Path(folder), words)
        assert made.accepted, made.reason
        while client.last_result(made.session_id) is None:
            await asyncio.sleep(0.1)
        print(made.session_id, flush=True)
    await client.stop()
asyncio.run(main(*sys.argv[1:]))
"""
)
CODEX_CONFIG = """model = "trial"
model_provider = "trial"
check_for_update_on_startup = false
[analytics]
enabled = false
[features]
default_mode_request_user_input = true
[model_providers.trial]
name = "trial"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
"""


def trial_config(live: AppConfig, folder: Path, port: int) -> dict:
    """The copy's settings: the defaults, where nothing acts, with every path in ``folder``."""
    settings: dict = {
        "server": {"bind": "127.0.0.1", "port": port, "trial_chats": True},
        # The usage service counts requests per account, and the live deck needs them.
        "polling": {"usage_interval_s": 86400},
        "jobs": {"enabled": False},
        "poller": {"issue_refresh_interval_s": 0, "file_issues": False},
        "github_webhook": {"enabled": False},
    }
    for dotted in staging.config_paths(AppConfig()):
        section, field = dotted.split(".")
        settings.setdefault(section, {})[field] = str(folder / section / field)
    settings["accounts"] = [
        {"provider": a.provider, "label": a.label, "config_dir": a.config_dir}
        for a in live.accounts
    ]
    return settings


def as_toml(settings: dict) -> str:
    def lines(values: dict) -> str:
        return "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())

    return "\n".join(
        "\n".join(f"[[{name}]]\n{lines(row)}" for row in values)
        if isinstance(values, list)
        else f"[{name}]\n{lines(values)}"
        for name, values in settings.items()
    )


def environment(folder: Path, checkout: Path, port: int) -> dict[str, str]:
    """Everything the copy's process is told; nothing is inherited."""
    return {
        "HOME": str(Path.home()),
        "PATH": str(folder / "bin"),
        "LANG": "C.UTF-8",
        "TZ": os.environ.get("TZ", ""),
        "PYTHONPATH": str(checkout / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "TMPDIR": str(folder / "tmp"),
        "XDG_RUNTIME_DIR": str(folder / "run"),
        "XDG_CACHE_HOME": str(folder / "cache"),
        "XDG_DATA_HOME": str(folder / "data"),
        "AGENTDECK_URL": f"http://127.0.0.1:{port}",
        "AGENTDECK_CONFIG": str(folder / "config.toml"),
        "AGENTDECK_GITHUB_CACHE": str(folder / "github_metadata.sqlite3"),
        "AGENTDECK_CODEX_SOCKET": str(folder / "run/codex.sock"),
        "AGENTDECK_SERVICES_SOCKET": str(folder / "run/services.sock"),
    }


def core_environment(folder: Path, model_port: int) -> dict[str, str]:
    """What the new core's trial is told besides: another home, and a model on this computer."""
    return {
        "HOME": str(folder / "home"),
        "CLAUDE_CONFIG_DIR": str(folder / "claude"),
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model_port}",
        "ANTHROPIC_API_KEY": "trial",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


def command(
    name: str,
    folder: Path,
    checkout: Path,
    port: int,
    run: tuple[str, ...] = (sys.executable, "-c", SERVE),
    *,
    also: dict[str, str] | None = None,
    options: tuple[str, ...] = (),
    cwd: Path | None = None,
) -> list[str]:
    fence = {
        "ProtectSystem": "strict",
        "ProtectHome": "read-only",  # "strict" leaves the home folders out
        "ReadWritePaths": f"{folder.resolve()} /tmp",
        "InaccessiblePaths": f"/run/user/{os.getuid()}",
        # One of the copy's own, which stays: Codex keeps its socket there.
        "BindPaths": f"{folder.resolve()}/tmp:/tmp",
        "MemoryMax": "4G",
        "Nice": "10",
    }
    told = environment(folder, checkout, port) | (also or {})
    return [
        *("systemd-run", "--user", "--collect", "--quiet", f"--unit=agentdeck-trial-{name}"),
        *options,
        *(f"--property={key}={value}" for key, value in fence.items()),
        f"--working-directory={cwd or checkout}",
        *("/usr/bin/env", "-i"),
        *(f"{key}={value}" for key, value in told.items() if value),
        *run,
    ]


def prepare(folder: Path, live: AppConfig, port: int, *, empty: bool) -> None:
    folder.mkdir(parents=True, mode=0o700)
    for name in ("bin", "tmp", "run", "cache", "data"):
        (folder / name).mkdir()
    (folder / "bin/git").symlink_to(shutil.which("git", path="/usr/bin:/usr/local/bin"))
    gh = folder / "bin/gh"
    gh.write_text('#!/bin/sh\necho "trial copy: GitHub disabled" >&2\nexit 1\n')
    gh.chmod(0o755)
    settings = trial_config(live, folder, port)
    (folder / "config.toml").write_text(as_toml(settings))
    if not empty:
        staging.copy_sqlite(
            Path(live.history.db_path).expanduser(),
            Path(settings["history"]["db_path"]),
            scrub=staging.SCRUBS,
        )


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def prepare_core(folder: Path, claude: Path, codex: Path) -> None:
    """Turn a prepared empty copy into one for the new core: accounts of its own that
    may start agents' programs, with nothing of the live deck's accounts."""
    settings = tomllib.loads((folder / "config.toml").read_text())
    settings["accounts"] = [
        {"provider": provider, "label": label, "config_dir": str(folder / home)}
        for provider, label, home in (
            ("claude_code", CORE_ACCOUNT, "claude"),
            ("claude_code", SPARE_ACCOUNT, "claude-spare"),
            ("codex", CORE_ACCOUNT, "codex"),
        )
    ]
    settings.setdefault("keyed_workers", {})["persistent_backend"] = True
    settings.setdefault("inject", {})["enabled"] = True
    settings.setdefault("claude_workers", {})["enabled"] = True
    (folder / "config.toml").write_text(as_toml(settings))
    (folder / "home").mkdir()
    (folder / "bin/claude").symlink_to(claude)
    (folder / "codex").mkdir()
    (folder / "claude-spare").mkdir()
    (folder / "bin/codex").symlink_to(codex)
    (folder / "bin/true").symlink_to("/usr/bin/true")  # what a scope is first tried with
    (folder / "bin/python3").symlink_to("/usr/bin/python3")  # Claude's hooks
    systemd = Path(__file__).with_name("trial_systemd.py")
    for name in ("systemd-run", "systemctl"):
        script = folder / "bin" / name
        script.write_text(f'#!/bin/sh\nexec {sys.executable} {systemd} {name} "$@"\n')
        script.chmod(0o755)


def core_chats(folder: Path) -> list[dict]:
    """The chats' records as today's core keeps them, for ``agentdeck core use`` to take over."""
    settings = load_config(folder / "config.toml")
    now = datetime.now(UTC).isoformat()
    workers = []
    Db(Path(settings.history.db_path)).close()  # makes the tables
    with contextlib.closing(sqlite3.connect(settings.history.db_path)) as conn, conn:
        for name in CORE_CHATS:
            session, cwd = str(uuid.uuid4()), folder / "home" / name
            cwd.mkdir()
            conn.execute("INSERT INTO chats VALUES (?, ?)", (name, now))
            key = f"claude_code:{CORE_ACCOUNT}:{session}"
            conn.execute("INSERT INTO chat_legs VALUES (?, 0, ?, ?)", (name, key, now))
            workers.append(
                {"key": name, "cwd": str(cwd), "session_id": session, "role": "primary"}
                | {"model": "claude-haiku-5-5", "session_token": uuid.uuid4().hex}
            )
    state = settings.claude_workers.state_path
    state.mkdir(parents=True, exist_ok=True)
    (state / f"{CORE_ACCOUNT}.json").write_text(json.dumps({"workers": workers}))
    return workers


def codex_chats(folder: Path, threads: list[str]) -> None:
    settings = load_config(folder / "config.toml")
    now = datetime.now(UTC).isoformat()
    with contextlib.closing(sqlite3.connect(settings.history.db_path)) as conn, conn:
        for name, thread in zip(CODEX_CHATS, threads, strict=True):
            conn.execute("INSERT INTO chats VALUES (?, ?)", (name, now))
            key = f"codex:{CORE_ACCOUNT}:{thread}"
            conn.execute("INSERT INTO chat_legs VALUES (?, 0, ?, ?)", (name, key, now))
            # Without these two a chat is never told the rules it lacks.
            conn.execute("INSERT INTO session_tokens VALUES (?, ?, ?)", (f"trial-{name}", key, now))
            conn.execute("INSERT INTO session_roles VALUES (?, 'primary')", (key,))


def start_core(
    name: str, folder: Path, checkout: Path, port: int, claude: Path, codex: Path
) -> dict[str, str]:
    """Everything of the new core's trial but its web part. Returns what that is told too."""
    prepare_core(folder, claude, codex)
    model_port = free_port()
    (folder / "codex/config.toml").write_text(CODEX_CONFIG.format(port=model_port))
    also = core_environment(folder, model_port)

    def line(part: str, *run: str, **more) -> list[str]:
        return command(f"{name}-{part}", folder, checkout, port, run, also=also, **more)

    def run(part: str, *argv: str, **more) -> subprocess.Popen:
        nothing = subprocess.DEVNULL
        return subprocess.Popen(line(part, *argv, **more), stdin=nothing, stdout=nothing)

    model = Path(__file__).with_name("trial_model.py")
    run("model", sys.executable, str(model), str(model_port)).wait()
    wait_for(f"http://127.0.0.1:{model_port}/")
    waits = ("--wait", "--pipe")
    # The chats' first messages, by the program alone, so that each has a log to go on from.
    firsts = [
        run(
            f"chat-{chat['key']}",
            *(str(folder / "bin/claude"), "-p", CORE_CHATS[chat["key"]]),
            *("--session-id", chat["session_id"], "--model", chat["model"]),
            options=waits,
            cwd=Path(chat["cwd"]),
        )
        for chat in core_chats(folder)
    ]
    if any(first.wait() for first in firsts):
        raise SystemExit("a chat could not be made")
    places = [folder / "home" / name for name in CODEX_CHATS]
    for place in places:
        place.mkdir()
    told = [part for chat in zip(places, CODEX_CHATS.values(), strict=True) for part in chat]
    made = line(
        "codex-chats",
        *(sys.executable, "-c", CODEX_FIRST, str(folder / "codex"), *map(str, told)),
        options=waits,
    )
    threads = subprocess.run(made, check=True, capture_output=True, text=True).stdout.split()
    codex_chats(folder, threads)
    chosen = run("choice", sys.executable, "-m", "agentdeck", "core", "use", "new", options=waits)
    if chosen.wait():
        raise SystemExit("the new core could not be chosen")
    # Its agents' programs go on while it is stopped, as they would in scopes of their own.
    options = ("KillMode=process", "Restart=on-failure", "RestartSec=3")
    options = tuple(f"--property={option}" for option in options)
    runner = line("runner", sys.executable, "-c", RUNNER, options=options)
    (folder / "runner.json").write_text(json.dumps(runner))
    today = line("today", sys.executable, "-c", TODAY, options=options)
    (folder / "today.json").write_text(json.dumps(today))
    use = (sys.executable, "-m", "agentdeck", "core", "use")
    (folder / "use.json").write_text(json.dumps(line("use", *use, options=waits)))
    (folder / "web.json").write_text(json.dumps(command(name, folder, checkout, port, also=also)))
    start_runner(folder)
    start_runner(folder, "today")
    return also


def _active(unit: str) -> bool:
    return not subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit]).returncode


def start_runner(folder: Path, part: str = "runner") -> None:
    last = folder / f"{part}.unit"
    if last.exists() and _active(last.read_text()):
        raise SystemExit(f"the {part} runs already")
    # A new unit each time: the last one stays loaded while an agent's program lives on in it.
    unit = f"agentdeck-trial-{folder.name}-{part}-{time.time_ns()}"
    line = json.loads((folder / f"{part}.json").read_text())
    line = [f"--unit={unit}" if part.startswith("--unit=") else part for part in line]
    subprocess.run(line, check=True, stdout=subprocess.DEVNULL)
    (folder / f"{part}.unit").write_text(unit)


def stop_runner(folder: Path, part: str = "runner") -> None:
    unit = (folder / f"{part}.unit").read_text()
    subprocess.run(["systemctl", "--user", "stop", unit], check=False)


def use(folder: Path, core: str) -> None:
    """The steps of ``docs/staging.md``: stop all three, choose, start them again."""
    web = json.loads((folder / "web.json").read_text())
    subprocess.run(["systemctl", "--user", "stop", f"agentdeck-trial-{folder.name}"], check=False)
    stop_runner(folder)
    stop_runner(folder, "today")
    try:
        subprocess.run([*json.loads((folder / "use.json").read_text()), core], check=True)
    finally:  # whichever core is chosen now
        start_runner(folder)  # it ends at once while today's core is the chosen one
        start_runner(folder, "today")
        subprocess.run(web, check=True)
    wait_for(f"http://127.0.0.1:{load_config(folder / 'config.toml').server.port}/healthz")


def wait_for(address: str, unit: str = "") -> bool:
    for _ in range(90):
        if unit and not _active(unit):
            return False
        try:
            urllib.request.urlopen(address, timeout=5).close()
            return True
        except OSError:
            time.sleep(1)
    return False


def start(name: str, checkout: Path, port: int, *, empty: bool, core: bool = False) -> None:
    folder = TRIALS / name
    if folder.exists():
        raise SystemExit(f"{name} exists already; stop it first")
    prepare(folder, load_config(staging.PROD_CONFIG), port, empty=empty or core)
    also = {}
    if core:
        programs = [
            Path(shutil.which(program, path=str(Path.home() / ".local/bin")) or "").resolve()
            for program in ("claude", "codex")
        ]
        also = start_core(name, folder, checkout, port, *programs)
    subprocess.run(command(name, folder, checkout, port, also=also), check=True)
    unit = f"agentdeck-trial-{name}"
    # An answer alone may be another program's, which took the port first.
    if not wait_for(f"http://127.0.0.1:{port}/healthz", unit) or not _active(unit):
        raise SystemExit(f"it did not start. Its last words:\n{staging.last_words(unit)}")
    look_hourly()
    subprocess.run(
        ["tailscale", "serve", "--bg", f"--https={port}", f"http://127.0.0.1:{port}"], check=True
    )
    print(f"Running on http://127.0.0.1:{port}, and on this host's tailnet name with :{port}")


def port_of(folder: Path) -> int | None:
    """None: it failed before it had settings."""
    with contextlib.suppress(OSError, ValueError):
        return load_config(folder / "config.toml").server.port
    return None


def stop(name: str) -> None:
    folder = TRIALS / name
    if not folder.is_dir():
        raise SystemExit(f"no trial copy {name}")
    if port := port_of(folder):
        subprocess.run(["tailscale", "serve", f"--https={port}", "off"], check=False)
    unit = f"agentdeck-trial-{name}"
    # By name and not from its files, which a start that failed early did not write.
    units = [unit, f"{unit}-model", f"{unit}-runner-[0-9]*", f"{unit}-today-[0-9]*"]
    # One by one: systemd stops none of a list that names one it does not have.
    for each in units:
        subprocess.run(["systemctl", "--user", "stop", each], check=False)
    if _active(unit):
        raise SystemExit(f"{name} still runs, so its files stay")
    for label in (CORE_ACCOUNT, SPARE_ACCOUNT):
        for holders in folder.rglob(f"{label}.holders.json"):
            for holder in HolderStore(holders).load().values():
                kill_holder(holder)
    for service in (folder / "run").glob("agentdeck-codex-app-server-*.json"):
        with contextlib.suppress(ProcessLookupError):
            os.kill(json.loads(service.read_text())["service"], signal.SIGTERM)
        # It takes this file away as the last thing: until then Codex writes in the folder.
        until = time.monotonic() + 15
        while service.exists() and time.monotonic() < until:
            time.sleep(0.05)
    shutil.rmtree(folder)
    print(f"Stopped {name} and deleted {folder}")


def in_use(folder: Path) -> str | None:
    """Why a copy is not to be ended now. What cannot be read counts as use."""
    if (folder / KEPT).exists():
        return "kept on purpose"
    port = port_of(folder)
    if port is None:
        return None  # it never ran
    unit = f"agentdeck-trial-{folder.name}"
    opened = subprocess.run(
        ["ss", "-Htn", "state", "established", f"sport = :{port}"], capture_output=True, text=True
    )
    if opened.returncode or opened.stdout.strip():
        return "a page is open"
    asked = subprocess.run(
        ["journalctl", "--user", "-u", unit, "--since", f"-{QUIET_H}h", "--no-pager", "-o", "cat"]
        + ["-n", "1", "--grep", r'"(GET|POST|PUT|PATCH|DELETE) /'],
        capture_output=True,
        text=True,
    )
    # 1 is journalctl's "nothing matched".
    if asked.returncode not in (0, 1) or '"' in asked.stdout:
        return f"used in the last {QUIET_H} hours"
    try:
        db = Path(load_config(folder / "config.toml").history.db_path)
        if db.exists():  # `agents_at_work` takes a damaged or locked one for nobody at work
            with contextlib.closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        working = staging.agents_at_work(db, None)
    except Exception as exc:  # noqa: BLE001 - whatever it is, it is not known to be idle
        return f"its state cannot be read: {exc}"
    return working


def rows() -> list[tuple[str, float, str | None]]:
    """Every copy, its age in days, and why it stays."""
    now = time.time()
    # `bin` is made with the copy and never written again.
    made = {p.name: (p / "bin" if (p / "bin").exists() else p) for p in TRIALS.glob("*/")}
    return [
        (name, (now - path.stat().st_mtime) / 86400, in_use(TRIALS / name))
        for name, path in sorted(made.items())
    ]


def show() -> None:
    for name, age, why in rows():
        ends = f"stays: {why}" if why else f"ends after {MOST_DAYS} days"
        print(f"{name}: {age:.1f} days old, port {port_of(TRIALS / name)}, {ends}")
    look_hourly()


def sweep() -> None:
    for name, age, why in rows():
        if age > MOST_DAYS and why is None:
            stop(name)
    if not any(TRIALS.glob("*/")):
        subprocess.run(["systemctl", "--user", "stop", f"{LOOK}.timer"], check=False)


def look_hourly() -> None:
    """From the live checkout: the one a copy was started from may be gone by then."""
    if not any(TRIALS.glob("*/")) or _active(f"{LOOK}.timer"):
        return
    script = staging.PROD_CHECKOUT / "scripts/trial_copy.py"
    subprocess.run(
        ["systemd-run", "--user", "--quiet", f"--unit={LOOK}", "--on-active=1h"]
        + ["--on-unit-active=1h", str(staging.PROD_CHECKOUT / ".venv/bin/python")]
        + [str(script), "sweep"],
        check=False,
    )


ACTIONS = ("start", "stop", "runner-stop", "runner-start", "use-old", "use-new", "keep")
ALL = ("list", "sweep")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=(*ACTIONS, *ALL))
    parser.add_argument("name", nargs="?", default="")
    parser.add_argument("--checkout", type=Path, default=REPO)
    parser.add_argument("--port", type=int, default=0, help="default: a free one")
    parser.add_argument("--empty", action="store_true", help="no copy of the live database")
    parser.add_argument("--core", action="store_true", help="the new core, with its own chats")
    args = parser.parse_args()
    if args.action in ALL:
        return show() if args.action == "list" else sweep()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", args.name):
        parser.error("a name is small letters, digits and dashes")
    if args.action == "stop":
        stop(args.name)
    elif args.action == "keep":
        if not (TRIALS / args.name).is_dir():
            raise SystemExit(f"no trial copy {args.name}")
        (TRIALS / args.name / KEPT).touch()
        print(f"{args.name} stays until you stop it")
    elif args.action == "runner-stop":
        stop_runner(TRIALS / args.name)
    elif args.action == "runner-start":
        start_runner(TRIALS / args.name)
    elif args.action.startswith("use-"):
        use(TRIALS / args.name, args.action.removeprefix("use-"))
    else:
        port, checkout = args.port or free_port(), args.checkout.resolve()
        start(args.name, checkout, port, empty=args.empty, core=args.core)


if __name__ == "__main__":
    main()
