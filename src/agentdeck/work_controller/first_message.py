"""Who writes a Work's first message (#6675).

The program that holds the chats counts this package among its files, and a changed rule must
not restart it. So nothing here imports the rule folder: the web program and the services
process, which send the message, put its writer in when they start.
"""

from __future__ import annotations

from collections.abc import Callable

_writer: Callable[..., str] | None = None


def use(writer: Callable[..., str] | None) -> None:
    global _writer
    _writer = writer


def first_message(issue, repo, into=None, *, branch: str = "", asked: str = "") -> str:
    """The message by the writer put in, or in the older wording where there is none."""
    from .controller import agent_brief

    return (_writer or agent_brief)(issue, repo, into, branch=branch, asked=asked)
