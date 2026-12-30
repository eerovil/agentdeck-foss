"""Writes every start text to the shelf when the web program starts (#6674)."""

from __future__ import annotations

import itertools
import json
import logging
import os
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from ..providers.session_roles import SESSION_ROLES
from ..rule_shelf import CURRENT, HELPER_ROLE, fingerprint, key
from .composer import ONLY_ON, PROGRAMS, STORED, Composer
from .pages import host_facts

log = logging.getLogger(__name__)

#: How long a text no chat is started with any more is kept, for the processes that still
#: have it: the hook compares it with today's after a compaction.
KEEP_S = 30 * 24 * 3600


def start_texts(composer: Composer) -> dict[str, str]:
    """Every text a chat on this host can start with, by the shelf's key."""
    host = host_facts()
    found: dict[str, str] = {}
    for role, program in itertools.product(sorted({*SESSION_ROLES, HELPER_ROLE}), PROGRAMS):
        if ONLY_ON.get(STORED.get(role, role), program) != program:
            continue
        for token, address, mac in itertools.product((True, False), repeat=3):
            tool = ("on" if mac else "off") if host.mac else ""
            facts = replace(host, token=token, address=address, mac=tool)
            name = key(role, program, token=token, address=address, mac=mac)
            found[name] = composer.start_text(role, program, facts).text
    return found


def _write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, prefix=".", suffix=".tmp", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(text)
    os.replace(handle.name, path)


def publish(root: Path, composer: Composer | None = None) -> bool:
    """Put today's texts on the shelf. A failure leaves the shelf as it was: chats then start
    with the texts of the deploy before."""
    try:
        texts = start_texts(composer or Composer())
        root.mkdir(parents=True, exist_ok=True)
        for text in set(texts.values()):
            _write(root / f"{fingerprint(text)}.txt", text)
        _write(root / CURRENT, json.dumps({name: fingerprint(t) for name, t in texts.items()}))
        for old in root.iterdir():
            if old.name != CURRENT and old.stat().st_mtime < time.time() - KEEP_S:
                old.unlink()
    except Exception:  # noqa: BLE001 - a start must not depend on this
        log.exception("the start texts were not put on the shelf")
        return False
    return True
