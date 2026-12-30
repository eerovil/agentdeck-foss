"""Holds the deck chat's list of calls (its guide page ``deck-chat``) against real answers (#6767).

A test that already has a filled answer calls ``guide_holds("GET /api/...", answer)``: every
field the list names must be in it, at the place it says. The list may leave fields out.
"""

from __future__ import annotations

import re

from agentdeck.agent_guide.composer import Composer, Facts

GUIDE = " ".join(Composer().page("deck-chat", Facts()).split())
_CALL = r"`((?:GET|POST) /[^\s`?\[]+)"
#: Each call with the JSON it answers in; one that answers in text or a redirect has none.
SHAPES = dict(re.findall(_CALL + r"(?:(?!`(?:GET|POST) ).)*?(?:->|as)(?: \d+)? `(\{.*?\})`", GUIDE))
CALLS = set(re.findall(_CALL, GUIDE))


def _parse(tokens: list[str]):
    """A dict of ``name`` or ``name?`` to its shape, a one-item list, or None for a value."""
    token = tokens.pop(0)
    if token == "[":
        item = _parse(tokens)
        while tokens.pop(0) != "]":
            pass
        return [item]
    if token != "{":
        return None
    fields = {}
    while (name := tokens.pop(0)) != "}":
        if name.startswith('"'):
            nested = tokens[0] == ":" and tokens.pop(0)
            fields[name.replace('"', "")] = _parse(tokens) if nested else None
    return fields


def _hold(shape, answers: list, where: str) -> None:
    if isinstance(shape, list):
        items = [item for answer in answers for item in answer]
        if shape[0] is not None:
            assert items, f"{where}: an empty list shows nothing about its rows"
            _hold(shape[0], items, f"{where}[]")
    elif shape is not None:
        assert answers and all(isinstance(answer, dict) for answer in answers), where
        for name, inner in shape.items():
            key = name.rstrip("?")
            if key.startswith("<"):  # any key, such as a session's
                found = [value for answer in answers for value in answer.values()]
            else:
                found = [answer[key] for answer in answers if key in answer]
                assert name.endswith("?") or len(found) == len(answers), f"{where}.{key} is missing"
            if found or not name.endswith("?"):
                _hold(inner, found, f"{where}.{key}")


def shape_holds(shape: str, *answers) -> None:
    tokens = re.findall(r'"[^"]*"\??|[{}\[\]:]|\.\.\.|[^\s{}\[\]:,"]+', shape)
    _hold(_parse(tokens), list(answers), "answer")


def guide_holds(call: str, *answers) -> None:
    shape_holds(SHAPES[call], *answers)
