"""The environment of a Rex pane, and the ``rex`` command line.

Rex sets these variables in every terminal it starts (Rex docs, "The CLI", sections
"Command Targets" and "PATH"; "Program Resume Protocol", "Token environment variable").
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence

from ...procs import ProcessCleanupError, run_capped

BINARY = "rex"
# The id of the pane, as ``block:<uuid>``. The rex command takes it as its default target.
PANE_ENV = "REX_BLOCK"
# The directory of the rex binary that matches the server of the pane.
BIN_DIR_ENV = "REX_BIN_DIR"
# The server that owns the pane, as a URL. rex reads it as its default server.
SERVER_ENV = "REX_SERVER"
# The init.lua that the Rex server loads, when it is not the default one.
CONFIG_ENV = "REX_CONFIG"
# With these a process outside the pane asks the pane's own server, with the rex
# binary that matches it.
LOOKUP_ENV = (BIN_DIR_ENV, SERVER_ENV)

# A headless peer has no pane of its own. With these it would act on the caller's pane:
# - OSC7577_TOKEN signs a resume report, so its holder can register a command that Rex
#   runs again after a restart. The protocol tells a program to remove it from a child
#   that it restricts.
# - REX_BLOCK, REX_SESSION and REX_CLIENT are the default targets of the rex command and
#   of the Rex agent skill, so "this pane" would mean the caller's pane.
# REX_SERVER and REX_BIN_DIR stay: the socket is open to every process of the user
# anyway, and without REX_SERVER a rex command could start a second server.
PEER_SCRUB_ENV = ("OSC7577_TOKEN", PANE_ENV, "REX_SESSION", "REX_CLIENT")

# A live server answers in about 50 ms. rex itself gives up on the server after
# REQUEST_TIMEOUT_S. A rex that does not exit PROCESS_MARGIN_S later is killed, and
# each step of that cleanup takes at most KILL_GRACE_S, so a stuck rex holds its
# caller for about 2 s, not for the 20 s of the default cleanup.
REQUEST_TIMEOUT_S = 1
PROCESS_MARGIN_S = 0.25
KILL_GRACE_S = 0.1
OUTPUT_TAIL = 500


class RexError(RuntimeError):
    """A rex command could not be run, failed, or printed something cairn cannot read."""


def find_binary(env: Mapping[str, str]) -> str | None:
    """The rex binary of this pane's server, else the first one on ``PATH``, else ``None``.

    A hook runs with a recorded ``PATH`` that does not hold Rex, so ``REX_BIN_DIR``,
    which the pane inherits, comes first.
    """
    directory = env.get(BIN_DIR_ENV)
    if directory:
        candidate = os.path.join(directory, BINARY)
        # os.path.isfile answers False for a directory it may not read; Path.is_file raises.
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which(BINARY, path=env.get("PATH"))


def run(
    binary: str, args: Sequence[str], env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one rex command that only reads. It never starts a server and never waits long."""
    argv = [binary, "--autostart=false", "--timeout", f"{REQUEST_TIMEOUT_S}s", *args]
    deadline = REQUEST_TIMEOUT_S + PROCESS_MARGIN_S
    try:
        return run_capped(argv, timeout=deadline, env=env, grace_s=KILL_GRACE_S)
    except subprocess.TimeoutExpired as exc:
        raise RexError(f"rex {args[0]} did not exit in {deadline:g} s and was stopped") from exc
    except ProcessCleanupError as exc:
        raise RexError(f"rex {args[0]} did not exit in {deadline:g} s: {exc}") from exc
    except OSError as exc:
        raise RexError(f"rex could not be started: {exc}") from exc


def read_json(
    binary: str, args: Sequence[str], env: Mapping[str, str], *, ok: tuple[int, ...] = (0,)
) -> dict[str, object]:
    """The JSON object a rex command prints. An exit status outside ``ok`` is an error."""
    result = run(binary, args, env)
    command = f"rex {' '.join(args[:2])}"
    if result.returncode not in ok:
        said = (result.stderr or result.stdout).strip()[-OUTPUT_TAIL:]
        raise RexError(f"{command} exited {result.returncode}: {said}")
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise RexError(f"{command} did not print JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RexError(f"{command} printed JSON that is not an object")
    return payload
