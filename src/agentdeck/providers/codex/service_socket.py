"""The core's connection to an account's Codex service (#6670).

``codex app-server --listen unix://…`` speaks WebSocket, one JSON message per frame.
``codex app-server proxy`` passes plain lines to it and hangs (#992), so the core talks
to the socket itself.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

CONNECT_RETRY_S = 0.05


class ServiceConnection:
    """Shaped like the child process it stands in for, so one reader and writer serve both.

    Ending it closes the connection only: the service and its turns go on.
    """

    stderr = None

    def __init__(self, socket: ClientConnection) -> None:
        self._socket = socket
        self._unsent = b""
        self.returncode: int | None = None
        self.stdin = self.stdout = self

    def write(self, line: bytes) -> None:
        self._unsent += line

    async def drain(self) -> None:
        message, self._unsent = self._unsent.decode().rstrip("\n"), b""
        try:
            await self._socket.send(message)
        except ConnectionClosed as exc:
            raise ConnectionResetError("the connection to the Codex service broke") from exc

    async def readline(self) -> bytes:
        try:
            return await self._socket.recv(decode=False) + b"\n"
        except ConnectionClosed:
            self.returncode = 0
            return b""

    def close(self) -> None:
        """``wait`` closes the connection."""

    def terminate(self) -> None:
        """``wait`` closes the connection."""

    def kill(self) -> None:
        self._socket.transport.abort()

    async def wait(self) -> int:
        await self._socket.close()
        self.returncode = 0
        return 0


async def connect(path: Path, *, wait_s: float, message_limit: int) -> ServiceConnection:
    """Connect to the service at ``path``, waiting while it starts."""
    async with asyncio.timeout(wait_s):
        while True:
            try:
                return ServiceConnection(
                    await unix_connect(
                        str(path),
                        uri="ws://localhost/",
                        compression=None,
                        ping_interval=None,
                        close_timeout=1,
                        max_size=message_limit,
                        # Codex drops a caller that reads too slowly.
                        max_queue=None,
                    )
                )
            except (OSError, InvalidHandshake, EOFError):
                await asyncio.sleep(CONNECT_RETRY_S)
