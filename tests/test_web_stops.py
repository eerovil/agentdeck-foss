"""What a request is told, and what ends, when the web process stops (#4738, #6625)."""

from __future__ import annotations

import asyncio

import pytest

from agentdeck import shutdown


@pytest.fixture(autouse=True)
def _clean_shutdown_state():
    shutdown.reset()
    yield
    shutdown.reset()


async def test_a_request_the_stopping_server_cancels_is_told_so_not_500():
    """#4738: a deploy cancelled a ``pre-review-done`` that had already asked for its review,
    and uvicorn answered a bare 500. The cancellation still goes on to the server."""
    from fastapi import FastAPI

    app = FastAPI()
    entered = asyncio.Event()

    @app.middleware("http")
    async def passing(request, call_next):
        return await call_next(request)

    @app.get("/slow")
    async def slow():
        entered.set()
        await asyncio.sleep(60)

    @app.get("/stream")
    async def stream():
        from fastapi.responses import StreamingResponse

        async def body():
            yield b"first"
            entered.set()
            await asyncio.sleep(60)

        return StreamingResponse(body())

    app.add_middleware(shutdown.CutOffAnswer)

    async def cut_off(path: str) -> list[dict]:
        sent: list[dict] = []
        entered.clear()
        scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "http_version": "1.1",
            "scheme": "http",
            "server": ("deck", 80),
            "client": ("127.0.0.1", 1),
        }

        async def receive():
            await asyncio.sleep(60)

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0)
        # Uvicorn's own call at the end of its graceful window.
        task.cancel(msg="Task cancelled, timeout graceful shutdown exceeded")
        with pytest.raises(asyncio.CancelledError):
            await task
        return sent

    sent = await cut_off("/slow")
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert b"may or may not have taken effect" in sent[1]["body"]
    # Not 503: the services process reads that as "nothing was sent" and sends the call again,
    # which would start a Work's agent or a reviewer twice (#4013).
    assert sent[0]["status"] == 504

    # A stream already answering is left as it was: no second response start.
    sent = await cut_off("/stream")
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [200]


@pytest.mark.parametrize("kind", ["text/event-stream", "multipart/x-mixed-replace; boundary=b"])
async def test_a_stopping_server_ends_event_streams_at_once_and_lets_requests_finish(kind):
    """#6625: a page's stream never ends by itself, so all 194 web deploys of a week waited
    out the whole graceful window. A plain request still gets that window."""
    import socket

    import httpx
    import uvicorn
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    from agentdeck.web_worker import _ReadyServer

    app = FastAPI()

    @app.middleware("http")
    async def passing(request, call_next):
        return await call_next(request)

    @app.get("/stream")
    async def stream():
        async def body():
            yield "data: first\n\n"
            await asyncio.sleep(60)

        return StreamingResponse(body(), media_type=kind)

    @app.get("/slow")
    async def slow():
        await asyncio.sleep(0.2)
        return "finished"

    app.add_middleware(shutdown.CutOffAnswer)

    class Server(_ReadyServer):
        startup = uvicorn.Server.startup

        def __init__(self, config):
            uvicorn.Server.__init__(self, config)

    listener = socket.create_server(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = Server(uvicorn.Config(app, timeout_graceful_shutdown=5, log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    async with httpx.AsyncClient(base_url=base) as client:
        async with client.stream("GET", "/stream") as response:
            lines = response.aiter_text()
            assert await anext(lines) == "data: first\n\n"
            slow_answer = asyncio.create_task(client.get("/slow"))
            await asyncio.sleep(0.05)
            server.should_exit = True
            # The stream ends cleanly, not cut mid-chunk.
            async with asyncio.timeout(2):
                assert [text async for text in lines] == []
        assert (await slow_answer).json() == "finished"
    async with asyncio.timeout(2):
        await serving
