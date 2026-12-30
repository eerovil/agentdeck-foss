"""Start a throwaway copy of the deck from any checkout, to try a change on a phone (#6604).

    ~/agentdeck/.venv/bin/python scripts/trial_copy.py start <name> [--checkout DIR] [--empty]
    ~/agentdeck/.venv/bin/python scripts/trial_copy.py stop <name>    # and delete its folder

It shows the real chats and a copy of the live database (``--empty``: none), and can change
nothing outside its own folder. All of that is set before its first start: its address,
database, port and folders are its own, its environment starts empty (the user manager's names
the live deck), the rest of the disk is read-only, ``/run/user`` with the live deck's and
podman's sockets is hidden, and the only programs it finds are git and a ``gh`` that refuses.
A Send is refused. To check every Work on production's state, use ``scripts/staging.sh``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from agentdeck import staging  # noqa: E402
from agentdeck.config import AppConfig, load_config  # noqa: E402

TRIALS = Path.home() / ".local/share/agentdeck-trials"
#: Runs the checkout's deck without ``agentdeck``'s own start, which adds ~/.local/bin to PATH.
#: It first makes sure the fence is there: a setting systemd ignores gives no error.
SERVE = (
    f"import os, sys; os.access({str(staging.DATA)!r}, os.W_OK) and"
    " sys.exit('the live folder is writable: not starting');"
    " import uvicorn; from agentdeck.app import create_app;"
    " from agentdeck.config import load_config; c = load_config();"
    " uvicorn.run(create_app(c), host=c.server.bind, port=c.server.port,"
    " timeout_graceful_shutdown=2)"
)


def trial_config(live: AppConfig, folder: Path, port: int) -> dict:
    """The copy's settings: the defaults, where nothing acts, with every path in ``folder``."""
    settings: dict = {
        "server": {"bind": "127.0.0.1", "port": port},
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


def command(name: str, folder: Path, checkout: Path, port: int) -> list[str]:
    fence = {
        "ProtectSystem": "strict",
        "ProtectHome": "read-only",  # "strict" leaves the home folders out
        "ReadWritePaths": folder.resolve(),
        "InaccessiblePaths": f"/run/user/{os.getuid()}",
        "PrivateTmp": "yes",
        "MemoryMax": "4G",
        "Nice": "10",
    }
    return [
        *("systemd-run", "--user", "--collect", "--quiet", f"--unit=agentdeck-trial-{name}"),
        *(f"--property={key}={value}" for key, value in fence.items()),
        f"--working-directory={checkout}",
        *("/usr/bin/env", "-i"),
        *(f"{key}={value}" for key, value in environment(folder, checkout, port).items() if value),
        *(sys.executable, "-c", SERVE),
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
            scrub=staging.SCRUBBED_TABLES,
        )


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def start(name: str, checkout: Path, port: int, *, empty: bool) -> None:
    folder = TRIALS / name
    if folder.exists():
        raise SystemExit(f"{name} exists already; stop it first")
    prepare(folder, load_config(staging.PROD_CONFIG), port, empty=empty)
    subprocess.run(command(name, folder, checkout, port), check=True)
    for _ in range(90):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5).close()
            break
        except OSError:
            time.sleep(1)
    else:
        raise SystemExit(f"no answer: journalctl --user-unit agentdeck-trial-{name}")
    subprocess.run(
        ["tailscale", "serve", "--bg", f"--https={port}", f"http://127.0.0.1:{port}"], check=True
    )
    print(f"Running on http://127.0.0.1:{port}, and on this host's tailnet name with :{port}")


def stop(name: str) -> None:
    folder = TRIALS / name
    if not folder.is_dir():
        raise SystemExit(f"no trial copy {name}")
    port = load_config(folder / "config.toml").server.port
    subprocess.run(["tailscale", "serve", f"--https={port}", "off"], check=False)
    subprocess.run(["systemctl", "--user", "stop", f"agentdeck-trial-{name}"], check=False)
    shutil.rmtree(folder)
    print(f"Stopped {name} and deleted {folder}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("name")
    parser.add_argument("--checkout", type=Path, default=REPO)
    parser.add_argument("--port", type=int, default=0, help="default: a free one")
    parser.add_argument("--empty", action="store_true", help="no copy of the live database")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", args.name):
        parser.error("a name is small letters, digits and dashes")
    if args.action == "stop":
        stop(args.name)
    else:
        start(args.name, args.checkout.resolve(), args.port or free_port(), empty=args.empty)


if __name__ == "__main__":
    main()
