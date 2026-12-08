"""Durable, short lifecycle callbacks and a detached, finite POSIX worker.

Every enqueue launches a waiter. Workers serialize with flock, then drain a
snapshot once. Thus an enqueue during worker shutdown always has a successor.
The short queue lock protects generations; completion never overwrites a newer
request. Failed/running requests survive crashes; retries stop after MAX_ATTEMPTS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from .config import CairnConfig, ConfigError, get_config, user_config_path
from .harnesses import SessionEvent, get_harness
from .multiplexers import Capture, Placement, capture
from .mutations import set_placement
from .procs import run_capped
from .qmd import ensure_collection, list_collections, locked_index, record_update
from .registry import BY_NAME, HARNESS_NAMES
from .runtime import background_environment
from .storage import atomic_write, lock_path, locked

# Terminal requests are evidence, not work; keep a week of them.
RETENTION_SECONDS = 7 * 24 * 3600
RECENT_COMPLETED = 10  # completed requests shown by `hook status` without --all
MAX_ATTEMPTS = 3


def job_dir(config: CairnConfig) -> Path:
    return config.data_root / "sync-jobs"


def allowed(config: CairnConfig, event: SessionEvent) -> bool:
    source = BY_NAME[event.source]
    coll = config.collections.get(source.collection)
    return bool(coll and coll.sync.enabled and coll.sync.on_hook is not False)


def enqueue(config: CairnConfig, event: SessionEvent) -> Path | None:
    if not allowed(config, event):
        return None
    path = request_path(config, f"{event.source}:{event.session_id}")
    with locked(lock_path(job_dir(config), "queue")):
        atomic_write(path, json.dumps(queued_request(event, Capture())))
    return path


def attach_placement(config: CairnConfig, path: Path, captured: Capture) -> None:
    """Add what the hook read of its own placement to the request it just saved.

    The request is on disk before the multiplexer is asked, so a host that stops a
    slow hook loses the placement and never the export. A request that a worker of
    another session has already taken is left alone.
    """
    report = captured.report()
    if not report:
        return
    with locked(lock_path(job_dir(config), "queue")):
        request = json.loads(path.read_text(encoding="utf-8"))
        if request["state"] == "queued":
            atomic_write(path, json.dumps({**request, **report}))


def request_path(config: CairnConfig, reference: str) -> Path:
    key = hashlib.sha256(reference.encode()).hexdigest()
    return job_dir(config) / f"{key}.json"


def queued_request(event: SessionEvent, captured: Capture) -> dict:
    """A new request. ``captured`` is the placement a retried request already holds."""
    return {
        "event": asdict(event),
        "generation": uuid.uuid4().hex,
        "state": "queued",
        "queued_at": time.time(),
        "attempts": 0,
        **captured.report(),
    }


def retry(config: CairnConfig, reference: str) -> Path:
    """Explicitly start a fresh attempt budget for one failed request."""
    path = request_path(config, reference)
    with locked(lock_path(job_dir(config), "queue")):
        if not path.is_file():
            raise ValueError(
                f"No retained hook request for {reference}; use SOURCE:FULL_SESSION_ID"
            )
        request = json.loads(path.read_text(encoding="utf-8"))
        if request["state"] not in ("failed", "exhausted"):
            raise ValueError("Only failed or exhausted requests can be retried")
        event = SessionEvent(**request["event"])
        if not allowed(config, event):
            raise ValueError("Hook sync is disabled for this source")
        atomic_write(path, json.dumps(queued_request(event, Capture.from_report(request))))
    return path


def launch(config: CairnConfig) -> int:
    logs = config.data_root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, CAIRN_CONFIG=str(config.config_path.resolve()))
    # sys.executable is the installed venv interpreter. No PATH lookup, inherited
    # terminal, shell interpolation, or host-managed background hook is involved.
    with (logs / "hook-worker.log").open("a") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "cairn", "hook", "worker"],
            env=env,
            cwd=str(config.data_root),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
            start_new_session=True,
        )
    return process.pid


def handle(config: CairnConfig, harness: str, payload: object) -> dict:
    event = get_harness(harness).decode(payload)
    path = enqueue(config, event)
    if path is None:
        return {"state": "disabled", "source": event.source}
    # The placement travels in the request: only this process runs in the session's
    # pane, and one worker drains the requests of every session.
    captured = capture(os.environ)
    attach_placement(config, path, captured)
    try:
        pid = launch(config)
    except OSError as exc:
        # Work stays durable and retryable. Never report queued as indexed.
        raise RuntimeError(
            f"request saved at {path}, but worker launch failed: {exc}; run cairn hook worker"
        ) from exc
    return {"state": "queued", "request": str(path), "worker_pid": pid, **captured.report()}


# How long a hook export may run, and how often a busy QMD index lock is retried.
EXPORT_TIMEOUT_S = 120
LOCK_RETRY_INTERVAL_S = 1.0


def export_and_index(
    config: CairnConfig,
    source: str,
    session_id: str,
    transcript: str | None,
    *,
    update_index: bool = True,
    lock_timeout_s: float = 120,
) -> Path:
    """Export one session through ``cairn hook export``, then optionally refresh QMD.

    The export runs in a child interpreter (so a crash or a hang cannot take the
    caller down) and returns the document path it printed. With ``update_index``,
    the QMD index lock is taken non-blocking and retried every second for up to
    ``lock_timeout_s``: ``cairn sync`` holds it across a long ``qmd embed``, and
    a caller must never hang behind that. A lock that stays busy raises
    ``RuntimeError("index busy ...")``; the document is on disk regardless.
    """
    collection = BY_NAME[source].collection
    argv = [
        sys.executable,
        "-m",
        "cairn",
        "hook",
        "export",
        "--source",
        source,
        "--session-id",
        session_id,
    ]
    if transcript:
        argv.extend(["--transcript", transcript])
    # run_capped kills the export's whole process group on timeout, including any
    # qmd it started, so nothing keeps running once the caller gives up on it.
    result = run_capped(
        argv,
        env=dict(os.environ, CAIRN_CONFIG=str(config.config_path.resolve())),
        timeout=EXPORT_TIMEOUT_S,
    )
    if result.returncode:
        raise RuntimeError(f"target export failed: {(result.stderr or result.stdout)[-2000:]}")
    printed = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not printed:
        raise RuntimeError(f"target export printed no document path for {source}:{session_id}")
    document = Path(printed[-1])
    if update_index:
        _update_index(config, collection, lock_timeout_s)
    return document


def _update_index(config: CairnConfig, collection: str, lock_timeout_s: float) -> None:
    """Register ``collection`` and run ``qmd update`` under the index lock, bounded in time."""
    deadline = time.monotonic() + lock_timeout_s
    while True:
        try:
            with locked_index(blocking=False):
                known = list_collections(config.qmd_binary)
                status = ensure_collection(
                    collection,
                    config.output_dir(collection),
                    config.qmd_binary,
                    known,
                    timeout=config.index.collection_timeout_s,
                )
                if status not in ("added", "exists"):
                    raise RuntimeError(f"collection registration {status}: {collection}")
                started_ns = time.time_ns()
                result = run_capped(
                    [config.qmd_binary, "update"], timeout=config.index.update_timeout_s
                )
                if result.returncode:
                    raise RuntimeError(
                        f"qmd update failed: {(result.stderr or result.stdout)[-2000:]}"
                    )
                record_update(started_ns, known | {collection})
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"index busy for {lock_timeout_s:g}s (another cairn sync holds the QMD "
                    "lock); the document is exported, run 'cairn sync' later to index it"
                ) from None
            time.sleep(LOCK_RETRY_INTERVAL_S)


def _process(config: CairnConfig, event: SessionEvent, placement: Placement | None) -> None:
    document = export_and_index(
        config, event.source, event.session_id, event.transcript_path, update_index=False
    )
    # The document's preserved tail keeps the placement across later exports, which run
    # with no pane. A placement that cannot be written fails the request, after the
    # index update: the exported document is searchable all the same.
    stamped = placement is None or set_placement(
        lambda _id: document, event.session_id, placement.tail_fields()
    )
    # The durable worker waits for the index as it always has (no deadline): a
    # bounded wait here would exhaust hook retries behind one long ``qmd embed``.
    _update_index(config, BY_NAME[event.source].collection, math.inf)
    if not stamped:
        raise RuntimeError(f"placement not written on {document}")


def worker(config: CairnConfig) -> int:
    failures = 0
    with locked(lock_path(job_dir(config), "worker")):
        for path in sorted(job_dir(config).glob("*.json")):
            try:
                with locked(lock_path(job_dir(config), "queue")):
                    request = json.loads(path.read_text(encoding="utf-8"))
                    if request["state"] in ("completed", "disabled", "exhausted"):
                        continue
                    event = SessionEvent(**request["event"])
                    placement = Capture.from_report(request).placement
                    if not allowed(config, event):
                        request.update(state="disabled", disabled_at=time.time())
                        atomic_write(path, json.dumps(request))
                        continue
                    if request.get("attempts", 0) >= MAX_ATTEMPTS:
                        # Includes old failed requests and a crash on the last attempt.
                        request.update(state="exhausted", exhausted_at=time.time())
                        request.setdefault(
                            "error", "Worker stopped before completing the last attempt"
                        )
                        atomic_write(path, json.dumps(request))
                        failures += 1
                        continue
                    request.update(
                        state="running",
                        started_at=time.time(),
                        worker_pid=os.getpid(),
                        attempts=request.get("attempts", 0) + 1,
                    )
                    atomic_write(path, json.dumps(request))
                try:
                    _process(config, event, placement)
                    request.update(state="completed", completed_at=time.time(), error=None)
                except Exception as exc:
                    failures += 1
                    request.update(state="failed", failed_at=time.time(), error=str(exc)[-2000:])
                    if request["attempts"] >= MAX_ATTEMPTS:
                        request.update(state="exhausted", exhausted_at=time.time())
                with locked(lock_path(job_dir(config), "queue")):
                    current = json.loads(path.read_text(encoding="utf-8"))
                    if current["generation"] == request["generation"]:
                        atomic_write(path, json.dumps(request))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                failures += 1
                print(f"Invalid sync request {path}: {exc}", file=sys.stderr)
        prune(config)
    return int(failures > 0)


def prune(config: CairnConfig, now: float | None = None) -> int:
    """Delete terminal requests older than the retention window.

    Exhausted failures remain visible for a full week after retries stop. Requests
    with attempts remaining and running requests are not deleted here.
    """
    now = time.time() if now is None else now
    removed = 0
    with locked(lock_path(job_dir(config), "queue")):
        for path in job_dir(config).glob("*.json"):
            try:
                request = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            finished = {
                "completed": request.get("completed_at"),
                "disabled": request.get("disabled_at"),
                "exhausted": request.get("exhausted_at"),
            }.get(request.get("state"))
            if isinstance(finished, int | float) and now - finished > RETENTION_SECONDS:
                path.unlink(missing_ok=True)
                removed += 1
    return removed


def status(config: CairnConfig, harness: str | None = None) -> dict:
    requests = []
    for path in sorted(job_dir(config).glob("*.json")):
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
            if harness is None or request.get("event", {}).get("harness") == harness:
                requests.append(request)
        except (OSError, ValueError) as exc:
            requests.append({"state": "invalid", "error": str(exc), "path": str(path)})
    counts = {
        state: sum(r.get("state") == state for r in requests)
        for state in (
            "queued",
            "running",
            "completed",
            "failed",
            "exhausted",
            "disabled",
            "invalid",
        )
    }
    return {
        "counts": counts,
        "trust": "unverified: review hooks in the host; file presence does not establish trust",
        "requests": requests,
    }


def launcher_path() -> Path:
    return user_config_path().parent / "hook-launcher.env"


def launcher_paths() -> tuple[Path, ...]:
    """Keep a stable discovery copy for hosts that omit the setup shell's XDG home."""
    return tuple(dict.fromkeys((launcher_path(), Path.home() / ".config/cairn/hook-launcher.env")))


def install_launcher(config: CairnConfig) -> Path:
    """Record the engine and background environment for ``hooks/launch.sh``.

    The file is POSIX ``sh`` assignments (values quoted with :func:`shlex.quote`), so
    the bundled launcher can source it without needing any Python to bootstrap.
    """
    content = launcher_content(config)
    for path in launcher_paths():
        atomic_write(path, content)
    return launcher_path()


def launcher_content(config: CairnConfig) -> str:
    environment = background_environment(config)
    values = {
        "CAIRN_PYTHON": sys.executable,
        "CAIRN_PATH": environment.pop("PATH"),
        **environment,
    }
    return "".join(f"export {k}={shlex.quote(v)}\n" for k, v in values.items())


def launcher_plan(config: CairnConfig) -> list[str]:
    """``--dry-run`` lines for every file :func:`install_launcher` writes."""
    content = launcher_content(config)
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    lines = []
    for path in launcher_paths():
        same = path.exists() and path.read_text(encoding="utf-8") == content
        lines.append(f"{'unchanged' if same else 'would write'} {path} (sha256 {sha})")
    return lines


def compact_status(report: dict, show_all: bool) -> dict:
    """Keep every actionable request; show only the most recent completed ones."""
    if show_all:
        return report
    requests = report["requests"]
    completed = sorted(
        (r for r in requests if r.get("state") == "completed"),
        key=lambda r: r.get("completed_at") or 0,
        reverse=True,
    )
    kept = [r for r in requests if r.get("state") != "completed"] + completed[:RECENT_COMPLETED]
    hidden = len(completed) - min(len(completed), RECENT_COMPLETED)
    return {**report, "requests": kept, "hidden_completed": hidden}


def _handle_antigravity() -> int:
    """``hook handle --harness antigravity``: agy parses the handler's stdout and
    blocks its own loop on any decision other than an empty one, and a non-zero exit
    is a hook failure. So this always prints ``{}`` and exits 0; problems go to
    stderr, and the work stays durable in the queue when a worker could not start."""
    try:
        payload = json.load(sys.stdin)
        result = handle(get_config(), "antigravity", payload)
        print(json.dumps(result), file=sys.stderr)
    except (OSError, ValueError, RuntimeError, ConfigError) as exc:
        print(f"cairn hook: {exc}", file=sys.stderr)
    print("{}")
    return 0


def iso(timestamp: object) -> str:
    if isinstance(timestamp, int | float):
        return datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="seconds")
    return str(timestamp)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cairn hook")
    sub = parser.add_subparsers(dest="command", required=True)
    callback = sub.add_parser("handle", help="queue a host session-end event from stdin")
    callback.add_argument("--harness", required=True, choices=HARNESS_NAMES)
    callback.add_argument("--require-plugin", action="store_true", help=argparse.SUPPRESS)
    sub.add_parser("worker", help="drain/retry durable work, without embedding")
    retry_parser = sub.add_parser(
        "retry", help="restart one failed/exhausted request's attempt budget"
    )
    retry_parser.add_argument("reference", metavar="SOURCE:FULL_SESSION_ID")
    inspect = sub.add_parser("status", help="show observed execution and queue state")
    inspect.add_argument("--harness", choices=HARNESS_NAMES)
    inspect.add_argument(
        "--all",
        action="store_true",
        help=f"list every completed request, not the last {RECENT_COMPLETED}",
    )
    install = sub.add_parser("install", help="record launcher; inspect/register a host hook")
    install.add_argument("--harness", choices=HARNESS_NAMES)
    install.add_argument(
        "--grant-commands",
        action="store_true",
        help=(
            "antigravity: also write cairn's allow rules (read-only and test commands) and "
            "deny rules (cloud, database, network, interpreters, history-moving git) to "
            "agy's settings, printing every rule added"
        ),
    )
    install.add_argument(
        "--dry-run",
        action="store_true",
        help="codex: print every planned write (file, key or index, sha256); write nothing",
    )
    install.add_argument(
        "--no-trust",
        action="store_true",
        help="codex: register the hook but leave its trust to a manual review in /hooks",
    )
    uninstall = sub.add_parser("uninstall", help="remove owned registration; preserve shared data")
    uninstall.add_argument("--harness", choices=HARNESS_NAMES)
    uninstall.add_argument(
        "--dry-run", action="store_true", help="codex: print the planned removals; write nothing"
    )
    export = sub.add_parser("export", help=argparse.SUPPRESS)
    export.add_argument(
        "--source", required=True, choices=[s.source for s in BY_NAME.values() if s.targeted]
    )
    export.add_argument("--session-id", required=True)
    export.add_argument("--transcript")
    return parser


def _subcommand_parser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser:
    """The subparser registered as ``name``, so its errors keep their own prog."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices[name]
    raise KeyError(name)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "dry_run", False) and args.harness != "codex":
        _subcommand_parser(parser, args.command).error("--dry-run applies to --harness codex")
    if args.command == "handle" and args.harness == "antigravity":
        return _handle_antigravity()
    try:
        if args.command == "uninstall":
            if args.harness == "codex":
                from .harnesses.codex_registration import configure

                print(configure(None, remove=True, dry_run=args.dry_run))
            elif args.harness == "antigravity":
                from .harnesses import antigravity_registration

                print(antigravity_registration.configure(None, remove=True))
            elif args.harness == "claude":
                print("Disable/remove the Claude plugin in Claude; shared launcher preserved.")
            else:
                from .harnesses import antigravity_registration
                from .harnesses.codex_registration import configure

                print(configure(None, remove=True))
                print(antigravity_registration.configure(None, remove=True))
                for path in launcher_paths():
                    path.unlink(missing_ok=True)
            return 0
        config = get_config()
        if args.command == "install":
            if args.grant_commands and args.harness != "antigravity":
                raise ValueError("--grant-commands applies to --harness antigravity")
            if args.no_trust and args.harness != "codex":
                raise ValueError("--no-trust applies to --harness codex")
            if args.dry_run:
                print("\n".join(launcher_plan(config)))
            elif args.harness != "codex":
                print(install_launcher(config))
            if args.harness == "codex":
                from .harnesses.codex_registration import configure

                # The launcher is written only once the registration passed its checks.
                message = configure(
                    config,
                    dry_run=args.dry_run,
                    trust_hook=not args.no_trust,
                    before_write=lambda: print(install_launcher(config)),
                )
                print(message)
            elif args.harness == "antigravity":
                from .harnesses import antigravity_registration

                print(antigravity_registration.configure(config))
                if args.grant_commands:
                    print(antigravity_registration.grant_read_only_commands(config))
        elif args.command == "handle":
            payload = json.load(sys.stdin)
            if args.require_plugin:
                from .harnesses.codex import Codex

                event = get_harness(args.harness).decode(payload)
                if not Codex().plugin_enabled(event.cwd):
                    print(
                        json.dumps(
                            {"state": "disabled", "reason": "Codex plugin disabled or removed"}
                        )
                    )
                    return 0
            print(json.dumps(handle(config, args.harness, payload)))
        elif args.command == "worker":
            return worker(config)
        elif args.command == "retry":
            path = retry(config, args.reference)
            print(
                json.dumps({"state": "queued", "request": str(path), "worker_pid": launch(config)})
            )
        elif args.command == "status":
            report = compact_status(status(config, args.harness), args.all)
            if args.harness == "codex":
                from .harnesses.codex import Codex
                from .harnesses.codex_registration import trust_report

                report["host_hooks"] = Codex().inspect_hooks(os.getcwd())
                report["codex_trust"] = trust_report()
                report["trust"] = (
                    "See host_hooks trustStatus and codex_trust (read from config.toml); "
                    "completed jobs are separate evidence of execution."
                )
            elif args.harness == "antigravity":
                from .harnesses import antigravity_registration

                report["host_hooks"] = antigravity_registration.registration()
                report["trust"] = (
                    "host_hooks shows the hooks.json entry; agy loads it on its next start. "
                    "Completed jobs are separate evidence of execution."
                )
            print(json.dumps(report, indent=2))
        else:
            # Imported here: the SessionEnd handler above must start fast, and only
            # this worker path needs the adapters.
            from .sources.guards import ParserDrift
            from .sources.loader import load_source

            source = load_source(args.source, get_config())
            with locked(lock_path(source.output_dir, "operation")):
                try:
                    print(source.export_target(args.session_id, args.transcript))
                except ParserDrift as exc:
                    # guard_parse printed the drift finding for its own id already.
                    if not any(f.message == str(exc) for f in source.report.errors):
                        print(f"Error: {exc}", file=sys.stderr)
                    return 1
                finally:
                    source.flush_catalog()
        return 0
    except (OSError, ValueError, RuntimeError, ConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
