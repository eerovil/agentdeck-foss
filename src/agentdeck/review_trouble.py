"""Owner notices about review problems that often clear by themselves (#5624).

Each services sweep reads what is wrong now from the stored state, so a notice goes out only
for a problem that has lasted ``WAIT_S``. A problem that ended loses its row, and the same one
coming back starts a new wait. A problem nothing can be said about this sweep keeps its row and
its clock, and nothing is sent for it. Final failures do not wait: they are ``review_alert``."""

import json
import logging
import time
import uuid
from datetime import UTC, datetime

from . import review_authority, review_pool, review_refs
from .meta_chat import deck_chat_session_key
from .scheduled_messages import ScheduledMessage
from .wake_on import STOP_SETTLE_S

log = logging.getLogger(__name__)

WAIT_S = 15 * 60
#: How long a started review may have no chat before it counts as unconfirmed.
UNCONFIRMED_S = 120
UNSTARTED = ("waiting", "prepared", "dispatching", "refused")
#: An older head's dispatch counts too: a reviewer may have started on it.
NOT_STARTED = f"""SELECT rowid,* FROM review_attempt a WHERE status IN {UNSTARTED}
 AND (status='dispatching'
  OR rowid=(SELECT max(rowid) FROM review_attempt b WHERE b.target=a.target))"""


def packaged(row):
    try:
        return json.loads(row["choice"] or "{}").get("route") == "package"
    except ValueError:
        return False


def finding_for_work(row, verdicts):
    """Whether an answer is a Work's finding, which only its "told" receipt delivers."""
    pull = "github_issue:" + row["target"]
    return not verdicts and json.loads(row["context"]).get("work", pull) != pull


def delivered(events, action, pull, finding):
    key = f"request:{action}:{pull}"
    return any(
        e.key in (f"findings:{action}:told", f"findings:{action}:deferred")
        or e.key.startswith(f"findings:{action}:deferred:")
        or (
            not finding
            and not e.data.get("historical")
            and "pending_message" not in e.data
            and not e.data.get("pending_pass")
            and (e.key == key or e.key.startswith(key + ":"))
        )
        for e in events
    )


def unknown(key, unsure):
    """Whether this key, or its whole kind, could not be judged."""
    return key in unsure or key.partition(":")[0] + ":" in unsure


class Troubles:
    def __init__(self, pool, router, state, db, hooks, config):
        self.pool = pool
        self.router = router
        self.state = state
        self.db = db
        self.hooks = hooks
        self.config = config
        self.forget()

    def forget(self):
        """Nothing has run yet this sweep, so nothing is known about what only a run shows."""
        self.steps = {}  # recovery step -> "" or why it failed
        self.designs = {}  # recovery step -> {design key: why}, set once the step is through
        self.why = {}  # key of a stored problem -> why this sweep's try at it failed

    async def send(self):
        """One sweep's notices. Every problem is judged on its own."""
        try:
            idle = self._without_account()
            with self.pool.write() as c:
                due = self._record(c, idle)
            ready = [key for key, target in due if await self._wanted(key, target)]
            # With no deck chat the decision waits too, so it is never made on old facts.
            chat = deck_chat_session_key(self.state, self.db)
            if not chat:
                if ready:
                    log.warning("Owner review notices pending: %s", ", ".join(ready))
                return
            if ready:
                self._decide(ready, idle)
            for row in self.pool.rows("SELECT * FROM review_trouble WHERE state='sending'"):
                try:
                    self._schedule(row, chat)
                except Exception:
                    log.exception("Review notice not sent: %s", row["text"])
        finally:
            self.forget()

    def _record(self, c, idle):
        found, unsure = self._read(c, idle)
        now = time.time()
        for key, (text, _) in found.items():
            c.execute(
                """INSERT INTO review_trouble(key,since,text) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET text=excluded.text WHERE state='open'""",
                (key, now, text),
            )
        due = []
        for row in c.execute("SELECT * FROM review_trouble").fetchall():
            key = row["key"]
            if unknown(key, unsure):
                continue
            if key not in found:
                # One on its way out is finished first, under the id it already has.
                c.execute("DELETE FROM review_trouble WHERE key=? AND state!='sending'", (key,))
            elif row["state"] == "open" and now - row["since"] >= WAIT_S:
                due.append((key, found[key][1]))
        return due

    def _decide(self, keys, idle):
        """Look once more and commit to sending in one write, so a problem another process
        ended a moment ago is not sent, and a crash after this sends under the same id."""
        with self.pool.write() as c:
            found, unsure = self._read(c, idle)
            for key in keys:
                if unknown(key, unsure):
                    continue
                if key not in found:  # back before the next sweep, it waits from the start
                    c.execute("DELETE FROM review_trouble WHERE key=? AND state='open'", (key,))
                else:
                    c.execute(
                        """UPDATE review_trouble SET state='sending',message=?,text=?
                        WHERE key=? AND state='open'""",
                        ("review-" + uuid.uuid4().hex, found[key][0], key),
                    )

    def _schedule(self, row, chat):
        now = datetime.now(UTC)
        if self.hooks.exists(row["message"]) or self.hooks.schedule(
            ScheduledMessage(
                id=row["message"],
                chat_id=self.state.chat_identity_key(chat),
                text="AgentDeck review notice. " + row["text"],
                due_at=now,
                created_at=now,
            )
        ):
            with self.pool.write() as c:
                c.execute("UPDATE review_trouble SET state='sent' WHERE key=?", (row["key"],))

    async def _wanted(self, key, target):
        """False for a review of a pull request that is a draft or over, or a design of a
        closed issue: nobody waits for it. It is looked at again after another full wait. An
        unread one is wanted."""
        if not target:
            return True
        repo, _, number = target.removeprefix("design:").partition("#")
        try:
            if target.startswith("design:"):
                over = await review_refs.target_closed(repo, int(number))
            else:
                facts = await review_refs.pull_facts(repo, int(number))
                over = facts and (facts.get("state") != "OPEN" or facts.get("isDraft"))
        except Exception:
            log.warning("Cannot read %s for a review notice", target, exc_info=True)
            return True
        if over:
            with self.pool.write() as c:
                c.execute("UPDATE review_trouble SET since=? WHERE key=?", (time.time(), key))
        return not over

    # --- what is wrong now ---

    def _read(self, c, idle):
        """``key -> (text, target)`` for what is wrong now, and the keys or kinds that
        cannot be judged this time. The target is set where its state on GitHub matters."""
        found, unsure = {}, set()
        families = {
            "verdict:": self._verdicts,
            "start:": lambda c, unsure: self._starts(c, unsure, idle),
        }
        recovering = {
            "answer:": self._answers,
            "merge:": self._merges,
            "transfer:": self._transfers,
            "design:": self._designs,
            "pass:": self._steps,
        }
        if self.pool.active(c):
            families |= recovering
        else:
            unsure |= recovering.keys()  # recovery does not run during a handoff
        for family, read in families.items():
            try:
                found |= read(c, unsure)
            except Exception:
                log.exception("Review troubles unread: %s", family)
                unsure.add(family)
        return found, unsure

    def _answers(self, c, unsure):
        from .poller_engine.intake import parse_verdicts

        found = {}
        for row in c.execute("""SELECT * FROM review_answer JOIN review_attempt USING(token)
                WHERE processed IN (0,3)""").fetchall():
            pull, action = row["target"], row["action"]
            key = "answer:" + action
            try:
                finding = finding_for_work(row, parse_verdicts(row["command"]))
                if delivered(review_authority.history(c, pull.lower()), action, pull, finding):
                    continue
            except Exception:
                # The saved answer starts the clock. Whether it arrived is not known.
                log.warning("Review history of %s unread", pull, exc_info=True)
                unsure.add(key)
            found[key] = (
                f"A review answer for {pull} is saved but not passed on. Answer {action}.",
                pull,
            )
        return found

    def _without_account(self):
        """Targets no account can review now: target -> why, "", or None when unread."""
        idle = {}
        for row in self.pool.rows(NOT_STARTED):
            try:
                idle[row["target"]] = (
                    ""
                    if review_pool.choose(self.config, row["target"])
                    else review_pool.without_account(self.config, row["target"])
                )
            except Exception:
                log.warning("Accounts for %s unread", row["target"], exc_info=True)
                idle[row["target"]] = None
        return idle

    def _starts(self, c, unsure, idle):
        """One problem per run of tries, from its first refusal until a try has its chat, so
        the same start is told once whatever state it has reached."""
        found, active = {}, self.pool.active(c)
        running = c.execute("SELECT rowid,* FROM review_attempt WHERE status='running'")
        for row in [*c.execute(NOT_STARTED), *running]:
            target = row["target"]
            launched = row["status"] in ("dispatching", "running")
            if launched and self._has_chat(row["token"]):
                continue
            if row["status"] == "running" and packaged(row):
                continue  # a package run's unit decides
            first = row["token"]
            refused = first if row["status"] == "refused" else None
            # A refused start leaves a new waiting attempt, so the tries in a row are one.
            for attempt in c.execute(
                """SELECT token,status FROM review_attempt WHERE target=? AND head=?
                AND generation=? AND rowid<? ORDER BY rowid DESC""",
                (target, row["head"], row["generation"], row["rowid"]),
            ):
                if attempt["status"] not in UNSTARTED or (
                    attempt["status"] == "dispatching" and self._has_chat(attempt["token"])
                ):
                    break
                first = attempt["token"]
                if attempt["status"] == "refused":
                    refused = refused or first
            key = "start:" + first
            if launched:
                if row["started"] < time.time() - UNCONFIRMED_S:
                    text = f"Unconfirmed review of {target}. Check {row['token']}."
                    # Running, it is told whatever became of its pull request.
                    found[key] = (text, "" if row["status"] == "running" else target)
                else:
                    unsure.add(key)  # its chat may still come
                continue
            if not active:
                unsure.add(key)  # a handoff starts nothing, but a stalled start may hold it up
                continue
            if refused:
                said = c.execute(
                    "SELECT result FROM work_actions WHERE action_id=?",
                    ("review-start:" + refused,),
                ).fetchone()
                why = "its start was refused. " + str((said and said["result"]) or "")
            elif idle.get(target):
                model = review_pool.model_for(target, self.config.review.pool_account)
                why = f"no {model} account can run it: {idle[target]}."
            else:
                if idle.get(target) is None:
                    unsure.add(key)
                continue
            found[key] = (f"The review of {target} has not started: {why}".rstrip(), target)
        return found

    def _verdicts(self, c, unsure):
        return {
            (key := "verdict:" + row["token"]): (
                f"Could not verify the verdict for {row['target']}. Review held. "
                f"{self.why.get(key, '')}".rstrip(),
                "",
            )
            for row in c.execute(
                """SELECT * FROM review_attempt a WHERE status='stopped' AND stopped<=?
                AND NOT EXISTS (SELECT 1 FROM review_answer WHERE token=a.token
                AND processed IN (0,3))""",
                (time.time() - STOP_SETTLE_S,),
            )
        }

    def _has_chat(self, token):
        return bool(self.state.sessions.get(self.state.session_key_for_token(token)))

    def _merges(self, c, unsure):
        return {
            "merge:" + row["action"]: (
                f"Verify merge of {row['pull']} into {row['base']} "
                f"before releasing {row['action']}.",
                "",
            )
            for row in c.execute("SELECT * FROM review_merge")
        }

    def _transfers(self, c, unsure):
        return {
            (key := f"transfer:{row['source']}:{target}"): (
                f"Transfer held for {target} at {head}. {self.why.get(key, '')}".rstrip(),
                "",
            )
            for row in c.execute("SELECT * FROM review_transfer WHERE status='queued'")
            for target, head in json.loads(row["payload"])
        }

    def _designs(self, c, unsure):
        found = {}
        for failed in self.designs.values():
            for key, why in failed.items():
                text = f"Design review of {key[7:]} is not queued. {why}"
                found[key] = (text, key.rpartition(":")[0])
        # What each step would have looked at, unknown when that step did not get through.
        entries = self.router.pending.entries
        if self.router.pending.unread:
            unsure.add("design:")
        if "deliver_designs" not in self.designs:
            unsure |= {
                f"{row['target']}:{row['head'].removeprefix('comment-')}"
                for row in c.execute(
                    """SELECT target,head FROM review_attempt
                    WHERE status='waiting' AND target LIKE 'design:%'"""
                )
            }
        for entry in entries.values():
            if entry.get("kind") != "design" or not entry.get("comment"):
                continue
            key = f"design:{entry['issue']}:{entry['comment']}"
            if not entry.get("chat"):
                if "transfer" not in self.designs:
                    unsure.add(key)
            elif not entry.get("verdict_comment"):
                found[key] = (
                    "Verify original review verdict for " + entry["chat"],
                    "design:" + entry["issue"],
                )
        return found

    def _steps(self, c, unsure):
        known = {f"pass:{step}" for step in self.steps}
        for row in c.execute("SELECT key FROM review_trouble WHERE key LIKE 'pass:%'"):
            if row["key"] not in known:
                unsure.add(row["key"])
        return {
            f"pass:{step}": (f"Review recovery incomplete: {step.replace('_', ' ')}. {why}", "")
            for step, why in self.steps.items()
            if why
        }
