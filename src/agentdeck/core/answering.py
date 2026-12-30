"""Handing an answer to the question it names. One that names a question which is no longer
asked is not sent: it never becomes an ordinary message by itself."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..saving import NotKnown, Step
from . import records
from .records import HANDING_OVER, NOT_KNOWN, NOT_SENT, READ, Chat, Send

if TYPE_CHECKING:
    from .runner import Host, Runner

log = logging.getLogger(__name__)


async def hand_over(runner: Runner, send: Send, chat: Chat, host: Host) -> bool:
    claim = records.move(
        send, HANDING_OVER, attempt=send.attempt + 1, session=chat.session, boot=runner.boot
    )
    try:
        if not await runner._moved(Step((claim, *await runner.goes_on(chat)), durable=True)):
            return True  # cancelled meanwhile
    except NotKnown:
        if (await runner._reread(send)).attempt != send.attempt + 1:
            return True
    asked = send.asked
    try:
        async with runner.no_stops.giving():
            result = await host.answer(
                chat.worker_key or "",
                send.question or "",
                answers=asked["answers"],
                decision=asked["decision"],
            )
        if result.accepted:
            to, reason = READ, ""
        elif result.action == "uncertain":
            to, reason = NOT_KNOWN, result.reason or ""
        else:
            to, reason = NOT_SENT, result.reason or ""
    except Exception as exc:
        log.exception("handing over the answer %s failed", send.id)
        to, reason = NOT_KNOWN, f"{type(exc).__name__}: {exc}"
    send = await runner._reread(send)
    await runner._moved(Step((records.move(send, to, reason),), durable=True))
    runner._note(chat.account, chat.worker_key)
    return True


async def settle(runner: Runner, send: Send) -> bool:
    """An earlier runner stopped while it gave the answer. A question that is still asked shows
    on the page, so the person can answer it again."""
    reason = "The runner stopped while it was being given."
    await runner._moved(Step((records.move(send, NOT_KNOWN, reason),), durable=True))
    return True
