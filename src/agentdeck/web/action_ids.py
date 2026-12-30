"""One id per press, independent of whether the request is measured."""

import re
import uuid

from fastapi import Request


def supplied_action_id(request: Request) -> str | None:
    value = request.headers.get("x-agentdeck-action-id", "")
    return value if re.fullmatch(r"[A-Za-z0-9_-]{8,128}", value) else None


def action_id(request: Request) -> str:
    if not hasattr(request.state, "client_action_id"):
        request.state.client_action_id = supplied_action_id(request) or uuid.uuid4().hex
    return request.state.client_action_id
