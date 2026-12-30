import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from agentdeck import step_questions
from agentdeck.db import Db
from agentdeck.inject import InjectionStatus, QueuedMessage
from agentdeck.models import (
    Capability,
    InjectResult,
    InteractionQuestion,
    PendingInteraction,
)
from agentdeck.scheduled_messages import (
    HOLD_EXPIRED_REASON,
    MEMORY_WAKE_MOVED,
    MEMORY_WAKE_SOURCE_PREFIX,
    QUESTION_GONE_MID_SEND_REASON,
    QUESTION_GONE_REASON,
    RUNTIME_HOLD,
    SCHEDULED_BATCH_PREFIX,
    HeldAnswer,
    ScheduledMessage,
    ScheduledMessageService,
)


async def test_dispatching_message_retries_with_stable_id_after_restart(tmp_path):
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    message = ScheduledMessage(
        id="scheduled-action-789",
        chat_id="chat-1",
        text="Wake up now",
        due_at=now - timedelta(seconds=1),
        created_at=now - timedelta(minutes=5),
    )
    assert store.record_scheduled_message(message) == message
    # This is the durable shape left when an earlier web process died after
    # claiming the row but before it could record the provider receipt.
    assert store.claim_scheduled_message(message.id) is True
    # A memory wake left mid-send to a leg the chat has since moved off (#5204): the new
    # leg's fence cannot tell whether the old one got it, so it is settled, not sent.
    moved = replace(
        message, id="memory-retry:w:d", chat_id="chat-2",
        hold_reason=f"{MEMORY_WAKE_SOURCE_PREFIX}codex:test:old",
    )
    store.record_scheduled_message(moved)
    assert store.claim_scheduled_message(moved.id) is True
    # A spec approval left mid-send (#5383) is old Work progression: it stays as it is (#5829).
    approval = replace(message, id="approve-spec:github_issue:o/r#1@30-ab:1", chat_id="chat-3")
    store.record_scheduled_message(approval)
    assert store.claim_scheduled_message(approval.id) is True
    stale_prompt = replace(message, id="work-event:pre-review:o/r#1@head:old", chat_id="chat-4")
    assert not stale_prompt.gatherable
    store.record_scheduled_message(stale_prompt)
    assert store.claim_scheduled_message(stale_prompt.id)
    unsent = replace(stale_prompt, id="work-event:pre-review:o/r#1@head", chat_id="chat-5")
    store.record_scheduled_message(unsent)

    class Injector:
        def __init__(self):
            self.ids = []

        async def start(self, _account, _session, _provider, text, **kwargs):
            assert text == "Wake up now"
            self.ids.append(kwargs["client_action_id"])
            return InjectResult(True)

        def can_queue(self, _session_key):
            return False

        async def wait_for_delivery(self, _session_key):
            return None

        def status(self, _session_key):
            return InjectionStatus(
                "accepted",
                items=(
                    QueuedMessage(
                        1,
                        "Wake up now",
                        client_action_id="scheduled-action-789",
                        state="accepted",
                    ),
                ),
            )

    injector = Injector()
    delivering = []
    delivered = []
    target = SimpleNamespace(
        account=object(),
        session=SimpleNamespace(key="codex:test:sid", capabilities=frozenset({Capability.INJECT})),
        provider=object(),
    )
    service = ScheduledMessageService(
        store,
        injector,
        lambda _chat_id: target,
        on_delivering=lambda key: delivering.append(key),
        on_delivered=lambda key, text: delivered.append((key, text)),
        still_wanted=lambda message, _session: not message.id.startswith("approve-spec:"),
    )

    await service.dispatch_due(now)
    await asyncio.gather(*service._chat_tasks.values())

    assert injector.ids == ["scheduled-action-789"]
    # Old Work approvals and notices stay as they were for migration (#5829): never
    # claimed, settled or replayed, whatever their send state.
    assert store.scheduled_message_state(stale_prompt.id) == "dispatching"
    assert store.scheduled_message_state(unsent.id) == "scheduled"
    stale = store.load_scheduled_message(approval.id)
    assert (stale.state, stale.reason) == ("dispatching", None)
    assert delivering == ["codex:test:sid"]
    assert delivered == [("codex:test:sid", "Wake up now")]
    assert store.load_visible_scheduled_messages("chat-1") == ()
    settled = store.load_scheduled_message(moved.id)
    assert (settled.state, settled.reason) == ("failed", MEMORY_WAKE_MOVED)


class _HeldInjector:
    """Delivers at once and records what it was handed."""

    def __init__(self):
        self.calls = []
        self.busy = False

    def session_busy(self, _session_key):
        return self.busy

    def awaits_answer(self, _session_key):
        return False

    async def start(self, _account, _session, _provider, text, images=None, **kwargs):
        self.calls.append((text, images, kwargs.get("files"), kwargs["client_action_id"]))
        return InjectResult(True)

    async def wait_for_delivery(self, _session_key):
        return None

    def can_queue(self, _session_key):
        return False

    def status(self, _session_key):
        return InjectionStatus(
            "accepted",
            items=tuple(
                QueuedMessage(n, text, client_action_id=action, state="accepted")
                for n, (text, _images, _files, action) in enumerate(self.calls, 1)
            ),
        )


def _held_target(*, reachable):
    """A deck-owned chat whose runtime is down until ``reachable["up"]`` is set (#2847)."""
    from agentdeck.models import Capability

    def session():
        capabilities = (
            frozenset({Capability.INJECT}) if reachable["up"] else frozenset()
        )
        return SimpleNamespace(key="codex:test:sid", capabilities=capabilities)

    provider = SimpleNamespace(
        runtime_unreachable=lambda _account, _session: not reachable["up"]
    )
    return lambda _chat_id: SimpleNamespace(
        account=object(), session=session(), provider=provider
    )


def _held(tmp_path, now, *, created_at=None, files=()):
    from agentdeck.scheduled_messages import RUNTIME_HOLD, HeldAttachment

    return ScheduledMessage(
        id="held-1",
        chat_id="chat-1",
        text="Remove the worker limits",
        due_at=now,
        created_at=created_at or now,
        hold_reason=RUNTIME_HOLD,
        attachments=tuple(HeldAttachment(path, kind) for path, kind in files),
    )


async def _sweep(service, now):
    await service.dispatch_due(now)
    await asyncio.gather(*service._chat_tasks.values())


async def test_a_held_message_waits_for_the_runtime_then_goes_once_with_its_files(tmp_path):
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    image, note = tmp_path / "1-a.upload", tmp_path / "2-b.upload"
    image.write_bytes(b"png")
    note.write_text("hello")
    message = _held(tmp_path, now, files=((image, "image"), (note, "file")))
    assert store.record_scheduled_message(message) is not None
    reachable = {"up": False}
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable=reachable))

    await _sweep(service, now)
    assert injector.calls == []
    (waiting,) = store.load_visible_scheduled_messages("chat-1")
    assert waiting.state == "scheduled"

    reachable["up"] = True
    await _sweep(service, now)
    await _sweep(service, now)
    assert injector.calls == [("Remove the worker limits", [image], [note], "held-1")]
    assert store.load_visible_scheduled_messages("chat-1") == ()


def _asked(interaction_id="tok-1", *, question_ids=("q1",), dismissible=False):
    return PendingInteraction(
        id=interaction_id,
        kind="question",
        thread_id="sid",
        turn_id=None,
        title="Pick",
        questions=tuple(
            InteractionQuestion(id=item, header="", prompt=f"{item}?") for item in question_ids
        ),
        dismissible=dismissible,
    )


class _Box:
    """A chat's question box as the delivery reads it (#4106)."""

    def __init__(self, live, *, up=False, result=None):
        self.live = live
        self.up = up
        self.result = result or InjectResult(True)
        self.answered = []

    def runtime_unreachable(self, _account, _session):
        return not self.up

    def interactions_unknown(self, _account):
        return False

    def live_interaction(self, _account, _session):
        return self.live

    async def answer_live_interaction(self, _account, _session, live, *, answers, decision):
        self.answered.append((live.id, answers, decision))
        return self.result


def _answer_row(now, asked=None, *, answers=None, decision=None, created_at=None):
    asked = asked or _asked()
    return ScheduledMessage(
        id="answer-1",
        chat_id="chat-1",
        text="q1?: yes",
        due_at=now,
        created_at=created_at or now,
        hold_reason=RUNTIME_HOLD,
        interaction_answer=HeldAnswer(
            "codex:test:sid",
            asked.id,
            asked.kind,
            asked.fingerprint(),
            {"q1": ["yes"]} if answers is None else answers,
            decision,
            keys=step_questions.question_keys(asked),
        ),
    )


def _answer_service(tmp_path, box, injector=None):
    store = Db(tmp_path / "answers.db")
    # A chat whose answer waits cannot take a new turn: only the answer's resolver finds it.
    target = SimpleNamespace(
        account=object(),
        session=SimpleNamespace(key="codex:test:sid", capabilities=frozenset()),
        provider=box,
    )
    service = ScheduledMessageService(
        store,
        injector or _HeldInjector(),
        lambda _chat_id: None,
        resolve_answer_target=lambda _chat_id: target,
    )
    return store, service


def _row(store, message_id="answer-1"):
    return store.load_scheduled_message(message_id)


async def test_a_held_answer_goes_to_the_box_once_the_runtime_is_back(tmp_path):
    now = datetime.now(UTC)
    box = _Box(_asked())
    injector = _HeldInjector()
    store, service = _answer_service(tmp_path, box, injector)
    service.schedule(_answer_row(now))

    await _sweep(service, now)
    assert box.answered == []
    assert _row(store).state == "scheduled"

    box.up = True
    await _sweep(service, now)

    assert box.answered == [("tok-1", {"q1": ["yes"]}, None)]
    assert _row(store).state == "delivered"
    assert injector.calls == []  # never an ordinary chat message
    # #4980: the replay took the question's claim, so a different answer is refused.
    from agentdeck import step_questions

    other = step_questions.answer_claims(_asked(), {"q1": ["no"]})
    assert store.claim_answers("chat-1", other)[0].answer == "yes"
    from agentdeck.models import open_questions_id

    # #5753: and that claim holds what the epic is told, a held dismissal's too.
    assert store.claimed_answers("chat-1", ["tok-1"]) == [("tok-1", "q1?", "yes")]
    box.live = _asked(open_questions_id(["q2"]), question_ids=("q2",), dismissible=True)
    service.schedule(
        replace(_answer_row(now, box.live, answers={}, decision="dismiss:q2"), id="answer-2")
    )
    await _sweep(service, now)
    assert _row(store, "answer-2").state == "delivered"
    assert store.claimed_answers("chat-1", ["codex:test:sid:q2"]) == [
        ("codex:test:sid:q2", "q2?", "dismissed without an answer")
    ]
    store.close()


async def test_a_held_answer_loses_to_an_answer_sent_as_the_runtime_returns(tmp_path):
    """#4980: the owner's direct answer and a held one both admitted by one claim."""
    from agentdeck import step_questions
    from agentdeck.scheduled_messages import QUESTION_TAKEN_REASON

    now = datetime.now(UTC)
    box = _Box(_asked(), up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))
    direct = step_questions.answer_claims(_asked(), {"q1": ["no"]})
    assert store.claim_answers("chat-1", direct)[0] is None

    await _sweep(service, now)

    row = _row(store)
    assert (row.state, row.reason) == ("failed", QUESTION_TAKEN_REASON)
    assert box.answered == []
    store.close()


async def test_a_refused_held_answer_frees_its_question_and_an_uncertain_one_does_not(tmp_path):
    from agentdeck import step_questions

    now = datetime.now(UTC)
    other = step_questions.answer_claims(_asked(), {"q1": ["no"]})
    for result, freed in (
        (InjectResult(False, "refused"), True),
        (InjectResult(False, "uncertain", write_uncertain=True), False),
    ):
        box = _Box(_asked(), up=True)
        box.result = result
        store, service = _answer_service(tmp_path / str(freed), box)
        service.schedule(_answer_row(now))
        await _sweep(service, now)
        assert _row(store).state == "failed"
        assert (store.claim_answers("chat-1", other)[0] is None) is freed
        store.close()


async def test_a_web_process_that_has_not_reached_the_runtime_keeps_an_answer_waiting(tmp_path):
    now = datetime.now(UTC)
    box = _Box(None, up=True)
    box.interactions_unknown = lambda _account: True
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))

    await _sweep(service, now)

    assert service._question_deadlines == {}  # the wait for the question has not begun
    assert _row(store).state == "scheduled"
    store.close()


async def test_a_prompt_replayed_after_the_return_is_answered_under_its_new_id(tmp_path):
    now = datetime.now(UTC)
    box = _Box(None, up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))

    await _sweep(service, now)
    assert _row(store).state == "scheduled"
    assert service.next_due(now) == service._question_deadlines["answer-1"]

    box.live = _asked("tok-2")
    await _sweep(service, now)

    assert [answer[0] for answer in box.answered] == ["tok-2"]
    assert _row(store).state == "delivered"
    assert service._question_deadlines == {}
    store.close()


async def test_a_question_that_never_returns_is_reported_after_a_minute(tmp_path):
    now = datetime.now(UTC)
    box = _Box(None, up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))

    await _sweep(service, now)
    service._question_deadlines["answer-1"] = now - timedelta(seconds=1)
    await _sweep(service, now)

    row = _row(store)
    assert (row.state, row.reason) == ("failed", QUESTION_GONE_REASON)
    assert box.answered == []
    store.close()


async def test_a_different_question_in_the_box_does_not_take_the_answer(tmp_path):
    now = datetime.now(UTC)
    box = _Box(_asked("tok-2", question_ids=("other",)), up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))

    await _sweep(service, now)
    service._question_deadlines["answer-1"] = now - timedelta(seconds=1)
    await _sweep(service, now)

    assert box.answered == []
    assert _row(store).state == "failed"
    store.close()


async def test_a_held_decision_stays_with_the_leg_that_asked(tmp_path):
    # The chat moved to leg B, which asks the very same thing: A's "accept" is not B's.
    now = datetime.now(UTC)
    legs = {
        "leg-a": _Box(None, up=True),
        "leg-b": _Box(_asked(), up=True),
    }
    store = Db(tmp_path / "answers.db")
    service = ScheduledMessageService(
        store,
        _HeldInjector(),
        lambda _chat_id: None,
        resolve_answer_target=lambda key: SimpleNamespace(
            account=object(),
            session=SimpleNamespace(key=key, capabilities=frozenset()),
            provider=legs[key],
        ),
    )
    row = _answer_row(now)
    pinned = replace(row.interaction_answer, session_key="leg-a")
    service.schedule(replace(row, interaction_answer=pinned))

    await _sweep(service, now)
    assert legs["leg-b"].answered == []
    assert _row(store).state == "scheduled"

    legs["leg-a"].live = _asked()
    await _sweep(service, now)
    assert len(legs["leg-a"].answered) == 1
    assert legs["leg-b"].answered == []
    store.close()


async def test_the_runtime_leaving_again_restarts_the_wait_for_the_question(tmp_path):
    now = datetime.now(UTC)
    box = _Box(None, up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))
    await _sweep(service, now)
    assert "answer-1" in service._question_deadlines

    box.up = False
    await _sweep(service, now)

    assert service._question_deadlines == {}
    store.close()


async def test_a_held_answer_is_given_up_after_thirty_minutes(tmp_path):
    now = datetime.now(UTC)
    box = _Box(_asked())
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now, created_at=now - timedelta(minutes=31)))

    await _sweep(service, now)

    row = _row(store)
    assert (row.state, row.reason) == ("failed", HOLD_EXPIRED_REASON)
    assert box.answered == []
    store.close()


async def test_a_cancelled_answer_is_not_delivered(tmp_path):
    now = datetime.now(UTC)
    box = _Box(_asked())
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))
    assert service.state_of("answer-1") == "scheduled" and service.state_of("nope") is None

    assert service.cancel("answer-1", "chat-1") is True
    # A cancelled row is still stored, and says so (#5028).
    assert service.exists("answer-1") and service.state_of("answer-1") == "cancelled"
    box.up = True
    await _sweep(service, now)

    assert box.answered == []
    store.close()


async def test_a_refused_answer_shows_the_runtimes_reason(tmp_path):
    now = datetime.now(UTC)
    box = _Box(_asked(), up=True, result=InjectResult(False, "interaction_not_pending"))
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))

    await _sweep(service, now)

    row = _row(store)
    assert (row.state, row.reason) == ("failed", "interaction_not_pending")
    store.close()


async def test_an_answer_left_mid_send_is_retried_only_while_its_question_is_open(tmp_path):
    now = datetime.now(UTC)
    box = _Box(_asked(), up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))
    store.claim_scheduled_message("answer-1")

    await _sweep(service, now)
    assert len(box.answered) == 1
    assert _row(store).state == "delivered"
    store.close()


async def test_an_answer_left_mid_send_with_its_question_gone_says_it_cannot_tell(tmp_path):
    now = datetime.now(UTC)
    box = _Box(None, up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))
    store.claim_scheduled_message("answer-1")

    await _sweep(service, now)
    service._question_deadlines["answer-1"] = now - timedelta(seconds=1)
    await _sweep(service, now)

    row = _row(store)
    assert (row.state, row.reason) == ("failed", QUESTION_GONE_MID_SEND_REASON)
    assert box.answered == []
    store.close()


async def test_an_answer_whose_first_send_lost_its_reply_never_claims_it_was_not_sent(tmp_path):
    # The runtime took the answer and the reply was lost: the question closes, which is
    # the answer working, and the row must not tell the person to give it again.
    now = datetime.now(UTC)
    box = _Box(None, up=True)
    store, service = _answer_service(tmp_path, box)
    row = _answer_row(now)
    tried = replace(row.interaction_answer, attempted=True)
    service.schedule(replace(row, interaction_answer=tried))

    await _sweep(service, now)
    service._question_deadlines["answer-1"] = now - timedelta(seconds=1)
    await _sweep(service, now)

    settled = _row(store)
    assert settled.interaction_answer.attempted
    assert (settled.state, settled.reason) == ("failed", QUESTION_GONE_MID_SEND_REASON)
    assert settled.may_have_reached_the_agent
    assert box.answered == []
    store.close()


async def test_a_tried_answer_out_of_time_says_it_may_have_been_sent(tmp_path):
    from agentdeck.scheduled_messages import HOLD_EXPIRED_MID_SEND_REASON

    now = datetime.now(UTC)
    box = _Box(_asked(), up=False)
    store, service = _answer_service(tmp_path, box)
    row = _answer_row(now, created_at=now - timedelta(minutes=31))
    tried = replace(row.interaction_answer, attempted=True)
    service.schedule(replace(row, interaction_answer=tried))

    await _sweep(service, now)

    settled = _row(store)
    assert (settled.state, settled.reason) == ("failed", HOLD_EXPIRED_MID_SEND_REASON)
    assert settled.may_have_reached_the_agent
    store.close()


async def test_the_runtime_leaving_mid_delivery_leaves_the_row_for_the_question_to_settle(
    tmp_path,
):
    now = datetime.now(UTC)
    lost = InjectResult(False, "runtime unavailable", runtime_unreachable=True)
    box = _Box(_asked(), up=True, result=lost)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now))

    await _sweep(service, now)
    assert _row(store).state == "dispatching"

    box.result = InjectResult(True)
    await _sweep(service, now)
    assert _row(store).state == "delivered"
    store.close()


async def test_an_open_question_answer_goes_on_when_one_of_its_questions_closed(tmp_path):
    now = datetime.now(UTC)
    answered = _asked("questions-old", question_ids=("q1", "q2"), dismissible=True)
    live = _asked("questions-new", question_ids=("q2", "q3"), dismissible=True)
    box = _Box(live, up=True)
    store, service = _answer_service(tmp_path, box)
    row = _answer_row(now, answered, answers={"q1": ["yes"], "q2": ["no"]})
    epic = ("parent", "keeper", "child", row.chat_id, row.interaction_answer.session_key)
    old = replace(row.interaction_answer, epic=epic)
    service.schedule(replace(row, id="previous", interaction_answer=old))
    assert service.cancel("previous", row.chat_id)
    service.schedule(row)

    await _sweep(service, now)

    assert box.answered == [("questions-new", {"q2": ["no"]}, None)]
    # The child replayed q2 only. The cancellation still applies to q1.
    assert _row(store, "previous").interaction_answer.keys == {"q1": old.keys["q1"]}
    held = _answer_row(now, answered, answers={"q2": ["no"]}).interaction_answer
    assert not held.still_open_in(
        replace(live, questions=(replace(live.questions[0], allow_other=True),))
    )
    assert not replace(held, keys=None).still_open_in(live)
    assert replace(held, keys=None).still_open_in(answered)
    store.close()


async def test_a_held_dismissal_needs_its_own_question_open(tmp_path):
    now = datetime.now(UTC)
    answered = _asked("questions-old", question_ids=("q1", "q2"), dismissible=True)
    live = _asked("questions-new", question_ids=("q2",), dismissible=True)
    box = _Box(live, up=True)
    store, service = _answer_service(tmp_path, box)
    service.schedule(_answer_row(now, answered, answers={}, decision="dismiss:q1"))

    await _sweep(service, now)

    assert box.answered == []
    store.close()


async def test_a_held_message_is_reported_unsent_after_thirty_minutes(tmp_path):
    from agentdeck.scheduled_messages import HOLD_EXPIRED_REASON

    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    note = tmp_path / "1-a.upload"
    note.write_text("hello")
    message = _held(
        tmp_path, now, created_at=now - timedelta(minutes=30), files=((note, "file"),)
    )
    store.record_scheduled_message(message)
    injector = _HeldInjector()
    service = ScheduledMessageService(
        store, injector, _held_target(reachable={"up": False})
    )

    await _sweep(service, now)

    (failed,) = store.load_visible_scheduled_messages("chat-1")
    assert (failed.state, failed.reason) == ("failed", HOLD_EXPIRED_REASON)
    assert failed.text == "Remove the worker limits"
    assert not note.exists()
    assert injector.calls == []


async def test_a_held_message_whose_files_are_gone_is_not_sent_without_them(tmp_path):
    from agentdeck.scheduled_messages import ATTACHMENTS_LOST_REASON

    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    kept, lost = tmp_path / "1-a.upload", tmp_path / "2-b.upload"
    kept.write_text("still here")
    store.record_scheduled_message(
        _held(tmp_path, now, files=((kept, "file"), (lost, "file")))
    )
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable={"up": True}))

    await _sweep(service, now)

    (failed,) = store.load_visible_scheduled_messages("chat-1")
    assert (failed.state, failed.reason) == ("failed", ATTACHMENTS_LOST_REASON)
    assert not kept.exists()
    assert injector.calls == []


async def test_a_wake_on_message_waits_for_the_runtime_instead_of_failing(tmp_path):
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    store.record_scheduled_message(
        ScheduledMessage(
            id="wake-on:1",
            chat_id="chat-1",
            text="Your pull request merged",
            due_at=now,
            created_at=now - timedelta(hours=2),
        )
    )
    reachable = {"up": False}
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable=reachable))

    await _sweep(service, now)
    assert injector.calls == []
    # Not a held send, so it is neither shown in the chat nor given up after 30 minutes.
    assert store.load_visible_scheduled_messages("chat-1") == ()

    reachable["up"] = True
    await _sweep(service, now)
    assert [call[3] for call in injector.calls] == ["wake-on:1"]


async def test_a_deck_message_gains_the_voice_line_as_it_goes(tmp_path):
    """The line is asked for when the row goes, and the row keeps its own text (#3875)."""
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    for id_ in ("wake-on:1", "wake-on:2"):
        store.record_scheduled_message(
            ScheduledMessage(id=id_, chat_id="chat-1", text="Merged", due_at=now, created_at=now)
        )
    injector = _HeldInjector()
    asked = []

    def voice_line(message, target):
        asked.append((message.id, target.session.key))
        return "(Voice mode: speak.)" if message.id == "wake-on:1" else ""

    service = ScheduledMessageService(
        store, injector, _held_target(reachable={"up": True}), voice_line=voice_line
    )
    await _sweep(service, now)
    assert [call[0] for call in injector.calls] == ["Merged\n\n(Voice mode: speak.)", "Merged"]
    assert asked == [("wake-on:1", "codex:test:sid"), ("wake-on:2", "codex:test:sid")]


def _deck_rows(store, now, *ages):
    """Wake-on rows in chat-1 that fell due ``ages`` seconds ago, oldest first."""
    for n, age in enumerate(ages, 1):
        due = now - timedelta(seconds=age)
        store.record_scheduled_message(
            ScheduledMessage(
                id=f"wake-on:{n}", chat_id="chat-1", text=f"Merged #{n}", due_at=due,
                created_at=due,
            )
        )


def _gathering(store, injector, **kwargs):
    return ScheduledMessageService(
        store,
        injector,
        _held_target(reachable={"up": True}),
        gathers=lambda chat_id: chat_id == "chat-1",
        voice_line=lambda message, _target: (
            "(Voice mode: speak.)" if message.id.startswith(SCHEDULED_BATCH_PREFIX) else ""
        ),
        **kwargs,
    )


async def test_the_deck_chats_messages_that_arrive_together_go_as_one(tmp_path, monkeypatch):
    """Deck messages wait until no more arrive and the chat's turn ends, then
    go as one message with the batch's voice line, each still delivered as itself (#5228).
    A row that is not a deck message goes at once, beside them."""
    # Longer than the real second, so a slow host cannot run past it mid-test.
    monkeypatch.setattr("agentdeck.scheduled_messages.GATHER_QUIET", timedelta(seconds=8))
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    _deck_rows(store, now, 30, 2)
    store.record_scheduled_message(_held(tmp_path, now))
    injector = _HeldInjector()
    delivered = []
    service = _gathering(
        store, injector, on_delivered=lambda key, text: delivered.append((key, text))
    )

    await _sweep(service, now)
    assert [call[3] for call in injector.calls] == ["held-1"]
    # A pass that sent something leaves the gathering to a fresh one, which the finished
    # delivery wakes (#5228 review).
    assert service._wake.is_set()
    await _sweep(service, now)
    quiet = service.next_due(datetime.now(UTC))
    assert quiet is not None and abs((quiet - now).total_seconds() - 6) < 1

    # Quiet long enough, but the chat runs a turn: they wait for it, 5 minutes at most.
    store.cancel_scheduled_message("wake-on:2", "chat-1")
    store.record_scheduled_message(
        ScheduledMessage(id="wake-on:3", chat_id="chat-1", text="Merged #3",
                         due_at=now - timedelta(seconds=20), created_at=now)
    )
    injector.busy = True
    await _sweep(service, now)
    assert len(injector.calls) == 1
    limit = service.next_due(datetime.now(UTC))
    assert limit is not None and abs((limit - now).total_seconds() - 270) < 1

    injector.busy = False
    await _sweep(service, now)
    (text, _images, _files, action), = injector.calls[1:]
    assert action.startswith(SCHEDULED_BATCH_PREFIX)
    assert text == (
        "AgentDeck: 2 deck messages arrived together. Name each one in your reply. Ask at "
        "most one question, the one that matters most; say the others are waiting, and ask "
        "them in later turns.\n\nMessage 1 of 2:\nMerged #1\n\nMessage 2 of 2:\nMerged #3"
        "\n\n(Voice mode: speak.)"
    )
    assert [store.scheduled_message_state(key) for key in ("wake-on:1", "wake-on:3", action)] == [
        "delivered"
    ] * 3
    assert delivered[-2:] == [("codex:test:sid", "Merged #1"), ("codex:test:sid", "Merged #3")]
    # The transcript's copy, voice line taken off, shows as the deck's own message, and
    # the batch row is no person's held send.
    shown = text.removesuffix("\n\n(Voice mode: speak.)")
    assert list(store.deck_message_ids("chat-1", [shown])) == [shown]
    assert [row.id for row in store.load_visible_scheduled_messages("chat-1")] == []
    assert service.next_due(datetime.now(UTC)) is None


async def test_a_deck_message_stored_while_another_is_sent_is_waited_for(tmp_path, monkeypatch):
    """Two deck messages quiet long enough, and a third stored while a held send is handed
    over: the gathering waits for the third to go quiet too, never sending the two
    without it (#5228 review)."""
    # Longer than the real second, so a slow host cannot run past it mid-test.
    monkeypatch.setattr("agentdeck.scheduled_messages.GATHER_QUIET", timedelta(seconds=8))
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    _deck_rows(store, now, 30, 20)
    store.record_scheduled_message(_held(tmp_path, now))

    arrived = []

    class _Arriving(_HeldInjector):
        async def start(self, *args, **kwargs):
            late = datetime.now(UTC)
            arrived.append(late)
            store.record_scheduled_message(
                ScheduledMessage(id="wake-on:3", chat_id="chat-1", text="Merged #3",
                                 due_at=late, created_at=late)
            )
            return await super().start(*args, **kwargs)

    injector = _Arriving()
    service = _gathering(store, injector)
    await _sweep(service, now)
    await _sweep(service, datetime.now(UTC))
    assert [call[3] for call in injector.calls] == ["held-1"]
    quiet = service.next_due(datetime.now(UTC))
    # Measured from the third's own due time, not the test's start: on a loaded host the
    # held send can begin over a second after ``now`` (#5546).
    assert quiet is not None and abs((quiet - arrived[0]).total_seconds() - 8) < 0.01


async def test_only_as_many_as_fit_one_message_go_together(tmp_path):
    """A batch stops at the deck's length limit; the rest go next, one alone as itself."""
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    _deck_rows(store, now, 30, 20, 10)
    injector = _HeldInjector()
    service = _gathering(store, injector, too_long=lambda text: "Merged #3" in text)

    await _sweep(service, now)
    await _sweep(service, now)
    assert [call[3] for call in injector.calls][1:] == ["wake-on:3"]
    assert "Merged #1" in injector.calls[0][0] and "Merged #2" in injector.calls[0][0]
    assert injector.calls[1][0] == "Merged #3"


async def test_restart_discards_stored_weekly_notices_before_delivery(tmp_path):
    store = Db(tmp_path / "agentdeck.db")
    due = datetime.now(UTC) - timedelta(seconds=30)
    prefix = "AgentDeck review notice. "
    pause = prefix + "Weekly review allowance reached. Code and design starts are paused."
    clock = prefix + "Cannot verify the pinned weekly review allowance. Starts are on hold."
    handoff = prefix + "Review handoff pending. New reviews are queued."

    def save(n, text, chat="chat-1", source="review-"):
        row = ScheduledMessage(
            id=f"{source}{n:032x}", chat_id=chat, text=text, due_at=due, created_at=due
        )
        store.record_scheduled_message(row)
        return row.id

    obsolete = [save(1, pause), save(2, clock), save(3, pause, "chat-2")]
    genuine = save(4, handoff)
    unrelated = save(5, clock, "chat-2", "wake-on:")
    uncertain = save(6, pause, "chat-3")
    assert store.claim_scheduled_message(uncertain)
    injector = _HeldInjector()
    injector.busy = True
    service = _gathering(store, injector)
    await _sweep(service, datetime.now(UTC))
    assert all(store.scheduled_message_state(key) == "cancelled" for key in obsolete)
    assert store.scheduled_message_state(genuine) == "scheduled"
    injector.busy = False
    await _sweep(service, datetime.now(UTC))
    assert sorted((call[3], call[0]) for call in injector.calls) == sorted(
        [(genuine, handoff), (unrelated, clock), (uncertain, pause)]
    )


async def test_a_work_notice_wake_alone_keeps_its_leg_and_goes_only_while_wanted(tmp_path):
    """A Work notice's wake (#5333) goes in the batch form even alone: its own text, the
    batch's voice line, and its leg kept on the row for a retry. One whose note another
    message already carried is cancelled, not sent."""
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC) - timedelta(seconds=30)
    for id_ in ("work-notice-wake:a", "work-notice-wake:b"):
        store.record_scheduled_message(
            ScheduledMessage(id=id_, chat_id="chat-1", text="Notes above.", due_at=now,
                             created_at=now)
        )
    injector = _HeldInjector()
    service = _gathering(
        store, injector, still_wanted=lambda message, _session: message.id.endswith(":a")
    )

    await _sweep(service, datetime.now(UTC))
    (text, _images, _files, action), = injector.calls
    assert action.startswith(SCHEDULED_BATCH_PREFIX)
    assert text == "Notes above.\n\n(Voice mode: speak.)"
    assert store.scheduled_message_state("work-notice-wake:a") == "delivered"
    assert store.scheduled_message_state("work-notice-wake:b") == "cancelled"
    (batch,) = store._query(
        "SELECT hold_reason FROM scheduled_messages WHERE id = ?", (action,)
    )
    assert batch[0].startswith(f"{SCHEDULED_BATCH_PREFIX}codex:test:sid\n")


async def test_a_batch_left_mid_send_goes_again_only_as_it_went_to_its_own_leg(tmp_path):
    """A retry sends the same bytes, frozen voice line and all, under the same id; a chat
    that moved leg meanwhile gets nothing, and the batch and its members say so (#5228).
    A failed batch shows in the chat as one unsent message, with its reason, as a refused
    one does: nothing else would show it (#5228 review)."""
    from agentdeck.scheduled_messages import BATCH_MOVED

    now = datetime.now(UTC)
    for leg in ("codex:test:sid", "codex:test:other"):
        store = Db(tmp_path / f"{leg.rsplit(':', 1)[1]}.db")
        _deck_rows(store, now, 30, 20)
        batch = ScheduledMessage(
            id=f"{SCHEDULED_BATCH_PREFIX}{leg}", chat_id="chat-1", text="Two together",
            due_at=now, created_at=now, state="dispatching",
            hold_reason=f"{SCHEDULED_BATCH_PREFIX}{leg}\n(Voice mode: speak.)",
        )
        assert store.form_scheduled_batch(batch, ["wake-on:1", "wake-on:2"]) is True
        # A member already gone stops a second batch from taking it.
        assert store.form_scheduled_batch(replace(batch, id="batch:x"), ["wake-on:1"]) is False
        injector = _HeldInjector()
        service = ScheduledMessageService(
            store, injector, _held_target(reachable={"up": True}),
            gathers=lambda _chat_id: True, voice_line=lambda _message, _target: "",
        )
        await _sweep(service, now)
        keys = ("wake-on:1", "wake-on:2", batch.id)
        states = [store.scheduled_message_state(key) for key in keys]
        if leg == "codex:test:sid":
            assert injector.calls == [
                ("Two together\n\n(Voice mode: speak.)", None, None, batch.id)
            ]
            assert states == ["delivered"] * 3
            assert store.load_visible_scheduled_messages("chat-1") == ()
        else:
            assert injector.calls == []
            assert states == ["failed"] * 3
            assert {row.reason for row in store.scheduled_batch_members(batch.id)} == set()
            assert store._query(
                "SELECT DISTINCT reason FROM scheduled_messages WHERE state = 'failed'", ()
            ) == [(BATCH_MOVED,)]
            (shown,) = store.load_visible_scheduled_messages("chat-1")
            assert (shown.id, shown.text, shown.reason) == (batch.id, "Two together", BATCH_MOVED)
            # The old leg may have got it: the row says so, and asks to look first.
            html = _held_html(shown)
            assert "May have been sent" in html and "Check the chat before" in html
            assert ">Not sent</span>" not in html and "Copy the text" not in html

    class _Refusing(_HeldInjector):
        async def start(self, *_args, **_kwargs):
            return InjectResult(False, "sending is turned off")

    store = Db(tmp_path / "refused.db")
    _deck_rows(store, now, 30, 20)
    await _sweep(_gathering(store, _Refusing()), now)
    (shown,) = store.load_visible_scheduled_messages("chat-1")
    assert shown.state == "failed" and shown.reason == "sending is turned off"
    assert "Message 1 of 2:\nMerged #1" in shown.text and "Merged #2" in shown.text
    assert [store.scheduled_message_state(f"wake-on:{n}") for n in (1, 2)] == ["failed"] * 2
    assert ">Not sent</span>" in _held_html(shown) and "send it again" in _held_html(shown)

    # Taken by the queue and failed there: the queue's own "Not sent" row shows it and
    # sends it again, so the batch row steps aside rather than show a second, stale one.
    class _FailingLater(_HeldInjector):
        def status(self, _session_key):
            (_text, _images, _files, action), = self.calls
            return InjectionStatus("failed", items=(
                QueuedMessage(1, _text, client_action_id=action, state="failed",
                              reason="the turn failed"),
            ))

    store = Db(tmp_path / "queued.db")
    _deck_rows(store, now, 30, 20)
    failing = _FailingLater()
    await _sweep(_gathering(store, failing), now)
    (_text, _images, _files, action), = failing.calls
    assert store.scheduled_message_state(action) == "cancelled"
    assert [store.scheduled_message_state(f"wake-on:{n}") for n in (1, 2)] == ["failed"] * 2
    assert store.load_visible_scheduled_messages("chat-1") == ()


def _held_html(*rows):
    """The chat's held-message rows as the page draws them."""
    from fastapi.templating import Jinja2Templates

    from agentdeck.web.render import register_filters

    templates = Jinja2Templates(
        directory=str(Path(__file__).parents[1] / "src/agentdeck/web/templates")
    )
    register_filters(templates)
    return templates.get_template("partials/held_messages.html").render(
        held_messages=rows, session_key="k"
    )


async def test_a_held_message_waits_until_the_chat_can_take_it_again(tmp_path):
    """The runtime is back but the chat's controls are not projected yet (#2847)."""
    from agentdeck.models import Capability

    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    store.record_scheduled_message(_held(tmp_path, now))
    projected = {"inject": False}
    provider = SimpleNamespace(runtime_unreachable=lambda _account, _session: False)

    def target(_chat_id):
        capabilities = frozenset({Capability.INJECT}) if projected["inject"] else frozenset()
        return SimpleNamespace(
            account=object(),
            session=SimpleNamespace(key="codex:test:sid", capabilities=capabilities),
            provider=provider,
        )

    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, target)

    await _sweep(service, now)
    assert injector.calls == []
    (waiting,) = store.load_visible_scheduled_messages("chat-1")
    assert waiting.state == "scheduled"

    projected["inject"] = True
    await _sweep(service, now)
    assert [call[3] for call in injector.calls] == ["held-1"]


async def test_a_row_left_mid_send_waits_for_the_runtime_before_its_retry(tmp_path):
    """A web crash during handoff must not turn the retry into a failure (#2847 review)."""
    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    store.record_scheduled_message(_held(tmp_path, now))
    assert store.claim_scheduled_message("held-1") is True
    reachable = {"up": False}
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable=reachable))

    await _sweep(service, now)
    assert injector.calls == []
    (row,) = store.load_visible_scheduled_messages("chat-1")
    assert row.state == "dispatching"

    reachable["up"] = True
    await _sweep(service, now)
    assert [call[3] for call in injector.calls] == ["held-1"]


async def test_a_row_left_mid_send_whose_files_are_gone_is_not_replayed(tmp_path):
    from agentdeck.scheduled_messages import ATTACHMENTS_LOST_MID_SEND_REASON

    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    kept, lost = tmp_path / "1-a.upload", tmp_path / "2-b.upload"
    kept.write_text("still here")
    store.record_scheduled_message(
        _held(tmp_path, now, files=((kept, "file"), (lost, "image")))
    )
    assert store.claim_scheduled_message("held-1") is True
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable={"up": True}))

    await _sweep(service, now)

    (failed,) = store.load_visible_scheduled_messages("chat-1")
    assert (failed.state, failed.reason) == ("failed", ATTACHMENTS_LOST_MID_SEND_REASON)
    assert kept.read_text() == "still here"
    assert injector.calls == []


async def test_a_held_row_left_mid_send_is_also_given_up_after_thirty_minutes(tmp_path):
    """#2847 review: a dispatching held row is bounded too, and says it may have gone."""
    from agentdeck.scheduled_messages import HOLD_EXPIRED_MID_SEND_REASON

    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    note = tmp_path / "1-a.upload"
    note.write_text("hello")
    store.record_scheduled_message(
        _held(tmp_path, now, created_at=now - timedelta(minutes=31), files=((note, "file"),))
    )
    assert store.claim_scheduled_message("held-1") is True
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable={"up": False}))

    await _sweep(service, now)

    (failed,) = store.load_visible_scheduled_messages("chat-1")
    assert (failed.state, failed.reason) == ("failed", HOLD_EXPIRED_MID_SEND_REASON)
    assert note.read_text() == "hello"
    assert injector.calls == []


async def test_a_held_row_behind_a_waiting_wake_on_row_still_expires(tmp_path):
    """#2847 review: a wake-on row waiting ahead must not hide a held row's limit."""
    from agentdeck.scheduled_messages import HOLD_EXPIRED_REASON

    store = Db(tmp_path / "agentdeck.db")
    now = datetime.now(UTC)
    store.record_scheduled_message(
        ScheduledMessage(
            id="wake-on:3",
            chat_id="chat-1",
            text="Your pull request merged",
            due_at=now - timedelta(hours=1),
            created_at=now - timedelta(hours=1),
        )
    )
    store.record_scheduled_message(_held(tmp_path, now - timedelta(minutes=31)))
    injector = _HeldInjector()
    service = ScheduledMessageService(store, injector, _held_target(reachable={"up": False}))

    await _sweep(service, now)

    (failed,) = store.load_visible_scheduled_messages("chat-1")
    assert (failed.id, failed.state, failed.reason) == ("held-1", "failed", HOLD_EXPIRED_REASON)
    assert injector.calls == []
    # The wake-on row still waits for the runtime.
    assert [m.id for m in store.load_due_scheduled_messages(now)] == ["wake-on:3"]


async def test_a_chat_change_landing_with_a_wake_still_releases_waiting_chats():
    """#2865: a chat change and a `_wake` landing together used to keep `_blocked`, so the
    next pass skipped the waiting chat and its due rows waited for another chat change."""
    import asyncio
    from types import SimpleNamespace

    from agentdeck.events import EventBus
    from agentdeck.scheduled_messages import ScheduledMessageService

    bus = EventBus()
    store = SimpleNamespace(load_due_scheduled_messages=lambda now: [], next_scheduled_due=None)
    service = ScheduledMessageService(store, None, lambda _chat: None, bus=bus)
    service.next_due = lambda now: None
    service._blocked.add("chat-1")
    with bus.subscribe("sessions") as sessions:
        waiting = asyncio.create_task(service._wait_for_change(sessions))
        await asyncio.sleep(0)
        bus.publish("sessions", "chat-1")
        service._wake.set()
        # Judge by the task, not the clock: a stalled runner may wake late with it done (#5540).
        await asyncio.wait({waiting}, timeout=10.0)
        assert waiting.done(), "the wait did not finish within 10 s"
        waiting.result()
    assert service._blocked == set()


async def test_restart_preserves_legacy_work_outbox_without_sending_it(tmp_path):
    store = Db(tmp_path / "old-batch")
    now = datetime.now(UTC)
    leg = "codex:test:sid"
    batch = ScheduledMessage(
        id=f"{SCHEDULED_BATCH_PREFIX}{leg}",
        chat_id="chat-1",
        text="Two together",
        due_at=now,
        created_at=now,
        state="dispatching",
        hold_reason=f"{SCHEDULED_BATCH_PREFIX}{leg}\n",
    )
    keys = ["wake-on:1", "work-event:pre-review:o/r#2@head:old"]
    for key in keys:
        store.record_scheduled_message(replace(batch, id=key, state="scheduled", hold_reason=None))
    assert store.form_scheduled_batch(batch, keys)
    for key, state, at, message in (
        ("approve-spec:", "scheduled", now, "approval"),
        ("approve-spec:second", "dispatching", now, "another approval"),
        ("work-event:pre-review:", "scheduled", now + timedelta(seconds=3), "checklist"),
        ("wake-on:old-watch", "scheduled", now, "AgentDeck watch: reopen and check"),
        ("ordinary", "scheduled", now, "ordinary message"),
    ):
        store.record_scheduled_message(
            replace(batch, id=key, state=state, hold_reason=None, text=message, due_at=at)
        )
    assert store.next_scheduled_message_due(now) is None
    protected = (*keys, batch.id, "approve-spec:", "approve-spec:second",
                 "work-event:pre-review:", "wake-on:old-watch")
    def snapshot():
        return {key: store.load_scheduled_message(key) for key in protected}

    before = snapshot()
    assert all(before.values())
    injector = _HeldInjector()
    for _ in range(2):
        service = ScheduledMessageService(store, injector, _held_target(reachable={"up": True}))
        await _sweep(service, now + timedelta(seconds=5))
    assert len(injector.calls) == 1
    assert store.scheduled_message_state("ordinary") == "delivered"
    assert snapshot() == before
    # Kept rows owe nothing: not pending, and no keep-warm or handoff for them (#5822).
    legacy = {"approve-spec:", "approve-spec:second", "work-event:pre-review:", "wake-on:old-watch"}
    assert not legacy & store.pending_scheduled_message_ids()
    assert batch.id not in store.pending_scheduled_message_ids()
    store.record_scheduled_message(
        replace(batch, id="keeper:old", chat_id="chat-2", state="scheduled", hold_reason=None)
    )
    assert store.chat_has_undelivered_message("chat-2") is False  # no keep-warm for it
    later = now + timedelta(days=1)  # past the ordinary delivery: only unsent rows count
    assert "chat-1" not in store.scheduled_message_handoffs(now + timedelta(seconds=5), later)
    store.close()
