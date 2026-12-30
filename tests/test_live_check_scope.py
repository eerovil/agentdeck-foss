"""What a merged change touches, for the live check after it (#4500)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from public_copy import shipped

from agentdeck.live_check_scope import POLLER_CHECK, SKILLS_INSTALL, docs_only
from agentdeck.work_controller.policy import NOTHING_LIVE_TEXT

ROOT = Path(__file__).resolve().parents[1]
DECK = "eerovil/agentdeck"


@pytest.mark.parametrize(
    ("repository", "files", "expected"),
    [
        (DECK, ["docs/x.md"], True),
        (DECK, ["tests/test_x.py", ".claude/codebase/x.md", "README.md"], True),
        (DECK, ["AGENTS.md", "CLAUDE.md", "docs/adr/0001.md"], True),
        ("EeroVil/AgentDeck", ["docs/x.md"], True),
        # The running deck reads it, so a Markdown file is not docs by its suffix.
        (DECK, ["src/agentdeck/foo.md"], False),
        # The deploy installs these into every agent.
        (DECK, ["skills/dream/SKILL.md"], False),
        (DECK, ["docs/agents/lessons.md"], False),
        (DECK, ["scripts/install-skills.sh"], False),
        # The deploy runs these before it selects a commit: a failing one blocks it.
        (DECK, ["tests/test_poller_engine.py"], False),
        # The running deck serves these from its own checkout.
        (DECK, ["docs/diagrams/work-turn-endings.md"], False),
        (DECK, [".claude/skills/x/SKILL.md"], False),
        (DECK, [".claude/commands/x.md"], False),
        (DECK, ["docs/x.md", "src/agentdeck/app.py"], False),
        (DECK, [], False),
        # Another repository's README or docs may be what it serves.
        ("eerovil/site", ["README.md"], False),
        ("eerovil/site", ["docs/x.md"], False),
        ("eerovil/site", ["tests/x.py", ".claude/x.md", "AGENTS.md"], True),
    ],
)
def test_docs_only_is_a_fixed_list(repository, files, expected):
    assert docs_only(repository, files) is expected


def test_the_merge_message_names_the_same_paths():
    """The agent reads the rule in the message, so it must agree with the list (#6717)."""
    names, but = NOTHING_LIVE_TEXT.split("In this deck those files are")[1].split("but never")
    named = [re.findall(r"`([^`]+)`", part) for part in (names, but)]
    assert named[0] == ["docs/", "tests/", ".claude/"]
    assert len(named[1]) == 6
    for expected, paths in zip((True, False), named, strict=True):
        for path in paths:
            file = path.replace("*", "x.py") + ("x.md" if path.endswith("/") else "")
            assert docs_only(DECK, [file]) is expected, path


def _deploy_pattern(function: str) -> str:
    """The ``grep -Eq`` pattern of ``deploy-live.sh``'s ``function``."""
    text = (ROOT / "scripts" / "deploy-live.sh").read_text()
    body = text[text.index(f"{function}()") :]
    return re.search(r"grep -Eq '([^']+)'", body).group(1)


@shipped("scripts/deploy-live.sh")
@pytest.mark.parametrize(
    ("function", "pattern"),
    [("needs_skills_install", SKILLS_INSTALL), ("needs_poller_check", POLLER_CHECK)],
)
def test_the_deploys_own_patterns_are_the_ones_read(function, pattern):
    """A file the deploy installs or tests before it selects a commit is never docs-only."""
    assert pattern.pattern == _deploy_pattern(function)


#: Each docs-only path the deck's own code names, and why the running deck does not read
#: it at runtime. A new one fails: if the deck now reads that file, take it out of the
#: docs-only list in ``live_check_scope``; if it does not, add it here with its reason.
ALLOWED = {
    # A throwaway folder's files, which the check writes and has the CLI read.
    "scripts/check_locked_chat.py": {"CLAUDE.md"},
    # Policy files an agent's approval is cached against; read from a worker's checkout.
    "src/agentdeck/approval_cache.py": {"AGENTS.md", "CLAUDE.md"},
    # The list itself.
    "src/agentdeck/live_check_scope.py": {
        ".claude/",
        "AGENTS.md",
        "CHANGELOG.md",
        "CLAUDE.md",
        "CONTEXT.md",
        "README.md",
        "SETUP.md",
        "TODO.md",
        "docs/",
        "tests/",
    },
    # The guide in a locked chat's own folder, never this repository's.
    "src/agentdeck/providers/claude_code/locked.py": {"CLAUDE.md"},
    # The owner's global guide in the home and account folders, never this repository's.
    "src/agentdeck/worker_cuts.py": {".claude/CLAUDE.md", "CLAUDE.md"},
}

_MAYBE = re.compile(
    r"""["'](\./)?(tests|\.claude|docs|README|CHANGELOG|CONTEXT|SETUP|TODO|AGENTS|CLAUDE)\b"""
)


def _joined(node: ast.AST) -> list[str | None]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _joined(node.left) + _joined(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    return [None]


def _named_paths(source: str) -> set[str]:
    """The docs-only paths ``source`` names, as a string or a ``Path`` joined with ``/``."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        names = []
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            names.append("/".join(part for part in _joined(node) if part))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if len(node.value) < 120 and " " not in node.value:
                names.append(node.value)
        for name in names:
            name = name.removeprefix("./").lstrip("/")
            if name and docs_only(DECK, [name]):
                found.add(name)
    return found


#: The scan parses every source file that may name a docs-only path, about 2 MB of Python
#: that grows with the deck, so it runs as this many tests to stay under the per-test cap
#: (#3053, #5572).
SHARDS = 4


def _shards() -> list[dict[str, str]]:
    """The source files that may name a docs-only path, dealt into ``SHARDS`` parts.

    Each file goes, largest first, to the part with the least text so far, so the parts
    take about as long."""
    parts = [{} for _ in range(SHARDS)]
    sources = {}
    for path in [*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]:
        name = str(path.relative_to(ROOT))
        source = path.read_text(encoding="utf-8")
        if _MAYBE.search(source):
            sources[name] = source
    for name in sorted(sources, key=lambda name: (-len(sources[name]), name)):
        min(parts, key=lambda part: sum(map(len, part.values())))[name] = sources[name]
    return parts


@pytest.mark.parametrize("shard", range(SHARDS))
def test_the_deck_reads_no_docs_only_path_at_runtime(shard):
    """A docs-only merge is told there is nothing to check live (#4500); that holds only
    while the deck's code reads none of those files."""
    parts = _shards()
    # A file the list names that is gone, or no longer names any of these paths, falls
    # in no shard, so no shard's comparison would see its stale entry.
    assert set(ALLOWED) <= {name for part in parts for name in part}
    mine = parts[shard]
    named = {name: found for name, source in mine.items() if (found := _named_paths(source))}
    assert named == {name: paths for name, paths in ALLOWED.items() if name in mine}
