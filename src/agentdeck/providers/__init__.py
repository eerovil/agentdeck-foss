"""Provider registry. The web layer resolves providers only through this.

The names live in ``known`` and load on first use (#6692): the runner uses one provider's
connection, and must not load, and restart for, everything both providers reach.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .base import SessionProvider
    from .known import (
        PROVIDERS,
        DeliveryTarget,
        chat_target_for,
        delivery_target_for,
        pending_interaction_for,
    )

# The keys of ``PROVIDERS``, for a check that must not load them.
PROVIDER_IDS = frozenset({"claude_code", "codex"})

# Provider ids this deck once had and dropped. A config that still names one is
# loaded without that account rather than refused, so an old config cannot stop
# the deck from starting after the deploy that removed it (#2600).
RETIRED_PROVIDERS = frozenset({"cursor"})

__all__ = [
    "PROVIDERS",
    "PROVIDER_IDS",
    "RETIRED_PROVIDERS",
    "DeliveryTarget",
    "SessionProvider",
    "chat_target_for",
    "delivery_target_for",
    "pending_interaction_for",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from . import known

    value = globals()[name] = getattr(known, name)
    return value
