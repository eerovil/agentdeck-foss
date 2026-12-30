"""What Codex writes in its conversation files (``sessions/<year>/<month>/<day>/rollout-*``).

Each line is ``{timestamp, type, payload}``. The form is not documented and changes. A line
that is not understood gives nothing.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from functools import cached_property

from ..deck_notices import is_job_message
from ..providers.session_guide_markers import strip_session_guide
from .facts import (
    TEXT_MAX,
    Background,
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
    Tokens,
    Turn,
    first_line,
    give_helpers,
    give_question,
    give_wrote,
    text_of,
    when,
)

_ASK = "request_user_input_async"
_LIMIT = "usage_limit_exceeded"
_UNTIL = re.compile(r"try again at (\w{3} \d{1,2})(?:st|nd|rd|th), (\d{4} \d{1,2}:\d\d [AP]M)")
_ID = 36  # the length of the id that ends a file's name
_IMAGE = re.compile(r'</image>|<image name=\[Image #\d+\] path="[^"\r\n]+">')
_MEMORY = re.compile(r"\s*<oai-mem-citation>.*?(?:</oai-mem-citation>\s*|$)", re.DOTALL)
_JUDGE = "You are judging one planned coding-agent action."
# What Codex itself writes in a person's name.
_NOT_SAID = (
    "<environment_context>",
    "<recommended_plugins>",
    "<subagent_notification>",
    "<turn_aborted>",
    "# agents.md instructions for ",
    "# agents.md instructions\n",  # when it is of no one folder
    "<instructions>",
    "@.cursorrules",
    "@.cursor/",
)
_CALLS = {"response_item/function_call", "response_item/custom_tool_call"}
_RESULTS = {"response_item/function_call_output", "response_item/custom_tool_call_output"}
_MESSAGE, _THINKING = "response_item/message", "response_item/reasoning"
_STARTED, _COMPLETE = "event_msg/task_started", "event_msg/task_complete"
_ABORTED, _TOKENS = "event_msg/turn_aborted", "event_msg/token_count"
_ITEM = "event_msg/item_completed"
_SETTINGS = "event_msg/thread_settings_applied"


class CodexLine:
    """One line. ``kind`` is the outer type, with the inner one where that says more."""

    def __init__(self, obj: dict, number: int, helper: bool) -> None:
        payload = obj.get("payload")
        self.payload = payload if isinstance(payload, dict) else {}
        self.kind = str(obj.get("type"))
        if self.kind in ("response_item", "event_msg"):
            self.kind += f"/{self.payload.get('type')}"
        self.number, self.at = number, text_of(obj.get("timestamp"))

    def inner(self, name: str) -> dict:
        found = self.payload.get(name)
        return found if isinstance(found, dict) else {}

    @cached_property
    def said(self) -> str | None:
        """The words of a message, without what Codex and the deck wrap around them."""
        content = self.payload.get("content")
        texts = (
            block["text"].strip()
            for block in (content if isinstance(content, list) else ())
            if isinstance(block, dict)
            and block.get("type") in ("input_text", "output_text")
            and isinstance(block.get("text"), str)
        )
        text = "\n".join(text for text in texts if text and not _IMAGE.fullmatch(text))
        return strip_session_guide(text).strip() or None

    @cached_property
    def prompt(self) -> str | None:
        if self.payload.get("role") != "user" or not self.said:
            return None
        return None if self.said.casefold().startswith(_NOT_SAID) else self.said

    @cached_property
    def reply(self) -> str | None:
        if self.payload.get("role") != "assistant" or not self.said:
            return None
        return _MEMORY.sub("\n", self.said).strip() or None


def _read_opening(note: Note, line: CodexLine) -> None:
    said, source = line.payload, line.payload.get("source")
    helper = source.get("subagent") if isinstance(source, dict) else None
    spawn = helper.get("thread_spawn") if isinstance(helper, dict) else None
    spawn = spawn if isinstance(spawn, dict) else {}
    instructions = line.inner("base_instructions").get("text")
    kind = "chat"
    if helper is not None or said.get("thread_source") == "subagent":
        kind = "helper"
    if helper == {"other": "guardian"} or _JUDGE in (text_of(instructions) or ""):
        kind = "approval review"
    note.update(
        kind=kind,
        at=text_of(said.get("timestamp")) or line.at,
        folder=text_of(said.get("cwd")),
        session=text_of(said.get("session_id")) or text_of(said.get("id")),
        source=text_of(source),
        nickname=text_of(said.get("agent_nickname")) or text_of(spawn.get("agent_nickname")),
        role=text_of(said.get("agent_role")) or text_of(spawn.get("agent_role")),
    )
    if kind != "chat":  # a plain chat has no parent, whatever fields it may get
        parent = spawn.get("parent_thread_id") or said.get("parent_thread_id")
        note["parent"] = text_of(parent)


def _give_opening(note: Note) -> Opening:
    return Opening(
        note.get("kind"),
        when(note.get("at")),
        note.get("folder"),
        note.get("session"),
        note.get("parent"),
        note.get("source"),
        note.get("nickname"),
        note.get("role"),
    )


def _read_folder(note: Note, line: CodexLine) -> None:
    if folder := text_of(line.payload.get("cwd")):
        note["folder"] = folder


def _read_first(note: Note, line: CodexLine) -> None:
    if "text" not in note and line.prompt:
        note["text"] = line.prompt[:TEXT_MAX]


def _read_talk(note: Note, line: CodexLine) -> None:
    if line.prompt:
        note.update(prompt=line.prompt[:TEXT_MAX], last="person", at=line.at)
    elif line.reply:
        note.update(reply=line.reply[:TEXT_MAX], last="agent", at=line.at)


def _give_talk(note: Note) -> Talk:
    return Talk(note.get("prompt"), note.get("reply"), note.get("last"), when(note.get("at")))


def _read_last(note: Note, line: CodexLine) -> None:
    if line.kind in _RESULTS:
        note.update(what="result", at=line.at, line=line.number, goes_on=True)
        return
    values: Note = {"at": line.at, "line": line.number, "goes_on": None}
    if line.kind in _CALLS:
        given = line.payload.get("input", line.payload.get("arguments"))
        tool = text_of(line.payload.get("name"))
        values.update(what="call", goes_on=True, tool=tool, input=(text_of(given) or "")[:2000])
    elif line.kind == _ABORTED:
        values.update(what="stopped", goes_on=False)
    elif line.kind == _THINKING:
        values.update(what="thinking")
    elif line.prompt:
        values.update(what="prompt", goes_on=True, text=line.prompt[:TEXT_MAX])
    elif line.reply:
        values.update(what="reply", text=line.reply[:TEXT_MAX])
    else:
        return
    note.clear()
    note.update(values)


def _give_last(note: Note) -> LastLine | None:
    if not note:
        return None
    words = _call_words(note.get("input") or "") or first_line(note.get("text"))
    return LastLine(
        note["what"], when(note["at"]), note["goes_on"], note.get("tool"), words, note["line"]
    )


def _call_words(given: str) -> str | None:
    """What a call does, in one line. Its input is JSON, or a script around the real call."""
    for name in ("justification", "cmd", "command", "path", "query", "message", "url"):
        found = re.search(rf'(?<!\w)"?{name}"?\s*:\s*("(?:\\.|[^"\\])*")', given)
        if found:
            try:
                return first_line(f"{name}: {json.loads(found[1])}")
            except ValueError:
                continue
    found = re.search(r'\*\*\* (?:Update|Add|Delete) File: ([^\\\r\n"]+)', given)
    return f"path: {found[1].strip()}"[:160] if found else first_line(given)


def _read_wrote(note: Note, line: CodexLine) -> None:
    if line.prompt:
        by = "news" if is_job_message(line.prompt) else "message"
        note[by] = [line.number, line.at]


def _read_turn(note: Note, line: CodexLine) -> None:
    if line.kind == _STARTED:
        note.clear()
        note["at"] = line.at
        return
    reply = text_of(line.payload.get("last_agent_message"))
    error = line.payload.get("error")
    end = "stopped" if line.kind == _ABORTED else "failed" if error else "finished"
    note.update(ended=line.at, end=end, failure=error if isinstance(error, dict) else None)
    note["reply"] = _MEMORY.sub("\n", reply).strip() if reply else None


def _give_failure(note: Note) -> Failure | None:
    if not (error := note.get("failure")):
        return None
    cause, words, until = error.get("codex_error_info"), str(error.get("message") or ""), None
    limit = cause == _LIMIT or (isinstance(cause, dict) and _LIMIT in cause)
    if limit and (said := _UNTIL.search(words)):  # in this computer's own time
        until = datetime.strptime(" ".join(said.groups()), "%b %d %Y %I:%M %p").astimezone()
    return Failure(limit, words, until)


def _give_turn(note: Note) -> Turn:
    return Turn(
        when(note.get("at")),
        None,
        when(note.get("ended")),
        note.get("end"),
        _give_failure(note),
        note.get("reply") or None,
    )


def _read_question(note: Note, line: CodexLine) -> None:
    """Codex goes on at once, and the answer comes later as a message. So a question is asked
    when its call is accepted, and open until the person writes."""
    tried = note.setdefault("tried", {})
    if line.kind == _MESSAGE:
        if line.prompt:
            tried.clear()
            if note.get("open"):
                note.update(open=False, answered=line.at, answered_line=line.number)
        return
    call = str(line.payload.get("call_id"))
    if line.kind == "response_item/function_call":
        if line.payload.get("name") == _ASK and (asked := _asked(line.payload)):
            tried[call] = [line.number, line.at, asked]
    elif call in tried:
        number, at, asked = tried.pop(call)
        if _json(line.payload.get("output")).get("accepted") is True:
            note.clear()
            note.update(tried=tried, id=call, line=number, at=at, asked=asked, open=True)


def _json(value: object) -> dict:
    try:
        found = json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _asked(payload: dict) -> list:
    questions = _json(payload.get("arguments")).get("questions")
    return [
        [question["title"].strip(), [*map(_choice, question.get("options") or ())]]
        for question in (questions if isinstance(questions, list) else ())
        if isinstance(question, dict) and (text_of(question.get("title")) or "").strip()
    ]


def _choice(option: object) -> list[str]:
    if isinstance(option, dict):
        return [str(option.get("label") or ""), str(option.get("description") or "")]
    return [str(option), ""]


def _read_background(note: Note, line: CodexLine) -> None:
    """Its helpers. One that is only spoken to is not this conversation's own."""
    item, helpers = line.inner("item"), note.setdefault("helpers", {})
    id, does = text_of(item.get("agent_thread_id")), item.get("kind")
    if item.get("type") != "SubAgentActivity" or not id:
        return
    if does == "started":
        helpers[id] = [line.at, line.at, False, False]
    elif id in helpers:  # one that has ended goes on when it is spoken to
        ended = does != "interacted"
        helpers[id][1:] = [line.at, ended, ended]


def _read_context(note: Note, line: CodexLine) -> None:
    tokens = line.inner("info").get("last_token_usage")
    if isinstance(tokens, dict) and tokens.get("input_tokens"):
        note.update(tokens=int(tokens["input_tokens"]), at=line.at)


def _give_context(note: Note) -> Context:
    return Context(note.get("tokens"), at=when(note.get("at")))


def _read_models(note: Note, line: CodexLine) -> None:
    """A switch is written at once, also inside a turn, which keeps its own model."""
    if line.kind == _SETTINGS:
        if model := text_of(line.inner("thread_settings").get("model")):
            note["next"] = model
    elif model := text_of(line.payload.get("model")):
        note["now"] = model
        if line.kind == "turn_context":
            note.pop("next", None)


def _give_models(note: Note) -> Models:
    return Models(note.get("now"), note.get("next") or note.get("now"))


def _read_tokens(note: Note, line: CodexLine) -> None:
    total = line.inner("info").get("total_token_usage")
    if isinstance(total, dict):
        read, cached = int(total.get("input_tokens") or 0), total.get("cached_input_tokens")
        cached = min(read, int(cached or 0))
        note["tokens"] = [read - cached, int(total.get("output_tokens") or 0), cached]


def _name_of(parts: tuple[str, ...]) -> Name | None:
    name = parts[-1]
    if len(parts) != 4 or not (name.startswith("rollout-") and name.endswith(".jsonl")):
        return None
    return Name(name.removesuffix(".jsonl")[-_ID:])


def _fact(name: str, version: int, kinds: set[str], read, give) -> Fact[CodexLine]:
    return Fact(name, version, frozenset(kinds), read, give)


CODEX = Program(
    name="codex",
    folder="sessions",
    patterns=(("*", "*", "*", "rollout-*.jsonl"),),
    name_of=_name_of,
    line=CodexLine,
    marks=lambda kind: f'"{kind.rpartition("/")[2]}"'.encode(),
    facts=(
        _fact("opening", 1, {"session_meta"}, _read_opening, _give_opening),
        _fact(
            "folder",
            1,
            {"session_meta", "turn_context"},
            _read_folder,
            lambda note: note.get("folder"),
        ),
        _fact("first_prompt", 2, {_MESSAGE}, _read_first, lambda note: note.get("text")),
        _fact("talk", 2, {_MESSAGE}, _read_talk, _give_talk),
        _fact(
            "last", 2, {_MESSAGE, _THINKING, _ABORTED, *_CALLS, *_RESULTS}, _read_last, _give_last
        ),
        _fact("wrote", 2, {_MESSAGE}, _read_wrote, give_wrote),
        _fact(
            "background",
            1,
            {_ITEM},
            _read_background,
            lambda note: Background(helpers=give_helpers(note)),
        ),
        _fact("turn", 1, {_STARTED, _COMPLETE, _ABORTED}, _read_turn, _give_turn),
        _fact(
            "question",
            2,
            {_MESSAGE, "response_item/function_call", "response_item/function_call_output"},
            _read_question,
            give_question,
        ),
        _fact("context", 1, {_TOKENS}, _read_context, _give_context),
        _fact(
            "models",
            1,
            {"turn_context", "token_usage_record", _SETTINGS},
            _read_models,
            _give_models,
        ),
        _fact(
            "tokens",
            1,
            {_TOKENS},
            _read_tokens,
            lambda note: Tokens(*note["tokens"]) if "tokens" in note else None,
        ),
    ),
    opens_with_first_line=True,
)
