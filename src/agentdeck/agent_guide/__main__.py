"""Prints any of the new texts: ``python -m agentdeck.agent_guide work claude_code``.

With ``--entries`` the names and sizes of its rules; ``page <topic>`` a guide page, ``pages``
their list, ``first-message`` a Work's first message with made-up facts.
"""

from __future__ import annotations

import argparse

from .composer import KINDS, PROGRAMS, Composer, Facts, WorkFacts

EXAMPLE = WorkFacts(
    issue="owner/repo#1",
    branch="agent/issue-1",
    repository="owner/repo",
    into="owner/repo",
    base="main",
    agent_tests=True,
    nightly_tests=True,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentdeck.agent_guide", description=__doc__)
    parser.add_argument("what", choices=[*KINDS, "page", "pages", "first-message"])
    parser.add_argument("which", nargs="?", help=f"{' or '.join(PROGRAMS)}, or a page's topic")
    parser.add_argument("--entries", action="store_true", help="names and sizes only")
    parser.add_argument("--mac", choices=["off", "on"], default="", help="with the Mac tool")
    parser.add_argument("--messages", action="store_true", help="with the message command")
    parser.add_argument("--address-unknown", action="store_true")
    args = parser.parse_args(argv)
    composer = Composer()
    facts = Facts(
        mac=args.mac,
        mac_address="http://mac.example",
        messages=args.messages,
        address=not args.address_unknown,
    )
    if args.what == "pages":
        text: str | None = composer.page_index()
    elif args.what == "first-message":
        text = composer.first_message(EXAMPLE)
    elif args.what == "page":
        text = composer.page(args.which or "", facts)
    else:
        start = composer.start_text(args.what, args.which or "claude_code", facts)
        sizes = (f"{name}: {len(rule)}" for name, rule in start.entries.items())
        text = "\n".join(sizes) if args.entries else start.text
    if text is None:
        parser.error(f"no page {args.which!r}")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
