"""One ordered read of design review evidence for the Work overview (#5470)."""

import json
import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .. import agent_review, design_review, managed_design, work_router
from ..work_services import RETELL_S, _still_actionable

log = logging.getLogger(__name__)


@dataclass
class Evidence:
    managed: bool = False
    attempts: dict = field(default_factory=dict)
    queued: dict = field(default_factory=dict)
    starts: list = field(default_factory=list)
    notices: dict = field(default_factory=dict)
    newest: dict = field(default_factory=dict)
    verdicts: dict = field(default_factory=dict)
    receipts: dict = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)

    def read(self, path, key=None, kind=dict):
        try:
            value = json.loads(path.read_text())
            if key:
                value = value[key]
            if not isinstance(value, kind):
                raise ValueError("unexpected review data")
            return value
        except FileNotFoundError:
            return kind()
        except (OSError, ValueError, TypeError, KeyError):
            log.warning("Unreadable design review evidence in %s", path)
            self.unknown.add("*")
            return kind()


def read(app):
    """Follow each writer's handoff, before reading scheduled messages."""
    data = Evidence()
    config = getattr(app.state, "config", None)
    root = getattr(getattr(config, "github_webhook", None), "path", None)
    ledger = getattr(getattr(config, "review", None), "ledger_path", None)
    if root:
        data.queued = data.read(work_router.pending_path(root), "pending")
    if ledger:
        path = Path(ledger)
        data.starts = data.read(path, kind=list)
        dropped = data.read(path.with_name("design-dropped.json"))
        for key in ("newest", "unheard"):
            if not isinstance(dropped.get(key, {}), dict):
                data.unknown.add("*")
                dropped[key] = {}
        data.newest = dropped.get("newest", {})
        data.notices = dropped.get("unheard", {})
        database = managed_design.path(app)
        data.managed = database is not None
        try:
            data.attempts = managed_design.read(database)
        except design_review.Refused:
            data.unknown.add("*")
        if (
            database is not None
            or data.notices
            or any(
                isinstance(row, dict) and str(row.get("pull")).startswith("design:")
                for row in data.starts
            )
        ):
            data.verdicts = data.read(path.with_name("design-verdicts.json"))
            store = getattr(getattr(app.state, "work_release", None), "store", None)
            if getattr(store, "path", None):
                data.receipts = data.read(store.path, "works")
    return data


def waits(data, now, alive):
    """A stopped chat still owes a result until the sweep handles it (#4458)."""
    found = {}
    if data.managed or data.attempts:
        for issue, values in data.verdicts.items():
            if "#" in issue and not design_review.Verdicts.valid(values):
                data.unknown.add(issue)

    by_comment = {}
    starts = {}

    def add(issue, stamp, comment):
        start = datetime.fromtimestamp(float(stamp), UTC)
        times = by_comment.setdefault(issue, {})
        times[comment] = max(start, times.get(comment, start))

    for key, entry in data.queued.items():
        if key.startswith("design:"):
            issue = key.split(":", 1)[1].lower()
            try:
                if isinstance(entry, dict) and entry.get("unknown"):
                    data.unknown.add(issue)
                    continue
                add(issue, entry["since"], entry.get("astra_comment") or entry.get("comment"))
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                data.unknown.add(issue)

    running, pending = [], []
    for line in data.starts:
        if not isinstance(line, dict) or not isinstance(line.get("pull"), str):
            data.unknown.add("*")
            continue
        if not line["pull"].startswith("design:"):
            continue
        issue = line["pull"].split(":", 1)[1].lower()
        starts.setdefault(issue, []).append(line)
        try:
            if not math.isfinite(float(line["started"])):
                raise ValueError
            if agent_review.running(line, now, alive):
                running.append(line)
                add(issue, line["started"], str(line.get("head") or "").removeprefix("comment-"))
            elif (
                not (
                    line.get("starting")
                    or line.get("unconfirmed")
                    or line.get("managed")
                    or (line.get("astra") or {}).get("managed")
                )
                and now - float(line["started"]) < agent_review.MAX_AGE_S
            ):
                pending.append(line)
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError):
            data.unknown.add(issue)

    for token, held in data.notices.items():
        issue = "*"
        try:
            line = held["line"]
            if not line["pull"].startswith("design:"):
                raise ValueError
            issue = line["pull"].split(":", 1)[1].lower()
            since = float(held["since"])
            if line["token"] != token or not math.isfinite(since):
                raise ValueError
            if now - since < RETELL_S:
                pending.append(line)
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            data.unknown.add(issue)

    for line in pending:
        issue = line["pull"].split(":", 1)[1].lower()
        try:
            comment = line["head"].removeprefix("comment-")
            token = line["token"]
            verdicts = data.verdicts.get(issue, {})
            told = data.receipts.get(f"github_issue:{issue}", {}).get("told", [])
            newest = data.newest.get(issue, "")
            if not (
                comment.isdecimal()
                and isinstance(token, str)
                and token
                and isinstance(verdicts, dict)
                and isinstance(told, list)
                and isinstance(newest, str)
            ):
                raise ValueError
            if f"design-dropped:{comment}:{token}" in told:
                continue
            if _still_actionable(issue, comment, verdicts, running, newest):
                add(issue, line["started"], comment)
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError):
            data.unknown.add(issue)
    for issue in by_comment.keys() | data.attempts.keys():
        times = by_comment.get(issue, {})
        rows = data.attempts.get(issue, {})
        if not data.managed and not rows:
            found[issue] = max(times.values())
            continue
        key = "design:" + issue
        try:
            verdicts = data.verdicts.get(issue, {})
            selected = managed_design.latest(
                rows,
                verdicts,
                data.queued.get(key),
                starts.get(issue, []),
                data.newest.get(issue, ""),
            )
            if selected in verdicts:
                continue
            current = rows.get(selected)
            if current and current.status in managed_design.ACTIVE:
                found[issue] = datetime.fromtimestamp(current.started, UTC)
            elif current:
                # A terminal record without a verdict needs the existing owner alert
                # or reconciliation, never an automatic no-next-step message.
                data.unknown.add(issue)
            elif selected in times:
                found[issue] = times[selected]
            elif not selected and times:
                found[issue] = max(times.values())
        except (ValueError, TypeError, AttributeError):
            data.unknown.add(issue)
    return found
