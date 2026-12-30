"""The background program's half of the pair (#6909): what it works out, sent to the pages.

It follows the agents' files, keeps the live list of chats and builds the Works list when the page
program asks. The assistant and the jobs that only look, note and plan run here too (#6911). It
starts no job that sends or starts anything: each of those has one home, the page
program. See `.claude/codebase/architecture-runtime.md`, "Two programs".
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import pickle
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from . import github_silence, github_suspension, pair_link
from .chat_notes import TOPIC as CHAT_NOTES_TOPIC
from .models import Session
from .pair_link import Ended, Peer
from .providers import PROVIDERS
from .state import chat_topic
from .usage_move import TOPIC as USAGE_MOVES_TOPIC
from .wayfinder_map import TOPIC as MAP_TOPIC

log = logging.getLogger(__name__)

AT_MOST_EVERY_S = 0.1
#: Whole values of the state that only the scans write.
FIELDS = (
    "chat_use",
    "delegation_parents",
    "session_scan_times",
    "session_scan_revisions",
    "container_report",
)
#: Other announcements that start here and that pages hear.
TOPICS = frozenset(
    {
        "session_scans",
        "work_inputs",
        "assistant",
        "scheduled",
        CHAT_NOTES_TOPIC,
        MAP_TOPIC,
        USAGE_MOVES_TOPIC,
    }
)


def packed(value: object) -> bytes:
    return pickle.dumps(value, pickle.HIGHEST_PROTOCOL)


class Sender:
    """What one connection has been sent, and what has moved since."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._state = app.state.app_state
        self._door = app.state.chat_door
        self._accounts = {account.key: account for account in app.state.accounts}
        self._sessions: dict[str, bytes] = {}
        self._told: dict[str, tuple[Any, bytes]] = {}
        self._contexts: dict[str, Any] = {}  # each chat's pull request labels
        self._cards: tuple | None = None
        self._values: dict[str, bytes] = {}
        self._moved: set[str] = set()
        self._all = True  # anything may have moved
        self._topics: set[tuple[str, Any]] = set()
        self.woken = asyncio.Event()
        self._state.bus.taps.append(self._heard)

    def close(self) -> None:
        self._state.bus.taps.remove(self._heard)

    def _heard(self, topic: str, data: Any) -> None:
        if topic == "sessions":
            if data is None:
                self._all = True
            else:
                self._moved |= data
        elif topic.startswith("chat:") or topic in TOPICS:
            self._topics.add((topic, data))
        else:
            return
        self.woken.set()

    def _changed(self, name: str, value: object) -> bytes | None:
        new = packed(value)
        if self._values.get(name) == new:
            return None
        self._values[name] = new
        return new

    def _file(self, session: Session) -> Path | None:
        account = self._accounts.get(session.account_key)
        return account and PROVIDERS[account.provider_id].known_file(account, session.session_id)

    async def collect(self) -> dict[str, Any] | None:
        """What moved since the last call, or None. An item is compared as a whole, in its
        packed form, so no field can be forgotten."""
        first = not self._values
        everything, self._all = self._all, False
        moved, self._moved = self._moved, set()
        topics, self._topics = self._topics, set()
        sessions = self._state.sessions
        new: dict[str, bytes] = {}
        files: dict[str, str] = {}
        for count, key in enumerate(list(sessions) if everything else moved):
            if (session := sessions.get(key)) is not None:
                if self._sessions.get(key) != (item := packed(session)):
                    self._sessions[key] = new[key] = item
                    if file := self._file(session):
                        files[key] = str(file)
            if count % 200 == 199:
                await asyncio.sleep(0)
        gone = [key for key in self._sessions if key not in sessions]
        for key in gone:
            del self._sessions[key]

        table = self._door.working_table()
        rows, addresses = table.told() if table else ({}, {})
        told: dict[str, bytes] = {}
        for id, row in rows.items():
            before = self._told.get(id)
            if before is None or before[0] is not row:
                item = packed((row.state, dict(row.earlier)))
                if before is None or before[1] != item:
                    told[id] = item
                self._told[id] = (row, item)
        untold = [id for id in self._told if id not in rows]
        for id in untold:
            del self._told[id]

        held = dict(self._app.state.assistant.contexts)  # one that moved is another object
        labels = {k: packed(one) for k, one in held.items() if self._contexts.get(k) is not one}
        unlabelled = [key for key in self._contexts if key not in held]
        self._contexts = held

        values = {name: getattr(self._state, name) for name in FIELDS}
        values["silences"] = github_silence.silences()
        values["suspended"] = github_suspension.held()
        values["addresses"] = dict(addresses)
        values["boss_turns"] = self._state.boss_turn_digests
        values["table"] = (table is not None, table.old_since if table else None)
        fields = {
            name: item
            for name, value in values.items()
            if (item := self._changed(name, value)) is not None
        }
        view = self._app.state.assistant.view
        # A view says when it was made, and is equal to one made later. Before the first look
        # there is none: a program that has just started does not empty the pages' cards.
        cards = (view, [card.cause for card in view.insights])
        if view.state != "idle" and cards != self._cards:
            self._cards, fields["cards"] = cards, packed(view)
        moves = moved, topics, new, gone, told, untold, labels, unlabelled, fields
        if not (first or everything or any(moves)):
            return None
        chats = self._state.chat_snapshot()
        covered = {chat_topic(self._state.chat_identity_key(key, chats)) for key in moved}
        return {
            "whole": first,
            "sessions": new,
            "files": files,
            "gone": gone,
            "told": told,
            "untold": untold,
            "labels": labels,
            "unlabelled": unlabelled,
            "fields": fields,
            # Whom to tell. ``None``: everybody.
            "moved": None if everything else moved,
            "topics": [item for item in topics if item[0] not in covered],
        }


class LastWorks:
    """In the place of the page program's service: the last list, for who reads it here."""

    def __init__(self, app: FastAPI) -> None:
        self._app, self.overview = app, None

    def refresh_soon(self) -> None:
        """Something a pass counted has landed: the page program decides when to ask."""
        self._app.state.app_state.bus.publish("work_inputs")


class Background:
    """Serves the one page program of the pair; a newer connection takes the place of an older."""

    def __init__(self, app: FastAPI, ended: Callable[[int], object] = lambda code: None) -> None:
        self._app, self._ended = app, ended
        self._serving: asyncio.Task | None = None
        self._works: bytes | None = None
        app.state.take_in_saved = app.state.chat_facts.look
        app.state.app_state.decides_boss_turns = False

    async def serve(self, path: Path) -> asyncio.Server:
        with suppress(FileNotFoundError):
            path.unlink()
        return await asyncio.start_unix_server(self._connected, str(path))

    async def _connected(self, reader, writer) -> None:
        before, self._serving = self._serving, asyncio.current_task()
        if before is not None:
            before.cancel()
        peer = Peer(reader, writer)
        try:
            if not peer.same_user():
                log.warning("another user's program was turned away from the pair's socket")
                return
            if not await pair_link.greet(peer, self._app.state.revision):
                log.warning("the page program is of another version; ending, to be replaced")
                self._ended(pair_link.OTHER_VERSION_EXIT)
                return
            await self._serve_one(peer)
        except (Ended, OSError, TimeoutError) as error:
            log.info("the page program's connection ended: %s", error)
        except asyncio.CancelledError:
            pass  # a newer connection, or this program ends
        except Exception:
            log.exception("the page program's connection failed; it connects again")
        finally:
            peer.close()

    async def _serve_one(self, peer: Peer) -> None:
        sender = Sender(self._app)
        self._works = None
        sending = asyncio.Lock()

        async def flush() -> bool:
            async with sending:  # in the order it was collected
                if (moved := await sender.collect()) is None:
                    return False
                await peer.send("moved", moved)
                return True

        scanned = asyncio.Event()

        async def follow() -> None:
            # A list from half the accounts would read as chats that are gone.
            while not self._app.state.collector.initial_scans_finished():
                await self._app.state.collector.wait_initial_scans(pair_link.SIGN_OF_LIFE_S)
                await peer.send("alive")
            scanned.set()
            while True:
                sender.woken.clear()
                table = self._app.state.chat_door.table
                turned = asyncio.create_task(table.turned.wait() if table else asyncio.sleep(1))
                woken = asyncio.create_task(sender.woken.wait())
                try:
                    if not await flush():
                        done, _ = await asyncio.wait(
                            {turned, woken},
                            timeout=pair_link.SIGN_OF_LIFE_S,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not done:
                            await peer.send("alive")
                finally:
                    turned.cancel()
                    woken.cancel()
                await asyncio.sleep(AT_MOST_EVERY_S)

        async def answer(number: int, what: str, args: tuple) -> None:
            await scanned.wait()
            try:
                found = await self._answer(what, *args)
            except Exception as error:  # noqa: BLE001 -- told to whoever asked
                log.warning("the page program's %s failed", what, exc_info=True)
                await peer.send("answer", (number, None, f"{type(error).__name__}: {error}"))
                return
            await flush()  # what it changed is there before the answer is
            await peer.send("answer", (number, found, None))

        async def listen(tasks: asyncio.TaskGroup) -> None:
            while True:
                kind, body = await peer.read()
                if kind == "facts":
                    self._take(body)
                elif kind == "ask":
                    tasks.create_task(answer(*body))

        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(follow())
                tasks.create_task(listen(tasks))
        except* (Ended, OSError) as errors:
            raise Ended(str(errors.exceptions[0])) from None
        finally:
            sender.close()
            self._app.state.app_state.bus.elsewhere = frozenset()
            self._app.state.app_state.talks = ()

    async def _answer(self, what: str, *args: Any) -> Any:
        collector = self._app.state.collector
        if what == "load":
            return await collector.load_sessions(*args)
        if what == "open":
            if table := self._app.state.chat_door.table:
                await table.open(*args)
            return None
        if what == "scan":
            return await collector.scan_now(*args)
        if what == "works":
            return await self._build_works(*args)
        if what == "context":
            await self._app.state.take_in_saved()  # the pull request it has just registered
            if session := self._app.state.app_state.sessions.get(*args):
                await self._app.state.assistant.ensure_session_context(session)
            return None
        if what == "usage_moves":
            await self._app.state.take_in_saved()  # a leg that the page program just started
            return self._app.state.move_planner.plan(datetime.now(UTC), *args)
        if what == "stop_container":
            return await self._app.state.container_sweep.stop_unowned(*args)
        if what == "work":
            from .web.work_view import read_work_part

            ref, how = args
            return await read_work_part(self._app, ref, **how)
        raise ValueError(f"nobody answers {what!r}")

    async def _build_works(self, changed_since: datetime | None, again: bool) -> bytes | None:
        """One pass, or None when it is byte for byte the last one that was sent. ``again``: the
        page program has none, whatever was sent."""
        from .web.work_view import load_work_overview

        overview = await load_work_overview(self._app, changed_since=changed_since)
        state = self._app.state
        state.work_overview.overview = overview
        kept = (
            overview,
            getattr(state, "let_go_works", None) or {},
            getattr(state, "work_status_points", None),
            (getattr(state, "work_dates_read", None) or (None,))[0],
        )
        new = await asyncio.to_thread(packed, kept)
        if new == self._works and not again:
            return None
        self._works = new
        return new

    def _take(self, facts: dict[str, Any]) -> None:
        """What only the page program knows, for the scans and the Works list."""
        state = self._app.state.app_state
        for name, value in facts.items():
            if name == "opened":
                state.live_window.take_opened(value)
            elif name == "mute_leases":
                before, state.mute_leases = state.mute_leases, value
                for key in before.keys() | value.keys():
                    if before.get(key) != value.get(key):
                        state.reproject_mute(key)
            elif name == "followed":
                state.bus.elsewhere = value
            else:
                setattr(state, name, value)
        if "session_sent_at" in facts:  # a message is on its way: its chat's card goes
            self._app.state.assistant.request_refresh()


async def run(app: FastAPI, socket: Path) -> int:
    """Until the supervisor stops it, or its partner turns out to be of another version."""
    import signal

    from . import loop_watchdog

    ended: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    def end(code: int) -> None:
        if not ended.done():
            ended.set_result(code)

    for sign in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sign, end, 0)
    background = Background(app, end)  # before the first scan sees a person's message
    async with app.router.lifespan_context(app):
        server = await background.serve(socket)
        watch = asyncio.create_task(loop_watchdog.watch(pages=False))
        try:
            return await ended
        finally:
            watch.cancel()
            server.close()


def main(argv: list[str] | None = None) -> None:
    from .app import BACKGROUND, create_app
    from .config import config_path, load_config
    from .error_reporting import initialize_error_reporting, install_redaction_filter
    from .github_accounts import check_at_start

    parser = argparse.ArgumentParser(description="Run the web pair's background program.")
    parser.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    install_redaction_filter()
    initialize_error_reporting("web-background")
    check_at_start("web-background")
    os.umask(0o077)
    app = create_app(load_config(config_path()), BACKGROUND)
    raise SystemExit(asyncio.run(run(app, args.socket)))


if __name__ == "__main__":
    main()
