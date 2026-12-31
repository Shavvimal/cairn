"""The matrix TUI of ``cairn invoke matrix --tui``: a TypeScript app that shows every
harness against every model endpoint, and the launcher that starts it.

The app is a second reader of ``cairn invoke matrix --json`` and decides nothing itself:
which pair can run, and why not, is computed in :mod:`cairn.endpoints`. See
``README.md`` in this directory for the parts of the app and how to test it.
"""
