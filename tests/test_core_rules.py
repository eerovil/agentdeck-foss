"""The new core's runner puts the rules a chat lacks in front of its next message (#6694)."""

from types import SimpleNamespace

from test_rules_told import B2, A, B, C, Log
from test_rules_told import Rules as Composer

from agentdeck.agent_guide.publish import publish
from agentdeck.config import AppConfig
from agentdeck.core.records import FORMS
from agentdeck.core.rules import Rules
from agentdeck.db import Db
from agentdeck.rule_shelf import Shelf
from agentdeck.saving import Saver, Statement, Step

KEY = "claude_code:test:s1"


def test_a_message_carries_what_the_chat_lacks_and_todays_core_knows_it(tmp_path):
    config = AppConfig(history={"db_path": str(tmp_path / "deck.db")})
    db = Db(tmp_path / "deck.db")
    saver = Saver(tmp_path / "deck.db", FORMS)
    row = ("c1", "claude_code:test", "w1", "s1", "a-token", "primary")
    columns = "(id, account, worker_key, session, token, role)"
    saver.save(
        Step((Statement(f"INSERT INTO core_chats {columns} VALUES (?, ?, ?, ?, ?, ?)", row, 1),))
    )
    root = config.history.rules_path
    assert publish(root, Composer(A, B))
    log = Log(tmp_path / "s1.jsonl")
    given = Shelf(root).start(
        "primary", "claude_code", token="a-token", address=_address()
    )
    log.holds(given.text)
    rules = Rules(saver, config)
    chat = SimpleNamespace(account="claude_code:test", session="s1", role="primary")

    def ask(send_id, words="hello", **also):
        return rules.ask(send_id, SimpleNamespace(**vars(chat) | also), log.path, words)

    assert ask("m1") == ""
    assert publish(root, Composer(A, B2, C))
    first = ask("m2")
    assert B2 in first and C in first and A not in first
    assert ask("m2") == first, "a second try of the same message"
    assert ask("m3") == "", "it is on its way with the earlier one"
    rules.refused("m2")
    assert ask("m4", "Stuck?") == "", "never in front of what the program would drop"
    assert ask("m5") == first.replace(_name(first), _name(ask("m5")))
    log.read(ask("m5") + "hello")
    assert ask("m6") == ""
    # Today's core reads the same rows after a switch back.
    assert [text for text, _at in db.rules_sent(KEY, 0)] == [ask("m5")]
    # Lines that a person took out of the chat tell it nothing.
    db.chats.hide_lines(KEY, 2, 2)
    assert C in ask("m7")
    assert ask("m8", role="locked") == "" == rules.ask("m9", chat, None, "hello")


def _address() -> str:
    from agentdeck.public_origin import public_origin

    return public_origin()


def _name(rules: str) -> str:
    from agentdeck.rule_text import split_rules

    [(name, _body)] = split_rules(rules)[0]
    return name
