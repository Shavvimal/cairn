"""Small host adapters: lifecycle input, identity, manifests, resume and invoke argv.

Each adapter also knows how to run its CLI headlessly as a peer agent for
``cairn invoke``: the exact native argv for a request, the native flags behind a
shared permission profile, the bytes a prompt takes on the child's stdin, how to
read one line of its JSON event stream, where its native transcript lands, and how
to check a model/effort choice up front. Claude and Codex are hosts and peers;
Antigravity (``agy``) is a peer whose conversations reach cairn through its
``Stop`` hook (:mod:`cairn.harnesses.antigravity_registration`). Pi is a peer only.

A peer can also run on a model endpoint (``invoke.endpoints``: a local Ollama or
llama.cpp server, a hosted provider) in place of its own service. The endpoint is data,
:mod:`cairn.endpoints` resolves it for a round, and the adapter turns the result into
its own CLI's form (:class:`EndpointRouter`). Which harness can use which endpoint
follows from the wire APIs each side names; no adapter knows another's.
"""

from __future__ import annotations

import importlib
import os

from ..registry import HARNESS_BY_NAME, HARNESS_NAMES, HOST_NAMES
from .base import (
    CLIENT_ERROR_MARKERS,
    ENDPOINT_KEY_ENV,
    EndpointRoute,
    EndpointRouter,
    EndpointTarget,
    Event,
    Harness,
    InvokeRequest,
    SessionEvent,
    clip,
    decode_event,
    is_client_error,
)


def get_harness(name: str) -> Harness:
    """A new adapter for the harness ``name``. The registry row names its class."""
    spec = HARNESS_BY_NAME.get(name)
    if spec is None:
        known = f"{', '.join(HARNESS_NAMES[:-1])} or {HARNESS_NAMES[-1]}"
        raise ValueError(f"unsupported harness {name!r}; choose {known}")
    module, _, class_name = spec.adapter.partition(":")
    adapter: Harness = getattr(importlib.import_module(module), class_name)()
    return adapter


def endpoint_router(name: str) -> EndpointRouter:
    """The adapter of ``name`` as the router of model endpoints. Raises ``ValueError``
    for a harness whose registry row names no ``endpoint_apis``."""
    spec = HARNESS_BY_NAME.get(name)
    if spec is None or not spec.endpoint_apis:
        raise ValueError(f"{name} cannot run on a model endpoint")
    module, _, class_name = spec.adapter.partition(":")
    router: EndpointRouter = getattr(importlib.import_module(module), class_name)()
    return router


def detect_harness() -> str | None:
    # Compatibility PLUGIN_ROOT variables say where a plugin lives, not which
    # harness is executing it. Mixed session hints are deliberately ambiguous.
    explicit = os.environ.get("CAIRN_HARNESS")
    if explicit in HOST_NAMES:
        return explicit
    try:
        present = [name for name in HOST_NAMES if get_harness(name).current_id()]
    except ValueError:
        return None
    return present[0] if len(present) == 1 else None


__all__ = [
    "CLIENT_ERROR_MARKERS",
    "ENDPOINT_KEY_ENV",
    "EndpointRoute",
    "EndpointRouter",
    "EndpointTarget",
    "Event",
    "Harness",
    "InvokeRequest",
    "SessionEvent",
    "clip",
    "decode_event",
    "detect_harness",
    "endpoint_router",
    "get_harness",
    "is_client_error",
]
