"""[Help] A Work's choice box on its issue. [Danger] Only the board can answer it."""

from __future__ import annotations

import base64
import json
import re

from .models import PendingInteraction
from .poller_engine.github_authority import deck_person
from .question_board import BOARD

PREFIX = BOARD.lower()


def filed_on_board(body: str) -> bool:
    """Whether staff filed this issue through the board, by the last footer it wrote."""
    via = re.findall(r"^_Filed by .+? via (.+?)\._[ \t]*\r?$", body, re.MULTILINE)
    return bool(via) and BOARD in via[-1]


def publishable(box: PendingInteraction | None) -> bool:
    return bool(
        box
        and box.kind == "question"
        and not box.command
        and not box.url
        and not box.decisions
        and re.fullmatch(r"[^\s<>]+", box.id)
        and len({q.id for q in box.questions}) == len(box.questions)
        and box.questions
        and all(
            q.id.strip()
            and q.options
            and not q.secret
            and len({o.label for o in q.options if o.label.strip()}) == len(q.options)
            for q in box.questions
        )
    )


def quote_lines(text: str) -> str:
    """Quote every line, so no typed line can read as a command or forge a marker."""
    lines = text.replace("<!--", "&lt;!--").splitlines()
    return "\n".join(f"> {line}" if line.strip() else ">" for line in lines)


def marker(box_id: str) -> str:
    return f"<!-- agentdeck-question id={box_id} -->"


def render(box: PendingInteraction) -> str:
    if not publishable(box):
        raise ValueError("not a public choice box")
    data = {"v": 1, "id": box.id, "questions": []}
    lines = [f"**Answer in {BOARD} or AgentDeck**"]
    for q in box.questions:
        lines.extend(["", f"### {q.header or 'Question'}", "", q.prompt, ""])
        lines.extend(
            f"- **{o.label}**" + (f" — {o.description}" if o.description else "") for o in q.options
        )
        data["questions"].append(
            dict(
                id=q.id,
                header=q.header,
                prompt=q.prompt,
                multiselect=q.multiselect,
                allow_other=q.allow_other,
                options=[dict(label=o.label, description=o.description) for o in q.options],
            )
        )
    encoded = base64.urlsafe_b64encode(json.dumps(data, ensure_ascii=False).encode()).decode()
    words = "\n".join(lines[1:])
    readable = lines[0] + "\n\n" + quote_lines(words.strip())
    return f"{readable}\n\n{marker(box.id)}\n<!-- agentdeck-question-data {encoded} -->"


def closed(body: str, box_id: str) -> str:
    """The same text folded to one line, so closed questions do not fill the issue (#7048)."""
    _, _, questions = body.partition("\n")
    return (
        f"<details><summary>Closed question</summary>\n{questions}\n\n</details>\n\n"
        f"<!-- agentdeck-question-closed id={box_id} -->"
    )


def is_copy(body: str) -> bool:
    """Whether a comment is a copy of a choice box, open or closed."""
    return "\n<!-- agentdeck-question id=" in body


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous answer")
    return obj


def answer(comment: dict) -> dict | None:
    body = comment.get("body")
    user = comment.get("user")
    if not isinstance(body, str) or not isinstance(user, dict):
        return None
    login = user.get("login")
    if not isinstance(login, str) or not login or login.casefold() != deck_person().casefold():
        return None
    lines = body.strip().splitlines()
    if (
        not lines
        or lines[0].strip() != "/claude"
        or body.count(f"<!-- {PREFIX}:board-post=") != 1
        or not re.fullmatch(rf"<!-- {PREFIX}:board-post=[\w-]+ -->", lines[-1])
    ):
        return None
    markers = [line for line in lines if f"<!-- {PREFIX}:question-answer=" in line]
    if len(markers) != 1 or not (
        match := re.fullmatch(
            rf"<!-- {PREFIX}:question-answer=([\w-]+={{0,2}}) -->", markers[0], re.ASCII
        )
    ):
        return None
    try:
        raw = match[1]
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        data = json.loads(decoded.decode(), object_pairs_hook=unique_object)
        json.dumps(data, ensure_ascii=False).encode()
    except (ValueError, RecursionError):
        return None
    if (
        isinstance(data, dict)
        and type(data.get("v")) is int
        and data["v"] == 1
        and isinstance(data.get("id"), str)
        and data["id"]
        and isinstance(data.get("by"), str)
        and re.fullmatch(r"[^@\s]+@[^@\s]+", data["by"])
        and data.get("role") in ("requester", "admin")
        and isinstance(data.get("answers"), dict)
    ):
        return data
    return None


def choices(box: PendingInteraction, data: dict) -> dict[str, list[str]] | None:
    answers = data["answers"]
    if answers.keys() != {q.id for q in box.questions}:
        return None
    result = {}
    for q in box.questions:
        picked = answers[q.id]
        if not isinstance(picked, dict):
            return None
        labels, other = picked.get("labels"), picked.get("other", "")
        options = {o.label: o.value or o.label for o in q.options}
        if (
            not isinstance(labels, list)
            or not isinstance(other, str)
            or any(not isinstance(s, str) or s not in options for s in labels)
            or len(set(labels)) != len(labels)
            or len(options) != len(q.options)
            or (other and (not q.allow_other or not other.strip()))
        ):
            return None
        values = [options[s] for s in labels]
        if other.strip():
            values.append(other.strip())
        if not values or (len(values) > 1 and not q.multiselect):
            return None
        result[q.id] = values
    return result
