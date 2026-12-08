"""Terminal multiplexers that an agent session can run in.

A multiplexer is neither a source nor a harness: it produces no sessions and runs no
agent. It is the place a session runs: the pane, the session that groups the panes, and
the terminal the user looks at. cairn uses three things from it:

- the placement of a session, which the session-end hook reads from its own
  environment (:func:`capture`), the hook worker completes (:func:`locate`) and stores in
  the document;
- the environment variables that make a process act on the pane it runs in, which a
  headless peer must not inherit (:data:`PEER_SCRUB_ENV`);
- an add-on that the multiplexer loads, managed by a command of its own
  (``cairn rex``, :mod:`cairn.multiplexers.rex.addon`).

The rest of cairn imports this package only, never an adapter below it, and nothing
here is needed by a user who runs no multiplexer. Rex is the one adapter today, so its
names are handed on as they are. A second adapter joins here: ``capture`` becomes a
function that asks each adapter in turn, ``locate`` goes to the adapter that the
placement names, and ``PEER_SCRUB_ENV`` joins their names.
"""

from __future__ import annotations

from .base import Capture, Placement
from .rex.environment import PEER_SCRUB_ENV
from .rex.placement import capture, locate

__all__ = ["PEER_SCRUB_ENV", "Capture", "Placement", "capture", "locate"]
