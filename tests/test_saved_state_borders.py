"""The borders of the new saved state (#6685): who may import whom, and who has SQL on what."""

import ast
import re
from collections import Counter, defaultdict
from functools import cache
from pathlib import Path

import pytest
from public_copy import shipped

ROOT = Path(__file__).parents[1]
SOURCE = ROOT / "src" / "agentdeck"
TABLES = ROOT / ".claude" / "codebase" / "saved-state-tables.md"

# From the bottom up: each may use only what is named here. Saving and Reading have their own.
MAY_IMPORT = {
    "chats": {"saving"},
    "chat_state": {"chats"},
    "core_says": {"chat_state", "core", "saving"},
    "chat_table": {"chat_state", "chats", "core_says", "reading", "reading.facts", "saving"},
}

# The new core's one-time import only reads, and goes away once it has been done.
NOT_YET = {"core/importing.py": {"chat_legs", "session_tokens"}}
# The test deck's copies are emptied of these, never the live file (saved-state-tables.md). Stays.
IN_COPIES = {"staging.py": {"session_tokens"}}
OLD_STEPS = "db_migrations.py"  # what was once done to a table, also to one that is gone
# Made in other files than the deck's database, or only for the length of one connection.
ELSEWHERE = re.compile(r"gh_shim_|github_|claims$|rows$|moved|chat_review_heads_")

lists_tables = shipped(str(TABLES.relative_to(ROOT)))


@cache
def _code() -> dict[str, str]:
    """Each file with the pieces of its long strings joined."""
    return {
        str(path.relative_to(SOURCE)): re.sub(r'"\s*\n\s*f?"', "", path.read_text())
        for path in SOURCE.rglob("*.py")
    }


def _used(code: str) -> set[str]:
    return set(re.findall(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+(?:main\.)?\"?(\w+)", code))


def _listed() -> dict[str, list[str]]:
    """The tables under each heading of the list."""
    found = defaultdict(list)
    for part in TABLES.read_text().split("\n## ")[1:]:
        for line in part.splitlines():
            if re.fullmatch(r"(`\w+` ?)+", line):
                found[part.splitlines()[0]] += re.findall(r"\w+", line)
    return found


@pytest.mark.parametrize("module", MAY_IMPORT)
def test_a_module_uses_only_what_is_below_it(module):
    tree = ast.parse((SOURCE / f"{module}.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            name = node.module or ""
            assert node.level or not name.startswith("agentdeck"), name
            if node.level:
                imported |= {name} if name else {alias.name for alias in node.names}
        elif isinstance(node, ast.Import):
            assert not any(alias.name.startswith("agentdeck") for alias in node.names)
    assert imported == MAY_IMPORT[module]


@lists_tables
def test_only_chats_has_sql_on_its_tables():
    own = set(_listed()["Staying: Chats"])
    assert _used(_code()["chats.py"]) & own, "the search finds nothing"
    found = {
        file: used
        for file, code in _code().items()
        if file not in ("chats.py", OLD_STEPS) and (used := _used(code) & own)
    }
    assert found == NOT_YET | IN_COPIES


@lists_tables
def test_every_table_has_one_place_in_the_list():
    listed = Counter(table for tables in _listed().values() for table in tables)
    assert [table for table, times in listed.items() if times > 1] == []
    made = {
        table
        for code in _code().values()
        for table in re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", code)
        if not ELSEWHERE.match(table)
    }
    assert len(made) > 100 and made - listed.keys() == set()


@lists_tables
def test_no_code_uses_an_archived_table():
    archived = set(_listed()["Archived at the clean-up"])
    used = {
        (file, table)
        for file, code in _code().items()
        if file != OLD_STEPS
        # A name alone in quotes may be put into a query later.
        for table in archived & (_used(code) | set(re.findall(r'"(\w+)"', code)))
    }
    # The poller has a setting with the same name as an old table.
    assert {table for _, table in used} <= {"light_review"}
    assert len(archived) > 40
