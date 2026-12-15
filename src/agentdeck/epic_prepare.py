"""The web's part in an epic's release: open it, register it, press it (#5261, #5269).

``release_epic`` is one Release press, and the deck's own opening of the release before any
press. The release service opens or finds the pull requests; they are then registered to the
epic's own chat, all in one write, so the review and the Work page see them. A press is then
recorded as their Merge; without one nothing merges.

``EpicPrepareService`` runs the second for every open ``epic-branch`` epic whose Work this
deck releases: when a pull request into or from ``epic/<n>`` changes, and on a timer, since a
webhook can be dropped. One epic at a time. A part not in yet refuses it, and the Work page
shows that reason; a repeat, a restart partway or a second web process during a deploy finds
what is already open and writes nothing twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import epic_branch
from .epic_preview import read_open_epics
from .models import PullRequestRef
from .webhook_tailer import Delivery, WebhookTailer, WebhookWatcher
from .work import WorkRef

log = logging.getLogger(__name__)

CONSUMER = "epic-prepare"
SWEEP_S = 900.0
#: How long a change waits for others to join it.
SETTLE_S = 20.0


async def release_epic(
    app: Any, ref: WorkRef, layout: epic_branch.Layout, *, press: bool
) -> tuple[str, str]:
    """Open the epic's release pull requests and register them; with ``press``, record the
    press as their Merge (#5260). ``(done | failed | uncertain, what to say)``, or ``waiting``
    with no press while the release cannot be opened yet.

    Refused before anything is written when the epic has no chat to register them to. A press
    that fails after GitHub opened a pull request is uncertain: pressing again finds it."""
    from . import work_keeper
    from .services_link import ServicesUnavailable
    from .web import services_hooks
    from .work_release import PressRefused

    release = getattr(app.state, "work_release", None)
    if release is None or not release.handles(ref.work_id):
        return "failed", "The deck does not release this Work; nothing was sent."
    state = app.state.app_state
    chat = work_keeper.owner_chat(state, ref)
    leg = work_keeper.current_leg(state, chat) if chat else None
    if leg is None:
        return "failed", "The epic has no chat to own its release pull requests; nothing was sent."
    repositories, _elsewhere = epic_branch.code_repositories(ref.repository, layout)
    if not repositories:
        return "failed", "The epic's project names no code repository; nothing was sent."
    # Each code repository's trackers, for the check that this epic alone owns its branch; keyed
    # lowercased, as ``Layout.trackers`` is and the check reads them.
    trackers = {repo.lower(): list(layout.trackers.get(repo.lower(), ())) for repo in repositories}
    again = "pressing Release again is safe" if press else "the next sweep tries again"
    open_release = release.release_press if press else release.prepare_release
    try:
        answer = await open_release(ref.work_id, list(repositories), trackers)
    except (PressRefused, ServicesUnavailable) as refused:
        return "failed", str(refused)
    except Exception as exc:  # noqa: BLE001 - a pull request may have been opened
        log.exception("Release of %s failed", ref.work_id)
        return "uncertain", f"Release did not finish ({exc}); {again}"
    if answer.get("unfinished") and not press:
        return "waiting", str(answer["unfinished"])  # the usual answer before the parts are in
    if answer.get("unfinished"):
        # Some were opened and the rest could not be: none is registered, so the Work does
        # not review or merge part of the release; the next press finds them all together
        # (design comment 7552852594, review r-6921c7a2f5df). No Merge is recorded.
        return "uncertain", (
            f"Release did not finish: {answer['unfinished']}. Fix that, then press Release"
            " again; it finds the open ones"
        )
    names = [str(pull) for pull in answer.get("refs") or ()]
    refs = []
    for name in names:
        repository, _, number = name.rpartition("#")
        refs.append(PullRequestRef(repository, int(number), work_id=ref.work_id))
    held = {(item.identity, item.work_id) for item in state.pull_requests_for(leg.key)}
    if any((item.identity, item.work_id) not in held for item in refs):
        # All of them or none: part of the release is not reviewed and merged on its own.
        try:
            stored, why = services_hooks.register_pulls(app, leg.key, refs), "not stored"
        except Exception as exc:  # noqa: BLE001 - the pull requests are open on GitHub
            log.exception("Release of %s: registering its pull requests failed", ref.work_id)
            stored, why = False, str(exc)
        if not stored:
            return "uncertain", (
                f"The release pull requests {', '.join(names)} are open, but registering them"
                f" did not finish ({why}); {again}"
            )
        router = getattr(app.state, "work_router", None)
        if router is not None:
            for item in refs:  # each sits ready already, so it is reviewed now (#2895)
                router.note_registered(item.repository, item.number)
    try:
        if press and answer.get("approve"):
            # Exactly the release's pull requests, read after the registrations reload, at
            # their diffs now, as Merge when ready records it (#3320).
            look = await release.request_merge(ref.work_id, only=names)
        else:
            look = await release.evaluate(ref.work_id)
    except PressRefused as refused:
        # GitHub was written and they are registered: not "not sent" (review r-6c2e51170ca2).
        return "uncertain", (
            f"The release pull requests {', '.join(names)} are open, but no Merge was recorded:"
            f" {refused}. Press Release again once that is fixed"
        )
    except Exception as exc:  # noqa: BLE001
        if press and answer.get("approve"):
            # The Merge may or may not have been recorded; pressing Release again is safe.
            log.exception("Release of %s: recording the Merge failed", ref.work_id)
            return "uncertain", (
                f"The release pull requests are open, but recording the Merge did not finish"
                f" ({exc}); pressing Release again is safe"
            )
        log.warning("Release of %s: first look failed", ref.work_id, exc_info=True)
        look = ""
    text = str(answer.get("text") or "").removeprefix("AgentDeck: ")
    return "done", text + (f" Now: {look}." if look else "")


class EpicPrepareService:
    """Opens each epic's release once its parts are all in; web-process owned."""

    def __init__(
        self,
        app: Any,
        streams_root: Path | str | None,
        *,
        layout: Callable[[], epic_branch.Layout],
        watcher: WebhookWatcher | None = None,
        settle_s: float = SETTLE_S,
        sweep_s: float = SWEEP_S,
    ) -> None:
        self._app = app
        self._layout = layout
        self._tailer = (
            WebhookTailer(streams_root, consumer=CONSUMER) if streams_root is not None else None
        )
        self._watcher = watcher
        self._settle_s = settle_s
        self._sweep_s = sweep_s
        #: The open epics of each issue repository, as the last sweep read them.
        self._epics: dict[str, frozenset[int]] = {}
        self._due: set[WorkRef] = set()
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        if self._tasks:
            return
        self._stop.clear()
        self._tasks = [
            asyncio.create_task(self._run(), name="epic-prepare"),
            asyncio.create_task(self._sweeps(), name="epic-prepare-sweep"),
        ]
        if self._tailer is not None:  # with the webhook off here the timer still runs
            self._tasks.append(asyncio.create_task(self._tail(), name="epic-prepare-tail"))

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        self._stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def apply(self, delivery: Delivery) -> None:
        """Mark the epics a pull request into or from ``epic/<n>`` belongs to."""
        pull = delivery.payload.get("pull_request")
        if delivery.event != "pull_request" or not isinstance(pull, dict):
            return
        for side in ("base", "head"):
            branch = (pull.get(side) or {}).get("ref")
            number = epic_branch.epic_number(branch) if isinstance(branch, str) else None
            if number is None:
                continue
            for repository, epics in self._epics.items():
                if number in epics:
                    self._due.add(WorkRef(repository, number))
                    self._wake.set()

    async def sweep(self) -> None:
        """Mark every open epic of the repositories whose Works this deck releases."""
        release = getattr(self._app.state, "work_release", None)
        if release is None:
            return
        layout = self._layout()
        for repository in sorted({name.lower() for name in (*layout.code, *layout.trackers)}):
            if not release.handles(WorkRef(repository, 1).work_id):
                self._epics.pop(repository, None)
                continue
            try:
                self._epics[repository] = frozenset(await read_open_epics(repository))
            except Exception as exc:  # noqa: BLE001 - the next sweep reads it again
                log.warning("epic prepare: open epics of %s unread: %s", repository, exc)
                continue
            self._due.update(WorkRef(repository, number) for number in self._epics[repository])
        self._wake.set()

    async def run_due(self) -> None:
        due, self._due = sorted(self._due, key=lambda ref: ref.work_id), set()
        for ref in due:
            try:
                outcome, text = await release_epic(self._app, ref, self._layout(), press=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic prepare: %s failed", ref.work_id)
                continue
            log.info("epic prepare: %s: %s (%s)", ref.work_id, outcome, text)

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            await asyncio.sleep(self._settle_s)
            self._wake.clear()
            await self.run_due()

    async def _sweeps(self) -> None:
        while True:
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic prepare: sweep failed")
            await asyncio.sleep(self._sweep_s)

    async def _tail(self) -> None:
        assert self._tailer is not None
        while not self._stop.is_set():
            try:
                async for batch in self._tailer.watch(stop_event=self._stop, watcher=self._watcher):
                    for delivery in batch:
                        self.apply(delivery)
                    await self._tailer.commit_off_loop()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("epic prepare: reading the webhook streams failed; retrying")
                await asyncio.sleep(5)
