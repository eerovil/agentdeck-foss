"""Which account a Controller start runs on (#5928).

[Help] makes the agents' work easier: a Work no longer stops because the one account its
repository named is full while the others sit idle. Every start the Controller makes (a
Work's first start, a reviewer) picks with ``delivery_scheduling.choose_account``, the rule
New work's start and the usage move already use: hard-quota circuits out, most budget left
per hour first, expiring budget first, a nearly full window passed over.

A repository's ``account`` is its preference: it leads the list, so it wins a tie and is
used while it has room. ``accounts`` pins the list instead. The choice is recorded on the
start's action row before the send (controller ``_start``), so a start sent again after a
crash or an unreachable web goes to the same account and never starts a second chat.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path

from .policy import SUPPORTED_PROVIDER

log = logging.getLogger(__name__)


def review_provider(accounts: Iterable[str]) -> str:
    """The provider reviews run on, from the deck's ``provider:label`` accounts: Claude
    (#5823), or Codex on a deck that has Codex accounts and no Claude one, where a review
    could otherwise never start (#6064, the owner's choice)."""
    providers = {account.partition(":")[0] for account in accounts}
    if "codex" in providers and SUPPORTED_PROVIDER not in providers:
        return "codex"
    return SUPPORTED_PROVIDER


def candidates(repo, deck_accounts: list[str]) -> list[str]:
    """The accounts a Work of ``repo`` may start on, preferred first: its pin when it has
    one, else its ``account`` and then every account of the deck."""
    if repo.accounts:
        return list(dict.fromkeys(a for a in repo.accounts if a))
    return list(dict.fromkeys(a for a in [repo.account, *deck_accounts] if a))


class AccountChooser:
    """``pick`` names the account with the most room of an ordered list."""

    def __init__(
        self,
        accounts: Callable[[], list[str]],
        cache: Callable[[], Path | None],
        resets: Callable[[], Mapping[str, datetime]] = dict,
    ) -> None:
        #: The deck's ``[[accounts]]`` as ``provider:label``, read at each pick so a saved
        #: config.toml applies (#5918).
        self.accounts = accounts
        self._cache = cache
        self._resets = resets

    def pick(self, order: list[str], *, wait_when_full: bool = True) -> tuple[str, str]:
        """``(account, "")``, or ``("", why)`` when the start should wait. With every
        account full, a Work's start waits; ``wait_when_full`` off takes the one that
        clears first, as ``choose_account`` answers."""
        from ..delivery_scheduling import choose_account
        from ..poller_engine.github import account_refusal_detail

        if not order:
            return "", "no account is configured to start it on"
        cache = self._cache()
        try:
            resets = self._resets()
        except Exception:  # noqa: BLE001 - a plan only reorders; none is no harm
            log.warning("work controller: planned resets unreadable", exc_info=True)
            resets = {}
        notes: list[str] = []
        chosen = choose_account(list(order), cache, notes, cold=True, planned_resets=resets)
        for note in notes:
            log.info("work controller: account choice: %s", note)
        if not chosen:
            return "", f"every account ({', '.join(order)}) is out of quota"
        reason, clears = account_refusal_detail(cache, chosen)
        if reason and wait_when_full:
            when = f" ({chosen} first, at {clears.astimezone():%H:%M %d.%m.})" if clears else ""
            return (
                "",
                f"every account ({', '.join(order)}) is full; it starts when one clears{when}",
            )
        return chosen, ""
