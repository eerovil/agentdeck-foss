"""scripts/host_tmp_on_ssd.sh (#6324): /tmp changes only once everything else has worked."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "host_tmp_on_ssd.sh"
STEPS = ["truncate", "mkfs.ext4", "losetup", "mount", "chcon", "chmod"]


def run(tmp_path, verb, fail="", state="inactive", free=49):
    """Run the script with every command that needs root replaced by one that notes its call."""
    fakes, ssd, run_dir = tmp_path / "bin", tmp_path / "ssd", tmp_path / "run"
    for folder in (fakes, ssd, run_dir):
        folder.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    for name in ["mountpoint", "umount", *STEPS]:
        body = f'echo "{name} $*" >> "{calls}"\n[ "{name}" != "$FAIL" ] || exit 1\n'
        if name == "losetup":
            body += '[ "$1" = -d ] || echo /dev/loop9\n'
        if name == "mount":
            body += 'if [ "$1" = -o ]; then for last; do :; done; mkdir "$last/lost+found"; fi\n'
        (fakes / name).write_text("#!/bin/sh\n" + body)
        (fakes / name).chmod(0o755)
    for name, answer in [("systemctl", state), ("df", f"Avail\\n{free}")]:
        (fakes / name).write_text(f"#!/bin/sh\nprintf '{answer}\\n'\n")
        (fakes / name).chmod(0o755)
    env = {
        "PATH": f"{fakes}:{os.environ['PATH']}",
        "AGENTDECK_TMP_SSD": str(ssd),
        "AGENTDECK_TMP_RUN": str(run_dir),
        "FAIL": fail,
    }
    done = subprocess.run([SCRIPT, verb], env=env, capture_output=True, text=True, timeout=20)
    assert not list(run_dir.iterdir())  # its working folder is gone, whatever happened
    return done, calls.read_text().splitlines()


def test_tmp_is_covered_last(tmp_path):
    done, calls = run(tmp_path, "mount")
    assert done.returncode == 0, done.stderr
    changes = [line for line in calls if line.endswith(" /tmp")]
    assert len(changes) == 1 and changes[0].startswith("mount --bind ")
    before = calls[: calls.index(changes[0])]
    assert [line.split()[0] for line in before] == [
        "mountpoint", "truncate", "mkfs.ext4", "losetup", "mount", "losetup", "chcon", "chmod"
    ]  # fmt: skip
    assert "nosuid,nodev,strictatime" in before[4]


@pytest.mark.parametrize("step", ["mountpoint", *STEPS])
def test_a_failed_step_leaves_tmp_in_memory(tmp_path, step):
    done, calls = run(tmp_path, "mount", fail=step)
    assert done.returncode != 0
    assert not [line for line in calls if line.endswith(" /tmp")]
    if step == "mount":
        assert "losetup -d /dev/loop9" in calls
    if step == "mountpoint":
        assert calls == [calls[0]]  # a missing SSD: nothing is written where it should be


@pytest.mark.parametrize("state", ["active", "activating", ""])
def test_a_running_computer_keeps_its_tmp(tmp_path, state):
    """Any later service start can pull this one in; "" is a systemd that did not answer."""
    done, calls = run(tmp_path, "mount", state=state)
    assert done.returncode != 0
    assert calls == []


def test_a_nearly_full_ssd_leaves_tmp_in_memory(tmp_path):
    done, calls = run(tmp_path, "mount", free=24)
    assert done.returncode != 0
    assert [line.split()[0] for line in calls] == ["mountpoint", "umount"]
