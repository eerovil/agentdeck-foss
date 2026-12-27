"""The Android app built by the deploy timer and linked from Settings (#4908)."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import time
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "android_autobuild.py"
_spec = spec_from_file_location("android_autobuild", SCRIPT)
autobuild = module_from_spec(_spec)
_spec.loader.exec_module(autobuild)

URL = "https://deck.example.net/deck/"
NOW = dt.datetime(2026, 11, 30, 12, 0, tzinfo=dt.UTC)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def host(tmp_path):
    """A checkout whose second commit touches android/ and third does not, a signing
    key, an empty build folder and an address set."""
    repo = tmp_path / "repo"
    (repo / "android").mkdir(parents=True)
    (repo / "scripts").mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "README").write_text("x")
    (repo / "scripts" / "build-android.sh").write_text("#!/bin/sh\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    (repo / "android" / "app.kt").write_text("v1")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two")
    android = _git(repo, "rev-parse", "HEAD")
    (repo / "README").write_text("y")
    _git(repo, "commit", "-qam", "three")
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "release.jks").write_text("key")
    folder = tmp_path / "apk"
    assert autobuild.set_url("https://deck.example.net/deck/?q=1", folder) == 0
    spawned: list[tuple] = []
    state = {"active": False}

    def check(now=NOW):
        return autobuild.check(
            repo,
            _git(repo, "rev-parse", "HEAD"),
            folder=folder,
            keys=keys,
            now=now,
            active=lambda: state["active"],
            spawn=lambda *args: spawned.append(args),
        )

    return dt, repo, android, keys, folder, spawned, state, check


def test_a_build_starts_for_the_newest_android_commit_once_then_waits_on_the_running_unit(host):
    _, repo, android, _, folder, spawned, state, check = host

    line = check()
    assert "android build started" in line and "attempt 1" in line
    assert spawned == [(repo, _git(repo, "rev-parse", "HEAD"), android, 1)]
    # The fixed unit is running: no second build on the next tick, and no log line.
    state["active"] = True
    assert check() == ""
    assert len(spawned) == 1


def test_nothing_starts_without_the_key_or_with_the_apk_already_current(host):
    _, _, android, keys, folder, spawned, _, check = host

    (keys / "release.jks").unlink()
    assert check() == "" and not spawned
    (keys / "release.jks").write_text("key")
    autobuild.write_json(
        folder / "latest.json", {"android_commit": android, "deck_url": URL, "file": "a.apk"}
    )
    assert check() == "" and not spawned


def test_no_address_waits_without_counting_an_attempt_and_logs_once(host):
    _, _, _, _, folder, spawned, _, check = host

    (folder / "deck-url").unlink()
    assert "waits: no address set" in check()
    assert check() == ""  # said once, not every tick
    assert "set-url" in json.loads((folder / "waiting.json").read_text())["reason"]
    assert not spawned and not (folder / "failed.json").exists()
    assert autobuild.set_url("https://deck.example.net", folder) == 0
    assert "attempt 1" in check()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8756",
        "http://localhost:8000/",
        "https://[::1]/",
        "ftp://deck",
        "deck",
        "https://user:password@deck.example/",
        "https://user@deck.example/",
        "https://[bad/",
        "https://deck.example:bad/",
        "https://deck.example:99999/",
    ],
)
def test_set_url_refuses_an_address_another_phone_cannot_reach(tmp_path, url):
    assert autobuild.set_url(url, tmp_path) == 2
    assert not (tmp_path / "deck-url").exists()


def test_a_failed_or_unfinished_build_is_retried_twice_with_waits_then_stops(host):
    _, _, android, _, folder, spawned, _, check = host

    assert "attempt 1" in check()
    # The unit died without a result: the next tick counts it as a failed attempt.
    assert check() == ""
    assert json.loads((folder / "failed.json").read_text())["attempts"] == 1
    assert check(NOW + dt.timedelta(minutes=29)) == ""
    assert "attempt 2" in check(NOW + dt.timedelta(minutes=31))
    autobuild.write_json(
        folder / "failed.json",
        {
            "android_commit": android,
            "deck_url": URL,
            "attempts": 2,
            "at": NOW.isoformat(),
            "exit": 1,
        },
    )
    (folder / "started.json").unlink()
    assert check(NOW + dt.timedelta(minutes=119)) == ""
    assert "attempt 3" in check(NOW + dt.timedelta(minutes=121))
    autobuild.write_json(
        folder / "failed.json",
        {
            "android_commit": android,
            "deck_url": URL,
            "attempts": 3,
            "at": NOW.isoformat(),
            "exit": 1,
        },
    )
    (folder / "started.json").unlink()
    assert check(NOW + dt.timedelta(days=3)) == ""
    assert len(spawned) == 3


def test_a_new_android_commit_starts_over_after_three_failures(host):
    _, repo, android, _, folder, spawned, _, check = host

    autobuild.write_json(
        folder / "failed.json",
        {
            "android_commit": android,
            "deck_url": URL,
            "attempts": 3,
            "at": NOW.isoformat(),
            "exit": 1,
        },
    )
    assert check() == ""
    (repo / "android" / "app.kt").write_text("v2")
    _git(repo, "commit", "-qam", "four")
    assert "attempt 1" in check()


def test_a_build_publishes_the_apk_before_naming_it_and_keeps_one_previous(host):
    _, repo, android, keys, folder, _, _, _ = host
    commit = _git(repo, "rev-parse", "HEAD")
    seen: list[list[str]] = []

    def fake_build(command, env, cwd):
        seen.append(command)
        assert env["AGENTDECK_ANDROID_KEYS"] == str(keys)
        assert (cwd / "android" / "app.kt").read_text() == "v1"  # the exported tree
        Path(command[command.index("--out") + 1]).write_bytes(b"apk")
        Path(command[command.index("--code-out") + 1]).write_text("480500\n")
        return 0, "ok"

    (folder / "agentdeck-1.apk").write_bytes(b"old")
    (folder / "agentdeck-2.apk").write_bytes(b"older")
    autobuild.write_json(folder / "latest.json", {"file": "agentdeck-1.apk", "android_commit": "x"})
    autobuild.write_json(folder / "failed.json", {"android_commit": android, "attempts": 1})
    assert (
        autobuild.build(repo, commit, android, 2, folder=folder, keys=keys, run_build=fake_build)
        == 0
    )

    latest = json.loads((folder / "latest.json").read_text())
    # The version is the one build-android.sh picked under its lock, not the
    # commit count (3), so a hand build from a branch ahead never outranks it.
    code = latest["version_code"]
    assert code == 480500 and latest["file"] == f"agentdeck-{code}.apk"
    assert "--version-code" not in seen[0]
    assert latest["version_name"] == f"3-{commit[:12]}"
    assert latest["tells_version"] is True  # #6184: an app that tells no version is older
    # A deck served under a path opens there; the query is dropped.
    assert latest["deck_url"] == "https://deck.example.net/deck/"
    assert seen[0][2] == "https://deck.example.net/deck/"
    assert sorted(p.name for p in folder.glob("*.apk")) == [
        "agentdeck-1.apk",
        f"agentdeck-{code}.apk",
    ]
    assert not (folder / "failed.json").exists() and not (folder / "started.json").exists()
    assert not (folder / "work").exists()


def test_a_failed_build_keeps_the_old_apk_and_records_the_attempt(host):
    _, repo, android, keys, folder, _, _, _ = host
    commit = _git(repo, "rev-parse", "HEAD")
    (folder / "agentdeck-1.apk").write_bytes(b"old")
    autobuild.write_json(folder / "latest.json", {"file": "agentdeck-1.apk", "android_commit": "x"})

    def broken(command, env, cwd):
        Path(command[command.index("--out") + 1]).write_bytes(b"half")
        return 1, "line\n" * 50 + "gradle: download failed"

    assert (
        autobuild.build(repo, commit, android, 2, folder=folder, keys=keys, run_build=broken) == 1
    )
    failed = json.loads((folder / "failed.json").read_text())
    assert failed["attempts"] == 2 and failed["android_commit"] == android
    assert failed["log"][-1] == "gradle: download failed" and len(failed["log"]) == 20
    assert json.loads((folder / "latest.json").read_text())["file"] == "agentdeck-1.apk"
    assert not list(folder.glob("*.tmp"))

    def silent(command, env, cwd):  # an APK, but no version code to publish it under
        Path(command[command.index("--out") + 1]).write_bytes(b"apk")
        return 0, "ok"

    assert (
        autobuild.build(repo, commit, android, 3, folder=folder, keys=keys, run_build=silent) == 1
    )
    assert json.loads((folder / "latest.json").read_text())["file"] == "agentdeck-1.apk"
    assert "version code" in json.loads((folder / "failed.json").read_text())["log"][-1]


def test_settings_links_the_newest_build_and_the_link_serves_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_web import _app_with_state

    from agentdeck.android_apk import APK_DIR_ENV

    folder = tmp_path / "apk-web"
    folder.mkdir()
    monkeypatch.setenv(APK_DIR_ENV, str(folder))
    client = TestClient(_app_with_state(tmp_path))

    empty = client.get("/settings")
    assert "No Android app has been built on this deck yet." in empty.text
    assert "data-android-app-download" not in empty.text
    assert client.get("/android/agentdeck.apk").status_code == 404
    assert client.get("/android/latest").json() == {"version_code": 0, "tells_version": False}

    (folder / "agentdeck-7.apk").write_bytes(b"PK-apk")
    (folder / "key.jks").write_bytes(b"never")
    (folder / "latest.json").write_text(
        json.dumps(
            {
                "file": "agentdeck-7.apk",
                "version_code": 7,
                "version_name": "7-abc",
                "built_at": "2026-11-30T10:05:00+00:00",
                "android_commit": "a1",
            }
        )
    )
    (folder / "failed.json").write_text(
        json.dumps({"android_commit": "a2", "at": "2026-11-30T11:00:00"})
    )
    page = client.get("/settings")
    assert '<a href="/android/agentdeck.apk" download="agentdeck-7-abc.apk"' in page.text
    assert "Version 7-abc, built" in page.text and "2026-11-30 10:05 UTC" in page.text
    assert "The newest build failed at 2026-11-30 11:00 UTC." in page.text

    # A build from before #6184 says nothing of telling its version.
    assert client.get("/android/latest").json() == {"version_code": 7, "tells_version": False}

    download = client.get("/android/agentdeck.apk")
    assert download.status_code == 200 and download.content == b"PK-apk"
    assert download.headers["content-type"] == "application/vnd.android.package-archive"
    assert 'filename="agentdeck-7-abc.apk"' in download.headers["content-disposition"]

    # latest.json can only ever name a plain .apk file in that folder.
    for name in ("../agentdeck-7.apk", "key.jks", ".hidden.apk"):
        (folder / "latest.json").write_text(json.dumps({"file": name}))
        assert client.get("/android/agentdeck.apk").status_code == 404


def test_a_build_without_the_signing_key_fails_rather_than_making_a_new_one(host):
    _, repo, android, keys, folder, _, _, _ = host
    (keys / "release.jks").unlink()

    def must_not_run(command, env, cwd):
        raise AssertionError("built without the key")

    commit = _git(repo, "rev-parse", "HEAD")
    assert (
        autobuild.build(repo, commit, android, 1, folder=folder, keys=keys, run_build=must_not_run)
        == 1
    )
    assert "no signing key" in json.loads((folder / "failed.json").read_text())["log"][-1]


def test_the_unit_is_handed_the_folders_check_looked_in(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_ANDROID_KEYS", str(tmp_path / "keys"))
    monkeypatch.setenv("AGENTDECK_ANDROID_APK", str(tmp_path / "apk"))
    seen = []
    monkeypatch.setattr(autobuild.subprocess, "run", lambda command, **_: seen.append(command))

    autobuild.spawn_unit(tmp_path, "c" * 40, "a" * 40, 1)

    assert f"--setenv=AGENTDECK_ANDROID_KEYS={tmp_path / 'keys'}" in seen[0]
    assert f"--setenv=AGENTDECK_ANDROID_APK={tmp_path / 'apk'}" in seen[0]
    assert "--unit=agentdeck-android-build" in seen[0]


FAKE_PODMAN = """#!/bin/sh
[ "$1" = image ] && exit 0
src=
for arg; do case $arg in *:/src:Z) src=${arg%:/src:Z} ;; esac; done
code=
for arg; do case $arg in VERSION_CODE=*) code=${arg#VERSION_CODE=} ;; esac; done
echo "start $code" >> "$FAKE_LOG"
sleep "$FAKE_SLEEP"
mkdir -p "$src/app/build/outputs/apk/release"
echo "$code" > "$src/app/build/outputs/apk/release/app-release.apk"
echo "end $code" >> "$FAKE_LOG"
"""


def test_overlapping_builds_take_turns_and_the_later_one_gets_the_higher_code(tmp_path):
    """A hand build started while the automatic one runs (review of #4913): the
    second waits for the first, picks its code after, so the APK that finishes
    last always installs over the one before. Runs the real build-android.sh."""
    bin_dir, keys, src = tmp_path / "bin", tmp_path / "keys", tmp_path / "android"
    for folder in (bin_dir, keys, src):
        folder.mkdir()
    (bin_dir / "podman").write_text(FAKE_PODMAN)
    (bin_dir / "podman").chmod(0o755)
    (keys / "release.jks").write_text("key")
    (keys / "password").write_text("pw")
    log = tmp_path / "log"
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "AGENTDECK_ANDROID_KEYS": str(keys),
        "FAKE_LOG": str(log),
    }
    script = str(SCRIPT.parent / "build-android.sh")

    def start(name, sleep):
        command = ["bash", script, URL, "--src", str(src), "--out", str(tmp_path / name)]
        command += ["--code-out", str(tmp_path / f"{name}.code")]
        return subprocess.Popen(command, env={**env, "FAKE_SLEEP": sleep})

    automatic = start("auto.apk", "0.2")
    deadline = time.monotonic() + 5
    while not log.exists():  # the automatic build holds the lock and is building
        assert time.monotonic() < deadline
    hand = start("hand.apk", "0")
    assert automatic.wait(10) == 0 and hand.wait(10) == 0

    first = int((tmp_path / "auto.apk.code").read_text())
    second = int((tmp_path / "hand.apk.code").read_text())
    # Even in the same minute the second is higher; the clock-based floor holds.
    assert second > first > 480_000
    assert log.read_text().split("\n")[:4] == [
        f"start {first}",
        f"end {first}",
        f"start {second}",
        f"end {second}",
    ]
    assert (keys / "last-version-code").read_text().strip() == str(second)


def test_a_new_address_rebuilds_the_current_apk_and_resets_spent_retries(host):
    """Review of #4913: the address is part of what a build makes."""
    _, _, android, _, folder, spawned, _, check = host
    autobuild.write_json(
        folder / "latest.json", {"android_commit": android, "deck_url": URL, "file": "a.apk"}
    )
    assert check() == ""

    # After a success: a new address makes the current APK stale; it stays served.
    assert autobuild.set_url("https://other.example.net/", folder) == 0
    assert "attempt 1" in check()
    assert json.loads((folder / "started.json").read_text())["deck_url"] == (
        "https://other.example.net/"
    )
    assert json.loads((folder / "latest.json").read_text())["file"] == "a.apk"

    # After three spent attempts at one address: another address starts over.
    (folder / "started.json").unlink()
    autobuild.write_json(
        folder / "failed.json",
        {
            "android_commit": android,
            "deck_url": "https://other.example.net/",
            "attempts": 3,
            "at": NOW.isoformat(),
        },
    )
    assert check() == ""
    assert autobuild.set_url("https://third.example.net/", folder) == 0
    assert "attempt 1" in check()
    assert len(spawned) == 2

    # An address unset after a build owes nothing for the same tree.
    (folder / "started.json").unlink()
    (folder / "deck-url").unlink()
    assert check() == "" and not (folder / "waiting.json").exists()


def test_settings_shows_a_failure_for_a_new_address_of_the_same_tree(tmp_path, monkeypatch):
    from agentdeck.android_apk import android_app_status

    (tmp_path / "a.apk").write_bytes(b"apk")
    (tmp_path / "latest.json").write_text(
        json.dumps({"file": "a.apk", "android_commit": "a1", "deck_url": URL})
    )
    (tmp_path / "failed.json").write_text(
        json.dumps({"android_commit": "a1", "deck_url": URL, "at": "2026-11-30T11:00:00"})
    )
    assert android_app_status(tmp_path).failed_at == ""
    (tmp_path / "failed.json").write_text(
        json.dumps(
            {"android_commit": "a1", "deck_url": "https://x.example/", "at": "2026-11-30T11:00:00"}
        )
    )
    assert android_app_status(tmp_path).failed_at == "2026-11-30T11:00:00"


def test_a_hand_written_address_with_a_password_is_not_baked_in(tmp_path):
    (tmp_path / "deck-url").write_text("https://user:secret@deck.example/\n")
    assert autobuild.release_url(tmp_path) == ""


@pytest.mark.browser
async def test_the_app_hears_of_a_newer_build_and_can_put_it_off(tmp_path, monkeypatch):
    """#6184: the notice shows only in an app older than the newest build, comes on a
    return to the app too, and ✕ hides it until the next version."""
    pytest.importorskip("playwright")
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_inject import _live_server
    from test_web import _app_with_state

    from agentdeck.android_apk import APK_DIR_ENV

    folder = tmp_path / "apk-web"
    folder.mkdir()
    monkeypatch.setenv(APK_DIR_ENV, str(folder))
    app = _app_with_state(tmp_path)
    chat = next(iter(app.state.app_state.sessions))

    def publish(code, **more):
        (folder / f"agentdeck-{code}.apk").write_bytes(b"PK")
        autobuild.write_json(
            folder / "latest.json", {"file": f"agentdeck-{code}.apk", "version_code": code, **more}
        )

    async with _live_server(app) as url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()

        async def settle(page):
            # A later request's answer: the page has acted on the one before, so a
            # notice still hidden is its answer and not a wait.
            await page.evaluate("fetch('/healthz').then(r => r.text())")

        async def open_deck(agent):
            context = await browser.new_context(
                user_agent=f"Mozilla/5.0 (Linux; Android 10){agent}",
                viewport={"width": 390, "height": 800},
                service_workers="block",
            )
            page = await context.new_page()
            page.asked = []
            page.on("request", lambda r: page.asked.append(r.url) if "/latest" in r.url else None)
            await page.clock.install()
            if "AgentDeckApp" in agent:
                async with page.expect_response("**/android/latest"):
                    await page.goto(url)
                await settle(page)
            else:
                await page.goto(url)
            return page, page.locator("#android-update")

        async def come_back(page):
            async with page.expect_response("**/android/latest"):
                await page.clock.fast_forward("11:00")
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

        # Nothing built, then a build finishes while the page stays open.
        page, notice = await open_deck(" AgentDeckApp/100")
        await expect(notice).to_be_hidden()
        publish(200, tells_version=True)
        await come_back(page)
        await expect(notice).to_be_visible()
        assert await notice.locator("a").get_attribute("href") == "/android/agentdeck.apk"
        box = await notice.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 390
        # Back again at once: the deck is not asked again.
        asked = len(page.asked)
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        assert len(page.asked) == asked

        # Put off: a reload keeps it hidden, the next version shows it again.
        await notice.get_by_role("button").click()
        await expect(notice).to_be_hidden()
        async with page.expect_response("**/android/latest"):
            await page.reload()
        await settle(page)
        await expect(notice).to_be_hidden()
        publish(300, tells_version=True)
        await come_back(page)
        await expect(notice).to_be_visible()

        # An open chat has its message box there: the notice waits for the way out.
        async with page.expect_response("**/android/latest"):
            await page.goto(f"{url}/sessions/{chat}")
        await settle(page)
        await expect(page.locator(".session-detail").first).to_be_attached()
        await expect(notice).to_be_hidden()

        # The newest app, and a hand build after it: no notice.
        for agent in (" AgentDeckApp/300", " AgentDeckApp/301"):
            page, notice = await open_deck(agent)
            await expect(notice).to_be_hidden()
            assert len(page.asked) == 1
        # An app from before versions were told is old, once the newest build tells one.
        page, notice = await open_deck(" AgentDeckApp")
        await expect(notice).to_be_visible()
        publish(400)
        page, notice = await open_deck(" AgentDeckApp")
        await expect(notice).to_be_hidden()
        # A browser is never told, and asks nothing.
        page, notice = await open_deck(" Chrome/140")
        await page.wait_for_load_state("load")
        assert await notice.is_hidden() and page.asked == []
        await browser.close()
