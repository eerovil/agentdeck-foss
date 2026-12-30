from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from agentdeck import auto_dream, guess, keep_warm, worker_chat
from agentdeck.delivery_scheduling import choose_account
from agentdeck.models import Account, UsageSnapshot
from agentdeck.providers import account_health
from agentdeck.providers.usage import write_shared_cache
from agentdeck.web_research import research_account


def test_hard_quota_circuit_survives_a_fresh_reader(tmp_path):
    now = datetime(2026, 9, 9, 8, 0, tzinfo=UTC)
    assert account_health.trip_hard_quota(
        tmp_path,
        "claude_code:main",
        reason="weekly quota",
        evidence="weekly limit",
        now=now,
    )

    circuit = account_health.open_circuit(
        tmp_path, "claude_code:main", now=now + timedelta(minutes=5)
    )

    assert circuit is not None
    assert circuit.reason == "weekly quota"


def test_known_reset_reopens_the_account_deterministically(tmp_path):
    now = datetime(2026, 9, 9, 8, 0, tzinfo=UTC)
    reset = now + timedelta(hours=1)
    account_health.trip_hard_quota(
        tmp_path,
        "claude_code:main",
        reason="weekly quota",
        clears_at=reset,
        now=now,
    )

    assert (
        account_health.open_circuit(
            tmp_path, "claude_code:main", now=reset - timedelta(seconds=1)
        )
        is not None
    )
    assert account_health.open_circuit(tmp_path, "claude_code:main", now=reset) is None


def test_stale_structured_reset_does_not_immediately_reopen_hard_circuit(tmp_path):
    now = datetime(2026, 9, 9, 8, 0, tzinfo=UTC)
    assert account_health.trip_hard_quota(
        tmp_path,
        "claude_code:main",
        reason="weekly quota",
        clears_at=now - timedelta(minutes=1),
        now=now,
    )

    circuit = account_health.open_circuit(
        tmp_path, "claude_code:main", now=now + timedelta(minutes=1)
    )

    assert circuit is not None
    assert circuit.clears_at is None


def test_new_healthy_usage_probe_reopens_unknown_reset_circuit(tmp_path):
    now = datetime(2026, 9, 9, 8, 0, tzinfo=UTC)
    account_health.trip_hard_quota(
        tmp_path, "claude_code:main", reason="weekly quota", now=now
    )

    assert not account_health.reconcile_healthy_usage(
        tmp_path,
        "claude_code:main",
        fetched_at=now - timedelta(seconds=1),
        percentages=(10.0, 20.0),
    )
    assert not account_health.reconcile_healthy_usage(
        tmp_path,
        "claude_code:main",
        fetched_at=now + timedelta(seconds=1),
        percentages=(10.0, None),
    )
    assert not account_health.reconcile_healthy_usage(
        tmp_path,
        "claude_code:main",
        fetched_at=now + timedelta(seconds=2),
        percentages=(10.0, 99.0),  # Codex refused at 99 (#6894)
    )
    assert account_health.reconcile_healthy_usage(
        tmp_path,
        "claude_code:main",
        fetched_at=now + timedelta(seconds=3),
        percentages=(10.0, 20.0),
    )
    assert account_health.open_circuit(tmp_path, "claude_code:main") is None


def test_structured_reset_parser_ignores_unstructured_prose():
    reset = account_health.structured_reset_at(
        {"error": {"reset_at": "2026-09-10T12:00:00Z"}}
    )
    assert reset == datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
    assert account_health.structured_reset_at({"message": "resets tomorrow at noon"}) is None


def test_exact_provider_quota_line_supplies_its_next_named_zone_reset():
    now = datetime(2026, 10, 12, 16, 9, tzinfo=UTC)  # 19:09 in Helsinki

    reset = account_health.stated_reset_at(
        "You've hit your session limit · resets 8:50pm (Europe/Helsinki)", now=now
    )

    assert reset == datetime(2026, 10, 12, 17, 50, tzinfo=UTC)
    assert account_health.stated_reset_at("resets tomorrow at noon", now=now) is None
    # A window further off names its date, and the CLI adds a sentence after it (#4764).
    dated = (
        "You've hit your Fable limit · resets Dec 2, 10am (Europe/Helsinki). Switch to another "
        "model, or manage usage credits at https://claude.ai/settings/usage, to continue."
    )
    assert account_health.stated_reset_at(dated, now=now) == datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    # No year is said, so a date already past this year is next year's.
    assert account_health.stated_reset_at(
        "resets Jan 3, 9:30am (Europe/Helsinki)", now=now
    ) == datetime(2027, 1, 3, 7, 30, tzinfo=UTC)
    assert account_health.stated_reset_at("resets Foo 3, 9am (Europe/Helsinki)", now=now) is None
    assert account_health.stated_reset_at("resets Feb 30, 9am (Europe/Helsinki)", now=now) is None
    assert account_health.stated_reset_at(
        "resets Feb 29, 9am (Europe/Helsinki)", now=now
    ) == datetime(2028, 2, 29, 7, 0, tzinfo=UTC)
    assert account_health.stated_reset_at(
        "resets Dec 2, 10am (Europe/Helsinki).", now=now
    ) == datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    assert account_health.stated_reset_at("resets 9am (Europe/Helsinki) or so", now=now) is None


@pytest.mark.parametrize(
    ("text", "now", "expected"),
    [
        (
            "resets 12am (Europe/Helsinki)",
            datetime(2026, 10, 12, 21, 0, tzinfo=UTC),
            datetime(2026, 10, 13, 21, 0, tzinfo=UTC),
        ),
        (
            "resets 12pm (Europe/Helsinki)",
            datetime(2026, 10, 12, 10, 0, tzinfo=UTC),
            datetime(2026, 10, 13, 9, 0, tzinfo=UTC),
        ),
    ],
)
def test_provider_quota_reset_handles_twelve_hour_boundaries(text, now, expected):
    assert account_health.stated_reset_at(text, now=now) == expected


@pytest.mark.parametrize(
    "text",
    [
        "resets 0am (Europe/Helsinki)",
        "resets 13pm (Europe/Helsinki)",
        "resets 8:60pm (Europe/Helsinki)",
        "resets 8:50pm (not/a-zone)",
        "resets 8:50pm",
    ],
)
def test_provider_quota_reset_rejects_malformed_boundaries(text):
    assert account_health.stated_reset_at(text) is None


def test_a_refusal_that_arrives_while_an_older_one_is_cleared_stays(tmp_path, monkeypatch):
    """#5749: both ways to forget a refusal read it first; a newer one may come in between."""
    now = datetime(2026, 9, 9, 8, 0, tzinfo=UTC)
    account, newer = "claude_code:main", now + timedelta(hours=2)
    original = account_health.clear

    def late(*args):
        account_health.trip_hard_quota(tmp_path, account, reason="newer", now=newer)
        return original(*args)

    def older(clears_at=None):
        original(tmp_path, account)
        account_health.trip_hard_quota(
            tmp_path, account, reason="older", clears_at=clears_at, now=now
        )

    monkeypatch.setattr(account_health, "clear", late)
    older(now + timedelta(hours=1))
    kept = account_health.open_circuit(tmp_path, account, now=newer)
    assert kept is not None and kept.reason == "newer"
    older()
    assert not account_health.reconcile_healthy_usage(
        tmp_path, account, fetched_at=now + timedelta(hours=1), percentages=(10.0, 20.0)
    )
    assert account_health.open_circuit(tmp_path, account, now=newer).reason == "newer"


# --- one rule for "this account is full" (#6894) ----------------------------------------------

KEY = "claude_code:main"
SOON, PAST = timedelta(hours=30), timedelta(minutes=-1)
OLD = timedelta(hours=2)
# The figures of (five hours, week, month), when they reset, the reading's age, and full or not.
FULL_CASES = {
    "99": ((10.0, 99.0, None), SOON, timedelta(), False),
    "100 before the reset": ((10.0, 100.0, None), SOON, timedelta(), True),
    "100 before the reset, old reading": ((10.0, 100.0, None), SOON, OLD, True),
    "100 after the reset": ((10.0, 100.0, None), PAST, timedelta(), False),
    "100, no reset time": ((10.0, 100.0, None), None, timedelta(), True),
    "100, no reset time, old reading": ((10.0, 100.0, None), None, OLD, False),
    "month full": ((10.0, 20.0, 100.0), SOON, timedelta(), True),
    "no figure": ((None, None, None), SOON, timedelta(), False),
}


def _snapshot(figures, resets_in, age):
    now = datetime.now(UTC)
    five, week, month = figures
    resets = now + resets_in if resets_in is not None else None
    return UsageSnapshot(
        account_key=KEY,
        five_hour_pct=five,
        five_hour_resets_at=resets,
        seven_day_pct=week,
        seven_day_resets_at=resets,
        month_pct=month,
        month_resets_at=resets,
        fetched_at=now - age,
    )


def _passed_over(cache, snapshot):
    """Each place that picks an account, and whether it passes this one over."""
    main = Account(key=KEY, provider_id="claude_code", label="main", root=cache)
    alt = Account(key="claude_code:alt", provider_id="claude_code", label="alt", root=cache)
    write_shared_cache(snapshot, main, cache)
    row = {
        "account_key": "codex:main",
        "five_hour_pct": 0.0,
        "full": account_health.full_now(cache, KEY, snapshot),
    }
    return {
        "a start": choose_account([KEY, alt.key], cache, [], cold=False) != KEY,
        "a guess": guess.guess_account([main, alt], {KEY: snapshot}, cache_dir=cache) != main,
        "research": research_account([row]) is None,
    }, {
        "keep warm": keep_warm.at_limit(snapshot, cache),
        "robot": not worker_chat.room(snapshot, datetime.now(UTC))
        or account_health.open_circuit(cache, KEY) is not None,
        "dream": not auto_dream.candidates(
            [(KEY, "main", replace(snapshot, seven_day_resets_at=datetime.now(UTC) + SOON))],
            {},
            datetime.now(UTC),
            cache,
        )[0],
    }


@pytest.mark.parametrize("case", list(FULL_CASES))
def test_every_place_that_picks_an_account_calls_the_same_ones_full(tmp_path, case):
    figures, resets_in, age, full = FULL_CASES[case]
    same, stricter = _passed_over(tmp_path, _snapshot(figures, resets_in, age))
    assert same == dict.fromkeys(same, full)
    if full:  # these also ask for figures, or for more room than this
        assert stricter == dict.fromkeys(stricter, True)


@pytest.mark.parametrize("trip", ["quota", "signed out"])
def test_no_place_picks_an_account_its_provider_refused(tmp_path, trip):
    now, roomy = datetime.now(UTC), _snapshot((5.0, 5.0, None), SOON, timedelta(minutes=1))
    if trip == "quota":
        account_health.trip_hard_quota(tmp_path, KEY, reason="weekly quota", now=now)
    else:
        account_health.trip_signed_out(tmp_path, KEY, "Failed to authenticate", now=now)
    same, stricter = _passed_over(tmp_path, roomy)
    assert {*same.values(), *stricter.values()} == {True}


def test_signing_in_forgets_the_sign_out_and_not_the_quota(tmp_path):
    now = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    account_health.trip_hard_quota(tmp_path, KEY, reason="weekly quota", now=now)
    account_health.trip_signed_out(tmp_path, KEY, "Failed to authenticate", now=now)
    assert "signed out" in account_health.refusal_detail(tmp_path, KEY, now=now)[0]

    account_health.clear_signed_out(tmp_path, KEY)

    assert "weekly quota" in account_health.refusal_detail(tmp_path, KEY, now=now)[0]
    # A reading that succeeds proves the sign-in, also one that shows a full week.
    account_health.trip_signed_out(tmp_path, KEY, "Failed to authenticate", now=now)
    for seconds, still in ((-1, True), (1, False)):
        account_health.reconcile_healthy_usage(
            tmp_path, KEY, fetched_at=now + timedelta(seconds=seconds), percentages=(100.0,)
        )
        assert (account_health.signed_out(tmp_path, KEY) is not None) is still
    assert account_health.open_circuit(tmp_path, KEY, now=now).reason == "weekly quota"
