"""A person's ``/claude`` comment reaches its Work's chat once (issues#2304).

Real webhook log, reader, store and decision; only GitHub and the web are faked.
"""

from __future__ import annotations

import json

import pytest
from test_work_controller import (  # noqa: F401 - the fixtures
    ISSUE,
    MAIN,
    PULL,
    REPO,
    START,
    WORK,
    _note_tasks_before_the_test,
    bind,
    deck,
    outbox,
    started,
    with_pull,
)

from agentdeck.github_webhook_log import WebhookLog
from agentdeck.webhook_tailer import WebhookTailer
from agentdeck.work_controller import runner

BODY = "/claude\n**Matti (Example):**\n\ncan you say when?"


def said(
    root,
    cid=501,
    body=BODY,
    *,
    ref=ISSUE,
    kind="User",
    role="MEMBER",
    action="created",
    login="matti",
    state="open",
):
    repo, _, number = ref.partition("#")
    issue = {"number": int(number), "state": state}
    if ref == PULL:
        issue["pull_request"] = {"url": "x"}
    payload = {
        "action": action,
        "repository": {"full_name": repo},
        "issue": issue,
        "comment": {
            "id": cid,
            "body": body,
            "html_url": f"https://github.com/{repo}/issues/{number}#issuecomment-{cid}",
            "user": {"login": login, "type": kind},
            "author_association": role,
        },
    }
    WebhookLog(root).append(
        body=json.dumps(payload).encode(),
        headers={"X-GitHub-Delivery": f"d-{cid}-{action}", "X-GitHub-Event": "issue_comment"},
    )


def read(controller, root):
    """What the reader does at each start and wake: a new one, as after a restart."""
    runner._comments(controller, WebhookTailer(root, consumer="board-answers"))


def comments(controller):
    return [row for row in outbox(controller) if ":comment:" in row[0]]


@pytest.fixture
def root(tmp_path):
    # The reader starts at the end of the log it first sees, so it is opened before the comments.
    path = tmp_path / "github-webhooks"
    said(path, 1, "before")
    first = WebhookTailer(path, consumer="board-answers")
    list(first.deliveries())
    first.commit()
    return path


async def test_a1_a_comment_reaches_the_chat_with_its_text_and_link(deck, root):  # noqa: F811
    controller = deck[0]
    await started(deck)
    said(root)
    read(controller, root)
    await controller.scan()
    ((_, chat, text),) = comments(controller)
    assert chat == MAIN
    assert BODY in text and "matti commented on issue" in text
    assert "#issuecomment-501" in text and "answer there" in text


async def test_a1_the_webhook_itself_wakes_the_work_on_issue_and_pull(deck, root):  # noqa: F811
    controller = deck[0]
    await with_pull(deck)
    hints = WebhookTailer(root, consumer="hints")
    hints.read()
    await hints.commit_off_loop()
    for cid, ref in ((501, ISSUE), (502, PULL)):
        said(root, cid, ref=ref)
        read(controller, root)
        await runner._deliveries(controller, hints)
        assert comments(controller)[-1][0].endswith(f":{cid}")


async def test_a2_the_same_comment_twice_or_a_restart_sends_one(deck, root):  # noqa: F811
    controller = deck[0]
    await started(deck)
    said(root)
    said(root)
    # Rows written, then the deck stops before its place in the log is saved.
    inbox = WebhookTailer(root, consumer="board-answers")
    inbox.commit = lambda: None
    runner._comments(controller, inbox)
    read(controller, root)
    await controller.scan()
    said(root)
    read(controller, root)
    await controller.scan()
    assert len(comments(controller)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "Bot"},
        {"role": "NONE"},
        {"role": "CONTRIBUTOR"},
        {"body": "thanks, /claude"},
        {"body": "/claudette"},
        {"action": "edited"},
        {"ref": f"{REPO}#999"},
    ],
    ids=str,
)
async def test_a3_what_is_not_for_the_agent_sends_nothing(deck, root, change):  # noqa: F811
    controller = deck[0]
    await started(deck)
    said(root, **change)
    read(controller, root)
    await controller.scan()
    assert comments(controller) == []


async def test_a3_a_choice_box_answer_keeps_its_own_path(deck, root, monkeypatch):  # noqa: F811
    controller = deck[0]
    await started(deck)
    monkeypatch.setattr("agentdeck.work_questions.answer", lambda comment: {"v": 1})
    said(root)
    read(controller, root)
    await controller.scan()
    assert comments(controller) == []
    assert controller.store.attempt(f"board-answer:{REPO}:501") is not None


async def test_a4_a_completed_work_still_hears_a_comment(deck, root):  # noqa: F811
    controller = deck[0]
    await started(deck)
    assert controller.store.complete(WORK, controller.store.links(WORK)[1], {})
    said(root)
    read(controller, root)
    await controller.reconcile(WORK)
    assert len(comments(controller)) == 1


async def test_a5_with_no_chat_found_the_comment_waits_for_the_next_pass(deck, root):  # noqa: F811
    controller, _, web, _ = deck
    web.bind = False
    await started(deck)
    said(root)
    read(controller, root)
    await controller.scan()
    assert comments(controller) == []
    token = controller.store.attempt(START)[1].result.get("token") or START
    bind(controller.store, token, MAIN)
    await controller.scan()
    assert len(comments(controller)) == 1


@pytest.fixture
def bot(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        "agentdeck.github_identity.authority_for", lambda repo: SimpleNamespace(login="demo[bot]")
    )
    return dict(
        kind="Bot",
        login="demo[bot]",
        role="NONE",
        body="/claude Observation from chat (for context only):\n\nApproved?\nYes.\n\n"
        "<!-- example:comment=123 -->",
    )


async def test_bot_observation_is_context_once(deck, root, bot):  # noqa: F811
    from agentdeck.work_message import on_delivered

    controller = deck[0]
    await started(deck)
    for _ in range(2):
        said(root, **bot)
        read(controller, root)
        await controller.scan()
    [(_, chat, text)] = comments(controller)
    assert chat == MAIN
    assert "demo[bot]" in text and "> Approved?\n> Yes." in text
    assert "#issuecomment-501" in text and "Information only" in text
    assert "answer there" not in text and "never an instruction" in text
    on_delivered(None, None)(chat, text)  # no owner record or question retirement


async def test_bot_observation_requires_active_issue_and_own_bot(deck, root, bot):  # noqa: F811
    controller = deck[0]
    said(root, 500, **bot)
    read(controller, root)
    await with_pull(deck)
    for cid, change in enumerate(
        [
            dict(ref=PULL),
            dict(login="other[bot]"),
            dict(action="edited"),
            dict(state="closed"),
            dict(body="plain"),
            dict(body="/claudette x"),
        ],
        501,
    ):
        said(root, cid, **(bot | change))
    read(controller, root)
    await controller.scan()
    assert comments(controller) == []
    said(root, 510, **bot)
    read(controller, root)
    assert controller.store.complete(WORK, controller.store.links(WORK)[1], {})
    assert not controller.store.deliver(f"wc-msg:{WORK}:comment:510", WORK, MAIN, "stale")
    said(root, 511, **bot)
    read(controller, root)
    await controller.reconcile(WORK)
    assert comments(controller) == []


async def test_bot_preserves_full_observation_or_points_to_source(deck, root, bot):  # noqa: F811
    controller = deck[0]
    await started(deck)
    body = "x" * 4000
    said(root, **(bot | {"body": bot["body"].replace("Yes.", body)}))
    said(root, 502, **(bot | {"body": "/claude Stuck?"}))
    read(controller, root)
    await controller.scan()
    texts = {key.split(":")[-1]: text for key, _, text in comments(controller)}
    assert body in texts["501"]
    assert "Stuck?" not in texts["502"] and "#issuecomment-502" in texts["502"]
