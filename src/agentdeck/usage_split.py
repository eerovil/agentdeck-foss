"""What used the accounts' weeks: every model call of the last 7 days, by project and Work (#6996).

A week of chats is gigabytes, so ``UsageSplit`` reads them in a program of its own (this module's
``main``) when the Usage page is opened, never in the background, and keeps the answer in memory
only. The program weighs each call by its tokens. ``web/routes_usage.py`` then shares out what each
account's own week meter rose, so the weights decide only how a rise is split, not how big it is.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from multiprocessing import Pool
from pathlib import Path

from .chat_use import INPUT, OUTPUT, READ, WRITE, _count, _timestamp, model_price

log = logging.getLogger(__name__)

DAY_S, DAYS = 86400, 7
KEEP_S, TIMEOUT_S = 600.0, 90.0
WORKERS = 4

BUILDING, REVIEWS, HELPERS, OTHER = KINDS = (
    "Building",
    "Reviews",
    "Helpers",
    "Tests and other chats",
)

REVIEWED_WORK = re.compile(
    r"^You are AgentDeck's \w+ (?:fallback )?reviewer\..{0,400}?"
    r"(?:for the Work|asks for a review of|review the design of the Work)"
    r" ([\w.-]+/[\w.-]+#\d+)",
    re.S,
)
REVIEWER = re.compile(r"^You are AgentDeck's [\w ]*reviewer", re.M)
OWN_WORK = re.compile(r"(?:Work agent for|Your Work's issue is) ([\w.-]+/[\w.-]+#\d+)")
# The deck names a new Work's issue in a message that can come at any time, in any kind of row.
LATE_ISSUE = re.compile(rb"Your Work's issue is [\w.-]+/[\w.-]+#\d+ now")
ISSUE_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")
# A chat says what it is for in its first messages.
FIRST_MESSAGES, FIRST_CHARS = 6, 20_000


@dataclass(frozen=True)
class Split:
    """One account's use in one day (0: the last 24 hours) for one Work or kind of chat."""

    account: str
    day: int
    project: str
    kind: str
    work: str  # ``owner/repo#n``, or ""
    parts: tuple[float, float, float]  # writing, reading new, rereading


@dataclass
class _Chat:
    account: str
    id: str
    subagent: bool
    cwd: str
    texts: list[str]
    calls: dict[str, tuple[float, list[float]]]  # a call's id: (when, its parts)


def reviewed_work(text: str) -> str:
    """The Work a reviewer's brief names, lowercased, or "" for any other message."""
    found = REVIEWED_WORK.match(text)
    return found.group(1).lower() if found else ""


def _words(content: object) -> str:
    if isinstance(content, list):
        content = "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return content[:FIRST_CHARS] if isinstance(content, str) else ""


def _rows(path: Path, chat: _Chat, wanted) -> Iterable[dict]:
    named = False
    with path.open("rb") as lines:
        for line in lines:
            if not named and b"Your Work's issue is " in line and (it := LATE_ISSUE.search(line)):
                named = True
                chat.texts.append(it[0].decode())
            if wanted(line):
                with contextlib.suppress(ValueError):
                    if isinstance(row := json.loads(line), dict):
                        yield row


def _read_claude(account: str, path: Path, since: float) -> _Chat:
    subagent = path.parent.name == "subagents"
    chat = _Chat(account, path.parts[-3] if subagent else path.stem, subagent, "", [], {})

    def wanted(line: bytes) -> bool:
        return b'"usage"' in line or (
            len(chat.texts) < FIRST_MESSAGES
            and b'"type":"user"' in line
            and b'"tool_result"' not in line
        )

    for row in _rows(path, chat, wanted):
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        chat.cwd = chat.cwd or str(row.get("cwd") or "")
        if row.get("type") == "user":
            chat.texts.append(_words(message.get("content")))
        usage, at = message.get("usage"), _timestamp(row.get("timestamp"))
        if not isinstance(usage, dict) or at is None or at < since:
            continue
        price = model_price(str(message.get("model") or ""))
        fresh = _count(usage, "cache_creation_input_tokens") * WRITE
        parts = [
            _count(usage, "output_tokens") * OUTPUT * price,
            (fresh + _count(usage, "input_tokens") * INPUT) * price,
            _count(usage, "cache_read_input_tokens") * READ * price,
        ]
        key = f"{message.get('id')}/{row.get('requestId')}"
        if key in chat.calls:  # a later row of the same call carries its final output count
            parts = [max(pair) for pair in zip(parts, chat.calls[key][1], strict=True)]
        chat.calls[key] = (at, parts)
    return chat


def _read_codex(account: str, path: Path, since: float) -> _Chat:
    chat, last = _Chat(account, path.stem, False, "", [], {}), None

    def wanted(line: bytes) -> bool:
        return (
            b'"token_count"' in line
            or b'"session_meta"' in line[:200]
            or (len(chat.texts) < FIRST_MESSAGES and b'"role":"user"' in line)
        )

    for row in _rows(path, chat, wanted):
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        if row.get("type") == "session_meta":
            chat.cwd = chat.cwd or str(payload.get("cwd") or "")
            if chat.id == path.stem:  # the first is its own; a subagent takes its parent's id
                source = payload.get("source")
                agent = source.get("subagent") if isinstance(source, dict) else None
                spawn = agent.get("thread_spawn") if isinstance(agent, dict) else None
                parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
                chat.id, chat.subagent = str(parent or payload.get("id") or path.stem), bool(parent)
        elif payload.get("role") == "user":
            chat.texts.append(_words(payload.get("content")))
        info, at = payload.get("info"), _timestamp(row.get("timestamp"))
        if payload.get("type") != "token_count" or not isinstance(info, dict):
            continue
        total, usage = info.get("total_token_usage"), info.get("last_token_usage")
        if total == last or not isinstance(usage, dict):  # the same call, told again
            continue
        last = total
        if at is not None and at >= since:
            cached = _count(usage, "cached_input_tokens")
            # List prices against new input: output 8 times, input read again a tenth.
            chat.calls[f"{path.stem}/{row['timestamp']}"] = (
                at,
                [
                    _count(usage, "output_tokens") * 8.0,
                    float(_count(usage, "input_tokens") - cached),
                    cached * 0.1,
                ],
            )
    return chat


READERS = {
    "claude_code": ("projects/**/*.jsonl", _read_claude),
    "codex": ("sessions/*/*/*/rollout-*.jsonl", _read_codex),
}


def _read(job: tuple[str, Path, float]) -> _Chat | None:
    try:
        return READERS[job[0].split(":")[0]][1](*job)
    except OSError:  # deleted since it was listed
        return None


def place(cwd: str, texts: list[str], home: Path) -> tuple[str, str, str]:
    """``(project, kind, Work)`` of a chat, from its folder and its first messages."""
    path = Path(cwd)
    for root in {home, home.resolve()}:
        if path.is_relative_to(root):
            path = path.relative_to(root)
    if "/agentdeck/helpers/" in cwd:
        return "agentdeck", HELPERS, ""
    first = path.parts[0] if path.parts and not path.is_absolute() else ""
    project = first if first and not first.startswith(".") else "other"
    work = next(filter(None, map(reviewed_work, texts)), "")
    if work or any(map(REVIEWER.search, texts)):
        return project, REVIEWS, work
    if ".worktrees" not in path.parts:
        return project, OTHER, ""
    text = "\n".join(texts)
    if found := OWN_WORK.search(text):
        work = found[1]
    elif found := ISSUE_URL.search(text):
        work = f"{found[1]}#{found[2]}"
    return project, BUILDING, work.lower()


def split(chats: Iterable[_Chat], now: float, home: Path) -> list[Split]:
    # A chat before its subagents, which take its place.
    chats = sorted(chats, key=lambda chat: (chat.subagent, chat.id))
    places: dict[str, tuple[str, str, str]] = {}
    for chat in chats:
        if chat.id not in places:
            places[chat.id] = place(chat.cwd, chat.texts, home)
    # A review belongs to the project whose chats build that repository's Works.
    builders: dict[str, Counter] = defaultdict(Counter)
    for project, kind, work in places.values():
        if kind == BUILDING and work:
            builders[work.split("#")[0]][project] += 1
    # A resumed chat copies its history into a new file, maybe before a call's last figure.
    final: dict[str, list[float]] = {}
    for chat in chats:
        for key, (_, parts) in chat.calls.items():
            final[key] = [max(pair) for pair in zip(parts, final.get(key, parts), strict=True)]
    seen: set[str] = set()
    sums: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for chat in chats:
        project, kind, work = places[chat.id]
        if kind == REVIEWS and (known := builders.get(work.split("#")[0])):
            project = known.most_common(1)[0][0]
        for key, (at, _) in chat.calls.items():
            if key in seen:
                continue
            seen.add(key)
            row = sums[chat.account, max(0, int((now - at) // DAY_S)), project, kind, work]
            for i, value in enumerate(final[key]):
                row[i] += value
    return [Split(*key, tuple(parts)) for key, parts in sums.items()]


def main() -> None:
    """Standard input: ``{"now": seconds, "accounts": {key: folder}}``. Prints the rows."""
    asked = json.load(sys.stdin)
    since, jobs = asked["now"] - DAYS * DAY_S, []
    for account, root in asked["accounts"].items():
        for path in Path(root).glob(READERS[account.split(":")[0]][0]):
            with contextlib.suppress(OSError):
                if (stat := path.stat()).st_mtime >= since:
                    jobs.append((stat.st_size, (account, path, since)))
    jobs.sort(key=lambda job: -job[0])
    os.nice(10)
    with Pool(WORKERS) as pool:
        chats = filter(None, pool.imap_unordered(_read, [job for _, job in jobs], chunksize=4))
        rows = split(chats, asked["now"], Path.home())
    json.dump([list(vars(row).values()) for row in rows], sys.stdout)


class UsageSplit:
    """The last reading, and the one under way, which everyone who asks meanwhile shares."""

    def __init__(self, accounts: Mapping[str, Path], clock=time.time) -> None:
        self._accounts = {k: str(v) for k, v in accounts.items() if k.split(":")[0] in READERS}
        self._clock = clock
        self._lock = asyncio.Lock()
        self._kept: tuple[float, list[Split]] | None = None

    def kept(self) -> tuple[float, list[Split]] | None:
        """``(when, rows)`` of a reading young enough to show."""
        fresh = self._kept is not None and self._clock() - self._kept[0] < KEEP_S
        return self._kept if fresh else None

    async def read(self) -> tuple[float, list[Split]] | None:
        """A fresh reading, or None when it failed."""
        async with self._lock:
            if self.kept() is None:
                now = self._clock()
                rows = await self._run(json.dumps({"now": now, "accounts": self._accounts}))
                if rows is None:
                    return None
                self._kept = (now, rows)
            return self._kept

    async def _run(self, asked: str) -> list[Split] | None:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            __name__,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(asked.encode()), TIMEOUT_S)
            if process.returncode == 0:
                return [Split(*row[:5], tuple(row[5])) for row in json.loads(out)]
            log.warning("Reading the chats' use failed: %s", err.decode(errors="replace")[-500:])
        except (TimeoutError, ValueError) as exc:
            log.warning("Reading the chats' use failed: %r", exc)
        finally:
            if process.returncode is None:  # its workers too, which outlive it otherwise
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
        return None


if __name__ == "__main__":
    main()
