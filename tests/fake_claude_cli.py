#!/usr/bin/env python3
"""A stand-in for the Claude program, for the new core's tests (#6692).

It writes its log the way Claude Code 2.1.358 was seen to: a message given to a resting chat
becomes a line of its own; those given to a working one are joined into one line after the turn,
with the earlier ids in ``mergedSendUuids``. Files in the folder it runs in steer it: a turn ends
only once ``go`` exists, and while ``deaf`` exists it takes messages and never writes them down
(``unheard`` appears once it has).
``got`` lists every message that reached it, so that a second copy shows. While ``ask`` exists a
turn asks a question first, and ``answers`` lists what came back. Without ``--resume`` it is a new
chat, and with ``--fork-session`` a copy of one.
"""

import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

here = Path.cwd()
logs = Path(os.environ["CLAUDE_CONFIG_DIR"], "projects", "fake")
logs.mkdir(parents=True, exist_ok=True)
first = sys.argv[sys.argv.index("--resume") + 1] if "--resume" in sys.argv else None
session = first if first and "--fork-session" not in sys.argv else str(uuid.uuid4())
log = logs / f"{session}.jsonl"
if first and first != session:
    log.write_bytes((logs / f"{first}.jsonl").read_bytes())
queue: list[dict] = []
ended, interrupted = threading.Event(), threading.Event()
answers: dict[str, dict] = {}


def say(event: dict) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def ask() -> None:
    """One question, and the turn waits until it is answered."""
    (here / "ask").unlink()
    asked = f"q-{uuid.uuid4().hex[:8]}"
    options = [{"label": "red"}, {"label": "blue"}]
    questions = [{"question": "Which one?", "header": "Colour", "options": options}]
    request = {"subtype": "can_use_tool", "tool_name": "AskUserQuestion", "input": {}}
    request["input"] = {"questions": questions}
    say({"type": "control_request", "request_id": asked, "request": request})
    while asked not in answers and not ended.is_set():
        time.sleep(0.005)
    with open(here / "answers", "a") as out:
        out.write(json.dumps(answers.get(asked)) + "\n")


def listen() -> None:
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("type") == "control_request":
            if message["request"]["subtype"] == "interrupt":
                interrupted.set()
            said = {"subtype": "success", "request_id": message["request_id"], "response": {}}
            say({"type": "control_response", "response": said})
        if message.get("type") == "control_response":
            answers[message["response"]["request_id"]] = message["response"]["response"]
        if message.get("type") != "user":
            continue
        content = message["message"]["content"]
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content
        text = next(part["text"] for part in parts if part["type"] == "text")
        images = sum(part["type"] == "image" for part in parts)
        with open(here / "got", "a") as got:
            got.write(json.dumps([message.get("uuid"), text, images]) + "\n")
        queue.append({"uuid": message.get("uuid"), "text": text})
    ended.set()


say({"type": "system", "subtype": "init", "session_id": session})
threading.Thread(target=listen, daemon=True).start()
while not ended.is_set() or queue:
    if not queue:
        time.sleep(0.005)
        continue
    taken, queue[:] = queue[:], []
    if not (here / "deaf").exists():
        row = {
            "type": "user",
            "uuid": taken[-1]["uuid"],
            "message": {"role": "user", "content": "\n".join(item["text"] for item in taken)},
        }
        if len(taken) > 1:
            row["mergedSendUuids"] = [item["uuid"] for item in taken]
        with open(log, "a") as out:
            out.write(json.dumps(row) + "\n")
    else:
        (here / "unheard").touch()
    say({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}})
    if (here / "ask").exists():
        ask()
    while not ((here / "go").exists() or ended.is_set() or interrupted.is_set()):
        time.sleep(0.005)
    stopped = interrupted.is_set()
    if not (stopped or (here / "go").exists()):
        break  # it was stopped in the middle of its turn
    interrupted.clear()
    ending = "error_during_execution" if stopped else "success"
    say({"type": "result", "subtype": ending, "result": "done"})
