"""A Codex chat is told the rules it lacks before a turn (#6675): the cases C1-C15 of the
issue's Acceptance v1. The log lines have the shapes codex-cli 0.179 and 0.180 wrote."""

import logging
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from public_copy import shipped
from test_codex_guide_context import META as OWN
from test_codex_guide_context import (
    MOVED,
    SIDE,
    START,
    THREAD,
    TOKEN,
    _added,
    _compacted,
    _guide,
    _item,
    _message,
    _parents,
    _rollout,
    _server,
    _start_side_chat,
    _turn,
)
from test_rules_told import B2, A, B, C, Rules
from worker_harness import codex_account, codex_client

from agentdeck.agent_guide import first_message as folder
from agentdeck.agent_guide.composer import Composer
from agentdeck.agent_guide.pages import fingerprints
from agentdeck.agent_guide.publish import publish
from agentdeck.config import WorkControllerRepository
from agentdeck.providers.codex.appserver import AppServerError
from agentdeck.providers.codex.rules_in_log import read_rules, role_in_log
from agentdeck.providers.codex.transcripts import _is_internal_system
from agentdeck.providers.codex.web_only import WEB_ONLY_INSTRUCTIONS
from agentdeck.providers.codex.worker import CodexWorkerHost
from agentdeck.providers.instructions import guide_topic_fingerprints, guide_topics
from agentdeck.rule_shelf import EMERGENCY, Shelf
from agentdeck.rule_text import ALL, CHANGED, COPIED, GONE, split_rules, start_block
from agentdeck.work_controller import first_message

ADDRESS = "https://deck.example"
EACH = "[you] A {} chat at {{{{address}}}} with `{{{{token}}}}`."
YOU = f"[you] A work chat at {ADDRESS} with `{TOKEN}`."


@pytest.fixture
def deck(tmp_path, monkeypatch):
    """A Codex client with a shelf of its own, and one Work chat born with rules A and B."""
    monkeypatch.setattr("agentdeck.providers.codex.appserver.public_origin", lambda: ADDRESS)

    class Deck:
        shelf = Shelf(tmp_path / "deck.rules")
        born = _started(A, B)

        def today(self, *rules):
            assert publish(self.shelf.root, Rules(*rules, each=EACH))

        def chat(self, *records, meta=OWN, **options):
            """Its log holds ``records``; what Codex takes is written there, as Codex does."""
            self.log = _rollout(tmp_path, meta, *(records or (_item(self.born),)))
            self.server, self.calls = _server(tmp_path, self.log, **options)
            self.server._shelf = self.shelf
            self.server._loaded.add(THREAD)
            self.codex = self.server._request
            self.server._request = self.request
            self.refuse = {}
            return self

        async def request(self, method, params, **kwargs):
            if method == "thread/inject_items" and self.refuse.get(method) != "refused":
                self.writes(*(_item(item) for item in params["items"]))
            result = await self.codex(method, params, **kwargs)
            if method in self.refuse:
                raise AppServerError(f"{method} failed: {params}")
            return result

        def writes(self, *records):
            with self.log.open("a") as log:
                log.write(_rollout(tmp_path / "new", *records).read_text())

        async def turn(self, text="go on"):
            """The rules that went in just before the turn; None when there were none."""
            before = len(self.calls)
            assert await _turn(self.server, self.calls, text) == text
            new = self.calls[before:]
            assert [method for method, _ in new][-1] == "turn/start"
            told = _added(new)
            assert len(told) <= 1
            return split_rules(told[0] + "\n")[0][0][1] if told else None

    (tmp_path / "new").mkdir()
    made = Deck()
    made.today(A, B)
    return made


def _started(*rules, you=YOU, role="work"):
    return _message("developer", start_block(role, "\n".join([you, *rules])))


async def test_c2_a_changed_rule_goes_before_the_next_turn_once_and_alone(deck):
    deck.chat()
    assert await deck.turn() is None
    deck.today(B2, C)
    assert await deck.turn() == f"{CHANGED}\n{GONE}[title]\n{B2}\n{C}"
    assert await deck.turn() is None


async def test_c3_only_the_net_change_goes(deck):
    deck.chat()
    deck.today(A, B2)
    deck.today(A, B)
    assert await deck.turn() is None, "changed back before anyone was told"
    for rule in (B2, B, B2):
        deck.today(A, rule)
        assert await deck.turn() == f"{CHANGED}\n{rule}"
        assert await deck.turn() is None


async def test_c4_a_message_into_a_running_answer_carries_no_rules(deck):
    deck.chat()
    deck.today(A, B2)
    deck.server._active_turn[THREAD] = "turn-1"
    assert (await deck.server.steer(THREAD, "stop that")).accepted
    assert [method for method, _ in deck.calls] == ["turn/steer"]
    assert deck.calls[0][1]["input"][0]["text"] == "stop that"
    deck.server._active_turn.clear()
    assert await deck.turn() == f"{CHANGED}\n{B2}"


OLD_IN_A_MESSAGE = _parents("an old question")
EVERY = "\n".join([ALL, YOU, A, B])


@pytest.mark.parametrize(
    ("kept", "told"),
    [
        ([_started(A, B)], None),
        ([_started(A, "[wait] Poll.")], f"{CHANGED}\n{B}"),
        ([_started(A, B, C)], f"{CHANGED}\n{GONE}[mac]"),
        # From before rules had names: it went inside a person's message, which stays.
        ([_started(A, B), OLD_IN_A_MESSAGE], EVERY),
        ([_message("developer", _guide())], EVERY),
        ([_message("user", "hello")], EVERY),
        ([], EVERY),
    ],
)
async def test_c5_after_a_compaction_what_it_kept_counts(deck, kept, told):
    deck.chat(_item(_started(A, B)), _compacted(*kept))
    assert await deck.turn() == told
    assert await deck.turn() is None


async def test_c5_a_compaction_drops_what_was_told_and_a_silent_one_changes_nothing(deck):
    deck.chat()
    deck.today(A, B2)
    assert await deck.turn() == f"{CHANGED}\n{B2}"
    deck.writes({"type": "compacted", "payload": {"message": "no history"}})
    assert await deck.turn() is None
    deck.writes(_compacted(deck.born, _message("user", "go on")))
    assert await deck.turn() == f"{CHANGED}\n{B2}"


async def test_c7_refused_rules_cost_one_turn_and_come_with_the_next(deck, caplog):
    deck.chat()
    deck.today(A, B2)
    deck.refuse["thread/inject_items"] = "refused"
    with caplog.at_level(logging.DEBUG):
        assert await deck.turn() == f"{CHANGED}\n{B2}", "tried, and the turn went on"
    assert THREAD in caplog.text and TOKEN not in caplog.text
    deck.refuse.clear()
    assert await deck.turn() == f"{CHANGED}\n{B2}"
    assert await deck.turn() is None


async def test_c7_rules_that_went_in_are_not_told_again(deck):
    deck.chat()
    deck.today(A, B2)
    deck.refuse["thread/inject_items"] = "taken, and the answer lost"
    assert await deck.turn() == f"{CHANGED}\n{B2}"
    assert await deck.turn() is None

    deck.today(A, B)
    deck.refuse = {"turn/start": "refused"}
    with pytest.raises(AppServerError):
        await deck.server.start_turn(THREAD, "one", wait=False)
    # The deck's program starts again: only the chat's log remembers.
    calls = [method for method, _ in deck.calls]
    assert calls[-2:] == ["thread/inject_items", "turn/start"], "the turn went once"
    rows = deck.log.read_text()
    deck.chat()
    deck.log.write_text(rows)
    assert await deck.turn() is None


def _unreadable(_thread):
    raise OSError("database is locked")


@pytest.mark.parametrize(
    "case", ["no log", "no first line", "role", "identity", "token", "empty shelf", "damaged"]
)
async def test_c8_what_is_not_known_sends_the_turn_alone(deck, case):
    who = {
        "role": lambda _t: (TOKEN, None),
        "identity": _unreadable,
        "token": lambda _t: (None, "work"),
    }
    records = [_item(_message("developer", "You are Codex."))] if case == "role" else []
    options = {"identity": who[case]} if case in who else {}
    deck.chat(*records, **options)
    deck.today(A, B2)
    if case == "no log":
        deck.log.unlink()
    elif case == "no first line":
        deck.log.write_text("".join(deck.log.read_text().splitlines(True)[1:]))
    elif case in ("empty shelf", "damaged"):
        for file in list(deck.shelf.root.iterdir()):
            file.write_text("{}") if case == "damaged" else file.unlink()
    assert await deck.turn() is None


async def test_c8_a_chat_with_no_saved_role_has_the_one_in_its_log(deck):
    deck.chat(identity=lambda _thread: (TOKEN, None))
    deck.today(A, B2)
    assert role_in_log(deck.log) == "work"
    assert await deck.turn() == f"{CHANGED}\n{B2}"


async def test_c9_quoted_rules_are_not_held(deck):
    quoted = start_block("work", "\n".join([YOU, A, B2]))
    deck.chat(
        _item(deck.born),
        _item(_message("user", quoted)),
        _item(_message("assistant", quoted)),
        _item({"type": "custom_tool_call_output", "output": quoted}),
    )
    deck.today(A, B2)
    assert await deck.turn() == f"{CHANGED}\n{B2}"


@pytest.mark.parametrize("records", [[START], [START, MOVED]])
async def test_c10_a_chat_from_before_the_switch_gets_every_rule_once(deck, records):
    deck.chat(*records)
    assert await deck.turn() == EVERY
    assert await deck.turn() is None


async def test_c1_a_start_has_todays_rules_and_its_token(deck, tmp_path, caplog):
    async def start(token, role):
        deck.chat()
        deck.codex = answer
        with caplog.at_level(logging.DEBUG):
            made = await deck.server.start_thread(tmp_path, "hello", role=role, session_token=token)
        assert made.accepted
        [(_, params)] = [c for c in deck.calls if c[0] == "thread/start"]
        assert _added(deck.calls) == [], "its log is not written yet"
        return params["developerInstructions"]

    async def answer(method, params, **_kwargs):
        deck.calls.append((method, params))
        return {
            "thread/start": {"thread": {"id": "new", "path": str(deck.log)}},
            "turn/start": {"turn": {"id": "t"}},
        }.get(method, {})

    for role in ("work", "primary", "delegated"):
        text = await start("b" * 32, role)
        you = f"[you] A {role} chat at {ADDRESS} with `{'b' * 32}`."
        assert text == start_block(role, "\n".join([you, A, B]))
        assert _is_internal_system(text, native_role="developer"), "the page hides it (C13)"
    (deck.shelf.root / "current.json").unlink()
    assert await start("b" * 32, "work") == start_block("work", EMERGENCY)
    # Its first turn after the shelf is back brings them all.
    deck.chat(_item(_message("developer", start_block("work", EMERGENCY))))
    deck.today(A, B)
    assert await deck.turn() == f"{CHANGED}\n{GONE}[rules-missing]\n{YOU}\n{A}\n{B}"
    assert "b" * 32 not in caplog.text
    assert all("b" * 32 not in file.read_text() for file in deck.shelf.root.iterdir())


async def test_c12_web_only_research_gets_its_own_text_and_no_rules(deck):
    deck.chat()
    deck.today(A, B2)
    deck.server._web_only_on = lambda _thread: True
    await deck.server._tell_rules(THREAD)
    assert deck.calls == []
    deck.server._loaded.clear()
    await deck.server.start_turn(THREAD, "more", wait=False)
    assert _added(deck.calls) == []
    resumed = [params for method, params in deck.calls if method == "thread/resume"]
    assert all(p["developerInstructions"] == WEB_ONLY_INSTRUCTIONS for p in resumed)


async def test_c13_the_page_hides_a_told_difference(deck):
    deck.chat()
    deck.today(A, B2)
    await deck.turn()
    assert _is_internal_system(_added(deck.calls)[0], native_role="developer")


async def test_a_reloaded_chat_is_opened_with_todays_rules_and_told_the_difference(deck):
    """Codex puts the text it was last opened with back only at the next compaction."""
    deck.chat()
    deck.today(A, B2)
    deck.server._loaded.clear()
    assert await deck.turn() == f"{CHANGED}\n{B2}"
    method, params = deck.calls[0]
    assert method == "thread/resume"
    assert params["developerInstructions"] == start_block("work", "\n".join([YOU, A, B2]))


async def test_c6_a_side_chat_has_its_own_rules_and_token_before_its_first_message(
    deck, tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(
        "test_codex_guide_context._server",
        lambda *args, **kwargs: _with_shelf(deck, _server(*args, **kwargs)),
    )
    _server_, calls, started = await _start_side_chat(tmp_path)
    own = "\n".join([COPIED, ALL, YOU.replace("work", "primary").replace(TOKEN, "b" * 32), A, B])
    assert started.accepted
    assert [m for m, _ in calls] == ["thread/fork", "thread/inject_items", "turn/start"]
    assert _added(calls) == [calls[0][1]["developerInstructions"]]
    assert split_rules(_added(calls)[0] + "\n")[0] == [("start primary", own)]
    assert TOKEN not in str(calls)

    with caplog.at_level(logging.DEBUG):
        _server_, calls, started = await _start_side_chat(tmp_path, refuse_guide=True)
    assert not started.accepted and "turn/start" not in [m for m, _ in calls]
    assert "b" * 32 not in started.reason + caplog.text


def _with_shelf(deck, made):
    made[0]._shelf = deck.shelf
    return made


async def test_c6_a_side_chat_holds_its_own_rules_again_after_a_compaction(deck):
    primary = YOU.replace("work", "primary")
    own = _message("developer", start_block("primary", "\n".join([primary, A, B]), copied=True))
    who = {"identity": lambda _thread: (TOKEN, "primary"), "meta": SIDE}
    deck.chat(_item(own), **who)
    assert await deck.turn() is None
    deck.writes(_compacted(own, _message("user", "hello")))
    assert await deck.turn() is None
    # The parent's guide stood in a person's message, which a compaction keeps.
    deck.writes(_compacted(own, OLD_IN_A_MESSAGE))
    assert await deck.turn() == "\n".join([COPIED, ALL, primary, A, B])
    assert await deck.turn() is None


async def test_c2_c11_a_managed_worker_is_told_by_the_client_and_its_record_says_nothing(
    tmp_path,
):
    client = codex_client()
    client.tells_rules = True
    host = CodexWorkerHost(codex_account(tmp_path), client, state_dir=tmp_path / "state")
    task = {"cwd": "/work", "delegated": True, "role": "delegated"}
    await host.deliver("owner/repo#12", "first", delivery_id="one", **task)
    client.owns.return_value = True
    await host.deliver("owner/repo#12", "second", delivery_id="two", **task)
    assert client.queue_turn.await_args.args[1] == "second"
    [record] = host._records.values()
    # Put back to the older way, it is owed that way's whole guide.
    assert record.guide_fingerprint is None


def test_a_log_that_shows_nothing_is_not_an_empty_one(tmp_path):
    assert read_rules(tmp_path / "gone.jsonl") is None
    assert role_in_log(tmp_path / "gone.jsonl") is None
    cut = _rollout(tmp_path, OWN, _item(_started(A, B)))
    with cut.open("a") as log:
        log.write('{"type": "response_item", "payload": {"role": "developer", "<agentdeck-rules')
    assert set(read_rules(cut).held) == {"you", "title", "wait"}


MESSAGES = "src/agentdeck/agent_guide/rules/private/pages/messages.txt"

# --- the pages and a Work's first message ----------------------------------------------------


@pytest.mark.parametrize("tools", [pytest.param(True, marks=shipped(MESSAGES)), False])
def test_c14_no_page_whose_words_are_the_same_reads_as_changed(monkeypatch, tools):
    from agentdeck import mac_runner
    from agentdeck.agent_guide import pages
    from agentdeck.providers import instructions

    for module in (instructions, pages):
        monkeypatch.setattr(module, "messages_offered", lambda: tools)
    monkeypatch.setattr(mac_runner, "configured", lambda: tools)
    assert fingerprints() == guide_topic_fingerprints()
    assert (set(guide_topics()) - set(fingerprints())) == (
        set() if tools else {"mac-runner", "messages"}
    )


def test_c15_the_folder_writes_the_first_message_where_it_was_put_in(monkeypatch):
    repo = WorkControllerRepository(repository="acme/widgets", required_checks=["ci"])
    notes = WorkControllerRepository(repository="acme/notes", workspace="acme/widgets")
    monkeypatch.setattr(first_message, "_writer", None)
    older = first_message.first_message("acme/widgets#7", repo)
    first_message.use(folder.write)
    text = first_message.first_message("acme/widgets#7", repo)
    assert text != older and "branch agent/issue-7" in text and "ci" in text
    assert "acme/widgets" in first_message.first_message("acme/notes#7", notes, repo)
    asked = "Fix {{address}} and [title] rules"
    early = first_message.first_message("", repo, branch="agent/x", asked=asked)
    assert asked in early and "agent/x" in early
    # The cutover message leaves the first paragraph out and keeps every call.
    rest = text.partition("\n\n")[2]
    assert "pre-review-done" in rest and "work/pull-requests" in rest


def test_c15_both_programs_that_send_it_put_the_folder_in(monkeypatch):
    from agentdeck.app import create_app
    from agentdeck.config import AppConfig
    from agentdeck.services_process import create_services_app

    monkeypatch.setattr(first_message, "_writer", None)
    create_app(AppConfig(accounts=[]))
    assert first_message._writer is folder.write

    monkeypatch.setattr(first_message, "_writer", None)
    create_services_app(AppConfig(accounts=[]))
    assert first_message._writer is folder.write


@shipped("scripts/runtime_paths.py")
def test_a_changed_rule_restarts_the_services_process(monkeypatch, capsys):
    """It reads the folder once, and a Work it starts must get today's words."""
    root = Path(__file__).resolve().parent.parent
    spec = spec_from_file_location("runtime_paths", root / "scripts" / "runtime_paths.py")
    listing = module_from_spec(spec)
    spec.loader.exec_module(listing)
    monkeypatch.setattr(listing, "runtime_paths", lambda *_args: [])
    assert listing.main(["", "--services", str(root)]) == 0
    assert "src/agentdeck/agent_guide/rules/first-message.txt" in capsys.readouterr().out


@shipped(MESSAGES)
def test_the_pages_index_names_each_page():
    index = Composer().page_index()
    assert all(f"/api/guide/{topic}" in index for topic in guide_topics())
