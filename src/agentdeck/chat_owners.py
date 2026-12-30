"""Which chat owns an issue or a pull request, from the deck's own records.

A Work's owner is its most recently active direct member chat; a pull request belongs to the
chat that registered it and the one Work that chat joined. Ordinary chat delivery, wake-ons,
keep-warm and notices read these facts; they decide no Work progression. Moved out of the
old Work router (#5829) when that was removed.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from .poller_engine import github_authority
from .work import WorkRef

#: A chat id and the Work it owns, as ``owner/repo#n``.
Owner = tuple[str, str]


def configured_own_logins() -> frozenset[str]:
    """The logins this host's GitHub authority config writes as (``agent.login`` and the
    App's bot), so a host whose agent account is not the default still knows its own echo."""
    try:
        config = github_authority.load_accounts()
    except github_authority.ConfigError:
        return frozenset({github_authority.DEFAULT_AGENT_LOGIN.casefold()} - {""})
    logins = {config.agent_login}
    if config.app is not None:
        logins.add(config.app.login)
    return frozenset(login.casefold() for login in logins if login)


def _latest_chat(state, chat_ids: Iterable[str], chats=None) -> str | None:
    """The most recently active of these chats, by its working leg's last activity."""
    best: tuple[datetime, str] | None = None
    floor = datetime.min.replace(tzinfo=UTC)
    for chat_id in dict.fromkeys(chat_ids):
        chat = chats.chat_by_id(chat_id) if chats else state.chat_by_id(chat_id)
        session = state.current_session_for_chat(chat) if chat is not None else None
        if session is None:
            session = state.sessions.get(chat_id)
        stamp = getattr(session, "last_activity", None) or floor
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        if best is None or stamp > best[0]:
            best = (stamp, chat_id)
    return best[1] if best else None


def _controller_chat(state, repository: str, number: int) -> str | None:
    """The chat the Work Controller started this issue's Work in (#5823), if it did."""
    start = getattr(getattr(state, "db", None), "controller_start", None)
    found = start(repository, number) if start is not None else None
    if not found:
        return None
    chat_id, session_key = found
    chat = state.chat_by_id(chat_id) if chat_id else None
    if chat is not None:
        return chat.chat_id  # an absorbed chat's id resolves to the chat that took it
    return state.chat_identity_key(session_key) if session_key else (chat_id or None)


def controller_chat_link(
    state,
    repository: str,
    number: int,
    *,
    chats: Any = None,
    starts: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[str, str] | None:
    """``(session key, path)`` of the chat the Work Controller started this issue's Work in
    (#5886), on the leg it works on now, or ``None`` when it started none or the deck holds
    no leg of that chat. A Continue keeps the chat id, so the newest leg is found by it.

    Helps the owner reach the agent: the Work page's Open chat and ``/works/<id>/chat`` read
    this, since a Controller Work's chat is not in the old router's start records.

    ``chats`` and ``starts`` are the chat map and ``Db.controller_starts`` a caller walking
    every Work already holds, so no Work reads the database again (#6358)."""
    if starts is not None:
        found = starts.get(WorkRef(repository.lower(), number).work_id)
    else:
        start = getattr(getattr(state, "db", None), "controller_start", None)
        found = start(repository, number) if start is not None else None
    if not found:
        return None
    chat_id, session_key = found
    by_id = chats.chat_by_id if chats is not None else state.chat_by_id
    chat = by_id(chat_id) if chat_id else None
    if chat is None and session_key:
        chat = state.chat_for_session(session_key, chats)
    session = state.current_session_for_chat(chat) if chat is not None else None
    key = session.key if session is not None else session_key
    if not key or key not in state.sessions:
        return None
    return key, state.chat_path_for_session(key, chats)


def owner_of_issue(
    state, repository: str, number: int, projection=None, *, controller: bool = False
) -> Owner | None:
    """The chat that owns the Work for ``repository#number``: its most recent direct member.

    ``projection`` is a caller's already-built Work grouping. The Work overview passes its
    pass snapshot's: asking ``state`` again once per card rebuilt the projection's cache
    key over every session each time, which was a sixth of the web process's busy time on a
    deck with 2,000 sessions (#3010).

    ``controller`` puts the chat the Work Controller started first, on its current leg. Only
    inter-Work messages ask for that (#5823 B13); chat notes, keep-warm and the rest keep
    the direct member.
    """
    from .work import WorkRef

    started = _controller_chat(state, repository, number) if controller else None
    if started:
        # A Work the Work Controller started: its main chat, whatever leg it is on now.
        return started, f"{repository.lower()}#{number}"
    projection = projection if projection is not None else state.work_projection()
    work = projection.get(WorkRef(repository.lower(), number))
    if work is None:
        return None
    chat = _latest_chat(state, (m.chat_id for m in work.memberships if m.direct))
    return (chat, f"{work.ref.repository}#{work.ref.number}") if chat else None


def issue_owner_of_pull(state, repository: str, number: int) -> Owner | None:
    """The chat that owns the issue of this pull request's Work (#4753): the one the release
    tells of its merge. ``owner_of_pull`` names the Work as ``owner/repo#n``."""
    placed = owner_of_pull(state, repository, number)
    if placed is None:
        return None
    work_repository, _, work_number = placed[1].rpartition("#")
    if not work_number.isdigit():
        return None
    return owner_of_issue(state, work_repository, int(work_number))


def owner_of_pull(state, repository: str, number: int) -> Owner | None:
    """The chat that registered this pull request, and the one Work that chat joined.

    ``None`` when no chat registered it, or the chat joined no Work or several: a review
    the router cannot place in exactly one Work is left to whoever asks for it by hand.
    """
    wanted = (repository.lower(), number)
    legs = {
        leg: ref.work_id
        for leg, refs in state.session_pull_requests.items()
        for ref in refs
        if ref.identity == wanted
    }
    return _place_pull(state, legs, state.work_projection)


def _place_pull(state, legs: dict[str, str], projection, chats=None) -> Owner | None:
    """``owner_of_pull``'s rule for the legs that registered one pull request.

    ``legs`` maps each leg to the Work its registration named, "" for none. A registration
    naming a Work its chat joined says what the pull request is for, so only those chats are
    weighed, however long ago the others last moved (#4125). The Work the chosen chat's
    registration named wins while the chat is still in it (#3392); otherwise the one Work the
    chat joined. ``projection`` is called only once a chat or a named Work is found, and the
    caller may hand the same projection, and one chat map (``chats``), to every pull request
    it places.
    """
    from .work import WorkRef

    def joined_named(leg: str, work_id: str) -> bool:
        ref = WorkRef.from_work_id(work_id)
        return ref is not None and any(
            (work.repository.lower(), work.number) == (ref.repository, ref.number)
            for work in projection().works_chat_joined(state.chat_identity_key(leg, chats))
        )

    named_legs = [leg for leg, work_id in legs.items() if work_id and joined_named(leg, work_id)]
    ids = (state.chat_identity_key(leg, chats) for leg in named_legs or legs)
    chat = _latest_chat(state, ids, chats)
    if chat is None:
        return None
    works = projection().works_chat_joined(chat)
    named = {
        (ref.repository, ref.number)
        for leg, work_id in legs.items()
        if state.chat_identity_key(leg, chats) == chat
        and (ref := WorkRef.from_work_id(work_id)) is not None
    }
    placed = [work for work in works if (work.repository.lower(), work.number) in named]
    if len(placed) == 1:
        works = placed
    if len(works) != 1:
        return None
    return chat, f"{works[0].repository}#{works[0].number}"


# --- a chat's newest leg and an issue's cached record (from the old keeper) ---------


def pulls_by_work(
    state, work_projection=None, only: Collection[tuple[str, int]] | None = None
) -> dict[str, tuple[str, ...]]:
    """Each Work's registered pull requests, keyed by lowercased ``owner/repo#n`` of the Work.

    One walk of the registrations and one Work projection for the whole deck (#2954): asking
    ``owner_of_pull`` for each of thousands of registered pull requests walked them all again
    and rebuilt the projection's key every time. ``work_projection`` is a caller's
    already-built Work grouping. The Work pages read this too, so they list what the release
    holds (#4125), and pass ``only``, the ``PullRequestRef.identity`` of the pull requests
    they show: placing every one of the deck's doubled the time of a Work page.
    """
    from . import work_counter

    work_counter.count(work_counter.PULL_WALK)
    legs_by_pull: dict[tuple[str, int], dict[str, str]] = {}
    for leg, refs in tuple(state.session_pull_requests.items()):
        for ref in refs:
            legs_by_pull.setdefault(ref.identity, {}).setdefault(leg, ref.work_id)
    projected = work_projection

    def projection():
        nonlocal projected
        if projected is None:
            projected = state.work_projection()
        return projected

    found: dict[str, set[str]] = {}
    chats = state.chat_snapshot()
    for (repository, number), legs in legs_by_pull.items():
        if only is not None and (repository, number) not in only:
            continue
        owner = _place_pull(state, legs, projection, chats)
        if owner is not None:
            found.setdefault(owner[1].lower(), set()).add(f"{repository}#{number}")
    return {work: tuple(sorted(pulls)) for work, pulls in found.items()}


def continued_role(db: Any, state: Any, session: Any) -> str | None:
    """The role a continuation of ``session`` gets: a keeper leg's chat goes on as its
    Work's chat, as there is no keeper leg any more (#5092)."""
    role = getattr(session, "owned_role", None)
    return "work" if role == "keeper" else role


def owner_chat(state: Any, ref: WorkRef, projection: Any = None) -> str | None:
    """The chat owning the Work now, or None."""
    owner = owner_of_issue(state, ref.repository, ref.number, projection)
    return owner[0] if owner is not None else None


def current_leg(state: Any, chat_id: str) -> Any:
    chat = state.chat_by_id(chat_id)
    leg = state.current_session_for_chat(chat) if chat is not None else None
    return leg or state.sessions.get(chat_id)


def held_steps(app: Any, ref: WorkRef) -> tuple[dict, ...]:
    """The Work's sub-issues as the cache holds them, fresh or not, without asking GitHub."""
    return tuple(held_sub_issues(getattr(app.state, "issues", None), ref)[0] or ())


def held_sub_issues(issues: Any, ref: WorkRef) -> tuple[tuple[dict, ...] | None, bool]:
    """The Work's held sub-issues and whether they are fresh: ``(None, False)`` when none is
    held or the read failed, which is not the same as an empty list."""
    if issues is None or not hasattr(issues, "held_sub_issues"):
        return None, False
    try:
        held, fresh = issues.held_sub_issues(ref.repository, ref.number)
    except Exception:  # noqa: BLE001 - unread is unknown, never none
        return None, False
    return (tuple(held), bool(fresh)) if held is not None else (None, False)


def _record(issues: Any, repository: str, number: int) -> dict | None:
    try:
        return issues.cached_issues([(repository, number)]).get((repository, number))
    except Exception:  # noqa: BLE001 - unread decides nothing
        return None


def issue_state(issues: Any, ref: WorkRef) -> str | None:
    """The issue's cached state, ``"open"`` or ``"closed"``, or None when no record is held
    or the read failed (#5092): unknown is never taken as either."""
    record = _record(issues, ref.repository, ref.number) if issues is not None else None
    state = str(record.get("state") or "").lower() if isinstance(record, dict) else ""
    return state if state in ("open", "closed") else None


def issue_open(issues: Any, ref: WorkRef) -> bool:
    """Whether the issue's cached record is read and open; an unread one is not (#5092)."""
    return issue_state(issues, ref) == "open"


def open_parent(
    issues: Any, repository: str, number: int, named: tuple[str, int] | None = None
) -> str | None:
    """The Work id of the issue's parent when that parent's cached record is open (#5092):
    the parent the payload names, else the child's cached record's. Never a GitHub call, so
    an unknown or closed parent is told nothing, as the front page's tree reads it."""
    from .work_tree import parent_ref

    if issues is None:
        return None
    if named is not None:
        parent = WorkRef(str(named[0]).lower(), int(named[1]))
    else:
        parent = parent_ref(_record(issues, repository, number))
    if parent is None or (parent.repository, parent.number) == (repository.lower(), number):
        return None
    return parent.work_id if issue_open(issues, parent) else None
