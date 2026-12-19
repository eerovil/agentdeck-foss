"""Reading and steering Poller Instances from AgentDeck (#182, designed in #107).

A Poller Instance is a oneshot timer job: it wakes, works, and exits, so there is no process to
call between wakes. Everything here follows from that.

* **Observation is reading its durable artifacts** — the state file, the health record it writes
  every wake, its activation record, and systemd's view of the timer. Never a live channel.
* **Freshness is a first-class signal, separate from state.** What the instance last reported and
  whether that is still believable are different questions, so the view carries both: an overdue
  instance reads as *stale — last seen N ago*, never as current. This is what stops a dead poller
  from showing a green light.
* **Pause and resume are direct writes.** There is nothing to call between wakes, so a control
  edits the instance's state file under its lock. The next wake reads it, and a paused instance
  keeps waking (and stays fresh) but starts no work. Pressing Pause twice leaves it paused, so a
  repeated press needs no id.

Nothing here reaches into engine internals: it reads the same durable files the engine publishes,
so the two can be deployed independently (#116).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .poller_engine import activation
from .poller_engine import health as engine_health
from .poller_engine.config import AUTO_RELEASE, DEFAULT_OWNERSHIP_LABEL
from .poller_engine.state import EnginePaths, StateStore

DEFAULT_INTERVAL_S = engine_health.DEFAULT_INTERVAL_S


def humanize_age(seconds: float) -> str:
    """An age in words an operator can scan. Every age on the poller page reads the same way."""
    count = int(seconds)
    if count < 90:
        return f"{count}s ago"
    if count < 5400:
        return f"{count // 60}m ago"
    if count < 172800:
        return f"{count // 3600}h ago"
    return f"{count // 86400}d ago"


@dataclass(frozen=True)
class TimerView:
    """What systemd says about this instance's timer, or nothing when it cannot be asked."""

    known: bool = False
    active: bool = False
    next_wake: str = ""
    last_result: str = ""

    @property
    def firing(self) -> bool:
        return self.known and self.active


@dataclass
class InstanceView:
    """One instance as an operator should see it: what it said, and whether to believe it."""

    instance: str
    exists: bool = False
    health: object | None = None  # engine_health.HealthVerdict
    paused: bool = False
    pause_note: str = ""
    last_cycle_at: str = ""
    age_seconds: float | None = None
    budget_holding: bool = False
    errors: tuple[str, ...] = ()
    last_error: str = ""
    # Which extension degraded the instance and why, in its own words (#2384).
    degraded_extensions: tuple[str, ...] = ()
    last_error_age_seconds: float | None = None
    # A failure the wakes since have not repeated is history, not the instance's state (#2384).
    last_error_current: bool = False
    version: dict = field(default_factory=dict)
    activation: dict = field(default_factory=dict)
    timer: TimerView = field(default_factory=TimerView)

    @property
    def state_label(self) -> str:
        """The one word an operator reads first, freshness included."""
        if not self.exists:
            return "not installed"
        verdict = getattr(self.health, "state", None)
        return getattr(verdict, "value", "unknown")

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(reason.value for reason in getattr(self.health, "reasons", ()) or ())

    @property
    def freshness(self) -> str:
        return getattr(getattr(self.health, "freshness", None), "value", "unknown")

    @property
    def believable(self) -> bool:
        """Is the last report recent enough to act on?"""
        return self.freshness == "fresh"

    @property
    def last_seen(self) -> str:
        """How long ago the instance last reported, in words an operator can scan."""
        if self.age_seconds is None:
            return "never"
        return humanize_age(self.age_seconds)

    @property
    def last_error_when(self) -> str:
        """When the last failure happened, so a weeks-old one does not read as today's."""
        if self.last_error_age_seconds is None:
            return ""
        return humanize_age(max(self.last_error_age_seconds, 0))

    @property
    def summary(self) -> str:
        """A single line for a list row: state, freshness, and what it is doing."""
        parts = [self.state_label]
        if not self.exists:
            return self.state_label
        if not self.believable:
            parts.append(f"last seen {self.last_seen}")
        if self.paused:
            parts.append("paused")
        return " · ".join(parts)


def _systemctl(*args: str, runner=None) -> tuple[int, str]:
    run = runner or _run
    return run(["systemctl", "--user", *args])


def _run(command: list[str]) -> tuple[int, str]:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return done.returncode, (done.stdout or "").strip()


def timer_view(instance: str, *, runner=None) -> TimerView:
    """Ask systemd about the timer. An unanswerable question is 'unknown', not 'off'."""
    unit = f"agentdeck-poller@{instance}.timer"
    code, out = _systemctl(
        "show",
        unit,
        "-p",
        "ActiveState",
        "-p",
        "NextElapseUSecRealtime",
        "-p",
        "Result",
        runner=runner,
    )
    if code != 0 or not out:
        return TimerView(known=False)
    values = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return TimerView(
        known=True,
        active=values.get("ActiveState") == "active",
        next_wake=values.get("NextElapseUSecRealtime", ""),
        last_result=values.get("Result", ""),
    )


def read_instance(
    root: str | Path,
    instance: str,
    *,
    now: datetime | None = None,
    interval_s: int = DEFAULT_INTERVAL_S,
    runner=None,
) -> InstanceView:
    """Build one instance's view from its durable files plus systemd — never a live call."""
    moment = now or datetime.now(UTC)
    base = Path(root).expanduser() / "instances" / instance
    view = InstanceView(instance=instance, timer=timer_view(instance, runner=runner))
    state_path = base / "state.json"
    if not state_path.exists() and not (base / "state.json.bak").exists():
        return view

    store = StateStore(EnginePaths.from_base(state_path))
    try:
        state = store.read()
    except Exception:
        # A state file this AgentDeck cannot read is a fact to show, not a page that fails.
        view.errors = ("durable state could not be read",)
        view.exists = True
        return view

    view.exists = True
    record = engine_health.record(state)
    view.health = engine_health.evaluate(state, now=moment, interval_s=interval_s)
    view.paused = engine_health.is_paused(state)
    view.pause_note = engine_health.pause_note(state)
    view.last_cycle_at = str(record.get("last_cycle_at") or "")
    view.age_seconds = engine_health.age_seconds(record, moment)

    last = record.get("last_report") or {}
    view.budget_holding = bool(last.get("budget_holds"))
    view.errors = tuple(str(item) for item in last.get("errors") or ())
    view.degraded_extensions = tuple(
        f"{name}: {value.get('reason') or 'degraded'}"
        for name, value in sorted((last.get("extensions") or {}).items())
        if isinstance(value, dict) and value.get("state") == "degraded"
    )
    view.last_error = str(record.get("last_error") or "")
    view.last_error_age_seconds = engine_health.age_seconds(
        {"last_cycle_at": record.get("last_error_at")}, moment
    )
    view.last_error_current = int(record.get("error_streak") or 0) > 0
    view.activation = _read_json(base / "activation.json")
    # Read through the one normalizer, so a record the staged activation wrote before #2157
    # still shows who activated it without the project having to be applied again.
    audit = activation.audit_view(view.activation)
    view.version = {
        "contract": audit["contract"],
        "config": audit["config_fingerprint"],
        "approved_by": audit["activated_by"],
    }
    return view


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def read_all(root: str | Path, **kwargs) -> list[InstanceView]:
    """Every installed instance, in name order."""
    return [read_instance(root, name, **kwargs) for name in _instance_names(root)]


def _instance_names(root: str | Path, *, strict: bool = False) -> list[str]:
    instances = Path(root).expanduser() / "instances"
    try:
        return sorted(child.name for child in instances.iterdir() if child.is_dir())
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []


# --- reusing a read of the durable poller files while they have not moved ---

#: Every file an engine-published read decodes, per instance: the TOML manifest
#: and the four JSON files a ``StateStore`` load opens.
_DURABLE_INPUTS = (
    "poller.toml",
    "overlay.toml",
    "state.json",
    "state.json.bak",
    "controls.json",
    "controls.json.bak",
)

#: (reader, root) -> (fingerprint, result). One entry per reader per poller root,
#: which in practice is a handful.
_DURABLE_MEMO: dict[tuple[str, ...], tuple[tuple, object]] = {}


def _durable_signature(root: str | Path) -> tuple:
    """A (size, mtime) fingerprint of every durable file these readers decode."""
    parts: list[tuple] = []
    for instance in _instance_names(root):
        parts.extend(_instance_signature(root, instance))
    return tuple(parts)


def _instance_signature(root: str | Path, instance: str) -> tuple:
    """``_durable_signature``'s part for one instance: its own files."""
    base_root = Path(root).expanduser() / "instances"
    mine: list[tuple] = []
    for name in _DURABLE_INPUTS:
        try:
            stat = (base_root / instance / name).stat()
        except OSError:
            mine.append((instance, name))
        else:
            mine.append((instance, name, stat.st_size, stat.st_mtime_ns))
    return tuple(mine)


def _durable_memo[T](name: str, root: str | Path, compute: Callable[[str | Path], T]) -> T:
    """``compute(root)``, reused for as long as the files it reads have not moved.

    The engine republishes these on its wake cycle — every ~30 s on this host —
    with ``os.replace`` of a fresh temp file, so size and mtime move whenever the
    content does. The deck reads them far more often than that: once per attached
    chat stream every five seconds, and again on every triage refresh. Stating
    all five instances costs ~100 us against ~11 ms to decode the 1.6 MB they
    hold, so asking before decoding is the whole saving (#1362).

    Only readers whose result is immutable and content-determined may use this.
    The fingerprint is taken *before* the decode, so a view built while a writer
    was mid-publish is stored under the pre-write fingerprint and replaced by the
    next call rather than served on.
    """
    key = (name, str(Path(root).expanduser()))
    signature = _durable_signature(root)
    remembered = _DURABLE_MEMO.get(key)
    if remembered is not None and remembered[0] == signature:
        return remembered[1]  # type: ignore[return-value]
    value = compute(root)
    _DURABLE_MEMO[key] = (signature, value)
    return value


def forget_durable_reads() -> None:
    """Drop every memoized read. For tests that rewrite state within one mtime tick."""
    _DURABLE_MEMO.clear()
    _TOML_MEMO.clear()


# --- reusing a parsed TOML file while it has not moved ---

#: (reader, path) -> (fingerprint, result): a few per Poller project.
_TOML_MEMO: dict[tuple[str, str], tuple[tuple, object]] = {}
#: A file changed this recently is parsed again every time: a second write inside the same
#: filesystem clock tick, at the same size, would leave its fingerprint as it was.
_TOML_SETTLE_NS = 1_000_000_000


def _parsed_toml[T](name: str, path: Path, parse: Callable[[dict], T]) -> T:
    """``parse`` of the TOML file at ``path``, reused for as long as the file has not moved.

    One page asks for every project's labels, accounts and repositories once per project it
    may start a Work in: hundreds of parses, a quarter of a second of each open (#4639).
    The result is shared between callers, so nobody may change it. Raises what the read does
    (``OSError``, ``ValueError``), and remembers no failure.
    """
    key = (name, str(path))
    with path.open("rb") as handle:
        stat = os.fstat(handle.fileno())
        signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        remembered = _TOML_MEMO.get(key)
        if remembered is not None and remembered[0] == signature:
            return remembered[1]  # type: ignore[return-value]
        value = parse(tomllib.load(handle))
    if abs(time.time_ns() - stat.st_ctime_ns) > _TOML_SETTLE_NS:
        _TOML_MEMO[key] = (signature, value)
    return value


def _overlay(path: Path) -> dict:
    """A machine-local overlay as parsed; shared, so never changed by a reader."""
    return _parsed_toml("overlay", path, lambda raw: raw)


# --- the board as a read model: which repositories hold issues, and which instance reads them ---


@dataclass(frozen=True)
class BoardScope:
    """What one instance's published manifest says about where its issues live."""

    instance: str
    org: str = ""
    # No GitHub Project behind this instance: card status is a `status:*` label (#1481). The
    # deck reads status out of engine state either way, so this only says which fact makes the
    # scope complete — a boardless instance has no project number to be missing.
    boardless: bool = False
    project_number: int = 0
    ownership_label: str = ""
    ownership_labels: tuple[str, ...] = ()
    # The label that limits a card to a written spec (``board.spec_only_label``), or empty.
    spec_only_label: str = ""
    # ``owner/repo`` for every ``[[repos]]`` entry with ``holds_issues = true``.
    issue_repositories: tuple[str, ...] = ()
    # ``owner/repo`` of the repository declared ``holds_artifacts``, and each issue
    # repository that borrows another's checkout paired with the one it borrows (#2143).
    artifact_repositories: tuple[str, ...] = ()
    borrowed_workspaces: tuple[tuple[str, str], ...] = ()
    readable: bool = True
    state_readable: bool = True
    # The instance's ``state.json``, set only when it was read: where a deck request for one of
    # its repositories goes (#2748).
    state_path: str = ""

    @property
    def usable(self) -> bool:
        return self.readable and bool(self.org)

    @property
    def complete(self) -> bool:
        backend = self.boardless or self.project_number > 0
        return self.usable and backend and self.state_readable


@dataclass(frozen=True)
class BoardView:
    """Every instance's declared scope, plus whether the read was whole.

    ``complete`` carries the same rule ``GitContexts`` states for pull requests:
    **an incomplete lookup is not absence.** An instance whose manifest or state
    file could not be read leaves ``complete`` false, so a caller reports what it
    would have found as *unknown* rather than as nothing.
    """

    scopes: tuple[BoardScope, ...] = ()
    complete: bool = True

    @property
    def issue_repositories(self) -> tuple[str, ...]:
        """Every ``owner/repo`` any instance declares with ``holds_issues``, deduped."""
        seen: dict[str, str] = {}
        for scope in self.scopes:
            for repository in scope.issue_repositories:
                seen.setdefault(repository.lower(), repository)
        return tuple(seen[key] for key in sorted(seen))

    def managing(self, repository: str) -> tuple[BoardScope, ...]:
        """Every readable instance whose manifest holds ``repository``'s issues (#2748).

        A deck request for one of its issues goes to the instance that reads that repository.
        """
        lowered = repository.lower()
        return tuple(
            scope
            for scope in self.scopes
            if scope.state_path
            and any(item.lower() == lowered for item in scope.issue_repositories)
        )

    def ownership_label(self, repository: str) -> str:
        """The label that hands work to the engine for this repository, if declared."""
        lowered = repository.lower()
        for scope in self.scopes:
            if any(item.lower() == lowered for item in scope.issue_repositories):
                return scope.ownership_label
        return ""

    def ownership_labels(self, repository: str) -> tuple[str, ...]:
        """Every label that hands work to the engine for this repository."""
        lowered = repository.lower()
        for scope in self.scopes:
            if any(item.lower() == lowered for item in scope.issue_repositories):
                return scope.ownership_labels or (
                    (scope.ownership_label,) if scope.ownership_label else ()
                )
        return ()


@dataclass(frozen=True)
class _ManifestFacts:
    org: str = ""
    boardless: bool = False
    project_number: int = 0
    ownership_label: str = ""
    ownership_labels: tuple[str, ...] = ()
    spec_only_label: str = ""
    issue_repos: tuple[str, ...] = ()
    artifact_repos: tuple[str, ...] = ()
    borrowed: tuple[tuple[str, str], ...] = ()
    # The engine merges a passed review itself (``auto_release``, #2101). Without it a pass
    # waits for a person's ``/merge``, never for the deck (#2399).
    releases_itself: bool = False
    # The repositories that merge on their own in a project that does not (``[[repos]]
    # auto_release = true``, #4172), as the manifest names them.
    releasing_repos: tuple[str, ...] = ()
    # The repositories whose pre-review-done also checks the tests (``[[repos]] check_tests =
    # true``, #4326), as the manifest names them.
    tests_checked_repos: tuple[str, ...] = ()
    # The repositories with lighter review outside their guarded code (``[[repos]]
    # light_review = "guarded.json"``, ``light_review_limit``, #4399): ``(id, path, limit)``.
    light_review_repos: tuple[tuple[str, str, int], ...] = ()
    # The repositories that name their pull-request test command (``[[repos]] test_command``,
    # #5068): ``(id, command)``. The deck runs it itself after a base update.
    test_command_repos: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The repositories whose GitHub checks are the verification (``verification =
    # "github_checks"``, #2364), as the manifest names them.
    ci_repos: tuple[str, ...] = ()
    # The ``agentdeck_job`` repositories whose GitHub checks must also be green
    # (``github_checks_required``, #3919).
    checks_required_repos: tuple[str, ...] = ()
    # The repositories whose review pass is the verification (``verification =
    # "review_only"``, #2729, #2832), as the manifest names them.
    review_only_repos: tuple[str, ...] = ()
    # The repositories that deploy what merges (``auto_deploys``, #2760).
    deploy_repos: tuple[str, ...] = ()
    # ``(repo id, deploy_name)`` of the deploying repositories that name their production
    # deploy (#4445): the deck's deploy wait on a merge there is named by it.
    deploy_names: tuple[tuple[str, str], ...] = ()
    # ``(repo id, published_label)`` of the issue repositories whose Works' issues carry a
    # label once their registered pull requests all merged (#4794).
    published_labels: tuple[tuple[str, str], ...] = ()
    # Every ``[[repos]]`` id, issue repository or not, as the manifest names it.
    repos: tuple[str, ...] = ()
    # The ``[[repos]]`` ids that hold code (``holds_code = true``, #4233).
    code_repos: tuple[str, ...] = ()
    # ``[policy] merge_method``: how a release merges (#2895 step 2 merges in the deck).
    merge_method: str = "merge"
    # The ``[authorization]`` slot as the engine parses it (``authorization.parse_policy``):
    # who holds each tier, for the deck's own release (#2895). ``None`` when absent.
    authorization: Any = None
    # ``[staging]`` (#3180): the project's branch staging copies, and which of its
    # repositories deploy into them. ``None`` when the manifest declares none.
    staging: Any = None
    staging_repos: tuple[str, ...] = ()
    # ``[testing] marker`` (#5109): the HTML comment name (``<!-- <marker>=<email> -->``) the
    # project's agent posts on an issue to hand its Work to a person for testing; empty when
    # the project hands nothing over.
    testing_marker: str = ""
    # ``[decks] main`` (#3755): the login of the deck that takes the unassigned issues of a
    # project several decks share, lowercased; empty when one deck alone watches it.
    main_deck: str = ""
    # ``[policy] review_strictness`` (#5344): how strict the project's reviews are; ``strict``
    # when unnamed or not one of ``review_text.REVIEW_STRICTNESS``.
    review_strictness: str = "strict"
    readable: bool = True


def _manifest(path: Path) -> _ManifestFacts:
    try:
        return _parsed_toml("manifest", path, _manifest_facts)
    except (OSError, ValueError):  # TOMLDecodeError is a ValueError
        return _ManifestFacts(readable=False)


def _manifest_facts(raw: dict) -> _ManifestFacts:
    boardless = "board" not in raw
    board = raw.get("board")
    # No [board] table is the boardless declaration (#1481): the project keeps card status in
    # `status:*` labels, and what survives the table's absence is authored at the top level.
    if boardless:
        board = raw
    elif not isinstance(board, dict):
        # Match the authoritative config parser: a present malformed board is invalid, not an
        # alternate spelling of the boardless declaration.
        return _ManifestFacts(readable=False)
    org = board.get("org")
    project_number = 0 if boardless else board.get("project_number")
    ownership = board.get("ownership_label")
    configured = [ownership] if isinstance(ownership, str) else ownership
    ownership_labels = tuple(
        item.strip()
        for item in (configured if isinstance(configured, list) else [])
        if isinstance(item, str) and item.strip()
    ) or (DEFAULT_OWNERSHIP_LABEL,)
    spec_only = board.get("spec_only_label")
    capabilities = raw.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    policy = raw.get("policy")
    merge_method = policy.get("merge_method") if isinstance(policy, dict) else None
    authorization = raw.get("authorization")
    repos = raw.get("repos")
    issue_repos = tuple(
        str(entry.get("id")).strip()
        for entry in (repos if isinstance(repos, list) else [])
        if isinstance(entry, dict) and entry.get("holds_issues") and entry.get("id")
    )
    return _ManifestFacts(
        org=org.strip() if isinstance(org, str) else "",
        boardless=boardless,
        project_number=(
            project_number
            if isinstance(project_number, int) and not isinstance(project_number, bool)
            else 0
        ),
        # A project that names no ownership label still has one: the engine's own
        # default is what decides which cards it picks up, so the deck must read
        # the same value rather than reporting that the project declared nothing.
        ownership_label=ownership_labels[0],
        ownership_labels=ownership_labels,
        spec_only_label=spec_only.strip() if isinstance(spec_only, str) else "",
        issue_repos=issue_repos,
        releases_itself=bool(capabilities.get(AUTO_RELEASE)),
        merge_method=(merge_method if merge_method in {"merge", "squash", "rebase"} else "merge"),
        review_strictness=_review_strictness(policy),
        authorization=_authorization(authorization),
        **_staging(raw.get("staging")),
        testing_marker=_testing_marker(raw.get("testing")),
        ci_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and str(entry.get("verification") or "").strip() == "github_checks"
        ),
        checks_required_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and entry.get("github_checks_required") is True
        ),
        review_only_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and str(entry.get("verification") or "").strip() == "review_only"
        ),
        artifact_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict) and entry.get("holds_artifacts") and entry.get("id")
        ),
        deploy_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict) and entry.get("auto_deploys") is True and entry.get("id")
        ),
        deploy_names=tuple(
            (str(entry.get("id")).strip(), entry["deploy_name"].strip())
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and entry.get("auto_deploys") is True
            and isinstance(entry.get("deploy_name"), str)
            and entry["deploy_name"].strip()
        ),
        published_labels=tuple(
            (str(entry.get("id")).strip(), entry["published_label"].strip())
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and entry.get("holds_issues") is True
            and isinstance(entry.get("published_label"), str)
            and entry["published_label"].strip()
            and len(entry["published_label"].strip()) <= 50
        ),
        releasing_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict) and entry.get("auto_release") is True and entry.get("id")
        ),
        tests_checked_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict) and entry.get("check_tests") is True and entry.get("id")
        ),
        light_review_repos=tuple(
            (
                str(entry.get("id")).strip(),
                entry["light_review"].strip(),
                _light_limit(entry.get("light_review_limit")),
            )
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and isinstance(entry.get("light_review"), str)
            and entry["light_review"].strip()
        ),
        test_command_repos=tuple(
            (str(entry.get("id")).strip(), command)
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and (command := _test_command(entry.get("test_command")))
        ),
        borrowed=tuple(
            (str(entry.get("id")).strip(), entry["workspace"].strip())
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict)
            and entry.get("id")
            and isinstance(entry.get("workspace"), str)
            and entry["workspace"].strip()
        ),
        repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict) and entry.get("id")
        ),
        code_repos=tuple(
            str(entry.get("id")).strip()
            for entry in (repos if isinstance(repos, list) else [])
            if isinstance(entry, dict) and entry.get("holds_code") is True and entry.get("id")
        ),
        main_deck=_main_deck(raw.get("decks")),
        readable=True,
    )


def _main_deck(decks: object) -> str:
    main = decks.get("main") if isinstance(decks, dict) else None
    return main.strip().lower() if isinstance(main, str) else ""


def _qualified(org: str, repo: str) -> str:
    """``owner/repo`` for a manifest repository id, which may name the repo alone."""
    return repo if "/" in repo else f"{org}/{repo}"


@dataclass(frozen=True)
class LabelTarget:
    """One issue repository and every label that hands its issues to the engine."""

    repository: str
    ownership_labels: tuple[str, ...]


def issue_label_targets(root: str | Path) -> tuple[LabelTarget, ...]:
    """Every installed instance's issue repositories with their ownership labels (#2505).

    Read from the manifests alone, never from ``state.json``: the ``gh`` shim asks this
    once per ``gh issue create`` from a fresh process, where ``read_board``'s memo is
    always empty and decoding every instance's state would cost it most of a second.
    Instances come in name order, so a repository two manifests declare keeps the first
    one's canonical label.
    """
    base_root = Path(root).expanduser() / "instances"
    found: list[LabelTarget] = []
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not facts.readable or not facts.org:
            continue
        for repo in facts.issue_repos:
            found.append(LabelTarget(_qualified(facts.org, repo), facts.ownership_labels))
    return tuple(found)


def work_repositories(root: str | Path) -> frozenset[str]:
    """Lowercased ``owner/repo`` of every repository a project declares (#2895, #3732).

    Manifest-only, like ``issue_label_targets``: the Work event router asks this for the
    repository of each delivery, and the project is named by its own manifest, never by
    what its engine last wrote.
    """
    base_root = Path(root).expanduser() / "instances"
    found: set[str] = set()
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if facts.readable and facts.org:
            found.update(_qualified(facts.org, repo).lower() for repo in facts.repos)
    return frozenset(found)


def work_code_repositories(root: str | Path) -> frozenset[str]:
    """Lowercased ``owner/repo`` of every repository a project's manifest says ``holds_code``
    (#5098). Manifest-only, as ``work_repositories`` is: whether a Work's own repository
    holds code never depends on which clones this host's overlay names."""
    base_root = Path(root).expanduser() / "instances"
    found: set[str] = set()
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if facts.readable and facts.org:
            found.update(_qualified(facts.org, repo).lower() for repo in facts.code_repos)
    return frozenset(found)


def work_start_labels(root: str | Path) -> dict[str, frozenset[str]]:
    """The ownership labels that start a Work, by issue repository.

    Lowercased ``owner/repo`` to lowercased labels (#2895 step 5b): the deck starts a
    project's Work when one of these lands on an issue no chat owns yet.
    Manifest-only, as ``work_repositories`` is.
    """
    base_root = Path(root).expanduser() / "instances"
    found: dict[str, frozenset[str]] = {}
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org):
            continue
        labels = frozenset(label.lower() for label in facts.ownership_labels)
        for repo in facts.issue_repos:
            found.setdefault(_qualified(facts.org, repo).lower(), labels)
    return found


def work_unassigned_elsewhere(root: str | Path) -> frozenset[str]:
    """The issue repositories whose unassigned issues another deck takes.

    Lowercased ``owner/repo`` of each project whose overlay sets ``[claims] unassigned =
    false`` (#3731), or whose shared manifest names another person's deck as ``[decks] main``
    (#3755): this deck starts only the issues assigned to its own person there. An overlay
    that cannot be read leaves its project as it was, taking unassigned issues.
    """
    from .poller_engine.config import is_main_deck

    base_root = Path(root).expanduser() / "instances"
    found: set[str] = set()
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org):
            continue
        if facts.main_deck and not is_main_deck(facts.main_deck):
            found.update(_qualified(facts.org, repo).lower() for repo in facts.issue_repos)
            continue
        try:
            claims = _overlay(base_root / instance / "overlay.toml").get("claims")
        except (OSError, ValueError):
            continue
        if isinstance(claims, dict) and claims.get("unassigned") is False:
            found.update(_qualified(facts.org, repo).lower() for repo in facts.issue_repos)
    return frozenset(found)


def work_evidence_repositories(root: str | Path) -> dict[str, str]:
    """Each project's evidence repository, by lowercased issue repository (#3098).

    The ``owner/repo`` its manifest declares ``holds_artifacts`` (#1791), where a Work agent
    commits its screenshots; a project that declares none is left out. Manifest-only, as
    ``work_start_labels`` is.
    """
    base_root = Path(root).expanduser() / "instances"
    found: dict[str, str] = {}
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org and facts.artifact_repos):
            continue
        evidence = _qualified(facts.org, facts.artifact_repos[0])
        for repo in facts.issue_repos:
            found.setdefault(_qualified(facts.org, repo).lower(), evidence)
    return found


def _light_limit(value: object) -> int:
    """``light_review_limit``: a positive integer, else the default of 15 (#4399)."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 15


def _test_command(value: object) -> tuple[str, ...]:
    """``test_command`` (#5068): a list of words, or a string split as a shell would; empty
    when absent or malformed, so a bad entry reads as none rather than a guessed command.
    The engine's manifest check reads it the same way."""
    from .poller_engine.config import _command_words

    return _command_words(value)


def _overlay_checkouts(instance_dir: Path) -> dict[str, str]:
    """The overlay's ``[checkouts]``, by lowercased repository id; empty when unread."""
    try:
        checkouts = _overlay(instance_dir / "overlay.toml").get("checkouts")
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(checkouts, dict):
        return {}
    return {
        str(key).lower(): value.strip()
        for key, value in checkouts.items()
        if isinstance(value, str) and value.strip()
    }


def work_code_checkouts(root: str | Path) -> dict[str, tuple[str, ...]]:
    """Each project's code checkouts on this host, by lowercased issue repository (#4233).

    The folders its machine-local overlay's ``[checkouts]`` names for a repository its
    manifest says ``holds_code`` (not an evidence clone), as written there (``~`` not
    expanded), in its order; a project whose overlay names none, or cannot be read, is
    left out. These are shared main checkouts a person or another agent may have left on
    any branch or commit, so a Work's agent is told to read GitHub's branch in them.
    """
    base_root = Path(root).expanduser() / "instances"
    found: dict[str, tuple[str, ...]] = {}
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org):
            continue
        try:
            checkouts = _overlay(base_root / instance / "overlay.toml").get("checkouts")
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if not isinstance(checkouts, dict):
            continue
        code = {repo.lower() for repo in facts.code_repos}
        paths = tuple(
            dict.fromkeys(
                value.strip()
                for key, value in checkouts.items()
                if str(key).lower() in code and isinstance(value, str) and value.strip()
            )
        )
        if not paths:
            continue
        for repo in facts.issue_repos:
            found.setdefault(_qualified(facts.org, repo).lower(), paths)
    return found


def work_epic_layout(root: str | Path, *, strict: bool = False):
    """Where an epic's branch goes in each project (#5250), as ``epic_branch.Layout``.

    ``code``: for each issue repository the manifest says holds no code, the code repositories
    its overlay's ``[checkouts]`` names, from the first project naming any (``owner/repo``,
    the same project and list ``work_code_checkouts`` gives as paths); a part of an epic
    there gathers on ``epic/<n>`` in each of them.
    ``trackers``: for each code repository, its project's issue repositories that hold no code,
    whose epic #n may claim that repository's ``epic/<n>``. Manifest-only but for the
    checkouts, as ``work_code_checkouts`` is; an unread project is left out, but ``strict``
    raises ``OSError`` on an unread root or any installed project whose manifest is missing,
    unread or names no organisation or issue repositories (#5266 review): a merge with no
    press must not take a missing tracker for none.
    """
    from .epic_branch import Layout

    base_root = Path(root).expanduser() / "instances"
    code: dict[str, tuple[str, ...]] = {}
    trackers: dict[str, tuple[str, ...]] = {}
    if strict:
        names = sorted(child.name for child in base_root.iterdir() if child.is_dir())
    else:
        names = _instance_names(root)
    for instance in names:
        manifest = base_root / instance / "poller.toml"
        facts = _manifest(manifest)
        if strict and not (facts.readable and facts.org and facts.issue_repos):
            # Every installed project must say who may claim an epic branch (owner's narrow fix,
            # #5266 review): a missing, unread or incomplete manifest is not "no trackers".
            raise OSError(f"{manifest} does not name its organisation and repositories")
        if not (facts.readable and facts.org):
            continue
        holds = {_qualified(facts.org, repo).lower() for repo in facts.code_repos}
        issues_only = tuple(
            _qualified(facts.org, repo)
            for repo in facts.issue_repos
            if _qualified(facts.org, repo).lower() not in holds
        )
        for repo in holds:
            trackers[repo] = tuple(dict.fromkeys((*trackers.get(repo, ()), *issues_only)))
        if not issues_only:
            continue
        named = _overlay_checkouts(base_root / instance)
        targets = tuple(
            dict.fromkeys(
                _qualified(facts.org, repo) for repo in facts.code_repos if repo.lower() in named
            )
        )
        for repo in issues_only:
            # The first project that names checkouts for it, as ``work_code_checkouts`` picks
            # the brief's paths, so the branches go where the brief says the code is.
            if targets and not code.get(repo.lower()):
                code[repo.lower()] = targets
            else:
                code.setdefault(repo.lower(), ())
    return Layout(code=code, trackers=trackers)


def codex_work(root: str | Path, repository: str) -> bool | None:
    """Explicit project opt-in. An unreadable policy must never select a billing account."""
    return project_accounts(root, repository)[1]


def project_accounts(
    root: str | Path, repository: str
) -> tuple[tuple[str, ...] | None, bool | None]:
    """Read eligibility and opt-in from one inventory. Unknown is never unrestricted."""
    try:
        accounts, switches, complete = _worker_inventory(root, strict=True)
    except OSError:
        return None, None
    key = repository.lower()
    if switches.get(key, False if complete else None) is None:
        return None, None
    return accounts.get(key, ()), switches.get(key, False)


def work_accounts(root: str | Path) -> dict[str, tuple[str, ...] | None]:
    return _worker_inventory(root, strict=False)[0]


def _worker_inventory(root: str | Path, *, strict: bool):
    """Each project repository's worker accounts, in preference order (#2895).

    The machine-local overlay's ``[worker] account`` then ``fallback_accounts``, as the Poller
    picks its worker's account: the deck starts a project's Work on the account the
    project chose (a work project on its work subscription), not on whichever is free first.
    An empty tuple means the project names no preference. ``None`` means its overlay did not
    answer, so a caller must fail closed rather than choose an account the project may not name.
    """
    base_root = Path(root).expanduser() / "instances"
    found: dict[str, tuple[str, ...] | None] = {}
    switches = {}
    complete = True
    for instance in _instance_names(root, strict=strict):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org):
            complete = False
            continue
        worker = None
        try:
            worker = _overlay(base_root / instance / "overlay.toml").get("worker")
        except (OSError, tomllib.TOMLDecodeError):
            ordered = None
        else:
            if worker is None:
                ordered = ()
            elif not isinstance(worker, dict):
                ordered = None
            else:
                first = worker.get("account")
                rest = worker.get("fallback_accounts")
                valid = (first is None or isinstance(first, str)) and (
                    rest is None
                    or isinstance(rest, list)
                    and all(isinstance(key, str) for key in rest)
                )
                keys = [first] if isinstance(first, str) else []
                keys += rest if isinstance(rest, list) else []
                ordered = (
                    tuple(dict.fromkeys(key.strip() for key in keys if key.strip()))
                    if valid
                    else None
                )
        for repo in facts.issue_repos:
            key = _qualified(facts.org, repo).lower()
            found.setdefault(key, ordered)
            flag = worker.get("codex_work", False) if isinstance(worker, dict) else False
            switches.setdefault(key, flag if ordered is not None and type(flag) is bool else None)
    return found, switches, complete


def work_models(root: str | Path, today: date | None = None) -> dict[str, str]:
    """Each project repository's own default model for a Work's agent, where one is set (#4723).

    The machine-local overlay's ``[worker] model`` (a provider's model alias, as New work
    offers them), read beside the accounts ``work_accounts`` reads. ``model_from`` and
    ``model_until`` are optional TOML dates on this host's clock: the model holds from the
    first day through the day before the second, so a trial ends by itself for new Works.
    ``model_repos`` optionally names the issue repositories it holds for, by manifest id;
    without it, every one of the project's. Reviewers and helpers never read it. An
    unreadable overlay or a malformed value names no model for that project alone, and says
    so in the log: the Work then starts on the account's default, as before.
    """
    today = today or date.today()
    base_root = Path(root).expanduser() / "instances"
    warn = logging.getLogger(__name__).warning
    found: dict[str, str] = {}
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org):
            continue
        try:
            worker = _overlay(base_root / instance / "overlay.toml").get("worker")
        except (OSError, ValueError):  # not TOML, or not UTF-8: this project's alone
            warn("work model: %s's overlay is unreadable", instance)
            continue
        if not isinstance(worker, dict) or "model" not in worker:
            continue
        model = worker["model"]
        start, end = worker.get("model_from"), worker.get("model_until")
        only = worker.get("model_repos")
        if (
            not isinstance(model, str)
            or not model.strip()
            or not all(limit is None or type(limit) is date for limit in (start, end))
            or (start is not None and end is not None and start >= end)
            or not (
                only is None
                or isinstance(only, list)
                and only
                and all(isinstance(repo, str) for repo in only)
            )
        ):
            warn(
                "work model: %s's [worker] model, model_from, model_until or model_repos"
                " is malformed",
                instance,
            )
            continue
        if (start is not None and today < start) or (end is not None and today >= end):
            continue
        named = None if only is None else {repo.strip().lower() for repo in only}
        if named is not None and (unknown := named - {r.lower() for r in facts.issue_repos}):
            warn("work model: %s's model_repos names no issue repository: %s", instance, unknown)
        for repo in facts.issue_repos:
            if named is None or repo.lower() in named:
                found.setdefault(_qualified(facts.org, repo).lower(), model.strip())
    return found


def _review_strictness(policy: object) -> str:
    """``[policy] review_strictness`` (#5344), ``strict`` unless it names a known level."""
    from .review_text import DEFAULT_REVIEW_STRICTNESS, REVIEW_STRICTNESS

    value = policy.get("review_strictness") if isinstance(policy, dict) else None
    value = value.strip().lower() if isinstance(value, str) else ""
    return value if value in REVIEW_STRICTNESS else DEFAULT_REVIEW_STRICTNESS


def _testing_marker(raw: object) -> str:
    """The manifest's ``[testing] marker`` (#5109), or ``""`` when absent or unusable: a
    name that could not stand inside ``<!-- …= -->`` hands nothing over."""
    marker = raw.get("marker") if isinstance(raw, dict) else None
    if not isinstance(marker, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", marker.strip()):
        return ""
    return marker.strip()


def _staging(raw: object) -> dict[str, Any]:
    """The manifest's ``[staging]`` table (#3180), or nothing when it is absent or unusable.

    ``environment_prefix`` starts the GitHub deployment environment of each branch copy,
    ``repos`` are the repositories that deploy into one, and ``links`` the copy's addresses as
    ``{label, url}`` tables whose ``url`` holds ``{slug}``.
    """
    from .staging_deploys import StagingSite

    if not isinstance(raw, dict):
        return {}
    prefix = raw.get("environment_prefix")
    repos = raw.get("repos")
    if not isinstance(prefix, str) or not prefix.strip() or not isinstance(repos, list):
        return {}
    links = tuple(
        (entry["label"].strip(), entry["url"].strip())
        for entry in raw.get("links") or ()
        if isinstance(entry, dict)
        and isinstance(entry.get("label"), str)
        and isinstance(entry.get("url"), str)
        and entry["label"].strip()
        and entry["url"].strip().startswith("https://")
    )
    return {
        "staging": StagingSite(prefix.strip(), links),
        "staging_repos": tuple(
            repo.strip() for repo in repos if isinstance(repo, str) and repo.strip()
        ),
    }


def _authorization(raw: object) -> Any:
    """The manifest's ``[authorization]`` slot parsed as the engine parses it."""
    from .poller_engine.authorization import parse_policy

    return parse_policy(raw if isinstance(raw, dict) else {})


#: The light path's command where a repository names none (#4399).
LIGHT_SCRIPT = ("bin/test.sh",)


@dataclass(frozen=True)
class Policy:
    """What a project's manifest says about merging (``release_policies``)."""

    auto_release: bool = False
    merge_method: str = "merge"
    review_only: frozenset[str] = frozenset()  # lowercased owner/repo
    github_checks: frozenset[str] = frozenset()
    #: Verification-job repositories whose GitHub checks must also be present and green
    #: (``github_checks_required``, #3919): no reported check is not a pass there.
    checks_required: frozenset[str] = frozenset()
    #: The manifest's ``[authorization]`` slot (``authorization.parse_policy``): who holds
    #: Release, by allowlist or by GitHub permission at the tier's role bar. ``None`` admits no
    #: login, only the deck's own reviewer.
    authorization: object | None = None
    #: The manifest's ``spec_only_label``: a Work carrying it is a spec, never merged (D12).
    spec_only_label: str = ""
    #: The repositories whose merges deploy by themselves (``auto_deploys``), lowercased
    #: ``owner/repo``: the message after a merge says how to wait for that deploy (#3141).
    deploys: frozenset[str] = frozenset()
    #: The production deploy's name in each of ``deploys`` that gives one (``[[repos]]
    #: deploy_name``, #4445), by lowercased ``owner/repo``: the deck's deploy wait on a merge
    #: there is named by it, so it reads commit statuses and counts a later deploy containing
    #: the merge.
    deploy_names: tuple[tuple[str, str], ...] = ()
    #: The manifest's ``[staging]`` (#3180): its branch copies (``StagingSite``), and the
    #: repositories, lowercased ``owner/repo``, that deploy into them.
    staging: object | None = None
    staging_repos: frozenset[str] = frozenset()
    #: The manifest's ``[testing] marker`` (#5109): the newest ``<!-- <marker>=<email> -->`` the
    #: deck's own account posted on a Work's issue hands it to that person for testing, and an
    #: empty value takes it back. ``""`` when the project hands nothing over.
    testing_marker: str = ""
    #: The repositories that merge on their own (``[[repos]] auto_release = true``, #4172),
    #: lowercased ``owner/repo``, in a project whose own ``auto_release`` is off: a pass there
    #: merges with nobody pressing Merge, while the project's other repositories still wait.
    auto_release_repos: frozenset[str] = frozenset()
    #: The repositories whose pre-review-done also checks the tests (``[[repos]] check_tests
    #: = true``, #4326), lowercased ``owner/repo``: read by the router, not the release.
    tests_checked: frozenset[str] = frozenset()
    #: The label kept on a Work's issue while every pull request registered for it has
    #: merged (``[[repos]] published_label``, #4794), by lowercased ``owner/repo`` of the
    #: issue: read by the router's ``work_published``, not the release.
    published_labels: tuple[tuple[str, str], ...] = ()
    #: The repositories with lighter review outside their guarded code (#4399): ``(lowercased
    #: owner/repo, guarded list's path, review point limit, checkout on this host or "")``.
    light_review: tuple[tuple[str, str, int, str], ...] = ()
    #: The repositories that name their pull-request test command (``[[repos]]
    #: test_command``, #5068): ``(lowercased owner/repo, command)``. After a base update the
    #: deck runs it itself, and a light pull request merges on it in place of ``bin/test.sh``.
    test_commands: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: The manifest's ``[policy] review_strictness`` (#5344): one of ``REVIEW_STRICTNESS``.
    review_strictness: str = "strict"

    def test_command(self, repository: str) -> tuple[str, ...]:
        """The command ``repository`` names for its pull requests, ``()`` when none (#5068)."""
        return dict(self.test_commands).get(repository.lower(), ())

    def light_command(self, repository: str) -> tuple[str, ...]:
        """The command a light pull request in ``repository`` merges on (#4399, #5068)."""
        return self.test_command(repository) or LIGHT_SCRIPT

    def light_commands(self, repository: str) -> tuple[tuple[str, ...], ...]:
        """Every command whose run counts for a light head there: the named one and plain
        ``bin/test.sh``, the stronger run (#5068 design). The deck's own rerun of a bare
        ``pytest`` goes through ``uv run`` in its fresh checkout, so that form counts too."""
        from .jobs import _fresh_checkout_command

        named = self.light_command(repository)
        fresh = tuple(_fresh_checkout_command(list(named)) or named)
        return tuple(dict.fromkeys((named, fresh, LIGHT_SCRIPT)))

    def light(self, repository: str) -> tuple[str, int, str] | None:
        """``(guarded path, limit, checkout)`` where lighter review is on, else ``None``."""
        wanted = repository.lower()
        for repo, path, limit, checkout in self.light_review:
            if repo == wanted:
                return path, limit, checkout
        return None

    def merges_itself(self, pulls: Iterable[str]) -> bool:
        """Do these pull requests (``owner/repo#n``) merge with nobody pressing Merge (#4172)?

        Yes on a project that merges on its own; otherwise only when there is at least one and
        every one is in a repository that does. A press is per Work, so one pull request that
        needs it holds the Work's others too.
        """
        if self.auto_release:
            return True
        repositories = {str(pull).partition("#")[0].lower() for pull in pulls}
        return bool(repositories) and repositories <= self.auto_release_repos

    def for_pulls(self, pulls: Iterable[str]) -> Policy:
        """This policy with ``auto_release`` as it holds for these pull requests (#4172)."""
        merges = self.merges_itself(pulls)
        return self if merges == self.auto_release else replace(self, auto_release=merges)


def release_policies(root: str | Path) -> dict[str, object]:
    """Each project repository's merge policy, by lowercased ``owner/repo`` (#2895).

    What the deck's merge release read in place of the engine's loaded
    manifest: ``auto_release`` (the project's, and each repository's own, #4172), the merge
    method, and which of the project's repositories are proven by their review alone or by
    their GitHub checks. Manifest-only, as
    ``work_repositories`` is; a repository two projects declare takes the
    first one's policy. Its test rule is the first one's too, unless the projects declare it
    differently (#5258 review): then no reader may pick the weaker one, so it reads as proven
    by a verification job alone, with green checks required where any project proves it by
    CI or requires them.
    """

    base_root = Path(root).expanduser() / "instances"
    found: dict[str, object] = {}
    rules: dict[str, set[tuple]] = {}
    declared: dict[int, set[str]] = {}  # each manifest policy's own repositories
    levels: dict[str, set[str]] = {}  # each repository's review levels (#5344)
    for instance in _instance_names(root):
        facts = _manifest(base_root / instance / "poller.toml")
        if not (facts.readable and facts.org):
            continue
        policy = Policy(
            auto_release=facts.releases_itself,
            merge_method=facts.merge_method,
            review_only=frozenset(
                _qualified(facts.org, repo).lower() for repo in facts.review_only_repos
            ),
            github_checks=frozenset(_qualified(facts.org, repo).lower() for repo in facts.ci_repos),
            checks_required=frozenset(
                _qualified(facts.org, repo).lower() for repo in facts.checks_required_repos
            ),
            authorization=facts.authorization,
            spec_only_label=facts.spec_only_label,
            deploys=frozenset(_qualified(facts.org, repo).lower() for repo in facts.deploy_repos),
            deploy_names=tuple(
                (_qualified(facts.org, repo).lower(), name) for repo, name in facts.deploy_names
            ),
            staging=facts.staging,
            staging_repos=frozenset(
                _qualified(facts.org, repo).lower() for repo in facts.staging_repos
            ),
            testing_marker=facts.testing_marker,
            auto_release_repos=frozenset(
                _qualified(facts.org, repo).lower() for repo in facts.releasing_repos
            ),
            tests_checked=frozenset(
                _qualified(facts.org, repo).lower() for repo in facts.tests_checked_repos
            ),
            published_labels=tuple(
                (_qualified(facts.org, repo).lower(), label)
                for repo, label in facts.published_labels
            ),
            light_review=tuple(
                (
                    _qualified(facts.org, repo).lower(),
                    path,
                    limit,
                    _overlay_checkouts(base_root / instance).get(repo.lower(), ""),
                )
                for repo, path, limit in facts.light_review_repos
            ),
            test_commands=tuple(
                (_qualified(facts.org, repo).lower(), command)
                for repo, command in facts.test_command_repos
            ),
            review_strictness=facts.review_strictness,
        )
        for repo in facts.repos:
            name = _qualified(facts.org, repo).lower()
            found.setdefault(name, policy)
            declared.setdefault(id(policy), set()).add(name)
            levels.setdefault(name, set()).add(policy.review_strictness)
            rules.setdefault(name, set()).add(
                (
                    name in policy.review_only,
                    name in policy.github_checks,
                    name in policy.checks_required,
                    tuple(entry[1:3] for entry in policy.light_review if entry[0] == name),
                    policy.test_command(name),
                )
            )
    return _strictest_shared(_uncontested(found, rules, declared), levels)


def _strictest_shared(policies: dict, levels: dict[str, set[str]]) -> dict:
    """A repository two projects review at different levels takes the stricter (#5344), as
    two ``review:`` labels do; its declaring projects' other repositories keep their own."""
    from dataclasses import replace

    from .review_text import REVIEW_STRICTNESS

    for name, seen in levels.items():
        if len(seen) > 1 and name in policies:
            level = next(level for level in REVIEW_STRICTNESS if level in seen)
            policies[name] = replace(policies[name], review_strictness=level)
    return policies


def _uncontested(found: dict, rules: dict, declared: dict) -> dict:
    """``found`` with each contested repository's rules dropped from every policy."""
    from dataclasses import replace

    contested = frozenset(name for name, seen in rules.items() if len(seen) > 1)
    if not contested:
        return found
    required = frozenset(
        name for name in contested if any(rule[1] or rule[2] for rule in rules[name])
    )
    strict: dict[int, object] = {}
    return {
        name: strict.setdefault(
            id(policy),
            replace(
                policy,  # type: ignore[type-var]
                review_only=policy.review_only - contested,  # type: ignore[attr-defined]
                github_checks=policy.github_checks - contested,  # type: ignore[attr-defined]
                # Only its own: a start brief lists these, never another project's (#5258).
                checks_required=(policy.checks_required - contested)  # type: ignore[attr-defined]
                | (required & declared[id(policy)]),
                light_review=tuple(
                    entry
                    for entry in policy.light_review  # type: ignore[attr-defined]
                    if entry[0] not in contested
                ),
                test_commands=tuple(
                    entry
                    for entry in policy.test_commands  # type: ignore[attr-defined]
                    if entry[0] not in contested
                ),
            ),
        )
        for name, policy in found.items()
    }


class _StateUnreadable(Exception):
    """Neither the state file nor its backup parsed — same scope as a failed read."""


def read_board(root: str | Path) -> BoardView:
    """Every installed instance's declared issue repositories.

    Reads only the durable artifacts the engine publishes — the manifest and the
    state file — so this costs no GitHub quota and works between wakes.

    Reused while those files are untouched — see ``_durable_memo``. Everything a
    ``BoardView`` carries is a frozen dataclass derived from their bytes: the
    load stamps timestamps on records it rescues from the ledger, but no board
    field is one of them, so an identical fingerprint means an identical view.
    """
    return _durable_memo("board", root, _read_board)


def _read_board(root: str | Path) -> BoardView:
    """Assemble the board from each instance's own read, in instance order.

    Each instance is decoded again only when its own files moved (#2841). The instances
    republish on their own wakes, so with a fingerprint over all of them together one or
    another had always just written, and the whole board — about twenty megabytes of JSON
    across eleven instances — was decoded again every few seconds on the chat page's path.
    """
    scopes: list[BoardScope] = []
    complete = True
    for instance in _instance_names(root):
        scope, readable = _read_board_instance_memo(root, instance)
        scopes.append(scope)
        complete = complete and readable
    return BoardView(scopes=tuple(scopes), complete=complete)


def _read_board_instance_memo(root: str | Path, instance: str) -> tuple[BoardScope, bool]:
    """``_read_board_instance``, reused while that instance's own files are untouched.

    The fingerprint is taken before the decode, as in ``_durable_memo``.
    """
    key = ("board-instance", str(Path(root).expanduser()), instance)
    signature = _instance_signature(root, instance)
    remembered = _DURABLE_MEMO.get(key)
    if remembered is not None and remembered[0] == signature:
        return remembered[1]  # type: ignore[return-value]
    value = _read_board_instance(root, instance)
    _DURABLE_MEMO[key] = (signature, value)
    return value


def _read_board_instance(root: str | Path, instance: str) -> tuple[BoardScope, bool]:
    """One instance's scope, and whether its manifest and state were readable."""
    base = Path(root).expanduser() / "instances" / instance
    facts = _manifest(base / "poller.toml")
    repositories = (
        tuple(f"{facts.org}/{repo}" if "/" not in repo else repo for repo in facts.issue_repos)
        if facts.org
        else ()
    )
    artifact_repositories = (
        tuple(_qualified(facts.org, repo) for repo in facts.artifact_repos) if facts.org else ()
    )
    borrowed_workspaces = (
        tuple(
            (_qualified(facts.org, repo), _qualified(facts.org, code))
            for repo, code in facts.borrowed
        )
        if facts.org
        else ()
    )
    if not facts.readable or not facts.org:
        scope = BoardScope(
            instance=instance,
            org=facts.org,
            boardless=facts.boardless,
            project_number=facts.project_number,
            ownership_label=facts.ownership_label,
            ownership_labels=facts.ownership_labels,
            spec_only_label=facts.spec_only_label,
            issue_repositories=repositories,
            readable=facts.readable,
        )
        return scope, False
    # `StateStore.read` falls back to a default when both the state file and
    # its backup are unreadable, which would present a corrupt or never-run
    # instance as a board with nothing on it. That is precisely the
    # "incomplete lookup read as absence" mistake, so the read has to say
    # whether it found anything. It now does (`last_load.found`); this used
    # to ask by decoding the same file a second time before reading it, on
    # top of the second decode inside the load itself (#1362).
    state_path = base / "state.json"
    store = StateStore(EnginePaths.from_base(state_path))
    try:
        store.read()
        if not store.last_load.found:
            raise _StateUnreadable(state_path)
    except Exception:
        scope = BoardScope(
            instance=instance,
            org=facts.org,
            boardless=facts.boardless,
            project_number=facts.project_number,
            ownership_label=facts.ownership_label,
            ownership_labels=facts.ownership_labels,
            spec_only_label=facts.spec_only_label,
            issue_repositories=repositories,
            state_readable=False,
        )
        return scope, False
    scope = BoardScope(
        instance=instance,
        org=facts.org,
        boardless=facts.boardless,
        project_number=facts.project_number,
        ownership_label=facts.ownership_label,
        ownership_labels=facts.ownership_labels,
        spec_only_label=facts.spec_only_label,
        issue_repositories=repositories,
        artifact_repositories=artifact_repositories,
        borrowed_workspaces=borrowed_workspaces,
        state_path=str(state_path),
    )
    return scope, True


# --- controls ---


def set_paused(root: str | Path, instance: str, paused: bool, *, by: str = "") -> None:
    """Pause or resume an instance by editing its state; the next wake honours it."""
    paths = EnginePaths.from_base(Path(root).expanduser() / "instances" / instance / "state.json")
    with StateStore(paths).transaction() as state:
        if paused:
            engine_health.set_paused(state, True, note=f"paused by {by or 'an operator'}")
        else:
            engine_health.set_paused(state, False)
