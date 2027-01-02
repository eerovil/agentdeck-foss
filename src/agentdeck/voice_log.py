"""What was said by voice in each chat, one JSON line at a time in a file per chat, and the rows
its Voice log page shows (#3475).

New talks (#6440) are under ``[voice] state_dir``. ``LOG_DIR`` holds what the old voice mode
saved, which is only read: words heard and dropped, what was said and what was sent."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

log = logging.getLogger(__name__)
LOG_DIR = Path("~/.local/share/agentdeck/voice-log")
MAX_LOG = 2_000_000


def _files(folder: Path, keys) -> list[Path]:
    names = [quote(key, safe="") for key in dict.fromkeys(keys)]
    new = [folder / "log" / f"{name}{kind}.jsonl" for name in names for kind in (".old", "")]
    return [*(LOG_DIR.expanduser() / f"{name}.jsonl" for name in names), *new]


def save(folder: Path, key: str, line: dict) -> None:
    """Add one line to chat ``key``'s log; never raises."""
    path = _files(folder, [key])[-1]
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > MAX_LOG:
            path.replace(path.with_suffix(".old.jsonl"))
        with path.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"at": time.time(), **line}, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("voice: an exchange was not logged")


def has_saved(folder: Path, keys) -> bool:
    return any(path.is_file() for path in _files(folder, keys))


def saved(folder: Path, keys) -> list[dict]:
    """Each saved exchange of the chats ``keys``, newest first: ``when``, ``note`` and ``rows``
    of ``(label, text)``."""
    lines = []
    for path in _files(folder, keys):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
                line["when"] = datetime.fromtimestamp(line["at"]).strftime("%Y-%m-%d %H:%M:%S")
            except (ValueError, KeyError, TypeError, OverflowError, OSError):
                continue
            lines.append(line)
    spoken = {line["spoken_for"]: line.get("spoken") for line in lines if line.get("spoken_for")}
    shown = [
        {"at": line["at"], "when": line["when"], "note": note, "rows": rows}
        for line in lines
        for note, rows in [_rows(line, spoken.get(line.get("id")))]
        if rows
    ]
    return sorted(shown, key=lambda line: line["at"], reverse=True)


def _rows(line: dict, spoken: str | None) -> tuple[str, list[tuple[str, str]]]:
    if "dropped" in line:
        return f"not sent: {line.get('why')}", [("Heard", line["dropped"] or "no words")]
    if "sent_for" in line or "follow" in line:  # a request, or a note on the talk
        why = " ".join(str(line[name]) for name in ("how", "why") if line.get(name))
        return "" if why == "sent" else why, [("Sent", line.get("sent") or "nothing")]
    if "left_out" in line:  # a reply of the chat, and what of it they knew already
        left = [("Not read", " ".join(line["left_out"]))] if line["left_out"] else []
        return line.get("why", ""), [("Chat", line.get("reply")), *left]
    if "finnish" in line:  # an English one, as it was read
        return "", [("In Finnish", line["finnish"] or "could not be made, so not read")]
    if "heard" in line and "outcome" not in line:
        return "", [("Heard", line["heard"]), ("Said", line.get("reply") or "nothing")]
    # The old voice mode's: the line it proposed was often never said.
    said = spoken or (None if line.get("held") or "narrated" in line else line.get("say"))
    rows = [("Aloud", text) for text in line.get("aloud") or []]
    rows += [("Heard", line["heard"])] if "heard" in line else []
    return "", [*rows, *([("Said", said)] if said else [])]
