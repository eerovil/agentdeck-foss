"""Reconcile managed reviewers from durable launch evidence on the services sweep."""

import json
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime

from . import (
    design_review,
    final_review,
    review_authority,
    review_history,
    review_limit,
    review_package,
    review_pool,
    review_refs,
    review_trouble,
    work_review,
    work_review_inputs,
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


def _off_record(row, report):
    """Why a Work review's answer is not about the record it was told to check, or None:
    the pool's record is missing, or the acceptance section never names its snapshot."""
    context = json.loads(row["context"])
    issue = context.get("work", "").removeprefix("github_issue:")
    if not issue or issue.lower() == row["target"].lower():
        return None
    choice = json.loads(row["choice"] or "{}")
    group = choice.get("group")
    if group:
        for ref in work_review.opened(group["inputs"]):
            evidence = group.get("records", {}).get(ref) or {}
            if not evidence or not review_package.names_record(
                str(report.get("acceptance") or ""), evidence
            ):
                return f"Missing acceptance for {ref}"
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
        self.troubles = review_trouble.Troubles(
            self.pool, router, state, db, hooks, getattr(manager, "policy", None)
        )

    async def notices(self):
        """What the owner is told, after every sweep whatever failed in it (#5624)."""
        try:
            self.notify()
        finally:
            await self.troubles.send()

    def notify(self):
        for row in self.pool.rows(
            "SELECT * FROM review_alert WHERE sent=0 AND (scope NOT IN ('budget','clock') "
            "OR reason=?)",
            (review_pool.DRAIN,),
        ):
            text = "AgentDeck review notice. " + row["reason"]
            message = None
            with self.pool.write() as c:
                close = c.execute(
                    "SELECT pull,head,data FROM review_events WHERE kind='escalated' "
                    "AND json_extract(data,'$.owner_alert')=?",
                    (row["id"],),
                ).fetchone()
                if close and c.execute(
                    "SELECT 1 FROM scheduled_messages WHERE id=? AND message=?",
                    (row["id"], text),
                ).fetchone():
                    c.execute("UPDATE review_alert SET sent=1 WHERE id=?", (row["id"],))
                    continue
                if close and not self.pool.unanswered_stop(
                    c, close["pull"], close["head"], row["scope"],
                    json.loads(close["data"])["again"],
                ):
                    continue
                key = deck_chat_session_key(self.state, self.db)
                if not key:
                    log.warning("Owner review alert pending: %s", row["reason"])
                    continue
                now = datetime.now(UTC)
                message = ScheduledMessage(
                    id=row["id"],
                    chat_id=self.state.chat_identity_key(key),
                    text=text,
                    due_at=now,
                    created_at=now,
                )
                if close:
                    message = self.db.reserve_scheduled_message(c, message)
                    if message:
                        c.execute("UPDATE review_alert SET sent=1 WHERE id=?", (row["id"],))
            if close:
                if message:
                    self.hooks.message_stored(message.chat_id)
            elif self.hooks.exists(message.id) or self.hooks.schedule(message):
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
                    self.troubles.why[f"transfer:{source}:{target}"] = str(exc)
            with self.pool.write() as c:
                c.execute(
                    "UPDATE review_transfer SET payload=?,status=? WHERE source=?",
                    (json.dumps(remaining), "queued" if remaining else "sent", source),
                )
        failed = {}
        for entry in list(router.pending.entries.values()):
            if (
                entry.get("kind") == work_router.DESIGN
                and entry.get("comment")
                and not entry.get("chat")
            ):
                try:
                    await self.transfer_design(entry["issue"], entry["comment"], "")
                except Exception as exc:
                    failed[f"design:{entry['issue']}:{entry['comment']}"] = str(exc)
        self.troubles.designs["transfer"] = failed

    def end_wait(self, target, head, current, *, source):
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
            data["ended_without_verdict"] = True
            c.execute("UPDATE review_events SET data=? WHERE seq=?", (json.dumps(data), ask["seq"]))
        self.resume_wait(target, head, current)

    def resume_wait(self, target, head, current, *, stop=None):
        router = self.router
        if current and review_history.waiting_on(router._history(target), current) == head:
            repo, _, n = target.partition("#")
            key = f"review:{target}@{current}"
            now = router._clock()
            entry = router.pending.entries.get(key)
            if entry is not None:
                if stop is not None and entry.get("resume_stop") == stop:
                    return
                if stop is None and entry.get("next_at", 0) <= now:
                    return
            fields = dict(kind=work_router.REVIEW, repository=repo, number=int(n), head=current)
            if stop is not None:
                fields["resume_stop"] = stop
            router.pending.put(
                key,
                fields,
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
                original = router._design.verdicts.request(ref).get("url")
                if latest and design_review.comment_id(original or latest["url"]) == comment:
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
        if verdict.data.get("work_request"):
            rows = self.pool.rows(
                "SELECT choice FROM review_attempt WHERE token=?", (verdict.data["request"],)
            )
            if not rows:
                return False
            group = json.loads(rows[0]["choice"])["group"]
            if not await work_review_inputs.live(group, merging=True):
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

    async def work_answer(self, row, work, verdicts, handoff):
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
                handoff=handoff,
                delivery_key=f"review-answer:{action}",
                answer_at=at,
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
        await self.release.on_findings(
            work, action, text, url, at=at, handoff=handoff, request=row["token"]
        )

    async def answer_head(self, repo, number, *, check_merge):
        live = await self.router._live_ready_head(repo, number)
        if live or not check_merge:
            return (live if not check_merge or review_pool.valid_head(live) else ""), False
        facts = await review_refs.pull_facts(repo, number)
        merged = (
            facts
            and facts.get("number") == number
            and facts.get("state") == "MERGED"
            and review_pool.valid_head(facts.get("headRefOid"))
        )
        return "", bool(merged)

    @staticmethod
    def delivery_id(work, action):
        return f"work-release:{work}:review-answer:{action}"

    def finish_delivery(self, row, work, event=None):
        """Reconcile a durable acceptance before another live read or enqueue."""
        if not self.db or work == "github_issue:" + row["target"]:
            return False
        action, token = row["action"], row["token"]
        notice = event.data.get("notice") if event else None
        receipt = self.db.load_scheduled_message(self.delivery_id(work, action), strict=True)
        if receipt is None:
            receipt = self.db.load_scheduled_message(
                f"work-release:{work}:findings:{action}", strict=True
            )
        if receipt is None and event and event.data.get("request") == token:
            # Older workers keyed verdicts by the reviewed head and review chat.
            # Bind receipts to that event before accepting one in a later round.
            word = {
                review_history.PASS: "pass",
                review_history.CHANGES: "changes-needed",
                review_history.NO_CODE: "minor" if event.data.get("minor") else "no-code",
            }.get(event.kind)
            chat = event.data.get("chat")
            if word and chat:
                prefix = f"work-release:{work}:verdict:{word}:{event.pull}@"
                for head in (event.head, row["head"]):
                    plain = prefix + head[:12]
                    entry = self.release._round_entry(work) if self.release else {}
                    association = entry.get("told_chats", {}).get(plain.split(f"{work}:", 1)[1])
                    identifiers = [f"{plain}@{chat}"]
                    if association == chat:
                        identifiers.append(plain)
                    for ident in identifiers:
                        old = self.db.load_scheduled_message(ident, strict=True)
                        if old and old.created_at.timestamp() >= row["at"]:
                            receipt = old
                            break
                    if receipt:
                        break
        if receipt is None and notice:
            legacy = self.db.load_scheduled_message(f"historical-review:{action}", strict=True)
            if legacy and (legacy.chat_id, legacy.text) == (notice["chat"], notice["text"]):
                receipt = legacy
        silent = (
            receipt is None
            and event
            and event.data.get("pending_pass")
            and self.db.pending_event_taken(self.delivery_id(work, action)) is not None
        )
        if receipt is None and not silent:
            return False
        included = ()
        if (
            receipt
            and notice
            and (receipt.chat_id, receipt.text) == (notice["chat"], notice["text"])
        ):
            included = notice.get("findings", ())
        with self.pool.write() as c:
            if not event and review_trouble.finding_for_work(row, []):
                from .poller_engine.intake import parse_verdicts

                if not parse_verdicts(row["command"]):
                    c.execute(
                        "INSERT OR IGNORE INTO review_events(pull,head,at,kind,key,data) "
                        "VALUES(?,?,?,'findings',?,?)",
                        (
                            row["target"],
                            row["head"],
                            row["at"],
                            f"findings:{action}:told",
                            json.dumps(
                                dict(
                                    request=token,
                                    told=True,
                                    text=review_history.clip_findings(row["command"]),
                                )
                            ),
                        ),
                    )
            if event:
                c.execute(
                    "UPDATE review_events SET data=json_set("
                    "json_remove(data,'$.pending_message','$.pending_pass'),"
                    "'$.told',json(?),'$.silent',json(?)) WHERE seq=?",
                    (json.dumps(not silent), json.dumps(bool(silent)), event.seq),
                )
            c.executemany(
                "UPDATE review_answer SET processed=1 "
                "WHERE token=? AND action=? AND processed IN (0,3)",
                [(token, item) for item in (action, *included)],
            )
        return True

    def send_historical(self, row, work, word, event, history):
        """Refresh context until the scheduler accepts the message."""
        from .poller_engine.intake import parse_control, parse_verdicts

        action, token, pull = row["action"], row["token"], row["target"]
        if self.finish_delivery(row, work, event):
            return True
        chat = self.release.ports.chat(work)
        if not chat:
            return False
        included = []
        details = []
        if word:
            for item in self.pool.rows(
                "SELECT action, command, at FROM review_answer WHERE token=? AND processed!=2 "
                "ORDER BY rowid",
                (token,),
            ):
                finding = item["action"]
                if parse_verdicts(item["command"]) or any(
                    e.key == f"findings:{finding}:told"
                    or (e.key == f"request:{finding}:{pull}" and e.data.get("told"))
                    for e in history
                ):
                    continue
                if any(
                    self.db.load_scheduled_message(key, strict=True)
                    for key in (
                        self.delivery_id(work, finding),
                        f"work-release:{work}:findings:{finding}",
                    )
                ):
                    continue
                if not any(
                    e.key == f"request:{finding}:{pull}" or e.key.startswith(f"findings:{finding}:")
                    for e in history
                ):
                    self.router._note(
                        pull,
                        row["head"],
                        review_history.FINDINGS,
                        f"request:{finding}:{pull}",
                        at=item["at"],
                        data=dict(
                            request=token,
                            digest=event.data["digest"],
                            told=False,
                            historical=True,
                            text=review_history.clip_findings(item["command"]),
                        ),
                    )
                included.append(finding)
                details.append(parse_control(item["command"], bot_marker="").instruction)
            outcome = word
        else:
            outcome = "additional findings"
            details.append(parse_control(row["command"], bot_marker="").instruction)
        text = (
            f"AgentDeck: Recovered review of {pull} at {row['head'][:12]}: {outcome}. "
            "This result is for that earlier review."
        )
        if details:
            text += "\n\n" + review_history.clip_findings("\n\n".join(details))
        notice = dict(chat=chat, text=text, findings=included)
        with self.pool.write() as c:
            c.execute(
                "UPDATE review_events SET data=json_set(data,'$.notice',json(?)) WHERE seq=?",
                (json.dumps(notice), event.seq),
            )
        now = datetime.now(UTC)
        self.hooks.schedule(
            ScheduledMessage(
                id=self.delivery_id(work, action),
                chat_id=chat,
                text=text,
                due_at=now,
                created_at=now,
            )
        )
        return self.finish_delivery(
            row, work, replace(event, data={**event.data, "notice": notice})
        )

    async def classify_answer(self, row, work, reviewed, *, verify_owner=False):
        pull, head = row["target"], row["head"]
        repo, _, number = pull.partition("#")
        number = int(number)
        live, merged = await self.answer_head(repo, number, check_merge=True)
        if not live and not merged:
            raise review_refs.ReviewBusy("Review answer head unavailable")
        history = self.router._history(pull)
        linked = review_history.same_change(history, live, head) and (
            review_limit.answer_request(history, head, token=row["token"]) is not None
        )
        if reviewed and linked:
            digest = await self.router._digest(pull, live)
            if (
                len(digest or "") != 64
                or any(c not in "0123456789abcdef" for c in digest.lower())
                or await self.answer_head(repo, number, check_merge=True) != (live, merged)
            ):
                raise review_refs.ReviewBusy("Review answer diff unavailable or moved")
            linked = digest.lower() == reviewed.lower()
            if not linked and live == head:
                self.pool.obsolete_answer(row, digest.lower())
                raise review_refs.ReviewBusy("Review answer diff changed")
        if verify_owner:
            owner = self.router._review_owner(repo, number)
            if not owner or work_router.work_id_of(owner) != work:
                raise review_refs.ReviewBusy("Review answer owner changed")
            if linked:
                latest = self.router._history(pull)
                if (
                    not review_history.same_change(latest, live, head)
                    or review_limit.answer_request(latest, head, token=row["token"]) is None
                ):
                    raise review_refs.ReviewBusy("Review answer link changed")
        return live if linked else ""

    async def answers(self):
        from .poller_engine.intake import parse_verdicts

        blocked = set()
        for row in self.pool.rows("""SELECT * FROM review_answer JOIN review_attempt USING(token)
                WHERE processed IN (0,3) ORDER BY review_answer.rowid"""):
            pull, head, token = row["target"], row["head"], row["token"]
            if token in blocked:
                continue
            repo, _, n = pull.partition("#")
            number = int(n)
            action = row["action"]
            key = f"request:{action}:{pull}"
            context = json.loads(row["context"])
            work = context.get("work", "github_issue:" + pull)
            verdicts = parse_verdicts(row["command"])
            work_findings = review_trouble.finding_for_work(row, verdicts)
            if not work_findings or row["processed"] == 0:
                blocked.add(token)

            try:
                if not self.pool.rows(
                    "SELECT 1 FROM review_answer WHERE action=? AND processed IN (0,3)", (action,)
                ):
                    blocked.discard(token)
                    continue
                history = self.router._history(pull)
                event = next((e for e in history if e.key == key), None)
                if self.finish_delivery(row, work, event):
                    blocked.discard(token)
                    continue
                recorded = review_trouble.delivered(history, action, pull, work_findings)
                final = work != "github_issue:" + pull and getattr(self.release, "final_pool", None)
                owner = await self.router._managed_owner(repo, number)
                if not owner or work_router.work_id_of(owner) != work:
                    continue
                if final:
                    if verdicts and work_router.same_commit(head, verdicts[0].head or ""):
                        item = verdicts[0]
                        captured = await self.release.capture_verdict(
                            work,
                            pull,
                            head,
                            token,
                            row["command"],
                            row["at"],
                            item.verdict,
                            item.digest,
                            expected=context.get("digest", ""),
                        )
                    else:
                        captured = self.release.capture_final(
                            work, pull, head, token, row["command"], at=row["at"]
                        )
                    if captured is False:
                        continue
                    recorded = recorded or captured
                if not recorded:
                    reviewed = context.get("digest") or (verdicts and verdicts[0].digest)
                    current = await self.classify_answer(row, work, reviewed)

                    async def handoff(row=row, work=work, reviewed=reviewed, current=current):
                        fresh = await self.classify_answer(row, work, reviewed, verify_owner=True)
                        if fresh != current:
                            raise review_refs.ReviewBusy("Review answer changed route")
                        if not self.pool.rows(
                            "SELECT 1 FROM review_answer JOIN review_attempt USING(token) "
                            "WHERE token=? AND action=? AND target=? AND head=? "
                            "AND processed IN (0,3)",
                            (row["token"], row["action"], row["target"], row["head"]),
                        ):
                            raise review_refs.ReviewBusy("Review answer no longer pending")

                    if current:
                        if owner == ("", pull):
                            await self.router._apply_answer(
                                repo, number, row["command"], action, row["at"]
                            )
                        elif event and "pending_message" in event.data:
                            async with self.release._lock(work):
                                await handoff()
                                chat = self.release.ports.chat(work)
                                if chat:
                                    now = datetime.now(UTC)
                                    self.hooks.schedule(
                                        ScheduledMessage(
                                            id=self.delivery_id(work, action),
                                            chat_id=chat,
                                            text=event.data["pending_message"],
                                            created_at=now,
                                            due_at=now,
                                        )
                                    )
                                    recorded = self.finish_delivery(row, work, event)
                                    if recorded:
                                        self.release._review_answered(
                                            work, {}, "", [pull], recorded=True, answer_at=row["at"]
                                        )
                        elif event and event.data.get("pending_pass"):
                            by, chat = event.data.get("by"), event.data.get("chat")
                            reviewer = self.release._reviewer(pull, current, by, chat=chat)
                            lead = (
                                f"AgentDeck: the review of {pull} at {current[:12]}"
                                f" ({reviewer}) passed clean."
                            )
                            await self.release._announce_pass(
                                work,
                                pull,
                                current,
                                lead,
                                chat=chat,
                                handoff=handoff,
                                delivery_key=f"review-answer:{action}",
                                answer_at=row["at"],
                            )
                        else:
                            await self.work_answer(row, work, verdicts, handoff)
                    else:
                        if not context.get("digest"):
                            continue
                        data = {"digest": context["digest"], "request": token}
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
                        if self.release and owner[0]:
                            async with self.release._lock(work):
                                await handoff()
                                data["historical"] = True
                                self.router._note(pull, head, kind, key, at=row["at"], data=data)
                                history = self.router._history(pull)
                                event = next((e for e in history if e.key == key), None)
                                if not event:
                                    continue
                                if verdicts:
                                    self.send_historical(row, work, item.verdict, event, history)
                                elif self.verdict_delivered(history, work, token, action):
                                    self.send_historical(row, work, "", event, history)
                                else:
                                    with self.pool.write() as c:
                                        c.execute(
                                            "UPDATE review_answer SET processed=3 "
                                            "WHERE action=? AND processed=0",
                                            (action,),
                                        )
                                blocked.discard(token)
                                continue
                        self.router._note(pull, head, kind, key, at=row["at"], data=data)
                history = self.router._history(pull)
                event = next((e for e in history if e.key == key), None)
                if (
                    recorded
                    or self.finish_delivery(row, work, event)
                    or review_trouble.delivered(history, action, pull, work_findings)
                ):
                    with self.pool.write() as c:
                        c.execute("UPDATE review_answer SET processed=1 WHERE action=?", (action,))
                    blocked.discard(token)
                elif work_findings and any(
                    e.key == f"findings:{action}:untold" for e in self.router._history(pull)
                ):
                    with self.pool.write() as c:
                        c.execute("UPDATE review_answer SET processed=3 WHERE action=?", (action,))
                    blocked.discard(token)
            except Exception:
                log.warning("Pending answer on %s", pull, exc_info=True)

    def verdict_delivered(self, history, work, token, action):
        for event in history:
            notice = event.data.get("notice")
            if (
                event.data.get("request") != token
                or event.kind
                not in (review_history.PASS, review_history.CHANGES, review_history.NO_CODE)
            ):
                continue
            if not notice:
                if event.data.get("told") or event.data.get("silent"):
                    return True
                continue
            verdict_action = event.key.removeprefix("request:").removesuffix(f":{event.pull}")
            for key in (
                self.delivery_id(work, verdict_action),
                f"historical-review:{verdict_action}",
            ):
                receipt = self.db.load_scheduled_message(key, strict=True)
                if receipt and (receipt.chat_id, receipt.text) == (notice["chat"], notice["text"]):
                    return action not in notice.get("findings", ())
        return False

    def deliver_retries(self):
        pending = self.router.pending
        if pending.unread:
            raise review_refs.ReviewBusy("Unreadable pending reviews")
        for ask in self.pool.rows(
            "SELECT seq,pull,head,data FROM review_events WHERE kind='asked' "
            "AND json_extract(data,'$.resume_head') IS NOT NULL"
        ):
            data = json.loads(ask["data"])
            pull, head = ask["pull"], ask["head"]
            current = data["resume_head"]
            with self.pool.write() as c:
                last = self.pool.unanswered_stop(
                    c, pull, head, data["request"], data.get("again", "")
                )
                if last and last.seq == ask["seq"] and last.data.get("resume_head") == current:
                    self.resume_wait(pull, head, current, stop=last.seq)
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
        failed = {}
        if router.pending.unread:
            return
        for row in self.pool.rows(
            "SELECT * FROM review_attempt WHERE status='waiting' AND target LIKE 'design:%'"
        ):
            if not router._design:
                return  # nothing was looked at, so nothing is known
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
                        failed[f"design:{ref}:{comment}"] = str(exc)
                        continue
                    latest = ""
                except Exception as exc:
                    failed[f"design:{ref}:{comment}"] = str(exc)
                    log.warning("Cannot read the design of %s", ref, exc_info=True)
                    continue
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
        self.troubles.designs["deliver_designs"] = failed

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

    async def work_notices(self):
        for row in self.pool.rows("SELECT * FROM work_review_notice WHERE answered=0"):
            token, work = row["token"], row["work"]
            data = json.loads(row["payload"])
            chat = data.get("chat")
            if not chat:
                continue
            key = "work-review:" + token
            if not row["sent"]:
                live = data["valid"] and await work_review_inputs.live(data, merging=True)
                with self.pool.write() as c:
                    current = work_review.state(c, work)
                    valid = (
                        live
                        and current
                        and current["token"] == token
                        and current["membership"] == work_review.membership(c, work)[1]
                    )
                refs = ", ".join(
                    f"{p} at {i['head'][:12]}"
                    for p, i in work_review.opened(data["inputs"]).items()
                )
                if not valid:
                    text = f"The Work changed during review of {refs}. That result is obsolete."
                elif data["verdict"] == "pass":
                    text = f"The Work passed review at {refs}. The deck checks tests before merge."
                else:
                    text = f"The Work needs changes across {refs}. "
                    if not work_review.decision(current).stopped:
                        text += "Fix the findings and prepare all changes for one new Work review."
                    elif final_review.unreadable([data["findings"]]):
                        text += (
                            "The review limit is reached, and the full review text is not"
                            " available, so no final review task follows. Open a new pull request,"
                            " or ask the owner to merge on GitHub."
                        )
                    else:
                        text += (
                            "The review limit is reached. Follow the final review task the deck"
                            " sends."
                        )
                    text += "\n\n" + data["findings"]
                now = datetime.now(UTC)
                if not self.hooks.exists(key) and not self.hooks.schedule(
                    ScheduledMessage(id=key, chat_id=chat, text=text, due_at=now, created_at=now)
                ):
                    continue
                with self.pool.write() as c:
                    c.execute("UPDATE work_review_notice SET sent=1 WHERE token=?", (token,))
            receipt = self.db.load_scheduled_message(key, strict=True)
            if not receipt or receipt.chat_id != chat or receipt.state != "delivered":
                continue
            self.hooks.wake_registry.answer_reviews(
                chat, data["inputs"], request_ids=set(data["waits"])
            )
            if self.release:
                await self.release.evaluate(work)
            with self.pool.write() as c:
                c.execute("UPDATE work_review_notice SET answered=1 WHERE token=?", (token,))

    async def recover(self):
        """Every step on its own: one that fails neither stops nor hides the others."""
        steps = [self.work_notices, self.answers, self.repair_links, self.reconcile_merges]
        failed = self.troubles.steps
        failed["pending reviews"] = ""
        self.router.pending.entries  # noqa: B018 - reads the file again, which sets unread
        if self.router.pending.unread:
            failed["pending reviews"] = "The saved queue cannot be read."
        else:
            steps += [self.deliver_retries, self.transfer, self.deliver_designs]
        for step in steps:
            name = step.__name__
            try:
                ran = step()
                if ran is not None:
                    await ran
                failed[name] = ""
            except Exception as exc:
                failed[name] = str(exc) or type(exc).__name__
                log.warning("Review recovery step %s failed", name, exc_info=True)

    async def tick(self):
        if self.pool.rows("SELECT 1 FROM review_pool WHERE phase='active'"):
            await self.recover()
        for row in self.pool.rows("""SELECT * FROM review_attempt WHERE
            status IN ('stopped','dispatching','running')"""):
            token = row["token"]
            session = self.state.sessions.get(self.state.session_key_for_token(token))
            if row["status"] == "running" and review_trouble.packaged(row):
                # No session to confirm: the run's unit and its result decide (#5553).
                try:
                    await self.package(row)
                except Exception:
                    log.exception("Package review recovery deferred for %s", row["target"])
                continue
            if row["status"] in ("running", "dispatching"):
                if session and row["status"] == "dispatching":
                    self.pool.settle(token, True, "Recovered by session binding")
                continue
            if time.time() - row["stopped"] < STOP_SETTLE_S:
                continue
            try:
                await self.finish(row, getattr(session, "last_text", "") or "")
            except Exception as exc:
                log.exception("Review recovery held for %s", row["target"])
                self.troubles.why["verdict:" + token] = str(exc)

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
        group = choice.get("group")
        if group:
            receipt = (
                parts[0][1]
                + "\n\n"
                + "\n".join(
                    f"Acceptance checked for {p} at {group['inputs'][p]['head']} against "
                    f"{review_package.checked(record)}."
                    for p, record in group["records"].items()
                    if p != pull
                )
            )
            if report["verdict"] != "pass":
                receipt += "\n\n" + "\n".join(
                    "> " + line for line in str(report.get("findings") or "").splitlines()
                )
            result, reason = await self.package_receipt(
                token, issue, f"pkg-{token}-receipt", receipt
            )
            if result == "failed":
                # The issue comment has its own durable outcome. A failed post
                # must not leave the completed reviewer owning the Work.
                self.pool.hold(token, reason)
            current = await work_review_inputs.live(group)
            with self.pool.write() as c:
                if c.execute(
                    "UPDATE review_run SET state='delivered' WHERE token=? AND state='result'",
                    (token,),
                ).rowcount:
                    work_review.complete(c, group, token, report, current, time.time())
                    c.execute(
                        "UPDATE review_attempt SET status='done',stopped=? WHERE token=?",
                        (time.time(), token),
                    )
            await self.work_notices()
            return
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
        check = await router.design_accept(
            ref, comment, verdict.verdict, token, action=action, text=text
        )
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
        count = 0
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
            pass
        else:
            owner = router._review_owner(repo, number)
            if not self.pool.rows(
                "SELECT 1 FROM review_events WHERE pull=? AND head=? AND kind=?",
                (target, head, review_history.ASKED),
            ):
                facts = await review_refs.pull_facts(repo, number)
                if not facts or facts.get("state") != "MERGED":
                    raise review_refs.ReviewBusy(f"Missing review history for {target} at {head}.")
                with self.pool.write() as c:
                    c.execute(
                        "UPDATE review_attempt SET status='done' "
                        "WHERE token=? AND status='stopped'",
                        (row["token"],),
                    )
                return
            if not router._has_verdict(target, head, recovery=True):
                await router._recover_verdict(owner, [(target, head)], strict=True)
            if owner and note and not router._has_verdict(target, head, recovery=True):
                await router._recover_findings(owner, target, head, note)
            if not router._has_verdict(target, head, recovery=True):
                router.pending.check_pending_findings(target)
                facts = await review_refs.pull_facts(repo, number)
                if not facts or facts.get("state") not in ("OPEN", "CLOSED", "MERGED"):
                    raise review_refs.ReviewBusy("Pull request unread")
                if facts["state"] != "MERGED":
                    if facts["state"] == "OPEN" and not isinstance(facts.get("isDraft"), bool):
                        raise review_refs.ReviewBusy("Pull request draft status unread")
                    ready = facts["state"] == "OPEN" and not facts["isDraft"]
                    current = facts.get("headRefOid") if ready else ""
                    if ready and not review_pool.valid_head(current):
                        raise review_refs.ReviewBusy("Pull request head unread")
                    self.pool.claim_retry(
                        target,
                        head,
                        "The previous reviewer stopped without a verdict.",
                        parent=row["token"],
                        stop=(current, note),
                    )
                    self.deliver_retries()
                    return
        status = "done"
        if retry and count >= work_router.MAX_NO_VERDICT:
            status = "exhausted"
            self.pool.hold(
                row["token"],
                f"{ref} at {head} stopped without a verdict. Retries exhausted.",
            )
        elif retry:
            status = "retried"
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
