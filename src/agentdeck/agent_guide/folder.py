"""Reads the rule folder: named entries, each with the lines its readers never see (#6673).

A file is a list of entries. An entry is ``=== name``, its lines (``why:``, ``issue:``,
``asked:`` and what limits it), an empty line and its text. A damaged file is refused here, so
a wrong rule stops the test run and never reaches a chat.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

RULES = Path(__file__).with_name("rules")
#: Left out of the public copy with everything in it; the texts are then made without it.
PRIVATE = "private"

_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
_REQUIRED = ("why", "issue", "asked")
#: What limits an entry: the programs it is for, the facts it needs, the kinds that leave it
#: out (``work`` or ``work/claude_code``) and the kinds outside its file that take it too.
_LISTS = ("only", "needs", "not", "also")
#: A page's own: when to read it, and whether start texts list it with that moment. A page
#: that a rule names in its own words is not listed.
_PAGE = ("when", "listed", "otherwise")


@dataclass(frozen=True)
class Entry:
    name: str
    #: The file it is in, under ``rules/`` and without ``private/``: ``shared``, ``pages/waits``.
    file: str
    text: str
    why: str
    issue: str
    asked: str
    only: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    not_for: tuple[str, ...] = ()
    also: tuple[str, ...] = ()
    when: str = ""
    listed: str = ""
    #: What a page says where a tool it needs is not set up.
    otherwise: str = ""
    private: bool = False


def _entry(block: str, file: str, private: bool) -> Entry:
    head, _, text = block.partition("\n\n")
    name, *lines = head.split("\n")
    values: dict[str, str] = {}
    for line in lines:
        key, colon, value = line.partition(": ")
        if not colon or key not in (*_REQUIRED, *_LISTS, *_PAGE) or key in values:
            raise ValueError(f"rule {name!r} in {file}: cannot read the line {line!r}")
        values[key] = value.strip()
    missing = [key for key in _REQUIRED if not values.get(key)]
    if missing or not _NAME.fullmatch(name) or not text.strip():
        raise ValueError(f"rule {name!r} in {file}: a bad name, no text, or no {missing}")
    lists = {key: tuple(values.pop(key, "").replace(",", " ").split()) for key in _LISTS}
    lists["not_for"] = lists.pop("not")
    return Entry(name, file, text.strip("\n"), private=private, **values, **lists)


def read_folder(root: Path = RULES, *, private: bool = True) -> dict[str, Entry]:
    """Every entry by name, in the folder's order: files by name, private ones last."""
    entries: dict[str, Entry] = {}
    files = sorted(root.rglob("*.txt"), key=lambda p: (PRIVATE in p.relative_to(root).parts, p))
    for path in files:
        parts = [part for part in path.relative_to(root).with_suffix("").parts]
        hidden = parts[0] == PRIVATE
        if hidden and not private:
            continue
        file = "/".join(parts[1:] if hidden else parts)
        before, *blocks = re.split(r"(?m)^=== ", path.read_text(encoding="utf-8"))
        if before.strip() or not blocks:
            raise ValueError(f"{file} does not start with a named rule")
        for block in blocks:
            entry = _entry(block, file, hidden)
            if entry.name in entries:
                raise ValueError(f"two rules are named {entry.name!r}")
            entries[entry.name] = entry
    return entries
