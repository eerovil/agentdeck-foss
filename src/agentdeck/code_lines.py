"""Changed lines of a diff with whole-line comments left out, counted in a local checkout.

GitHub's ``additions`` and ``deletions`` count every line, so a change that explains itself
in comments looks bigger, and grades worse, than its code (#4812). Telling a comment from
code needs the diff's text, and the owner asked for that without another GitHub call: so it
is read with ``git diff`` in a checkout of the repository on this host that already holds
both commits. Nothing here fetches. A checkout or commit that is missing, a git error or a
timeout is "unknown" (``None``), and every caller then keeps GitHub's own number.

A line is a comment only when it plainly is one on its own (``is_comment``). A line a diff
without context cannot place, like a block comment's middle ``* …`` (or C's ``*ptr = 1;``),
counts as code. One known gap is kept on purpose: a ``#`` line inside a Python string or a
shell heredoc reads as a comment, which no diff without context can tell apart; counting
every such line as code would undo the count for every commented Python file.

A count is kept for good: commits never change, so it stays true. An unknown is kept five
minutes, and only for the checkouts it was asked in, as a checkout or a fetch may bring the
commits in.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .poller_engine.workspace import github_repository

log = logging.getLogger(__name__)

_TIMEOUT_S = 6.0
_PARALLEL = 6
_CACHED = 500
# Checkouts remembered per repository, newest first: any one holding the commits will do,
# and a worktree shares its main checkout's objects.
_CHECKOUTS = 8
# How long an unknown answer stands before the commits are looked for again: long enough that
# a refresh pass does not run git for an uncountable head every time (a diff that times out
# waits 6 s), short enough that a fetch or a new checkout is picked up soon.
_UNKNOWN_S = 300.0
_COMMIT = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")

# YAML is left out: a block scalar (a workflow's ``run: |``) holds shell whose ``#`` lines a
# diff without context cannot tell from YAML's own comments.
_HASH = frozenset({".py", ".pyi", ".sh", ".bash", ".zsh", ".toml", ".rb", ".pl"})
_SLASH = frozenset(
    {
        *(".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".c", ".h", ".cc", ".cpp", ".hpp"),
        *(".go", ".rs", ".java", ".kt", ".kts", ".swift", ".cs", ".scala", ".dart"),
    }
)
# ``#`` lines that steer how the file runs or is read, so they are code.
_HASH_CODE = (
    *("#!", "# -*-", "# coding:", "# coding=", "# encoding:", "# encoding="),
    *("# vim: set fileencoding", "# frozen_string"),
)
_BLOCK = _SLASH | {".css", ".scss", ".less"}
# Sass and Less have ``//`` line comments; plain CSS does not.
_SLASH_ONLY = frozenset({".scss", ".less"})
_DASH = frozenset({".sql", ".lua", ".hs"})
_MARKUP = frozenset({".html", ".htm", ".xml", ".svg"})
# ``//`` lines that steer the build or the compiler, so they are code: Go's build and
# generate directives and cgo's exports.
_SLASH_CODE = ("//go:", "// +build", "//export ")
# TypeScript's triple-slash references are directives; C#'s ``/// <summary>`` is a doc comment.
_TRIPLE_SLASH_CODE = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
# Haskell's ``--`` starts a comment only when no other symbol follows the dashes: ``-->``
# is an operator.
_HS_SYMBOLS = frozenset("!#$%&*+./<=>?@\\^|~:")


def is_comment(path: str, line: str) -> bool:
    """Whether ``line`` (a diff line's text, its ``+``/``-`` taken off) of ``path`` is a whole
    comment and nothing else, by the file's type. A blank line and a file type not listed
    here are not; nor is a line starting ``*`` or ``/*`` that does not close on itself."""
    text = line.strip()
    if not text:
        return False
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _HASH:
        # A shebang, an encoding declaration or Ruby's magic comment changes how the file
        # runs, so it is code (#4812 review).
        return text.startswith("#") and not text.startswith(_HASH_CODE)
    if suffix in _DASH:
        if suffix == ".hs":
            rest = text.lstrip("-")
            return len(text) - len(rest) >= 2 and not _hs_symbol(rest[:1])
        return text.startswith("--")
    if suffix in _SLASH | _SLASH_ONLY and text.startswith("//"):
        if suffix in _TRIPLE_SLASH_CODE and text.startswith("/// <"):
            return False
        return not text.startswith(_SLASH_CODE)
    if suffix in _BLOCK:
        return _closes_on_itself(text, "/*", "*/")
    if suffix in _MARKUP:
        return _closes_on_itself(text, "<!--", "-->")
    return False


def _hs_symbol(char: str) -> bool:
    """Whether ``char`` is a Haskell operator symbol: ASCII ones, and any Unicode symbol or
    punctuation (``--→`` is an operator, #4817 review)."""
    if not char:
        return False
    if char in _HS_SYMBOLS:
        return True
    return not char.isascii() and unicodedata.category(char)[0] in "SP"


def _closes_on_itself(text: str, start: str, end: str) -> bool:
    """A one-line block comment with nothing after it: ``/* a */``, not ``/* a */ x();``."""
    return (
        text.startswith(start)
        and len(text) >= len(start) + len(end)
        and text.find(end, len(start)) == len(text) - len(end)
    )


#: How a diff changes a file as a whole, so its line count does not say how much changed
#: (#5296): it creates it, deletes it, or changes it with no text line to count (a binary
#: file, a mode, or a submodule, whose one line stands for another repository's code).
CREATED, DELETED, UNCOUNTED = "created", "deleted", "uncounted"


@dataclass(frozen=True)
class Counted:
    """A diff's code lines: ``files`` maps each changed file (its new name; a deleted file's
    old one) to its added and removed lines that are not comments, ``renamed`` holds both
    names of every rename, and ``whole`` maps a file changed as a whole to how (``CREATED``,
    ``DELETED`` or ``UNCOUNTED``). A file with only comment lines changed is not in it."""

    files: Mapping[str, tuple[int, int]]
    renamed: frozenset[str] = frozenset()
    whole: Mapping[str, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(added + removed for added, removed in self.files.values())

    def sizes(self) -> dict[str, int]:
        """Lines added plus removed per file, as ``work_router.compared_changes`` gives them."""
        return {name: added + removed for name, (added, removed) in self.files.items()}


def _header_path(value: str) -> str | None:
    """The path of a ``--- a/x``/``+++ b/x`` header's value; None for ``/dev/null``.

    Git ends a name holding a space with a tab, which is cut. A quoted name (one git had to
    escape) gives "": the caller then cannot name the file and counts nothing."""
    value = value.split("\t", 1)[0]
    if value == "/dev/null":
        return None
    if value.startswith('"'):
        return ""
    return value[2:] if value[:2] in ("a/", "b/") else value


def _git_header(line: str) -> str:
    """The new name in a ``diff --git a/x b/y`` header, "" when it cannot be split surely."""
    body = line[len("diff --git ") :]
    if body.startswith('"') or body.count(" b/") != 1:
        return ""
    old, new = body.split(" b/")
    return new if old.startswith("a/") and old[2:] == new else ""


def count_patch(patch: str) -> Counted | None:
    """``Counted`` from ``git diff -U0`` output; None when any file in it cannot be named."""
    files: dict[str, tuple[int, int]] = {}
    renamed: set[str] = set()
    whole: dict[str, str] = {}
    name: str | None = None
    old = new = how = ""
    in_hunk = False
    added = removed = 0

    def close() -> bool:
        if name is None:
            return True
        path = new or old or name
        if not path:
            return False
        held = files.get(path, (0, 0))
        files[path] = (held[0] + added, held[1] + removed)
        if how or not in_hunk:
            whole[path] = how or UNCOUNTED
        return True

    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            if not close():
                return None
            name, old, new, in_hunk, added, removed = _git_header(line), "", "", False, 0, 0
            how = ""
            continue
        if name is None:
            continue
        if in_hunk:
            if line.startswith("+") and not is_comment(new or old or name, line[1:]):
                added += 1
            # A removed line is read by the file's old name: a rename can change its type.
            elif line.startswith("-") and not is_comment(old or new or name, line[1:]):
                removed += 1
            elif line.startswith("@@"):
                continue
            continue
        if line.startswith("@@"):
            in_hunk = True
        elif line.startswith("new file mode "):
            how = CREATED
        elif line.startswith("deleted file mode "):
            how = DELETED
        elif line.startswith("index ") and line.endswith(" 160000"):
            how = UNCOUNTED  # a submodule moved to another commit
        elif line.startswith("rename from "):
            old = line[len("rename from ") :]
            renamed.add(old)
        elif line.startswith("rename to "):
            new = line[len("rename to ") :]
            renamed.add(new)
        elif line.startswith("--- "):
            old = _header_path(line[4:]) or old
        elif line.startswith("+++ "):
            new = _header_path(line[4:]) or ""
            # A deleted file keeps its old name; a quoted new name stays "" and fails close.
            if line[4:].split("\t", 1)[0] == "/dev/null":
                new = old
    if not close():
        return None
    if any(item.startswith('"') or not item for item in renamed):
        return None
    return Counted(files, frozenset(renamed), whole)


class LocalCounter:
    """The checkouts the deck has seen per repository, and the counts made in them.

    One per process (``COUNTER``), used from the event loop only: the dicts change with no
    ``await`` between a read and its write, so it needs no lock."""

    def __init__(self) -> None:
        self._checkouts: dict[str, list[str]] = {}
        self._counted: OrderedDict[tuple[str, str, str, bool], Counted] = OrderedDict()
        self._unknown: OrderedDict[tuple, float] = OrderedDict()
        self._limit = asyncio.Semaphore(_PARALLEL)

    def remember(self, repository: str, checkout: str) -> None:
        """``checkout`` is a checkout of ``repository`` (its ``origin``), newest first."""
        held = self._checkouts.setdefault(repository.lower(), [])
        if checkout in held:
            held.remove(checkout)
        held.insert(0, checkout)
        del held[_CHECKOUTS:]

    def has_checkout(self, repository: str) -> bool:
        """Whether a checkout of ``repository`` is remembered."""
        return bool(self._checkouts.get(repository.lower()))

    def held(self, repository: str, base: str, head: str) -> Counted | None:
        """The count already made for ``base...head``, or None: a synchronous read for the
        Work overview, which runs no git. Keyed by the base too, as a pull request retargeted
        or a base that took in commits the head shares has another diff (#4812 review)."""
        return self._counted.get((repository.lower(), base.lower(), head.lower(), False))

    async def count(
        self,
        repository: str,
        base: str,
        head: str,
        *,
        ancestor: bool = False,
        candidates: Sequence[str] = (),
    ) -> Counted | None:
        """The code lines of ``base...head`` in a remembered checkout of ``repository``, or
        None when none holds both commits or git fails. ``ancestor`` also requires ``base``
        to be an ancestor of ``head`` (a fix on top of a reviewed head, not a rewrite).

        ``candidates`` are tried first: paths nobody checked, such as the cwds of a Work's
        chats. One is remembered only once a count in it worked, so a deleted or unrelated
        path never takes a place from a checkout that holds the commits (#4812)."""
        # Commit ids only: anything else would reach git as an argument (#4822 helpers).
        if not repository or not _COMMIT.fullmatch(base) or not _COMMIT.fullmatch(head):
            return None
        key = (repository.lower(), base.lower(), head.lower(), ancestor)
        done = self._counted.get(key)
        if done is not None:
            return done
        remembered = self._checkouts.get(repository.lower(), ())
        checkouts = tuple(dict.fromkeys((*candidates, *remembered)))
        # An unknown is kept only briefly and for the checkouts it was asked in: one remembered
        # since is tried at once (#4812 helpers).
        # By the set of checkouts, not their order: remembering one moves it to the front.
        tried = (*key, tuple(sorted(checkouts)))
        if self._unknown.get(tried, 0.0) > time.monotonic():
            return None
        for checkout in checkouts:
            counted = await self._count_in(checkout, base, head, ancestor)
            if counted is not None:
                self._keep(key, counted)
                if checkout not in remembered:
                    self.remember(repository, checkout)
                return counted
            # A candidate whose origin names the repository is a checkout still waiting for
            # the commits: remembered, so it is tried again; a deleted or unrelated one is not.
            if checkout not in remembered and await self._origin(checkout) == repository.lower():
                self.remember(repository, checkout)
        self._unknown[tried] = time.monotonic() + _UNKNOWN_S
        while len(self._unknown) > _CACHED:
            self._unknown.popitem(last=False)
        return None

    def _keep(self, key: tuple[str, str, str, bool], counted: Counted) -> None:
        self._counted[key] = counted
        self._counted.move_to_end(key)
        while len(self._counted) > _CACHED:
            self._counted.popitem(last=False)

    async def _count_in(
        self, checkout: str, base: str, head: str, ancestor: bool
    ) -> Counted | None:
        for sha in (base, head):
            if await self._git(checkout, "cat-file", "-e", f"{sha}^{{commit}}") is None:
                return None
        if ancestor:
            if await self._git(checkout, "merge-base", "--is-ancestor", base, head) is None:
                return None
        patch = await self._git(
            checkout,
            *("-c", "core.quotePath=false", "diff", "-U0", "-M", "--no-color"),
            *("--no-ext-diff", "--no-textconv", f"{base}...{head}"),
        )
        return count_patch(patch) if patch is not None else None

    async def _origin(self, checkout: str) -> str | None:
        remote = await self._git(checkout, "remote", "get-url", "origin")
        named = github_repository(remote) if remote is not None else None
        return named.lower() if named else None

    async def _git(self, checkout: str, *args: str) -> str | None:
        """Git's output, or None for any failure: a non-zero exit, an error or the timeout."""
        try:
            async with self._limit:
                process = await asyncio.create_subprocess_exec(
                    "git",
                    "-C",
                    checkout,
                    *args,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    stdout, _ = await asyncio.wait_for(process.communicate(), _TIMEOUT_S)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
                    return None
                except asyncio.CancelledError:
                    # A cancelled caller leaves no git running behind it.
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    raise
        except OSError as exc:
            log.debug("code lines: git in %s failed: %s", checkout, exc)
            return None
        if process.returncode != 0:
            return None
        return stdout.decode("utf-8", "replace")


COUNTER = LocalCounter()


def recounted_row(repository: str, row: object) -> object:
    """``row`` with each file's ``additions`` and ``deletions`` counted without whole-line
    comments, when a local checkout counted its head (#4812); else as it is.

    A copy: the cached row itself keeps GitHub's numbers, which the webhook write-through
    compares against. A file the count does not name keeps GitHub's numbers too. The Work
    row and the chat page's PR chip (#4967) both read their size through this."""
    files = row.get("files") if isinstance(row, dict) else None
    head = row.get("headRefOid") if isinstance(row, dict) else None
    base = row.get("baseRefOid") if isinstance(row, dict) else None
    if not isinstance(files, list) or not all(isinstance(sha, str) and sha for sha in (head, base)):
        return row
    counted = COUNTER.held(repository, base, head)
    if counted is None:
        return row
    lines = counted.files

    def recount(item: object) -> object:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or path not in lines:
            return item
        return {**item, "additions": lines[path][0], "deletions": lines[path][1]}

    return {**row, "files": [recount(item) for item in files]}
