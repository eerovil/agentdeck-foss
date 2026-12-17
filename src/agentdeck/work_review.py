"""One review request and one decision for a Work's current changes."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass


def _triggers():
    # Keep tombstones. Removing and adding an identical link must still change its revision.
    for table, fields, columns in (
        (
            "session_pull_requests",
            [
                "CASE WHEN @.work_id='' THEN 'leg:'||@.session_key ELSE lower(@.work_id) END",
                "lower(@.work_id)",
                "'pr:'||lower(@.repository)||'#'||@.number",
            ],
            "session_key,repository,number,work_id",
        ),
        (
            "session_issues",
            ["'leg:'||@.session_key", "'github_issue:'||lower(@.repository)||'#'||@.number"],
            "session_key,repository,number",
        ),
        # Separate trigger name upgrades existing databases too. The shared leg
        # counter also changes when an unrelated pull is registered.
        ("session_issues", ["'issue-link:'||@.session_key"], "session_key,repository,number"),
        ("chat_legs", ["'placement:'||@.session_key"], "session_key,chat_id"),
        (
            "chat_legs",
            ["'leg:'||@.session_key", "'chat:'||@.chat_id"],
            "session_key,chat_id,position",
        ),
        (
            "chat_aliases",
            ["'chat:'||@.chat_id", "'chat:'||@.alias_chat_id"],
            "chat_id,alias_chat_id",
        ),
        ("work_rounds", ["lower(@.work_id)"], "work_id,started_at,earlier"),
    ):
        for op, sides in (("INSERT", ["NEW"]), ("DELETE", ["OLD"]), ("UPDATE", ["OLD", "NEW"])):
            condition = ""
            if op == "UPDATE":
                condition = "WHEN " + " OR ".join(
                    f"NEW.{col} IS NOT OLD.{col}" for col in columns.split(",")
                )
            values = ",".join(f"({field.replace('@', side)})" for side in sides for field in fields)
            prefix = "checklist" if len(fields) == 1 and table != "work_rounds" else "membership"
            yield f"""
CREATE TRIGGER IF NOT EXISTS {prefix}_{table}_{op} AFTER {op} ON {table}
{condition} BEGIN
 INSERT INTO work_review_revision(object) VALUES {values}
 ON CONFLICT(object) DO UPDATE SET revision=revision+1;
END;
"""


SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS review_merge(
 pull TEXT PRIMARY KEY, head TEXT, base TEXT, action TEXT);
CREATE TABLE IF NOT EXISTS work_merge_guard(
 pull TEXT, object TEXT, PRIMARY KEY(object,pull));
CREATE TRIGGER IF NOT EXISTS release_work_merge AFTER DELETE ON review_merge BEGIN
 DELETE FROM work_merge_guard WHERE pull=OLD.pull;
END;
CREATE TABLE IF NOT EXISTS work_review_revision(
 object TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS work_review(
 work TEXT PRIMARY KEY, membership TEXT, inputs TEXT, request TEXT, token TEXT,
 phase TEXT, rounds INTEGER, granted TEXT, verdict TEXT, findings TEXT, began REAL);
CREATE TABLE IF NOT EXISTS final_claim(
 work TEXT, pull TEXT, offer TEXT, members TEXT, started REAL, action TEXT,
 PRIMARY KEY(work,pull,offer));
CREATE TABLE IF NOT EXISTS work_review_recipient(
 request TEXT PRIMARY KEY, chat TEXT, waits TEXT);
CREATE TABLE IF NOT EXISTS work_review_notice(
 token TEXT PRIMARY KEY, work TEXT, request TEXT, payload TEXT, sent INTEGER DEFAULT 0,
 answered INTEGER DEFAULT 0);
"""
    + "".join(_triggers())
    + "".join(
        f"""
CREATE TRIGGER IF NOT EXISTS protect_registration_{op} AFTER {op} ON work_review_revision
WHEN EXISTS(SELECT 1 FROM work_merge_guard WHERE object=NEW.object)
BEGIN SELECT RAISE(ABORT,'Work merge in progress'); END;
"""
        for op in ("INSERT", "UPDATE")
    )
)


def reserve_merge(c, work, pull, head, base, *, action=""):
    """Hold the registration keys through the external write, including empty chat legs."""
    action = action or uuid.uuid4().hex
    if not c.execute(
        "INSERT OR IGNORE INTO review_merge VALUES(?,?,?,?)", (pull, head, base, action)
    ).rowcount:
        return ""
    if work:
        keys = {work, *("pr:" + ref for ref in membership(c, work)[0])}
        for leg, chat, sibling in c.execute(
            """SELECT i.session_key,l.chat_id,s.session_key FROM session_issues i
            LEFT JOIN chat_legs l USING(session_key)
            LEFT JOIN chat_legs s ON s.chat_id=coalesce(l.chat_id,i.session_key)
            WHERE 'github_issue:'||lower(i.repository)||'#'||i.number=?""",
            (work,),
        ):
            keys.update(
                (
                    "leg:" + leg,
                    "chat:" + (chat or leg),
                    "leg:" + (chat or leg),
                    "leg:" + (sibling or leg),
                )
            )
        c.executemany("INSERT INTO work_merge_guard VALUES(?,?)", ((pull, k) for k in keys))
    return action


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


PLACEMENT = """
        WITH links AS (
          SELECT coalesce(l.chat_id,i.session_key) chat,
                 'github_issue:'||lower(i.repository)||'#'||i.number work
          FROM session_issues i LEFT JOIN chat_legs l USING(session_key)
        ), placed AS (
          SELECT p.session_key, l.chat_id, lower(p.repository)||'#'||p.number pull,
                 lower(p.work_id) named, links.work
          FROM session_pull_requests p LEFT JOIN chat_legs l USING(session_key)
          LEFT JOIN links ON links.chat=coalesce(l.chat_id,p.session_key)
        )
"""


def checklist_scope(c, pull, work="", chat=""):
    """Identify one placement, even after a move away and back. Caller holds a snapshot."""
    rows = list(c.execute(PLACEMENT + " SELECT * FROM placed WHERE pull=?", (pull,)))
    owners = {named or inferred for _, _, _, named, inferred in rows}
    if len(owners) != 1 or not (current := owners.pop()) or (work and current != work):
        return ""
    if chat and not any((parent or leg) == chat for leg, parent, *_ in rows):
        return ""
    keys = {"pr:" + pull}
    for leg, parent, _, named, _ in rows:
        keys.add("placement:" + leg)
        if named:
            continue
        identity = parent or leg
        keys.update(("chat:" + identity, "issue-link:" + leg, "issue-link:" + identity))
        keys.update(
            "issue-link:" + row[0]
            for row in c.execute("SELECT session_key FROM chat_legs WHERE chat_id=?", (identity,))
        )
    revisions = sorted(
        tuple(row)
        for row in c.execute(
            "SELECT object,revision FROM work_review_revision "
            f"WHERE object IN ({','.join('?' for _ in keys)})",
            tuple(keys),
        )
    )
    return fingerprint([current, pull, sorted(keys), revisions])


def checklist_seq(c, work, pull, head, *, legacy=None):
    from . import review_limit

    scope = checklist_scope(c, pull, work)
    if scope:
        return max(
            (
                e.seq
                for e in review_limit.history(c, pull)
                if e.kind == "checklist_done"
                and e.head == head
                and (e.data.get("scope") == scope or (e.seq == legacy and not e.data.get("scope")))
            ),
            default=None,
        )
    return None


def legacy_holds(c, persisted=None):
    """Project old separate holds as one owner action until the first Work write."""
    # Read placement once per population, including conflicting owners. A Work
    # without any review history cannot have inherited a stopped review.
    histories = {
        row[0]
        for row in c.execute(
            "SELECT pull FROM review_events UNION SELECT pull FROM review_limit_archive "
            "UNION SELECT pull FROM review_events_kept"
        )
    }
    persisted = persisted or {}
    stored = {work for (work,) in c.execute("SELECT work FROM work_review")}
    for row in persisted.values():
        row["stale"] = True
    if not histories and not stored:
        return
    by_pull = {}
    by_work = {}
    for placement in c.execute(PLACEMENT + " SELECT * FROM placed"):
        _, _, pull, named, inferred = placement
        by_pull.setdefault(pull, []).append(placement)
        by_work.setdefault(named or inferred, set()).add(pull)
    for work, pulls in by_work.items():
        rows = (entry for pull in pulls for entry in by_pull[pull])
        if work in persisted and state(c, work):
            _, stamp = _membership(c, work, rows)
            persisted[work]["stale"] = not stamp or persisted[work]["membership"] != stamp
            continue
        row = state(c, work) if work in stored else None
        if row and "removed" in row:
            yield work, row
        if not work or len(pulls) < 2 or histories.isdisjoint(pulls) or row:
            continue
        if row := _legacy_hold(c, work, *_membership(c, work, rows)):
            yield work, row
    for work in stored - by_work.keys():  # Its last pull request left, and may still count.
        if (row := state(c, work)) and "removed" in row:
            yield work, row


def settled(c, work):
    """When each pull request the owner decided on at the limit merged or shipped: its
    rounds are spent, and a follow-up pull request starts its own (#5670)."""
    found = dict(
        c.execute(
            "SELECT pull,max(started) FROM final_claim WHERE work=? AND action IS NOT 'approved' "
            "AND pull NOT IN (SELECT pull FROM review_merge) GROUP BY pull",
            (work,),
        ).fetchall()
    )
    for pull, at in c.execute(
        "SELECT pull,shipped FROM shipped_heads WHERE work=? AND shipped>0",
        (work.removeprefix("github_issue:").lower(),),
    ):
        found[pull] = max(at, found.get(pull, 0))
    return found


def spent(c, work, refs):
    """The members whose earlier rounds no longer count toward the Work's limit: those the
    owner decided on at the limit (#5670), and those that merged (#5671)."""
    from . import review_limit

    return settled(c, work).keys() | review_limit.landed(c, refs)


def legacy_limit(c, pull, since):
    """Include archived rounds even when the member has not reopened."""
    from . import review_history, review_limit

    events = review_limit.history(c, pull)
    if not any(e.kind == review_limit.ARCHIVE for e in events):
        if data := review_limit.archived(c, pull):
            events.insert(
                0,
                review_history.ReviewEvent(pull, "", 0, review_limit.ARCHIVE, "", json.loads(data)),
            )
    return review_limit.decision(events, since)


def unread(limit):
    """Whether what ``limit``'s review asked for is lost, so nobody can decide on it."""
    from . import review_history as rh

    return limit.kind == "unknown" or (
        limit.kind in (rh.CHANGES, rh.FINDINGS, rh.ESCALATED) and not limit.findings
    )


def legacy_hold(c, work):
    return _legacy_hold(c, work, *membership(c, work))


def removed_rounds(row):
    """What each removed pull request had used, in a row stored by a list change (#5671), or
    ``None``: a shared review's row, and one the owner is asked about, hold their own count."""
    return json.loads(row["inputs"]).get("removed")


def removed_sources(c, work):
    """Removed pull requests a stop still counts, so whether they merged matters here too."""
    row = state(c, work)
    return set(row.get("removed", ())) if row and decision(row).stopped else set()


def _legacy_hold(c, work, refs, stamp, row=None):
    """The rounds of separate reviews, worked out on each read: those of the current pull
    requests, and what a stored ``row`` says the removed ones had used."""
    from . import review_limit

    since = review_limit.since(c, work)
    gone = {p: v for p, v in (removed_rounds(row) if row else {}).items() if p not in refs}
    done = spent(c, work, {*refs, *gone})
    read = {p: legacy_limit(c, p, since) for p in refs if p not in done}
    gone = {p: v for p, v in gone.items() if p not in done}
    limits = list(read.values())
    if row:
        if not gone:
            return None  # All it kept is merged or decided on: as if never stored.
    elif len(refs) < 2 or not any(limit.stopped or limit.can_repeat for limit in limits):
        return None
    request = fingerprint(
        [
            stamp,
            since,
            [(limit.request, limit.count, limit.granted, limit.pending) for limit in limits],
        ]
    )
    findings = [limit.findings for limit in limits] + [text for _, text in gone.values()]
    return dict(
        work=work,
        membership=stamp,
        inputs=json.dumps({"inputs": {}}),
        request=row["request"] if row else request,
        token="",
        phase="obsolete",
        rounds=max([*map(review_limit.carried, limits), *(n for n, _ in gone.values())]),
        granted="",
        verdict="",
        findings="\n".join(dict.fromkeys(filter(None, findings))),
        began=since,
        lost=[p for p, limit in read.items() if unread(limit)]
        + [p for p, (_, text) in gone.items() if text is None],
        removed=gone,
    )


def membership(c, work):
    """Read registrations, including implicit chat assignments, in the caller's transaction."""
    work = work.lower()
    rows = c.execute(
        PLACEMENT
        + """
        SELECT * FROM placed WHERE pull IN (
          SELECT pull FROM placed WHERE named=? OR (named='' AND work=?))
        """,
        (work, work),
    )
    return _membership(c, work, rows)


def _membership(c, work, rows):
    row = c.execute("SELECT earlier FROM work_rounds WHERE work_id=?", (work,)).fetchone()
    earlier = set(json.loads(row[0])) if row else set()
    keys = {work}
    owners = {}
    for leg, chat, pull, named, inferred in rows:
        if pull in earlier:
            continue
        keys.add("pr:" + pull)
        if not named:
            keys.add("leg:" + leg)
        if chat and not named:
            keys.add("chat:" + chat)
        owners.setdefault(pull, set()).add(named or inferred)
    if any(ids != {work} for ids in owners.values()):
        return (), ""
    revisions = sorted(
        tuple(r)
        for r in c.execute(
            "SELECT object, revision FROM work_review_revision "
            f"WHERE object IN ({','.join('?' for _ in keys)})",
            tuple(keys),
        )
    )
    return tuple(sorted(owners)), fingerprint([work, sorted(owners), revisions])


def state(c, work):
    from . import review_limit

    cursor = c.execute("SELECT * FROM work_review WHERE work=?", (work,))
    row = cursor.fetchone()
    if row:
        row = dict(zip((col[0] for col in cursor.description), row, strict=True))
    if not row or row["began"] != review_limit.since(c, work):
        return None
    if removed_rounds(row) is None:
        return row
    return _legacy_hold(c, work, *membership(c, work), row)


def decision(row):
    from . import review_limit

    pending = row["phase"] == "running"
    return review_limit.Decision(
        count=row["rounds"],
        request=row["request"],
        findings=row["findings"],
        kind="" if pending else row["verdict"] or "changes",
        granted=row["granted"] == row["request"],
        pending=pending,
        shared=True,
    )


def release_old(c, work, refs):
    """Drop a count stored before #5671, which names no pull request, once every one of the
    Work's merged (the owner's choice). Not a shared review's, nor one the owner was asked on."""
    row = state(c, work)
    if (
        row
        and "removed" not in row  # That one names whose rounds it holds.
        and row["phase"] == "obsolete"
        and not row["granted"]
        and json.loads(row["inputs"]) == {"inputs": {}}
        and len(row["request"]) == 32  # A hold stored to ask the owner keeps its fingerprint.
        and set(membership(c, work)[0]) == set(refs)
        and not c.execute("SELECT 1 FROM final_claim WHERE work=?", (work,)).fetchone()
        and not c.execute(
            "SELECT 1 FROM review_events WHERE kind='final_review' "
            "AND json_extract(data,'$.work')=?",
            (work,),
        ).fetchone()
    ):
        c.execute("DELETE FROM work_review WHERE work=?", (work,))


def registration_changed(c, work, removed):
    """Retire an allowance with its old membership, even across a remove and re-add, and keep
    the separate rounds of each pull request that left."""
    from . import final_review, review_limit

    row = state(c, work)
    if row and "removed" not in row:
        if row["phase"] != "running":
            c.execute(
                """UPDATE work_review SET request=?,membership=?,token='',phase='obsolete',
                       verdict='',granted='',rounds=? WHERE work=?""",
                (
                    uuid.uuid4().hex,
                    membership(c, work)[1],
                    review_limit.carried(decision(row)),
                    work,
                ),
            )
        return
    if not row and not removed:
        return
    since = review_limit.since(c, work)
    refs, stamp = membership(c, work)
    gone = {p: v for p, v in (row["removed"] if row else {}).items() if p not in refs}
    for pull in removed - set(refs):
        limit = legacy_limit(c, pull, since)
        if used := review_limit.carried(limit):
            text = None if unread(limit) else final_review.full_text(c, pull, limit)
            gone[pull] = (used, text)
    if not gone:
        return
    c.execute(
        """INSERT OR REPLACE INTO work_review
           (work,membership,inputs,request,token,phase,rounds,granted,verdict,findings,began)
           VALUES(?,?,?,?,'','obsolete',0,'','','',?)""",
        (work, stamp, json.dumps({"inputs": {}, "removed": gone}), uuid.uuid4().hex, since),
    )


def head_identity(inputs):
    return {
        p: [i["state"], i.get("head", "") if i["state"] != "CLOSED" else ""]
        for p, i in inputs.items()
    }


def stored_inputs(row):
    """Legacy rows can have an empty object without a participant map."""
    return json.loads(row["inputs"]).get("inputs") or {}


def granted_for(row):
    stored = json.loads(row["inputs"])
    return stored.get("granted_for") or head_identity(stored.get("inputs") or {})


def retire_grant(c, work, heads):
    """End an unused permission once the commits it covers changed: the stop is the owner's
    again, with its findings."""
    row = state(c, work)
    if row and decision(row).can_repeat and granted_for(row) != heads:
        c.execute("UPDATE work_review SET granted='',phase='obsolete' WHERE work=?", (work,))


def owner_limit(row, heads):
    """The stop as shown for the live ``heads``: a permission given before #5670 covers only
    the heads it was given for."""
    from dataclasses import replace

    limit = decision(row)
    return replace(
        limit,
        request=fingerprint([row["work"], row["membership"], row["request"], heads]),
        granted=limit.granted and granted_for(row) == heads,
    )


@dataclass(frozen=True)
class Members:
    refs: tuple[str, ...]
    revision: str
    settled: tuple[str, ...] = ()

    def __iter__(self):
        return iter(self.refs)


def opened(inputs):
    return {p: i for p, i in inputs.items() if i["state"] == "OPEN"}


def matches(c, group):
    work = group["work"]
    row = state(c, work)
    if not row or row["request"] != group["request"]:
        return False
    stored = json.loads(row["inputs"])
    if not stored.get("inputs") or any(group.get(k) != v for k, v in stored.items()):
        return False
    if membership(c, work)[1] != group["membership"]:
        return False
    # A running request already passed admission. Only a recorded repeat may
    # reuse its exact pre-upgrade completion at a new admission.
    if row["phase"] == "running":
        return True
    for pull, seq in stored["checklists"].items():
        bound = stored.get("legacy", {}).get(pull)
        if bound and bound != checklist_scope(c, pull, work):
            return False
        legacy = seq if bound else None
        if checklist_seq(c, work, pull, stored["inputs"][pull]["head"], legacy=legacy) != seq:
            return False
    return True


def event(c, group, pull, kind, token, at, **extra):
    item = group["inputs"][pull]
    data = dict(
        request=token,
        digest=item["digest"],
        work_request=group["request"],
        members={ref: m["head"] for ref, m in opened(group["inputs"]).items()},
        **extra,
    )
    c.execute(
        "INSERT INTO review_events(pull,head,at,kind,key,data) VALUES(?,?,?,?,?,?)",
        (pull, item["head"], at, kind, f"work-review:{token}:{kind}:{pull}", json.dumps(data)),
    )


def dispatch(c, group, token, lead, now, recipient=None):
    if lead not in opened(group["inputs"]) or not matches(c, group):
        return False
    work = group["work"]
    row = state(c, work)
    if row["phase"] != "waiting" or decision(row).needs_grant:
        return False
    for pull in group["inputs"]:
        if c.execute(
            "SELECT 1 FROM review_events WHERE pull=? AND kind='dispatch'", (pull,)
        ).fetchone():
            return False
        if c.execute("SELECT 1 FROM review_merge WHERE pull=?", (pull,)).fetchone():
            return False
        if c.execute(
            """SELECT 1 FROM review_attempt WHERE target=? AND token!=?
            AND status IN ('dispatching','running','stopped')""",
            (pull, token),
        ).fetchone():
            return False
    if (
        recipient
        and not c.execute(
            "SELECT 1 FROM work_review_recipient WHERE request=?", (group["request"],)
        ).fetchone()
    ):
        target = recipient(group)
        if not target:
            return False
        chat, ids = target
        c.execute(
            "INSERT INTO work_review_recipient VALUES(?,?,?)",
            (group["request"], chat, json.dumps(ids)),
        )
    c.execute("UPDATE work_review SET phase='running',token=? WHERE work=?", (token, work))
    for pull in opened(group["inputs"]):
        if pull != lead:
            c.execute(
                """UPDATE review_attempt SET status='cancelled' WHERE target=? AND head=?
                       AND status='waiting' AND json_extract(context,'$.work')=?""",
                (pull, group["inputs"][pull]["head"], work),
            )
            event(c, group, pull, "asked", token, now)
    return True


def complete(c, group, token, report, current, now):
    """A stopped runner cannot answer for its retry, even for an identical diff."""
    from . import review_history as rh
    from . import review_limit

    work = group["work"]
    row = state(c, work)
    if not row or row["phase"] != "running" or row["token"] != token:
        return
    valid = current and matches(c, group)
    findings = str(report.get("findings") or "")
    verdict = rh.PASS if report.get("verdict") == "pass" else rh.CHANGES
    rounds = row["rounds"] + 1
    if not valid:  # What a pass leaves holds for a change during the review too (#5671).
        rounds = review_limit.carried(review_limit.Decision(count=rounds, kind=verdict))
    if valid:
        for pull in opened(group["inputs"]):
            if verdict != rh.PASS:
                event(c, group, pull, rh.FINDINGS, token, now, text=findings[: rh.FINDINGS_LIMIT])
            event(c, group, pull, verdict, token, now, text=findings[: rh.FINDINGS_LIMIT])
    c.execute(
        """UPDATE work_review SET phase=?,rounds=?,verdict=?,findings=?,request=?,
                 membership=?,granted='' WHERE work=?""",
        (
            "done" if valid else "obsolete",
            rounds,
            verdict if valid else "",
            findings if valid else row["findings"],
            row["request"] if valid else uuid.uuid4().hex,
            membership(c, work)[1],
            work,
        ),
    )
    target = c.execute(
        "SELECT chat, waits FROM work_review_recipient WHERE request=?", (group["request"],)
    ).fetchone()
    payload = dict(
        chat=target[0] if target else "",
        waits=json.loads(target[1]) if target else [],
        inputs=group["inputs"],
        at=now,
        valid=valid,
        verdict=verdict,
        findings=findings,
    )
    c.execute(
        "INSERT INTO work_review_notice(token,work,request,payload) VALUES(?,?,?,?)",
        (token, work, group["request"], json.dumps(payload)),
    )


def allows_merge(c, work, pull, head, authorized, light, members=None):
    row = state(c, work)
    from . import review_authority, review_history

    if not row:
        refs = membership(c, work)[0]
        if len(refs) <= 1:
            return True
        from . import light_review

        if not light:
            return False
        for ref in refs:
            if isinstance(members, Members) and ref != pull and ref in members.settled:
                continue
            saved = c.execute("SELECT record FROM light_review WHERE pull=?", (ref,)).fetchone()
            if not saved:
                return False
            record = json.loads(saved[0])
            latest = head if ref == pull else light_review.newest_head(record)
            reviewed = any(
                e.kind in review_history.VERDICTS or e.kind == review_history.ASKED
                for e in review_authority.history(c, ref)
            )
            if not light_review.light_head(record, latest, reviewed):
                return False
        return True
    inputs = stored_inputs(row)
    member = inputs.get(pull, {})
    for ref, item in opened(inputs).items():
        events = review_authority.history(c, ref)
        if not events and ref != pull:
            # Merge reconciliation archives a merged sibling's history.
            continue
        verdict = review_history.standing_verdict(review_history.at_head(events, item["head"]))
        if (
            not review_history.passed(verdict)
            or verdict.data.get("request") != row["token"]
            or any(e.kind in ("dispatch", "diff_changed") for e in events)
        ):
            return False
    return bool(
        row["phase"] == "done"
        and row["verdict"] == "pass"
        and membership(c, work)[1] == row["membership"]
        and member.get("head") == head
        and authorized
        and authorized.data.get("request") == row["token"]
    )
