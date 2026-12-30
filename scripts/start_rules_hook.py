#!/usr/bin/env python3
"""Claude's hook at a start and after a compaction: gives a chat the rules it lacks (#6674).

Runs once for each part of a long text, with the part's number. It says nothing, and never
fails, for a process that was not given a start text from the shelf."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def main() -> None:
    from agentdeck.rule_shelf import hook_texts

    event = json.load(sys.stdin)
    parts = hook_texts(str(event.get("source") or ""), os.environ)
    number = int(sys.argv[1])
    if number < len(parts):
        added = {"hookEventName": "SessionStart", "additionalContext": parts[number]}
        print(json.dumps({"hookSpecificOutput": added}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - the next message tells the chat what it lacks
        print(f"start rules hook: {exc!r}", file=sys.stderr)
