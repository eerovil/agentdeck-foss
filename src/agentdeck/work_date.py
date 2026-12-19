"""A Work's date: it does not wait for the person before that moment (#5766).

An agent sets one when the person asks for it (``PUT /api/works/<owner>/<repo>/<n>/date``), and
a row's Later button sets a near one (#5341). Both are the same row, a ``work_hidden`` row with
an ``until``; a row without one is an old plain Hide (``work_hidden``), which nothing reads.

Before its date a Work that would wait for the person is listed under Parked as "Waiting until
…", on the front page, its own page, its epic's tree and its map alike, because the date is
read by the Work's own status (``work_story.work_status``). Nothing starts by itself on the day:
the Work just asks again. These end a date:

- **A new question** from an agent: a question id the Work did not ask when the date was set
  (``work_hidden.asked_now``). A comment on the issue does not.
- **Finish**, or an agent removing it.
- **Its day, once a turn of the Work began after it.** Until then the passed row stays, so a
  Work whose chats last moved weeks ago is still built and asks (``_work_candidates``).

Damaged data never holds a Work back: a time that cannot be read counts as passed, and a
question list that cannot be read is empty, so an open question shows.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

# A chat that moved this long after the day is on a turn that began after it, whatever the deck
# saw of it: no turn runs a whole day.
TURN_OVER = timedelta(days=1)


@dataclass(frozen=True)
class WorkDate:
    """One Work's stored date; ``until`` None is a stored time that cannot be read."""

    work_id: str
    # When the row was written, as stored: what a pass names the row it read by.
    written_at: str
    until: datetime | None
    # The ids of the questions the Work asked when the date was set, sorted.
    questions: tuple[str, ...] = ()
    # The key of the chat that set it; "" for the Later button.
    set_by: str = ""

    def ahead(self, now: datetime) -> bool:
        return self.until is not None and now < self.until

    def new_question(self, asked: Iterable[str]) -> bool:
        """Whether one of ``asked`` was not asked yet when the date was set."""
        return bool(set(asked) - set(self.questions))


def read_row(
    work_id: Any, written_at: Any, until: Any, questions: Any, set_by: Any = None
) -> WorkDate:
    """A ``work_hidden`` row that has an ``until`` as its date."""
    moment = parse_time(until)
    if moment is None:
        logger.warning("the date of %s cannot be read; it counts as passed", work_id)
    try:
        ids = json.loads(questions) if questions is not None else []
    except (TypeError, ValueError):
        ids = None
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        ids = []
    return WorkDate(
        str(work_id), str(written_at), moment, tuple(sorted(set(ids))), str(set_by or "")
    )


def parse_time(value: Any) -> datetime | None:
    """An ISO time with its zone, in UTC; None for anything else, and for one this host's own
    time cannot show (the last hours of the year 9999)."""
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            return None
        moment.astimezone()
        return moment.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def waiting_text(until: datetime, now: datetime) -> str:
    """ "Waiting until Mon 4 Jan 09:00", in this host's time, with the year when it is another."""
    local = until.astimezone()
    year = f" {local.year}" if local.year != now.astimezone().year else ""
    return f"Waiting until {local:%a} {local.day} {local:%b}{year} {local:%H:%M}"


def soonest(dates: Mapping[str, WorkDate], now: datetime) -> datetime | None:
    """When the next date arrives, for the refresher's clock."""
    return min((item.until for item in dates.values() if item.ahead(now)), default=None)


def ended(
    date: WorkDate,
    *,
    now: datetime,
    asked: frozenset[str],
    finished: bool,
    chat_moved: datetime | None,
    turned: bool,
) -> str:
    """Why the stored date is over and its row goes, or "" while it stays. ``turned`` is whether
    the deck saw a turn begin after the day."""
    if date.new_question(asked):
        return "a new question"
    if finished:
        return "the Work is finished"
    due = date.until or parse_time(date.written_at)
    if turned or (chat_moved is not None and due is not None and chat_moved - due > TURN_OVER):
        return "its day came and a turn began since"
    return ""
