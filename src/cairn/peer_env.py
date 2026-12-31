"""The environment variables cairn owns in a peer process: the ones it removes from what
the caller passes on, and the ones it sets itself.

The round runner (:mod:`cairn.invoke`) builds a peer's environment from these names, and
the endpoint rules (:mod:`cairn.endpoints`) refuse an endpoint whose ``env`` sets one.
"""

from __future__ import annotations

from .harnesses import ENDPOINT_KEY_ENV
from .multiplexers import PEER_SCRUB_ENV

# Environment a peer must not inherit: the caller's identity hints and plugin roots
# (D13), plus the Claude Code session/messaging variables that would make a nested
# ``claude`` act as a child of the caller, plus the variables of the caller's
# multiplexer pane, with which a peer would act on that pane as if it were its own.
SCRUBBED_ENV = (
    "CLAUDE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CAIRN_HARNESS",
    "CLAUDE_PLUGIN_ROOT",
    "PLUGIN_ROOT",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    *PEER_SCRUB_ENV,
)
DEPTH_ENV = "CAIRN_INVOKE_DEPTH"
CALLER_ENV = "CAIRN_INVOKE_CALLER"
# The names of the variables an endpoint round set for its peer (the key, the route's,
# the endpoint's own ``env``), comma-joined. A peer that starts another peer passes its
# environment on; the nested round drops these, so it never runs on the endpoint of
# its caller while its record says the peer's own service.
ENDPOINT_VARS_ENV = "CAIRN_ENDPOINT_VARS"


def engine_owned(name: str) -> bool:
    """Whether the engine removes or sets the variable ``name`` for every peer."""
    return (
        name in SCRUBBED_ENV
        or name.endswith("PLUGIN_ROOT")
        or name in (DEPTH_ENV, CALLER_ENV, ENDPOINT_KEY_ENV, ENDPOINT_VARS_ENV)
    )


__all__ = ["CALLER_ENV", "DEPTH_ENV", "ENDPOINT_VARS_ENV", "SCRUBBED_ENV", "engine_owned"]
