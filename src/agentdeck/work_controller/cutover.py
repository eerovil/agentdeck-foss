"""The cutover's one import (#5827): today's open Works into the Work Controller's tables.

Offline and forward-only: it runs once, with every writer of the database stopped, on a
backup that was checked to restore. A failure is fixed forward, never rolled back.

It copies only what the Controller cannot read back from GitHub: each open Work's issue (its
``works`` row), its pull-request links (from today's session registrations) and its current
main chat (one ``started`` record naming the chat the deck already runs). The legacy tables,
the review history (``review_events``, ``review_events_kept``) and the platform stores stay
where they are, unchanged; the Controller does not read that history, so a pull's first
review after the cutover is a new one (#5818's ruling). Nothing in flight moves:
no Ready, approval, pending action, live check, round, hold, release or transfer. Each
imported Work's agent is asked once, after dispatch is switched on, to give Ready again
(``policy.CUTOVER_KIND``).

Run it as ``python -m agentdeck.work_controller.cutover --config <toml>``; ``--commit``
writes, without it the command opens the database read-only and only reports what it would
write. With ``--commit`` it first plans, then brings the schema up to date exactly as the new
code's first start would (kept even if the import then stops: the deck's start makes the same
tables), then imports and compares the Works in one exclusive transaction. Only open issues with any
of the repository's start labels are imported, as at the Controller's own intake.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import policy as p

#: The legacy start of a Work's agent: its action id is also the chat's session token.
LEGACY_START = "work-start-%"


class Stop(Exception):
    """A fact the import needs is missing or contradicts another: nothing is written."""


@dataclass(frozen=True)
class Imported:
    work_id: str
    #: The main chat (its canonical id) and its newest leg's session key.
    chat_id: str
    session_key: str
    #: A session token of the main chat: the Controller asks the web which chat it names now.
    token: str
    #: ``(pull, target, registering session key, registered at)``, in registration order.
    links: tuple[tuple[str, str, str, str], ...]
    #: The linked pull requests the old deck had already merged: no "merged outside" warning.
    merged: tuple[str, ...] = ()


def _rows(c: sqlite3.Connection, sql: str, params: tuple = ()) -> list[tuple]:
    return c.execute(sql, params).fetchall()


def main_chat(c: sqlite3.Connection, work_id: str) -> tuple[str, list[str], str] | None:
    """``(chat id, its legs' session keys oldest first, a token of the chat)`` of the Work's
    main chat by today's rule: the chat its newest legacy start bound, else the first side
    chat bound after that start (``db._OWN_CHAT_CTE``), else the newest chat of a poller Run
    of the Work. None: the Work has no main chat. Stop: it has one the import cannot follow."""
    key, token = "", ""
    for action_id, reserved_at in _rows(
        c,
        "SELECT action_id, reserved_at FROM work_actions WHERE lower(work_id) = ?"
        " AND action_id LIKE ? ORDER BY reserved_at DESC LIMIT 1",
        (work_id, LEGACY_START),
    ):
        found = _rows(c, "SELECT session_key FROM session_tokens WHERE token = ?", (action_id,))
        if found:
            key, token = str(found[0][0]), str(action_id)
        else:
            side = _rows(
                c,
                "SELECT session_key FROM session_work_bindings WHERE lower(work_id) = ?"
                " AND evidence = 'side_chat' AND bound_at >= ? ORDER BY bound_at LIMIT 1",
                (work_id, reserved_at),
            )
            if not side:
                raise Stop(f"{work_id}: its start {action_id} names no chat")
            key = str(side[0][0])
    if not key:
        runs = _rows(
            c,
            "SELECT session_key FROM session_run_bindings WHERE lower(work_id) = ?"
            " ORDER BY bound_at DESC LIMIT 1",
            (work_id,),
        )
        if not runs:
            return None
        key = str(runs[0][0])
    leg = _rows(c, "SELECT chat_id FROM chat_legs WHERE session_key = ?", (key,))
    chat = str(leg[0][0]) if leg else key
    alias = _rows(c, "SELECT chat_id FROM chat_aliases WHERE alias_chat_id = ?", (chat,))
    chat = str(alias[0][0]) if alias else chat
    legs = [
        str(k)
        for (k,) in _rows(
            c,
            "SELECT session_key FROM chat_legs WHERE chat_id = ? OR chat_id IN"
            " (SELECT alias_chat_id FROM chat_aliases WHERE chat_id = ?) ORDER BY added_at",
            (chat, chat),
        )
    ] or [key]
    if not token:
        marks = ",".join("?" * len(legs))
        found = _rows(
            c,
            f"SELECT token FROM session_tokens WHERE session_key IN ({marks})"
            " ORDER BY created_at LIMIT 1",
            tuple(legs),
        )
        if not found:
            raise Stop(f"{work_id}: no session token names its main chat {chat}")
        token = str(found[0][0])
    return chat, legs, token


def registrations(
    c: sqlite3.Connection, work_id: str, legs: list[str]
) -> list[tuple[str, str, str]]:
    """``(pull, session key, added at)`` of each pull request placed in the Work today:
    registered for it by name, or registered with no Work by a leg of its main chat."""
    marks = ",".join("?" * len(legs))
    return [
        (f"{str(repo).lower()}#{int(number)}", str(key), str(at))
        for repo, number, key, at in _rows(
            c,
            "SELECT repository, number, session_key, added_at FROM session_pull_requests"
            f" WHERE lower(work_id) = ? OR (work_id = '' AND session_key IN ({marks}))"
            " ORDER BY added_at",
            (work_id, *legs),
        )
    ]


async def plan(c: sqlite3.Connection, github, repos) -> tuple[list[Imported], list[str]]:
    """What the import would write, and one line for each open Work it leaves to the
    Controller's own start. Reads only. Stop on any fact it cannot read or that conflicts."""
    repos = {k.lower(): v for k, v in repos.items()}
    managed = set(repos)
    open_issues: set[str] = set()
    for repository in sorted(managed):
        for label in repos[repository].labels:
            found = await github.labelled_open_issues(repository, label)
            if found is None:
                raise Stop(f"{repository}: its open issues could not be read")
            open_issues.update(i.lower() for i in found)
    tables = {str(t) for (t,) in _rows(c, "SELECT name FROM sqlite_master WHERE type='table'")}
    known = {
        str(w).lower()
        for (w,) in _rows(
            c,
            # A database the new code never opened has no lifecycle table yet (a dry run).
            ("SELECT work_id FROM work_lifecycle UNION " if "work_lifecycle" in tables else "")
            + "SELECT work_id FROM work_actions WHERE substr(action_id, 1, 3) = 'wc-'",
        )
    }
    works: list[Imported] = []
    left: list[str] = []
    # Who holds each pull request already: a Work the Controller has (its active links) and
    # a Work left without a chat (what was registered for it by name). An imported Work that
    # claims one of these stops the import, whatever order the issues come in.
    owner: dict[str, str] = {}
    if "work_pull_links" in tables:
        # Replayed per Work, as the Controller reads links: one Work's remove never hides
        # another Work's active add of the same pull.
        newest = {
            (str(w).lower(), str(pull)): str(e)
            for w, pull, e in _rows(
                c, "SELECT work_id, pull, event FROM work_pull_links ORDER BY seq"
            )
        }
        for (work_id, pull), event in sorted(newest.items()):
            if event == "add" and owner.setdefault(pull, work_id) != work_id:
                raise Stop(f"{pull}: placed in both {owner[pull]} and {work_id}")
    chats: dict[str, tuple[str, list[str], str]] = {}
    for issue in sorted(open_issues):
        work_id = p.work_id_of(issue)
        if work_id in known:
            continue
        chat = main_chat(c, work_id)
        if chat is not None:
            chats[work_id] = chat
            continue
        for pull, _by, _at in registrations(c, work_id, []):
            if owner.setdefault(pull, work_id) != work_id:
                raise Stop(f"{pull}: placed in both {owner[pull]} and {work_id}")
    for issue in sorted(open_issues):
        work_id = p.work_id_of(issue)
        if work_id in known:
            left.append(f"{work_id}: already in the Controller, left as it is")
            continue
        if work_id not in chats:
            left.append(f"{work_id}: no chat yet; the Controller's start rules decide")
            continue
        chat_id, legs, token = chats[work_id]
        links: dict[str, tuple[str, str, str, str]] = {}
        merged: list[str] = []
        for pull, by, at in registrations(c, work_id, legs):
            if pull in links:
                continue  # one link per pull request: the first registration's
            if owner.setdefault(pull, work_id) != work_id:
                raise Stop(f"{pull}: placed in both {owner[pull]} and {work_id}")
            if pull.partition("#")[0] not in managed:
                raise Stop(f"{work_id}: {pull} is in a repository the Controller does not manage")
            fact = await github.pull(pull)
            if fact is None or not fact.base:
                raise Stop(f"{work_id}: {pull} could not be read")
            links[pull] = (pull, fact.base, by, at)
            if fact.state == "MERGED":
                merged.append(pull)
        works.append(
            Imported(work_id, chat_id, legs[-1], token, tuple(links.values()), tuple(merged))
        )
    return works, left


def apply(c: sqlite3.Connection, works: list[Imported]) -> None:
    """Write the plan in one exclusive transaction, read it back, and commit only when it
    matches; any mismatch rolls the whole import back."""
    c.isolation_level = None
    c.execute("BEGIN EXCLUSIVE")
    try:
        now = datetime.now(UTC).isoformat()
        for w in works:
            if _rows(c, "SELECT 1 FROM work_lifecycle WHERE work_id = ?", (w.work_id,)):
                raise Stop(f"{w.work_id}: the Controller holds it already")
            c.execute(
                "INSERT OR IGNORE INTO works(work_id, source_kind, source_key, created_at)"
                " VALUES (?, 'github_issue', ?, ?)",
                (w.work_id, p.issue_of(w.work_id), now),
            )
            detail = {
                "session_key": w.session_key,
                "attempt": w.token,
                "chat_id": w.chat_id,
                "migrated": True,
                "merged_before": list(w.merged),
            }
            c.execute(
                "INSERT INTO work_lifecycle(work_id, event, at, detail)"
                " VALUES (?, 'started', ?, ?)",
                (w.work_id, now, json.dumps(detail)),
            )
            for pull, target, by, at in w.links:
                c.execute(
                    "INSERT INTO work_pull_links(work_id, pull, target, event, at, by_chat)"
                    " VALUES (?, ?, ?, 'add', ?, ?)",
                    (w.work_id, pull, target, at, by),
                )
        for w in works:
            _compare(c, w)
    except BaseException:
        c.execute("ROLLBACK")
        raise
    c.execute("COMMIT")


def _compare(c: sqlite3.Connection, w: Imported) -> None:
    """Stop unless the Controller's own reads give back exactly what was planned."""
    from .store import _active

    started = _rows(
        c, "SELECT detail FROM work_lifecycle WHERE work_id = ? AND event = 'started'", (w.work_id,)
    )
    detail = json.loads(started[0][0]) if len(started) == 1 else {}
    wanted = {"session_key": w.session_key, "attempt": w.token, "chat_id": w.chat_id}
    if any(detail.get(k) != v for k, v in wanted.items()):
        raise Stop(f"{w.work_id}: its main chat reads back as {detail}")
    if _active(c, w.work_id) != {pull: target for pull, target, *_ in w.links}:
        raise Stop(f"{w.work_id}: its pull requests read back differently")
    if not _rows(c, "SELECT 1 FROM works WHERE work_id = ?", (w.work_id,)):
        raise Stop(f"{w.work_id}: its works row is missing")


async def _main(argv: list[str]) -> int:
    from ..config import load_config
    from ..db import ensure_deck_schema
    from .github import GhGitHub

    args = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    args.add_argument("--config", required=True, help="the deck's config file")
    args.add_argument("--db", help="the database; the config's by default")
    args.add_argument("--commit", action="store_true", help="write; without it, only report")
    opts = args.parse_args(argv)
    config = load_config(Path(opts.config))
    repos = {r.repository.lower(): r for r in config.work_controller.repositories}
    path = Path(opts.db or config.history.db_path).expanduser()
    # A dry run writes nothing, not even the new code's tables: read-only.
    c = (
        sqlite3.connect(path)
        if opts.commit
        else sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    )
    try:
        # Plan first: a stop then leaves the database exactly as it was.
        works, left = await plan(c, GhGitHub(), repos)
        for w in works:
            links = ", ".join(f"{pull}->{target}" for pull, target, *_ in w.links) or "none"
            print(f"import {w.work_id}: chat {w.chat_id} ({w.session_key}); pulls {links}")
        for line in left:
            print(f"leave  {line}")
        if opts.commit:
            ensure_deck_schema(c)  # the new code's tables, as its first start would make them
            apply(c, works)
            print(f"committed {len(works)} Works")
    except Stop as exc:
        print(f"STOP: {exc}; no Work was imported", file=sys.stderr)
        return 2
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
