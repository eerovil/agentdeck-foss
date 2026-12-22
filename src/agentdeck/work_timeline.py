"""The Work page's timeline: what happened to a Work, in order, and who had it (#5948).

Told from rows the deck already keeps, so it costs no GitHub call: the Work Controller's
lifecycle, pull links, Readies and actions, the front-page status log, the live check, the
issue's kept comments, the wake-ons delivered to the chats the Controller started for it, and
its finished test runs from the run evidence ledger (#5950). ``build`` is pure;
``Db.work_timeline_rows`` reads the rows and ``work_view.work_timeline_of`` adds the runs.

Limits, written rather than coded: the status log is kept for 30 days
(``work_status_log.RETENTION``), so an older Work's bar is shorter than its life; a Work the
Controller never ran has only its status log and comments, and no wake-ups: its chats are read
from the Controller's starts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

# Who did a thing, and the one-letter badge the page shows for it.
WHO_MARK = {"agent": "A", "deck": "D", "reviewer": "R", "person": "P"}
# Who had the Work for a stretch of the bar, as the legend names it.
PARTY_LABEL = {
    "agent": "Agent working",
    "idle": "Agent between turns",
    "review": "Review",
    "deck": "Deck",
    "you": "You",
    "unknown": "Unknown",
}
KIND_ICON = {
    "start": "▶",
    "pr": "⇡",
    "ready": "✓",
    "review": "◎",
    "design": "✎",
    "test": "⚙",
    "merge": "⑂",
    "msg": "✉",
    "live": "◉",
    "done": "★",
    "reopen": "↺",
    "comment": "✎",
    "press": "☛",
    "wake": "⏰",
}
# The Controller's messages to the agent, by the kind its action id carries (``wc_deliver``).
MESSAGE_KINDS = {
    "live-check": ("Asked the agent to check the merged change live", ""),
    "live-failed": ("Told the agent the live check failed", "bad"),
    "findings": ("Sent the review's findings to the agent", "warn"),
    "reopened": ("Told the agent the Work was reopened", ""),
    "design-refused": ("Told the agent the design review could not start", "bad"),
    "revised-design": ("Sent the revised design to the agent", "ok"),
    "comment": ("Sent a person's comment to the agent", ""),
    "epic-done": ("Told the epic a part finished", "ok"),
}
# A finished test run's words by how it ended (``jobs._result_class``) and what it was for.
RUN_RESULTS = {
    "success": ("passed", "ok"),
    "failure": ("failed", "bad"),
    "infrastructure": ("could not run", "warn"),
}
RUN_KINDS = {"rerun": "Failing tests rerun", "base": "Tests on the base"}
# The opening a wake-on's message carries (``wake_on``), after any routine-notice preface.
WAKE_PREFIXES = ("AgentDeck wake-on: ", "AgentDeck watch: ")
# A gap this long between two events is shown as "… later".
GAP_SECONDS = 15 * 60
# A stretch shorter than this is left out of the legend (it still shows on the bar).
LEGEND_MIN_SECONDS = 30


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: str
    label: str
    who: str
    detail: str = ""
    link: str = ""
    took: str = ""
    tone: str = ""

    @property
    def icon(self) -> str:
        return KIND_ICON.get(self.kind, "•")

    @property
    def mark(self) -> str:
        return WHO_MARK.get(self.who, "?")


@dataclass(frozen=True)
class Row:
    """One line of the timeline: a day header, a gap, or an event."""

    day: str = ""
    gap: str = ""
    event: Event | None = None
    clock: str = ""


@dataclass(frozen=True)
class Stretch:
    party: str
    width: float
    title: str


@dataclass(frozen=True)
class Timeline:
    rows: tuple[Row, ...]
    bar: tuple[Stretch, ...] = ()
    legend: tuple[tuple[str, str, str], ...] = ()  # (party, label, time)
    starts: str = ""
    ends: str = ""
    total: str = ""


def span(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    hours, rest = divmod(seconds, 3600)
    if hours < 48:
        return f"{hours} h {rest // 60} min" if rest >= 60 else f"{hours} h"
    return f"{hours // 24} d"


def _when(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _json(text: Any) -> dict:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _short(pull: str) -> str:
    """``owner/repo#12`` or a pull URL as ``#12``."""
    tail = pull.rsplit("#", 1)[-1] if "#" in pull else pull.rstrip("/").rsplit("/", 1)[-1]
    return f"#{tail}" if tail.isdigit() else pull


def _pull_url(pull: str) -> str:
    if pull.startswith("https://"):
        return pull
    repo, _, number = pull.partition("#")
    return f"https://github.com/{repo}/pull/{number}" if repo and number.isdigit() else ""


def _took(start: datetime | None, end: datetime | None) -> str:
    if start is None or end is None or (end - start).total_seconds() < 20:
        return ""
    return span((end - start).total_seconds())


def _account(session_key: str) -> str:
    parts = str(session_key or "").split(":")
    return parts[1] if len(parts) > 2 else ""


def _action_event(action_id: str, action: str, at, settled, outcome, result) -> Event | None:
    when, end = _when(at), _when(settled)
    if when is None:
        return None
    info = _json(result) if str(result or "").startswith("{") else {}
    failed = outcome == "failed"
    pull = str(info.get("pull") or "")
    short = _short(pull) if pull else ""
    link = _pull_url(pull) if pull else ""
    if action == "wc_review":
        verdict = str(info.get("verdict") or ("could not start" if failed else "pending"))
        tone = (
            "ok" if verdict == "pass" else "bad" if verdict in {"fail", "could not start"} else ""
        )
        head = str(info.get("head") or "")[:7]
        return Event(
            when, "review", f"Review of {short}: {verdict}", "reviewer",
            f"head {head}" if head else "", link, _took(when, end), tone,
        )  # fmt: skip
    if action == "wc_design":
        reason = str(info.get("reason") or "")
        label = "Design review could not start" if failed else "Design review done"
        return Event(
            when, "design", label, "reviewer", reason, str(info.get("comment") or ""),
            _took(when, end), "bad" if failed else "ok",
        )  # fmt: skip
    if action == "wc_test":
        state = str(info.get("state") or outcome or "queued")
        tone = "ok" if state == "done" else "bad" if failed else ""
        return Event(
            when, "test", f"Tests on {short}: {state}", "deck", str(info.get("note") or ""),
            took=_took(when, end), tone=tone,
        )  # fmt: skip
    if action == "wc_merge":
        if failed:
            reason = str(info.get("reason") or "")
            return Event(
                when, "merge", f"Merge of {short} refused", "deck", reason, link, tone="bad"
            )
        sha = str(info.get("sha") or "")[:7]
        target = str(info.get("target") or "")
        detail = " ".join(
            p for p in (f"into {target}" if target else "", f"as {sha}" if sha else "") if p
        )
        return Event(end or when, "merge", f"Merged {short}", "deck", detail, link, tone="ok")
    if action == "wc_press":
        return Event(when, "press", "Merge pressed", "person", tone="ok")
    if action == "wc_start" and info.get("waits"):
        return Event(when, "start", "Start waited", "deck", str(info["waits"]), tone="warn")
    if action == "wc_deliver":
        parts = action_id.split(":")
        kind = parts[3] if len(parts) > 3 else ""
        if kind in MESSAGE_KINDS:
            label, tone = MESSAGE_KINDS[kind]
            return Event(when, "msg", label, "deck", tone=tone)
    # Updates, closes, the issue number and blocker nudges are bookkeeping: left out.
    return None


def _note_event(author, chat_id, url, body, created_at) -> Event | None:
    when = _when(created_at)
    if when is None:
        return None
    text = str(body or "").strip()
    head = text[:200]
    if text.startswith("**Revised design:**"):
        label, who = "Reviewer posted a revised design", "reviewer"
    elif "Acceptance checked" in head:
        label, who = "Reviewer checked the acceptance cases", "reviewer"
    elif not chat_id:
        author = str(author or "")
        label, who = f"{author} commented", "deck" if author.endswith("[bot]") else "person"
    elif text.startswith("**Design:**"):
        label, who = "Agent posted its design", "agent"
    elif "Use-case walkthrough" in head:
        label, who = "Agent posted the use-case walkthrough", "agent"
    elif "Acceptance v" in head:
        label, who = "Agent posted acceptance cases", "agent"
    else:
        label, who = "Agent commented", "agent"
    return Event(when, "comment", label, who, text[:900], str(url or ""))


def _epoch(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _run_event(run: Mapping[str, Any]) -> Event | None:
    """One finished test run of the run evidence ledger (#5950), e.g. "Tests passed on
    58f078a"; None for one that has not finished."""
    end = _epoch(run.get("finished_at"))
    if end is None:
        return None
    result = str(run.get("result_class") or "")
    if run.get("state") == "cancelled":
        outcome, tone = "cancelled", "warn"
    else:
        outcome, tone = RUN_RESULTS.get(result, (str(run.get("state") or "ended"), ""))
    tested = run.get("tested_workspace")
    if not isinstance(tested, Mapping):
        many = run.get("tested_workspaces")
        tested = many[0] if isinstance(many, list) and many else {}
    head = str(tested.get("head") or "")[:7] if isinstance(tested, Mapping) else ""
    what = RUN_KINDS.get(str(run.get("follow_kind") or ""), "Tests")
    label = f"{what} {outcome}" + (f" on {head}" if head else "")
    command = run.get("command")
    detail = " ".join(map(str, command)) if isinstance(command, list) else ""
    return Event(
        end, "test", label, "agent", detail[:300],
        took=_took(_epoch(run.get("submitted_at")), end), tone=tone,
    )  # fmt: skip


def _wake_event(at: Any, message: Any) -> Event | None:
    """A wake-on delivered to the Work's chat (#5950): what it waited for, from its message."""
    when = _when(at)
    if when is None:
        return None
    text = str(message or "")
    for prefix in WAKE_PREFIXES:
        if (found := text.find(prefix)) >= 0:
            text = text[found + len(prefix) :]
            break
    text = text.strip()
    # The first sentence names what was awaited; the rest, what to do, is its detail.
    first, rest = (re.split(r"(?<=[.!?])\s|\n", text, maxsplit=1) + [""])[:2]
    first = first.rstrip(".")
    if len(first) > 100:
        first = first[:99].rstrip() + "…"
    return Event(when, "wake", f"Woke: {first}" if first else "Woke", "deck", rest.strip()[:900])


def party(section: str, kind: str, headline: str, why: Mapping[str, Any]) -> str:
    """Who had the Work while the status log showed this row. A working chat wins over the
    headline: the deck shows "Blocked" (the Controller's "needs Ready") while the agent is busy."""
    if section == "needs_you":
        return "you"
    if why.get("working_count"):
        return "agent"
    if kind == "agent_idle":
        return "idle"
    if kind == "controller_unknown" or not headline:
        return "unknown"
    if "review" in headline.lower():
        return "review"
    return "deck"


def _bar(status: Sequence[tuple], start: datetime | None, end: datetime | None):
    """The "who had it" stretches from the Work's start to its completion, or for an open Work
    to its last status change (not now: the section then changes only when a row does)."""
    points = []
    for at, section, kind, headline, why in status:
        when = _when(at)
        if when is not None:
            points.append(
                (when, str(section or ""), str(kind or ""), str(headline or ""), _json(why))
            )
    if not points:
        return (), (), "", "", ""
    begin = start or points[0][0]
    finish = end or points[-1][0]
    stretches: list[list] = []
    for index, (when, section, kind, headline, why) in enumerate(points):
        if section == "finished":
            continue  # the time after completion is not the Work's
        upto = points[index + 1][0] if index + 1 < len(points) else finish
        a, b = max(when, begin), min(max(upto, when), finish)
        if b <= a:
            continue
        who = party(section, kind, headline, why)
        if stretches and stretches[-1][0] == who:
            stretches[-1][2] = b
        else:
            stretches.append([who, a, b, headline])
    total = (finish - begin).total_seconds()
    if not stretches or total <= 0:
        return (), (), "", "", ""
    sums: dict[str, float] = {}
    bar = []
    for who, a, b, headline in stretches:
        seconds = (b - a).total_seconds()
        sums[who] = sums.get(who, 0) + seconds
        title = f"{headline} · {_clock(a)}–{_clock(b)} · {span(seconds)}"
        bar.append(Stretch(who, round(seconds / total * 100, 3), title))
    legend = tuple(
        (who, PARTY_LABEL.get(who, who), span(seconds))
        for who, seconds in sorted(sums.items(), key=lambda item: -item[1])
        if seconds >= LEGEND_MIN_SECONDS
    )
    ends = f"{_clock(finish)} {'done' if end is not None else 'last change'}"
    return tuple(bar), legend, _clock(begin), ends, span(total)


def _sized(pull: str, sizes: Mapping[str, str]) -> str:
    size = sizes.get(_pull_url(pull).lower())
    return f" · {size}" if size else ""


def _clock(when: datetime) -> str:
    return when.astimezone().strftime("%H:%M")


def _day(when: datetime) -> str:
    return when.astimezone().strftime("%a %-d %b")


def build(
    rows: Mapping[str, Sequence[tuple]],
    *,
    sizes: Mapping[str, str] | None = None,
    extra: Sequence[Event] = (),
) -> Timeline | None:
    """The Work's timeline from ``Db.work_timeline_rows``; None when nothing is recorded.
    ``sizes`` words each pull request's change by its lowercased URL, so its opening and its
    merge say how big it is. ``extra`` are events told elsewhere: an epic's parts (#5958)."""
    sizes = sizes or {}
    events: list[Event] = list(extra)
    start = done = None
    for event, at, detail in rows.get("lifecycle", ()):
        when = _when(at)
        if when is None:
            continue
        if event == "started":
            account = _account(_json(detail).get("session_key", ""))
            start = start or when
            done = None
            events.append(
                Event(when, "start", "Agent started", "deck", f"on {account}" if account else "")
            )
        elif event == "completed":
            done = when
            events.append(Event(when, "done", "Work completed", "deck", tone="ok"))
        elif event == "reopened":
            done = None
            events.append(Event(when, "reopen", "Reopened", "person", tone="warn"))
    for pull, target, event, at in rows.get("links", ()):
        when = _when(at)
        if when is not None and event == "add":
            detail = f"into {target}" if target else ""
            label = f"Opened PR {_short(pull)}" + _sized(pull, sizes)
            events.append(Event(when, "pr", label, "agent", detail, _pull_url(pull)))
    for seq, pulls, at in rows.get("ready", ()):
        when = _when(at)
        if when is None:
            continue
        heads = _json(pulls)
        named = ", ".join(
            f"{_short(pull)} @ {str(value[0] if isinstance(value, list) and value else value)[:7]}"
            for pull, value in heads.items()
        )
        events.append(
            Event(when, "ready", f"Ready {seq}" + (f" · {named}" if named else ""), "agent")
        )
    for row in rows.get("actions", ()):
        if (made := _action_event(*row)) is not None:
            if made.kind == "merge" and made.tone == "ok":
                made = replace(made, label=made.label + _sized(made.link, sizes))
            events.append(made)
    for result, note, at in rows.get("live", ()):
        when = _when(at)
        if result and when is not None:
            tone = "ok" if result == "verified" else "bad"
            events.append(
                Event(when, "live", f"Checked live: {result}", "agent", str(note or ""), tone=tone)
            )
    for row in rows.get("notes", ()):
        if (made := _note_event(*row)) is not None:
            events.append(made)
    for row in rows.get("wakes", ()):
        if (made := _wake_event(*row)) is not None:
            events.append(made)
    for run in rows.get("runs", ()):
        if isinstance(run, Mapping) and (made := _run_event(run)) is not None:
            events.append(made)
    bar, legend, starts, ends, total = _bar(rows.get("status", ()), start, done)
    if not events and not bar:
        return None
    events.sort(key=lambda item: item.at)
    lines: list[Row] = []
    previous: datetime | None = None
    shown_day = ""
    for item in events:
        if (day := _day(item.at)) != shown_day:
            lines.append(Row(day=day))
            shown_day = day
        elif previous is not None and (item.at - previous).total_seconds() >= GAP_SECONDS:
            lines.append(Row(gap=f"{span((item.at - previous).total_seconds())} later"))
        previous = item.at
        lines.append(Row(event=item, clock=_clock(item.at)))
    return Timeline(tuple(lines), bar, legend, starts, ends, total)
