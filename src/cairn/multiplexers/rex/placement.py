"""The Rex pane and session of an agent process.

Two steps, in two processes. :func:`capture` runs in the agent's own process (the
session-end hook): it reads the pane from the environment and starts nothing, so it
cannot hang and cannot fail. :func:`locate` runs later, in the hook worker, which has
no deadline: it asks the Rex server for the session that holds the pane now, because a
pane can move to another session while its program runs (Rex docs, API method
``session.transfer_window``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace

from ..base import Capture, Placement
from .environment import LOOKUP_ENV, PANE_ENV, RexError, find_binary, read_json

NAME = "rex"

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
PANE_ID = re.compile(rf"block:{_UUID}")
SESSION_ID = re.compile(rf"session:{_UUID}")


def capture(env: Mapping[str, str]) -> Capture:
    """The pane of the process that owns ``env``. Outside a Rex pane it is empty."""
    pane = env.get(PANE_ENV)
    if not pane:
        return Capture()
    if not PANE_ID.fullmatch(pane):
        return Capture(problem=f"{PANE_ENV} is not a Rex block id: {pane!r}")
    return Capture(
        Placement(NAME, pane), environment={name: env[name] for name in LOOKUP_ENV if name in env}
    )


def locate(captured: Capture, env: Mapping[str, str]) -> Capture:
    """``captured`` with the session of its pane, asked of the Rex server now.

    ``env`` is the environment of the caller. The variables the capture kept win over
    it, so the question goes to the server of the pane with the binary of that server.
    A capture without a Rex pane, or with its session already, comes back as it is.
    """
    placement = captured.placement
    if placement is None or placement.multiplexer != NAME or placement.session is not None:
        return captured
    try:
        session, label = _session_of(placement.pane, {**env, **captured.environment})
    except RexError as exc:
        # Why it can fail: the pane closed with its agent, the server is down, or rex
        # is not in REX_BIN_DIR or on PATH.
        # Why it is safe to go on: the placement is an optional note on the document.
        # The export of the session must not fail with Rex.
        # What is degraded: the document names the pane without its session. The
        # problem text goes into the request, which ``cairn hook status`` prints.
        return replace(captured, problem=f"only the pane is recorded: {exc}")
    if not label or not label.isprintable():
        # Rex gives every session a label and refuses a control character in one. If
        # another value arrives all the same, it cannot be one front-matter line: the
        # id is the key, so keep the id.
        return replace(
            captured,
            placement=replace(placement, session=session),
            problem=f"the label of {session} is not stored",
        )
    return replace(
        captured, placement=replace(placement, session=session, session_label=label), problem=None
    )


def _session_of(pane: str, env: Mapping[str, str]) -> tuple[str, str]:
    """The id and the label of the session that holds ``pane`` now (``""``: no label)."""
    binary = find_binary(env)
    if binary is None:
        raise RexError("rex is not in REX_BIN_DIR or on PATH")
    query = json.dumps({"kinds": ["session"], "queries": [pane]})
    payload = read_json(binary, ["api", "call", "target.resolve", query], env)
    results = payload.get("results")
    result = results[0] if isinstance(results, list) and len(results) == 1 else None
    if not isinstance(result, dict):
        raise RexError("target.resolve did not answer with one result")
    target = result.get("target")
    if result.get("status") != "resolved" or not isinstance(target, dict):
        raise RexError(str(result.get("reason") or f"target.resolve said {result.get('status')}"))
    if result.get("query") != pane or target.get("kind") != "session":
        raise RexError("target.resolve answered for another target")
    session, label = target.get("session_id"), target.get("label")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        raise RexError(f"target.resolve gave no session id: {session!r}")
    return session, label.strip() if isinstance(label, str) else ""
