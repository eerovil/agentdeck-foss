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

from ..db import StartChoice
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


def candidates(repo, deck_accounts: list[str], choice: StartChoice | None = None) -> list[str]:
    """The accounts a Work of ``repo`` may run on, preferred first: its pin when it has
    one, else its ``account`` and then every account of the deck. The one such list (#6838):
    the Controller's starts, New work's and the usage move (``chat_start.work_accounts``)
    read it. ``repo`` is None for a repository the Controller does not manage. ``choice``,
    what a person picked for this Work, leaves only its account, or for a model or effort
    alone the Claude accounts, whose menu the form showed it from (#4181)."""
    if repo is None:
        listed = deck_accounts
    else:
        listed = repo.accounts or [repo.account, *deck_accounts]
    found = list(dict.fromkeys(a for a in listed if a))
    if choice is not None and choice.account_key:
        return [a for a in found if a == choice.account_key]
    if choice is not None and (choice.model or choice.effort):
        return [a for a in found if a.partition(":")[0] == SUPPORTED_PROVIDER]
    return found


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
        from ..providers import account_health

        if not order:
            return "", "no account may start it"
        every = f"every account ({', '.join(order)})" if len(order) > 1 else order[0]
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
            out = [a for a in order if account_health.signed_out(cache, a)]
            if out:
                return "", f"no account can start it: {', '.join(out)} must be signed in again"
            return "", f"{every} is out of quota"
        reason, clears = account_refusal_detail(cache, chosen)
        if reason and wait_when_full:
            when = f" ({chosen} first, at {clears.astimezone():%H:%M %d.%m.})" if clears else ""
            return "", f"{every} is full; it starts when one clears{when}"
        return chosen, ""
