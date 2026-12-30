"""Read-only parts of a chat. The saved state owns the word, the page adds elapsed time."""

from __future__ import annotations

import time

from ... import step_questions
from ...chat_state import QUIET, Why, Word
from ...memory_retry import wake_pending
from ...models import Capability
from ...providers import PROVIDERS
from ..background_view import has_background
from ..render import (
    SESSION_FRAGMENTS,
    SessionView,
    _usage_rows,
    render_chat_notes,
    resolve_activity_label,
    session_issue_chips,
    session_pull_request_chips,
)


def quiet(life: float | None, now: float) -> bool:
    return life is not None and now - life >= QUIET.total_seconds()


def status(one, session, asks=False):
    """The state line, and whether the person should see it without opening the details."""
    line = _line(one, session)
    warns = one is None or one.old_since or not one.row.state.confirmed or "No sign of life" in line
    # The records judge a chat by what stops its turn. An open question does not stop one.
    if asks and not warns and one.row.state.word == Word.RESTING:
        line = Word.ASKS.capitalize() + " · waits for your answer"
    return line, line if warns else ""


def _line(one, session):
    if one is None:
        return "No contact"
    if one.old_since:
        return "Not known"
    state = one.row.state
    label = state.word.capitalize()
    if state.why == Why.WENT_QUIET:
        return label + " · No sign of life for 10 minutes"
    if not state.confirmed:
        return label + " (not confirmed)"
    if state.word == Word.WORKING:
        now = time.time()
        if not state.turn_sure and quiet(state.life_at.timestamp() if state.life_at else None, now):
            return label + " · No sign of life for 10 minutes"
        if session.activity and session.activity.lower() != state.word:
            label += " · " + session.activity
        if state.since:
            seconds = max(0, int(now - state.since.timestamp()))
            label += f" · {seconds // 60}m {seconds % 60}s"
    return label if state.word == Word.WORKING else label + " · " + state.why.value


def panels(app, chat, session):
    env = app.state
    state = env.app_state
    table = env.chat_door.table
    one = table.one(chat) if table else None
    presentation = state.session_presentation()
    shown = presentation.display(session)
    account = next(a for a in env.accounts if a.key == session.account_key)
    provider = PROVIDERS[account.provider_id]
    box = provider.pending_interaction(account, session)
    parts = step_questions.view_parts(app, session, box)
    view = SessionView(
        current=session,
        effective=shown,
        busy=shown.thinking,
        has_background=has_background(app, session),
        active_child_sessions=presentation.active_child_sessions(session),
        issues=session_issue_chips(session),
        pull_requests=session_pull_request_chips(env.assistant.session_context(session)),
        memory_waking=wake_pending(session, env.scheduled_messages.pending_ids()),
    )
    html = env.templates.get_template
    line, warning = status(one, session, asks=bool(box))
    waits = "asks you" if line.startswith(Word.ASKS.capitalize()) else ""
    names = {"status", "use-info", "chat-model", "related-links", "subagents", "worker-exit"}
    result = {
        "head" if f.name == "status" else f.name: html(f.template).render(
            f.context(view) | {"state_word": waits}
        )
        for f in SESSION_FRAGMENTS
        if f.name in names
    }
    result.update(
        status=line,
        warning=warning,
        account=account.label,
        notes=render_chat_notes(env.templates, getattr(env, "control_db", None), chat),
    )
    result["unknown"] = not box and provider.interactions_unknown(account)
    if not result["unknown"]:
        result["questions"] = html("partials/chat_questions.html").render(
            session_key=session.key, interaction=box, advice=dict(parts["advice"])
        )
    result["steps"] = html("partials/step_questions.html").render(
        step_questions=parts["step_questions"]
    )
    return result


async def activity(templates, provider, account, session):
    """Today's line of what the agent is doing now (`partials/tool_activity.html`). Only for a
    chat that works; a question that holds the turn takes its place."""
    from ..routes_sse import _progress_age_s, _seed_recent_events

    box = provider.pending_interaction(account, session)
    if box and not box.dismissible:
        return ""
    last = await provider.last_event(account, session)
    recent = await _seed_recent_events(provider, account, session, last)
    label = resolve_activity_label(working=True, last_event=last, recent_events=recent)
    return templates.get_template("partials/tool_activity.html").render(
        label=label, elapsed_s=max(0, _progress_age_s(last)) if last else 0
    )


async def controls(request, account, session, work_id):
    from ... import voice_log
    from ..deps import get_config, get_state
    from ..routes_actions import session_title_context
    from ..routes_helpers import helper_of_chat
    from ..routes_mac_runner import session_context
    from ..routes_pages import _live_page_links, _session_list_controls_context
    from ..routes_works import new_work_form
    from ..work_view import chat_map_strip, render_chat_work_actions

    env = request.app.state
    state = get_state(request)
    provider = PROVIDERS[account.provider_id]
    git = env.assistant.session_context(session)
    repository = git.repository if git else None
    waits = provider.permission_prompts_next_turn(account, session)
    return {
        **await _session_list_controls_context(
            request, env.accounts, state, include_cwd_options=False
        ),
        **session_title_context(request, session),
        **session_context(request, session.key),
        **_live_page_links(request, session.key, work_id.split("#")[0] if work_id else ""),
        "git_context": git,
        "map_strip": chat_map_strip(request.app, work_id),
        "work_buttons": render_chat_work_actions(env.templates, request.app, work_id, session.key),
        "permission_prompts_available": Capability.PERMISSION_PROMPTS in session.capabilities,
        "permission_prompts_enabled": provider.permission_prompts_allowed(account, session),
        "permission_prompts_next_turn": waits,
        "bypass_permissions_available": Capability.BYPASS_PERMISSIONS in session.capabilities,
        "bypass_permissions_enabled": provider.bypass_permissions_on(account, session),
        "bypass_permissions_next_turn": waits,
        "voice_log_saved": voice_log.has_saved(
            get_config(request).voice.state_path, state.chat_session_keys(session.key)
        ),
        "new_work": new_work_form(
            request, session_key=session.key, issues=session.issues, repository=repository
        ),
        "rows": _usage_rows(env.accounts, state, env.auth_watch),
        "host": state.host_stats,
        "containers": getattr(state, "container_report", None),
        "active_account_key": session.account_key,
        "helper": helper_of_chat(request, session.key),
        "session_pane": request.query_params.get("pane") == "extra",
    }
