"""Where ``gh pr ready`` keeps a copy of the pre-review checklist it printed (#5360).

The shim prints the checklist in that command's output and the deck then withdraws its chat
message (#4253). An agent that cut the output (``| tail -1``) had no way to read it again, so
the shim also saves it here, and the deck's reminders name the same path.
"""

from __future__ import annotations

from pathlib import Path

#: The folder as the reminders write it; the shim resolves ``~`` to its own home.
FOLDER = "~/.local/share/agentdeck/pre-review"


def relative(pull: str, head: str) -> str:
    """``<owner>/<repo>/<n>@<head12>.md`` for ``owner/repo#n``."""
    repository, _, number = pull.partition("#")
    return f"{repository.lower()}/{number}@{head[:12].lower()}.md"


def shown(pull: str, head: str) -> str:
    """The copy's path as a reminder names it."""
    return f"{FOLDER}/{relative(pull, head)}"


def path(pull: str, head: str) -> Path:
    """The copy's path on this host."""
    return Path(shown(pull, head)).expanduser()
