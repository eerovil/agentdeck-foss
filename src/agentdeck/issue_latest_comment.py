"""Point the deck's issue links at the issue's newest comment (#2424).

A consumer of the raw webhook streams, and the filter that reads what it wrote. An
``issue_comment`` delivery names its comment, so this keeps one small row per issue in the
shared GitHub metadata cache — the newest comment id seen — and every deck link that opens
an issue gets ``#issuecomment-<id>`` from it at render time. No GitHub read, ever: an issue
this has not seen a comment on keeps its plain URL.

* **Its own consumer name, not the pill cache's.** A new name starts at offset 0, so the
  first start replays the live streams already on disk and existing issues get their anchor
  on day one instead of from their next comment.
* **The comment id is the version.** GitHub comment ids only grow, so the larger id wins
  whatever order deliveries arrive in: a replay, a rotation or two comments in the same
  second can never move the anchor back. This is the tailer's merge-by-newest rule with the
  comment's own id standing in for ``updated_at``, which two comments can share.
* **Issues only.** A pull request's conversation comment arrives as the same event with
  ``issue.pull_request`` set, and is skipped here, so a pull request never gets a row.
* **A deleted newest comment clears the anchor** until the next comment. The row keeps the
  largest id it has ever seen, so a replayed delivery for the deleted comment cannot bring
  it back.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Iterable
from pathlib import Path

from .github_cache import GitHubMetadata, GitHubMetadataCache, Offer
from .kanban import card_ref
from .spec_comments import repeat
from .webhook_tailer import Delivery, WebhookTailer, WebhookWatcher, apply_off_loop

log = logging.getLogger(__name__)

CONSUMER = "issue-latest-comment"

# ``<owner/repo lowercased>#<number>``, the spelling ``kanban.card_ref`` returns.
_KEY = "issue-latest-comment:v1:{ref}"


def cache_key(ref: str) -> str:
    return _KEY.format(ref=ref.lower())


def _comment_id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class LatestCommentService:
    """Tail the streams and keep each issue's newest comment id. Web-process owned."""

    # Each consumer keeps its own offset; a subclass (``issue_marks``) names its own.
    consumer = CONSUMER

    def __init__(
        self,
        streams_root: Path | str,
        *,
        cache: GitHubMetadataCache | None = None,
        enabled: bool = True,
        watcher: WebhookWatcher | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._enabled = bool(enabled)
        # The approval position can change even when the ordinary issue link does not.
        self.on_change = on_change
        self._cache = cache or GitHubMetadataCache()
        self._tailer = WebhookTailer(streams_root, consumer=self.consumer)
        # The web process's one shared watch (#2865); None opens a private one.
        self._watcher = watcher
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        # A change an applied delivery reported that ``on_change`` has not heard yet. It
        # outlives a pass that failed part way, whose replay finds its rows already stored.
        self._unsaid = False

    def start(self) -> None:
        if not self._enabled or self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name=self.consumer)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        self._stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            if self.consumer == CONSUMER:
                tasks.create_task(self._rebuild())
            await self._watch()

    async def _rebuild(self) -> None:
        from .spec_history import rebuild

        try:
            changed = await apply_off_loop(rebuild, self._tailer, self._cache, self._stop.is_set)
            if changed and self.on_change:
                self.on_change()
        except Exception:
            log.exception("spec history incomplete; retrying on next start")

    async def _watch(self) -> None:
        while True:
            try:
                async for batch in self._tailer.watch(stop_event=self._stop, watcher=self._watcher):
                    # In a thread: its cache reads and writes stalled every page on a slow
                    # disk (#4876). A write that fails raises, so the batch is not committed
                    # and the next pass reads it again.
                    await apply_off_loop(self.apply_batch, batch)
                    if self._unsaid:
                        self._unsaid = False
                        if self.on_change is not None:
                            self.on_change()
                    await self._tailer.commit_off_loop()
                return  # the stop event ended the watch
            except asyncio.CancelledError:
                raise
            except Exception:
                # A link without its anchor is the whole cost of this failing, so keep going.
                log.exception("issue latest-comment pass failed; retrying")
                await asyncio.sleep(5)

    def apply_batch(self, batch: Iterable[Delivery]) -> bool:
        """Apply every delivery; True when any ``apply`` reported a change worth a look.

        Worker threads only (``GitHubMetadataCache.update``); a write that fails raises."""
        changed = False
        for delivery in batch:
            if self.apply(delivery):
                changed = self._unsaid = True
        return changed

    def apply(self, delivery: Delivery) -> bool:
        """Both positions advance independently, in one transaction."""
        from .chat_owners import configured_own_logins

        if delivery.event != "issue_comment":
            return False
        payload = delivery.payload
        issue, comment = payload.get("issue"), payload.get("comment")
        if not isinstance(issue, dict) or not isinstance(comment, dict) or "pull_request" in issue:
            return False
        number = _comment_id(issue.get("number"))
        cid = _comment_id(comment.get("id"))
        action = payload.get("action")
        if not number or not cid or action not in ("created", "edited", "deleted"):
            return False
        exempt = action == "created" and repeat(comment, configured_own_logins())

        def decide(held):
            value = advance(held or {}, cid, action, exempt)
            if value != held:
                return Offer(GitHubMetadata(value, terminal=True))
            return None

        return bool(self._cache.update(cache_key(f"{delivery.stream}#{number}"), decide))


def advance(held: dict, cid: int, action: str, exempt: bool) -> dict:
    """A legacy row's newest comment still counts until replay proves otherwise."""
    value = dict(held)
    seen = _comment_id(held.get("seen")) or 0
    # Keep an unreplayed legacy boundary separate from newer evidence. A live repeat
    # during replay must not bury an intervening reply or prevent a proven repair.
    if seen and held.get("id") and "high" not in held:
        value["legacy"] = seen
    relevant = held.get("relevant")
    high = held.get("high", 0 if held.get("id") else seen)
    deleted = action == "deleted"
    if cid > seen or (cid == seen and deleted):
        value.update(id=None if deleted else cid, seen=cid)
    if not exempt and (cid > high or (cid == high and deleted)):
        relevant, high = (None if deleted else cid), cid
    if high >= value.get("legacy", 0):
        value.pop("legacy", None)
    value.update(relevant=relevant, high=high)
    return value


# One cache handle per cache file, so a render does not re-open the file per link and a
# test that points ``AGENTDECK_GITHUB_CACHE`` somewhere else is read there.
_caches: dict[Path, GitHubMetadataCache] = {}


def _default_cache() -> GitHubMetadataCache:
    path = Path(
        os.environ.get("AGENTDECK_GITHUB_CACHE", "~/.cache/agentdeck/github_metadata.sqlite3")
    ).expanduser()
    cache = _caches.get(path)
    if cache is None:
        cache = _caches[path] = GitHubMetadataCache(path)
    return cache


def issue_href(url: object, cache: GitHubMetadataCache | None = None) -> object:
    """``url`` ending at the issue's newest comment, when this deck has seen one.

    Anything that is not a plain GitHub issue URL — a pull request, a chat, a link that
    already carries a fragment such as ``#new_comment_field``, ``None`` — comes back
    unchanged, and so does an issue with no known comment.
    """
    if not isinstance(url, str) or "/issues/" not in url:
        return url
    ref = card_ref(url)
    if ref is None:
        return url
    comment_id = newest_comment_id(ref, cache)
    if comment_id is None:
        return url
    return f"{url.strip()}#issuecomment-{comment_id}"


def newest_comment_id(ref: str, cache: GitHubMetadataCache | None = None) -> int | None:
    """The newest comment id seen on issue ``ref`` (``owner/repo#n``), ``None`` when unknown."""
    return comment_positions(ref, cache)[0]


def comment_positions(
    ref: str, cache: GitHubMetadataCache | None = None
) -> tuple[int | None, int | None]:
    """Raw issue link and last comment relevant to approval, from the same snapshot."""
    try:
        held = (cache or _default_cache()).peek(cache_key(ref)).value
    except Exception:  # a caller must go on whatever the cache file is doing
        log.debug("latest-comment read failed for %s", ref, exc_info=True)
        return None, None
    if not isinstance(held, dict) or not (raw := _comment_id(held.get("id"))):
        return None, None
    return raw, _comment_id(held.get("legacy") or held.get("relevant", raw))
