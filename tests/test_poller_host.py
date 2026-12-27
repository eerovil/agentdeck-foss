"""Where a host keeps its projects, and the engine it runs them with (#178, #6096)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from agentdeck import poller_host

REPO = Path(__file__).resolve().parent.parent


def test_the_page_judges_freshness_by_how_often_the_loop_visits():
    from agentdeck import poller_ops
    from agentdeck.config import PollerConfig
    from agentdeck.poller_engine import health

    assert health.WAKE_INTERVAL_S == health.DEFAULT_INTERVAL_S == 120
    assert poller_ops.DEFAULT_INTERVAL_S == PollerConfig().interval_s == 120


def test_a_project_reads_the_file_its_settings_are_written_in(tmp_path):
    """The link replaces an older one, also one an interrupted run left half made."""
    written = tmp_path / "manifests" / "poller.toml"
    written.parent.mkdir()
    written.write_text("contract = 1\n")
    instance = tmp_path / "instances" / "store"
    instance.mkdir(parents=True)
    (instance / "poller.toml").symlink_to("current/poller.toml")
    (instance / "poller.toml.new").write_text("left over")

    poller_host.link_manifest(instance, written)

    assert (instance / "poller.toml").readlink() == written
    assert sorted(path.name for path in instance.iterdir()) == ["poller.toml"]


def test_the_old_timer_is_switched_off_where_one_can_be(monkeypatch):
    """Best effort: a host without systemd has no such timer either."""
    asked = []
    monkeypatch.setattr(poller_host.sys, "platform", "linux")
    monkeypatch.setattr(poller_host.subprocess, "run", lambda command, **_: asked.append(command))
    poller_host.stop_old_timer("store")
    assert asked == [["systemctl", "--user", "disable", "--now", "agentdeck-poller@store.timer"]]

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(poller_host.subprocess, "run", missing)
    poller_host.stop_old_timer("store")


# --- the engine is the checkout's own (#2153) ---

def _checkout_copy(tmp_path: Path, marker: str) -> Path:
    """A copy of this checkout's package, as a different deployed version would have it.

    The whole package, not just the engine: the engine imports the deck's shared modules (#2597).
    """
    import shutil

    def link_or_copy(source: str, target: str) -> None:
        # Linked, bytecode and all: compiling the whole package afresh in each copy
        # was most of this test's time. A link cannot cross filesystems, so copy then.
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)

    checkout = tmp_path / marker
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy2(REPO / "scripts" / "poller_engine.py", checkout / "scripts")
    shutil.copytree(
        REPO / "src" / "agentdeck", checkout / "src" / "agentdeck", copy_function=link_or_copy
    )
    main = checkout / "src" / "agentdeck" / "poller_engine" / "__main__.py"
    text = main.read_text()
    main.unlink()  # its own file, never a write through a link into this checkout
    main.write_text(text.replace(
        '"""The engine\'s command line:', f'"""{marker}. The engine\'s command line:', 1
    ))
    return checkout


def test_the_engine_launcher_runs_the_engine_of_the_checkout_it_sits_in(tmp_path):
    """Whichever version a deploy (or a rollback) selects answers, never an installed copy.

    Two checkouts on one host, each launched with the same interpreter — whose installed
    `agentdeck` is neither of them — and each runs its own engine.
    """
    import sys

    for marker in ("release-one", "release-two"):
        launcher = _checkout_copy(tmp_path, marker) / "scripts" / "poller_engine.py"
        done = subprocess.run(
            [sys.executable, str(launcher), "--help"],
            capture_output=True, text=True, check=True, cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin"},
        )
        assert marker in done.stdout
