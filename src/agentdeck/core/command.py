"""``agentdeck core``: look at the core, take over today's chats, and choose which core runs."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..config import config_path, load_config
from ..saving import Saver
from . import importing, records
from .ownership import AgentsLock, Taken, saved_mode


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agentdeck core", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show", help="which core is chosen, and how the messages stand")
    commands.add_parser("import", help="only list what an import would take over; saves nothing")
    use = commands.add_parser("use", help="choose the core; stop both of them first")
    use.add_argument("core", choices=(records.OLD, records.NEW))
    args = parser.parse_args(argv)
    config = load_config(config_path())
    database = Path(config.history.db_path).expanduser()
    if args.command == "show":
        return _show(database)
    if args.command == "import":
        return _report(importing.gather(config))
    lock = AgentsLock(database)
    try:
        lock.take(wait=False)
    except Taken:
        print("A core is running and owns the agents. Stop it first; nothing was changed.")
        return 1
    try:
        saver = Saver(database, records.FORMS)
        chosen = records.mode(saver)
        if args.core == chosen:
            print(f"The {chosen} core is chosen already.")
            return 0
        if args.core == records.NEW:
            found = importing.gather(config)
            if _report(found):
                print("Settle these first; nothing was changed.")
                return 1
            saver.save(importing.chosen(found))
        else:
            records.settle_overdue(saver)
            step, told = importing.handed_back(saver)
            saver.save(step)
            print("\n".join(told) or "No message waited.")
        print(f"The {args.core} core is chosen. Start it now.")
        return 0
    finally:
        lock.release()


def _show(database: Path) -> int:
    print(f"chosen: the {saved_mode(database)} core")
    if saved_mode(database) == records.OLD:
        return 0
    saver = Saver(database, records.FORMS)
    for state, count in saver.read("SELECT state, count(*) FROM core_sends GROUP BY state", ()):
        print(f"messages {state}: {count}")
    for account, alive_at, would_cut in saver.read(
        "SELECT account, alive_at, would_cut FROM core_joined", ()
    ):
        print(f"runner last alive for {account}: {alive_at:.0f};", end=" ")
        print(f"a restart of it would cut {would_cut} working chat(s)")
    return 0


def _report(found: importing.Found) -> int:
    print(f"{len(found.chats)} chats and {len(found.sends)} messages to take over")
    for what, count in found.left_out.items():
        print(f"left out: {count} {what}")
    for item in found.unplaced:
        print(f"no place, stays in today's records: {item}")
    for item in found.unreadable:
        print(item)
    return 1 if found.unreadable else 0
