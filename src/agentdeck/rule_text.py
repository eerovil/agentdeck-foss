"""Named rules in a text: telling one text from another, and the marking around rules the
deck adds to a chat (#6674).

A start text is a list of ``[name] rule`` entries. What a chat lacks is told as such entries
too, inside a marking that starts a message or comes from Claude's own hook, so that pages can
leave it out and the chat's log shows what it was told. Nothing here holds a rule: the log
readers and the program that holds the chats load this file, and a changed rule must not
restart one or make the other read every log again.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

ALL = (
    "These are all your AgentDeck rules. They replace every earlier AgentDeck instruction in"
    " this chat, with or without a name. They do not replace the person's task or the"
    " repository's own guide."
)
CHANGED = (
    "Your AgentDeck rules have changed. Each rule below replaces the one with the same name in"
    " square brackets, or is new: follow it from now on. Your other AgentDeck rules still hold."
)
GONE = "These rules no longer hold: "
COPIED = (
    "This chat was copied from another chat. The session key, token, issue, branch, role and"
    " job named before this point belong to that other chat: never use or act on them as yours."
)

_OPEN = '<agentdeck-rules id="'
_START = "start "
_CLOSE = "</agentdeck-rules>"
_BLOCK = re.compile(rf'{_OPEN}([^"]*)">\n(.*?)\n{_CLOSE}\n*', re.DOTALL)
_PART = re.compile(r"^\(Part \d+ of (\d+)\.\)$", re.MULTILINE)
_NAME = r"\[((?:page )?[a-z0-9][a-z0-9-]*)\]"
_ENTRY = re.compile(rf"^{_NAME} ", re.MULTILINE)
#: What to look for in a log's bytes before reading a line.
MARK = _OPEN.encode().split(b" ")[0]


def entries(text: str) -> dict[str, str]:
    """The rules of a text by name; none for a text from before rules had names."""
    _before, *found = _ENTRY.split(text)
    return {name: rule.strip() for name, rule in zip(found[::2], found[1::2], strict=True)}


def starts_with_rule(text: str) -> bool:
    return _ENTRY.match(text) is not None


def lacking(held: Mapping[str, str], today: Mapping[str, str], most: int = 0) -> list[str]:
    """What a chat holding ``held`` must read to follow ``today``: nothing, or one text, or
    several of at most ``most`` characters that may arrive in any order."""
    gone = [name for name in held if name not in today]
    new = [f"[{name}] {rule}" for name, rule in today.items() if held.get(name) != rule]
    if not gone and not new:
        return []
    opening = CHANGED if held else ALL
    if gone:
        opening += f"\n{GONE}{', '.join(f'[{name}]' for name in gone)}"
    room = most - len(opening) - 40  # the line that counts the parts
    parts: list[list[str]] = [[]]
    size = 0
    for rule in new:
        if most and parts[-1] and size + len(rule) > room:
            parts.append([])
            size = 0
        parts[-1].append(rule)
        size += len(rule) + 1
    if len(parts) == 1:
        return ["\n".join([opening, *parts[0]])]
    return [
        "\n".join([opening, f"(Part {number} of {len(parts)}.)", *part])
        for number, part in enumerate(parts, 1)
    ]


def told(held: Mapping[str, str], bodies: Iterable[str]) -> dict[str, str]:
    """What a chat holds once it has read ``bodies``, the parts of one telling. One that
    lacks a part counts as not told, so it is told again."""
    bodies = list(bodies)
    if any(int(of) != len(bodies) for body in bodies for of in _PART.findall(body)[:1]):
        return dict(held)
    now = {} if any(body.startswith((ALL, f"{COPIED}\n{ALL}")) for body in bodies) else dict(held)
    for body in bodies:
        head = _ENTRY.split(body, maxsplit=1)[0]
        for line in head.split("\n"):
            if line.startswith(GONE):
                for name in re.findall(_NAME, line):
                    now.pop(name, None)
    for body in bodies:
        now.update(entries(body))
    return now


def marked(telling: str, body: str) -> str:
    """``body`` as it stands in front of a message; ``telling`` names it in the chat's log."""
    return f'{_OPEN}{telling}">\n{body}\n{_CLOSE}\n\n'


def start_block(role: str, text: str, *, copied: bool = False) -> str:
    """A Codex chat's start text: marked, so that its log shows where it begins and for which
    role, also after a compaction. A copied chat's says that it is another chat now."""
    body = f"{COPIED}\n{ALL}\n{text}" if copied else text
    return marked(f"{_START}{role}", body).strip()


def started_as(telling: str) -> str | None:
    """The role in the name of a ``start_block``; None for any other telling."""
    return telling.removeprefix(_START) if telling.startswith(_START) else None


def split_rules(message: str) -> tuple[list[tuple[str, str]], str]:
    """The tellings at the start of ``message``, by name, and the message without them."""
    found = []
    while block := _BLOCK.match(message):
        found.append((block[1], block[2]))
        message = message[block.end() :]
    return found, message


def without_rules(message: str) -> str:
    """The person's own words. Of a preview cut off inside the rules nothing is left."""
    if not message.startswith(_OPEN):
        return message
    left = split_rules(message)[1]
    return "" if left.startswith(_OPEN) else left
