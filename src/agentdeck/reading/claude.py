"""What Claude Code writes in its conversation files (``projects/<folder>/<session>.jsonl``).

The form is not documented and changes. A line that is not understood gives nothing.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta
from functools import cached_property

from ..deck_notices import is_job_message, is_keep_warm, without_routine
from ..note_text import without_notes
from .facts import (
    TEXT_MAX,
    Background,
    Command,
    Context,
    Fact,
    Failure,
    LastLine,
    Models,
    Name,
    Note,
    Opening,
    Program,
    Talk,
    Turn,
    first_line,
    give_helpers,
    give_question,
    give_wrote,
    text_of,
    when,
)

_NEWS = "<task-notification>"
_TASK_ID = re.compile(r"<task-id>\s*([^<\s]+)\s*</task-id>")
# A command that starts a turn, such as a skill. The CLI's own commands name no message first.
_SKILL = re.compile(
    r"\s*<command-message>\s*([^\s/<>]+)\s*</command-message>\s*"
    r"<command-name>\s*/\1\s*</command-name>"
    r"(?:\s*<command-args>\s*(.*?)\s*</command-args>)?\s*",
    re.DOTALL,
)
_OWN_COMMAND = (
    "<command-name>",
    "<command-args>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<local-command-caveat>",
)
_INTERRUPTED = "[Request interrupted by user"
_ASK = "AskUserQuestion"
_ENDS = {"end_turn", "max_tokens", "stop_sequence", "refusal", "model_context_window_exceeded"}
_LIMIT = "usage_limit_reached"
_OPENS = ("prompt", "news", "keep-warm")
_GOES_ON = {"tool_use", "pause_turn"}
_LIVES = (  # the shortest first: a message pays again when the first part is gone
    ("ephemeral_5m_input_tokens", timedelta(minutes=5)),
    ("ephemeral_1h_input_tokens", timedelta(hours=1)),
)


class ClaudeLine:
    """One line. ``what`` sorts what a ``user`` line is, which the CLI does not say itself."""

    def __init__(self, obj: dict, number: int, helper: bool) -> None:
        self.obj, self.number, self.helper = obj, number, helper
        self.kind = str(obj.get("type"))
        self.at = text_of(obj.get("timestamp"))
        self.aside = bool(obj.get("isSidechain")) and not helper  # a helper's line in its chat
        message = obj.get("message")
        self.message = message if isinstance(message, dict) else {}

    @cached_property
    def blocks(self) -> list[dict]:
        content = self.message.get("content")
        if isinstance(content, str):
            return [{"type": "text", "text": content}]
        return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []

    @cached_property
    def results(self) -> list[dict]:
        return [block for block in self.blocks if block.get("type") == "tool_result"]

    @cached_property
    def calls(self) -> list[dict]:
        return [
            block
            for block in self.blocks
            if self.kind == "assistant" and block.get("type") == "tool_use"
        ]

    @cached_property
    def text(self) -> str:
        return _texts(self.blocks)

    @cached_property
    def result(self) -> dict:
        """The CLI's own record of a tool's result, safer than the words the agent reads."""
        found = self.obj.get("toolUseResult")
        return found if isinstance(found, dict) else {}

    @cached_property
    def queued(self) -> str | None:
        """The text of a message that is handed to the agent in the middle of its turn."""
        attachment = self.obj.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return None
        prompt = attachment.get("prompt")
        return prompt if isinstance(prompt, str) else _texts(prompt)

    @cached_property
    def what(self) -> str | None:
        """prompt, news, keep-warm, compacted, interrupted or result; None: nothing of these."""
        if self.aside:
            return None
        if self.kind == "attachment":
            if self.queued is None or is_keep_warm(self.queued):
                return None  # a ping that comes in the middle of a turn opens nothing
            return "news" if _is_news(self.queued) else "prompt"
        if self.kind != "user":
            return None
        if self.obj.get("isCompactSummary") or self.text.lstrip().startswith(_OWN_COMMAND):
            return "compacted"  # one's own command ends the talk just as well
        if self.results:
            return "result"
        if self.obj.get("isMeta"):
            return None
        if self.text.startswith(_INTERRUPTED):
            return "interrupted"
        if is_keep_warm(self.text):
            return "keep-warm"
        return "news" if _is_news(self.text) else "prompt"

    @cached_property
    def prompt(self) -> str | None:
        """The person's own words: without the deck's notes and routine line before them."""
        text = self.queued if self.kind == "attachment" else self.text
        return _own_words(text or "")


def _texts(blocks: object) -> str:
    if not isinstance(blocks, list):
        return ""
    texts = (b.get("text") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    return "\n".join(text for text in texts if isinstance(text, str)).strip()


def _own_words(text: str) -> str | None:
    if skill := _SKILL.fullmatch(text):
        return html.unescape(f"/{skill[1]} {skill[2] or ''}").strip()[:TEXT_MAX]
    return without_routine(without_notes(text).strip()).strip()[:TEXT_MAX] or None


def _is_news(text: str) -> bool:
    return text.lstrip().startswith(_NEWS)


def _task_ids(text: str | None) -> list[str]:
    return _TASK_ID.findall(text) if text and _NEWS in text else []


def _read_opening(note: Note, line: ClaudeLine) -> None:
    if "at" not in note:
        note["at"], note["helper"] = line.at, line.helper
    if "folder" not in note and line.what != "compacted" and text_of(line.obj.get("cwd")):
        note["folder"] = line.obj["cwd"]


def _give_opening(note: Note) -> Opening:
    kind = "helper" if note.get("helper") else "chat"
    return Opening(kind, when(note.get("at")), note.get("folder"))


def _read_title(note: Note, line: ClaudeLine) -> None:
    if title := (text_of(line.obj.get("aiTitle")) or "").strip():
        note["title"] = title


def _read_first(note: Note, line: ClaudeLine) -> None:
    if "text" not in note and line.kind == "user" and line.what == "prompt" and line.prompt:
        note["text"] = line.prompt


def _read_talk(note: Note, line: ClaudeLine) -> None:
    if line.kind == "queue-operation":
        _read_queue(note.setdefault("queue", []), line)
    elif line.what == "compacted":
        for key in ("prompt", "reply"):
            note.pop(key, None)
    elif line.what == "keep-warm":
        note["ping"] = True
    elif line.what == "news" and line.kind == "user":
        note["ping"] = False
    elif line.what == "prompt" and line.prompt:
        note.update(prompt=[line.prompt, line.at, line.number], ping=False)
        _leave_queue(note.setdefault("queue", []), line.prompt)
    elif line.kind == "assistant" and not line.aside and line.text and not note.get("ping"):
        note["reply"] = [line.text[:TEXT_MAX], line.at, line.number]


def _read_queue(queue: list, line: ClaudeLine) -> None:
    """A message sent while the agent works stands in the queue first, often without its
    words. It comes again as a prompt when the agent reads it, and never if it is taken back."""
    content, operation = line.obj.get("content"), line.obj.get("operation")
    silent = not isinstance(content, str) or _is_news(content) or is_keep_warm(content)
    words = None if silent else _own_words(content)
    if operation == "enqueue":
        queue.append([words, line.at, line.number])
    elif operation == "dequeue":
        del queue[:1]
    elif operation == "remove":
        waiting = [entry[0] for entry in queue]
        _leave_queue(queue, words if words in waiting else None)
    elif operation == "popAll":
        queue.clear()


def _leave_queue(queue: list, words: str | None) -> None:
    waiting = [entry[0] for entry in queue]
    if words in waiting:
        del queue[waiting.index(words)]


def _give_talk(note: Note) -> Talk:
    waiting = [entry for entry in note.get("queue", ()) if entry[0]]
    prompts = [entry for entry in (note.get("prompt"), *waiting) if entry]
    prompt = max(prompts, key=lambda entry: entry[2], default=None)
    reply = note.get("reply")
    newest = max(filter(None, (prompt, reply)), key=lambda entry: entry[2], default=None)
    return Talk(
        prompt and prompt[0],
        reply and reply[0],
        None if newest is None else "agent" if newest is reply else "person",
        when(newest and newest[1]),
        bool(note.get("ping")),
    )


def _by(line: ClaudeLine) -> str:
    """What a line that reaches the agent is: message, news or keep-warm."""
    words = line.queued if line.kind == "attachment" else line.text
    if line.what == "prompt":  # or the deck's own report of a queued job
        return "news" if is_job_message((words or "").lstrip()) else "message"
    return str(line.what)


def _read_wrote(note: Note, line: ClaudeLine) -> None:
    if line.what in _OPENS:
        note[_by(line).replace("-", "_")] = [line.number, line.at]


def _read_last(note: Note, line: ClaudeLine) -> None:
    _put_last(note, line)
    if note:
        note.setdefault("line", line.number)


def _put_last(note: Note, line: ClaudeLine) -> None:
    if line.what == "compacted":
        note.clear()
    elif line.what == "result":
        note.update(what="result", at=line.at, line=line.number, goes_on=True)
    elif line.what == "interrupted":
        _put(note, what="stopped", at=line.at, goes_on=False)
    elif line.what:
        _put(note, what="news" if line.what == "news" else "prompt", at=line.at, goes_on=True)
        note["text"] = (line.prompt or "")[:TEXT_MAX]
    elif line.kind == "assistant" and not line.aside and line.blocks:
        reason = line.message.get("stop_reason")
        goes_on = True if reason in _GOES_ON else False if reason in _ENDS else None
        if line.calls:
            call = line.calls[-1]
            _put(note, what="call", at=line.at, goes_on=goes_on, tool=text_of(call.get("name")))
            note["input"] = _short_input(call.get("input"))
        elif line.obj.get("isApiErrorMessage") is True:
            _put(note, what="failure", at=line.at, goes_on=False, text=line.text[:TEXT_MAX])
        else:
            _put(note, what="reply" if line.text else "thinking", at=line.at, goes_on=goes_on)
            note["text"] = line.text[:TEXT_MAX]


def _put(note: Note, **values: object) -> None:
    note.clear()
    note.update(values)


def _short_input(value: object) -> dict[str, str]:
    """The parts of a call's input that tell what it does, short enough to be saved."""
    if not isinstance(value, dict):
        return {}
    names = ("description", "command", "file_path", "path", "query", "pattern", "prompt", "url")
    return {name: value[name][:500] for name in names if text_of(value.get(name))}


def _give_last(note: Note) -> LastLine | None:
    if not note:
        return None
    given = note.get("input") or {}
    words = first_line(given.get("description")) or next(
        (f"{name}: {value}"[:160] for name, value in given.items()), None
    )
    return LastLine(
        note["what"],
        when(note["at"]),
        note["goes_on"],
        note.get("tool"),
        words or first_line(note.get("text")),
        note["line"],
    )


def _read_turn(note: Note, line: ClaudeLine) -> None:
    if line.what in _OPENS:
        by = _by(line)
        if line.kind == "user":
            _put(note, at=line.at, by=by)
        elif by == "message":
            note["by"] = by  # someone wrote in the middle of the turn
    elif line.what == "interrupted":
        note.update(ended=line.at, end="stopped")
    elif line.kind == "assistant" and not line.aside:
        for key in ("ended", "end", "failure"):
            note.pop(key, None)
        if line.obj.get("isApiErrorMessage") is True:
            limit, given = line.obj.get("apiError") == _LIMIT, line.obj.get("apiErrorParams")
            info = given.get("rate_limit_info") if isinstance(given, dict) else None
            until = info.get("resetsAt") if isinstance(info, dict) else None
            failure = [limit, line.text[:TEXT_MAX], until if limit else None]
            note.update(ended=line.at, end="failed", failure=failure)
        elif line.message.get("stop_reason") in _ENDS:
            note.update(ended=line.at, end="finished")
            if line.text:
                note["reply"] = line.text


def _give_failure(note: Note) -> Failure | None:
    if not note.get("failure"):
        return None
    limit, words, until = note["failure"]
    return Failure(limit, words, datetime.fromtimestamp(until, UTC) if until else None)


def _give_turn(note: Note) -> Turn:
    return Turn(
        when(note.get("at")),
        note.get("by"),
        when(note.get("ended")),
        note.get("end"),
        _give_failure(note),
        note.get("reply") if note.get("end") == "finished" else None,
    )


def _read_question(note: Note, line: ClaudeLine) -> None:
    for call in line.calls if not line.aside else ():
        given = call.get("input")
        asked = given.get("questions") if isinstance(given, dict) else None
        if call.get("name") == _ASK and isinstance(asked, list):
            _put(note, id=str(call.get("id")), line=line.number, at=line.at, open=True)
            note["message"] = line.message.get("id")
            note["asked"] = [
                [
                    question["question"],
                    [
                        [option["label"], str(option.get("description") or "")]
                        for option in question.get("options") or ()
                        if isinstance(option, dict) and isinstance(option.get("label"), str)
                    ],
                ]
                for question in asked
                if isinstance(question, dict) and isinstance(question.get("question"), str)
            ]
            return
    if not note.get("open"):
        return
    if any(result.get("tool_use_id") == note["id"] for result in line.results):
        note.update(open=False, answered=line.at, answered_line=line.number)
    elif line.what in ("prompt", "news", "compacted", "interrupted", "keep-warm"):
        note["open"] = line.kind == "attachment"  # one in the middle of the turn waits too
    elif line.kind == "assistant" and not line.aside:
        # Other calls of the same message come on lines of their own and end nothing.
        note["open"] = line.message.get("id") == note["message"]


def _read_background(note: Note, line: ClaudeLine) -> None:
    running = note.setdefault("running", {})  # id: [since, description, command, ended]
    helpers = note.setdefault("helpers", {})  # as give_helpers wants them
    calls = note.setdefault("calls", {})  # commands whose result has not come yet
    if line.kind == "queue-operation":
        ids = _task_ids(text_of(line.obj.get("content")))
        if line.obj.get("operation") == "enqueue":
            for task in ids:
                if task in running:
                    running[task][3] = True
                elif task in helpers:
                    helpers[task][1:3] = [line.at, True]
        else:
            _heard(note, ids, line.at)
        return
    for call in line.calls:
        given = _short_input(call.get("input"))
        if "command" in given:
            calls[str(call.get("id"))] = [given.get("description", ""), given["command"]]
    if line.kind == "attachment":
        _heard(note, _task_ids(line.queued), line.at)
    if line.kind != "user":
        return
    _heard(note, _task_ids(line.text), line.at)
    words = ["", ""]
    for result in line.results:
        words = calls.pop(str(result.get("tool_use_id")), words)
    if line.what in ("prompt", "compacted"):
        calls.clear()  # left by a turn that was cut off
    if task := text_of(line.result.get("backgroundTaskId")):
        running[task] = [line.at, *words, False]
    if helper := text_of(line.result.get("agentId")):
        if line.result.get("status") == "async_launched":
            helpers[helper] = [line.at, line.at, False, False]
        elif line.result.get("status") == "completed":  # the chat waited for it
            helpers[helper] = [None, line.at, True, True]
    if helper := text_of(line.result.get("resumedAgentId")):
        started = helpers.get(helper, [line.at])[0]
        helpers[helper] = [started, line.at, False, False]
    if str(line.result.get("message")).startswith("Successfully stopped task"):
        _heard(note, [str(line.result.get("task_id"))], line.at)


def _heard(note: Note, ids: list[str], at: str | None) -> None:
    for task in ids:
        note["running"].pop(task, None)
        if task in note["helpers"]:
            note["helpers"][task][1:] = [at, True, True]


def _give_background(note: Note) -> Background:
    return Background(
        tuple(
            Command(task, when(since), description, command, ended)
            for task, (since, description, command, ended) in note.get("running", {}).items()
        ),
        give_helpers(note),
    )


def _read_context(note: Note, line: ClaudeLine) -> None:
    if line.obj.get("isCompactSummary"):
        note["compacted"] = True
    usage = line.message.get("usage")
    if line.aside or not isinstance(usage, dict) or _own_text(line):
        return
    created = usage.get("cache_creation")
    for name, life in _LIVES:
        if isinstance(created, dict) and created.get(name):
            note["life"] = life.total_seconds()
            break
    read = int(usage.get("cache_read_input_tokens") or 0)
    written = int(usage.get("cache_creation_input_tokens") or 0)
    tokens = int(usage.get("input_tokens") or 0) + read + written
    note.update(tokens=tokens, read=read, written=written, at=line.at, compacted=False)


def _own_text(line: ClaudeLine) -> bool:
    """Words of the CLI itself in the place of a reply. No model wrote them."""
    return line.message.get("model") == "<synthetic>"


def _give_context(note: Note) -> Context:
    if note.get("compacted") or "tokens" not in note:
        return Context(compacted=bool(note.get("compacted")))
    life = timedelta(seconds=note["life"]) if "life" in note else None
    at: datetime | None = when(note["at"])
    return Context(note["tokens"], False, at, life, note["read"], note["written"])


def _read_model(note: Note, line: ClaudeLine) -> None:
    model = text_of(line.message.get("model"))
    if model and not line.aside and not _own_text(line):
        note["now"] = model


def _name_of(parts: tuple[str, ...]) -> Name | None:
    if not parts[-1].endswith(".jsonl"):
        return None
    name = parts[-1].removesuffix(".jsonl")
    if len(parts) == 2:
        return Name(name)
    return Name(name, parts[1]) if len(parts) == 4 and parts[2] == "subagents" else None


_USER, _AGENT, _QUEUE, _ADDED = "user", "assistant", "queue-operation", "attachment"


def _fact(name: str, version: int, kinds: tuple[str, ...], read, give) -> Fact[ClaudeLine]:
    return Fact(name, version, frozenset(kinds), read, give)


CLAUDE = Program(
    name="claude",
    folder="projects",
    patterns=(("*", "*.jsonl"), ("*", "*", "subagents", "*.jsonl")),
    name_of=_name_of,
    line=ClaudeLine,
    marks=lambda kind: f'"{kind}"'.encode(),
    facts=(
        _fact("opening", 1, (_USER, _AGENT, _ADDED, "system"), _read_opening, _give_opening),
        _fact("title", 1, ("ai-title",), _read_title, lambda note: note.get("title")),
        _fact("first_prompt", 1, (_USER,), _read_first, lambda note: note.get("text")),
        _fact("talk", 1, (_USER, _AGENT, _QUEUE, _ADDED), _read_talk, _give_talk),
        _fact("last", 1, (_USER, _AGENT, _ADDED), _read_last, _give_last),
        _fact("wrote", 1, (_USER, _ADDED), _read_wrote, give_wrote),
        _fact("turn", 1, (_USER, _AGENT, _ADDED), _read_turn, _give_turn),
        _fact("question", 1, (_USER, _AGENT, _ADDED), _read_question, give_question),
        _fact("background", 1, (_USER, _AGENT, _QUEUE, _ADDED), _read_background, _give_background),
        _fact("context", 1, (_USER, _AGENT), _read_context, _give_context),
        _fact("models", 1, (_AGENT,), _read_model, lambda note: Models(note.get("now"))),
    ),
    opens_with_first_line=False,
)
