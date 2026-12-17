"""Collect the current Work and assemble all its changes for a single reviewer."""

import json
import logging
import uuid

from . import follow_up_review
from .work_review import (
    checklist_scope,
    checklist_seq,
    decision,
    head_identity,
    legacy_hold,
    legacy_limit,
    membership,
    opened,
    removed_sources,
    spent,
    state,
)

log = logging.getLogger(__name__)


def snapshot(c, work, refs):
    from .review_refs import ReviewBusy

    current, stamp = membership(c, work)
    if not stamp or current != tuple(sorted(refs)):
        raise ReviewBusy("Work registrations changed or are incomplete. Refreshing before review.")
    return stamp


async def read_inputs(refs, read, digest):
    from .review_refs import ReviewBusy

    result = {}
    for ref in sorted(refs):
        repo, _, number = ref.partition("#")
        facts = await read(repo, int(number)) or {}
        status = facts.get("state")
        if status == "CLOSED":
            result[ref] = dict(state=status)
            continue
        head, base = facts.get("headRefOid"), facts.get("baseRefName")
        if status not in ("OPEN", "MERGED") or not head or not base:
            raise ReviewBusy(f"Waiting for the current state of {ref}")
        if status == "OPEN" and facts.get("isDraft") is not False:
            raise ReviewBusy(f"Waiting for {ref} to be ready for the Work review")
        value, why = await digest(repo, int(number), head)
        if not value:
            raise ReviewBusy(f"Waiting for {ref}'s diff: {why}")
        result[ref] = dict(state=status, head=head, base=base, digest=value)
    return result


async def live(group, *, merging=False):
    from . import review_refs

    try:
        actual = await read_inputs(
            group["inputs"], review_refs.pull_facts, review_refs.target_digest
        )
    except review_refs.ReviewBusy:
        return False
    for ref, old in group["inputs"].items():
        new = actual[ref]
        if merging and new["state"] == "MERGED" and old["state"] == "OPEN":
            if new["head"] == old["head"] and new["base"] == old["base"]:
                continue
        if new != old:
            return False
    return True


def prepare(c, work, stamp, inputs, strictness, *, repeat=False):
    """Select a logical request. The runner token is assigned only at dispatch."""

    from . import review_limit
    from .review_refs import ReviewBusy

    if snapshot(c, work, inputs) != stamp:
        raise ReviewBusy("Work registration changed during preparation")
    for pull, item in inputs.items():
        if item["state"] == "MERGED":
            review_limit.note_landed(c, pull)
    prior = state(c, work)
    since = review_limit.since(c, work)
    # The pass is cleared with the row below, so what it leaves is counted here (#5671).
    count = review_limit.carried(decision(prior)) if prior else 0
    done_with = () if prior else spent(c, work, inputs)
    checklists, missing = {}, []
    previous = json.loads(prior["inputs"]) if prior and prior["membership"] == stamp else {}
    legacy = {}
    repeating = repeat and previous.get("inputs") == inputs
    for pull, item in inputs.items():
        if not prior and pull not in done_with:
            count = max(count, review_limit.carried(legacy_limit(c, pull, since)))
        if item["state"] != "OPEN":
            continue
        done = checklist_seq(c, work, pull, item["head"])
        if not done and repeating:
            scope = checklist_scope(c, pull, work)
            bound = previous.get("legacy", {}).get(pull)
            if (prior["phase"] == "done" and not bound) or (bound and bound == scope):
                done = checklist_seq(
                    c, work, pull, item["head"], legacy=previous["checklists"][pull]
                )
                legacy[pull] = scope
        if not done:
            missing.append(f"{pull} at {item['head'][:12]}")
        checklists[pull] = done
    if missing:
        # Kept as the hold's reason, so the waiting agent reads what clears it (#5734).
        raise ReviewBusy(
            f"Waiting for the checklist of {' and '.join(missing)}. Its own chat goes through it"
            " and calls `pre-review-done` for it, also when that commit was already reviewed"
        )
    group = dict(
        work=work, membership=stamp, inputs=inputs, checklists=checklists, strictness=strictness
    )
    if legacy:
        group["legacy"] = legacy
    encoded = json.dumps(group, sort_keys=True)
    if prior and prior["phase"] == "running":
        raise ReviewBusy("The Work already has a reviewer")
    if (
        prior
        and prior["inputs"] == encoded
        and prior["phase"] != "obsolete"
        and not (repeat and prior["phase"] == "done")
    ):
        return dict(group, request=prior["request"]), prior["phase"]
    if (
        prior
        and prior["granted"]
        and not prior["token"]
        and prior["membership"] == stamp
        and json.loads(prior["inputs"]).get("granted_for") == head_identity(inputs)
    ):
        # Bind the allowance exactly once. An unchanged retry reuses the encoded group above.
        c.execute(
            "UPDATE work_review SET membership=?, inputs=? WHERE work=?", (stamp, encoded, work)
        )
        return dict(group, request=prior["request"]), "waiting"
    request = uuid.uuid4().hex
    c.execute(
        """INSERT OR REPLACE INTO work_review
        (work,membership,inputs,request,token,phase,rounds,granted,verdict,findings,began)
        VALUES(?,?,?,?,'','waiting',?,'','',?,?)""",
        (work, stamp, encoded, request, count, prior["findings"] if prior else "", since),
    )
    return dict(group, request=request), "waiting"


def refuse_stopped(c, work):
    """Never prepare over the request the owner is deciding on (#5670)."""
    from .review_refs import ReviewBusy

    if (row := state(c, work) or legacy_hold(c, work)) and decision(row).stopped:
        raise ReviewBusy("The Work waits for the owner's decision after two reviews")


async def note_merges(pool, refs, read):
    """Mark what merged unseen, in its own write, so a later refusal keeps it (#5671)."""
    from . import review_limit

    merged = []
    facts = {}
    for ref in sorted(refs):
        repo, _, number = ref.partition("#")
        raw = await read(repo, int(number)) or {}
        facts[ref] = raw
        if raw.get("state") == "MERGED":
            merged.append(ref)
    with pool.write() as c:
        for ref in merged:
            review_limit.note_landed(c, ref)
    return facts


async def collect(manager, work, pull, head, digest, strictness, repeat, *, choice=None):
    """Prepare outside SQLite. Any overlapping launch must win the same claim later."""
    from .review_refs import ReviewBusy

    pool = manager.pool
    if not pool or not pool.work_pulls or work == "github_issue:" + pull:
        return None
    refs = pool.work_pulls(work)
    with pool.write() as c:
        stamp = snapshot(c, work, refs)
        row = state(c, work) or legacy_hold(c, work)
        sources = removed_sources(c, work)
    facts = None
    if row and decision(row).stopped:
        facts = await note_merges(pool, {*refs, *sources}, manager._read_pull)
        with pool.write() as c:
            # A stored stop may belong to a previous group. Wait for the
            # checked heads and diffs before changing it, in prepare's transaction.
            if "removed" in row or not any(i.get("state") == "MERGED" for i in facts.values()):
                refuse_stopped(c, work)
                row = state(c, work)

    if len(refs) == 1 and not row:
        if choice is not None:
            choice["membership"] = stamp
        return None

    async def read(repo, number):
        if facts is not None:
            return facts[f"{repo}#{number}"]
        return await manager._read_pull(repo, number)

    inputs = await read_inputs(refs, read, manager._digest)
    target = opened(inputs).get(pull, {})
    if target.get("head") != head or target.get("digest") != digest:
        raise ReviewBusy("The Work changed during preparation")
    with pool.write() as c:
        follow_up_review.renew(c, work, row, inputs)
        refuse_stopped(c, work)  # Again: a review may have ended during the reads.
        group, phase = prepare(c, work, stamp, inputs, strictness, repeat=repeat)
        limit = decision(state(c, work))
    if limit.needs_grant:
        raise ReviewBusy("The Work needs the owner's permission for another review")
    if phase != "waiting":
        raise ReviewBusy("This Work request has already finished")
    return group


async def repositories(manager, group, lead, path):
    """Use pinned Git objects. No second mutable checkout or working-tree reads."""
    from . import review_refs
    from .review_refs import ReviewBusy

    paths = {lead: path}
    for ref, item in group["inputs"].items():
        if ref == lead or item["state"] == "CLOSED":
            continue
        repo, _, n = ref.partition("#")
        if item["state"] == "MERGED":
            # The target branch may already contain the entire PR. Keep GitHub's
            # original patch, pinned to the same digest and head as preparation.
            patch = []
            digest, _ = await review_refs.target_digest(repo, int(n), item["head"], capture=patch)
            if digest != item["digest"] or not patch or not patch[0].strip():
                raise ReviewBusy(f"Missing merged diff for {ref}")

        root = await manager._root_of(repo, ref)
        base = item["base"]
        code, _ = await manager._git(
            "fetch",
            "-q",
            "origin",
            f"pull/{n}/head",
            f"+refs/heads/{base}:refs/remotes/origin/{base}",
            cwd=root,
        )
        if code:
            raise ReviewBusy(f"Could not read the pinned changes for {ref}")
        paths[ref] = (root, patch[0]) if item["state"] == "MERGED" else root
    return paths


def proven(pool, group):
    """The merged pull requests of ``group`` a reviewer passed at the merged commit, for the
    same patch (#5727). Their history is kept after the merge; a copied pass, one the deck or
    Ship now wrote, or a record that is missing or unreadable proves nothing."""
    from . import review_authority, review_history

    found = set()
    for ref, item in group["inputs"].items():
        if item["state"] != "MERGED":
            continue
        try:
            rows = pool.rows(
                "SELECT 0 AS live, seq, at, kind, key, data FROM review_events_kept"
                " WHERE pull=?1 AND head=?2"
                " UNION ALL SELECT 1, seq, at, kind, key, data FROM review_events"
                " WHERE pull=?1 AND head=?2 ORDER BY live, seq",
                (ref, item["head"]),
            )
            events = [
                review_history.ReviewEvent(
                    ref, item["head"], r["at"], r["kind"], r["key"], json.loads(r["data"]), order
                )
                for order, r in enumerate(rows)
            ]
            if not all(isinstance(event.data, dict) for event in events):
                raise ValueError("a row's data is not an object")
            last = review_history.standing_verdict(events)
            if (
                last
                and last.kind == review_history.PASS
                and review_authority.proof(last) == "answer"
                and not review_authority.derived(last)
                and last.data.get("note") != review_history.SHIP_NOTE
                and last.data.get("digest") == item["digest"]
            ):
                found.add(ref)
        except Exception:  # noqa: BLE001 - no proof: the code stays whole
            log.warning("Review history of %s unreadable", ref, exc_info=True)
    return found


def combined(paths, group, lead, facts, why, asked, unread, reviewed=frozenset()):
    """``reviewed`` are the merged pull requests whose code may be shortened (``proven``)."""
    from . import review_package as pkg
    from .review_refs import ReviewBusy

    # One text whichever pull request asks, so that they agree on whether it fits and why not.
    paths = dict(sorted(paths.items()))
    main = next(ref for ref in paths if group["inputs"][ref]["state"] == "OPEN")
    result, records = _build(paths, group, main, facts, why, asked, unread, reviewed)
    unsent = result.route != pkg.PACKAGE and result.sizes.get("over")
    if not result.missing and (result.cut or result.condense or unsent):
        pulls = {ref: (i["state"], i.get("head", "")) for ref, i in group["inputs"].items()}
        raise pkg.too_big(result, group["work"], pulls)
    if result.missing or result.route != pkg.PACKAGE:
        raise ReviewBusy(
            "Incomplete Work review input. " + ("; ".join(result.missing) or result.reason)
        )
    group["records"] = records
    result.record = records[lead]  # the receipt is written for the one that asked
    return result


def _build(paths, group, lead, facts, why, asked, unread, reviewed):
    """The shared review's message with ``lead`` as its main change, and each record by its
    pull request."""
    from . import review_package as pkg
    from .review_refs import ReviewBusy

    inputs = group["inputs"]
    item = inputs[lead]
    sections = [
        (
            "Work review",
            f"Review all repositories together. Check producer and consumer compatibility. "
            f"Give one verdict for the Work. Label findings with repository and file. "
            f"The main diff is {lead} at {item['head']}.",
        )
    ]
    records = {}
    required = set()
    members = []

    def guide_of(root, head):
        text = pkg.git(root, "show", head + ":AGENTS.md", ok=(0, 128)) or pkg.git(
            root, "show", head + ":CLAUDE.md", ok=(0, 128)
        )
        return pkg._cap(text, pkg.WHOLE_FILE)[0]

    # The main diff's own guide is in every review; the same text never goes in twice.
    guides = {guide_of(paths[lead], item["head"]), ""}
    for ref, path in paths.items():
        member = inputs[ref]
        head = member["head"]
        if member["state"] == "MERGED":
            path, diff = path
            label = f"{ref} (MERGED) at {head}"
        else:
            base = pkg.git(path, "merge-base", "origin/" + member["base"], head).strip()
            label = f"{ref} (OPEN) {base}...{head}"
        if ref == lead:
            fork = base
            continue
        if member["state"] == "OPEN":
            found = pkg.resolve(
                path, facts, head=head, pull=ref, others=tuple(p for p in paths if p != ref)
            )
            if found.missing or not found.record:
                raise ReviewBusy(f"Missing evidence for {ref}: {', '.join(found.missing)}")
            required.update(found.required)
            records[ref] = found.record
            diff = pkg.git(path, "diff", "--no-color", f"{base}...{head}", "--", ".", pkg.EXCLUDE)
            sections.append((f"Walkthrough for {ref}", pkg.checked(found.record)))
        if (guide := guide_of(path, head)) not in guides:
            guides.add(guide)
            sections.append((f"Guide for {ref}", guide))
        merged = member["state"] == "MERGED"
        members.append(pkg.Member(ref, label, diff, merged and ref in reviewed, merged))
    result = pkg.build(
        paths[lead],
        base=fork,
        head=item["head"],
        issue=facts,
        issue_error=why,
        strictness=group["strictness"],
        pull=lead,
        others=tuple(p for p in paths if p != lead),
        asked=(*asked, *sections),
        unavailable=unread,
        required_comments=required,
        members=tuple(members),
    )
    return result, {lead: result.record, **records}
