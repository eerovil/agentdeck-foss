"""Durable provider-account health circuits.

A hard provider quota, or a sign-in that no longer works (#6894), is account-global evidence:
once observed, fresh work must not be sent to that account on every wake.
This module persists that evidence beside the shared usage cache so web/runtime restarts do not
forget it. Recovery is evidence-based: a trustworthy reset boundary may expire the circuit, or a
later successful usage snapshot below the provider's hard refusal boundary proves the account
can be considered again.

It also holds the one rule for "this account is full" (``full_windows``).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..models import USAGE_WINDOWS, UsageSnapshot

HARD_QUOTA, SIGNED_OUT = "hard_quota", "signed_out"
FULL_PCT = 100.0
# A provider refuses a little before its meter says 100: Codex did at 99 (12 and 14 Dec 2026).
# So a refusal is over only once the meter reads less than this.
REFUSED_FROM_PCT = 99.0
# A reading older than this no longer says where an account stands.
READING_MAX_AGE = timedelta(minutes=30)


@dataclass(frozen=True)
class AccountCircuit:
    account: str
    reason: str
    observed_at: datetime
    clears_at: datetime | None = None
    evidence: str = ""
    kind: str = HARD_QUOTA


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        return _aware(datetime.fromisoformat(text))
    except ValueError:
        return None


def circuit_path(cache_dir: Path, account: str, kind: str = HARD_QUOTA) -> Path:
    """One file for each kind: signing in again must not forget that the quota is used up."""
    safe = str(account).replace(":", "-", 1).replace("/", "_")
    name = "account-signed-out" if kind == SIGNED_OUT else "account-health"
    return cache_dir / f"{name}-{safe}.json"


def _read(cache_dir: Path | None, account: str, kind: str = HARD_QUOTA) -> AccountCircuit | None:
    if cache_dir is None or not account:
        return None
    try:
        raw = json.loads(circuit_path(cache_dir, account, kind).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("account") != account or raw.get("kind") != kind:
        return None
    observed = _parse_time(raw.get("observed_at"))
    if observed is None:
        return None
    return AccountCircuit(
        account=account,
        reason=str(raw.get("reason") or "provider hard quota"),
        observed_at=observed,
        clears_at=_parse_time(raw.get("clears_at")),
        evidence=str(raw.get("evidence") or ""),
        kind=kind,
    )


@contextmanager
def _locked(cache_dir: Path):
    """One writer at a time, across processes: each compares with what is there first."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    with (cache_dir / ".account-health.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def clear(cache_dir: Path | None, account: str, seen: AccountCircuit | None = None) -> bool:
    """Forget the account's refusal; with ``seen``, only while that is still the one kept."""
    kind = seen.kind if seen is not None else HARD_QUOTA
    if cache_dir is None or not account:
        return False
    try:
        with _locked(cache_dir):
            if seen is not None and _read(cache_dir, account, kind) != seen:
                return False
            circuit_path(cache_dir, account, kind).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def open_circuit(
    cache_dir: Path | None,
    account: str,
    *,
    now: datetime | None = None,
) -> AccountCircuit | None:
    """What keeps the account from running a turn: signed out, else a quota refusal."""
    if (out := signed_out(cache_dir, account)) is not None:
        return out
    circuit = _read(cache_dir, account)
    if circuit is None:
        return None
    moment = _aware(now or datetime.now(UTC))
    if circuit.clears_at is not None and circuit.clears_at <= moment:
        if clear(cache_dir, account, circuit):
            return None
        kept = _read(cache_dir, account)  # a newer refusal may have come in between
        return kept if kept != circuit else None
    return circuit


def refusal_detail(
    cache_dir: Path | None,
    account: str,
    *,
    now: datetime | None = None,
) -> tuple[str | None, datetime | None]:
    circuit = open_circuit(cache_dir, account, now=now)
    if circuit is None:
        return None, None
    if circuit.kind == SIGNED_OUT:
        return "signed out, until someone signs it in again", None
    reset = (
        f" until {circuit.clears_at.isoformat()}"
        if circuit.clears_at is not None
        else " until fresh provider health evidence"
    )
    return f"hard quota circuit open ({circuit.reason}){reset}", circuit.clears_at


def trip_hard_quota(
    cache_dir: Path | None,
    account: str,
    *,
    reason: str,
    evidence: str = "",
    clears_at: datetime | None = None,
    now: datetime | None = None,
    kind: str = HARD_QUOTA,
) -> bool:
    """Keep a refusal seen at ``now``. One seen later stays: a report read late says nothing
    newer about the account (#5749). False only when it could not be written."""
    if cache_dir is None or not account:
        return False
    moment = _aware(now or datetime.now(UTC))
    reset = _aware(clears_at) if clears_at is not None else None
    # A hard refusal observed now is stronger evidence than a stale reset timestamp in the
    # same payload. Only a boundary still ahead of this observation may reopen by time alone;
    # otherwise require a later healthy meter snapshot.
    if reset is not None and reset <= moment:
        reset = None
    payload = {
        "version": 1,
        "account": account,
        "kind": kind,
        "reason": reason[:200],
        "observed_at": moment.isoformat(),
        "clears_at": reset.isoformat() if reset is not None else None,
        "evidence": evidence[:500],
    }
    try:
        with _locked(cache_dir):
            kept = _read(cache_dir, account, kind)
            if kept is not None and kept.observed_at > moment:
                return True
            fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=".account-health-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as handle:
                    json.dump(payload, handle)
                os.replace(tmp, circuit_path(cache_dir, account, kind))
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    except OSError:
        return False
    return True


def trip_signed_out(
    cache_dir: Path | None, account: str, evidence: str, *, now: datetime | None = None
) -> bool:
    """Keep that the provider no longer accepts this account's sign-in (#6894).

    Only the CLI's own word counts. A refused usage read does not: an idle account's
    short-lived token runs out while its sign-in is fine, and with no work sent there nothing
    would renew it. The next usage reading that succeeds clears this."""
    return trip_hard_quota(
        cache_dir, account, reason="signed out", evidence=evidence, now=now, kind=SIGNED_OUT
    )


def signed_out(cache_dir: Path | None, account: str) -> AccountCircuit | None:
    return _read(cache_dir, account, SIGNED_OUT)


def clear_signed_out(cache_dir: Path | None, account: str) -> None:
    """Someone signed the account in: forget that it was signed out, and nothing else."""
    if (circuit := signed_out(cache_dir, account)) is not None:
        clear(cache_dir, account, circuit)


def full_windows(
    windows: Iterable[tuple[str, object, datetime | None]], *, fetched_at: datetime, now: datetime
) -> tuple[str, datetime | None]:
    """The one rule for "this account is full" (#6894): why, and when the last full window clears.

    A window is full at 100% until its reset; with no reset time, for as long as the reading is
    fresh. A missing figure is unknown, not zero and not full: ``("", None)`` says only that
    no window is known to be full, and each asker decides what not knowing means to it.
    """
    reason, clears_at, unknown_end = "", None, False
    for window, pct, resets_at in windows:
        if not isinstance(pct, int | float) or isinstance(pct, bool) or pct < FULL_PCT:
            continue
        if resets_at is None:
            if now - _aware(fetched_at) > READING_MAX_AGE:
                continue
            unknown_end = True
        elif resets_at <= now:
            continue
        else:
            clears_at = max(clears_at or resets_at, resets_at)
        until = f" until {resets_at.isoformat()}" if resets_at is not None else ""
        reason = reason or f"{window} window at {pct:.0f}%{until}"
    return reason, None if unknown_end else clears_at


def full_now(
    cache_dir: Path | None,
    account: str,
    snapshot: UsageSnapshot | None,
    *,
    now: datetime | None = None,
) -> str:
    """Why this account cannot run a turn now, or ``""``: a kept refusal, or a full window."""
    moment = _aware(now or datetime.now(UTC))
    reason, _ = refusal_detail(cache_dir, account, now=moment)
    if reason or snapshot is None:
        return reason or ""
    windows = [(window, *snapshot.window(window)) for window in USAGE_WINDOWS]
    return full_windows(windows, fetched_at=snapshot.fetched_at, now=moment)[0]


def reconcile_healthy_usage(
    cache_dir: Path | None,
    account: str,
    *,
    fetched_at: datetime,
    percentages: tuple[float | None, ...],
) -> bool:
    """Close only on newer complete evidence that every relevant window is below its limit.

    That the read succeeded at all is the proof an account is signed in again. ``fetched_at``
    is when the read was asked for: one already under way says nothing about a newer refusal."""
    out = signed_out(cache_dir, account)
    if out is not None and _aware(fetched_at) > out.observed_at:
        clear(cache_dir, account, out)
    circuit = _read(cache_dir, account)
    if circuit is None or _aware(fetched_at) <= circuit.observed_at:
        return False
    if not percentages or any(value is None for value in percentages):
        return False
    reported = [float(value) for value in percentages if value is not None]
    if max(reported) >= REFUSED_FROM_PCT:
        return False
    return clear(cache_dir, account, circuit)


def structured_reset_at(payload: object) -> datetime | None:
    """Read only explicit machine reset fields; prose reset guesses are not trustworthy."""
    reset_keys = {"reset_at", "resets_at", "reset_time", "reset_timestamp"}
    stack = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, value in current.items():
                if str(key).lower() in reset_keys:
                    parsed = _parse_time(value)
                    if parsed is not None:
                        return parsed
                if isinstance(value, (dict, list, tuple)):
                    stack.append(value)
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
    return None


_STATED_RESET = re.compile(
    r"\bresets\s+(?:(?P<month>[a-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
    r"(?P<period>am|pm)\s*\((?P<zone>[^()]+)\)(?:\s*$|\.(?:\s|$))",
    re.IGNORECASE,
)
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}


def stated_reset_at(evidence: str, *, now: datetime | None = None) -> datetime | None:
    """Parse Claude's exact provider-authored quota reset line.

    This is deliberately narrower than general prose parsing: the caller has already proved
    that ``evidence`` is the provider's short synthetic hard-quota answer. A named IANA zone
    and a 12-hour clock are required, matching the wire shape observed on this host. The next
    occurrence is the boundary; arbitrary phrases such as "tomorrow at noon" stay unknown.
    """
    match = _STATED_RESET.search(evidence.strip())
    if match is None:
        return None
    hour = int(match.group("hour"))
    minute = int(match.group("minute") or 0)
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        return None
    try:
        zone = ZoneInfo(match.group("zone").strip())
    except (ValueError, ZoneInfoNotFoundError):
        return None
    local_now = _aware(now or datetime.now(UTC)).astimezone(zone)
    hour = hour % 12 + (12 if match.group("period").lower() == "pm" else 0)
    if match.group("month") is not None:
        # A window further off than a day names its date, "resets Dec 2, 10am (…)" (#4764).
        # The year is not said: the next such date is the boundary.
        month = _MONTHS.get(match.group("month").lower())
        if month is None:
            return None
        for year in range(local_now.year, local_now.year + 5):  # Feb 29 waits for a leap year
            try:
                candidate = local_now.replace(
                    year=year,
                    month=month,
                    day=int(match.group("day")),
                    hour=hour,
                    minute=minute,
                    second=0,
                    microsecond=0,
                )
            except ValueError:
                continue  # Feb 29 outside a leap year: not this year's date
            if candidate > local_now:
                return candidate.astimezone(UTC)
        return None
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local_now:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)
