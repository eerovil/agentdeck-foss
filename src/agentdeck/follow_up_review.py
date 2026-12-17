"""Proof that the previous reviews belong entirely to an earlier, landed change."""

import json
import uuid
from collections import Counter
from datetime import datetime


def registrations(c, work, refs):
    """Return original registration times only for an uninterrupted membership.

    Compare the surviving inserts to the revision counters from work_review._triggers.
    A delete, reassignment or chat move leaves extra increments even if the same
    names are back. Check issue chats too: a removed implicit pull has no Work key.
    """
    expected = Counter()
    times = {}
    legs = set()
    for (leg,) in c.execute(
        "SELECT session_key FROM session_issues"
        " WHERE 'github_issue:'||lower(repository)||'#'||number=?",
        (work,),
    ):
        expected[work] += 1
        legs.add(leg)
    marks = ",".join("?" for _ in refs)
    for leg, pull, named, added in c.execute(
        "SELECT session_key,lower(repository)||'#'||number AS pull,lower(work_id),added_at"
        f" FROM session_pull_requests WHERE pull IN ({marks})",
        tuple(refs),
    ):
        if pull in times or (named and named != work):
            return {}
        try:
            times[pull] = datetime.fromisoformat(added)
        except (ValueError, TypeError):
            return {}
        if not times[pull].tzinfo:
            return {}
        expected["pr:" + pull] += 1
        if named:
            expected[work] += 2
        legs.add(leg)
    if times.keys() != set(refs):
        return {}
    chats = set()
    for leg in sorted(legs):
        row = c.execute("SELECT chat_id FROM chat_legs WHERE session_key=?", (leg,)).fetchone()
        chats.add(row[0] if row else leg)
    for chat in chats:
        expected["chat:" + chat] = 0
        for (leg,) in c.execute("SELECT session_key FROM chat_legs WHERE chat_id=?", (chat,)):
            legs.add(leg)
            expected["chat:" + chat] += 1
            expected["leg:" + leg] += 1
    for leg in legs:
        expected["leg:" + leg] += c.execute(
            "SELECT (SELECT count(*) FROM session_issues WHERE session_key=?) +"
            " (SELECT count(*) FROM session_pull_requests WHERE session_key=? AND work_id='')",
            (leg, leg),
        ).fetchone()[0]
    for key, count in expected.items():
        row = c.execute(
            "SELECT revision FROM work_review_revision WHERE object=?", (key,)
        ).fetchone()
        if (row[0] if row else 0) != count:
            return {}
    return times


def boundary(c, work, inputs):
    """Prove the old group landed before the first new member joined.

    Use raw remote facts. A routing override of stale OPEN data cannot prove
    which head landed. The caller must still match each head to a review pass.
    """
    prior = {ref for ref, item in inputs.items() if item["state"] == "MERGED"}
    if not prior or len(prior) == len(inputs):
        return None
    if any(item["state"] not in ("MERGED", "OPEN") for item in inputs.values()):
        return None
    times = registrations(c, work, inputs)
    if not times:
        return None
    first = min(times[p] for p in times.keys() - prior)
    observed = {}
    for ref, base, at in c.execute(
        "SELECT pull,base,merged_at FROM work_merged_pulls WHERE work_id=?", (work,)
    ):
        if ref not in prior or not base or base != inputs[ref].get("base"):
            return None
        try:
            merged = datetime.fromisoformat(at)
        except (ValueError, TypeError):
            return None
        if not merged.tzinfo or not times[ref] < merged < first:
            return None
        observed[ref] = merged.timestamp()
    return observed if observed.keys() == prior else None


def renew(c, work, prior, inputs):
    """Retire only rounds proved to belong to the previous group, once per handover."""
    from . import final_review, review_limit, work_review

    if (
        not prior
        or not prior["rounds"]
        or prior["granted"]
        or "removed" in prior
        or prior["phase"] == "running"
        or len(inputs) < 2
        or any(not item.get("head") or not item.get("base") for item in inputs.values())
        or not any(item["state"] == "MERGED" for item in inputs.values())
    ):
        return
    row = work_review.state(c, work)
    if row != prior or work_review.membership(c, work) != (
        tuple(sorted(inputs)),
        row["membership"],
    ):
        return
    stored = work_review.stored_inputs(row)
    if not stored or not stored.keys() <= inputs.keys():
        return
    merged = boundary(c, work, inputs)
    if (
        not merged
        or c.execute(
            "SELECT 1 FROM final_claim WHERE work=? UNION ALL "
            "SELECT 1 FROM shipped_heads WHERE work=?",
            (work, work.removeprefix("github_issue:")),
        ).fetchone()
    ):
        return
    managed = c.execute("SELECT 1 FROM sqlite_master WHERE name='review_attempt'").fetchone()
    limit = work_review.decision(row)
    for ref, item in inputs.items():
        if c.execute("SELECT 1 FROM review_merge WHERE pull=?", (ref,)).fetchone() or (
            managed and review_limit.outstanding(c, ref)
        ):
            return
        task = final_review.current(review_limit.history(c, ref), limit)
        if task and (not task.get("incomplete") or task.get("report") or task.get("grant")):
            return
        if (
            ref in merged
            and ref in stored
            and any(stored[ref].get(k) != item.get(k) for k in ("head", "base"))
        ):
            return

    # A joint verdict counts once, even when it covered several repositories.
    # Superseded attempts also spent a round. A later valid pass must cover them.
    joint = separate = 0
    last = {}
    later = []
    for (payload,) in c.execute(
        "SELECT payload FROM work_review_notice WHERE work=? ORDER BY rowid", (work,)
    ):
        notice = json.loads(payload)
        if notice["at"] < row["began"]:
            continue
        members = work_review.opened(notice["inputs"])
        if not members or not members.keys() <= inputs.keys():
            return
        if members.keys() <= merged.keys():
            joint += 1
            if later:
                return
            for ref in members:
                last[ref] = notice
        elif members.keys().isdisjoint(merged):
            if notice["at"] <= max(merged.values()):
                return
            later.append(notice)
        else:
            return
    if len(later) >= row["rounds"]:
        return
    for ref, item in inputs.items():
        earlier = work_review.legacy_limit(c, ref, row["began"])
        if ref not in merged:
            if earlier.count > len(later) or earlier.pending:
                return
        elif ref in last:
            proof = last[ref]
            if (
                not proof["valid"]
                or proof["verdict"] != "pass"
                or proof["at"] >= merged[ref]
                or any(proof["inputs"][ref].get(k) != item.get(k) for k in ("head", "base"))
            ):
                return
        elif (
            not earlier.passed_head
            or earlier.passed_head != item.get("head")
            or earlier.pending
            or earlier.passed_at >= merged[ref]
        ):
            return
        else:
            separate = max(separate, earlier.count)
    if joint + separate + len(later) < row["rounds"]:
        return
    # Preserve a follow-up's own request and answers. With none, rotate the request:
    # old incomplete offers and callbacks can no longer match. Waiting attempts
    # collect a fresh group on launch, so they need no replacement or second send.
    if later:
        c.execute("UPDATE work_review SET rounds=? WHERE work=?", (len(later), work))
    else:
        c.execute(
            "UPDATE work_review SET rounds=0,request=?,token='',phase='obsolete',"
            "verdict='',findings='' WHERE work=?",
            (uuid.uuid4().hex, work),
        )
