"""Stopping containers agent chats leave running (#4884): who owns one, and when it stops."""

from __future__ import annotations

import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from chat_rows import give_chats, register, save

from agentdeck import containers
from agentdeck.chat_state import Word
from agentdeck.containers import ChatFacts, Container, Owner
from agentdeck.web import container_sweep
from agentdeck.web.container_sweep import ContainerSweep
from agentdeck.work_facts import FINISH_SLACK

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
DECK = "deck00000001"
# Resolved, as the code resolves it: /srv is a link on some hosts.
WT = os.path.join(os.path.realpath("/srv"), "repo", ".worktrees", "issue-7")


def _doing(session):
    word = Word.WORKING if session.thinking else Word.RESTING
    return SimpleNamespace(word=word, confirmed=True)


def _box(name="proto", *, days=3, annotations=None, labels=None, mounts=(), running=True):
    return Container(
        "c" * 64,
        name,
        running,
        NOW - timedelta(days=days),
        annotations=annotations or {},
        labels=labels or {},
        mounts=tuple(mounts),
    )


def _tagged(owner="o1", deck=DECK, **kw):
    return _box(
        annotations={containers.DECK_ANNOTATION: deck, containers.OWNER_ANNOTATION: owner}, **kw
    )


def _attribute(container, *, by_owner=None, by_worktree=None, keep=()):
    return containers.attribute(
        container,
        deck=DECK,
        sessions_by_owner=by_owner or {},
        sessions_by_worktree=by_worktree or {},
        keep=keep,
    )


# --- tagging ---------------------------------------------------------------------------------


def test_the_tag_is_the_same_on_every_spawn_and_never_overrides_one_already_set(tmp_path):
    first, second = {}, {}
    containers.tag_env(first, tmp_path, DECK, "token-1")
    containers.tag_env(second, tmp_path, DECK, "token-1")
    # A spare booted for this record must keep matching its env (``_take_spare``).
    assert first == second
    path = first[containers.OVERRIDE_ENV]
    text = open(path).read()
    assert f"{containers.DECK_ANNOTATION}={DECK}" in text
    assert containers.owner_id("token-1") in text and "token-1" not in text
    mine = {containers.OVERRIDE_ENV: "/elsewhere.conf"}
    containers.tag_env(mine, tmp_path, DECK, "token-1")
    assert mine == {containers.OVERRIDE_ENV: "/elsewhere.conf"}
    untagged = {}
    containers.tag_env(untagged, tmp_path, DECK, None)
    containers.tag_env(untagged, None, DECK, "token-1")
    assert untagged == {}


def test_an_unwritable_tag_folder_leaves_the_worker_untagged(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    env = {}
    containers.tag_env(env, blocker / "sub", DECK, "token-1")
    assert env == {}


def test_each_deck_folder_is_its_own_deck(tmp_path):
    assert containers.deck_id(tmp_path / "a") != containers.deck_id(tmp_path / "b")
    assert containers.deck_id(tmp_path / "a") == containers.deck_id(str(tmp_path / "a"))


# --- reading podman --------------------------------------------------------------------------


def test_inspect_rows_are_read_and_odd_rows_skipped(tmp_path):
    rows = [
        {
            "Id": "d" * 64,
            "Name": "/web-1",
            "State": {"Running": True, "StartedAt": "2026-11-28T10:00:00.123456789+02:00"},
            "Config": {
                "Annotations": {containers.OWNER_ANNOTATION: "o1"},
                "Labels": {containers.COMPOSE_DIR_LABEL: WT},
            },
            "Mounts": [{"Source": "/srv/x"}, {"Type": "volume"}],
        },
        {"Id": "e" * 64, "State": {"StartedAt": "0001-01-01T00:00:00Z"}},
        {"Name": "no id"},
        "junk",
    ]
    first, second = containers.parse_inspect(rows)
    assert first.name == "web-1" and first.running
    assert first.started_at == datetime(2026, 11, 28, 8, 0, 0, 123456, tzinfo=UTC)
    assert first.hint == WT and first.mounts == ("/srv/x",)
    assert second.started_at is None and not second.running
    assert containers.parse_inspect({"not": "a list"}) == []


USER = "/user.slice/user-1000.slice/user@1000.service"


@pytest.mark.parametrize(
    ("group", "service"),
    [
        (f"{USER}/app.slice/trial-copy.service", "trial-copy.service"),
        (
            f"{USER}/app.slice/app-robot\\x2db.slice/robot-b@1.service",
            "robot-b@1.service",
        ),
        ("/system.slice/shop.service/supervisor", "shop.service"),
        (f"{USER}/app.slice/agentdeck-worker-alt-chat-a05e-r1-24.scope", ""),
        (f"{USER}/app.slice/run-p2266001-i19034713.scope", ""),
        (f"{USER}/user.slice/libpod-conmon-1efa.scope", ""),
        (f"{USER}/app.slice/podman.service", ""),
        (f"{USER}/app.slice/run-p12-i34.service", ""),
        (f"{USER}/app.slice/agentdeck-codex.service", ""),
        (f"{USER}/app.slice/agentdeck.service", ""),
    ],
)
async def test_inspect_names_the_service_whose_group_holds_the_monitor(
    monkeypatch, tmp_path, group, service
):
    """#6463: real cgroup paths of this host. Podman's own group for the container
    (``CgroupPath``) looks the same whoever started it."""
    (tmp_path / "77").mkdir()
    (tmp_path / "77" / "cgroup").write_text(f"0::{group}\n")
    row = {"Id": "a" * 64, "Pod": "p1", "State": {"Running": True, "ConmonPid": 77}}
    read = containers.running_service

    async def podman(*args, timeout):
        return 0, json.dumps([row])

    monkeypatch.setattr(containers, "_podman", podman)
    monkeypatch.setattr(containers, "running_service", lambda pid: read(pid, tmp_path))
    (box,) = await containers.inspect(["a" * 64])
    assert (box.service, box.pod) == (service, "p1")
    # The monitor gone, or not named: unread, never "no service".
    for state in ({"Running": True, "ConmonPid": 78}, {"Running": True}):
        row["State"] = state
        assert (await containers.inspect(["a" * 64]))[0].service is None


def test_memory_counts_swap_too(tmp_path):
    cg = tmp_path / "machine.slice" / "libpod-x.scope"
    cg.mkdir(parents=True)
    (cg / "memory.current").write_text("100\n")
    (cg / "memory.swap.current").write_text("50\n")
    assert containers.cgroup_memory("/machine.slice/libpod-x.scope", tmp_path) == 150
    (cg / "memory.swap.current").unlink()
    assert containers.cgroup_memory("/machine.slice/libpod-x.scope", tmp_path) == 100
    assert containers.cgroup_memory("/gone", tmp_path) is None
    assert containers.cgroup_memory("", tmp_path) is None


# --- who owns it -----------------------------------------------------------------------------


def test_owner_signals_in_order_and_the_keep_list_beats_them_all(tmp_path):
    by_owner = {"o1": "acct:s1"}
    by_worktree = {WT: ["acct:s2"]}
    tagged = _tagged(labels={containers.COMPOSE_DIR_LABEL: WT})
    assert _attribute(tagged, by_owner=by_owner, by_worktree=by_worktree) == Owner(
        containers.TAGGED, ("acct:s1",)
    )
    # The keep list wins, even over a tag naming a chat this deck holds.
    assert _attribute(tagged, by_owner=by_owner, keep=["proto*"]).kind == containers.KEPT
    stack = _box(labels={containers.COMPOSE_PROJECT_LABEL: "longrun"})
    assert _attribute(stack, keep=["longrun"]).kind == containers.KEPT
    # Another deck's container is left alone, never listed.
    assert _attribute(_tagged(deck="other"), by_owner=by_owner).kind == containers.FOREIGN
    compose = _box(labels={containers.COMPOSE_DIR_LABEL: WT + "/app"})
    assert _attribute(compose, by_worktree=by_worktree) == Owner(
        containers.COMPOSE, ("acct:s2",), WT
    )
    mounted = _box(mounts=["/tmp/x", WT + "/data"])
    assert _attribute(mounted, by_worktree=by_worktree).kind == containers.MOUNT


def test_a_tag_is_never_overridden_by_a_folder_and_every_mount_is_read():
    by_worktree = {WT: ["acct:s2"]}
    ghost = _tagged(owner="ghost", mounts=[WT])
    assert _attribute(ghost, by_owner={"o1": "acct:s1"}, by_worktree=by_worktree).kind == (
        containers.UNOWNED
    )
    other = os.path.join(os.path.dirname(WT), "other")
    second = _box(mounts=[other, WT + "/data"])
    assert _attribute(second, by_worktree=by_worktree) == Owner(containers.MOUNT, ("acct:s2",), WT)


async def test_a_container_gone_between_ps_and_inspect_skips_only_it(monkeypatch):
    rows = {
        "a" * 64: {"Id": "a" * 64, "Name": "live", "State": {"Running": True}},
    }

    async def podman(*args, timeout):
        if args[0] == "ps":
            return 0, f"{'a' * 64}\n{'b' * 64}\n"
        ids = args[3:]
        if any(i not in rows for i in ids):
            return 125, "Error: no such container"
        return 0, json.dumps([rows[i] for i in ids])

    monkeypatch.setattr(containers, "_podman", podman)
    assert [c.name for c in await containers.list_running()] == ["live"]


def test_the_short_hint_fits_a_phone():
    assert _box(mounts=["/srv/old/.worktrees/issue-12/app"]).hint_short == "issue-12/app"
    assert _box().hint_short == ""


def test_an_owner_the_deck_cannot_name_is_unowned_never_guessed():
    # A tag whose chat this deck let go, and a worktree no chat of this deck works in.
    assert _attribute(_tagged(owner="gone"), by_owner={"o1": "acct:s1"}).kind == "unowned"
    lonely = _box(mounts=[WT])
    owner = _attribute(
        lonely, by_worktree={os.path.join(os.path.dirname(WT), "other"): ["acct:s9"]}
    )
    assert owner.kind == containers.UNOWNED and WT in owner.detail
    assert _attribute(_box(mounts=["/srv/data"])).kind == containers.UNOWNED


def test_worktree_root_is_the_named_folder():
    assert containers.worktree_root(WT + "/a/b") == WT
    assert containers.worktree_root(WT) == WT
    assert containers.worktree_root(os.path.dirname(WT)) is None
    assert containers.worktree_root(os.path.dirname(os.path.dirname(WT))) is None


# --- whether to stop it ----------------------------------------------------------------------


def _decide(container, owner, chats, done=None, *, min_age_s=3600, closed=None, waiting=False):
    return containers.decide(
        container,
        owner,
        now=NOW,
        chat=chats.get,
        work_done=lambda work_id: (done or {}).get(work_id),
        work_closed=lambda work_id: (closed or {}).get(work_id),
        idle_after_s=24 * 3600,
        closed_quiet_s=3600,
        min_age_s=min_age_s,
        waiting=waiting,
    )


IDLE = NOW - timedelta(days=2)
OWNED = Owner(containers.TAGGED, ("k1",))
TWO = Owner(containers.MOUNT, ("k1", "k2"), WT)


def test_a_finished_work_stops_its_container_and_an_unfinished_second_work_keeps_it():
    recent = NOW - timedelta(minutes=5)
    one = {"k1": ChatFacts(False, recent, ("w1",))}
    assert _decide(_box(), OWNED, one, {"w1": True}).stop == containers.STOP_FINISHED
    # Pass note 1: a chat in two Works keeps it until both are finished.
    both = {"k1": ChatFacts(False, recent, ("w1", "w2"))}
    assert _decide(_box(), OWNED, both, {"w1": True, "w2": False}).stop == ""
    # …and an unread Work (None) is not finished either.
    assert _decide(_box(), OWNED, both, {"w1": True}).stop == ""
    # Two owning chats: the other one's Work counts too.
    pair = {"k1": ChatFacts(False, recent, ("w1",)), "k2": ChatFacts(False, recent, ("w2",))}
    assert _decide(_box(), TWO, pair, {"w1": True, "w2": False}).stop == ""
    assert _decide(_box(), TWO, pair, {"w1": True, "w2": True}).stop == containers.STOP_FINISHED


def test_an_ambiguous_or_workless_chat_never_stops_by_the_finish_rule():
    recent = NOW - timedelta(minutes=5)
    unclear = {"k1": ChatFacts(False, recent, ("w1",), works_known=False)}
    assert _decide(_box(), OWNED, unclear, {"w1": True}).stop == ""
    pair = {"k1": ChatFacts(False, recent, ("w1",)), "k2": ChatFacts(False, recent, ())}
    assert _decide(_box(), TWO, pair, {"w1": True}).stop == ""


def test_a_closed_work_without_the_press_stops_its_container_after_a_quiet_hour():
    """#6385: 84% of closed Works never get a Finish press."""
    hour = NOW - timedelta(hours=1)
    quiet = {"k1": ChatFacts(False, hour, ("w1", "w2"))}
    both = {"w1": True, "w2": True}
    assert _decide(_box(), OWNED, quiet, closed=both).stop == containers.STOP_CLOSED
    # One Work open or unread, or the chat waiting on a wake-on, keeps it.
    assert _decide(_box(), OWNED, quiet, closed={"w1": True, "w2": False}).stop == ""
    assert _decide(_box(), OWNED, quiet, closed={"w1": True}).stop == ""
    assert _decide(_box(), OWNED, quiet, closed=both, waiting=True).stop == ""
    # Active within the hour, working, activity unknown, or Works unclear: kept.
    for facts in (
        ChatFacts(False, hour + timedelta(seconds=1), ("w1",)),
        ChatFacts(True, hour, ("w1",)),
        ChatFacts(False, None, ("w1",)),
        ChatFacts(False, hour, ("w1",), works_known=False),
        ChatFacts(False, hour, ()),
    ):
        assert _decide(_box(), OWNED, {"k1": facts}, closed=both).stop == "", facts
    # Every owning chat must be quiet, and one the deck cannot read keeps it.
    pair = {"k1": quiet["k1"], "k2": ChatFacts(False, NOW, ("w1",))}
    assert _decide(_box(), TWO, pair, closed=both).stop == ""
    assert _decide(_box(), TWO, quiet, closed=both).stop == ""
    assert _decide(_box(days=0), OWNED, quiet, closed=both).why == "started recently"
    # The older rules still win, waiting or not.
    assert _decide(_box(), OWNED, quiet, both, waiting=True).stop == containers.STOP_FINISHED
    idle = {"k1": ChatFacts(False, IDLE, ("w1",))}
    assert _decide(_box(), OWNED, idle, waiting=True).stop == containers.STOP_IDLE


def test_idle_chats_stop_it_and_a_working_unknown_or_young_one_never_does():
    idle = {"k1": ChatFacts(False, IDLE)}
    assert _decide(_box(), OWNED, idle).stop == containers.STOP_IDLE
    pair = {"k1": ChatFacts(False, IDLE), "k2": ChatFacts(False, NOW - timedelta(hours=1))}
    assert _decide(_box(), TWO, pair).stop == ""
    unknown_time = {"k1": ChatFacts(False, None)}
    assert _decide(_box(), OWNED, unknown_time).stop == ""
    assert _decide(_box(), OWNED, {"k1": ChatFacts(True, IDLE)}).why == "an owning chat is working"
    assert _decide(_box(), OWNED, {}).why == "an owning chat's state is unknown"
    assert _decide(_box(days=0), OWNED, idle).why == "started recently"
    for kind in (containers.UNOWNED, containers.KEPT, containers.FOREIGN):
        assert _decide(_box(), Owner(kind, ("k1",)), idle).stop == ""


def test_what_a_service_runs_is_left_by_every_rule_and_so_is_an_unread_one():
    """#6463: the owner's test copies, made by a chat, run by an enabled service."""
    idle = {"k1": ChatFacts(False, IDLE, ("w1",))}
    for done, closed in (({"w1": True}, None), (None, {"w1": True}), (None, None)):
        assert _decide(_box(), OWNED, idle, done, closed=closed).stop
        ran = _decide(replace(_box(), service="trial-copy.service"), OWNED, idle, done)
        assert (ran.stop, ran.why) == ("", "trial-copy.service runs it")
        assert not _decide(replace(_box(), service=None), OWNED, idle, done, closed=closed).stop


def test_a_pod_stops_whole_or_not_at_all():
    idle = {"k1": ChatFacts(False, IDLE), "k2": ChatFacts(True, NOW)}

    def stops(*members):
        verdicts = [
            _decide(replace(_box(name, **kw), pod=pod), owner, idle)
            for name, pod, owner, kw in members
        ]
        return [v.container.name for v in containers.whole_pods(verdicts) if v.stop]

    db, web = ("db", "p1", OWNED, {}), ("web", "p1", OWNED, {})
    others = (("a", "", OWNED, {}), ("b", "", Owner(containers.UNOWNED), {}))
    assert stops(db, web, *others) == ["db", "web", "a"]
    # Another chat's busy part, one nobody owns, one kept by name, or a young one.
    for held in (
        ("web", "p1", Owner(containers.TAGGED, ("k2",)), {}),
        ("web", "p1", Owner(containers.UNOWNED), {}),
        ("web", "p1", Owner(containers.KEPT), {}),
        ("web", "p1", OWNED, {"days": 0}),
    ):
        assert stops(db, held, *others) == ["a"]
        assert stops(held, db, ("c", "p2", OWNED, {})) == ["c"]


# --- the runtime's check under the delivery lock ---------------------------------------------


def test_busy_reason_reads_every_live_field():
    now = time.time()
    quiet = {"last_activity_at": now - 90000, "last_delivery_at": 0, "last_result_at": None}
    assert containers.busy_reason([quiet], idle_after_s=86400, now=now) == ""
    assert containers.busy_reason([quiet], idle_after_s=None, now=now) == ""
    for field, value in (
        ("effective_activity", "thinking"),
        ("turn_active", True),
        ("pending_interaction", {"kind": "question"}),
        ("open_questions", [{"id": "q"}]),
        ("pending_context_delivery_id", "d1"),
        ("turn_open_at", now - 5),
    ):
        assert containers.busy_reason([{**quiet, field: value}], idle_after_s=None, now=now)
    fresh = {**quiet, "last_result_at": now - 60}
    assert containers.busy_reason([fresh], idle_after_s=86400, now=now)
    # A finish stop does not ask about idleness.
    assert containers.busy_reason([fresh], idle_after_s=None, now=now) == ""


class _Host:
    def __init__(self, label, rows, broken=False):
        self.account = SimpleNamespace(key=label)
        self._rows, self._broken = rows, broken

    def snapshot(self):
        if self._broken:
            raise OSError("down")
        return {"workers": {str(i): row for i, row in enumerate(self._rows)}}


async def _runtime_stop(
    monkeypatch, tmp_path, hosts, *, seen, keys=("acct:s1",), expect="o1", actor="sweep"
):
    stops = []

    async def inspect(ids):
        return seen

    async def stop(container_id):
        stops.append(container_id)
        return True, ""

    monkeypatch.setattr(containers, "inspect", inspect)
    monkeypatch.setattr(containers, "stop", stop)
    answer = await containers.runtime_stop(
        hosts,
        container_id="c" * 64,
        session_keys=list(keys),
        expect_owner=expect,
        idle_after_s=None,
        reason=containers.STOP_FINISHED,
        actor=actor,
        log_path=tmp_path / "stopped.jsonl",
    )
    return answer, stops


async def test_the_runtime_checks_again_before_it_stops(monkeypatch, tmp_path):
    box = _tagged()
    busy = {("claude", "a"): _Host("acct", [{"session_id": "s1", "turn_active": True}])}
    answer, stops = await _runtime_stop(monkeypatch, tmp_path, busy, seen=[box])
    assert answer == {"stopped": False, "reason": "a turn is running"} and stops == []
    # A busy row for some other chat is not this one's.
    other = {("claude", "a"): _Host("acct", [{"session_id": "s9", "turn_active": True}])}
    answer, stops = await _runtime_stop(monkeypatch, tmp_path, other, seen=[box])
    assert answer == {"stopped": True, "name": "proto"} and stops == ["c" * 64]
    entry = json.loads((tmp_path / "stopped.jsonl").read_text())
    assert entry["reason"] == containers.STOP_FINISHED and entry["chats"] == ["acct:s1"]
    broken = {("claude", "a"): _Host("acct", [], broken=True)}
    answer, stops = await _runtime_stop(monkeypatch, tmp_path, broken, seen=[box])
    assert not answer["stopped"] and stops == []
    # The container changed, or is gone: not the one the request named.
    answer, stops = await _runtime_stop(monkeypatch, tmp_path, {}, seen=[_tagged(owner="o2")])
    assert answer["reason"] == "it is not the container the request named" and stops == []
    answer, stops = await _runtime_stop(monkeypatch, tmp_path, {}, seen=[])
    assert answer["reason"] == "it is not running" and stops == []
    # A service took it over since the web looked, or that cannot be read (#6463).
    for service, why in (("x.service", "x.service runs it"), (None, "what runs it could not be")):
        ran = replace(box, service=service)
        answer, stops = await _runtime_stop(monkeypatch, tmp_path, {}, seen=[ran])
        assert answer["reason"].startswith(why) and stops == []
    # A person's own press still stops it.
    answer, stops = await _runtime_stop(monkeypatch, tmp_path, {}, seen=[ran], actor="person")
    assert answer["stopped"] and stops == ["c" * 64]


async def test_the_runtime_route_stops_under_the_delivery_lock(monkeypatch):
    from agentdeck import runtime

    order = []

    class Deliveries:
        def hosts(self):
            return {}

        async def serialized(self, send):
            order.append("lock")
            return await send()

    async def fake_stop(hosts, **kw):
        order.append(("stop", kw["container_id"], kw["actor"]))
        return {"stopped": True, "name": "x"}

    monkeypatch.setattr(containers, "runtime_stop", fake_stop)
    route = runtime.container_stop_route(Deliveries(), enabled=True)
    body = runtime.ContainerStopRequest(
        container_id="c" * 64, session_keys=[], expect_owner="", reason="r", actor="person"
    )
    assert await route(body) == {"stopped": True, "name": "x"}
    assert order == ["lock", ("stop", "c" * 64, "person")]
    order.clear()
    # A canary or staging runtime (its config leaves containers off) stops nothing.
    off = runtime.container_stop_route(Deliveries(), enabled=False)
    assert (await off(body))["reason"] == "container stops are off on this deck"
    assert order == []
    with pytest.raises(ValueError):
        runtime.ContainerStopRequest(container_id="nothex!", reason="r", actor="sweep")


# --- the web's sweep -------------------------------------------------------------------------


def _session(key, *, cwd=WT, last=IDLE, thinking=False):
    return SimpleNamespace(
        key=key,
        cwd=cwd,
        thinking=thinking,
        background_turn=False,
        lifecycle_active=False,
        revival_due=False,
        last_activity=last,
    )


class _Projection:
    def __init__(self, by_chat, ambiguous=()):
        self._by_chat = by_chat
        self.ambiguous = tuple(SimpleNamespace(chat_id=c) for c in ambiguous)

    def works_for_chat(self, chat_id):
        return tuple(SimpleNamespace(work_id=w) for w in self._by_chat.get(chat_id, ()))


def _sweep(
    tmp_path,
    sessions,
    projection,
    *,
    tokens=None,
    db_tokens=None,
    chat_of=None,
    cwds=None,
    enabled=True,
):
    chat_of = chat_of or {}
    state = SimpleNamespace(
        all_sessions=lambda: sessions,
        session_tokens=tokens or {},
        chats=SimpleNamespace(
            tokens=lambda: dict(db_tokens or {}), folders=lambda: dict(cwds or {})
        ),
        session_sent_at={},
        chat_snapshot=lambda: "chats",
        work_link_rows=lambda: ("links",),
        chat_identity_key=lambda key, chats=None: "chat:" + chat_of.get(key, key),
        work_projection=lambda chats=None, links=None, extra_legs=(): projection,
        container_report=None,
    )
    app = SimpleNamespace(
        state=SimpleNamespace(app_state=state, chat_door=SimpleNamespace(of=_doing))
    )
    sweep = ContainerSweep(app, container_sweep.ContainersConfig(enabled=enabled), tmp_path)
    sweep.deck = DECK
    return sweep, state


W1 = "github_issue:o/r#1"
W2 = "github_issue:o/r#2"


async def test_sweep_reads_verifications_without_requesting_release_proof(tmp_path, monkeypatch):
    from agentdeck.web import work_view

    sweep, _ = _sweep(tmp_path, [], _Projection({}))
    inputs = await sweep._inputs()
    monkeypatch.setattr(work_view, "_cached_issues", lambda *args, **kwargs: {})
    monkeypatch.setattr(work_view, "signoff_inputs", lambda app: (NOW, {}))

    def queue(request):
        assert request.url.path == "/jobs" and not request.url.params
        job = {"work_id": W1, "purpose": "verification", "state": "running"}
        return httpx.Response(200, json={"jobs": [job], "heavy_slots": []})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(queue), base_url="http://rt"
    ) as client:
        sweep._app.state.runtime_http = client
        await sweep._finish_facts(inputs, [W1, W2])
    assert inputs.verifying == frozenset({W1})


async def test_folders_are_looked_up_once_each_and_never_on_the_event_loop(tmp_path, monkeypatch):
    """#6340: one lookup per chat ever seen held every page for 850 ms."""
    import threading

    looked = []
    real = containers.worktree_root

    def lookup(path):
        looked.append((path, threading.get_ident()))
        return real(path)

    monkeypatch.setattr(containers, "worktree_root", lookup)
    cwds = {"a:1": WT, "a:2": WT, "a:3": WT + "/src", "a:4": os.path.dirname(WT)}
    sweep, _ = _sweep(tmp_path, [], _Projection({}), tokens={"token": "a:1"}, cwds=cwds)
    inputs = await sweep._inputs()
    assert inputs.sessions_by_worktree == {WT: ["a:1", "a:2", "a:3"]}
    assert inputs.sessions_by_owner == {containers.owner_id("token"): "a:1"}
    assert sorted(path for path, _ in looked) == sorted(set(cwds.values()))
    assert threading.get_ident() not in {ident for _, ident in looked}


async def test_work_done_needs_the_issue_closed_now_and_a_finish_for_that_close(tmp_path):
    sweep, _ = _sweep(tmp_path, [], _Projection({}))
    inputs = await sweep._inputs()
    sweep._project(inputs, [])
    assert sweep._work_done(inputs, W1) is None  # nothing read: never finished
    assert sweep._work_closed(inputs, W1) is None
    closed = NOW - timedelta(days=1)
    cutoff = NOW - timedelta(days=30)
    inputs.issues = {
        W1: {"state": "closed", "closedAt": closed.isoformat()},
        W2: {"state": "open", "closedAt": closed.isoformat()},
    }
    inputs.signoffs = (cutoff, {W1: (closed, closed + FINISH_SLACK / 2)})
    # The runtime's job queue unread: a verification may be running, so not finished.
    assert sweep._work_done(inputs, W1) is None
    assert sweep._work_closed(inputs, W1) is None
    inputs.verifying = frozenset()
    assert sweep._work_done(inputs, W1) is True
    # Pass note 2: reopened since its Finish, so its stored finish is not current.
    assert sweep._work_done(inputs, W2) is False
    assert sweep._work_closed(inputs, W2) is False
    # Closed again later: the old Finish was for the earlier close.
    inputs.issues[W1] = {"state": "closed", "closedAt": (closed + timedelta(hours=5)).isoformat()}
    assert sweep._work_done(inputs, W1) is False
    assert sweep._work_closed(inputs, W1) is True  # closed all the same (#6385)
    inputs.issues[W1] = {"state": "closed", "closedAt": closed.isoformat()}
    inputs.verifying = frozenset({W1})
    assert sweep._work_done(inputs, W1) is False
    assert sweep._work_closed(inputs, W1) is False


async def test_chat_facts_use_every_membership_every_leg_and_flag_ambiguous_ones(tmp_path):
    sessions = [_session("acct:s1"), _session("acct:s2"), _session("acct:s1b", cwd=None)]
    projection = _Projection({"chat:acct:s1": (W1, W2), "chat:acct:s2": (W1,)}, ["chat:acct:s2"])
    sweep, state = _sweep(
        tmp_path,
        sessions,
        projection,
        tokens={"tok": "acct:s1", "x": "gone"},
        db_tokens={"late": "acct:s2"},  # bound after the web started: only in the database
        chat_of={"acct:s1b": "acct:s1"},  # s1's chat rolled over onto a new leg
    )
    inputs = await sweep._inputs()
    sweep._project(inputs, [])
    assert inputs.sessions_by_owner == {
        containers.owner_id("tok"): "acct:s1",
        containers.owner_id("x"): "gone",
        containers.owner_id("late"): "acct:s2",
    }
    assert inputs.sessions_by_worktree == {WT: ["acct:s1", "acct:s2"]}
    first = sweep._chat(inputs, "acct:s1")
    assert first.work_ids == (W1, W2) and first.works_known and first.last_activity == IDLE
    assert not sweep._chat(inputs, "acct:s2").works_known
    # No scan holds it: no Work, activity unknown, so neither rule can stop its containers.
    assert sweep._chat(inputs, "acct:gone") == ChatFacts(False, None, (), True)
    # The owner widens to every loaded leg of the chat, so a busy new leg keeps it.
    owner = sweep._legs(inputs, Owner(containers.TAGGED, ("acct:s1",)))
    assert owner.session_keys == ("acct:s1", "acct:s1b")
    # A message sent after the transcript's last line counts as activity.
    state.session_sent_at["acct:s1"] = NOW
    assert sweep._chat(inputs, "acct:s1").last_activity == NOW
    # Its Works' verification queued, or the queue unread: working.
    inputs.verifying = None
    assert sweep._chat(inputs, "acct:s1").working
    inputs.verifying = frozenset({W2})
    assert sweep._chat(inputs, "acct:s1").working
    inputs.verifying = frozenset()
    assert not sweep._chat(inputs, "acct:s1").working


async def test_a_chat_no_scan_holds_still_owns_its_containers(tmp_path):
    projection = _Projection({"chat:acct:old": (W1,)})
    sweep, _ = _sweep(
        tmp_path, [], projection, tokens={"tok": "acct:old"}, cwds={"acct:old": WT + "/src"}
    )
    inputs = await sweep._inputs()
    sweep._project(inputs, [])
    inputs.verifying = frozenset()
    owner = sweep._attribute(inputs, _tagged(owner=containers.owner_id("tok")))
    assert owner == Owner(containers.TAGGED, ("acct:old",))
    # Its saved folder still names it as the owner of what it mounted there.
    assert sweep._attribute(inputs, _box(mounts=[WT])) == Owner(containers.MOUNT, ("acct:old",), WT)
    facts = sweep._chat(inputs, "acct:old")
    assert facts == ChatFacts(False, None, (W1,), True)
    # Only the finish rule can stop it: its last activity is not known here.
    assert _decide(_tagged(), owner, {"acct:old": facts}, {W1: True}).stop == "work_finished"
    assert _decide(_tagged(), owner, {"acct:old": facts}, {W1: False}).stop == ""


async def test_an_unreadable_runtime_answer_is_a_refusal(tmp_path):
    sweep, _ = _sweep(tmp_path, [], _Projection({}))

    class Client:
        async def post(self, path, json, timeout):
            return SimpleNamespace(
                status_code=200, json=lambda: (_ for _ in ()).throw(ValueError())
            )

    sweep._app.state.runtime_http = Client()
    assert await sweep._runtime({}) == {
        "stopped": False,
        "reason": "the runtime's answer was unreadable",
    }


async def test_a_stop_press_reads_the_container_again(monkeypatch, tmp_path):
    sweep, state = _sweep(
        tmp_path, [_session("acct:s1")], _Projection({}), db_tokens={"tok": "acct:gone"}
    )
    asked = []

    async def runtime(body):
        asked.append(body)
        return {"stopped": True, "name": "loose"}

    sweep._runtime = runtime
    seen = []

    async def inspect(ids):
        return seen

    monkeypatch.setattr(containers, "inspect", inspect)
    monkeypatch.setattr(sweep, "_now", lambda: NOW)
    assert (await sweep.stop_unowned("c" * 64))["reason"] == "it is not running"
    seen[:] = [_box(mounts=[WT])]  # a chat of this deck works there now
    reason = (await sweep.stop_unowned("c" * 64))["reason"]
    assert reason == "a chat the deck shows owns it (mount)"
    seen[:] = [_box(mounts=["/srv/x"], days=0)]
    assert "long enough" in (await sweep.stop_unowned("c" * 64))["reason"]
    loose = _box(name="loose", mounts=["/srv/x"])
    seen[:] = [loose]
    state.container_report = container_sweep.Report(NOW, (), (loose,))
    assert (await sweep.stop_unowned("c" * 64)) == {"stopped": True, "name": "loose"}
    assert asked[0]["actor"] == "person" and asked[0]["session_keys"] == []
    # Tagged for a chat no scan holds: listed, and the runtime still checks that worker.
    tagged = _tagged(owner=containers.owner_id("tok"), mounts=["/srv/x"])
    seen[:] = [tagged]
    await sweep.stop_unowned("c" * 64)
    assert asked[-1]["session_keys"] == ["acct:gone"]
    assert state.container_report.unowned == ()


async def test_off_by_default_so_a_canary_or_staging_deck_neither_sweeps_nor_stops(
    monkeypatch, tmp_path
):
    assert not container_sweep.ContainersConfig().enabled
    sweep, _ = _sweep(tmp_path, [], _Projection({}), enabled=False)

    async def never(*args, **kwargs):
        raise AssertionError("podman or the runtime was asked")

    monkeypatch.setattr(containers, "inspect", never)
    sweep._runtime = never
    sweep.start()
    assert sweep._task is None
    answer = await sweep.stop_unowned("c" * 64)
    assert answer == {"stopped": False, "reason": "container stops are off on this deck"}


async def test_a_restart_or_a_let_go_keeps_owners_and_lists_an_open_works_containers(
    monkeypatch, tmp_path
):
    """Review of c540a37 and its design note: a chat no scan holds (let go because its Work
    finished, past the newest chats a scan reads, or not read since a restart) keeps its
    containers. A finished Work's are stopped; an open Work's are listed for a person,
    never guessed idle, and a press there passes the chat to the runtime's check.

    Review of 03572351f and its design: a second chat in the same worktree that a scan
    holds lists the container only while it is idle past a day and not working, and no
    owning chat's Work may be verifying (an unread job queue counts as verifying)."""
    from agentdeck.chats import Seen
    from agentdeck.db import Db
    from agentdeck.live_window import LiveWindow
    from agentdeck.models import IssueRef, Session, SessionStatus
    from agentdeck.state import AppState

    db = Db(tmp_path / "deck.db")
    done, open_, newer, side = "codex:a:done", "codex:a:open", "codex:a:newer", "codex:a:side"
    root = os.path.realpath(tmp_path)
    folders = {done: f"{root}/.worktrees/issue-1", open_: f"{root}/.worktrees/issue-2"}
    give_chats(db, (done, open_, newer, side))
    register(db, done, issues=[IssueRef("o/r", 1)])
    register(db, open_, issues=[IssueRef("o/r", 2)])
    register(db, side, issues=[IssueRef("o/r", 2)])
    db.record_session_token("tok-done", done)
    db.record_session_token("tok-open", open_)
    closed = NOW - timedelta(days=1)

    def leg(key, cwd=None, **fields):
        return Session(
            key=key,
            account_key="codex:a",
            session_id=key[8:],
            status=SessionStatus.IDLE,
            cwd=cwd,
            **fields,
        )

    for key, folder in [*folders.items(), (side, folders[open_])]:
        seen = Seen(key, "codex:a", None, folder, None)
        save(db, lambda chats, seen=seen: chats.saw([seen]))

    def box(n, key=None, mount=None):
        notes = {containers.DECK_ANNOTATION: DECK}
        if key:
            notes[containers.OWNER_ANNOTATION] = containers.owner_id(f"tok-{key[8:]}")
        return Container(
            str(n) * 64,
            f"box{n}",
            True,
            NOW - timedelta(days=3),
            annotations=notes,
            mounts=(mount,) if mount else (),
        )

    boxes = [box(1, done), box(2, mount=folders[done]), box(3, open_), box(4, mount=folders[open_])]
    running = list(boxes)

    async def list_running():
        return list(running)

    async def inspect(ids):
        return [c for c in running if c.id in ids]

    monkeypatch.setattr(containers, "list_running", list_running)
    monkeypatch.setattr(containers, "inspect", inspect)
    asked = []
    queue = [frozenset()]  # the Works verifying; None: the runtime's queue unread

    def deck(state):
        app = SimpleNamespace(
            state=SimpleNamespace(
                app_state=state,
                chat_door=SimpleNamespace(of=_doing),
                collector=SimpleNamespace(initial_scans_finished=lambda: True),
            )
        )
        sweep = ContainerSweep(app, container_sweep.ContainersConfig(enabled=True), tmp_path)
        sweep.deck = DECK
        monkeypatch.setattr(sweep, "_now", lambda: NOW)

        async def finish_facts(inputs, work_ids):
            assert set(work_ids) <= {W1, W2}
            inputs.issues = {W1: {"state": "closed", "closedAt": closed.isoformat()}}
            inputs.signoffs = (NOW - timedelta(days=30), {W1: (closed, closed)})
            inputs.verifying = queue[0]

        async def runtime(body):
            asked.append((body["container_id"][0], body["actor"], body["session_keys"]))
            running[:] = [c for c in running if c.id != body["container_id"]]
            return {"stopped": True}

        sweep._finish_facts, sweep._runtime = finish_facts, runtime
        return sweep

    # A scan lets go of the finished Work's chat; the open Work's chat is past the newest
    # chats it read, so only a newer chat is held.
    state = AppState(db=db)
    state.live_window = LiveWindow(7)
    state.live_window.set_works(pinned=(), finished={done})
    held = leg(newer)
    state.replace_account_sessions("codex:a", [leg(done), held])
    assert set(state.sessions) == {newer}
    report = await deck(state).sweep()
    assert sorted(report.stopped) == ["box1", "box2"]
    assert [c.name for c in report.unowned] == ["box3", "box4"]
    assert {v.owner.session_keys for v in report.verdicts} == {(open_,), (open_, side)}

    # A restart: a fresh state from the same database, the old chats not scanned yet.
    running[:] = list(boxes)
    asked.clear()
    restarted = AppState(db=db)
    quiet = leg(side, folders[open_], last_activity=NOW - timedelta(days=2))
    restarted.replace_account_sessions("codex:a", [held, quiet])
    sweep = deck(restarted)
    report = await sweep.sweep()
    assert sorted(report.stopped) == ["box1", "box2"]
    # box4's owners are mixed: the open chat unheld, the side chat held and idle 2 days.
    assert [c.name for c in report.unowned] == ["box3", "box4"]
    # The held side chat working again: box4 is kept and a stale press refused.
    restarted.replace_account_sessions("codex:a", [held, replace(quiet, thinking=True)])
    assert [c.name for c in (await sweep.sweep()).unowned] == ["box3"]
    assert "working" in (await sweep.stop_unowned("4" * 64))["reason"]
    # Active within the day: kept too.
    restarted.replace_account_sessions("codex:a", [held, replace(quiet, last_activity=NOW)])
    assert [c.name for c in (await sweep.sweep()).unowned] == ["box3"]
    assert "active lately" in (await sweep.stop_unowned("4" * 64))["reason"]
    restarted.replace_account_sessions("codex:a", [held, quiet])
    # The open Work verifying, or the queue unread: nothing it owns is listed or stopped.
    for verifying in (frozenset({W2}), None):
        queue[0] = verifying
        assert (await sweep.sweep()).unowned == ()
        assert (await sweep.stop_unowned("3" * 64))["stopped"] is False
    queue[0] = frozenset()
    assert all(actor == "sweep" for _, actor, _ in asked), "no refused press asked"
    assert await sweep.stop_unowned("4" * 64) == {"stopped": True}
    assert asked[-1] == ("4", "person", [open_, side])
    assert await sweep.stop_unowned("3" * 64) == {"stopped": True}
    assert asked[-1] == ("3", "person", [open_])
    # The saved folders unreadable: the pass is skipped and a press refused, never guessed.
    monkeypatch.setattr(db.chats, "folders", lambda: 1 / 0)
    assert (await sweep.sweep()).error.startswith("chats:")
    running[:] = list(boxes)
    assert "could not read the chats" in (await sweep.stop_unowned("4" * 64))["reason"]
    db.close()


async def test_the_sweep_stops_a_closed_works_container_but_not_its_leftover_programs(
    monkeypatch, tmp_path
):
    """#6385: closed with no Finish and quiet two hours. The runtime is asked to check the
    quiet hour again; an open or unreadable wake-on keeps the container; the chat's leftover
    programs still wait for the press or the idle day."""
    last = NOW - timedelta(hours=2)
    sweep, _ = _sweep(
        tmp_path,
        [_session("acct:s1", last=last)],
        _Projection({"chat:acct:s1": (W1,)}),
        tokens={"tok": "acct:s1"},
    )
    owner = containers.owner_id("tok")
    asked = []

    boxes = [_tagged(owner=owner)]

    async def list_running():
        return boxes

    async def finish_facts(inputs, work_ids):
        inputs.issues = {W1: {"state": "closed", "closedAt": last.isoformat()}}
        inputs.signoffs = (NOW - timedelta(days=30), {})
        inputs.verifying = frozenset()

    async def list_scopes():
        old = (NOW - timedelta(days=2)).timestamp()
        return [{"unit": "u", "owner": owner, "oldest_at": old, "procs": []}], ""

    async def runtime(body):
        asked.append(body)
        return {"stopped": True}

    waits = []
    sweep._app.state.collector = SimpleNamespace(initial_scans_finished=lambda: True)
    sweep._app.state.wake_on = SimpleNamespace(
        registry=SimpleNamespace(open_chat_ids=lambda: frozenset(waits))
    )
    sweep._finish_facts, sweep._list_scopes, sweep._runtime = finish_facts, list_scopes, runtime
    monkeypatch.setattr(containers, "list_running", list_running)
    monkeypatch.setattr(sweep, "_now", lambda: NOW)
    assert (await sweep.sweep()).stopped == ("proto",)
    assert asked[0]["reason"] == "work_closed" and asked[0]["idle_after_s"] == 3600
    assert sweep.scope_report.left == (("u", "its chats are still in use"),)

    # Half of its pod run by a service: the whole pod stays (#6463).
    asked.clear()
    proto = replace(boxes[0], pod="p1")
    boxes[:] = [proto, replace(proto, id="d" * 64, name="web", service="trial-copy.service")]
    assert (await sweep.sweep()).stopped == () and asked == []
    boxes[:] = [replace(proto, pod="")]

    waits.append("chat:acct:s1")
    assert (await sweep.sweep()).stopped == ()

    def unreadable():
        raise OSError("wake-ons unreadable")

    sweep._app.state.wake_on.registry.open_chat_ids = unreadable
    assert (await sweep.sweep()).stopped == ()
    assert asked == []


async def test_a_moved_chats_old_leg_does_not_hold_back_its_idle_stop(tmp_path):
    """Review of 03572351f: facts are the chat's, so an old leg no scan holds takes the
    loaded leg's facts and the idle rule still stops what the chat started."""
    sweep, _ = _sweep(
        tmp_path,
        [_session("acct:new")],
        _Projection({}),
        chat_of={"acct:old": "acct:new"},
        cwds={"acct:old": WT},
    )
    inputs = await sweep._inputs()
    sweep._project(inputs, [])
    inputs.verifying = frozenset()
    owner = sweep._attribute(inputs, _box(mounts=[WT]))
    assert owner == Owner(containers.MOUNT, ("acct:new", "acct:old"), WT)
    facts = {key: sweep._chat(inputs, key) for key in owner.session_keys}
    assert facts["acct:old"] == facts["acct:new"] == ChatFacts(False, IDLE, (), True)
    assert _decide(_box(), owner, facts).stop == "chat_idle"


async def test_every_chat_saved_in_a_worktree_reaches_the_runtimes_check(monkeypatch, tmp_path):
    """Review of 6967b3f: a worktree with 65 saved chats is one stop request naming them
    all; the runtime's request model takes it whole, not a 422 or a truncated list."""
    from agentdeck import runtime

    keys = [f"acct:old{n:02}" for n in range(65)]
    sweep, _ = _sweep(tmp_path, [], _Projection({}), cwds={key: WT for key in keys})
    sent = []

    async def runtime_stub(body):
        sent.append(runtime.ContainerStopRequest(**body))
        return {"stopped": True}

    async def inspect(ids):
        return [_box(mounts=[WT])]

    sweep._runtime = runtime_stub
    monkeypatch.setattr(containers, "inspect", inspect)
    monkeypatch.setattr(sweep, "_now", lambda: NOW)
    assert await sweep.stop_unowned("c" * 64) == {"stopped": True}
    assert sent[0].session_keys == keys


async def test_the_sweep_stops_an_idle_chats_leftover_programs_and_keeps_a_waiting_ones(
    monkeypatch, tmp_path
):
    """#4926: the same pass judges the programs chats left in their process groups by the
    same rule; a chat waiting on a wake-on, or a scope no chat of this deck owns, keeps
    them. A failed podman read skips only the containers."""
    from agentdeck import runtime

    sweep, _ = _sweep(
        tmp_path,
        [_session("acct:s1"), _session("acct:s2")],
        _Projection({}),
        tokens={"tok-1": "acct:s1", "tok-2": "acct:s2"},
    )
    old = (NOW - timedelta(days=2)).timestamp()

    def scope(unit, token):
        return {
            "unit": f"agentdeck-worker-{unit}-1.scope",
            "owner": containers.owner_id(token),
            "oldest_at": old,
            "has_container": False,
            "procs": [{"pid": 10, "start": "100", "command": "python3", "rss": 1}],
        }

    listed = [scope("idle", "tok-1"), scope("waits", "tok-2"), scope("nobody", "tok-x")]
    sent = []

    class Client:
        async def get(self, path, timeout):
            assert path == "/chat-scopes"
            return SimpleNamespace(status_code=200, json=lambda: {"scopes": listed})

        async def post(self, path, json, timeout):
            assert path == "/chat-scopes/stop"
            sent.append(runtime.ChatScopeStopRequest(**json))
            return SimpleNamespace(status_code=200, json=lambda: {"stopped": True})

    async def no_podman():
        raise RuntimeError("podman hung")

    waits = frozenset({"chat:acct:s2"})
    sweep._app.state.runtime_http = Client()
    sweep._app.state.collector = SimpleNamespace(initial_scans_finished=lambda: True)
    sweep._app.state.wake_on = SimpleNamespace(
        registry=SimpleNamespace(open_chat_ids=lambda: waits)
    )
    monkeypatch.setattr(containers, "list_running", no_podman)
    monkeypatch.setattr(sweep, "_now", lambda: NOW)
    report = await sweep.sweep()
    assert report.error == "podman: podman hung"
    assert [body.unit for body in sent] == ["agentdeck-worker-idle-1.scope"]
    assert sent[0].reason == "chat_idle" and sent[0].pids == [(10, "100")]
    assert sent[0].chat_ids == ["chat:acct:s1"]
    assert sent[0].keep_if_viewed_after == NOW.timestamp() - 24 * 3600
    assert sent[0].looked_at == NOW.timestamp()
    assert sweep.scope_report.stopped == ("agentdeck-worker-idle-1.scope",)
    assert dict(sweep.scope_report.left) == {
        "agentdeck-worker-waits-1.scope": "its chat waits on a wake-on",
        "agentdeck-worker-nobody-1.scope": "its chat is not known to this deck",
    }

    # Waits that cannot be read count as every chat waiting: nothing is stopped.
    def unreadable():
        raise OSError("wake-ons unreadable")

    sweep._app.state.wake_on.registry.open_chat_ids = unreadable
    sent.clear()
    await sweep.sweep()
    assert sent == []
    assert dict(sweep.scope_report.left)["agentdeck-worker-idle-1.scope"] == (
        "its chat waits on a wake-on"
    )
