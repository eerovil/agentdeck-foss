"""The newest Android app build, for the Settings download link (#4908).

`scripts/android_autobuild.py` builds the app (android/, #4860) after a deploy whose
live web commit changed android/, and leaves its results in one folder outside any
worktree. This module only reads that folder; it never builds or writes.

`latest.json` names the current APK. The build writes the APK first and
`latest.json` last, each by rename, so the file it names is always complete. The
previous APK stays one generation, so a download already under way finishes.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

#: Redirected in tests, so a page rendered by a test never shows this host's build.
APK_DIR_ENV = "AGENTDECK_ANDROID_APK"
APK_MEDIA_TYPE = "application/vnd.android.package-archive"


def apk_dir() -> Path:
    configured = os.environ.get(APK_DIR_ENV)
    if configured:
        return Path(configured).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(data_home).expanduser() / "agentdeck" / "android-apk"


@dataclass(frozen=True)
class AndroidBuild:
    path: Path
    version_name: str
    version_code: int
    built_at: str
    commit: str
    # This build tells the page its version code (#6184); one that tells none is older.
    tells_version: bool = False

    @property
    def download_name(self) -> str:
        return f"agentdeck-{self.version_name}.apk"


@dataclass(frozen=True)
class AndroidAppStatus:
    latest: AndroidBuild | None
    # Set only when a build newer than `latest` failed, or none was ever made.
    failed_at: str = ""
    # Why no build is starting (no address set), in the owner's words.
    waiting: str = ""


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def latest_build(folder: Path | None = None) -> AndroidBuild | None:
    folder = folder or apk_dir()
    data = _read(folder / "latest.json")
    name = data.get("file")
    # Only a plain file name in this folder is ever served.
    if (
        not isinstance(name, str)
        or not name.endswith(".apk")
        or "/" in name
        or name.startswith(".")
    ):
        return None
    path = folder / name
    if not path.is_file():
        return None
    try:
        code = int(data.get("version_code") or 0)
    except (TypeError, ValueError):
        code = 0
    return AndroidBuild(
        path=path,
        version_name=str(data.get("version_name") or code),
        version_code=code,
        built_at=str(data.get("built_at") or ""),
        commit=str(data.get("commit") or ""),
        tells_version=data.get("tells_version") is True,
    )


def android_app_status(folder: Path | None = None) -> AndroidAppStatus:
    folder = folder or apk_dir()
    latest = latest_build(folder)
    failed = _read(folder / "failed.json")
    current = _read(folder / "latest.json")
    failed_at = ""
    # A failure for another android/ tree or another address than the APK served.
    built = (current.get("android_commit"), current.get("deck_url"))
    if failed and (failed.get("android_commit"), failed.get("deck_url")) != built:
        failed_at = str(failed.get("at") or "")
    waiting = _read(folder / "waiting.json")
    return AndroidAppStatus(
        latest=latest,
        failed_at=failed_at,
        waiting=str(waiting.get("reason") or "") if waiting else "",
    )
