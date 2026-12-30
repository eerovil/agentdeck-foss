"""The new core (#6661): who may drive the agents, and each message's way to one.

``records`` holds the rows and every change of them, ``door`` is what the web and services
processes use, ``runner`` is the one program that hands anything to an agent. The runner
imports only this package, the providers' connections, the database layer and the settings;
``tests/test_core_borders.py`` guards that. The guide is ``.claude/codebase/new-core.md``.
"""
