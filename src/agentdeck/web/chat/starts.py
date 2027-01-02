"""One reservation and one core start, including the person's first message."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from fastapi import HTTPException

from ... import meta_chat, new_work
from ...chats import Chats, Kind, Refused
from ...core import records
from ...core.door import Door
from ...core.door import Refused as CoreRefused
from ...providers import PROVIDERS
from ..chat_successor import continuation_note
from ..deps import get_config, get_db, get_state, resolve_session
from ..side_chat import SUMMARY_PROMPT, moved_on, new_work_brief, side_brief
from . import attachments, sending
from .sending import NotTaken


def release(door: Door, chats: Chats, token: str) -> None:
    with attachments.protected(door):
        if not chats.start(token):
            return
        if door.fates({token: None})[token].state in ("cancelled", "not sent"):
            chats.let_go(token)


def reconcile(door: Door, chats: Chats, after: int = 0) -> int:
    """A runner can finish while the web is away. Repair links only, never restart. It looks
    at what moved after this number, 0 for everything, and gives the number to go on from."""
    moved, reached = door.saver.moved_since(after, ("core_send",))
    if not moved:
        return reached
    rows = records.sends(
        door.saver,
        "kind = 'start' AND options IS NOT NULL AND id IN (SELECT value FROM json_each(?))",
        (json.dumps([item.key for item in moved]),),
    )
    for row in rows:
        options = row.asked
        if not options.get("box"):
            continue
        if row.session and row.state not in ("handing over", "not sent", "cancelled"):
            key = f"{options['account']}:{row.session}"
            if not chats.session_of(row.id):
                chats.tie(row.id, key)
        elif row.state in ("cancelled", "not sent") and chats.start(row.id):
            release(door, chats, row.id)
    return reached


def handoff(request, session, asked, account):
    from uuid import UUID

    from ..routes_actions import (
        _continue_refusal,
        _resolved_continue_cwd,
        handoff_prompt,
        saved_new_session_defaults,
    )

    tail = get_state(request).chat_newest_leg_key(session.key)
    if asked.get("tail") != tail:
        raise NotTaken("Open the latest part of this chat.")
    reason, _ = _continue_refusal(request, tail)
    if reason:
        raise NotTaken(reason)
    cwd, reason = _resolved_continue_cwd(request, session)
    if not cwd:
        raise NotTaken(reason)
    if asked.get("account"):
        account = next((a for a in request.app.state.accounts if a.key == asked["account"]), None)
    if not account or not PROVIDERS[account.provider_id].offers_new_session(account):
        raise NotTaken("Choose an account for the new session.")
    provider = PROVIDERS[account.provider_id]
    defaults = saved_new_session_defaults(request, account, provider)
    picked = chosen(asked, provider)
    try:
        token = UUID(asked["id"]).hex
    except ValueError:
        raise NotTaken("Open this chat again.") from None
    return handoff_prompt(
        request,
        session,
        account,
        picked.get("model") or defaults.model or "",
        picked.get("effort") or defaults.effort,
        cwd,
        token,
    )


def chosen(asked, provider):
    """The model and effort picked for a new session, as today's form checks them."""
    picked = {name: str(asked[name]) for name in ("model", "effort") if asked.get(name)}
    if "model" in picked and not provider.is_valid_model(picked["model"]):
        raise NotTaken("That account does not offer the chosen model.")
    if "effort" in picked and not provider.is_valid_effort(picked["effort"]):
        raise NotTaken("That account does not offer the chosen effort.")
    return picked


async def start(request, pages, asked, signature, chat, session, text, ids):
    from ..routes_actions import (
        _continue_refusal,
        _deck_chat_cwd,
        _public_chat_url,
        _resolved_continue_cwd,
        relocation_note,
        saved_new_session_defaults,
    )
    from ..routes_works import _new_work_targets

    id = asked["id"]
    door, chats = pages.door, pages.chats
    source = asked.get("source")
    config = get_config(request).inject
    if asked["action"] not in ("next", "side", "cut") or not source:
        raise NotTaken("Choose a chat to start.")
    kind = Kind(asked["action"])
    if kind is not Kind.CUT and source != session.key:
        raise NotTaken("The chat moved. Check the message again.")
    account, original, provider = resolve_session(request, source)
    if get_state(request).chat_identity_key(source) != chat:
        raise NotTaken("That reply belongs to a different chat.")
    cwd = original.cwd
    if not cwd:
        raise NotTaken("This chat has no working folder.")
    claim = {}
    run = None
    options = dict(
        cwd=str(cwd),
        session_token=id,
        box=signature,
        delegated=False,
        parent=chat,
        why=kind.value,
        allow_over_budget=True,
    )
    if kind is Kind.NEXT:
        source = asked.get("tail")
        if not source:
            raise NotTaken("Open the latest part of this chat.")
        reason, run = _continue_refusal(request, source)
        if reason:
            raise NotTaken(reason)
        if asked.get("account"):
            account = next(
                (a for a in request.app.state.accounts if a.key == asked["account"]), None
            )
            if not account or not PROVIDERS[account.provider_id].offers_new_session(account):
                raise NotTaken("That account cannot start a chat.")
            provider = PROVIDERS[account.provider_id]
        defaults = saved_new_session_defaults(request, account, provider)
        picked = chosen(asked, provider)
        options.update(
            model=picked.get("model") or defaults.model or None,
            effort=picked.get("effort") or defaults.effort,
            past_cap=True,  # a full account does not refuse a Continue (#5598)
        )
        if asked.get("deck"):
            folder = _deck_chat_cwd(get_config(request).meta_chat)
            if not folder:
                raise NotTaken("The deck chat folder is unavailable.")
            options.update(cwd=str(folder))
            url = str(request.url_for("session_transcript", session_key=original.key))
            text = meta_chat.with_brief(text, url)
        else:
            cwd, reason = _resolved_continue_cwd(request, original)
            if not cwd:
                raise NotTaken(reason)
            options.update(cwd=str(cwd))
            text = await continuation_note(
                get_state(request),
                request.app.state.accounts,
                original,
                provider=provider,
                config=config,
                before=text + "\n\n" if text else "",
                after=relocation_note(original, cwd),
            )
        current = await asyncio.to_thread(door.chat, chat)
        options.update(role=current.role, permission_mode=current.permission_mode)
    else:
        if reason := provider.fork_refusal(account, original):
            raise NotTaken(reason)
        if kind is Kind.SIDE:
            latest = await asyncio.to_thread(provider.newest_fork, account, original)
            if not latest:
                raise NotTaken("Wait for a finished reply first.")
            line, cut = latest
            claim["instead_of"] = asked.get("instead")
            text = side_brief(source) + text
        else:
            line = asked.get("line")
            if not isinstance(line, int) or line < 1:
                raise NotTaken("Choose a finished reply.")
            cut, reason = await asyncio.to_thread(provider.fork_choice, account, original, line)
            if not cut or asked.get("cut", cut) != cut:
                raise NotTaken(reason or "That reply is no longer available.")
            if asked.get("repository"):
                target = new_work.target_for(_new_work_targets(request), asked["repository"])
                if not target:
                    raise NotTaken("Choose a repository for this Work.")
                text = new_work_brief(
                    text,
                    target.repository,
                    target.ownership_label,
                    _public_chat_url(request, source),
                )
        model, effort = provider.fork_settings(account, original)
        options.update(fork=[original.session_id, cut], model=model, effort=effort)
        claim.update(line=line, cut=cut, request=id)

    injector = request.app.state.injector

    def save():
        with attachments.protected(door):
            if known := sending.earlier(door, id, signature):
                return known
            record = door.chat(chat)
            if (
                not record
                or record.moving_to
                or session.key != f"{record.account}:{record.session}"
            ):
                raise NotTaken("This chat is moving. Open it again.")
            if kind is Kind.NEXT and record.working:
                raise NotTaken("Wait for the current turn to finish.")
            try:
                words, images, files = attachments.prepare(door, ids, config, text)
            except (OSError, ValueError):
                raise NotTaken("Attach the missing or oversized file again.") from None
            if config.too_long(words):
                raise NotTaken("The first message is too long.")
            if reason := provider.user_message_refusal(words):
                raise NotTaken(reason)
            try:
                owner, fresh = chats.claim(kind, id, source, **claim)
            except Refused as exc:
                raise NotTaken(str(exc)) from exc
            if owner.token != id:
                raise NotTaken(f"Another tab started it. Open /sessions/starting/{owner.token}")
            if not fresh:
                # The web stopped before dispatch. The lock excludes another saver and
                # closure bars any delayed copy. Don't invent the original context.
                if door.give_up(id).state == "cancelled":
                    chats.let_go(id)
                raise NotTaken("The earlier start was interrupted. Check the message again.")
            try:
                if asked.get("deck"):
                    get_db(request).record_deck_chat_start(id, meta_chat.RESET)
                # Only a Continue is the same chat; a side chat or a cut is another one.
                notes = (
                    injector.waiting_notes(session.key, id, words, files)
                    if kind is Kind.NEXT
                    else ()
                )
                return door.start(
                    id,
                    account=account.key,
                    worker_key=id,
                    sender="person",
                    text=words,
                    images=images,
                    files=files,
                    notes=notes,
                    also=(
                        chats.hand_over_statement(
                            id, newest_run=(run.work_id, run.run_id) if run else None
                        ),
                    ),
                    **options,
                )
            except CoreRefused as exc:
                if door.send_of(id) is None:
                    chats.let_go(id)
                    injector.release_notes(id)
                raise NotTaken(str(exc)) from exc

    return await asyncio.to_thread(save)


def controls(request, pages, chat, active):
    """Freeze what was displayed, including the chain end after an account return."""
    from ..routes_pages import _cold_chat
    from ..routes_works import _new_work_targets

    saved = pages.chats.chat(chat)
    if not saved or not saved.sessions:
        return {}
    account, session, provider = resolve_session(request, active)
    result = {"box_options": {}, "shelf": chat}
    origin = saved.origin
    if origin and origin.kind in (Kind.SIDE, Kind.CUT):
        main = pages.chats.chat_of(origin.source)
        if main:
            result.update(main_key=origin.source, main_chat=main.id, summary_prompt=SUMMARY_PROMPT)
            if origin.kind is Kind.SIDE:
                result.update(shelf=side_key(main, origin.token), is_side=True)
    mode = request.query_params.get("writing")
    side = saved.side_chat
    if mode == "side" and side and side.session and not request.query_params.get("replace"):
        return {"open_side": side.session}

    eligible = {}
    refusals = {}
    for leg in saved.sessions:
        try:
            a, current, agent = resolve_session(request, leg.key)
        except HTTPException:
            continue
        if reason := agent.fork_refusal(a, current):
            refusals[leg.key] = reason
        else:
            eligible[leg.key] = (a, current, agent)

    source = request.query_params.get("source", active) if mode == "cut" else active
    if mode in ("side", "cut") and source not in eligible:
        result["writing_problem"] = refusals.get(source, "That chat is no longer available.")
    elif mode == "side":
        result.update(
            shelf=side_key(saved),
            writing=mode,
            box_options=dict(action=mode, source=active, instead=side.token if side else None),
        )
    elif mode == "cut":
        line = request.query_params.get("line", "")
        a, current, agent = eligible[source]
        cut, reason = (
            agent.fork_choice(a, current, int(line))
            if line.isdecimal() and len(line) <= 19
            else (None, None)
        )
        if not cut:
            result["writing_problem"] = reason or "Choose a finished reply."
        else:
            result.update(
                shelf=f"{chat}:cut:{source}:{line}",
                writing=mode,
                repositories=_new_work_targets(request),
                box_options=dict(action=mode, source=source, line=int(line), cut=cut),
            )
    if not result.get("writing"):
        result.update(fork_legs=list(eligible), can_side=active in eligible)
        cold = _cold_chat(request, account, session, provider)
        result.update(
            next_options=dict(action="next", source=active, tail=saved.sessions[-1].key),
            cold=cold,
            side=side,
        )
    return result


def side_key(main, token=None):
    previous = ""
    for item in main.starts:
        if item.token == token:
            break
        if item.kind is Kind.SIDE:
            previous = item.token
    return main.id + ":side:" + previous


def context(request, pages, chat):
    saved = pages.chats.chat(chat)
    origin = saved and saved.origin
    if not origin or origin.kind is not Kind.SIDE:
        return "", None
    main = pages.chats.chat_of(origin.source)
    record = main and pages.door.chat(main.id)
    if not record or not record.session:
        return "", None
    key = f"{record.account}:{record.session}"
    account, session, provider = resolve_session(request, key)
    newest = provider.newest_fork(account, session)
    opening = moved_on(request, origin, key, newest)
    if not opening:
        return "", None

    def heard():
        # Under the file and admission lock. A later message might have finished first.
        current = pages.chats.start(origin.token)
        if current and (current.heard_session, current.heard_line) == (
            origin.heard_session,
            origin.heard_line,
        ):
            pages.chats.heard(origin.token, key, newest[0])

    return opening, heard


def first_deck(request, door, id, signature, text, ids):
    from ..routes_actions import _deck_chat_cwd
    from ..routes_meta_chat import _starting_token

    db, config = get_db(request), get_config(request)
    account = meta_chat.resolve_account(request.app.state.accounts, config.meta_chat.account)
    cwd = _deck_chat_cwd(config.meta_chat)
    if not account or not cwd:
        raise NotTaken("The deck chat needs an account and a working folder.")
    with attachments.protected(door):
        if known := sending.earlier(door, id, signature):
            return known
        if meta_chat.deck_chat_session_key(get_state(request), db) or _starting_token(request):
            raise NotTaken("The deck chat already exists. Open it again.")
        for token, kind, _ in db.deck_chat_starts():
            row = door.send_of(token) if kind == meta_chat.FIRST else None
            if row and row.state not in ("not sent", "cancelled"):
                raise NotTaken(f"Open /sessions/starting/{token} to see the deck chat.")
        try:
            words, images, files = attachments.prepare(door, ids, config.inject, text)
        except (ValueError, OSError):
            raise NotTaken("Attach the missing file again.") from None
        if not words.strip() or config.inject.too_long(words):
            raise NotTaken("Write a message within the size limit.")
        words = meta_chat.with_brief(words)
        if reason := PROVIDERS[account.provider_id].user_message_refusal(words):
            raise NotTaken(reason)
        db.record_deck_chat_start(id, meta_chat.FIRST)
        try:
            return door.start(
                id,
                account=account.key,
                worker_key=id,
                session_token=id,
                sender="person",
                text=words,
                role="deck",
                delegated=False,
                cwd=str(cwd),
                allow_over_budget=True,
                box=signature,
                parent="deck",
                files=files,
                images=images,
            )
        except CoreRefused as exc:
            raise NotTaken(str(exc)) from exc


def reset(request, session, record):
    return meta_chat.needs_fresh_leg(
        session,
        request.app.state.chat_door.of(session),
        busy=record.working is not False,
        now=datetime.now(UTC),
        minutes=get_config(request).meta_chat.idle_reset_minutes,
    )
