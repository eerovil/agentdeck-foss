"""Only for a runtime started before the pre-review helpers were removed (#6096).

That runtime imports ``admission`` from here at its first job submission, which can come after
the web deploy that removed the helpers. Without this file it would refuse every job. Nothing
in this version imports it: delete it once every runtime runs a version with
``jobs.is_retired_command``.
"""

from __future__ import annotations


def admission(db, config, body) -> None:
    command = [str(part) for part in body.command]
    if len(command) > 1 and command[1] == "pre-review-helpers":
        raise ValueError("agentdeck pre-review-helpers was removed: nothing was queued")
