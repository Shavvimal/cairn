"""cairn - shared engine for the per-agent session-sync skills.

One normalized schema, one decoupled renderer, per-source adapters, and a shared
CLI. Each source under :mod:`cairn.sources` subclasses
:class:`cairn.sources.base.ConversationSource` and is driven through
:func:`cairn.cli.run`; the ``cairn`` console command dispatches to them.

The package root holds the version and nothing else: import a module by its own
name (``from cairn import config``, ``from cairn.sources.base import ConversationSource``).
"""

from __future__ import annotations

__version__ = "2.25.0"

__all__ = ["__version__"]
