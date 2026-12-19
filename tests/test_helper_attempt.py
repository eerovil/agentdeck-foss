"""Codex helpers, from job admission through a receipt for the original head."""

import itertools
import json
import sqlite3
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agentdeck import codex_helpers, helper_attempt, helper_binding, issue_post
from agentdeck import pre_review_helpers as h
from agentdeck.db import Db
from agentdeck.helper_binding import Binding
from agentdeck.jobs import Job
from agentdeck.models import IssueRef, PullRequestRef
from agentdeck.work import WorkRef

HEAD = "a" * 40
KEY = "codex:cx:leg:one"
BINDING = Binding(KEY, "o/issues#2", "o/repo#1")


@pytest.fixture
def bound(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENTDECK_JOB_ID", "ab" * 6)
    monkeypatch.setenv("AGENTDECK_HELPER_USAGE_LOG", str(tmp_path / "usage"))
    monkeypatch.setattr(
        helper_binding.poller_ops, "codex_work", lambda root, repo: repo == "o/issues"
    )
    monkeypatch.setattr(
        helper_binding.poller_ops, "work_accounts", lambda root: {"o/issues": ("codex:cx",)}
    )
    monkeypatch.setattr(
        h, "read_pull", lambda *a: h.Pull("o/repo", 1, "", "Refs o/issues#2", "main", "", HEAD)
    )
    db = Db(tmp_path / "db")
    db.record_session_token("original", KEY)
    db.bind_session_work(KEY, BINDING.work.work_id, "side_chat")
    db.record_session_pull_request(KEY, PullRequestRef("o/repo", 1))
    config = SimpleNamespace(
        poller=SimpleNamespace(root=tmp_path),
        build_accounts=lambda: [SimpleNamespace(key="codex:cx")],
    )
    return db, config


def test_queue_verifies_the_original_leg_and_registered_work(bound):
    db, config = bound
    command = [
        "agentdeck",
        "pre-review-helpers",
        "--cwd",
        ".",
        "--pull",
        BINDING.pull,
        "--issue",
        BINDING.issue,
    ]
    body = SimpleNamespace(
        command=command, cwd=".", helper_token="original", session_key=KEY, work_id=""
    )
    binding = helper_binding.admission(db, config, body)
    assert binding == BINDING
    job = Job("id", command, ".", "log", 1, helper_binding=asdict(binding))
    assert Job.from_dict(job.to_dict()).helper_binding == asdict(binding)
    assert "original" not in str(job.to_dict())
    for name in ("session_key", "helper_token", "work_id"):
        with pytest.raises(ValueError):
            helper_binding.admission(db, config, SimpleNamespace(**{**vars(body), name: "wrong"}))
    db.bind_session_work(KEY, "github_issue:o/other#7", "side_chat")
    with pytest.raises(ValueError, match="specific Work"):
        binding.verify(db, config)
    db.register_chat_pull_requests(KEY, [KEY], [PullRequestRef("o/repo", 1, binding.work.work_id)])
    binding.verify(db, config)
    db.delete_session_pull_requests(KEY)
    with pytest.raises(ValueError):
        binding.verify(db, config)


def test_codex_final_event_and_failures(tmp_path):
    path = tmp_path / "output"
    events = [
        {"type": "thread.started", "thread_id": "x"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0}},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "commentary", "text": "checking"},
        },
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "phase": "final_answer",
                "text": "## Findings\n1. example",
            },
        },
        {
            "type": "turn.completed",
            "usage": {
                "input_tokens": 19711,
                "cached_input_tokens": 9600,
                "cache_write_input_tokens": 0,
                "output_tokens": 159,
                "reasoning_output_tokens": 21,
            },
        },
    ]
    path.write_text("\n".join(map(json.dumps, events)))
    result = codex_helpers.outcome(1, path, 0, 2)
    assert result.findings == "1. example" and result.usage["input_tokens"] == 10111
    assert result.usage["cache_read_tokens"] == 9600 and result.usage["cost_usd"] is None
    assert codex_helpers.outcome(1, path, 124, 3).exit == "timeout"
    assert codex_helpers.outcome(1, path, 1, 1).failed
    for invalid in [events[:-1], events[:3] + events[-1:], [*events, {"type": "turn.failed"}]]:
        path.write_text("\n".join(map(json.dumps, invalid)))
        assert codex_helpers.outcome(1, path, 0, 2).failed


def test_crash_recovery_does_not_repeat_paid_checks_or_usage(bound, tmp_path, monkeypatch, capsys):
    run = h.Run(tmp_path)
    attempt = helper_attempt.Attempt(BINDING, HEAD)
    helper_attempt.save(attempt.directory / "result-1", asdict(h.Outcome(1, findings="retained")))
    helper_attempt.save(attempt.directory / "intent-2", 1)
    launched = []

    def prepare(repo, root, part):
        launched.append(part)
        return ["example"], {}, repo

    monkeypatch.setattr(codex_helpers, "prepare", prepare)
    monkeypatch.setattr(
        helper_attempt.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(poll=lambda: 0)
    )
    monkeypatch.setattr(codex_helpers, "outcome", lambda *a: h.Outcome(3, findings="new"))
    pull = h.Pull("o/repo", 1, "", "", "main", "", HEAD)
    prompts = {i: "check" for i in (1, 2, 3)}
    args = (dict.fromkeys(prompts, tmp_path), prompts, {}, tmp_path, pull, "base", [])
    attempt.launch(run, *args)
    assert not (attempt.directory / "output-3").exists()
    assert launched == [3]
    assert "retained" in capsys.readouterr().out
    # #5496: --again on a checked verified head says it does not check again, then reports.
    assert helper_attempt.Attempt(BINDING, HEAD).recover(pull, again=True)
    out = capsys.readouterr().out
    assert out.startswith(f"o/repo#1 at {HEAD[:12]} was already checked at ")
    assert "--again does not check it again" in out and "retained" in out and launched == [3]
    assert helper_attempt.Attempt(BINDING, HEAD).recover(pull)
    assert "already checked" not in capsys.readouterr().out
    (attempt.directory / "report").unlink()
    assert helper_attempt.Attempt(BINDING, HEAD).recover(pull)
    assert launched == [3]
    assert len((tmp_path / "usage").read_text().splitlines()) == 3
    assert "uncertain" in capsys.readouterr().out


async def test_uncertain_receipt_reconciles_only_its_own_trusted_marker(bound, monkeypatch):
    from agentdeck import review_paperwork

    db, config = bound
    attempt = helper_attempt.Attempt(BINDING, HEAD)
    helper_attempt.save(attempt.directory / "report", "checks")
    posted = []

    async def post(db, *, action_id, target, comment):
        posted.append(comment)
        return issue_post.Outcome(issue_post.UNCERTAIN, target)

    rows = []

    async def read(*args):
        return {"comments": rows}

    monkeypatch.setattr(issue_post, "post", post)
    monkeypatch.setattr(review_paperwork, "_read", read)
    monkeypatch.setattr(
        helper_binding.github_identity, "authority_for", lambda repo: SimpleNamespace(login="agent")
    )

    async def send():
        return await helper_binding.receipt(db, config, BINDING, HEAD, "fixed", "original")

    with pytest.raises(ValueError):
        await send()
    assert review_paperwork.helper_receipt(posted[0], "o/repo", 1, "o/issues")
    rows.extend(
        [
            {"body": posted[0].replace(HEAD, "b" * 40), "author": {"login": "agent"}, "url": "old"},
            {"body": posted[0], "author": {"login": "other"}, "url": "wrong"},
        ]
    )
    with pytest.raises(ValueError, match="second"):
        await send()
    rows.append({"body": posted[0], "author": {"login": "agent"}, "url": "correct"})
    assert await send() == "correct"
    rows.clear()
    assert await send() == "correct"
    assert len(posted) == 1


def helper_job(session, token):
    command = ["agentdeck", "pre-review-helpers", "--cwd", ".", "--pull", BINDING.pull]
    command += ["--issue", BINDING.issue]
    return SimpleNamespace(
        command=command, cwd=".", helper_token=token, session_key=session, work_id=""
    )


@pytest.mark.parametrize(
    ("body", "registered", "issue", "says", "silent"),
    [
        # The reported case: a bare number is an issue of the pull request's own repository.
        (
            "Refs #2",
            "o/issues#2",
            "o/issues#2",
            ["body names o/repo#2, but --issue is o/issues#2", "write `Refs o/issues#2`"],
            "registered for",
        ),
        # Its first call: a bare --issue is read as the body's, so the registration differs.
        (
            "Refs #2",
            "o/issues#2",
            "2",
            ["registered for o/issues#2, not o/repo#2", "--issue o/issues#2`", "`Refs o/issues#2`"],
            "body names",
        ),
        (
            "Refs o/issues#2\nCloses o/issues#3",
            "o/issues#2",
            "o/issues#2",
            ["body names o/issues#3, but", "name no other issue"],
            "registered for",
        ),
        ("Refs #2", "o/repo#3", "o/repo#2", ["registered for o/repo#3", "`Refs #3`"], "body names"),
        # Body and registration agree on another Work: both have to change, so both are said.
        (
            "Refs o/issues#3",
            "o/issues#3",
            "o/issues#2",
            [
                "registered for o/issues#3, not",
                "write `Refs o/issues#2` in its body and name no other",
            ],
            "body names",
        ),
        # Registered for both, and the body names the wrong one.
        (
            "Refs o/issues#3",
            "o/issues#2 o/issues#3",
            "o/issues#2",
            ["body names o/issues#3, but", "write `Refs o/issues#2`", "remove the wrong"],
            "names no issue",
        ),
        ("", "", "o/issues#2", ["not registered for a Work", "`Refs o/issues#2`"], "--issue"),
        (
            "Refs o/issues#4",
            "o/issues#3",
            "o/issues#2",
            ["body names o/issues#4, but", "registered for o/issues#3, not"],
            "names no issue",
        ),
        ("Refs #2", "o/issues#2", "", ["more than one Work (o/issues#2, o/repo#2)"], "--issue"),
        ("", "", "", ["not registered", "`Refs <owner>/<repo>#<issue>`"], "--issue"),
    ],
)
def test_a_refused_owner_names_what_it_found_and_the_line_to_write(
    tmp_path, body, registered, issue, says, silent
):
    """#5762: the refusal said only "missing, ambiguous or contradicts --issue"."""
    db = Db(tmp_path / "db")
    for number, one in enumerate(registered.split()):
        work = WorkRef.from_issue(IssueRef.parse(one))
        session = f"{KEY}-{number}"
        db.bind_session_work(session, work.work_id, "side_chat")
        db.record_session_pull_request(session, PullRequestRef("o/repo", 1))
    pull = h.Pull("o/repo", 1, "", body, "main", "", HEAD)
    with pytest.raises(ValueError) as refused:
        helper_binding.owner(db, pull, issue)
    text = str(refused.value)
    assert [part for part in says if part not in text] == [], text
    assert silent not in text


def test_following_a_refusal_once_is_enough():
    """Every mix of right, wrong and missing in the body and the registration: an agent that does
    only what the text says is accepted, and registered for that Work alone, on the next try."""
    right, *wrong = works = ["o/issues#2", "o/issues#3", "o/repo#2"]
    mixes = [set(c) for n in range(4) for c in itertools.combinations(works, n)]

    def ask(body, registered):
        pull = h.Pull("o/repo", 1, "", "\n".join(f"Refs {one}" for one in body), "main", "", HEAD)
        rows = [PullRequestRef("o/repo", 1, work_id=f"github_issue:{one}") for one in registered]
        db = SimpleNamespace(load_session_pull_requests_or_raise=lambda: {KEY: rows})
        return helper_binding.owner(db, pull, right)

    refused = 0
    for body, registered in itertools.product(mixes, mixes):
        if body | registered == {right}:
            assert ask(body, registered)
            continue
        with pytest.raises(ValueError) as caught:
            ask(body, registered)
        refused += 1
        text = str(caught.value)
        after, rows = set(body), set(registered)
        if "name no other issue" in text:
            after -= set(wrong)
        if f"write `Refs {right}`" in text:
            after.add(right)
        if "remove that registration" in text or "remove the wrong registration" in text:
            rows -= set(wrong)
        if "register it" in text or "register the pull request" in text:
            rows.add(right)
        assert rows == {right}, (body, registered, text)
        assert ask(after, rows).source_key == right, (body, registered, text)
    assert refused == 61


def test_a_registration_for_an_unreadable_work_is_not_called_missing(tmp_path):
    db = Db(tmp_path / "db")
    db.record_session_pull_request(KEY, PullRequestRef("o/repo", 1, work_id="other:thing"))
    with pytest.raises(ValueError, match="cannot establish the pull request's owning Work"):
        helper_binding.owner(db, h.Pull("o/repo", 1, "", "", "main", "", HEAD), "")


async def test_a_moved_leg_continues_the_run_and_posts_the_receipt_once(bound, monkeypatch):
    """A usage move continues the chat as a new leg with its own token (#5502)."""
    db, config = bound
    moved = "claude_code:alt:leg:two"
    db.append_chat_leg(KEY, moved)
    db.record_session_token("moved", moved)
    stranger = "codex:cx:other"
    db.record_session_token("stranger", stranger)
    db.bind_session_work(stranger, BINDING.work.work_id, "side_chat")
    db.record_session_pull_request(stranger, PullRequestRef("o/repo", 1))
    # Before any run of this commit, each leg is its own submitter, here on an account the
    # project does not allow.
    with pytest.raises(ValueError, match="account is unavailable"):
        helper_binding.admission(db, config, helper_job(moved, "moved"))
    attempt = helper_attempt.Attempt(BINDING, HEAD)
    helper_attempt.save(attempt.directory / "report", "checks")
    # After it, the moved leg's run takes the kept binding: it reads back the kept report
    # under its own job and pays no second account. Another chat of the Work does not, so
    # its run is refused before anything is shown or spent.
    assert helper_binding.admission(db, config, helper_job(moved, "moved")) == BINDING
    other = helper_binding.admission(db, config, helper_job(stranger, "stranger"))
    assert other.session == stranger
    with pytest.raises(h.NotRun, match="different submitting Work") as refused:
        helper_attempt.Attempt(other, HEAD)
    assert "checks" not in str(refused.value)
    posted = []

    async def post(db, *, action_id, target, comment):
        posted.append(comment)
        db.settle_work_action(action_id, issue_post.DONE, "landed")
        return issue_post.Outcome(issue_post.DONE, target, url="landed")

    monkeypatch.setattr(issue_post, "post", post)
    with pytest.raises(ValueError, match="chat that ran these checks"):
        await helper_binding.receipt(db, config, BINDING, HEAD, "fixed", "stranger")
    with pytest.raises(ValueError, match="no finished report"):
        await helper_binding.receipt(db, config, other, HEAD, "fixed", "stranger")
    with pytest.raises(ValueError, match="no finished report"):
        await helper_binding.receipt(db, config, BINDING, "b" * 40, "fixed", "moved")
    # Another chat cannot tell a commit with a report from one without.
    with pytest.raises(ValueError, match="chat that ran these checks"):
        await helper_binding.receipt(db, config, BINDING, "b" * 40, "fixed", "stranger")
    # The moved leg's run may read back this commit's run, never start one on a newer head.
    with pytest.raises(h.NotRun, match="only continue"):
        helper_attempt.Attempt(BINDING, "b" * 40, continues=True)
    assert not BINDING.record("b" * 40).exists()
    assert helper_attempt.Attempt(BINDING, HEAD, continues=True).directory == attempt.directory
    reading = db._reading

    def broken():
        raise sqlite3.OperationalError("disk I/O error")

    # A token read that fails is a refusal with a reason, never "no such leg".
    monkeypatch.setattr(db, "_reading", broken)
    with pytest.raises(ValueError, match="cannot read"):
        await helper_binding.receipt(db, config, BINDING, HEAD, "fixed", "moved")
    with pytest.raises(ValueError, match="cannot read"):
        helper_binding.admission(db, config, helper_job(moved, "moved"))
    with pytest.raises(ValueError, match="cannot read"):
        BINDING.verify(db, config)
    monkeypatch.setattr(db, "_reading", reading)
    real = db.helper_membership

    def unreadable(session):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "helper_membership", unreadable)
    with pytest.raises(ValueError, match="cannot read"):
        await helper_binding.receipt(db, config, BINDING, HEAD, "fixed", "moved")
    with pytest.raises(ValueError, match="cannot read"):
        helper_binding.admission(db, config, helper_job(moved, "moved"))
    with pytest.raises(ValueError, match="cannot read"):
        BINDING.verify(db, config)
    monkeypatch.setattr(db, "helper_membership", real)
    assert not posted
    assert await helper_binding.receipt(db, config, BINDING, HEAD, "fixed", "moved") == "landed"
    assert await helper_binding.receipt(db, config, BINDING, HEAD, "again", "original") == "landed"
    assert len(posted) == 1


@pytest.mark.parametrize("same_chat", [False, True])
async def test_a_moved_pull_request_keeps_its_finished_report(
    bound, monkeypatch, capsys, tmp_path, same_chat
):
    """The pull request moved from o/issues#2 to o/issues#3 on an unchanged commit (#5674)."""
    db, config = bound
    posted = []

    async def post(db, *, action_id, target, comment):
        posted.append((str(target.number), comment))
        url = f"landed-{target.number}"
        db.settle_work_action(action_id, issue_post.DONE, url)
        return issue_post.Outcome(issue_post.DONE, target, url=url)

    monkeypatch.setattr(issue_post, "post", post)
    attempt = helper_attempt.Attempt(BINDING, HEAD)
    kept = (attempt.directory / "binding").read_bytes()
    helper_attempt.save(attempt.directory / "report", "the findings")
    assert await helper_binding.receipt(db, config, BINDING, HEAD, "fixed", "original")

    chat, token = (KEY, "original") if same_chat else ("codex:cx:leg:new", "new")
    pull = h.Pull("o/repo", 1, "", "Refs o/issues#3", "main", "", HEAD)
    monkeypatch.setattr(h, "read_pull", lambda *a: pull)
    work = WorkRef("o/issues", 3).work_id
    db.record_session_token(token, chat)
    db.bind_session_work(chat, work, "side_chat")
    if same_chat:
        db.delete_session_pull_requests(KEY)
    db.record_session_pull_request(chat, PullRequestRef("o/repo", 1, work_id=work))
    job = helper_job(chat, token)
    job.command[-1] = "o/issues#3"
    if not same_chat:
        # Registered to both Works: nobody can say whose it is.
        with pytest.raises(ValueError, match="one Work owns it"):
            helper_binding.admission(db, config, job)
        db.delete_session_pull_requests(KEY)
    moved = helper_binding.admission(db, config, job)
    assert moved == Binding(chat, "o/issues#3", BINDING.pull)

    capsys.readouterr()
    assert helper_attempt.Attempt(moved, HEAD).recover(pull)
    shown = capsys.readouterr().out
    assert shown.startswith("These checks ran under o/issues#2")
    assert "the findings" in shown and f"--receipt {'ab' * 6}" in shown
    assert not (tmp_path / "usage").exists()
    assert (attempt.directory / "binding").read_bytes() == kept

    for _ in range(2):
        url = await helper_binding.receipt(db, config, moved, HEAD, "dropped", token)
        assert url == "landed-3"
    assert [number for number, _ in posted] == ["2", "3"]
    assert f"helper-receipt o/issues#3 o/repo#1 {HEAD}" in posted[1][1]

    # A job admitted only to continue its chat's run on one commit neither takes over nor
    # reads another Work's run on the head it finds: here finished, then with nothing spent.
    unspent = helper_attempt.Attempt(BINDING, "d" * 40).directory / "binding"
    before = unspent.read_bytes()
    for head in (HEAD, "d" * 40):
        with pytest.raises(h.NotRun, match="only continue"):
            helper_attempt.Attempt(moved, head, continues=True)
    assert unspent.read_bytes() == before
    assert (attempt.directory / "binding").read_bytes() == kept

    # A stored binding that names nobody is refused and kept, never taken for an absent one.
    for text in ("null", "[]", "{}", "{broken"):
        unspent.write_text(text)
        for continues in (False, True):
            with pytest.raises((h.NotRun, ValueError)):
                helper_attempt.Attempt(moved, "d" * 40, continues=continues)
        assert unspent.read_text() == text

    # A run that stopped after its plan may have spent: the new Work neither continues nor
    # judges it.
    (attempt.directory / "report").unlink()
    helper_attempt.save(attempt.directory / "plan", [[1], "base", []])
    with pytest.raises(h.NotRun, match="started under o/issues#2.*never finished") as refused:
        helper_attempt.Attempt(moved, HEAD)
    assert not isinstance(refused.value, h.NoRoom)
    with pytest.raises(ValueError, match="no finished report"):
        await helper_binding.receipt(db, config, moved, HEAD, "fixed", token)
    # A commit nobody checked, or whose old run stopped before its plan and so spent nothing,
    # is an ordinary new run the new Work owns.
    helper_attempt.Attempt(BINDING, "c" * 40)
    for head in ("b" * 40, "c" * 40):
        fresh = helper_attempt.Attempt(moved, head)
        assert not fresh.moved_from and not fresh.recover(pull)
        assert json.loads((fresh.directory / "binding").read_text()) == asdict(moved)


async def test_runtime_checks_the_queued_binding_again_before_launch(bound, tmp_path):
    from dataclasses import replace

    from httpx import ASGITransport, AsyncClient

    from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, JobsConfig, PollerConfig
    from agentdeck.runtime import create_runtime_app

    app = create_runtime_app(
        AppConfig(
            poller=PollerConfig(root=str(tmp_path)),
            history=HistoryConfig(db_path=str(tmp_path / "db")),
            jobs=JobsConfig(state_dir=str(tmp_path / "jobs")),
            accounts=[AccountConfig(provider="codex", label="cx", config_dir=str(tmp_path))],
        )
    )
    body = {
        "command": [
            "agentdeck",
            "pre-review-helpers",
            "--cwd",
            ".",
            "--issue",
            BINDING.issue,
            "--pull",
            BINDING.pull,
        ],
        "cwd": str(tmp_path),
        "session_key": KEY,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://runtime") as client:
        assert (await client.post("/jobs", json=body)).status_code == 422
        response = await client.post("/jobs", json={**body, "helper_token": "original"})
        assert response.status_code == 200, response.text
        assert "original" not in response.text
        job_id = response.json()["id"]
        path = f"/jobs/{job_id}/helper"
        assert (await client.get(path)).status_code == 409
        queue = app.state.jobs
        queue._jobs[job_id] = replace(queue.get(job_id), state="running")
        assert (await client.get(path)).json() == asdict(BINDING)
        # A job a moved leg submitted runs on the kept binding and may only continue it.
        moved = replace(queue.get(job_id), session_key="claude_code:alt:leg:two")
        queue._jobs[job_id] = moved
        assert (await client.get(path)).json() == {**asdict(BINDING), "continues": True}
        queue._jobs[job_id] = replace(moved, session_key=KEY)
        app.state.budget_db.delete_session_pull_requests(KEY)
        assert (await client.get(path)).status_code == 409


def test_unavailable_sandbox_stops_before_a_paid_call(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "auth.json").touch()
    monkeypatch.setattr(codex_helpers.shutil, "which", lambda name: "/bin/false")
    probes = []

    def probe(argv, **kwargs):
        probes.append(argv)
        assert "AGENTDECK_URL" not in kwargs["env"]
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(codex_helpers.subprocess, "run", probe)
    with pytest.raises(h.NotRun, match="isolated checkout"):
        codex_helpers.prepare(repo, tmp_path, 1)
    assert len(probes) == 1 and probes[0][1:4] == ["sandbox", "-P", "helper"]


def test_torn_usage_append_recovers_once(tmp_path):
    path = tmp_path / "usage"
    row = json.dumps({"attempt": "abc", "helper": 1})
    path.write_text(row + '\n{"attempt":"abc"')
    lines = [row + "\n", json.dumps({"attempt": "abc", "helper": 2}) + "\n"]
    for _ in range(2):
        helper_attempt.append_usage(path, lines, "abc")
    assert [
        json.loads(line)["helper"] for line in path.read_text().splitlines() if line.endswith("}")
    ] == [1, 2]


@pytest.mark.parametrize("extra", [[], ["--issue", "2"]])
def test_shorthand_resolves_before_policy(bound, monkeypatch, tmp_path, extra):
    db, config = bound
    pull = h.Pull("o/repo", 1, "", "Refs o/issues#2", "main", "", HEAD)
    monkeypatch.setattr(h, "read_pull", lambda spec, cwd: pull)
    body = SimpleNamespace(
        command=["agentdeck", "pre-review-helpers", "--cwd", ".", "--pull", "1", *extra],
        cwd=str(tmp_path),
        helper_token="original",
        session_key=KEY,
        work_id="",
    )
    assert helper_binding.admission(db, config, body) == BINDING
    monkeypatch.setattr(helper_binding.poller_ops, "codex_work", lambda root, repo: False)
    body.helper_token = ""
    assert helper_binding.admission(db, config, body) is None


def test_unmanaged_and_unreadable_projects(tmp_path):
    policy = helper_binding.poller_ops.codex_work
    assert policy(tmp_path, "o/repo") is False
    manifest = tmp_path / "instances/example/poller.toml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("[broken")
    assert policy(tmp_path, "o/repo") is None


def test_legacy_report_spelling(tmp_path):
    legacy = tmp_path / f"O--Repo-1-{HEAD[:12]}.report"
    legacy.touch()
    pull = h.Pull("o/repo", 1, "", "", "main", "", HEAD)
    assert h.head_files(pull, tmp_path)[1] == legacy


def test_probe_timeout_blocks_cleanly(monkeypatch, capsys):
    def timeout(args):
        raise h.subprocess.TimeoutExpired("probe", 15)

    monkeypatch.setattr(h, "run_helpers", timeout)
    assert h.main(["--cwd", ".", "--pull", "1"]) == 1
    assert "Helper checks blocked" in capsys.readouterr().err


@pytest.mark.parametrize("stop", ["no room", "held", "unbound"])
def test_only_a_bound_run_with_no_room_prints_a_receipt_line(monkeypatch, capsys, stop):
    def refused(args):
        if stop == "no room":
            raise h.NoRoom("the submitting account codex:cx has no room", "o/repo#1")
        # A held, mismatched, legacy or partial head: the established read path, no receipt.
        raise h.NotRun("a verified run holds this head; read its report when it finishes")

    from agentdeck import job_client

    monkeypatch.setattr(h, "run_helpers", refused)
    if stop != "unbound":
        monkeypatch.setenv("AGENTDECK_BOUND_HELPER", "1")
        monkeypatch.setattr(job_client, "_call", lambda *a, **k: asdict(BINDING))
    assert h.main(["--cwd", ".", "--pull", "1"]) == 1
    out = capsys.readouterr()
    assert "Helper checks blocked" in out.err
    if stop == "no room":
        assert out.out.startswith(
            "Helper checks: o/repo#1 did not run (the submitting account codex:cx has no room"
        )
    else:
        assert "did not run" not in out.out


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    ("cause", "why"),
    [("full", "weekly meter at 100%"), ("unreadable", "the deck's accounts are unreadable")],
)
def test_only_a_full_account_on_an_unplanned_head_did_not_run(
    monkeypatch, tmp_path, partial, cause, why
):
    attempt = SimpleNamespace(binding=SimpleNamespace(account="codex:cx"), directory=tmp_path)
    if partial:
        (tmp_path / "plan").write_text("[]")  # an earlier attempt got as far as its plan
    usage = [{"account_key": "codex:cx", "five_hour_pct": None, "seven_day_pct": 100.0}]

    def read_usage(url):
        if cause == "unreadable":
            raise h.NotRun("the deck's accounts are unreadable: refused")
        return usage

    monkeypatch.setattr(h, "read_issue", lambda *a: {})
    monkeypatch.setattr(h, "issue_text", lambda *a: "")
    monkeypatch.setattr(h, "account_roots", lambda: {"codex:cx": tmp_path})
    monkeypatch.setattr(h, "read_usage", read_usage)
    args = SimpleNamespace(attempt=attempt, url="http://deck")
    pull = h.Pull("o/repo", 1, "", "", "main", "", HEAD)
    with pytest.raises(h.NotRun, match=why) as raised:
        h._run_locked(args, str(tmp_path), pull, "o/repo#1", "o/issues#2", ("o/issues", 2))
    assert isinstance(raised.value, h.NoRoom) is (cause == "full" and not partial)
    if isinstance(raised.value, h.NoRoom):
        assert raised.value.ref == "o/repo#1"


@pytest.mark.parametrize("evidence", ["body", "legacy", "scoped", "ambiguous"])
def test_wrong_legacy_issue_never_selects_the_payer(bound, monkeypatch, tmp_path, evidence):
    from agentdeck import config

    db, settings = bound
    settings.history = SimpleNamespace(db_path=str(db.path), usage_retention_days=30)
    settings.context_management = SimpleNamespace(retention_days=30)
    monkeypatch.setattr(config, "load_config", lambda: settings)
    monkeypatch.setattr(h, "check_network", lambda: None)
    if evidence == "body":
        db.delete_session_pull_requests(KEY)
    if evidence == "scoped":
        db.register_chat_pull_requests(
            KEY, [KEY], [PullRequestRef("o/repo", 1, BINDING.work.work_id)]
        )
    body = {
        "legacy": "",
        "scoped": "Refs o/free#7",
        "body": "Refs o/issues#2",
        "ambiguous": "Refs o/free#7 and Refs o/issues#2",
    }[evidence]
    monkeypatch.setattr(h, "read_pull", lambda *a: h.Pull("o/repo", 1, "", body, "main", "", HEAD))
    argv = ["--cwd", ".", "--pull", BINDING.pull, "--issue", "o/free#7"]
    request = SimpleNamespace(
        command=["agentdeck", "pre-review-helpers", *argv],
        cwd=str(tmp_path),
        work_id="",
        session_key="",
        helper_token="",
    )
    why = "body names o/issues#2" if evidence == "body" else "registered for"
    with pytest.raises(ValueError, match=why):
        helper_binding.admission(db, settings, request)
    args = h.argument_parser().parse_args(argv)
    args.check_policy = True
    with pytest.raises(ValueError, match=why):
        h.run_helpers(args)
    settings.history.db_path = str(tmp_path / "missing-db")
    with pytest.raises(ValueError, match="ownership database"):
        h.run_helpers(args)
    assert not (tmp_path / "missing-db").exists()


def test_running_mixed_case_legacy_lock_blocks_without_report(tmp_path):
    import os

    pull = h.Pull("o/repo", 1, "", "", "main", "", HEAD)
    old = tmp_path / f"O--Repo-1-{HEAD[:12]}.lock"
    fd, _ = h.take_head_lock(old)
    try:
        lock, report = h.head_files(pull, tmp_path)
        assert not report.exists()
        assert h.take_head_lock(lock) == (None, str(os.getpid()))
    finally:
        os.close(fd)
    fd, holder = h.take_head_lock(lock)
    assert not holder
    os.close(fd)
