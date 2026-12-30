"""The voice conversation (#6440). Which module may use which is in ``tests/test_voice.py``.

``talk`` is the only place where the parts meet; the web package connects it to the speech
service and the page (``web/routes_voice.py``), and nothing here imports the web."""
