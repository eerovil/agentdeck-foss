"""Shared Poller Engine core (planning issue #105, build ticket #176).

The deterministic machinery that interprets a Poller Manifest and runs a project's
housekeeping wake: extensions, the issues they propose, bug reports, scheduled tasks and
health. It held cards and ran workers for them until #3732; the deck runs every Work now.

IMPORT BOUNDARY. The engine runs from the checkout under its venv (#2153, #2597), so it
may import the deck's shared modules and third-party packages. It must never import
``agentdeck.web`` or ``agentdeck.app``, directly or through another module, and must not
load the providers package, whose import cost every engine command would pay.
``tests/test_poller_engine_boundary.py`` enforces this.
"""
