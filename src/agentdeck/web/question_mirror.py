"""[Help] Project the current form. [Danger] Claim both directions before writing."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import HTTPException

from .. import gh_cli
from .. import work_questions as wire
from ..models import Capability, PendingInteraction
from ..poller_engine.github_authority import authority_for
from ..scheduled_messages import ScheduledMessage
from ..work import WorkRef
from .deps import get_config, get_state, resolve_current_leg
from .routes_actions import SavedUploads, _answer_interaction, _reject_reserved_secret_command

log = logging.getLogger(__name__)


class QuestionChanges:
    """[Help] Wake after the web cache has the box that reconcile will read (#6005)."""

    def __init__(self, app):
        from ..services_link import SocketTransport, services_socket_path

        self.state = app.state.app_state
        self.accounts = {a.key: a for a in app.state.accounts}
        self.link = SocketTransport(lambda: services_socket_path(app.state.config))
        self.seen = {}
        self.tasks = set()

    def __call__(self, session):
        try:
            self.observe(session)
        except Exception:  # noqa: BLE001 - a hint must never interrupt session updates
            log.warning("Cannot observe questions for %s", session.key, exc_info=True)

    def observe(self, session):
        from ..providers import PROVIDERS

        key = session.key
        if key not in self.seen and Capability.INTERACT not in session.capabilities:
            return
        account = self.accounts.get(session.account_key)
        if not account:
            return
        provider = PROVIDERS[account.provider_id]
        pending = provider.pending_ids(account, session)
        box = provider.live_interaction(account, session)
        if (
            pending is None
            or provider.interactions_unknown(account)
            or provider.runtime_unreachable(account, session)
            or (box and (box.id not in pending or Capability.INTERACT not in session.capabilities))
        ):
            # Reconsider even an identical snapshot on recovery. Unknown is not empty.
            if key in self.seen:
                self.seen[key] = None
            return
        if key not in self.seen and not wire.publishable(box):
            return
        chat = self.state.chat_for_session(key)
        chat_id = chat.chat_id if chat else ""
        leg = self.state.chat_reachable_leg_key(key)
        stamp = (box, frozenset(pending), chat_id, leg)
        if self.seen.get(key) == stamp:
            return
        self.state.bus.publish("standin-observe")
        if pending:
            self.seen[key] = stamp
        else:
            self.seen.pop(key, None)
        task = asyncio.create_task(self.wake(key, chat_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def wake(self, key, chat_id):
        try:
            await self.link.call(
                "controller", "questions_changed", (), {"session_key": key, "chat_id": chat_id}
            )
        except Exception:  # noqa: BLE001 - the normal scan still reconciles the Work
            log.warning("Question wake failed for %s", key, exc_info=True)

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.link.aclose()


async def github(ref, method, path, payload=None):
    endpoint = "labels" if path == "labels" else f"issues/{path}"
    args = [
        shutil.which("gh") or "gh",
        "api",
        "-X",
        method,
        f"repos/{ref.repository}/{endpoint}",
    ]
    if payload is not None:
        args.extend(["--input", "-"])
    if method == "GET":
        args.extend(["--paginate", "--slurp"])
    code, out, err = await gh_cli.run_once(
        args,
        timeout=15,
        repo=ref.repository,
        stdin=json.dumps(payload).encode() if payload is not None else None,
    )
    if code and path.endswith("/labels") and method == "POST" and b"HTTP 422" in err:
        return []
    if code:
        raise RuntimeError(f"GitHub {method} {path} failed")
    return json.loads(out) if out else None


async def reconcile(request, store, *, work_id, session, labelled, copy=False):
    """``copy``: the Work's questions may show on its issue. Without it, nothing is posted and
    every copy already there is closed (#5989)."""
    ref = WorkRef.from_work_id(work_id)
    if ref is None:
        return
    # The Controller owns the Work claim. A timed-out HTTP call can still be finishing.
    if not hasattr(request.app.state, "question_locks"):
        request.app.state.question_locks = {}
    locks = request.app.state.question_locks
    async with locks.setdefault(work_id, asyncio.Lock()):
        life = store.lifecycle(work_id)
        started = next((e.detail for e in life if e.event == "started"), None)
        if not started or started.get("session_key") != session:
            return
        completed = life[-1].event == "completed"
        rows = store.mirrors(work_id)
        unresolved = [r for r in rows if r.phase == "sent" and not r.result.get("comment")]
        if unresolved:
            pages = await github(ref, "GET", f"{ref.number}/comments?per_page=100")
            for row in unresolved:
                matches = [
                    c["id"]
                    for page in pages
                    for c in page
                    if c["user"]["login"].casefold() == row.result["bot"]
                    and c["body"] == row.result["body"]
                ]
                if len(matches) == 1:
                    store.settle(row.action_id, "done", {"comment": matches[0]})
                else:
                    log.warning("Verify uncertain post %s", row.action_id)
            rows = store.mirrors(work_id)
        try:
            account, leg, provider = resolve_current_leg(request, session)
        except HTTPException:
            if not completed:
                return
            leg = None
        chat = get_state(request).chat_identity_key(leg.key) if leg else None
        if chat and started.get("chat_id") and chat != started["chat_id"]:
            return
        pending, box = set(), None
        if not completed:
            if provider.runtime_unreachable(account, leg) or provider.interactions_unknown(account):
                return
            pending = provider.pending_ids(account, leg)
            if pending is None:
                return
            box = provider.live_interaction(account, leg)
            if box and (box.id not in pending or Capability.INTERACT not in leg.capabilities):
                return
        current = box.id if copy and wire.publishable(box) else None
        if current and not any(r.result["id"] == current for r in rows):
            body = wire.render(box)
            if len(wire.closed(body, current)) > 65536:
                log.warning("Oversized question for %s", work_id)
                return
            store.reserve(
                f"mirror:{work_id}:{current}",
                work_id,
                "question-mirror",
                {
                    "id": current,
                    "body": body,
                    "box": asdict(box),
                    "chat": chat,
                    "bot": authority_for(ref.repository.split("/")[0]).login.casefold(),
                },
            )
            rows = store.mirrors(work_id)

        active = False
        # Publish a replacement before retiring its predecessor. A covered box persists.
        for row in sorted(rows, key=lambda r: r.result["id"] != current):
            key, data = row.action_id, row.result
            cid = data.get("comment")
            shown = data["id"] == current
            if shown and (data["chat"] != chat or PendingInteraction.from_dict(data["box"]) != box):
                log.error("Conflicting question identity %s", key)
                store.note_mirror(key, conflict=True)
                data["conflict"] = True
            opened = (
                copy
                and data["id"] in pending
                and data["chat"] == chat
                and not data.get("answered")
                and not data.get("conflict")
            )
            if opened and not cid and shown and store.mark_sent(key):
                try:
                    posted = await github(
                        ref, "POST", f"{ref.number}/comments", {"body": data["body"]}
                    )
                except gh_cli.GitHubRefusal:
                    store.note_mirror(key, phase="new")
                    raise
                cid = posted["id"]
                store.settle(key, "done", {"comment": cid})
            if cid and (data.get("editing") or bool(data.get("closed")) == opened):
                # If the response is lost, the next pass writes the then-desired body.
                store.note_mirror(key, editing=True)
                body = data["body"] if opened else wire.closed(data["body"], data["id"])
                await github(ref, "PATCH", f"comments/{cid}", {"body": body})
                store.note_mirror(key, closed=not opened, editing=False)
            active |= bool(opened and cid)
        if active and not labelled:
            path = f"{ref.number}/labels"
            labels = await github(ref, "POST", path, {"labels": ["kysymys"]})
            if not any(label["name"] == "kysymys" for label in labels):
                await github(ref, "POST", "labels", {"name": "kysymys", "color": "FBCA04"})
                await github(ref, "POST", path, {"labels": ["kysymys"]})
        elif (
            labelled
            and not active
            and not any(r.phase == "sent" and not r.result.get("comment") for r in rows)
        ):
            await github(ref, "DELETE", f"{ref.number}/labels/kysymys")
        if chat and rows and get_config(request).inject.enabled:
            await receive(request, store, ref, leg, chat, box)


async def receive(request, store, ref, leg, chat, box):
    mirrors = {r.result["id"]: r for r in store.mirrors(ref.work_id)}
    for item in store.mirrors(ref.work_id, "board-answer"):
        key, data, cid = item.action_id, item.result["data"], item.result["cid"]
        if item.phase != "new":
            continue
        row = mirrors.get(data["id"])
        if not row or row.result.get("conflict") or row.result["chat"] != chat:
            store.settle(key, "failed")
            continue
        if not row.result.get("comment"):
            continue
        snapshot = PendingInteraction.from_dict(row.result["box"])
        values = wire.choices(snapshot, data)
        if (
            cid <= row.result["comment"]
            or not values
            or get_config(request).inject.too_long(
                "".join(v for group in values.values() for v in group)
            )
        ):
            store.settle(key, "failed")
            continue
        try:
            for answer in data["answers"].values():
                if other := answer.get("other"):
                    _reject_reserved_secret_command(other.strip(), SavedUploads())
        except HTTPException:
            store.settle(key, "failed")
            continue
        if (
            not item.result.get("late")
            and not row.result.get("closed")
            and not row.result.get("answered")
        ):
            if not box or box.id != data["id"]:
                continue
            try:
                await _answer_interaction(
                    request,
                    leg.key,
                    interaction_id=box.id,
                    decision=None,
                    values=lambda q, answers=values: answers.get(q, []),
                    exact_box=box,
                    board_id=key,
                )
            except HTTPException as exc:
                if exc.status_code not in (403, 409, 503):
                    log.warning("Inspect board answer %s (%s)", key, exc.status_code)
            else:
                store.note_mirror(row.action_id, answered=cid)
                store.settle(key, "done")
                row.result["answered"] = cid
            continue
        store.note_mirror(key, late=True)
        now = datetime.now(UTC)
        messages = request.app.state.scheduled_messages
        readable = "\n".join(
            line
            for line in item.result["body"].strip().splitlines()[1:-1]
            if not line.startswith(f"<!-- {wire.PREFIX}:question-answer=")
        )
        if not messages.exists(key) and not messages.schedule(
            ScheduledMessage(
                id=key,
                chat_id=chat,
                text="Late GitHub comment (box closed, no decision) "
                f"https://github.com/{ref.repository}/issues/{ref.number}#issuecomment-{cid}\n"
                f"{readable}",
                due_at=now,
                created_at=now,
            )
        ):
            raise RuntimeError("Late comment could not be queued")
        store.settle(key, "done")
