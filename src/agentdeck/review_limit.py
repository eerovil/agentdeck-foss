"""Owner decisions after two completed code reviews (#5646).

The request, not the commit or the number of comments, identifies a round.
Use only for admission and attention. This history never constitutes merge proof.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime

from . import review_authority
from . import review_history as rh

LIMIT = 2
GRANT = "review_allow"
ARCHIVE = "review_rounds"
TITLE = "Reviews not passed"


@dataclass(frozen=True)
class Decision:
    count: int = 0
    request: str = ""
    head: str = ""
    kind: str = ""
    findings: str = ""
    granted: bool = False
    pending: bool = False
    instruction: str = ""
    exhausted: bool = False
    reserved: bool = False
    shared: bool = False  # the one limit of a Work with several pull requests (#5658)
    texts: tuple = ()  # every whole text its answers left, ``findings`` being the last one's
    passed_head: str = ""  # The answering commit may fix a minor finding on the asked head.
    passed_at: float = 0

    @property
    def defer(self):
        return self.count + self.pending >= LIMIT

    @property
    def holds_merge(self):
        return self.stopped or (self.pending and self.defer)

    @property
    def can_repeat(self):
        return self.granted and not self.pending and not self.exhausted

    @property
    def stopped(self):
        return (
            self.count >= LIMIT
            and not self.granted
            and self.kind in (rh.CHANGES, rh.FINDINGS, rh.ESCALATED, "unknown")
        )

    @property
    def needs_grant(self):
        return self.stopped or (
            self.count >= LIMIT and self.kind == rh.NO_CODE and not self.granted
        )

    @property
    def revision(self):
        return hashlib.sha256(self.request.encode()).hexdigest()


def answer_request(events, head, stamp="", token=""):
    """Match a receipt to an attempt. None means obsolete or ambiguous, "" is legacy."""
    here = rh.at_head(events, head)
    asks = [e for e in here if e.kind in (rh.ASKED, "dispatch")]
    if not asks:
        return ""
    last = max(asks, key=lambda e: e.seq)
    current = last.data.get("request", "")
    if not current:
        return ""
    if token:
        return current if token == current else None
    if stamp:
        for e in here:
            if e.kind == rh.CHAT and e.data.get("round") == stamp:
                return (
                    current
                    if e.seq > last.seq or e.data.get("chat", "") == last.data.get("chat")
                    else None
                )
    return current if len(asks) == 1 and not last.data.get("again") else None


def decision(events, since=0):
    """Match answers to their original ask, even after replay or a base merge."""
    unknown = ""
    rows = []
    for e in events:
        if e.kind == ARCHIVE:
            if e.data.get("unknown") and e.data.get("until", 0) >= since:
                unknown = f"unknown:{e.pull}:{float(since)!r}"
            rows.extend(rh.ReviewEvent(**item) for item in e.data["events"])
        else:
            rows.append(e)
    rows = review_authority.resolve([e for e in rows if e.at >= since])
    grants = {e.data["revision"] for e in rows if e.kind == GRANT}
    if unknown and Decision(request=unknown).revision not in grants:
        return Decision(LIMIT, unknown, kind="unknown")
    asks = {}
    rounds = {}
    latest = ""
    exhausted = reserved = False
    for e in sorted(rows, key=lambda e: (e.at, e.seq)):
        if e.kind in (rh.ASKED, "dispatch"):
            reserved = e.kind == "dispatch"
            exhausted = False
            # Reopening can reuse the original plain ask key after history was cleared.
            latest = asks[e.head] = (
                e.data.get("request") or f"{e.pull}:{e.head}:{e.seq or e.key}:{e.at}"
            )
            rounds[latest] = (e.head, [])
        elif e.key.startswith("closed-no-verdict:") and asks.get(e.head) == latest:
            exhausted = True
        elif e.kind in rh.VERDICTS:
            if e.data.get("proof") == "copy":
                continue
            origin = e.data.get("carried_from") or e.head
            request = asks.get(origin) or asks.get(rh.full_head(rows, origin))
            if e.data.get("request") and e.data["request"] != request:
                continue
            if not request and e.kind in (rh.PASS, rh.ACCEPTED) and latest:
                if e.key.startswith(("minor-fixed:", "no-code-fixed:", "doc-only:")):
                    request = latest
            if request:
                rounds[request][1].append(e)
    completed = [(key, head, answers) for key, (head, answers) in rounds.items() if answers]
    if not completed:
        if unknown:
            return Decision(
                LIMIT,
                unknown,
                kind="unknown",
                granted=True,
                pending=bool(latest) and not exhausted,
                exhausted=exhausted,
                reserved=reserved,
            )
        return Decision(
            pending=bool(latest) and not exhausted, exhausted=exhausted, reserved=reserved
        )
    key, head, answers = completed[-1]
    # A findings message can be delivered after the verdict. Never downgrade it.
    verdict = rh.newest_verdict(e for e in answers if e.kind != rh.FINDINGS)
    text = next((e.data["text"] for e in reversed(answers) if e.data.get("text")), "")
    return Decision(
        len(completed) + (LIMIT if unknown else 0),
        key,
        head,
        verdict.kind if verdict else rh.FINDINGS,
        text,
        hashlib.sha256(key.encode()).hexdigest() in grants,
        latest != key and not exhausted,
        verdict.data.get("resume", "") if verdict else "",
        exhausted,
        reserved,
        passed_head=verdict.head if verdict and verdict.kind == rh.PASS else "",
        passed_at=verdict.at if verdict and verdict.kind == rh.PASS else 0,
        texts=tuple(
            e.data.get("full_text") or e.data["text"] for e in answers if e.data.get("text")
        ),
    )


def final_receipt(limit, history, work):
    """Keep receiving bodies after a capped request's first definitive verdict."""
    if limit.stopped:
        return limit.kind in (rh.CHANGES, rh.FINDINGS)
    return not limit.granted and limit.kind in (rh.PASS, rh.NO_CODE) and any(
        e.data.get("final_evidence") == work and e.data.get("request") == limit.request
        for e in history
    )


def outstanding(c, pull, *, excluding=""):
    """The managed reviewer owns its slot through answer recovery at stop."""
    return c.execute(
        "SELECT 1 FROM review_attempt WHERE target=? AND token!=? AND status IN "
        "('dispatching','running','stopped')",
        (pull, excluding),
    ).fetchone()


def since(c, work):
    row = c.execute("SELECT started_at FROM work_rounds WHERE work_id=?", (work,)).fetchone()
    if not row:
        return 0
    start = datetime.fromisoformat(row[0])
    return (start if start.tzinfo else start.replace(tzinfo=UTC)).timestamp()


def carried(limit):
    """The rounds an earlier result leaves used: a pass always leaves one review for what
    changes after it (#5671), so only a failing one stops the Work."""
    if limit.kind in (rh.PASS, rh.ACCEPTED):
        return min(limit.count, LIMIT - 1)
    return limit.count


def note_landed(c, pull):
    """Mark ``pull``, read live as merged, so its rounds stop counting for its Work (#5671).
    Permanent: a merged pull request never reopens. One never reviewed needs no mark."""
    data = archived(c, pull)
    if data is None:
        if not c.execute("SELECT 1 FROM review_events WHERE pull=?", (pull,)).fetchone():
            return
        data = json.dumps({"events": []})
    saved = json.loads(data)
    if not saved.get("merged"):
        c.execute(
            "INSERT OR REPLACE INTO review_limit_archive VALUES(?,?)",
            (pull, json.dumps(dict(saved, merged=True))),
        )


def landed(c, refs):
    """Those of ``refs`` the deck saw merged. One it has not read yet is left out, and counts."""
    refs = tuple(refs)
    return {
        pull
        for (pull,) in c.execute(
            f"SELECT pull FROM review_limit_archive WHERE pull IN ({','.join('?' * len(refs))})"
            " AND json_extract(data,'$.merged')",
            refs,
        )
    }


def archive(c, pull):
    """Keep the original ordering separately from the short public findings history."""
    merged = bool(landed(c, (pull,)))
    rows = []
    unknown = False
    until = 0
    for seq, head, at, kind, key, data in c.execute(
        "SELECT seq,head,at,kind,key,data FROM review_events WHERE pull=? ORDER BY seq", (pull,)
    ):
        if kind == ARCHIVE:
            previous = json.loads(data)
            rows.extend(previous["events"])
            unknown = previous.get("unknown", False)
            until = previous.get("until", 0)
        elif kind in rh.VERDICTS or kind in (rh.ASKED, "dispatch", GRANT, rh.CHAT):
            rows.append(
                dict(
                    seq=seq, pull=pull, head=head, at=at, kind=kind, key=key, data=json.loads(data)
                )
            )
    if rows or unknown:
        c.execute(
            "INSERT OR REPLACE INTO review_limit_archive VALUES(?,?)",
            (
                pull,
                json.dumps({"events": rows, "unknown": unknown, "until": until, "merged": merged}),
            ),
        )


def restore(c, pull):
    if c.execute("SELECT 1 FROM review_events WHERE pull=? AND kind=?", (pull, ARCHIVE)).fetchone():
        return
    if data := archived(c, pull):
        c.execute(
            "INSERT OR IGNORE INTO review_events(pull,head,at,kind,key,data) VALUES(?,?,?,?,?,?)",
            (pull, "", 0, ARCHIVE, "rounds:" + pull, data),
        )


def archived(c, pull):
    row = c.execute("SELECT data FROM review_limit_archive WHERE pull=?", (pull,)).fetchone()
    if row:
        return row[0]
    until = c.execute("SELECT MAX(at) FROM review_events_kept WHERE pull=?", (pull,)).fetchone()[0]
    if until is not None:
        return json.dumps({"events": [], "unknown": True, "until": until})


def history(c, pull):
    return [
        rh.ReviewEvent(pull, head, at, kind, key, json.loads(data), seq)
        for head, at, kind, key, data, seq in c.execute(
            "SELECT head,at,kind,key,data,seq FROM review_events WHERE pull=? ORDER BY seq", (pull,)
        )
    ]


def settle(c, pull, token, key="", data=None):
    """Promote or release the reservation wherever close/reopen left it."""
    dispatch = "dispatch:" + token
    if key:
        data = dict(data, request=token)
        changed = c.execute(
            "UPDATE review_events SET kind='asked', key=?,data=? WHERE key=?",
            (key, json.dumps(data), dispatch),
        )
    else:
        changed = c.execute("DELETE FROM review_events WHERE key=?", (dispatch,))
    if changed.rowcount:
        return True
    row = c.execute("SELECT data FROM review_limit_archive WHERE pull=?", (pull,)).fetchone()
    if row:
        saved = json.loads(row[0])
        for item in saved["events"]:
            if item["key"] == dispatch:
                if key:
                    item.update(kind=rh.ASKED, key=key, data=data)
                else:
                    saved["events"].remove(item)
                args = (json.dumps(saved), pull)
                c.execute("UPDATE review_limit_archive SET data=? WHERE pull=?", args)
                c.execute(
                    "UPDATE review_events SET data=? WHERE pull=? AND kind=?", (*args, ARCHIVE)
                )
                break
    return False
