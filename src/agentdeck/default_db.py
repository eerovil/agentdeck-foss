"""Where the deck keeps its database when the config names no other place.

A module of its own, importing nothing, so the test suite can point every default
config at a temporary file (#3153) without importing `config.py` and everything behind it
for every test.
"""

DEFAULT_DB_PATH = "~/.local/share/agentdeck/" + "agentdeck" + ".db"
