"""Reads which tests failed or passed out of the text pytest printed (#1737).

A run's results file (``test_results``) is read first; this is for a run that left none.
Nothing here reads a file or runs a command: the queue reads the end of the log and passes
the text in.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

__all__ = [
    "MAX_FAILURES",
    "extract_failures",
    "extract_listed",
    "extract_passed",
    "reports_failures",
]

# Past this many distinct failures nobody is reading a list anyway, so the list is
# kept but marked incomplete, and nothing in such a run is forgiven.
MAX_FAILURES = 200

# pytest prints this immediately before the one list of failures that is complete by
# construction.  Seeing the header is how a bounded read of the end of a log proves it holds
# the whole list rather than the tail of one.
_SUMMARY_HEADER = "short test summary info"
_SUMMARY_LINE = re.compile(r"^(FAILED|ERROR|PASSED|SKIPPED|XFAIL|XPASS)\s+(.+)$")
# A parametrized id may hold spaces (``test_x[everything else]``), so an id with brackets runs to
# the first ``]`` that ends the line or precedes pytest's `` - `` reason separator; reading only
# up to the first space made the rerun collect nothing (#3865). The summary line alone cannot
# tell an id holding ``] - `` from its reason, so a recorded failed id settles that when given.
_SUMMARY_ID = re.compile(r"\S*?\[.*?\](?=\s+-\s|\s*$)|\S+")


def _summary_id(body: str, known: Sequence[str]) -> str:
    """The test id a summary line's text after ``FAILED``/``ERROR`` opens with."""
    recorded = [node for node in known if body == node or body.startswith(f"{node} - ")]
    if recorded:
        return max(recorded, key=len)
    match = _SUMMARY_ID.match(body)
    return match.group(0) if match else body


def extract_failures(
    text: str, *, succeeded: bool = False, known: Sequence[str] = ()
) -> tuple[tuple[str, ...], bool]:
    """The failing test ids in a run's output, and whether that list is provably complete.

    ``text`` is the end of a log, so a list is only complete when the summary header that
    opens it is inside the part that was read.  A command that is not pytest prints no such
    header and therefore never compares -- the honest answer for output nobody can parse.

    A script that runs pytest in several containers prints one summary per run, and every
    one of them is read (#4197): reading only the last missed two of three failing tests.
    When the read was cut short (``read_tail`` opens it with ``…``) and holds more than one
    summary, an earlier one may lie before the cut, so the list is not called complete.

    ``succeeded`` short-circuits all of that: it means the queue judged the run passed -- it
    exited zero *and* its log reports no failures (``reports_failures``; a piped pytest exits
    zero on failures, #4565) -- so it needs no failure list read.  Without this the feature has
    no clean-base case at all: pytest prints the summary section only when it has something to
    put in it, so an all-pass suite -- exactly the green baseline every card wants to compare
    against -- would be filed as an unreadable failure list and never recorded.

    ``known`` is the ids the run itself recorded as failing, where it kept a per-test record;
    each summary line reads as the longest of them it opens with, and as the pattern otherwise.
    """
    if succeeded:
        return (), True
    sections = _summary_sections(text)
    if not sections:
        return (), False
    seen: list[str] = []
    unique: set[str] = set()
    for section in sections:
        for word, body in section:
            if word not in {"FAILED", "ERROR"}:
                continue
            node = _summary_id(body, known)
            if node not in unique:
                unique.add(node)
                seen.append(node)
    if len(seen) > MAX_FAILURES:
        return tuple(sorted(seen[:MAX_FAILURES])), False
    complete = len(sections) == 1 or not text.startswith("…")
    return tuple(sorted(seen)), complete


# pytest's closing count, e.g. ``==== 75 passed, 2 errors in 12.30s ====`` or, under ``-q``,
# ``75 passed, 2 errors in 12.30s (0:00:12)``. pytest always ends it with the run's duration, so
# only a line made of nothing but counts and that duration reads as one: a test's own output such
# as ``3 failed`` or ``5 errors in parsing the file`` does not.
_COUNT = r"\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?|reruns?)"
_COUNT_LINE = re.compile(
    rf"^=*\s*{_COUNT}(?:,\s*{_COUNT})*\s+in\s+\d+(?:\.\d+)?s(?:\s+\(\d+:\d\d:\d\d\))?\s*=*$"
)
_BAD_COUNT = re.compile(r"\b(\d+) (?:failed|errors?)\b")
# A summary line names its test file (``FAILED tests/a.py::test_x - …``, ``ERROR tests/a.py -
# ImportError``); a live-log line such as ``ERROR    app.worker:worker.py:12 retrying`` does not.
# Read anywhere, not only under the header, so ``pytest | grep FAILED`` still counts.
_REPORTED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+\S+?\.py(?:::|\s|$)")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def reports_failures(text: str) -> bool:
    """Whether a log reports a failed or erroring test, whatever the command's exit code said.

    A command that pipes pytest (``pytest … | tail``) exits with the pipe's last command, so
    zero alone does not prove nothing failed (#4565). A summary line saying ``FAILED`` or
    ``ERROR`` about a test file, or pytest's closing count with a failure or error in it, does
    prove something did. An all-pass run prints neither. Colour codes are read past.
    """
    for raw in text.splitlines():
        line = _ANSI.sub("", raw).strip()
        if _REPORTED_LINE.match(line):
            return True
        if _COUNT_LINE.match(line) and any(int(n) > 0 for n in _BAD_COUNT.findall(line)):
            return True
    return False


def extract_passed(text: str) -> tuple[str, ...]:
    """The test ids a run's summary lists as ``PASSED``: only ``pytest -rA`` prints them.

    A rerun of failing tests is run with ``-rA`` so that a test counts as passed only when
    pytest says it ran and passed it. Exit 0 alone also covers a test that was skipped,
    deselected or never collected (#4197).
    """
    return extract_listed(text, {"PASSED"})


def extract_listed(text: str, words: frozenset[str] | set[str]) -> tuple[str, ...]:
    """The test ids a run's ``-rA`` summary lists under any of ``words`` (``PASSED``,
    ``XPASS``...). A ``SKIPPED`` line names a file and line, not a test, so it lists none."""
    passed: list[str] = []
    for section in _summary_sections(text):
        for word, body in section:
            if word in words:
                node = _SUMMARY_ID.match(body)
                if node is not None and node.group(0) not in passed:
                    passed.append(node.group(0))
    return tuple(sorted(passed))


def _summary_sections(text: str) -> list[list[tuple[str, str]]]:
    """Each short test summary in ``text``: its lines as (outcome word, rest of the line).

    A section runs to the next header, skipping lines that are not per-test summary lines, as
    the one summary always was read: dropping a failure line would forgive a broken commit,
    while a stray line read as one only keeps a run red.
    """
    sections: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] | None = None
    for line in text.splitlines():
        if _SUMMARY_HEADER in line:
            current = []
            sections.append(current)
            continue
        if current is None:
            continue
        match = _SUMMARY_LINE.match(line.strip())
        if match is not None:
            current.append((match.group(1), match.group(2).strip()))
    return sections
