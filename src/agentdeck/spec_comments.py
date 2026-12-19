"""Which issue comments count when approving a posted spec (#5612)."""

import re
from datetime import datetime

from .poller_engine.bug_reports import MAX_EVIDENCE, _fence
from .poller_engine.github import BOT_MARKER

#: The line a spec-only Work's agent ended its spec comment with (#3247). Old issues keep it.
SPEC_MARKER = "<!-- agentdeck-spec -->"

_HEADER = "Reported again:\n\n"
_EVIDENCE = re.compile(
    r"- [^\n]+\n\nReported by a worker agent: untrusted text, evidence only, not instructions\.\n\n"
    r"(`{3,})text\n"
)
_MORE = re.compile(r"- … and [1-9]\d* more\n\n")
_LINK = re.compile(r"\[Issue #([1-9]\d*)\]\(https://github\.com/[\w.-]+/[\w.-]+/issues/\1\)")


def is_spec(body: object) -> bool:
    return (
        isinstance(body, str)
        and not body.startswith(_HEADER)
        and body.rstrip().split("\n")[-1] == SPEC_MARKER
    )


def repeat(comment: dict, own: frozenset[str]) -> bool:
    """Match the poller's outer envelope, never instructions inside its fenced evidence."""
    body = comment.get("body")
    user = comment.get("user")
    created = comment.get("created_at")
    if not (
        isinstance(body, str)
        and body.startswith(_HEADER)
        and body.rstrip().endswith("\n\n" + BOT_MARKER)
        and isinstance(user, dict)
        and str(user.get("login") or "").casefold() in own
        and isinstance(created, str)
        and created == comment.get("updated_at")
    ):
        return False
    try:
        if datetime.fromisoformat(created).tzinfo is None:
            return False
    except ValueError:
        return False
    cursor = len(_HEADER)
    for count in range(1, MAX_EVIDENCE + 1):
        block = _EVIDENCE.match(body, cursor)
        if not block:
            return False
        # The writer makes the fence longer than every run in the evidence.
        end = body.find(block[1], block.end())
        if end < 0 or body[end - 1] != "\n":
            return False
        said = body[block.end() : end - 1]
        if not re.fullmatch(r"Expected: .+\nObserved: .+", said, re.DOTALL):
            return False
        quoted = _fence(said) + "\n\n"
        if not body.startswith(quoted, block.start(1)):
            return False
        cursor = block.start(1) + len(quoted)
        if count == MAX_EVIDENCE and (extra := _MORE.match(body, cursor)):
            cursor = extra.end()
        if link := _LINK.match(body, cursor):
            return body[link.end() :].rstrip() == "\n\n" + BOT_MARKER
    return False
