"""Switching open chats to another model in place (#5721)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import chat_owners
from ..inject import InjectionService
from ..models import Account, Capability, InjectResult, Session
from ..providers.base import SessionProvider


def saved_model(session: Session) -> str | None:
    """The model this chat's next turn runs on."""
    return session.saved_model or session.model


async def switch_model(
    injector: InjectionService,
    provider: SessionProvider,
    account: Account,
    session: Session,
    *,
    model: str | None,
    effort: str | None,
    expected_model: str | None = None,
) -> InjectResult:
    """Switch one chat. The chat's saved wish for its *next* leg is not touched."""
    if Capability.MODEL_SWITCH not in session.capabilities:
        return InjectResult(False, "this chat's model cannot be switched here")
    # Taken first, so a message sent while the switch is on its way cannot undo it.
    efforts = injector.take_queued_efforts(session.key) if effort else []
    result = await provider.set_model(
        account, session, model=model, effort=effort, expected_model=expected_model
    )
    # One that may have landed stays the newest choice.
    if not result.accepted and not result.write_uncertain:
        for item, queued_effort in efforts:
            item.effort = queued_effort
    return result


@dataclass(frozen=True)
class OpenWorkChat:
    session: Session
    model: str | None
    issue_open: bool  # False: whether the issue is open is not known


def open_work_chats(app: Any, account_key: str) -> dict[str, OpenWorkChat]:
    """The account's chats that work on a Work not known to be closed, by session key.

    Every chat working on it, not only the newest: the owner asked for all of them.
    """
    state = app.state.app_state
    found: dict[str, OpenWorkChat] = {}
    for work in state.work_projection().works:
        issue = chat_owners.issue_state(getattr(app.state, "issues", None), work.ref)
        if issue == "closed":
            continue
        for member in work.memberships:
            session = chat_owners.current_leg(state, member.chat_id) if member.direct else None
            if session is None or session.owned_role != "work":
                continue
            if session.account_key != account_key:
                continue
            known = found.get(session.key)
            found[session.key] = OpenWorkChat(
                session,
                saved_model(session),
                issue == "open" or (known is not None and known.issue_open),
            )
    return found


def movable_models(app: Any, account_key: str) -> tuple[dict[str, int], int]:
    """How many open Work chats that can be switched run on each model, and of how many,
    switchable or not, the model or whether the issue is open is not known."""
    counts: dict[str, int] = {}
    unknown = 0
    for chat in open_work_chats(app, account_key).values():
        if not chat.model or not chat.issue_open:
            unknown += 1
        elif Capability.MODEL_SWITCH in chat.session.capabilities:
            counts[chat.model] = counts.get(chat.model, 0) + 1
    return counts, unknown


async def move_open_work_chats(
    app: Any,
    injector: InjectionService,
    provider: SessionProvider,
    account: Account,
    *,
    from_model: str,
    model: str,
    effort: str | None,
) -> str:
    """Switch the account's open Work chats off ``from_model``; say what happened to each."""
    chats = open_work_chats(app, account.key)
    moved = 0
    unknown = sum(chat.model == from_model and not chat.issue_open for chat in chats.values())
    unread = sum(chat.model is None for chat in chats.values())
    failed: list[str] = []
    unconfirmed: list[str] = []
    for key, chat in chats.items():
        if chat.model != from_model or not chat.issue_open:
            continue
        # Earlier switches took time: the chat must still be the one it was.
        now = open_work_chats(app, account.key).get(key)
        if now is None or now.model != from_model or not now.issue_open:
            failed.append(f"{chat.session.title or key} (changed meanwhile)")
            continue
        result = await switch_model(
            injector,
            provider,
            account,
            now.session,
            model=model,
            effort=effort,
            expected_model=from_model,
        )
        if result.accepted:
            moved += 1
        else:
            apart = unconfirmed if result.write_uncertain else failed
            apart.append(f"{chat.session.title or key} ({result.reason})")
    said = [f"Moved {moved} open Work chat{'' if moved == 1 else 's'}"]
    if failed:
        said.append(f"{len(failed)} not moved: {'; '.join(failed)}")
    if unconfirmed:
        said.append(f"{len(unconfirmed)} may have moved: {'; '.join(unconfirmed)}")
    if unknown:
        said.append(f"{unknown} left alone: whether the issue is open is not known")
    if unread:
        said.append(f"{unread} left alone: the chat's model is not known")
    return ". ".join(said)
