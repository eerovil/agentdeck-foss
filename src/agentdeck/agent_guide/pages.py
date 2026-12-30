"""The guide pages as this host serves them (#6675)."""

from __future__ import annotations

from .. import mac_runner
from ..providers.session_roles import session_guide_fingerprint
from ..work_drafts import messages_offered
from .composer import Composer, Facts


def host_facts() -> Facts:
    """What this host has, for a chat with the Mac tool switched off."""
    tool = mac_runner.configured()
    return Facts(
        messages=messages_offered(),
        mac="off" if tool else "",
        mac_address=mac_runner.base_url() if tool else "",
        mac_wrapper=mac_runner.wrapper_installed(),
    )


def fingerprints() -> dict[str, str]:
    """Each page's text by fingerprint, so that a deploy which changes one shows (#6012).
    One for a tool this host does not have is left out: setting it up is no change to tell."""
    composer, facts = Composer(), host_facts()
    return {
        topic: session_guide_fingerprint(text)
        for topic, entry in composer.pages().items()
        if (text := composer.page(topic, facts)) and text != entry.otherwise
    }
