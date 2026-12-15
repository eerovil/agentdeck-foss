"""Reconcile managed reviewers from durable launch evidence on the services sweep."""

import json
import logging
import time
from datetime import UTC, datetime

from . import (
    design_review,
    review_authority,
    review_history,
    review_package,
    review_pool,
    review_refs,
    work_router,
)
from .meta_chat import deck_chat_session_key
from .scheduled_messages import ScheduledMessage
from .wake_on import STOP_SETTLE_S

log = logging.getLogger(__name__)


async def restore(manager, lines):
    """Called under the reviewer lock. An interrupted preparation cannot still be local."""
    pool = manager.pool
    # Invalidate any outstanding pre-dispatch web call before removing its checkout.
    cleanup = []
    with pool.write() as c:
        for row in c.execute("""SELECT * FROM review_attempt WHERE
            status IN ('waiting','prepared') AND path!=''""").fetchall():
            token = row["token"]
            if row["status"] == "prepared":
                pool_row = "review-start:" + token
                if not review_pool.outstanding_start(c, token):
                    continue
                c.execute(
                    "DELETE FROM work_actions WHERE action_id=? AND outcome IS NULL", (pool_row,)
                )
            c.execute(
                """UPDATE review_attempt SET status='waiting',prompt='',choice='',boundary=NULL
                        WHERE token=?""",
                (token,),
            )
            cleanup.append(dict(row))
    for row in cleanup:
        await manager._remove(row)
        pool.checkout(row["token"], "", "")
    for row in pool.rows("""SELECT * FROM review_attempt WHERE
        status IN ('refused','stopped','retried','done','exhausted','cancelled') AND path!=''"""):
        await manager._remove(dict(row))
        pool.cleaned(row["token"])
    live = {
        row["token"]: row
        for row in pool.rows(
            "SELECT * FROM review_attempt WHERE status IN ('running','dispatching')"
        )
    }
    kept = []
    for line in lines:
        if not (line.get("astra") or {}).get("managed") and not line.get("managed"):
            kept.append(line)
    for token, row in live.items():
        kept.append(
            dict(
                token=token,
                pull=row["target"],
                head=row["head"],
                path=row["path"],
                root=row["root"],
                started=row["started"],
                kind="codex",
                astra=json.loads(row["choice"]),
            )
        )
    if kept != lines:
        manager._write(kept)
    return kept


def _packaged(row):
    try:
        return json.loads(row["choice"] or "{}").get("route") == "package"
    except ValueError:
        return False


def _off_record(row, report):
    """Why a Work review's answer is not about the record it was told to check, or None:
    the pool's record is missing, or the acceptance section never names its snapshot."""
    context = json.loads(row["context"])
    issue = context.get("work", "").removeprefix("github_issue:")
    if not issue or issue.lower() == row["target"].lower():
        return None
    choice = json.loads(row["choice"] or "{}")
    if choice.get("evidence") == review_package.MISSING:
        return None  # nothing was there to check: the receipt says so (design 7708820886)
    record = choice.get("record") or {}
    if not {"walkthrough", "snapshot", "version"} <= record.keys():
        return "the run's walkthrough and snapshot are not recorded"
    if not review_package.names_record(str(report.get("acceptance") or ""), record):
        return f"the acceptance section does not name {record['version']} it was told to check"
    return None


def package_parts(pull, head, issue, digest, report, choice=None):
    """What a package run's stored result sends, in order (#5553 design 4 and 5): on a Work
    the acceptance receipt, built from the attempt so it names this pull request and the
    whole head; findings only when the verdict is not a pass; then the one verdict line.

    The deck's own findings about the input (missing evidence, code or issue text cut to
    fit, design 7708820886) come first in the findings and make the verdict changes-needed
    at best: nothing passes on what the review could not read."""
    choice = choice or {}
    deck = review_package.deck_findings(choice)
    verdict = report["verdict"]
    if deck:
        verdict = "changes-needed"  # a minor would let a later small fix skip the review
    parts = []
    if issue.lower() != pull.lower():
        acceptance = "\n".join(
            "> " + line if line.lstrip().startswith("/") else line
            for line in str(report.get("acceptance") or "").splitlines()
        )
        if choice.get("evidence") == review_package.MISSING:
            missing = "; ".join(choice.get("missing") or ["unknown"])
            first = f"Acceptance not checked for {pull} at {head}: missing {missing}."
        else:
            # The receipt's identity is the deck's: this pull request, the whole head and
            # the record the review was told to check, never what the answer says it read.
            against = review_package.checked(choice.get("record") or {})
            first = f"Acceptance checked for {pull} at {head} against {against}."
            partial = [*(choice.get("condense") or []), *(choice.get("cut") or [])]
            if partial:
                first += " Read cut to fit, so not whole: " + ", ".join(partial) + "."
        parts.append(("receipt", f"{first}\n\n{acceptance}".rstrip()))
    if verdict != "pass":
        own = str(report.get("findings") or "").strip()
        listed = "\n".join(f"- Deck: {line}" for line in deck)
        body = "\n\n".join(x for x in (listed, own) if x) or "None given."
        parts.append(("findings", f"/claude Review of {pull} at {head}\n{body}"))
    line = (
        f"/reviewed changes-needed {head} {pull}"
        if verdict == "changes-needed"
        else f"/reviewed {verdict} {head} {digest} {pull}"
    )
    return [*parts, ("verdict", line)]


class Recovery:
    def __init__(self, manager, router, state, db, hooks, release=None):
        self.manager = manager
        self.pool = manager.pool
        self.router = router
        self.state = state
        self.db = db
        self.hooks = hooks
        self.release = release

    def notify(self):
        for row in self.pool.rows(
            "SELECT * FROM review_alert WHERE sent=0 AND (scope NOT IN ('budget','clock') "
            "OR reason=?)",
            (review_pool.DRAIN,),
        ):
            key = deck_chat_session_key(self.state, self.db)
            if not key:
                log.warning("Owner review alert pending: %s", row["reason"])
                return
            now = datetime.now(UTC)
            if self.hooks.exists(row["id"]) or self.hooks.schedule(
                ScheduledMessage(
                    id=row["id"],
                    chat_id=self.state.chat_identity_key(key),
                    text="AgentDeck review notice. " + row["reason"],
                    due_at=now,
                    created_at=now,
                )
            ):
                with self.pool.write() as c:
                    c.execute("UPDATE review_alert SET sent=1 WHERE id=?", (row["id"],))

    async def transfer(self):
        """Replay the handoff into the router. A second sweep uses the same keys."""
        router = self.router
        if router.pending.unread:
            raise review_refs.ReviewBusy("Unreadable pending reviews")
        rows = self.pool.rows("SELECT * FROM review_transfer WHERE status='queued'")
        for row in rows:
            source = row["source"]
            remaining = []
            for target, head in json.loads(row["payload"]):
                try:
                    if target.startswith("design:"):
                        await self.transfer_design(target[7:], head[8:], source)
                    else:
                        await self.transfer_code(target, head, source)
                except Exception as exc:
                    remaining.append([target, head])
                    self.pool.hold(
                        f"{source}:{target}", f"Transfer held for {target} at {head}. {exc}"
                    )
            with self.pool.write() as c:
                c.execute(
                    "UPDATE review_transfer SET payload=?,status=? WHERE source=?",
                    (json.dumps(remaining), "queued" if remaining else "sent", source),
                )
        for entry in list(router.pending.entries.values()):
            if entry.get("kind") == work_router.DESIGN and entry.get("comment"):
                if not entry.get("chat"):
                    try:
                        await self.transfer_design(entry["issue"], entry["comment"], "")
                    except Exception as exc:
                        self.pool.hold(
                            entry["issue"], f"Design transfer held for {entry['issue']}. {exc}"
                        )
                elif not entry.get("verdict_comment"):
                    self.pool.hold(
                        entry["chat"], "Verify original review verdict for " + entry["chat"]
                    )

    def end_wait(self, target, head, current, *, generation=None, source=None):
        """End only this ask. A later rerun can still be worth waiting for."""
        with self.pool.write() as c:
            ask = c.execute(
                """SELECT seq,data FROM review_events WHERE pull=? AND head=? AND kind=?
                   ORDER BY at DESC,seq DESC LIMIT 1""",
                (target, head, review_history.ASKED),
            ).fetchone()
            if not ask:
                return
            data = json.loads(ask["data"])
            if source is not None:
                chat = data.get("chat")
                if chat and chat.rpartition("#")[2] != source:
                    return
                if (
                    not chat
                    and c.execute(
                        "SELECT 1 FROM review_attempt WHERE target=? AND head=?", (target, head)
                    ).fetchone()
                ):
                    return
            elif data.get("again", "") != generation:
                return
            data["ended_without_verdict"] = True
            c.execute("UPDATE review_events SET data=? WHERE seq=?", (json.dumps(data), ask["seq"]))
        router = self.router
        if current and review_history.waiting_on(router._history(target), current) == head:
            repo, _, n = target.partition("#")
            now = router._clock()
            router.pending.put(
                f"review:{target}@{current}",
                dict(kind=work_router.REVIEW, repository=repo, number=int(n), head=current),
                now,
                at=now,
            )

    async def transfer_code(self, target, head, source):
        router = self.router
        repo, _, n = target.partition("#")
        if router._has_verdict(target, head):
            return
        current = await router._ready_head(repo, int(n))
        # The unclaimed chat is closed even when its replacement is still
        # queued on the same head. A base merge can arrive during that wait.
        self.end_wait(target, head, current if current != head else "", source=source)
        if current != head:
            return
        if not router._review_owner(repo, int(n)):
            raise review_refs.ReviewBusy(f"Missing owner for {target}")
        again = "transfer-" + source
        key = f"review:{target}@{head}+{again}"
        if not router._spent(target, head, again) and key not in router.pending.entries:
            router.pending.put(
                key,
                dict(
                    kind=work_router.REVIEW,
                    repository=repo,
                    number=int(n),
                    head=head,
                    again=again,
                    asked=True,
                ),
                time.time(),
            )

    async def transfer_design(self, ref, comment, source):
        router = self.router
        key = f"{work_router.DESIGN}:{ref}"
        async with router._design_lock(key):
            entry = router.pending.entries.get(key) or {}
            if entry.get("verdict_comment") or entry.get("astra_comment"):
                return
            if entry.get("chat") and entry["chat"].split("#")[-1] != source:
                raise review_refs.ReviewBusy("Design chat identity changed")
            if entry.get("comment", comment) != comment:
                return
            if comment in router._design.verdicts.of(ref, strict=True):
                router.pending.discard(key)
                return
            repo, _, number = ref.partition("#")
            if router._design_chat and not router._design_chat.complete():
                raise review_refs.ReviewBusy("Design owner inventory incomplete")
            if router._owner_of_issue(repo, int(number)) is None:
                router.pending.discard(key)
                return
            closed = await review_refs.target_closed(repo, int(number))
            if closed is None:
                raise review_refs.ReviewBusy("Design state unknown")
            if not closed:
                comments = await design_review.read_comments(ref)
                if comments is None:
                    raise review_refs.ReviewBusy("Design comments unread")
                latest = design_review.newest_design(comments)
                if latest and design_review.comment_id(latest["url"]) == comment:
                    if not entry:
                        raise review_refs.ReviewBusy(f"Design checkout missing for {ref}")
                else:
                    closed = True
            if closed:
                router.pending.discard(key)
                return
            router.pending.put(
                key,
                dict(
                    kind=work_router.DESIGN,
                    issue=ref,
                    checkout=entry.get("checkout", ""),
                    astra_comment=comment,
                ),
                time.time(),
                replace=True,
            )

    async def validate_pass(self, pull, head):
        events = review_history.at_head(self.router._history(pull), head)
        if any(e.kind in ("dispatch", "diff_changed") for e in events):
            return False
        verdict = review_history.standing_verdict(events)
        if not review_history.passed(verdict):
            return False
        if not verdict.data.get("digest"):
            return True
        repo, _, n = pull.partition("#")
        if await self.router._live_ready_head(repo, int(n)) != head:
            return False
        try:
            digest = await self.router._digest(pull, head)
        except Exception:
            log.warning("Cannot verify reviewed diff of %s", pull, exc_info=True)
            return False
        if (
            not digest
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest.lower())
        ):
            return False
        if digest.lower() != verdict.data["digest"].lower():
            self.pool.changed(verdict, digest.lower())
            return False
        return (
            review_history.standing_verdict(
                review_history.at_head(self.router._history(pull), head)
            )
            == verdict
        )

    async def work_answer(self, row, work, verdicts):
        from . import issue_post, shutdown
        from .db import REVIEWER_COMMENT_ACTION
        from .poller_engine.intake import parse_control
        from .work import WorkRef

        action, command, at = row["action"], row["command"], row["at"]
        pull = row["target"]
        if verdicts:
            item = verdicts[0]
            await self.release.on_verdict(
                work,
                item.verdict,
                item.head,
                item.digest,
                [pull],
                source=f"request:{action}",
                at=at,
                stamp=review_history.round_stamp(command),
            )
            return
        target = WorkRef.from_work_id(work)
        text = parse_control(command, bot_marker="").instruction
        if await self.release.stale_findings(work, text, target.repository, action):
            return
        if self.db.reserve_work_action(action, work, REVIEWER_COMMENT_ACTION):
            await shutdown.protect(
                f"review-findings:{action}",
                issue_post.post(
                    self.db,
                    action_id=action,
                    target=target,
                    comment=issue_post.reviewer_body(command, action_id=action),
                ),
            )
        press = self.db.work_action(action)
        if (
            not press
            or press.work_id != work
            or press.action != REVIEWER_COMMENT_ACTION
            or press.outcome == issue_post.FAILED
        ):
            raise review_refs.ReviewBusy("Findings post unavailable")
        url = await self.posted(target.repository, target.number, action, command, press.result)
        await self.release.on_findings(work, action, text, url, at=at)

    async def answers(self):
        from .poller_engine.intake import parse_verdicts

        blocked = set()
        for row in self.pool.rows("""SELECT * FROM review_answer JOIN review_attempt USING(token)
                WHERE processed IN (0,3) ORDER BY review_answer.rowid"""):
            pull, head, token = row["target"], row["head"], row["token"]
            if token in blocked:
                continue
            blocked.add(token)
            repo, _, n = pull.partition("#")
            number = int(n)
            action = row["action"]
            key = f"request:{action}:{pull}"

            context = json.loads(row["context"])
            work = context.get("work", "github_issue:" + pull)
            verdicts = parse_verdicts(row["command"])
            work_findings = not verdicts and work != "github_issue:" + pull

            def delivered(key=key, action=action, pull=pull, findings=work_findings):
                return any(
                    e.key == f"findings:{action}:told"
                    or (not findings and (e.key == key or e.key.startswith(key + ":")))
                    for e in self.router._history(pull)
                )

            try:
                if not delivered():
                    owner = await self.router._managed_owner(repo, number)
                    if not owner or work_router.work_id_of(owner) != work:
                        continue
                    live = await self.router._live_ready_head(repo, number)
                    if not live:
                        continue
                    reviewed = context.get("digest") or (verdicts and verdicts[0].digest)
                    linked = review_history.same_change(self.router._history(pull), live, head)
                    if reviewed and linked:
                        digest = await self.router._digest(pull, live)
                        if (
                            not digest
                            or len(digest) != 64
                            or any(c not in "0123456789abcdef" for c in digest.lower())
                        ):
                            continue
                        if digest.lower() != reviewed.lower():
                            if live == head:
                                self.pool.obsolete_answer(row, digest.lower())
                                continue
                            linked = False
                    if not linked:
                        if row["processed"] == 3:
                            # Only delivery remains. Do not replay the history write.
                            blocked.remove(token)
                            continue
                        # Keep the authenticated receipt at the original input. The
                        # live head has no proven right to its credit or notifications.
                        if not context.get("digest"):
                            continue
                        data = {"digest": context["digest"]}
                        if verdicts:
                            item = verdicts[0]
                            kind = {
                                "pass": review_history.PASS,
                                "changes-needed": review_history.CHANGES,
                                work_router.NO_CODE: review_history.NO_CODE,
                                work_router.MINOR: review_history.NO_CODE,
                            }[item.verdict]
                            if kind != review_history.CHANGES and item.digest != data["digest"]:
                                continue
                            if item.verdict == work_router.MINOR:
                                data["minor"] = True
                        else:
                            kind = review_history.FINDINGS
                            data.update(
                                told=False, text=review_history.clip_findings(row["command"])
                            )
                        self.router._note(pull, head, kind, key, at=row["at"], data=data)
                        if work_findings:
                            # Accounting can record the verdict behind this finding.
                            # Only the original Work delivery receipt ends its obligation.
                            with self.pool.write() as c:
                                c.execute(
                                    "UPDATE review_answer SET processed=3 "
                                    "WHERE action=? AND processed=0 AND EXISTS "
                                    "(SELECT 1 FROM review_events "
                                    "WHERE pull=? AND head=? AND key=?)",
                                    (action, pull, head, key),
                                )
                            blocked.remove(token)
                            continue
                    elif owner == ("", pull):
                        await self.router._apply_answer(
                            repo, number, row["command"], action, row["at"]
                        )
                    else:
                        await self.work_answer(row, work, verdicts)
                if delivered():
                    with self.pool.write() as c:
                        c.execute("UPDATE review_answer SET processed=1 WHERE action=?", (action,))
                    blocked.remove(token)
                else:
                    self.pool.hold(action, f"Cannot validate {pull} review answer {action}.")
            except Exception:
                self.pool.hold(action, f"Cannot deliver {pull} review answer {action}.")
                log.warning("Pending answer on %s", pull, exc_info=True)

    def deliver_retries(self):
        pending = self.router.pending
        if pending.unread:
            raise review_refs.ReviewBusy("Unreadable pending reviews")
        for row in self.pool.rows(
            "SELECT * FROM review_attempt WHERE status='cancelled' "
            "AND json_extract(context,'$.notice') IS NOT NULL"
        ):
            self.router._project_reuse(row)
        for row in self.pool.rows("""SELECT target,head,generation,token,context FROM review_attempt
                WHERE status='waiting' AND target NOT LIKE 'design:%'
                UNION ALL SELECT target,head,generation,NULL,json_object('asked',1,'note',note)
                FROM review_retry r WHERE NOT EXISTS (SELECT 1 FROM review_attempt a
                WHERE a.target=r.target AND a.head=r.head AND a.status IN
                ('waiting','prepared','dispatching'))"""):
            ref, head, again = row["target"], row["head"], row["generation"]
            repo, _, n = ref.partition("#")
            key = f"review:{ref}@{head}" + (f"+{again}" if again else "")
            fields = self.pool.projection(row)
            old = pending.entries.get(key)
            if not old or any(old.get(k) != v for k, v in fields.items()):
                now = time.time()
                pending.put(
                    key,
                    dict(
                        fields, kind=work_router.REVIEW, repository=repo, number=int(n), head=head
                    ),
                    now,
                    at=now,
                    replace=True,
                )

    async def deliver_designs(self):
        router = self.router
        if router.pending.unread or not router._design:
            return
        for row in self.pool.rows(
            "SELECT * FROM review_attempt WHERE status='waiting' AND target LIKE 'design:%'"
        ):
            key, comment = row["target"], row["head"].removeprefix("comment-")
            ref = key.removeprefix("design:")
            repo, _, number = ref.partition("#")
            async with router._design_lock(key):
                if key in router.pending.entries or not router._owner_of_issue(repo, int(number)):
                    continue
                try:
                    _, latest, _ = await router._design.target(ref)
                except design_review.Refused as exc:
                    if exc.why not in (
                        design_review.CLOSED,
                        design_review.DECIDED,
                        design_review.NO_DESIGN,
                    ):
                        continue
                    latest = ""
                if latest != comment:
                    with self.pool.write() as c:
                        c.execute(
                            "UPDATE review_attempt SET status='cancelled' "
                            "WHERE token=? AND status='waiting'",
                            (row["token"],),
                        )
                    continue
                if self.pool.get(row["token"])["status"] == "waiting":
                    router.pending.put(
                        key,
                        dict(
                            kind=work_router.DESIGN,
                            issue=ref,
                            astra_comment=comment,
                            checkout=json.loads(row["context"])["checkout"],
                        ),
                        time.time(),
                    )

    async def repair_links(self):
        for pull, revision in self.pool.due("recovered").items():
            try:
                if await self.repair_pull(pull, revision):
                    self.pool.ack("recovered", pull, revision)
            except Exception:
                log.warning("Cannot reconcile carried review of %s", pull, exc_info=True)

    async def repair_pull(self, pull, revision):
        with self.pool.write() as c:
            events = review_authority.history(c, pull)
        if not any(
            e.kind in (review_authority.HELD, review_authority.INVALID)
            or review_authority.origin(e)
            for e in events
        ):
            return True
        repo, _, n = pull.partition("#")
        owner = self.router._review_owner(repo, int(n))
        if self.release and owner and owner[0]:
            self.release._look_soon(work_router.work_id_of(owner), 0)
        if not any(e.kind == review_authority.INVALID for e in events):
            return True
        facts = await review_refs.pull_facts(repo, int(n))
        if not facts:
            return False
        if facts.get("state") == "MERGED":
            return True
        head = facts.get("headRefOid")
        if not head or facts.get("state") != "OPEN" or facts.get("isDraft") or not owner:
            return False
        stale = review_authority.broken(events, head)
        if not stale or stale.kind != review_authority.INVALID:
            return True
        if any(e.kind in review_authority.BARRIERS for e in events):
            return False
        digest = await self.router._unchanged(owner, pull, head)
        if not digest:
            return False
        with self.pool.write() as c:
            if (
                c.execute("SELECT revision FROM review_revision WHERE pull=?", (pull,)).fetchone()[
                    0
                ]
                != revision
            ):
                return False
            if (
                self.pool.pending_answer(c, pull, head)
                or c.execute(
                    "SELECT 1 FROM review_attempt WHERE target=? AND head=? "
                    "AND status IN ('waiting','prepared','dispatching','running','stopped')",
                    (pull, head),
                ).fetchone()
            ):
                return False
            return self.pool._replace_diff(c, pull, head, stale.seq, digest)

    async def reconcile_merges(self):
        for row in self.pool.rows("SELECT * FROM review_merge"):
            pull = row["pull"]
            repo, _, n = pull.partition("#")
            facts = await review_refs.pull_facts(repo, int(n))
            if (
                facts
                and facts.get("state") == "MERGED"
                and facts.get("headRefOid") == row["head"]
                and facts.get("baseRefName") == row["base"]
            ):
                self.pool.merged(pull)
            else:
                self.pool.hold(
                    pull,
                    f"Verify merge of {pull} into {row['base']} before releasing {row['action']}.",
                )

    async def tick(self):
        self.notify()
        if self.pool.rows("SELECT 1 FROM review_pool WHERE phase='active'"):
            try:
                await self.answers()
                await self.repair_links()
                await self.reconcile_merges()
                self.deliver_retries()
                await self.transfer()
                await self.deliver_designs()
            except Exception as exc:
                self.pool.hold("transfer", f"Review transfer incomplete. {exc}")
        for row in self.pool.rows("""SELECT * FROM review_attempt WHERE
            status IN ('stopped','dispatching','running')"""):
            token = row["token"]
            session = self.state.sessions.get(self.state.session_key_for_token(token))
            if row["status"] == "running" and _packaged(row):
                # No session to confirm: the run's unit and its result decide (#5553).
                try:
                    await self.package(row)
                except Exception:
                    log.exception("Package review recovery deferred for %s", row["target"])
                continue
            if row["status"] in ("running", "dispatching"):
                if session and row["status"] == "dispatching":
                    self.pool.settle(token, True, "Recovered by session binding")
                if not session and time.time() - row["started"] > 120:
                    self.pool.hold(
                        token,
                        f"Unconfirmed review of {row['target']}. Check {token}.",
                    )
                continue
            if time.time() - row["stopped"] < STOP_SETTLE_S:
                continue
            try:
                await self.finish(row, getattr(session, "last_text", "") or "")
            except Exception:
                log.exception("Review recovery held for %s", row["target"])
                self.pool.hold(
                    token, "Could not verify the verdict for " + row["target"] + ". Review held."
                )
        self.notify()

    async def package(self, row):
        """One package run's step (#5553 part 2): wait while its unit runs; once it ended,
        keep its result on the run row, or fail it so the chat gets the retry; then deliver
        the stored result, part by part, under fixed ids, so a replay records nothing twice."""
        import asyncio

        from .user_units import unit_active

        token = row["token"]
        run = self.pool.run(token)
        if run is None:
            return
        if run["state"] == "launching":
            if await asyncio.to_thread(unit_active, run["unit"]) is not False:
                return  # running, or systemd could not say: nothing is decided this tick
            files = review_pool.package_files(self.manager.policy, token)
            try:
                report = json.loads(files[1].read_text())
            except (OSError, ValueError):
                report = None
            if not isinstance(report, dict):
                if time.time() - run["started"] < review_pool.RUN_GRACE_S:
                    return
                self.pool.run_ended(token, "failed", "the run ended with no result")
            elif report.get("route") != "package" or not report.get("verdict"):
                self.pool.run_ended(token, "failed", str(report.get("reason") or ""), report)
            elif (why := _off_record(row, report)) is not None:
                self.pool.run_ended(token, "failed", why, report)
            else:
                self.pool.run_ended(token, "result", "", report)
            for path in files:  # the run row holds what is kept
                path.unlink(missing_ok=True)
            run = self.pool.run(token)
        if run["state"] == "result":
            await self.deliver_package(row, json.loads(run["result"]))

    async def deliver_package(self, row, report):
        token, pull, head = row["token"], row["target"], row["head"]
        context = json.loads(row["context"])
        issue = context.get("work", "github_issue:" + pull).removeprefix("github_issue:")
        repo, _, n = issue.partition("#")
        choice = json.loads(row["choice"] or "{}")
        parts = package_parts(pull, head, issue, context.get("digest", ""), report, choice)
        for name, command in parts:
            action = f"pkg-{token}-{name}"
            answer = await self.router.check_request(repo, int(n), command, action, token)
            if answer is None and name == "receipt":
                outcome, detail = await self.package_receipt(token, issue, action, command)
            elif answer is None:
                outcome, detail = "failed", "the deck took no answer for this review"
            else:
                outcome, detail = answer.get("outcome"), answer.get("detail", "")
            if outcome == "failed":
                self.pool.run_undelivered(token, f"{name}: {detail}")
                return
            # "uncertain" stays unknown and is never sent again; the next part goes on.
        self.pool.run_delivered(token)

    async def package_receipt(self, token, issue, action, text):
        """The acceptance receipt through the reviewer's comment ledger, as
        ``_post_reviewer_comment`` posts a chat reviewer's: once, and an uncertain post is
        never repeated."""
        from . import issue_post, shutdown
        from .work import WorkRef

        repo, _, n = issue.partition("#")
        target = WorkRef(repo, int(n))
        try:
            reserved = self.pool.reserve_reply(token, action, text, target.work_id)
        except review_refs.ReviewBusy as exc:
            return "failed", str(exc)
        if reserved is False:
            pressed = self.db.work_action(action)
            outcome = getattr(pressed, "outcome", None)
            if outcome == issue_post.FAILED:
                return "failed", f"the receipt was not posted: {pressed.result}"
            return ("done" if outcome == issue_post.DONE else "uncertain"), ""
        posted = await shutdown.protect(
            f"reviewer-comment:{action}",
            issue_post.post(
                self.db,
                action_id=action,
                target=target,
                comment=issue_post.reviewer_body(text, action_id=action),
            ),
        )
        if posted.code == issue_post.FAILED:
            return "failed", f"the receipt was not posted: {posted.detail}"
        return ("done" if posted.code == issue_post.DONE else "uncertain"), ""

    async def posted(self, repo, n, action, text, url):
        from . import issue_post

        if not url:
            own = self.router.own_logins()
            comments = await self.router._read_comments(repo, int(n), "")
            body = issue_post.reviewer_body(text, action_id=action)
            url = next(
                (
                    item.get("html_url")
                    for item in comments or []
                    if item.get("body") == body
                    and (item.get("user") or {}).get("login", "").lower() in own
                ),
                None,
            )
            if not url:
                raise review_refs.ReviewBusy("Reviewer post uncertain")
            self.db.settle_work_action(action, issue_post.DONE, url)
        return url

    async def reconcile_reply(self, row, ref, comment):
        from . import issue_post
        from .work import WorkRef

        token = row["token"]
        replies = self.pool.rows(
            """SELECT r.*, a.outcome,a.result FROM review_reply r
                        JOIN work_actions a USING(action_id) WHERE r.token=?""",
            (token,),
        )
        if not replies or replies[0]["outcome"] == issue_post.FAILED:
            return False
        reply = replies[0]
        action, text = reply["action_id"], reply["command"]
        verdict = design_review.verdict_of(text)
        if not verdict or verdict.issue != ref or verdict.comment != comment:
            raise review_refs.ReviewBusy("Mismatched design receipt")
        router = self.router
        check = await router.design_accept(ref, comment, verdict.verdict, token)
        if "refused" in check:
            raise review_refs.ReviewBusy(check["refused"])
        if check.get("stale"):
            return True
        repo, _, n = ref.partition("#")
        url = await self.posted(repo, int(n), action, text, reply["result"])
        recorded = router._design.verdicts.of(ref, strict=True).get(comment)
        if not recorded:
            answer = await router.design_record(ref, comment, verdict.verdict, token, text=text)
            if not answer.get("recorded"):
                raise review_refs.ReviewBusy("Design recording pending")
            recorded = answer["verdict"]
        release = self.release
        work = WorkRef(repo, int(n)).work_id
        if not await release.on_design_review(
            work,
            action,
            text,
            url,
            gap=recorded == "gap",
            notes=recorded == "notes",
            closed=check.get("closed", False),
        ) and release.ports.chat(work):
            raise review_refs.ReviewBusy("Design delivery pending")
        return True

    async def finish(self, row, note):
        router = self.router
        target, head = row["target"], row["head"]
        design = target.startswith("design:")
        ref = target.removeprefix("design:")
        repo, _, n = ref.partition("#")
        number = int(n)
        retry = False
        if design:
            comment = head.removeprefix("comment-")
            verdicts = router._design.verdicts.of(ref, strict=True)
            replied = await self.reconcile_reply(row, ref, comment)
            if not replied and comment not in verdicts:
                closed = await review_refs.target_closed(repo, number)
                if closed is None:
                    raise review_refs.ReviewBusy("Unknown design state")
                if not closed:
                    try:
                        _, latest, _ = await router._design.target(ref)
                    except design_review.Refused as exc:
                        if exc.status >= 500:
                            raise
                        latest = ""
                    retry = latest == comment
            count = self.pool.rows(
                """SELECT count(*) FROM review_attempt
                WHERE target=? AND head=? AND status='retried'""",
                (target, head),
            )[0][0]
        elif self.pool.rows(
            "SELECT 1 FROM review_answer WHERE token=? AND NOT processed", (row["token"],)
        ):
            return
        elif self.pool.rows(
            "SELECT 1 FROM review_events WHERE pull=? AND head=? AND kind='diff_changed'",
            (target, head),
        ):
            # A new diff superseded this attempt's pass before the stop was observed.
            # Its own request already owns the next launch.
            count = 0
        else:
            owner = router._review_owner(repo, number)
            if not self.pool.rows(
                "SELECT 1 FROM review_events WHERE pull=? AND head=? AND kind=?",
                (target, head, review_history.ASKED),
            ):
                facts = await review_refs.pull_facts(repo, number)
                if not facts or facts.get("state") != "MERGED":
                    self.pool.hold(row["token"], f"Missing review history for {target} at {head}.")
                    return
                with self.pool.write() as c:
                    c.execute(
                        "UPDATE review_attempt SET status='done' "
                        "WHERE token=? AND status='stopped'",
                        (row["token"],),
                    )
                return
            if not router._has_verdict(target, head):
                await router._recover_verdict(owner, [(target, head)], strict=True)
            if owner and note and not router._has_verdict(target, head):
                await router._recover_findings(owner, target, head, note)
            if not router._has_verdict(target, head):
                facts = await review_refs.pull_facts(repo, number)
                if not facts:
                    raise review_refs.ReviewBusy("Pull request unread")
                ready = facts.get("state") == "OPEN" and not facts.get("isDraft")
                current = facts.get("headRefOid") if ready else ""
                retry = facts.get("state") != "MERGED"
                if current != head:
                    self.end_wait(target, head, current, generation=row["generation"])

            count = router._again_count(target, head, no_verdict=True)
        status = "done"
        if retry and count >= work_router.MAX_NO_VERDICT:
            status = "exhausted"
            if not design:
                router._escalate_missing(target, head, note)
            self.pool.hold(
                row["token"],
                f"{ref} at {head} stopped without a verdict. Retries exhausted.",
            )
        elif retry:
            status = "retried"
            if not design:
                self.pool.claim_retry(
                    target,
                    head,
                    "The previous reviewer stopped without a verdict.",
                    parent=row["token"],
                )
                self.deliver_retries()
                return
        with self.pool.write() as c:
            if (
                design
                and not replied
                and c.execute(
                    """SELECT 1 FROM review_reply JOIN work_actions
                        USING(action_id) WHERE token=? AND outcome IS NOT 'failed'""",
                    (row["token"],),
                ).fetchone()
            ):
                return
            updated = c.execute(
                "UPDATE review_attempt SET status=? WHERE token=? AND status='stopped'",
                (status, row["token"]),
            ).rowcount
            if updated and design and status == "retried":
                self.pool._waiting(c, target, head, "", json.loads(row["context"]))
