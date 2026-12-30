"""The guide pages: rules needed only sometimes, served on request (#4459, #6675).

A chat's start text names each page and the moment to read it; the full text is here, so it
costs tokens only in the chats that read it.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse

from ..agent_guide.composer import Composer
from ..agent_guide.pages import host_facts
from ..providers.instructions import GUIDE_ROUTE
from .deps import require_access

router = APIRouter(dependencies=[Depends(require_access)])


@router.get(GUIDE_ROUTE, response_class=PlainTextResponse)
async def guide_index() -> str:
    return Composer().page_index()


@router.get(GUIDE_ROUTE + "/{topic}", response_class=PlainTextResponse)
async def guide_topic(topic: str) -> str:
    composer = Composer()
    text = composer.page(topic, host_facts())
    if text is None:
        raise HTTPException(
            status_code=404,
            detail=f"no guide topic {topic!r}; topics: {', '.join(composer.pages())}",
        )
    return text
