"""The finished start texts on disk, for the program that holds the chats (#6674).

The web program writes them when it starts (``agent_guide.publish``). Whoever starts a chat
reads one here, with the web program up or down, and never the rules themselves. A text file
is named by its content and never changes; ``current.json`` says which one each kind of chat
gets now and is replaced last, so a reader sees one version or the next.

Claude's own hook (``scripts/start_rules_hook.py``) reads the shelf too: the environment of a
process names the text it was started with.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .rule_text import COPIED, entries, lacking, marked

log = logging.getLogger(__name__)

CURRENT = "current.json"
TOKEN_MARK = "{{token}}"
ADDRESS_MARK = "{{address}}"
HELPER_ROLE = "claude-helper"

#: In a Claude process's environment: the shelf file it was started with, which text a chat
#: like it gets today, the deck's address, and what to tell a chat moved from its folder.
TEXT_ENV = "AGENTDECK_START_TEXT"
KEY_ENV = "AGENTDECK_START_KEY"
ADDRESS_ENV = "AGENTDECK_START_ADDRESS"
MOVED_ENV = "AGENTDECK_START_MOVED"

#: Claude Code moves a hook's text over 10,000 characters to a file, unread (tried on
#: 2.1.358), so a long one is shared by several hooks.
HOOK_CHARS = 9_500
HOOK_PARTS = 4

EMERGENCY = (
    "[rules-missing] You are running in an AgentDeck-owned session, but its rules could not be"
    " read when it started. They come with your next message. Until then do what you are asked"
    " and end your turn with the outcome; do not merge, deploy or restart anything, and read"
    " `GET $AGENTDECK_URL/api/guide` for the pages there are."
)


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def key(role: str, program: str, *, token: bool, address: bool, mac: bool) -> str:
    facts = {"token": token, "address": address, "mac": mac}
    return "+".join([f"{role}/{program}", *(name for name, true in facts.items() if true)])


@dataclass(frozen=True)
class ShelfText:
    text: str
    #: Its file, or "" for the built-in text.
    path: str
    key: str


class Shelf:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _current(self, wanted: str) -> tuple[Path, str] | None:
        """The file and text ``wanted`` names now; None where it is missing or damaged."""
        try:
            named = json.loads((self.root / CURRENT).read_text(encoding="utf-8"))[wanted]
            path = self.root / f"{named}.txt"
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("no start text %s on the shelf: %r", wanted, exc)
            return None
        if fingerprint(text) != named:
            log.warning("the start text %s on the shelf is damaged", wanted)
            return None
        return path, text

    def start(
        self,
        role: str,
        program: str,
        *,
        token: str | None,
        address: str,
        mac: bool = False,
        otherwise: str = EMERGENCY,
    ) -> ShelfText:
        """What a chat started now is told. Always a text: ``otherwise`` where there is none."""
        wanted = key(role, program, token=bool(token), address=bool(address), mac=mac)
        found = self._current(wanted)
        if found is None:
            return ShelfText(otherwise, "", wanted)
        path, text = found
        return ShelfText(_filled(text, address, token or ""), str(path), wanted)


def _filled(text: str, address: str, token: str = "") -> str:
    return text.replace(ADDRESS_MARK, address).replace(TOKEN_MARK, token)


def hook_texts(source: str, env: Mapping[str, str]) -> list[str]:
    """What Claude's hook adds when a process starts (``resume``, ``fork``) or its history was
    compacted (``compact``), in parts. Nothing for a process the deck gave no shelf text, and
    nothing rather than half of a text that needs more hooks than there are."""
    parts = _hook_texts(source, env)
    return parts if len(parts) <= HOOK_PARTS else []


def _hook_texts(source: str, env: Mapping[str, str]) -> list[str]:
    path = Path(env.get(TEXT_ENV) or "/nonexistent")
    if source == "resume":
        moved = env.get(MOVED_ENV)
        return [moved] if moved else []
    try:
        own = path.read_text(encoding="utf-8")
    except OSError:
        return []
    address = env.get(ADDRESS_ENV, "")
    given = entries(_filled(own, address))
    if source == "fork":
        # A copy keeps the start text of the chat it was copied from (tried on 2.1.358).
        parts = lacking({}, given, HOOK_CHARS - len(COPIED))
        return [marked("copy", f"{COPIED}\n{part}").strip() for part in parts]
    if source != "compact":
        return []
    found = Shelf(path.parent)._current(env.get(KEY_ENV, ""))
    if found is None:
        return []
    today = entries(_filled(found[1], address))
    return [marked("compaction", part).strip() for part in lacking(given, today, HOOK_CHARS)]
