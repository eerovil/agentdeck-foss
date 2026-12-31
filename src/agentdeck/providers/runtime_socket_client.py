"""What the web's two clients of the runner share, one for Claude and one for Codex.

A reopenable httpx client over the runner's socket, a ``POST {/account-base}/{action}`` that
returns an ``InjectResult``, and a close-on-cancel so a web deploy can shut down. A subclass
gives its ``_base`` prefix, its ``refresh`` of what the runner saved, and its
``_runtime_label`` for messages.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx

from ..action_context import current_client_action_id
from ..models import InjectResult
from ..runtime_socket import runtime_socket_path  # noqa: F401 — re-exported

log = logging.getLogger(__name__)

#: Says which process sends, for the runtime's log (#5625): its program's name, pid and
#: folder. Never its arguments, which may hold a token.
SENDER_HEADER = "x-agentdeck-sender"
def _sender() -> str:
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = "?"
    program = Path(sys.argv[0] if sys.argv else "").stem
    if program == "__main__":  # ``python -m agentdeck.web_worker`` names its file instead
        program = Path(sys.argv[0]).parent.name
    return f"{quote(program) or '?'} pid={os.getpid()} cwd={quote(cwd)}"

# The errors a request meets when its connection breaks before any answer comes
# back: the socket could not be opened, or it was closed under the request. A
# timeout is not among them — that request may still be running — and neither is
# an error status, which is the runtime's own answer.
_CONNECTION_LOST = (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError)


class RuntimeSocketClient:
    """A reopenable httpx client over the runtime's Unix socket.

    Subclasses set ``_runtime_label`` (used in wire-decode and error messages)
    and implement ``_base`` (the per-account URL prefix) and ``refresh`` (re-read
    runtime-owned state after a mutating post)."""

    _runtime_label = "runner"
    def __init__(
        self,
        account,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.account = account
        # A cancelled _post() closes self._http so uvicorn can shut down promptly,
        # but a still-running web process must be able to reopen it. Keep a factory
        # so any call can lazily rebuild a closed client; otherwise a later refresh
        # would die silently and the cached runtime state would freeze forever.
        self._new_transport = (
            (lambda: transport)
            if transport is not None
            else (
                lambda: httpx.AsyncHTTPTransport(
                    uds=str(runtime_socket_path()),
                    # The runtime's uvicorn closes an idle connection after 5
                    # seconds and httpx keeps one for 5 seconds too, so a send
                    # made just under 5 seconds after the last one could go out on
                    # a connection the runtime was closing. The runtime never read
                    # it, and the message was lost with "Server disconnected
                    # without sending a response" (#2662). Dropping idle
                    # connections well before the runtime does closes that window
                    # from this side, without a runtime restart. Set here, on the
                    # transport: a client given its own transport ignores limits.
                    limits=httpx.Limits(keepalive_expiry=2.0),
                )
            )
        )
        self._http = self._make_client()

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._new_transport(),
            base_url="http://agentdeck-runtime",
            timeout=httpx.Timeout(30.0, read=None),
            headers={SENDER_HEADER: _sender()},
        )

    def _client(self) -> httpx.AsyncClient:
        # Reopen after a shutdown-path aclose() so the live process keeps syncing.
        if self._http.is_closed:
            self._http = self._make_client()
        return self._http

    @property
    def _base(self) -> str:
        raise NotImplementedError

    async def refresh(self):
        raise NotImplementedError

    async def watch(self) -> None:
        """Read what the runner saves, for as long as the account is followed."""
        raise NotImplementedError

    async def _post(self, action: str, payload: dict) -> InjectResult:
        """Ask the runner to do one thing at once, once, then read what it saved. Closes the
        socket (and re-raises) on cancel so a web-service shutdown does not block on it."""
        client_action_id = current_client_action_id()
        if client_action_id:
            payload = {**payload, "client_action_id": client_action_id}
        try:
            response = await self._client().post(f"{self._base}/{action}", json=payload)
            response.raise_for_status()
            result = InjectResult.from_wire(response.json(), source=self._runtime_label)
            await self.refresh()
            return result
        except asyncio.CancelledError:
            await self._http.aclose()
            raise
        except httpx.HTTPError as exc:
            return InjectResult(
                False,
                f"{self._runtime_label} unavailable: {exc}",
                runtime_unreachable=isinstance(exc, _CONNECTION_LOST),
                # Only a request that never connected is known to have reached nothing (#4303).
                write_uncertain=not isinstance(exc, httpx.ConnectError),
            )

    async def stop(self) -> None:
        await self._http.aclose()
