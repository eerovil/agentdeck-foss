"""One final preparation per capped request. Never create a reusable review pass."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from . import review_history as rh
from . import review_limit as rl

STATE = "final_review"
#: Who approved a final offer that the project's release rule merges by itself (#5738).
DECK = "deck"
WAITING = "Waiting for final checks or owner approval"
HELD = "Held by owner"
CUT = "(Cut here: the findings are longer than this.)"
UNREADABLE = "Full review text unavailable. Open a new pull request or merge on GitHub"
#: ``final_claim.action`` of an approved pull request that has not merged yet.
APPROVED = "approved"
UNTESTED = "Fresh verification required"
UNTESTED_CI = "Fresh CI required"
#: What ``missing`` names: the tests a pull request needs and has no counting run of (#5724).
CI = "ci"
JOB = "job"
NO_FINDINGS = (
    "The Work's reviews left no findings that fit its current commits, so no reviewer has"
    " accepted them. Report that as an open item."
)


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


@contextmanager
def write(pool):
    with pool.write() as c:
        yield c
        changed = c.total_changes
    if changed and getattr(pool, "publish", None):
        pool.publish()


def save(c, pull, head, data, kind=STATE):
    key = kind + ":" + uuid.uuid4().hex
    c.execute(
        "INSERT INTO review_events(pull,head,at,kind,key,data) VALUES(?,?,?,?,?,?)",
        (pull, head, time.time(), kind, key, json.dumps(data)),
    )
    return key


def recovering(pool):
    """Include a receipt that committed just before losing the release timer."""
    from . import work_review

    with pool.write() as c:
        pulls = [
            r[0]
            for r in c.execute(
                # A reopened pull request holds its earlier rounds in one ``ARCHIVE`` row.
                "SELECT DISTINCT pull FROM review_events "
                "WHERE kind IN ('changes','findings','final_review',?)",
                (rl.ARCHIVE,),
            )
        ]
        result = set()
        for pull in pulls:
            history = rl.history(c, pull)
            limit = rl.decision(history)
            if limit.stopped or current(history, limit):
                result.add(pull)
        shared = [work for (work,) in c.execute("SELECT work FROM work_review")]
        shared += [work for work, _ in work_review.legacy_holds(c)]
        for work in shared:
            row = stop_of(c, work)
            if row and work_review.decision(row).stopped:
                result.update(work_review.membership(c, work)[0])
        return result


def current(events, limit):
    return next(
        (
            e.data
            for e in reversed(events)
            if e.kind == STATE and e.data["request"] == limit.request
        ),
        {},
    )


def asked_at(events, state):
    """When the agent was first given the findings of ``state``; later test runs count (#5724).

    Not the report's time: a run started just before the report, or by the push itself, tests the
    same commit. Each new head stores a new task, so the first one with these findings decides,
    counted from the last time they replaced others or came back after one more allowed review.
    Read from the stored tasks, so it also holds for a report made before this rule."""

    def asked(data):
        return data.get("work"), data.get("source"), data.get("grant") or ""

    since, last = float("inf"), None
    for e in events:
        if e.kind != STATE or asked(e.data) == last:
            continue
        last = asked(e.data)
        if last == asked(state):
            since = e.at
    return since


def content(text):
    text = rh.strip_round_stamps(text).strip()
    if text.startswith(("/claude ", "/claude\n")):
        text = text.removeprefix("/claude").strip()
    return text


def source(events, limit):
    # Both receipt routes remove their transport stamp. Never clip the content used for consent.
    if limit.shared:
        # One review, or several joined ones, with no text for a single pull request.
        return [content(limit.findings) or NO_FINDINGS]
    bodies = {}
    for e in events:
        if e.kind == rl.ARCHIVE:
            for body in source([rh.ReviewEvent(**v) for v in e.data["events"]], limit):
                bodies[body] = None
            continue
        if e.kind not in rh.VERDICTS or not e.data.get("text"):
            continue
        if e.data.get("request") != limit.request:
            continue
        bodies[content(e.data.get("full_text") or e.data["text"])] = None
    # An answer from before requests had ids (#5678): the limit matched it to its ask.
    bodies.update(dict.fromkeys(content(text) for text in limit.texts))
    # A recovered full copy supersedes its earlier display-only receipt.
    for text in list(bodies):
        clipped = rh.clip_findings(text)
        if clipped != text:
            bodies.pop(clipped, None)
    return list(bodies)


def unreadable(texts):
    """Whether nobody could read the whole review in ``texts``, so no choice rests on it."""
    texts = [content(text) for text in texts]
    return not texts or any(text in ("", NO_FINDINGS) or CUT in text for text in texts)


def identity(events, limit):
    return digest(source(events, limit))


def stop_of(c, work):
    """The one review row that decides a Work with several pull requests, or ``None``."""
    from . import work_review

    return work_review.state(c, work) or work_review.legacy_hold(c, work)


def read(c, work, ref):
    from . import work_review

    events = rl.history(c, ref)
    row = stop_of(c, work)
    limit = work_review.decision(row) if row else rl.decision(events, rl.since(c, work))
    return limit, current(events, limit), events


def member(c, work, ref):
    """Whether one limit decides ``ref``: its own when alone in the Work, else the shared."""
    from . import work_review

    refs = work_review.membership(c, work)[0]
    return ref in refs and (len(refs) == 1 or bool(stop_of(c, work)))


def full_text(c, ref, limit):
    return "\n\n".join(filter(None, source(rl.history(c, ref), limit))) or limit.findings


def frozen(c, work):
    """Separate older stops as the Work's one stop, with their whole review text, or ``None``.
    Stored with the owner's first task, so from then on only that choice ends it (#5671)."""
    from . import work_review

    if (stored := work_review.state(c, work)) and "removed" not in stored:
        return None
    row = stored or work_review.legacy_hold(c, work)
    if not row:
        return None
    texts = {}
    refs = work_review.membership(c, work)[0]
    done = work_review.spent(c, work, refs)
    for ref in refs:
        if ref not in done:
            texts[full_text(c, ref, work_review.legacy_limit(c, ref, row["began"]))] = None
    texts.update((text, None) for _, text in row["removed"].values() if text)
    findings = "\n\n".join(filter(None, texts)) or row["findings"]
    return dict(row, findings=findings, inputs=json.dumps({"inputs": {}, "asked": True}))


def freeze(c, row):
    c.execute(
        """INSERT OR REPLACE INTO work_review
        (work,membership,inputs,request,token,phase,rounds,granted,verdict,findings,began)
        VALUES(:work,:membership,:inputs,:request,:token,:phase,:rounds,:granted,
               :verdict,:findings,:began)""",
        row,
    )


def renew(pool, work, opened):
    """Give the follow-up of a settled stop its own two reviews (#5670), once every pull
    request of that decision has landed."""
    from . import work_review

    with write(pool) as c:
        row = work_review.state(c, work)
        if not row or not row["rounds"] or "removed" in row:
            return
        limit = work_review.decision(row)
        if limit.pending or limit.kind == rh.PASS:
            return
        done = work_review.settled(c, work)
        if not done or limit.granted:
            return
        decided = c.execute(
            "SELECT members FROM final_claim WHERE work=? ORDER BY rowid DESC LIMIT 1", (work,)
        ).fetchone()
        members = json.loads(decided[0]) if decided else {}
        # Closed unmerged, or merged at another commit, is not what the owner decided.
        if any(item["state"] == "OPEN" and ref not in done for ref, item in members.items()):
            return
        if any(
            members.get(ref, {}).get("state") == "OPEN"
            or current(rl.history(c, ref), limit).get("report")
            for ref in opened
        ):
            return
        # A review finished since then is the follow-up's own and counts.
        last = [
            json.loads(p)["at"]
            for (p,) in c.execute("SELECT payload FROM work_review_notice WHERE work=?", (work,))
        ]
        last += [
            e.at
            for ref in opened
            for e in rl.history(c, ref)
            if ref not in done and e.kind in rh.VERDICTS
        ]
        if max(done.values()) > max(last, default=0):
            c.execute(
                "UPDATE work_review SET rounds=0,request=?,token='',phase='obsolete',"
                "verdict='',findings='',granted='' WHERE work=?",
                (uuid.uuid4().hex, work),
            )


def active(c, work, ref, generation):
    limit, state, events = read(c, work, ref)
    if (
        not state
        or not member(c, work, ref)
        or state["work"] != work
        or state["generation"] != generation
        or limit.pending
        or limit.reserved
        or state["grant"] != limit.granted
        or not (limit.stopped or limit.can_repeat)
        or state["source"] != identity(events, limit)
    ):
        return {}
    return state


def prepare(pool, work, pull, opened=(), revision=""):
    """The owner's task for the stop on ``pull``. ``revision`` is the registrations ``opened``
    was read for: a stop made on others is never stored."""
    from . import work_review

    ref = pull.ref
    with write(pool) as c:
        if not member(c, work, ref):
            return {}
        if revision and work_review.membership(c, work)[1] != revision:
            return {}
        stop = None
        limit, old, events = read(c, work, ref)
        if limit.shared:
            managed = c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='review_attempt'"
            ).fetchone()
            if not limit.stopped or (
                managed and any(rl.outstanding(c, r) for r in work_review.membership(c, work)[0])
            ):
                return {}
            if not work_review.state(c, work) and not any(
                work_review.legacy_limit(c, r, rl.since(c, work)).kind
                in (rh.CHANGES, rh.FINDINGS, rh.ESCALATED)
                for r in opened or (ref,)
            ):
                return {}  # Only closed pull requests stopped it: no open finding to decide on.
            row = stop_of(c, work)
            if set(row.get("lost", ())) & {*(opened or (ref,)), *row.get("removed", ())}:
                return {}  # A readable sibling cannot say what the lost review required.
            if stop := frozen(c, work):
                limit = work_review.decision(stop)
        if limit.kind not in (rh.CHANGES, rh.FINDINGS) or limit.pending or limit.reserved:
            return {}
        if not limit.stopped and not (old and limit.can_repeat):
            return {}
        if (
            limit.kind == rh.FINDINGS
            and c.execute("SELECT 1 FROM sqlite_master WHERE name='review_attempt'").fetchone()
            and rl.outstanding(c, ref)
        ):
            return {}
        texts = source(events, limit)
        identity = digest(texts)
        incomplete = not limit.granted and unreadable(texts)
        if stop and not incomplete:  # Nobody is asked on a cut text: a merge still clears it.
            freeze(c, stop)
        if (
            old
            and old["work"] == work
            and old["source"] == identity
            and old["grant"] == limit.granted
            and (not old.get("head") or old["head"] == pull.head)
        ):
            return old
        state = dict(
            work=work,
            request=limit.request,
            generation=uuid.uuid4().hex,
            grant=limit.granted,
            source=identity,
            ref=ref,
            original=limit.head or pull.head,
            status=UNREADABLE if incomplete else "Preparing final fixes",
            incomplete=incomplete,
            # The owner's hold is their word on this stopped review, not on one report (#5738).
            hold=bool(
                old and old["work"] == work and old["request"] == limit.request and held(old)
            ),
        )
        save(c, ref, state["original"], state)
        return state


def held(row):
    """Whether the owner holds this review: no later report or commit undoes it (#5738)."""
    return row.get("decision") == "decline" or bool(row.get("hold"))


def clear(rows):
    """Whether one offer stands with every finding fixed, none open and nothing decided: the
    Work then follows the rules of a passed review (#5738). Only a report whose agent vouched
    that it is ``complete`` counts; any other is the owner's to decide."""
    return bool(rows) and all(
        row.get("offer")
        and row["offer"] == rows[0].get("offer")
        and row.get("complete")
        and not (row["open"] or row.get("decision") or held(row))
        for row in rows
    )


def notice(state):
    ref = state["ref"]
    key = state["generation"]
    return (
        f"AgentDeck: read the current review task for {ref} with GET "
        f"$AGENTDECK_URL/api/sessions/<session-key>/final-review?"
        f"pull={ref.replace('#', '%23')}&generation={key}. "
        "Follow only the returned instructions. A superseded task needs no action."
    )


PROPOSAL_HELP = (
    "Only for a design wholly unimplemented on this head, include on action=checked "
    'unimplemented={"<issue comment URL>":{"id":"1","sha256":"<hex>"}} using its open '
    "finding ID. Inspect the exact GitHub comment body and hash it with "
    "`gh api repos/OWNER/REPO/issues/comments/NUMBER | jq -j .body | sha256sum`. "
    "Never exclude partial or implemented designs or start another review."
)


def proposals(c, work, ref, body):
    """Bind the agent's judgement to open items of this report, never a caller's list."""
    state = active(c, work, ref, body.get("generation"))
    items = body["unimplemented"]
    if not state.get("report") or state["report"] != body.get("report"):
        return None
    if not isinstance(items, dict) or not items:
        return None
    ids = {item["id"].strip() for item in state["open"]}
    result = {}
    for url, item in items.items():
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "sha256"}
            or not isinstance(item["id"], str)
            or item["id"] not in ids
            or not isinstance(item["sha256"], str)
        ):
            return None
        result[url] = item["sha256"]
    return result


def task(c, work, ref, generation):
    state = active(c, work, ref, generation)
    if not state or state["incomplete"]:
        return {"error": "Superseded task or incomplete review text"}
    limit, _, events = read(c, work, ref)
    common = (
        "Recheck this GET before pushing or submitting. Stop if superseded. "
        "Use draft before changes and mark ready after pushing. "
        "POST to this same session's /final-review with JSON pull, generation, head (full SHA)"
    )
    if state["grant"]:
        instructions = (
            "The owner allowed one more review. Address the findings and respect owner decisions. "
            + common
            + " and action=acknowledge before requesting that review. "
            "Complete the normal checklist and request review explicitly if unchanged."
        )
    else:
        instructions = (
            "Last review. Do not start another review or call review-accepted. "
            "Fix only small items you judge safe without review. Account for every finding. "
            + common
            + ", action=report, fixed=[{id,description}], open=[{id,description,reason,risk}] "
            "(plain language, unique string IDs, explicit empty lists), complete=true once every "
            "finding of the review is in a report of this Work (leave it out when unsure). "
            "With nothing open and complete=true the Work follows its project's normal release "
            "rules, as after a passed review: no one reviews the fixes or is asked about them. "
            "So list as open whatever you are unsure of or would not ship without a review. "
            "Redo the walkthrough and normal verification even if unchanged. "
            "Submit a verification job with --if-needed on the final commit, or rerun CI if it"
            " last ran before this task. A run on that commit counts if it started after you were"
            " first given these findings, before or after the report. "
            "Skip tests only for review-only repositories. "
            "To revise the report include report=previous report ID and repeat the checklist. "
            "Check the first review's helper receipt. Do not start new helpers. "
            "After the checklist, POST action=checked with pull, generation, head "
            "and report set to the returned report ID. "
            "Do it as soon as the checklist is done: tests may still be running, and you report"
            " them as running. The deck waits for them itself. "
            "With anything left open, the deck asks the owner once the tests are green and the"
            " checklist is confirmed. "
            + PROPOSAL_HELP
        )
        if limit.shared:
            instructions += (
                " This Work's pull requests were reviewed together and every open one needs its"
                " own report. Put each finding on the pull request it is about, and send both"
                " lists empty where none is. If a finding is cut, read the whole review first."
            )
    return dict(instructions=instructions, findings=source(events, limit), **state)


def valid(items, remaining):
    fields = ("id", "description", "reason", "risk") if remaining else ("id", "description")
    return isinstance(items, list) and all(
        isinstance(item, dict)
        and set(item) == set(fields)
        and all(isinstance(v, str) and v.strip() for v in item.values())
        for item in items
    )


def submit(c, work, pull, diff, body):
    ref = pull.ref
    state = active(c, work, ref, body.get("generation"))
    action = body.get("action")
    if (
        not state
        or state["incomplete"]
        or not diff
        or pull.state != "OPEN"
        or pull.draft
        or not pull.head
        or pull.head != body.get("head")
        or state["grant"] != (action == "acknowledge")
    ):
        return {"error": "Superseded task, incomplete evidence or wrong ready commit"}
    if action == "report":
        fixed, left = body.get("fixed"), body.get("open")
        complete = body.get("complete") is True
        if not valid(fixed, False) or not valid(left, True):
            return {"error": "List every fix and remaining finding, including reason and risk"}
        if not (fixed or left) and not read(c, work, ref)[0].shared:
            return {"error": "List every fix and remaining finding, including reason and risk"}
        ids = [item["id"].strip() for item in fixed + left]
        if len(set(ids)) != len(ids):
            return {"error": "Repeated finding ID"}
        if state.get("report"):
            if (
                all(state[k] == body.get(k) for k in ("head", "fixed", "open"))
                and state["diff"] == diff
                and bool(state.get("complete")) == complete
            ):
                return state
            if body.get("report") != state["report"] or state.get("decision") == "approve":
                return {"error": "Stale report"}
        state = {
            **state,
            "head": pull.head,
            "diff": diff,
            "report": uuid.uuid4().hex,
            "after": time.time(),
            "fixed": fixed,
            "open": left,
            "complete": complete,
            "hold": held(state),
            "checked": False,
            "offer": "",
            "decision": "",
            "status": "Waiting for final checks",
        }
    elif action == "checked":
        if (
            not state.get("report")
            or body.get("report") != state["report"]
            or state["head"] != pull.head
            or state["diff"] != diff
        ):
            return {"error": "Report changed"}
        if state["checked"]:
            return state
        state["checked"] = True
    elif action == "acknowledge":
        state.update(head=pull.head, status="Extra review allowed")
    else:
        return {"error": "Unknown action"}
    save(c, ref, pull.head, state)
    return state


@dataclass(frozen=True)
class Approval:
    offer: str
    members: dict
    verdict: object
    landed: tuple = ()


def authorized(c, work, approval, refs):
    from . import work_review

    if set(refs) != set(approval.members):
        return False
    stamp = work_review.membership(c, work)[1]
    for ref, item in approval.members.items():
        if ref in approval.landed:
            if not c.execute(
                "SELECT 1 FROM final_claim WHERE work=? AND pull=? AND offer=? AND action IS NOT ?",
                (work, ref, approval.offer, APPROVED),
            ).fetchone():
                return False
            continue
        if not item.get("generation"):
            continue
        state = active(c, work, ref, item["generation"])
        if (
            not state
            or state.get("decision") != "approve"
            or state.get("offer") != approval.offer
            or state.get("stamp") != stamp
            or state["members"] != approval.members
            or state["report"] != item["report"]
            or not state["checked"]
        ):
            return False
    return True


def decide(pool, work, ref, generation, offer, action, *, by=""):
    """Keep one owner decision on every pull request of the offer, or refuse a stale one.

    ``ship`` is an approval that also keeps, per pull request with open findings, an intent to
    fix them later (#5670): a ``shipped_heads`` row below zero, which counts for nothing until
    ``confirm_shipped`` sees that head merged. Either approval keeps a ``final_claim`` row per
    pull request, so a merge by hand settles it as the deck's own does. ``by`` is the deck
    when the project's release rule approved it, not the owner (``withdraw``)."""
    from . import work_review

    with write(pool) as c:
        stamp = work_review.membership(c, work)[1]
        state = active(c, work, ref, generation)
        if not state or state["grant"] or state.get("decision") in ("approve", action):
            return False
        if not offer or action not in ("approve", "ship", "decline"):
            return False
        if state.get("offer") != offer or set(pool.work_pulls(work)) != set(state["members"]):
            return False
        rows = {}
        for other, item in state["members"].items():
            if "generation" not in item:
                continue
            row = rows[other] = active(c, work, other, item["generation"])
            if not row or row.get("offer") != offer or row.get("decision") == "approve":
                return False
            if row.get("stamp") != stamp:
                return False  # Registered anew since the offer, or an offer that cannot tell.
        if action == "ship" and not any(row["open"] for row in rows.values()):
            return False
        issue = issue_key(work)
        for other, row in rows.items():
            c.execute(
                "DELETE FROM shipped_heads WHERE pull=? AND work=? AND shipped<0", (other, issue)
            )
            if action == "ship" and row["open"]:
                c.execute(
                    "INSERT INTO shipped_heads(pull,head,work,at,shipped) VALUES(?,?,?,?,-1) "
                    "ON CONFLICT(pull,head) DO UPDATE SET work=excluded.work,at=excluded.at,"
                    "shipped=-1 WHERE shipped=0",  # An unfinished older press becomes this one.
                    (other, row["head"].lower(), issue, time.time()),
                )
            decline = action == "decline"
            if not decline:
                c.execute(
                    "INSERT OR IGNORE INTO final_claim VALUES(?,?,?,?,?,?)",
                    (work, other, offer, json.dumps(state["members"]), time.time(), APPROVED),
                )
            row.update(
                decision="decline" if decline else "approve",
                hold=decline,
                by=by,
                offer="" if decline else offer,
                status=HELD
                if decline
                else "All findings fixed, merging"
                if by
                else "Merge approved, fixes to follow"
                if action == "ship"
                else "Merge approved",
            )
            save(c, other, row["head"], row)
        return True


def release(pool, work, states):
    """Approve a ``clear`` offer as the project's own release rule, with no press (#5738)."""
    with pool.write() as c:
        rows = [active(c, work, ref, row["generation"]) for ref, row in states.items()]
    if not clear(rows):
        return None
    first = rows[0]
    args = (first["ref"], first["generation"], first["offer"], "approve")
    if not decide(pool, work, *args, by=DECK):
        return None
    return Approval(first["offer"], first["members"], None)


def withdraw(pool, work, states):
    """Take back the deck's own approval once a person's press is needed after all (#5738):
    the project stopped merging by itself, or its epic cannot be read. The owner's stays."""
    if not any(r.get("by") == DECK and r.get("decision") == "approve" for r in states.values()):
        return states
    with write(pool) as c:
        for ref, row in states.items():
            if active(c, work, ref, row["generation"]) != row or row.get("by") != DECK:
                continue
            c.execute(
                "DELETE FROM final_claim WHERE work=? AND pull=? AND offer=? AND action=?",
                (work, ref, row["offer"], APPROVED),
            )
            row = dict(row, decision="", offer="", by="", status="Waiting for final checks")
            save(c, ref, row["head"], row)
            states = {**states, ref: row}
    return states


def issue_key(work):
    return work.removeprefix("github_issue:").lower()


def confirm_shipped(pool, work, ref, head):
    """Count ``ref``'s approval and kept intent once it merged at that very head, by the deck
    or by hand; a merge of another head leaves them uncounted. ``False`` when an intent waits
    and ``head`` is unknown ("")."""
    with write(pool) as c:
        for offer, members in c.execute(
            "SELECT offer,members FROM final_claim WHERE work=? AND pull=? AND action=?",
            (work, ref, APPROVED),
        ).fetchall():
            if head and json.loads(members)[ref]["head"].lower() == head.lower():
                c.execute(
                    "UPDATE final_claim SET action='hand',started=? "
                    "WHERE work=? AND pull=? AND offer=?",
                    (time.time(), work, ref, offer),
                )
        intent = (ref, issue_key(work))
        if not c.execute(
            "SELECT 1 FROM shipped_heads WHERE pull=? AND work=? AND shipped<0", intent
        ).fetchone():
            return True
        c.execute(
            "UPDATE shipped_heads SET shipped=? WHERE pull=? AND work=? AND shipped<0 AND head=?",
            (time.time(), *intent, head.lower()),
        )
        return bool(head)


def older_stop(pool, work, ref, head=""):
    """Whether the stop on ``ref`` can never get a final review, so Ship now and an acceptance
    told in the chat settle it (#5670): an escalation.
    ``head`` must be the one answered."""
    with pool.write() as c:
        return _older(*read(c, work, ref)[:2], head)


def _older(limit, state, head):
    if state or limit.shared or not limit.stopped or limit.pending or limit.reserved:
        return False
    if limit.kind == "unknown" or (head and head.lower() != limit.head.lower()):
        return False
    return limit.kind == rh.ESCALATED


def decides(c, work, ref, head):
    """Whether only the final review, or a review already allowed, may settle ``ref``'s stop."""
    limit, state, _ = read(c, work, ref)
    return bool(limit.stopped or limit.granted or state) and not _older(limit, state, head)


def accept(pool, work, ref, head, key, data, at):
    """Record an acceptance told in the chat; ``False`` when the final review decides, checked
    in the same write."""
    with write(pool) as c:
        if decides(c, work, ref, head):
            return False
        c.execute(
            "INSERT OR IGNORE INTO review_events(pull,head,at,kind,key,data) VALUES(?,?,?,?,?,?)",
            (ref, head, at, rh.ACCEPTED, key, json.dumps(data)),
        )
        return True


def publish(pool, work, states, members, reason):
    """No offer while any proof is missing. Compare all inputs again under the write lock."""
    from . import work_review

    with write(pool) as c:
        stamp = work_review.membership(c, work)[1]
        if set(pool.work_pulls(work)) != set(members):
            return False
        for ref, row in states.items():
            if active(c, work, ref, row["generation"]) != row:
                return False
        offer = ""
        if not reason:
            first = next(iter(states.values()))
            offer = (
                first.get("offer")
                if all(
                    row.get("members") == members
                    and row.get("offer") == first.get("offer")
                    and row.get("stamp") == stamp
                    for row in states.values()
                )
                else ""
            )
            offer = offer or uuid.uuid4().hex
        if offer and all(
            row.get("decision") == "approve" and row.get("offer") == offer
            for row in states.values()
        ):
            return True
        for ref, row in states.items():
            # A hold outlives new proof; its fresh offer lets the owner still change it.
            hold = held(row)
            change = dict(
                row,
                offer=offer,
                members=members,
                stamp=stamp,
                decision="decline" if hold else "",
                status=reason or (HELD if hold else "Ready for your decision"),
            )
            if change != row:
                save(c, ref, row.get("head", row["original"]), change)
        return False


async def unchanged(service, pull, state, diffs=None):
    """Whether the diff is the report's. A GitHub read: one look shares it in ``diffs``."""
    diffs = {} if diffs is None else diffs
    if pull.ref not in diffs:
        diffs[pull.ref] = await service.ports.digest(pull.ref, pull.head)
    return diffs[pull.ref] == state["diff"]


async def proof(service, work, policy, pull, state=None, diffs=None):
    after = 0
    if state:
        with service.final_pool.write() as c:
            after = asked_at(rl.history(c, pull.ref), state)
    checklist = "" if not state or state.get("checked") else "Waiting for final checklist"
    if state and not await unchanged(service, pull, state, diffs):
        return "", "Final diff changed or unreadable"
    if pull.checks == "red":
        # In any repository, also after a sibling merged: the deck merges nothing red, so the
        # choice or approval goes and comes back for the owner once they are green (#5678).
        return "", f"{pull.ref}'s checks are red at {pull.head[:12]}"
    if pull.repository in policy.review_only:
        return "review-only", checklist
    evidence, reason, _ = await runs(service, work, policy, pull, after)
    return ("", reason) if reason else (digest(evidence), checklist)


async def runs(service, work, policy, pull, after):
    """The evidence of every test ``pull`` needs, the first reason it is not proof yet, and the
    tests no run of which counts: started after ``after`` on this commit."""
    from .poller_engine.verification import verification_at

    evidence, reasons, absent = [], [], []
    if pull.repository in policy.github_checks or pull.repository in policy.checks_required:
        if pull.checks == "pending":
            reasons.append(f"{pull.ref}'s checks are pending at {pull.head[:12]}")
        elif not pull.ci_id or pull.checks != "green" or (after and (pull.ci_since or 0) <= after):
            reasons.append(UNTESTED_CI)
            absent.append(CI)
        else:
            evidence.append(pull.ci_id)
    if pull.repository not in policy.github_checks:
        rows = await service.final_jobs(work)
        job = verification_at(rows, work, pull.head, pull.repository)
        if not job or job.gap or float(job.row.get("submitted_at") or 0) <= after:
            reasons.append(UNTESTED)
            absent.append(JOB)
        elif job.status != "green":
            reasons.append("Final tests " + job.status)
            if job.status == "failed":
                absent = []  # It needs a fix, so a new commit: no other run of this one.
        else:
            evidence.append(job.row["id"])
    return evidence, reasons[0] if reasons else "", absent


async def missing(service, work, policy, pull, state, told=()):
    """The tests to ask the agent to start for a done report and checklist, whatever holds the
    Work's other pull requests; none while this commit is to be replaced or is red. ``told`` is
    what was asked already. The diff is a GitHub read, so only something new to ask reads it."""
    if (
        not state.get("checked")
        or pull.state != "OPEN"
        or not mergeable(pull)
        or pull.checks == "red"
        or pull.repository in policy.review_only
    ):
        return []
    try:
        with service.final_pool.write() as c:
            after = asked_at(rl.history(c, pull.ref), state)
        absent = (await runs(service, work, policy, pull, after))[2]
        absent = [kind for kind in absent if kind not in told]
        if absent and await service.ports.digest(pull.ref, pull.head) != state["diff"]:
            return []  # It needs a new report first.
        return absent
    except Exception:  # noqa: BLE001 - unread, so not known to be missing: the next look asks
        return []


async def unconfirmed(service, work, policy, pull, state, diffs=None):
    """Whether only the agent's checklist is missing from a report (#5731): its tests are green,
    or its repository needs none. The diff is a GitHub read, so it comes last."""
    if state.get("checked") or pull.state != "OPEN" or not mergeable(pull) or pull.checks == "red":
        return False
    try:
        if pull.repository not in policy.review_only:
            with service.final_pool.write() as c:
                after = asked_at(rl.history(c, pull.ref), state)
            if (await runs(service, work, policy, pull, after))[1]:
                return False
        return await unchanged(service, pull, state, diffs)
    except Exception:  # noqa: BLE001 - unread is not green: the next look asks again
        return False


def mergeable(pull):
    # ``BLOCKED`` is no reason here (#5670): a rule on who may update the branch makes
    # GitHub say it of every pull request, and ``work_release.merge`` lets GitHub decide.
    return not (
        pull.draft
        or pull.behind_by is None
        or pull.behind
        or pull.mergeable != "MERGEABLE"
        or pull.conflicting
    )


def partial(pool, work, facts):
    """A confirmed sibling merge can finish the same decision even after its history closes."""
    if not any(p.state == "MERGED" for p in facts.values()):
        return None
    with pool.write() as c:
        row = c.execute(
            "SELECT offer,members,started FROM final_claim "
            "WHERE work=? AND action IS NOT ? ORDER BY rowid DESC LIMIT 1",
            (work, APPROVED),
        ).fetchone()
        if not row or row[2] < rl.since(c, work):
            return None
        members = json.loads(row[1])
        if set(members) != set(facts):
            return None
        landed = []
        for ref, p in facts.items():
            previous = members[ref]
            if (previous["head"], previous["base"]) != (p.head, p.base):
                return None
            if previous["state"] == p.state:
                continue
            if p.state != "MERGED" or previous["state"] != "OPEN":
                return None
            landed.append(ref)
        prior = Approval(row[0], members, None, tuple(landed))
        return prior if landed and authorized(c, work, prior, facts) else None


async def ready(service, work, policy, facts, states, reason, prior=None, diffs=None):
    members = {ref: dict(head=p.head, base=p.base, state=p.state) for ref, p in facts.items()}
    for ref, row in states.items():
        members[ref].update(generation=row["generation"], report=row.get("report"))
    if (
        not (reason or prior)
        and states
        and not any(r.get("fixed") or r.get("open") for r in states.values())
    ):
        from . import work_review

        with service.final_pool.write() as c:
            # One already merged on the owner's choice carried the findings of its own report.
            if not work_review.settled(c, work).keys() & facts.keys():
                reason = "The final reports name none of the review's findings"
    if not reason:
        for ref, pull in facts.items():
            if pull.state != "OPEN":
                continue
            if not mergeable(pull):
                reason = f"{ref} needs a current, mergeable branch"
                break
            try:
                evidence, reason = await proof(service, work, policy, pull, states.get(ref), diffs)
            except Exception:  # noqa: BLE001
                reason = "Final verification unreadable"
            if reason:
                break
            members[ref]["proof"] = evidence
            if ref not in states:
                verdict = service._verdict_at(ref, pull.head)
                members[ref]["review"] = verdict.key if verdict else ""
    if (
        prior
        and not reason
        and all(
            ref in prior.landed or member == prior.members[ref] for ref, member in members.items()
        )
    ):
        return prior
    if prior and reason:
        # Part of it merged: a passing wait keeps the owner's choice for the rest, but only
        # while the proof it was given on still stands.
        for ref, pull in facts.items():
            if pull.state != "OPEN":
                continue
            try:
                evidence, gap = await proof(service, work, policy, pull, states.get(ref), diffs)
            except Exception:  # noqa: BLE001
                evidence, gap = "", "Final verification unreadable"
            if gap or evidence != prior.members[ref].get("proof"):
                reason = gap or "Final verification changed"
                break
        else:
            return None
    if states and publish(service.final_pool, work, states, members, reason):
        return Approval(next(iter(states.values()))["offer"], members, None)
    return None


async def proofs_current(service, work, policy, approval):
    for ref, member in approval.members.items():
        if ref in approval.landed or member["state"] != "OPEN":
            continue
        pull = await service.ports.read_pull(ref)
        if not pull or (pull.head, pull.base) != (member["head"], member["base"]):
            return False
        state = None
        if "generation" in member:
            with service.final_pool.write() as c:
                state = active(c, work, ref, member["generation"])
            if not state or state.get("report") != member["report"]:
                return False
        evidence, reason = await proof(service, work, policy, pull, state)
        if reason or evidence != member["proof"]:
            return False
    return True


def claim(c, work, approval, refs, pull, head, base):
    if not authorized(c, work, approval, refs):
        return False
    item = approval.members[pull]
    if (item["head"], item["base"]) != (head, base):
        return False
    for ref, member in approval.members.items():
        if ref in approval.landed:
            continue
        events = rl.history(c, ref)
        if any(
            e.kind == "dispatch" or (e.kind == "diff_changed" and e.head == member["head"])
            for e in events
        ):
            return False
        if "generation" not in member and member["state"] == "OPEN":
            v = rh.standing_verdict(rh.at_head(events, member["head"]))
            if not rh.passed(v) or v.key != member["review"]:
                return False
    action = "final:" + uuid.uuid4().hex
    if c.execute(
        "INSERT INTO final_claim VALUES(?,?,?,?,?,?) ON CONFLICT(work,pull,offer) DO UPDATE "
        "SET started=excluded.started,action=excluded.action WHERE action=?",
        (work, pull, approval.offer, json.dumps(approval.members), time.time(), action, APPROVED),
    ).rowcount:
        return action
    return ""


def needs_fresh(db, work, repository, job):
    """Whether ``job`` started before the agent was given this Work's last findings."""
    if db is None or not work or not repository:
        return False
    rows = db._review_rows(" WHERE kind=? AND pull LIKE ?", (STATE, repository + "#%"), strict=True)
    pulls = {}
    for e in rows:
        if e.pull.partition("#")[0] == repository.lower():
            pulls.setdefault(e.pull, []).append(e)
    started = float(job.get("submitted_at") or 0)
    return any(
        events[-1].data.get("work") == work
        and not events[-1].data.get("grant")
        and asked_at(events, events[-1].data) >= started
        for events in pulls.values()
    )
