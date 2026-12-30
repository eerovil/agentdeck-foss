"""What a chat is doing, for a test that gives a ``Session`` and no agent's file (#6869).

The deck itself never works it out so: its chat table reads the files, and
``test_chat_state``, ``test_chat_table`` and ``test_chat_door`` test that.
"""

from datetime import UTC, datetime

from agentdeck.chat_state import QUIET, State, Why, Word, Work
from agentdeck.models import BACKGROUND_ACTIVITIES, BACKGROUND_TASK_ACTIVITY, Session
from agentdeck.quota_retry import message_for


def from_scan(session: Session, others_work: bool = False) -> State:
    """In the state's words, what the test wrote on the session. ``others_work``: a helper chat
    of it does, by the same."""
    background = session.thinking and session.activity in BACKGROUND_ACTIVITIES
    others = None
    life = session.last_progress or session.last_activity
    # Helpers count until ten minutes after their last sign of life, as in ``chat_state``.
    helpers = session.subagent_count and life and datetime.now(UTC) < life + QUIET
    if background or helpers or others_work:
        command = background and session.activity == BACKGROUND_TASK_ACTIVITY
        others = Work(None, life, sure=True, command=command and not helpers and not others_work)
    own = session.thinking and not background
    if own:
        word, why = Word.WORKING, Why.TURN
    elif session.question:
        word, why = Word.ASKS, Why.QUESTION
    elif others:
        word, why = Word.WORKING, Why.OTHERS
    elif session.turn_failed and session.automatic_retry_at:
        word, why = Word.LIMITED, Why.LIMIT
    elif session.turn_failed:
        word, why = Word.FAILED, Why.FAILURE
    elif session.stalled:
        word, why = Word.RESTING, Why.WENT_QUIET
    else:
        word, why = Word.RESTING, Why.FINISHED
    return State(
        word,
        why,
        session.key,
        life_at=session.last_progress or session.last_activity,
        turn_open=own,
        others=others,
        command=bool(others and others.command),
        question=session.question,
        limit_until=session.automatic_retry_at if session.turn_failed else None,
    )


def retry_for(session: Session, **at):
    """The message that waits for the limit of this session to end."""
    return message_for(session, from_scan(session), **at)
