#!/usr/bin/env python3
"""Build the Android app (android/, #4860) for the Settings download link (#4908).

    android_autobuild.py check --repo <checkout> --commit <live web sha>
    android_autobuild.py build --repo <checkout> --commit <sha> --android-commit <sha> --attempt <n>
    android_autobuild.py set-url <deck URL>

`check` runs on every deploy tick, quiet or not (scripts/deploy-live.sh), and only
decides. It starts `build` in its own systemd unit, `agentdeck-android-build`, and
returns at once, so a 2-4 minute build never holds up the web deploy. The fixed
unit name allows one build at a time. It builds from the commit the live web runs,
not from origin/master, so the APK offered never runs ahead of the page it shows.

A build is owed when the newest commit touching android/ in that web commit is not
the one the current APK was built from. Nothing starts without the signing key
(a host that never built by hand builds nothing) or the app's address. The
address is only ever what an operator set with `set-url`: never the address a
request arrived on (any caller can set that), and never a hand test build's.

A build that ran and failed, or never finished (killed, timed out, a reboot), is
tried again 30 minutes later, then 2 hours later, then not until a newer commit
touches android/. Results go to one folder, outside any worktree, that the web
reads (src/agentdeck/android_apk.py): the APK, then `latest.json` naming it.

Standard library only: the deploy runs it with the system python3.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

UNIT = "agentdeck-android-build"
MAX_ATTEMPTS = 3
# The wait before the second and the third attempt at one android/ commit.
RETRY_AFTER = {1: dt.timedelta(minutes=30), 2: dt.timedelta(hours=2)}
BUILD_SECONDS_MAX = 1800
KEEP_LOG_LINES = 20


def _data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser()


def apk_dir() -> Path:
    configured = os.environ.get("AGENTDECK_ANDROID_APK")
    return (
        Path(configured).expanduser() if configured else _data_home() / "agentdeck" / "android-apk"
    )


def keys_dir() -> Path:
    configured = os.environ.get("AGENTDECK_ANDROID_KEYS")
    return Path(configured).expanduser() if configured else _data_home() / "agentdeck" / "android"


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(path)


def unlink(path: Path) -> None:
    path.unlink(missing_ok=True)


def parse_time(value: object) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None


# --- the address --------------------------------------------------------------


def normalize_url(value: str) -> str:
    """A deck address a phone can reach, or nothing: http(s), a host, not loopback,
    no user name or password."""
    try:
        parts = urlsplit(value.strip())
        # A port that is not a number, or out of range, raises here too (review of #4913).
        parts.port  # noqa: B018
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    # A user name or password would be baked into an APK anyone can download
    # (review of #4913). The pin file is read through here too, so a hand-written
    # one is refused the same way.
    if parts.username is not None or parts.password is not None:
        return ""
    host = parts.hostname.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if host == "localhost" or host.endswith(".localhost"):
            return ""
    else:
        if address.is_loopback or address.is_unspecified:
            return ""
    # The path stays: a deck served under one opens there (helper checks on #4913).
    return f"{parts.scheme}://{parts.netloc}{parts.path or '/'}"


def release_url(folder: Path) -> str:
    try:
        return normalize_url((folder / "deck-url").read_text(encoding="utf-8"))
    except OSError:
        return ""


def set_url(value: str, folder: Path) -> int:
    url = normalize_url(value)
    if not url:
        print(
            "refused: give the deck's address the phone uses, http(s):// and not loopback",
            file=sys.stderr,
        )
        return 2
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = folder / ".deck-url.tmp"
    tmp.write_text(url + "\n", encoding="utf-8")
    tmp.replace(folder / "deck-url")
    unlink(folder / "waiting.json")
    print(f"automatic Android builds now open {url}")
    return 0


# --- deciding -----------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def unit_active() -> bool:
    return (
        subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", f"{UNIT}.service"], check=False
        ).returncode
        == 0
    )


def spawn_unit(repo: Path, commit: str, android_commit: str, attempt: int) -> None:
    subprocess.run(
        [
            "systemd-run",
            "--user",
            "--quiet",
            "--collect",
            f"--unit={UNIT}",
            f"--property=RuntimeMaxSec={BUILD_SECONDS_MAX}",
            f"--working-directory={apk_dir()}",
            f"--setenv=PATH={os.environ.get('PATH', '/usr/bin:/bin')}",
            f"--setenv=HOME={Path.home()}",
            # The unit does not inherit this process's environment: hand it the very
            # folders `check` looked in, so it signs with the key `check` found.
            f"--setenv=AGENTDECK_ANDROID_KEYS={keys_dir()}",
            f"--setenv=AGENTDECK_ANDROID_APK={apk_dir()}",
            sys.executable,
            "-I",
            str(Path(__file__).resolve()),
            "build",
            f"--repo={repo}",
            f"--commit={commit}",
            f"--android-commit={android_commit}",
            f"--attempt={attempt}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )


def same_build(record: dict, android_commit: str, url: str) -> bool:
    """Whether a build record is for this android/ tree *and* this address.

    The address is part of what a build makes: after `set-url` the current APK
    opens the old host, so it is owed again, and the attempts at the old address
    say nothing about the new one (review of #4913).
    """
    return record.get("android_commit") == android_commit and record.get("deck_url") == url


def check(
    repo: Path,
    commit: str,
    *,
    folder: Path,
    keys: Path,
    now: dt.datetime,
    active: Callable[[], bool] = unit_active,
    spawn: Callable[[Path, str, str, int], None] = spawn_unit,
) -> str:
    """Start a build when one is owed. Returns a line for the deploy log, or ""."""
    if not (keys / "release.jks").is_file():
        return ""
    android_commit = git(repo, "log", "-1", "--format=%H", commit, "--", "android/")
    if not android_commit:
        return ""
    url = release_url(folder)
    latest = read_json(folder / "latest.json")
    if same_build(latest, android_commit, url) or (
        not url and latest.get("android_commit") == android_commit
    ):
        return ""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not url:
        reason = (
            "No address set for the app: run scripts/android_autobuild.py set-url <deck URL> once."
        )
        waiting = folder / "waiting.json"
        if read_json(waiting).get("android_commit") == android_commit:
            return ""
        write_json(waiting, {"android_commit": android_commit, "reason": reason})
        return (
            f"android build for {android_commit[:12]} waits: no address set"
            " (android_autobuild.py set-url)"
        )
    if active():
        return ""
    started = folder / "started.json"
    failed_path = folder / "failed.json"
    unfinished = read_json(started)
    if unfinished:
        # Not running, yet it never wrote a result: killed, timed out, a reboot, or
        # a unit that never started. Counts as a failed attempt.
        write_json(
            failed_path,
            {
                "android_commit": unfinished.get("android_commit"),
                "commit": unfinished.get("commit"),
                "deck_url": unfinished.get("deck_url"),
                "attempts": int(unfinished.get("attempt") or 1),
                "at": now.isoformat(),
                "exit": "did not finish",
            },
        )
        unlink(started)
    failed = read_json(failed_path)
    attempts = int(failed.get("attempts") or 0) if same_build(failed, android_commit, url) else 0
    if attempts >= MAX_ATTEMPTS:
        return ""
    if attempts:
        at = parse_time(failed.get("at"))
        if at is not None and now < at + RETRY_AFTER[attempts]:
            return ""
    attempt = attempts + 1
    # Written before the unit starts, so a unit that never starts counts too.
    write_json(
        started,
        {
            "android_commit": android_commit,
            "deck_url": url,
            "commit": commit,
            "attempt": attempt,
            "at": now.isoformat(),
        },
    )
    try:
        spawn(repo, commit, android_commit, attempt)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        return f"android build for {android_commit[:12]} could not start: {detail.strip()[:200]}"
    return (
        f"android build started for {commit[:12]}"
        f" (android/ at {android_commit[:12]}, attempt {attempt})"
    )


# --- building -----------------------------------------------------------------


def export_tree(repo: Path, commit: str, work: Path) -> None:
    archive = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "archive",
            "--format=tar",
            commit,
            "android",
            "scripts/build-android.sh",
        ],
        check=True,
        capture_output=True,
    ).stdout
    import io

    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(work, filter="data")


def prune(folder: Path, keep: set[str]) -> None:
    for path in folder.iterdir():
        if path.name.endswith(".apk.tmp") or (path.suffix == ".apk" and path.name not in keep):
            unlink(path)


def build(
    repo: Path,
    commit: str,
    android_commit: str,
    attempt: int,
    *,
    folder: Path,
    keys: Path,
    run_build: Callable[[list[str], dict[str, str], Path], tuple[int, str]] | None = None,
) -> int:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    started_at = now_utc()
    url = release_url(folder)
    write_json(
        folder / "started.json",
        {
            "android_commit": android_commit,
            "deck_url": url,
            "commit": commit,
            "attempt": attempt,
            "at": started_at.isoformat(),
        },
    )
    previous = read_json(folder / "latest.json").get("file")
    prune(folder, {name for name in [previous] if isinstance(name, str)})
    work = folder / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    count = int(git(repo, "rev-list", "--count", commit))
    name = f"{count}-{commit[:12]}"
    # build-android.sh picks the version code itself, under the lock it shares
    # with hand builds, so a later-finishing build never carries a lower one
    # (review of #4913). The code is a build's clock, not its commit count: a
    # hand build from a branch ahead of master must not outrank the next APK.
    tmp = folder / "agentdeck-build.apk.tmp"
    code_file = work / "version-code"
    status, output = 1, ""
    try:
        if not url:
            raise RuntimeError("no address set (android_autobuild.py set-url)")
        if not (keys / "release.jks").is_file():
            # build-android.sh would make a new key, and Android refuses an update
            # signed with another one.
            raise RuntimeError(f"no signing key in {keys}")
        export_tree(repo, commit, work)
        command = [
            "bash",
            str(work / "scripts" / "build-android.sh"),
            url,
            "--src",
            str(work / "android"),
            "--out",
            str(tmp),
            "--version-name",
            name,
            "--code-out",
            str(code_file),
        ]
        env = {**os.environ, "AGENTDECK_ANDROID_KEYS": str(keys)}
        status, output = (run_build or _run_build)(command, env, work)
    except (OSError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        status, output = 1, str(exc)
    code = 0
    if status == 0 and tmp.is_file():
        try:
            code = int(code_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            status, output = 1, "the build did not say its version code"
    if status == 0 and code > 0:
        final = folder / f"agentdeck-{code}.apk"
        tmp.replace(final)
        write_json(
            folder / "latest.json",
            {
                "file": final.name,
                "version_code": code,
                "version_name": name,
                "commit": commit,
                "android_commit": android_commit,
                "built_at": now_utc().isoformat(),
                "deck_url": url,
                # The app tells the page its version code (#6184), so an app that
                # tells none is older than this build.
                "tells_version": True,
            },
        )
        for leftover in ("failed.json", "waiting.json", "started.json"):
            unlink(folder / leftover)
        prune(folder, {final.name} | ({previous} if isinstance(previous, str) else set()))
        shutil.rmtree(work, ignore_errors=True)
        print(f"built {final} ({name})")
        return 0
    unlink(tmp)
    write_json(
        folder / "failed.json",
        {
            "android_commit": android_commit,
            "deck_url": url,
            "commit": commit,
            "attempts": attempt,
            "at": now_utc().isoformat(),
            "exit": status,
            "log": output.splitlines()[-KEEP_LOG_LINES:],
        },
    )
    unlink(folder / "started.json")
    shutil.rmtree(work, ignore_errors=True)
    print(f"android build failed (exit {status}, attempt {attempt})", file=sys.stderr)
    return 1


def _run_build(command: list[str], env: dict[str, str], cwd: Path) -> tuple[int, str]:
    lines: list[str] = []
    with subprocess.Popen(
        command, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)  # to the unit's journal
            lines.append(line.rstrip("\n"))
            del lines[:-200]
    return process.returncode, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "build"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--repo", required=True, type=Path)
        cmd.add_argument("--commit", required=True)
        if name == "build":
            cmd.add_argument("--android-commit", required=True)
            cmd.add_argument("--attempt", required=True, type=int)
    seturl = sub.add_parser("set-url")
    seturl.add_argument("url")
    args = parser.parse_args(argv)
    if args.command == "set-url":
        return set_url(args.url, apk_dir())
    if args.command == "check":
        line = check(args.repo, args.commit, folder=apk_dir(), keys=keys_dir(), now=now_utc())
        if line:
            print(line)
        return 0
    return build(
        args.repo, args.commit, args.android_commit, args.attempt, folder=apk_dir(), keys=keys_dir()
    )


if __name__ == "__main__":
    raise SystemExit(main())
