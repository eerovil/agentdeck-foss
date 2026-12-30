"""A Claude chat is told the rules it lacks (#6674): A1-A13 of the issue's Acceptance v1.
The log lines have the shapes Claude Code 2.1.358 wrote in the trials there."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_pending_events import Provider, deck, session
from test_pending_events import send as send_message
from worker_harness import claude_host as _host
from worker_harness import settle as _settle

from agentdeck import rule_shelf
from agentdeck.agent_guide.composer import Composer
from agentdeck.agent_guide.publish import publish
from agentdeck.models import Account, InjectResult
from agentdeck.providers.claude_code import locked, transcripts
from agentdeck.providers.claude_code.rules_in_log import UNNAMED, read_rules
from agentdeck.providers.session_roles import GUIDE_OPENING, LOCKED_SYSTEM_PROMPT
from agentdeck.rule_shelf import (
    EMERGENCY,
    HOOK_CHARS,
    HOOK_PARTS,
    Shelf,
    fingerprint,
    hook_texts,
)
from agentdeck.rule_teller import RuledChat, RuleTeller
from agentdeck.rule_text import (
    ALL,
    CHANGED,
    COPIED,
    GONE,
    entries,
    lacking,
    marked,
    split_rules,
    told,
    without_rules,
)

KEY = "codex:test:sid"
ROOT = Path(__file__).resolve().parent.parent
A, B = "[title] Name the chat yourself.", "[wait] Never wait by polling."
B2, C = "[wait] End the turn while you wait.\n- Never poll.", "[mac] Ask before the Mac."
YOU = "[you] You are a primary chat at https://deck.example."


class Rules:
    """A composer whose every kind of chat gets the same rules, told by its kind."""

    def __init__(self, *rules, each="[you] You are a {} chat at {{{{address}}}}."):
        self.rules, self.each = rules, each

    def start_text(self, role, program, facts):
        return SimpleNamespace(text="\n".join([self.each.format(role), *self.rules]))


class Log:
    """One chat's log."""

    def __init__(self, path):
        self.path = path
        self.path.touch()

    def row(self, **row):
        at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        with self.path.open("a") as handle:
            handle.write(json.dumps({"timestamp": at, **row}) + "\n")

    def attachment(self, **attachment):
        self.row(type="attachment", attachment=attachment)

    def holds(self, text):
        self.attachment(type="prompt_snapshot", systemPrompt=["You are an agent.", text])

    def compact(self):
        self.row(type="system", subtype="compact_boundary")

    def read(self, *messages):
        content = [{"type": "text", "text": text} for text in messages]
        self.row(type="user", message={"content": content if len(content) > 1 else messages[0]})

    def hook(self, *texts):
        self.attachment(type="hook_additional_context", content=list(texts))


class Claude(Provider):
    def __init__(self, chat, *answers):
        super().__init__(*answers)
        self.chat = chat

    def ruled_chat(self, account, session):
        return self.chat.ruled

    def user_message_refusal(self, text):
        return "dropped by the CLI" if "Stuck?" in text else None


@pytest.fixture
def chat(tmp_path):
    """A general chat born with rules A and B, on a deck with its own shelf."""

    class Chat:
        shelf = Shelf(tmp_path / "control.rules")
        log = Log(tmp_path / "sid.jsonl")
        hidden = None

        def __init__(self):
            self.ruled = RuledChat(
                "primary",
                "claude_code",
                rules=lambda: read_rules(self.log.path, self.hidden),
                read_since=lambda at: bool(transcripts.read_messages(self.log.path, since=at)),
            )
            self.today(A, B)
            self.log.holds(self.start().text)
            self.notes, self.service = deck(tmp_path)
            self.teller = RuleTeller(
                self.shelf,
                self.notes.store,
                token_of=lambda _key: "secret-token",
                address=lambda: "https://deck.example",
            )
            self.service._rule_teller = self.teller

        def today(self, *rules):
            assert publish(self.shelf.root, Rules(*rules))

        def start(self, role="primary"):
            return self.shelf.start(
                role, "claude_code", token="secret-token", address="https://deck.example"
            )

        async def send(self, message, *answers, action=None, read=True):
            """What the provider got; the chat then reads it, unless told otherwise."""
            provider = Claude(self, *answers)
            await send_message(self.service, provider, message, tmp_path=tmp_path, action=action)
            while self.service.can_queue(KEY):
                await asyncio.sleep(0.001)  # the rules are worked out in a thread
            [sent] = provider.sent
            if read and not answers:
                self.log.read(sent)
            return sent

    return Chat()


def rules_in(sent):
    [(_name, body)], message = split_rules(sent)
    return body, message


async def test_a2_a_changed_rule_goes_once_with_only_the_difference(chat, tmp_path):
    assert await chat.send("Hello") == "Hello"
    chat.today(B2, C)
    body, message = rules_in(await chat.send("How is it going?"))
    assert body == f"{CHANGED}\n{GONE}[title]\n{B2}\n{C}" and message == "How is it going?"
    assert await chat.send("And now?") == "And now?"

    chat.today(A, B2, C)
    account, running = session(tmp_path)
    provider = Claude(chat)
    receipt = await chat.service.deliver_now(account, running, provider, "stop that")
    assert rules_in(provider.steered[0]) == (f"{CHANGED}\n{A}", "stop that")
    assert receipt.item.text == "stop that", "the deck's own row shows the person's words"


async def test_a3_only_the_latest_of_several_changes_goes(chat):
    chat.today(A, B2)
    chat.today(A, B)
    assert await chat.send("one") == "one", "changed back before anyone was told"
    for rule in (B2, B, B2):
        chat.today(A, rule)
        assert rule in await chat.send("go on")
        assert await chat.send("go on") == "go on"


async def test_a4_a_command_goes_unchanged_and_the_next_message_has_the_rules(chat):
    chat.today(A, B2)
    assert await chat.send("/cost") == "/cost"
    assert B2 in await chat.send("and?")


async def test_a5_a_refused_message_leaves_its_rules_untold_and_a_retry_repeats_them(chat):
    chat.today(A, B2)
    assert B2 in await chat.send("one", InjectResult(False, "busy"))
    lost = await chat.send("two", RuntimeError("connection lost"), action="secret-action")
    assert B2 in lost and "secret-action" not in lost
    chat.today(A, B2, C)
    assert await chat.send("two", action="secret-action", read=False) == lost, "the same text"
    body, _ = rules_in(await chat.send("three", read=False))
    assert body == f"{CHANGED}\n{C}", "what is on its way counts as told"


async def test_a5_rules_lost_with_their_message_are_told_again(chat):
    chat.today(A, B2)
    assert B2 in await chat.send("one", read=False)
    assert await chat.send("two", read=False) == "two"
    later = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    chat.log.row(type="user", message={"content": "two"}, timestamp=later)
    assert B2 in await chat.send("three")


def test_a5_of_two_messages_at_once_one_has_the_rules(chat):
    chat.today(A, B2)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(4) as pool:
        tell = chat.teller.rules_for
        got = list(pool.map(lambda n: tell(f"m{n}", KEY, chat.ruled), range(4)))
    assert sorted(map(bool, got)) == [False, False, False, True]


async def test_a5_rules_that_would_spoil_the_message_wait(chat):
    chat.today(A, "[wait] Say so. Stuck?")
    assert await chat.send("one") == "one"
    chat.service.config.max_message_chars = 100
    chat.today(A, B2)
    assert await chat.send("two") == "two"


@pytest.mark.parametrize(
    "what", ["missing", "empty", "cut", "compacted", "foreign", "role", "token", "db"]
)
async def test_a6_a_chat_whose_rules_are_not_known_gets_its_message_bare(chat, what, monkeypatch):
    log = chat.log
    if what == "missing":
        log.path.unlink()
    elif what == "empty":
        log.path.write_text("")
    elif what == "cut":
        log.path.write_text(log.path.read_text()[:-40])
    elif what == "compacted":
        log.compact()
    elif what == "foreign":
        log.holds("Another program's prompt.")
        log.path.write_text(log.path.read_text().split("\n")[1] + "\n")
    elif what == "role":
        chat.ruled = None
    elif what == "token":
        chat.teller.token_of = lambda _key: None
    else:
        monkeypatch.setattr(chat.notes.store, "rules_sent", lambda *_: 1 / 0)
    chat.today(A, B2)
    assert await chat.send("hello", read=False) == "hello"


async def test_a6_a_missing_or_damaged_shelf_tells_nothing(chat):
    chat.today(A, B2)
    path = Path(chat.start().path)
    path.write_text("[half] a")
    assert await chat.send("one") == "one"
    path.unlink()
    assert await chat.send("two") == "two"


async def test_a7_after_a_compaction_the_text_in_force_counts(chat):
    """The start text of the process then replaces all that was told before."""
    chat.today(A, B2)
    await chat.send("one")
    chat.log.compact()
    chat.log.holds(f"{YOU}\n{A}\n{B}")
    assert B2 in await chat.send("no hook ran")

    chat.log.compact()
    given = entries(f"{YOU}\n{A}\n{B}")
    [told_by_hook] = lacking(given, entries(chat.start().text))
    chat.log.hook("another hook's words", marked("compaction", told_by_hook).strip())
    chat.log.holds(f"{YOU}\n{A}\n{B}")
    assert await chat.send("the hook told it") == "the hook told it"


async def test_a10_a_chat_from_before_the_switch_gets_all_its_rules_once(chat):
    assert GUIDE_OPENING.startswith(UNNAMED)
    chat.log.compact()
    chat.log.holds(f"{GUIDE_OPENING}\n\nAgentDeck conventions:\n- Name this chat.")
    body, _ = rules_in(await chat.send("one"))
    assert body.startswith(f"{ALL}\n[you]") and A in body and B in body
    assert await chat.send("two") == "two"

    chat.log.compact()
    chat.log.holds(EMERGENCY)
    body, _ = rules_in(await chat.send("three"))
    assert f"{GONE}[rules-missing]" in body and A in body


async def test_a11_rules_in_a_rolled_back_part_are_told_again(chat):
    chat.today(A, B2)
    await chat.send("one")
    assert await chat.send("two") == "two"
    chat.hidden = lambda line: line in (2, 3)
    assert B2 in await chat.send("three")


async def test_a5_only_words_the_chat_read_count(chat):
    """A marked text in a tool's result, in a helper's part or further down is a quote."""
    telling = marked("x", f"{CHANGED}\n{B2}")
    chat.today(A, B2)
    result = {"type": "tool_result", "content": telling}
    chat.log.row(type="user", message={"content": [result]})
    chat.log.row(type="user", isSidechain=True, message={"content": telling})
    chat.log.row(type="queue-operation", operation="enqueue", content=telling)
    chat.log.read(f"What is this?\n{telling}")
    assert B2 in await chat.send("one", read=False)
    # Read into a running turn, two messages in one line.
    chat.log.attachment(
        type="queued_command",
        prompt=[{"type": "text", "text": "hi"}, {"type": "text", "text": f"{telling}one"}],
    )
    assert await chat.send("two") == "two"


# --- the hook ---------------------------------------------------------------


def process_env(start, **more):
    return {
        rule_shelf.TEXT_ENV: start.path,
        rule_shelf.KEY_ENV: start.key,
        rule_shelf.ADDRESS_ENV: "https://deck.example",
        **more,
    }


def test_a7_the_hook_tells_the_difference_to_the_process_own_text(chat):
    env = process_env(chat.start())
    assert hook_texts("compact", env) == [] and hook_texts("startup", env) == []
    chat.today(A, B2)
    [text] = hook_texts("compact", env)
    assert rules_in(f"{text}\n\n")[0] == f"{CHANGED}\n{B2}"
    assert hook_texts("compact", {}) == [], "a process not started from the shelf"
    assert hook_texts("compact", {**env, rule_shelf.KEY_ENV: "gone"}) == []


def test_a8_a_copy_gets_its_own_rules_and_a_moved_chat_its_new_folder(chat):
    env = process_env(chat.start("reviewer"), **{rule_shelf.MOVED_ENV: "The folder moved."})
    [text] = hook_texts("fork", env)
    body, _ = rules_in(f"{text}\n\n")
    assert body.startswith(f"{COPIED}\n{ALL}\n[you] You are a reviewer chat at https://deck.")
    # The copied log's part is the parent's: another kind, with a rule told on top.
    held = told({"you": "You are a primary chat.", "other": "x"}, [body])
    assert held == entries(chat.start("reviewer").text)
    assert hook_texts("resume", env) == ["The folder moved."]
    assert hook_texts("compact", env) == [], "told once, not again after a compaction"


@pytest.mark.parametrize("source", ["fork", "compact"])
def test_a7_a_full_length_text_arrives_whole_in_parts_or_not_at_all(chat, source, monkeypatch):
    """26,000 characters is the most a start text may have."""
    long = [f"[rule-{n}] {'word ' * 280}".strip() for n in range(18)]
    before = process_env(chat.start())
    chat.today(*long)
    text = chat.start().text
    assert len(text) > 25_000
    env = process_env(chat.start()) if source == "fork" else before
    parts = hook_texts(source, env)
    assert 1 < len(parts) <= HOOK_PARTS and max(map(len, parts)) <= HOOK_CHARS + 60
    bodies = [rules_in(f"{part}\n\n")[0] for part in parts]
    held = {} if source == "fork" else entries(f"{YOU}\n{A}\n{B}")
    assert told(held, reversed(bodies)) == entries(text), "in any order"
    assert told(held, bodies[:-1]) == held, "a part is missing: told again with a message"
    monkeypatch.setattr(rule_shelf, "HOOK_PARTS", 2)
    assert hook_texts(source, env) == [], "nothing rather than half"


# --- the shelf and a start ----------------------------------------------------


def test_every_real_text_can_be_taken_apart_and_fits_the_hook(tmp_path):
    assert publish(tmp_path, Composer())
    current = json.loads((tmp_path / rule_shelf.CURRENT).read_text())
    for name in current:
        text = (tmp_path / f"{current[name]}.txt").read_text()
        found = entries(text)
        if name.startswith("locked/"):
            continue
        assert "\n".join(f"[{rule}] {words}" for rule, words in found.items()) == text.strip()
        env = {
            rule_shelf.TEXT_ENV: str(tmp_path / f"{current[name]}.txt"),
            rule_shelf.ADDRESS_ENV: "https://deck.example",
        }
        if "claude_code" in name:
            assert hook_texts("fork", env), name


def test_a1_a_failed_publish_leaves_the_shelf_and_no_token_is_on_it(chat):
    before = chat.start()

    class Broken:
        def start_text(self, *_args):
            raise ValueError("a rule file is missing")

    assert not publish(chat.shelf.root, Broken())
    assert chat.start() == before
    assert publish(chat.shelf.root, Rules("[me] I am {{token}}."))
    assert "I am secret-token." in chat.start().text
    assert not [p for p in chat.shelf.root.iterdir() if "secret-token" in p.read_text()]


def test_a1_texts_left_by_an_earlier_trial_are_not_used(chat):
    """The live folder holds a list from 29 December, before the switch (#6676)."""
    old = "[me] A trial's text."
    (chat.shelf.root / f"{fingerprint(old)}.txt").write_text(old)
    current = chat.shelf.root / "current.json"
    current.write_text(json.dumps({k: fingerprint(old) for k in json.loads(current.read_text())}))
    assert chat.start().text == old
    assert publish(chat.shelf.root, Rules("[me] Today's text."))
    assert "Today's text." in chat.start().text and old not in chat.start().text


def argument(spawn, name):
    return spawn["args"][spawn["args"].index(name) + 1]


async def test_a1_a_start_uses_the_shelf_and_never_fails_for_lack_of_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_START_MOVED", "of the chat this deck runs in")
    shelf = Shelf(tmp_path / "rules")
    host, spawned = _host(tmp_path, shelf=shelf)
    await host.deliver("k0", "start", cwd=str(tmp_path), delegated=False)
    assert argument(spawned[0], "--append-system-prompt") == EMERGENCY
    assert host._records["k0"].guide_fingerprint == "rules:"

    publish(shelf.root, Rules(A))
    await host.deliver("k1", "start", cwd=str(tmp_path), delegated=True)
    text = argument(spawned[1], "--append-system-prompt")
    assert text.startswith("[you] You are a delegated chat at") and "{{" not in text
    assert "claude-helper chat" in argument(spawned[1], "--append-subagent-system-prompt")
    env = spawned[1]["kwargs"]["env"]
    assert Path(env[rule_shelf.TEXT_ENV]).is_file() and rule_shelf.MOVED_ENV not in env
    settings = json.loads(Path(argument(spawned[1], "--settings")).read_text())
    [group] = settings["hooks"]["SessionStart"]
    assert len(group["hooks"]) == HOOK_PARTS and "PermissionDenied" in settings["hooks"]
    ran = subprocess.run(
        ["sh", "-c", group["hooks"][0]["command"]],
        input='{"source": "fork"}',
        env={**env, "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=True,
    )
    assert COPIED in json.loads(ran.stdout)["hookSpecificOutput"]["additionalContext"]

    # A changed rule restarts nothing: the chat is told instead.
    publish(shelf.root, Rules(B))
    assert host._has_todays_guide(host._records["k1"])
    host._records["k1"].guide_fingerprint = "0123456789abcdef"
    assert not host._has_todays_guide(host._records["k1"]), "started before the switch"
    await host.stop()


async def test_a9_a_moved_chat_is_told_by_the_hook_and_not_in_its_start_text(tmp_path):
    shelf = Shelf(tmp_path / "rules")
    publish(shelf.root, Rules(A))
    host, spawned = _host(tmp_path, shelf=shelf)
    await host.deliver("k", "start", cwd=str(tmp_path), delegated=False)
    record = host._records["k"]
    record.relocated_from = "/gone"
    env, _unit, _prefix, command = await host._spawn_plan("k", record, resume_id="sid")
    assert "/gone, which no longer exists" in hook_texts("resume", env)[0]
    assert "/gone" not in " ".join(command)
    await host.stop()


async def test_a1_a_limited_chat_gets_only_its_own_text(tmp_path, monkeypatch):
    monkeypatch.setattr(locked, "write_fetch_config", lambda _root: tmp_path / "fetch.json")
    monkeypatch.setattr(locked, "mcp_servers", lambda _cwd: [])
    monkeypatch.setattr(locked, "folder_guide", lambda _cwd: "The folder's guide.")
    shelf = Shelf(tmp_path / "rules")
    host, _spawned = _host(tmp_path, shelf=shelf)
    record = SimpleNamespace(
        cwd=str(tmp_path), session_token="t", model=None, resume_at=None, resume_at_session=None
    )

    def prompt():
        command = host._locked_command(record, resume_id=None, model=None)
        assert "--settings" not in command
        return command[command.index("--system-prompt") + 1]

    assert prompt() == f"{LOCKED_SYSTEM_PROMPT}\n\nThe folder's guide."
    publish(shelf.root, Rules(A))
    assert prompt().startswith("[you] You are a locked chat")
    await host.stop()


# --- what people see ----------------------------------------------------------


def test_a12_pages_show_only_the_persons_words(tmp_path):
    telling = marked("x", f"{CHANGED}\n{B2}")
    pasted = f"What does this mean?\n{telling}"
    log = Log(tmp_path / "sid.jsonl")
    log.read(f"{telling}Rename the button")
    log.row(type="assistant", message={"content": [{"type": "text", "text": "Done."}]})
    log.attachment(type="queued_command", prompt=f"{telling}and the title")
    log.read(f"{telling}first of two", f"{telling}second of two")
    log.row(type="queue-operation", operation="enqueue", content=f"{telling}typed meanwhile")
    log.read(pasted)

    events = transcripts.read_events(log.path).events
    words = [event.text for event in events if event.role == "user"]
    assert "Rename the button" in words and "and the title" in words
    assert "first of two\nsecond of two" in words and pasted in words
    assert not [text for text in words if text.startswith("<agentdeck-rules")]
    meta = transcripts.transcript_meta(log.path)
    assert "Rename the button" in repr(meta), "its title"
    short = Log(tmp_path / "short.jsonl")
    short.row(type="last-prompt", lastPrompt=f"{telling}the last words")
    assert transcripts.transcript_meta(short.path).last_prompt == "the last words"
    short.row(type="queue-operation", operation="enqueue", content=f"{telling}typed meanwhile")
    assert transcripts.transcript_meta(short.path).last_prompt == "typed meanwhile"
    read = [text for text, _parts in transcripts.read_messages(log.path, since=0)]
    assert "Rename the button" in read
    assert without_rules(telling[:60]) == "", "a preview cut off inside the rules"
    assert without_rules("Plain words") == "Plain words"


async def test_a12_a_quoted_unread_message_has_no_rules(tmp_path):
    host, spawned = _host(tmp_path)
    await host.deliver("k", "start", cwd=str(tmp_path), delegated=False)
    spawned[0]["process"].stdout.emit({"type": "system", "subtype": "init", "session_id": "s"})
    await _settle()
    await host.deliver("k", f"{marked('x', B2)}and this", delegated=False)
    assert [entry["text"] for entry in host._records["k"].unread_messages] == ["and this"]
    await host.stop()


def test_a13_what_decides_the_rules_loads_no_guide_text_and_no_page_code():
    """Part of what #6661 asked: a rule change must not restart the program that sends."""
    code = "import sys, agentdeck.rule_teller; print(*sys.modules)"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    ran = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    loaded = {name for name in ran.stdout.split() if name.startswith("agentdeck.")}
    assert loaded == {
        f"agentdeck.{name}" for name in ("public_origin", "rule_shelf", "rule_teller", "rule_text")
    }


def test_a_chat_is_ruled_by_its_own_role_and_a_limited_one_never(tmp_path):
    from agentdeck.providers.claude_code.provider import ClaudeCodeProvider

    provider = ClaudeCodeProvider()
    account = Account("claude_code:main", "claude_code", "main", tmp_path)
    log = Log(tmp_path / "s.jsonl")
    log.holds(A)
    running = SimpleNamespace(session_id="s", key="claude_code:main:s")
    owned = {}
    client = SimpleNamespace(_owned=owned)
    from agentdeck.providers.claude_code.worker_client import ClaudeWorkerClient

    client.told_role = lambda sid: ClaudeWorkerClient.told_role(client, sid)
    provider._workers = {account.key: client}
    provider._transcript_path = lambda *_args, **_kwargs: log.path
    assert provider.ruled_chat(account, running) is None, "not this deck's chat"
    for entry, role in (
        ({"role": "work"}, "work"),
        ({"role": None, "delegated": True}, "delegated"),
        ({"delegated": False}, "primary"),
        ({"role": "locked"}, None),
        ({"role": "from-the-future"}, None),
    ):
        owned["s"] = entry
        found = provider.ruled_chat(account, running)
        assert (found and found.role) == role
    owned["s"] = {"role": "work"}
    assert provider.ruled_chat(account, running).rules().start == A
