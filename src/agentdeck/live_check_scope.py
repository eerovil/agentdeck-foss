"""Which merged files change nothing that runs, for the live check the deck asks (#4500).

Is the merge docs or tests only (``docs_only``)? Then nothing runs differently live, and the
agent records ``nothing_to_check`` with no deploy wait. The deck does not call it: the merge
message (``policy.NOTHING_LIVE_TEXT``) names the same paths, and the tests keep the two alike
and fail when the running deck starts to read one (#6717). The set is a fixed list, never "any
Markdown file": the running deck reads some (``docs/diagrams/``), and the deploy
installs ``docs/agents/lessons.md`` into every agent's guide.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

#: This deck's own repository (``work_release.DECK_REPOSITORY``).
DECK_REPOSITORY = "eerovil/agentdeck"

#: The files ``scripts/deploy-live.sh``'s ``needs_skills_install`` installs into every agent
#: on a deploy: a merge touching one changes live behaviour. A test keeps the two the same.
SKILLS_INSTALL = re.compile(r"^(skills/|scripts/install-skills\.sh$|docs/agents/lessons\.md$)")
#: The files ``deploy-live.sh``'s ``needs_poller_check`` watches: a merge touching one makes
#: every deploy run the poller tests first, and a failing one blocks the deploy. So a
#: ``tests/test_poller_*`` change is not docs-only. A test keeps the two the same.
POLLER_CHECK = re.compile(
    r"^(src/agentdeck/poller_|scripts/(poller_|check_poller_software\.sh$)"
    r"|poller/(manifests|extensions)/|tests/test_poller_)"
)

#: Paths under a docs folder below that the running deck does read: the Work page's diagram
#: view serves ``docs/diagrams`` from its own checkout (``live_prototype``), and the composer
#: suggests the checkout's own skills and commands (``composer_suggestions``).
_READ_LIVE = ("docs/diagrams/", ".claude/skills/", ".claude/commands/")
#: Folders that hold only docs or tests, in every repository.
_ANY_DIRS = ("tests/", ".claude/")
_ANY_TOP = frozenset({"AGENTS.md", "CLAUDE.md"})
#: And in this deck's repository, where the running deck reads none of them.
_DECK_DIRS = ("docs/",)
_DECK_TOP = frozenset({"README.md", "CHANGELOG.md", "CONTEXT.md", "SETUP.md", "TODO.md"})


def _docs_path(deck: bool, path: str) -> bool:
    if SKILLS_INSTALL.match(path) or POLLER_CHECK.match(path) or f"{path}/".startswith(_READ_LIVE):
        return False
    if path.startswith(_ANY_DIRS) or path in _ANY_TOP:
        return True
    return deck and (path.startswith(_DECK_DIRS) or path in _DECK_TOP)


def docs_only(repository: str, files: Iterable[str]) -> bool:
    """Does a merge of ``files`` into ``repository`` change only docs or tests? An empty
    list is not: nothing read proves nothing."""
    deck = repository.lower() == DECK_REPOSITORY
    files = list(files)
    return bool(files) and all(_docs_path(deck, path) for path in files)
