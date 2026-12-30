"""The queue takes test results from the file pytest wrote, and tells repeats once (#6859)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
import pytest_asyncio
from test_flaky_verification import FLAKE, _git_repo, _rerun_with
from test_jobs import _Clock, _queue, _settle, _wait_for

from agentdeck import jobs as jobs_module
from agentdeck.jobs import DONE, FAILED, QUARANTINE_PLUGIN_DIR, VERIFICATION
from agentdeck.poller_engine import flaky
from agentdeck.test_results import RESULTS_ENV, read_results, results_path_for_log

pytest_plugins = ["pytester"]

WORK = "github_issue:org/store#5"
ODD = "tests/test_work_stops.py::test_odd[a b] - c::d]"


def _file(outcomes: dict[str, str], code: int, *, named=()) -> str:
    rows = [{"event": "begin", "named": list(named)}]
    for test, outcome in outcomes.items():
        rows += [{"event": "start", "test": test}]
        rows += [{"event": "stop", "test": test, "outcome": outcome}]
    rows.append({"event": "end", "exit": code, "tests": len(outcomes)})
    return "".join(json.dumps(row) + "\n" for row in rows)


def test_pytest_itself_writes_every_result_and_a_nested_run_writes_none(pytester, monkeypatch):
    pytester.makepyfile(
        test_x="""
        import os, pytest
        @pytest.mark.parametrize("p", ["a b", "x] - y", "m::n"])
        def test_odd(p): assert p == "a b"
        @pytest.fixture
        def bad():
            yield
            raise ValueError
        def test_teardown(bad): pass
        @pytest.mark.skip
        def test_skipped(): pass
        @pytest.mark.xfail
        def test_xfailed(): assert 0
        def test_a_nested_run_cannot_write(): assert "AGENTDECK_TEST_RESULTS" not in os.environ
        """
    )
    results = pytester.path / "job.results.jsonl"
    monkeypatch.syspath_prepend(str(QUARANTINE_PLUGIN_DIR))
    monkeypatch.setenv(RESULTS_ENV, str(results))
    ended = pytester.runpytest_inprocess("-p", "agentdeck_results", "-q", "test_x.py")
    read = read_results(results, int(ended.ret))
    assert (read.whole, read.named) == (True, ("test_x.py",))
    assert {name.partition("::")[2]: how for name, how in read.outcomes.items()} == {
        "test_odd[a b]": "passed",
        "test_odd[x] - y]": "failed",
        "test_odd[m::n]": "failed",
        "test_teardown": "error",
        "test_skipped": "skipped",
        "test_xfailed": "xfailed",
        "test_a_nested_run_cannot_write": "passed",
    }


GOOD = _file({"t::a": "passed", "t::b": "failed"}, 1)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        (None, 1),
        ("", 1),
        (GOOD.rsplit("\n", 2)[0] + "\n", 1),  # no end
        (GOOD[:-1], 1),  # cut in its last line
        ("\n".join(GOOD.split("\n")[:2] + GOOD.split("\n")[3:]), 1),  # one result lost
        (GOOD.replace('"outcome": "passed"}', '"outcome'), 1),
        (GOOD + GOOD, 1),  # two runs
        (GOOD, 0),  # another run's exit code
        (_file({"t::a": "passed"}, 1), 1),  # failed, and names no failure
        (_file({"t.py": "error"}, 2), 2),  # stopped while it looked for tests
        (_file({"t::a": "unknown"}, 0), 0),
    ],
)
def test_a_file_that_is_not_one_whole_run_never_decides(tmp_path, text, code):
    path = tmp_path / "job.results.jsonl"
    if text is not None:
        path.write_text(text)
    assert read_results(path, code).whole is False
    path.write_text(GOOD)
    assert read_results(path, 1).whole is True


class _Runs:
    """A `pytest` whose nth run prints and records what the test says, once let go."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.dir = tmp_path / "runs"
        self.dir.mkdir()
        self.bin = self.dir / "pytest"
        self.bin.write_text(
            "#!/bin/sh\n"
            f"cd '{self.dir}'; n=$(ls | grep -c '^ran-'); : >ran-$n\n"
            "while [ -e hold-$n ]; do sleep 0.02; done\n"
            f'[ -e file-$n ] && cat file-$n >"${RESULTS_ENV}"\n'
            "cat text-$n; exit $(cat code-$n)\n"
        )
        self.bin.chmod(0o755)
        _rerun_with(monkeypatch, self.bin)
        self.count = 0

    def add(self, outcomes=None, code=0, *, text="", named=(), hold=False, record=True) -> int:
        n = self.count
        self.count += 1
        (self.dir / f"text-{n}").write_text(text)
        (self.dir / f"code-{n}").write_text(str(code))
        if record:
            (self.dir / f"file-{n}").write_text(_file(outcomes or {}, code, named=named))
        if hold:
            (self.dir / f"hold-{n}").touch()
        return n

    def let_go(self, n: int) -> None:
        (self.dir / f"hold-{n}").unlink()

    def began(self, n: int) -> bool:
        return (self.dir / f"ran-{n}").exists()


@pytest.fixture
def runs(tmp_path, monkeypatch):
    # The repeats run where the verification did: making a checkout is most of a test's time,
    # and test_flaky_verification.py covers it.
    monkeypatch.setattr(jobs_module, "_pinned_checkout", lambda cwd, ref, prefix: cwd)
    monkeypatch.setattr(jobs_module, "_remove_pinned_checkout", lambda path: None)
    return _Runs(tmp_path, monkeypatch)


class _Deck:
    """A queue that keeps what it told the chat."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.told: list[tuple[str, str]] = []
        self.clock = _Clock()
        self.on_tell = None
        self.repo = _git_repo(tmp_path / "repo")
        self.queue = self.open()

    def open(self):
        async def notify(job, message):
            if self.on_tell is not None:
                await self.on_tell(job)
            self.told.append((job.id, message))
            return True

        return _queue(self.tmp_path, notify=notify, clock=self.clock)

    def verify(self, *command, **extra):
        return self.queue.submit(
            command=[str(word) for word in command],
            cwd=str(self.repo),
            purpose=VERIFICATION,
            session_key="claude_code:main:sid",
            **{"work_id": WORK, **extra},
        )

    def follows(self, job):
        return [other for other in self.queue.list() if other.follows == job.id]

    async def repeats(self, job, count):
        return await _wait_for(
            lambda: len(self.follows(job)) == count and self.follows(job), what="the repeats"
        )

    async def quiet(self):
        """Everything ended, and every message sent or settled."""
        await _wait_for(
            lambda: all(
                job.is_final and job.notified and not job.planning_pending
                for job in self.queue.list()
            ),
            what="the queue to be done",
        )


@pytest_asyncio.fixture(loop_scope="session")
async def deck(tmp_path):
    deck = _Deck(tmp_path)
    await deck.queue.start()
    yield deck
    await deck.queue.stop()


async def test_one_message_tells_a_failure_its_repeat_and_the_verdict(deck, runs):
    """And the repeat is the first command, with only the names changed."""
    runs.add({FLAKE: "failed", "t::other": "passed"}, 1, named=["tests/"])
    runs.add({FLAKE: "passed"}, 0, named=[FLAKE])
    failed = deck.verify(runs.bin, "-q", "-m", "browser", "-c", "x.ini", "tests/")
    await deck.quiet()

    [rerun] = deck.follows(failed)
    assert rerun.command == [
        str(runs.bin),
        "-q",
        "-m",
        "browser",
        "-c",
        "x.ini",
        "-rA",
        FLAKE,
    ]
    assert (rerun.state, rerun.passed) == (DONE, (FLAKE,))
    [(told, message)] = deck.told
    assert told == failed.id
    assert "failed, but counts as green after its repeats" in message
    assert f"Job {rerun.id} on the same commit: passed {FLAKE}" in message
    assert "now counts as green" in message
    assert "stays red" not in message


async def test_a_red_verdict_is_told_once_with_every_repeat(deck, runs):
    for _ in range(4):
        runs.add({FLAKE: "failed"}, 1)
    runs.add({FLAKE: "failed"}, 1)
    failed = deck.verify(runs.bin, "-q")
    first, second, base = await deck.repeats(failed, 3)
    await deck.quiet()
    assert [job.follow_kind for job in (first, second, base)] == ["rerun", "rerun", "base"]
    [(told, message)] = deck.told
    assert told == failed.id
    # Broken on the merge base too: that is what clears it.
    assert f"Job {base.id} on the merge base: failed {FLAKE}" in message
    assert "counts as green after its repeats" in message


async def test_a_repeat_that_skips_its_test_counts_for_nothing(deck, runs):
    runs.add({FLAKE: "failed"}, 1)
    runs.add({FLAKE: "skipped"}, 0, text=f"PASSED {FLAKE}\n")
    runs.add({FLAKE: "passed"}, 0)
    failed = deck.verify(runs.bin, "-q")
    skipped, passed = await deck.repeats(failed, 2)
    await deck.quiet()
    [(_, message)] = deck.told
    assert f"Job {skipped.id} on the same commit: did not run {FLAKE}" in message
    assert f"passed it (job {passed.id})" in message


@pytest.mark.parametrize("option", [["-k", "tests/"], ["--rootdir={repo}"], ["--", "-x.py"]])
async def test_a_command_whose_test_words_are_unclear_is_repeated_as_before(deck, runs, option):
    option = [word.format(repo=deck.repo) for word in option]
    runs.add({FLAKE: "failed"}, 1, named=["tests/"])
    runs.add({FLAKE: "passed"}, 0)
    failed = deck.verify(runs.bin, "--gate-skipped", "tests/", *option)
    [rerun] = await deck.repeats(failed, 1)
    assert rerun.command == [str(runs.bin), "--gate-skipped", "-rA", "-q", FLAKE]
    await deck.quiet()


@pytest.mark.parametrize(
    ("words", "launcher"),
    [
        (["uv", "run", "pytest"], 3),
        (["uv", "run", "python", "-m", "pytest"], 5),
        (["python3", "-m", "pytest"], 3),
    ],
)
def test_the_options_start_after_whatever_started_pytest(tmp_path, words, launcher):
    from test_jobs import _row

    from agentdeck.jobs import Job

    log = tmp_path / "j.log"
    results_path_for_log(log).write_text(_file({"t::a": "failed"}, 1, named=["tests"]))
    job = Job.from_dict(
        _row(command=[*words, "-n", "4", "tests"], cwd="/repo", log_path=str(log), exit_code=1)
    )
    assert len(words) == launcher
    assert jobs_module._options_without_tests(job) == ["-n", "4"]


async def test_exact_names_come_from_the_file_and_text_is_the_fallback(deck, runs):
    cut = f"=== short test summary info ===\nFAILED {ODD.partition(' - ')[0]}\n1 failed\n"
    runs.add({ODD: "failed"}, 1, text=cut)
    exact = await _settle(deck.queue, deck.verify(runs.bin, "-q").id)
    assert (exact.failures, exact.failures_complete) == ((ODD,), True)

    text = f"=== short test summary info ===\nFAILED {FLAKE} - Error\n1 failed in 1.0s\n"
    runs.add(code=1, text=text, record=False)
    runs.add({FLAKE: "passed"}, 0)
    printed = await _settle(deck.queue, deck.verify(runs.bin, "-q").id)
    assert (printed.failures, printed.failures_complete) == ((FLAKE,), True)


async def test_exit_zero_is_failed_when_the_file_holds_a_failure(deck, runs):
    runs.add({FLAKE: "failed"}, 0)
    hidden = await _settle(deck.queue, deck.verify(runs.bin, "-q", run_id="g").id)
    assert (hidden.state, hidden.exit_code) == (FAILED, 0)
    assert hidden.failures == (FLAKE,)


async def test_a_script_is_read_from_its_text_with_the_files_names_added(deck, runs, tmp_path):
    script = tmp_path / "check.sh"
    printed = "=== short test summary info ===\\nFAILED t/b.py::two - Error\\n1 failed in 1.0s\\n"
    row = json.dumps({"event": "stop", "test": "t/a.py::one", "outcome": "failed"})
    script.write_text(f"#!/bin/sh\necho '{row}' >\"${RESULTS_ENV}\"\nprintf '{printed}'\nexit 1\n")
    script.chmod(0o755)
    both = await _settle(deck.queue, deck.verify(script).id)
    await deck.quiet()
    assert both.failures == ("t/a.py::one", "t/b.py::two")
    assert deck.follows(both) == []


async def test_an_older_file_is_gone_before_a_start(deck, runs):
    n = runs.add(code=0, record=False, hold=True)
    job = deck.verify(runs.bin, "-q")
    path = results_path_for_log(job.log_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_file({FLAKE: "failed"}, 0))  # what a first place left behind
    await _wait_for(lambda: runs.began(n), what="the run")
    assert not path.exists()
    runs.let_go(n)
    assert (await _settle(deck.queue, job.id)).state == DONE


async def test_after_five_minutes_the_failure_is_told_and_only_the_last_repeat_after_it(deck, runs):
    runs.add({FLAKE: "failed"}, 1)
    n = runs.add({FLAKE: "failed"}, 1, hold=True)
    runs.add({FLAKE: "passed"}, 0)
    failed = deck.verify(runs.bin, "-q")
    await _wait_for(lambda: runs.began(n), what="the first repeat")
    ended = deck.queue.get(failed.id).finished_at
    deck.clock.now = ended + 299
    await deck.queue._announce_pending()
    assert deck.told == []
    deck.clock.now = ended + 300
    await _wait_for(lambda: deck.told, what="the first message")
    assert deck.told[0][0] == failed.id
    assert "The queue repeats its 1 failing test" in deck.told[0][1]
    assert "stays red" not in deck.told[0][1]
    runs.let_go(n)
    first, last = await deck.repeats(failed, 2)
    await deck.quiet()
    assert [job_id for job_id, _ in deck.told] == [failed.id, last.id]
    assert f"Job {first.id} on the same commit: failed {FLAKE}" in deck.told[1][1]
    assert "now counts as green" in deck.told[1][1]


async def test_a_repeat_that_ends_while_the_first_message_goes_out_is_still_told(deck, runs):
    runs.add({FLAKE: "failed"}, 1)
    n = runs.add({FLAKE: "passed"}, 0, hold=True)
    failed = deck.verify(runs.bin, "-q")
    await _wait_for(lambda: runs.began(n), what="the repeat")

    async def finish_it(job):
        if job.id == failed.id:
            runs.let_go(n)
            await _settle(deck.queue, deck.follows(failed)[0].id)
            await _wait_for(lambda: not deck.queue._following, what="its planning")

    deck.on_tell = finish_it
    deck.clock.now = deck.queue.get(failed.id).finished_at + 300
    await deck.quiet()
    [rerun] = deck.follows(failed)
    assert [job_id for job_id, _ in deck.told] == [failed.id, rerun.id]


async def test_a_held_message_survives_a_restart_and_is_sent_once(deck, runs):
    runs.add({FLAKE: "failed"}, 1)
    n = runs.add({FLAKE: "passed"}, 0, hold=True)
    runs.add({FLAKE: "passed"}, 0)
    failed = deck.verify(runs.bin, "-q")
    await _wait_for(lambda: runs.began(n), what="the repeat")
    await deck.queue.stop()  # cuts the repeat off
    deck.queue = deck.open()
    await deck.queue.start()
    await deck.quiet()
    assert [job_id for job_id, _ in deck.told].count(failed.id) == 1
    assert len(deck.told) == len({job_id for job_id, _ in deck.told})


async def test_a_newer_commit_leaves_one_message_about_the_older_failure(deck, runs):
    runs.add({FLAKE: "failed"}, 1)
    n = runs.add({FLAKE: "failed"}, 1, hold=True)
    runs.add({FLAKE: "passed"}, 0)
    failed = deck.verify(runs.bin, "-q")
    await _wait_for(lambda: runs.began(n), what="the repeat")
    row = deck.queue.get(failed.id)
    head = dict(row.tested_workspace, head="b" * 40)
    newer = replace(
        row,
        id="newer",
        tested_workspace=head,
        submitted_at=row.submitted_at + 1,
        state=DONE,
        exit_code=0,
        notified=True,
    )
    deck.queue._jobs["newer"] = newer
    runs.let_go(n)
    await deck.quiet()
    assert len(deck.follows(failed)) == 1
    [(told, message)] = deck.told
    assert told == failed.id
    assert "The verification stays red." in message


async def test_a_repeat_that_cannot_start_is_said_at_once(deck, runs, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise jobs_module.JobError("no room for a checkout")

    monkeypatch.setattr(jobs_module, "_pinned_checkout", refuse)
    runs.add({FLAKE: "failed"}, 1)
    deck.verify(runs.bin, "-q")
    await deck.quiet()
    [(_, message)] = deck.told
    assert "could not start a follow-up: no room for a checkout" in message


async def test_a_resubmission_that_passes_soon_is_the_only_one_told(deck, runs):
    runs.add(code=143, record=False)
    runs.add({FLAKE: "passed"}, 0)
    deck.queue._chat_waits = lambda job: True  # else a green run wakes nobody (#4080)
    cut = deck.verify(runs.bin, "-q", run_id="g")
    [again] = await deck.repeats(cut, 1)
    await deck.quiet()
    assert again.follow_kind == flaky.RESUBMIT
    [(told, message)] = deck.told
    assert told == again.id
    assert f"second run of your job {cut.id}, which ended with no test result" in message
