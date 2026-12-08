"""The one place that builds a source adapter from its registry name."""

from __future__ import annotations

import importlib

from ..config import CairnConfig
from ..registry import BY_NAME
from .base import ConversationSource


def load_source(name: str, config: CairnConfig) -> ConversationSource:
    """A new adapter for the session source ``name`` (``claude``, ``codex`` and so on),
    bound to ``config``.

    The adapter modules load on demand: ``cairn.sources.<name>`` holds the class
    ``<Name>Source``.
    """
    if name not in BY_NAME or not BY_NAME[name].session_type:
        raise ValueError(f"{name!r} is not a session source")
    module = importlib.import_module(f"cairn.sources.{name}")
    adapter: ConversationSource = getattr(module, f"{name.title()}Source")(config)
    return adapter


__all__ = ["load_source"]
