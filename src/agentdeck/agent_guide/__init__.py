"""Every rule the deck tells its agents, by name, and the texts made from them (#6663, #6673).

``rules/`` holds the words, ``folder`` reads it, ``composer`` makes the finished texts. The
live chats are told these texts. The older ones in ``providers/instructions.py`` stay only until
they are removed after the switch of #6663.
``python -m agentdeck.agent_guide`` prints any of the texts. ``rules/README.md`` says how to
add or change a rule.
"""
