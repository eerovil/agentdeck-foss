"""A Codex chat's open async questions, kept for the deck's question box (#5400).

Codex asks with ``request_user_input_async``: it accepts the call at once and waits for
the answer as an ordinary user message, so no app-server request stays open to answer.
The deck's Codex client keeps each such question open here until it is answered or
dismissed in the box, as a Claude chat's open questions are (#3451). A message reaching
the chat does not close one: deck messages (wake-ons, review verdicts) answer nothing.

The store outlives a runtime restart: one JSON file per account, written whole to a
temporary file and renamed. Each thread also keeps the ids of its closed questions, so
an ``item/completed`` the app-server sends again cannot reopen one (#3248), and the
answers given in the box that are not yet handed to Codex: an answer is written here in
the same save that closes its questions, so a runtime restart cannot lose it.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...models import (
    InteractionOption,
    InteractionQuestion,
    PendingInteraction,
    open_questions_id,
)
from .transcripts import async_question_list

#: Closed question ids kept per thread; older ones cannot come back by then.
CLOSED_QUESTIONS_MAX = 200


def asked_questions(item: object) -> list[dict[str, Any]]:
    """The open-question entries an app-server ``agentMessage`` item asks, or none.

    Each question's id is ``<item id>:<index>``, the same however often the item comes.
    """
    if not isinstance(item, dict) or item.get("type") != "agentMessage":
        return []
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id:
        return []
    return [
        {
            "id": f"{item_id}:{index}",
            "ask": item_id,
            "index": index,
            "title": title,
            "options": [list(choice) for choice in choices],
        }
        for index, (title, choices) in enumerate(async_question_list(item.get("questions")))
    ]


@dataclass
class ThreadQuestions:
    open: list[dict[str, Any]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    #: Answers not yet handed to Codex: ``{"id": delivery id, "message", "since"}``.
    pending: list[dict[str, Any]] = field(default_factory=list)


def _order(entry: dict[str, Any]) -> tuple[float, str, int]:
    return (float(entry.get("asked_at") or 0.0), str(entry["ask"]), int(entry["index"]))


class OpenQuestions:
    """Every owned thread's open async questions; persisted when given a path."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._threads: dict[str, ThreadQuestions] = {}

    def load(self) -> None:
        """Read the saved questions; a missing or unreadable file leaves none open."""
        if self._path is None:
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        threads = raw.get("threads") if isinstance(raw, dict) else None
        if not isinstance(threads, dict):
            return
        for thread_id, value in threads.items():
            if not isinstance(value, dict):
                continue
            entries = [
                entry
                for entry in value.get("open") or []
                if isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and isinstance(entry.get("ask"), str)
                and isinstance(entry.get("index"), int)
                and isinstance(entry.get("title"), str)
            ]
            closed = [qid for qid in value.get("closed") or [] if isinstance(qid, str)]
            pending = [
                entry
                for entry in value.get("pending") or []
                if isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and isinstance(entry.get("message"), str)
                and isinstance(entry.get("since"), (int, float))
            ]
            self._threads[thread_id] = ThreadQuestions(entries, closed, pending)

    def save(self) -> None:
        """Write every thread's questions; raises ``OSError`` when it cannot."""
        if self._path is None:
            return
        payload = {
            "threads": {
                thread_id: {"open": value.open, "closed": value.closed, "pending": value.pending}
                for thread_id, value in self._threads.items()
                if value.open or value.closed or value.pending
            }
        }
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self._path.with_name(f".{self._path.name}.{secrets.token_hex(8)}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def entries(self, thread_id: str) -> list[dict[str, Any]]:
        value = self._threads.get(thread_id)
        return list(value.open) if value is not None else []

    def add(self, thread_id: str, entries: list[dict[str, Any]], asked_at: float) -> bool:
        """Open the entries not already open or closed; True when any was added."""
        value = self._threads.setdefault(thread_id, ThreadQuestions())
        known = {entry["id"] for entry in value.open} | set(value.closed)
        new = [{**entry, "asked_at": asked_at} for entry in entries if entry["id"] not in known]
        value.open.extend(new)
        return bool(new)

    def close(self, thread_id: str, ids: set[str]) -> list[dict[str, Any]]:
        """Move ``ids`` from open to closed; the entries that were open."""
        value = self._threads.get(thread_id)
        if value is None:
            return []
        taken = [entry for entry in value.open if entry["id"] in ids]
        if not taken:
            # A repeated answer or dismissal leaves the closed record alone: it is what keeps
            # a replayed notification from opening the question again (#5409 review).
            return []
        taken_ids = {entry["id"] for entry in taken}
        value.open = [entry for entry in value.open if entry["id"] not in taken_ids]
        value.closed = [
            *(qid for qid in value.closed if qid not in taken_ids),
            *(entry["id"] for entry in taken),
        ][-CLOSED_QUESTIONS_MAX:]
        return taken

    def hold_answer(self, thread_id: str, ids: set[str], message: str, now: float) -> dict:
        """Keep an answer for sending, under a delivery id fixed by what it answers."""
        digest = hashlib.sha256(json.dumps([thread_id, sorted(ids), message]).encode()).hexdigest()[
            :24
        ]
        entry = {"id": f"question-answer:{digest}", "message": message, "since": now}
        value = self._threads.setdefault(thread_id, ThreadQuestions())
        value.pending = [*(e for e in value.pending if e["id"] != entry["id"]), entry]
        return entry

    def pending(self) -> list[tuple[str, dict[str, Any]]]:
        """Every answer not yet handed to Codex, as ``(thread id, entry)``."""
        return [
            (thread_id, entry)
            for thread_id, value in self._threads.items()
            for entry in value.pending
        ]

    def settle_answer(self, thread_id: str, delivery_id: str) -> bool:
        """Drop a pending answer; True when there was one (the caller saves)."""
        value = self._threads.get(thread_id)
        if value is None or not any(e["id"] == delivery_id for e in value.pending):
            return False
        value.pending = [e for e in value.pending if e["id"] != delivery_id]
        return True

    def restore_answer(self, thread_id: str, entry: dict[str, Any]) -> None:
        """Put back a pending answer whose removal could not be saved."""
        value = self._threads.setdefault(thread_id, ThreadQuestions())
        if not any(e["id"] == entry["id"] for e in value.pending):
            value.pending.append(entry)

    def reopen(self, thread_id: str, entries: list[dict[str, Any]]) -> None:
        """Put closed entries back into the *current* list, each in its asked order.

        Questions added since they were closed stay where they are.
        """
        value = self._threads.setdefault(thread_id, ThreadQuestions())
        ids = {entry["id"] for entry in entries}
        value.closed = [qid for qid in value.closed if qid not in ids]
        current = [entry for entry in value.open if entry["id"] not in ids]
        value.open = sorted([*current, *entries], key=_order)

    def interaction(self, thread_id: str) -> PendingInteraction | None:
        """The thread's open questions as one dismissible box, newest ask first."""
        entries = self.entries(thread_id)
        if not entries:
            return None
        newest_first = sorted(entries, key=lambda e: (-_order(e)[0], e["ask"], e["index"]))
        return PendingInteraction(
            id=open_questions_id(entry["id"] for entry in newest_first),
            kind="question",
            thread_id=thread_id,
            turn_id=None,
            title="Codex is asking",
            questions=tuple(
                InteractionQuestion(
                    id=entry["id"],
                    header="Question",
                    prompt=entry["title"],
                    options=tuple(
                        InteractionOption(str(choice[0]), str(choice[1]) if len(choice) > 1 else "")
                        for choice in entry.get("options") or ()
                        if isinstance(choice, list) and choice
                    ),
                    allow_other=True,
                )
                for entry in newest_first
            ),
            dismissible=True,
            asked_at=max(float(entry.get("asked_at") or 0.0) for entry in entries),
        )


def answer_message(entries: list[dict[str, Any]], answers: dict[str, list[str]]) -> str:
    """The user message an answer reaches Codex as: each question, then its answer."""
    head = "My answer to your question:" if len(entries) == 1 else "My answers to your questions:"
    parts = [head]
    for entry in entries:
        quoted = entry["title"].replace("\n", "\n> ")
        parts.append(f"> {quoted}\n\n" + "\n".join(answers[entry["id"]]))
    return "\n\n".join(parts)
