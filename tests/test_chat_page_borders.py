"""Who may use whom in the rewritten chat page (#6735), and the names that kept scripts need."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from test_chat_page import A, page  # noqa: F401 -- ``page`` is a fixture
from test_core import deck  # noqa: F401 -- a fixture

SOURCE = Path(__file__).resolve().parents[1] / "src/agentdeck"
SCRIPTS = SOURCE / "web/static/chat"

# A server module may use these of its own package.
MAY_USE = {
    "story": set(),
    "attachments": set(),
    "starts": {"attachments", "sending"},
    "sending": {"attachments"},
    "watch": {"story", "sending"},
    "questions": {"sending"},
    "details": set(),
    "page": {"story", "sending", "watch", "details", "questions", "attachments", "starts"},
}
# A browser part may use these; page.js puts them together.
MAKES = {
    "shelf": {"newId", "hasSecret", "Shelf", "AnswerShelf"},
    "outbox": {"Outbox", "answerFate"},
    "questions": {"questions"},
    "box": {"Box"},
    "reader": {"Place", "Reader"},
    "phone": {"watchBack"},
    "page": set(),
}
MAY_CALL = {
    "shelf": set(),
    "outbox": {"shelf"},
    "questions": {"shelf", "outbox"},
    "box": {"shelf"},
    "reader": set(),
    "phone": set(),
    "page": {"shelf", "outbox", "box", "reader", "phone", "questions"},
}


def _imports(path: Path) -> list[tuple[str, str]]:
    found = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            found += [("." * node.level + (node.module or ""), item.name) for item in node.names]
    return found


def test_the_servers_modules_use_only_whom_they_may():
    files = {path.stem: path for path in (SOURCE / "web/chat").glob("*.py")}
    assert files.keys() - {"__init__"} == MAY_USE.keys()
    for name, allowed in MAY_USE.items():
        used = {module.lstrip(".") or item for module, item in _imports(files[name])
                if re.fullmatch(r"\.\w*", module)}  # fmt: skip
        assert used <= allowed, name


def test_only_the_app_and_the_two_addresses_use_the_package():
    users = {
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*.py")
        if path.parent.name != "chat"
        and any(re.search(r"^\.*(web\.)?chat(\.|$)", module) for module, _ in _imports(path))
    }
    assert users == {"app.py", "web/routes_pages.py"}


def test_the_browser_parts_use_only_whom_they_may():
    assert {path.stem for path in SCRIPTS.glob("*.js")} == MAKES.keys()
    owner = {made: part for part, all_ in MAKES.items() for made in all_}
    for part in MAKES:
        text = (SCRIPTS / f"{part}.js").read_text()
        assert set(re.findall(r"\bns\.(\w+) = ", text)) == MAKES[part], part
        used = {owner[name] for name in re.findall(r"\bns\.(\w+)", text)} - {part}
        assert used <= MAY_CALL[part], part
        assert ("localStorage" in text or "sessionStorage" in text) == (part == "shelf"), part


NAMES = (
    'class="session-layout"', 'class="session-sidebar"', 'data-list-path="/"', "data-list-empty",
    'class="session-detail calm chat-page"', 'data-session-key="claude_code:test:s-c',
    "data-session-path=",
    "data-session-title=", "data-diff-url=", 'class="session-detail-head"', 'id="session-status"',
    'class="back"', "data-session-diff-open", 'id="session-diff"', "data-session-diff-body",
    "/story?page=1", "data-last-user-jump", 'class="transcript-stage"', 'class="transcript"',
    'data-bottom-follow-ready="true"', 'id="inject-message"', 'class="chat-box chat-writer"',
    'sse-connect="/events/sessions/claude_code:test:s-c'
)  # fmt: skip


@pytest.mark.parametrize("opened", ("alone", "in place"))
def test_the_page_has_the_names_that_the_kept_scripts_look_for(page, opened):  # noqa: F811
    also = {"x-agentdeck-session-navigation": "detail"} if opened == "in place" else {}
    html = page.ask("GET", f"/sessions/{A}", headers=also).text
    sidebar = {name for name in NAMES if "sidebar" in name or "data-list" in name}
    missing = {name for name in NAMES if name not in html}
    assert missing == (sidebar if opened == "in place" else set())
    # The old page's scripts for the box and the stream find nothing here.
    chat = html.split('<section class="session-detail', 1)[1].split("</section>")[0]
    assert "inject-form" not in chat and 'sse-swap="transcript"' not in chat
    assert "data-pending-message" not in chat and 'name="message"' not in chat
