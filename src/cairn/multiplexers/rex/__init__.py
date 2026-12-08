"""Rex, a terminal multiplexer with a persistent server.

Everything cairn knows about Rex is in this package:

- :mod:`.environment`: the variables Rex sets in a pane, and the ``rex`` command.
- :mod:`.placement`: the pane and session of the current process.
- :mod:`.addon`: ``cairn rex install | status | remove``, which manage ``cairn.lua``, the
  Lua module that adds the resume picker to Rex.

Rex calls a pane a block and a tab a window. cairn stores the ids as Rex prints them.
"""
