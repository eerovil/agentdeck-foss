"""What the voice knows beforehand (``voice_facts.py``), and how it is told what changed."""

from datetime import UTC, datetime, timedelta

from agentdeck import voice_facts


async def test_facts_say_what_is_known_apart_from_how_much_there_is():
    work = {"ref": "acme/games#1", "title": "Nappi", "question": "Eka vai toka?"}
    answers = {
        "/api/works/needs-you": {"ready": True, "works": [work], "older": 0},
        "/api/works/population": {"ready": True, "works": []},
        "/api/activity": {"merged_pull_requests": []},
        "/api/works/acme/games/1": {"summary": {"problem": "Se on pieni"}, "questions": []},
    }

    asked = []

    async def get(path, since=None, merged_since=None, **_query):
        if since:
            # Late notices: any received since the last read counts, for a merge of 12 hours.
            whole = datetime.now(UTC) - datetime.fromisoformat(merged_since)
            assert whole > timedelta(hours=11)
            asked.append(datetime.now(UTC) - datetime.fromisoformat(since))
        return answers[path]

    merges = voice_facts.Merges()
    full = await voice_facts.read(get, lambda: True, merges)
    assert full.known == {"waiting", "running", "merged"}
    assert ("waiting", "- acme/games#1 Nappi: Eka vai toka?") in full.rows
    assert [text for kind, text in full.rows if kind == "asks"] == ["acme/games#1: Eka vai toka?"]
    assert "RUNNING: known and complete, 0" in full.lines
    assert "- acme/games#1 problem: Se on pieni" in full.lines
    # A running Work's name and a merge may be told, so a change in either counts.
    busy = {"work_id": "github_issue:acme/games#2", "title": "Uusi", "line": "Testaa"}
    busy |= {"section": next(iter(voice_facts.RUNNING)), "headline": "Testaa"}
    merge = {"ref": "acme/games#3", "title": "Valmis"}
    answers["/api/works/population"] = {"ready": True, "works": [busy]}
    answers["/api/activity"] = {"merged_pull_requests": [merge]}
    seen = [(await voice_facts.read(get, lambda: True, merges)).rows]
    for change in ({"line": "Odottaa"}, {"title": "Toinen"}):
        busy |= change
        seen.append((await voice_facts.read(get, lambda: True, merges)).rows)
    assert full.rows < seen[0] == seen[1] != seen[2] and len(seen[0]) == len(full.rows) + 2
    # The notices of twelve hours are gone through once; what they held is remembered, until
    # it is older than that.
    assert asked[0] > timedelta(hours=11) and max(asked[1:]) < timedelta(minutes=1)
    answers["/api/activity"] = {"merged_pull_requests": []}
    merges.rows["acme/games#4"] = {
        "ref": "acme/games#4",
        "title": "Vanha",
        "merged_at": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
    }
    kept = {row for row in (await voice_facts.read(get, lambda: True, merges)).rows}
    assert ("merged", "acme/games#3 Valmis") in kept and "Vanha" not in str(kept)
    # A part not read is asked again, however long ago it was.
    merges.upto -= timedelta(hours=1)
    answers["/api/activity"] = {"merged_pull_requests": [], "unreadable_streams": ["a/b"]}
    for _ in range(2):
        part = await voice_facts.read(get, lambda: True, merges)
        assert "merged" not in part.known and asked[-1] > timedelta(hours=1)
    # A source that failed, and Works not all read, are not known.
    answers["/api/activity"] = None
    part = await voice_facts.read(get, lambda: False, merges)
    assert part.known == frozenset() and "known and complete" not in " ".join(part.lines)
    # The talker is told what changed, also what is gone.
    answers["/api/works/needs-you"]["works"] = []
    later = await voice_facts.read(get, lambda: True, merges)
    told = voice_facts.changes(later, frozenset(full.lines))
    assert "no longer true]\n- acme/games#1 Nappi: Eka vai toka?" in told
    assert "WAITING FOR THE OWNER: known and complete, 0" in told and not [
        row for source, row in later.rows if source == "waiting"
    ]
    # Works that have waited long are waiting too.
    answers["/api/works/needs-you"]["older"] = 1
    old = await voice_facts.read(get, lambda: True, merges)
    assert "WAITING FOR THE OWNER: known and complete, 1, 1 of them older" in old.lines[0]
    assert voice_facts.NOT_KNOWN in voice_facts.changes(voice_facts.Facts(), None)
    assert voice_facts.changes(full, frozenset(full.lines)) == ""
