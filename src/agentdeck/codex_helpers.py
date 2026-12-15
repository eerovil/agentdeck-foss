"""One private Codex home and one read-only checkout per pre-review pass."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from . import pre_review_helpers as helpers
from .providers.codex.web_only import FEATURES_OFF

MODEL = "gpt-5.6-luna"


def prepare(repo: Path, root: Path, part: int) -> tuple[list[str], dict, Path]:
    """Start outside the checkout so its own configuration cannot enable tools."""
    binary = shutil.which("codex")
    if not binary or not (root / "auth.json").is_file():
        raise helpers.NotRun("Codex or the account login is unavailable")
    binary = str(Path(binary).resolve())
    home = repo.parent / f"home-{part}"
    home.mkdir(mode=0o700)
    cwd = home / "empty"
    cwd.mkdir()
    # The CLI can authenticate. Nothing under CODEX_HOME except the empty
    # working directory is in the command sandbox.
    (home / "auth.json").symlink_to((root / "auth.json").absolute())
    features = set(FEATURES_OFF) - {"multi_agent", "shell_tool", "unified_exec"}
    settings = [
        'default_permissions = "helper"',
        'approval_policy = "never"',
        'web_search = "disabled"',
        "project_doc_max_bytes = 0",
        'model_reasoning_effort = "low"',
        "[agents]",
        "enabled = false",
        "max_depth = 0",
        "[features]",
        *(f"{name} = false" for name in sorted(features | {"multi_agent_v2"})),
        "[permissions.helper.network]",
        "enabled = false",
        "[permissions.helper.filesystem]",
        '":minimal" = "read"',
        *(f'{json.dumps(str(path))} = "read"' for path in (repo, cwd, binary)),
    ]
    (home / "config.toml").write_text("\n".join(settings) + "\n")
    env = {
        "HOME": str(home),
        "CODEX_HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
    }
    # A legacy --sandbox read-only grants reads of the whole home. Demand
    # the named profile and prove it really hides a file beside this clone.
    check = subprocess.run(
        [
            binary,
            "sandbox",
            "-P",
            "helper",
            "-C",
            str(cwd),
            "--",
            "/bin/sh",
            "-ec",
            'test ! -r "$1/config.toml"; test ! -r "$1/auth.json"; '
            'test ! -w "$2"; git -C "$2" rev-parse --verify HEAD; '
            "python3 -c 'import socket\ntry: socket.socket()\n"
            "except PermissionError: pass\nelse: raise SystemExit(1)'",
            "probe",
            str(home),
            str(repo),
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=15,
    )
    if check.returncode:
        raise helpers.NotRun("Codex could not verify the isolated checkout")
    return (
        [
            "timeout",
            "-k",
            "10",
            str(helpers.timeout_of(part)),
            binary,
            "exec",
            "-c",
            'default_permissions="helper"',
            "--ephemeral",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--json",
            "-m",
            MODEL,
            "-",
        ],
        env,
        cwd,
    )


def outcome(part: int, path: Path, code: int, wall: float) -> helpers.Outcome:
    """Only a successful terminal event with a final answer completes the pass."""
    raw, events = helpers._read_events(path)
    final = []
    inspected = False
    failed = len(events) != len([line for line in raw.split("\n") if line.strip()])
    for event in events:
        item = event.get("item") or {}
        if event.get("type") in ("error", "turn.failed") or not isinstance(item, dict):
            failed = True
        elif item.get("type") == "error":
            failed = True
        elif event.get("type") == "item.completed" and item.get("type") == "command_execution":
            inspected |= item.get("exit_code") == 0
        elif event.get("type") == "item.completed" and item.get("type") == "agent_message":
            if item.get("phase") == "final_answer":
                final.append(item.get("text"))
    last = events[-1] if events else {}
    usage = helpers.usage_of(None, MODEL)
    answer = final[0] if len(final) == 1 and isinstance(final[0], str) else ""
    heading = helpers._HEADING_RE.search(answer)
    findings = answer[heading.end() :].strip() if heading else answer.strip()
    counts = last.get("usage")
    if isinstance(counts, dict):
        for key, source in (
            ("input_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("cache_read_tokens", "cached_input_tokens"),
            ("cache_write_tokens", "cache_write_input_tokens"),
        ):
            value = counts.get(source, 0)
            if source in ("input_tokens", "output_tokens") and source not in counts:
                usage["unknown"] = True
            if type(value) is int and value >= 0:
                usage[key] = value
            else:
                usage["unknown"] = True
        usage["input_tokens"] = max(0, usage["input_tokens"] - usage["cache_read_tokens"])
    else:
        usage["unknown"] = True
    result = helpers.Outcome(part, minutes=wall / 60, wall_s=wall, usage=usage)
    if code in (124, 137):
        result.failed, result.exit = "Codex timed out", "timeout"
    elif (
        code
        or failed
        or last.get("type") != "turn.completed"
        or not inspected
        or sum(e.get("type") == "turn.started" for e in events) != 1
        or sum(e.get("type") == "turn.completed" for e in events) != 1
        or not (findings == "No findings." or (heading and re.match(r"1[.)]\s+\S", findings)))
    ):
        result.failed, result.exit = "Codex did not finish with a readable result", "failed"
    else:
        result.findings = findings
    return result
