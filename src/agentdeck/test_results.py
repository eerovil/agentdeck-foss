"""Each test's result of a queued pytest run, from the file pytest itself wrote (#6859).

``pytest_plugins/agentdeck_results.py`` writes it beside the job's log. This reads it and says
whether it is ``whole``: only then does it decide a result. A missing, cut or half-written file
never does; the queue then reads the printed text, as it always did.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

RESULTS_ENV = "AGENTDECK_TEST_RESULTS"
#: Where a pod runner finds the plugin folder to copy in; a local run has it on PYTHONPATH.
PLUGINS_ENV = "AGENTDECK_TEST_RESULTS_PLUGINS"

_BAD = frozenset({"failed", "error"})
_RAN = _BAD | {"passed", "xfailed", "xpassed"}


def results_path_for_log(log_path: str | Path) -> Path:
    path = Path(log_path)
    return path.with_name(f"{path.stem}.results.jsonl")


@dataclass(frozen=True)
class Results:
    #: One pytest run, written to its end, that ended with the exit code the job did, and that
    #: code says its tests passed or failed (not a crash, a wrong option or a collection error).
    whole: bool = False
    #: The words of the command that named tests, as pytest read them.
    named: tuple[str, ...] = ()
    outcomes: dict[str, str] = field(default_factory=dict)

    def _with(self, wanted: frozenset[str] | set[str]) -> tuple[str, ...]:
        return tuple(sorted(test for test, how in self.outcomes.items() if how in wanted))

    @property
    def failures(self) -> tuple[str, ...]:
        return self._with(_BAD)

    @property
    def passed(self) -> tuple[str, ...]:
        return self._with({"passed"})

    @property
    def ran(self) -> tuple[str, ...]:
        return self._with(_RAN)


def read_results(path: str | Path, exit_code: int | None) -> Results:
    """What the file says of a job that ended with ``exit_code``; empty when there is none."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return Results()
    whole = text.endswith("\n")
    begins: list[dict] = []
    ends: list[dict] = []
    outcomes: dict[str, str] = {}
    written = 0
    open_tests: set[str] = set()
    last = ""
    for line in text.splitlines():
        try:
            record = json.loads(line)
            last = record["event"]
            if last == "begin":
                begins.append({"named": [str(word) for word in record["named"]]})
            elif last == "end":
                ends.append({"exit": int(record["exit"]), "tests": int(record["tests"])})
            elif last == "start":
                open_tests.add(str(record["test"]))
            elif last == "stop":
                test, outcome = str(record["test"]), str(record["outcome"])
                open_tests.discard(test)
                written += 1
                if outcomes.get(test) not in _BAD:  # one id twice: a failure stands
                    outcomes[test] = outcome
        except (ValueError, KeyError, TypeError):
            whole = False
    whole = (
        whole
        and len(begins) == len(ends) == 1
        and last == "end"
        and ends[0] == {"exit": exit_code, "tests": written}
        and not open_tests
        and "unknown" not in outcomes.values()
        and (exit_code == 0 or (exit_code == 1 and any(o in _BAD for o in outcomes.values())))
    )
    named = tuple(begins[0]["named"]) if len(begins) == 1 else ()
    return Results(whole=whole, named=named, outcomes=outcomes)
