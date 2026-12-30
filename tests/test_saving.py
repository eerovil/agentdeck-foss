"""One place saves records and announces changes (#6691); names follow Acceptance v1 there."""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agentdeck import saving
from agentdeck.saving import (
    ANY_NUMBER,
    AT_LEAST_ONE,
    AlreadySaved,
    FormChange,
    Moved,
    NotKnown,
    NotMatched,
    NotSaved,
    Saver,
    Statement,
    Step,
    announced,
    bell_path,
    rings,
)

BOXES = FormChange(
    "boxes",
    (
        "CREATE TABLE boxes (id INTEGER PRIMARY KEY, shelf TEXT, label TEXT UNIQUE, colour TEXT,"
        " seen_at REAL)",
        *announced("boxes", "shelf", "shelf", ("label", "colour")),
    ),
)
ADD = "INSERT INTO boxes (shelf, label) VALUES (?, ?)"


def add(shelf: str, label: str, rows: int | None = 1) -> Statement:
    return Statement(ADD, (shelf, label), rows)


def one(sql: str, *values, rows: int | None = 1) -> Step:
    return Step((Statement(sql, values, rows),))


@pytest.fixture
def path(tmp_path):
    return tmp_path / "deck.db"


@pytest.fixture
def saver(path):
    opened = Saver(path, [BOXES], lock_wait_s=0.05)
    yield opened
    opened.close()


def labels(path: Path) -> list[str]:
    with sqlite3.connect(path) as conn:
        return [row[0] for row in conn.execute("SELECT label FROM boxes ORDER BY id")]


def moved(saver: Saver, since: int = 0) -> list[str]:
    return [row.key for row in saver.moved_since(since, ["shelf"])[0]]


def test_a1_a_step_is_saved_whole_and_tells_the_row_counts(saver, path):
    clear = Statement("DELETE FROM boxes WHERE shelf = ?", ("none",), ANY_NUMBER)
    paint = Statement("UPDATE boxes SET colour = 'red' WHERE shelf = 'a'", (), 2)
    assert saver.save(Step((add("a", "x"), add("a", "y"), paint, clear))) == (1, 1, 2, 0)
    assert labels(path) == ["x", "y"]
    clear = replace(clear, rows=AT_LEAST_ONE)
    with pytest.raises(NotMatched, match="at least one"):
        saver.save(Step((add("a", "z"), clear)))
    assert saver.save(Step((replace(clear, values=("a",)),))) == (2,)


def test_a2_one_wrong_count_saves_nothing_and_rings_nothing(saver, path, monkeypatch):
    monkeypatch.setattr(saving, "_ring", lambda _: pytest.fail("rang"))
    with pytest.raises(NotMatched) as error:
        saver.save(Step((add("a", "x"), Statement("DELETE FROM boxes WHERE id = 9", (), 1))))
    assert (error.value.index, error.value.expected, error.value.found) == (1, 1, 0)
    assert labels(path) == []
    assert saver.moved_since(0, ["shelf"]) == ([], 0)


def test_a3_an_error_or_a_busy_database_saves_nothing_and_the_next_save_works(saver, path):
    # OR ROLLBACK makes SQLite itself end the transaction, the odd one of the errors.
    clash = Statement("INSERT OR ROLLBACK INTO boxes (label) VALUES ('x')", (), 1)
    for bad in (clash, Statement("DELETE FROM boxes; COMMIT", (), 0), add("a", "\ud800")):
        with pytest.raises(NotSaved):
            saver.save(Step((add("a", "x"), bad)))
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(NotSaved, match="locked"):
        saver.save(Step((add("a", "x"),)))
    assert moved(saver) == []  # reading does not wait for the writer
    other.close()
    saver.save(Step((add("a", "z"),)))
    assert labels(path) == ["z"]


@pytest.mark.parametrize("sql", ["COMMIT", "PRAGMA synchronous = OFF", "SELECT 1", "DROP TABLE x"])
def test_a3_a_step_holds_only_changes_to_rows(sql):
    with pytest.raises(ValueError):
        Statement(sql, (), ANY_NUMBER)


def test_a4_a_failed_commit_is_not_known_and_the_next_save_works(path):
    form = FormChange(
        "pair",
        (
            "CREATE TABLE a (id INTEGER PRIMARY KEY)",
            "CREATE TABLE b (a INTEGER REFERENCES a DEFERRABLE INITIALLY DEFERRED)",
        ),
    )
    saver = Saver(path, [form])
    saver._writer.execute("PRAGMA foreign_keys = ON")  # makes the COMMIT itself fail
    with pytest.raises(NotKnown):
        saver.save(one("INSERT INTO b VALUES (7)"))
    assert saver.save(one("INSERT INTO a VALUES (1)")) == (1,)
    saver.close()


def test_a5_a_step_id_is_saved_once_with_its_step(saver, path):
    with pytest.raises(NotMatched):
        saver.save(Step((add("a", "x", rows=2),), id="s1"))
    assert not saver.was_saved("s1")
    saver.save(Step((add("a", "x"),), id="s1"))
    assert saver.was_saved("s1")
    with pytest.raises(AlreadySaved):
        saver.save(Step((add("a", "y"),), id="s1"))
    assert labels(path) == ["x"]


def test_a6_only_a_durable_step_syncs_its_commit(saver):
    # SQLite's own answer during the step: 2 is FULL, which syncs each commit, 1 is NORMAL.
    level = "INSERT INTO boxes (shelf, label) SELECT 'a', ? || synchronous FROM pragma_synchronous"
    for number, durable in enumerate((True, False, True)):
        saver.save(Step((Statement(level, (f"{number}:",), 1),), durable=durable))
    assert labels(saver._path) == ["0:2", "1:1", "2:2"]


def test_a7_what_counts_as_moved(saver):
    saver.save(Step((add("a", "x"),)))

    def moves(sql: str, rows: int = 1) -> list[str]:
        since = saver.moved_since(0, [])[1]
        saver.save(one(sql, rows=rows))
        return sorted(moved(saver, since))

    assert moves("UPDATE boxes SET colour = 'red'") == ["a"]
    assert moves("UPDATE boxes SET colour = 'red'") == []
    assert moves("UPDATE boxes SET colour = NULL") == ["a"]
    assert moves("UPDATE boxes SET colour = NULL") == []
    assert moves("UPDATE boxes SET seen_at = 5") == []
    assert moves("UPDATE boxes SET shelf = 'b'") == ["a", "b"]
    assert moves("INSERT OR IGNORE INTO boxes (shelf, label) VALUES ('b', 'y')") == ["b"]
    assert moves("INSERT OR IGNORE INTO boxes (shelf, label) VALUES ('c', 'y')", rows=0) == []
    # Takes the label from the row on shelf b, which goes away.
    assert moves("INSERT OR REPLACE INTO boxes (shelf, label) VALUES ('c', 'y')") == ["b", "c"]
    assert moves("DELETE FROM boxes WHERE shelf = 'c'") == ["c"]
    with pytest.raises(NotSaved, match="no key"):
        moves("INSERT OR IGNORE INTO boxes (label) VALUES ('keyless')")


def test_a8_reading_since_a_number(saver, path):
    saver.save(Step((add("a", "x"), add("b", "y"))))
    assert saver.moved_since(0, ["shelf"]) == ([Moved("shelf", "a", 1), Moved("shelf", "b", 2)], 2)
    assert saver.moved_since(1, ["shelf"]) == ([Moved("shelf", "b", 2)], 2)
    assert saver.moved_since(2, ["shelf"]) == ([], 2)
    assert saver.moved_since(0, ["other"]) == ([], 2)
    saver.save(Step((add("a", "z"),)))
    assert saver.moved_since(0, ["shelf"])[0] == [Moved("shelf", "b", 2), Moved("shelf", "a", 3)]
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM moved_count")
    with pytest.raises(sqlite3.Error):
        saver.moved_since(0, ["shelf"])
    # Nor may a save go unannounced, or a new start count from zero again.
    Saver(path, [BOXES]).close()
    with pytest.raises(NotSaved):
        saver.save(Step((add("a", "w"),)))


async def test_a9_a_listener_misses_no_change(saver, path):
    async def turn(listener, wait: float = 5.0) -> None:
        await asyncio.wait_for(anext(listener), wait)

    neighbour = await asyncio.to_thread(Saver, path.with_name("deck-staging.db"), [BOXES])
    listener = rings(path)
    await turn(listener)
    # Saved during the listener's turn, before it waits again.
    await asyncio.to_thread(saver.save, Step((add("a", "x"),)))
    await turn(listener)
    assert moved(saver) == ["a"]
    # Neither another database in the folder nor a sign of life rings; a program's start does.
    await asyncio.to_thread(neighbour.save, Step((add("a", "x"),)))
    await asyncio.to_thread(saver.save, one("UPDATE boxes SET seen_at = 5"))
    waiting = asyncio.create_task(anext(listener))
    done, _ = await asyncio.wait([waiting], timeout=0.1)
    assert not done
    (await asyncio.to_thread(Saver, path)).close()
    await asyncio.wait_for(waiting, 5)
    await listener.aclose()
    neighbour.close()

    impatient = rings(path, look_every_s=0.02)
    await turn(impatient)
    await turn(impatient)
    await impatient.aclose()


def test_a9_a_bell_that_cannot_ring_does_not_fail_a_save(saver, path):
    bell_path(path).unlink()
    bell_path(path).mkdir()
    saver.save(Step((add("a", "x"),)))
    assert labels(path) == ["x"]


def test_a10_a_form_change_is_applied_once_and_whole(path):
    errors = []

    def start() -> None:
        try:
            Saver(path, [BOXES]).close()
        except Exception as exc:  # noqa: BLE001 -- shown by the assertion
            errors.append(exc)

    starts = [threading.Thread(target=start) for _ in range(4)]
    for thread in starts:
        thread.start()
    for thread in starts:
        thread.join()
    assert errors == []

    newer = FormChange("boxes-2", announced("boxes", "shelf", "shelf", ("seen_at",)))
    Saver(path, [BOXES, newer]).close()
    with pytest.raises(NotSaved):
        Saver(path, [FormChange("bad", ("CREATE TABLE half (x)", "CREATE TABLE boxes (x)"))])
    older = Saver(path, [BOXES])  # does not know boxes-2, and leaves it as it is
    older.save(Step((add("a", "x"),)))
    older.save(one("UPDATE boxes SET seen_at = 5"))
    assert older.moved_since(1, ["shelf"]) == ([Moved("shelf", "a", 2)], 2)
    older.close()
    with sqlite3.connect(path) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'half'").fetchone()


def test_a11_a_program_killed_in_a_step_leaves_nothing_of_it(saver, path):
    code = (
        "import os, sys; from pathlib import Path; from agentdeck.saving import Saver\n"
        "saver = Saver(Path(sys.argv[1]))\n"
        "with saver._transaction(durable=True) as conn:\n"
        "    conn.execute(\"INSERT INTO boxes (shelf, label) VALUES ('a', 'x')\")\n"
        "    os.kill(os.getpid(), 9)\n"
    )
    assert subprocess.run([sys.executable, "-c", code, str(path)]).returncode == -9
    saver.save(Step((add("b", "y"),)))
    assert labels(path) == ["y"]
    assert moved(saver) == ["b"]


async def test_a12_a_save_on_an_event_loop_is_refused(saver, path):
    with pytest.raises(RuntimeError, match="to_thread"):
        saver.save(Step((add("a", "x"),)))
    assert labels(path) == []


def test_a12_the_module_knows_nothing_of_the_rest_of_the_deck():
    tree = ast.parse(Path(saving.__file__).read_text())
    imported = {
        "." * node.level + (node.module or "")
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    outside = {name for name in imported if name.split(".")[0] not in sys.stdlib_module_names}
    assert outside == {".sqlite_open", "watchfiles._rust_notify"}
