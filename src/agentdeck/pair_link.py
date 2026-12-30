"""The private connection between the page program and the background program (#6909).

The background program listens on a Unix socket in a folder that only this user can open, and the
page program connects to it. Both are started by the web supervisor as a pair of one version.
What goes over it is pickled, so only this user's own programs may ever reach the socket.

Each way every message has a number one higher than the last. A number that does not follow, a
closed connection or another version ends the connection; the next one starts from a whole copy.
"""

from __future__ import annotations

import asyncio
import logging
import os
import pickle
import socket
import struct
import sys
from typing import Any

log = logging.getLogger(__name__)

_LENGTH = struct.Struct(">Q")
SIGN_OF_LIFE_S = 5.0
SILENT_AFTER_S = 20.0
#: What a background program ends with when its partner is of another version.
OTHER_VERSION_EXIT = 76


class Ended(ConnectionError):
    """This connection is over."""


class NotLive(RuntimeError):
    """The background program did not answer, so what was asked for is not confirmed."""

    def __init__(self, text: str = "") -> None:
        super().__init__(
            text
            or "Not confirmed: the deck's background program did not answer. Try again in a moment."
        )


class Peer:
    """One connection. Many may ``send``; one reads."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader, self._writer = reader, writer
        self._sending = asyncio.Lock()
        self._sent = self._read = 0

    def same_user(self) -> bool:
        if sys.platform != "linux":
            return True  # the folder's own rights are what keeps others out
        sock = self._writer.get_extra_info("socket")
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", raw)[1] == os.getuid()

    async def send(self, kind: str, body: Any = None) -> None:
        """Returns when it has left this program, so a slow reader slows the sender down."""
        async with self._sending:
            self._sent += 1
            packed = pickle.dumps((self._sent, kind, body), pickle.HIGHEST_PROTOCOL)
            self._writer.write(_LENGTH.pack(len(packed)))
            self._writer.write(packed)
            await self._writer.drain()

    async def read(self) -> tuple[str, Any]:
        """The next message, unpacked beside the main loop."""
        try:
            (length,) = _LENGTH.unpack(await self._reader.readexactly(_LENGTH.size))
            packed = await self._reader.readexactly(length)
        except (asyncio.IncompleteReadError, OSError) as error:
            raise Ended("the connection closed") from error
        number, kind, body = (
            await asyncio.to_thread(pickle.loads, packed)
            if length > 50_000
            else pickle.loads(packed)
        )
        self._read += 1
        if number != self._read:
            raise Ended(f"message {number} came where {self._read} was due")
        return kind, body

    def close(self) -> None:
        self._writer.close()


async def greet(peer: Peer, version: str | None) -> bool:
    """Whether the other end is of the same version. Nothing else is read before this."""
    await peer.send("hello", version)
    kind, theirs = await asyncio.wait_for(peer.read(), SILENT_AFTER_S)
    return kind == "hello" and theirs == version
