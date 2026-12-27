"""Durable, deck-derived questions that remain after interactions clear."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class OpenQuestion:
    session_key: str
    question: str
    asked_at: datetime
    source: str
    asked_seq: int
    observed_seq: int
    answered_seq: int | None = None
    # Transcript sequence numbers are local to one concrete chat leg. The
    # question row stays attributed to the leg where it was asked, while this
    # key says which leg ``observed_seq`` belongs to after the chat moves.
    # ``None`` is the legacy shape and means ``session_key``.
    observed_session_key: str | None = None
    answered_session_key: str | None = None
