"""Each Work's emoji on its front-page row (#4969): a mark to find it by at a glance.

A Work gets one the first time the overview's pass sees it open, kept in the control DB so it
never changes. The pick skips every emoji an open Work holds, and among the rest takes the one
off an open Work longest (never used first), so a finished Work's emoji does not come straight
back on another. Only past ``len(POOL)`` open Works, unstarted issues included, can two share one.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping

# Distinct at a small size and in both themes: animals, plants, food, objects. No faces, flags,
# hands or skin tones, and none the page already uses as a mark (★ ☐ ? ↑ ○, 📋 🎤 🔊).
POOL: tuple[str, ...] = tuple(
    "🦊🐙🦉🐢🦋🐝🐞🦀🐳🐬🦈🐊🦒🦓🦘🦔🦇🦥🦦🦨🦩🦚🦜🐧🐸🐌🐍🦂🦕🦖🐘🦏🦛🐪🐫🦙🐐🐑"
    "🐖🐄🐎🦌🐇🐓🦃🦆🦢🐀🐈🐕🐼🐨🐯🦁🐻🐰🐭🐹"
    "🌵🌲🌴🍀🍁🍄🌻🌹🌷🌸🌼🪴🌾🎋🪵🪨🐚🪸🌋🌈"
    "🍎🍊🍋🍌🍉🍇🍓🫐🍒🍑🍍🥥🥝🍅🍆🥑🥕🌽🥦🧄🧅🥜🌰🥐🥨🧀🥚🥞🧇🍔🍕🌮🍣🍩🍪🎂🍫🍿🧁"
    "⚓🚀🛸🚲🛶⛵🚂🚁🎈🎁🎨🎸🎺🥁🎲🧩🪁🔑🔔💡🔭🧲🧭⏳🪐⭐🌙🔥💎🧸🪀🎯🏆🧊🪃"
)


def _tie(work_id: str, emoji: str) -> str:
    """A fixed spread among equally good emoji, so new Works do not take the pool in order."""
    return hashlib.sha1(f"{work_id}|{emoji}".encode(), usedforsecurity=False).hexdigest()


def pick(
    missing: Iterable[str],
    *,
    held: Iterable[str],
    last_used: Mapping[str, str],
) -> dict[str, str]:
    """An emoji for each Work id in ``missing``.

    ``held`` is the emoji open Works already carry, once per Work; ``last_used`` maps an emoji
    to when it was last on an open Work (ISO text, which sorts by time). The pick takes an
    emoji the fewest open Works hold, so past ``len(POOL)`` open Works a share spreads over the
    pool rather than piling on one (#4972 review). Each pick counts for the next.
    """
    holders = Counter(emoji for emoji in held if emoji in POOL)
    picked: dict[str, str] = {}
    for work_id in sorted(set(missing)):
        emoji = min(POOL, key=lambda e: (holders[e], last_used.get(e, ""), _tie(work_id, e)))
        picked[work_id] = emoji
        holders[emoji] += 1
    return picked
