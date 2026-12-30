"""Read one account in a program of its own and save how far it came: ``Reading.read_apart``."""

import signal
import sys
from datetime import timedelta
from pathlib import Path

from . import CLAUDE, CODEX, Reading

name, folder, keep, recent, newest = sys.argv[1:]
reading = Reading(
    {program.name: program for program in (CLAUDE, CODEX)}[name],
    Path(folder),
    Path(keep),
    recent=timedelta(seconds=float(recent)),
    newest=int(newest),
)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
try:
    reading.look()
finally:
    reading.save()  # also when told to stop: the next one goes on from there
