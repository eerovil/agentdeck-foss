"""What Reading makes of made-up conversation files (#6720); names follow Acceptance there.

``check`` cuts every file after each line and inside each, saves the notes as text between the
two halves, and wants the facts of one whole read.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agentdeck.deck_notices import KEEP_WARM_TEXT
from agentdeck.reading import CLAUDE, CODEX
from agentdeck.reading.on import Row, Seen, read_on

START = datetime(2026, 12, 1, 10, tzinfo=UTC)


def at(number: int) -> datetime:
    return START + timedelta(seconds=number)


def written(lines: list[dict]) -> list[bytes]:
    """Each line a second after the one before."""
    stamped = ({"timestamp": at(n).isoformat(), **line} for n, line in enumerate(lines, 1))
    return [json.dumps(line).encode() + b"\n" for line in stamped]


def saved(rows: dict[str, Row]) -> dict[str, Row]:
    """As they come back from the disposable file."""
    back = json.loads(json.dumps(rows))
    return {name: Row(row[0], Seen(*row[1]), *row[2:]) for name, row in back.items()}


def given(program, rows):
    return {fact.name: fact.give(rows[fact.name].note) for fact in program.facts}


def check(program, folder: Path, lines: list[dict], **how) -> dict:
    raw = written(lines)
    path = folder / "one.jsonl"
    path.write_bytes(b"".join(raw))
    whole = given(program, read_on(path, program, {}, **how))
    for count in range(len(raw)):
        for half in (b"", raw[count][: len(raw[count]) // 2]):
            path.write_bytes(b"".join(raw[:count]) + half)
            first = saved(read_on(path, program, {}, **how))
            assert first["opening"].line == count  # a half-written line waits
            with path.open("ab") as file:
                file.write(raw[count][len(half) :] + b"".join(raw[count + 1 :]))
            assert given(program, read_on(path, program, first, **how)) == whole, (count, half)
    return whole


# --- Claude Code


def user(content, **more) -> dict:
    return {"type": "user", "cwd": "/work", "message": {"role": "user", "content": content}, **more}


def says(*blocks, stop="end_turn", **more) -> dict:
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    message = {"id": "m1", "model": "opus", "content": content, "stop_reason": stop}
    return {"type": "assistant", "message": message | more.pop("message", {}), **more}


def call(id: str, name: str, **given) -> dict:
    return says({"type": "tool_use", "id": id, "name": name, "input": given}, stop="tool_use")


def result(id: str, said: str = "done", **own) -> dict:
    block = {"type": "tool_result", "tool_use_id": id, "content": said}
    return user([block], toolUseResult=own or said)


def queue(operation: str, content: str | None = None) -> dict:
    said = {} if content is None else {"content": content}
    return {"type": "queue-operation", "operation": operation, **said}


def handed(prompt: str) -> dict:
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt}}


def news(task: str) -> str:
    return f"<task-notification>\n<task-id>{task}</task-id>\n</task-notification>"


def test_r1_a_plain_claude_turn(tmp_path):
    facts = check(
        CLAUDE,
        tmp_path,
        [
            user("Fix the door"),
            call("c1", "Bash", command="ls", description="List the parts"),
            result("c1"),
            says("The door is fixed.\nIt opens."),
            {"type": "ai-title", "aiTitle": "Door"},
        ],
    )
    assert (facts["opening"].kind, facts["opening"].started_at) == ("chat", at(1))
    assert (facts["opening"].folder, facts["title"]) == ("/work", "Door")
    assert facts["first_prompt"] == "Fix the door"
    talk, last, turn = facts["talk"], facts["last"], facts["turn"]
    assert (talk.prompt, talk.reply) == ("Fix the door", "The door is fixed.\nIt opens.")
    assert (talk.last, talk.at) == ("agent", at(4))
    assert (last.what, last.words, last.goes_on, last.line) == (
        "reply",
        "The door is fixed.",
        False,
        4,
    )
    assert (turn.opened_at, turn.opened_by, turn.ended_at, turn.end) == (
        at(1),
        "message",
        at(4),
        "finished",
    )
    assert facts["models"].now == "opus"


def test_r1_a_call_and_its_result_keep_what_the_call_does(tmp_path):
    lines = [user("Go"), call("c1", "Bash", command="ls", description="List the parts")]
    last = check(CLAUDE, tmp_path, lines)["last"]
    assert (last.what, last.tool, last.words, last.goes_on) == (
        "call",
        "Bash",
        "List the parts",
        True,
    )
    last = check(CLAUDE, tmp_path, [*lines, result("c1")])["last"]
    assert (last.what, last.words, last.line, last.at) == ("result", "List the parts", 3, at(3))


def test_r1_nobody_said_whether_the_turn_goes_on_is_not_no(tmp_path):
    assert check(CLAUDE, tmp_path, [says("Hm", stop=None)])["last"].goes_on is None


def test_r5_a_waiting_message_shows_and_leaves_when_taken_back(tmp_path):
    lines = [user("First"), call("c1", "Bash"), queue("enqueue", "Second")]
    talk = check(CLAUDE, tmp_path, lines)["talk"]
    assert (talk.prompt, talk.last, talk.at) == ("Second", "person", at(3))
    for back in (queue("popAll"), queue("remove", "Second")):
        assert check(CLAUDE, tmp_path, [*lines, back])["talk"].prompt == "First"


def test_r5_two_equal_waiting_messages_and_one_taken_back(tmp_path):
    lines = [user("First"), queue("enqueue", "Again"), queue("enqueue", "Again")]
    lines += [queue("remove", "Again")]
    assert check(CLAUDE, tmp_path, lines)["talk"].prompt == "Again"
    lines += [queue("remove", "Again")]
    assert check(CLAUDE, tmp_path, lines)["talk"].prompt == "First"


def test_r5_a_message_written_twice_is_one(tmp_path):
    lines = [user("First"), call("c1", "Bash"), queue("enqueue", "Second"), handed("Second")]
    facts = check(CLAUDE, tmp_path, [*lines, queue("remove", "Second"), says("Both done")])
    assert (facts["talk"].prompt, facts["talk"].last) == ("Second", "agent")
    assert facts["wrote"].message.line == 4
    assert facts["turn"].opened_at == at(1)  # it came in the middle of the turn


def test_r6_a_keep_warm_turn_hides_no_message(tmp_path):
    lines = [user("Hello"), says("Hi"), user(KEEP_WARM_TEXT), says("OK")]
    facts = check(CLAUDE, tmp_path, lines)
    assert (facts["talk"].prompt, facts["talk"].reply) == ("Hello", "Hi")
    assert (facts["talk"].at, facts["talk"].in_keep_warm) == (at(2), True)
    assert (facts["turn"].opened_by, facts["turn"].end) == ("keep-warm", "finished")
    wrote = facts["wrote"]
    assert (wrote.message.line, wrote.keep_warm.line, wrote.news) == (1, 3, None)


def test_a_reply_right_after_does_not_hide_who_wrote_and_when(tmp_path):
    facts = check(CLAUDE, tmp_path, [user("Hello"), says("Hi"), user(news("b1")), says("Seen")])
    assert facts["talk"].last == "agent"
    assert (facts["wrote"].message.line, facts["wrote"].message.at) == (1, at(1))
    assert facts["wrote"].news.line == 3
    assert facts["turn"].opened_by == "news"


def asks(id="q1") -> dict:
    option = {"label": "Red", "description": "Warm"}
    return call(id, "AskUserQuestion", questions=[{"question": "Colour?", "options": [option]}])


def test_a_claude_question_is_open_until_answered(tmp_path):
    question = check(CLAUDE, tmp_path, [user("Paint"), asks()])["question"]
    assert (question.id, question.open, question.asked_line, question.asked_at) == (
        "q1",
        True,
        2,
        at(2),
    )
    assert question.asked[0].text == "Colour?"
    assert question.asked[0].choices == (("Red", "Warm"),)
    question = check(CLAUDE, tmp_path, [user("Paint"), asks(), result("q1")])["question"]
    assert (question.open, question.asked_line, question.answered_line, question.answered_at) == (
        False,
        2,
        3,
        at(3),
    )


@pytest.mark.parametrize("after", [user("Never mind"), user("[Request interrupted by user]")])
def test_a_claude_question_left_without_an_answer(tmp_path, after):
    question = check(CLAUDE, tmp_path, [asks(), after])["question"]
    assert (question.open, question.answered_line) == (False, None)


def test_background_commands_and_helpers(tmp_path):
    lines = [
        user("Go"),
        call("c1", "Bash", command="sleep 9", description="Wait"),
        result("c1", backgroundTaskId="b1"),
        call("c2", "Agent", prompt="Look"),
        result("c2", agentId="h1", status="async_launched"),
        call("c3", "Agent", prompt="Look now"),
        result("c3", agentId="h2", status="completed"),
    ]
    background = check(CLAUDE, tmp_path, lines)["background"]
    (command,) = background.commands
    assert (command.id, command.description, command.command, command.ended) == (
        "b1",
        "Wait",
        "sleep 9",
        False,
    )
    one, two = background.helpers
    assert (one.id, one.started_at, one.life_at, one.ended) == ("h1", at(5), at(5), False)
    assert (two.id, two.ended, two.heard) == ("h2", True, True)

    lines += [queue("enqueue", news("b1")), queue("enqueue", news("h1"))]
    background = check(CLAUDE, tmp_path, lines)["background"]
    assert background.commands[0].ended  # but the chat has not read it
    assert (background.helpers[0].ended, background.helpers[0].heard) == (True, False)

    lines += [handed(news("b1")), user(news("h1"))]
    background = check(CLAUDE, tmp_path, lines)["background"]
    assert background.commands == ()
    assert (background.helpers[0].heard, background.helpers[0].life_at) == (True, at(11))

    lines += [result("c4", resumedAgentId="h1", success=True)]
    again = check(CLAUDE, tmp_path, lines)["background"].helpers[0]
    assert (again.started_at, again.life_at, again.ended) == (at(5), at(12), False)
    lines += [result("c5", message="Successfully stopped task: h1", task_id="h1")]
    assert check(CLAUDE, tmp_path, lines)["background"].helpers[0].ended


def fails(text: str, **more) -> dict:
    synthetic = {"model": "<synthetic>", "stop_reason": "stop_sequence"}
    return says(text, isApiErrorMessage=True, message=synthetic, **more)


def test_claude_failures_tell_the_limit_and_its_end(tmp_path):
    until = datetime(2026, 12, 1, 15, tzinfo=UTC)
    info = {"rate_limit_info": {"resetsAt": int(until.timestamp())}}
    limited = fails("Your limit", apiError="usage_limit_reached", apiErrorParams=info)
    facts = check(CLAUDE, tmp_path, [user("Go"), says("Hm"), limited])
    turn = facts["turn"]
    assert (turn.end, turn.failure.limit, turn.failure.until) == ("failed", True, until)
    assert (facts["last"].what, facts["models"].now) == ("failure", "opus")
    turn = check(CLAUDE, tmp_path, [user("Go"), fails("No network", error="server_error")])["turn"]
    assert (turn.failure.limit, turn.failure.words, turn.failure.until) == (
        False,
        "No network",
        None,
    )
    assert check(CLAUDE, tmp_path, [user("Go"), limited, user("Again")])["turn"].failure is None


def test_an_interrupted_turn_is_stopped(tmp_path):
    lines = [user("Go"), call("c1", "Bash"), user("[Request interrupted by user for tool use]")]
    facts = check(CLAUDE, tmp_path, lines)
    assert (facts["turn"].end, facts["last"].what) == ("stopped", "stopped")
    assert facts["talk"].prompt == "Go"


def test_context_after_a_call_and_after_compacting(tmp_path):
    usage = {
        "input_tokens": 1,
        "cache_read_input_tokens": 20,
        "cache_creation_input_tokens": 300,
        "cache_creation": {"ephemeral_1h_input_tokens": 300},
    }
    lines = [user("Go"), says("Hi", message={"usage": usage})]
    context = check(CLAUDE, tmp_path, lines)["context"]
    assert (context.tokens, context.cache_read, context.cache_written) == (321, 20, 300)
    assert (context.cache_life, context.at) == (timedelta(hours=1), at(2))
    facts = check(CLAUDE, tmp_path, [*lines, user("Summary", isCompactSummary=True)])
    assert (facts["context"].tokens, facts["context"].compacted) == (None, True)
    assert facts["talk"].prompt is None


def test_a_turn_is_open_ended_or_not_known(tmp_path):
    def turn(program, *lines):
        found = check(program, tmp_path, [*lines])["turn"]
        return found.opened_at, found.end

    assert turn(CLAUDE, says("Hm", stop=None)) == (None, None)
    assert turn(CLAUDE, user("Go"), call("c1", "Bash")) == (at(1), None)
    assert turn(CLAUDE, user("Go"), says("Hi")) == (at(1), "finished")
    # Compacting in the middle of a turn does not end it.
    assert turn(CLAUDE, user("Go"), user("Summary", isCompactSummary=True)) == (at(1), None)
    assert turn(CODEX, meta()) == (None, None)
    assert turn(CODEX, meta(), event("task_started")) == (at(2), None)
    assert turn(CODEX, meta(), event("task_started"), event("turn_aborted")) == (at(2), "stopped")


def test_a_helpers_line_in_its_chat_is_not_the_chats(tmp_path):
    aside = user("Look", isSidechain=True), says("Seen", isSidechain=True)
    facts = check(CLAUDE, tmp_path, [user("Go"), *aside])
    assert (facts["talk"].prompt, facts["talk"].reply) == ("Go", None)
    facts = check(CLAUDE, tmp_path, [*aside], helper=True)
    assert (facts["opening"].kind, facts["talk"].reply) == ("helper", "Seen")


# --- Codex


def meta(**more) -> dict:
    said = {"id": "s1", "timestamp": at(0).isoformat(), "cwd": "/work", "source": "cli"}
    return {"type": "session_meta", "payload": said | more}


def event(type: str, **more) -> dict:
    return {"type": "event_msg", "payload": {"type": type, **more}}


def item(type: str, **more) -> dict:
    return {"type": "response_item", "payload": {"type": type, **more}}


def said(role: str, text: str) -> dict:
    way = "output_text" if role == "assistant" else "input_text"
    return item("message", role=role, content=[{"type": way, "text": text}])


def test_r1_a_plain_codex_turn(tmp_path):
    tokens = {"input_tokens": 50, "cached_input_tokens": 40, "output_tokens": 5}
    facts = check(
        CODEX,
        tmp_path,
        [
            meta(),
            event("task_started"),
            {"type": "turn_context", "payload": {"cwd": "/work/side", "model": "gpt"}},
            said("user", "<environment_context>here</environment_context>"),
            said("user", "Fix the door"),
            item("function_call", name="exec", call_id="c1", arguments='{"cmd": "ls -l"}'),
            item("function_call_output", call_id="c1", output="done"),
            event("token_count", info={"last_token_usage": tokens, "total_token_usage": tokens}),
            said("assistant", "Fixed"),
            event("task_complete", last_agent_message="Fixed"),
            event("thread_settings_applied", thread_settings={"model": "gpt-next"}),
        ],
    )
    opening = facts["opening"]
    assert (opening.kind, opening.started_at, opening.session_id) == ("chat", at(0), "s1")
    assert (facts["folder"], facts["first_prompt"]) == ("/work/side", "Fix the door")
    assert (facts["talk"].reply, facts["talk"].last, facts["talk"].at) == ("Fixed", "agent", at(9))
    assert (facts["last"].what, facts["last"].goes_on, facts["last"].line) == ("reply", None, 9)
    turn = facts["turn"]
    assert (turn.opened_at, turn.ended_at, turn.end, turn.final_reply) == (
        at(2),
        at(10),
        "finished",
        "Fixed",
    )
    assert (facts["wrote"].message.line, facts["context"].tokens) == (5, 50)
    assert (facts["models"].now, facts["models"].next) == ("gpt", "gpt-next")
    assert (facts["tokens"].input, facts["tokens"].cached, facts["tokens"].output) == (10, 40, 5)


@pytest.mark.parametrize("of", ["", " for /work"])
def test_the_instructions_that_codex_puts_in_are_no_message(tmp_path, of):
    rules = said(
        "user", f"# AGENTS.md instructions{of}\n\n<INSTRUCTIONS>\nBe kind\n</INSTRUCTIONS>"
    )
    facts = check(CODEX, tmp_path, [meta(), rules])
    assert (facts["first_prompt"], facts["wrote"].message, facts["talk"].prompt) == (None,) * 3
    asked = said("user", "# AGENTS.md instructions are too long. Cut them")
    assert check(CODEX, tmp_path, [meta(), rules, asked])["wrote"].message.line == 3


def test_a_codex_call_tells_what_it_does(tmp_path):
    ask = item("function_call", name="exec", call_id="c1", arguments='{"cmd": "ls -l"}')
    last = check(CODEX, tmp_path, [meta(), ask])["last"]
    assert (last.what, last.tool, last.words, last.goes_on) == ("call", "exec", "cmd: ls -l", True)


def codex_asks(id: str, title: str = "Colour?") -> dict:
    arguments = json.dumps({"questions": [{"title": title, "options": ["Red"]}]})
    return item("function_call", name="request_user_input_async", call_id=id, arguments=arguments)


def codex_result(id: str, accepted: bool) -> dict:
    return item("function_call_output", call_id=id, output=json.dumps({"accepted": accepted}))


def test_r7_a_codex_question_is_asked_when_it_is_accepted(tmp_path):
    lines = [meta(), said("user", "Paint"), codex_asks("q1")]
    assert check(CODEX, tmp_path, lines)["question"] is None
    lines += [said("assistant", "Meanwhile"), codex_result("q1", True)]
    question = check(CODEX, tmp_path, lines)["question"]
    assert (question.id, question.asked_line, question.open) == ("q1", 3, True)
    assert question.asked[0].choices == (("Red", ""),)
    question = check(CODEX, tmp_path, [*lines, said("user", "Red")])["question"]
    assert (question.open, question.answered_line, question.answered_at) == (False, 6, at(6))


def test_r7_a_refused_codex_question_and_one_accepted_too_late(tmp_path):
    lines = [meta(), codex_asks("q1"), codex_result("q1", False)]
    assert check(CODEX, tmp_path, lines)["question"] is None
    late = [meta(), codex_asks("q1"), said("user", "Red"), codex_result("q1", True)]
    assert check(CODEX, tmp_path, late)["question"] is None


def test_r7_a_second_codex_question_does_not_keep_the_first_ones_answer(tmp_path):
    first = [meta(), codex_asks("q1"), codex_result("q1", True), said("user", "Red")]
    second = [codex_asks("q2", "Size?"), codex_result("q2", True)]
    question = check(CODEX, tmp_path, [*first, *second])["question"]
    assert (question.id, question.open, question.answered_line) == ("q2", True, None)


def helper_does(kind: str, id: str = "h1") -> dict:
    activity = {"type": "SubAgentActivity", "kind": kind, "agent_thread_id": id}
    return event("item_completed", item=activity)


def test_codex_helpers_are_told_in_the_parents_file(tmp_path):
    lines = [meta(), helper_does("started"), helper_does("interacted", "someone else")]
    (helper,) = check(CODEX, tmp_path, lines)["background"].helpers
    assert (helper.id, helper.started_at, helper.ended) == ("h1", at(2), False)
    lines += [helper_does("completed")]
    (helper,) = check(CODEX, tmp_path, lines)["background"].helpers
    assert (helper.life_at, helper.ended) == (at(4), True)
    lines += [helper_does("interacted")]
    (helper,) = check(CODEX, tmp_path, lines)["background"].helpers
    assert (helper.started_at, helper.life_at, helper.ended) == (at(2), at(5), False)


def test_codex_failures_tell_the_limit_and_its_end(tmp_path):
    words = "You’ve hit your usage limit. Try later or try again at Dec 3rd, 2026 5:08 PM."
    ended = event(
        "task_complete", error={"message": words, "codex_error_info": "usage_limit_exceeded"}
    )
    turn = check(CODEX, tmp_path, [meta(), event("task_started"), ended])["turn"]
    assert (turn.end, turn.failure.limit, turn.failure.words) == ("failed", True, words)
    assert turn.failure.until == datetime(2026, 12, 3, 17, 8).astimezone()
    ended = event("task_complete", error={"message": "No", "codex_error_info": {"other": {}}})
    turn = check(CODEX, tmp_path, [meta(), event("task_started"), ended])["turn"]
    assert (turn.failure.limit, turn.failure.until) == (False, None)


def test_codex_kinds_of_conversation(tmp_path):
    spawned = {"subagent": {"thread_spawn": {"parent_thread_id": "p1", "agent_nickname": "Ada"}}}
    opening = check(CODEX, tmp_path, [meta(source=spawned)])["opening"]
    assert (opening.kind, opening.parent_id, opening.nickname) == ("helper", "p1", "Ada")
    judge = meta(source={"subagent": {"other": "guardian"}}, parent_thread_id="p1")
    assert check(CODEX, tmp_path, [judge])["opening"].kind == "approval review"
    assert check(CODEX, tmp_path, [meta(parent_thread_id="p1")])["opening"].parent_id is None


# --- both


def test_r2_a_long_half_written_line_waits(tmp_path):
    long = says("x" * 200_000)
    assert check(CLAUDE, tmp_path, [user("Go"), long])["talk"].last == "agent"


def test_a_line_of_an_unknown_shape_is_counted_and_passed(tmp_path):
    path = tmp_path / "one.jsonl"
    odd = b'{"type": "user", broken\n' + b'["user"]\n'
    path.write_bytes(written([user("Go")])[0] + odd + written([says("Hi")])[0])
    rows = read_on(path, CLAUDE, {})
    assert (rows["talk"].skipped, given(CLAUDE, rows)["talk"].reply) == (2, "Hi")
    path.write_bytes(written([says("Hi", message={"usage": {"input_tokens": "many"}})])[0])
    rows = read_on(path, CLAUDE, {})
    assert (rows["context"].skipped, given(CLAUDE, rows)["talk"].reply) == (1, "Hi")


def test_r12_hidden_lines_are_left_out(tmp_path):
    lines = [user("First"), says("One"), user("Secret"), says("Two")]
    facts = check(CLAUDE, tmp_path, lines, hidden=((3, 4),))
    assert (facts["talk"].prompt, facts["talk"].reply, facts["last"].line) == ("First", "One", 2)
