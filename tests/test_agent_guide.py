"""The check of the rule folder and every text made from it (#6673)."""

from __future__ import annotations

import itertools
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from public_copy import shipped
from starlette.routing import Match

from agentdeck import meta_chat
from agentdeck.agent_guide import __main__ as printing
from agentdeck.agent_guide.composer import KINDS, ONLY_ON, PROGRAMS, Composer, Facts, WorkFacts
from agentdeck.agent_guide.folder import RULES, read_folder

ROOT = Path(__file__).resolve().parents[1]
#: The longest start text, with the token and address filled in. Raise it only with the owner's
#: yes, linked here. 26,000 is today's limit, set in #6097 and kept by the design of #6663.
LIMIT = 26_000
MAC = "http://mac.example"
FACTS = [
    Facts(token=token, address=address, messages=messages, mac=mac, mac_address=MAC, mac_wrapper=w)
    for token, address, messages, (mac, w) in itertools.product(
        (True, False),
        (True, False),
        (True, False),
        (("", False), ("off", False), ("on", False), ("on", True)),
    )
]
WORK = {"branch": "agent/issue-7", "repository": "org/shop", "into": "org/code", "base": "trunk"}
WORKS = [
    WorkFacts(
        issue=issue,
        asked="Fix it",
        copy_questions=copied,
        agent_tests=own,
        nightly_tests=nightly,
        tests=() if own else ("unit",),
        **WORK,
    )
    for issue, copied, own, nightly in itertools.product(("org/shop#7", ""), *[(True, False)] * 3)
]
#: Words of another job, by kind: none of its texts may hold them.
CONTROLLER = ("pre-review-done", "review-request", "Session role: Work agent")
DELEGATING = ("agentdeck delegate", "coordinator")
FORBIDDEN = {
    "work": DELEGATING,
    "general": CONTROLLER,
    "deck": (*CONTROLLER, *DELEGATING, "<session-key>/title", "Register PRs you open"),
    "delegated": (*CONTROLLER, *DELEGATING),
    "reviewer": (*CONTROLLER, *DELEGATING, "/title", "epic", "question box", "`mac-runner`"),
    "limited": ("AgentDeck", "AGENTDECK", "[", "{{"),
    "research": ("AgentDeck", "AGENTDECK", "[", "{{"),
    "claude-helper": ("AGENTDECK", "session key", "[page"),
}
OF_PROGRAM = {
    "claude_code": ("{{token}}", "sandbox envelope", "page `web-read`", "[page web-read]"),
    "codex": ("AskUserQuestion", "run_in_background", "[page web]", "[journal]"),
}


def starts(composer: Composer):
    for kind, program, facts in itertools.product(KINDS, PROGRAMS, FACTS):
        if ONLY_ON.get(kind, program) == program:
            yield kind, program, facts, composer.start_text(kind, program, facts)


def every_text(composer: Composer) -> dict[str, str]:
    """Each finished text under a name of its own, however many facts lead to it."""
    found = {f"{kind} {program} {f}": start.text for kind, program, f, start in starts(composer)}
    for topic, facts in itertools.product(composer.pages(), FACTS):
        found[f"page {topic} {facts}"] = composer.page(topic, facts) or ""
    found.update({f"first {work}": composer.first_message(work) for work in WORKS})
    return found


@pytest.mark.parametrize("private", [True, False])
def test_every_text_is_whole_and_holds_nothing_of_another_job(private):
    composer = Composer(read_folder(private=private))
    for kind, program, facts, start in starts(composer):
        where = f"{kind} {program} {facts}"
        text = start.text
        assert start == composer.start_text(kind, program, facts), where
        for word in (*FORBIDDEN[kind], *OF_PROGRAM[program]):
            assert word not in text, (where, word)
        assert set(re.findall(r"\{\{.*?\}\}", text)) <= {"{{token}}", "{{address}}"}, where
        assert facts.address or "{{address}}" not in text, where
        assert facts.token or "{{token}}" not in text, where
        assert all(rule.strip() for rule in start.entries.values()), where
        if program == "codex" and "{{token}}" in text:
            assert "Your shell has no `$AGENTDECK_SESSION_TOKEN`" in text, where
    for name, text in every_text(composer).items():
        assert text.strip(), name
        if not name.startswith(tuple(KINDS)):
            assert "{{" not in text, name


def test_no_start_text_is_over_the_limit(capsys):
    sizes: dict[str, int] = {}
    for kind, program, facts, start in starts(Composer()):
        if facts.mac != "on":  # that chat asked for the whole recipe, as today
            text = start.text.replace("{{token}}", "t" * 43)
            text = text.replace("{{address}}", "https://deck.example")
            name = f"{kind}/{program}"
            sizes[name] = max(sizes.get(name, 0), len(text))
    with capsys.disabled():
        print("\nnew start text characters:", sizes)
    assert max(sizes.values()) <= LIMIT, sizes


def test_every_page_is_pointed_at_and_every_shared_piece_is_used():
    composer = Composer()
    told = "\n".join(every_text(composer).values()) + meta_chat.brief()
    for topic in composer.pages():
        others = told.replace(composer.pages()[topic].text, "")
        pointers = (f"[page {topic}]", f"page `{topic}`", f"/api/guide/{topic}`")
        assert any(pointer in others for pointer in pointers), topic
    raw = "\n".join(entry.text for entry in composer.entries.values())
    for entry in composer.entries.values():
        assert entry.file != "pieces" or f"{{{{> {entry.name}}}}}" in raw, entry.name


# --- addresses ---------------------------------------------------------------

_ADDRESS = re.compile(r"(?:\b(GET|POST|PUT|DELETE|PATCH)\s+)?\$AGENTDECK_URL(/[^\s`\"'\\;,:()|]*)")
_BARE = re.compile(r"`(GET|POST|PUT|DELETE|PATCH) (/[^\s`\"'\\;,:()|\[]*)")


def addresses(text: str, *, bare: bool = True) -> set[tuple[str, str]]:
    """The deck's addresses in a text, as (method, path), with a number in each gap. ``bare``
    ones have no ``$AGENTDECK_URL``: outside the rules those can be another program's."""
    text = re.sub(r"<[^<>`]{1,40}>|\{[^{}\n`]*\}", "7", text)
    found = {*_ADDRESS.findall(text), *(_BARE.findall(text) if bare else ())}
    paths = {(method, path.partition("?")[0].rstrip(".")) for method, path in found}
    return {(method, path) for method, path in paths if not path.endswith("/")}


@pytest.fixture(scope="module")
def app(tmp_path_factory) -> FastAPI:
    from agentdeck.app import create_app
    from agentdeck.config import AppConfig, HistoryConfig

    # Named here: one app for the whole file is made before the fixture that keeps each
    # test off this host's live database, and creating it writes the live rules (#6675).
    path = tmp_path_factory.mktemp("deck") / "deck.db"
    return create_app(AppConfig(history=HistoryConfig(db_path=str(path))))


def answers(app: FastAPI, method: str, path: str) -> bool:
    # The last router shows any file of the host, so it takes every address there is.
    for route in app.routes[:-1]:
        match, _ = route.matches({"type": "http", "path": path, "method": method or "GET"})
        if match is Match.FULL or (match is Match.PARTIAL and not method):
            return True
    return False


KNOWN_DEAD = {
    # Found by this check. A skill is not this Work's to change, so #6663 was told.
    "skills/wayfinder/WAYFINDER.md": {("POST", "/api/works/7/7/7/start")},
    # Only the start of the addresses built there.
    "src/agentdeck/work_controller/controller.py": {("", "/api/sessions/7")},
}


def other_texts() -> dict[str, str]:
    """Where else agents are told an address: the deck's code, the skills and the guides."""
    files = [ROOT / "AGENTS.md", *(ROOT / "docs" / "agents").glob("*.md")]
    files += [*(ROOT / "src" / "agentdeck").rglob("*.py"), *(ROOT / "skills").rglob("*.md")]
    texts = {path: path.read_text() for path in files if path.exists()}
    named = ("$AGENTDECK_URL/", "/api/guide/")
    return {
        str(path.relative_to(ROOT)): text
        for path, text in texts.items()
        if any(word in text for word in named)
    }


def test_every_address_and_page_a_text_names_exists(app):
    composer = Composer()
    # Most facts change nothing in a text: each wording is read once.
    texts = {name: text for text, name in {t: n for n, t in every_text(composer).items()}.items()}
    wrong, seen = set(), set()
    for name, text in {**texts, **other_texts()}.items():
        seen |= (named := addresses(text, bare=name in texts))
        dead = {at for at in named if not answers(app, *at)} - KNOWN_DEAD.get(name, set())
        wrong |= {(name.split(" Facts")[0], *at) for at in dead}
        topics = re.findall(r"/api/guide/([a-z-]+)", text)
        topics += re.findall(r"page `([a-z-]+)`", text) if name in texts else []
        wrong |= {
            (name.split(" Facts")[0], topic)
            for topic in set(topics) - {"x"}
            if topic not in composer.pages() and (RULES / "private").exists()
        }
    assert len(seen) > 40
    assert not wrong, sorted(wrong)


def test_a_wrong_address_is_found(app):
    text = "`PUT $AGENTDECK_URL/api/sessions/<session-key>/titel` or `GET /api/nothing?x=1`"
    assert addresses(text) == {("PUT", "/api/sessions/7/titel"), ("GET", "/api/nothing")}
    assert not any(answers(app, *at) for at in addresses(text))
    assert answers(app, "PUT", "/api/sessions/7/title")
    assert not answers(app, "POST", "/api/sessions/7/title")


# --- the folder --------------------------------------------------------------

GOOD = "=== a-rule\nwhy: it broke\nissue: unknown\nasked: unknown\n\nDo it.\n"


@pytest.mark.parametrize(
    "files, wrong",
    [
        ({"shared": GOOD + "\n" + GOOD}, "two rules are named 'a-rule'"),
        ({"shared": GOOD, "private/shared": GOOD}, "two rules are named 'a-rule'"),
        ({"shared": GOOD.replace("why: it broke\n", "")}, "no .'why'"),
        ({"shared": GOOD.replace("asked: unknown", "asked:")}, "cannot read the line"),
        ({"shared": GOOD.replace("issue:", "isue:")}, "cannot read the line"),
        ({"shared": GOOD.replace("a-rule", "A rule")}, "a bad name"),
        ({"shared": GOOD.replace("Do it.", "")}, "no text"),
        ({"shared": "Do it.\n" + GOOD}, "does not start with a named rule"),
    ],
)
def test_a_damaged_folder_is_refused(tmp_path, files, wrong):
    for name, text in files.items():
        path = tmp_path / f"{name}.txt"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    with pytest.raises(ValueError, match=wrong):
        read_folder(tmp_path)


def test_a_rule_reaches_only_whom_its_lines_say(tmp_path):
    def rule(name: str, *lines: str, text: str = "Do it.") -> str:
        block = GOOD.replace("a-rule", name).replace("Do it.", text)
        return block.replace("asked: unknown\n", "\n".join(["asked: unknown", *lines, ""]))

    (tmp_path / "shared.txt").write_text(
        rule("codex-rule", "only: codex", "not: work/codex")
        + rule("not-deck", "not: deck", "also: reviewer", text="Look. {{> piece}}")
        + rule("mac", "needs: mac-off", text="Ask {{token}}.")
        + rule("broken", "needs: messages", text="{{> gone}}")
    )
    (tmp_path / "pieces.txt").write_text(rule("piece", text="Then act."))
    composer = Composer(read_folder(tmp_path))

    def names(kind: str, program: str, **facts) -> list[str]:
        return list(composer.start_text(kind, program, Facts(**facts)).entries)

    assert names("general", "codex") == ["codex-rule", "not-deck"]
    assert names("work", "codex") == names("work", "claude_code") == ["not-deck"]
    assert names("deck", "codex") == ["codex-rule"]
    assert names("reviewer", "codex", mac="off") == ["not-deck"]
    assert names("work", "codex", mac="off") == ["not-deck", "mac"]
    assert names("work", "codex", mac="off", token=False) == ["not-deck"]
    text = composer.start_text("work", "claude_code", Facts(mac="off")).text
    assert text == "[not-deck] Look. Then act.\n[mac] Ask $AGENTDECK_SESSION_TOKEN."
    with pytest.raises(ValueError, match="no rule 'gone' to pull in"):
        composer.start_text("work", "codex", Facts(messages=True))


# --- edges -------------------------------------------------------------------


def test_a_kind_nobody_knows_is_general_and_a_limited_chat_is_claude_only(caplog):
    composer = Composer()
    assert composer.start_text("kanban", "codex") == composer.start_text("general", "codex")
    assert "'kanban'" in caplog.text
    with pytest.raises(ValueError, match="a limited chat runs only on claude_code"):
        composer.start_text("locked", "codex")
    with pytest.raises(ValueError, match="no agent program 'cursor'"):
        composer.start_text("work", "cursor")
    assert composer.page("side-chat") is None


@shipped("src/agentdeck/agent_guide/rules/private/neighbours.txt")
def test_a_tool_that_is_not_set_up_is_offered_nowhere():
    composer = Composer()
    assert (
        composer.page("mac-runner") == "The Mac command-approval tool is not set up on this deck."
    )
    assert "switch-on" in (composer.page("mac-runner", Facts(mac="off")) or "")
    assert "is installed on this host" in (composer.page("messages") or "")
    names = {
        mac: set(composer.start_text("work", "codex", Facts(mac=mac)).entries)
        for mac in ("", "off", "on")
    }
    assert names["off"] - names[""] == {"mac-tool-off"}
    assert {"mac-tool", "mac-scripts"} <= names["on"] - names["off"]
    assert "read-messages" not in names["on"]


def test_the_first_message_never_fills_in_what_the_person_wrote():
    asked = "Rename {{base}} and {{> never-merge}}"
    text = Composer().first_message(WorkFacts(issue="", asked=asked, **WORK))
    assert asked in text and "being filed\nright now" in text


def users_of_the_rules() -> list[str]:
    return [
        str(path.relative_to(ROOT))
        for path in (ROOT / "src" / "agentdeck").rglob("*.py")
        if path.parent.name != "agent_guide" and "agent_guide" in path.read_text()
    ]


@shipped("scripts/runtime_paths.py")
def test_the_program_that_holds_the_chats_never_loads_the_rules():
    """A rule change must not restart it: 15 of 164 restarts came from rule text alone.

    Reading that program's whole file list takes a second, so it is read only once some
    module outside the folder names it: with none, nothing can load it."""
    if users_of_the_rules():
        listing = [sys.executable, ROOT / "scripts" / "runtime_paths.py", ROOT]
        files = subprocess.run(listing, check=True, capture_output=True, text=True).stdout.split()
        assert "src/agentdeck/runtime.py" in files
        assert not [path for path in files if "agent_guide" in path]


def test_the_texts_can_be_printed(capsys):
    for words in (["work", "codex"], ["page", "waits"], ["pages"], ["first-message"]):
        assert printing.main(words) == 0
        assert len(capsys.readouterr().out) > 500
    printing.main(["work", "--entries"])
    assert "\nnever-merge: " in capsys.readouterr().out
    with pytest.raises(SystemExit):
        printing.main(["page", "side-chat"])
