"""HTMX fragment routes. Each returns exactly what the SSE stream pushes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from .background_view import chat_background
from .choices import SHOWN, chat_choices, standin_choices
from .deps import (
    get_accounts,
    get_state,
    get_templates,
    require_access,
    resolve_session,
)
from .render import (
    render_limit_bars,
)
from .routes_helpers import helper_of_chat
from .standin import HELPER_SLUG

router = APIRouter(prefix="/partials", dependencies=[Depends(require_access)])


def _limit_bars(request: Request) -> HTMLResponse:
    return HTMLResponse(
        render_limit_bars(
            get_templates(request),
            get_accounts(request),
            get_state(request),
            request.app.state.auth_watch,
        )
    )



@router.get("/limit-bars", response_class=HTMLResponse)
async def limit_bars(request: Request) -> HTMLResponse:
    return _limit_bars(request)


@router.get("/sessions/{session_key}/background", response_class=HTMLResponse)
async def chat_background_list(request: Request, session_key: str) -> HTMLResponse:
    """What the chat has running or scheduled, read when its panel opens (#6137)."""
    resolve_session(request, session_key)
    listed = await chat_background(request.app, session_key)
    url = f"/partials/sessions/{session_key}/background"
    return get_templates(request).TemplateResponse(
        request,
        "partials/background_list.html",
        {"listed": listed, "refresh_url": url, "owner": "this chat"},
    )


@router.get("/sessions/{session_key}/choices", response_class=HTMLResponse)
async def chat_choice_list(request: Request, session_key: str) -> HTMLResponse:
    """The questions asked in the chat and what was chosen, read when the panel opens (#6604).
    In the stand-in's own chat, what it answered or left in every Work."""
    resolve_session(request, session_key)
    everywhere = helper_of_chat(request, session_key) == HELPER_SLUG
    app = request.app
    rows = await (standin_choices(app) if everywhere else chat_choices(app, session_key))
    return get_templates(request).TemplateResponse(
        request,
        "partials/choice_list.html",
        {"rows": rows, "everywhere": everywhere, "shown": SHOWN},
    )


@router.get("/sessions/{session_key}/diff", response_class=HTMLResponse)
async def worktree_diff(request: Request, session_key: str) -> HTMLResponse:
    """The chat's pending change, read on demand when its diff pane opens.

    Deliberately not a live fragment: reading a diff runs git in someone's
    checkout, so it happens when a person asks for it and not on every push.

    The chat's launch directory is read, and so is the worktree of each of its
    registered pull requests' branches; an empty one beside a changed one is
    dropped rather than shown as a blank section (#1120).

    The base branch is refreshed in the background, so this answers from the refs
    already on disk and comes back in milliseconds. When a refresh is genuinely
    in flight the fragment asks for itself once more with ``refresh=wait``, and
    that request is the one that waits for the network (#1133).
    """
    _account, session, _provider = resolve_session(request, session_key)
    context = request.app.state.assistant.session_context(session)
    pull = None
    if context is not None:
        pull = context.reviewable_pull or next(iter(context.pull_requests), None)
    checkouts: list[object] = [session.cwd]
    reader = request.app.state.worktree_diff
    wait = request.query_params.get("refresh") == "wait"
    diffs = await reader.read_many(
        checkouts,
        pull_request_base=pull.base_branch if pull else None,
        pull_request_repo=pull.repository if pull else None,
        await_refresh=wait,
    )
    # A chat that made its own worktree for its branch is not recorded there, so the
    # worktree each registered pull request's branch is checked out in is read too,
    # against that pull request's base (#2993).
    pulls = context.pull_requests if context is not None else ()
    # A pull request in a repository none of those checkouts is, as when the issue is on
    # one repository and the code in another, is looked for from a local clone, as the
    # Work page does (#3129, #3295).
    from ..chat_start import pull_request_clones

    clones = await pull_request_clones(
        request.app, pulls, (diff.repository for diff in diffs if diff.repository)
    )
    for path, branch_pull in await reader.pull_request_checkouts(checkouts, pulls, clones=clones):
        diffs += (
            await reader.read(
                path,
                pull_request_base=branch_pull.base_branch,
                pull_request_repo=branch_pull.repository,
                await_refresh=wait,
            ),
        )
    shown = [diff for diff in diffs if not diff.is_empty] or diffs[:1]
    return get_templates(request).TemplateResponse(
        request,
        "partials/session_diff.html",
        {
            "session": session,
            "diffs": shown,
            "checkouts": len(diffs),
            "pull_request": pull,
            # Asked across every checkout, not just the shown ones: a refresh can
            # turn an empty diff into a section or the other way round.
            "refreshing": any(diff.refreshing for diff in diffs),
        },
    )


@router.get("/pollers", response_class=HTMLResponse)
async def poller_instances(request: Request) -> HTMLResponse:
    """The instance list as a fragment, refreshed on a deliberate action — never self-polling."""
    from .. import project_source
    from .render import poller_context

    templates = get_templates(request)
    boards = await request.app.state.issues.resolve_instance_boards(force=True)
    shared_changes = await project_source.changed_sources(
        getattr(getattr(request.app.state.config, "poller", None), "root", project_source.ROOT)
    )
    request.app.state.poller_shared_changes = shared_changes
    return templates.TemplateResponse(
        request,
        "partials/poller_instances.html",
        poller_context(request, boards=boards, shared_changes=shared_changes),
    )
