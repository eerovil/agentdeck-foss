"""What tests put into the records of chats, from any thread, also while a loop runs."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from agentdeck.chats import Kind, Refused, Start
from agentdeck.saving import ANY_NUMBER, Statement, Step
from agentdeck.state import _reports


def save(db, change):
    """What ``change`` of ``Chats`` answers, once saved."""
    return db.saves.put((), change).result()


def tie(db, token: str, session_key: str) -> None:
    """``Db.tie_session``, which may not run on a loop's own thread."""
    with ThreadPoolExecutor(1) as beside:
        beside.submit(db.tie_session, token, session_key).result()


def rests(app, session_key: str) -> None:
    """The runner that has contact with this chat says that it rests."""
    account = session_key.rpartition(":")[0]
    joined = "INSERT OR REPLACE INTO core_joined (account, alive_at) VALUES (?, ?)"
    step = Step((Statement(joined, (account, time.time()), ANY_NUMBER),))
    with ThreadPoolExecutor(1) as beside:
        beside.submit(app.state.injector.door.saver.save, step).result()
    with_box(app, session_key)


def give_chats(db, keys) -> list:
    for key in keys:
        save(db, lambda chats, key=key: chats.own_chat(key))
    return [db.chat_for_session(key) for key in keys]


def continue_chat(db, source: str, target: str):
    save(db, lambda chats: chats.own_chat(source))
    save(db, lambda chats: chats.add_session(source, target))
    return db.chat_for_session(target)


def reserve_next(db, token: str, source: str) -> str:
    save(db, lambda chats: chats.own_chat(source))
    try:
        claimed = save(db, lambda chats: chats.claim(Kind.NEXT, token, source))
    except Refused:
        return "conflict"
    if claimed.new:
        return "new"
    return "reserved" if claimed.start.token == token else "conflict"


def reserve_cut(db, token: str, source: str, line: int, press: str | None) -> str:
    """The token of the start that stands for this press."""
    return save(
        db, lambda chats: chats.claim(Kind.CUT, token, source, line=line, request=press)
    ).start.token


def pending_next(db, source: str) -> Start | None:
    start = db.chats.start_of(source=source)
    return start if start is not None and start.session is None else None


def register(db, key: str, *pulls, issues=()) -> None:
    save(
        db,
        lambda chats: chats.add_links(
            key,
            [(ref.repository, ref.number, ref.work_id) for ref in pulls],
            [(ref.repository, ref.number) for ref in issues],
        ),
    )


def reports(db) -> dict:
    return _reports(db.chats.facts().reports)


def with_box(app, session_key):
    """Let the chat's page write: the core's table has the chat, resting. No runner runs,
    so what is sent waits."""
    door, state = app.state.injector.door, app.state.app_state
    account, _, session = session_key.rpartition(":")
    chat = state.chat_identity_key(session_key)
    insert = Statement(
        "INSERT INTO core_chats (id, account, worker_key, session, role, known)"
        " VALUES (?, ?, ?, ?, 'primary', 1)",
        (chat, account, f"w-{chat}", session),
        1,
    )
    with ThreadPoolExecutor(1) as beside:  # a save refuses to hold up a running loop
        beside.submit(door.saver.save, Step((insert,))).result()
    return app
