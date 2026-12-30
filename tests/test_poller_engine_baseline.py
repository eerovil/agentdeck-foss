"""Reading which tests failed or passed out of pytest's printed text (#1737)."""

from __future__ import annotations

from agentdeck.poller_engine import baseline


def test_a_failure_list_is_read_from_the_summary_pytest_prints_last():
    text = (
        "tests/test_a.py::test_one FAILED\n"
        "=========== short test summary info ============\n"
        "FAILED tests/test_a.py::test_one - AssertionError: nope\n"
        "ERROR tests/test_b.py::test_two\n"
        "FAILED tests/test_c.py::test_three[everything else] - assert [1] == [2]\n"
        "ERROR tests/test_c.py::test_four[two words]\n"
        "========== 2 failed, 2 errors in 4.10s =========\n"
    )

    failures, complete = baseline.extract_failures(text)

    assert failures == (
        "tests/test_a.py::test_one",
        "tests/test_b.py::test_two",
        "tests/test_c.py::test_four[two words]",
        "tests/test_c.py::test_three[everything else]",
    )
    assert complete is True
    # An id holding `] - ` reads whole only with the run's own record of what failed.
    summary = "short test summary info\nFAILED tests/d.py::test_x[foo] - bar] - AssertionError\n"
    assert baseline.extract_failures(summary)[0] == ("tests/d.py::test_x[foo]",)
    known = ["tests/d.py::test_x[foo] - bar]", "tests/d.py::test_x[foo]"]
    assert baseline.extract_failures(summary, known=known)[0] == (known[0],)


def test_an_all_pass_run_is_a_complete_empty_failure_list():
    """Pytest prints the summary section only when it has something to put in it.

    Reading an all-pass suite as "list unreadable" would make every green run look unproven.
    """
    all_pass = (
        "........................................................ [100%]\n"
        "=============================== warnings summary ===============================\n"
        "  /venv/lib/python3.12/site-packages/fastapi/testclient.py:1: "
        "StarletteDeprecationWarning: ...\n"
        "-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html\n"
        "6302 passed, 5 skipped, 12 warnings in 251.51s (0:04:11)\n"
    )

    assert baseline.extract_failures(all_pass) == ((), False), (
        "there is nothing in this output to read a failure list out of"
    )
    assert baseline.extract_failures(all_pass, succeeded=True) == ((), True)
    assert baseline.reports_failures(all_pass) is False


def test_a_log_that_reports_failures_says_so_whatever_the_exit_code():
    """A piped pytest exits zero on failures (#4565); its log still says what failed."""
    summary = "=== short test summary info ===\nFAILED tests/a.py::test_x - AssertionError\n"
    assert baseline.reports_failures(summary)
    assert baseline.reports_failures("....E.\n75 passed, 2 errors in 12.30s")
    assert baseline.reports_failures("=== 1 failed, 3 passed, 2 rerun in 1.20s (0:00:01) ===")
    coloured = "\x1b[31m=== \x1b[1m1 failed\x1b[0m\x1b[31m in 0.01s\x1b[0m ==="
    assert baseline.reports_failures(coloured)
    # ``pytest | grep FAILED`` drops the header but keeps the line.
    assert baseline.reports_failures("FAILED tests/a.py::test_x - AssertionError")
    assert not baseline.reports_failures("=== 12 passed, 1 warning in 0.50s ===")
    # A test's own output, or a live-log line, is not pytest's report.
    for line in (
        "printed: 1 failed attempt to connect",
        "0 failed",
        "3 failed",
        "5 errors in parsing the file",
        "3 passed in 2 failed attempts",
        "ERROR    app.worker:worker.py:12 retrying connection",
    ):
        assert not baseline.reports_failures(line), line


def test_output_without_the_summary_header_is_never_called_complete():
    # The bounded tail did not reach the header, or the command was not pytest at all.
    # Either way the list cannot be trusted, and an untrusted list must not compare.
    failures, complete = baseline.extract_failures(
        "FAILED tests/test_a.py::test_one - AssertionError\n"
    )

    assert failures == ()
    assert complete is False


def test_a_run_with_more_failures_than_the_bound_reports_an_incomplete_list():
    lines = "\n".join(
        f"FAILED tests/test_{index}.py::test_it" for index in range(baseline.MAX_FAILURES + 5)
    )

    failures, complete = baseline.extract_failures(f"short test summary info\n{lines}\n")

    assert len(failures) == baseline.MAX_FAILURES
    assert complete is False


def test_every_summary_in_a_log_is_read():
    """#4197: a script that runs pytest in three containers prints three summaries, and
    reading only the last one missed two of the three failing tests."""
    text = (
        "short test summary info\nFAILED tests/one.py::test_a - NameError\n1 failed\n"
        "ERROR: container 1 failed\nbuilding the next one\n"
        "short test summary info\nFAILED tests/two.py::test_b - NameError\n"
        "SKIPPED [1] tests/two.py:3: needs Chrome\n1 failed, 1 skipped\n"
        "short test summary info\nFAILED tests/one.py::test_a - NameError\n"
    )

    failures, complete = baseline.extract_failures(text)

    assert failures == ("tests/one.py::test_a", "tests/two.py::test_b")
    assert complete is True
    # A tail cut short may have lost a summary before the cut, so it is not complete.
    assert baseline.extract_failures("…" + text)[1] is False
    single = "…ran\nshort test summary info\nFAILED tests/one.py::test_a\n"
    assert baseline.extract_failures(single) == (("tests/one.py::test_a",), True)


def test_only_the_tests_a_summary_lists_as_passed_passed():
    """``pytest -rA`` lists each passed test; a skipped one is listed as skipped (#4197)."""
    text = (
        "short test summary info\n"
        "PASSED tests/a.py::test_x[two words]\n"
        "PASSED tests/a.py::test_y\n"
        "SKIPPED [1] tests/a.py:9: needs Chrome\n"
        "FAILED tests/a.py::test_z - AssertionError\n"
        "2 passed, 1 skipped, 1 failed in 1.0s\n"
    )

    assert baseline.extract_passed(text) == ("tests/a.py::test_x[two words]", "tests/a.py::test_y")
    assert baseline.extract_passed("1 skipped in 1.19s\n") == ()
    assert baseline.extract_passed("PASSED tests/a.py::test_y\n") == (), "outside a summary"
    # #4864: an unexpected pass or expected failure is listed under its own word, never PASSED.
    ran = text + "short test summary info\nXPASS tests/a.py::test_u\nXFAIL tests/a.py::test_v - x\n"
    assert baseline.extract_listed(ran, {"XPASS", "XFAIL"}) == (
        "tests/a.py::test_u",
        "tests/a.py::test_v",
    )
    assert "tests/a.py::test_u" not in baseline.extract_passed(ran)
