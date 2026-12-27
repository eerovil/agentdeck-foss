"""The markers around a session guide sent in a user turn, and taking it back off.

Apart from ``instructions.py`` because the Codex history caches are versioned by the
source of what reads the history: in there, every wording change to the guide made the
next deploy read all of it again (#6282). Keep guide text out of this file.
"""

from __future__ import annotations

# One outbound user turn can carry the guide for a provider that cannot restate
# it any other way. Codex gets the guide at `thread/start` and `thread/resume`, but
# puts new text before the model only after a compaction (#5703), so a thread whose
# guide was edited is told once in a turn. The markers exist so the prefix can be taken
# back off before the turn is shown to anyone.
SESSION_GUIDE_OPEN = "<agentdeck_session_instructions>"
SESSION_GUIDE_CLOSE = "</agentdeck_session_instructions>"


def strip_session_guide(message: str) -> str:
    """Undo ``instructions.wrap_session_guide`` for a turn read back out of a provider store.

    A live path records the operator's own message and never the wire text, but
    the provider's own store only ever saw the wire text — so a replayed or
    re-parsed prompt would open with the whole guide where the same prompt
    rendered as one line before. Stripping is what makes the two identical
    rather than merely both present. A turn can carry more than one block — a
    guide refresh and a relocation notice (#2524) — so every leading one goes.
    """
    while message.startswith(SESSION_GUIDE_OPEN):
        end = message.find(SESSION_GUIDE_CLOSE)
        if end < 0:
            return message
        message = message[end + len(SESSION_GUIDE_CLOSE) :].lstrip("\n")
    return message
