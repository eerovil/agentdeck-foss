"""What is still read of the reviews from before the Work rewrite (#3957, #6096, #6764).

The Work Controller keeps its reviews in its own store. The old rows of ``review_events`` stay
in the database, and nothing reads or writes them.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The GitHub check that shows a pull request's review (#4152). It mirrors the review history
#: and is no CI result, so every read of a commit's CI leaves it out: the public copy's too,
#: because a colleague's deck sees this check on the pull requests it merges.
CHECK_NAME = "AgentDeck review"
#: The check suite GitHub makes for that check run is named by the App that wrote it.
_DECK_APP_PREFIX = "agentdeck-"


def deck_check(name: object) -> bool:
    """Whether a check run called ``name`` is the deck's own review check."""
    return isinstance(name, str) and name.casefold() == CHECK_NAME.casefold()


def deck_check_delivery(event: str, payload: dict) -> bool:
    """Whether a ``check_run`` or ``check_suite`` delivery is about that check, not about CI."""
    run = payload.get(event)
    if not isinstance(run, dict):
        return False
    if event == "check_run":
        return deck_check(run.get("name"))
    app = run.get("app")
    slug = app.get("slug") if isinstance(app, dict) else ""
    return event == "check_suite" and str(slug or "").startswith(_DECK_APP_PREFIX)


@dataclass(frozen=True)
class ShippedHead:
    """A pull request shipped at ``head`` with its review findings left to fix in the same
    Work, the one of issue ``work`` (``owner/repo#n``); kept after the merge (#4212).
    ``shipped`` is when its review counted as passed (0 while the press is unfinished: then
    it did not ship). ``fix`` is the pull request that fixes those findings, "" until the
    agent names one; the Work's issue stays open until it merges (#4212 review)."""

    pull: str
    head: str
    work: str = ""
    at: float = 0.0
    shipped: float = 0.0
    fix: str = ""


#: A shipped head's ``fix`` when the owner chose to leave its findings as shipped (#4797):
#: no fix pull request follows, and the Work may close once its live check is verified. No
#: pull request reference looks like it.
FIX_DECLINED = "declined"
