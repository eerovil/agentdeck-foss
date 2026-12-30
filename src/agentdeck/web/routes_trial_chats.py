"""One list and one chat drawn from the new chat table, on a trial copy only (#6719).

``scripts/trial_copy.py`` sets ``server.trial_chats``; the live deck has none of this. The pages
go when today's pages draw from the table (#6721).
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from ..chat_state import Word
from ..chat_table import ChatTable, Listing, One
from .deps import get_config, get_templates, require_access

log = logging.getLogger(__name__)
router = APIRouter(prefix="/trial/chats", dependencies=[Depends(require_access)])

_PING_S = 20.0
# Another program than this one makes the change, through a connection of its own.
_NAME = (
    "import sys; from pathlib import Path; from agentdeck.chats import By, Chats;"
    " Chats(Path(sys.argv[1])).name(sys.argv[2], sys.argv[3], By.PERSON)"
)


def _table(request: Request) -> ChatTable:
    table = request.app.state.chat_door.table
    if table is None or not hasattr(table, "listing"):  # a pair's copy holds no list (#6909)
        raise HTTPException(404)
    return table


Table = Annotated[ChatTable, Depends(_table)]


@router.get("")
async def show_list(request: Request, table: Table, newest: int = 50) -> Response:
    seen = table.listing(newest) if table.ready.is_set() else None
    return _page(request, seen, one=None, rows=seen.rows if seen else ())


@router.get("/marks")
async def follow_mark(
    table: Table, mark: str, chat: str = "", newest: int = 50
) -> StreamingResponse:
    """Says ``moved`` once the page has another mark than the one it was drawn with."""

    async def stream() -> AsyncIterator[str]:
        yield ": here\n\n"  # the answer's head leaves with its first words
        while True:
            turned = table.turned
            seen: Listing | One | None = table.one(chat) if chat else table.listing(newest)
            if table.ready.is_set() and (seen.mark if seen else "") != mark:
                yield "event: moved\ndata:\n\n"
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(turned.wait(), _PING_S)
                continue
            yield ": ping\n\n"

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


@router.get("/{id}")
async def show_chat(request: Request, id: str, table: Table) -> Response:
    if not table.ready.is_set():
        return _page(request, None, one=None, rows=())
    seen = await table.open(id)
    if seen is None:
        raise HTTPException(404, "There is no such chat.")
    return _page(request, seen, one=seen, rows=seen.helpers)


@router.post("/{id}/title", status_code=204)
async def name_chat(
    request: Request, id: str, table: Table, title: Annotated[str, Form(max_length=200)]
) -> None:
    seen = table.one(id)
    if seen is None or not title.strip():
        raise HTTPException(404 if seen is None else 422)
    database = Path(get_config(request).history.db_path).expanduser()
    session = seen.row.chat.sessions[-1].key
    other = await asyncio.create_subprocess_exec(
        *(sys.executable, "-c", _NAME, str(database), session, title.strip())
    )
    if await other.wait():
        raise HTTPException(500, "The other program could not save the title.")


def _page(request: Request, seen: Listing | One | None, **what) -> Response:
    words = {Word.ASKS: "warn", Word.WORKING: "live", Word.LIMITED: "crit", Word.FAILED: "crit"}
    return get_templates(request).TemplateResponse(
        request, "trial_chats.html", {"seen": seen, "colours": words, **what}
    )
