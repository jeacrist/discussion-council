"""Repo-root conftest.

pytest prepends this directory to ``sys.path``, which lets the tests in
``tests/`` import ``council.py`` directly (pure-helper unit tests) in
addition to driving it as a subprocess at the CLI seam.
"""