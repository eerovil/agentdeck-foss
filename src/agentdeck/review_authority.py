"""Resolve derived review evidence in arrival order, retaining the audit rows."""

import json
from dataclasses import replace

from . import review_history as rh

BARRIERS = ("dispatch", "diff_changed")
HELD = "held_link"
INVALID = "invalid_link"


def latest(events, head, kinds):
    return next((e for e in reversed(events) if e.head == head and e.kind in kinds), None)


def origin(e):
    return e.data.get("on" if e.kind == rh.WAITS else "carried_from") or (
        e.head if e.key.startswith(("minor-fixed:", "no-code-fixed:")) else ""
    )


def derived(e):
    return bool(origin(e) or e.key.startswith("carried:") or e.data.get("proof"))


def proof(e):
    if e.key.startswith("carried:"):
        return "copy"
    if e.data.get("proof"):
        return e.data["proof"]
    if e.kind == rh.WAITS:
        return "wait"
    if e.key.startswith(("minor-fixed:", "no-code-fixed:", "doc-only:")):
        return e.key.partition(":")[0]
    return "answer"


def intervening(events, source, head, parent):
    """Compare starts with the original round, even when its answer arrived late."""
    if source == head:
        return False, False
    start = next(
        (
            e
            for e in reversed(events)
            if e.head == source and e.kind == rh.ASKED and e.seq <= parent.seq
        ),
        parent,
    )
    newer = {e.kind for e in events if e.seq > start.seq}
    return rh.ASKED in newer, "dispatch" in newer


def resolve(events):
    # A source must predate its copy. Walking forward also propagates a broken
    # dependency through a chain, without following a cycle into the future.
    result = []
    asks = {e.head: e for e in events if e.kind == rh.ASKED}
    barriers = {e.head for e in events if e.kind in BARRIERS}
    # A duplicate in an accepted round is not a new verdict. Use the same
    # ordering as the writer, including late arrivals dated before the link.
    direct = [e for e in events if not origin(e)]
    for e in events:
        old = origin(e)
        if not old:
            result.append(e)
            continue
        source = rh.full_head(events, old) or old
        mode = proof(e)
        parent = (
            latest(result, source, (rh.ASKED,))
            if mode in ("wait", "answer")
            else rh.standing_verdict(rh.at_head(result, source))
        )
        invalid = any(asks[h].seq > e.seq for h in (source, e.head) if h in asks)
        held = bool({source, e.head} & barriers)
        if parent:
            superseded, pending = intervening(events, source, e.head, parent)
            invalid |= superseded
            held |= pending
            invalid |= parent.kind == INVALID or parent.key != e.data.get("source_key", parent.key)
            held |= parent.kind == HELD
            if mode not in ("wait", "answer"):
                if source != e.head:
                    later = [r for r in direct if r.head == source and r.seq > e.seq]
                    invalid |= (
                        rh.standing_verdict(rh.at_head(result, source) + later) != parent
                        and not held
                    )
                invalid |= source in asks and asks[source].seq > parent.seq
                if mode == "copy":
                    invalid |= (
                        parent.data.get("digest") or rh.last_digest(rh.at_head(result, source))[1]
                    ) != e.data.get("digest") and parent.data.get("note") != rh.SHIP_NOTE
        else:
            prior = broken(result, source)
            invalid |= bool(prior and prior.kind == INVALID)
            held = True
        if e.kind == "reference":
            e = replace(
                e, kind=e.data["result"], data={**(parent.data if parent else {}), **e.data}
            )
        if invalid or held:
            e = replace(
                e, kind=INVALID if invalid else HELD, data={"source": source, "original": e.kind}
            )
        result.append(e)
    return result


def broken(events, head):
    last = latest(events, head, (*rh.VERDICTS, rh.ASKED, rh.WAITS, HELD, INVALID))
    return last if last and last.kind in (HELD, INVALID) else None


def blocked(events, head):
    last = broken(events, head)
    return last and last.kind == HELD and not latest(events, head, BARRIERS)


def history(c, pull):
    return resolve(
        [
            rh.ReviewEvent(**dict(r, data=json.loads(r["data"])))
            for r in c.execute("SELECT * FROM review_events WHERE pull=? ORDER BY seq", (pull,))
        ]
    )


def reconsider_answer(c, pull, head, kind, key, data):
    """Replace the same answer's undelivered historical projection at normal handoff."""
    delivery = data.get("delivery")
    if not delivery or not data.get("request"):
        return False
    return bool(
        c.execute(
            "UPDATE review_events SET head=?,kind=?,data=? WHERE pull=? AND key=? "
            "AND json_extract(data,'$.historical')=1 AND json_extract(data,'$.request')=? "
            "AND NOT EXISTS (SELECT 1 FROM scheduled_messages WHERE id=?)",
            (head, kind, json.dumps(data), pull, key, data["request"], delivery),
        ).rowcount
    )


def link(pool, pull, head, kind, key, data, at, expected=None, request=None, joint=None):
    """Recheck the derivation after network reads, serialized with dispatch.

    ``joint`` named a Work's joint pass, which went with the old Work review (#5829): a link
    for one is refused."""
    if joint:
        return False
    event = rh.ReviewEvent(pull, head, at, kind, key, data)
    mode = proof(event)
    with pool.write() as c:
        if request:
            row = c.execute(
                "SELECT context FROM review_attempt WHERE token=? AND target=? AND head=? "
                "AND status='waiting'",
                (request["intent"], pull, head),
            ).fetchone()
            if not row or json.loads(row[0]).get("revision") != request.get("revision"):
                return False
        events = history(c, pull)
        source = rh.full_head(events, origin(event)) or origin(event)
        if any(e.kind in BARRIERS and e.head in (source, head) for e in events):
            return False
        ask = latest(events, source, (rh.ASKED,))
        dest = latest(events, head, (rh.ASKED,))
        parent = rh.standing_verdict(rh.at_head(events, source))
        if mode in ("wait", "answer"):
            if data.get("request") and (not ask or ask.data.get("request") != data["request"]):
                return False
            if mode == "answer" and not rh.same_change(events, head, source):
                return False
            parent = ask
        if not parent or expected and expected != parent:
            return False
        if any(intervening(events, source, head, parent)):
            return False
        if mode in ("copy", "wait"):
            if rh.standing_verdict(rh.at_head(events, head)):
                return False
            key += f":{parent.seq}:{dest.seq if dest else 0}"
        elif mode != "answer" and source != head and dest and dest.seq > parent.seq:
            return False
        if mode == "answer":
            # The receipt belongs to the reviewed head. Its destination is
            # only a view of that answer, never a second round's answer.
            original = {k: v for k, v in data.items() if k != "carried_from"}
            if ask.data.get("digest"):
                original.setdefault("digest", ask.data["digest"])
            if not reconsider_answer(c, pull, source, kind, key, original):
                c.execute(
                    "INSERT OR IGNORE INTO review_events(pull,head,at,kind,key,data) "
                    "VALUES(?,?,?,?,?,?)",
                    (pull, source, at, kind, key, json.dumps(original)),
                )
            events = history(c, pull)
            parent = rh.standing_verdict(rh.at_head(events, source))
            if not parent or parent.key != key:
                return True
            mode, key = "copy", f"reference:{parent.seq}:{head}"
        if mode == "copy":
            if parent.data.get("proof") == "copy":
                return False
            digest = (
                data.get("digest")
                or parent.data.get("digest")
                or rh.last_digest(rh.at_head(events, source))[1]
            )
            data = dict(carried_from=source, digest=digest, result=parent.kind)
            kind = "reference"
        data = dict(
            data,
            proof=mode,
            source_key=parent.key,
            source_digest=parent.data.get("digest", ""),
            source_ask=ask.key if ask else "",
            destination_ask=dest.key if dest else "",
        )
        c.execute(
            "INSERT OR IGNORE INTO review_events(pull,head,at,kind,key,data) VALUES(?,?,?,?,?,?)",
            (pull, head, at, kind, key, json.dumps(data)),
        )
        return True
