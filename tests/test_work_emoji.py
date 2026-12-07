"""Each Work's front-page emoji (#4969): given once while open, rarely shared."""

from __future__ import annotations

from agentdeck.work_emoji import POOL, pick


def test_pick_skips_held_emoji_and_takes_the_one_used_longest_ago():
    held = set(POOL[:-3])
    picked = pick(
        ["w:a", "w:b"],
        held=held,
        last_used={POOL[-3]: "2026-11-30T00:00:00", POOL[-2]: "2026-01-01T00:00:00"},
    )
    # The never-used one first, then the one used longest ago; never a held one, nor a pair.
    assert sorted(picked.values()) == sorted([POOL[-1], POOL[-2]])
    assert len(set(picked.values())) == 2


def test_pick_shares_only_once_every_emoji_is_held_and_spreads_the_shares():
    # Every emoji held, one of them by two Works: new Works share the ones held once, each
    # a different one, the one off an open Work longest first (#4972 review).
    oldest, older = POOL[5], POOL[9]
    held = [*POOL, POOL[0]]
    last_used = {emoji: "2026-11-01" for emoji in POOL}
    last_used |= {oldest: "2026-01-01", older: "2026-02-01", POOL[0]: "2025-01-01"}
    picked = pick(["w:a", "w:b", "w:c"], held=held, last_used=last_used)
    assert picked["w:a"] == oldest and picked["w:b"] == older
    assert len(set(picked.values())) == 3 and POOL[0] not in picked.values()


def test_work_emojis_give_each_open_work_its_own_and_keep_it(tmp_path):
    from agentdeck.db import Db
    from agentdeck.work_emoji import POOL

    db = Db(tmp_path / "control.sqlite3")
    ids = [f"github_issue:o/r#{n}" for n in range(len(POOL))]
    # Every emoji given once and the Works finished: the pool is used up.
    db.work_emojis(ids, ids, give=True)
    db._conn.execute("UPDATE work_emoji SET open_at = '2026-01-01T00:00:00+00:00'")
    open_ids = ids[:40]
    first = db.work_emojis(open_ids, open_ids, give=True)
    assert set(first) == set(open_ids) and len(set(first.values())) == 40
    # A pass over only some Works reads, never gives: it cannot see what the rest hold.
    new = "github_issue:o/r#1000"
    assert db.work_emojis([new], [new]) == {}
    # #0 finishes: its emoji was just on an open Work, so a new Work never takes it while an
    # emoji off an open Work longer is free; and #0 keeps its own.
    done = ids[0]
    later = db.work_emojis([done, new], [new, *open_ids[1:]], give=True)
    assert later[done] == first[done]
    assert later[new] not in set(first.values())


def test_the_overview_gives_every_open_work_in_its_facts_one_tree_parents_included(tmp_path):
    """#4972 review: a quiet parent built only for its children joins ``facts`` after the
    candidates' gather, which only reads; the overview's own give then covers it, and a
    finished Work is never given one."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from agentdeck.db import Db
    from agentdeck.web.work_view import give_emojis
    from agentdeck.work_facts import WorkFacts

    app = SimpleNamespace(state=SimpleNamespace(control_db=Db(tmp_path / "control.sqlite3")))
    facts = {
        "github_issue:o/r#1": WorkFacts(),
        "github_issue:o/r#2": WorkFacts(),  # the tree parent, added after the gather
        "github_issue:o/r#3": WorkFacts(finished_at=datetime.now(UTC)),
    }
    give_emojis(app, facts)
    assert facts["github_issue:o/r#1"].emoji and facts["github_issue:o/r#2"].emoji
    assert facts["github_issue:o/r#1"].emoji != facts["github_issue:o/r#2"].emoji
    assert facts["github_issue:o/r#3"].emoji == ""
