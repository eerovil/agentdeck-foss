"""``agentdeck core show``: how the runner and the messages stand."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..config import config_path, load_config
from ..saving import Saver
from . import records
from .ownership import ready


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agentdeck core", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show", help="how the messages stand, and when the runner last lived")
    parser.parse_args(argv)
    database = Path(load_config(config_path()).history.db_path).expanduser()
    ready(database)
    saver = Saver(database, records.FORMS)
    for state, count in saver.read("SELECT state, count(*) FROM core_sends GROUP BY state", ()):
        print(f"messages {state}: {count}")
    for account, alive_at, would_cut in saver.read(
        "SELECT account, alive_at, would_cut FROM core_joined", ()
    ):
        print(f"runner last alive for {account}: {alive_at:.0f};", end=" ")
        print(f"a restart of it would cut {would_cut} working chat(s)")
    return 0
