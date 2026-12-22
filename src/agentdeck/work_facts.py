"""One Work's facts: its source, its outputs, their heads and states, and their review (#2229).

Every Work surface — the front page, the Work page and whatever comes after them — reads a
Work through ``WorkFacts``, built once per pass by ``work_facts`` from local reads only: the
issue's cached record, the cached pull request rows, the cached open pull request list and the
pull requests the Work's chats registered. No
GitHub call is made here, and nothing is stored: it is a read of facts the deck already has,
not a lifecycle of its own.

Which pull requests are the Work's outputs is decided here and nowhere else, by the discovery
the deck can make without asking GitHub, in a fixed order; each output records how it was
found (``OutputFact.found_by``).

Each output also carries its size and target branch from the same cached row (#2236):
``gh pr view`` stores the per-file ``files`` list beside the changed-file count, so
``diffstat`` sums a Work's outputs without a GitHub call; only the open ones count, so a merged
one never inflates what is left to review (#4010), and a Work with none open has no size
(#4195). The size
counts source files only (#2331): tests, docs and non-code files
(``worktree_diff.classify_path``) are left out, the way the chat's diff pane groups them away.
The same list's ``changeType`` splits that size into lines in new files and lines in edited
ones (#3617): a large diff of new files is usually fine to review, so the front page's icon is
graded by the edited lines alone.

An output whose auto-merge waits on a required check that never reported carries those
checks' names (#2275), from the row ``merge_checks`` caches for armed pull requests only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .issue_context import issue_number_from_branch
from .merge_checks import armed, head_committed_at, merge_answer, never_ran
from .work import WorkRef
from .work_date import WorkDate
from .worktree_diff import KIND_SOURCE, classify_path

# How an output was found (``OutputFact.found_by``), strongest first.
FOUND_BY_CLOSING = "closing_reference"  # GitHub's ``closingIssuesReferences``, any repository
# An open pull request in the cached list that names no issue it closes.
FOUND_BY_BRANCH = "branch"
# An open or merged pull request a Work's chat registered (#2228, #2286): a pull request that
# only says "Part of" never links its issue, so the chat's registration is the only link.
FOUND_BY_CHAT = "chat_registration"
# A pull request only the Work Controller links to the Work (#5826).
FOUND_BY_CONTROLLER = "controller_link"

MERGED = "merged"
CLOSED = "closed"
_SETTLED = frozenset({MERGED, CLOSED})


def pull_identity(url: str) -> tuple[str, int] | None:
    """``(owner/repo, number)`` of a pull request URL, or None for anything else."""
    parts = url.rstrip("/").split("/")
    if len(parts) >= 4 and parts[-2] == "pull" and parts[-1].isdigit():
        return f"{parts[-4]}/{parts[-3]}", int(parts[-1])
    return None


def pull_state(record: Mapping[str, Any] | None) -> str:
    """``open``, ``merged`` or ``closed`` from a cached pull request row, or "" unknown.

    The row is ``git_context``'s (``gh pr view``: ``OPEN``/``MERGED``/``CLOSED``) or the
    webhook write-through's (``open``/``closed`` plus ``mergedAt``); both spellings count.
    """
    if not isinstance(record, Mapping):
        return ""
    state = str(record.get("state") or "").lower()
    if record.get("mergedAt") or state == MERGED:
        return MERGED
    return state if state in {"open", CLOSED} else ""


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def page_text(body: object) -> str:
    """An issue's or pull request's body as the Work page shows it (#4101, #4137): without its
    HTML comments, hidden markers the page's markdown pass would print, and without GitHub's
    line ends."""
    return _HTML_COMMENT_RE.sub("", str(body or "").replace("\r\n", "\n")).strip()


@dataclass(frozen=True)
class OutputFact:
    """One pull request the Work produced, with its current head and state.

    ``state`` and ``head`` are the cached row's ("" when the deck never resolved it: unknown,
    never a guess), and so is ``draft``.
    """

    url: str
    repository: str
    number: int
    found_by: str
    state: str = ""
    head: str = ""
    base: str = ""  # the branch it merges into, "" unknown
    head_branch: str = ""  # the branch it comes from, "" unknown
    # Its source files' size, from the cached row's ``files``; None when the row does not
    # carry a complete per-file list (#2236, #2331).
    additions: int | None = None
    deletions: int | None = None
    files: int | None = None
    # The lines and count of those source files GitHub marks ``ADDED``; None when the row
    # does not say for every one (#3617).
    new_lines: int | None = None
    new_files: int | None = None
    draft: bool = False
    # GitHub auto-merge is on for it, per the cached row (#2275).
    auto_merge: bool = False
    # Required checks its auto-merge has waited on too long with no report (#2275), sorted.
    never_ran: tuple[str, ...] = ()
    # GitHub's merge answer for exactly this head (``merge_checks``, #2332): ``mergeable``
    # (``MERGEABLE``/``CONFLICTING``/``UNKNOWN``) and ``merge_state`` (``CLEAN``, ``DIRTY``,
    # ``BEHIND``…), "" when the deck holds none for this head.
    mergeable: str = ""
    merge_state: str = ""
    # The cached row's per-file list is as complete as a re-read could make it — every file,
    # or cut at gh's limit — so a backfill has nothing more to fetch for it (#2331).
    file_list: bool = False
    # When its head commit was made, from the ``merge_checks`` row for exactly that head
    # (#3199); None when the deck holds no such row.
    head_at: datetime | None = None
    # Its own title and description as the Work page shows them (#4137), from the cached row;
    # "" when the row has none. They are read by nothing that decides a Work's status.
    title: str = ""
    body: str = ""
    # When it merged, from the cached row's ``mergedAt`` (#4585); None while open or unknown.
    merged_at: datetime | None = None

    @property
    def conflicting(self) -> bool:
        """GitHub says this head conflicts with its base: nothing can merge it as it is."""
        return self.mergeable == "CONFLICTING" or self.merge_state == "DIRTY"

    @property
    def label(self) -> str:
        return f"{self.repository}#{self.number}" if self.repository else self.url

    @property
    def settled(self) -> bool:
        return self.state in _SETTLED

    @property
    def is_open(self) -> bool:
        """Known to be open; an unresolved state ("") is not (#3187)."""
        return self.state == "open"


@dataclass(frozen=True)
class DiffStat:
    """``+additions/−deletions · N files`` over a Work's counted outputs' source files.

    ``new_lines``/``new_files`` are the part of it in files the pull requests add, None when
    any counted output's row does not say (#3617).
    """

    additions: int
    deletions: int
    files: int
    new_lines: int | None = None
    new_files: int | None = None

    @property
    def split(self) -> bool:
        """Whether the new/edited split is known for a change that touches source."""
        return self.files > 0 and self.new_lines is not None and self.new_files is not None

    @property
    def edited_lines(self) -> int:
        return self.additions + self.deletions - (self.new_lines or 0)

    @property
    def edited_files(self) -> int:
        return self.files - (self.new_files or 0)

    @property
    def mostly_new(self) -> bool:
        """At least three quarters of the changed lines are in new files: GitHub's [+].

        A change of no lines (a rename alone) adds nothing new, so it is [•]."""
        total = self.additions + self.deletions
        return total > 0 and 4 * (self.new_lines or 0) >= 3 * total

    @property
    def grade(self) -> str:
        """``good``, ``ok`` or ``bad`` to review, by the lines in edited files only (#3617).

        The owner set 200 and 600: at 50 and 200 half the live Works were red."""
        edited = self.edited_lines
        return "good" if edited <= 200 else "ok" if edited <= 600 else "bad"

    @property
    def split_label(self) -> str:
        def lines(count: int) -> str:
            return f"{count} {'line' if count == 1 else 'lines'}"

        def files(count: int, kind: str) -> str:
            return f"{count} {kind} {'file' if count == 1 else 'files'}"

        return (
            f"Diff: {lines(self.new_lines or 0)} in {files(self.new_files or 0, 'new')}, "
            f"{lines(self.edited_lines)} in {files(self.edited_files, 'edited')}"
        )


def _counted(outputs: Sequence[OutputFact]) -> list[OutputFact]:
    """The outputs a Work's size is about: the open ones only (#4010, #4195).

    A merged pull request is history: counting it would grade what is already in rather than
    what is left to review, so a Work whose changes are all merged has no size. A state not
    resolved yet is not open (#3187), so it is not counted either."""
    return [output for output in outputs if output.is_open]


def diffstat(outputs: Sequence[OutputFact]) -> DiffStat | None:
    """The size of the Work's counted outputs, summed; None when any of them is unknown.

    A partial sum would be a wrong number, so one output whose row lacks the fields hides
    the whole line until the bounded backfill re-reads it. No output, no line (#2236).
    """
    counted = _counted(outputs)
    if not counted:
        return None
    sizes = [
        (output.additions, output.deletions, output.files, output.new_lines, output.new_files)
        for output in counted
    ]
    if any(value is None for size in sizes for value in size[:3]):
        return None
    if any(value is None for size in sizes for value in size[3:]):
        # The size is known but not its split: a partial split would be a wrong one.
        sizes = [size[:3] for size in sizes]
    return DiffStat(*(sum(column) for column in zip(*sizes, strict=True)))


def merge_word(outputs: Sequence[OutputFact]) -> str:
    """``unmerged``, ``merged`` or "" for what a Work's row says about its changes (#4134).

    One open pull request is enough for ``unmerged``, whatever merged before it. ``merged``
    needs every one to be known as merged, so an unresolved state says nothing rather than
    a guess. A pull request closed without merging counts for neither, as in ``_counted``.
    """
    counted = [output for output in outputs if output.state != CLOSED]
    if any(output.is_open for output in counted):
        return "unmerged"
    return MERGED if counted and all(output.state == MERGED for output in counted) else ""


DEFAULT_TARGET = "master"


def target_branches(outputs: Sequence[OutputFact]) -> tuple[str, ...]:
    """The branches the counted outputs merge into, when one is not ``master``; else ()."""
    bases = dict.fromkeys(output.base for output in _counted(outputs) if output.base)
    return tuple(base for base in bases if base != DEFAULT_TARGET)


def _count(value: Any) -> int | None:
    """A non-negative count from a cached row, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


# ``gh pr view`` lists at most this many files (#2331).
GH_FILE_LIMIT = 100


def _complete_file_list(row: Mapping[str, Any]) -> bool:
    """Whether a re-read could not improve the row's file list: it lists every changed file,
    or ``gh`` cut it at its limit. A list that disagrees with ``changedFiles`` otherwise is
    stale and is read again (#2331)."""
    files = row.get("files")
    if not isinstance(files, list):
        return False
    return len(files) == _count(row.get("changedFiles")) or len(files) >= GH_FILE_LIMIT


def source_size(row: Mapping[str, Any]) -> tuple[int, int, int] | None:
    """``(additions, deletions, files)`` over a cached row's source files only (#2331).

    None unless ``files`` lists every changed file: ``gh pr view`` stops at 100, and a sum
    over part of the list would be a wrong number, so a longer pull request shows no size.
    """
    files = row.get("files")
    if not isinstance(files, list) or len(files) != _count(row.get("changedFiles")):
        return None
    additions = deletions = count = 0
    for item in files:
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
            return None
        added, removed = _count(item.get("additions")), _count(item.get("deletions"))
        if added is None or removed is None:
            return None
        if classify_path(item["path"]) == KIND_SOURCE:
            additions, deletions, count = additions + added, deletions + removed, count + 1
    return additions, deletions, count


def new_source_size(row: Mapping[str, Any]) -> tuple[int, int] | None:
    """``(lines, files)`` of the row's source files GitHub marks ``ADDED`` (#3617).

    None when ``source_size`` has no size, or any source file has no ``changeType``: a row
    stored before it was kept is not read again for this, the next re-read fills it in.
    """
    if source_size(row) is None:
        return None
    lines = count = 0
    for item in row["files"]:
        if classify_path(item["path"]) != KIND_SOURCE:
            continue
        kind = item.get("changeType")
        if not isinstance(kind, str):
            return None
        if kind == "ADDED":
            lines, count = lines + item["additions"] + item["deletions"], count + 1
    return lines, count


@dataclass(frozen=True)
class Registration:
    """A pull request one of the Work's chats registered, and whether that chat is in this
    Work alone: a chat working on several Works cannot say which of them it was for, unless
    its registration ``named`` this one (#4125)."""

    url: str
    exclusive: bool
    named: bool = False


@dataclass(frozen=True)
class WorkFacts:
    """What every Work surface reads about one Work, gathered once per pass."""

    ref: WorkRef | None = None
    record: Mapping[str, Any] | None = None  # the issue's cached record
    outputs: tuple[OutputFact, ...] = ()
    # The pull requests of the Work's earlier rounds (``work_rounds``, #4585): merged or
    # closed before its issue was reopened or a person followed up. ``outputs`` leaves them
    # out, so nothing that decides the Work's status, size or merge reads them; the page
    # lists them under "Earlier rounds".
    earlier_outputs: tuple[OutputFact, ...] = ()
    # When the current round started; None for a Work never reopened.
    round_started_at: datetime | None = None
    finished_at: datetime | None = None
    # The issue closed and no person has finished the Work since (#2510, ``awaiting_finish``).
    awaiting_finish: bool = False
    # A part merged into its epic's branch waits for the epic's release (``epic_waits``, #5269):
    # that branch, "" for none, and why Finish is not offered yet, "" when it may be.
    release_wait: str = ""
    finish_held: str = ""
    # A pull request its chats registered that is not known to have settled, and is not placed
    # in another Work (#4631): ``outputs`` leaves out one the deck has not read yet.
    unsettled_registered: bool = False
    # A person starred the Work (#3116): it goes ahead of unstarred Works in every line.
    starred: bool = False
    # Its date (``work_date``, #5766), while that is ahead: it does not wait for the person yet.
    date: WorkDate | None = None
    # Its open issue's live check asks a person to try it (``needs_person``, #5325), recorded
    # in this round: the front page builds it however long ago its chats moved, as Waiting
    # for a try until somebody tries it or the deck closes it (#5789).
    try_wait: bool = False
    # What its agent left for a person (#5039), as "2 steps, 1 question"; "" for none.
    for_person: str = ""
    for_person_count: int = 0
    # The box its own chat left open while it works (#6045): session key, question ids.
    working_box: tuple[str, tuple[str, ...]] | None = None
    # Its front-page emoji (#4969, ``work_emoji``), "" before one is given.
    emoji: str = ""
    # No agent works on it (``work_overview.unstarted_issues``, #3558): the ownership label
    # the Start agent action adds. "" for every other Work.
    start_label: str = ""
    # The branch staging copy that runs the head of every open pull request, so the change
    # can be tried there already (``staging_deploys.staging_copy``, #3180); None otherwise.
    staging: Any = None
    # The Work Controller's last decision (``work_controller.view``, #5826) for a Work of a
    # repository it runs; None for every other Work.
    controller: Any = None


def _stamp(value: Any) -> datetime | None:
    """An ISO timestamp as an aware datetime, or None for anything unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def work_finished_at(issue: Mapping[str, Any] | None) -> datetime | None:
    """When the Work finished, or None while it has not or the time is unknown (#2219).

    GitHub's own ``closed_at`` for the Work's issue, from the cached issue record. Never
    ``updatedAt``: a comment on an issue closed long ago moves that, and must not make the
    Work newly finished. A record cached before it carried ``closedAt`` has no finish time
    until it is next refreshed.
    """
    if not issue or issue.get("state") != "closed" or issue.get("is_pr"):
        return None
    return _stamp(issue.get("closedAt"))


# How far a deck-side Finish may trail GitHub's own close time and still count for that close:
# Close issue records the Finish right after GitHub answered, on this host's clock (#2510).
FINISH_SLACK = timedelta(minutes=1)


def awaiting_finish(
    finished_at: datetime | None,
    signed_off_at: datetime | None,
    cutoff: datetime | None,
) -> bool:
    """Whether a Work whose issue closed still waits for a person's Finish (#2510).

    The issue may close by itself — a merge, the poller's ``resolved`` — but the Work is over
    only when a person says so. ``finished_at`` is the issue's close (``work_finished_at``);
    ``signed_off_at`` is the last Finish pressed on this deck; ``cutoff`` is when this deck
    started asking. A close before the cutoff, or with no cutoff on record, counts as signed
    off, so nothing that finished before this existed comes back. A Finish counts only for the
    close it followed: an issue reopened and closed again waits for a new one.
    """
    if finished_at is None or cutoff is None or finished_at <= cutoff:
        return False
    return signed_off_at is None or signed_off_at < finished_at - FINISH_SLACK


def _issue_key(ref: WorkRef) -> str:
    return f"{ref.repository}#{ref.number}".lower()


def _home(url: str, homes: Mapping[str, str]) -> str:
    """The Work the release places this pull request in, as ``_issue_key``; "" for none."""
    where = pull_identity(url)
    return homes.get(f"{where[0]}#{where[1]}".lower(), "") if where is not None else ""


def _registered_output(
    ref: WorkRef, item: Registration, row: Mapping[str, Any] | None, home: str = ""
) -> bool:
    """Whether a pull request one of the Work's chats registered is one of its outputs.

    The release placing it here (``home``, from ``work_router.pulls_by_work``) settles it,
    whatever the branch says: a branch from August revived under a new issue named neither
    Work's number and repository, so the release waited for a Merge the page had no pull
    request to offer (#4125). An open one placed in another Work is that Work's alone, even
    when two chats each named their own: the page and the release must agree. Unplaced or
    merged, a registration naming this Work counts; a merged one waits for nothing, so the
    rules below keep it where it was.

    Only a merged or an open one: a pull request closed without merging is not an output, and
    one the deck never resolved has no state or branch to judge. One still open after its
    issue closed stays an output (#3187): another chat may close the issue while this Work's
    pull request still waits for its review or Merge, which #2228 hid. A branch naming an issue
    speaks for that number only, and for another repository's issue only when the chat that
    registered it is in this Work alone. A branch naming no issue — the review-chat repository's
    ``agentdeck-2272-reviewed-verdict`` — leaves the registration as the only link, which
    holds only for a chat in this Work alone (#2286).
    """
    where = pull_identity(item.url)
    if where is None or pull_state(row) not in {"open", MERGED}:
        return False
    if home == _issue_key(ref):
        return True
    if home and pull_state(row) == "open":
        return False
    if item.named:
        return True
    number = issue_number_from_branch(str((row or {}).get("headRefName") or ""))
    if number is None:
        return item.exclusive
    return number == ref.number and (item.exclusive or where[0].lower() == ref.repository.lower())


def _may_be_open(ref: WorkRef, row: Mapping[str, Any] | None, home: str) -> bool:
    """Whether a registered pull request may be open and this Work's (#4631).

    Not settled, or not read yet; not placed in another Work, nor on another issue's branch.
    """
    if pull_state(row) in _SETTLED or home not in ("", _issue_key(ref)):
        return False
    number = issue_number_from_branch(str((row or {}).get("headRefName") or ""))
    return number is None or number == ref.number


def _discover(
    ref: WorkRef | None,
    open_pulls: Sequence[Mapping[str, Any]],
    registered: Sequence[Registration],
    rows: Mapping[str, Mapping[str, Any]],
    homes: Mapping[str, str],
) -> list[tuple[str, str]]:
    """``(url, found_by)`` for every output, by the one precedence every surface shares.

    The cached open pull request list says which open ones close the issue, and the Work's
    chats' registrations add theirs. Both speak together (#2286): the open list is re-read
    on its own clock, so a pull request opened a minute ago is only a registration yet, and
    a Work with pull requests in two repositories would otherwise lose the ones the list
    does not join to its issue. A branch number says nothing about a pull request the release
    places in another Work (#4125); GitHub's own closing link still does.
    """
    if ref is None:
        return []
    key = _issue_key(ref)
    found: list[tuple[str, str]] = []
    for pull in open_pulls:
        url = str(pull.get("url") or "")
        if not url:
            continue
        closes = {str(item).lower() for item in pull.get("closes") or ()}
        if key in closes:
            found.append((url, FOUND_BY_CLOSING))
        elif not closes and _home(url, homes) in ("", key):
            # GitHub named the issues it closes, and this is not one: its branch says nothing.
            found.append((url, FOUND_BY_BRANCH))
    for item in registered:
        if _registered_output(ref, item, rows.get(item.url.lower()), _home(item.url, homes)):
            found.append((item.url, FOUND_BY_CHAT))
    return found


def discovery_urls(
    ref: WorkRef | None,
    open_pulls: Sequence[Mapping[str, Any]] = (),
    registered: Sequence[Registration] = (),
) -> tuple[str, ...]:
    """Every pull request whose cached row ``work_facts`` may read for this Work."""
    urls = [str(pull.get("url") or "") for pull in open_pulls]
    urls += [item.url for item in registered]
    return tuple(dict.fromkeys(url for url in urls if url))


def output_from_row(
    url: str, found_by: str, row: Mapping[str, Any], checks: Mapping[str, Mapping[str, Any]]
) -> OutputFact:
    """One pull request as the Work shows it, from its cached row (``{}`` when the deck never
    resolved it) and its ``merge_checks`` rows by lowercased URL."""
    where = pull_identity(url)
    state = pull_state(row)
    head = str(row.get("headRefOid") or "")
    mergeable, merge_state = (
        merge_answer(checks.get(url.lower()), head) if state not in _SETTLED else ("", "")
    )
    repository, number = where if where is not None else ("", 0)
    additions, deletions, files = source_size(row) or (None, None, None)
    new_lines, new_files = new_source_size(row) or (None, None)
    return OutputFact(
        url,
        repository,
        number,
        found_by,
        state,
        head,
        base=str(row.get("baseRefName") or ""),
        head_branch=str(row.get("headRefName") or ""),
        additions=additions,
        deletions=deletions,
        files=files,
        new_lines=new_lines,
        new_files=new_files,
        draft=bool(row.get("isDraft")),
        auto_merge=state not in _SETTLED and armed(row),
        never_ran=(never_ran(row, checks.get(url.lower())) if state not in _SETTLED else ()),
        mergeable=mergeable,
        merge_state=merge_state,
        file_list=_complete_file_list(row),
        head_at=(
            head_committed_at(checks.get(url.lower()), head) if state not in _SETTLED else None
        ),
        title=str(row.get("title") or ""),
        body=page_text(row.get("body")),
        merged_at=_stamp(row.get("mergedAt")) if state == MERGED else None,
    )


def work_facts(
    ref: WorkRef | None,
    *,
    record: Mapping[str, Any] | None = None,
    rows: Mapping[str, Mapping[str, Any]] | None = None,
    open_pulls: Sequence[Mapping[str, Any]] = (),
    registered: Sequence[Registration] = (),
    checks: Mapping[str, Mapping[str, Any]] | None = None,
    homes: Mapping[str, str] | None = None,
    round_: Any = None,
) -> WorkFacts:
    """One Work's facts. Pure: every input is a local read the caller made once per pass.

    ``rows`` is the cached row of each pull request by lowercased URL; ``open_pulls`` the
    cached open pull requests joined to this issue (``IssueBacklog.pulls_for_work``);
    ``registered`` the pull requests the Work's chats registered; and ``checks`` the cached
    ``merge_checks`` row of each armed or mergeable-candidate pull request, by lowercased URL;
    ``homes`` the Work the release places each pull request in, both as lowercased
    ``owner/repo#n``. ``round_`` is the Work's current round (``work_rounds``, #4585): its
    earlier pull requests go to ``earlier_outputs``.
    """
    rows = rows or {}
    checks = checks or {}
    finished_at = work_finished_at(record)
    seen: set[str] = set()
    outputs = []
    discovered = _discover(ref, open_pulls, registered, rows, homes or {})
    for url, found_by in discovered:
        if url.lower() in seen:
            continue
        seen.add(url.lower())
        outputs.append(output_from_row(url, found_by, rows.get(url.lower()) or {}, checks))
    earlier = frozenset(getattr(round_, "earlier", None) or ())
    return WorkFacts(
        ref=ref,
        record=record,
        outputs=tuple(output for output in outputs if round_key(output) not in earlier),
        earlier_outputs=tuple(output for output in outputs if round_key(output) in earlier),
        round_started_at=getattr(round_, "started_at", None),
        finished_at=finished_at,
        unsettled_registered=ref is not None
        and any(
            _may_be_open(ref, rows.get(item.url.lower()), _home(item.url, homes or {}))
            for item in registered
        ),
    )


def round_key(output: OutputFact) -> str:
    """How ``work_rounds`` names an output: lowercased ``owner/repo#n``."""
    return f"{output.repository}#{output.number}".lower()
