"""Cross-process review handoff. The fence survives both web and services restarts."""

from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from .review_refs import ReviewBusy

DESIGN = re.compile(r"Design review of (\S+#\d+) \((\d+)\)", re.I)
HELD = "ChatGPT reviews are retired on this deck. Use the managed review queue."


@contextmanager
def fence(board, exclusive=False):
    base = Path(board.nudge_state_file).expanduser().parent
    base.mkdir(parents=True, exist_ok=True)
    with (base / "review-cutover.lock").open("a") as lock:
        try:
            fcntl.flock(lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReviewBusy("Review handoff in progress") from exc
        yield base / "review-cutover"


def phase(path):
    try:
        return path.read_text().strip() or "draining"
    except FileNotFoundError:
        return "legacy"


def mark(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def active(board):
    with fence(board) as path:
        return phase(path) == "active"


def begin(board):
    with fence(board, True) as path:
        if phase(path) == "legacy":
            mark(path, "draining")


@contextmanager
def allow(board, *, ordinary=False, create=False):
    with fence(board) as path:
        state = phase(path)
        if state == "draining" and ordinary:
            if not create:
                raise ReviewBusy("Worker starts paused during review handoff. The chat is queued.")
        elif state != "legacy" and not (state == "active" and ordinary):
            raise ReviewBusy(HELD)
        yield


def legacy(fn):
    @wraps(fn)
    async def guarded(config, *args, **kwargs):
        with allow(config):
            return await fn(config, *args, **kwargs)

    return guarded


def fallback(fn):
    @wraps(fn)
    async def guarded(self, *args, **kwargs):
        try:
            with allow(self._config):
                return await fn(self, *args, **kwargs)
        except ReviewBusy:
            return None if fn.__name__ == "tick" else (False, HELD)

    return guarded


async def pages(endpoint):
    from .chat_review import _gh_json

    result = await _gh_json(["gh", "api", "--paginate", "--slurp", endpoint], what="review handoff")
    if (
        not isinstance(result, list)
        or not result
        or not all(isinstance(page, list) for page in result)
    ):
        raise ReviewBusy("Incomplete board inventory")
    return [item for page in result for item in page]


async def inventory(board):
    from . import chat_review

    found = {}
    for issue in await pages(f"repos/{board.repository}/issues?state=open&per_page=100"):
        title = issue["title"]
        design = DESIGN.fullmatch(title)
        if design:
            targets = [["design:" + design[1].lower(), "comment-" + design[2]]]
        elif chat_review.review_target(title):
            body = issue["body"] or ""
            background = chat_review.background_pulls(body)
            targets = [
                [f"{repo.lower()}#{n}", head]
                for (repo, n), head in chat_review.pinned_heads(body, title).items()
                if (repo, n) not in background
            ]
            if not targets:
                raise ReviewBusy(f"Cannot identify review #{issue['number']}")
        else:
            continue
        found[str(issue["number"])] = targets
    return found


async def unclaimed(board, number):
    from .chat_board import WORKING_LABEL

    events = await pages(f"repos/{board.repository}/issues/{number}/events?per_page=100")
    return not any(e["event"] == "labeled" and e["label"]["name"] == WORKING_LABEL for e in events)


def fallback_chats(board):
    from .review_fallback import ledger_path

    try:
        chats = json.loads(ledger_path(board).read_text())["chats"]
    except FileNotFoundError:
        return set()
    if not isinstance(chats, dict) or not all(isinstance(v, list) for v in chats.values()):
        raise ReviewBusy("Fallback starts unreadable")
    return {key for key, rows in chats.items() if rows}


async def drain(config, pool, settled=()):
    """Run after the operator has confirmed remote workers and fallback launches are idle."""
    from . import chat_review

    board = config.chat_board
    found = await inventory(board)
    fallback = fallback_chats(board)
    with pool.write() as c:
        for source, targets in found.items():
            value = json.dumps(targets)
            c.execute("INSERT OR IGNORE INTO review_transfer VALUES(?,?,'open')", (source, value))
            saved = c.execute(
                "SELECT payload,status FROM review_transfer WHERE source=?", (source,)
            ).fetchone()
            if saved["payload"] != value or saved["status"] not in ("open", "closing"):
                raise ReviewBusy("Review changed during handoff")
    for row in pool.rows("SELECT * FROM review_transfer WHERE status IN ('open','closing')"):
        source = row["source"]
        from .review_refs import target_closed

        if source in fallback or not await unclaimed(board, source):
            if (
                source in settled
                and source not in found
                and await target_closed(board.repository, int(source)) is True
            ):
                with pool.write() as c:
                    c.execute(
                        "UPDATE review_transfer SET status='claimed' WHERE source=?", (source,)
                    )
                continue
            raise ReviewBusy(f"Review #{source} was claimed. Verify its verdict before proceeding.")
        if source in found:
            if row["status"] == "closing":
                raise ReviewBusy(f"Confirm outstanding close of #{source} before proceeding")
            with pool.write() as c:
                c.execute("UPDATE review_transfer SET status='closing' WHERE source=?", (source,))
            if not await chat_review.close_issue(
                board.repository,
                int(source),
                "Pending review transferred to the deck's managed queue.",
            ):
                raise ReviewBusy("Could not confirm review closure")
        if await target_closed(board.repository, int(source)) is not True or not await unclaimed(
            board, source
        ):
            raise ReviewBusy("Review closure or claim state is uncertain")
        with pool.write() as c:
            c.execute("UPDATE review_transfer SET status='queued' WHERE source=?", (source,))
    if await inventory(board):
        raise ReviewBusy("Review board has not drained")


async def pending_inventory(config, pool, settled):
    from . import chat_review, design_review, review_refs
    from .work_router import DESIGN, PendingActions, pending_path

    pending = PendingActions(pending_path(config.github_webhook.path))
    entries = pending.entries
    if pending.unread:
        raise ReviewBusy("Pending reservations unreadable")
    for entry in entries.values():
        if entry.get("kind") != DESIGN or not entry.get("comment"):
            continue
        if entry.get("verdict_comment"):
            raise ReviewBusy("Original design verdict still being delivered")
        if entry.get("chat"):
            board = config.chat_board
            chat = entry["chat"]
            repo, _, source = chat.partition("#")
            ref, comment = entry["issue"], entry["comment"]
            target = ["design:" + ref, "comment-" + comment]
            if repo.lower() != board.repository.lower() or not source.isdigit():
                raise ReviewBusy(f"Verify the original design board for {chat}")
            rows = pool.rows("SELECT * FROM review_transfer WHERE source=?", (source,))
            if rows and target not in json.loads(rows[0]["payload"]):
                raise ReviewBusy(f"Check mismatched design transfer for {chat}")
            if rows and rows[0]["status"] == "queued":
                continue
            original = await chat_review._gh_json(
                ["gh", "api", f"repos/{board.repository}/issues/{source}"], what=chat
            )
            if (
                original["state"] != "closed"
                or original["number"] != int(source)
                or original["title"].lower() != design_review.chat_title(ref, comment).lower()
            ):
                raise ReviewBusy(f"Verify closed design chat {chat} for {ref} comment {comment}")
            issue_repo, _, n = ref.partition("#")
            closed = await review_refs.target_closed(issue_repo, int(n))
            if closed is None:
                raise ReviewBusy(f"Verify whether {ref} is still open")
            recorded = design_review.Verdicts.beside(config.review.ledger_path).of(ref, strict=True)
            if not closed and comment not in recorded:
                comments = await pages(f"repos/{issue_repo}/issues/{n}/comments?per_page=100")
                latest = design_review.newest_design(comments)
                if latest and str(latest["id"]) == comment:
                    for item in comments:
                        verdict = design_review.chat_verdict_of(item["body"])
                        if verdict and verdict.issue == ref and verdict.comment == comment:
                            raise ReviewBusy(
                                f"Reconcile verdict {item['id']} on {ref} before moving {chat}"
                            )
                    if source not in settled and (
                        source in fallback_chats(board) or not await unclaimed(board, source)
                    ):
                        raise ReviewBusy(
                            f"Confirm {chat} stopped without verdict. Include {source} in settled"
                        )
            with pool.write() as c:
                c.execute(
                    """INSERT INTO review_transfer VALUES(?,?,'queued')
                    ON CONFLICT(source) DO UPDATE SET status='queued'""",
                    (source, json.dumps([target])),
                )


async def activate(config, *, workers_idle_since, producers_fenced, coverage_account, settled=()):
    """One host operator action after checking old workers, schedules and pool coverage."""
    from . import agent_review, review_pool

    if not config.review.pool_account or config.review.reviewer != "codex":
        raise ValueError("Managed policy is not configured")
    pool = review_pool.Pool(Path(config.history.db_path).expanduser(), config.review.pool_account)
    with fence(config.chat_board, True) as path:
        if phase(path) != "draining":
            raise ValueError("Services must fence legacy starts first")
        p = pool.rows("SELECT * FROM review_pool")[0]
        if not p["since"] <= workers_idle_since <= time.time():
            raise ValueError("Confirm worker drain after the start of handoff")
        try:
            if not producers_fenced or coverage_account != p["account"]:
                raise ReviewBusy("Confirm all producers fenced and the pinned review account")
            if agent_review._ledger_lines(config.review.ledger_path):
                raise ReviewBusy("Local reviewers still draining")
            await drain(config, pool, settled)
            await pending_inventory(config, pool, settled)
            pool.activate()
            mark(path, "active")
        except Exception as exc:
            pool.hold("handoff", f"Review handoff held. {exc}")
            raise
