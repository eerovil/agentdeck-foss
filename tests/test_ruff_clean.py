"""Keep master `ruff check` clean (#3584).

There is no CI here, so nothing else runs the linter before a merge, and lint drift on
master had already broken three chats' own checks. `scripts/select_suite.py` selects this
file for every change that touches a `*.py` path.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _ruff() -> list[str] | None:
    """The ruff of the interpreter running the tests, else the one on PATH."""
    if importlib.util.find_spec("ruff") is not None:
        return [sys.executable, "-m", "ruff"]
    found = shutil.which("ruff")
    return [found] if found else None


#: Linting every file takes about 1 CPU-second, which on a pod's 1.2 CPUs ran over the 1 s
#: per-test cap (#5521). Each shard lints every `SHARDS`-th file of ruff's own file list.
SHARDS = 4


@pytest.mark.parametrize("shard", range(SHARDS))
def test_master_passes_ruff_check(shard):
    ruff = _ruff()
    if ruff is None:
        pytest.skip("ruff is installed neither in this environment nor on PATH")
    # The repo's own `[tool.ruff]` in pyproject.toml applies: it runs from the root.
    # `--no-cache`: a `.ruff_cache/` left in a test pod's copy is read as part of the
    # public copy by `test_export_public.py` (#4571).
    base = [*ruff, "check", "--no-cache"]
    listed = subprocess.run(
        [*base, "--show-files", "src", "tests", "scripts"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    files = sorted(line for line in listed.stdout.splitlines() if line.strip())
    assert len(files) > 100, f"ruff found too few files to check:\n{listed.stdout}"
    # `--force-exclude` keeps the config's excludes for paths passed one by one.
    result = subprocess.run(
        [*base, "--force-exclude", *files[shard::SHARDS]],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        "`ruff check src tests scripts` must pass; fix these (most have `--fix`):\n"
        + result.stdout
        + result.stderr
    )
