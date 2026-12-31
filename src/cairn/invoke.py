"""``cairn invoke``: run Codex, Claude, Antigravity or Pi headlessly as a peer agent (plan Part B, Part D).

One invocation runs one round of one thread in the foreground; the host runs it
in the background and reads progress with ``cairn invoke status`` (D2), one line per
tool call with ``cairn invoke tail``, and blocks for the result line with
``cairn invoke wait``. The run
directory ``data_root/logs/invoke/<peer>/<thread_id>/`` holds ``thread.json``
(:class:`cairn.exchange.ThreadState`), and per round ``events-NN.jsonl`` (the raw
stdout tee), ``stderr-NN.log``, ``answer-NN.md`` and ``result-NN.json``.

Round lifecycle:

1. Resolve settings (CLI > recorded thread settings on resume > config policy),
   the caller session, the depth guard and the model self-check. A profile is a
   built-in (``review``, ``edit``, ``full``) or a config profile
   (``invoke.<peer>.profiles``: a base plus native ``extra_args``); a resume without
   ``--profile`` reuses the recorded base and args verbatim, never today's config.
   ``--endpoint`` runs the round on a model endpoint of ``invoke.endpoints`` in place
   of the peer's own service (:mod:`cairn.endpoints`): the peer must share a wire API
   with the endpoint, its adapter turns the endpoint into its CLI's flags and
   environment, cairn checks that the server answers, and the thread stays on that
   endpoint for every later round.
2. Take the per-thread lock (D19) without blocking; a second caller gets
   ``busy`` (exit 75) and nothing is spawned. The lock is held until the round,
   including the post-run pipeline, is finalised. A thread whose id is not known
   up front (a fresh Codex run, a fork) starts in ``pending-<uuid>/``, locked by
   that path; on ``thread_started`` the thread-id lock is taken, the directory
   is renamed to the thread id and the pending lock released. Codex's ``-o``
   file lives outside the run directory (``.answers/<uuid>.md``), so the rename
   never invalidates a path the peer holds; it moves to ``answer-NN.md`` once
   the peer has exited.
3. Spawn the peer in its own session with a scrubbed environment (D13) and its
   stdout written straight to ``events-NN.jsonl``, record runner and peer
   identities (pid plus start time, D21), and tail that file on one thread:
   parse, heartbeat, exchange refresh, the wall-clock and idle watchdogs, and
   SIGTERM/SIGINT forwarding. A runner that dies loses none of the stream.
4. Finalise the outcome, save the answer, then run the publication pipeline.
   A peer that reported success with an empty answer after refusing tool calls
   for want of a permission (headless agy) ends as ``denied`` (exit 2, retryable),
   whether the stream showed the refusal as a tool error or agy only counted it:
   the error names each refused call and the allow rule it needs. Then run
   (peer export, caller export, links, exchange document, index). Pipeline
   failures never change the outcome (D11); each step lands in the round's
   publication ledger (D24) so ``cairn invoke publish`` or the next
   ``cairn sync`` can finish it without running the peer again. A peer whose
   collection is not configured has no session to export or link, so those steps
   are not applicable to its rounds; with a known caller the exchange document
   still lands in the caller's folder.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import FrameType
from typing import Any

from . import errors
from .config import (
    BILLING_ROUTES,
    INVOKE_PEERS,
    NAME_RE,
    NAME_RULE,
    PROFILES,
    TEMPLATE_TOKEN_RE,
    BillingPolicy,
    CairnConfig,
    ConfigError,
    EndpointSpec,
    PeerPolicy,
    check_profile_args,
    get_config,
    key_variable,
    resolve_profile,
    state_home,
)
from .endpoints import (
    REFUSED,
    Redactor,
    describe_all,
    discover,
    endpoint_key,
    key_mark,
    matrix,
    mismatch,
    probe,
    resolve_model,
    target_for,
    wire_api,
)
from .exchange import ThreadState, billing_text, endpoint_text, invoke_root, write_exchange
from .harnesses import (
    ENDPOINT_KEY_ENV,
    EndpointRoute,
    EndpointRouter,
    EndpointTarget,
    Event,
    Harness,
    InvokeRequest,
    clip,
    detect_harness,
    get_harness,
    is_client_error,
)
from .harnesses.antigravity import (
    ANTIGRAVITY_MODES,
    COMMAND_TOOL,
    DENIED_ACTION_TOOLS,
    READ_TOOL,
    adc_token_check,
    add_dirs_from_extra,
    auth_failure,
    billing_env,
    billing_problem,
    billing_problems,
    command_verdict,
    observe_billing,
    read_verdict,
    resolved_project,
)
from .harnesses.claude import KEYCHAIN_GUIDANCE, keychain_failure
from .harnesses.codex import resume_warnings, split_profile_args
from .health import Health, classify, heartbeat, identity_alive, parse_iso, process_identity
from .matrix_tui.launcher import TuiUnavailable
from .matrix_tui.launcher import start as start_tui
from .multiplexers import PEER_SCRUB_ENV
from .mutations import invalid_owner_message, valid_owner
from .registry import BY_NAME, HARNESS_BY_NAME, HOST_NAMES
from .sources.loader import load_source
from .storage import atomic_write, lock_path, locked
from .timeutil import now_iso

# Exit codes (the contract the skills read).
# The directory under the cairn state home that holds the runnable copy of the matrix TUI.
TUI_STATE = "matrix-tui"

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_USAGE = 2
# A ``denied`` round shares the usage code: both mean "fix the invocation and run
# again" (here: add the allow rule the error names), and nothing the peer did stands.
EXIT_DENIED = 2
EXIT_BUSY = 75
EXIT_TIMEOUT = 124
EXIT_IDLE = 125
EXIT_CANCELLED = 130
# The cairn exit code an outcome carries wherever it is decided (the live runner,
# ``adopt``, ``tail`` before the runner has finalised). A ``failed`` round keeps the
# peer's own return code, which only the runner knows.
EXIT_BY_OUTCOME: dict[str, int] = {
    "succeeded": EXIT_OK,
    "denied": EXIT_DENIED,
    "timeout": EXIT_TIMEOUT,
    "idle_timeout": EXIT_IDLE,
    "cancelled": EXIT_CANCELLED,
}

# A prompt larger than this goes through the child's stdin (macOS ARG_MAX, D14).
STDIN_PROMPT_BYTES = 64_000
PROGRESS_CAP = 200
PROGRESS_CHARS = 200
STATE_WRITE_INTERVAL_S = 2.0
EXCHANGE_REFRESH_S = 30.0
TRANSCRIPT_POLL_S = 10.0
PUMP_POLL_S = 0.1
KILL_GRACE_S = 10.0
INDEX_LOCK_TIMEOUT_S = 60.0
INDEX_RETRY_INTERVAL_S = 1.0
STDERR_TAIL = 2000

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

PUBLICATION_STEPS = ("exported", "caller_exported", "linked", "exchange_written", "indexed")
_CALLER_REF = re.compile(rf"^({'|'.join(HOST_NAMES)}):\S+$")


class UsageError(Exception):
    """A request cairn refuses before spawning anything (exit 2).

    ``code`` names the failure in the error registry (``cairn errors CODE``).
    """

    def __init__(self, message: str = "", code: str = "INVOKE_USAGE") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _nn(number: int) -> str:
    return f"{number:02d}"


def _round_files(run_dir: Path, number: int) -> dict[str, Path]:
    nn = _nn(number)
    return {
        "events_path": run_dir / f"events-{nn}.jsonl",
        "stderr_path": run_dir / f"stderr-{nn}.log",
        "answer_path": run_dir / f"answer-{nn}.md",
        "result_path": run_dir / f"result-{nn}.json",
        "peer_log_path": run_dir / f"peer-{nn}.log",  # the peer's own log, when it writes one
    }


# The redactor of a round that ran with no endpoint key.
_NO_KEY = Redactor()

# Round files whose path is only recorded once the file exists.
_LATE_FILES = ("result_path", "peer_log_path")


def _stderr_tail(path: Path | None, redactor: Redactor) -> tuple[str, str]:
    """The end of a round's stderr, twice: as the peer wrote it (to classify the failure,
    never to record) and safe for a record. The read takes ``redactor.reach`` bytes more
    than the limit, and a read that began inside the file drops as many characters
    again from the safe text: the cut cannot leave the end of a key at its start."""
    if path is None:
        return "", ""
    extra = redactor.reach
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - STDERR_TAIL - extra)
            handle.seek(start)
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return "", ""
    safe = redactor.text(raw)
    if start > 0:
        safe = safe[extra:]
    return raw[-STDERR_TAIL:], safe[-STDERR_TAIL:]


def _read_text(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _store(config: CairnConfig, peer: str) -> Path | None:
    try:
        return config.collection(BY_NAME[peer].collection).require_store()
    except (ConfigError, KeyError):
        return None


def _transcript(config: CairnConfig, harness: Harness, state: ThreadState, round_: dict):
    store = _store(config, state.peer)
    if store is None or not state.thread_id:
        return None
    started = parse_iso(round_.get("started_at"))
    from datetime import datetime

    when = datetime.fromtimestamp(started).astimezone() if started else None
    try:
        return harness.transcript_path(store, state.thread_id, when)
    except OSError:
        return None


def _split_ref(ref: str) -> tuple[str, str]:
    source, native = ref.split(":", 1)
    return source, native


# ---------------------------------------------------------------------------
# Event replay (shared by the live pump, status and adoption)
# ---------------------------------------------------------------------------


class LineTail:
    """Complete lines from a growing byte stream.

    A partial line, including one that ends inside a multi-byte UTF-8 character,
    waits in the buffer for the rest; lines are only decoded once complete.
    """

    def __init__(self) -> None:
        self.buffer = b""

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buffer += chunk
        *lines, self.buffer = self.buffer.split(b"\n")
        return [line + b"\n" for line in lines]

    def flush(self) -> list[bytes]:
        """The final line when the stream ended without a trailing newline."""
        rest, self.buffer = self.buffer, b""
        return [rest + b"\n"] if rest.strip() else []


@dataclass
class Replay:
    """What a stream of normalised events says about a round so far."""

    thread_id: str | None = None
    progress: list[str] = field(default_factory=list)
    dropped: int = 0
    last_message: str | None = None
    done: Event | None = None
    last_event: str | None = None
    notices: list[str] = field(default_factory=list)
    # Structured facts a harness reports (antigravity today): every shell command
    # started, every path a write tool finished, every call the peer's CLI refused.
    commands: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)
    denied: list[dict] = field(default_factory=list)
    # Soft denials the peer's own log names (``Antigravity.soft_denials``), set by
    # whoever finalises the round; the stream shows no error for them.
    observed: list[dict] = field(default_factory=list)

    def add_progress(self, text: str) -> None:
        self.progress.append(clip(text, PROGRESS_CHARS))
        if len(self.progress) > PROGRESS_CAP:
            excess = len(self.progress) - PROGRESS_CAP
            del self.progress[:excess]
            self.dropped += excess

    def feed(self, events: list[Event]) -> None:
        for event in events:
            label = event.raw_type or event.kind
            detail = event.text or event.error or event.thread_id or ""
            self.last_event = clip(f"{label} {detail}".strip(), 160)
            if event.kind == "thread_started" and event.thread_id:
                self.thread_id = event.thread_id
            elif event.kind == "run_started":
                # The peer started the round's work again (a retry, a compaction): the
                # verdict and the answer of the run before it no longer stand.
                self.done = None
                self.last_message = None
            elif event.kind == "message" and event.text:
                self.last_message = event.text
                self.add_progress(f"message: {event.text}")
            elif event.kind == "progress" and event.text:
                self.add_progress(event.text)
            elif event.kind == "command" and event.text:
                self.commands.append(event.text)
                self.add_progress(f"run: {event.text}")
            elif event.kind == "file_written" and event.text:
                if event.text not in self.files_written:
                    self.files_written.append(event.text)
                self.add_progress(f"wrote: {event.text}")
            elif event.kind == "denied":
                tool = event.error or "tool"
                self.denied.append({"tool": tool, "target": event.text or ""})
                self.add_progress(f"denied: {tool} {event.text or ''}".rstrip())
            elif event.kind == "notice" and event.text:
                self.notices.append(clip(event.text, 500))
            elif event.kind == "done":
                self.done = event

    def refusals(self) -> list[dict]:
        """Every call the peer's CLI refused, from three sources merged in order: the
        stream's ``denied`` events (a ``run_command`` ended in state ``ERROR``), the
        soft denials ``observed`` in the peer's own log (a soft deny leaves no error in
        the stream; the harness joins the log's step numbers to their targets), and
        finally one targetless entry per action type agy counted in the result's
        ``denied_actions`` that the first two did not name. ``denied_actions`` counts
        action types, not calls, so the fallback never claims a call count."""
        merged: list[dict] = []
        for item in [*self.denied, *self.observed]:
            entry = {
                "tool": str(item.get("tool") or "tool"),
                "target": str(item.get("target") or ""),
            }
            if entry not in merged:
                merged.append(entry)
        named = {entry["tool"] for entry in merged}
        counted = ((self.done.usage if self.done else None) or {}).get("denied_actions") or []
        for kind in counted:
            tool = DENIED_ACTION_TOOLS.get(str(kind), str(kind))
            if tool not in named:
                merged.append({"tool": tool, "target": ""})
                named.add(tool)
        return merged


def replay_file(harness: Harness, path: Path, redactor: Redactor = _NO_KEY) -> Replay:
    """Re-parse an ``events-NN.jsonl`` tee with the peer's adapter. ``redactor`` takes
    the endpoint key out of each line before the adapter reads it, so nothing derived
    from the stream holds it; the tee itself is the peer's own output and is left as
    written."""
    replay = Replay()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            replay.feed(redactor.parse(harness.parse_event, line))
    return replay


# ---------------------------------------------------------------------------
# Locating threads
# ---------------------------------------------------------------------------


def iter_run_dirs(config: CairnConfig) -> Iterator[Path]:
    """Every run directory with a ``thread.json`` (never creates anything)."""
    root = invoke_root(config)
    for peer in INVOKE_PEERS:
        folder = root / peer
        if not folder.is_dir():
            continue
        for run_dir in sorted(folder.iterdir()):
            if run_dir.is_symlink() or not run_dir.is_dir():
                continue
            if (run_dir / "thread.json").is_file():
                yield run_dir


def locate(config: CairnConfig, thread_id: str, peer: str | None = None) -> Path:
    """The run directory for a thread id or unique prefix; ``LookupError`` otherwise."""
    if not thread_id or "/" in thread_id:
        raise LookupError(f"invalid thread id {thread_id!r}")
    matches = [
        run_dir
        for run_dir in iter_run_dirs(config)
        if not run_dir.name.startswith("pending-")
        and run_dir.name.startswith(thread_id)
        and (peer is None or run_dir.parent.name == peer)
    ]
    exact = [run_dir for run_dir in matches if run_dir.name == thread_id]
    if len(exact) == 1:
        return exact[0]
    if not matches:
        raise LookupError(f"no invoke thread {thread_id!r} under {invoke_root(config)}")
    if len(matches) > 1:
        names = ", ".join(f"{d.parent.name}:{d.name}" for d in matches)
        raise LookupError(f"ambiguous thread id {thread_id!r}; choose {names}")
    return matches[0]


# ---------------------------------------------------------------------------
# Thread lock
# ---------------------------------------------------------------------------


class ThreadLock:
    """A non-blocking per-thread flock that can be moved to the renamed directory."""

    def __init__(self) -> None:
        self._stack = contextlib.ExitStack()

    def acquire(self, run_dir: Path) -> None:
        """Take the lock for ``run_dir``; ``BlockingIOError`` when another holder has it."""
        stack = contextlib.ExitStack()
        stack.enter_context(locked(lock_path(run_dir, "thread"), blocking=False))
        previous, self._stack = self._stack, stack
        previous.close()

    def release(self) -> None:
        self._stack.close()


def _holder(state: ThreadState | None) -> dict:
    last = state.last_round if state else None
    if not last:
        return {}
    return {
        "round": last.get("round"),
        "runner_pid": last.get("runner_pid"),
        "runner_started": last.get("runner_started"),
        "started_at": last.get("started_at"),
    }


# ---------------------------------------------------------------------------
# Publication pipeline (B3, D24)
# ---------------------------------------------------------------------------


def _mark(round_: dict, step: str, error: str | None) -> None:
    publication = round_.setdefault("publication", {})
    pending = publication.setdefault("pending", {})
    if error is None:
        publication[step] = now_iso()
        pending.pop(step, None)
    else:
        publication.pop(step, None)
        pending[step] = clip(error, 1000)


def _collection_of(config: CairnConfig, path: Path) -> str | None:
    for name in config.collections:
        try:
            path.resolve().relative_to(config.output_dir(name).resolve())
        except ValueError:
            continue
        return name
    return None


def _touched_collections(config: CairnConfig, state: ThreadState) -> list[str]:
    names = {BY_NAME[state.peer].collection} if state.peer in BY_NAME else set()
    for round_ in state.rounds:
        caller = round_.get("caller_session")
        if caller:
            names.add(BY_NAME[_split_ref(caller)[0]].collection)
    if state.exchange_doc:
        found = _collection_of(config, Path(state.exchange_doc))
        if found:
            names.add(found)
    return sorted(name for name in names if name in config.collections)


def update_index(config: CairnConfig, collections: list[str], timeout_s: float) -> None:
    """``ensure_collection`` for each collection, then one ``qmd update``, under the
    QMD index lock taken without blocking and retried for up to ``timeout_s``."""
    from .procs import run_capped
    from .qmd import ensure_collection, list_collections, locked_index, record_update

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with locked_index(blocking=False):
                known = list_collections(config.qmd_binary)
                registered = set(known)
                for name in collections:
                    status = ensure_collection(
                        name,
                        config.output_dir(name),
                        config.qmd_binary,
                        known,
                        timeout=config.index.collection_timeout_s,
                    )
                    if status == "FAILED":
                        raise RuntimeError(f"qmd collection add failed for {name}")
                    if status in ("added", "exists"):
                        registered.add(name)
                started_ns = time.time_ns()
                result = run_capped(
                    [config.qmd_binary, "update"], timeout=config.index.update_timeout_s
                )
                if result.returncode:
                    raise RuntimeError(
                        f"qmd update failed: {(result.stderr or result.stdout)[-STDERR_TAIL:]}"
                    )
                record_update(started_ns, registered)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"index busy for {timeout_s:g}s (another cairn sync holds the QMD lock); "
                    "run 'cairn invoke publish' or the next 'cairn sync' indexes it"
                ) from None
            time.sleep(INDEX_RETRY_INTERVAL_S)


def _step_exported(config: CairnConfig, state: ThreadState, round_: dict) -> None:
    from .hooks import export_and_index

    if not state.thread_id:
        raise RuntimeError("no thread id was captured; nothing to export")
    harness = get_harness(state.peer)
    transcript = _transcript(config, harness, state, round_)
    if transcript is None:
        raise RuntimeError(f"no native transcript found for {state.peer}:{state.thread_id}")
    round_["transcript_path"] = str(transcript)
    document = export_and_index(
        config, state.peer, state.thread_id, str(transcript), update_index=False
    )
    state.peer_session_doc = str(document)
    round_["peer_session_doc"] = str(document)
    if state.owner:
        _set_owner(config, state)


def _set_owner(config: CairnConfig, state: ThreadState) -> None:
    """Write the thread's owner label into the peer session document's preserved tail."""
    from .mutations import set_owner

    assert state.thread_id is not None and state.owner is not None
    source = load_source(state.peer, config)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            written = set_owner(source.find_file, state.thread_id, state.owner)
    finally:
        source.flush_catalog()
    if not written:
        raise RuntimeError("owner not written on the peer document")


def _step_caller_exported(config: CairnConfig, state: ThreadState, round_: dict) -> None:
    from .hooks import export_and_index

    source, native = _split_ref(round_["caller_session"])
    document = export_and_index(config, source, native, None, update_index=False)
    round_["caller_session_doc"] = str(document)
    if state.caller_session == round_["caller_session"]:
        state.caller_session_doc = str(document)


def _step_linked(config: CairnConfig, state: ThreadState, round_: dict) -> None:
    from .mutations import add_link

    if not state.thread_id:
        raise RuntimeError("no thread id was captured; nothing to link")
    caller = round_["caller_session"]
    source, native = _split_ref(caller)
    peer_source = load_source(state.peer, config)
    caller_source = peer_source if source == state.peer else load_source(source, config)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            up = add_link(peer_source.find_file, state.thread_id, "parent", caller)
            down = add_link(
                caller_source.find_file, native, "child", f"{state.peer}:{state.thread_id}"
            )
    finally:
        peer_source.flush_catalog()
        if caller_source is not peer_source:
            caller_source.flush_catalog()
    if not (up and down):
        missing = [name for name, ok in (("peer", up), ("caller", down)) if not ok]
        raise RuntimeError(f"link not written on the {' and '.join(missing)} document")


def _step_exchange(config: CairnConfig, state: ThreadState, round_: dict) -> None:
    path = write_exchange(config, state, describe_folder=not round_.get("no_index", False))
    if path is None:
        raise RuntimeError("no anchor yet: neither the caller nor the peer document exists")
    round_["exchange_doc"] = str(path)


_STEP_FUNCTIONS = {
    "exported": _step_exported,
    "caller_exported": _step_caller_exported,
    "linked": _step_linked,
    "exchange_written": _step_exchange,
}


# The steps each step feeds. When a step completes (first run or a retry), the
# steps downstream of it are redone so they never describe stale upstream state:
# a late peer or caller export must be linked, re-anchor the exchange document
# and be indexed.
DOWNSTREAM: dict[str, tuple[str, ...]] = {
    "exported": ("linked", "exchange_written", "indexed"),
    "caller_exported": ("linked", "exchange_written", "indexed"),
    "linked": ("indexed",),
    "exchange_written": ("indexed",),
    "indexed": (),
}
NOT_ATTEMPTED = "not attempted yet"


def _exportable(config: CairnConfig, peer: str) -> bool:
    """Whether the peer's sessions can be exported: a registered source whose
    collection is configured with a store."""
    return peer in BY_NAME and _store(config, peer) is not None


def _applicable(config: CairnConfig, step: str, round_: dict, peer: str) -> bool:
    """Whether ``step`` applies to a round of ``peer``.

    A peer whose collection is not configured (or that has no source adapter) has
    no session document to export or link. Without a caller either, nothing anchors
    an exchange document and nothing lands in a collection, so only the answer is
    kept.
    """
    exportable = _exportable(config, peer)
    caller = bool(round_.get("caller_session"))
    if step == "exported":
        return exportable
    if step == "caller_exported":
        return caller
    if step == "linked":
        return exportable and caller
    return exportable or caller  # exchange_written, indexed


def applicable_steps(config: CairnConfig, round_: dict, peer: str) -> tuple[str, ...]:
    return tuple(step for step in PUBLICATION_STEPS if _applicable(config, step, round_, peer))


def init_ledger(config: CairnConfig, round_: dict, peer: str) -> None:
    """Record every applicable step without a completion timestamp as pending, so a
    runner killed between steps leaves an explicit to-do list behind."""
    publication = round_.setdefault("publication", {})
    pending = publication.setdefault("pending", {})
    for step in applicable_steps(config, round_, peer):
        if step not in publication:
            pending.setdefault(step, NOT_ATTEMPTED)


def pending_steps(config: CairnConfig, round_: dict, peer: str) -> tuple[str, ...]:
    """Applicable steps of a finished round that have no completion timestamp."""
    if not round_.get("finished_at"):
        return ()
    publication = round_.get("publication") or {}
    return tuple(step for step in applicable_steps(config, round_, peer) if step not in publication)


def publish_round(
    config: CairnConfig,
    state: ThreadState,
    round_: dict,
    *,
    steps: tuple[str, ...] | None = None,
    index: bool = True,
    warnings: list[str] | None = None,
) -> list[str]:
    """Run publication ``steps`` (default: every applicable step) for one finalised
    round, in dependency order, saving the ledger after each.

    A step that completes invalidates and redoes the steps downstream of it
    (:data:`DOWNSTREAM`). Failures are recorded as ``publication.pending.<step>`` and
    returned as warnings; they never raise and never touch the outcome (D11).
    """
    warnings = warnings if warnings is not None else []
    todo = set(applicable_steps(config, round_, state.peer) if steps is None else steps)
    init_ledger(config, round_, state.peer)
    for step in PUBLICATION_STEPS:
        if step not in todo or not _applicable(config, step, round_, state.peer):
            continue
        try:
            if step == "indexed":
                if not index:
                    raise RuntimeError(
                        "skipped (--no-index); run 'cairn invoke publish' or 'cairn sync'"
                    )
                update_index(
                    config, _touched_collections(config, state), timeout_s=INDEX_LOCK_TIMEOUT_S
                )
            else:
                _STEP_FUNCTIONS[step](config, state, round_)
        except Exception as exc:  # a publishing failure is data, never a crash
            _mark(round_, step, str(exc) or type(exc).__name__)
            warnings.append(f"{step}: {clip(str(exc), 500)}")
        else:
            _mark(round_, step, None)
            for later in DOWNSTREAM[step]:
                if _applicable(config, later, round_, state.peer) and later not in todo:
                    _mark(round_, later, f"redo after {step}")
                    todo.add(later)
        state.save()
    return warnings


# ---------------------------------------------------------------------------
# Finalising rounds
# ---------------------------------------------------------------------------


def _retryable(text: str) -> bool:
    return not is_client_error(text) and not keychain_failure(text)


def denied_outcome(replay: Replay) -> bool:
    """A peer that said "success" with an empty final answer after its CLI refused
    tool calls did nothing usable: the round is ``denied``, not ``succeeded``. The
    final answer is the peer's own response, not an earlier progress message. A
    refusal counts whether the stream showed it as a tool error or agy only counted
    it in ``denied_actions`` (a soft-denied read ends the turn with no error line)."""
    done = replay.done
    if not (done and done.status == "succeeded" and not done.text):
        return False
    return bool(replay.refusals())


def _soft_denials(harness: Harness, log_path: Path | None) -> list[dict]:
    """The soft denials a peer's own log names, for a harness that reads one (agy)."""
    observe = getattr(harness, "soft_denials", None)
    return list(observe(log_path)) if callable(observe) and log_path is not None else []


_AUTH_TEXT = re.compile(
    r"\b(authentication|unauthenticated|not logged in\w*|log in|login|credentials?|"
    r"invalid_grant|invalid_rapt|adc)\b",
    re.IGNORECASE,
)


def _auth_related(error: str) -> bool:
    """Whether a peer's own error text is about authentication (so agy's log may name
    the cause). Whole words only: "input token count", a path containing "auth" or
    "readconfig" are not."""
    return _AUTH_TEXT.search(error) is not None


def _round_log(round_: dict, files: dict[str, Path]) -> Path | None:
    """The peer's own log for a round, wherever it is now: ``peer-NN.log`` once the
    round is finished, else the pre-move ``log_target``; ``None`` without one."""
    if files["peer_log_path"].is_file():
        return files["peer_log_path"]
    target = round_.get("log_target")
    return Path(target) if target and Path(target).is_file() else None


def stream_outcome(replay: Replay) -> str | None:
    """The outcome the event stream alone supports: the final event's status, with a
    success that :func:`denied_outcome` rejects read as ``denied``. ``None`` without a
    final event. Readers that see the stream before the runner has finalised the
    round (``tail``, ``status``) use this, so they never report a dead round as
    ``succeeded``."""
    done = replay.done
    if done is None:
        return None
    if done.status == "succeeded" and denied_outcome(replay):
        return "denied"
    return done.status


def denial_lines(denied: list[dict], permissions: dict | None) -> list[str]:
    """One line per refused call: the command and the rule that would allow it, judged
    against the rules recorded for the round (so the advice matches what agy saw)."""
    allow = list((permissions or {}).get("allow") or [])
    deny = list((permissions or {}).get("deny") or [])
    ask = list((permissions or {}).get("ask") or [])
    lines = []
    for item in denied:
        tool, target = str(item.get("tool") or "tool"), str(item.get("target") or "")
        if tool == READ_TOOL and target:
            read = read_verdict(
                target,
                allow,
                deny,
                list((permissions or {}).get("roots") or []),
                list((permissions or {}).get("ask") or []),
            )
            if read["verdict"] == "denied":
                lines.append(f"`{target}` denied by {', '.join(read['denied_by'])}")
            elif read["verdict"] == "unmatched":
                lines.append(
                    f"`{target}` is outside the workspace: needs {', '.join(read['suggest'])} "
                    f"in permissions.allow, or --extra --add-dir {Path(target).parent} on the run"
                )
            else:
                lines.append(f"`{target}` (the recorded rules allow it; agy still refused it)")
            continue
        if tool != COMMAND_TOOL or not target:
            hint = f"needs a {tool} allow rule"
            if tool == READ_TOOL:
                hint = (
                    "a path outside the workspace: needs read_file(<absolute dir>) in "
                    "permissions.allow, or --extra --add-dir <dir> on the run"
                )
            lines.append(f"{tool} {target} ({hint})".replace("  ", " "))
            continue
        verdict = command_verdict(target, allow, deny, ask)
        if verdict["verdict"] == "denied":
            lines.append(f"`{target}` denied by {', '.join(verdict['denied_by'])}")
        elif verdict["verdict"] == "unmatched":
            lines.append(f"`{target}` needs {', '.join(verdict['suggest'])} in permissions.allow")
        else:
            lines.append(f"`{target}` (the recorded rules allow it; agy still refused it)")
    return lines


def denial_text(denied: list[dict], permissions: dict | None) -> str:
    path = (permissions or {}).get("path") or "agy's settings.json"
    shown = denial_lines(denied[:8], permissions)
    more = f" (+{len(denied) - 8} more)" if len(denied) > 8 else ""
    # Entries are distinct (tool, target) pairs, or an action type agy counted with no
    # target: never an exact count of calls. The remedy follows the verdicts: a rule
    # covers a refusal (review it) or nothing does (add one); a mixed set needs both.
    kinds = _refusal_kinds(denied, permissions)
    remedies = []
    if "denied" in kinds:
        remedies.append(f"review the deny and ask rules in {path}")
    if kinds - {"denied"}:
        remedies.append(
            f"add the missing rule to permissions.allow in {path} (or run 'cairn hook "
            "install --harness antigravity --grant-commands' for cairn's defaults)"
        )
    remedy = " and ".join(remedies)
    remedy = remedy[:1].upper() + remedy[1:]  # not capitalize(): it lowercases the path
    return f"agy auto-denied {len(denied)} distinct refusal(s){more}: {'; '.join(shown)}. {remedy}, then resume"


def _refusal_kinds(denied: list[dict], permissions: dict | None) -> set[str]:
    """The verdict of each refusal against the recorded rules: ``denied`` (a deny or
    ask rule covers it), ``unmatched`` (no rule does) or ``allowed`` (agy refused it
    anyway)."""
    rules = permissions or {}
    allow, deny = list(rules.get("allow") or []), list(rules.get("deny") or [])
    ask, roots = list(rules.get("ask") or []), list(rules.get("roots") or [])
    kinds: set[str] = set()
    for item in denied:
        tool, target = str(item.get("tool") or ""), str(item.get("target") or "")
        if tool == COMMAND_TOOL and target:
            kinds.add(command_verdict(target, allow, deny, ask)["verdict"])
        elif tool == READ_TOOL and target:
            kinds.add(read_verdict(target, allow, deny, roots, ask)["verdict"])
        else:
            kinds.add("unmatched")
    return kinds


def permissions_note(previous: dict | None, current: dict, denied_before: list[dict]) -> str | None:
    """What the resumed peer must know about its shell permissions: the rules added or
    removed since its last round, and the verdict on each command it was refused then.
    ``None`` when nothing changed and nothing was refused."""
    prev_allow = set((previous or {}).get("allow") or [])
    prev_deny = set((previous or {}).get("deny") or [])
    prev_ask = set((previous or {}).get("ask") or [])
    cur_allow, cur_deny = set(current.get("allow") or []), set(current.get("deny") or [])
    cur_ask = set(current.get("ask") or [])
    changes = [
        ("newly allowed", sorted(cur_allow - prev_allow)),
        ("no longer allowed", sorted(prev_allow - cur_allow)),
        ("newly denied", sorted(cur_deny - prev_deny)),
        ("no longer denied", sorted(prev_deny - cur_deny)),
        ("newly asked (a refusal when headless)", sorted(cur_ask - prev_ask)),
        ("no longer asked", sorted(prev_ask - cur_ask)),
    ]
    if previous is None:
        changes = []  # a first round has nothing to diff against
    if not any(rules for _, rules in changes) and not denied_before:
        return None
    lines = ["[cairn invoke] Shell permissions since your previous round:"]
    for label, rules in changes:
        if rules:
            lines.append(f"- {label}: {', '.join(rules)}")
    roots = list(current.get("roots") or [])
    ask = list(current.get("ask") or [])
    for item in denied_before:
        tool, target = str(item.get("tool") or "tool"), str(item.get("target") or "")
        if tool == READ_TOOL and target:
            read = read_verdict(target, sorted(cur_allow), sorted(cur_deny), roots, ask)
            if read["verdict"] == "allowed":
                lines.append(
                    f"- previously refused read_file `{target}`: now readable ({read['allowed_by']})"
                )
            elif read["verdict"] == "denied":
                lines.append(
                    f"- previously refused read_file `{target}`: still denied by "
                    f"{', '.join(read['denied_by'])}; do not retry it"
                )
            else:
                lines.append(
                    f"- previously refused read_file `{target}`: still outside the workspace "
                    "with no read_file rule; do not retry it, ask for its text instead"
                )
            continue
        if tool != COMMAND_TOOL or not target:
            lines.append(f"- previously refused: {tool} {target}; it stays refused".rstrip())
            continue
        verdict = command_verdict(target, sorted(cur_allow), sorted(cur_deny), sorted(cur_ask))
        if verdict["verdict"] == "allowed":
            lines.append(f"- previously refused `{target}`: now allowed")
        elif verdict["verdict"] == "denied":
            lines.append(
                f"- previously refused `{target}`: still denied by "
                f"{', '.join(verdict['denied_by'])}; do not retry it"
            )
        else:
            lines.append(
                f"- previously refused `{target}`: still has no allow rule; do not retry it"
            )
    lines.append(
        "Run only commands the rules allow. A refused call is never retried by rephrasing it."
    )
    return "\n".join(lines)


def _finish(
    config: CairnConfig,
    state: ThreadState,
    round_: dict,
    *,
    outcome: str,
    exit_code: int | None,
    replay: Replay,
    duration_s: float,
    error: str | None,
    retryable: bool | None,
) -> None:
    files = _round_files(state.path.parent if state.path else Path("."), int(round_["round"]))
    answer_path = files["answer_path"]
    target = Path(round_["answer_target"]) if round_.get("answer_target") else None
    if target is not None and target.is_file():
        os.replace(target, answer_path)  # the peer has exited: its -o file is final
    log_target = Path(round_["log_target"]) if round_.get("log_target") else None
    if log_target is not None and log_target.is_file():
        os.replace(log_target, files["peer_log_path"])  # same reason: written outside the run dir
        round_["peer_log_path"] = str(files["peer_log_path"])
    billing = round_.get("billing")
    if isinstance(billing, dict) and round_.get("peer_log_path"):
        billing["observed"] = observe_billing(Path(round_["peer_log_path"]))
        billing["problem"] = billing_problem(
            str(billing.get("route")), billing.get("project"), billing["observed"]
        )
        failure = auth_failure(billing["observed"]) if outcome == "failed" else None
        if failure is not None and (error is None or _auth_related(error)):
            # agy's own log names the cause ("authentication required" on stderr does
            # not): a rejected credential needs a login, a transport failure a retry.
            # A failure that is not about authentication keeps its own error.
            error, retryable = failure
    # This is the one place a round's answer and error become records, for a live
    # runner and for an adopted round. The answer file a peer wrote itself loses the
    # endpoint key here (or is withheld by a finisher that cannot read the key, and the
    # round then says so). The error was built from parts that are already safe.
    redactor = _redactor(round_)
    if redactor.note:
        round_["redaction"] = redactor.note
    written = _read_text(answer_path).strip()
    answer = redactor.text(written)
    error = redactor.sweep(error) if error else error
    done = replay.done
    if target is None or not answer:
        # Only Codex writes an answer file (-o); the others end with the answer in
        # their final event, else the last message stands in. A denied round has no
        # answer by definition: an earlier progress message must not pose as one.
        answer = (done.text if done and done.text else None) or replay.last_message or ""
        if outcome == "denied":
            answer = ""
    if answer and answer != written:
        atomic_write(answer_path, answer + "\n")
    harness = get_harness(state.peer)
    reports_files = bool(getattr(harness, "reports_files", False))
    round_.update(
        finished_at=now_iso(),
        outcome=outcome,
        exit_code=exit_code,
        duration_s=round(duration_s, 3),
        last_message=answer or None,
        progress=list(replay.progress),
        progress_dropped=replay.dropped,
        last_event=replay.last_event,
        usage=done.usage if done else None,
        files_written=list(replay.files_written) if reports_files else None,
        denied=replay.refusals(),
        error=error,
        retryable=retryable,
        events_path=str(files["events_path"]),
        stderr_path=str(files["stderr_path"]),
        answer_path=str(answer_path) if answer_path.exists() else None,
    )
    _mark(round_, "answer_saved", None)
    init_ledger(config, round_, state.peer)


def adopt(config: CairnConfig, state: ThreadState, round_: dict, *, outcome: str | None = None):
    """Finalise a round whose runner and peer are both gone, from the run directory.

    The last ``done`` event decides the outcome (``aborted`` without one, ``unknown``
    when the events file cannot be read) unless ``outcome`` overrides it (cancel).
    Then the publication steps run. Returns the round.
    """
    harness = get_harness(state.peer)
    files = _round_files(state.path.parent if state.path else Path("."), int(round_["round"]))
    redactor = _redactor(round_)
    try:
        replay = replay_file(harness, files["events_path"], redactor)
        replay.observed = _soft_denials(harness, _round_log(round_, files))
        derived = stream_outcome(replay) or "aborted"
    except OSError:
        replay, derived = Replay(), "unknown"
    final = outcome or derived
    started = parse_iso(round_.get("started_at")) or time.time()
    try:
        ended = files["events_path"].stat().st_mtime
    except OSError:
        ended = time.time()
    stderr, shown = _stderr_tail(files["stderr_path"], redactor)
    error = None
    if final != "succeeded":
        error = (replay.done.error if replay.done else None) or shown.strip() or None
        if final == "aborted":
            error = error or "the runner died and the stream has no final event"
        if final == "denied":
            error = denial_text(replay.refusals(), round_.get("permissions"))
    text = f"{stderr}\n{error or ''}"
    retryable = final == "denied" or (final != "cancelled" and _retryable(text))
    if keychain_failure(text):
        error = KEYCHAIN_GUIDANCE
    round_["adopted_at"] = now_iso()
    _finish(
        config,
        state,
        round_,
        outcome=final,
        exit_code=EXIT_BY_OUTCOME.get(final),  # a failed peer's own code is unknown
        replay=replay,
        duration_s=max(0.0, ended - started),
        error=error,
        retryable=retryable,
    )
    state.save()
    publish_round(config, state, round_, index=not round_.get("no_index", False))
    return round_


# ---------------------------------------------------------------------------
# Observation (status, agents)
# ---------------------------------------------------------------------------


@dataclass
class Observation:
    state: ThreadState
    round_: dict | None
    health: Health
    runner_alive: bool
    peer_alive: bool
    replay: Replay
    heartbeat_age_s: float | None
    elapsed_s: float | None
    budget_s: int | None
    last_event: str | None
    # Why the text of the peer is withheld in this view (``Redactor.note``), else None.
    redaction: str | None

    def progress(self) -> tuple[list[str], int]:
        """The progress bullets to show and how many older ones were dropped. A finished
        round's record is authoritative: its finisher held the endpoint key, and this
        reader might not."""
        round_ = self.round_ or {}
        if round_.get("finished_at") and round_.get("progress") is not None:
            return list(round_["progress"]), int(round_.get("progress_dropped") or 0)
        if self.replay.progress:
            return self.replay.progress, self.replay.dropped
        return list(round_.get("progress") or []), 0


def observe(config: CairnConfig, run_dir: Path, *, settle: bool = True) -> Observation:
    """The three health axes of a thread's last round.

    With ``settle``, a round whose runner and peer are both gone is adopted and
    finalised first (taking the thread lock without blocking; a busy lock means
    another reader is already doing it).
    """
    state = ThreadState.load(run_dir / "thread.json")
    harness = get_harness(state.peer)
    policy = config.invoke.for_peer(state.peer)
    round_ = state.last_round
    if round_ is None:
        health = Health("pending", "none", None, None)
        return Observation(
            state, None, health, False, False, Replay(), None, None, None, None, None
        )
    runner_alive = identity_alive(round_.get("runner_pid"), round_.get("runner_started"))
    peer_alive = identity_alive(round_.get("peer_pid"), round_.get("peer_started"))
    if settle and not round_.get("finished_at") and not runner_alive and not peer_alive:
        lock = ThreadLock()
        try:
            lock.acquire(run_dir)
        except BlockingIOError:
            pass
        else:
            try:
                state = ThreadState.load(run_dir / "thread.json")
                round_ = state.last_round or round_
                if not round_.get("finished_at"):
                    adopt(config, state, round_)
            finally:
                lock.release()
    files = _round_files(run_dir, int(round_["round"]))
    redactor = _redactor(round_)
    try:
        replay = replay_file(harness, files["events_path"], redactor)
        replay.observed = _soft_denials(harness, _round_log(round_, files))
    except OSError:
        replay = Replay()
    transcript = _transcript(config, harness, state, round_)
    # A finished round's record is what its finisher wrote, with the key it could read.
    # This reader's replay comes second there, and first for a round still running.
    last = (round_.get("last_event"), replay.last_event)
    if not round_.get("finished_at"):
        last = last[::-1]
    beat = heartbeat(
        files["events_path"],
        transcript,
        round_.get("heartbeat_at"),
        last[0] or last[1],
    )
    now = time.time()
    health = classify(
        round_,
        now,
        policy,
        runner_alive=runner_alive,
        peer_alive=peer_alive,
        heartbeat_at=beat.latest,
        done_status=stream_outcome(replay),
    )
    started = parse_iso(round_.get("started_at"))
    finished = parse_iso(round_.get("finished_at"))
    elapsed = ((finished or now) - started) if started else None
    return Observation(
        state=state,
        round_=round_,
        health=health,
        runner_alive=runner_alive,
        peer_alive=peer_alive,
        replay=replay,
        heartbeat_age_s=(now - beat.latest) if beat.latest else None,
        elapsed_s=elapsed,
        budget_s=round_.get("timeout_s"),
        last_event=beat.last_event,
        redaction=round_.get("redaction") if round_.get("finished_at") else redactor.note,
    )


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def health_line(obs: Observation) -> str:
    health = obs.health
    execution = health.execution
    if health.outcome and execution in ("exited", "unknown"):
        execution = f"{execution} ({health.outcome})"
    activity = health.activity
    age = obs.heartbeat_age_s if activity == "none" else health.activity_age_s
    elapsed = int((obs.elapsed_s or 0) // 60)
    budget = int((obs.budget_s or 0) // 60)
    return (
        f"{execution}, {activity} for {_age(age)} (last: {obs.last_event or 'none'}), "
        f"runner {'alive' if obs.runner_alive else 'gone'}, "
        f"peer {'alive' if obs.peer_alive else 'gone'}, elapsed {elapsed}m of {budget}m"
    )


def observation_json(obs: Observation) -> dict:
    round_ = obs.round_ or {}
    progress, _dropped = obs.progress()
    return {
        "peer": obs.state.peer,
        "thread_id": obs.state.thread_id,
        "round": round_.get("round"),
        "execution": obs.health.execution,
        "activity": obs.health.activity,
        "activity_age_s": obs.health.activity_age_s,
        "outcome": obs.health.outcome,
        "elapsed_s": obs.elapsed_s,
        "budget_s": obs.budget_s,
        "runner_alive": obs.runner_alive,
        "peer_alive": obs.peer_alive,
        "last_event": obs.last_event,
        "progress": progress,
        # A finished round's record is authoritative, ``None`` included: a denied
        # round has no answer, however many progress messages the stream holds; the
        # same holds for a stream classified denied before anyone finalised it.
        "last_message": round_.get("last_message")
        if round_.get("finished_at")
        else (None if obs.health.outcome == "denied" else obs.replay.last_message),
        "files_written": round_.get("files_written")
        if round_.get("finished_at")
        else (obs.replay.files_written or None),
        "denied": (round_.get("denied") or [])
        if round_.get("finished_at")
        else obs.replay.refusals(),
        "billing": round_.get("billing"),
        "endpoint": round_.get("endpoint"),
        "redaction": obs.redaction,
        "publication": round_.get("publication") or {},
        "events_path": round_.get("events_path"),
        "transcript_path": round_.get("transcript_path"),
        "exchange_doc": obs.state.exchange_doc,
        "run_dir": str(obs.state.path.parent) if obs.state.path else None,
    }


# ---------------------------------------------------------------------------
# The result line
# ---------------------------------------------------------------------------


def round_result(
    peer: str,
    state: ThreadState | None,
    round_: dict,
    run_dir: Path | None,
    warnings: list[str],
    **extra: Any,
) -> dict:
    """The one-line JSON contract for a round (the runner's stdout, ``result-NN.json``
    and ``cairn invoke wait``). ``status`` defaults to the round's outcome."""
    files = _round_files(run_dir, int(round_["round"])) if round_ and run_dir else {}
    publication = round_.get("publication") or {}
    result = {
        "status": round_.get("outcome"),
        "outcome": round_.get("outcome"),
        "peer": peer,
        "thread_id": state.thread_id if state else None,
        "round": round_.get("round"),
        "model": round_.get("model"),
        "effort": round_.get("effort"),
        "profile": round_.get("profile"),
        "native_policy": round_.get("native_policy"),
        "cwd": state.cwd if state else None,
        "caller": round_.get("caller_session"),
        "owner": round_.get("owner"),
        "duration_s": round_.get("duration_s"),
        "exit_code": round_.get("exit_code"),
        "events_path": str(files["events_path"]) if files else None,
        "stderr_path": str(files["stderr_path"]) if files else None,
        "answer_path": round_.get("answer_path"),
        "transcript_path": round_.get("transcript_path"),
        "exchange_doc": state.exchange_doc if state else None,
        "peer_session_doc": round_.get("peer_session_doc"),
        "caller_session_doc": round_.get("caller_session_doc"),
        "last_message": round_.get("last_message"),
        "files_written": round_.get("files_written"),
        "denied": round_.get("denied") or [],
        "usage": round_.get("usage"),
        "billing": round_.get("billing"),
        "endpoint": round_.get("endpoint"),
        "redaction": round_.get("redaction"),
        "indexed": "indexed" in publication,
        "publication": publication,
        "error": round_.get("error"),
        "retryable": round_.get("retryable"),
        "warnings": warnings,
    }
    result.update(extra)
    # A round that did not succeed names its registry code; 'retryable' and 'error'
    # stay the round's own values.
    code = errors.outcome_code(str(result["status"]))
    if code is not None:
        thread_id = state.thread_id if state else None
        result = errors.tag(result, code, thread_id=thread_id, peer=peer)
    return result


# ---------------------------------------------------------------------------
# The runner
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    """A round's resolved settings. ``profile`` is the name as given (for records);
    ``profile_base`` is the built-in it maps to, and ``profile_args`` the config
    profile's native args, ``None`` for a built-in profile."""

    model: str | None
    effort: str | None
    profile: str
    native_policy: tuple[str, ...]
    cwd: Path
    timeout_s: int
    idle_timeout_s: int
    fast: bool
    output_schema: Path | None
    extra: tuple[str, ...]
    profile_base: str = "review"
    profile_args: tuple[str, ...] | None = None


def _read_prompt(args: argparse.Namespace) -> str:
    if args.prompt is not None:
        text = sys.stdin.read() if args.prompt == "-" else args.prompt
    elif args.prompt_file == "-":
        text = sys.stdin.read()
    else:
        try:
            text = Path(args.prompt_file).read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"cannot read --prompt-file: {exc}") from exc
    if not text.strip():
        raise UsageError("the prompt is empty")
    return text


def preamble(
    peer: str, caller: str | None, number: int, timeout_s: int, owner: str | None = None
) -> str:
    """The identity and budget preamble prepended to every prompt (D16). With no
    caller, an owner label (``routine:daily``) names who invoked the peer."""
    who = f"{_split_ref(caller)[0]} session {caller}" if caller else owner or "an operator"
    return (
        f"[cairn invoke] You are {peer} being invoked by {who} via cairn (round {number}). "
        f"Reply budget: {timeout_s // 60} minutes of wall-clock time; the run is killed after "
        "that. Work autonomously; nobody can answer questions mid-run. Write your complete "
        "final answer as your last message. If asked for a verdict, end with one line: "
        "VERDICT: <accept|reject|unresolved> - <reason>."
    )


def resolve_caller(parent: str | None) -> tuple[str | None, list[str]]:
    """The calling session as ``source:id``: ``--parent``, else the detected host."""
    if parent:
        if not _CALLER_REF.match(parent):
            raise UsageError(f"--parent must look like claude:<id> or codex:<id>, got {parent!r}")
        return parent, []
    try:
        name = detect_harness()
        native = get_harness(name).current_id() if name else None
    except ValueError as exc:
        return None, [f"caller unknown: {exc}"]
    if name and native:
        return f"{name}:{native}", []
    return None, ["caller unknown: no single host session detected; pass --parent SOURCE:ID"]


def _open_private(path: Path) -> Any:
    """Open a file for a peer's stream, readable by its owner only: a peer can print a
    credential, and the stream is kept as the peer wrote it."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "ab")


def _engine_owned(name: str) -> bool:
    """Whether the engine removes or sets the variable ``name`` for every peer."""
    return (
        name in SCRUBBED_ENV
        or name.endswith("PLUGIN_ROOT")
        or name in (DEPTH_ENV, CALLER_ENV, ENDPOINT_KEY_ENV, ENDPOINT_VARS_ENV)
    )


def scrubbed_env(depth: int, caller: str | None) -> dict[str, str]:
    """The environment a peer starts from: the caller's, without its identity hints and
    without what an endpoint round of the caller set (:data:`ENDPOINT_VARS_ENV`)."""
    inherited = {name for name in os.environ.get(ENDPOINT_VARS_ENV, "").split(",") if name}
    env = {
        key: value
        for key, value in os.environ.items()
        if not _engine_owned(key) and key not in inherited
    }
    env[DEPTH_ENV] = str(depth + 1)
    env[CALLER_ENV] = caller or "unknown"
    return env


@dataclass(frozen=True)
class EndpointBinding:
    """A round's model endpoint, fully resolved: the config entry, the target for this
    peer, and the adapter's route to it. A round has one or none, never a part."""

    spec: EndpointSpec
    target: EndpointTarget
    route: EndpointRoute

    @property
    def record(self) -> dict:
        """What a round keeps of it: the name, the wire API, the URL, and the name of the
        variable that held the key (so a later reader can still redact). Never the key:
        for a key, a check value that tells a reader when its variable holds another."""
        kept = {
            "name": self.target.name,
            "api": self.target.api,
            "url": self.target.url,
            "key_env": self.spec.api_key_env,
        }
        if self.spec.api_key_env:
            kept["key_check"] = key_mark(self.target.key)
        return kept

    def apply(self, env: dict[str, str]) -> dict[str, str]:
        """``env`` with the endpoint's variables, the key and the route's variables,
        and the list of their names for a nested round to drop."""
        added = {**self.spec.env, ENDPOINT_KEY_ENV: self.target.key, **self.route.env}
        return {**env, **added, ENDPOINT_VARS_ENV: ",".join(sorted(added))}


def _redactor(round_: dict) -> Redactor:
    """What this process does about the key of the endpoint a round ran on, for every
    text it reads back from the peer's output. The round names the key variable and
    holds a check value of the key, so this works after the endpoint left the config. A
    process whose variable does not hold that key withholds the text
    (:class:`cairn.endpoints.Redactor`)."""
    endpoint = round_.get("endpoint") or {}
    return Redactor.of(endpoint.get("key_env"), os.environ, endpoint.get("key_check"))


def _positive(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


class Runner:
    """One round of one thread, from lock to result."""

    def __init__(self, config: CairnConfig, peer: str, args: argparse.Namespace) -> None:
        self.config = config
        self.peer = peer
        self.args = args
        self.harness = get_harness(peer)
        self.policy: PeerPolicy = config.invoke.for_peer(peer)
        self.warnings: list[str] = []
        self.lock = ThreadLock()
        self.cancel_requested = False
        self.state: ThreadState
        self.round: dict
        self.run_dir: Path
        self.thread_id: str | None = None
        self.billing: BillingPolicy | None = None
        self.endpoint: EndpointSpec | None = None
        self.binding: EndpointBinding | None = None
        # The peer's environment before the round adds to it. Set once in run(); the
        # endpoint key, the redirect warning and the spawn all read this one, never the
        # caller's raw environment.
        self.env: dict[str, str] = {}

    # ---- settings -------------------------------------------------------

    def _native(self) -> tuple[str, ...]:
        sandbox = getattr(self.args, "sandbox", None)
        permission_mode = getattr(self.args, "permission_mode", None)
        mode = getattr(self.args, "mode", None)
        if self.peer == "codex" and sandbox:
            return ("-s", str(sandbox))
        if self.peer == "claude" and permission_mode:
            return ("--permission-mode", str(permission_mode))
        if self.peer == "antigravity" and mode:
            return ("--mode", str(mode))
        return ()

    def _billing(self) -> BillingPolicy | None:
        """The billing route for this round: ``--billing`` over the config's, antigravity
        only. A route is a runtime choice, so a resume takes today's, not the recorded one."""
        if self.policy.billing is None:
            return None
        route = getattr(self.args, "billing", None)
        return replace(self.policy.billing, route=route) if route else self.policy.billing

    def _endpoint(self, recorded: ThreadState | None) -> EndpointSpec | None:
        """The model endpoint of this round, or ``None`` for the peer's own service.

        A fresh thread takes ``--endpoint``. A resumed or forked thread stays where it
        started: its history was written by that model, and sending it to another
        service is a decision nobody made.
        """
        asked = getattr(self.args, "endpoint", None)
        name = asked
        if recorded is not None:
            if asked is not None and asked != recorded.endpoint:
                home = (
                    f"endpoint {recorded.endpoint!r}"
                    if recorded.endpoint
                    else f"{self.peer}'s own service"
                )
                raise UsageError(
                    f"thread {recorded.thread_id} runs on {home}; a thread stays on the "
                    "service it started on (omit --endpoint, or start a new thread)"
                )
            name = recorded.endpoint
            ran_on = (recorded.last_round or {}).get("endpoint")
            if name is None and isinstance(ran_on, dict) and ran_on.get("name"):
                raise UsageError(
                    f"the record of thread {recorded.thread_id} names no endpoint, but its "
                    f"last round ran on {ran_on['name']!r}; it is not continued on another "
                    "service. Start a new thread"
                )
        if name is None:
            return None
        spec = self.config.invoke.endpoints.get(name)
        if spec is None:
            known = ", ".join(sorted(self.config.invoke.endpoints)) or "none"
            raise UsageError(
                f"unknown endpoint {name!r}; configured: {known} "
                f"(add invoke.endpoints.{name} to the config)"
            )
        # Said here, before the model and the profile are looked at: a peer that cannot
        # use the endpoint at all needs no other message.
        if wire_api(self.peer, spec) is None:
            raise UsageError(mismatch(self.peer, spec))
        if self.args.fast:
            raise UsageError("--fast is a tier of Codex's own service; drop it with --endpoint")
        return spec

    def _check_cap(
        self,
        endpoint: EndpointSpec,
        profile: str,
        base: str,
        native: tuple[str, ...],
        profile_args: tuple[str, ...] | None,
    ) -> None:
        """Refuse a round whose flags go past what an endpoint round may carry.

        ``--extra`` is refused on every endpoint round: raw native flags can name
        another provider, model or session, so the round would run elsewhere than its
        record says, and no profile gives that right. A profile above ``max_profile``
        is refused. Below ``full`` a round takes a built-in profile only: a native
        permission flag and a config profile's own args can each widen what the peer
        may do, and the cap cannot bound what it cannot read.
        """
        cap = endpoint.max_profile
        allowed = ", ".join(PROFILES[: PROFILES.index(cap) + 1])
        if self.args.extra:
            raise UsageError(
                f"--extra is not taken on an endpoint: native flags can send the round to "
                f"another server than {endpoint.name}. Use --profile ({allowed}) and --model"
            )
        if PROFILES.index(base) > PROFILES.index(cap):
            raise UsageError(
                f"profile {profile!r} is above max_profile {cap!r} of endpoint "
                f"{endpoint.name}; choose {allowed}, or raise "
                f"invoke.endpoints.{endpoint.name}.max_profile"
            )
        if cap == PROFILES[-1]:
            return
        unbounded = (
            (" ".join(native), native),
            (f"the config profile {profile!r} (its extra_args)", profile_args),
        )
        for label, given in unbounded:
            if given:
                raise UsageError(
                    f"{label} passes native flags that max_profile {cap!r} of endpoint "
                    f"{endpoint.name} cannot bound; use a built-in profile ({allowed}) with "
                    f"no native flags, or raise invoke.endpoints.{endpoint.name}.max_profile "
                    "to full"
                )

    def _bind(
        self,
        endpoint: EndpointSpec,
        model: str,
        effort: str | None,
        recorded: ThreadState | None,
    ) -> None:
        """Resolve ``endpoint`` for this peer, check that its server answers, and ask
        the adapter for the route to it (``self.binding``)."""
        try:
            target = target_for(self.peer, endpoint, model, self.env)
        except ValueError as exc:
            raise UsageError(str(exc)) from None
        self._check_destination(target, recorded)
        if not self.args.skip_self_check:
            problem = probe(target.url)
            if problem:
                hint = f"; {endpoint.hint}" if endpoint.hint else ""
                raise UsageError(
                    f"endpoint {endpoint.name} is not reachable: {problem}{hint}",
                    code="INVOKE_ENDPOINT_UNREACHABLE",
                )
        if not isinstance(self.harness, EndpointRouter):
            raise RuntimeError(
                f"the registry row of {self.peer} names endpoint_apis, but its adapter has "
                "no endpoint_route"
            )
        if effort and self.harness.efforts and effort not in self.harness.efforts:
            raise UsageError(
                f"effort {effort!r} is not a value {self.peer} takes; supported: "
                f"{', '.join(self.harness.efforts)}"
            )
        try:
            route = self.harness.endpoint_route(target)
        except ValueError as exc:
            raise UsageError(f"endpoint {endpoint.name}: {exc}") from None
        clash = sorted(name for name in endpoint.env if name in route.env or _engine_owned(name))
        if clash:
            raise UsageError(
                f"invoke.endpoints.{endpoint.name}.env sets {', '.join(clash)}, which cairn "
                f"or the {self.peer} route to an endpoint sets itself; remove it from env"
            )
        self.binding = EndpointBinding(endpoint, target, route)

    def _check_destination(self, target: EndpointTarget, recorded: ThreadState | None) -> None:
        """Refuse to continue a thread on another server than its last round used, unless
        ``--endpoint`` names the endpoint again. The config can move an endpoint to a new
        URL between rounds; the thread's history then goes to a server nobody chose for
        it, so the move needs one explicit yes."""
        if recorded is None or not recorded.rounds or getattr(self.args, "endpoint", None):
            return
        last = (recorded.last_round or {}).get("endpoint")
        before = (last.get("api"), last.get("url")) if isinstance(last, dict) else (None, None)
        if before == (target.api, target.url):
            return
        used = f"{before[0]} at {before[1]}" if before[1] else "a server its record does not name"
        raise UsageError(
            f"endpoint {target.name} now resolves to {target.api} at {target.url}; the "
            f"last round of this thread used {used}. Pass --endpoint {target.name} to "
            "continue it there, or start a new thread"
        )

    def _warn_redirected(self) -> None:
        """Warn when a round on the peer's own service starts in an environment that
        sends its CLI to another server: the round runs there, and its record cannot
        say so."""
        if not isinstance(self.harness, EndpointRouter):
            return
        found = [name for name in self.harness.redirect_env if self.env.get(name)]
        if found:
            self.warnings.append(
                f"{', '.join(found)} is set in this environment, so {self.peer} may run on "
                "another server than its own service; this round records no endpoint. "
                "Use --endpoint to choose and record one"
            )

    def _resume_command(self, thread_id: str) -> str:
        """How a person continues the thread. A native resume of a thread on an endpoint
        would move its history to the peer's own service, so that thread gets the
        cairn command."""
        if self.endpoint is not None:
            return f"cairn invoke {self.peer} --resume {thread_id} --prompt '...'"
        return " ".join(self.harness.resume(thread_id))

    def _resolve_profile(self, name: str) -> tuple[str, tuple[str, ...] | None]:
        """``(base, args)`` for profile ``name`` from today's config; ``args`` is
        ``None`` for a built-in. Applies ``--profile-args-file`` and refuses a config
        profile whose args still hold template tokens."""
        args_file = getattr(self.args, "profile_args_file", None)
        try:
            base, extra = resolve_profile(self.policy, name, peer=self.peer)
        except ConfigError as exc:
            raise UsageError(str(exc)) from None
        if name in PROFILES:
            if args_file:
                raise UsageError(
                    f"--profile-args-file needs --profile naming a config profile of {self.peer}"
                )
            return base, None
        if args_file:
            if not self.args.profile:
                raise UsageError(
                    f"--profile-args-file needs --profile naming a config profile of {self.peer}"
                )
            return base, self._read_profile_args(args_file, base)
        tokens = list(
            dict.fromkeys(m.group(0) for a in extra for m in TEMPLATE_TOKEN_RE.finditer(a))
        )
        if tokens:
            raise UsageError(
                f"profile {name!r} has template variables ({', '.join(tokens)}); run it "
                "through 'cairn routine run' or pass --profile-args-file"
            )
        return base, extra

    def _read_profile_args(self, path: str, base: str) -> tuple[str, ...]:
        """The rendered args of ``--profile-args-file``: a JSON array of strings."""
        try:
            data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read --profile-args-file: {exc}") from None
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise UsageError("--profile-args-file must hold a JSON array of strings")
        for item in data:
            token = TEMPLATE_TOKEN_RE.search(item)
            if token:
                raise UsageError(f"--profile-args-file holds an unrendered token {token.group(0)}")
        try:
            check_profile_args(self.peer, base, tuple(data))
        except ValueError as exc:
            raise UsageError(f"--profile-args-file: {exc}") from None
        return tuple(data)

    def settings(self, recorded: ThreadState | None) -> Settings:
        args = self.args
        native = self._native()
        profile_args: tuple[str, ...] | None
        if recorded is None:
            profile = args.profile or self.policy.profile
            base, profile_args = self._resolve_profile(profile)
            model = args.model or self.policy.model
            effort = args.effort or self.policy.effort
            cwd = Path(args.cd).expanduser().resolve() if args.cd else Path.cwd().resolve()
        else:
            if args.profile:
                profile = args.profile
                base, profile_args = self._resolve_profile(profile)
            else:
                if getattr(args, "profile_args_file", None):
                    raise UsageError(
                        "--profile-args-file needs --profile naming a config profile of "
                        f"{self.peer}"
                    )
                # The recorded resolution, verbatim: an edited or deleted config profile
                # cannot change a resumed thread. An old thread.json has no base.
                profile = recorded.profile
                base = recorded.profile_base or recorded.profile
                profile_args = None if profile in PROFILES else tuple(recorded.profile_args)
            if not native and not args.profile:
                native = tuple(recorded.native_policy)
            model = args.model or recorded.model
            effort = args.effort or recorded.effort
            cwd = Path(recorded.cwd)
            if args.cd and Path(args.cd).expanduser().resolve() != cwd.resolve():
                raise UsageError(
                    f"--cd {args.cd} differs from the thread's recorded cwd {cwd}; a resumed "
                    "thread runs where it started (omit --cd)"
                )
        if base not in PROFILES:
            raise UsageError(f"unknown profile {profile!r}; choose {', '.join(PROFILES)}")
        if self.endpoint is not None:
            # The peer's default model and effort belong to its own service. An endpoint
            # round takes --model (a short name or an id), else the id the thread
            # recorded, as it is, else the endpoint's default.
            if args.model or recorded is None or not recorded.model:
                try:
                    model = resolve_model(self.endpoint, args.model)
                except ValueError as exc:
                    raise UsageError(str(exc)) from None
            else:
                model = recorded.model
            if recorded is None:
                effort = args.effort
            self._check_cap(self.endpoint, profile, base, native, profile_args)
        if not cwd.is_dir():
            raise UsageError(f"working directory does not exist: {cwd}")
        schema = None
        if args.output_schema:
            if not HARNESS_BY_NAME[self.peer].output_schema:
                raise UsageError(
                    f"{self.peer} takes no --output-schema; ask for the shape in the prompt"
                )
            schema = Path(args.output_schema).expanduser().resolve()
            if not schema.is_file():
                raise UsageError(f"--output-schema file not found: {schema}")
        return Settings(
            model=model,
            effort=effort,
            profile=profile,
            native_policy=native,
            cwd=cwd,
            timeout_s=args.timeout_s or self.policy.timeout_s,
            idle_timeout_s=args.idle_timeout_s or self.policy.idle_timeout_s,
            fast=bool(args.fast),
            output_schema=schema,
            extra=tuple(args.extra or ()),
            profile_base=base,
            profile_args=profile_args,
        )

    # ---- result ---------------------------------------------------------

    def result(self, status: str, **extra: Any) -> dict:
        round_ = getattr(self, "round", None) or {}
        state = getattr(self, "state", None)
        run_dir = self.run_dir if round_ and hasattr(self, "run_dir") else None
        return round_result(
            self.peer, state, round_, run_dir, self.warnings, status=status, **extra
        )

    # ---- the round ------------------------------------------------------

    def run(self) -> tuple[dict, int]:
        args = self.args
        depth = int(os.environ.get(DEPTH_ENV) or 0)
        if depth >= 1 and not args.allow_nested:
            raise UsageError(
                f"refusing a nested invoke ({DEPTH_ENV}={depth}); a peer must not invoke "
                "another peer unless --allow-nested is passed",
                code="INVOKE_NESTED",
            )
        if args.fork and not args.resume:
            raise UsageError("--fork needs --resume THREAD_ID (the thread to fork)")
        if args.fork and self.peer == "antigravity":
            raise UsageError(
                "--fork is not supported by antigravity (agy cannot fork a conversation)"
            )
        owner = getattr(args, "owner", None)
        if owner is not None and not valid_owner(owner):
            raise UsageError(invalid_owner_message(owner))
        caller, caller_warnings = resolve_caller(args.parent)
        self.env = scrubbed_env(depth, caller)
        prompt = _read_prompt(args)

        recorded: ThreadState | None = None
        if args.resume:
            try:
                source_dir = locate(self.config, args.resume, self.peer)
            except LookupError as exc:
                raise UsageError(str(exc)) from exc
            recorded = ThreadState.load(source_dir / "thread.json")
            if owner is not None and recorded.owner and owner != recorded.owner:
                raise UsageError(
                    f"thread {recorded.thread_id} is owned by {recorded.owner}; "
                    "--owner cannot change it"
                )
            if caller is None:
                # A follow-up from a context with no host hint continues for the
                # session that started the thread; --parent still wins.
                last = recorded.last_round or {}
                caller = last.get("caller_session") or recorded.caller_session
                if caller:
                    caller_warnings = []
        self.warnings += caller_warnings
        self.endpoint = self._endpoint(recorded)
        settings = self.settings(recorded)
        if self.endpoint is not None:
            # The model is the endpoint's, so the peer's own catalogue has nothing to
            # say about it. ``_bind`` checks instead that the server answers and that the
            # effort is one the adapter's own list holds.
            if settings.model is None:
                raise RuntimeError("settings() left an endpoint round with no model")
            self._bind(self.endpoint, settings.model, settings.effort, recorded)
        else:
            if recorded is None and not args.skip_self_check:
                problems = self.harness.self_check(settings.model, settings.effort, settings.fast)
                if problems:
                    raise UsageError("self-check failed: " + "; ".join(problems))
            self._warn_redirected()
        # The billing check is never skipped: a run on the wrong credits is not recoverable.
        self.billing = self._billing()
        if self.billing is not None:
            problems = billing_problems(self.billing, os.environ)
            if problems:
                raise UsageError(
                    "billing check failed: " + "; ".join(problems),
                    code="INVOKE_BILLING_CHECK_FAILED",
                )
            if self.billing.route == "gcp":
                # The file can exist with a refresh token Google no longer honours
                # (invalid_rapt); only minting a token proves the route is usable.
                verdict, reason = adc_token_check(os.environ)
                if verdict == "refused":
                    raise UsageError(
                        f"billing check failed: {reason}", code="INVOKE_BILLING_CHECK_FAILED"
                    )
                if verdict == "unverified":
                    self.warnings.append(f"billing: ADC token not verified: {reason}")
        if self.peer == "antigravity":
            from .harnesses.antigravity_registration import permission_problem

            # An accept-edits run with no command rule cannot test what it writes: a
            # dead round. Refuse it up front, the way the billing check does, with the
            # one command that fixes it. Other modes still answer from what they read,
            # so they only carry the warning.
            policy = self.harness.policy_argv(settings.profile_base, settings.native_policy)
            refuse, problem = permission_problem(self.config, policy)
            if problem and refuse and not getattr(args, "skip_permission_check", False):
                raise UsageError(
                    f"permissions check failed: {problem} (or pass --skip-permission-check "
                    "for a task that needs no shell)"
                )
            if problem:
                self.warnings.append(f"permissions: {problem}")

        root = invoke_root(self.config) / self.peer
        session_id: str | None = None
        if recorded is not None and not args.fork:
            assert recorded.path is not None
            self.run_dir = recorded.path.parent
            self.thread_id = recorded.thread_id
        elif self.peer == "claude" and recorded is None:
            session_id = str(uuid.uuid4())
            self.thread_id = session_id
            self.run_dir = root / session_id
        else:
            self.run_dir = root / f"pending-{uuid.uuid4()}"

        try:
            self.lock.acquire(self.run_dir)
        except BlockingIOError:
            holder = ThreadState.load(self.run_dir / "thread.json") if recorded else None
            self.state = holder or ThreadState(self.peer, self.thread_id, "", "", [])
            return self.result("busy", holder=_holder(holder)), EXIT_BUSY
        try:
            return self._run_locked(recorded, settings, prompt, caller, session_id, depth)
        finally:
            self.lock.release()

    def _new_state(self, recorded: ThreadState | None, settings: Settings, caller: str | None):
        if recorded is not None and not self.args.fork:
            state = ThreadState.load(self.run_dir / "thread.json")  # re-read under the lock
            last = state.last_round
            if last and not last.get("finished_at"):
                if identity_alive(last.get("peer_pid"), last.get("peer_started")):
                    return state, "orphaned"
                adopt(self.config, state, last)
            return state, None
        state = ThreadState(
            peer=self.peer,
            thread_id=self.thread_id,
            cwd=str(settings.cwd),
            profile=settings.profile,
            native_policy=list(settings.native_policy),
            model=settings.model,
            effort=settings.effort,
            caller_session=caller,
            forked_from=recorded.thread_id if recorded is not None else None,
            owner=self.args.owner or (recorded.owner if recorded is not None else None),
            endpoint=self.endpoint.name if self.endpoint else None,
        )
        state.path = self.run_dir / "thread.json"
        return state, None

    def _run_locked(
        self,
        recorded: ThreadState | None,
        settings: Settings,
        prompt: str,
        caller: str | None,
        session_id: str | None,
        depth: int,
    ) -> tuple[dict, int]:
        state, blocked = self._new_state(recorded, settings, caller)
        self.state = state
        if (
            recorded is not None
            and not self.args.fork
            and len(state.rounds) != len(recorded.rounds)
        ):
            # Another round of this thread finished between the checks above and the
            # lock. The model, the profile and the endpoint's server were all decided
            # against a record that is no longer the last one.
            raise UsageError(
                f"thread {state.thread_id} got another round while this one was starting; "
                "run the command again"
            )
        if blocked:
            return self.result(
                "busy",
                holder=_holder(state),
                error="an orphaned peer from an earlier round is still running; "
                "wait for it or run 'cairn invoke cancel'",
            ), EXIT_BUSY
        # Thread-level settings follow the latest round (the next resume reuses them).
        state.profile, state.native_policy = settings.profile, list(settings.native_policy)
        state.profile_base = settings.profile_base
        state.profile_args = list(settings.profile_args or ())
        state.model, state.effort = settings.model, settings.effort
        if state.owner is None and getattr(self.args, "owner", None):
            state.owner = self.args.owner
        if state.caller_session is None and caller:
            state.caller_session = caller
        number = len(state.rounds) + 1
        files = _round_files(self.run_dir, number)
        permissions = self._permissions_snapshot(settings)
        note = None
        if permissions is not None and recorded is not None and not self.args.fork:
            previous = recorded.last_round or {}
            note = permissions_note(
                previous.get("permissions"), permissions, list(previous.get("denied") or [])
            )
            permissions["note"] = note
        head = preamble(self.peer, caller, number, settings.timeout_s, state.owner)
        if note:
            head = f"{head}\n\n{note}"
        full_prompt = f"{head}\n\n---\n\n{prompt}"
        via_stdin = len(full_prompt.encode("utf-8")) > STDIN_PROMPT_BYTES
        resume_id = recorded.thread_id if recorded is not None else None
        recorded_args = settings.profile_args
        if self.peer == "codex" and resume_id is not None:
            self.warnings += resume_warnings(settings.profile_args)
            if recorded_args:
                # codex exec resume takes no --add-dir: record the policy as emitted.
                recorded_args = split_profile_args(recorded_args)[0]
        # Codex writes ``-o`` at the end of the run. The target lives outside the run
        # directory, which may be renamed mid-run, and moves to answer-NN.md once the
        # peer has exited (by the runner, or by whoever adopts the round).
        answer_target: Path | None = None
        if self.peer == "codex":
            answer_target = invoke_root(self.config) / self.peer / ".answers" / f"{uuid.uuid4()}.md"
            answer_target.parent.mkdir(parents=True, exist_ok=True)
        # agy writes its own log where told; it lives outside the run directory for the
        # same rename reason and moves to peer-NN.log once the peer has exited.
        log_target: Path | None = None
        billing: dict | None = None
        if self.billing is not None:
            log_target = invoke_root(self.config) / self.peer / ".logs" / f"{uuid.uuid4()}.log"
            log_target.parent.mkdir(parents=True, exist_ok=True)
            billing = {
                "route": self.billing.route,
                "project": resolved_project(self.billing, os.environ),
                "location": self.billing.location if self.billing.route == "gcp" else None,
            }
        request = InvokeRequest(
            peer=self.peer,
            prompt=full_prompt,
            cwd=settings.cwd,
            profile=settings.profile_base,
            native_policy=settings.native_policy,
            model=settings.model,
            effort=settings.effort,
            fast=settings.fast,
            timeout_s=settings.timeout_s,
            resume=resume_id,
            session_id=session_id,
            output_schema=settings.output_schema,
            last_message_path=answer_target,
            prompt_via_stdin=via_stdin,
            extra=settings.extra,
            log_path=log_target,
            profile_args=settings.profile_args,
            fork=bool(self.args.fork),
            route_argv=self.binding.route.argv if self.binding else (),
        )
        argv = self.harness.exec_argv(request)
        # The round keeps the prompt once, under "prompt"; mask it in the recorded
        # argv whether it rides as a bare argument (codex, claude) or glued to a
        # flag (agy -p=...).
        recorded_argv = [
            arg[: -len(full_prompt)] + "<prompt>" if arg.endswith(full_prompt) else arg
            for arg in argv
        ]
        runner = process_identity(os.getpid())
        self.round = {
            "round": number,
            "prompt": prompt,
            "argv": recorded_argv,
            "model": settings.model,
            "effort": settings.effort,
            "profile": settings.profile,
            "native_policy": list(
                self.harness.policy_argv(
                    settings.profile_base, settings.native_policy, recorded_args
                )
            ),
            "caller_session": caller,
            "owner": state.owner,
            "timeout_s": settings.timeout_s,
            "idle_timeout_s": settings.idle_timeout_s,
            "prompt_via_stdin": via_stdin,
            "no_index": bool(self.args.no_index),
            "started_at": now_iso(),
            "heartbeat_at": None,
            "last_event": None,
            "finished_at": None,
            "runner_pid": os.getpid(),
            "runner_started": runner[1] if runner else None,
            "peer_pid": None,
            "peer_pgid": None,
            "peer_started": None,
            **{key: str(path) for key, path in files.items() if key not in _LATE_FILES},
            "answer_target": str(answer_target) if answer_target else None,
            "log_target": str(log_target) if log_target else None,
            "billing": billing,
            "endpoint": self.binding.record if self.binding else None,
            "permissions": permissions,
            "publication": {"pending": {}},
        }
        state.rounds.append(self.round)
        if state.thread_id:
            state.resume_command = self._resume_command(state.thread_id)
        self._lookup_caller_doc(state, caller)
        state.save(self.run_dir / "thread.json")
        return self._spawn_and_pump(argv, request, depth, caller)

    def _permissions_snapshot(self, settings: Settings) -> dict | None:
        """The agy rules in force when this round starts (antigravity only), plus the
        directories it may read with no rule (``roots``: the workspace and every
        ``--add-dir``), so the result can judge a refusal against what the peer
        actually saw and the next resume can tell the peer what changed."""
        if self.peer != "antigravity":
            return None
        from .harnesses.antigravity_registration import permission_report

        report = permission_report(self.config)
        roots = [str(settings.cwd), *add_dirs_from_extra(settings.extra)]
        return {
            "path": report["path"],
            "allow": report["allow"],
            "deny": report["deny"],
            "ask": report.get("ask") or [],
            "roots": roots,
        }

    def _lookup_caller_doc(self, state: ThreadState, caller: str | None) -> None:
        """Find an already exported caller document so the exchange document can be
        written mid-run (best effort; the post-run export is authoritative)."""
        if not caller or state.caller_session_doc or state.anchor:
            return
        source, native = _split_ref(caller)
        try:
            with contextlib.redirect_stdout(sys.stderr):
                document = load_source(source, self.config).find_file(native)
        except Exception:  # a lookup is an optimisation, never a failure
            return
        if document is not None and state.caller_session == caller:
            state.caller_session_doc = str(document)

    # ---- process ----------------------------------------------------------

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        self.cancel_requested = True

    def _spawn_and_pump(
        self, argv: list[str], request: InvokeRequest, depth: int, caller: str | None
    ) -> tuple[dict, int]:
        files = _round_files(self.run_dir, int(self.round["round"]))
        started = time.monotonic()
        previous = {
            sig: signal.signal(sig, self._on_signal) for sig in (signal.SIGTERM, signal.SIGINT)
        }
        process: subprocess.Popen[bytes] | None = None
        try:
            with (
                _open_private(files["events_path"]) as events,
                _open_private(files["stderr_path"]) as stderr,
            ):
                try:
                    if self.thread_id:
                        print(
                            f"cairn invoke: {self.peer} thread {self.thread_id} "
                            f"round {int(self.round['round'])} (run dir {self.run_dir}, "
                            f"events {files['events_path']})",
                            file=sys.stderr,
                            flush=True,
                        )
                    env = dict(self.env)
                    if self.billing is not None:
                        env = billing_env(self.billing, env)
                    if self.binding is not None:
                        env = self.binding.apply(env)
                    process = subprocess.Popen(
                        argv,
                        cwd=str(request.cwd),
                        env=env,
                        stdin=subprocess.PIPE if request.prompt_via_stdin else subprocess.DEVNULL,
                        stdout=events,
                        stderr=stderr,
                        start_new_session=True,
                        close_fds=True,
                    )
                except OSError as exc:
                    self.round["error"] = f"cannot start {argv[0]}: {exc}"
                    return self._finalise(None, Replay(), "failed", 127, time.monotonic() - started)
                identity = process_identity(process.pid)
                self.round.update(
                    peer_pid=process.pid,
                    peer_pgid=process.pid,
                    peer_started=identity[1] if identity else None,
                )
                self.state.save()
                outcome, replay = self._pump(process, files["events_path"], request, started)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            if process is not None and process.poll() is None:
                self._kill(process, graceful=False)
        assert process is not None
        rc = process.returncode
        return self._finalise(process, replay, outcome, rc, time.monotonic() - started)

    def _kill(self, process: subprocess.Popen[bytes], *, graceful: bool) -> None:
        pgid = process.pid
        if graceful:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(KILL_GRACE_S)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(KILL_GRACE_S)

    def _adopt_thread_id(self, thread_id: str) -> None:
        """Rename ``pending-<uuid>/`` to the thread id, holding both locks across it.

        The destination lock is taken before the directory appears under its final
        name, so no reader (``publish``, ``status``) can lock it first. ``thread.json``
        is rewritten with the real id and the final paths while the directory is still
        ``pending-``, so the moment it appears under its final name it is coherent: a
        reader that opens the file without the lock never sees a null id beside a
        running round (a CI run on a slow worker did, once).
        """
        target = self.run_dir.parent / thread_id
        if target.exists():
            raise RuntimeError(f"run directory already exists for thread {thread_id}: {target}")
        destination = ThreadLock()
        destination.acquire(target)
        pending = self.run_dir
        number = int(self.round["round"])
        previous_paths = {
            key: self.round[key] for key in _round_files(pending, number) if key in self.round
        }
        self.state.thread_id = thread_id
        self.state.resume_command = self._resume_command(thread_id)
        for key, path in _round_files(target, number).items():
            if key not in _LATE_FILES:
                self.round[key] = str(path)
        self.state.save(pending / "thread.json")
        try:
            os.rename(pending, target)
        except OSError:
            # Undo the recorded identity: the round goes on under its pending name.
            self.state.thread_id = None
            self.state.resume_command = None
            self.round.update(previous_paths)
            self.state.save(pending / "thread.json")
            destination.release()
            raise
        self.run_dir = target
        self.thread_id = thread_id
        self.state.path = target / "thread.json"
        self.lock.release()
        self.lock = destination
        # The skills read this line to learn the id while the run is still going.
        print(
            f"cairn invoke: {self.peer} thread {thread_id} round {number} (run dir {target}, "
            f"events {self.round['events_path']})",
            file=sys.stderr,
            flush=True,
        )

    def _pump(
        self,
        process: subprocess.Popen[bytes],
        events_path: Path,
        request: InvokeRequest,
        started: float,
    ) -> tuple[str | None, Replay]:
        """Tail the events file the peer writes its stdout to, with the watchdogs.

        The peer writes straight into ``events-NN.jsonl``, so a runner that dies
        loses nothing: the stream keeps landing on disk and an adopting reader sees
        the final event. The loop ends only when the process has exited and the
        file is drained; the wall clock, idle watchdog and cancellation keep
        running whatever the peer does with its stdout.
        """
        replay = Replay()
        pending_input = (
            self.harness.stdin_payload(request.prompt) if request.prompt_via_stdin else b""
        )
        stdin_fd: int | None = None
        if process.stdin is not None:
            stdin_fd = process.stdin.fileno()
            os.set_blocking(stdin_fd, False)
        deadline = started + int(self.round["timeout_s"])
        idle_timeout = int(self.round["idle_timeout_s"])
        beat_interval = max(0.05, min(TRANSCRIPT_POLL_S, idle_timeout / 4))
        last_beat = time.time()
        last_state_write = 0.0
        last_exchange = time.monotonic()
        last_transcript_check = 0.0
        transcript_mtime: float | None = None
        tail = LineTail()
        outcome: str | None = None
        dirty = False

        redactor = _redactor(self.round)

        def handle(line: bytes) -> bool:
            parsed = redactor.parse(
                self.harness.parse_event, line.decode("utf-8", errors="replace")
            )
            replay.feed(parsed)
            message = False
            for event in parsed:
                if event.kind == "thread_started" and event.thread_id and not self.thread_id:
                    self._adopt_thread_id(event.thread_id)
                message = message or event.kind == "message"
            return message

        def drain(reader: Any, *, final: bool) -> tuple[bool, bool]:
            """Parse every complete line now on disk: ``(read_any, saw_message)``."""
            read_any = message = False
            while chunk := reader.read(65536):
                read_any = True
                for line in tail.feed(chunk):
                    message = handle(line) or message
            if final:
                for line in tail.flush():
                    message = handle(line) or message
            return read_any, message

        def transcript_beat() -> None:
            nonlocal transcript_mtime, last_beat, dirty
            if not self.thread_id:
                return
            path = _transcript(self.config, self.harness, self.state, self.round)
            try:
                mtime = path.stat().st_mtime if path is not None else None
            except OSError:
                mtime = None
            if mtime is not None and mtime != transcript_mtime:
                transcript_mtime = mtime
                last_beat = max(last_beat, mtime)
                dirty = True

        def feed_stdin() -> None:
            nonlocal pending_input, stdin_fd
            if stdin_fd is None:
                return
            try:
                written = os.write(stdin_fd, pending_input[:65536])
                pending_input = pending_input[written:]
            except BlockingIOError:
                return
            except BrokenPipeError:
                pending_input = b""
            if not pending_input:
                assert process.stdin is not None
                with contextlib.suppress(BrokenPipeError):
                    process.stdin.close()
                stdin_fd = None

        with events_path.open("rb") as reader:
            while True:
                feed_stdin()
                exited = process.poll() is not None
                read_any, message = drain(reader, final=exited)
                if read_any:
                    last_beat = time.time()
                    dirty = True
                if exited:
                    break
                now_mono = time.monotonic()
                if self.cancel_requested:
                    self._kill(process, graceful=True)
                    outcome = "cancelled"
                    break
                if now_mono >= deadline:
                    self._kill(process, graceful=False)
                    outcome = "timeout"
                    break
                if now_mono - last_transcript_check >= beat_interval:
                    last_transcript_check = now_mono
                    transcript_beat()
                if time.time() - last_beat >= idle_timeout:
                    transcript_beat()  # never declare idle on a stale reading
                    if time.time() - last_beat >= idle_timeout:
                        self._kill(process, graceful=False)
                        outcome = "idle_timeout"
                        break
                now_wall = time.time()
                if dirty and (message or now_wall - last_state_write >= STATE_WRITE_INTERVAL_S):
                    self._write_progress(replay, last_beat)
                    last_state_write, dirty = now_wall, False
                if message or time.monotonic() - last_exchange >= EXCHANGE_REFRESH_S:
                    last_exchange = time.monotonic()
                    self._refresh_exchange(replay, last_beat)
                if not read_any:
                    time.sleep(max(0.0, min(PUMP_POLL_S, deadline - now_mono)))
            # Keep whatever the peer wrote while it was being stopped.
            drain(reader, final=True)
        return outcome, replay

    def _write_progress(self, replay: Replay, last_beat: float) -> None:
        from datetime import UTC, datetime

        self.round.update(
            heartbeat_at=datetime.fromtimestamp(last_beat, UTC).isoformat(timespec="seconds"),
            last_event=replay.last_event,
            progress=list(replay.progress),
            last_message=replay.last_message,
        )
        self.state.save()

    def _refresh_exchange(self, replay: Replay, last_beat: float) -> None:
        if not self.state.thread_id:
            return
        self._write_progress(replay, last_beat)
        try:
            write_exchange(self.config, self.state, describe_folder=not self.args.no_index)
        except Exception as exc:  # mid-run refresh is best effort
            note = f"exchange refresh: {clip(str(exc), 300)}"
            if note not in self.warnings:
                self.warnings.append(note)
            return
        self.state.save()

    # ---- finalise -----------------------------------------------------------

    def _finalise(
        self,
        process: subprocess.Popen[bytes] | None,
        replay: Replay,
        outcome: str | None,
        rc: int | None,
        duration: float,
    ) -> tuple[dict, int]:
        files = _round_files(self.run_dir, int(self.round["round"]))
        stderr, shown = _stderr_tail(files["stderr_path"], _redactor(self.round))
        done = replay.done
        error: str | None = self.round.get("error")
        # The peer's own log (still at its pre-move path) names the soft denials the
        # stream did not; read it before the outcome is decided.
        log_target = self.round.get("log_target")
        replay.observed = _soft_denials(self.harness, Path(log_target) if log_target else None)
        if outcome is None:
            succeeded = done is not None and done.status == "succeeded" and rc == 0
            outcome = "succeeded" if succeeded else "failed"
            if succeeded and denied_outcome(replay):
                outcome = "denied"
        if outcome == "denied":
            error = denial_text(replay.refusals(), self.round.get("permissions"))
        elif outcome == "failed":
            error = error or (done.error if done and done.error else None) or shown.strip()
            if not error:
                error = f"peer exited with code {rc} and no final event"
        elif outcome == "timeout":
            error = f"wall-clock timeout after {self.round['timeout_s']}s"
        elif outcome == "idle_timeout":
            error = (
                f"no activity for {self.round['idle_timeout_s']}s "
                f"(last: {replay.last_event or 'none'})"
            )
        elif outcome == "cancelled":
            error = "cancelled by signal"
        text = f"{stderr}\n{error or ''}\n{(done.text if done else '') or ''}"
        retryable: bool | None
        if outcome in ("timeout", "idle_timeout", "denied"):
            retryable = True
        elif outcome == "cancelled":
            retryable = False
        else:
            retryable = _retryable(text)
        if outcome == "failed" and keychain_failure(text):
            error = KEYCHAIN_GUIDANCE
        if outcome == "succeeded":
            error, retryable = None, None
        exit_code = EXIT_BY_OUTCOME.get(outcome)
        if exit_code is None:
            exit_code = rc if isinstance(rc, int) and rc > 0 else EXIT_FATAL
        _finish(
            self.config,
            self.state,
            self.round,
            outcome=outcome,
            exit_code=exit_code,
            replay=replay,
            duration_s=duration,
            error=error,
            retryable=retryable,
        )
        self.round["peer_returncode"] = rc
        billing_issue = (self.round.get("billing") or {}).get("problem")
        if billing_issue:
            self.warnings.append(f"billing: {billing_issue}")
        refused = list(self.round.get("denied") or [])
        if refused and outcome != "denied":
            lines = denial_lines(refused, self.round.get("permissions"))
            self.warnings.append(
                f"permissions: agy auto-denied {len(refused)} distinct refusal(s), so the answer may "
                f"be incomplete: {'; '.join(lines)}"
            )
        if outcome == "succeeded" and not self.round.get("last_message"):
            self.warnings.append("empty answer: the peer ended without a final message")
        if self.peer in BY_NAME and not _exportable(self.config, self.peer):
            self.warnings.append(
                f"{BY_NAME[self.peer].collection} is not configured; the peer session was "
                "not exported or linked"
            )
        if self.peer not in BY_NAME and not self.round.get("caller_session"):
            self.warnings.append(
                f"{self.peer} sessions are not exported and no caller is known, so this "
                "round has no document: the answer is in its run directory only. Pass "
                "--parent SOURCE:ID to record an exchange document"
            )
        self.state.save()
        if self.state.thread_id:
            publish_round(
                self.config,
                self.state,
                self.round,
                index=not self.args.no_index,
                warnings=self.warnings,
            )
        else:
            self.warnings.append("no thread id was captured; nothing was published")
        result = self.result(outcome)
        atomic_write(files["result_path"], json.dumps(result, ensure_ascii=False) + "\n")
        return result, exit_code


# ---------------------------------------------------------------------------
# Publication drain (``cairn invoke publish``, end of ``cairn sync``)
# ---------------------------------------------------------------------------


def publish_thread(config: CairnConfig, run_dir: Path, *, index: bool = True) -> dict:
    """Adopt an abandoned round if needed, then re-run every pending step of every
    finished round. Returns ``{"thread_id", "rounds": {n: pending-after}, "busy"}``."""
    lock = ThreadLock()
    try:
        lock.acquire(run_dir)
    except BlockingIOError:
        return {"thread_id": run_dir.name, "busy": True, "rounds": {}}
    try:
        state = ThreadState.load(run_dir / "thread.json")
        last = state.last_round
        if last and not last.get("finished_at"):
            runner = identity_alive(last.get("runner_pid"), last.get("runner_started"))
            peer = identity_alive(last.get("peer_pid"), last.get("peer_started"))
            if not runner and not peer:
                adopt(config, state, last)
        report: dict[str, Any] = {}
        warnings: list[str] = []
        for round_ in state.rounds:
            if not round_.get("finished_at"):
                continue
            steps = pending_steps(config, round_, state.peer)
            if not steps:
                continue
            publish_round(config, state, round_, steps=steps, index=index, warnings=warnings)
            report[str(round_["round"])] = dict(
                (round_.get("publication") or {}).get("pending") or {}
            )
        return {
            "thread_id": state.thread_id,
            "busy": False,
            "rounds": report,
            "warnings": warnings,
        }
    finally:
        lock.release()


def drain_publications(config: CairnConfig) -> list[dict]:
    """Finish pending publication steps for every thread (called by ``cairn sync``)."""
    reports = []
    for run_dir in iter_run_dirs(config):
        try:
            state = ThreadState.load(run_dir / "thread.json")
        except (OSError, ValueError) as exc:
            print(f"Warning: skipping {run_dir}: {exc}", file=sys.stderr)
            continue
        last = state.last_round
        open_round = bool(last and not last.get("finished_at"))
        if not open_round and not any(pending_steps(config, r, state.peer) for r in state.rounds):
            continue
        reports.append(publish_thread(config, run_dir))
    return reports


# ---------------------------------------------------------------------------
# status / cancel / list-models
# ---------------------------------------------------------------------------


def _print_status(obs: Observation, as_json: bool) -> None:
    if as_json:
        print(json.dumps(observation_json(obs), ensure_ascii=False))
        return
    data = observation_json(obs)
    print(f"{obs.state.peer} thread {obs.state.thread_id} round {data['round']}")
    print(health_line(obs))
    if obs.redaction:
        print(f"redaction: {obs.redaction}")
    progress = data["progress"]
    if progress:
        print("progress:")
        for item in progress:
            print(f"  - {item}")
    if obs.health.execution == "exited":
        print("answer:")
        print(data["last_message"] or "(no answer)")
        if obs.state.exchange_doc:
            print(f"exchange: {obs.state.exchange_doc}")


def unseen_progress(progress: list[str], dropped: int, seen: int) -> tuple[list[str], int]:
    """Bullets past absolute position ``seen`` and the new cursor. The replay keeps the
    newest :data:`PROGRESS_CAP` bullets and counts the ``dropped`` older ones, so the
    cursor is absolute and keeps advancing past the cap."""
    fresh = [item for offset, item in enumerate(progress) if dropped + offset >= seen]
    return fresh, max(seen, dropped + len(progress))


def cmd_status(config: CairnConfig, thread_id: str, follow: bool, as_json: bool) -> int:
    run_dir = locate(config, thread_id)
    if not follow:
        _print_status(observe(config, run_dir), as_json)
        return EXIT_OK
    seen = 0
    last_line = ""
    while True:
        obs = observe(config, run_dir)
        if as_json:
            print(json.dumps(observation_json(obs), ensure_ascii=False), flush=True)
        else:
            line = health_line(obs)
            if line != last_line:
                print(line, flush=True)
                last_line = line
            progress, dropped = obs.progress()
            fresh, seen = unseen_progress(progress, dropped, seen)
            for item in fresh:
                print(f"  - {item}", flush=True)
        if obs.health.execution in ("exited", "unknown"):
            if not as_json:
                print("answer:")
                print(observation_json(obs)["last_message"] or "(no answer)")
            return EXIT_OK
        time.sleep(1)


def tail_line(event: Event) -> str | None:
    """One feed line per event for ``cairn invoke tail``; ``None`` for the final
    ``done`` event, which the caller prints with the round's outcome."""
    text = event.text or ""
    if event.kind == "thread_started":
        return f"START {event.thread_id or '?'}" + (f" {text}" if text else "")
    if event.kind == "command":
        return f"CMD {text}"
    if event.kind == "file_written":
        return f"WRITE {text}"
    if event.kind == "denied":
        return f"DENIED {event.error or 'tool'} {text}".rstrip()
    if event.kind == "message":
        return f"MSG {clip(text, 200)}"
    if event.kind == "progress":
        for prefix, label in (
            ("tool failed: ", "FAILED "),
            ("tool: ", "TOOL "),
            ("subagents: ", "SUBAGENTS "),
        ):
            if text.startswith(prefix):
                return label + text[len(prefix) :]
        return f"STEP {text}"
    if event.kind == "notice":
        return f"NOTICE {clip(text, 200)}"
    return None


def _round_exit_code(round_: dict) -> int:
    code = round_.get("exit_code")
    if round_.get("outcome") == "succeeded":
        return EXIT_OK
    return code if isinstance(code, int) else EXIT_FATAL


def _select_round(state: ThreadState, number: int | None) -> dict:
    if number is None:
        if state.last_round is None:
            raise LookupError(f"thread {state.thread_id} has no round yet")
        return state.last_round
    for round_ in state.rounds:
        if int(round_.get("round", 0)) == number:
            return round_
    raise LookupError(f"thread {state.thread_id} has no round {number}")


def cmd_tail(
    config: CairnConfig, thread_id: str, round_number: int | None, follow: bool, as_json: bool
) -> int:
    """One line per tool call, write, refusal and message of a round, replayed from
    ``events-NN.jsonl`` and followed until the peer's final event; the last line is
    ``RESULT <outcome>``. Exit 0 when the round succeeded, else the round's exit code."""
    run_dir = locate(config, thread_id)
    state = ThreadState.load(run_dir / "thread.json")
    round_ = _select_round(state, round_number)
    number = int(round_["round"])
    harness = get_harness(state.peer)
    events_path = _round_files(run_dir, number)["events_path"]
    tail = LineTail()
    done: Event | None = None
    reader = None
    replay = (
        Replay()
    )  # the same classification the runner applies, for a stream it has not finalised
    redactor = _redactor(round_)
    if redactor.note:
        notice = f"redaction: {redactor.note}"
        print(
            json.dumps({"kind": "notice", "text": notice}, ensure_ascii=False)
            if as_json
            else f"NOTICE {notice}",
            flush=True,
        )

    def emit(line: bytes) -> None:
        nonlocal done
        for event in redactor.parse(harness.parse_event, line.decode("utf-8", errors="replace")):
            replay.feed([event])
            if event.kind == "run_started":
                done = None
                continue
            if event.kind == "done":
                done = event
                continue
            text = tail_line(event)
            if text is None:
                continue
            if as_json:
                print(
                    json.dumps(
                        {"kind": event.kind, "text": event.text, "tool": event.error}
                        if event.kind == "denied"
                        else {"kind": event.kind, "text": event.text},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            else:
                print(text, flush=True)

    try:
        while True:
            if reader is None and events_path.exists():
                reader = events_path.open("rb")
            if reader is not None:
                while chunk := reader.read(65536):
                    for line in tail.feed(chunk):
                        emit(line)
            state = ThreadState.load(run_dir / "thread.json")
            round_ = _select_round(state, number)
            finished = bool(round_.get("finished_at"))
            if finished and reader is not None:
                for line in tail.flush():
                    emit(line)
            if done is not None or finished or not follow:
                break
            if not identity_alive(round_.get("runner_pid"), round_.get("runner_started")) and (
                not identity_alive(round_.get("peer_pid"), round_.get("peer_started"))
            ):
                observe(config, run_dir)  # both gone: adopt, which sets finished_at
                continue
            time.sleep(0.5)
    finally:
        if reader is not None:
            reader.close()
    if done is not None and follow and not round_.get("finished_at"):
        # The peer has spoken, but the record (outcome, exit code) is the contract:
        # follow a live runner to it (its watchdog may still turn this into a
        # timeout), adopt once both processes are gone, and hold for another reader's
        # adoption up to the peer's quiet threshold before falling back to the stream.
        hold = float(config.invoke.for_peer(state.peer).quiet_after_s)
        deadline: float | None = None
        while not round_.get("finished_at"):
            alive = identity_alive(round_.get("runner_pid"), round_.get("runner_started")) or (
                identity_alive(round_.get("peer_pid"), round_.get("peer_started"))
            )
            if not alive:
                observe(config, run_dir)  # adopts when the thread lock is free
                round_ = _select_round(ThreadState.load(run_dir / "thread.json"), number)
                if round_.get("finished_at"):
                    break  # ours or another reader's record: the contract, always
                deadline = deadline or (time.monotonic() + hold)
                if time.monotonic() > deadline:
                    break
            time.sleep(0.2)
            round_ = _select_round(ThreadState.load(run_dir / "thread.json"), number)
    elif done is not None and not round_.get("finished_at"):
        # A snapshot (--no-follow) of a round still in flight is not a verdict; and
        # once both processes are gone the record may have landed since it was read.
        alive = identity_alive(round_.get("runner_pid"), round_.get("runner_started")) or (
            identity_alive(round_.get("peer_pid"), round_.get("peer_started"))
        )
        if alive:
            done = None
        else:
            round_ = _select_round(ThreadState.load(run_dir / "thread.json"), number)
    if done is not None and not round_.get("finished_at"):
        # The fallback classifies the stream plus the peer's log, read now (after the
        # wait), so a denial the log shows by then is not missed.
        replay.observed = _soft_denials(harness, _round_log(round_, _round_files(run_dir, number)))
    if round_.get("finished_at"):
        outcome = str(round_.get("outcome") or "unknown")
    elif done is not None:
        outcome = stream_outcome(replay) or "unknown"
    else:
        outcome = "running"
    if as_json:
        print(json.dumps({"kind": "result", "outcome": outcome}, ensure_ascii=False), flush=True)
    else:
        print(f"RESULT {outcome}", flush=True)
    if outcome == "running":
        return EXIT_OK
    if round_.get("finished_at"):
        return _round_exit_code(round_)
    return EXIT_BY_OUTCOME.get(outcome, EXIT_FATAL)


def cmd_wait(config: CairnConfig, thread_id: str, as_json: bool) -> int:
    """Block until the thread's last round has exited, then print its result line
    (``result-NN.json``, the same JSON the runner printed) and exit with its code."""
    run_dir = locate(config, thread_id)
    while True:
        obs = observe(config, run_dir)
        if obs.round_ is None:
            raise LookupError(f"thread {obs.state.thread_id} has no round yet")
        if obs.health.execution in ("exited", "unknown"):
            break
        time.sleep(1)
    # Both processes are gone but the record is not finished: another reader holds
    # the thread lock and is adopting the round. Its record is the contract, so wait
    # for it, up to the peer's quiet threshold (an adoption is seconds of work); a
    # result is never built from an unfinished round.
    hold = float(config.invoke.for_peer(obs.state.peer).quiet_after_s)
    deadline = time.monotonic() + hold
    while not (obs.round_ or {}).get("finished_at") and time.monotonic() < deadline:
        time.sleep(0.2)
        obs = observe(config, run_dir)
    round_ = obs.round_ or {}
    if not round_.get("finished_at"):
        busy = round_result(
            obs.state.peer,
            obs.state,
            round_,
            run_dir,
            [],
            status="busy",
            error=f"another reader is adopting this round and has not finished it after "
            f"{hold:g}s; run 'cairn invoke wait' again",
        )
        print(json.dumps(busy, ensure_ascii=False) if as_json else _summary(busy, run_dir))
        return EXIT_BUSY
    number = int(round_["round"])
    result_path = _round_files(run_dir, number)["result_path"]
    # The runner writes the result file after publication; a live runner lands it.
    while not result_path.exists() and identity_alive(
        round_.get("runner_pid"), round_.get("runner_started")
    ):
        time.sleep(0.2)
    warnings: list[str] = []
    if result_path.exists():
        result = json.loads(result_path.read_text(encoding="utf-8"))
    else:
        warnings.append("result file missing (the round was adopted); built from thread.json")
        state = ThreadState.load(run_dir / "thread.json")
        result = round_result(state.peer, state, _select_round(state, number), run_dir, warnings)
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(_summary(result, run_dir))
    return _round_exit_code(result)


def cmd_cancel(config: CairnConfig, thread_id: str, as_json: bool) -> int:
    run_dir = locate(config, thread_id)
    state = ThreadState.load(run_dir / "thread.json")
    round_ = state.last_round
    message: str
    if round_ is None or round_.get("finished_at"):
        message = "nothing to cancel: the last round already exited"
    else:
        runner_alive = identity_alive(round_.get("runner_pid"), round_.get("runner_started"))
        peer_pid, peer_started = round_.get("peer_pid"), round_.get("peer_started")
        peer_alive = identity_alive(peer_pid, peer_started)
        if runner_alive:
            # The runner forwards SIGTERM to the peer group and finalises the round.
            os.kill(int(round_["runner_pid"]), signal.SIGTERM)
            deadline = time.monotonic() + KILL_GRACE_S * 2 + 5
            while time.monotonic() < deadline:
                current = ThreadState.load(run_dir / "thread.json").last_round or {}
                if current.get("finished_at"):
                    break
                time.sleep(0.2)
            message = "signalled the runner; it cancels the peer and finalises the round"
        elif peer_alive:
            pgid = int(round_.get("peer_pgid") or peer_pid or 0)
            if pgid <= 1:
                raise RuntimeError(f"refusing to signal process group {pgid}")
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGTERM)
            deadline = time.monotonic() + KILL_GRACE_S
            while time.monotonic() < deadline and identity_alive(peer_pid, peer_started):
                time.sleep(0.2)
            if identity_alive(peer_pid, peer_started):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
            publish_lock = ThreadLock()
            try:
                publish_lock.acquire(run_dir)
                try:
                    state = ThreadState.load(run_dir / "thread.json")
                    adopt(config, state, state.last_round or round_, outcome="cancelled")
                finally:
                    publish_lock.release()
            except BlockingIOError:
                pass
            message = "cancelled the orphaned peer and finalised the round"
        else:
            if isinstance(peer_pid, int) and process_identity(peer_pid) is not None:
                message = "pid reused; nothing signalled"
            else:
                message = "the peer is not running; nothing signalled"
            publish_thread(config, run_dir)
    obs = observe(config, run_dir)
    if as_json:
        print(json.dumps({"message": message, **observation_json(obs)}, ensure_ascii=False))
    else:
        print(message)
        print(health_line(obs))
    return EXIT_OK


def cmd_publish(config: CairnConfig, thread_id: str, as_json: bool) -> int:
    run_dir = locate(config, thread_id)
    report = publish_thread(config, run_dir)
    if report.get("busy"):
        message = "thread is busy (a round is running); try again when it ends"
        if as_json:
            print(
                json.dumps(
                    errors.tag(
                        {**report, "error": message},
                        "INVOKE_BUSY",
                        thread_id=report["thread_id"],
                    )
                )
            )
        else:
            print(message)
        return EXIT_BUSY
    remaining = {n: p for n, p in report["rounds"].items() if p}
    if as_json:
        print(json.dumps({**report, "pending": remaining}, ensure_ascii=False))
    elif not report["rounds"]:
        print("nothing pending")
    else:
        for number, pending in report["rounds"].items():
            if pending:
                for step, reason in pending.items():
                    print(f"round {number}: {step} still pending: {reason}")
            else:
                print(f"round {number}: published")
    return EXIT_FATAL if remaining else EXIT_OK


def cmd_list_models(config: CairnConfig, as_json: bool) -> int:
    from .harnesses.codex_models import format_models, load_codex_model_catalog, models_cache_path

    catalog = load_codex_model_catalog()
    if not catalog:
        print(
            f"Error: no Codex model cache at {models_cache_path()}; run codex once", file=sys.stderr
        )
        return EXIT_FATAL
    print(format_models(catalog, config.invoke.for_peer("codex").model, as_json))
    print(
        "note: claude has no model catalogue; pass any model name it accepts "
        "(efforts: low, medium, high, xhigh, max). antigravity lists its slugs with "
        "'agy models' (efforts: low, medium, high, xhigh, max). pi lists its models with "
        "'pi --list-models' (efforts: off, minimal, low, medium, high, xhigh, max)",
        file=sys.stderr,
    )
    return EXIT_OK


def cmd_endpoints(config: CairnConfig, as_json: bool, check: bool) -> int:
    """List the model endpoints: for each, the peers that can run on it (with the wire
    API and the URL each would use, and whether that URL answers), its default model
    and its short model names. The skills read the JSON form to turn "use kimi" into a
    command."""
    views = describe_all(config.invoke.endpoints, check=check)
    if as_json:
        print(json.dumps({"endpoints": views}, ensure_ascii=False))
        return EXIT_OK
    if not views:
        print("no model endpoints configured (invoke.endpoints in the config)")
        return EXIT_OK
    for view in views:
        print(view["name"])
        if not view["peers"]:
            print("  peer        none: no peer drives an API it serves")
        for peer, use in view["peers"].items():
            state = ""
            if check:
                state = "  [answers]" if use["reachable"] else "  [NO ANSWER]"
            print(f"  peer        {peer} on {use['api']} at {use['url']}{state}")
        print(f"  model       {view['model'] or '(pass --model)'}")
        for short, model in sorted(view["models"].items()):
            print(f"  --model {short} = {model}")
        print(f"  max_profile {view['max_profile']}")
        for problem in (view.get("problems") or {}).values():
            hint = f"; {view['hint']}" if view["hint"] else ""
            print(f"  problem     {problem}{hint}")
    return EXIT_OK


def _matrix_table(view: dict) -> list[str]:
    """The matrix as aligned text lines: one row per harness, one column per endpoint."""
    pairs = {(pair["harness"], pair["endpoint"]): pair for pair in view["pairs"]}
    names = [row["name"] for row in view["endpoints"]]
    rows = [["HARNESS", "CLI", *names]]
    for harness in view["harnesses"]:
        cells = []
        for name in names:
            pair = pairs[harness["name"], name]
            cells.append(pair["state"] + (f" ({pair['api']})" if pair["api"] else ""))
        rows.append([harness["name"], "found" if harness["path"] else "MISSING", *cells])
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _server_text(row: dict) -> str:
    """Whether the servers of one endpoint row of the matrix answer, in words."""
    if row["servers"] is None:
        return "not checked"
    problems = [problem for problem in row["servers"].values() if problem]
    if not problems:
        return "answers"
    hint = f"; {row['hint']}" if row["hint"] else ""
    some = "" if len(problems) == len(row["servers"]) else " at one address"
    return f"NO ANSWER{some}: " + "; ".join(problems) + hint


def cmd_matrix(config: CairnConfig, as_json: bool, check: bool) -> int:
    """Every harness against every model endpoint: whether each CLI is installed, whether
    each server answers, and for each pair the wire API it would use or why it cannot
    run. The TUI (``--tui``) reads the JSON form."""
    view = matrix(config.invoke.endpoints, scrubbed_env(0, None), check=check)
    if as_json:
        print(json.dumps(view, ensure_ascii=False))
        return EXIT_OK
    print("\n".join(_matrix_table(view)))
    if not view["endpoints"]:
        print("no model endpoints configured; see what a server serves: cairn invoke discover URL")
    for row in view["endpoints"]:
        key = "" if row["key_set"] else f"; the variable {row['api_key_env']} is not set"
        model = row["model"] or "(pass --model)"
        print(f"endpoint {row['name']}: {_server_text(row)}; model {model}{key}")
    for pair in view["pairs"]:
        if pair["state"] != REFUSED and pair["notes"]:
            print(f"{pair['harness']} on {pair['endpoint']}: {'; '.join(pair['notes'])}")
    return EXIT_OK


def _endpoint_commands(
    name: str | None, existing: EndpointSpec | None, found: dict, key_env: str | None
) -> list[str]:
    """The ``cairn config`` lines that make endpoint ``name`` match what ``discover``
    found. A new endpoint is one line with its ``apis``. An endpoint that exists gets
    one line per key that differs, so its models and its limits stay, and an ``unset``
    for an API the server no longer has."""
    target = f"invoke.endpoints.{name or 'NAME'}"
    apis = found["apis"]
    if existing is None:
        lines = [["set", target, json.dumps({"apis": apis})]]
    else:
        lines = [
            ["set", f"{target}.apis.{api}", url]
            for api, url in apis.items()
            if existing.apis.get(api) != url
        ]
        lines += [["unset", f"{target}.apis.{api}"] for api in existing.apis if api not in apis]
    if key_env and (existing is None or existing.api_key_env != key_env):
        lines.append(["set", f"{target}.api_key_env", key_env])
    return [shlex.join(["cairn", "config", *line]) for line in lines]


def _discover(url: str, name: str | None, key_env: str | None) -> dict:
    """``discover`` for the command line: the key is read from the variable ``key_env``
    names, under the rules of an endpoint's ``api_key_env``, and each outcome that gives no
    API is a refusal with the next step."""
    if name is not None and not NAME_RE.match(name):
        raise UsageError(f"--name {name!r} is invalid: {NAME_RULE}")
    key = None
    try:
        if key_env:
            env = scrubbed_env(0, None)
            key = endpoint_key(key_variable("--key-env", key_env), env, "the server")
        found = discover(url, key)
    except (ConfigError, ValueError) as exc:
        raise UsageError(str(exc)) from None
    if not found["answers"]:
        raise UsageError(
            f"no server answers at {found['url']}: {found['problems'][0]}",
            code="INVOKE_ENDPOINT_UNREACHABLE",
        )
    if not found["apis"] and found["needs_key"]:
        raise UsageError(
            f"the server at {found['url']} asks for a key before it shows its routes; run "
            "again with --key-env VARIABLE (the name of the variable that holds the key)"
        )
    if not found["apis"] and found["key_refused"]:
        raise UsageError(f"the server at {found['url']} refused the key in {key_env}")
    return found


def cmd_discover(
    config: CairnConfig, url: str, name: str | None, key_env: str | None, as_json: bool
) -> int:
    """Ask the model server at ``url`` which wire APIs it serves and which models it
    lists, and print the commands that add it as endpoint ``name``. Nothing is written."""
    found = _discover(url, name, key_env)
    if not found["apis"]:
        return errors.fail(
            "INVOKE_ENDPOINT_NO_API",
            f"the server at {found['url']} proved no route of a wire API cairn knows: "
            + "; ".join(found["problems"]),
            exit=EXIT_FATAL,
            prefix="Error: ",
            as_json=as_json,
        )
    existing = config.invoke.endpoints.get(name) if name else None
    found["commands"] = _endpoint_commands(name, existing, found, key_env)
    if as_json:
        print(json.dumps(found, ensure_ascii=False))
        return EXIT_OK
    print(f"{found['url']} answers")
    for api, served in found["apis"].items():
        print(f"  {api:19} {served}")
    if found["models"] is not None:
        print(f"  models              {', '.join(found['models']) or 'none listed'}")
    for problem in found["problems"]:
        print(f"  problem             {problem}")
    if found["needs_key"]:
        print("  key                 the server asks for one: run again with --key-env VARIABLE")
    if found["key_refused"]:
        print(f"  key                 the server refused the key in {key_env} on some routes")
    if existing is None:
        print("add it" + ("" if name else " (replace NAME)") + ":")
    elif found["commands"]:
        print(f"change it (endpoint {name} exists; each line changes one key):")
    else:
        print(f"endpoint {name} already has these addresses; nothing to change")
    for command in found["commands"]:
        print(f"  {command}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cairn invoke",
        description=(
            "Run Codex, Claude, Antigravity or Pi headlessly as a peer agent, one round per call."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    run = argparse.ArgumentParser(add_help=False)
    prompt = run.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt", help="the prompt text ('-' reads stdin)")
    prompt.add_argument("--prompt-file", help="read the prompt from a file ('-' reads stdin)")
    run.add_argument("--model")
    run.add_argument("--effort")
    run.add_argument(
        "--profile",
        help="permission profile: review, edit, full or (claude, codex) a name in "
        "invoke.<peer>.profiles",
    )
    run.add_argument(
        "--profile-args-file",
        metavar="FILE",
        help="plumbing for 'cairn routine run' (claude, codex): a JSON array of rendered "
        "args that replaces the config profile's extra_args for this round",
    )
    run.add_argument(
        "--owner",
        metavar="LABEL",
        help="owner label recorded on the thread and the peer session (e.g. routine:daily)",
    )
    run.add_argument("--fast", action="store_true", help="Codex fast tier")
    run.add_argument("--cd", help="working directory for a fresh thread")
    run.add_argument("--timeout-s", type=_positive, help="wall-clock budget in seconds")
    run.add_argument("--idle-timeout-s", type=_positive, help="kill after this long silent")
    run.add_argument("--resume", metavar="THREAD_ID", help="continue a recorded thread")
    run.add_argument("--fork", action="store_true", help="with --resume: fork into a new thread")
    run.add_argument("--parent", metavar="SOURCE:ID", help="the calling session")
    run.add_argument("--output-schema", metavar="FILE", help="JSON schema for the final answer")
    run.add_argument(
        "--endpoint",
        metavar="NAME",
        help="run on this model endpoint of invoke.endpoints in place of the peer's own "
        "service (a fresh thread only; a resumed thread keeps its own). "
        "'cairn invoke endpoints' lists them",
    )
    run.add_argument("--allow-nested", action="store_true", help="permit invoke inside a peer")
    run.add_argument(
        "--skip-self-check",
        action="store_true",
        help="skip the model check and the check that a model endpoint answers",
    )
    run.add_argument("--no-index", action="store_true", help="do not refresh the QMD index")
    run.add_argument("--json", action="store_true", help="print one JSON result line")
    codex = sub.add_parser("codex", parents=[run], help="run codex exec as a peer")
    codex.add_argument("--sandbox", choices=("read-only", "workspace-write", "danger-full-access"))
    codex.add_argument("--extra", nargs=argparse.REMAINDER, default=[], help="native args")
    claude = sub.add_parser("claude", parents=[run], help="run claude -p as a peer")
    claude.add_argument(
        "--permission-mode",
        choices=("default", "plan", "acceptEdits", "bypassPermissions", "dontAsk", "auto"),
    )
    claude.add_argument("--extra", nargs=argparse.REMAINDER, default=[], help="native args")
    antigravity = sub.add_parser(
        "antigravity", parents=[run], help="run agy -p (Google Antigravity CLI) as a peer"
    )
    antigravity.add_argument(
        "--mode",
        choices=ANTIGRAVITY_MODES,
        help="native agy execution mode (overrides the profile's)",
    )
    antigravity.add_argument(
        "--billing",
        choices=BILLING_ROUTES,
        help="billing route for this round (overrides invoke.antigravity.billing.route)",
    )
    antigravity.add_argument(
        "--skip-permission-check",
        action="store_true",
        help="start an accept-edits run even when agy has no command allow rule",
    )
    antigravity.add_argument("--extra", nargs=argparse.REMAINDER, default=[], help="native args")
    # A peer with no native flag of its own needs no parser here: the registry row is
    # enough (Pi today).
    for peer in INVOKE_PEERS:
        if peer not in sub.choices:
            plain = sub.add_parser(
                peer, parents=[run], help=f"run {HARNESS_BY_NAME[peer].label} as a peer"
            )
            plain.add_argument("--extra", nargs=argparse.REMAINDER, default=[], help="native args")
    for name, text in (
        ("status", "health, progress and answer of a thread"),
        ("tail", "one line per tool call of a round, until its final event"),
        ("wait", "block until the last round exits, then print its result line"),
        ("cancel", "stop the running round of a thread"),
        ("publish", "finish pending publication steps"),
    ):
        command = sub.add_parser(name, help=text)
        command.add_argument("thread_id")
        command.add_argument("--json", action="store_true")
        if name == "status":
            command.add_argument("--follow", action="store_true", help="poll until it exits")
        if name == "tail":
            command.add_argument("--round", type=_positive, help="a round other than the last")
            command.add_argument(
                "--no-follow", action="store_true", help="print what exists and exit"
            )
    models = sub.add_parser("list-models", help="the Codex model catalogue")
    models.add_argument("--json", action="store_true")
    listing = sub.add_parser(
        "endpoints", help="the model endpoints, the peers that can use each, and its models"
    )
    listing.add_argument("--json", action="store_true")
    listing.add_argument(
        "--no-check", action="store_true", help="do not ask each server whether it answers"
    )
    table = sub.add_parser(
        "matrix",
        help="every harness against every model endpoint: what each pair can do, and its state",
    )
    table.add_argument("--json", action="store_true")
    table.add_argument(
        "--no-check", action="store_true", help="do not ask each server whether it answers"
    )
    table.add_argument(
        "--tui",
        action="store_true",
        help="show it in a terminal UI (needs Node.js 24 or later; the first run installs "
        "its npm packages into the cairn state directory)",
    )
    found = sub.add_parser(
        "discover",
        help="ask a model server which wire APIs it serves and which models it lists",
    )
    found.add_argument("url", metavar="URL", help="the server, with or without a trailing /v1")
    found.add_argument("--name", metavar="NAME", help="the endpoint name for the printed commands")
    found.add_argument(
        "--key-env",
        metavar="VARIABLE",
        help="the environment variable that holds the server's key (the name, not the key)",
    )
    found.add_argument("--json", action="store_true")
    return parser


def _summary(result: dict, run_dir: Path | None) -> str:
    lines = [
        f"{result['peer']} thread {result.get('thread_id')} round {result.get('round')}: "
        f"{result['status']}"
        + (f" in {result['duration_s']:.1f}s" if result.get("duration_s") is not None else "")
        + (f" (exit {result['exit_code']})" if result.get("exit_code") is not None else "")
    ]
    if result.get("error"):
        lines.append(f"error: {result['error']}")
    if result.get("last_message"):
        lines += ["", str(result["last_message"]), ""]
    if isinstance(result.get("billing"), dict):
        lines.append(f"billing: {billing_text(result['billing'])}")
    if isinstance(result.get("endpoint"), dict):
        lines.append(f"endpoint: {endpoint_text(result['endpoint'])} model {result.get('model')}")
    files = result.get("files_written")
    if files:
        lines.append(f"files_written: {', '.join(str(f) for f in files)}")
    for key in ("exchange_doc", "peer_session_doc", "events_path"):
        if result.get(key):
            lines.append(f"{key}: {result[key]}")
    for warning in result.get("warnings") or []:
        lines.append(f"warning: {warning}")
    if run_dir is not None and result.get("round"):
        lines.append(f"result: {_round_files(run_dir, int(result['round']))['result_path']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = get_config()
        if args.command in INVOKE_PEERS:
            runner = Runner(config, args.command, args)
            result, code = runner.run()
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            else:
                run_dir = getattr(runner, "run_dir", None)
                print(_summary(result, run_dir if result["status"] != "busy" else None))
            return code
        if args.command == "status":
            return cmd_status(config, args.thread_id, args.follow, args.json)
        if args.command == "tail":
            return cmd_tail(config, args.thread_id, args.round, not args.no_follow, args.json)
        if args.command == "wait":
            return cmd_wait(config, args.thread_id, args.json)
        if args.command == "cancel":
            return cmd_cancel(config, args.thread_id, args.json)
        if args.command == "publish":
            return cmd_publish(config, args.thread_id, args.json)
        if args.command == "endpoints":
            return cmd_endpoints(config, args.json, not args.no_check)
        if args.command == "matrix":
            if args.tui:
                if args.json or args.no_check:
                    raise UsageError("--tui is the terminal UI; drop --json and --no-check")
                # -P keeps the current directory off the import path of each read the
                # TUI starts: a file named json.py in a cloned repository must not run.
                start_tui([sys.executable, "-P", "-m", "cairn"], state_home() / "cairn" / TUI_STATE)
            return cmd_matrix(config, args.json, not args.no_check)
        if args.command == "discover":
            return cmd_discover(config, args.url, args.name, args.key_env, args.json)
        return cmd_list_models(config, args.json)
    except UsageError as exc:
        return errors.fail(
            exc.code,
            str(exc),
            exit=EXIT_USAGE,
            prefix="Error: ",
            as_json=bool(getattr(args, "json", False)),
            peer=args.command if args.command in INVOKE_PEERS else None,
        )
    except TuiUnavailable as exc:
        return errors.fail("INVOKE_TUI_UNAVAILABLE", str(exc), exit=EXIT_FATAL, prefix="Error: ")
    except LookupError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FATAL
    except ConfigError as exc:
        return errors.fail(
            exc.code,
            str(exc),
            exit=EXIT_FATAL,
            prefix="Error: ",
            as_json=bool(getattr(args, "json", False)),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_FATAL


__all__ = [
    "EXIT_BUSY",
    "EXIT_CANCELLED",
    "EXIT_DENIED",
    "EXIT_IDLE",
    "EXIT_TIMEOUT",
    "PUBLICATION_STEPS",
    "Observation",
    "Replay",
    "adopt",
    "drain_publications",
    "iter_run_dirs",
    "locate",
    "main",
    "observe",
    "preamble",
    "publish_round",
    "publish_thread",
    "replay_file",
    "round_result",
    "tail_line",
]
