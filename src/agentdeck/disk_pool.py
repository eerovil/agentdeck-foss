"""A small thread pool for calls that wait on the disk, kept apart from asyncio's default (#4881).

The web worker moves file writes and database reads off its event loop, since one waiting on a
stalled disk held every request. On asyncio's default pool those waits would take the workers
the speech routes' `asyncio.to_thread` calls need, and a burst of webhook deliveries during a
stall could leave a voice reply queued behind them. Here they queue behind each other instead.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

# Enough for a webhook burst to make progress beside a heartbeat; a stalled disk serves one
# writer at a time anyway, so more threads would only wait longer together.
POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="disk-wait")


async def run[T](func: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """`asyncio.to_thread`, on this pool."""
    return await asyncio.get_running_loop().run_in_executor(
        POOL, functools.partial(func, *args, **kwargs)
    )
